"""ECS TransformComponent batch resolution and geometry helpers for Cobra SensorSystem.

Extracted from ``native/sensor_bridge.py`` to keep each native bridge module focused
and well under the module size ceiling. Pure read-only RPM, zero OCR, fail-closed.
"""
from __future__ import annotations

import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.batching import pack_read_batch_groups, resolve_batch_limits
from native.collector.packet_session import PacketAnchorChanged

from native.core.memory import _is_plausible_user_ptr, _read_batch_chunked

_USER_ADDR_MIN = 0x10000
_USER_ADDR_MAX = 1 << 47
_MAX_PACKET_COMMANDS = 1024
_MAX_PACKET_READ_BUDGET = 860
_MAX_TRANSFORM_PACKET_RETRIES = 4
_MAX_VTABLE_MISMATCH_SKIPS = 64
_MAX_LOCKED_ISOLATED_RETRIES = 3
_NON_ENTITY_XFORM_TTL_S = 8.0
_MAX_NON_ENTITY_XFORM_CACHE = 256
_MAX_COMPONENT_SLOT = 256
_MAX_WORLD_COORD_ABS = 1e8
_MAX_SPEED_MPS = 50_000.0


def _finite_vec3(v: tuple[float, float, float], *, max_abs: float = _MAX_WORLD_COORD_ABS) -> bool:
    return all(math.isfinite(c) and abs(c) <= max_abs for c in v)


def _is_unit_basis_vec(v: tuple[float, float, float]) -> bool:
    if not _finite_vec3(v, max_abs=2.0):
        return False
    norm = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return math.isfinite(norm) and 0.85 <= norm <= 1.15


def _parse_xform_payload(
    vt_rva: int,
    raw: bytes,
    *,
    dyn_vt_rva: int,
    static_vt_rva: int,
    static_pos_off: int,
    dyn_vel_off: int,
) -> tuple[
    str,
    tuple[float, float, float] | None,
    tuple[float, float, float],
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
]:
    if vt_rva == static_vt_rva:
        need = static_pos_off + 12
        if len(raw) < need:
            return ('static', None, (0.0, 0.0, 0.0), None, None, None)
        pos = struct.unpack_from('<3f', raw, static_pos_off)
        if not _finite_vec3(pos):
            return ('static', None, (0.0, 0.0, 0.0), None, None, None)
        return ('static', pos, (0.0, 0.0, 0.0), None, None, None)

    if vt_rva == dyn_vt_rva:
        need = max(0x418, dyn_vel_off + 12)
        if len(raw) < need:
            return ('dynamic', None, (0.0, 0.0, 0.0), None, None, None)
        if raw[0x410] != 0:
            mat_off = 0x188
        else:
            r188 = struct.unpack_from('<3f', raw, 0x188)
            r278 = struct.unpack_from('<3f', raw, 0x278)
            p278 = struct.unpack_from('<3f', raw, 0x278 + 0x30)
            n188 = math.sqrt(sum(v * v for v in r188)) if _finite_vec3(r188, max_abs=10.0) else 0.0
            n278 = math.sqrt(sum(v * v for v in r278)) if _finite_vec3(r278, max_abs=10.0) else 0.0
            if abs(n278 - 1.0) < 0.05 and (abs(n188 - 1.0) >= 0.05 or any(abs(v) > 1e-3 for v in p278)):
                mat_off = 0x278
            else:
                mat_off = 0x188
        right = struct.unpack_from('<3f', raw, mat_off + 0x00)
        up = struct.unpack_from('<3f', raw, mat_off + 0x10)
        fwd = struct.unpack_from('<3f', raw, mat_off + 0x20)
        pos = struct.unpack_from('<3f', raw, mat_off + 0x30)
        vel = struct.unpack_from('<3f', raw, dyn_vel_off)
        if not (_finite_vec3(pos) and _is_unit_basis_vec(right) and _is_unit_basis_vec(up) and _is_unit_basis_vec(fwd)):
            return ('dynamic', None, (0.0, 0.0, 0.0), None, None, None)
        if not _finite_vec3(vel, max_abs=_MAX_SPEED_MPS):
            vel = (0.0, 0.0, 0.0)
        return ('dynamic', pos, vel, right, up, fwd)

    return ('unknown', None, (0.0, 0.0, 0.0), None, None, None)


