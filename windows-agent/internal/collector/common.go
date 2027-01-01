package collector

import (
	"bytes"
	"context"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
)

const AgentVersion = snapshot.AgentVersion

// Commit counters are system-wide page counts. A failed or invalid query
// leaves all three unavailable, independently of physical RAM collection.
func setCommit(mem *snapshot.MemoryInfo, used, limit, peak, page uint64) {
	if page == 0 || limit == 0 || used > math.MaxInt64/page || limit > math.MaxInt64/page || peak > math.MaxInt64/page {
		return
	}
	mem.Committed = snapshot.U64Ptr(used * page)
	mem.CommitLimit = snapshot.U64Ptr(limit * page)
	mem.CommitPeak = snapshot.U64Ptr(peak * page)
	mem.CommitSource = "performance_info"
}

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
		devices = append(devices, snapshot.GPUDevice{
			Name:           strings.TrimSpace(parts[0]),
			UtilPercent:    gpuNumber(parts[1]),
			MemoryUsedMiB:  gpuNumber(parts[2]),
			MemoryTotalMiB: gpuNumber(parts[3]),
			TemperatureC:   gpuNumber(parts[4]),
		})
	}
	if len(devices) == 0 {
		return nil
	}
	return &snapshot.GPUSnapshot{Status: "ok", Devices: devices}
}

func gpuNumber(field string) *float64 {
	value, err := strconv.ParseFloat(strings.TrimSpace(field), 64)
	if err != nil || math.IsNaN(value) || math.IsInf(value, 0) {
		return nil
	}
	return &value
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
