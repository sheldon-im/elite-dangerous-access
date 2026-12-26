"""Offline regression tests for Phase 1 blind combat awareness fixes."""
from __future__ import annotations

import math
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from elite_access.i18n import use_language
from elite_access.runtime import ProductWorker
from elite_access.star_avoidance import StarAvoidanceAdvisor, format_blip_bearing
from native.radar_bridge import RadarBlip, RadarSnapshot
from native.scaleform.models import CompassSnapshot


def _make_blip(
    x: float,
    y: float,
    z: float,
    *,
    affiliation: str = 'armed_orange',
    hardpoints: bool = True,
    targeted: bool = False,
) -> RadarBlip:
    dist = math.sqrt(x * x + y * y + z * z)
    deg = math.degrees(math.atan2(x, z)) % 360.0 if (abs(x) > 1e-6 or abs(z) > 1e-6) else 0.0
    hr = int((deg + 15.0) // 30.0) % 12 or 12
    uy = y / dist if dist > 1e-5 else 0.0
    elev = 'above' if uy >= 0.25 else ('below' if uy <= -0.25 else 'level')
    return RadarBlip(
        shape='pyramid' if hardpoints else 'cube',
        hollow=False,
        hardpoints=hardpoints,
        targeted=targeted,
        affiliation=affiliation,
        x=x,
        y=y,
        z=z,
        rgba=(0.95, 0.65, 0.0, 1.0),
        distance_norm=dist,
        clock=hr,
        elevation=elev,
    )


def _stub_worker(*, hardpoints: bool = True, in_danger: bool = False) -> ProductWorker:
    w = ProductWorker.__new__(ProductWorker)
    w.provider = None
    w.bindings = {
        'confirmed': True,
        'actions_by_context': {
            'ship': {
                'CycleNextTarget': [{'device': 'Keyboard', 'key': 'Key_G', 'modifiers': []}],
            },
        },
    }
    w.spatial_beacon = Mock()
    w.compass_align = Mock()
    w.post_jump_avoidance = None
    w.star_avoidance = StarAvoidanceAdvisor()
    w._radar_samples = Mock()
    w._manual_beacon_enabled = True
    w._latest_radar_target_pos = None
    w._latest_radar_target_mono = 0.0
    w._latest_radar_snap = None
    w._latest_radar_snap_mono = 0.0
    w._last_scoop_out_of_cone_snap = None
    w._last_scoop_out_of_cone_mono = 0.0
    w._last_compass_was_inactive = False
    w._last_compass_snap = None
    w._orbital_monitor_active = False
    w._orbital_hud_live = False

    from elite_access.accessibility import AccessibilityEngine
    valid_ids = {e.id for e in AccessibilityEngine().list_states()}

    def _read_state(sid: str):
        if sid not in valid_ids:
            raise KeyError(sid)
        val = None
        if sid == 'controls.hardpoints':
            val = hardpoints
        elif sid == 'warning.danger':
            val = in_danger
        return SimpleNamespace(status='current', value=val, evidence=())

    w.engine = SimpleNamespace(
        read_state=_read_state,
        make_message=lambda text, prio, key, scope='dashboard': (text, prio, key, scope),
    )
    w.delivered = []
    w.recorded = []
    w.deliver = lambda msgs: w.delivered.extend(msgs)
    w.record = lambda src, kind, payload: w.recorded.append((src, kind, payload))
    w._recent_destination_name = lambda: None
    w._fresh_hud_target_meta = lambda max_age_s=3.0: ('Solar Fluke', '5.42km')
    return w


class CombatPhase1AwarenessTests(unittest.TestCase):
    def test_locked_radar_target_beats_inactive_compass_and_uses_pure_audio_aiming(self):
        w = _stub_worker(hardpoints=True)
        now = time.monotonic()
        w._latest_radar_target_pos = (0.12, 0.35, 0.93)
        w._latest_radar_target_mono = now
        inactive_cmp = CompassSnapshot(active=False, in_front=False, prev_dir=0, source='compass')

        w._on_compass_sample(inactive_cmp)
        beacon_snap = w.spatial_beacon.update_compass.call_args[0][0]
        self.assertIsNotNone(beacon_snap)
        self.assertEqual(beacon_snap.source, 'radar_target')
        self.assertEqual(beacon_snap.target_name, 'Solar Fluke')
        self.assertEqual(beacon_snap.target_distance, '5.42km')
        # A-option pure audio aiming: CompassAlignAssist must NOT receive combat radar_target.
        w.compass_align.update_compass.assert_called_with(None)

        # Even with beacon OFF, on-demand Alt+G resolves the locked radar target instead of "No destination".
        w._manual_beacon_enabled = False
        for lang, expected_tok in (('ko', 'Solar Fluke'), ('en', 'Solar Fluke')):
            with self.subTest(lang=lang), use_language(lang):
                w.delivered.clear()
                w._handle_compass_angle_hotkey()
                spoken = w.delivered[-1][0]
                self.assertIn(expected_tok, spoken)
                self.assertIn('5.42km', spoken)
                self.assertNotIn('선택된 목적지 없음', spoken)
                self.assertNotIn('No destination selected', spoken)

    def test_stale_frozen_location_pointer_overridden_by_unlocked_armed_ship_on_radar(self):
        w = _stub_worker(hardpoints=True)
        rear_armed = _make_blip(0.05, 0.34, -0.94, affiliation='armed_orange', hardpoints=True, targeted=False)
        rad = RadarSnapshot(visible=True, blips=(rear_armed,), targeted_position=None)
        w._on_radar_sample(rad)

        frozen_lp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, raw_x=18954, raw_y=0,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0, off_axis_deg=0.0,
            aligned=True, validated=True, source='location_pointer', target_name='Target',
        )
        eff = w._resolve_live_compass_snapshot(frozen_lp, allow_radar_fallback=True)
        self.assertIsNotNone(eff)
        self.assertEqual(eff.source, 'radar_contact')
        self.assertFalse(eff.in_front)

        # Genuine active moving tutorial waypoint (aligned=False, arrow visible) must NOT be overridden.
        active_lp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, raw_x=9000, raw_y=1,
            vector=(0.8, 0.6, 0.0), azimuth_deg=53.0, elevation_deg=0.0, off_axis_deg=53.0,
            aligned=False, validated=True, source='location_pointer', target_name='Target',
        )
        eff_active = w._resolve_live_compass_snapshot(active_lp, allow_radar_fallback=True)
        self.assertEqual(eff_active.source, 'location_pointer')

    def test_radar_summary_includes_elevation_degrees_target_meta_and_unlocked_state(self):
        adv = StarAvoidanceAdvisor()
        locked_blip = _make_blip(0.08, 0.38, 0.92, affiliation='neutral_orange', hardpoints=False, targeted=True)
        snap_locked = RadarSnapshot(visible=True, blips=(locked_blip,), targeted_position=(0.08, 0.38, 0.92))
        armed_blip = _make_blip(0.05, -0.35, 0.93, affiliation='armed_orange', hardpoints=True, targeted=False)
        snap_armed = RadarSnapshot(visible=True, blips=(armed_blip,), targeted_position=None)

        self.assertIn('22도', format_blip_bearing(locked_blip, ko=True))
        self.assertIn('22 degrees', format_blip_bearing(locked_blip, ko=False))

        ko_locked = adv.format_radar_summary(snap_locked, target_name='Solar Fluke', target_distance='5.42km', ko=True)
        en_locked = adv.format_radar_summary(snap_locked, target_name='Solar Fluke', target_distance='5.42km', ko=False)
        self.assertIn('Solar Fluke, 5.42km', ko_locked)
        self.assertIn('위 22도', ko_locked)
        self.assertIn('Solar Fluke, 5.42km', en_locked)
        self.assertIn('up 22 degrees', en_locked)

        ko_armed = adv.format_radar_summary(snap_armed, ko=True)
        en_armed = adv.format_radar_summary(snap_armed, ko=False)
        self.assertIn('미잠금', ko_armed)
        self.assertIn('아래 21도', ko_armed)
        self.assertIn('unlocked', en_armed)
        self.assertIn('down 21 degrees', en_armed)

    def test_no_hostiles_in_range_coaches_cycle_next_target_key(self):
        from queue import SimpleQueue
        w = _stub_worker(hardpoints=True)
        armed_blip = _make_blip(0.05, 0.2, 0.97, affiliation='armed_orange', hardpoints=True, targeted=False)
        w._latest_radar_snap = RadarSnapshot(visible=True, blips=(armed_blip,))
        w._latest_radar_snap_mono = time.monotonic()
        w._ship_computer_samples = SimpleQueue()
        w.stop = Mock(is_set=lambda: False)
        w.controller = SimpleNamespace(verbosity='normal')
        w.dashboard_gate = None
        w.input_gate = None
        w.input_observer = None
        w.state = {}
        w._docking_computer_active = False
        w._proximity_audio_enabled = False
        w.proximity_beacon = None
        w.obstacle_advisor = None
        w._sync_dashboard_context = lambda: None
        w.ship_computer_monitor = Mock()
        w.ship_computer_monitor.proximity_active.return_value = False
        w.ship_computer_monitor.recent_impact.return_value = False
        w.ship_computer_monitor.runtime_module_faults.return_value = ()
        w.ship_computer_monitor.update.return_value = [('No hostiles in range', 50, 'sc:log')]

        for lang, expected in (
            ('ko', '적대 표적 없음, G 키로 다음 함선을 선택하세요'),
            ('en', 'No hostile targets in range, press G to cycle next ship'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                w.delivered.clear()
                w._ship_computer_samples.put(SimpleNamespace())
                w._poll_ship_computer_monitor()
                self.assertEqual(w.delivered[-1][0], expected)

        w.ship_computer_monitor.update.return_value = [
            ('Incoming missile warning', 95, 'sc:missile'),
            ('Drive charging', 50, 'sc:fsd_charging'),
        ]
        with use_language('en'):
            w.delivered.clear()
            w._ship_computer_samples.put(SimpleNamespace())
            w._poll_ship_computer_monitor(suppress_speech=True)
            self.assertEqual([d[0] for d in w.delivered], ['Incoming missile warning'])
            w.delivered.clear()
            w._apply_ship_messages(SimpleNamespace())
            self.assertEqual([d[0] for d in w.delivered], ['Incoming missile warning'])
        w.ship_computer_monitor.update.return_value = [('No hostiles in range', 50, 'sc:log')]

        # Non-ship blips (white canister / unresolved signature) must NOT trigger ship-cycle coaching.
        canister = _make_blip(0.1, 0.0, 0.9, affiliation='object_white', hardpoints=False, targeted=False)
        unresolved = _make_blip(-0.2, 0.0, 0.8, affiliation='unresolved', hardpoints=False, targeted=False)
        w._latest_radar_snap = RadarSnapshot(visible=True, blips=(canister, unresolved))
        for lang in ('ko', 'en'):
            with self.subTest(non_ship=lang), use_language(lang):
                w.delivered.clear()
                w._ship_computer_samples.put(SimpleNamespace())
                w._poll_ship_computer_monitor()
                self.assertEqual(w.delivered[-1][0], 'No hostiles in range')

    def test_radar_target_without_hud_meta_never_falls_back_to_nav_destination_and_uses_bound_lock_keys(self):
        w = _stub_worker(hardpoints=True)
        w._recent_destination_name = lambda: 'Mawson Dock'
        w._fresh_hud_target_meta = lambda max_age_s=3.5: (None, None)
        w._latest_radar_target_pos = (0.12, 0.35, 0.93)
        w._latest_radar_target_mono = time.monotonic()
        w._manual_beacon_enabled = False
        w.state = {}
        w._ensure_beacon_and_align = lambda: None
        w._sync_dashboard_context = lambda: None
        w.spatial_beacon.toggle.return_value = True
        w.spatial_beacon.status.return_value = {'enabled': True}
        w.compass_align.status.return_value = {'enabled': False}

        for lang, generic_lbl in (('ko', '표적'), ('en', 'Target')):
            with self.subTest(case='alt_g', lang=lang), use_language(lang):
                w.delivered.clear()
                w._handle_compass_angle_hotkey()
                spoken = w.delivered[-1][0]
                self.assertIn(generic_lbl, spoken)
                self.assertNotIn('Mawson Dock', spoken)
            with self.subTest(case='alt_c', lang=lang), use_language(lang):
                w.delivered.clear()
                w._handle_compass_beacon_toggle()
                spoken = w.delivered[-1][0]
                self.assertIn(generic_lbl, spoken)
                self.assertNotIn('Mawson Dock', spoken)

        # Unlocked radar_contact uses the player's actual verified bindings (CycleNextTarget / SelectTarget).
        w._latest_radar_target_pos = None
        w._latest_radar_target_mono = 0.0
        armed = _make_blip(0.1, 0.0, 0.99, affiliation='armed_orange', hardpoints=True, targeted=False)
        w._latest_radar_snap = RadarSnapshot(visible=True, blips=(armed,), targeted_position=None)
        w._latest_radar_snap_mono = time.monotonic()
        w.bindings['actions_by_context']['ship'] = {
            'CycleNextTarget': [{'device': 'Keyboard', 'key': 'Key_V', 'modifiers': []}],
            'SelectTarget': [{'device': 'Keyboard', 'key': 'Key_F', 'modifiers': []}],
        }
        for lang, expected_hint in (('ko', 'V 또는 F로 잠금'), ('en', 'press V or F to lock')):
            with self.subTest(case='bound_keys', lang=lang), use_language(lang):
                w.delivered.clear()
                w._handle_compass_angle_hotkey()
                spoken = w.delivered[-1][0]
                self.assertIn(expected_hint, spoken)
                self.assertNotIn('Mawson Dock', spoken)

    def test_sync_latest_radar_from_provider_preserves_age_and_clears_when_hidden(self):
        from pathlib import Path
        from elite_access.ui import UIProvider

        w = _stub_worker(hardpoints=True)
        prov = UIProvider(Path('C:/synthetic'), host_check=lambda ctx, _h: None)
        armed = _make_blip(0.1, 0.0, 0.99, affiliation='armed_orange', hardpoints=True, targeted=True)
        rad = RadarSnapshot(visible=True, blips=(armed,), targeted_position=(0.1, 0.0, 0.99))
        # Seed provider with a snapshot captured 1.2s ago; _sync_latest_radar_from_provider must preserve that age.
        with prov._lock:
            prov._last_radar_snapshot = rad
            prov._last_radar_ns = time.monotonic_ns() - int(1.2 * 1_000_000_000)
        w.provider = prov
        now_before = time.monotonic()
        w._sync_latest_radar_from_provider(max_age_s=2.5)
        self.assertIs(w._latest_radar_snap, rad)
        self.assertEqual(w._latest_radar_target_pos, (0.1, 0.0, 0.99))
        self.assertLessEqual(w._latest_radar_snap_mono, now_before - 1.0)
        self.assertLessEqual(w._latest_radar_target_mono, now_before - 1.0)

        # Once provider radar hides or expires, cached target & snapshot are cleared cleanly.
        with prov._lock:
            prov._last_radar_snapshot = RadarSnapshot(visible=False, blips=(), targeted_position=None)
            prov._last_radar_ns = time.monotonic_ns()
        w._sync_latest_radar_from_provider(max_age_s=2.5)
        self.assertIsNone(w._latest_radar_snap)
        self.assertEqual(w._latest_radar_snap_mono, 0.0)
        self.assertIsNone(w._latest_radar_target_pos)
        self.assertEqual(w._latest_radar_target_mono, 0.0)

    def test_combat_context_uses_real_accessibility_engine_warning_danger_and_callback_safety(self):
        import threading
        from elite_access.accessibility import AccessibilityEngine

        w = _stub_worker(hardpoints=False, in_danger=False)
        engine = AccessibilityEngine()
        w.engine = engine
        w._owner_thread_id = threading.get_ident()
        w._cached_combat_context_active = False
        w._cached_engine_target_name = None

        # Retracted hardpoints + real AccessibilityEngine must NOT raise KeyError('warning.in_danger')
        self.assertFalse(w._is_combat_context_active())

        # Non-combat passing neutral ship (>15 deg off-axis) must NOT hijack aligned tutorial waypoint
        neutral_passer = _make_blip(0.6, 0.0, 0.8, affiliation='neutral_orange', hardpoints=False, targeted=False)
        w._on_radar_sample(RadarSnapshot(visible=True, blips=(neutral_passer,), targeted_position=None))
        aligned_lp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, raw_x=18954, raw_y=0,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0, off_axis_deg=0.0,
            aligned=True, validated=True, source='location_pointer', target_name='Waypoint',
        )
        eff_non_combat = w._resolve_live_compass_snapshot(aligned_lp, allow_radar_fallback=True)
        self.assertEqual(eff_non_combat.source, 'location_pointer')

        # Worker-thread callback uses cached combat scalar and never touches engine.read_state
        called_from_worker = []
        w.engine = SimpleNamespace(read_state=lambda sid: called_from_worker.append(sid))
        w._cached_combat_context_active = True
        w._cached_engine_target_name = 'Cached Pirate'
        self.assertTrue(w._is_combat_context_active(from_callback=True))
        self.assertEqual(called_from_worker, [])

        # _on_radar_sample queues snapshot BEFORE beacon push
        order = []
        w._radar_samples = SimpleNamespace(put=lambda s: order.append('put'))
        w._push_effective_compass_to_assists = lambda s: order.append('push')
        w._last_compass_was_inactive = True
        w._on_radar_sample(RadarSnapshot(visible=True, blips=(neutral_passer,), targeted_position=None))
        self.assertEqual(order[0], 'put')


if __name__ == '__main__':
    unittest.main()
