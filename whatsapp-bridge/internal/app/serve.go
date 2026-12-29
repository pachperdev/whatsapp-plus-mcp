package app

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"time"
)

// drainTimeout acota la espera de las requests en vuelo al apagar.
const drainTimeout = 5 * time.Second

// Serve atiende la API mientras dura la conexión a WhatsApp y apaga en orden: primero
// drena las requests en vuelo y después llama a disconnect, para que ninguna use un
// cliente cerrado. Termina cuando se cancela ctx, falla connect o cae el server HTTP;
// en este último caso el bridge quedaría inalcanzable, así que también se apaga.
// stop debe cancelar ctx. Una cancelación durante connect no se reporta como error.
func Serve(ctx context.Context, stop func(), srv *http.Server, ln net.Listener, connect func(context.Context) error, disconnect func()) error {
	serveErr := make(chan error, 1)
	go func() {
		// ErrServerClosed es el retorno NORMAL de un apagado ordenado.
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			serveErr <- fmt.Errorf("REST API server error: %w", err)
			stop()
		}
	}()

	err := connect(ctx)
	if err == nil {
		<-ctx.Done()
	} else if errors.Is(err, context.Canceled) {
		err = nil
	}
	// Restaurar el manejo default de señales: un segundo Ctrl+C corta sin esperar el drenaje.
	stop()

	fmt.Println("Disconnecting...")
	drainCtx, cancel := context.WithTimeout(context.Background(), drainTimeout)
	defer cancel()
	if serr := srv.Shutdown(drainCtx); serr != nil {
		fmt.Printf("REST server shutdown error: %v\n", serr)
	}
	disconnect()

	select {
	case serr := <-serveErr:
		return serr
	default:
		return err
	}
}
