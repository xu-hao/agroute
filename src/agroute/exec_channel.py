"""Input channels for `agr exec` workers: per-host protocol drivers, the control socket, and resume.

`agr exec` owns a wrapped worker's input channel so a coordinator can message (`agr send`) or
interrupt (`agr interrupt`) it mid-task. Each host speaks its own protocol:

- Claude Code: `claude -p --input-format stream-json --replay-user-messages` on stdin/stdout.
- Codex: `codex app-server` JSON-RPC over stdio (`thread/start`, `turn/start`, `turn/steer`,
  `turn/interrupt`); its notifications are translated back into `codex exec --json` events.
- Antigravity: `agy --input-format stream-json` (`{"event": "user", ...}` lines); no interrupt.

Process tracking (attach/ended records) stays in `routes.exec_plan_route`.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import threading
import time

from .files import atomic_write, locked, parse_json, read_regular, resolve_path
from .liveness import capture_process_identity, is_process_alive
from .process_launch import launch_process
from .trust import _shell_word
from .validation import AgRouteError
from . import win32_pipe as _wp

EXEC_CHANNEL_FORMAT = "agroute-exec-channel-v1"
CONTROL_FORMAT = "agroute-exec-control-v1"
_MAX_REQUEST_BYTES = 1 << 20
_RESPONSE_TIMEOUT_S = 15.0
_SEND_TIMEOUT_S = 25.0  # for all answers that one message needs; `control_request` waits 30 seconds
_PIPE_CLIENT_TIMEOUT_S = 10.0  # one control client on Windows, like the socket's timeout in `_handle_conn`
_PIPE_RETRY_MS = 200  # between attempts while waiting for a control client keeps failing
_SOCKET_PATH_LIMIT = 100
_STDIN_PROMPT_WAIT_S = 3.0
# After Claude's background tasks end, how long to wait for the follow-up turn it starts before
# closing the input anyway. Measured live (Claude Code 2.1.340): the follow-up `system/init`
# arrived about 10 ms after the tasks reached zero. `AGROUTE_EXEC_FOLLOWUP_GRACE_S` overrides it.
CLAUDE_FOLLOWUP_GRACE_S = 30.0
_CLOSE_POLL_S = 0.2


# When the worker's stdin is already closed as the first prompt is written (a broken pipe), how
# long to drain its output and wait for it to exit before failing the exec and terminating it.
# `AGROUTE_EXEC_DRAIN_GRACE_S` overrides it.
INPUT_DRAIN_GRACE_S = 5.0
# How long `agr send` waits for a worker that still runs although its input is closed or its `agr exec` is gone.
_ENDING_WAIT_S = 5.0
_MAX_ERROR_CHARS = 500


def _grace_from_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        value = float(raw) if raw is not None else default
    except ValueError:
        value = default
    # An infinite, NaN, or negative override would unbound or break the wait; use the default.
    return value if math.isfinite(value) and value >= 0 else default


def _followup_grace_s() -> float:
    return _grace_from_env("AGROUTE_EXEC_FOLLOWUP_GRACE_S", CLAUDE_FOLLOWUP_GRACE_S)


def _drain_grace_s() -> float:
    return _grace_from_env("AGROUTE_EXEC_DRAIN_GRACE_S", INPUT_DRAIN_GRACE_S)


class WorkerInputBroken(AgRouteError):
    """Writing to the worker's stdin failed because the worker closed it (EPIPE)."""


class WorkerChannel:
    """One worker's input protocol. All state changes happen under `self.cond`."""

    host = ""
    supports_interrupt = True

    def __init__(self, argv: list[str], prompt: str, *, options=None, resume_session=None):
        self.argv = argv
        self.options = options or {}
        self.resume_session = resume_session
        self.prompt = prompt
        self.cond = threading.Condition(threading.RLock())
        self.session_id: str | None = None
        self.input_closed = False
        self.eof = False
        self.holds = 0
        self._write = None

    # -- wiring -------------------------------------------------------------------------------
    def bind(self, write) -> None:
        self._write = write

    def emit(self, obj: dict) -> None:
        if self.input_closed:
            raise AgRouteError("worker input is closed")
        self._write(json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n")

    def on_eof(self) -> None:
        with self.cond:
            self.eof = True
            self.cond.notify_all()

    def wait_for(self, predicate, what: str, until: float = math.inf):
        timeout = max(0.0, min(_RESPONSE_TIMEOUT_S, until - time.monotonic()))
        if not self.cond.wait_for(lambda: predicate() or self.eof, timeout=timeout):
            raise AgRouteError(f"worker did not answer {what} within {timeout:.0f}s")
        if not predicate():
            raise AgRouteError(f"worker exited before answering {what}")

    # -- protocol -----------------------------------------------------------------------------
    def start(self) -> None:
        raise NotImplementedError

    def handle_line(self, raw: bytes) -> bytes | None:
        """Consume one worker stdout line; return the bytes to write to the captured output."""
        return raw

    def send(self, message: str) -> dict:
        raise NotImplementedError

    def interrupt(self) -> dict:
        raise AgRouteError(f"{self.host} worker input has no interrupt request")

    def ready_to_close(self) -> bool:
        return False

    def can_close(self) -> bool:
        """Whether to close the input now: the protocol is idle and no control request awaits a reply."""
        return self.holds == 0 and self.ready_to_close()

    @contextlib.contextmanager
    def hold(self):
        """Keep the input open while a control request waits for the worker's acknowledgement."""
        self.holds += 1
        try:
            yield
        finally:
            self.holds -= 1

    def exit_code(self, returncode: int) -> int:
        return returncode

    def finish(self) -> None:
        """Run once after the worker exits."""


def _event(raw: bytes) -> dict | None:
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return ev if isinstance(ev, dict) else None


def _option_value(argv: list[str], names: tuple[str, ...]) -> str | None:
    for i, tok in enumerate(argv):
        if tok in names and i + 1 < len(argv):
            return argv[i + 1]
        for name in names:
            if name.startswith("--") and tok.startswith(name + "="):
                return tok.split("=", 1)[1]
    return None


def _split_double_dash(argv: list[str]) -> tuple[list[str], list[str] | None]:
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1:]
    return argv, None


