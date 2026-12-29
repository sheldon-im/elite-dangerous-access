"""Offline KO/EN regression tests for post-jump arrival dethrottle, wording, and settings sync."""
from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.i18n import use_language
from elite_access.launcher_settings import LauncherSettings
from elite_access.runtime import ProductWorker
from elite_access.ship_feedback import ShipOperationFeedback


def _make_entry(value, *, status: str = 'current', reason: str | None = None):
    return SimpleNamespace(status=status, value=value, reason=reason, evidence=())


def _make_sync_worker(*, state_map: dict[str, object], pja, in_game: bool = True) -> ProductWorker:
    w = object.__new__(ProductWorker)
    w.stop = threading.Event()
    w.state = {}
    w.bindings = None
    w.provider = None
    w.input_observer = None
    w.dashboard = None
    w.dashboard_gate = SimpleNamespace(
        is_open=False,
        configure=lambda **_kw: None,
        force_close=lambda: None,
        configure_boost_guard=lambda **_kw: None,
        configure_flight_repeat_filter=lambda **_kw: None,
    )
    w.engine = SimpleNamespace(
        session_active=True,
        _official_stream_ended=False,
        _last_seq=1,
        read_state=lambda sid: _make_entry(state_map.get(sid)),
        make_message=lambda text, prio, key, scope='status': SimpleNamespace(
            text=text, priority=prio, key=key, scope=scope,
        ),
    )
    w.controller = None
    w.spatial_beacon = None
    w.horizon_beacon = None
    w.docking_beacon = None
    w.proximity_beacon = None
    w.combat_audio = None
    w.collider_soundscape = None
    w.compass_align = None
    w.star_avoidance = None
    w.ship_computer_monitor = None
    w.post_jump_avoidance = pja
    w._beacon_error_announced = False
    w._horizon_error_announced = False
    w._docking_error_announced = False
    w._proximity_error_announced = False
    w._combat_audio_error_announced = False
    w._escape_align_active = False
    w._escape_align_is_jump = False
    w._escape_probe_active = False
    w._scoop_auto_beacon_active = False
    w._scoop_auto_suppressed = False
    w._interdiction_auto_beacon_active = False
    w._seamless_beacon_auto_active = False
    w._manual_beacon_enabled = False
    w._horizon_beacon_enabled = False
    w._proximity_audio_enabled = False
    w._fsd_charge_started_mono = None
    w._fsd_charge_last_true_mono = None
    w._pending_fsd_jump_arrival = None
    w._last_fsd_jump_arrival_mono = -1e9
    w._hyperspace_jump_in_progress = False
    w._prev_fsd_jump_flag = False
    w._current_ship_name = 'Sidewinder'
    w._docking_granted_active = False
    w._docking_pad_live = False
    w._docking_monitor_active = False
    w._orbital_monitor_active = False
    w._orbital_hud_live = False
    w._last_orbital_pitch_deg = None
    w._orbital_hold_level = False
    w._last_valid_near_planet_mono = 0.0
    w._last_orbital_body_name = None
    w._near_body_for_escape = False
    w._star_blocks_forward_path = False
    w._last_beacon_mode_decision = None
    w._last_dashboard_sync_key = None
    w._last_dashboard_gate_cfg = None
    w._last_dashboard_gate_cfg_gate = None
    w._cached_flight_flags = {}
    w._cached_engine_target_name = None
    w._awaiting_cockpit_location = False
    w._ship_destroyed = False
    w._shutdown_teardown_done = False
    w._was_in_game_cockpit = in_game
    w._records = []
    w._in_game_flag = in_game
    w._engine_catalog_revision = lambda: None
    w._bindings_fingerprint = lambda: None
    w._provider_frontend_blocked = lambda: False
    w._is_game_foreground = lambda: True
    w._is_in_game_cockpit = lambda: w._in_game_flag
    w._resolve_toggle_binding = lambda _ctx: (0xBF, False)
    w._check_odyssey_on_foot_warning = lambda _ctx: None
    w._read_valid_state = lambda sid: state_map.get(sid)
    w._resolve_boost_guard_target = lambda: (None, False)
    w._sync_dashboard_assists_and_monitors = lambda **_kw: None
    w._radar_combat_flags = lambda: (False, False, False, False)
    w._refresh_flight_flags_cache = lambda: {}
    w._snapshot_enhanced_context = lambda from_callback=False: {}
    w.record = lambda source, kind, payload: w._records.append((source, kind, payload))
    w.deliver = lambda _msgs: None
    return w


