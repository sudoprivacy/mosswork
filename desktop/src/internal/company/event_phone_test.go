package company

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestEventPhoneCaptchaAndSend(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/auth/phone/captcha":
			w.Write([]byte(`{"provider":"turnstile","site_key":"public"}`))
		case "/api/auth/phone/send-code":
			var body map[string]string
			if r.Method != "POST" || json.NewDecoder(r.Body).Decode(&body) != nil || body["phone"] != "13800138000" || body["purpose"] != "login" || body["captcha_token"] != "widget-response" {
				t.Fatal("Incorrect native SMS verification request")
			}
			w.Write([]byte(`{"next_send_in":45}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	client := NewClient(t.TempDir())
	config, err := client.PhoneCaptcha(context.Background(), server.URL)
	if err != nil || config.Provider != "turnstile" || config.ChallengeURL != server.URL+"/api/auth/phone/challenge" {
		t.Fatal(config, err)
	}
	cooldown, err := client.RequestPhoneCode(context.Background(), server.URL, "13800138000", "widget-response")
	if err != nil || cooldown != 45 {
		t.Fatal(cooldown, err)
	}
}

func TestEventPhoneCodeSharedCooldown(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusTooManyRequests)
		w.Write([]byte(`{"error":{"code":"SMS_RATE_LIMITED","details":{"retry_after_seconds":29}}}`))
	}))
	defer server.Close()
	client := NewClient(t.TempDir())
	_, err := client.RequestPhoneCode(context.Background(), server.URL, "13800138000", "mock-ok")
	var cooldown *PhoneCodeCooldown
	if !errors.As(err, &cooldown) || cooldown.Seconds != 29 {
		t.Fatal(err)
	}
}
