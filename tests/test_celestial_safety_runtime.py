"""Offline KO/EN integration tests wiring CelestialSafetyGuard into ProductWorker runtime."""
from __future__ import annotations

import math
import queue
import threading
import time
from types import SimpleNamespace
import unittest

from elite_access.celestial_safety import (
    FlightPhase,
    SafetyDecision,
    SafetyTier,
)
from elite_access.enhanced_beacon import EnhancedBeaconRouter, GuidedBeaconSolution, TurnCountdownMonitor
from elite_access.i18n import use_language
from elite_access.launcher_settings import LauncherSettings
from elite_access.post_jump_avoidance import PostJumpAvoidanceAssist
from elite_access.proximity_beacon import ProximityAudioBeacon
from elite_access.runtime import ProductWorker
from elite_access.runtime.celestial_safety_sync import (
    apply_radar_safety_decision,
    evaluate_celestial_safety,
)
from elite_access.star_avoidance import StarAvoidanceAdvisor
from native.hubs.scaleform.models import CompassSnapshot
from native.hubs.ship_state.bridges.radar import RadarSnapshot, RadarSphere, compute_star_escape_vector
from native.hubs.ship_state.views import ShipNavTargetView


def _sphere(
    x: float,
    y: float,
    z: float,
    radius: float,
    *,
    is_hazard: bool = False,
    is_danger_rgba: bool = False,
    body_class: str = 'star',
) -> RadarSphere:
    dist = math.sqrt(x * x + y * y + z * z)
    esc_vec, esc_code, behind_safe = compute_star_escape_vector(x, y, z)
    return RadarSphere(
        kind=('hazard_body' if is_hazard else 'body'),
        is_hazard=is_hazard,
        is_danger_rgba=is_danger_rgba,
        body_class=body_class,
        x=x,
        y=y,
        z=z,
        radius=radius,
        rgba=(1.0, 0.2, 0.0, 1.0),
        distance_norm=dist,
        clock=12,
        elevation='level',
        escape_local_ruf=esc_vec,
        escape_direction_code=esc_code,
        behind_safe=behind_safe,
    )


def _compass_ahead() -> CompassSnapshot:
    return CompassSnapshot(
        active=True,
        in_front=True,
        prev_dir=1,
        vector=(0.0, 1.0, 0.0),
        azimuth_deg=0.0,
        elevation_deg=0.0,
        off_axis_deg=0.0,
        aligned=True,
        validated=True,
    )


class _DummySoundscape:
    def __init__(self) -> None:
        self.enabled = True
        self.colliders: list[tuple] = []
        self.contexts: list[dict] = []
        self.warning_chimes = 0
        self.clear_chimes = 0
        self.path_clear_chimes = 0

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def update_context(self, **kwargs) -> None:
        self.contexts.append(dict(kwargs))
        self.colliders.append((tuple(kwargs.get('colliders') or ()), bool(kwargs.get('supercruise'))))

    def update_colliders(self, colliders, *, supercruise: bool = False) -> None:
        self.colliders.append((tuple(colliders), supercruise))

    def play_warning_chime(self) -> None:
        self.warning_chimes += 1

    def play_clear_chime(self) -> None:
        self.clear_chimes += 1

    def play_path_clear_chime(self) -> None:
        self.path_clear_chimes += 1

    def status(self) -> dict:
        return {'enabled': self.enabled}


class _DummyBeacon:
    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.duck_scales: list[float] = []
        self.compasses: list[object] = []

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def set_duck_scale(self, scale: float) -> None:
        self.duck_scales.append(scale)

    def update_compass(self, snap, suppress_lock_chime: bool = False) -> None:
        self.compasses.append(snap)


class _DummyAlign:
    def __init__(self) -> None:
        self.contexts: list[dict] = []
        self.compasses: list[object] = []

    def update_context(self, **kwargs) -> None:
        self.contexts.append(dict(kwargs))

    def update_compass(self, snap) -> None:
        self.compasses.append(snap)


class _DummyProximityBeacon:
    def __init__(self) -> None:
        self.enabled = True
        self.audio_mode = 'auto'
        self.updated: list[tuple] = []
        self.proximity_calls: list[tuple] = []
        self.evasion_calls: list[tuple] = []
        self.silenced = 0

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)

    def set_celestial_audio_mode(self, mode: str) -> None:
        self.audio_mode = mode

    def update(self, *args) -> None:
        self.updated.append(args)

    def update_proximity(self, level: int, **kwargs) -> None:
        self.proximity_calls.append((level, kwargs))

    def update_star_evasion(self, *args, **kwargs) -> None:
        self.evasion_calls.append((args, kwargs))

    def silence(self) -> None:
        self.silenced += 1

    def status(self) -> dict:
        return {'enabled': self.enabled, 'audio_mode': self.audio_mode}


def _make_runtime_worker(
    *,
    rad_snap: RadarSnapshot | None = None,
    beacon_enabled: bool = True,
    supercruise: bool = True,
    heat_pct: float | None = 35.0,
) -> tuple[ProductWorker, _DummySoundscape, _DummyBeacon, _DummyAlign, _DummyProximityBeacon, list, list]:
    rt = object.__new__(ProductWorker)
    rt.stop = threading.Event()
    rt.state = {'product_running': True}
    delivered: list = []
    recorded: list = []
    rt.engine = SimpleNamespace(
        make_message=lambda txt, prio, key, scope='status': SimpleNamespace(
            text=txt, priority=prio, key=key, scope=scope,
        ),
        read_state=lambda _sid: SimpleNamespace(status='unknown', value=None, reason=None, evidence=()),
    )
    rt.deliver = lambda msgs: delivered.extend(msgs)
    rt.record = lambda src, kind, payload: recorded.append((src, kind, payload))
    rt.provider = None
    rt.controller = SimpleNamespace(
        verbosity='normal',
        _ship_feedback=SimpleNamespace(
            post_jump_avoidance_enabled=True,
            seamless_post_jump_beacon=True,
        ),
    )
    rt.dashboard_gate = None
    rt.input_observer = None
    rt.post_jump_avoidance = None
    rt.star_avoidance = StarAvoidanceAdvisor()
    rt.ship_computer_monitor = SimpleNamespace(
        recent_impact=lambda: False,
        proximity_active=lambda: False,
        update=lambda *_a, **_kw: (),
        runtime_module_faults=lambda: (),
    )
    rt.enhanced_router = EnhancedBeaconRouter()
    rt.turn_countdown = TurnCountdownMonitor()
    rt.horizon_beacon = SimpleNamespace(enabled=True, set_enabled=lambda _v: None)
    rt.mining_sonar = SimpleNamespace(enabled=False, set_enabled=lambda _v: None)
    rt.eddn_contributor = None
    rt._pending_settings_ops = queue.SimpleQueue()
    rt._enhanced_lock = threading.RLock()
    rt._enhanced_speech_queue = queue.SimpleQueue()
    rt._owner_thread_id = threading.get_ident()
    rt._proximity_audio_enabled = True
    rt._proximity_error_announced = False
    rt._celestial_guard_mode = 'balanced'
    rt._beacon_detour_policy = 'auto'
    rt._celestial_audio_mode = 'auto'
    rt._post_jump_behavior = 'dethrottle_only'
    rt._post_jump_avoidance_enabled = True
    rt._seamless_post_jump_beacon = True
    rt._latest_radar_snap = rad_snap
    rt._latest_radar_snap_mono = time.monotonic()
    rt._latest_collision_snap = None
    rt._latest_collision_snap_mono = 0.0
    rt._latest_hud_speed_text = '30.0 km/s'
    rt._latest_enhanced_solution = None
    rt._latest_raw_compass_snap = _compass_ahead()
    rt._last_sc_impact_mono = -1e9
    rt._last_fsd_jump_arrival_mono = -1e9
    rt._escape_align_active = False
    rt._escape_align_is_jump = False
    rt._star_blocks_forward_path = False
    rt._last_beacon_mode_decision = None
    rt._latest_heat_pct = heat_pct
    rt._latest_heat_pct_mono = time.monotonic()
    rt._awaiting_cockpit_location = False
    rt._docking_computer_active = False
    rt._cached_combat_context_active = False
    rt._ship_computer_samples = queue.SimpleQueue()
    rt._cached_enhanced_ctx = {
        'in_game': True,
        'docked': False,
        'landed': False,
        'supercruise': supercruise,
        'glide': False,
        'overheating': False,
        'scooping': False,
        'interdicted': False,
        'docking_computer': False,
        'supercruise_assist': False,
        'fsd_charging': False,
        'fsd_jump': False,
        'has_lat_long': False,
        'gui_focus': 0,
        'dash_open': False,
        'is_fg': True,
        'body_name': None,
        'system_name': 'LHS 1375',
        'dest_name': 'Alpha Centauri',
        'near_planet': False,
        'approach_bid': None,
        'approach_bname': None,
        'landing_approach': False,
        'orbital_monitor_active': False,
        'altitude_m': None,
    }
    rt._latest_ship_state_snapshot = lambda: SimpleNamespace(
        physics=None,
        nav_target=ShipNavTargetView(
            locked_target_id=7,
            target_type_name='star_system',
            target_name='Alpha Centauri',
            body_address=111222333,
            distance_m=4.0e16,
        ),
        best_speed_m_s=30_000.0,
    )
    rt._recent_destination_name = lambda: rt._cached_enhanced_ctx.get('dest_name')
    rt._is_in_game_cockpit = lambda: True
    rt._is_game_foreground = lambda: bool(rt._cached_enhanced_ctx.get('is_fg', True))
    rt._wake_provider = lambda: None

    state_map = {
        'flight.supercruise': supercruise,
        'flight.glide_mode': False,
        'flight.supercruise_assist': False,
        'flight.fsd_charging': False,
        'flight.fsd_jump': False,
        'flight.scooping_fuel': False,
        'flight.has_lat_long': False,
        'warning.overheating': False,
        'vehicle.docked': False,
        'vehicle.landed': False,
        'context.vehicle': 'ship',
        'navigation.gui_focus': 0,
        'controls.cargo_scoop': False,
        'location.body': None,
        'location.system': 'LHS 1375',
        'position.altitude': None,
        'status.flags': (1 << 24) if supercruise else 0,
    }
    rt._read_valid_state = lambda sid: state_map.get(sid)
    rt._state_map = state_map

    snd = _DummySoundscape()
    bc = _DummyBeacon(enabled=beacon_enabled)
    al = _DummyAlign()
    prox = _DummyProximityBeacon()
    rt.collider_soundscape = snd
    rt.spatial_beacon = bc
    rt.compass_align = al
    rt.proximity_beacon = prox
    return rt, snd, bc, al, prox, delivered, recorded


