package collector

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestGPUNumber(t *testing.T) {
	for _, field := range []string{"NaN", "inf", "-Infinity", "1e999", "N/A", ""} {
		if gpuNumber(field) != nil {
			t.Errorf("expected unavailable metric for %q", field)
		}
	}
	for field, want := range map[string]float64{"0": 0, " 42.5 ": 42.5} {
		if got := gpuNumber(field); got == nil || *got != want {
			t.Errorf("expected %v for %q", want, field)
		}
	}
}

func TestReadWSLConfigAndTruncation(t *testing.T) {
	if got := ReadWSLConfig(""); got != "" {
		t.Fatalf("expected empty for blank profile, got %q", got)
	}
	dir := t.TempDir()
	if got := ReadWSLConfig(dir); got != "" {
		t.Fatalf("expected empty for missing file, got %q", got)
	}
	lines := make([]string, 250)
	for i := range lines {
		lines[i] = "memory=8GB"
	}
	if err := os.WriteFile(filepath.Join(dir, ".wslconfig"), []byte(strings.Join(lines, "\n")), 0600); err != nil {
		t.Fatal(err)
	}
	got := ReadWSLConfig(dir)
	if count := len(strings.Split(got, "\n")); count != 200 {
		t.Fatalf("expected 200 lines cap, got %d", count)
	}
}

func TestCollectStubProducesSchema1(t *testing.T) {
	p, err := Collect(context.Background(), &CachedSlow{})
	if err != nil {
		t.Fatal(err)
	}
	if p.Schema != 1 || p.Source != "windows-agent" || p.ObservedAt <= 0 {
		t.Fatalf("unexpected payload header: %+v", p)
	}
}
