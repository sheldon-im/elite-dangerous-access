"""Offline KO/EN regression tests for PR 4 pure in-memory MiningMonitor, Left Alt+K, and active mining hold."""
from __future__ import annotations

import math
from types import SimpleNamespace
import unittest

from native.radar_bridge import RadarBlip, RadarSnapshot
from native.data_flow.models import (
    CargoItemView,
    DataFlowSnapshot,
    InventoryModulesView,
    RefineryBinView,
    RefineryView,
    ResourceIgnoreListView,
)
from native.ship_state.views import (
    LimpetControllerView,
    ShipAssistView,
    ShipCargoView,
    ShipComputerView,
    ShipMiningView,
    ShipStateSnapshot,
)
from native.universe.models import (
    AsteroidMaterialView,
    LocalEnvironmentView,
    MacroSystemView,
    ReferenceFrame,
    RingAsteroidView,
    UniverseEvent,
    UniverseSnapshot,
)

from elite_access import i18n
from elite_access.dashboard_help import dashboard_help_text
from elite_access.dashboard_input import DashboardKeyGate
from elite_access.launcher_help import _SHORTCUT_HELP_EN, _SHORTCUT_HELP_KO
from elite_access.mining_monitor import (
    MiningMonitor,
    build_ignore_key_set,
    format_prospected_asteroid_briefing,
    is_depletion_ship_computer_text,
    is_resource_ignored,
    normalize_resource_key,
    parse_prospector_remaining_pct,
)
from elite_access.mining_sonar import MiningSonarEngine
from elite_access.mining_sonar_math import (
    ACTIVE_MINING_HOLD_MAX_RANGE_M,
    project_ring_asteroids,
    select_sonar_targets,
)
from elite_access.runtime.hotkeys import HotkeysMixin
from elite_access.runtime.mining_monitor_sync import MiningMonitorSyncMixin
from elite_access.runtime.mining_sonar_sync import MiningSonarSyncMixin
from elite_access.runtime.monitors_flight import FlightMonitorsMixin
from elite_access.ship_computer_monitor import ShipComputerMonitor, translate_ship_computer_message


def _make_ref_frame(origin=(0.0, 0.0, 0.0)) -> ReferenceFrame:
    return ReferenceFrame(
        origin=origin,
        right=(1.0, 0.0, 0.0),
        up=(0.0, 1.0, 0.0),
        forward=(0.0, 0.0, 1.0),
    )


def _make_rock(
    pid: tuple[int, int],
    *,
    fwd_m: float = 250.0,
    right_m: float = 0.0,
    up_m: float = 0.0,
    radius_m: float = 40.0,
    is_prospected: bool = False,
    is_depleted: bool = False,
    content_level: str = '',
    materials: tuple[AsteroidMaterialView, ...] = (),
    motherlode: str = '',
) -> RingAsteroidView:
    dist_m = math.sqrt(fwd_m * fwd_m + right_m * right_m + up_m * up_m)
    surface_m = max(0.0, dist_m - radius_m)
    az_deg = math.degrees(math.atan2(right_m, fwd_m)) if dist_m > 1e-6 else 0.0
    el_deg = math.degrees(math.asin(max(-1.0, min(1.0, up_m / dist_m)))) if dist_m > 1e-6 else 0.0
    return RingAsteroidView(
        persist_id=pid,
        world_pos=(right_m, up_m, fwd_m),
        scale=1.0,
        radius_m=radius_m,
        distance_m=dist_m,
        surface_m=surface_m,
        fwd_m=fwd_m,
        right_m=right_m,
        up_m=up_m,
        azimuth_deg=az_deg,
        elevation_deg=el_deg,
        in_forward_cone=(fwd_m > 0.0),
        is_prospected=is_prospected,
        is_depleted=is_depleted,
        content_level=content_level,
        materials=materials,
        motherlode=motherlode,
    )


def _make_uni(
    asteroids: tuple[RingAsteroidView, ...] = (),
    *,
    in_ring: bool = True,
    ring_addr: int = 0x1000,
    gen: int = 1,
) -> UniverseSnapshot:
    nearest = min((r.surface_m for r in asteroids), default=None) if in_ring else None
    return UniverseSnapshot(
        captured_mono=10.0,
        generation=gen,
        macro=MacroSystemView(star_system='Ross 671', space_zone=('planetary_ring' if in_ring else 'normal_space')),
        local=LocalEnvironmentView(
            in_planetary_ring=in_ring,
            active_ring_cell_count=(2 if in_ring else 0),
            total_asteroids_scanned=len(asteroids),
            asteroids=asteroids,
            nearest_surface_m=nearest,
            has_reference_frame=True,
            ring_addr=(ring_addr if in_ring else 0),
        ),
    )


