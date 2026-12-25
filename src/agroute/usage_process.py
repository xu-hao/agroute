"""The one place that runs a usage command (#359).

A usage command runs in a new session, so it is not in the terminal's foreground group and Ctrl-C
does not reach it. agr ends the command, and what it started, when the command runs past its
time limit or when agr itself is interrupted: first SIGTERM to the process group, then SIGKILL
after END_GRACE_SECONDS. A command that ends in time is not ended here.
"""

from __future__ import annotations

from contextlib import suppress
import os
import signal
import subprocess
import time

END_GRACE_SECONDS = 1.5


def start(argv, **kwargs) -> subprocess.Popen:
    """Start `argv` as the leader of a new session, so that its process group id is its pid."""
    return subprocess.Popen(argv, start_new_session=True, **kwargs)


def _signal_group(pgid: int, sig: int) -> None:
    with suppress(OSError):  # the group has no member left
        os.killpg(pgid, sig)


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except OSError:
        return False
    return True


def end(proc: subprocess.Popen, grace: float = END_GRACE_SECONDS) -> None:
    """End the group of `proc`: SIGTERM, then SIGKILL after `grace` seconds. Returns with `proc` reaped."""
    pgid = proc.pid
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()  # reaps the leader, so that only group members still alive keep the group
        if proc.returncode is not None and not _group_alive(pgid):
            return
        time.sleep(0.02)
    _signal_group(pgid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)


def _collect_after_end(proc: subprocess.Popen):
    """The output the command wrote, read once its group has ended; (None, None) if a pipe stays open."""
    try:
        return proc.communicate(timeout=END_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        for handle in (proc.stdout, proc.stderr):
            if handle is not None:
                handle.close()
        return None, None


def run(argv, *, cwd, timeout: float) -> subprocess.CompletedProcess:
    """`subprocess.run` for a usage command with text output and no stdin.

    Past `timeout` the group is ended and TimeoutExpired carries the output written so far. An
    interrupt of agr ends the group before it propagates.
    """
    proc = start(
        argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        end(proc)
        stdout, stderr = _collect_after_end(proc)
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr) from None
    except BaseException:
        end(proc)
        for handle in (proc.stdout, proc.stderr):
            if handle is not None:
                handle.close()
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
