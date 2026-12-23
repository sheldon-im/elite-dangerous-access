"""Durable local observations; replay is deliberately disconnected from output devices."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterator

from .protocol import Observation, ProtocolError, SOURCES, _text, parse_timestamp, utc_now

MAX_RECORD_BYTES = 16 * 1024 * 1024
_BATCH_COMMIT_COUNT = 32
_BATCH_COMMIT_INTERVAL_S = 0.25


class TraceError(RuntimeError):
    """A trace operation failed without inventing successful observations."""


class TraceBusyError(TraceError):
    pass


class TraceIntegrityError(TraceError):
    pass


class FileLease:
    """OS-backed exclusive lease. A crash releases it; the lock file stays in place."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = path.open("a+b")
        try:
            if self._file.seek(0, os.SEEK_END) == 0:
                self._file.write(b"\0")
                self._file.flush()
            self._file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError) as exc:
            self._file.close()
            raise TraceBusyError(f"Another writer owns {path.parent}") from exc

    def close(self) -> None:
        if self._file.closed:
            return
        try:
            self._file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        finally:
            self._file.close()

    def __enter__(self) -> FileLease:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _validate_record(value: Any) -> dict[str, Any]:
    return Observation.from_dict(value).to_dict()


def _validate_and_freeze_payload(payload: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ProtocolError("payload must be an object")
    try:
        payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        frozen_payload = json.loads(payload_json)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ProtocolError("payload must contain finite JSON values") from exc
    if frozen_payload != payload:
        raise ProtocolError("payload must use JSON object keys and values")
    return payload_json, frozen_payload


@dataclass
class ReplayResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    complete: bool = True
    build_id: str | None = None
    session_id: str | None = None
    delivery_mode: str = "replay"

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.records)

    def summary(self) -> dict[str, Any]:
        return {"delivery_mode": self.delivery_mode, "complete": self.complete,
                "build_id": self.build_id, "session_id": self.session_id,
                "record_count": len(self.records), "diagnostics": self.diagnostics}


def replay(path: str | Path, *, strict: bool = False) -> ReplayResult:
    """Read a verified prefix. Truncated/corrupt data is reported, never repaired here."""
    path = Path(path)
    if path.is_dir():
        path = path / "observations.jsonl"
    result = ReplayResult()
    with path.open("rb") as stream:
        expected_seq = 1
        while True:
            offset = stream.tell()
            line = stream.readline(MAX_RECORD_BYTES + 1)
            if not line:
                break
            reason = None
            if len(line) > MAX_RECORD_BYTES:
                reason = "record_too_large"
            elif not line.endswith(b"\n"):
                reason = "incomplete_tail"
            else:
                try:
                    value = _validate_record(json.loads(line.decode("utf-8")))
                    if value["seq"] != expected_seq:
                        raise ValueError("Non-contiguous sequence")
                    if result.build_id is None:
                        result.build_id, result.session_id = value["build_id"], value["session_id"]
                    elif (value["build_id"], value["session_id"]) != (result.build_id, result.session_id):
                        raise ValueError("Mixed build or session")
                except (ValueError, TypeError, UnicodeError, OverflowError) as exc:
                    reason = "invalid_record"
                    detail = str(exc)
            if reason:
                diagnostic = {"code": reason, "offset": offset, "line": expected_seq}
                if reason == "invalid_record":
                    diagnostic["detail"] = detail
                result.diagnostics.append(diagnostic)
                result.complete = False
                if strict:
                    raise TraceIntegrityError(f"{path}: {diagnostic}")
                break
            result.records.append(value)
            expected_seq += 1
    return result


