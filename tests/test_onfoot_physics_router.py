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

    def test_large_hangar_weighted_astar_and_negative_cache(self) -> None:
        from unittest import mock

        from native.hubs.humanoid_state.physics_grid_model import PhysicsNavGrid

        # Large ~100m x 40m grid at 0.5m resolution (200 x 80) with a wide center obstacle
        # and a wall-adjacent goal alcove to verify weighted A* finds a route fast.
        cell_m = 0.5
        cells: dict[tuple[int, int, int], float] = {}
        col_layers: dict[tuple[int, int], tuple[int, ...]] = {}
        clearance: dict[tuple[int, int, int], float] = {}
        for ix in range(0, 200):
            for iz in range(0, 80):
                # Wide center obstacle spanning x=[20..70]m, z=[10..30]m -> cells [40..140] x [20..60]
                if 40 <= ix <= 140 and 20 <= iz <= 60:
                    continue
                # Wall-adjacent alcove at goal (ix in 194..199, iz in 38..42)
                k = (ix, iz, 0)
                cells[k] = 0.0
                col_layers[(ix, iz)] = (0,)
                # Approximate distance to boundary wall/obstacle
                wall_d = min(ix, 199 - ix, iz, 79 - iz) * cell_m
                clearance[k] = min(3.0, wall_d)
        grid = PhysicsNavGrid(
            cache_key=('large_hangar_test',),
            origin_world=(0.0, 0.0, 0.0),
            right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0),
            forward_world=(0.0, 0.0, 1.0),
            cell_m=cell_m,
            cells=cells,
            col_layers=col_layers,
            clearance=clearance,
            local_bmin=(0.0, 0.0, 0.0),
            local_bmax=(100.0, 0.0, 40.0),
            triangle_count=0,
            cell_count=len(cells),
        )
        chain = find_physics_grid_path(grid, (5.0, 0.0, 20.0), (99.0, 0.0, 20.0))
        self.assertIsNotNone(chain)
        assert chain is not None
        self.assertGreater(len(chain), 150)

        # Negative-result cache: unreachable goal calls A* once, then skips within 2.5m until moved >= 3.0m or reset
        disc_cells = dict(cells)
        disc_cols = dict(col_layers)
        disc_clr = dict(clearance)
        for ix in range(202, 210):
            for iz in range(36, 44):
                k = (ix, iz, 0)
                disc_cells[k] = 0.0
                disc_cols[(ix, iz)] = (0,)
                disc_clr[k] = 1.0
        disc_grid = PhysicsNavGrid(
            cache_key=('large_hangar_disc',),
            origin_world=(0.0, 0.0, 0.0),
            right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0),
            forward_world=(0.0, 0.0, 1.0),
            cell_m=cell_m,
            cells=disc_cells,
            col_layers=disc_cols,
            clearance=disc_clr,
            local_bmin=(0.0, 0.0, 0.0),
            local_bmax=(105.0, 0.0, 40.0),
            triangle_count=0,
            cell_count=len(disc_cells),
        )
        router = PhysicsGridRouter()
        call_count = [0]
        orig_find = find_physics_grid_path

        def _counting_find(*args, **kwargs):
            call_count[0] += 1
            return orig_find(*args, **kwargs)

        def _pose_at(x: float) -> OnFootPlayerPose:
            return OnFootPlayerPose(
                world_pos=(x, 0.0, 20.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
            )

        with mock.patch('elite_access.onfoot_physics_router.find_physics_grid_path', side_effect=_counting_find):
            p0 = _pose_at(5.0)
            tgt = _make_target('disc:1', 'elevator', 'hangar_turbolift', '1', (103.0, 0.0, 20.0), p0)
            self.assertIsNone(router.compute_guidance(disc_grid, p0, tgt))
            self.assertEqual(call_count[0], 1)
            # Same pose -> 0 additional A* calls
            self.assertIsNone(router.compute_guidance(disc_grid, p0, tgt))
            self.assertEqual(call_count[0], 1)
            # Moved 1.5m (<= 2.5m) -> still cached, 0 additional A* calls
            p1 = _pose_at(6.5)
            self.assertIsNone(router.compute_guidance(disc_grid, p1, tgt))
            self.assertEqual(call_count[0], 1)
            # Moved 3.0m (> 2.5m) -> retries A*
            p2 = _pose_at(8.0)
            self.assertIsNone(router.compute_guidance(disc_grid, p2, tgt))
            self.assertEqual(call_count[0], 2)
            # reset() clears negative cache
            router.reset()
            self.assertIsNone(router.compute_guidance(disc_grid, p2, tgt))
            self.assertEqual(call_count[0], 3)

    def test_tilted_coriolis_pure_pursuit_and_guidance_memoization(self) -> None:
        from unittest import mock

        from elite_access.onfoot_obstacle_grid import compute_pure_pursuit_target
        from elite_access.runtime.monitors_onfoot import OnFootMonitorsMixin

        # Flat Coriolis aisle oriented along right = (-0.5, 0.8660254, 0.0) with up = (-0.8660254, -0.5, 0.0)
        up = (-0.8660254, -0.5, 0.0)
        right = (-0.5, 0.8660254, 0.0)

        def _pt(s: float, h: float = 0.0) -> tuple[float, float, float]:
            return (right[0] * s + up[0] * h, right[1] * s + up[1] * h, right[2] * s + up[2] * h)

        # Even though world Y changes by > 1.7m between each waypoint, true vertical delta along `up` is 0.0m!
        flat_aisle = [_pt(0.0), _pt(2.0), _pt(4.0), _pt(8.0)]
        target_flat = compute_pure_pursuit_target(_pt(0.0), flat_aisle, lookahead_m=6.0, up_vec=up)
        # Must advance smoothly to s=6.0m instead of clamping at s=2.0m!
        proj_s = target_flat[0] * right[0] + target_flat[1] * right[1] + target_flat[2] * right[2]
        self.assertAlmostEqual(proj_s, 6.0, delta=0.1)

        # Real vertical step of +1.0m along `up` at s=2.0m MUST still clamp at the step waypoint!
        stepped_aisle = [_pt(0.0, 0.0), _pt(2.0, 0.0), _pt(4.0, 1.0), _pt(8.0, 1.0)]
        target_step = compute_pure_pursuit_target(_pt(0.0), stepped_aisle, lookahead_m=6.0, up_vec=up)
        proj_step_s = target_step[0] * right[0] + target_step[1] * right[1] + target_step[2] * right[2]
        self.assertAlmostEqual(proj_step_s, 2.0, delta=0.1)

        # Guidance memoization on OnFootMonitorsMixin._compute_path_guidance
        grid = build_synthetic_hangar_grid(high_belly=True, tilted=False)
        assert grid is not None
        pose = OnFootPlayerPose(
            world_pos=(0.0, 2.0, -7.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        tgt = _make_target('ship:own', 'ship', 'ship_boarding', 'Ship Boarding', (0.0, 0.0, 15.0), pose)
        snap = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=pose, targets=(tgt,))

        class _StubHost(OnFootMonitorsMixin):
            def _latest_humanoid_snapshot(self):
                return snap

            def _latest_humanoid_navmesh(self):
                return None

            def _latest_humanoid_physics_grid(self):
                return grid

        host = _StubHost()
        with mock.patch.object(
            PhysicsGridRouter,
            'compute_guidance',
            wraps=host._ensure_onfoot_physics_router().compute_guidance,
        ) as spy:
            for lang in ('ko', 'en'):
                with use_language(lang):
                    g1 = host._compute_path_guidance(tgt, snapshot=snap)
                    g2 = host._compute_path_guidance(tgt, snapshot=snap)
                    self.assertIsNotNone(g1)
                    self.assertIs(g1, g2)
            self.assertEqual(spy.call_count, 1)

    def test_smooth_physics_grid_path_long_straight_and_adaptive_lookahead(self) -> None:
        from elite_access.onfoot_physics_router import (
            compute_adaptive_physics_lookahead_m,
            smooth_physics_grid_path,
        )
        from native.hubs.humanoid_state.physics_grid_model import PhysicsNavGrid

        # 95m x 12m flat open Hangar deck (190 x 24 cells at 0.5m) -> MUST collapse into 2 points!
        cell_m = 0.5
        cells: dict[tuple[int, int, int], float] = {}
        col_layers: dict[tuple[int, int], tuple[int, ...]] = {}
        clearance: dict[tuple[int, int, int], float] = {}
        for ix in range(190):
            for iz in range(24):
                k = (ix, iz, 0)
                cells[k] = 0.0
                col_layers[(ix, iz)] = (0,)
                clearance[k] = min(3.0, min(ix, 189 - ix, iz, 23 - iz) * cell_m)
        flat_grid = PhysicsNavGrid(
            cache_key=('long_flat_95m',),
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            cell_m=cell_m, cells=cells, col_layers=col_layers, clearance=clearance,
            local_bmin=(0.0, 0.0, 0.0), local_bmax=(95.0, 0.0, 12.0),
            triangle_count=0, cell_count=len(cells),
        )
        chain = find_physics_grid_path(flat_grid, (2.0, 0.0, 6.0), (92.0, 0.0, 6.0))
        self.assertIsNotNone(chain)
        assert chain is not None
        self.assertGreater(len(chain), 170)
        smoothed = smooth_physics_grid_path(flat_grid, chain)
        self.assertEqual(len(smoothed), 2)

        # Flat -> ramp -> flat MUST still preserve landing transition vertices!
        stair_grid = build_synthetic_hangar_grid(high_belly=True, tilted=False)
        assert stair_grid is not None
        s_chain = find_physics_grid_path(
            stair_grid,
            stair_grid.world_to_local((0.0, 0.0, 15.0)),
            stair_grid.world_to_local((0.0, 2.0, -7.0)),
        )
        assert s_chain is not None
        s_pts = smooth_physics_grid_path(stair_grid, s_chain)
        self.assertGreaterEqual(len(s_pts), 3)
        self.assertTrue(any(0.05 < abs(p[1] - s_pts[0][1]) < 1.95 or abs(p[1] - s_pts[0][1]) <= 0.15 for p in s_pts[1:-1]))

        # Clearance-adaptive Pure Pursuit lookahead bounds
        self.assertEqual(compute_adaptive_physics_lookahead_m(True, 3.0), 2.2)
        self.assertEqual(compute_adaptive_physics_lookahead_m(False, 1.0), 3.6)
        self.assertEqual(compute_adaptive_physics_lookahead_m(False, 1.4), 3.6)
        mid = compute_adaptive_physics_lookahead_m(False, 1.8)
        self.assertGreater(mid, 4.9)
        self.assertLess(mid, 5.2)
        self.assertEqual(compute_adaptive_physics_lookahead_m(False, 2.2), 6.5)
        self.assertEqual(compute_adaptive_physics_lookahead_m(False, 3.0), 6.5)

    def test_elevator_goal_snaps_to_front_doorway_not_side_alcove(self) -> None:
        from elite_access.onfoot_physics_router import _resolve_physics_goal_cell
        from native.hubs.humanoid_state.physics_grid_model import PhysicsNavGrid

        # Model Hangar platform z=[117.5..119.5] in front of closed doors (z=120..122)
        # plus narrow side alcove columns at x=-8.5..-7.5, z=119.5..122.0 that are
        # closer in raw Euclidean distance to Lift 1 (-6.0, 1.97, 122.2) than z=119.5!
        cell_m = 0.5
        cells: dict[tuple[int, int, int], float] = {}
        col_layers: dict[tuple[int, int], tuple[int, ...]] = {}
        clearance: dict[tuple[int, int, int], float] = {}
        for ix in range(-20, 20):
            for iz in range(230, 240):  # z = 115.0 .. 119.5
                k = (ix, iz, 0)
                cells[k] = 1.97
                col_layers[(ix, iz)] = (0,)
                clearance[k] = 2.0
        for ix in (-17, -16):  # x = -8.5 .. -8.0 side alcove wall strip closer to (-6.0, 122.2)
            for iz in range(240, 245):  # z = 120.0 .. 122.0
                k = (ix, iz, 0)
                cells[k] = 1.97
                col_layers[(ix, iz)] = (0,)
                clearance[k] = 0.5
        grid = PhysicsNavGrid(
            cache_key=('hangar_alcove_test',),
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            cell_m=cell_m, cells=cells, col_layers=col_layers, clearance=clearance,
            local_bmin=(-10.0, 0.0, 115.0), local_bmax=(10.0, 3.0, 125.0),
            triangle_count=0, cell_count=len(cells),
        )
        pose = OnFootPlayerPose(
            world_pos=(-6.0, 1.97, 116.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        lift1 = _make_target('elevator:1', 'elevator', 'hangar_turbolift', '1', (-6.0, 1.97, 122.2), pose)
        gc = _resolve_physics_goal_cell(grid, (-6.0, 1.97, 122.2), lift1)
        self.assertIsNotNone(gc)
        assert gc is not None
        gc_pt = grid.cell_center_local(gc)
        self.assertAlmostEqual(gc_pt[0], -6.0, delta=0.6)
        self.assertLessEqual(gc_pt[2], 120.0)

    def test_build_hangar_frame_fails_closed_on_nonfinite_inputs_ko_en(self) -> None:
        from elite_access.onfoot_hangar_router import build_hangar_frame, compute_hangar_guidance

        pose_ok = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 10.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        lift1 = _make_target('lift:1', 'elevator', 'hangar_turbolift', '1', (-4.0, 2.0, 60.0), pose_ok)
        lift2 = _make_target('lift:2', 'elevator', 'hangar_turbolift', '2', (4.0, 2.0, 60.0), pose_ok)
        ring_ok = _make_target('ship:own', 'ship', 'ship_boarding', 'Ship', (0.0, 0.0, 0.0), pose_ok)

        for lang in ('ko', 'en'):
            with use_language(lang):
                # Valid inputs build a finite HangarFrame
                snap_ok = HumanoidStateSnapshot(
                    on_foot=True, zone='hangar', pose=pose_ok,
                    targets=(lift1, lift2, ring_ok), own_ship_hull_pos=(0.0, 3.0, -5.0),
                )
                frame_ok = build_hangar_frame(snap_ok)
                self.assertIsNotNone(frame_ok)

                # NaN / Inf own_ship_hull_pos -> None
                for bad in ((float('nan'), 3.0, -5.0), (0.0, float('inf'), -5.0)):
                    snap_bad_hull = HumanoidStateSnapshot(
                        on_foot=True, zone='hangar', pose=pose_ok,
                        targets=(lift1, lift2, ring_ok), own_ship_hull_pos=bad,
                    )
                    self.assertIsNone(build_hangar_frame(snap_bad_hull))
                    self.assertIsNone(compute_hangar_guidance(snap_bad_hull, lift1))

                # NaN / Inf ring_world -> None
                ring_bad = OnFootTarget(
                    target_id='ship:own', category='ship', kind='ship_boarding', name='Ship',
                    world_pos=(float('nan'), 0.0, 0.0), distance_m=10.0, has_exact_3d=True,
                )
                snap_bad_ring = HumanoidStateSnapshot(
                    on_foot=True, zone='hangar', pose=pose_ok, targets=(lift1, lift2, ring_bad),
                )
                self.assertIsNone(build_hangar_frame(snap_bad_ring))

                # NaN / Inf lift_pts -> None
                lift_bad = OnFootTarget(
                    target_id='lift:bad', category='elevator', kind='hangar_turbolift', name='3',
                    world_pos=(0.0, float('-inf'), 60.0), distance_m=50.0, has_exact_3d=True,
                )
                snap_bad_lift = HumanoidStateSnapshot(
                    on_foot=True, zone='hangar', pose=pose_ok, targets=(lift1, lift_bad, ring_ok),
                )
                self.assertIsNone(build_hangar_frame(snap_bad_lift))


if __name__ == '__main__':
    unittest.main()
