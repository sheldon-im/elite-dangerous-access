"""Offline regression tests for Left Alt+F (nearest star) and Left Alt+E (hostile contacts)."""
from __future__ import annotations

import math
import threading
import time
import unittest
from types import SimpleNamespace

from elite_access import i18n
from elite_access.dashboard_input import FLIGHT_HOTKEY_MAP, DashboardKeyGate
from elite_access.launcher_help import _SHORTCUT_HELP_EN, _SHORTCUT_HELP_KO
from elite_access.radar_readouts import (
    build_star_status_readout,
    detect_fuel_scoop_installed,
    format_hostile_status_readout,
    format_neutral_3d_bearing,
    format_star_status_readout,
    resolve_current_system_star_class,
)
from elite_access.runtime.hotkeys import HotkeysMixin
from elite_access.runtime.radar_compass import RadarCompassMixin
from native.hubs.ship_state.bridges.radar_models import (
    RadarBlip,
    RadarSnapshot,
    RadarSphere,
    compute_star_escape_vector,
    radar_local_to_compass_vector,
)
from native.hubs.scaleform.hud.compass_math import format_compass_direction
from native.hubs.scaleform.models import CompassSnapshot


def _make_sphere(
    x: float,
    y: float,
    z: float,
    *,
    radius: float = 0.25,
    is_hazard: bool = False,
    is_danger_rgba: bool = False,
    body_class: str = 'unknown',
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
        rgba=(1.0, 0.5, 0.0, 1.0),
        distance_norm=dist,
        clock=12,
        elevation='level',
        escape_local_ruf=esc_vec,
        escape_direction_code=esc_code,
        behind_safe=behind_safe,
    )


def _make_blip(
    x: float,
    y: float,
    z: float,
    *,
    affiliation: str = 'hostile_red',
    hardpoints: bool = False,
    targeted: bool = False,
    hollow: bool = False,
    distance_norm: float | None = None,
    distance_m: float | None = None,
    closing_speed_mps: float | None = None,
) -> RadarBlip:
    dist = math.sqrt(x * x + y * y + z * z) if distance_norm is None else distance_norm
    return RadarBlip(
        shape=('pyramid' if hardpoints else 'cube'),
        hollow=hollow,
        hardpoints=hardpoints,
        targeted=targeted,
        affiliation=affiliation,
        x=x,
        y=y,
        z=z,
        rgba=(1.0, 0.0, 0.0, 1.0),
        distance_norm=dist,
        clock=12,
        elevation='level',
        distance_m=distance_m,
        closing_speed_mps=closing_speed_mps,
    )


class _DummyEngine:
    def __init__(self, states: dict | None = None, companions: dict | None = None, loadout: list | None = None):
        self._states = dict(states or {})
        self._companions = dict(companions or {})
        self._loadout = list(loadout) if loadout is not None else []

    def make_message(self, text: str, priority: int, key: str, scope: str = 'status'):
        return SimpleNamespace(text=text, priority=priority, key=key, scope=scope)

    def companion_snapshot(self, name: str):
        return self._companions.get(name)

    def loadout_modules(self):
        return list(self._loadout)


class _DummyHotkeyWorker(HotkeysMixin, RadarCompassMixin):
    def __init__(self, *, states: dict | None = None, radar_snap=None, companions: dict | None = None, loadout: list | None = None):
        self.engine = _DummyEngine(states=states, companions=companions, loadout=loadout)
        self.provider = None
        self.controller = None
        self.bindings = None
        self.dashboard = None
        self.star_avoidance = None
        self._latest_radar_snap = radar_snap
        self._latest_radar_snap_mono = time.monotonic() if radar_snap is not None else 0.0
        self._current_system_star_class = None
        self._pending_jump_star_class = None
        self._orbital_monitor_active = False
        self._orbital_hud_live = False
        self._latest_heat_pct = None
        self._latest_heat_pct_mono = 0.0
        self._last_whisper_mono = 0.0
        self._last_whispered_input_ns = 0
        self._blocked = False
        self.delivered = []
        self.recorded = []

    def _has_explicit_out_of_game_evidence(self) -> bool:
        return self._blocked

    def _read_valid_state(self, state_id: str):
        return self.engine._states.get(state_id)

    def _human_input_probe(self):
        return (False, 0)

    def _format_bound_action_key(self, action_name: str):
        return None

    def _fresh_hud_target_meta(self, *, max_age_s: float = 3.0, from_callback: bool = False):
        return (self.engine._states.get('target.pilot'), self.engine._states.get('target.distance'))

    def deliver(self, msgs):
        self.delivered.extend(msgs)

    def record(self, source: str, kind: str, payload: dict):
        self.recorded.append((source, kind, payload))


