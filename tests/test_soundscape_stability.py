"""Offline KO/EN regression tests for star/planet soundscape stability, DSP assets, and QA follow-ups."""
from __future__ import annotations

import math
import queue
import struct
import threading
import time
from types import SimpleNamespace
import unittest
import wave

from elite_access.enhanced_beacon import (
    ASSETS_DIR,
    ColliderPoint,
    ColliderSoundscapeEngine,
    DETOUR_WARNING_COOLDOWN_S,
    EnhancedBeaconRouter,
    TurnCountdownMonitor,
    load_soundscape_wav_bytes,
    resolve_intentional_body_lock,
)
from elite_access.enhanced_beacon.geometry import compute_supercruise_collider_gain_pitch
from elite_access.enhanced_beacon.soundscape import SynthizerSoundscapeBackend
from elite_access.i18n import use_language
from elite_access.runtime import ProductWorker
from elite_access.star_avoidance import StarAvoidanceAdvisor
from native.hubs.ship_state.bridges.radar import RadarSnapshot, RadarSphere, compute_star_escape_vector
from native.hubs.scaleform.models import CompassSnapshot
from native.hubs.ship_state.views import ShipNavTargetView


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


class _RecordingBackend:
    def __init__(self, *, wav_assets: dict[str, bytes], max_emitters: int) -> None:
        self.wav_assets = wav_assets
        self.max_emitters = max_emitters
        self.history: list[dict[int, tuple[str | None, tuple[float, float, float], float, float]]] = []
        self.latest: dict[int, tuple[str | None, tuple[float, float, float], float, float]] = {}
        self.oneshots: list[tuple[str, tuple[float, float, float], float]] = []
        self.reap_calls = 0
        self.closed = False

    def set_emitter(self, slot_idx, kind, position, gain, pitch_bend) -> None:
        self.latest[slot_idx] = (kind, position, gain, pitch_bend)
        if slot_idx == self.max_emitters - 1:
            self.history.append(dict(self.latest))

    def play_oneshot(self, kind, position, gain) -> None:
        self.oneshots.append((kind, position, gain))

    def reap_oneshots(self) -> bool:
        self.reap_calls += 1
        return False

    def close(self) -> None:
        self.closed = True


class _FakeSynthVal:
    def __init__(self, initial=None):
        self.value = initial


class _FakeSynthSource:
    def __init__(self, log: list):
        self._log = log
        self.gain = _FakeGainProxy(log)
        self.position = _FakeSynthVal((0.0, 1.0, 0.0))
        self.distance_model = _FakeSynthVal(None)

    def remove_generator(self, gen):
        self._log.append(('remove_gen', gen))

    def add_generator(self, gen):
        self._log.append(('add_gen', gen))

    def dec_ref(self):
        pass


class _FakeGainProxy:
    def __init__(self, log: list):
        self._log = log
        self._val = 0.0

    @property
    def value(self):
        return self._val

    @value.setter
    def value(self, v):
        self._val = v
        self._log.append(('gain', v))


class _FakeSynthGen:
    def __init__(self):
        self.buffer = _FakeSynthVal(None)
        self.looping = _FakeSynthVal(False)
        self.pitch_bend = _FakeSynthVal(1.0)

    def dec_ref(self):
        pass


