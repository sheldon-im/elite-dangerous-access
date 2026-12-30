"""Offline unit tests for read-only fPhysics 2.5D PhysicsNavGrid and PropNPC readers."""
from __future__ import annotations

import math
import struct
import unittest

from native.hubs.humanoid_state.constants import (
    COMP_ENTITY_IFACE_OFF,
    KNOWN_HUMANOID_RECIPES_BY_BUILD,
    POOL_SLAB_COUNT_OFF,
    POOL_STRIDE_OFF,
    POOL_TAIL_SLAB_OFF,
    POOL_TOTAL_COUNT_OFF,
    SLAB_FIRST_INST_OFF,
    SLAB_PREV_OFF,
    SLAB_SIZE_OFF,
)
from native.hubs.humanoid_state.physics_grid_reader import (
    PhysicsNavGridReader,
    is_ship_hull_collision_mask,
    keep_humanoid_collision_mask,
    rasterize_triangles_to_physics_grid,
    read_prop_npc_obstacles_in_packet,
)


def _quad_tris(
    p0: tuple[float, float, float],
    p1: tuple[float, float, float],
    p2: tuple[float, float, float],
    p3: tuple[float, float, float],
    allow_walk: bool,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]]:
    return [(p0, p1, p2, allow_walk), (p0, p2, p3, allow_walk)]


def _box_tris(
    x0: float, x1: float, y0: float, y1: float, z0: float, z1: float, allow_walk: bool,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]]:
    tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]] = []
    # 4 vertical walls + bottom + top
    tris += _quad_tris((x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), allow_walk)
    tris += _quad_tris((x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1), allow_walk)
    tris += _quad_tris((x0, y0, z0), (x0, y0, z1), (x0, y1, z1), (x0, y1, z0), allow_walk)
    tris += _quad_tris((x1, y0, z0), (x1, y0, z1), (x1, y1, z1), (x1, y1, z0), allow_walk)
    tris += _quad_tris((x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1), allow_walk)
    tris += _quad_tris((x0, y1, z0), (x1, y1, z0), (x1, y1, z1), (x0, y1, z1), allow_walk)
    return tris


def build_synthetic_hangar_grid(*, high_belly: bool = True, tilted: bool = False):
    """Build a deterministic synthetic Hangar PhysicsNavGrid with deck, stairs, railings, crate, and ship."""
    tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]] = []
    # Main Hangar floor: x in [-12..12], z in [-4..24], y = 0.0
    tris += _quad_tris((-12.0, 0.0, -4.0), (12.0, 0.0, -4.0), (12.0, 0.0, 24.0), (-12.0, 0.0, 24.0), True)
    # Upper elevator deck: x in [-10..10], z in [-10..-4], y = +2.0
    tris += _quad_tris((-10.0, 2.0, -10.0), (10.0, 2.0, -10.0), (10.0, 2.0, -4.0), (-10.0, 2.0, -4.0), True)
    # Staircase ramp descending from deck (z=-4, y=+2.0) to floor (z=0, y=0.0) across x in [-6..-2] (4m wide!)
    tris += _quad_tris((-6.0, 2.0, -4.0), (-2.0, 2.0, -4.0), (-2.0, 0.0, 0.0), (-6.0, 0.0, 0.0), True)
    # Left & right stair handrails at x=-6 and x=-2 (height +0.9m above stair slope)
    tris += _quad_tris((-6.0, 2.0, -4.0), (-6.0, 0.0, 0.0), (-6.0, 1.0, 0.0), (-6.0, 3.0, -4.0), True)
    tris += _quad_tris((-2.0, 2.0, -4.0), (-2.0, 0.0, 0.0), (-2.0, 1.0, 0.0), (-2.0, 3.0, -4.0), True)
    # Guard railing along rest of elevator deck edge at z=-4 (x in [-2..10] and [-10..-6])
    tris += _quad_tris((-2.0, 2.0, -4.0), (10.0, 2.0, -4.0), (10.0, 3.1, -4.0), (-2.0, 3.1, -4.0), True)
    tris += _quad_tris((-10.0, 2.0, -4.0), (-6.0, 2.0, -4.0), (-6.0, 3.1, -4.0), (-10.0, 3.1, -4.0), True)
    # Unreachable Hangar ceiling catwalk at y = +4.5m -> must be filtered out by flood-fill!
    tris += _quad_tris((-10.0, 4.5, -8.0), (10.0, 4.5, -8.0), (10.0, 4.5, 20.0), (-10.0, 4.5, 20.0), True)
    # Floor crate blocking x in [-5..-3], z in [5..7], y in [0..1.4]
    tris += _box_tris(-5.0, -3.0, 0.0, 1.4, 5.0, 7.0, True)

    # Parked ship hull (allow_walk=False -> roof never walkable; low belly blocks interior!)
    belly_y = 3.1 if high_belly else 1.1
    tris += _box_tris(-4.5, 4.5, belly_y, belly_y + 2.4, 11.0, 19.0, False)
    # Landing-gear struts at x=-3.5 and x=+3.5, z in [13..14.5] touching floor
    tris += _box_tris(-4.0, -3.0, 0.0, belly_y, 13.0, 14.5, False)
    tris += _box_tris(3.0, 4.0, 0.0, belly_y, 13.0, 14.5, False)

    if tilted:
        ang = math.radians(37.0)
        ca, sa = math.cos(ang), math.sin(ang)
        right_w = (ca, sa, 0.0)
        up_w = (-sa, ca, 0.0)
        fwd_w = (0.0, 0.0, 1.0)
        origin_w = (120.0, -45.0, 300.0)
    else:
        right_w = (1.0, 0.0, 0.0)
        up_w = (0.0, 1.0, 0.0)
        fwd_w = (0.0, 0.0, 1.0)
        origin_w = (0.0, 0.0, 0.0)

    return rasterize_triangles_to_physics_grid(
        tris,
        origin_world=origin_w,
        right_world=right_w,
        up_world=up_w,
        forward_world=fwd_w,
        x_lim=(-14.0, 14.0),
        z_lim=(-12.0, 26.0),
        y_lim=(-1.5, 5.0),
        seed_local=(0.0, 2.0, -7.0),
        cell_m=0.75,
        cache_key=('synthetic_hangar', high_belly, tilted),
    )


