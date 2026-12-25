"""howhard's observation log as typed rows without its text, read only as far as it grew.

`outcomes.jsonl` and `pending.jsonl` hold one observation or amendment per line. A line carries the
task text, the project context and the usage report of its execution, which is why the two files run
to tens of megabytes for a few thousand lines, while a route list reads a dozen small values of each.

`rows` gives those values for every line. They are kept in the route store (`observation_rows`,
with how far each file was read and a checksum in `observation_files`), so a process parses only the
lines appended since any process last read the file. A file that was shortened, rewritten or replaced
no longer has the same bytes before that point and is read again from the start; a missing or damaged
index table is rebuilt from the file as well. The rows hold no task or note text: where a line has
one, the row holds at most the short single-line table label plus the byte range of the line, and
`line_text` reads the text for the one route that is opened. A store that cannot be written gets the
same rows without keeping them on disk.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import zlib

from .source_reads import file_stamp

FILES = ("outcomes.jsonl", "pending.jsonl")
_SCALARS = (
    "id", "amends", "decision_id", "outcome", "observed_at", "cause", "tokens", "seconds", "cost_usd",
    "credit_usd", "needed_credit_usd", "task_type", "risk_class", "model", "effort",
)
_CORRECTIONS = ("tokens", "seconds", "cost_usd", "credit_usd", "needed_credit_usd")
_FULL_OBSERVATION_KEYS = (
    "id", "amends", "decision_id", "outcome", "observed_at", "cause", "tokens", "seconds", "cost_usd",
    "credit_usd", "needed_credit_usd", "note", "task_text", "task_type", "risk_class", "model", "effort",
)
_FINGERPRINT_BYTES = 4096
_FILES_COLS = ("file", "dev", "ino", "consumed", "fingerprint", "row_count", "checksum")
_ROWS_COLS = ("file", "offset", "row")
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS observation_files (
        file TEXT PRIMARY KEY,
        dev INTEGER NOT NULL,
        ino INTEGER NOT NULL,
        consumed INTEGER NOT NULL,
        fingerprint TEXT NOT NULL,
        row_count INTEGER NOT NULL,
        checksum INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS observation_rows (
        file TEXT NOT NULL,
        offset INTEGER NOT NULL,
        row TEXT NOT NULL,
        PRIMARY KEY(file, offset)
    )""",
)
# `<file>` -> (stat stamp, bytes consumed, fingerprint, row count, checksum, whole-line rows, all rows)
_HELD: dict[str, tuple] = {}


def first_line(text: str | None, fallback: str = "task") -> str:
    if not text or not isinstance(text, str):
        return fallback
    for line in text.splitlines():
        cleaned = line.strip()
        while cleaned.startswith(("# ", "## ", "### ", "- ", "* ")):
            cleaned = cleaned.split(" ", 1)[1].strip()
        stripped = " ".join(cleaned.split())
        if stripped:
            return stripped[:160]
    return fallback


def label_hint(text: str | None) -> str | None:
    """Short first-line label hint without copying task_text.

    `None` when `text` is absent or empty (later sources still apply), `""` when `text` is non-empty
    whitespace (stops fallback to later text sources and selects `fallback`), else the <=160-char line.
    """
    if not text or not isinstance(text, str):
        return None
    return first_line(text, fallback="")


def resolve_label(*hints: str | None, fallback: str = "task") -> str:
    for hint in hints:
        if hint is not None:
            return hint if hint else fallback
    return fallback


def _usage_fields(usage):
    """What the credit of an execution is read from in an `execution_usage` value."""
    if not isinstance(usage, dict):
        return None if isinstance(usage, list) else usage
    provenance, segments = usage.get("provenance"), usage.get("segments")
    return {
        "provenance": {"completed": True} if isinstance(provenance, dict) and provenance.get("completed") is True else None,
        "segments": [
            {
                field: {"usd": cost.get("usd")} if isinstance(cost := segment[field], dict) else None
                for field in ("billed_cost", "estimated_cost") if field in segment
            } if isinstance(segment, dict) else None
            for segment in segments
        ] if isinstance(segments, list) else None,
    }


