from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
import os
import math
import errno
from pathlib import Path
import pwd
import re
import signal
import subprocess
from typing import Iterable


AGENT_NAMES = {
    "agy": "agy",
    "aider": "aider",
    "antigravity": "agy",
    "claude": "claude",
    "codex": "codex",
    "codex-code-mode": "codex",
    "devin": "devin",
    "gemini": "gemini",
    "omp": "pi",
    "opencode": "opencode",
    "pi": "pi",
}

_WRG_MCP_RE = re.compile(r"(?:^|[\s/])wrg\s+(?:stop-)?mcp(?:\s|$)")
_MCP_WORD_RE = re.compile(r"(^|[ /@_-])mcp($|[ /@_.-])")
_AIDER_RE = re.compile(r"(^|[/ ])aider($|[ /])")
_MCP_MARKERS = (
    "@modelcontextprotocol/",
    "@playwright/mcp",
    "chrome-devtools-mcp",
    "playwright-mcp",
    "mcp-server",
    "server-mcp",
)
PI_PROGRAMS = frozenset({"omp", "pi"})


@dataclass(slots=True)
class ProcessInfo:
    pid: int
    ppid: int
    uid: int
    name: str
    state: str
    rss_kib: int
    swap_kib: int
    age_seconds: float
    cwd: str
    cgroup: str
    command: str = field(repr=False)
    cpu_jiffies: int | None = 0
    start_ticks: int | None = None
    argv: tuple[str, ...] = field(default=(), repr=False)

    @property
    def is_mcp(self) -> bool:
        text = f"{self.name} {self.command}".lower()
        if "wsl_resource_guard" in text or _WRG_MCP_RE.search(text):
            return False
        if any(marker in text for marker in _MCP_MARKERS):
            return True
        return bool(_MCP_WORD_RE.search(text))


@dataclass(slots=True)
class ProjectUsage:
    root_pid: int
    provider: str
    project: str
    rss_kib: int = 0
    swap_kib: int = 0
    process_count: int = 0
    mcp_rss_kib: int = 0
    mcp_count: int = 0
    cpu_jiffies: int | None = 0
    cpu_percent: float | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(slots=True)
class SessionUsage:
    root_pid: int
    provider: str
    root_name: str
    project: str
    age_seconds: float
    youngest_process_age_seconds: float = 0.0
    rss_kib: int = 0
    swap_kib: int = 0
    process_count: int = 0
    mcp_rss_kib: int = 0
    mcp_count: int = 0
    cgroup: str = ""
    cpu_jiffies: int | None = 0
    cpu_percent: float | None = None
    # Root is a long-running agent server rather than an interactive session.
    persistent: bool = False
    limits: dict[str, int | None] = field(default_factory=dict)
    projects: list[ProjectUsage] = field(default_factory=list)
    session_id: str = ""

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["projects"] = [project.to_dict() for project in self.projects]
        return data


@dataclass(slots=True)
class McpUsage:
    root_pid: int
    session_root_pid: int
    provider: str
    project: str
    root_name: str
    age_seconds: float
    rss_kib: int = 0
    swap_kib: int = 0
    process_count: int = 0
    cpu_jiffies: int | None = 0
    cpu_percent: float | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(slots=True)
class ProcessSnapshot:
    processes: dict[int, ProcessInfo]
    sessions: list[SessionUsage]
    project_usage: list[ProjectUsage]
    root_for_pid: dict[int, int]
    provider_for_root: dict[int, str]
    mcp_groups: list[McpUsage] = field(default_factory=list)

    @property
    def mcp_rss_kib(self) -> int:
        return sum(group.rss_kib for group in self.mcp_groups)

    @property
    def mcp_count(self) -> int:
        return len(self.mcp_groups)

    @property
    def mcp_process_count(self) -> int:
        return sum(group.process_count for group in self.mcp_groups)


