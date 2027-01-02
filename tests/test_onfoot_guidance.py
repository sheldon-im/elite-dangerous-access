"""Bilingual (KO / EN) unit tests for Stage 2 onfoot_guidance, HangarFrame, and scoped avoidance."""
from __future__ import annotations

import math
import unittest

from elite_access.i18n import use_language
from elite_access.onfoot_guidance import (
    NavMeshWallIndex,
    inset_portal_edge,
    quantize_prop_npc_obstacles,
    should_advance_waypoint_3d,
)
from elite_access.onfoot_hangar_router import ObstacleDetourTracker, build_hangar_frame, format_path_announcement_suffix
from elite_access.onfoot_obstacle_grid import LocalObstacleGrid
from elite_access.onfoot_pathfinder import OnFootPathfinder
from elite_access.onfoot_physics_router import find_physics_grid_path, smooth_physics_grid_path
from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly, compute_poly_components
from native.hubs.humanoid_state.physics_grid_model import rasterize_triangles_to_physics_grid
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget


def _poly(
    key: tuple[int, int],
    verts: tuple[tuple[float, float, float], ...],
    neighbors: tuple[tuple[tuple[int, int], tuple[float, float, float], tuple[float, float, float]], ...],
) -> NavMeshPoly:
    cx = sum(v[0] for v in verts) / len(verts)
    cy = sum(v[1] for v in verts) / len(verts)
    cz = sum(v[2] for v in verts) / len(verts)
    return NavMeshPoly(
        poly_key=key,
        verts=verts,
        centroid=(cx, cy, cz),
        bmin=(min(v[0] for v in verts), min(v[1] for v in verts), min(v[2] for v in verts)),
        bmax=(max(v[0] for v in verts), max(v[1] for v in verts), max(v[2] for v in verts)),
        neighbors=neighbors,
    )


def _graph(polys: list[NavMeshPoly]) -> NavMeshGraph:
    pmap = {p.poly_key: p for p in polys}
    return NavMeshGraph(
        cache_key=(42, ((0, 1, len(polys)),)),
        origin_world=(0.0, 0.0, 0.0),
        right_world=(1.0, 0.0, 0.0),
        up_world=(0.0, 1.0, 0.0),
        forward_world=(0.0, 0.0, 1.0),
        polys=pmap,
        poly_component=compute_poly_components(pmap),
        local_bmin=(min(p.bmin[0] for p in polys), min(p.bmin[1] for p in polys), min(p.bmin[2] for p in polys)),
        local_bmax=(max(p.bmax[0] for p in polys), max(p.bmax[1] for p in polys), max(p.bmax[2] for p in polys)),
        tile_count=1,
        poly_count=len(polys),
        vert_count=sum(len(p.verts) for p in polys),
    )


def _vcross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


