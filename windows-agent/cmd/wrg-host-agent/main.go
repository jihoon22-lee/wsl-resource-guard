package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/collector"
	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/notify"
	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/watchdog"
)

type AgentConfig struct {
	IntervalSeconds int `json:"interval_seconds"`
	watchdog.Config
}

func defaultDataDir() string {
	if base := os.Getenv("LOCALAPPDATA"); base != "" {
		return filepath.Join(base, "wsl-resource-guard")
	}
	if home, err := os.UserHomeDir(); err == nil {
		return filepath.Join(home, ".local", "state", "wrg-host-agent")
	}
	return "."
}

func loadConfig(path string) AgentConfig {
	cfg := AgentConfig{
		IntervalSeconds: 15,
		Config: watchdog.Config{
			Enabled:            true,
			TimeoutSeconds:     180,
			ResumeGraceSeconds: 120,
			ToastEnabled:       true,
			ToastAppID:         notify.DefaultToastAppID,
		},
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		if !os.IsNotExist(err) {
			log.Printf("cannot read agent configuration: %v; using defaults", err)
		}
		return cfg
	}
	parsed := cfg
	if err := json.Unmarshal(bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf}), &parsed); err != nil {
		log.Print("invalid agent configuration; using defaults")
		return cfg
	}
	cfg = parsed
	if cfg.IntervalSeconds < 5 {
		cfg.IntervalSeconds = 5
	}
	if cfg.IntervalSeconds > 300 {
		cfg.IntervalSeconds = 300
	}
	return cfg
}

func main() {
	once := flag.Bool("once", false, "Collect one snapshot and exit")
	dirFlag := flag.String("dir", "", "Shared data directory (defaults to %LOCALAPPDATA%\\wsl-resource-guard)")
	intervalFlag := flag.Int("interval", 0, "Override collection interval in seconds")
	showVersion := flag.Bool("version", false, "Print version and exit")
	flag.Parse()

	if *showVersion {
		fmt.Printf("wrg-host-agent %s\n", collector.AgentVersion)
		return
	}

	dataDir := *dirFlag
	if dataDir == "" {
		dataDir = defaultDataDir()
	}
	configPath := filepath.Join(dataDir, "agent-config.json")
	cfg := loadConfig(configPath)
	if *intervalFlag >= 5 {
		cfg.IntervalSeconds = *intervalFlag
	}
	var configModTime time.Time
	if info, err := os.Stat(configPath); err == nil {
		configModTime = info.ModTime()
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	snapshotPath := filepath.Join(dataDir, "host-snapshot.json")
	heartbeatPath := filepath.Join(dataDir, "wsl-heartbeat.json")
	toastQueueDir := filepath.Join(dataDir, "toast-queue")
	slow := &collector.CachedSlow{}
	wd := watchdog.New(cfg.Config)
	started := time.Now()

	reloadConfigIfChanged := func(ticker *time.Ticker) {
		info, err := os.Stat(configPath)
		if err != nil || info.ModTime().Equal(configModTime) {
			return
		}
		configModTime = info.ModTime()
		next := loadConfig(configPath)
		if *intervalFlag >= 5 {
			next.IntervalSeconds = *intervalFlag
		}
		if next.IntervalSeconds != cfg.IntervalSeconds && ticker != nil {
			ticker.Reset(time.Duration(next.IntervalSeconds) * time.Second)
		}
		cfg = next
		wd.UpdateConfig(cfg.Config)
		log.Printf("reloaded agent configuration interval=%ds watchdog=%v", cfg.IntervalSeconds, cfg.Enabled)
	}

	runOnce := func() error {
		payload, err := collector.Collect(ctx, slow)
		if err != nil {
			return err
		}
		if err := snapshot.WriteAtomic(snapshotPath, payload); err != nil {
			return err
		}
		hb, _ := watchdog.ReadHeartbeat(heartbeatPath)
		if ev := wd.Evaluate(time.Now(), time.Since(started), hb); ev.Kind != watchdog.EventNone {
			log.Printf("watchdog event=%s distro=%s", ev.Kind, ev.Distro)
			notify.SendEvent(ctx, cfg.Config, ev)
		}
		return nil
	}

	if err := runOnce(); err != nil {
		if *once {
			log.Fatalf("collect failed: %v", err)
		}
		log.Printf("initial collect failed (will retry): %v", err)
	}
	if *once {
		return
	}

	log.Printf("wrg-host-agent %s started dir=%s interval=%ds watchdog=%v",
		collector.AgentVersion, dataDir, cfg.IntervalSeconds, cfg.Enabled)

	ticker := time.NewTicker(time.Duration(cfg.IntervalSeconds) * time.Second)
	defer ticker.Stop()
	toastTicker := time.NewTicker(2 * time.Second)
	defer toastTicker.Stop()

	for {
		select {
		case <-ctx.Done():
			log.Printf("wrg-host-agent shutting down")
			return
		case <-toastTicker.C:
			notify.DrainToastQueue(ctx, toastQueueDir, cfg.Config)
		case <-ticker.C:
			reloadConfigIfChanged(ticker)
			if err := runOnce(); err != nil {
				log.Printf("collect error: %v", err)
			}
			notify.DrainToastQueue(ctx, toastQueueDir, cfg.Config)
		}
	}
}
