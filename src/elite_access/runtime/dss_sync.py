"""Turns live Detailed Surface Scanner (DSS) guidance on with GuiFocus 10 and off when closed."""
from __future__ import annotations

import threading
import time

from ..accessibility import FOCUS
from ..dss_session import DssSessionGuide, is_ring_body_name
from ..exploration_speech import ExplorationSpeech
from ..i18n import pick
from ..ui import UIProvider
from ..ui.dss_polling import DSS_GUI_FOCUS

DSS_UNREAD_SECONDS = 5.0
DSS_COMPLETE_DEDUP_SECONDS = 3.0


class DssSyncMixin:
    _dss_guide = None
    _dss_active = False
    _dss_watched = False
    _dss_read_at = 0.0
    _dss_unread_said = False
    _dss_logged = 0.0
    _dss_state = None
    _dss_speech = None
    _dss_lock = None
    _dss_pending_mapped_rings = None

    def _get_dss_lock(self) -> threading.RLock:
        lock = getattr(self, '_dss_lock', None)
        if lock is None:
            lock = threading.RLock()
            self._dss_lock = lock
        return lock

    def _dss_fallback_body_name(self) -> str | None:
        read_fn = getattr(self, '_read_valid_state', None)
        if callable(read_fn):
            val = read_fn('navigation.destination')
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    def _sync_dss(self, *, gui_focus, in_game: bool, dash_open: bool, foreground: bool) -> None:
        if not isinstance(self.provider, UIProvider):
            return
        want = bool(in_game and gui_focus == DSS_GUI_FOCUS)
        toggle_monitoring: bool | None = None
        with self._get_dss_lock():
            guide = self._dss_guide
            if want and guide is None:
                guide = self._dss_guide = DssSessionGuide()
                pending = self._dss_pending_mapped_rings
                if pending:
                    for ring_name in pending:
                        guide.note_mapped_ring(ring_name)
                    self._dss_pending_mapped_rings = None
            if guide is None:
                return
            if want != self._dss_active:
                self._dss_active = want
                toggle_monitoring = want
                guide.reset()
                self._dss_read_at = time.monotonic()
                self._dss_unread_said = False
                if self._dss_speech is not None:
                    self._drain_queue(self._dss_speech)
            self._dss_watched = want and foreground and not dash_open
            if not self._dss_watched:
                guide.silence()
        if toggle_monitoring is not None:
            set_fn = getattr(self.provider, 'set_dss_monitoring', None)
            if callable(set_fn):
                set_fn(
                    toggle_monitoring,
                    callback=self._on_dss_sample if toggle_monitoring else None,
                )

    def _on_dss_sample(self, native_snap, hud_snap) -> None:
        """Runs on the reader thread so aim stereo/pitch audio tracks input with low latency."""
        with self._get_dss_lock():
            guide = self._dss_guide
            if guide is None or not self._dss_active:
                return
            self._dss_read_at = time.monotonic()
            self._dss_unread_said = False
            fallback = self._dss_fallback_body_name()
            dash_gate = getattr(self, 'dashboard_gate', None)
            dash_open = bool(dash_gate is not None and getattr(dash_gate, 'is_open', False))
            events = guide.update(
                native_snap,
                hud_snap,
                fallback_body_name=fallback,
                dashboard_open=dash_open,
                foreground=self._dss_watched,
            )
            q = self._dss_speech
            if q is not None:
                for key, text in events:
                    q.put((key, text, guide.state().get('body_name') or ''))

    def _poll_dss_speech(self) -> None:
        state_to_log = None
        now = time.monotonic()
        with self._get_dss_lock():
            guide = self._dss_guide
            if self._dss_active and guide is not None and now - self._dss_logged >= 1.0:
                self._dss_logged = now
                state = guide.state()
                if state != self._dss_state:
                    self._dss_state = state
                    state_to_log = state
        if state_to_log is not None:
            self.record('system', 'dss_state', state_to_log)
        self._say_dss_unread()
        if self.engine is None or self._dss_speech is None or self._dss_speech.empty():
            return
        latest: dict[str, str] = {}
        completed_body_name: str | None = None
        while not self._dss_speech.empty():
            key, text, body_name = self._dss_speech.get_nowait()
            if key == 'dss:complete':
                if self._dss_journal_already_completed(body_name):
                    continue
                completed_body_name = body_name or self._dss_fallback_body_name() or ''
            latest[key] = text
        if not latest:
            return
        with self._get_dss_lock():
            if not self._dss_active or self._dss_guide is None:
                return
            snap_state = self._dss_guide.state()
        self.deliver([self.engine.make_message(text, FOCUS, key, scope='status') for key, text in latest.items()])
        if completed_body_name is not None:
            exploration = self._dss_exploration_speech()
            if exploration is not None:
                exploration.note_dss_completed(completed_body_name or snap_state.get('body_name'))
        self.record('system', 'dss_guide', {'spoken': latest, **snap_state, 'at': time.monotonic()})

    def _dss_exploration_speech(self) -> ExplorationSpeech | None:
        feedback = getattr(getattr(self, 'controller', None), '_ship_feedback', None)
        exploration = getattr(feedback, 'exploration', None)
        return exploration if isinstance(exploration, ExplorationSpeech) else None

    def _dss_journal_already_completed(self, body_name: str) -> bool:
        exploration = self._dss_exploration_speech()
        if exploration is None:
            return False
        last = getattr(exploration, 'last_saa_body', None)
        if not last:
            return False
        last_name, last_at = last
        if time.monotonic() - last_at > DSS_COMPLETE_DEDUP_SECONDS:
            return False
        return (not body_name) or (last_name.casefold() == body_name.casefold())

    def _say_dss_unread(self) -> None:
        now = time.monotonic()
        elapsed: float | None = None
        with self._get_dss_lock():
            if not self._dss_active or not self._dss_watched:
                self._dss_read_at = now
            elif self.engine is not None and not self._dss_unread_said and now - self._dss_read_at >= DSS_UNREAD_SECONDS:
                self._dss_unread_said = True
                elapsed = round(now - self._dss_read_at, 1)
        if elapsed is not None:
            self.deliver([self.engine.make_message(
                pick(
                    '지표면 스캐너를 읽을 수 없어 안내가 없습니다.',
                    'The surface scanner cannot be read, so there is no guidance.',
                ),
                FOCUS,
                'dss:unread',
                scope='status',
            )])
            self.record('system', 'dss_unread', {'seconds': elapsed})

    def _on_dss_journal_complete(self, payload: dict) -> None:
        with self._get_dss_lock():
            guide = self._dss_guide
            body = payload.get('BodyName') if isinstance(payload.get('BodyName'), str) else None
            probes = payload.get('ProbesUsed') if type(payload.get('ProbesUsed')) is int else None
            eff = payload.get('EfficiencyTarget') if type(payload.get('EfficiencyTarget')) is int else None
            if guide is None:
                if body and is_ring_body_name(body):
                    pending = self._dss_pending_mapped_rings
                    if pending is None:
                        pending = self._dss_pending_mapped_rings = []
                    if body not in pending:
                        if len(pending) >= 64:
                            pending.pop(0)
                        pending.append(body)
                return
            if not self._dss_active:
                if body and is_ring_body_name(body):
                    guide.note_mapped_ring(body)
                return
            guide.on_saa_scan_complete(body, probes, eff)

    def _try_dss_hotkey(self, action: str) -> bool:
        if action == 'angle':
            return self._try_dss_angle_hotkey()
        if action == 'next_target':
            return self._try_dss_next_target_hotkey()
        if action == 'summary':
            return self._try_dss_summary_hotkey()
        return False

    def _try_dss_summary_hotkey(self) -> bool:
        if not self._dss_active or self.engine is None:
            return False
        with self._get_dss_lock():
            guide = self._dss_guide
            if guide is None or not self._dss_active:
                return False
            text = guide.format_summary()
        self.deliver([self.engine.make_message(text, 55, f'dss:summary:{time.monotonic_ns()}', scope='hud_query')])
        self.record('system', 'dss_summary_read', {'text': text})
        return True

    def _try_dss_angle_hotkey(self) -> bool:
        if not self._dss_active or self.engine is None:
            return False
        with self._get_dss_lock():
            guide = self._dss_guide
            if guide is None or not self._dss_active:
                return False
            text = guide.format_aim_readout()
        self.deliver([self.engine.make_message(text, 55, f'dss:angle:{time.monotonic_ns()}', scope='hud_query')])
        self.record('system', 'dss_angle_read', {'text': text})
        return True

    def _try_dss_next_target_hotkey(self) -> bool:
        if not self._dss_active or self.engine is None:
            return False
        with self._get_dss_lock():
            guide = self._dss_guide
            if guide is None or not self._dss_active:
                return False
            text = guide.cycle_next_target()
        self.deliver([self.engine.make_message(text, 55, f'dss:next_target:{time.monotonic_ns()}', scope='hud_query')])
        self.record('system', 'dss_next_target', {'text': text})
        return True

    def _close_dss(self) -> None:
        provider = getattr(self, 'provider', None)
        if isinstance(provider, UIProvider):
            set_fn = getattr(provider, 'set_dss_monitoring', None)
            if callable(set_fn):
                try:
                    set_fn(False, callback=None)
                except Exception:
                    pass
        with self._get_dss_lock():
            guide, self._dss_guide, self._dss_active = self._dss_guide, None, False
            self._dss_pending_mapped_rings = None
            if guide is not None:
                try:
                    guide.close()
                except Exception:
                    pass
            if self._dss_speech is not None:
                self._drain_queue(self._dss_speech)