def _typed(item: dict, where: list) -> dict:
    """The values a route row or calibration reads of one line; `where` is `[file, offset, length]`."""
    row = {key: item[key] for key in _SCALARS if key in item}
    row["_line"] = where
    if "note" in item:
        row["note"] = where if item["note"] else None
    raw_task = item.get("task_text")
    if isinstance(raw_task, str):
        row["task_text"] = where if raw_task else ""
        hint = label_hint(raw_task)
        if hint is not None:
            row["_label_obs"] = hint
    if "execution_usage" in item:
        row["execution_usage"] = _usage_fields(item["execution_usage"])
    corrections = item.get("measurement_corrections")
    if isinstance(corrections, dict):
        kept = {key: corrections[key] for key in _CORRECTIONS if key in corrections}
        if "execution_usage" in corrections:
            kept["execution_usage"] = _usage_fields(corrections["execution_usage"])
        row["measurement_corrections"] = kept
    return row


def _parse(data: bytes, name: str, base: int) -> list[tuple[int, dict]]:
    """`(offset, typed row)` of each line of `data` that is a JSON object; `data` starts at `base`."""
    found = []
    at = 0
    for raw in data.splitlines(keepends=True):
        offset, at = base + at, at + len(raw)
        line = raw.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            found.append((offset, _typed(item, [name, offset, len(raw)])))
    return found


def _fingerprint(handle, offset: int) -> str:
    handle.seek(max(0, offset - _FINGERPRINT_BYTES))
    return hashlib.blake2b(handle.read(min(_FINGERPRINT_BYTES, offset)), digest_size=16).hexdigest()


def _advance_crc(crc: int, entries: list[tuple[int, str]]) -> int:
    for offset, text in entries:
        crc = zlib.crc32(f"{offset}:{text}\n".encode("utf-8"), crc)
    return crc & 0xFFFFFFFF


def _table_columns(db: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})"))


def _valid_schema(db: sqlite3.Connection) -> bool:
    return (
        _table_columns(db, "observation_files") == _FILES_COLS
        and _table_columns(db, "observation_rows") == _ROWS_COLS
    )


def _stored(store_db: Path, path: str, dev: int, ino: int) -> tuple[int, str, int, int, list[dict]] | None:
    """What the store keeps of `path` (matching `(dev, ino)`): `(consumed, fingerprint, count, crc, rows)`, or `None`."""
    if store_db.is_symlink() or not store_db.is_file():
        return None
    from .route_store import RouteStoreError, open_sqlite_readonly

    try:
        with open_sqlite_readonly(store_db, timeout=30) as db:
            if not _valid_schema(db):
                return None
            state = db.execute(
                "SELECT dev, ino, consumed, fingerprint, row_count, checksum FROM observation_files WHERE file=?",
                (path,),
            ).fetchone()
            if state is None:
                return None
            stored_dev, stored_ino, consumed, fingerprint, row_count, checksum = state
            if (
                stored_dev != dev or stored_ino != ino
                or type(consumed) is not int or consumed < 0
                or not isinstance(fingerprint, str)
                or type(row_count) is not int or row_count < 0
                or type(checksum) is not int
            ):
                return None
            pairs = db.execute(
                "SELECT offset, row FROM observation_rows WHERE file=? ORDER BY offset",
                (path,),
            ).fetchall()
    except (RouteStoreError, sqlite3.Error):
        return None
    if len(pairs) != row_count or any(type(off) is not int or not isinstance(txt, str) for off, txt in pairs):
        return None
    if _advance_crc(0, pairs) != (checksum & 0xFFFFFFFF):
        return None
    try:
        parsed = json.loads("[" + ",".join(txt for _, txt in pairs) + "]")
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, list) or not all(isinstance(r, dict) for r in parsed):
        return None
    return consumed, fingerprint, row_count, checksum & 0xFFFFFFFF, parsed


