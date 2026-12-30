"""Offline regression tests for elevator exit guide, Concourse stair barycentric height, and turn responsiveness."""
from __future__ import annotations

import unittest

from elite_access.onfoot_align_assist import DAMPER_HOLD_MAX_GAP_S, OnFootAlignAssist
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
        #    Exit announcement MUST fire ONCE (never duplicate when Flags2 catches up 1s later!).
        now[0] += 8.0
        p_arr = _pose(pos=(0.0, -5.5, -15.0), fwd=(0.0, 0.0, -1.0), right=(-1.0, 0.0, 0.0))
        snap_pre_zone = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=p_arr, targets=(
            OnFootTarget(target_id='lift:c1', category='elevator', kind='concourse_turbolift', name='1', world_pos=(0.0, -5.5, -16.0), distance_m=1.0, has_exact_3d=True),
        ))
        u1 = guide.update(
            snap_pre_zone, menu_open=False, foreground=True, scanner_beacon_enabled=False, navmesh=nav, lang='ko',
        )
        self.assertTrue(u1.active)
        self.assertIsNotNone(u1.target)
        self.assertEqual(u1.target.kind, 'elevator_exit')
        # Exit lies straight behind (+Z), ~180 deg from back-facing arrival pose!
        self.assertGreater(abs(u1.target.azimuth_deg), 165.0)
        self.assertIn('출구', u1.message)
        self.assertIn('비콘', u1.message)

        # 1s later Status.json switches zone -> 'concourse': stays active with NO duplicate speech!
        now[0] += 1.0
        snap_c = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=p_arr)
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

        # Turn damper gap cap stays <= 85ms even under high measured yaw dps
        self.assertLessEqual(DAMPER_HOLD_MAX_GAP_S, 0.085)


if __name__ == '__main__':
    unittest.main()
