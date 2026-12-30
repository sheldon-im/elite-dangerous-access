"""Bilingual (KO / EN) offline tests for PhysicsGridRouter, clearance probes, and PropNPC avoidance."""
from __future__ import annotations

import math
import unittest

from elite_access.i18n import use_language
from elite_access.onfoot_hangar_router import ObstacleDetourTracker
from elite_access.onfoot_obstacle_grid import choose_open_turn_sign, probe_local_clearance
from elite_access.onfoot_pathfinder import OnFootPathfinder, format_path_announcement_suffix
from elite_access.onfoot_physics_router import (
    PhysicsGridRouter,
    compute_physics_grid_guidance,
    find_physics_grid_path,
    is_physics_segment_safe,
    smooth_physics_grid_path,
)
from elite_access.onfoot_scanner import OnFootScanner
from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly, compute_poly_components
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame
from native.tests.test_physics_grid_reader import build_synthetic_hangar_grid


def _make_target(
    tid: str,
    cat: str,
    kind: str,
    name: str,
    world_pos: tuple[float, float, float],
    pose: OnFootPlayerPose,
) -> OnFootTarget:
    lxyz, dist, az, el = project_target_to_player_frame(
        world_pos, pose.world_pos, pose.right, pose.up, pose.forward,
    )
    return OnFootTarget(
        target_id=tid,
        category=cat,
        kind=kind,
        name=name,
        world_pos=world_pos,
        local_xyz=lxyz,
        distance_m=dist,
        azimuth_deg=az,
        elevation_deg=el,
        floor_delta_m=lxyz[1],
        has_exact_3d=True,
    )