class PhysicsGridReaderTests(unittest.TestCase):
    def test_keep_humanoid_collision_mask_and_ship_hull_filter(self) -> None:
        from native.hubs.humanoid_state.physics_grid_reader import _is_plausible_array_ptr

        self.assertFalse(keep_humanoid_collision_mask(0x8))
        self.assertFalse(keep_humanoid_collision_mask(0x01110009))
        self.assertFalse(keep_humanoid_collision_mask(0x81110009))
        self.assertTrue(keep_humanoid_collision_mask(0x40400000))
        self.assertTrue(keep_humanoid_collision_mask(0x41400001))
        self.assertTrue(keep_humanoid_collision_mask(0x01110029))
        self.assertTrue(keep_humanoid_collision_mask(0x04510008))
        self.assertTrue(is_ship_hull_collision_mask(0x04510008))
        self.assertFalse(is_ship_hull_collision_mask(0x40400000))
        self.assertFalse(is_ship_hull_collision_mask(0x01110029))
        # uint16 TriMesh index arrays are 2/4-byte aligned (e.g. 0x24d74e78bc4), not 8-byte aligned!
        self.assertTrue(_is_plausible_array_ptr(0x24D74E78BC4))
        self.assertTrue(_is_plausible_array_ptr(0x24D74E9E99C))
        self.assertFalse(_is_plausible_array_ptr(0x24D74E78BC5))
        self.assertFalse(_is_plausible_array_ptr(0))

    def test_rasterize_hangar_stairs_crates_high_vs_low_ship_belly_and_tilted_frame(self) -> None:
        g_high = build_synthetic_hangar_grid(high_belly=True, tilted=True)
        self.assertIsNotNone(g_high)
        assert g_high is not None
        self.assertGreater(g_high.cell_count, 200)

        # Tilted Coriolis world <-> local round-trip accuracy
        sample_w = g_high.local_to_world((-4.0, 1.0, -2.0))
        back_l = g_high.world_to_local(sample_w)
        for a, b in zip(back_l, (-4.0, 1.0, -2.0)):
            self.assertAlmostEqual(a, b, delta=1e-4)

        # Unreachable ceiling at y=+4.5 must NOT exist in reachable cells
        self.assertLess(max(g_high.cells.values()), 2.5)

        # Staircase center (x=-4.0, z=-2.0, y~1.0) is walkable with positive railing clearance
        stair_mid = g_high.find_layer_in_column(
            int(math.floor(-4.0 / 0.75)), int(math.floor(-2.0 / 0.75)), 1.0, max_dy=0.75,
        )
        self.assertIsNotNone(stair_mid)
        assert stair_mid is not None
        self.assertGreaterEqual(g_high.clearance.get(stair_mid, 0.0), 0.75)

        # Floor crate center (x=-4.0, z=6.0) is blocked!
        crate_cell = g_high.find_layer_in_column(
            int(math.floor(-4.0 / 0.75)), int(math.floor(6.0 / 0.75)), 0.0, max_dy=0.65,
        )
        self.assertIsNone(crate_cell)

        # High Type-8 belly (3.1m headroom): center under ship (x=0.0, z=15.0) IS walkable!
        under_high = g_high.find_layer_in_column(
            int(math.floor(0.0 / 0.75)), int(math.floor(15.0 / 0.75)), 0.0, max_dy=0.65,
        )
        self.assertIsNotNone(under_high)
        # Landing-gear strut at x=-3.5, z=13.75 IS blocked!
        strut_cell = g_high.find_layer_in_column(
            int(math.floor(-3.5 / 0.75)), int(math.floor(13.75 / 0.75)), 0.0, max_dy=0.65,
        )
        self.assertIsNone(strut_cell)

        # Low Sidewinder/Eagle belly (1.1m headroom): interior under ship (x=0.0, z=15.0) MUST be blocked
        # AND its flat roof at y=3.5m MUST NOT become a walkable floor!
        g_low = build_synthetic_hangar_grid(high_belly=False, tilted=False)
        self.assertIsNotNone(g_low)
        assert g_low is not None
        under_low = g_low.find_layer_in_column(
            int(math.floor(0.0 / 0.75)), int(math.floor(15.0 / 0.75)), 0.0, max_dy=0.65,
        )
        self.assertIsNone(under_low)
        self.assertNotIn((int(math.floor(0.0 / 0.75)), int(math.floor(15.0 / 0.75))), g_low.col_layers)

    def test_physics_grid_reader_fails_closed_on_unknown_build(self) -> None:
        class _FakeSession:
            build_id = 'unknown_build_sha256'
            module_base = 0x7FF600000000
            closed = False
            connection_failed = False
            packet_id = None
            game = {'pid': 123, 'creation': '1'}

            def module_read(self, _rva: int, _size: int) -> bytes:
                raise AssertionError('Unknown build must fail closed before reading memory')

        reader = PhysicsNavGridReader()
        res = reader.read_physics_grid(
            _FakeSession(),
            {'pid': 123, 'creation': '1', 'build_id': 'unknown_build_sha256'},
            origin_world=(0.0, 0.0, 0.0),
            right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0),
            forward_world=(0.0, 0.0, 1.0),
            zone='hangar',
        )
        self.assertIsNone(res)

    def test_fails_closed_when_physics_layout_is_none(self) -> None:
        from dataclasses import replace
        from unittest import mock

        bid = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))
        partial_recipe = replace(KNOWN_HUMANOID_RECIPES_BY_BUILD[bid], physics_layout=None)

        class _FakeSession:
            build_id = bid
            module_base = 0x7FF600000000
            closed = False
            connection_failed = False
            packet_id = None
            game = {'pid': 123, 'creation': '1'}

            def module_read(self, _rva: int, _size: int) -> bytes:
                raise AssertionError('Missing physics_layout must fail closed before reading memory')

        with mock.patch('native.hubs.humanoid_state.physics_grid_reader.resolve_humanoid_recipe', return_value=partial_recipe):
            reader = PhysicsNavGridReader()
            self.assertIsNone(reader.read_physics_grid(
                _FakeSession(),
                {'pid': 123, 'creation': '1', 'build_id': bid},
                origin_world=(0.0, 0.0, 0.0),
                right_world=(1.0, 0.0, 0.0),
                up_world=(0.0, 1.0, 0.0),
                forward_world=(0.0, 0.0, 1.0),
                zone='hangar',
            ))
            self.assertEqual(read_prop_npc_obstacles_in_packet(
                _FakeSession(),
                0x7FF600000000,
                partial_recipe,
                tid_xform=1,
                player_ent=0x1000,
                player_pos=(0.0, 0.0, 0.0),
                player_up=(0.0, 1.0, 0.0),
            ), ())

    def test_8conn_chamfer_inner_corner_and_boarding_sanctuary(self) -> None:
        # L-shaped walkable deck around an inner wall corner at x>=2.0, z>=2.0 (cell_m=1.0).
        # Walkable cells: x in [0..5), z in [0..2) plus x in [0..2), z in [2..5).
        # Cell (1, 1) has all 4 cardinal neighbors walkable, ONLY diagonal (2, 2) blocked!
        tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]] = []
        tris += _quad_tris((0.0, 0.0, 0.0), (5.0, 0.0, 0.0), (5.0, 0.0, 2.0), (0.0, 0.0, 2.0), True)
        tris += _quad_tris((0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 5.0), (0.0, 0.0, 5.0), True)
        grid = rasterize_triangles_to_physics_grid(
            tris,
            origin_world=(0.0, 0.0, 0.0),
            right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0),
            forward_world=(0.0, 0.0, 1.0),
            x_lim=(-1.0, 6.0),
            z_lim=(-1.0, 6.0),
            y_lim=(-1.0, 2.0),
            seed_local=(1.5, 0.0, 1.5),
            cell_m=1.0,
        )
        self.assertIsNotNone(grid)
        assert grid is not None
        # Old 4-connected BFS gave clearance=1.0m at (1, 1); 8-neighbor seeding gives 0.5*(sqrt(2)-1)*1.0 = ~0.207m!
        c11 = grid.find_layer_in_column(1, 1, 0.0)
        self.assertIsNotNone(c11)
        assert c11 is not None
        self.assertAlmostEqual(grid.clearance[c11], 0.5 * (math.sqrt(2.0) - 1.0), delta=0.02)

        # Low-belly ship (1.1m headroom) with 1.5m Boarding Sanctuary at (0.0, 0.0, 11.5):
        # sanctuary cells remain walkable and connected to open floor even under low ship belly!
        hangar_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]] = []
        hangar_tris += _quad_tris((-8.0, 0.0, 0.0), (8.0, 0.0, 0.0), (8.0, 0.0, 20.0), (-8.0, 0.0, 20.0), True)
        hangar_tris += _box_tris(-4.5, 4.5, 1.1, 3.5, 11.0, 19.0, False)
        g_sanc = rasterize_triangles_to_physics_grid(
            hangar_tris,
            origin_world=(0.0, 0.0, 0.0),
            right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0),
            forward_world=(0.0, 0.0, 1.0),
            x_lim=(-9.0, 9.0),
            z_lim=(-1.0, 21.0),
            y_lim=(-1.0, 4.0),
            seed_local=(0.0, 0.0, 2.0),
            cell_m=0.50,
            sanctuary_points_local=((0.0, 0.0, 11.5),),
            sanctuary_radius_m=1.50,
        )
        self.assertIsNotNone(g_sanc)
        assert g_sanc is not None
        ring_cell = g_sanc.find_layer_in_column(int(math.floor(0.0 / 0.5)), int(math.floor(11.5 / 0.5)), 0.0)
        self.assertIsNotNone(ring_cell)

    def test_single_flight_async_rasterization_and_stale_cancellation(self) -> None:
        from unittest import mock

        bid = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))
        recipe = KNOWN_HUMANOID_RECIPES_BY_BUILD[bid]
        mb = 0x7FF600000000
        # Build minimal fake PhysicsWorld + Scene + 1 TriMesh floor quad
        pw_tail = 0x20000000
        pw_addr = pw_tail + SLAB_FIRST_INST_OFF
        scene_ptr = 0x21000000
        body_ptr = 0x22000000
        shape_ptr = 0x23000000
        geom_ptr = 0x24000000
        verts_ptr = 0x25000000
        idx_ptr = 0x26000000

        pw_hdr = bytearray(0x80)
        struct.pack_into('<Q', pw_hdr, POOL_TAIL_SLAB_OFF, pw_tail)
        pw_obj = bytearray(recipe.physics_scene_offset + 8)
        struct.pack_into('<Q', pw_obj, 0, mb + recipe.physics_world_vtable_rva)
        struct.pack_into('<Q', pw_obj, recipe.physics_scene_offset, scene_ptr)

        scene_sz = max(recipe.physics_scene_body_list_offset, recipe.physics_scene_body_sentinel_offset) + 0x10
        scene_obj = bytearray(scene_sz)
        struct.pack_into('<Q', scene_obj, 0, mb + recipe.physics_scene_vtable_rva)
        struct.pack_into('<Q', scene_obj, recipe.physics_scene_body_list_offset, body_ptr)
        sentinel = scene_ptr + recipe.physics_scene_body_sentinel_offset

        body_obj = bytearray(0xE0)
        struct.pack_into('<Q', body_obj, 0, mb + recipe.physics_body_vtables[0])
        struct.pack_into('<Q', body_obj, 0x10, sentinel)
        struct.pack_into('<Q', body_obj, 0x38, shape_ptr)
        struct.pack_into('<3f', body_obj, 0x40, -10.0, -1.0, -10.0)
        struct.pack_into('<3f', body_obj, 0x50, 10.0, 1.0, 10.0)
        struct.pack_into('<Q', body_obj, 0x80, 0x40400000)
        struct.pack_into('<16f', body_obj, 0x90, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)

        shape_obj = bytearray(0x80)
        struct.pack_into('<Q', shape_obj, 0, mb + recipe.physics_trimesh_shape_vtable_rva)
        struct.pack_into('<Q', shape_obj, 0x20, geom_ptr)

        geom_obj = bytearray(0x58)
        struct.pack_into('<QQ', geom_obj, 0, 4, 2)
        struct.pack_into('<QQ', geom_obj, 0x40, verts_ptr, idx_ptr)

        v_obj = struct.pack('<12f', -8.0, 0.0, -8.0, 8.0, 0.0, -8.0, 8.0, 0.0, 8.0, -8.0, 0.0, 8.0)
        i_obj = struct.pack('<6H', 0, 1, 2, 0, 2, 3)

        mem = {
            pw_addr: bytes(pw_obj),
            scene_ptr: bytes(scene_obj),
            body_ptr: bytes(body_obj),
            shape_ptr: bytes(shape_obj),
            geom_ptr: bytes(geom_obj),
            verts_ptr: v_obj,
            idx_ptr: i_obj,
        }

        class _PhysSession:
            build_id = bid
            module_base = mb
            closed = False
            connection_failed = False
            packet_id = None
            game = {'pid': 99, 'creation': '1'}

            def begin(self, *_args, **_kwargs) -> None:
                self.packet_id = 1

            def end(self) -> None:
                self.packet_id = None

            def discard(self) -> None:
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                if rva == recipe.physics_world_pool_rva:
                    return bytes(pw_hdr[:size])
                return b'\x00' * size

            def read(self, addr: int, size: int, *_args) -> bytes:
                for base, blob in mem.items():
                    if base <= addr and addr + size <= base + len(blob):
                        rel = addr - base
                        return blob[rel:rel + size]
                return b''

        sess = _PhysSession()
        game = {'pid': 99, 'creation': '1', 'build_id': bid}
        reader = PhysicsNavGridReader()
        # 1. Async call returns None immediately without blocking, launches single-flight worker
        g0 = reader.read_physics_grid(
            sess, game,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            zone='hangar', sync=False,
        )
        self.assertIsNone(g0)
        # Wait for worker completion, then next poll returns cached grid immediately!
        waited = reader.wait_pending_job(timeout_s=2.0)
        self.assertIsNotNone(waited)
        g1 = reader.read_physics_grid(
            sess, game,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            zone='hangar', sync=False,
        )
        self.assertIsNotNone(g1)
        assert g1 is not None
        self.assertAlmostEqual(g1.cell_m, 0.50, places=2)

        # 2. Stale job cancellation on zone change / invalidate
        import threading
        entered = threading.Event()
        release = threading.Event()
        orig_rast = rasterize_triangles_to_physics_grid

        def _slow_rast(*args, **kwargs):
            entered.set()
            release.wait(timeout=1.5)
            return orig_rast(*args, **kwargs)

        reader.invalidate()
        with mock.patch('native.hubs.humanoid_state.physics_grid_reader.rasterize_triangles_to_physics_grid', side_effect=_slow_rast):
            self.assertIsNone(reader.read_physics_grid(
                sess, game,
                origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
                up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
                zone='hangar', sync=False,
            ))
            self.assertTrue(entered.wait(timeout=1.0))
            self.assertTrue(reader.is_raster_in_flight())
            reader.invalidate()
            self.assertFalse(reader.is_raster_in_flight())
            release.set()
            reader.wait_pending_job(timeout_s=1.0)
            self.assertIsNone(reader.cached_grid())

    def test_prop_npc_obstacles_reader_reads_radius_and_filters_range(self) -> None:
        from unittest import mock

        bid = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))
        recipe = KNOWN_HUMANOID_RECIPES_BY_BUILD[bid]
        mb = 0x7FF600000000
        slab_addr = 0x20000000
        stride = 0xF8

        # Build pool header + 1 slab containing 4 PropNPCs:
        #   0: valid NPC 4m ahead (radius 0.50)
        #   1: duplicate NPC 0.07m away from #0 (deduplicated)
        #   2: other-floor NPC +6m up (filtered out)
        #   3: player's own entity interface (skipped!)
        pool_hdr = bytearray(0x80)
        struct.pack_into('<Q', pool_hdr, POOL_TAIL_SLAB_OFF, slab_addr)
        struct.pack_into('<I', pool_hdr, POOL_SLAB_COUNT_OFF, 1)
        struct.pack_into('<I', pool_hdr, POOL_TOTAL_COUNT_OFF, 4)
        struct.pack_into('<I', pool_hdr, POOL_STRIDE_OFF, stride)

        slab = bytearray(SLAB_FIRST_INST_OFF + 4 * stride)
        struct.pack_into('<Q', slab, SLAB_PREV_OFF, 0)
        struct.pack_into('<Q', slab, SLAB_SIZE_OFF, len(slab))

        player_iface = 0x30004030
        ent_positions = {
            0x30001030: (0.0, 0.0, 4.0),
            0x30002030: (0.05, 0.0, 4.05),
            0x30003030: (0.0, 6.0, 3.0),
            player_iface: (0.0, 0.0, 1.5),
        }
        for i, e_iface in enumerate(ent_positions):
            off = SLAB_FIRST_INST_OFF + i * stride
            struct.pack_into('<Q', slab, off, mb + recipe.prop_npc_obstacle_vtable_rva)
            struct.pack_into('<Q', slab, off + COMP_ENTITY_IFACE_OFF, e_iface)
            struct.pack_into('<f', slab, off + recipe.prop_npc_obstacle_radius_offset, 0.50)

        slab_bytes = bytes(slab)

        class _MemSession:
            def module_read(self, rva: int, size: int) -> bytes:
                if rva == recipe.prop_npc_obstacle_pool_rva:
                    return bytes(pool_hdr[:size])
                return b'\x00' * size

            def read(self, addr: int, size: int, *_args) -> bytes:
                if slab_addr <= addr < slab_addr + len(slab_bytes):
                    rel = addr - slab_addr
                    return slab_bytes[rel:rel + size]
                return b''

        def _fake_xform(_sess, _mb, ent_iface, _tid, _rec):
            pos = ent_positions.get(ent_iface)
            if pos is None:
                return None
            return ('static', pos, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))

        with mock.patch('native.hubs.humanoid_state.physics_grid_reader.resolve_entity_xform', side_effect=_fake_xform):
            obs = read_prop_npc_obstacles_in_packet(
                _MemSession(),
                mb,
                recipe,
                tid_xform=77,
                player_ent=player_iface,
                player_pos=(0.0, 0.0, 0.0),
                player_up=(0.0, 1.0, 0.0),
            )
        self.assertEqual(len(obs), 1)
        self.assertAlmostEqual(obs[0][0], 0.0, delta=0.05)
        self.assertAlmostEqual(obs[0][2], 4.0, delta=0.05)
        self.assertAlmostEqual(obs[0][3], 0.50, delta=0.01)

    def test_packet_validation_failure_discards_and_does_not_commit(self) -> None:
        bid = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))
        recipe = KNOWN_HUMANOID_RECIPES_BY_BUILD[bid]
        mb = 0x7FF600000000
        pw_tail = 0x20000000
        pw_addr = pw_tail + SLAB_FIRST_INST_OFF
        scene_ptr = 0x21000000
        body_ptr = 0x22000000
        shape_ptr = 0x23000000
        geom_ptr = 0x24000000
        verts_ptr = 0x25000000
        idx_ptr = 0x26000000

        pw_hdr = bytearray(0x80)
        struct.pack_into('<Q', pw_hdr, POOL_TAIL_SLAB_OFF, pw_tail)
        pw_obj = bytearray(recipe.physics_scene_offset + 8)
        struct.pack_into('<Q', pw_obj, 0, mb + recipe.physics_world_vtable_rva)
        struct.pack_into('<Q', pw_obj, recipe.physics_scene_offset, scene_ptr)
        scene_sz = max(recipe.physics_scene_body_list_offset, recipe.physics_scene_body_sentinel_offset) + 0x10
        scene_obj = bytearray(scene_sz)
        struct.pack_into('<Q', scene_obj, 0, mb + recipe.physics_scene_vtable_rva)
        struct.pack_into('<Q', scene_obj, recipe.physics_scene_body_list_offset, body_ptr)
        sentinel = scene_ptr + recipe.physics_scene_body_sentinel_offset

        body_obj = bytearray(0xE0)
        struct.pack_into('<Q', body_obj, 0, mb + recipe.physics_body_vtables[0])
        struct.pack_into('<Q', body_obj, 0x10, sentinel)
        struct.pack_into('<Q', body_obj, 0x38, shape_ptr)
        struct.pack_into('<3f', body_obj, 0x40, -10.0, -1.0, -10.0)
        struct.pack_into('<3f', body_obj, 0x50, 10.0, 1.0, 10.0)
        struct.pack_into('<Q', body_obj, 0x80, 0x40400000)
        struct.pack_into('<16f', body_obj, 0x90, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)

        shape_obj = bytearray(0x80)
        struct.pack_into('<Q', shape_obj, 0, mb + recipe.physics_trimesh_shape_vtable_rva)
        struct.pack_into('<Q', shape_obj, 0x20, geom_ptr)
        geom_obj = bytearray(0x58)
        struct.pack_into('<QQ', geom_obj, 0, 4, 2)
        struct.pack_into('<QQ', geom_obj, 0x40, verts_ptr, idx_ptr)
        v_obj = struct.pack('<12f', -8.0, 0.0, -8.0, 8.0, 0.0, -8.0, 8.0, 0.0, 8.0, -8.0, 0.0, 8.0)
        i_obj = struct.pack('<6H', 0, 1, 2, 0, 2, 3)

        mem = {
            pw_addr: bytes(pw_obj),
            scene_ptr: bytes(scene_obj),
            body_ptr: bytes(body_obj),
            shape_ptr: bytes(shape_obj),
            geom_ptr: bytes(geom_obj),
            verts_ptr: v_obj,
            idx_ptr: i_obj,
        }

        class _ValidatingSession:
            build_id = bid
            module_base = mb
            closed = False
            connection_failed = False
            packet_id = None
            game = {'pid': 99, 'creation': '1'}

            def __init__(self, fail_on_calls: set[int]) -> None:
                self.begin_calls = 0
                self.discard_calls = 0
                self.fail_on_calls = fail_on_calls

            def begin(self, *_args, **_kwargs) -> None:
                self.begin_calls += 1
                self.packet_id = self.begin_calls

            def end_retry(self) -> dict[str, bool]:
                pid_now = self.packet_id
                self.packet_id = None
                return {'validated': pid_now not in self.fail_on_calls}

            def discard(self) -> None:
                self.discard_calls += 1
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                if rva == recipe.physics_world_pool_rva:
                    return bytes(pw_hdr[:size])
                return b'\x00' * size

            def read(self, addr: int, size: int, *_args) -> bytes:
                for base, blob in mem.items():
                    if base <= addr and addr + size <= base + len(blob):
                        rel = addr - base
                        return blob[rel:rel + size]
                return b''

        game = {'pid': 99, 'creation': '1', 'build_id': bid}
        # Fail Step 1 (packet 1) -> must abort immediately without touching Step 2.
        s1 = _ValidatingSession({1})
        r1 = PhysicsNavGridReader()
        self.assertIsNone(r1.read_physics_grid(
            s1, game,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            zone='hangar', sync=True,
        ))
        self.assertEqual(s1.begin_calls, 1)

        # Fail Step 4 (packet 4) -> must discard vertex/index buffers and fail closed.
        s4 = _ValidatingSession({4})
        r4 = PhysicsNavGridReader()
        self.assertIsNone(r4.read_physics_grid(
            s4, game,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            zone='hangar', sync=True,
        ))

        # Transient validation failure on Step 2 (packet 2) retries cleanly and succeeds!
        s2_retry = _ValidatingSession({2})
        r2 = PhysicsNavGridReader()
        grid = r2.read_physics_grid(
            s2_retry, game,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            zone='hangar', sync=True,
        )
        self.assertIsNotNone(grid)
        self.assertGreaterEqual(s2_retry.begin_calls, 5)

    def test_nan_inf_huge_coords_and_corrupt_mesh_skip_without_hang_or_crash(self) -> None:
        # 1. Non-finite inputs fail closed without raising or hanging.
        grid = build_synthetic_hangar_grid(high_belly=True, tilted=False)
        self.assertIsNotNone(grid)
        assert grid is not None
        self.assertIsNone(grid.find_nearest_cell((float('nan'), 0.0, 0.0)))
        self.assertIsNone(grid.find_nearest_cell((0.0, float('inf'), 0.0)))

        base_floor = _quad_tris((-6.0, 0.0, -6.0), (6.0, 0.0, -6.0), (6.0, 0.0, 6.0), (-6.0, 0.0, 6.0), True)
        self.assertIsNone(rasterize_triangles_to_physics_grid(
            base_floor,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            x_lim=(float('nan'), 10.0), z_lim=(-10.0, 10.0), y_lim=(-2.0, 2.0),
        ))
        self.assertIsNone(rasterize_triangles_to_physics_grid(
            base_floor,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            x_lim=(-1e6, 1e6), z_lim=(-10.0, 10.0), y_lim=(-2.0, 2.0),
        ))
        self.assertIsNone(rasterize_triangles_to_physics_grid(
            base_floor,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            x_lim=(-10.0, 10.0), z_lim=(-10.0, 10.0), y_lim=(-2.0, 2.0),
            seed_local=(0.0, float('inf'), 0.0),
        ))

        # 2. Corrupt NaN triangle + huge finite steep wall crossing ROI rasterizes fast & blocks wall line.
        mixed_tris = list(base_floor)
        mixed_tris.append(((float('nan'), 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), True))
        mixed_tris.append(((-80000.0, 0.0, 0.0), (80000.0, 0.0, 0.0), (0.0, 1.0, 0.0), True))
        g_mixed = rasterize_triangles_to_physics_grid(
            mixed_tris,
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            x_lim=(-8.0, 8.0), z_lim=(-8.0, 8.0), y_lim=(-2.0, 3.0),
            seed_local=(0.0, 0.0, 3.0), cell_m=0.5,
        )
        self.assertIsNotNone(g_mixed)
        assert g_mixed is not None
        # Steep wall at z=0 blocks cell (0, 0), while open floor at z=3 remains walkable.
        self.assertIsNone(g_mixed.find_layer_in_column(0, 0, 0.0))
        self.assertIsNotNone(g_mixed.find_layer_in_column(0, int(math.floor(3.0 / 0.5)), 0.0))

        # 3. Step 4 skips corrupt NaN/huge vertices & matrices without aborting the valid Hangar floor.
        bid = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))
        recipe = KNOWN_HUMANOID_RECIPES_BY_BUILD[bid]
        mb = 0x7FF600000000
        pw_tail = 0x20000000
        pw_addr = pw_tail + SLAB_FIRST_INST_OFF
        scene_ptr = 0x21000000
        body_bad = 0x22000000
        body_good = 0x22001000
        shape_bad = 0x23000000
        shape_good = 0x23001000
        geom_bad = 0x24000000
        geom_good = 0x24001000
        v_bad_ptr = 0x25000000
        i_bad_ptr = 0x26000000
        v_good_ptr = 0x25001000
        i_good_ptr = 0x26001000

        pw_hdr = bytearray(0x80)
        struct.pack_into('<Q', pw_hdr, POOL_TAIL_SLAB_OFF, pw_tail)
        pw_obj = bytearray(recipe.physics_scene_offset + 8)
        struct.pack_into('<Q', pw_obj, 0, mb + recipe.physics_world_vtable_rva)
        struct.pack_into('<Q', pw_obj, recipe.physics_scene_offset, scene_ptr)
        scene_sz = max(recipe.physics_scene_body_list_offset, recipe.physics_scene_body_sentinel_offset) + 0x10
        scene_obj = bytearray(scene_sz)
        struct.pack_into('<Q', scene_obj, 0, mb + recipe.physics_scene_vtable_rva)
        struct.pack_into('<Q', scene_obj, recipe.physics_scene_body_list_offset, body_bad)
        sentinel = scene_ptr + recipe.physics_scene_body_sentinel_offset

        b_bad_bytes = bytearray(0xE0)
        struct.pack_into('<Q', b_bad_bytes, 0, mb + recipe.physics_body_vtables[0])
        struct.pack_into('<Q', b_bad_bytes, 0x10, body_good)
        struct.pack_into('<Q', b_bad_bytes, 0x38, shape_bad)
        struct.pack_into('<3f', b_bad_bytes, 0x40, -10.0, -1.0, -10.0)
        struct.pack_into('<3f', b_bad_bytes, 0x50, 10.0, 1.0, 10.0)
        struct.pack_into('<Q', b_bad_bytes, 0x80, 0x40400000)
        struct.pack_into('<16f', b_bad_bytes, 0x90, float('nan'), 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)

        b_good_bytes = bytearray(0xE0)
        struct.pack_into('<Q', b_good_bytes, 0, mb + recipe.physics_body_vtables[0])
        struct.pack_into('<Q', b_good_bytes, 0x10, sentinel)
        struct.pack_into('<Q', b_good_bytes, 0x38, shape_good)
        struct.pack_into('<3f', b_good_bytes, 0x40, -10.0, -1.0, -10.0)
        struct.pack_into('<3f', b_good_bytes, 0x50, 10.0, 1.0, 10.0)
        struct.pack_into('<Q', b_good_bytes, 0x80, 0x40400000)
        struct.pack_into('<16f', b_good_bytes, 0x90, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)

        s_bad_bytes = bytearray(0x80)
        struct.pack_into('<Q', s_bad_bytes, 0, mb + recipe.physics_trimesh_shape_vtable_rva)
        struct.pack_into('<Q', s_bad_bytes, 0x20, geom_bad)
        s_good_bytes = bytearray(0x80)
        struct.pack_into('<Q', s_good_bytes, 0, mb + recipe.physics_trimesh_shape_vtable_rva)
        struct.pack_into('<Q', s_good_bytes, 0x20, geom_good)

        g_bad_bytes = bytearray(0x58)
        struct.pack_into('<QQ', g_bad_bytes, 0, 3, 1)
        struct.pack_into('<QQ', g_bad_bytes, 0x40, v_bad_ptr, i_bad_ptr)
        # Good mesh has 4 valid floor vertices + 1 corrupt vertex (v4 = 2e6)
        g_good_bytes = bytearray(0x58)
        struct.pack_into('<QQ', g_good_bytes, 0, 5, 3)
        struct.pack_into('<QQ', g_good_bytes, 0x40, v_good_ptr, i_good_ptr)

        v_good = struct.pack(
            '<15f',
            -8.0, 0.0, -8.0,
            8.0, 0.0, -8.0,
            8.0, 0.0, 8.0,
            -8.0, 0.0, 8.0,
            2.0e6, float('nan'), 0.0,
        )
        i_good = struct.pack('<9H', 0, 1, 2, 0, 2, 3, 0, 1, 4)

        mem = {
            pw_addr: bytes(pw_obj),
            scene_ptr: bytes(scene_obj),
            body_bad: bytes(b_bad_bytes),
            body_good: bytes(b_good_bytes),
            shape_bad: bytes(s_bad_bytes),
            shape_good: bytes(s_good_bytes),
            geom_bad: bytes(g_bad_bytes),
            geom_good: bytes(g_good_bytes),
            v_bad_ptr: struct.pack('<9f', 0, 0, 0, 1, 0, 0, 0, 0, 1),
            i_bad_ptr: struct.pack('<3H', 0, 1, 2),
            v_good_ptr: v_good,
            i_good_ptr: i_good,
        }

        class _CorruptMeshSession:
            build_id = bid
            module_base = mb
            closed = False
            connection_failed = False
            packet_id = None
            game = {'pid': 99, 'creation': '1'}

            def begin(self, *_a, **_k) -> None:
                self.packet_id = 1

            def end_retry(self) -> dict[str, bool]:
                self.packet_id = None
                return {'validated': True}

            def discard(self) -> None:
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                if rva == recipe.physics_world_pool_rva:
                    return bytes(pw_hdr[:size])
                return b'\x00' * size

            def read(self, addr: int, size: int, *_a) -> bytes:
                for base, blob in mem.items():
                    if base <= addr and addr + size <= base + len(blob):
                        rel = addr - base
                        return blob[rel:rel + size]
                return b''

        reader = PhysicsNavGridReader()
        res_grid = reader.read_physics_grid(
            _CorruptMeshSession(),
            {'pid': 99, 'creation': '1', 'build_id': bid},
            origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
            up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
            zone='hangar', sync=True,
        )
        self.assertIsNotNone(res_grid)

    def test_failed_async_physics_job_does_not_respawn_and_clears_pending(self) -> None:
        from unittest import mock

        bid = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))
        recipe = KNOWN_HUMANOID_RECIPES_BY_BUILD[bid]
        mb = 0x7FF600000000
        pw_tail = 0x20000000
        pw_addr = pw_tail + SLAB_FIRST_INST_OFF
        scene_ptr = 0x21000000
        body_ptr = 0x22000000
        shape_ptr = 0x23000000
        geom_ptr = 0x24000000
        verts_ptr = 0x25000000
        idx_ptr = 0x26000000

        pw_hdr = bytearray(0x80)
        struct.pack_into('<Q', pw_hdr, POOL_TAIL_SLAB_OFF, pw_tail)
        pw_obj = bytearray(recipe.physics_scene_offset + 8)
        struct.pack_into('<Q', pw_obj, 0, mb + recipe.physics_world_vtable_rva)
        struct.pack_into('<Q', pw_obj, recipe.physics_scene_offset, scene_ptr)
        scene_sz = max(recipe.physics_scene_body_list_offset, recipe.physics_scene_body_sentinel_offset) + 0x10
        scene_obj = bytearray(scene_sz)
        struct.pack_into('<Q', scene_obj, 0, mb + recipe.physics_scene_vtable_rva)
        struct.pack_into('<Q', scene_obj, recipe.physics_scene_body_list_offset, body_ptr)
        sentinel = scene_ptr + recipe.physics_scene_body_sentinel_offset

        body_obj = bytearray(0xE0)
        struct.pack_into('<Q', body_obj, 0, mb + recipe.physics_body_vtables[0])
        struct.pack_into('<Q', body_obj, 0x10, sentinel)
        struct.pack_into('<Q', body_obj, 0x38, shape_ptr)
        struct.pack_into('<3f', body_obj, 0x40, -10.0, -1.0, -10.0)
        struct.pack_into('<3f', body_obj, 0x50, 10.0, 1.0, 10.0)
        struct.pack_into('<Q', body_obj, 0x80, 0x40400000)
        struct.pack_into('<16f', body_obj, 0x90, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)

        shape_obj = bytearray(0x80)
        struct.pack_into('<Q', shape_obj, 0, mb + recipe.physics_trimesh_shape_vtable_rva)
        struct.pack_into('<Q', shape_obj, 0x20, geom_ptr)
        geom_obj = bytearray(0x58)
        struct.pack_into('<QQ', geom_obj, 0, 4, 2)
        struct.pack_into('<QQ', geom_obj, 0x40, verts_ptr, idx_ptr)
        v_obj = struct.pack('<12f', -8.0, 0.0, -8.0, 8.0, 0.0, -8.0, 8.0, 0.0, 8.0, -8.0, 0.0, 8.0)
        i_obj = struct.pack('<6H', 0, 1, 2, 0, 2, 3)

        mem = {
            pw_addr: bytes(pw_obj),
            scene_ptr: bytes(scene_obj),
            body_ptr: bytes(body_obj),
            shape_ptr: bytes(shape_obj),
            geom_ptr: bytes(geom_obj),
            verts_ptr: v_obj,
            idx_ptr: i_obj,
        }

        class _CountingSession:
            build_id = bid
            module_base = mb
            closed = False
            connection_failed = False
            packet_id = None
            game = {'pid': 99, 'creation': '1'}

            def __init__(self) -> None:
                self.begin_calls = 0

            def begin(self, *_a, **_k) -> None:
                self.begin_calls += 1
                self.packet_id = 1

            def end_retry(self) -> dict[str, bool]:
                self.packet_id = None
                return {'validated': True}

            def discard(self) -> None:
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                if rva == recipe.physics_world_pool_rva:
                    return bytes(pw_hdr[:size])
                return b'\x00' * size

            def read(self, addr: int, size: int, *_a) -> bytes:
                for base, blob in mem.items():
                    if base <= addr and addr + size <= base + len(blob):
                        rel = addr - base
                        return blob[rel:rel + size]
                return b''

        sess = _CountingSession()
        game = {'pid': 99, 'creation': '1', 'build_id': bid}
        reader = PhysicsNavGridReader()
        with mock.patch(
            'native.hubs.humanoid_state.physics_grid_reader.rasterize_triangles_to_physics_grid',
            return_value=None,
        ) as rast_mock:
            # First poll spawns 1 async worker.
            self.assertIsNone(reader.read_physics_grid(
                sess, game,
                origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
                up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
                zone='hangar', sync=False,
            ))
            with reader._lock:
                worker = reader._job_thread
            if worker is not None:
                worker.join(timeout=2.0)
            self.assertTrue(reader.has_pending_job())
            calls_before = sess.begin_calls

            # Second poll pops failed result, clears pending state, and does NOT respawn worker.
            self.assertIsNone(reader.read_physics_grid(
                sess, game,
                origin_world=(0.0, 0.0, 0.0), right_world=(1.0, 0.0, 0.0),
                up_world=(0.0, 1.0, 0.0), forward_world=(0.0, 0.0, 1.0),
                zone='hangar', sync=False,
            ))
            self.assertFalse(reader.has_pending_job())
            self.assertEqual(rast_mock.call_count, 1)
            # Only Step 1 scene probe ran on the second poll (no Steps 2-4 respawn).
            self.assertEqual(sess.begin_calls - calls_before, 1)

    def test_native_status_bridge_fails_closed_on_build_id_mismatch(self) -> None:
        from native.core.status import KNOWN_STATUS_PROFILES_BY_BUILD, NativeStatusBridge

        bid = next(iter(KNOWN_STATUS_PROFILES_BY_BUILD))

        class _MismatchSession:
            build_id = bid
            module_base = 0x7FF600000000

            def module_batch(self, *_a):
                raise AssertionError('Build ID mismatch must fail closed before reading memory')

        bridge = NativeStatusBridge()
        bridge._cached_ident = (bid, 1, '1', 0x7FF600000000)
        bridge._status_mgr = 0x123456
        self.assertIsNone(bridge._resolve(
            _MismatchSession(),
            {'pid': 1, 'creation': '1', 'build_id': 'different_build_id'},
        ))
        self.assertIsNone(bridge._cached_ident)
        self.assertEqual(bridge._status_mgr, 0)


if __name__ == '__main__':
    unittest.main()
