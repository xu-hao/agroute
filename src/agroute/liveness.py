"""Zero-TTL OS process identity and ancestor-session liveness checks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from email.utils import parsedate
import os
from pathlib import Path
import re
import subprocess

from .adapters import get_adapter
from .validation import registered_agents


def host_agent_binaries() -> frozenset[str]:
    """Return executable basenames across all registered backend adapters."""
    binaries: set[str] = set()
    for name in registered_agents():
        binary = get_adapter(name).cli_binary
        if binary:
            binaries.add(binary)
    return frozenset(binaries)
_SUPERVISOR_BOUNDARIES = frozenset(
    {
        "systemd",
        "init",
        "launchd",
        "sshd",
        "tmux",
        "tmux: server",
        "screen",
        "gnome-terminal-server",
        "kitty",
        "alacritty",
        "wezterm-gui",
    }
)
_TRANSIENT_WRAPPERS = frozenset(
    {
        "agr",
        "codex-code-mode",
        "env",
        "nice",
        "nohup",
        "npx",
        "pipx",
        "setsid",
        "stdbuf",
        "sudo",
        "timeout",
        "uv",
    }
)
_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish"})
_HOST_INIT_NAMES = frozenset({
    "systemd", "init", "launchd", "openrc-init", "runit", "s6-svscan", "dinit", "shepherd",
})


_REAL_BOOT_ID: list[str] = []


def _read_boot_id(proc: Path) -> str | None:
    # The machine's own boot id cannot change until it reboots, which ends this process: it is read once.
    real = proc == Path("/proc")
    if real and _REAL_BOOT_ID:
        return _REAL_BOOT_ID[0]
    try:
        val = (proc / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if real and val:
        _REAL_BOOT_ID.append(val)
    return val or None


def _read_boot_time(proc: Path) -> int | None:
    """Return the epoch second the machine booted, from the `btime` line of `<proc>/stat`."""
    try:
        lines = (proc / "stat").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        key, _, value = line.partition(" ")
        if key == "btime":
            try:
                return int(value)
            except ValueError:
                return None
    return None


def process_start_time(entry: dict, *, proc_root: Path | None = None) -> float | None:
    """Return the epoch second a live process started, or `None` when it cannot be read.

    `entry` comes from `_list_live_entries`. Its `start_token` counts clock ticks since the machine
    booted, so the wall-clock time needs the boot time and the tick rate. The boot time is a whole
    second rounded down, so the result is never later than the true start.
    """
    token = entry.get("start_token")
    if not isinstance(token, str) or not token.isdigit():
        return None  # the `ps` fallback gives a date, not ticks
    boot = _read_boot_time(proc_root if proc_root is not None else Path("/proc"))
    try:
        ticks_per_second = os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        return None
    if boot is None or ticks_per_second <= 0:
        return None
    return boot + int(token) / ticks_per_second


def _slurp(path: str) -> bytes:
    """A whole small file, read without the layers of `Path.read_bytes`; `OSError` as it would."""
    fd = os.open(path, os.O_RDONLY)
    try:
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _parse_proc_entry(proc: Path, pid: int, boot_id: str | None, *, identity_only: bool = False) -> dict | None:
    """The `/proc` entry of a live process; `identity_only` leaves out `comm` and `argv` (two files fewer)."""
    pdir = f"{proc}/{pid}"
    try:
        raw_stat = _slurp(f"{pdir}/stat").decode("utf-8", "replace")
    except OSError:
        return None
    close_paren = raw_stat.rfind(")")
    open_paren = raw_stat.find("(")
    if open_paren < 0 or close_paren <= open_paren:
        return None
    comm = raw_stat[open_paren + 1 : close_paren]
    if not identity_only:
        try:
            comm_file = _slurp(f"{pdir}/comm").decode("utf-8", "replace").strip()
            if comm_file:
                comm = comm_file
        except OSError:
            pass
    fields = raw_stat[close_paren + 1 :].split()
    if len(fields) < 20:
        return None
    state = fields[0]
    if state in ("Z", "X"):
        return None
    try:
        ppid = int(fields[1])
        int(fields[19])
    except ValueError:
        return None
    start_token = fields[19]
    argv: list[str] = []
    if not identity_only:
        try:
            raw_cmd = _slurp(f"{pdir}/cmdline")
            if raw_cmd:
                argv = [part.decode("utf-8", "replace") for part in raw_cmd.rstrip(b"\x00").split(b"\x00") if part]
        except OSError:
            argv = []
    return {
        "pid": pid,
        "ppid": ppid,
        "state": state,
        "start_token": start_token,
        "boot_id": boot_id,
        "comm": comm,
        "argv": argv,
    }


_ENGLISH_DATE = re.compile(
    r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2} \d\d:\d\d:\d\d \d{4}", re.ASCII)
_PS_ZONE = " UTC"  # ends every start token from `ps`; earlier versions stored local time without a zone


def _parse_ps_entry(pid: int) -> dict | None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    except (OSError, OverflowError):  # a stored number can be too large for any process
        return None
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ppid=,stat=,lstart=,comm="],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=2,
            check=False,
            env={**os.environ, "TZ": "UTC0", "LC_ALL": "C"},  # the same text wherever it is read
        )
    except (OSError, subprocess.SubprocessError):
        return {"pid": pid, "ppid": 0, "state": "S", "start_token": None, "boot_id": None, "comm": "", "argv": []}
    line = res.stdout.strip()
    if res.returncode != 0 or not line:
        return None
    parts = line.split()
    # `lstart` is 5 tokens (e.g. `Mon Nov 30 22:00:00 2026`), preceded by `ppid` and `stat`.
    if len(parts) < 7:
        return None
    try:
        ppid = int(parts[0])
    except ValueError:
        ppid = 0
    state = parts[1]
    if state.startswith(("Z", "X")):
        return None
    start_token = " ".join(parts[2:7]) + _PS_ZONE
    comm = " ".join(parts[7:]) if len(parts) > 7 else ""
    argv: list[str] = []
    try:
        args_res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=2,
            check=False,
        )
        if args_res.returncode == 0 and args_res.stdout.strip():
            argv = args_res.stdout.strip().split()
    except (OSError, subprocess.SubprocessError):
        argv = []
    return {
        "pid": pid,
        "ppid": ppid,
        "state": state,
        "start_token": start_token,
        "boot_id": None,
        "comm": comm,
        "argv": argv,
    }


def _inspect_pid(pid: int, *, proc_root: Path | None = None, identity_only: bool = False) -> dict | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    proc = proc_root if proc_root is not None else Path("/proc")
    if proc_root is not None or proc.is_dir():
        boot_id = _read_boot_id(proc)
        return _parse_proc_entry(proc, pid, boot_id, identity_only=identity_only)
    return _parse_ps_entry(pid)


def _to_identity(entry: dict) -> dict:
    return {
        "pid": int(entry["pid"]),
        "start_token": entry.get("start_token"),
        "boot_id": entry.get("boot_id"),
    }


def capture_process_identity(pid: int, *, proc_root: Path | None = None) -> dict | None:
    """Capture `{pid, start_token, boot_id}` for a live non-zombie process, or return `None`."""
    entry = _inspect_pid(pid, proc_root=proc_root, identity_only=True)
    return _to_identity(entry) if entry is not None else None


def _may_be_local_time_of(stored: str, live: str) -> bool:
    """Whether a start token without a zone, of an earlier version, can be the time `live` in some time zone."""
    if stored.endswith(_PS_ZONE) or stored.isdigit():
        return False
    live = live.removesuffix(_PS_ZONE)
    if not (_ENGLISH_DATE.fullmatch(stored) and _ENGLISH_DATE.fullmatch(live)):
        return True  # written in another language, which does not show that the process ended
    try:
        distance = datetime(*parsedate(stored)[:6]) - datetime(*parsedate(live)[:6])
    except ValueError:  # no such day or time
        return True
    return abs(distance) <= timedelta(hours=14)  # no zone is further from UTC


def is_process_alive(owner_process: dict | None, *, proc_root: Path | None = None) -> bool:
    """Return `True` when `owner_process` is absent (legacy record) or still matches a live process."""
    if owner_process is None or not isinstance(owner_process, dict):
        return True
    pid = owner_process.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    live = capture_process_identity(pid, proc_root=proc_root)
    if live is None:
        return False
    rec_boot = owner_process.get("boot_id")
    if isinstance(rec_boot, str) and rec_boot and live.get("boot_id") and rec_boot != live["boot_id"]:
        return False
    rec_start, live_start = owner_process.get("start_token"), live.get("start_token")
    if isinstance(rec_start, str) and rec_start and live_start and rec_start != live_start:
        return live_start.endswith(_PS_ZONE) and _may_be_local_time_of(rec_start, live_start)
    return True


def _binary_base(entry: dict) -> str:
    comm = str(entry.get("comm") or "").strip()
    if " (" in comm:
        comm = comm.split(" (", 1)[0].strip()
    argv = entry.get("argv") or []
    first = Path(argv[0]).name.lstrip("-") if argv else ""
    if first in host_agent_binaries() or first in _SHELL_NAMES or first in _TRANSIENT_WRAPPERS:
        return first
    return comm.lstrip("-") or first


def _is_supervisor_boundary(entry: dict) -> bool:
    comm = str(entry.get("comm") or "").strip().lower()
    argv = entry.get("argv") or []
    arg0 = Path(argv[0]).name.lower() if argv else ""
    return comm in _SUPERVISOR_BOUNDARIES or arg0 in _SUPERVISOR_BOUNDARIES


def _is_daemon_agent(entry: dict) -> bool:
    argv = entry.get("argv") or []
    joined = " ".join(argv)
    return (
        "--managed-daemon" in argv
        or "app-server" in argv
        or ("remote-control" in argv and "serve" in argv)
        or "codex-code-mode" in joined
    )


def _is_transient_wrapper(entry: dict) -> bool:
    base = _binary_base(entry)
    if base in _TRANSIENT_WRAPPERS:
        return True
    if base in _SHELL_NAMES:
        argv = entry.get("argv") or []
        # Options such as -o consume the next argument; after -- an operand is a script.
        args = iter(argv[1:])
        for option in args:
            if option == "--":
                return next(args, None) is not None
            if option == "-" or not option.startswith(("-", "+")):
                return True
            if option.startswith("--"):
                if option in ("--rcfile", "--init-file"):
                    next(args, None)
                continue
            if option.startswith("-") and "c" in option[1:]:
                return True
            if "o" in option[1:] or "O" in option[1:]:
                next(args, None)
    return False


def _namespace_local_processes(proc: Path, start_pid: int) -> bool:
    """Reject local PIDs when procfs identifies a different PID view."""
    try:
        status = (proc / "self" / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        status = ""
    for line in status.splitlines():
        if line.startswith("NSpid:"):
            try:
                pids = [int(value) for value in line.split()[1:]]
            except ValueError:
                break
            if (len(pids) > 1 and pids[0] != os.getpid() == pids[-1]
                    and start_pid in (os.getpid(), os.getppid())):
                return True
            break
    init = _parse_proc_entry(proc, 1, _read_boot_id(proc))
    return init is not None and _binary_base(init).lower() not in _HOST_INIT_NAMES


def discover_owner_process(start_pid: int | None = None, *, proc_root: Path | None = None) -> dict | None:
    """Walk parent PIDs from `start_pid` to select the owning agent or session process."""
    cur = os.getpid() if start_pid is None else start_pid
    chain: list[dict] = []
    visited: set[int] = set()
    while isinstance(cur, int) and cur > 1 and cur not in visited and len(visited) < 64:
        visited.add(cur)
        entry = _inspect_pid(cur, proc_root=proc_root)
        if entry is None:
            break
        if _is_supervisor_boundary(entry):
            break
        chain.append(entry)
        cur = int(entry.get("ppid") or 0)

    proc = proc_root if proc_root is not None else Path("/proc")
    if (proc_root is not None or proc.is_dir()) and _namespace_local_processes(
        proc, os.getpid() if start_pid is None else start_pid
    ):
        return None

    if not chain:
        return capture_process_identity(os.getpid() if start_pid is None else start_pid, proc_root=proc_root)

    binaries = host_agent_binaries()
    for entry in chain:
        if _binary_base(entry) in binaries and not _is_daemon_agent(entry):
            return _to_identity(entry)

    for entry in chain:
        if not _is_transient_wrapper(entry):
            return _to_identity(entry)

    return None


def discover_owner_session(
    host: str,
    explicit_session_id: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict | None:
    """Resolve `{host, session_id}` for the calling coordinator conversation, if present."""
    if explicit_session_id is not None:
        cleaned = str(explicit_session_id).strip()
        if not cleaned or len(cleaned) > 256 or any(ord(ch) < 32 for ch in cleaned):
            return None
        return {"host": host, "session_id": cleaned}

    environ = os.environ if env is None else env
    candidates: list[tuple[str, str]] = [("AGROUTE_SESSION_ID", host)]
    ordered = registered_agents()
    # Keep built-in precedence (agy, codex, claude) before extra registered adapters.
    priority = [a for a in ("agy", "codex", "claude") if a in ordered] + [
        a for a in ordered if a not in ("agy", "codex", "claude")
    ]
    for name in priority:
        for env_key in get_adapter(name).session_env_vars:
            candidates.append((env_key, name))
    for env_key, inferred_host in candidates:
        raw = environ.get(env_key)
        if not raw:
            continue
        cleaned = raw.strip()
        if cleaned and len(cleaned) <= 256 and not any(ord(ch) < 32 for ch in cleaned):
            return {"host": inferred_host, "session_id": cleaned}
    return None


def _extract_cli_worker_args(entry: dict) -> tuple[str, str | None] | None:
    """Return `(agent, model)` if `entry` is a non-interactive CLI worker invocation, else `None`."""
    if _is_daemon_agent(entry):
        return None
    by_binary = {}
    for name in registered_agents():
        adapter = get_adapter(name)
        if adapter.cli_binary:
            by_binary[adapter.cli_binary] = adapter

    argv = entry.get("argv") or []
    matched_adapter = None
    rest: list[str] = []
    for idx, token in enumerate(argv[:4]):
        base = Path(token).name.lstrip("-")
        if base in by_binary:
            matched_adapter = by_binary[base]
            rest = list(argv[idx + 1 :])
            break
    if matched_adapter is None:
        comm = str(entry.get("comm") or "").strip().lstrip("-")
        if " (" in comm:
            comm = comm.split(" (", 1)[0].strip()
        if comm in by_binary:
            matched_adapter = by_binary[comm]
            rest = list(argv[1:])

    if matched_adapter is None or not matched_adapter.matches_cli_worker_argv(rest):
        return None

    model: str | None = None
    for i, tok in enumerate(rest):
        if tok in ("--model", "-m") and i + 1 < len(rest):
            model = rest[i + 1].strip() or None
            break
        if tok.startswith("--model="):
            model = tok.split("=", 1)[1].strip() or None
            break
    return matched_adapter.name, model


def _list_live_entries(proc_root: Path | None = None) -> dict[int, dict]:
    proc = proc_root if proc_root is not None else Path("/proc")
    entries: dict[int, dict] = {}
    if proc_root is not None or proc.is_dir():
        boot_id = _read_boot_id(proc)
        try:
            children = list(proc.iterdir())
        except OSError:
            return {}
        for item in children:
            name = item.name
            if not name.isdigit():
                continue
            pid = int(name)
            if pid <= 0:
                continue
            parsed = _parse_proc_entry(proc, pid, boot_id)
            if parsed is not None:
                entries[pid] = parsed
        return entries

    try:
        res = subprocess.run(
            ["ps", "-eo", "pid="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode != 0:
        return {}
    for tok in res.stdout.split():
        if tok.isdigit():
            pid = int(tok)
            if pid > 0:
                parsed = _parse_ps_entry(pid)
                if parsed is not None:
                    entries[pid] = parsed
    return entries


def _is_descendant_of(pid: int, ancestor_pid: int, inspect: Callable[[int], dict | None]) -> bool:
    cur = pid
    visited: set[int] = set()
    while cur > 0 and cur not in visited and len(visited) < 64:
        if cur == ancestor_pid:
            return True
        visited.add(cur)
        entry = inspect(cur)
        if entry is None:
            return False
        cur = int(entry.get("ppid") or 0)
    return False


def is_same_process(identity: dict) -> bool:
    """`is_process_alive`, but `False` without a start token: another process may have got the same number."""
    token = identity.get("start_token")
    return isinstance(token, str) and token != "" and is_process_alive(identity)


def is_this_process_or_ancestor(identity: dict) -> bool:
    return _is_descendant_of(os.getpid(), identity["pid"], _inspect_pid)


def capture_cli_attach_process(pid: int, *, owner_process: dict | None = None) -> tuple[dict | None, bool]:
    """Capture the identity and classify a legacy attach PID from the same process inspection."""
    entry = _inspect_pid(pid)
    if entry is None:
        return None, False
    identity = _to_identity(entry)
    if _extract_cli_worker_args(entry) is not None:
        return identity, True
    if not isinstance(owner_process, dict) or pid == owner_process.get("pid") or not is_process_alive(owner_process):
        return identity, False
    return identity, _is_descendant_of(entry["ppid"], owner_process["pid"], _inspect_pid)


def discover_live_cli_worker_process(
    target_agent: str,
    model: str | None = None,
    *,
    owner_pid: int | None = None,
    exclude_pids: set[int] | None = None,
    proc_root: Path | None = None,
) -> dict | None:
    """Find a live non-daemon CLI worker for `(target_agent, model)` inside the `owner_pid` process tree.

    Only descendants of `owner_pid` qualify, so another session's worker is never bound. Without a
    known owner nothing is returned.
    """
    if not isinstance(owner_pid, int) or owner_pid <= 0:
        return None
    excluded = exclude_pids or set()
    entries = _list_live_entries(proc_root=proc_root)
    candidates: list[tuple[int, int, dict]] = []
    for pid, entry in entries.items():
        if pid in excluded:
            continue
        parsed = _extract_cli_worker_args(entry)
        if parsed is None:
            continue
        proc_agent, proc_model = parsed
        if proc_agent != target_agent:
            continue
        if model and proc_model and proc_model != model:
            continue
        if pid == owner_pid or not _is_descendant_of(pid, owner_pid, entries.get):
            continue
        raw_start = entry.get("start_token")
        start_rank = int(raw_start) if isinstance(raw_start, str) and raw_start.isdigit() else 0
        candidates.append((start_rank, pid, entry))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return _to_identity(candidates[0][2])