def _read_xform_component(
    session: Any,
    xf_ptr: int,
    anchor_slot: int,
    *,
    module_base: int,
    dyn_vt_rva: int,
    static_vt_rva: int,
    static_pos_off: int,
    dyn_vel_off: int,
) -> tuple[
    str,
    tuple[float, float, float] | None,
    tuple[float, float, float],
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
]:
    """Read Dynamic or Static TransformComponent.

    Returns ``(kind, pos, vel, right, up, fwd)``.
    """
    head = session.read(xf_ptr, 8, anchor_slot, xf_ptr, 8)
    if len(head) < 8:
        return ('unknown', None, (0.0, 0.0, 0.0), None, None, None)
    vt_rva = struct.unpack_from('<Q', head, 0)[0] - module_base

    if vt_rva == static_vt_rva:
        need = static_pos_off + 12
        sraw = session.read(xf_ptr, need, anchor_slot, xf_ptr, need)
        return _parse_xform_payload(
            vt_rva, sraw,
            dyn_vt_rva=dyn_vt_rva, static_vt_rva=static_vt_rva,
            static_pos_off=static_pos_off, dyn_vel_off=dyn_vel_off,
        )

    if vt_rva == dyn_vt_rva:
        need = max(0x418, dyn_vel_off + 12)
        xraw = session.read(xf_ptr, need, anchor_slot, xf_ptr, need)
        return _parse_xform_payload(
            vt_rva, xraw,
            dyn_vt_rva=dyn_vt_rva, static_vt_rva=static_vt_rva,
            static_pos_off=static_pos_off, dyn_vel_off=dyn_vel_off,
        )

    return ('unknown', None, (0.0, 0.0, 0.0), None, None, None)


def _end_packet(session: Any) -> bool:
    end_fn = getattr(session, 'end_retry', None)
    if not callable(end_fn):
        end_fn = getattr(session, 'end', None)
    if not callable(end_fn):
        return False
    res = end_fn()
    if isinstance(res, dict) and res.get('validated') is not True:
        return False
    return True


def _discard_packet(session: Any) -> None:
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return
    if hasattr(session, 'packet_id') and getattr(session, 'packet_id', None) is None:
        return
    discard = getattr(session, 'discard', None)
    if callable(discard):
        try:
            discard()
        except Exception:
            pass


def _resolve_now_mono(now_mono: float | None) -> float:
    if now_mono is not None and not isinstance(now_mono, bool) and isinstance(now_mono, (int, float)):
        val = float(now_mono)
        if math.isfinite(val):
            return val
    return time.monotonic()


def _cache_epoch(cache: Any) -> tuple[Any, Any, Any]:
    return (
        getattr(cache, 'pid', None),
        getattr(cache, 'creation', None),
        getattr(cache, 'radar_sys_addr', None),
    )


def _sync_non_entity_cache(cache: Any | None, now: float) -> dict[int, float] | None:
    if cache is None:
        return None
    epoch = _cache_epoch(cache)
    ptrs = getattr(cache, '_non_entity_xform_ptrs', None)
    prev_epoch = getattr(cache, '_non_entity_xform_epoch', None)
    if not isinstance(ptrs, dict) or prev_epoch != epoch:
        ptrs = {}
        try:
            setattr(cache, '_non_entity_xform_ptrs', ptrs)
            setattr(cache, '_non_entity_xform_epoch', epoch)
        except AttributeError:
            return None
    else:
        expired = [
            ptr
            for ptr, recorded_at in ptrs.items()
            if not (
                not isinstance(recorded_at, bool)
                and isinstance(recorded_at, (int, float))
                and 0.0 <= (now - float(recorded_at)) < _NON_ENTITY_XFORM_TTL_S
            )
        ]
        for ptr in expired:
            ptrs.pop(ptr, None)
    return ptrs


def _record_non_entity_ptr(ptrs: dict[int, float] | None, base_ptr: int, now: float) -> None:
    if ptrs is None or not _is_plausible_user_ptr(base_ptr):
        return
    if base_ptr not in ptrs and len(ptrs) >= _MAX_NON_ENTITY_XFORM_CACHE:
        expired = [
            ptr
            for ptr, recorded_at in ptrs.items()
            if not (
                not isinstance(recorded_at, bool)
                and isinstance(recorded_at, (int, float))
                and 0.0 <= (now - float(recorded_at)) < _NON_ENTITY_XFORM_TTL_S
            )
        ]
        for ptr in expired:
            ptrs.pop(ptr, None)
        while len(ptrs) >= _MAX_NON_ENTITY_XFORM_CACHE:
            oldest_ptr = min(ptrs, key=lambda p: float(ptrs[p]))
            ptrs.pop(oldest_ptr, None)
    ptrs[base_ptr] = now


