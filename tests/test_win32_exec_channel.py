"""Tests for Win32 `agr exec` control channel, pipe readiness, and security boundary."""

from __future__ import annotations

import ctypes
import gc
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import threading
import time
import weakref

import pytest

from agroute import exec_channel as xc
from agroute import win32_pipe as wp
from agroute.validation import AgRouteError


@pytest.mark.parametrize("changing_session", [False, True])
def test_session_save_attempts_have_growing_distance_and_one_eof_attempt(monkeypatch, changing_session):
    clock = [0.0]
    moments = iter([0, 0.1, 0.9, 1, 1.1, 5.9, 6, 6.1, 35.9, 36, 36.1, 90])

    class WorkerOutput:
        def readline(self):
            moment = next(moments, None)
            if moment is None:
                clock[0] = 100
                return b""
            clock[0] = moment
            session = f"pending-{moment}" if changing_session else "pending"
            return json.dumps({"type": "system", "subtype": "init", "session_id": session}).encode() + b"\n"

    monkeypatch.setattr(xc, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    proc = SimpleNamespace(stdin=io.BytesIO(), stdout=WorkerOutput(), returncode=23,
                           wait=lambda **kwargs: 23)
    attempts = []

    def refused(session):
        attempts.append(clock[0])
        return False

    supervisor = xc.ExecSupervisor(xc.ClaudeChannel(["claude"], "task"), proc, io.BytesIO(),
                                   None, on_session=refused, is_win32=False)
    try:
        supervisor.start()
        assert supervisor.wait() == 23
    finally:
        supervisor.shutdown()
    assert attempts == [0, 1, 6, 36, 100]


class _FakePipeBroker:
    """In-memory Win32 Named Pipe simulator for testing `Win32PipeApi` on Linux.

    A pending operation ends only in `get_overlapped_result`. Until then `violations` notes a freed
    OVERLAPPED structure and a closed pipe or event handle. As on Windows, `disconnect_named_pipe` drops
    what the client has not read, and closing the server's handle does not.
    """

    def __init__(self, *, owner_matches: bool = True):
        self.owner_matches = owner_matches
        self.next_handle = 100
        self.servers: dict[int, dict] = {}  # handle -> {"name", "listening", "conn"}
        self.clients: dict[int, dict] = {}  # handle -> connection
        self.events: dict[int, threading.Event] = {}
        self.written_to_unverified: list[bytes] = []
        self.cond = threading.Condition(threading.RLock())
        self.pending: dict[int, dict] = {}  # event handle -> operation
        self.violations: list[str] = []

    def _new_handle(self) -> int:
        self.next_handle += 1
        return self.next_handle

    def _start_pending(self, handle: int, overlapped, finish) -> tuple[bool, int]:
        """`finish()` gives `(data size, error)` once the operation can end, before that `None`."""
        event = overlapped.hEvent

        def freed(_ref) -> None:
            if event in self.pending:
                self.violations.append("OVERLAPPED freed while its operation is pending")

        self.pending[event] = {
            "handle": handle, "ref": weakref.ref(overlapped, freed), "finish": finish, "cancelled": False,
        }
        return False, wp.ERROR_IO_PENDING

    def _changed(self) -> None:
        for event, op in self.pending.items():
            if op["finish"](peek=True) is not None:
                self.events[event].set()
        self.cond.notify_all()

    def api(self, *, file_type: int = wp.FILE_TYPE_PIPE, peek_seq: list[tuple[bool, int, int]] | None = None) -> wp.Win32PipeApi:
        broker = self
        peek_iter = iter(peek_seq or [(True, 5, 0)])

        def create_named_pipe(name, open_mode, pipe_mode, max_instances, out_buf, in_buf, default_timeout, sa):
            with broker.cond:
                count = sum(server["name"] == name for server in broker.servers.values())
                if (open_mode & wp.FILE_FLAG_FIRST_PIPE_INSTANCE) and count:
                    return wp.INVALID_HANDLE_VALUE, wp.ERROR_ACCESS_DENIED
                if count >= max_instances:
                    return wp.INVALID_HANDLE_VALUE, wp.ERROR_PIPE_BUSY
                handle = broker._new_handle()
                broker.servers[handle] = {"name": name, "listening": True, "conn": None}
                return handle, 0

        def connect_named_pipe(handle: int, overlapped):
            with broker.cond:
                server = broker.servers[handle]
                if server["conn"] is not None:
                    return False, wp.ERROR_NO_DATA if server["conn"]["client_closed"] else wp.ERROR_PIPE_CONNECTED
                server["listening"] = True
                return broker._start_pending(
                    handle, overlapped, lambda peek=False: (0, 0) if server["conn"] is not None else None
                )

        def disconnect_named_pipe(handle: int) -> bool:
            with broker.cond:
                server = broker.servers[handle]
                if server["conn"] is not None:
                    server["conn"]["s2c"].clear()
                    server["conn"]["server_closed"] = True
                server["conn"], server["listening"] = None, False
                broker._changed()
            return True

        def wait_named_pipe(name: str, timeout_ms: int) -> tuple[bool, int]:
            time.sleep(0.01)
            return True, 0

        def create_file(name, access, share, creation, flags):
            with broker.cond:
                servers = [server for server in broker.servers.values() if server["name"] == name]
                if not servers:
                    return wp.INVALID_HANDLE_VALUE, wp.ERROR_FILE_NOT_FOUND
                free = [server for server in servers if server["listening"] and server["conn"] is None]
                if not free:
                    return wp.INVALID_HANDLE_VALUE, wp.ERROR_PIPE_BUSY
                conn = {"c2s": bytearray(), "s2c": bytearray(), "client_closed": False, "server_closed": False}
                free[0]["conn"] = conn
                handle = broker._new_handle()
                broker.clients[handle] = conn
                broker._changed()
                return handle, 0

        def read_file(handle: int, size: int) -> tuple[bytes, int]:
            with broker.cond:
                conn = broker.clients[handle]
                broker.cond.wait_for(lambda: conn["s2c"] or conn["server_closed"], timeout=20)
                data = bytes(conn["s2c"][:size])
                del conn["s2c"][:size]
                return data, 0 if data else wp.ERROR_BROKEN_PIPE

        def write_file(handle: int, data: bytes) -> tuple[int, int]:
            with broker.cond:
                conn = broker.clients[handle]
                if not broker.owner_matches:
                    broker.written_to_unverified.append(data)
                if conn["server_closed"]:
                    return 0, wp.ERROR_NO_DATA
                conn["c2s"].extend(data)
                broker._changed()
            return len(data), 0

        def start_read(handle: int, buffer, overlapped) -> tuple[bool, int]:
            conn = broker.servers[handle]["conn"]
            target, size = weakref.ref(buffer), len(buffer)

            def finish(peek: bool = False):
                if not conn["c2s"]:
                    return (0, wp.ERROR_BROKEN_PIPE) if conn["client_closed"] else None
                data = bytes(conn["c2s"][:size])
                if not peek:
                    if target() is None:
                        broker.violations.append("buffer freed while its read is pending")
                    else:
                        ctypes.memmove(target(), data, len(data))
                    del conn["c2s"][:len(data)]
                return len(data), 0

            with broker.cond:
                result = broker._start_pending(handle, overlapped, finish)
                broker._changed()
                return result

        def start_write(handle: int, data: bytes, overlapped) -> tuple[bool, int]:
            with broker.cond:
                conn = broker.servers[handle]["conn"]
                if conn["client_closed"]:
                    return False, wp.ERROR_NO_DATA
                conn["s2c"].extend(data)
                overlapped.InternalHigh = len(data)
                broker._changed()
            return True, 0

        def close_handle(handle: int) -> bool:
            with broker.cond:
                if any(handle in (event, op["handle"]) for event, op in broker.pending.items()):
                    broker.violations.append(f"handle {handle} closed while an operation is pending")
                server = broker.servers.pop(handle, None)
                if server is not None and server["conn"] is not None:
                    server["conn"]["server_closed"] = True
                client = broker.clients.pop(handle, None)
                if client is not None:
                    client["client_closed"] = True
                broker.events.pop(handle, None)
                broker._changed()
            return True

        def create_event(manual_reset: bool, initial_state: bool) -> int:
            with broker.cond:
                handle = broker._new_handle()
                broker.events[handle] = threading.Event()
                return handle

        def set_event(handle: int) -> bool:
            broker.events[handle].set()
            return True

        def wait_for_any(handles: list[int], timeout_ms: int) -> int:
            deadline = time.monotonic() + timeout_ms / 1000.0
            while True:
                for index, handle in enumerate(handles):
                    if broker.events[handle].is_set():
                        return wp.WAIT_OBJECT_0 + index
                if time.monotonic() >= deadline:
                    return wp.WAIT_TIMEOUT
                time.sleep(0.001)

        def cancel_io_ex(handle: int, overlapped) -> bool:
            broker.pending[overlapped.hEvent]["cancelled"] = True
            return True

        def get_overlapped_result(handle: int, overlapped, wait: bool) -> tuple[bool, int, int]:
            with broker.cond:
                op = broker.pending.pop(overlapped.hEvent, None)
                if op is None:
                    return True, int(overlapped.InternalHigh or 0), 0
                result = op["finish"]()
                assert wait and (result or op["cancelled"]), "this wait would never end"
                count, err = result or (0, 995)  # ERROR_OPERATION_ABORTED
                return err == 0, count, err

        return wp.Win32PipeApi(
            get_osfhandle=lambda fd: 10 + fd,
            get_file_type=lambda handle: file_type,
            peek_named_pipe=lambda handle: next(peek_iter, (True, 0, 0)),
            create_named_pipe=create_named_pipe,
            connect_named_pipe=connect_named_pipe,
            disconnect_named_pipe=disconnect_named_pipe,
            wait_named_pipe=wait_named_pipe,
            create_file=create_file,
            read_file=read_file,
            write_file=write_file,
            start_read=start_read,
            start_write=start_write,
            close_handle=close_handle,
            create_event=create_event,
            set_event=set_event,
            wait_for_any=wait_for_any,
            cancel_io_ex=cancel_io_ex,
            get_overlapped_result=get_overlapped_result,
            current_user_sid=lambda: b"S-1-5-21-1000",
            private_security_attributes=lambda sid: (object(), lambda: None),
            verify_pipe_owner=lambda handle, expected_sid: broker.owner_matches,
        )


def test_win32_channel_paths_uses_named_pipe(tmp_path: Path) -> None:
    meta, pipe = xc.channel_paths(tmp_path, "route-1", is_win32=True)
    assert meta == tmp_path / "exec" / "route-1.json"
    assert str(pipe).startswith(r"\\.\pipe\agroute-")
    assert str(pipe).endswith("-route-1")


def test_win32_read_stdin_prompt_pipe_readiness() -> None:
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"hello win32\n")
        os.close(w_fd)
        w_fd = -1
        stream = os.fdopen(r_fd, "rb")
        broker = _FakePipeBroker()
        got = xc.read_stdin_prompt(
            stream, wait_s=0.1, is_win32=True, win32_api=broker.api(peek_seq=[(True, 12, 0)])
        )
        assert got == "hello win32\n"
        stream.close()
    finally:
        if w_fd != -1:
            os.close(w_fd)


