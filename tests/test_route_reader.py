"""Offline tests for build-keyed PlayerRouteManager sentinel offsets (Refs #39)."""
from __future__ import annotations

from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.dashboard import SCOOPABLE_STAR_CLASSES
from elite_access.flight_monitor import format_route_readiness
from elite_access.i18n import use_language
from native.data_flow.models import DataFlowSnapshot, LocationRouteView
from native.data_flow.route_reader import (
    KNOWN_ROUTE_POOLS_BY_BUILD,
    NativeRouteReader,
    _SOL_ORIGIN,
    route_sentinel_offset,
)

BUILD_ED5A = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
BUILD_ACF = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
BUILD_AB6 = 'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e'
BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'

MODULE_BASE = 0x140000000
SLAB_ADDR = 0x24110000000
INST_OFFSET = 0x80
INST_ADDR = SLAB_ADDR + INST_OFFSET

FIVE_HOP_ROUTE = (
    ('Matet', 1213084977515, (28.0, -32.0, 42.0), 5),      # K
    ('Dromi', 1213084977516, (25.4, -31.1, 41.6), 4),      # G
    ('Wolfsegen', 1213084977517, (21.0, -28.0, 40.0), 6),  # M
    ('Tarnkappe', 1213084977518, (17.5, -24.0, 39.2), 6),  # M
    ('Sharur', 1213084977519, (14.2, -20.5, 38.0), 5),     # K
)


class _FakeMemorySession:
    def __init__(self, build_id: str, pool_rva: int, vtable_rva: int) -> None:
        self.build_id = build_id
        self.module_base = MODULE_BASE
        self.connection_failed = False
        self._mem: dict[int, bytes] = {}
        self._mod_words: dict[int, bytes] = {pool_rva + 0x30: struct.pack('<Q', SLAB_ADDR)}
        self.write(INST_ADDR, struct.pack('<Q', MODULE_BASE + vtable_rva))

    def write(self, addr: int, data: bytes) -> None:
        self._mem[addr] = data

    def module_batch(self, reqs: list[tuple[int, int]]) -> list[bytes]:
        return [self._mod_words.get(off, b'\x00' * size)[:size] for off, size in reqs]

    def read(self, addr: int, size: int, *_args) -> bytes:
        for base, blob in self._mem.items():
            end = base + len(blob)
            if base <= addr and addr + size <= end:
                rel = addr - base
                return blob[rel:rel + size]
        return b''


def _build_route_session(
    build_id: str,
    sentinel_off: int,
    entries: tuple[tuple[str, int, tuple[float, float, float], int], ...],
    *,
    poison_legacy_0x168: bool = False,
) -> _FakeMemorySession:
    spec = KNOWN_ROUTE_POOLS_BY_BUILD[build_id][0]
    sess = _FakeMemorySession(build_id, spec.pool_rva, spec.vtable_rva or 0)
    sentinel = INST_ADDR + sentinel_off
    slab_buf = bytearray(0x240)
    struct.pack_into('<Q', slab_buf, INST_OFFSET, MODULE_BASE + (spec.vtable_rva or 0))
    if poison_legacy_0x168:
        # Reproduce the exact shifted garbage observed at inst + 0x168 on live 4.5.0.2.
        struct.pack_into(
            '<QQQQ',
            slab_buf,
            INST_OFFSET + 0x168,
            0xFFFFFFFF,
            0x24112F76C50,
            INST_ADDR + 0x150,
            0x24112F76C50,
        )

    if not entries:
        struct.pack_into('<QQQQ', slab_buf, INST_OFFSET + sentinel_off, sentinel, sentinel, 0, 0)
        sess.write(SLAB_ADDR, bytes(slab_buf))
        return sess

    node_addrs = [0x24120000000 + idx * 0x100 for idx in range(len(entries))]
    str_addrs = [0x24130000000 + idx * 0x100 for idx in range(len(entries))]
    struct.pack_into(
        '<QQQQ',
        slab_buf,
        INST_OFFSET + sentinel_off,
        node_addrs[0],
        node_addrs[-1],
        sentinel + 0x10,
        len(entries),
    )
    sess.write(SLAB_ADDR, bytes(slab_buf))

    for idx, (name, sys_addr, (sx, sy, sz), sclass) in enumerate(entries):
        nxt = node_addrs[idx + 1] if idx + 1 < len(entries) else sentinel
        prv = node_addrs[idx - 1] if idx > 0 else sentinel
        encoded = name.encode('utf-8')
        sess.write(
            str_addrs[idx],
            struct.pack('<QQI', len(encoded), len(encoded) + 1, 1) + encoded + b'\x00',
        )
        gx, gy, gz = sx + _SOL_ORIGIN[0], sy + _SOL_ORIGIN[1], sz + _SOL_ORIGIN[2]
        sess.write(
            node_addrs[idx],
            struct.pack('<QQQfffIQI', nxt, prv, sys_addr, gx, gy, gz, 0, str_addrs[idx], sclass).ljust(0x38, b'\x00'),
        )
    return sess


