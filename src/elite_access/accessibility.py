"""Source-aware, deterministic assistive messages; never operates the game.

Status bits and GuiFocus values follow Frontier's Journal manual v38, section 14.
Native semantic enrollment is deliberately empty until a real binding producer
has been independently verified. JSON assertions cannot enroll a producer.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import uuid
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from .cargo_names import CargoNames
from .docking_reasons import docking_denied_reason
from .i18n import format_credits, pick, position_text, t
from .journal_fallback import format_journal_fallback
from .protocol import Observation, ProtocolError, SemanticState, SpeechLease, SpeechMessage, parse_timestamp
from .state_catalog import StateCatalog, StateEntry, _canonical_digest, _parse_ts
from .official_data import OfficialOrigin, OfficialSample
from .official_ingress import validate_official_sample


INFO, FOCUS, WARNING, CRITICAL = 10, 50, 80, 100
# A delayed terminal boundary can retire evidence but cannot publish a value.
# Bound it to the product Journal reader's existing event observation window.
_MAX_DELAYED_JOURNAL_SHUTDOWN_SECONDS = 120.0


class _LocalizedMapping(Mapping[Any, str]):
    def __init__(self, pairs: dict[Any, tuple[str, str]]) -> None:
        self._pairs = pairs

    def __getitem__(self, key: Any) -> str:
        ko, en = self._pairs[key]
        return pick(ko, en)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._pairs)

    def __len__(self) -> int:
        return len(self._pairs)

    def __contains__(self, key: object) -> bool:
        return key in self._pairs


class _LocalizedAlerts(Sequence[tuple[int, str, int, str]]):
    def __init__(self, specs: tuple[tuple[int, str, str, int, str], ...]) -> None:
        self._specs = specs

    def _resolve(self, spec: tuple[int, str, str, int, str]) -> tuple[int, str, int, str]:
        bit, ko, en, priority, name = spec
        return (bit, pick(ko, en), priority, name)

    def __getitem__(self, index: int | slice):
        if isinstance(index, slice):
            return tuple(self._resolve(s) for s in self._specs[index])
        return self._resolve(self._specs[index])

    def __len__(self) -> int:
        return len(self._specs)

    def __iter__(self) -> Iterator[tuple[int, str, int, str]]:
        for spec in self._specs:
            yield self._resolve(spec)

    def __add__(self, other: Iterable[tuple[int, str, int, str]]) -> tuple[tuple[int, str, int, str], ...]:
        return tuple(self) + tuple(other)


_GUI_FOCUS_PAIRS: dict[int, tuple[str, str]] = {
    0: ("패널 포커스 없음", "No panel focus"),
    1: ("Internal Panel", "Internal Panel"),
    2: ("External Panel", "External Panel"),
    3: ("Comms Panel", "Comms Panel"),
    4: ("Role Panel", "Role Panel"),
    5: ("Starport Services", "Starport Services"),
    6: ("Galaxy Map", "Galaxy Map"),
    7: ("System Map", "System Map"),
    8: ("Orrery", "Orrery"),
    9: ("FSS Mode", "FSS Mode"),
    10: ("SAA Mode", "SAA Mode"),
    11: ("Codex", "Codex"),
}
GUI_FOCUS: Mapping[int, str] = _LocalizedMapping(_GUI_FOCUS_PAIRS)

_ROLE_PAIRS: dict[str, tuple[str, str]] = {
    "button": ("버튼", "button"),
    "listitem": ("목록 항목", "list item"),
    "slider": ("슬라이더", "slider"),
    "checkbox": ("확인란", "checkbox"),
    "radiobutton": ("라디오 버튼", "radio button"),
    "tab": ("탭", "tab"),
    "combobox": ("콤보 상자", "combo box"),
    "edit": ("편집창", "edit"),
    "text": ("텍스트", "text"),
}
ROLES: Mapping[str, str] = _LocalizedMapping(_ROLE_PAIRS)

_STATUS_ALERT_SPECS: tuple[tuple[int, str, str, int, str], ...] = (
    (19, "연료가 부족합니다", "Low fuel", WARNING, "low_fuel"),
    (20, "과열 상태입니다", "Overheating", CRITICAL, "overheating"),
    (22, "위험 상태입니다", "In danger", WARNING, "danger"),
    (23, "인터딕션을 받고 있습니다", "Being interdicted", CRITICAL, "interdicted"),
)
STATUS_ALERTS: Sequence[tuple[int, str, int, str]] = _LocalizedAlerts(_STATUS_ALERT_SPECS)

_FOOT_ALERT_SPECS: tuple[tuple[int, str, str, int, str], ...] = (
    (6, "산소가 부족합니다", "Low oxygen", CRITICAL, "low_oxygen"),
    (7, "체력이 낮습니다", "Low health", CRITICAL, "low_health"),
    (10, "매우 추운 환경입니다", "Very cold environment", WARNING, "very_cold"),
    (11, "매우 뜨거운 환경입니다", "Very hot environment", WARNING, "very_hot"),
)
FOOT_ALERTS: Sequence[tuple[int, str, int, str]] = _LocalizedAlerts(_FOOT_ALERT_SPECS)


def status_alerts() -> tuple[tuple[int, str, int, str], ...]:
    return tuple(STATUS_ALERTS)


def foot_alerts() -> tuple[tuple[int, str, int, str], ...]:
    return tuple(FOOT_ALERTS)


_HASH = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class NativeSourceContract:
    """Host-enrolled reviewed producer, not a user-editable observation field.