def _make_ship(
    *,
    prospected_ids: tuple[tuple[int, int], ...] = (),
    active_collectors: int = 2,
    max_collectors: int = 2,
    active_prospectors: int = 1,
    max_prospectors: int = 2,
    controllers_observed: bool = True,
    cargo_used: int = 10,
    cargo_cap: int = 20,
    is_being_scanned: bool = False,
    ship_computer: ShipComputerView | None = None,
    captured_mono: float = 10.0,
) -> ShipStateSnapshot:
    ctrls: list[LimpetControllerView] = []
    if max_collectors > 0:
        ctrls.append(LimpetControllerView(modes=('collector',), active_count=active_collectors, max_active=max_collectors))
    if max_prospectors > 0:
        ctrls.append(LimpetControllerView(modes=('prospector',), active_count=active_prospectors, max_active=max_prospectors))
    return ShipStateSnapshot(
        captured_mono=captured_mono,
        cargo=ShipCargoView(used=cargo_used, capacity=cargo_cap),
        assist=ShipAssistView(is_being_scanned=is_being_scanned),
        ship_computer=ship_computer,
        mining=ShipMiningView(
            controllers=tuple(ctrls),
            prospected_ids=prospected_ids,
            controllers_observed=controllers_observed,
        ),
    )


def _make_df(
    *,
    limpets: int = 12,
    cargo_used: int = 12,
    cargo_cap: int = 20,
    refinery: RefineryView | None = None,
    ignored: tuple[str, ...] = (),
) -> DataFlowSnapshot:
    items = (CargoItemView(name='drones', localised_name='Limpet', count=limpets),) if limpets > 0 else ()
    return DataFlowSnapshot(
        inventory_modules=InventoryModulesView(
            cargo_items=items,
            cargo_used=cargo_used,
            cargo_capacity=cargo_cap,
        ),
        refinery=refinery,
        ignore_list=ResourceIgnoreListView(ignored_resources=ignored),
    )


class _FakeSonarBackend:
    def __init__(self, **_wavs):
        self.calls: list[tuple] = []
        self.closed = False

    def set_primary_3d(self, uvec, gain, pitch):
        self.calls.append(('primary', uvec, gain, pitch))

    def play_aim_chime(self):
        self.calls.append(('aim',))

    def play_range_chime(self):
        self.calls.append(('range',))

    def play_secondary_ping(self, uvec, gain, pitch):
        self.calls.append(('ping', uvec, gain, pitch))

    def close(self):
        self.closed = True


class _FakeEngine:
    def make_message(self, text, priority, key, scope='status'):
        return SimpleNamespace(text=text, priority=priority, key=key, scope=scope)


class _FakeMiningHost(MiningMonitorSyncMixin, MiningSonarSyncMixin, FlightMonitorsMixin, HotkeysMixin):
    def __init__(self):
        self.engine = _FakeEngine()
        self.controller = SimpleNamespace(verbosity='normal')
        self.provider = None
        self.dashboard_gate = SimpleNamespace(is_open=False)
        self.state: dict = {}
        self.delivered: list = []
        self.recorded: list = []
        self.stop = SimpleNamespace(is_set=lambda: False)
        self.mining_monitor = MiningMonitor()
        self.mining_sonar = None
        self.ship_computer_monitor = ShipComputerMonitor()
        self.proximity_beacon = None
        self.obstacle_advisor = None
        self.star_avoidance = None
        self.spatial_beacon = None
        self.compass_align = None
        self._ship_computer_samples = SimpleNamespace(empty=lambda: True)
        self._mining_sonar_enabled = True
        self._mining_sonar_in_ring = False
        self._mining_sonar_error_announced = False
        self._last_mining_sonar_uni_gen = -1
        self._last_mining_sonar_excluded = frozenset()
        self._last_mining_sonar_active_hold = None
        self._pending_mining_sc_texts: list[str] = []
        self._last_mining_ship_sc_key = None
        self._last_beacon_mode_decision = None
        self._last_dashboard_sync_key = 'k'
        self._latest_collision_snap = None
        self._latest_collision_snap_mono = 0.0
        self._latest_radar_snap = None
        self._latest_radar_snap_mono = 0.0
        self._latest_raw_compass_snap = None
        self._latest_raw_compass_snap_mono = 0.0
        self._docking_computer_active = False
        self._escape_align_active = False
        self._cached_flight_flags = {}
        self._uni_snap = None
        self._ship_snap = None
        self._df_snap = None
        self._out_of_game = False
        self._fg = True
        self._state_vals: dict = {
            'context.vehicle': 'ship',
            'vehicle.docked': False,
            'vehicle.landed': False,
            'flight.supercruise': False,
            'flight.fsd_jump': False,
            'flight.glide_mode': False,
            'navigation.gui_focus': 0,
            'warning.interdicted': False,
            'warning.danger': False,
            'controls.cargo_scoop': False,
            'controls.hardpoints': False,
            'controls.hud_analysis_mode': True,
        }

    def _is_in_game_cockpit(self) -> bool:
        return not self._out_of_game

    def _has_explicit_out_of_game_evidence(self) -> bool:
        return self._out_of_game

    def _is_game_foreground(self) -> bool:
        return self._fg

    def _read_valid_state(self, sid: str):
        return self._state_vals.get(sid)

    def _latest_universe_snapshot(self):
        return self._uni_snap

    def _latest_ship_state_snapshot(self):
        return self._ship_snap

    def _latest_data_flow_snapshot(self):
        return self._df_snap

    def _radar_combat_flags(self):
        return (False, False, False, False)

    def _sync_dashboard_context(self):
        pass

    def _heat_alert_family_parts(self, key, text):
        return None

    def deliver(self, msgs):
        self.delivered.extend(msgs)

    def record(self, source, kind, payload):
        self.recorded.append((source, kind, payload))


