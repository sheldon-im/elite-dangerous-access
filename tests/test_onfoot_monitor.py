"""Bilingual (KO / EN) offline unit tests for OnFootMonitor and ShipDashboard on-foot summary."""
from __future__ import annotations

import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard import ShipDashboard
from elite_access.i18n import use_language
from elite_access.onfoot_beacon import OnFootChimeBeacon
from elite_access.onfoot_monitor import OnFootFloorStateTracker, OnFootMonitor
from elite_access.onfoot_nav_solution import build_onfoot_nav_solution, is_target_interact_ready
from elite_access.onfoot_pathfinder import PathGuidance
from elite_access.runtime.monitors_onfoot import OnFootMonitorsMixin
from native.hubs.humanoid_state.views import (
    HumanoidStateSnapshot,
    OnFootInteractionPrompt,
    OnFootPlayerPose,
    OnFootTarget,
    OnFootVitals,
)
from native.hubs.scaleform.hud.humanoid_markers import OnFootInteractionMarkerPrompt


def _pose(pos=(0.0, 0.0, 0.0), pitch=0.0) -> OnFootPlayerPose:
    return OnFootPlayerPose(
        world_pos=pos, right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1),
        heading_deg=90.0, gaze_pitch_deg=pitch,
    )


class OnFootMonitorAndDashboardTests(unittest.TestCase):
    def test_zone_transition_proximity_prompt_and_subtitle_ko_and_en(self) -> None:
        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [10.0]
                mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: False)

                # Initial frame establishes hangar zone without firing transition
                ev0 = mon.update(HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose()))
                self.assertEqual(ev0.messages, ())
                self.assertFalse(ev0.play_arrival_cue)

                # Entering Concourse announces transition
                now[0] += 1.0
                ev1 = mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose()))
                self.assertEqual(len(ev1.messages), 1)
                self.assertIn('콩코스' if lang == 'ko' else 'concourse', ev1.messages[0].lower())

                # Proximity [E] prompt fires speech + arrival cue once
                now[0] += 2.0
                prompt = OnFootInteractionPrompt(
                    object_name='Terminal', action_text='Interact', binding_text='[E]', in_interact_range=True,
                )
                ev2 = mon.update(HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(), interaction_prompt=prompt,
                ))
                self.assertTrue(ev2.play_arrival_cue)
                self.assertEqual(ev2.messages, ('Terminal, Interact [E]',))

                # Same prompt next frame -> deduplicated
                now[0] += 0.3
                ev3 = mon.update(HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(), interaction_prompt=prompt,
                ))
                self.assertEqual(ev3.messages, ())
                self.assertFalse(ev3.play_arrival_cue)

                # Skipped markers poll (interaction_prompt=None) must NOT clear dedupe signature
                now[0] += 2.5
                ev_skip = mon.update(HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(), interaction_prompt=None,
                ))
                self.assertEqual(ev_skip.messages, ())
                now[0] += 0.3
                ev_still = mon.update(HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(), interaction_prompt=prompt,
                ))
                self.assertEqual(ev_still.messages, ())
                self.assertFalse(ev_still.play_arrival_cue)

                # Explicit out-of-range markers read resets dedupe cleanly
                now[0] += 0.3
                mon.update(HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(),
                    interaction_prompt=OnFootInteractionPrompt(in_interact_range=False),
                ))
                now[0] += 2.5
                ev_reenter = mon.update(HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(), interaction_prompt=prompt,
                ))
                self.assertEqual(ev_reenter.messages, ('Terminal, Interact [E]',))
                self.assertTrue(ev_reenter.play_arrival_cue)

                # NPC dialogue subtitle speaks even while menu_open=True
                now[0] += 0.5
                ev4 = mon.update(HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(),
                    dialogue_subtitle='Welcome to Inter Astra.',
                ), menu_open=True)
                self.assertEqual(ev4.messages, ('Welcome to Inter Astra.',))

    def test_gaze_pitch_guard_and_obstacle_stuck_detector_ko_and_en(self) -> None:
        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [20.0]
                held = [False]
                mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: held[0])
                mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=0.0)))

                # Tilt gaze up +26 deg: silent initially, alerts after >= 0.8s
                now[0] += 0.2
                ev_a = mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=26.0)))
                self.assertEqual(ev_a.messages, ())
                now[0] += 0.9
                ev_b = mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=26.0)))
                self.assertEqual(len(ev_b.messages), 1)
                self.assertIn('26', ev_b.messages[0])

                # Return to level -> resets
                now[0] += 0.5
                mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=2.0)))

                # Hold WASD for >= 0.9s with zero displacement -> Blocked ahead!
                held[0] = True
                now[0] += 0.2
                ev_s0 = mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(5.0, 0.0, 5.0))))
                self.assertEqual(ev_s0.messages, ())
                now[0] += 1.0
                ev_s1 = mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(5.02, 0.0, 5.01))))
                self.assertEqual(len(ev_s1.messages), 1)
                self.assertIn('막혔' if lang == 'ko' else 'Blocked', ev_s1.messages[0])

                # Moving >= 0.35m resets stuck state cleanly
                now[0] += 0.4
                ev_s2 = mon.update(HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(6.0, 0.0, 5.0))))
                self.assertEqual(ev_s2.messages, ())

    def test_dashboard_includes_onfoot_summary_item_ko_and_en(self) -> None:
        snap = HumanoidStateSnapshot(
            on_foot=True,
            zone='concourse',
            vitals=OnFootVitals(
                health=1.0, oxygen=1.0, temperature_k=293.0, gravity_g=0.12,
                suit_name='Maverick Suit', suit_grade=3,
            ),
            targets=(
                OnFootTarget(target_id='v:1', category='vendor', kind='inter_astra', name='Ambrose', role='Inter Astra', distance_m=5.0),
            ),
        )
        for lang in ('ko', 'en'):
            with use_language(lang):
                eng = AccessibilityEngine(live=False)
                dash = ShipDashboard(eng, humanoid_snapshot_getter=lambda: snap)
                items = dash._build_category_items('summary')
                onfoot_items = [it for it in items if it.id == 'sum.onfoot']
                self.assertEqual(len(onfoot_items), 1)
                val = onfoot_items[0].value_text
                self.assertIn('Maverick Suit', val)
                self.assertIn('100%', val)
                self.assertIn('293', val)
                if lang == 'ko':
                    self.assertIn('콩코스', val)
                else:
                    self.assertIn('Concourse', val)

    def test_close_range_aim_assist_stuck_escape_and_seat_suppression_ko_en(self) -> None:
        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [50.0]
                held = [False]
                mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: held[0])
                term_off = OnFootTarget(
                    target_id='terminal:1', category='terminal', kind='concourse_terminal', name='Terminal',
                    distance_m=2.4, azimuth_deg=32.0, floor_delta_m=0.0,
                )
                # 1. Close range (2.4m) with azimuth +32 deg -> tells player to turn right to face target
                ev1 = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=0.0)),
                    tracked_target=term_off,
                )
                self.assertEqual(len(ev1.messages), 1)
                self.assertIn('32', ev1.messages[0])
                self.assertIn('오른쪽' if lang == 'ko' else 'right', ev1.messages[0].lower())

                # 2. Facing straight (az=4 deg) but gaze tilted down -15 deg -> tilt gaze up hint
                now[0] += 3.0
                term_aligned = OnFootTarget(
                    target_id='terminal:1', category='terminal', kind='concourse_terminal', name='Terminal',
                    distance_m=1.6, azimuth_deg=4.0, floor_delta_m=0.0,
                )
                ev2 = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=-15.0)),
                    tracked_target=term_aligned,
                )
                self.assertEqual(len(ev2.messages), 1)
                self.assertIn('올려' if lang == 'ko' else 'up', ev2.messages[0].lower())

                # 3. Facing straight with level gaze & "Too far" visible -> half a step closer
                now[0] += 3.0
                too_far_prompt = OnFootInteractionPrompt(
                    object_name='Terminal', action_text='Too far', binding_text='', in_interact_range=False,
                )
                ev3 = mon.update(
                    HumanoidStateSnapshot(
                        on_foot=True, zone='concourse', pose=_pose(pitch=0.0), interaction_prompt=too_far_prompt,
                    ),
                    tracked_target=term_aligned,
                )
                self.assertEqual(len(ev3.messages), 1)
                self.assertIn('반 걸음' if lang == 'ko' else 'half a step', ev3.messages[0].lower())

                # 4. Ambient Seat [E] prompt is suppressed while tracking a Terminal
                now[0] += 2.0
                seat_prompt = OnFootInteractionPrompt(
                    object_name='Seat', action_text='Sit', binding_text='[E]', in_interact_range=True,
                )
                ev_seat = mon.update(
                    HumanoidStateSnapshot(
                        on_foot=True, zone='concourse', pose=_pose(pitch=0.0), interaction_prompt=seat_prompt,
                    ),
                    tracked_target=term_aligned,
                )
                self.assertFalse(ev_seat.play_arrival_cue)
                self.assertFalse(any('Seat' in m for m in ev_seat.messages))

                # 5. Stuck while tracking an off-axis target includes escape turn direction
                held[0] = True
                now[0] += 1.0
                mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(1.0, 0.0, 1.0))),
                    tracked_target=OnFootTarget(
                        target_id='terminal:1', category='terminal', kind='concourse_terminal', name='Terminal',
                        distance_m=12.0, azimuth_deg=-84.0, floor_delta_m=0.0,
                    ),
                )
                now[0] += 1.1
                ev_stuck = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(1.01, 0.0, 1.01))),
                    tracked_target=OnFootTarget(
                        target_id='terminal:1', category='terminal', kind='concourse_terminal', name='Terminal',
                        distance_m=12.0, azimuth_deg=-84.0, floor_delta_m=0.0,
                    ),
                )
                self.assertTrue(any('84' in m for m in ev_stuck.messages))

    def test_close_range_assist_waits_for_intermediate_booth_waypoint_ko_en(self) -> None:
        vendor_behind_wall = OnFootTarget(
            target_id='vendor:frontline',
            category='vendor',
            kind='frontline',
            name='Rowen Barnes',
            role='Frontline Solutions',
            distance_m=1.8,
            azimuth_deg=-49.7,
            floor_delta_m=0.0,
        )
        wp_counter_front = OnFootTarget(
            target_id='vendor:frontline',
            category='vendor',
            kind='frontline',
            name='Rowen Barnes',
            role='Frontline Solutions',
            distance_m=1.0,
            azimuth_deg=-117.9,
            floor_delta_m=0.0,
        )
        blocked_guidance = PathGuidance(
            using_navmesh=True,
            steer_target=wp_counter_front,
            waypoints_world=((8.4, -1.5, -13.37), (10.13, -1.5, -13.37)),
            total_path_distance_m=2.7,
            next_waypoint_distance_m=1.0,
            next_waypoint_azimuth_deg=-117.9,
            intermediate_waypoint_count=1,
            segment_cue='around_corner',
            is_detour=True,
            route_mode='navmesh',
        )
        vendor_open_front = OnFootTarget(
            target_id='vendor:frontline',
            category='vendor',
            kind='frontline',
            name='Rowen Barnes',
            role='Frontline Solutions',
            distance_m=1.7,
            azimuth_deg=3.0,
            floor_delta_m=0.0,
        )
        clear_guidance = PathGuidance(
            using_navmesh=True,
            steer_target=vendor_open_front,
            waypoints_world=((10.13, -1.5, -13.37),),
            total_path_distance_m=1.7,
            next_waypoint_distance_m=1.7,
            next_waypoint_azimuth_deg=3.0,
            intermediate_waypoint_count=0,
            segment_cue='straight',
            is_detour=False,
            route_mode='navmesh',
        )
        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [80.0]
                mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: False)
                # 1.8m raw distance through booth side wall with 1 NavMesh waypoint left -> stay silent
                ev_blocked = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=0.0)),
                    tracked_target=vendor_behind_wall,
                    guidance=blocked_guidance,
                )
                self.assertEqual(ev_blocked.messages, ())

                # Stepping around the corner clears intermediate_waypoint_count -> close-range aim engages immediately
                now[0] += 0.5
                ev_open = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=0.0)),
                    tracked_target=vendor_open_front,
                    guidance=clear_guidance,
                )
                self.assertEqual(len(ev_open.messages), 1)
                self.assertIn('E 키' if lang == 'ko' else 'E prompt', ev_open.messages[0])

    def test_stair_transition_cue_cooldown_prevents_boundary_spam_ko_en(self) -> None:
        class _DummyRuntime(OnFootMonitorsMixin):
            pass

        def _make_guidance(tid: str, cue: str, inter: int = 2) -> PathGuidance:
            tgt = OnFootTarget(
                target_id=tid,
                category='vendor',
                kind='frontline',
                name='Rowen Barnes',
                role='Frontline Solutions',
                distance_m=14.0,
                azimuth_deg=0.0,
                floor_delta_m=3.5 if cue == 'stairs_up' else -3.5,
            )
            return PathGuidance(
                using_navmesh=True,
                steer_target=tgt,
                waypoints_world=(),
                total_path_distance_m=18.0,
                next_waypoint_distance_m=5.5,
                next_waypoint_azimuth_deg=0.0,
                intermediate_waypoint_count=inter,
                segment_cue=cue,
                is_detour=True,
                route_mode='navmesh',
            )

        for lang in ('ko', 'en'):
            with use_language(lang):
                rt = _DummyRuntime()
                rt._reset_path_tracking()

                # Initial lock away from stairs -> silent
                self.assertEqual(
                    rt._evaluate_path_transition_cues(_make_guidance('v:1', 'around_corner'), beacon=None, suppressed=False, now=100.0),
                    [],
                )
                # First entry into stair-foot zone -> speaks once
                first = rt._evaluate_path_transition_cues(_make_guidance('v:1', 'stairs_up'), beacon=None, suppressed=False, now=101.0)
                self.assertEqual(len(first), 1)
                self.assertIn('계단 위로' if lang == 'ko' else 'Go up the stairs', first[0])

                # Boundary flicker every 5s (< 18s stair cooldown) must not repeat
                for t_base in (105.5, 110.5, 115.5):
                    self.assertEqual(
                        rt._evaluate_path_transition_cues(_make_guidance('v:1', 'around_corner'), beacon=None, suppressed=False, now=t_base),
                        [],
                    )
                    self.assertEqual(
                        rt._evaluate_path_transition_cues(_make_guidance('v:1', 'stairs_up'), beacon=None, suppressed=False, now=t_base + 0.5),
                        [],
                    )

                # After 18s cooldown has elapsed, re-entering stairs may speak once again
                self.assertEqual(
                    rt._evaluate_path_transition_cues(_make_guidance('v:1', 'around_corner'), beacon=None, suppressed=False, now=119.5),
                    [],
                )
                again = rt._evaluate_path_transition_cues(_make_guidance('v:1', 'stairs_up'), beacon=None, suppressed=False, now=120.0)
                self.assertEqual(len(again), 1)
                self.assertIn('계단 위로' if lang == 'ko' else 'Go up the stairs', again[0])

                # Switching stair direction (up -> down) speaks immediately after normal 4s voice cooldown
                down = rt._evaluate_path_transition_cues(_make_guidance('v:1', 'stairs_down'), beacon=None, suppressed=False, now=125.0)
                self.assertEqual(len(down), 1)
                self.assertIn('계단 아래로' if lang == 'ko' else 'Go down the stairs', down[0])

                # New target locked while already at stairs_up primes cooldown so immediate wobble does not spam
                self.assertEqual(
                    rt._evaluate_path_transition_cues(_make_guidance('v:2', 'stairs_up'), beacon=None, suppressed=False, now=130.0),
                    [],
                )
                self.assertEqual(
                    rt._evaluate_path_transition_cues(_make_guidance('v:2', 'around_corner'), beacon=None, suppressed=False, now=134.5),
                    [],
                )
                self.assertEqual(
                    rt._evaluate_path_transition_cues(_make_guidance('v:2', 'stairs_up'), beacon=None, suppressed=False, now=135.0),
                    [],
                )

    def test_vendor_prompt_arrival_and_beacon_auto_clear_on_interaction_ko_en(self) -> None:
        from elite_access.onfoot_scanner import OnFootScanner

        class _StubProvider:
            def __init__(self) -> None:
                self.root: str | None = None

            def active_ui_root_class(self) -> str | None:
                return self.root

        class _StubBeacon:
            def __init__(self) -> None:
                self.enabled = True
                self.stopped = False

            def set_enabled(self, flag: bool) -> None:
                self.enabled = flag

            def stop(self) -> None:
                self.stopped = True

        class _StubAlign:
            def __init__(self) -> None:
                self.enabled = True
                self.target = 'init'

            def set_enabled(self, flag: bool) -> None:
                self.enabled = flag

            def update_target(self, tgt) -> None:
                self.target = tgt

        class _DummyRuntime(OnFootMonitorsMixin):
            def __init__(self) -> None:
                self.provider = _StubProvider()

        vendor_close = OnFootTarget(
            target_id='vendor:frontline', category='vendor', kind='frontline',
            name='Rowen Barnes', role='Frontline Solutions',
            distance_m=1.6, azimuth_deg=0.0, floor_delta_m=0.0,
        )
        vendor_far = OnFootTarget(
            target_id='vendor:frontline', category='vendor', kind='frontline',
            name='Rowen Barnes', role='Frontline Solutions',
            distance_m=24.0, azimuth_deg=0.0, floor_delta_m=0.0,
        )
        vendor_prompt = OnFootInteractionPrompt(
            object_name='Rowen Barnes', action_text='Talk', binding_text='[E]',
            in_interact_range=True, vendor_name='Rowen Barnes', vendor_class='Talk',
            from_character_marker=True,
        )
        lift_far = OnFootTarget(
            target_id='elevator:3', category='elevator', kind='concourse_elevator',
            name='3', distance_m=19.0, azimuth_deg=106.0, floor_delta_m=0.0,
        )
        lift_near = OnFootTarget(
            target_id='elevator:3', category='elevator', kind='concourse_elevator',
            name='3', distance_m=4.0, azimuth_deg=20.0, floor_delta_m=0.0,
        )
        other_npc = OnFootTarget(
            target_id='npc:dorian', category='npc', kind='mission_npc',
            name='Dorian Compton', distance_m=3.0, azimuth_deg=10.0, floor_delta_m=0.0,
        )
        lift_prompt = OnFootInteractionPrompt(
            object_name='Turbolift', action_text='Interact', binding_text='[E]',
            in_interact_range=True, from_character_marker=False,
        )

        for lang in ('ko', 'en'):
            with use_language(lang):
                # 1. Monitor announces clean non-duplicated vendor [E] prompt + arrival cue & suppresses sweep nag
                now = [200.0]
                mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: False)
                snap_ready = HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(), targets=(vendor_close,),
                    interaction_prompt=vendor_prompt,
                )
                ev = mon.update(snap_ready, tracked_target=vendor_close)
                self.assertTrue(ev.play_arrival_cue)
                self.assertEqual(ev.messages, ('Rowen Barnes, Talk [E]',))

                # 2. Scanner Home announcement includes ready-to-interact confirmation
                scanner = OnFootScanner()
                scanner.update_snapshot(snap_ready)
                scanner.toggle_beacon(lang=lang)
                self.assertTrue(scanner.beacon_enabled)
                home = scanner.announce_current(lang=lang)
                self.assertIn('지금 E 키로 상호작용 가능' if lang == 'ko' else 'ready to interact with E', home)

                # 3. Non-target menus (MainMenuApp, MapUIApp) must NOT clear the beacon
                rt = _DummyRuntime()
                rt._reset_path_tracking()
                beacon = _StubBeacon()
                align = _StubAlign()
                for non_target_root in ('MainMenuApp', 'MapUIApp', 'HumanoidSummaryApp'):
                    rt.provider.root = non_target_root
                    cleared = rt._maybe_clear_beacon_on_interaction(
                        scanner=scanner, tracked=vendor_close, interact_ready=False,
                        beacon=beacon, now=201.0,
                    )
                    self.assertFalse(cleared)
                    self.assertTrue(scanner.beacon_enabled)

                # 4. Target interaction UI while far away (24m) must NOT clear the beacon
                rt.provider.root = 'HumanoidDialogueApp'
                cleared_far = rt._maybe_clear_beacon_on_interaction(
                    scanner=scanner, tracked=vendor_far, interact_ready=False,
                    beacon=beacon, now=202.0,
                )
                self.assertFalse(cleared_far)
                self.assertTrue(scanner.beacon_enabled)

                # 5. Opening HumanoidDialogueApp at 1.6m auto-completes and turns off beacon cleanly
                cleared_arrived = rt._maybe_clear_beacon_on_interaction(
                    scanner=scanner, tracked=vendor_close, interact_ready=False,
                    beacon=beacon, now=203.0,
                )
                self.assertTrue(cleared_arrived)
                self.assertFalse(scanner.beacon_enabled)
                self.assertFalse(beacon.enabled)
                self.assertTrue(beacon.stopped)

                # 6. Unrelated or far-away target MUST NOT be suppressed by another object's [E] prompt!
                self.assertTrue(OnFootMonitorsMixin._is_interact_prompt_ready(snap_ready, vendor_close))
                self.assertFalse(OnFootMonitorsMixin._is_interact_prompt_ready(snap_ready, lift_far))
                self.assertFalse(OnFootMonitorsMixin._is_interact_prompt_ready(snap_ready, lift_near))
                self.assertFalse(OnFootMonitorsMixin._is_interact_prompt_ready(snap_ready, other_npc))
                snap_lift_ready = HumanoidStateSnapshot(
                    on_foot=True, zone='concourse', pose=_pose(), targets=(lift_near,),
                    interaction_prompt=lift_prompt,
                )
                self.assertTrue(OnFootMonitorsMixin._is_interact_prompt_ready(snap_lift_ready, lift_near))
                self.assertFalse(OnFootMonitorsMixin._is_interact_prompt_ready(snap_lift_ready, lift_far))

                # 7. Boarding ring close-range voice cue tightens alignment cone to 10 deg
                ring_off12 = OnFootTarget(
                    target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
                    distance_m=3.0, azimuth_deg=12.0, floor_delta_m=0.0,
                )
                ring_on6 = OnFootTarget(
                    target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
                    distance_m=2.6, azimuth_deg=6.0, floor_delta_m=0.0,
                )
                mon_ring = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: False)
                ev_r12 = mon_ring.update(
                    HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose()),
                    tracked_target=ring_off12,
                )
                self.assertEqual(len(ev_r12.messages), 1)
                self.assertIn('12', ev_r12.messages[0])
                now[0] += 3.0
                ev_r6 = mon_ring.update(
                    HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose()),
                    tracked_target=ring_on6,
                )
                self.assertEqual(len(ev_r6.messages), 1)
                self.assertIn('탑승 패널' if lang == 'ko' else 'step inside to board', ev_r6.messages[0])

    def test_dual_channel_sound_gate_arrival_cue_survives_directional_mute_ko_en(self) -> None:
        class _GateBackend:
            def __init__(self) -> None:
                self.chimes = 0
                self.arrivals = 0
                self.waypoints = 0
                self.stop_dir_calls = 0

            def play_lead_guide(self, **_kw) -> None:
                self.chimes += 1

            def play_arrival(self) -> None:
                self.arrivals += 1

            def play_waypoint(self) -> None:
                self.waypoints += 1

            def stop_directional(self) -> None:
                self.stop_dir_calls += 1

            def close(self) -> None:
                pass

        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [100.0]
                backend = _GateBackend()
                beacon = OnFootChimeBeacon(backend_factory=lambda: backend, clock=lambda: now[0], start_thread=False, beacon_mode='lead_guide')
                beacon.set_enabled(True)
                tgt = OnFootTarget(
                    target_id='vendor:ia', category='vendor', kind='inter_astra',
                    name='Ambrose Jimenez', role='Inter Astra', distance_m=2.0, azimuth_deg=0.0,
                )
                sol_active = build_onfoot_nav_solution(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose()),
                    tracked_target=tgt, beacon_enabled=True, hard_suppressed=False, interact_ready=False,
                )
                self.assertFalse(sol_active.hard_suppressed)
                self.assertFalse(sol_active.directional_muted)
                beacon.update_target(
                    sol_active.steer_target,
                    hard_suppressed=sol_active.hard_suppressed,
                    directional_muted=sol_active.directional_muted,
                )
                self.assertTrue(beacon.step())
                self.assertEqual(backend.chimes, 1)

                # Transition to interact_ready -> directional_muted=True immediately calls stop_directional(),
                # silences directional chimes, yet arrival/waypoint cues MUST STILL play!
                now[0] += 0.5
                sol_ready = build_onfoot_nav_solution(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose()),
                    tracked_target=tgt, beacon_enabled=True, hard_suppressed=False,
                    interact_ready=True, arrival_triggered=True,
                )
                self.assertEqual(sol_ready.arrival_state, 'interact_ready')
                self.assertFalse(sol_ready.hard_suppressed)
                self.assertTrue(sol_ready.directional_muted)
                beacon.update_target(
                    sol_ready.steer_target,
                    hard_suppressed=sol_ready.hard_suppressed,
                    directional_muted=sol_ready.directional_muted,
                )
                self.assertEqual(backend.stop_dir_calls, 1)
                self.assertFalse(beacon.step())
                beacon.play_arrival_cue()
                beacon.play_waypoint_cue()
                self.assertEqual(backend.arrivals, 1)
                self.assertEqual(backend.waypoints, 1)

                # hard_suppressed=True (menu/dashboard/unfocused) silences arrival & waypoint cues too
                sol_hard = build_onfoot_nav_solution(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose()),
                    tracked_target=tgt, beacon_enabled=True, hard_suppressed=True,
                    interact_ready=True, arrival_triggered=True,
                )
                self.assertTrue(sol_hard.hard_suppressed)
                self.assertFalse(sol_hard.arrival_triggered)
                beacon.update_target(
                    sol_hard.steer_target,
                    hard_suppressed=sol_hard.hard_suppressed,
                    directional_muted=sol_hard.directional_muted,
                )
                beacon.play_arrival_cue()
                beacon.play_waypoint_cue()
                self.assertEqual(backend.arrivals, 1)
                self.assertEqual(backend.waypoints, 1)
                beacon.close()

    def test_floor_schmitt_trigger_packet_drop_hold_and_category_radii_ko_en(self) -> None:
        for lang in ('ko', 'en'):
            with use_language(lang):
                # 1. Pure-position Schmitt-Trigger: enter >= 2.40m, exit <= 1.65m, 0.20s dwell
                now = [300.0]
                tracker = OnFootFloorStateTracker(clock=lambda: now[0])
                def _tgt_dy(dy: float) -> OnFootTarget:
                    return OnFootTarget(
                        target_id='t:1', category='terminal', kind='concourse_terminal',
                        name='Terminal', distance_m=10.0, floor_delta_m=dy,
                    )

                self.assertEqual(tracker.resolve(_tgt_dy(0.0), now=now[0]), 'same')
                now[0] += 0.30
                self.assertEqual(tracker.resolve(_tgt_dy(2.30), now=now[0]), 'same')  # < 2.40m
                now[0] += 0.10
                self.assertEqual(tracker.resolve(_tgt_dy(2.45), now=now[0]), 'same')  # dwell < 0.20s
                now[0] += 0.22
                self.assertEqual(tracker.resolve(_tgt_dy(2.45), now=now[0]), 'upper')  # latched!
                now[0] += 0.30
                self.assertEqual(tracker.resolve(_tgt_dy(1.80), now=now[0]), 'upper')  # > 1.65m stays upper
                now[0] += 0.10
                self.assertEqual(tracker.resolve(_tgt_dy(1.60), now=now[0]), 'upper')  # dwell < 0.20s
                now[0] += 0.22
                self.assertEqual(tracker.resolve(_tgt_dy(1.60), now=now[0]), 'same')  # returned!
                self.assertEqual(OnFootFloorStateTracker.stateless_relation(2.25), 'upper')
                self.assertEqual(OnFootFloorStateTracker.stateless_relation(-2.25), 'lower')

                # 2. Category radii: 4.5m/+-48/+-35 vendor, 6.5m elevator, 1.2m ship_boarding or HumanoidBoardingPanelApp
                v_prompt = OnFootInteractionPrompt(
                    object_name='Ambrose Jimenez', action_text='Talk', binding_text='[E]',
                    in_interact_range=True, from_character_marker=True,
                )
                v_ok = OnFootTarget(target_id='v:1', category='vendor', kind='inter_astra', name='Ambrose Jimenez', distance_m=4.4, azimuth_deg=47.0)
                v_far = OnFootTarget(target_id='v:1', category='vendor', kind='inter_astra', name='Ambrose Jimenez', distance_m=4.6, azimuth_deg=10.0)
                v_wide = OnFootTarget(target_id='v:1', category='vendor', kind='inter_astra', name='Ambrose Jimenez', distance_m=2.0, azimuth_deg=50.0)
                self.assertTrue(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose(pitch=34.0), interaction_prompt=v_prompt), v_ok))
                self.assertFalse(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose(pitch=36.0), interaction_prompt=v_prompt), v_ok))
                self.assertFalse(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose(pitch=0.0), interaction_prompt=v_prompt), v_far))
                self.assertFalse(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose(pitch=0.0), interaction_prompt=v_prompt), v_wide))

                lift_prompt = OnFootInteractionPrompt(object_name='Turbolift', action_text='Interact', binding_text='[E]', in_interact_range=True)
                lift_6m = OnFootTarget(target_id='e:1', category='elevator', kind='concourse_turbolift', name='1', distance_m=6.4, azimuth_deg=0.0)
                self.assertTrue(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose(), interaction_prompt=lift_prompt), lift_6m))

                ship_2m = OnFootTarget(target_id='s:1', category='ship', kind='ship_boarding', name='Ship Boarding', distance_m=2.0)
                ship_1m = OnFootTarget(target_id='s:1', category='ship', kind='ship_boarding', name='Ship Boarding', distance_m=1.1)
                self.assertFalse(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose()), ship_2m))
                self.assertTrue(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose()), ship_1m))
                self.assertTrue(is_target_interact_ready(HumanoidStateSnapshot(on_foot=True, pose=_pose()), ship_2m, active_root='HumanoidBoardingPanelApp'))

                # 3. Multi-[E] candidate selection + 0.45s packet-drop hold + 2-tick explicit clear
                mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: False)
                multi_prompt = OnFootInteractionMarkerPrompt(
                    object_name='Seat',
                    action_text='Sit',
                    binding_text='[E]',
                    in_interact_range=True,
                    candidates=(
                        OnFootInteractionPrompt(object_name='Seat', action_text='Sit', binding_text='[E]', in_interact_range=True),
                        v_prompt,
                    ),
                )
                ev_m = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(), interaction_prompt=multi_prompt),
                    tracked_target=v_ok,
                )
                self.assertTrue(ev_m.interact_ready)
                self.assertTrue(ev_m.play_arrival_cue)
                self.assertIn('Ambrose Jimenez', ev_m.messages[0])

                # Packet drop (prompt=None) within 0.45s and <0.25m move holds interact_ready!
                now[0] += 0.25
                ev_drop = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(0.10, 0.0, 0.0)), interaction_prompt=None),
                    tracked_target=v_ok,
                )
                self.assertTrue(ev_drop.interact_ready)

                # Explicit in_interact_range=False tick 1 keeps hold, tick 2 clears!
                now[0] += 0.05
                ev_clr1 = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(0.10, 0.0, 0.0)), interaction_prompt=OnFootInteractionPrompt(in_interact_range=False)),
                    tracked_target=v_ok,
                )
                self.assertTrue(ev_clr1.interact_ready)
                now[0] += 0.05
                ev_clr2 = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(0.10, 0.0, 0.0)), interaction_prompt=OnFootInteractionPrompt(in_interact_range=False)),
                    tracked_target=v_ok,
                )
                self.assertFalse(ev_clr2.interact_ready)

    def test_close_range_steer_target_turn_suppression_and_elevator_azimuth_gate(self) -> None:
        from elite_access.onfoot_nav_solution import match_interaction_prompt
        from elite_access.onfoot_pathfinder import PathGuidance

        now = [400.0]
        mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: False)
        tracked = OnFootTarget(
            target_id='v:1', category='vendor', kind='apex', name='Vendor',
            distance_m=3.0, azimuth_deg=-35.0, floor_delta_m=0.0,
        )
        steer = OnFootTarget(
            target_id='v:1', category='vendor', kind='apex', name='Vendor',
            distance_m=3.0, azimuth_deg=25.0, floor_delta_m=0.0,
        )
        g = PathGuidance(
            using_navmesh=True, steer_target=steer, waypoints_world=((0.0, 0.0, 3.0),),
            total_path_distance_m=3.0, next_waypoint_distance_m=3.0, next_waypoint_azimuth_deg=25.0,
            intermediate_waypoint_count=0, segment_cue='straight', is_detour=False,
        )
        snap = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(), targets=(tracked,))
        # Active turn (cam_yaw_dps=25.0 > 15.0) suppresses delayed close-range turn voice
        ev_turn = mon.update(snap, tracked_target=tracked, guidance=g, cam_yaw_dps=25.0, lang='ko')
        self.assertEqual(ev_turn.messages, ())
        # Stationary uses steer_target (+25 right), NOT direct tracked (-35 left)!
        ev_stat = mon.update(snap, tracked_target=tracked, guidance=g, cam_yaw_dps=0.0, lang='ko')
        self.assertTrue(ev_stat.messages)
        self.assertIn('오른쪽', ev_stat.messages[0])
        self.assertNotIn('왼쪽', ev_stat.messages[0])

        # Bug #8: Elevator [E] matching requires |az| <= 55 deg & nearest centered booth
        lift_side = OnFootTarget(target_id='l:1', category='elevator', kind='hangar_turbolift', name='1', distance_m=2.5, azimuth_deg=70.0)
        lift_front = OnFootTarget(target_id='l:2', category='elevator', kind='hangar_turbolift', name='2', distance_m=2.8, azimuth_deg=5.0)
        lift_off = OnFootTarget(target_id='l:3', category='elevator', kind='hangar_turbolift', name='3', distance_m=3.0, azimuth_deg=45.0)
        ep = OnFootInteractionPrompt(object_name='Turbolift', action_text='Interact', binding_text='[E]', in_interact_range=True)
        snap_e = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose(), targets=(lift_side, lift_front, lift_off), interaction_prompt=ep)
        self.assertIsNone(match_interaction_prompt(snap_e, lift_side))
        self.assertIsNone(match_interaction_prompt(snap_e, lift_off))
        self.assertIsNotNone(match_interaction_prompt(snap_e, lift_front))

    def test_elevator_close_door_cue_and_nav_trace_throttle_ko_en(self) -> None:
        from elite_access.onfoot_nav_solution import (
            ONFOOT_TRACE_INTERVAL_S,
            build_onfoot_nav_solution,
            maybe_record_onfoot_trace,
        )

        lift_door = OnFootTarget(
            target_id='elevator:1', category='elevator', kind='concourse_turbolift', name='1',
            distance_m=2.05, azimuth_deg=1.9, floor_delta_m=0.0,
        )
        snap = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(), targets=(lift_door,))
        for lang, expect in (('ko', '문 바로 앞입니다'), ('en', 'Right at the elevator doors')):
            with use_language(lang):
                mon = OnFootMonitor(clock=lambda: 500.0, movement_key_held_fn=lambda: False)
                ev = mon.update(snap, tracked_target=lift_door, lang=lang)
                self.assertTrue(ev.messages)
                self.assertIn(expect, ev.messages[0])
                self.assertNotIn('가까이', ev.messages[0])
                self.assertNotIn('step closer', ev.messages[0])

        recorded: list[tuple[str, str, dict]] = []

        class _FakeRt:
            def record(self, cat: str, kind: str, data: dict) -> None:
                recorded.append((cat, kind, data))

        rt = _FakeRt()
        sol = build_onfoot_nav_solution(snap, tracked_target=lift_door, beacon_enabled=True, acquire_deg=2.8)
        self.assertTrue(maybe_record_onfoot_trace(rt, snap, sol, cam_yaw=12.3, now=100.0))
        self.assertFalse(maybe_record_onfoot_trace(rt, snap, sol, cam_yaw=12.5, now=100.0 + ONFOOT_TRACE_INTERVAL_S - 0.05))
        self.assertTrue(maybe_record_onfoot_trace(rt, snap, sol, cam_yaw=14.0, now=100.0 + ONFOOT_TRACE_INTERVAL_S + 0.01))
        self.assertEqual(len(recorded), 2)
        cat, kind, payload = recorded[0]
        self.assertEqual((cat, kind), ('system', 'onfoot_nav_trace'))
        self.assertEqual(payload['target_id'], 'elevator:1')
        self.assertEqual(payload['acq_deg'], 2.8)
        self.assertEqual(len(payload['pos']), 3)

    def test_initial_alerts_fire_when_clock_starts_near_zero_ko_en(self) -> None:
        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [0.0]
                held = [False]
                mon = OnFootMonitor(clock=lambda: now[0], movement_key_held_fn=lambda: held[0])

                # 1. Close-range assist fires immediately at t=0.0 and respects cooldown at t=0.5
                tgt = OnFootTarget(
                    target_id='term:1', category='terminal', kind='concourse_terminal', name='Terminal',
                    distance_m=2.2, azimuth_deg=30.0, floor_delta_m=0.0,
                )
                ev_close = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=0.0)),
                    tracked_target=tgt,
                    lang=lang,
                )
                self.assertEqual(len(ev_close.messages), 1)
                self.assertIn('30', ev_close.messages[0])

                now[0] = 0.5
                ev_cd = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=0.0)),
                    tracked_target=tgt,
                    lang=lang,
                )
                self.assertEqual(ev_cd.messages, ())

                # 2. Initial proximity [E] prompt fires immediately near t=0.0
                prompt = OnFootInteractionPrompt(
                    object_name='Terminal', action_text='Interact', binding_text='[E]', in_interact_range=True,
                )
                ev_prompt = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pitch=0.0), interaction_prompt=prompt),
                    tracked_target=tgt,
                    lang=lang,
                )
                self.assertTrue(ev_prompt.play_arrival_cue)
                self.assertEqual(ev_prompt.messages, ('Terminal, Interact [E]',))

                # 3. Reset at t=0.6 still lets initial pitch & stuck alerts fire immediately after hold windows
                mon.reset()
                now[0] = 0.6
                held[0] = True
                mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(1.0, 0.0, 1.0), pitch=25.0)),
                    lang=lang,
                )
                now[0] = 1.6
                ev_alerts = mon.update(
                    HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(1.01, 0.0, 1.0), pitch=25.0)),
                    lang=lang,
                )
                self.assertEqual(len(ev_alerts.messages), 2)
                self.assertTrue(any('25' in m for m in ev_alerts.messages))
                self.assertTrue(any(('막혔' if lang == 'ko' else 'Blocked') in m for m in ev_alerts.messages))


if __name__ == '__main__':
    unittest.main()