class ClaudeChannel(WorkerChannel):
    """Claude Code stream-json input with replayed user messages as the consumption signal."""

    host = "claude"

    def __init__(self, argv, prompt, **kwargs):
        super().__init__(argv, prompt, **kwargs)
        self.sent = 0
        self.consumed = 0
        self.background: int = 0
        self.awaiting_followup = False
        self.followup_deadline: float | None = None
        self.after_result = False
        self.results = 0
        self._next_request = 0
        self._control: dict[str, dict] = {}

    @classmethod
    def build(cls, argv: list[str], *, resume_session: str | None = None):
        head, tail = _split_double_dash(argv)
        if "-p" not in head and "--print" not in head:
            return None, "claude worker argv has no -p/--print"
        if _option_value(head, ("--output-format",)) != "stream-json":
            return None, "claude worker argv does not use --output-format stream-json"
        if _option_value(head, ("--input-format",)) is not None:
            return None, "claude worker argv already sets --input-format"
        if tail is not None and len(tail) != 1:
            return None, "claude worker argv must carry exactly one prompt after --"
        out = list(head)
        if resume_session is not None:
            out = _drop_option(out, ("--session-id", "--resume", "-r"))
            out = [t for t in out if t not in ("--continue", "-c")]
            out += ["--resume", resume_session]
        out += ["--input-format", "stream-json", "--replay-user-messages"]
        if "--verbose" not in out:
            out.append("--verbose")
        return (out, tail[0] if tail else None, {}), None

    def _user(self, text: str) -> dict:
        return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                "parent_tool_use_id": None}

    def start(self):
        with self.cond:
            self.emit(self._user(self.prompt))
            self.sent += 1

    def handle_line(self, raw):
        ev = _event(raw)
        if ev is None:
            return raw
        with self.cond:
            typ = ev.get("type")
            if isinstance(ev.get("session_id"), str) and ev["session_id"]:
                self.session_id = ev["session_id"]
            if typ == "user" and ev.get("isReplay") is True:
                self.consumed += 1
                self.after_result = False
            elif typ == "system" and ev.get("subtype") == "init":
                self.after_result = False
                self.followup_deadline = None
            elif typ == "system" and ev.get("subtype") == "background_tasks_changed":
                tasks = ev.get("tasks")
                self.background = len(tasks) if isinstance(tasks, list) else self.background
                if self.background == 0 and self.after_result and self.awaiting_followup:
                    self.followup_deadline = time.monotonic() + _followup_grace_s()
            elif typ == "control_response":
                resp = ev.get("response") if isinstance(ev.get("response"), dict) else {}
                rid = resp.get("request_id")
                if isinstance(rid, str):
                    self._control[rid] = resp
            elif typ == "result":
                self.results += 1
                self.after_result = True
                # Claude starts a follow-up turn when a background task it left running ends.
                self.awaiting_followup = self.background > 0
                self.followup_deadline = None
            self.cond.notify_all()
        return raw

    def send(self, message):
        with self.cond:
            self.emit(self._user(message))
            self.sent += 1
            return {"delivery": "stdin", "protocol": "claude-stream-json"}

    def interrupt(self):
        with self.cond:
            if self.after_result and self.sent == self.consumed:
                raise AgRouteError("claude worker has no running turn to interrupt")
            self._next_request += 1
            rid = f"agroute-interrupt-{self._next_request}"
            with self.hold():
                self.emit({"type": "control_request", "request_id": rid, "request": {"subtype": "interrupt"}})
                self.wait_for(lambda: rid in self._control, "the interrupt request")
                resp = self._control.pop(rid)
            if resp.get("subtype") != "success":
                raise AgRouteError(f"claude refused the interrupt: {resp.get('error') or resp.get('subtype')}")
            return {"delivery": "control_request", "protocol": "claude-stream-json"}

    def ready_to_close(self):
        if not (self.after_result and self.consumed >= self.sent and self.background == 0):
            return False
        if not self.awaiting_followup:
            return True
        # Background tasks ended; close if the follow-up turn has not started within the grace period.
        return self.followup_deadline is not None and time.monotonic() >= self.followup_deadline


class AgyChannel(WorkerChannel):
    """Antigravity stream-json input: each message runs one turn; a mid-turn message waits for the next."""

    host = "agy"
    supports_interrupt = False
    _PROMPT_FLAGS = ("-p", "--print", "--prompt")

    def __init__(self, argv, prompt, **kwargs):
        super().__init__(argv, prompt, **kwargs)
        self.sent = 0
        self.results = 0

    @classmethod
    def build(cls, argv: list[str], *, resume_session: str | None = None):
        if _option_value(argv, ("--output-format",)) != "stream-json":
            return None, "agy worker argv does not use --output-format stream-json"
        if _option_value(argv, ("--input-format",)) is not None:
            return None, "agy worker argv already sets --input-format"
        out: list[str] = []
        prompt: str | None = None
        found = False
        i = 0
        while i < len(argv):
            tok = argv[i]
            if tok in cls._PROMPT_FLAGS:
                found = True
                if i + 1 < len(argv):
                    prompt = argv[i + 1]
                i += 2
                continue
            if any(tok.startswith(f + "=") for f in cls._PROMPT_FLAGS):
                found = True
                prompt = tok.split("=", 1)[1]
                i += 1
                continue
            out.append(tok)
            i += 1
        if not found:
            return None, "agy worker argv has no -p/--prompt"
        if resume_session is not None:
            out = _drop_option(out, ("--conversation", "--resume", "-r"))
            out = [t for t in out if t not in ("--continue", "-c")]
            out += ["--conversation", resume_session]
        out += ["--input-format", "stream-json"]
        return (out, prompt, {}), None

    def _user(self, text):
        return {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}

    def start(self):
        with self.cond:
            self.emit(self._user(self.prompt))
            self.sent += 1

    def handle_line(self, raw):
        ev = _event(raw)
        if ev is None:
            return raw
        with self.cond:
            if ev.get("event") == "init" and isinstance(ev.get("conversation_id"), str):
                self.session_id = ev["conversation_id"]
            elif ev.get("event") == "result":
                self.results += 1
            self.cond.notify_all()
        return raw

    def send(self, message):
        with self.cond:
            self.emit(self._user(message))
            self.sent += 1
            return {"delivery": "stdin", "protocol": "agy-stream-json",
                    "note": "Antigravity runs a message sent mid-turn as the next turn"}

    def interrupt(self):
        raise AgRouteError(
            "Antigravity's stream-json input has no interrupt request; use agr send to redirect "
            "the worker or stop the agr exec process"
        )

    def ready_to_close(self):
        return self.sent > 0 and self.results >= self.sent


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()


def _snake_keys(value):
    if isinstance(value, dict):
        return {_snake(k): _snake_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_snake_keys(v) for v in value]
    return value


