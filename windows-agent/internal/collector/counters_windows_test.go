//go:build windows

package collector

import (
	"math"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
)

// Run a uniquely named test executable on a real Windows host with
// WRG_CHECK_PDH=1. This test reads only counters, never an agent directory.
func TestLivePerformanceCounters(t *testing.T) {
	if os.Getenv("WRG_CHECK_PDH") != "1" || unsafe.Sizeof(uintptr(0)) != 8 {
		t.Skip("requires opt-in on 64-bit Windows")
	}
	pdh := syscall.NewLazyDLL("pdh.dll")
	var query uintptr
	if rc, _, _ := pdh.NewProc("PdhOpenQueryW").Call(0, 0, uintptr(unsafe.Pointer(&query))); rc != 0 {
		t.Fatalf("open query: %#x", rc)
	}
	defer pdh.NewProc("PdhCloseQuery").Call(query)
	add := func(path string) uintptr {
		name, err := syscall.UTF16PtrFromString(path)
		if err != nil {
			t.Fatal(err)
		}
		var handle uintptr
		if rc, _, _ := pdh.NewProc("PdhAddEnglishCounterW").Call(query, uintptr(unsafe.Pointer(name)), 0, uintptr(unsafe.Pointer(&handle))); rc != 0 {
			t.Fatalf("add counter %s: %#x", path, rc)
		}
		return handle
	}
	read := func(handle uintptr) uint64 {
		var value struct {
			Status uint32
			Number int64
		}
		const largeNoScale = 0x400 | 0x1000
		if rc, _, _ := pdh.NewProc("PdhGetFormattedCounterValue").Call(handle, largeNoScale, 0, uintptr(unsafe.Pointer(&value))); rc != 0 || value.Status > 1 || value.Number < 0 {
			t.Fatalf("read counter: %#x, status %#x", rc, value.Status)
		}
		return uint64(value.Number)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	instance := trimExeSuffix(filepath.Base(exe))
	total := add("\\Memory\\Committed Bytes")
	limit := add("\\Memory\\Commit Limit")
	private := add("\\Process(" + instance + ")\\Working Set - Private")
	pid := add("\\Process(" + instance + ")\\ID Process")
	collect := pdh.NewProc("PdhCollectQueryData")
	if rc, _, _ := collect.Call(query); rc != 0 {
		t.Fatalf("warm up: %#x", rc)
	}
	start := time.Now()
	var mem snapshot.MemoryInfo
	collectCommit(&mem)
	_, rows, ok := processRowsNT()
	if !ok || mem.Committed == nil || mem.CommitPeak == nil || *mem.CommitPeak < *mem.Committed {
		t.Fatal("missing native counters")
	}
	if rc, _, _ := collect.Call(query); rc != 0 {
		t.Fatalf("collect: %#x", rc)
	}
	if read(pid) != uint64(os.Getpid()) {
		t.Fatal("PDH instance mismatch")
	}
	for _, row := range rows {
		if !strings.EqualFold(row.Name, instance) || row.PrivateWS == nil {
			continue
		}
		// A busy system and the test process can change between the two reads.
		commitDiff := math.Abs(float64(*mem.Committed) - float64(read(total)))
		wsDiff := math.Abs(float64(*row.PrivateWS) - float64(read(private)))
		t.Logf("sample window %s, commit delta %.0f bytes, private WS delta %.0f bytes", time.Since(start), commitDiff, wsDiff)
		if *mem.CommitLimit != read(limit) || commitDiff > float64(*mem.CommitLimit)*0.01 || wsDiff > 2<<20 || *row.PrivateWS == 0 {
			t.Fatal("counters outside tolerance")
		}
		return
	}
	t.Fatal("current process not found in NT process snapshot")
}
