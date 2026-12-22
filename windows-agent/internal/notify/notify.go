package notify

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"time"
	"unicode/utf16"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/watchdog"
)

const (
	DefaultToastAppID    = "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"
	maxToastRequestBytes = 4096
	maxToastBatch        = 8
	toastMaxAgeSeconds   = 120.0
)

type ToastRequest struct {
	Schema    int     `json:"schema"`
	CreatedAt float64 `json:"created_at"`
	Title     string  `json:"title"`
	Body      string  `json:"body"`
	AppID     string  `json:"app_id"`
}

func sanitizeAppID(raw string) string {
	clean := strings.TrimSpace(raw)
	if clean == "" || len(clean) > 160 {
		return DefaultToastAppID
	}
	for _, r := range clean {
		ok := (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') ||
			r == '.' || r == '_' || r == '-' || r == '!' || r == ':' || r == '\\' || r == '{' || r == '}'
		if !ok {
			return DefaultToastAppID
		}
	}
	return clean
}

func truncateRunes(s string, max int) string {
	r := []rune(s)
	if len(r) <= max {
		return s
	}
	return string(r[:max])
}

func SendEvent(ctx context.Context, cfg watchdog.Config, ev watchdog.Event) {
	if ev.Kind == watchdog.EventNone {
		return
	}
	if cfg.ToastEnabled && runtime.GOOS == "windows" {
		if err := sendWindowsToast(ctx, ev.Title, ev.Message, cfg.ToastAppID); err != nil {
			log.Printf("watchdog toast notify failed: %v", err)
		}
	}
	if strings.HasPrefix(cfg.DiscordWebhookURL, "https://") {
		if err := postJSON(ctx, cfg.DiscordWebhookURL, map[string]any{
			"content": fmt.Sprintf("**%s**\n%s", ev.Title, ev.Message),
		}); err != nil {
			log.Printf("watchdog discord notify failed: %v", err)
		}
	}
	if strings.HasPrefix(cfg.WebhookURL, "https://") {
		if err := postJSON(ctx, cfg.WebhookURL, map[string]any{
			"event":   string(ev.Kind),
			"title":   ev.Title,
			"message": ev.Message,
			"distro":  ev.Distro,
			"time":    time.Now().UTC().Format(time.RFC3339),
		}); err != nil {
			log.Printf("watchdog webhook notify failed: %v", err)
		}
	}
}

// DrainToastQueue delivers queued WSL toast requests natively on Windows without WSL interop.
func DrainToastQueue(ctx context.Context, queueDir string, cfg watchdog.Config) int {
	if !cfg.ToastEnabled || runtime.GOOS != "windows" {
		return 0
	}
	return DrainToastQueueWithSender(ctx, queueDir, cfg, time.Now(), sendWindowsToast)
}

// DrainToastQueueWithSender is exported for cross-platform unit testing.
func DrainToastQueueWithSender(
	ctx context.Context,
	queueDir string,
	cfg watchdog.Config,
	now time.Time,
	sender func(ctx context.Context, title, body, appID string) error,
) int {
	entries, err := os.ReadDir(queueDir)
	if err != nil {
		return 0
	}
	var names []string
	for _, e := range entries {
		if !e.IsDir() && strings.HasSuffix(e.Name(), ".json") && !strings.HasPrefix(e.Name(), ".") {
			names = append(names, e.Name())
		}
	}
	if len(names) == 0 {
		return 0
	}
	sort.Strings(names)
	sent := 0
	nowUnix := float64(now.UnixNano()) / 1e9
	for _, name := range names {
		if sent >= maxToastBatch {
			break
		}
		fullPath := filepath.Join(queueDir, name)
		info, err := os.Stat(fullPath)
		if err != nil {
			continue
		}
		if info.Size() <= 0 || info.Size() > maxToastRequestBytes {
			_ = os.Remove(fullPath)
			continue
		}
		raw, err := os.ReadFile(fullPath)
		if err != nil {
			continue
		}
		var req ToastRequest
		if err := json.Unmarshal(bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf}), &req); err != nil || req.Schema != 1 {
			_ = os.Remove(fullPath)
			continue
		}
		age := nowUnix - req.CreatedAt
		if req.CreatedAt <= 0 || age > toastMaxAgeSeconds || age < -60.0 {
			_ = os.Remove(fullPath)
			continue
		}
		title := truncateRunes(strings.TrimSpace(req.Title), 120)
		body := truncateRunes(strings.TrimSpace(req.Body), 800)
		if title == "" && body == "" {
			_ = os.Remove(fullPath)
			continue
		}
		appID := req.AppID
		if strings.TrimSpace(appID) == "" {
			appID = cfg.ToastAppID
		}
		if err := sender(ctx, title, body, sanitizeAppID(appID)); err != nil {
			log.Printf("queued toast dispatch failed (%s): %v", name, err)
		} else {
			sent++
		}
		_ = os.Remove(fullPath)
	}
	return sent
}

func postJSON(ctx context.Context, url string, payload map[string]any) error {
	raw, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	tctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(tctx, http.MethodPost, url, bytes.NewReader(raw))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "wrg-host-agent/"+snapshot.AgentVersion)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("webhook status %d", resp.StatusCode)
	}
	return nil
}

func escapeXML(s string) string {
	r := strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", `"`, "&quot;", "'", "&apos;")
	return r.Replace(s)
}

func encodeUTF16LEBase64(s string) string {
	u16 := utf16.Encode([]rune(s))
	buf := make([]byte, len(u16)*2)
	for i, v := range u16 {
		buf[i*2] = byte(v)
		buf[i*2+1] = byte(v >> 8)
	}
	return base64.StdEncoding.EncodeToString(buf)
}

func sendWindowsToast(ctx context.Context, title, body, appID string) error {
	safeAppID := sanitizeAppID(appID)
	xmlStr := fmt.Sprintf(
		`<toast><visual><binding template="ToastGeneric"><text>%s</text><text>%s</text></binding></visual></toast>`,
		escapeXML(title),
		escapeXML(body),
	)
	script := fmt.Sprintf(`
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('%s')
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('%s')
$notifier.Show($toast)
`, strings.ReplaceAll(xmlStr, "'", "''"), strings.ReplaceAll(safeAppID, "'", "''"))

	tctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(
		tctx, "powershell.exe",
		"-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
		"-EncodedCommand", encodeUTF16LEBase64(script),
	)
	configureToastCommand(cmd)
	return cmd.Run()
}
