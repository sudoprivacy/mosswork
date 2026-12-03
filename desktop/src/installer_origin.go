package main

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"unicode/utf8"

	"mosswork.desktop/internal/company"
)

var installerCopySuffix = regexp.MustCompile(`(?: \([0-9]+\)|-[0-9]+)$`)

func windowsInstallerOrigin(name string) string {
	ext := filepath.Ext(name)
	if !strings.EqualFold(ext, ".exe") {
		return ""
	}
	stem := installerCopySuffix.ReplaceAllString(strings.TrimSuffix(name, ext), "")
	token, ok := strings.CutPrefix(stem, "mosswork-")
	token, companyFile := strings.CutSuffix(token, ".company")
	if !ok || !companyFile || len(token) > 224 || strings.ContainsAny(token, "\r\n") {
		return ""
	}
	raw, err := base64.RawURLEncoding.Strict().DecodeString(token)
	if err != nil || !utf8.Valid(raw) {
		return ""
	}
	origin, err := company.BaseURL(string(raw))
	if err != nil || origin != string(raw) {
		return ""
	}
	return origin
}

// Preserve preferences written by older or newer clients when provisioning an installation.
func writeInstallerOrigin(origin string) error {
	if origin == "" {
		return nil
	}
	prefs := map[string]json.RawMessage{}
	data, err := os.ReadFile(settingsPath())
	switch {
	case err == nil:
		if err := json.Unmarshal(data, &prefs); err != nil || prefs == nil {
			return errors.New("cannot read desktop-settings.json")
		}
	case !errors.Is(err, os.ErrNotExist):
		return err
	}
	var previous string
	_ = json.Unmarshal(prefs["companyUrl"], &previous)
	if previous != origin {
		prefs["companyRemember"] = json.RawMessage("false")
		prefs["companyAccountLogin"] = json.RawMessage("false")
	}
	prefs["companyUrl"], _ = json.Marshal(origin)
	prefs["connectionMode"] = json.RawMessage(`"company"`)
	if err := os.MkdirAll(mossworkHome(), 0700); err != nil {
		return err
	}
	staged, err := os.CreateTemp(mossworkHome(), ".desktop-settings-*")
	if err != nil {
		return err
	}
	defer os.Remove(staged.Name())
	err = json.NewEncoder(staged).Encode(prefs)
	closeErr := staged.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(staged.Name(), settingsPath())
}
