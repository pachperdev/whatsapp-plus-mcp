package main

import (
	"context"
	"errors"
	"net"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
)

// Un apagado pedido mientras client.Connect esta colgado (red que no responde) debe
// cortar la conexion en vez de esperar a que venza el dial.
func TestConnectSeCancelaDuranteElDial(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0") // proxy que acepta y nunca responde
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = ln.Close() }()
	container, err := sqlstore.New(context.Background(), "sqlite", "file:"+t.TempDir()+"/s.db?_pragma=foreign_keys(on)", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = container.Close() }()
	client := whatsmeow.NewClient(container.NewDevice(), nil)
	if err := client.SetProxyAddress("http://" + ln.Addr().String()); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- connect(ctx, client, nil) }()
	time.Sleep(300 * time.Millisecond)
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("err = %v, want context.Canceled", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("connect ignoro la cancelacion durante el dial")
	}
}

// Si el apagado se pidio durante el arranque no debe llegar a abrirse la conexion.
func TestConnectConApagadoPrevioNoConecta(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	// Con client nil, cualquier intento de conectar terminaria en panic.
	if err := connect(ctx, nil, nil); !errors.Is(err, context.Canceled) {
		t.Errorf("err = %v, want context.Canceled", err)
	}
}