class OnFootPhysicsRouterTests(unittest.TestCase):
    def test_hangar_stair_centerline_crate_and_ship_belly_routing_ko_en(self) -> None:
        # 1. High-belly ship (Type-8 style) in tilted Coriolis frame:
        #    Elevator deck (0, +2, -7) -> down stair center (x~-4) -> around floor crate -> under high belly -> (0, 0, 15)
        grid_high = build_synthetic_hangar_grid(high_belly=True, tilted=True)
        assert grid_high is not None
        pose_deck = OnFootPlayerPose(
            world_pos=grid_high.local_to_world((0.0, 2.0, -7.0)),
            right=grid_high.right_world,
            up=grid_high.up_world,
            forward=grid_high.forward_world,
        )
        ring_w = grid_high.local_to_world((0.0, 0.0, 15.0))
        ring_tgt = _make_target('ship:own', 'ship', 'ship_boarding', 'Ship Boarding', ring_w, pose_deck)

        g_high = compute_physics_grid_guidance(grid_high, pose_deck, ring_tgt)
        self.assertIsNotNone(g_high)
        assert g_high is not None
        self.assertEqual(g_high.route_mode, 'physics_grid')
        self.assertTrue(g_high.using_structured_route)
        self.assertTrue(g_high.is_detour)
        self.assertGreaterEqual(len(g_high.waypoints_world), 3)

        # Verify stair approach steers left toward stair center (x ~ -4, NOT straight off the railing!)
        wp0_l = grid_high.world_to_local(g_high.waypoints_world[0])
        self.assertLess(wp0_l[0], -2.2)

        # Standing at the top of the stairs (-4.0, 2.0, -4.5) must emit 'stairs_down' in both KO and EN
        pose_top = OnFootPlayerPose(
            world_pos=grid_high.local_to_world((-4.0, 2.0, -4.5)),
            right=grid_high.right_world,
            up=grid_high.up_world,
            forward=grid_high.forward_world,
        )
        ring_top = _make_target('ship:own', 'ship', 'ship_boarding', 'Ship Boarding', ring_w, pose_top)
        g_top = compute_physics_grid_guidance(grid_high, pose_top, ring_top)
        self.assertIsNotNone(g_top)
        assert g_top is not None
        self.assertEqual(g_top.segment_cue, 'stairs_down')

        snap_top = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=pose_top, targets=(ring_top,))
        for lang in ('ko', 'en'):
            with use_language(lang):
                suffix = format_path_announcement_suffix(g_top, lang=lang)
                self.assertIn('계단 아래로' if lang == 'ko' else 'down stairs', suffix)
                sc = OnFootScanner()
                sc.update_snapshot(snap_top)
                enabled, _t, msg = sc.toggle_beacon(guidance=g_top, lang=lang)
                self.assertTrue(enabled)
                self.assertIn('경로 비콘' if lang == 'ko' else 'Path beacon', msg)

        # 2. Low-belly ship (Sidewinder/Eagle style, 1.1m headroom):
        #    Must route AROUND the ship perimeter (|x| >= 4.8) to reach nose ring at (0, 0, 21.5)!
        grid_low = build_synthetic_hangar_grid(high_belly=False, tilted=False)
        assert grid_low is not None
        pose_floor = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 2.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        nose_ring = _make_target('ship:own', 'ship', 'ship_boarding', 'Ship Boarding', (0.0, 0.0, 21.5), pose_floor)
        g_low = compute_physics_grid_guidance(grid_low, pose_floor, nose_ring)
        self.assertIsNotNone(g_low)
        assert g_low is not None
        self.assertEqual(g_low.route_mode, 'physics_grid')
        # At least one waypoint must swing laterally outside the x=[-4.5..+4.5] low-belly ship hull!
        self.assertTrue(any(abs(w[0]) >= 4.8 for w in g_low.waypoints_world))

    def test_clearance_preserving_string_pull_never_cuts_crate_or_railing(self) -> None:
        grid = build_synthetic_hangar_grid(high_belly=True, tilted=False)
        assert grid is not None
        chain = find_physics_grid_path(grid, (0.0, 2.0, -7.0), (0.0, 0.0, 15.0))
        self.assertIsNotNone(chain)
        assert chain is not None
        smoothed = smooth_physics_grid_path(grid, chain)
        self.assertGreaterEqual(len(smoothed), 3)
        self.assertLess(len(smoothed), len(chain))
        for i in range(len(smoothed) - 1):
            self.assertTrue(
                is_physics_segment_safe(grid, smoothed[i], smoothed[i + 1], min_clearance_m=0.0),
                f'Smoothed segment {smoothed[i]} -> {smoothed[i + 1]} cut through blocked geometry!',
            )

    def test_probe_physics_grid_clearance_respects_crate_railing_and_stair_slope(self) -> None:
        grid = build_synthetic_hangar_grid(high_belly=True, tilted=False)
        assert grid is not None

        # 1. Facing directly into floor crate (x in [-5..-3], z in [5..7]) from (-4.0, 0.0, 4.1) -> fwd < 1.35m!
        pose_crate = OnFootPlayerPose(
            world_pos=(-4.0, 0.0, 4.1), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        fwd_m, left_m, right_m = probe_local_clearance(pose_crate, navmesh=None, physics_grid=grid)
        self.assertIsNotNone(fwd_m)
        self.assertIsNotNone(left_m)
        self.assertIsNotNone(right_m)
        assert fwd_m is not None and left_m is not None and right_m is not None
        self.assertLess(fwd_m, 1.35)
        self.assertGreater(right_m, 2.0)

        # 2. Facing straight down the staircase centerline (-4.0, 2.0, -4.0) toward +Z -> stairs are OPEN, NOT a wall!
        pose_stairs = OnFootPlayerPose(
            world_pos=(-4.0, 2.0, -4.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        sfwd, sleft, sright = probe_local_clearance(pose_stairs, navmesh=None, physics_grid=grid, max_dist_m=3.5)
        self.assertIsNotNone(sfwd)
        assert sfwd is not None and sleft is not None and sright is not None
        self.assertGreaterEqual(sfwd, 3.0)
        # Handrails at x=-6 and x=-2 sit ~2m on each side
        self.assertLess(sleft, 2.5)
        self.assertLess(sright, 2.5)

    def test_concourse_prop_npc_dynamic_obstacle_avoidance_and_goal_guard(self) -> None:
        # Wide Concourse hall: x in [-4..4], z in [0..14], y=0
        verts = ((-4.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 14.0), (-4.0, 0.0, 14.0))
        poly = NavMeshPoly(
            poly_key=(0, 0),
            verts=verts,
            centroid=(0.0, 0.0, 7.0),
            bmin=(-4.0, 0.0, 0.0),
            bmax=(4.0, 0.0, 14.0),
            neighbors=(),
        )
        pmap = {(0, 0): poly}
        graph = NavMeshGraph(
            cache_key=(1, ((0, 1, 1),)),
            origin_world=(0.0, 0.0, 0.0),
            right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0),
            forward_world=(0.0, 0.0, 1.0),
            polys=pmap,
            poly_component=compute_poly_components(pmap),
            local_bmin=(-4.0, 0.0, 0.0),
            local_bmax=(4.0, 0.0, 14.0),
            tile_count=1,
            poly_count=1,
            vert_count=4,
        )

        pose = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 1.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        # PropNPC stands dead-center 1.6m ahead at (0.0, 0.0, 2.6), radius 0.45m!
        prop_npc = ((0.0, 0.0, 2.6, 0.45),)

        # 1. Clearance probe flags forward blockage BEFORE colliding with PropNPC!
        fwd_m, left_m, right_m = probe_local_clearance(
            pose, navmesh=graph, dynamic_obstacles=prop_npc, goal_world=(0.0, 0.0, 12.0),
        )
        self.assertIsNotNone(fwd_m)
        assert fwd_m is not None
        self.assertLess(fwd_m, 1.35)
        self.assertGreater(left_m or 0.0, 2.5)
        self.assertGreater(right_m or 0.0, 2.5)
        self.assertIn(choose_open_turn_sign(5.0, left_m, right_m, forward_blocked=True), (-1, 1))

        # 2. Goal-proximity guard: if our tracked target IS that PropNPC at (0.0, 0.0, 2.6), do NOT block or detour!
        fwd_goal, _, _ = probe_local_clearance(
            pose, navmesh=graph, dynamic_obstacles=prop_npc, goal_world=(0.0, 0.0, 2.6),
        )
        self.assertIsNotNone(fwd_goal)
        assert fwd_goal is not None
        self.assertGreater(fwd_goal, 2.5)

        # 3. ObstacleDetourTracker NEVER overrides active NavMesh with blind 2D A*;
        #    instead routes around PropNPC inside NavMesh (route_mode='navmesh', using_navmesh=True)
        far_tgt = _make_target('term:1', 'terminal', 'concourse_terminal', 'Terminal', (0.0, 0.0, 12.0), pose)
        base_g = OnFootPathfinder().compute_guidance(graph, pose, far_tgt)
        dt = ObstacleDetourTracker()
        det_g = dt.apply_to_guidance(base_g, pose, far_tgt, zone='concourse', navmesh=graph, dynamic_obstacles=prop_npc)
        self.assertIsNotNone(det_g)
        assert det_g is not None
        self.assertTrue(det_g.using_navmesh)
        self.assertEqual(det_g.route_mode, 'navmesh')
        self.assertGreater(abs(det_g.next_waypoint_azimuth_deg), 15.0)

        # 4. Walking directly to the NPC at (0, 0, 2.6) keeps straight NavMesh guidance (no detour!)
        npc_tgt = _make_target('npc:1', 'npc', 'mission_npc', 'NPC', (0.0, 0.0, 2.6), pose)
        npc_base = OnFootPathfinder().compute_guidance(graph, pose, npc_tgt)
        npc_out = dt.apply_to_guidance(npc_base, pose, npc_tgt, zone='concourse', navmesh=graph, dynamic_obstacles=prop_npc)
        self.assertIs(npc_out, npc_base)

    def test_physics_grid_router_cache_hit_and_reset(self) -> None:
        grid = build_synthetic_hangar_grid(high_belly=True, tilted=False)
        assert grid is not None
        router = PhysicsGridRouter()
        pose1 = OnFootPlayerPose(
            world_pos=(0.0, 2.0, -7.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        tgt = _make_target('ship:own', 'ship', 'ship_boarding', 'Ship Boarding', (0.0, 0.0, 15.0), pose1)
        g1 = router.compute_guidance(grid, pose1, tgt)
        self.assertIsNotNone(g1)
        cached_pts = list(router._cached_pts_local)
        self.assertGreaterEqual(len(cached_pts), 3)

        # Small rotation in place reuses exact cached corridor
        pose2 = OnFootPlayerPose(
            world_pos=(0.0, 2.0, -7.0),
            right=(math.cos(0.4), 0.0, -math.sin(0.4)),
            up=(0.0, 1.0, 0.0),
            forward=(math.sin(0.4), 0.0, math.cos(0.4)),
        )
        g2 = router.compute_guidance(grid, pose2, tgt)
        self.assertIsNotNone(g2)
        self.assertEqual(router._cached_pts_local, cached_pts)

        router.reset()
        self.assertEqual(router._cached_pts_local, [])

    def test_physics_grid_router_trims_passed_waypoints_never_flips_stair_cue_backward(self) -> None:
        grid = build_synthetic_hangar_grid(high_belly=True, tilted=False)
        assert grid is not None
        # Walk UP along the actual computed cell chain from hangar floor (z=15, y=0) -> elevator platform (z=-7, y=2)
        goal_up = (0.0, 2.0, -7.0)
        chain_up = find_physics_grid_path(grid, grid.world_to_local((0.0, 0.0, 15.0)), grid.world_to_local(goal_up))
        assert chain_up is not None and len(chain_up) > 5
        router = PhysicsGridRouter()
        prev_inter = None
        for cell in chain_up:
            pos = grid.local_to_world(grid.cell_center_local(cell))
            pose = OnFootPlayerPose(
                world_pos=pos, right=(-1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, -1.0),
            )
            tgt = _make_target('lift:1', 'elevator', 'hangar_turbolift', '1', goal_up, pose)
            g = router.compute_guidance(grid, pose, tgt)
            self.assertIsNotNone(g)
            assert g is not None
            self.assertNotEqual(g.segment_cue, 'stairs_down')
            if prev_inter is not None:
                self.assertLessEqual(g.intermediate_waypoint_count, prev_inter)
            prev_inter = g.intermediate_waypoint_count
        self.assertEqual(prev_inter, 0)

        # Walk DOWN along the actual computed cell chain from elevator platform (z=-7, y=2) -> hangar floor (z=15, y=0)
        router.reset()
        goal_down = (0.0, 0.0, 15.0)
        chain_down = find_physics_grid_path(grid, grid.world_to_local((0.0, 2.0, -7.0)), grid.world_to_local(goal_down))
        assert chain_down is not None and len(chain_down) > 5
        prev_inter = None
        for cell in chain_down:
            pos = grid.local_to_world(grid.cell_center_local(cell))
            pose = OnFootPlayerPose(
                world_pos=pos, right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
            )
            tgt = _make_target('ship:own', 'ship', 'ship_boarding', 'Ship', goal_down, pose)
            g = router.compute_guidance(grid, pose, tgt)
            self.assertIsNotNone(g)
            assert g is not None
            self.assertNotEqual(g.segment_cue, 'stairs_up')
            if prev_inter is not None:
                self.assertLessEqual(g.intermediate_waypoint_count, prev_inter)
            prev_inter = g.intermediate_waypoint_count
        self.assertEqual(prev_inter, 0)


if __name__ == '__main__':
    unittest.main()
