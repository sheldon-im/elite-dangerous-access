"""Offline unit tests for GalaxyMapSnapAssist, Space gating, and 0ms panel disarm."""
from __future__ import annotations

import math
import queue
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from elite_access import i18n
from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard import VK_DOWN, VK_ESCAPE, VK_LEFT, VK_RIGHT, VK_SPACE
from elite_access.dashboard_input import DashboardKeyGate
from elite_access.galaxy_map_navigator import GalaxyMapNavigator
from elite_access.galaxy_map_snap import (
    GalaxyMapSnapAssist,
    GalaxyMapSnapResult,
    compute_snap_pulse,
    format_snap_result,
    project_camera_error,
    resolve_galaxy_map_keys,
)
from elite_access.protocol import Observation
from elite_access.runtime.dashboard_helpers import DashboardHelpersMixin
from elite_access.runtime.dashboard_sync import DashboardSyncMixin
from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin
from elite_access.ui import UIProvider
from native.data_flow.models import (
    GalaxyMapCameraView,
    GalaxyMapSnapshot,
    GalaxyMapStarView,
)


def _make_cam(
    pivot: tuple[float, float, float],
    *,
    yaw_deg: float = 0.0,
    zoom: float = 100.0,
    hovered: int | None = None,
    selected: int | None = None,
) -> GalaxyMapCameraView:
    yr = math.radians(yaw_deg)
    return GalaxyMapCameraView(
        pitch_deg=45.0,
        yaw_deg=yaw_deg,
        zoom=zoom,
        pivot_pos=pivot,
        eye_pos=(pivot[0], pivot[1] + 50.0, pivot[2] - 50.0),
        right_vec=(math.cos(yr), 0.0, -math.sin(yr)),
        up_vec=(0.0, 1.0, 0.0),
        forward_vec=(math.sin(yr), -0.5, math.cos(yr)),
        forward_xz=(math.sin(yr), 0.0, math.cos(yr)),
        hovered_system_address=hovered,
        selected_system_address=selected,
    )


class GalaxyMapSnapMathTests(unittest.TestCase):
    def test_resolve_galaxy_map_keys_reads_general_and_ship_contexts(self) -> None:
        bindings = {
            'confirmed': True,
            'actions_by_context': {
                'general': {
                    'CamTranslateForward': [{'device': 'Keyboard', 'key': 'Key_Up'}],
                    'UI_Select': [{'device': 'Keyboard', 'key': 'Key_Enter'}],
                },
                'ship': {
                    'CamZoomIn': [{'device': 'Keyboard', 'key': 'Key_Equals', 'modifiers': ['Key_LeftShift']}],
                },
            },
        }
        resolved = resolve_galaxy_map_keys(bindings)
        self.assertEqual(resolved['forward'], ('Key_Up', ()))
        self.assertEqual(resolved['select'], ('Key_Enter', ()))
        self.assertEqual(resolved['zoom_in'], ('Key_Equals', ('Key_LeftShift',)))
        self.assertEqual(resolved['backward'], ('Key_S', ()))

    def test_project_camera_error_respects_yaw_basis(self) -> None:
        cam = _make_cam((0.0, 10.0, 0.0), yaw_deg=30.0)
        yr = math.radians(30.0)
        target = (10.0 * math.sin(yr) + 4.0 * math.cos(yr), 7.0, 10.0 * math.cos(yr) - 4.0 * math.sin(yr))
        fb, lr, ud, dist = project_camera_error(cam, target)
        self.assertAlmostEqual(fb, 10.0, places=4)
        self.assertAlmostEqual(lr, 4.0, places=4)
        self.assertAlmostEqual(ud, -3.0, places=4)
        self.assertAlmostEqual(dist, math.sqrt(100.0 + 16.0 + 9.0), places=4)

    def test_compute_snap_pulse_zooms_in_when_close_and_zoomed_out(self) -> None:
        cam = _make_cam((0.0, 0.0, 0.0), zoom=900.0)
        plan = compute_snap_pulse(cam, (5.0, 0.0, 0.0))
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan[0], 'zoom_in')