class TraceStore:
    """One writer per session. JSONL is authoritative; SQLite can be rebuilt."""

    def __init__(self, root: str | Path, build_id: str, session_id: str, *, durable: bool = True,
                 enable_index: bool = True, max_bytes: int | None = None):
        if not isinstance(build_id, str) or not build_id.strip():
            raise ValueError("build_id is required")
        if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", session_id):
            raise ValueError("session_id must be a safe directory name")
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("max_bytes must be a positive integer")
        self.root = Path(root).resolve()
        self.directory = self.root / session_id
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.directory.is_symlink() or self.directory.resolve().parent != self.root:
            raise ValueError("Session directory escapes root")
        self.path = self.jsonl_path = self.directory / "observations.jsonl"
        self.db_path = self.directory / "index.sqlite3"
        self.build_id, self.session_id = build_id, session_id
        self.durable = durable
        self.enable_index = bool(enable_index)
        self.max_bytes = max_bytes
        self._guard = threading.RLock()
        self._closed = False
        self._broken = False
        self._capped = False
        self._lease = FileLease(self.directory / ".writer.lock")
        self._stream = None
        self._db = None
        self._pending_commits = 0
        self._first_uncommitted_mono = 0.0
        try:
            existing = replay(self.path, strict=True) if self.path.exists() else ReplayResult()
            if existing.records and (existing.build_id, existing.session_id) != (build_id, session_id):
                raise TraceIntegrityError("Existing trace has a different build or session")
            self._seq = len(existing.records)
            self._stream = self.path.open("ab")
            self._expected_size = self._stream.tell()
            self._capped = self.max_bytes is not None and self._expected_size >= self.max_bytes
            if self.enable_index:
                self._db = sqlite3.connect(self.db_path, timeout=5, check_same_thread=False)
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=FULL" if self.durable else "PRAGMA synchronous=NORMAL")
                self._db.execute("CREATE TABLE IF NOT EXISTS observations (seq INTEGER PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL, observed_at TEXT NOT NULL, file_offset INTEGER NOT NULL, byte_length INTEGER NOT NULL, sha256 TEXT NOT NULL, payload_json TEXT NOT NULL)")
                self._db.execute("CREATE INDEX IF NOT EXISTS observation_kind ON observations(source, kind, seq)")
                # Rebuild after a crash between durable JSONL append and index commit.
                with self._db:
                    self._db.execute("DELETE FROM observations")
                    with self.path.open("rb") as original:
                        for record in existing.records:
                            offset = original.tell()
                            raw = original.readline()
                            self._index(record, offset, raw)
        except BaseException:
            self.close()
            raise

    def _index(self, record: dict[str, Any], offset: int, raw: bytes, *, payload_json: str | None = None) -> None:
        if payload_json is None:
            payload_json = json.dumps(record["payload"], ensure_ascii=False, allow_nan=False)
        self._db.execute("INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (record["seq"], record["source"], record["kind"], record["observed_at"],
                          offset, len(raw), hashlib.sha256(raw).hexdigest(), payload_json))

    def _commit_pending(self) -> None:
        if self._db is not None and self._pending_commits > 0:
            self._db.commit()
            self._pending_commits = 0
            self._first_uncommitted_mono = 0.0

    def append(self, source: str, kind: str, payload: dict[str, Any], *, observed_at: str | None = None) -> dict[str, Any]:
        with self._guard:
            if self._closed or self._broken:
                raise TraceError("Trace is closed or requires recovery")
            if self._capped:
                raise TraceError("Trace size limit reached")
            ts = observed_at or utc_now()
            _text(self.build_id, "build_id", limit=256)
            _text(self.session_id, "session_id", limit=256)
            _text(kind, "kind", limit=128)
            if observed_at:
                parse_timestamp(ts)
            if not isinstance(source, str) or source not in SOURCES:
                raise ProtocolError("unknown observation source")
            # Validate and freeze mutable caller payload once, reusing payload_json for indexing.
            payload_json, frozen_payload = _validate_and_freeze_payload(payload)
            record = {"schema": 1, "build_id": self.build_id, "session_id": self.session_id,
                      "seq": self._seq + 1, "observed_at": ts,
                      "source": source, "kind": kind, "payload": frozen_payload}
            raw = (json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
            if len(raw) > MAX_RECORD_BYTES:
                raise ValueError("Observation exceeds record size limit")
            if self.max_bytes is not None and self._expected_size + len(raw) > self.max_bytes:
                self._capped = True
                raise TraceError("Trace size limit reached")
            if os.fstat(self._stream.fileno()).st_size != self._expected_size:
                self._broken = True
                raise TraceIntegrityError("Trace size changed outside this writer")
            try:
                offset = self._expected_size
                self._stream.write(raw)
                self._stream.flush()
                if self.durable:
                    os.fsync(self._stream.fileno())
                if self._db is not None:
                    self._index(record, offset, raw, payload_json=payload_json)
                    if self.durable:
                        self._db.commit()
                        self._pending_commits = 0
                        self._first_uncommitted_mono = 0.0
                    else:
                        now = time.monotonic()
                        if self._pending_commits == 0:
                            self._first_uncommitted_mono = now
                        self._pending_commits += 1
                        if (self._pending_commits >= _BATCH_COMMIT_COUNT
                                or (now - self._first_uncommitted_mono) >= _BATCH_COMMIT_INTERVAL_S):
                            self._db.commit()
                            self._pending_commits = 0
                            self._first_uncommitted_mono = 0.0
                self._seq += 1
                self._expected_size += len(raw)
            except BaseException:
                self._broken = True
                raise
            return record

    def query(self, *, source: str | None = None, kind: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError("limit must be between 1 and 10000")
        with self._guard:
            if self._closed or self._broken:
                raise TraceError("Trace is closed or requires recovery")
            if not self.enable_index or self._db is None:
                raise TraceError("Trace index is disabled")
            self._commit_pending()
            clauses, parameters = [], []
            for column, value in (("source", source), ("kind", kind)):
                if value is not None:
                    clauses.append(f"{column}=?")
                    parameters.append(value)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = self._db.execute("SELECT file_offset, byte_length, sha256 FROM observations" + where + " ORDER BY seq LIMIT ?", (*parameters, limit)).fetchall()
            result = []
            with self.path.open("rb") as stream:
                for offset, length, digest in rows:
                    stream.seek(offset)
                    raw = stream.read(length)
                    if hashlib.sha256(raw).hexdigest() != digest:
                        raise TraceIntegrityError("Trace no longer matches its index")
                    result.append(_validate_record(json.loads(raw)))
            return result

    def flush(self) -> None:
        with self._guard:
            if self._closed or self._broken:
                return
            if self._stream is not None and not self._stream.closed:
                self._stream.flush()
                os.fsync(self._stream.fileno())
            if self._db is not None:
                self._db.commit()
                self._pending_commits = 0
                self._first_uncommitted_mono = 0.0

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
            try:
                if not self._broken:
                    if self._stream is not None and not self._stream.closed:
                        try:
                            self._stream.flush()
                            os.fsync(self._stream.fileno())
                        except OSError:
                            pass
                    if self._db is not None:
                        try:
                            self._db.commit()
                        except (OSError, sqlite3.Error):
                            pass
                        finally:
                            self._pending_commits = 0
                            self._first_uncommitted_mono = 0.0
                        execute = getattr(self._db, "execute", None)
                        if self.enable_index and callable(execute):
                            try:
                                execute("PRAGMA wal_checkpoint(TRUNCATE)")
                            except (OSError, sqlite3.Error):
                                pass
            finally:
                try:
                    if self._db is not None:
                        try:
                            self._db.close()
                        except (OSError, sqlite3.Error):
                            pass
                finally:
                    try:
                        if self._stream is not None:
                            try:
                                self._stream.close()
                            except OSError:
                                pass
                    finally:
                        self._lease.close()

    def __enter__(self) -> TraceStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