def detect_provider(process: ProcessInfo) -> str | None:
    name = process.name.lower()
    if name in AGENT_NAMES:
        return AGENT_NAMES[name]
    if name.startswith("codex-"):
        return "codex"
    command = process.command.lower()
    if "@google/gemini-cli" in command:
        return "gemini"
    if _AIDER_RE.search(command):
        return "aider"
    if "@mariozechner/pi-coding-agent" in command or _launches_program(command, PI_PROGRAMS):
        return "pi"
    persistent = _persistent_provider(name, command)
    if persistent:
        return persistent
    if _launches_program(command, AGY_PROGRAMS):
        return "agy"
    return None


AGY_PROGRAMS = frozenset({"agy", "antigravity"})
_INTERPRETER = re.compile(r"(?:python[\d.]*|node|bun|deno)")


def _persistent_provider(name: str, command: str, argv: tuple[str, ...] = ()) -> str | None:
    """Provider of an agent server root that stays up by design, else None.

    devin-web runs the agent under devin-acpd (a node daemon, comm MainThread);
    detecting the daemon makes it the session root, so `devin acp` and the exec
    PTYs it adopts are all attributed to the devin session. Antigravity's
    desktop app runs its agent backend as a language_server from the WSL-side
    .antigravity-server install. `name` and `command` are lowercased.
    """
    tokens = [arg.lower() for arg in argv] if argv else command.split()
    if name.startswith('codex') and tokens and Path(tokens[0]).name in ('codex', 'codex.exe'):
        index = 1
        value_options = {'-c', '--config', '--cd', '-p', '--profile', '-s', '--sandbox',
                         '-a', '--ask-for-approval', '--enable', '--disable'}
        while index < len(tokens):
            option = tokens[index]
            if option.split('=', 1)[0] in value_options:
                index += 1 if '=' in option else 2
            elif option in ('--search', '--full-auto'):
                index += 1
            else:
                break
        if index < len(tokens) and tokens[index] == 'app-server':
            return 'codex'
    if "bin/devin-acpd.mjs" in command:
        return "devin"
    if name == "language_server" and "/.antigravity-server/" in command:
        return "agy"
    return None


def _launches_program(command: str, programs: frozenset[str]) -> bool:
    """True when argv runs one of `programs`, directly or through an interpreter.

    Only the executable (or the interpreter's module/script) counts; a program
    name appearing as an ordinary argument such as `grep agy` or a path like
    `vim ~/projects/antigravity/x` must not make the process an agent session.
    """
    tokens = command.split()
    if not tokens:
        return False
    executable = os.path.basename(tokens[0])
    if executable in programs:
        return True
    if not _INTERPRETER.fullmatch(executable):
        return False
    rest = tokens[1:]
    if len(rest) >= 2 and rest[0] == "-m":
        return rest[1] in programs
    script = next((token for token in rest if not token.startswith("-")), None)
    return script is not None and os.path.basename(script).split(".", 1)[0] in programs


