"""Offline KO/EN regression tests for Combat Issues #117/#118/#122 (seamless post-jump
3D beacon combat handoff) and #123 (ShipStateHub DefenceSystem shield/hull fallback)."""
from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))

from elite_access.accessibility import AccessibilityEngine
from elite_access.combat_arbiter import BeaconModeDecision
from elite_access.combat_tactical_monitor import CombatTacticalMonitor
from elite_access.dashboard import ShipDashboard
from elite_access.runtime.dashboard_sync import DashboardSyncMixin
from elite_access.runtime.dashboard_tactical_sync import DashboardTacticalSyncMixin
from elite_access.runtime.enhanced_beacon_sync import EnhancedBeaconSyncMixin
from elite_access.runtime.monitors_tactical import TacticalMonitorsMixin
from elite_access.runtime.radar_compass import RadarCompassMixin
from elite_access.ui import UIProvider
from native.hubs.ship_state.views import ShipDefenceView, ShipHeatView, ShipStateSnapshot


def _v2_bindings() -> dict:
    return {
        'confirmed': True,
        'actions_by_context': {
            'ship': {
                'UseShieldCell': [{'key': 'Key_V', 'modifiers': ['Key_LeftShift']}],
                'DeployHeatSink': [{'key': 'Key_X', 'modifiers': ['Key_LeftShift']}],
                'DeployHardpointToggle': [{'key': 'Key_U', 'modifiers': ['Key_LeftControl']}],
                'HyperSuperCombination': [{'key': 'Key_J', 'modifiers': ['Key_LeftControl']}],
            },
        },
    }


