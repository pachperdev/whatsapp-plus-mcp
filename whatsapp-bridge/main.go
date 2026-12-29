package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/mdp/qrterminal"
	_ "modernc.org/sqlite"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
	waLog "go.mau.fi/whatsmeow/util/log"

	"whatsapp-client/internal/api"
	"whatsapp-client/internal/app"
	"whatsapp-client/internal/auth"
	"whatsapp-client/internal/config"
	"whatsapp-client/internal/store"
	"whatsapp-client/internal/wa"
)

func main() {
	if err := run(); err != nil {
		fmt.Fprintf(os.Stderr, "bridge: %v\n", err)
		os.Exit(1)
	}
}

// run arma las dependencias y conduce el ciclo de vida completo. Devuelve error (en vez
// de salir) para que los defer cierren las DBs en todos los caminos.
func run() error {
	// Set up logger
	logger := waLog.Stdout("Client", "INFO", true)
	logger.Infof("Starting WhatsApp client...")

	// Config resuelta una sola vez (env con defaults = layout historico). Todos los
	// paths quedan absolutos: el bridge deja de depender del CWD del proceso.
	cfg, err := config.Load()
	if err != nil {
		return fmt.Errorf("config invalida: %w", err)
	}

	// ctx se cancela con SIGINT/SIGTERM o con /api/shutdown, en CUALQUIER fase: tambien
	// durante el modo QR, donde antes el apagado pedido por el supervisor se ignoraba.
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	// Instancia unica: reservar el puerto antes de abrir la sesion o conectar.
	ln, err := app.Listen(cfg.Addr)
	if err != nil {
		return err
	}
	defer func() { _ = ln.Close() }()

	// Create database connection for storing session data
	dbLog := waLog.Stdout("Database", "INFO", true)

	// Create directory for database if it doesn't exist
	if err := os.MkdirAll(cfg.StoreDir, 0755); err != nil {
		return fmt.Errorf("failed to create store directory: %w", err)
	}

	// ToSlash: el DSN file: usa '/' en todas las plataformas.
	sessionDBPath := filepath.ToSlash(filepath.Join(cfg.StoreDir, "whatsapp.db"))
	container, err := sqlstore.New(context.Background(), "sqlite", "file:"+sessionDBPath+"?_pragma=foreign_keys(on)&_pragma=busy_timeout(5000)", dbLog)
	if err != nil {
		return fmt.Errorf("failed to connect to database: %w", err)
	}

	defer func() { _ = container.Close() }()

	// Get device store - This contains session information
	deviceStore, err := container.GetFirstDevice(context.Background())
	if err != nil {
		if err == sql.ErrNoRows {
			// No device exists, create one
			deviceStore = container.NewDevice()
			logger.Infof("Created new device")
		} else {
			return fmt.Errorf("failed to get device: %w", err)
		}
	}

	// Create client instance with extended timeout settings
	clientLog := waLog.Stdout("Client/Socket", "INFO", true)
	client := whatsmeow.NewClient(deviceStore, clientLog)
	if client == nil {
		return errors.New("failed to create WhatsApp client")
	}

	// Enable automatic reconnection
	client.EnableAutoReconnect = true
	client.EmitAppStateEventsOnFullSync = false

	// Initialize message store
	messageStore, err := store.NewMessageStore(cfg.StoreDir)
	if err != nil {
		return fmt.Errorf("failed to initialize message store: %w", err)
	}
	defer func() { _ = messageStore.Close() }()

	// Validador anti-exfiltracion de rutas de media: protege el store y, si se
	// configuro WHATSAPP_MEDIA_ALLOWED_DIRS, confina los envios a esos directorios.
	validator := auth.NewValidator(cfg.StoreDir, cfg.MediaAllowedDirs)

	// Servicio con la lógica stateful de WhatsApp (estado en memoria inyectado, no global).
	svc := wa.NewService(client, messageStore, logger, cfg.StoreDir, validator)

	// El dispatcher de eventos es lógica de dominio: vive en wa (Service.HandleEvent),
	// junto a los handlers que invoca. main solo lo registra.
	client.AddEventHandler(svc.HandleEvent)

	// El server HTTP arranca ANTES del pairing: durante el modo QR el supervisor MCP
	// necesita consultar /api/qr y /api/status (el resto de rutas responde error hasta
	// que haya sesión). Si el server arrancara después, el QR solo existiría en stdout.
	token, tokErr := auth.GetOrCreateBridgeToken(cfg.StoreDir)
	if tokErr != nil {
		fmt.Printf("WARNING: could not set up auth token: %v\n", tokErr)
	}

	// /api/shutdown recicla el proceso por el mismo camino ordenado que SIGINT/SIGTERM
	// (el supervisor lo usa para renovar sesiones zombie).
	handler := api.NewServer(svc, client, messageStore, token, stop)

	// Bind SOLO a loopback (config.Load ya valido que cfg.Addr no se exponga a la red)
	// + timeouts (anti cliente lento/DoS).
	srv := &http.Server{
		Handler:      handler,
		ReadTimeout:  15 * time.Second,
		WriteTimeout: 60 * time.Second,
		IdleTimeout:  120 * time.Second,
	}
	fmt.Printf("Starting REST API server on %s...\n", ln.Addr())

	// ErrServerClosed es el retorno NORMAL de un apagado ordenado (srv.Shutdown). Si el
	// server cae por otra causa el bridge queda inalcanzable: se apaga en vez de seguir
	// conectado sin API.
	serveErr := make(chan error, 1)
	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			serveErr <- fmt.Errorf("REST API server error: %w", err)
			stop()
		}
	}()

	connErr := connect(ctx, client, svc)
	if connErr == nil {
		fmt.Println("\n✓ Connected to WhatsApp!")
		fmt.Println("REST server is running. Press Ctrl+C to disconnect and exit.")
		<-ctx.Done()
	} else if errors.Is(connErr, context.Canceled) {
		connErr = nil // apagado pedido antes de terminar de conectar: no es un fallo
	}
	// Restaurar el manejo default: un segundo Ctrl+C corta sin esperar el drenaje.
	stop()

	fmt.Println("Disconnecting...")
	// Apagado ordenado del server HTTP: drena las requests en vuelo (con un tope de
	// 5s) ANTES de desconectar el cliente, para que ninguna toque una DB/cliente
	// cerrándose. El defer messageStore.Close() corre al final del main.
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := srv.Shutdown(shutdownCtx); err != nil {
		fmt.Printf("REST server shutdown error: %v\n", err)
	}
	// Disconnect client
	client.Disconnect()
	select {
	case err := <-serveErr:
		return err
	default:
		return connErr
	}
}

