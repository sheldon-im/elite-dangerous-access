"""Offline regression tests for elevator exit guide, Concourse stair barycentric height, and turn responsiveness."""
from __future__ import annotations

import unittest

from elite_access.onfoot_elevator_exit import (
    ElevatorExitGuide,
    compute_elevator_exit_point,
    compute_lead_guide_clearance_hints,
)
from elite_access.onfoot_monitor import OnFootMonitor
from elite_access.onfoot_obstacle_grid import probe_local_clearance
from elite_access.onfoot_pathfinder import OnFootPathfinder, _closest_point_on_poly, find_nearest_poly
from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly
from native.hubs.humanoid_state.views import (
    HumanoidStateSnapshot,
    OnFootInteractionPrompt,
    OnFootPlayerPose,
    OnFootTarget,
)


def _pose(pos=(0.0, 0.0, 0.0), fwd=(0.0, 0.0, 1.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0)) -> OnFootPlayerPose:
    return OnFootPlayerPose(world_pos=pos, right=right, up=up, forward=fwd)


def _make_concourse_nav_with_stairs() -> NavMeshGraph:
    """Synthetic Concourse NavMesh: lower lobby (y=-5.5) -> sloped stair quad -> upper terrace (y=-1.5)."""
    # Poly (0, 0): lower lobby Z=[-10 .. -4], X=[-4 .. +4], Y=-5.5
    p_low = NavMeshPoly(
        poly_key=(0, 0),
        verts=((-4.0, -5.5, -10.0), (4.0, -5.5, -10.0), (4.0, -5.5, -4.0), (-4.0, -5.5, -4.0)),
        centroid=(0.0, -5.5, -7.0),
        bmin=(-4.0, -5.5, -10.0),
        bmax=(4.0, -5.5, -4.0),
        neighbors=(((0, 1), (-1.6, -5.5, -4.0), (1.6, -5.5, -4.0)),),
    )
    # Poly (0, 1): realistic 3.2m-wide sloped stair ramp Z=[-4 .. +4], Y rises linearly -5.5 -> -1.5 (exact plane!)
    # Add an extra vertex near top-left to expose IDW skew if barycentric were ever regressed!
    p_stair = NavMeshPoly(
        poly_key=(0, 1),
        verts=(
            (-1.6, -5.5, -4.0),
            (1.6, -5.5, -4.0),
            (1.6, -1.5, 4.0),
            (0.0, -1.5, 4.0),
            (-1.6, -1.5, 4.0),
        ),
        centroid=(0.0, -3.5, 0.0),
        bmin=(-1.6, -5.5, -4.0),
        bmax=(1.6, -1.5, 4.0),
        neighbors=(
            ((0, 0), (-1.6, -5.5, -4.0), (1.6, -5.5, -4.0)),
            ((0, 2), (-1.6, -1.5, 4.0), (1.6, -1.5, 4.0)),
        ),
    )
    # Poly (0, 2): upper terrace Z=[+4 .. +12], X=[-8 .. +4], Y=-1.5 (requires left turn at top!)
    p_high = NavMeshPoly(
        poly_key=(0, 2),
        verts=((-8.0, -1.5, 4.0), (4.0, -1.5, 4.0), (4.0, -1.5, 12.0), (-8.0, -1.5, 12.0)),
        centroid=(-2.0, -1.5, 8.0),
        bmin=(-8.0, -1.5, 4.0),
        bmax=(4.0, -1.5, 12.0),
        neighbors=(((0, 1), (-1.6, -1.5, 4.0), (1.6, -1.5, 4.0)),),
    )
    return NavMeshGraph(
        cache_key=(0x1000, ((0, 0, 3),)),
        origin_world=(0.0, 0.0, 0.0),
        right_world=(1.0, 0.0, 0.0),
        up_world=(0.0, 1.0, 0.0),
        forward_world=(0.0, 0.0, 1.0),
        polys={(0, 0): p_low, (0, 1): p_stair, (0, 2): p_high},
        poly_component={(0, 0): 1, (0, 1): 1, (0, 2): 1},
        local_bmin=(-8.0, -5.5, -10.0),
        local_bmax=(4.0, -1.5, 12.0),
        tile_count=1,
        poly_count=3,
        vert_count=13,
    )


