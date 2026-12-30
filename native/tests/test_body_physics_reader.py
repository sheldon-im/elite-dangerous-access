"""Offline synthetic collector tests for P2-M2 body physics & SensorSystem +0xB40 rings."""
from __future__ import annotations

import math
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.core.body_profile_resolvers import (
    resolve_body_physics_offsets,
    resolve_system_ring_offsets,
)
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.hubs.ship_state import (
    KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
    NearbyBodyView,
    NearbyRingView,
    ShipBodyPhysicsView,
    ShipStateHub,
    SystemBodiesCache,
    read_system_bodies,
)
from native.hubs.ship_state.bridges.radar_models import (
    RADAR_INST_READ_SIZE,
    RADAR_VIEWS_OFFSET,
    VIEW_PAIRS_OFFSET,
    radar_visible_offset,
)
from native.hubs.ship_state.bridges.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD
from native.tests.test_ship_state_hub import _encode_cobra_ref_string, _encode_cobra_xor_float

BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
BUILD_ED5A = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
MOD_BASE = 0x7FF600000000
SHIP_ENTITY = 0x20EE416D908


class _SyntheticCollectorSession:
    """In-memory collector session enforcing owner/packet invariants and optional batch reads."""

    def __init__(self, *, build_id: str = BUILD_4502, supports_read_batch: bool = True) -> None:
        self.build_id = build_id
        self.module_base = MOD_BASE
        self.game = {'pid': 4502, 'creation': '134409790599029478', 'build_id': build_id}
        self.supports_vtable_scan = True
        self.supports_fast_packet = True
        self.supports_read_batch = supports_read_batch
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_pid = 1
        self._module_mem: dict[int, bytes] = {}
        self._heap: dict[int, bytearray] = {}
        self.vtable_hits: dict[int, tuple[int, ...]] = {}
        self.read_addrs: list[int] = []
        self.raise_on_addr: dict[int, Exception] = {}
        self.invalidate_on_addr: set[int] = set()
        self.end_validated: bool = True
        self.discard_calls: int = 0

    def put_module(self, rva: int, data: bytes) -> None:
        self._module_mem[rva] = bytes(data)

    def put_heap(self, addr: int, buf: bytes | bytearray) -> None:
        self._heap[addr] = buf if isinstance(buf, bytearray) else bytearray(buf)

    def _read_raw(self, addr: int, size: int) -> bytes:
        self.read_addrs.append(addr)
        if addr in self.invalidate_on_addr:
            self.packet_id = None
            raise PacketAnchorChanged(self._next_pid, 'simulated_anchor_change')
        if addr in self.raise_on_addr:
            raise self.raise_on_addr[addr]
        for base, buf in self._heap.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off:off + size])
        raise NativeReadError(f'unmapped_addr:{hex(addr)}+{hex(size)}')

    def scan_vtable(self, vtable_rva: int, *, max_hits: int = 8, max_ms: int = 3000) -> tuple[int, ...]:
        return self.vtable_hits.get(vtable_rva, ())

    def begin(self, max_commands: int, max_elapsed_ms: int, *, fast: bool = False) -> dict:
        self.packet_id = self._next_pid
        self._next_pid += 1
        return {'packet_id': self.packet_id}

    def end(self) -> dict:
        self.packet_id = None
        return {'validated': self.end_validated}

    def end_retry(self) -> dict:
        return self.end()

    def discard(self) -> None:
        self.discard_calls += 1
        self.packet_id = None

    def module_batch(self, ranges) -> list[bytes]:
        out: list[bytes] = []
        for rva, size in ranges:
            raw = self._module_mem.get(rva)
            out.append(raw[:size] if (raw is not None and len(raw) >= size) else (b'\x00' * size))
        return out

    def read(self, addr: int, size: int, anchor: int = 0, expected: int = 0, span: int = 0) -> bytes:
        if expected and span and (addr < expected or addr + size > expected + span):
            raise ValueError(f'span_out_of_bounds:{hex(addr)}+{hex(size)} not in {hex(expected)}+{hex(span)}')
        return self._read_raw(addr, size)

    def read_batch(self, requests) -> list[bytes]:
        return [self.read(*req) for req in requests]

    def object_fields(self, address: int, vtable_rva: int, fields) -> dict[tuple[int, int], bytes]:
        vt = struct.unpack('<Q', self._read_raw(address, 8))[0]
        if vt != self.module_base + vtable_rva:
            self.packet_id = None
            raise PacketAnchorChanged(self._next_pid, 'object_vtable_mismatch')
        return {(off, sz): self._read_raw(address + off, sz) for off, sz in fields}


