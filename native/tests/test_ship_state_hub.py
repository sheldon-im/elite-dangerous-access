"""Offline unit tests for ShipStateHub, 1-hop collision/docking fast paths, and Dashboard wiring."""
from __future__ import annotations

import math
import struct
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard import ShipDashboard
from native.hubs.ship_state.bridges.collision import (
    BODY_XFORM_PTR_OFFSET,
    CW_HIT0_DIST_OFFSET,
    CW_HIT0_NORMAL_OFFSET,
    CW_HIT0_PT_OFFSET,
    CW_IMPACT_PT_OFFSET,
    CW_IMPACT_STATE_OFFSET,
    CW_OUTER_BODY_PTR_OFFSET,
    CW_SWEEP_HIT_COUNT_OFFSET,
    CW_SWEEP_START_OFFSET,
    XFORM_MATRIX_OFFSET,
    CollisionBridgeCache,
    read_collision_spatial,
)
from native.hubs.ship_state.bridges.docking import (
    COMP_AUX_OFFSET,
    COMP_ORIENT_OFFSET,
    COMP_PAD_XYZ4_OFFSET,
    COMP_PHASE_OFFSET,
    COMP_REQUEST_GRANTED_OFFSET,
    DockingBridgeCache,
    MODE_DOCKED,
    MODE_PAD_ACTIVE,
    read_docking_pad_state,
)
from native.hubs.ship_state import (
    KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
    ShipAssistView,
    ShipCargoView,
    ShipComputerView,
    ShipEngineView,
    ShipFuelView,
    ShipHeatView,
    ShipNavTargetView,
    ShipPhysicsView,
    ShipStateHub,
    ShipStateSnapshot,
    decode_cobra_xor_bool,
    decode_cobra_xor_float,
    format_nav_distance,
    format_ship_telemetry_summary,
)


VERIFIED_BUILD = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
MOD_BASE = 0x7FF600000000
SHIP_ENTITY = 0x20EE416D908


def _encode_cobra_xor_float(value: float, mask: int = 0xA5A51234) -> int:
    bits = struct.unpack('<I', struct.pack('<f', float(value)))[0]
    low = bits ^ mask
    return (mask << 32) | low


def _encode_cobra_xor_bool(value: bool, mask: int = 0x5A) -> int:
    lo = (mask ^ (1 if value else 0)) & 0xFF
    return ((mask & 0xFF) << 8) | lo


def _encode_cobra_ref_string(text: str) -> bytes:
    raw = text.encode('utf-8')
    hdr = struct.pack('<QQI', len(raw), max(len(raw), 16), 1)
    return hdr + raw + b'\x00' + bytes(max(0, 128 - len(raw)))


class _SyntheticShipSession:
    """In-memory synthetic collector session modeling Cobra 1-hop ship pools."""

    def __init__(self, *, build_id: str = VERIFIED_BUILD, module_base: int = MOD_BASE) -> None:
        self.build_id = build_id
        self.module_base = module_base
        self.game = {'pid': 66944, 'creation': '134409790599029478', 'build_id': build_id}
        self.identity = {'module_base': hex(module_base)}
        self.supports_vtable_scan = True
        self.supports_fast_packet = True
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_pid = 1
        self.scan_calls: list[int] = []
        self._module_mem: dict[int, bytes] = {}
        self._heap: dict[int, bytearray] = {}

    def put_module(self, rva: int, data: bytes) -> None:
        self._module_mem[rva] = bytes(data)

    def put_heap(self, addr: int, buf: bytes | bytearray) -> None:
        self._heap[addr] = buf if isinstance(buf, bytearray) else bytearray(buf)

    def _read_raw(self, addr: int, size: int) -> bytes:
        for base, buf in self._heap.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off:off + size])
        raise ValueError(f'unmapped_addr:{hex(addr)}+{hex(size)}')

    def scan_vtable(self, vtable_rva: int, *, max_hits: int = 8, max_ms: int = 3000) -> tuple[int, ...]:
        self.scan_calls.append(vtable_rva)
        return ()

    def begin(self, max_commands: int, max_elapsed_ms: int, *, fast: bool = False) -> dict:
        self.packet_id = self._next_pid
        self._next_pid += 1
        return {'packet_id': self.packet_id}

    def end(self) -> dict:
        self.packet_id = None
        return {'validated': True}

    def end_retry(self) -> dict:
        return self.end()

    def discard(self) -> None:
        self.packet_id = None

    def module_batch(self, ranges) -> list[bytes]:
        out: list[bytes] = []
        for rva, size in ranges:
            raw = self._module_mem.get(rva)
            if raw is not None and len(raw) >= size:
                out.append(raw[:size])
            else:
                out.append(b'\x00' * size)
        return out

    def read(self, addr: int, size: int, anchor: int, expected: int, span: int) -> bytes:
        return self._read_raw(addr, size)

    def object_fields(self, address: int, vtable_rva: int, fields) -> dict[tuple[int, int], bytes]:
        vt = struct.unpack('<Q', self._read_raw(address, 8))[0]
        if vt != self.module_base + vtable_rva:
            raise ValueError('object_vtable_mismatch')
        return {(off, sz): self._read_raw(address + off, sz) for off, sz in fields}


def _build_full_ship_session(
    *,
    is_being_scanned: bool = True,
    docking_phase: int = 7,
    docking_request_granted: bool = False,
) -> _SyntheticShipSession:
    sess = _SyntheticShipSession()
    specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
    next_slab = 0x20EB3000000

    def alloc_comp(name: str, size: int, *, entity: int = SHIP_ENTITY) -> tuple[int, bytearray]:
        nonlocal next_slab
        sp = specs[name]
        slab = next_slab
        next_slab += 0x10000
        sess.put_module(sp.pool_rva + sp.slab_offset, struct.pack('<Q', slab))
        slab_sz = max(0x4000, size + sp.instance_offset)
        buf = bytearray(slab_sz)
        struct.pack_into('<Q', buf, 0x48, slab_sz)
        inst = slab + sp.instance_offset
        if sp.vtable_rva is not None:
            struct.pack_into('<Q', buf, sp.instance_offset, MOD_BASE + sp.vtable_rva)
        struct.pack_into('<Q', buf, sp.instance_offset + 0x38, entity)
        sess.put_heap(slab, buf)
        return inst, buf

    # 1. StatusManager (ExternalToolsDataStore)
    st_inst, st_buf = alloc_comp('ExternalToolsDataStore', 0x200, entity=0x20EE416DE10)
    st_off = 0x80
    st_buf[st_off + 0x98 + 0] = 1  # Docked
    struct.pack_into('<3i', st_buf, st_off + 0xD4, 2, 8, 2)
    struct.pack_into('<q', st_buf, st_off + 0x100, 619739)
    struct.pack_into('<f', st_buf, st_off + 0x118, 2.0)
    struct.pack_into('<f', st_buf, st_off + 0x11C, 0.2023)

    # 2. FuelManager
    _, fm_buf = alloc_comp('FuelManager', 0x300)
    base = 0x80 + 0x58
    struct.pack_into('<Q', fm_buf, base + 0x110, _encode_cobra_xor_float(2.0))
    struct.pack_into('<Q', fm_buf, base + 0x130, _encode_cobra_xor_float(1.75))
    struct.pack_into('<Q', fm_buf, base + 0x150, _encode_cobra_xor_float(0.30))
    struct.pack_into('<Q', fm_buf, base + 0x170, _encode_cobra_xor_float(0.202307))
    struct.pack_into('<d', fm_buf, base + 0x1E8, 0.00011778)

    # 3. VesselHeatComponent + HeatManager
    vh_inst, vh_buf = alloc_comp('VesselHeatComponent', 0x200)
    hm_addr = 0x20EB9100000
    hm_buf = bytearray(0x200)
    struct.pack_into('<Q', hm_buf, 0, MOD_BASE + 0x550F3E8)
    struct.pack_into('<Q', hm_buf, 0x138, _encode_cobra_xor_float(80.24))
    struct.pack_into('<Q', hm_buf, 0x158, _encode_cobra_xor_float(140.0))
    sess.put_heap(hm_addr, hm_buf)
    struct.pack_into('<Q', vh_buf, 0x80 + 0xC8, hm_addr)
    struct.pack_into('<f', vh_buf, 0x80 + 0x188, 0.5731)

    # 4. CargoBuckets
    _, cb_buf = alloc_comp('CargoBuckets', 0x380)
    struct.pack_into('<i', cb_buf, base + 0x288, 6)
    struct.pack_into('<i', cb_buf, base + 0x28C, 2)
    struct.pack_into('<f', cb_buf, base + 0x298, 2.0)

    # 5. ShipPhysicsComponent + physics_body
    _, sp_buf = alloc_comp('ShipPhysicsComponent', 0x500)
    body_addr = 0x20EB9200000
    body_buf = bytearray(0x240)
    # Identity orthonormal basis rotated cleanly
    struct.pack_into(
        '<16f',
        body_buf,
        0x90,
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        10.0, 20.0, 30.0, 1.0,
    )
    struct.pack_into('<f', body_buf, 0x164, 44.9)
    struct.pack_into('<3f', body_buf, 0x1E0, 0.0, 0.0, 120.0)
    struct.pack_into('<3f', body_buf, 0x1F0, 0.0, 0.1, 0.0)
    sess.put_heap(body_addr, body_buf)
    struct.pack_into('<Q', sp_buf, base + 0x408, body_addr)

    # 6. ShipHyperdriveComponent (state 3 = charging in live flight)
    _, fsd_buf = alloc_comp('ShipHyperdriveComponent', 0x820)
    fsd_buf[base + 0x700] = 3  # charging
    struct.pack_into('<f', fsd_buf, base + 0x748, 7.5)
    struct.pack_into('<f', fsd_buf, base + 0x758, 15.0)
    struct.pack_into('<f', fsd_buf, base + 0x75C, 0.0)
    struct.pack_into('<f', fsd_buf, base + 0x764, 5.0)

    # 6b. EngineSystem (normal-space speed)
    _, eng_buf = alloc_comp('EngineSystem', 0x700)
    struct.pack_into('<f', eng_buf, base + 0x638, 0.5)
    struct.pack_into('<f', eng_buf, base + 0x644, 0.75)
    struct.pack_into('<f', eng_buf, base + 0x648, 120.0)

    # 7. DockingComputer & AutoCruise
    _, dc_buf = alloc_comp('DockingComputer', 0x420)
    struct.pack_into('<i', dc_buf, base + 0x360, 40)
    struct.pack_into('<i', dc_buf, base + 0x364, 2)
    dc_buf[base + 0x373] = 1
    dc_buf[base + 0x377] = 1

    _, ac_buf = alloc_comp('AutoCruise', 0x2C0)
    struct.pack_into('<i', ac_buf, base + 0x1E0, 1)

    # 8. ScanWarning
    sw_inst, sw_buf = alloc_comp('ScanWarning', 0x3A0)
    list_head = sw_inst + 0x58 + 0x2F0
    first_node = (0x20EB9990000 if is_being_scanned else list_head)
    struct.pack_into('<Q', sw_buf, base + 0x2F0, first_node)

    # 9. TargettingSystem
    _, ts_buf = alloc_comp('TargettingSystem', 0x480)
    ts_buf[base + 0x310] = 1
    ts_buf[base + 0x311] = 1
    ts_buf[base + 0x3C8] = 1
    struct.pack_into('<Q', ts_buf, base + 0x3D8, 0x20EB9330000)

    # 10. VesselAltitudeComponent & ShipNightVision
    _, va_buf = alloc_comp('VesselAltitudeComponent', 0x480)
    va_buf[base + 0x3D8] = 1
    struct.pack_into('<f', va_buf, base + 0x3C8, 412.5)

    _, nv_buf = alloc_comp('ShipNightVision', 0x200)
    nv_buf[base + 0x149] = 1

    # 11. CollisionWarning (1-hop!)
    _, cw_buf = alloc_comp('CollisionWarning', 0x600)
    outer_body = 0x20EB9400000
    xform_addr = 0x20EB9500000
    ob_buf = bytearray(0x60)
    struct.pack_into('<Q', ob_buf, BODY_XFORM_PTR_OFFSET, xform_addr)
    xf_buf = bytearray(0x100)
    struct.pack_into(
        '<16f',
        xf_buf,
        XFORM_MATRIX_OFFSET,
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        -100.0, 50.0, 25.0, 1.0,
    )
    sess.put_heap(outer_body, ob_buf)
    sess.put_heap(xform_addr, xf_buf)
    struct.pack_into('<ii', cw_buf, 0x80 + CW_IMPACT_STATE_OFFSET, 1, 0)
    struct.pack_into('<4f', cw_buf, 0x80 + CW_IMPACT_PT_OFFSET, -100.0, 50.0, 125.0, 0.0)
    struct.pack_into('<4f', cw_buf, 0x80 + CW_SWEEP_START_OFFSET, -100.0, 50.0, 25.0, 0.0)
    struct.pack_into('<4f', cw_buf, 0x80 + CW_SWEEP_START_OFFSET + 16, -100.0, 50.0, 225.0, 0.0)
    struct.pack_into('<I', cw_buf, 0x80 + CW_SWEEP_HIT_COUNT_OFFSET, 1)
    struct.pack_into('<4f', cw_buf, 0x80 + CW_HIT0_PT_OFFSET, -100.0, 50.0, 125.0, 0.0)
    struct.pack_into('<4f', cw_buf, 0x80 + CW_HIT0_NORMAL_OFFSET, 1.0, 0.0, 0.0, 0.0)
    struct.pack_into('<f', cw_buf, 0x80 + CW_HIT0_DIST_OFFSET, 100.0)
    struct.pack_into('<Q', cw_buf, 0x80 + CW_OUTER_BODY_PTR_OFFSET, outer_body)

    # 12. ShipDockingComponent (1-hop, sub-vtable 0x5315d28 at +0x58!)
    _, sdc_buf = alloc_comp('ShipDockingComponent', 0x700)
    struct.pack_into('<Q', sdc_buf, base, MOD_BASE + 0x5315D28)
    struct.pack_into('<i', sdc_buf, base + COMP_PHASE_OFFSET, docking_phase)
    struct.pack_into('<f', sdc_buf, base + COMP_ORIENT_OFFSET, 0.08)
    struct.pack_into('<f', sdc_buf, base + COMP_AUX_OFFSET, 0.5)
    struct.pack_into('<4f', sdc_buf, base + COMP_PAD_XYZ4_OFFSET, 1.5, 8.0, -2.0, 1.0)
    struct.pack_into('<i', sdc_buf, base + COMP_REQUEST_GRANTED_OFFSET, 1 if docking_request_granted else 0)

    return sess


