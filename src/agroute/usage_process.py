"""Usage and model-list commands, and the end of what they started (#359, #376).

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
from contextlib import ExitStack, contextmanager, suppress
import contextvars
import os
import signal
import subprocess
import sys
import threading
import time

from . import process_launch
from .validation import AgRouteError

READ_AFTER_KILL_SECONDS = 0.5  # the output of a pipe that a process outside the tree still holds
STOP_WAIT_SECONDS = 0.5  # the time for every thread of a process to show as stopped after SIGSTOP
_PIDFD = hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
_TERMINATE_SIGNALS = tuple(
    sig for name in ("SIGTERM", "SIGHUP", "SIGBREAK") if (sig := getattr(signal, name, None)) is not None
)
_Stat = namedtuple("_Stat", "ppid state start")
_LOCK = threading.RLock()  # guards _LIVE and the closed flags; reentrant, as a signal handler can run inside it
_LIVE: set = set()  # every command that runs now, for SIGTERM and SIGHUP (a settled one has left)
_SCREEN: contextvars.ContextVar = contextvars.ContextVar("usage_screen", default=None)
_STARTING = 0  # commands between their registration and the return of their start; changed under _LOCK
_PENDING: list = []  # the signals that came during a start: passed on once it has returned


class Screen:
    """The screen of agr tui: close() ends the commands its checks started and lets none of them start another."""

    closed = False

    def run(self, call):
        """Call on this thread: the commands it starts belong to this screen."""
        token = _SCREEN.set(self)
        try:
            return call()
        finally:
            _SCREEN.reset(token)

    def close(self) -> None:
        with _LOCK:
            self.closed = True
            running = [cmd for cmd in _LIVE if cmd._screen is self]
        for cmd in running:
            cmd.end()


def screen_closed() -> bool:
    screen = _SCREEN.get()
    return screen is not None and screen.closed


@contextmanager
def terminate_guard():
    """On the main thread, while a command runs: termination signals end every command, then exit by the signal."""
    installed = []
    if threading.current_thread() is threading.main_thread():
        for signum in _TERMINATE_SIGNALS:
            if signal.getsignal(signum) == signal.SIG_DFL:
                signal.signal(signum, _on_terminate)
                installed.append(signum)
    try:
        yield
    finally:
        for signum in installed:
            signal.signal(signum, signal.SIG_DFL)


def _reraise_signal(signum: int) -> None:
    if sys.platform == "win32":
        signal.raise_signal(signum)
    else:
        os.kill(os.getpid(), signum)


def _on_terminate(signum, frame) -> None:
    with _LOCK:
        if _STARTING:  # a start on this thread is under way: the signal is passed on when it has returned
            _PENDING.append(signum)
            return
        running = list(_LIVE)
    for cmd in running:
        cmd.end()
    signal.signal(signum, signal.SIG_DFL)
    _reraise_signal(signum)


class _Guard:
    """Interrupt state of one command. The first Ctrl-C starts the end and is remembered; any others are
    absorbed. When the command is over, the remembered interrupt is passed on to the caller's handler."""

    def __init__(self) -> None:
        self.ending = False
        self.starting = False  # the start is under way: a Ctrl-C is remembered, and takes effect when it has returned
        self.interrupt = None  # (signum, frame) of the Ctrl-C to pass on


@contextmanager
def _interrupt_guard():
    guard = _Guard()
    previous = _caller_handler()
    if previous is None:  # not the main thread, ignored, or not set from Python: nothing to take over
        yield guard
        return

    def on_sigint(signum, frame):
        if guard.interrupt is not None:
            return
        guard.interrupt = (signum, frame)
        if guard.starting:  # during the start: __enter__ raises it once Popen has returned, or passes it on
            return
        if not guard.ending:  # a Ctrl-C while the command runs: unwind to its end, which runs next
            guard.ending = True
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_sigint)
    try:
        yield guard
    finally:
        signal.signal(signal.SIGINT, previous)
        if guard.interrupt is not None:
            _pass_on(previous, *guard.interrupt)


def _caller_handler():
    """The SIGINT handler of the calling program that the guard takes over, or None to leave SIGINT alone:
    off the main thread, when ignored, and when it was not set from Python (it could not be restored)."""
    if threading.current_thread() is not threading.main_thread():
        return None
    previous = signal.getsignal(signal.SIGINT)
    if previous is None or previous == signal.SIG_IGN:
        return None
    return previous


def _pass_on(previous, signum, frame) -> None:
    """Call the caller's handler once the end is done; for the default action the process ends."""
    if previous == signal.SIG_DFL:
        if sys.platform == "win32" and signum == signal.SIGINT:
            signal.default_int_handler(signum, frame)
        else:
            _reraise_signal(signum)
    else:
        previous(signum, frame)


