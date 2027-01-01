//go:build windows

package collector

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"runtime"
	"sort"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"github.com/jihoon22-lee/wsl-resource-guard/windows-agent/internal/snapshot"
)

var (
	kernel32                     = syscall.NewLazyDLL("kernel32.dll")
	psapi                        = syscall.NewLazyDLL("psapi.dll")
	advapi32                     = syscall.NewLazyDLL("advapi32.dll")
	ntdll                        = syscall.NewLazyDLL("ntdll.dll")
	procGlobalMemoryStatusEx     = kernel32.NewProc("GlobalMemoryStatusEx")
	procGetTickCount64           = kernel32.NewProc("GetTickCount64")
	procGetSystemInfo            = kernel32.NewProc("GetSystemInfo")
	procGetLogicalDrives         = kernel32.NewProc("GetLogicalDrives")
	procGetDriveTypeW            = kernel32.NewProc("GetDriveTypeW")
	procGetDiskFreeSpaceExW      = kernel32.NewProc("GetDiskFreeSpaceExW")
	procCreateToolhelp32Snapshot = kernel32.NewProc("CreateToolhelp32Snapshot")
	procProcess32FirstW          = kernel32.NewProc("Process32FirstW")
	procProcess32NextW           = kernel32.NewProc("Process32NextW")
	procOpenProcess              = kernel32.NewProc("OpenProcess")
	procGetProcessMemoryInfo     = psapi.NewProc("GetProcessMemoryInfo")
	procGetPerformanceInfo       = psapi.NewProc("GetPerformanceInfo")
	procRegOpenKeyExW            = advapi32.NewProc("RegOpenKeyExW")
	procRegEnumKeyExW            = advapi32.NewProc("RegEnumKeyExW")
	procRegQueryValueExW         = advapi32.NewProc("RegQueryValueExW")
	procRegCloseKey              = advapi32.NewProc("RegCloseKey")
	procNtQuerySystemInformation = ntdll.NewProc("NtQuerySystemInformation")
)

const (
	createNoWindow                 = 0x08000000 // Win32 CREATE_NO_WINDOW
	driveFixed                     = 3
	th32csSnapProcess              = 0x00000002
	processQueryLimitedInformation = 0x1000
	processVMRead                  = 0x0010
	maxPath                        = 260
	hkeyCurrentUser                = uintptr(0x80000001)
	hkeyLocalMachine               = uintptr(0x80000002)
	keyRead                        = 0x20019
	regSZ                          = 1
	regExpandSZ                    = 2
	systemProcessInformation       = 5
	systemPagefileInformation      = 18
	statusInfoLengthMismatch       = 0xC0000004
)

type memoryStatusEx struct {
	Length               uint32
	MemoryLoad           uint32
	TotalPhys            uint64
	AvailPhys            uint64
	TotalPageFile        uint64
	AvailPageFile        uint64
	TotalVirtual         uint64
	AvailVirtual         uint64
	AvailExtendedVirtual uint64
}

// PERFORMANCE_INFORMATION uses SIZE_T for all page counts and PageSize.
type performanceInformation struct {
	Size                                               uint32
	CommitTotal, CommitLimit, CommitPeak               uintptr
	PhysicalTotal, PhysicalAvailable, SystemCache      uintptr
	KernelTotal, KernelPaged, KernelNonpaged, PageSize uintptr
	HandleCount, ProcessCount, ThreadCount             uint32
}

func collectCommit(mem *snapshot.MemoryInfo) {
	var pi performanceInformation
	pi.Size = uint32(unsafe.Sizeof(pi))
	if ok, _, _ := procGetPerformanceInfo.Call(uintptr(unsafe.Pointer(&pi)), uintptr(pi.Size)); ok != 0 {
		setCommit(mem, uint64(pi.CommitTotal), uint64(pi.CommitLimit), uint64(pi.CommitPeak), uint64(pi.PageSize))
	}
}

type systemInfo struct {
	ProcessorArchitecture     uint16
	Reserved                  uint16
	PageSize                  uint32
	MinimumApplicationAddress uintptr
	MaximumApplicationAddress uintptr
	ActiveProcessorMask       uintptr
	NumberOfProcessors        uint32
	ProcessorType             uint32
	AllocationGranularity     uint32
	ProcessorLevel            uint16
	ProcessorRevision         uint16
}

