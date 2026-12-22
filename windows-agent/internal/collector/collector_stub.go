//go:build !windows

package collector

import (
	"context"
	"os/exec"
	"time"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
)

type CachedSlow struct {
	At      time.Time
	WSLList string
	Lxss    []snapshot.LxssEntry
	OSBuild string
	GPUAt   time.Time
	GPU     *snapshot.GPUSnapshot
}

func configureGPUCommand(_ *exec.Cmd) {}

func Collect(ctx context.Context, slow *CachedSlow) (*snapshot.Payload, error) {
	now := time.Now()
	var gpu *snapshot.GPUSnapshot
	if slow == nil || slow.GPUAt.IsZero() || time.Since(slow.GPUAt) >= 60*time.Second {
		gpu = CollectGPU(ctx)
		if slow != nil {
			slow.GPUAt = now
			slow.GPU = gpu
		}
	} else {
		gpu = slow.GPU
	}
	return &snapshot.Payload{
		Schema:       snapshot.SchemaVersion,
		Source:       "windows-agent",
		AgentVersion: AgentVersion,
		ObservedAt:   float64(now.UnixNano()) / 1e9,
		Pagefile:     []snapshot.PagefileInfo{},
		Vmmem:        []snapshot.VmmemProc{},
		Top:          []snapshot.TopProc{},
		Volumes:      []snapshot.VolumeInfo{},
		Lxss:         []snapshot.LxssEntry{},
		GPU:          gpu,
	}, nil
}
