"""Offline KO/EN 20 Hz regression tests for structural star-avoidance stability (#271)."""
from __future__ import annotations

import math
import queue
import threading
import time
from types import SimpleNamespace
import unittest

from elite_access.enhanced_beacon import (
    EnhancedBeaconRouter,
    THERMAL_ESCAPE_ENTER_HEAT_PCT,
    THERMAL_ESCAPE_EXIT_HEAT_PCT,
    TurnCountdownMonitor,
    build_arrival_auto_target,
    evaluate_arrival_auto_target_suppression,
    format_turn_directive,
    is_self_targeted_star,
    min_angle_on_arc_deg,
)
from elite_access.flight_monitor import FlightStateMonitor
from elite_access.i18n import use_language
from elite_access.runtime import ProductWorker
from elite_access.star_avoidance import StarAvoidanceAdvisor
from native.hubs.scaleform.models import HudTelemetrySnapshot
from native.hubs.ship_state.views import ShipNavTargetView
from native.hubs.ship_state.bridges.radar import (
    RadarSnapshot,
    RadarSphere,
    classify_radar_clock,
    classify_radar_elevation,
    compute_star_escape_vector,
)
from native.hubs.scaleform.models import CompassSnapshot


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
        clock=classify_radar_clock(x, z),
        elevation=classify_radar_elevation(x, y, z),
        escape_local_ruf=esc_vec,
        escape_direction_code=esc_code,
        behind_safe=behind_safe,
    )


def _ang_deg(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    dot = max(-1.0, min(1.0, a[0] * b[0] + a[1] * b[1] + a[2] * b[2]))
    return math.degrees(math.acos(dot))


def _compass(vec: tuple[float, float, float]) -> CompassSnapshot:
    mag = math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2)
    vx, vy, vz = vec[0] / mag, vec[1] / mag, vec[2] / mag
    in_front = vy >= 0.0
    az = math.degrees(math.atan2(vx, vy))
    el = math.degrees(math.asin(max(-1.0, min(1.0, vz))))
    off = math.degrees(math.acos(max(-1.0, min(1.0, vy))))
    return CompassSnapshot(
        active=True,
        in_front=in_front,
        prev_dir=(1 if in_front else 3),
        vector=(vx, vy, vz),
        azimuth_deg=round(az, 2),
        elevation_deg=round(el, 2),
        off_axis_deg=round(off, 2),
        aligned=(in_front and off <= 5.5),
        validated=True,
        source='compass',
    )


