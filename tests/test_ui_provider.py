"""Unit tests for the unified UIProvider."""
from __future__ import annotations

from pathlib import Path
import threading
import time
import unittest

from elite_access.i18n import use_language
from elite_access.product_provider import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.ui import UIProvider
from native.hubs.scaleform.models import UIFocusSnapshot


CONTEXT = ProductContext('a' * 64, 'unified-ui-test', 1, 11, 123456, 'C:/synthetic/Game.exe')
CLOSED = ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')


class _FakeReader:
    def __init__(self, items):
        self.items = list(items)
        self.idx = 0

    def read_focus(self, context, *, gui_focus):
        if not self.items:
            return None
        cur = self.items[min(self.idx, len(self.items) - 1)]
        if self.idx < len(self.items) - 1:
            self.idx += 1
        return (None if cur is None else (cur, time.monotonic_ns()))

    def close(self):
        return CLOSED


class UIProviderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(use_language('ko'))

    def test_publishes_main_menu_then_cockpit_and_pauses_for_dashboard(self):
        s0 = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='메인 메뉴',
            section_name=None, section_label=None, popup_label=None,
            control_name='continue', control_class='HomeButton', texts=('Continue',),
        )
        s1 = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='메인 메뉴',
            section_name=None, section_label=None, popup_label=None,
            control_name='options', control_class='HomeButton', texts=('Options',),
        )
        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _FakeReader([s0, s1]),
        )
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(2.0))
            m0 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m0], ['메인 메뉴, Continue'])
            self.assertTrue(provider.message_is_current(m0[0]))
            provider.message_started(m0[0])
            provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)

            provider.publication_ready.clear()
            self.assertTrue(provider.publication_ready.wait(2.0))
            m1 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m1], ['Options'])
            provider.message_started(m1[0])

            rep = provider.repeat_messages()
            self.assertEqual([m.text for m in rep], ['메인 메뉴, Options'])
            self.assertTrue(provider.message_is_current(rep[0]))

            # Opening '/' dashboard invalidates active UI message immediately.
            provider.set_gui_focus(None, paused_for_dashboard=True)
            self.assertFalse(provider.message_is_current(rep[0]))
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_transient_none_does_not_repeat_item_or_header(self):
        s0 = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitInternalPanelApp', screen_label='내부 패널',
            section_name='HomePanel', section_label='홈', popup_label=None,
            control_name='squadrons', control_class='ButtonWithNotification', texts=('Squadrons',),
            gui_focus=1,
        )
        s1 = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitInternalPanelApp', screen_label='내부 패널',
            section_name='HomePanel', section_label='홈', popup_label=None,
            control_name='holome', control_class='ButtonWithNotification', texts=('Holo-Me',),
            gui_focus=1,
        )
        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _FakeReader([s0, None, s0, s1]),
        )
        provider.IDLE_POLL_SECONDS = 0.02
        provider.ABSENT_POLL_SECONDS = 0.02
        provider.set_gui_focus(1)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(2.0))
            m0 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m0], ['내부 패널, 홈, Squadrons'])
            provider.message_started(m0[0])
            provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)

            provider.publication_ready.clear()
            self.assertTrue(provider.publication_ready.wait(2.0))
            m1 = provider.poll_messages(verified_only=True)
            # Transient None did NOT repeat Squadrons or repeat '내부 패널, 홈'.
            self.assertEqual([m.text for m in m1], ['Holo-Me'])
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_on_demand_hud_telemetry_request_works_even_while_paused_for_dashboard(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot

        hud_snap = HudTelemetrySnapshot(
            speed_text='142',
            throttle_desired=0.7,
            heat_text='38%',
            shield_text='100%',
            hull_text='100%',
            target_name='Coelho Station',
            target_distance='4.15km',
            validated=True,
        )

        class _HudReader(_FakeReader):
            def read_hud(self, context):
                return hud_snap, time.monotonic_ns()

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _HudReader([]),
        )
        provider.set_gui_focus(None, paused_for_dashboard=True)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            got = provider.request_hud_snapshot(timeout=1.5)
            self.assertEqual(got, hud_snap)
            self.assertEqual(provider.latest_hud_snapshot(), hud_snap)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_session_pruning_keeps_recent_sessions_bounded(self):
        import os
        import tempfile
        from elite_access.runtime import _prune_old_sessions

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx in range(15):
                d = root / f'sess-{idx:02d}'
                d.mkdir()
                (d / 'observations.jsonl').write_text('x', encoding='utf-8')
                t = 1_700_000_000 + idx * 10
                os.utime(d, (t, t))
            _prune_old_sessions(root, current_session_id='sess-14', keep_latest=5)
            remaining = sorted(p.name for p in root.iterdir() if p.is_dir())
            self.assertEqual(remaining, ['sess-10', 'sess-11', 'sess-12', 'sess-13', 'sess-14'])

    def test_compass_streaming_continues_while_steering_keys_are_held(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.scaleform.models import CompassSnapshot

        compass_snap = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.25, 0.968, 0.0), azimuth_deg=14.5, elevation_deg=0.0,
            off_axis_deg=14.5, aligned=False, validated=True,
        )
        received = []
        done = threading.Event()

        class _CompassReader(_FakeReader):
            def read_compass(self, context):
                return compass_snap, time.monotonic_ns()

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        # Hold steering key 'I' down -> can_observe() is False, is_foreground_active() is True
        gate.event(ord('I'), True)
        self.assertFalse(gate.can_observe())
        self.assertTrue(gate.is_foreground_active())

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _CompassReader([]),
        )
        provider.COMPASS_POLL_SECONDS = 0.015
        provider.bind_input_gate(gate)

        def _on_compass(snap):
            received.append(snap)
            if len(received) >= 3:
                done.set()

        provider.set_compass_streaming(True, callback=_on_compass)

        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            self.assertTrue(done.wait(1.5), 'compass must keep streaming while steering keys are held')
            self.assertGreaterEqual(len(received), 3)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_mid_read_abort_restarts_immediately_and_settle_retries_catch_late_focus(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.scaleform.models import UIReadAborted

        s_old = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='nav', section_label='내비게이션', popup_label=None,
            control_name=None, control_class='LocationRow', texts=('Nav Beacon',), focused_index=0,
        )
        s_new = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='nav', section_label='내비게이션', popup_label=None,
            control_name=None, control_class='LocationRow', texts=('Coelho Station',), focused_index=1,
        )

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)

        calls = {'count': 0, 'aborted': 0}
        first_published = threading.Event()

        class _RapidNavReader(_FakeReader):
            def read_focus(self, context, *, gui_focus, should_abort=None):
                calls['count'] += 1
                n = calls['count']
                if n == 1:
                    return s_old, time.monotonic_ns()
                if n == 2:
                    # Simulate a new key arriving mid-read -> should_abort triggers UIReadAborted.
                    gate.event(ord('S'), True)
                    gate.event(ord('S'), False)
                    if callable(should_abort) and should_abort():
                        calls['aborted'] += 1
                        raise UIReadAborted()
                    return s_old, time.monotonic_ns()
                if n in (3, 4, 5):
                    # Simulate 3 frames of Scaleform scroll animation still showing old focus.
                    return s_old, time.monotonic_ns()
                # Frame 4 after keyup: focus settles on new item!
                return s_new, time.monotonic_ns()

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _RapidNavReader([]),
        )
        provider.IDLE_POLL_SECONDS = 0.2
        provider.SETTLE_POLL_SECONDS = 0.01
        provider.bind_input_gate(gate)
        provider.set_gui_focus(2)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(1.5))
            m0 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m0], ['외부 패널, 내비게이션, Nav Beacon, 1번째'])
            provider.message_started(m0[0])
            provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)
            first_published.set()

            # Trigger rapid key tap (triggers call #2 -> UIReadAborted -> calls #3..#6 settle -> Coelho Station)
            provider.publication_ready.clear()
            gate.event(ord('S'), True)
            gate.event(ord('S'), False)
            self.assertTrue(provider.publication_ready.wait(1.5), 'settled focus after abort must publish quickly')
            m1 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m1], ['Coelho Station, 2번째'])
            self.assertGreaterEqual(calls['aborted'], 1)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_transient_none_uses_settle_retries_instead_of_absent_stall(self):
        from elite_access.input_observation import InputEpochGate

        s0 = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='메인 메뉴',
            section_name=None, section_label=None, popup_label=None,
            control_name='continue', control_class='HomeButton', texts=('Continue',),
        )
        s1 = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='메인 메뉴',
            section_name=None, section_label=None, popup_label=None,
            control_name='options', control_class='HomeButton', texts=('Options',),
        )
        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)

        class _TransientNoneReader(_FakeReader):
            def __init__(self):
                super().__init__([])
                self.phase = 0

            def read_focus(self, context, *, gui_focus, should_abort=None):
                self.phase += 1
                if self.phase == 1:
                    return s0, time.monotonic_ns()
                if self.phase in (2, 3):
                    return None
                return s1, time.monotonic_ns()

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _TransientNoneReader(),
        )
        provider.IDLE_POLL_SECONDS = 2.0
        provider.ABSENT_POLL_SECONDS = 5.0
        provider.SETTLE_POLL_SECONDS = 0.01
        provider.bind_input_gate(gate)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(1.5))
            m0 = provider.poll_messages(verified_only=True)
            provider.message_started(m0[0])
            provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)

            provider.publication_ready.clear()
            t0 = time.monotonic()
            gate.event(ord('S'), True)
            gate.event(ord('S'), False)
            # Must retry at SETTLE_POLL_SECONDS (0.01s), NOT ABSENT_POLL_SECONDS (5.0s).
            self.assertTrue(provider.publication_ready.wait(1.0), 'transient None after keypress must not stall at ABSENT_POLL_SECONDS')
            self.assertLess(time.monotonic() - t0, 1.0)
            m1 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m1], ['Options'])
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_hud_cache_isolates_topics_and_hud_monitor_uses_single_attempt(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot

        speed_snap = HudTelemetrySnapshot(speed_text='120', validated=True)
        all_snap = HudTelemetrySnapshot(
            speed_text='125', target_name='Coelho Station', target_distance='2.0km', validated=True,
        )
        seen_calls = []

        class _TopicHudReader(_FakeReader):
            def read_hud(self, context, *, topic='all', max_attempts=3):
                seen_calls.append((topic, max_attempts))
                if topic == 'speed':
                    return speed_snap, time.monotonic_ns()
                if topic == 'distance':
                    return None
                return all_snap, time.monotonic_ns()

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _TopicHudReader([]),
        )
        provider.set_gui_focus(None, paused_for_dashboard=True)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            self.assertEqual(provider.request_hud_snapshot(topic='speed', timeout=1.5), speed_snap)
            # Distance read returns None: must NOT return the cached 'speed' snapshot!
            self.assertIsNone(provider.request_hud_snapshot(topic='distance', timeout=1.5))
            self.assertEqual(provider.latest_hud_snapshot(topic='speed'), speed_snap)
            self.assertIsNone(provider.latest_hud_snapshot(topic='distance'))
            # 'all' snapshot is a valid superset fallback for narrower topics.
            self.assertEqual(provider.request_hud_snapshot(topic='all', timeout=1.5), all_snap)
            self.assertEqual(provider.latest_hud_snapshot(topic='distance'), all_snap)

            # Background hud_monitor should call read_hud with max_attempts=1.
            provider.set_gui_focus(None, paused_for_dashboard=False)
            provider.set_hud_monitoring(True, callback=lambda _s: None, interval_s=0.5)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if ('distance', 1) in seen_calls:
                    break
                time.sleep(0.01)
            self.assertIn(('distance', 1), seen_calls)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_failed_speech_restores_announced_sig_for_retry(self):
        s0 = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='메인 메뉴',
            section_name=None, section_label=None, popup_label=None,
            control_name='continue', control_class='HomeButton', texts=('Continue',),
        )
        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _FakeReader([s0]),
        )
        provider.IDLE_POLL_SECONDS = 0.02
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(1.5))
            m0 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m0], ['메인 메뉴, Continue'])
            provider.message_started(m0[0])
            # Simulate transient NVDA failure -> _announced_sig must NOT stay stuck!
            provider.message_finished(m0[0], {'outcome': 'failed', 'status_code': 1}, False)

            provider.publication_ready.clear()
            self.assertTrue(provider.publication_ready.wait(1.5), 'failed item must be re-emitted on next poll')
            m1 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m1], ['메인 메뉴, Continue'])
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_held_key_repeats_do_not_wake_host_check_until_release(self):
        from elite_access.input_observation import InputEpochGate

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        host_calls = []

        def host_check(ctx, _h):
            host_calls.append(time.monotonic())
            return HostContextProof(ctx, 'tok', True, True)

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=host_check,
            _reader_factory=lambda _proj: _FakeReader([]),
        )
        provider.bind_input_gate(gate)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            gate.event(ord('I'), True)
            time.sleep(0.05)
            before = len(host_calls)
            # Fire 30 OS auto-repeat KEY_DOWN events while 'I' stays held.
            for _ in range(30):
                gate.event(ord('I'), True)
                time.sleep(0.002)
            delta = len(host_calls) - before
            # Should not wake _host() on every repeat (at most 1-2 periodic ticks).
            self.assertLessEqual(delta, 3)
        finally:
            gate.event(ord('I'), False)
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_latest_hud_snapshot_returns_newer_all_over_older_narrow_topic(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot

        older_speed = HudTelemetrySnapshot(speed_text='100', validated=True)
        newer_all = HudTelemetrySnapshot(speed_text='150', target_name='Coelho Station', validated=True)
        newer_speed = HudTelemetrySnapshot(speed_text='180', validated=True)

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _FakeReader([]),
        )
        now = time.monotonic_ns()
        with provider._lock:
            provider._hud_cache['speed'] = (older_speed, now - 500_000_000)
            provider._hud_cache['all'] = (newer_all, now - 100_000_000)
        # Newer 'all' snapshot must win over older narrow 'speed' snapshot.
        self.assertEqual(provider.latest_hud_snapshot(topic='speed'), newer_all)

        # Conversely, a newer narrow 'speed' snapshot wins over an older 'all' snapshot.
        with provider._lock:
            provider._hud_cache['speed'] = (newer_speed, now - 50_000_000)
        self.assertEqual(provider.latest_hud_snapshot(topic='speed'), newer_speed)

    def test_compass_streaming_wakes_immediately_on_foreground_even_without_neutral(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.scaleform.models import CompassSnapshot

        compass_snap = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.1, 0.995, 0.0), azimuth_deg=5.7, elevation_deg=0.0,
            off_axis_deg=5.7, aligned=False, validated=True,
        )
        got = threading.Event()

        class _CmpReader(_FakeReader):
            def read_compass(self, context):
                return compass_snap, time.monotonic_ns()

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(False)

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _CmpReader([]),
        )
        provider.bind_input_gate(gate)
        provider.set_compass_streaming(True, callback=lambda _s: got.set())
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            time.sleep(0.03)
            self.assertFalse(got.is_set())
            # Foreground becomes active WITHOUT neutral armed (e.g. steering key already held) ->
            # can_observe() is False, is_foreground_active() is True, compass must resume immediately!
            t0 = time.monotonic()
            gate.foreground(True, neutral=False)
            self.assertFalse(gate.can_observe())
            self.assertTrue(gate.is_foreground_active())
            self.assertTrue(got.wait(0.5))
            self.assertLess(time.monotonic() - t0, 0.12)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_ship_computer_monitoring_tracks_log_index_and_on_demand_request(self):
        from native.hubs.scaleform.models import ShipComputerSnapshot

        seen_indices: list[int | None] = []
        delivered: list[ShipComputerSnapshot] = []
        got = threading.Event()

        class _SCReader(_FakeReader):
            def __init__(self):
                super().__init__([])
                self.n = 0

            def read_ship_computer(self, context, *, last_log_index=None, max_attempts=2):
                seen_indices.append(last_log_index)
                self.n += 1
                idx = 10 + self.n
                snap = ShipComputerSnapshot(
                    log_last_index=idx,
                    new_log_entries=(f'msg-{self.n}',),
                    validated=True,
                )
                return snap, time.monotonic_ns()

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _SCReader(),
        )
        provider.IDLE_POLL_SECONDS = 0.02
        provider.ABSENT_POLL_SECONDS = 0.02

        def _on_sc(snap):
            delivered.append(snap)
            if len(delivered) >= 2:
                got.set()

        provider.set_ship_computer_monitoring(True, callback=_on_sc, interval_s=0.4)
        # Override floor for fast deterministic test
        with provider._lock:
            provider._sc_monitor_interval_s = 0.02

        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            self.assertTrue(got.wait(1.5))
            self.assertIsNone(seen_indices[0])
            self.assertEqual(seen_indices[1], 11)
            snap_req = provider.request_ship_computer_snapshot(timeout=0.5)
            self.assertIsNotNone(snap_req)
            self.assertGreaterEqual(snap_req.log_last_index, 12)
            # On-demand read also routed through FIFO callback so no alerts are dropped.
            self.assertIn(snap_req, delivered)
            provider.reset_ship_computer_state()
            self.assertIsNone(provider._sc_last_log_index)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_set_gui_focus_accepts_panels_maps_orrery_and_codex(self):
        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: None,
        )
        for focus in range(1, 12):
            provider.set_gui_focus(focus)
            self.assertEqual(provider._gui_focus, focus)
        for cleared in (0, None, -1, 12, 99):
            provider.set_gui_focus(cleared)
            self.assertIsNone(provider._gui_focus)

        # _on_map_canvas stays alive across MapUIApp modes (6, 7, 8) and resets on exit.
        from types import SimpleNamespace
        provider.set_gui_focus(6)
        provider._current_snapshot = SimpleNamespace(screen_kind='map_ui', gui_focus=6)
        provider._on_map_canvas = True
        provider.set_gui_focus(7)
        self.assertTrue(provider._on_map_canvas)
        provider.set_gui_focus(8)
        self.assertTrue(provider._on_map_canvas)
        provider.set_gui_focus(0)
        self.assertFalse(provider._on_map_canvas)

    def test_status_text_resolves_ko_and_en_dynamically(self):
        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: None,
        )
        with use_language('ko'):
            self.assertIn('통합 Scaleform UI 핸들러', provider.status()['text'])
        with use_language('en'):
            self.assertIn('Unified Scaleform UI handler', provider.status()['text'])

    def test_orbital_monitoring_and_on_demand_request(self):
        from native.hubs.scaleform.models import OrbitalHudSnapshot

        delivered = []
        calls = []

        class _OrbitalReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return None

            def read_orbital(self, context, *, fast_attitude=False, max_attempts=2):
                calls.append((fast_attitude, max_attempts))
                snap = OrbitalHudSnapshot(
                    active=True,
                    pitch_deg=-10.5,
                    roll_deg=176.7,
                    heading_deg=40.0,
                    altitude_text=None if fast_attitude else '165m',
                    gravity_g=None if fast_attitude else 0.41,
                    validated=True,
                )
                return snap, time.monotonic_ns()

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _OrbitalReader(),
        )
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            provider.set_orbital_monitoring(True, callback=delivered.append, interval_s=0.08)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and len(delivered) < 2:
                time.sleep(0.02)
            self.assertGreaterEqual(len(delivered), 2)
            # First periodic read is full (fast_attitude=False), subsequent fast reads use fast_attitude=True
            self.assertEqual(calls[0][0], False)
            self.assertTrue(any(fast for fast, _ in calls[1:]))

            full_req = provider.request_orbital_snapshot(timeout=0.6)
            self.assertIsNotNone(full_req)
            self.assertEqual(full_req.altitude_text, '165m')
            self.assertEqual(full_req.gravity_g, 0.41)
            self.assertIs(provider.latest_orbital_snapshot(full_only=True), full_req)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_docking_monitoring_and_on_demand_request(self):
        from native.hubs.ship_state.bridges.docking import DockingPadSnapshot

        delivered = []
        calls = []

        class _DockingReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return None

            def read_docking_pad(self, context, *, read_component_when_inactive=False):
                calls.append(read_component_when_inactive)
                snap = DockingPadSnapshot(
                    mode=2,
                    active=True,
                    docked_native=False,
                    phase=5,
                    is_aligned=True,
                    orient_error=0.05,
                    aux_metric=0.0,
                    pad_x=0.4,
                    pad_y=3.2,
                    pad_z=-0.8,
                    pad_w=0.0,
                    ctrl_addr=0x200000,
                    comp_addr=0x300000,
                )
                return snap, time.monotonic_ns()

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _DockingReader(),
        )
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            provider.set_docking_monitoring(True, callback=delivered.append, interval_s=0.08)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and len(delivered) < 2:
                time.sleep(0.02)
            self.assertGreaterEqual(len(delivered), 2)
            req = provider.request_docking_snapshot(timeout=0.6)
            self.assertIsNotNone(req)
            self.assertTrue(req.active)
            self.assertTrue(req.is_aligned)
            self.assertIs(provider.latest_docking_snapshot(), req)
            self.assertIn(True, calls)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_combat_and_survival_monitoring_and_on_demand_requests(self):
        from native.hubs.scaleform.models import (
            CombatHudSnapshot,
            SurvivalHudSnapshot,
            ToastNotification,
            WeaponSlotSnapshot,
        )

        delivered = []

        class _CSReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return None

            def read_combat_hud(self, context):
                snap = CombatHudSnapshot(
                    hardpoints=(
                        WeaponSlotSnapshot(
                            name='Pulse Laser',
                            side='lhs',
                            is_utility=False,
                            status_code=6,
                            status_name='STATUS_OUTOFRANGE',
                            status_text='OUT OF RANGE',
                            blocked_by_ui_mode=False,
                            analysis_mode=False,
                            tracking=False,
                        ),
                    ),
                    analysis_mode=False,
                    validated=True,
                )
                return snap, time.monotonic_ns()

            def read_survival_hud(self, context):
                snap = SurvivalHudSnapshot(
                    interdiction_active=True,
                    interdiction_escape_progress=0.72,
                    interdiction_tether_progress=0.35,
                    notifications=(ToastNotification(label='Bounty', description='10,000 Cr', colour=0, colour_name='ORANGE', show_legal_icon=False),),
                    validated=True,
                )
                return snap, time.monotonic_ns()

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _CSReader(),
        )
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            provider.set_combat_survival_monitoring(True, callback=lambda c, s: delivered.append((c, s)), interval_s=0.25)
            c_req = provider.request_combat_snapshot(timeout=0.6)
            s_req = provider.request_survival_snapshot(timeout=0.6)
            self.assertIsNotNone(c_req)
            self.assertIsNotNone(s_req)
            self.assertEqual(len(c_req.weapons), 1)
            self.assertTrue(s_req.interdiction_active)
            self.assertIs(provider.latest_combat_snapshot(), c_req)
            self.assertIs(provider.latest_survival_snapshot(), s_req)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_fullscreen_gui_focus_none_menu_pauses_cockpit_monitors_and_stays_fast(self):
        """Regression: DeathInsuranceMenu2App reports Status.json GuiFocus=0 (gui_focus=None).
        Cockpit monitors (like collision/radar/hud) MUST pause while a full-screen UI menu
        is active so they cannot stall menu focus navigation or hijack active_ui_mode."""
        from elite_access.input_observation import InputEpochGate

        s_redeploy = UIFocusSnapshot(
            screen_kind='insurance_menu', root_class='DeathInsuranceMenu2App', screen_label='보험 재배포 화면',
            section_name='loadout', section_label=None, popup_label=None,
            control_name='redeploy', control_class='Button', texts=('REDEPLOY',), focused_index=0,
        )
        s_free = UIFocusSnapshot(
            screen_kind='insurance_menu', root_class='DeathInsuranceMenu2App', screen_label='보험 재배포 화면',
            section_name='loadout', section_label=None, popup_label=None,
            control_name='free_sidewinder', control_class='Button', texts=('FREE SIDEWINDER',), focused_index=1,
        )

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)

        counters = {'collision': 0, 'radar': 0, 'hud': 0, 'focus': 0}
        step = {'idx': 0}

        class _RedeployReader(_FakeReader):
            def read_focus(self, context, *, gui_focus, should_abort=None):
                counters['focus'] += 1
                snap = s_redeploy if step['idx'] == 0 else s_free
                return snap, time.monotonic_ns()

            def read_collision_spatial(self, context):
                counters['collision'] += 1
                time.sleep(0.5)  # Simulate slow vtable re-scan if mistakenly called!
                return None

            def read_radar(self, context):
                counters['radar'] += 1
                return None

            def read_hud(self, context, *, topic='all', max_attempts=3):
                counters['hud'] += 1
                return None

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _RedeployReader([]),
        )
        provider.IDLE_POLL_SECONDS = 1.5
        provider.SETTLE_POLL_SECONDS = 0.01
        provider.bind_input_gate(gate)
        # GuiFocus=0 -> gui_focus=None, with cockpit monitors still enabled!
        provider.set_gui_focus(None)
        provider.set_collision_monitoring(True, callback=lambda _s: None, interval_s=0.05)
        provider.set_radar_monitoring(True, callback=lambda _s: None, interval_s=0.05)
        provider.set_hud_monitoring(True, callback=lambda _s: None, interval_s=0.05)

        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(1.5))
            m0 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m0], ['보험 재배포 화면, REDEPLOY, 1번째'])
            provider.message_started(m0[0])
            provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)

            col_after_open = counters['collision']
            radar_after_open = counters['radar']
            hud_after_open = counters['hud']

            # Move focus with a keypress -> must NOT wait 1.5s IDLE_POLL or trigger slow collision/radar/hud scans!
            provider.publication_ready.clear()
            step['idx'] = 1
            t0 = time.monotonic()
            gate.event(ord('S'), True)
            gate.event(ord('S'), False)
            self.assertTrue(provider.publication_ready.wait(0.8), 'redeploy menu navigation must stay fast (<0.8s)')
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            m1 = provider.poll_messages(verified_only=True)
            self.assertEqual([m.text for m in m1], ['FREE SIDEWINDER, 2번째'])
            self.assertEqual(counters['collision'], col_after_open)
            self.assertEqual(counters['radar'], radar_after_open)
            self.assertEqual(counters['hud'], hud_after_open)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_docked_panel_close_and_starport_services_exit_avoid_stale_and_duplicate_readouts_ko_en(self):
        from elite_access.i18n import use_language

        for lang, station_lbl, internal_lbl, expected_station_prefix in (
            ('ko', '정거장 메뉴', '내부 패널', '정거장 메뉴, Starport services'),
            ('en', 'Station Menu', 'Internal panel', 'Station Menu, Starport services'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                internal_snap = UIFocusSnapshot(
                    screen_kind='cockpit_panel', root_class='CockpitInternalPanelApp', screen_label=internal_lbl,
                    section_name='HomePanel', section_label='홈' if lang == 'ko' else 'Home', popup_label=None,
                    control_name='squadrons', control_class='ButtonWithNotification', texts=('Squadrons',),
                    gui_focus=1,
                )
                station_snap = UIFocusSnapshot(
                    screen_kind='station_menu', root_class='Elite4CockpitServicesPanelApp', screen_label=station_lbl,
                    section_name=None, section_label=None, popup_label=None,
                    control_name='starportServices', control_class='Button',
                    texts=('Starport services',), focused_index=0, gui_focus=None,
                )
                services_snap = UIFocusSnapshot(
                    screen_kind='station_service', root_class='StationServicesApp',
                    screen_label='정거장 서비스' if lang == 'ko' else 'Station Services',
                    section_name=None, section_label=None, popup_label=None,
                    control_name='missionBoard', control_class='Button',
                    texts=('Mission Board',), focused_index=0, gui_focus=5,
                )

                # --- Scenario A: Closing Internal Panel (1 -> 0) mid-read drops stale panel ---
                in_flight_entered = threading.Event()
                release_in_flight = threading.Event()
                calls_a = {'n': 0}

                class _RaceCloseReader:
                    def read_focus(self, context, *, gui_focus=None, should_abort=None):
                        calls_a['n'] += 1
                        if calls_a['n'] == 1:
                            return internal_snap, time.monotonic_ns()
                        if gui_focus == 1:
                            in_flight_entered.set()
                            release_in_flight.wait(1.0)
                            # Even if reader finishes without checking should_abort, _publish must drop it.
                            return internal_snap, time.monotonic_ns()
                        return station_snap, time.monotonic_ns()

                    def close(self):
                        return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

                provider_a = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _RaceCloseReader(),
                )
                provider_a.IDLE_POLL_SECONDS = 0.02
                provider_a.SETTLE_POLL_SECONDS = 0.01
                provider_a.set_gui_focus(1)
                stop_a = threading.Event()
                provider_a.start(CONTEXT, owned_handle=object(), stop=stop_a)
                try:
                    self.assertTrue(provider_a.publication_ready.wait(1.5))
                    m_open = provider_a.poll_messages(verified_only=True)
                    self.assertEqual(len(m_open), 1)
                    self.assertIn('Squadrons', m_open[0].text)
                    provider_a.message_started(m_open[0])
                    provider_a.message_finished(m_open[0], {'outcome': 'completed', 'status_code': 0}, True)
                    provider_a.publication_ready.clear()

                    # Wait until a second gui_focus=1 read is in flight, then close panel (GuiFocus -> 0).
                    self.assertTrue(in_flight_entered.wait(1.5))
                    provider_a.set_gui_focus(0)
                    release_in_flight.set()

                    self.assertTrue(provider_a.publication_ready.wait(1.5))
                    m_after = provider_a.poll_messages(verified_only=True)
                    self.assertEqual(len(m_after), 1)
                    self.assertNotIn('Squadrons', m_after[0].text)
                    self.assertTrue(m_after[0].text.startswith(expected_station_prefix), m_after[0].text)
                finally:
                    release_in_flight.set()
                    stop_a.set()
                    self.assertTrue(provider_a.stop().complete)

                # --- Scenario B: Backspace exit from Starport Services (5 -> 0) never duplicates Station Menu ---
                stage = {'screen': 'services'}
                post_zero_polled = threading.Event()

                class _BackspaceExitReader:
                    def read_focus(self, context, *, gui_focus=None, should_abort=None):
                        if stage['screen'] == 'services':
                            return services_snap, time.monotonic_ns()
                        if gui_focus is None:
                            post_zero_polled.set()
                        return station_snap, time.monotonic_ns()

                    def close(self):
                        return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

                provider_b = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _BackspaceExitReader(),
                )
                provider_b.IDLE_POLL_SECONDS = 0.02
                provider_b.SETTLE_POLL_SECONDS = 0.01
                provider_b.set_gui_focus(5)
                stop_b = threading.Event()
                provider_b.start(CONTEXT, owned_handle=object(), stop=stop_b)
                try:
                    self.assertTrue(provider_b.publication_ready.wait(1.5))
                    m_svc = provider_b.poll_messages(verified_only=True)
                    self.assertEqual(len(m_svc), 1)
                    self.assertIn('Mission Board', m_svc[0].text)
                    provider_b.message_started(m_svc[0])
                    provider_b.message_finished(m_svc[0], {'outcome': 'completed', 'status_code': 0}, True)
                    provider_b.publication_ready.clear()

                    # Scaleform closes Starport Services -> Station Menu appears BEFORE Status.json updates GuiFocus=0.
                    stage['screen'] = 'station'
                    self.assertTrue(provider_b.publication_ready.wait(1.5))
                    m_st1 = provider_b.poll_messages(verified_only=True)
                    self.assertEqual(len(m_st1), 1)
                    self.assertTrue(m_st1[0].text.startswith(expected_station_prefix), m_st1[0].text)
                    provider_b.message_started(m_st1[0])
                    provider_b.message_finished(m_st1[0], {'outcome': 'completed', 'status_code': 0}, True)
                    provider_b.publication_ready.clear()

                    # Delayed Status.json catches up with GuiFocus=0 -> must NOT duplicate Station Menu!
                    provider_b.set_gui_focus(0)
                    self.assertTrue(post_zero_polled.wait(1.5))
                    time.sleep(0.06)
                    self.assertEqual(provider_b.poll_messages(verified_only=True), [])
                finally:
                    stop_b.set()
                    self.assertTrue(provider_b.stop().complete)

    def test_defers_transient_cockpit_empty_section_fallback_until_settled(self):
        from elite_access.input_observation import InputEpochGate

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)

        initial_item = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='MissionManagementNew', section_label='Transactions', popup_label=None,
            control_name='missionRow', control_class='ListItem', texts=('No outstanding missions',),
            focused_index=0, gui_focus=2,
        )
        transient_empty = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='MissionManagementNew', section_label='Transactions', popup_label=None,
            control_name=None, control_class='CockpitExternalPanelApp', texts=('항목 없음',),
            gui_focus=2,
        )
        real_nav_item = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='LocationPanelNew', section_label='내비게이션', popup_label=None,
            control_name='navRow0', control_class='ListItem', texts=('Orna', '959Ls'),
            focused_index=0, gui_focus=2,
        )
        state = {'phase': 0, 'empty_polls': 0}

        class _TabSwitchReader:
            def read_focus(self, context, *, gui_focus, should_abort=None):
                if state['phase'] == 0:
                    return (initial_item, time.monotonic_ns())
                if state['empty_polls'] < 2:
                    state['empty_polls'] += 1
                    return (transient_empty, time.monotonic_ns())
                return (real_nav_item, time.monotonic_ns())

            def close(self):
                return CLOSED

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _TabSwitchReader(),
        )
        provider.IDLE_POLL_SECONDS = 0.05
        provider.SETTLE_POLL_SECONDS = 0.005
        provider.bind_input_gate(gate)
        provider.set_gui_focus(2)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(1.5))
            m0 = provider.poll_messages(verified_only=True)
            self.assertEqual(len(m0), 1)
            provider.message_started(m0[0])
            provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)
            provider.publication_ready.clear()

            # Simulate Q tab switch: first 2 polls return transient empty_section_fallback, 3rd returns real nav item.
            state['phase'] = 1
            gate.event(ord('Q'), True)
            gate.event(ord('Q'), False)
            self.assertTrue(provider.publication_ready.wait(1.5))
            m1 = provider.poll_messages(verified_only=True)
            self.assertEqual(len(m1), 1)
            self.assertIn('Orna', m1[0].text)
            self.assertNotIn('항목 없음', m1[0].text)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_slow_navigation_tab_switch_never_says_no_items_or_the_wrong_tab(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.scaleform.focus_format import format_ui_focus

        def snap(label, texts, **extra):
            return UIFocusSnapshot(
                screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='External Panel',
                section_name='instance1120', section_label=label, popup_label=None, control_name=None,
                texts=texts, gui_focus=2, **extra,
            )

        for lang, empty_text in (('en', 'No items'), ('ko', '항목 없음')):
            with self.subTest(lang=lang), use_language(lang):
                placeholder = snap('Transactions', (empty_text,), control_class='CockpitExternalPanelApp')
                row = snap(
                    'Navigation', ('Dimery Prospect', '338m'),
                    control_class='components.itemRenderers::LocationRow', focused_index=3, enabled=True,
                )
                # Offline replay of the 2026-12-22 live log: ten empty frames, then the real row.
                polls = {'n': 0}

                class _SlowTabReader:
                    def read_focus(self, context, *, gui_focus, should_abort=None):
                        polls['n'] += 1
                        return (placeholder if polls['n'] <= 10 else row, time.monotonic_ns())

                    def close(self):
                        return CLOSED

                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                provider = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _SlowTabReader(),
                )
                provider.bind_input_gate(gate)
                provider.set_gui_focus(2)
                stop = threading.Event()
                provider.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    self.assertTrue(provider.publication_ready.wait(2.0))
                    msgs = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(msgs), 1)
                    self.assertIn('Dimery Prospect', msgs[0].text)
                    self.assertIn('Navigation', msgs[0].text)
                    self.assertNotIn(empty_text, msgs[0].text)
                    self.assertNotIn('Transactions', msgs[0].text)
                finally:
                    stop.set()
                    self.assertTrue(provider.stop().complete)

                # If the switch takes even longer, the corrected tab name is still spoken.
                self.assertIn('Navigation', format_ui_focus(row, prev_obs=placeholder))
                self.assertNotIn('Navigation', format_ui_focus(row, prev_obs=row))

    def test_genuinely_empty_cockpit_tab_is_announced_after_bounded_deferral(self):
        from elite_access.input_observation import InputEpochGate

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        initial_item = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='LocationPanelNew', section_label='내비게이션', popup_label=None,
            control_name='navRow0', control_class='ListItem', texts=('Orna', '959Ls'),
            focused_index=0, gui_focus=2,
        )
        empty_tab = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='MissionManagementNew', section_label='Transactions', popup_label=None,
            control_name=None, control_class='CockpitExternalPanelApp', texts=('항목 없음',),
            gui_focus=2,
        )
        state = {'phase': 0, 'empty_reads': 0}

        class _EmptyTabReader:
            def read_focus(self, context, *, gui_focus, should_abort=None):
                if state['phase'] == 0:
                    return (initial_item, time.monotonic_ns())
                state['empty_reads'] += 1
                return (empty_tab, time.monotonic_ns())

            def close(self):
                return CLOSED

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _EmptyTabReader(),
        )
        provider.IDLE_POLL_SECONDS = 0.05
        provider.SETTLE_POLL_SECONDS = 0.005
        provider.bind_input_gate(gate)
        provider.set_gui_focus(2)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            self.assertTrue(provider.publication_ready.wait(1.5))
            m0 = provider.poll_messages(verified_only=True)
            provider.message_started(m0[0])
            provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)
            provider.publication_ready.clear()

            state['phase'] = 1
            started = time.monotonic()
            gate.event(ord('E'), True)
            gate.event(ord('E'), False)
            self.assertTrue(provider.publication_ready.wait(1.5))
            elapsed = time.monotonic() - started
            m1 = provider.poll_messages(verified_only=True)
            self.assertEqual(len(m1), 1)
            self.assertIn('항목 없음', m1[0].text)
            # Bounded deferral: at most EMPTY_SECTION_MAX_DEFERS extra reads before announcing.
            self.assertLessEqual(state['empty_reads'], provider.EMPTY_SECTION_MAX_DEFERS + 1)
            self.assertLess(elapsed, 0.6)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_orbital_request_fast_fallback_does_not_clobber_last_full_orbital_snapshot(self):
        from native.hubs.scaleform.models import OrbitalHudSnapshot

        full_snap = OrbitalHudSnapshot(
            active=True, pitch_deg=-35.0, roll_deg=0.5, heading_deg=180.0,
            altitude_text='42.0km', gravity_g=0.41, validated=True,
        )
        fast_fallback_snap = OrbitalHudSnapshot(
            active=True, pitch_deg=-33.0, roll_deg=1.0, heading_deg=181.0,
            validated=True,
        )
        seq = [full_snap, fast_fallback_snap]

        class _OrbitalFallbackReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return None

            def read_orbital(self, context, *, fast_attitude=False, max_attempts=2):
                snap = seq.pop(0) if seq else fast_fallback_snap
                return snap, time.monotonic_ns()

            def close(self):
                return CLOSED

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _OrbitalFallbackReader(),
        )
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            got_full = provider.request_orbital_snapshot(timeout=1.5)
            self.assertEqual(got_full, full_snap)
            self.assertEqual(provider.latest_orbital_snapshot(full_only=True), full_snap)

            # Second request returns a fast-attitude fallback snapshot (no altitude_text/gravity_g):
            # request_orbital_snapshot returns the fresh fast snapshot, while full_only cache keeps full_snap!
            got_fast = provider.request_orbital_snapshot(timeout=1.5)
            self.assertEqual(got_fast, fast_fallback_snap)
            self.assertEqual(provider.latest_orbital_snapshot(full_only=False), fast_fallback_snap)
            self.assertEqual(provider.latest_orbital_snapshot(full_only=True), full_snap)
        finally:
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_main_menu_submenu_transition_suppresses_transient_clear_save_and_srv_controls(self):
        # Regression for Issue #31: entering Options -> Controls (and backing out) emits a 1-frame
        # transient HMenuGlowButton at focused_index=0 ('Clear save' / 'SRV controls') during HMenu
        # teardown before settling on the destination submenu's item 0. Must never announce the
        # transient while keeping normal index-changing Left/Right arrowing instant.
        for lang, screen_lbl in (('ko', '메인 메뉴'), ('en', 'Main menu')):
            with self.subTest(lang=lang), use_language(lang):
                controls = UIFocusSnapshot(
                    screen_kind='main_menu', root_class='MainMenuApp', screen_label=screen_lbl,
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='components::HMenuGlowButton',
                    texts=('Controls',),
                    description='Change your control profile or create your own custom key bindings.',
                    focused_index=0, enabled=True,
                )
                clear_save = UIFocusSnapshot(
                    screen_kind='main_menu', root_class='MainMenuApp', screen_label=screen_lbl,
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='components::HMenuGlowButton',
                    texts=('Clear save',),
                    description='CMDR SHELDON IM will be deleted. All progress will be lost.',
                    focused_index=0, enabled=True,
                )
                general_loading = UIFocusSnapshot(
                    screen_kind='main_menu', root_class='MainMenuApp', screen_label=screen_lbl,
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='components::HMenuGlowButton',
                    texts=('Preset: Loading... General controls', 'General controls'),
                    focused_index=0, enabled=True,
                )
                general_ready = UIFocusSnapshot(
                    screen_kind='main_menu', root_class='MainMenuApp', screen_label=screen_lbl,
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='components::HMenuGlowButton',
                    texts=('Preset: EliteAccessKeyboard General controls', 'General controls'),
                    focused_index=0, enabled=True,
                )
                srv_transient = UIFocusSnapshot(
                    screen_kind='main_menu', root_class='MainMenuApp', screen_label=screen_lbl,
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='components::HMenuGlowButton',
                    texts=('Preset: EliteAccessKeyboard SRV controls', 'SRV controls'),
                    focused_index=0, enabled=True,
                )
                graphics = UIFocusSnapshot(
                    screen_kind='main_menu', root_class='MainMenuApp', screen_label=screen_lbl,
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='components::HMenuGlowButton',
                    texts=('Graphics',),
                    description='Adjust a variety of display, quality and camera settings.',
                    focused_index=1, enabled=True,
                )

                # Sequence: Controls -> 1-frame Clear save -> settled General controls (loading)
                # -> immediate General controls (ready, overlapping label) -> 1-frame SRV controls
                # -> settled Controls -> instant Right-arrow Graphics (focused_index 0 -> 1).
                stage = {'seq': [controls], 'idx': 0}

                class _TransitionReader:
                    def read_focus(self, context, *, gui_focus=None, should_abort=None):
                        seq = stage['seq']
                        cur = seq[min(stage['idx'], len(seq) - 1)]
                        if stage['idx'] < len(seq) - 1:
                            stage['idx'] += 1
                        return cur, time.monotonic_ns()

                    def close(self):
                        return CLOSED

                provider = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _TransitionReader(),
                )
                provider.IDLE_POLL_SECONDS = 0.02
                provider.SETTLE_POLL_SECONDS = 0.005
                provider.SUBMENU_TRANSITION_CONFIRM_S = 0.05
                provider.SUBMENU_TRANSITION_POLL_SECONDS = 0.01
                stop = threading.Event()
                provider.start(CONTEXT, owned_handle=object(), stop=stop)
                try:
                    # 1. Initial Controls announcement.
                    self.assertTrue(provider.publication_ready.wait(1.5))
                    m0 = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(m0), 1)
                    self.assertIn('Controls', m0[0].text)
                    provider.message_started(m0[0])
                    provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)
                    provider.publication_ready.clear()

                    # 2. Enter Controls: 1-frame 'Clear save' transient followed by settled 'General controls'.
                    stage['seq'] = [clear_save, general_loading]
                    stage['idx'] = 0
                    self.assertTrue(provider.publication_ready.wait(1.5))
                    m1 = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(m1), 1)
                    self.assertIn('General controls', m1[0].text)
                    self.assertNotIn('Clear save', m1[0].text)
                    provider.message_started(m1[0])
                    provider.message_finished(m1[0], {'outcome': 'completed', 'status_code': 0}, True)
                    provider.publication_ready.clear()

                    # 3. Preset finishes loading (overlapping 'General controls' text) -> publishes without false block.
                    stage['seq'] = [general_ready]
                    stage['idx'] = 0
                    self.assertTrue(provider.publication_ready.wait(1.5))
                    m2 = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(m2), 1)
                    self.assertIn('EliteAccessKeyboard', m2[0].text)
                    provider.message_started(m2[0])
                    provider.message_finished(m2[0], {'outcome': 'completed', 'status_code': 0}, True)
                    provider.publication_ready.clear()

                    # 4. Back out to Options: 1-frame 'SRV controls' transient followed by settled 'Controls'.
                    stage['seq'] = [srv_transient, controls]
                    stage['idx'] = 0
                    self.assertTrue(provider.publication_ready.wait(1.5))
                    m3 = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(m3), 1)
                    self.assertIn('Controls', m3[0].text)
                    self.assertNotIn('SRV controls', m3[0].text)
                    provider.message_started(m3[0])
                    provider.message_finished(m3[0], {'outcome': 'completed', 'status_code': 0}, True)
                    provider.publication_ready.clear()

                    # 5. Normal Right arrow (focused_index 0 -> 1): immediate publication (no confirm delay).
                    provider.SUBMENU_TRANSITION_CONFIRM_S = 5.0
                    stage['seq'] = [graphics]
                    stage['idx'] = 0
                    self.assertTrue(provider.publication_ready.wait(1.0))
                    m4 = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(m4), 1)
                    self.assertIn('Graphics', m4[0].text)

                    # Confirm no 'Clear save' or 'SRV controls' record was ever emitted.
                    all_texts = [rec.get('text', '') for rec in provider.drain_records()]
                    self.assertFalse(any('Clear save' in t for t in all_texts), all_texts)
                    self.assertFalse(any('SRV controls' in t for t in all_texts), all_texts)
                finally:
                    stop.set()
                    self.assertTrue(provider.stop().complete)

    def test_read_combat_hud_retries_anchor_change_and_falls_back_to_ring_only(self):
        from unittest.mock import patch
        from elite_access.ui import collector_loader, reader as ui_reader

        class _FakeAnchorError(Exception):
            pass

        calls = []
        sentinel = object()

        class _FakeHandler:
            PacketAnchorChanged = _FakeAnchorError

            @staticmethod
            def read_combat_hud(session, *, game, cache, include_target_sights=True):
                calls.append(include_target_sights)
                if include_target_sights:
                    raise _FakeAnchorError('volatile_target_sights')
                return sentinel

        reader = ui_reader._DefaultScaleformReader(Path('C:/synthetic'))
        with patch.object(collector_loader, '_scaleform_handler', return_value=_FakeHandler), \
             patch.object(reader, '_ensure_session', return_value=(object(), object())):
            res = reader.read_combat_hud(CONTEXT, max_attempts=2)

        self.assertIsNotNone(res)
        self.assertIs(res[0], sentinel)
        self.assertEqual(calls, [True, True, False])

    def test_combat_hud_retries_real_packet_anchor_changed_with_real_scaleform_package(self):
        from unittest.mock import patch
        from elite_access.ui import collector_loader, reader as ui_reader
        from native.collector.packet_session import PacketAnchorChanged
        import native.hubs.scaleform as real_scaleform

        self.assertIs(real_scaleform.PacketAnchorChanged, PacketAnchorChanged)
        calls = []
        sentinel = object()

        def _fake_read(session, *, game, cache, include_target_sights=True):
            calls.append(include_target_sights)
            if include_target_sights:
                raise PacketAnchorChanged('target_sights_churn')
            return sentinel

        reader = ui_reader._DefaultScaleformReader(Path('C:/synthetic'))
        with patch.object(collector_loader, '_scaleform_handler', return_value=real_scaleform), \
             patch.object(real_scaleform, 'read_combat_hud', side_effect=_fake_read), \
             patch.object(reader, '_ensure_session', return_value=(object(), object())):
            res = reader.read_combat_hud(CONTEXT, max_attempts=2)

        self.assertIsNotNone(res)
        self.assertIs(res[0], sentinel)
        self.assertEqual(calls, [True, True, False])


