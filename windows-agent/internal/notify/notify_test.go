package notify

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/watchdog"
)

func TestEscapeXMLAndUTF16LE(t *testing.T) {
	got := escapeXML(`A & B <tag> "q" 's'`)
	want := `A &amp; B &lt;tag&gt; &quot;q&quot; &apos;s&apos;`
	if got != want {
		t.Fatalf("escapeXML = %q, want %q", got, want)
	}
	b64 := encodeUTF16LEBase64("Hi")
	raw, err := base64.StdEncoding.DecodeString(b64)
	if err != nil {
		t.Fatal(err)
	}
	if string(raw) != "H\x00i\x00" {
		t.Fatalf("utf16le = %x", raw)
	}
}

func TestPostJSONSuccessAndError(t *testing.T) {
	var received map[string]any
	var ua string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ua = r.Header.Get("User-Agent")
		if r.URL.Path == "/fail" {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		if err := json.NewDecoder(r.Body).Decode(&received); err != nil {
			t.Errorf("decode failed: %v", err)
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer srv.Close()

	if err := postJSON(context.Background(), srv.URL+"/ok", map[string]any{"event": "stale"}); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if received["event"] != "stale" {
		t.Fatalf("unexpected body: %v", received)
	}
	if !strings.HasPrefix(ua, "wrg-host-agent/") {
		t.Fatalf("unexpected user-agent: %q", ua)
	}
	if err := postJSON(context.Background(), srv.URL+"/fail", map[string]any{"event": "stale"}); err == nil {
		t.Fatal("expected HTTP 502 error")
	}
}

func TestSendEventSkipsNoneAndNonHTTPS(t *testing.T) {
	SendEvent(context.Background(), watchdog.Config{
		DiscordWebhookURL: "http://insecure.local/hook",
		WebhookURL:        "http://insecure.local/hook",
	}, watchdog.Event{Kind: watchdog.EventNone})

	// Non-HTTPS URLs must be ignored cleanly without error or network call.
	SendEvent(context.Background(), watchdog.Config{
		ToastEnabled:      false,
		DiscordWebhookURL: "http://127.0.0.1:1/never",
		WebhookURL:        "http://127.0.0.1:1/never",
	}, watchdog.Event{Kind: watchdog.EventStale, Title: "T", Message: "M", Distro: "Ubuntu"})
}

func TestSendEventOverHTTPSDispatchesDiscordAndWebhook(t *testing.T) {
	var hits int
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	origClient := http.DefaultClient
	http.DefaultClient = srv.Client()
	defer func() { http.DefaultClient = origClient }()

	SendEvent(context.Background(), watchdog.Config{
		ToastEnabled:      false,
		DiscordWebhookURL: srv.URL + "/discord",
		WebhookURL:        srv.URL + "/hook",
	}, watchdog.Event{Kind: watchdog.EventStale, Title: "WSL Down", Message: "No heartbeat", Distro: "Ubuntu"})
	if hits != 2 {
		t.Fatalf("expected 2 HTTPS webhook hits, got %d", hits)
	}
}

func TestSanitizeAppIDAndDrainToastQueue(t *testing.T) {
	if got := sanitizeAppID("Custom.App_1!Main"); got != "Custom.App_1!Main" {
		t.Fatalf("unexpected sanitized appID: %q", got)
	}
	if got := sanitizeAppID("bad'; Remove-Item C:\\"); got != DefaultToastAppID {
		t.Fatalf("injection appID must fall back to default, got %q", got)
	}
	dir := t.TempDir()
	now := time.Unix(1790000000, 0)
	// Valid toast
	valid, _ := json.Marshal(ToastRequest{
		Schema:    1,
		CreatedAt: float64(now.Unix() - 5),
		Title:     "WSL Alert",
		Body:      "RAM low",
		AppID:     "My.App!Id",
	})
	_ = os.WriteFile(filepath.Join(dir, "01-valid.json"), valid, 0600)
	// Stale toast (>120s old)
	stale, _ := json.Marshal(ToastRequest{
		Schema:    1,
		CreatedAt: float64(now.Unix() - 300),
		Title:     "Old Alert",
		Body:      "Expired",
	})
	_ = os.WriteFile(filepath.Join(dir, "02-stale.json"), stale, 0600)
	// Corrupt file
	_ = os.WriteFile(filepath.Join(dir, "03-corrupt.json"), []byte("{not-json"), 0600)

	var dispatched []string
	count := DrainToastQueueWithSender(context.Background(), dir, watchdog.Config{
		ToastEnabled: true,
		ToastAppID:   DefaultToastAppID,
	}, now, func(_ context.Context, title, body, appID string) error {
		dispatched = append(dispatched, title+"|"+body+"|"+appID)
		return nil
	})
	if count != 1 || len(dispatched) != 1 || dispatched[0] != "WSL Alert|RAM low|My.App!Id" {
		t.Fatalf("unexpected dispatched toasts: count=%d dispatched=%v", count, dispatched)
	}
	remaining, _ := os.ReadDir(dir)
	if len(remaining) != 0 {
		t.Fatalf("expected toast queue drained completely, remaining=%d", len(remaining))
	}
}