def _build_contact_metric(
    dist_f14: float,
    ckind: str,
    cpos: tuple[float, float, float],
    cvel: tuple[float, float, float],
    own_pos: tuple[float, float, float],
    own_vel: tuple[float, float, float],
    our_right: tuple[float, float, float],
    our_up: tuple[float, float, float],
    our_fwd: tuple[float, float, float],
) -> tuple[bool, float, tuple[float, float, float], tuple[float, float, float], float, float] | None:
    dx = cpos[0] - own_pos[0]
    dy = cpos[1] - own_pos[1]
    dz = cpos[2] - own_pos[2]
    lx = dx * our_right[0] + dy * our_right[1] + dz * our_right[2]
    ly = dx * our_up[0] + dy * our_up[1] + dz * our_up[2]
    lz = dx * our_fwd[0] + dy * our_fwd[1] + dz * our_fwd[2]
    d3 = math.sqrt(lx * lx + ly * ly + lz * lz)
    if not (math.isfinite(d3) and d3 > 1e-3):
        return None
    true_dist_m = d3 if abs(d3 - dist_f14) <= max(50.0, dist_f14 * 0.15) else float(dist_f14)
    is_dynamic = (ckind == 'dynamic')
    speed_mps = math.sqrt(cvel[0] ** 2 + cvel[1] ** 2 + cvel[2] ** 2)
    rvx = cvel[0] - own_vel[0]
    rvy = cvel[1] - own_vel[1]
    rvz = cvel[2] - own_vel[2]
    closing_mps = -((rvx * dx + rvy * dy + rvz * dz) / d3)
    return (
        is_dynamic,
        true_dist_m,
        (lx, ly, lz),
        (lx / d3, ly / d3, lz / d3),
        speed_mps,
        closing_mps,
    )


def _read_batch_step(
    session: Any,
    reqs: list[tuple[int, int, int, int, int]],
    *,
    use_soft: bool,
) -> list[bytes | None]:
    if not reqs:
        return []
    if not use_soft:
        return list(_read_batch_chunked(session, reqs))
    max_items, max_batch_bytes, max_line_chars = resolve_batch_limits(session)
    out: list[bytes | None] = []
    for group in pack_read_batch_groups(
        reqs,
        max_items=min(max_items, 64),
        max_batch_bytes=max_batch_bytes,
        max_line_chars=max_line_chars,
    ):
        soft_res = session.read_batch_soft(group)
        if len(soft_res) != len(group):
            raise ValueError('batch_soft_count_mismatch')
        for ok, val_or_err in soft_res:
            out.append(val_or_err if ok else None)
    return out


