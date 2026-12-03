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
}