def _read_proc_bytes(path: str, limit: int = 16384) -> bytes | None:
    """Fast raw read for /proc virtual files without Python TextIOWrapper overhead."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        chunk = os.read(fd, limit)
        if len(chunk) < limit:
            return chunk
        chunks = [chunk]
        remaining = limit - len(chunk)
        while remaining > 0:
            part = os.read(fd, remaining)
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_process(pid: int, clock_ticks: int, uptime: float, *, expected_uid: int | None = None) -> ProcessInfo | None:
    base = f"/proc/{pid}"
    stat_raw = _read_proc_bytes(f"{base}/stat", 4096)
    status_raw = _read_proc_bytes(f"{base}/status", 8192)
    if not stat_raw or not status_raw:
        return None

    uid = -1
    ppid = 0
    rss = 0
    swap = 0
    name = "?"
    state = "?"
    for line in status_raw.split(b"\n"):
        if not line:
            continue
        first = line[0]
        if first == 78 and line.startswith(b"Name:"):  # 'N'
            name = line[5:].strip().decode("utf-8", errors="replace")
        elif first == 83 and line.startswith(b"State:"):  # 'S'
            parts = line[6:].split(None, 1)
            state = parts[0].decode("ascii", errors="replace") if parts else "?"
        elif first == 85 and line.startswith(b"Uid:"):  # 'U'
            try:
                uid = int(line[4:].split(None, 1)[0])
            except (ValueError, IndexError):
                return None
            if expected_uid is not None and uid != expected_uid:
                return None
        elif first == 80 and line.startswith(b"PPid:"):  # 'P'
            try:
                ppid = int(line[5:].split(None, 1)[0])
            except (ValueError, IndexError):
                return None
        elif first == 86:  # 'V'
            if line.startswith(b"VmRSS:"):
                try:
                    rss = int(line[6:].split(None, 1)[0])
                except (ValueError, IndexError):
                    return None
            elif line.startswith(b"VmSwap:"):
                try:
                    swap = int(line[7:].split(None, 1)[0])
                except (ValueError, IndexError):
                    return None
                break

    if expected_uid is not None and uid != expected_uid:
        return None

    closing = stat_raw.rfind(b")")
    fields = stat_raw[closing + 2 :].split() if closing >= 0 else []
    try:
        start_ticks = int(fields[19])
    except (ValueError, IndexError):
        return None
    age = max(0.0, uptime - start_ticks / clock_ticks) if start_ticks else 0.0
    try:
        cpu_jiffies = int(fields[11]) + int(fields[12])
    except (ValueError, IndexError):
        cpu_jiffies = None

    raw_command = _read_proc_bytes(f"{base}/cmdline", 16384)
    if raw_command:
        command = raw_command.replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
        argv = tuple(arg.decode("utf-8", errors="replace") for arg in raw_command.rstrip(b"\0").split(b"\0"))
    else:
        command = ""
        argv = ()
    try:
        cwd = os.readlink(f"{base}/cwd")
    except OSError:
        cwd = ""
    cgroup_raw = _read_proc_bytes(f"{base}/cgroup", 4096)
    cgroup = ""
    if cgroup_raw:
        for cline in cgroup_raw.split(b"\n"):
            if cline.startswith(b"0::"):
                cgroup = cline[3:].decode("utf-8", errors="replace")
                break
            if cline.startswith(b"0:"):
                cparts = cline.split(b":", 2)
                if len(cparts) == 3:
                    cgroup = cparts[2].decode("utf-8", errors="replace")
                    break

    if process_start_ticks(pid) != start_ticks:
        return None
    return ProcessInfo(
        pid=pid,
        ppid=ppid,
        uid=uid,
        name=name,
        state=state,
        rss_kib=rss,
        swap_kib=swap,
        age_seconds=age,
        cwd=cwd,
        cgroup=cgroup,
        cpu_jiffies=cpu_jiffies,
        command=command,
        start_ticks=start_ticks,
        argv=argv,
    )


def scan_processes(uid: int | None = None) -> dict[int, ProcessInfo]:
    wanted_uid = os.getuid() if uid is None else uid
    clock_ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            uptime = float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = 0.0
    processes: dict[int, ProcessInfo] = {}
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat(follow_symlinks=False).st_uid != wanted_uid:
                    continue
            except OSError:
                continue
            process = _read_process(int(entry.name), clock_ticks, uptime, expected_uid=wanted_uid)
            if process and process.uid == wanted_uid:
                processes[process.pid] = process
    return processes


def process_start_ticks(pid: int) -> int | None:
    """Kernel start-time token for pid; a reused pid yields a different value."""
    stat_raw = _read_proc_bytes(f"/proc/{pid}/stat", 4096)
    if not stat_raw:
        return None
    closing = stat_raw.rfind(b")")
    fields = stat_raw[closing + 2 :].split() if closing >= 0 else []
    try:
        return int(fields[19])
    except (ValueError, IndexError):
        return None


SERVICE_KILL_BLOCK = "systemd 관리 서비스는 여기서 종료하지 않습니다. 서비스 화면의 중지를 사용하세요."


def kill_block_reason(root: ProcessInfo | None) -> str:
    """Non-empty when this tree root must not be signalled from session controls."""
    # The nearest owning unit also covers sub-cgroups inside a service, while
    # an interactive scope under a per-user manager remains interactive.
    if root and _persistent_provider(root.name.lower(), root.command.lower(), root.argv):
        return '여러 작업이 사용하는 상시 실행기입니다. 원래 앱에서 해당 작업을 확인하고 중지하세요.'
    for component in reversed(((root.cgroup if root else "") or "").split('/')):
        if component.endswith('.scope'):
            return ''
        if component.endswith('.service'):
            return SERVICE_KILL_BLOCK
    return ''


def signal_verified_process(process: ProcessInfo, expected_uid: int, sig: int) -> bool:
    """Signal the snapshot's process instance, never a newly reused numeric PID.

    Root sends through a fixed, unprivileged subprocess so a concurrent setuid
    exec cannot turn an owner operation into a signal to another user's process.
    False means the target exited; identity/policy/permission failures are errors.
    """
    if (process.pid <= 1 or process.pid == os.getpid() or expected_uid <= 0
            or process.uid != expected_uid or not process.start_ticks
            or sig not in (signal.SIGTERM, signal.SIGKILL)):
        raise PermissionError('종료 대상의 소유자·시작 시각을 확인할 수 없습니다.')
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        raise OSError(errno.ENOSYS, '이 환경은 안전한 pidfd 프로세스 종료를 지원하지 않습니다.')
    try:
        fd = os.pidfd_open(process.pid)
    except ProcessLookupError:
        return False
    try:
        current = _read_process(process.pid, os.sysconf('SC_CLK_TCK'), 0)
        if current is None or current.state in ('Z', 'X'):
            return False
        if (current.pid != process.pid or current.uid != expected_uid
                or current.start_ticks != process.start_ticks or not current.cgroup):
            raise PermissionError('종료 대상의 신원이 변경됐거나 확인되지 않습니다.')
        reason = kill_block_reason(process) or kill_block_reason(current)
        if reason:
            raise PermissionError(reason)
        if os.geteuid() == 0:
            account = pwd.getpwuid(expected_uid)
            code = ('import signal,sys\n'
                    'try: signal.pidfd_send_signal(int(sys.argv[1]),int(sys.argv[2]))\n'
                    'except ProcessLookupError: sys.exit(3)\n'
                    'except PermissionError: sys.exit(4)\n')
            result = subprocess.run(['/usr/bin/python3', '-I', '-c', code, str(fd), str(int(sig))],
                                    user=expected_uid, group=account.pw_gid, extra_groups=(),
                                    pass_fds=(fd,), cwd='/', env={'LANG': 'C.UTF-8'},
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=5, check=False)
            if result.returncode == 3:
                return False
            if result.returncode:
                raise PermissionError('소유자 권한으로 프로세스에 신호를 보낼 수 없습니다.')
        else:
            signal.pidfd_send_signal(fd, sig)
        return True
    except ProcessLookupError:
        return False
    finally:
        os.close(fd)


def signal_verified_sighup(pid: int, expected_start_ticks: int, expected_uid: int) -> bool:
    """Send SIGHUP to a verified owner process (e.g., guard config reload) via pidfd.

    Verifies owner UID and start_ticks after opening pidfd, and drops root
    credentials when invoked from the root controller.
    """
    if pid <= 1 or pid == os.getpid() or expected_uid <= 0 or expected_start_ticks <= 0:
        return False
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        return False
    try:
        fd = os.pidfd_open(pid)
    except (ProcessLookupError, OSError):
        return False
    try:
        current = _read_process(pid, os.sysconf('SC_CLK_TCK'), 0)
        if (current is None or current.state in ('Z', 'X')
                or current.pid != pid or current.uid != expected_uid
                or current.start_ticks != expected_start_ticks):
            return False
        if os.geteuid() == 0:
            account = pwd.getpwuid(expected_uid)
            code = (
                'import signal,sys\n'
                'try: signal.pidfd_send_signal(int(sys.argv[1]), signal.SIGHUP)\n'
                'except ProcessLookupError: sys.exit(3)\n'
                'except PermissionError: sys.exit(4)\n'
            )
            result = subprocess.run(
                ['/usr/bin/python3', '-I', '-c', code, str(fd)],
                user=expected_uid, group=account.pw_gid, extra_groups=(),
                pass_fds=(fd,), cwd='/', env={'LANG': 'C.UTF-8'},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=5, check=False,
            )
            return result.returncode == 0
        signal.pidfd_send_signal(fd, signal.SIGHUP)
        return True
    except (ProcessLookupError, OSError, KeyError, subprocess.SubprocessError):
        return False
    finally:
        os.close(fd)


def is_stale_session(session: "SessionUsage", stale_session_hours: float) -> bool:
    """The single long-idle rule shared by the dashboard, CLI, and monitor API.

    Agent servers (opencode, devin-acpd, the Antigravity language server) stay
    up by design, so their age says nothing about an abandoned session.
    """
    return (
        session.provider != "opencode"
        and not session.persistent
        and session.youngest_process_age_seconds >= stale_session_hours * 3600
    )


def _ancestor_chain(pid: int, processes: dict[int, ProcessInfo]) -> Iterable[int]:
    seen: set[int] = set()
    current = pid
    while current > 1 and current not in seen:
        seen.add(current)
        process = processes.get(current)
        if not process:
            return
        current = process.ppid
        if current in processes:
            yield current


def _session_roots(processes: dict[int, ProcessInfo]) -> dict[int, str]:
    detected = {pid: detect_provider(proc) for pid, proc in processes.items()}
    roots: dict[int, str] = {}
    for pid, provider in detected.items():
        if not provider:
            continue
        if any(detected.get(ancestor) for ancestor in _ancestor_chain(pid, processes)):
            continue
        roots[pid] = provider
    return roots


def _root_assignments(processes: dict[int, ProcessInfo], roots: dict[int, str]) -> dict[int, int]:
    assignments: dict[int, int] = {}
    root_ids = set(roots)
    for pid in processes:
        current = pid
        seen: set[int] = set()
        while current > 1 and current not in seen:
            if current in root_ids:
                assignments[pid] = current
                break
            seen.add(current)
            process = processes.get(current)
            if not process:
                break
            current = process.ppid
    return assignments


def project_for_cwd(cwd: str, project_roots: list[str] | list[Path]) -> str | None:
    if not cwd:
        return None
    norm_cwd = cwd.rstrip("/") if len(cwd) > 1 else cwd
    for raw_root in project_roots:
        root_str = str(raw_root) if isinstance(raw_root, Path) else os.path.expanduser(raw_root)
        root_norm = root_str.rstrip("/") if len(root_str) > 1 else root_str
        if norm_cwd == root_norm:
            return "(workspace)"
        prefix = "/" if root_norm == "/" else root_norm + "/"
        if norm_cwd.startswith(prefix):
            rest = norm_cwd[len(prefix):]
            return rest.split("/", 1)[0] if rest else "(workspace)"
    return None


def _project_for_process(
    process: ProcessInfo,
    root_pid: int,
    processes: dict[int, ProcessInfo],
    project_roots: list[str] | list[Path],
) -> str:
    direct = project_for_cwd(process.cwd, project_roots)
    if direct:
        return direct
    current = process.ppid
    seen: set[int] = set()
    while current in processes and current not in seen:
        seen.add(current)
        parent = processes[current]
        project = project_for_cwd(parent.cwd, project_roots)
        if project:
            return project
        if current == root_pid:
            break
        current = parent.ppid
    return "(host)"


CGROUP_ROOT = Path("/sys/fs/cgroup")


def scope_limits(cgroup: str) -> dict[str, int | None]:
    """Cgroup limits of a wrg-launch restricted scope, if this session runs in one."""
    leaf = cgroup.rsplit("/", 1)[-1]
    if not (leaf.startswith("wrg-") and leaf.endswith(".scope")):
        return {}
    base = CGROUP_ROOT / cgroup.lstrip("/")
    limits: dict[str, int | None] = {}
    for key, name in (
        ("memory_high", "memory.high"),
        ("memory_max", "memory.max"),
        ("swap_max", "memory.swap.max"),
        ("tasks_max", "pids.max"),
    ):
        try:
            raw = (base / name).read_text().strip()
        except OSError:
            continue
        if raw == "max":
            limits[key] = None
        else:
            try:
                limits[key] = int(raw)
            except ValueError:
                continue
    return limits


def apply_cpu_rates(
    snapshot: ProcessSnapshot,
    previous: dict,
    now: float,
    clock_ticks: int,
    *, max_interval: float | None = None,
) -> dict[str, dict[str, object]]:
    """Only comparable root identities and monotonic counters yield a rate."""
    from .identity import boot_id, process_identity
    if not isinstance(previous, dict):
        previous = {}
    next_map = {}
    boot = boot_id()

    def rate(key: str, ident: str, jiffies: int | None, age: float) -> float | None:
        if not ident or jiffies is None or jiffies < 0:
            return None
        next_map[key] = {"jiffies": jiffies, "id": ident, "age": age, "at": now}
        prev = previous.get(key)
        if not isinstance(prev, dict) or prev.get("id") != ident or clock_ticks <= 0:
            return None
        if type(prev.get("at")) not in (int, float) or type(prev.get("jiffies")) is not int:
            return None
        elapsed = now - prev["at"]
        if (not math.isfinite(elapsed) or elapsed <= 0 or not 0 <= prev["jiffies"] <= jiffies
                or (max_interval is not None and elapsed > max_interval)):
            return None
        return (jiffies - prev["jiffies"]) / clock_ticks / elapsed * 100.0

    for session in snapshot.sessions:
        root = snapshot.processes.get(session.root_pid)
        session.session_id = process_identity(root, boot) if root else ""
        session.cpu_percent = rate(str(session.root_pid), session.session_id, session.cpu_jiffies, session.age_seconds)
        for project in session.projects:
            project.cpu_percent = rate(
                f"{session.root_pid}:{project.project}", session.session_id, project.cpu_jiffies, session.age_seconds,
            )
    for group in snapshot.mcp_groups:
        root = snapshot.processes.get(group.root_pid)
        ident = process_identity(root, boot) if root else ""
        group.cpu_percent = rate(f"mcp:{group.root_pid}", ident, group.cpu_jiffies, group.age_seconds)
    return next_map


def _add_ticks(total: int | None, value: int | None) -> int | None:
    return None if total is None or value is None else total + value


def build_snapshot(project_roots: list[str], uid: int | None = None) -> ProcessSnapshot:
    processes = scan_processes(uid)
    expanded_roots = [Path(raw).expanduser() for raw in project_roots]
    roots = _session_roots(processes)
    assignments = _root_assignments(processes, roots)
    grouped: dict[tuple[int, str], ProjectUsage] = {}

    for pid, root_pid in assignments.items():
        process = processes[pid]
        provider = roots[root_pid]
        project = _project_for_process(process, root_pid, processes, expanded_roots)
        key = (root_pid, project)
        usage = grouped.setdefault(key, ProjectUsage(root_pid=root_pid, provider=provider, project=project))
        usage.rss_kib += process.rss_kib
        usage.swap_kib += process.swap_kib
        usage.process_count += 1
        usage.cpu_jiffies = _add_ticks(usage.cpu_jiffies, process.cpu_jiffies)

    # Match the MCP tab and global counters. Children without an MCP marker
    # still consume memory, and nested launchers belong to a single tree.
    mcp_groups = _build_mcp_groups(processes, assignments, roots, expanded_roots)
    for group in mcp_groups:
        usage = grouped[(group.session_root_pid, group.project)]
        usage.mcp_rss_kib += group.rss_kib
        usage.mcp_count += 1

    projects_by_root: dict[int, list[ProjectUsage]] = defaultdict(list)
    for usage in grouped.values():
        projects_by_root[usage.root_pid].append(usage)

    sessions: list[SessionUsage] = []
    for root_pid, provider in roots.items():
        root = processes[root_pid]
        projects = sorted(projects_by_root.get(root_pid, []), key=lambda item: item.rss_kib, reverse=True)
        member_ages = [processes[pid].age_seconds for pid, assigned_root in assignments.items() if assigned_root == root_pid]
        sessions.append(
            SessionUsage(
                root_pid=root_pid,
                provider=provider,
                root_name=root.name,
                project=project_for_cwd(root.cwd, expanded_roots) or "(host)",
                age_seconds=root.age_seconds,
                youngest_process_age_seconds=min(member_ages, default=root.age_seconds),
                rss_kib=sum(item.rss_kib for item in projects),
                swap_kib=sum(item.swap_kib for item in projects),
                process_count=sum(item.process_count for item in projects),
                mcp_rss_kib=sum(item.mcp_rss_kib for item in projects),
                mcp_count=sum(item.mcp_count for item in projects),
                cgroup=root.cgroup,
                cpu_jiffies=(None if any(item.cpu_jiffies is None for item in projects)
                             else sum(item.cpu_jiffies for item in projects)),
                persistent=_persistent_provider(root.name.lower(), root.command.lower(), root.argv) is not None,
                limits=scope_limits(root.cgroup),
                projects=projects,
            )
        )
    sessions.sort(key=lambda item: item.rss_kib, reverse=True)
    project_usage = sorted(grouped.values(), key=lambda item: item.rss_kib, reverse=True)
    return ProcessSnapshot(
        processes=processes,
        sessions=sessions,
        project_usage=project_usage,
        root_for_pid=assignments,
        provider_for_root=roots,
        mcp_groups=mcp_groups,
    )


def _build_mcp_groups(
    processes: dict[int, ProcessInfo],
    assignments: dict[int, int],
    roots: dict[int, str],
    project_roots: list[str],
) -> list[McpUsage]:
    flagged = {pid for pid, process in processes.items() if pid in assignments and process.is_mcp}
    mcp_roots: set[int] = set()
    for pid in flagged:
        has_flagged_ancestor = False
        for ancestor in _ancestor_chain(pid, processes):
            if ancestor in flagged:
                has_flagged_ancestor = True
                break
            if ancestor == assignments[pid]:
                break
        if not has_flagged_ancestor:
            mcp_roots.add(pid)

    group_for_pid: dict[int, int] = {}
    for pid, session_root in assignments.items():
        current = pid
        seen: set[int] = set()
        while current in processes and current not in seen:
            if current in mcp_roots:
                group_for_pid[pid] = current
                break
            if current == session_root:
                break
            seen.add(current)
            current = processes[current].ppid

    groups: dict[int, McpUsage] = {}
    for pid, mcp_root in group_for_pid.items():
        process = processes[pid]
        session_root = assignments[pid]
        root_process = processes[mcp_root]
        group = groups.setdefault(
            mcp_root,
            McpUsage(
                root_pid=mcp_root,
                session_root_pid=session_root,
                provider=roots[session_root],
                project=_project_for_process(root_process, session_root, processes, project_roots),
                root_name=root_process.name,
                age_seconds=root_process.age_seconds,
            ),
        )
        group.rss_kib += process.rss_kib
        group.swap_kib += process.swap_kib
        group.process_count += 1
        group.cpu_jiffies = _add_ticks(group.cpu_jiffies, process.cpu_jiffies)
    return sorted(groups.values(), key=lambda item: item.rss_kib, reverse=True)


def descendants_of(pid: int, processes: dict[int, ProcessInfo]) -> list[ProcessInfo]:
    children: dict[int, list[int]] = defaultdict(list)
    for process in processes.values():
        children[process.ppid].append(process.pid)
    result: list[ProcessInfo] = []
    stack: list[tuple[int, int]] = [(pid, 0)]
    depth_by_pid: dict[int, int] = {pid: 0}
    seen: set[int] = set()
    while stack:
        current, depth = stack.pop()
        if current in seen:
            continue  # A PID reused mid-scan can make an inconsistent ppid cycle.
        seen.add(current)
        process = processes.get(current)
        if process:
            result.append(process)
        for child in children.get(current, []):
            depth_by_pid[child] = depth + 1
            stack.append((child, depth + 1))
    return sorted(result, key=lambda item: depth_by_pid.get(item.pid, 0), reverse=True)