class CodexChannel(WorkerChannel):
    """Codex app-server JSON-RPC, translated back into `codex exec --json` events on the output."""

    host = "codex"
    _VALUE_FLAGS = {"--model": "model", "-m": "model", "--sandbox": "sandbox", "-s": "sandbox",
                    "--cd": "cwd", "-C": "cwd", "--output-last-message": "last_message",
                    "-o": "last_message", "--output-schema": "output_schema"}
    _CONFIG_FLAGS = ("-c", "--config", "--enable")
    _IGNORED = ("--json", "--skip-git-repo-check", "--experimental-json")

    def __init__(self, argv, prompt, **kwargs):
        super().__init__(argv, prompt, **kwargs)
        self._ids = 0
        self._handlers: dict[int, object] = {}
        self._responses: dict[int, dict] = {}
        self.thread_id: str | None = None
        self.active_turn: str | None = None
        self.open_turns: set[str] = set()
        self.done_turns: set[str] = set()
        self.inflight = 0
        self.ready = False
        self.failed = False
        self.last_status: str | None = None
        self.last_message: str | None = None
        self.usage: dict[str, dict[str, int]] = {}
        self.usage_totals: dict[str, int] = {}

    @classmethod
    def build(cls, argv: list[str], *, resume_session: str | None = None):
        if len(argv) < 2 or argv[1] != "exec":
            return None, "codex worker argv is not `codex exec`"
        head, tail = _split_double_dash(argv[2:])
        app_args: list[str] = []
        options: dict = {"json": False}
        positionals: list[str] = []
        i = 0
        while i < len(head):
            tok = head[i]
            name, eq, inline = tok.partition("=") if tok.startswith("--") else (tok, "", "")
            if name in cls._VALUE_FLAGS or name in cls._CONFIG_FLAGS:
                if eq:
                    value = inline
                    i += 1
                elif i + 1 < len(head):
                    value = head[i + 1]
                    i += 2
                else:
                    return None, f"codex worker flag {name} has no value"
                if name in cls._CONFIG_FLAGS:
                    app_args += [name, value]
                else:
                    options[cls._VALUE_FLAGS[name]] = value
                continue
            if tok == "--json" or tok == "--experimental-json":
                options["json"] = True
            elif tok in cls._IGNORED:
                pass
            elif tok == "--full-auto":
                options["sandbox"] = "workspace-write"
            elif tok in ("--dangerously-bypass-approvals-and-sandbox", "--yolo"):
                options["sandbox"] = "danger-full-access"
            elif tok == "--ephemeral":
                options["ephemeral"] = True
            elif tok.startswith("-") and tok != "-":
                return None, f"codex worker flag {tok} is not supported by the app-server channel"
            else:
                positionals.append(tok)
            i += 1
        if not options["json"]:
            return None, "codex worker argv does not use --json"
        if positionals and positionals[0] in ("resume", "review", "help"):
            return None, f"codex exec {positionals[0]} is not supported by the app-server channel"
        prompts = positionals + (tail or [])
        if len(prompts) > 1:
            return None, "codex worker argv must carry exactly one prompt"
        prompt = prompts[0] if prompts and prompts[0] != "-" else None
        return ([argv[0], "app-server", *app_args], prompt, options), None

    # -- JSON-RPC ------------------------------------------------------------------------------
    def _request(self, method: str, params: dict, handler=None) -> int:
        self._ids += 1
        rid = self._ids
        if handler is not None:
            self._handlers[rid] = handler
        self.emit({"method": method, "id": rid, "params": params})
        return rid

    def _out(self, obj: dict) -> bytes:
        return json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n"

    def start(self):
        with self.cond:
            from . import __version__

            self._request("initialize", {"clientInfo": {"name": "agroute", "title": "agr exec",
                                                         "version": __version__}}, self._on_initialized)

    def _fail(self, message: str) -> bytes:
        self.failed = True
        self.ready = True
        return self._out({"type": "error", "message": message})

    def _on_initialized(self, msg):
        if "error" in msg:
            return self._fail(f"codex app-server initialize failed: {msg['error']}")
        self.emit({"method": "initialized"})
        params: dict = {"approvalPolicy": "never"}
        for key in ("model", "sandbox", "cwd"):
            if self.options.get(key):
                params[key] = self.options[key]
        if self.options.get("ephemeral"):
            params["ephemeral"] = True
        if self.resume_session:
            params["threadId"] = self.resume_session
            self._request("thread/resume", params, self._on_thread)
        else:
            self._request("thread/start", params, self._on_thread)
        return None

    def _on_thread(self, msg):
        thread = ((msg.get("result") or {}).get("thread") or {}) if "error" not in msg else {}
        if not isinstance(thread.get("id"), str):
            return self._fail(f"codex app-server could not open a thread: {msg.get('error')}")
        self.thread_id = self.session_id = thread["id"]
        try:
            self._start_turn(self.prompt)
        except AgRouteError as exc:
            return self._out({"type": "thread.started", "thread_id": self.thread_id}) + self._fail(str(exc))
        self.ready = True
        return self._out({"type": "thread.started", "thread_id": self.thread_id})

    def _turn_params(self, text: str) -> dict:
        params: dict = {"threadId": self.thread_id, "input": [{"type": "text", "text": text}]}
        schema_path = self.options.get("output_schema")
        if schema_path:
            try:
                params["outputSchema"] = json.loads(self._worker_path(schema_path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise AgRouteError(f"cannot read --output-schema {schema_path}: {exc}") from exc
        return params

    def _start_turn(self, text: str) -> int:
        params = self._turn_params(text)
        self.inflight += 1

        def on_started(msg):
            self.inflight -= 1
            self._responses[msg["id"]] = msg  # for `send`
            turn = (msg.get("result") or {}).get("turn") or {}
            if isinstance(turn.get("id"), str) and turn["id"] not in self.done_turns:
                self.open_turns.add(turn["id"])
                if turn.get("status") == "inProgress":
                    self.active_turn = turn["id"]
            if "error" in msg:
                self.failed = True
                return self._out({"type": "error", "message": f"codex turn/start failed: {msg['error']}"})
            return None

        return self._request("turn/start", params, on_started)

    def handle_line(self, raw):
        msg = _event(raw)
        if msg is None:
            return raw
        with self.cond:
            try:
                return self._dispatch(msg)
            finally:
                self.cond.notify_all()

    def _dispatch(self, msg: dict) -> bytes | None:
        if "id" in msg and "method" in msg:
            # Server-initiated request (approvals, user input): agr exec runs unattended.
            self.emit({"id": msg["id"], "error": {"code": -32601,
                                                  "message": f"agr exec does not answer {msg['method']}"}})
            return None
        if "id" in msg:
            rid = msg["id"]
            handler = self._handlers.pop(rid, None)
            if handler is not None:
                return handler(msg)
            self._responses[rid] = msg
            return None
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "turn/started":
            turn_id = (params.get("turn") or {}).get("id")
            if isinstance(turn_id, str):
                self.active_turn = turn_id
                if turn_id not in self.done_turns:
                    self.open_turns.add(turn_id)
            return self._out({"type": "turn.started"})
        if method == "turn/completed":
            turn = params.get("turn") or {}
            turn_id = turn.get("id")
            if isinstance(turn_id, str):
                self.open_turns.discard(turn_id)
                self.done_turns.add(turn_id)
            if self.active_turn == turn_id:
                self.active_turn = None
            self.last_status = turn.get("status")
            if self.last_status == "completed":
                u = self.usage.get(turn_id) or {}
                return self._out({"type": "turn.completed", "usage": {
                    "input_tokens": u.get("inputTokens", 0),
                    "cached_input_tokens": u.get("cachedInputTokens", 0),
                    "output_tokens": u.get("outputTokens", 0),
                    "reasoning_output_tokens": u.get("reasoningOutputTokens", 0),
                }})
            err = turn.get("error") or {}
            message = err.get("message") if isinstance(err, dict) else None
            return self._out({"type": "turn.failed",
                              "error": {"message": message or f"turn {self.last_status}"}})
        if method == "thread/tokenUsage/updated":
            self._update_usage(params)
            return None
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if not isinstance(item, dict) or item.get("type") in ("userMessage", "hookPrompt"):
                return None
            out = _snake_keys(item)
            out["type"] = _snake(str(item.get("type")))
            if isinstance(out.get("status"), str):
                out["status"] = _snake(out["status"])
            if item.get("type") == "reasoning":
                parts = item.get("summary") or item.get("content") or []
                out = {"id": item.get("id"), "type": "reasoning",
                       "text": "\n".join(p for p in parts if isinstance(p, str))}
            if item.get("type") == "agentMessage" and method == "item/completed":
                self.last_message = item.get("text")
            kind = "item.started" if method == "item/started" else "item.completed"
            return self._out({"type": kind, "item": out})
        if method == "error" and not params.get("willRetry"):
            err = params.get("error") or {}
            return self._out({"type": "error", "message": err.get("message") if isinstance(err, dict) else str(err)})
        return None

    def _update_usage(self, params: dict) -> None:
        turn_id = params.get("turnId")
        usage = params.get("tokenUsage")
        if (params.get("threadId") != self.thread_id or not isinstance(turn_id, str)
                or turn_id in self.done_turns or not isinstance(usage, dict)):
            return
        last, total = usage.get("last"), usage.get("total")
        turn = self.usage.setdefault(turn_id, {})
        for key in ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens"):
            count = total.get(key) if isinstance(total, dict) else None
            request = last.get(key) if isinstance(last, dict) else None
            # Thread counters can be repeated. A resumed worker may have no baseline
            # until its first request, so charge only that request on the first update.
            previous = self.usage_totals.get(key, None if self.resume_session else 0)
            if type(count) is int and count >= 0:
                if previous is not None:
                    if count <= previous:
                        continue
                    request = count - previous
                self.usage_totals[key] = count
            elif type(request) is int and request >= 0 and previous is not None:
                self.usage_totals[key] = previous + request
            if type(request) is int and request >= 0:
                turn[key] = turn.get(key, 0) + request

    def _await(self, rid: int, what: str, until: float = math.inf) -> dict:
        self.wait_for(lambda: rid in self._responses, what, until)
        return self._responses.pop(rid)

    def send(self, message):
        until = time.monotonic() + _SEND_TIMEOUT_S
        with self.cond:
            # Let a pending thread or turn/start settle so the message steers the turn it started.
            self.wait_for(lambda: self.ready and self.inflight == 0, "its pending start request", until)
            if self.thread_id is None:
                raise AgRouteError("codex worker has no open thread")
            if self.active_turn is not None:
                self.inflight += 1
                try:
                    rid = self._request("turn/steer", {"threadId": self.thread_id, "expectedTurnId": self.active_turn,
                                                       "input": [{"type": "text", "text": message}]})
                    resp = self._await(rid, "turn/steer", until)
                    if "error" not in resp:
                        return {"delivery": "turn/steer", "protocol": "codex-app-server"}
                    # The turn ended before the steer landed: start a new turn instead.
                    rid = self._start_turn(message)
                finally:
                    self.inflight -= 1
            else:
                rid = self._start_turn(message)
            resp = self._await(rid, "turn/start", until)
            if "error" in resp:
                raise AgRouteError(f"codex refused turn/start: {resp['error']}")
            return {"delivery": "turn/start", "protocol": "codex-app-server"}

    def interrupt(self):
        with self.cond:
            self.wait_for(lambda: self.ready and self.inflight == 0, "its pending start request")
            if self.active_turn is None or self.thread_id is None:
                raise AgRouteError("codex worker has no running turn to interrupt")
            with self.hold():
                rid = self._request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.active_turn})
                resp = self._await(rid, "turn/interrupt")
            if "error" in resp:
                raise AgRouteError(f"codex refused turn/interrupt: {resp['error']}")
            return {"delivery": "turn/interrupt", "protocol": "codex-app-server"}

    def ready_to_close(self):
        return self.ready and self.inflight == 0 and not self.open_turns and self.active_turn is None

    def exit_code(self, returncode):
        if returncode != 0:
            return returncode
        return 1 if self.failed or self.last_status in ("failed", "interrupted") else 0

    def _worker_path(self, raw: str) -> Path:
        # Relative paths resolve against the worker's working directory, as `codex exec` would.
        return Path(self.options.get("base_dir") or ".") / raw

    def finish(self):
        path = self.options.get("last_message")
        if path and self.last_message is not None:
            atomic_write(self._worker_path(path), self.last_message)


