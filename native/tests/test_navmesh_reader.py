"""Offline unit tests for native.humanoid_state.navmesh_reader (Detour v7 DNAV parsing, cache reuse, fail-closed)."""
from __future__ import annotations

import math
import struct
import unittest

from native.hubs.humanoid_state import (
    DetourNavMeshReader,
    KNOWN_HUMANOID_RECIPES_BY_BUILD,
    parse_detour_tile_blob,
)
from native.hubs.humanoid_state.navmesh_reader import (
    DT_LINK_SIZE,
    DT_MESH_HEADER_SIZE,
    DT_MESH_TILE_SIZE,
    DT_NAVMESH_MAGIC,
    DT_NAVMESH_VERSION,
    DT_NULL_LINK,
    DT_POLY_BITS,
    DT_POLY_SIZE,
)
from native.tests.test_humanoid_state_hub import _FakeMemSession

BUILD_ID = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))


def _build_dnav_tile_blob(
    tile_idx: int,
    verts: list[tuple[float, float, float]],
    polys: list[tuple[list[int], list[tuple[int, int, int]]]],  # (vert_indices, [(dst_tile, dst_poly, edge_idx)])
    *,
    magic: int = DT_NAVMESH_MAGIC,
    version: int = DT_NAVMESH_VERSION,
    base_addr: int = 0x25000000000,
) -> tuple[bytes, int, int, int]:
    """Pack a valid Frontier Detour v7 tile blob; returns (blob, p_verts, p_polys, p_links)."""
    all_links: list[tuple[int, int, int]] = []  # (ref, next_link, edge)
    poly_first_links: list[int] = []
    for _vidx, links in polys:
        if not links:
            poly_first_links.append(DT_NULL_LINK)
            continue
        start_li = len(all_links)
        poly_first_links.append(start_li)
        for j, (dt, dp, edge) in enumerate(links):
            ref = (1 << 48) | (dt << DT_POLY_BITS) | dp
            nxt = (start_li + j + 1) if (j + 1 < len(links)) else DT_NULL_LINK
            all_links.append((ref, nxt, edge))

    v_off = DT_MESH_HEADER_SIZE
    p_off = v_off + len(verts) * 12
    l_off = p_off + len(polys) * DT_POLY_SIZE
    total_sz = l_off + len(all_links) * DT_LINK_SIZE
    buf = bytearray(total_sz)

    bmin = (min(v[0] for v in verts), min(v[1] for v in verts), min(v[2] for v in verts))
    bmax = (max(v[0] for v in verts), max(v[1] for v in verts), max(v[2] for v in verts))
    struct.pack_into(
        '<I14i10f', buf, 0,
        magic, version, tile_idx, 0, 0, 0,
        len(polys), len(verts), len(all_links),
        0, 0, 0, 0, 0, len(polys),
        1.8, 0.45, 0.25,
        bmin[0], bmin[1], bmin[2],
        bmax[0], bmax[1], bmax[2],
        1.0,
    )
    for i, v in enumerate(verts):
        struct.pack_into('<3f', buf, v_off + i * 12, *v)
    for i, (vidx, _links) in enumerate(polys):
        po = p_off + i * DT_POLY_SIZE
        struct.pack_into('<I', buf, po, poly_first_links[i])
        padded = list(vidx) + [0] * (6 - len(vidx))
        struct.pack_into('<6H', buf, po + 4, *padded[:6])
        buf[po + 0x1C] = len(vidx)
        buf[po + 0x1D] = 0x3F  # area=63, type=DT_POLYTYPE_GROUND(0)
    for i, (ref, nxt, edge) in enumerate(all_links):
        lo = l_off + i * DT_LINK_SIZE
        struct.pack_into('<QIBBBB', buf, lo, ref, nxt, edge, 0xFF, 0, 0)

    return bytes(buf), base_addr + v_off, base_addr + p_off, base_addr + l_off


