"""Lossless SQLite route events and cross-process howhard 4.0 decision-summary caching.

SQLite's immediate transactions serialize writes and cache misses. The default
rollback journal also permits read-only access without writable WAL sidecars.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat

from .source_reads import KEPT, db_change_stamp, touch
from .validation import AgRouteError

DATABASE = "routes.sqlite3"
HOWHARD_PAYLOADS_DB = "payloads.sqlite3"
_HEX64 = frozenset("0123456789abcdef")
# A decision's summary never changes once it was read from the receipt's own row (the id is the receipt's
# hash), so the process keeps its JSON text and decodes a fresh copy for each caller. A summary taken from a
# store while the receipt database was unreadable is not kept.
_SUMMARY_TEXT: dict[tuple, str] = {}
# `<store>` -> (the stamps of the store and the receipt database, the decisions found without a receipt
# row under those stamps).
_SUMMARY_MISS: dict[str, tuple[tuple, set[tuple]]] = {}
# `<store>` -> (highest event sequence, event count, decoded records), for `read_route_records_kept`.
_ROUTE_EVENTS: dict[str, tuple[int, int, list[dict]]] = {}
# The stores whose kept records, entries or misses changed since they were last saved for other processes.
CHANGED_STORES: set[str] = set()
# Earlier releases stored Claude `SubagentStart`/`SubagentStop` records with host "agy" (#264).
# Antigravity never emits these sources, so the pair identifies those records exactly.
_CLAUDE_SUBAGENT_HOOK_SOURCES = frozenset({"hook:SubagentStart", "hook:SubagentStop"})


def writable_store(root: Path) -> bool:
    parent = root
    while not parent.exists() and parent.parent != parent:
        parent = parent.parent
    if not os.access(parent, os.W_OK):
        return False
    db = root / DATABASE
    return not db.exists() or os.access(db, os.W_OK)


@contextmanager
def _connect(root: Path, *, writable: bool):
    connection = None
    try:
        if writable:
            root.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(root / DATABASE, timeout=30, isolation_level=None)
        elif (root / DATABASE).exists():
            connection = sqlite3.connect(
                (root / DATABASE).resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=30,
                isolation_level=None,
            )
        if connection is not None:
            connection.execute("PRAGMA busy_timeout = 30000")
            if writable:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        """CREATE TABLE IF NOT EXISTS route_events (
                        sequence INTEGER PRIMARY KEY,
                        payload BLOB NOT NULL,
                        source TEXT,
                        line_number INTEGER,
                        digest TEXT,
                        UNIQUE(source, line_number, digest)
                    )"""
                    )
                    connection.execute(
                        """CREATE TABLE IF NOT EXISTS decision_summaries (
                        decision_id TEXT NOT NULL,
                        mtime_ns INTEGER NOT NULL,
                        size INTEGER NOT NULL,
                        summary TEXT NOT NULL,
                        PRIMARY KEY(decision_id, mtime_ns, size)
                    )"""
                    )
                    connection.execute(
                        """CREATE TABLE IF NOT EXISTS reservation_state (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        payload BLOB NOT NULL
                    )"""
                    )
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        yield connection
    except sqlite3.Error as exc:
        raise AgRouteError(f"route store {root / DATABASE}: {exc}") from exc
    finally:
        if connection is not None:
            connection.close()


def _decode(payload):
    try:
        record = json.loads(payload)
    except (ValueError, UnicodeError):
        return None
    return record if isinstance(record, dict) else None


def _event_record(payload) -> dict | None:
    record = _decode(payload)
    if record is not None and (
        record.get("format") == "agroute-agent-event-v1"
        and record.get("host") == "agy"
        and record.get("source") in _CLAUDE_SUBAGENT_HOOK_SOURCES
    ):
        record["host"] = "claude"
    return record


def read_route_records(root: Path) -> list[dict]:
    """Read all route and close events from `<state_root>/routes.sqlite3`."""
    db_path = root / DATABASE
    if db_path.is_symlink() or not db_path.is_file():
        return []
    with _connect(root, writable=False) as db:
        if db is None:
            return []
        rows: list[dict] = []
        for (payload,) in db.execute("SELECT payload FROM route_events ORDER BY sequence"):
            record = _event_record(payload)
            if record is not None:
                rows.append(record)
        return rows


# What a plan record carries for `agr exec` and `agr close` alone. The snapshot does not read these
# fields, so the records it keeps go without them.
_UNREAD_BY_SNAPSHOT = ("fallback", "feedback")


def _kept_record(payload) -> dict | None:
    record = _event_record(payload)
    if record is not None:
        for field in _UNREAD_BY_SNAPSHOT:
            record.pop(field, None)
    return record


def read_route_records_kept(root: Path) -> list[dict]:
    """`read_route_records` without `_UNREAD_BY_SNAPSHOT`, for a reader that does not modify the records.

    Events are only ever appended, so a later call reads just the events after the last one it saw, and
    the records it saw before come back as the same objects. It checks the row count too: a store that
    lost or rewrote events is read again in full. A store that is gone takes the records read from it
    along; one that cannot be looked at raises, and what was read from it stays.
    """
    key = str(root)
    try:
        there = stat.S_ISREG(os.lstat(root / DATABASE).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        there = False
    if not there:
        if _ROUTE_EVENTS.pop(key, None) is not None:
            CHANGED_STORES.add(key)
        return []
    with _connect(root, writable=False) as db:
        if db is None:
            return []
        db.execute("BEGIN")  # one view of the store for the count and the new rows
        try:
            count, top = db.execute("SELECT COUNT(*), COALESCE(MAX(sequence), 0) FROM route_events").fetchone()
            held = _ROUTE_EVENTS.get(key)
            if held is not None and held[0] <= top:
                new = db.execute(
                    "SELECT payload FROM route_events WHERE sequence > ? ORDER BY sequence", (held[0],)
                ).fetchall()
                if held[1] + len(new) == count:
                    if new:
                        rows = held[2] + [r for r in (_kept_record(p) for (p,) in new) if r is not None]
                        _ROUTE_EVENTS[key] = (top, count, rows)
                        CHANGED_STORES.add(key)
                    return list(_ROUTE_EVENTS[key][2])
            rows = [r for r in (_kept_record(p) for (p,) in db.execute(
                "SELECT payload FROM route_events ORDER BY sequence")) if r is not None]
            _ROUTE_EVENTS[key] = (top, count, rows)
            CHANGED_STORES.add(key)
            return list(rows)
        finally:
            db.execute("COMMIT")


def read_reservation_snapshot(root: Path) -> bytes | None:
    """Return the committed reservation snapshot, or None for a legacy JSON-only store."""
    db_path = root / DATABASE
    if db_path.is_symlink() or not db_path.is_file():
        return None
    with _connect(root, writable=False) as db:
        if db is None:
            return None
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reservation_state'"
        ).fetchone():
            return None
        row = db.execute("SELECT payload FROM reservation_state WHERE singleton = 1").fetchone()
        if row is None:
            return None
        if not isinstance(row[0], bytes):
            raise AgRouteError(f"route store {db_path}: invalid reservation snapshot")
        return row[0]


def append_route_records(
    root: Path, records: list[dict], *, reservation_snapshot: bytes | None = None,
) -> None:
    if (root / DATABASE).is_symlink():
        raise AgRouteError(f"route store: refusing symlink at {root / DATABASE}")
    if not writable_store(root):
        raise AgRouteError(f"route store is read-only: {root}")
    with _connect(root, writable=True) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            db.executemany(
                "INSERT INTO route_events(payload) VALUES (?)",
                [(json.dumps(record, ensure_ascii=False).encode("utf-8"),) for record in records],
            )
            if reservation_snapshot is not None:
                db.execute(
                    """INSERT INTO reservation_state(singleton, payload) VALUES (1, ?)
                    ON CONFLICT(singleton) DO UPDATE SET payload=excluded.payload""",
                    (reservation_snapshot,),
                )
            db.commit()
        except BaseException:
            db.rollback()
            raise


def _decompress_zstd(blob: bytes) -> bytes | None:
    try:
        from compression import zstd as std_zstd  # type: ignore[import-not-found]

        return std_zstd.decompress(blob)
    except ImportError:
        pass
    except Exception:
        return None
    try:
        import zstandard

        return zstandard.ZstdDecompressor().decompress(blob)
    except ImportError:
        return None
    except Exception:
        return None


def _connect_howhard_payloads_ro(hh_root: Path | None):
    if hh_root is None:
        return None
    path = hh_root / HOWHARD_PAYLOADS_DB
    if path.is_symlink() or not path.is_file():
        return None
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        db.execute("PRAGMA busy_timeout = 30000")
        return db
    except sqlite3.Error:
        return None


def _summary_from_howhard_columns(
    chosen_raw,
    context_raw,
    task_type,
    risk_class,
    cap_met,
    needs_review,
) -> dict:
    chosen: dict = {}
    if isinstance(chosen_raw, str):
        try:
            parsed = json.loads(chosen_raw)
            if isinstance(parsed, dict):
                chosen = {k: parsed[k] for k in ("model", "family", "effort") if isinstance(parsed.get(k), str)}
                if "effort" in parsed and parsed["effort"] is None:
                    chosen["effort"] = None
        except ValueError:
            pass
    task_text = None
    if isinstance(context_raw, str):
        try:
            ctx = json.loads(context_raw)
            if isinstance(ctx, dict) and isinstance(ctx.get("task_text"), str):
                task_text = ctx["task_text"][:4000]
        except ValueError:
            pass
    return {
        "task_type": task_type if isinstance(task_type, str) else None,
        "risk_class": risk_class if isinstance(risk_class, str) else None,
        "cap_met": bool(cap_met) if isinstance(cap_met, int) else None,
        "needs_review": bool(needs_review) if isinstance(needs_review, int) else False,
        "chosen": chosen,
        "context": {"task_text": task_text},
        "cells": [],
        "forecasts": [],
    }


def howhard_payload_decisions(hh_root: Path | None) -> list[dict]:
    """List indexed decision rows from `<hh_root>/payloads.sqlite3` without inflating blobs.

    A decision's row never changes (its id is the hash of its receipt), and reading a row's columns
    walks the receipt blob stored before them. A database that changed since the last call is
    therefore listed by id alone, and only the ids not seen before are read in full.
    """
    if hh_root is None:
        return []
    path = hh_root / HOWHARD_PAYLOADS_DB
    key = ("hh-payload-rows", str(path))
    stamp = db_change_stamp(path)
    held = KEPT.get(key)
    if stamp is not None and held is not None and held[0] == stamp:
        touch(key)
        rows = held[1]
    else:
        rows = _read_payload_rows(hh_root, held[1] if held is not None else {})
        if rows is None:
            touch(key, changed=KEPT.pop(key, None) is not None)
            return []
        if stamp is not None:
            KEPT[key] = (stamp, rows)
        touch(key, changed=True)
    ordered = sorted(rows.items(), key=lambda item: (item[1][0] or "", item[0]), reverse=True)
    return [
        {
            "decision_id": dec_id,
            "at_utc": created_at,
            "task_type": task_type,
        }
        for dec_id, (created_at, task_type) in ordered
    ]


def _read_payload_rows(hh_root: Path | None, known: dict[str, tuple]) -> dict[str, tuple] | None:
    """`{decision_id: (created_at, task_type)}`, reading in full only the ids missing from `known`."""
    db = _connect_howhard_payloads_ro(hh_root)
    if db is None:
        return None
    try:
        ids = [row[0] for row in db.execute("SELECT decision_id FROM decisions")]
        rows = {dec_id: known[dec_id] for dec_id in ids if isinstance(dec_id, str) and dec_id in known}
        new = [dec_id for dec_id in ids if isinstance(dec_id, str) and dec_id and dec_id not in known]
        for start in range(0, len(new), 500):
            batch = new[start : start + 500]
            for dec_id, created_at, task_type in db.execute(
                "SELECT decision_id, created_at, task_type FROM decisions WHERE decision_id IN "
                f"({','.join('?' for _ in batch)})",
                batch,
            ):
                rows[str(dec_id)] = (
                    str(created_at) if created_at is not None else None,
                    str(task_type) if isinstance(task_type, str) else None,
                )
        return rows
    except sqlite3.Error:
        return None
    finally:
        db.close()


def load_howhard_decision_document(hh_root: Path | None, decision_id: str) -> dict | None:
    """Inflate one canonical receipt JSON dict from `<hh_root>/payloads.sqlite3` by 64-hex ID."""
    if len(decision_id) != 64 or not all(ch in _HEX64 for ch in decision_id):
        return None
    db = _connect_howhard_payloads_ro(hh_root)
    if db is None:
        return None
    try:
        row = db.execute("SELECT payload FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    if row is None or not isinstance(row[0], (bytes, bytearray, memoryview)):
        return None
    raw = _decompress_zstd(bytes(row[0]))
    if raw is None:
        return None
    doc = _decode(raw)
    if doc is not None:
        doc.setdefault("decision_id", decision_id)
    return doc


def decision_summary(root: Path, decision_id: str, hh_root: Path | None, extract, *, cache=True) -> dict | None:
    """Decompress a `howhard` 4.0 receipt at most once across writable-store processes."""
    if not decision_id:
        return None
    memo_key = ("decision-summary", str(root), decision_id, getattr(extract, "__qualname__", ""))
    memo = _SUMMARY_TEXT.get(memo_key)
    if memo is not None:
        return json.loads(memo)
    # No receipt row, and nothing changed in either store since that was found: still none.
    stamp = (db_change_stamp(root / DATABASE), db_change_stamp(hh_root / HOWHARD_PAYLOADS_DB)) if hh_root is not None else None
    if stamp is not None and None in stamp:
        stamp = None
    store = str(root)
    held = _SUMMARY_MISS.get(store)
    if held is not None and held[0] != stamp:
        del _SUMMARY_MISS[store]  # either store changed: every decision is looked up again
        CHANGED_STORES.add(store)
        held = None
    if held is not None and memo_key in held[1]:
        return None
    summary = _decision_summary(root, decision_id, hh_root, extract, memo_key, cache=cache)
    if summary is None and stamp is not None:
        if held is None:
            held = _SUMMARY_MISS[store] = (stamp, set())
        held[1].add(memo_key)
        CHANGED_STORES.add(store)
    return summary


def decision_summary_final(root: Path, decision_id: str, extract) -> bool:
    """Whether the summary of `decision_id` was read from its inflated receipt, so it cannot change."""
    return ("decision-summary", str(root), decision_id, getattr(extract, "__qualname__", "")) in _SUMMARY_TEXT


def _decision_summary(root: Path, decision_id: str, hh_root: Path | None, extract, memo_key, *, cache=True) -> dict | None:
    writable = cache and writable_store(root)
    with _connect(root, writable=writable) as db:
        if db is not None and writable:
            db.execute("BEGIN IMMEDIATE")
        try:
            cached = (
                db.execute(
                    "SELECT summary, size FROM decision_summaries WHERE decision_id=? AND mtime_ns=-1 ORDER BY size DESC LIMIT 1",
                    (decision_id,),
                ).fetchone()
                if db is not None
                else None
            )
            if cached is not None and cached[1] > 0:
                _SUMMARY_TEXT[memo_key] = cached[0]
                return json.loads(cached[0])

            hh_db = _connect_howhard_payloads_ro(hh_root)
            if hh_db is None:
                return json.loads(cached[0]) if cached is not None else None
            try:
                row = hh_db.execute(
                    "SELECT payload, chosen, context_summary, task_type, risk_class, cap_met, needs_review "
                    "FROM decisions WHERE decision_id=?",
                    (decision_id,),
                ).fetchone()
            except sqlite3.Error:
                row = None
            finally:
                hh_db.close()

            if row is None:
                return json.loads(cached[0]) if cached is not None else None

            blob = bytes(row[0]) if isinstance(row[0], (bytes, bytearray, memoryview)) else b""
            raw = _decompress_zstd(blob) if blob else None
            document = _decode(raw) if raw is not None else None
            if document is not None:
                summary = extract(document)
                del document, raw
                _SUMMARY_TEXT[memo_key] = json.dumps(summary)
                size_marker = max(1, len(blob))
                if db is not None and writable:
                    db.execute("DELETE FROM decision_summaries WHERE decision_id=? AND mtime_ns=-1", (decision_id,))
                    db.execute(
                        "INSERT OR REPLACE INTO decision_summaries VALUES (?, -1, ?, ?)",
                        (decision_id, size_marker, json.dumps(summary)),
                    )
                return summary

            # A summary rebuilt from the columns stands in for the receipt, so it is not kept as final.
            if cached is not None:
                return json.loads(cached[0])

            summary = _summary_from_howhard_columns(*row[1:])
            if db is not None and writable:
                db.execute(
                    "INSERT OR REPLACE INTO decision_summaries VALUES (?, -1, 0, ?)",
                    (decision_id, json.dumps(summary)),
                )
            return summary
        finally:
            if db is not None and writable:
                db.commit()
