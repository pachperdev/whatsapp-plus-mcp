package app

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"path/filepath"
	"time"

	"modernc.org/sqlite"
	sqlite3 "modernc.org/sqlite/lib"
)

// ErrStoreInUse indica que otro proceso tiene tomada la misma sesión de WhatsApp.
var ErrStoreInUse = errors.New("otro bridge esta usando esta sesion")

// LockStore toma el bloqueo exclusivo del store: una sesión, un proceso. El puerto no
// alcanza como garantía: el mismo store puede abrirse en otra dirección, y al apagar el
// puerto se libera antes de cerrar la conexión a WhatsApp.
//
// El bloqueo es una transacción EXCLUSIVE sobre bridge.lock: funciona igual en todas las
// plataformas y el sistema operativo lo suelta si el proceso muere. Espera hasta wait
// porque en un reciclaje el proceso anterior puede estar terminando de desconectarse.
// Hay que llamar a release DESPUÉS de desconectar.
func LockStore(ctx context.Context, storeDir string, wait time.Duration) (release func(), err error) {
	path := filepath.ToSlash(filepath.Join(storeDir, "bridge.lock"))
	db, err := sql.Open("sqlite", "file:"+path+"?_pragma=busy_timeout(0)")
	if err != nil {
		return nil, fmt.Errorf("no se pudo abrir %s: %w", path, err)
	}
	// Se retiene la conexión: devolverla al pool podría cerrarla y soltar el bloqueo.
	conn, err := db.Conn(ctx)
	if err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("no se pudo abrir %s: %w", path, err)
	}
	release = func() {
		_ = conn.Close()
		_ = db.Close()
	}

	deadline := time.Now().Add(wait)
	for {
		_, err = conn.ExecContext(ctx, "BEGIN EXCLUSIVE")
		if err == nil {
			return release, nil
		}
		var sqlErr *sqlite.Error
		busy := errors.As(err, &sqlErr) && sqlErr.Code()&0xff == sqlite3.SQLITE_BUSY
		if !busy && ctx.Err() == nil {
			release()
			return nil, fmt.Errorf("no se pudo bloquear %s: %w", path, err)
		}
		if ctx.Err() == nil && time.Now().After(deadline) {
			release()
			return nil, fmt.Errorf("%w (%s)", ErrStoreInUse, storeDir)
		}
		select {
		case <-ctx.Done():
			release()
			return nil, ctx.Err()
		case <-time.After(100 * time.Millisecond):
		}
	}
}
