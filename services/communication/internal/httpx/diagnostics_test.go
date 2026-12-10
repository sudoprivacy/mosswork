package httpx

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net/http/httptest"
	"strings"
	"testing"

	pkgerrors "github.com/pkg/errors"
)

func TestWriteErrorOfRetainsCauseInPrivateLogs(t *testing.T) {
	var output bytes.Buffer
	logger := slog.New(slog.NewJSONHandler(&output, nil))
	r := httptest.NewRequest("GET", "/test", nil)
	r.Header.Set("X-mosswork-Request-Id", "req-test")
	r = WithRequestID(r)
	ctx := r.Context()
	ctx = context.WithValue(ctx, ErrorLoggerKey, logger)
	r = r.WithContext(ctx)
	w := httptest.NewRecorder()
	WriteErrorOf(w, r, errors.New("pool blocked api_key=secret-sentinel"))
	if got := w.Header().Get("X-Request-Id"); got != "req-test" {
		t.Fatalf("request ID changed: %q", got)
	}
	text := output.String()
	if !strings.Contains(text, "pool blocked") || !strings.Contains(text, "stack") || !strings.Contains(text, "req-test") || strings.Contains(text, "secret-sentinel") {
		t.Fatalf("missing private diagnostics: %s", text)
	}
	if strings.Contains(w.Body.String(), "pool blocked") {
		t.Fatal("private error exposed")
	}
}

func databaseFailure() error {
	return pkgerrors.Wrap(ErrStorage, "database connection failed")
}

func TestOriginStackAndPublicErrorCodeSurviveWrapping(t *testing.T) {
	var output bytes.Buffer
	logger := slog.New(slog.NewJSONHandler(&output, nil))
	r := httptest.NewRequest("GET", "/test", nil)
	ctx := context.WithValue(r.Context(), ErrorLoggerKey, logger)
	r = r.WithContext(ctx)
	w := httptest.NewRecorder()
	WriteErrorOf(w, r, databaseFailure())
	if w.Code != ErrStorage.Status || !strings.Contains(w.Body.String(), ErrStorage.Code) {
		t.Fatal("stack wrapper changed the public error code or HTTP status")
	}
	text := output.String()
	if !strings.Contains(text, "error_origin") || !strings.Contains(text, "databaseFailure") {
		t.Fatalf("origin stack missing: %s", text)
	}
	if strings.Contains(w.Body.String(), "database connection failed") || strings.Contains(w.Body.String(), "databaseFailure") {
		t.Fatal("private error stack leaked into public response")
	}
}
