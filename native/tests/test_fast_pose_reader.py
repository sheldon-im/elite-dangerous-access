"""Offline unit tests for 50 Hz FastPoseReader, ECS HumanoidEyeComponent, and fallbacks."""
from __future__ import annotations

import math
import struct
import unittest

from native.hubs.humanoid_state import (
    FLAGS2_ON_FOOT,
    FLAGS2_ON_FOOT_IN_STATION,
    FLAGS2_ON_FOOT_SOCIAL_SPACE,
    KNOWN_HUMANOID_RECIPES_BY_BUILD,
    HumanoidBuildRecipe,
    HumanoidStateHub,
    OnFootTarget,
)
from native.hubs.humanoid_state.fast_pose_reader import FastPoseReader
from native.core.status import LiveStatusSnapshot

BUILD_ID = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))


class _BatchFakeSession:
    """In-memory fake session tracking read_batch calls and supporting ECS type_id reads."""

    def __init__(self, *, build_id: str, module_base: int = 0x7FF700000000) -> None:
        self.build_id = build_id
        self.module_base = module_base
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self.supports_read_batch = True
        self.max_read_batch_items = 64
        self.effective_max_batch_bytes = 32768
        self.max_read_batch_line_chars = 3960
        self.game = {'pid': 5678, 'creation': '12345'}
        self._mem: dict[int, bytearray] = {}
        self.batch_calls: int = 0
        self.batch_item_counts: list[int] = []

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
        self._mem[addr] = bytearray(data)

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

    def read_batch(self, reqs) -> list[bytes]:
        self.batch_calls += 1
        self.batch_item_counts.append(len(reqs))
        return [self._slice(addr, size) for addr, size, *_rest in reqs]

    def object_fields(self, addr: int, vtable_rva: int, fields) -> dict:
        vt = struct.unpack('<Q', self._slice(addr, 8))[0]
        if vt != self.module_base + vtable_rva:
            raise ValueError('vtable_mismatch')
        return {(off, sz): self._slice(addr + off, sz) for off, sz in fields}


