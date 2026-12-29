package app

import (
	"context"
	"errors"
	"net"
	"reflect"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
)

// fakeSink registra lo que el flujo de pairing publica hacia /api/qr.
type fakeSink struct {
	codes    []string
	statuses []string
}

func (f *fakeSink) SetQRCode(code string, _ time.Duration) { f.codes = append(f.codes, code) }
func (f *fakeSink) SetQRStatus(status string)              { f.statuses = append(f.statuses, status) }

// Un segundo bridge sobre el mismo puerto debe fallar ANTES de conectar a WhatsApp.
func TestListenPuertoOcupadoFalla(t *testing.T) {
	first, err := Listen("127.0.0.1:0")
	if err != nil {
		t.Fatalf("primer Listen: %v", err)
	}
	defer func() { _ = first.Close() }()

	second, err := Listen(first.Addr().String())
	if err == nil {
		_ = second.Close()
		t.Fatal("el segundo Listen sobre el mismo puerto debe fallar")
	}
	var opErr *net.OpError
	if !errors.As(err, &opErr) {
		t.Errorf("el error debe envolver la causa de red, got %v", err)
	}
}

func TestWaitForPairing(t *testing.T) {
	code := whatsmeow.QRChannelItem{Event: "code", Code: "QR1", Timeout: time.Minute}

	tests := []struct {
		name     string
		items    []whatsmeow.QRChannelItem
		wantErr  bool
		statuses []string
	}{
		{"escaneo exitoso", []whatsmeow.QRChannelItem{code, whatsmeow.QRChannelSuccess}, false, []string{"success"}},
		{"codigos agotados", []whatsmeow.QRChannelItem{code, whatsmeow.QRChannelTimeout}, true, []string{"timeout"}},
		{"error terminal cierra el canal", []whatsmeow.QRChannelItem{code, whatsmeow.QRChannelClientOutdated}, true, []string{"timeout"}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ch := make(chan whatsmeow.QRChannelItem, len(tt.items))
			for _, it := range tt.items {
				ch <- it
			}
			close(ch)
			sink := &fakeSink{}
			var shown []string
			err := WaitForPairing(context.Background(), ch, sink, func(c string) { shown = append(shown, c) })
			if (err != nil) != tt.wantErr {
				t.Fatalf("err = %v, wantErr %v", err, tt.wantErr)
			}
			if !reflect.DeepEqual(sink.statuses, tt.statuses) {
				t.Errorf("statuses = %v, want %v", sink.statuses, tt.statuses)
			}
			if !reflect.DeepEqual(sink.codes, []string{"QR1"}) || !reflect.DeepEqual(shown, []string{"QR1"}) {
				t.Errorf("codes = %v, shown = %v", sink.codes, shown)
			}
		})
	}
}

// /api/shutdown durante el modo QR debe cortar la espera sin aguardar a que venza el codigo.
func TestWaitForPairingSeCancela(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- WaitForPairing(ctx, make(chan whatsmeow.QRChannelItem), &fakeSink{}, func(string) {})
	}()
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Errorf("err = %v, want context.Canceled", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("WaitForPairing ignoro la cancelacion")
	}
}

// Al cancelar, whatsmeow cierra el canal a la vez: no debe reportarse como fallo de QR.
func TestWaitForPairingCancelacionGanaAlCierreDelCanal(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	ch := make(chan whatsmeow.QRChannelItem)
	close(ch)
	for range 50 { // select elige al azar entre casos listos
		if err := WaitForPairing(ctx, ch, &fakeSink{}, func(string) {}); !errors.Is(err, context.Canceled) {
			t.Fatalf("err = %v, want context.Canceled", err)
		}
	}
}