class Command:
    """One usage command as a context manager: leaving the block ends it unless it settled (see module doc)."""

    def __init__(self, argv, **popen_kwargs) -> None:
        self.argv = argv
        self.popen_kwargs = popen_kwargs
        self.proc: subprocess.Popen | None = None
        self._launched: process_launch.LaunchedProcess | None = None
        self._settled_wait: float | None = None
        self._stack = ExitStack()
        self._guard = None
        self._screen = _SCREEN.get()

    def __enter__(self) -> Command:
        global _STARTING
        try:
            self._guard = self._stack.enter_context(_interrupt_guard())
            self._stack.enter_context(terminate_guard())
            with _LOCK:  # the check and the start are one step, so that a close cannot miss the command
                if self._screen is not None and self._screen.closed:
                    raise AgRouteError("usage probe: agr tui was closed, so the check does not start")
                _STARTING += 1
                self._guard.starting = True
                _LIVE.add(self)  # before the start: a signal during it finds the command
                try:
                    # Usage probes use kill_on_close=False so settle() can release the Job Object
                    # without terminating descendants that a settled command left behind.
                    self._launched = process_launch.launch_process(
                        self.argv,
                        kill_on_close=False,
                        popen=subprocess.Popen,
                        **self.popen_kwargs,
                    )
                    self.proc = self._launched.proc
                except BaseException:
                    _LIVE.discard(self)
                    raise
                finally:
                    self._guard.starting = False
                    _STARTING -= 1
                    if _PENDING and not _STARTING:  # a signal came during the start: it ends this command too
                        _reraise_signal(_PENDING.pop(0))
            if self._guard.interrupt is not None:  # a Ctrl-C came during the start: it takes effect now, once
                raise KeyboardInterrupt
        except BaseException:
            if self.proc is not None:  # __exit__ does not run when __enter__ raises: the tree is ended here
                self.end()
                with _LOCK: _LIVE.discard(self)
            self._stack.close()  # passes on a remembered Ctrl-C to the caller's handler, which raises it
            raise
        return self

    def settle(self, wait: float = 2.0) -> None:
        """The command answered: on exit only its direct process is ended, as it was before."""
        self._settled_wait = wait
        with _LOCK: _LIVE.discard(self)

    def end(self) -> None:
        """End the command and its descendants now, at a time limit."""
        self._guard.ending = True
        if self._launched is not None and sys.platform == "win32":
            self._launched.terminate_tree()
        else:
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
                    if self._launched is not None:
                        self._launched.close_job()
                elif self._launched is not None and sys.platform == "win32":
                    self._launched.terminate_tree()
                else:
                    end_tree(self.proc)
                for stream_name in ("stdin", "stdout", "stderr"):
                    handle = getattr(self.proc, stream_name, None)
                    if handle is None:
                        continue
                    if stream_name != "stdin":
                        # On Windows, Popen._communicate's daemon reader thread holds BufferedReader's
                        # mutex until EOF; closing the pipe while it is alive blocks indefinitely.
                        reader = getattr(self.proc, f"{stream_name}_thread", None)
                        if reader is not None and reader.is_alive():
                            continue
                    with suppress(OSError, ValueError):
                        handle.close()
        finally:
            if self._launched is not None:
                self._launched.close_job()
            with _LOCK: _LIVE.discard(self)
            self._stack.__exit__(exc_type, exc, tb)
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
    """Kill proc and its descendants, then proc itself whatever process inspection said. Returns with proc reaped.

    On POSIX, each process is stopped before its children are read, and the kill runs in a finally so
    a signal handler cannot leave the tree stopped. On Windows, descendants are verified through
    ``agroute.liveness`` process identity and monotonic creation times before terminating.
    """
    if sys.platform == "win32":
        from . import liveness

        identity = liveness.capture_process_identity(proc.pid) if proc.returncode is None else None
        process_launch.terminate_win32_tree_fallback(proc, identity)
        return
    members: dict[int, dict] = {}
    try:
        if proc.returncode is None:  # a reaped pid may already belong to another process
            _freeze_tree(proc.pid, members)
    finally:
        for member in members.values():
            info = _stat(member["pid"])
            if info is not None and info.start == member["start"]:
                _send(member["pid"], member["fd"], signal.SIGKILL)
            _close(member["fd"])
        if proc.poll() is None:
            proc.kill()
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)


def _freeze_tree(root: int, members: dict[int, dict]) -> None:
    """Stop root and every descendant into `members`, reading each one's children only after it is stopped."""
    attempted: set[int] = set()
    pending = [(root, os.getpid())]
    while pending:
        for pid, parent in pending:
            if pid not in attempted:
                attempted.add(pid)
                _freeze(pid, parent, members)
        pending = [(kid, pid) for pid in list(members) for kid in _children(pid) if kid not in attempted]


def _freeze(pid: int, parent: int, members: dict[int, dict]) -> None:
    fd = None
    if _PIDFD:  # the descriptor pins the process, so the pid cannot be reused under it
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        except OSError:
            fd = None  # refused (old kernel, container): the process is signalled by pid instead
    info = _stat(pid)
    if info is None or info.ppid != parent:
        _close(fd)
        return
    members[pid] = {"pid": pid, "fd": fd, "start": info.start}  # recorded first, so the kill can reach it
    _send(pid, fd, signal.SIGSTOP)
    _wait_stopped(pid)


def _wait_stopped(pid: int) -> None:
    """SIGSTOP reaches the threads of a process one at a time: wait, for a short time, until each shows as stopped,
    so that no thread can still fork when the children are read."""
    deadline = time.monotonic() + STOP_WAIT_SECONDS
    while not _all_stopped(pid) and time.monotonic() < deadline:
        time.sleep(0.005)


def _all_stopped(pid: int) -> bool:
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return True  # gone
    for tid in tids:
        info = _read_stat(f"/proc/{pid}/task/{tid}/stat")
        if info is not None and info.state not in ("T", "t", "Z", "X"):
            return False
    return True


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
    return _read_stat(f"/proc/{pid}/stat")


def _read_stat(path: str) -> _Stat | None:
    try:
        with open(path, "rb") as handle:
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
