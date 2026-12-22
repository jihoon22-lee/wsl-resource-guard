package watchdog

import (
	"encoding/json"
	"fmt"
	"os"
	"time"
)

type Heartbeat struct {
	Schema          int     `json:"schema"`
	Timestamp       float64 `json:"timestamp"`
	Distro          string  `json:"distro"`
	Severity        string  `json:"severity"`
	IntervalSeconds int     `json:"interval_seconds"`
}

type Config struct {
	Enabled            bool   `json:"watchdog_enabled"`
	TimeoutSeconds     int    `json:"watchdog_timeout_seconds"`
	ResumeGraceSeconds int    `json:"resume_grace_seconds"`
	DiscordWebhookURL  string `json:"discord_webhook_url"`
	WebhookURL         string `json:"webhook_url"`
	ToastEnabled       bool   `json:"toast_enabled"`
	ToastAppID         string `json:"toast_app_id"`
}

type EventKind string

const (
	EventNone      EventKind = ""
	EventStale     EventKind = "stale"
	EventRecovered EventKind = "recovered"
)

type Event struct {
	Kind    EventKind
	Title   string
	Message string
	Distro  string
}

type State struct {
	cfg              Config
	seenHealthy      bool
	alerting         bool
	lastDistro       string
	lastWall         time.Time
	lastMono         time.Duration
	resumeGraceUntil time.Time
}

func New(cfg Config) *State {
	if cfg.TimeoutSeconds < 30 {
		cfg.TimeoutSeconds = 180
	}
	if cfg.ResumeGraceSeconds < 10 {
		cfg.ResumeGraceSeconds = 120
	}
	return &State{cfg: cfg}
}

func (s *State) UpdateConfig(cfg Config) {
	if cfg.TimeoutSeconds < 30 {
		cfg.TimeoutSeconds = 180
	}
	if cfg.ResumeGraceSeconds < 10 {
		cfg.ResumeGraceSeconds = 120
	}
	s.cfg = cfg
}

func ReadHeartbeat(path string) (*Heartbeat, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var hb Heartbeat
	if err := json.Unmarshal(raw, &hb); err != nil {
		return nil, err
	}
	if hb.Timestamp <= 0 {
		return nil, fmt.Errorf("invalid heartbeat timestamp")
	}
	return &hb, nil
}

// Evaluate advances the watchdog state machine.
// monoElapsed is monotonic duration since agent startup, used to detect Windows sleep/resume jumps.
func (s *State) Evaluate(now time.Time, monoElapsed time.Duration, hb *Heartbeat) Event {
	if !s.cfg.Enabled {
		return Event{}
	}
	// Detect sleep/hibernate resume: wall clock jumped far ahead of monotonic clock.
	if !s.lastWall.IsZero() {
		wallDelta := now.Sub(s.lastWall)
		monoDelta := monoElapsed - s.lastMono
		if wallDelta > monoDelta+30*time.Second {
			s.resumeGraceUntil = now.Add(time.Duration(s.cfg.ResumeGraceSeconds) * time.Second)
		}
	}
	s.lastWall = now
	s.lastMono = monoElapsed

	if hb != nil && hb.Distro != "" {
		s.lastDistro = hb.Distro
	}
	distro := s.lastDistro
	if distro == "" {
		distro = "WSL"
	}

	timeout := time.Duration(s.cfg.TimeoutSeconds) * time.Second
	fresh := false
	if hb != nil {
		age := now.Sub(time.Unix(int64(hb.Timestamp), 0))
		fresh = age >= -60*time.Second && age <= timeout
	}

	if fresh {
		s.seenHealthy = true
		if s.alerting {
			s.alerting = false
			return Event{
				Kind:    EventRecovered,
				Distro:  distro,
				Title:   fmt.Sprintf("WSL 복구됨 (%s)", distro),
				Message: fmt.Sprintf("%s Resource Guard 하트비트가 정상 재개됐습니다.", distro),
			}
		}
		return Event{}
	}

	// Never alert before observing at least one healthy heartbeat, or during post-sleep grace.
	if !s.seenHealthy || (!s.resumeGraceUntil.IsZero() && now.Before(s.resumeGraceUntil)) {
		return Event{}
	}

	if !s.alerting {
		s.alerting = true
		ageDesc := fmt.Sprintf("%d초 이상", s.cfg.TimeoutSeconds)
		if hb != nil {
			age := int(now.Sub(time.Unix(int64(hb.Timestamp), 0)).Seconds())
			if age > 0 {
				ageDesc = fmt.Sprintf("%d초", age)
			}
		}
		return Event{
			Kind:    EventStale,
			Distro:  distro,
			Title:   fmt.Sprintf("WSL 응답 없음 (%s)", distro),
			Message: fmt.Sprintf("%s Resource Guard 하트비트가 %s 동안 갱신되지 않았습니다. WSL 정지 또는 중단을 확인하세요.", distro, ageDesc),
		}
	}
	return Event{}
}