type unicodeString struct {
	Length        uint16
	MaximumLength uint16
	_             uint32
	Buffer        *uint16
}

// Win64 SYSTEM_PROCESS_INFORMATION header (0xD0 = 208 bytes).
type systemProcessInfo struct {
	NextEntryOffset              uint32
	NumberOfThreads              uint32
	WorkingSetPrivateSize        int64
	HardFaultCount               uint32
	NumberOfThreadsHighWatermark uint32
	CycleTime                    uint64
	CreateTime                   int64
	UserTime                     int64
	KernelTime                   int64
	ImageName                    unicodeString
	BasePriority                 int32
	_                            uint32
	UniqueProcessID              uintptr
	InheritedFromUniqueProcessID uintptr
	HandleCount                  uint32
	SessionID                    uint32
	UniqueProcessKey             uintptr
	PeakVirtualSize              uintptr
	VirtualSize                  uintptr
	PageFaultCount               uint32
	_                            uint32
	PeakWorkingSetSize           uintptr
	WorkingSetSize               uintptr
	QuotaPeakPagedPoolUsage      uintptr
	QuotaPagedPoolUsage          uintptr
	QuotaPeakNonPagedPoolUsage   uintptr
	QuotaNonPagedPoolUsage       uintptr
	PagefileUsage                uintptr
	PeakPagefileUsage            uintptr
	PrivatePageCount             uintptr
}

type systemPagefileInfo struct {
	NextEntryOffset uint32
	TotalSize       uint32
	TotalInUse      uint32
	PeakUsage       uint32
	PageFileName    unicodeString
}

type processEntry32W struct {
	Size            uint32
	Usage           uint32
	ProcessID       uint32
	DefaultHeapID   uintptr
	ModuleID        uint32
	Threads         uint32
	ParentProcessID uint32
	PriClassBase    int32
	Flags           uint32
	ExeFile         [maxPath]uint16
}

type processMemoryCountersEx struct {
	CB                         uint32
	PageFaultCount             uint32
	PeakWorkingSetSize         uintptr
	WorkingSetSize             uintptr
	QuotaPeakPagedPoolUsage    uintptr
	QuotaPagedPoolUsage        uintptr
	QuotaPeakNonPagedPoolUsage uintptr
	QuotaNonPagedPoolUsage     uintptr
	PagefileUsage              uintptr
	PeakPagefileUsage          uintptr
	PrivateUsage               uintptr
}

type CachedSlow struct {
	At      time.Time
	WSLList string
	Lxss    []snapshot.LxssEntry
	OSBuild string
	GPUAt   time.Time
	GPU     *snapshot.GPUSnapshot
}