class OnFootGuidanceTests(unittest.TestCase):
    def test_wall_spatial_hash_centerline_inset_corner_relaxation_and_wall_escape(self) -> None:
        # 4.0m L-corridor: x=[0..4], z=[0..10] + x=[4..14], z=[6..10]
        p_a = _poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 10.0), (0.0, 0.0, 10.0)),
            (((0, 1), (4.0, 0.0, 6.0), (4.0, 0.0, 10.0)),),
        )
        p_b = _poly(
            (0, 1),
            ((4.0, 0.0, 6.0), (14.0, 0.0, 6.0), (14.0, 0.0, 10.0), (4.0, 0.0, 10.0)),
            (((0, 0), (4.0, 0.0, 10.0), (4.0, 0.0, 6.0)),),
        )
        g = _graph([p_a, p_b])
        w_idx = NavMeshWallIndex(g)
        self.assertAlmostEqual(w_idx.point_wall_clearance_xz(2.0, 3.0, py=0.0), 2.0, delta=0.05)
        self.assertAlmostEqual(w_idx.point_wall_clearance_xz(3.85, 3.0, py=0.0), 0.15, delta=0.02)

        # Narrow gate W=2.0m -> midpoint M
        pa_n, pb_n = inset_portal_edge((1.0, 0.0, 6.0), (3.0, 0.0, 6.0), inset_a=True, inset_b=True)
        self.assertAlmostEqual(pa_n[0], 2.0, delta=0.01)
        self.assertAlmostEqual(pb_n[0], 2.0, delta=0.01)

        # Wide corridor W=4.0m -> inset = min(1.85, max(0.95, 0.38*4.0)) = 1.52m
        pa_w, pb_w = inset_portal_edge((4.0, 0.0, 6.0), (4.0, 0.0, 10.0), inset_a=True, inset_b=True)
        self.assertAlmostEqual(pa_w[2], 7.52, delta=0.02)
        self.assertAlmostEqual(pb_w[2], 8.48, delta=0.02)

        # 1-wall portal W=4.0m -> min(1.50, 0.42*4.0) = 1.50m
        pa_1, pb_1 = inset_portal_edge((0.0, 0.0, 0.0), (4.0, 0.0, 0.0), inset_a=True, inset_b=False)
        self.assertAlmostEqual(pa_1[0], 1.50, delta=0.02)
        self.assertAlmostEqual(pb_1[0], 4.00, delta=0.01)

        # 1-pass corner relaxation pushes L-corridor corner clearance >= 1.65m!
        pf = OnFootPathfinder()
        pts = pf.compute_path_local(g, (2.0, 0.0, 1.0), (12.0, 0.0, 8.0))
        self.assertIsNotNone(pts)
        assert pts is not None and len(pts) >= 3
        corner_clr = w_idx.point_wall_clearance_xz(pts[1][0], pts[1][2], py=0.0)
        self.assertGreaterEqual(corner_clr, 1.65)

        # Player wall-escape exception: pressed against wall at x=0.15 (clr=0.15 < 0.70m) -> escapes cleanly!
        pose_wall = OnFootPlayerPose(
            world_pos=(0.15, 0.0, 1.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0),
        )
        tgt = OnFootTarget(
            target_id='t:1', category='terminal', kind='concourse_terminal', name='Terminal',
            world_pos=(12.0, 0.0, 8.0), distance_m=13.7, azimuth_deg=59.0, has_exact_3d=True,
        )
        g_esc = pf.compute_guidance(g, pose_wall, tgt)
        self.assertIsNotNone(g_esc)
        assert g_esc is not None
        self.assertTrue(g_esc.using_navmesh)
        self.assertGreater(g_esc.waypoints_world[0][0], 1.0)

    def test_true_gate_anchors_trigger_on_doorway_and_ignore_recast_diagonal_split(self) -> None:
        # 1. Straight 4.0m hallway split diagonally by Recast triangulation -> NO false anchors!
        t0 = _poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 8.0)),
            (((0, 1), (4.0, 0.0, 8.0), (0.0, 0.0, 0.0)),),
        )
        t1 = _poly(
            (0, 1),
            ((0.0, 0.0, 0.0), (4.0, 0.0, 8.0), (0.0, 0.0, 8.0)),
            (((0, 0), (0.0, 0.0, 0.0), (4.0, 0.0, 8.0)),),
        )
        g_diag = _graph([t0, t1])
        pts_diag = OnFootPathfinder().compute_path_local(g_diag, (1.0, 0.0, 1.0), (3.0, 0.0, 7.0))
        self.assertIsNotNone(pts_diag)
        assert pts_diag is not None
        self.assertEqual(len(pts_diag), 2)

        # 2. Two 4.0m rooms connected by a 1.8m narrow doorway at z=6.0 (x=[1.1..2.9]) ->
        #    oblique approach >= 20 deg inserts perpendicular A_in / A_out at d_align=0.8..1.5m!
        r0 = _poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 6.0), (0.0, 0.0, 6.0)),
            (((0, 1), (1.1, 0.0, 6.0), (2.9, 0.0, 6.0)),),
        )
        door = _poly(
            (0, 1),
            ((1.1, 0.0, 6.0), (2.9, 0.0, 6.0), (2.9, 0.0, 6.4), (1.1, 0.0, 6.4)),
            (
                ((0, 0), (2.9, 0.0, 6.0), (1.1, 0.0, 6.0)),
                ((0, 2), (1.1, 0.0, 6.4), (2.9, 0.0, 6.4)),
            ),
        )
        r1 = _poly(
            (0, 2),
            ((0.0, 0.0, 6.4), (4.0, 0.0, 6.4), (4.0, 0.0, 12.0), (0.0, 0.0, 12.0)),
            (((0, 1), (2.9, 0.0, 6.4), (1.1, 0.0, 6.4)),),
        )
        g_door = _graph([r0, door, r1])
        pts_door = OnFootPathfinder().compute_path_local(g_door, (0.4, 0.0, 2.0), (3.6, 0.0, 10.0))
        self.assertIsNotNone(pts_door)
        assert pts_door is not None
        # Expect A_in (~x=2.0, z=5.01) before doorway and A_out (~x=2.0, z=6.99) after doorway!
        self.assertTrue(any(abs(p[0] - 2.0) <= 0.15 and 4.4 <= p[2] <= 5.4 for p in pts_door))
        self.assertTrue(any(abs(p[0] - 2.0) <= 0.15 and 6.8 <= p[2] <= 8.0 for p in pts_door))

    def test_monotonic_3d_arc_length_stair_progression(self) -> None:
        prev_pt = (0.0, 0.0, 0.0)
        cand = (0.0, 2.0, 4.0)
        nxt = (2.0, 2.0, 6.0)
        # 1. Still climbing mid-stairs (1.5m before top, 0.75m below) -> keep cand!
        self.assertFalse(should_advance_waypoint_3d(
            (0.0, 1.25, 2.5), prev_pt, cand, nxt, is_stair=True, segment_ok_fn=lambda _a, _b: True,
        ))
        # 2. Stepped past cand vertically by 0.70m (within +-1.2m floor filter, old v_lim=0.45m failed!) -> advance!
        self.assertTrue(should_advance_waypoint_3d(
            (0.2, 2.70, 4.3), prev_pt, cand, nxt, is_stair=True, segment_ok_fn=lambda _a, _b: True,
        ))
        # 3. Different floor (> 1.2m vertical offset) -> never advance!
        self.assertFalse(should_advance_waypoint_3d(
            (0.0, 3.40, 4.3), prev_pt, cand, nxt, is_stair=True, segment_ok_fn=lambda _a, _b: True,
        ))

    def test_left_handed_hangar_frame_basis(self) -> None:
        # 1. Single-lift hangar (fwd-only fallback path -> right = cross(up, fwd))
        pose = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0))
        lift1 = OnFootTarget(
            target_id='e:1', category='elevator', kind='hangar_turbolift', name='1',
            world_pos=(0.0, 2.0, 50.0), distance_m=50.0, has_exact_3d=True,
        )
        snap1 = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=pose, targets=(lift1,))
        f1 = build_hangar_frame(snap1)
        self.assertIsNotNone(f1)
        assert f1 is not None
        c_up_fwd = _vcross(f1.up, f1.forward)
        for a, b in zip(c_up_fwd, f1.right):
            self.assertAlmostEqual(a, b, delta=1e-4)

        # 2. Multi-lift tilted Coriolis hangar -> cross(up, fwd) == right and cross(right, up) == fwd
        ang = math.radians(35.0)
        up_t = (-math.sin(ang), math.cos(ang), 0.0)
        right_t = (math.cos(ang), math.sin(ang), 0.0)
        pose_t = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=right_t, up=up_t, forward=(0.0, 0.0, 1.0))
        l_a = OnFootTarget(
            target_id='e:a', category='elevator', kind='hangar_turbolift', name='1',
            world_pos=(-4.0 * right_t[0], -4.0 * right_t[1], 60.0), distance_m=60.0, has_exact_3d=True,
        )
        l_b = OnFootTarget(
            target_id='e:b', category='elevator', kind='hangar_turbolift', name='2',
            world_pos=(4.0 * right_t[0], 4.0 * right_t[1], 60.0), distance_m=60.0, has_exact_3d=True,
        )
        snap_t = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=pose_t, targets=(l_a, l_b))
        ft = build_hangar_frame(snap_t)
        self.assertIsNotNone(ft)
        assert ft is not None
        for a, b in zip(_vcross(ft.up, ft.forward), ft.right):
            self.assertAlmostEqual(a, b, delta=1e-4)
        for a, b in zip(_vcross(ft.right, ft.up), ft.forward):
            self.assertAlmostEqual(a, b, delta=1e-4)

    def test_scoped_local_obstacle_grid_and_quantized_propnpc_ko_en(self) -> None:
        now = [100.0]
        grid = LocalObstacleGrid(clock=lambda: now[0])
        pose0 = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        obs = grid.record_blockage(pose0, zone='hangar')
        self.assertAlmostEqual(obs.radius_m, 0.65, delta=0.01)
        self.assertEqual(grid.obstacle_count, 1)

        # Vertical +-0.9m filter: player on mezzanine +1.5m above ignores obstacle at y=0
        pose_up = OnFootPlayerPose(world_pos=(0.0, 1.5, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        self.assertTrue(grid.segment_clear_of_obstacles(pose_up.world_pos, (0.0, 1.5, 8.0), pose=pose_up))

        # Cleared on obstacle passage: player walked past (0,0,1.1) to (0,0,4.0) heading toward (0,0,10.0)
        pose_passed = OnFootPlayerPose(world_pos=(0.0, 0.0, 4.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        grid.prune_obstacles(pose=pose_passed, goal_world=(0.0, 0.0, 10.0))
        self.assertEqual(grid.obstacle_count, 0)

        # 30s TTL decay
        grid.record_blockage(pose0, zone='hangar')
        self.assertEqual(grid.obstacle_count, 1)
        now[0] += 31.0
        self.assertEqual(grid.obstacle_count, 0)

        # Quantized 0.5m PropNPC filtering: ignores > 0.9m vertical and > 10m forward
        q_obs = quantize_prop_npc_obstacles(
            ((0.12, 0.0, 4.18, 0.45), (0.0, 1.4, 4.0, 0.45), (0.0, 0.0, 14.0, 0.45)),
            world_to_local_fn=lambda p: p,
            ref_local=(0.0, 0.0, 0.0),
            goal_local=(0.0, 0.0, 16.0),
        )
        self.assertEqual(len(q_obs), 1)
        self.assertAlmostEqual(q_obs[0][0], 0.0, delta=0.01)
        self.assertAlmostEqual(q_obs[0][2], 4.0, delta=0.01)

        # ObstacleDetourTracker never overrides active NavMesh guidance with blind 2D A*
        hall = _poly((0, 0), ((-4.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 14.0), (-4.0, 0.0, 14.0)), ())
        g_nav = _graph([hall])
        tgt = OnFootTarget(
            target_id='t:term', category='terminal', kind='concourse_terminal', name='Terminal',
            world_pos=(0.0, 0.0, 12.0), distance_m=12.0, azimuth_deg=0.0, has_exact_3d=True,
        )
        base_g = OnFootPathfinder().compute_guidance(g_nav, pose0, tgt)
        dt = ObstacleDetourTracker(clock=lambda: now[0])
        out_g = dt.apply_to_guidance(base_g, pose0, tgt, zone='concourse', navmesh=g_nav, dynamic_obstacles=((0.0, 0.0, 3.0, 0.45),))
        self.assertIsNotNone(out_g)
        assert out_g is not None
        self.assertTrue(out_g.using_navmesh)
        self.assertEqual(out_g.route_mode, 'navmesh')

        for lang in ('ko', 'en'):
            with use_language(lang):
                suffix = format_path_announcement_suffix(out_g, lang=lang)
                self.assertIn('경로 ' if lang == 'ko' else 'path ', suffix)

    def test_physics_router_raised_clearance_ceiling_above_074m(self) -> None:
        # Wide 6.0m corridor (x in [-3..3], z in [0..12]) at 0.50m resolution -> centerline clearance ~2.5m.
        tris = [
            ((-3.0, 0.0, 0.0), (3.0, 0.0, 0.0), (3.0, 0.0, 12.0), True),
            ((-3.0, 0.0, 0.0), (3.0, 0.0, 12.0), (-3.0, 0.0, 12.0), True),
        ]
        grid = rasterize_triangles_to_physics_grid(
            tris,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            x_lim=(-4.0, 4.0), z_lim=(-1.0, 13.0), y_lim=(-1.0, 2.0),
            seed_local=(0.0, 0.0, 2.0), cell_m=0.50,
        )
        self.assertIsNotNone(grid)
        assert grid is not None
        chain = find_physics_grid_path(grid, (0.0, 0.0, 1.5), (0.0, 0.0, 10.5))
        self.assertIsNotNone(chain)
        assert chain is not None
        smoothed = smooth_physics_grid_path(grid, chain)
        self.assertGreaterEqual(len(smoothed), 2)
        for pt in smoothed:
            self.assertLessEqual(abs(pt[0]), 1.25)


if __name__ == '__main__':
    unittest.main()