class SoundscapeStabilityTests(unittest.TestCase):
    def test_star_stays_hazard_star_near_star_and_distant_planet_stays_planet_body(self):
        router = EnhancedBeaconRouter()
        dest_away = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        # Non-red-hazard star outside 35s post-jump window (e.g. after emergency drop re-entry)
        non_hazard_star = RadarSnapshot(visible=True, spheres=(_sphere(-0.4, 0.0, 2.2, 0.35, is_hazard=False),))

        sol_star = router.evaluate(
            dest_away,
            radar_snap=non_hazard_star,
            supercruise=True,
            body_is_planet=False,
            recent_jump_arrival=False,
            near_star=True,
            heat_pct=52.0,
            now_mono=10.0,
        )
        self.assertEqual(len(sol_star.colliders), 1)
        self.assertEqual(sol_star.colliders[0].kind, 'hazard_star')

        # Heat crossing 65% keeps exact same hazard_star kind (no planet->star flip)
        sol_hot = router.evaluate(
            dest_away,
            radar_snap=non_hazard_star,
            supercruise=True,
            body_is_planet=False,
            recent_jump_arrival=False,
            near_star=True,
            heat_pct=66.0,
            now_mono=10.2,
        )
        self.assertEqual(sol_hot.colliders[0].kind, 'hazard_star')

        # Fresh router far from star (near_star=False) classifies gas giant/planet as planet_body
        router_planet = EnhancedBeaconRouter()
        sol_planet = router_planet.evaluate(
            dest_away,
            radar_snap=non_hazard_star,
            supercruise=True,
            body_is_planet=False,
            recent_jump_arrival=False,
            near_star=False,
            heat_pct=30.0,
            now_mono=100.0,
        )
        self.assertEqual(sol_planet.colliders[0].kind, 'planet_body')

    def test_gain_curve_is_continuous_at_threshold_and_monotonic(self):
        # planet_body ramps smoothly from 0.08 at threat=0.18 (no 0 -> 0.62 pop-in cliff)
        g_enter, _ = compute_supercruise_collider_gain_pitch(0.18, safe_scooping=False, kind='planet_body')
        g_mid, _ = compute_supercruise_collider_gain_pitch(0.50, safe_scooping=False, kind='planet_body')
        g_high, _ = compute_supercruise_collider_gain_pitch(0.90, safe_scooping=False, kind='planet_body')
        g_max, _ = compute_supercruise_collider_gain_pitch(1.00, safe_scooping=False, kind='planet_body')
        self.assertLessEqual(g_enter, 0.15)
        self.assertGreater(g_mid, g_enter)
        self.assertGreater(g_high, g_mid)
        self.assertGreaterEqual(g_high, 0.90)
        self.assertAlmostEqual(g_max, 1.0, places=3)

        # hazard_star preserves audited audible floor across 90/rear sweeps
        g_star_low, _ = compute_supercruise_collider_gain_pitch(0.25, safe_scooping=False, kind='hazard_star')
        self.assertGreaterEqual(g_star_low * 0.72, 0.42)

        g_scoop, p_scoop = compute_supercruise_collider_gain_pitch(0.25, safe_scooping=True, kind='hazard_star')
        self.assertGreaterEqual(g_scoop, 0.24)
        self.assertLessEqual(g_scoop, 0.42)
        self.assertEqual(p_scoop, 0.95)

    def test_slot_identity_persists_across_reordering_and_kind_swap_crossfades_through_zero(self):
        created: list[_RecordingBackend] = []
        eng = ColliderSoundscapeEngine(
            enabled=True,
            start_thread=False,
            backend_factory=lambda *, wav_assets, max_emitters: (
                created.append(_RecordingBackend(wav_assets=wav_assets, max_emitters=max_emitters)) or created[-1]
            ),
        )
        try:
            c_star = ColliderPoint(
                collider_id='sc:star:0', kind='hazard_star', position_unit=(-0.8, 0.6, 0.0),
                gain=0.9, pitch_bend=1.0, threat=0.9, angular_radius_deg=25.0,
                off_axis_deg=53.0, distance_metric=0.6,
            )
            c_planet = ColliderPoint(
                collider_id='sc:planet:1', kind='planet_body', position_unit=(0.7, 0.7, 0.0),
                gain=0.7, pitch_bend=1.0, threat=0.6, angular_radius_deg=18.0,
                off_axis_deg=45.0, distance_metric=0.8,
            )
            eng.update_colliders((c_star, c_planet))
            for _ in range(6):
                eng.step_once()
            bk = created[0]
            self.assertEqual(bk.latest[0][0], 'hazard_star')
            self.assertEqual(bk.latest[1][0], 'planet_body')

            # Reorder targets -> slots 0 and 1 MUST keep their exact collider identities!
            eng.update_colliders((c_planet, c_star))
            for _ in range(4):
                eng.step_once()
            self.assertEqual(bk.latest[0][0], 'hazard_star')
            self.assertEqual(bk.latest[1][0], 'planet_body')

            # Forced kind swap on single active slot -> must ramp gain to 0.0 BEFORE changing kind!
            c_swap = ColliderPoint(
                collider_id='sc:planet:1', kind='planet_body', position_unit=(0.7, 0.7, 0.0),
                gain=0.8, pitch_bend=1.0, threat=0.7, angular_radius_deg=18.0,
                off_axis_deg=45.0, distance_metric=0.8,
            )
            eng_swap = ColliderSoundscapeEngine(
                enabled=True, max_emitters=1, start_thread=False,
                backend_factory=lambda *, wav_assets, max_emitters: _RecordingBackend(
                    wav_assets=wav_assets, max_emitters=max_emitters,
                ),
            )
            try:
                eng_swap.update_colliders((c_star,))
                for _ in range(8):
                    eng_swap.step_once()
                sbk = eng_swap._backend
                self.assertEqual(sbk.latest[0][0], 'hazard_star')
                self.assertGreater(sbk.latest[0][2], 0.2)

                eng_swap.update_colliders((c_swap,))
                saw_zero_before_swap = False
                swapped = False
                for _ in range(25):
                    eng_swap.step_once()
                    k, _p, g, _pb = sbk.latest[0]
                    if k == 'planet_body' and not swapped:
                        swapped = True
                        self.assertEqual(g, 0.0)
                        saw_zero_before_swap = True
                self.assertTrue(swapped)
                self.assertTrue(saw_zero_before_swap)
                self.assertGreater(sbk.latest[0][2], 0.1)
            finally:
                eng_swap.close()
        finally:
            eng.close()

    def test_synthizer_backend_zeroes_gain_before_replacing_generator_and_reaps_oneshots(self):
        log: list = []
        bk = object.__new__(SynthizerSoundscapeBackend)
        bk._closed = False
        bk._ctx = object()
        bk._buffers = {'hazard_star': 'buf_s', 'planet_body': 'buf_p'}
        bk._sy = SimpleNamespace(BufferGenerator=lambda _ctx: _FakeSynthGen())
        src = _FakeSynthSource(log)
        old_gen = _FakeSynthGen()
        bk._slots = [{'src': src, 'gen': old_gen, 'kind': 'hazard_star'}]
        bk._oneshots = [(time.monotonic() - 1.0, _FakeSynthSource([]), _FakeSynthGen())]

        bk.set_emitter(0, 'planet_body', (1.0, 0.0, 0.0), 0.65, 1.0)
        idx_zero = log.index(('gain', 0.0))
        idx_rem = next(i for i, e in enumerate(log) if e[0] == 'remove_gen')
        idx_add = next(i for i, e in enumerate(log) if e[0] == 'add_gen')
        self.assertLess(idx_zero, idx_rem)
        self.assertLess(idx_rem, idx_add)
        self.assertFalse(bk.reap_oneshots())
        self.assertEqual(len(bk._oneshots), 0)

    def test_loop_wav_assets_have_clean_seams_and_controlled_rms_swings(self):
        limits = {
            'planet_body_loop.wav': (0.002, 2.5),
            'normal_obstacle_loop.wav': (0.002, 2.8),
            'hazard_star_loop.wav': (0.002, 2.0),
        }
        for fname, (max_seam, max_ratio) in limits.items():
            with self.subTest(asset=fname):
                p = ASSETS_DIR / fname
                with wave.open(str(p), 'rb') as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getsampwidth(), 2)
                    self.assertEqual(wf.getframerate(), 44100)
                    n = wf.getnframes()
                    sr = wf.getframerate()
                    self.assertGreater(n, 10000)
                    vals = [s / 32768.0 for s in struct.unpack(f'<{n}h', wf.readframes(n))]
                seam = abs(vals[0] - vals[-1])
                win = sr // 10
                rmses = [
                    math.sqrt(sum(v * v for v in vals[i:i + win]) / max(1, len(vals[i:i + win])))
                    for i in range(0, len(vals), win)
                ]
                ratio = max(rmses) / max(1e-9, min(rmses))
                self.assertLessEqual(seam, max_seam, msg=f'{fname} seam={seam:.4f}')
                self.assertLessEqual(ratio, max_ratio, msg=f'{fname} rms ratio={ratio:.2f}x')

    def test_dual_star_audio_overlap_suppressed_even_when_detour_is_inactive(self):
        star = _sphere(-1.0, 0.0, 2.0, 0.35, is_hazard=True)
        rad = RadarSnapshot(visible=True, spheres=(star,))
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                rt = object.__new__(ProductWorker)
                rt.stop = threading.Event()
                rt.engine = SimpleNamespace(make_message=lambda t, p, k, scope='status': SimpleNamespace(text=t, priority=p, key=k))
                rt.dashboard_gate = None
                rt.post_jump_avoidance = None
                rt.star_avoidance = StarAvoidanceAdvisor()
                rt.ship_computer_monitor = SimpleNamespace(recent_impact=lambda: False)
                rt.state = {}
                rt._proximity_audio_enabled = True
                rt._proximity_error_announced = False
                rt._star_blocks_forward_path = False
                rt._star_neighborhood_active = True
                rt._star_clear_since_mono = None
                rt._current_approach_body_id = None
                rt._status_dest_body_id = None
                rt._radar_samples = queue.SimpleQueue()
                rt._radar_samples.put(rad)
                rt._is_game_foreground = lambda: True
                rt._fresh_heat_pct = lambda: 50.0
                rt._sync_dashboard_context = lambda: None
                rt.deliver = lambda _m: None
                rt.record = lambda *_a, **_k: None
                rt._read_valid_state = lambda sid: {
                    'vehicle.docked': False, 'flight.supercruise': True, 'flight.glide_mode': False,
                    'warning.overheating': False, 'flight.scooping_fuel': False, 'navigation.gui_focus': 0,
                }.get(sid)
                rt.spatial_beacon = SimpleNamespace(enabled=True)
                rt.collider_soundscape = SimpleNamespace(
                    enabled=True, status=lambda: {'enabled': True, 'backend_error': None},
                )
                evasion_calls: list[dict] = []
                rt.proximity_beacon = SimpleNamespace(
                    enabled=True,
                    update_star_evasion=lambda **kw: evasion_calls.append(kw),
                    status=lambda: {'enabled': True, 'backend_error': None},
                )
                # Soundscape has hazard_star collider while detour_active=False!
                star_col = ColliderPoint(
                    collider_id='sc:hazard_star:0', kind='hazard_star', position_unit=(-0.4, 0.9, 0.0),
                    gain=0.6, pitch_bend=1.0, threat=0.6, angular_radius_deg=15.0,
                    off_axis_deg=25.0, distance_metric=2.2,
                )
                rt._evaluate_enhanced_beacon = lambda enqueue_speech=True: SimpleNamespace(
                    detour_active=False, colliders=(star_col,),
                )
                rt._poll_radar_monitor(suppress_speech=True)
                self.assertTrue(evasion_calls)
                self.assertIs(evasion_calls[-1]['active'], False)

                # Star-neighborhood clears after >= 3s of empty visible radar spheres.
                rt._radar_samples.put(RadarSnapshot(visible=True, spheres=()))
                rt._star_clear_since_mono = time.monotonic() - 3.5
                rt._poll_radar_monitor(suppress_speech=True)
                self.assertFalse(rt._star_neighborhood_active)

    def test_soundscape_reenable_after_menu_teardown_and_hyperspace_guards(self):
        rt = object.__new__(ProductWorker)
        rt.stop = threading.Event()
        rt._enhanced_lock = threading.RLock()
        rt._proximity_audio_enabled = True
        rt._hyperspace_jump_in_progress = True
        snd = ColliderSoundscapeEngine(enabled=False, start_thread=False)
        try:
            rt.collider_soundscape = snd
            # Main-menu disable (no backend_error) must re-enable cleanly when cockpit requests it.
            got = rt._ensure_collider_soundscape()
            self.assertIs(got, snd)
            self.assertTrue(snd.enabled)

            # Impact SFX stays silent during hyperspace transitions.
            snd.update_context(docked=False, gui_focus=0, dashboard_open=False, foreground=True)
            rt.engine = object()
            rt._snapshot_enhanced_context = lambda from_callback=False: {
                'in_game': True, 'fsd_jump': True, 'docked': False, 'supercruise': True,
                'docking_computer': False, 'gui_focus': 0, 'dash_open': False, 'is_fg': True,
            }
            rt._play_collider_impact(intensity=1.0)
            self.assertEqual(snd.status()['impact_count'], 0)

            # _set_arrival_auto_target synchronizes arrival auto-target writes under _enhanced_lock.
            class _TrackLock:
                def __init__(self): self.entered = 0
                def __enter__(self): self.entered += 1
                def __exit__(self, *_a): pass
            lk = _TrackLock()
            rt._enhanced_lock = lk
            rt._set_arrival_auto_target({'system_name': 'Sol'})
            self.assertEqual(lk.entered, 1)
            self.assertEqual(rt._arrival_auto_target, {'system_name': 'Sol'})
        finally:
            snd.close()

        # dashboard_tactical_sync keeps foreground=False and clears colliders during fsd_jump.
        from elite_access.runtime.dashboard_tactical_sync import DashboardTacticalSyncMixin

        class _StubSync(DashboardTacticalSyncMixin):
            pass

        sy = _StubSync()
        sy.provider = None
        sy.state = {}
        sy.spatial_beacon = None
        sy.compass_align = None
        sy.combat_audio = None
        sy.proximity_beacon = None
        sy.star_avoidance = None
        sy._scoop_auto_beacon_active = False
        sy._manual_beacon_enabled = False
        sy._seamless_beacon_auto_active = False
        sy._escape_align_active = False
        sy._escape_probe_active = False
        sy._horizon_beacon_enabled = False
        sy._orbital_monitor_active = False
        sy._orbital_hud_live = False
        sy._docking_monitor_active = False
        sy._docking_granted_active = False
        sy._docking_pad_live = False
        sy._hud_monitor_active = False
        sy._hud_monitor_topic = 'distance'
        sy._hud_monitor_interval_s = 1.25
        sy._sc_monitor_active = False
        sy._sc_monitor_interval_s = 1.0
        sy._cs_monitor_active = False
        sy._cs_monitor_interval_s = 1.1
        sy._cs_monitor_read_combat = True
        sy._collision_monitor_active = False
        sy._collision_monitor_interval_s = 0.28
        sy._mining_sonar_enabled = False
        sy._mining_sonar_in_ring = False
        sy._ship_destroyed = False
        sy._post_jump_avoidance_enabled = False
        sy._proximity_audio_enabled = True
        sy._proximity_error_announced = False
        sy._horizon_error_announced = False
        sy._docking_error_announced = False
        sy._combat_audio_error_announced = False
        sy._interdiction_auto_beacon_active = False
        sy._last_beacon_mode_decision = None
        sy._latest_enhanced_solution = None
        sy._hyperspace_jump_in_progress = False
        sy._radar_monitor_active = False
        sy._radar_monitor_interval_s = 0.35
        sy._sync_galaxy_map_monitor = lambda **_k: None
        calls: list = []
        sy.horizon_beacon = None
        sy.docking_beacon = None
        sy.post_jump_avoidance = None
        sy.mining_sonar = None
        sy.dashboard_gate = None
        sy._resolve_boost_guard_target = lambda: (None, False)
        sy.record = lambda *_a, **_k: None
        sy.collider_soundscape = SimpleNamespace(
            update_context=lambda **kw: calls.append(('ctx', kw)),
            update_colliders=lambda cols: calls.append(('cols', cols)),
            status=lambda: {'enabled': True},
        )
        sy._sync_dashboard_assists_and_monitors(
            _is_true=lambda sid: sid == 'flight.fsd_jump',
            cargo_scoop_now=False, dash_open=False, docked_now=False,
            docking_granted=False, docking_mon_active=False, docking_pad_live=False,
            fsd_charging_now=False, gui_focus=0, horizon_err=None, hyperdrive_now=False,
            in_game=True, interdicted_now=False, is_fg=True, landed_now=False,
            landing_gear_now=False, near_planet_now=False, overheating_now=False,
            post_jump_active=False, prox_hud_active=False, rev=None, scooping_now=False,
            supercruise_now=True, ui_text_input=False, vehicle_ctx='ship',
            want_escape_align=False, want_escape_probe=False,
        )
        ctx_call = next(v for k, v in calls if k == 'ctx')
        self.assertFalse(ctx_call['foreground'])
        self.assertIn(('cols', ()), calls)

    def test_locked_star_and_planet_safe_approach_and_unlock_handoff_ko_en(self):
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )
        # Scooping corona distance (~18 deg angular radius)
        star_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.8, 0.56, is_hazard=True),))
        comp_star_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.8, 0.56, is_hazard=False),))
        planet_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.8, 0.56, is_hazard=False),))
        nav_star = ShipNavTargetView(locked_target_id=1, target_type_name='star', target_name='Sol', distance_m=5.0e9)
        nav_comp_star = ShipNavTargetView(locked_target_id=2, target_type_name='star', target_name='Sol B', distance_m=8.0e9)
        nav_planet = ShipNavTargetView(locked_target_id=3, target_type_name='planet', target_name='Earth', distance_m=1.0e9)

        for lang, ko in (('ko', True), ('en', False)):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Locked primary star safe approach (even within 35s post-jump when arrival_auto_active=False)
                r_star = EnhancedBeaconRouter()
                sol_s = r_star.evaluate(
                    dest_ahead, radar_snap=star_snap, supercruise=True, nav_target=nav_star,
                    dest_is_primary_star=True, recent_jump_arrival=True, arrival_auto_active=False,
                    heat_pct=55.0, scooping=False, now_mono=10.0,
                )
                self.assertFalse(sol_s.detour_active)
                self.assertTrue(sol_s.intentional_body_approach)
                self.assertEqual(sol_s.guided_vector, (0.0, 1.0, 0.0))
                self.assertTrue(sol_s.colliders and sol_s.colliders[0].kind == 'hazard_star')

                adv = StarAvoidanceAdvisor()
                dec = adv.evaluate(
                    star_snap, supercruise=True, heat_pct=55.0,
                    intentional_body_approach=sol_s.intentional_body_approach, now_mono=10.0, ko=ko,
                )
                self.assertIsNone(dec.speech)
                self.assertFalse(dec.blocks_forward_path)

                # Unlocking star immediately engages avoidance + chime + voice
                sol_u = r_star.evaluate(
                    None, radar_snap=star_snap, supercruise=True, nav_target=None,
                    heat_pct=55.0, arrival_auto_active=False, now_mono=10.5,
                )
                self.assertTrue(sol_u.detour_active)
                self.assertTrue(sol_u.detour_entered)
                self.assertEqual(sol_u.detour_reason, 'unlocked_handoff')
                self.assertTrue(sol_u.detour_alert_chime)
                cue_u = TurnCountdownMonitor().update(
                    sol_u.guided_snapshot, detour_active=True, detour_kind=sol_u.detour_kind,
                    detour_reason=sol_u.detour_reason, detour_entered=True, now_mono=10.5,
                )
                self.assertIsNotNone(cue_u)
                self.assertIn(('항성 우회' if ko else 'Star detour'), cue_u[0])
                self.assertEqual(cue_u[1], 66)

                # 2. Locked companion star within 50 Ls (dest_is_primary_star=False, near_star=False)
                r_comp = EnhancedBeaconRouter()
                sol_c = r_comp.evaluate(
                    dest_ahead, radar_snap=comp_star_snap, supercruise=True, nav_target=nav_comp_star,
                    dest_is_primary_star=False, near_star=False, arrival_auto_active=False,
                    heat_pct=48.0, now_mono=20.0,
                )
                self.assertFalse(sol_c.detour_active)
                self.assertTrue(sol_c.intentional_body_approach)
                self.assertTrue(sol_c.colliders and sol_c.colliders[0].kind == 'hazard_star')

                # 3. Locked planet safe approach (before landing_approach) and unlock handoff
                r_pl = EnhancedBeaconRouter()
                sol_p = r_pl.evaluate(
                    dest_ahead, radar_snap=planet_snap, supercruise=True, nav_target=nav_planet,
                    landing_approach=False, arrival_auto_active=False, now_mono=30.0,
                )
                self.assertFalse(sol_p.detour_active)
                self.assertTrue(sol_p.intentional_body_approach)
                self.assertEqual(sol_p.guided_vector, (0.0, 1.0, 0.0))
                self.assertTrue(sol_p.colliders and sol_p.colliders[0].kind == 'planet_body')

                sol_pu = r_pl.evaluate(
                    None, radar_snap=planet_snap, supercruise=True, nav_target=None,
                    landing_approach=False, arrival_auto_active=False, now_mono=30.5,
                )
                self.assertTrue(sol_pu.detour_active)
                self.assertEqual(sol_pu.detour_reason, 'unlocked_handoff')
                self.assertTrue(sol_pu.detour_alert_chime)
                cue_pu = TurnCountdownMonitor().update(
                    sol_pu.guided_snapshot, detour_active=True, detour_kind=sol_pu.detour_kind,
                    detour_reason=sol_pu.detour_reason, detour_entered=True, now_mono=30.5,
                )
                self.assertIsNotNone(cue_pu)
                self.assertIn(('행성 우회' if ko else 'Planet detour'), cue_pu[0])

    def test_locked_body_danger_overrides_ultra_close_thermal_and_impact_ko_en(self):
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )
        nav_star = ShipNavTargetView(locked_target_id=1, target_type_name='star', target_name='Sol', distance_m=3.0e9)
        nav_planet = ShipNavTargetView(locked_target_id=2, target_type_name='planet', target_name='Earth', distance_m=5.0e7)
        # ang_rad_deg ~ 30 deg (is_hazard=True), ~ 36 deg (planet)
        star_ultra = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.0, 0.50, is_hazard=True),))
        star_safe = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.8, 0.56, is_hazard=True),))
        planet_ultra = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.0, 0.59, is_hazard=False),))
        planet_safe = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.8, 0.56, is_hazard=False),))

        for lang, ko in (('ko', True), ('en', False)):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Locked star ultra-close override -> immediate escape + chime + prio 75
                r_su = EnhancedBeaconRouter()
                sol_su = r_su.evaluate(
                    dest_ahead, radar_snap=star_ultra, supercruise=True, nav_target=nav_star,
                    dest_is_primary_star=True, arrival_auto_active=False, heat_pct=52.0, now_mono=10.0,
                )
                self.assertTrue(sol_su.detour_active)
                self.assertEqual(sol_su.detour_reason, 'ultra_close')
                self.assertTrue(sol_su.detour_alert_chime)
                self.assertGreater(sol_su.guided_off_axis_deg, 30.0)
                cue_su = TurnCountdownMonitor().update(
                    sol_su.guided_snapshot, detour_active=True, detour_kind=sol_su.detour_kind,
                    detour_reason=sol_su.detour_reason, detour_entered=True, now_mono=10.0,
                )
                self.assertEqual(cue_su[1], 75)
                self.assertIn(('초근접 위험, 항성 우회' if ko else 'Too close, Star detour'), cue_su[0])

                # Clear once turned away (star at side-rear)
                star_away = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, -2.0, 0.50, is_hazard=True),))
                r_su.evaluate(dest_ahead, radar_snap=star_away, supercruise=True, nav_target=nav_star,
                              dest_is_primary_star=True, arrival_auto_active=False, heat_pct=50.0, now_mono=11.0)
                sol_su_clr = r_su.evaluate(dest_ahead, radar_snap=star_away, supercruise=True, nav_target=nav_star,
                                           dest_is_primary_star=True, arrival_auto_active=False, heat_pct=50.0, now_mono=11.85)
                self.assertFalse(sol_su_clr.detour_active)

                # 2. Locked star thermal override (heat >= 65% and scooping >= 68%)
                for label, scooping, heat in (('nonscoop_66', False, 66.0), ('scoop_68', True, 68.0)):
                    r_th = EnhancedBeaconRouter()
                    sol_th = r_th.evaluate(
                        dest_ahead, radar_snap=star_safe, supercruise=True, nav_target=nav_star,
                        dest_is_primary_star=True, arrival_auto_active=False,
                        scooping=scooping, heat_pct=heat, now_mono=20.0,
                    )
                    self.assertTrue(sol_th.detour_active, msg=label)
                    self.assertEqual(sol_th.detour_reason, 'thermal', msg=label)
                    self.assertTrue(sol_th.detour_alert_chime, msg=label)
                    self.assertGreaterEqual(sol_th.guided_off_axis_deg, 89.0, msg=label)
                    cue_th = TurnCountdownMonitor().update(
                        sol_th.guided_snapshot, detour_active=True, detour_kind=sol_th.detour_kind,
                        detour_reason=sol_th.detour_reason, detour_entered=True, now_mono=20.0,
                    )
                    self.assertEqual(cue_th[1], 75)
                    self.assertIn(('열 위험, 항성 우회' if ko else 'Heat danger, Star detour'), cue_th[0])

                # 3. Locked star & planet IMPACT overrides
                for label, snap, nav_t, is_pstar in (
                    ('star_impact', star_safe, nav_star, True),
                    ('planet_impact', planet_safe, nav_planet, False),
                ):
                    r_imp = EnhancedBeaconRouter()
                    sol_imp = r_imp.evaluate(
                        dest_ahead, radar_snap=snap, supercruise=True, nav_target=nav_t,
                        dest_is_primary_star=is_pstar, arrival_auto_active=False,
                        impact=True, heat_pct=50.0, now_mono=30.0,
                    )
                    self.assertTrue(sol_imp.detour_active, msg=label)
                    self.assertEqual(sol_imp.detour_reason, 'impact', msg=label)
                    self.assertTrue(sol_imp.detour_alert_chime, msg=label)
                    cue_imp = TurnCountdownMonitor().update(
                        sol_imp.guided_snapshot, detour_active=True, detour_kind=sol_imp.detour_kind,
                        detour_reason=sol_imp.detour_reason, detour_entered=True, now_mono=30.0,
                    )
                    self.assertEqual(cue_imp[1], 75)
                    self.assertIn(('충돌 위험' if ko else 'Impact danger'), cue_imp[0])

                # 4. Locked planet ultra-close override steers >= 62 deg (past 58 deg hold gate -> clean exit)
                r_pu = EnhancedBeaconRouter()
                sol_pu = r_pu.evaluate(
                    dest_ahead, radar_snap=planet_ultra, supercruise=True, nav_target=nav_planet,
                    landing_approach=False, arrival_auto_active=False, now_mono=40.0,
                )
                self.assertTrue(sol_pu.detour_active)
                self.assertEqual(sol_pu.detour_reason, 'ultra_close')
                self.assertTrue(sol_pu.detour_alert_chime)
                self.assertGreaterEqual(sol_pu.guided_off_axis_deg, 61.5)
                cue_pu = TurnCountdownMonitor().update(
                    sol_pu.guided_snapshot, detour_active=True, detour_kind=sol_pu.detour_kind,
                    detour_reason=sol_pu.detour_reason, detour_entered=True, now_mono=40.0,
                )
                self.assertEqual(cue_pu[1], 75)
                self.assertIn(('초근접 위험, 행성 우회' if ko else 'Too close, Planet detour'), cue_pu[0])

                # Turning to follow guided vector (62 deg off-axis): both planet and locked compass sit at 62 deg
                rad62 = math.radians(62.0)
                dest_62 = CompassSnapshot(
                    active=True, in_front=True, prev_dir=1,
                    vector=(math.sin(rad62), math.cos(rad62), 0.0), azimuth_deg=62.0, elevation_deg=0.0,
                    off_axis_deg=62.0, aligned=False, validated=True, source='compass',
                )
                planet_62 = RadarSnapshot(visible=True, spheres=(_sphere(math.sin(rad62), 0.0, math.cos(rad62), 0.59, is_hazard=False),))
                r_pu.evaluate(dest_62, radar_snap=planet_62, supercruise=True, nav_target=nav_planet,
                              landing_approach=False, arrival_auto_active=False, now_mono=40.5)
                sol_pu_clr = r_pu.evaluate(dest_62, radar_snap=planet_62, supercruise=True, nav_target=nav_planet,
                                           landing_approach=False, arrival_auto_active=False, now_mono=41.35)
                self.assertFalse(sol_pu_clr.detour_active)

    def test_non_locked_and_occluded_targets_still_detour_and_warning_chime_cooldown(self):
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True, source='compass',
        )
        blocker_star = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.8, 0.56, is_hazard=True),))
        blocker_planet = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.8, 0.56, is_hazard=False),))
        cases = (
            ('starport', blocker_star, ShipNavTargetView(locked_target_id=1, target_type_name='starport'), {}),
            ('star_system', blocker_star, ShipNavTargetView(locked_target_id=2, target_type_name='star_system'), {}),
            ('distant_star', blocker_star, ShipNavTargetView(locked_target_id=3, target_type_name='star', distance_m=4544.0 * 299_792_458.0), {}),
            ('distant_planet', blocker_planet, ShipNavTargetView(locked_target_id=4, target_type_name='planet', distance_m=500.0 * 299_792_458.0), {}),
            ('obscured_armed', blocker_star, ShipNavTargetView(locked_target_id=5, target_type_name='star', distance_m=2.0e9), {'obscured_armed': True, 'dest_is_primary_star': True}),
            ('arrival_auto_active', blocker_star, ShipNavTargetView(locked_target_id=6, target_type_name='star', distance_m=2.0e9), {'arrival_auto_active': True, 'dest_is_primary_star': True}),
        )
        for name, snap, nav_t, extra in cases:
            with self.subTest(case=name):
                kw = {'arrival_auto_active': False}
                kw.update(extra)
                sol = EnhancedBeaconRouter().evaluate(
                    dest_ahead, radar_snap=snap, supercruise=True, nav_target=nav_t, heat_pct=45.0, now_mono=10.0, **kw,
                )
                self.assertTrue(sol.detour_active)
                self.assertFalse(sol.intentional_body_approach)

        # Off-direction locked planet (dest 90 deg right while a different planet sits dead ahead)
        dest_right = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(1.0, 0.0, 0.0), azimuth_deg=90.0, elevation_deg=0.0,
            off_axis_deg=90.0, aligned=False, validated=True, source='compass',
        )
        sol_off = EnhancedBeaconRouter().evaluate(
            dest_right, radar_snap=blocker_planet, supercruise=True,
            nav_target=ShipNavTargetView(locked_target_id=7, target_type_name='planet', distance_m=1.0e9),
            arrival_auto_active=False, now_mono=15.0,
        )
        self.assertTrue(sol_off.detour_active)

        # Direct helper check: arrival_auto_active=None with recent_jump_arrival=True fails closed
        self.assertIsNone(resolve_intentional_body_lock(
            supercruise=True, compass_snap=dest_ahead,
            nav_target=ShipNavTargetView(locked_target_id=8, target_type_name='star'),
            dest_is_primary_star=True, recent_jump_arrival=True, arrival_auto_active=None,
        ))
        # Distant planet with explicit target_type_name='planet' MUST stay rejected even when
        # same_body_dest=True and body_is_planet=True; empty type still falls back safely.
        self.assertIsNone(resolve_intentional_body_lock(
            supercruise=True, compass_snap=dest_ahead,
            nav_target=ShipNavTargetView(locked_target_id=9, target_type_name='planet', distance_m=500.0 * 299_792_458.0),
            same_body_dest=True, body_is_planet=True, arrival_auto_active=False,
        ))
        self.assertEqual(resolve_intentional_body_lock(
            supercruise=True, compass_snap=dest_ahead,
            nav_target=None, same_body_dest=True, body_is_planet=True, arrival_auto_active=False,
        ), 'planet')

        # Warning chime contract, cooldown, and load_soundscape_wav_bytes 5-key contract
        self.assertEqual(
            set(load_soundscape_wav_bytes(ASSETS_DIR).keys()),
            {'hazard_star', 'planet_body', 'normal_obstacle', 'collision_impact', 'path_clear_chime'},
        )
        created: list[_RecordingBackend] = []
        eng = ColliderSoundscapeEngine(
            enabled=True, start_thread=False,
            backend_factory=lambda *, wav_assets, max_emitters: (
                created.append(_RecordingBackend(wav_assets=wav_assets, max_emitters=max_emitters)) or created[-1]
            ),
        )
        try:
            self.assertTrue(eng.play_detour_warning_chime(now_mono=100.0))
            self.assertFalse(eng.play_detour_warning_chime(now_mono=100.0 + DETOUR_WARNING_COOLDOWN_S - 0.5))
            self.assertTrue(eng.play_detour_warning_chime(now_mono=100.0 + DETOUR_WARNING_COOLDOWN_S + 0.1))
            eng.step_once()
            self.assertEqual(eng.status()['detour_warning_count'], 2)
            self.assertEqual([o[0] for o in created[0].oneshots], ['detour_warning_chime', 'detour_warning_chime'])
        finally:
            eng.close()

        # Runtime wiring: danger override plays warning chime and bypasses post_jump_speech_quiet
        rt = object.__new__(ProductWorker)
        rt.stop = threading.Event()
        rt._enhanced_lock = threading.RLock()
        rt._enhanced_speech_queue = queue.SimpleQueue()
        rt._owner_thread_id = threading.get_ident()
        rt._proximity_audio_enabled = True
        rt._escape_align_active = False
        rt._escape_align_is_jump = False
        rt._hyperspace_jump_in_progress = False
        rt._last_beacon_mode_decision = None
        rt._last_sc_impact_mono = -1e9
        rt._last_fsd_jump_arrival_mono = time.monotonic()  # inside POST_JUMP_SPEECH_QUIET_S!
        rt._latest_radar_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.0, 0.50, is_hazard=True),))
        rt._latest_radar_snap_mono = time.monotonic()
        rt._latest_collision_snap = None
        rt._latest_collision_snap_mono = 0.0
        rt._last_scanner_picture = None
        rt._latest_hud_speed_text = '30.0 km/s'
        rt._latest_raw_compass_snap = None
        rt._arrival_auto_target = None
        rt._cached_enhanced_ctx = {
            'in_game': True, 'fsd_jump': False, 'docked': False, 'supercruise': True,
            'glide': False, 'overheating': False, 'scooping': False, 'interdicted': False,
            'docking_computer': False, 'supercruise_assist': False, 'gui_focus': 0,
            'dash_open': False, 'is_fg': True, 'system_name': 'Sol', 'body_name': 'Sol',
            'dest_name': 'Sol', 'near_planet': False, 'near_star': True, 'approach_bid': None,
            'dest_bid': 0, 'star_bid': 0, 'star_name': 'Sol', 'sys_addr': 1,
            'verbosity': 'normal', 'post_jump_active': False,
        }
        rt.state = {}
        rt.engine = SimpleNamespace(make_message=lambda t, p, k, scope='status': SimpleNamespace(text=t, priority=p, key=k))
        rt.provider = None
        rt.controller = None
        rt.dashboard_gate = None
        rt.post_jump_avoidance = None
        rt.star_avoidance = StarAvoidanceAdvisor()
        rt.ship_computer_monitor = SimpleNamespace(recent_impact=lambda: False)
        rt.enhanced_router = EnhancedBeaconRouter()
        rt.turn_countdown = TurnCountdownMonitor()
        rt._latest_ship_state_snapshot = lambda: SimpleNamespace(
            physics=None,
            nav_target=ShipNavTargetView(locked_target_id=1, target_type_name='star', target_name='Sol', distance_m=3.0e9),
            best_speed_m_s=30_000.0,
        )
        rt._fresh_heat_pct = lambda: 52.0
        rt._is_game_foreground = lambda: True
        rt._is_in_game_cockpit = lambda: True
        rt._read_valid_state = lambda sid: {
            'context.vehicle': 'ship', 'vehicle.docked': False, 'flight.supercruise': True,
            'flight.fsd_jump': False, 'flight.glide_mode': False, 'warning.overheating': False,
            'flight.scooping_fuel': False, 'warning.interdicted': False, 'navigation.gui_focus': 0,
            'location.system': 'Sol', 'location.body': 'Sol', 'navigation.destination': 'Sol',
        }.get(sid)
        warn_chimes = []
        rt.collider_soundscape = SimpleNamespace(
            enabled=True, update_context=lambda **_k: None, update_colliders=lambda _c: None,
            play_path_clear_chime=lambda: None,
            play_detour_warning_chime=lambda: warn_chimes.append(True),
            status=lambda: {'enabled': True, 'backend_error': None},
        )
        rt.spatial_beacon = SimpleNamespace(
            enabled=True, set_duck_scale=lambda _s: None,
            update_compass=lambda _s, suppress_lock_chime=False: None,
        )
        rt.compass_align = SimpleNamespace(update_context=lambda **_k: None, update_compass=lambda _s: None)
        with use_language('ko'):
            # Self-targeted primary star below Tier 3 emergency is non-detour under Wave 3.
            sol_self = rt._evaluate_enhanced_beacon(compass_snap=dest_ahead, enqueue_speech=False)
            self.assertFalse(sol_self.detour_active)
            # Next-hop star-system route blocked by foreground star triggers detour + chime.
            rt._latest_ship_state_snapshot = lambda: SimpleNamespace(
                physics=None,
                nav_target=ShipNavTargetView(locked_target_id=2, target_type_name='star_system', target_name='Alpha Centauri', distance_m=4.0e16),
                best_speed_m_s=30_000.0,
            )
            sol_rt = rt._evaluate_enhanced_beacon(compass_snap=dest_ahead, enqueue_speech=True)
            self.assertTrue(sol_rt.detour_alert_chime)
            self.assertEqual(len(warn_chimes), 1)
            q_items = []
            while not rt._enhanced_speech_queue.empty():
                q_items.append(rt._enhanced_speech_queue.get_nowait())
            self.assertTrue(
                any('항성 우회' in it[0] and it[1] == 70 and it[2] == 'safety:detour_enter' for it in q_items),
                msg=q_items,
            )

            # With 3D guide beacon OFF (< Tier 3), detour and warning chime both stay silent
            warn_chimes.clear()
            rt.enhanced_router.reset()
            rt.celestial_safety_arbiter.reset()
            rt.spatial_beacon.enabled = False
            sol_off = rt._evaluate_enhanced_beacon(compass_snap=dest_ahead, enqueue_speech=True)
            self.assertFalse(sol_off.detour_alert_chime)
            self.assertEqual(warn_chimes, [])


if __name__ == '__main__':
    unittest.main()
