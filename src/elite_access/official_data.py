"""Read Frontier's local files without writing them or replaying old history as live."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
import uuid

from .official_data_support import (
    CompanionJsonReader,
    CompanionSnapshot,
    OfficialClockSync,
    _Diagnostics,
    _SHARING_RETRY_DELAYS,
    _STAT_FASTPATH_MIN_AGE_NS,
    _canonical,
    _is_retryable_sharing_error,
    _timestamp,
    prune_missing_tails,
    scan_journal_entries,
)


_EMPTY_STATUS_RETRY_DELAYS: tuple[float, ...] = _SHARING_RETRY_DELAYS
_JOURNAL_CLOCK_SKIP_EVENTS = frozenset({'Fileheader', 'Shutdown'})
_JOURNAL_STATUS_FLOOR_EVENTS = frozenset({
    'LoadGame', 'Died', 'Resurrect', 'Embark', 'Disembark', 'Location', 'FSDJump',
})


@dataclass(frozen=True)
class OfficialOrigin:
    """Observed file bytes and host receipt; never a writer/world certificate.

    fstat identity and repeated local checks do not exclude file-ID reuse, ABA,
    or writes outside the checked prefix. All fields are immutable scalars.
    """
    source: str
    reader_run_id: str
    path: str
    device_id: str
    file_id: str
    identity_method: str
    continuity_epoch: int
    continuity_reason: str
    start_offset: int
    end_offset: int
    raw_sha256: str
    canonical_payload_sha256: str
    read_started_monotonic_ns: int
    read_completed_monotonic_ns: int
    read_completed_at: str
    revision: int
    writer_process_verified: bool = False

    def __post_init__(self):
        if (type(self.source) is not str or self.source not in {'journal', 'status'}
                or type(self.reader_run_id) is not str or not re.fullmatch('[0-9a-f]{32}', self.reader_run_id)
                or type(self.path) is not str or '\0' in self.path or not Path(self.path).is_absolute()
                or type(self.identity_method) is not str or self.identity_method not in {'os.fstat.st_dev_st_ino', 'native_ram_hub'}
                or type(self.continuity_reason) is not str or not self.continuity_reason
                or type(self.writer_process_verified) is not bool or self.writer_process_verified is not False):
            raise ValueError('official_origin_identity_invalid')
        for value in (self.device_id, self.file_id):
            if type(value) is not str or not re.fullmatch('0x[0-9a-f]+', value):
                raise ValueError('official_origin_file_identity_invalid')
        for value in (self.raw_sha256, self.canonical_payload_sha256):
            if type(value) is not str or not re.fullmatch('[0-9a-f]{64}', value):
                raise ValueError('official_origin_digest_invalid')
        for value in (self.continuity_epoch, self.revision):
            if type(value) is not int or value < 1:
                raise ValueError('official_origin_revision_invalid')
        for value in (self.start_offset, self.end_offset, self.read_started_monotonic_ns,
                      self.read_completed_monotonic_ns):
            if type(value) is not int or value < 0:
                raise ValueError('official_origin_range_invalid')
        if (self.start_offset >= self.end_offset
                or self.read_started_monotonic_ns > self.read_completed_monotonic_ns):
            raise ValueError('official_origin_range_invalid')
        if type(self.read_completed_at) is not str:
            raise ValueError('official_origin_receipt_invalid')
        _timestamp(self.read_completed_at)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass(frozen=True, init=False)
class OfficialSample:
    """Frozen origin and owned payload bytes; payload access returns a new dict."""
    origin: OfficialOrigin
    _payload_json: str = field(repr=False)

    def __init__(self, payload: dict[str, Any], origin: OfficialOrigin):
        if type(payload) is not dict or type(origin) is not OfficialOrigin:
            raise ValueError('official_sample_shape_invalid')
        encoded = _canonical(payload)
        if (json.loads(encoded) != payload
                or hashlib.sha256(encoded.encode('utf-8')).hexdigest() != origin.canonical_payload_sha256
                or not isinstance(payload.get('event'), str)
                or origin.source == 'status' and payload['event'] != 'Status'):
            raise ValueError('official_sample_payload_mismatch')
        _timestamp(payload.get('timestamp'))
        object.__setattr__(self, 'origin', origin)
        object.__setattr__(self, '_payload_json', encoded)

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self._payload_json)

    def to_dict(self) -> dict[str, Any]:
        return {'payload': self.payload, 'origin': self.origin.to_dict()}


class _OfficialReader(_Diagnostics):
    def __init__(self, clock, monotonic_ns):
        super().__init__()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic_ns = monotonic_ns or time.monotonic_ns
        self._reader_run_id = uuid.uuid4().hex
        self._revision = 0

    @property
    def reader_run_id(self):
        return self._reader_run_id

    def _received(self):
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('clock must return a timezone-aware datetime')
        return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')

    def _sample(self, source, path, identity, epoch, reason, start, raw, value, started, completed, received):
        revision = self._revision + 1
        origin = OfficialOrigin(source, self.reader_run_id, str(path.absolute()), hex(identity[0]),
            hex(identity[1]), 'os.fstat.st_dev_st_ino', epoch, reason, start, start + len(raw),
            hashlib.sha256(raw).hexdigest(), hashlib.sha256(_canonical(value).encode('utf-8')).hexdigest(),
            started, completed, received, revision)
        sample = OfficialSample(value, origin)
        self._revision = revision
        return sample

    def poll(self) -> list[dict[str, Any]]:
        """Compatibility view: consumes the same cursor as poll_samples()."""
        return [sample.payload for sample in self.poll_samples()]


@dataclass
class _Tail:
    identity: tuple[int, int]
    offset: int
    pending: bytes = b""
    discard_prefix: bool = False
    anchor: bytes = b""
    epoch: int = 1
    reason: str = 'new_file'
    missing: bool = False
    pending_started_ns: int | None = None
    published: bool = False
    last_stat: tuple[int, int, int, int] | None = None
    last_stat_safe: bool = False


class JournalTailer(_OfficialReader):
    """Poll all active journal files, including a previous file still being appended."""

    def __init__(self, directory: str | Path, *, skip_existing: bool = True,
                 max_read_bytes: int = 8 * 1024 * 1024,
                 max_line_bytes: int = 4 * 1024 * 1024,
                 max_age_seconds: float | None = 120.0,
                 future_tolerance_seconds: float = 5.0,
                 clock: Callable[[], datetime] | None = None,
                 monotonic_ns: Callable[[], int] | None = None,
                 clock_sync: OfficialClockSync | None = None):
        super().__init__(clock, monotonic_ns)
        if max_read_bytes < 1 or max_line_bytes < 1 or (max_age_seconds is not None and max_age_seconds <= 0) or future_tolerance_seconds < 0:
            raise ValueError("Read limits must be positive")
        self.directory = Path(directory)
        self.max_read_bytes, self.max_line_bytes = max_read_bytes, max_line_bytes
        self.max_age_seconds, self.future_tolerance_seconds = max_age_seconds, future_tolerance_seconds
        self._clock_sync = clock_sync
        self._tails: dict[Path, _Tail] = {}
        self._baseline_pending = bool(skip_existing) and not self._baseline(self._paths())

    def set_clock_sync(self, clock_sync: OfficialClockSync | None) -> None:
        self._clock_sync = clock_sync

    def _calibrate_clock_from_tail(self, lines: list[bytes], mtime_lag_ns: int) -> None:
        """Calibrate the shared clock offset from the final complete record of a read.

        Only that record was written at ``stat.st_mtime_ns``; earlier lines in the same
        batch may be seconds older and would otherwise lock a wrong (stale) offset.
        """
        clock_sync = self._clock_sync
        if clock_sync is None:
            return
        for line in reversed(lines):
            if not line.strip():
                continue
            if len(line) > self.max_line_bytes:
                return
            try:
                event = json.loads(line.decode("utf-8-sig"))
                if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                    return
                if event["event"] in _JOURNAL_CLOCK_SKIP_EVENTS:
                    return
                stamp = _timestamp(event.get("timestamp"))
            except (ValueError, TypeError, UnicodeError, OverflowError):
                return
            now = self.clock()
            if now.tzinfo is None:
                raise ValueError("clock must return a timezone-aware datetime")
            clock_sync.observe_live_write(
                stamp, now.astimezone(timezone.utc), mtime_lag_seconds=mtime_lag_ns / 1_000_000_000.0,
            )
            return

    def _baseline(self, paths):
        if paths is None:
            return False
        for path in paths:
            try:
                started_wall_ns = time.time_ns()
                with path.open("rb") as stream:
                    stat = os.fstat(stream.fileno())
                    offset = stream.seek(0, 2)
                    stream.seek(max(0, offset - 64))
                    anchor = stream.read()
                stat_sig = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                stat_safe = (
                    offset == stat.st_size
                    and bool(stat.st_ino)
                    and started_wall_ns >= stat.st_mtime_ns
                    and (started_wall_ns - stat.st_mtime_ns) >= _STAT_FASTPATH_MIN_AGE_NS
                )
                self._tails[path] = _Tail((stat.st_dev, stat.st_ino), offset,
                                         discard_prefix=bool(anchor and not anchor.endswith(b"\n")),
                                         anchor=anchor, reason='baseline_skipped',
                                         last_stat=stat_sig, last_stat_safe=stat_safe)
            except OSError as exc:
                # Remember a baseline path even when it cannot currently be read.
                self._report("initial_read_failed", path, str(exc))
                self._tails[path] = _Tail((-1, -1), -1, reason='initial_read_failed')
        return True

    def _paths(self) -> list[Path] | None:
        try:
            return scan_journal_entries(self.directory)
        except FileNotFoundError:
            return []
        except OSError as exc:
            self._report("directory_read_failed", self.directory, str(exc))
            return None

    @staticmethod
    def _gap(tail, reason, *, discard_pending=False):
        tail.epoch += 1
        tail.reason = reason
        tail.last_stat = None
        tail.last_stat_safe = False
        if discard_pending and tail.pending:
            tail.pending = b''
            tail.pending_started_ns = None
            tail.discard_prefix = True

    def _set_tail(self, path, previous, replacement):
        if previous is not None and previous.identity == replacement.identity:
            for alias, known in self._tails.items():
                if known is previous:
                    self._tails[alias] = replacement
        self._tails[path] = replacement
        return replacement

    def _mark_missing(self, path, tail, active, *, report=True):
        if tail.missing:
            return
        for alias, known in self._tails.items():
            if alias == path or alias not in active or known is not tail:
                continue
            try:
                stat = alias.stat()
            except OSError:
                continue
            if (stat.st_dev, stat.st_ino) == tail.identity:
                return
        if report and tail.published:
            self._report('journal_missing', path)
        self._gap(tail, 'read_gap', discard_pending=True)
        tail.missing = True

    def poll_samples(self, *, idle_checkpoint: Callable[[], None] | None = None) -> list[OfficialSample]:
        result = []
        paths = self._paths()
        if self._baseline_pending:
            self._baseline_pending = not self._baseline(paths)
            return result
        active = set(paths or ())
        for path, tail in self._tails.items():
            if path not in active:
                self._mark_missing(path, tail, active, report=paths is not None)
        if paths is not None:
            prune_missing_tails(self._tails, active)
        seen = {}
        fields = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
        for path in paths or ():
            if idle_checkpoint is not None and not result and not self._diagnostics:
                # A caller may service other work between files. Give any
                # official samples or diagnostics already collected priority.
                idle_checkpoint()
            try:
                cached_tail = self._tails.get(path)
                if (cached_tail is not None and cached_tail.last_stat is not None
                        and cached_tail.last_stat_safe and not cached_tail.missing
                        and cached_tail.offset >= 0 and not cached_tail.pending):
                    named = path.stat()
                    if (fields(named) == cached_tail.last_stat
                            and named.st_size == cached_tail.offset and named.st_ino):
                        identity = (named.st_dev, named.st_ino)
                        if identity in seen:
                            self._report('journal_alias_duplicate', path)
                            physical = self._tails.get(seen[identity])
                            if physical is not None and physical.identity == identity:
                                if cached_tail.identity != identity:
                                    self._mark_missing(path, cached_tail, active)
                                self._tails[path] = physical
                        else:
                            seen[identity] = path
                        continue
                started = self._monotonic_ns()
                started_wall_ns = time.time_ns()
                with path.open("rb") as stream:
                    stat = os.fstat(stream.fileno())
                    identity = stat.st_dev, stat.st_ino
                    if not stat.st_ino:
                        raise OSError('file identity is unavailable')
                    tail = self._tails.get(path)
                    if identity in seen:
                        self._report('journal_alias_duplicate', path)
                        physical = self._tails.get(seen[identity])
                        if physical is not None and physical.identity == identity:
                            if tail is not None and tail.identity != identity:
                                self._mark_missing(path, tail, active)
                            self._tails[path] = physical
                        continue
                    seen[identity] = path
                    if tail is None or tail.identity != identity:
                        # A second pathname for the same observed physical file
                        # shares its consumed cursor even when it replaced a
                        # previously tracked pathname; never replay that prefix.
                        physical = next((known for known in self._tails.values() if known.identity == identity), None)
                        if physical is not None:
                            if tail is not None:
                                self._mark_missing(path, tail, active)
                                self._gap(physical, 'alias_replaced', discard_pending=True)
                            tail = self._tails[path] = physical
                        elif tail is None:
                            tail = self._tails[path] = _Tail(identity, 0)
                    if tail.missing:
                        tail.missing = False
                        # Preserve the consumed cursor if this is the same file.
                        # The anchor below still must match; absence is a gap,
                        # not permission to replay the old prefix as live.
                    if tail.offset == -1:
                        offset = stream.seek(0, 2)
                        stream.seek(max(0, offset - 64))
                        anchor = stream.read()
                        stat_sig = fields(stat)
                        stat_safe = (
                            offset == stat.st_size
                            and started_wall_ns >= stat.st_mtime_ns
                            and (started_wall_ns - stat.st_mtime_ns) >= _STAT_FASTPATH_MIN_AGE_NS
                        )
                        self._set_tail(path, tail, _Tail(identity, offset,
                            discard_prefix=bool(anchor and not anchor.endswith(b"\n")), anchor=anchor,
                            epoch=tail.epoch + 1, reason='baseline_recovered',
                            last_stat=stat_sig, last_stat_safe=stat_safe))
                        continue
                    elif tail.identity != identity or stat.st_size < tail.offset:
                        self._report("journal_rotated", path)
                        reason = ('read_gap' if tail.identity == (-1, -1)
                                  else 'replaced' if tail.identity != identity else 'truncated')
                        tail = self._set_tail(path, tail, _Tail(identity, 0, epoch=tail.epoch + 1, reason=reason))
                    elif tail.anchor:
                        stream.seek(tail.offset - len(tail.anchor))
                        if stream.read(len(tail.anchor)) != tail.anchor:
                            self._report("journal_rewritten", path)
                            tail = self._set_tail(path, tail, _Tail(identity, 0, epoch=tail.epoch + 1, reason='rewritten'))
                    stream.seek(tail.offset)
                    new = stream.read(self.max_read_bytes)
                    after = os.fstat(stream.fileno())
                    named = path.stat()
                    # A raced append is retried rather than described as an
                    # uninterrupted sample. No provisional bytes escape.
                    if fields(stat) != fields(after) or fields(after) != fields(named):
                        self._report('journal_changed_during_read', path)
                        self._gap(tail, 'read_gap', discard_pending=True)
                        continue
                    end = tail.offset + len(new)
                    anchor = tail.anchor
                    if new:
                        stream.seek(max(0, end - 64))
                        anchor = stream.read(min(64, end))
                        if (anchor != (tail.anchor + new)[-min(64, end):]
                                or fields(stat) != fields(os.fstat(stream.fileno()))
                                or fields(stat) != fields(path.stat())):
                            self._report('journal_changed_during_read', path)
                            self._gap(tail, 'read_gap', discard_pending=True)
                            continue
                    completed, received = self._monotonic_ns(), self._received()
                    start = tail.offset - len(tail.pending)
                    first_started = tail.pending_started_ns if tail.pending else started
                    data = tail.pending + new
                    tail.offset, tail.anchor = end, anchor
                    tail.pending = b""
                    stat_sig = fields(stat)
                    stat_safe = (
                        end == stat.st_size
                        and started_wall_ns >= stat.st_mtime_ns
                        and (started_wall_ns - stat.st_mtime_ns) >= _STAT_FASTPATH_MIN_AGE_NS
                    )
                    if tail.discard_prefix:
                        discard_end = data.find(b"\n")
                        if discard_end == -1:
                            tail.last_stat = stat_sig
                            tail.last_stat_safe = stat_safe
                            continue
                        start += discard_end + 1
                        data, tail.discard_prefix = data[discard_end + 1:], False
                        first_started = started
                        self._gap(tail, 'partial_discard')
                    lines = data.split(b"\n")
                    tail.pending = lines.pop()
                    if (self._clock_sync is not None and self.max_age_seconds is not None
                            and end == stat.st_size and not tail.pending):
                        # Only the final complete record in this read was written at
                        # stat.st_mtime_ns; earlier lines in a multi-line batch can be older
                        # and must never calibrate the clock offset.
                        self._calibrate_clock_from_tail(lines, started_wall_ns - stat.st_mtime_ns)
                    for line in lines:
                        line_start = start
                        line_started = first_started
                        first_started = started
                        raw = line + b'\n'
                        start += len(raw)
                        if not line.strip():
                            self._gap(tail, 'blank_line')
                            continue
                        if len(line) > self.max_line_bytes:
                            self._report("journal_line_too_large", path)
                            self._gap(tail, 'overlong_record')
                            continue
                        try:
                            event = json.loads(line.decode("utf-8-sig"))
                            if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                                raise ValueError("Journal event must be an object with an event name")
                            stamp = _timestamp(event.get("timestamp"))
                            json.dumps(event, allow_nan=False)
                        except (ValueError, TypeError, UnicodeError, OverflowError) as exc:
                            self._report("invalid_journal_record", path, str(exc))
                            self._gap(tail, 'invalid_record')
                            continue
                        if self.max_age_seconds is not None:
                            now = self.clock()
                            if now.tzinfo is None:
                                raise ValueError("clock must return a timezone-aware datetime")
                            now_utc = now.astimezone(timezone.utc)
                            offset_s = 0.0
                            if self._clock_sync is not None:
                                offset_s = self._clock_sync.offset_seconds()
                            age = ((now_utc + timedelta(seconds=offset_s)) - stamp).total_seconds()
                            if age > self.max_age_seconds or age < -self.future_tolerance_seconds:
                                self._report("stale_journal_record" if age > 0 else "future_journal_record", path,
                                             f"age_seconds={age:.3f}")
                                self._gap(tail, 'stale_record' if age > 0 else 'future_record')
                                continue
                        result.append(self._sample('journal', path, identity, tail.epoch, tail.reason,
                            line_start, raw, event, line_started, completed, received))
                        if self._clock_sync is not None:
                            ev_name = event.get('event')
                            if (
                                ev_name in _JOURNAL_STATUS_FLOOR_EVENTS
                                or (ev_name == 'StartJump' and event.get('JumpType') == 'Hyperspace')
                            ):
                                self._clock_sync.observe_status_floor(stamp)
                        tail.published = True
                    tail.pending_started_ns = first_started if tail.pending else None
                    if len(tail.pending) > self.max_line_bytes:
                        self._report("journal_line_too_large", path)
                        self._gap(tail, 'overlong_partial', discard_pending=True)
                    tail.last_stat = stat_sig
                    tail.last_stat_safe = stat_safe and not tail.pending
            except OSError as exc:
                self._report("journal_read_failed", path, str(exc))
                if path in self._tails:
                    self._gap(self._tails[path], 'read_gap', discard_pending=True)
                else:
                    # Newly discovered but unreadable: preserve that observed
                    # gap instead of later describing an uninterrupted new file.
                    self._tails[path] = _Tail((-1, -1), 0, epoch=2, reason='read_gap')
        return result


class StatusReader(_OfficialReader):
    """Read complete fresh snapshots; incomplete writes are retried on the next poll."""

    def __init__(self, path: str | Path, *, skip_existing: bool = True,
                 max_age_seconds: float = 15.0, future_tolerance_seconds: float = 5.0,
                 max_bytes: int = 4 * 1024 * 1024,
                 clock: Callable[[], datetime] | None = None,
                 monotonic_ns: Callable[[], int] | None = None,
                 clock_sync: OfficialClockSync | None = None):
        super().__init__(clock, monotonic_ns)
        if max_age_seconds <= 0 or future_tolerance_seconds < 0 or max_bytes < 1:
            raise ValueError("Invalid status reader limits")
        self.path = Path(path)
        self.max_age_seconds = max_age_seconds
        self.future_tolerance_seconds = future_tolerance_seconds
        self.max_bytes = max_bytes
        self._clock_sync = clock_sync
        self._last_digest: str | None = None
        self._last_timestamp: datetime | None = None
        self._continuity_epoch = 1
        self._continuity_reason = 'new_reader'
        self._last_identity = None
        self._gap_active = False
        self._last_stat: tuple[int, int, int, int] | None = None
        self._last_stat_safe: bool = False
        self._last_read_stat: tuple[tuple[int, int, int, int] | None, bool] = (None, False)
        self._last_read_mtime_lag_s: float | None = None
        self._baseline_stamp: datetime | None = None
        self._baseline_now_utc: datetime | None = None
        self._baseline_mtime_lag_s: float | None = None
        self._native_status_provider: Callable[[], tuple[dict[str, Any], int] | None] | None = None
        self._last_native_semantic_key: tuple | None = None
        self._last_native_timestamp: datetime | None = None
        self._last_disk_timestamp: datetime | None = None
        self._last_disk_meta_timestamp: datetime | None = None
        self._last_disk_destination: dict[str, Any] | None = None
        self._last_disk_body_name: str | None = None
        self._last_disk_oxygen: float | None = None
        self._last_disk_health: float | None = None
        self._last_dest_stat: tuple[int, int, int, int] | None = None
        self._last_dest_stat_safe: bool = False
        self._local_status_floor: datetime | None = None
        self._disk_timestamp_advanced: bool = False
        self._last_emitted_ns: int = 0
        if skip_existing:
            try:
                captured = self._read_snapshot()
                if captured is not None:
                    value, _raw, identity, _started, _completed, _received = captured
                    self._last_identity = identity
                    self._continuity_reason = 'baseline_skipped'
                    self._last_digest = self._digest(value)
                    self._last_stat, self._last_stat_safe = self._last_read_stat
                    stamp = _timestamp(value.get("timestamp"))
                    now_utc = self.clock().astimezone(timezone.utc)
                    self._baseline_stamp = stamp
                    self._baseline_now_utc = now_utc
                    self._baseline_mtime_lag_s = self._last_read_mtime_lag_s
                    offset_s = 0.0
                    if self._clock_sync is not None:
                        offset_s = self._clock_sync.observe_live_write(
                            stamp, now_utc, mtime_lag_seconds=self._last_read_mtime_lag_s,
                        )
                    if (stamp - (now_utc + timedelta(seconds=offset_s))).total_seconds() <= self.future_tolerance_seconds:
                        self._last_timestamp = stamp
            except (OSError, ValueError, UnicodeError, TypeError) as exc:
                self._report("initial_status_unreadable", self.path, str(exc))
                self._gap('invalid_snapshot')

    def set_clock_sync(self, clock_sync: OfficialClockSync | None) -> None:
        self._clock_sync = clock_sync
        if clock_sync is not None and self._baseline_stamp is not None and self._baseline_now_utc is not None:
            offset_s = clock_sync.observe_live_write(
                self._baseline_stamp,
                self._baseline_now_utc,
                mtime_lag_seconds=self._baseline_mtime_lag_s,
            )
            if (self._last_timestamp is None
                    and (self._baseline_stamp - (self._baseline_now_utc + timedelta(seconds=offset_s))).total_seconds() <= self.future_tolerance_seconds):
                self._last_timestamp = self._baseline_stamp

    def set_native_status_provider(
        self,
        provider: Callable[[], tuple[dict[str, Any], int] | None] | None,
    ) -> None:
        """Bind an optional direct-memory StatusManager reader (falls back to Status.json on None)."""
        self._native_status_provider = provider
        self._last_native_semantic_key = None
        self._disk_timestamp_advanced = False

    def invalidate_native_cache(self) -> None:
        """Clear native semantic deduplication so the next poll re-emits a fresh Status snapshot."""
        self._last_native_semantic_key = None

    def observe_status_floor(self, floor: datetime) -> None:
        """Record a Journal context-transition floor so same-second Status snapshots never stall."""
        utc_floor = floor.astimezone(timezone.utc)
        if self._local_status_floor is None or utc_floor > self._local_status_floor:
            self._local_status_floor = utc_floor
        if self._last_native_timestamp is not None and self._last_native_timestamp <= utc_floor:
            self._last_native_semantic_key = None

    def _refresh_disk_destination_best_effort(self) -> None:
        try:
            started_wall_ns = time.time_ns()
            named = self.path.stat()
        except OSError:
            return
        sig = (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns)
        if self._last_dest_stat == sig and self._last_dest_stat_safe and named.st_ino:
            return
        try:
            raw = self.path.read_bytes()
            if not raw or len(raw) > self.max_bytes:
                return
            parsed = json.loads(raw.decode('utf-8-sig'))
            if isinstance(parsed, dict) and parsed.get('event') == 'Status':
                dest = parsed.get('Destination')
                self._last_disk_destination = dest if isinstance(dest, dict) else None
                body = parsed.get('BodyName')
                self._last_disk_body_name = body.strip() if isinstance(body, str) and body.strip() else None
                oxy = parsed.get('Oxygen')
                self._last_disk_oxygen = (
                    float(oxy)
                    if isinstance(oxy, (int, float)) and not isinstance(oxy, bool)
                    and math.isfinite(oxy) and 0.0 <= float(oxy) <= 1.0
                    else None
                )
                hlth = parsed.get('Health')
                self._last_disk_health = (
                    float(hlth)
                    if isinstance(hlth, (int, float)) and not isinstance(hlth, bool)
                    and math.isfinite(hlth) and 0.0 <= float(hlth) <= 1.0
                    else None
                )
                self._last_dest_stat = sig
                self._last_dest_stat_safe = (
                    bool(named.st_ino)
                    and started_wall_ns >= named.st_mtime_ns
                    and (started_wall_ns - named.st_mtime_ns) >= _STAT_FASTPATH_MIN_AGE_NS
                )
                if isinstance(parsed.get('timestamp'), str):
                    try:
                        stamp = _timestamp(parsed['timestamp'])
                        if self._last_disk_meta_timestamp is None or stamp > self._last_disk_meta_timestamp:
                            if self._last_native_timestamp is not None and stamp > self._last_native_timestamp:
                                self._disk_timestamp_advanced = True
                            self._last_disk_meta_timestamp = stamp
                        if self._clock_sync is not None:
                            now_utc = self.clock().astimezone(timezone.utc)
                            mtime_lag = (started_wall_ns - named.st_mtime_ns) / 1_000_000_000.0
                            self._clock_sync.observe_live_write(stamp, now_utc, mtime_lag_seconds=mtime_lag)
                    except Exception:
                        pass
        except Exception:
            pass

    @staticmethod
    def _native_semantic_key(value: dict[str, Any]) -> tuple:
        def _opt_round(raw_v: Any, digits: int) -> float | None:
            if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool):
                try:
                    f = float(raw_v)
                    return round(f, digits) if f == f else None
                except (ValueError, OverflowError):
                    return None
            return None

        fuel = value.get('Fuel') if isinstance(value.get('Fuel'), dict) else {}
        dest = value.get('Destination')
        dest_key = (
            (dest.get('System'), dest.get('Body'), dest.get('Name'))
            if isinstance(dest, dict) else None
        )
        return (
            value.get('Flags'),
            value.get('Flags2'),
            tuple(value.get('Pips') or ()),
            value.get('FireGroup'),
            value.get('GuiFocus'),
            _opt_round(fuel.get('FuelMain'), 3),
            _opt_round(fuel.get('FuelReservoir'), 3),
            _opt_round(value.get('Cargo'), 3),
            value.get('LegalState'),
            value.get('Balance'),
            _opt_round(value.get('Oxygen'), 3),
            _opt_round(value.get('Health'), 3),
            value.get('BodyName'),
            _opt_round(value.get('Latitude'), 4),
            _opt_round(value.get('Longitude'), 4),
            value.get('Heading'),
            value.get('Altitude'),
            dest_key,
        )

    def _poll_native_sample(self) -> list[OfficialSample] | None:
        provider = self._native_status_provider
        if not callable(provider):
            return None
        try:
            res = provider()
        except Exception:
            return None
        if res is None:
            return None
        status_dict, observed_ns = res
        if not isinstance(status_dict, dict) or status_dict.get('event') != 'Status':
            return None
        self._refresh_disk_destination_best_effort()
        merged = dict(status_dict)
        if 'Destination' not in merged and self._last_disk_destination is not None:
            merged['Destination'] = self._last_disk_destination
        if 'BodyName' not in merged and self._last_disk_body_name is not None:
            merged['BodyName'] = self._last_disk_body_name
        flags2_val = merged.get('Flags2')
        if type(flags2_val) is int and bool(flags2_val & 1):
            if 'Oxygen' not in merged and self._last_disk_oxygen is not None:
                merged['Oxygen'] = self._last_disk_oxygen
            if 'Health' not in merged and self._last_disk_health is not None:
                merged['Health'] = self._last_disk_health
        now = self.clock()
        if now.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        now_utc = now.astimezone(timezone.utc)
        offset_s = float(self._clock_sync.offset_seconds()) if self._clock_sync is not None else 0.0
        stamp_sec = (now_utc + timedelta(seconds=offset_s)).replace(microsecond=0)
        if self._last_timestamp is not None and stamp_sec < self._last_timestamp:
            stamp_sec = self._last_timestamp
        floor = self._local_status_floor
        if self._clock_sync is not None:
            sync_floor = self._clock_sync.status_floor()
            if sync_floor is not None and (floor is None or sync_floor > floor):
                floor = sync_floor
        if floor is not None and stamp_sec <= floor:
            return []
        sem_key = self._native_semantic_key(merged)
        floor_unacked = (
            floor is not None
            and (self._last_native_timestamp is None or self._last_native_timestamp <= floor)
        )
        disk_advanced = (
            self._disk_timestamp_advanced
            and self._last_native_timestamp is not None
            and stamp_sec > self._last_native_timestamp
        )
        if sem_key == self._last_native_semantic_key and not floor_unacked and not disk_advanced:
            return []
        merged['timestamp'] = stamp_sec.strftime('%Y-%m-%dT%H:%M:%SZ')
        raw = json.dumps(merged, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')
        digest = self._digest(merged)
        ns = int(observed_ns) if isinstance(observed_ns, int) and observed_ns > 0 else self._monotonic_ns()
        if ns <= self._last_emitted_ns:
            ns = self._last_emitted_ns + 1
        sample = self._sample(
            'status',
            self.path,
            self._last_identity or (0, 0),
            self._continuity_epoch,
            'native_status_memory',
            0,
            raw,
            merged,
            ns,
            ns,
            now_utc.isoformat(),
        )
        self._gap_active = False
        self._last_native_semantic_key = sem_key
        self._last_digest = digest
        self._last_timestamp = stamp_sec
        self._last_native_timestamp = stamp_sec
        self._disk_timestamp_advanced = False
        self._last_emitted_ns = ns
        return [sample]

    @staticmethod
    def _digest(value: dict[str, Any]) -> str:
        encoded = _canonical(value).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()

    def _gap(self, reason):
        if not self._gap_active:
            self._continuity_epoch += 1
            self._continuity_reason = reason
        self._gap_active = True
        self._last_stat = None
        self._last_stat_safe = False

    def _read_snapshot(self):
        self._last_read_stat = (None, False)
        self._last_read_mtime_lag_s = None
        for attempt in range(len(_EMPTY_STATUS_RETRY_DELAYS) + 1):
            try:
                started = self._monotonic_ns()
                started_wall_ns = time.time_ns()
                with self.path.open("rb") as stream:
                    before = os.fstat(stream.fileno())
                    raw = stream.read(self.max_bytes + 1)
                    after = os.fstat(stream.fileno())
                    named = self.path.stat()
                changed = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                replaced = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns)
                # Elite Dangerous truncates Status.json in place before writing the new
                # snapshot; under Defender/NTFS I/O load the empty window can last 10-40ms.
                # Retry with bounded backoff on an empty read so normal live rewrites don't
                # emit bogus invalid_status_snapshot gaps (raced fstat reads stay reported).
                if len(raw) == 0 and not changed and not replaced and attempt < len(_EMPTY_STATUS_RETRY_DELAYS):
                    time.sleep(_EMPTY_STATUS_RETRY_DELAYS[attempt])
                    continue
                if changed:
                    self._report("status_changed_during_read", self.path)
                    self._gap('read_gap')
                    return None
                if replaced:
                    self._report("status_replaced_during_read", self.path)
                    self._gap('read_gap')
                    return None
                if not after.st_ino:
                    raise OSError('file identity is unavailable')
                completed, received = self._monotonic_ns(), self._received()
                if len(raw) > self.max_bytes:
                    raise ValueError("Status snapshot exceeds byte limit")
                value = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(value, dict) or value.get("event") != "Status":
                    raise ValueError("Expected a Status object")
                _timestamp(value.get("timestamp"))
                json.dumps(value, allow_nan=False)
                stat_sig = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                stat_safe = (
                    bool(after.st_ino)
                    and started_wall_ns >= after.st_mtime_ns
                    and (started_wall_ns - after.st_mtime_ns) >= _STAT_FASTPATH_MIN_AGE_NS
                )
                self._last_read_stat = (stat_sig, stat_safe)
                self._last_read_mtime_lag_s = (started_wall_ns - after.st_mtime_ns) / 1_000_000_000.0
                return value, raw, (after.st_dev, after.st_ino), started, completed, received
            except FileNotFoundError:
                if self._revision and not self._gap_active:
                    self._report('status_missing', self.path)
                self._gap('read_gap')
                return None
            except OSError as exc:
                if _is_retryable_sharing_error(exc) and attempt < len(_EMPTY_STATUS_RETRY_DELAYS):
                    time.sleep(_EMPTY_STATUS_RETRY_DELAYS[attempt])
                    continue
                raise
        return None

    def _read(self) -> dict[str, Any] | None:
        """Legacy private snapshot view; it does not advance the digest cursor."""
        captured = self._read_snapshot()
        return captured[0] if captured is not None else None

    def poll_samples(self) -> list[OfficialSample]:
        try:
            try:
                native_samples = self._poll_native_sample()
            except (ValueError, TypeError, OverflowError, OSError):
                native_samples = None
            if native_samples is not None:
                return native_samples
            if self._last_stat is not None and self._last_stat_safe and not self._gap_active:
                try:
                    named = self.path.stat()
                except FileNotFoundError:
                    if self._revision and not self._gap_active:
                        self._report('status_missing', self.path)
                    self._gap('read_gap')
                    return []
                if ((named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns) == self._last_stat
                        and named.st_ino):
                    return []
            captured = self._read_snapshot()
            if captured is None:
                return []
            value, raw, identity, started, completed, received = captured
            replaced = self._last_identity is not None and self._last_identity != identity
            if replaced:
                self._continuity_epoch += 1
                self._continuity_reason = 'replaced'
            self._last_identity = identity
            digest = self._digest(value)
            if digest == self._last_digest:
                self._gap_active = False
                if replaced and self._revision:
                    self._report('status_replaced_without_new_snapshot', self.path)
                    self._last_stat = None
                    self._last_stat_safe = False
                else:
                    self._last_stat, self._last_stat_safe = self._last_read_stat
                return []
            stamp = _timestamp(value["timestamp"])
            now = self.clock()
            if now.tzinfo is None:
                raise ValueError("clock must return a timezone-aware datetime")
            now_utc = now.astimezone(timezone.utc)
            offset_s = 0.0
            if self._clock_sync is not None:
                offset_s = self._clock_sync.observe_live_write(
                    stamp, now_utc, mtime_lag_seconds=self._last_read_mtime_lag_s,
                )
            age = ((now_utc + timedelta(seconds=offset_s)) - stamp).total_seconds()
            if age > self.max_age_seconds:
                if not self._gap_active:
                    self._report("stale_status", self.path, f"age_seconds={age:.3f}")
                self._gap('stale_snapshot')
                return []
            if age < -self.future_tolerance_seconds:
                self._report("future_status", self.path, f"age_seconds={age:.3f}")
                self._gap('future_snapshot')
                return []
            if self._last_timestamp is not None and stamp < self._last_timestamp:
                if (
                    self._last_native_timestamp is not None
                    and (self._last_disk_timestamp is None or stamp >= self._last_disk_timestamp)
                ):
                    # Disk Status.json simply lags behind a newer direct-memory RAM sample;
                    # do not misclassify an unchanged older file as a timestamp regression.
                    self._gap_active = False
                    self._last_disk_timestamp = stamp
                    self._last_stat, self._last_stat_safe = self._last_read_stat
                    return []
                self._report("status_timestamp_regressed", self.path)
                self._gap('timestamp_regressed')
                return []
            self._gap_active = False
            if (
                self._last_native_timestamp is not None
                and started <= completed
                and completed <= self._last_emitted_ns
            ):
                shift = self._last_emitted_ns + 1 - completed
                started += shift
                completed += shift
            sample = self._sample('status', self.path, identity, self._continuity_epoch,
                self._continuity_reason, 0, raw, value, started, completed, received)
            self._last_digest, self._last_timestamp = digest, stamp
            self._last_disk_timestamp = stamp
            self._last_emitted_ns = completed
            self._last_stat, self._last_stat_safe = self._last_read_stat
            return [sample]
        except (OSError, ValueError, UnicodeError, TypeError, OverflowError) as exc:
            self._report("invalid_status_snapshot", self.path, str(exc))
            self._gap('invalid_snapshot')
            return []