class GalaxyMapSnapAssistTests(unittest.TestCase):
    def _run_until_done(self, assist: GalaxyMapSnapAssist, star: GalaxyMapStarView, done_ev: threading.Event) -> None:
        self.assertTrue(assist.start_snap(star))
        self.assertTrue(done_ev.wait(timeout=3.0), 'GalaxyMapSnapAssist did not complete in time')
        assist.close()

    def test_closed_loop_converges_and_selects_exact_hovered_star(self) -> None:
        star = GalaxyMapStarView(system_address=42, star_system='LHS 493', star_class='M', star_pos=(18.0, -6.0, 25.0))
        state = {'x': 0.0, 'y': 0.0, 'z': 0.0, 'zoom': 100.0, 'selected': None, 't': 1.0}
        sent_keys: list[str] = []
        results: list[GalaxyMapSnapResult] = []
        done = threading.Event()

        def read_cam() -> GalaxyMapCameraView:
            dist = math.dist((state['x'], state['y'], state['z']), star.star_pos)
            hovered = star.system_address if dist <= 0.8 else None
            return _make_cam((state['x'], state['y'], state['z']), zoom=state['zoom'], hovered=hovered, selected=state['selected'])

        def send_key(key: str, _mods: tuple[str, ...], dur: float) -> bool:
            sent_keys.append(key)
            state['t'] += dur
            spd = state['zoom'] * 0.70  # slightly faster than 0.55 prior -> exercises EMA calibration
            if key == 'Key_W':
                state['z'] += spd * dur
            elif key == 'Key_S':
                state['z'] -= spd * dur
            elif key == 'Key_D':
                state['x'] += spd * dur
            elif key == 'Key_A':
                state['x'] -= spd * dur
            elif key == 'Key_R':
                state['y'] += spd * 0.8 * dur
            elif key == 'Key_F':
                state['y'] -= spd * 0.8 * dur
            elif key == 'Key_Z':
                state['zoom'] *= math.exp(-0.9 * dur)
            elif key == 'Key_X':
                state['zoom'] *= math.exp(0.9 * dur)
            elif key == 'Key_Space':
                dist = math.dist((state['x'], state['y'], state['z']), star.star_pos)
                if dist <= 0.8:
                    state['selected'] = star.system_address
            return True

        def sleep_fn(sec: float) -> None:
            state['t'] += sec

        assist = GalaxyMapSnapAssist(
            camera_reader=read_cam,
            key_sender=send_key,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            clock=lambda: state['t'],
            clock_ns=lambda: int(state['t'] * 1e9),
            sleep_fn=sleep_fn,
        )
        self._run_until_done(assist, star, done)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, 'selected')
        self.assertEqual(state['selected'], 42)
        self.assertIn('Key_Space', sent_keys)

    def test_already_selected_returns_immediately_without_sending_keys(self) -> None:
        star = GalaxyMapStarView(system_address=7, star_system='Matet', star_class='M', star_pos=(1.0, 2.0, 3.0))
        sent: list[str] = []
        results: list[GalaxyMapSnapResult] = []
        done = threading.Event()
        assist = GalaxyMapSnapAssist(
            camera_reader=lambda: _make_cam((1.0, 2.0, 3.0), selected=7),
            key_sender=lambda k, m, d: sent.append(k) or True,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        self._run_until_done(assist, star, done)
        self.assertEqual(sent, [])
        self.assertEqual(results[0].status, 'already_selected')

    def test_human_input_cancels_immediately_without_clicking_space(self) -> None:
        star = GalaxyMapStarView(system_address=99, star_system='Sol', star_class='G', star_pos=(0.0, 0.0, 50.0))
        human = {'ns': 100}
        sent: list[str] = []
        results: list[GalaxyMapSnapResult] = []
        done = threading.Event()

        def send_key(key: str, _m, _d) -> bool:
            sent.append(key)
            human['ns'] = 200  # simulates user pressing a key mid-snap
            return True

        assist = GalaxyMapSnapAssist(
            camera_reader=lambda: _make_cam((0.0, 0.0, 0.0)),
            key_sender=send_key,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            human_input_probe=lambda: (False, human['ns']),
            sleep_fn=lambda _s: None,
        )
        self._run_until_done(assist, star, done)
        self.assertEqual(results[0].status, 'cancelled')
        self.assertEqual(results[0].reason, 'human_input')
        self.assertNotIn('Key_Space', sent)

    def test_never_clicks_wrong_neighbor_star_and_aborts_on_stall(self) -> None:
        star = GalaxyMapStarView(system_address=55, star_system='Dromi', star_class='G', star_pos=(10.0, 0.0, 0.0))
        sent: list[str] = []
        results: list[GalaxyMapSnapResult] = []
        done = threading.Event()
        assist = GalaxyMapSnapAssist(
            camera_reader=lambda: _make_cam((0.0, 0.0, 0.0), hovered=999),  # wrong star hovered, cursor stuck
            key_sender=lambda k, m, d: sent.append(k) or True,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        self._run_until_done(assist, star, done)
        self.assertEqual(results[0].status, 'failed')
        self.assertEqual(results[0].reason, 'stalled')
        self.assertNotIn('Key_Space', sent)

    def test_format_snap_result_bilingual(self) -> None:
        for lang, sel_tok, fail_tok in (('ko', '선택됨', '자동 선택 실패'), ('en', 'selected', 'Could not select')):
            with i18n.use_language(lang):
                self.assertIn(sel_tok, format_snap_result(GalaxyMapSnapResult('selected', 'LHS 493', 1)))
                self.assertIn(fail_tok, format_snap_result(GalaxyMapSnapResult('failed', 'LHS 493', 1, distance_ly=3.4)))


class GalaxyMapSpaceGateTests(unittest.TestCase):
    def test_space_only_fires_after_jk_on_canvas_and_disarms_on_panel_keys(self) -> None:
        gate = DashboardKeyGate()
        gate.configure(
            text_input_blocked=True,
            in_game_blocked=False,
            galaxy_map_active=True,
            galaxy_map_select_active=True,
        )
        # Before pressing J/K, Space passes straight through to the game.
        self.assertFalse(gate.handle_key(VK_SPACE, True))
        self.assertTrue(gate.commands.empty())

        # Pressing K arms Space in 0ms; Space then enqueues hud:map_select and disarms.
        self.assertTrue(gate.handle_key(ord('K'), True))
        self.assertTrue(gate.handle_key(ord('K'), False))
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_next')
        self.assertTrue(gate.handle_key(VK_SPACE, True))
        self.assertTrue(gate.handle_key(VK_SPACE, False))
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_select')

        # Immediately pressing/holding Space again passes through to Elite (e.g. hold to plot route).
        self.assertFalse(gate.handle_key(VK_SPACE, True))
        self.assertTrue(gate.commands.empty())

        # Pressing any panel navigation key (Right/Left/Down/Escape) disarms Space in 0ms.
        for nav_vk in (VK_RIGHT, VK_LEFT, VK_DOWN, VK_ESCAPE):
            self.assertTrue(gate.handle_key(ord('J'), True))
            self.assertTrue(gate.handle_key(ord('J'), False))
            self.assertEqual(gate.commands.get_nowait(), 'hud:map_prev')
            self.assertFalse(gate.handle_key(nav_vk, True))
            self.assertFalse(gate.handle_key(VK_SPACE, True))
            self.assertTrue(gate.commands.empty())

        # On a panel button (galaxy_map_select_active=False), Space passes through even after K.
        gate.configure(galaxy_map_select_active=False)
        self.assertTrue(gate.handle_key(ord('K'), True))
        self.assertTrue(gate.handle_key(ord('K'), False))
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_next')
        self.assertFalse(gate.handle_key(VK_SPACE, True))

        # While a snap is actively running, Space cancels it even while disarmed.
        gate.set_galaxy_map_snap_state(running=True, armed=False)
        self.assertTrue(gate.handle_key(VK_SPACE, True))
        self.assertTrue(gate.handle_key(VK_SPACE, False))
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_select')

    def test_poll_galaxy_map_monitor_pauses_while_snap_active_and_delivers_result(self) -> None:
        class _DummyEngine:
            def make_message(self, text: str, priority: int, key: str, scope: str = 'status') -> dict[str, object]:
                return {'text': text, 'priority': priority, 'key': key, 'scope': scope}

        class _ActiveSnap:
            def __init__(self, active: bool) -> None:
                self.active = active

            def status(self) -> dict[str, object]:
                return {'active': self.active}

        class _WorkerStub(GalaxyMapRuntimeMixin):
            def __init__(self) -> None:
                self.stop = threading.Event()
                self.engine = _DummyEngine()
                self.dashboard_gate = DashboardKeyGate()
                self.dashboard_gate.configure(galaxy_map_active=True, galaxy_map_select_active=True)
                self.dashboard_gate.set_galaxy_map_snap_state(running=True, armed=False)
                self.galaxy_map_navigator = GalaxyMapNavigator()
                self.galaxy_map_navigator.set_map_active(True)
                self.galaxy_map_snap = _ActiveSnap(True)
                self._galaxy_map_samples = queue.SimpleQueue()
                self._galaxy_map_snap_results = queue.SimpleQueue()
                self.provider = None
                self.state: dict[str, object] = {}
                self.delivered: list[dict[str, object]] = []
                self.recorded: list[tuple[str, str, dict[str, object]]] = []

            def _is_game_foreground(self) -> bool:
                return True

            def _read_valid_state(self, key: str):
                return 6 if key == 'navigation.gui_focus' else None

            def deliver(self, msgs) -> None:
                self.delivered.extend(msgs)

            def record(self, source: str, kind: str, payload: dict[str, object]) -> None:
                self.recorded.append((source, kind, payload))

        w = _WorkerStub()
        snap = GalaxyMapSnapshot(
            captured_mono=1.0,
            build_id='test',
            camera=_make_cam((0.0, 0.0, 0.0)),
            stars=(GalaxyMapStarView(system_address=1, star_system='Carener', star_class='K'),),
            active_render_count=1,
        )
        w._on_galaxy_map_sample(snap)
        w._poll_galaxy_map_monitor()
        # Mid-snap monitor samples are ignored so navigator does not spam or reshuffle.
        self.assertEqual(w.delivered, [])

        # Silent result clears gate running state without speaking; non-silent speaks once.
        with i18n.use_language('ko'):
            w._on_galaxy_map_snap_complete(GalaxyMapSnapResult('cancelled', 'Carener', 1, silent=True))
            w._poll_galaxy_map_snap_results()
            self.assertEqual(w.delivered, [])
            w._on_galaxy_map_snap_complete(GalaxyMapSnapResult('selected', 'Carener', 1))
            w._poll_galaxy_map_snap_results()
            self.assertEqual(len(w.delivered), 1)
            self.assertIn('Carener 선택됨', str(w.delivered[0]['text']))

    def test_ui_provider_stop_wakes_galmap_events_and_disables_monitor(self) -> None:
        provider = UIProvider(Path('.'), host_check=lambda *_a, **_kw: None)
        provider._galmap_done_event.clear()
        provider._galmap_cam_done_event.clear()
        provider._galmap_monitor_enabled = True
        provider._galmap_monitor_callback = lambda _snap: None

        provider.stop()

        self.assertTrue(provider._galmap_done_event.is_set())
        self.assertTrue(provider._galmap_cam_done_event.is_set())
        self.assertFalse(provider._galmap_monitor_enabled)
        self.assertIsNone(provider._galmap_monitor_callback)

    def test_dashboard_sync_caches_galaxy_map_gate_flags(self) -> None:
        class _SyncWorker(DashboardSyncMixin, GalaxyMapRuntimeMixin):
            pass

        worker = _SyncWorker()
        now = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now)
        engine.consume(Observation(
            'b', 's', 1, now.isoformat(), 'status', 'Status',
            {'event': 'Status', 'timestamp': now.isoformat(), 'Flags': (1 << 24), 'GuiFocus': 6},
        ))
        gate = Mock(spec=DashboardKeyGate)
        gate.is_open = False
        star = GalaxyMapStarView(system_address=1, star_system='Carener', star_class='K')
        worker.engine = engine
        worker.dashboard_gate = gate
        worker.state = {'game': {'pid': 101}}
        worker.input_observer = None
        worker.spatial_beacon = None
        worker.horizon_beacon = None
        worker.docking_beacon = None
        worker.proximity_beacon = None
        worker.combat_audio = None
        worker.compass_align = None
        worker.post_jump_avoidance = None
        worker.bindings = {}
        worker._toggle_binding_cache = {}
        worker._beacon_error_announced = False
        worker._horizon_error_announced = False
        worker._docking_error_announced = False
        worker._proximity_error_announced = False
        worker._combat_audio_error_announced = False
        worker._escape_align_active = False
        worker._escape_probe_active = False
        worker._scoop_auto_beacon_active = False
        worker._interdiction_auto_beacon_active = False
        worker._near_body_for_escape = False
        worker._fsd_charge_started_mono = None
        worker._prev_fsd_jump_flag = False
        worker._pending_fsd_jump_arrival = None
        worker._horizon_beacon_enabled = False
        worker._orbital_monitor_active = False
        worker._orbital_hud_live = False
        worker._docking_granted_active = False
        worker._docking_pad_live = False
        worker._docking_monitor_active = False
        worker._hud_monitor_active = False
        worker._hud_monitor_topic = 'distance'
        worker._hud_monitor_interval_s = 1.25
        worker._sc_monitor_active = False
        worker._sc_monitor_interval_s = 1.0
        worker._last_dashboard_sync_key = None
        on_canvas = [False]
        worker.galaxy_map_navigator = SimpleNamespace(current_star=lambda: star)
        worker.galaxy_map_snap = None
        worker.provider = SimpleNamespace(
            in_text_input=lambda: False,
            on_map_canvas=lambda: on_canvas[0],
            _compass_streaming=False,
            has_live_ui_focus_for_cancel=lambda: False,
            latest_compass_snapshot=lambda max_age_s=1.5: None,
        )
        worker._engine_catalog_revision = lambda: engine.catalog_revision
        worker._bindings_fingerprint = lambda: ()
        worker._read_valid_state = lambda sid: engine._catalog.read_valid_value(sid)
        worker._is_in_game_cockpit = lambda: True
        worker._resolve_toggle_binding = lambda _ctx: (0xBF, False)
        worker._check_odyssey_on_foot_warning = lambda _ctx: None
        worker._refresh_flight_flags_cache = lambda: {}
        worker._radar_combat_flags = lambda: (False, False, False, False)
        worker._build_dashboard_sync_key = lambda **kw: DashboardHelpersMixin._build_dashboard_sync_key(worker, **kw)

        def _fake_assists(**kw):
            worker._last_dashboard_sync_key = worker._build_dashboard_sync_key(
                rev=kw['rev'],
                dash_open=kw['dash_open'],
                is_fg=kw['is_fg'],
                compass_streaming=False,
                post_jump_active=kw['post_jump_active'],
                ui_text_input=kw['ui_text_input'],
                bindings_fp=worker._bindings_fingerprint(),
                in_game=kw['in_game'],
                frontend_blocked=kw['frontend_blocked'],
            )

        worker._sync_dashboard_assists_and_monitors = _fake_assists

        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=101):
            worker._sync_dashboard_context()
            self.assertEqual(gate.configure.call_count, 1)
            self.assertEqual(gate.configure.call_args.kwargs['galaxy_map_active'], True)
            self.assertEqual(gate.configure.call_args.kwargs['galaxy_map_select_active'], False)

            worker._sync_dashboard_context()
            self.assertEqual(gate.configure.call_count, 1)

            on_canvas[0] = True
            worker._sync_dashboard_context()
            self.assertEqual(gate.configure.call_count, 2)
            self.assertEqual(gate.configure.call_args.kwargs['galaxy_map_active'], True)
            self.assertEqual(gate.configure.call_args.kwargs['galaxy_map_select_active'], True)

    def test_zoom_only_pulse_persists_learned_zoom_rate(self) -> None:
        star = GalaxyMapStarView(system_address=99, star_system='Sol', star_class='G', star_pos=(5.0, 0.0, 0.0))
        state = {'zoom': 900.0, 'selected': None, 't': 1.0}
        results: list[GalaxyMapSnapResult] = []
        done = threading.Event()
        zoom_pulses = [0]

        def read_cam() -> GalaxyMapCameraView:
            hovered = star.system_address if state['zoom'] <= 400.0 else None
            return _make_cam((5.0, 0.0, 0.0), zoom=state['zoom'], hovered=hovered, selected=state['selected'])

        def send_key(key: str, _mods: tuple[str, ...], dur: float) -> bool:
            state['t'] += dur
            if key == 'Key_Z':
                zoom_pulses[0] += 1
                state['zoom'] *= math.exp(-1.5 * dur)
            elif key == 'Key_Space' and state['zoom'] <= 400.0:
                state['selected'] = star.system_address
            return True

        assist = GalaxyMapSnapAssist(
            camera_reader=read_cam,
            key_sender=send_key,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            clock=lambda: state['t'],
            clock_ns=lambda: int(state['t'] * 1e9),
            sleep_fn=lambda s: state.__setitem__('t', state['t'] + s),
        )
        initial_rate = assist._zoom_rate
        self.assertTrue(assist.start_snap(star))
        self.assertTrue(done.wait(timeout=3.0), 'GalaxyMapSnapAssist did not complete in time')
        assist.close()
        self.assertEqual(results[0].status, 'selected')
        self.assertGreaterEqual(zoom_pulses[0], 1)
        self.assertGreater(assist._zoom_rate, initial_rate)

    def test_mid_pulse_jk_cancel_then_space_starts_new_snap_without_overlapping_holds(self) -> None:
        star_a = GalaxyMapStarView(system_address=1, star_system='Alpha', star_class='G', star_pos=(20.0, 0.0, 0.0))
        star_b = GalaxyMapStarView(system_address=2, star_system='Beta', star_class='K', star_pos=(5.0, 0.0, 0.0))
        in_pulse_a = threading.Event()
        release_pulse_a = threading.Event()
        selected_b = threading.Event()
        results: list[GalaxyMapSnapResult] = []
        hold_lock = threading.Lock()
        active_holds = [0]
        max_holds = [0]
        worker_tids: list[int] = []
        keys_for_b: list[str] = []
        state = {'phase': 'a', 'selected': None, 't': 1.0}

        def read_cam() -> GalaxyMapCameraView:
            if state['phase'] == 'b':
                return _make_cam((5.0, 0.0, 0.0), zoom=100.0, hovered=star_b.system_address, selected=state['selected'])
            return _make_cam((0.0, 0.0, 0.0), zoom=100.0, hovered=None, selected=state['selected'])

        def send_key(key: str, _mods: tuple[str, ...], dur: float) -> bool:
            worker_tids.append(threading.get_ident())
            with hold_lock:
                active_holds[0] += 1
                max_holds[0] = max(max_holds[0], active_holds[0])
            try:
                if state['phase'] == 'a':
                    in_pulse_a.set()
                    release_pulse_a.wait(timeout=2.0)
                    return True
                keys_for_b.append(key)
                if key == 'Key_Space':
                    state['selected'] = star_b.system_address
                return True
            finally:
                with hold_lock:
                    active_holds[0] -= 1

        def on_complete(res: GalaxyMapSnapResult) -> None:
            results.append(res)
            if res.system_address == star_b.system_address and res.status == 'selected':
                selected_b.set()

        assist = GalaxyMapSnapAssist(
            camera_reader=read_cam,
            key_sender=send_key,
            context_ok=lambda: True,
            on_complete=on_complete,
            clock=lambda: state['t'],
            clock_ns=lambda: int(state['t'] * 1e9),
            sleep_fn=lambda s: state.__setitem__('t', state['t'] + s),
        )
        try:
            self.assertTrue(assist.start_snap(star_a))
            self.assertTrue(in_pulse_a.wait(timeout=2.0))

            # 1) Simulate J/K silent cancel while pulse A is still held.
            self.assertTrue(assist.cancel(silent=True))
            self.assertFalse(assist.active)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].status, 'cancelled')
            self.assertTrue(results[0].silent)

            # 2) Immediately press Space for star_b while pulse A is still held.
            state['phase'] = 'b'
            self.assertTrue(assist.start_snap(star_b))
            self.assertTrue(assist.active)
            self.assertEqual(keys_for_b, [])

            # 3) Releasing pulse A lets star_b run serially on the same actor thread.
            release_pulse_a.set()
            self.assertTrue(selected_b.wait(timeout=2.0))
            self.assertEqual(max_holds[0], 1)
            self.assertEqual(len(set(worker_tids)), 1)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[1].status, 'selected')
            self.assertEqual(results[1].system_address, star_b.system_address)

            # 4) Explicit Space cancel (silent=False) clears active and emits immediately mid-pulse.
            in_pulse_a.clear()
            release_pulse_a.clear()
            state['phase'] = 'a'
            state['selected'] = None
            results.clear()
            self.assertTrue(assist.start_snap(star_a))
            self.assertTrue(in_pulse_a.wait(timeout=2.0))
            self.assertTrue(assist.cancel(silent=False))
            self.assertFalse(assist.active)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].status, 'cancelled')
            self.assertFalse(results[0].silent)
            release_pulse_a.set()
        finally:
            release_pulse_a.set()
            assist.close()


if __name__ == '__main__':
    unittest.main()