class TestShipStateHub(unittest.TestCase):
    def test_decode_cobra_xor_float_exact_and_fail_closed(self) -> None:
        raw = struct.pack('<Q', _encode_cobra_xor_float(0.202307))
        val = decode_cobra_xor_float(raw, 0)
        self.assertIsNotNone(val)
        self.assertAlmostEqual(val, 0.202307, places=5)
        self.assertIsNone(decode_cobra_xor_float(raw, 4))
        # NaN fails closed
        nan_bits = 0x7FC00000
        nan_raw = struct.pack('<Q', (0x12345678 << 32) | (nan_bits ^ 0x12345678))
        self.assertIsNone(decode_cobra_xor_float(nan_raw, 0))

    def test_1hop_collision_and_docking_avoid_vtable_heap_scan(self) -> None:
        sess = _build_full_ship_session(docking_phase=3, docking_request_granted=True)
        cw_cache = CollisionBridgeCache()
        cw = read_collision_spatial(sess, game=sess.game, cache=cw_cache)
        self.assertIsNotNone(cw)
        self.assertEqual(cw.impact_state, 1)
        self.assertAlmostEqual(cw.impact_distance_m, 100.0, places=2)
        self.assertEqual(sess.scan_calls, [])

        dk_cache = DockingBridgeCache()
        dk = read_docking_pad_state(sess, game=sess.game, cache=dk_cache)
        self.assertIsNotNone(dk)
        self.assertEqual(dk.mode, MODE_PAD_ACTIVE)
        self.assertTrue(dk.active)
        self.assertEqual(dk.phase, 3)
        self.assertAlmostEqual(dk.pad_x, 1.5, places=3)
        self.assertEqual(sess.scan_calls, [])

    def test_ship_state_hub_full_snapshot_and_bilingual_format(self) -> None:
        sess = _build_full_ship_session(is_being_scanned=True, docking_phase=7)
        hub = ShipStateHub()
        snap = hub.read_snapshot(
            sess,
            sess.game,
            include_status=True,
            include_collision=True,
            include_docking=True,
            include_radar=False,
            include_telemetry=True,
            include_components=True,
        )
        self.assertIsNotNone(snap)
        self.assertEqual(snap.ship_entity_addr, SHIP_ENTITY)
        self.assertIsNotNone(snap.status)
        self.assertEqual(snap.status.balance, 619739)
        self.assertIsNotNone(snap.fuel)
        self.assertAlmostEqual(snap.fuel.main_current, 1.75, places=3)
        self.assertAlmostEqual(snap.fuel.main_capacity, 2.0, places=3)
        self.assertAlmostEqual(snap.fuel.burn_rate_t_per_hr, 0.424008, places=3)
        self.assertIsNotNone(snap.heat)
        self.assertAlmostEqual(snap.heat.heat_percent, 38.21, places=1)
        self.assertAlmostEqual(snap.heat.thermal_energy, 80.24, places=2)
        self.assertAlmostEqual(snap.heat.thermal_capacity, 140.0, places=2)
        self.assertIsNotNone(snap.cargo)
        self.assertEqual((snap.cargo.used, snap.cargo.capacity), (2, 6))
        self.assertIsNotNone(snap.physics)
        self.assertAlmostEqual(snap.physics.speed_m_s, 120.0, places=2)
        self.assertAlmostEqual(snap.physics.total_mass_t, 44.9, places=2)
        self.assertIsNotNone(snap.fsd)
        self.assertEqual(snap.fsd.state_name, 'charging')
        self.assertAlmostEqual(snap.fsd.charge_ratio, 0.5, places=3)
        self.assertIsNotNone(snap.assist)
        self.assertTrue(snap.assist.docking_computer_installed)
        self.assertTrue(snap.assist.supercruise_assist_active)
        self.assertTrue(snap.assist.is_being_scanned)
        self.assertTrue(snap.assist.has_target)
        self.assertTrue(snap.assist.target_resolved)
        self.assertTrue(snap.assist.has_subtarget)
        self.assertTrue(snap.assist.night_vision_enabled)
        self.assertAlmostEqual(snap.assist.native_altitude_m, 412.5, places=2)
        self.assertIsNotNone(snap.docking)
        self.assertEqual(snap.docking.mode, MODE_DOCKED)
        self.assertTrue(snap.docking.docked_native)
        self.assertIn('FuelManager', snap.active_components)
        self.assertEqual(sess.scan_calls, [])

        ko_txt = format_ship_telemetry_summary(snap, lang='ko')
        en_txt = format_ship_telemetry_summary(snap, lang='en')
        self.assertIn('열 38%', ko_txt)
        self.assertIn('화물 2/6t', ko_txt)
        self.assertIn('속도 120m/s', ko_txt)
        self.assertIn('스캔 감지됨', ko_txt)
        self.assertIn('heat 38%', en_txt)
        self.assertIn('cargo 2/6t', en_txt)
        self.assertIn('speed 120 m/s', en_txt)
        self.assertIn('scan detected', en_txt)
        hub.invalidate()
        self.assertIsNone(hub.latest_snapshot())

    def test_ship_state_hub_fail_closed_on_unknown_build(self) -> None:
        sess = _SyntheticShipSession(build_id='unknown-build-sha256')
        hub = ShipStateHub()
        snap = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True)
        self.assertIsNone(snap)

    def test_dashboard_uses_ship_state_hub_fallbacks(self) -> None:
        engine = AccessibilityEngine()
        snap = ShipStateSnapshot(
            ship_entity_addr=SHIP_ENTITY,
            fuel=ShipFuelView(
                main_current=1.8,
                main_capacity=2.0,
                reservoir_current=0.2,
                reservoir_capacity=0.3,
                burn_rate_t_per_s=0.000118,
            ),
            heat=ShipHeatView(heat_ratio=0.573, thermal_energy=80.2, thermal_capacity=140.0),
            cargo=ShipCargoView(used=2, capacity=6, mass_tonnes=2.0),
            physics=ShipPhysicsView(
                ship_pos=(0.0, 0.0, 0.0),
                ship_right=(1.0, 0.0, 0.0),
                ship_up=(0.0, 1.0, 0.0),
                ship_forward=(0.0, 0.0, 1.0),
                linear_velocity=(0.0, 0.0, 85.0),
                angular_velocity=(0.0, 0.0, 0.0),
                speed_m_s=85.0,
                total_mass_t=44.9,
            ),
            assist=ShipAssistView(is_being_scanned=True),
        )
        dash = ShipDashboard(engine, ship_state_snapshot_getter=lambda: snap)
        sum_items = {it.id: it.value_text for it in dash._build_category_items('summary')}
        ship_items = {it.id: it.value_text for it in dash._build_category_items('ship')}
        cm_items = {it.id: it.value_text for it in dash._build_category_items('cargo_missions')}

        self.assertIn('85', sum_items['sum.flight'])
        self.assertTrue('스캔' in sum_items['sum.warnings'] or 'scan' in sum_items['sum.warnings'].lower())
        self.assertIn('57%', ship_items['ship.hull'])
        self.assertIn('0.42', ship_items['ship.fuel'])
        self.assertIn('2', cm_items['cm.cargo'])
        self.assertIn('6', cm_items['cm.cargo'])

    def test_multi_slot_npc_in_slot0_locks_onto_player_slot2(self) -> None:
        """Regression: after star-system jump, NPCs occupy slot 0/1 while player sits at slot 2."""
        sess = _SyntheticShipSession()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        npc0_ent = 0x2101A0623E8
        npc1_ent = 0x2101A0614D0
        player_ent = 0x21012231F78

        def make_slab(name: str, slab_addr: int, slab_size: int = 0x8000) -> bytearray:
            sp = specs[name]
            sess.put_module(sp.pool_rva + sp.slab_offset, struct.pack('<Q', slab_addr))
            buf = bytearray(slab_size)
            struct.pack_into('<Q', buf, 0x48, slab_size)
            sess.put_heap(slab_addr, buf)
            return buf

        # StatusManager (player singleton): moved to slot 1 (+0x6a8) after star-system transition!
        st_buf = make_slab('ExternalToolsDataStore', 0x20EB34D8000, 0x2000)
        struct.pack_into('<Q', st_buf, 0x6A8, MOD_BASE + 0x533AEF0)
        struct.pack_into('<q', st_buf, 0x6A8 + 0x100, 642779)
        struct.pack_into('<f', st_buf, 0x6A8 + 0x118, 1.5276)
        struct.pack_into('<f', st_buf, 0x6A8 + 0x11C, 0.1281)

        # FuelManager slab: NPC at 0x80 & 0xeb8 (burn=0), Player at 0x1fc8 (burn=0.424 t/h)
        fm_buf = make_slab('FuelManager', 0x20EB3118000, 0x8000)
        for off, ent, mcur, mcap, rcur, burn in (
            (0x80, npc0_ent, 4.0, 4.0, 0.41, 0.0),
            (0xEB8, npc1_ent, 4.0, 4.0, 0.25, 0.0),
            (0x1FC8, player_ent, 1.5276, 2.0, 0.1185, 0.00011778),
        ):
            struct.pack_into('<Q', fm_buf, off, MOD_BASE + 0x550E778)
            struct.pack_into('<Q', fm_buf, off + 0x38, ent)
            sub = off + 0x58
            struct.pack_into('<Q', fm_buf, sub + 0x110, _encode_cobra_xor_float(mcap))
            struct.pack_into('<Q', fm_buf, sub + 0x130, _encode_cobra_xor_float(mcur))
            struct.pack_into('<Q', fm_buf, sub + 0x150, _encode_cobra_xor_float(0.30))
            struct.pack_into('<Q', fm_buf, sub + 0x170, _encode_cobra_xor_float(rcur))
            struct.pack_into('<d', fm_buf, sub + 0x1E8, burn)

        # VesselHeatComponent slab: NPCs at 0x80/0x850, Player at 0x11b0 (56.97%)
        vh_buf = make_slab('VesselHeatComponent', 0x20EB33F8000, 0x8000)
        for off, ent, ratio in (
            (0x80, npc0_ent, 0.438),
            (0x850, npc1_ent, 0.3774),
            (0x11B0, player_ent, 0.5697),
        ):
            struct.pack_into('<Q', vh_buf, off, MOD_BASE + 0x532DA08)
            struct.pack_into('<Q', vh_buf, off + 0x38, ent)
            struct.pack_into('<f', vh_buf, off + 0x188, ratio)

        # ShipDockingComponent slab: NPC0 phase=0 at 0x80, Player phase=3 (pad active!) at 0x50f0
        sdc_buf = make_slab('ShipDockingComponent', 0x20EB33E0000, 0x10000)
        for off, ent, phase, req in (
            (0x80, npc0_ent, 0, 0),
            (0x50F0, player_ent, 3, 1),
        ):
            struct.pack_into('<Q', sdc_buf, off, MOD_BASE + 0x5315BF8)
            struct.pack_into('<Q', sdc_buf, off + 0x38, ent)
            sub = off + 0x58
            struct.pack_into('<Q', sdc_buf, sub, MOD_BASE + 0x5315D28)
            struct.pack_into('<i', sdc_buf, sub + COMP_PHASE_OFFSET, phase)
            struct.pack_into('<4f', sdc_buf, sub + COMP_PAD_XYZ4_OFFSET, -1.25, 4.5, 2.0, 1.0)
            struct.pack_into('<i', sdc_buf, sub + COMP_REQUEST_GRANTED_OFFSET, req)

        hub = ShipStateHub()
        snap = hub.read_snapshot(
            sess,
            sess.game,
            include_status=True,
            include_collision=False,
            include_docking=True,
            include_radar=False,
            include_telemetry=True,
        )
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.status)
        self.assertEqual(snap.status.balance, 642779)
        self.assertEqual(snap.ship_entity_addr, player_ent)
        self.assertIsNotNone(snap.fuel)
        self.assertAlmostEqual(snap.fuel.main_current, 1.5276, places=3)
        self.assertAlmostEqual(snap.fuel.main_capacity, 2.0, places=3)
        self.assertIsNotNone(snap.heat)
        self.assertAlmostEqual(snap.heat.heat_percent, 37.98, places=1)
        self.assertIsNotNone(snap.docking)
        self.assertEqual(snap.docking.phase, 3)
        self.assertEqual(snap.docking.mode, MODE_PAD_ACTIVE)
        self.assertTrue(snap.docking.active)
        self.assertAlmostEqual(snap.docking.pad_x, -1.25, places=2)
        self.assertEqual(sess.scan_calls, [])

        # Far approach (phase=2 at 733m away) must NOT trigger MODE_PAD_ACTIVE early
        struct.pack_into('<i', sdc_buf, 0x50F0 + 0x58 + COMP_PHASE_OFFSET, 2)
        struct.pack_into('<4f', sdc_buf, 0x50F0 + 0x58 + COMP_PAD_XYZ4_OFFSET, 4.2, 416.0, -733.0, 1.0)
        far_dk = hub.read_docking(sess, sess.game)
        self.assertIsNotNone(far_dk)
        self.assertFalse(far_dk.active)
        self.assertEqual(far_dk.phase, 2)

        # Close over pad (phase=2 at 48m away) MUST activate pad guidance
        struct.pack_into('<4f', sdc_buf, 0x50F0 + 0x58 + COMP_PAD_XYZ4_OFFSET, -0.9, 48.0, -20.0, 1.0)
        close_dk = hub.read_docking(sess, sess.game)
        self.assertIsNotNone(close_dk)
        self.assertTrue(close_dk.active)
        self.assertEqual(close_dk.phase, 2)
        self.assertEqual(sess.scan_calls, [])

    def test_supercruise_inactive_collision_never_falls_back_to_heap_scan(self) -> None:
        """Regression: in Supercruise, outer_body is NULL; 1-hop must return None without 3s heap scan."""
        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        # Zero outer_body on CollisionWarning slot 0 (Supercruise state)
        cw_sp = specs['CollisionWarning']
        cw_slab = struct.unpack('<Q', sess.module_batch([(cw_sp.pool_rva + cw_sp.slab_offset, 8)])[0])[0]
        struct.pack_into('<Q', sess._heap[cw_slab], 0x80 + CW_OUTER_BODY_PTR_OFFSET, 0)
        # Set EngineSystem speed to 16.53c (4,954,995,712 m/s)
        eng_sp = specs['EngineSystem']
        eng_slab = struct.unpack('<Q', sess.module_batch([(eng_sp.pool_rva + eng_sp.slab_offset, 8)])[0])[0]
        struct.pack_into('<f', sess._heap[eng_slab], 0x80 + 0x58 + 0x648, 4_954_995_712.0)

        hub = ShipStateHub()
        coll = hub.read_collision(sess, sess.game)
        self.assertIsNone(coll)
        self.assertEqual(sess.scan_calls, [])

        snap = hub.read_snapshot(sess, sess.game, include_status=True, include_collision=True, include_telemetry=True)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.best_speed_c)
        self.assertAlmostEqual(snap.best_speed_c, 16.53, places=1)
        self.assertIn('16.5c', format_ship_telemetry_summary(snap, lang='ko'))
        self.assertIn('16.5c', format_ship_telemetry_summary(snap, lang='en'))
        self.assertEqual(sess.scan_calls, [])

    def test_nav_target_location_and_supercruise_approach_1hop(self) -> None:
        """Verify LocationTargetingSystem bitset map + CockpitHUD ref-strings + XOR cruise approach."""
        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}

        # 1. LocationTargetingSystem at slot 0 with 85-entry bitset hash map (cap=128)
        lts_sp = specs['LocationTargetingSystem']
        lts_slab = 0x20EB3374000
        sess.put_module(lts_sp.pool_rva + lts_sp.slab_offset, struct.pack('<Q', lts_slab))
        lts_buf = bytearray(0x2000)
        struct.pack_into('<Q', lts_buf, 0x48, 0x2000)
        struct.pack_into('<Q', lts_buf, 0x80, MOD_BASE + lts_sp.vtable_rva)
        struct.pack_into('<Q', lts_buf, 0x80 + 0x38, SHIP_ENTITY)
        lts_sub = lts_slab + 0x80 + 0x58
        map_buf_addr = 0x210251F61D0
        lt_addr = 0x20EE49005C0
        struct.pack_into('<Q', lts_buf, 0x80 + 0x58 + 0x2C0, 85)
        struct.pack_into('<Q', lts_buf, 0x80 + 0x58 + 0x2C8, 128)
        struct.pack_into('<Q', lts_buf, 0x80 + 0x58 + 0x2D0, map_buf_addr)
        struct.pack_into('<i', lts_buf, 0x80 + 0x58 + 0x38C, 12001)
        sess.put_heap(lts_slab, lts_buf)

        # Bitset (16 bytes) + 128 * 16 bytes entries; put id=12001 at bucket 5
        map_raw = bytearray(16 + 128 * 16)
        struct.pack_into('<Q', map_raw, 0, 1 << 5)
        struct.pack_into('<QQ', map_raw, 16 + 5 * 16, 12001, lt_addr)
        sess.put_heap(map_buf_addr, map_raw)

        # LocationTarget struct
        lt_raw = bytearray(0x200)
        struct.pack_into('<Q', lt_raw, 0x20, 0x0D0014E25FFE4B78)
        struct.pack_into('<d', lt_raw, 0xD0, 9000.0)
        struct.pack_into('<i', lt_raw, 0x17C, 12001)
        struct.pack_into('<I', lt_raw, 0x184, 8)
        sess.put_heap(lt_addr, lt_raw)

        # 2. CockpitDataComponent slab with CockpitHUD (vt=0x531fe28) at +0x7ab0 matching lts_sub!
        cd_sp = specs['CockpitDataComponent']
        cd_slab = 0x20EB3200000
        sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
        cd_buf = bytearray(0x10000)
        struct.pack_into('<Q', cd_buf, 0x48, 0x10000)
        hud_off = 0x7AB0
        struct.pack_into('<Q', cd_buf, hud_off, MOD_BASE + 0x531FE28)
        struct.pack_into('<Q', cd_buf, hud_off + 0x270, lts_sub)
        struct.pack_into('<i', cd_buf, hud_off + 0x1084, 8)

        str_name = 0x20EF0FFCBD0
        str_sys = 0x2102241AE10
        str_dist = 0x20EDFB52D00
        str_tok = 0x20F1145E6F0
        sess.put_heap(str_name, _encode_cobra_ref_string('Fuzong Base'))
        sess.put_heap(str_sys, _encode_cobra_ref_string('$LOCATION_system_name:#name=Orna;'))
        sess.put_heap(str_dist, _encode_cobra_ref_string('$DISTANCE:#value=5866.563965;'))
        sess.put_heap(str_tok, _encode_cobra_ref_string('$ONEILLORBIS_NAME;'))
        struct.pack_into('<Q', cd_buf, hud_off + 0xC68, str_name)
        struct.pack_into('<Q', cd_buf, hud_off + 0xC70, str_sys)
        struct.pack_into('<Q', cd_buf, hud_off + 0xC90, str_dist)
        struct.pack_into('<Q', cd_buf, hud_off + 0xCA0, str_tok)

        # Supercruise approach active & safe disengage ready!
        struct.pack_into('<Q', cd_buf, hud_off + 0x10E8, _encode_cobra_xor_float(0.0))
        struct.pack_into('<Q', cd_buf, hud_off + 0x1108, _encode_cobra_xor_float(1_000_000.0))
        struct.pack_into('<Q', cd_buf, hud_off + 0x1128, _encode_cobra_xor_float(1_000_000.0))
        struct.pack_into('<Q', cd_buf, hud_off + 0x1168, _encode_cobra_xor_float(650_000.0))
        struct.pack_into('<Q', cd_buf, hud_off + 0x1188, _encode_cobra_xor_float(420_000.0))
        struct.pack_into('<H', cd_buf, hud_off + 0x1208, _encode_cobra_xor_bool(True, 0x0F))
        struct.pack_into('<H', cd_buf, hud_off + 0x1228, _encode_cobra_xor_bool(True, 0x63))
        sess.put_heap(cd_slab, cd_buf)

        self.assertTrue(decode_cobra_xor_bool(struct.pack('<H', _encode_cobra_xor_bool(True, 0x0F)), 0))
        self.assertFalse(decode_cobra_xor_bool(struct.pack('<H', _encode_cobra_xor_bool(False, 0x0F)), 0))
        self.assertEqual(format_nav_distance(5866.5), '5.9 km')
        self.assertEqual(format_nav_distance(650_000.0), '650 km')
        self.assertEqual(format_nav_distance(2_500_000.0), '2.5 Mm')

        hub = ShipStateHub()
        snap = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.nav_target)
        nt = snap.nav_target
        self.assertTrue(nt.has_locked_target)
        self.assertEqual(nt.locked_target_id, 12001)
        self.assertEqual(nt.system_target_count, 85)
        self.assertEqual(nt.target_name, 'Fuzong Base')
        self.assertEqual(nt.target_system, 'Orna')
        self.assertEqual(nt.target_type_code, 8)
        self.assertEqual(nt.target_type_name, 'starport')
        self.assertAlmostEqual(nt.target_radius_m, 9000.0, places=1)
        self.assertAlmostEqual(nt.distance_m, 5866.56, places=1)
        self.assertEqual(nt.compass_mode, 8)
        self.assertEqual(nt.compass_mode_name, 'nav_destination')
        self.assertTrue(nt.cruise_approach_active)
        self.assertTrue(nt.safe_disengage_ready)
        self.assertTrue(nt.distance_in_range)
        self.assertFalse(nt.speed_too_fast)
        self.assertAlmostEqual(nt.best_distance_m, 650_000.0, places=1)
        self.assertAlmostEqual(nt.eta_seconds, 650_000.0 / 420_000.0, places=2)
        self.assertEqual(sess.scan_calls, [])

        # Dashboard navigation fallback uses ShipNavTargetView when HUD snapshot is absent
        engine = AccessibilityEngine()
        dash = ShipDashboard(engine, ship_state_snapshot_getter=lambda: snap)
        nav_items = {it.id: it.value_text for it in dash._build_category_items('navigation')}
        self.assertIn('Fuzong Base', nav_items['nav.destination'])
        self.assertIn('650 km', nav_items['nav.destination'])
        self.assertTrue(
            '안전 해제' in nav_items['nav.destination']
            or 'Safe disengage' in nav_items['nav.destination']
        )

    def test_live_flight_calibrations_speed_safe_disengage_docking_and_quick_keys(self) -> None:
        from datetime import datetime, timedelta, timezone
        import tempfile
        from pathlib import Path
        from elite_access.i18n import use_language
        from elite_access.official_data import StatusReader
        from native.hubs.ship_state.bridges.docking import MODE_FLIGHT, _derive_mode_from_component

        # 1. Low-speed Supercruise (<0.01c): best_speed_m_s uses nav_target.cruise_speed_m_s over 221 m/s thruster speed
        snap_low_sc = ShipStateSnapshot(
            engine=ShipEngineView(speed_m_s=221.08),
            nav_target=ShipNavTargetView(
                target_name='Archias Port',
                target_type_code=6,
                target_type_name='outpost_or_port',
                cruise_approach_active=True,
                cruise_dist_m=2_400_000_000_000.0,
                cruise_dist_max_m=1_008_921.0,
                cruise_speed_m_s=420_000.0,
                cruise_speed_max_m_s=1_000_446.0,
                safe_disengage_ready=False,
                target_closing_or_aligned=True,
            ),
        )
        self.assertAlmostEqual(snap_low_sc.best_speed_m_s, 420_000.0, places=1)
        self.assertFalse(snap_low_sc.nav_target.safe_disengage_ready)
        self.assertTrue(snap_low_sc.nav_target.target_closing_or_aligned)

        # 2. Safe disengage calibration from live CockpitHUD: +0x1208=True at 8036 Ls / 145c is NOT safe disengage
        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        cd_sp = specs['CockpitDataComponent']
        cd_slab = 0x20EB3210000
        sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
        cd_buf = bytearray(0x10000)
        struct.pack_into('<Q', cd_buf, 0x48, 0x10000)
        hud_off = 0x7AB0
        struct.pack_into('<Q', cd_buf, hud_off, MOD_BASE + 0x531FE28)
        struct.pack_into('<i', cd_buf, hud_off + 0x1084, 8)
        struct.pack_into('<Q', cd_buf, hud_off + 0x1108, _encode_cobra_xor_float(1_047_308.0))
        struct.pack_into('<Q', cd_buf, hud_off + 0x1128, _encode_cobra_xor_float(1_002_365.0))
        struct.pack_into('<Q', cd_buf, hud_off + 0x1168, _encode_cobra_xor_float(2_409_302_327_296.0))
        struct.pack_into('<Q', cd_buf, hud_off + 0x1188, _encode_cobra_xor_float(43_464_626_176.0))
        struct.pack_into('<H', cd_buf, hud_off + 0x1208, _encode_cobra_xor_bool(True, 0x0F))
        struct.pack_into('<H', cd_buf, hud_off + 0x1228, _encode_cobra_xor_bool(True, 0x63))
        sess.put_heap(cd_slab, cd_buf)
        # Inject hyperspace angular velocity spike (>10 rad/s) in physics_body
        struct.pack_into('<3f', sess._heap[0x20EB9200000], 0x1F0, 233.8, 0.0, 0.0)

        hub = ShipStateHub()
        snap_far = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True)
        self.assertIsNotNone(snap_far)
        self.assertIsNotNone(snap_far.nav_target)
        self.assertTrue(snap_far.nav_target.target_closing_or_aligned)
        self.assertFalse(snap_far.nav_target.safe_disengage_ready)
        self.assertTrue(snap_far.nav_target.speed_too_fast)
        self.assertEqual(snap_far.physics.angular_velocity, (0.0, 0.0, 0.0))

        # 3. Docking phase=3 with uninitialized (0,0,0) or mail-slot 863m stays MODE_FLIGHT; <=120m or phase=4 activates
        self.assertEqual(_derive_mode_from_component(3, True, (0.0, 0.0, 0.0)), MODE_FLIGHT)
        self.assertEqual(_derive_mode_from_component(3, True, (50.0, 411.0, -758.0)), MODE_FLIGHT)
        self.assertEqual(_derive_mode_from_component(3, True, (-4.17, 69.5, -33.21)), MODE_PAD_ACTIVE)
        self.assertEqual(_derive_mode_from_component(4, True, (0.0, 0.0, 0.0)), MODE_PAD_ACTIVE)

        # 4. Dashboard quick:fuel ('f'), quick:systems ('g'), quick:position ('a') read live RAM identically to arrows
        live_snap = ShipStateSnapshot(
            ship_entity_addr=SHIP_ENTITY,
            fuel=ShipFuelView(
                main_current=0.82,
                main_capacity=2.0,
                reservoir_current=0.24,
                reservoir_capacity=0.30,
                burn_rate_t_per_s=1.14 / 3600.0,
            ),
            assist=ShipAssistView(
                night_vision_enabled=True,
                has_native_altitude=True,
                native_altitude_m=245.0,
            ),
        )
        engine = AccessibilityEngine()
        dash = ShipDashboard(engine, ship_state_snapshot_getter=lambda: live_snap)
        dash.open()
        for lang, cap_tok, burn_tok, nv_tok in (
            ('ko', '최대 2톤', '소모 1.14t/h', '야간투시 켜짐'),
            ('en', 'capacity 2 tons', 'burn 1.14 t/h', 'Night vision on'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                qf = dash.handle_command('quick:fuel').messages[0].text
                self.assertIn('0.82', qf)
                self.assertIn(cap_tok, qf)
                self.assertIn(burn_tok, qf)
                qg = dash.handle_command('quick:systems').messages[0].text
                self.assertIn(nv_tok, qg)
                qa = dash.handle_command('quick:position').messages[0].text
                self.assertIn('245', qa)

        # 5. StatusReader stale_status reports once per stale gap (no 15x/sec diagnostic burst)
        with tempfile.TemporaryDirectory() as td:
            sp_path = Path(td) / 'Status.json'
            t0 = datetime(2026, 12, 6, 6, 36, 40, tzinfo=timezone.utc)
            sp_path.write_text(
                '{"timestamp":"2026-12-06T06:36:40Z","event":"Status","Flags":16777216}',
                encoding='utf-8',
            )
            now_box = [t0 + timedelta(seconds=20)]
            reader = StatusReader(sp_path, skip_existing=False, clock=lambda: now_box[0])
            self.assertEqual(reader.poll_samples(), [])
            d1 = reader.drain_diagnostics()
            self.assertEqual([d['code'] for d in d1], ['stale_status'])
            # Repeated polls while still stale must NOT emit duplicate stale_status diagnostics
            now_box[0] += timedelta(seconds=1)
            self.assertEqual(reader.poll_samples(), [])
            self.assertEqual(reader.drain_diagnostics(), [])

    def test_ship_computer_1hop_controller_alerts_bridge_and_pending_queue(self) -> None:
        from elite_access.i18n import use_language

        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        cd_sp = specs['CockpitDataComponent']
        cd_slab = 0x20EB3220000
        sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
        cd_buf = bytearray(0x10000)
        struct.pack_into('<Q', cd_buf, 0x48, 0x10000)

        ctrl_off = 0x9130
        ctrl_va = cd_slab + ctrl_off
        bridge_va = 0x20EF1985FB0
        res_va = 0x20EFD640010
        node_va = 0x20EF2001000
        str_va = 0x20EF2002000

        struct.pack_into('<Q', cd_buf, ctrl_off, MOD_BASE + 0x5320DB0)
        struct.pack_into('<Q', cd_buf, ctrl_off + 0x158, bridge_va)
        struct.pack_into('<i', cd_buf, ctrl_off + 0x160, 1)  # navigation_alert
        struct.pack_into('<i', cd_buf, ctrl_off + 0x164, 2)  # proximity_alert (impact)
        struct.pack_into('<i', cd_buf, ctrl_off + 0x168, 2)  # missile_alert
        struct.pack_into('<I', cd_buf, ctrl_off + 0x16C, 2)  # torpedo_alert
        struct.pack_into('<I', cd_buf, ctrl_off + 0x170, 2)  # limpet_alert
        struct.pack_into('<i', cd_buf, ctrl_off + 0x174, 2)  # heat_alert_level
        struct.pack_into('<I', cd_buf, ctrl_off + 0x17C, 1)  # flight_alert
        struct.pack_into('<i', cd_buf, ctrl_off + 0x184, 2)  # life_support_alarm
        struct.pack_into('<f', cd_buf, ctrl_off + 0x188, 135.0)  # 2:15 remaining
        struct.pack_into('<i', cd_buf, ctrl_off + 0x198, 1)  # leaving_scenario_alert
        struct.pack_into('<i', cd_buf, ctrl_off + 0x19C, 1)  # danger_indicator_visible
        # Intrusive pending message list (+0x1C8): 1 node -> back to head
        head_va = ctrl_va + 0x1C8
        struct.pack_into('<QQ', cd_buf, ctrl_off + 0x1C8, node_va, node_va)
        sess.put_heap(cd_slab, cd_buf)

        bridge_buf = bytearray(0x40)
        struct.pack_into('<Q', bridge_buf, 0x00, MOD_BASE + 0x55E8790)
        struct.pack_into('<Q', bridge_buf, 0x08, res_va)
        sess.put_heap(bridge_va, bridge_buf)

        node_buf = bytearray(0x80)
        struct.pack_into('<QQI', node_buf, 0x00, head_va, head_va, 0)
        struct.pack_into('<Q', node_buf, 0x18, str_va)
        sess.put_heap(node_va, node_buf)
        sess.put_heap(str_va, _encode_cobra_ref_string('>Frame Shift Drive Charging'))

        hub = ShipStateHub()
        snap = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True)
        self.assertIsNotNone(snap)
        sc = snap.ship_computer
        self.assertIsNotNone(sc)
        self.assertEqual(sc.navigation_alert, 1)
        self.assertEqual(sc.proximity_alert, 2)
        self.assertEqual(sc.missile_alert, 2)
        self.assertEqual(sc.torpedo_alert, 2)
        self.assertEqual(sc.limpet_alert, 2)
        self.assertEqual(sc.heat_alert_level, 2)
        self.assertEqual(sc.flight_alert, 1)
        self.assertEqual(sc.life_support_alarm, 2)
        self.assertAlmostEqual(sc.life_support_failure_s, 135.0, places=1)
        self.assertEqual(sc.best_life_support_time, '2:15')
        self.assertEqual(sc.leaving_scenario_alert, 1)
        self.assertTrue(sc.danger_indicator_visible)
        self.assertEqual(sc.info_panel_res_addr, res_va)
        self.assertEqual(sc.info_panel_res_owner_slot, bridge_va + 0x08)
        self.assertEqual(sc.pending_native_messages, ('Frame Shift Drive Charging',))
        self.assertEqual(sc.latest_message, 'Frame Shift Drive Charging')

        with use_language('ko'):
            ko_summary = format_ship_telemetry_summary(snap, lang='ko')
            self.assertIn('생명유지장치 비상 산소 2:15', ko_summary)
            self.assertIn('미사일 접근 경보', ko_summary)
            self.assertIn('어뢰 접근 경보', ko_summary)
            self.assertIn('림펫 접근 경보', ko_summary)
            self.assertIn('충돌 경고', ko_summary)
        with use_language('en'):
            en_summary = format_ship_telemetry_summary(snap, lang='en')
            self.assertIn('Emergency oxygen 2:15', en_summary)
            self.assertIn('Incoming missile', en_summary)
            self.assertIn('Incoming torpedo', en_summary)
            self.assertIn('Incoming limpet', en_summary)
            self.assertIn('Impact warning', en_summary)

        summary_dict = snap.to_summary_dict()
        self.assertEqual(summary_dict['ship_computer_latest'], 'Frame Shift Drive Charging')
        self.assertIn('Incoming torpedo', summary_dict['ship_computer_alerts'])

        # Fail-closed on unknown build
        unknown_sess = _SyntheticShipSession(build_id='0' * 64)
        self.assertIsNone(ShipStateHub().read_snapshot(unknown_sess, unknown_sess.game, include_status=False, include_telemetry=True))

    def test_ship_computer_read_merges_alerts_preserves_history_and_dashboard_surfaces(self) -> None:
        from unittest.mock import patch
        from elite_access.i18n import use_language
        from native.hubs.scaleform.models import ShipComputerSnapshot

        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        cd_sp = specs['CockpitDataComponent']
        cd_slab = 0x20EB3230000
        sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
        cd_buf = bytearray(0x10000)
        struct.pack_into('<Q', cd_buf, 0x48, 0x10000)
        ctrl_off = 0x9130
        ctrl_va = cd_slab + ctrl_off
        bridge_va = 0x20EF1986000
        res_va = 0x20EFD640090
        struct.pack_into('<Q', cd_buf, ctrl_off, MOD_BASE + 0x5320DB0)
        struct.pack_into('<Q', cd_buf, ctrl_off + 0x158, bridge_va)
        struct.pack_into('<i', cd_buf, ctrl_off + 0x164, 1)  # proximity_alert=1
        struct.pack_into('<I', cd_buf, ctrl_off + 0x16C, 2)  # torpedo_alert=2
        struct.pack_into('<i', cd_buf, ctrl_off + 0x184, 1)  # life_support_alarm=1
        struct.pack_into('<f', cd_buf, ctrl_off + 0x188, 90.0)  # 1:30
        struct.pack_into('<QQ', cd_buf, ctrl_off + 0x1C8, ctrl_va + 0x1C8, ctrl_va + 0x1C8)
        sess.put_heap(cd_slab, cd_buf)

        bridge_buf = bytearray(0x40)
        struct.pack_into('<Q', bridge_buf, 0x00, MOD_BASE + 0x55E8790)
        struct.pack_into('<Q', bridge_buf, 0x08, res_va)
        sess.put_heap(bridge_va, bridge_buf)

        hub = ShipStateHub()
        hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True)

        seen_kwargs: dict = {}

        def _fake_read_sc(session, **kwargs):
            seen_kwargs.update(kwargs)
            return ShipComputerSnapshot(
                log_last_index=4,
                log_num_added=12,
                log_any_visible=True,
                new_log_entries=('>Drive Charging', '>Align With Target', '>Align With Target'),
                middle_notification='Frame Shift Drive Supercharged',
                validated=True,
            )

        with patch('native.hubs.scaleform.hud.ship_computer.read_ship_computer_hud', side_effect=_fake_read_sc):
            enriched = hub.read_ship_computer(sess, sess.game, last_log_index=2)

        self.assertIsNotNone(enriched)
        # 1-hop direct CockpitInfoPanelApp resource anchor must be passed automatically
        self.assertEqual(seen_kwargs.get('direct_info_res'), (res_va, bridge_va + 0x08))
        # Native C++ alert states merged into returned ShipComputerSnapshot
        self.assertEqual(enriched.proximity_alarm_state, 1)
        self.assertTrue(enriched.life_support_visible)
        self.assertEqual(enriched.life_support_time, '1:30')

        latest = hub.latest_snapshot()
        self.assertIsNotNone(latest)
        self.assertIsNotNone(latest.ship_computer)
        self.assertEqual(
            latest.ship_computer.recent_messages,
            ('Drive Charging', 'Align With Target', 'Frame Shift Drive Supercharged'),
        )
        self.assertEqual(latest.ship_computer.latest_message, 'Frame Shift Drive Supercharged')

        # Subsequent telemetry-only refresh must preserve rolling Ship Computer messages
        snap_after = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True)
        self.assertEqual(
            snap_after.ship_computer.recent_messages,
            ('Drive Charging', 'Align With Target', 'Frame Shift Drive Supercharged'),
        )

        # Dashboard surfaces Ship Computer messages & 1-hop alerts in both KO and EN
        engine = AccessibilityEngine()
        dash = ShipDashboard(engine, ship_state_snapshot_getter=hub.latest_snapshot)
        for lang, oxy_tok, torp_tok, prox_tok in (
            ('ko', '생명유지장치 비상 산소 1:30', '어뢰 접근 경보', '근접 경고'),
            ('en', 'Emergency oxygen 1:30', 'Incoming torpedo', 'Proximity warning'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                sum_items = {it.id: it for it in dash._build_category_items('summary')}
                tgt_items = {it.id: it for it in dash._build_category_items('target')}
                self.assertIn(oxy_tok, sum_items['sum.warnings'].value_text)
                self.assertIn(torp_tok, sum_items['sum.warnings'].value_text)
                self.assertIn(prox_tok, sum_items['sum.warnings'].value_text)
                self.assertIn(torp_tok, tgt_items['tgt.warnings'].value_text)
                self.assertEqual(tgt_items['tgt.ship_computer'].value_text, 'Frame Shift Drive Supercharged')
                self.assertIn('Align With Target', tgt_items['tgt.ship_computer'].detail_text or '')

        # Reset clears rolling message history cleanly
        hub.reset_ship_computer()
        self.assertEqual(hub.latest_snapshot().ship_computer.recent_messages, ())

    def test_fast_packet_unvalidated_does_not_commit_or_poison_caches(self) -> None:
        from native.hubs.ship_state.bridges.collision import _try_resolve_cw_1hop
        from native.hubs.ship_state.bridges.docking import DockingBridgeCache, _try_read_docking_1hop_standalone
        from native.core.localisation import NativeLocalisationBridge
        from native.collector.packet_session import PacketAnchorChanged
        from native.core.pools import CobraPoolRegistry

        sess = _build_full_ship_session()
        seen_begin_max: list[int] = []
        orig_begin = sess.begin

        def _rec_begin(max_commands: int, max_ms: int, fast: bool = False):
            seen_begin_max.append(max_commands)
            return orig_begin(max_commands, max_ms, fast=fast)

        sess.begin = _rec_begin

        # 1. If end_retry() reports validated=False, ShipStateHub MUST NOT commit updates or cache entries.
        sess.end_retry = lambda: (setattr(sess, 'packet_id', None), {'validated': False})[1]
        hub = ShipStateHub()
        snap = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True, include_components=True)
        self.assertIsNone(snap)
        self.assertIsNone(hub.latest_snapshot())
        self.assertEqual(hub._player_ship_entity, 0)
        self.assertEqual(hub._comp_slot_cache, {})
        self.assertGreaterEqual(seen_begin_max[-1], 256)

        # 2. read_status must also drop unvalidated packets.
        self.assertIsNone(hub.read_status(sess, sess.game))
        self.assertIsNone(hub.latest_snapshot())

        # 3. PacketAnchorChanged inside invalidated packet propagates out of CobraPoolRegistry and LocalisationBridge.
        class _InvalidatedSession(_SyntheticShipSession):
            def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                self.packet_id = None
                raise PacketAnchorChanged('anchor changed mid-packet')

        inv_sess = _InvalidatedSession()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        fm_sp = specs['FuelManager']
        inv_sess.put_module(fm_sp.pool_rva + fm_sp.slab_offset, struct.pack('<Q', 0x20EB1000000))
        inv_sess.packet_id = 7
        reg = CobraPoolRegistry(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD)
        with self.assertRaises(PacketAnchorChanged):
            reg.resolve_active_components(inv_sess, inv_sess.game, names=('FuelManager',))

        # LocalisationBridge.lookup_key also re-raises PacketAnchorChanged when packet is invalidated
        from native.core.localisation import TxtOvlIndex, djb2_lower
        loc = NativeLocalisationBridge()
        loc._index = TxtOvlIndex(
            build_id=VERIFIED_BUILD,
            pid=inv_sess.game['pid'],
            creation=inv_sess.game['creation'],
            module_base=MOD_BASE,
            ovl_ptr=0x20EB1000000,
            entries_ptr=0x20EB2000000,
            entries_owner_slot=0x20EB1000138,
            entries_span=4096,
            start_idx=0,
            count=1,
            idx_bytes=struct.pack('<III', 0, djb2_lower('test'), 0),
        )
        inv_sess.packet_id = 8
        with self.assertRaises(PacketAnchorChanged):
            loc.lookup_key(inv_sess, inv_sess.game, 'test')

        # 4. Collision & Docking 1-hop return slab_valid=True on transient PacketAnchorChanged after slab resolve.
        cw_sp = specs['CollisionWarning']
        dk_sp = specs['ShipDockingComponent']
        inv_sess.put_module(cw_sp.pool_rva + cw_sp.slab_offset, struct.pack('<Q', 0x20EB3000000))
        inv_sess.put_module(dk_sp.pool_rva + dk_sp.slab_offset, struct.pack('<Q', 0x20EB4000000))
        inv_sess.packet_id = None
        cw_addr, cw_snap, cw_slab_valid = _try_resolve_cw_1hop(
            inv_sess, build_id=VERIFIED_BUILD, cw_vt=0x5337868,
        )
        self.assertIsNone(cw_addr)
        self.assertIsNone(cw_snap)
        self.assertTrue(cw_slab_valid)

        dk_cache = DockingBridgeCache(MOD_BASE)
        dk_snap, dk_slab_valid = _try_read_docking_1hop_standalone(
            inv_sess, build_id=VERIFIED_BUILD, comp_vt=0x5315D28, cache=dk_cache,
        )
        self.assertIsNone(dk_snap)
        self.assertTrue(dk_slab_valid)

    def test_ui_root_snapshot_validates_end_before_return_and_discards_on_error(self) -> None:
        from types import SimpleNamespace
        from elite_access.ui import _DefaultScaleformReader

        events: list[str] = []

        class _FakeSession:
            supports_fast_packet = True
            packet_id = None
            calls = 0

            def begin(self, max_cmds: int, max_ms: int, fast: bool = False):
                self.packet_id = 1
                events.append('begin')

            def end_retry(self):
                self.calls += 1
                self.packet_id = None
                events.append(f'end_retry:{self.calls}')
                return {'validated': self.calls >= 2}

            def discard(self):
                self.packet_id = None
                events.append('discard')

        from pathlib import Path
        reader = _DefaultScaleformReader(Path('.'))
        fake_sess = _FakeSession()
        reader._ensure_session = lambda ctx: (fake_sess, None)
        fake_hub = SimpleNamespace(read_snapshot=lambda *a, **kw: SimpleNamespace(ok=True))
        reader._ensure_root_hub = lambda: fake_hub
        ctx = SimpleNamespace(pid=1, creation='c', executable='e', build_id=VERIFIED_BUILD)

        res = reader.read_ui_root_snapshot(ctx)
        self.assertIsNotNone(res)
        self.assertEqual(events, ['begin', 'end_retry:1', 'begin', 'end_retry:2'])

    def test_ship_computer_alerts_clear_without_latch_and_dead_res_recovers(self) -> None:
        from unittest.mock import patch
        from elite_access.native_client import NativeReadError
        from native.hubs.scaleform.models import ShipComputerSnapshot

        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        cd_sp = specs['CockpitDataComponent']
        cd_slab = 0x20EB3240000
        sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
        cd_buf = bytearray(0x10000)
        struct.pack_into('<Q', cd_buf, 0x48, 0x10000)
        ctrl_off = 0x9130
        ctrl_va = cd_slab + ctrl_off
        bridge_va = 0x20EF1986100
        res_va = 0x20EFD640110
        struct.pack_into('<Q', cd_buf, ctrl_off, MOD_BASE + 0x5320DB0)
        struct.pack_into('<Q', cd_buf, ctrl_off + 0x158, bridge_va)
        struct.pack_into('<i', cd_buf, ctrl_off + 0x184, 2)  # life_support_alarm=2
        struct.pack_into('<f', cd_buf, ctrl_off + 0x188, 75.0)  # 1:15
        struct.pack_into('<QQ', cd_buf, ctrl_off + 0x1C8, ctrl_va + 0x1C8, ctrl_va + 0x1C8)
        sess.put_heap(cd_slab, cd_buf)

        bridge_buf = bytearray(0x40)
        struct.pack_into('<Q', bridge_buf, 0x00, MOD_BASE + 0x55E8790)
        struct.pack_into('<Q', bridge_buf, 0x08, res_va)
        sess.put_heap(bridge_va, bridge_buf)

        hub = ShipStateHub()
        # 1. Native life support active at t=10.0
        snap1 = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True, now_mono=10.0)
        self.assertEqual(snap1.ship_computer.life_support_alarm, 2)
        self.assertEqual(snap1.ship_computer.life_support_time, '1:15')

        # 2. Scaleform raises missile_alarm_state=2 at t=10.5 -> reflected in merged snap
        with patch(
            'native.hubs.scaleform.hud.ship_computer.read_ship_computer_hud',
            return_value=ShipComputerSnapshot(missile_alarm_state=2, danger_visible=True, validated=True),
        ):
            sc1 = hub.read_ship_computer(sess, sess.game, now_mono=10.5)
        self.assertEqual(sc1.missile_alarm_state, 2)
        self.assertTrue(sc1.danger_visible)
        self.assertTrue(sc1.life_support_visible)
        self.assertEqual(sc1.life_support_time, '1:15')

        # 3. Native life support clears (ls_a=0) and Scaleform clears all alarms at t=11.0 -> NO latch or oxygen loop!
        struct.pack_into('<i', cd_buf, ctrl_off + 0x184, 0)
        struct.pack_into('<f', cd_buf, ctrl_off + 0x188, 0.0)
        sess.put_heap(cd_slab, cd_buf)
        snap2 = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True, now_mono=11.0)
        self.assertEqual(snap2.ship_computer.life_support_alarm, 0)
        self.assertIsNone(snap2.ship_computer.life_support_time)
        self.assertIsNone(snap2.ship_computer.life_support_failure_s)

        with patch(
            'native.hubs.scaleform.hud.ship_computer.read_ship_computer_hud',
            return_value=ShipComputerSnapshot(missile_alarm_state=0, danger_visible=False, life_support_visible=False, validated=True),
        ):
            sc2 = hub.read_ship_computer(sess, sess.game, now_mono=11.2)
        self.assertEqual(sc2.missile_alarm_state, 0)
        self.assertFalse(sc2.danger_visible)
        self.assertFalse(sc2.life_support_visible)
        self.assertIsNone(sc2.life_support_time)
        self.assertEqual(hub.latest_snapshot().ship_computer.missile_alert, 0)
        self.assertFalse(hub.latest_snapshot().ship_computer.danger_indicator_visible)

        # 4. Dead direct_info_res anchor fails on first attempt -> clears anchor and retries once with None
        seen_direct: list[object] = []

        def _fail_then_ok(session, **kwargs):
            seen_direct.append(kwargs.get('direct_info_res'))
            if kwargs.get('direct_info_res') is not None:
                raise NativeReadError('stale res ptr')
            return ShipComputerSnapshot(middle_notification='Recovered', validated=True)

        with patch('native.hubs.scaleform.hud.ship_computer.read_ship_computer_hud', side_effect=_fail_then_ok):
            sc3 = hub.read_ship_computer(sess, sess.game, now_mono=11.5)
        self.assertIsNotNone(sc3)
        self.assertEqual(sc3.middle_notification, 'Recovered')
        self.assertEqual(seen_direct, [(res_va, bridge_va + 0x08), None])
        self.assertEqual(hub.latest_snapshot().ship_computer.info_panel_res_addr, 0)

        # 5. reset_ship_computer() zeroes native alerts too
        struct.pack_into('<i', cd_buf, ctrl_off + 0x164, 2)
        sess.put_heap(cd_slab, cd_buf)
        hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True, now_mono=12.0)
        self.assertEqual(hub.latest_snapshot().ship_computer.proximity_alert, 2)
        hub.reset_ship_computer()
        self.assertEqual(hub.latest_snapshot().ship_computer.proximity_alert, 0)
        self.assertIsNone(hub._native_sc_alerts)

    def test_npc_collision_not_cached_docking_slab_bounds_and_ship_hub_identity_safety(self) -> None:
        from elite_access.i18n import use_language
        from native.hubs.ship_state.bridges.collision import CollisionBridgeCache, read_collision_spatial
        from native.hubs.ship_state.bridges.docking import DockingBridgeCache, read_docking_component_1hop
        from native.hubs.ship_state import ShipNavTargetView, ShipStateSnapshot

        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}

        # 1. NPC-only CollisionWarning slab must NEVER be cached when preferred_entity is set
        cw_sp = specs['CollisionWarning']
        cw_slab = 0x20EC1000000
        sess.put_module(cw_sp.pool_rva + cw_sp.slab_offset, struct.pack('<Q', cw_slab))
        cw_buf = bytearray(0x4000)
        struct.pack_into('<Q', cw_buf, 0x48, 0x4000)
        npc_ent = 0x20EE9999000
        player_ent = 0x20EE1111000
        outer_va = 0x20EC1100000
        xform_va = 0x20EC1100200
        struct.pack_into('<Q', cw_buf, 0x80, MOD_BASE + cw_sp.vtable_rva)
        struct.pack_into('<Q', cw_buf, 0x80 + 0x38, npc_ent)
        struct.pack_into('<Q', cw_buf, 0x80 + 0x578, outer_va)
        sess.put_heap(cw_slab, cw_buf)
        outer_buf = bytearray(0x40)
        struct.pack_into('<Q', outer_buf, 0x28, xform_va)
        sess.put_heap(outer_va, outer_buf)
        xform_buf = bytearray(0x100)
        struct.pack_into('<16f', xform_buf, 0x90, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 10, 20, 30, 1)
        sess.put_heap(xform_va, xform_buf)

        cw_cache = CollisionBridgeCache()
        self.assertIsNone(
            read_collision_spatial(sess, game=sess.game, cache=cw_cache, preferred_entity=player_ent)
        )
        self.assertIsNone(cw_cache.cw_addr)

        # 2. Docking 1-hop: finds slot 1 when slot 0 is freed and player_ship_entity is None,
        # and invalidates stale comp_addr_1hop when slab relocates.
        dk_sp = specs['ShipDockingComponent']
        dk_slab = 0x20EC2000000
        sess.put_module(dk_sp.pool_rva + dk_sp.slab_offset, struct.pack('<Q', dk_slab))
        dk_buf = bytearray(0x4000)
        struct.pack_into('<Q', dk_buf, 0x48, 0x4000)
        slot1_off = 0x800
        struct.pack_into('<Q', dk_buf, slot1_off, MOD_BASE + dk_sp.vtable_rva)
        struct.pack_into('<Q', dk_buf, slot1_off + 0x38, player_ent)
        struct.pack_into('<Q', dk_buf, slot1_off + 0x58, MOD_BASE + 0x5315D28)
        struct.pack_into('<i', dk_buf, slot1_off + 0x58 + 0x4C0, 4)
        struct.pack_into('<i', dk_buf, slot1_off + 0x58 + 0x62C, 1)
        sess.put_heap(dk_slab, dk_buf)

        dk_cache = DockingBridgeCache(MOD_BASE)
        dk_cache.comp_addr_1hop = 0x20EC9999000 + 0x80 + 0x58
        dk_cache.comp_slab_1hop = 0x20EC9999000
        sess.begin(48, 600, fast=True)
        dk_snap, slab_ok = read_docking_component_1hop(
            sess, build_id=VERIFIED_BUILD, comp_vt=0x5315D28, player_ship_entity=None, cache=dk_cache,
        )
        sess.end_retry()
        self.assertTrue(slab_ok)
        self.assertIsNotNone(dk_snap)
        self.assertEqual(dk_cache.comp_slab_1hop, dk_slab)
        self.assertEqual(dk_cache.comp_addr_1hop, dk_slab + slot1_off + 0x58)

        # 3. ShipStateHub rejects conflicting/unknown build_id without returning stale _latest
        hub = ShipStateHub()
        ok_snap = hub.read_snapshot(sess, sess.game, include_status=True, include_telemetry=True)
        self.assertIsNotNone(ok_snap)
        bad_game = dict(sess.game, build_id='f' * 64)
        self.assertIsNone(hub.read_snapshot(sess, bad_game, include_status=True, include_telemetry=True))
        self.assertIsNone(hub.latest_snapshot())

        # 4. NaN/missing XOR cruise floats never fabricate safe_disengage_ready=True
        # and sub-0.01c / cruise_speed_m_s format cleanly in KO and EN.
        nav_snap = ShipStateSnapshot(
            nav_target=ShipNavTargetView(
                cruise_approach_active=True,
                cruise_speed_m_s=4_500_000.0,
                safe_disengage_ready=False,
            )
        )
        self.assertAlmostEqual(nav_snap.best_speed_c or 0.0, 4_500_000.0 / 299_792_458.0, places=4)
        km_snap = ShipStateSnapshot(
            nav_target=ShipNavTargetView(cruise_approach_active=True, cruise_speed_m_s=25_000.0)
        )
        with use_language('ko'):
            self.assertIn('25.0km/s', format_ship_telemetry_summary(km_snap, lang='ko'))
        with use_language('en'):
            self.assertIn('25.0km/s', format_ship_telemetry_summary(km_snap, lang='en'))

    def test_ship_state_package_composition_and_legacy_file_removed(self) -> None:
        import importlib.util
        from native.hubs.ship_state import (
            CockpitTelemetryMixin,
            ShipStateHub,
            ShipTelemetryReaderMixin,
            format_nav_distance,
            format_ship_telemetry_summary,
        )
        self.assertIsNone(importlib.util.find_spec('native.ship_state_hub'))
        self.assertTrue(issubclass(ShipStateHub, ShipTelemetryReaderMixin))
        self.assertTrue(issubclass(ShipStateHub, CockpitTelemetryMixin))
        self.assertTrue(callable(getattr(ShipStateHub, 'read_telemetry_in_packet', None)))
        self.assertTrue(callable(getattr(ShipStateHub, '_read_nav_and_cockpit_views', None)))
        self.assertTrue(callable(format_nav_distance))
        self.assertTrue(callable(format_ship_telemetry_summary))

    def test_read_telemetry_in_packet_default_now_mono_none_cockpit_info_ctrl(self) -> None:
        sess = _build_full_ship_session()
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        cd_sp = specs['CockpitDataComponent']
        cd_slab = 0x20EB3240000
        sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
        cd_buf = bytearray(0x10000)
        struct.pack_into('<Q', cd_buf, 0x48, 0x10000)
        ctrl_off = 0x9130
        ctrl_va = cd_slab + ctrl_off
        struct.pack_into('<Q', cd_buf, ctrl_off, MOD_BASE + 0x5320DB0)
        struct.pack_into('<i', cd_buf, ctrl_off + 0x184, 2)  # life_support_alarm=2
        struct.pack_into('<f', cd_buf, ctrl_off + 0x188, 95.0)  # 1:35
        struct.pack_into('<QQ', cd_buf, ctrl_off + 0x1C8, ctrl_va + 0x1C8, ctrl_va + 0x1C8)
        sess.put_heap(cd_slab, cd_buf)

        hub = ShipStateHub()
        res = hub.read_telemetry_in_packet(sess, sess.game)
        sc = res.get('ship_computer')
        self.assertIsNotNone(sc)
        assert sc is not None
        self.assertEqual(sc.life_support_alarm, 2)
        self.assertEqual(sc.life_support_time, '1:35')
        self.assertGreater(hub._native_sc_alerts_mono, 0.0)

    def test_build_337337_and_4502_mining_component_and_limpet_controllers_filter_npcs(self) -> None:
        builds = (
            ('337337', 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd', 0x56554A8),
            ('4.5.0.2', 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae', 0x56557E8),
        )
        for label, build_id, mm_vt in builds:
            with self.subTest(build=label):
                sess = _SyntheticShipSession(build_id=build_id)
                specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[build_id]}

                # 1. FuelManager -> establishes player SHIP_ENTITY
                fm_sp = specs['FuelManager']
                fm_slab = 0x21000010000
                sess.put_module(fm_sp.pool_rva + fm_sp.slab_offset, struct.pack('<Q', fm_slab))
                fm_buf = bytearray(0x2000)
                struct.pack_into('<Q', fm_buf, 0x48, 0x2000)
                off0 = fm_sp.instance_offset
                struct.pack_into('<Q', fm_buf, off0, MOD_BASE + fm_sp.vtable_rva)
                struct.pack_into('<Q', fm_buf, off0 + 0x38, SHIP_ENTITY)
                struct.pack_into('<Q', fm_buf, off0 + 0x58 + 0x110, _encode_cobra_xor_float(32.0))
                struct.pack_into('<Q', fm_buf, off0 + 0x58 + 0x130, _encode_cobra_xor_float(28.5))
                struct.pack_into('<Q', fm_buf, off0 + 0x58 + 0x150, _encode_cobra_xor_float(0.63))
                struct.pack_into('<Q', fm_buf, off0 + 0x58 + 0x170, _encode_cobra_xor_float(0.50))
                struct.pack_into('<d', fm_buf, off0 + 0x58 + 0x1E8, 0.00025)
                sess.put_heap(fm_slab, fm_buf)

                # 2. CockpitDataComponent + 0xBE8 -> player ModuleManager interface
                cd_sp = specs['CockpitDataComponent']
                cd_slab = 0x21000030000
                player_mm_if = 0x21000038000
                npc_mm_if = 0x21000039000
                sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
                cd_buf = bytearray(0x2000)
                struct.pack_into('<Q', cd_buf, 0x48, 0x2000)
                struct.pack_into('<Q', cd_buf, off0, MOD_BASE + cd_sp.vtable_rva)
                struct.pack_into('<Q', cd_buf, off0 + 0xBE8, player_mm_if)
                sess.put_heap(cd_slab, cd_buf)
                mm_raw = bytearray(0x80)
                struct.pack_into('<Q', mm_raw, 0, MOD_BASE + mm_vt)
                sess.put_heap(player_mm_if, mm_raw)

                # 3. ShipMiningComponent (NPC at slot 0, Player at slot 1 with 2 prospected asteroid persist IDs)
                smc_sp = specs['ShipMiningComponent']
                smc_slab = 0x21000040000
                prosp_arr = 0x21000048000
                sess.put_module(smc_sp.pool_rva + smc_sp.slab_offset, struct.pack('<Q', smc_slab))
                smc_buf = bytearray(0x2000)
                struct.pack_into('<Q', smc_buf, 0x48, 0x2000)
                struct.pack_into('<Q', smc_buf, off0, MOD_BASE + smc_sp.vtable_rva)
                struct.pack_into('<Q', smc_buf, off0 + 0x38, 0x20FF0000000)
                off1 = off0 + 0x460
                struct.pack_into('<Q', smc_buf, off1, MOD_BASE + smc_sp.vtable_rva)
                struct.pack_into('<Q', smc_buf, off1 + 0x38, SHIP_ENTITY)
                struct.pack_into('<Q', smc_buf, off1 + 0x410, 4)
                struct.pack_into('<Q', smc_buf, off1 + 0x420, 2)
                struct.pack_into('<Q', smc_buf, off1 + 0x428, prosp_arr)
                sess.put_heap(smc_slab, smc_buf)
                prosp_raw = struct.pack('<QIIQII', 0xAAA1, 7, 0, 0xBBB2, 9, 0)
                sess.put_heap(prosp_arr, prosp_raw)

                # 4. DroneControlModuleComponent slab: NPC Hatch Breaker + Player Collector + Player Multi-Limpet
                dcm_sp = specs['DroneControlModuleComponent']
                dcm_slab = 0x21000050000
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', dcm_slab))
                dcm_buf = bytearray(0x2000)
                struct.pack_into('<Q', dcm_buf, 0x48, 0x2000)

                def _write_dcm(slot_off: int, mm_ptr: int, modes: list[int], active: int, max_act: int, base_aux: int) -> None:
                    struct.pack_into('<Q', dcm_buf, slot_off, MOD_BASE + dcm_sp.vtable_rva)
                    struct.pack_into('<Q', dcm_buf, slot_off + 0xF8, mm_ptr)
                    p0, p1, p2, m_arr = base_aux, base_aux + 0x100, base_aux + 0x200, base_aux + 0x300
                    struct.pack_into('<Q', dcm_buf, slot_off + 0x2A0, p0)
                    struct.pack_into('<i', dcm_buf, slot_off + 0x2AC, 1)
                    struct.pack_into('<Q', dcm_buf, slot_off + 0x2C8, len(modes))
                    struct.pack_into('<Q', dcm_buf, slot_off + 0x2D0, m_arr)
                    struct.pack_into('<I', dcm_buf, slot_off + 0x458, active)
                    b0 = bytearray(0x80)
                    struct.pack_into('<Q', b0, 0x18, p1)
                    b1 = bytearray(0x100)
                    struct.pack_into('<Q', b1, 0x98, p2)
                    b2 = bytearray(0x40)
                    struct.pack_into('<I', b2, 0x0C, max_act)
                    bm = bytearray(len(modes) * 0x48)
                    for idx, mcode in enumerate(modes):
                        struct.pack_into('<I', bm, idx * 0x48, mcode)
                    sess.put_heap(p0, b0)
                    sess.put_heap(p1, b1)
                    sess.put_heap(p2, b2)
                    sess.put_heap(m_arr, bm)

                _write_dcm(off0, npc_mm_if, [0], 1, 1, 0x21000060000)
                _write_dcm(off0 + 0x4C0, player_mm_if, [2], 1, 2, 0x21000061000)
                _write_dcm(off0 + 0x980, player_mm_if, [2, 3], 1, 4, 0x21000062000)
                sess.put_heap(dcm_slab, dcm_buf)

                hub = ShipStateHub()
                snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertIsNotNone(snap.mining)
                assert snap.mining is not None
                self.assertEqual(snap.mining.prospected_ids, ((0xAAA1, 7), (0xBBB2, 9)))
                self.assertEqual(len(snap.mining.controllers), 2)
                self.assertTrue(all('hatch_breaker' not in c.modes for c in snap.mining.controllers))
                self.assertEqual(snap.mining.total_active_limpets, 2)
                self.assertEqual(snap.mining.total_max_limpets, 6)
                self.assertTrue(any(c.is_multi_mode and c.modes == ('collector', 'prospector') for c in snap.mining.controllers))

                # 5. Ship swap to a non-mining ship (SMC slab == 0 AND DCM slab == 0 while player_mm_if valid)
                # MUST clear stale controllers & prospected_ids rather than preserving prev.mining!
                sess.put_module(smc_sp.pool_rva + smc_sp.slab_offset, struct.pack('<Q', 0))
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', 0))
                snap_swapped = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                self.assertIsNotNone(snap_swapped)
                assert snap_swapped is not None
                self.assertIsNotNone(snap_swapped.mining)
                assert snap_swapped.mining is not None
                self.assertEqual(snap_swapped.mining.controllers, ())
                self.assertEqual(snap_swapped.mining.prospected_ids, ())

                # Fresh hub on a non-mining ship also returns an observed empty ShipMiningView
                fresh_hub = ShipStateHub()
                snap_fresh = fresh_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                self.assertIsNotNone(snap_fresh)
                assert snap_fresh is not None
                self.assertIsNotNone(snap_fresh.mining)
                assert snap_fresh.mining is not None
                self.assertEqual(snap_fresh.mining.controllers, ())

                # Non-null DCM slab with heap read failure must fail closed (None) on fresh hub
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', 0x21000099000))
                err_hub = ShipStateHub()
                snap_err = err_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                self.assertIsNotNone(snap_err)
                assert snap_err is not None
                self.assertIsNone(snap_err.mining)

                # 6. Truncated DCM slab while SMC is present: MUST NOT scan truncated slab or fabricate controllers=()
                trunc_dcm_slab = 0x21000055000
                trunc_dcm_buf = bytearray(dcm_buf[:0x800])  # header says 0x2000, buffer is truncated at 0x800
                sess.put_heap(trunc_dcm_slab, trunc_dcm_buf)
                sess.put_module(smc_sp.pool_rva + smc_sp.slab_offset, struct.pack('<Q', smc_slab))
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', trunc_dcm_slab))
                trunc_hub = ShipStateHub()
                snap_trunc = trunc_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                self.assertIsNotNone(snap_trunc)
                assert snap_trunc is not None
                self.assertIsNotNone(snap_trunc.mining)
                assert snap_trunc.mining is not None
                self.assertEqual(snap_trunc.mining.prospected_ids, ((0xAAA1, 7), (0xBBB2, 9)))
                self.assertEqual(snap_trunc.mining.controllers, ())
                self.assertFalse(snap_trunc.mining.controllers_observed)

                # On a hub with prior valid controllers, transient DCM truncation preserves prior controllers
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', dcm_slab))
                keep_hub = ShipStateHub()
                snap_k1 = keep_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap_k1 is not None and snap_k1.mining is not None
                self.assertEqual(len(snap_k1.mining.controllers), 2)
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', trunc_dcm_slab))
                snap_k2 = keep_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap_k2 is not None and snap_k2.mining is not None
                self.assertTrue(snap_k2.mining.controllers_observed)
                self.assertEqual(len(snap_k2.mining.controllers), 2)

                # If the player ship entity changes during a truncated DCM read, MUST NOT carry prior ship's controllers
                new_ship_entity = SHIP_ENTITY + 0x1000
                fm_swap = bytearray(fm_buf)
                struct.pack_into('<Q', fm_swap, off0 + 0x38, new_ship_entity)
                sess.put_heap(fm_slab, fm_swap)
                smc_swap = bytearray(smc_buf)
                struct.pack_into('<Q', smc_swap, off1 + 0x38, new_ship_entity)
                sess.put_heap(smc_slab, smc_swap)
                snap_k_swap = keep_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap_k_swap is not None and snap_k_swap.mining is not None
                self.assertEqual(snap_k_swap.ship_entity_addr, new_ship_entity)
                self.assertFalse(snap_k_swap.mining.controllers_observed)
                self.assertEqual(snap_k_swap.mining.controllers, ())

                # If ship entity changes AND mining read returns None (SMC=0 + DCM error), MUST clear prev.mining to None
                sess.put_heap(fm_slab, fm_buf)
                sess.put_heap(smc_slab, smc_buf)
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', dcm_slab))
                swap_none_hub = ShipStateHub()
                snap_sn1 = swap_none_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap_sn1 is not None and snap_sn1.mining is not None
                self.assertEqual(len(snap_sn1.mining.controllers), 2)
                sess.put_heap(fm_slab, fm_swap)
                sess.put_module(smc_sp.pool_rva + smc_sp.slab_offset, struct.pack('<Q', 0))
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', 0x21000099000))
                snap_sn2 = swap_none_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap_sn2 is not None
                self.assertEqual(snap_sn2.ship_entity_addr, new_ship_entity)
                self.assertIsNone(snap_sn2.mining)

                # Restore original ship entity buffers for out-of-ship test below
                sess.put_heap(fm_slab, fm_buf)
                sess.put_heap(smc_slab, smc_buf)

                # 7. Out-of-ship transition (status lacks InMainShip bit 24) clears stale prev.mining to None
                from native.core.status import LiveStatusSnapshot

                keep_hub._latest = keep_hub._merge_latest(
                    status=LiveStatusSnapshot(
                        flags=0,
                        flags2=1,
                        gui_focus=0,
                        fire_group=0,
                        pips=(4, 4, 4),
                        balance=0,
                        fuel_main=0.0,
                        fuel_reservoir=0.0,
                        cargo=0.0,
                        latitude=None,
                        longitude=None,
                        heading=None,
                        altitude=None,
                        planet_radius=None,
                        legal_state='Clean',
                        disk_throttle_elapsed_s=0.0,
                        dirty=False,
                        status_mgr_addr=0,
                    ),
                )
                sess.put_module(smc_sp.pool_rva + smc_sp.slab_offset, struct.pack('<Q', 0))
                sess.put_module(dcm_sp.pool_rva + dcm_sp.slab_offset, struct.pack('<Q', 0x21000099000))
                snap_foot = keep_hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap_foot is not None
                self.assertIsNone(snap_foot.mining)

    def test_active_cockpit_info_controller_selected_near_hud_on_4502(self) -> None:
        from native.hubs.ship_state.constants import (
            _COCKPIT_HUD_VT_BY_BUILD,
            _COCKPIT_INFO_CTRL_VT_BY_BUILD,
            _INFO_MISSILE_ALERT_OFF,
            _INFO_TORPEDO_ALERT_OFF,
        )

        build_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
        for build, expected in ((build_4502, (0, 1)), (VERIFIED_BUILD, (1, 0))):
            for use_batch in (False, True):
                with self.subTest(build=build[:8], batch=use_batch):
                    sess = _SyntheticShipSession(build_id=build)
                    if use_batch:
                        sess.supports_read_batch = True
                        def _rb(reqs, _s=sess):
                            out = []
                            for r in reqs:
                                try:
                                    out.append(_s._read_raw(r[0], r[1]))
                                except ValueError:
                                    out.append(b'')
                            return out
                        sess.read_batch = _rb
                    specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[build]}
                    cd_sp = specs['CockpitDataComponent']
                    cd_slab = 0x20EB3250000
                    sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
                    cd_buf = bytearray(0xC000)
                    struct.pack_into('<Q', cd_buf, 0x48, 0xC000)
                    old_off = 0x1990
                    new_off = 0x1990 + 0x6170
                    hud_off = new_off + 0x1890
                    info_vt = MOD_BASE + _COCKPIT_INFO_CTRL_VT_BY_BUILD[build]
                    hud_vt = MOD_BASE + _COCKPIT_HUD_VT_BY_BUILD[build]
                    struct.pack_into('<Q', cd_buf, hud_off, hud_vt)
                    for off, mis, torp in ((old_off, 1, 0), (new_off, 0, 1)):
                        struct.pack_into('<Q', cd_buf, off, info_vt)
                        struct.pack_into('<i', cd_buf, off + _INFO_MISSILE_ALERT_OFF, mis)
                        struct.pack_into('<I', cd_buf, off + _INFO_TORPEDO_ALERT_OFF, torp)
                    sess.put_heap(cd_slab, cd_buf)
                    hub = ShipStateHub()
                    snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                    assert snap is not None and snap.ship_computer is not None
                    self.assertEqual(
                        (snap.ship_computer.missile_alert, snap.ship_computer.torpedo_alert),
                        expected,
                    )

    def test_heat_ratio_normalized_to_hud_capacity_scale(self) -> None:
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_BUILD]}
        vh_sp = specs['VesselHeatComponent']
        hm_vt = 0x550F3E8
        for raw_ratio, exp_pct, exp_overheat in (
            (0.69, 46.0, False),
            (1.049, 69.93, False),
            (1.50, 100.0, True),
        ):
            with self.subTest(raw_ratio=raw_ratio):
                sess = _SyntheticShipSession()
                slab = 0x20EB3300000
                sess.put_module(vh_sp.pool_rva + vh_sp.slab_offset, struct.pack('<Q', slab))
                vh_buf = bytearray(0x4000)
                struct.pack_into('<Q', vh_buf, 0x48, 0x4000)
                struct.pack_into('<Q', vh_buf, 0x80, MOD_BASE + vh_sp.vtable_rva)
                struct.pack_into('<Q', vh_buf, 0x80 + 0x38, SHIP_ENTITY)
                hm_addr = 0x20EB9100000
                hm_buf = bytearray(0x200)
                struct.pack_into('<Q', hm_buf, 0, MOD_BASE + hm_vt)
                struct.pack_into('<Q', hm_buf, 0x138, _encode_cobra_xor_float(raw_ratio * 100.0))
                struct.pack_into('<Q', hm_buf, 0x158, _encode_cobra_xor_float(100.0))
                sess.put_heap(hm_addr, hm_buf)
                struct.pack_into('<Q', vh_buf, 0x80 + 0xC8, hm_addr)
                struct.pack_into('<f', vh_buf, 0x80 + 0x188, raw_ratio)
                sess.put_heap(slab, vh_buf)
                hub = ShipStateHub()
                hub._player_ship_entity = SHIP_ENTITY
                snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                assert snap is not None and snap.heat is not None
                self.assertAlmostEqual(snap.heat.heat_percent, exp_pct, places=1)
                self.assertEqual(snap.heat.overheating, exp_overheat)

    def test_ship_mining_component_in_secondary_pool_bucket_40_resolved_and_cached(self) -> None:
        build_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
        sess = _SyntheticShipSession(build_id=build_4502)
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[build_4502]}
        smc_sp = specs['ShipMiningComponent']

        # Bucket +0x30 holds an unrelated/full slab without player's ShipMiningComponent;
        # bucket +0x40 holds the partial slab with player's ShipMiningComponent and 1 prospected ID.
        slab_full = 0x21000100000
        slab_partial = 0x21000200000
        pid_arr_va = 0x21000300000
        sess.put_module(smc_sp.pool_rva + smc_sp.slab_offset, struct.pack('<Q', slab_full))
        sess.put_module(smc_sp.pool_rva + smc_sp.slab_offset + 0x10, struct.pack('<Q', slab_partial))

        full_buf = bytearray(0x2000)
        struct.pack_into('<Q', full_buf, 0x00, slab_full)
        struct.pack_into('<Q', full_buf, 0x48, 0x2000)
        sess.put_heap(slab_full, full_buf)

        part_buf = bytearray(0x2000)
        struct.pack_into('<Q', part_buf, 0x00, slab_partial)
        struct.pack_into('<Q', part_buf, 0x48, 0x2000)
        off = 0x80
        struct.pack_into('<Q', part_buf, off, MOD_BASE + smc_sp.vtable_rva)
        struct.pack_into('<Q', part_buf, off + 0x38, SHIP_ENTITY)
        struct.pack_into('<Q', part_buf, off + 0x410, 2)
        struct.pack_into('<Q', part_buf, off + 0x420, 1)
        struct.pack_into('<Q', part_buf, off + 0x428, pid_arr_va)
        sess.put_heap(slab_partial, part_buf)
        sess.put_heap(pid_arr_va, struct.pack('<QII', 0x8885C9C30, 0x11, 0))

        hub = ShipStateHub()
        hub._player_ship_entity = SHIP_ENTITY
        s1 = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
        assert s1 is not None and s1.mining is not None
        self.assertEqual(s1.mining.prospected_ids, ((0x8885C9C30, 0x11),))
        self.assertEqual(hub._comp_slot_cache.get('ShipMiningComponent'), (slab_partial, off))

        # Second tick hits O(1) cache in secondary bucket cleanly
        s2 = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
        assert s2 is not None and s2.mining is not None
        self.assertEqual(s2.mining.prospected_ids, ((0x8885C9C30, 0x11),))

    def test_ship_state_hub_accepts_json_only_build_profile_and_rejects_unknown(self) -> None:
        """MUST-6a: ShipStateHub honours JSON-only BuildProfile ship_component pools."""
        import copy
        from unittest.mock import patch
        from native.core.build_profiles import compute_content_sha256, load_build_profile, validate_profile_dict

        build_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
        base = load_build_profile(build_4502)
        assert base is not None
        synth_bid = 'a' * 64
        doc = copy.deepcopy(base.to_dict())
        doc['build_id'] = synth_bid
        doc['content_sha256'] = compute_content_sha256(doc)
        synth_profile = validate_profile_dict(doc, expected_build_id=synth_bid)

        hub = ShipStateHub()
        self.assertEqual(hub.pool_registry._pool_group, 'ship_component')
        sess_synth = _SyntheticShipSession(build_id=synth_bid)
        with patch('native.core.build_profiles._load_bundled_profile_cached', side_effect=lambda b: synth_profile if b == synth_bid else None):
            ok, bid, mb = hub._ensure_identity(sess_synth, sess_synth.game)
            self.assertEqual((ok, bid, mb), (True, synth_bid, MOD_BASE))
            sess_bad = _SyntheticShipSession(build_id='0' * 64)
            self.assertEqual(hub._ensure_identity(sess_bad, sess_bad.game), (False, None, None))

    def test_read_status_uses_bundle_cold_hot_and_falls_back_on_slab_miss(self) -> None:
        from native.core.status import resolve_status_manager_offsets, resolve_status_profile_for_build

        profile = resolve_status_profile_for_build(VERIFIED_BUILD)
        offsets = resolve_status_manager_offsets(VERIFIED_BUILD)
        assert profile is not None and offsets is not None

        class _BundleStatusSession(_SyntheticShipSession):
            def __init__(self):
                super().__init__()
                self.supports_bundle = True
                self.bundle_calls: list[list[dict]] = []
                self.begin_calls = 0

            def begin(self, max_commands: int, max_elapsed_ms: int, *, fast: bool = False) -> dict:
                self.begin_calls += 1
                return super().begin(max_commands, max_elapsed_ms, fast=fast)

            def bundle(self, max_commands: int, max_elapsed_ms: int, ops, *, fast: bool = False) -> dict:
                self.bundle_calls.append(list(ops))
                captured: list[dict] = []
                results: list[dict] = []
                for op_spec in ops:
                    op_name = op_spec['op']
                    if op_name == 'module':
                        rva = op_spec['rva']
                        sz = op_spec['size']
                        blob = self._module_mem[rva][:sz]
                        captured.append({'bytes': blob})
                        results.append({'op': 'module', 'bytes': blob})
                    elif op_name == 'read':
                        def resolve_val(v):
                            if isinstance(v, dict) and 'ref_op' in v:
                                ref = captured[v['ref_op']]['bytes']
                                val = struct.unpack_from('<Q', ref, v['byte_off'])[0]
                                return val + v.get('add', 0)
                            return v
                        addr = resolve_val(op_spec['address'])
                        sz = op_spec['size']
                        blob = self._read_raw(addr, sz)
                        captured.append({'bytes': blob})
                        results.append({'op': 'read', 'bytes': blob})
                return {'validated': True, 'commands': len(ops), 'results': results}

        slab_addr = 0x20EE4500000
        sm_buf = bytearray(0x400)
        struct.pack_into('<Q', sm_buf, 0, MOD_BASE + profile.vtable_rva)
        sm_buf[offsets.flags_base + 24] = 1  # InMainShip
        struct.pack_into('<3i', sm_buf, offsets.pips_i32, 4, 4, 4)
        struct.pack_into('<f', sm_buf, offsets.fuel_main_f32, 32.0)
        struct.pack_into('<f', sm_buf, offsets.fuel_reservoir_f32, 0.5)
        struct.pack_into('<i', sm_buf, offsets.heading_i32, 123)

        sess = _BundleStatusSession()
        sess.put_module(profile.pool_slab_rva, struct.pack('<Q', slab_addr))
        slab_mem = bytearray(0x1000)
        slab_mem[profile.slab_instance_offset:profile.slab_instance_offset + len(sm_buf)] = sm_buf
        sess.put_heap(slab_addr, slab_mem)

        hub = ShipStateHub()
        # 1. Cold tick uses 1 bundle (module + read with $var binding), 0 begin() calls
        s1 = hub.read_status(sess, sess.game)
        self.assertIsNotNone(s1)
        self.assertEqual(s1.heading, 123)
        self.assertEqual(len(sess.bundle_calls), 1)
        self.assertEqual([o['op'] for o in sess.bundle_calls[0]], ['module', 'read'])
        self.assertEqual(sess.begin_calls, 0)

        # 2. Hot tick uses 1 bundle (read only), updating heading cleanly
        struct.pack_into('<i', slab_mem, profile.slab_instance_offset + offsets.heading_i32, 275)
        s2 = hub.read_status(sess, sess.game)
        self.assertIsNotNone(s2)
        self.assertEqual(s2.heading, 275)
        self.assertEqual(len(sess.bundle_calls), 2)
        self.assertEqual([o['op'] for o in sess.bundle_calls[1]], ['read'])
        self.assertEqual(sess.begin_calls, 0)

        # 3. Cold instance shifted past slot 0 -> bundle falls back to begin/read_snapshot slab scan
        hub2 = ShipStateHub()
        slab_shifted = bytearray(0x2000)
        struct.pack_into('<Q', slab_shifted, 0x48, 0x2000)
        slab_shifted[0x400:0x400 + len(sm_buf)] = sm_buf
        sess2 = _BundleStatusSession()
        sess2.put_module(profile.pool_slab_rva, struct.pack('<Q', slab_addr))
        sess2.put_heap(slab_addr, slab_shifted)
        s3 = hub2.read_status(sess2, sess2.game)
        self.assertIsNotNone(s3)
        self.assertEqual(s3.status_mgr_addr, slab_addr + 0x400)
        self.assertEqual(len(sess2.bundle_calls), 1)
        self.assertEqual(sess2.begin_calls, 1)

    def test_sensor_transforms_steps_b_to_e2_use_chunked_read_batch_soft(self) -> None:
        from native.collector.packet_session import PacketAnchorChanged
        from native.hubs.ship_state.bridges.sensor_transforms import _enrich_contacts_transforms

        ent_vt = 0x111100
        dyn_vt = 0x222200
        static_vt = 0x333300
        tid_xform = 2
        sm_off = tid_xform * 16
        static_pos_off = 0x60
        dyn_vel_off = 0x1E0

        class _SoftTransformSession:
            module_base = MOD_BASE
            closed = False
            connection_failed = False
            packet_id: int | None = None
            supports_read_batch = True
            supports_object_batch_soft = True
            supports_read_batch_soft = True
            max_read_batch_items = 64
            max_read_batch_bytes = 262144
            max_read_batch_line_chars = 3960

            def __init__(self) -> None:
                self.heap: dict[int, bytearray] = {}
                self.soft_chunks: list[int] = []
                self.hard_batch_calls = 0
                self.fail_addrs: set[int] = set()
                self.packet_anchor_at: int | None = None

            def put(self, addr: int, buf: bytes | bytearray) -> None:
                self.heap[addr] = bytearray(buf)

            def _read_mem(self, addr: int, size: int) -> bytes:
                for base, buf in self.heap.items():
                    if base <= addr and addr + size <= base + len(buf):
                        off = addr - base
                        return bytes(buf[off:off + size])
                raise KeyError(hex(addr))

            def begin(self, *_a, **_k) -> dict:
                self.packet_id = 1
                return {'packet_id': 1}

            def end_retry(self) -> dict:
                self.packet_id = None
                return {'validated': True}

            def discard(self) -> None:
                self.packet_id = None

            def object_batch(self, reqs, *, soft: bool = False):
                assert soft is True
                out = []
                for addr, vt, fields in reqs:
                    if struct.unpack('<Q', self._read_mem(addr, 8))[0] != MOD_BASE + vt:
                        out.append((False, 'object_vtable_mismatch'))
                    else:
                        out.append((True, {(o, s): self._read_mem(addr + o, s) for o, s in fields}))
                return tuple(out)

            def read_batch(self, _reqs):
                self.hard_batch_calls += 1
                raise AssertionError('must use read_batch_soft when supported')

            def object_fields(self, address, vtable_rva, fields):
                if struct.unpack('<Q', self._read_mem(address, 8))[0] != MOD_BASE + vtable_rva:
                    raise ValueError('object_vtable_mismatch')
                return {(o, s): self._read_mem(address + o, s) for o, s in fields}

            def read(self, addr, sz, _slot, _exp, _sp):
                return self._read_mem(addr, sz)

            def read_batch_soft(self, reqs):
                assert len(reqs) <= 64
                self.soft_chunks.append(len(reqs))
                out = []
                for addr, sz, _slot, _exp, _sp in reqs:
                    if self.packet_anchor_at is not None and addr == self.packet_anchor_at:
                        self.packet_anchor_at = None
                        self.packet_id = None
                        raise PacketAnchorChanged(1, 'packet_anchor_changed')
                    if addr in self.fail_addrs:
                        out.append((False, 'owner_anchor_mismatch'))
                    else:
                        out.append((True, self._read_mem(addr, sz)))
                return tuple(out)

        sess = _SoftTransformSession()
        raw_contacts = []
        # Create 70 valid entities so Steps B-E2 exceed 64 and require chunking (64 + 6)
        for i in range(70):
            base = 0x20000000000 + i * 0x1000
            schema = base + 0x200
            comp_arr = base + 0x300
            slot_map = base + 0x400
            xf_ptr = base + 0x500

            ebuf = bytearray(0x40)
            struct.pack_into('<QQQ', ebuf, 0x00, MOD_BASE + ent_vt, 0, schema)
            struct.pack_into('<Q', ebuf, 0x18, comp_arr)
            sess.put(base, ebuf)

            scbuf = bytearray(0x40)
            struct.pack_into('<Q', scbuf, 0x30, slot_map)
            sess.put(schema, scbuf)

            smbuf = bytearray(sm_off + 8)
            struct.pack_into('<Q', smbuf, sm_off, 1)
            sess.put(slot_map, smbuf)

            cabuf = bytearray(0x20)
            struct.pack_into('<Q', cabuf, 8, xf_ptr)
            sess.put(comp_arr, cabuf)

            xfbuf = bytearray(0x80)
            struct.pack_into('<Q', xfbuf, 0, MOD_BASE + static_vt)
            struct.pack_into('<3f', xfbuf, static_pos_off, 100.0 + i, 0.0, 200.0)
            sess.put(xf_ptr, xfbuf)

            raw_contacts.append((i, 0, 200.0, False, base))

        # Inject a soft failure on contact #1 in Step B and contact #2 in Step E2
        sess.fail_addrs.add((0x20000000000 + 1 * 0x1000 + 0x200) + 0x30)
        sess.fail_addrs.add(0x20000000000 + 2 * 0x1000 + 0x500)

        cache = type('_C', (), {'pid': 1, 'creation': 1, 'radar_sys_addr': 1})()
        res = _enrich_contacts_transforms(
            sess,
            raw_contacts,
            module_base=MOD_BASE,
            tid_xform=tid_xform,
            ent_vt=ent_vt,
            dyn_vt=dyn_vt,
            static_vt=static_vt,
            static_pos_off=static_pos_off,
            dyn_vel_off=dyn_vel_off,
            own_pos=(0.0, 0.0, 0.0),
            own_vel=(0.0, 0.0, 0.0),
            our_right=(1.0, 0.0, 0.0),
            our_up=(0.0, 1.0, 0.0),
            our_fwd=(0.0, 0.0, 1.0),
            cache=cache,
            now_mono=10.0,
        )
        self.assertEqual(sess.hard_batch_calls, 0)
        self.assertTrue(all(n <= 64 for n in sess.soft_chunks))
        self.assertIn(64, sess.soft_chunks)
        self.assertEqual(len(res), 68)
        self.assertNotIn(1, res)
        self.assertNotIn(2, res)
        # Soft transient failures must NOT poison the permanent non-entity cache
        self.assertEqual(getattr(cache, '_non_entity_xform_ptrs', {}), {})

        # Packet-level PacketAnchorChanged propagates to outer retry loop and recovers
        sess.fail_addrs.clear()
        sess.packet_anchor_at = (0x20000000000 + 0x200) + 0x30
        res_retry = _enrich_contacts_transforms(
            sess,
            raw_contacts[:4],
            module_base=MOD_BASE,
            tid_xform=tid_xform,
            ent_vt=ent_vt,
            dyn_vt=dyn_vt,
            static_vt=static_vt,
            static_pos_off=static_pos_off,
            dyn_vel_off=dyn_vel_off,
            own_pos=(0.0, 0.0, 0.0),
            own_vel=(0.0, 0.0, 0.0),
            our_right=(1.0, 0.0, 0.0),
            our_up=(0.0, 1.0, 0.0),
            our_fwd=(0.0, 0.0, 1.0),
            cache=cache,
            now_mono=11.0,
        )
        self.assertEqual(len(res_retry), 4)


if __name__ == '__main__':
    unittest.main()
