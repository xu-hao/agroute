"""Usage commands, and the end of what they started (#359).

A usage command runs in the process group and session of agr and inherits its stdin and terminal,
as it did before, so every signal that a terminal or a caller sends to the group reaches it.

When a command runs past its time limit, fails, or is interrupted while it runs, end_tree() ends it
with every descendant that can be found through /proc. Each process is stopped before its children
are read, so none can start a process unseen, and then all of them are killed; there is no grace
period. A process whose parent has already ended is not a descendant and is left alone.

A command that answered and ended is not touched beyond its direct process (stop_leader), and what
such a command left behind keeps running.
"""

from __future__ import annotations

from collections import namedtuple
from contextlib import contextmanager, suppress
import os
import selectors
import signal
import subprocess
import threading

READ_AFTER_KILL_SECONDS = 0.5  # the output of a pipe that a process outside the tree still holds
_PIDFD = hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
_Stat = namedtuple("_Stat", "ppid state start")


class _Guard:
    """Interrupt state of one command: the first Ctrl-C raises; later ones are ignored while it ends."""

    def __init__(self) -> None:
        self.ending = False


@contextmanager
def _interrupt_guard():
    guard = _Guard()
    if threading.current_thread() is not threading.main_thread():
        yield guard
        return
    previous = signal.getsignal(signal.SIGINT)

    def on_sigint(signum, frame):
        if guard.ending:
            return
        guard.ending = True
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_sigint)
    try:
        yield guard
    finally:
        signal.signal(signal.SIGINT, previous if previous is not None else signal.SIG_DFL)


class Command:
    """One usage command as a context manager: leaving the block ends it unless it settled (see module doc)."""

    def __init__(self, argv, **popen_kwargs) -> None:
        self.argv = argv
        self.popen_kwargs = popen_kwargs
        self.proc: subprocess.Popen | None = None
        self._settled_wait: float | None = None
        self._guard_cm = None
        self._guard = None

    def __enter__(self) -> Command:
        self._guard_cm = _interrupt_guard()
        self._guard = self._guard_cm.__enter__()
        try:
            self.proc = subprocess.Popen(self.argv, **self.popen_kwargs)
        except BaseException:
            self._guard_cm.__exit__(None, None, None)
            raise
        return self

    def settle(self, wait: float = 2.0) -> None:
        """The command answered: on exit only its direct process is ended, as it was before."""
        self._settled_wait = wait

    def end(self) -> None:
        """End the command and its descendants now, at a time limit."""
        self._guard.ending = True
        end_tree(self.proc)

    def read_after_end(self):
        """The output written so far, once the tree has been ended; a pipe still held is given up after a short wait."""
        try:
            return self.proc.communicate(timeout=READ_AFTER_KILL_SECONDS)
        except subprocess.TimeoutExpired as exc:
            return exc.stdout, exc.stderr

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            self._guard.ending = True
            if self.proc is not None:
                if self._settled_wait is not None:
                    stop_leader(self.proc, self._settled_wait)
                else:
                    end_tree(self.proc)
                for handle in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                    if handle is not None:
                        with suppress(OSError):
                            handle.close()
        finally:
            self._guard_cm.__exit__(None, None, None)
        return False


def run(argv, *, cwd, timeout: float, stdin=None) -> subprocess.CompletedProcess:
    """`subprocess.run` for a usage command with text output. Past `timeout` the command and its
    descendants are ended, and TimeoutExpired carries the output that was written."""
    with Command(argv, cwd=cwd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                 text=True, encoding="utf-8", errors="replace") as cmd:
        try:
            stdout, stderr = cmd.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            cmd.end()
            stdout, stderr = cmd.read_after_end()
            raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr) from None
        cmd.settle()
        return subprocess.CompletedProcess(argv, cmd.proc.returncode, stdout, stderr)


def stop_leader(proc: subprocess.Popen, wait: float = 2.0) -> None:
    """The direct process only: SIGTERM, then SIGKILL after `wait` seconds."""
    try:
        proc.terminate()
        proc.wait(timeout=wait)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=wait)
        except (OSError, subprocess.TimeoutExpired):
            pass


def end_tree(proc: subprocess.Popen) -> None:
    """SIGKILL proc and its descendants. Returns with proc reaped."""
    if proc.returncode is None:  # a reaped pid may already belong to another process
        members = _freeze_tree(proc.pid)
        for member in members.values():
            info = _stat(member["pid"])
            if info is not None and info.start == member["start"] and info.state != "Z":
                _send(member["pid"], member["fd"], signal.SIGKILL)
            _close(member["fd"])
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2)


def _freeze_tree(root: int) -> dict[int, dict]:
    """Stop root and every descendant, reading each one's children only after it is stopped."""
    members: dict[int, dict] = {}
    attempted: set[int] = set()
    pending = [(root, os.getpid())]
    while pending:
        for pid, parent in pending:
            if pid in attempted:
                continue
            attempted.add(pid)
            member = _freeze(pid, parent)
            if member is not None:
                members[pid] = member
        pending = [(kid, pid) for pid in members for kid in _children(pid) if kid not in attempted]
    return members


def _freeze(pid: int, parent: int) -> dict | None:
    fd = None
    if _PIDFD:  # the descriptor pins the process, so the pid cannot be reused under it
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            return None
    info = _stat(pid)
    if info is None or info.ppid != parent or info.state == "Z":
        _close(fd)
        return None
    _send(pid, fd, signal.SIGSTOP)
    return {"pid": pid, "fd": fd, "start": info.start}


def _send(pid: int, fd: int | None, sig: int) -> None:
    with suppress(OSError):
        if fd is not None:
            signal.pidfd_send_signal(fd, sig)
        else:
            os.kill(pid, sig)


def _close(fd: int | None) -> None:
    if fd is not None:
        with suppress(OSError):
            os.close(fd)


def _stat(pid: int) -> _Stat | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            text = handle.read().decode("ascii", "replace")
        fields = text.rsplit(")", 1)[1].split()
        return _Stat(int(fields[1]), fields[0], int(fields[19]))
    except (OSError, IndexError, ValueError):
        return None


def _children(pid: int) -> list[int]:
    """Direct children from /proc/PID/task/TID/children, or from every ppid where the kernel lacks that file."""
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return []
    kids: list[int] = []
    for tid in tids:
        try:
            with open(f"/proc/{pid}/task/{tid}/children") as handle:
                kids.extend(int(text) for text in handle.read().split())
        except FileNotFoundError:
            return _scan_children(pid)
        except OSError:
            continue
    return kids


def _scan_children(pid: int) -> list[int]:
    found = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            info = _stat(int(entry))
            if info is not None and info.ppid == pid:
                found.append(int(entry))
    return found
