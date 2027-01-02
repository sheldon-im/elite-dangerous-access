"""Offline unit tests for 2D ballistic visibility wedge, Chebyshev Center, walk-hold, and half-space advance."""
from __future__ import annotations

import math
import unittest

from elite_access.onfoot_guidance import get_navmesh_wall_index
from elite_access.onfoot_pathfinder import OnFootPathfinder
from elite_access.onfoot_wedge import (
    WalkHoldWedgeState,
    compute_visibility_wedge_navmesh,
    compute_visibility_wedge_polyline,
    should_advance_waypoint_halfspace,
)
from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly
from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget


def _rect_poly(poly_id: int, x0: float, x1: float, z0: float, z1: float, y: float = 0.0, neighbors=()) -> NavMeshPoly:
    verts = ((x0, y, z0), (x1, y, z0), (x1, y, z1), (x0, y, z1))
    cx, cz = 0.5 * (x0 + x1), 0.5 * (z0 + z1)
    return NavMeshPoly(
        poly_key=(0, poly_id),
        verts=verts,
        bmin=(x0, y - 0.1, z0),
        bmax=(x1, y + 0.1, z1),
        centroid=(cx, y, cz),
        neighbors=tuple(neighbors),
    )


def _make_corridor_graph(*, length_m: float = 34.0, half_w_m: float = 2.0) -> NavMeshGraph:
    # Single clean straight corridor [x=-half_w..+half_w, z=-2..length_m]
    p0 = _rect_poly(1, -half_w_m, half_w_m, -2.0, length_m)
    return NavMeshGraph(
        cache_key=(1, ((0, 0, 1),)),
        origin_world=(0.0, 0.0, 0.0),
        right_world=(1.0, 0.0, 0.0),
        up_world=(0.0, 1.0, 0.0),
        forward_world=(0.0, 0.0, 1.0),
        polys={(0, 1): p0},
        poly_component={(0, 1): 0},
        local_bmin=(-half_w_m, -0.5, -2.0),
        local_bmax=(half_w_m, 0.5, length_m),
        tile_count=1,
        poly_count=1,
        vert_count=4,
    )


def _make_l_corridor_graph() -> NavMeshGraph:
    # North corridor [-2..2, 0..10] connected at z=10 to East corridor [-2..12, 10..14]
    portal_n = (-2.0, 0.0, 10.0), (2.0, 0.0, 10.0)
    p0 = _rect_poly(1, -2.0, 2.0, 0.0, 10.0, neighbors=(((0, 2), portal_n[0], portal_n[1]),))
    p1 = _rect_poly(2, -2.0, 12.0, 10.0, 14.0, neighbors=(((0, 1), portal_n[0], portal_n[1]),))
    return NavMeshGraph(
        cache_key=(2, ((0, 0, 2),)),
        origin_world=(0.0, 0.0, 0.0),
        right_world=(1.0, 0.0, 0.0),
        up_world=(0.0, 1.0, 0.0),
        forward_world=(0.0, 0.0, 1.0),
        polys={(0, 1): p0, (0, 2): p1},
        poly_component={(0, 1): 0, (0, 2): 0},
        local_bmin=(-2.0, -0.5, 0.0),
        local_bmax=(12.0, 0.5, 14.0),
        tile_count=1,
        poly_count=2,
        vert_count=8,
    )


def _pose(x: float = 0.0, z: float = 0.0, yaw_deg: float = 0.0, y: float = 0.0) -> OnFootPlayerPose:
    rad = math.radians(yaw_deg)
    fwd = (math.sin(rad), 0.0, math.cos(rad))
    right = (math.cos(rad), 0.0, -math.sin(rad))
    return OnFootPlayerPose(world_pos=(x, y, z), right=right, up=(0.0, 1.0, 0.0), forward=fwd)