class DetourNavMeshReaderTests(unittest.TestCase):
    def test_parse_detour_tile_blob_rejects_bad_magic_and_parses_valid_links(self) -> None:
        verts = [(0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 4.0), (0.0, 0.0, 4.0)]
        blob, pv, pp, pl = _build_dnav_tile_blob(0, verts, [([0, 1, 2, 3], [(1, 0, 1)])])
        parsed = parse_detour_tile_blob(
            0, blob, p_data_addr=0x25000000000, p_verts_addr=pv, p_polys_addr=pp, p_links_addr=pl,
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        polys, vcnt, _bmin, _bmax = parsed
        self.assertEqual(vcnt, 4)
        self.assertEqual(len(polys), 1)
        self.assertEqual(polys[0].poly_key, (0, 0))
        self.assertEqual(len(polys[0].neighbors), 1)
        self.assertEqual(polys[0].neighbors[0][0], (1, 0))

        bad_blob, pv2, pp2, pl2 = _build_dnav_tile_blob(0, verts, [([0, 1, 2, 3], [])], magic=0xDEADBEEF)
        self.assertIsNone(parse_detour_tile_blob(
            0, bad_blob, p_data_addr=0x25000000000, p_verts_addr=pv2, p_polys_addr=pp2, p_links_addr=pl2,
        ))

    def test_full_reader_multi_tile_tilted_basis_components_cache_and_fail_closed(self) -> None:
        rec = KNOWN_HUMANOID_RECIPES_BY_BUILD[BUILD_ID]
        mb = 0x7FF700000000
        sess = _FakeMemSession(build_id=BUILD_ID, module_base=mb)
        tid_xform = 163
        sess.write(mb + rec.xform_type_id_rva, struct.pack('<I', tid_xform))

        cursor = [0x24000000000]

        def alloc(sz: int) -> tuple[int, bytearray]:
            addr = cursor[0]
            cursor[0] += ((sz + 0xFFF) & ~0xFFF) + 0x1000
            return addr, sess.alloc(addr, sz)

        # Schema & slot map
        schema_addr, sbuf = alloc(0x60)
        smap_addr, smbuf = alloc(tid_xform * 16 + 0x40)
        struct.pack_into('<Q', sbuf, 0x30, smap_addr)
        struct.pack_into('<Q', smbuf, tid_xform * 16, 5)

        # Tilted Coriolis NavMeshLocatorComponent (30 deg rotation around Z)
        r30 = (0.5, math.sqrt(3.0) / 2.0, 0.0)
        u30 = (math.sqrt(3.0) / 2.0, -0.5, 0.0)
        f30 = (0.0, 0.0, -1.0)
        loc_origin = (6.0, -1.0, -35.0)

        loc_base, l_ebuf = alloc(0x80)
        loc_carr, l_cbuf = alloc(0x80)
        loc_xf, l_xbuf = alloc(0x440)
        struct.pack_into('<Q', l_ebuf, 0x00, mb + rec.entity_vtable_rva)
        struct.pack_into('<Q', l_ebuf, 0x10, schema_addr)
        struct.pack_into('<Q', l_ebuf, 0x18, loc_carr)
        struct.pack_into('<Q', l_cbuf, 5 * 8, loc_xf)
        struct.pack_into('<Q', l_xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
        l_xbuf[0x410] = 1
        struct.pack_into('<3f', l_xbuf, 0x188 + 0x00, *r30)
        struct.pack_into('<3f', l_xbuf, 0x188 + 0x10, *u30)
        struct.pack_into('<3f', l_xbuf, 0x188 + 0x20, *f30)
        struct.pack_into('<3f', l_xbuf, 0x188 + 0x30, *loc_origin)
        loc_ent = loc_base + rec.entity_interface_to_base_offset

        loc_slab, lsbuf = alloc(0x200)
        struct.pack_into('<Q', lsbuf, 0x48, 0x200)
        struct.pack_into('<Q', lsbuf, 0x80, mb + rec.navmesh_locator_vtable_rva)
        struct.pack_into('<Q', lsbuf, 0x80 + 0x38, loc_ent)
        loc_phdr = bytearray(0x70)
        struct.pack_into('<Q', loc_phdr, 0x30, loc_slab)
        struct.pack_into('<Q', loc_phdr, 0x68, 0xB8)
        sess.write(mb + rec.navmesh_locator_pool_rva, bytes(loc_phdr))

        # Two tiles: Tile 0 has main poly (0,0) linked to Tile 1 poly (1,0), PLUS isolated island poly (0,1)
        t0_addr, _ = alloc(0x1000)
        t0_verts = [
            (0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (4.0, 0.0, 4.0), (0.0, 0.0, 4.0),
            (20.0, 0.0, 0.0), (22.0, 0.0, 0.0), (22.0, 0.0, 2.0), (20.0, 0.0, 2.0),
        ]
        t0_blob, t0_pv, t0_pp, t0_pl = _build_dnav_tile_blob(
            0, t0_verts, [([0, 1, 2, 3], [(1, 0, 1)]), ([4, 5, 6, 7], [])], base_addr=t0_addr,
        )
        sess.write(t0_addr, t0_blob)

        t1_addr, _ = alloc(0x1000)
        t1_verts = [(4.0, 0.0, 0.0), (8.0, 0.0, 0.0), (8.0, 0.0, 4.0), (4.0, 0.0, 4.0)]
        t1_blob, t1_pv, t1_pp, t1_pl = _build_dnav_tile_blob(
            1, t1_verts, [([0, 1, 2, 3], [(0, 0, 3)])], base_addr=t1_addr,
        )
        sess.write(t1_addr, t1_blob)

        # dtMeshTile array (2 tiles)
        mtiles_addr, mtbuf = alloc(2 * DT_MESH_TILE_SIZE)
        for idx, (ba, sz, pv, pp, pl) in enumerate([
            (t0_addr, len(t0_blob), t0_pv, t0_pp, t0_pl),
            (t1_addr, len(t1_blob), t1_pv, t1_pp, t1_pl),
        ]):
            o = idx * DT_MESH_TILE_SIZE
            struct.pack_into('<2I', mtbuf, o, 1, 0)
            struct.pack_into('<4Q', mtbuf, o + 8, ba, pp, pv, pl)
            struct.pack_into('<Q', mtbuf, o + 0x50, ba)
            struct.pack_into('<2i', mtbuf, o + 0x58, sz, 1)

        dt_addr, dtbuf = alloc(0x80)
        struct.pack_into('<5f2i', dtbuf, 0, -10.0, -5.0, -10.0, 40.0, 40.0, 2, 1024)
        struct.pack_into('<Q', dtbuf, 0x50, mtiles_addr)

        wrap_addr, wbuf = alloc(0x140)
        struct.pack_into('<Q', wbuf, 0x110, dt_addr)

        arr_addr, abuf = alloc(0x20)
        struct.pack_into('<Q', abuf, 0, wrap_addr)

        r14_addr, r14buf = alloc(0x220)
        struct.pack_into('<Q', r14buf, 0x00, mb + rec.navmesh_owner_vtable_rva)
        struct.pack_into('<2Q', r14buf, 0x1E8, 1, arr_addr)

        # make_shared NavMeshController pair (ctrl_block, ctrl_block + 0x10)
        ctrl_block, cbuf = alloc(0x80)
        ctrl_obj = ctrl_block + 0x10
        struct.pack_into('<Q', cbuf, 0x10 + 0x40, r14_addr)

        ht_addr, htbuf = alloc(0x400)
        struct.pack_into('<2Q', htbuf, 0xB8, ctrl_block, ctrl_obj)

        ai_slab, asbuf = alloc(0x280)
        struct.pack_into('<Q', asbuf, 0x48, 0x280)
        struct.pack_into('<Q', asbuf, 0x80, mb + rec.ai_navmesh_vtable_rva)
        struct.pack_into('<Q', asbuf, 0x80 + 0xE8, 1)
        struct.pack_into('<Q', asbuf, 0x80 + 0xF8, ht_addr)
        ai_phdr = bytearray(0x70)
        struct.pack_into('<Q', ai_phdr, 0x30, ai_slab)
        struct.pack_into('<Q', ai_phdr, 0x68, 0x170)
        sess.write(mb + rec.ai_navmesh_pool_rva, bytes(ai_phdr))

        game = {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID}
        reader = DetourNavMeshReader()
        graph = reader.read_navmesh(sess, game)
        self.assertIsNotNone(graph)
        assert graph is not None
        self.assertEqual(graph.tile_count, 2)
        self.assertEqual(graph.poly_count, 3)
        # Connected cross-tile polys share a component; isolated island has a different component
        self.assertEqual(graph.poly_component[(0, 0)], graph.poly_component[(1, 0)])
        self.assertNotEqual(graph.poly_component[(0, 0)], graph.poly_component[(0, 1)])

        # Round-trip world <-> local transform under 30-deg Coriolis basis
        sample_loc = (3.5, -2.0, 7.25)
        w = graph.local_to_world(sample_loc)
        back = graph.world_to_local(w)
        for a, b in zip(sample_loc, back):
            self.assertAlmostEqual(a, b, delta=1e-4)

        # Warm cache hit returns identical object without re-parsing
        graph2 = reader.read_navmesh(sess, game)
        self.assertIs(graph2, graph)

        # Pure yaw rotation around constant up_world refreshes locator basis while reusing parsed polygons
        r_rot = (-r30[0], -r30[1], -r30[2])
        f_rot = (-f30[0], -f30[1], -f30[2])
        struct.pack_into('<3f', l_xbuf, 0x188 + 0x00, *r_rot)
        struct.pack_into('<3f', l_xbuf, 0x188 + 0x20, *f_rot)
        graph3 = reader.read_navmesh(sess, game)
        self.assertIsNotNone(graph3)
        assert graph3 is not None
        self.assertIsNot(graph3, graph)
        self.assertIs(graph3.polys, graph.polys)
        self.assertAlmostEqual(graph3.forward_world[2], f_rot[2], delta=1e-4)

        # Unknown build fails closed
        self.assertIsNone(reader.read_navmesh(sess, dict(game, build_id='0' * 64)))

    def test_navmesh_and_dynamic_xform_fail_closed_when_sub_layouts_missing(self) -> None:
        from dataclasses import replace
        from unittest import mock

        from native.hubs.humanoid_state._transforms import _parse_xform_payload, _read_xform_component

        rec = KNOWN_HUMANOID_RECIPES_BY_BUILD[BUILD_ID]
        partial_nm = replace(rec, navmesh_layout=None)
        mb = 0x7FF700000000
        sess = _FakeMemSession(build_id=BUILD_ID, module_base=mb)

        with mock.patch('native.hubs.humanoid_state.navmesh_reader.resolve_humanoid_recipe', return_value=partial_nm):
            reader = DetourNavMeshReader()
            self.assertIsNone(reader.read_navmesh(sess, {'pid': 1, 'creation': '1', 'build_id': BUILD_ID}))

        # Dynamic TransformComponent MUST fail closed (None pos/basis) when dyn_layout is None
        xf_addr = 0x24000010000
        xbuf = sess.alloc(xf_addr, 0x440)
        struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
        xbuf[0x410] = 1
        struct.pack_into('<3f', xbuf, 0x188 + 0x00, 1.0, 0.0, 0.0)
        struct.pack_into('<3f', xbuf, 0x188 + 0x10, 0.0, 1.0, 0.0)
        struct.pack_into('<3f', xbuf, 0x188 + 0x20, 0.0, 0.0, 1.0)
        struct.pack_into('<3f', xbuf, 0x188 + 0x30, 10.0, 2.0, -5.0)

        res_none = _read_xform_component(
            sess, xf_addr, xf_addr,
            module_base=mb,
            dyn_vt_rva=rec.xform_dynamic_vtable_rva,
            static_vt_rva=rec.xform_static_vtable_rva,
            static_pos_off=rec.xform_static_pos_offset,
            dyn_vel_off=rec.xform_dyn_vel_offset,
            dyn_layout=None,
        )
        self.assertEqual(res_none[0], 'dynamic')
        self.assertIsNone(res_none[1])
        self.assertIsNone(_parse_xform_payload(
            rec.xform_dynamic_vtable_rva, bytes(xbuf),
            dyn_vt_rva=rec.xform_dynamic_vtable_rva,
            static_vt_rva=rec.xform_static_vtable_rva,
            static_pos_off=rec.xform_static_pos_offset,
            dyn_vel_off=rec.xform_dyn_vel_offset,
            dyn_layout=None,
        )[1])

        res_ok = _read_xform_component(
            sess, xf_addr, xf_addr,
            module_base=mb,
            dyn_vt_rva=rec.xform_dynamic_vtable_rva,
            static_vt_rva=rec.xform_static_vtable_rva,
            static_pos_off=rec.xform_static_pos_offset,
            dyn_vel_off=rec.xform_dyn_vel_offset,
            dyn_layout=rec.xform_dyn_layout,
        )
        self.assertEqual(res_ok[0], 'dynamic')
        self.assertEqual(res_ok[1], (10.0, 2.0, -5.0))


if __name__ == '__main__':
    unittest.main()
