"""Tests for Win32 `agr exec` control channel, pipe readiness, and security boundary."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import threading
import time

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
    """In-memory Win32 Named Pipe simulator for testing `Win32PipeApi` on Linux."""

    def __init__(self, *, owner_matches: bool = True):
        self.owner_matches = owner_matches
        self.next_handle = 100
        self.pipes: dict[str, dict] = {}
        self.handles: dict[int, dict] = {}
        self.events: dict[int, threading.Event] = {}
        self.written_to_unverified: list[bytes] = []
        self.lock = threading.Lock()

    def api(self, *, file_type: int = wp.FILE_TYPE_PIPE, peek_seq: list[tuple[bool, int, int]] | None = None) -> wp.Win32PipeApi:
        broker = self
        peek_iter = iter(peek_seq or [(True, 5, 0)])

        def get_osfhandle(fd: int) -> int:
            return 10 + fd

        def get_file_type(handle: int) -> int:
            return file_type

        def peek_named_pipe(handle: int) -> tuple[bool, int, int]:
            return next(peek_iter, (True, 0, 0))

        def create_named_pipe(name, open_mode, pipe_mode, max_instances, out_buf, in_buf, default_timeout, sa):
            with broker.lock:
                if (open_mode & wp.FILE_FLAG_FIRST_PIPE_INSTANCE) and name in broker.pipes:
                    return wp.INVALID_HANDLE_VALUE, wp.ERROR_ACCESS_DENIED
                h = broker.next_handle
                broker.next_handle += 1
                state = broker.pipes.setdefault(name, {"instances": [], "pending": []})
                inst = {
                    "kind": "server",
                    "name": name,
                    "connected": False,
                    "c2s": bytearray(),
                    "s2c": bytearray(),
                    "closed": False,
                    "cond": threading.Condition(),
                }
                state["instances"].append(inst)
                broker.handles[h] = inst
                return h, 0

        def connect_named_pipe(handle: int, overlapped):
            inst = broker.handles.get(handle)
            if inst is None:
                return False, wp.ERROR_BROKEN_PIPE
            with inst["cond"]:
                if inst["connected"]:
                    return False, wp.ERROR_PIPE_CONNECTED
                if overlapped is not None and overlapped.hEvent in broker.events:
                    inst["event"] = broker.events[overlapped.hEvent]
                    return False, wp.ERROR_IO_PENDING
                return True, 0

        def disconnect_named_pipe(handle: int) -> bool:
            inst = broker.handles.get(handle)
            if inst is not None:
                with inst["cond"]:
                    inst["connected"] = False
                    inst["cond"].notify_all()
            return True

        def wait_named_pipe(name: str, timeout_ms: int) -> tuple[bool, int]:
            return (name in broker.pipes), (0 if name in broker.pipes else wp.ERROR_FILE_NOT_FOUND)

        def create_file(name, access, share, creation, flags):
            with broker.lock:
                state = broker.pipes.get(name)
                if state is None or not state["instances"]:
                    return wp.INVALID_HANDLE_VALUE, wp.ERROR_FILE_NOT_FOUND
                inst = state["instances"].pop(0)
                inst["connected"] = True
                if "event" in inst:
                    inst["event"].set()
                h = broker.next_handle
                broker.next_handle += 1
                broker.handles[h] = {"kind": "client", "inst": inst, "name": name}
                return h, 0

        def read_file(handle: int, size: int) -> tuple[bytes, int]:
            entry = broker.handles.get(handle)
            if entry is None:
                return b"", wp.ERROR_BROKEN_PIPE
            inst = entry if entry["kind"] == "server" else entry["inst"]
            buf_key = "c2s" if entry["kind"] == "server" else "s2c"
            with inst["cond"]:
                deadline = time.monotonic() + 2.0
                while not inst[buf_key] and not inst["closed"] and time.monotonic() < deadline:
                    inst["cond"].wait(timeout=0.05)
                if not inst[buf_key]:
                    return b"", wp.ERROR_BROKEN_PIPE
                data = bytes(inst[buf_key][:size])
                del inst[buf_key][:size]
                return data, 0

        def write_file(handle: int, data: bytes) -> tuple[int, int]:
            entry = broker.handles.get(handle)
            if entry is None:
                return 0, wp.ERROR_BROKEN_PIPE
            if entry["kind"] == "client" and not broker.owner_matches:
                broker.written_to_unverified.append(data)
            inst = entry if entry["kind"] == "server" else entry["inst"]
            buf_key = "s2c" if entry["kind"] == "server" else "c2s"
            with inst["cond"]:
                inst[buf_key].extend(data)
                inst["cond"].notify_all()
            return len(data), 0

        def flush_file_buffers(handle: int) -> bool:
            return True

        def close_handle(handle: int) -> bool:
            entry = broker.handles.pop(handle, None)
            if entry is not None:
                inst = entry if entry["kind"] == "server" else entry["inst"]
                with inst["cond"]:
                    inst["closed"] = True
                    inst["cond"].notify_all()
                if entry["kind"] == "server":
                    state = broker.pipes.get(inst["name"])
                    if state is not None and inst in state["instances"]:
                        state["instances"].remove(inst)
            broker.events.pop(handle, None)
            return True

        def create_event(manual_reset: bool, initial_state: bool) -> int:
            with broker.lock:
                h = broker.next_handle
                broker.next_handle += 1
                ev = threading.Event()
                if initial_state:
                    ev.set()
                broker.events[h] = ev
                return h

        def set_event(handle: int) -> bool:
            ev = broker.events.get(handle)
            if ev is not None:
                ev.set()
            return True

        def wait_for_single_object(handle: int, timeout_ms: int) -> int:
            ev = broker.events.get(handle)
            if ev is None:
                return wp.WAIT_TIMEOUT
            return wp.WAIT_OBJECT_0 if ev.wait(timeout_ms / 1000.0) else wp.WAIT_TIMEOUT

        def cancel_io_ex(handle: int, overlapped) -> bool:
            return True

        def get_overlapped_result(handle: int, overlapped, wait: bool) -> tuple[bool, int, int]:
            return True, 0, 0

        def current_user_sid() -> bytes:
            return b"S-1-5-21-1000"

        def private_security_attributes(sid: bytes):
            return object(), lambda: None

        def verify_pipe_owner(handle: int, expected_sid: bytes) -> bool:
            return broker.owner_matches

        return wp.Win32PipeApi(
            get_osfhandle=get_osfhandle,
            get_file_type=get_file_type,
            peek_named_pipe=peek_named_pipe,
            create_named_pipe=create_named_pipe,
            connect_named_pipe=connect_named_pipe,
            disconnect_named_pipe=disconnect_named_pipe,
            wait_named_pipe=wait_named_pipe,
            create_file=create_file,
            read_file=read_file,
            write_file=write_file,
            flush_file_buffers=flush_file_buffers,
            close_handle=close_handle,
            create_event=create_event,
            set_event=set_event,
            wait_for_single_object=wait_for_single_object,
            cancel_io_ex=cancel_io_ex,
            get_overlapped_result=get_overlapped_result,
            current_user_sid=current_user_sid,
            private_security_attributes=private_security_attributes,
            verify_pipe_owner=verify_pipe_owner,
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
