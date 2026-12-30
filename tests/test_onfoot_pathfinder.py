"""Bilingual (KO / EN) offline unit tests for Detour A* + 3D Funnel OnFootPathfinder and beacon integration."""
from __future__ import annotations

import unittest

from elite_access.i18n import use_language
from elite_access.onfoot_beacon import OnFootChimeBeacon, synth_waypoint_cue_wav
from elite_access.onfoot_pathfinder import OnFootPathfinder, PathGuidance, format_path_announcement_suffix
from elite_access.onfoot_scanner import OnFootScanner
from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly, compute_poly_components
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget


def _make_graph(polys_list: list[NavMeshPoly]) -> NavMeshGraph:
    pmap = {p.poly_key: p for p in polys_list}
    comp = compute_poly_components(pmap)
    bmin = (
        min(p.bmin[0] for p in polys_list),
        min(p.bmin[1] for p in polys_list),
        min(p.bmin[2] for p in polys_list),
    )
    bmax = (
        max(p.bmax[0] for p in polys_list),
        max(p.bmax[1] for p in polys_list),
        max(p.bmax[2] for p in polys_list),
    )
    return NavMeshGraph(
        cache_key=(1, ((0, 1, len(polys_list)),)),
        origin_world=(0.0, 0.0, 0.0),
        right_world=(1.0, 0.0, 0.0),
        up_world=(0.0, 1.0, 0.0),
        forward_world=(0.0, 0.0, 1.0),
        polys=pmap,
        poly_component=comp,
        local_bmin=bmin,
        local_bmax=bmax,
        tile_count=1,
        poly_count=len(polys_list),
        vert_count=sum(len(p.verts) for p in polys_list),
    )


def _quad_poly(
    key: tuple[int, int],
    verts: tuple[tuple[float, float, float], ...],
    neighbors: tuple[tuple[tuple[int, int], tuple[float, float, float], tuple[float, float, float]], ...],
) -> NavMeshPoly:
    cx = sum(v[0] for v in verts) / len(verts)
    cy = sum(v[1] for v in verts) / len(verts)
    cz = sum(v[2] for v in verts) / len(verts)
    bmin = (min(v[0] for v in verts), min(v[1] for v in verts), min(v[2] for v in verts))
    bmax = (max(v[0] for v in verts), max(v[1] for v in verts), max(v[2] for v in verts))
    return NavMeshPoly(poly_key=key, verts=verts, centroid=(cx, cy, cz), bmin=bmin, bmax=bmax, neighbors=neighbors)