def _build_fast_pose_fixture() -> tuple[_BatchFakeSession, HumanoidBuildRecipe, dict]:
    mb = 0x7FF700000000
    base_rec = KNOWN_HUMANOID_RECIPES_BY_BUILD[BUILD_ID]
    eye_tid_rva = 0x6034A90
    rec = HumanoidBuildRecipe(
        **{**base_rec.__dict__, 'eye_ecs_type_id_rva': eye_tid_rva},
    )
    sess = _BatchFakeSession(build_id=BUILD_ID, module_base=mb)
    tid_xform = 163
    tid_eye = 211
    sess.write(mb + rec.xform_type_id_rva, struct.pack('<I', tid_xform))
    sess.write(mb + rec.eye_ecs_type_id_rva, struct.pack('<I', tid_eye))

    heap_cursor = 0x26000000000

    def alloc_block(size: int) -> tuple[int, bytearray]:
        nonlocal heap_cursor
        addr = heap_cursor
        heap_cursor += ((size + 0xFFF) & ~0xFFF) + 0x1000
        return addr, sess.alloc(addr, size)

    schema_addr, schema_buf = alloc_block(0x60)
    slot_map_addr, slot_map_buf = alloc_block(max(tid_xform, tid_eye) * 16 + 0x40)
    struct.pack_into('<Q', schema_buf, 0x30, slot_map_addr)
    struct.pack_into('<Q', slot_map_buf, tid_xform * 16, 5)
    struct.pack_into('<Q', slot_map_buf, tid_eye * 16, 7)

    # Player entity (slot 5 = dyn xform, slot 7 = eye component)
    p_base, p_ebuf = alloc_block(0x80)
    p_comp, p_cbuf = alloc_block(0x80)
    struct.pack_into('<Q', p_ebuf, 0x00, mb + rec.entity_vtable_rva)
    struct.pack_into('<Q', p_ebuf, 0x10, schema_addr)
    struct.pack_into('<Q', p_ebuf, 0x18, p_comp)
    player_ent = p_base + rec.entity_interface_to_base_offset

    p_xf, p_xbuf = alloc_block(0x440)
    struct.pack_into('<Q', p_xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
    p_xbuf[0x410] = 1
    struct.pack_into('<3f', p_xbuf, 0x188 + 0x00, 1.0, 0.0, 0.0)
    struct.pack_into('<3f', p_xbuf, 0x188 + 0x10, 0.0, 1.0, 0.0)
    struct.pack_into('<3f', p_xbuf, 0x188 + 0x20, 0.0, 0.0, 1.0)
    struct.pack_into('<3f', p_xbuf, 0x188 + 0x30, 0.0, 0.0, 0.0)
    struct.pack_into('<3f', p_xbuf, rec.xform_dyn_vel_offset, 0.0, 0.0, 1.5)
    struct.pack_into('<Q', p_cbuf, 5 * 8, p_xf)

    # Eye facing +90 deg right (X+) while body faces Z+
    eye_ptr, eye_buf = alloc_block(0x9A0)
    struct.pack_into('<Q', eye_buf, 0x00, mb + rec.eye_vtable_rva)
    struct.pack_into('<Q', eye_buf, 0x38, player_ent)
    struct.pack_into('<3f4x3f4x3f4x3f4x', eye_buf, rec.eye_matrix_offset, 0.0, 0.0, -1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.6, 0.0)
    struct.pack_into('<Q', p_cbuf, 7 * 8, eye_ptr)

    # Tracked vendor entity (static or dynamic transform at (10, 0, 0))
    t_base, t_ebuf = alloc_block(0x80)
    t_comp, t_cbuf = alloc_block(0x80)
    struct.pack_into('<Q', t_ebuf, 0x00, mb + rec.entity_vtable_rva)
    struct.pack_into('<Q', t_ebuf, 0x10, schema_addr)
    struct.pack_into('<Q', t_ebuf, 0x18, t_comp)
    tracked_ent = t_base + rec.entity_interface_to_base_offset
    t_xf, t_xbuf = alloc_block(0x440)
    struct.pack_into('<Q', t_xbuf, 0x00, mb + rec.xform_dynamic_vtable_rva)
    t_xbuf[0x410] = 1
    struct.pack_into('<3f', t_xbuf, 0x188 + 0x00, 1.0, 0.0, 0.0)
    struct.pack_into('<3f', t_xbuf, 0x188 + 0x10, 0.0, 1.0, 0.0)
    struct.pack_into('<3f', t_xbuf, 0x188 + 0x20, 0.0, 0.0, 1.0)
    struct.pack_into('<3f', t_xbuf, 0x188 + 0x30, 10.0, 0.0, 0.0)
    struct.pack_into('<Q', t_cbuf, 5 * 8, t_xf)

    # Live StatusManager block with Flags2 ON_FOOT | IN_STATION | SOCIAL_SPACE
    sm_addr, sm_buf = alloc_block(0x160)
    sm_buf[0x98 + 32 + 0] = 1   # bit 0: ON_FOOT
    sm_buf[0x98 + 32 + 3] = 1   # bit 3: IN_STATION
    sm_buf[0x98 + 32 + 14] = 1  # bit 14: SOCIAL_SPACE

    # Empty pools for fallback tests unless populated
    for prva in (rec.eye_pool_rva,):
        sess.write(mb + prva, bytes(0x70))

    meta = {
        'mb': mb,
        'player_ent': player_ent,
        'p_xf': p_xf,
        'p_xbuf': p_xbuf,
        'eye_ptr': eye_ptr,
        'eye_buf': eye_buf,
        'tracked_ent': tracked_ent,
        't_xbuf': t_xbuf,
        'sm_addr': sm_addr,
        'sm_buf': sm_buf,
        'alloc_block': alloc_block,
    }
    return sess, rec, meta


class FastPoseReaderTests(unittest.TestCase):
    def test_fast_pose_batched_read_eye_yaw_tracked_target_and_flags2(self) -> None:
        sess, rec, meta = _build_fast_pose_fixture()
        reader = FastPoseReader()
        sess.begin()
        res = reader.read_fast_pose(
            sess,
            meta['mb'],
            rec,
            build_id=BUILD_ID,
            player_ent=meta['player_ent'],
            tracked_entity_addr=meta['tracked_ent'],
            status_mgr_addr=meta['sm_addr'],
            heading_deg=90.0,
        )
        sess.end_retry()
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.pose.pose_yaw_source, 'eye')
        self.assertAlmostEqual(res.pose.forward[0], 1.0, delta=0.02)
        self.assertEqual(res.tracked_world_pos, (10.0, 0.0, 0.0))
        self.assertEqual(
            res.flags2,
            FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_STATION | FLAGS2_ON_FOOT_SOCIAL_SPACE,
        )
        self.assertLessEqual(res.rpm_requests, 4)

        # Second warm tick MUST use exactly 1 read_batch call with <= 4 items!
        sess.batch_calls = 0
        sess.batch_item_counts.clear()
        sess.begin()
        res2 = reader.read_fast_pose(
            sess,
            meta['mb'],
            rec,
            build_id=BUILD_ID,
            player_ent=meta['player_ent'],
            tracked_entity_addr=meta['tracked_ent'],
            status_mgr_addr=meta['sm_addr'],
        )
        sess.end_retry()
        self.assertIsNotNone(res2)
        self.assertEqual(sess.batch_calls, 1)
        self.assertLessEqual(sess.batch_item_counts[0], 4)

    def test_eye_vtable_mismatch_triggers_slow_pass_and_body_fallback(self) -> None:
        sess, rec, meta = _build_fast_pose_fixture()
        reader = FastPoseReader()
        sess.begin()
        res0 = reader.read_fast_pose(
            sess, meta['mb'], rec, build_id=BUILD_ID, player_ent=meta['player_ent'],
        )
        sess.end_retry()
        self.assertIsNotNone(res0)
        assert res0 is not None
        self.assertEqual(res0.pose.pose_yaw_source, 'eye')

        # Corrupt cached eye component's ent_iface -> must NOT trust stale pointer;
        # when both ECS and pool fail, must explicitly report 'body_fallback'!
        struct.pack_into('<Q', meta['eye_buf'], 0x38, 0xDEADBEEF)
        sess.begin()
        res_fb = reader.read_fast_pose(
            sess, meta['mb'], rec, build_id=BUILD_ID, player_ent=meta['player_ent'],
        )
        sess.end_retry()
        self.assertIsNotNone(res_fb)
        assert res_fb is not None
        self.assertEqual(res_fb.pose.pose_yaw_source, 'body_fallback')
        self.assertAlmostEqual(res_fb.pose.forward[2], 1.0, delta=0.02)

        # Put a valid eye component on slab 3 (index 2 of 3 slabs) of eye_pool to verify
        # slow-pass fallback walks > 2 slabs (MAX_SLABS_PER_POOL)!
        alloc_block = meta['alloc_block']
        mb = meta['mb']
        stride = 0x9A0
        prev_addr = 0
        tail_addr = 0
        for slab_idx in range(3):
            sz = 0x80 + stride + 0x40
            saddr, sbuf = alloc_block(sz)
            if tail_addr == 0:
                tail_addr = saddr
            struct.pack_into('<Q', sbuf, 0x20, prev_addr)
            struct.pack_into('<Q', sbuf, 0x48, sz)
            if slab_idx == 2:
                struct.pack_into('<Q', sbuf, 0x80, mb + rec.eye_vtable_rva)
                struct.pack_into('<Q', sbuf, 0x80 + 0x38, meta['player_ent'])
                struct.pack_into(
                    '<3f4x3f4x3f4x3f4x',
                    sbuf,
                    0x80 + rec.eye_matrix_offset,
                    0.0, 0.0, -1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.6, 0.0,
                )
            else:
                struct.pack_into('<Q', sbuf, 0x80, mb + rec.eye_vtable_rva)
                struct.pack_into('<Q', sbuf, 0x80 + 0x38, 0x26000099999)
            prev_addr = saddr
        phdr = bytearray(0x70)
        struct.pack_into('<Q', phdr, 0x30, tail_addr)
        struct.pack_into('<Q', phdr, 0x40, prev_addr)
        struct.pack_into('<Q', phdr, 0x48, 3)
        struct.pack_into('<Q', phdr, 0x68, stride)
        sess.write(mb + rec.eye_pool_rva, bytes(phdr))

        # Force fallback via corrupted vtable on cached pointer -> recovers via 3-slab eye_pool walk!
        struct.pack_into('<Q', meta['eye_buf'], 0x00, 0xDEAD)
        sess.begin()
        res_rec = reader.read_fast_pose(
            sess, meta['mb'], rec, build_id=BUILD_ID, player_ent=meta['player_ent'],
        )
        sess.end_retry()
        self.assertIsNotNone(res_rec)
        assert res_rec is not None
        self.assertEqual(res_rec.pose.pose_yaw_source, 'eye')
        self.assertAlmostEqual(res_rec.pose.forward[0], 1.0, delta=0.02)

    def test_fail_closed_when_xform_dyn_layout_missing(self) -> None:
        sess, rec, meta = _build_fast_pose_fixture()
        no_dyn_rec = HumanoidBuildRecipe(**{**rec.__dict__, 'xform_dyn_layout': None})
        reader = FastPoseReader()
        sess.begin()
        res = reader.read_fast_pose(
            sess, meta['mb'], no_dyn_rec, build_id=BUILD_ID, player_ent=meta['player_ent'],
        )
        sess.end_retry()
        self.assertIsNone(res)

    def test_hub_read_fast_pose_reprojects_targets_and_exits_on_zone_change(self) -> None:
        import unittest.mock as mock

        sess, rec, meta = _build_fast_pose_fixture()
        hub = HumanoidStateHub()
        # Seed hub._latest with an initial concourse snapshot
        from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose

        hub._identity = (5678, '12345', BUILD_ID, meta['mb'])
        hub._latest = HumanoidStateSnapshot(
            on_foot=True,
            flags2=FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_STATION | FLAGS2_ON_FOOT_SOCIAL_SPACE,
            zone='concourse',
            player_entity_addr=meta['player_ent'],
            pose=OnFootPlayerPose(world_pos=(0, 0, 0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1)),
            targets=(
                OnFootTarget(
                    target_id=f'vendor:{meta["tracked_ent"]:#x}',
                    category='vendor',
                    kind='inter_astra',
                    name='Ambrose Jimenez',
                    role='Inter Astra',
                    world_pos=(10.0, 0.0, 0.0),
                    distance_m=10.0,
                    azimuth_deg=90.0,
                    entity_addr=meta['tracked_ent'],
                ),
            ),
        )
        with mock.patch('native.hubs.humanoid_state.hub.resolve_humanoid_recipe', return_value=rec):
            snap = hub.read_fast_pose(
                sess,
                {'pid': 5678, 'creation': '12345', 'build_id': BUILD_ID},
                tracked_entity_addr=meta['tracked_ent'],
            )
            self.assertIsNotNone(snap)
            assert snap is not None
            # Eye faces +X (toward tracked vendor at (10, 0, 0)) -> reprojected azimuth is 0 deg!
            self.assertAlmostEqual(snap.targets[0].azimuth_deg, 0.0, delta=0.5)
            self.assertEqual(snap.pose.pose_yaw_source, 'eye')

            # If Flags2 drops ON_FOOT bit, read_fast_pose fails closed (returns None so caller exits foot)
            meta['sm_buf'][0x98 + 32 + 0] = 0
            self.assertIsNone(hub.read_fast_pose(
                sess,
                {'pid': 5678, 'creation': '12345', 'build_id': BUILD_ID},
                status_hint=LiveStatusSnapshot(
                    flags=0, flags2=FLAGS2_ON_FOOT | FLAGS2_ON_FOOT_IN_STATION | FLAGS2_ON_FOOT_SOCIAL_SPACE,
                    fire_group=0, pips=(4, 4, 4), gui_focus=0, balance=0,
                    fuel_main=0.0, fuel_reservoir=0.0, cargo=0.0, latitude=None, longitude=None,
                    heading=0, altitude=0, planet_radius=0.0, legal_state='Clean',
                    disk_throttle_elapsed_s=0.1, dirty=False, status_mgr_addr=meta['sm_addr'],
                ),
            ))


if __name__ == '__main__':
    unittest.main()
