package main

import (
	"encoding/json"
	"os"
	"testing"
)

func TestWindowsInstallerOrigin(t *testing.T) {
	for name, want := range map[string]string{
		"mosswork-default (2).exe":                                     "",
		"mosswork-company-windows-amd64-" + desktopVersion + ".exe":    "",
		"员工安装包.exe":                                                    "",
		"mosswork-Q+.company.exe":                                      "",
		"mosswork-Lw==.company.exe":                                    "",
		"mosswork-YQ.company.exe":                                      "",
		"mosswork-aHR0cHM6Ly9haXdvcmsuc2hhbmhhaW9wYy5jb20.company.exe": "https://aiwork.shanhaiopc.com",
		"mosswork-aHR0cHM6Ly_kuIAuZXhhbXBsZQ.company (12).exe":         "https://一.example",
		"mosswork-aHR0cHM6Ly9hYuS-gGEuZXhhbXBsZQ.company-2.EXE":        "https://ab侀a.example",
	} {
		if got := windowsInstallerOrigin(name); got != want {
			t.Errorf("%s: got %q, want %q", name, got, want)
		}
	}
}

func TestWindowsInstallerPreferences(t *testing.T) {
	t.Setenv("MOSSWORK_HOME", t.TempDir())
	renamed := windowsInstallerOrigin("员工安装包.exe")
	if err := writeInstallerOrigin(renamed); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(settingsPath()); !os.IsNotExist(err) {
		t.Fatalf("renamed installer should leave fresh settings absent: %v", err)
	}
	original := []byte(`{"companyUrl":"https://old.example","companyRemember":true,"companyAccountLogin":true,"extra":7}`)
	if err := os.WriteFile(settingsPath(), original, 0600); err != nil {
		t.Fatal(err)
	}
	for _, origin := range []string{renamed, "https://old.example", "https://new.example"} {
		if err := writeInstallerOrigin(origin); err != nil {
			t.Fatal(err)
		}
		b, err := os.ReadFile(settingsPath())
		if err != nil {
			t.Fatal(err)
		}
		var prefs map[string]any
		if err = json.Unmarshal(b, &prefs); err != nil {
			t.Fatal(err)
		}
		if origin == "" {
			if string(b) != string(original) {
				t.Fatal("renamed installer changed preferences")
			}
			continue
		}
		same := origin == "https://old.example"
		if prefs["companyUrl"] != origin || prefs["connectionMode"] != "company" || prefs["companyAccountLogin"] != same || prefs["companyRemember"] != same || prefs["extra"] != float64(7) {
			t.Errorf("preferences: %s", b)
		}
	}
}