def _enrich_contacts_transforms(
    session: Any,
    raw_contacts: list[tuple[int, int, float, bool, int]],
    *,
    module_base: int,
    tid_xform: int,
    ent_vt: int,
    dyn_vt: int,
    static_vt: int,
    static_pos_off: int,
    dyn_vel_off: int,
    own_pos: tuple[float, float, float],
    own_vel: tuple[float, float, float],
    our_right: tuple[float, float, float],
    our_up: tuple[float, float, float],
    our_fwd: tuple[float, float, float],
    cache: Any | None = None,
    now_mono: float | None = None,
) -> dict[int, tuple[bool, float, tuple[float, float, float], tuple[float, float, float], float, float]]:
    """Resolve contact Entity -> TransformComponent in an isolated Phase 2 fast packet.

    Runs serial non-pipelined ``object_fields(base_ptr, ent_vt, ((0x10, 16),))`` first
    to validate each Entity vtable/owner, then batches subsequent owner-anchored
    ECS/transform hops via ``session.read_batch(...)`` when supported.
    """
    now = _resolve_now_mono(now_mono)
    non_entity_ptrs = _sync_non_entity_cache(cache, now)
    candidates = [
        idx
        for idx, item in enumerate(raw_contacts)
        if _is_plausible_user_ptr(item[4]) and (non_entity_ptrs is None or item[4] not in non_entity_ptrs)
    ]
    if not candidates:
        return {}

    sm_off = tid_xform * 16
    session_supports_batch = (
        bool(getattr(session, 'supports_read_batch', False))
        and callable(getattr(session, 'read_batch', None))
    )

    def _run_batch(
        indices: list[int],
        *,
        allow_batch: bool = True,
    ) -> tuple[
        dict[int, tuple[bool, float, tuple[float, float, float], tuple[float, float, float], float, float]] | None,
        int | None,
        str | None,
    ]:
        if (
            getattr(session, 'closed', False)
            or getattr(session, 'connection_failed', False)
            or getattr(session, 'packet_id', None) is not None
        ):
            return (None, None, None)
        out: dict[int, tuple[bool, float, tuple[float, float, float], tuple[float, float, float], float, float]] = {}
        packet_open = False
        cur_idx: int | None = None
        use_read_batch_soft = (
            allow_batch
            and getattr(session, 'supports_read_batch_soft', False) is True
            and callable(getattr(session, 'read_batch_soft', None))
        )
        use_batch = allow_batch and ((session_supports_batch and len(indices) > 1) or use_read_batch_soft)
        try:
            session.begin(_MAX_PACKET_COMMANDS, 1200, fast=True)
            packet_open = True

            # Step A: Validate Entity vtable/owner first (batched soft object_batch when supported, else serial object_fields)
            validated_entities: list[tuple[int, float, int, int, int]] = []
            max_contacts_budget = (_MAX_PACKET_READ_BUDGET - 8) // 8
            step_a_indices = indices[:max_contacts_budget]
            use_object_batch_soft = (
                allow_batch
                and getattr(session, 'supports_object_batch_soft', False) is True
                and callable(getattr(session, 'object_batch', None))
            )
            if use_object_batch_soft and step_a_indices:
                obj_reqs = [
                    (raw_contacts[idx][4], ent_vt, ((0x10, 16),))
                    for idx in step_a_indices
                ]
                obj_results = session.object_batch(obj_reqs, soft=True)
                for idx, (ok, val_or_err) in zip(step_a_indices, obj_results):
                    _h, _fl, dist_f14, _lk, base_ptr = raw_contacts[idx]
                    if not ok:
                        if val_or_err == 'object_vtable_mismatch':
                            permanent_non_entity_indices.add(idx)
                            session_non_entity_ptrs.add(base_ptr)
                            _record_non_entity_ptr(non_entity_ptrs, base_ptr, now)
                        continue
                    schema_ptr, comp_arr = struct.unpack('<2Q', val_or_err[(0x10, 16)])
                    if _is_plausible_user_ptr(schema_ptr) and _is_plausible_user_ptr(comp_arr):
                        validated_entities.append((idx, dist_f14, base_ptr, schema_ptr, comp_arr))
            else:
                for idx in step_a_indices:
                    cur_idx = idx
                    _h, _fl, dist_f14, _lk, base_ptr = raw_contacts[idx]
                    efields = session.object_fields(base_ptr, ent_vt, ((0x10, 16),))
                    schema_ptr, comp_arr = struct.unpack('<2Q', efields[(0x10, 16)])
                    if _is_plausible_user_ptr(schema_ptr) and _is_plausible_user_ptr(comp_arr):
                        validated_entities.append((idx, dist_f14, base_ptr, schema_ptr, comp_arr))
                cur_idx = None

            if not validated_entities:
                validated = _end_packet(session)
                packet_open = False
                return (out, None, None) if validated else (None, None, None)

            if not use_batch:
                # Serial per-contact fallback (also identifies exact cur_idx on transient abort)
                for idx, dist_f14, base_ptr, schema_ptr, comp_arr in validated_entities:
                    cur_idx = idx
                    scraw = session.read(schema_ptr + 0x30, 8, base_ptr + 0x10, schema_ptr, 0x38)
                    if len(scraw) < 8:
                        continue
                    slot_map = struct.unpack_from('<Q', scraw, 0)[0]
                    if not _is_plausible_user_ptr(slot_map):
                        continue
                    sl_raw = session.read(slot_map + sm_off, 8, schema_ptr + 0x30, slot_map, sm_off + 8)
                    if len(sl_raw) < 8:
                        continue
                    slot_idx = struct.unpack('<Q', sl_raw)[0]
                    if slot_idx >= _MAX_COMPONENT_SLOT:
                        continue
                    xf_raw = session.read(
                        comp_arr + slot_idx * 8, 8, base_ptr + 0x18, comp_arr, (slot_idx + 1) * 8,
                    )
                    if len(xf_raw) < 8:
                        continue
                    xf_ptr = struct.unpack('<Q', xf_raw)[0]
                    if not _is_plausible_user_ptr(xf_ptr):
                        continue
                    ckind, cpos, cvel, _r, _u, _f = _read_xform_component(
                        session, xf_ptr, comp_arr + slot_idx * 8,
                        module_base=module_base, dyn_vt_rva=dyn_vt, static_vt_rva=static_vt,
                        static_pos_off=static_pos_off, dyn_vel_off=dyn_vel_off,
                    )
                    if cpos is None:
                        continue
                    metric = _build_contact_metric(
                        dist_f14, ckind, cpos, cvel, own_pos, own_vel, our_right, our_up, our_fwd,
                    )
                    if metric is not None:
                        out[idx] = metric
                cur_idx = None
                validated = _end_packet(session)
                packet_open = False
                return (out, None, None) if validated else (None, None, None)

            # Batched owner-anchored hops across validated contacts:
            # Step B: schema_ptr -> slot_map
            sc_reqs = [(sp + 0x30, 8, bp + 0x10, sp, 0x38) for _idx, _d, bp, sp, _ca in validated_entities]
            sc_blobs = _read_batch_step(session, sc_reqs, use_soft=use_read_batch_soft)
            step_c_items: list[tuple[int, float, int, int, int, int]] = []
            for (idx, dist_f14, bp, sp, ca), scraw in zip(validated_entities, sc_blobs):
                if scraw is None or len(scraw) < 8:
                    continue
                slot_map = struct.unpack_from('<Q', scraw, 0)[0]
                if _is_plausible_user_ptr(slot_map):
                    step_c_items.append((idx, dist_f14, bp, sp, ca, slot_map))

            # Step C: slot_map -> slot_idx
            step_d_items: list[tuple[int, float, int, int, int]] = []
            if step_c_items:
                sl_reqs = [(sm + sm_off, 8, sp + 0x30, sm, sm_off + 8) for _i, _d, _bp, sp, _ca, sm in step_c_items]
                sl_blobs = _read_batch_step(session, sl_reqs, use_soft=use_read_batch_soft)
                for (idx, dist_f14, bp, _sp, ca, _sm), sl_raw in zip(step_c_items, sl_blobs):
                    if sl_raw is None or len(sl_raw) < 8:
                        continue
                    slot_idx = struct.unpack('<Q', sl_raw)[0]
                    if slot_idx < _MAX_COMPONENT_SLOT:
                        step_d_items.append((idx, dist_f14, bp, ca, slot_idx))

            # Step D: comp_arr -> xf_ptr
            step_e1_items: list[tuple[int, float, int, int]] = []
            if step_d_items:
                xf_reqs = [
                    (ca + slot_idx * 8, 8, bp + 0x18, ca, (slot_idx + 1) * 8)
                    for _i, _d, bp, ca, slot_idx in step_d_items
                ]
                xf_blobs = _read_batch_step(session, xf_reqs, use_soft=use_read_batch_soft)
                for (idx, dist_f14, _bp, ca, slot_idx), xf_raw in zip(step_d_items, xf_blobs):
                    if xf_raw is None or len(xf_raw) < 8:
                        continue
                    xf_ptr = struct.unpack('<Q', xf_raw)[0]
                    if _is_plausible_user_ptr(xf_ptr):
                        step_e1_items.append((idx, dist_f14, ca + slot_idx * 8, xf_ptr))

            # Step E1: xf_ptr vtable head (8 B)
            step_e2_items: list[tuple[int, float, int, int, int, int]] = []
            if step_e1_items:
                vt_reqs = [(xf_ptr, 8, anchor, xf_ptr, 8) for _i, _d, anchor, xf_ptr in step_e1_items]
                vt_blobs = _read_batch_step(session, vt_reqs, use_soft=use_read_batch_soft)
                dyn_need = max(0x418, dyn_vel_off + 12)
                stat_need = static_pos_off + 12
                for (idx, dist_f14, anchor, xf_ptr), head in zip(step_e1_items, vt_blobs):
                    if head is None or len(head) < 8:
                        continue
                    vt_rva = struct.unpack_from('<Q', head, 0)[0] - module_base
                    if vt_rva == static_vt:
                        step_e2_items.append((idx, dist_f14, anchor, xf_ptr, vt_rva, stat_need))
                    elif vt_rva == dyn_vt:
                        step_e2_items.append((idx, dist_f14, anchor, xf_ptr, vt_rva, dyn_need))

            # Step E2: xf_ptr payloads
            if step_e2_items:
                pay_reqs = [(xf_ptr, need, anchor, xf_ptr, need) for _i, _d, anchor, xf_ptr, _vt, need in step_e2_items]
                pay_blobs = _read_batch_step(session, pay_reqs, use_soft=use_read_batch_soft)
                for (idx, dist_f14, _anchor, _xf_ptr, vt_rva, _need), payload in zip(step_e2_items, pay_blobs):
                    if payload is None:
                        continue
                    ckind, cpos, cvel, _r, _u, _f = _parse_xform_payload(
                        vt_rva, payload,
                        dyn_vt_rva=dyn_vt, static_vt_rva=static_vt,
                        static_pos_off=static_pos_off, dyn_vel_off=dyn_vel_off,
                    )
                    if cpos is None:
                        continue
                    metric = _build_contact_metric(
                        dist_f14, ckind, cpos, cvel, own_pos, own_vel, our_right, our_up, our_fwd,
                    )
                    if metric is not None:
                        out[idx] = metric

            validated = _end_packet(session)
            packet_open = False
            if not validated:
                return (None, None, None)
            return (out, None, None)
        except PacketAnchorChanged as exc:
            packet_open = False
            reason = getattr(exc, 'reason', None) or 'packet_anchor_changed'
            return (None, cur_idx, reason)
        except (NativeReadError, OSError, RuntimeError, ValueError, KeyError, struct.error):
            return (None, None, None)
        finally:
            if packet_open:
                _discard_packet(session)

    batch_skip: set[int] = set()
    permanent_non_entity_indices: set[int] = set()
    session_non_entity_ptrs: set[int] = set()
    batch_out: dict[int, tuple[bool, float, tuple[float, float, float], tuple[float, float, float], float, float]] = {}
    perm_skips = 0
    transient_attempts = 0
    allow_batch_attempt = True

    while True:
        batch_indices = [
            idx
            for idx in candidates
            if idx not in batch_skip and raw_contacts[idx][4] not in session_non_entity_ptrs
        ]
        if not batch_indices:
            break
        res, failed_idx, reason = _run_batch(batch_indices, allow_batch=allow_batch_attempt)
        if res is not None:
            batch_out = res
            break
        if reason is None:
            break
        if reason == 'object_vtable_mismatch':
            if failed_idx is None:
                break
            batch_skip.add(failed_idx)
            permanent_non_entity_indices.add(failed_idx)
            failed_ptr = raw_contacts[failed_idx][4]
            session_non_entity_ptrs.add(failed_ptr)
            _record_non_entity_ptr(non_entity_ptrs, failed_ptr, now)
            perm_skips += 1
            if perm_skips >= _MAX_VTABLE_MISMATCH_SKIPS:
                break
        else:
            if failed_idx is not None:
                batch_skip.add(failed_idx)
                allow_batch_attempt = True
            elif allow_batch_attempt and session_supports_batch and len(batch_indices) > 1:
                # Isolate the offending contact serially on the next retry so healthy siblings survive
                allow_batch_attempt = False
            transient_attempts += 1
            if transient_attempts >= _MAX_TRANSFORM_PACKET_RETRIES:
                break

    locked_idx = next((idx for idx in candidates if raw_contacts[idx][3]), None)
    if (
        locked_idx is not None
        and locked_idx not in batch_out
        and locked_idx not in permanent_non_entity_indices
        and raw_contacts[locked_idx][4] not in session_non_entity_ptrs
    ):
        for _locked_attempt in range(_MAX_LOCKED_ISOLATED_RETRIES):
            l_res, _l_failed, l_reason = _run_batch([locked_idx], allow_batch=False)
            if l_res is not None:
                batch_out.update(l_res)
                break
            if l_reason is None:
                break
            if l_reason == 'object_vtable_mismatch':
                permanent_non_entity_indices.add(locked_idx)
                failed_ptr = raw_contacts[locked_idx][4]
                session_non_entity_ptrs.add(failed_ptr)
                _record_non_entity_ptr(non_entity_ptrs, failed_ptr, now)
                break
    return batch_out