def _alloc_component(
    sess: _SyntheticCollectorSession,
    build_id: str,
    name: str,
    slab_addr: int,
    size: int,
    *,
    entity: int = SHIP_ENTITY,
) -> tuple[int, bytearray]:
    specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[build_id]}
    sp = specs[name]
    sess.put_module(sp.pool_rva + sp.slab_offset, struct.pack('<Q', slab_addr))
    slab_sz = max(0x4000, size + sp.instance_offset)
    buf = bytearray(slab_sz)
    struct.pack_into('<Q', buf, 0x48, slab_sz)
    if sp.vtable_rva is not None:
        struct.pack_into('<Q', buf, sp.instance_offset, MOD_BASE + sp.vtable_rva)
    struct.pack_into('<Q', buf, sp.instance_offset + 0x38, entity)
    sess.put_heap(slab_addr, buf)
    return slab_addr + sp.instance_offset, buf


def _setup_fuel_anchor(sess: _SyntheticCollectorSession, build_id: str) -> None:
    _, fm_buf = _alloc_component(sess, build_id, 'FuelManager', 0x20EB3000000, 0x300)
    sub = 0x80 + 0x58
    struct.pack_into('<Q', fm_buf, sub + 0x110, _encode_cobra_xor_float(16.0))
    struct.pack_into('<Q', fm_buf, sub + 0x130, _encode_cobra_xor_float(14.0))
    struct.pack_into('<Q', fm_buf, sub + 0x150, _encode_cobra_xor_float(0.5))
    struct.pack_into('<Q', fm_buf, sub + 0x170, _encode_cobra_xor_float(0.4))
    struct.pack_into('<d', fm_buf, sub + 0x1E8, 0.0005)


def _setup_body_physics(
    sess: _SyntheticCollectorSession,
    *,
    is_star: bool = False,
    body_id: int = (3 << 55) | 0x123456,
    name: str = 'Matet 1',
    distance_m: float = 2_500_000.0,
    radius_m: float = 4_200_000.0,
    right_ax: tuple[float, float, float] = (0.0, 0.0, -1.0),
    up_ax: tuple[float, float, float] = (0.0, 1.0, 0.0),
    fwd_ax: tuple[float, float, float] = (1.0, 0.0, 0.0),
    here: tuple[float, float, float] = (-2_500_000.0, 0.0, 0.0),
    place_body_id: int | None = None,
    body_vt_override: int | None = None,
) -> tuple[int, int, bytearray]:
    bp = resolve_body_physics_offsets(BUILD_4502)
    assert bp is not None

    body_addr = 0x20EB4100000
    name_addr = 0x20EB4200000
    body_buf = bytearray(0x800)
    vt_rva = body_vt_override if body_vt_override is not None else (bp.star_body_vt_rva if is_star else bp.planet_body_vt_rva)
    struct.pack_into('<Q', body_buf, 0x00, MOD_BASE + vt_rva)
    struct.pack_into('<Q', body_buf, bp.body_id_off, body_id)
    if is_star:
        struct.pack_into('<f', body_buf, bp.star_radius_off, float(radius_m))
    else:
        struct.pack_into('<d', body_buf, bp.planet_radius_off, float(radius_m))
    sess.put_heap(body_addr, body_buf)
    sess.put_heap(name_addr, _encode_cobra_ref_string(name))

    _, cm_buf = _alloc_component(sess, BUILD_4502, 'CruiseModeComponent', 0x20EB3100000, bp.cruise_read_size)
    struct.pack_into('<QQ', cm_buf, 0x80 + bp.cruise_body_off, body_addr, name_addr)
    struct.pack_into('<d', cm_buf, 0x80 + bp.cruise_body_distance_off, distance_m)

    _, sl_buf = _alloc_component(sess, BUILD_4502, 'SpaceLocationComponent', 0x20EB3200000, bp.place_read_size)
    p_bid = body_id if place_body_id is None else place_body_id
    struct.pack_into('<Q', sl_buf, 0x80 + bp.place_body_id_off, p_bid)
    struct.pack_into(
        '<15d',
        sl_buf,
        0x80 + bp.place_axes_off,
        right_ax[0], right_ax[1], right_ax[2], 0.0,
        up_ax[0], up_ax[1], up_ax[2], 0.0,
        fwd_ax[0], fwd_ax[1], fwd_ax[2], 0.0,
        here[0], here[1], here[2],
    )
    return body_addr, name_addr, sl_buf