func Collect(ctx context.Context, slow *CachedSlow) (*snapshot.Payload, error) {
	now := time.Now()
	p := &snapshot.Payload{
		Schema:       snapshot.SchemaVersion,
		Source:       "windows-agent",
		AgentVersion: AgentVersion,
		ObservedAt:   float64(now.UnixNano()) / 1e9,
		Pagefile:     []snapshot.PagefileInfo{},
		Vmmem:        []snapshot.VmmemProc{},
		Top:          []snapshot.TopProc{},
		Volumes:      []snapshot.VolumeInfo{},
		Lxss:         []snapshot.LxssEntry{},
		WSLConfig:    ReadWSLConfig(os.Getenv("USERPROFILE")),
	}

	// 1. Memory + boot time via native Win32 GlobalMemoryStatusEx & GetTickCount64
	p.Memory = &snapshot.MemoryInfo{}
	collectCommit(p.Memory)
	var ms memoryStatusEx
	ms.Length = uint32(unsafe.Sizeof(ms))
	if r, _, _ := procGlobalMemoryStatusEx.Call(uintptr(unsafe.Pointer(&ms))); r != 0 {
		totalKB := ms.TotalPhys / 1024
		freeKB := ms.AvailPhys / 1024
		bootStr := ""
		if ticks, _, _ := procGetTickCount64.Call(); ticks > 0 {
			bootTime := now.Add(-time.Duration(uint64(ticks)) * time.Millisecond).UTC()
			bootStr = bootTime.Format(time.RFC3339)
		}
		p.OS = &snapshot.OSInfo{
			TotalKB: snapshot.U64Ptr(totalKB),
			FreeKB:  snapshot.U64Ptr(freeKB),
			Boot:    bootStr,
		}
		p.Memory.Available = snapshot.U64Ptr(ms.AvailPhys)
	}
	// Process commit headroom cannot be used to infer system pagefile use.
	if pf, ok := collectPagefileNT(); ok {
		p.Pagefile = pf
	}

	// 2. Fixed volumes via GetLogicalDrives + GetDriveTypeW + GetDiskFreeSpaceExW
	mask, _, _ := procGetLogicalDrives.Call()
	for i := 0; i < 26; i++ {
		if (mask & (1 << uint(i))) == 0 {
			continue
		}
		letter := string(rune('A' + i))
		rootPath := letter + `:\`
		rootPtr, err := syscall.UTF16PtrFromString(rootPath)
		if err != nil {
			continue
		}
		dtype, _, _ := procGetDriveTypeW.Call(uintptr(unsafe.Pointer(rootPtr)))
		if dtype != driveFixed {
			continue
		}
		var freeAvail, totalBytes, totalFree uint64
		ok, _, _ := procGetDiskFreeSpaceExW.Call(
			uintptr(unsafe.Pointer(rootPtr)),
			uintptr(unsafe.Pointer(&freeAvail)),
			uintptr(unsafe.Pointer(&totalBytes)),
			uintptr(unsafe.Pointer(&totalFree)),
		)
		if ok != 0 && totalBytes > 0 {
			p.Volumes = append(p.Volumes, snapshot.VolumeInfo{
				ID:    letter + ":",
				Total: snapshot.U64Ptr(totalBytes),
				Free:  snapshot.U64Ptr(freeAvail),
			})
		}
	}

	// 3. Processes (vmmem* + Top 8 by private working set, WS on Toolhelp).
	// Uses NtQuerySystemInformation(SystemProcessInformation) so SYSTEM/PPL processes
	// like vmmemWSL are observed without OpenProcess ACCESS_DENIED; falls back to Toolhelp32.
	if vmmems, top, ok := collectProcessesNT(); ok {
		p.Vmmem, p.Top = vmmems, top
	} else {
		p.Vmmem, p.Top = collectProcessesToolhelp()
	}

	// 4. Slow metadata (wsl.exe -l -v, Lxss registry, Windows build, GPU) cached for 60s.
	if slow == nil || slow.At.IsZero() || time.Since(slow.At) >= 60*time.Second {
		list := runWSLList(ctx)
		lxss := readLxssRegistry()
		build := readWindowsBuild()
		if slow != nil {
			slow.At = now
			slow.WSLList = list
			slow.Lxss = lxss
			slow.OSBuild = build
		}
		p.WSLList = list
		p.Lxss = lxss
		if p.OS != nil && build != "" {
			p.OS.Build = build
		}
	} else {
		p.WSLList = slow.WSLList
		p.Lxss = slow.Lxss
		if p.OS != nil && slow.OSBuild != "" {
			p.OS.Build = slow.OSBuild
		}
	}

	// 5. Optional NVIDIA GPU (cached for 60s to avoid spawning nvidia-smi.exe every 15s).
	if slow == nil || slow.GPUAt.IsZero() || time.Since(slow.GPUAt) >= 60*time.Second {
		gpu := CollectGPU(ctx)
		if slow != nil {
			slow.GPUAt = now
			slow.GPU = gpu
		}
		p.GPU = gpu
	} else {
		p.GPU = slow.GPU
	}
	return p, nil
}

func trimExeSuffix(name string) string {
	if len(name) >= 4 && strings.EqualFold(name[len(name)-4:], ".exe") {
		return name[:len(name)-4]
	}
	return name
}

func systemPageSize() uint64 {
	var si systemInfo
	procGetSystemInfo.Call(uintptr(unsafe.Pointer(&si)))
	if si.PageSize > 0 {
		return uint64(si.PageSize)
	}
	return 4096
}

func querySystemInfo(class uint32, initialSize int, maxSize int) ([]byte, bool) {
	size := uint32(initialSize)
	for attempt := 0; attempt < 6; attempt++ {
		if int(size) > maxSize {
			return nil, false
		}
		buf := make([]byte, size)
		var retLen uint32
		status, _, _ := procNtQuerySystemInformation.Call(
			uintptr(class),
			uintptr(unsafe.Pointer(&buf[0])),
			uintptr(size),
			uintptr(unsafe.Pointer(&retLen)),
		)
		if status == 0 {
			if retLen > 0 && retLen <= size {
				return buf[:retLen], true
			}
			return buf, true
		}
		if uint32(status) != statusInfoLengthMismatch {
			return nil, false
		}
		if retLen > size {
			size = retLen + 65536
		} else {
			size *= 2
		}
	}
	return nil, false
}

func collectPagefileNT() ([]snapshot.PagefileInfo, bool) {
	buf, ok := querySystemInfo(systemPagefileInformation, 4096, 1024*1024)
	if !ok || len(buf) < int(unsafe.Sizeof(systemPagefileInfo{})) {
		return nil, false
	}
	pageSize := systemPageSize()
	var rows []snapshot.PagefileInfo
	offset := 0
	hdrSize := int(unsafe.Sizeof(systemPagefileInfo{}))
	for offset+hdrSize <= len(buf) {
		info := (*systemPagefileInfo)(unsafe.Pointer(&buf[offset]))
		allocMB := uint64(info.TotalSize) * pageSize / (1024 * 1024)
		usedMB := uint64(info.TotalInUse) * pageSize / (1024 * 1024)
		peakMB := uint64(info.PeakUsage) * pageSize / (1024 * 1024)
		if allocMB > 0 {
			rows = append(rows, snapshot.PagefileInfo{
				AllocatedMB: snapshot.U64Ptr(allocMB),
				UsedMB:      snapshot.U64Ptr(usedMB),
				PeakMB:      snapshot.U64Ptr(peakMB),
			})
		}
		if info.NextEntryOffset == 0 {
			break
		}
		next := offset + int(info.NextEntryOffset)
		if next <= offset || next > len(buf) {
			break
		}
		offset = next
	}
	runtime.KeepAlive(buf)
	return rows, len(rows) > 0
}

func collectProcessesNT() ([]snapshot.VmmemProc, []snapshot.TopProc, bool) {
	vmmems, all, ok := processRowsNT()
	if !ok {
		return nil, nil, false
	}
	sort.Slice(all, func(i, j int) bool {
		a, b := all[i].PrivateWS, all[j].PrivateWS
		if a == nil || b == nil {
			return a != nil
		}
		if *a == *b {
			return *all[i].WS > *all[j].WS
		}
		return *a > *b
	})
	return vmmems, all[:min(8, len(all))], true
}

func processRowsNT() ([]snapshot.VmmemProc, []snapshot.TopProc, bool) {
	// Only valid on 64-bit Windows where SYSTEM_PROCESS_INFORMATION matches Win64 layout.
	if unsafe.Sizeof(uintptr(0)) != 8 {
		return nil, nil, false
	}
	buf, ok := querySystemInfo(systemProcessInformation, 512*1024, 64*1024*1024)
	if !ok || len(buf) < int(unsafe.Sizeof(systemProcessInfo{})) {
		return nil, nil, false
	}
	var vmmems []snapshot.VmmemProc
	var all []snapshot.TopProc
	hdrSize := int(unsafe.Sizeof(systemProcessInfo{}))
	bufStart := uintptr(unsafe.Pointer(&buf[0]))
	bufEnd := bufStart + uintptr(len(buf))
	offset := 0
	for offset+hdrSize <= len(buf) {
		spi := (*systemProcessInfo)(unsafe.Pointer(&buf[offset]))
		if spi.UniqueProcessID > 0 && spi.ImageName.Buffer != nil && spi.ImageName.Length >= 2 && spi.ImageName.Length <= 1024 {
			namePtr := uintptr(unsafe.Pointer(spi.ImageName.Buffer))
			if namePtr >= bufStart && namePtr+uintptr(spi.ImageName.Length) <= bufEnd {
				u16 := unsafe.Slice(spi.ImageName.Buffer, int(spi.ImageName.Length/2))
				name := trimExeSuffix(syscall.UTF16ToString(u16))
				if name != "" {
					ws := uint64(spi.WorkingSetSize)
					priv := uint64(spi.PrivatePageCount)
					if strings.HasPrefix(strings.ToLower(name), "vmmem") {
						vmmems = append(vmmems, snapshot.VmmemProc{
							Name:    name,
							WS:      snapshot.U64Ptr(ws),
							Private: snapshot.U64Ptr(priv),
						})
					}
					row := snapshot.TopProc{Name: name, WS: snapshot.U64Ptr(ws)}
					if spi.WorkingSetPrivateSize >= 0 {
						row.PrivateWS = snapshot.U64Ptr(uint64(spi.WorkingSetPrivateSize))
					}
					all = append(all, row)
				}
			}
		}
		if spi.NextEntryOffset == 0 {
			break
		}
		next := offset + int(spi.NextEntryOffset)
		if next <= offset || next > len(buf) {
			break
		}
		offset = next
	}
	runtime.KeepAlive(buf)
	return vmmems, all, len(all) > 0
}

func collectProcessesToolhelp() ([]snapshot.VmmemProc, []snapshot.TopProc) {
	snapHandle, _, _ := procCreateToolhelp32Snapshot.Call(th32csSnapProcess, 0)
	if snapHandle == 0 || snapHandle == ^uintptr(0) {
		return nil, nil
	}
	defer syscall.CloseHandle(syscall.Handle(snapHandle))

	var entry processEntry32W
	entry.Size = uint32(unsafe.Sizeof(entry))
	ok, _, _ := procProcess32FirstW.Call(snapHandle, uintptr(unsafe.Pointer(&entry)))
	if ok == 0 {
		return nil, nil
	}

	var vmmems []snapshot.VmmemProc
	type procMem struct {
		name string
		ws   uint64
	}
	var all []procMem

	for {
		name := trimExeSuffix(syscall.UTF16ToString(entry.ExeFile[:]))
		if entry.ProcessID > 0 {
			if ws, priv, ok := readProcMem(entry.ProcessID); ok {
				if strings.HasPrefix(strings.ToLower(name), "vmmem") {
					vmmems = append(vmmems, snapshot.VmmemProc{
						Name:    name,
						WS:      snapshot.U64Ptr(ws),
						Private: snapshot.U64Ptr(priv),
					})
				}
				all = append(all, procMem{name: name, ws: ws})
			}
		}
		entry.Size = uint32(unsafe.Sizeof(entry))
		next, _, _ := procProcess32NextW.Call(snapHandle, uintptr(unsafe.Pointer(&entry)))
		if next == 0 {
			break
		}
	}

	sort.Slice(all, func(i, j int) bool { return all[i].ws > all[j].ws })
	limit := 8
	if len(all) < limit {
		limit = len(all)
	}
	top := make([]snapshot.TopProc, 0, limit)
	for i := 0; i < limit; i++ {
		top = append(top, snapshot.TopProc{Name: all[i].name, WS: snapshot.U64Ptr(all[i].ws)})
	}
	return vmmems, top
}

func readProcMem(pid uint32) (uint64, uint64, bool) {
	h, _, _ := procOpenProcess.Call(processQueryLimitedInformation|processVMRead, 0, uintptr(pid))
	if h == 0 {
		h, _, _ = procOpenProcess.Call(processQueryLimitedInformation, 0, uintptr(pid))
		if h == 0 {
			return 0, 0, false
		}
	}
	defer syscall.CloseHandle(syscall.Handle(h))
	var pmc processMemoryCountersEx
	pmc.CB = uint32(unsafe.Sizeof(pmc))
	ok, _, _ := procGetProcessMemoryInfo.Call(h, uintptr(unsafe.Pointer(&pmc)), uintptr(pmc.CB))
	if ok == 0 {
		return 0, 0, false
	}
	return uint64(pmc.WorkingSetSize), uint64(pmc.PrivateUsage), true
}

func configureGPUCommand(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: createNoWindow}
}

func runWSLList(ctx context.Context) string {
	tctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(tctx, "wsl.exe", "-l", "-v")
	cmd.Env = append(os.Environ(), "WSL_UTF8=1")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: createNoWindow}
	var out bytes.Buffer
	cmd.Stdout = &out
	if err := cmd.Run(); err != nil {
		return ""
	}
	return strings.ReplaceAll(out.String(), "\x00", "")
}

func regQueryString(hKey uintptr, name string) string {
	valPtr, err := syscall.UTF16PtrFromString(name)
	if err != nil {
		return ""
	}
	var valType uint32
	var dataLen uint32
	r, _, _ := procRegQueryValueExW.Call(
		hKey,
		uintptr(unsafe.Pointer(valPtr)),
		0,
		uintptr(unsafe.Pointer(&valType)),
		0,
		uintptr(unsafe.Pointer(&dataLen)),
	)
	if r != 0 || (valType != regSZ && valType != regExpandSZ) || dataLen == 0 || dataLen > 4096 {
		return ""
	}
	buf := make([]uint16, (dataLen+1)/2)
	r, _, _ = procRegQueryValueExW.Call(
		hKey,
		uintptr(unsafe.Pointer(valPtr)),
		0,
		uintptr(unsafe.Pointer(&valType)),
		uintptr(unsafe.Pointer(&buf[0])),
		uintptr(unsafe.Pointer(&dataLen)),
	)
	if r != 0 {
		return ""
	}
	return syscall.UTF16ToString(buf)
}

func readWindowsBuild() string {
	subPtr, err := syscall.UTF16PtrFromString(`SOFTWARE\Microsoft\Windows NT\CurrentVersion`)
	if err != nil {
		return ""
	}
	var hKey uintptr
	r, _, _ := procRegOpenKeyExW.Call(hkeyLocalMachine, uintptr(unsafe.Pointer(subPtr)), 0, keyRead, uintptr(unsafe.Pointer(&hKey)))
	if r != 0 {
		return ""
	}
	defer procRegCloseKey.Call(hKey)
	return regQueryString(hKey, "CurrentBuildNumber")
}

func readLxssRegistry() []snapshot.LxssEntry {
	subPtr, err := syscall.UTF16PtrFromString(`Software\Microsoft\Windows\CurrentVersion\Lxss`)
	if err != nil {
		return []snapshot.LxssEntry{}
	}
	var hRoot uintptr
	r, _, _ := procRegOpenKeyExW.Call(hkeyCurrentUser, uintptr(unsafe.Pointer(subPtr)), 0, keyRead, uintptr(unsafe.Pointer(&hRoot)))
	if r != 0 {
		return []snapshot.LxssEntry{}
	}
	defer procRegCloseKey.Call(hRoot)

	entries := []snapshot.LxssEntry{}
	nameBuf := make([]uint16, 256)
	for idx := uint32(0); idx < 64; idx++ {
		nameLen := uint32(len(nameBuf))
		r, _, _ := procRegEnumKeyExW.Call(
			hRoot,
			uintptr(idx),
			uintptr(unsafe.Pointer(&nameBuf[0])),
			uintptr(unsafe.Pointer(&nameLen)),
			0, 0, 0, 0,
		)
		if r != 0 {
			break
		}
		subName := syscall.UTF16ToString(nameBuf[:nameLen])
		childPtr, err := syscall.UTF16PtrFromString(subName)
		if err != nil {
			continue
		}
		var hChild uintptr
		if cr, _, _ := procRegOpenKeyExW.Call(hRoot, uintptr(unsafe.Pointer(childPtr)), 0, keyRead, uintptr(unsafe.Pointer(&hChild))); cr != 0 {
			continue
		}
		distro := regQueryString(hChild, "DistributionName")
		base := regQueryString(hChild, "BasePath")
		procRegCloseKey.Call(hChild)
		if distro != "" {
			entries = append(entries, snapshot.LxssEntry{Name: distro, Base: base})
		}
	}
	return entries
}
