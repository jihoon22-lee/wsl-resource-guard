package collector

import "testing"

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
