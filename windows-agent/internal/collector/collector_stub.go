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
}

func configureGPUCommand(_ *exec.Cmd) {}

func Collect(ctx context.Context, _ *CachedSlow) (*snapshot.Payload, error) {
	now := time.Now()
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
		GPU:          CollectGPU(ctx),
	}, nil
}
