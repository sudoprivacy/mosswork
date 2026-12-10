package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestDatabasePoolLimit(t *testing.T) {
	secret := filepath.Join(t.TempDir(), "secret")
	if err := os.WriteFile(secret, []byte("01234567890123456789012345678901"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MOSSWORK_IM_IDENTITY_KEY_FILE", secret)
	t.Setenv("MOSSWORK_IM_CURSOR_KEY_FILE", secret)
	t.Setenv("MOSSWORK_IM_DATABASE_URL", "postgresql://test@localhost/test")
	t.Setenv("MOSSWORK_IM_POOL_MAX_CONNS", "8")
	cfg, err := Load()
	if err != nil || cfg.Resource.PoolMaxConns != 8 {
		t.Fatalf("pool configuration not applied: %v, %d", err, cfg.Resource.PoolMaxConns)
	}
	for _, invalid := range []string{"0", "65", "invalid"} {
		t.Setenv("MOSSWORK_IM_POOL_MAX_CONNS", invalid)
		if _, err := Load(); err == nil {
			t.Fatalf("accepted invalid pool limit %q", invalid)
		}
	}
}

func TestDatabaseURLFile(t *testing.T) {
	secret := filepath.Join(t.TempDir(), "secret")
	url := "postgresql://user:fixture@db.example:5555/chat?sslmode=verify-full"
	if err := os.WriteFile(secret, []byte(url+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MOSSWORK_IM_IDENTITY_KEY_FILE", secret)
	t.Setenv("MOSSWORK_IM_CURSOR_KEY_FILE", secret)
	t.Setenv("MOSSWORK_IM_DATABASE_URL_FILE", secret)
	t.Setenv("MOSSWORK_IM_DATABASE_URL", "")
	cfg, err := Load()
	if err != nil || cfg.DatabaseURL != url {
		t.Fatal("file-backed database connection failed")
	}
	t.Setenv("MOSSWORK_IM_DATABASE_URL", url)
	if _, err = Load(); err == nil {
		t.Fatal("accepted ambiguous database URL sources")
	}
}
