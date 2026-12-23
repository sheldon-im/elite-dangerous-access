"""Supporting clock-sync, diagnostics, and companion JSON reader primitives for official Frontier files."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable


# NTFS mtime ticks can be up to 15.625ms; only trust an unchanged stat tuple
# once the file's mtime is at least 1s older than the wall clock at read start
# ("racy stat" guard) so same-tick same-size overwrites are never missed.
_STAT_FASTPATH_MIN_AGE_NS = 1_000_000_000
_MAX_DIAGNOSTICS = 256
_MAX_MISSING_TAILS = 32
_RETRYABLE_WINERRORS = frozenset({5, 32, 33})
# Bounded total backoff (45ms) for transient NTFS/Defender sharing violations
# and Elite Dangerous's in-place Status.json truncation window.
_SHARING_RETRY_DELAYS: tuple[float, ...] = (0.005, 0.010, 0.012, 0.018)


def _is_retryable_sharing_error(exc: BaseException) -> bool:
    """Return True for transient Windows sharing/access errors safe to retry briefly."""
    if isinstance(exc, PermissionError):
        return True
    return isinstance(exc, OSError) and getattr(exc, 'winerror', None) in _RETRYABLE_WINERRORS


def scan_journal_entries(directory: Path) -> list[Path]:
    """Enumerate ``Journal.*.log`` files via ``os.scandir`` without suppressing errors."""
    entries: list[Path] = []
    with os.scandir(directory) as it:
        for entry in it:
            if fnmatch.fnmatch(entry.name, "Journal.*.log"):
                entries.append(Path(entry.path))
    entries.sort()
    return entries


def prune_missing_tails(tails: dict[Path, Any], active: set[Path], *, max_missing: int = _MAX_MISSING_TAILS) -> int:
    """Evict oldest unaliased ``tail.missing`` entries beyond ``max_missing``."""
    live_tails = {id(tail) for path, tail in tails.items() if path in active}
    unaliased_missing = [
        path for path, tail in tails.items()
        if path not in active and tail.missing and id(tail) not in live_tails
    ]
    overflow = len(unaliased_missing) - max_missing
    if overflow <= 0:
        return 0
    for path in unaliased_missing[:overflow]:
        tails.pop(path, None)
    return overflow


class OfficialClockSync:
    """Bounded wall-clock skew tracker between Frontier's official UTC timestamps and the local PC clock.

    Elite Dangerous writes Frontier's server-synchronized UTC time (integer seconds)
    into Status.json and Journal.*.log, whereas a player's Windows clock can drift
    several seconds behind or ahead of NTP. Calibration only occurs from freshly
    written files whose OS ``st_mtime_ns`` is within ``max_mtime_lag_seconds`` of
    the local wall clock at read time, and is clamped to ``±max_offset_seconds``.
    """

    def __init__(
        self,
        *,
        max_offset_seconds: float = 120.0,
        max_mtime_lag_seconds: float = 2.0,
        deadband_seconds: float = 1.0,
        recalibrate_confirmations: int = 2,
    ) -> None:
        if max_offset_seconds <= 0 or max_mtime_lag_seconds <= 0 or deadband_seconds < 0 or recalibrate_confirmations < 1:
            raise ValueError('Invalid OfficialClockSync bounds')
        self.max_offset_seconds = float(max_offset_seconds)
        self.max_mtime_lag_seconds = float(max_mtime_lag_seconds)
        self.deadband_seconds = float(deadband_seconds)
        self.recalibrate_confirmations = int(recalibrate_confirmations)
        self._lock = threading.Lock()
        self._offset_seconds = 0.0
        self._calibrated = False
        self._pending_step_delta: float | None = None
        self._pending_step_count = 0
        self._status_floor: datetime | None = None

    def offset_seconds(self) -> float:
        """Estimated ``frontier_utc - local_pc_utc`` in seconds."""
        with self._lock:
            return self._offset_seconds

    def observe_status_floor(self, floor: datetime) -> None:
        """Record the latest Journal context-transition timestamp as a Status floor."""
        utc_floor = floor.astimezone(timezone.utc)
        with self._lock:
            if self._status_floor is None or utc_floor > self._status_floor:
                self._status_floor = utc_floor

    def status_floor(self) -> datetime | None:
        """Latest Journal context-transition timestamp observed on this sync channel."""
        with self._lock:
            return self._status_floor

    @property
    def calibrated(self) -> bool:
        with self._lock:
            return self._calibrated

    def observe_live_write(
        self,
        event_timestamp: datetime,
        received_wall: datetime,
        *,
        mtime_lag_seconds: float | None,
    ) -> float:
        """Update the bounded clock offset when a file write is physically fresh on disk."""
        if mtime_lag_seconds is None or not math.isfinite(mtime_lag_seconds):
            return self.offset_seconds()
        if abs(mtime_lag_seconds) > self.max_mtime_lag_seconds:
            return self.offset_seconds()
        delta = (event_timestamp.astimezone(timezone.utc) - received_wall.astimezone(timezone.utc)).total_seconds()
        if not math.isfinite(delta) or abs(delta) > self.max_offset_seconds:
            return self.offset_seconds()
        with self._lock:
            if not self._calibrated:
                self._calibrated = True
                self._offset_seconds = 0.0 if abs(delta) <= self.deadband_seconds else delta
                self._pending_step_delta = None
                self._pending_step_count = 0
                return self._offset_seconds
            diff = abs(delta - self._offset_seconds)
            if diff <= 2.0:
                self._pending_step_delta = None
                self._pending_step_count = 0
                if abs(delta) <= self.deadband_seconds and abs(self._offset_seconds) <= self.deadband_seconds:
                    self._offset_seconds = 0.0
                else:
                    updated = 0.85 * self._offset_seconds + 0.15 * delta
                    self._offset_seconds = 0.0 if abs(updated) < 0.25 else updated
                return self._offset_seconds
            # Large step jump (e.g. mid-session Windows NTP resync): require consecutive
            # mtime-verified live writes agreeing within 2s before re-locking.
            if self._pending_step_delta is not None and abs(delta - self._pending_step_delta) <= 2.0:
                self._pending_step_count += 1
                self._pending_step_delta = 0.5 * (self._pending_step_delta + delta)
            else:
                self._pending_step_delta = delta
                self._pending_step_count = 1
            if self._pending_step_count >= self.recalibrate_confirmations:
                candidate = self._pending_step_delta
                self._offset_seconds = 0.0 if abs(candidate) <= self.deadband_seconds else candidate
                self._pending_step_delta = None
                self._pending_step_count = 0
            return self._offset_seconds


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp is missing")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise ValueError("timestamp must use UTC")
    return parsed.astimezone(timezone.utc)


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class _Diagnostics:
    def __init__(self) -> None:
        self._diagnostics: list[dict[str, Any]] = []
        self._reported: set[tuple[str, str, int]] = set()

    def _report(self, code: str, path: Path, detail: str = "") -> None:
        # The host merges diagnostics and samples by this reader-global
        # issuance cursor. A gap before a new sample must not invalidate that
        # new sample; a gap after it must not be moved in front of it.
        after_revision = self._revision
        key = code, str(path), after_revision
        if key not in self._reported:
            if len(self._diagnostics) >= _MAX_DIAGNOSTICS:
                dropped = self._diagnostics.pop(0)
                self._reported.discard((dropped["code"], dropped["path"], dropped["after_revision"]))
            self._reported.add(key)
            self._diagnostics.append({"code": code, "path": str(path), "detail": detail,
                                      "after_revision": after_revision})

    def drain_diagnostics(self) -> list[dict[str, Any]]:
        result, self._diagnostics = self._diagnostics, []
        self._reported.clear()
        return result


@dataclass(frozen=True)
class CompanionSnapshot:
    """Verified local snapshot from Frontier companion JSON files (Cargo, NavRoute, ModulesInfo, etc.)."""
    kind: str
    path: str
    timestamp: str
    read_completed_at: str
    digest: str
    payload: dict[str, Any]
    writer_process_verified: bool = False


class CompanionJsonReader(_Diagnostics):
    """Read-only snapshot reader for Frontier companion JSON files beside Status.json.

    Uses before/after fstat checks and canonical SHA-256 deduplication. Never
    modifies files and never treats missing/corrupt files as current values.
    """

    def __init__(self, path: str | Path, *, expected_event: str,
                 max_bytes: int = 8 * 1024 * 1024,
                 clock: Callable[[], datetime] | None = None):
        super().__init__()
        if not isinstance(expected_event, str) or not expected_event or max_bytes < 1:
            raise ValueError('invalid companion reader configuration')
        self.path = Path(path)
        self.expected_event = expected_event
        self.max_bytes = max_bytes
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._revision = 0
        self._last_digest: str | None = None
        self._latest: CompanionSnapshot | None = None
        self._last_stat: tuple[int, int, int, int] | None = None
        self._last_stat_safe: bool = False

    def latest(self) -> CompanionSnapshot | None:
        return self._latest

    def reset(self) -> None:
        self._last_digest = None
        self._latest = None
        self._last_stat = None
        self._last_stat_safe = False

    def poll_snapshot(self) -> CompanionSnapshot | None:
        for attempt in range(len(_SHARING_RETRY_DELAYS) + 1):
            try:
                if self._last_stat is not None and self._last_stat_safe:
                    named = self.path.stat()
                    if named.st_ino and (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns) == self._last_stat:
                        return None
                started_wall_ns = time.time_ns()
                with self.path.open('rb') as stream:
                    before = os.fstat(stream.fileno())
                    raw = stream.read(self.max_bytes + 1)
                    after = os.fstat(stream.fileno())
                    named = self.path.stat()
                if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
                    self._last_stat = None
                    self._last_stat_safe = False
                    self._report('companion_changed_during_read', self.path)
                    return None
                if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                        != (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns)):
                    self._last_stat = None
                    self._last_stat_safe = False
                    self._report('companion_replaced_during_read', self.path)
                    return None
                if len(raw) > self.max_bytes:
                    raise ValueError('companion snapshot exceeds byte limit')
                value = json.loads(raw.decode('utf-8-sig'))
                if not isinstance(value, dict) or value.get('event') != self.expected_event:
                    raise ValueError(f'expected companion event {self.expected_event}')
                _timestamp(value.get('timestamp'))
                encoded = _canonical(value)
                digest = hashlib.sha256(encoded.encode('utf-8')).hexdigest()
                stat_sig = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                stat_safe = (
                    bool(after.st_ino)
                    and started_wall_ns >= after.st_mtime_ns
                    and (started_wall_ns - after.st_mtime_ns) >= _STAT_FASTPATH_MIN_AGE_NS
                )
                if digest == self._last_digest:
                    self._last_stat = stat_sig
                    self._last_stat_safe = stat_safe
                    return None
                received = self.clock().astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
                snapshot = CompanionSnapshot(
                    kind=self.expected_event,
                    path=str(self.path.absolute()),
                    timestamp=value['timestamp'],
                    read_completed_at=received,
                    digest=digest,
                    payload=json.loads(encoded),
                )
                self._revision += 1
                self._last_digest = digest
                self._latest = snapshot
                self._last_stat = stat_sig
                self._last_stat_safe = stat_safe
                return snapshot
            except FileNotFoundError:
                self._last_stat = None
                self._last_stat_safe = False
                if self._latest is not None:
                    self._latest = None
                    self._last_digest = None
                    self._report('companion_missing', self.path)
                return None
            except (OSError, ValueError, UnicodeError, TypeError, OverflowError) as exc:
                if _is_retryable_sharing_error(exc) and attempt < len(_SHARING_RETRY_DELAYS):
                    time.sleep(_SHARING_RETRY_DELAYS[attempt])
                    continue
                self._last_stat = None
                self._last_stat_safe = False
                self._report('invalid_companion_snapshot', self.path, str(exc))
                return None
        return None