def _drop_option(argv: list[str], names: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    skip = False
    for tok in argv:
        if skip:
            skip = False
            continue
        if tok in names:
            skip = True
            continue
        if any(n.startswith("--") and tok.startswith(n + "=") for n in names):
            continue
        out.append(tok)
    return out


NO_PROMPT = "worker has no prompt"


def build_channel(channel_cls, argv: list[str], *, prompt: str | None, resume_session: str | None = None):
    """Return `(channel, None)` or `(None, reason)` for one host's worker argv."""
    built, reason = channel_cls.build(argv, resume_session=resume_session)
    if built is None:
        return None, reason
    new_argv, argv_prompt, options = built
    text = prompt if prompt is not None else argv_prompt
    if not text:
        return None, NO_PROMPT
    return channel_cls(new_argv, text, options=options, resume_session=resume_session), None


def read_stdin_prompt(
    stream=None,
    *,
    wait_s: float = _STDIN_PROMPT_WAIT_S,
    is_win32: bool | None = None,
    win32_api: _wp.Win32PipeApi | None = None,
) -> str | None:
    """Read a piped prompt from stdin; `None` for a terminal or a pipe with nothing within `wait_s`."""
    stream = stream if stream is not None else sys.stdin
    try:
        if stream is None or stream.isatty():
            return None
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    api = _wp.active_win32_pipe_api(win32_api, is_win32=is_win32)
    if api is not None:
        try:
            handle = api.get_osfhandle(fd)
            ftype = api.get_file_type(handle)
        except OSError:
            return None
        if ftype == _wp.FILE_TYPE_PIPE:
            deadline = time.monotonic() + max(0.0, wait_s)
            while True:
                ok, avail, err = api.peek_named_pipe(handle)
                if not ok:
                    return None
                if avail > 0:
                    break
                if time.monotonic() >= deadline:
                    return None
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
        elif ftype != _wp.FILE_TYPE_DISK:
            return None
    else:
        try:
            ready, _, _ = select.select([fd], [], [], wait_s)
        except (OSError, ValueError):
            return None
        if not ready:
            return None
    chunks = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    return text if text.strip() else None


# -- control socket and state ----------------------------------------------------------------

def win32_pipe_name(state_root: Path, route_id: str) -> str:
    digest = hashlib.sha256(os.fsencode(Path(state_root).resolve())).hexdigest()[:16]
    return rf"\\.\pipe\agroute-{digest}-{route_id}"


def channel_paths(
    state_root: Path,
    route_id: str,
    *,
    runtime: str | None = None,
    is_win32: bool | None = None,
) -> tuple[Path, Path | None]:
    """Return `(metadata_path, socket_path)`; the socket moves to `runtime`, by default `$XDG_RUNTIME_DIR`,
    when too long. On Windows, returns a private local Named Pipe path."""
    if not route_id or route_id != Path(route_id).name or "\0" in route_id:
        raise AgRouteError(f"exec: route ID {route_id!r} is not a plain file name")
    run_dir = Path(state_root) / "exec"
    meta = run_dir / f"{route_id}.json"
    use_win32 = sys.platform == "win32" if is_win32 is None else is_win32
    if use_win32:
        return meta, Path(win32_pipe_name(state_root, route_id))
    sock = run_dir / f"{route_id}.sock"
    if len(os.fsencode(str(sock))) < _SOCKET_PATH_LIMIT:
        return meta, sock
    runtime = runtime or os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        digest = hashlib.sha256(os.fsencode(Path(state_root).resolve())).hexdigest()[:16]
        alt = Path(runtime) / "agroute" / digest / f"{route_id}.sock"
        if len(os.fsencode(str(alt))) < _SOCKET_PATH_LIMIT:
            return meta, alt
    return meta, None


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def load_channel_meta(state_root: Path, route_id: str) -> dict | None:
    try:
        meta_path, _ = channel_paths(state_root, route_id)
        doc = parse_json(read_regular(meta_path))
    except (OSError, ValueError):  # also an `AgRouteError`
        return None
    return doc if isinstance(doc, dict) and doc.get("format") == EXEC_CHANNEL_FORMAT else None


def resume_target(meta: dict | None) -> dict | None:
    """What a resumed turn runs and writes, or `None` when `meta` cannot be resumed.

    `agr exec --resume` and the review of a store both read it here, so they see the same.
    """
    if meta is None or not meta.get("session_id") or not meta.get("steerable"):
        return None
    paths = {name: meta.get(name) for name in ("session_id", "cwd", "output_file", "stderr_file")}
    if any(value is not None and not isinstance(value, str) for value in paths.values()):
        raise AgRouteError(f"exec: the resume file of route {meta.get('route_id')!r} is damaged")
    return {"command": command_words(meta.get("worker_argv"), meta.get("route_id")), **paths}


def command_words(value, route_id) -> list[str]:
    """A stored command as words. Anything else than a list of strings is refused."""
    if not isinstance(value, list) or not value or not all(isinstance(word, str) for word in value):
        raise AgRouteError(f"exec: the stored command of route {route_id!r} is damaged")
    return list(value)


def write_channel_meta(state_root: Path, route_id: str, meta: dict) -> None:
    meta_path, _ = channel_paths(state_root, route_id)
    _private_dir(meta_path.parent)
    atomic_write(meta_path, json.dumps(meta, indent=2, sort_keys=True) + "\n")


def prepare_channel_meta(state_root: Path, route_id: str, meta: dict) -> tuple[Path, Path]:
    """Write a record beside its place, as `(prepared, record)`. Renaming it there needs no more space or permission."""
    record, _ = channel_paths(state_root, route_id)
    _private_dir(record.parent)
    prepared = record.with_suffix(f".{os.getpid()}.new")
    atomic_write(prepared, json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return prepared, record


def _win32_control_request(
    pipe_name: str,
    request: dict,
    *,
    timeout: float,
    api: _wp.Win32PipeApi,
) -> dict | None:
    """One request on a control pipe. `timeout` covers the busy wait for an instance, and then the whole
    exchange (the request and the answer) with one deadline. A busy name proves a live `agr exec`, so
    when the wait for an instance is over the caller gets the timeout error, not `None`. An answer that
    is already in the pipe when the deadline passes is still taken."""
    deadline = time.monotonic() + max(0.0, timeout)

    def left_ms() -> int:
        return max(0, int((deadline - time.monotonic()) * 1000))

    def timed_out() -> AgRouteError:
        return AgRouteError("agr exec did not answer: timed out")  # the words of the Linux socket timeout

    handle = _wp.INVALID_HANDLE_VALUE
    while True:
        handle, err = api.create_file(
            pipe_name,
            _wp.GENERIC_READ | _wp.GENERIC_WRITE,
            0,
            _wp.OPEN_EXISTING,
            _wp.FILE_ATTRIBUTE_NORMAL | _wp.FILE_FLAG_OVERLAPPED | _wp.SECURITY_SQOS_PRESENT | _wp.SECURITY_IDENTIFICATION,
        )
        if _wp.is_valid_handle(handle):
            break
        if err == _wp.ERROR_PIPE_BUSY:
            if left_ms() == 0:
                raise timed_out()
            api.wait_named_pipe(pipe_name, min(max(1, left_ms()), 500))
            continue
        return None

    try:
        try:
            expected_sid = api.current_user_sid()
        except OSError:
            return None
        if not api.verify_pipe_owner(handle, expected_sid):
            return None
        payload = json.dumps({"format": CONTROL_FORMAT, **request}).encode("utf-8") + b"\n"
        offset = 0
        while offset < len(payload):
            if left_ms() == 0:
                raise timed_out()
            written, err = _wp.write_overlapped(api, handle, payload[offset:], timeout_ms=left_ms())
            if err == _wp.ERROR_OPERATION_ABORTED:  # only the cancel of our own deadline ends this wait
                raise timed_out()
            if written <= 0:
                raise AgRouteError(f"agr exec did not answer: win32 error {err}")
            offset += written
        data = b""
        while not data.endswith(b"\n") and len(data) < _MAX_REQUEST_BYTES:
            # With no time left the read still takes what is already in the pipe (a zero wait).
            chunk, err = _wp.read_overlapped(api, handle, 65536, timeout_ms=left_ms())
            if chunk:
                data += chunk
                continue
            if err == _wp.ERROR_OPERATION_ABORTED:  # our own deadline cancelled the read with nothing read
                raise timed_out()
            if err not in (0, _wp.ERROR_BROKEN_PIPE, _wp.ERROR_NO_DATA):
                raise AgRouteError(f"agr exec did not answer: win32 error {err}")
            break  # the server closed the pipe: a reply that is cut short ends below
        if not data:
            raise AgRouteError("agr exec did not answer: the pipe closed before any reply")
    finally:
        api.close_handle(handle)
    try:
        reply = json.loads(data)
    except ValueError:
        raise AgRouteError("agr exec returned an unreadable control response") from None
    return reply if isinstance(reply, dict) else None


def control_request(
    socket_path: str | Path | None,
    request: dict,
    *,
    timeout: float = 30.0,
    is_win32: bool | None = None,
    win32_api: _wp.Win32PipeApi | None = None,
) -> dict | None:
    """Send one control request; `None` when no live `agr exec` serves the socket or pipe."""
    if not socket_path:
        return None
    api = _wp.active_win32_pipe_api(win32_api, is_win32=is_win32)
    if api is not None:
        return _win32_control_request(str(socket_path), request, timeout=timeout, api=api)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        try:
            client.connect(str(socket_path))
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            return None
        try:
            client.sendall(json.dumps({"format": CONTROL_FORMAT, **request}).encode("utf-8") + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    break
                data += chunk
        except OSError as exc:  # too late, or it ended; the worker may have the message
            raise AgRouteError(f"agr exec did not answer: {exc}") from exc
    finally:
        client.close()
    try:
        reply = json.loads(data)
    except ValueError:
        raise AgRouteError("agr exec returned an unreadable control response") from None
    return reply if isinstance(reply, dict) else None


class ExecSupervisor:
    """Pump a worker's stdout through its channel and serve the route's control socket."""

    def __init__(self, channel: WorkerChannel, proc: subprocess.Popen, output, socket_path: Path | None,
                 on_session=None, *, is_win32: bool | None = None,
                 win32_api: _wp.Win32PipeApi | None = None):
        self.channel = channel
        self.proc = proc
        self.output = output
        self.socket_path = socket_path
        self.on_session = on_session
        self._win32_api = _wp.active_win32_pipe_api(win32_api, is_win32=is_win32)
        self._stop = threading.Event()
        self._server: socket.socket | None = None
        self._pipe_handle: int = _wp.INVALID_HANDLE_VALUE
        self._pipe_stop_event: int = 0
        self._pipe_users = 0  # threads that may still use the pipe handles and `_pipe_sa`
        self._pipe_cond = threading.Condition()
        self._pipe_cleanup_left = False  # `shutdown` ended first; the last user cleans up
        self._pipe_sa_cleanup: Callable[[], None] | None = None
        self._pipe_sa: Any = None
        self._threads: list[threading.Thread] = []
        self._out_lock = threading.Lock()
        self._known_session: str | None = None
        self._session_retry_index = 0
        self._session_retry_at = 0.0
        channel.bind(self._write_input)

    def _write_input(self, data: bytes) -> None:
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except BrokenPipeError as exc:
            raise WorkerInputBroken(f"worker input is closed: {exc}") from exc
        except OSError as exc:
            if self._win32_api is not None and (
                exc.errno == errno.EINVAL
                or getattr(exc, "winerror", None) in (_wp.ERROR_BROKEN_PIPE, 232)
            ):
                raise WorkerInputBroken(f"worker input is closed: {exc}") from exc
            raise AgRouteError(f"worker input is closed: {exc}") from exc
        except ValueError as exc:
            raise AgRouteError(f"worker input is closed: {exc}") from exc

    def _close_input(self) -> None:
        if self.channel.input_closed:
            return
        self.channel.input_closed = True
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def _write_output(self, data: bytes) -> None:
        with self._out_lock:
            target = self.output if self.output is not None else sys.stdout
            buffer = getattr(target, "buffer", None)
            try:
                if buffer is not None:
                    target.flush()
                    buffer.write(data)
                    buffer.flush()
                else:
                    target.write(data)
                    target.flush()
            except (OSError, ValueError):
                pass

    def _create_pipe_instance(self, *, first: bool) -> int:
        api = self._win32_api
        assert api is not None and self.socket_path is not None
        open_mode = _wp.PIPE_ACCESS_DUPLEX | _wp.FILE_FLAG_OVERLAPPED
        if first:
            open_mode |= _wp.FILE_FLAG_FIRST_PIPE_INSTANCE
        pipe_mode = _wp.PIPE_TYPE_BYTE | _wp.PIPE_READMODE_BYTE | _wp.PIPE_WAIT | _wp.PIPE_REJECT_REMOTE_CLIENTS
        handle, err = api.create_named_pipe(
            str(self.socket_path),
            open_mode,
            pipe_mode,
            8,
            65536,
            65536,
            0,
            self._pipe_sa,
        )
        if not _wp.is_valid_handle(handle):
            if first and err == _wp.ERROR_ACCESS_DENIED:
                raise AgRouteError("exec: this route already has a live agr exec")
            raise AgRouteError(f"exec: failed to create control pipe (win32 error {err})")
        return handle

    def bind_socket(self) -> None:
        if self.socket_path is None:
            return
        if self._win32_api is not None:
            api = self._win32_api
            try:
                live = control_request(
                    self.socket_path, {"op": "ping"}, timeout=2.0, is_win32=True, win32_api=api
                ) is not None
            except AgRouteError:  # a busy or silent name is held by a live exec that did not answer in time
                live = True
            if live:
                raise AgRouteError("exec: this route already has a live agr exec")
            sid = api.current_user_sid()
            sa, cleanup = api.private_security_attributes(sid)
            self._pipe_sa = sa
            self._pipe_sa_cleanup = cleanup
            try:
                self._pipe_handle = self._create_pipe_instance(first=True)
                self._pipe_stop_event = api.create_event(True, False)
                if not _wp.is_valid_handle(self._pipe_stop_event):
                    raise AgRouteError("exec: failed to create the stop event of the control pipe")
            except BaseException:
                self._cleanup_pipe_resources()
                raise
            return
        _private_dir(self.socket_path.parent)
        if control_request(self.socket_path, {"op": "ping"}, timeout=2.0) is not None:
            raise AgRouteError("exec: this route already has a live agr exec")
        try:
            self.socket_path.unlink()
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            server.bind(str(self.socket_path))
        finally:
            os.umask(old)
        os.chmod(self.socket_path, 0o600)
        server.listen(8)
        server.settimeout(0.2)
        self._server = server

    def start(self) -> None:
        reader = threading.Thread(target=self._read_loop, name="agr-exec-reader", daemon=True)
        self._threads.append(reader)
        if self._server is not None or _wp.is_valid_handle(self._pipe_handle):
            serve = threading.Thread(target=self._serve_loop, name="agr-exec-control", daemon=True)
            self._threads.append(serve)
            serve.start()
        try:
            self.channel.start()
        except WorkerInputBroken as broken:
            # The worker closed stdin before its first prompt arrived. If it is exiting, its own
            # exit code and output tell the story: drain them. If it stays alive past the grace,
            # its prompt was never delivered, so fail the exec (the caller terminates it).
            with self.channel.cond:
                self._close_input()
            reader.start()
            try:
                self.proc.wait(timeout=_drain_grace_s())
            except subprocess.TimeoutExpired:
                raise broken from None
        else:
            reader.start()
        # Only once the first prompt is out may the close timer act.
        ticker = threading.Thread(target=self._tick_loop, name="agr-exec-close-timer", daemon=True)
        self._threads.append(ticker)
        ticker.start()

    def _read_loop(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            with self.channel.cond:
                try:
                    out = self.channel.handle_line(raw)
                except AgRouteError:
                    out = raw
                if self.channel.can_close():
                    self._close_input()
            if out:
                self._write_output(out)
            self._record_session()
        self._record_session(final=True)  # One last chance, even after event retries ran out.
        self.channel.on_eof()
        with self.channel.cond:
            self._close_input()

    def _record_session(self, *, final: bool = False) -> None:
        session = self.channel.session_id
        if session and session != self._known_session and self.on_session is not None:
            if not final and time.monotonic() < self._session_retry_at:
                return
            if self.on_session(session) is not False:
                self._known_session = session
                self._session_retry_index = 0
                self._session_retry_at = 0.0
            else:
                delays = (1.0, 5.0, 30.0)
                delay = delays[self._session_retry_index] if self._session_retry_index < len(delays) else math.inf
                self._session_retry_index += 1
                self._session_retry_at = time.monotonic() + delay

    def _tick_loop(self) -> None:
        # Close conditions with a deadline (Claude's follow-up grace) need a check without new output.
        while not self._stop.wait(_CLOSE_POLL_S) and not self.channel.eof:
            with self.channel.cond:
                if not self.channel.input_closed and self.channel.can_close():
                    self._close_input()

    def _serve_loop(self) -> None:
        if self._win32_api is not None:
            self._serve_pipe_loop()
            return
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _add_pipe_user(self) -> bool:
        """Count one more thread that uses the pipe handles; `False` once `shutdown` has begun."""
        with self._pipe_cond:
            if self._stop.is_set():
                return False
            self._pipe_users += 1
            return True

    def _remove_pipe_user(self) -> None:
        with self._pipe_cond:
            self._pipe_users -= 1
            if self._pipe_users == 0 and self._pipe_cleanup_left:
                self._cleanup_pipe_resources()
            self._pipe_cond.notify_all()

    def _serve_pipe_loop(self) -> None:
        if not self._add_pipe_user():
            return
        try:
            self._accept_pipe_clients()
        finally:
            self._remove_pipe_user()

    def _open_pipe_listener(self) -> bool:
        """Have an instance for the next client; `False` when there is none and none can be made now."""
        with self._pipe_cond:
            if not _wp.is_valid_handle(self._pipe_handle):
                try:
                    self._pipe_handle = self._create_pipe_instance(first=False)
                except AgRouteError:  # for example, all instances are in use
                    return False
            return True

    def _accept_pipe_clients(self) -> None:
        api = self._win32_api
        assert api is not None
        failed_before = False
        while not self._stop.is_set():
            if not self._open_pipe_listener():
                api.wait_for_any([self._pipe_stop_event], _PIPE_RETRY_MS)
                continue
            handle = self._pipe_handle
            _, err = _wp.run_overlapped(
                api, handle, lambda ov: api.connect_named_pipe(handle, ov), stop_event=self._pipe_stop_event
            )
            if err not in (0, _wp.ERROR_PIPE_CONNECTED):
                # For example ERROR_NO_DATA: a client came and left before this call. Free the
                # instance for the next client; if the error lasts, wait between the attempts.
                api.disconnect_named_pipe(handle)
                if failed_before:
                    api.wait_for_any([self._pipe_stop_event], _PIPE_RETRY_MS)
                failed_before = True
                continue
            failed_before = False
            if not self._add_pipe_user():  # for the connection's thread, which removes it again
                break
            # From here the connection's thread owns `handle`. Make the next instance before that thread
            # can finish, so that the pipe's name always exists.
            self._pipe_handle = _wp.INVALID_HANDLE_VALUE
            self._open_pipe_listener()
            try:
                threading.Thread(target=self._handle_pipe_conn, args=(handle,), daemon=True).start()
            except RuntimeError:  # no thread for the client: close its pipe and keep serving the others
                self._release_pipe_instance(handle)
                self._remove_pipe_user()
                api.wait_for_any([self._pipe_stop_event], _PIPE_RETRY_MS)

    def _handle_pipe_conn(self, handle: int) -> None:
        try:
            self._answer_pipe_client(handle)
        finally:
            self._release_pipe_instance(handle)
            self._remove_pipe_user()

    def _answer_pipe_client(self, handle: int) -> None:
        api = self._win32_api
        assert api is not None
        data = b""
        request_deadline = time.monotonic() + _PIPE_CLIENT_TIMEOUT_S  # for the whole request, however it arrives
        while not data.endswith(b"\n") and len(data) < _MAX_REQUEST_BYTES:
            left_ms = int(max(0.0, request_deadline - time.monotonic()) * 1000)
            if left_ms == 0:
                break
            chunk, _ = _wp.read_overlapped(
                api, handle, 65536, timeout_ms=left_ms, stop_event=self._pipe_stop_event
            )
            if not chunk:
                if self._stop.is_set():
                    return
                break
            data += chunk
        try:
            if not data.endswith(b"\n"):  # cut short by the limit: complete JSON without its newline is not a request
                raise ValueError("the request has no final newline")
            reply = self._dispatch(json.loads(data))
        except (OSError, ValueError) as exc:
            reply = {"ok": False, "error": f"bad control request: {exc}"}
        payload = json.dumps(reply).encode("utf-8") + b"\n"
        deadline = time.monotonic() + _PIPE_CLIENT_TIMEOUT_S  # for all that follows

        def remaining_ms() -> int:
            return max(0, int((deadline - time.monotonic()) * 1000))

        offset = 0
        while offset < len(payload):
            written, _ = _wp.write_overlapped(api, handle, payload[offset:], timeout_ms=remaining_ms())
            if written <= 0:
                return
            offset += written
        # Wait until the client has closed its end, because a disconnect drops what it has not read.
        # Ignore what it still sends, for example the rest of a request that is too large.
        err = 0
        while err == 0 and remaining_ms() > 0:
            _, err = _wp.read_overlapped(
                api, handle, 65536, timeout_ms=remaining_ms(), stop_event=self._pipe_stop_event
            )

    def _release_pipe_instance(self, handle: int) -> None:
        """Close a finished connection, or let it take the next client when no other instance does."""
        api = self._win32_api
        assert api is not None
        if not self._stop.is_set():
            api.disconnect_named_pipe(handle)
            with self._pipe_cond:
                if not self._stop.is_set() and not _wp.is_valid_handle(self._pipe_handle):
                    self._pipe_handle = handle
                    return
        # Without a disconnect, the client can still read an answer that was written before.
        api.close_handle(handle)

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(10.0)
            try:
                data = b""
                while not data.endswith(b"\n") and len(data) < _MAX_REQUEST_BYTES:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                reply = self._dispatch(json.loads(data))
            except (OSError, ValueError) as exc:
                reply = {"ok": False, "error": f"bad control request: {exc}"}
            try:
                conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")
            except OSError:
                pass

    def _dispatch(self, request) -> dict:
        if not isinstance(request, dict) or request.get("format") != CONTROL_FORMAT:
            return {"ok": False, "error": "unknown control request format"}
        op = request.get("op")
        if op == "ping":
            return {"ok": True, "host": self.channel.host}
        with self.channel.cond:
            if self.channel.input_closed:
                return {"ok": False, "closing": True,
                        "error": "the worker finished and its input is closed; it is exiting"}
            try:
                if op == "send":
                    message = request.get("message")
                    if not isinstance(message, str) or not message.strip():
                        return {"ok": False, "error": "message must be non-empty text"}
                    return {"ok": True, "host": self.channel.host, **self.channel.send(message)}
                if op == "interrupt":
                    return {"ok": True, "host": self.channel.host, **self.channel.interrupt()}
            except AgRouteError as exc:
                return {"ok": False, "error": str(exc)}
            finally:
                # The worker may have finished while this request awaited its reply; the reader
                # only re-checks on new output, so re-check here once the request is settled.
                if self.channel.can_close():
                    self._close_input()
        return {"ok": False, "error": f"unknown control op {op!r}"}

    def wait(self) -> int:
        self.proc.wait()
        for thread in self._threads[:1]:
            if thread.ident is not None:
                thread.join(timeout=10)
        return self.channel.exit_code(self.proc.returncode)

    def _cleanup_pipe_resources(self) -> None:
        api = self._win32_api
        if api is None:
            return
        if _wp.is_valid_handle(self._pipe_handle):
            api.close_handle(self._pipe_handle)
            self._pipe_handle = _wp.INVALID_HANDLE_VALUE
        if _wp.is_valid_handle(self._pipe_stop_event):
            api.close_handle(self._pipe_stop_event)
            self._pipe_stop_event = 0
        if self._pipe_sa_cleanup is not None:
            self._pipe_sa_cleanup()
            self._pipe_sa_cleanup = None
        self._pipe_sa = None

    def shutdown(self) -> None:
        with self._pipe_cond:  # after this no new pipe user starts
            self._stop.set()
        if self._win32_api is not None:
            if _wp.is_valid_handle(self._pipe_stop_event):
                self._win32_api.set_event(self._pipe_stop_event)
            with self._pipe_cond:
                if self._pipe_cond.wait_for(lambda: self._pipe_users == 0, timeout=2.0):
                    self._cleanup_pipe_resources()
                else:  # a busy thread may still use the handles
                    self._pipe_cleanup_left = True
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            try:
                if self.socket_path is not None:
                    self.socket_path.unlink()
            except OSError:
                pass
        for thread in self._threads:
            if thread.ident is not None:
                thread.join(timeout=2)
        try:
            self.channel.finish()
        except OSError:
            pass


def exec_meta_alive(meta: dict | None) -> bool:
    proc = (meta or {}).get("exec_process")
    return isinstance(proc, dict) and is_process_alive(proc)


def _other_runtime(state_root: Path, route_id: str, meta: dict, socket_path: Path | None, *, is_win32: bool | None = None) -> str | None:
    """The `XDG_RUNTIME_DIR` with which a live `agr exec` serves another socket than `socket_path`, or `None`."""
    win32 = (sys.platform == "win32") if is_win32 is None else is_win32
    if win32 or not hasattr(os, "geteuid"):
        return None
    stored, process = meta.get("socket"), meta.get("exec_process")
    if not isinstance(stored, str) or not isinstance(process, dict):
        return None
    # The file can come from someone else. A number alone, without its start, can be any process.
    if not process.get("start_token") or capture_process_identity(process.get("pid")) != process:
        return None
    place = Path(stored)  # RUNTIME/agroute/DIGEST/ROUTE.sock
    if not place.is_absolute() or len(place.parents) < 3:
        return None
    if socket_path is not None and place == socket_path.absolute():
        return None
    runtime = str(place.parents[2])
    try:
        own = os.stat(runtime).st_uid == os.geteuid()
        return runtime if own and channel_paths(state_root, route_id, runtime=runtime)[1] == place else None
    except (OSError, ValueError):  # also a name that no file can have
        return None


def new_channel_meta(route_id: str, host: str, worker_argv: list[str], *, cwd, output_file, stderr_file,
                     socket_path: Path | None, steerable: bool, reason: str | None,
                     session_id: str | None) -> dict:
    return {
        "format": EXEC_CHANNEL_FORMAT,
        "route_id": route_id,
        "host": host,
        "worker_argv": list(worker_argv),
        "cwd": str(resolve_path(cwd, "--cwd")) if cwd else os.getcwd(),
        "output_file": str(resolve_path(output_file, "--output-file")) if output_file else None,
        "stderr_file": str(resolve_path(stderr_file, "--stderr-file")) if stderr_file else None,
        "socket": str(socket_path.absolute()) if socket_path is not None else None,
        "steerable": steerable,
        "reason": reason,
        "session_id": session_id,
        "exec_process": capture_process_identity(os.getpid()),
    }


@contextlib.contextmanager
def _route_lock(state_root: Path, route_id: str):
    meta_path, _ = channel_paths(state_root, route_id)
    _private_dir(meta_path.parent)
    path = meta_path.with_suffix(".lock")
    with open(path, "a+") as handle, locked(handle, path):
        yield


def _resume_exec_args(config, exec_args) -> list[str]:
    args = list(exec_args)
    has_config = any(a == "--config" or a.startswith("--config=") for a in args)
    config_path = getattr(config, "config_path", None)
    capture_root = getattr(config, "capture_root", None)
    if (
        not has_config
        and config_path is not None
        and capture_root is not None
        and Path(config_path).parent == Path(capture_root)
    ):
        args.extend(["--config", str(config_path)])
    if not getattr(config, "include_user_config", True) and "--no-user-config" not in args:
        args.append("--no-user-config")
    return args


def _shown(value) -> str:
    """Text that a worker can have written, for an error: without control characters, and not too long."""
    from .trust import _printable

    shown = _printable(str(value)[:_MAX_ERROR_CHARS + 1])
    return shown if len(shown) <= _MAX_ERROR_CHARS else shown[:_MAX_ERROR_CHARS] + "..."


def deliver(config, target: dict, op: str, message: str | None, *, exec_command: list[str],
            exec_args: list[str] = (), wait_s: float = 30.0) -> dict:
    """Deliver `send`/`interrupt` to a route's live `agr exec`, resuming a finished worker for `send`."""
    from .routes import refuse_second_worker

    state_root = Path(config.state_root)
    route_id = target["route_id"]
    meta = load_channel_meta(state_root, route_id)
    if meta is None:
        raise AgRouteError(f"{op}: route '{route_id}' has no agr exec worker (only agr exec routes take messages)")
    request = {"op": op}
    if message is not None:
        request["message"] = message
    # Not the `socket` of the resume file: with a shipped store it could name another program's socket.
    _, socket_path = channel_paths(state_root, route_id)
    reply = control_request(socket_path, request)
    if reply is not None and (reply.get("ok") or not reply.get("closing")):
        if not reply.get("ok"):
            raise AgRouteError(f"{op}: {_shown(reply.get('error'))}")
        return {"route_id": route_id, "action": op, "mode": "live", **{k: v for k, v in reply.items() if k != "ok"}}
    runtime = _other_runtime(state_root, route_id, meta, socket_path) if reply is None else None
    if runtime is not None:
        raise AgRouteError(
            f"{op}: the agr exec of route '{route_id}' was started with another XDG_RUNTIME_DIR; "
            f"set XDG_RUNTIME_DIR={_shell_word(runtime)} and try again"
        )
    if op == "interrupt":
        raise AgRouteError(f"interrupt: route '{route_id}' has no live agr exec worker")
    if not meta.get("steerable"):
        raise AgRouteError(
            f"send: route '{route_id}' ran an agr exec worker without an input channel ({_shown(meta.get('reason'))})"
        )
    deadline = time.monotonic() + wait_s
    while exec_meta_alive(meta) and time.monotonic() < deadline:
        time.sleep(0.1)
        meta = load_channel_meta(state_root, route_id) or meta
    if exec_meta_alive(meta):
        raise AgRouteError(f"send: route '{route_id}' agr exec is still finishing; retry")
    ending = time.monotonic() + _ENDING_WAIT_S
    closed = None  # the `agr exec` that takes no more messages; asking it again could meet its end
    with contextlib.ExitStack() as held:
        while True:
            held.enter_context(_route_lock(state_root, route_id))
            meta = load_channel_meta(state_root, route_id) or meta
            reply = control_request(socket_path, request) if closed is None or meta.get("exec_process") != closed else None
            if reply is not None and reply.get("ok"):
                return {"route_id": route_id, "action": op, "mode": "live",
                        **{k: v for k, v in reply.items() if k != "ok"}}
            if reply is not None and not reply.get("closing"):
                raise AgRouteError(f"send: {_shown(reply.get('error'))}")  # the worker may have the message already
            if reply is not None:
                closed = meta.get("exec_process")
            try:
                refuse_second_worker(state_root, route_id, action="send")  # `agr exec` only logs the reason
                if exec_meta_alive(meta):
                    raise AgRouteError(f"send: route '{route_id}' agr exec is still finishing; retry")
                break
            except AgRouteError:
                if time.monotonic() >= ending:
                    raise
            held.close()  # other commands can go on
            time.sleep(0.1)
        if not meta.get("session_id"):
            raise AgRouteError(f"send: route '{route_id}' worker reported no session id to resume")
        # Start the resumed `agr exec` in the owning project so it validates the route's project
        # identity and store; `exec_plan_route(..., resume=True)` runs the worker in `meta["cwd"]`.
        project_cwd = str(config.capture_root) if getattr(config, "capture_root", None) else None
        resume_args = _resume_exec_args(config, exec_args)
        meta_path = Path(meta_path_for(state_root, route_id))
        error_log = meta_path.with_suffix(".resume.stderr.log")
        with open(meta_path.with_suffix(".resume.log"), "ab") as log_handle, open(error_log, "ab") as error_handle:
            popen_kwargs: dict[str, object] = {
                "stdin": subprocess.PIPE,
                "stdout": log_handle,
                "stderr": error_handle,
                "cwd": project_cwd,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = 0x00000008  # DETACHED_PROCESS
            else:
                popen_kwargs["start_new_session"] = True
            launched = launch_process(
                [*exec_command, "exec", route_id, "--resume", "--state-dir", str(state_root), *resume_args],
                kill_on_close=False,
                **popen_kwargs,
            )
            child = launched.proc
            launched.close_job()
        child.stdin.write(message.encode("utf-8"))
        child.stdin.close()
        start_deadline = time.monotonic() + wait_s
        ping_error: AgRouteError | None = None  # the last ping of the new exec, when that ping raised
        while time.monotonic() < start_deadline:
            fresh = load_channel_meta(state_root, route_id) or {}
            process = fresh.get("exec_process")
            if isinstance(process, dict) and process.get("pid") == child.pid:
                try:
                    reply_to_ping = control_request(socket_path, {"op": "ping"}, timeout=2.0)
                    ping_error = None  # an earlier error of a slow start does not outlive a later answer
                    if reply_to_ping is not None:
                        break
                except AgRouteError as exc:
                    if _wp.active_win32_pipe_api() is None:
                        raise  # on Linux this stays as it was
                    ping_error = exc  # on Windows a busy or silent pipe may still come ready: keep waiting
            if child.poll() is not None:
                break
            time.sleep(0.05)
        if child.poll() is not None and child.returncode != 0:
            # The worker can write to this log too, so no line of it is known to be from `agr exec`.
            raise AgRouteError(f"send: resumed agr exec exited with code {child.returncode}; see {error_log}")
        if ping_error is not None and child.poll() is None:
            raise AgRouteError(
                f"send: the message was written to a newly started agr exec of route '{route_id}', which did not "
                f"answer in time (last ping: {ping_error}); delivery is not confirmed; "
                f"look at `agr show {route_id}` before sending again"
            )
    return {"route_id": route_id, "action": "send", "mode": "resumed", "host": meta.get("host"),
            "session_id": meta.get("session_id"), "exec_pid": child.pid}


def meta_path_for(state_root: Path, route_id: str) -> Path:
    return channel_paths(state_root, route_id)[0]