// connect abre la conexion a WhatsApp, pasando por la vinculacion QR si no hay sesion.
func connect(ctx context.Context, client *whatsmeow.Client, svc *wa.Service) error {
	needsPairing := client.Store.ID == nil
	var qrChan <-chan whatsmeow.QRChannelItem
	if needsPairing {
		var err error
		if qrChan, err = client.GetQRChannel(ctx); err != nil {
			return fmt.Errorf("failed to get QR channel: %w", err)
		}
	}
	// El dial y el handshake deben poder cortarse con ctx: con una red que no responde
	// durarian hasta su propio timeout. No se pasa ctx directo porque seria el contexto
	// padre del socket, y un apagado lo cerraria antes de drenar las requests en vuelo.
	connCtx, cancelConn := context.WithCancel(context.Background())
	detach := context.AfterFunc(ctx, cancelConn)
	err := client.ConnectContext(connCtx)
	if !detach() {
		return ctx.Err()
	}
	if err != nil {
		cancelConn()
		return fmt.Errorf("failed to connect: %w", err)
	}
	if needsPairing {
		if err := app.WaitForPairing(ctx, qrChan, svc, printQR); err != nil {
			return err
		}
		fmt.Println("\nSuccessfully connected and authenticated!")
	}

	// Wait a moment for connection to stabilize
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(2 * time.Second):
	}
	if !client.IsConnected() {
		return errors.New("failed to establish stable connection")
	}
	return nil
}

// printQR muestra el codigo en la terminal. QR_RAW permite generar un PNG nitido fuera de
// ella (el ASCII half-block renderiza muy lento en algunos clientes y el QR expira antes).
func printQR(code string) {
	fmt.Println("\nScan this QR code with your WhatsApp app:")
	fmt.Printf("QR_RAW>>>%s<<<\n", code)
	qrterminal.GenerateHalfBlock(code, qrterminal.L, os.Stdout)
}
