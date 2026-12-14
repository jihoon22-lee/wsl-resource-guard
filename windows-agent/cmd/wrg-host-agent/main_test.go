package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestLoadConfig(t *testing.T) {
	path := filepath.Join(t.TempDir(), "agent-config.json")
	defaults := loadConfig(path)
	for _, prefix := range []string{"", "\xef\xbb\xbf"} {
		if err := os.WriteFile(path, []byte(prefix+`{"interval_seconds":7,"watchdog_enabled":false}`), 0600); err != nil {
			t.Fatal(err)
		}
		cfg := loadConfig(path)
		if cfg.IntervalSeconds != 7 || cfg.Enabled || cfg.TimeoutSeconds != defaults.TimeoutSeconds {
			t.Fatalf("unexpected settings for prefix %q", prefix)
		}
	}
	if err := os.WriteFile(path, []byte(`{"interval_seconds":7,"watchdog_enabled":"bad"}`), 0600); err != nil {
		t.Fatal(err)
	}
	if got := loadConfig(path); got != defaults {
		t.Fatal("invalid config applied a partial override")
	}
	if err := os.WriteFile(path, []byte(`{"interval_seconds":1}`), 0600); err != nil {
		t.Fatal(err)
	}
	if got := loadConfig(path); got.IntervalSeconds != 5 {
		t.Fatalf("expected lower clamp 5, got %d", got.IntervalSeconds)
	}
	if err := os.WriteFile(path, []byte(`{"interval_seconds":999}`), 0600); err != nil {
		t.Fatal(err)
	}
	if got := loadConfig(path); got.IntervalSeconds != 300 {
		t.Fatalf("expected upper clamp 300, got %d", got.IntervalSeconds)
	}
}

func TestDefaultDataDir(t *testing.T) {
	t.Setenv("LOCALAPPDATA", "/tmp/localapp")
	if got := defaultDataDir(); got != filepath.Join("/tmp/localapp", "wsl-resource-guard") {
		t.Fatalf("unexpected defaultDataDir: %q", got)
	}
}