def _store(
    store_db: Path,
    path: str,
    dev: int,
    ino: int,
    consumed: int,
    fingerprint: str,
    row_count: int,
    checksum: int,
    added: list[tuple[int, str]],
    all_serialized: list[tuple[int, str]] | None,
    restart: bool,
) -> None:
    """Persist `added` and the new read position in one transaction; read-only stores are left alone."""
    from .route_store import uses_wal

    try:
        if store_db.is_symlink() or not store_db.is_file() or not os.access(store_db, os.W_OK) or uses_wal(store_db):
            return
    except OSError:
        return
    db = None
    try:
        db = sqlite3.connect(store_db, timeout=30, isolation_level=None)
        db.execute("PRAGMA busy_timeout = 30000")
        db.execute("BEGIN IMMEDIATE")
        schema_ok = _valid_schema(db)
        if not schema_ok:
            if _table_columns(db, "observation_files") or _table_columns(db, "observation_rows"):
                db.execute("DROP TABLE IF EXISTS observation_files")
                db.execute("DROP TABLE IF EXISTS observation_rows")
            for statement in _SCHEMA:
                db.execute(statement)
            to_insert = all_serialized if all_serialized is not None else added
        else:
            if restart:
                db.execute("DELETE FROM observation_rows WHERE file=?", (path,))
            to_insert = all_serialized if (restart and all_serialized is not None) else added
        if to_insert:
            db.executemany(
                "INSERT OR REPLACE INTO observation_rows(file, offset, row) VALUES (?,?,?)",
                [(path, offset, text) for offset, text in to_insert],
            )
        db.execute(
            "INSERT OR REPLACE INTO observation_files(file, dev, ino, consumed, fingerprint, row_count, checksum) "
            "VALUES (?,?,?,?,?,?,?)",
            (path, dev, ino, consumed, fingerprint, row_count, checksum & 0xFFFFFFFF),
        )
        db.execute("COMMIT")
    except sqlite3.Error:
        if db is not None and db.in_transaction:
            try:
                db.rollback()
            except sqlite3.Error:
                pass
    finally:
        if db is not None:
            db.close()


def _serialize_pairs(pairs: list[tuple[int, dict]]) -> list[tuple[int, str]]:
    return [(offset, json.dumps(row, separators=(",", ":"))) for offset, row in pairs]


def file_rows(path: Path, store_db: Path | None = None) -> list[dict]:
    """The typed rows of one observation file, in file order: the same list while the file is unchanged.

    The caller must not modify the returned list or its dicts.
    """
    key = str(path)
    try:
        st = os.lstat(path)
    except OSError:
        _HELD.pop(key, None)
        return []
    if not stat.S_ISREG(st.st_mode):  # opening a FIFO would wait for its writer
        _HELD.pop(key, None)
        return []
    stamp = file_stamp(path)
    held = _HELD.get(key)
    if stamp is not None and held is not None and held[0] == stamp:
        return held[6]

    name = path.name
    from_memory = False
    if held is not None and held[0] is not None and stamp is not None and held[0][:2] == stamp[:2]:
        _, consumed, fingerprint, row_count, checksum, base_rows, _ = held
        from_memory = True
        restart = False
    else:
        kept = _stored(store_db, key, st.st_dev, st.st_ino) if store_db is not None else None
        if kept is not None:
            consumed, fingerprint, row_count, checksum, base_rows = kept
            restart = False
        else:
            consumed, fingerprint, row_count, checksum, base_rows = 0, "", 0, 0, []
            restart = True

    try:
        with open(path, "rb") as handle:
            if consumed and (consumed > st.st_size or _fingerprint(handle, consumed) != fingerprint):
                consumed, fingerprint, row_count, checksum, base_rows = 0, "", 0, 0, []
                restart = True
                from_memory = False
            elif consumed == 0 and st.st_size == 0 and row_count > 0:
                row_count, checksum, base_rows = 0, 0, []
                restart = True
                from_memory = False
            handle.seek(consumed)
            data = handle.read()
            whole = data.rfind(b"\n") + 1
            added_pairs = _parse(data[:whole], name, consumed) if whole else []
            tail = [row for _, row in _parse(data[whole:], name, consumed + whole)] if whole < len(data) else []
            if whole or restart:
                consumed += whole
                fingerprint = _fingerprint(handle, consumed)
                serialized_added = _serialize_pairs(added_pairs)
                row_count += len(serialized_added)
                checksum = _advance_crc(checksum, serialized_added)
                base_rows = base_rows + [row for _, row in added_pairs]
                if store_db is not None:
                    # If the store lacked valid tables while we resumed from memory, supply all rows too.
                    all_serialized = None
                    if restart:
                        all_serialized = serialized_added
                    elif from_memory and _stored(store_db, key, st.st_dev, st.st_ino) is None:
                        all_serialized = _serialize_pairs([
                            (r["_line"][1], r) for r in base_rows if isinstance(r.get("_line"), list)
                        ])
                        row_count = len(all_serialized)
                        checksum = _advance_crc(0, all_serialized)
                    _store(
                        store_db, key, st.st_dev, st.st_ino, consumed, fingerprint, row_count, checksum,
                        serialized_added, all_serialized, restart,
                    )
    except OSError:
        return []

    combined = base_rows + tail if tail else base_rows
    _HELD[key] = (stamp, consumed, fingerprint, row_count, checksum, base_rows, combined)
    return combined