class CelestialSafetyRuntimeTests(unittest.TestCase):
    def test_orbital_and_glide_planetary_monitor_sole_ownership_suppresses_conflicting_audio(self) -> None:
        planet = _sphere(0.0, 0.0, 1.8, 0.55, is_hazard=False, body_class='planet')
        rad = RadarSnapshot(visible=True, spheres=(planet,))
        rt, snd, _bc, _al, prox, _delivered, _rec = _make_runtime_worker(rad_snap=rad, supercruise=True)
        rt._cached_enhanced_ctx.update({
            'body_name': 'LFT 65 1 a',
            'dest_name': 'Toro Extraction Exchange',
            'has_lat_long': True,
            'near_planet': True,
            'approach_bid': 4,
            'approach_bname': 'LFT 65 1 a',
            'orbital_monitor_active': True,
            'altitude_m': 45_000.0,
        })
        rt._state_map.update({
            'location.body': 'LFT 65 1 a',
            'flight.has_lat_long': True,
            'position.altitude': 45_000.0,
            'status.flags': (1 << 24) | (1 << 21),
        })
        rt._latest_ship_state_snapshot = lambda: SimpleNamespace(
            physics=None,
            nav_target=ShipNavTargetView(
                locked_target_id=19,
                target_type_code=33,
                target_type_name='settlement',
                target_name='Toro Extraction Exchange',
                body_address=(4 << 55) | 111222333,
                compass_mode=8,
                distance_m=60_000.0,
            ),
            best_speed_m_s=1500.0,
        )

        # In ORBITAL_CRUISE on intended planet, PlanteraryFlightMonitor owns presentation.
        sol = rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=True)
        self.assertIsNotNone(sol)
        self.assertFalse(sol.detour_active)
        self.assertEqual(sol.colliders, ())
        self.assertTrue(snd.colliders and snd.colliders[-1][0] == ())
        self.assertTrue(rt._latest_safety_decision.planetary_monitor_owns_presentation)

        # monitors_tactical.apply_radar_safety_decision must NOT emit proximity audio/speech.
        apply_radar_safety_decision(
            rt,
            rad,
            sol,
            allow_audio=True,
            allow_speech=True,
            supercruise_now=True,
            docked_now=False,
            near_planet_now=True,
            landing_approach_now=True,
            overheating_now=False,
            scooping_now=False,
            impact_now=False,
        )
        self.assertEqual(prox.updated, [])
        if prox.evasion_calls:
            # Must pass inactive/silenced evasion state while PlanetaryFlightMonitor owns presentation.
            self.assertFalse(bool(prox.evasion_calls[-1][1].get('active', False)))

        # GLIDE_AND_SURFACE: monitors_flight._poll_ship_computer_monitor suppresses conflicting prox audio.
        rt._cached_enhanced_ctx['glide'] = True
        rt._state_map['flight.supercruise'] = False
        rt._state_map['flight.glide_mode'] = True
        rt._latest_safety_decision = SafetyDecision(
            tier=SafetyTier.CLEAR,
            reason='orbital_planetary_monitor_owned',
            phase=FlightPhase.GLIDE_AND_SURFACE,
            planetary_monitor_owns_presentation=True,
            audio_cue_active=False,
        )
        rt._ship_computer_samples.put(SimpleNamespace(
            generic_message=None,
            proximity_alarm_state=2,
            danger_visible=False,
            flight_alarm_text='',
            alarm_text='',
        ))
        rt._poll_ship_computer_monitor(suppress_speech=False)
        self.assertTrue(prox.proximity_calls and prox.proximity_calls[-1][0] == 0)
        self.assertEqual(prox.updated, [])

    def test_single_celestial_audio_channel_and_silence_gates_ko_en(self) -> None:
        star_ahead = _sphere(-0.3, -0.1, 3.0, 0.45, is_hazard=False, body_class='star')
        planet_flank = _sphere(1.2, 0.0, 1.5, 0.30, is_hazard=False, body_class='planet')
        rad = RadarSnapshot(visible=True, spheres=(star_ahead, planet_flank))

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # Active supercruise keeps at most ONE celestial collider on the soundscape channel.
                rt, snd, _bc, _al, _prox, _deliv, _rec = _make_runtime_worker(rad_snap=rad, supercruise=True)
                sol_active = rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
                celestial = [c for c in sol_active.colliders if c.kind in ('hazard_star', 'planet_body')]
                self.assertEqual(len(celestial), 1)

                # Silence gates (< Tier 3): docked, menu, dashboard_open, unfocused, and SCA.
                gate_cases = (
                    ('docked', {'docked': True, 'supercruise': False}, {'vehicle.docked': True, 'flight.supercruise': False}, False),
                    ('menu_panel', {'gui_focus': 1}, {'navigation.gui_focus': 1}, False),
                    ('dashboard_open', {'dash_open': True}, {}, True),
                    ('unfocused', {'is_fg': False}, {}, False),
                    ('supercruise_sca', {'supercruise_assist': True}, {'flight.supercruise_assist': True}, False),
                )
                for gate_name, patch_ctx, patch_state, dash_open_flag in gate_cases:
                    with self.subTest(gate=gate_name):
                        w, w_snd, _w_bc, _w_al, _w_prox, _d, _r = _make_runtime_worker(rad_snap=rad, supercruise=True)
                        w._cached_enhanced_ctx.update(patch_ctx)
                        w._state_map.update(patch_state)
                        if dash_open_flag:
                            w.dashboard_gate = SimpleNamespace(is_open=True)
                        sol_g = w._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
                        if sol_g is not None:
                            self.assertEqual(
                                [c for c in sol_g.colliders if c.kind in ('hazard_star', 'planet_body')],
                                [],
                            )
                        self.assertTrue(w_snd.colliders and w_snd.colliders[-1][0] == ())

    def test_left_alt_x_celestial_bypass_arm_clear_and_unavailable_feedback_ko_en(self) -> None:
        star_ahead = _sphere(-0.2, 0.0, 2.5, 0.45, is_hazard=False, body_class='star')
        rad_star = RadarSnapshot(visible=True, spheres=(star_ahead,))

        for lang, arm_kw, clr_kw, none_kw in (
            ('ko', '천체 안전 우회 일시 해제 켜짐', '천체 안전 우회 일시 해제 꺼짐', '천체 우회 일시 해제를 사용할 수 없습니다'),
            ('en', 'Celestial safety bypass armed', 'Celestial safety bypass cleared', 'Celestial safety bypass is unavailable right now'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                rt, snd, _bc, _al, _prox, delivered, recorded = _make_runtime_worker(
                    rad_snap=rad_star, supercruise=True, heat_pct=35.0,
                )
                sol_pre = rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
                self.assertTrue(sol_pre.detour_active)

                # First Left Alt + X press arms bypass -> suppresses detour + < Tier 3 audio.
                rt._hotkey_celestial_bypass()
                self.assertIn(arm_kw, delivered[-1].text)
                self.assertEqual(recorded[-1][1], 'celestial_bypass_toggle')
                self.assertTrue(recorded[-1][2]['armed'])

                sol_byp = rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
                self.assertFalse(sol_byp.detour_active)
                self.assertEqual(sol_byp.colliders, ())
                self.assertTrue(snd.colliders and snd.colliders[-1][0] == ())

                # Tier 3 overheating overrides bypass and preserves emergency audio + alert speech.
                rt._cached_enhanced_ctx['overheating'] = True
                rt._state_map['warning.overheating'] = True
                rt._latest_heat_pct = 88.0
                sol_emg = rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=True)
                self.assertEqual(sol_emg.safety_tier, SafetyTier.EMERGENCY)
                self.assertTrue(sol_emg.colliders)
                rt._cached_enhanced_ctx['overheating'] = False
                rt._state_map['warning.overheating'] = False
                rt._latest_heat_pct = 35.0

                # Second Left Alt + X press clears bypass and re-enables safety detour.
                rt._hotkey_celestial_bypass()
                self.assertIn(clr_kw, delivered[-1].text)
                self.assertFalse(recorded[-1][2]['armed'])
                sol_re = rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
                self.assertTrue(sol_re.detour_active)

                # With no active threat/target while docked, Left Alt + X announces unavailable cleanly.
                rt_empty, _s2, _b2, _a2, _p2, deliv2, rec2 = _make_runtime_worker(rad_snap=None, supercruise=False)
                rt_empty._cached_enhanced_ctx.update({'docked': True, 'dest_name': None})
                rt_empty._state_map.update({'vehicle.docked': True, 'flight.supercruise': False})
                rt_empty._latest_raw_compass_snap = None
                rt_empty._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None, nav_target=None, best_speed_m_s=30_000.0,
                )
                rt_empty._hotkey_celestial_bypass()
                self.assertIn(none_kw, deliv2[-1].text)
                self.assertFalse(rec2[-1][2]['armed'])

                # Out-of-game hotkey guard blocks Left Alt + X cleanly.
                rt_empty._has_explicit_out_of_game_evidence = lambda: True
                prev_cnt = len(deliv2)
                rt_empty._hotkey_celestial_bypass()
                self.assertEqual(len(deliv2), prev_cnt)

    def test_lifecycle_drain_pending_settings_propagates_all_4_axes(self) -> None:
        rt, snd, _bc, _al, prox, _deliv, _rec = _make_runtime_worker()
        pja = PostJumpAvoidanceAssist(key_sender=lambda *_a: True)
        pja._ensure_thread_locked = lambda: None
        rt.post_jump_avoidance = pja
        rt.proximity_beacon = ProximityAudioBeacon()
        rt.proximity_beacon.set_enabled = lambda v: setattr(rt.proximity_beacon, '_mock_enabled', v)

        new_settings = LauncherSettings(
            language='en',
            verbosity='verbose',
            celestial_guard_mode='alert_only',
            post_jump_behavior='dethrottle_and_turn',
            beacon_detour_policy='emergency_only',
            celestial_audio_mode='emergency_only',
        )
        rt._pending_settings_ops.put(('settings', new_settings))
        rt._drain_pending_settings()

        self.assertEqual(rt._celestial_guard_mode, 'alert_only')
        self.assertEqual(rt._beacon_detour_policy, 'emergency_only')
        self.assertEqual(rt._celestial_audio_mode, 'emergency_only')
        self.assertTrue(rt._proximity_audio_enabled)
        self.assertEqual(rt._post_jump_behavior, 'dethrottle_and_turn')
        self.assertTrue(rt._post_jump_avoidance_enabled)
        self.assertFalse(rt._seamless_post_jump_beacon)
        self.assertEqual(pja.behavior, 'dethrottle_and_turn')
        self.assertFalse(pja._seamless_dethrottle_only)
        self.assertEqual(rt.proximity_beacon._celestial_audio_mode, 'emergency_only')
        self.assertFalse(rt.controller._ship_feedback.seamless_post_jump_beacon)
        self.assertTrue(snd.enabled)

        # Setting celestial_audio_mode='off' and post_jump_behavior='off' disables both cleanly.
        off_settings = LauncherSettings(
            celestial_guard_mode='off',
            post_jump_behavior='off',
            beacon_detour_policy='never',
            celestial_audio_mode='off',
        )
        rt._pending_settings_ops.put(('settings', off_settings))
        rt._drain_pending_settings()

        self.assertEqual(rt._celestial_guard_mode, 'off')
        self.assertEqual(rt._post_jump_behavior, 'off')
        self.assertFalse(rt._post_jump_avoidance_enabled)
        self.assertEqual(rt._beacon_detour_policy, 'never')
        self.assertEqual(rt._celestial_audio_mode, 'off')
        self.assertFalse(rt._proximity_audio_enabled)
        self.assertFalse(snd.enabled)
        self.assertEqual(pja.behavior, 'off')

    def test_dashboard_sync_and_poll_loop_fsd_jump_transient_flags_zero_debounce(self) -> None:
        import tempfile
        from unittest.mock import Mock, patch
        from elite_access.runtime.worker import ProductWorker
        from elite_access.ui import UIProvider

        clk_s = [100.0]

        def _clock_ns() -> int:
            return int(clk_s[0] * 1_000_000_000)

        with tempfile.TemporaryDirectory() as td:
            w = ProductWorker({
                'mode': 'product', 'session_id': 'sess-w3a-pja-debounce', 'project': td,
                'auto_launch': False,
            })
            try:
                pja = PostJumpAvoidanceAssist(
                    key_sender=lambda *_a: True,
                    clock_ns=_clock_ns,
                )
                pja._ensure_thread_locked = lambda: None
                pja.set_behavior('dethrottle_only')
                w.post_jump_avoidance = pja
                w.state['game'] = {'pid': 101}
                w.engine = SimpleNamespace(
                    session_active=True,
                    _official_stream_ended=False,
                    _flags=0,
                    _status={'Flags': 0},
                    read_state=lambda _id: SimpleNamespace(status='missing', value=None),
                    make_message=lambda text, prio, key, scope='status': SimpleNamespace(
                        text=text, priority=prio, key=key, scope=scope, made_at=time.monotonic(),
                    ),
                )
                w.controller = SimpleNamespace(verbosity='normal')
                w.dashboard_gate = SimpleNamespace(is_open=False, configure=lambda **_kw: None)
                w.provider = Mock(spec=UIProvider)
                w.provider.in_text_input.return_value = False
                w.provider._compass_streaming = False
                w.provider.latest_compass_snapshot.return_value = None
                # Native supercruise exit triggers arrival while engine Status briefly reports Flags=0x0.
                w.provider.latest_native_status_dict.return_value = ({'Flags': (1 << 4) | (1 << 24)}, 2_000)
                w._in_game = False
                w._is_in_game_cockpit = lambda: False
                w._provider_frontend_blocked = lambda: False
                w._activate_seamless_beacon = lambda: True
                w._fresh_heat_pct = lambda: None
                w._hyperspace_jump_in_progress = True
                w._hyperspace_tunnel_observed = True
                w._pja_last_journal_fsd_jump_mono = time.monotonic()
                w._pending_fsd_jump_arrival = ('K', 'Sidewinder')
                w.deliver = lambda _msgs: None
                w.record = lambda *_a, **_kw: None

                with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=101):
                    w._sync_dashboard_context()
                    self.assertTrue(pja.active)

                    # Transient Status Flags == 0x0 right at arrival (0.0s) must NOT abort.
                    w.provider.latest_native_status_dict.return_value = ({'Flags': 0}, 3_000)
                    w._sync_dashboard_context()
                    self.assertTrue(pja.active)

                    # Holding < 0.8s (0.4s) still keeps PJA active.
                    clk_s[0] += 0.4
                    w._sync_dashboard_context()
                    self.assertTrue(pja.active)

                    # Sustained >= 0.8s (total 0.9s) with Flags == 0x0 and not supercruise aborts cleanly.
                    clk_s[0] += 0.5
                    w._sync_dashboard_context()
                    self.assertFalse(pja.active)
                    self.assertIn(pja.status()['last_reason'], ('not_foreground', 'not_supercruise'))
            finally:
                w.stop.set()

    def test_apply_radar_safety_decision_preserves_star_blocks_when_beacon_off(self) -> None:
        star_ahead = _sphere(0.0, 0.0, 2.0, 0.45, is_hazard=True, is_danger_rgba=False, body_class='star')
        rad = RadarSnapshot(visible=True, spheres=(star_ahead,))
        rt, _snd, _bc, _al, prox, _deliv, _rec = _make_runtime_worker(
            rad_snap=rad, beacon_enabled=False, supercruise=True, heat_pct=40.0,
        )
        evaluate_celestial_safety(
            rt,
            ctx=rt._cached_enhanced_ctx,
            ship_snap=rt._latest_ship_state_snapshot(),
            rad_snap=rad,
            raw_cmp=_compass_ahead(),
            beacon_live=False,
            heat_pct=40.0,
        )
        apply_radar_safety_decision(
            rt,
            rad,
            None,
            allow_audio=True,
            allow_speech=False,
            supercruise_now=True,
            docked_now=False,
            near_planet_now=False,
            landing_approach_now=False,
            overheating_now=False,
            scooping_now=False,
            impact_now=False,
        )
        self.assertTrue(rt._star_blocks_forward_path)
        self.assertTrue(prox.evasion_calls and prox.evasion_calls[-1][1].get('active') is False)

    def test_beacon_toggle_off_with_jump_escape_and_hot_star_keeps_align_suspended(self) -> None:
        star_ahead = _sphere(0.0, 0.0, 1.8, 0.45, is_hazard=True, is_danger_rgba=True, body_class='star')
        rad = RadarSnapshot(visible=True, spheres=(star_ahead,))
        rt, _snd, bc, al, _prox, _deliv, _rec = _make_runtime_worker(
            rad_snap=rad, beacon_enabled=True, supercruise=True, heat_pct=85.0,
        )
        bc.toggle = lambda: (setattr(bc, 'enabled', False) or False)
        bc.status = lambda: {'enabled': bc.enabled, 'backend_error': None}
        al.set_enabled = lambda _v: None
        al.status = lambda: {'enabled': False}
        rt._ensure_beacon_and_align = lambda: None
        rt._sync_dashboard_context = lambda: None
        rt._hotkey_out_of_game_blocked = lambda: False
        rt._escape_align_active = True
        rt._escape_align_is_jump = True
        rt._cached_enhanced_ctx['overheating'] = False
        rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)

        al.contexts.clear()
        rt._handle_compass_beacon_toggle()
        self.assertFalse(bc.enabled)
        self.assertTrue(al.contexts and al.contexts[-1].get('suspended') is True)

    def test_gate2_beacon_off_silence_ctrl_alt_non_yield_and_emergency_only_clear_chime(self) -> None:
        from unittest import mock
        from elite_access.input_observation import InputEpochGate

        star_ahead = _sphere(-0.2, 0.0, 2.5, 0.45, is_hazard=False, body_class='star')
        star_behind = _sphere(0.0, 0.0, -3.0, 0.30, is_hazard=False, body_class='star')
        rad_ahead = RadarSnapshot(visible=True, spheres=(star_ahead,))
        rad_behind = RadarSnapshot(visible=True, spheres=(star_behind,))

        # 1. beacon_active=False < Tier 3 silences audio_cue_active, colliders, and ProximityAudioBeacon.
        rt_off, snd_off, _bc_off, _al_off, prox_off, _d, _r = _make_runtime_worker(
            rad_snap=rad_ahead, beacon_enabled=False, supercruise=True, heat_pct=35.0,
        )
        sol_off = rt_off._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
        self.assertFalse(rt_off._latest_safety_decision.audio_cue_active)
        self.assertEqual(sol_off.colliders, ())
        apply_radar_safety_decision(
            rt_off, rad_ahead, sol_off,
            allow_audio=True, allow_speech=False, supercruise_now=True, docked_now=False,
            near_planet_now=False, landing_approach_now=False, overheating_now=False,
            scooping_now=False, impact_now=False,
        )
        self.assertTrue(prox_off.evasion_calls and prox_off.evasion_calls[-1][1].get('active') is False)

        # 2. Holding Left Ctrl / Left Alt must NOT trigger balanced 1.5s manual-steering yield.
        rt_y, _sy, _by, _ay, _py, _dy, _ry = _make_runtime_worker(
            rad_snap=rad_ahead, beacon_enabled=True, supercruise=True, heat_pct=35.0,
        )
        rt_y.bindings = {'confirmed': True, 'actions_by_context': {}}
        rt_y.install = {'executable': 'EliteDangerous64.exe'}
        gate = InputEpochGate('ctx', 1, clock_ns=lambda: 100_000_000)
        gate.bind()
        gate.foreground(True, neutral=True)
        gate.event(0xA2, True)  # Left Ctrl
        gate.event(0xA4, True)  # Left Alt
        rt_y.input_observer = SimpleNamespace(gate=gate)
        fake_sticks = SimpleNamespace(state=lambda: (False, 0))
        with mock.patch('elite_access.runtime.assists.SteeringSticks.from_bindings', return_value=fake_sticks):
            self.assertEqual(rt_y._flight_steering_probe(), (False, 0))
            _s0, d0 = evaluate_celestial_safety(
                rt_y, ctx=rt_y._cached_enhanced_ctx, ship_snap=rt_y._latest_ship_state_snapshot(),
                rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0, now_mono=10.0,
            )
            _s1, d1 = evaluate_celestial_safety(
                rt_y, ctx=rt_y._cached_enhanced_ctx, ship_snap=rt_y._latest_ship_state_snapshot(),
                rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0, now_mono=12.0,
            )
        self.assertTrue(d0.detour_active)
        self.assertTrue(d1.detour_active)
        self.assertNotEqual(d1.reason, 'manual_steering_yield')

        # 3. celestial_audio_mode == 'emergency_only' suppresses play_path_clear_chime().
        rt_eo, snd_eo, _beo, _aeo, _peo, _deo, _reo = _make_runtime_worker(
            rad_snap=rad_ahead, beacon_enabled=True, supercruise=True, heat_pct=35.0,
        )
        rt_eo._celestial_audio_mode = 'emergency_only'
        rt_eo._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
        rt_eo._latest_radar_snap = rad_behind
        rt_eo._latest_radar_snap_mono = time.monotonic()
        sol_clr_eo = rt_eo._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
        self.assertTrue(sol_clr_eo.path_just_cleared)
        self.assertEqual(snd_eo.path_clear_chimes, 0)

        # Control check: 'auto' mode plays path-clear chime on exit.
        rt_au, snd_au, _bau, _aau, _pau, _dau, _rau = _make_runtime_worker(
            rad_snap=rad_ahead, beacon_enabled=True, supercruise=True, heat_pct=35.0,
        )
        rt_au._celestial_audio_mode = 'auto'
        rt_au._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
        rt_au._latest_radar_snap = rad_behind
        rt_au._latest_radar_snap_mono = time.monotonic()
        sol_clr_au = rt_au._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
        self.assertTrue(sol_clr_au.path_just_cleared)
        self.assertEqual(snd_au.path_clear_chimes, 1)

    def test_callback_ticks_preserve_balanced_manual_steering_yield_and_expire_stale_cache(self) -> None:
        from elite_access.runtime.celestial_safety_sync import _detect_manual_steering_toward_threat

        star_ahead = _sphere(-0.2, 0.0, 2.5, 0.45, is_hazard=False, body_class='star')
        rad_ahead = RadarSnapshot(visible=True, spheres=(star_ahead,))
        rt, _snd, _bc, _al, _prox, _d, _r = _make_runtime_worker(
            rad_snap=rad_ahead, beacon_enabled=True, supercruise=True, heat_pct=35.0,
        )
        clk_ns = [1_000_000_000]
        rt.input_observer = SimpleNamespace(gate=SimpleNamespace(clock_ns=lambda: clk_ns[0]))
        rt._flight_steering_probe = lambda: (True, clk_ns[0])

        # Tick 1 (main thread): enter detour (slew_error_deg > 18 deg so manual steering against detour qualifies).
        _s0, d0 = evaluate_celestial_safety(
            rt, ctx=rt._cached_enhanced_ctx, ship_snap=rt._latest_ship_state_snapshot(),
            rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0, now_mono=10.0,
        )
        self.assertTrue(d0.detour_active)

        # Tick 2 (main thread): populate manual steering cache at t=10.2s and start 1.5s hold timer.
        clk_ns[0] += 200_000_000
        _s1, d1 = evaluate_celestial_safety(
            rt, ctx=rt._cached_enhanced_ctx, ship_snap=rt._latest_ship_state_snapshot(),
            rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0, now_mono=10.2,
        )
        self.assertTrue(d1.detour_active)
        self.assertFalse(d1.manual_steering_yielded)

        # Interleaved callback ticks within 0.35s cache window must NOT reset the 1.5s hold timer.
        _s_cb, d_cb = evaluate_celestial_safety(
            rt, ctx=rt._cached_enhanced_ctx, ship_snap=rt._latest_ship_state_snapshot(),
            rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0,
            now_mono=10.45, from_callback=True,
        )
        self.assertTrue(d_cb.detour_active)

        # Refresh main-thread cache at 11.4s + interleaved callback at 11.6s -> then yield completes at 11.8s.
        clk_ns[0] += 1_200_000_000
        evaluate_celestial_safety(
            rt, ctx=rt._cached_enhanced_ctx, ship_snap=rt._latest_ship_state_snapshot(),
            rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0, now_mono=11.4,
        )
        evaluate_celestial_safety(
            rt, ctx=rt._cached_enhanced_ctx, ship_snap=rt._latest_ship_state_snapshot(),
            rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0,
            now_mono=11.6, from_callback=True,
        )
        clk_ns[0] += 400_000_000
        _s_y, d_y = evaluate_celestial_safety(
            rt, ctx=rt._cached_enhanced_ctx, ship_snap=rt._latest_ship_state_snapshot(),
            rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0, now_mono=11.8,
        )
        self.assertTrue(d_y.manual_steering_yielded)
        self.assertFalse(d_y.detour_active)
        self.assertEqual(d_y.reason, 'manual_steering_yield')

        # Stale cache > 0.35s expires cleanly on from_callback=True reads.
        rt._celestial_last_manual_steer_cache = (True, 20.0)
        self.assertTrue(_detect_manual_steering_toward_threat(rt, rad_snap=rad_ahead, from_callback=True, now_mono=20.30))
        self.assertFalse(_detect_manual_steering_toward_threat(rt, rad_snap=rad_ahead, from_callback=True, now_mono=20.40))

    def test_enhanced_lock_serialization_and_nullcontext_fallback(self) -> None:
        from elite_access.runtime.celestial_safety_sync import toggle_celestial_bypass_hotkey

        class _TrackingLock:
            def __init__(self) -> None:
                self.depth = 0
                self.enters = 0
                self.exits = 0

            def __enter__(self):
                self.depth += 1
                self.enters += 1
                return self

            def __exit__(self, *_a):
                self.depth -= 1
                self.exits += 1
                return False

        star_ahead = _sphere(-0.2, 0.0, 2.5, 0.45, is_hazard=False, body_class='star')
        rad_ahead = RadarSnapshot(visible=True, spheres=(star_ahead,))
        rt, _snd, _bc, _al, _prox, _d, _r = _make_runtime_worker(
            rad_snap=rad_ahead, beacon_enabled=True, supercruise=True, heat_pct=35.0,
        )
        trk = _TrackingLock()
        rt._enhanced_lock = trk

        depths_observed: list[int] = []
        orig_evaluate = StarAvoidanceAdvisor.evaluate

        def _spy_eval(adv_self, *args, **kwargs):
            depths_observed.append(trk.depth)
            return orig_evaluate(adv_self, *args, **kwargs)

        rt.star_avoidance.evaluate = lambda *a, **kw: _spy_eval(rt.star_avoidance, *a, **kw)

        _msg, armed, _meta = toggle_celestial_bypass_hotkey(rt)
        self.assertTrue(armed)
        enters_after_toggle = trk.enters
        self.assertGreaterEqual(enters_after_toggle, 1)
        self.assertEqual(trk.depth, 0)
        self.assertEqual(trk.exits, trk.enters)

        apply_radar_safety_decision(
            rt, rad_ahead, None,
            allow_audio=True, allow_speech=False, supercruise_now=True, docked_now=False,
            near_planet_now=False, landing_approach_now=False, overheating_now=False,
            scooping_now=False, impact_now=False,
        )
        self.assertGreater(trk.enters, enters_after_toggle)
        self.assertEqual(trk.depth, 0)
        self.assertEqual(trk.exits, trk.enters)
        self.assertTrue(depths_observed and all(d >= 1 for d in depths_observed))

        # nullcontext fallback when _enhanced_lock is absent.
        rt._enhanced_lock = None
        _msg2, armed2, _meta2 = toggle_celestial_bypass_hotkey(rt)
        self.assertFalse(armed2)
        apply_radar_safety_decision(
            rt, rad_ahead, None,
            allow_audio=True, allow_speech=False, supercruise_now=True, docked_now=False,
            near_planet_now=False, landing_approach_now=False, overheating_now=False,
            scooping_now=False, impact_now=False,
        )

        # Non-reentrant threading.Lock() host does NOT deadlock across toggle/evaluate/_lock_held=True.
        rt._enhanced_lock = threading.Lock()
        _msg3, armed3, _meta3 = toggle_celestial_bypass_hotkey(rt)
        self.assertTrue(armed3)
        sol_nonreentrant = rt._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
        self.assertIsNotNone(sol_nonreentrant)
        with rt._enhanced_lock:
            _s_nr, d_nr = evaluate_celestial_safety(
                rt, ctx=rt._cached_enhanced_ctx, ship_snap=rt._latest_ship_state_snapshot(),
                rad_snap=rad_ahead, raw_cmp=_compass_ahead(), beacon_live=True, heat_pct=35.0,
                _lock_held=True,
            )
            self.assertIsNotNone(d_nr)
        toggle_celestial_bypass_hotkey(rt)

    def test_celestial_guard_mode_off_suppresses_fsd_charge_thermal_warning_in_dashboard_sync(self) -> None:
        import tempfile
        from unittest.mock import Mock, patch
        from elite_access.runtime.worker import ProductWorker
        from elite_access.ui import UIProvider

        star_ahead = _sphere(0.0, 0.0, 2.0, 0.45, is_hazard=True, is_danger_rgba=True, body_class='star')
        rad_hot = RadarSnapshot(visible=True, spheres=(star_ahead,))

        for guard_mode, expect_alert in (('off', False), ('balanced', True)):
            with self.subTest(guard_mode=guard_mode), tempfile.TemporaryDirectory() as td:
                w = ProductWorker({
                    'mode': 'product', 'session_id': f'sess-fsd-warn-{guard_mode}', 'project': td,
                    'auto_launch': False,
                })
                try:
                    w.state['game'] = {'pid': 101}
                    w.engine = SimpleNamespace(
                        session_active=True,
                        _official_stream_ended=False,
                        _flags=(1 << 4) | (1 << 11) | (1 << 16),  # supercruise + scooping + fsd_charging
                        _status={'Flags': (1 << 4) | (1 << 11) | (1 << 16)},
                        read_state=lambda sid: SimpleNamespace(
                            status='current',
                            value={
                                'vehicle.docked': False,
                                'vehicle.landed': False,
                                'flight.supercruise': True,
                                'flight.fsd_charging': True,
                                'flight.fsd_jump': False,
                                'flight.scooping_fuel': True,
                                'warning.overheating': False,
                                'navigation.gui_focus': 0,
                                'context.vehicle': 'ship',
                            }.get(sid),
                        ),
                        make_message=lambda text, prio, key, scope='status': SimpleNamespace(
                            text=text, priority=prio, key=key, scope=scope, made_at=time.monotonic(),
                        ),
                    )
                    w.controller = SimpleNamespace(verbosity='normal')
                    w.dashboard_gate = SimpleNamespace(is_open=False, configure=lambda **_kw: None)
                    w.provider = Mock(spec=UIProvider)
                    w.provider.in_text_input.return_value = False
                    w.provider._compass_streaming = False
                    w.provider.latest_compass_snapshot.return_value = None
                    w.provider.latest_native_status_dict.return_value = (None, 0)
                    w.provider.latest_radar_snapshot.return_value = rad_hot
                    w._in_game = True
                    w._is_in_game_cockpit = lambda: True
                    w._provider_frontend_blocked = lambda: False
                    w._fresh_heat_pct = lambda: 78.0
                    w._celestial_guard_mode = guard_mode
                    w._fsd_charge_started_mono = None
                    delivered: list = []
                    recorded: list = []
                    w.deliver = lambda msgs: delivered.extend(msgs)
                    w.record = lambda src, kind, payload: recorded.append((src, kind, payload))

                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=101):
                        w._sync_dashboard_context()

                    fsd_msgs = [m for m in delivered if str(getattr(m, 'key', '')).startswith('flight:fsd_charge_hot:')]
                    fsd_recs = [r for r in recorded if r[1] == 'star_avoidance_alert']
                    if expect_alert:
                        self.assertTrue(fsd_msgs)
                        self.assertTrue(fsd_recs)
                    else:
                        self.assertEqual(fsd_msgs, [])
                        self.assertEqual(fsd_recs, [])
                finally:
                    w.stop.set()

    def test_sca_autodock_glide_pause_and_orbital_flatten_and_scoop_dedupe_ko_en(self) -> None:
        from elite_access.combat_survival_monitor import CombatSurvivalMonitor
        from elite_access.compass_align_assist import compute_align_pulse
        from elite_access.flight_coaching import ManeuverCoachingMonitor
        from elite_access.flight_monitor import FlightStateMonitor
        from elite_access.runtime.celestial_safety_sync import _resolve_fuel_scoop_rate_active
        from elite_access.runtime.enhanced_beacon_sync import _flatten_compass_horizontal
        from native.hubs.ship_state.bridges.collision import CollisionSpatialSnapshot

        def _cmp_3d(vx: float, vy: float, vz: float) -> CompassSnapshot:
            mag = math.sqrt(vx * vx + vy * vy + vz * vz)
            nx, ny, nz = vx / mag, vy / mag, vz / mag
            az = math.degrees(math.atan2(nx, ny))
            el = math.degrees(math.asin(max(-1.0, min(1.0, nz))))
            off = math.degrees(math.acos(max(-1.0, min(1.0, ny))))
            return CompassSnapshot(
                active=True,
                in_front=(ny >= 0.0),
                prev_dir=1,
                vector=(nx, ny, nz),
                azimuth_deg=az,
                elevation_deg=el,
                off_axis_deg=off,
                aligned=(ny >= 0.0 and off <= 5.5),
                validated=True,
            )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. SCA pause & auto-resume
                rt, _snd, bc, al, _prox, _d, _r = _make_runtime_worker(supercruise=True)
                rt._cached_enhanced_ctx['supercruise_assist'] = True
                rt._state_map['flight.supercruise_assist'] = True
                rt._evaluate_enhanced_beacon(compass_snap=_cmp_3d(0.5, 0.866, 0.0), enqueue_speech=True)
                self.assertIsNone(bc.compasses[-1])
                self.assertIsNone(al.compasses[-1])
                self.assertTrue(al.contexts[-1]['suspended'])
                rt._cached_enhanced_ctx['supercruise_assist'] = False
                rt._state_map['flight.supercruise_assist'] = False
                rt._evaluate_enhanced_beacon(compass_snap=_cmp_3d(0.5, 0.866, 0.0), enqueue_speech=True)
                self.assertIsNotNone(bc.compasses[-1])
                self.assertIsNotNone(al.compasses[-1])
                self.assertFalse(al.contexts[-1]['suspended'])

                # 2. Normal-space Auto-Docking pause
                rt_ad, _snd_ad, bc_ad, al_ad, _prox_ad, _d_ad, _r_ad = _make_runtime_worker(supercruise=False)
                rt_ad._cached_enhanced_ctx['docking_computer'] = True
                rt_ad._docking_computer_active = True
                rt_ad._evaluate_enhanced_beacon(compass_snap=_cmp_3d(0.4, 0.9, 0.0), enqueue_speech=True)
                self.assertIsNone(bc_ad.compasses[-1])
                self.assertIsNone(al_ad.compasses[-1])
                self.assertTrue(al_ad.contexts[-1]['suspended'])

                # 3. Glide keeps spatial beacon & align active (soundscape/col_snap silent, -46 deg pitch guard active)
                rt_gl, snd_gl, bc_gl, al_gl, _prox_gl, _d_gl, _r_gl = _make_runtime_worker(supercruise=False)
                rt_gl._cached_enhanced_ctx['glide'] = True
                rt_gl._cached_enhanced_ctx['near_planet'] = True
                rt_gl._state_map['flight.glide_mode'] = True
                rt_gl._state_map['position.altitude'] = 5000.0
                rt_gl._latest_collision_snap = CollisionSpatialSnapshot(
                    ship_position=(0.0, 0.0, 0.0),
                    ship_right=(1.0, 0.0, 0.0),
                    ship_up=(0.0, 1.0, 0.0),
                    ship_forward=(0.0, 0.0, 1.0),
                    impact_state=1,
                    proximity_state=2,
                    impact_distance_m=120.0,
                    impact_local_ruf=(0.0, 0.0, 120.0),
                    escape_local_ruf=(0.0, 1.0, 0.0),
                    escape_direction_code='up',
                )
                rt_gl._latest_collision_snap_mono = time.monotonic()
                sol_gl = rt_gl._evaluate_enhanced_beacon(compass_snap=_cmp_3d(0.5, 0.707, -0.5), enqueue_speech=True)
                self.assertIsNotNone(sol_gl)
                self.assertFalse(sol_gl.detour_active)
                self.assertEqual(snd_gl.colliders[-1][0], ())
                self.assertIsNotNone(bc_gl.compasses[-1])
                self.assertIsNotNone(al_gl.compasses[-1])
                self.assertFalse(al_gl.contexts[-1]['suspended'])
                self.assertTrue(al_gl.contexts[-1]['glide_mode'])

                # Glide -46 deg pitch-down guard & ManeuverCoachingMonitor suppression
                pulse_down = compute_align_pulse(
                    _cmp_3d(0.0, 0.707, -0.707),
                    orbital_active=True,
                    orbital_pitch_deg=-47.0,
                    supercruise=False,
                    glide_mode=True,
                )
                self.assertIsNone(pulse_down)
                coach = ManeuverCoachingMonitor()
                self.assertEqual(
                    coach.evaluate(
                        _cmp_3d(0.95, 0.3, 0.0),
                        speed_ms=2500.0,
                        throttle_ratio=1.0,
                        prox_active=True,
                        waypoint_active=True,
                        supercruise=False,
                        docked=False,
                        glide_mode=True,
                        now_mono=10.0,
                    ),
                    [],
                )

                # 4. Orbital Cruise hold-level horizontal flattening + restoration in glide window
                rt_orb, _snd_o, bc_o, _al_o, _prox_o, _d_o, _r_o = _make_runtime_worker(supercruise=True)
                rt_orb._cached_enhanced_ctx['near_planet'] = True
                rt_orb._state_map['position.altitude'] = 50000.0
                rt_orb._orbital_monitor_active = True
                rt_orb._orbital_hud_live = True
                rt_orb._orbital_hold_level = True
                pitched_cmp = _cmp_3d(0.5, 0.707, -0.5)
                reset_calls = []
                orig_reset = rt_orb.turn_countdown.reset
                rt_orb.turn_countdown.reset = lambda: (reset_calls.append(1), orig_reset())[1]
                update_cmps = []
                orig_upd = rt_orb.turn_countdown.update
                rt_orb.turn_countdown.update = lambda snap, **kw: (update_cmps.append(snap), orig_upd(snap, **kw))[1]
                rt_orb._evaluate_enhanced_beacon(compass_snap=pitched_cmp, enqueue_speech=True)
                flat_sent = bc_o.compasses[-1]
                self.assertIsNotNone(flat_sent)
                self.assertEqual(flat_sent.elevation_deg, 0.0)
                self.assertEqual(flat_sent.vector[2], 0.0)
                self.assertEqual(len(reset_calls), 0)
                self.assertEqual(len(update_cmps), 1)
                self.assertEqual(update_cmps[-1].elevation_deg, 0.0)

                # Glide window (_orbital_hold_level=False): full 3D restored
                rt_orb._orbital_hold_level = False
                rt_orb._evaluate_enhanced_beacon(compass_snap=pitched_cmp, enqueue_speech=True)
                restored = bc_o.compasses[-1]
                self.assertIsNotNone(restored)
                self.assertLess(restored.elevation_deg, -10.0)

                # ORBITAL_CRUISE with target_obscured=True flattens sb, ca, and turn_countdown even when hold_level=False
                rt_obs, _snd_obs, bc_obs, al_obs, _prox_obs, _d_obs, _r_obs = _make_runtime_worker(supercruise=True)
                rt_obs._cached_enhanced_ctx['near_planet'] = True
                rt_obs._state_map['position.altitude'] = 50000.0
                rt_obs._orbital_monitor_active = True
                rt_obs._orbital_hud_live = True
                rt_obs._orbital_hold_level = False
                rt_obs._celestial_guard_mode = 'alert_only'
                rt_obs.star_avoidance.arm_target_obscured()
                obs_cd_cmps = []
                orig_obs_upd = rt_obs.turn_countdown.update
                rt_obs.turn_countdown.update = lambda snap, **kw: (obs_cd_cmps.append(snap), orig_obs_upd(snap, **kw))[1]
                rt_obs._evaluate_enhanced_beacon(compass_snap=pitched_cmp, enqueue_speech=True)
                self.assertEqual(bc_obs.compasses[-1].elevation_deg, 0.0)
                self.assertEqual(al_obs.compasses[-1].elevation_deg, 0.0)
                self.assertEqual(len(obs_cd_cmps), 1)
                self.assertEqual(obs_cd_cmps[-1].elevation_deg, 0.0)

                # Pure helper edge case: vertical vector -> safe forward unit vector
                vert = _flatten_compass_horizontal(_cmp_3d(0.0, 0.0, -1.0))
                self.assertEqual(vert.vector, (0.0, 1.0, 0.0))
                self.assertEqual(vert.elevation_deg, 0.0)

                # 5. Legacy scoop heat dedupe vs off mode
                hud = SimpleNamespace(
                    heat_text='82%',
                    target_name=None,
                    target_distance=None,
                    cruise_alignment=None,
                    speed_text='0.50c',
                    throttle_ratio=0.5,
                    throttle_desired=0.5,
                )
                fm_sup = FlightStateMonitor()
                fm_sup.update(
                    hud, supercruise=True, docked=False, scooping_fuel=True, fuel_ratio=0.90,
                    suppress_scoop_heat_alerts=True, now_mono=1.0,
                )
                alerts_sup = fm_sup.update(
                    hud, supercruise=True, docked=False, scooping_fuel=True, fuel_ratio=1.0,
                    suppress_scoop_heat_alerts=True, now_mono=2.0,
                )
                keys_sup = {k for _t, _p, k in alerts_sup}
                self.assertNotIn('flight:scoop_heat_danger', keys_sup)
                self.assertNotIn('flight:scoop_heat_caution', keys_sup)
                self.assertIn('flight:fuel_scoop_100', keys_sup)

                fm_leg = FlightStateMonitor()
                alerts_leg = fm_leg.update(
                    hud, supercruise=True, docked=False, scooping_fuel=True, fuel_ratio=0.90,
                    suppress_scoop_heat_alerts=False, now_mono=1.0,
                )
                keys_leg = {k for _t, _p, k in alerts_leg}
                self.assertIn('flight:scoop_heat_danger', keys_leg)

        # 6. Post-glide normal space allows proximity audio even if planetary_monitor_owns_presentation is True
        from unittest.mock import patch
        rt_pg, _snd_pg, _bc_pg, _al_pg, prox_pg, _d_pg, _r_pg = _make_runtime_worker(supercruise=False)
        rt_pg.proximity_beacon = prox_pg
        rt_pg._latest_safety_decision = SafetyDecision(
            tier=SafetyTier.CLEAR,
            phase=FlightPhase.GLIDE_AND_SURFACE,
            planetary_monitor_owns_presentation=True,
        )
        rt_pg._is_game_foreground = lambda: True
        rt_pg._read_valid_state = lambda sid: {
            'context.vehicle': 'ship',
            'vehicle.docked': False,
            'flight.supercruise': False,
            'flight.glide_mode': False,
            'navigation.gui_focus': 0,
            'controls.cargo_scoop': False,
        }.get(sid)
        rt_pg._ship_computer_samples.put(SimpleNamespace(
            proximity_alarm_state=2,
            danger_visible=False,
            flight_alarm_text='',
            alarm_text='',
            generic_message='',
        ))
        with patch.object(rt_pg, '_sync_dashboard_context', return_value=None):
            rt_pg._poll_ship_computer_monitor()
        self.assertTrue(any(lvl == 2 and kw.get('suppressed') is False for lvl, kw in prox_pg.proximity_calls))

        # 7. _resolve_fuel_scoop_rate_active + CombatSurvivalMonitor immediate 0.00/s tracking & heat dedupe
        cs_mon = CombatSurvivalMonitor()
        snap_active = SimpleNamespace(
            fuel_scoop_active=True,
            fuel_scoop_heat_value=0.82,
            fuel_scoop_heat_text='82%',
            fuel_scoop_rate_text='2.07/s',
            fuel_scoop_pace=0.8,
            interdiction_active=False,
            notifications=(),
            hyperspace_info=None,
        )
        cs_alerts_sup = cs_mon.update(
            survival_snap=snap_active, supercruise=True, docked=False,
            suppress_scoop_heat_alerts=True, now_mono=10.0,
        )
        cs_keys_sup = {k for _t, _p, k in cs_alerts_sup}
        self.assertNotIn('survival:scoop_heat_critical', cs_keys_sup)
        self.assertNotIn('survival:scoop_heat_caution', cs_keys_sup)
        self.assertIn('survival:scoop_rate', cs_keys_sup)
        self.assertIs(_resolve_fuel_scoop_rate_active(SimpleNamespace(combat_survival_monitor=cs_mon), scooping=True), True)

        # Within 4s speech cooldown: _latest_scoop_rate_num updates immediately to 0.0 even without re-announcing!
        snap_zero = SimpleNamespace(
            fuel_scoop_active=True,
            fuel_scoop_heat_value=0.53,
            fuel_scoop_heat_text='53%',
            fuel_scoop_rate_text='0.00/s',
            fuel_scoop_pace=0.0,
            interdiction_active=False,
            notifications=(),
            hyperspace_info=None,
        )
        cs_mon.update(
            survival_snap=snap_zero, supercruise=True, docked=False,
            suppress_scoop_heat_alerts=True, now_mono=10.5,
        )
        self.assertEqual(cs_mon._latest_scoop_rate_num, 0.0)
        self.assertIs(_resolve_fuel_scoop_rate_active(SimpleNamespace(combat_survival_monitor=cs_mon), scooping=True), False)
        self.assertIsNone(_resolve_fuel_scoop_rate_active(SimpleNamespace(combat_survival_monitor=cs_mon), scooping=False))

        # Legacy mode (suppress_scoop_heat_alerts=False) keeps scoop heat critical active.
        cs_leg = CombatSurvivalMonitor()
        cs_alerts_leg = cs_leg.update(
            survival_snap=snap_active, supercruise=True, docked=False,
            suppress_scoop_heat_alerts=False, now_mono=10.0,
        )
        self.assertIn('survival:scoop_heat_critical', {k for _t, _p, k in cs_alerts_leg})

        w_rate = SimpleNamespace(combat_survival_monitor=SimpleNamespace(_scoop_active=True, _scoop_last_rate_num=0.0))
        self.assertIs(_resolve_fuel_scoop_rate_active(w_rate, scooping=True), False)
        w_rate.combat_survival_monitor._scoop_last_rate_num = 2.07
        self.assertIs(_resolve_fuel_scoop_rate_active(w_rate, scooping=True), True)
        w_rate.combat_survival_monitor._scoop_active = False
        self.assertIsNone(_resolve_fuel_scoop_rate_active(w_rate, scooping=True))

    def test_orbital_dive_countdown_flattens_vertical_and_attitude_poll_chimes_ko_en(self) -> None:
        from unittest.mock import Mock

        def _cmp_3d(vx: float, vy: float, vz: float) -> CompassSnapshot:
            mag = math.sqrt(vx * vx + vy * vy + vz * vz)
            nx, ny, nz = vx / mag, vy / mag, vz / mag
            az = math.degrees(math.atan2(nx, ny))
            el = math.degrees(math.asin(max(-1.0, min(1.0, nz))))
            off = math.degrees(math.acos(max(-1.0, min(1.0, ny))))
            return CompassSnapshot(
                active=True,
                in_front=(ny >= 0.0),
                prev_dir=1,
                vector=(nx, ny, nz),
                azimuth_deg=az,
                elevation_deg=el,
                off_axis_deg=off,
                aligned=(ny >= 0.0 and off <= 5.5),
                validated=True,
            )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. In ORBITAL_CRUISE dive corridor (_orbital_hold_level=False, not obscured):
                #    spatial_beacon gets full 3D pitch vector; turn_countdown gets horizontally flattened vector.
                rt, _snd, bc, _al, _prox, _d, _r = _make_runtime_worker(supercruise=True)
                rt._cached_enhanced_ctx['near_planet'] = True
                rt._state_map['position.altitude'] = 54_000.0
                rt._orbital_monitor_active = True
                rt._orbital_hud_live = True
                rt._orbital_hold_level = False

                seen_cd_snaps: list[CompassSnapshot] = []
                orig_upd = rt.turn_countdown.update
                rt.turn_countdown.update = lambda snap, **kw: (seen_cd_snaps.append(snap), orig_upd(snap, **kw))[1]

                # Seed centered vertically pitched dive target (az~2 deg, el~-35 deg)
                centered_dive = _cmp_3d(0.03, 0.819, -0.573)
                rt._evaluate_enhanced_beacon(compass_snap=centered_dive, enqueue_speech=True)
                self.assertLess(bc.compasses[-1].elevation_deg, -25.0)
                self.assertEqual(seen_cd_snaps[-1].elevation_deg, 0.0)
                self.assertEqual(seen_cd_snaps[-1].vector[2], 0.0)

                # Even as vertical pitch sweeps to -5 deg, laterally centered target emits ZERO countdown speech.
                mid_dive = _cmp_3d(0.03, 0.99, -0.09)
                rt._evaluate_enhanced_beacon(compass_snap=mid_dive, enqueue_speech=True)
                queued_cues = []
                while not rt._enhanced_speech_queue.empty():
                    queued_cues.append(rt._enhanced_speech_queue.get_nowait())
                self.assertFalse(any(str(k).startswith('beacon:countdown:') for _t, _p, k in queued_cues))

                # Significant lateral drift (az~35 deg, el~-35 deg) still produces lateral countdown.
                rt_lat, _snd_l, bc_l, _al_l, _prox_l, _d_l, _r_l = _make_runtime_worker(supercruise=True)
                rt_lat._cached_enhanced_ctx['near_planet'] = True
                rt_lat._state_map['position.altitude'] = 54_000.0
                rt_lat._orbital_monitor_active = True
                rt_lat._orbital_hud_live = True
                rt_lat._orbital_hold_level = False
                rt_lat.turn_countdown.update(
                    _cmp_3d(0.70, 0.50, 0.0), now_mono=0.0,
                )
                orig_lat_upd = rt_lat.turn_countdown.update
                lat_cues = []
                rt_lat.turn_countdown.update = lambda snap, **kw: (
                    (res := orig_lat_upd(snap, **kw, now_mono=1.0)),
                    lat_cues.append(res) if res is not None else None,
                    res,
                )[2]
                rt_lat._evaluate_enhanced_beacon(compass_snap=_cmp_3d(0.47, 0.67, -0.57), enqueue_speech=True)
                self.assertTrue(any('beacon:countdown:' in str(c[2]) for c in lat_cues))
                self.assertLess(bc_l.compasses[-1].elevation_deg, -25.0)

                # 2. _poll_attitude_monitor with planet:glide_window strips attitude:*, calls note_manual_read, plays chime.
                rt_att, _snd_a, _bc_a, _al_a, _prox_a, delivered_a, _r_a = _make_runtime_worker(supercruise=True)
                rt_att._orbital_samples = queue.SimpleQueue()
                rt_att._orbital_samples.put(SimpleNamespace(active=True, pitch_deg=-5.0, roll_deg=0.0))
                rt_att._orbital_monitor_active = True
                rt_att._orbital_hud_live = True
                rt_att._orbital_hold_level = True
                rt_att._state_map['position.altitude'] = 54_000.0
                rt_att._state_map['location.body'] = 'EQ Pegasi B 2'
                rt_att._state_map['flight.mass_locked'] = False
                rt_att._state_map['controls.landing_gear'] = False
                rt_att._horizon_error_announced = False
                rt_att.bindings = None
                rt_att.attitude_monitor = SimpleNamespace(
                    update=lambda *_a, **_kw: [('기수 수평 아래 5도', 45, 'attitude:step')],
                )
                rt_att.planetary_monitor = SimpleNamespace(
                    update=lambda *_a, **_kw: SimpleNamespace(
                        alerts=[('지금 하강 시작! 목표 100킬로미터, 피치 아래 33도로 내려가세요', 100, 'planet:glide_window')],
                        terrain_ready_chime=False,
                        hold_level=False,
                    ),
                )
                rt_att.turn_countdown = Mock()
                rt_att.flight_alert_audio = Mock()
                rt_att._poll_attitude_monitor()
                deliv_keys = [str(getattr(m, 'key', '')) for m in delivered_a]
                self.assertTrue(any(k.startswith('planet:glide_window:') for k in deliv_keys))
                self.assertFalse(any(k.startswith('attitude:') for k in deliv_keys))
                rt_att.turn_countdown.note_manual_read.assert_called_once()
                rt_att.flight_alert_audio.play_cue.assert_called_once_with('sc_decel_seven', allowed=True)

                # 3. _poll_attitude_monitor with planet:drp_overspeed plays sc_decel_overspeed chime.
                rt_att._orbital_samples.put(SimpleNamespace(active=True, pitch_deg=-35.0, roll_deg=0.0))
                rt_att.planetary_monitor = SimpleNamespace(
                    update=lambda *_a, **_kw: SimpleNamespace(
                        alerts=[('하강 과속, 스로틀을 줄이세요', 80, 'planet:drp_overspeed')],
                        terrain_ready_chime=False,
                        hold_level=False,
                    ),
                )
                rt_att.flight_alert_audio.reset_mock()
                rt_att._poll_attitude_monitor()
                rt_att.flight_alert_audio.play_cue.assert_called_once_with('sc_decel_overspeed', allowed=True)

    def test_flatten_compass_preserves_upward_guards_nadir_pole_and_high_altitude_ko_en(self) -> None:
        from elite_access.runtime.enhanced_beacon_sync import _flatten_compass_horizontal

        def _cmp_3d(vx: float, vy: float, vz: float) -> CompassSnapshot:
            mag = math.sqrt(vx * vx + vy * vy + vz * vz)
            nx, ny, nz = vx / mag, vy / mag, vz / mag
            az = math.degrees(math.atan2(nx, ny))
            el = math.degrees(math.asin(max(-1.0, min(1.0, nz))))
            off = math.degrees(math.acos(max(-1.0, min(1.0, ny))))
            return CompassSnapshot(
                active=True,
                in_front=(ny >= 0.0),
                prev_dir=1,
                vector=(nx, ny, nz),
                azimuth_deg=az,
                elevation_deg=el,
                off_axis_deg=off,
                aligned=(ny >= 0.0 and off <= 5.5),
                validated=True,
            )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Whitson Plant zenith pole (el=+89.91 deg, tiny vx=-0.0016): MUST stay untouched 3D!
                zenith = _cmp_3d(-0.0016, 0.0, 1.0)
                out_z = _flatten_compass_horizontal(zenith)
                self.assertIs(out_z, zenith)
                self.assertGreater(out_z.elevation_deg, 85.0)

                # 2. Downward nadir pole (el=-87.1 deg, horiz < 0.25): stabilizes straight ahead (no 90/160 deg jump).
                nadir = _cmp_3d(-0.05, 0.01, -0.9987)
                out_n = _flatten_compass_horizontal(nadir)
                self.assertEqual(out_n.vector, (0.0, 1.0, 0.0))
                self.assertEqual(out_n.azimuth_deg, 0.0)
                self.assertEqual(out_n.elevation_deg, 0.0)
                self.assertTrue(out_n.in_front)
                self.assertTrue(out_n.aligned)

                # 3. High-altitude (750 km) ORBITAL_CRUISE must NOT flatten downward vectors even with hold_level/obscured.
                rt_hi, _snd_h, bc_h, al_h, _prox_h, _d_h, _r_h = _make_runtime_worker(supercruise=True)
                rt_hi._cached_enhanced_ctx['near_planet'] = True
                rt_hi._cached_enhanced_ctx['altitude_m'] = 750_000.0
                rt_hi._state_map['position.altitude'] = 750_000.0
                rt_hi._orbital_monitor_active = True
                rt_hi._orbital_hud_live = True
                rt_hi._orbital_hold_level = True
                rt_hi._celestial_guard_mode = 'alert_only'
                rt_hi.star_avoidance.arm_target_obscured()

                down_cmp = _cmp_3d(0.5, 0.707, -0.5)
                rt_hi._evaluate_enhanced_beacon(compass_snap=down_cmp, enqueue_speech=True)
                self.assertLess(bc_h.compasses[-1].elevation_deg, -25.0)
                self.assertLess(al_h.compasses[-1].elevation_deg, -25.0)

                # 4. _snapshot_enhanced_context caches altitude_m & planet_radius_m so main-thread and
                #    from_callback=True agree at 255 km on EQ Pegasi B 2 (R=1,314.7 km -> 0.28*R=368 km).
                rt_cb, _snd_cb, bc_cb, _al_cb, _prox_cb, _d_cb, _r_cb = _make_runtime_worker(supercruise=True)
                rt_cb._state_map['position.altitude'] = 255_000.0
                rt_cb._state_map['position.planet_radius'] = 1_314_723.0
                rt_cb._orbital_monitor_active = True
                rt_cb._orbital_hud_live = True
                rt_cb._orbital_hold_level = True
                ctx_snap = rt_cb._snapshot_enhanced_context(from_callback=False)
                self.assertEqual(ctx_snap['altitude_m'], 255_000.0)
                self.assertEqual(ctx_snap['planet_radius_m'], 1_314_723.0)

                # Both main-thread and callback tick flatten identically (no 60-deg oscillation!)
                rt_cb._evaluate_enhanced_beacon(compass_snap=down_cmp, enqueue_speech=True, from_callback=False)
                main_el = bc_cb.compasses[-1].elevation_deg
                rt_cb._evaluate_enhanced_beacon(compass_snap=down_cmp, enqueue_speech=False, from_callback=True)
                cb_el = bc_cb.compasses[-1].elevation_deg
                self.assertEqual(main_el, 0.0)
                self.assertEqual(cb_el, 0.0)

    def test_orbital_station_behind_planet_detour_and_impact_emergency_ko_en(self) -> None:
        from elite_access.celestial_safety import TargetIntent
        from native.core.location_types import LT_TYPE_CORIOLIS_STARPORT

        planet_ahead = _sphere(0.0, 0.0, 1.8, 0.65, is_hazard=False, is_danger_rgba=False, body_class='planet')
        off_axis_star = _sphere(1.5, 0.0, 1.0, 0.30, is_hazard=True, is_danger_rgba=True, body_class='star')
        rad_planet_only = RadarSnapshot(visible=True, spheres=(planet_ahead,))
        rad_planet = RadarSnapshot(visible=True, spheres=(off_axis_star, planet_ahead))
        nav_coriolis = ShipNavTargetView(
            locked_target_id=42,
            target_type_code=LT_TYPE_CORIOLIS_STARPORT,
            target_type_name='orbis_ocellus_starport',
            target_name='Obscured Coriolis',
            body_address=(12 << 55) | 111222333,
            distance_m=120_000.0,
        )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Orbital station in front of non-danger planet (not obscured, no impact) -> CLEAR.
                rt_front, _snd_f, _bc_f, _al_f, _prox_f, _d_f, _r_f = _make_runtime_worker(
                    rad_snap=rad_planet_only, supercruise=True, heat_pct=45.0,
                )
                rt_front._cached_enhanced_ctx['dest_name'] = 'Obscured Coriolis'
                rt_front._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None, nav_target=nav_coriolis, best_speed_m_s=30_000.0,
                )
                sol_front = rt_front._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=True)
                self.assertIsNotNone(sol_front)
                self.assertEqual(rt_front._latest_celestial_situation.target_intent, TargetIntent.ORBITAL_STATION_APPROACH)
                self.assertTrue(rt_front._latest_celestial_situation.is_intended_body)
                self.assertEqual(rt_front._latest_safety_decision.tier, SafetyTier.CLEAR)
                self.assertFalse(sol_front.detour_active)

                # 2. Station behind non-danger planet (target_obscured=True) -> planet_body detour + collider.
                rt_obs, snd_o, bc_o, _al_o, _prox_o, _d_o, _r_o = _make_runtime_worker(
                    rad_snap=rad_planet, supercruise=True, heat_pct=45.0,
                )
                rt_obs._cached_enhanced_ctx['dest_name'] = 'Obscured Coriolis'
                rt_obs._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None, nav_target=nav_coriolis, best_speed_m_s=30_000.0,
                )
                rt_obs.star_avoidance.arm_target_obscured()
                sol_obs = rt_obs._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=True)
                self.assertIsNotNone(sol_obs)
                self.assertEqual(rt_obs._latest_celestial_situation.target_intent, TargetIntent.ORBITAL_STATION_APPROACH)
                self.assertEqual(rt_obs._latest_celestial_situation.threat_body_class, 'planet')
                self.assertFalse(rt_obs._latest_celestial_situation.is_intended_body)
                self.assertTrue(rt_obs._latest_celestial_situation.target_obscured)
                self.assertEqual(rt_obs._latest_safety_decision.tier, SafetyTier.ADVISORY_DETOUR)
                self.assertEqual(rt_obs._latest_safety_decision.reason, 'target_obscured')
                self.assertTrue(sol_obs.detour_active)
                self.assertEqual(sol_obs.detour_kind, 'planet_body')
                self.assertTrue(any(c.kind == 'planet_body' for c in sol_obs.colliders))
                self.assertTrue(snd_o.colliders and any(c.kind == 'planet_body' for c in snd_o.colliders[-1][0]))
                self.assertIsNotNone(bc_o.compasses[-1])
                queued_obs = []
                while not rt_obs._enhanced_speech_queue.empty():
                    queued_obs.append(rt_obs._enhanced_speech_queue.get_nowait())
                self.assertTrue(any(str(k).startswith('safety:') for _t, _p, k in queued_obs))

                # 3. Impact warning on ORBITAL_STATION_APPROACH -> SafetyTier.EMERGENCY ('impact_warning').
                rt_imp, _snd_i, _bc_i, _al_i, _prox_i, _d_i, _r_i = _make_runtime_worker(
                    rad_snap=rad_planet, supercruise=True, heat_pct=45.0,
                )
                rt_imp._cached_enhanced_ctx['dest_name'] = 'Obscured Coriolis'
                rt_imp._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None, nav_target=nav_coriolis, best_speed_m_s=30_000.0,
                )
                rt_imp._last_sc_impact_mono = time.monotonic()
                sol_imp = rt_imp._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=True)
                self.assertIsNotNone(sol_imp)
                self.assertEqual(rt_imp._latest_celestial_situation.target_intent, TargetIntent.ORBITAL_STATION_APPROACH)
                self.assertFalse(rt_imp._latest_celestial_situation.is_intended_body)
                self.assertEqual(rt_imp._latest_safety_decision.tier, SafetyTier.EMERGENCY)
                self.assertEqual(rt_imp._latest_safety_decision.reason, 'impact_warning')
                self.assertTrue(sol_imp.detour_active)
                self.assertEqual(sol_imp.safety_tier, SafetyTier.EMERGENCY)

    def test_runtime_body_physics_13_vs_46_deg_detour_and_non_supercruise_gate_ko_en(self) -> None:
        from native.core.location_types import LT_TYPE_CORIOLIS_STARPORT
        from native.hubs.ship_state.views import NearbyBodyView, NearbyRingView, ShipBodyPhysicsView

        # 13 deg unscaled visual RadarSphere at 30 deg left vs 46 deg true physical planet
        unscaled_planet = _sphere(
            -math.sin(math.radians(30.0)), 0.0, math.cos(math.radians(30.0)),
            math.sin(math.radians(13.0)),
            is_hazard=False, is_danger_rgba=False, body_class='planet',
        )
        rad = RadarSnapshot(visible=True, spheres=(unscaled_planet,))
        nav_station = ShipNavTargetView(
            locked_target_id=201,
            target_type_code=LT_TYPE_CORIOLIS_STARPORT,
            target_type_name='orbis_ocellus_starport',
            target_name='Far Coriolis',
            body_address=((12 & 0x1FF) << 55) | 111222333,
            distance_m=5_000_000.0,
            compass_mode=8,
        )
        phys_planet = ShipBodyPhysicsView(
            captured_mono=1.0,
            name='Big World',
            distance_m=2_000_000.0,
            radius_m=math.sin(math.radians(46.0)) * 2_000_000.0,
            is_planet=True,
            is_star=False,
            same_place=True,
            direction_ruf=(-math.sin(math.radians(30.0)), 0.0, math.cos(math.radians(30.0))),
            body_id=12,
        )
        nb_planet = NearbyBodyView(
            body_id=12,
            name='Big World',
            kind='planet',
            radius_m=phys_planet.radius_m,
            distance_m=2_000_000.0,
            direction_ruf=phys_planet.direction_ruf,
        )
        nb_ring = NearbyRingView(
            ring_id=7,
            parent_body_id=12,
            name='Big World A Ring',
            inner_m=1_800_000.0,
            outer_m=3_500_000.0,
            normal_ruf=(0.0, 1.0, 0.0),
            axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=2_000_000.0,
            center_dir_ruf=phys_planet.direction_ruf,
        )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # Without physical radius, 13 deg RadarSphere leaves +17 deg clearance -> CLEAR
                rt_leg, _s0, _b0, _a0, _p0, _d0, _r0 = _make_runtime_worker(rad_snap=rad, supercruise=True)
                rt_leg._cached_enhanced_ctx['dest_name'] = 'Far Coriolis'
                rt_leg._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None, nav_target=nav_station, best_speed_m_s=30_000.0,
                )
                sol_leg = rt_leg._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
                self.assertEqual(rt_leg._latest_safety_decision.tier, SafetyTier.CLEAR)
                self.assertFalse(sol_leg.detour_active)

                # With ShipBodyPhysicsView (46 deg true radius) -> planet_body ADVISORY_DETOUR!
                rt_phys, snd_p, bc_p, _a_p, _p_p, _d_p, _r_p = _make_runtime_worker(rad_snap=rad, supercruise=True)
                rt_phys._cached_enhanced_ctx['dest_name'] = 'Far Coriolis'
                rt_phys._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None, nav_target=nav_station, best_speed_m_s=30_000.0,
                    body_physics=phys_planet, nearby_bodies=(nb_planet,), nearby_rings=(),
                )
                sol_phys = rt_phys._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=True)
                self.assertIsNotNone(sol_phys)
                self.assertAlmostEqual(rt_phys._latest_celestial_situation.threat_angular_radius_deg, 46.0, delta=0.3)
                self.assertEqual(rt_phys._latest_safety_decision.tier, SafetyTier.ADVISORY_DETOUR)
                self.assertTrue(sol_phys.detour_active)
                self.assertEqual(sol_phys.detour_kind, 'planet_body')
                self.assertTrue(snd_p.colliders and any(c.kind == 'planet_body' for c in snd_p.colliders[-1][0]))
                self.assertGreater(bc_p.compasses[-1].azimuth_deg, 10.0)  # steers right away from left-side planet

                # Outside Supercruise (normal space & hyperspace), cached nearby_bodies / nearby_rings are NOT forwarded!
                for non_sc_name, ctx_patch, state_patch in (
                    ('normal_space', {'supercruise': False}, {'flight.supercruise': False}),
                    ('hyperspace', {'supercruise': True, 'fsd_jump': True}, {'flight.fsd_jump': True}),
                ):
                    with self.subTest(phase=non_sc_name):
                        rt_ns, _sn, _bn, _an, _pn, _dn, _rn = _make_runtime_worker(rad_snap=None, supercruise=False)
                        rt_ns._cached_enhanced_ctx.update(ctx_patch)
                        rt_ns._state_map.update(state_patch)
                        rt_ns._latest_ship_state_snapshot = lambda: SimpleNamespace(
                            physics=None, nav_target=nav_station, best_speed_m_s=200.0,
                            body_physics=phys_planet, nearby_bodies=(nb_planet,), nearby_rings=(nb_ring,),
                        )
                        from elite_access.runtime.celestial_safety_sync import _build_safety_situation_input
                        inp_ns = _build_safety_situation_input(
                            rt_ns,
                            ctx=rt_ns._cached_enhanced_ctx,
                            ship_snap=rt_ns._latest_ship_state_snapshot(),
                        )
                        self.assertIsNone(inp_ns.body_physics)
                        self.assertEqual(inp_ns.nearby_bodies, ())
                        sol_ns = rt_ns._evaluate_enhanced_beacon(compass_snap=_compass_ahead(), enqueue_speech=False)
                        if sol_ns is not None:
                            self.assertFalse(sol_ns.detour_active)
                            self.assertNotEqual(sol_ns.detour_kind, 'ring_approach')

    def test_monitors_flight_forwards_body_physics_and_nav_target_to_planetary_monitor(self) -> None:
        from native.hubs.ship_state.views import ShipBodyPhysicsView

        rt, _snd, _bc, _al, _prox, _deliv, _rec = _make_runtime_worker(supercruise=True)
        bp = ShipBodyPhysicsView(name='Achenar 3', distance_m=4_100_000.0, radius_m=4_000_000.0, is_planet=True)
        nt = ShipNavTargetView(locked_target_id=9, target_name='Garrison Port', distance_m=150_000.0)
        rt._latest_ship_state_snapshot = lambda: SimpleNamespace(body_physics=bp, nav_target=nt)
        rt._orbital_monitor_active = True
        rt._orbital_hud_live = True
        rt._orbital_hold_level = False
        rt._last_status_planetary_poll_mono = 0.0
        rt._state_map['position.altitude'] = 100_000.0
        rt._state_map['location.body'] = 'Achenar 3'
        rt.attitude_monitor = SimpleNamespace(update=lambda *_a, **_kw: ())
        seen_calls: list[tuple[object, object]] = []
        rt.planetary_monitor = SimpleNamespace(
            update=lambda *_a, **kw: (
                seen_calls.append((kw.get('body_physics'), kw.get('nav_target'))),
                SimpleNamespace(alerts=(), terrain_ready_chime=False, hold_level=False, target_pitch_deg=0.0, pitch_band=None),
            )[1]
        )

        # 1. Orbital sample path
        rt._orbital_samples = queue.SimpleQueue()
        rt._orbital_samples.put(SimpleNamespace(active=True, pitch_deg=-5.0, roll_deg=0.0))
        rt._poll_attitude_monitor()

        # 2. Status-only fallback path (empty _orbital_samples)
        rt._last_status_planetary_poll_mono = 0.0
        rt._poll_attitude_monitor()

        self.assertEqual(len(seen_calls), 2)
        self.assertEqual(seen_calls[0], (bp, nt))
        self.assertEqual(seen_calls[1], (bp, nt))

    def test_ui_reader_and_monitor_polling_include_system_bodies_supercruise_only(self) -> None:
        from elite_access.ui.polling import _PollLoopState
        from elite_access.ui.provider import UIProvider
        from elite_access.ui.reader import _DefaultScaleformReader

        ctx = SimpleNamespace(pid=101, creation=1, executable='EliteDangerous64.exe', build_id='b' * 64)

        # 1. _DefaultScaleformReader forwards include_system_bodies (and falls back on legacy fakes)
        r = object.__new__(_DefaultScaleformReader)
        r._ensure_session = lambda _c: ('sess', 'cache')
        rad_calls: list[bool] = []
        snap_calls: list[bool] = []

        class _Hub:
            def read_radar(self, _s, _g, *, include_system_bodies: bool = False):
                rad_calls.append(include_system_bodies)
                return RadarSnapshot(visible=True, spheres=())

            def read_snapshot(self, _s, _g, *, include_system_bodies: bool = False, **_kw):
                snap_calls.append(include_system_bodies)
                return SimpleNamespace(nearby_rings=())

        r._ensure_ship_hub = lambda: _Hub()
        self.assertIsNotNone(r.read_radar_snapshot(ctx, include_system_bodies=True))
        self.assertIsNotNone(r.read_radar_snapshot(ctx, include_system_bodies=False))
        self.assertIsNotNone(r.read_ship_state_snapshot(ctx, include_system_bodies=True))
        self.assertIsNotNone(r.read_ship_state_snapshot(ctx, include_system_bodies=False))
        self.assertEqual(rad_calls, [True, False])
        self.assertEqual(snap_calls, [True, False])

        class _LegacyHub:
            def read_radar(self, _s, _g):
                return RadarSnapshot(visible=True, spheres=())

            def read_snapshot(self, _s, _g, **kw):
                if 'include_system_bodies' in kw:
                    raise TypeError('unexpected kw')
                return SimpleNamespace(nearby_rings=())

        r._ensure_ship_hub = lambda: _LegacyHub()
        self.assertIsNotNone(r.read_radar_snapshot(ctx, include_system_bodies=True))
        self.assertIsNotNone(r.read_ship_state_snapshot(ctx, include_system_bodies=True))

        # 2. UIProvider._poll_cockpit_monitors enables include_system_bodies ONLY in clean Supercruise
        def _run_poll(flags: int, *, fake_legacy_radar: bool = False):
            prov = object.__new__(UIProvider)
            prov._lock = threading.RLock()
            prov._context = ctx
            prov._input_gate = None
            prov._gui_focus = None
            prov._cockpit_ui_absent_confirmed = True
            prov._last_native_status = SimpleNamespace(flags=flags)
            prov._last_ship_state_snapshot = None
            prov._last_ship_state_ns = None
            prov._ship_state_read_seq = 0
            prov._last_radar_snapshot = None
            prov._last_radar_ns = None
            prov._radar_read_seq = 0
            prov.has_active_ui_context = lambda: False
            ship_kw_seen: list[bool] = []
            rad_kw_seen: list[bool | None] = []
            fresh_ship = SimpleNamespace(nearby_rings=('ring',), nearby_bodies=('body',))

            class _FakeReader:
                def __init__(self) -> None:
                    self._ship_hub = SimpleNamespace(latest_snapshot=lambda: fresh_ship)

                def read_ship_state_snapshot(self, _c, **kw):
                    ship_kw_seen.append(bool(kw.get('include_system_bodies', False)))
                    return SimpleNamespace(nearby_rings=()), 100

                def read_radar_snapshot(self, _c, **kw):
                    if fake_legacy_radar and 'include_system_bodies' in kw:
                        raise TypeError('legacy')
                    rad_kw_seen.append(kw.get('include_system_bodies') if 'include_system_bodies' in kw else None)
                    return RadarSnapshot(visible=True, spheres=()), 200

            cfg = {
                'input_epoch': 0, 'gui_focus': None, 'compass_streaming': False, 'compass_cb': None,
                'hud_monitor': False, 'hud_monitor_cb': None, 'hud_monitor_iv': 1.0, 'hud_monitor_topic': 'distance',
                'sc_monitor': False, 'sc_monitor_cb': None, 'sc_monitor_iv': 1.0, 'sc_last_idx': None,
                'orbital_monitor': False, 'orbital_monitor_cb': None, 'orbital_monitor_iv': 0.2,
                'docking_monitor': False, 'docking_monitor_cb': None, 'docking_monitor_iv': 0.3,
                'cs_monitor': False, 'cs_monitor_cb': None, 'cs_monitor_iv': 1.0, 'cs_monitor_read_combat': False,
                'collision_monitor': False, 'collision_monitor_cb': None, 'collision_monitor_iv': 0.3,
                'radar_monitor': True, 'radar_monitor_cb': None, 'radar_monitor_iv': 0.1,
            }
            prov._poll_cockpit_monitors(_FakeReader(), _PollLoopState(), cfg, True)
            return ship_kw_seen, rad_kw_seen, prov._last_ship_state_snapshot, fresh_ship

        # Supercruise (1<<24 | 1<<4): True + syncs _ship_hub.latest_snapshot()
        s_kw, r_kw, synced_ship, fresh_ship = _run_poll((1 << 24) | (1 << 4))
        self.assertEqual(s_kw, [True])
        self.assertEqual(r_kw, [True])
        self.assertIs(synced_ship, fresh_ship)

        # Legacy read_radar_snapshot without kwarg falls back cleanly
        _s_leg, r_leg, synced_leg, fresh_leg = _run_poll((1 << 24) | (1 << 4), fake_legacy_radar=True)
        self.assertEqual(r_leg, [None])
        self.assertIs(synced_leg, fresh_leg)

        # Non-Supercruise / docked / landed / FSD charging / hyperspace: False / omitted
        for label, flags in (
            ('normal_space', (1 << 24)),
            ('docked', (1 << 24) | (1 << 0)),
            ('landed', (1 << 24) | (1 << 1)),
            ('fsd_charging', (1 << 24) | (1 << 4) | (1 << 16)),
            ('hyperspace', (1 << 24) | (1 << 4) | (1 << 30)),
        ):
            with self.subTest(state=label):
                s_off, r_off, synced_off, _ = _run_poll(flags)
                self.assertEqual(s_off, [False])
                self.assertEqual(r_off, [None])
                self.assertIsNot(synced_off, fresh_ship)

    def test_body_self_normal_space_silences_beacon_align_and_countdown_ko_en(self):
        from native.core.location_types import LT_TYPE_LANDABLE_PLANET, LT_TYPE_SURFACE_SETTLEMENT

        cmp_down = CompassSnapshot(
            active=True,
            in_front=True,
            prev_dir=1,
            vector=(0.0, 0.2, -0.98),
            azimuth_deg=0.0,
            elevation_deg=-78.0,
            off_axis_deg=78.0,
            aligned=False,
            validated=True,
            source='compass',
        )
        def _configure_rt(rt, *, supercruise: bool, dest_name: str, alt_m: float):
            state_map = {
                'context.vehicle': 'ship',
                'navigation.gui_focus': 0,
                'location.system': '21 Eridani',
                'flight.supercruise': supercruise,
                'flight.glide_mode': False,
                'vehicle.docked': False,
                'vehicle.landed': False,
                'location.body': '21 Eridani ABCD 4 a',
                'navigation.destination': dest_name,
                'position.altitude': alt_m,
                'position.planet_radius': 839_523.0,
            }
            rt._orbital_monitor_active = True
            rt._orbital_hud_live = True
            rt._cached_enhanced_ctx.update({
                'near_planet': True,
                'glide': False,
                'body_name': '21 Eridani ABCD 4 a',
                'dest_name': dest_name,
                'altitude_m': alt_m,
                'planet_radius_m': 839_523.0,
            })
            rt._read_valid_state = lambda sid: state_map.get(sid)
            rt.engine.read_state = lambda sid: (
                SimpleNamespace(status='current', value=state_map[sid], reason=None, evidence=())
                if sid in state_map
                else SimpleNamespace(status='unknown', value=None, reason=None, evidence=())
            )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Normal space near landable moon targeting the moon itself -> silence beacon, suspend align, reset countdown.
                rt_body, _snd_b, bc_b, al_b, _prox_b, _d_b, _r_b = _make_runtime_worker(
                    rad_snap=RadarSnapshot(visible=True, blips=(), spheres=()),
                    supercruise=False,
                    heat_pct=25.0,
                )
                _configure_rt(rt_body, supercruise=False, dest_name='21 Eridani ABCD 4 a', alt_m=1200.0)
                rt_body._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None,
                    nav_target=ShipNavTargetView(
                        target_type_code=LT_TYPE_LANDABLE_PLANET,
                        target_type_name='planet',
                        target_name='21 Eridani ABCD 4 a',
                        body_address=(28 << 55) | 83919573698,
                        distance_m=840_000.0,
                    ),
                    best_speed_m_s=100.0,
                )
                rt_body.turn_countdown.resets = 0
                orig_reset = rt_body.turn_countdown.reset
                rt_body.turn_countdown.reset = lambda: (setattr(rt_body.turn_countdown, 'resets', rt_body.turn_countdown.resets + 1), orig_reset())[1]
                sol_body = rt_body._evaluate_enhanced_beacon(compass_snap=cmp_down, enqueue_speech=True)
                self.assertIsNotNone(sol_body)
                self.assertIsNone(bc_b.compasses[-1])
                self.assertIsNone(al_b.compasses[-1])
                self.assertGreaterEqual(rt_body.turn_countdown.resets, 1)

                # 2. Normal space near same moon targeting a surface settlement -> keep beacon & align active.
                rt_poi, _snd_p, bc_p, al_p, _prox_p, _d_p, _r_p = _make_runtime_worker(
                    rad_snap=RadarSnapshot(visible=True, blips=(), spheres=()),
                    supercruise=False,
                    heat_pct=25.0,
                )
                _configure_rt(rt_poi, supercruise=False, dest_name='Farseer Inc', alt_m=1200.0)
                rt_poi._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None,
                    nav_target=ShipNavTargetView(
                        target_type_code=LT_TYPE_SURFACE_SETTLEMENT,
                        target_type_name='surface_settlement',
                        target_name='Farseer Inc',
                        body_address=(28 << 55) | 83919573698,
                        distance_m=5_000.0,
                    ),
                    best_speed_m_s=100.0,
                )
                rt_poi._evaluate_enhanced_beacon(compass_snap=cmp_down, enqueue_speech=True)
                self.assertIsNotNone(bc_p.compasses[-1])
                self.assertIsNotNone(al_p.compasses[-1])

                # 3. Supercruise near same moon targeting the moon itself -> keep beacon active (orbital approach).
                rt_sc, _snd_s, bc_s, _al_s, _prox_s, _d_s, _r_s = _make_runtime_worker(
                    rad_snap=RadarSnapshot(visible=True, blips=(), spheres=()),
                    supercruise=True,
                    heat_pct=25.0,
                )
                _configure_rt(rt_sc, supercruise=True, dest_name='21 Eridani ABCD 4 a', alt_m=180_000.0)
                rt_sc._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None,
                    nav_target=ShipNavTargetView(
                        target_type_code=LT_TYPE_LANDABLE_PLANET,
                        target_type_name='planet',
                        target_name='21 Eridani ABCD 4 a',
                        body_address=(28 << 55) | 83919573698,
                        distance_m=1_020_000.0,
                    ),
                    best_speed_m_s=30_000.0,
                )
                rt_sc._evaluate_enhanced_beacon(compass_snap=cmp_down, enqueue_speech=True)
                self.assertIsNotNone(bc_s.compasses[-1])


if __name__ == '__main__':
    unittest.main()
