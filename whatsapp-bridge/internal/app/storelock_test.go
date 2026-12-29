package app

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestLockStoreEsExclusivoPorSesion(t *testing.T) {
	ctx, dir := context.Background(), t.TempDir()
	release, err := LockStore(ctx, dir, 0)
	if err != nil {
		t.Fatalf("primer LockStore: %v", err)
	}
	if _, err := LockStore(ctx, dir, 0); !errors.Is(err, ErrStoreInUse) {
		t.Fatalf("segundo LockStore: err = %v, want ErrStoreInUse", err)
	}
	// Otra sesión no se ve afectada.
	other, err := LockStore(ctx, t.TempDir(), 0)
	if err != nil {
		t.Fatalf("otro store: %v", err)
	}
	other()

	release()
	again, err := LockStore(ctx, dir, 0)
	if err != nil {
		t.Fatalf("tras liberar: %v", err)
	}
	again()
}

// En un reciclaje el proceso nuevo arranca mientras el anterior termina: debe esperarlo.
func TestLockStoreEsperaAlAnterior(t *testing.T) {
	ctx, dir := context.Background(), t.TempDir()
	release, err := LockStore(ctx, dir, 0)
	if err != nil {
		t.Fatal(err)
	}
	time.AfterFunc(300*time.Millisecond, release)
	second, err := LockStore(ctx, dir, 5*time.Second)
	if err != nil {
		t.Fatalf("debe esperar a que se libere: %v", err)
	}
	second()
}

func TestLockStoreSeCancela(t *testing.T) {
	dir := t.TempDir()
	release, err := LockStore(context.Background(), dir, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	if _, err := LockStore(ctx, dir, time.Minute); !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("err = %v, want DeadlineExceeded", err)
	}
}
