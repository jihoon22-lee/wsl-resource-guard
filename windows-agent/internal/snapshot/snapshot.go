package snapshot

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"time"
)

const SchemaVersion = 1
const AgentVersion = "0.5.1"

type OSInfo struct {
	TotalKB *uint64 `json:"total_kb"`
	FreeKB  *uint64 `json:"free_kb"`
	Build   string  `json:"build"`
	Boot    string  `json:"boot"`
}

type MemoryInfo struct {
	Available    *uint64 `json:"available"`
	Committed    *uint64 `json:"committed"`
	CommitLimit  *uint64 `json:"commit_limit"`
	CommitPeak   *uint64 `json:"commit_peak"`
	CommitSource string  `json:"commit_source,omitempty"`
}

type PagefileInfo struct {
	AllocatedMB *uint64 `json:"allocated_mb"`
	UsedMB      *uint64 `json:"used_mb"`
	PeakMB      *uint64 `json:"peak_mb"`
}

type VmmemProc struct {
	Name    string  `json:"name"`
	WS      *uint64 `json:"ws"`
	Private *uint64 `json:"private"`
}

type TopProc struct {
	Name      string  `json:"name"`
	WS        *uint64 `json:"ws"`
	PrivateWS *uint64 `json:"private_ws,omitempty"`
}

type VolumeInfo struct {
	ID    string  `json:"id"`
	Total *uint64 `json:"total"`
	Free  *uint64 `json:"free"`
	FS    string  `json:"fs"`
}

type LxssEntry struct {
	Name string `json:"name"`
	Base string `json:"base"`
}

type GPUDevice struct {
	Name           string   `json:"name"`
	UtilPercent    *float64 `json:"util_percent"`
	MemoryUsedMiB  *float64 `json:"memory_used_mib"`
	MemoryTotalMiB *float64 `json:"memory_total_mib"`
	TemperatureC   *float64 `json:"temperature_c"`
}

type GPUSnapshot struct {
	Status  string      `json:"status"`
	Devices []GPUDevice `json:"devices,omitempty"`
	Error   string      `json:"error,omitempty"`
}

type Payload struct {
	Schema       int            `json:"schema"`
	Source       string         `json:"source"`
	AgentVersion string         `json:"agent_version"`
	ObservedAt   float64        `json:"observed_at"`
	OS           *OSInfo        `json:"os"`
	Memory       *MemoryInfo    `json:"memory"`
	Pagefile     []PagefileInfo `json:"pagefile"`
	Vmmem        []VmmemProc    `json:"vmmem"`
	Top          []TopProc      `json:"top"`
	Volumes      []VolumeInfo   `json:"volumes"`
	WSLList      string         `json:"wsl_list"`
	Lxss         []LxssEntry    `json:"lxss"`
	WSLConfig    string         `json:"wslconfig"`
	GPU          *GPUSnapshot   `json:"gpu,omitempty"`
}

// WriteAtomic writes JSON atomically via temp file + rename so WSL never reads a partial file.
func WriteAtomic(path string, value any) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp := fmt.Sprintf("%s.tmp.%d", path, os.Getpid())
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	var renameErr error
	for attempt := 0; attempt < 4; attempt++ {
		if renameErr = os.Rename(tmp, path); renameErr == nil {
			return nil
		}
		time.Sleep(time.Duration(25*(attempt+1)) * time.Millisecond)
	}
	_ = os.Remove(tmp)
	return renameErr
}

func U64Ptr(v uint64) *uint64 {
	return &v
}