class CollectorResolutionTests(unittest.TestCase):
    def test_standard_collector_binary_resolution_and_missing_error(self):
        import hashlib
        import tempfile
        from elite_access.ui import collector_loader as ui_provider

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Missing collector -> clear FileNotFoundError mentioning build.ps1.
            with self.assertRaises(FileNotFoundError) as ctx:
                ui_provider._resolve_collector_binary(root)
            self.assertIn('build.ps1', str(ctx.exception))

            std = root / ui_provider.STANDARD_COLLECTOR_RELATIVE
            std.parent.mkdir(parents=True, exist_ok=True)
            payload = b'standard-collector-binary'
            std.write_bytes(payload)

            resolved, sha = ui_provider._resolve_collector_binary(root)
            self.assertEqual(resolved, std.resolve())
            self.assertEqual(sha, hashlib.sha256(payload).hexdigest())

    def test_set_verbosity_controls_outfitting_stat_wall_on_publish_ko_and_en(self):
        snap = UIFocusSnapshot(
            screen_kind='station_service',
            root_class='Outfitting3App',
            screen_label='장비 장착',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name=None,
            control_class='itemRenderers::ShopItem',
            texts=('2C', 'Frame Shift Drive (SCO)', '64,090 Cr'),
            description='Mass: 2.50 t, Optimised mass: 90.0 t.',
            focused_index=0,
            enabled=True,
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                p_norm = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([snap]),
                )
                stop_n = threading.Event()
                p_norm.start(CONTEXT, owned_handle=object(), stop=stop_n)
                try:
                    self.assertTrue(p_norm.publication_ready.wait(2.0))
                    m_norm = p_norm.poll_messages(verified_only=True)
                    self.assertEqual(len(m_norm), 1)
                    self.assertIn('Frame Shift Drive (SCO)', m_norm[0].text)
                    self.assertNotIn('Mass: 2.50 t', m_norm[0].text)
                finally:
                    stop_n.set()
                    self.assertTrue(p_norm.stop().complete)

                p_verb = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([snap]),
                )
                p_verb.set_verbosity('verbose')
                stop_v = threading.Event()
                p_verb.start(CONTEXT, owned_handle=object(), stop=stop_v)
                try:
                    self.assertTrue(p_verb.publication_ready.wait(2.0))
                    m_verb = p_verb.poll_messages(verified_only=True)
                    self.assertEqual(len(m_verb), 1)
                    self.assertIn('Mass: 2.50 t', m_verb[0].text)
                finally:
                    stop_v.set()
                    self.assertTrue(p_verb.stop().complete)

    def test_outfitting_group_scroll_settle_and_header_dedup_across_subscreens_ko_and_en(self):
        from native.hubs.ui_root import OutfittingRootView, ScaleformRootGate, UIRootSnapshot

        # 1. ItemSlotGroupButton 1-frame stale tooltip race triggers settle only when index changed with identical text.
        g0 = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_slot_groups', section_label='슬롯 그룹', popup_label=None,
            control_name=None, control_class='itemRenderers::ItemSlotGroupButton',
            texts=('Hardpoints',), focused_index=0, enabled=True,
        )
        g1_stale = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_slot_groups', section_label='슬롯 그룹', popup_label=None,
            control_name=None, control_class='itemRenderers::ItemSlotGroupButton',
            texts=('Hardpoints',), focused_index=1, enabled=True,
        )
        g1_settled = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_slot_groups', section_label='슬롯 그룹', popup_label=None,
            control_name=None, control_class='itemRenderers::ItemSlotGroupButton',
            texts=('Utility Mounts',), focused_index=1, enabled=True,
        )
        self.assertTrue(UIProvider._needs_outfitting_group_settle(g0, g1_stale))
        self.assertFalse(UIProvider._needs_outfitting_group_settle(g0, g1_settled))
        self.assertFalse(UIProvider._needs_outfitting_group_settle(g0, g0))

        # 2. Intra-Outfitting subscreen return after transient focus absence suppresses repeated ship header,
        # while re-announcing once header values (e.g. stored count / balance) actually change.
        for lang, hdr_tok in (('ko', '잔고 88,781 크레딧'), ('en', 'Balance 88,781 CR')):
            with self.subTest(lang=lang), use_language(lang):
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._gui_focus = 5
                now_ns = time.monotonic_ns()
                prov._last_ui_root_snapshot = UIRootSnapshot(
                    status=None, active_contexts=('outfitting',), game_state={}, gate=ScaleformRootGate(),
                    outfitting=OutfittingRootView(
                        ship_name='Cobra Mk III', credits_balance=88781, insurance_cost=28220,
                        stored_modules_count=3, max_stored_modules=600, ship_is_hot=False,
                        invalid_slot_reason='', groups=(), items_by_category={},
                    ),
                )
                prov._last_ui_root_ns = now_ns

                s_entry = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_slot_groups', section_label='슬롯 그룹', popup_label=None,
                    control_name=None, control_class='itemRenderers::ItemSlotGroupButton',
                    texts=('Hardpoints',), focused_index=0, enabled=True,
                )
                self.assertTrue(prov._publish(s_entry, now_ns, None))
                m1 = prov._pending
                self.assertIsNotNone(m1)
                self.assertIn(hdr_tok, m1.text)

                # Simulate transient subscreen animation gap clearing _prev_announced.
                prov._clear_live_locked(keep_history=False)
                s_shop = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_shop_items', section_label='모듈 목록', popup_label=None,
                    control_name=None, control_class='itemRenderers::ShopItem',
                    texts=('2E', 'Cargo Rack (CAP: 4)'), focused_index=0, enabled=True,
                )
                self.assertTrue(prov._publish(s_shop, time.monotonic_ns(), None))
                m2 = prov._pending
                self.assertIsNotNone(m2)
                self.assertIn('모듈 목록', m2.text)
                self.assertNotIn(hdr_tok, m2.text)
                self.assertNotIn('장비 장착', m2.text)

                # After installing a module (stored count 3 -> 2), updated header announces cleanly on return.
                prov._clear_live_locked(keep_history=False)
                prov._last_ui_root_snapshot = UIRootSnapshot(
                    status=None, active_contexts=('outfitting',), game_state={}, gate=ScaleformRootGate(),
                    outfitting=OutfittingRootView(
                        ship_name='Cobra Mk III', credits_balance=88781, insurance_cost=28383,
                        stored_modules_count=2, max_stored_modules=600, ship_is_hot=False,
                        invalid_slot_reason='', groups=(), items_by_category={},
                    ),
                )
                now2 = time.monotonic_ns()
                prov._last_ui_root_ns = now2
                s_back = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_actions', section_label='보관 및 구매', popup_label=None,
                    control_name='storedModulesButton', control_class='core.components::Button',
                    texts=('Stored modules',), enabled=True,
                )
                self.assertTrue(prov._publish(s_back, now2, None))
                m3 = prov._pending
                self.assertIsNotNone(m3)
                self.assertIn('2/600', m3.text)

    def test_ui_root_targeted_refresh_skips_idle_cockpit_and_guards_partial_cache(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.ui_root import (
            ExternalPanelRootView,
            MissionBoardRootView,
            OutfittingRootView,
            ScaleformRootGate,
            StationMenuRootView,
            UIRootSnapshot,
        )

        # 1. Verify _needs_intra_screen_ui_root_refresh gating across UI screens.
        st_nav = UIFocusSnapshot(
            screen_kind='station_service', root_class='StationMenu2App', screen_label='정거장 서비스',
            section_name=None, section_label=None, popup_label=None,
            control_name=None, control_class='NavigationStationButton', texts=('Mission Board',), enabled=True,
        )
        ext_nav = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='navigation', section_label='항법', popup_label=None,
            control_name=None, control_class='LocationRow', texts=('Mawson Dock',), enabled=True,
        )
        ext_tx = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='외부 패널',
            section_name='transactions', section_label='거래', popup_label=None,
            control_name=None, control_class='MissionListButton', texts=('Courier Job',), enabled=True,
        )
        outf_slot = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_slots:Optional Internal', section_label='Optional Internal 슬롯',
            popup_label=None, control_name=None, control_class='itemRenderers::ItemSlot',
            texts=('Class 2', 'Cargo Rack (CAP: 4)', '2E'), focused_index=4, enabled=True, slot_id=4300,
        )
        outf_disabled = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_equip_slots:Optional Internal:Cargo Rack',
            section_label='슬롯 선택', popup_label=None,
            control_name=None, control_class='itemRenderers::ItemSlot',
            texts=('Class 1', '점유됨', '장착 불가'), focused_index=6, enabled=True, slot_id=4500,
        )
        outf_popup = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name=None, section_label=None, popup_label='장착 모듈',
            control_name='storeButton', control_class='core.components::Button',
            texts=('Store module',), enabled=True,
        )
        outf_shop = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_shop_items', section_label='모듈 목록', popup_label=None,
            control_name=None, control_class='itemRenderers::ShopItem',
            texts=('2E', 'Cargo Rack (CAP: 4)', '3,250 Cr'), focused_index=1, enabled=True,
        )
        outf_root = UIRootSnapshot(
            status=None, active_contexts=('outfitting',), game_state={}, gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Cobra Mk III', credits_balance=295907, insurance_cost=28500,
                stored_modules_count=1, max_stored_modules=600, ship_is_hot=False,
                invalid_slot_reason='', groups=(), items_by_category={},
            ),
        )

        # StationMenu and CockpitExternal Navigation tab never need intra-screen UIRoot refresh.
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'StationMenu2App', st_nav, st_nav, outf_root, elapsed_since_poll=5.0,
        ))
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'CockpitExternalPanelApp', ext_nav, None, outf_root, elapsed_since_poll=5.0,
        ))
        # CockpitExternal Transactions tab renders natively via Scaleform; no UIRoot refresh needed.
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'CockpitExternalPanelApp', ext_tx, ext_nav, outf_root, elapsed_since_poll=0.30,
        ))
        # Normal enabled ItemSlot skips intra-screen UIRoot refresh, while popup exit, stale
        # disabled occupied ItemSlot, and ShopItem focus changes still refresh cleanly.
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'Outfitting3App', outf_slot, None, outf_root, elapsed_since_poll=5.0,
        ))
        self.assertTrue(UIProvider._needs_intra_screen_ui_root_refresh(
            'Outfitting3App', outf_slot, outf_popup, outf_root, elapsed_since_poll=0.05,
        ))
        self.assertTrue(UIProvider._needs_intra_screen_ui_root_refresh(
            'Outfitting3App', outf_disabled, outf_slot, outf_root, elapsed_since_poll=2.1,
        ))
        self.assertTrue(UIProvider._needs_intra_screen_ui_root_refresh(
            'Outfitting3App', outf_shop, outf_slot, outf_root, elapsed_since_poll=0.25,
        ))
        # Unmounted or unpopulated Outfitting UIRoot retries on a 0.45s cooldown (never tight-looping).
        empty_outf_root = UIRootSnapshot(
            status=None, active_contexts=('outfitting',), game_state={}, gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='', credits_balance=0, insurance_cost=0,
                stored_modules_count=0, max_stored_modules=0, ship_is_hot=False,
                invalid_slot_reason='', groups=(), items_by_category={},
            ),
        )
        no_outf_root = UIRootSnapshot(
            status=None, active_contexts=(), game_state={}, gate=ScaleformRootGate(), outfitting=None,
        )
        for pending_root in (no_outf_root, empty_outf_root):
            self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
                'Outfitting3App', outf_slot, outf_slot, pending_root, elapsed_since_poll=0.10,
            ))
            self.assertTrue(UIProvider._needs_intra_screen_ui_root_refresh(
                'Outfitting3App', outf_slot, outf_slot, pending_root, elapsed_since_poll=0.50,
            ))
        # MapUIApp right_panel/right_subpanel refreshes UIRoot on focus change past 0.60s; left_menu does not.
        map_rhs_sub = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='rightHandPanel', section_label='Right panel', popup_label=None,
            control_name=None, control_class='core.components::VBox',
            texts=('System Information', 'Ross 780'),
            map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
        )
        map_lhs = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::LHSMenuButton',
            texts=('Bookmarks',),
            map_focus_meta={'zone': 'left_menu', 'subzone': 'left_level0'},
        )
        self.assertTrue(UIProvider._needs_intra_screen_ui_root_refresh(
            'MapUIApp', map_rhs_sub, map_lhs, no_outf_root, elapsed_since_poll=0.65,
        ))
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'MapUIApp', map_rhs_sub, map_lhs, no_outf_root, elapsed_since_poll=0.30,
        ))
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'MapUIApp', map_lhs, map_rhs_sub, no_outf_root, elapsed_since_poll=5.0,
        ))

        # 2. Live worker verification: StationMenu2App runs ONE lightweight entry read (no MissionBoard,
        # no audio_player, no extra_contexts), never re-polls on arrowing, and full_only=True stays None
        # until on-demand request_ui_root_snapshot() runs with include_outfitting_items=False.
        root_calls: list[dict] = []
        cur_focus = {'snap': st_nav}
        st_snap = UIRootSnapshot(
            status=None, active_contexts=('StationMenu',), game_state={}, gate=ScaleformRootGate(),
            station_menu=StationMenuRootView(station_name='Mawson Dock'),
            mission_board=MissionBoardRootView(
                commander_name='CMDR', credits_text='295,907 CR', missions_progress='0/20',
                cargo_capacity='26/26', jump_range_text='15.11/16.02Ly', status='DigestRecieved',
                depot_available=0, complete_available=0, categories=(),
            ),
            external_panel=ExternalPanelRootView(active_mission_count=0),
        )

        class _TargetedUIRootReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return cur_focus['snap'], time.monotonic_ns()

            def read_ui_root_snapshot(self, context, **kwargs):
                root_calls.append(dict(kwargs))
                return st_snap, time.monotonic_ns()

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ok')

        stop = threading.Event()
        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _TargetedUIRootReader(),
        )
        prov.bind_input_gate(gate)
        prov.set_gui_focus(5)
        prov.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            deadline = time.monotonic() + 1.5
            msgs = []
            while time.monotonic() < deadline and not msgs:
                msgs = prov.poll_messages(verified_only=True)
                if not msgs:
                    time.sleep(0.01)
            self.assertEqual(len(msgs), 1)
            prov.message_started(msgs[0])
            prov.message_finished(msgs[0], {'outcome': 'completed'}, True)

            # Entry call for StationMenu2App must skip MissionBoard, audio_player, and extra_contexts.
            self.assertEqual(len(root_calls), 1)
            self.assertFalse(root_calls[0].get('include_mission_board', True))
            self.assertFalse(root_calls[0].get('include_audio_player', True))
            self.assertFalse(root_calls[0].get('include_extra_contexts', True))
            # Partial focus cache must NOT satisfy full_only=True Dashboard requests.
            self.assertIsNotNone(prov.latest_ui_root_snapshot(max_age_s=5.0))
            self.assertIsNone(prov.latest_ui_root_snapshot(max_age_s=5.0, full_only=True))

            # Arrow to another StationMenu button -> ZERO additional UIRoot calls.
            cur_focus['snap'] = UIFocusSnapshot(
                screen_kind='station_service', root_class='StationMenu2App', screen_label='정거장 서비스',
                section_name=None, section_label=None, popup_label=None,
                control_name=None, control_class='NavigationStationButton',
                texts=('Commodities market', 'High Tech'), enabled=True,
            )
            gate.event(ord('S'), True)
            gate.event(ord('S'), False)
            deadline = time.monotonic() + 1.5
            msgs2 = []
            while time.monotonic() < deadline and not msgs2:
                msgs2 = prov.poll_messages(verified_only=True)
                if not msgs2:
                    time.sleep(0.01)
            self.assertEqual(len(msgs2), 1)
            self.assertEqual(len(root_calls), 1)

            # On-demand Dashboard request uses include_outfitting_items=False and marks snapshot full.
            full_snap = prov.request_ui_root_snapshot(timeout=1.0)
            self.assertIsNotNone(full_snap)
            self.assertEqual(len(root_calls), 2)
            self.assertFalse(root_calls[1].get('include_outfitting_items', True))
            self.assertIsNotNone(prov.latest_ui_root_snapshot(max_age_s=5.0, full_only=True))
        finally:
            stop.set()
            self.assertTrue(prov.stop().complete)

    def test_outfitting_itemslot_description_only_refresh_dedups_standard_preserves_repeat_and_verbose_ko_en(self):
        for lang, spec_prefix in (('ko', '스펙: '), ('en', 'Specs: ')):
            with self.subTest(lang=lang), use_language(lang):
                f1 = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_slots:Optional Internal',
                    section_label='Optional Internal 슬롯', popup_label=None,
                    control_name=None, control_class='itemRenderers::ItemSlot',
                    texts=('Class 2', 'Cargo Rack (CAP: 4)', '2E'),
                    description=f'{spec_prefix}Cargo capacity: 2',
                    focused_index=4, enabled=True, slot_id=4300,
                )
                f2 = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_slots:Optional Internal',
                    section_label='Optional Internal 슬롯', popup_label=None,
                    control_name=None, control_class='itemRenderers::ItemSlot',
                    texts=('Class 2', 'Cargo Rack (CAP: 4)', '2E'),
                    description=f'{spec_prefix}Cargo capacity: 4',
                    focused_index=4, enabled=True, slot_id=4300,
                )
                # Standard verbosity: f2 must NOT double-speak, yet repeat(full=True) sees fresh f2 specs!
                prov_std = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov_std._context = CONTEXT
                prov_std._host_stop = threading.Event()
                prov_std._gui_focus = 5
                prov_std.set_verbosity('normal')
                self.assertTrue(prov_std._publish(f1, time.monotonic_ns(), None))
                m1 = prov_std._pending
                self.assertIsNotNone(m1)
                prov_std.message_started(m1)
                prov_std.message_finished(m1, {'outcome': 'completed'}, True)

                self.assertFalse(prov_std._publish(f2, time.monotonic_ns(), None))
                self.assertIsNone(prov_std._pending)
                rep = prov_std.repeat_messages()
                self.assertEqual(len(rep), 1)
                self.assertIn('Cargo capacity: 4', rep[0].text)

                # Verbose verbosity: f2 specs ARE spoken, so f2 must still publish the updated specs!
                prov_verb = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov_verb._context = CONTEXT
                prov_verb._gui_focus = 5
                prov_verb.set_verbosity('verbose')
                self.assertTrue(prov_verb._publish(f1, time.monotonic_ns(), None))
                mv1 = prov_verb._pending
                self.assertIsNotNone(mv1)
                self.assertIn('Cargo capacity: 2', mv1.text)
                prov_verb.message_started(mv1)
                prov_verb.message_finished(mv1, {'outcome': 'completed'}, True)

                self.assertTrue(prov_verb._publish(f2, time.monotonic_ns(), None))
                mv2 = prov_verb._pending
                self.assertIsNotNone(mv2)
                self.assertIn('Cargo capacity: 4', mv2.text)

    def test_outfitting_adjacent_disabled_item_slots_distinct_slot_id_with_none_index_ko_en(self):
        from native.hubs.ui_root import (
            OutfittingRootView,
            OutfittingSlotView,
            ScaleformRootGate,
            UIRootSnapshot,
        )

        ui_root = UIRootSnapshot(
            status=None, active_contexts=('outfitting',), game_state={}, gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Cobra Mk III', credits_balance=88781, insurance_cost=28220,
                stored_modules_count=2, max_stored_modules=600, ship_is_hot=False,
                invalid_slot_reason='', groups=(), items_by_category={},
                item_slots=(
                    OutfittingSlotView('4500', 'Slot 7', 'Supercruise Assist', module_size=1, module_class='E', is_empty=False, slot_size=1, enabled=False),
                    OutfittingSlotView('4600', 'Slot 8', 'Advanced Docking Computer', module_size=1, module_class='E', is_empty=False, slot_size=1, enabled=False),
                ),
            ),
        )
        for lang, occ_tok, inc_tok in (
            ('ko', '점유됨', '장착 불가'),
            ('en', 'Occupied', 'Incompatible'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                s_a = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_equip_slots:Optional Internal:Cargo Rack',
                    section_label='슬롯 선택', popup_label=None, control_name=None,
                    control_class='itemRenderers::ItemSlot',
                    texts=('Class 1', occ_tok, inc_tok), description=None,
                    focused_index=None, enabled=True, slot_id=4500,
                )
                s_b = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_equip_slots:Optional Internal:Cargo Rack',
                    section_label='슬롯 선택', popup_label=None, control_name=None,
                    control_class='itemRenderers::ItemSlot',
                    texts=('Class 1', occ_tok, inc_tok), description=None,
                    focused_index=None, enabled=True, slot_id=4600,
                )
                s_a_idx = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_equip_slots:Optional Internal:Cargo Rack',
                    section_label='슬롯 선택', popup_label=None, control_name=None,
                    control_class='itemRenderers::ItemSlot',
                    texts=('Class 1', occ_tok, inc_tok), description=None,
                    focused_index=6, enabled=True, slot_id=4500,
                )
                self.assertNotEqual(s_a.signature, s_b.signature)
                self.assertTrue(UIProvider._is_transient_index_drop(s_a_idx, s_a))
                self.assertFalse(UIProvider._is_transient_index_drop(s_a_idx, s_b))

                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                prov._gui_focus = 5
                now_ns = time.monotonic_ns()
                prov._last_ui_root_snapshot = ui_root
                prov._last_ui_root_ns = now_ns

                self.assertTrue(prov._publish(s_a, now_ns, None))
                m1 = prov._pending
                self.assertIsNotNone(m1)
                self.assertIn('1E Supercruise Assist', m1.text)
                prov.message_started(m1)
                prov.message_finished(m1, {'outcome': 'completed'}, True)

                self.assertTrue(prov._publish(s_b, now_ns + 1000, None))
                m2 = prov._pending
                self.assertIsNotNone(m2)
                self.assertIn('1E Advanced Docking Computer', m2.text)

    def test_ui_package_exports_and_transitions_mixin_compose(self):
        import importlib.util
        from elite_access.ui import (
            MessagesMixin,
            MonitorPollingMixin,
            PollingMixin,
            RequestPollingMixin,
            SnapshotsMixin,
            TransitionsMixin,
            _DefaultScaleformReader,
            _resolve_collector_binary,
        )
        self.assertIsNone(importlib.util.find_spec('elite_access.ui_provider'))
        for mixin in (
            PollingMixin,
            RequestPollingMixin,
            MonitorPollingMixin,
            TransitionsMixin,
            SnapshotsMixin,
            MessagesMixin,
        ):
            self.assertTrue(issubclass(UIProvider, mixin))
        self.assertTrue(callable(_resolve_collector_binary))
        self.assertTrue(callable(getattr(_DefaultScaleformReader, 'read_focus', None)))
        for attr in (
            '_run',
            '_poll_native_status_and_requests',
            '_poll_cockpit_monitors',
            '_publish',
            '_publish_async_ui_root_header',
            '_wait_slice',
            '_needs_submenu_transition_confirm',
            'request_hud_snapshot',
            'poll_messages',
            'status',
            'stop',
        ):
            self.assertTrue(callable(getattr(UIProvider, attr, None)))

    def test_cockpit_monitors_back_off_on_terminal_input_gate_ko_en(self):
        from elite_access.input_observation import InputEpochGate

        for lang in ('ko', 'en'):
            for mode, terminal_action in (
                ('orbital', 'fail'),
                ('radar', 'fail'),
                ('orbital', 'stop'),
                ('radar', 'stop'),
            ):
                with self.subTest(lang=lang, mode=mode, terminal_action=terminal_action), use_language(lang):
                    host_calls = 0

                    def _host_check(ctx, _h):
                        nonlocal host_calls
                        host_calls += 1
                        return HostContextProof(ctx, 'tok', True, True)

                    class _CockpitReader:
                        def read_focus(self, context, *, gui_focus=None, should_abort=None):
                            return None

                        def read_orbital(self, context, **kwargs):
                            return None

                        def read_radar_snapshot(self, context):
                            return None

                        def close(self):
                            return CLOSED

                    stop = threading.Event()
                    owned = object()
                    gate = InputEpochGate(CONTEXT, owned)
                    gate.bind()
                    gate.foreground(True, neutral=True)
                    prov = UIProvider(
                        Path('C:/synthetic'),
                        host_check=_host_check,
                        _reader_factory=lambda _proj: _CockpitReader(),
                    )
                    prov.bind_input_gate(gate)
                    if mode == 'orbital':
                        prov.set_orbital_monitoring(True, interval_s=0.14)
                    else:
                        prov._cockpit_ui_absent_confirmed = True
                        prov.set_radar_monitoring(True, interval_s=0.20)
                    prov.start(CONTEXT, owned_handle=owned, stop=stop)
                    try:
                        time.sleep(0.05)
                        if terminal_action == 'fail':
                            gate.fail(RuntimeError('synthetic_hook_lost'))
                        else:
                            gate.stop()
                        time.sleep(0.03)
                        before = host_calls
                        time.sleep(0.18)
                        delta = host_calls - before
                        self.assertLessEqual(
                            delta,
                            12,
                            f'Expected bounded host_check calls during terminal gate backoff, got {delta}',
                        )
                    finally:
                        stop.set()
                        self.assertTrue(prov.stop().complete)

    def test_in_loop_host_verification_failure_fails_closed_and_clean_stop_has_no_error_ko_en(self):
        for lang in ('ko', 'en'):
            for scenario in ('owner_changed', 'invalid_proof', 'host_check_error', 'mid_loop_stop'):
                with self.subTest(lang=lang, scenario=scenario), use_language(lang):
                    stop = threading.Event()
                    host_calls = 0
                    close_calls = 0

                    def _host_check(ctx, _h):
                        nonlocal host_calls
                        host_calls += 1
                        if host_calls >= 3:
                            if scenario == 'owner_changed':
                                return HostContextProof(ctx, 'tok-new', True, True)
                            if scenario == 'invalid_proof':
                                return object()
                            if scenario == 'host_check_error':
                                raise ValueError('host_handle_unverified')
                        return HostContextProof(ctx, 'tok', True, True)

                    class _ClosingReader:
                        def read_focus(self, context, *, gui_focus=None, should_abort=None):
                            if scenario == 'mid_loop_stop':
                                stop.set()
                            return None

                        def close(self):
                            nonlocal close_calls
                            close_calls += 1
                            return CLOSED

                    prov = UIProvider(
                        Path('C:/synthetic'),
                        host_check=_host_check,
                        _reader_factory=lambda _proj: _ClosingReader(),
                    )
                    prov.start(CONTEXT, owned_handle=object(), stop=stop)
                    try:
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline and prov.status()['worker_alive']:
                            time.sleep(0.01)
                        st = prov.status()
                        self.assertFalse(st['worker_alive'])
                        self.assertEqual(close_calls, 1)
                        if scenario == 'mid_loop_stop':
                            self.assertEqual(st['reason'], 'stopped')
                            self.assertIsNone(st['error_type'])
                        else:
                            self.assertEqual(st['reason'], 'ui_provider_unavailable')
                            expected_err = 'ValueError' if scenario == 'host_check_error' else 'RuntimeError'
                            self.assertEqual(st['error_type'], expected_err)
                            self.assertFalse(prov.is_alive_healthy())
                            self.assertLessEqual(host_calls, 4)
                    finally:
                        stop.set()
                        self.assertTrue(prov.stop().complete)

    def test_outfitting_enriched_description_only_refresh_dedups_and_speaks_genuine_changes_ko_en(self):
        from native.hubs.ui_root import (
            OutfittingComparisonStatView,
            OutfittingRootView,
            OutfittingSlotView,
            ScaleformRootGate,
            UIRootSnapshot,
        )

        slot_root = UIRootSnapshot(
            status=None,
            active_contexts=('outfitting',),
            game_state={},
            gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Cobra Mk III',
                credits_balance=88781,
                insurance_cost=28220,
                stored_modules_count=2,
                max_stored_modules=600,
                ship_is_hot=False,
                invalid_slot_reason='',
                groups=(),
                items_by_category={},
                item_slots=(
                    OutfittingSlotView(
                        '5', 'Slot 2', 'Basic Discovery Scanner',
                        module_size=1, module_class='E', is_empty=False, slot_size=1, enabled=False,
                    ),
                ),
            ),
        )
        shop_root_a = UIRootSnapshot(
            status=None,
            active_contexts=('outfitting',),
            game_state={},
            gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Cobra Mk III',
                credits_balance=88781,
                insurance_cost=28220,
                stored_modules_count=2,
                max_stored_modules=600,
                ship_is_hot=False,
                invalid_slot_reason='',
                groups=(),
                items_by_category={},
                comparison_stats=(
                    OutfittingComparisonStatView('Mass', delta_text='+2 T', improved=False),
                ),
            ),
        )
        shop_root_b = UIRootSnapshot(
            status=None,
            active_contexts=('outfitting',),
            game_state={},
            gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Cobra Mk III',
                credits_balance=88781,
                insurance_cost=28220,
                stored_modules_count=2,
                max_stored_modules=600,
                ship_is_hot=False,
                invalid_slot_reason='',
                groups=(),
                items_by_category={},
                comparison_stats=(
                    OutfittingComparisonStatView('Jump Range', delta_text='+1.4 Ly', improved=True),
                ),
            ),
        )

        for lang, occ_tok, inc_tok, cur_prefix, spec_prefix in (
            ('ko', '점유됨', '장착 불가', '현재 1E Basic Discovery Scanner', '스펙: '),
            ('en', 'Occupied', 'Incompatible', 'Current 1E Basic Discovery Scanner', 'Specs: '),
        ):
            with self.subTest(lang=lang), use_language(lang):
                # 1. ItemSlot enriched via item_slots: description-only refresh must NOT double-speak,
                #    while repeat(full=True) still receives fresh f2 specs.
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                prov._gui_focus = 5
                prov.set_verbosity('normal')
                now_ns = time.monotonic_ns()
                prov._last_ui_root_snapshot = slot_root
                prov._last_ui_root_ns = now_ns
                prov._last_ui_root_class = 'Outfitting3App'

                slot_f1 = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_equip_slots:Optional Internal:Cargo Rack',
                    section_label='슬롯 선택', popup_label=None, control_name=None,
                    control_class='itemRenderers::ItemSlot',
                    texts=('Slot 2', 'Class 1', occ_tok, inc_tok), description=None,
                    focused_index=5, enabled=True, slot_id=5,
                )
                slot_f2 = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_equip_slots:Optional Internal:Cargo Rack',
                    section_label='슬롯 선택', popup_label=None, control_name=None,
                    control_class='itemRenderers::ItemSlot',
                    texts=('Slot 2', 'Class 1', occ_tok, inc_tok), description=f'{spec_prefix}Mass 2 T',
                    focused_index=5, enabled=True, slot_id=5,
                )
                self.assertTrue(prov._publish(slot_f1, now_ns, None))
                m1 = prov._pending
                self.assertIsNotNone(m1)
                self.assertIn(cur_prefix, m1.text)
                prov.message_started(m1)
                prov.message_finished(m1, {'outcome': 'completed'}, True)

                self.assertFalse(prov._publish(slot_f2, time.monotonic_ns(), None))
                self.assertIsNone(prov._pending)
                rep = prov.repeat_messages()
                self.assertEqual(len(rep), 1)
                self.assertIn(cur_prefix, rep[0].text)
                self.assertIn('Mass 2 T', rep[0].text)

                # 2. ShopItem enriched via comparison_stats: unchanged comparison_stats dedups,
                #    while a genuine comparison_stats update still speaks.
                t_shop = time.monotonic_ns()
                prov._last_ui_root_snapshot = shop_root_a
                prov._last_ui_root_ns = t_shop
                shop_f1 = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_shop_items', section_label='모듈 목록', popup_label=None,
                    control_name=None, control_class='itemRenderers::ShopItem',
                    texts=('2E', 'Cargo Rack (CAP: 4)', '3,250 Cr'), description=None,
                    focused_index=1, enabled=True,
                )
                shop_f2 = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_shop_items', section_label='모듈 목록', popup_label=None,
                    control_name=None, control_class='itemRenderers::ShopItem',
                    texts=('2E', 'Cargo Rack (CAP: 4)', '3,250 Cr'), description=f'{spec_prefix}Cargo 4',
                    focused_index=1, enabled=True,
                )
                shop_f3 = UIFocusSnapshot(
                    screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
                    section_name='outfitting_shop_items', section_label='모듈 목록', popup_label=None,
                    control_name=None, control_class='itemRenderers::ShopItem',
                    texts=('2E', 'Cargo Rack (CAP: 4)', '3,250 Cr'), description=f'{spec_prefix}Cargo 4 T',
                    focused_index=1, enabled=True,
                )
                self.assertTrue(prov._publish(shop_f1, time.monotonic_ns(), None))
                ms1 = prov._pending
                self.assertIsNotNone(ms1)
                self.assertIn('Mass +2 T', ms1.text)
                prov.message_started(ms1)
                prov.message_finished(ms1, {'outcome': 'completed'}, True)

                self.assertFalse(prov._publish(shop_f2, time.monotonic_ns(), None))
                self.assertIsNone(prov._pending)

                t_shop_b = time.monotonic_ns()
                prov._last_ui_root_snapshot = shop_root_b
                prov._last_ui_root_ns = t_shop_b
                self.assertTrue(prov._publish(shop_f3, t_shop_b, None))
                ms3 = prov._pending
                self.assertIsNotNone(ms3)
                self.assertIn('Jump Range +1.4 Ly', ms3.text)

                # 3. Late-arriving UIRootHub enrichment (None on f1 -> slot_root on f2) still speaks.
                prov_late = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov_late._context = CONTEXT
                prov_late._host_stop = threading.Event()
                prov_late._gui_focus = 5
                prov_late.set_verbosity('normal')
                self.assertTrue(prov_late._publish(slot_f1, now_ns, None))
                ml1 = prov_late._pending
                self.assertIsNotNone(ml1)
                self.assertIn(occ_tok, ml1.text)
                prov_late.message_started(ml1)
                prov_late.message_finished(ml1, {'outcome': 'completed'}, True)

                t_late = time.monotonic_ns()
                prov_late._last_ui_root_snapshot = slot_root
                prov_late._last_ui_root_ns = t_late
                prov_late._last_ui_root_class = 'Outfitting3App'
                self.assertTrue(prov_late._publish(slot_f2, t_late, None))
                ml2 = prov_late._pending
                self.assertIsNotNone(ml2)
                self.assertIn(cur_prefix, ml2.text)

    def test_rapid_datastore_screen_switch_pre_refreshes_immediately_and_throttles_failures_ko_en(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.ui_root import (
            MissionBoardRootView,
            MissionCategoryCountView,
            ScaleformRootGate,
            StationMenuRootView,
            UIRootSnapshot,
        )

        st_snap = UIRootSnapshot(
            status=None, active_contexts=('StationMenu',), game_state={}, gate=ScaleformRootGate(),
            station_menu=StationMenuRootView(station_name='Mawson Dock'),
        )
        mb_snap = UIRootSnapshot(
            status=None, active_contexts=('MissionBoard',), game_state={}, gate=ScaleformRootGate(),
            mission_board=MissionBoardRootView(
                commander_name='CMDR', credits_text='295,907 CR', missions_progress='2/20',
                cargo_capacity='26/26', jump_range_text='15.11/16.02Ly', status='DigestRecieved',
                depot_available=0, complete_available=1,
                categories=(
                    MissionCategoryCountView(1, 0, 'Transport', 3, 5, True),
                ),
            ),
        )

        for lang, expected_mb_summary in (
            ('ko', '진행 임무 2/20'),
            ('en', 'Active missions 2/20'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                st_focus = UIFocusSnapshot(
                    screen_kind='station_service', root_class='StationMenu2App', screen_label='정거장 서비스',
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='NavigationStationButton',
                    texts=('Mission Board',), enabled=True,
                )
                mb_focus = UIFocusSnapshot(
                    screen_kind='station_service', root_class='MissionBoardApp', screen_label='임무 게시판',
                    section_name=None, section_label=None, popup_label=None,
                    control_name=None, control_class='MissionCategoryButton',
                    texts=('Transport', '3', '/5'), enabled=True,
                )
                dialog_focus = UIFocusSnapshot(
                    screen_kind='dialog', root_class='GenericDialogApp', screen_label='대화 상자',
                    section_name=None, section_label=None, popup_label=None,
                    control_name='okBtn', control_class='Button',
                    texts=('OK',), enabled=True,
                )
                codex_focus_1 = UIFocusSnapshot(
                    screen_kind='codex', root_class='CodexApp', screen_label='코덱스',
                    section_name=None, section_label=None, popup_label=None,
                    control_name='codexBtn1', control_class='Button',
                    texts=('Discoveries',), enabled=True,
                )
                codex_focus_2 = UIFocusSnapshot(
                    screen_kind='codex', root_class='CodexApp', screen_label='코덱스',
                    section_name=None, section_label=None, popup_label=None,
                    control_name='codexBtn2', control_class='Button',
                    texts=('Knowledge Base',), enabled=True,
                )

                cur_focus = {'snap': st_focus}
                root_calls: list[dict] = []

                class _RapidSwitchReader:
                    def read_focus(self, context, *, gui_focus=None, should_abort=None):
                        return cur_focus['snap'], time.monotonic_ns()

                    def read_ui_root_snapshot(self, context, **kwargs):
                        root_calls.append(dict(kwargs))
                        if kwargs.get('include_codex'):
                            return None
                        if kwargs.get('include_mission_board'):
                            return mb_snap, time.monotonic_ns()
                        return st_snap, time.monotonic_ns()

                    def close(self):
                        return CLOSED

                def _wait_msg(provider):
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        msgs = provider.poll_messages(verified_only=True)
                        if msgs:
                            return msgs[0]
                        time.sleep(0.005)
                    self.fail('Timed out waiting for UIProvider message')

                stop = threading.Event()
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _RapidSwitchReader(),
                )
                prov.bind_input_gate(gate)
                prov.set_gui_focus(5)
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    # 1. Enter StationMenu2App first.
                    m_st = _wait_msg(prov)
                    prov.message_started(m_st)
                    prov.message_finished(m_st, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 1)
                    self.assertTrue(root_calls[0].get('include_station_menu'))
                    self.assertFalse(root_calls[0].get('include_mission_board'))

                    # 2. Switch immediately (<250ms) to MissionBoardApp: pre_refresh MUST run before _publish
                    #    and announce the MissionBoard entered-screen summary.
                    cur_focus['snap'] = mb_focus
                    gate.event(ord(' '), True)
                    gate.event(ord(' '), False)
                    m_mb = _wait_msg(prov)
                    prov.message_started(m_mb)
                    prov.message_finished(m_mb, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 2)
                    self.assertTrue(root_calls[1].get('include_mission_board'))
                    self.assertIn(expected_mb_summary, m_mb.text)
                    self.assertEqual(prov._last_ui_root_class, 'MissionBoardApp')

                    # 3. Visit non-DataStore screen: _last_ui_root_class must stay aligned with cached snapshot.
                    cur_focus['snap'] = dialog_focus
                    gate.event(ord('E'), True)
                    gate.event(ord('E'), False)
                    m_dlg = _wait_msg(prov)
                    prov.message_started(m_dlg)
                    prov.message_finished(m_dlg, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 2)
                    self.assertEqual(prov._last_ui_root_class, 'MissionBoardApp')

                    # 4. Returning from non-DataStore screen back to MissionBoardApp triggers a fresh pre_refresh.
                    cur_focus['snap'] = mb_focus
                    gate.event(ord('B'), True)
                    gate.event(ord('B'), False)
                    m_mb2 = _wait_msg(prov)
                    prov.message_started(m_mb2)
                    prov.message_finished(m_mb2, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 3)
                    self.assertTrue(root_calls[2].get('include_mission_board'))

                    # 5. Failed/None UIRootHub read on CodexApp must throttle same-class retries for 250ms.
                    cur_focus['snap'] = codex_focus_1
                    gate.event(ord('C'), True)
                    gate.event(ord('C'), False)
                    m_c1 = _wait_msg(prov)
                    prov.message_started(m_c1)
                    prov.message_finished(m_c1, {'outcome': 'completed'}, True)
                    codex_calls_after_first = sum(1 for c in root_calls if c.get('include_codex'))
                    self.assertEqual(codex_calls_after_first, 1)

                    cur_focus['snap'] = codex_focus_2
                    gate.event(ord('S'), True)
                    gate.event(ord('S'), False)
                    m_c2 = _wait_msg(prov)
                    prov.message_started(m_c2)
                    prov.message_finished(m_c2, {'outcome': 'completed'}, True)
                    codex_calls_after_second = sum(1 for c in root_calls if c.get('include_codex'))
                    self.assertEqual(codex_calls_after_second, 1)
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)

    def test_mission_board_category_hydration_check_uses_real_fields_and_skips_repoll_ko_en(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.ui_root import (
            MissionBoardRootView,
            MissionCategoryCountView,
            ScaleformRootGate,
            UIRootSnapshot,
        )

        mb_cat_1 = UIFocusSnapshot(
            screen_kind='station_service', root_class='MissionBoardApp', screen_label='임무 게시판',
            section_name=None, section_label=None, popup_label=None,
            control_name=None, control_class='MissionCategoryButton',
            texts=('Transport', '3', '/5'), focused_index=0, enabled=True,
        )
        mb_cat_2 = UIFocusSnapshot(
            screen_kind='station_service', root_class='MissionBoardApp', screen_label='임무 게시판',
            section_name=None, section_label=None, popup_label=None,
            control_name=None, control_class='MissionCategoryButton',
            texts=('Combat', '0', '/2'), focused_index=1, enabled=True,
        )

        def _make_mb_root(categories):
            return UIRootSnapshot(
                status=None, active_contexts=('MissionBoard',), game_state={}, gate=ScaleformRootGate(),
                mission_board=MissionBoardRootView(
                    commander_name='CMDR', credits_text='295,907 CR', missions_progress='1/20',
                    cargo_capacity='26/26', jump_range_text='15.11/16.02Ly', status='DigestRecieved',
                    depot_available=0, complete_available=0, categories=categories,
                ),
            )

        no_mb_root = UIRootSnapshot(
            status=None, active_contexts=(), game_state={}, gate=ScaleformRootGate(), mission_board=None,
        )
        empty_cats_root = _make_mb_root(())
        zero_cats_root = _make_mb_root((
            MissionCategoryCountView(1, 0, 'Transport', 0, 0, False),
        ))
        hydrated_current_root = _make_mb_root((
            MissionCategoryCountView(1, 0, 'Transport', 3, 5, True),
            MissionCategoryCountView(2, 1, 'Combat', 0, 2, True),
        ))
        hydrated_max_only_root = _make_mb_root((
            MissionCategoryCountView(2, 1, 'Combat', 0, 2, True),
        ))

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Unit assertions on _needs_intra_screen_ui_root_refresh.
                for unhydrated in (no_mb_root, empty_cats_root, zero_cats_root):
                    self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
                        'MissionBoardApp', mb_cat_1, mb_cat_1, unhydrated, elapsed_since_poll=0.10,
                    ))
                    self.assertTrue(UIProvider._needs_intra_screen_ui_root_refresh(
                        'MissionBoardApp', mb_cat_1, mb_cat_1, unhydrated, elapsed_since_poll=0.30,
                    ))
                for hydrated in (hydrated_current_root, hydrated_max_only_root):
                    self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
                        'MissionBoardApp', mb_cat_1, mb_cat_1, hydrated, elapsed_since_poll=5.0,
                    ))
                    self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
                        'MissionBoardApp', mb_cat_2, mb_cat_1, hydrated, elapsed_since_poll=5.0,
                    ))

                # 2. Live worker verification: arrowing across hydrated Mission Board categories
                #    after >0.30s does NOT trigger redundant read_ui_root_snapshot calls.
                cur_focus = {'snap': mb_cat_1}
                root_calls = 0

                class _HydratedMissionBoardReader:
                    def read_focus(self, context, *, gui_focus=None, should_abort=None):
                        return cur_focus['snap'], time.monotonic_ns()

                    def read_ui_root_snapshot(self, context, **kwargs):
                        nonlocal root_calls
                        root_calls += 1
                        return hydrated_current_root, time.monotonic_ns()

                    def close(self):
                        return CLOSED

                def _wait_msg(provider):
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        msgs = provider.poll_messages(verified_only=True)
                        if msgs:
                            return msgs[0]
                        time.sleep(0.005)
                    self.fail('Timed out waiting for MissionBoard UIProvider message')

                stop = threading.Event()
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _HydratedMissionBoardReader(),
                )
                prov.bind_input_gate(gate)
                prov.set_gui_focus(5)
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    m1 = _wait_msg(prov)
                    prov.message_started(m1)
                    prov.message_finished(m1, {'outcome': 'completed'}, True)
                    self.assertEqual(root_calls, 1)

                    # Exceed the 0.25s threshold and arrow to the next category: still only 1 read!
                    time.sleep(0.32)
                    cur_focus['snap'] = mb_cat_2
                    gate.event(ord('S'), True)
                    gate.event(ord('S'), False)
                    m2 = _wait_msg(prov)
                    prov.message_started(m2)
                    prov.message_finished(m2, {'outcome': 'completed'}, True)
                    self.assertEqual(root_calls, 1)
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)

    def test_nav_row_distance_only_refresh_dedups_and_preserves_repeat_focus_popup_reopen_ko_en(self):
        from elite_access.input_observation import InputEpochGate

        def _nav_snap(
            texts,
            *,
            root_class='CockpitExternalPanelApp',
            screen_label='외부 패널',
            section_name='LocationPanelNew',
            section_label='내비게이션',
            popup_label=None,
            control_name='navRow0',
            control_class='LocationRow',
            focused_index=0,
            slot_id=None,
            enabled=True,
            toggled=None,
            expanded=None,
            description=None,
        ):
            return UIFocusSnapshot(
                screen_kind='cockpit_panel',
                root_class=root_class,
                screen_label=screen_label,
                section_name=section_name,
                section_label=section_label,
                popup_label=popup_label,
                control_name=control_name,
                control_class=control_class,
                texts=texts,
                description=description,
                focused_index=focused_index,
                enabled=enabled,
                toggled=toggled,
                expanded=expanded,
                gui_focus=2,
                slot_id=slot_id,
            )

        # 1. Helper unit checks: scoped roots/sections, all distance formats, and strict identity guards.
        for root_cls in ('CockpitExternalPanelApp', 'CockpitLeftPanelApp'):
            for sec_nm in ('LocationPanelNew', 'locationPanel', 'instance1062'):
                base = _nav_snap(
                    ('Coelho Station', '9.80Mm'),
                    root_class=root_cls,
                    section_name=sec_nm,
                    section_label='Navigation',
                    control_name=None,
                    control_class='components.itemRenderers::LocationRow',
                )
                for dist in ('9.83Mm', '10.00Mm', '1,234.56 km', '< 1.00Mm', '850km', '450m', '12.4Ls', '2.5kLs', '4.30Ly', '4.30LY'):
                    tick = _nav_snap(
                        ('Coelho Station', dist),
                        root_class=root_cls,
                        section_name=sec_nm,
                        section_label='Navigation',
                        control_name=None,
                        control_class='components.itemRenderers::LocationRow',
                    )
                    self.assertTrue(
                        UIProvider._is_nav_distance_only_refresh(base, tick),
                        f'Expected True for {root_cls}/{sec_nm} distance={dist}',
                    )

        # Dynamic Scaleform instance containers on non-Navigation tabs (e.g. Contacts / Transactions) must NOT suppress.
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            _nav_snap(
                ('Pirate Ship', '1.20km'),
                section_name='instance2048',
                section_label='Contacts',
                control_name=None,
                control_class='components.itemRenderers::ContactRow',
            ),
            _nav_snap(
                ('Pirate Ship', '1.10km'),
                section_name='instance2048',
                section_label='Contacts',
                control_name=None,
                control_class='components.itemRenderers::ContactRow',
            ),
        ))
        # Popups with identical popup_label must never be suppressed by nav-row distance dedup.
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            _nav_snap(('Robinson Town', '149Ls'), section_name='instance1062', section_label='Navigation', popup_label='Info'),
            _nav_snap(('Robinson Town', '148Ls'), section_name='instance1062', section_label='Navigation', popup_label='Info'),
        ))

        base = _nav_snap(('Coelho Station', '9.80Mm'))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(None, base))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(base, None))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(base, base))
        # Wrong root_class or wrong section_name must never suppress (e.g. Station Market prices/timers).
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            _nav_snap(('Water', '100m'), root_class='TradeCargoMenu2App', section_name='LocationPanelNew'),
            _nav_snap(('Water', '105m'), root_class='TradeCargoMenu2App', section_name='LocationPanelNew'),
        ))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            _nav_snap(('Courier Mission', '9.80Mm'), section_name='MissionManagementNew'),
            _nav_snap(('Courier Mission', '9.83Mm'), section_name='MissionManagementNew'),
        ))
        # Pure-distance tuple without non-distance identity token must not suppress silently.
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            _nav_snap(('9.80Mm',)),
            _nav_snap(('9.83Mm',)),
        ))
        # Changed focus identity / tag / destination name must NOT suppress.
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            base, _nav_snap(('Coelho Station', '9.83Mm'), focused_index=1),
        ))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            base, _nav_snap(('Coelho Station', '9.83Mm'), popup_label='Info'),
        ))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            base, _nav_snap(('Coelho Station', '9.83Mm'), description='Locked'),
        ))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            base, _nav_snap(('Coelho Station', '9.83Mm', 'Target')),
        ))
        self.assertFalse(UIProvider._is_nav_distance_only_refresh(
            base, _nav_snap(('Mawson Dock', '9.83Mm')),
        ))

        # 2. Live UIProvider worker test in both KO and EN.
        for lang, screen_lbl, nav_lbl, info_lbl, ord1, ord2 in (
            ('ko', '외부 패널', '내비게이션', '정보', '1번째', '2번째'),
            ('en', 'External Panel', 'Navigation', 'Info', 'item 1', 'item 2'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                tick_distances = (
                    '9.83Mm',
                    '10.00Mm',
                    '1,234.56 km',
                    '< 1.00Mm',
                    '850km',
                    '450m',
                    '12.4Ls',
                    '2.5kLs',
                    '4.30Ly',
                )
                row0_init = _nav_snap(
                    ('Coelho Station', '9.80Mm'),
                    screen_label=screen_lbl,
                    section_label=nav_lbl,
                    focused_index=0,
                )
                row0_ticks = [
                    _nav_snap(
                        ('Coelho Station', d),
                        screen_label=screen_lbl,
                        section_label=nav_lbl,
                        focused_index=0,
                    )
                    for d in tick_distances
                ]
                row1 = _nav_snap(
                    ('Nav Beacon', '1.20Ls'),
                    screen_label=screen_lbl,
                    section_label=nav_lbl,
                    control_name='navRow1',
                    focused_index=1,
                )
                row0_return = _nav_snap(
                    ('Coelho Station', '10.1Mm'),
                    screen_label=screen_lbl,
                    section_label=nav_lbl,
                    focused_index=0,
                )
                row0_popup = _nav_snap(
                    ('Coelho Station', '10.2Mm'),
                    screen_label=screen_lbl,
                    section_label=nav_lbl,
                    popup_label=info_lbl,
                    focused_index=0,
                )
                row0_popup_closed = _nav_snap(
                    ('Coelho Station', '10.3Mm'),
                    screen_label=screen_lbl,
                    section_label=nav_lbl,
                    popup_label=None,
                    focused_index=0,
                )
                row0_reopened = _nav_snap(
                    ('Coelho Station', '10.5Mm'),
                    screen_label=screen_lbl,
                    section_label=nav_lbl,
                    focused_index=0,
                )

                lock = threading.Lock()
                ticks_done = threading.Event()
                absent_done = threading.Event()
                state = {'queue': [row0_init], 'tick_mode': False, 'absent_target': 0}

                class _NavTickerReader:
                    def read_focus(self, context, *, gui_focus=None, should_abort=None):
                        with lock:
                            q = state['queue']
                            if len(q) > 1:
                                item = q.pop(0)
                            else:
                                item = q[0]
                            if state['tick_mode'] and len(q) == 1 and item is row0_ticks[-1]:
                                ticks_done.set()
                            if state['absent_target'] > 0 and item is None:
                                state['absent_target'] -= 1
                                if state['absent_target'] == 0:
                                    absent_done.set()
                        return None if item is None else (item, time.monotonic_ns())

                    def close(self):
                        return CLOSED

                def _wait_msg(prov):
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        if prov.publication_ready.wait(0.05):
                            msgs = prov.poll_messages(verified_only=True)
                            if msgs:
                                return msgs[0]
                    self.fail('Timed out waiting for UIProvider message')

                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _NavTickerReader(),
                )
                prov.IDLE_POLL_SECONDS = 0.01
                prov.SETTLE_POLL_SECONDS = 0.005
                prov.ABSENT_POLL_SECONDS = 0.01
                prov.bind_input_gate(gate)
                prov.set_gui_focus(2)
                stop = threading.Event()
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    # 1. Initial focus announces full panel + section + row + distance + ordinal.
                    m0 = _wait_msg(prov)
                    self.assertEqual(m0.text, f'{screen_lbl}, {nav_lbl}, Coelho Station, 9.80Mm, {ord1}')
                    prov.message_started(m0)
                    prov.message_finished(m0, {'outcome': 'completed', 'status_code': 0}, True)
                    prov.publication_ready.clear()

                    # 2. Feed 9 ticking distance updates across m/km/Mm/Ls/kLs/Ly with zero key presses.
                    with lock:
                        state['queue'] = list(row0_ticks)
                        state['tick_mode'] = True
                    self.assertTrue(ticks_done.wait(1.5))
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline and prov._current_snapshot is not row0_ticks[-1]:
                        time.sleep(0.005)
                    self.assertIs(prov._current_snapshot, row0_ticks[-1])
                    self.assertEqual(prov.poll_messages(verified_only=True), [])
                    self.assertFalse(prov.publication_ready.is_set())

                    # 3. Repeat speaks the freshest silent distance (4.30Ly) immediately.
                    rep = prov.repeat_messages()
                    self.assertEqual(len(rep), 1)
                    self.assertEqual(rep[0].text, f'{screen_lbl}, {nav_lbl}, Coelho Station, 4.30Ly, {ord1}')

                    # 4. Focus move row 0 -> row 1 -> row 0 announces immediately with fresh distances.
                    with lock:
                        state['tick_mode'] = False
                        state['queue'] = [row1]
                    gate.event(ord('S'), True)
                    gate.event(ord('S'), False)
                    m1 = _wait_msg(prov)
                    self.assertEqual(m1.text, f'Nav Beacon, 1.20Ls, {ord2}')
                    prov.message_started(m1)
                    prov.message_finished(m1, {'outcome': 'completed', 'status_code': 0}, True)
                    prov.publication_ready.clear()

                    with lock:
                        state['queue'] = [row0_return]
                    gate.event(ord('W'), True)
                    gate.event(ord('W'), False)
                    m2 = _wait_msg(prov)
                    self.assertEqual(m2.text, f'Coelho Station, 10.1Mm, {ord1}')
                    prov.message_started(m2)
                    prov.message_finished(m2, {'outcome': 'completed', 'status_code': 0}, True)
                    prov.publication_ready.clear()

                    # 5. Opening and closing row detail popup announces immediately.
                    with lock:
                        state['queue'] = [row0_popup]
                    gate.event(ord(' '), True)
                    gate.event(ord(' '), False)
                    m_pop = _wait_msg(prov)
                    self.assertEqual(m_pop.text, f'{info_lbl}, Coelho Station, 10.2Mm, {ord1}')
                    prov.message_started(m_pop)
                    prov.message_finished(m_pop, {'outcome': 'completed', 'status_code': 0}, True)
                    prov.publication_ready.clear()

                    with lock:
                        state['queue'] = [row0_popup_closed]
                    gate.event(0x08, True)
                    gate.event(0x08, False)
                    m_pop_close = _wait_msg(prov)
                    self.assertEqual(m_pop_close.text, f'{nav_lbl}, Coelho Station, 10.3Mm, {ord1}')
                    prov.message_started(m_pop_close)
                    prov.message_finished(m_pop_close, {'outcome': 'completed', 'status_code': 0}, True)
                    prov.publication_ready.clear()

                    # 6. Closing panel (None x3 -> _absent_streak >= 3) and re-opening announces full header + fresh distance.
                    with lock:
                        state['absent_target'] = 4
                        state['queue'] = [None]
                    self.assertTrue(absent_done.wait(1.5))
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline and prov._prev_announced is not None:
                        time.sleep(0.005)
                    self.assertIsNone(prov._prev_announced)
                    with lock:
                        state['queue'] = [row0_reopened]
                    m_reopen = _wait_msg(prov)
                    self.assertEqual(m_reopen.text, f'{screen_lbl}, {nav_lbl}, Coelho Station, 10.5Mm, {ord1}')
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)

    def test_defers_transient_map_bookmark_hydration_up_to_8_ticks_without_changing_cockpit_cap(self):
        from elite_access.input_observation import InputEpochGate

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)

                hydrating = UIFocusSnapshot(
                    screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                    section_name='leftHandPanel', section_label='Bookmarks', popup_label=None,
                    control_name='panelsViewStack', control_class='core.components::ViewStack',
                    texts=(), is_wait_state=True, gui_focus=6,
                )
                cue = '북마크 2개, 아래 키로 선택' if lang == 'ko' else '2 bookmarks, press Down to select'
                populated = UIFocusSnapshot(
                    screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                    section_name='leftHandPanel', section_label='Bookmarks', popup_label=None,
                    control_name='panelsViewStack', control_class='core.components::ViewStack',
                    texts=(cue,), is_wait_state=False, gui_focus=6,
                )
                state = {'polls': 0}

                class _HydrateReader:
                    def read_focus(self, context, *, gui_focus, should_abort=None):
                        state['polls'] += 1
                        if state['polls'] <= 6:
                            return (hydrating, time.monotonic_ns())
                        return (populated, time.monotonic_ns())

                    def close(self):
                        return CLOSED

                provider = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _HydrateReader(),
                )
                provider.IDLE_POLL_SECONDS = 0.05
                provider.SETTLE_POLL_SECONDS = 0.005
                provider.bind_input_gate(gate)
                provider.set_gui_focus(6)
                stop = threading.Event()
                provider.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    self.assertEqual(provider.EMPTY_SECTION_MAX_DEFERS, 12)
                    self.assertTrue(provider.publication_ready.wait(2.0))
                    msgs = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(msgs), 1)
                    self.assertIn(cue, msgs[0].text)
                    self.assertNotIn('항목 없음', msgs[0].text)
                    self.assertNotIn('No items', msgs[0].text)
                    self.assertGreaterEqual(state['polls'], 7)
                finally:
                    stop.set()
                    self.assertTrue(provider.stop().complete)

                # Persistently hydrating map_ui frame is bounded at 8 deferrals (9 total reads before publishing).
                owned2 = object()
                gate2 = InputEpochGate(CONTEXT, owned2)
                gate2.bind()
                gate2.foreground(True, neutral=True)
                persist_state = {'polls': 0}

                class _PersistHydrateReader:
                    def read_focus(self, context, *, gui_focus, should_abort=None):
                        persist_state['polls'] += 1
                        return (hydrating, time.monotonic_ns())

                    def close(self):
                        return CLOSED

                provider2 = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _PersistHydrateReader(),
                )
                provider2.IDLE_POLL_SECONDS = 0.05
                provider2.SETTLE_POLL_SECONDS = 0.005
                provider2.bind_input_gate(gate2)
                provider2.set_gui_focus(6)
                stop2 = threading.Event()
                provider2.start(CONTEXT, owned_handle=owned2, stop=stop2)
                try:
                    self.assertTrue(provider2.publication_ready.wait(2.0))
                    msgs2 = provider2.poll_messages(verified_only=True)
                    self.assertEqual(len(msgs2), 1)
                    self.assertNotIn('항목 없음', msgs2[0].text)
                    self.assertNotIn('No items', msgs2[0].text)
                    self.assertEqual(persist_state['polls'], 9)
                finally:
                    stop2.set()
                    self.assertTrue(provider2.stop().complete)

    def test_cold_start_keyup_resilience_and_diagnostics_ko_en(self):
        from unittest.mock import patch

        from elite_access.input_observation import InputEpochGate
        from native.hubs.scaleform.models import UIReadAborted
        from native.hubs.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD

        # Live status is read only on builds with ship pools, so give the synthetic build some.
        pools = next(iter(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD.values()))
        self.enterContext(patch.dict(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, {CONTEXT.build_id: pools}))

        s_main = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='start', control_class='HomeButton', texts=('START',),
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                state = {'focus_calls': 0, 'aborted': 0, 'status_calls': 0}
                allow_status_success = threading.Event()

                class _ColdStartReader:
                    def read_live_status(self, context):
                        state['status_calls'] += 1
                        if not allow_status_success.is_set():
                            raise RuntimeError(
                                r"collector failed at 'C:/Users/Alice Smith/file.exe' and D:\Program Files\Alice\bin.exe: denied"
                            )
                        return None

                    def read_focus(self, context, *, gui_focus, should_abort=None):
                        state['focus_calls'] += 1
                        if state['focus_calls'] == 1:
                            # Simulate a key-up arriving mid-cold-start read (e.g. Alt release).
                            gate.event(0xA4, False)
                            if callable(should_abort) and should_abort():
                                state['aborted'] += 1
                                raise UIReadAborted()
                        return (s_main, time.monotonic_ns())

                    def close(self):
                        return CLOSED

                provider = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _ColdStartReader(),
                )
                provider.IDLE_POLL_SECONDS = 0.03
                provider.bind_input_gate(gate)
                stop = threading.Event()
                provider.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    self.assertTrue(provider.publication_ready.wait(2.0))
                    msgs = provider.poll_messages(verified_only=True)
                    self.assertEqual(len(msgs), 1)
                    self.assertIn('START', msgs[0].text)
                    self.assertEqual(state['aborted'], 0)
                    self.assertGreaterEqual(state['focus_calls'], 1)
                    st = provider.status()
                    self.assertGreaterEqual(st['focus_read_count'], 1)
                    self.assertEqual(st['last_observed_reason'], 'ui_focus:main_menu')
                    # Unconditionally verify first read_live_status error was captured and path-scrubbed.
                    err = st['native_status_last_error']
                    self.assertIsNotNone(err)
                    self.assertIn('<path>', err)
                    self.assertIn('denied', err)
                    self.assertNotIn('Alice', err)
                    self.assertNotIn('Program Files', err)
                    # Allow read_live_status() to succeed and wait until error clears.
                    allow_status_success.set()
                    deadline = time.monotonic() + 2.0
                    while provider.status()['native_status_last_error'] is not None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertIsNone(provider.status()['native_status_last_error'])
                    # Foreground loss resets reason, while preserving last_observed_reason.
                    gate.foreground(False)
                    st_after = provider.status()
                    self.assertEqual(st_after['reason'], 'observed_input_pending')
                    self.assertEqual(st_after['last_observed_reason'], 'ui_focus:main_menu')
                finally:
                    stop.set()
                    self.assertTrue(provider.stop().complete)

    def test_main_menu_unfocused_fallback_publishes_cold_and_absorbs_transient_drop_ko_en(self):
        from elite_access.input_observation import InputEpochGate

        s_fallback = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name=None, control_class='MainMenuApp', texts=('START', 'SOCIAL', 'OPTIONS'),
        )
        s_start = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='start', control_class='HomeButton', texts=('START',),
        )
        s_options = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='options', control_class='HomeButton', texts=('OPTIONS',),
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Cold start unfocused MainMenuApp publishes immediately.
                owned1 = object()
                gate1 = InputEpochGate(CONTEXT, owned1)
                gate1.bind()
                gate1.foreground(True, neutral=True)
                p1 = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([s_fallback]),
                )
                p1.bind_input_gate(gate1)
                stop1 = threading.Event()
                p1.start(CONTEXT, owned_handle=owned1, stop=stop1)
                try:
                    self.assertTrue(p1.publication_ready.wait(2.0))
                    m0 = p1.poll_messages(verified_only=True)
                    self.assertEqual(len(m0), 1)
                    self.assertIn('START', m0[0].text)
                    self.assertIn('OPTIONS', m0[0].text)
                finally:
                    stop1.set()
                    self.assertTrue(p1.stop().complete)

                # 2. Transient 1-frame unfocused drop during submenu switch is absorbed.
                owned2 = object()
                gate2 = InputEpochGate(CONTEXT, owned2)
                gate2.bind()
                gate2.foreground(True, neutral=True)
                seq = {'n': 0}

                class _TransitionReader:
                    def read_focus(self, context, *, gui_focus, should_abort=None):
                        seq['n'] += 1
                        if seq['n'] == 1:
                            return (s_start, time.monotonic_ns())
                        if seq['n'] == 2:
                            return (s_fallback, time.monotonic_ns())
                        return (s_options, time.monotonic_ns())

                    def close(self):
                        return CLOSED

                p2 = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _TransitionReader(),
                )
                p2.IDLE_POLL_SECONDS = 0.015
                p2.SETTLE_POLL_SECONDS = 0.005
                p2.SUBMENU_TRANSITION_POLL_SECONDS = 0.01
                p2.SUBMENU_TRANSITION_CONFIRM_S = 0.25
                p2.bind_input_gate(gate2)
                stop2 = threading.Event()
                p2.start(CONTEXT, owned_handle=owned2, stop=stop2)
                try:
                    self.assertTrue(p2.publication_ready.wait(2.0))
                    m_first = p2.poll_messages(verified_only=True)
                    self.assertEqual([m.text for m in m_first], ['Main Menu, START'])
                    p2.message_started(m_first[0])
                    p2.message_finished(m_first[0], {'outcome': 'completed', 'status_code': 0}, True)
                    p2.publication_ready.clear()
                    self.assertTrue(p2.publication_ready.wait(2.0))
                    m_next = p2.poll_messages(verified_only=True)
                    self.assertEqual([m.text for m in m_next], ['OPTIONS'])
                finally:
                    stop2.set()
                    self.assertTrue(p2.stop().complete)

    def test_provider_stop_retains_and_retries_incomplete_reader_close(self):
        close_calls = []

        class _RetryCloseReader(_FakeReader):
            def close(self):
                close_calls.append(1)
                if len(close_calls) == 1:
                    return ProviderStopProof(detail='ui_provider_close_OSError')
                return CLOSED

        reader = _RetryCloseReader([])
        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: reader,
        )
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=object(), stop=stop)
        deadline = time.monotonic() + 2.0
        while provider._reader is not reader and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertIs(provider._reader, reader)
        stop.set()
        # First stop joins polling thread (whose finally failed close #1) and retries close #2.
        proof = provider.stop()
        self.assertTrue(proof.complete)
        self.assertIsNone(provider._reader)
        self.assertEqual(len(close_calls), 2)

        # Verify a second scenario where first stop() sees incomplete close and retains _reader.
        seq_calls = []

        class _AlwaysFailThenSucceedReader(_FakeReader):
            def close(self):
                seq_calls.append(1)
                if len(seq_calls) <= 2:
                    raise OSError('temporary_lock')
                return CLOSED

        reader2 = _AlwaysFailThenSucceedReader([])
        provider2 = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: reader2,
        )
        stop2 = threading.Event()
        provider2.start(CONTEXT, owned_handle=object(), stop=stop2)
        deadline2 = time.monotonic() + 2.0
        while provider2._reader is not reader2 and time.monotonic() < deadline2:
            time.sleep(0.005)
        self.assertIs(provider2._reader, reader2)
        stop2.set()
        p_fail = provider2.stop()
        self.assertFalse(p_fail.complete)
        self.assertIs(provider2._reader, reader2)
        p_ok = provider2.stop()
        self.assertTrue(p_ok.complete)
        self.assertIsNone(provider2._reader)
        self.assertEqual(len(seq_calls), 3)

    def test_request_focus_refresh_wakes_idle_worker_before_idle_poll_seconds(self):
        from elite_access.input_observation import InputEpochGate

        s1 = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::LHSMenuButton',
            texts=('Bookmarks',), focused_index=0,
        )
        s2 = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name=None, section_label=None, popup_label=None,
            control_name='map_selection', control_class='MapUIApp',
            texts=('Sol',),
        )
        state = {'snap': s1}

        class _LiveSwapReader:
            def read_focus(self, context, *, gui_focus, should_abort=None):
                return state['snap'], time.monotonic_ns()

            def close(self):
                return CLOSED

        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _LiveSwapReader(),
        )
        prov.IDLE_POLL_SECONDS = 2.0
        prov.bind_input_gate(gate)
        prov.set_gui_focus(6)
        stop = threading.Event()
        prov.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            self.assertTrue(prov.publication_ready.wait(2.0))
            msgs = prov.poll_messages(verified_only=True)
            self.assertEqual(len(msgs), 1)
            prov.message_started(msgs[0])
            prov.message_finished(msgs[0], {'outcome': 'completed', 'status_code': 0}, True)
            # Swap focus without firing any human InputEpochGate event (simulates injected Tab pulse).
            state['snap'] = s2
            t0 = time.monotonic()
            snap, ts = prov.request_focus_refresh(timeout=0.5)
            elapsed = time.monotonic() - t0
            self.assertIsNotNone(snap)
            self.assertIsNotNone(ts)
            self.assertEqual(snap.control_name, 'map_selection')
            self.assertLess(elapsed, 0.5, f'Expected fast wake before 2.0s idle poll, took {elapsed:.3f}s')
        finally:
            stop.set()
            self.assertTrue(prov.stop().complete)

    def test_set_focus_speech_suppressed_mutes_hops_and_speaks_final_destination(self):
        s_start = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::LHSMenuButton',
            texts=('Bookmarks',), focused_index=0,
        )
        s_hop = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='gmNameSearchComponent', section_label='System search', popup_label=None,
            control_name='searchResultsList', control_class='core.components::VList',
            texts=('No search results',),
        )
        s_end = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='galaxyMapOverlay', section_label=None, popup_label=None,
            control_name='map_selection', control_class='MapUIApp',
            texts=('Inner Orion Spur',),
        )
        for lang, expected_prefix in (('ko', '3D 지도, Inner Orion Spur'), ('en', '3D map, Inner Orion Spur')):
            with self.subTest(lang=lang), use_language(lang):
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                prov._gui_focus = 6
                self.assertTrue(prov._publish(s_start, time.monotonic_ns(), None))
                m0 = prov._pending
                self.assertIsNotNone(m0)
                prov.message_started(m0)
                prov.message_finished(m0, {'outcome': 'completed'}, True)

                prov.set_focus_speech_suppressed(True)
                self.assertFalse(prov._publish(s_hop, time.monotonic_ns(), None))
                self.assertIsNone(prov._pending)
                cur_snap, _ = prov.current_focus_snapshot()
                self.assertIs(cur_snap, s_hop)

                self.assertFalse(prov._publish(s_end, time.monotonic_ns(), None))
                self.assertIsNone(prov._pending)
                cur_snap, _ = prov.current_focus_snapshot()
                self.assertIs(cur_snap, s_end)

                prov.set_focus_speech_suppressed(False)
                self.assertTrue(prov._publish(s_end, time.monotonic_ns(), None))
                m_final = prov._pending
                self.assertIsNotNone(m_final)
                self.assertEqual(m_final.text, expected_prefix)

    def test_galmap_monitor_polling_deferred_during_focus_speech_suppression(self):
        from elite_access.ui.polling import _PollLoopState

        calls = []

        class _GalMapReader:
            def read_galaxy_map(self, _ctx):
                calls.append(time.monotonic())
                return ('galmap_snap', time.monotonic_ns())

        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _GalMapReader(),
        )
        prov._context = CONTEXT
        prov._host_stop = threading.Event()
        prov._gui_focus = 6
        prov.set_galaxy_map_monitoring(True, callback=lambda _s: None, interval_s=0.10)
        loop_state = _PollLoopState()
        loop_state.last_galmap_monitor_poll = time.monotonic() - 0.50
        reader = _GalMapReader()

        # Deferred while focus speech suppression is active (within 3.0s starvation ceiling).
        prov.set_focus_speech_suppressed(True)
        prov._poll_native_status_and_requests(reader, loop_state, fg_ns=True)
        self.assertEqual(len(calls), 0)

        # Resumes immediately once suppression clears.
        prov.set_focus_speech_suppressed(False)
        prov._poll_native_status_and_requests(reader, loop_state, fg_ns=True)
        self.assertEqual(len(calls), 1)

        # Paused while navigating a MapUIApp panel (not on 3D map canvas).
        prov._current_snapshot = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::CheckboxButton',
            texts=('O-type Stars',),
            map_focus_meta={'zone': 'left_menu', 'subzone': 'left_subpanel'},
        )
        prov._on_map_canvas = False
        loop_state.last_galmap_monitor_poll = time.monotonic() - 0.50
        prov._poll_native_status_and_requests(reader, loop_state, fg_ns=True)
        self.assertEqual(len(calls), 1)

        # Runs again once back on the 3D map canvas.
        prov._on_map_canvas = True
        prov._poll_native_status_and_requests(reader, loop_state, fg_ns=True)
        self.assertEqual(len(calls), 2)

        # W/A/S/D camera presses (ui_press_epoch bump) do NOT defer 3D monitor while on map_canvas.
        class _BumpGate:
            def ui_press_epoch(self):
                return (99, 99)

            def wake_waiters(self):
                pass

        prov._input_gate = _BumpGate()
        prov._ui_press_epoch_seen = (1, 1)
        prov._settle_retries = 3
        prov._on_map_canvas = True
        loop_state.last_galmap_monitor_poll = time.monotonic() - 0.50
        prov._poll_native_status_and_requests(reader, loop_state, fg_ns=True)
        self.assertEqual(len(calls), 3)

        # Focus speech suppression (e.g. Tab zone switch) still defers even on map_canvas.
        prov.set_focus_speech_suppressed(True)
        loop_state.last_galmap_monitor_poll = time.monotonic() - 0.50
        prov._poll_native_status_and_requests(reader, loop_state, fg_ns=True)
        self.assertEqual(len(calls), 3)

        # Active text input (e.g. System search) pauses polling even when _current_snapshot is None.
        prov.set_focus_speech_suppressed(False)
        prov._current_snapshot = None
        prov._in_text_input = True
        loop_state.last_galmap_monitor_poll = time.monotonic() - 0.50
        prov._poll_native_status_and_requests(reader, loop_state, fg_ns=True)
        self.assertEqual(len(calls), 3)

    def test_galmap_monitor_default_interval_and_wake_signal(self):
        import queue
        from types import SimpleNamespace
        from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin

        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
        )
        self.assertAlmostEqual(prov._galmap_monitor_interval_s, 0.16, places=4)

        class _WakeWorker(GalaxyMapRuntimeMixin):
            def __init__(self):
                self._galaxy_map_samples = queue.SimpleQueue()
                self.provider = SimpleNamespace(publication_ready=threading.Event())

        worker = _WakeWorker()
        self.assertFalse(worker.provider.publication_ready.is_set())
        worker._on_galaxy_map_sample(object())
        self.assertTrue(worker.provider.publication_ready.is_set())
        self.assertFalse(worker._galaxy_map_samples.empty())

    def test_map_left_menu_skips_sync_ui_root_pre_refresh(self):
        from native.hubs.ui_root import MapUIRootView, ScaleformRootGate, UIRootSnapshot

        s_lhs = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Map mode', popup_label=None,
            control_name=None, control_class='components.itemRenderers::CheckboxButton',
            texts=('O-type Stars',),
            map_focus_meta={'zone': 'left_menu', 'subzone': 'left_subpanel'},
        )
        root_snap = UIRootSnapshot(
            status=None, active_contexts=('GalaxyMap',), game_state={}, gate=ScaleformRootGate(),
            map_ui=MapUIRootView(selected_system_name='Ross 780'),
        )
        root_calls = [0]

        class _MapLhsReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                return s_lhs, time.monotonic_ns()

            def read_ui_root_snapshot(self, _ctx, **_kw):
                root_calls[0] += 1
                return root_snap, time.monotonic_ns()

            def close(self):
                return CLOSED

        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _MapLhsReader(),
        )
        prov._gui_focus = 6
        stop = threading.Event()
        prov.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            self.assertTrue(prov.publication_ready.wait(1.0))
            self.assertEqual(root_calls[0], 0)
            msgs = prov.poll_messages(verified_only=True)
            self.assertEqual(len(msgs), 1)
        finally:
            stop.set()
            self.assertTrue(prov.stop().complete)

    def test_current_ui_root_snapshot_survives_left_alt_clear_live_past_30s(self):
        from native.hubs.ui_root import MapUIRootView, ScaleformRootGate, UIRootSnapshot

        s_panel = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='rightHandPanel', section_label='System Information', popup_label=None,
            control_name=None, control_class='MapUIApp',
            texts=('System Information', 'Kitchang Mu'),
        )
        root_snap = UIRootSnapshot(
            status=None, active_contexts=('GalaxyMap',), game_state={}, gate=ScaleformRootGate(),
            map_ui=MapUIRootView(selected_system_name='Kitchang Mu', distance_label='166.36Ly'),
        )
        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _FakeReader([]),
        )
        prov._context = CONTEXT
        prov._host_stop = threading.Event()
        prov._gui_focus = 6
        prov._last_ui_root_snapshot = root_snap
        prov._last_ui_root_class = 'MapUIApp'
        prov._last_ui_root_ns = time.monotonic_ns()

        self.assertTrue(prov._publish(s_panel, time.monotonic_ns(), None))
        m0 = prov._pending
        self.assertIsNotNone(m0)
        prov.message_started(m0)
        prov.message_finished(m0, {'outcome': 'completed'}, True)
        self.assertIs(prov.current_ui_root_snapshot(), root_snap)

        # Age UIRootSnapshot past 30s so latest_ui_root_snapshot(max_age_s=30.0) expires.
        prov._last_ui_root_ns = time.monotonic_ns() - int(40.0 * 1_000_000_000)
        self.assertIsNone(prov.latest_ui_root_snapshot(max_age_s=30.0))

        # Simulate Left Alt keydown advancing ui_press_epoch -> _clear_live_locked(keep_history=True).
        prov._clear_live_locked(keep_history=True)
        self.assertIsNone(prov._current_snapshot)
        self.assertIsNone(prov._current_ui_root)
        self.assertIs(prov.current_ui_root_snapshot(), root_snap)

        # Also survives when _last_ui_root_snapshot is None via _prev_announced_ui_root fallback.
        prov._last_ui_root_snapshot = None
        self.assertIs(prov.current_ui_root_snapshot(), root_snap)
        prov._last_ui_root_snapshot = root_snap

        # Dashboard pause returns None.
        prov._paused_for_dashboard = True
        self.assertIsNone(prov.current_ui_root_snapshot())
        prov._paused_for_dashboard = False

        # Confirmed cockpit UI absence returns None.
        prov._gui_focus = None
        prov._cockpit_ui_absent_confirmed = True
        self.assertIsNone(prov.current_ui_root_snapshot())
        prov._cockpit_ui_absent_confirmed = False

        # Full clear with no root class returns None (never matches None == None).
        prov._last_ui_root_class = None
        prov._clear_live_locked(keep_history=False)
        self.assertIsNone(prov.current_ui_root_snapshot())

    def test_set_focus_speech_suppressed_retarget_back_to_start_speaks_ko_and_en(self):
        s_start = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::LHSMenuButton',
            texts=('Bookmarks',), focused_index=0,
        )
        s_hop = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='galaxyMapOverlay', section_label=None, popup_label=None,
            control_name='map_selection', control_class='MapUIApp',
            texts=('Inner Orion Spur',),
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                prov._gui_focus = 6
                self.assertTrue(prov._publish(s_start, time.monotonic_ns(), None))
                m0 = prov._pending
                self.assertIsNotNone(m0)
                prov.message_started(m0)
                prov.message_finished(m0, {'outcome': 'completed'}, True)

                # 0-hop suppression: never moved off s_start -> must NOT double-speak on unsuppress.
                prov.set_focus_speech_suppressed(True)
                self.assertFalse(prov._publish(s_start, time.monotonic_ns(), None))
                prov.set_focus_speech_suppressed(False)
                self.assertFalse(prov._publish(s_start, time.monotonic_ns(), None))
                self.assertIsNone(prov._pending)

                # Hop away and retarget back to s_start -> MUST speak s_start on arrival.
                prov.set_focus_speech_suppressed(True)
                self.assertFalse(prov._publish(s_hop, time.monotonic_ns(), None))
                self.assertFalse(prov._publish(s_start, time.monotonic_ns(), None))
                prov.set_focus_speech_suppressed(False)
                self.assertTrue(prov._publish(s_start, time.monotonic_ns(), None))
                self.assertIsNotNone(prov._pending)
                self.assertIn('Bookmarks', prov._pending.text)

    def test_pre_refresh_skipped_while_focus_speech_suppressed(self):
        from native.hubs.ui_root import MapUIRootView, ScaleformRootGate, UIRootSnapshot

        s_panel = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='rightHandPanel', section_label='System Information', popup_label=None,
            control_name=None, control_class='MapUIApp',
            texts=('System Information', 'Ross 780'),
            map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
        )
        root_snap = UIRootSnapshot(
            status=None, active_contexts=('GalaxyMap',), game_state={}, gate=ScaleformRootGate(),
            map_ui=MapUIRootView(selected_system_name='Ross 780', distance_label='11.74Ly'),
        )
        root_calls = [0]

        class _MapPreReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                return s_panel, time.monotonic_ns()

            def read_ui_root_snapshot(self, _ctx, **_kw):
                root_calls[0] += 1
                return root_snap, time.monotonic_ns()

            def close(self):
                return CLOSED

        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _MapPreReader(),
        )
        prov._gui_focus = 6
        prov.set_focus_speech_suppressed(True)
        stop = threading.Event()
        prov.start(CONTEXT, owned_handle=object(), stop=stop)
        try:
            snap, _ts = prov.request_focus_refresh(timeout=0.5)
            self.assertIsNotNone(snap)
            self.assertEqual(snap.texts, ('System Information', 'Ross 780'))
            self.assertEqual(root_calls[0], 0)

            prov.set_focus_speech_suppressed(False)
            prov.request_focus_refresh(timeout=0.5)
            self.assertTrue(prov.publication_ready.wait(1.0))
            self.assertGreaterEqual(root_calls[0], 1)
            msgs = prov.poll_messages(verified_only=True)
            self.assertEqual(len(msgs), 1)
        finally:
            stop.set()
            self.assertTrue(prov.stop().complete)

    def test_outfitting_intra_return_with_companion_texts_does_not_raise_ko_and_en(self):
        snap = UIFocusSnapshot(
            screen_kind='station_service',
            root_class='Outfitting3App',
            screen_label='Outfitting',
            section_name='Hardpoints',
            section_label='Hardpoints',
            popup_label=None,
            control_name='confirmBtn',
            control_class='core.components::Button',
            texts=('Confirm',),
            companion_texts=('2 / 8 (+2)', '12,000 Cr'),
            focus_locked=True,
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                prov._gui_focus = 5
                prov._prev_announced = None
                prov._outfitting_header_announced = True
                self.assertTrue(prov._publish(snap, time.monotonic_ns(), None))
                self.assertIsNotNone(prov._pending)
                self.assertIn('Confirm', prov._pending.text)
                self.assertIn('2 / 8 (+2)', prov._pending.text)

    def test_companion_stepper_tick_publishes_when_focused_index_drops_to_none_ko_and_en(self):
        base = dict(
            screen_kind='station_service',
            root_class='StationContactApp',
            screen_label='Station Facilities',
            section_name='AdvancedMaintenanceLayout',
            section_label='Advanced Maintenance',
            popup_label=None,
            control_name='confirmBtn',
            control_class='core.components::Button',
            texts=('Cancel',),
            focus_locked=True,
        )
        s0 = UIFocusSnapshot(**base, focused_index=0, companion_texts=('0 / 16', '0 Cr'))
        s1 = UIFocusSnapshot(**base, focused_index=None, companion_texts=('1 / 16 (+1)', '101 Cr'))
        s_unlock = UIFocusSnapshot(
            **{**base, 'focus_locked': False},
            focused_index=0,
            companion_texts=('0 / 16', '0 Cr'),
            description='Updated description',
        )
        self.assertFalse(UIProvider._is_transient_index_drop(s0, s1))
        self.assertFalse(UIProvider._is_description_only_refresh(s0, s_unlock))
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                prov._gui_focus = 5
                self.assertTrue(prov._publish(s0, time.monotonic_ns(), None))
                m0 = prov._pending
                self.assertIsNotNone(m0)
                prov.message_started(m0)
                prov.message_finished(m0, {'outcome': 'completed'}, True)
                self.assertTrue(prov._publish(s1, time.monotonic_ns(), None))
                m1 = prov._pending
                self.assertIsNotNone(m1)
                self.assertIn('1 / 16 (+1)', m1.text)
                self.assertIn('101 Cr', m1.text)

    def test_current_reader_lines_survives_left_alt_clear_after_same_sig_hydration_and_respects_absence_ko_and_en(self):
        base = dict(
            screen_kind='station_service',
            root_class='MarketApp',
            screen_label='Commodities Market',
            section_name='BuyList',
            section_label='Buy',
            popup_label=None,
            control_name='row0',
            control_class='MarketItem',
            texts=('Gold', '45,000 Cr'),
            focused_index=0,
        )
        s_read1 = UIFocusSnapshot(**base, reader_lines=())
        s_read2 = UIFocusSnapshot(**base, reader_lines=('Gold', 'Supply: 1,200', 'Galactic Average: 48,000 Cr'))
        self.assertEqual(s_read1.signature, s_read2.signature)
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                prov._gui_focus = 5
                # Read 1 publishes row with empty deferred reader_lines.
                self.assertTrue(prov._publish(s_read1, time.monotonic_ns(), None))
                m0 = prov._pending
                self.assertIsNotNone(m0)
                prov.message_started(m0)
                prov.message_finished(m0, {'outcome': 'completed'}, True)
                self.assertIsNone(prov.current_reader_lines())

                # Read 2 has identical signature with hydrated reader_lines -> no duplicate speech, updates _prev_announced.
                self.assertFalse(prov._publish(s_read2, time.monotonic_ns(), None))
                self.assertEqual(prov.current_reader_lines(), s_read2.reader_lines)

                # Left Alt keydown triggers _clear_live_locked(keep_history=True) -> hydrated lines survive!
                prov._clear_live_locked(keep_history=True)
                self.assertIsNone(prov._current_snapshot)
                self.assertEqual(prov.current_reader_lines(), s_read2.reader_lines)

                # Dashboard pause suppresses reader_lines.
                prov._paused_for_dashboard = True
                self.assertIsNone(prov.current_reader_lines())
                prov._paused_for_dashboard = False

                # Confirmed cockpit UI absence suppresses stale reader_lines after panel close.
                prov._gui_focus = None
                prov._cockpit_ui_absent_confirmed = True
                self.assertIsNone(prov.current_reader_lines())

    def test_cockpit_monitor_sleep_wakes_on_keypress_and_set_gui_focus_ko_en(self):
        from elite_access.input_observation import InputEpochGate

        pause_snap = UIFocusSnapshot(
            screen_kind='pause_menu', root_class='PauseMenuApp',
            screen_label='Pause Menu', section_name=None,
            section_label=None, popup_label=None,
            control_name='resumeBtn', control_class='Button',
            texts=('Resume',), focused_index=0, gui_focus=None,
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                state = {'menu_open': False, 'radar_polls': 0}
                radar_done = threading.Event()

                class _CockpitReader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        if state['menu_open']:
                            return pause_snap, time.monotonic_ns()
                        return None

                    def read_radar_snapshot(self, _ctx):
                        state['radar_polls'] += 1
                        radar_done.set()
                        return None

                    def read_collision_spatial(self, _ctx):
                        return None

                    def close(self):
                        return CLOSED

                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _CockpitReader(),
                )
                prov.IDLE_POLL_SECONDS = 2.0
                prov.bind_input_gate(gate)
                prov.set_radar_monitoring(True, callback=lambda _s: None, interval_s=0.40)
                prov.set_collision_monitoring(True, callback=lambda _s: None, interval_s=0.40)
                stop = threading.Event()
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    self.assertTrue(radar_done.wait(1.5))
                    time.sleep(0.03)
                    # Press Escape to open Pause Menu while radar/collision are mid-sleep (400ms).
                    state['menu_open'] = True
                    t0 = time.monotonic()
                    gate.event(0x1B, True)
                    gate.event(0x1B, False)
                    self.assertTrue(prov.publication_ready.wait(0.25))
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 0.25, f'Expected fast keypress wake, took {elapsed:.3f}s')
                    msgs = prov.poll_messages(verified_only=True)
                    self.assertEqual(len(msgs), 1)
                    self.assertIn('Resume', msgs[0].text)
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)

                # set_gui_focus with fresh native status still wakes waiters when value differs.
                prov2 = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _FakeReader([]),
                )
                gate2 = InputEpochGate(CONTEXT, object())
                woken = [0]
                orig_wake = gate2.wake_waiters
                gate2.wake_waiters = lambda: (woken.__setitem__(0, woken[0] + 1), orig_wake())
                prov2.bind_input_gate(gate2)
                prov2._last_native_status = object()
                prov2._last_native_status_ns = time.monotonic_ns()
                prov2._gui_focus = None
                prov2._wake.clear()
                prov2.set_gui_focus(2)
                self.assertIsNone(prov2._gui_focus)
                self.assertTrue(prov2._wake.is_set())
                self.assertGreaterEqual(woken[0], 1)

    def test_uninitialized_ui_provider_subclass_latest_getters_return_none(self):
        class _MinimalStubProvider(UIProvider):
            def __init__(self):
                pass

        class _LockOnlyStubProvider(UIProvider):
            def __init__(self):
                self._lock = threading.RLock()

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                for stub in (_MinimalStubProvider(), _LockOnlyStubProvider()):
                    self.assertIsNone(stub.latest_native_status_dict(max_age_s=6.0))
                    self.assertIsNone(stub.latest_outfitting_root(max_age_s=2.0))
                    self.assertIsNone(stub.latest_ship_state_snapshot(max_age_s=6.0))
                    self.assertIsNone(stub.latest_ui_root_snapshot(max_age_s=5.0))
                    self.assertIsNone(stub.latest_ui_root_snapshot(max_age_s=5.0, full_only=True))

    def test_generic_ui_on_demand_extra_contexts_and_registered_app_zero_overhead_ko_en(self):
        from elite_access.input_observation import InputEpochGate
        from native.hubs.ui_root import ScaleformRootGate, UIRootSnapshot

        expected_false_flags = (
            'include_outfitting',
            'include_outfitting_items',
            'include_mission_board',
            'include_role_panel',
            'include_station_menu',
            'include_external_panel',
            'include_map_ui',
            'include_codex',
            'include_main_menu',
            'include_powerplay',
            'include_player_data',
            'include_audio_player',
        )

        s_registered = UIFocusSnapshot(
            screen_kind='station_service',
            root_class='StationMenu2App',
            screen_label='Starport Services',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name='missionBtn',
            control_class='NavigationStationButton',
            texts=('Missions',),
            enabled=True,
        )
        s_generic_1 = UIFocusSnapshot(
            screen_kind='generic_ui',
            root_class='CustomCarrierServicesApp',
            screen_label='Custom Carrier Services',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name='btn1',
            control_class='Button',
            texts=('Refuel',),
            enabled=True,
        )
        s_generic_2 = UIFocusSnapshot(
            screen_kind='generic_ui',
            root_class='CustomCarrierServicesApp',
            screen_label='Custom Carrier Services',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name='btn2',
            control_class='Button',
            texts=('Repair',),
            enabled=True,
        )
        s_cockpit = UIFocusSnapshot(
            screen_kind='cockpit_panel',
            root_class='CockpitInternalPanelApp',
            screen_label='Internal Panel',
            section_name='HomePanel',
            section_label='Home',
            popup_label=None,
            control_name='modsBtn',
            control_class='Button',
            texts=('Modules',),
            gui_focus=1,
            enabled=True,
        )

        root_snap_reg = UIRootSnapshot(
            status=None, active_contexts=('StationMenu',), game_state={}, gate=ScaleformRootGate(),
        )
        root_snap_gen = UIRootSnapshot(
            status=None,
            active_contexts=('CarrierServices',),
            game_state={},
            gate=ScaleformRootGate(),
            extra_contexts={'CarrierServices': {'balance': '1000 Cr'}},
        )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                cur_focus = {'snap': s_registered}
                root_calls: list[dict] = []

                class _UniversalUiReader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        if cur_focus['snap'] is None:
                            return None
                        return cur_focus['snap'], time.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx, **kwargs):
                        root_calls.append(dict(kwargs))
                        snap = root_snap_gen if kwargs.get('include_extra_contexts') else root_snap_reg
                        return snap, time.monotonic_ns()

                    def close(self):
                        return CLOSED

                def _wait_msg(provider):
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        msgs = provider.poll_messages(verified_only=True)
                        if msgs:
                            return msgs[0]
                        time.sleep(0.005)
                    self.fail('Timed out waiting for UIProvider message')

                stop = threading.Event()
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _UniversalUiReader(),
                )
                prov.IDLE_POLL_SECONDS = 0.02
                prov.ABSENT_POLL_SECONDS = 0.02
                prov.bind_input_gate(gate)
                prov.set_gui_focus(5)
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    # 1. Registered _DATASTORE_UI_APPS keep include_extra_contexts=False.
                    m0 = _wait_msg(prov)
                    prov.message_started(m0)
                    prov.message_finished(m0, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 1)
                    self.assertIs(root_calls[0].get('include_extra_contexts'), False)
                    self.assertIs(root_calls[0].get('include_station_menu'), True)

                    # 2. Entering generic_ui triggers on-demand read with include_extra_contexts=True
                    #    and all 12 registered include_* flags set to False.
                    cur_focus['snap'] = s_generic_1
                    gate.event(ord(' '), True)
                    gate.event(ord(' '), False)
                    m1 = _wait_msg(prov)
                    prov.message_started(m1)
                    prov.message_finished(m1, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 2)
                    gen_kwargs = root_calls[1]
                    for flag in expected_false_flags:
                        self.assertIs(gen_kwargs.get(flag), False, f'{flag} must be False for generic_ui')
                    self.assertIs(gen_kwargs.get('include_extra_contexts'), True)
                    self.assertEqual(gen_kwargs.get('max_attempts'), 1)
                    self.assertEqual(gen_kwargs.get('timeout_ms'), 600)
                    self.assertIs(prov._last_ui_root_snapshot, root_snap_gen)
                    self.assertEqual(prov._last_ui_root_class, 'CustomCarrierServicesApp')
                    self.assertIs(prov._last_ui_root_is_full, False)
                    self.assertIsNone(prov.latest_ui_root_snapshot(max_age_s=5.0, full_only=True))
                    seq_after_gen = prov._ui_root_read_seq

                    # 3. Arrowing inside the same generic_ui screen triggers zero extra UIRoot calls.
                    cur_focus['snap'] = s_generic_2
                    gate.event(ord('S'), True)
                    gate.event(ord('S'), False)
                    m2 = _wait_msg(prov)
                    prov.message_started(m2)
                    prov.message_finished(m2, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 2)
                    self.assertEqual(prov._ui_root_read_seq, seq_after_gen)

                    # 4. Cockpit and absent frames perform zero extra UIRoot reads.
                    prov.set_gui_focus(1)
                    cur_focus['snap'] = s_cockpit
                    gate.event(ord('1'), True)
                    gate.event(ord('1'), False)
                    m3 = _wait_msg(prov)
                    prov.message_started(m3)
                    prov.message_finished(m3, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 2)

                    prov.set_gui_focus(None)
                    cur_focus['snap'] = None
                    time.sleep(0.08)
                    self.assertEqual(len(root_calls), 2)
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)

                # 5. Stub reader without kwargs triggers TypeError fallback cleanly.
                stub_calls = [0]

                class _PositionalOnlyRootReader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        return s_generic_1, time.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx):
                        stub_calls[0] += 1
                        return root_snap_gen, time.monotonic_ns()

                    def close(self):
                        return CLOSED

                stop2 = threading.Event()
                owned2 = object()
                gate2 = InputEpochGate(CONTEXT, owned2)
                gate2.bind()
                gate2.foreground(True, neutral=True)
                prov2 = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _PositionalOnlyRootReader(),
                )
                prov2.bind_input_gate(gate2)
                prov2.set_gui_focus(5)
                prov2.start(CONTEXT, owned_handle=owned2, stop=stop2)
                try:
                    m_stub = _wait_msg(prov2)
                    prov2.message_started(m_stub)
                    prov2.message_finished(m_stub, {'outcome': 'completed'}, True)
                    self.assertEqual(stub_calls[0], 1)
                    self.assertIs(prov2._last_ui_root_snapshot, root_snap_gen)
                    self.assertIs(prov2._last_ui_root_is_full, False)
                finally:
                    stop2.set()
                    self.assertTrue(prov2.stop().complete)

    def test_humanoid_dialogue_datastore_pre_refresh_forwarding_and_refresh_gate_ko_en(self):
        from elite_access.input_observation import InputEpochGate
        from elite_access.ui.reader import _DefaultScaleformReader
        from native.hubs.ui_root import (
            HumanoidDialogueOptionView,
            HumanoidDialogueRootView,
            HumanoidHudRootView,
            OutfittingRootView,
            ScaleformRootGate,
            UIRootSnapshot,
        )

        # 1. _DefaultScaleformReader.read_ui_root_snapshot forwards include_humanoid
        #    (True by default, False when explicitly disabled) and read_outfitting_root passes False.
        hub_calls: list[dict] = []

        class _FakeSession:
            supports_fast_packet = True
            packet_id = None

            def begin(self, *_args, **_kwargs):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                self.packet_id = None

        class _FakeHub:
            def read_snapshot(self, _sess, _game, **kwargs):
                hub_calls.append(dict(kwargs))
                return UIRootSnapshot(
                    status=None,
                    active_contexts=(),
                    game_state={},
                    gate=ScaleformRootGate(),
                    outfitting=OutfittingRootView(
                        ship_name='Sidewinder',
                        credits_balance=1000,
                        insurance_cost=50,
                        stored_modules_count=0,
                        max_stored_modules=200,
                        ship_is_hot=False,
                        invalid_slot_reason='',
                        groups=(),
                        items_by_category={},
                    ),
                )

        default_reader = _DefaultScaleformReader(Path('C:/synthetic'))
        fake_sess = _FakeSession()
        fake_hub = _FakeHub()
        default_reader._ensure_session = lambda _ctx: (fake_sess, None)
        default_reader._ensure_root_hub = lambda: fake_hub

        default_reader.read_ui_root_snapshot(CONTEXT)
        self.assertIs(hub_calls[-1].get('include_humanoid'), True)

        default_reader.read_ui_root_snapshot(CONTEXT, include_humanoid=False)
        self.assertIs(hub_calls[-1].get('include_humanoid'), False)

        default_reader.read_outfitting_root(CONTEXT)
        self.assertIs(hub_calls[-1].get('include_humanoid'), False)

        # 2. _needs_intra_screen_ui_root_refresh gates HumanoidDialogueApp cleanly.
        dlg_opt_1 = UIFocusSnapshot(
            screen_kind='humanoid_ui',
            root_class='HumanoidDialogueApp',
            screen_label='Dialogue',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name='opt1',
            control_class='DialogueOptionBtn',
            texts=('Accept mission',),
            focused_index=0,
            enabled=True,
        )
        dlg_opt_2 = UIFocusSnapshot(
            screen_kind='humanoid_ui',
            root_class='HumanoidDialogueApp',
            screen_label='Dialogue',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name='opt2',
            control_class='DialogueOptionBtn',
            texts=('Decline',),
            focused_index=1,
            enabled=True,
        )
        dlg_root_snap = UIRootSnapshot(
            status=None,
            active_contexts=('HumanoidDialogue',),
            game_state={},
            gate=ScaleformRootGate(),
            humanoid_hud=HumanoidHudRootView(suit_name='Maverick Suit'),
            humanoid_dialogue=HumanoidDialogueRootView(
                subtitle='Need a courier.',
                options=(HumanoidDialogueOptionView(0, 'Accept mission'),),
            ),
        )
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'HumanoidDialogueApp', dlg_opt_1, dlg_opt_1, dlg_root_snap, elapsed_since_poll=1.0,
        ))
        self.assertFalse(UIProvider._needs_intra_screen_ui_root_refresh(
            'HumanoidDialogueApp', dlg_opt_2, dlg_opt_1, dlg_root_snap, elapsed_since_poll=0.25,
        ))
        self.assertTrue(UIProvider._needs_intra_screen_ui_root_refresh(
            'HumanoidDialogueApp', dlg_opt_2, dlg_opt_1, dlg_root_snap, elapsed_since_poll=0.40,
        ))

        # 3. Live polling: HumanoidDialogueApp uses include_humanoid=True and include_extra_contexts=False,
        #    while MissionBoardApp and generic_ui keep include_humanoid=False.
        mb_snap = UIFocusSnapshot(
            screen_kind='station_service',
            root_class='MissionBoardApp',
            screen_label='Mission Board',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name='cat0',
            control_class='MissionCategoryButton',
            texts=('Transport',),
            enabled=True,
        )
        gen_snap = UIFocusSnapshot(
            screen_kind='generic_ui',
            root_class='CustomTerminalApp',
            screen_label='Custom Terminal',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name='btn0',
            control_class='Button',
            texts=('Open',),
            enabled=True,
        )
        plain_root_snap = UIRootSnapshot(
            status=None, active_contexts=(), game_state={}, gate=ScaleformRootGate(),
        )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                cur_focus = {'snap': dlg_opt_1}
                root_calls: list[dict] = []

                class _DialogueReader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        return cur_focus['snap'], time.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx, **kwargs):
                        root_calls.append(dict(kwargs))
                        snap = dlg_root_snap if kwargs.get('include_humanoid') else plain_root_snap
                        return snap, time.monotonic_ns()

                    def close(self):
                        return CLOSED

                def _wait_msg(provider):
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        msgs = provider.poll_messages(verified_only=True)
                        if msgs:
                            return msgs[0]
                        time.sleep(0.005)
                    self.fail('Timed out waiting for UIProvider message')

                stop = threading.Event()
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _DialogueReader(),
                )
                prov.bind_input_gate(gate)
                prov.set_gui_focus(None)
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    m_dlg = _wait_msg(prov)
                    prov.message_started(m_dlg)
                    prov.message_finished(m_dlg, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 1)
                    self.assertIs(root_calls[0].get('include_humanoid'), True)
                    self.assertIs(root_calls[0].get('include_extra_contexts'), False)
                    self.assertIsNotNone(prov._last_ui_root_snapshot.humanoid_dialogue)
                    self.assertIsNotNone(prov._last_ui_root_snapshot.humanoid_hud)

                    cur_focus['snap'] = mb_snap
                    prov.set_gui_focus(5)
                    gate.event(ord(' '), True)
                    gate.event(ord(' '), False)
                    m_mb = _wait_msg(prov)
                    prov.message_started(m_mb)
                    prov.message_finished(m_mb, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 2)
                    self.assertIs(root_calls[1].get('include_humanoid'), False)
                    self.assertIs(root_calls[1].get('include_mission_board'), True)

                    cur_focus['snap'] = gen_snap
                    gate.event(ord('S'), True)
                    gate.event(ord('S'), False)
                    m_gen = _wait_msg(prov)
                    prov.message_started(m_gen)
                    prov.message_finished(m_gen, {'outcome': 'completed'}, True)
                    self.assertEqual(len(root_calls), 3)
                    self.assertIs(root_calls[2].get('include_humanoid'), False)
                    self.assertIs(root_calls[2].get('include_extra_contexts'), True)
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)

    def test_monitor_polling_invalidates_pending_physics_grid_when_nav_covers_concourse_or_boarding_ko_en(self):
        from types import SimpleNamespace
        from elite_access.ui.monitor_polling import MonitorPollingMixin
        from elite_access.ui.polling import _PollLoopState

        class _Harness(MonitorPollingMixin):
            IDLE_POLL_SECONDS = 0.22

            def __init__(self) -> None:
                self._lock = threading.Lock()
                self._context = CONTEXT
                self._input_gate = None
                self._gui_focus = None
                self._cockpit_ui_absent_confirmed = True
                self._last_native_status = None
                self._last_ui_root_snapshot = None
                self._last_humanoid_snapshot = None
                self._onfoot_read_seq = 0
                self._last_humanoid_navmesh = None
                self._last_humanoid_navmesh_ns = None
                self._last_humanoid_physics_grid = None
                self._last_humanoid_physics_grid_ns = None
                self._onfoot_discovery_mono = 0.0
                self._onfoot_markers_mono = 0.0

            def has_active_ui_context(self) -> bool:
                return False

        pose = SimpleNamespace(
            world_pos=(0.0, 0.0, 0.0),
            right=(1.0, 0.0, 0.0),
            up=(0.0, 1.0, 0.0),
            forward=(0.0, 0.0, 1.0),
        )
        cfg = {
            'input_epoch': 1,
            'gui_focus': None,
            'compass_streaming': False,
            'compass_cb': None,
            'hud_monitor': False,
            'hud_monitor_cb': None,
            'hud_monitor_iv': 0.5,
            'hud_monitor_topic': 'all',
            'sc_monitor': False,
            'sc_monitor_cb': None,
            'sc_monitor_iv': 0.5,
            'sc_last_idx': None,
            'orbital_monitor': False,
            'orbital_monitor_cb': None,
            'orbital_monitor_iv': 0.5,
            'docking_monitor': False,
            'docking_monitor_cb': None,
            'docking_monitor_iv': 0.5,
            'cs_monitor': False,
            'cs_monitor_cb': None,
            'cs_monitor_iv': 0.5,
            'cs_monitor_read_combat': False,
            'collision_monitor': False,
            'collision_monitor_cb': None,
            'collision_monitor_iv': 0.5,
            'radar_monitor': False,
            'radar_monitor_cb': None,
            'radar_monitor_iv': 0.5,
            'onfoot_monitor': True,
            'onfoot_monitor_cb': None,
            'onfoot_monitor_iv': 0.05,
        }

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                for case_name, of_snap, nav_obj in (
                    (
                        'nav_covers',
                        SimpleNamespace(on_foot=True, zone='hangar', pose=pose, targets=()),
                        SimpleNamespace(polys=(1,), contains_world_point=lambda *_a, **_k: True),
                    ),
                    (
                        'concourse',
                        SimpleNamespace(on_foot=True, zone='concourse', pose=pose, targets=()),
                        None,
                    ),
                    (
                        'boarding',
                        SimpleNamespace(on_foot=False, zone='', pose=None, targets=()),
                        None,
                    ),
                ):
                    with self.subTest(case=case_name):
                        inv_calls = [0]

                        class _PendingPhysReader:
                            def read_humanoid_state(self, _ctx, **_kw):
                                return of_snap, time.monotonic_ns()

                            def read_humanoid_navmesh(self, _ctx, **_kw):
                                return (nav_obj, time.monotonic_ns()) if nav_obj is not None else None

                            def has_pending_humanoid_physics_grid(self):
                                return True

                            def invalidate_humanoid_physics_grid(self):
                                inv_calls[0] += 1

                        h = _Harness()
                        ls = _PollLoopState()
                        ls.last_onfoot_physics_was_pending = True
                        h._poll_cockpit_monitors(_PendingPhysReader(), ls, cfg, fg_ns=True)
                        self.assertEqual(inv_calls[0], 1, f'{case_name} must invalidate pending physics grid')
                        self.assertFalse(ls.last_onfoot_physics_was_pending)

    def test_onfoot_hold_key_observes_wheel_ignores_autorepeat_and_clears_on_release_ko_en(self):
        from elite_access.input_observation import InputEpochGate

        for lang, open_expected, next_expected in (
            ('ko', 'Insight Hub, 중앙', 'Comms'),
            ('en', 'Insight Hub, Center', 'Comms'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                center_txt = '중앙' if lang == 'ko' else 'Center'
                s_center = UIFocusSnapshot(
                    screen_kind='humanoid_hud_overlay', root_class='HumanoidHUDApp',
                    screen_label='Insight Hub', section_name=None, section_label=None,
                    popup_label=None, control_name='access_wheel_center',
                    control_class='components::CentralFocusElement', texts=(center_txt,),
                )
                s_comms = UIFocusSnapshot(
                    screen_kind='humanoid_hud_overlay', root_class='HumanoidHUDApp',
                    screen_label='Insight Hub', section_name=None, section_label=None,
                    popup_label=None, control_name='access_wheel_top',
                    control_class='components::AccessWheelButton', texts=('Comms',),
                )

                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                gate.set_onfoot_walk_vks(frozenset({ord('W')}))

                state = {'phase': 'closed', 'q_reads': 0, 'w_reads': 0, 'focus_calls': 0}

                class _WheelReader(_FakeReader):
                    def read_humanoid_state(self, _ctx, **_kw):
                        return None

                    def read_focus(self, context, *, gui_focus, should_abort=None):
                        state['focus_calls'] += 1
                        if state['phase'] == 'w_walk':
                            state['w_reads'] += 1
                            return None
                        if state['phase'] == 'q_hold':
                            state['q_reads'] += 1
                            if state['q_reads'] == 1:
                                return None  # First poll before hold threshold opens wheel.
                            return s_center, time.monotonic_ns()
                        if state['phase'] == 'q_d_tap':
                            return s_comms, time.monotonic_ns()
                        return None

                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _WheelReader([]),
                )
                prov.IDLE_POLL_SECONDS = 0.25
                prov.ABSENT_POLL_SECONDS = 0.25
                prov.ONFOOT_HOLD_UI_POLL_SECONDS = 0.02
                prov.SETTLE_POLL_SECONDS = 0.01
                prov.bind_input_gate(gate)
                prov.set_gui_focus(None)
                prov.set_onfoot_monitoring(True, callback=lambda _s: None, interval_s=0.05)

                stop = threading.Event()
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    # Wait for initial absent confirmation.
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline:
                        with prov._lock:
                            if prov._cockpit_ui_absent_confirmed:
                                break
                        time.sleep(0.01)
                    self.assertTrue(prov._cockpit_ui_absent_confirmed)

                    # Pure W walking stays throttled at IDLE_POLL_SECONDS (not fast-polled).
                    state['phase'] = 'w_walk'
                    state['w_reads'] = 0
                    gate.event(ord('W'), True)
                    time.sleep(0.18)
                    gate.event(ord('W'), False)
                    self.assertLessEqual(state['w_reads'], 3)

                    # Hold Q -> gate.can_observe() is False, yet wheel still opens and announces!
                    state['phase'] = 'q_hold'
                    state['q_reads'] = 0
                    prov.publication_ready.clear()
                    gate.event(ord('Q'), True)
                    self.assertFalse(gate.can_observe())
                    self.assertTrue(prov.publication_ready.wait(1.5), 'wheel must publish while Q is held')
                    m0 = prov.poll_messages(verified_only=True)
                    self.assertEqual([m.text for m in m0], [open_expected])
                    prov.message_started(m0[0])
                    prov.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)

                    # Simulate OS key-repeat while Q stays held: focus must remain live & not re-announce.
                    for _ in range(3):
                        gate.event(ord('Q'), True)
                    self.assertTrue(prov.has_live_ui_focus_for_cancel())
                    self.assertEqual(prov.poll_messages(verified_only=True), [])

                    # Tap D while Q is still held -> immediate update to Comms.
                    state['phase'] = 'q_d_tap'
                    prov.publication_ready.clear()
                    gate.event(ord('D'), True)
                    gate.event(ord('D'), False)
                    self.assertTrue(prov.publication_ready.wait(1.5), 'wheel navigation must publish while Q is held')
                    m1 = prov.poll_messages(verified_only=True)
                    self.assertEqual([m.text for m in m1], [next_expected])
                    prov.message_started(m1[0])
                    prov.message_finished(m1[0], {'outcome': 'completed', 'status_code': 0}, True)

                    # Release Q -> wheel closes and live UI focus clears promptly.
                    state['phase'] = 'closed'
                    gate.event(ord('Q'), False)
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline and prov.has_live_ui_focus_for_cancel():
                        time.sleep(0.01)
                    self.assertFalse(prov.has_live_ui_focus_for_cancel())
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)


if __name__ == '__main__':
    unittest.main()