def _make_sync_worker(
    *,
    rad_snap: RadarSnapshot,
    fsd_jump: bool = False,
    hyperspace_in_progress: bool = False,
    supercruise: bool = True,
) -> tuple[ProductWorker, list[tuple[str, str, dict]], list[object], list[tuple]]:
    rt = object.__new__(ProductWorker)
    rt.stop = threading.Event()
    delivered: list[object] = []
    recorded: list[tuple[str, str, dict]] = []
    soundscape_updates: list[tuple] = []
    rt.engine = SimpleNamespace(
        make_message=lambda txt, prio, key, scope='status': SimpleNamespace(
            text=txt, priority=prio, key=key, scope=scope,
        ),
    )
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
    rt._last_scanner_picture = None
    rt._latest_hud_speed_text = '30.0 km/s'
    rt._latest_enhanced_solution = None
    rt._latest_raw_compass_snap = None
    rt._last_sc_impact_mono = -1e9
    rt._last_fsd_jump_arrival_mono = time.monotonic()
    rt._escape_align_active = False
    rt._escape_align_is_jump = False
    rt._hyperspace_jump_in_progress = hyperspace_in_progress
    rt._star_blocks_forward_path = False
    rt._last_beacon_mode_decision = None
    rt._cached_enhanced_ctx = {
        'in_game': True,
        'fsd_jump': fsd_jump,
        'docked': False,
        'supercruise': supercruise,
        'glide': False,
        'overheating': False,
        'scooping': False,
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
    rt._fresh_heat_pct = lambda: 60.0
    rt._is_game_foreground = lambda: True
    rt._is_in_game_cockpit = lambda: True
    rt._read_valid_state = lambda sid: {
        'context.vehicle': 'ship',
        'vehicle.docked': False,
        'flight.supercruise': supercruise,
        'flight.fsd_jump': fsd_jump,
        'flight.glide_mode': False,
        'warning.overheating': False,
        'flight.scooping_fuel': False,
        'warning.interdicted': False,
        'navigation.gui_focus': 0,
    }.get(sid)
    rt.collider_soundscape = SimpleNamespace(
        enabled=True,
        update_context=lambda **_kw: None,
        update_colliders=lambda cols: soundscape_updates.append(tuple(cols)),
        play_path_clear_chime=lambda: None,
        status=lambda: {'enabled': True, 'backend_error': None},
    )
    rt.spatial_beacon = SimpleNamespace(
        enabled=True,
        set_duck_scale=lambda _s: None,
        update_compass=lambda _snap, suppress_lock_chime=False: None,
    )
    rt.compass_align = SimpleNamespace(
        update_context=lambda **_kw: None,
        update_compass=lambda _snap: None,
    )
    rt.deliver = lambda msgs: delivered.extend(msgs)
    rt.record = lambda source, kind, payload: recorded.append((source, kind, payload))
    return rt, recorded, delivered, soundscape_updates


class StarAvoidanceStabilityTests(unittest.TestCase):
    def test_thermal_65pct_boundary_oscillation_does_not_flip_110_deg_at_20hz_ko_en(self):
        self.assertEqual(THERMAL_ESCAPE_ENTER_HEAT_PCT, 65.0)
        self.assertEqual(THERMAL_ESCAPE_EXIT_HEAT_PCT, 57.0)

        # Jump 1-like geometry: arrival star slightly right-front, destination ahead-left.
        star_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.65, 0.25, 1.35, 0.42, is_hazard=True),))
        dest_snap = _compass((-0.18, 0.90, -0.39))

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                router = EnhancedBeaconRouter()
                t = 10.0
                # Enter thermal escape cleanly at 65.5%
                sol0 = router.evaluate(
                    dest_snap, radar_snap=star_snap, supercruise=True, speed_text='30.0 km/s',
                    heat_pct=65.5, recent_jump_arrival=True, now_mono=t,
                )
                self.assertTrue(sol0.detour_active)
                self.assertTrue(router._thermal_escape_latched)
                prev_vec = sol0.guided_vector
                max_step_deg = 0.0

                # Oscillate heat_pct 64.5 <-> 65.5 across 40 ticks at 20 Hz (2.0 s)
                for tick in range(1, 41):
                    t += 0.05
                    heat = 64.5 if (tick % 2 == 1) else 65.5
                    sol = router.evaluate(
                        dest_snap, radar_snap=star_snap, supercruise=True, speed_text='30.0 km/s',
                        heat_pct=heat, recent_jump_arrival=False, now_mono=t,
                    )
                    self.assertTrue(sol.detour_active)
                    self.assertTrue(router._thermal_escape_latched)
                    step = _ang_deg(prev_vec, sol.guided_vector)
                    max_step_deg = max(max_step_deg, step)
                    prev_vec = sol.guided_vector

                self.assertLess(max_step_deg, 15.0, f'Expected smooth 20 Hz steering, got {max_step_deg:.1f} deg jump')

                # Still held inside deadband (60.0%)
                router.evaluate(
                    dest_snap, radar_snap=star_snap, supercruise=True, speed_text='30.0 km/s',
                    heat_pct=60.0, recent_jump_arrival=False, now_mono=t + 0.05,
                )
                self.assertTrue(router._thermal_escape_latched)

                # Releases smoothly once heat cools <= 57.0%
                sol_cool = router.evaluate(
                    dest_snap, radar_snap=star_snap, supercruise=True, speed_text='30.0 km/s',
                    heat_pct=57.0, recent_jump_arrival=False, now_mono=t + 0.10,
                )
                self.assertFalse(router._thermal_escape_latched)
                self.assertLess(_ang_deg(prev_vec, sol_cool.guided_vector), 15.0)

    def test_35s_post_jump_window_expiry_holds_active_arrival_detour_smoothly(self):
        router = EnhancedBeaconRouter()
        dest = _compass((0.0, 1.0, 0.0))
        # Arrival star (non-hazard shader, caught by recent_jump_arrival) sitting ahead-left
        sp_front = _sphere(-0.9, -0.2, 2.2, 0.36, is_hazard=False)
        sol_enter = router.evaluate(
            dest, radar_snap=RadarSnapshot(visible=True, spheres=(sp_front,)),
            supercruise=True, speed_text='30.0 km/s', recent_jump_arrival=True, now_mono=25.0,
        )
        self.assertTrue(sol_enter.detour_active)
        self.assertTrue(router._arrival_detour_latched)

        # At t=35.0s recent_jump_arrival drops False while star is still forward-side;
        # latched arrival detour MUST hold smoothly without flapping.
        sp_side = _sphere(-1.8, -0.3, 0.85, 0.36, is_hazard=False)
        prev_v = sol_enter.guided_vector
        for step in range(1, 21):
            sol = router.evaluate(
                dest, radar_snap=RadarSnapshot(visible=True, spheres=(sp_side,)),
                supercruise=True, speed_text='30.0 km/s',
                recent_jump_arrival=(step < 5),
                now_mono=34.8 + step * 0.05,
            )
            self.assertTrue(sol.detour_active)
            self.assertFalse(sol.path_just_cleared)
            self.assertTrue(router._arrival_detour_latched)
            self.assertLess(_ang_deg(prev_v, sol.guided_vector), 15.0)
            prev_v = sol.guided_vector

        # Once star clears genuinely behind for >= 0.75s, path clears ONCE and unlatches.
        sp_behind = _sphere(-0.5, -0.2, -3.2, 0.36, is_hazard=False)
        router.evaluate(
            dest, radar_snap=RadarSnapshot(visible=True, spheres=(sp_behind,)),
            supercruise=True, speed_text='30.0 km/s', recent_jump_arrival=False, now_mono=45.0,
        )
        sol_clear = router.evaluate(
            dest, radar_snap=RadarSnapshot(visible=True, spheres=(sp_behind,)),
            supercruise=True, speed_text='30.0 km/s', recent_jump_arrival=False, now_mono=45.85,
        )
        self.assertFalse(sol_clear.detour_active)
        self.assertTrue(sol_clear.path_just_cleared)
        self.assertFalse(router._arrival_detour_latched)

    def test_committed_tangent_prevents_8s_left_right_side_reversal(self):
        router = EnhancedBeaconRouter()
        # Star nearly dead ahead; destination wobbles slightly left <-> right (tlen ~ 0.16..0.22)
        star_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.5, 0.40, is_hazard=True),))
        sol0 = router.evaluate(
            _compass((-0.20, 0.98, -0.05)),
            radar_snap=star_snap, supercruise=True, speed_text='30.0 km/s',
            recent_jump_arrival=True, now_mono=10.0,
        )
        self.assertTrue(sol0.detour_active)
        initial_x_sign = -1 if sol0.guided_vector[0] < 0 else 1
        self.assertEqual(initial_x_sign, -1)

        # Perturb destination to the opposite side (within small collinear band) over 8+ seconds
        for i in range(1, 20):
            dx = 0.22 if (i % 2 == 1) else -0.18
            sol = router.evaluate(
                _compass((dx, 0.97, -0.05)),
                radar_snap=star_snap, supercruise=True, speed_text='30.0 km/s',
                recent_jump_arrival=True, now_mono=10.0 + i * 0.5,
            )
            self.assertTrue(sol.detour_active)
            cur_x_sign = -1 if sol.guided_vector[0] < 0 else 1
            self.assertEqual(cur_x_sign, initial_x_sign, f'Side flipped at tick {i}: vec={sol.guided_vector}')

    def test_great_circle_arc_prevents_path_clear_detour_ping_pong_ko_en(self):
        # Verify geometry helper directly: nose=(0,1,0) to dest=(0.866,0.5,0) passes right over star at (0.5,0.866,0)
        arc_min = min_angle_on_arc_deg((0.0, 1.0, 0.0), (0.866, 0.5, 0.0), (0.5, 0.866, 0.0))
        self.assertLess(arc_min, 1.0)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                router = EnhancedBeaconRouter()
                # Finteno A-like scenario: pilot turned slightly left past the star edge,
                # so nose is clear of the star, while destination sits on the FAR side across the star!
                star_enter = RadarSnapshot(visible=True, spheres=(_sphere(0.10, 0.0, 1.8, 0.40, is_hazard=True),))
                dest_right = _compass((0.92, 0.39, 0.0))  # ~67 deg right of nose
                sol_in = router.evaluate(
                    dest_right, radar_snap=star_enter, supercruise=True, speed_text='30.0 km/s',
                    now_mono=10.0,
                )
                self.assertTrue(sol_in.detour_active)

                # Star now at 35 deg right-front (outside tight nose angle if not guarded,
                # AND directly on the shortest great-circle arc from nose to destination!)
                star_arc = RadarSnapshot(visible=True, spheres=(_sphere(0.95, 0.0, 1.35, 0.32, is_hazard=True),))
                # Wait > 1.2s (> 0.75s clear timer) — MUST stay in detour, zero premature path_clear!
                for step in range(1, 30):
                    sol_hold = router.evaluate(
                        dest_right, radar_snap=star_arc, supercruise=True, speed_text='30.0 km/s',
                        now_mono=10.5 + step * 0.05,
                    )
                    self.assertTrue(sol_hold.detour_active)
                    self.assertFalse(sol_hold.path_just_cleared)

                # Once star moves well behind (-Z), path clears cleanly ONCE and turning to destination
                # never re-triggers detour_entered.
                star_clear = RadarSnapshot(visible=True, spheres=(_sphere(-0.4, 0.0, -2.5, 0.32, is_hazard=True),))
                router.evaluate(
                    dest_right, radar_snap=star_clear, supercruise=True, speed_text='30.0 km/s',
                    now_mono=15.0,
                )
                sol_clear = router.evaluate(
                    dest_right, radar_snap=star_clear, supercruise=True, speed_text='30.0 km/s',
                    now_mono=15.85,
                )
                self.assertFalse(sol_clear.detour_active)
                self.assertTrue(sol_clear.path_just_cleared)

                sol_turn = router.evaluate(
                    _compass((0.5, 0.866, 0.0)), radar_snap=star_clear, supercruise=True, speed_text='30.0 km/s',
                    now_mono=16.5,
                )
                self.assertFalse(sol_turn.detour_active)
                self.assertFalse(sol_turn.detour_entered)

    def test_hyperspace_start_and_fsd_jump_suppress_turn_countdown_and_drain_speech_ko_en(self):
        star = RadarSnapshot(visible=True, spheres=(_sphere(0.2, 0.0, 1.5, 0.40, is_hazard=True),))
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. StartJump(Hyperspace) resets router, countdown, and drains queued speech
                rt, _rec, delivered, snd = _make_sync_worker(rad_snap=star, fsd_jump=False)
                rt._evaluate_enhanced_beacon(compass_snap=_compass((0.6, 0.8, 0.0)), enqueue_speech=True)
                rt._enhanced_speech_queue.put(('왼쪽으로 30도' if lang == 'ko' else 'Left 30 degrees', 46, 'beacon:countdown:30'))
                rt._reset_enhanced_beacon_state(clear_seamless=False, keep_jump_arrival=False)
                self.assertTrue(rt._enhanced_speech_queue.empty())
                self.assertFalse(rt.enhanced_router.leading_around)

                # 2. Active flight.fsd_jump=True blocks _evaluate_enhanced_beacon and drains _drain_enhanced_speech
                rt_j, _rec_j, delivered_j, snd_j = _make_sync_worker(rad_snap=star, fsd_jump=True)
                rt_j._enhanced_speech_queue.put(('왼쪽으로 30도' if lang == 'ko' else 'Left 30 degrees', 46, 'beacon:countdown:30'))
                sol_j = rt_j._evaluate_enhanced_beacon(compass_snap=_compass((0.6, 0.8, 0.0)), enqueue_speech=True)
                self.assertIsNone(sol_j)
                self.assertTrue(rt_j._enhanced_speech_queue.empty())
                rt_j._drain_enhanced_speech()
                self.assertEqual(delivered_j, [])
                self.assertEqual(snd_j[-1], ())

                # 3. _hyperspace_jump_in_progress=True also blocks even before Status.Flags catches up
                rt_h, _rec_h, delivered_h, _snd_h = _make_sync_worker(rad_snap=star, fsd_jump=False, hyperspace_in_progress=True)
                rt_h._enhanced_speech_queue.put(('왼쪽으로 30도' if lang == 'ko' else 'Left 30 degrees', 46, 'beacon:countdown:30'))
                self.assertIsNone(rt_h._evaluate_enhanced_beacon(compass_snap=_compass((0.6, 0.8, 0.0)), enqueue_speech=True))
                self.assertTrue(rt_h._enhanced_speech_queue.empty())
                self.assertEqual(delivered_h, [])

    def test_safe_scooping_and_star_avoidance_advisor_thermal_hysteresis_ko_en(self):
        star_ahead = RadarSnapshot(visible=True, spheres=(_sphere(0.15, 0.05, 1.8, 0.65, is_hazard=True),))
        dest = _compass((0.0, 1.0, 0.0))

        for lang, ko in (('ko', True), ('en', False)):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Safe scooping immediately releases latched thermal escape; heat>=68% re-engages
                router = EnhancedBeaconRouter()
                sol_hot = router.evaluate(
                    dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
                    scooping=False, heat_pct=66.0, now_mono=10.0,
                )
                self.assertTrue(sol_hot.detour_active)
                self.assertTrue(router._thermal_escape_latched)

                sol_scoop = router.evaluate(
                    dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
                    scooping=True, heat_pct=60.0, now_mono=10.05,
                )
                self.assertFalse(sol_scoop.detour_active)
                self.assertFalse(router._thermal_escape_latched)

                sol_re = router.evaluate(
                    dest, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
                    scooping=True, heat_pct=68.0, now_mono=10.10,
                )
                self.assertTrue(sol_re.detour_active)
                self.assertTrue(router._thermal_escape_latched)

                # 2. StarAvoidanceAdvisor holds caution latch across 67.5 <-> 68.5% until <= 60%
                star_rear = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, -2.5, 0.45, is_hazard=False),))
                adv = StarAvoidanceAdvisor()
                adv.evaluate(star_rear, supercruise=True, heat_pct=68.5, now_mono=20.0, ko=ko)
                self.assertTrue(adv._hot_caution_latched)
                adv.evaluate(star_rear, supercruise=True, heat_pct=64.0, now_mono=20.5, ko=ko)
                self.assertTrue(adv._hot_caution_latched)
                adv.evaluate(star_rear, supercruise=True, heat_pct=60.0, now_mono=21.0, ko=ko)
                self.assertFalse(adv._hot_caution_latched)

                # Critical latch (80% -> holds at 75% -> clears at 72%)
                adv.evaluate(star_rear, supercruise=True, heat_pct=80.5, now_mono=22.0, ko=ko)
                self.assertTrue(adv._hot_critical_latched)
                adv.evaluate(star_rear, supercruise=True, heat_pct=75.0, now_mono=22.5, ko=ko)
                self.assertTrue(adv._hot_critical_latched)
                adv.evaluate(star_rear, supercruise=True, heat_pct=72.0, now_mono=23.0, ko=ko)
                self.assertFalse(adv._hot_critical_latched)

    def test_transition_diagnostics_recorded_on_main_thread_only(self):
        star = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.5, 0.42, is_hazard=True),))
        empty = RadarSnapshot(visible=True)
        dest = _compass((0.0, 1.0, 0.0))

        rt, recorded, _deliv, _snd = _make_sync_worker(rad_snap=star)
        # Background callback must NOT invoke record() directly
        rt._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=False, from_callback=True)
        self.assertEqual(recorded, [])

        # Main thread drains queued transition event cleanly
        rt._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=False, from_callback=False)
        events = [p['event'] for src, kind, p in recorded if src == 'system' and kind == 'enhanced_beacon_transition']
        self.assertIn('detour_enter', events)

        # Clear path emits path_clear transition once
        recorded.clear()
        rt._latest_radar_snap = empty
        rt._latest_radar_snap_mono = time.monotonic()
        rt._last_scanner_picture = None
        rt._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=False, from_callback=False)
        time.sleep(0.01)
        rt.enhanced_router._clear_since_mono = time.monotonic() - 0.80
        rt._evaluate_enhanced_beacon(compass_snap=dest, enqueue_speech=False, from_callback=False)
        events_clear = [p['event'] for src, kind, p in recorded if src == 'system' and kind == 'enhanced_beacon_transition']
        self.assertIn('path_clear', events_clear)

    def test_self_targeted_primary_star_clears_without_deadlock_while_next_hop_detours_ko_en(self):
        wise_nav = ShipNavTargetView(
            locked_target_id=12000,
            system_target_count=149,
            target_name='',
            target_system='',
            target_type_code=1,
            target_type_name='star',
            body_address=5364951042888,
            target_radius_m=153138180.0,
        )
        self.assertTrue(is_self_targeted_star(
            supercruise=True, body_is_planet=False, nav_target=wise_nav,
            body_name='WISE J004945', system_name='WISE J004945', dest_name='',
        ))
        self.assertTrue(is_self_targeted_star(
            supercruise=True, body_is_planet=False,
            nav_target=ShipNavTargetView(locked_target_id=1, target_type_name='star'),
            body_name='Byel Taca', system_name='Byel Taca', dest_name='Byel Taca',
        ))
        self.assertFalse(is_self_targeted_star(
            supercruise=True, body_is_planet=False,
            nav_target=ShipNavTargetView(locked_target_id=2, target_type_name='star_system', target_name='WISE J004945'),
            body_name='Byel Taca', system_name='Byel Taca', dest_name='WISE J004945',
        ))
        self.assertFalse(is_self_targeted_star(
            supercruise=True, body_is_planet=False,
            nav_target=ShipNavTargetView(
                locked_target_id=3, target_type_name='star', target_name='Alpha Centauri B',
                body_address=(2 << 55) | 5364951042888, distance_m=6.0e12,
            ),
            body_name='Alpha Centauri A', system_name='Alpha Centauri', dest_name='Alpha Centauri B',
        ))

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Self-targeted arrival star ahead triggers detour away from star,
                #    then clears cleanly once beneath the belly (WISE J004945 live geometry).
                router = EnhancedBeaconRouter()
                star_ahead = RadarSnapshot(visible=True, spheres=(_sphere(0.0, -0.35, 1.5, 0.42, is_hazard=False),))
                dest_at_star = _compass((0.0, 0.97, -0.23))
                sol_in = router.evaluate(
                    dest_at_star, radar_snap=star_ahead, supercruise=True, speed_text='30.0 km/s',
                    recent_jump_arrival=True, heat_pct=46.0, dest_is_primary_star=True, now_mono=10.0,
                )
                self.assertTrue(sol_in.detour_active)
                self.assertEqual(sol_in.detour_kind, 'hazard_star')
                # Must guide AWAY from the belly star (not pitched down into it)
                self.assertGreater(sol_in.guided_vector[2], -0.1)

                # Radar (Right, Up, Forward) -> Synthizer (-0.19, 0.019, -0.982), off_axis ~88.9 deg, ang_rad ~3.2 deg
                star_belly = RadarSnapshot(visible=True, spheres=(_sphere(-0.19, -0.982, 0.019, 0.056, is_hazard=False),))
                dest_belly = _compass((-0.19, 0.019, -0.982))
                sol_hold = router.evaluate(
                    dest_belly, radar_snap=star_belly, supercruise=True, speed_text='30.0 km/s',
                    recent_jump_arrival=False, heat_pct=22.0, dest_is_primary_star=True, now_mono=11.0,
                )
                self.assertTrue(sol_hold.detour_active)
                self.assertFalse(hasattr(router, '_star_latched'))
                sol_clear = router.evaluate(
                    dest_belly, radar_snap=star_belly, supercruise=True, speed_text='30.0 km/s',
                    recent_jump_arrival=False, heat_pct=22.0, dest_is_primary_star=True, now_mono=11.85,
                )
                self.assertFalse(sol_clear.detour_active)
                self.assertTrue(sol_clear.path_just_cleared)
                self.assertFalse(router._arrival_detour_latched)

                # 2. Entering supercruise with self-targeted star 172 deg behind never detours (Byel Taca).
                router_rear = EnhancedBeaconRouter()
                star_rear = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.14, -1.8, 0.18, is_hazard=False),))
                sol_rear = router_rear.evaluate(
                    _compass((0.0, -0.99, 0.08)), radar_snap=star_rear, supercruise=True,
                    speed_text='30.0 km/s', recent_jump_arrival=False, heat_pct=30.0,
                    dest_is_primary_star=True, now_mono=20.0,
                )
                self.assertFalse(sol_rear.detour_active)
                self.assertFalse(sol_rear.detour_entered)

                # 3. Occluded next-hop hyperspace star system (dest_is_primary_star=False) STILL detours & holds.
                router_hop = EnhancedBeaconRouter()
                hop_star = RadarSnapshot(visible=True, spheres=(_sphere(0.05, 0.0, 1.8, 0.40, is_hazard=True),))
                hop_dest = _compass((0.0, 1.0, 0.0))
                sol_hop = router_hop.evaluate(
                    hop_dest, radar_snap=hop_star, supercruise=True, speed_text='30.0 km/s',
                    dest_is_primary_star=False, now_mono=30.0,
                )
                self.assertTrue(sol_hop.detour_active)
                self.assertEqual(sol_hop.detour_kind, 'hazard_star')
                hop_arc = RadarSnapshot(visible=True, spheres=(_sphere(0.95, 0.0, 1.35, 0.32, is_hazard=True),))
                sol_hop_hold = router_hop.evaluate(
                    _compass((0.92, 0.39, 0.0)), radar_snap=hop_arc, supercruise=True,
                    speed_text='30.0 km/s', dest_is_primary_star=False, now_mono=31.2,
                )
                self.assertTrue(sol_hop_hold.detour_active)
                self.assertFalse(sol_hop_hold.path_just_cleared)

    def test_self_targeted_in_system_star_never_mislabels_as_planet_body(self):
        router = EnhancedBeaconRouter()
        star_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.02, 0.0, 3.0, 0.24, is_hazard=False),))
        sol = router.evaluate(
            _compass((0.0, 1.0, 0.0)), radar_snap=star_snap, supercruise=True,
            speed_text='91.5 km/s', recent_jump_arrival=False, heat_pct=23.0,
            dest_is_primary_star=True, now_mono=10.0,
        )
        self.assertTrue(sol.colliders)
        self.assertEqual(sol.colliders[0].kind, 'hazard_star')
        self.assertNotEqual(sol.detour_kind, 'planet_body')

    def test_supercruise_exit_resets_router_after_impact_sound_and_blocks_false_path_clear_ko_en(self):
        from unittest.mock import patch
        from elite_access import runtime_common as common
        from elite_access.runtime import poll_loop

        star = RadarSnapshot(visible=True, spheres=(_sphere(0.2, 0.0, 1.5, 0.40, is_hazard=True),))

        def _setup_poll_stub(rt, *, payload, locked_drop=False, manual_on=False, seamless_on=True):
            rt.enhanced_router.evaluate(
                _compass((0.0, 1.0, 0.0)), radar_snap=star, supercruise=True,
                speed_text='30.0 km/s', now_mono=10.0,
            )
            rt._manual_beacon_enabled = manual_on
            rt._seamless_beacon_auto_active = seamless_on
            rt._scoop_auto_beacon_active = False
            rt._interdiction_auto_beacon_active = False
            sb_state = {'enabled': True}

            def _set_sb_enabled(val: bool) -> None:
                sb_state['enabled'] = bool(val)
                rt.spatial_beacon.enabled = bool(val)

            rt.spatial_beacon = SimpleNamespace(
                enabled=True,
                set_duck_scale=lambda _s: None,
                set_enabled=_set_sb_enabled,
                update_compass=lambda _snap, suppress_lock_chime=False: None,
            )
            rt.compass_align = SimpleNamespace(
                set_enabled=lambda _v: None,
                update_context=lambda **_kw: None,
                update_compass=lambda _snap: None,
            )
            call_order: list[str] = []
            orig_reset = rt._reset_enhanced_beacon_state
            rt._play_collider_impact = lambda **_kw: call_order.append('impact')

            def _spy_reset(**kw):
                call_order.append(f"reset:{kw.get('clear_seamless')}:{kw.get('keep_jump_arrival')}")
                return orig_reset(**kw)

            rt._reset_enhanced_beacon_state = _spy_reset
            rt.state = {'product_running': True, 'input_observer': {}}
            rt.install = {'executable': 'fake.exe', 'build_id': 'b'}
            rt.signature = 'sig'
            rt.retained_game = lambda: {'status': 'running'}
            rt.poll_acquisition = lambda: None
            rt._announce_access_limits = lambda _r: None
            rt._is_managed_ui_provider = lambda _p: False
            rt._drain_current_menu_records = lambda: None
            rt.refresh_speech = lambda: None
            rt.hotkey_commands = queue.SimpleQueue()
            rt.controller = SimpleNamespace(consume_official=lambda _e, _i: [])
            rt.flight_monitor = SimpleNamespace(on_flight_mode_event=lambda _k: None, on_station_drop=lambda _n: None)
            rt.provider = SimpleNamespace(status=lambda: {}, poll=lambda: [])
            rt._release_fsd_charge_gap_hold = lambda _k: None
            rt._poll_companions = lambda _n: None
            rt._drain_pending_settings = lambda: None
            rt._sync_dashboard_context = lambda: None
            rt._poll_dashboard = lambda: None
            rt._poll_collision_monitor = lambda: None
            rt._poll_radar_monitor = lambda: None
            rt._poll_ship_computer_monitor = lambda: None
            rt._poll_flight_monitor = lambda: None
            rt._poll_attitude_monitor = lambda: None
            rt._poll_docking_monitor = lambda: None
            rt._poll_fss_speech = lambda: None
            rt._poll_combat_survival_monitor = lambda: None
            rt._poll_combat_tactical_monitor = lambda: None
            rt._poll_escape_aligned = lambda: None
            rt._poll_post_jump_complete = lambda: None
            rt._poll_compass_angle_whisper = lambda: None
            rt._last_sc_destination_drop = locked_drop
            rt._pending_jump_star_class = None

            class _StubReader:
                reader_run_id = 'r1'
                def __init__(self, samples): self._samples = samples
                def poll_samples(self, **_kw):
                    out = list(self._samples); self._samples.clear(); return out
                def drain_diagnostics(self): return []

            rt.readers = [
                ('journal', _StubReader([{'payload': payload}])),
                ('status', _StubReader([])),
            ]
            return call_order

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Emergency star drop clears auto-enabled seamless beacon and blocks stale sc=True thermal latch.
                rt, recorded, _deliv, _snd = _make_sync_worker(rad_snap=star, supercruise=True)
                call_order = _setup_poll_stub(
                    rt,
                    payload={'event': 'SupercruiseExit', 'Body': 'George Pantazis A', 'BodyID': 1, 'BodyType': 'Star', 'SystemAddress': 2832631599826},
                    locked_drop=False,
                    manual_on=False,
                    seamless_on=True,
                )
                with patch.object(common, 'executable_signature', return_value='sig'), \
                     patch.object(poll_loop, 'ordered_official_batch', side_effect=lambda s, d, **k: [('sample', x) for x in s]), \
                     patch.object(poll_loop, 'append_official_sample', side_effect=lambda rec, it, **k: {'kind': it['payload']['event'], 'payload': it['payload']}):
                    rt.poll(_owner_verified=True)

                self.assertEqual(call_order, ['impact', 'reset:True:False'])
                self.assertFalse(rt.enhanced_router.leading_around)
                self.assertFalse(rt._seamless_beacon_auto_active)
                self.assertFalse(rt.spatial_beacon.enabled)
                self.assertTrue(rt._enhanced_speech_queue.empty())
                self.assertEqual(rt._current_star_body_id, 1)
                self.assertEqual(rt._current_star_body_name, 'George Pantazis A')
                self.assertEqual(rt._current_system_address, 2832631599826)

                # Stale Status.Flags supercruise=True + heat=72% right after SupercruiseExit must NOT thermal_enter.
                recorded.clear()
                rt._fresh_heat_pct = lambda: 72.0
                rt._latest_radar_snap = star
                rt._latest_radar_snap_mono = time.monotonic()
                sol_grace = rt._evaluate_enhanced_beacon(compass_snap=_compass((0.0, 1.0, 0.0)), enqueue_speech=True)
                self.assertIsNotNone(sol_grace)
                self.assertFalse(sol_grace.path_just_cleared)
                self.assertFalse(rt.enhanced_router._thermal_escape_latched)
                events = [p['event'] for src, kind, p in recorded if src == 'system' and kind == 'enhanced_beacon_transition']
                self.assertNotIn('path_clear', events)
                self.assertNotIn('thermal_enter', events)

                # 2. Locked station drop preserves seamless auto-enabled beacon (reset:False:False).
                rt_st, _rec_st, _deliv_st, _snd_st = _make_sync_worker(rad_snap=star, supercruise=True)
                call_order_st = _setup_poll_stub(
                    rt_st,
                    payload={'event': 'SupercruiseExit', 'Body': 'Zamka Platform', 'BodyType': 'Station'},
                    locked_drop=True,
                    manual_on=False,
                    seamless_on=True,
                )
                with patch.object(common, 'executable_signature', return_value='sig'), \
                     patch.object(poll_loop, 'ordered_official_batch', side_effect=lambda s, d, **k: [('sample', x) for x in s]), \
                     patch.object(poll_loop, 'append_official_sample', side_effect=lambda rec, it, **k: {'kind': it['payload']['event'], 'payload': it['payload']}):
                    rt_st.poll(_owner_verified=True)
                self.assertEqual(call_order_st, ['reset:False:False'])
                self.assertTrue(rt_st._seamless_beacon_auto_active)
                self.assertTrue(rt_st.spatial_beacon.enabled)

                # 3. Emergency star drop with manual beacon ON preserves manual beacon.
                rt_man, _rec_man, _deliv_man, _snd_man = _make_sync_worker(rad_snap=star, supercruise=True)
                call_order_man = _setup_poll_stub(
                    rt_man,
                    payload={'event': 'SupercruiseExit', 'Body': 'George Pantazis A', 'BodyID': 1, 'BodyType': 'Star'},
                    locked_drop=False,
                    manual_on=True,
                    seamless_on=False,
                )
                with patch.object(common, 'executable_signature', return_value='sig'), \
                     patch.object(poll_loop, 'ordered_official_batch', side_effect=lambda s, d, **k: [('sample', x) for x in s]), \
                     patch.object(poll_loop, 'append_official_sample', side_effect=lambda rec, it, **k: {'kind': it['payload']['event'], 'payload': it['payload']}):
                    rt_man.poll(_owner_verified=True)
                self.assertEqual(call_order_man, ['impact', 'reset:True:False'])
                self.assertTrue(rt_man._manual_beacon_enabled)
                self.assertTrue(rt_man.spatial_beacon.enabled)

    def test_binary_primary_star_body_id_1_and_hud_target_name_prevent_false_planet_detour_ko_en(self):
        sys_addr = 2832631599826
        star_a_addr = (1 << 55) | sys_addr
        star_b_addr = (2 << 55) | sys_addr
        nav_a_blank = ShipNavTargetView(target_type_code=1, target_type_name='star', target_name='', body_address=star_a_addr)
        nav_b_far = ShipNavTargetView(
            target_type_code=1, target_type_name='star', target_name='George Pantazis B',
            body_address=star_b_addr, distance_m=4544.0 * 299_792_458.0,
        )
        nav_hop = ShipNavTargetView(target_type_code=0, target_type_name='star_system', target_name='LP 467-16')
        nav_other_sys = ShipNavTargetView(
            target_type_code=1, target_type_name='star', target_name='',
            body_address=(1 << 55) | 999999999,
        )

        self.assertTrue(is_self_targeted_star(
            supercruise=True, body_is_planet=False, nav_target=nav_a_blank,
            system_name='George Pantazis', current_star_bid=1, current_star_name='George Pantazis A',
            current_system_address=sys_addr,
        ))
        self.assertTrue(is_self_targeted_star(
            supercruise=True, body_is_planet=False, nav_target=nav_a_blank,
            system_name='George Pantazis', dest_name='George Pantazis A',
        ))
        self.assertFalse(is_self_targeted_star(
            supercruise=True, body_is_planet=False, nav_target=nav_b_far,
            system_name='George Pantazis', current_star_bid=1, current_star_name='George Pantazis A',
            current_system_address=sys_addr,
        ))
        self.assertFalse(is_self_targeted_star(
            supercruise=True, body_is_planet=False, nav_target=nav_hop,
            system_name='George Pantazis', current_star_bid=1, current_star_name='George Pantazis A',
            current_system_address=sys_addr,
        ))
        self.assertFalse(is_self_targeted_star(
            supercruise=True, body_is_planet=False, nav_target=nav_other_sys,
            system_name='George Pantazis', current_star_bid=1, current_star_name='George Pantazis A',
            current_system_address=sys_addr,
        ))

        # Re-entering supercruise with binary primary star 176 deg behind must NOT trigger planet_body detour.
        star_rear = RadarSnapshot(visible=True, spheres=(_sphere(0.05, 0.08, -1.8, 0.18, is_hazard=False),))
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                rt, recorded, _deliv, _snd = _make_sync_worker(rad_snap=star_rear, supercruise=True)
                rt._last_fsd_jump_arrival_mono = -1e9
                rt._current_star_body_id = 1
                rt._current_star_body_name = 'George Pantazis A'
                rt._current_system_address = sys_addr
                rt._latest_ship_state_snapshot = lambda: SimpleNamespace(
                    physics=None, nav_target=nav_a_blank, best_speed_m_s=30_000.0,
                )
                rt._fresh_hud_target_meta = lambda **_kw: ('George Pantazis A', '2.37Ls')
                sol = rt._evaluate_enhanced_beacon(compass_snap=_compass((0.02, -0.998, 0.05)), enqueue_speech=True)
                self.assertIsNotNone(sol)
                self.assertFalse(sol.detour_active)
                self.assertNotEqual(sol.detour_kind, 'planet_body')
                events = [p['event'] for src, kind, p in recorded if src == 'system' and kind == 'enhanced_beacon_transition']
                self.assertNotIn('detour_enter', events)

    def test_peaceful_normal_space_ignores_unlocked_neutral_armed_npcs_and_preserves_hysteresis_ko_en(self):
        from native.hubs.ship_state.bridges.radar import RadarBlip
        from elite_access.runtime.radar_compass import RadarCompassMixin

        class _StubRadarRt(RadarCompassMixin):
            def __init__(self, *, sc=False, hardpoints=False, in_danger=False):
                self._manual_beacon_enabled = True
                self._seamless_beacon_auto_active = False
                self._cached_flight_flags = {
                    'supercruise': sc, 'fsd_jump': False, 'glide_mode': False,
                    'docked': False, 'landed': False, 'interdicted': False,
                    'cargo_scoop': False, 'hardpoints': hardpoints, 'in_danger': in_danger,
                }
                self._cached_supercruise_active = sc
                self._cached_combat_context_active = bool(hardpoints or in_danger)
                self._latest_radar_snap = None
                self._latest_radar_snap_mono = 0.0
                self._latest_radar_target_pos = None
                self._latest_radar_target_mono = 0.0
                self._last_radar_contact_sig = None

        neutral = RadarBlip(
            shape='cube', hollow=False, hardpoints=False, targeted=False,
            affiliation='neutral_orange', x=0.0, y=0.25, z=0.95,
            rgba=(1.0, 0.5, 0.0, 1.0), distance_norm=0.98, clock=12, elevation='level',
        )
        armed = RadarBlip(
            shape='pyramid', hollow=False, hardpoints=True, targeted=False,
            affiliation='armed_orange', x=0.85, y=0.0, z=-0.50,
            rgba=(1.0, 0.4, 0.0, 1.0), distance_norm=0.99, clock=4, elevation='level',
        )
        hostile = RadarBlip(
            shape='pyramid', hollow=False, hardpoints=True, targeted=False,
            affiliation='hostile_red', x=-0.50, y=0.0, z=0.86,
            rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=0.99, clock=10, elevation='level',
        )
        inactive_cmp = CompassSnapshot(active=False, in_front=False, prev_dir=0, validated=True, source='compass')

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # Peaceful normal space: unlocked neutral/armed NPCs must NOT hijack the beacon.
                rt_peace = _StubRadarRt(sc=False, hardpoints=False, in_danger=False)
                rt_peace._latest_radar_snap = RadarSnapshot(visible=True, blips=(neutral, armed))
                rt_peace._latest_radar_snap_mono = time.monotonic()
                self.assertIsNone(rt_peace._build_radar_contact_compass_snapshot())
                self.assertIs(rt_peace._resolve_live_compass_snapshot(inactive_cmp), inactive_cmp)

                # Hostile red ship in normal space STILL tracks and keeps hysteresis across a 1-frame None read.
                rt_peace._latest_radar_snap = RadarSnapshot(visible=True, blips=(neutral, hostile))
                cs_h = rt_peace._build_radar_contact_compass_snapshot()
                self.assertIsNotNone(cs_h)
                self.assertEqual(cs_h.source, 'radar_contact')
                saved_sig = rt_peace._last_radar_contact_sig
                self.assertIsNotNone(saved_sig)
                rt_peace._latest_radar_snap = None
                self.assertIsNone(rt_peace._build_radar_contact_compass_snapshot())
                self.assertEqual(rt_peace._last_radar_contact_sig, saved_sig)

                # Active combat (hardpoints out): unlocked armed ship STILL tracks.
                rt_combat = _StubRadarRt(sc=False, hardpoints=True, in_danger=False)
                rt_combat._latest_radar_snap = RadarSnapshot(visible=True, blips=(armed,))
                rt_combat._latest_radar_snap_mono = time.monotonic()
                cs_a = rt_combat._build_radar_contact_compass_snapshot()
                self.assertIsNotNone(cs_a)
                self.assertEqual(cs_a.source, 'radar_contact')

    def test_post_jump_auto_arrival_star_and_planet_suppressed_after_path_clear_ko_en(self):
        from dataclasses import replace as dc_replace
        from unittest.mock import patch
        from elite_access import runtime_common as common
        from elite_access.runtime import poll_loop

        wise_sys = 5364951042888
        wise_payload = {
            'event': 'FSDJump', 'StarSystem': 'WISE J004945', 'SystemAddress': wise_sys,
            'Body': 'WISE J004945', 'BodyID': 0, 'BodyType': 'Star',
        }
        planet_payload = {
            'event': 'FSDJump', 'StarSystem': 'Alpha Primary', 'SystemAddress': 99887766,
            'Body': 'Alpha Primary', 'BodyID': 0, 'BodyType': 'Planet',
        }
        star_ahead = RadarSnapshot(visible=True, spheres=(_sphere(-0.5, 0.2, 2.2, 0.38, is_hazard=True),))
        star_behind = RadarSnapshot(visible=True, spheres=(_sphere(-0.2, 0.0, -3.5, 0.28, is_hazard=False),))
        rear_cmp = _compass((0.88, -0.32, 0.36))
        nav_wise = ShipNavTargetView(
            locked_target_id=10, system_target_count=20, target_name='WISE J004945',
            target_type_code=1, target_type_name='star', body_address=wise_sys,
        )
        nav_planet = ShipNavTargetView(
            locked_target_id=10, system_target_count=20, target_name='Alpha Primary',
            target_type_code=2, target_type_name='planet', body_address=99887766,
        )

        for lang in ('ko', 'en'):
            for case_name, payload, nav_t, exp_no_dest, exp_clear in (
                (
                    'star', wise_payload, nav_wise,
                    ('선택된 목적지 없음' if lang == 'ko' else 'No destination selected'),
                    ('경로 개방' if lang == 'ko' else 'Path clear'),
                ),
                (
                    'planet', planet_payload, nav_planet,
                    ('선택된 목적지 없음' if lang == 'ko' else 'No destination selected'),
                    ('경로 개방' if lang == 'ko' else 'Path clear'),
                ),
            ):
                with self.subTest(lang=lang, case=case_name), use_language(lang):
                    rt, recorded, _deliv, _snd = _make_sync_worker(rad_snap=star_ahead, supercruise=True)
                    rt._arrival_auto_target = build_arrival_auto_target(payload, now_mono=time.monotonic())
                    rt._cached_status_dest = (False, None)
                    rt._status_json_path = None
                    rt._latest_ship_state_snapshot = lambda nt=nav_t: SimpleNamespace(
                        physics=None, nav_target=nt, best_speed_m_s=30_000.0,
                    )
                    beacon_seen: list = []
                    align_seen: list = []
                    rt.spatial_beacon = SimpleNamespace(
                        enabled=True,
                        set_duck_scale=lambda _s: None,
                        update_compass=lambda s, suppress_lock_chime=False: beacon_seen.append(s),
                    )
                    rt.compass_align = SimpleNamespace(
                        update_context=lambda **_kw: None,
                        update_compass=lambda s: align_seen.append(s),
                    )
                    # 1. Filtered raw compass is inactive, tagged auto_arrival_suppressed.
                    filtered = rt._resolve_live_compass_snapshot(rear_cmp, allow_radar_fallback=False)
                    self.assertFalse(filtered.active)
                    self.assertEqual(filtered.source, 'auto_arrival_suppressed')

                    # 2. While star is ahead, detour STILL activates and guides away.
                    sol_detour = rt._evaluate_enhanced_beacon(compass_snap=filtered, enqueue_speech=True)
                    self.assertTrue(sol_detour.detour_active)
                    self.assertEqual(sol_detour.detour_kind, 'hazard_star')
                    self.assertIsNotNone(sol_detour.guided_snapshot)
                    self.assertTrue(sol_detour.guided_snapshot.active)
                    self.assertTrue(beacon_seen[-1].active)

                    # 3. Once star clears behind, detour exits cleanly (path_just_cleared) and beacon silences!
                    rt._latest_radar_snap = star_behind
                    rt._latest_radar_snap_mono = time.monotonic()
                    beacon_seen.clear()
                    align_seen.clear()
                    sol_clear = rt._evaluate_enhanced_beacon(compass_snap=filtered, enqueue_speech=True)
                    self.assertFalse(sol_clear.detour_active)
                    self.assertTrue(sol_clear.path_just_cleared)
                    self.assertIsNotNone(sol_clear.guided_snapshot)
                    self.assertFalse(sol_clear.guided_snapshot.active)
                    self.assertEqual(sol_clear.guided_snapshot.source, 'auto_arrival_suppressed')
                    self.assertFalse(beacon_seen[-1].active)
                    self.assertFalse(align_seen[-1].active)

                    queued = []
                    while not rt._enhanced_speech_queue.empty():
                        queued.append(rt._enhanced_speech_queue.get_nowait())
                    self.assertTrue(any(exp_clear in item[0] for item in queued), msg=queued)
                    self.assertEqual(format_turn_directive(filtered), exp_no_dest)

                    # 4. FlightStateMonitor must NOT emit sc_receding for the auto-retained arrival body.
                    fm = FlightStateMonitor()
                    self.assertTrue(rt._is_arrival_auto_target_suppressed(from_callback=False))
                    for d_txt in ('0.60Ls', '0.86Ls', '1.10Ls'):
                        hud = HudTelemetrySnapshot(
                            speed_text='0.50c', target_name=payload['Body'],
                            target_distance=d_txt, cruise_distance=d_txt, validated=True,
                        )
                        alerts = fm.update(
                            hud, supercruise=True, docked=False, compass_snap=rear_cmp,
                            suppress_destination_approach=True,
                        )
                        self.assertFalse(any(k == 'flight:sc_receding' for _t, _p, k in alerts), msg=alerts)

                    # 5. Manual NavRouteClear mid-jump MUST NOT clear _arrival_auto_target, while FSDJump arms it.
                    rt_poll, _rec_p, _del_p, _snd_p = _make_sync_worker(rad_snap=star_ahead, supercruise=True)
                    rt_poll._arrival_auto_target = build_arrival_auto_target(wise_payload, now_mono=time.monotonic())
                    rt_poll.install = {'executable': 'fake.exe'}
                    rt_poll.signature = 'sig'
                    rt_poll.context = None
                    rt_poll.state = {'product_running': True, 'menus': {}}
                    rt_poll.input_observer = None
                    rt_poll._input_exit_transition = lambda: None
                    rt_poll.retained_game = lambda: {'status': 'running'}
                    rt_poll.poll_acquisition = lambda: None
                    rt_poll._announce_access_limits = lambda _r: None
                    rt_poll._drain_current_menu_records = lambda: None
                    rt_poll.refresh_speech = lambda: None
                    rt_poll.hotkey_commands = queue.SimpleQueue()
                    rt_poll.controller = SimpleNamespace(consume_official=lambda _e, _i: [])
                    rt_poll.flight_monitor = SimpleNamespace(on_flight_mode_event=lambda _k: None, on_station_drop=lambda _n: None)
                    rt_poll.provider = SimpleNamespace(status=lambda: {}, poll=lambda: [])
                    for attr in (
                        '_release_fsd_charge_gap_hold', '_poll_companions', '_drain_pending_settings',
                        '_sync_dashboard_context', '_poll_dashboard', '_poll_collision_monitor',
                        '_poll_radar_monitor', '_poll_ship_computer_monitor', '_poll_flight_monitor',
                        '_poll_attitude_monitor', '_poll_docking_monitor', '_poll_fss_speech',
                        '_poll_combat_survival_monitor', '_poll_combat_tactical_monitor',
                        '_poll_escape_aligned', '_poll_post_jump_complete', '_poll_compass_angle_whisper',
                    ):
                        setattr(rt_poll, attr, lambda *_a, **_k: None)

                    class _StubReader:
                        reader_run_id = 'r1'
                        def __init__(self, samples): self._samples = samples
                        def poll_samples(self, **_kw):
                            out = list(self._samples); self._samples.clear(); return out
                        def drain_diagnostics(self): return []

                    rt_poll.readers = [
                        ('journal', _StubReader([{'payload': {'event': 'NavRouteClear'}}])),
                        ('status', _StubReader([])),
                    ]
                    with patch.object(common, 'executable_signature', return_value='sig'), \
                         patch.object(poll_loop, 'ordered_official_batch', side_effect=lambda s, d, **k: [('sample', x) for x in s]), \
                         patch.object(poll_loop, 'append_official_sample', side_effect=lambda rec, it, **k: {'kind': it['payload']['event'], 'payload': it['payload']}):
                        rt_poll.poll(_owner_verified=True)
                    self.assertIsNotNone(rt_poll._arrival_auto_target)

                    # FSDTarget for next hop disarms it immediately.
                    rt_poll.readers = [
                        ('journal', _StubReader([{'payload': {'event': 'FSDTarget', 'Name': 'LP 467-16', 'SystemAddress': 5068732507553}}])),
                        ('status', _StubReader([])),
                    ]
                    with patch.object(common, 'executable_signature', return_value='sig'), \
                         patch.object(poll_loop, 'ordered_official_batch', side_effect=lambda s, d, **k: [('sample', x) for x in s]), \
                         patch.object(poll_loop, 'append_official_sample', side_effect=lambda rec, it, **k: {'kind': it['payload']['event'], 'payload': it['payload']}):
                        rt_poll.poll(_owner_verified=True)
                    self.assertIsNone(rt_poll._arrival_auto_target)

    def test_post_jump_auto_arrival_manual_lock_recovery_and_safety_exclusions(self):
        from dataclasses import replace as dc_replace
        wise_sys = 5364951042888
        gp_sys = 2832631599826
        wise_state = build_arrival_auto_target({
            'StarSystem': 'WISE J004945', 'SystemAddress': wise_sys,
            'Body': 'WISE J004945', 'BodyID': 0, 'BodyType': 'Star',
        }, now_mono=10.0)
        gp_state = build_arrival_auto_target({
            'StarSystem': 'George Pantazis', 'SystemAddress': gp_sys,
            'Body': 'George Pantazis A', 'BodyID': 1, 'BodyType': 'Star',
        }, now_mono=10.0)
        orange_cmp = _compass((0.8, 0.5, 0.2))
        cyan_esc = dc_replace(orange_cmp, prev_dir=2)
        cyan_esc_rear = dc_replace(orange_cmp, prev_dir=4)
        inactive_cmp = CompassSnapshot(active=False, in_front=False, prev_dir=0, validated=True, source='compass')
        nav_wise = ShipNavTargetView(
            locked_target_id=1, system_target_count=20, target_name='WISE J004945',
            target_type_code=1, target_type_name='star', body_address=wise_sys,
        )

        # 1. Multi-hop next-hop star_system is NOT suppressed and disarms immediately.
        nav_hop = ShipNavTargetView(
            locked_target_id=2, system_target_count=20, target_name='LP 467-16',
            target_type_code=0, target_type_name='star_system', body_address=5068732507553,
        )
        self.assertEqual(
            evaluate_arrival_auto_target_suppression(wise_state, compass_snap=orange_cmp, nav_target=nav_hop, now_mono=11.0),
            (False, False, None),
        )

        # 2. Selecting another in-system destination (Starbase 1) disarms immediately so re-locking arrival star works.
        nav_station = ShipNavTargetView(
            locked_target_id=3, system_target_count=20, target_name='Starbase 1',
            target_type_code=8, target_type_name='starport', body_address=(5 << 55) | wise_sys,
        )
        sup_c, sup_a, nxt = evaluate_arrival_auto_target_suppression(
            wise_state, compass_snap=orange_cmp, nav_target=nav_station, now_mono=12.0,
        )
        self.assertEqual((sup_c, sup_a, nxt), (False, False, None))
        # After disarm, manual re-lock of WISE J004945 is NOT suppressed.
        self.assertEqual(
            evaluate_arrival_auto_target_suppression(nxt, compass_snap=orange_cmp, nav_target=nav_wise, now_mono=20.0),
            (False, False, None),
        )

        # 3. Unlocking (nav_target cleared) disarms immediately once seen_auto_lock or after settle age.
        nav_cleared = ShipNavTargetView(locked_target_id=-1, system_target_count=20, target_name='')
        _, _, seen_state = evaluate_arrival_auto_target_suppression(
            wise_state, compass_snap=orange_cmp, nav_target=nav_wise, now_mono=11.0,
        )
        self.assertTrue(seen_state['seen_auto_lock'])
        self.assertEqual(
            evaluate_arrival_auto_target_suppression(seen_state, compass_snap=inactive_cmp, nav_target=nav_cleared, now_mono=12.0),
            (False, False, None),
        )
        # George Pantazis A (cleared on arrival): disarms after settle grace so manual lock works.
        self.assertEqual(
            evaluate_arrival_auto_target_suppression(gp_state, compass_snap=inactive_cmp, nav_target=nav_cleared, now_mono=13.0),
            (False, False, None),
        )

        # 4. Supercruise Assist engagement disarms immediately.
        self.assertEqual(
            evaluate_arrival_auto_target_suppression(wise_state, compass_snap=orange_cmp, supercruise_assist=True, nav_target=nav_wise, now_mono=12.0),
            (False, False, None),
        )

        # 5. Targeting an NPC ship (HUD target name only) must NOT disarm while Status.json holds WISE J004945.
        sup_c_npc, sup_a_npc, nxt_npc = evaluate_arrival_auto_target_suppression(
            wise_state, compass_snap=orange_cmp,
            status_dest={'System': wise_sys, 'Body': 0, 'Name': 'WISE J004945'}, status_dest_known=True,
            hud_target_name='System Authority Vessel', now_mono=12.0,
        )
        self.assertTrue(sup_c_npc)
        self.assertTrue(sup_a_npc)
        self.assertIsNotNone(nxt_npc)

        # 6. Safety exclusions: cyan Escape Vector (prev_dir 2/4), escape_align_active, interdicted, non-compass sources.
        for label, kw in (
            ('cyan_front', dict(compass_snap=cyan_esc)),
            ('cyan_rear', dict(compass_snap=cyan_esc_rear)),
            ('escape_align', dict(compass_snap=orange_cmp, escape_align_active=True)),
            ('interdicted', dict(compass_snap=orange_cmp, interdicted=True)),
            ('cargo_scoop', dict(compass_snap=dc_replace(orange_cmp, source='cargo_scoop'))),
            ('location_pointer', dict(compass_snap=dc_replace(orange_cmp, source='location_pointer'))),
            ('radar_target', dict(compass_snap=dc_replace(orange_cmp, source='radar_target'))),
            ('radar_contact', dict(compass_snap=dc_replace(orange_cmp, source='radar_contact'))),
        ):
            with self.subTest(exclusion=label):
                sc_flag, _sa, _ns = evaluate_arrival_auto_target_suppression(
                    wise_state, nav_target=nav_wise, now_mono=12.0, **kw,
                )
                self.assertFalse(sc_flag)


if __name__ == '__main__':
    unittest.main()