def _setup_sensor_system_model(
    sess: _SyntheticCollectorSession,
    *,
    sys_addr: int = 0x1122334455,
    own_pos: tuple[float, float, float] = (1.5e11, -2.0e10, 3.0e10),
    own_axes: tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]] = (
        (0.0, 0.0, -1.0),  # ship right = world -Z
        (0.0, 1.0, 0.0),   # ship up = world +Y
        (1.0, 0.0, 0.0),   # ship fwd = world +X
    ),
    ring_axes: tuple[tuple[float, float, float], tuple[float, float, float]] = (
        (1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
    ),
    ring_edges: tuple[float, float] = (1.2e7, 2.8e7),
    planet_pos: tuple[float, float, float] | None = None,
    cstr_names: bool = True,
) -> dict[str, int]:
    sr = resolve_system_ring_offsets(BUILD_4502)
    bp = resolve_body_physics_offsets(BUILD_4502)
    assert sr is not None and bp is not None
    recipe = KNOWN_SENSOR_RECIPES_BY_BUILD[BUILD_4502]
    radar_vt = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_4502]['RadarRenderSystem']
    vis_off = radar_visible_offset(BUILD_4502)
    assert vis_off is not None
    # Quantize own_pos to float32 matching TransformComponent storage before computing relative offsets.
    own_pos = struct.unpack('<3f', struct.pack('<3f', *own_pos))
    if planet_pos is None:
        planet_pos = (own_pos[0] + 5.0e6, own_pos[1] + 1.0e6, own_pos[2] - 2.0e6)

    radar_sys = 0x20EC0100000
    views_arr = 0x20EC0110000
    view_addr = 0x20EC0120000
    pairs_arr = 0x20EC0130000
    rinst_addr = 0x20EC0140000
    ss_base = 0x20EC0200000
    radar_obj = ss_base + recipe['radar_obj_to_sensor_offset']

    sys_buf = bytearray(0x100)
    struct.pack_into('<Q', sys_buf, 0x00, MOD_BASE + radar_vt)
    struct.pack_into('<QQ', sys_buf, RADAR_VIEWS_OFFSET, 1, views_arr)
    sess.put_heap(radar_sys, sys_buf)
    sess.put_heap(views_arr, struct.pack('<Q', view_addr))
    view_buf = bytearray(0x80)
    struct.pack_into('<QQ', view_buf, VIEW_PAIRS_OFFSET, 1, pairs_arr)
    sess.put_heap(view_addr, view_buf)
    sess.put_heap(pairs_arr, struct.pack('<QQ', radar_obj, rinst_addr))
    rinst_buf = bytearray(RADAR_INST_READ_SIZE)
    rinst_buf[vis_off] = 1
    sess.put_heap(rinst_addr, rinst_buf)
    sess.vtable_hits[radar_vt] = (radar_sys,)

    own_xf = 0x20EC0300000
    model_ptr = 0x20EC0400000
    ss_buf = bytearray(0xC00)
    struct.pack_into('<Q', ss_buf, 0, MOD_BASE + sr.sensor_vtable_rva)
    struct.pack_into('<Q', ss_buf, sr.own_xform_off, own_xf)
    struct.pack_into('<Q', ss_buf, sr.model_ptr_off, model_ptr)
    sess.put_heap(ss_base, ss_buf)

    xf_buf = bytearray(0x440)
    struct.pack_into('<Q', xf_buf, 0, MOD_BASE + recipe['xform_dynamic_vtable_rva'])
    xf_buf[0x410] = 1
    own_r, own_u, own_f = own_axes
    struct.pack_into('<3f', xf_buf, 0x188 + 0x00, *own_r)
    struct.pack_into('<3f', xf_buf, 0x188 + 0x10, *own_u)
    struct.pack_into('<3f', xf_buf, 0x188 + 0x20, *own_f)
    struct.pack_into('<3f', xf_buf, 0x188 + 0x30, *own_pos)
    sess.put_heap(own_xf, xf_buf)

    # 6 entries in system model:
    # 0: Star (children 1..3), 1: Planet (children 3..5), 2: Asteroid Belt (children 5..6),
    # 3: Moon (child of Planet), 4: Planetary Ring (child of Planet), 5: Belt Ring (child of Belt -> MUST ignore!)
    count = 6
    places_ptr = 0x20EC0500000
    desc_ptr = 0x20EC0600000
    model_buf = bytearray(0x400)
    struct.pack_into('<Q', model_buf, sr.model_system_addr_off, sys_addr)
    struct.pack_into('<Q', model_buf, sr.model_body_count_off, count)
    struct.pack_into('<Q', model_buf, sr.places_off, places_ptr)
    struct.pack_into('<Q', model_buf, sr.descriptions_count_off, count)
    struct.pack_into('<Q', model_buf, sr.descriptions_off, desc_ptr)
    sess.put_heap(model_ptr, model_buf)

    places_buf = bytearray(count * sr.places_stride)
    star_pos = (own_pos[0] + 1.0e10, own_pos[1], own_pos[2])
    moon_pos = (planet_pos[0], planet_pos[1] + 2.0e6, planet_pos[2])
    belt_pos = (own_pos[0] - 5.0e8, own_pos[1], own_pos[2])

    for idx, pos in enumerate((star_pos, planet_pos, belt_pos, moon_pos, planet_pos, belt_pos)):
        struct.pack_into('<3d', places_buf, idx * sr.places_stride + sr.place_pos_off, *pos)
    for idx in (4, 5):
        ax, nrm = ring_axes
        struct.pack_into('<3d', places_buf, idx * sr.places_stride + sr.place_axes_off, *ax)
        struct.pack_into('<3d', places_buf, idx * sr.places_stride + sr.place_normal_off, *nrm)
    sess.put_heap(places_ptr, places_buf)

    entries = [
        (1, 2, 0x20EC0700000),  # 0: star, children 1,2
        (3, 2, 0x20EC0701000),  # 1: planet, children 3,4
        (5, 1, 0x20EC0702000),  # 2: belt, child 5
        (0, 0, 0x20EC0703000),  # 3: moon
        (0, 0, 0x20EC0704000),  # 4: planetary ring
        (0, 0, 0x20EC0705000),  # 5: belt ring (parent kind=4 -> rejected)
    ]
    desc_arr = bytearray(count * sr.desc_entry_size)
    for idx, (first, ch, ptr) in enumerate(entries):
        struct.pack_into('<IIQ', desc_arr, idx * sr.desc_entry_size, first, ch, ptr)
    sess.put_heap(desc_ptr, desc_arr)

    specs = (
        (0, bp.star_body_vt_rva, sys_addr, 1, 'Matet', 6.5e8, None),
        (1, bp.planet_body_vt_rva, (1 << 55) | sys_addr, 2, 'Matet 1', 5.2e6, None),
        (2, 0, (2 << 55) | sys_addr, 4, 'Matet A Belt', None, None),
        (3, bp.planet_body_vt_rva, (3 << 55) | sys_addr, 2, 'Matet 1 a', 1.1e6, None),
        (4, 0, (4 << 55) | sys_addr, sr.ring_kind_code, 'Matet 1 A Ring', None, ring_edges),
        (5, 0, (5 << 55) | sys_addr, sr.ring_kind_code, 'Matet A Belt Cluster', None, ring_edges),
    )
    for idx, vt_rva, bid, kind_code, nm, rad, edges in specs:
        d_addr = entries[idx][2]
        n_addr = 0x20EC0800000 + idx * 0x100
        dbuf = bytearray(sr.ring_read_limit)
        if vt_rva:
            struct.pack_into('<Q', dbuf, 0, MOD_BASE + vt_rva)
        struct.pack_into('<Q', dbuf, sr.desc_body_id_off, bid)
        struct.pack_into('<I', dbuf, sr.desc_kind_off, kind_code)
        struct.pack_into('<Q', dbuf, sr.desc_name_off, n_addr)
        if rad is not None:
            if kind_code == 1:
                struct.pack_into('<f', dbuf, bp.star_radius_off, rad)
            else:
                struct.pack_into('<d', dbuf, bp.planet_radius_off, rad)
        if edges is not None:
            struct.pack_into('<d', dbuf, sr.ring_inner_off, edges[0])
            struct.pack_into('<d', dbuf, sr.ring_outer_off, edges[1])
        sess.put_heap(d_addr, dbuf)
        if cstr_names:
            raw_n = nm.encode('utf-8') + b'\x00' + bytes(96)
            sess.put_heap(n_addr, raw_n)
        else:
            sess.put_heap(n_addr, _encode_cobra_ref_string(nm))

    return {
        'radar_obj': radar_obj,
        'ss_base': ss_base,
        'places_ptr': places_ptr,
        'desc_ptr': desc_ptr,
        'planet_desc_addr': entries[1][2],
        'ring_desc_addr': entries[4][2],
    }


