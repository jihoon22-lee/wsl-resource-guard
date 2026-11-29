package watchdog

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestWatchdogStaleAndRecovery(t *testing.T) {
	base := time.Unix(1700000000, 0)
	wd := New(Config{Enabled: true, TimeoutSeconds: 180, ResumeGraceSeconds: 120})

	// Never alerts before seeing a healthy heartbeat.
	if ev := wd.Evaluate(base, 0, nil); ev.Kind != EventNone {
		t.Fatalf("unexpected alert before first healthy heartbeat: %+v", ev)
	}

	// Healthy heartbeat observed.
	hb := &Heartbeat{Schema: 1, Timestamp: float64(base.Unix()), Distro: "Ubuntu-24.04", Severity: "normal"}
	if ev := wd.Evaluate(base.Add(15*time.Second), 15*time.Second, hb); ev.Kind != EventNone {
		t.Fatalf("unexpected alert on healthy heartbeat: %+v", ev)
	}

	// Still within 180s timeout.
	if ev := wd.Evaluate(base.Add(150*time.Second), 150*time.Second, hb); ev.Kind != EventNone {
		t.Fatalf("unexpected alert within timeout: %+v", ev)
	}

	// Exceeds 180s timeout -> fires stale event once.
	ev := wd.Evaluate(base.Add(200*time.Second), 200*time.Second, hb)
	if ev.Kind != EventStale || ev.Distro != "Ubuntu-24.04" {
		t.Fatalf("expected stale event, got %+v", ev)
	}

	// Repeated stale tick does NOT spam duplicate alerts.
	if ev2 := wd.Evaluate(base.Add(220*time.Second), 220*time.Second, hb); ev2.Kind != EventNone {
		t.Fatalf("expected no duplicate alert, got %+v", ev2)
	}

	// Fresh heartbeat resumes -> fires recovered event once.
	hb2 := &Heartbeat{Schema: 1, Timestamp: float64(base.Add(235 * time.Second).Unix()), Distro: "Ubuntu-24.04"}
	rec := wd.Evaluate(base.Add(240*time.Second), 240*time.Second, hb2)
	if rec.Kind != EventRecovered {
		t.Fatalf("expected recovered event, got %+v", rec)
	}
}

func TestWatchdogSleepResumeGrace(t *testing.T) {
	base := time.Unix(1700000000, 0)
	wd := New(Config{Enabled: true, TimeoutSeconds: 180, ResumeGraceSeconds: 120})

	hb := &Heartbeat{Schema: 1, Timestamp: float64(base.Unix()), Distro: "Ubuntu-24.04"}
	wd.Evaluate(base.Add(10*time.Second), 10*time.Second, hb)

	// Simulate Windows sleeping for 1 hour: wall clock jumps +3600s, monotonic only +15s.
	wakeWall := base.Add(3610 * time.Second)
	wakeMono := 25 * time.Second
	if ev := wd.Evaluate(wakeWall, wakeMono, hb); ev.Kind != EventNone {
		t.Fatalf("sleep resume should enter grace window, got %+v", ev)
	}
	// Still inside 120s grace window.
	if ev := wd.Evaluate(wakeWall.Add(60*time.Second), wakeMono+60*time.Second, hb); ev.Kind != EventNone {
		t.Fatalf("should stay suppressed inside grace window, got %+v", ev)
	}
	// After 120s grace window without new heartbeat -> now alerts.
	ev := wd.Evaluate(wakeWall.Add(130*time.Second), wakeMono+130*time.Second, hb)
	if ev.Kind != EventStale {
		t.Fatalf("expected stale alert after grace window, got %+v", ev)
	}
}

func TestReadHeartbeat(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "wsl-heartbeat.json")
	if err := os.WriteFile(path, []byte(`{"schema":1,"timestamp":1700000100,"distro":"Ubuntu"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	hb, err := ReadHeartbeat(path)
	if err != nil {
		t.Fatalf("ReadHeartbeat failed: %v", err)
	}
	if hb.Distro != "Ubuntu" || hb.Timestamp != 1700000100 {
		t.Fatalf("unexpected heartbeat: %+v", hb)
	}
}