class ElevatorExitAndStairTests(unittest.TestCase):
    def test_concourse_barycentric_stair_height_and_offmesh_elevator_cab_routing(self) -> None:
        nav = _make_concourse_nav_with_stairs()
        stair_poly = nav.polys[(0, 1)]
        # Exact linear slope: at z=0.0, height MUST be -3.50 (IDW with extra top vertex skewed upward!)
        pt_mid, hd, vd = _closest_point_on_poly((0.0, -3.5, 0.0), stair_poly)
        self.assertAlmostEqual(hd, 0.0, places=5)
        self.assertAlmostEqual(pt_mid[1], -3.5, places=4)
        self.assertAlmostEqual(vd, 0.0, places=4)

        # Walking UP the stairs: probe_local_clearance follows the true slope smoothly with zero false wall blocks
        p_climb = _pose(pos=(0.0, -4.5, -2.0), fwd=(0.0, 0.0, 1.0))
        fm, lm, rm = probe_local_clearance(p_climb, navmesh=nav)
        self.assertIsNotNone(fm)
        self.assertGreaterEqual(fm, 3.0)

        # Standing inside an off-mesh Concourse elevator cab 7m behind the lobby (z=-17, lobby starts z=-10):
        # OnFootPathfinder MUST route straight out to the doorway threshold (wp[0] near z=-10) first!
        pf = OnFootPathfinder()
        p_cab = _pose(pos=(0.0, -5.5, -17.0), fwd=(0.0, 0.0, -1.0), right=(-1.0, 0.0, 0.0))
        goal_w = (-6.0, -1.5, 10.0)
        tgt = OnFootTarget(
            target_id='vendor:1', category='vendor', kind='inter_astra', name='Inter Astra',
            world_pos=goal_w, local_xyz=(6.0, 4.0, -27.0), distance_m=28.0, azimuth_deg=167.0,
            has_exact_3d=True,
        )
        g = pf.compute_guidance(nav, p_cab, tgt)
        self.assertIsNotNone(g)
        self.assertTrue(g.using_navmesh)
        # First waypoint must sit at the lobby doorway threshold (z ~ -10), NOT cut diagonally into z=4!
        self.assertLessEqual(g.waypoints_world[0][2], -9.5)

        # Stair-landing vertical reach guard: standing 0.75m below the top landing must NOT skip the top landing early!
        p_near_top = _pose(pos=(0.0, -2.25, 2.5), fwd=(0.0, 0.0, 1.0))
        g_top = pf.compute_guidance(nav, p_near_top, OnFootTarget(
            target_id='vendor:1', category='vendor', kind='inter_astra', name='Inter Astra',
            world_pos=(-7.0, -1.5, 5.0), local_xyz=(-7.0, 0.75, 2.5), distance_m=7.5, azimuth_deg=-70.0,
            has_exact_3d=True,
        ))
        self.assertIsNotNone(g_top)
        self.assertGreaterEqual(g_top.intermediate_waypoint_count, 1)
        self.assertLess(abs(g_top.next_waypoint_azimuth_deg), 40.0)

    def test_elevator_exit_guide_concourse_and_hangar_bilingual(self) -> None:
        nav = _make_concourse_nav_with_stairs()
        now = [100.0]
        guide = ElevatorExitGuide(clock=lambda: now[0])

        # 1. Start in Hangar (initial on-foot disembark MUST NOT trigger elevator exit!)
        snap_h = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose(pos=(0.0, 0.0, 0.0)))
        u0 = guide.update(snap_h, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko')
        self.assertFalse(u0.active)
        self.assertEqual(u0.message, '')

        # 2. Ride Express Lift from Hangar -> Concourse:
        #    Position teleports 1s BEFORE Status.json updates zone ('hangar' -> 'concourse').
        #    Exit announcement MUST wait briefly for zone catch-up, then fire ONCE (no early speech, no duplicate!).
        now[0] += 8.0
        p_arr = _pose(pos=(0.0, -5.5, -15.0), fwd=(0.0, 0.0, -1.0), right=(-1.0, 0.0, 0.0))
        snap_pre_zone = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_arr, targets=(
            OnFootTarget(target_id='lift:c1', category='elevator', kind='concourse_turbolift', name='1', world_pos=(0.0, -5.5, -16.0), distance_m=1.0, has_exact_3d=True),
        ))
        u1_wait = guide.update(
            snap_pre_zone, menu_open=False, foreground=True, scanner_beacon_enabled=False, navmesh=nav, lang='ko',
        )
        self.assertFalse(u1_wait.active)
        self.assertEqual(u1_wait.message, '')

        # 1s later Status.json switches zone -> 'concourse': activates immediately ONCE with exact Concourse exit!
        now[0] += 1.0
        snap_c = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_arr)
        u1 = guide.update(
            snap_c, menu_open=False, foreground=True, scanner_beacon_enabled=False, navmesh=nav, lang='ko',
        )
        self.assertTrue(u1.active)
        self.assertIsNotNone(u1.target)
        self.assertEqual(u1.target.kind, 'elevator_exit')
        # Exit lies straight behind (+Z), ~180 deg from back-facing arrival pose!
        self.assertGreater(abs(u1.target.azimuth_deg), 165.0)
        self.assertIn('출구', u1.message)
        self.assertIn('비콘', u1.message)

        # Next tick in Concourse: stays active with NO duplicate speech!
        now[0] += 0.25
        u1_dup = guide.update(
            snap_c, menu_open=False, foreground=True, scanner_beacon_enabled=False, navmesh=nav, lang='ko',
        )
        self.assertTrue(u1_dup.active)
        self.assertEqual(u1_dup.message, '')

        # 3. Player turns around 180 deg to face open door (+Z) and walks out 4m -> auto-completes!
        now[0] += 3.0
        p_out = _pose(pos=(0.0, -5.5, -10.8), fwd=(0.0, 0.0, 1.0), right=(1.0, 0.0, 0.0))
        u2 = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_out),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, navmesh=nav, lang='en',
        )
        self.assertFalse(u2.active)
        self.assertTrue(u2.play_exit_cue)
        self.assertEqual(u2.message, 'Exited the elevator.')

        # 4. Ride Concourse -> Hangar: HangarFrame -forward guides straight out onto platform toward ship!
        now[0] += 10.0
        lifts = (
            OnFootTarget(target_id='lift:1', category='elevator', kind='hangar_turbolift', name='1', world_pos=(-4.0, 2.0, 60.0), distance_m=4.0, has_exact_3d=True),
            OnFootTarget(target_id='lift:2', category='elevator', kind='hangar_turbolift', name='2', world_pos=(4.0, 2.0, 60.0), distance_m=4.0, has_exact_3d=True),
            OnFootTarget(target_id='ship:own', category='ship', kind='ship_boarding', name='Ship', world_pos=(0.0, 0.0, 0.0), distance_m=60.0, has_exact_3d=True),
        )
        p_hlift = _pose(pos=(0.0, 2.0, 60.0), fwd=(0.0, 0.0, 1.0), right=(1.0, 0.0, 0.0))
        snap_h2 = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_hlift, targets=lifts)
        exit_w = compute_elevator_exit_point(snap_h2)
        self.assertIsNotNone(exit_w)
        # Straight out of Hangar lift bank toward ship (-Z direction): exit_w.z < 57.0!
        self.assertLess(exit_w[2], 57.0)

        u3 = guide.update(snap_h2, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='en')
        self.assertTrue(u3.active)
        self.assertIn('Exit', u3.message)

        # User enabling normal scanner beacon immediately cancels temporary exit guide!
        u4 = guide.update(snap_h2, menu_open=False, foreground=True, scanner_beacon_enabled=True, lang='en')
        self.assertFalse(u4.active)
        self.assertFalse(guide.active)

    def test_final_goal_ahead_suppresses_false_wall_block_and_close_turn_updates_fast(self) -> None:
        nav = _make_concourse_nav_with_stairs()
        # Standing 0.9m in front of upper wall edge (z=11.1, wall at z=12.0), facing wall-mounted elevator button at z=12.0
        p_near_wall = _pose(pos=(0.0, -1.5, 11.1), fwd=(0.0, 0.0, 1.0))
        snap = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_near_wall)
        wall_tgt = OnFootTarget(
            target_id='lift:wall', category='elevator', kind='concourse_turbolift', name='1',
            world_pos=(0.0, -1.5, 12.0), local_xyz=(0.0, 0.0, 0.9), distance_m=0.9, azimuth_deg=2.0,
            has_exact_3d=True,
        )
        blk, _sign = compute_lead_guide_clearance_hints(
            snap, navmesh=nav, steer_target=wall_tgt, intermediate_waypoint_count=0,
        )
        self.assertFalse(blk)

        # Close-range boarding-ring rotation updates promptly after 1.7s when angle changes >= 35 deg (not 5.2s silence!)
        now = [200.0]
        mon = OnFootMonitor(clock=lambda: now[0], movement_vector_fn=lambda: (0.0, 0.0))

        def _ring_snap(az: float) -> tuple[HumanoidStateSnapshot, OnFootTarget]:
            t_ring = OnFootTarget(
                target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                world_pos=(0.0, 0.0, 1.3), local_xyz=(0.0, 0.0, 1.3), distance_m=1.3, azimuth_deg=az,
                has_exact_3d=True,
            )
            return HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose(), targets=(t_ring,)), t_ring

        s1, t1 = _ring_snap(-172.0)
        ev1 = mon.update(s1, tracked_target=t1, lang='ko')
        self.assertTrue(any('172도' in m for m in ev1.messages))

        now[0] += 1.8
        s2, t2 = _ring_snap(-110.0)
        ev2 = mon.update(s2, tracked_target=t2, lang='ko')
        self.assertTrue(any('110도' in m for m in ev2.messages))

    def test_hangar_lift_entry_two_stage_handover_ship_guard_and_please_wait(self) -> None:
        from elite_access.onfoot_beacon import ForwardBlockSchmitt, compute_lead_guide_hints_with_clearance
        from elite_access.onfoot_elevator_entry import (
            compute_elevator_entry_geometry,
            select_interacted_elevator_target,
        )
        from elite_access.runtime.monitors_onfoot import OnFootMonitorsMixin
        from native.hubs.scaleform.hud.humanoid_markers import _extract_interaction_marker

        # 1. Player standing off-axis behind pillar between Lift 1 and Lift 3 facing Lift 1
        lifts = (
            OnFootTarget(target_id='lift:1', category='elevator', kind='hangar_turbolift', name='1',
                         world_pos=(-6.0, 1.97, 122.2), distance_m=2.29, azimuth_deg=-7.8, has_exact_3d=True),
            OnFootTarget(target_id='lift:3', category='elevator', kind='hangar_turbolift', name='3',
                         world_pos=(-2.0, 1.97, 122.2), distance_m=2.76, azimuth_deg=96.6, has_exact_3d=True),
            OnFootTarget(target_id='lift:4', category='elevator', kind='hangar_turbolift', name='4',
                         world_pos=(2.0, 1.97, 122.2), distance_m=6.48, azimuth_deg=116.6, has_exact_3d=True),
            OnFootTarget(target_id='lift:2', category='elevator', kind='hangar_turbolift', name='2',
                         world_pos=(6.0, 1.97, 122.2), distance_m=10.41, azimuth_deg=121.8, has_exact_3d=True),
            OnFootTarget(target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                         world_pos=(0.0, 0.0, 0.0), distance_m=120.8, azimuth_deg=-141.8, has_exact_3d=True),
        )
        p_pillar = _pose(pos=(-4.3, 1.97, 120.67), fwd=(-0.7, 0.0, 0.714), right=(0.714, 0.0, 0.7))
        snap_pillar = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_pillar, targets=lifts)
        picked = select_interacted_elevator_target(snap_pillar)
        self.assertIsNotNone(picked)
        assert picked is not None
        self.assertEqual(picked.target_id, 'lift:1')

        # 2. Full two-stage handover: HumanoidBoardingPanelApp opens -> closes -> Stage A (staging) -> Stage B (cabin) -> done
        now = [500.0]
        guide = ElevatorExitGuide(clock=lambda: now[0])
        u_menu = guide.update(
            snap_pillar, menu_open=True, foreground=True, scanner_beacon_enabled=False,
            active_root='HumanoidBoardingPanelApp', lang='ko',
        )
        self.assertFalse(u_menu.active)

        now[0] += 1.0
        u_stage_a = guide.update(
            snap_pillar, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        self.assertTrue(u_stage_a.active)
        self.assertIsNotNone(u_stage_a.target)
        assert u_stage_a.target is not None
        self.assertEqual(u_stage_a.target.kind, 'elevator_entry')
        # Stage A targets front of doorway (-6.0, 1.97, 120.0), clearing the pillar without excessive backup!
        self.assertAlmostEqual(u_stage_a.target.world_pos[0], -6.0, delta=0.1)
        self.assertAlmostEqual(u_stage_a.target.world_pos[2], 120.0, delta=0.1)
        self.assertIn('엘리베이터 문이 열립니다', u_stage_a.message)

        # Player steps out to front of Lift 1 door (-6.0, 1.97, 120.0) -> transitions to Stage B (cabin center!)
        now[0] += 2.0
        p_front = _pose(pos=(-6.0, 1.97, 120.0), fwd=(0.0, 0.0, 1.0), right=(1.0, 0.0, 0.0))
        u_stage_b = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_front, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        self.assertTrue(u_stage_b.active)
        self.assertTrue(u_stage_b.play_exit_cue)
        assert u_stage_b.target is not None
        self.assertAlmostEqual(u_stage_b.target.world_pos[2], 123.3, delta=0.1)
        self.assertIn('문 정면입니다', u_stage_b.message)

        # Player walks straight inside cabin (-6.0, 1.97, 122.1) -> auto-completes!
        now[0] += 2.0
        p_in = _pose(pos=(-6.0, 1.97, 122.1), fwd=(0.0, 0.0, 1.0), right=(1.0, 0.0, 0.0))
        u_done = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_in, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='en',
        )
        self.assertFalse(u_done.active)
        self.assertTrue(u_done.play_exit_cue)
        self.assertEqual(u_done.message, 'Inside the elevator.')

        # Bug #8 regression: arriving at doorway facing sideways (+90 deg) must NOT say '그대로 안으로'!
        guide_side = ElevatorExitGuide(clock=lambda: now[0])
        guide_side.update(
            snap_pillar, menu_open=True, foreground=True, scanner_beacon_enabled=False,
            active_root='HumanoidBoardingPanelApp', lang='ko',
        )
        now[0] += 1.0
        guide_side.update(snap_pillar, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko')
        now[0] += 1.0
        p_front_side = _pose(pos=(-6.0, 1.97, 119.5), fwd=(1.0, 0.0, 0.0), right=(0.0, 0.0, -1.0))
        u_side_b = guide_side.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_front_side, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        self.assertTrue(u_side_b.active)
        self.assertNotIn('그대로 안으로', u_side_b.message)
        self.assertIn('문 앞입니다', u_side_b.message)

        # 3. Ship-boarding guard: HumanoidBoardingPanelApp near ship must NOT arm elevator entry
        ship_close = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
            world_pos=(0.0, 0.0, 0.0), distance_m=0.8, has_exact_3d=True,
        )
        snap_ship = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose(pos=(0.0, 0.0, 0.8)), targets=(ship_close, lifts[0]))
        self.assertIsNone(select_interacted_elevator_target(snap_ship, tracked_target=ship_close))
        self.assertFalse(guide.note_lift_menu_open(snap_ship, active_root='HumanoidBoardingPanelApp', tracked_target=ship_close))

        # 4. Concourse off-mesh NavMesh entry -> zone switch to Hangar cancels entry & triggers exit
        nav = _make_concourse_nav_with_stairs()
        c_lift = OnFootTarget(
            target_id='lift:c1', category='elevator', kind='concourse_turbolift', name='1',
            world_pos=(0.0, -5.5, -13.0), distance_m=2.0, azimuth_deg=0.0, has_exact_3d=True,
        )
        p_lobby = _pose(pos=(0.0, -5.5, -9.8), fwd=(0.0, 0.0, -1.0), right=(-1.0, 0.0, 0.0))
        snap_clobby = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_lobby, targets=(c_lift,))
        geom_c = compute_elevator_entry_geometry(snap_clobby, c_lift, navmesh=nav)
        self.assertIsNotNone(geom_c)
        assert geom_c is not None
        self.assertLess(geom_c.inward_dir[2], -0.8)  # points straight from lobby edge into off-mesh cab (-Z)
        self.assertLess(geom_c.cabin_world[2], c_lift.world_pos[2])

        # 5. Open-doorway static-wall exemption for elevator_entry (|az|<=25) while PropNPC STILL blocks!
        entry_tgt = OnFootTarget(
            target_id='elevator:entry', category='elevator', kind='elevator_entry', name='Elevator Entry',
            world_pos=(0.0, -1.5, 13.6), local_xyz=(0.0, 0.0, 2.4), distance_m=2.4, azimuth_deg=15.0,
            has_exact_3d=True,
        )
        p_door = _pose(pos=(0.0, -1.5, 11.2), fwd=(0.0, 0.0, 1.0))
        blk_static, _s, _l, _r = compute_lead_guide_hints_with_clearance(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_door),
            navmesh=nav, steer_target=entry_tgt, schmitt=ForwardBlockSchmitt(),
        )
        self.assertFalse(blk_static)
        blk_npc, _s2, _l2, _r2 = compute_lead_guide_hints_with_clearance(
            HumanoidStateSnapshot(
                on_foot=True, zone='concourse', pose=p_door,
                dynamic_obstacles=((0.0, -1.5, 12.0, 0.45),),
            ),
            navmesh=nav, steer_target=entry_tgt, schmitt=ForwardBlockSchmitt(),
        )
        self.assertTrue(blk_npc)

        # 6. _maybe_clear_beacon_on_interaction arms entry handover when elevator panel opens
        class _FakeProv:
            root = 'HumanoidBoardingPanelApp'

        class _FakeScanner:
            beacon_enabled = True

            def clear_beacon(self) -> None:
                self.beacon_enabled = False

        class _Rt(OnFootMonitorsMixin):
            def __init__(self) -> None:
                self.provider = _FakeProv()
                self._onfoot_elevator_exit = ElevatorExitGuide(clock=lambda: now[0])

            def _active_onfoot_ui_root(self):
                return self.provider.root

            def _latest_humanoid_snapshot(self):
                return snap_pillar

            def _latest_humanoid_navmesh(self):
                return None

            def _latest_humanoid_physics_grid(self):
                return None

        rt = _Rt()
        sc = _FakeScanner()
        self.assertTrue(rt._maybe_clear_beacon_on_interaction(
            scanner=sc, tracked=lifts[0], interact_ready=True, beacon=None, now=now[0], snapshot=snap_pillar,
        ))
        self.assertFalse(sc.beacon_enabled)
        self.assertIsNotNone(rt._onfoot_elevator_exit._entry._pending_geom)

        # 7. Scaleform marker "Express Lift, Please wait" (no [E]) MUST be in_interact_range=False
        from unittest.mock import patch

        class _FakeGraph:
            pass

        with patch(
            'native.hubs.scaleform.hud.humanoid_markers._collect_named_texts',
            return_value=[('objectName', 'Express Lift'), ('objectState', 'Please wait')],
        ):
            obj_nm, act_txt, bind_txt, in_rng = _extract_interaction_marker(_FakeGraph(), {}, None, '', None)
        self.assertEqual(obj_nm, 'Express Lift')
        self.assertEqual(act_txt, 'Please wait')
        self.assertEqual(bind_txt, '')
        self.assertFalse(in_rng)

    def test_elevator_entry_pre_doorway_slowdown_and_bidirectional_restaging(self) -> None:
        from elite_access.onfoot_nav_solution import ForwardBlockSchmitt, compute_lead_guide_hints_with_clearance

        lifts = (
            OnFootTarget(target_id='lift:1', category='elevator', kind='hangar_turbolift', name='1',
                         world_pos=(-6.0, 1.97, 122.2), distance_m=4.2, azimuth_deg=0.0, has_exact_3d=True),
            OnFootTarget(target_id='lift:3', category='elevator', kind='hangar_turbolift', name='3',
                         world_pos=(-2.0, 1.97, 122.2), distance_m=8.0, azimuth_deg=10.0, has_exact_3d=True),
            OnFootTarget(target_id='lift:4', category='elevator', kind='hangar_turbolift', name='4',
                         world_pos=(2.0, 1.97, 122.2), distance_m=12.0, azimuth_deg=12.0, has_exact_3d=True),
            OnFootTarget(target_id='lift:2', category='elevator', kind='hangar_turbolift', name='2',
                         world_pos=(6.0, 1.97, 122.2), distance_m=16.0, azimuth_deg=14.0, has_exact_3d=True),
            OnFootTarget(target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                         world_pos=(0.0, 0.0, 0.0), distance_m=120.0, azimuth_deg=-100.0, has_exact_3d=True),
        )
        # Player starts off-axis left at x=-9.5, z=119.5 walking right (+X) toward doorway at x=-6.0
        now = [100.0]
        guide = ElevatorExitGuide(clock=lambda: now[0])
        p_start = OnFootPlayerPose(
            world_pos=(-9.5, 1.97, 119.5), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0),
            forward=(1.0, 0.0, 0.0), speed_m_s=2.8,
        )
        snap0 = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_start, targets=lifts)
        guide.update(snap0, menu_open=True, foreground=True, scanner_beacon_enabled=False,
                     active_root='HumanoidBoardingPanelApp', lang='ko')
        now[0] += 0.5
        u_a = guide.update(snap0, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko')
        self.assertTrue(u_a.active)
        assert u_a.target is not None
        self.assertEqual(u_a.target.role, 'staging')

        # Stage A does NOT exempt static walls before reaching the doorway
        nav = _make_concourse_nav_with_stairs()
        staging_tgt = OnFootTarget(
            target_id='elevator:entry', category='elevator', kind='elevator_entry', name='Elevator Entry',
            role='staging', world_pos=(0.0, -1.5, 13.6), local_xyz=(0.0, 0.0, 2.4), distance_m=2.4,
            azimuth_deg=0.0, has_exact_3d=True,
        )
        p_door = _pose(pos=(0.0, -1.5, 11.2), fwd=(0.0, 0.0, 1.0))
        blk_a_wall, _s2, _l2, _r2 = compute_lead_guide_hints_with_clearance(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_door),
            navmesh=nav, steer_target=staging_tgt, schmitt=ForwardBlockSchmitt(),
        )
        self.assertTrue(blk_a_wall)

        # Approaching doorway center at 2.8 m/s (lat=1.8m) emits concise slowdown + turn-left prep cue
        now[0] += 0.5
        p_warn = OnFootPlayerPose(
            world_pos=(-7.8, 1.97, 119.5), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0),
            forward=(1.0, 0.0, 0.0), speed_m_s=2.8,
        )
        u_warn = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_warn, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        self.assertTrue(u_warn.play_slowdown_cue)
        self.assertIn('곧 문 앞', u_warn.message)
        self.assertIn('왼쪽', u_warn.message)

        # Crossing centerline enters Stage B (cabin)
        now[0] += 0.5
        p_center = OnFootPlayerPose(
            world_pos=(-6.0, 1.97, 119.5), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0),
            forward=(1.0, 0.0, 0.0), speed_m_s=2.8,
        )
        u_b = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_center, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        assert u_b.target is not None
        self.assertEqual(u_b.target.role, 'cabin')

        # Braking drift (lat=1.25m) 0.4s after entering Stage B MUST NOT ping-pong back to staging!
        now[0] += 0.4
        p_brake = OnFootPlayerPose(
            world_pos=(-4.75, 1.97, 119.5), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0),
            forward=(1.0, 0.0, 0.0), speed_m_s=0.6,
        )
        u_hold = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_brake, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        assert u_hold.target is not None
        self.assertEqual(u_hold.target.role, 'cabin')

        # Genuine overshoot behind right doorframe after grace (lat=1.8m > 1.45m) reverts cabin -> staging!
        now[0] += 0.7
        p_over = OnFootPlayerPose(
            world_pos=(-4.2, 1.97, 119.5), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0),
            forward=(1.0, 0.0, 0.0), speed_m_s=0.4,
        )
        u_rev = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_over, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        self.assertTrue(u_rev.active)
        self.assertTrue(u_rev.play_slowdown_cue)
        assert u_rev.target is not None
        self.assertEqual(u_rev.target.role, 'staging')
        self.assertIn('문 중심에서 벗어났습니다', u_rev.message)

        # Immediately moving away 0.03s after re-staging MUST NOT emit a false '곧 문 앞' slowdown!
        now[0] += 0.03
        p_away = OnFootPlayerPose(
            world_pos=(-3.9, 1.97, 119.5), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0),
            forward=(1.0, 0.0, 0.0), speed_m_s=2.0,
        )
        u_no_spam = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_away, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='ko',
        )
        self.assertFalse(u_no_spam.play_slowdown_cue)
        self.assertEqual(u_no_spam.message, '')

        # English parity check on re-staging after cooldown & Stage-B grace window
        now[0] += 2.5
        u_b2 = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_center, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='en',
        )
        assert u_b2.target is not None and u_b2.target.role == 'cabin'
        now[0] += 1.1
        u_rev_en = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_over, targets=lifts),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='en',
        )
        self.assertIn('Off doorway center', u_rev_en.message)

    def test_concourse_twin_door_bank_gaze_selection_bank_completion_and_pillar_stall_shift(self) -> None:
        from elite_access.onfoot_elevator_entry import compute_elevator_entry_geometry

        # Wide Concourse lobby X=[-6..+6], Z=[-10..-4]; central pillar lift anchor at (0, -5.5, -2.36) (1.64m behind wall)
        nav_wide = NavMeshGraph(
            cache_key=(0x2000, ((0, 0, 1),)),
            origin_world=(0.0, 0.0, 0.0),
            right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0),
            forward_world=(0.0, 0.0, 1.0),
            polys={
                (0, 0): NavMeshPoly(
                    poly_key=(0, 0),
                    verts=((-6.0, -5.5, -10.0), (6.0, -5.5, -10.0), (6.0, -5.5, -4.0), (-6.0, -5.5, -4.0)),
                    centroid=(0.0, -5.5, -7.0), bmin=(-6.0, -5.5, -10.0), bmax=(6.0, -5.5, -4.0), neighbors=(),
                ),
            },
            poly_component={(0, 0): 1},
            local_bmin=(-6.0, -5.5, -10.0), local_bmax=(6.0, -5.5, -4.0),
            tile_count=1, poly_count=1, vert_count=4,
        )
        lift = OnFootTarget(
            target_id='elevator:bank', category='elevator', kind='concourse_turbolift', name='1',
            world_pos=(0.0, -5.5, -2.36), distance_m=2.0, azimuth_deg=0.0, has_exact_3d=True,
        )
        # Note: in right-handed (up=(0,1,0), inw=(0,0,1)), side_vec = up x inw = (+1, 0, 0)!
        # Gaze slightly toward +X call panel -> selects +2.10m door!
        p_pos_panel = _pose(pos=(0.0, -5.5, -5.0), fwd=(0.35, 0.0, 0.937), right=(0.937, 0.0, -0.35))
        g_pos = compute_elevator_entry_geometry(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_pos_panel, targets=(lift,)),
            lift, navmesh=nav_wide,
        )
        assert g_pos is not None
        self.assertAlmostEqual(g_pos.lift_world[0], 2.10, delta=0.05)
        self.assertAlmostEqual(g_pos.cabin_world[0], 2.10, delta=0.05)
        self.assertAlmostEqual(g_pos.staging_world[0], 2.10, delta=0.10)

        # Gaze slightly toward -X call panel -> selects -2.10m door!
        p_neg_panel = _pose(pos=(0.0, -5.5, -5.0), fwd=(-0.35, 0.0, 0.937), right=(0.937, 0.0, 0.35))
        g_neg = compute_elevator_entry_geometry(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_neg_panel, targets=(lift,)),
            lift, navmesh=nav_wide,
        )
        assert g_neg is not None
        self.assertAlmostEqual(g_neg.lift_world[0], -2.10, delta=0.05)

        # Entering the OPPOSITE door cabin (+2.05m, depth=+0.95m) still triggers bank-wide completion!
        now = [300.0]
        guide = ElevatorExitGuide(clock=lambda: now[0])
        snap_neg = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_neg_panel, targets=(lift,))
        guide.update(snap_neg, menu_open=True, foreground=True, scanner_beacon_enabled=False,
                     active_root='HumanoidBoardingPanelApp', navmesh=nav_wide, lang='ko')
        now[0] += 0.5
        u_open = guide.update(snap_neg, menu_open=False, foreground=True, scanner_beacon_enabled=False,
                              navmesh=nav_wide, lang='ko')
        self.assertTrue(u_open.active)
        now[0] += 2.0
        u_bank_done = guide.update(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=_pose(pos=(2.05, -5.5, -1.40)), targets=(lift,)),
            menu_open=False, foreground=True, scanner_beacon_enabled=False, navmesh=nav_wide, lang='ko',
        )
        self.assertFalse(u_bank_done.active)
        self.assertIn('엘리베이터 안으로 들어왔습니다', u_bank_done.message)

        # Narrow single-door alcove (X=[-1.2..+1.2]) stays centered at 0.0m, and pillar stall auto-shifts when moving_forward=True!
        nav_narrow = NavMeshGraph(
            cache_key=(0x2001, ((0, 0, 1),)),
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0), up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            polys={
                (0, 0): NavMeshPoly(
                    poly_key=(0, 0),
                    verts=((-1.2, -5.5, -10.0), (1.2, -5.5, -10.0), (1.2, -5.5, -4.0), (-1.2, -5.5, -4.0)),
                    centroid=(0.0, -5.5, -7.0), bmin=(-1.2, -5.5, -10.0), bmax=(1.2, -5.5, -4.0), neighbors=(),
                ),
            },
            poly_component={(0, 0): 1}, local_bmin=(-1.2, -5.5, -10.0), local_bmax=(1.2, -5.5, -4.0),
            tile_count=1, poly_count=1, vert_count=4,
        )
        p_center = _pose(pos=(0.0, -5.5, -4.0), fwd=(0.0, 0.0, 1.0))
        snap_narrow = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_center, targets=(lift,))
        g_narrow = compute_elevator_entry_geometry(snap_narrow, lift, navmesh=nav_narrow)
        assert g_narrow is not None
        self.assertAlmostEqual(g_narrow.lift_world[0], 0.0, delta=0.05)

        guide2 = ElevatorExitGuide(clock=lambda: now[0])
        guide2.update(snap_narrow, menu_open=True, foreground=True, scanner_beacon_enabled=False,
                      active_root='HumanoidBoardingPanelApp', navmesh=nav_narrow, lang='en')
        now[0] += 0.5
        guide2.update(snap_narrow, menu_open=False, foreground=True, scanner_beacon_enabled=False,
                      navmesh=nav_narrow, lang='en')
        # Standing still for 3s (moving_forward=False) MUST NOT trigger pillar shift
        now[0] += 3.0
        u_still = guide2.update(snap_narrow, menu_open=False, foreground=True, scanner_beacon_enabled=False,
                                navmesh=nav_narrow, moving_forward=False, lang='en')
        self.assertEqual(u_still.message, '')
        # Pushing forward against pillar for >= 0.9s shifts to alternate doorway!
        guide2.update(snap_narrow, menu_open=False, foreground=True, scanner_beacon_enabled=False,
                      navmesh=nav_narrow, moving_forward=True, lang='en')
        now[0] += 1.0
        u_shift = guide2.update(snap_narrow, menu_open=False, foreground=True, scanner_beacon_enabled=False,
                                navmesh=nav_narrow, moving_forward=True, lang='en')
        self.assertTrue(u_shift.active)
        self.assertTrue(u_shift.play_slowdown_cue)
        self.assertIn('Pillar ahead', u_shift.message)

    def test_same_zone_teleport_settles_and_hangar_physics_poll_defers_and_backs_off(self) -> None:
        from elite_access.ui.monitor_polling import MonitorPollingMixin
        from elite_access.ui.polling import _PollLoopState
        import threading

        # 1. Genuine same-zone multi-deck lift teleport settles for 1.5s then activates cleanly
        now = [400.0]
        guide = ElevatorExitGuide(clock=lambda: now[0])
        lift_near = OnFootTarget(
            target_id='lift:s1', category='elevator', kind='hangar_turbolift', name='1',
            world_pos=(-4.0, 2.0, 60.0), distance_m=4.0, has_exact_3d=True,
        )
        lift_far = OnFootTarget(
            target_id='lift:s2', category='elevator', kind='hangar_turbolift', name='2',
            world_pos=(4.0, 2.0, 60.0), distance_m=4.0, has_exact_3d=True,
        )
        ship = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
            world_pos=(0.0, 0.0, 0.0), distance_m=60.0, has_exact_3d=True,
        )
        guide.update(HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose(pos=(0.0, 0.0, 0.0)), targets=(lift_near, lift_far, ship)),
                     menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='en')
        now[0] += 1.0
        snap_tp = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=_pose(pos=(0.0, 2.0, 60.0)), targets=(lift_near, lift_far, ship))
        self.assertFalse(guide.update(snap_tp, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='en').active)
        now[0] += 1.6
        u_tp = guide.update(snap_tp, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang='en')
        self.assertTrue(u_tp.active)
        self.assertIn('Exit', u_tp.message)

        # 2. MonitorPollingMixin skips PhysicsNavGrid in concourse, defers in hangar while elevator active, and backs off failures
        class _FakeProvider(MonitorPollingMixin):
            IDLE_POLL_SECONDS = 0.22

            def __init__(self) -> None:
                self._lock = threading.RLock()
                self._context = object()
                self._input_gate = None
                self._last_native_status = None
                self._last_ui_root_snapshot = None
                self._last_humanoid_snapshot = None
                self._last_humanoid_ns = 0
                self._last_humanoid_navmesh = None
                self._last_humanoid_navmesh_ns = 0
                self._last_humanoid_physics_grid = None
                self._last_humanoid_physics_grid_ns = 0
                self._onfoot_read_seq = 0
                self._onfoot_discovery_interval_s = 0.20
                self._onfoot_markers_interval_s = 0.06
                self._onfoot_discovery_mono = 0.0
                self._onfoot_markers_mono = 0.0
                self._onfoot_tracked_entity_addr = 0
                self._onfoot_turning_fast = False
                self._onfoot_turning_fast_since = 0.0
                self._onfoot_elevator_active = False
                self._cockpit_ui_absent_confirmed = True

            def has_active_ui_context(self) -> bool:
                return False

            def _wait_slice(self, *args, **kwargs) -> None:
                pass

        class _FakeReader:
            def __init__(self, zone: str) -> None:
                self.zone = zone
                self.pos = (0.0, 0.0, 0.0)
                self.phys_calls = 0

            def read_humanoid_state(self, *args, **kwargs):
                return HumanoidStateSnapshot(on_foot=True, zone=self.zone, pose=_pose(pos=self.pos)), 1

            def read_humanoid_navmesh(self, *args, **kwargs):
                return None

            def has_pending_humanoid_physics_grid(self) -> bool:
                return False

            def read_humanoid_physics_grid(self, *args, **kwargs):
                self.phys_calls += 1
                return None

        cfg = {
            'input_epoch': 0, 'gui_focus': None, 'compass_streaming': False, 'compass_cb': None,
            'hud_monitor': False, 'hud_monitor_cb': None, 'hud_monitor_iv': 1.0, 'hud_monitor_topic': 'all',
            'sc_monitor': False, 'sc_monitor_cb': None, 'sc_monitor_iv': 1.0, 'sc_last_idx': None,
            'orbital_monitor': False, 'orbital_monitor_cb': None, 'orbital_monitor_iv': 1.0,
            'docking_monitor': False, 'docking_monitor_cb': None, 'docking_monitor_iv': 1.0,
            'cs_monitor': False, 'cs_monitor_cb': None, 'cs_monitor_iv': 1.0, 'cs_monitor_read_combat': False,
            'collision_monitor': False, 'collision_monitor_cb': None, 'collision_monitor_iv': 1.0,
            'radar_monitor': False, 'radar_monitor_cb': None, 'radar_monitor_iv': 1.0,
            'onfoot_monitor': True, 'onfoot_monitor_cb': None, 'onfoot_monitor_iv': 0.0,
        }
        prov = _FakeProvider()
        ls = _PollLoopState()
        rdr = _FakeReader('concourse')
        prov._poll_cockpit_monitors(rdr, ls, cfg, True)
        self.assertEqual(rdr.phys_calls, 0)  # never builds PhysicsNavGrid in concourse

        rdr.zone = 'hangar'
        prov._onfoot_elevator_active = True
        prov._poll_cockpit_monitors(rdr, ls, cfg, True)
        self.assertEqual(rdr.phys_calls, 0)  # deferred while hangar elevator guide active

        prov._onfoot_elevator_active = False
        prov._poll_cockpit_monitors(rdr, ls, cfg, True)
        self.assertEqual(rdr.phys_calls, 1)  # attempts once after exiting elevator
        ls.last_onfoot_physics_poll -= 3.0
        prov._poll_cockpit_monitors(rdr, ls, cfg, True)
        self.assertEqual(rdr.phys_calls, 1)  # backed off inside same enclosed spot (< 6s)
        rdr.pos = (1.5, 0.0, 0.0)
        prov._poll_cockpit_monitors(rdr, ls, cfg, True)
        self.assertEqual(rdr.phys_calls, 2)  # retries immediately after moving >= 1m!

    def test_same_zone_vertical_indoor_elevator_triggers_exit_and_airlock_ignored(self) -> None:
        from elite_access.i18n import use_language

        for lang in ('ko', 'en'):
            with use_language(lang):
                now = [100.0]
                guide = ElevatorExitGuide(clock=lambda: now[0])
                lift_bot = OnFootTarget(
                    target_id='lift:v1', category='elevator', kind='concourse_turbolift', name='1',
                    world_pos=(0.0, 0.0, 3.0), distance_m=3.0, has_exact_3d=True,
                )
                lift_top = OnFootTarget(
                    target_id='lift:v1', category='elevator', kind='concourse_turbolift', name='1',
                    world_pos=(0.0, 9.0, 3.0), distance_m=3.0, has_exact_3d=True,
                )
                other = OnFootTarget(
                    target_id='term:1', category='terminal', kind='concourse_terminal', name='Terminal',
                    world_pos=(0.0, 9.0, -5.0), distance_m=8.0, has_exact_3d=True,
                )
                guide.update(
                    HumanoidStateSnapshot(on_foot=True, zone='station_interior', pose=_pose(pos=(0.0, 0.0, 0.0)), targets=(lift_bot,)),
                    menu_open=False, foreground=True, scanner_beacon_enabled=False, lang=lang,
                )
                # Pure vertical indoor elevator jump: 0.2m horizontal, 9.0m vertical
                now[0] += 1.0
                snap_up = HumanoidStateSnapshot(
                    on_foot=True, zone='station_interior', pose=_pose(pos=(0.2, 9.0, 0.0)), targets=(lift_top, other),
                )
                u_wait = guide.update(snap_up, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang=lang)
                self.assertFalse(u_wait.active)

                now[0] += 1.6
                u_act = guide.update(snap_up, menu_open=False, foreground=True, scanner_beacon_enabled=False, lang=lang)
                self.assertTrue(u_act.active)
                self.assertIn('출구' if lang == 'ko' else 'Exit', u_act.message)

                # Surface airlock transition (planet_exterior -> planet_interior) must NOT trigger elevator exit
                airlock_guide = ElevatorExitGuide(clock=lambda: now[0])
                airlock_guide.update(
                    HumanoidStateSnapshot(on_foot=True, zone='planet_exterior', pose=_pose(pos=(0.0, 0.0, 0.0))),
                    menu_open=False, foreground=True, scanner_beacon_enabled=False, lang=lang,
                )
                now[0] += 1.0
                u_airlock = airlock_guide.update(
                    HumanoidStateSnapshot(on_foot=True, zone='planet_interior', pose=_pose(pos=(0.0, 0.0, 3.0)), targets=(other,)),
                    menu_open=False, foreground=True, scanner_beacon_enabled=False, lang=lang,
                )
                self.assertFalse(u_airlock.active)
                self.assertEqual(u_airlock.message, '')


if __name__ == '__main__':
    unittest.main()