The host must authenticate its collector channel and verify these artifact
hashes and binding recipes before constructing this object. This class checks
record consistency, not executable authorship or the truth of memory reads.
"""

    build_id: str
    producer_id: str
    producer_sha256: str
    binding_contract_sha256: str
    binding_ids: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not self.build_id or not self.producer_id:
            raise ProtocolError("native contract identity is missing")
        for value in (self.producer_sha256, self.binding_contract_sha256):
            if not isinstance(value, str) or not _HASH.fullmatch(value):
                raise ProtocolError("native contract requires lowercase SHA-256 hashes")
        object.__setattr__(self, "binding_ids", frozenset(self.binding_ids))
        if any(not isinstance(value, str) or not value for value in self.binding_ids):
            raise ProtocolError("native binding IDs must be nonempty strings")


@dataclass(frozen=True)
class LastKnownStatusSnapshot:
    """Previously accepted Status, for an explicitly historical user response.

    This type is never an Observation and must not be fed back into consume().
    Its game timestamp is preserved; age does not certify writer liveness.
    """

    payload: dict[str, Any]
    source_timestamp: str
    observed_at: str
    age_seconds: float
    build_id: str | None
    session_id: str | None
    freshness: str = field(default="last_known", init=False)


class AccessibilityEngine:
    def __init__(
        self, *, live: bool = True, expected_build_id: str | None = None,
        expected_session_id: str | None = None, max_age_seconds: float = 5.0,
        now: Callable[[], datetime] | None = None,
        trusted_native_sources: Iterable[NativeSourceContract] = (),
        official_clock_offset: Callable[[], float] | None = None,
    ) -> None:
        if max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be positive")
        self.live = live
        self.max_age_seconds = max_age_seconds
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._contracts = {c.producer_id: c for c in trusted_native_sources}
        self._official_clock_offset = official_clock_offset
        self.cargo_names = CargoNames()
        self.reset_session(expected_build_id, expected_session_id)

    def set_official_clock_offset(self, provider: Callable[[], float] | None) -> None:
        self._official_clock_offset = provider

    def _official_clock_offset_seconds(self) -> float:
        if self._official_clock_offset is None:
            return 0.0
        val = self._official_clock_offset()
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and abs(val) <= 120.0:
            return float(val)
        return 0.0

    def reset_session(self, build_id: str | None, session_id: str | None) -> None:
        """Only the trusted session runner should reset this state."""
        self._session_active = True
        # Recreated product engines can share a build/session identifier. Their
        # outstanding leases must still be disjoint. Offline replay stays
        # deterministic and is never eligible for the live output transport.
        if hasattr(self, '_epoch'):
            self._epoch += 1
        else:
            self._epoch = uuid.uuid4().int if self.live else 1
        self._replay_now: datetime | None = None
        self._replay_timeline_seq = 0
        self._revisions = {key: 0 for key in ('session', 'status', 'journal', 'journal_event', 'native', 'dashboard', 'hud_query', 'flight_guidance')}
        self._emission_scope = 'session'
        self._emission_expiry: datetime | None = None
        self.build_id, self.session_id = build_id, session_id
        self._catalog = StateCatalog(build_id, session_id, now=self._clock,
                                     max_age_seconds=self.max_age_seconds, live=self.live,
                                     official_clock_offset=self._official_clock_offset_seconds)
        self._last_seq = 0
        self._times: dict[str, datetime] = {}
        self._event_times: dict[str, datetime] = {}
        self._official_readers: dict[str, str] = {}
        self._official_positions: dict[str, tuple[int, int, datetime]] = {}
        self._official_stream_ended = False
        self._official_journal_enrolled_at: datetime | None = None
        self._last_typed_journal_origin: OfficialOrigin | None = None
        self._status: dict[str, Any] | None = None
        self._status_at: datetime | None = None
        self._status_observed_at: str | None = None
        self._status_digest: str | None = None
        self._status_valid = True
        self._status_floor: datetime | None = None
        self._flags: int | None = None
        self._flags2: int | None = None
        self._last_announced_flags: int | None = None
        self._last_announced_flags2: int | None = None
        self._gui: int | None = None
        self._last_announced_gui: int | None = None
        self._native_generation: int | None = None
        self._closed_generation: int | None = None
        self._native_screen: str | None = None
        self._last_native: tuple[Any, ...] | None = None
        self._native_producer: str | None = None
        self._native_owners: tuple[str, str] | None = None
        self._native_gap_at: datetime | None = None
        self.last_native_gap_reason: str | None = None
        self._journal_seen: deque[str] = deque(maxlen=512)
        self._journal_seen_set: set[str] = set()
        self._recent_comms: deque[dict[str, Any]] = deque(maxlen=20)
        self._active_missions: dict[int, dict[str, Any]] = {}
        self._loadout_modules: list[dict[str, Any]] = []
        self._companion_snapshots: dict[str, dict[str, Any]] = {}
        self._semantic_state: SemanticState | None = None
        self.last_rejection: str | None = None

    def update_companion_snapshot(self, kind: str, snapshot: dict[str, Any] | None) -> None:
        """Store or clear a verified local companion JSON snapshot (Cargo, NavRoute, ModulesInfo)."""
        if not isinstance(kind, str) or not kind:
            raise ValueError('invalid_companion_kind')
        if snapshot is None:
            self._companion_snapshots.pop(kind, None)
        else:
            self._companion_snapshots[kind] = copy.deepcopy(snapshot)

    def companion_snapshot(self, kind: str) -> dict[str, Any] | None:
        snap = self._companion_snapshots.get(kind)
        return copy.deepcopy(snap) if snap is not None else None

    def recent_comms(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(self._recent_comms))

    def active_missions(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(self._active_missions.values()))

    def loadout_modules(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._loadout_modules)

    @property
    def session_active(self) -> bool:
        return self._session_active

    @property
    def catalog_revision(self) -> int:
        return self._catalog.revision

    def end_session(self) -> None:
        """Host calls on game exit/worker teardown, before handling more commands."""
        replay_now, replay_seq = self._replay_now, self._replay_timeline_seq
        self.reset_session(self.build_id, self.session_id)
        self._session_active = False
        if not self.live:
            self._replay_now, self._replay_timeline_seq = replay_now, replay_seq

    def _reject(self, reason: str) -> list[SpeechMessage]:
        self.last_rejection = reason
        return []

    def _clock(self) -> datetime:
        return self._now() if self.live or self._replay_now is None else self._replay_now

    def advance_replay_time(self, observation: Observation | Mapping[str, Any]) -> bool:
        """Advance a verified trace's clock without accepting its payload.

        Only a replay host may call this, once per envelope in sequence. The
        host must bind the trace build/session at construction. Nonsemantic
        rows can expire evidence but cannot create or update semantic state.
        Historical writers sometimes used the source timestamp as receipt
        time; such an envelope never rewinds this monotonically advancing clock.
        The return value is false when an older timestamp was clamped.
        """
        if self.live:
            raise RuntimeError('live_engine_has_no_replay_clock')
        obs = Observation.from_dict(observation.to_dict() if isinstance(observation, Observation) else observation)
        if self.build_id is None or self.session_id is None:
            raise ProtocolError('replay_clock_requires_bound_trace_identity')
        if obs.build_id != self.build_id or obs.session_id != self.session_id:
            raise ProtocolError('replay_clock_trace_identity_mismatch')
        if obs.seq <= self._replay_timeline_seq:
            raise ProtocolError('replay_clock_sequence_not_increasing')
        observed = parse_timestamp(obs.observed_at)
        forward = self._replay_now is None or observed >= self._replay_now
        self._replay_now = observed if forward else self._replay_now
        self._replay_timeline_seq = obs.seq
        return forward

    def list_states(self, context: str | None = None) -> list[StateEntry]:
        return self._catalog.list_states(context)

    def read_state(self, state_id: str, context: str | None = None) -> StateEntry:
        return self._catalog.read_state(state_id, context)

    def invalidate_official_source(self, source: str, reason: str) -> None:
        """Host reports known stream loss, never a guessed game transition."""
        if source not in {'status', 'journal'} or not isinstance(reason, str) or not reason.strip():
            raise ValueError('official source and reason are required')
        if source == 'status' and not self._status_valid:
            return
        if source == 'journal':
            self._last_typed_journal_origin = None
        self._catalog._invalidate_source(source, reason)
        self._revisions[source] += 1
        if source == 'journal':
            self._revisions['journal_event'] += 1
        if source == 'status':
            self._status_valid = False
            self._flags, self._flags2, self._gui = None, None, None

    def invalidate_menu_observation_gap(self, reason: str) -> None:
        """Host reports lost menu observation, without inventing a game exit.

        Retire queued speech and current focus now. A previously captured,
        delayed packet cannot refill that focus. Producer lifetime counters
        remain unchanged: the host did not observe object destruction.
        """
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
            raise ValueError('menu observation gap reason is required')
        now = self._clock()
        self._native_gap_at = max(self._native_gap_at or now, now)
        self.last_native_gap_reason = reason
        self._invalidate_native()

    def bump_dashboard_revision(self) -> None:
        self._revisions['dashboard'] += 1

    def _revision(self, scope: str) -> int:
        return self._catalog.revision if scope == 'catalog' else self._revisions[scope]

    def make_message(self, text: str, priority: int, key: str, *, scope: str = 'catalog',
                     expires_at: datetime | None = None) -> SpeechMessage:
        now = self._clock()
        expires = expires_at or now + timedelta(seconds=self.max_age_seconds)
        if expires < now:
            return SpeechMessage(text, priority, key, live_eligible=False)
        lease = None
        if self.build_id is not None and self.session_id is not None:
            lease = SpeechLease(self.build_id, self.session_id, self._epoch, scope,
                self._revision(scope), now.isoformat(), expires.isoformat())
        return SpeechMessage(text, priority, key, live_eligible=self.live, lease=lease)

    def message_is_current(self, message: SpeechMessage) -> bool:
        """Call immediately before each output transport operation.

        Unleased host/command text is allowed; raw observations cannot construct
        messages through consume(). Replay output is always ineligible.
        """
        if not isinstance(message, SpeechMessage) or not self.live or not message.live_eligible:
            return False
        lease = message.lease
        if lease is None:
            return True
        if lease.scope == 'current_menu':
            return False  # Only the fixed host's exact message/lease pair can authorize this scope.
        if (not self._session_active or lease.build_id != self.build_id or lease.session_id != self.session_id
                or lease.epoch != self._epoch or lease.revision != self._revision(lease.scope)):
            return False
        now = self._clock()
        return _parse_ts(lease.issued_at) <= now <= _parse_ts(lease.expires_at)

    def _invalidate_native(self) -> None:
        self._semantic_state, self._last_native, self._native_owners = None, None, None
        self._catalog._invalidate_native()
        self._revisions['native'] += 1

    def bind_official_reader(self, source: str, reader_run_id: str) -> None:
        """The host binds its fresh readers once per engine/session generation."""
        if (source not in {'journal', 'status'} or type(reader_run_id) is not str
                or re.fullmatch('[0-9a-f]{32}', reader_run_id) is None):
            raise ValueError('official_reader_identity_invalid')
        existing = self._official_readers.get(source)
        if existing is not None and existing != reader_run_id:
            raise ValueError('official_reader_changed_without_new_engine')
        if source == 'journal' and existing is None and self.live:
            self._official_journal_enrolled_at = self._clock()
        self._official_readers[source] = reader_run_id

    def _is_delayed_official_shutdown(self, obs: Observation, origin: OfficialOrigin | None,
                                      event_time: datetime, event_age: float) -> bool:
        previous = self._last_typed_journal_origin
        enrolled_at = self._official_journal_enrolled_at
        if (obs.source != 'journal' or obs.kind != 'Shutdown' or origin is None
                or previous is None or enrolled_at is None or event_time < enrolled_at
                or event_age > _MAX_DELAYED_JOURNAL_SHUTDOWN_SECONDS):
            return False
        # This proves continuity in the enrolled reader only. It is not a
        # process-exit witness and does not identify the file's writer.
        return (origin.reader_run_id == previous.reader_run_id
                and origin.path == previous.path
                and origin.device_id == previous.device_id and origin.file_id == previous.file_id
                and origin.continuity_epoch == previous.continuity_epoch
                and origin.revision == previous.revision + 1
                and origin.start_offset == previous.end_offset)

    def consume_official(self, observation: Observation | Mapping[str, Any],
                         sample: OfficialSample) -> list[SpeechMessage]:
        if type(sample) is not OfficialSample:
            return self._reject('official_sample_not_typed')
        return self._consume(observation, official_sample=sample)

    def consume(self, observation: Observation | Mapping[str, Any]) -> list[SpeechMessage]:
        # Historical schema1 records retain ingress-only provenance. A saved
        # receipt or payload field cannot enroll a live reader through this API.
        return self._consume(observation)

    def _consume(self, observation: Observation | Mapping[str, Any], *,
                 official_sample: OfficialSample | None = None) -> list[SpeechMessage]:
        self.last_rejection = None
        if not self._session_active:
            return self._reject("session_ended")
        try:
            # Revalidate even a dataclass: its nested payload may have been changed.
            obs = Observation.from_dict(observation.to_dict() if isinstance(observation, Observation) else observation)
        except (ProtocolError, TypeError, ValueError) as exc:
            return self._reject(f"invalid_observation:{exc}")
        if obs.source not in {'journal', 'status', 'native'}:
            return self._reject('source_not_eligible')
        if self._official_stream_ended and obs.source in {'journal', 'status'}:
            return self._reject('official_stream_awaiting_new_session')
        origin = None
        if official_sample is not None:
            try:
                validate_official_sample(official_sample, source=obs.source,
                    reader_run_id=self._official_readers.get(obs.source))
                if official_sample.payload != obs.payload or obs.kind != obs.payload.get('event'):
                    raise ValueError('official_sample_observation_mismatch')
                origin = official_sample.origin
            except (TypeError, ValueError) as exc:
                return self._reject(str(exc))
        if obs.source == 'native':
            if obs.kind not in {'semantic_state', 'semantic_exit'}:
                return self._reject('native_not_semantic')
            proof = obs.payload.get('provenance')
            if not isinstance(proof, dict):
                return self._reject('native_provenance_missing')
            producer = proof.get('producer_id')
            if not isinstance(producer, str) or producer not in self._contracts:
                return self._reject('native_producer_not_enrolled')
        if self.build_id is not None and obs.build_id != self.build_id:
            return self._reject("build_changed")
        if self.session_id is not None and obs.session_id != self.session_id:
            return self._reject("session_changed")
        if obs.seq <= self._last_seq:
            return self._reject("sequence_not_increasing")
        observed = _parse_ts(obs.observed_at)
        if (obs.source == 'native' and self._native_gap_at is not None
                and observed <= self._native_gap_at):
            return self._reject('native_observation_precedes_host_gap')
        previous = self._times.get(obs.source)
        if previous is not None and observed < previous:
            return self._reject("observation_time_reversed")
        now = self._now() if self.live else max(self._replay_now or observed, observed)
        age = (now - observed).total_seconds()
        if age > self.max_age_seconds or age < -2:
            return self._reject("observation_stale_or_future")
        received = observed
        if origin is not None:
            received = _parse_ts(origin.read_completed_at)
            if received > observed:
                return self._reject('official_receipt_after_ingress')
            if not -2 <= (now - received).total_seconds() <= self.max_age_seconds:
                return self._reject('official_receipt_stale_or_future')
            position = self._official_positions.get(obs.source)
            if position is not None and (origin.revision <= position[0]
                    or origin.read_completed_monotonic_ns < position[1] or received < position[2]):
                return self._reject('official_receipt_not_increasing')
        event_local = None
        if obs.source in {"journal", "status"}:
            try:
                event_time = _parse_ts(obs.payload.get("timestamp"))
            except ProtocolError:
                return self._reject("official_timestamp_missing_or_invalid")
            previous_event = self._event_times.get(obs.source)
            if previous_event is not None and event_time < previous_event:
                return self._reject("official_timestamp_reversed")
            offset_s = self._official_clock_offset_seconds()
            event_local = event_time - timedelta(seconds=offset_s) if offset_s else event_time
            event_age = (now - event_local).total_seconds()
            if event_age < -2 or (event_age > self.max_age_seconds
                    and not self._is_delayed_official_shutdown(obs, origin, event_local, event_age)):
                return self._reject("official_event_stale_or_future")
            self._event_times[obs.source] = event_time
        if origin is not None:
            self._official_positions[obs.source] = (
                origin.revision, origin.read_completed_monotonic_ns, received)
        if obs.source == 'journal':
            self._last_typed_journal_origin = origin
        self.build_id, self.session_id, self._last_seq = obs.build_id, obs.session_id, obs.seq
        self._times[obs.source] = observed
        if not self.live:
            self._replay_now = now
        self._emission_scope = obs.source
        self._emission_expiry = min(observed, received, event_local) + timedelta(seconds=self.max_age_seconds) if event_local is not None else observed + timedelta(seconds=self.max_age_seconds)
        try:
            if obs.source == "status":
                messages = self._consume_status(obs, observed, origin=origin)
            elif obs.source == "journal":
                messages = self._consume_journal(obs, origin=origin)
            else:
                messages = self._consume_native(obs)
        except (ProtocolError, TypeError, ValueError) as exc:
            if obs.source == 'status':
                self.invalidate_official_source('status', 'invalid_status_payload')
            return self._reject(f"invalid_payload:{exc}")
        return sorted(messages, key=lambda item: -item.priority)

    def _message(self, text: str, priority: int, key: str) -> SpeechMessage:
        return self.make_message(text, priority, key, scope=self._emission_scope,
                                 expires_at=self._emission_expiry)

    @staticmethod
    def _flags_value(payload: dict[str, Any], name: str) -> int | None:
        value = payload.get(name)
        if value is not None and (type(value) is not int or not 0 <= value < 2**64):
            raise ProtocolError(f"{name} must be an unsigned 64-bit integer or null")
        return value

    def _consume_status(self, obs: Observation, observed: datetime, *,
                        origin: OfficialOrigin | None = None) -> list[SpeechMessage]:
        data = obs.payload
        if data.get("event") != "Status":
            return self._reject("not_a_status_event")
        # Equal source timestamps cannot order a Status snapshot against the Journal transition.
        if self._status_floor is not None and _parse_ts(data['timestamp']) <= self._status_floor:
            return self._reject('status_precedes_context_transition')
        flags = self._flags_value(data, "Flags")
        flags2 = self._flags_value(data, "Flags2")
        gui = data.get("GuiFocus")
        if gui is not None and (type(gui) is not int or gui < 0):
            raise ProtocolError("GuiFocus must be a nonnegative integer or null")
        digest = origin.canonical_payload_sha256 if origin is not None else _canonical_digest(data)
        if digest == self._status_digest:
            return []
        previous_values = {key: value for key, value in (self._status or {}).items() if key != 'timestamp'}
        if previous_values != {key: value for key, value in data.items() if key != 'timestamp'}:
            self._revisions['status'] += 1
        self._catalog._accept_status(obs, origin=origin, precomputed_digest=digest)
        messages: list[SpeechMessage] = []
        prev_flags = self._flags if self._flags is not None else self._last_announced_flags
        if flags is not None:
            for bit, text, priority, name in STATUS_ALERTS:
                if flags & (1 << bit) and (prev_flags is None or not prev_flags & (1 << bit)):
                    messages.append(self._message(text, priority, f"status:{name}"))
            self._last_announced_flags = flags
        prev_flags2 = self._flags2 if self._flags2 is not None else self._last_announced_flags2
        if flags2 is not None and flags2 & 1 and self.read_state('context.vehicle').status != 'conflict':
            for bit, text, priority, name in FOOT_ALERTS:
                if flags2 & (1 << bit) and (prev_flags2 is None or not prev_flags2 & 1 or not prev_flags2 & (1 << bit)):
                    messages.append(self._message(text, priority, f"status:{name}"))
        if flags2 is not None:
            self._last_announced_flags2 = flags2
        docked_now = flags is not None and bool(flags & 1)
        if gui in GUI_FOCUS:
            if gui == 0 and docked_now:
                # While docked on a pad, Status.json reports GuiFocus=0 for the
                # Station Menu (Elite4CockpitServicesPanelApp), not an empty cockpit.
                pass
            elif gui != self._gui and not (self._gui is None and gui == self._last_announced_gui):
                messages.append(self._message(f"{GUI_FOCUS[gui]}", INFO, "status:gui_focus"))
            self._last_announced_gui = gui
        # Missing flags stay unknown; zero/missing shields never implies a critical alert.
        self._flags, self._flags2, self._gui = flags, flags2, gui
        self._status = copy.deepcopy(data)
        self._status_digest, self._status_valid = digest, True
        received = origin.read_completed_at if origin is not None else obs.observed_at
        offset_s = self._official_clock_offset_seconds()
        status_ts = _parse_ts(data["timestamp"])
        status_local = status_ts - timedelta(seconds=offset_s) if offset_s else status_ts
        self._status_at = min(observed, _parse_ts(received), status_local)
        self._status_observed_at = received
        return messages

    def _status_is_current(self) -> bool:
        if self._status is None or self._status_at is None or not self._status_valid:
            return False
        return -2 <= (self._clock() - self._status_at).total_seconds() <= self.max_age_seconds

    def status_snapshot(self) -> dict[str, Any] | None:
        if not self._status_is_current():
            return None
        return copy.deepcopy(self._status)

    def status_availability(self) -> str:
        if self._status is None:
            return "unavailable"
        return "current" if self._status_is_current() else "expired"

    def last_known_status_snapshot(self) -> LastKnownStatusSnapshot | None:
        """Return a copy of a Status accepted fresh in this engine session.

        Current-state TTL and event rejection are unchanged. This accessor is
        for explicit user requests only; it neither emits messages nor refreshes
        any timestamp. Reset/end-session discard the underlying cache.
        """
        if (not self._session_active or self._status is None or self._status_at is None
                or self._status_observed_at is None):
            return None
        age = (self._clock() - self._status_at).total_seconds()
        if age < -2:
            return None
        return LastKnownStatusSnapshot(copy.deepcopy(self._status), self._status["timestamp"],
                                       self._status_observed_at, max(0.0, age), self.build_id, self.session_id)

    @property
    def semantic_state(self) -> SemanticState | None:
        state = self._semantic_state
        if state is not None:
            if not -2 <= (self._clock() - _parse_ts(state.observed_at)).total_seconds() <= self.max_age_seconds:
                return None
        return state

    def semantic_availability(self) -> str:
        if self._semantic_state is None:
            return "unavailable"
        return "current" if self.semantic_state is not None else "expired"

    @staticmethod
    def _display(data: dict[str, Any], *names: str) -> str | None:
        for name in names:
            value = data.get(name)
            if (isinstance(value, str) and value.strip() and not value.strip().startswith('$')
                    and len(value) <= 256 and not any(ord(char) < 32 for char in value)):
                return value.strip()
        return None

    def _consume_journal(self, obs: Observation, *, origin: OfficialOrigin | None = None) -> list[SpeechMessage]:
        data, event = obs.payload, obs.payload.get("event")
        if event != obs.kind:
            return self._reject('journal_event_envelope_mismatch')
        if event == "Shutdown":
            if origin is None:
                # Preserve historical payload-only replay's recorded end.
                self.end_session()
            else:
                # The receipt can end this reader generation's state stream.
                # Only the retained host can establish the game process exit.
                self._official_stream_ended = True
                self.invalidate_official_source('journal', 'journal_shutdown_record')
                self.invalidate_official_source('status', 'journal_shutdown_record')
            return []
        digest = origin.canonical_payload_sha256 if origin is not None else _canonical_digest(data)
        if digest in self._journal_seen_set:
            return []
        self.cargo_names.learn(data)
        changed = self._catalog._accept_journal(obs, origin=origin)
        if event in {'LoadGame', 'Died', 'Resurrect', 'Embark', 'Disembark', 'Location', 'FSDJump'} or (
                event == 'StartJump' and data.get('JumpType') == 'Hyperspace'):
            boundary = _parse_ts(data['timestamp'])
            self._status_floor = max(self._status_floor or boundary, boundary)
            offset_s = self._official_clock_offset_seconds()
            boundary_local = boundary - timedelta(seconds=offset_s) if offset_s else boundary
            if self._status_at is not None and self._status_at <= boundary_local:
                self.invalidate_official_source('status', 'journal_context_transition:' + event)
        if event in {"LoadGame", "Died", "Resurrect"}:
            self._loadout_modules.clear()
            self._last_announced_gui = None
            self._last_announced_flags = None
            self._last_announced_flags2 = None
        elif event == "Loadout":
            mods = data.get("Modules")
            if isinstance(mods, list):
                self._loadout_modules = [copy.deepcopy(m) for m in mods if isinstance(m, dict)]
        elif event == "RebootRepair":
            raw_mods = data.get("Modules")
            repaired_slots = {
                str(s).strip() for s in (raw_mods if isinstance(raw_mods, list) else ())
                if isinstance(s, str) and s.strip()
            }
            if repaired_slots and self._loadout_modules:
                for mod in self._loadout_modules:
                    if str(mod.get("Slot") or "").strip() in repaired_slots:
                        if isinstance(mod.get("Health"), (int, float)) and mod["Health"] <= 0.0:
                            mod["Health"] = 0.01
        elif event == "RepairAll":
            for mod in self._loadout_modules:
                if isinstance(mod.get("Health"), (int, float)) and mod["Health"] < 1.0:
                    mod["Health"] = 1.0
        elif event == "AfmuRepairs":
            raw_mod = str(data.get("Module") or "").strip().strip("$").removesuffix("_name;").removesuffix(";").lower()
            hp = data.get("Health")
            if raw_mod and isinstance(hp, (int, float)) and 0.0 <= hp <= 1.0 and self._loadout_modules:
                for mod in self._loadout_modules:
                    item_low = str(mod.get("Item") or "").strip().lower()
                    slot_low = str(mod.get("Slot") or "").strip().lower()
                    if item_low == raw_mod or slot_low == raw_mod:
                        mod["Health"] = float(hp)
                        break
        elif event == "Repair":
            raw_item = str(data.get("Item") or "").strip().lower()
            if raw_item and self._loadout_modules:
                for mod in self._loadout_modules:
                    item_low = str(mod.get("Item") or "").strip().lower()
                    slot_low = str(mod.get("Slot") or "").strip().lower()
                    if item_low == raw_item or slot_low == raw_item:
                        if isinstance(mod.get("Health"), (int, float)) and mod["Health"] < 1.0:
                            mod["Health"] = 1.0
                        break
        popped_mission: dict[str, Any] | None = None
        if event == "Missions":
            active = data.get("Active")
            if isinstance(active, list):
                previous_missions = self._active_missions
                refreshed: dict[int, dict[str, Any]] = {}
                for entry in active:
                    if isinstance(entry, dict) and type(entry.get("MissionID")) is int:
                        mid = entry["MissionID"]
                        merged = copy.deepcopy(entry)
                        prev = previous_missions.get(mid)
                        if isinstance(prev, dict):
                            # A Missions snapshot omits accept-time details; keep the verified
                            # MissionAccepted/MissionRedirected fields for the same MissionID.
                            for field in ("LocalisedName", "Name_Localised", "DestinationSystem",
                                          "DestinationStation", "Expiry", "NewDestinationSystem",
                                          "NewDestinationStation"):
                                if not merged.get(field) and prev.get(field):
                                    merged[field] = prev[field]
                        refreshed[mid] = merged
                self._active_missions = refreshed
        elif event == "MissionAccepted" and type(data.get("MissionID")) is int:
            self._active_missions[data["MissionID"]] = copy.deepcopy(data)
        elif event == "MissionRedirected" and type(data.get("MissionID")) is int:
            stored = self._active_missions.get(data["MissionID"])
            if isinstance(stored, dict):
                for field in ("NewDestinationSystem", "NewDestinationStation"):
                    value = data.get(field)
                    if isinstance(value, str) and value.strip():
                        stored[field] = value
        elif event in {"MissionCompleted", "MissionFailed", "MissionAbandoned"} and type(data.get("MissionID")) is int:
            popped_mission = self._active_missions.pop(data["MissionID"], None)
        elif event == "ReceiveText":
            msg_text = self._display(data, "Message_Localised", "Message")
            sender_text = self._display(data, "From_Localised", "From")
            if msg_text:
                self._recent_comms.append({
                    "timestamp": data.get("timestamp"),
                    "from": sender_text,
                    "message": msg_text,
                    "channel": data.get("Channel"),
                })
        text: str | None = None
        priority = INFO
        place = self._display(data, "StationName", "StarSystem")
        if event == "Docked":
            text = t("{place}에 도킹했습니다", "Docked at {place}", place=place) if place else pick("도킹했습니다", "Docked")
        elif event == "Undocked":
            text = pick("도킹을 해제했습니다", "Undocked")
        elif event == "DockingGranted":
            pad = data.get("LandingPad")
            text = (
                t("도킹 허가, {pad}번 착륙 패드", "Docking granted, landing pad {pad}", pad=pad)
                if type(pad) is int and pad >= 0
                else pick("도킹이 허가됐습니다", "Docking granted")
            )
        elif event == "DockingDenied":
            reason = docking_denied_reason(self._display(data, "Reason"))
            text = (
                t("도킹 거부, {reason}", "Docking denied, {reason}", reason=reason)
                if reason
                else pick("도킹 거부", "Docking denied")
            )
            priority = WARNING
        elif event == "FSDJump":
            system = self._display(data, "StarSystem")
            text = (
                t("{system}에 도착했습니다", "Arrived in {system}", system=system)
                if system
                else pick("성간 도약을 마쳤습니다", "Hyperspace jump complete")
            )
        elif event == "SupercruiseEntry":
            text = pick("슈퍼크루즈에 진입했습니다", "Entered supercruise")
        elif event == "SupercruiseExit":
            text = pick("슈퍼크루즈에서 나왔습니다", "Exited supercruise")
        elif event in {"MissionCompleted", "MissionFailed"}:
            name = self._display(data, "Name_Localised", "LocalisedName")
            if not name and isinstance(popped_mission, dict):
                name = self._display(popped_mission, "LocalisedName", "Name_Localised")
            completed = event == "MissionCompleted"
            action = pick("완료", "completed") if completed else pick("실패", "failed")
            reward = data.get("Reward") if completed else None
            reward_suffix = (
                t(", 보상 {amount}", ", reward {amount}", amount=format_credits(reward))
                if type(reward) is int and reward > 0
                else ""
            )
            text = t("미션 {action}", "Mission {action}", action=action) + (f", {name}" if name else "") + reward_suffix
            priority = INFO if completed else WARNING
        elif event == "Died":
            text, priority = pick("사망했습니다", "You died"), CRITICAL
        if text is None and isinstance(event, str):
            fallback = format_journal_fallback(event, data)
            if fallback is not None:
                text, priority = fallback
        if changed or text is not None:
            self._revisions['journal'] += 1
        if len(self._journal_seen) == self._journal_seen.maxlen:
            self._journal_seen_set.discard(self._journal_seen[0])
        self._journal_seen.append(digest)
        self._journal_seen_set.add(digest)
        return [] if text is None else [self.make_message(text, priority, f"journal:{event}", scope="journal_event")]

    def _consume_native(self, obs: Observation) -> list[SpeechMessage]:
        if obs.kind not in {"semantic_state", "semantic_exit"}:
            return self._reject("native_not_semantic")
        proof = obs.payload.get("provenance")
        if not isinstance(proof, dict):
            return self._reject("native_provenance_missing")
        contract = self._contracts.get(proof.get("producer_id"))
        if contract is None:
            return self._reject("native_producer_not_enrolled")
        expected = {
            "build_id": obs.build_id, "session_id": obs.session_id,
            "producer_sha256": contract.producer_sha256,
            "binding_contract_sha256": contract.binding_contract_sha256,
            "source_kind": "runtime-binding",
        }
        if contract.build_id != obs.build_id or any(proof.get(key) != value for key, value in expected.items()):
            return self._reject("native_provenance_mismatch")
        binding = proof.get("binding_id")
        if not isinstance(binding, str) or binding not in contract.binding_ids:
            return self._reject("native_binding_not_reviewed")
        raw_state = obs.payload.get("state")
        if not isinstance(raw_state, Mapping):
            raise ProtocolError('semantic state must be an object')
        # Verify the lifetime independently of control fields. A trusted new
        # lifetime must retire old speech even when its first control is invalid.
        state = SemanticState.from_dict({key: raw_state.get(key) for key in
            ('screen_id', 'generation', 'source', 'observed_at')})
        if state.source != "native" or state.observed_at != obs.observed_at:
            return self._reject("native_state_envelope_mismatch")
        if not state.screen_id or state.generation is None:
            return self._reject("native_lifecycle_unknown")
        if proof.get("generation") != state.generation or type(proof.get("generation")) is not int:
            return self._reject("native_generation_proof_mismatch")
        if self._closed_generation is not None and state.generation <= self._closed_generation:
            return self._reject("native_generation_already_closed")
        if self._native_generation is not None:
            if state.generation < self._native_generation:
                return self._reject("native_generation_stale")
            if state.generation == self._native_generation and state.screen_id != self._native_screen:
                self._invalidate_native()
                self._closed_generation = state.generation
                return self._reject("native_screen_changed_without_generation")
        if self._native_producer is not None and self._native_producer != contract.producer_id:
            self._invalidate_native()
            return self._reject('native_focus_producer_conflict')
        self._native_producer = contract.producer_id
        if self._native_generation is None or state.generation > self._native_generation:
            self._invalidate_native()
        self._native_generation, self._native_screen = state.generation, state.screen_id
        try:
            state = SemanticState.from_dict(raw_state)
        except ProtocolError:
            self._invalidate_native()
            raise
        if obs.kind == "semantic_exit":
            if state.visible is not False or state.focused is not False:
                return self._reject("native_exit_not_explicit")
            self._native_generation, self._native_screen = state.generation, state.screen_id
            self._closed_generation = state.generation
            self._invalidate_native()
            return []
        if state.focused is not True or state.visible is not True or state.enabled is None:
            self._invalidate_native()
            return self._reject('native_focus_or_state_unknown')
        for key in ("control_owner", "label_owner"):
            if not isinstance(proof.get(key), str) or not proof[key]:
                self._invalidate_native()
                return self._reject("native_owner_unknown")
        if proof.get("control_id") != state.control_id or not state.control_id:
            self._invalidate_native()
            return self._reject("native_control_proof_mismatch")
        if proof.get("label_sha256") != hashlib.sha256((state.label or "").encode("utf-8")).hexdigest():
            self._invalidate_native()
            return self._reject("native_label_proof_mismatch")
        if state.role not in ROLES or not state.label or state.label.startswith("$"):
            self._invalidate_native()
            return self._reject("native_label_or_role_unknown")
        owners = proof['control_owner'], proof['label_owner']
        if (self._semantic_state is not None and state.control_id == self._semantic_state.control_id
                and self._native_owners != owners):
            self._invalidate_native()
            self._closed_generation = state.generation
            return self._reject('native_owner_changed_without_generation')
        identity = (
            state.screen_id, state.generation, state.control_id, state.role,
            state.label, state.value, state.selected, state.enabled, state.position, state.count,
        )
        self._native_generation, self._native_screen = state.generation, state.screen_id
        self._semantic_state = state
        self._native_owners = owners
        self._catalog._accept_native(obs, state)
        if identity == self._last_native:
            return []
        self._revisions['native'] += 1
        self._last_native = identity
        parts = [state.label, ROLES[state.role]]
        if state.value is not None:
            parts.append(str(state.value))
        if state.selected is True:
            parts.append(pick("선택됨", "selected"))
        if state.enabled is False:
            parts.append(pick("사용할 수 없음", "unavailable"))
        if state.position is not None and state.count is not None:
            parts.append(position_text(state.position, state.count))
        return [self._message(", ".join(parts), FOCUS, f"native:{state.screen_id}:{state.control_id}")]