def rows(hh_root: Path, store_db: Path | None = None) -> list[dict]:
    """The typed rows of `outcomes.jsonl` and then `pending.jsonl`."""
    found: list[dict] = []
    for name in FILES:
        found.extend(file_rows(hh_root / name, store_db))
    return found


def applied_order(entries: list[dict]) -> list[dict]:
    """The rows in the order howhard applies them: every row after the row that it amends, wherever that row is.

    Rows are taken in file order, and the first row of an amends chain is applied before the rows that
    follow it, as `howhard` does. A loop is cut where it closes. Rows that name no known row keep their place.
    """
    position: dict[str, int] = {}
    for index, item in enumerate(entries):
        if isinstance(item.get("id"), str) and item["id"]:
            position[item["id"]] = index
    done: set[int] = set()
    ordered: list[dict] = []
    for index in range(len(entries)):
        chain: list[int] = []
        seen: set[int] = set()
        current: int | None = index
        while current is not None and current not in done and current not in seen:
            seen.add(current)
            chain.append(current)
            amends = entries[current].get("amends")
            current = position.get(amends) if isinstance(amends, str) else None
        for hit in reversed(chain):
            done.add(hit)
            ordered.append(entries[hit])
    return ordered


def line_text(hh_root: Path, where, field: str):
    """The `field` of the line at `where` (`[file, offset, length]`), or `None` when it is no longer there."""
    if not isinstance(where, list) or len(where) != 3:
        return None
    name, offset, length = where
    if name not in FILES or type(offset) is not int or type(length) is not int or offset < 0 or length <= 0:
        return None
    target = hh_root / name
    if target.is_symlink() or not target.is_file():
        return None
    try:
        with open(target, "rb") as handle:
            handle.seek(offset)
            item = json.loads(handle.read(length))
    except (OSError, ValueError):
        return None
    return item.get(field) if isinstance(item, dict) else None


def external_observation_snapshot(hh_root: Path, obs: dict) -> dict:
    """Materialize a durable self-contained observation snapshot for `agr close --howhard-state-dir`."""
    snap = {key: obs[key] for key in _FULL_OBSERVATION_KEYS if key in obs and key not in ("note", "task_text")}
    note_val = obs.get("note")
    if isinstance(note_val, list):
        resolved_note = line_text(hh_root, note_val, "note")
        if resolved_note is not None:
            snap["note"] = resolved_note
    elif note_val is not None:
        snap["note"] = note_val
    task_val = obs.get("task_text")
    if isinstance(task_val, list):
        resolved_task = line_text(hh_root, task_val, "task_text")
        if isinstance(resolved_task, str):
            snap["task_text"] = resolved_task
    elif isinstance(task_val, str):
        snap["task_text"] = task_val
    if "_label_obs" in obs:
        snap["_label_obs"] = obs["_label_obs"]
    if "graded_at" in obs:
        snap["graded_at"] = obs["graded_at"]
    if isinstance(obs.get("measurement_corrections"), dict):
        snap["measurement_corrections"] = {
            k: obs["measurement_corrections"][k]
            for k in ("tokens", "seconds", "cost_usd")
            if k in obs["measurement_corrections"]
        }
    return snap
