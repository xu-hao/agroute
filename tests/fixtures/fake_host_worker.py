"""Fake host CLI workers that speak each `agr exec` input protocol (#195).

`main(host)` behaves like `claude -p --input-format stream-json`, `agy --input-format stream-json`
or `codex app-server`. Each turn runs `FAKE_STEPS` steps of `FAKE_STEP_S` seconds; a message that
arrives mid-turn is handled the way the real host handles it (Claude and Codex fold it into the
running turn, Antigravity queues it as the next turn). Every argv and input line is appended to
`FAKE_LOG` as JSON so tests can assert what the worker received.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

STEPS = int(os.environ.get("FAKE_STEPS", "4"))
STEP_S = float(os.environ.get("FAKE_STEP_S", "0.3"))
BG_S = float(os.environ.get("FAKE_BG_S", "0"))
LOG = os.environ.get("FAKE_LOG")
# Test-only orderings: `completed_first` (Codex answers a steer after the turn completes),
# `result_first` (Claude reports the interrupted result before its interrupt acknowledgement).
ORDER = os.environ.get("FAKE_ORDER", "")
TURN_START_ERROR = os.environ.get("FAKE_TURN_START_ERROR") == "1"
# `FAKE_BG_FOLLOWUP=0`: a background task ends but no follow-up turn starts.
BG_FOLLOWUP = os.environ.get("FAKE_BG_FOLLOWUP", "1") == "1"
_out_lock = threading.Lock()
stdin_closed = threading.Event()


def log(kind: str, value) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": kind, "value": value, "pid": os.getpid()}) + "\n")


def out(obj: dict) -> None:
    with _out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def reader() -> "queue.Queue":
    inbox: queue.Queue = queue.Queue()

    def pump():
        try:
            for line in sys.stdin:
                line = line.strip()
                if line:
                    log("stdin", json.loads(line))
                    inbox.put(json.loads(line))
            try:
                log("stdin_eof", None)
            except OSError:
                pass
        finally:
            stdin_closed.set()
            inbox.put(None)

    threading.Thread(target=pump, daemon=True).start()
    return inbox


def _text(msg: dict) -> str:
    content = (msg.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return " ".join(part.get("text", "") for part in content or [])


def _option(name: str) -> str | None:
    argv = sys.argv[1:]
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def claude() -> int:
    session = _option("--resume") or f"claude-session-{os.getpid()}"
    inbox = reader()
    out({"type": "system", "subtype": "init", "session_id": session})
    backlog: list = []
    exit_code = 0
    bg_started = False
    while True:
        msg = backlog.pop(0) if backlog else inbox.get()
        if msg is None:
            return exit_code
        if msg.get("type") != "user":
            continue
        out({**msg, "isReplay": True, "session_id": session})
        log("turn_started", _text(msg))
        texts = [_text(msg)]
        interrupted = False
        reported = False
        for _ in range(STEPS):
            time.sleep(STEP_S)
            try:
                extra = inbox.get_nowait()
            except queue.Empty:
                continue
            if extra is None:
                backlog.append(None)
                break
            if extra.get("type") == "control_request":
                ack = {"type": "control_response",
                       "response": {"subtype": "success", "request_id": extra["request_id"], "response": {}}}
                if ORDER == "result_first":
                    out({"type": "result", "subtype": "error_during_execution", "is_error": True,
                         "session_id": session})
                    # A worker whose input closes now exits without acknowledging.
                    if stdin_closed.wait(0.5):
                        return 1
                    out(ack)
                    reported = True
                    break
                out(ack)
                interrupted = True
                break
            out({**extra, "isReplay": True, "session_id": session})
            texts.append(_text(extra))
            break
        if reported:
            exit_code = 1
            continue
        if interrupted:
            out({"type": "result", "subtype": "error_during_execution", "is_error": True,
                 "session_id": session})
            exit_code = 1
            continue
        if BG_S and not bg_started:
            bg_started = True
            out({"type": "system", "subtype": "background_tasks_changed", "session_id": session,
                 "tasks": [{"task_id": "bg-1"}]})

            def finish_bg():
                time.sleep(BG_S)
                if stdin_closed.is_set():
                    return
                out({"type": "system", "subtype": "background_tasks_changed", "session_id": session, "tasks": []})
                # Like Claude, start the follow-up turn shortly after the task ends, if input is open.
                if stdin_closed.wait(0.5) or not BG_FOLLOWUP:
                    return
                log("bg_followup", None)
                out({"type": "system", "subtype": "init", "session_id": session})
                out({"type": "result", "subtype": "success", "is_error": False, "result": "background done",
                     "session_id": session})

            threading.Thread(target=finish_bg, daemon=True).start()
        out({"type": "assistant", "session_id": session,
             "message": {"content": [{"type": "text", "text": " | ".join(texts)}]}})
        out({"type": "result", "subtype": "success", "is_error": False, "result": " | ".join(texts),
             "session_id": session})
        exit_code = 0


def agy() -> int:
    conversation = _option("--conversation") or f"agy-conversation-{os.getpid()}"
    inbox = reader()
    out({"event": "init", "conversation_id": conversation, "init": {}})
    while True:
        msg = inbox.get()
        if msg is None:
            return 0
        if msg.get("event") != "user":
            return 2
        log("turn_started", _text(msg))
        for _ in range(STEPS):
            time.sleep(STEP_S)
        out({"event": "result", "result": {"conversation_id": conversation, "status": "SUCCESS",
                                           "response": _text(msg)}})


def codex_usage(thread_id, turn_id, last, total):
    def counts(values):
        inputs, cached, outputs, reasoning = values
        return {"inputTokens": inputs, "cachedInputTokens": cached, "outputTokens": outputs,
                "reasoningOutputTokens": reasoning, "totalTokens": inputs + outputs}

    out({"method": "thread/tokenUsage/updated", "params": {
        "threadId": thread_id, "turnId": turn_id,
        "tokenUsage": {"last": counts(last), "total": counts(total) if total else {}}}})


def codex() -> int:
    if sys.argv[1:2] != ["app-server"]:
        return 2
    inbox = reader()
    thread_id = None
    turn_no = 0
    pending_reply = None
    eof = False
    while True:
        if eof:
            return 0
        msg = inbox.get()
        if msg is None:
            return 0
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            out({"id": rid, "result": {"userAgent": "fake"}})
        elif method in ("thread/start", "thread/resume"):
            if method == "thread/resume":
                turn_no = 1
            thread_id = params.get("threadId") or f"thread-{os.getpid()}"
            out({"id": rid, "result": {"thread": {"id": thread_id}, "model": params.get("model")}})
            out({"method": "thread/started", "params": {"thread": {"id": thread_id}}})
        elif method == "turn/start" and TURN_START_ERROR:
            out({"id": rid, "error": {"code": -32600, "message": "turn rejected"}})
        elif method == "turn/start":
            turn_no += 1
            turn_id = f"turn-{turn_no}"
            out({"id": rid, "result": {"turn": {"id": turn_id, "items": [], "status": "inProgress"}}})
            out({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})
            log("turn_started", params["input"][0]["text"])
            log("turn_params", params)
            texts = [params["input"][0]["text"]]
            status = "completed"
            for _ in range(0 if ORDER == "steer_too_late" and turn_no > 1 else STEPS):
                time.sleep(STEP_S)
                try:
                    extra = inbox.get_nowait()
                except queue.Empty:
                    continue
                if extra is None:
                    eof = True
                    break
                if extra.get("method") == "turn/steer":
                    if ORDER == "steer_too_late":
                        pending_reply = {"id": extra["id"], "error": {"code": -32600, "message": "no active turn"}}
                        break
                    ok = extra["params"].get("expectedTurnId") == turn_id
                    reply = ({"id": extra["id"], "result": {"turnId": turn_id}} if ok else
                             {"id": extra["id"], "error": {"code": -32600, "message": "no active turn"}})
                    texts.append(extra["params"]["input"][0]["text"])
                    if ORDER == "completed_first":
                        pending_reply = reply
                    else:
                        out(reply)
                    break
                if extra.get("method") == "turn/interrupt":
                    if ORDER == "interrupt_completed_first":
                        pending_reply = {"id": extra["id"], "result": {}}
                    else:
                        out({"id": extra["id"], "result": {}})
                    status = "interrupted"
                    break
            if status == "completed":
                item = {"id": "item-1", "type": "agentMessage", "text": " | ".join(texts)}
                out({"method": "item/started", "params": {"item": {**item, "text": ""}}})
                out({"method": "item/completed", "params": {"item": item}})
                if ORDER == "last_only":
                    codex_usage(thread_id, turn_id, (7, 2, 3, 1), None)
                    codex_usage(thread_id, turn_id, (4, 0, 2, 0), None)
                elif ORDER == "paired_counters":
                    # Reconstruct two requests from each native total and final request.
                    # Reasoning counts are synthetic zeros.
                    if turn_no == 1:
                        first = (11742, 9344, 46, 0)
                        codex_usage(thread_id, turn_id, first, first)
                        codex_usage(thread_id, turn_id, (11813, 11739, 5, 0), (23555, 21083, 51, 0))
                    else:
                        codex_usage(thread_id, turn_id, (12518, 11810, 46, 0), (36073, 32893, 97, 0))
                        codex_usage(thread_id, turn_id, (12589, 12515, 5, 0), (48662, 45408, 102, 0))
                elif ORDER == "counter_recovery":
                    codex_usage(thread_id, turn_id, (7, 2, 3, 1), (7, 2, 3, 1))
                    codex_usage(thread_id, turn_id, (4, 1, 2, 0), (4, 1, 2, 0))
                    codex_usage(thread_id, turn_id, (6, 2, 3, 1), (6, 2, 3, 1))
                    codex_usage(thread_id, turn_id, (5, 0, 2, 0), (11, 2, 5, 1))
                elif turn_no == 1:
                    codex_usage(thread_id, turn_id, (7, 2, 3, 1), (7, 2, 3, 1))
                    codex_usage(thread_id, turn_id, (7, 2, 3, 1), (7, 2, 3, 1))  # repeated snapshot
                    codex_usage(thread_id, turn_id, (4, 0, 2, 0), (11, 2, 5, 1))
                else:
                    codex_usage("other-thread", turn_id, (90, 0, 2, 1), (90, 0, 2, 1))
                    codex_usage(thread_id, turn_id, (8, 4, 6, 2), (19, 6, 11, 3))
                    codex_usage(thread_id, turn_id, (8, 4, 6, 2), (27, 10, 17, 5))
            out({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {
                "id": turn_id, "items": [], "status": status,
                "error": {"message": "interrupted by agr"} if status != "completed" else None}}})
            if pending_reply is not None:
                # Answer late, and never after the input has closed.
                if stdin_closed.wait(0.3):
                    return 0
                out(pending_reply)
                pending_reply = None
            if eof or (stdin_closed.is_set() and inbox.empty()):
                return 0
        elif method == "turn/steer":
            out({"id": rid, "error": {"code": -32600, "message": "no active turn"}})


def main(host: str) -> int:
    if "--input-format" not in sys.argv and sys.argv[1:2] != ["app-server"]:
        return 0  # model discovery or usage probes made while planning
    log("argv", sys.argv[1:])
    log("cwd", os.getcwd())
    return {"claude": claude, "agy": agy, "codex": codex}[host]()
