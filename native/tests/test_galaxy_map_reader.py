"""Offline unit tests for NativeGalaxyMapReader and 3-tier native system naming."""
from __future__ import annotations

import math
import struct
import unittest

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.as3_catalog import BUILD_ID as CURRENT_MENU_BUILD_ID
from native.hubs.data_flow import DataFlowHub
from native.hubs.data_flow.galaxy_map_reader import (
    GALAXY_MAP_VERIFIED_BUILD_ID as BUILD_ID,
    KNOWN_GALAXY_MAP_POOLS_BY_BUILD,
    NativeGalaxyMapReader,
    decode_system_address_coords,
    format_boxel_suffix,
    generate_sector_name_4d50e40,
    generate_word_4d51360,
    is_galaxy_map_build_supported,
    resolve_procedural_system_name,
    resolve_sector_name_at_pos,
    unpack_star_record_pos,
    wang_hash_u64,
)
from native.hubs.data_flow.route_reader import _SOL_ORIGIN, decode_route_star_pos


class _FakeMemory:
    """Sparse flat address-space helper simulating Cobra pool slabs and heap structs."""

    def __init__(self, module_base: int = 0x7FF7D8B00000) -> None:
        self.mb = module_base
        self._chunks: dict[int, bytearray] = {}

    def alloc(self, addr: int, size: int) -> bytearray:
        buf = bytearray(size)
        self._chunks[addr] = buf
        return buf

    def write(self, addr: int, data: bytes) -> None:
        for base, buf in self._chunks.items():
            if base <= addr and addr + len(data) <= base + len(buf):
                off = addr - base
                buf[off:off + len(data)] = data
                return
        buf = bytearray(data)
        self._chunks[addr] = buf

    def read_bytes(self, addr: int, size: int) -> bytes:
        for base, buf in self._chunks.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off:off + size])
        raise NativeReadError('invalid_fake_address')


class _FakeGalMapSession:
    def __init__(self, mem: _FakeMemory, *, build_id: str = BUILD_ID, fail_first_swap: bool = False) -> None:
        self._mem = mem
        self.build_id = build_id
        self.module_base = mem.mb
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self.supports_fast_packet = True
        self._fail_first_swap = fail_first_swap
        self._attempts = 0
        self.game = {'pid': 100, 'creation': '1', 'build_id': build_id}

    def begin(self, max_commands: int, max_elapsed_ms: int, *, fast: bool = False) -> dict:
        self.packet_id = 1
        return {'packet_id': 1, 'pending': True, 'validated': False}

    def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        return self._mem.read_bytes(address, size)

    def read_batch(self, requests) -> list[bytes]:
        return [self.read(*req) for req in requests]

    def module_batch(self, reqs) -> list[bytes]:
        return [self._mem.read_bytes(self.module_base + rva, size) for rva, size in reqs]

    def end_retry(self) -> dict:
        self._attempts += 1
        self.packet_id = None
        if self._fail_first_swap and self._attempts == 1:
            raise NativeReadError('owner_anchor_mismatch')
        return {'validated': True}

    def discard(self) -> None:
        self.packet_id = None


