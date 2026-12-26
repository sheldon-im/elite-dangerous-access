"""UIProvider speech message lifecycle, repeat formatting, and hub snapshot summaries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time

from ..protocol import SpeechLease, SpeechMessage
from .collector_loader import _root_hub_mod, _ship_state_hub_mod


class MessagesMixin:
    def poll(self) -> list:
        return []

    def poll_messages(self, *, verified_only: bool = False) -> list[SpeechMessage]:
        with self._lock:
            self._sync_input_locked()
            msg = self._pending
            self._pending = None
            if msg is not None and self.message_is_current(msg):
                return [msg]
            return []

    def repeat_messages(self) -> list[SpeechMessage]:
        from native.scaleform.focus_format import format_ui_focus
        with self._lock:
            self._sync_input_locked()
            snap = self._current_snapshot
            if (snap is None or self._current_completed_ns is None
                    or not self._input_allows_locked(self._current_stamp)
                    or not 0 <= time.monotonic_ns() - self._current_completed_ns <= self.MAX_CURRENT_AGE_NS):
                return []
            text = format_ui_focus(snap, full=True)
            if not text:
                return []
            if self._ui_root_usable_locked(getattr(snap, 'root_class', None), time.monotonic_ns()):
                try:
                    text = _root_hub_mod().enrich_focus_text_from_ui_root(
                        snap,
                        self._last_ui_root_snapshot,
                        text,
                        prev_obs=None,
                    )
                except Exception:
                    pass
            self._seq += 1
            now = datetime.now(timezone.utc)
            lease = SpeechLease(
                self._context.build_id,
                self._context.session_id,
                self._context.generation,
                'current_menu',
                self._seq,
                now.isoformat(),
                (now + timedelta(seconds=5)).isoformat(),
            )
            msg = SpeechMessage(text, 50, f'ui_focus:{self._run_id}:{self._seq}:repeat', lease=lease)
            self._current_message = msg
            return [msg] if self.message_is_current(msg) else []

    def current_review_snapshot(self):
        """Return the active UI focus snapshot for non-focusable review surfaces.

        Falls back to ``_prev_announced`` while a key press (including Left Alt) briefly clears
        ``_current_snapshot``, but returns ``None`` once cockpit UI absence is confirmed or the
        '/' dashboard is open.
        """
        with self._lock:
            if self._paused_for_dashboard:
                return None
            if (self._current_snapshot is None
                    and getattr(self, '_gui_focus', None) is None
                    and getattr(self, '_cockpit_ui_absent_confirmed', False)):
                return None
            return self._current_snapshot or self._prev_announced

    def current_details_text(self) -> str | None:
        """Return the facts and description of the External Panel's open Details pop-up."""
        from native.scaleform.labels import POPUP_LABELS
        snap = self.current_review_snapshot()
        if (snap is None
                or getattr(snap, 'root_class', None) != 'CockpitExternalPanelApp'
                or getattr(snap, 'popup_label', None) != POPUP_LABELS['InfoPopup']):
            return None
        return getattr(snap, 'description', None)

    def current_reader_lines(self) -> str | tuple[str, ...] | None:
        """What Left Alt and the arrows read here: the open Details text, the Fire Groups summary or a mission."""
        details = self.current_details_text()
        if details:
            return details
        with self._lock:
            snap = self._current_snapshot or self._prev_announced
            if snap is None or self._paused_for_dashboard:
                return None
            return getattr(snap, 'reader_lines', None) or None

    def message_is_current(self, message: SpeechMessage) -> bool:
        with self._lock:
            self._sync_input_locked()
            if (message is None or message is not self._current_message
                    or self._cancel.is_set() or self._host_stop is None or self._host_stop.is_set()
                    or self._paused_for_dashboard or self._current_snapshot is None
                    or self._current_completed_ns is None
                    or not self._input_allows_locked(self._current_stamp)):
                return False
            age_ns = time.monotonic_ns() - self._current_completed_ns
            return 0 <= age_ns <= self.MAX_CURRENT_AGE_NS

    def message_press_seq(self, message: SpeechMessage) -> int | None:
        """Return the ``_UIInputStamp.press_seq`` for ``message`` when it is still current."""
        with self._lock:
            if message is None or message is not self._current_message:
                return None
            stamp = self._current_stamp
            seq = getattr(stamp, 'press_seq', None)
            return seq if type(seq) is int else None

    def _rollback_started_locked(self, message: SpeechMessage) -> None:
        if message is None or message is not self._last_started_message:
            return
        if self._announced_sig == self._last_started_sig:
            if self._last_started_rollback is not None:
                (
                    self._announced_sig,
                    self._prev_announced,
                    self._prev_announced_ui_root,
                ) = self._last_started_rollback
            else:
                self._announced_sig = None
        self._pre_start_announced = None
        self._last_started_message = None
        self._last_started_sig = None
        self._last_started_rollback = None
        self._last_started_mono = 0.0

    def message_started(self, message: SpeechMessage) -> None:
        with self._lock:
            if message is self._current_message and self._current_snapshot is not None:
                if not message.key.startswith('ui_root_header:'):
                    rollback = (
                        self._announced_sig,
                        self._prev_announced,
                        self._prev_announced_ui_root,
                    )
                    self._pre_start_announced = rollback
                    self._last_started_message = message
                    self._last_started_sig = self._current_snapshot.signature
                    self._last_started_rollback = rollback
                    self._last_started_mono = time.monotonic()
                    self._announced_sig = self._current_snapshot.signature
                    self._prev_announced = self._current_snapshot
                    self._prev_announced_ui_root = self._current_ui_root
                if self._pending is message:
                    self._pending = None

    def message_interrupted(self, message: SpeechMessage) -> None:
        """Roll back ``_announced_sig`` if an async focus utterance was stopped before being heard."""
        with self._lock:
            if (message is None
                    or message is not self._last_started_message
                    or message.key.startswith('ui_root_header:')):
                return
            if (time.monotonic() - self._last_started_mono) <= 0.18:
                self._rollback_started_locked(message)

    def message_finished(self, message: SpeechMessage, result: dict, cleanup_verified: bool) -> None:
        with self._lock:
            if message is self._current_message:
                if message.key.startswith('ui_root_header:'):
                    if not cleanup_verified or result.get('outcome') != 'completed':
                        if self._last_outfitting_header_text == message.text:
                            self._outfitting_header_announced = False
                elif cleanup_verified and result.get('outcome') == 'completed' and self._current_snapshot is not None:
                    self._announced_sig = self._current_snapshot.signature
                    self._prev_announced = self._current_snapshot
                    self._prev_announced_ui_root = self._current_ui_root
                    self._pre_start_announced = None
                elif not cleanup_verified or result.get('outcome') != 'completed':
                    if message is self._last_started_message:
                        self._rollback_started_locked(message)
                    elif self._pre_start_announced is not None:
                        (
                            self._announced_sig,
                            self._prev_announced,
                            self._prev_announced_ui_root,
                        ) = self._pre_start_announced
                        self._pre_start_announced = None
                    elif (self._current_snapshot is not None
                          and self._announced_sig == self._current_snapshot.signature):
                        self._announced_sig = None
                if self._pending is message:
                    self._pending = None
                self._current_message = None
            elif (not cleanup_verified or result.get('outcome') != 'completed') and not message.key.startswith('ui_root_header:'):
                # Input arrival may have cleared _current_message while keeping history before
                # the worker reported cancellation/failure; avoid poisoning _announced_sig.
                self._rollback_started_locked(message)

    def drain_records(self) -> list[dict]:
        with self._lock:
            items = list(self._records)
            self._records.clear()
            return items

    def latest_native_status_dict(self, *, max_age_s: float = 4.0) -> tuple[dict, int] | None:
        """Return latest direct-memory StatusManager dict if fresher than ``max_age_s``."""
        with self._lock:
            snap = self._last_native_status
            ts = self._last_native_status_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap.to_status_dict(), ts
        return None

    def latest_outfitting_root(self, *, max_age_s: float = 2.0):
        """Return latest direct-memory DataStore+Localisation OutfittingRootView if fresh."""
        with self._lock:
            view = self._last_outfitting_root
            ts = self._last_outfitting_root_ns
        if view is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return view
        return None

    def request_ship_state_snapshot(self, *, timeout: float = 0.5):
        """Request one fresh unified ShipStateSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._ship_state_read_seq
            self._ship_state_done_event.clear()
            self._ship_state_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._ship_state_done_event.wait(timeout):
            return self.latest_ship_state_snapshot(max_age_s=6.0)
        with self._lock:
            if self._ship_state_read_seq <= start_seq:
                return self.latest_ship_state_snapshot(max_age_s=6.0)
            return self._last_ship_state_snapshot

    def latest_ship_state_snapshot(self, *, max_age_s: float = 6.0):
        """Return latest centralized ShipStateSnapshot if fresher than ``max_age_s``."""
        with self._lock:
            snap = self._last_ship_state_snapshot
            ts = self._last_ship_state_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def format_ship_telemetry_summary(self, *, max_age_s: float = 6.0, lang: str | None = None) -> str | None:
        """Format live ShipStateHub telemetry summary (heat, fuel+burn, cargo, speed, warnings)."""
        snap = self.latest_ship_state_snapshot(max_age_s=max_age_s)
        if snap is None:
            return None
        text = _ship_state_hub_mod().format_ship_telemetry_summary(snap, lang=lang)
        return text or None

    def request_ui_root_snapshot(self, *, timeout: float = 0.6, include_powerplay: bool = False):
        """Request one fresh unified UIRootSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._ui_root_read_seq
            self._ui_root_req_powerplay = bool(include_powerplay)
            self._ui_root_done_event.clear()
            self._ui_root_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._ui_root_done_event.wait(timeout):
            return self.latest_ui_root_snapshot(max_age_s=5.0)
        with self._lock:
            if self._ui_root_read_seq <= start_seq:
                return self.latest_ui_root_snapshot(max_age_s=5.0)
            return self._last_ui_root_snapshot

    def current_ui_root_snapshot(self):
        """Return the UIRootSnapshot bound to the active screen while it stays mounted.

        Mirrors ``current_review_snapshot()`` across transient key-press windows
        (such as ``Left Alt``) where ``_current_snapshot`` and ``_current_ui_root``
        are cleared with ``keep_history=True``, while returning ``None`` when the
        '/' dashboard is open or cockpit UI absence is confirmed.
        """
        with self._lock:
            if self._paused_for_dashboard:
                return None
            if (self._current_snapshot is None
                    and getattr(self, '_gui_focus', None) is None
                    and getattr(self, '_cockpit_ui_absent_confirmed', False)):
                return None
            if self._current_ui_root is not None:
                return self._current_ui_root
            active_snap = self._current_snapshot or self._prev_announced
            cur_root = getattr(active_snap, 'root_class', None)
            if (self._last_ui_root_snapshot is not None
                    and cur_root is not None
                    and self._last_ui_root_class == cur_root):
                return self._last_ui_root_snapshot
            if self._current_snapshot is None and self._prev_announced_ui_root is not None:
                return self._prev_announced_ui_root
            return None

    def latest_ui_root_snapshot(self, *, max_age_s: float = 5.0, full_only: bool = False):
        """Return latest centralized UIRootSnapshot if fresher than ``max_age_s``."""
        with self._lock:
            snap = self._last_ui_root_snapshot
            ts = self._last_ui_root_ns
            is_full = self._last_ui_root_is_full
        if snap is None or ts is None:
            return None
        if full_only and not is_full:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def format_active_ui_summary(self, *, max_age_s: float = 5.0, lang: str | None = None) -> str | None:
        """Format the active UI root context summary via the centralized UIRootHub."""
        snap = self.latest_ui_root_snapshot(max_age_s=max_age_s)
        if snap is None:
            return self.format_outfitting_root_summary(max_age_s=max_age_s, lang=lang)
        with self._lock:
            cur_root = getattr(self._current_snapshot, 'root_class', None)
        return _root_hub_mod().format_ui_root_context_summary(snap, active_root_class=cur_root, lang=lang)

    def format_outfitting_root_summary(self, *, max_age_s: float = 2.0, lang: str | None = None) -> str | None:
        """Format live DataStore-backed Outfitting header summary (ship, credits, rebuy, stored)."""
        view = self.latest_outfitting_root(max_age_s=max_age_s)
        if view is None:
            return None
        return _root_hub_mod().format_outfitting_header(view, lang=lang)
