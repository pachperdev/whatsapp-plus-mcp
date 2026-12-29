package wa

import (
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waCommon"
	waE2E "go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

// El history-sync debe extraer el mismo texto que la captura en vivo: captions,
// ubicaciones y mensajes envueltos, no solo texto plano.
func TestHandleHistorySyncExtraeElMismoTextoQueEnVivo(t *testing.T) {
	const chat = "5215551234567@s.whatsapp.net"
	ts := time.Date(2026, 7, 1, 10, 0, 0, 0, time.UTC)
	s := newTestService(t)
	// Con nombre guardado, GetChatName no necesita el cliente de WhatsApp.
	if err := s.Store.StoreChat(chat, "Ana", ts); err != nil {
		t.Fatal(err)
	}

	msgs := map[string]*waE2E.Message{
		"plano":     {Conversation: proto.String("hola")},
		"caption":   {ImageMessage: &waE2E.ImageMessage{Caption: proto.String("foto del viaje")}},
		"ubicacion": {LocationMessage: &waE2E.LocationMessage{Name: proto.String("Casa")}},
		"efimero": {EphemeralMessage: &waE2E.FutureProofMessage{
			Message: &waE2E.Message{Conversation: proto.String("temporal")}}},
	}
	want := map[string]string{
		"plano":     "hola",
		"caption":   "foto del viaje",
		"ubicacion": "📍 Ubicación: 0.000000, 0.000000 — Casa",
		"efimero":   "temporal",
	}

	var history []*waHistorySync.HistorySyncMsg
	for id, m := range msgs {
		history = append(history, &waHistorySync.HistorySyncMsg{Message: &waWeb.WebMessageInfo{
			Key:              &waCommon.MessageKey{ID: proto.String(id), FromMe: proto.Bool(false)},
			Message:          m,
			MessageTimestamp: proto.Uint64(uint64(ts.Unix())),
		}})
	}
	s.HandleHistorySync(&events.HistorySync{Data: &waHistorySync.HistorySync{
		Conversations: []*waHistorySync.Conversation{{ID: proto.String(chat), Messages: history}},
	}})

	for id, text := range want {
		var got string
		if err := s.Store.DB().QueryRow("SELECT content FROM messages WHERE id = ?", id).Scan(&got); err != nil {
			t.Errorf("%s: no se guardo: %v", id, err)
		} else if got != text {
			t.Errorf("%s: content = %q, want %q", id, got, text)
		}
	}
}
