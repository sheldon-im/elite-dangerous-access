"""Bilingual (KO / EN) offline unit tests for OnFootScanner and DashboardKeyGate on-foot chords."""
from __future__ import annotations

import unittest

from elite_access.dashboard_input import (
    VK_END,
    VK_HOME,
    VK_NEXT,
    VK_PRIOR,
    DashboardKeyGate,
)
from elite_access.i18n import use_language
from elite_access.onfoot_scanner import OnFootScanner
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget


def _sample_snapshot() -> HumanoidStateSnapshot:
    pose = OnFootPlayerPose(
        world_pos=(0.0, 0.0, 0.0),
        right=(1.0, 0.0, 0.0),
        up=(0.0, 1.0, 0.0),
        forward=(0.0, 0.0, 1.0),
        heading_deg=45.0,
        gaze_pitch_deg=3.0,
    )
    targets = (
        OnFootTarget(
            target_id='vendor:0x1', category='vendor', kind='inter_astra',
            name='Ambrose Jimenez', role='Inter Astra',
            distance_m=6.4, azimuth_deg=5.0, floor_delta_m=0.0,
        ),
        OnFootTarget(
            target_id='vendor:0x2', category='vendor', kind='pioneer_supplies',
            name='Cienna Maier', role='Pioneer Supplies',
            distance_m=15.0, azimuth_deg=-42.0, floor_delta_m=0.0,
        ),
        OnFootTarget(
            target_id='terminal:0x3', category='terminal', kind='concourse_terminal',
            name='Terminal',
            distance_m=12.0, azimuth_deg=88.0, floor_delta_m=-3.5,
        ),
        OnFootTarget(
            target_id='elevator:0x4', category='elevator', kind='concourse_turbolift',
            name='2',
            distance_m=24.0, azimuth_deg=175.0, floor_delta_m=3.1,
        ),
    )
    return HumanoidStateSnapshot(
        on_foot=True, zone='concourse', pose=pose, targets=targets,
    )