def test_win32_read_stdin_prompt_broken_pipe_returns_none() -> None:
    r_fd, w_fd = os.pipe()
    try:
        os.close(w_fd)
        stream = os.fdopen(r_fd, "rb")
        broker = _FakePipeBroker()
        got = xc.read_stdin_prompt(
            stream, wait_s=0.05, is_win32=True, win32_api=broker.api(peek_seq=[(False, 0, wp.ERROR_BROKEN_PIPE)])
        )
        assert got is None
        stream.close()
    finally:
        pass


def test_win32_unverified_endpoint_never_receives_request(tmp_path: Path) -> None:
    broker = _FakePipeBroker(owner_matches=False)
    api = broker.api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-unverified", is_win32=True)
    # Create a server pipe owned by someone else
    api.create_named_pipe(
        str(pipe_path),
        wp.PIPE_ACCESS_DUPLEX | wp.FILE_FLAG_OVERLAPPED | wp.FILE_FLAG_FIRST_PIPE_INSTANCE,
        wp.PIPE_TYPE_BYTE,
        8,
        65536,
        65536,
        0,
        None,
    )
    reply = xc.control_request(pipe_path, {"op": "ping"}, is_win32=True, win32_api=api)
    assert reply is None
    assert broker.written_to_unverified == []


def test_win32_unreachable_endpoint_returns_none(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    api = broker.api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-missing", is_win32=True)
    assert xc.control_request(pipe_path, {"op": "ping"}, is_win32=True, win32_api=api) is None


def test_win32_supervisor_two_live_supervisors_rejected(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    api = broker.api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-dup", is_win32=True)

    class _DummyChannel:
        host = "codex"
        input_closed = False
        eof = False
        session_id = None
        cond = threading.Condition()

        def bind(self, fn):
            pass

        def start(self):
            pass

        def can_close(self):
            return False

        def send(self, msg):
            return {"steered": True}

        def interrupt(self):
            return {"interrupted": True}

        def finish(self):
            pass

    sup1 = xc.ExecSupervisor(_DummyChannel(), None, io.BytesIO(), pipe_path, is_win32=True, win32_api=api)
    sup1.bind_socket()
    serve_thread = threading.Thread(target=sup1._serve_loop, daemon=True)
    serve_thread.start()
    try:
        sup2 = xc.ExecSupervisor(_DummyChannel(), None, io.BytesIO(), pipe_path, is_win32=True, win32_api=api)
        with pytest.raises(AgRouteError, match="already has a live agr exec"):
            sup2.bind_socket()
    finally:
        sup1.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows Named Pipe test")
def test_native_win32_supervisor_ping_send_interrupt(tmp_path: Path) -> None:
    _, pipe_path = xc.channel_paths(tmp_path, "native-route")
    sent_messages: list[str] = []
    interrupted = []

    class _NativeChannel:
        host = "codex"
        input_closed = False
        eof = False
        session_id = "sess-1"
        cond = threading.Condition()

        def bind(self, fn):
            self._write = fn

        def start(self):
            pass

        def handle_line(self, raw):
            return raw

        def on_eof(self):
            self.eof = True

        def can_close(self):
            return False

        def send(self, msg):
            sent_messages.append(msg)
            return {"steered": True}

        def interrupt(self):
            interrupted.append(True)
            return {"interrupted": True}

        def exit_code(self, rc):
            return rc

        def finish(self):
            pass

    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; time.sleep(2)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    sup = xc.ExecSupervisor(_NativeChannel(), proc, io.BytesIO(), pipe_path)
    sup.bind_socket()
    sup.start()
    try:
        assert xc.control_request(pipe_path, {"op": "ping"}) == {"ok": True, "host": "codex"}
        assert xc.control_request(pipe_path, {"op": "send", "message": "hello"}) == {
            "ok": True,
            "host": "codex",
            "steered": True,
        }
        assert sent_messages == ["hello"]
        assert xc.control_request(pipe_path, {"op": "interrupt"}) == {
            "ok": True,
            "host": "codex",
            "interrupted": True,
        }
        assert interrupted == [True]
    finally:
        sup.shutdown()
        proc.terminate()
        proc.wait(timeout=5)


def test_win32_two_live_supervisors_independent_routes(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    api = broker.api()
    _, pipe1 = xc.channel_paths(tmp_path, "route-a", is_win32=True)
    _, pipe2 = xc.channel_paths(tmp_path, "route-b", is_win32=True)
    seen_a: list[str] = []
    seen_b: list[str] = []

    class _Chan:
        def __init__(self, sink: list[str]):
            self.host = "codex"
            self.input_closed = False
            self.eof = False
            self.session_id = None
            self.cond = threading.Condition()
            self._sink = sink

        def bind(self, fn):
            pass

        def start(self):
            pass

        def can_close(self):
            return False

        def send(self, msg):
            self._sink.append(msg)
            return {"steered": True}

        def interrupt(self):
            return {"interrupted": True}

        def finish(self):
            pass

    sup_a = xc.ExecSupervisor(_Chan(seen_a), None, io.BytesIO(), pipe1, is_win32=True, win32_api=api)
    sup_b = xc.ExecSupervisor(_Chan(seen_b), None, io.BytesIO(), pipe2, is_win32=True, win32_api=api)
    sup_a.bind_socket()
    sup_b.bind_socket()
    threading.Thread(target=sup_a._serve_loop, daemon=True).start()
    threading.Thread(target=sup_b._serve_loop, daemon=True).start()
    try:
        assert xc.control_request(pipe1, {"op": "send", "message": "msg-a"}, is_win32=True, win32_api=api)["ok"]
        assert xc.control_request(pipe2, {"op": "send", "message": "msg-b"}, is_win32=True, win32_api=api)["ok"]
        assert seen_a == ["msg-a"]
        assert seen_b == ["msg-b"]
    finally:
        sup_a.shutdown()
        sup_b.shutdown()


def test_win32_stale_endpoint_returns_none_after_shutdown(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    api = broker.api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-stale", is_win32=True)

    class _Chan:
        host = "codex"
        input_closed = False
        eof = False
        session_id = None
        cond = threading.Condition()

        def bind(self, fn):
            pass

        def start(self):
            pass

        def can_close(self):
            return False

        def finish(self):
            pass

    sup = xc.ExecSupervisor(_Chan(), None, io.BytesIO(), pipe_path, is_win32=True, win32_api=api)
    sup.bind_socket()
    sup.shutdown()
    assert xc.control_request(pipe_path, {"op": "ping"}, is_win32=True, win32_api=api) is None


class _QuietChannel:
    host = "codex"
    input_closed = property(lambda self: False, lambda self, value: None)  # so that it still takes messages
    session_id = None

    def __init__(self):
        self.cond = threading.Condition()
        self.eof = False

    def bind(self, fn):
        pass

    def start(self):
        pass

    def on_eof(self):
        self.eof = True

    def can_close(self):
        return False

    def finish(self):
        pass


class _EndedProc:
    def __init__(self):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()


def _started_supervisor(pipe_path: Path, api: wp.Win32PipeApi) -> xc.ExecSupervisor:
    sup = xc.ExecSupervisor(_QuietChannel(), _EndedProc(), io.BytesIO(), pipe_path, is_win32=True, win32_api=api)
    sup.bind_socket()
    sup.start()
    return sup


def test_win32_shutdown_ends_the_pending_connect_before_memory_and_handles_go(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    api = broker.api()
    for cycle in range(20):
        _, pipe_path = xc.channel_paths(tmp_path, f"route-stop-{cycle}", is_win32=True)
        sup = _started_supervisor(pipe_path, api)
        if cycle % 2:
            assert xc.control_request(pipe_path, {"op": "ping"}, is_win32=True, win32_api=api)["ok"]
        deadline = time.monotonic() + 5.0
        while not broker.pending and time.monotonic() < deadline:
            time.sleep(0.001)
        assert broker.pending, "the server never waited for a client"
        sup.shutdown()
        gc.collect()
        assert broker.violations == []
        assert broker.pending == {} and broker.events == {}


def test_win32_busy_connection_keeps_its_handles_after_shutdown_and_closes_them_last(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    api = broker.api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-busy", is_win32=True)
    sup = _started_supervisor(pipe_path, api)
    entered, release, replies = threading.Event(), threading.Event(), []

    def slow_send(message):
        entered.set()
        release.wait(10)
        return {"steered": True}

    sup.channel.send = slow_send
    client = threading.Thread(target=lambda: replies.append(
        xc.control_request(pipe_path, {"op": "send", "message": "x"}, is_win32=True, win32_api=api)))
    client.start()
    assert entered.wait(5)
    try:
        sup.shutdown()
        assert sup._pipe_stop_event in broker.events  # still open: the connection may use it
    finally:
        release.set()
        client.join(5)
    assert replies == [{"ok": True, "host": "codex", "steered": True}]
    deadline = time.monotonic() + 5
    while (broker.servers or broker.events) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert broker.servers == {} and broker.events == {} and broker.violations == []


@pytest.mark.parametrize("ends", ["time limit", "stop event"])
def test_win32_cancelled_read_owns_its_memory_until_windows_is_done(ends: str) -> None:
    calls: list[str] = []
    refs: list[weakref.ref] = []

    def start_read(handle, buffer, overlapped):
        refs[:] = [weakref.ref(buffer), weakref.ref(overlapped)]
        return False, wp.ERROR_IO_PENDING

    def wait_for_any(handles, timeout_ms):
        assert timeout_ms == 50 and handles == [7, 8]
        return wp.WAIT_TIMEOUT if ends == "time limit" else wp.WAIT_OBJECT_0 + 1

    def get_overlapped_result(handle, overlapped, wait):
        # The data arrived before the cancel took effect: Windows still writes it here.
        gc.collect()
        assert wait and calls == ["cancel"]
        ctypes.memmove(refs[0](), b"late", 4)
        calls.append("ended")
        return True, 4, 0

    api = _FakePipeBroker().api()._replace(
        create_event=lambda manual, initial: 7,
        start_read=start_read,
        wait_for_any=wait_for_any,
        cancel_io_ex=lambda handle, overlapped: calls.append("cancel") or True,
        get_overlapped_result=get_overlapped_result,
        close_handle=lambda handle: calls.append(f"close {handle}") or True,
    )
    assert wp.read_overlapped(api, 1, 16, timeout_ms=50, stop_event=8) == (b"late", 0)
    assert calls == ["cancel", "ended", "close 7"]


def _ping_after_a_client_that_left_early(pipe_path: Path, api: wp.Win32PipeApi) -> dict | None:
    sup = xc.ExecSupervisor(_QuietChannel(), _EndedProc(), io.BytesIO(), pipe_path, is_win32=True, win32_api=api)
    sup.bind_socket()
    try:
        client, err = api.create_file(
            str(pipe_path), wp.GENERIC_READ | wp.GENERIC_WRITE, 0, wp.OPEN_EXISTING, wp.FILE_ATTRIBUTE_NORMAL
        )
        assert wp.is_valid_handle(client), err
        api.close_handle(client)
        sup.start()  # only now does the server call ConnectNamedPipe
        time.sleep(0.3)
        return xc.control_request(pipe_path, {"op": "ping"}, timeout=5, is_win32=True, win32_api=api)
    finally:
        sup.shutdown()


def test_win32_client_that_leaves_early_does_not_end_the_control_channel(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    _, pipe_path = xc.channel_paths(tmp_path, "route-early", is_win32=True)
    assert _ping_after_a_client_that_left_early(pipe_path, broker.api()) == {"ok": True, "host": "codex"}
    assert broker.violations == []


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows Named Pipe test")
def test_native_win32_client_that_leaves_early_does_not_end_the_control_channel(tmp_path: Path) -> None:
    _, pipe_path = xc.channel_paths(tmp_path, "native-early")
    assert _ping_after_a_client_that_left_early(pipe_path, wp.active_win32_pipe_api()) == {"ok": True, "host": "codex"}


def test_win32_lasting_connect_error_is_retried_slowly_and_stops_at_once(tmp_path: Path) -> None:
    calls: list[int] = []
    api = _FakePipeBroker().api()._replace(
        connect_named_pipe=lambda handle, overlapped: calls.append(handle) or (False, wp.ERROR_NO_DATA)
    )
    _, pipe_path = xc.channel_paths(tmp_path, "route-error", is_win32=True)
    sup = _started_supervisor(pipe_path, api)
    time.sleep(0.5)
    started = time.monotonic()
    sup.shutdown()
    assert time.monotonic() - started < 1.0
    assert 2 <= len(calls) <= 5
    assert sup._pipe_stop_event == 0


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows Named Pipe test")
def test_native_win32_repeated_start_and_stop_leaves_no_pending_operation(tmp_path: Path) -> None:
    real = wp.active_win32_pipe_api()
    status_pending = 0x103
    used = []  # keeps every structure, so that a late write of Windows is seen and does no harm

    def note(name: str):
        def call(*args):
            ok, err = getattr(real, name)(*args)
            if ok or err == wp.ERROR_IO_PENDING:  # an operation that failed at once is not pending
                used.append(args[-1])
            return ok, err
        return call

    api = real._replace(**{name: note(name) for name in ("connect_named_pipe", "start_read", "start_write")})
    for cycle in range(400):
        _, pipe_path = xc.channel_paths(tmp_path, f"cycle-{cycle}")
        used.clear()
        sup = _started_supervisor(pipe_path, api)
        idle = wp.INVALID_HANDLE_VALUE
        if cycle % 4 == 1:
            assert xc.control_request(pipe_path, {"op": "ping"}) == {"ok": True, "host": "codex"}
        elif cycle % 4 == 2:
            idle, _ = real.create_file(
                str(pipe_path), wp.GENERIC_READ | wp.GENERIC_WRITE, 0, wp.OPEN_EXISTING, wp.FILE_ATTRIBUTE_NORMAL
            )
        elif cycle % 4 == 3:
            time.sleep(0.001)
        sup.shutdown()
        states = [int(overlapped.Internal or 0) for overlapped in used]
        if wp.is_valid_handle(idle):
            real.close_handle(idle)
        assert status_pending not in states, f"cycle {cycle}: an operation outlived shutdown"
        assert sup._pipe_stop_event == 0, f"cycle {cycle}: shutdown left the pipe handles open"
        assert xc.control_request(pipe_path, {"op": "ping"}) is None


def _open_client(api: wp.Win32PipeApi, pipe_path: Path) -> int:
    deadline = time.monotonic() + 5
    while True:
        handle, err = api.create_file(
            str(pipe_path), wp.GENERIC_READ | wp.GENERIC_WRITE, 0, wp.OPEN_EXISTING, wp.FILE_ATTRIBUTE_NORMAL
        )
        if wp.is_valid_handle(handle):
            return handle
        assert err == wp.ERROR_PIPE_BUSY and time.monotonic() < deadline, err
        time.sleep(0.01)


def _pipe_apis():
    native = pytest.mark.skipif(sys.platform != "win32", reason="native Windows Named Pipe test")
    return pytest.mark.parametrize("make_api", [
        pytest.param(lambda: _FakePipeBroker().api(), id="simulated"),
        pytest.param(lambda: wp.active_win32_pipe_api(), id="native", marks=native),
    ])


@_pipe_apis()
def test_win32_eight_silent_clients_do_not_end_the_control_channel(tmp_path: Path, make_api) -> None:
    api = make_api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-full", is_win32=True)
    sup = _started_supervisor(pipe_path, api)
    try:
        for _ in range(2):  # the second round shows that no instance was lost
            clients = [_open_client(api, pipe_path) for _ in range(8)]
            time.sleep(0.3)
            assert xc.control_request(pipe_path, {"op": "ping"}, timeout=0.3, is_win32=True, win32_api=api) is None
            for client in clients:
                api.close_handle(client)
            # All instances end at once. The name must stay taken all the time.
            assert xc.control_request(pipe_path, {"op": "ping"}, timeout=5, is_win32=True, win32_api=api) == {
                "ok": True, "host": "codex"}
    finally:
        sup.shutdown()
    assert sup._pipe_stop_event == 0


def test_win32_one_failed_pipe_creation_does_not_end_the_control_channel(tmp_path: Path) -> None:
    broker = _FakePipeBroker()
    real = broker.api()
    failures = [(wp.INVALID_HANDLE_VALUE, 1450)]  # ERROR_NO_SYSTEM_RESOURCES

    def create_named_pipe(name, open_mode, *rest):
        if not open_mode & wp.FILE_FLAG_FIRST_PIPE_INSTANCE and failures:
            return failures.pop()
        return real.create_named_pipe(name, open_mode, *rest)

    api = real._replace(create_named_pipe=create_named_pipe)
    _, pipe_path = xc.channel_paths(tmp_path, "route-create", is_win32=True)
    sup = _started_supervisor(pipe_path, api)
    try:
        for _ in range(3):
            assert xc.control_request(pipe_path, {"op": "ping"}, timeout=5, is_win32=True, win32_api=api)["ok"]
    finally:
        sup.shutdown()
    assert failures == [] and broker.servers == {} and broker.violations == []


@_pipe_apis()
def test_win32_oversized_request_with_a_slow_reader_gets_its_answer(tmp_path: Path, make_api) -> None:
    api = make_api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-large", is_win32=True)
    sup = _started_supervisor(pipe_path, api)
    try:
        client = _open_client(api, pipe_path)
        for _ in range(20):  # 1.25 MiB; the server stops reading the request at 1 MiB
            assert api.write_file(client, b"x" * 65536) == (65536, 0)
        for _ in range(3):
            time.sleep(0.1)
            assert api.write_file(client, b"x")[0] == 1
        data, err = api.read_file(client, 65536)
        api.close_handle(client)
        assert err == 0 and "bad control request" in json.loads(data)["error"]
    finally:
        sup.shutdown()


def test_win32_connection_end_has_one_time_limit_for_a_client_that_keeps_writing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(xc, "_PIPE_CLIENT_TIMEOUT_S", 0.5)
    api = _FakePipeBroker().api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-drip", is_win32=True)
    sup = _started_supervisor(pipe_path, api)
    try:
        client = _open_client(api, pipe_path)
        api.write_file(client, b"{}\n")
        time.sleep(0.1)  # so that the server reads the request alone
        started = time.monotonic()
        while api.write_file(client, b"x")[0] and time.monotonic() - started < 5:
            time.sleep(0.05)
        assert 0.3 < time.monotonic() - started < 2
        api.close_handle(client)
    finally:
        sup.shutdown()


@_pipe_apis()
def test_win32_written_answer_survives_shutdown(tmp_path: Path, make_api) -> None:
    api = make_api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-unread", is_win32=True)
    sup = _started_supervisor(pipe_path, api)
    client = _open_client(api, pipe_path)
    api.write_file(client, json.dumps({"format": xc.CONTROL_FORMAT, "op": "ping"}).encode() + b"\n")
    time.sleep(0.3)
    started = time.monotonic()
    sup.shutdown()
    assert time.monotonic() - started < 1.5  # it does not wait for this client
    assert sup._pipe_stop_event == 0
    data, _ = api.read_file(client, 65536)
    api.close_handle(client)
    assert json.loads(data) == {"ok": True, "host": "codex"}


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows Named Pipe test")
@pytest.mark.parametrize("end", ["sup.shutdown()", "os._exit(0)"])
def test_native_win32_written_answer_survives_the_end_of_the_process(tmp_path: Path, end: str) -> None:
    api = wp.active_win32_pipe_api()
    _, pipe_path = xc.channel_paths(tmp_path, "route-exit")
    script = (
        "import os, sys, threading\n"
        "from pathlib import Path\n"
        "import test_win32_exec_channel as t\n"
        "written = threading.Event()\n"
        "real = t.wp.write_overlapped\n"
        "def write(*args, **kwargs):\n"
        "    result = real(*args, **kwargs)\n"
        "    written.set()\n"
        "    return result\n"
        "t.wp.write_overlapped = write\n"
        "sup = t._started_supervisor(Path(sys.argv[1]), t.wp.active_win32_pipe_api())\n"
        "print('ready', flush=True)\n"
        "assert written.wait(20)\n"
        f"{end}\n"
    )
    server = subprocess.Popen(
        [sys.executable, "-c", script, str(pipe_path)],
        stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(__file__).parent), *sys.path])},
    )
    try:
        assert server.stdout.readline().strip() == b"ready"
        client = _open_client(api, pipe_path)
        api.write_file(client, json.dumps({"format": xc.CONTROL_FORMAT, "op": "ping"}).encode() + b"\n")
        assert server.wait(timeout=30) == 0  # nothing was read yet
        data, _ = api.read_file(client, 65536)
        api.close_handle(client)
        assert json.loads(data) == {"ok": True, "host": "codex"}
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=10)
        server.stdout.close()
