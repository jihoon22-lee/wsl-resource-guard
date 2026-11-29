package snapshot

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestWriteAtomicProducesValidSchema1JSON(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "host-snapshot.json")
	payload := &Payload{
		Schema:       SchemaVersion,
		Source:       "windows-agent",
		AgentVersion: "0.4.0",
		ObservedAt:   1700000000.5,
		OS:           &OSInfo{TotalKB: U64Ptr(33554432), FreeKB: U64Ptr(16777216)},
		Memory:       &MemoryInfo{Available: U64Ptr(17179869184), Committed: U64Ptr(21474836480), CommitLimit: U64Ptr(42949672960)},
		Volumes:      []VolumeInfo{{ID: "C:", Total: U64Ptr(500000000000), Free: U64Ptr(100000000000)}},
	}
	if err := WriteAtomic(target, payload); err != nil {
		t.Fatalf("WriteAtomic failed: %v", err)
	}
	raw, err := os.ReadFile(target)
	if err != nil {
		t.Fatalf("ReadFile failed: %v", err)
	}
	var decoded map[string]any
	if err := json.Unmarshal(raw, &decoded); err != nil {
		t.Fatalf("Unmarshal failed: %v", err)
	}
	if decoded["schema"] != float64(1) || decoded["source"] != "windows-agent" {
		t.Fatalf("unexpected payload: %+v", decoded)
	}
}