class NativeRouteReader4502Tests(unittest.TestCase):
    def test_4502_synthetic_route_reads_all_five_hops_and_formats_readiness_ko_en(self) -> None:
        self.assertEqual(route_sentinel_offset(BUILD_4502), 0x180)
        sess = _build_route_session(BUILD_4502, 0x180, FIVE_HOP_ROUTE, poison_legacy_0x168=True)
        reader = NativeRouteReader()
        hops = reader.read_in_packet(sess, {'build_id': BUILD_4502}, build_id=BUILD_4502)

        self.assertIsNotNone(hops)
        assert hops is not None
        self.assertIsNone(reader.last_reject_reason)
        self.assertEqual(
            [h.star_system for h in hops],
            ['Matet', 'Dromi', 'Wolfsegen', 'Tarnkappe', 'Sharur'],
        )
        self.assertEqual([h.star_class for h in hops], ['K', 'G', 'M', 'M', 'K'])
        self.assertIsNone(hops[0].distance_ly)
        self.assertTrue(all(h.distance_ly is not None and h.distance_ly > 0 for h in hops[1:]))

        nav_route = DataFlowSnapshot(
            location_route=LocationRouteView(route_hops=hops, route_remaining_jumps=len(hops) - 1),
        ).to_nav_route_dict()

        for lang, next_dromi, next_sharur, no_route, arrived in (
            ('ko', '다음 도약 Dromi', '다음 도약 Sharur', '설정된 경로 없음', '경로 최종 성계 도착'),
            ('en', 'Next jump Dromi', 'Next jump Sharur', 'No route plotted', 'Arrived at final route system'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                start_txt = format_route_readiness(
                    system_name='Matet',
                    destination='Sharur',
                    fuel_main=13.6,
                    fuel_capacity=16.0,
                    supercruise=False,
                    docked=False,
                    mass_locked=True,
                    fsd_cooldown=False,
                    fsd_charging=False,
                    nav_route=nav_route,
                    scoopable_classes=SCOOPABLE_STAR_CLASSES,
                )
                self.assertIn(next_dromi, start_txt)
                self.assertNotIn(no_route, start_txt)
                self.assertNotIn(arrived, start_txt)

                late_txt = format_route_readiness(
                    system_name='Tarnkappe',
                    destination='Sharur',
                    fuel_main=4.0,
                    fuel_capacity=16.0,
                    supercruise=True,
                    docked=False,
                    mass_locked=False,
                    fsd_cooldown=False,
                    fsd_charging=False,
                    nav_route=nav_route,
                    scoopable_classes=SCOOPABLE_STAR_CLASSES,
                )
                self.assertIn(next_sharur, late_txt)
                self.assertNotIn(no_route, late_txt)

    def test_ed5a8f8c_legacy_0x168_sentinel_still_reads_cleanly(self) -> None:
        self.assertEqual(route_sentinel_offset(BUILD_ED5A), 0x168)
        sess = _build_route_session(BUILD_ED5A, 0x168, FIVE_HOP_ROUTE[:3])
        reader = NativeRouteReader()
        hops = reader.read_in_packet(sess, {'build_id': BUILD_ED5A}, build_id=BUILD_ED5A)
        self.assertIsNotNone(hops)
        assert hops is not None
        self.assertEqual([h.star_system for h in hops], ['Matet', 'Dromi', 'Wolfsegen'])
        self.assertIsNone(reader.last_reject_reason)

    def test_4502_empty_route_returns_empty_tuple(self) -> None:
        sess = _build_route_session(BUILD_4502, 0x180, (), poison_legacy_0x168=True)
        reader = NativeRouteReader()
        hops = reader.read_in_packet(sess, {'build_id': BUILD_4502}, build_id=BUILD_4502)
        self.assertEqual(hops, ())
        self.assertIsNone(reader.last_reject_reason)

    def test_unverified_builds_fail_closed(self) -> None:
        for bid in (BUILD_ACF, BUILD_AB6):
            with self.subTest(build=bid[:8]):
                self.assertIsNone(route_sentinel_offset(bid))
                spec = KNOWN_ROUTE_POOLS_BY_BUILD[bid][0]
                sess = _FakeMemorySession(bid, spec.pool_rva, spec.vtable_rva or 0)
                reader = NativeRouteReader()
                self.assertIsNone(reader.read_in_packet(sess, {'build_id': bid}, build_id=bid))
                self.assertEqual(reader.last_reject_reason, 'unsupported_sentinel_build')

        self.assertIsNone(route_sentinel_offset('0' * 64))
        self.assertIsNone(route_sentinel_offset(''))
        self.assertIsNone(route_sentinel_offset(None))

    def test_shifted_or_corrupted_header_fails_closed_and_logs_once(self) -> None:
        sentinel = INST_ADDR + 0x180
        cases = (
            ('garbage_count', 0xFFFFFFFF, 0x24112F76C50, INST_ADDR + 0x150, 0x24112F76C50),
            ('garbage_ptr_zero_count', 0xFFFFFFFF, 0x24112F76C50, INST_ADDR + 0x150, 0),
            ('self_next_nonzero_count', sentinel, 0x24112F76C50, INST_ADDR + 0x150, 3),
            ('self_prev_nonzero_count', 0x24112F76C50, sentinel, INST_ADDR + 0x150, 3),
            ('both_self_nonzero_count', sentinel, sentinel, INST_ADDR + 0x150, 3),
        )
        for label, h_next, h_prev, h_set, h_count in cases:
            with self.subTest(case=label):
                spec = KNOWN_ROUTE_POOLS_BY_BUILD[BUILD_4502][0]
                sess = _FakeMemorySession(BUILD_4502, spec.pool_rva, spec.vtable_rva or 0)
                slab_buf = bytearray(0x240)
                struct.pack_into('<Q', slab_buf, INST_OFFSET, MODULE_BASE + (spec.vtable_rva or 0))
                struct.pack_into('<QQQQ', slab_buf, INST_OFFSET + 0x180, h_next, h_prev, h_set, h_count)
                sess.write(SLAB_ADDR, bytes(slab_buf))

                reader = NativeRouteReader()
                with self.assertLogs('native.data_flow.route_reader', level='WARNING') as cm:
                    self.assertIsNone(reader.read_in_packet(sess, {'build_id': BUILD_4502}, build_id=BUILD_4502))
                    self.assertIsNone(reader.read_in_packet(sess, {'build_id': BUILD_4502}, build_id=BUILD_4502))
                    reader.invalidate()
                    self.assertEqual(reader.reject_count, 0)
                    self.assertIsNone(reader.last_reject_reason)
                    self.assertIsNone(reader.read_in_packet(sess, {'build_id': BUILD_4502}, build_id=BUILD_4502))
                self.assertEqual(reader.last_reject_reason, 'bad_header')
                self.assertEqual(reader.reject_count, 1)
                self.assertEqual(len(cm.output), 1)


if __name__ == '__main__':
    unittest.main()
