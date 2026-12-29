package app

import (
	"context"
	"errors"
	"net/http"
	"testing"
	"time"
)

func connected(context.Context) error { return nil }

func waitServe(t *testing.T, done <-chan error) error {
	t.Helper()
	select {
	case err := <-done:
		return err
	case <-time.After(5 * time.Second):
		t.Fatal("Serve no termino")
		return nil
	}
}

// Si cae el server HTTP el bridge debe desconectarse y devolver ese error.
func TestServeFalloDelServerApagaElBridge(t *testing.T) {
	ln, err := Listen("127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	disconnected := false
	done := make(chan error, 1)
	go func() {
		done <- Serve(ctx, stop, &http.Server{}, ln, connected, func() { disconnected = true })
	}()
	_ = ln.Close() // Accept falla: el server cae sin que nadie pida apagar
	if err := waitServe(t, done); err == nil {
		t.Error("debe devolver el error del server")
	}
	if !disconnected {
		t.Error("debe desconectar de WhatsApp")
	}
}

// La conexion a WhatsApp sigue viva hasta que terminan las requests en vuelo.
func TestServeDrenaAntesDeDesconectar(t *testing.T) {
	ln, err := Listen("127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	var order []string
	entered, finish := make(chan struct{}), make(chan struct{})
	srv := &http.Server{Handler: http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		close(entered)
		<-finish
		order = append(order, "request")
	})}
	done := make(chan error, 1)
	go func() {
		done <- Serve(ctx, stop, srv, ln, connected, func() { order = append(order, "disconnect") })
	}()
	go func() {
		if resp, err := http.Get("http://" + ln.Addr().String()); err == nil {
			_ = resp.Body.Close()
		}
	}()
	<-entered
	stop()
	time.AfterFunc(100*time.Millisecond, func() { close(finish) })
	if err := waitServe(t, done); err != nil {
		t.Errorf("un apagado pedido no es un error: %v", err)
	}
	if len(order) != 2 || order[0] != "request" || order[1] != "disconnect" {
		t.Errorf("orden = %v, want [request disconnect]", order)
	}
}

func TestServeResultadoDeConnect(t *testing.T) {
	boom := errors.New("boom")
	for name, tt := range map[string]struct{ connectErr, want error }{
		"fallo de conexion":           {boom, boom},
		"apagado durante la conexion": {context.Canceled, nil},
	} {
		t.Run(name, func(t *testing.T) {
			ln, err := Listen("127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			ctx, stop := context.WithCancel(context.Background())
			defer stop()
			disconnected := false
			err = Serve(ctx, stop, &http.Server{}, ln,
				func(context.Context) error { return tt.connectErr }, func() { disconnected = true })
			if !errors.Is(err, tt.want) || !disconnected {
				t.Errorf("err = %v (want %v), disconnected = %v", err, tt.want, disconnected)
			}
		})
	}
}