class OnFootWedgeTests(unittest.TestCase):
    def test_visibility_wedge_navmesh_centers_in_corridor_and_subtracts_propnpc(self) -> None:
        graph = _make_corridor_graph(length_m=34.0, half_w_m=2.0)
        wall_idx = get_navmesh_wall_index(graph)
        # Stand slightly off-center (x=-0.7) facing straight down corridor
        pose = _pose(x=-0.7, z=0.0, yaw_deg=0.0)
        rem = [(0.0, 0.0, 10.0), (0.0, 0.0, 20.0), (0.0, 0.0, 30.0)]
        res = compute_visibility_wedge_navmesh(
            graph, wall_idx, (-0.7, 0.0, 0.0), (-0.7, 0.0, 0.0), pose, rem, comp_id=0,
        )
        # Furthest visible same-floor waypoint is wp[2] at z=30
        self.assertEqual(res.target_wp_idx, 2)
        # Chebyshev Center pushes aim_world.x back toward corridor center (x > -0.4)
        self.assertGreater(res.aim_world[0], -0.4)
        # At 30m in a 4m corridor with 0.52m safety radius and 1.5 deg ray step, safe half-width is >= 1.5 deg
        self.assertGreaterEqual(res.wedge_half_width_deg, 1.5)

        # PropNPC standing on the left lane shifts wedge aim further right
        res_npc = compute_visibility_wedge_navmesh(
            graph, wall_idx, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), _pose(0.0, 0.0, 0.0), rem,
            comp_id=0, extra_obs_local=((-0.6, 0.0, 8.0, 0.75),),
        )
        self.assertGreater(res_npc.aim_world[0], 0.0)

    def test_visibility_wedge_navmesh_stair_fallback_tight_wedge(self) -> None:
        graph = _make_corridor_graph()
        wall_idx = get_navmesh_wall_index(graph)
        pose = _pose(0.0, 0.0, 0.0)
        res = compute_visibility_wedge_navmesh(
            graph, wall_idx, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), pose,
            [(0.0, 2.0, 5.0), (0.0, 4.0, 10.0)], comp_id=0,
        )
        self.assertEqual(res.target_wp_idx, 0)
        self.assertEqual(res.wedge_half_width_deg, 2.0)

    def test_visibility_wedge_polyline_with_and_without_segment_check(self) -> None:
        pose = _pose(0.0, 0.0, 0.0)
        wps = ((0.0, 0.0, 6.0), (0.0, 0.0, 14.0), (8.0, 0.0, 14.0))
        res_est = compute_visibility_wedge_polyline(pose.world_pos, pose, wps, lateral_clear_m=2.0)
        self.assertAlmostEqual(res_est.aim_world[2], 6.0, places=3)
        self.assertGreaterEqual(res_est.wedge_half_width_deg, 2.0)

        def _seg_ok(_a, b) -> bool:
            return abs(b[0]) <= 2.2 and b[2] <= 15.0

        res_vis = compute_visibility_wedge_polyline(pose.world_pos, pose, wps, segment_ok_fn=_seg_ok)
        self.assertEqual(res_vis.target_wp_idx, 1)
        self.assertGreater(res_vis.wedge_half_width_deg, 5.0)
        self.assertAlmostEqual(res_vis.aim_az_deg, 0.0, delta=2.0)

    def test_halfspace_waypoint_advance_eliminates_missed_bubble_snapback(self) -> None:
        prev_pt = (0.0, 0.0, 0.0)
        cand = (0.0, 0.0, 10.0)
        nxt = (5.0, 0.0, 10.0)
        # Player walked past z=10 at lateral offset x=2.60m (outside 1.45m radial bubble!)
        player_past = (2.60, 0.0, 9.7)
        self.assertTrue(
            should_advance_waypoint_halfspace(
                player_past, prev_pt, cand, nxt, is_stair=False, segment_ok_fn=lambda _a, _b: True,
            ),
        )
        # Same offset must NOT advance if LOS to next waypoint is blocked
        self.assertFalse(
            should_advance_waypoint_halfspace(
                player_past, prev_pt, cand, nxt, is_stair=False, segment_ok_fn=lambda _a, _b: False,
            ),
        )
        # If player is far behind z=8.0, must NOT advance
        self.assertFalse(
            should_advance_waypoint_halfspace(
                (0.0, 0.0, 8.0), prev_pt, cand, nxt, is_stair=False, segment_ok_fn=lambda _a, _b: True,
            ),
        )
        # Stairs remain strictly monotonic (no premature flat half-space jump)
        self.assertFalse(
            should_advance_waypoint_halfspace(
                (1.75, 0.0, 9.7), prev_pt, (0.0, 1.0, 10.0), (0.0, 2.0, 15.0),
                is_stair=True, segment_ok_fn=lambda _a, _b: True,
            ),
        )

    def test_walk_hold_hysteresis_and_reset(self) -> None:
        wh = WalkHoldWedgeState()
        # Outside acquire -> unlocked
        self.assertEqual(
            wh.update(target_id='t1', az_deg=3.0, acquire_deg=2.0, wedge_min_az_deg=-6.0, wedge_max_az_deg=12.0, wedge_half_width_deg=9.0),
            (False, False),
        )
        # Enters <= acquire -> locked + just_acquired=True
        self.assertEqual(
            wh.update(target_id='t1', az_deg=1.5, acquire_deg=2.0, wedge_min_az_deg=-7.5, wedge_max_az_deg=10.5, wedge_half_width_deg=9.0),
            (True, True),
        )
        # Minor walk drift up to 5.0 deg stays locked inside buffered wedge!
        self.assertEqual(
            wh.update(target_id='t1', az_deg=5.0, acquire_deg=2.0, wedge_min_az_deg=-4.0, wedge_max_az_deg=14.0, wedge_half_width_deg=9.0),
            (True, False),
        )
        # Exceeds buffered wedge / hold limit -> unlocks
        self.assertEqual(
            wh.update(target_id='t1', az_deg=10.5, acquire_deg=2.0, wedge_min_az_deg=1.5, wedge_max_az_deg=19.5, wedge_half_width_deg=9.0),
            (False, False),
        )
        # Target change and forward_blocked immediately unlock
        wh.update(target_id='t1', az_deg=0.5, acquire_deg=2.0, wedge_half_width_deg=8.0)
        self.assertEqual(wh.update(target_id='t1', az_deg=0.5, acquire_deg=2.0, forward_blocked=True), (False, False))
        # Target change resets prior lock and re-evaluates fresh against t2 (az=0.5 <= 2.0 locks fresh!)
        wh.update(target_id='t1', az_deg=0.5, acquire_deg=2.0, wedge_half_width_deg=8.0)
        self.assertEqual(wh.update(target_id='t2', az_deg=0.5, acquire_deg=2.0, wedge_half_width_deg=8.0), (True, True))

    def test_30m_corridor_walk_needs_at_most_two_steers_with_zero_collisions(self) -> None:
        graph = _make_corridor_graph(length_m=34.0, half_w_m=2.0)
        pf = OnFootPathfinder()
        wh = WalkHoldWedgeState()
        x, z, yaw = -0.5, 1.0, 2.0
        steers = 0
        collisions = 0
        goal_w = (0.0, 0.0, 31.0)
        for _step in range(180):
            if math.hypot(goal_w[0] - x, goal_w[2] - z) <= 1.2:
                break
            pose = _pose(x=x, z=z, yaw_deg=yaw)
            dx, dz = goal_w[0] - x, goal_w[2] - z
            d_az = ((math.degrees(math.atan2(dx, dz)) - yaw + 180.0) % 360.0) - 180.0
            tgt = OnFootTarget(
                target_id='goal:end', category='terminal', kind='concourse_terminal', name='End',
                world_pos=goal_w, local_xyz=(0.0, 0.0, math.hypot(dx, dz)), distance_m=math.hypot(dx, dz),
                azimuth_deg=d_az, has_exact_3d=True,
            )
            g = pf.compute_guidance(graph, pose, tgt)
            self.assertIsNotNone(g)
            assert g is not None
            locked, _just = wh.update(
                target_id=tgt.target_id, az_deg=g.next_waypoint_azimuth_deg, acquire_deg=1.8,
                wedge_min_az_deg=g.wedge_min_az_deg, wedge_max_az_deg=g.wedge_max_az_deg,
                wedge_half_width_deg=g.wedge_half_width_deg,
            )
            if not locked:
                yaw += g.next_waypoint_azimuth_deg
                steers += 1
            x += math.sin(math.radians(yaw)) * 0.25
            z += math.cos(math.radians(yaw)) * 0.25
            if abs(x) >= 1.95:
                collisions += 1
        self.assertEqual(collisions, 0)
        self.assertLessEqual(steers, 2)

    def test_near_horizon_resweep_recovers_wedge_for_wall_mounted_final_target(self) -> None:
        # Target sits directly on the far end wall (z=14.0), so any +-1.5 deg ray at full 14m clips the wall.
        graph = _make_corridor_graph(length_m=14.0, half_w_m=2.0)
        wall_idx = get_navmesh_wall_index(graph)
        pose = _pose(x=0.0, z=0.0, yaw_deg=0.0)
        res = compute_visibility_wedge_navmesh(
            graph, wall_idx, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), pose, [(0.0, 0.0, 14.0)], comp_id=0,
        )
        # Aim stays dead-on the final target while near-horizon resweep restores a wide Walk-Hold wedge
        self.assertAlmostEqual(res.aim_world[0], 0.0, places=3)
        self.assertAlmostEqual(res.aim_world[2], 14.0, places=3)
        self.assertGreaterEqual(res.wedge_half_width_deg, 6.0)

        # Same recovery in compute_visibility_wedge_polyline when segment_ok clips near far end wall
        def _box_ok(_a, b) -> bool:
            return abs(b[0]) <= 1.8 and b[2] <= 14.01

        res_poly = compute_visibility_wedge_polyline(
            pose.world_pos, pose, ((0.0, 0.0, 14.0),), segment_ok_fn=_box_ok,
        )
        self.assertAlmostEqual(res_poly.aim_world[0], 0.0, places=3)
        self.assertGreaterEqual(res_poly.wedge_half_width_deg, 6.0)

    def test_upcoming_corner_info_and_approach_slowdown_cues(self) -> None:
        from elite_access.onfoot_guidance import PathGuidance
        from elite_access.onfoot_nav_solution import evaluate_approach_slowdown_cue
        from elite_access.onfoot_wedge import compute_upcoming_corner_info

        pose = _pose(x=0.0, z=0.0, yaw_deg=0.0)
        info_r = compute_upcoming_corner_info(pose, ((0.0, 0.0, 2.5), (5.0, 0.0, 2.5)))
        self.assertIsNotNone(info_r)
        assert info_r is not None
        self.assertAlmostEqual(info_r[0], 2.5, places=2)
        self.assertAlmostEqual(info_r[2], 90.0, places=1)

        info_l = compute_upcoming_corner_info(pose, ((0.0, 0.0, 2.5), (-5.0, 0.0, 2.5)))
        assert info_l is not None
        self.assertAlmostEqual(info_l[2], -90.0, places=1)

        info_s = compute_upcoming_corner_info(pose, ((0.0, 0.0, 2.5), (0.0, 0.0, 8.0)))
        assert info_s is not None
        self.assertAlmostEqual(info_s[2], 0.0, places=1)

        class _State:
            pass

        class _Beacon:
            def __init__(self) -> None:
                self.slow = 0

            def play_slowdown_cue(self) -> None:
                self.slow += 1

        st = _State()
        bk = _Beacon()
        tgt = OnFootTarget(
            target_id='t:corner', category='vendor', kind='inter_astra', name='V',
            world_pos=(5.0, 0.0, 2.5), distance_m=5.5, azimuth_deg=60.0, has_exact_3d=True,
        )
        g_corner = PathGuidance(
            using_navmesh=True, steer_target=tgt,
            waypoints_world=((0.0, 0.0, 2.5), (5.0, 0.0, 2.5)),
            total_path_distance_m=7.5, next_waypoint_distance_m=2.5, next_waypoint_azimuth_deg=0.0,
            intermediate_waypoint_count=1, segment_cue='turn_right', is_detour=True, route_mode='navmesh',
        )
        # Stationary -> silent
        p_still = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0), speed_m_s=0.0)
        self.assertEqual(evaluate_approach_slowdown_cue(st, p_still, tgt, g_corner, beacon=bk, now=10.0, lang='ko'), '')
        # Walking at 2.8 m/s -> fires right corner warning once & dedupes per vertex
        p_walk = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0), speed_m_s=2.8)
        msg_ko = evaluate_approach_slowdown_cue(st, p_walk, tgt, g_corner, beacon=bk, now=10.5, lang='ko')
        self.assertIn('오른쪽 코너', msg_ko)
        self.assertEqual(bk.slow, 1)
        self.assertEqual(evaluate_approach_slowdown_cue(st, p_walk, tgt, g_corner, beacon=bk, now=11.0, lang='ko'), '')

        # Destination approach: armed while far, fires once in English when closing at 3.5 m/s
        st2 = _State()
        bk2 = _Beacon()
        p_sprint = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0), speed_m_s=3.5)
        tgt_far = OnFootTarget(target_id='v:1', category='vendor', kind='inter_astra', name='V', world_pos=(0.0, 0.0, 9.0), distance_m=9.0, azimuth_deg=0.0, has_exact_3d=True)
        tgt_near = OnFootTarget(target_id='v:1', category='vendor', kind='inter_astra', name='V', world_pos=(0.0, 0.0, 3.8), distance_m=3.8, azimuth_deg=0.0, has_exact_3d=True)
        self.assertEqual(evaluate_approach_slowdown_cue(st2, p_sprint, tgt_far, None, beacon=bk2, now=20.0, lang='en'), '')
        msg_en = evaluate_approach_slowdown_cue(st2, p_sprint, tgt_near, None, beacon=bk2, now=21.5, lang='en')
        self.assertEqual(msg_en, 'Approaching target, slow down.')
        self.assertEqual(bk2.slow, 1)
        self.assertEqual(evaluate_approach_slowdown_cue(st2, p_sprint, tgt_near, None, beacon=bk2, now=22.0, lang='en'), '')

    def test_asymmetric_open_room_wedge_stays_on_target_and_sprint_corner_alert_leads(self) -> None:
        from elite_access.onfoot_guidance import PathGuidance
        from elite_access.onfoot_nav_solution import evaluate_approach_slowdown_cue

        # Asymmetric open hangar/lobby: left side blocked at 0 deg, right side open to +34.5 deg
        pose = _pose(x=0.0, z=0.0, yaw_deg=0.0)
        for dist_m in (10.0, 26.0):
            wps = ((0.0, 0.0, dist_m), (20.0, 0.0, dist_m))

            def _open_right(_a, b) -> bool:
                return b[0] >= -0.05 and b[0] <= 18.0

            res = compute_visibility_wedge_polyline(pose.world_pos, pose, wps, segment_ok_fn=_open_right)
            self.assertLessEqual(abs(res.aim_az_deg), 3.0)
            self.assertGreaterEqual(res.wedge_half_width_deg, 15.0)

        # 4.0 m/s sprint pre-corner slowdown fires at 6.5 m (earlier than old 4.2 m cap) and re-arms on turn-away
        class _State:
            pass

        st = _State()
        p_sprint = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0), speed_m_s=4.0)
        tgt = OnFootTarget(target_id='t:c', category='vendor', kind='inter_astra', name='V', world_pos=(6.0, 0.0, 6.5), distance_m=8.8, azimuth_deg=42.0, has_exact_3d=True)
        g_far_corner = PathGuidance(
            using_navmesh=True, steer_target=tgt,
            waypoints_world=((0.0, 0.0, 6.5), (6.0, 0.0, 6.5)),
            total_path_distance_m=12.5, next_waypoint_distance_m=6.5, next_waypoint_azimuth_deg=0.0,
            intermediate_waypoint_count=1, segment_cue='turn_right', is_detour=True, route_mode='navmesh',
        )
        msg_ko = evaluate_approach_slowdown_cue(st, p_sprint, tgt, g_far_corner, now=10.0, lang='ko')
        self.assertEqual(msg_ko, '오른쪽 코너, 천천히.')
        # Turning away resets corner key so recovery approach fires again after cooldown
        p_away = _pose(x=0.0, z=0.0, yaw_deg=120.0)
        p_away_s = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=p_away.right, up=p_away.up, forward=p_away.forward, speed_m_s=4.0)
        self.assertEqual(evaluate_approach_slowdown_cue(st, p_away_s, tgt, g_far_corner, now=11.0, lang='ko'), '')
        msg_en = evaluate_approach_slowdown_cue(st, p_sprint, tgt, g_far_corner, now=13.0, lang='en')
        self.assertEqual(msg_en, 'Right corner, slow down.')

    def test_elevator_terminal_wall_exemption_and_tilted_probe_normalization(self) -> None:
        from elite_access.onfoot_nav_solution import ForwardBlockSchmitt, compute_lead_guide_hints_with_clearance
        from elite_access.onfoot_obstacle_grid import probe_local_clearance

        graph = _make_corridor_graph(length_m=10.0, half_w_m=2.0)
        elev_tgt = OnFootTarget(
            target_id='elev:2', category='elevator', kind='concourse_turbolift', name='Lift 2',
            world_pos=(0.0, 0.0, 10.0), distance_m=2.4, azimuth_deg=5.0, has_exact_3d=True,
        )
        term_tgt = OnFootTarget(
            target_id='term:1', category='terminal', kind='concourse_terminal', name='Terminal',
            world_pos=(0.0, 0.0, 10.0), distance_m=2.6, azimuth_deg=-8.0, has_exact_3d=True,
        )
        pose_near_wall = _pose(x=0.0, z=7.6, yaw_deg=0.0)
        from native.hubs.humanoid_state.views import HumanoidStateSnapshot

        blk_e, _s, _l, _r = compute_lead_guide_hints_with_clearance(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose_near_wall),
            navmesh=graph, steer_target=elev_tgt, intermediate_waypoint_count=0, schmitt=ForwardBlockSchmitt(),
        )
        self.assertFalse(blk_e)
        blk_t, _s2, _l2, _r2 = compute_lead_guide_hints_with_clearance(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose_near_wall),
            navmesh=graph, steer_target=term_tgt, intermediate_waypoint_count=0, schmitt=ForwardBlockSchmitt(),
        )
        self.assertFalse(blk_t)
        # Dynamic PropNPC in front MUST still block!
        blk_npc, _s3, _l3, _r3 = compute_lead_guide_hints_with_clearance(
            HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose_near_wall, dynamic_obstacles=((0.0, 0.0, 8.3, 0.45),)),
            navmesh=graph, steer_target=elev_tgt, intermediate_waypoint_count=0, schmitt=ForwardBlockSchmitt(),
        )
        self.assertTrue(blk_npc)

        # Tilted -15 deg gaze pitch must keep forward probe full horizontal length
        pitch_r = math.radians(-15.0)
        pose_tilted = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0),
            forward=(0.0, math.sin(pitch_r), math.cos(pitch_r)),
        )
        fwd_m, _lm, _rm = probe_local_clearance(pose_tilted, navmesh=graph, max_dist_m=3.5)
        self.assertIsNotNone(fwd_m)
        assert fwd_m is not None
        self.assertGreaterEqual(fwd_m, 3.0)

    def test_empty_waypoints_safe_fallback_and_acquire_float_tolerance_ko_en(self) -> None:
        from elite_access.i18n import use_language

        graph = _make_corridor_graph()
        wall_idx = get_navmesh_wall_index(graph)
        pose = _pose(0.0, 0.0, 0.0)
        for lang in ('ko', 'en'):
            with use_language(lang):
                self.assertIsNone(
                    compute_visibility_wedge_navmesh(graph, wall_idx, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), pose, []),
                )
                self.assertIsNone(
                    compute_visibility_wedge_polyline(pose.world_pos, pose, ()),
                )

                wh = WalkHoldWedgeState()
                self.assertEqual(
                    wh.update(target_id='t1', az_deg=2.8, acquire_deg=2.8, wedge_half_width_deg=6.0),
                    (True, True),
                )
                wh2 = WalkHoldWedgeState()
                self.assertEqual(
                    wh2.update(target_id='t2', az_deg=362.8, acquire_deg=2.8, wedge_half_width_deg=6.0),
                    (True, True),
                )


if __name__ == '__main__':
    unittest.main()