class GalaxyMapMathAndNamingTests(unittest.TestCase):
    def test_fail_closed_on_unknown_build(self) -> None:
        self.assertTrue(is_galaxy_map_build_supported(BUILD_ID))
        self.assertTrue(is_galaxy_map_build_supported(CURRENT_MENU_BUILD_ID))
        self.assertTrue(
            is_galaxy_map_build_supported('ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e')
        )
        expected_pools = {'GalaxyRenderManager', 'GalaxyMapCamera', 'GalaxyForgeNaming'}
        for bid, specs in KNOWN_GALAXY_MAP_POOLS_BY_BUILD.items():
            with self.subTest(build_id=bid):
                self.assertEqual({sp.name for sp in specs}, expected_pools)
        self.assertFalse(is_galaxy_map_build_supported('deadbeef'))
        self.assertFalse(is_galaxy_map_build_supported(None))

        reader = NativeGalaxyMapReader()
        mem = _FakeMemory()
        sess = _FakeGalMapSession(mem, build_id='0000unknown')
        self.assertIsNone(reader.read_galaxy_map(sess, {'build_id': '0000unknown'}))

    def test_unpack_star_record_pos_and_system_address_coords(self) -> None:
        # Match verified live WISE J004945 StarRecord values:
        # pk=0x000004e120004b48, flg=0x4a08 (class=T enum=8), sx=0x0134, sy=0x0125, sz=0x00a8
        pk = 0x000004E120004B48
        gx, gy, gz = unpack_star_record_pos(pk, 0x0134, 0x0125, 0x00A8)
        pos = decode_route_star_pos(gx, gy, gz)
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos[0], -15.375, places=4)
        self.assertAlmostEqual(pos[1], -15.84375, places=4)
        self.assertAlmostEqual(pos[2], -9.75, places=4)

        lvl, n2, bx, by, bz, _ = decode_system_address_coords(0x049C280025A1)
        self.assertEqual(lvl, 1)
        self.assertEqual(n2, 2)
        self.assertEqual(bx >> 7, 39)
        self.assertEqual(by >> 7, 32)
        self.assertEqual(bz >> 7, 18)

    def test_sector_name_and_region_resolution(self) -> None:
        tables = {
            'init': (('Wreg', 100), ('Al', 200)),
            'after_vowel': (('oe', 10),),
            'after_cons': (('oe', 10),),
            'stop_vowel': (('b', 1),),
            'stop_cons': (('oe', 1),),
            'thresh_vowel': 1,
            'thresh_cons': 1,
        }
        # Test word generator with single/continuation paths
        word = generate_word_4d51360(0, tables)
        self.assertEqual(word, 'Wregoe')
        self.assertTrue(generate_sector_name_4d50e40(0x1234, tables))

        # Test region sphere resolution taking priority over procedural naming
        sys_addr = 0x049C280025A1
        gx, gy, gz = unpack_star_record_pos(sys_addr, 0, 0, 0)
        rx = int((49985.0 - 50.0) * 32)
        ry = int((40985.0 - 50.0) * 32)
        rz = int((24105.0 - 50.0) * 32)
        regions = (
            (_SOL_ORIGIN[0], _SOL_ORIGIN[1], _SOL_ORIGIN[2], 60.0 ** 2, 'Core Sys Sector', (rx, ry, rz)),
        )
        rname, tag = resolve_procedural_system_name(sys_addr, gx, gy, gz, tables, regions)
        self.assertEqual(tag, 'region')
        self.assertTrue(rname.startswith('Core Sys Sector '))

        # Outside region sphere falls back cleanly to procedural sector naming
        pg_name, pg_tag = resolve_procedural_system_name(sys_addr, gx + 1000.0, gy, gz, tables, regions)
        self.assertEqual(pg_tag, 'procedural')
        self.assertEqual(format_boxel_suffix(0, 0, 2), 'AA-A a0-2')
        self.assertIn(' b0-2', pg_name)
        self.assertEqual(resolve_sector_name_at_pos(gx, gy, gz, tables, regions), 'Core Sys Sector')
        self.assertTrue(resolve_sector_name_at_pos(gx + 1000.0, gy, gz, tables, regions).startswith('Wrego'))