class BodyPhysicsReaderTests(unittest.TestCase):
    def test_planet_and_star_body_physics_ruf_and_batch_modes(self) -> None:
        planet_id = (3 << 55) | 0x123456
        star_id = 0x123456

        for use_batch in (True, False):
            with self.subTest(batch=use_batch):
                # Ship rotated: right=(0,0,-1), up=(0,1,0), fwd=(1,0,0); ship at (-2500km, 0, 0)
                # Center is at (0,0,0) -> vector to center is (+2500km, 0, 0) -> pure ship +forward (0, 0, +1)!
                sess = _SyntheticCollectorSession(build_id=BUILD_4502, supports_read_batch=use_batch)
                _setup_fuel_anchor(sess, BUILD_4502)
                _setup_body_physics(
                    sess,
                    is_star=False,
                    body_id=planet_id,
                    name='Matet 1',
                    distance_m=2_500_000.0,
                    radius_m=4_200_000.0,
                    right_ax=(0.0, 0.0, -1.0),
                    up_ax=(0.0, 1.0, 0.0),
                    fwd_ax=(1.0, 0.0, 0.0),
                    here=(-2_500_000.0, 0.0, 0.0),
                )
                hub = ShipStateHub()
                snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                self.assertIsNotNone(snap)
                assert snap is not None and snap.body_physics is not None
                bp = snap.body_physics
                self.assertIsInstance(bp, ShipBodyPhysicsView)
                self.assertEqual(bp.name, 'Matet 1')
                self.assertAlmostEqual(bp.distance_m or 0.0, 2_500_000.0, places=1)
                self.assertAlmostEqual(bp.radius_m or 0.0, 4_200_000.0, places=1)
                self.assertTrue(bp.is_planet)
                self.assertFalse(bp.is_star)
                self.assertTrue(bp.same_place)
                self.assertEqual(bp.body_id, planet_id)
                assert bp.direction_ruf is not None
                # Must be RUF (0, 0, 1) — NOT RFU (0, 1, 0)!
                self.assertAlmostEqual(bp.direction_ruf[0], 0.0, places=5)
                self.assertAlmostEqual(bp.direction_ruf[1], 0.0, places=5)
                self.assertAlmostEqual(bp.direction_ruf[2], 1.0, places=5)

                # Now test a star with ship at (0, -5e8, 0) and standard identity axes -> center is pure ship +up (0, +1, 0)!
                _setup_body_physics(
                    sess,
                    is_star=True,
                    body_id=star_id,
                    name='Matet',
                    distance_m=5.0e8,
                    radius_m=6.5e8,
                    right_ax=(1.0, 0.0, 0.0),
                    up_ax=(0.0, 1.0, 0.0),
                    fwd_ax=(0.0, 0.0, 1.0),
                    here=(0.0, -5.0e8, 0.0),
                )
                snap_star = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap_star is not None and snap_star.body_physics is not None
                st = snap_star.body_physics
                self.assertTrue(st.is_star)
                self.assertFalse(st.is_planet)
                self.assertTrue(st.same_place)
                self.assertAlmostEqual(st.radius_m or 0.0, 6.5e8, delta=100.0)
                assert st.direction_ruf is not None
                self.assertAlmostEqual(st.direction_ruf[0], 0.0, places=5)
                self.assertAlmostEqual(st.direction_ruf[1], 1.0, places=5)
                self.assertAlmostEqual(st.direction_ruf[2], 0.0, places=5)

    def test_legacy_ed5a_and_unknown_build_fail_closed_none(self) -> None:
        self.assertIsNone(resolve_body_physics_offsets(BUILD_ED5A))
        self.assertIsNone(resolve_system_ring_offsets(BUILD_ED5A))

        sess_ed5a = _SyntheticCollectorSession(build_id=BUILD_ED5A)
        _setup_fuel_anchor(sess_ed5a, BUILD_ED5A)
        hub = ShipStateHub()
        snap = hub.read_snapshot(sess_ed5a, sess_ed5a.game, include_status=False, include_telemetry=True)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertIsNone(snap.body_physics)
        self.assertEqual(snap.nearby_bodies, ())
        self.assertEqual(snap.nearby_rings, ())

        bodies, rings = read_system_bodies(sess_ed5a, radar_obj_addr=0x20EC0100000, build_id=BUILD_ED5A)
        self.assertEqual((bodies, rings), ((), ()))

        sess_unk = _SyntheticCollectorSession(build_id='0' * 64)
        self.assertIsNone(ShipStateHub().read_snapshot(sess_unk, sess_unk.game, include_status=False, include_telemetry=True))
        self.assertEqual(read_system_bodies(sess_unk, radar_obj_addr=0x20EC0100000, build_id='0' * 64), ((), ()))

    def test_normal_space_no_cruise_component_returns_empty_body_physics_view(self) -> None:
        sess = _SyntheticCollectorSession(build_id=BUILD_4502)
        _setup_fuel_anchor(sess, BUILD_4502)
        hub = ShipStateHub()
        snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
        assert snap is not None and snap.body_physics is not None
        self.assertFalse(snap.body_physics.is_planet)
        self.assertFalse(snap.body_physics.is_star)
        self.assertIsNone(snap.body_physics.distance_m)
        self.assertIsNone(snap.body_physics.direction_ruf)

    def test_space_location_validation_fails_closed_on_malformed_id_or_axes(self) -> None:
        planet_id = (2 << 55) | 0x999
        cases = (
            ('body_id_mismatch', {'body_id': planet_id, 'place_body_id': (3 << 55) | 0x999}),
            ('planet_zero_top_bits', {'body_id': 0x999, 'place_body_id': 0x999}),
            ('scaled_right_axis', {'right_ax': (0.5, 0.0, 0.0)}),
            ('inflated_up_axis', {'up_ax': (0.0, 1.5, 0.0)}),
            ('non_orthogonal_axes', {'right_ax': (1.0, 0.0, 0.0), 'up_ax': (1.0, 0.0, 0.0), 'fwd_ax': (0.0, 0.0, 1.0)}),
            ('nan_pos', {'here': (float('nan'), 0.0, 1000.0)}),
            ('too_close', {'here': (0.2, 0.0, 0.0)}),
        )
        for label, overrides in cases:
            with self.subTest(case=label):
                sess = _SyntheticCollectorSession(build_id=BUILD_4502)
                _setup_fuel_anchor(sess, BUILD_4502)
                _setup_body_physics(sess, body_id=overrides.get('body_id', planet_id), **{
                    k: v for k, v in overrides.items() if k != 'body_id'
                })
                hub = ShipStateHub()
                snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap is not None and snap.body_physics is not None
                self.assertTrue(snap.body_physics.is_planet)
                self.assertFalse(snap.body_physics.same_place)
                self.assertIsNone(snap.body_physics.direction_ruf)

    def test_system_bodies_and_rings_decoding_cache_reuse_and_ruf_transform(self) -> None:
        for cstr in (True, False):
            with self.subTest(cstr_names=cstr):
                sess = _SyntheticCollectorSession(build_id=BUILD_4502)
                _setup_fuel_anchor(sess, BUILD_4502)
                refs = _setup_sensor_system_model(sess, cstr_names=cstr)

                cache = SystemBodiesCache()
                bodies, rings = read_system_bodies(
                    sess,
                    radar_obj_addr=refs['radar_obj'],
                    build_id=BUILD_4502,
                    cache=cache,
                )
                self.assertEqual(len(bodies), 3)
                self.assertEqual(len(rings), 1)

                by_name = {b.name: b for b in bodies}
                self.assertEqual(by_name['Matet'].kind, 'star')
                self.assertAlmostEqual(by_name['Matet'].radius_m or 0.0, 6.5e8, delta=100.0)
                self.assertEqual(by_name['Matet 1'].kind, 'planet')
                self.assertAlmostEqual(by_name['Matet 1'].radius_m or 0.0, 5.2e6, places=1)
                self.assertEqual(by_name['Matet 1 a'].kind, 'moon')
                self.assertAlmostEqual(by_name['Matet 1 a'].radius_m or 0.0, 1.1e6, places=1)

                # Ship axes: right=(0,0,-1), up=(0,1,0), fwd=(1,0,0); planet delta = (+5e6, +1e6, -2e6)
                # RUF = (dot(delta, right), dot(delta, up), dot(delta, fwd)) = (+2e6, +1e6, +5e6) / dist
                p1 = by_name['Matet 1']
                exp_dist = math.sqrt(5e6 ** 2 + 1e6 ** 2 + 2e6 ** 2)
                self.assertAlmostEqual(p1.distance_m, exp_dist, places=1)
                self.assertAlmostEqual(p1.direction_ruf[0], 2e6 / exp_dist, places=5)
                self.assertAlmostEqual(p1.direction_ruf[1], 1e6 / exp_dist, places=5)
                self.assertAlmostEqual(p1.direction_ruf[2], 5e6 / exp_dist, places=5)

                # Ring: world axis=(1,0,0), normal=(0,1,0) -> axis_ruf=(0,0,1), normal_ruf=(0,1,0)
                r0 = rings[0]
                self.assertIsInstance(r0, NearbyRingView)
                self.assertEqual(r0.name, 'Matet 1 A Ring')
                self.assertEqual(r0.parent_body_id, p1.body_id)
                self.assertAlmostEqual(r0.inner_m, 1.2e7, places=1)
                self.assertAlmostEqual(r0.outer_m, 2.8e7, places=1)
                self.assertAlmostEqual(r0.axis_ruf[2], 1.0, places=5)
                self.assertAlmostEqual(r0.normal_ruf[1], 1.0, places=5)
                self.assertAlmostEqual(r0.center_distance_m, exp_dist, places=1)

                # Second tick reuses SystemBodiesCache without re-reading descriptions (+0x3A8),
                # while dynamically updated places (+0x388) are reflected!
                sess.read_addrs.clear()
                own_f32 = struct.unpack('<3f', struct.pack('<3f', 1.5e11, -2.0e10, 3.0e10))
                new_ppos = (own_f32[0] + 8.0e6, own_f32[1], own_f32[2])
                sr = resolve_system_ring_offsets(BUILD_4502)
                assert sr is not None
                struct.pack_into('<3d', sess._heap[refs['places_ptr']], 1 * sr.places_stride + sr.place_pos_off, *new_ppos)
                struct.pack_into('<3d', sess._heap[refs['places_ptr']], 4 * sr.places_stride + sr.place_pos_off, *new_ppos)

                bodies2, rings2 = read_system_bodies(
                    sess,
                    radar_obj_addr=refs['radar_obj'],
                    build_id=BUILD_4502,
                    cache=cache,
                )
                self.assertNotIn(refs['desc_ptr'], sess.read_addrs)
                self.assertNotIn(refs['ring_desc_addr'], sess.read_addrs)
                p1_2 = next(b for b in bodies2 if b.name == 'Matet 1')
                self.assertAlmostEqual(p1_2.distance_m, 8.0e6, places=1)
                self.assertAlmostEqual(p1_2.direction_ruf[2], 1.0, places=5)
                self.assertAlmostEqual(rings2[0].center_distance_m, 8.0e6, places=1)

    def test_ring_validation_rejects_bad_edges_and_non_orthonormal_axes(self) -> None:
        for label, bad_edges, bad_axes in (
            ('inner_too_small', (5.0e4, 2.0e7), ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0))),
            ('inner_ge_outer', (3.0e7, 2.0e7), ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0))),
            ('non_unit_normal', (1.2e7, 2.8e7), ((1.0, 0.0, 0.0), (0.0, 0.5, 0.0))),
            ('non_ortho_axes', (1.2e7, 2.8e7), ((1.0, 0.0, 0.0), (1.0, 0.0, 0.0))),
        ):
            with self.subTest(case=label):
                sess = _SyntheticCollectorSession(build_id=BUILD_4502)
                refs = _setup_sensor_system_model(sess, ring_edges=bad_edges, ring_axes=bad_axes)
                bodies, rings = read_system_bodies(
                    sess,
                    radar_obj_addr=refs['radar_obj'],
                    build_id=BUILD_4502,
                )
                self.assertEqual(len(bodies), 3)
                self.assertEqual(rings, ())

    def test_ship_state_hub_include_system_bodies_flag_and_graceful_errors(self) -> None:
        sess = _SyntheticCollectorSession(build_id=BUILD_4502)
        _setup_fuel_anchor(sess, BUILD_4502)
        _setup_body_physics(sess)
        refs = _setup_sensor_system_model(sess)

        hub = ShipStateHub()
        # Default include_system_bodies=False must NOT touch SensorSystem +0xB40 model
        snap_no_sys = hub.read_snapshot(
            sess,
            sess.game,
            include_status=False,
            include_radar=True,
            include_system_bodies=False,
            include_telemetry=True,
        )
        self.assertIsNotNone(snap_no_sys)
        assert snap_no_sys is not None
        self.assertIsNotNone(snap_no_sys.body_physics)
        self.assertTrue(snap_no_sys.body_physics.is_planet)
        self.assertEqual(snap_no_sys.nearby_bodies, ())
        self.assertEqual(snap_no_sys.nearby_rings, ())
        self.assertNotIn(refs['places_ptr'], sess.read_addrs)

        # include_system_bodies=True populates nearby_bodies & nearby_rings
        snap_with_sys = hub.read_snapshot(
            sess,
            sess.game,
            include_status=False,
            include_radar=False,
            include_system_bodies=True,
            include_telemetry=False,
        )
        assert snap_with_sys is not None
        self.assertEqual(len(snap_with_sys.nearby_bodies), 3)
        self.assertEqual(len(snap_with_sys.nearby_rings), 1)
        self.assertIsInstance(snap_with_sys.nearby_bodies[0], NearbyBodyView)
        self.assertIsInstance(snap_with_sys.nearby_rings[0], NearbyRingView)

        # Non-invalidated NativeReadError on CruiseMode body ptr fails gracefully to empty ShipBodyPhysicsView
        sess_err = _SyntheticCollectorSession(build_id=BUILD_4502)
        _setup_fuel_anchor(sess_err, BUILD_4502)
        body_addr, _name_addr, _sl = _setup_body_physics(sess_err)
        sess_err.raise_on_addr[body_addr] = NativeReadError('transient_body_read_fail')
        hub_err = ShipStateHub()
        snap_err = hub_err.read_snapshot(sess_err, sess_err.game, include_status=False, include_telemetry=True)
        assert snap_err is not None and snap_err.body_physics is not None
        self.assertFalse(snap_err.body_physics.is_planet)
        self.assertIsNone(snap_err.body_physics.distance_m)

        # Invalidated PacketAnchorChanged during telemetry packet rolls back safely
        sess_inv = _SyntheticCollectorSession(build_id=BUILD_4502)
        _setup_fuel_anchor(sess_inv, BUILD_4502)
        body_inv, _nm_inv, _sl_inv = _setup_body_physics(sess_inv)
        sess_inv.invalidate_on_addr.add(body_inv)
        hub_inv = ShipStateHub()
        self.assertIsNone(hub_inv.read_snapshot(sess_inv, sess_inv.game, include_status=False, include_telemetry=True))
        self.assertIsNone(hub_inv.latest_snapshot())

        # PacketAnchorChanged during read_system_bodies does not poison SystemBodiesCache
        sr = resolve_system_ring_offsets(BUILD_4502)
        assert sr is not None
        cache = SystemBodiesCache()
        # First warm the cache cleanly, then inject PacketAnchorChanged on the first places read.
        read_system_bodies(sess, radar_obj_addr=refs['radar_obj'], build_id=BUILD_4502, cache=cache)
        sess.invalidate_on_addr.add(refs['places_ptr'] + sr.place_pos_off)
        b_fail, r_fail = read_system_bodies(
            sess,
            radar_obj_addr=refs['radar_obj'],
            build_id=BUILD_4502,
            cache=cache,
        )
        self.assertEqual((b_fail, r_fail), ((), ()))
        self.assertIsNone(sess.packet_id)
        # Cache key remains intact from prior valid read (was not corrupted)
        self.assertIsNotNone(cache.system_key)

        # Fresh cache on invalidated packet does not record partial system_key
        fresh_cache = SystemBodiesCache()
        self.assertEqual(
            read_system_bodies(sess, radar_obj_addr=refs['radar_obj'], build_id=BUILD_4502, cache=fresh_cache),
            ((), ()),
        )
        self.assertIsNone(fresh_cache.system_key)

    def test_long_cobra_ref_name_up_to_80_bytes_and_unvalidated_null_model_packet(self) -> None:
        from native.hubs.ship_state.bridges.system_bodies import read_system_bodies_checked

        sess = _SyntheticCollectorSession(build_id=BUILD_4502)
        refs = _setup_sensor_system_model(sess, cstr_names=False)
        long_ring_name = 'Praea Euq AB-C d1-1234567890123456789012345678901234567890 1 A Ring'  # 67 bytes (> 64, <= 80)
        self.assertEqual(len(long_ring_name.encode('utf-8')), 67)
        sess.put_heap(0x20EC0800000 + 4 * 0x100, _encode_cobra_ref_string(long_ring_name))
        _bodies, rings, ok = read_system_bodies_checked(
            sess, radar_obj_addr=refs['radar_obj'], build_id=BUILD_4502,
        )
        self.assertTrue(ok)
        self.assertEqual(len(rings), 1)
        self.assertEqual(rings[0].name, long_ring_name)

        # When model_ptr is null and end_retry reports validated=False, read_system_bodies_checked fails closed (ok=False)
        sr = resolve_system_ring_offsets(BUILD_4502)
        assert sr is not None
        struct.pack_into('<Q', sess._heap[refs['ss_base']], sr.model_ptr_off, 0)
        sess.end_validated = False
        b0, r0, ok0 = read_system_bodies_checked(sess, radar_obj_addr=refs['radar_obj'], build_id=BUILD_4502)
        self.assertEqual((b0, r0, ok0), ((), (), False))
        sess.end_validated = True
        b1, r1, ok1 = read_system_bodies_checked(sess, radar_obj_addr=refs['radar_obj'], build_id=BUILD_4502)
        self.assertEqual((b1, r1, ok1), ((), (), True))


if __name__ == '__main__':
    unittest.main()
