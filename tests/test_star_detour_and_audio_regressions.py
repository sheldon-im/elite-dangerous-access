"""Offline KO/EN regression tests for star detour clearance, thermal escape, and audio polarity."""
from __future__ import annotations

import math
from pathlib import Path
import queue
import threading
import time
from types import SimpleNamespace
import unittest

from elite_access.enhanced_beacon import (
    COLLIDER_MAX_GAIN,
    ColliderSoundscapeEngine,
    EnhancedBeaconRouter,
    GuidedBeaconSolution,
    MIN_BEACON_DUCK_SCALE,
    TurnCountdownMonitor,
    format_turn_directive,
)
from elite_access.i18n import use_language
from elite_access.runtime import ProductWorker
from elite_access.spatial_beacon import SOLID_MAX_GAIN
from elite_access.star_avoidance import StarAvoidanceAdvisor
from native.radar_bridge import RadarSnapshot, RadarSphere, compute_star_escape_vector
from native.scaleform.models import CompassSnapshot

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sphere(x: float, y: float, z: float, radius: float, *, is_hazard: bool = False) -> RadarSphere:
    dist = math.sqrt(x * x + y * y + z * z)
    esc_vec, esc_code, behind_safe = compute_star_escape_vector(x, y, z)
    return RadarSphere(
        kind=('hazard_body' if is_hazard else 'body'),
        is_hazard=is_hazard,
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


def _ang_from_star_deg(guided_vec: tuple[float, float, float], sp: RadarSphere) -> float:
    d = sp.distance_norm
    dot = guided_vec[0] * (sp.x / d) + guided_vec[1] * (sp.z / d) + guided_vec[2] * (sp.y / d)
    return math.degrees(math.acos(max(-1.0, min(1.0, dot))))


def _make_worker(*, beacon_enabled: bool, rad_snap: RadarSnapshot, supercruise: bool = True,
                 overheating: bool = False, scooping: bool = False, heat_pct: float | None = None,
                 escape_active: bool = False, escape_is_jump: bool = False) -> tuple[ProductWorker, list, list, list]:
    rt = object.__new__(ProductWorker)
    rt.stop = threading.Event()
    rt.engine = SimpleNamespace(make_message=lambda txt, prio, key, scope='status': SimpleNamespace(text=txt, priority=prio, key=key))
    rt.provider = None
    rt.controller = None
    rt.dashboard_gate = None
    rt.input_observer = None
    rt.post_jump_avoidance = None
    rt.star_avoidance = StarAvoidanceAdvisor()
    rt.ship_computer_monitor = SimpleNamespace(recent_impact=lambda: False)
    rt.enhanced_router = EnhancedBeaconRouter()
    rt.turn_countdown = TurnCountdownMonitor()
    rt._enhanced_lock = threading.RLock()
    rt._enhanced_speech_queue = queue.SimpleQueue()
    rt._owner_thread_id = threading.get_ident()
    rt._proximity_audio_enabled = True
    rt._proximity_error_announced = False
    rt._latest_radar_snap = rad_snap
    rt._latest_radar_snap_mono = time.monotonic()
    rt._latest_collision_snap = None
    rt._latest_collision_snap_mono = 0.0
    rt._latest_hud_speed_text = '30.0 km/s'
    rt._latest_enhanced_solution = None
    rt._latest_raw_compass_snap = None
    rt._last_sc_impact_mono = -1e9
    rt._last_fsd_jump_arrival_mono = time.monotonic()
    rt._escape_align_active = escape_active
    rt._escape_align_is_jump = escape_is_jump
    rt._star_blocks_forward_path = False
    rt._last_beacon_mode_decision = None
    rt._cached_enhanced_ctx = {
        'in_game': True,
        'docked': False,
        'supercruise': supercruise,
        'glide': False,
        'overheating': overheating,
        'scooping': scooping,
        'interdicted': False,
        'docking_computer': False,
        'supercruise_assist': False,
        'gui_focus': 0,
        'dash_open': False,
        'is_fg': True,
        'body_name': None,
        'dest_name': None,
        'near_planet': False,
        'approach_bid': None,
        'dest_bid': None,
        'verbosity': 'normal',
        'post_jump_active': False,
    }
    rt.state = {}
    rt._latest_ship_state_snapshot = lambda: None
    rt._fresh_heat_pct = lambda: heat_pct
    rt._is_game_foreground = lambda: True
    rt._read_valid_state = lambda sid: {
        'context.vehicle': 'ship',
        'vehicle.docked': False,
        'flight.supercruise': supercruise,
        'flight.glide_mode': False,
        'warning.overheating': overheating,
        'flight.scooping_fuel': scooping,
        'warning.interdicted': False,
        'navigation.gui_focus': 0,
    }.get(sid)
    rt._is_in_game_cockpit = lambda: True
    soundscape_updates: list = []
    rt.collider_soundscape = SimpleNamespace(
        enabled=True,
        update_context=lambda **_kw: None,
        update_colliders=lambda cols: soundscape_updates.append(tuple(cols)),
        play_path_clear_chime=lambda: None,
        status=lambda: {'enabled': True, 'backend_error': None},
    )
    beacon_calls: list = []
    rt.spatial_beacon = SimpleNamespace(
        enabled=beacon_enabled,
        set_duck_scale=lambda _s: None,
        update_compass=lambda snap, suppress_lock_chime=False: beacon_calls.append((snap, suppress_lock_chime)),
    )
    align_calls: list = []
    rt.compass_align = SimpleNamespace(
        update_context=lambda **kw: align_calls.append(('ctx', kw)),
        update_compass=lambda snap: align_calls.append(('cmp', snap)),
    )
    return rt, soundscape_updates, beacon_calls, align_calls


class StarDetourAndAudioRegressionTests(unittest.TestCase):
    def test_live_arrival_stars_stay_tracked_and_do_not_clear_at_40_degrees(self):
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        live_cases = (
            ('gp', _sphere(-1.524, -0.514, 3.822, 0.375), _sphere(-3.375, -0.655, 4.009, 0.375)),
            ('wise', _sphere(0.8, 0.4, 3.5, 0.371), _sphere(2.698, 1.367, 3.549, 0.371)),
            ('lhs', _sphere(-1.491, -0.083, 3.563, 0.373), _sphere(-2.007, -0.091, 3.706, 0.374)),
        )
        for name, sp_enter, sp_40deg in live_cases:
            with self.subTest(star=name):
                router = EnhancedBeaconRouter()
                sol1 = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(sp_enter,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=10.0,
                )
                self.assertEqual(len(sol1.colliders), 1)
                self.assertEqual(sol1.colliders[0].kind, 'hazard_star')
                self.assertTrue(sol1.detour_active)

                # Even after turning to ~29-41 deg off-nose (11 or 1 o'clock), detour MUST hold!
                sol2 = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(sp_40deg,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=12.0,
                )
                self.assertTrue(sol2.detour_active)
                self.assertFalse(sol2.path_just_cleared)

                # Once star clears safely behind (>= 120 deg) for >= 0.75s, path clears cleanly.
                sp_behind = _sphere(-0.5, -0.2, -3.2, 0.38)
                router.evaluate(dest_ahead, radar_snap=RadarSnapshot(visible=True, spheres=(sp_behind,)),
                                supercruise=True, speed_text='30.0 km/s', recent_jump_arrival=True, now_mono=15.0)
                sol_clear = router.evaluate(dest_ahead, radar_snap=RadarSnapshot(visible=True, spheres=(sp_behind,)),
                                            supercruise=True, speed_text='30.0 km/s', recent_jump_arrival=True, now_mono=15.85)
                self.assertFalse(sol_clear.detour_active)
                self.assertTrue(sol_clear.path_just_cleared)

    def test_overheating_forces_thermal_escape_away_from_star_in_ko_and_en(self):
        cases = (
            ('hot_45_dest_ahead', _sphere(2.0, 0.0, 2.0, 0.40, is_hazard=True), (0.0, 1.0, 0.0), 88.0),
            ('hot_55_dest_ahead', _sphere(2.5, 0.0, 1.75, 0.45, is_hazard=True), (0.0, 1.0, 0.0), 92.0),
            ('hot_70_dest_right30', _sphere(2.5, 0.0, 0.91, 0.55, is_hazard=True), (0.5, 0.866, 0.0), 95.0),
        )
        for name, sp, dest_v, heat in cases:
            with self.subTest(case=name):
                dest = CompassSnapshot(
                    active=True, in_front=True, prev_dir=1,
                    vector=dest_v, azimuth_deg=0.0, elevation_deg=0.0,
                    off_axis_deg=0.0, aligned=True, validated=True,
                )
                sol = EnhancedBeaconRouter().evaluate(
                    dest,
                    radar_snap=RadarSnapshot(visible=True, spheres=(sp,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    overheating=True,
                    heat_pct=heat,
                    now_mono=20.0,
                )
                self.assertTrue(sol.detour_active)
                self.assertEqual(sol.detour_kind, 'hazard_star')
                ang = _ang_from_star_deg(sol.guided_vector, sp)
                self.assertGreaterEqual(ang, 90.0, msg=f'expected thermal escape >=90 deg away, got {ang:.1f}')
                with use_language('ko'):
                    ko = format_turn_directive(sol.guided_snapshot, detour_active=sol.detour_active, detour_kind=sol.detour_kind)
                    self.assertIn('항성 우회', ko)
                    self.assertNotEqual(ko, '정면 정렬')
                with use_language('en'):
                    en = format_turn_directive(sol.guided_snapshot, detour_active=sol.detour_active, detour_kind=sol.detour_kind)
                    self.assertIn('Star detour', en)
                    self.assertNotEqual(en, 'Aligned ahead')

    def test_audio_balance_and_hazard_soundscape_gated_when_guide_beacon_is_off(self):
        self.assertEqual(COLLIDER_MAX_GAIN, 0.72)
        self.assertEqual(MIN_BEACON_DUCK_SCALE, 0.58)
        self.assertGreater(SOLID_MAX_GAIN * MIN_BEACON_DUCK_SCALE, 0.39)

        star = _sphere(-1.4, -0.2, 3.4, 0.42, is_hazard=True)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )

        # 1) spatial_beacon OFF -> hazard_star soundscape filtered out, proximity_beacon star evasion stays ON
        rt_off, sc_off, _bc_off, _al_off = _make_worker(beacon_enabled=False, rad_snap=rad, overheating=True, heat_pct=85.0)
        star_ev_calls: list = []
        rt_off.proximity_beacon = SimpleNamespace(
            enabled=True,
            update_star_evasion=lambda **kw: star_ev_calls.append(kw),
            status=lambda: {'enabled': True, 'backend_error': None},
        )
        rt_off._radar_samples = queue.Queue()
        rt_off._radar_samples.put(rad)
        rt_off.deliver = lambda _msgs: None
        rt_off.record = lambda *_a, **_kw: None
        rt_off._sync_dashboard_context = lambda: None
        rt_off._poll_radar_monitor(suppress_speech=True)
        self.assertTrue(sc_off)
        self.assertEqual(sc_off[-1], ())
        self.assertTrue(star_ev_calls and star_ev_calls[-1].get('active') is True)

        # Non-star colliders still pass through when guide beacon is off
        sol_mixed = rt_off._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=False, from_callback=True)
        assert sol_mixed is not None
        planet = _sphere(0.6, 0.0, 0.8, 0.25, is_hazard=False)
        rt_off._last_fsd_jump_arrival_mono = -1e9
        rt_off._cached_enhanced_ctx['overheating'] = False
        rt_off._fresh_heat_pct = lambda: None
        rt_off._latest_radar_snap = RadarSnapshot(visible=True, spheres=(star, planet))
        rt_off._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=False, from_callback=True)
        self.assertTrue(all(c.kind != 'hazard_star' for c in sc_off[-1]))
        self.assertTrue(any(c.kind == 'planet_body' for c in sc_off[-1]))

        # 2) spatial_beacon ON + detour_active -> hazard_star soundscape plays, proximity_beacon yields
        rt_on, sc_on, _bc_on, _al_on = _make_worker(beacon_enabled=True, rad_snap=rad, overheating=True, heat_pct=85.0)
        star_ev_on: list = []
        rt_on.proximity_beacon = SimpleNamespace(
            enabled=True,
            update_star_evasion=lambda **kw: star_ev_on.append(kw),
            status=lambda: {'enabled': True, 'backend_error': None},
        )
        rt_on._radar_samples = queue.Queue()
        rt_on._radar_samples.put(rad)
        rt_on.deliver = lambda _msgs: None
        rt_on.record = lambda *_a, **_kw: None
        rt_on._sync_dashboard_context = lambda: None
        rt_on._poll_radar_monitor(suppress_speech=True)
        self.assertTrue(sc_on and any(c.kind == 'hazard_star' for c in sc_on[-1]))
        self.assertTrue(star_ev_on and star_ev_on[-1].get('active') is False)

    def test_hot_supercruise_jump_charge_yields_to_star_detour_in_sync_and_hotkey(self):
        star = _sphere(0.0, 0.0, 1.5, 0.48, is_hazard=True)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        raw_dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )

        # Normal-space Escape Vector (is_jump=False) preserves raw vector
        rt_ns, _sc_ns, bc_ns, al_ns = _make_worker(
            beacon_enabled=True, rad_snap=rad, supercruise=True,
            overheating=True, heat_pct=90.0, escape_active=True, escape_is_jump=False,
        )
        rt_ns._evaluate_enhanced_beacon(compass_snap=raw_dest, enqueue_speech=False, from_callback=True)
        self.assertIs(bc_ns[-1][0], raw_dest)
        self.assertTrue(any(kind == 'cmp' and val is raw_dest for kind, val in al_ns))

        # Hot supercruise hyperspace FSD charge (is_jump=True) yields to star detour & suspends compass_align
        rt_sc, _sc_sc, bc_sc, al_sc = _make_worker(
            beacon_enabled=True, rad_snap=rad, supercruise=True,
            overheating=True, heat_pct=90.0, escape_active=True, escape_is_jump=True,
        )
        sol = rt_sc._evaluate_enhanced_beacon(compass_snap=raw_dest, enqueue_speech=False, from_callback=True)
        assert sol is not None
        self.assertTrue(sol.detour_active)
        self.assertIs(bc_sc[-1][0], sol.guided_snapshot)
        self.assertTrue(bc_sc[-1][1])
        self.assertTrue(any(kind == 'ctx' and val.get('suspended') is True for kind, val in al_sc))
        self.assertFalse(any(kind == 'cmp' and val is raw_dest for kind, val in al_sc))

        # Symmetry: Left Alt + G hotkey also announces star detour instead of raw jump target
        delivered: list[str] = []
        rt_sc._resolve_live_compass_snapshot = lambda _s, allow_radar_fallback=False: raw_dest
        rt_sc._recent_destination_name = lambda: 'LHS 1375'
        rt_sc._human_input_probe = lambda: (False, 0)
        rt_sc._note_turn_countdown_manual_read = lambda: None
        rt_sc.deliver = lambda msgs: delivered.extend(m.text for m in msgs)
        rt_sc.record = lambda *_a, **_kw: None
        with use_language('ko'):
            rt_sc._handle_compass_angle_hotkey()
            self.assertIn('항성 우회', delivered[-1])
        with use_language('en'):
            rt_sc._handle_compass_angle_hotkey()
            self.assertIn('Star detour', delivered[-1])

    def test_activate_seamless_beacon_refreshes_radar_and_detour_immediately(self):
        star = _sphere(-1.5, -0.5, 3.8, 0.38, is_hazard=False)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        rt, _sc, _bc, _al = _make_worker(beacon_enabled=False, rad_snap=rad, supercruise=True)
        rt.spatial_beacon.set_enabled = lambda v: setattr(rt.spatial_beacon, 'enabled', v)
        rt.spatial_beacon.status = lambda: {'enabled': rt.spatial_beacon.enabled, 'backend_error': None}
        rt._ensure_beacon_and_align = lambda: None
        rt._sync_dashboard_context = lambda: None
        rt._sync_latest_radar_from_provider = lambda max_age_s=2.5: None
        rt.combat_audio = None
        rt.compass_align = None
        self.assertTrue(rt._activate_seamless_beacon())
        self.assertIsNotNone(rt._latest_enhanced_solution)
        self.assertTrue(rt._latest_enhanced_solution.detour_active)

    def test_tutorial_docs_explain_audio_polarity_ko_and_en(self):
        en_txt = (REPO_ROOT / 'tutorial.md').read_text(encoding='utf-8').lower()
        ko_txt = (REPO_ROOT / 'tutorial-kr.md').read_text(encoding='utf-8')
        self.assertIn('audio polarity', en_txt)
        self.assertIn('away', en_txt)
        self.assertIn('사운드 방향 구분', ko_txt)
        self.assertIn('멀어지는 방향', ko_txt)

    def test_hot_jump_charge_clears_compass_align_snapshot_and_blocks_real_escape_steering(self):
        from elite_access.compass_align_assist import CompassAlignAssist

        star = _sphere(0.0, 0.0, 1.5, 0.48, is_hazard=True)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        raw_dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )
        rt, _sc, _bc, al = _make_worker(
            beacon_enabled=True,
            rad_snap=rad,
            supercruise=True,
            heat_pct=88.0,
            overheating=True,
            escape_active=True,
            escape_is_jump=True,
        )
        sol = rt._evaluate_enhanced_beacon(compass_snap=raw_dest, enqueue_speech=False, from_callback=True)
        self.assertIsNotNone(sol)
        self.assertTrue(sol.detour_active)
        self.assertTrue(any(kind == 'ctx' and val.get('suspended') is True for kind, val in al))
        self.assertTrue(any(kind == 'cmp' and val is None for kind, val in al))

        # Verify a real CompassAlignAssist in escape_vector_mode emits zero steering pulses once cleared
        sent: list[tuple[str, tuple[str, ...], float]] = []
        now_ns = [1_000_000_000]
        real_ca = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, m, d)) or True),
            clock_ns=lambda: now_ns[0],
        )
        real_ca._ensure_thread_locked = lambda: None
        real_ca.update_context(docked=False, gui_focus=0, dashboard_open=False, foreground=True, supercruise=True)
        real_ca.set_escape_vector_mode(True)
        real_ca.update_compass(raw_dest)
        real_ca.update_context(suspended=True)
        real_ca.update_compass(None)
        self.assertIsNone(real_ca.step_once())
        self.assertEqual(sent, [])

    def test_dashboard_tactical_sync_keeps_compass_align_suspended_during_hot_jump_charge(self):
        from types import SimpleNamespace

        star = _sphere(0.0, 0.0, 1.5, 0.48, is_hazard=True)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        raw_dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )
        rt, _sc, _bc, al = _make_worker(
            beacon_enabled=True,
            rad_snap=rad,
            supercruise=True,
            heat_pct=90.0,
            overheating=True,
            escape_active=True,
            escape_is_jump=True,
        )
        sol = rt._evaluate_enhanced_beacon(compass_snap=raw_dest, enqueue_speech=False, from_callback=True)
        self.assertTrue(sol.detour_active)
        rt.spatial_beacon.update_context = lambda **_kw: None
        rt.spatial_beacon.status = lambda: {'enabled': True}
        rt.compass_align = SimpleNamespace(
            update_context=lambda **kw: al.append(('ctx', kw)),
            update_compass=lambda s: al.append(('cmp', s)),
            set_escape_vector_mode=lambda v: al.append(('esc', v)),
            set_bindings=lambda _b: None,
            status=lambda: {'enabled': False},
        )
        rt.provider = SimpleNamespace(set_compass_streaming=lambda *_a, **_kw: None, _compass_streaming=True)
        rt._on_compass_sample = lambda *_a, **_kw: None
        rt.bindings = None
        rt.dashboard_gate = SimpleNamespace(
            configure_boost_guard=lambda **_kw: None,
            configure_flight_repeat_filter=lambda **_kw: None,
        )
        rt.engine = SimpleNamespace(
            make_message=lambda text, prio, key, scope='status': SimpleNamespace(text=text, priority=prio, key=key, scope=scope),
        )
        rt.deliver = lambda _msgs: None
        rt.record = lambda *_a, **_kw: None
        rt.horizon_beacon = None
        rt.docking_beacon = None
        rt.proximity_beacon = None
        rt.combat_audio = None
        rt._docking_monitor_active = False
        rt._orbital_monitor_active = False
        rt._orbital_hud_live = False
        rt._last_orbital_pitch_deg = None
        rt._orbital_hold_level = False
        rt._hud_monitor_active = False
        rt._hud_monitor_topic = 'distance'
        rt._hud_monitor_interval_s = 1.25
        rt._sc_monitor_active = False
        rt._sc_monitor_interval_s = 1.0
        rt._escape_probe_active = False
        rt._escape_align_is_jump = True
        rt._star_blocks_forward_path = True
        rt._scoop_auto_beacon_active = False
        rt._manual_beacon_enabled = True
        rt._interdiction_auto_beacon_active = False
        rt._seamless_beacon_auto_active = False
        rt._last_beacon_mode_decision = None
        rt._last_dashboard_sync_key = None
        rt._build_dashboard_sync_key = lambda **_kw: 'k'
        rt._bindings_fingerprint = lambda: None
        rt._resolve_boost_guard_target = lambda: (None, False)
        rt._sync_proximity_and_tactical_monitors = lambda **_kw: None
        rt._sync_combat_and_beacon_mode = lambda **_kw: None
        rt._poll_orbital_monitor = lambda: None
        rt._poll_docking_monitor = lambda: None
        rt._poll_collision_monitor = lambda: None
        rt._poll_radar_monitor = lambda: None
        rt._poll_hud_monitor = lambda: None
        rt._poll_ship_computer_monitor = lambda: None
        rt._poll_post_jump_complete = lambda: None
        rt._poll_escape_aligned = lambda: None
        rt._drain_enhanced_speech = lambda: None
        rt._sync_star_avoidance = lambda **_kw: None
        rt._ensure_horizon_beacon = lambda: None
        rt._check_boost_guard = lambda **_kw: None

        kwargs = dict(
            _is_true=lambda sid: sid == 'flight.supercruise',
            cargo_scoop_now=False,
            dash_open=False,
            docked_now=False,
            docking_granted=False,
            docking_mon_active=False,
            docking_pad_live=False,
            fsd_charging_now=True,
            gui_focus=0,
            horizon_err=None,
            hyperdrive_now=True,
            in_game=True,
            interdicted_now=False,
            is_fg=True,
            landed_now=False,
            landing_gear_now=False,
            near_planet_now=False,
            overheating_now=True,
            post_jump_active=False,
            prox_hud_active=False,
            rev=1,
            scooping_now=False,
            supercruise_now=True,
            ui_text_input=False,
            vehicle_ctx='ship',
            want_escape_align=True,
            want_escape_probe=False,
        )

        delivered_align: list[str] = []
        rt.deliver = lambda msgs: delivered_align.extend(m.text for m in msgs)

        # 1. Initial want_escape_align entry transition suspends, clears compass_align, and suppresses misleading speech
        al.clear()
        delivered_align.clear()
        rt._escape_align_active = False
        rt._sync_dashboard_assists_and_monitors(**kwargs)
        self.assertTrue(any(k == 'ctx' and v.get('suspended') is True for k, v in al))
        self.assertTrue(any(k == 'cmp' and v is None for k, v in al))
        self.assertEqual(delivered_align, [])

        # 2. Steady-state sync tick keeps compass_align suspended and cleared
        al.clear()
        rt._escape_align_active = True
        rt._sync_dashboard_assists_and_monitors(**kwargs)
        self.assertTrue(any(k == 'ctx' and v.get('suspended') is True for k, v in al))
        self.assertTrue(any(k == 'cmp' and v is None for k, v in al))

        # 3. Normal non-hot entry (no star detour / block) still speaks alignment entry
        al.clear()
        delivered_align.clear()
        rt._escape_align_active = False
        rt._latest_enhanced_solution = None
        rt._star_blocks_forward_path = False
        rt._sync_dashboard_assists_and_monitors(**{**kwargs, 'overheating_now': False})
        self.assertEqual(len(delivered_align), 1)

    def test_beacon_toggle_off_mutes_hazard_star_immediately(self):
        from types import SimpleNamespace

        star = _sphere(0.0, 0.0, 1.5, 0.48, is_hazard=True)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        raw_dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )
        rt, sc_calls, _bc, _al = _make_worker(beacon_enabled=True, rad_snap=rad, supercruise=True)
        rt._evaluate_enhanced_beacon(compass_snap=raw_dest, enqueue_speech=False, from_callback=True)
        self.assertTrue(sc_calls and any(c.kind == 'hazard_star' for c in sc_calls[-1]))

        rt._ensure_beacon_and_align = lambda: None
        rt.spatial_beacon.toggle = lambda: (setattr(rt.spatial_beacon, 'enabled', False) or False)
        rt.spatial_beacon.status = lambda: {'enabled': False, 'backend_error': None}
        ca_ctx_calls: list[dict] = []
        rt.compass_align = SimpleNamespace(
            set_enabled=lambda _v: None,
            update_context=lambda **kw: ca_ctx_calls.append(kw),
            update_compass=lambda _s: None,
            status=lambda: {'enabled': False},
        )
        rt.engine = SimpleNamespace(
            make_message=lambda text, prio, key, scope='hud_query': SimpleNamespace(text=text, priority=prio, key=key, scope=scope),
        )
        rt.deliver = lambda _msgs: None
        rt.record = lambda *_a, **_kw: None
        rt._hotkey_out_of_game_blocked = lambda: False
        sc_calls.clear()
        ca_ctx_calls.clear()
        rt._handle_compass_beacon_toggle()
        self.assertTrue(sc_calls)
        self.assertFalse(any(c.kind == 'hazard_star' for c in sc_calls[-1]))
        self.assertTrue(ca_ctx_calls and ca_ctx_calls[-1].get('suspended') is True)

    def test_compass_angle_hotkey_refreshes_fallback_solution_before_escape_preserve(self):
        star = _sphere(0.0, 0.0, 1.5, 0.48, is_hazard=True)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        fallback_cmp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )
        rt, _sc, _bc, _al = _make_worker(
            beacon_enabled=True,
            rad_snap=rad,
            supercruise=True,
            heat_pct=92.0,
            overheating=True,
            escape_active=True,
            escape_is_jump=True,
        )
        rt._latest_enhanced_solution = None
        rt.provider = None
        rt._resolve_live_compass_snapshot = lambda _s, allow_radar_fallback=False: fallback_cmp
        rt._recent_destination_name = lambda: 'LHS 1375'
        rt._human_input_probe = lambda: (False, 0)
        rt._note_turn_countdown_manual_read = lambda: None
        delivered: list[str] = []
        rt.deliver = lambda msgs: delivered.extend(m.text for m in msgs)
        rt.record = lambda *_a, **_kw: None
        rt._hotkey_out_of_game_blocked = lambda: False

        with use_language('en'):
            rt._handle_compass_angle_hotkey()
            self.assertIn('Star detour', delivered[-1])
        with use_language('ko'):
            rt._handle_compass_angle_hotkey()
            self.assertIn('항성 우회', delivered[-1])

    def test_star_sweep_has_no_104deg_cliff_and_no_double_attenuation(self):
        class _CapturingSoundscapeBackend:
            def __init__(self, *, wav_assets: dict[str, bytes], max_emitters: int) -> None:
                self.emitters: dict[int, tuple[str | None, tuple[float, float, float], float, float]] = {}

            def set_emitter(
                self,
                slot_idx: int,
                kind: str | None,
                position: tuple[float, float, float],
                gain: float,
                pitch_bend: float,
            ) -> None:
                self.emitters[slot_idx] = (kind, position, gain, pitch_bend)

            def play_oneshot(self, kind: str, position: tuple[float, float, float], gain: float) -> None:
                pass

            def close(self) -> None:
                pass

        router = EnhancedBeaconRouter()
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        snd = ColliderSoundscapeEngine(
            enabled=True,
            backend_factory=_CapturingSoundscapeBackend,
            lazy_init=False,
            start_thread=False,
        )
        snd.update_context(docked=False, gui_focus=0, dashboard_open=False, foreground=True)
        try:
            dist = 3.2
            rad = 0.36
            gains_by_deg: dict[int, float] = {}
            now_mono = 10.0
            for deg in list(range(0, 100, 5)) + [100, 104, 105, 106, 110, 120, 130, 140, 155, 170, 175]:
                now_mono += 0.05
                theta = math.radians(deg)
                sp = _sphere(-dist * math.sin(theta), 0.0, dist * math.cos(theta), rad, is_hazard=False)
                sol = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(sp,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=now_mono,
                )
                self.assertEqual(len(sol.colliders), 1, msg=f'star dropped at {deg} deg')
                self.assertEqual(sol.colliders[0].kind, 'hazard_star', msg=f'kind flipped at {deg} deg')
                gains_by_deg[deg] = sol.colliders[0].gain
                self.assertLessEqual(sol.colliders[0].gain, 1.0)
                if deg in (90, 104, 105, 106, 140):
                    eff = sol.colliders[0].gain * COLLIDER_MAX_GAIN
                    self.assertGreaterEqual(eff, 0.40, msg=f'effective gain too low at {deg} deg: {eff:.3f}')
                    self.assertLessEqual(eff, COLLIDER_MAX_GAIN)
            self.assertLessEqual(abs(gains_by_deg[104] - gains_by_deg[105]), 0.08)
            self.assertLessEqual(abs(gains_by_deg[105] - gains_by_deg[106]), 0.08)

            # Sweep the exact live distant arrival star geometry (x=-4.834, y=-1.498, r=0.349)
            # at 20 Hz including 105 -> 106 deg (crossing pos_unit[1] = -0.25).
            dist_live_xz = 4.834
            y_live = -1.498
            rad_live = 0.349
            live_gains: dict[int, float] = {}
            live_router = EnhancedBeaconRouter()
            for deg in list(range(0, 85, 5)) + [84, 85, 86, 90, 95, 100, 104, 105, 106, 110, 120, 135, 150, 165, 175]:
                now_mono += 0.05
                theta = math.radians(deg)
                sp_l = _sphere(-dist_live_xz * math.sin(theta), y_live, dist_live_xz * math.cos(theta), rad_live, is_hazard=False)
                sol_l = live_router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(sp_l,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=now_mono,
                )
                self.assertEqual(len(sol_l.colliders), 1, msg=f'distant live star dropped at {deg} deg')
                self.assertEqual(sol_l.colliders[0].kind, 'hazard_star', msg=f'distant live star kind flipped at {deg} deg')
                live_gains[deg] = sol_l.colliders[0].gain
                self.assertGreaterEqual(sol_l.colliders[0].gain * COLLIDER_MAX_GAIN, 0.44)
                self.assertLessEqual(sol_l.colliders[0].gain * COLLIDER_MAX_GAIN, COLLIDER_MAX_GAIN)
            self.assertLessEqual(abs(live_gains[104] - live_gains[105]), 0.03)
            self.assertLessEqual(abs(live_gains[105] - live_gains[106]), 0.03)
            self.assertLessEqual(live_gains[105], live_gains[104] + 1e-3)
            self.assertLessEqual(live_gains[106], live_gains[105] + 1e-3)

            sp_front = _sphere(0.0, 0.0, 1.6, 0.45, is_hazard=True)
            sol_peak = router.evaluate(
                dest_ahead,
                radar_snap=RadarSnapshot(visible=True, spheres=(sp_front,)),
                supercruise=True,
                speed_text='30.0 km/s',
                overheating=True,
                heat_pct=92.0,
                now_mono=now_mono + 0.05,
            )
            snd.update_colliders(sol_peak.colliders)
            for _ in range(40):
                snd.step_once()
            kind0, _pos0, g0, _p0 = snd._backend.emitters[0]
            self.assertEqual(kind0, 'hazard_star')
            self.assertGreaterEqual(g0, 0.62)
            self.assertLessEqual(g0, COLLIDER_MAX_GAIN + 1e-6)

            sp_far = _sphere(-5.0, 0.0, -2.2, 0.20, is_hazard=False)
            sol_far = router.evaluate(
                dest_ahead,
                radar_snap=RadarSnapshot(visible=True, spheres=(sp_far,)),
                supercruise=True,
                speed_text='30.0 km/s',
                recent_jump_arrival=False,
                now_mono=now_mono + 1.0,
            )
            self.assertEqual(sol_far.colliders, ())
            self.assertFalse(router._star_latched)
            sp_planet = _sphere(0.6, 0.0, 1.1, 0.22, is_hazard=False)
            sol_pl = router.evaluate(
                dest_ahead,
                radar_snap=RadarSnapshot(visible=True, spheres=(sp_planet,)),
                supercruise=True,
                speed_text='30.0 km/s',
                recent_jump_arrival=False,
                now_mono=now_mono + 1.1,
            )
            self.assertTrue(sol_pl.colliders and sol_pl.colliders[0].kind == 'planet_body')
        finally:
            snd.close()

    def test_live_star_past_35s_stays_latched_until_symmetric_reset(self):
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        live_star = _sphere(-4.834, -1.498, 0.568, 0.349, is_hazard=False)
        for clear_mode in ('planet', 'landing', 'normal_space', 'reset'):
            with self.subTest(clear_mode=clear_mode):
                router = EnhancedBeaconRouter()
                sol1 = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=10.0,
                )
                self.assertTrue(sol1.colliders and sol1.colliders[0].kind == 'hazard_star')
                sol2 = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=False,
                    now_mono=46.0,
                )
                self.assertTrue(sol2.colliders and sol2.colliders[0].kind == 'hazard_star')
                self.assertGreaterEqual(sol2.colliders[0].gain * COLLIDER_MAX_GAIN, 0.44)
                if clear_mode == 'planet':
                    router.evaluate(
                        dest_ahead,
                        radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                        supercruise=True,
                        body_is_planet=True,
                        recent_jump_arrival=False,
                        now_mono=47.0,
                    )
                elif clear_mode == 'landing':
                    router.evaluate(
                        dest_ahead,
                        radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                        supercruise=True,
                        landing_approach=True,
                        recent_jump_arrival=False,
                        now_mono=47.0,
                    )
                elif clear_mode == 'normal_space':
                    router.evaluate(
                        dest_ahead,
                        radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                        supercruise=False,
                        recent_jump_arrival=False,
                        now_mono=47.0,
                    )
                else:
                    router.reset()
                self.assertFalse(router._star_latched)

    def test_no_detour_oscillation_grace_hold_and_thermal_rear_alignment_ko_en(self):
        router = EnhancedBeaconRouter()
        star_830 = _sphere(-3.0, 0.0, -0.775, 0.55, is_hazard=False)
        dest_930 = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(-0.968, 0.25, 0.0), azimuth_deg=-75.5, elevation_deg=0.0,
            off_axis_deg=75.5, aligned=False, validated=True,
        )
        sol_hold = router.evaluate(
            dest_930,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_830,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=True,
            now_mono=10.0,
        )
        self.assertTrue(sol_hold.detour_active)
        self.assertFalse(sol_hold.path_just_cleared)
        with use_language('ko'):
            self.assertIn('항성 우회', format_turn_directive(
                sol_hold.guided_snapshot, detour_active=sol_hold.detour_active, detour_kind=sol_hold.detour_kind,
            ))
        with use_language('en'):
            self.assertIn('Star detour', format_turn_directive(
                sol_hold.guided_snapshot, detour_active=sol_hold.detour_active, detour_kind=sol_hold.detour_kind,
            ))

        star_far_behind = _sphere(0.2, 0.0, -4.0, 0.25, is_hazard=False)
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        detour_vec = sol_hold.guided_vector
        sol_g1 = router.evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_far_behind,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=False,
            now_mono=15.0,
        )
        sol_g2 = router.evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_far_behind,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=False,
            now_mono=15.4,
        )
        self.assertTrue(sol_g2.detour_active)
        self.assertFalse(sol_g2.path_just_cleared)
        self.assertAlmostEqual(sol_g2.guided_vector[0], detour_vec[0], places=4)
        self.assertAlmostEqual(sol_g2.guided_vector[1], detour_vec[1], places=4)
        self.assertAlmostEqual(sol_g2.guided_vector[2], detour_vec[2], places=4)
        self.assertIsNotNone(sol_g1.guided_vector)

        sol_rel = router.evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_far_behind,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=False,
            now_mono=15.85,
        )
        self.assertFalse(sol_rel.detour_active)
        self.assertTrue(sol_rel.path_just_cleared)
        self.assertAlmostEqual(sol_rel.guided_vector[1], 1.0, places=4)

        mr_star = _sphere(2.447, -0.216, -1.859, 0.249, is_hazard=False)
        self.assertFalse(mr_star.behind_safe)
        sol_hot = EnhancedBeaconRouter().evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(mr_star,)),
            supercruise=True,
            speed_text='30.0 km/s',
            overheating=True,
            heat_pct=85.0,
            now_mono=20.0,
        )
        self.assertTrue(sol_hot.detour_active)
        self.assertEqual(sol_hot.detour_kind, 'hazard_star')
        rear_star = _sphere(2.0, -0.2, -2.5, 0.249, is_hazard=False)
        self.assertTrue(rear_star.behind_safe)
        sol_safe = EnhancedBeaconRouter().evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(rear_star,)),
            supercruise=True,
            speed_text='30.0 km/s',
            overheating=True,
            heat_pct=85.0,
            now_mono=20.0,
        )
        self.assertFalse(sol_safe.detour_active)

    def test_safe_scooping_relaxes_detour_at_20hz_without_path_clear_and_reengages_immediately(self):
        dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        star_ahead = RadarSnapshot(
            visible=True,
            spheres=(_sphere(0.15, 0.0, 1.6, 0.55, is_hazard=True),),
        )
        router = EnhancedBeaconRouter()

        # 1. Pre-scoop approach triggers hazard_star detour.
        t = 10.0
        sol_pre = router.evaluate(
            dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
            scooping=False, heat_pct=55.0, now_mono=t,
        )
        self.assertTrue(sol_pre.detour_active)
        self.assertEqual(sol_pre.detour_kind, 'hazard_star')

        # 2. Entering safe-heat scooping (58%..66% at 20 Hz / 50 ms ticks) clears detour immediately
        #    without firing a misleading path_just_cleared chime, preserves undeflected guided_vector,
        #    and keeps primary star collider calm & low-threat.
        for step, heat in enumerate((58.0, 61.0, 64.0, 66.0), start=1):
            sol_sc = router.evaluate(
                dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
                scooping=True, heat_pct=heat, now_mono=t + step * 0.05,
            )
            self.assertFalse(sol_sc.detour_active, f'Expected no detour at heat={heat}')
            self.assertFalse(sol_sc.path_just_cleared, f'Expected no path_just_cleared at heat={heat}')
            self.assertEqual(sol_sc.guided_vector, (0.0, 1.0, 0.0))
            self.assertGreaterEqual(sol_sc.beacon_duck_scale, 0.80)
            self.assertEqual(len(sol_sc.colliders), 1)
            self.assertEqual(sol_sc.colliders[0].kind, 'hazard_star')
            self.assertLessEqual(sol_sc.colliders[0].threat, 0.28)
            self.assertLessEqual(sol_sc.colliders[0].gain, 0.46)

        # 3. Every safety boundary immediately re-engages full detour on the very next 50 ms tick.
        reengage_cases = (
            ('heat_68', dict(scooping=True, heat_pct=68.0)),
            ('overheating', dict(scooping=True, heat_pct=58.0, overheating=True)),
            ('impact', dict(scooping=True, heat_pct=58.0, impact=True)),
            ('obscured', dict(scooping=True, heat_pct=58.0, obscured_armed=True)),
            ('missing_heat', dict(scooping=True, heat_pct=None)),
            ('scoop_ended', dict(scooping=False, heat_pct=58.0)),
        )
        for name, kw in reengage_cases:
            with self.subTest(case=name):
                r_case = EnhancedBeaconRouter()
                r_case.evaluate(
                    dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
                    scooping=True, heat_pct=58.0, now_mono=20.0,
                )
                sol_re = r_case.evaluate(
                    dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
                    now_mono=20.05, **kw,
                )
                self.assertTrue(sol_re.detour_active, f'Expected immediate detour for {name}')
                self.assertEqual(sol_re.detour_kind, 'hazard_star')
                if name in ('heat_68', 'overheating', 'missing_heat'):
                    ang = _ang_from_star_deg(sol_re.guided_vector, star_ahead.spheres[0])
                    self.assertGreaterEqual(ang, 90.0, f'Expected >=90 deg thermal escape for {name}, got {ang:.1f}')

        # 4. Non-scooping thermal threshold (heat=66.0%) still triggers thermal escape unchanged.
        sol_nonscoop = EnhancedBeaconRouter().evaluate(
            dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
            scooping=False, heat_pct=66.0, now_mono=30.0,
        )
        self.assertTrue(sol_nonscoop.detour_active)
        self.assertGreaterEqual(_ang_from_star_deg(sol_nonscoop.guided_vector, star_ahead.spheres[0]), 90.0)

    def test_an_old_scanner_picture_does_not_steer_the_beacon(self):
        star = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 0.9, 0.35, is_hazard=True),))
        dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, raw_x=0, raw_y=0, vector=(0.0, 1.0, 0.0), azimuth_deg=0.0,
            elevation_deg=0.0, off_axis_deg=0.0, aligned=True, validated=True)
        for age, leads_around in ((0.0, True), (10.0, False)):
            with self.subTest(age=age):
                rt, _sounds, _beacon, _align = _make_worker(beacon_enabled=True, rad_snap=star)
                rt._latest_radar_snap_mono = time.monotonic() - age
                rt._latest_ship_state_snapshot = lambda: SimpleNamespace(radar=star, collision=None, captured_mono=time.monotonic())
                solution = rt._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=False, from_callback=True)
                self.assertEqual(solution.detour_active, leads_around)

    def test_a_scanner_that_drops_out_never_says_path_clear(self):
        star = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 0.9, 0.35, is_hazard=True),))
        empty = RadarSnapshot(visible=True)
        dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, raw_x=0, raw_y=0, vector=(0.0, 1.0, 0.0), azimuth_deg=0.0,
            elevation_deg=0.0, off_axis_deg=0.0, aligned=True, validated=True)
        for reads_fail in (True, False):
            with self.subTest(reads_fail=reads_fail), use_language('en'):
                rt, _sounds, _beacon, _align = _make_worker(beacon_enabled=True, rad_snap=star)
                chimes, clock = [], [1000.0]
                rt.collider_soundscape.play_path_clear_chime = lambda: chimes.append(clock[0])

                def at(second, picture=None):
                    clock[0] = 1000.0 + second
                    if picture is not None:
                        rt._latest_radar_snap, rt._latest_radar_snap_mono = picture, clock[0]
                    return rt._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=True, from_callback=True)

                def said():
                    q, out = rt._enhanced_speech_queue, []
                    while not q.empty():
                        out.append(q.get()[0])
                    return out

                with __import__('unittest.mock', fromlist=['patch']).patch('time.monotonic', lambda: clock[0]):
                    self.assertTrue(at(0.0, star).detour_active)
                    if not reads_fail:
                        rt._latest_radar_snap, rt._latest_radar_snap_mono = None, 0.0
                    for tenth in range(1, 25):
                        self.assertTrue(at(tenth / 10).detour_active)
                    said()
                    for tenth in range(26, 120):
                        solution = at(tenth / 10)
                        self.assertFalse(solution.detour_active or solution.path_just_cleared)
                        self.assertFalse(solution.guided_snapshot.active)
                    self.assertEqual((said(), chimes), (['No scanner reading, beacon paused'], []))
                    self.assertTrue(at(12.0, star).detour_active)
                    self.assertFalse(any('clear' in s.lower() for s in said()))
                    cleared = [at(12.1 + n / 10, empty).path_just_cleared for n in range(12)]
                    self.assertEqual(sum(cleared), 1)
                    self.assertEqual(len(chimes), 1)


if __name__ == '__main__':
    unittest.main()
