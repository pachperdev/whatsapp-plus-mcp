package wa

import (
	"testing"

	"go.mau.fi/whatsmeow/types"
)

func TestBlocklistContains(t *testing.T) {
	lid := types.JID{User: "111", Server: types.HiddenUserServer}
	pn := types.JID{User: "5215551234567", Server: types.DefaultUserServer}
	bl := &types.Blocklist{Items: []types.BlocklistItem{{LID: lid, PN: pn}}}

	tests := []struct {
		name string
		jids []types.JID
		want bool
	}{
		{"por LID", []types.JID{lid}, true},
		{"por numero", []types.JID{pn}, true},
		{"por la segunda identidad", []types.JID{{User: "999", Server: types.DefaultUserServer}, lid}, true},
		{"otro contacto", []types.JID{{User: "999", Server: types.HiddenUserServer}}, false},
		{"mismos digitos en otro server", []types.JID{{User: "111", Server: types.DefaultUserServer}}, false},
		{"identidad vacia no coincide", []types.JID{{}}, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := blocklistContains(bl, tt.jids...); got != tt.want {
				t.Errorf("got %v, want %v", got, tt.want)
			}
		})
	}
}
