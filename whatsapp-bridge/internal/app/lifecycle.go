// Package app: ciclo de vida del proceso del bridge (instancia única y vinculación por
// QR). Vive fuera de main.go para poder testearse sin red ni una cuenta de WhatsApp.
package app

import (
	"context"
	"errors"
	"fmt"
	"net"
	"time"

	"go.mau.fi/whatsmeow"
)

// ErrPairingFailed indica que el canal QR terminó sin vincular el dispositivo.
var ErrPairingFailed = errors.New("la vinculacion por QR no se completo")

// QRSink recibe el estado del login por QR que publica /api/qr (lo implementa wa.Service).
type QRSink interface {
	SetQRCode(code string, timeout time.Duration)
	SetQRStatus(status string)
}

// Listen reserva el puerto del bridge. Es el mutex de instancia única: hay que llamarla
// ANTES de conectar a WhatsApp. Si otro bridge ya tiene el puerto, el proceso debe salir;
// seguir de largo abriría una segunda conexión con la misma sesión (StreamReplaced).
func Listen(addr string) (net.Listener, error) {
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return nil, fmt.Errorf("no se pudo reservar %s (¿ya hay otro bridge corriendo?): %w", addr, err)
	}
	return ln, nil
}

// WaitForPairing consume el canal QR hasta vincular, fallar o cancelarse ctx. Cada código
// se publica en sink y se entrega a show para mostrarlo en la terminal. Todo final sin
// éxito deja el estado en "timeout": es la señal con la que el supervisor recicla.
func WaitForPairing(ctx context.Context, qrChan <-chan whatsmeow.QRChannelItem, sink QRSink, show func(code string)) error {
	last := "canal cerrado"
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case evt, ok := <-qrChan:
			if !ok {
				// Al cancelar ctx whatsmeow tambien cierra el canal: manda la cancelacion.
				if ctx.Err() != nil {
					return ctx.Err()
				}
				sink.SetQRStatus("timeout")
				return fmt.Errorf("%w: %s", ErrPairingFailed, last)
			}
			switch evt.Event {
			case whatsmeow.QRChannelEventCode:
				sink.SetQRCode(evt.Code, evt.Timeout)
				show(evt.Code)
			case whatsmeow.QRChannelSuccess.Event:
				sink.SetQRStatus("success")
				return nil
			default:
				// Algunos eventos no son terminales (p. ej. escaneo sin multidispositivo):
				// se recuerda el motivo y decide el cierre del canal.
				last = evt.Event
				if evt.Error != nil {
					last = fmt.Sprintf("%s: %v", evt.Event, evt.Error)
				}
			}
		}
	}
}
