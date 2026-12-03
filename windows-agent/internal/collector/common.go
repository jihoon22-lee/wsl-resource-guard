package collector

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
)

const AgentVersion = "0.4.0"

// CollectGPU queries nvidia-smi if available on the host; returns nil when no NVIDIA GPU is present.
func CollectGPU(ctx context.Context) *snapshot.GPUSnapshot {
	path, err := exec.LookPath("nvidia-smi")
	if err != nil {
		return nil
	}
	tctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	cmd := exec.CommandContext(
		tctx, path,
		"--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
		"--format=csv,noheader,nounits",
	)
	configureGPUCommand(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	if err := cmd.Run(); err != nil {
		return &snapshot.GPUSnapshot{Status: "error", Error: err.Error()}
	}
	var devices []snapshot.GPUDevice
	for _, rawLine := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		line := strings.TrimSpace(rawLine)
		if line == "" {
			continue
		}
		parts := strings.Split(line, ",")
		if len(parts) < 5 {
			continue
		}
		dev := snapshot.GPUDevice{Name: strings.TrimSpace(parts[0])}
		if v, err := strconv.ParseFloat(strings.TrimSpace(parts[1]), 64); err == nil {
			dev.UtilPercent = snapshot.F64Ptr(v)
		}
		if v, err := strconv.ParseFloat(strings.TrimSpace(parts[2]), 64); err == nil {
			dev.MemoryUsedMiB = snapshot.F64Ptr(v)
		}
		if v, err := strconv.ParseFloat(strings.TrimSpace(parts[3]), 64); err == nil {
			dev.MemoryTotalMiB = snapshot.F64Ptr(v)
		}
		if v, err := strconv.ParseFloat(strings.TrimSpace(parts[4]), 64); err == nil {
			dev.TemperatureC = snapshot.F64Ptr(v)
		}
		devices = append(devices, dev)
	}
	if len(devices) == 0 {
		return nil
	}
	return &snapshot.GPUSnapshot{Status: "ok", Devices: devices}
}

// ReadWSLConfig reads up to 200 lines of ~/.wslconfig from userProfile if present.
func ReadWSLConfig(userProfile string) string {
	if userProfile == "" {
		return ""
	}
	raw, err := os.ReadFile(filepath.Join(userProfile, ".wslconfig"))
	if err != nil {
		return ""
	}
	lines := strings.Split(string(raw), "\n")
	if len(lines) > 200 {
		lines = lines[:200]
	}
	return strings.Join(lines, "\n")
}
