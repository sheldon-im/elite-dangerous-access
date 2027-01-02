"""Offline unit tests for native.humanoid_state (multi-slab 3D pools, tilted Coriolis frame, fail-closed)."""
from __future__ import annotations

import math
import struct
import unittest

from native.hubs.humanoid_state import (
    FLAGS2_BREATHABLE_ATMOSPHERE,
    FLAGS2_ON_FOOT,
    FLAGS2_ON_FOOT_IN_HANGAR,
    FLAGS2_ON_FOOT_IN_STATION,
    FLAGS2_ON_FOOT_SOCIAL_SPACE,
    KNOWN_HUMANOID_RECIPES_BY_BUILD,
    HumanoidStateHub,
    classify_event_interactable,
    classify_turbolift_name,
    clean_npc_name,
    compute_gaze_pitch_deg,
    detect_on_foot_zone,
    project_target_to_player_frame,
)
from native.core.status import LiveStatusSnapshot
from native.hubs.ui_root.views import HumanoidHudRootView

BUILD_ID = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))


class _FakeMemSession:
    """Pure in-memory fake ModuleWatchSession implementing module_read, read, and object_fields."""

    def __init__(self, *, build_id: str, module_base: int = 0x7FF700000000) -> None:
        self.build_id = build_id
        self.module_base = module_base
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self.game = {'pid': 1234, 'creation': '9999'}
        self._mem: dict[int, bytearray] = {}

    def alloc(self, addr: int, size: int) -> bytearray:
        buf = bytearray(size)
        self._mem[addr] = buf
        return buf

    def write(self, addr: int, data: bytes) -> None:
        for base, buf in self._mem.items():
            if base <= addr and addr + len(data) <= base + len(buf):
                off = addr - base
                buf[off:off + len(data)] = data
                return
        buf = bytearray(data)
        self._mem[addr] = buf

    def _slice(self, addr: int, size: int) -> bytes:
        for base, buf in self._mem.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off:off + size])
        raise ValueError(f'unmapped:{hex(addr)}:{size}')

    def begin(self, *_args, **_kwargs) -> None:
        self.packet_id = 1

    def end_retry(self) -> dict:
        self.packet_id = None
        return {'validated': True}

    def discard(self) -> None:
        self.packet_id = None

    def module_read(self, rva: int, size: int) -> bytes:
        return self._slice(self.module_base + rva, size)

    def read(self, addr: int, size: int, _owner_slot: int, _expected_owner: int, _span: int) -> bytes:
        return self._slice(addr, size)

    def object_fields(self, addr: int, vtable_rva: int, fields) -> dict:
        vt = struct.unpack('<Q', self._slice(addr, 8))[0]
        if vt != self.module_base + vtable_rva:
            raise ValueError('vtable_mismatch')
        return {(off, sz): self._slice(addr + off, sz) for off, sz in fields}