class NativeGalaxyMapReaderIntegrationTests(unittest.TestCase):
    def _build_synthetic_galaxy_map(self) -> tuple[_FakeMemory, dict[str, int]]:
        mem = _FakeMemory()
        mb = mem.mb
        specs = {sp.name: sp for sp in KNOWN_GALAXY_MAP_POOLS_BY_BUILD[BUILD_ID]}

        def build_pool(name: str, inst_addr: int, inst_size: int) -> None:
            sp = specs[name]
            pool_addr = mb + sp.pool_rva
            slab_addr = inst_addr - sp.instance_offset
            slab_size = sp.instance_offset + inst_size + 0x40
            mem.alloc(pool_addr, 0x40)
            mem.write(pool_addr + sp.slab_offset, struct.pack('<Q', slab_addr))
            mem.alloc(slab_addr, slab_size)
            mem.write(slab_addr + 0x48, struct.pack('<Q', slab_size))
            mem.write(inst_addr, struct.pack('<Q', mb + sp.vtable_rva))

        cam_inst = 0x17700B10080
        gr_inst = 0x17700AC0080
        gfn_inst = 0x17701D35880
        build_pool('GalaxyMapCamera', cam_inst, 0x4C0)
        build_pool('GalaxyRenderManager', gr_inst, 0x1420)
        build_pool('GalaxyForgeNaming', gfn_inst, 0x400)

        # Populate GalaxyMapCamera: pitch=45deg, yaw=30deg, zoom=25.0, pivot=(-10, 0, 10)
        pitch = math.radians(45.0)
        yaw = math.radians(30.0)
        piv_g = (_SOL_ORIGIN[0] - 10.0, _SOL_ORIGIN[1], _SOL_ORIGIN[2] + 10.0)
        eye_g = (piv_g[0] - 10.0, piv_g[1] + 17.677, piv_g[2] - 15.0)
        mem.write(cam_inst + 0xE0, struct.pack('<f 12x f 12x f', pitch, yaw, 25.0))
        mem.write(cam_inst + 0x150, struct.pack('<3f', *piv_g))
        mem.write(cam_inst + 0x160, struct.pack('<3f', math.cos(yaw), 0.0, -math.sin(yaw)))
        mem.write(cam_inst + 0x170, struct.pack('<3f', 0.354, 0.707, 0.612))
        mem.write(cam_inst + 0x180, struct.pack('<3f', 0.354, -0.707, 0.612))
        mem.write(cam_inst + 0x190, struct.pack('<3f', *eye_g))

        # Selection component (+0x440 -> hovered +0x260, selected +0x268)
        p440 = 0x17700AB00D8
        sw1 = 0x177278E9430  # Catalog system "WISE J004945"
        sw2 = 0x177278E9500  # CustomDB system "Rohini"
        sw3 = 0x177278E95D0  # Procedural system "Wregoeu ..."
        mem.alloc(p440, 0x2A0)
        mem.write(cam_inst + 0x440, struct.pack('<Q', p440))
        mem.write(p440 + 0x260, struct.pack('<QQ', sw3, sw1))

        # 3 stars in GalaxyRenderManager vector (active_idx = 1 -> hdr +0xD90)
        vec_ptr = 0x1789803A1B0
        mem.alloc(vec_ptr, 3 * 0x40 + 0x40)
        mem.write(gr_inst + 0xD90, struct.pack('<QQQ I', 4, 3, vec_ptr, 1))
        for idx, (sw_p, sel_flag) in enumerate(((sw1, 1), (sw2, 0), (sw3, 0))):
            mem.write(vec_ptr + idx * 0x40, struct.pack('<Q x B', sw_p, sel_flag))

        # Catalog string + StarRecords
        cat_str_ptr = 0x1771115092F  # intentionally unaligned (packed string arena!)
        mem.alloc(0x17711150920, 0x60)
        mem.write(cat_str_ptr, b'WISE J004945\x00')

        rec1 = 0x177223E0440
        rec2 = 0x177223E04B0
        rec3 = 0x177223E0520
        for sw_p, addr, rec_p in (
            (sw1, 0x000004E120004B48, rec1),
            (sw2, 0x0000025235FF983A, rec2),
            (sw3, 0x0000049C280025A1, rec3),
        ):
            mem.alloc(sw_p, 0x80)
            mem.write(sw_p + 0x20, struct.pack('<I 4x Q Q Q', 2, addr, 0x177183FF960, rec_p))
            mem.alloc(rec_p, 0x60)

        # StarRecord 1: WISE J004945 (class T = enum 8), catalog string ptr
        mem.write(rec1, struct.pack('<QQ', 0x000004E120004B48, cat_str_ptr))
        mem.write(rec1 + 0x40, struct.pack('<HHHH', 8, 0x0134, 0x0125, 0x00A8))

        # StarRecord 2: Rohini (class K = enum 4), no catalog ptr -> hits customDB!
        mem.write(rec2, struct.pack('<QQ', 0x0000025235FF983A, 0))
        mem.write(rec2 + 0x40, struct.pack('<HHHH', 4, 100, 200, 300))

        # StarRecord 3: Procedural (class M = enum 5), far outside Sol region sphere
        mem.write(rec3, struct.pack('<QQ', 0x0000049C280025A1, 0))
        mem.write(rec3 + 0x40, struct.pack('<HHHH', 5, 10, 20, 30))

        # CustomDB at gfn + 0x140
        cdb_ptr = 0x17701A4DED8
        b_outer = 0x177114FD9A0
        node_outer = 0x17717547040
        b_inner = 0x17717547100
        node_inner = 0x17717547180
        custom_rec = 0x17712210C60
        custom_str = 0x17712210CE0
        mem.write(gfn_inst + 0x140, struct.pack('<Q', cdb_ptr))
        mem.alloc(cdb_ptr, 0xA0)
        mem.write(cdb_ptr + 0x40, struct.pack('<QQQQ', b_outer, 1, 0, 1))
        mem.alloc(b_outer, 0x30)
        mem.write(b_outer, struct.pack('<Q', node_outer))
        mem.alloc(node_outer, 0x60)
        mem.write(node_outer, struct.pack('<QQ QQQQ', b_outer, 0x0000025235FF983A, b_inner, 1, 0, 1))
        mem.alloc(b_inner, 0x30)
        mem.write(b_inner, struct.pack('<Q', node_inner))
        mem.alloc(node_inner, 0x60)
        mem.write(node_inner, struct.pack('<QQQ', b_inner, 0x0000025235FF983A, custom_rec))
        mem.alloc(custom_rec, 0x60)
        mem.alloc(custom_str, 0x40)
        mem.write(custom_str, b'Rohini\x00')
        mem.write(custom_rec + 0x08, struct.pack('<Q', custom_str))
        mem.write(custom_rec + 0x3C, struct.pack('<I', 0x8000))

        # SectorNameGenerator at [[gfn + 0xb0] + 0x180]
        p_b0 = 0x17700ADB8E0
        sgen = 0x17721BBA3A0
        mem.write(gfn_inst + 0xB0, struct.pack('<Q', p_b0))
        mem.alloc(p_b0, 0x240)
        mem.write(p_b0 + 0x180, struct.pack('<Q', sgen))
        mem.alloc(sgen, 0x100)
        arena = 0x1771C2EC980
        mem.alloc(arena, 0x100)
        mem.write(arena + 0x03, b'Wreg\x00')
        mem.write(arena + 0x10, b'oe\x00')
        t_init = 0x177216467F0
        t_cont = 0x17721910C60
        t_stop = 0x177215623A0
        mem.alloc(t_init, 0x40)
        mem.alloc(t_cont, 0x40)
        mem.alloc(t_stop, 0x40)
        mem.write(t_init, struct.pack('<QII', arena + 0x03, 100, 0))
        mem.write(t_cont, struct.pack('<QII', arena + 0x10, 10, 0))
        mem.write(t_stop, struct.pack('<QII', arena + 0x10, 1, 0))
        mem.write(sgen + 0x70, struct.pack('<QI', t_init, 1))
        mem.write(sgen + 0x80, struct.pack('<QI', t_cont, 1))
        mem.write(sgen + 0x90, struct.pack('<QI', t_cont, 1))
        mem.write(sgen + 0xA0, struct.pack('<QI', t_stop, 100000000))
        mem.write(sgen + 0xB0, struct.pack('<QI', t_stop, 100000000))

        return mem, {'cam': cam_inst}

    def test_synthetic_read_galaxy_map_3tier_naming_and_retry(self) -> None:
        mem, _ = self._build_synthetic_galaxy_map()
        sess = _FakeGalMapSession(mem, fail_first_swap=True)
        hub = DataFlowHub()

        snap = hub.read_galaxy_map(sess, {'pid': 100, 'creation': '1', 'build_id': BUILD_ID})
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.active_render_count, 3)
        self.assertAlmostEqual(snap.camera.yaw_deg, 30.0, places=2)
        self.assertAlmostEqual(snap.camera.pitch_deg, 45.0, places=2)
        self.assertEqual(snap.camera.zoom, 25.0)
        self.assertAlmostEqual(snap.camera.pivot_pos[0], -10.0, places=3)
        self.assertTrue(snap.camera.camera_sector.startswith('Wrego'))

        self.assertIsNotNone(snap.selected_star)
        self.assertEqual(snap.selected_star.star_system, 'WISE J004945')
        self.assertEqual(snap.selected_star.name_source, 'catalog')
        self.assertIsNotNone(snap.hovered_star)
        self.assertEqual(snap.hovered_star.name_source, 'procedural')

        by_name = {s.star_system: s for s in snap.stars}
        self.assertIn('WISE J004945', by_name)
        self.assertIn('Rohini', by_name)
        self.assertTrue(by_name['WISE J004945'].is_selected)
        self.assertFalse(by_name['Rohini'].is_selected)
        self.assertEqual(by_name['Rohini'].name_source, 'custom_db')
        self.assertEqual(by_name['Rohini'].star_class, 'G')
        proc_stars = [s for s in snap.stars if s.name_source == 'procedural']
        self.assertEqual(len(proc_stars), 1)
        self.assertFalse(proc_stars[0].is_selected)
        self.assertTrue(proc_stars[0].star_system.startswith('Wrego'))

        # Fast camera-only read succeeds without reading GalaxyRenderManager or star records.
        cam_only = hub.read_galaxy_map_camera(sess, {'pid': 100, 'creation': '1', 'build_id': BUILD_ID})
        self.assertIsNotNone(cam_only)
        assert cam_only is not None
        self.assertEqual(cam_only.zoom, 25.0)
        self.assertEqual(cam_only.selected_system_address, snap.selected_star.system_address)
        self.assertEqual(cam_only.hovered_system_address, snap.hovered_star.system_address)
        self.assertIsNone(hub.read_galaxy_map_camera(sess, {'pid': 100, 'creation': '1', 'build_id': '0' * 64}))

    def test_unvalidated_packet_does_not_commit_naming_caches_before_retry(self) -> None:
        from native.hubs.data_flow.galaxy_map_reader import NativeGalaxyMapReader
        from native.collector.packet_session import PacketAnchorChanged

        mem, _ = self._build_synthetic_galaxy_map()
        sess = _FakeGalMapSession(mem, fail_first_swap=False)
        reader = NativeGalaxyMapReader()
        game = {'pid': 100, 'creation': '1', 'build_id': BUILD_ID}

        orig_end = sess.end_retry
        end_calls = [0]

        def flaky_end():
            end_calls[0] += 1
            if end_calls[0] == 1:
                return {'validated': False}
            return orig_end()

        sess.end_retry = flaky_end
        orig_load = reader._load_customdb_map
        load_calls = [0]

        def flaky_load(s, p, slot):
            load_calls[0] += 1
            if load_calls[0] == 1:
                return {}, False
            if load_calls[0] == 2:
                raise PacketAnchorChanged('swap_mid_customdb')
            return orig_load(s, p, slot)

        reader._load_customdb_map = flaky_load
        snap = reader.read_galaxy_map(sess, game, max_attempts=3)
        self.assertIsNotNone(snap)
        assert snap is not None
        by_name = {s.star_system: s for s in snap.stars}
        self.assertIn('Rohini', by_name)
        self.assertEqual(by_name['Rohini'].name_source, 'custom_db')
        self.assertIsNotNone(reader._regions_center)
        self.assertIn(0x0000025235FF983A, reader._custom_names)
        self.assertEqual(load_calls[0], 3)

        # Standalone unvalidated end_retry must not populate _regions_center or _custom_names.
        reader2 = NativeGalaxyMapReader()
        sess2 = _FakeGalMapSession(mem, fail_first_swap=False)
        sess2.end_retry = lambda: {'validated': False}
        self.assertIsNone(reader2.read_galaxy_map(sess2, game, max_attempts=1))
        self.assertIsNone(reader2._regions_center)
        self.assertEqual(reader2._custom_names, {})
        self.assertIsNone(reader2._phoneme_tables)

    def test_non_finite_camera_params_rejected_without_poisoning_cache(self) -> None:
        from native.hubs.data_flow.galaxy_map_reader import NativeGalaxyMapReader

        mem, addrs = self._build_synthetic_galaxy_map()
        cam_inst = addrs['cam']
        mem.write(cam_inst + 0xE0 + 0x20, struct.pack('<f', float('nan')))
        sess = _FakeGalMapSession(mem)
        reader = NativeGalaxyMapReader()
        game = {'pid': 100, 'creation': '1', 'build_id': BUILD_ID}
        self.assertIsNone(reader.read_camera(sess, game, max_attempts=1))
        self.assertIsNone(reader.read_galaxy_map(sess, game, max_attempts=1))
        self.assertIsNone(reader._regions_center)

        # Non-finite pivot also fails closed.
        mem.write(cam_inst + 0xE0 + 0x20, struct.pack('<f', 25.0))
        mem.write(cam_inst + 0x150, struct.pack('<fff', float('nan'), 0.0, 0.0))
        self.assertIsNone(reader.read_camera(sess, game, max_attempts=1))
        self.assertIsNone(reader.read_galaxy_map(sess, game, max_attempts=1))
        self.assertIsNone(reader._regions_center)

    def test_monitor_mode_stationary_reuse_and_mid_pan_deferral(self) -> None:
        mem, addrs = self._build_synthetic_galaxy_map()
        sess = _FakeGalMapSession(mem)
        batch_calls = [0]
        orig_batch = sess.read_batch

        def counted_batch(reqs):
            batch_calls[0] += 1
            return orig_batch(reqs)

        sess.read_batch = counted_batch
        reader = NativeGalaxyMapReader()
        game = {'pid': 100, 'creation': '1', 'build_id': BUILD_ID}

        # 1. Initial monitor read loads full stars and caches camera + buffer signatures.
        snap1 = reader.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        self.assertEqual(len(snap1.stars), 3)
        self.assertGreater(batch_calls[0], 0)

        # 2. Stationary repeat skips star-array batch reads completely.
        batch_calls[0] = 0
        snap2 = reader.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap2)
        assert snap2 is not None
        self.assertEqual(len(snap2.stars), 3)
        self.assertEqual(batch_calls[0], 0)

        # 3. Mid-pan camera movement marks dirty and skips star-array batch reads.
        cam_inst = addrs['cam']
        mem.write(cam_inst + 0x150, struct.pack('<fff', 300.0, 0.0, 0.0))
        batch_calls[0] = 0
        snap3 = reader.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap3)
        self.assertEqual(batch_calls[0], 0)
        self.assertTrue(reader._stars_dirty)

        # 4. Once camera settles at new pose, fresh star-array read runs.
        batch_calls[0] = 0
        snap4 = reader.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap4)
        self.assertGreater(batch_calls[0], 0)
        self.assertFalse(reader._stars_dirty)

    def test_should_abort_exits_without_poisoning_cache(self) -> None:
        mem, _ = self._build_synthetic_galaxy_map()
        sess = _FakeGalMapSession(mem)
        reader = NativeGalaxyMapReader()
        game = {'pid': 100, 'creation': '1', 'build_id': BUILD_ID}
        res = reader.read_galaxy_map(sess, game, monitor_mode=True, should_abort=lambda: True)
        self.assertIsNone(res)
        self.assertIsNone(reader._last_snapshot)
        self.assertIsNone(reader._regions_center)

    def test_batched_region_octree_uses_read_batch(self) -> None:
        mem = _FakeMemory()
        gfn = 0x20000000
        mem.alloc(gfn, 0x400)
        n1, n2 = 0x20010000, 0x20020000
        mem.alloc(n1, 0x80)
        mem.alloc(n2, 0x80)
        # Sentinel empty item lists pointing back to np + 0x10.
        mem.write(n1 + 0x10, struct.pack('<Q', n1 + 0x10))
        mem.write(n2 + 0x10, struct.pack('<Q', n2 + 0x10))
        mem.write(gfn + 0x1C0 + 0x18, struct.pack('<8Q', n1, n2, 0, 0, 0, 0, 0, 0))
        gfn_buf = mem.read_bytes(gfn, 0x3A0)

        sess = _FakeGalMapSession(mem)
        batch_sizes: list[int] = []
        orig_batch = sess.read_batch

        def tracking_batch(reqs):
            batch_sizes.append(len(reqs))
            return orig_batch(reqs)

        sess.read_batch = tracking_batch
        reader = NativeGalaxyMapReader()
        found, ok = reader._scan_region_octree(sess, gfn, gfn_buf, (0.0, 0.0, 0.0))
        self.assertEqual(found, ())
        self.assertTrue(ok)
        self.assertEqual(batch_sizes, [2])

    def test_monitor_mode_repolls_until_streaming_stars_finish_then_reuses_cache(self) -> None:
        from native.hubs.data_flow.galaxy_map_reader import _INCOMPLETE_STREAM_MAX_REPOLLS

        mem, _addrs = self._build_synthetic_galaxy_map()
        sw_addrs = (0x177278E9430, 0x177278E9500, 0x177278E95D0)
        for sw_p in sw_addrs:
            mem.write(sw_p + 0x20, struct.pack('<I', 1))  # streaming, not yet ready

        sess = _FakeGalMapSession(mem)
        batch_calls = [0]
        orig_batch = sess.read_batch

        def counted_batch(reqs):
            batch_calls[0] += 1
            return orig_batch(reqs)

        sess.read_batch = counted_batch
        reader = NativeGalaxyMapReader()
        game = {'pid': 100, 'creation': '1', 'build_id': BUILD_ID}

        # 1. Poll 1 sees 0/3 ready -> keeps stars_dirty=True so next poll retries automatically.
        snap1 = reader.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        self.assertEqual(snap1.active_render_count, 3)
        self.assertEqual(len(snap1.stars), 0)
        self.assertTrue(reader._stars_dirty)

        # 2. All 3 StarWrappers transition 1 -> 2 in place without camera or buffer pointer change.
        for sw_p in sw_addrs:
            mem.write(sw_p + 0x20, struct.pack('<I', 2))
        batch_calls[0] = 0
        snap2 = reader.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap2)
        assert snap2 is not None
        self.assertEqual(len(snap2.stars), 3)
        self.assertGreater(batch_calls[0], 0)
        self.assertFalse(reader._stars_dirty)

        # 3. Once complete, stationary repeat reuses cached snapshot with zero batch reads.
        batch_calls[0] = 0
        snap3 = reader.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap3)
        self.assertEqual(len(snap3.stars), 3)
        self.assertEqual(batch_calls[0], 0)

        # 4. Bounded cap: stuck partial stream settles stars_dirty=False after max repolls.
        reader2 = NativeGalaxyMapReader()
        mem2, _ = self._build_synthetic_galaxy_map()
        mem2.write(sw_addrs[2] + 0x20, struct.pack('<I', 1))  # 1 star stuck streaming
        sess2 = _FakeGalMapSession(mem2)
        for _ in range(_INCOMPLETE_STREAM_MAX_REPOLLS + 1):
            snap_p = reader2.read_galaxy_map(sess2, game, monitor_mode=True)
            self.assertIsNotNone(snap_p)
            self.assertEqual(len(snap_p.stars), 2)
        self.assertFalse(reader2._stars_dirty)

    def test_octree_node_cap_still_commits_cache_and_customdb_loads_once(self) -> None:
        mem, addrs = self._build_synthetic_galaxy_map()
        sess = _FakeGalMapSession(mem)
        reader = NativeGalaxyMapReader()
        game = {'pid': 100, 'creation': '1', 'build_id': BUILD_ID}

        # Synthesize an octree larger than the 450-node scan cap (stack non-empty on exit).
        gfn = 0x177000A43E0
        cap_mem = _FakeMemory()
        cap_mem.alloc(gfn, 0x400)
        base_node = 0x21000000
        for i in range(460):
            np = base_node + i * 0x100
            cap_mem.alloc(np, 0x80)
            cap_mem.write(np + 0x10, struct.pack('<Q', np + 0x10))
            if i + 1 < 460:
                cap_mem.write(np + 0x18, struct.pack('<Q', base_node + (i + 1) * 0x100))
        cap_mem.write(gfn + 0x1C0 + 0x18, struct.pack('<Q', base_node))
        gfn_buf = cap_mem.read_bytes(gfn, 0x3A0)
        _, ok = reader._scan_region_octree(_FakeGalMapSession(cap_mem), gfn, gfn_buf, (0.0, 0.0, 0.0))
        self.assertTrue(ok)

        # customdb loads once even when moving >= 250 ly triggers region octree rescan.
        reader2 = NativeGalaxyMapReader()
        cdb_calls = [0]
        orig_cdb = reader2._load_customdb_map

        def counted_cdb(s, p, slot):
            cdb_calls[0] += 1
            return orig_cdb(s, p, slot)

        reader2._load_customdb_map = counted_cdb
        snap1 = reader2.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap1)
        self.assertEqual(cdb_calls[0], 1)
        self.assertTrue(reader2._custom_names_loaded)
        self.assertIsNotNone(reader2._regions_center)

        # Stationary monitor repeat performs 0 batch reads.
        batch_calls = [0]
        orig_batch = sess.read_batch

        def counted_batch(reqs):
            batch_calls[0] += 1
            return orig_batch(reqs)

        sess.read_batch = counted_batch
        snap2 = reader2.read_galaxy_map(sess, game, monitor_mode=True)
        self.assertIsNotNone(snap2)
        self.assertEqual(batch_calls[0], 0)
        self.assertEqual(cdb_calls[0], 1)

        # Pan >= 250 ly and settle -> region octree rescans, customdb stays cached.
        cam_inst = addrs['cam']
        mem.write(cam_inst + 0x150, struct.pack('<fff', 400.0, 0.0, 0.0))
        _ = reader2.read_galaxy_map(sess, game, monitor_mode=True)  # moving
        snap4 = reader2.read_galaxy_map(sess, game, monitor_mode=True)  # settled at +400 ly
        self.assertIsNotNone(snap4)
        self.assertEqual(cdb_calls[0], 1)

    def test_region_octree_uses_walk_list_when_supported_and_falls_back(self) -> None:
        mem = _FakeMemory()
        gfn = 0x20000000
        mem.alloc(gfn, 0x400)
        oct_node = 0x20010000
        it1, it2 = 0x20020000, 0x20030000
        desc1, desc2 = 0x20040000, 0x20050000
        name1, name2 = 0x20060000, 0x20070000
        mem.alloc(oct_node, 0x80)
        mem.alloc(it1, 0x80)
        mem.alloc(it2, 0x80)
        mem.alloc(desc1, 0x40)
        mem.alloc(desc2, 0x40)
        mem.alloc(name1, 0x40)
        mem.alloc(name2, 0x40)

        sentinel = oct_node + 0x10
        mem.write(gfn + 0x1C0 + 0x18, struct.pack('<8Q', oct_node, 0, 0, 0, 0, 0, 0, 0))
        mem.write(oct_node + 0x10, struct.pack('<Q', it1))
        mem.write(it1 + 0x18, struct.pack('<Q', it2))
        mem.write(it1 + 0x38, struct.pack('<ffff', 10.0, 20.0, 30.0, 5000.0))
        mem.write(it1 + 0x50, struct.pack('<Q', desc1))
        mem.write(it2 + 0x18, struct.pack('<Q', sentinel))
        mem.write(it2 + 0x38, struct.pack('<ffff', 15.0, 25.0, 35.0, 6000.0))
        mem.write(it2 + 0x50, struct.pack('<Q', desc2))
        mem.write(desc1, struct.pack('<Q', name1))
        mem.write(desc1 + 0x18, struct.pack('<iii', 1, 2, 3))
        mem.write(name1, b'Orion Nebula Sector\x00')
        mem.write(desc2, struct.pack('<Q', name2))
        mem.write(desc2 + 0x18, struct.pack('<iii', 4, 5, 6))
        mem.write(name2, b'Barnard Loop\x00')
        gfn_buf = mem.read_bytes(gfn, 0x3A0)

        s_ser = _FakeGalMapSession(mem)
        s_wl = _FakeGalMapSession(mem)
        s_wl.supports_walk_list = True
        walk_calls: list[dict] = []

        def _walk_list(**kw):
            walk_calls.append(kw)
            cur = kw['head_addr']
            ext = kw['extract_ranges']
            nodes = []
            while cur != kw['sentinel'] and len(nodes) < kw['max_nodes']:
                raw = mem.read_bytes(cur, kw['node_read_size'])
                nxt = struct.unpack_from('<Q', raw, kw['next_off'])[0]
                nodes.append({
                    'addr': cur,
                    'owner_slot': cur,
                    'next': nxt,
                    'bytes': b''.join(raw[off:off + sz] for off, sz in ext),
                })
                cur = nxt
            return {'nodes': tuple(nodes)}

        s_wl.walk_list = _walk_list
        reader = NativeGalaxyMapReader()
        res_ser, ok_ser = reader._scan_region_octree(s_ser, gfn, gfn_buf, (0.0, 0.0, 0.0))
        res_wl, ok_wl = reader._scan_region_octree(s_wl, gfn, gfn_buf, (0.0, 0.0, 0.0))
        self.assertTrue(ok_ser)
        self.assertTrue(ok_wl)
        self.assertEqual(res_wl, res_ser)
        self.assertEqual(len(res_wl), 2)
        self.assertEqual(len(walk_calls), 1)

        s_wl.walk_list = lambda **_kw: (_ for _ in ()).throw(NativeReadError('walk_failed'))
        _res_err, ok_err = reader._scan_region_octree(s_wl, gfn, gfn_buf, (0.0, 0.0, 0.0))
        self.assertFalse(ok_err)

    def test_read_cstr_safe_repropagates_packet_anchor_changed(self) -> None:
        from native.collector.packet_session import PacketAnchorChanged

        class _AnchorFailSess:
            def read(self, *_a):
                raise PacketAnchorChanged(1, 'owner_anchor_mismatch')

        with self.assertRaises(PacketAnchorChanged):
            NativeGalaxyMapReader._read_cstr_safe(_AnchorFailSess(), 0x20000, 0x30000, 0x30000)

        class _NonAnchorFailSess:
            def read(self, *_a):
                raise NativeReadError('range_not_readable')

        self.assertEqual(
            NativeGalaxyMapReader._read_cstr_safe(_NonAnchorFailSess(), 0x20000, 0x30000, 0x30000),
            '',
        )

        # End-to-end: PacketAnchorChanged in _read_cstr_safe aborts attempt 1 cleanly and retries attempt 2
        mem, _ = self._build_synthetic_galaxy_map()
        sess = _FakeGalMapSession(mem)
        orig_read = sess.read
        seen_cstr = [0]

        def flaky_read(addr, size, slot, expected, span):
            if size == 48 and addr == 0x1771115092F:
                seen_cstr[0] += 1
                if seen_cstr[0] == 1:
                    sess.packet_id = None
                    raise PacketAnchorChanged(1, 'owner_anchor_mismatch')
            return orig_read(addr, size, slot, expected, span)

        sess.read = flaky_read
        reader = NativeGalaxyMapReader()
        snap = reader.read_galaxy_map(sess, {'pid': 100, 'creation': '1', 'build_id': BUILD_ID}, max_attempts=2)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(seen_cstr[0], 2)
        self.assertEqual(snap.selected_star.star_system, 'WISE J004945')


if __name__ == '__main__':
    unittest.main()
