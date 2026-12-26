"""Offline tests for 3D Mining Asteroid Sonar, 3-tier Combat>Mining>Nav arbiter, Left Alt+N, and settings."""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

from native.collision_bridge import CollisionSpatialSnapshot
from native.radar_bridge import RadarBlip, RadarSnapshot
from native.scaleform.models import CompassSnapshot
from native.ship_state import ShipMiningView, ShipStateSnapshot
from native.universe.models import LocalEnvironmentView, ReferenceFrame, RingAsteroidView, UniverseSnapshot

from elite_access import i18n
from elite_access.combat_arbiter import evaluate_beacon_mode, format_beacon_mode_label
from elite_access.dashboard_input import FLIGHT_HOTKEY_MAP, DashboardKeyGate, _VK_LEFT_ALT, _VK_RIGHT_ALT
from elite_access.launcher_controller import LauncherController
from elite_access.launcher_settings import LauncherSettings, load_launcher_settings, save_launcher_settings
from elite_access.mining_sonar import (
    AIM_CONE_ENTER_DEG,
    AIM_CONE_EXIT_DEG,
    MAX_SECONDARY_ROCKS,
    OPTIMAL_RANGE_MAX_ENTER_M,
    OPTIMAL_RANGE_MIN_ENTER_M,
    SECONDARY_PING_MAX_GAIN,
    STALE_TIMEOUT_NS,
    MiningSonarEngine,
    compute_asteroid_aim_pan,
    compute_asteroid_aim_pitch,
    compute_secondary_ping_params,
    is_aimed_at_asteroid,
    is_in_optimal_mining_range,
    project_ring_asteroids,
    select_sonar_targets,
)
from elite_access.runtime.dashboard_tactical_sync import DashboardTacticalSyncMixin
from elite_access.runtime.mining_sonar_sync import MiningSonarSyncMixin, build_mining_ref_frame_from_collision
from elite_access.runtime.radar_compass import RadarCompassMixin


class _FakeClock:
    def __init__(self, start_s: float = 100.0) -> None:
        self.t = float(start_s)

    def mono(self) -> float:
        return self.t

    def mono_ns(self) -> int:
        return int(round(self.t * 1_000_000_000))

    def advance(self, dt: float) -> None:
        self.t += float(dt)