class _FakePJA:
    def __init__(self) -> None:
        self.active = False
        self.contexts: list[dict] = []
        self.arrivals: list[tuple[str | None, str | None]] = []

    def update_context(self, **kw) -> None:
        self.contexts.append(dict(kw))

    def on_hyperspace_arrival(self, *, star_class=None, ship_name=None, journal_corroborated=None) -> bool:
        if self.contexts and self.contexts[-1].get('escape_vector_active'):
            return False
        self.arrivals.append((star_class, ship_name))
        self.active = True
        return True

    def reset(self) -> None:
        self.active = False

    def status(self) -> dict:
        return {'active': self.active, 'arrivals': len(self.arrivals)}


class PostJumpArrivalRegressionTests(unittest.TestCase):
    def test_pending_arrival_survives_transient_flags_zero_and_blocks_escape_align_race(self):
        state = {
            'context.vehicle': None,
            'navigation.gui_focus': 0,
            'flight.supercruise': False,
            'flight.fsd_jump': False,
            'flight.fsd_charging': False,
            'vehicle.docked': False,
            'vehicle.landed': False,
        }
        pja = _FakePJA()
        w = _make_sync_worker(state_map=state, pja=pja, in_game=False)
        now = time.monotonic()
        w._pending_fsd_jump_arrival = ('M', 'type9')
        w._last_fsd_jump_arrival_mono = now
        w._hyperspace_jump_in_progress = True

        # Tick 1: Status.json is still Flags=0 (in_game=False). Arrival MUST be retained!
        w._sync_dashboard_context()
        self.assertEqual(w._pending_fsd_jump_arrival, ('M', 'type9'))
        self.assertEqual(pja.arrivals, [])

        # Tick 2 (~1.1s later): Supercruise returns while lingering fsd_charging is still True.
        # want_escape_align MUST yield so on_hyperspace_arrival succeeds!
        state['context.vehicle'] = 'ship'
        state['flight.supercruise'] = True
        state['flight.fsd_charging'] = True
        w._in_game_flag = True
        w._sync_dashboard_context()

        self.assertIsNone(w._pending_fsd_jump_arrival)
        self.assertFalse(w._hyperspace_jump_in_progress)
        self.assertEqual(pja.arrivals, [('M', 'type9')])
        self.assertFalse(pja.contexts[-1]['escape_vector_active'])
        self.assertTrue(any(k == 'post_jump_avoidance_started' for _s, k, _p in w._records))

    def test_pending_arrival_expires_on_ttl_docked_or_stream_ended(self):
        for scenario in ('ttl', 'docked', 'stream_ended'):
            with self.subTest(scenario=scenario):
                state = {
                    'context.vehicle': 'ship' if scenario == 'docked' else None,
                    'navigation.gui_focus': 0,
                    'flight.supercruise': False,
                    'flight.fsd_jump': False,
                    'flight.fsd_charging': False,
                    'vehicle.docked': (scenario == 'docked'),
                    'vehicle.landed': False,
                }
                pja = _FakePJA()
                w = _make_sync_worker(state_map=state, pja=pja, in_game=(scenario == 'docked'))
                w._pending_fsd_jump_arrival = ('K', 'Sidewinder')
                w._last_fsd_jump_arrival_mono = (
                    time.monotonic() - 12.0 if scenario == 'ttl' else time.monotonic()
                )
                if scenario == 'stream_ended':
                    w.engine._official_stream_ended = True
                w._sync_dashboard_context()
                self.assertIsNone(w._pending_fsd_jump_arrival)
                self.assertEqual(pja.arrivals, [])

    def test_pending_arrival_clears_when_pja_is_none_and_in_game(self):
        state = {
            'context.vehicle': 'ship',
            'navigation.gui_focus': 0,
            'flight.supercruise': True,
            'flight.fsd_jump': False,
            'flight.fsd_charging': False,
            'vehicle.docked': False,
            'vehicle.landed': False,
        }
        w = _make_sync_worker(state_map=state, pja=None, in_game=True)
        w._pending_fsd_jump_arrival = ('G', 'Sidewinder')
        w._last_fsd_jump_arrival_mono = time.monotonic()
        w._sync_dashboard_context()
        self.assertIsNone(w._pending_fsd_jump_arrival)

    def test_fsd_jump_arrival_wording_matches_active_mode_ko_and_en(self):
        engine = AccessibilityEngine(live=True, expected_build_id='a' * 64, expected_session_id='sess')
        fb = ShipOperationFeedback(engine)
        cases = (
            (
                True, True,
                '항성 앞 도착, 자동 감속 후 3D 우회 비콘을 켭니다',
                'Arrived at star, auto-dethrottling and enabling 3D detour beacon',
            ),
            (
                True, False,
                '항성 앞 도착, 안전 구역으로 자동 이동 중',
                'Arrived at star, auto-avoiding to safe clearance',
            ),
            (
                False, True,
                '항성 앞 도착, X 키로 감속하세요',
                'Arrived at star, press X to zero throttle',
            ),
        )
        for pja_on, seamless_on, exp_ko, exp_en in cases:
            fb.post_jump_avoidance_enabled = pja_on
            fb.seamless_post_jump_beacon = seamless_on
            with use_language('ko'):
                msgs_ko = fb._on_journal('FSDJump', {'StarSystem': 'Sol', 'FuelLevel': 8.0}, verbosity='normal')
                self.assertIn(exp_ko, msgs_ko[0].text)
            with use_language('en'):
                msgs_en = fb._on_journal('FSDJump', {'StarSystem': 'Sol', 'FuelLevel': 8.0}, verbosity='normal')
                self.assertIn(exp_en, msgs_en[0].text)

    def test_lifecycle_post_jump_toggle_does_not_touch_eddn_or_raise_and_settings_syncs_seamless(self):
        w = object.__new__(ProductWorker)
        w._pending_settings_ops = queue.SimpleQueue()
        w._initial_verbosity = 'normal'
        w._horizon_beacon_enabled = True
        w._proximity_audio_enabled = True
        w._seamless_post_jump_beacon = True
        w._post_jump_avoidance_enabled = True
        w._eddn_enabled = True
        w.horizon_beacon = None
        w.proximity_beacon = None
        w.collider_soundscape = None
        w.eddn_contributor = SimpleNamespace(
            set_enabled=lambda _v: (_ for _ in ()).throw(AssertionError('eddn should not be touched')),
            status=lambda: {'enabled': True},
        )
        pja_state = {'enabled': True, 'seamless': True}
        w.post_jump_avoidance = SimpleNamespace(
            set_enabled=lambda v: pja_state.__setitem__('enabled', v),
            set_seamless_dethrottle_only=lambda v: pja_state.__setitem__('seamless', v),
        )
        fb = SimpleNamespace(post_jump_avoidance_enabled=True, seamless_post_jump_beacon=True)
        w.controller = SimpleNamespace(verbosity='normal', _ship_feedback=fb)
        w.provider = None
        w.state = {}
        w._last_dashboard_sync_key = 'prev'

        # Exercising the public toggle API must not raise AttributeError or alter _eddn_enabled
        w.set_post_jump_avoidance_enabled(False)
        w._drain_pending_settings()
        self.assertFalse(w._post_jump_avoidance_enabled)
        self.assertFalse(pja_state['enabled'])
        self.assertFalse(fb.post_jump_avoidance_enabled)
        self.assertTrue(w._eddn_enabled)

        w.set_post_jump_avoidance_enabled(True)
        w._drain_pending_settings()
        self.assertTrue(w._post_jump_avoidance_enabled)
        self.assertTrue(pja_state['enabled'])
        self.assertTrue(fb.post_jump_avoidance_enabled)
        self.assertTrue(w._eddn_enabled)

        # Draining full LauncherSettings must sync seamless_post_jump_beacon to _ship_feedback
        w.eddn_contributor = None
        w._pending_settings_ops.put(('settings', LauncherSettings(
            post_jump_avoidance_enabled=True,
            seamless_post_jump_beacon=False,
            eddn_enabled=True,
        )))
        w._drain_pending_settings()
        self.assertTrue(w._post_jump_avoidance_enabled)
        self.assertFalse(w._seamless_post_jump_beacon)
        self.assertFalse(pja_state['seamless'])
        self.assertFalse(fb.seamless_post_jump_beacon)

    def test_direct_ram_status_floor_bypass_rejects_stale_and_zero_frames_then_sustains(self):
        class _FakePja:
            def __init__(self):
                self.active = False
                self.arrivals = []
                self.contexts = []

            def update_context(self, **kw):
                self.contexts.append(kw)

            def on_hyperspace_arrival(self, *, star_class=None, ship_name=None, journal_corroborated=None):
                self.arrivals.append((star_class, ship_name))
                self.active = True
                return True

            def status(self):
                return {'phase': 'dethrottle' if self.active else 'idle'}

        flags_sc = (1 << 24) | (1 << 4)
        base_mono = time.monotonic()
        base_ns = int(base_mono * 1_000_000_000)
        ram_slot = [None]
        state = {
            'context.vehicle': None,
            'navigation.gui_focus': 0,
            'flight.supercruise': False,
            'flight.fsd_jump': False,
            'flight.fsd_charging': False,
            'vehicle.docked': False,
            'vehicle.landed': False,
        }
        pja = _FakePja()
        w = _make_sync_worker(state_map=state, pja=pja, in_game=False)
        w.provider = SimpleNamespace(latest_native_status_dict=lambda *, max_age_s=1.0: ram_slot[0])
        w._pending_fsd_jump_arrival = ('M', 'Sidewinder')
        w._last_fsd_jump_arrival_mono = base_mono
        w._hyperspace_jump_in_progress = True

        # 1. Stale pre-jump RAM frame (ts < last_arr_mono_ns) must be rejected.
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, base_ns - 500_000_000)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [])
        self.assertIsNotNone(w._pending_fsd_jump_arrival)
        self.assertFalse(pja.contexts[-1]['foreground'])

        # 2. Mid-spawn transient zero RAM frame (InMainShip, Pips 0/0/0, Fuel 0) must be rejected.
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [0, 0, 0], 'Fuel': {'FuelMain': 0.0, 'FuelReservoir': 0.0}}, base_ns + 50_000_000)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [])
        self.assertIsNotNone(w._pending_fsd_jump_arrival)

        # 3. Fresh post-arrival RAM frame starts PJA immediately even while engine in_game is still False.
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, base_ns + 100_000_000)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [('M', 'Sidewinder')])
        self.assertIsNone(w._pending_fsd_jump_arrival)
        self.assertTrue(pja.contexts[-1]['foreground'])
        self.assertTrue(pja.contexts[-1]['supercruise'])

        # 4. Subsequent tick still blocked by status_floor sustains foreground=True via _pja_native_trigger_ts_ns.
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, base_ns + 150_000_000)
        w._sync_dashboard_context()
        self.assertTrue(pja.contexts[-1]['foreground'])

        # 5. Once engine catches up (in_game=True), PJA hands off cleanly and clears trigger ts after finish.
        w._in_game_flag = True
        state.update({'context.vehicle': 'ship', 'flight.supercruise': True})
        w._sync_dashboard_context()
        self.assertTrue(pja.contexts[-1]['foreground'])
        pja.active = False
        w._sync_dashboard_context()
        self.assertEqual(w._pja_native_trigger_ts_ns, 0)

    def test_pure_ram_fallback_handles_flags_zero_witchspace_without_false_triggers(self):
        class _FakePja:
            def __init__(self):
                self.active = False
                self.arrivals = []
                self.contexts = []

            def update_context(self, **kw):
                self.contexts.append(kw)

            def on_hyperspace_arrival(self, *, star_class=None, ship_name=None, journal_corroborated=None):
                self.arrivals.append((star_class, ship_name))
                self.active = True
                return True

            def status(self):
                return {'phase': 'dethrottle' if self.active else 'idle'}

        flags_sc = (1 << 24) | (1 << 4)
        flags_jump = (1 << 24) | (1 << 30)
        base_ns = int(time.monotonic() * 1_000_000_000)
        ram_slot = [None]
        state = {
            'context.vehicle': 'ship',
            'navigation.gui_focus': 0,
            'flight.supercruise': True,
            'flight.fsd_jump': False,
            'flight.fsd_charging': False,
            'vehicle.docked': False,
            'vehicle.landed': False,
        }
        pja = _FakePja()
        w = _make_sync_worker(state_map=state, pja=pja, in_game=True)
        w.provider = SimpleNamespace(latest_native_status_dict=lambda *, max_age_s=1.0: ram_slot[0])
        w._hyperspace_jump_in_progress = True

        # 1. Pre-jump Supercruise before tunnel MUST NOT false-trigger.
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, base_ns)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [])

        # 2. StartJump status invalidation (supercruise=None, in_game=False) MUST NOT false-trigger.
        w._in_game_flag = False
        state.update({'context.vehicle': None, 'flight.supercruise': None, 'flight.fsd_jump': None})
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [])

        # 3. FsdJump=1 then ~12s Flags=0 witchspace clears _prev_fsd_jump_flag.
        ram_slot[0] = ({'Flags': flags_jump, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, base_ns + 1_000_000)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [])
        ram_slot[0] = ({'Flags': 0, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [0, 0, 0], 'Fuel': {'FuelMain': 0.0, 'FuelReservoir': 0.0}}, base_ns + 2_000_000)
        state.update({'flight.supercruise': False, 'flight.fsd_jump': False})
        w._sync_dashboard_context()
        self.assertFalse(w._prev_fsd_jump_flag)
        self.assertTrue(w._hyperspace_tunnel_observed)
        self.assertEqual(pja.arrivals, [])

        # 4. RAM flips Flags=0 -> InMainShip|Supercruise with no Journal FSDJump: fallback fires immediately.
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, base_ns + 3_000_000)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [(None, 'Sidewinder')])
        self.assertFalse(w._hyperspace_jump_in_progress)
        self.assertFalse(w._hyperspace_tunnel_observed)

    def test_direct_ram_bypass_passes_gui_focus_and_blocks_panel_open(self):
        class _PanelAwarePja:
            def __init__(self):
                self.active = False
                self.arrivals = []
                self.gui_focus = None

            def update_context(self, **kw):
                self.gui_focus = kw.get('gui_focus')

            def on_hyperspace_arrival(self, *, star_class=None, ship_name=None, journal_corroborated=None):
                if self.gui_focus not in (None, 0):
                    return False
                self.arrivals.append((star_class, ship_name))
                self.active = True
                return True

            def status(self):
                return {'phase': 'dethrottle' if self.active else 'idle'}

        flags_sc = (1 << 24) | (1 << 4)
        base_mono = time.monotonic()
        base_ns = int(base_mono * 1_000_000_000)
        pja = _PanelAwarePja()
        w = _make_sync_worker(
            state_map={
                'context.vehicle': None,
                'navigation.gui_focus': 0,
                'flight.supercruise': False,
                'flight.fsd_jump': False,
                'flight.fsd_charging': False,
                'vehicle.docked': False,
                'vehicle.landed': False,
            },
            pja=pja,
            in_game=False,
        )
        w.provider = SimpleNamespace(
            latest_native_status_dict=lambda *, max_age_s=1.0: (
                {'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 2, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}},
                base_ns + 50_000_000,
            ),
        )
        w._pending_fsd_jump_arrival = ('K', 'Sidewinder')
        w._last_fsd_jump_arrival_mono = base_mono
        w._sync_dashboard_context()
        self.assertEqual(pja.gui_focus, 2)
        self.assertEqual(pja.arrivals, [])

    def test_delayed_fsd_jump_after_pure_ram_start_keeps_foreground_true(self):
        class _FakePja:
            def __init__(self):
                self.active = False
                self.arrivals = []
                self.contexts = []

            def update_context(self, **kw):
                self.contexts.append(kw)

            def on_hyperspace_arrival(self, *, star_class=None, ship_name=None, journal_corroborated=None):
                if self.active:
                    return False
                self.arrivals.append((star_class, ship_name))
                self.active = True
                return True

            def status(self):
                return {'phase': 'dethrottle' if self.active else 'idle'}

        flags_sc = (1 << 24) | (1 << 4)
        base_mono = time.monotonic()
        base_ns = int(base_mono * 1_000_000_000)
        ram_slot = [({'Flags': 0, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [0, 0, 0], 'Fuel': {'FuelMain': 0.0, 'FuelReservoir': 0.0}}, base_ns)]
        state = {
            'context.vehicle': None,
            'navigation.gui_focus': 0,
            'flight.supercruise': False,
            'flight.fsd_jump': False,
            'flight.fsd_charging': False,
            'vehicle.docked': False,
            'vehicle.landed': False,
        }
        pja = _FakePja()
        w = _make_sync_worker(state_map=state, pja=pja, in_game=False)
        w.provider = SimpleNamespace(latest_native_status_dict=lambda *, max_age_s=1.0: ram_slot[0])
        w._hyperspace_jump_in_progress = True

        # 1. Witchspace tunnel seen in RAM (Flags=0), then RAM flips to Supercruise -> starts PJA.
        w._sync_dashboard_context()
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, base_ns + 20_000_000)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [(None, 'Sidewinder')])
        self.assertTrue(pja.active)
        self.assertTrue(pja.contexts[-1]['foreground'])

        # 2. Delayed Journal FSDJump arrives ~30ms later (last_arr_mono > native_ts_ns) while in_game is still False.
        w._pending_fsd_jump_arrival = ('M', 'Sidewinder')
        w._last_fsd_jump_arrival_mono = (base_ns + 50_000_000) / 1_000_000_000
        w._sync_dashboard_context()
        self.assertTrue(pja.contexts[-1]['foreground'])
        self.assertIsNone(w._pending_fsd_jump_arrival)
        self.assertEqual(w._pja_native_trigger_ts_ns, base_ns + 20_000_000)

    def test_engine_flags_zero_during_status_floor_does_not_poison_tunnel_ts(self):
        class _FakePja:
            def __init__(self):
                self.active = False
                self.arrivals = []
                self.contexts = []

            def update_context(self, **kw):
                self.contexts.append(kw)

            def on_hyperspace_arrival(self, *, star_class=None, ship_name=None, journal_corroborated=None):
                self.arrivals.append((star_class, ship_name))
                self.active = True
                return True

            def status(self):
                return {'phase': 'dethrottle' if self.active else 'idle'}

        flags_sc = (1 << 24) | (1 << 4)
        base_ns = int(time.monotonic() * 1_000_000_000)
        ram_slot = [({'Flags': 0, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [0, 0, 0], 'Fuel': {'FuelMain': 0.0, 'FuelReservoir': 0.0}}, base_ns)]
        state = {
            'context.vehicle': None,
            'navigation.gui_focus': 0,
            'flight.supercruise': False,
            'flight.fsd_jump': False,
            'flight.fsd_charging': False,
            'vehicle.docked': False,
            'vehicle.landed': False,
        }
        pja = _FakePja()
        w = _make_sync_worker(state_map=state, pja=pja, in_game=False)
        w.engine._flags = 0
        w.provider = SimpleNamespace(latest_native_status_dict=lambda *, max_age_s=1.0: ram_slot[0])
        w._hyperspace_jump_in_progress = True

        w._sync_dashboard_context()
        self.assertEqual(w._hyperspace_tunnel_ts_ns, base_ns)

        # RAM returns InMainShip|Supercruise while engine._flags is still 0 under status_floor.
        arrival_ts = base_ns + 40_000_000
        ram_slot[0] = ({'Flags': flags_sc, 'Flags2': 0, 'GuiFocus': 0, 'Pips': [4, 4, 4], 'Fuel': {'FuelMain': 10.0, 'FuelReservoir': 0.5}}, arrival_ts)
        w._sync_dashboard_context()
        self.assertEqual(pja.arrivals, [(None, 'Sidewinder')])
        self.assertTrue(pja.contexts[-1]['foreground'])

    def test_pure_ram_tunnel_suppresses_escape_align_when_fsd_charging_lingers(self):
        class _FakePja:
            def __init__(self):
                self.active = False
                self.arrivals = []
                self.contexts = []

            def update_context(self, **kw):
                self.contexts.append(kw)

            def on_hyperspace_arrival(self, *, star_class=None, ship_name=None, journal_corroborated=None):
                if self.contexts[-1].get('escape_vector_active'):
                    return False
                self.arrivals.append((star_class, ship_name))
                self.active = True
                return True

            def status(self):
                return {'phase': 'dethrottle' if self.active else 'idle'}

        state = {
            'context.vehicle': 'ship',
            'navigation.gui_focus': 0,
            'flight.supercruise': True,
            'flight.fsd_jump': False,
            'flight.fsd_charging': True,
            'vehicle.docked': False,
            'vehicle.landed': False,
        }
        pja = _FakePja()
        w = _make_sync_worker(state_map=state, pja=pja, in_game=True)
        w._hyperspace_jump_in_progress = True
        w._hyperspace_tunnel_observed = True
        w._sync_dashboard_context()
        self.assertFalse(pja.contexts[-1]['escape_vector_active'])
        self.assertEqual(pja.arrivals, [(None, 'Sidewinder')])

    def test_native_post_jump_supercruise_ready_helper_and_start_jump_latch_reset(self):
        from elite_access.post_jump_avoidance_helpers import is_native_post_jump_supercruise_ready

        flags_sc = (1 << 24) | (1 << 4)
        base_ns = 2_000_000_000
        self.assertFalse(is_native_post_jump_supercruise_ready(
            native_raw=None, native_ts_ns=base_ns, is_transient_zero=False,
            pending_arrival=True, last_arr_mono=1.0, jump_in_prog=False,
            tunnel_seen=False, tunnel_ts=0, post_jump_active=False, trig_ts=0,
        ))
        self.assertFalse(is_native_post_jump_supercruise_ready(
            native_raw={'Flags': flags_sc, 'Flags2': 1}, native_ts_ns=base_ns, is_transient_zero=False,
            pending_arrival=True, last_arr_mono=1.0, jump_in_prog=False,
            tunnel_seen=False, tunnel_ts=0, post_jump_active=False, trig_ts=0,
        ))
        self.assertTrue(is_native_post_jump_supercruise_ready(
            native_raw={'Flags': flags_sc, 'Flags2': 0}, native_ts_ns=base_ns, is_transient_zero=False,
            pending_arrival=True, last_arr_mono=3.0, jump_in_prog=False,
            tunnel_seen=False, tunnel_ts=0, post_jump_active=True, trig_ts=base_ns - 10,
        ))
        self.assertFalse(is_native_post_jump_supercruise_ready(
            native_raw={'Flags': flags_sc, 'Flags2': 0}, native_ts_ns=base_ns, is_transient_zero=False,
            pending_arrival=False, last_arr_mono=0.0, jump_in_prog=True,
            tunnel_seen=True, tunnel_ts=base_ns, post_jump_active=False, trig_ts=0,
        ))
        self.assertTrue(is_native_post_jump_supercruise_ready(
            native_raw={'Flags': flags_sc, 'Flags2': 0}, native_ts_ns=base_ns + 1, is_transient_zero=False,
            pending_arrival=False, last_arr_mono=0.0, jump_in_prog=True,
            tunnel_seen=True, tunnel_ts=base_ns, post_jump_active=False, trig_ts=0,
        ))

        # Verify StartJump resets stale tunnel latch fields cleanly in poll_loop.py
        from pathlib import Path
        poll_src = (Path(__file__).resolve().parents[1] / 'src' / 'elite_access' / 'runtime' / 'poll_loop.py').read_text(encoding='utf-8')
        self.assertIn("elif ev_kind == 'StartJump':\n                        self._hyperspace_tunnel_observed = False\n                        self._hyperspace_tunnel_ts_ns = 0", poll_src)


if __name__ == '__main__':
    unittest.main()
