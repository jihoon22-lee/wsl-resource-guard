package notify

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os/exec"
	"runtime"
	"strings"
	"time"
	"unicode/utf16"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/watchdog"
)

func SendEvent(ctx context.Context, cfg watchdog.Config, ev watchdog.Event) {
	if ev.Kind == watchdog.EventNone {
		return
	}
	if cfg.ToastEnabled && runtime.GOOS == "windows" {
		if err := sendWindowsToast(ctx, ev.Title, ev.Message); err != nil {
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

func sendWindowsToast(ctx context.Context, title, body string) error {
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
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.WindowsTerminal_8wekyb3d8bbwe!App')
$notifier.Show($toast)
`, strings.ReplaceAll(xmlStr, "'", "''"))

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