class SeamlessBeaconAndDefenceFallbackTests(unittest.TestCase):
    def test_seamless_beacon_activates_combat_audio_radar_20hz_and_tears_down_cleanly(self):
        class _FakeBeacon:
            def __init__(self):
                self.enabled = False
                self.combat_states = []
                self.snaps = []
                self.duck_scales = []
            def set_enabled(self, v): self.enabled = bool(v)
            def set_combat_state(self, *, pursuit=False, yield_to_crosshair=False):
                self.combat_states.append((pursuit, yield_to_crosshair))
            def set_duck_scale(self, s): self.duck_scales.append(s)
            def update_compass(self, snap, **_kw): self.snaps.append(snap)
            def update_context(self, **_kw): pass
            def status(self): return {'enabled': self.enabled, 'backend_error': None}

        class _FakeCombatAudio:
            def __init__(self):
                self.enabled = False
                self.crosshair = []
                self.hostiles = []
            def set_enabled(self, v): self.enabled = bool(v)
            def update_context(self, **_kw): pass
            def update_crosshair(self, s): self.crosshair.append(s)
            def update_hostiles(self, h): self.hostiles.append(h)
            def status(self): return {'enabled': self.enabled, 'backend_error': None}

        class _FakeProvider(UIProvider):
            def __init__(self):
                self.compass_calls = []
                self.radar_calls = []
            def set_compass_streaming(self, active, callback=None):
                self.compass_calls.append((bool(active), callback))
            def set_radar_monitoring(self, active, callback=None, interval_s=0.35):
                self.radar_calls.append((bool(active), interval_s))
            def set_orbital_monitoring(self, *_a, **_kw): pass
            def set_docking_monitoring(self, *_a, **_kw): pass
            def set_collision_monitoring(self, *_a, **_kw): pass
            def set_combat_survival_monitoring(self, *_a, **_kw): pass
            def latest_native_status_dict(self, max_age_s=6.0):
                return None
            def latest_ship_state_snapshot(self, max_age_s=6.0):
                return None
            def latest_hud_snapshot(self, max_age_s=2.5):
                return None

        class _DummyRt(EnhancedBeaconSyncMixin, RadarCompassMixin, DashboardTacticalSyncMixin):
            def __init__(self):
                self.spatial_beacon = _FakeBeacon()
                self.combat_audio = _FakeCombatAudio()
                self.compass_align = SimpleNamespace(enabled=False, set_enabled=lambda v: setattr(self.compass_align, 'enabled', bool(v)), update_compass=lambda _s: None, update_context=lambda **_kw: None, status=lambda: {'enabled': self.compass_align.enabled})
                self.provider = _FakeProvider()
                self.post_jump_avoidance = None
                self.collider_soundscape = None
                self.enhanced_router = None
                self.turn_countdown = None
                self.star_avoidance = None
                self.proximity_beacon = None
                self.docking_beacon = None
                self.horizon_beacon = None
                self.engine = SimpleNamespace(read_state=lambda _s: SimpleNamespace(status='current', value=False, evidence=()))
                self.state = {}
                self._enhanced_lock = threading.RLock()
                self._enhanced_speech_queue = None
                self._manual_beacon_enabled = False
                self._seamless_beacon_auto_active = False
                self._scoop_auto_beacon_active = False
                self._interdiction_auto_beacon_active = False
                self._escape_align_active = False
                self._escape_probe_active = False
                self._last_beacon_mode_decision = None
                self._last_crosshair_locked = False
                self._last_compass_snap = SimpleNamespace(active=True, source='compass', in_front=True, azimuth_deg=40.0, elevation_deg=0.0, off_axis_deg=40.0)
                self._last_compass_was_inactive = False
                self._radar_samples = SimpleNamespace(put=lambda _s: None)
                self._cached_flight_flags = {
                    'supercruise': False, 'hardpoints': True, 'in_danger': True,
                    'combat_in_range': True, 'firing_cone_enter_deg': 10.0, 'firing_cone_exit_deg': 13.0,
                }
                self._cached_combat_context_active = True
                self._radar_monitor_active = False
                self._radar_monitor_interval_s = 0.35
                self._orbital_monitor_active = False
                self._orbital_hud_live = False
                self._orbital_hold_level = False
                self._last_orbital_body_name = None
                self._last_orbital_pitch_deg = None
                self._last_valid_near_planet_mono = 0.0
                self._docking_monitor_active = False
                self._docking_monitor_interval_s = 0.35
                self._docking_pad_live = False
                self._docking_error_announced = False
                self._collision_monitor_active = False
                self._cs_monitor_active = False
                self._cs_monitor_interval_s = 1.1
                self._cs_monitor_read_combat = True
                self._horizon_beacon_enabled = False
                self._horizon_error_announced = False
                self._proximity_error_announced = False
                self._proximity_error_spoken_beacon = None
                self._escape_align_is_jump = False
                self.bindings = {}
                self.dashboard_gate = None
                self.input_observer = None
                self.attitude_monitor = SimpleNamespace(reset=lambda: None)
                self.planetary_monitor = SimpleNamespace(reset=lambda: None)
                self._last_dashboard_sync_key = 'old'
                self._latest_radar_snap = None
                self._latest_radar_snap_mono = 0.0
                self._latest_radar_target_pos = None
                self._latest_radar_target_mono = 0.0
            def _ensure_beacon_and_align(self): pass
            def _sync_dashboard_context(self): pass
            def _drain_queue(self, _q): pass
            def _is_managed_ui_provider(self, _p): return False
            def _bindings_fingerprint(self): return ()
            def _build_dashboard_sync_key(self, **_kw): return ('k',)
            def _resolve_boost_guard_target(self, **_kw): return (None, False)
            def _resolve_flight_axis_vks(self): return ()
            def deliver(self, _m): pass
            def record(self, *_a, **_kw): pass

        rt = _DummyRt()
        # 1. Seamless post-jump activation turns on BOTH spatial_beacon and combat_audio
        self.assertTrue(rt._activate_seamless_beacon())
        self.assertTrue(rt._seamless_beacon_auto_active)
        self.assertFalse(rt._manual_beacon_enabled)
        self.assertTrue(rt.spatial_beacon.enabled)
        self.assertTrue(rt.combat_audio.enabled)

        # 2. Drop to normal-space combat -> radar target overrides background nav compass and drives crosshair + hostiles
        rad_snap = SimpleNamespace(
            visible=True,
            targeted_position=(0.05, 0.02, 0.99),
            blips=(
                SimpleNamespace(targeted=True, affiliation='hostile_red', hardpoints=True, x=0.05, y=0.02, z=0.99, distance_norm=0.4),
                SimpleNamespace(targeted=False, affiliation='hostile_red', hardpoints=True, x=-0.5, y=0.0, z=-0.8, distance_norm=0.5),
            ),
        )
        rt._on_radar_sample(rad_snap)
        self.assertIsNotNone(rt._last_beacon_mode_decision)
        self.assertEqual(rt._last_beacon_mode_decision.mode, 'combat_crosshair')
        self.assertTrue(rt.combat_audio.crosshair and rt.combat_audio.crosshair[-1].locked)
        self.assertEqual(len(rt.combat_audio.hostiles[-1]), 1)

        # 3. 20 Hz (0.05s) combat radar polling activates even when only _seamless_beacon_auto_active is True
        rt._sync_dashboard_assists_and_monitors(
            _is_true=lambda sid: sid == 'controls.hardpoints',
            cargo_scoop_now=False, dash_open=False, docked_now=False,
            docking_granted=False, docking_mon_active=False, docking_pad_live=False,
            fsd_charging_now=False, gui_focus=0, horizon_err=None, hyperdrive_now=False,
            interdicted_now=False, is_fg=True, landed_now=False, landing_gear_now=False,
            near_planet_now=False, overheating_now=False, post_jump_active=False,
            prox_hud_active=False, rev=1, scooping_now=False, supercruise_now=False,
            ui_text_input=False, vehicle_ctx='ship', want_escape_align=False,
            want_escape_probe=False,
        )
        self.assertEqual(rt._radar_monitor_interval_s, 0.05)

        # 4. Docked / LoadGame clear_seamless=True teardown cleanly disables & clears combat_audio and latches
        rt._reset_enhanced_beacon_state(clear_seamless=True)
        self.assertFalse(rt._seamless_beacon_auto_active)
        self.assertFalse(rt.spatial_beacon.enabled)
        self.assertFalse(rt.combat_audio.enabled)
        self.assertIsNone(rt.combat_audio.crosshair[-1])
        self.assertEqual(rt.combat_audio.hostiles[-1], ())
        self.assertIsNone(rt._last_beacon_mode_decision)
        self.assertFalse(rt._last_crosshair_locked)

    def test_path_clear_chime_suppressed_in_combat_interdiction_and_escape_align(self):
        class _FakeSoundscape:
            def __init__(self):
                self.chimes = 0
                self.colliders = []
            def update_context(self, **_kw): pass
            def update_colliders(self, c): self.colliders.append(c)
            def play_path_clear_chime(self): self.chimes += 1
            def status(self): return {'chimes': self.chimes}

        class _FakeRouter:
            leading_around = False
            def evaluate(self, *_a, **_kw):
                return SimpleNamespace(
                    colliders=(),
                    path_just_cleared=True,
                    beacon_duck_scale=1.0,
                    detour_active=False,
                    detour_kind=None,
                    detour_entered=False,
                    guided_snapshot=None,
                    to_record=lambda: {},
                )

        class _DummyEnh(EnhancedBeaconSyncMixin):
            def __init__(self, *, combat=False, interdicted=False, escape=False, beacon_enabled=True):
                self._enhanced_lock = threading.RLock()
                self.stop = threading.Event()
                self.enhanced_router = _FakeRouter()
                self.collider_soundscape = _FakeSoundscape()
                self.spatial_beacon = SimpleNamespace(enabled=beacon_enabled, set_duck_scale=lambda _s: None, update_compass=lambda _c, **_kw: None)
                self.compass_align = None
                self.turn_countdown = None
                self.engine = SimpleNamespace(read_state=lambda _s: SimpleNamespace(status='current', value=False, evidence=()))
                self.state = {}
                self._proximity_audio_enabled = True
                self._escape_align_active = escape
                self._last_beacon_mode_decision = BeaconModeDecision('combat_crosshair', 'test', False, True, True, True) if combat else None
                self._ctx_interdicted = interdicted
            def _snapshot_enhanced_context(self, *, from_callback=False):
                return {
                    'docked': False, 'supercruise': False, 'glide': False, 'overheating': False,
                    'scooping': False, 'interdicted': self._ctx_interdicted, 'docking_computer': False,
                    'gui_focus': 0, 'dash_open': False, 'is_fg': True, 'post_jump_active': False,
                    'near_planet': False, 'body_name': None, 'dest_name': None,
                    'approach_bid': None, 'dest_bid': None, 'verbosity': 'normal',
                }
            def _latest_ship_state_snapshot(self): return None
            def _fresh_heat_pct(self): return None

        for kw in ({'combat': True}, {'interdicted': True}, {'escape': True}):
            rt = _DummyEnh(**kw)
            rt._evaluate_enhanced_beacon(compass_snap=SimpleNamespace(active=True, source='compass', in_front=True, off_axis_deg=10.0), enqueue_speech=False)
            self.assertEqual(rt.collider_soundscape.chimes, 0, msg=f'chime should be suppressed for {kw}')

        rt_nav = _DummyEnh()
        rt_nav._evaluate_enhanced_beacon(compass_snap=SimpleNamespace(active=True, source='compass', in_front=True, off_axis_deg=10.0), enqueue_speech=False)
        self.assertEqual(rt_nav.collider_soundscape.chimes, 1)

    def test_issue123_defence_system_fallback_tactical_dashboard_and_hostile_hud_upgrade(self):
        # 1. Tactical monitor falls back to ShipStateHub DefenceSystem when HUD shield/hull text is None or non-numeric
        class _FakeProvider(UIProvider):
            def __init__(self, h): self._h = h
            def has_active_ui_context(self): return False
            def latest_combat_snapshot(self, max_age_s=2.5): return None
            def latest_hud_snapshot(self, max_age_s=2.5): return self._h
            def latest_compass_snapshot(self, max_age_s=1.5):
                return SimpleNamespace(active=True, source='compass', in_front=True, off_axis_deg=5.0)

        class _FakeEngine:
            def __init__(self, shields_up=True):
                self.shields_up = shields_up
            def read_state(self, sid):
                vals = {
                    'navigation.gui_focus': 0,
                    'vehicle.shields_up': self.shields_up,
                    'controls.pips': (2.0, 2.0, 2.0),
                    'vehicle.shield': None,
                    'vehicle.hull': None,
                }
                return SimpleNamespace(status='current', value=vals.get(sid, False), evidence=())
            def companion_snapshot(self, kind):
                if kind == 'ModulesInfo':
                    return {'Modules': [
                        {'Slot': 'Slot04', 'Item': 'int_shieldcellbank_size4_class3'},
                        {'Slot': 'TinyHardpoint1', 'Item': 'hpt_heatsinklauncher_turret_tiny'},
                    ]}
                return None
            def loadout_modules(self): return []
            def make_message(self, text, prio, key, scope='status'):
                return SimpleNamespace(text=text, priority=prio, key=key, scope=scope)

        class _DummyTactical(TacticalMonitorsMixin):
            def __init__(self, ship_snap, hud_snap, *, shields_up=True):
                self.engine = _FakeEngine(shields_up=shields_up)
                self.combat_tactical_monitor = CombatTacticalMonitor()
                self.dashboard_gate = self.controller = self.combat_audio = None
                self.bindings = _v2_bindings()
                self._cached_flight_flags = {'hardpoints': True, 'in_danger': True}
                self._latest_radar_snap = SimpleNamespace(
                    visible=True,
                    blips=(SimpleNamespace(targeted=True, affiliation='hostile_red', hardpoints=True, x=0.0, y=0.0, z=0.8, distance_norm=0.4),),
                )
                self._latest_radar_snap_mono = time.monotonic()
                self.provider = _FakeProvider(hud_snap)
                self._ship_snap = ship_snap
                self.delivered = []
            def _refresh_flight_flags_cache(self): return self._cached_flight_flags
            def _radar_combat_flags(self): return (True, True, True, True)
            def _resolve_live_compass_snapshot(self, snap, **_kw): return snap
            def _latest_ship_state_snapshot(self): return self._ship_snap
            def _fresh_heat_pct(self): return None
            def deliver(self, msgs): self.delivered.extend(msgs)
            def record(self, *_a, **_kw): pass

        # HUD shield_text is non-numeric ('Recharging') and hull_text is None; DefenceSystem provides 80% -> 30%
        snap_hi = ShipStateSnapshot(captured_mono=time.monotonic(), defence=ShipDefenceView(hull_ratio=1.0, shield_ratio=0.80, shields_up=True))
        hud_non_num = SimpleNamespace(target_name='Pirate', target_distance='120 m', legal_plate_text=None,
                                      target_shield_pct=100, target_hull_text='100%', shield_text='Recharging', hull_text=None, heat_text=None)
        rt = _DummyTactical(snap_hi, hud_non_num)
        rt._poll_combat_tactical_monitor()
        # Review #6 follow-up: background source='compass' must NOT trigger target collision alert
        self.assertFalse(any(m.key.startswith('combat:range_collision') for m in rt.delivered))

        rt._ship_snap = ShipStateSnapshot(captured_mono=time.monotonic(), defence=ShipDefenceView(hull_ratio=1.0, shield_ratio=0.30, shields_up=True))
        rt.provider._h = SimpleNamespace(target_name='Pirate', target_distance='800 m', legal_plate_text=None,
                                         target_shield_pct=100, target_hull_text='100%', shield_text=None, hull_text=None, heat_text=None)
        rt._poll_combat_tactical_monitor()
        self.assertTrue(any(m.key.startswith('combat:scb_window') and 'Shift+V' in m.text for m in rt.delivered))
        self.assertTrue(any(m.key.startswith('combat:pips_sys') for m in rt.delivered))

        # Shields down + DefenceSystem hull 55% triggers withdrawal alert even with HUD hull_text=None
        rt.engine.shields_up = False
        rt._ship_snap = ShipStateSnapshot(captured_mono=time.monotonic(), defence=ShipDefenceView(hull_ratio=0.55, shield_ratio=0.0, shields_up=False))
        rt._poll_combat_tactical_monitor()
        self.assertTrue(any(m.key.startswith('combat:withdraw_threshold') for m in rt.delivered))

        # 2. '/' ShipDashboard reads live ShipStateHub DefenceSystem shield & hull when HUD text is absent/non-numeric
        eng = AccessibilityEngine()
        ship_snap = ShipStateSnapshot(
            captured_mono=time.monotonic(),
            defence=ShipDefenceView(hull_ratio=0.88, shield_ratio=0.72, shields_up=True),
            heat=ShipHeatView(heat_ratio=0.42),
        )
        dash = ShipDashboard(eng, ship_state_snapshot_getter=lambda: ship_snap)
        dash.set_hud_snapshot(SimpleNamespace(shield_text='Recharging', hull_text=None, heat_text=None))
        items = {it.id: it.value_text for it in dash._build_category_items('ship')}
        self.assertIn('72%', items['ship.shields'])
        self.assertIn('88%', items['ship.hull'])
        self.assertIn('42%', items['ship.hull'])

        # 3. dashboard_sync upgrades HUD topic to 'all' (0.45s) when radar_has_hostile (rad_h) is True
        class _HudProv(UIProvider):
            def __init__(self): self.hud_calls = []
            def in_text_input(self): return False
            def set_gui_focus(self, *_a, **_kw): pass
            def latest_compass_snapshot(self, max_age_s=1.5): return None
            def set_hud_monitoring(self, active, *, callback=None, topic='distance', interval_s=1.25):
                self.hud_calls.append((bool(active), topic, interval_s))
            def set_ship_computer_monitoring(self, *_a, **_kw): pass
            def set_combat_survival_monitoring(self, *_a, **_kw): pass
            def set_orbital_monitoring(self, *_a, **_kw): pass
            def set_docking_monitoring(self, *_a, **_kw): pass
            def set_collision_monitoring(self, *_a, **_kw): pass
            def set_radar_monitoring(self, *_a, **_kw): pass

        class _DummySync(DashboardSyncMixin):
            def __init__(self):
                self.engine = SimpleNamespace(
                    catalog_revision=1,
                    read_state=lambda sid: SimpleNamespace(status='current', value=(0 if sid == 'navigation.gui_focus' else ('ship' if sid == 'context.vehicle' else False)), evidence=()),
                )
                self.provider = _HudProv()
                self.dashboard_gate = SimpleNamespace(is_open=False, configure=lambda **_kw: None)
                self.spatial_beacon = self.horizon_beacon = self.docking_beacon = self.proximity_beacon = None
                self.combat_audio = self.compass_align = self.post_jump_avoidance = self.ship_computer_monitor = None
                self.bindings = {}
                self._manual_beacon_enabled = False
                self._seamless_beacon_auto_active = False
                self._last_beacon_mode_decision = None
                self._cached_combat_context_active = False
                self._hud_monitor_active = True
                self._hud_monitor_topic = 'distance'
                self._hud_monitor_interval_s = 1.25
                self._last_dashboard_sync_key = ('same',)
                self._beacon_error_announced = self._horizon_error_announced = False
                self._docking_error_announced = self._proximity_error_announced = self._combat_audio_error_announced = False
                self._prev_fsd_jump_flag = self._escape_align_active = self._escape_probe_active = False
                self._scoop_auto_beacon_active = self._interdiction_auto_beacon_active = False
                self._scoop_auto_suppressed = self._interdiction_auto_suppressed = False
                self._pending_fsd_jump_arrival = self._fsd_charge_started_mono = None
                self._docking_granted_active = self._docking_pad_live = self._docking_monitor_active = False
                self._orbital_monitor_active = self._orbital_hud_live = self._near_body_for_escape = False
                self._last_valid_near_planet_mono = 0.0
                self._ship_destroyed = self._hyperspace_jump_in_progress = False
                self._flight_hud_samples = SimpleNamespace(put=lambda _s: None)
                self._ship_computer_samples = SimpleNamespace(put=lambda _s: None)
                self._sc_monitor_active = False
                self._sc_monitor_interval_s = 1.0
            def _engine_catalog_revision(self): return 1
            def _bindings_fingerprint(self): return ()
            def _build_dashboard_sync_key(self, **_kw): return ('same',)
            def _read_valid_state(self, sid):
                if sid == 'navigation.gui_focus': return 0
                if sid == 'context.vehicle': return 'ship'
                return False
            def _resolve_toggle_binding(self, _ctx): return (0xBF, False)
            def _check_odyssey_on_foot_warning(self, _ctx): pass
            def _refresh_flight_flags_cache(self): return {}
            def _resolve_live_compass_snapshot(self, s, **_kw): return s
            def _radar_combat_flags(self): return (True, True, False, False)
            def _is_game_foreground(self): return True
            def _sync_dashboard_assists_and_monitors(self, **_kw): pass

        ds = _DummySync()
        ds._sync_dashboard_context()
        self.assertEqual(ds._hud_monitor_topic, 'all')
        self.assertEqual(ds._hud_monitor_interval_s, 0.45)


if __name__ == '__main__':
    unittest.main()
