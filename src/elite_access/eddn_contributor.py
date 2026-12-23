"""Opt-in, anonymized EDDN (Elite Dangerous Data Network) contributor.

Strictly disabled by default (``enabled=False``). When enabled by the player,
this module observes official Elite Dangerous Journal events and adjacent
station files (``Market.json``, ``Outfitting.json``, ``Shipyard.json``), scrubs
personal / Commander-specific / localized fields via :mod:`eddn_schemas`, and
uploads gzip-compressed JSON payloads asynchronously in a background daemon
thread so speech and flight latency are never affected.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import queue
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

from elite_access.eddn_schemas import (
    ALLOWED_JOURNAL_EVENTS,
    DISALLOWED_FACTION_KEYS,
    DISALLOWED_JOURNAL_KEYS,
    EDDN_GATEWAY_URL,
    EDDN_SOFTWARE_NAME,
    EDDN_SOFTWARE_VERSION,
    SCHEMA_COMMODITY_V3,
    SCHEMA_JOURNAL_V1,
    SCHEMA_OUTFITTING_V2,
    SCHEMA_SHIPYARD_V2,
    anonymize_uploader_id,
    is_finite_star_pos,
    is_live_game_version,
    normalize_commodity_name,
    sanitize_commodity_message,
    sanitize_journal_message,
    sanitize_outfitting_message,
    sanitize_shipyard_message,
)

__all__ = [
    'ALLOWED_JOURNAL_EVENTS',
    'DISALLOWED_FACTION_KEYS',
    'DISALLOWED_JOURNAL_KEYS',
    'EDDN_GATEWAY_URL',
    'EDDN_SOFTWARE_NAME',
    'EDDN_SOFTWARE_VERSION',
    'EddnContributor',
    'SCHEMA_COMMODITY_V3',
    'SCHEMA_JOURNAL_V1',
    'SCHEMA_OUTFITTING_V2',
    'SCHEMA_SHIPYARD_V2',
    'UploadTransport',
    'anonymize_uploader_id',
    'is_live_game_version',
    'normalize_commodity_name',
]

_MAX_ADJACENT_JSON_BYTES = 4 * 1024 * 1024
_MAX_QUEUE_SIZE = 64
_MAX_DEDUP_CACHE = 128
_MAX_SEED_WALKBACK_FILES = 3
_UPLOAD_TIMEOUT_S = 10.0
_BACKOFF_BASE_S = 30.0
_BACKOFF_MAX_S = 300.0
_AUTHORITATIVE_SYSTEM_EVENTS: frozenset[str] = frozenset({
    'Location',
    'FSDJump',
    'CarrierJump',
})
_ALLOWED_GAME_MODES: frozenset[str] = frozenset({
    'Open',
    'Solo',
    'Group',
})

UploadTransport = Callable[[str, bytes, dict[str, str], float], int]


def _read_journal_events(path: Path) -> tuple[list[dict[str, Any]], int, bool]:
    events: list[dict[str, Any]] = []
    part = 1
    seen_fileheader = False
    has_load_game = False
    with path.open('r', encoding='utf-8-sig', errors='replace') as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            events.append(obj)
            ev_name = obj.get('event')
            if ev_name == 'Fileheader' and not seen_fileheader:
                seen_fileheader = True
                raw_part = obj.get('part')
                if isinstance(raw_part, int) and not isinstance(raw_part, bool) and raw_part >= 1:
                    part = raw_part
            elif ev_name == 'LoadGame':
                has_load_game = True
    return events, part, has_load_game


def _read_bounded_json(path: Path) -> dict[str, Any] | None:
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > _MAX_ADJACENT_JSON_BYTES:
            return None
        parsed = json.loads(path.read_text(encoding='utf-8-sig'))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def _default_upload_transport(url: str, body: bytes, headers: dict[str, str], timeout_s: float) -> int:
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return int(getattr(resp, 'status', 200))


class EddnContributor:
    """Asynchronous, strictly opt-in EDDN uploader with schema scrubbing and fail-closed guards."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        journal_dir: Path | None = None,
        gateway_url: str = EDDN_GATEWAY_URL,
        software_name: str = EDDN_SOFTWARE_NAME,
        software_version: str = EDDN_SOFTWARE_VERSION,
        transport: UploadTransport | None = None,
        timeout_s: float = _UPLOAD_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self._enabled = bool(enabled)
        self._journal_dir: Path | None = Path(journal_dir) if journal_dir is not None else None
        self._gateway_url = str(gateway_url or EDDN_GATEWAY_URL).strip()
        self._software_name = str(software_name or EDDN_SOFTWARE_NAME).strip()
        self._software_version = str(software_version or EDDN_SOFTWARE_VERSION).strip()
        self._transport: UploadTransport = transport or _default_upload_transport
        self._timeout_s = float(timeout_s)
        self._clock = clock

        self._session_fallback_uploader = uuid.uuid4().hex
        self._uploader_id: str | None = None
        self._gameversion: str | None = None
        self._gamebuild: str | None = None
        self._horizons: bool | None = None
        self._odyssey: bool | None = None
        self._game_mode: str | None = None
        self._session_ended = False
        self._star_system: str | None = None
        self._star_pos: list[float] | None = None
        self._system_address: int | None = None

        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=_MAX_QUEUE_SIZE)
        self._dedup_order: deque[str] = deque()
        self._dedup_set: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._in_flight = 0
        self._idle_cond = threading.Condition(self._lock)
        self._closed = False
        self._backoff_until: float = 0.0
        self._consecutive_failures: int = 0

        self._sent_count = 0
        self._failed_count = 0
        self._dropped_count = 0
        self._last_error: str | None = None
        self._last_sent_at: str | None = None

        if self._enabled:
            if self._journal_dir is not None:
                self.seed_from_journal_dir(self._journal_dir)
            self._ensure_thread_locked()

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_journal_dir(self, journal_dir: Path | None) -> None:
        with self._lock:
            self._journal_dir = Path(journal_dir) if journal_dir is not None else None
            should_seed = self._enabled and self._journal_dir is not None and not self._closed
            jdir = self._journal_dir
        if should_seed and jdir is not None:
            self.seed_from_journal_dir(jdir)

    def set_enabled(self, enabled: bool) -> bool:
        new_val = bool(enabled)
        with self._lock:
            if self._closed:
                self._enabled = False
                return False
            self._enabled = new_val
            if new_val:
                seed_dir = (
                    self._journal_dir
                    if self._journal_dir is not None and self._gameversion is None
                    else None
                )
                self._ensure_thread_locked(seed_dir=seed_dir)
            else:
                self._stop_current_thread_locked(rotate=True)
        return new_val

    def seed_from_journal_dir(self, journal_dir: Path) -> None:
        """One-shot read of the latest Journal file(s) to recover session/system context on attach."""
        self._seed_from_journal_dir_impl(journal_dir)

    def _seed_from_journal_dir_impl(
        self,
        journal_dir: Path,
        *,
        stop_event: threading.Event | None = None,
        only_if_unseeded: bool = False,
    ) -> None:
        try:
            entries: list[tuple[float, str, Path]] = []
            for p in Path(journal_dir).glob('Journal.*.log'):
                try:
                    st = p.stat()
                except OSError:
                    continue
                entries.append((st.st_mtime, p.name, p))
        except OSError:
            return
        if not entries:
            return
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        candidates = [item[2] for item in entries]
        if stop_event is not None and stop_event.is_set():
            return
        try:
            latest_events, latest_part, has_load_game = _read_journal_events(candidates[0])
        except OSError:
            return

        selected: list[list[dict[str, Any]]] = [latest_events]
        if latest_part > 1 or not has_load_game:
            found_load_game = has_load_game
            for prev_path in candidates[1 : 1 + _MAX_SEED_WALKBACK_FILES]:
                if stop_event is not None and stop_event.is_set():
                    return
                try:
                    prev_events, prev_part, prev_has_load_game = _read_journal_events(prev_path)
                except OSError:
                    continue
                selected.append(prev_events)
                if prev_has_load_game:
                    found_load_game = True
                if found_load_game and prev_part <= 1:
                    break

        with self._lock:
            if stop_event is not None and stop_event.is_set():
                return
            if only_if_unseeded and (
                not self._enabled
                or self._closed
                or self._gameversion is not None
                or self._session_ended
            ):
                return
            for events in reversed(selected):
                for obj in events:
                    self._update_context_locked(obj)

    def _reset_system_context_locked(self) -> None:
        self._star_system = None
        self._star_pos = None
        self._system_address = None

    def _reset_session_context_locked(self, *, session_ended: bool = False) -> None:
        self._uploader_id = None
        self._gameversion = None
        self._gamebuild = None
        self._horizons = None
        self._odyssey = None
        self._game_mode = None
        self._session_ended = session_ended
        self._reset_system_context_locked()

    def _is_live_eligible_locked(self) -> bool:
        return (
            not self._session_ended
            and self._game_mode in _ALLOWED_GAME_MODES
            and is_live_game_version(self._gameversion)
        )

    def _update_context(self, payload: Mapping[str, Any]) -> None:
        with self._lock:
            self._update_context_locked(payload)

    def _update_context_locked(self, payload: Mapping[str, Any]) -> None:
        ev = payload.get('event')
        if ev == 'Fileheader':
            raw_part = payload.get('part')
            is_continuation = isinstance(raw_part, int) and not isinstance(raw_part, bool) and raw_part > 1
            if not is_continuation:
                self._reset_session_context_locked(session_ended=False)
            gv = payload.get('gameversion')
            if isinstance(gv, str) and gv.strip():
                self._gameversion = gv.strip()
            gb = payload.get('build')
            if isinstance(gb, str) and gb.strip():
                self._gamebuild = gb.strip()
            if isinstance(payload.get('Odyssey'), bool):
                self._odyssey = payload['Odyssey']
            if isinstance(payload.get('Horizons'), bool):
                self._horizons = payload['Horizons']
        elif ev == 'Commander':
            ident = payload.get('FID') or payload.get('Name')
            hashed = anonymize_uploader_id(ident)
            if hashed:
                self._uploader_id = hashed
        elif ev == 'LoadGame':
            self._session_ended = False
            self._reset_system_context_locked()
            ident = payload.get('FID') or payload.get('Commander')
            hashed = anonymize_uploader_id(ident)
            if hashed:
                self._uploader_id = hashed
            gv = payload.get('gameversion')
            if isinstance(gv, str) and gv.strip():
                self._gameversion = gv.strip()
            gb = payload.get('build')
            if isinstance(gb, str) and gb.strip():
                self._gamebuild = gb.strip()
            if isinstance(payload.get('Horizons'), bool):
                self._horizons = payload['Horizons']
            if isinstance(payload.get('Odyssey'), bool):
                self._odyssey = payload['Odyssey']
            gm = payload.get('GameMode')
            self._game_mode = gm.strip() if isinstance(gm, str) and gm.strip() else None
        elif ev == 'Shutdown':
            self._reset_session_context_locked(session_ended=True)
            return

        if ev in _AUTHORITATIVE_SYSTEM_EVENTS:
            sys_name = payload.get('StarSystem')
            spos = payload.get('StarPos')
            saddr = payload.get('SystemAddress')
            if (
                isinstance(sys_name, str) and sys_name.strip()
                and is_finite_star_pos(spos)
                and isinstance(saddr, int) and not isinstance(saddr, bool)
            ):
                self._star_system = sys_name.strip()
                self._star_pos = [float(c) for c in spos]
                self._system_address = saddr

    def on_journal_event(self, payload: Mapping[str, Any] | None) -> bool:
        """Observe a live Journal event; returns True if an EDDN payload was enqueued."""
        if not isinstance(payload, Mapping):
            return False
        self._update_context(payload)
        with self._lock:
            if not self._enabled or self._closed:
                return False
            if not self._is_live_eligible_locked():
                return False
            ctx = (
                self._uploader_id or self._session_fallback_uploader,
                self._gameversion or '',
                self._gamebuild or '',
                self._horizons,
                self._odyssey,
                self._star_system,
                list(self._star_pos) if self._star_pos is not None else None,
                self._system_address,
                self._journal_dir,
            )

        uploader_id, gameversion, gamebuild, horizons, odyssey, star_system, star_pos, system_address, jdir = ctx
        ev_name = payload.get('event')

        schema_ref: str | None = None
        message: dict[str, Any] | None = None

        if ev_name in ALLOWED_JOURNAL_EVENTS:
            schema_ref = SCHEMA_JOURNAL_V1
            message = sanitize_journal_message(
                payload,
                star_system=star_system,
                star_pos=star_pos,
                system_address=system_address,
                horizons=horizons,
                odyssey=odyssey,
            )
        elif ev_name == 'Market' and jdir is not None:
            raw_market = _read_bounded_json(jdir / 'Market.json')
            if raw_market is not None and self._market_id_matches(payload, raw_market):
                schema_ref = SCHEMA_COMMODITY_V3
                message = sanitize_commodity_message(raw_market, horizons=horizons, odyssey=odyssey)
        elif ev_name == 'Outfitting' and jdir is not None:
            raw_out = _read_bounded_json(jdir / 'Outfitting.json')
            if raw_out is not None and self._market_id_matches(payload, raw_out):
                schema_ref = SCHEMA_OUTFITTING_V2
                message = sanitize_outfitting_message(raw_out, horizons=horizons, odyssey=odyssey)
        elif ev_name == 'Shipyard' and jdir is not None:
            raw_ship = _read_bounded_json(jdir / 'Shipyard.json')
            if raw_ship is not None and self._market_id_matches(payload, raw_ship):
                schema_ref = SCHEMA_SHIPYARD_V2
                message = sanitize_shipyard_message(raw_ship, horizons=horizons, odyssey=odyssey)

        if schema_ref is None or message is None:
            return False

        header: dict[str, Any] = {
            'uploaderID': uploader_id,
            'softwareName': self._software_name,
            'softwareVersion': self._software_version,
            'gameversion': gameversion,
        }
        if gamebuild:
            header['gamebuild'] = gamebuild

        envelope: dict[str, Any] = {
            '$schemaRef': schema_ref,
            'header': header,
            'message': message,
        }
        return self._enqueue(envelope)

    @staticmethod
    def _market_id_matches(event_payload: Mapping[str, Any], file_payload: Mapping[str, Any]) -> bool:
        ev_mid = event_payload.get('MarketID')
        file_mid = file_payload.get('MarketID')
        if isinstance(ev_mid, int) and not isinstance(ev_mid, bool):
            return isinstance(file_mid, int) and not isinstance(file_mid, bool) and ev_mid == file_mid
        return isinstance(file_mid, int) and not isinstance(file_mid, bool)

    def _enqueue(self, envelope: dict[str, Any]) -> bool:
        dedup_key = hashlib.sha256(
            json.dumps(
                {'$schemaRef': envelope['$schemaRef'], 'message': envelope['message']},
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()
        with self._lock:
            if not self._enabled or self._closed:
                return False
            if dedup_key in self._dedup_set:
                return False
            self._dedup_set.add(dedup_key)
            self._dedup_order.append(dedup_key)
            while len(self._dedup_order) > _MAX_DEDUP_CACHE:
                oldest = self._dedup_order.popleft()
                self._dedup_set.discard(oldest)
            self._ensure_thread_locked()
            try:
                self._queue.put_nowait(envelope)
                return True
            except queue.Full:
                self._dropped_count += 1
                return False

    def _ensure_thread_locked(self, *, seed_dir: Path | None = None) -> None:
        if self._closed or not self._enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        stop_event = threading.Event()
        work_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=_MAX_QUEUE_SIZE)
        self._stop = stop_event
        self._queue = work_queue
        thread = threading.Thread(
            target=self._run,
            args=(stop_event, work_queue),
            kwargs={'seed_dir': seed_dir},
            name='elite-eddn-uploader',
            daemon=True,
        )
        self._thread = thread
        if seed_dir is not None:
            self._in_flight += 1
        try:
            thread.start()
        except Exception:
            if seed_dir is not None:
                self._in_flight = max(0, self._in_flight - 1)
                self._idle_cond.notify_all()
            self._thread = None
            raise

    def _stop_current_thread_locked(self, *, rotate: bool) -> threading.Thread | None:
        old_stop = self._stop
        old_queue = self._queue
        thread = self._thread
        self._thread = None
        self._drain_queue_locked(old_queue)
        old_stop.set()
        try:
            old_queue.put_nowait(None)
        except queue.Full:
            pass
        if rotate:
            self._stop = threading.Event()
            self._queue = queue.Queue(maxsize=_MAX_QUEUE_SIZE)
        return thread

    def _drain_queue_locked(self, work_queue: queue.Queue[dict[str, Any] | None] | None = None) -> None:
        target = self._queue if work_queue is None else work_queue
        while True:
            try:
                target.get_nowait()
            except queue.Empty:
                break

    def _run(
        self,
        stop_event: threading.Event,
        work_queue: queue.Queue[dict[str, Any] | None],
        *,
        seed_dir: Path | None = None,
    ) -> None:
        if seed_dir is not None:
            try:
                if not stop_event.is_set():
                    self._seed_from_journal_dir_impl(
                        seed_dir,
                        stop_event=stop_event,
                        only_if_unseeded=True,
                    )
            finally:
                with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)
                    self._idle_cond.notify_all()
        while not stop_event.is_set():
            try:
                item = work_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                work_queue.task_done()
                break
            should_send = False
            with self._lock:
                if self._enabled and not self._closed and not stop_event.is_set():
                    now = self._clock()
                    if now < self._backoff_until:
                        self._dropped_count += 1
                    else:
                        self._in_flight += 1
                        should_send = True
            try:
                if should_send:
                    self._send_envelope(item)
            finally:
                if should_send:
                    with self._lock:
                        self._in_flight = max(0, self._in_flight - 1)
                        self._idle_cond.notify_all()
                work_queue.task_done()

    def _send_envelope(self, envelope: dict[str, Any]) -> None:
        raw_json = json.dumps(envelope, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        body = gzip.compress(raw_json)
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'Content-Encoding': 'gzip',
            'User-Agent': f'{self._software_name}/{self._software_version}',
        }
        try:
            status_code = int(self._transport(self._gateway_url, body, headers, self._timeout_s))
            if 200 <= status_code < 300:
                with self._lock:
                    self._sent_count += 1
                    self._consecutive_failures = 0
                    self._backoff_until = 0.0
                    self._last_error = None
                    self._last_sent_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            else:
                self._record_failure(f'http_{status_code}', backoff=True)
        except urllib.error.HTTPError as exc:
            code = getattr(exc, 'code', 0)
            self._record_failure(f'http_{code}', backoff=True)
        except Exception as exc:
            self._record_failure(type(exc).__name__, backoff=True)

    def _record_failure(self, err: str, *, backoff: bool) -> None:
        with self._lock:
            self._failed_count += 1
            self._last_error = err
            if backoff:
                self._consecutive_failures += 1
                delay = min(_BACKOFF_MAX_S, _BACKOFF_BASE_S * (2 ** min(self._consecutive_failures - 1, 4)))
                self._backoff_until = self._clock() + delay

    def flush(self, timeout_s: float = 2.0) -> bool:
        """Wait until all queued and in-flight envelopes are processed (helper for deterministic tests)."""
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while time.monotonic() < deadline:
            with self._lock:
                if self._queue.empty() and self._in_flight == 0:
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._idle_cond.wait(timeout=min(0.02, rem))
        with self._lock:
            return self._queue.empty() and self._in_flight == 0

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                'enabled': self._enabled,
                'live_eligible': self._is_live_eligible_locked(),
                'gameversion': self._gameversion,
                'sent': self._sent_count,
                'failed': self._failed_count,
                'dropped': self._dropped_count,
                'last_error': self._last_error,
                'last_sent_at': self._last_sent_at,
            }

    def close(self, timeout_s: float = 2.0) -> None:
        with self._lock:
            self._closed = True
            self._enabled = False
            thread = self._stop_current_thread_locked(rotate=False)
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=timeout_s)