class RadarReadoutsTests(unittest.TestCase):
    def test_dashboard_key_gate_left_alt_f_and_e_with_right_alt_and_guards(self) -> None:
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('f'), 'star_status')
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('e'), 'hostile_status')

        for letter, expected in (('F', 'hud:star_status'), ('E', 'hud:hostile_status')):
            wake = threading.Event()
            gate = DashboardKeyGate(wake_event=wake)

            # Left Alt + letter triggers without opening dashboard; repeat stays swallowed.
            self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertTrue(gate.handle_key(ord(letter), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertTrue(gate.handle_key(ord(letter), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertTrue(gate.handle_key(ord(letter), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
            self.assertFalse(gate.is_open)
            self.assertTrue(wake.is_set())
            self.assertEqual(gate.commands.get_nowait(), expected)
            self.assertTrue(gate.commands.empty())

            # Right Alt, Ctrl, Shift, and bare letter pass through untouched.
            self.assertFalse(gate.handle_key(ord(letter), True, live_modifiers=(True, False, False), alt_sides=(False, True)))
            self.assertFalse(gate.handle_key(ord(letter), True, live_modifiers=(True, True, False), alt_sides=(True, False)))
            self.assertFalse(gate.handle_key(ord(letter), True, live_modifiers=(True, False, True), alt_sides=(True, False)))
            self.assertFalse(gate.handle_key(ord(letter), True, live_modifiers=(False, False, False), alt_sides=(False, False)))

            # Text input and out-of-game guards block both hotkeys.
            gate.configure(text_input_blocked=True)
            self.assertFalse(gate.handle_key(ord(letter), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            gate.configure(text_input_blocked=False, in_game_blocked=True)
            self.assertFalse(gate.handle_key(ord(letter), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertTrue(gate.commands.empty())

    def test_neutral_3d_bearing_matches_compass_math_ko_and_en(self) -> None:
        vectors = [
            (0.0, 0.0, 1.0),       # dead ahead
            (0.6, 0.25, 0.8),      # front right up
            (-0.4, 0.02, 0.9),     # front left level
            (-0.6, -0.25, -0.7),   # behind left down
            (0.0, 0.0, -1.0),      # dead rear
        ]
        prev_lang = i18n.current_language()
        try:
            for lang, use_ko in (('ko', True), ('en', False)):
                i18n.set_language(lang)
                for x, y, z in vectors:
                    vec, az, el, off, in_front, aligned = radar_local_to_compass_vector(x, y, z)
                    snap = CompassSnapshot(
                        active=True,
                        in_front=in_front,
                        prev_dir=(1 if in_front else 3),
                        raw_x=0,
                        raw_y=0,
                        vector=vec,
                        azimuth_deg=az,
                        elevation_deg=el,
                        off_axis_deg=off,
                        aligned=aligned,
                        validated=True,
                        source='compass',
                    )
                    expected = format_compass_direction(snap)
                    actual = format_neutral_3d_bearing(x, y, z, ko=use_ko)
                    self.assertEqual(actual, expected, f'Mismatch ({lang}) for {(x, y, z)}')
        finally:
            i18n.set_language(prev_lang)

        # Fail-closed on non-finite / boolean coordinates.
        self.assertEqual(format_neutral_3d_bearing(float('nan'), 0.0, 1.0, ko=True), '')
        self.assertEqual(format_neutral_3d_bearing(True, 0.0, 1.0, ko=False), '')  # type: ignore[arg-type]

    def test_star_status_readout_ko_and_en(self) -> None:
        scoop_snap = RadarSnapshot(visible=True, spheres=(_make_sphere(0.6, 0.25, 0.8, radius=0.15, is_hazard=False),))
        close_snap = RadarSnapshot(visible=True, spheres=(_make_sphere(0.6, 0.25, 0.8, radius=0.35, is_hazard=False),))
        ko_close = format_star_status_readout(close_snap, ko=True)
        en_close = format_star_status_readout(close_snap, ko=False)
        self.assertIn('근접', ko_close)
        self.assertIn('close', en_close)
        ko_scoop = format_star_status_readout(
            scoop_snap,
            heat_pct=48.0,
            fuel_main=16.0,
            fuel_capacity=32.0,
            star_class='K',
            has_fuel_scoop=True,
            ko=True,
        )
        self.assertIn('가까운 항성', ko_scoop)
        self.assertIn('앞쪽, 오른쪽', ko_scoop)
        self.assertIn('위험 반경 밖', ko_scoop)
        self.assertIn('K형 채취 가능', ko_scoop)
        self.assertIn('열 48%', ko_scoop)
        self.assertIn('연료 50%', ko_scoop)
        self.assertNotIn('선회', ko_scoop)
        self.assertNotIn('기수를', ko_scoop)
        self.assertNotIn('km', ko_scoop.lower())
        self.assertNotIn('ls', ko_scoop.lower())

        en_scoop = format_star_status_readout(
            scoop_snap,
            heat_pct=48.0,
            fuel_main=16.0,
            fuel_capacity=32.0,
            star_class='K',
            has_fuel_scoop=True,
            ko=False,
        )
        self.assertIn('Nearest star', en_scoop)
        self.assertIn('ahead, right', en_scoop)
        self.assertIn('outside hazard zone', en_scoop)
        self.assertIn('class K scoopable', en_scoop)
        self.assertIn('heat 48%', en_scoop)
        self.assertIn('fuel 50%', en_scoop)
        self.assertNotIn('pitch', en_scoop.lower())
        self.assertNotIn('km', en_scoop.lower())
        self.assertNotIn('ls', en_scoop.lower())

        # Non-scoopable star + missing fuel scoop.
        ko_non = format_star_status_readout(
            scoop_snap,
            star_class='T',
            has_fuel_scoop=False,
            ko=True,
        )
        self.assertIn('연료 스쿠프 미장착', ko_non)
        self.assertIn('T형 채취 불가', ko_non)
        en_non = format_star_status_readout(
            scoop_snap,
            star_class='T',
            has_fuel_scoop=False,
            ko=False,
        )
        self.assertIn('no fuel scoop', en_non)
        self.assertIn('class T non-scoopable', en_non)

        # Active scooping with rate + critical hazard heat.
        haz_snap = RadarSnapshot(visible=True, spheres=(_make_sphere(0.0, 0.0, -1.0, radius=0.8, is_hazard=True),))
        ko_active = format_star_status_readout(
            haz_snap,
            scooping=True,
            scoop_rate_text='248/s',
            overheating=True,
            heat_pct=84.0,
            ko=True,
        )
        self.assertIn('열권 근접', ko_active)
        self.assertIn('연료 채취 중 248/s', ko_active)
        self.assertIn('열 84% 위험', ko_active)
        en_active = format_star_status_readout(
            haz_snap,
            scooping=True,
            scoop_rate_text='248/s',
            overheating=True,
            heat_pct=84.0,
            ko=False,
        )
        self.assertIn('in thermal hazard zone', en_active)
        self.assertIn('scooping fuel 248/s', en_active)
        self.assertIn('heat 84% critical', en_active)

        # Near-planet non-hazard body is honestly labeled as planet/body.
        ko_planet = format_star_status_readout(scoop_snap, body_is_planet=True, ko=True)
        en_planet = format_star_status_readout(scoop_snap, body_is_planet=True, ko=False)
        self.assertIn('행성 근접', ko_planet)
        self.assertIn('near planet', en_planet)

        # Docked, landed, inactive radar, no spheres.
        self.assertIn('도킹', format_star_status_readout(None, docked=True, ko=True))
        self.assertIn('Docked', format_star_status_readout(None, docked=True, ko=False))
        self.assertIn('착륙', format_star_status_readout(None, landed=True, ko=True))
        self.assertIn('Landed', format_star_status_readout(None, landed=True, ko=False))
        self.assertIn('비활성', format_star_status_readout(RadarSnapshot(visible=False), ko=True))
        self.assertIn('inactive', format_star_status_readout(RadarSnapshot(visible=False), ko=False))
        self.assertIn('없습니다', format_star_status_readout(RadarSnapshot(visible=True), ko=True))
        self.assertIn('No nearby star', format_star_status_readout(RadarSnapshot(visible=True), ko=False))

    def test_hostile_status_readout_normal_supercruise_and_fallbacks_ko_and_en(self) -> None:
        # Rim-clamped farther hostile (distance_norm=0.95) vs closer hostile (1.4km, norm=1.0).
        far_h = _make_blip(-0.95, 0.0, 0.0, affiliation='hostile_red', distance_norm=0.95, distance_m=4200.0)
        near_h = _make_blip(
            0.5, 0.2, 0.85,
            affiliation='hostile_red',
            targeted=True,
            hollow=True,
            distance_norm=1.0,
            distance_m=1400.0,
            closing_speed_mps=65.0,
        )
        neutral = _make_blip(0.0, 0.0, 0.2, affiliation='neutral_orange', distance_m=200.0)
        snap = RadarSnapshot(visible=True, blips=(far_h, near_h, neutral))

        ko_ns = format_hostile_status_readout(snap, supercruise=False, target_name='Pirate A', ko=True)
        self.assertIn('적대 2척', ko_ns)
        self.assertIn('가장 가까운 적(플레이어)', ko_ns)
        self.assertIn('1.4km', ko_ns)
        self.assertIn('접근 중', ko_ns)
        self.assertIn('잠금 중 Pirate A', ko_ns)

        en_ns = format_hostile_status_readout(snap, supercruise=False, target_name='Pirate A', ko=False)
        self.assertIn('2 hostiles', en_ns)
        self.assertIn('nearest CMDR', en_ns)
        self.assertIn('1.4 km', en_ns)
        self.assertIn('closing', en_ns)
        self.assertIn('locked Pirate A', en_ns)

        # Supercruise: fail-closed bearing-only (never leak meter/km distance from synthetic blip).
        unlocked_h = _make_blip(-0.6, -0.25, -0.7, affiliation='hostile_red', distance_m=1800.0, closing_speed_mps=90.0)
        sc_snap = RadarSnapshot(visible=True, blips=(unlocked_h,))
        ko_sc = format_hostile_status_readout(sc_snap, supercruise=True, ko=True)
        en_sc = format_hostile_status_readout(sc_snap, supercruise=True, ko=False)
        self.assertIn('적대 1척', ko_sc)
        self.assertIn('뒤쪽', ko_sc)
        self.assertIn('미잠금', ko_sc)
        self.assertNotIn('1.8km', ko_sc)
        self.assertNotIn('접근 중', ko_sc)
        self.assertIn('1 hostile', en_sc)
        self.assertIn('behind', en_sc)
        self.assertIn('unlocked', en_sc)
        self.assertNotIn('1.8 km', en_sc)
        self.assertNotIn('closing', en_sc)

        # No hostiles + armed ships distinguished separately.
        armed_b = _make_blip(0.6, 0.0, 0.8, affiliation='armed_orange', hardpoints=True, distance_m=2100.0)
        armed_snap = RadarSnapshot(visible=True, blips=(armed_b, neutral))
        ko_arm = format_hostile_status_readout(armed_snap, supercruise=False, ko=True)
        en_arm = format_hostile_status_readout(armed_snap, supercruise=False, ko=False)
        self.assertIn('적대 표적 없음', ko_arm)
        self.assertIn('무장 전개 함선 1척', ko_arm)
        self.assertIn('2.1km', ko_arm)
        self.assertIn('No hostile targets', en_arm)
        self.assertIn('1 armed ship', en_arm)
        self.assertIn('2.1 km', en_arm)

        # Neutral-only radar never misclassifies neutral orange ship as hostile.
        neutral_only = RadarSnapshot(visible=True, blips=(neutral,))
        self.assertIn('감지된 적대 표적이 없습니다', format_hostile_status_readout(neutral_only, ko=True))
        self.assertIn('No hostile targets detected', format_hostile_status_readout(neutral_only, ko=False))

    def test_star_class_resolution_and_fuel_scoop_detection(self) -> None:
        self.assertIsNone(detect_fuel_scoop_installed(None, loadout_modules=None))
        self.assertFalse(detect_fuel_scoop_installed({'Modules': [{'Item': 'int_shieldgenerator_size3'}]}))
        self.assertTrue(detect_fuel_scoop_installed({'Modules': [{'Item': 'int_fuelscoop_size4_class5'}]}))
        self.assertTrue(detect_fuel_scoop_installed(None, loadout_modules=[{'Item': 'Int_FuelScoop_Size2'}]))

        # Matching tracked star wins.
        self.assertEqual(
            resolve_current_system_star_class('Dromi', tracked_star=('dromi', 'K')),
            'K',
        )
        # Mismatched tracked star is ignored rather than leaking stale class.
        self.assertIsNone(
            resolve_current_system_star_class('Matet', tracked_star=('Dromi', 'K')),
        )
        # NavRoute fallback works when current system appears in route.
        nav_route = {'Route': [{'StarSystem': 'Matet', 'StarClass': 'G'}, {'StarSystem': 'Sharur', 'StarClass': 'M'}]}
        self.assertEqual(
            resolve_current_system_star_class('Matet', tracked_star=('Dromi', 'K'), nav_route=nav_route),
            'G',
        )
        # Fail-closed when system_name or tracked system name is missing (never leak previous star class).
        self.assertIsNone(
            resolve_current_system_star_class(None, tracked_star=('Dromi', 'K')),
        )
        self.assertIsNone(
            resolve_current_system_star_class('Dromi', tracked_star=(None, 'K')),
        )
        self.assertEqual(
            resolve_current_system_star_class(None, tracked_star=(None, 'K')),
            'K',
        )

    def test_star_status_overheating_fallback_and_brown_dwarf_thermal_cue_ko_en(self) -> None:
        # Overheating=True with heat_pct=None must still report overheating and thermal hazard zone.
        snap = RadarSnapshot(visible=True, spheres=(_make_sphere(0.6, 0.25, 0.8, radius=0.15, is_hazard=False),))
        ko_ov = format_star_status_readout(snap, overheating=True, heat_pct=None, ko=True)
        en_ov = format_star_status_readout(snap, overheating=True, heat_pct=None, ko=False)
        self.assertIn('열권 근접', ko_ov)
        self.assertIn('과열 위험', ko_ov)
        self.assertNotIn('위험 반경 밖', ko_ov)
        self.assertIn('in thermal hazard zone', en_ov)
        self.assertIn('overheating', en_ov)
        self.assertNotIn('outside hazard zone', en_ov)

        # Live Class T brown dwarf replay (session 20261220T135454Z-7a5356a5):
        # is_hazard=False with heat 84% must NOT say "outside hazard zone" / "위험 반경 밖".
        t_dwarf = RadarSnapshot(
            visible=True,
            spheres=(_make_sphere(2.883, -0.648, -0.854, radius=0.453, is_hazard=False),),
        )
        ko_t = format_star_status_readout(t_dwarf, heat_pct=84.0, star_class='T', has_fuel_scoop=False, ko=True)
        en_t = format_star_status_readout(t_dwarf, heat_pct=84.0, star_class='T', has_fuel_scoop=False, ko=False)
        self.assertIn('열권 근접', ko_t)
        self.assertIn('열 84% 위험', ko_t)
        self.assertNotIn('위험 반경 밖', ko_t)
        self.assertIn('in thermal hazard zone', en_t)
        self.assertIn('heat 84% critical', en_t)
        self.assertNotIn('outside hazard zone', en_t)

    def test_poll_loop_star_class_lifecycle_and_reset_symmetry(self) -> None:
        import queue
        from unittest.mock import patch

        from elite_access.runtime.poll_loop import PollLoopMixin

        class _FakeReader:
            reader_run_id = 'test-run'

            def __init__(self) -> None:
                self.pending: list = []

            def poll_samples(self):
                out = list(self.pending)
                self.pending.clear()
                return out

            def drain_diagnostics(self):
                return []

        class _NullMonitor:
            def reset(self) -> None:
                pass

        class _NullEngine:
            last_rejection = None

            def invalidate_official_source(self, *args, **kwargs) -> None:
                pass

            def read_state(self, state_id: str):
                return SimpleNamespace(status='unknown', value=None, reason=None, evidence=())

        class _NullController:
            def consume_official(self, event, item):
                return []

        class _FakePollWorker(PollLoopMixin):
            def __init__(self) -> None:
                self.stop = threading.Event()
                self.state = {'product_running': True}
                self.input_observer = None
                self.install = {'executable': 'EliteDangerous64.exe'}
                self.signature = {'sig': 'test'}
                self.provider = SimpleNamespace(status=lambda: {'reason': None}, poll=lambda: ())
                self.engine = _NullEngine()
                self.controller = _NullController()
                self.reader = _FakeReader()
                self.readers = [('journal', self.reader)]
                self.eddn_contributor = None
                self.post_jump_avoidance = None
                self.dashboard_gate = None
                self.horizon_beacon = None
                self.docking_beacon = None
                self.proximity_beacon = None
                self.spatial_beacon = None
                self.combat_audio = None
                self.compass_align = None
                self.ship_computer_monitor = _NullMonitor()
                self.flight_monitor = _NullMonitor()
                self.attitude_monitor = _NullMonitor()
                self.planetary_monitor = _NullMonitor()
                self.docking_monitor = _NullMonitor()
                self.combat_survival_monitor = _NullMonitor()
                self.combat_tactical_monitor = _NullMonitor()
                self.obstacle_advisor = _NullMonitor()
                self.star_avoidance = _NullMonitor()
                self._whisper_gate = _NullMonitor()
                for q_name in (
                    '_ship_computer_samples', '_orbital_samples', '_docking_samples',
                    '_combat_survival_samples', '_collision_samples', '_radar_samples',
                    '_post_jump_complete_queue', '_post_jump_abort_queue', '_escape_aligned_queue',
                    'hotkey_commands',
                ):
                    setattr(self, q_name, queue.SimpleQueue())
                self._pending_jump_star_class = None
                self._current_system_star_class = ('Dromi', 'K')
                self._current_ship_name = 'SideWinder'
                self._escape_align_active = False
                self._escape_probe_active = False
                self._last_sc_destination_drop = False
                self._last_fsd_jump_arrival_mono = 0.0
                self._pending_fsd_jump_arrival = None

            def poll_acquisition(self) -> None:
                pass

            def _announce_access_limits(self, menu_reason) -> None:
                pass

            def _is_managed_ui_provider(self, provider) -> bool:
                return False

            def _release_fsd_charge_gap_hold(self, ev_kind) -> None:
                pass

            def _reset_enhanced_beacon_state(self, **kwargs) -> None:
                pass

            def _drain_queue(self, q) -> None:
                while not q.empty():
                    q.get_nowait()

            def _drain_current_menu_records(self) -> None:
                pass

            def _poll_companions(self, now_mono) -> None:
                pass

            def _sync_dashboard_context(self) -> None:
                pass

            def _sync_eddn_context(self) -> None:
                pass

            def _apply_pending_settings(self) -> None:
                pass

            def _poll_ship_computer_monitor(self, **kwargs) -> None:
                pass

            def _poll_flight_monitor(self, **kwargs) -> None:
                pass

            def _poll_attitude_monitor(self, **kwargs) -> None:
                pass

            def _poll_docking_monitor(self, **kwargs) -> None:
                pass

            def _poll_fss_speech(self, **kwargs) -> None:
                pass

            def _poll_combat_survival_monitor(self, **kwargs) -> None:
                pass

            def _poll_combat_tactical_monitor(self, **kwargs) -> None:
                pass

            def _poll_collision_monitor(self, **kwargs) -> None:
                pass

            def _poll_radar_monitor(self, **kwargs) -> None:
                pass

            def _drain_enhanced_speech(self) -> None:
                pass

            def _poll_compass_angle_whisper(self) -> None:
                pass

            def _drain_dashboard_commands(self) -> None:
                pass

            def _poll_escape_align(self) -> None:
                pass

            def _drain_post_jump_events(self) -> None:
                pass

            def _drain_focus_events(self) -> None:
                pass

            def _publish_state(self, *args, **kwargs) -> None:
                pass

            def _input_exit_transition(self):
                return None

            def _read_valid_state(self, state_id):
                return None

            def _observe_status_fuel(self, payload):
                return []

            def _drain_pending_settings(self) -> None:
                pass

            def _poll_dashboard(self) -> None:
                pass

            def _poll_escape_aligned(self) -> None:
                pass

            def _poll_post_jump_complete(self) -> None:
                pass

            def command_messages(self):
                return []

            def process_commands(self, *args, **kwargs) -> None:
                pass

            def publish(self, *args, **kwargs) -> None:
                pass

            def refresh_speech(self) -> None:
                pass

            def retained_game(self):
                return {'status': 'running'}

            def record(self, source, kind, payload):
                pass

            def deliver(self, msgs):
                pass

        def _ev(kind: str, payload: dict):
            return SimpleNamespace(source='journal', kind=kind, payload=payload)

        w = _FakePollWorker()
        with (
            patch('elite_access.runtime.poll_loop.common.executable_signature', return_value={'sig': 'test'}),
            patch('elite_access.runtime.poll_loop.ordered_official_batch', side_effect=lambda samples, diags, **kw: [('sample', s) for s in samples]),
            patch('elite_access.runtime.poll_loop.append_official_sample', side_effect=lambda rec, item, **kw: {'kind': item.kind, 'payload': item.payload}),
        ):
            # 1) Hyperspace StartJump immediately clears previous system star class and stores pending.
            w.reader.pending.append(_ev('StartJump', {'JumpType': 'Hyperspace', 'StarSystem': 'WISE J004945', 'StarClass': 'T'}))
            w.poll(throttle_official=False, _owner_verified=True)
            self.assertIsNone(w._current_system_star_class)
            self.assertEqual(w._pending_jump_star_class, ('WISE J004945', 'T'))

            # 2) Intermediate Location during jump preserves pending star class.
            w.reader.pending.append(_ev('Location', {'StarSystem': 'WISE J004945', 'Docked': False}))
            w.poll(throttle_official=False, _owner_verified=True)
            self.assertEqual(w._pending_jump_star_class, ('WISE J004945', 'T'))

            # 3) FSDJump without StarClass promotes matching pending star class and clears pending.
            w.reader.pending.append(_ev('FSDJump', {'StarSystem': 'WISE J004945'}))
            w.poll(throttle_official=False, _owner_verified=True)
            self.assertEqual(w._current_system_star_class, ('WISE J004945', 'T'))
            self.assertIsNone(w._pending_jump_star_class)

            # 4) Unnamed pending star class never bleeds into a named FSDJump.
            w._pending_jump_star_class = (None, 'K')
            w.reader.pending.append(_ev('FSDJump', {'StarSystem': 'Matet'}))
            w.poll(throttle_official=False, _owner_verified=True)
            self.assertIsNone(w._current_system_star_class)
            self.assertIsNone(w._pending_jump_star_class)

            # 5) Supercruise StartJump clears any stale pending star class.
            w._pending_jump_star_class = ('Sharur', 'G')
            w.reader.pending.append(_ev('StartJump', {'JumpType': 'Supercruise'}))
            w.poll(throttle_official=False, _owner_verified=True)
            self.assertIsNone(w._pending_jump_star_class)

        # 6) _reset_session_runtime_state clears both attributes.
        w._pending_jump_star_class = ('Sharur', 'G')
        w._current_system_star_class = ('Dromi', 'K')
        w._reset_session_runtime_state(awaiting_cockpit_location=True, ship_destroyed=False)
        self.assertIsNone(w._pending_jump_star_class)
        self.assertIsNone(w._current_system_star_class)

    def test_hotkeys_mixin_dispatch_regression_and_out_of_game_block(self) -> None:
        rad = RadarSnapshot(
            visible=True,
            spheres=(_make_sphere(0.6, 0.25, 0.8, radius=0.25, is_hazard=False),),
            blips=(_make_blip(0.5, 0.2, 0.85, affiliation='hostile_red', distance_m=1200.0),),
        )
        worker = _DummyHotkeyWorker(
            states={
                'vehicle.docked': False,
                'vehicle.landed': False,
                'flight.supercruise': False,
                'flight.scooping_fuel': False,
                'warning.overheating': False,
                'location.system': 'Dromi',
                'fuel.main': 16.0,
                'ship.fuel_capacity': 32.0,
            },
            radar_snap=rad,
            companions={'ModulesInfo': {'Modules': [{'Item': 'int_fuelscoop_size3'}]}},
        )
        worker._current_system_star_class = ('Dromi', 'K')
        worker._latest_heat_pct = 45.0
        worker._latest_heat_pct_mono = time.monotonic()

        prev_lang = i18n.current_language()
        try:
            for lang in ('ko', 'en'):
                i18n.set_language(lang)
                worker.delivered.clear()
                worker.recorded.clear()

                worker._handle_hud_hotkey('star_status')
                self.assertEqual(len(worker.delivered), 1)
                self.assertEqual(worker.delivered[0].scope, 'hud_query')
                self.assertEqual(worker.recorded[0][1], 'star_status_read')

                worker._handle_hud_hotkey('hostile_status')
                self.assertEqual(len(worker.delivered), 2)
                self.assertEqual(worker.recorded[1][1], 'hostile_status_read')

                # Left Alt + G regression check stays intact.
                worker._handle_hud_hotkey('compass_angle')
                self.assertEqual(len(worker.delivered), 3)
                self.assertEqual(worker.recorded[2][1], 'compass_angle_read')

            # Out-of-game guard blocks both new hotkeys silently.
            worker.delivered.clear()
            worker._blocked = True
            worker._handle_hud_hotkey('star_status')
            worker._handle_hud_hotkey('hostile_status')
            self.assertEqual(worker.delivered, [])
        finally:
            i18n.set_language(prev_lang)

    def test_zero_fuel_capacity_falls_back_to_positive_capacity_ko_en(self) -> None:
        rad = RadarSnapshot(
            visible=True,
            spheres=(_make_sphere(0.6, 0.25, 0.8, radius=0.15, is_hazard=False),),
        )
        prev_lang = i18n.current_language()
        try:
            for lang, expected_pct, expected_tons in (
                ('ko', '연료 50%', '연료 16.0톤'),
                ('en', 'fuel 50%', 'fuel 16.0 tons'),
            ):
                with self.subTest(lang=lang):
                    i18n.set_language(lang)
                    # 1) ship.fuel_capacity=0.0 and main_capacity=0.0 -> falls back to _ship_feedback._fuel_capacity
                    w1 = _DummyHotkeyWorker(
                        states={
                            'vehicle.docked': False,
                            'vehicle.landed': False,
                            'flight.scooping_fuel': False,
                            'warning.overheating': False,
                            'fuel.main': 16.0,
                            'ship.fuel_capacity': 0.0,
                        },
                        radar_snap=rad,
                    )
                    w1._latest_ship_state_snapshot = lambda: SimpleNamespace(
                        fuel=SimpleNamespace(main_current=16.0, main_capacity=0.0),
                    )
                    w1.controller = SimpleNamespace(_ship_feedback=SimpleNamespace(_fuel_capacity=32.0))
                    txt1, _ = build_star_status_readout(w1)
                    self.assertIn(expected_pct, txt1)
                    self.assertNotIn(expected_tons, txt1)

                    # 2) ship.fuel_capacity=0.0 and main_capacity=32.0 -> uses ShipStateHub capacity
                    w2 = _DummyHotkeyWorker(
                        states={
                            'vehicle.docked': False,
                            'vehicle.landed': False,
                            'flight.scooping_fuel': False,
                            'warning.overheating': False,
                            'fuel.main': 16.0,
                            'ship.fuel_capacity': 0.0,
                        },
                        radar_snap=rad,
                    )
                    w2._latest_ship_state_snapshot = lambda: SimpleNamespace(
                        fuel=SimpleNamespace(main_current=16.0, main_capacity=32.0),
                    )
                    txt2, _ = build_star_status_readout(w2)
                    self.assertIn(expected_pct, txt2)

                    # 3) All capacities 0.0/None -> safely emits raw tons
                    w3 = _DummyHotkeyWorker(
                        states={
                            'vehicle.docked': False,
                            'vehicle.landed': False,
                            'flight.scooping_fuel': False,
                            'warning.overheating': False,
                            'fuel.main': 16.0,
                            'ship.fuel_capacity': 0.0,
                        },
                        radar_snap=rad,
                    )
                    w3._latest_ship_state_snapshot = lambda: SimpleNamespace(
                        fuel=SimpleNamespace(main_current=16.0, main_capacity=0.0),
                    )
                    w3.controller = SimpleNamespace(_ship_feedback=SimpleNamespace(_fuel_capacity=0.0))
                    txt3, _ = build_star_status_readout(w3)
                    self.assertIn(expected_tons, txt3)
        finally:
            i18n.set_language(prev_lang)

    def test_hostile_hud_target_distance_expands_astronomical_units_respecting_ko_override(self) -> None:
        tgt_h = _make_blip(0.5, 0.2, 0.85, affiliation='hostile_red', targeted=True, distance_m=None)
        snap = RadarSnapshot(visible=True, blips=(tgt_h,))
        prev_lang = i18n.current_language()
        try:
            for env_lang, raw_dist, exp_ko, exp_en in (
                ('en', '4.2 Mm', '4.2 메가미터', '4.2 megameters'),
                ('ko', '4.2 Mm', '4.2 메가미터', '4.2 megameters'),
                ('en', '12.5 Ls', '12.5 광초', '12.5 light seconds'),
                ('ko', '1.8 kLs', '1.8 킬로광초', '1.8 kilo light seconds'),
                ('en', '2.5 Mm', '2.5 메가미터', '2.5 megameters'),
            ):
                with self.subTest(env_lang=env_lang, raw_dist=raw_dist):
                    i18n.set_language(env_lang)
                    ko_sc = format_hostile_status_readout(
                        snap, supercruise=True, target_name='Pirate A', target_distance=raw_dist, ko=True,
                    )
                    en_sc = format_hostile_status_readout(
                        snap, supercruise=True, target_name='Pirate A', target_distance=raw_dist, ko=False,
                    )
                    self.assertIn(exp_ko, ko_sc)
                    self.assertNotIn(raw_dist, ko_sc)
                    self.assertIn(exp_en, en_sc)
                    self.assertNotIn(raw_dist, en_sc)

            # Normal-space targeted fallback expands Mm while preserving km untouched.
            ko_ns_mm = format_hostile_status_readout(
                snap, supercruise=False, target_name='Pirate A', target_distance='2.5 Mm', ko=True,
            )
            en_ns_mm = format_hostile_status_readout(
                snap, supercruise=False, target_name='Pirate A', target_distance='2.5 Mm', ko=False,
            )
            self.assertIn('2.5 메가미터', ko_ns_mm)
            self.assertIn('2.5 megameters', en_ns_mm)

            ko_ns_km = format_hostile_status_readout(
                snap, supercruise=False, target_name='Pirate A', target_distance='2.22km', ko=True,
            )
            en_ns_km = format_hostile_status_readout(
                snap, supercruise=False, target_name='Pirate A', target_distance='2.22km', ko=False,
            )
            self.assertIn('2.22km', ko_ns_km)
            self.assertIn('2.22km', en_ns_km)
        finally:
            i18n.set_language(prev_lang)

    def test_launcher_help_mentions_alt_f_and_alt_e_bilingually(self) -> None:
        self.assertIn('왼쪽 Alt + F', _SHORTCUT_HELP_KO)
        self.assertIn('왼쪽 Alt + E', _SHORTCUT_HELP_KO)
        self.assertIn('Left Alt + F', _SHORTCUT_HELP_EN)
        self.assertIn('Left Alt + E', _SHORTCUT_HELP_EN)

    def test_star_status_uses_native_body_class_and_danger_rgba_ko_en(self) -> None:
        # Planet/moon with high heat & is_danger_rgba=True NEVER misreports as star.
        for bcls, ko_sub, en_sub in (
            ('planet', '행성 근접', 'near planet'),
            ('moon', '위성 근접', 'near moon'),
            ('other_celestial', '가장 가까운 천체', 'Nearest celestial body'),
        ):
            with self.subTest(body_class=bcls):
                sp = _make_sphere(0.0, 0.2, 1.5, radius=0.35, is_hazard=False, is_danger_rgba=True, body_class=bcls)
                snap = RadarSnapshot(visible=True, spheres=(sp,))
                ko_txt = format_star_status_readout(snap, heat_pct=88.0, body_is_planet=False, ko=True)
                en_txt = format_star_status_readout(snap, heat_pct=88.0, body_is_planet=False, ko=False)
                self.assertIn(ko_sub, ko_txt)
                self.assertIn('진입 금지 반경 근접', ko_txt)
                self.assertNotIn('가까운 항성', ko_txt)
                self.assertIn(en_sub, en_txt)
                self.assertIn('near exclusion zone', en_txt)
                self.assertNotIn('Nearest star', en_txt)

        # Native body_class='star' with is_danger_rgba=True reports star thermal hazard even when body_is_planet=True.
        star_sp = _make_sphere(0.2, 0.1, 2.0, radius=0.40, is_hazard=False, is_danger_rgba=True, body_class='star')
        star_snap = RadarSnapshot(visible=True, spheres=(star_sp,))
        ko_star = format_star_status_readout(star_snap, heat_pct=55.0, body_is_planet=True, ko=True)
        en_star = format_star_status_readout(star_snap, heat_pct=55.0, body_is_planet=True, ko=False)
        self.assertIn('가까운 항성', ko_star)
        self.assertIn('열권 근접', ko_star)
        self.assertIn('Nearest star', en_star)
        self.assertIn('in thermal hazard zone', en_star)


if __name__ == '__main__':
    unittest.main()