class _FakeMiningBackend:
    def __init__(self, **wavs) -> None:
        self.wavs = dict(wavs)
        self.tones: list[tuple[tuple[float, float, float], float, float]] = []
        self.aim_chimes = 0
        self.range_chimes = 0
        self.secondary_pings: list[tuple[tuple[float, float, float], float, float]] = []
        self.closed = False

    def set_primary_3d(self, unit_vec: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
        self.tones.append((unit_vec, gain, pitch_bend))

    def play_aim_chime(self) -> None:
        self.aim_chimes += 1

    def play_range_chime(self) -> None:
        self.range_chimes += 1

    def play_secondary_ping(self, unit_vec: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
        self.secondary_pings.append((unit_vec, gain, pitch_bend))

    def close(self) -> None:
        self.closed = True


def _make_rock(
    pid: int,
    world_pos: tuple[float, float, float],
    *,
    radius_m: float = 40.0,
    is_prospected: bool = False,
    is_depleted: bool = False,
) -> RingAsteroidView:
    wx, wy, wz = world_pos
    dist = math.sqrt(wx * wx + wy * wy + wz * wz)
    surf = max(0.0, dist - radius_m)
    return RingAsteroidView(
        persist_id=(0x1234, pid),
        world_pos=world_pos,
        scale=1.0,
        radius_m=radius_m,
        distance_m=dist,
        surface_m=surf,
        fwd_m=wz,
        right_m=wx,
        up_m=wy,
        is_prospected=is_prospected,
        is_depleted=is_depleted,
    )


def _identity_frame(origin: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> ReferenceFrame:
    return ReferenceFrame(
        origin=origin,
        right=(1.0, 0.0, 0.0),
        up=(0.0, 1.0, 0.0),
        forward=(0.0, 0.0, 1.0),
    )


def _yaw_frame(yaw_deg: float, origin: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> ReferenceFrame:
    """Ship rotated right by ``yaw_deg`` around +Y (up), starting from forward=+Z, right=+X."""
    rad = math.radians(yaw_deg)
    c, s = math.cos(rad), math.sin(rad)
    return ReferenceFrame(
        origin=origin,
        right=(c, 0.0, -s),
        up=(0.0, 1.0, 0.0),
        forward=(s, 0.0, c),
    )


class TestThreeTierArbiter(unittest.TestCase):
    def test_hard_non_hazard_locks_block_mining_sonar(self) -> None:
        base = dict(mining_sonar_enabled=True, in_planetary_ring=True)
        for flag in ('supercruise', 'fsd_jump', 'glide_mode', 'docked', 'landed', 'interdicted', 'docking_computer'):
            with self.subTest(flag=flag):
                dec = evaluate_beacon_mode(**base, **{flag: True})
                self.assertEqual(dec.mode, 'navigation')
                self.assertFalse(dec.allow_mining_sonar)
                self.assertFalse(dec.is_mining)

    def test_mining_sonar_works_in_analysis_and_combat_mode_with_collector_scoop_open(self) -> None:
        for analysis_mode in (True, False):
            with self.subTest(analysis_mode=analysis_mode):
                dec = evaluate_beacon_mode(
                    mining_sonar_enabled=True,
                    in_planetary_ring=True,
                    hud_analysis_mode=analysis_mode,
                    hardpoints=True,
                    cargo_scoop=True,  # collector limpets require cargo scoop open!
                    compass_source='compass',
                    compass_active=True,
                )
                self.assertEqual(dec.mode, 'mining_sonar')
                self.assertTrue(dec.is_mining)
                self.assertTrue(dec.allow_mining_sonar)
                self.assertFalse(dec.allow_compass_align)
                self.assertTrue(dec.suppress_nav_whispers)

    def test_manual_canister_scoop_yields_mining_sonar_to_navigation(self) -> None:
        dec = evaluate_beacon_mode(
            mining_sonar_enabled=True,
            in_planetary_ring=True,
            cargo_scoop=True,
            compass_source='cargo_scoop',
            compass_active=True,
        )
        self.assertEqual(dec.mode, 'navigation')
        self.assertEqual(dec.reason, 'cargo_scoop_lock')
        self.assertFalse(dec.allow_mining_sonar)

    def test_tier1_combat_preempts_tier2_mining_in_both_hud_modes(self) -> None:
        # Pirate turns hostile during active laser mining (even while in Analysis Mode with scoop open!)
        for analysis_mode in (True, False):
            with self.subTest(analysis_mode=analysis_mode):
                dec = evaluate_beacon_mode(
                    mining_sonar_enabled=True,
                    in_planetary_ring=True,
                    hud_analysis_mode=analysis_mode,
                    cargo_scoop=True,
                    hardpoints=True,
                    radar_has_hostile=True,
                    target_is_hostile=True,
                    radar_target_is_ship=True,
                    compass_source='radar_target',
                    compass_active=True,
                    compass_in_front=True,
                    in_range=True,
                )
                self.assertTrue(dec.is_combat)
                expected_mode = 'combat_pursuit' if analysis_mode else 'combat_crosshair'
                self.assertEqual(dec.mode, expected_mode)
                self.assertFalse(dec.allow_mining_sonar)

        # Unlocked red hostile appearing while mining in Analysis Mode still preempts mining!
        dec_ambush = evaluate_beacon_mode(
            mining_sonar_enabled=True,
            in_planetary_ring=True,
            hud_analysis_mode=True,
            cargo_scoop=True,
            radar_has_hostile=True,
        )
        self.assertTrue(dec_ambush.is_combat)
        self.assertFalse(dec_ambush.allow_mining_sonar)

        # Deliberate stowed-hardpoint High-Wake retreat under hostile threat MUST stay in
        # navigation (allow_compass_align=True) even while mining_sonar_enabled=True in a ring!
        dec_retreat = evaluate_beacon_mode(
            mining_sonar_enabled=True,
            in_planetary_ring=True,
            hardpoints=False,
            compass_source='compass',
            compass_active=True,
            radar_target_is_ship=False,
            radar_has_hostile=True,
            in_danger=True,
        )
        self.assertEqual(dec_retreat.mode, 'navigation')
        self.assertEqual(dec_retreat.reason, 'stowed_nav_destination_lock')
        self.assertTrue(dec_retreat.allow_compass_align)
        self.assertTrue(dec_retreat.allow_hostile_soundscape)
        self.assertFalse(dec_retreat.allow_mining_sonar)

    def test_bilingual_mode_label_for_mining_sonar(self) -> None:
        dec = evaluate_beacon_mode(mining_sonar_enabled=True, in_planetary_ring=True)
        with i18n.use_language('ko'):
            self.assertIn('채굴', format_beacon_mode_label(dec.mode))
        with i18n.use_language('en'):
            self.assertIn('Mining', format_beacon_mode_label(dec.mode))


class TestMiningSonarMathAndEngine(unittest.TestCase):
    def test_pan_pitch_and_fair_play_exclusions(self) -> None:
        self.assertGreater(compute_asteroid_aim_pan(30.0, in_front=True), 0.0)
        self.assertLess(compute_asteroid_aim_pan(-30.0, in_front=True), 0.0)
        self.assertEqual(compute_asteroid_aim_pan(120.0, in_front=False), 1.0)
        self.assertEqual(compute_asteroid_aim_pan(-120.0, in_front=False), -1.0)
        self.assertGreater(compute_asteroid_aim_pitch(35.0), 1.0)
        self.assertLess(compute_asteroid_aim_pitch(-35.0), 1.0)

        period_near, gain_near, pitch_near = compute_secondary_ping_params(250.0)
        period_far, gain_far, pitch_far = compute_secondary_ping_params(2000.0)
        self.assertLess(period_near, period_far)
        self.assertGreater(gain_near, gain_far)
        self.assertLessEqual(gain_near, SECONDARY_PING_MAX_GAIN)
        self.assertGreater(pitch_near, pitch_far)

        # Fair-play & prospected/depleted exclusion
        rocks = [
            _make_rock(1, (0.0, 0.0, 300.0), is_prospected=True),
            _make_rock(2, (0.0, 0.0, 320.0), is_depleted=True),
            _make_rock(3, (0.0, 0.0, 340.0)),  # excluded via ShipStateHub prospected_ids
            _make_rock(4, (50.0, 0.0, 400.0)),  # eligible!
        ]
        proj = project_ring_asteroids(
            rocks,
            ref_frame=_identity_frame(),
            excluded_persist_ids={(0x1234, 3)},
        )
        self.assertEqual([r.persist_id for r in proj], [(0x1234, 4)])

    def test_20hz_rotation_aim_hysteresis_and_zero_fatigue_fade(self) -> None:
        clk = _FakeClock()
        backends: list[_FakeMiningBackend] = []

        def _factory(**wavs):
            b = _FakeMiningBackend(**wavs)
            backends.append(b)
            return b

        eng = MiningSonarEngine(backend_factory=_factory, lazy_init=False, clock=clk.mono, clock_ns=clk.mono_ns)
        try:
            eng.update_context(in_ring=True, arbiter_allows=True, foreground=True, gui_focus=0)
            eng.set_enabled(True)
            # Stationary rock at 35 deg right, surface 640 m (outside optimal range so only aim chime fires)
            dist = 680.0
            rad35 = math.radians(35.0)
            rock = _make_rock(10, (dist * math.sin(rad35), 0.0, dist * math.cos(rad35)), radius_m=40.0)
            eng.update_asteroids([rock], in_ring=True, ref_frame=_yaw_frame(0.0))

            # 20 Hz turn: 1 deg/tick from yaw=0 to yaw=35 deg
            for yaw in range(0, 36):
                clk.advance(0.05)
                eng.update_pose(_yaw_frame(float(yaw)))
                eng._step_once()
                if yaw < 24:  # off_axis > 11 deg
                    self.assertFalse(eng.status()['is_aimed'])
                    self.assertEqual(backends[0].aim_chimes, 0)
                    self.assertGreater(backends[0].tones[-1][0][0], 0.0)  # 3D HRTF +X right
                    self.assertGreater(backends[0].tones[-1][1], 0.0)  # audible guide tone

            # Entered <= 11 deg aim cone: exactly one aim chime!
            self.assertTrue(eng.status()['is_aimed'])
            self.assertEqual(backends[0].aim_chimes, 1)

            # Settle while centered -> 330 Hz sine fades cleanly to 0.0 (zero ear fatigue)
            for _ in range(30):
                clk.advance(1.0 / 60.0)
                eng._step_once()
            self.assertEqual(backends[0].tones[-1][1], 0.0)

            # Hysteresis: drift out to 13 deg off-axis (yaw=22) stays locked; >15 deg (yaw=19) unlocks
            clk.advance(0.05)
            eng.update_pose(_yaw_frame(22.0))
            self.assertTrue(eng.status()['is_aimed'])
            clk.advance(0.05)
            eng.update_pose(_yaw_frame(19.0))
            self.assertFalse(eng.status()['is_aimed'])
            eng._step_once()
            self.assertGreater(backends[0].tones[-1][1], 0.0)
        finally:
            eng.close()
        self.assertTrue(backends[0].closed)

    def test_20hz_approach_optimal_range_chime_and_hysteresis(self) -> None:
        clk = _FakeClock()
        backends: list[_FakeMiningBackend] = []
        eng = MiningSonarEngine(
            backend_factory=lambda **w: (backends.append(_FakeMiningBackend(**w)) or backends[-1]),
            lazy_init=False,
            clock=clk.mono,
            clock_ns=clk.mono_ns,
        )
        try:
            eng.update_context(in_ring=True, arbiter_allows=True, foreground=True, gui_focus=0)
            eng.set_enabled(True)
            rock = _make_rock(20, (0.0, 0.0, 640.0), radius_m=40.0)  # initial surface = 600 m
            eng.update_asteroids([rock], in_ring=True, ref_frame=_identity_frame((0.0, 0.0, 0.0)))

            # Approach straight ahead at 3 m / 20 Hz tick from z=0 (600 m) to z=480 (120 m)
            for step in range(1, 161):
                z = step * 3.0
                clk.advance(0.05)
                eng.update_pose(_identity_frame((0.0, 0.0, z)))
                eng._step_once()

            self.assertEqual(backends[0].range_chimes, 1)
            self.assertFalse(eng.status()['in_optimal_range'])  # at 120 m (< 150 m exit)

            # Verify hysteresis boundaries directly
            self.assertTrue(is_in_optimal_mining_range(OPTIMAL_RANGE_MAX_ENTER_M, was_in_range=False))
            self.assertTrue(is_in_optimal_mining_range(OPTIMAL_RANGE_MIN_ENTER_M, was_in_range=False))
            self.assertFalse(is_in_optimal_mining_range(460.0, was_in_range=False))
            self.assertTrue(is_in_optimal_mining_range(490.0, was_in_range=True))
            self.assertFalse(is_in_optimal_mining_range(505.0, was_in_range=True))
            self.assertTrue(is_in_optimal_mining_range(155.0, was_in_range=True))
            self.assertFalse(is_in_optimal_mining_range(145.0, was_in_range=True))
            self.assertTrue(is_aimed_at_asteroid(AIM_CONE_ENTER_DEG, in_front=True, was_aimed=False))
            self.assertTrue(is_aimed_at_asteroid(AIM_CONE_EXIT_DEG, in_front=True, was_aimed=True))
            self.assertFalse(is_aimed_at_asteroid(AIM_CONE_EXIT_DEG + 0.5, in_front=True, was_aimed=True))
        finally:
            eng.close()

    def test_sticky_target_and_secondary_ambient_pings(self) -> None:
        clk = _FakeClock()
        backends: list[_FakeMiningBackend] = []
        eng = MiningSonarEngine(
            backend_factory=lambda **w: (backends.append(_FakeMiningBackend(**w)) or backends[-1]),
            lazy_init=False,
            clock=clk.mono,
            clock_ns=clk.mono_ns,
        )
        try:
            eng.update_context(in_ring=True, arbiter_allows=True, foreground=True, gui_focus=0)
            eng.set_enabled(True)
            rocks = [
                _make_rock(1, (80.0, 0.0, 400.0), radius_m=20.0),   # primary
                _make_rock(2, (-120.0, 20.0, 450.0), radius_m=20.0),
                _make_rock(3, (150.0, -30.0, 520.0), radius_m=20.0),
                _make_rock(4, (-200.0, 10.0, 600.0), radius_m=20.0),
                _make_rock(5, (250.0, 0.0, 700.0), radius_m=20.0),  # 4th secondary -> capped at 3
            ]
            sel = eng.update_asteroids(rocks, in_ring=True, ref_frame=_identity_frame())
            self.assertIsNotNone(sel.primary)
            self.assertEqual(sel.primary.persist_id, (0x1234, 1))
            self.assertEqual(len(sel.secondary), MAX_SECONDARY_ROCKS)

            # Closest-first selection regression (live session bug):
            # A nearby 673 m rock behind the ship MUST beat a 2,809 m rock at 52 deg ahead!
            live_reg_rocks = [
                _make_rock(201, (0.0, 0.0, -713.0), radius_m=40.0),      # 673 m behind (180 deg)
                _make_rock(202, (2240.0, 0.0, 1760.0), radius_m=40.0),   # ~2,809 m ahead (~52 deg)
            ]
            proj_live = project_ring_asteroids(live_reg_rocks, ref_frame=_identity_frame())
            sel_live = select_sonar_targets(proj_live)
            self.assertEqual(sel_live.primary.persist_id, (0x1234, 201))

            # Strong sticky margin: locked 400 m rock stays locked over a 310 m rock (not <65% & 120m closer)
            rocks_close = [
                _make_rock(1, (80.0, 0.0, 400.0), radius_m=20.0),
                _make_rock(2, (-80.0, 0.0, 310.0), radius_m=20.0),
            ]
            proj = project_ring_asteroids(rocks_close, ref_frame=_identity_frame())
            sel_sticky = select_sonar_targets(proj, sticky_persist_id=(0x1234, 1))
            self.assertEqual(sel_sticky.primary.persist_id, (0x1234, 1))

            # Switches cleanly when another rock is dramatically closer (>120 m & <65% distance)
            rocks_much_closer = [
                _make_rock(1, (80.0, 0.0, 600.0), radius_m=20.0),
                _make_rock(2, (0.0, 0.0, 260.0), radius_m=20.0),
            ]
            proj_mc = project_ring_asteroids(rocks_much_closer, ref_frame=_identity_frame())
            sel_mc = select_sonar_targets(proj_mc, sticky_persist_id=(0x1234, 1))
            self.assertEqual(sel_mc.primary.persist_id, (0x1234, 2))

            # Drop-in distance regression: primary locks rocks at 3.3 km (up to 12 km),
            # while secondary ambient pings stay capped at 2.5 km so distant rocks stay quiet.
            dropin_rocks = [
                _make_rock(101, (300.0, 0.0, 3300.0), radius_m=40.0),   # ~3.3 km primary
                _make_rock(102, (-400.0, 0.0, 3600.0), radius_m=40.0),  # > 2.5 km -> excluded from secondary
                _make_rock(103, (0.0, 0.0, 13000.0), radius_m=40.0),    # > 12 km -> excluded completely
            ]
            proj_drop = project_ring_asteroids(dropin_rocks, ref_frame=_identity_frame())
            self.assertEqual(len(proj_drop), 2)
            sel_drop = select_sonar_targets(proj_drop)
            self.assertIsNotNone(sel_drop.primary)
            self.assertEqual(sel_drop.primary.persist_id, (0x1234, 101))
            self.assertEqual(sel_drop.secondary, ())

            # Advance 2.0 s at 20 Hz -> secondary ambient pings fire on staggered ticks (not all on one beat)
            for _ in range(40):
                clk.advance(0.05)
                eng.update_pose(_identity_frame())
                eng._step_once()
            self.assertGreaterEqual(len(backends[0].secondary_pings), 3)
            for _uvec, gain, _pitch in backends[0].secondary_pings:
                self.assertLessEqual(gain, SECONDARY_PING_MAX_GAIN)
        finally:
            eng.close()

    def test_strict_non_hazard_muting_gui_focus_restore_and_stale_fail_closed(self) -> None:
        clk = _FakeClock()
        backends: list[_FakeMiningBackend] = []
        eng = MiningSonarEngine(
            backend_factory=lambda **w: (backends.append(_FakeMiningBackend(**w)) or backends[-1]),
            lazy_init=False,
            clock=clk.mono,
            clock_ns=clk.mono_ns,
        )
        try:
            eng.update_context(in_ring=True, arbiter_allows=True, foreground=True, gui_focus=0)
            eng.set_enabled(True)
            rock = _make_rock(30, (200.0, 0.0, 400.0), radius_m=20.0)  # off-axis -> audible
            eng.update_asteroids([rock], in_ring=True, ref_frame=_identity_frame())
            eng._step_once()
            self.assertGreater(backends[0].tones[-1][1], 0.0)

            # Check every suppression state mutes audio cleanly to 0.0
            for ctx_kwargs in (
                {'arbiter_allows': False},
                {'gui_focus': 1},
                {'dashboard_open': True},
                {'foreground': False},
                {'docking_computer': True},
                {'interdicted': True},
                {'glide_mode': True},
                {'supercruise': True},
                {'landed': True},
                {'docked': True},
            ):
                with self.subTest(ctx=ctx_kwargs):
                    eng.update_context(
                        in_ring=True, arbiter_allows=True, docked=False, landed=False,
                        supercruise=False, glide_mode=False, interdicted=False,
                        docking_computer=False, gui_focus=0, dashboard_open=False, foreground=True,
                    )
                    eng.update_asteroids([rock], in_ring=True, ref_frame=_identity_frame())
                    eng._step_once()
                    self.assertGreater(backends[0].tones[-1][1], 0.0)
                    eng.update_context(**ctx_kwargs)
                    for _ in range(35):
                        clk.advance(1.0 / 60.0)
                        eng._step_once()
                    self.assertEqual(backends[0].tones[-1][1], 0.0)

            # Verify explicit gui_focus=None restores audio after gui_focus=1 (sentinel regression!)
            eng.update_context(
                in_ring=True, arbiter_allows=True, docked=False, landed=False,
                supercruise=False, glide_mode=False, interdicted=False,
                docking_computer=False, gui_focus=1, dashboard_open=False, foreground=True,
            )
            eng.update_asteroids([rock], in_ring=True, ref_frame=_identity_frame())
            eng.update_context(gui_focus=None)
            eng._step_once()
            self.assertGreater(backends[0].tones[-1][1], 0.0)

            # Stale timeout (> 3.5 s without pose or asteroid update) fails closed to silence
            clk.advance((STALE_TIMEOUT_NS / 1e9) + 0.2)
            for _ in range(35):
                clk.advance(1.0 / 60.0)
                eng._step_once()
            self.assertEqual(backends[0].tones[-1][1], 0.0)
        finally:
            eng.close()


class _FakeEngine:
    def make_message(self, text: str, priority: int, key: str, *, scope: str = 'status'):
        return {'text': text, 'priority': priority, 'key': key, 'scope': scope}


class _MiniRuntimeHarness(MiningSonarSyncMixin, RadarCompassMixin, DashboardTacticalSyncMixin):
    """Minimal harness exercising MiningSonarSyncMixin + RadarCompassMixin + collision cadence."""

    def __init__(self, project: Path, *, uni_snap: UniverseSnapshot | None = None) -> None:
        self.project = project
        self.engine = _FakeEngine()
        self.provider = None
        self.state: dict = {}
        self.mining_sonar = None
        self.spatial_beacon = MagicMock()
        self.spatial_beacon.enabled = True
        self.compass_align = MagicMock()
        self.combat_audio = None
        self.enhanced_router = None
        self._mining_sonar_enabled = False
        self._mining_sonar_in_ring = False
        self._mining_sonar_error_announced = False
        self._last_mining_sonar_uni_gen = -1
        self._last_mining_sonar_excluded: frozenset[tuple[int, int]] = frozenset()
        self._docking_computer_active = False
        self._escape_align_active = False
        self._last_dashboard_sync_key = 'stale'
        self._cached_flight_flags = {'supercruise': False, 'hardpoints': True, 'hud_analysis_mode': True}
        self._latest_radar_snap = None
        self._latest_radar_snap_mono = 0.0
        self._latest_collision_snap = None
        self._latest_collision_snap_mono = 0.0
        self._latest_raw_compass_snap = None
        self._last_beacon_mode_decision = None
        self._uni_snap = uni_snap
        self._ship_snap = ShipStateSnapshot(mining=ShipMiningView(prospected_ids=()))
        self._state_values: dict[str, object] = {'context.vehicle': 'ship'}
        self._out_of_game = False
        self.call_order: list[str] = []
        self.delivered: list[dict] = []
        self.recorded: list[tuple[str, str, dict]] = []

    def _hotkey_out_of_game_blocked(self) -> bool:
        return self._out_of_game

    def _latest_universe_snapshot(self):
        return self._uni_snap

    def _latest_ship_state_snapshot(self):
        return self._ship_snap

    def _read_valid_state(self, state_id: str):
        return self._state_values.get(state_id, False)

    def _sync_dashboard_context(self):
        self._sync_mining_sonar_context(
            in_game_now=True,
            vehicle_ctx=str(self._state_values.get('context.vehicle', 'ship')),
            docked_now=(self._read_valid_state('vehicle.docked') is True),
            landed_now=(self._read_valid_state('vehicle.landed') is True),
            supercruise_now=(self._read_valid_state('flight.supercruise') is True),
            fsd_jump_now=(self._read_valid_state('flight.fsd_jump') is True),
            glide_now=(self._read_valid_state('flight.glide_mode') is True),
            interdicted_now=(self._read_valid_state('warning.interdicted') is True),
            docking_comp_now=self._docking_computer_active,
            cargo_scoop_now=True,
            hardpoints_now=True,
            analysis_mode_now=True,
            in_danger_now=(self._read_valid_state('warning.danger') is True),
            gui_focus=0,
            dash_open=False,
            beacons_fg=True,
        )

    def deliver(self, msgs):
        self.call_order.append('deliver')
        self.delivered.extend(msgs)

    def record(self, source: str, kind: str, payload: dict):
        self.call_order.append(f'record:{kind}')
        self.recorded.append((source, kind, payload))


class TestMiningSonarHotkeySettingsAndRuntime(unittest.TestCase):
    def test_left_alt_n_key_gate_and_right_alt_safety(self) -> None:
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('n'), 'mining_sonar')
        wake = threading.Event()
        gate = DashboardKeyGate(wake_event=wake)

        # Left Alt + N intercepted once (swallowing key-repeat) and queues hud:mining_sonar
        self.assertFalse(gate.handle_key(_VK_LEFT_ALT, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('N'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('N'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('N'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(_VK_LEFT_ALT, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(wake.is_set())
        self.assertEqual(gate.commands.get_nowait(), 'hud:mining_sonar')
        self.assertTrue(gate.commands.empty())

        # Right Alt + N (Korean IME), Ctrl+Alt+N, Shift+Alt+N, bare N are NEVER intercepted
        self.assertFalse(gate.handle_key(ord('N'), True, live_modifiers=(True, False, False), alt_sides=(False, True)))
        self.assertFalse(gate.handle_key(ord('N'), True, live_modifiers=(True, True, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('N'), True, live_modifiers=(True, False, True), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('N'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(gate.commands.empty())

        # Text input and out-of-game block Left Alt + N
        gate.configure(text_input_blocked=True)
        self.assertFalse(gate.handle_key(ord('N'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.commands.empty())

        gate.configure(text_input_blocked=False, in_game_blocked=True)
        self.assertFalse(gate.handle_key(ord('N'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.commands.empty())

    def test_hotkey_toggle_speech_before_record_ko_en_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            clk = _FakeClock()
            rock = _make_rock(1, (100.0, 0.0, 350.0))
            uni_in_ring = UniverseSnapshot(
                generation=1,
                local=LocalEnvironmentView(in_planetary_ring=True, asteroids=(rock,)),
            )
            harness = _MiniRuntimeHarness(project, uni_snap=uni_in_ring)
            harness.mining_sonar = MiningSonarEngine(
                backend_factory=lambda **w: _FakeMiningBackend(**w),
                lazy_init=False,
                clock=clk.mono,
                clock_ns=clk.mono_ns,
            )
            try:
                # Out-of-game gate suppresses hotkey completely
                harness._out_of_game = True
                harness._handle_mining_sonar_hotkey()
                self.assertFalse(harness._mining_sonar_enabled)
                self.assertEqual(harness.delivered, [])

                # In-game toggle ON in Korean inside ring (1 unprospected asteroid + nearest distance)
                harness._out_of_game = False
                with i18n.use_language('ko'):
                    harness._handle_mining_sonar_hotkey()
                self.assertTrue(harness._mining_sonar_enabled)
                self.assertEqual(harness.call_order[:2], ['deliver', 'record:mining_sonar_toggle'])
                self.assertIn('채굴 소나 켜짐', harness.delivered[-1]['text'])
                self.assertIn('1개', harness.delivered[-1]['text'])
                self.assertIn('최근접', harness.delivered[-1]['text'])
                self.assertTrue(load_launcher_settings(project).mining_sonar_enabled)

                # Toggle OFF in English
                with i18n.use_language('en'):
                    harness._handle_mining_sonar_hotkey()
                self.assertFalse(harness._mining_sonar_enabled)
                self.assertEqual(harness.delivered[-1]['text'], 'Mining sonar off')
                self.assertFalse(load_launcher_settings(project).mining_sonar_enabled)

                # Toggle ON in English inside ring at 3.3 km drop-in distance
                far_rock = _make_rock(2, (200.0, 0.0, 3340.0), radius_m=40.0)
                harness._uni_snap = UniverseSnapshot(
                    generation=2,
                    local=LocalEnvironmentView(in_planetary_ring=True, asteroids=(far_rock,)),
                )
                with i18n.use_language('en'):
                    harness._handle_mining_sonar_hotkey()
                self.assertIn('1 unprospected asteroid', harness.delivered[-1]['text'])
                self.assertIn('nearest 3.3 km', harness.delivered[-1]['text'])

                # Toggle OFF then ON outside planetary ring
                harness._handle_mining_sonar_hotkey()
                harness._uni_snap = UniverseSnapshot(
                    generation=3,
                    local=LocalEnvironmentView(in_planetary_ring=False, asteroids=()),
                )
                with i18n.use_language('en'):
                    harness._handle_mining_sonar_hotkey()
                self.assertIn('planetary ring', harness.delivered[-1]['text'].lower())
            finally:
                harness._close_mining_sonar()

    def test_radar_compass_yields_spatial_beacon_and_combat_preempts_sonar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clk = _FakeClock()
            harness = _MiniRuntimeHarness(Path(tmp))
            harness._mining_sonar_enabled = True
            harness._mining_sonar_in_ring = True
            harness.mining_sonar = MiningSonarEngine(
                backend_factory=lambda **w: _FakeMiningBackend(**w),
                lazy_init=False,
                clock=clk.mono,
                clock_ns=clk.mono_ns,
            )
            try:
                harness.mining_sonar.set_enabled(True)
                nav_cmp = CompassSnapshot(active=True, in_front=True, source='compass')
                harness._push_effective_compass_to_assists(nav_cmp)
                self.assertTrue(harness._last_beacon_mode_decision.is_mining)
                self.assertTrue(harness.mining_sonar.status()['arbiter_allows'])
                # Navigation spatial beacon yielded cleanly to mining sonar!
                harness.spatial_beacon.update_compass.assert_called_with(None)

                # Hostile pirate appears on radar -> Tier 1 Combat immediately preempts Tier 2 Mining!
                harness._latest_radar_snap = RadarSnapshot(
                    visible=True,
                    blips=(RadarBlip(
                        shape='triangle',
                        hollow=False,
                        hardpoints=True,
                        targeted=True,
                        affiliation='hostile_red',
                        rgba=(1.0, 0.0, 0.0, 1.0),
                        x=100.0,
                        y=0.0,
                        z=400.0,
                        distance_norm=0.4,
                        clock=12,
                        elevation='level',
                    ),),
                )
                harness._latest_radar_snap_mono = time.monotonic()
                combat_cmp = CompassSnapshot(active=True, in_front=True, source='radar_target')
                harness._push_effective_compass_to_assists(combat_cmp)
                self.assertTrue(harness._last_beacon_mode_decision.is_combat)
                self.assertFalse(harness.mining_sonar.status()['arbiter_allows'])
            finally:
                harness._close_mining_sonar()

    def test_symmetrical_ring_exit_and_collision_pose_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clk = _FakeClock()
            rock = _make_rock(7, (120.0, 0.0, 300.0))
            harness = _MiniRuntimeHarness(
                Path(tmp),
                uni_snap=UniverseSnapshot(
                    generation=10,
                    local=LocalEnvironmentView(in_planetary_ring=True, asteroids=(rock,)),
                ),
            )
            harness._mining_sonar_enabled = True
            harness.mining_sonar = MiningSonarEngine(
                backend_factory=lambda **w: _FakeMiningBackend(**w),
                lazy_init=False,
                clock=clk.mono,
                clock_ns=clk.mono_ns,
            )
            try:
                harness.mining_sonar.set_enabled(True)
                harness._poll_mining_sonar()
                self.assertTrue(harness._mining_sonar_in_ring)
                self.assertEqual(harness.mining_sonar.status()['eligible_count'], 1)

                col = CollisionSpatialSnapshot(
                    ship_position=(0.0, 0.0, 50.0),
                    ship_right=(1.0, 0.0, 0.0),
                    ship_up=(0.0, 1.0, 0.0),
                    ship_forward=(0.0, 0.0, 1.0),
                    impact_state=0,
                    proximity_state=0,
                )
                rf = build_mining_ref_frame_from_collision(col)
                self.assertIsNotNone(rf)
                harness._feed_mining_sonar_pose(col)
                self.assertLess(harness.mining_sonar.status()['primary_surface_m'], 280.0)

                # Leave ring -> symmetrical cleanup
                harness._uni_snap = UniverseSnapshot(
                    generation=11,
                    local=LocalEnvironmentView(in_planetary_ring=False, asteroids=()),
                )
                harness._poll_mining_sonar()
                self.assertFalse(harness._mining_sonar_in_ring)
                self.assertEqual(harness.mining_sonar.status()['eligible_count'], 0)
            finally:
                harness._close_mining_sonar()

    def test_launcher_settings_default_roundtrip_and_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            default = LauncherSettings()
            self.assertFalse(default.mining_sonar_enabled)
            self.assertFalse(load_launcher_settings(project).mining_sonar_enabled)

            saved = save_launcher_settings(project, LauncherSettings(mining_sonar_enabled=True))
            self.assertTrue(saved.mining_sonar_enabled)
            reloaded = load_launcher_settings(project)
            self.assertTrue(reloaded.mining_sonar_enabled)

            ctrl = LauncherController(
                project,
                process_finder=lambda _name: [],
                preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': None},
            )
            self.assertTrue(ctrl.snapshot().settings.mining_sonar_enabled)
            # Updating another setting preserves mining_sonar_enabled!
            ctrl.update_setting(verbosity='verbose')
            self.assertTrue(load_launcher_settings(project).mining_sonar_enabled)
            ctrl.update_setting(mining_sonar_enabled=False)
            self.assertFalse(load_launcher_settings(project).mining_sonar_enabled)

    def test_collision_monitor_interval_allows_20hz_for_mining_sonar(self) -> None:
        from elite_access.ui import UIProvider

        with tempfile.TemporaryDirectory() as tmp:
            provider = UIProvider(Path(tmp), host_check=lambda *_a, **_kw: None)
            provider.set_collision_monitoring(True, interval_s=0.05)
            self.assertAlmostEqual(provider._collision_monitor_interval_s, 0.05, places=4)
            provider.set_collision_monitoring(True, interval_s=0.28)
            self.assertAlmostEqual(provider._collision_monitor_interval_s, 0.28, places=4)

    def test_left_alt_g_reads_live_asteroid_bearing_and_distance_ko_en(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clk = _FakeClock()
            # Rock ~320 m surface, ~25 deg right, ~12 deg up (in optimal range!)
            rock = _make_rock(42, (150.0, 75.0, 320.0), radius_m=40.0)
            harness = _MiniRuntimeHarness(
                Path(tmp),
                uni_snap=UniverseSnapshot(
                    generation=5,
                    local=LocalEnvironmentView(in_planetary_ring=True, asteroids=(rock,)),
                ),
            )
            harness.mining_sonar = MiningSonarEngine(
                backend_factory=lambda **w: _FakeMiningBackend(**w),
                lazy_init=False,
                clock=clk.mono,
                clock_ns=clk.mono_ns,
            )
            try:
                # Disabled -> returns False (falls back to normal compass Alt+G)
                self.assertFalse(harness._try_mining_sonar_angle_readout())

                harness._mining_sonar_enabled = True
                harness.mining_sonar.set_enabled(True)
                harness._poll_mining_sonar()
                harness._sync_dashboard_context()

                with i18n.use_language('ko'):
                    self.assertTrue(harness._try_mining_sonar_angle_readout())
                ko_txt = harness.delivered[-1]['text']
                self.assertIn('미탐사 소행성', ko_txt)
                self.assertIn('적정 채굴 거리', ko_txt)

                with i18n.use_language('en'):
                    self.assertTrue(harness._try_mining_sonar_angle_readout())
                en_txt = harness.delivered[-1]['text']
                self.assertIn('Unprospected asteroid', en_txt)
                self.assertIn('optimal mining range', en_txt)

                # Stale collision snap (>2.5 s) + expired STALE_TIMEOUT_NS must fail closed!
                harness._latest_collision_snap = CollisionSpatialSnapshot(
                    ship_position=(0.0, 0.0, 0.0),
                    ship_right=(1.0, 0.0, 0.0),
                    ship_up=(0.0, 1.0, 0.0),
                    ship_forward=(0.0, 0.0, 1.0),
                    impact_state=0,
                    proximity_state=0,
                )
                harness._latest_collision_snap_mono = time.monotonic() - 10.0
                clk.advance((STALE_TIMEOUT_NS / 1e9) + 0.5)
                self.assertEqual(harness.mining_sonar.primary_target(), (None, False, False))
                self.assertFalse(harness._try_mining_sonar_angle_readout())
            finally:
                harness._close_mining_sonar()

    def test_code_qa_round1_regressions_combat_preemption_flight_gate_and_toggle_clear(self) -> None:
        from elite_access.runtime.dashboard_helpers import DashboardHelpersMixin

        with tempfile.TemporaryDirectory() as tmp:
            clk = _FakeClock()
            rock = _make_rock(99, (120.0, 0.0, 320.0), radius_m=40.0)
            uni = UniverseSnapshot(
                generation=7,
                local=LocalEnvironmentView(in_planetary_ring=True, asteroids=(rock,)),
            )

            class _FullHarness(_MiniRuntimeHarness, DashboardHelpersMixin):
                def __init__(self, project: Path) -> None:
                    super().__init__(project, uni_snap=uni)
                    self._near_body_for_escape = False
                    self._prev_fsd_jump_flag = False
                    self._horizon_beacon_enabled = False
                    self._orbital_monitor_active = False
                    self._orbital_hud_live = False
                    self._manual_beacon_enabled = False
                    self._seamless_beacon_auto_active = False
                    self._radar_samples = queue.SimpleQueue()
                    self.post_jump_avoidance = None
                    self._hud_monitor_topic = 'all'

            h = _FullHarness(Path(tmp))
            h.mining_sonar = MiningSonarEngine(
                backend_factory=lambda **w: _FakeMiningBackend(**w),
                lazy_init=False,
                clock=clk.mono,
                clock_ns=clk.mono_ns,
            )
            try:
                # 1. Active laser mining with Left Alt+C OFF, hardpoints=True, _hud_monitor_topic='all'
                h._mining_sonar_enabled = True
                h.mining_sonar.set_enabled(True)
                h._poll_mining_sonar()
                h._sync_dashboard_context()
                self.assertTrue(h._last_beacon_mode_decision.is_mining)
                self.assertTrue(h.mining_sonar.status()['arbiter_allows'])

                key_peaceful = h._build_dashboard_sync_key(
                    rev=10, dash_open=False, is_fg=True, compass_streaming=False,
                    post_jump_active=False, ui_text_input=False, bindings_fp=(), in_game=True,
                )
                # Hostile appears on radar with rev UNCHANGED -> _on_radar_sample mutes sonar immediately,
                # sync_key invalidates, and Left Alt+G yields (returns False) instead of reading stale rock!
                hostile_rad = RadarSnapshot(
                    visible=True,
                    blips=(RadarBlip(
                        shape='triangle', hollow=False, hardpoints=True, targeted=False,
                        affiliation='hostile_red', rgba=(1.0, 0.0, 0.0, 1.0),
                        x=100.0, y=0.0, z=400.0, distance_norm=0.4, clock=12, elevation='level',
                    ),),
                )
                h._on_radar_sample(hostile_rad)
                self.assertFalse(h.mining_sonar.status()['arbiter_allows'])
                key_hostile = h._build_dashboard_sync_key(
                    rev=10, dash_open=False, is_fg=True, compass_streaming=False,
                    post_jump_active=False, ui_text_input=False, bindings_fp=(), in_game=True,
                )
                self.assertNotEqual(key_peaceful, key_hostile)
                self.assertFalse(h._try_mining_sonar_angle_readout())

                # Hostile clears with rev UNCHANGED -> radar callback restores sonar & sync_key changes again!
                h._on_radar_sample(RadarSnapshot(visible=True, blips=()))
                self.assertTrue(h.mining_sonar.status()['arbiter_allows'])
                key_cleared = h._build_dashboard_sync_key(
                    rev=10, dash_open=False, is_fg=True, compass_streaming=False,
                    post_jump_active=False, ui_text_input=False, bindings_fp=(), in_game=True,
                )
                self.assertNotEqual(key_hostile, key_cleared)

                # 2. Docking computer active invalidates sync_key too
                h._docking_computer_active = True
                key_autodock = h._build_dashboard_sync_key(
                    rev=10, dash_open=False, is_fg=True, compass_streaming=False,
                    post_jump_active=False, ui_text_input=False, bindings_fp=(), in_game=True,
                )
                self.assertNotEqual(key_cleared, key_autodock)
                h._docking_computer_active = False

                # 3. _poll_mining_sonar obeys normal-space main-ship guard (docked / supercruise / SLF / fsd_jump)
                for state_override in (
                    {'vehicle.docked': True},
                    {'flight.supercruise': True},
                    {'flight.fsd_jump': True},
                    {'context.vehicle': 'fighter'},
                ):
                    with self.subTest(state_override=state_override):
                        h._state_values = {'context.vehicle': 'ship', **state_override}
                        h._sync_dashboard_context()
                        self.assertFalse(h._mining_sonar_in_ring)
                        h._last_dashboard_sync_key = 'sentinel'
                        h._poll_mining_sonar()
                        self.assertFalse(h._mining_sonar_in_ring)
                        self.assertEqual(h._last_dashboard_sync_key, 'sentinel')

                # 4. Toggling Mining Sonar OFF immediately clears _last_beacon_mode_decision.is_mining
                h._state_values = {'context.vehicle': 'ship'}
                h._poll_mining_sonar()
                h._sync_dashboard_context()
                self.assertTrue(h._last_beacon_mode_decision.is_mining)
                h._mining_sonar_enabled = False
                h._sync_dashboard_context()
                self.assertFalse(h._last_beacon_mode_decision.is_mining)

                # 5. _reset_mining_sonar_state clears stale mining decision too
                h._mining_sonar_enabled = True
                h._poll_mining_sonar()
                h._sync_dashboard_context()
                self.assertTrue(h._last_beacon_mode_decision.is_mining)
                h._reset_mining_sonar_state()
                self.assertIsNone(h._last_beacon_mode_decision)
            finally:
                h._close_mining_sonar()

    def test_code_qa_round2_stale_compass_single_pass_cs_cadence_and_slf_return(self) -> None:
        from elite_access.ui import UIProvider

        with tempfile.TemporaryDirectory() as tmp:
            clk = _FakeClock()
            rock = _make_rock(77, (120.0, 0.0, 320.0), radius_m=40.0)
            uni = UniverseSnapshot(
                generation=42,
                local=LocalEnvironmentView(in_planetary_ring=True, asteroids=(rock,)),
            )

            class _StubProvider(UIProvider):
                def __init__(self) -> None:
                    self.cs_calls: list[tuple[bool, float]] = []
                    self.col_calls: list[tuple[bool, float]] = []
                    self.rad_calls: list[tuple[bool, float]] = []

                def latest_universe_snapshot(self, *, max_age_s: float = 15.0):
                    return uni

                def latest_ship_state_snapshot(self, *, max_age_s: float = 6.0):
                    return ShipStateSnapshot(mining=ShipMiningView(prospected_ids=()))

                def set_combat_survival_monitoring(self, enabled, *, callback=None, interval_s=0.9, read_combat=True):
                    self.cs_calls.append((bool(enabled), float(interval_s)))

                def set_collision_monitoring(self, enabled, *, callback=None, interval_s=0.28):
                    self.col_calls.append((bool(enabled), float(interval_s)))

                def set_radar_monitoring(self, enabled, *, callback=None, interval_s=0.35):
                    self.rad_calls.append((bool(enabled), float(interval_s)))

                def set_orbital_monitoring(self, *a, **kw):
                    pass

                def set_docking_monitoring(self, *a, **kw):
                    pass

                def set_compass_streaming(self, *a, **kw):
                    pass

            class _SyncHarness(_MiniRuntimeHarness):
                def __init__(self, project: Path, prov: _StubProvider) -> None:
                    super().__init__(project, uni_snap=uni)
                    self.provider = prov
                    self.dashboard_gate = None
                    self.horizon_beacon = None
                    self.docking_beacon = None
                    self.proximity_beacon = None
                    self.collider_soundscape = None
                    self.star_avoidance = None
                    self.attitude_monitor = MagicMock()
                    self.planetary_monitor = MagicMock()
                    self._horizon_beacon_enabled = False
                    self._orbital_monitor_active = False
                    self._orbital_hud_live = False
                    self._escape_align_active = False
                    self._escape_probe_active = False
                    self._scoop_auto_beacon_active = False
                    self._interdiction_auto_beacon_active = False
                    self._manual_beacon_enabled = False
                    self._seamless_beacon_auto_active = False
                    self._cs_monitor_active = False
                    self._cs_monitor_interval_s = 1.1
                    self._cs_monitor_read_combat = True
                    self._collision_monitor_active = False
                    self._collision_monitor_interval_s = 0.28
                    self._radar_monitor_active = False
                    self._radar_monitor_interval_s = 0.35
                    self._ship_destroyed = False
                    self._latest_raw_compass_snap_mono = 0.0
                    self.spatial_beacon = None
                    self.compass_align = None

                def _resolve_boost_guard_target(self):
                    return (0x09, False)

                def _on_combat_survival_sample(self, *_a):
                    pass

                def _on_collision_sample(self, *_a):
                    pass

                def _on_radar_sample(self, *_a):
                    pass

                def _sync_tactical(self) -> None:
                    self._sync_dashboard_assists_and_monitors(
                        _is_true=lambda sid: self._read_valid_state(sid) is True,
                        cargo_scoop_now=True,
                        dash_open=False,
                        docked_now=(self._read_valid_state('vehicle.docked') is True),
                        docking_granted=False,
                        docking_mon_active=False,
                        docking_pad_live=False,
                        fsd_charging_now=False,
                        gui_focus=0,
                        horizon_err=None,
                        hyperdrive_now=False,
                        in_game=True,
                        interdicted_now=False,
                        is_fg=True,
                        landed_now=False,
                        landing_gear_now=False,
                        near_planet_now=False,
                        overheating_now=False,
                        post_jump_active=False,
                        prox_hud_active=False,
                        rev=None,
                        scooping_now=False,
                        supercruise_now=False,
                        ui_text_input=False,
                        vehicle_ctx=str(self._state_values.get('context.vehicle', 'ship')),
                        want_escape_align=False,
                        want_escape_probe=False,
                    )

            prov = _StubProvider()
            h = _SyncHarness(Path(tmp), prov)
            h._state_values = {'context.vehicle': 'ship', 'controls.hardpoints': True, 'controls.hud_analysis_mode': False}
            h.mining_sonar = MiningSonarEngine(
                backend_factory=lambda **w: _FakeMiningBackend(**w),
                lazy_init=False,
                clock=clk.mono,
                clock_ns=clk.mono_ns,
            )
            try:
                # 1. Stale _latest_raw_compass_snap ('cargo_scoop' or 'radar_target' > 2.5 s) never locks out Mining Sonar!
                h._mining_sonar_enabled = True
                h.mining_sonar.set_enabled(True)
                for stale_src in ('cargo_scoop', 'radar_target'):
                    h._latest_raw_compass_snap = CompassSnapshot(active=True, in_front=True, source=stale_src)
                    h._latest_raw_compass_snap_mono = time.monotonic() - 5.0
                    dec = h._evaluate_mining_arbiter_decision(
                        docked_now=False, landed_now=False, supercruise_now=False, fsd_jump_now=False,
                        glide_now=False, interdicted_now=False, docking_comp_now=False,
                        cargo_scoop_now=True, hardpoints_now=True, analysis_mode_now=False,
                        in_danger_now=False, in_ring_now=True,
                    )
                    self.assertTrue(dec.is_mining, f'stale {stale_src} must not block mining sonar')
                h._latest_raw_compass_snap = None
                h._latest_raw_compass_snap_mono = 0.0

                # 2. Ring-entry scoop suppression works on live UniverseSnapshot even before _poll_mining_sonar
                self.assertFalse(h._mining_sonar_in_ring)
                self.assertTrue(h._is_mining_sonar_ring_suppressing_scoop(
                    in_game=True, vehicle_ctx='ship', docked=False, supercruise=False,
                ))

                # 3. Single-pass cs_monitor (1.8s -> 0.45s -> 1.8s) and collision (0.05s -> 0.28s -> 0.05s) on hostile ambush!
                h._sync_tactical()
                self.assertTrue(h._last_beacon_mode_decision.is_mining)
                self.assertEqual(prov.cs_calls[-1], (True, 1.8))
                self.assertEqual(prov.col_calls[-1], (True, 0.05))
                self.assertEqual(prov.rad_calls[-1], (True, 0.35))

                # Hostile appears on radar -> SINGLE _sync_tactical() pass immediately switches cs to 0.45s and col to 0.28s!
                h._latest_radar_snap = RadarSnapshot(
                    visible=True,
                    blips=(RadarBlip(
                        shape='triangle', hollow=False, hardpoints=True, targeted=False,
                        affiliation='hostile_red', rgba=(1.0, 0.0, 0.0, 1.0),
                        x=100.0, y=0.0, z=400.0, distance_norm=0.4, clock=12, elevation='level',
                    ),),
                )
                h._latest_radar_snap_mono = time.monotonic()
                h._sync_tactical()
                self.assertTrue(h._last_beacon_mode_decision.is_combat)
                self.assertEqual(prov.cs_calls[-1], (True, 0.45))
                self.assertEqual(prov.col_calls[-1], (True, 0.28))

                # Hostile clears -> SINGLE _sync_tactical() pass immediately restores cs to 1.8s and col to 0.05s!
                h._latest_radar_snap = RadarSnapshot(visible=True, blips=())
                h._latest_radar_snap_mono = time.monotonic()
                h._sync_tactical()
                self.assertTrue(h._last_beacon_mode_decision.is_mining)
                self.assertEqual(prov.cs_calls[-1], (True, 1.8))
                self.assertEqual(prov.col_calls[-1], (True, 0.05))

                # 4. SLF vehicle-swap resets _last_mining_sonar_uni_gen so returning to ship re-ingests same generation!
                h._poll_mining_sonar()
                self.assertEqual(h._last_mining_sonar_uni_gen, 42)
                self.assertEqual(h.mining_sonar.status()['eligible_count'], 1)
                h._state_values['context.vehicle'] = 'fighter'
                h._sync_tactical()
                self.assertFalse(h._mining_sonar_in_ring)
                self.assertEqual(h._last_mining_sonar_uni_gen, -1)
                h._state_values['context.vehicle'] = 'ship'
                h._poll_mining_sonar()
                self.assertTrue(h._mining_sonar_in_ring)
                self.assertEqual(h.mining_sonar.status()['eligible_count'], 1)
            finally:
                h._close_mining_sonar()


if __name__ == '__main__':
    unittest.main()