class TestMiningMonitorCore(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_lang = i18n.current_language()

    def tearDown(self) -> None:
        i18n.set_language(self._orig_lang)

    def test_fair_play_gate_and_ignore_list_matching(self):
        unprospected = _make_rock(
            (1, 1),
            is_prospected=False,
            content_level='High',
            materials=(AsteroidMaterialView(1, 'Platinum', 45.0),),
            motherlode='Void Opals',
        )
        txt, has_wanted = format_prospected_asteroid_briefing(unprospected)
        self.assertEqual(txt, '')
        self.assertFalse(has_wanted)

        self.assertEqual(normalize_resource_key('$coltan_name;'), 'coltan')
        self.assertEqual(normalize_resource_key('Low Temperature Diamonds'), 'lowtemperaturediamonds')
        df = _make_df(ignored=('$coltan_name;', 'lowtemperaturediamond'))
        ign_keys = build_ignore_key_set(df)
        self.assertTrue(is_resource_ignored('Coltan', ign_keys))
        self.assertTrue(is_resource_ignored('Low Temperature Diamonds', ign_keys))
        self.assertFalse(is_resource_ignored('Platinum', ign_keys))

    def test_prospector_auto_briefing_ignore_list_and_hold_ko_en(self):
        for lang, exp_prosp, exp_skip in (
            ('ko', '탐사 완료', '모두 무시 목록 광물'),
            ('en', 'Prospected', 'all minerals ignored'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                clock = [100.0]
                mon = MiningMonitor(clock=lambda: clock[0])

                # Tick 1: seed pre-existing prospected rock silently (no spam on mid-ring attach)
                old_rock = _make_rock(
                    (1, 1),
                    fwd_m=300.0,
                    is_prospected=True,
                    content_level='Low',
                    materials=(AsteroidMaterialView(1, 'Indite', 12.0),),
                )
                r1 = _make_rock((2, 1), fwd_m=240.0, is_prospected=False)
                out1 = mon.update(
                    universe_snap=_make_uni((old_rock, r1), gen=1),
                    ship_snap=_make_ship(prospected_ids=((1, 1),)),
                    data_flow_snap=_make_df(ignored=('lepidolite',)),
                    mining_sonar_enabled=True,
                )
                self.assertEqual(out1.alerts, [])
                self.assertIsNone(out1.active_mining_persist_id)
                self.assertEqual(mon.visited_count(), 1)

                # Tick 2: newly prospected rock within 600 m (mixed wanted + ignored) -> speaks & holds aim
                clock[0] = 102.0
                r1_prosp = _make_rock(
                    (2, 1),
                    fwd_m=240.0,
                    is_prospected=True,
                    content_level='Medium',
                    materials=(
                        AsteroidMaterialView(2, 'Coltan', 27.8),
                        AsteroidMaterialView(3, 'Lepidolite', 11.4),
                    ),
                )
                out2 = mon.update(
                    universe_snap=_make_uni((old_rock, r1_prosp), gen=2),
                    ship_snap=_make_ship(prospected_ids=((1, 1), (2, 1))),
                    data_flow_snap=_make_df(ignored=('lepidolite',)),
                    mining_sonar_enabled=True,
                )
                self.assertEqual(len(out2.alerts), 1)
                self.assertIn(exp_prosp, out2.alerts[0][0])
                self.assertIn('Coltan 27.8%', out2.alerts[0][0])
                self.assertNotIn('Lepidolite', out2.alerts[0][0])
                self.assertEqual(out2.active_mining_persist_id, (2, 1))
                self.assertTrue(out2.active_mining_changed)

                # Tick 3: polling again must not repeat briefing
                clock[0] = 103.0
                out3 = mon.update(
                    universe_snap=_make_uni((old_rock, r1_prosp), gen=3),
                    ship_snap=_make_ship(prospected_ids=((1, 1), (2, 1))),
                    data_flow_snap=_make_df(ignored=('lepidolite',)),
                    mining_sonar_enabled=True,
                )
                self.assertEqual(out3.alerts, [])
                self.assertEqual(out3.active_mining_persist_id, (2, 1))

                # Tick 4: new rock with ALL ignored minerals -> speaks skip and does NOT steal hold
                clock[0] = 105.0
                r2_ign = _make_rock(
                    (3, 1),
                    fwd_m=180.0,
                    is_prospected=True,
                    content_level='High',
                    materials=(AsteroidMaterialView(3, 'Lepidolite', 32.0),),
                )
                out4 = mon.update(
                    universe_snap=_make_uni((old_rock, r1_prosp, r2_ign), gen=4),
                    ship_snap=_make_ship(prospected_ids=((1, 1), (2, 1), (3, 1))),
                    data_flow_snap=_make_df(ignored=('lepidolite',)),
                    mining_sonar_enabled=True,
                )
                self.assertEqual(len(out4.alerts), 1)
                self.assertIn(exp_skip, out4.alerts[0][0])
                self.assertEqual(out4.active_mining_persist_id, (2, 1))

    def test_active_mining_hold_20hz_and_600m_release(self):
        i18n.set_language('ko')
        clock = [200.0]
        mon = MiningMonitor(clock=lambda: clock[0])
        rock_held = _make_rock((10, 1), fwd_m=240.0, radius_m=40.0, is_prospected=False)
        rock_other = _make_rock((11, 1), fwd_m=180.0, right_m=40.0, radius_m=30.0, is_prospected=False)

        mon.update(
            universe_snap=_make_uni((rock_held, rock_other), gen=1),
            ship_snap=_make_ship(),
            data_flow_snap=_make_df(),
            mining_sonar_enabled=True,
        )

        # Prospector attaches to rock_held (200 m surface) even though rock_other is closer (154 m)
        clock[0] = 201.0
        rock_held_p = _make_rock(
            (10, 1),
            fwd_m=240.0,
            radius_m=40.0,
            is_prospected=True,
            content_level='High',
            materials=(AsteroidMaterialView(1, 'Platinum', 35.0),),
        )
        out = mon.update(
            universe_snap=_make_uni((rock_held_p, rock_other), gen=2),
            ship_snap=_make_ship(prospected_ids=((10, 1),)),
            data_flow_snap=_make_df(),
            mining_sonar_enabled=True,
        )
        self.assertEqual(out.active_mining_persist_id, (10, 1))

        # MiningSonarEngine pins held rock as primary while keeping unprospected secondary rock
        sonar = MiningSonarEngine(
            backend_factory=lambda **kw: _FakeSonarBackend(**kw),
            lazy_init=False,
            clock=lambda: clock[0],
            clock_ns=lambda: int(clock[0] * 1e9),
        )
        sonar.set_enabled(True)
        sonar.update_context(in_ring=True, arbiter_allows=True)
        sel = sonar.update_asteroids(
            (rock_held_p, rock_other),
            in_ring=True,
            ref_frame=_make_ref_frame((0.0, 0.0, 0.0)),
            excluded_persist_ids=((10, 1),),
            active_mining_persist_id=(10, 1),
        )
        self.assertIsNotNone(sel.primary)
        self.assertEqual(sel.primary.persist_id, (10, 1))
        self.assertTrue(sel.primary.is_active_mining)
        self.assertEqual(sel.eligible_count, 1)
        self.assertEqual(len(sel.secondary), 1)
        self.assertEqual(sel.secondary[0].persist_id, (11, 1))
        self.assertTrue(sonar.status()['active_mining_hold'])

        # 20 Hz pose ticks backing away from 200 m -> 590 m keep hold; crossing 605 m releases immediately
        for step in range(1, 21):
            clock[0] += 0.05  # 20 Hz tick
            ship_z = -step * 19.5  # moves ship backward along -Z: surface_m grows 219.5 .. 590.0 m
            sel = sonar.update_pose(_make_ref_frame((0.0, 0.0, ship_z)))
            self.assertEqual(sel.primary.persist_id, (10, 1))
            self.assertTrue(sel.primary.is_active_mining)

        # Cross > 600 m surface distance on next 20 Hz tick -> sonar immediately switches to rock_other
        clock[0] += 0.05
        far_frame = _make_ref_frame((0.0, 0.0, -405.0))  # rock_held at z=240, r=40 => surface_m = 605 m
        sel_far = sonar.update_pose(far_frame)
        self.assertIsNotNone(sel_far.primary)
        self.assertEqual(sel_far.primary.persist_id, (11, 1))
        self.assertFalse(sel_far.primary.is_active_mining)

        # MiningMonitor also permanently clears active hold and announces release
        out_far = mon.update(
            universe_snap=_make_uni((rock_held_p, rock_other), gen=3),
            ship_snap=_make_ship(prospected_ids=((10, 1),)),
            data_flow_snap=_make_df(),
            ref_frame=far_frame,
            mining_sonar_enabled=True,
        )
        self.assertIsNone(out_far.active_mining_persist_id)
        self.assertTrue(out_far.active_mining_changed)
        self.assertTrue(any(k == 'mining:hold_released' for _, _, k in out_far.alerts))
        sonar.close()

    def test_depletion_three_pure_ram_signals_and_single_fire_dedup(self):
        self.assertEqual(parse_prospector_remaining_pct('Minerals Remaining 96.83%'), 96.83)
        self.assertEqual(parse_prospector_remaining_pct('Minerals Remaining 0.00%'), 0.0)
        self.assertIsNone(parse_prospector_remaining_pct('Sidewinder'))
        self.assertTrue(is_depletion_ship_computer_text('Asteroid is depleted'))
        self.assertFalse(is_depletion_ship_computer_text('Fragment processed'))

        for lang, exp_dep in (('ko', '소행성 고갈'), ('en', 'Asteroid depleted')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                clock = [300.0]
                mon = MiningMonitor(clock=lambda: clock[0])
                r1 = _make_rock((20, 1), fwd_m=220.0, is_prospected=False)
                mon.update(universe_snap=_make_uni((r1,), gen=1), ship_snap=_make_ship(), data_flow_snap=_make_df())

                clock[0] = 301.0
                r1p = _make_rock(
                    (20, 1),
                    fwd_m=220.0,
                    is_prospected=True,
                    content_level='Medium',
                    materials=(AsteroidMaterialView(1, 'Coltan', 20.0),),
                )
                out_p = mon.update(
                    universe_snap=_make_uni((r1p,), gen=2),
                    ship_snap=_make_ship(prospected_ids=((20, 1),)),
                    data_flow_snap=_make_df(),
                    hud_target_name='Minerals Remaining 35.00%',
                    mining_sonar_enabled=True,
                )
                self.assertEqual(out_p.active_mining_persist_id, (20, 1))

                # Targeted Prospector drops 35% -> 0% AND ShipComputer says 'Asteroid is depleted' on same tick
                clock[0] = 305.0
                out_d = mon.update(
                    universe_snap=_make_uni((r1p,), gen=3),
                    ship_snap=_make_ship(prospected_ids=((20, 1),)),
                    data_flow_snap=_make_df(),
                    hud_target_name='Minerals Remaining 0.00%',
                    ship_computer_texts=('Asteroid is depleted',),
                    mining_sonar_enabled=True,
                )
                dep_alerts = [a for a in out_d.alerts if a[2] == 'mining:asteroid_depleted']
                self.assertEqual(len(dep_alerts), 1)
                self.assertIn(exp_dep, dep_alerts[0][0])
                self.assertIsNone(out_d.active_mining_persist_id)
                self.assertIn((20, 1), out_d.depleted_ids)
                self.assertTrue(out_d.consumed_depletion_text)

                # Subsequent tick with is_depleted=True for same rock must NOT double-fire
                clock[0] = 320.0
                r1_dep = _make_rock((20, 1), fwd_m=220.0, is_prospected=True, is_depleted=True)
                out_d2 = mon.update(
                    universe_snap=_make_uni((r1_dep,), gen=4),
                    ship_snap=_make_ship(prospected_ids=((20, 1),)),
                    data_flow_snap=_make_df(),
                    hud_target_name='Minerals Remaining 0.00%',
                    mining_sonar_enabled=True,
                )
                self.assertEqual(out_d2.alerts, [])

    def test_intervention_alerts_refinery_collectors_cargo_pirate_and_ring_events(self):
        for lang, exp_jam, exp_col, exp_c90, exp_c100, exp_scan, exp_host in (
            ('ko', '정제기 막힘', '활성 수집 림펫 0기', '화물칸 90% 참', '화물칸 가득 참', '행성 고리 스캔 감지', '행성 고리 적대 함선'),
            ('en', 'Refinery jammed', '0 active collector limpets', 'Cargo hold 90% full', 'Cargo hold full', 'Scan detected in ring', '1 hostile ship detected in ring'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                clock = [400.0]
                mon = MiningMonitor(clock=lambda: clock[0])

                # Ring entry via UniverseEvent + starting full of limpets (20/20t) must NOT false-fire cargo full
                enter_ev = UniverseEvent(
                    kind='entered_ring',
                    domain='local',
                    payload={'nearest_surface_m': 420.0},
                    observed_mono=400.0,
                )
                out_in = mon.update(
                    universe_snap=_make_uni((_make_rock((1, 1), fwd_m=460.0),), gen=1),
                    universe_events=(enter_ev,),
                    ship_snap=_make_ship(active_collectors=2, cargo_used=20, cargo_cap=20),
                    data_flow_snap=_make_df(limpets=20, cargo_used=20, cargo_cap=20),
                    mining_sonar_enabled=True,
                )
                self.assertEqual([k for _, _, k in out_in.alerts], ['mining:entered_ring'])

                # Refinery jam (2 full bins + unallocated Coltan)
                clock[0] = 410.0
                jammed_ref = RefineryView(
                    installed=True,
                    capacity=2,
                    bins=(RefineryBinView('Indite', 80), RefineryBinView('Bertrandite', 50)),
                    unallocated=(RefineryBinView('Coltan', 40),),
                )
                out_jam = mon.update(
                    universe_snap=_make_uni((_make_rock((1, 1),),), gen=2),
                    ship_snap=_make_ship(active_collectors=2, cargo_used=12, cargo_cap=20),
                    data_flow_snap=_make_df(limpets=8, cargo_used=12, cargo_cap=20, refinery=jammed_ref),
                )
                self.assertTrue(any(k == 'mining:refinery_jammed' and exp_jam in txt and 'Coltan' in txt for txt, _, k in out_jam.alerts))

                # 0 active collectors + cargo 90% (12 -> 18/20) + low limpets (8 -> 3)
                clock[0] = 430.0
                out_col = mon.update(
                    universe_snap=_make_uni((_make_rock((1, 1),),), gen=3),
                    ship_snap=_make_ship(active_collectors=0, cargo_used=18, cargo_cap=20),
                    data_flow_snap=_make_df(limpets=3, cargo_used=18, cargo_cap=20, refinery=RefineryView(installed=True, capacity=2)),
                )
                keys = {k: txt for txt, _, k in out_col.alerts}
                self.assertIn('mining:collectors_zero', keys)
                self.assertIn(exp_col, keys['mining:collectors_zero'])
                self.assertIn('mining:limpets_low', keys)
                self.assertIn('mining:cargo_90', keys)
                self.assertIn(exp_c90, keys['mining:cargo_90'])

                # Cargo 100% (18 -> 20/20) + pirate scan carrying ore + hostile blip on 3D radar
                clock[0] = 450.0
                hostile_radar = RadarSnapshot(
                    visible=True,
                    blips=(RadarBlip(
                        x=10.0,
                        y=0.0,
                        z=40.0,
                        shape='triangle',
                        hollow=False,
                        hardpoints=True,
                        targeted=False,
                        affiliation='hostile_red',
                        rgba=(1.0, 0.0, 0.0, 1.0),
                        distance_norm=0.4,
                        clock=12,
                        elevation='level',
                        distance_m=1200.0,
                    ),),
                )
                out_danger = mon.update(
                    universe_snap=_make_uni((_make_rock((1, 1),),), gen=4),
                    ship_snap=_make_ship(active_collectors=0, cargo_used=20, cargo_cap=20, is_being_scanned=True),
                    data_flow_snap=_make_df(limpets=3, cargo_used=20, cargo_cap=20),
                    radar_snap=hostile_radar,
                    mining_sonar_enabled=True,
                )
                d_keys = {k: txt for txt, _, k in out_danger.alerts}
                self.assertIn('mining:cargo_full', d_keys)
                self.assertIn(exp_c100, d_keys['mining:cargo_full'])
                self.assertIn('mining:pirate_scan', d_keys)
                self.assertIn(exp_scan, d_keys['mining:pirate_scan'])
                self.assertIn('mining:ring_hostile', d_keys)
                self.assertIn(exp_host, d_keys['mining:ring_hostile'])

                # Ring exit in normal space speaks left_ring and resets ledger
                clock[0] = 460.0
                left_ev = UniverseEvent(kind='left_ring', domain='local', payload={}, observed_mono=460.0)
                out_left = mon.update(
                    universe_snap=_make_uni((), in_ring=False, gen=5),
                    universe_events=(left_ev,),
                    ship_snap=_make_ship(cargo_used=20, cargo_cap=20),
                    data_flow_snap=_make_df(limpets=3, cargo_used=20, cargo_cap=20),
                )
                self.assertEqual([k for _, _, k in out_left.alerts], ['mining:left_ring'])
                self.assertEqual(mon.visited_count(), 0)

    def test_non_hazard_gating_and_supercruise_silent_reset(self):
        i18n.set_language('en')
        mon = MiningMonitor(clock=lambda: 100.0)
        # Enter ring
        mon.update(
            universe_snap=_make_uni((_make_rock((1, 1),),), gen=1),
            ship_snap=_make_ship(),
            data_flow_snap=_make_df(),
        )
        # Menu open suppresses auto-speech for jam & hostile
        jam_ref = RefineryView(
            installed=True,
            capacity=1,
            bins=(RefineryBinView('Coltan', 90),),
            unallocated=(RefineryBinView('Indite', 30),),
        )
        out_menu = mon.update(
            universe_snap=_make_uni((_make_rock((1, 1),),), gen=2),
            ship_snap=_make_ship(is_being_scanned=True),
            data_flow_snap=_make_df(refinery=jam_ref),
            gui_focus=4,
        )
        self.assertEqual(out_menu.alerts, [])

        # Entering Supercruise clears ring state silently without 'Left planetary ring' chatter
        out_sc = mon.update(
            universe_snap=_make_uni((), in_ring=False, gen=3),
            universe_events=(UniverseEvent(kind='left_ring', domain='local', payload={}, observed_mono=101.0),),
            ship_snap=_make_ship(),
            data_flow_snap=_make_df(),
            supercruise=True,
        )
        self.assertEqual(out_sc.alerts, [])
        self.assertFalse(mon.status()['in_ring'])

    def test_fragment_processed_chatter_filter_keeps_refined_and_depleted(self):
        self.assertIsNone(translate_ship_computer_message('Fragment processed', source='log', verbosity='normal'))
        self.assertIsNone(translate_ship_computer_message('Fragment processed', source='log', verbosity='quiet'))
        verb = translate_ship_computer_message('Fragment processed', source='log', verbosity='verbose')
        self.assertIsNotNone(verb)
        self.assertEqual(verb[1], 10)
        # Important mining messages remain active in normal verbosity
        self.assertIsNotNone(translate_ship_computer_message('Coltan refined', source='middle', verbosity='normal'))
        self.assertIsNotNone(translate_ship_computer_message('Asteroid is depleted', source='log', verbosity='normal'))
        self.assertIsNotNone(translate_ship_computer_message('Collection failed', source='log', verbosity='normal'))

    def test_left_alt_k_hotkey_gate_and_full_status_ko_en(self):
        gate = DashboardKeyGate()
        self.assertTrue(gate.handle_key(ord('K'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:mining_status')
        self.assertTrue(gate.handle_key(ord('K'), False))
        # Right Alt (IME toggle) must NOT trigger Left Alt + K
        self.assertFalse(gate.handle_key(ord('K'), True, live_modifiers=(True, False, False), alt_sides=(False, True)))

        for lang, exp_mine, exp_ref, exp_limp, exp_cargo in (
            ('ko', '채굴 중 소행성', '정제기 2/10칸', '수집 림펫 2/2', '화물 15/20톤'),
            ('en', 'Mining asteroid', 'Refinery 2/10 bins', 'collectors 2/2', 'Cargo 15/20t'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                host = _FakeMiningHost()
                r1 = _make_rock((5, 1), fwd_m=240.0, is_prospected=False)
                host._uni_snap = _make_uni((r1,), gen=1)
                host._ship_snap = _make_ship(cargo_used=15, cargo_cap=20)
                host._df_snap = _make_df(
                    limpets=10,
                    cargo_used=15,
                    cargo_cap=20,
                    refinery=RefineryView(
                        installed=True,
                        capacity=10,
                        bins=(RefineryBinView('Coltan', 75), RefineryBinView('Indite', 30)),
                    ),
                    ignored=('lepidolite',),
                )
                host._poll_mining_monitor()

                r1p = _make_rock(
                    (5, 1),
                    fwd_m=240.0,
                    is_prospected=True,
                    content_level='High',
                    materials=(AsteroidMaterialView(1, 'Coltan', 28.0),),
                )
                host._uni_snap = _make_uni((r1p,), gen=2)
                host._ship_snap = _make_ship(prospected_ids=((5, 1),), cargo_used=15, cargo_cap=20)
                host._poll_mining_monitor()
                host.delivered.clear()

                host._handle_hud_hotkey('mining_status')
                self.assertEqual(len(host.delivered), 1)
                spoken = host.delivered[0].text
                self.assertIn(exp_mine, spoken)
                self.assertIn('Coltan 28.0%', spoken)
                self.assertIn(exp_ref, spoken)
                self.assertIn(exp_limp, spoken)
                self.assertIn(exp_cargo, spoken)
                self.assertEqual(host.recorded[-1][1], 'mining_status_read')

        # Help texts stay synchronized in KO & EN
        i18n.set_language('ko')
        self.assertIn('Alt+K', dashboard_help_text())
        self.assertIn('Alt + K', _SHORTCUT_HELP_KO)
        i18n.set_language('en')
        self.assertIn('Alt+K', dashboard_help_text())
        self.assertIn('Alt + K', _SHORTCUT_HELP_EN)

    def test_runtime_ship_computer_depletion_dedup_and_cached_ship_snap_replay_guard(self):
        i18n.set_language('ko')
        host = _FakeMiningHost()
        r1 = _make_rock((8, 1), fwd_m=200.0, is_prospected=False)
        r2 = _make_rock((9, 1), fwd_m=260.0, is_prospected=False)
        host._uni_snap = _make_uni((r1, r2), gen=1)
        host._ship_snap = _make_ship(captured_mono=10.0)
        host._df_snap = _make_df()
        host._poll_mining_monitor()

        # Prospector attaches to r1
        r1p = _make_rock((8, 1), fwd_m=200.0, is_prospected=True, content_level='High', materials=(AsteroidMaterialView(1, 'Coltan', 25.0),))
        host._uni_snap = _make_uni((r1p, r2), gen=2)
        host._ship_snap = _make_ship(prospected_ids=((8, 1),), captured_mono=11.0)
        host._poll_mining_monitor()
        self.assertEqual(host._active_mining_hold_id(), (8, 1))
        host.delivered.clear()

        # ShipComputer depletion handoff consumes raw text and speaks localized cue once
        consumed = host._consume_ship_computer_mining_depletion(['Asteroid is depleted'])
        self.assertTrue(consumed)
        self.assertIsNone(host._active_mining_hold_id())
        self.assertIn((8, 1), host._mining_depleted_ids())
        self.assertEqual(len(host.delivered), 1)
        self.assertIn('소행성 고갈', host.delivered[0].text)

        # Cached ShipStateSnapshot carrying old new_log_entries must NOT falsely deplete r2
        r2p = _make_rock((9, 1), fwd_m=260.0, is_prospected=True, content_level='High', materials=(AsteroidMaterialView(1, 'Platinum', 40.0),))
        cached_sc = ShipComputerView(new_log_entries=('Asteroid is depleted',), log_last_index=42)
        host._uni_snap = _make_uni((r1p, r2p), gen=3)
        host._ship_snap = _make_ship(prospected_ids=((8, 1), (9, 1)), ship_computer=cached_sc, captured_mono=12.0)
        host._poll_mining_monitor()
        # First observation with log_last_index=42 would consume once if active; simulate stale replay:
        host._reset_mining_monitor_state()
        host._uni_snap = _make_uni((r2,), gen=4)
        host._ship_snap = _make_ship(captured_mono=0.0, ship_computer=cached_sc)
        host._poll_mining_monitor()  # observes key (0.0, 42, ('Asteroid is depleted',))
        host._uni_snap = _make_uni((r2p,), gen=5)
        host._ship_snap = _make_ship(prospected_ids=((9, 1),), captured_mono=0.0, ship_computer=cached_sc)
        host._poll_mining_monitor()
        self.assertNotIn((9, 1), host._mining_depleted_ids())
        self.assertEqual(host._active_mining_hold_id(), (9, 1))

    def test_pr249_followup_scoop_suppression_prefers_live_provider_ring_state(self):
        host = _FakeMiningHost()
        host._mining_sonar_enabled = True
        host._mining_sonar_in_ring = True  # stale cached True right as ship exits ring in normal space
        host._uni_snap = _make_uni((), in_ring=False, gen=9)
        self.assertFalse(
            host._is_mining_sonar_ring_suppressing_scoop(
                in_game=True,
                vehicle_ctx='ship',
                docked=False,
                supercruise=False,
            )
        )
        # When live snapshot is unavailable (None), falls back to cached _mining_sonar_in_ring
        host._uni_snap = None
        self.assertTrue(
            host._is_mining_sonar_ring_suppressing_scoop(
                in_game=True,
                vehicle_ctx='ship',
                docked=False,
                supercruise=False,
            )
        )

    def test_alt_g_and_alt_n_reflect_active_mining_hold(self):
        for lang, exp_g, exp_n in (
            ('ko', '채굴 중인 소행성', '채굴 중인 소행성 조준 유지 중'),
            ('en', 'Mining asteroid', 'holding aim on mining asteroid'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                host = _FakeMiningHost()
                sonar = MiningSonarEngine(
                    backend_factory=lambda **kw: _FakeSonarBackend(**kw),
                    lazy_init=False,
                )
                sonar.set_enabled(True)
                sonar.update_context(in_ring=True, arbiter_allows=True)
                host.mining_sonar = sonar
                host._mining_sonar_in_ring = True

                r1 = _make_rock((7, 1), fwd_m=240.0, is_prospected=False)
                host._uni_snap = _make_uni((r1,), gen=1)
                host._ship_snap = _make_ship()
                host._df_snap = _make_df()
                host._poll_mining_monitor()

                r1p = _make_rock(
                    (7, 1),
                    fwd_m=240.0,
                    is_prospected=True,
                    content_level='High',
                    materials=(AsteroidMaterialView(1, 'Coltan', 30.0),),
                )
                host._uni_snap = _make_uni((r1p,), gen=2)
                host._ship_snap = _make_ship(prospected_ids=((7, 1),))
                host._poll_mining_monitor()
                host._poll_mining_sonar()
                host.delivered.clear()

                handled = host._try_mining_sonar_angle_readout()
                self.assertTrue(handled)
                self.assertIn(exp_g, host.delivered[-1].text)

                # Toggling Alt+N off then back on with only the held rock (0 unprospected) uses active-hold wording
                host._mining_sonar_enabled = False
                host.delivered.clear()
                host._handle_mining_sonar_hotkey()
                self.assertIn(exp_n, host.delivered[-1].text)
                sonar.close()


if __name__ == '__main__':
    unittest.main()