class OnFootScannerTests(unittest.TestCase):
    def test_category_and_target_cycling_and_beacon_retarget_ko_and_en(self) -> None:
        for lang in ('ko', 'en'):
            with use_language(lang):
                scanner = OnFootScanner()
                scanner.update_snapshot(_sample_snapshot())
                # Only populated categories appear (vendor, terminal, elevator — skipping empty npc/ship/interactable)
                self.assertEqual(scanner.active_categories, ('vendor', 'terminal', 'elevator'))
                self.assertEqual(scanner.current_category, 'vendor')

                # Home announces nearest vendor
                home_txt = scanner.announce_current()
                self.assertIn('Inter Astra', home_txt)
                self.assertIn('Ambrose Jimenez', home_txt)

                # PageDown cycles to 2nd vendor
                nxt = scanner.next_target()
                self.assertIn('Pioneer Supplies', nxt)
                self.assertIn('Cienna Maier', nxt)

                # End starts beacon on Pioneer Supplies
                on, tgt, msg = scanner.toggle_beacon()
                self.assertTrue(on)
                self.assertIsNotNone(tgt)
                assert tgt is not None
                self.assertEqual(tgt.target_id, 'vendor:0x2')
                self.assertIn('Pioneer Supplies', msg)

                # Ctrl+PageDown moves to Terminals (lower floor!) and retargets active beacon
                cat_txt = scanner.next_category()
                self.assertEqual(scanner.current_category, 'terminal')
                self.assertEqual(scanner.tracked_target().target_id, 'terminal:0x3')
                if lang == 'ko':
                    self.assertIn('아래층', cat_txt)
                else:
                    self.assertIn('lower floor', cat_txt)

                # Ctrl+PageDown moves to Elevators (upper floor!)
                elev_txt = scanner.next_category()
                self.assertEqual(scanner.current_category, 'elevator')
                if lang == 'ko':
                    self.assertIn('위층', elev_txt)
                else:
                    self.assertIn('upper floor', elev_txt)

                # Ctrl+End speaks zone, compass heading, and level gaze
                ori_txt = scanner.announce_orientation()
                if lang == 'ko':
                    self.assertIn('콩코스', ori_txt)
                    self.assertIn('시선 수평', ori_txt)
                else:
                    self.assertIn('Concourse', ori_txt)
                    self.assertIn('gaze level', ori_txt)

                # End toggles beacon off
                off, tgt_off, off_msg = scanner.toggle_beacon()
                self.assertFalse(off)
                self.assertIsNone(tgt_off)
                self.assertTrue(bool(off_msg))

    def test_selection_preserved_by_target_id_when_distances_change(self) -> None:
        scanner = OnFootScanner()
        snap1 = _sample_snapshot()
        scanner.update_snapshot(snap1)
        scanner.next_target()  # select vendor:0x2 (Cienna Maier)
        self.assertEqual(scanner.current_target().target_id, 'vendor:0x2')

        # Reorder distances so vendor:0x2 is now closer than vendor:0x1 -> selection stays on vendor:0x2
        reordered = HumanoidStateSnapshot(
            on_foot=True,
            zone='concourse',
            pose=snap1.pose,
            targets=(
                OnFootTarget(target_id='vendor:0x2', category='vendor', kind='pioneer_supplies', name='Cienna Maier', role='Pioneer Supplies', distance_m=4.0),
                OnFootTarget(target_id='vendor:0x1', category='vendor', kind='inter_astra', name='Ambrose Jimenez', role='Inter Astra', distance_m=18.0),
            ),
        )
        scanner.update_snapshot(reordered)
        self.assertEqual(scanner.current_target().target_id, 'vendor:0x2')

    def test_dashboard_key_gate_intercepts_onfoot_keys_only_when_active(self) -> None:
        gate = DashboardKeyGate()

        # Inactive by default (ship mode) -> PageDown / Ctrl+PageDown pass through untouched
        self.assertFalse(gate.handle_key(VK_NEXT, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_NEXT, True, live_modifiers=(False, True, False)))
        self.assertTrue(gate.commands.empty())

        # Enable on-foot scanner
        gate.configure(on_foot_scanner_active=True)
        self.assertTrue(gate.handle_key(VK_NEXT, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_NEXT, False))
        self.assertTrue(gate.handle_key(VK_PRIOR, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_PRIOR, False))
        self.assertTrue(gate.handle_key(VK_HOME, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_HOME, False))
        self.assertTrue(gate.handle_key(VK_END, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_END, False))
        self.assertTrue(gate.handle_key(VK_NEXT, True, live_modifiers=(False, True, False)))
        self.assertTrue(gate.handle_key(VK_NEXT, False))
        self.assertTrue(gate.handle_key(VK_PRIOR, True, live_modifiers=(False, True, False)))
        self.assertTrue(gate.handle_key(VK_PRIOR, False))
        self.assertTrue(gate.handle_key(VK_END, True, live_modifiers=(False, True, False)))
        self.assertTrue(gate.handle_key(VK_END, False))

        cmds = []
        while not gate.commands.empty():
            cmds.append(gate.commands.get())
        self.assertEqual(cmds, [
            'onfoot:next_target',
            'onfoot:prev_target',
            'onfoot:announce_current',
            'onfoot:toggle_beacon',
            'onfoot:next_category',
            'onfoot:prev_category',
            'onfoot:announce_orientation',
        ])

        # Blocked during text input
        gate.configure(text_input_blocked=True)
        self.assertFalse(gate.handle_key(VK_HOME, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_NEXT, True, live_modifiers=(False, True, False)))

    def test_ship_boarding_ring_label_ko_and_en(self) -> None:
        from elite_access.onfoot_scanner import format_target_label

        ring = OnFootTarget(
            target_id='ship:own',
            category='ship',
            kind='ship_boarding',
            name='Ship Boarding',
            distance_m=21.5,
            azimuth_deg=-111.0,
            floor_delta_m=0.0,
        )
        self.assertEqual(format_target_label(ring, lang='ko'), '내 함선 탑승구')
        self.assertEqual(format_target_label(ring, lang='en'), 'My ship boarding ring')

        # Home readout appends ready-to-interact confirmation when [E] prompt is active
        from native.hubs.humanoid_state.views import OnFootInteractionPrompt

        snap_ready = HumanoidStateSnapshot(
            on_foot=True,
            zone='concourse',
            pose=OnFootPlayerPose(world_pos=(0, 0, 0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1)),
            targets=(OnFootTarget(
                target_id='t:1', category='terminal', kind='concourse_terminal', name='Terminal',
                distance_m=1.4, azimuth_deg=2.0, floor_delta_m=0.0,
            ),),
            interaction_prompt=OnFootInteractionPrompt(
                object_name='Terminal', action_text='Interact', binding_text='[E]', in_interact_range=True,
            ),
        )
        sc = OnFootScanner()
        sc.update_snapshot(snap_ready)
        self.assertIn('E 키로 상호작용 가능', sc.announce_current(lang='ko'))
        self.assertIn('ready to interact with E', sc.announce_current(lang='en'))

    def test_zone_transition_auto_clears_beacon_and_defaults_hangar_to_ship(self) -> None:
        sc = OnFootScanner()
        concourse = _sample_snapshot()
        sc.update_snapshot(concourse)
        on, _tgt, _txt = sc.toggle_beacon()
        self.assertTrue(on)
        self.assertTrue(sc.beacon_enabled)

        # Taking elevator from Concourse -> Hangar must auto-clear old beacon and select ship first
        hangar = HumanoidStateSnapshot(
            on_foot=True,
            zone='hangar',
            pose=OnFootPlayerPose(world_pos=(0, 0, 0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1)),
            targets=(
                OnFootTarget(
                    target_id='elevator:0x1', category='elevator', kind='hangar_turbolift', name='1',
                    distance_m=1.2, azimuth_deg=178.0, floor_delta_m=0.0,
                ),
                OnFootTarget(
                    target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
                    distance_m=105.0, azimuth_deg=0.0, floor_delta_m=0.0,
                ),
            ),
        )
        sc.update_snapshot(hangar)
        self.assertFalse(sc.beacon_enabled)
        self.assertIsNone(sc.tracked_target())
        self.assertEqual(sc.current_category, 'ship')
        self.assertEqual(sc.current_target().target_id, 'ship:own')

    def test_shift_arrow_fine_turn_hotkeys_only_when_onfoot_active(self) -> None:
        from elite_access.dashboard import VK_DOWN, VK_LEFT, VK_RIGHT, VK_UP

        gate = DashboardKeyGate()
        # Inactive -> Shift+Arrows pass through untouched
        self.assertFalse(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, True)))
        self.assertTrue(gate.commands.empty())

        # Active -> Shift+Arrows enqueue fine turn commands & swallow OS repeat, plain arrows pass through
        gate.configure(on_foot_scanner_active=True)
        self.assertFalse(gate.handle_key(VK_LEFT, True, live_modifiers=(False, False, False)))
        for vk in (VK_LEFT, VK_RIGHT, VK_UP, VK_DOWN):
            self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, True)))
            # OS repeat swallowed without double-enqueuing
            self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, True)))
            self.assertTrue(gate.handle_key(vk, False))

        cmds = []
        while not gate.commands.empty():
            cmds.append(gate.commands.get())
        self.assertEqual(cmds, [
            'onfoot:fine_turn_left',
            'onfoot:fine_turn_right',
            'onfoot:fine_pitch_up',
            'onfoot:fine_pitch_down',
        ])

    def test_zone_local_drift_free_registry_hold_over_ttls_and_arrival_ux_ko_en(self) -> None:
        import math
        from elite_access.ui import UIProvider

        class _RotatingZoneFrame:
            def __init__(self, angle_deg: float = 0.0) -> None:
                r = math.radians(angle_deg)
                self.c = math.cos(r)
                self.s = math.sin(r)
                self.cache_key = 'coriolis:1'

            def world_to_local(self, w: tuple[float, float, float]) -> tuple[float, float, float]:
                x, y, z = w
                return (x * self.c + z * self.s, y, -x * self.s + z * self.c)

            def local_to_world(self, loc: tuple[float, float, float]) -> tuple[float, float, float]:
                x, y, z = loc
                return (x * self.c - z * self.s, y, x * self.s + z * self.c)

        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [100.0]
                sc = OnFootScanner(clock=lambda: now[0])
                frame0 = _RotatingZoneFrame(0.0)
                pose0 = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0))
                vendor = OnFootTarget(
                    target_id='vendor:0x10', category='vendor', kind='inter_astra',
                    name='Ambrose Jimenez', role='Inter Astra',
                    world_pos=(0.0, 0.0, 10.0), distance_m=10.0, azimuth_deg=0.0, entity_addr=0x10,
                )
                term = OnFootTarget(
                    target_id='terminal:0x20', category='terminal', kind='concourse_terminal',
                    name='Terminal', world_pos=(5.0, 0.0, 0.0), distance_m=5.0, azimuth_deg=90.0, entity_addr=0x20,
                )
                sc.update_snapshot(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose0, targets=(vendor, term)),
                    zone_frame=frame0,
                )
                on, _tgt, _msg = sc.toggle_beacon(lang=lang)
                self.assertTrue(on)
                self.assertEqual(sc.tracked_target().target_id, 'vendor:0x10')

                # Rotate station by 30 deg at t=+1.0s while targets drop out of slow world discovery:
                # 1. Both general (1.5s) and tracked (3.0s) stay alive via Hold-Over!
                # 2. Zone-local reprojection eliminates Coriolis drift (azimuth stays 0 deg)!
                now[0] += 1.0
                frame1 = _RotatingZoneFrame(30.0)
                r30 = math.radians(30.0)
                pose1 = OnFootPlayerPose(
                    world_pos=(0.0, 0.0, 0.0),
                    right=(math.cos(r30), 0.0, math.sin(r30)),
                    up=(0.0, 1.0, 0.0),
                    forward=(-math.sin(r30), 0.0, math.cos(r30)),
                )
                sc.update_snapshot(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose1, targets=()),
                    zone_frame=frame1,
                )
                self.assertIsNotNone(sc.find_target_by_id('terminal:0x20'))
                tracked = sc.tracked_target()
                self.assertIsNotNone(tracked)
                assert tracked is not None
                self.assertAlmostEqual(tracked.azimuth_deg, 0.0, delta=0.2)
                self.assertAlmostEqual(tracked.distance_m, 10.0, delta=0.2)

                # At t=+1.6s (> 1.5s general TTL, < 3.0s tracked TTL):
                # general target expires, active tracked target stays alive without silent switching!
                now[0] += 0.6
                sc.update_snapshot(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose1, targets=()),
                    zone_frame=frame1,
                )
                self.assertIsNone(sc.find_target_by_id('terminal:0x20'))
                self.assertTrue(sc.beacon_enabled)
                self.assertEqual(sc.tracked_target().target_id, 'vendor:0x10')
                self.assertIsNone(sc.consume_lost_target_message(lang=lang))

                # At t=+3.1s (> 3.0s tracked TTL): safe-stop beacon and announce bilingual lost-target message
                now[0] += 1.5
                sc.update_snapshot(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose1, targets=()),
                    zone_frame=frame1,
                )
                self.assertFalse(sc.beacon_enabled)
                self.assertIsNone(sc.tracked_target())
                lost_msg = sc.consume_lost_target_message(lang=lang)
                self.assertIsNotNone(lost_msg)
                assert lost_msg is not None
                if lang == 'ko':
                    self.assertIn('추적 대상이 사라져', lost_msg)
                else:
                    self.assertIn('Tracked target lost', lost_msg)

                # Arrival UX: End on already interact-ready target announces arrival instead of path tracking
                from native.hubs.humanoid_state.views import OnFootInteractionPrompt

                arrived_snap = HumanoidStateSnapshot(
                    on_foot=True,
                    zone='concourse',
                    pose=pose0,
                    targets=(OnFootTarget(
                        target_id='vendor:0x10', category='vendor', kind='inter_astra',
                        name='Ambrose Jimenez', role='Inter Astra', distance_m=1.8, azimuth_deg=5.0,
                    ),),
                    interaction_prompt=OnFootInteractionPrompt(
                        object_name='Ambrose Jimenez', action_text='Talk', binding_text='[E]',
                        in_interact_range=True, from_character_marker=True,
                    ),
                )
                sc.update_snapshot(arrived_snap)
                on_arr, _tgt_arr, msg_arr = sc.toggle_beacon(lang=lang)
                self.assertTrue(on_arr)
                self.assertIn('이미' if lang == 'ko' else 'Already at', msg_arr)
                self.assertIn('E 키' if lang == 'ko' else 'interact with E', msg_arr)

                # UIProvider fast-pose 0.020s clamp separated from slower default 0.035s clamp
                prov = UIProvider('.', host_check=lambda *_: None)
                prov.set_onfoot_monitoring(True, interval_s=0.020)
                self.assertAlmostEqual(prov._onfoot_monitor_interval_s, 0.020, places=4)
                prov.set_onfoot_monitoring(True, interval_s=0.030)
                self.assertAlmostEqual(prov._onfoot_monitor_interval_s, 0.035, places=4)

    def test_format_relative_direction_handles_nonfinite_and_invalid_inputs_ko_en(self) -> None:
        from elite_access.onfoot_scanner import format_relative_direction

        for lang, expected in (('ko', '정면'), ('en', 'straight ahead')):
            with use_language(lang):
                for bad in (float('nan'), float('inf'), float('-inf'), None, 'bad', True):
                    self.assertEqual(format_relative_direction(bad, lang=lang), expected)  # type: ignore[arg-type]
                self.assertEqual(format_relative_direction(0.0, lang=lang), expected)


if __name__ == '__main__':
    unittest.main()