class OnFootPathfinderTests(unittest.TestCase):
    def test_l_shaped_corridor_steers_around_wall_instead_of_straight_line(self) -> None:
        # L-shaped walkable corridor:
        #   Poly A: x=[0..4], z=[0..10], y=0  (north-south hall)
        #   Poly B: x=[4..14], z=[6..10], y=0 (east-west wing at the north end)
        # Solid wall occupies x=[4..14], z=[0..6]!
        p_a = _quad_poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 10.0), (0.0, 0.0, 10.0)),
            (((0, 1), (4.0, 0.0, 6.0), (4.0, 0.0, 10.0)),),
        )
        p_b = _quad_poly(
            (0, 1),
            ((4.0, 0.0, 6.0), (14.0, 0.0, 6.0), (14.0, 0.0, 10.0), (4.0, 0.0, 10.0)),
            (((0, 0), (4.0, 0.0, 10.0), (4.0, 0.0, 6.0)),),
        )
        graph = _make_graph([p_a, p_b])

        # Player stands at (2, 0, 1) facing +Z (north); target is at (12, 0, 8) behind the wall!
        pose = OnFootPlayerPose(
            world_pos=(2.0, 0.0, 1.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        target = OnFootTarget(
            target_id='v:shop', category='vendor', kind='inter_astra', name='Ambrose', role='Inter Astra',
            world_pos=(12.0, 0.0, 8.0), local_xyz=(10.0, 0.0, 7.0),
            distance_m=12.2, azimuth_deg=55.0, elevation_deg=0.0, floor_delta_m=0.0,
        )
        pf = OnFootPathfinder()
        g = pf.compute_guidance(graph, pose, target)
        self.assertIsNotNone(g)
        assert g is not None
        self.assertTrue(g.using_navmesh)
        self.assertTrue(g.is_detour)
        self.assertGreaterEqual(g.intermediate_waypoint_count, 1)
        # Active waypoint must be near the open doorway corner (~x=4, z>=6.3), NOT through the wall (az ~55 deg)!
        self.assertLess(g.next_waypoint_azimuth_deg, 32.0)
        self.assertGreaterEqual(g.waypoints_world[0][2], 6.2)
        self.assertGreater(g.total_path_distance_m, target.distance_m)

    def test_two_story_staircase_and_isolated_vendor_counter_island_ko_en(self) -> None:
        # Floor 1 lobby: x=[0..6], z=[0..6], y=0
        # Staircase ramp: x=[1..5], z=[6..12], y: 0 -> 4
        # Floor 2 mezzanine: x=[0..10], z=[12..18], y=4
        # Isolated vendor island behind counter (disconnected!): x=[12..14], z=[13..16], y=4
        f1 = _quad_poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (6.0, 0.0, 0.0), (6.0, 0.0, 6.0), (0.0, 0.0, 6.0)),
            (((0, 1), (1.0, 0.0, 6.0), (5.0, 0.0, 6.0)),),
        )
        stairs = _quad_poly(
            (0, 1),
            ((1.0, 0.0, 6.0), (5.0, 0.0, 6.0), (5.0, 4.0, 12.0), (1.0, 4.0, 12.0)),
            (
                ((0, 0), (5.0, 0.0, 6.0), (1.0, 0.0, 6.0)),
                ((0, 2), (1.0, 4.0, 12.0), (5.0, 4.0, 12.0)),
            ),
        )
        f2 = _quad_poly(
            (0, 2),
            ((0.0, 4.0, 12.0), (10.0, 4.0, 12.0), (10.0, 4.0, 18.0), (0.0, 4.0, 18.0)),
            (((0, 1), (5.0, 4.0, 12.0), (1.0, 4.0, 12.0)),),
        )
        booth_island = _quad_poly(
            (0, 3),
            ((12.0, 4.0, 13.0), (14.0, 4.0, 13.0), (14.0, 4.0, 16.0), (12.0, 4.0, 16.0)),
            (),
        )
        graph = _make_graph([f1, stairs, f2, booth_island])

        pose = OnFootPlayerPose(
            world_pos=(3.0, 0.0, 2.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        # Vendor stands inside the disconnected behind-the-counter booth island at (12.5, 4.0, 14.5)!
        vendor = OnFootTarget(
            target_id='v:pioneer', category='vendor', kind='pioneer_supplies',
            name='Cienna Maier', role='Pioneer Supplies',
            world_pos=(12.5, 4.0, 14.5), local_xyz=(9.5, 4.0, 12.5),
            distance_m=16.2, azimuth_deg=37.0, elevation_deg=14.0, floor_delta_m=4.0,
        )
        pf = OnFootPathfinder()
        g = pf.compute_guidance(graph, pose, vendor)
        self.assertIsNotNone(g)
        assert g is not None
        self.assertTrue(g.using_navmesh)
        self.assertEqual(g.segment_cue, 'stairs_up')

        snap = HumanoidStateSnapshot(on_foot=True, zone='concourse', pose=pose, targets=(vendor,))
        for lang in ('ko', 'en'):
            with use_language(lang):
                suffix = format_path_announcement_suffix(g, lang=lang)
                self.assertIn('계단 위로' if lang == 'ko' else 'up stairs', suffix)
                scanner = OnFootScanner()
                scanner.update_snapshot(snap)
                home_txt = scanner.announce_current(guidance=g, lang=lang)
                self.assertIn('계단 위로' if lang == 'ko' else 'up stairs', home_txt)
                enabled, _t, beacon_txt = scanner.toggle_beacon(guidance=g, lang=lang)
                self.assertTrue(enabled)
                self.assertIn('경로 비콘' if lang == 'ko' else 'Path beacon', beacon_txt)

    def test_hangar_fallback_without_navmesh_and_waypoint_cue_wav(self) -> None:
        pose = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        ship = OnFootTarget(
            target_id='ship:own', category='ship', kind='own_ship', name='Ship',
            world_pos=(0.0, 0.0, 80.0), local_xyz=(0.0, 0.0, 80.0),
            distance_m=80.0, azimuth_deg=0.0, elevation_deg=0.0, floor_delta_m=0.0,
        )
        g = OnFootPathfinder().compute_guidance(None, pose, ship)
        self.assertIsNotNone(g)
        assert g is not None
        self.assertFalse(g.using_navmesh)
        self.assertFalse(g.is_detour)
        self.assertIs(g.steer_target, ship)

        wav = synth_waypoint_cue_wav()
        self.assertTrue(wav.startswith(b'RIFF'))
        self.assertIn(b'WAVE', wav[:16])

        played = []

        class _StubBackend:
            def play_chime(self, **_kw):
                pass

            def play_arrival(self):
                pass

            def play_waypoint(self):
                played.append('wp')

            def close(self):
                pass

        beacon = OnFootChimeBeacon(backend_factory=_StubBackend, start_thread=False)
        beacon.play_waypoint_cue()
        self.assertEqual(played, ['wp'])
        beacon.close()

    def test_stuck_escape_guidance_suggests_turn_or_open_navmesh_sidestep(self) -> None:
        from elite_access.onfoot_pathfinder import compute_stuck_escape_guidance

        # Open corridor to the player's LEFT (-X = -1..-5, z=-1..3), wall immediately to the RIGHT (+X > 0.5)
        poly_open = _quad_poly(
            (0, 0),
            ((-5.0, 0.0, -2.0), (0.4, 0.0, -2.0), (0.4, 0.0, 3.0), (-5.0, 0.0, 3.0)),
            (),
        )
        graph = _make_graph([poly_open])
        pose = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        # 1. Active steer target is off-axis by -80 deg -> recommend turning left 80 deg
        off_axis_tgt = OnFootTarget(
            target_id='t:1', category='terminal', kind='concourse_terminal', name='Terminal',
            world_pos=(-10.0, 0.0, 1.0), distance_m=10.0, azimuth_deg=-80.0,
        )
        esc_turn = compute_stuck_escape_guidance(graph, pose, off_axis_tgt)
        self.assertIsNotNone(esc_turn)
        assert esc_turn is not None
        self.assertEqual(esc_turn[0], 'turn')
        self.assertAlmostEqual(esc_turn[1], -80.0, delta=0.5)

        # 2. Target is straight ahead (az=0) but blocked in front; NavMesh is open to the LEFT -> step_left
        straight_tgt = OnFootTarget(
            target_id='t:1', category='terminal', kind='concourse_terminal', name='Terminal',
            world_pos=(0.0, 0.0, 10.0), distance_m=10.0, azimuth_deg=0.0,
        )
        esc_step = compute_stuck_escape_guidance(graph, pose, straight_tgt)
        self.assertIsNotNone(esc_step)
        assert esc_step is not None
        self.assertEqual(esc_step[0], 'step_left')

        # 3. Hangar (no NavMesh) with straight-ahead target -> sidestep_either
        esc_hangar = compute_stuck_escape_guidance(None, pose, straight_tgt)
        self.assertEqual(esc_hangar, ('sidestep_either', 0.0))

    def test_curved_corridor_never_prunes_waypoint_through_obstacle_pillar(self) -> None:
        from elite_access.onfoot_pathfinder import is_segment_walkable_in_graph

        # Gentle 3-segment curved walkway bending ~12 deg around a solid pillar occupying x=[2..6], z=[4..12]:
        #   P0: x=[0..2], z=[0..6]
        #   P1: x=[-1.5..0.5] at z=10 connecting to P0 at (0..2, 6) and P2 at (-1.5..0.5, 10)
        #   P2: x=[0..2], z=[14..18] connected to P1 at (-1.5..0.5, 10)
        # Straight line from (1, 0, 1) to (1, 0, 17) passes through x=1, z=10 which is OUTSIDE all polygons (inside the pillar!).
        p0 = _quad_poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 6.0), (0.0, 0.0, 6.0)),
            (((0, 1), (0.0, 0.0, 6.0), (2.0, 0.0, 6.0)),),
        )
        p1 = _quad_poly(
            (0, 1),
            ((0.0, 0.0, 6.0), (2.0, 0.0, 6.0), (0.2, 0.0, 10.0), (-1.8, 0.0, 10.0)),
            (
                ((0, 0), (2.0, 0.0, 6.0), (0.0, 0.0, 6.0)),
                ((0, 2), (-1.8, 0.0, 10.0), (0.2, 0.0, 10.0)),
            ),
        )
        p2 = _quad_poly(
            (0, 2),
            ((-1.8, 0.0, 10.0), (0.2, 0.0, 10.0), (2.0, 0.0, 14.0), (0.0, 0.0, 14.0)),
            (
                ((0, 1), (0.2, 0.0, 10.0), (-1.8, 0.0, 10.0)),
                ((0, 3), (0.0, 0.0, 14.0), (2.0, 0.0, 14.0)),
            ),
        )
        p3 = _quad_poly(
            (0, 3),
            ((0.0, 0.0, 14.0), (2.0, 0.0, 14.0), (2.0, 0.0, 18.0), (0.0, 0.0, 18.0)),
            (((0, 2), (2.0, 0.0, 14.0), (0.0, 0.0, 14.0)),),
        )
        graph = _make_graph([p0, p1, p2, p3])
        pf = OnFootPathfinder()
        pts = pf.compute_path_local(graph, (1.0, 0.0, 1.0), (1.0, 0.0, 17.0))
        self.assertIsNotNone(pts)
        assert pts is not None
        self.assertGreaterEqual(len(pts), 3)
        comp_id = graph.poly_component[(0, 0)]
        for i in range(len(pts) - 1):
            self.assertTrue(
                is_segment_walkable_in_graph(graph, pts[i], pts[i + 1], comp_id=comp_id),
                f'Segment {i} ({pts[i]} -> {pts[i + 1]}) cut outside walkable NavMesh!',
            )

    def test_corner_safe_waypoint_advancement_waits_for_clear_line_of_sight(self) -> None:
        # Tight 90-degree doorway: solid wall occupies x=[3..12], z=[0..6].
        # Player is at (2.2, 0, 5.1) — within 1.45m of the corner (3.0, 0, 6.2),
        # but direct line from (2.2, 0, 5.1) to (10.0, 0, 8.0) cuts straight through the corner wall!
        p_a = _quad_poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (3.0, 0.0, 0.0), (3.0, 0.0, 9.0), (0.0, 0.0, 9.0)),
            (((0, 1), (3.0, 0.0, 6.0), (3.0, 0.0, 9.0)),),
        )
        p_b = _quad_poly(
            (0, 1),
            ((3.0, 0.0, 6.0), (12.0, 0.0, 6.0), (12.0, 0.0, 9.0), (3.0, 0.0, 9.0)),
            (((0, 0), (3.0, 0.0, 9.0), (3.0, 0.0, 6.0)),),
        )
        graph = _make_graph([p_a, p_b])
        pose = OnFootPlayerPose(
            world_pos=(2.2, 0.0, 5.1), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        target = OnFootTarget(
            target_id='t:room', category='terminal', kind='concourse_terminal', name='Terminal',
            world_pos=(10.0, 0.0, 8.0), local_xyz=(7.8, 0.0, 2.9),
            distance_m=8.3, azimuth_deg=69.6, elevation_deg=0.0, floor_delta_m=0.0,
        )
        g = OnFootPathfinder().compute_guidance(graph, pose, target)
        self.assertIsNotNone(g)
        assert g is not None
        # Must still hold the doorway corner waypoint instead of turning early into the wall at az=69.6!
        self.assertGreaterEqual(g.intermediate_waypoint_count, 1)
        self.assertLess(g.next_waypoint_azimuth_deg, 45.0)

    def test_hangar_structured_routing_avoids_ship_and_climbs_elevator_stairs_ko_en(self) -> None:
        from elite_access.onfoot_hangar_router import compute_hangar_guidance

        # Live-verified Birkeland City Medium/Large Hangar layout (Type-8 Transporter)
        lifts = tuple(
            OnFootTarget(
                target_id=f'elevator:0x{idx}', category='elevator', kind='hangar_turbolift', name=str(idx),
                world_pos=(x, 1.97, 119.55), local_xyz=(x, 1.97, 119.55),
                distance_m=119.7, azimuth_deg=0.0, elevation_deg=1.0, floor_delta_m=0.0,
            )
            for idx, x in ((1, 6.0), (2, 2.0), (3, -2.0), (4, -6.0))
        )
        ship_ring = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(0.0, 0.0, 0.0),
            distance_m=0.0, azimuth_deg=0.0, elevation_deg=0.0, floor_delta_m=0.0,
        )

        # Case A: Fresh disembark at boarding ring (0, 0, 0) facing +Z toward Lift 1 (6, 1.97, 119.55)
        pose_ring = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        snap_ring = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_ring, targets=(*lifts, ship_ring),
            own_ship_hull_pos=(0.0, 6.96, 10.14),
        )
        g_ring = compute_hangar_guidance(snap_ring, lifts[0])
        self.assertIsNotNone(g_ring)
        assert g_ring is not None
        self.assertEqual(g_ring.route_mode, 'hangar')
        self.assertTrue(g_ring.using_structured_route)
        self.assertTrue(g_ring.is_detour)
        # First waypoint must step laterally out past the Type-8 hull (>= 18m right), NOT straight into the ship!
        self.assertGreaterEqual(abs(g_ring.waypoints_world[0][0]), 18.0)
        self.assertGreaterEqual(len(g_ring.waypoints_world), 4)

        for lang in ('ko', 'en'):
            with use_language(lang):
                sc = OnFootScanner()
                sc.update_snapshot(snap_ring)
                while sc.current_category != 'elevator':
                    sc.next_category()
                enabled, _t, msg = sc.toggle_beacon(guidance=g_ring, lang=lang)
                self.assertTrue(enabled)
                self.assertIn('경로 비콘' if lang == 'ko' else 'Path beacon', msg)
                # Home during a detour route omits conflicting raw straight-line azimuth (0 deg) and speaks path only!
                home_detour = sc.announce_current(guidance=g_ring, lang=lang)
                self.assertIn('경로 ' if lang == 'ko' else 'path ', home_detour)
                self.assertNotIn('120미터' if lang == 'ko' else '120 meters', home_detour)

        # Case B: Exact live stuck position beside staircase (2.48, -0.03, 107.95) -> must pull back-right to stair foot!
        pose_stuck = OnFootPlayerPose(
            world_pos=(2.48, -0.03, 107.95), right=(0.962, 0.0, -0.272), up=(0.0, 1.0, 0.0),
            forward=(0.272, 0.0, 0.962), heading_deg=16.0,
        )
        snap_stuck = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_stuck, targets=(*lifts, ship_ring),
            own_ship_hull_pos=(0.0, 6.96, 10.14),
        )
        g_stuck = compute_hangar_guidance(snap_stuck, lifts[0])
        self.assertIsNotNone(g_stuck)
        assert g_stuck is not None
        self.assertGreaterEqual(g_stuck.intermediate_waypoint_count, 2)
        # Active waypoint is the foot of the right staircase (~(6.0, 0.0, 104.05)), steering RIGHT out from under the stairs!
        self.assertAlmostEqual(g_stuck.waypoints_world[0][0], 6.0, delta=0.5)
        self.assertLess(g_stuck.waypoints_world[0][2], 106.0)
        self.assertGreater(g_stuck.next_waypoint_azimuth_deg, 60.0)

        # Case C: Once aligned on the stairs (6.0, 0.5, 109.0), must guide straight UP stairs to top landing!
        pose_stairs = OnFootPlayerPose(
            world_pos=(6.0, 0.5, 109.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        snap_stairs = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_stairs, targets=(*lifts, ship_ring),
            own_ship_hull_pos=(0.0, 6.96, 10.14),
        )
        g_stairs = compute_hangar_guidance(snap_stairs, lifts[0])
        self.assertIsNotNone(g_stairs)
        assert g_stairs is not None
        self.assertEqual(g_stairs.segment_cue, 'stairs_up')
        self.assertAlmostEqual(g_stairs.waypoints_world[0][1], 1.97, delta=0.1)

        # Case D: Return trip from elevated elevator deck (+2.0, +1.97, 119.55) down to ship boarding ring (0, 0, 0)
        pose_deck = OnFootPlayerPose(
            world_pos=(2.0, 1.97, 119.55), right=(-1, 0, 0), up=(0, 1, 0), forward=(0, 0, -1), heading_deg=180.0,
        )
        snap_deck = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_deck, targets=(*lifts, ship_ring),
            own_ship_hull_pos=(0.0, 6.96, 10.14),
        )
        side_mem: dict[str, float] = {}
        g_ret = compute_hangar_guidance(snap_deck, ship_ring, side_memory=side_mem)
        self.assertIsNotNone(g_ret)
        assert g_ret is not None
        self.assertGreaterEqual(len(g_ret.waypoints_world), 4)
        self.assertAlmostEqual(g_ret.waypoints_world[0][0], 6.0, delta=0.5)
        self.assertAlmostEqual(g_ret.waypoints_world[0][1], 1.97, delta=0.1)

        # Case E (13:58:19 regression): Player already advanced past rear skid to Z=32m (33m from boarding ring) ->
        # MUST NOT backtrack to aisle_hi_z (52m), AND crossing slightly past X=0 (-1.5m) keeps committed right side!
        pose_33m = OnFootPlayerPose(
            world_pos=(-1.5, 0.0, 32.0), right=(-1, 0, 0), up=(0, 1, 0), forward=(0, 0, -1), heading_deg=180.0,
        )
        snap_33m = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_33m, targets=(*lifts, ship_ring),
            own_ship_hull_pos=(0.0, 6.96, 10.14),
        )
        g_33m = compute_hangar_guidance(snap_33m, ship_ring, side_memory=side_mem)
        self.assertIsNotNone(g_33m)
        assert g_33m is not None
        # Waypoint must step monotonically forward (z < 32.0), never dragging player backward!
        self.assertLess(g_33m.waypoints_world[0][2], 32.0)
        # Committed right side (+X) stays stable despite slight drift to X=-1.5m
        self.assertGreater(g_33m.waypoints_world[0][0], 20.0)

        # Case F (14:00:10 live regression): Player at (-17.79, -0.02, 46.09) under rear skid ->
        # steers outward-and-forward past the Type-8 skid (x <= -25, z < 46) with non-contradictory cue!
        pose_skid = OnFootPlayerPose(
            world_pos=(-17.79, -0.02, 46.09), right=(0.94, 0, -0.34), up=(0, 1, 0), forward=(0.34, 0, 0.94),
        )
        ship_behind = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(-13.8, 0.0, -47.4),
            distance_m=49.4, azimuth_deg=-163.8, elevation_deg=0.0, floor_delta_m=0.0,
        )
        snap_skid = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_skid, targets=(*lifts, ship_behind),
            own_ship_hull_pos=(0.0, 6.96, 10.14),
        )
        g_skid = compute_hangar_guidance(snap_skid, ship_behind)
        self.assertIsNotNone(g_skid)
        assert g_skid is not None
        self.assertLessEqual(g_skid.waypoints_world[0][0], -25.0)
        self.assertLess(g_skid.waypoints_world[0][2], 46.0)
        # Target is behind (-163.8 deg) -> never emit contradictory 'turn_right' when going left!
        self.assertEqual(g_skid.segment_cue, 'around_corner')

        # Case G (13:56:40 regression): Standing at [E] lift must NOT say 116m-away ship is ready for [E]
        from native.hubs.humanoid_state.views import OnFootInteractionPrompt
        snap_far_e = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_deck,
            targets=(*lifts, ship_behind),
            interaction_prompt=OnFootInteractionPrompt(
                object_name='Express Lift', action_text='Interact', binding_text='[E]', in_interact_range=True,
            ),
        )
        sc_e = OnFootScanner()
        sc_e.update_snapshot(snap_far_e)
        home_ship = sc_e.announce_current(lang='ko')
        self.assertNotIn('지금 E 키로 상호작용 가능', home_ship)

        # Case H (2026-12-14 10:30:26 live regression): Player already approached to 11m from boarding ring
        # at (-8.5, 0.0, 6.8) -> MUST NOT re-trigger the 46m outer +-27.4m ship-hull detour!
        pose_11m = OnFootPlayerPose(
            world_pos=(-8.5, 0.0, 6.8), right=(0.0, 0.0, 1.0), up=(0.0, 1.0, 0.0), forward=(1.0, 0.0, 0.0),
        )
        ship_11m = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(-6.8, 0.0, 8.5),
            distance_m=10.9, azimuth_deg=-38.7, elevation_deg=0.0, floor_delta_m=0.0,
        )
        snap_11m = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_11m, targets=(*lifts, ship_11m),
            own_ship_hull_pos=(0.0, 6.96, 10.14),
        )
        g_11m = compute_hangar_guidance(snap_11m, ship_11m, side_memory=side_mem)
        if g_11m is not None:
            self.assertFalse(g_11m.is_detour)
            self.assertEqual(g_11m.intermediate_waypoint_count, 0)
            self.assertLess(g_11m.total_path_distance_m, 12.0)
            self.assertEqual(g_11m.waypoints_world, ((0.0, 0.0, 0.0),))

    def test_concourse_off_navmesh_target_never_truncates_path_distance(self) -> None:
        # 2026-12-14 10:26:24 regression: elevator entity sits 7m beyond nearest walkable NavMesh wall
        # (9.7m from player, wall poly only 2.7m from player). Must NEVER report "path 2.7m" for a 9.7m target!
        hall = _quad_poly(
            (0, 0),
            ((-4.0, 0.0, -4.0), (4.0, 0.0, -4.0), (4.0, 0.0, 2.7), (-4.0, 0.0, 2.7)),
            (),
        )
        graph = _make_graph([hall])
        pose = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, -1), heading_deg=180.0,
        )
        elev = OnFootTarget(
            target_id='elevator:1', category='elevator', kind='concourse_elevator', name='1',
            world_pos=(0.0, 0.0, 9.7), local_xyz=(0.0, 0.0, -9.7),
            distance_m=9.7, azimuth_deg=180.0, elevation_deg=0.0, floor_delta_m=0.0,
        )
        g = OnFootPathfinder().compute_guidance(graph, pose, elev)
        self.assertIsNotNone(g)
        assert g is not None
        self.assertFalse(g.using_navmesh)
        self.assertGreaterEqual(g.total_path_distance_m, 9.6)

        # Multi-corner route to an off-NavMesh target 6m past the final poly must include tail gap
        # so total_path_distance_m is always >= direct target.distance_m!
        p0 = _quad_poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 10.0), (0.0, 0.0, 10.0)),
            (((0, 1), (4.0, 0.0, 6.0), (4.0, 0.0, 10.0)),),
        )
        p1 = _quad_poly(
            (0, 1),
            ((4.0, 0.0, 6.0), (12.0, 0.0, 6.0), (12.0, 0.0, 10.0), (4.0, 0.0, 10.0)),
            (((0, 0), (4.0, 0.0, 10.0), (4.0, 0.0, 6.0)),),
        )
        graph2 = _make_graph([p0, p1])
        pose2 = OnFootPlayerPose(
            world_pos=(2.0, 0.0, 1.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), heading_deg=0.0,
        )
        far_alcove = OnFootTarget(
            target_id='elevator:2', category='elevator', kind='concourse_elevator', name='2',
            world_pos=(18.0, 0.0, 8.0), local_xyz=(16.0, 0.0, 7.0),
            distance_m=17.5, azimuth_deg=66.0, elevation_deg=0.0, floor_delta_m=0.0,
        )
        g2 = OnFootPathfinder().compute_guidance(graph2, pose2, far_alcove)
        self.assertIsNotNone(g2)
        assert g2 is not None
        self.assertTrue(g2.using_navmesh)
        self.assertGreaterEqual(g2.total_path_distance_m, 17.5)

    def test_dynamic_obstacle_detour_tracker_shifts_beacon_and_escalates_ko_en(self) -> None:
        from elite_access.onfoot_hangar_router import ObstacleDetourTracker
        from elite_access.onfoot_monitor import OnFootMonitor

        t_now = [100.0]
        tracker = ObstacleDetourTracker(clock=lambda: t_now[0])
        pose = OnFootPlayerPose(
            world_pos=(-14.27, 0.0, -3.19), right=(0.0, 0.0, -1.0), up=(0.0, 1.0, 0.0),
            forward=(1.0, 0.0, 0.0), heading_deg=90.0,
        )
        tgt = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(-3.19, 0.0, 14.27),
            distance_m=14.6, azimuth_deg=12.6, elevation_deg=0.0, floor_delta_m=0.0,
        )
        base_g = OnFootPathfinder().compute_guidance(None, pose, tgt)

        # 1st block against Type-8 front-left landing gear leg -> permanently recorded & A* routes around it!
        act1 = tracker.record_block(pose, tgt, zone='hangar', steer_target=tgt)
        self.assertIsNotNone(act1)
        assert act1 is not None
        self.assertIn(act1[0], ('detour_right', 'detour_left', 'detour_back_right', 'detour_back_left'))
        self.assertEqual(tracker.obstacle_count, 1)

        g1 = tracker.apply_to_guidance(base_g, pose, tgt, zone='hangar')
        self.assertIsNotNone(g1)
        assert g1 is not None
        self.assertEqual(g1.route_mode, 'detour')
        self.assertGreater(abs(g1.next_waypoint_azimuth_deg), 20.0)

        # Within 30s TTL (e.g. +15s), obstacle remains active in unstructured Hangar zone
        t_now[0] += 15.0
        g_within_ttl = tracker.apply_to_guidance(base_g, pose, tgt, zone='hangar')
        self.assertIsNotNone(g_within_ttl)
        assert g_within_ttl is not None
        self.assertEqual(g_within_ttl.route_mode, 'detour')
        self.assertEqual(tracker.obstacle_count, 1)

        # Repeated hit on the same strut refreshes TTL & escalates to back-and-around guidance
        act2 = tracker.record_block(pose, tgt, zone='hangar', steer_target=tgt)
        self.assertIsNotNone(act2)
        assert act2 is not None
        self.assertIn(act2[0], ('detour_back_right', 'detour_back_left'))

        # After 30s TTL expires (+35s), stale obstacle decays cleanly
        t_now[0] += 35.0
        g_expired = tracker.apply_to_guidance(base_g, pose, tgt, zone='hangar')
        self.assertIs(g_expired, base_g)
        self.assertEqual(tracker.obstacle_count, 0)

        # Re-record and confirm changing zone (e.g. Hangar -> Concourse) clears the Hangar grid cleanly
        tracker.record_block(pose, tgt, zone='hangar', steer_target=tgt)
        self.assertEqual(tracker.obstacle_count, 1)
        g_concourse = tracker.apply_to_guidance(base_g, pose, tgt, zone='concourse')
        self.assertIs(g_concourse, base_g)
        self.assertEqual(tracker.obstacle_count, 0)

        # 14:23:32 regression: blocked while target is +28 deg off-axis MUST STILL record obstacle & replan!
        tgt_28 = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(6.8, 0.0, 12.9),
            distance_m=14.6, azimuth_deg=28.0, elevation_deg=0.0, floor_delta_m=0.0,
        )
        base_28 = OnFootPathfinder().compute_guidance(None, pose, tgt_28)
        for lang in ('ko', 'en'):
            with use_language(lang):
                m_now = [200.0]
                dt_m = ObstacleDetourTracker(clock=lambda: m_now[0])
                mon = OnFootMonitor(clock=lambda: m_now[0], movement_vector_fn=lambda: (0.0, 1.0))
                snap = HumanoidStateSnapshot(on_foot=True, zone='hangar', pose=pose, targets=(tgt_28,))
                mon.update(snap, tracked_target=tgt_28, guidance=base_28, navmesh=None, detour_tracker=dt_m, lang=lang)
                m_now[0] += 1.0
                ev = mon.update(snap, tracked_target=tgt_28, guidance=base_28, navmesh=None, detour_tracker=dt_m, lang=lang)
                self.assertTrue(ev.messages)
                self.assertIn('우회' if lang == 'ko' else 'detour', ev.messages[0])
                self.assertEqual(dt_m.obstacle_count, 1)

    def test_pure_pursuit_recenters_drifting_player_onto_corridor_without_cutting_corners(self) -> None:
        from elite_access.onfoot_obstacle_grid import compute_pure_pursuit_target

        # 42m Hangar outer aisle along X=-27.4 from Z=42 -> Z=0, then 90-deg turn to boarding ring (0, 0, 0).
        aisle = [(-27.4, 0.0, 42.0), (-27.4, 0.0, 0.0), (0.0, 0.0, 0.0)]
        # Player drifted 4m inward toward the ship (X=-23.4, Z=25.0):
        # Raw vector to far corner (-27.4, 0, 0) is only 9 deg; Pure Pursuit lookahead=6m pulls aggressively (>30 deg)!
        drifted = (-23.4, 0.0, 25.0)
        q = compute_pure_pursuit_target(drifted, aisle, lookahead_m=6.0)
        self.assertAlmostEqual(q[0], -27.4, delta=0.1)
        self.assertAlmostEqual(q[2], 19.0, delta=0.2)

        # Approaching the 90-deg corner at (-27.4, 0, 3.0) with lookahead=6m MUST clamp strictly at (-27.4, 0, 0.0)
        # instead of cutting diagonally across the front landing gear!
        near_corner = (-27.4, 0.0, 3.0)
        q_corner = compute_pure_pursuit_target(near_corner, aisle, lookahead_m=6.0, sharp_turn_deg=32.0)
        self.assertAlmostEqual(q_corner[0], -27.4, delta=0.1)
        self.assertAlmostEqual(q_corner[2], 0.0, delta=0.1)

    def test_obstacle_detour_hysteresis_prevents_left_right_ping_pong(self) -> None:
        from elite_access.onfoot_obstacle_grid import LocalObstacleGrid

        grid = LocalObstacleGrid()
        pose0 = OnFootPlayerPose(
            world_pos=(0.0, 0.0, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1),
        )
        goal = (0.0, 0.0, 12.0)
        # Place symmetric obstacle dead-center ahead -> commits to one side (left or right)
        grid.record_blockage(pose0, zone='hangar', move_vec_local=(0.0, 1.0))
        path1 = grid.plan_around_obstacles(pose0, goal, zone='hangar')
        self.assertIsNotNone(path1)
        assert path1 is not None and len(path1) >= 2
        committed_x_sign = 1 if path1[0][0] >= 0.0 else -1

        # Small 0.45m drift toward the OPPOSITE side MUST NOT flip-flop the detour side!
        pose_drift = OnFootPlayerPose(
            world_pos=(-committed_x_sign * 0.45, 0.0, -0.2), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1),
        )
        path2 = grid.plan_around_obstacles(pose_drift, goal, zone='hangar')
        self.assertIsNotNone(path2)
        assert path2 is not None
        self.assertEqual(1 if path2[0][0] >= 0.0 else -1, committed_x_sign)

        # Hitting the same strut a 2nd time expands obstacle radius while preserving committed side!
        grid.record_blockage(pose_drift, zone='hangar', move_vec_local=(0.0, 1.0))
        path3 = grid.plan_around_obstacles(pose_drift, goal, zone='hangar')
        self.assertIsNotNone(path3)
        assert path3 is not None
        self.assertEqual(1 if path3[0][0] >= 0.0 else -1, committed_x_sign)

    def test_counter_front_direct_handoff_hysteresis_and_wall_safety_ko_en(self) -> None:
        from elite_access.onfoot_pathfinder import format_path_cue_text
        from native.hubs.humanoid_state.world_reader import project_target_to_player_frame

        # 2026-12-14 12:59..13:01 live Concourse Frontline Solutions regression:
        # Open hallway x=[5.5..8.4], z=[-19..-7]; vendor stands 1.73m behind counter at (10.13, -1.5, -13.37).
        hall = _quad_poly(
            (0, 0),
            ((5.5, -1.5, -19.0), (8.4, -1.5, -19.0), (8.4, -1.5, -7.0), (5.5, -1.5, -7.0)),
            (),
        )
        graph = _make_graph([hall])
        pf = OnFootPathfinder()
        vendor_pos = (10.13, -1.5, -13.37)

        def _query(pos: tuple[float, float, float]) -> PathGuidance:
            # Facing North (+Z): right=(-1,0,0), up=(0,1,0), forward=(0,0,1)
            pose = OnFootPlayerPose(world_pos=pos, right=(-1.0, 0.0, 0.0), up=(0.0, 1.0, 0.0), forward=(0.0, 0.0, 1.0))
            lxyz, dist, az, el = project_target_to_player_frame(vendor_pos, pos, pose.right, pose.up, pose.forward)
            tgt = OnFootTarget(
                target_id='vendor:frontline', category='vendor', kind='frontline',
                name='Rowen Barnes', role='Frontline Solutions', world_pos=vendor_pos,
                local_xyz=lxyz, distance_m=dist, azimuth_deg=az, elevation_deg=el,
                floor_delta_m=lxyz[1], has_exact_3d=True,
            )
            g = pf.compute_guidance(graph, pose, tgt)
            self.assertIsNotNone(g)
            assert g is not None
            return g

        # 1. Far down hallway (4.6m from counter front) -> routes along hallway to counter edge S
        g_far = _query((8.0, -1.5, -18.0))
        self.assertEqual(g_far.intermediate_waypoint_count, 1)

        # 2. Approaching within 1.8m on open floor -> smooth direct aim at vendor (no sudden 90/180 deg flip!)
        g_enter = _query((8.0, -1.5, -15.0))
        self.assertEqual(g_enter.intermediate_waypoint_count, 0)
        self.assertFalse(g_enter.is_detour)
        self.assertEqual(g_enter.segment_cue, 'straight')

        # 3. Exact live stopped pose hugging desk edge (x=8.50, 0.10m past poly edge, z=-12.22, 1.16m past S)
        #    MUST point directly at vendor, NOT +144 deg behind to S!
        g_live = _query((8.50, -1.51, -12.22))
        self.assertEqual(g_live.intermediate_waypoint_count, 0)
        self.assertFalse(g_live.is_detour)

        # 4. Hysteresis holds direct aim out to 2.4m (z=-11.20 -> 2.17m from S) without ping-pong
        g_hold = _query((8.40, -1.5, -11.20))
        self.assertEqual(g_hold.intermediate_waypoint_count, 0)

        # 5. Stepping beyond 2.4m exit threshold (z=-10.50 -> 2.87m from S) cleanly restores hallway guidance
        g_exit = _query((8.40, -1.5, -10.50))
        self.assertEqual(g_exit.intermediate_waypoint_count, 1)

        # 6. Wall safety: on-NavMesh NPC standing 1.5m around a real L-corner MUST NOT skip the corner!
        p0 = _quad_poly(
            (0, 0),
            ((0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 4.0), (0.0, 0.0, 4.0)),
            (((0, 1), (2.0, 0.0, 2.0), (2.0, 0.0, 4.0)),),
        )
        p1 = _quad_poly(
            (0, 1),
            ((2.0, 0.0, 2.0), (5.0, 0.0, 2.0), (5.0, 0.0, 4.0), (2.0, 0.0, 4.0)),
            (((0, 0), (2.0, 0.0, 4.0), (2.0, 0.0, 2.0)),),
        )
        l_graph = _make_graph([p0, p1])
        pose_wall = OnFootPlayerPose(world_pos=(1.0, 0.0, 0.8), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        npc_around_corner = (3.4, 0.0, 2.5)
        lxyz_w, dist_w, az_w, el_w = project_target_to_player_frame(
            npc_around_corner, pose_wall.world_pos, pose_wall.right, pose_wall.up, pose_wall.forward,
        )
        tgt_wall = OnFootTarget(
            target_id='npc:corner', category='npc', kind='mission_npc', name='NPC',
            world_pos=npc_around_corner, local_xyz=lxyz_w, distance_m=dist_w, azimuth_deg=az_w,
            elevation_deg=el_w, floor_delta_m=0.0, has_exact_3d=True,
        )
        g_wall = OnFootPathfinder().compute_guidance(l_graph, pose_wall, tgt_wall)
        self.assertIsNotNone(g_wall)
        assert g_wall is not None
        self.assertGreaterEqual(g_wall.intermediate_waypoint_count, 1)

        # 7. Bilingual cue text check: EN uses 'follow path' instead of misleading 'around obstacle'
        for lang, expected in (('ko', '우회 경로'), ('en', 'follow path')):
            with use_language(lang):
                self.assertEqual(format_path_cue_text('around_corner', lang=lang), expected)

    def test_universal_ship_outward_entry_hysteresis_and_detour_clearance(self) -> None:
        from elite_access.onfoot_hangar_router import ObstacleDetourTracker, compute_hangar_guidance

        lifts = (
            OnFootTarget(target_id='elevator:1', category='elevator', kind='hangar_turbolift', name='1', world_pos=(-6.0, 2.0, 113.0), distance_m=100.0),
            OnFootTarget(target_id='elevator:2', category='elevator', kind='hangar_turbolift', name='2', world_pos=(-2.0, 2.0, 113.0), distance_m=100.0),
            OnFootTarget(target_id='elevator:3', category='elevator', kind='hangar_turbolift', name='3', world_pos=(2.0, 2.0, 113.0), distance_m=100.0),
            OnFootTarget(target_id='elevator:4', category='elevator', kind='hangar_turbolift', name='4', world_pos=(6.0, 2.0, 113.0), distance_m=100.0),
        )
        ring_tgt = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(0.0, 0.0, 100.0), distance_m=100.0, azimuth_deg=0.0,
        )

        # 1. Front-ramp ship (hull at +10.14 behind ring): outer aisle extends past nose to z=-7.5 + entry (0,0,-7.5)
        pose_deck = OnFootPlayerPose(world_pos=(4.0, 2.0, 112.0), right=(-1, 0, 0), up=(0, 1, 0), forward=(0, 0, -1))
        snap_front = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_deck, targets=(*lifts, ring_tgt),
            own_ship_hull_pos=(0.0, 6.96, 10.14), own_ship_ring_fwd=(0.0, 0.0, -1.0),
        )
        g_front = compute_hangar_guidance(snap_front, ring_tgt, side_memory={})
        self.assertIsNotNone(g_front)
        assert g_front is not None
        # Must include outward nose entry point (0, 0, -7.5) ahead of the ring so we enter straight along centerline
        self.assertTrue(any(abs(w[0]) < 1.0 and w[2] <= -7.0 for w in g_front.waypoints_world))

        # 2. Rear-ramp ship (hull at -14.0 ahead of ring): outward entry sits at (0, 0, +7.5) on lift side, NO hull detour!
        snap_rear = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_deck, targets=(*lifts, ring_tgt),
            own_ship_hull_pos=(0.0, 5.0, -14.0), own_ship_ring_fwd=(0.0, 0.0, 1.0),
        )
        g_rear = compute_hangar_guidance(snap_rear, ring_tgt, side_memory={})
        self.assertIsNotNone(g_rear)
        assert g_rear is not None
        self.assertTrue(any(abs(w[0]) < 1.0 and w[2] >= 7.0 for w in g_rear.waypoints_world))
        # Never swings out to lateral +-20m outer hull aisle for a rear-ramp ship!
        self.assertTrue(all(abs(w[0]) < 12.0 for w in g_rear.waypoints_world))

        # 3. 20m / 28m close-approach hysteresis (15:11:46 -> 15:12:03 regression):
        #    Stepping back from 18m -> 23m must NOT re-trigger outer +-27m hull detour behind the player!
        side_mem: dict[str, float] = {}
        pose_18m = OnFootPlayerPose(world_pos=(-17.0, 0.0, 6.0), right=(0, 0, 1), up=(0, 1, 0), forward=(1, 0, 0))
        snap_18m = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_18m, targets=(*lifts, ring_tgt),
            own_ship_hull_pos=(0.0, 6.96, 10.14), own_ship_ring_fwd=(0.0, 0.0, -1.0),
        )
        g_18 = compute_hangar_guidance(snap_18m, ring_tgt, side_memory=side_mem)
        self.assertIsNotNone(g_18)
        assert g_18 is not None
        self.assertEqual(g_18.intermediate_waypoint_count, 0)

        pose_23m = OnFootPlayerPose(world_pos=(-21.5, 0.0, 8.0), right=(0, 0, 1), up=(0, 1, 0), forward=(1, 0, 0))
        snap_23m = HumanoidStateSnapshot(
            on_foot=True, zone='hangar', pose=pose_23m, targets=(*lifts, ring_tgt),
            own_ship_hull_pos=(0.0, 6.96, 10.14), own_ship_ring_fwd=(0.0, 0.0, -1.0),
        )
        g_23 = compute_hangar_guidance(snap_23m, ring_tgt, side_memory=side_mem)
        self.assertIsNotNone(g_23)
        assert g_23 is not None
        self.assertEqual(g_23.intermediate_waypoint_count, 0)

        # 4. Detour Pure Pursuit segment_ok_fn + escape waypoint retention:
        #    Steer carrot MUST strictly clear the recorded landing-gear strut instead of cutting across it,
        #    both right at the strut (pressed inside disk) and mid-detour after stepping sideways!
        tracker = ObstacleDetourTracker()
        pose_strut = OnFootPlayerPose(world_pos=(0.0, 0.0, -7.0), right=(-1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        ring_7m = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(0.0, 0.0, 7.0), distance_m=7.0, azimuth_deg=0.0,
        )
        tracker.record_block(pose_strut, ring_7m, zone='hangar', steer_target=ring_7m)
        base_g = OnFootPathfinder().compute_guidance(None, pose_strut, ring_7m)
        g_det = tracker.apply_to_guidance(base_g, pose_strut, ring_7m, zone='hangar')
        self.assertIsNotNone(g_det)
        assert g_det is not None
        self.assertEqual(g_det.route_mode, 'detour')
        # Steer carrot must deviate laterally around the strut (not straight 0 deg back into it!)
        self.assertGreater(abs(g_det.next_waypoint_azimuth_deg), 25.0)
        self.assertTrue(
            tracker.grid.segment_clear_of_obstacles(
                pose_strut.world_pos, g_det.steer_target.world_pos, pose=pose_strut, goal_world=ring_7m.world_pos,
            )
        )
        # After stepping sideways out of the strut disk to (-1.6, 0, -7.0), Pure Pursuit still clears the strut!
        pose_side = OnFootPlayerPose(world_pos=(-1.6, 0.0, -7.0), right=(-1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        ring_side = OnFootTarget(
            target_id='ship:own', category='ship', kind='ship_boarding', name='Ship Boarding',
            world_pos=(0.0, 0.0, 0.0), local_xyz=(-1.6, 0.0, 7.0), distance_m=7.18, azimuth_deg=-12.9,
        )
        base_side = OnFootPathfinder().compute_guidance(None, pose_side, ring_side)
        g_side = tracker.apply_to_guidance(base_side, pose_side, ring_side, zone='hangar')
        self.assertIsNotNone(g_side)
        assert g_side is not None
        self.assertTrue(
            tracker.grid.segment_clear_of_obstacles(
                pose_side.world_pos, g_side.steer_target.world_pos, pose=pose_side, goal_world=ring_side.world_pos,
            )
        )

    def test_probe_local_clearance_respects_walls_stairs_and_open_turn_sign(self) -> None:
        from elite_access.onfoot_obstacle_grid import (
            LocalObstacleGrid,
            choose_open_turn_sign,
            probe_local_clearance,
        )

        # 1. Flat corridor (x in [0..6], z in [0..3]): facing wall at z=3 from (0.6, 0, 2.2) -> fwd < 1.35, right > left
        hall = _quad_poly((0, 0), ((0.0, 0.0, 0.0), (6.0, 0.0, 0.0), (6.0, 0.0, 3.0), (0.0, 0.0, 3.0)), ())
        g_hall = _make_graph([hall])
        pose_wall = OnFootPlayerPose(world_pos=(0.6, 0.0, 2.2), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        fwd_m, left_m, right_m = probe_local_clearance(pose_wall, navmesh=g_hall)
        self.assertIsNotNone(fwd_m)
        self.assertIsNotNone(left_m)
        self.assertIsNotNone(right_m)
        assert fwd_m is not None and left_m is not None and right_m is not None
        self.assertLess(fwd_m, 1.35)
        self.assertGreater(right_m, left_m + 1.0)
        # Turning around near 180 deg or blocked ahead chooses RIGHT (open hall), not LEFT (wall)!
        self.assertEqual(choose_open_turn_sign(-175.0, left_m, right_m), 1)
        self.assertEqual(choose_open_turn_sign(0.0, left_m, right_m, forward_blocked=True), 1)

        # 2. Sloped stairs rising +2.0m over 4.0m (z in [0..4]): walking up stairs stays fully open (NOT a wall!)
        stairs = _quad_poly((0, 0), ((0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 2.0, 4.0), (0.0, 2.0, 4.0)), ())
        g_stairs = _make_graph([stairs])
        pose_stairs = OnFootPlayerPose(world_pos=(2.0, 0.0, 0.2), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        sfwd, _, _ = probe_local_clearance(pose_stairs, navmesh=g_stairs, max_dist_m=3.5)
        self.assertIsNotNone(sfwd)
        assert sfwd is not None
        self.assertGreaterEqual(sfwd, 3.1)

        # 3. Recorded obstacle in LocalObstacleGrid (Hangar strut) blocks forward clearance even without NavMesh
        grid = LocalObstacleGrid()
        pose_h = OnFootPlayerPose(world_pos=(0.0, 0.0, 0.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        grid.record_blockage(pose_h, zone='hangar')
        hfwd, _, _ = probe_local_clearance(pose_h, navmesh=None, obstacle_grid=grid)
        self.assertIsNotNone(hfwd)
        assert hfwd is not None
        self.assertLess(hfwd, 1.35)

    def test_concourse_corridor_commitment_smoothing_and_counter_edge_progression(self) -> None:
        from elite_access.onfoot_guidance import dist3
        from elite_access.onfoot_pathfinder import reroute_navmesh_around_propnpc
        from native.hubs.humanoid_state.world_reader import project_target_to_player_frame

        # 1. Multi-triangle diagonal corridor (6 alternating Recast triangles, 2.2m wide) -> collapses cleanly
        tris = []
        for i in range(3):
            z0, z1 = float(i * 4), float((i + 1) * 4)
            k0, k1 = (0, i * 2), (0, i * 2 + 1)
            n0 = [((k1), (2.2, 0.0, z1), (0.0, 0.0, z0))]
            if i > 0:
                n0.append(((0, i * 2 - 1), (0.0, 0.0, z0), (2.2, 0.0, z0)))
            n1 = [((k0), (0.0, 0.0, z0), (2.2, 0.0, z1))]
            if i < 2:
                n1.append(((0, (i + 1) * 2), (2.2, 0.0, z1), (0.0, 0.0, z1)))
            tris.append(_quad_poly(k0, ((0.0, 0.0, z0), (2.2, 0.0, z0), (2.2, 0.0, z1)), tuple(n0)))
            tris.append(_quad_poly(k1, ((0.0, 0.0, z0), (2.2, 0.0, z1), (0.0, 0.0, z1)), tuple(n1)))
        g_diag = _make_graph(tris)
        pts_diag = OnFootPathfinder().compute_path_local(g_diag, (1.1, 0.0, 0.5), (1.1, 0.0, 11.5))
        self.assertIsNotNone(pts_diag)
        assert pts_diag is not None
        self.assertEqual(len(pts_diag), 2)

        # 2. Symmetric two-branch atrium around central pillar (x in [-1.5..1.5], z in [4..8]):
        #    committing to one side and drifting 0.35m laterally toward the opposite side holds the committed branch!
        s_hall = _quad_poly(
            (0, 0), ((-4.5, 0.0, 0.0), (4.5, 0.0, 0.0), (4.5, 0.0, 4.0), (-4.5, 0.0, 4.0)),
            (((0, 1), (-4.5, 0.0, 4.0), (-1.5, 0.0, 4.0)), ((0, 2), (1.5, 0.0, 4.0), (4.5, 0.0, 4.0))),
        )
        left_b = _quad_poly(
            (0, 1), ((-4.5, 0.0, 4.0), (-1.5, 0.0, 4.0), (-1.5, 0.0, 8.0), (-4.5, 0.0, 8.0)),
            (((0, 0), (-1.5, 0.0, 4.0), (-4.5, 0.0, 4.0)), ((0, 3), (-4.5, 0.0, 8.0), (-1.5, 0.0, 8.0))),
        )
        right_b = _quad_poly(
            (0, 2), ((1.5, 0.0, 4.0), (4.5, 0.0, 4.0), (4.5, 0.0, 8.0), (1.5, 0.0, 8.0)),
            (((0, 0), (4.5, 0.0, 4.0), (1.5, 0.0, 4.0)), ((0, 3), (1.5, 0.0, 8.0), (4.5, 0.0, 8.0))),
        )
        n_hall = _quad_poly(
            (0, 3), ((-4.5, 0.0, 8.0), (4.5, 0.0, 8.0), (4.5, 0.0, 12.0), (-4.5, 0.0, 12.0)),
            (((0, 1), (-1.5, 0.0, 8.0), (-4.5, 0.0, 8.0)), ((0, 2), (4.5, 0.0, 8.0), (1.5, 0.0, 8.0))),
        )
        g_atrium = _make_graph([s_hall, left_b, right_b, n_hall])
        pf = OnFootPathfinder()
        goal_w = (0.0, 0.0, 11.0)

        def _q_atrium(x: float, z: float, obs=()):
            pose = OnFootPlayerPose(world_pos=(x, 0.0, z), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
            lxyz, dist, az, el = project_target_to_player_frame(goal_w, pose.world_pos, pose.right, pose.up, pose.forward)
            tgt = OnFootTarget(
                target_id='t:atrium', category='terminal', kind='concourse_terminal', name='Terminal',
                world_pos=goal_w, local_xyz=lxyz, distance_m=dist, azimuth_deg=az, elevation_deg=el,
                floor_delta_m=0.0, has_exact_3d=True,
            )
            g = pf.compute_guidance(g_atrium, pose, tgt, dynamic_obstacles=obs)
            self.assertIsNotNone(g)
            assert g is not None
            return g

        g1 = _q_atrium(0.25, 1.0)
        committed_sign = 1 if g1.waypoints_world[0][0] >= 0.0 else -1
        # Drift 0.35m past center toward the opposite side -> committed corridor MUST NOT flip!
        g2 = _q_atrium(-0.10 * committed_sign, 1.2)
        self.assertEqual(1 if g2.waypoints_world[0][0] >= 0.0 else -1, committed_sign)
        # After reset(), fresh replan from the opposite side may choose the opposite branch
        pf.reset()
        g_after = _q_atrium(-1.2 * committed_sign, 1.2)
        self.assertEqual(1 if g_after.waypoints_world[0][0] >= 0.0 else -1, -committed_sign)

        # 3. Walking past intermediate waypoint toward clr=0.00m counter edge advances cleanly without snapping back
        hall_c = _quad_poly(
            (0, 0), ((-3.0, 0.0, 0.0), (3.0, 0.0, 0.0), (3.0, 0.0, 10.0), (-3.0, 0.0, 10.0)), (),
        )
        g_counter = _make_graph([hall_c])
        pf_c = OnFootPathfinder()
        vendor_w = (3.0, 0.0, 8.0)  # right on wall edge (clr = 0.00m)
        pose_c = OnFootPlayerPose(world_pos=(0.0, 0.0, 2.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        lxyz_c, dist_c, az_c, el_c = project_target_to_player_frame(vendor_w, pose_c.world_pos, pose_c.right, pose_c.up, pose_c.forward)
        v_tgt = OnFootTarget(
            target_id='v:edge', category='vendor', kind='apex', name='Vendor', role='Apex',
            world_pos=vendor_w, local_xyz=lxyz_c, distance_m=dist_c, azimuth_deg=az_c, elevation_deg=el_c,
            floor_delta_m=0.0, has_exact_3d=True,
        )
        g_c1 = pf_c.compute_guidance(g_counter, pose_c, v_tgt)
        self.assertIsNotNone(g_c1)
        assert g_c1 is not None
        self.assertTrue(g_c1.using_navmesh)
        pose_c2 = OnFootPlayerPose(world_pos=(1.5, 0.0, 6.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        g_c2 = pf_c.compute_guidance(g_counter, pose_c2, v_tgt)
        self.assertIsNotNone(g_c2)
        assert g_c2 is not None
        self.assertLessEqual(dist3(g_c2.steer_target.world_pos, vendor_w), 0.1)

        # 4. PropNPC lateral bypass keeps committed side across small 0.1m lateral jitter
        #    (in reroute_navmesh_around_propnpc, perp=(-seg_z, seg_x) so +Z travel maps side=+1 to -X and side=-1 to +X)
        base_pose = OnFootPlayerPose(world_pos=(0.0, 0.0, 1.0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1))
        open_hall = _quad_poly((0, 0), ((-4.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 12.0), (-4.0, 0.0, 12.0)), ())
        g_open = _make_graph([open_hall])
        end_w = (0.0, 0.0, 10.0)
        end_tgt = OnFootTarget(
            target_id='t:open', category='terminal', kind='concourse_terminal', name='T',
            world_pos=end_w, local_xyz=(0.0, 0.0, 9.0), distance_m=9.0, azimuth_deg=0.0, has_exact_3d=True,
        )
        base_g = PathGuidance(
            using_navmesh=True, steer_target=end_tgt, waypoints_world=(end_w,),
            total_path_distance_m=9.0, next_waypoint_distance_m=9.0, next_waypoint_azimuth_deg=0.0,
            intermediate_waypoint_count=0, segment_cue='straight', is_detour=False, route_mode='navmesh',
        )
        bp_neg_x = reroute_navmesh_around_propnpc(
            g_open, base_pose, end_tgt, base_g, ((0.0, 0.0, 4.5, 0.45),), preferred_side=1,
        )
        self.assertIsNot(bp_neg_x, base_g)
        self.assertLess(bp_neg_x.waypoints_world[0][0], 0.0)
        # Small 0.1m jitter pushing NPC slightly toward -X must NOT flip committed -X bypass to +X!
        bp_neg_x_jitter = reroute_navmesh_around_propnpc(
            g_open, base_pose, end_tgt, base_g, ((-0.1, 0.0, 4.5, 0.45),), preferred_side=1,
        )
        self.assertIsNot(bp_neg_x_jitter, base_g)
        self.assertLess(bp_neg_x_jitter.waypoints_world[0][0], 0.0)
        # Opposite committed side (-1) stays on +X across +0.1m jitter!
        bp_pos_x = reroute_navmesh_around_propnpc(
            g_open, base_pose, end_tgt, base_g, ((0.1, 0.0, 4.5, 0.45),), preferred_side=-1,
        )
        self.assertIsNot(bp_pos_x, base_g)
        self.assertGreater(bp_pos_x.waypoints_world[0][0], 0.0)

    def test_segment_cue_sign_consistency_and_route_sign_inversion_guard(self) -> None:
        from elite_access.onfoot_guidance import classify_segment_cue
        from elite_access.onfoot_nav_solution import is_route_sign_inverted, should_use_route_direction
        from elite_access.onfoot_pathfinder import PathGuidance

        # Bug #6: active_az = +12 (right) with direct_az = +45 (farther right) must NEVER emit 'turn_left'!
        self.assertEqual(classify_segment_cue((0.0, 0.0, 0.0), (1.0, 0.0, 5.0), None, 12.0, 45.0, True), 'around_corner')
        self.assertEqual(classify_segment_cue((0.0, 0.0, 0.0), (-1.0, 0.0, 5.0), None, -12.0, 20.0, True), 'turn_left')
        self.assertEqual(classify_segment_cue((0.0, 0.0, 0.0), (1.0, 0.0, 5.0), None, 12.0, -20.0, True), 'turn_right')

        # Bug #5: 17.5 deg sign inversion (-10.5 direct vs +7.0 route) forces route direction in Home/End!
        self.assertTrue(is_route_sign_inverted(7.0, -10.5))
        tgt = OnFootTarget(target_id='t:1', category='vendor', kind='apex', name='V', distance_m=10.0, azimuth_deg=-10.5)
        g = PathGuidance(
            using_navmesh=True, steer_target=tgt, waypoints_world=((1.0, 0.0, 8.0),),
            total_path_distance_m=10.0, next_waypoint_distance_m=8.0, next_waypoint_azimuth_deg=7.0,
            intermediate_waypoint_count=0, segment_cue='straight', is_detour=False, route_mode='navmesh',
        )
        self.assertTrue(should_use_route_direction(g, tgt))


if __name__ == '__main__':
    unittest.main()
