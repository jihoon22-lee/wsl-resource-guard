//go:build windows

package collector

import (
	"bytes"
	"context"
	"os"
	"os/exec"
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
	procGlobalMemoryStatusEx     = kernel32.NewProc("GlobalMemoryStatusEx")
	procGetTickCount64           = kernel32.NewProc("GetTickCount64")
	procGetLogicalDrives         = kernel32.NewProc("GetLogicalDrives")
	procGetDriveTypeW            = kernel32.NewProc("GetDriveTypeW")
	procGetDiskFreeSpaceExW      = kernel32.NewProc("GetDiskFreeSpaceExW")
	procCreateToolhelp32Snapshot = kernel32.NewProc("CreateToolhelp32Snapshot")
	procProcess32FirstW          = kernel32.NewProc("Process32FirstW")
	procProcess32NextW           = kernel32.NewProc("Process32NextW")
	procOpenProcess              = kernel32.NewProc("OpenProcess")
	procGetProcessMemoryInfo     = psapi.NewProc("GetProcessMemoryInfo")
	procRegOpenKeyExW            = advapi32.NewProc("RegOpenKeyExW")
	procRegEnumKeyExW            = advapi32.NewProc("RegEnumKeyExW")
	procRegQueryValueExW         = advapi32.NewProc("RegQueryValueExW")
	procRegCloseKey              = advapi32.NewProc("RegCloseKey")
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
		var committed uint64
		if ms.TotalPageFile >= ms.AvailPageFile {
			committed = ms.TotalPageFile - ms.AvailPageFile
		}
		p.Memory = &snapshot.MemoryInfo{
			Available:   snapshot.U64Ptr(ms.AvailPhys),
			Committed:   snapshot.U64Ptr(committed),
			CommitLimit: snapshot.U64Ptr(ms.TotalPageFile),
		}
		if ms.TotalPageFile > ms.TotalPhys {
			allocMB := (ms.TotalPageFile - ms.TotalPhys) / (1024 * 1024)
			var usedMB uint64
			physUsed := uint64(0)
			if ms.TotalPhys > ms.AvailPhys {
				physUsed = ms.TotalPhys - ms.AvailPhys
			}
			if committed > physUsed {
				usedMB = (committed - physUsed) / (1024 * 1024)
				if usedMB > allocMB {
					usedMB = allocMB
				}
			}
			p.Pagefile = []snapshot.PagefileInfo{{
				AllocatedMB: snapshot.U64Ptr(allocMB),
				UsedMB:      snapshot.U64Ptr(usedMB),
			}}
		}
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

	// 3. Processes (vmmem* + Top 8 by WorkingSet) via Toolhelp32 + GetProcessMemoryInfo
	p.Vmmem, p.Top = collectProcesses()

	// 4. Slow metadata (wsl.exe -l -v, Lxss registry, Windows build) cached for 60s
	if slow == nil || time.Since(slow.At) >= 60*time.Second {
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

	// 5. Optional NVIDIA GPU
	p.GPU = CollectGPU(ctx)
	return p, nil
}

func collectProcesses() ([]snapshot.VmmemProc, []snapshot.TopProc) {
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
		name := strings.TrimSuffix(syscall.UTF16ToString(entry.ExeFile[:]), ".exe")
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