class HumanoidStateHubTests(unittest.TestCase):
    def _build_synthetic_concourse(self) -> tuple[_FakeMemSession, dict]:
        mb = 0x7FF700000000
        rec = KNOWN_HUMANOID_RECIPES_BY_BUILD[BUILD_ID]
        sess = _FakeMemSession(build_id=BUILD_ID, module_base=mb)
        tid_xform = 163
        sess.write(mb + rec.xform_type_id_rva, struct.pack('<I', tid_xform))

        heap_cursor = 0x24000000000

        def alloc_block(size: int) -> tuple[int, bytearray]:
            nonlocal heap_cursor
            addr = heap_cursor
            heap_cursor += ((size + 0xFFF) & ~0xFFF) + 0x1000
            return addr, sess.alloc(addr, size)

        def make_cobra_str(text: str) -> int:
            raw = text.encode('utf-8')
            addr, buf = alloc_block(0x20 + len(raw) + 16)
            struct.pack_into('<QQI', buf, 0, len(raw), len(raw) + 8, 1)
            buf[0x14:0x14 + len(raw)] = raw
            return addr

        # Shared ECS schema with xform slot index 5
        schema_addr, schema_buf = alloc_block(0x60)
        slot_map_addr, slot_map_buf = alloc_block(tid_xform * 16 + 0x40)
        struct.pack_into('<Q', schema_buf, 0x30, slot_map_addr)
        struct.pack_into('<Q', slot_map_buf, tid_xform * 16, 5)

        def make_entity_with_xform(
            pos: tuple[float, float, float],
            *,
            dynamic: bool = False,
            basis: tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]] | None = None,
        ) -> int:
            base_addr, ebuf = alloc_block(0x80)
            comp_arr_addr, cbuf = alloc_block(0x80)
            struct.pack_into('<Q', ebuf, 0x00, mb + rec.entity_vtable_rva)
            struct.pack_into('<Q', ebuf, 0x10, schema_addr)
            struct.pack_into('<Q', ebuf, 0x18, comp_arr_addr)
            if dynamic:
                xf_addr, xbuf = alloc_block(0x440)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
                xbuf[0x410] = 1
                r, u, f = basis or ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
                struct.pack_into('<3f', xbuf, 0x188 + 0x00, *r)
                struct.pack_into('<3f', xbuf, 0x188 + 0x10, *u)
                struct.pack_into('<3f', xbuf, 0x188 + 0x20, *f)
                struct.pack_into('<3f', xbuf, 0x188 + 0x30, *pos)
                struct.pack_into('<3f', xbuf, rec.xform_dyn_vel_offset, 0.0, 0.0, 0.0)
            else:
                xf_addr, xbuf = alloc_block(0x200)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_static_vtable_rva)
                struct.pack_into('<3f', xbuf, rec.xform_static_pos_offset, *pos)
            struct.pack_into('<Q', cbuf, 5 * 8, xf_addr)
            return base_addr + rec.entity_interface_to_base_offset

        def write_pool_slabs(pool_rva: int, vt_rva: int, stride: int, slab_items_list: list[list[tuple[int, dict[int, bytes]]]]) -> None:
            prev_addr = 0
            tail_addr = 0
            for slab_items in slab_items_list:
                slab_sz = max(0x1000, 0x80 + len(slab_items) * stride + 0x100)
                saddr, sbuf = alloc_block(slab_sz)
                if tail_addr == 0:
                    tail_addr = saddr
                struct.pack_into('<Q', sbuf, 0x20, prev_addr)
                struct.pack_into('<Q', sbuf, 0x48, slab_sz)
                for idx, (ent_iface, extra) in enumerate(slab_items):
                    off = 0x80 + idx * stride
                    struct.pack_into('<Q', sbuf, off + 0x00, mb + vt_rva)
                    struct.pack_into('<Q', sbuf, off + 0x38, ent_iface)
                    for rel, payload in extra.items():
                        sbuf[off + rel:off + rel + len(payload)] = payload
                prev_addr = saddr
            phdr = bytearray(0x80)
            struct.pack_into('<Q', phdr, 0x30, tail_addr)
            struct.pack_into('<Q', phdr, 0x40, prev_addr)
            struct.pack_into('<Q', phdr, 0x48, len(slab_items_list))
            struct.pack_into('<Q', phdr, 0x68, stride)
            sess.write(mb + pool_rva, bytes(phdr))

        # Tilted Coriolis local frame: up = (cos30, -sin30, 0) = (0.8660254, -0.5, 0)
        up = (math.sqrt(3.0) / 2.0, -0.5, 0.0)
        fwd = (0.0, 0.0, -1.0)
        right = (0.5, math.sqrt(3.0) / 2.0, 0.0)
        p_pos = (10.0, 5.0, -30.0)

        def at_local(lx: float, ly: float, lz: float) -> tuple[float, float, float]:
            return (
                p_pos[0] + lx * right[0] + ly * up[0] + lz * fwd[0],
                p_pos[1] + lx * right[1] + ly * up[1] + lz * fwd[1],
                p_pos[2] + lx * right[2] + ly * up[2] + lz * fwd[2],
            )

        player_ent = make_entity_with_xform(p_pos, dynamic=True, basis=(right, up, fwd))
        vendor_ent = make_entity_with_xform(at_local(0.0, 0.0, 5.0), dynamic=True)  # 5m straight ahead, same floor
        bartender_ent = make_entity_with_xform(at_local(-8.0, 0.0, 0.0), dynamic=True)  # 8m left, same floor
        npc_ent = make_entity_with_xform(at_local(0.0, 3.2, -10.0), dynamic=True)  # 10m behind, UPPER floor
        # 3 pooled hidden NPCs at identical coordinate -> must be filtered out
        pooled_pos = at_local(2.0, -4.5, 2.0)
        pool_e1 = make_entity_with_xform(pooled_pos, dynamic=True)
        pool_e2 = make_entity_with_xform(pooled_pos, dynamic=True)
        pool_e3 = make_entity_with_xform(pooled_pos, dynamic=True)
        term_ent = make_entity_with_xform(at_local(4.0, -3.5, 4.0), dynamic=False)  # LOWER floor terminal
        lift_ent = make_entity_with_xform(at_local(12.0, 0.0, 0.0), dynamic=False)  # 12m right elevator

        write_pool_slabs(rec.humanoid_pool_rva, rec.humanoid_vtable_rva, 0x600, [
            [(player_ent, {}), (vendor_ent, {}), (bartender_ent, {})],
            [(npc_ent, {}), (pool_e1, {}), (pool_e2, {}), (pool_e3, {})],
        ])

        # Eye matrix tilted UP by +25 deg relative to body_up
        pitch_rad = math.radians(25.0)
        eye_fwd = tuple(math.cos(pitch_rad) * fwd[i] + math.sin(pitch_rad) * up[i] for i in range(3))
        eye_up = tuple(-math.sin(pitch_rad) * fwd[i] + math.cos(pitch_rad) * up[i] for i in range(3))
        eye_mat = struct.pack('<3f4x3f4x3f4x3f4x', *right, *eye_up, *eye_fwd, *at_local(0.0, 1.6, 0.0))
        write_pool_slabs(rec.eye_pool_rva, rec.eye_vtable_rva, 0x9A0, [
            [(player_ent, {rec.eye_matrix_offset: eye_mat})],
        ])

        # Multi-slab HumanoidIdentityComponent (vendors split across slab 0 and slab 1!)
        write_pool_slabs(rec.identity_pool_rva, rec.identity_vtable_rva, 0x350, [
            [
                (vendor_ent, {rec.identity_name_offset: struct.pack('<Q', make_cobra_str('$npc_name_decorate:#name=Ambrose Jimenez;'))}),
                (bartender_ent, {rec.identity_name_offset: struct.pack('<Q', make_cobra_str('$npc_name_decorate:#name=Hadassah Chase;'))}),
            ],
            [
                (npc_ent, {rec.identity_name_offset: struct.pack('<Q', make_cobra_str('$npc_name_decorate:#name=Hans Harding;'))}),
                (pool_e1, {rec.identity_name_offset: struct.pack('<Q', make_cobra_str('$npc_name_decorate:#name=Pooled One;'))}),
                (pool_e2, {rec.identity_name_offset: struct.pack('<Q', make_cobra_str('$npc_name_decorate:#name=Pooled Two;'))}),
                (pool_e3, {rec.identity_name_offset: struct.pack('<Q', make_cobra_str('$npc_name_decorate:#name=Pooled Three;'))}),
            ],
        ])

        write_pool_slabs(rec.conversation_pool_rva, rec.conversation_vtable_rva, 0x210, [[
            (player_ent, {rec.conversation_vendor_type_offset: struct.pack('<I', 0)}),
            (vendor_ent, {rec.conversation_vendor_type_offset: struct.pack('<I', 4)}),     # Inter Astra
            (bartender_ent, {rec.conversation_vendor_type_offset: struct.pack('<I', 6)}),  # Bartender
            (npc_ent, {rec.conversation_vendor_type_offset: struct.pack('<I', 0)}),        # Mission NPC
            (pool_e1, {rec.conversation_vendor_type_offset: struct.pack('<I', 0)}),
            (pool_e2, {rec.conversation_vendor_type_offset: struct.pack('<I', 0)}),
            (pool_e3, {rec.conversation_vendor_type_offset: struct.pack('<I', 0)}),
        ]])

        write_pool_slabs(rec.event_interactable_pool_rva, rec.event_interactable_vtable_rva, 0x240, [[
            (term_ent, {
                rec.event_started_tag_offset: struct.pack('<Q', make_cobra_str('unnamed_SingleObject_6_TerminalInteractionStarted')),
            }),
        ]])

        write_pool_slabs(rec.turbolift_pool_rva, rec.turbolift_vtable_rva, 0x258, [[
            (lift_ent, {
                rec.turbolift_name_offset: struct.pack('<Q', make_cobra_str('InteriorLiftDoors__2')),
            }),
        ]])
        sess.write(mb + rec.turbolift_button_pool_rva, bytes(0x70))
        sess.write(mb + rec.boardable_vessel_pool_rva, bytes(0x70))
        sess.write(mb + rec.visor_pool_rva, bytes(0x70))

        return sess, {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID}

    def test_multi_slab_concourse_resolution_tilted_frame_and_pool_filtering(self) -> None:
        sess, game = self._build_synthetic_concourse()
        hub = HumanoidStateHub()
        status = LiveStatusSnapshot(
            flags=0,
            flags2=FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_STATION | FLAGS2_ON_FOOT_SOCIAL_SPACE | FLAGS2_BREATHABLE_ATMOSPHERE,
            fire_group=0, pips=(4, 4, 4), gui_focus=0, balance=1000,
            fuel_main=0.0, fuel_reservoir=0.0, cargo=0.0,
            latitude=None, longitude=None, heading=0, altitude=0, planet_radius=0.0,
            legal_state='Clean', disk_throttle_elapsed_s=0.1, dirty=False, status_mgr_addr=0x1000,
            oxygen=1.0, health=0.95, temperature=293.0, gravity=0.1,
        )
        hhud = HumanoidHudRootView(
            heading_deg=45.0,
            current_body_name='Birkeland City',
            current_system_name='Ross 154',
            temperature_k=293.0,
            ship_distance_m=82.5,
            ship_heading_deg=135.0,
            suit_name='Maverick Suit',
            suit_grade=3,
        )
        snap = hub.read_snapshot(sess, game, status_hint=status, humanoid_hud=hhud)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertTrue(snap.on_foot)
        self.assertEqual(snap.zone, 'concourse')
        self.assertIsNotNone(snap.pose)
        assert snap.pose is not None
        self.assertAlmostEqual(snap.pose.gaze_pitch_deg or 0.0, 25.0, delta=0.5)
        self.assertEqual(snap.vitals.suit_name, 'Maverick Suit')
        self.assertAlmostEqual(snap.vitals.health or 0.0, 0.95, delta=0.01)

        # Verify pooled NPCs were filtered out cleanly
        names = [t.name for t in snap.targets]
        self.assertNotIn('Pooled One', names)
        self.assertNotIn('Pooled Two', names)
        self.assertNotIn('Pooled Three', names)

        # Inter Astra vendor: 5m straight ahead, SAME floor despite tilted Coriolis basis!
        vendors = snap.targets_by_category('vendor')
        self.assertEqual(len(vendors), 2)
        inter_astra = next(v for v in vendors if v.role == 'Inter Astra')
        self.assertEqual(inter_astra.name, 'Ambrose Jimenez')
        self.assertAlmostEqual(inter_astra.distance_m, 5.0, delta=0.1)
        self.assertAlmostEqual(inter_astra.azimuth_deg, 0.0, delta=0.5)
        self.assertEqual(inter_astra.floor_relation, 'same')

        bartender = next(v for v in vendors if v.role == 'Bartender')
        self.assertEqual(bartender.name, 'Hadassah Chase')
        self.assertAlmostEqual(bartender.azimuth_deg, -90.0, delta=0.5)

        # Upper-floor NPC behind player
        npcs = snap.targets_by_category('npc')
        self.assertEqual(len(npcs), 1)
        self.assertEqual(npcs[0].name, 'Hans Harding')
        self.assertEqual(npcs[0].floor_relation, 'upper')
        self.assertGreater(abs(npcs[0].azimuth_deg), 165.0)

        # Lower-floor Terminal
        terms = snap.targets_by_category('terminal')
        self.assertEqual(len(terms), 1)
        self.assertEqual(terms[0].floor_relation, 'lower')

        # Concourse Elevator
        lifts = snap.targets_by_category('elevator')
        self.assertEqual(len(lifts), 1)
        self.assertEqual(lifts[0].kind, 'concourse_turbolift')
        self.assertAlmostEqual(lifts[0].azimuth_deg, 90.0, delta=0.5)

        # Compass-derived My Ship (heading 135 - player heading 45 = +90 deg right)
        # Uses unified canonical 'ship:own' ID with has_exact_3d=False
        ships = snap.targets_by_category('ship')
        self.assertEqual(len(ships), 1)
        self.assertEqual(ships[0].target_id, 'ship:own')
        self.assertFalse(ships[0].has_exact_3d)
        self.assertAlmostEqual(ships[0].distance_m, 82.5, delta=0.1)
        self.assertAlmostEqual(ships[0].azimuth_deg, 90.0, delta=0.5)

    def test_fail_closed_on_unknown_build_and_not_on_foot(self) -> None:
        sess, game = self._build_synthetic_concourse()
        hub = HumanoidStateHub()
        bad_game = dict(game, build_id='0' * 64)
        self.assertIsNone(hub.read_snapshot(sess, bad_game))

        in_ship = LiveStatusSnapshot(
            flags=1 << 24, flags2=0, fire_group=0, pips=(4, 4, 4), gui_focus=0, balance=0,
            fuel_main=16.0, fuel_reservoir=0.5, cargo=0.0, latitude=None, longitude=None,
            heading=0, altitude=0, planet_radius=0.0, legal_state='Clean',
            disk_throttle_elapsed_s=0.1, dirty=False, status_mgr_addr=0x1000,
        )
        snap = hub.read_snapshot(sess, game, status_hint=in_ship)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertFalse(snap.on_foot)
        self.assertEqual(snap.zone, 'not_on_foot')
        self.assertEqual(snap.targets, ())

    def test_helpers_and_pitch_sign_convention(self) -> None:
        self.assertEqual(clean_npc_name('$npc_name_decorate:#name=Ambrose Jimenez;'), 'Ambrose Jimenez')
        self.assertEqual(classify_event_interactable('', 'unnamed_SingleObject_3_TerminalInteractionStarted')[0], 'terminal')
        self.assertEqual(classify_event_interactable('SA_Station_01_Shipyard_Holotable_InterAstra_01_NextShip', '')[0], 'interactable')
        self.assertEqual(classify_turbolift_name('HangarLiftDoors__0'), ('hangar_turbolift', '0'))
        self.assertEqual(classify_turbolift_name('InteriorLiftDoors__2'), ('concourse_turbolift', '2'))
        self.assertEqual(detect_on_foot_zone(FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_HANGAR), 'hangar')
        self.assertEqual(detect_on_foot_zone(FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_SOCIAL_SPACE), 'concourse')
        # Handle negated camera basis column 2 (-Z forward) cleanly
        up = (0.0, 1.0, 0.0)
        fwd = (0.0, 0.0, 1.0)
        pitch_down_20 = math.radians(-20.0)
        neg_eye = (0.0, -math.sin(pitch_down_20), -math.cos(pitch_down_20))
        self.assertAlmostEqual(compute_gaze_pitch_deg(neg_eye, up, fwd) or 0.0, -20.0, delta=0.2)
        local_xyz, dist, az, el = project_target_to_player_frame((3.0, 4.0, 0.0), (0.0, 0.0, 0.0), (1, 0, 0), (0, 1, 0), (0, 0, 1))
        self.assertAlmostEqual(dist, 5.0, delta=1e-4)
        self.assertAlmostEqual(az, 90.0, delta=0.1)
        self.assertGreater(el, 50.0)

        # In-place eye yaw overrides frozen body transform even on a tilted Coriolis station and >105 deg behind body
        from native.hubs.humanoid_state.world_reader import project_eye_basis_to_horizontal

        bu = (0.5, math.sqrt(3.0) / 2.0, 0.0)
        bf = (0.0, 0.0, 1.0)
        br = (bu[1] * bf[2] - bu[2] * bf[1], bu[2] * bf[0] - bu[0] * bf[2], bu[0] * bf[1] - bu[1] * bf[0])
        for yaw_deg in (45.0, 150.0, -135.0):
            yr = math.radians(yaw_deg)
            pr = math.radians(-20.0)
            # Horizontal eye forward rotated by yaw_deg from body forward around bu
            hf_exp = tuple(math.cos(yr) * bf[i] + math.sin(yr) * br[i] for i in range(3))
            hr_exp = tuple(-math.sin(yr) * bf[i] + math.cos(yr) * br[i] for i in range(3))
            # Apply -20 deg pitch down
            ef = tuple(math.cos(pr) * hf_exp[i] + math.sin(pr) * bu[i] for i in range(3))
            eu = tuple(-math.sin(pr) * hf_exp[i] + math.cos(pr) * bu[i] for i in range(3))
            proj = project_eye_basis_to_horizontal(hr_exp, eu, ef, bu)
            self.assertIsNotNone(proj)
            assert proj is not None
            got_r, got_f = proj
            # Target 10m directly along eye horizontal forward MUST project to azimuth ~0 deg!
            tgt_pos = tuple(10.0 * hf_exp[i] for i in range(3))
            _l, _d, got_az, _el = project_target_to_player_frame(tgt_pos, (0.0, 0.0, 0.0), got_r, bu, got_f)
            self.assertAlmostEqual(got_az, 0.0, delta=0.1)

    def test_hangar_turbolift_buttons_and_boardable_vessel_detection(self) -> None:
        rec = KNOWN_HUMANOID_RECIPES_BY_BUILD[BUILD_ID]
        mb = 0x7FF700000000
        sess = _FakeMemSession(build_id=BUILD_ID, module_base=mb)
        tid_xform = 163
        sess.write(mb + rec.xform_type_id_rva, struct.pack('<I', tid_xform))

        heap_cursor = 0x24000000000

        def alloc_block(size: int) -> tuple[int, bytearray]:
            nonlocal heap_cursor
            addr = heap_cursor
            heap_cursor += ((size + 0xFFF) & ~0xFFF) + 0x1000
            return addr, sess.alloc(addr, size)

        schema_addr, schema_buf = alloc_block(0x60)
        slot_map_addr, slot_map_buf = alloc_block(tid_xform * 16 + 0x40)
        struct.pack_into('<Q', schema_buf, 0x30, slot_map_addr)
        struct.pack_into('<Q', slot_map_buf, tid_xform * 16, 5)

        def make_entity(pos: tuple[float, float, float], *, dynamic: bool = False) -> int:
            base_addr, ebuf = alloc_block(0x80)
            comp_arr_addr, cbuf = alloc_block(0x80)
            struct.pack_into('<Q', ebuf, 0x00, mb + rec.entity_vtable_rva)
            struct.pack_into('<Q', ebuf, 0x10, schema_addr)
            struct.pack_into('<Q', ebuf, 0x18, comp_arr_addr)
            if dynamic:
                xf_addr, xbuf = alloc_block(0x440)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
                xbuf[0x410] = 1
                struct.pack_into('<3f', xbuf, 0x188 + 0x00, 1.0, 0.0, 0.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x10, 0.0, 1.0, 0.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x20, 0.0, 0.0, 1.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x30, *pos)
                struct.pack_into('<3f', xbuf, rec.xform_dyn_vel_offset, 0.0, 0.0, 0.0)
            else:
                xf_addr, xbuf = alloc_block(0x200)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_static_vtable_rva)
                struct.pack_into('<3f', xbuf, rec.xform_static_pos_offset, *pos)
            struct.pack_into('<Q', cbuf, 5 * 8, xf_addr)
            return base_addr + rec.entity_interface_to_base_offset

        def write_pool(pool_rva: int, vt_rva: int, stride: int, ents: list[int]) -> None:
            if not ents:
                sess.write(mb + pool_rva, bytes(0x70))
                return
            sz = 0x80 + len(ents) * stride + 0x100
            slab_addr, sbuf = alloc_block(sz)
            struct.pack_into('<Q', sbuf, 0x20, 0)
            struct.pack_into('<Q', sbuf, 0x48, sz)
            for i, ent in enumerate(ents):
                o = 0x80 + i * stride
                struct.pack_into('<Q', sbuf, o, mb + vt_rva)
                struct.pack_into('<Q', sbuf, o + 0x38, ent)
            phdr = bytearray(0x70)
            struct.pack_into('<Q', phdr, 0x30, slab_addr)  # single-slab tail-only fallback
            struct.pack_into('<Q', phdr, 0x40, 0)
            struct.pack_into('<Q', phdr, 0x48, 0)
            struct.pack_into('<Q', phdr, 0x68, stride)
            sess.write(mb + pool_rva, bytes(phdr))

        player_ent = make_entity((0.0, 0.0, 0.0), dynamic=True)
        ship_ent = make_entity((0.0, 11.6, 80.0), dynamic=True)         # Hull center 11.6m above deck, 80m ahead
        far_npc_ship = make_entity((0.0, 100.0, 2900.0), dynamic=True)  # Distant NPC ship outside station
        lift_btn_1 = make_entity((0.0, 2.0, -185.0))                    # Hangar Express Lift 1 (185m behind)
        lift_btn_2 = make_entity((4.0, 2.0, -185.0))                    # Hangar Express Lift 2

        write_pool(rec.humanoid_pool_rva, rec.humanoid_vtable_rva, 0x600, [player_ent])
        write_pool(rec.visor_pool_rva, rec.visor_vtable_rva, 0x1E8, [player_ent])
        write_pool(rec.eye_pool_rva, rec.eye_vtable_rva, 0x9A0, [])
        write_pool(rec.identity_pool_rva, rec.identity_vtable_rva, 0x350, [])
        write_pool(rec.conversation_pool_rva, rec.conversation_vtable_rva, 0x210, [])
        write_pool(rec.event_interactable_pool_rva, rec.event_interactable_vtable_rva, 0x240, [])
        write_pool(rec.turbolift_pool_rva, rec.turbolift_vtable_rva, 0x258, [])
        write_pool(rec.turbolift_button_pool_rva, rec.turbolift_button_vtable_rva, 0x150, [lift_btn_1, lift_btn_2])
        write_pool(rec.boardable_vessel_pool_rva, rec.boardable_vessel_vtable_rva, 0x368, [ship_ent, far_npc_ship])

        hub = HumanoidStateHub()
        status = LiveStatusSnapshot(
            flags=0,
            flags2=FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_STATION | FLAGS2_ON_FOOT_IN_HANGAR | FLAGS2_BREATHABLE_ATMOSPHERE,
            fire_group=0, pips=(4, 4, 4), gui_focus=0, balance=1000,
            fuel_main=0.0, fuel_reservoir=0.0, cargo=0.0,
            latitude=None, longitude=None, heading=0, altitude=0, planet_radius=0.0,
            legal_state='Clean', disk_throttle_elapsed_s=0.1, dirty=False, status_mgr_addr=0x1000,
            oxygen=1.0, health=1.0, temperature=293.0, gravity=0.0,
        )
        snap = hub.read_snapshot(sess, {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID}, status_hint=status)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.zone, 'hangar')

        ships = snap.targets_by_category('ship')
        self.assertEqual(len(ships), 1)
        self.assertAlmostEqual(ships[0].distance_m, 80.0, delta=0.2)
        self.assertEqual(ships[0].floor_relation, 'same')
        self.assertAlmostEqual(ships[0].azimuth_deg, 0.0, delta=0.5)

        lifts = snap.targets_by_category('elevator')
        self.assertEqual(len(lifts), 2)
        self.assertTrue(all(lt.kind == 'hangar_turbolift' for lt in lifts))
        self.assertGreater(lifts[0].distance_m, 180.0)
        self.assertTrue(all(lt.floor_relation == 'same' for lt in lifts))

    def test_owned_boardable_vessel_beats_npc_slot_zero_and_bogus_ship_pos(self) -> None:
        rec = KNOWN_HUMANOID_RECIPES_BY_BUILD[BUILD_ID]
        mb = 0x7FF700000000
        sess = _FakeMemSession(build_id=BUILD_ID, module_base=mb)
        tid_xform = 163
        sess.write(mb + rec.xform_type_id_rva, struct.pack('<I', tid_xform))

        heap_cursor = 0x24000000000

        def alloc_block(size: int) -> tuple[int, bytearray]:
            nonlocal heap_cursor
            addr = heap_cursor
            heap_cursor += ((size + 0xFFF) & ~0xFFF) + 0x1000
            return addr, sess.alloc(addr, size)

        schema_addr, schema_buf = alloc_block(0x60)
        slot_map_addr, slot_map_buf = alloc_block(tid_xform * 16 + 0x40)
        struct.pack_into('<Q', schema_buf, 0x30, slot_map_addr)
        struct.pack_into('<Q', slot_map_buf, tid_xform * 16, 5)

        def make_entity(pos: tuple[float, float, float], *, dynamic: bool = False) -> int:
            base_addr, ebuf = alloc_block(0x80)
            comp_arr_addr, cbuf = alloc_block(0x80)
            struct.pack_into('<Q', ebuf, 0x00, mb + rec.entity_vtable_rva)
            struct.pack_into('<Q', ebuf, 0x10, schema_addr)
            struct.pack_into('<Q', ebuf, 0x18, comp_arr_addr)
            if dynamic:
                xf_addr, xbuf = alloc_block(0x440)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
                xbuf[0x410] = 1
                struct.pack_into('<3f', xbuf, 0x188 + 0x00, 1.0, 0.0, 0.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x10, 0.0, 1.0, 0.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x20, 0.0, 0.0, 1.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x30, *pos)
                struct.pack_into('<3f', xbuf, rec.xform_dyn_vel_offset, 0.0, 0.0, 0.0)
            else:
                xf_addr, xbuf = alloc_block(0x200)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_static_vtable_rva)
                struct.pack_into('<3f', xbuf, rec.xform_static_pos_offset, *pos)
            struct.pack_into('<Q', cbuf, 5 * 8, xf_addr)
            return base_addr + rec.entity_interface_to_base_offset

        def write_pool(pool_rva: int, vt_rva: int, stride: int, items: list[tuple[int, dict[int, bytes]]]) -> None:
            if not items:
                sess.write(mb + pool_rva, bytes(0x70))
                return
            sz = 0x80 + len(items) * stride + 0x100
            slab_addr, sbuf = alloc_block(sz)
            struct.pack_into('<Q', sbuf, 0x20, 0)
            struct.pack_into('<Q', sbuf, 0x48, sz)
            for i, (ent, extra) in enumerate(items):
                o = 0x80 + i * stride
                struct.pack_into('<Q', sbuf, o, mb + vt_rva)
                struct.pack_into('<Q', sbuf, o + 0x38, ent)
                for rel, payload in extra.items():
                    sbuf[o + rel:o + rel + len(payload)] = payload
            phdr = bytearray(0x70)
            struct.pack_into('<Q', phdr, 0x30, slab_addr)
            struct.pack_into('<Q', phdr, 0x68, stride)
            sess.write(mb + pool_rva, bytes(phdr))

        player_ent = make_entity((0.0, 0.0, 0.0), dynamic=True)
        npc_slot0 = make_entity((0.0, 15.0, 200.0), dynamic=True)      # Unowned NPC ship in slot 0
        own_slot1 = make_entity((0.0, 12.0, 50.0), dynamic=True)       # Player's own ship (+0x2F8 = 1) in slot 1
        high_btn = make_entity((0.0, 2.4, -75.0))                      # Wall-mounted Hangar lift button (+2.4m)

        write_pool(rec.humanoid_pool_rva, rec.humanoid_vtable_rva, 0x600, [(player_ent, {})])
        write_pool(rec.visor_pool_rva, rec.visor_vtable_rva, 0x1E8, [(player_ent, {})])
        write_pool(rec.eye_pool_rva, rec.eye_vtable_rva, 0x9A0, [])
        write_pool(rec.identity_pool_rva, rec.identity_vtable_rva, 0x350, [])
        write_pool(rec.conversation_pool_rva, rec.conversation_vtable_rva, 0x210, [])
        write_pool(rec.event_interactable_pool_rva, rec.event_interactable_vtable_rva, 0x240, [])
        write_pool(rec.turbolift_pool_rva, rec.turbolift_vtable_rva, 0x258, [])
        write_pool(rec.turbolift_button_pool_rva, rec.turbolift_button_vtable_rva, 0x150, [(high_btn, {})])
        write_pool(rec.boardable_vessel_pool_rva, rec.boardable_vessel_vtable_rva, 0x368, [
            (npc_slot0, {rec.boardable_vessel_owned_offset: struct.pack('<Q', 0)}),
            (own_slot1, {rec.boardable_vessel_owned_offset: struct.pack('<Q', 1)}),
        ])

        hub = HumanoidStateHub()
        hangar_st = LiveStatusSnapshot(
            flags=5,
            flags2=FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_STATION | FLAGS2_ON_FOOT_IN_HANGAR | FLAGS2_BREATHABLE_ATMOSPHERE,
            fire_group=0, pips=(0, 0, 0), gui_focus=0, balance=1000,
            fuel_main=0.0, fuel_reservoir=0.0, cargo=0.0,
            latitude=None, longitude=None, heading=0, altitude=0, planet_radius=0.0,
            legal_state='Clean', disk_throttle_elapsed_s=0.1, dirty=False, status_mgr_addr=0x1000,
            oxygen=1.0, health=1.0, temperature=293.0, gravity=0.0,
        )
        # Even if a bogus external 793m overhead ship_world_pos is passed, live owned BoardableVessel wins
        snap = hub.read_snapshot(
            sess,
            {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID},
            status_hint=hangar_st,
            ship_world_pos=(0.0, 350.0, 710.0),
        )
        self.assertIsNotNone(snap)
        assert snap is not None
        ships = snap.targets_by_category('ship')
        self.assertEqual(len(ships), 1)
        self.assertEqual(ships[0].entity_addr, own_slot1)
        self.assertAlmostEqual(ships[0].distance_m, 50.0, delta=0.2)
        self.assertEqual(ships[0].floor_relation, 'same')

        lifts = snap.targets_by_category('elevator')
        self.assertEqual(len(lifts), 1)
        self.assertEqual(lifts[0].floor_relation, 'same')

        # In Concourse (>260m from Hangar ship), distant Hangar ship must not leak as a lower-floor ship target
        far_hangar_ship = make_entity((0.0, -40.0, 410.0), dynamic=True)
        write_pool(rec.boardable_vessel_pool_rva, rec.boardable_vessel_vtable_rva, 0x368, [
            (far_hangar_ship, {rec.boardable_vessel_owned_offset: struct.pack('<Q', 1)}),
        ])
        concourse_st = LiveStatusSnapshot(
            flags=5,
            flags2=FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_STATION | FLAGS2_ON_FOOT_SOCIAL_SPACE | FLAGS2_BREATHABLE_ATMOSPHERE,
            fire_group=0, pips=(0, 0, 0), gui_focus=0, balance=1000,
            fuel_main=0.0, fuel_reservoir=0.0, cargo=0.0,
            latitude=None, longitude=None, heading=0, altitude=0, planet_radius=0.0,
            legal_state='Clean', disk_throttle_elapsed_s=0.1, dirty=False, status_mgr_addr=0x1000,
            oxygen=1.0, health=1.0, temperature=293.0, gravity=0.0,
        )
        csnap = hub.read_snapshot(sess, {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID}, status_hint=concourse_st)
        self.assertIsNotNone(csnap)
        assert csnap is not None
        self.assertEqual(csnap.targets_by_category('ship'), ())

        # Boarding ring 2-hop chain (+0x310 -> +0x00 -> +0xC8) targets the exact floor ring instead of hull center
        ring_ent = make_entity((0.0, 0.0, -21.5), dynamic=True)
        holder_addr, holder_buf = alloc_block(0x40)
        vol_addr, vol_buf = alloc_block(0x100)
        struct.pack_into('<Q', holder_buf, rec.boardable_vessel_trigger_volume_offset, vol_addr)
        struct.pack_into('<Q', vol_buf, rec.boardable_vessel_trigger_entity_offset, ring_ent)
        write_pool(rec.boardable_vessel_pool_rva, rec.boardable_vessel_vtable_rva, 0x368, [
            (own_slot1, {
                rec.boardable_vessel_owned_offset: struct.pack('<Q', 1),
                rec.boardable_vessel_trigger_holder_offset: struct.pack('<Q', holder_addr),
            }),
        ])
        rsnap = hub.read_snapshot(sess, {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID}, status_hint=hangar_st)
        self.assertIsNotNone(rsnap)
        assert rsnap is not None
        rships = rsnap.targets_by_category('ship')
        self.assertEqual(len(rships), 1)
        self.assertEqual(rships[0].kind, 'ship_boarding')
        self.assertEqual(rships[0].entity_addr, ring_ent)
        self.assertAlmostEqual(rships[0].distance_m, 21.5, delta=0.2)
        self.assertEqual(rships[0].floor_relation, 'same')
        self.assertGreater(abs(rships[0].azimuth_deg), 170.0)

        # Ship-swap / elevator-reallocation regression:
        # Concourse NPC sits in HumanoidComponent slot 0 (434m away) while local player sits in slot 1!
        concourse_npc_slot0 = make_entity((100.0, 391.0, -160.0), dynamic=True)
        write_pool(rec.humanoid_pool_rva, rec.humanoid_vtable_rva, 0x600, [
            (concourse_npc_slot0, {rec.humanoid_local_flag_offset: struct.pack('<Q', 0)}),
            (player_ent, {rec.humanoid_local_flag_offset: struct.pack('<Q', 1)}),
        ])
        # Tier 1: HumanoidVisorComponent singleton locks onto local player in slot 1
        write_pool(rec.visor_pool_rva, rec.visor_vtable_rva, 0x1E8, [(player_ent, {})])
        swap_snap = hub.read_snapshot(sess, {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID}, status_hint=hangar_st)
        self.assertIsNotNone(swap_snap)
        assert swap_snap is not None
        self.assertEqual(swap_snap.player_entity_addr, player_ent)
        self.assertEqual(len(swap_snap.targets_by_category('ship')), 1)
        self.assertEqual(swap_snap.targets_by_category('ship')[0].kind, 'ship_boarding')

        # Tier 2: Even if visor pool is empty, HumanoidComponent +0x78 == 1 locks onto local player in slot 1
        write_pool(rec.visor_pool_rva, rec.visor_vtable_rva, 0x1E8, [])
        flag_snap = hub.read_snapshot(sess, {'pid': 1234, 'creation': '9999', 'build_id': BUILD_ID}, status_hint=hangar_st)
        self.assertIsNotNone(flag_snap)
        assert flag_snap is not None
        self.assertEqual(flag_snap.player_entity_addr, player_ent)
        self.assertEqual(len(flag_snap.targets_by_category('ship')), 1)

    def test_stage1_booth_stability_tracked_zero_dist_and_concourse_button_block(self) -> None:
        from native.hubs.humanoid_state.world_reader import read_on_foot_world_in_packet

        rec = KNOWN_HUMANOID_RECIPES_BY_BUILD[BUILD_ID]
        mb = 0x7FF700000000
        sess = _FakeMemSession(build_id=BUILD_ID, module_base=mb)
        tid_xform = 163
        sess.write(mb + rec.xform_type_id_rva, struct.pack('<I', tid_xform))

        heap_cursor = 0x25000000000

        def alloc_block(size: int) -> tuple[int, bytearray]:
            nonlocal heap_cursor
            addr = heap_cursor
            heap_cursor += ((size + 0xFFF) & ~0xFFF) + 0x1000
            return addr, sess.alloc(addr, size)

        schema_addr, schema_buf = alloc_block(0x60)
        slot_map_addr, slot_map_buf = alloc_block(tid_xform * 16 + 0x40)
        struct.pack_into('<Q', schema_buf, 0x30, slot_map_addr)
        struct.pack_into('<Q', slot_map_buf, tid_xform * 16, 5)

        def make_entity(pos: tuple[float, float, float], *, dynamic: bool = False) -> int:
            base_addr, ebuf = alloc_block(0x80)
            comp_arr_addr, cbuf = alloc_block(0x80)
            struct.pack_into('<Q', ebuf, 0x00, mb + rec.entity_vtable_rva)
            struct.pack_into('<Q', ebuf, 0x10, schema_addr)
            struct.pack_into('<Q', ebuf, 0x18, comp_arr_addr)
            if dynamic:
                xf_addr, xbuf = alloc_block(0x440)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
                xbuf[0x410] = 1
                struct.pack_into('<3f', xbuf, 0x188 + 0x00, 1.0, 0.0, 0.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x10, 0.0, 1.0, 0.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x20, 0.0, 0.0, 1.0)
                struct.pack_into('<3f', xbuf, 0x188 + 0x30, *pos)
            else:
                xf_addr, xbuf = alloc_block(0x200)
                struct.pack_into('<Q', xbuf, 0x00, mb + rec.xform_static_vtable_rva)
                struct.pack_into('<3f', xbuf, rec.xform_static_pos_offset, *pos)
            struct.pack_into('<Q', cbuf, 5 * 8, xf_addr)
            return base_addr + rec.entity_interface_to_base_offset

        def write_pool(pool_rva: int, vt_rva: int, stride: int, items: list[tuple[int, dict[int, bytes]]]) -> None:
            if not items:
                sess.write(mb + pool_rva, bytes(0x70))
                return
            sz = 0x80 + len(items) * stride + 0x100
            slab_addr, sbuf = alloc_block(sz)
            struct.pack_into('<Q', sbuf, 0x20, 0)
            struct.pack_into('<Q', sbuf, 0x48, sz)
            for i, (ent, extra) in enumerate(items):
                o = 0x80 + i * stride
                struct.pack_into('<Q', sbuf, o, mb + vt_rva)
                struct.pack_into('<Q', sbuf, o + 0x38, ent)
                for rel, payload in extra.items():
                    sbuf[o + rel:o + rel + len(payload)] = payload
            phdr = bytearray(0x70)
            struct.pack_into('<Q', phdr, 0x30, slab_addr)
            struct.pack_into('<Q', phdr, 0x68, stride)
            sess.write(mb + pool_rva, bytes(phdr))

        player_ent = make_entity((0.0, 0.0, 0.0), dynamic=True)
        close_npc = make_entity((0.0, 0.0, 0.05), dynamic=True)  # < 0.15m of player!
        btn1 = make_entity((0.0, 0.0, 10.0))
        btn2 = make_entity((4.0, 0.0, 10.0))
        write_pool(rec.humanoid_pool_rva, rec.humanoid_vtable_rva, 0x600, [(player_ent, {}), (close_npc, {})])
        write_pool(rec.visor_pool_rva, rec.visor_vtable_rva, 0x1E8, [(player_ent, {})])
        write_pool(rec.eye_pool_rva, rec.eye_vtable_rva, 0x9A0, [])
        write_pool(rec.identity_pool_rva, rec.identity_vtable_rva, 0x350, [])
        write_pool(rec.conversation_pool_rva, rec.conversation_vtable_rva, 0x210, [
            (close_npc, {rec.conversation_vendor_type_offset: struct.pack('<I', 4)}),
        ])
        write_pool(rec.event_interactable_pool_rva, rec.event_interactable_vtable_rva, 0x240, [])
        write_pool(rec.turbolift_pool_rva, rec.turbolift_vtable_rva, 0x258, [])
        write_pool(rec.turbolift_button_pool_rva, rec.turbolift_button_vtable_rva, 0x150, [(btn1, {}), (btn2, {})])
        write_pool(rec.boardable_vessel_pool_rva, rec.boardable_vessel_vtable_rva, 0x368, [])

        # 1. Tracked target is exempt from dist < 0.15m filter; deterministic booth indices stay pinned
        booth_map: dict[int, int] = {}
        sess.begin()
        _pe, pose, tgts1 = read_on_foot_world_in_packet(
            sess, mb, rec, tid_xform=tid_xform, zone='hangar',
            tracked_entity_addr=close_npc, booth_index_by_addr=booth_map,
        )
        sess.end_retry()
        self.assertIsNotNone(pose)
        assert pose is not None
        self.assertEqual(pose.pose_yaw_source, 'body_fallback')
        self.assertTrue(any(t.entity_addr == close_npc for t in tgts1))
        lifts1 = {t.entity_addr: t.name for t in tgts1 if t.category == 'elevator'}
        self.assertEqual(lifts1[btn1], '1')
        self.assertEqual(lifts1[btn2], '2')

        # Drop btn1 -> btn2 MUST retain booth '2' instead of renumbering to '1'!
        write_pool(rec.turbolift_button_pool_rva, rec.turbolift_button_vtable_rva, 0x150, [(btn2, {})])
        sess.begin()
        _pe2, _pose2, tgts2 = read_on_foot_world_in_packet(
            sess, mb, rec, tid_xform=tid_xform, zone='hangar',
            tracked_entity_addr=0, booth_index_by_addr=booth_map,
        )
        sess.end_retry()
        self.assertFalse(any(t.entity_addr == close_npc for t in tgts2))
        lifts2 = {t.entity_addr: t.name for t in tgts2 if t.category == 'elevator'}
        self.assertEqual(lifts2[btn2], '2')

        # 2. In concourse with suppress_turbolift_button_fallback=True, TurboLiftDoorButton fallback is blocked
        sess.begin()
        _pe3, _pose3, tgts3 = read_on_foot_world_in_packet(
            sess, mb, rec, tid_xform=tid_xform, zone='concourse',
            suppress_turbolift_button_fallback=True,
        )
        sess.end_retry()
        self.assertEqual([t for t in tgts3 if t.category == 'elevator'], [])


if __name__ == '__main__':
    unittest.main()
