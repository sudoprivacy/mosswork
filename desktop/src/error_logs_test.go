package main

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestErrorLogLocationsIncludeEveryAccountWithoutCreatingFolders(t *testing.T) {
	home := t.TempDir()
	t.Setenv("MOSSWORK_HOME", home)
	paths := []string{
		filepath.Join(home, "company-runtime", "diagnostics"),
		filepath.Join(home, "company-runtime", "accounts", "account-a", "logs"),
		filepath.Join(home, "company-runtime", "accounts", "account-b", "logs"),
	}
	for _, path := range paths {
		if err := os.MkdirAll(path, 0700); err != nil {
			t.Fatal(err)
		}
	}
	locations, err := errorLogLocations()
	if err != nil {
		t.Fatal(err)
	}
	if len(locations) != 4 {
		t.Fatalf("expected Go, local server and both account log locations: %+v", locations)
	}
	for _, path := range paths {
		found := false
		for _, location := range locations {
			if location.Path == path && location.Exists {
				found = true
			}
		}
		if !found {
			t.Errorf("missing log location %s", path)
		}
	}
	if locations[1].Exists {
		t.Fatal("absent local server logs were reported as available")
	}
	if _, err := os.Stat(filepath.Join(home, "logs")); !os.IsNotExist(err) {
		t.Fatal("listing logs must not create a log directory")
	}
}

func TestErrorLogLocationsBeforeFirstRuntimeStart(t *testing.T) {
	t.Setenv("MOSSWORK_HOME", t.TempDir())
	locations, err := errorLogLocations()
	if err != nil || len(locations) != 2 || locations[0].Exists || locations[1].Exists {
		t.Fatalf("fresh installation should show absent log locations: %+v, %v", locations, err)
	}
}

func TestErrorLogBindingsRejectWindowlessCallers(t *testing.T) {
	app := &App{}
	if err := app.ShowErrorLogs(context.Background()); err == nil {
		t.Fatal("opened logs outside the About window")
	}
	if _, err := app.GetErrorLogLocations(context.Background()); err == nil {
		t.Fatal("listed local paths outside the log window")
	}
	if err := app.OpenErrorLogFolder(context.Background(), "desktop"); err == nil {
		t.Fatal("opened a folder outside the log window")
	}
}
