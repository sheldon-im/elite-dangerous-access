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


if __name__ == '__main__':
    unittest.main()
