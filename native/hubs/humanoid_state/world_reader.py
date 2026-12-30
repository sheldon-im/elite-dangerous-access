"""Pure read-only multi-slab Cobra world reader for Odyssey on-foot entities."""
from __future__ import annotations

from collections import Counter
import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from ._transforms import _is_orthonormal_basis
from native.core.memory import _is_plausible_user_ptr, _packet_invalidated, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from ._transforms import _read_xform_component
from .constants import (
    COMP_ENTITY_IFACE_OFF,
    MAX_SCAN_DISTANCE_M,
    MAX_SLABS_PER_POOL,
    MAX_SLAB_BYTES,
    POOL_HEAD_SLAB_OFF,
    POOL_SLAB_COUNT_OFF,
    POOL_STRIDE_OFF,
    POOL_TAIL_SLAB_OFF,
    SLAB_FIRST_INST_OFF,
    SLAB_PREV_OFF,
    SLAB_SIZE_OFF,
    VENDOR_NATIVE_NAMES,
    VENDOR_ROLE_KEYS,
    VENDOR_TYPE_MISSION_GIVER,
    VENDOR_TYPE_NONE,
    HumanoidBuildRecipe,
    classify_event_interactable,
    classify_turbolift_name,
    clean_npc_name,
)
from .views import OnFootPlayerPose, OnFootTarget

_MAX_COMPONENT_SLOT = 256
_MAX_WORLD_COORD_ABS = 1e7
_POOLED_CLUSTER_MIN_COUNT = 3


def _rethrow_if_packet_dead(session: Any, exc: Exception) -> None:
    if isinstance(exc, PacketAnchorChanged) and _packet_invalidated(session):
        raise exc
    if isinstance(exc, NativeReadError) and getattr(session, 'connection_failed', False):
        raise exc


def _read_cobra_str_safe(session: Any, slot_addr: int, ptr: int, *, max_len: int = 128) -> str:
    """Two-step page-safe read for Cobra ref-counted UTF-8 string (len@0, cap@8, utf8@0x14)."""
    if not _is_plausible_user_ptr(ptr):
        return ''
    try:
        hdr = session.read(ptr, 0x18, slot_addr, ptr, 0x18)
        if len(hdr) < 0x18:
            return ''
        slen, cap = struct.unpack_from('<QQ', hdr, 0)
        if not (1 <= slen <= max_len and slen <= cap <= 8192):
            return ''
        need = 0x14 + slen
        raw = session.read(ptr, need, slot_addr, ptr, need)
        if len(raw) >= need:
            return raw[0x14:need].decode('utf-8', 'replace').strip()
    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
        _rethrow_if_packet_dead(session, exc)
    return ''


def project_target_to_player_frame(
    target_pos: tuple[float, float, float],
    player_pos: tuple[float, float, float],
    right: tuple[float, float, float],
    up: tuple[float, float, float],
    fwd: tuple[float, float, float],
) -> tuple[tuple[float, float, float], float, float, float]:
    """Project a 3D world point into player local orthonormal frame ``(right, up, forward)``.

    Uses the live ``TransformComponent`` basis so floor height (``local_y``) and
    azimuth remain exact inside rotated Coriolis Concourses and on planetary spheres.
    Returns ``(local_xyz, distance_m, azimuth_deg, elevation_deg)``.
    """
    dx = float(target_pos[0]) - float(player_pos[0])
    dy = float(target_pos[1]) - float(player_pos[1])
    dz = float(target_pos[2]) - float(player_pos[2])
    dist = math.sqrt(dx * dx + dy * dy + dz * dz)
    lx = dx * right[0] + dy * right[1] + dz * right[2]
    ly = dx * up[0] + dy * up[1] + dz * up[2]
    lz = dx * fwd[0] + dy * fwd[1] + dz * fwd[2]
    horiz = math.hypot(lx, lz)
    az_deg = math.degrees(math.atan2(lx, lz)) if horiz > 1e-4 else 0.0
    el_deg = math.degrees(math.atan2(ly, horiz)) if dist > 1e-4 else 0.0
    return (lx, ly, lz), dist, az_deg, el_deg


def project_eye_basis_to_horizontal(
    eye_right: tuple[float, float, float],
    eye_up: tuple[float, float, float],
    eye_fwd: tuple[float, float, float],
    body_up: tuple[float, float, float],
) -> tuple[tuple[float, float, float], tuple[float, float, float]] | None:
    """Project live ``HumanoidEyeComponent`` basis onto the gravity-horizontal plane ``body_up``.

    In Odyssey, ``DynamicTransform`` (body/feet) stays frozen during in-place arrow turns
    until the player walks or pauses ~1s, whereas ``HumanoidEyeComponent`` updates with 0ms
    latency every frame. Projecting onto ``body_up`` yields pitch-free horizontal ``(right, fwd)``.
    """
    if not _is_orthonormal_basis(eye_right, eye_up, eye_fwd):
        return None
    bu_mag = math.sqrt(body_up[0] ** 2 + body_up[1] ** 2 + body_up[2] ** 2)
    if not (0.85 <= bu_mag <= 1.15):
        return None
    bu = (body_up[0] / bu_mag, body_up[1] / bu_mag, body_up[2] / bu_mag)

    def _cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
        return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])

    def _norm(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
        m = math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)
        return (v[0] / m, v[1] / m, v[2] / m) if m >= 0.15 else None

    df = eye_fwd[0] * bu[0] + eye_fwd[1] * bu[1] + eye_fwd[2] * bu[2]
    h_fwd = _norm((eye_fwd[0] - df * bu[0], eye_fwd[1] - df * bu[1], eye_fwd[2] - df * bu[2]))
    if h_fwd is not None:
        h_right = _norm(_cross(bu, h_fwd))
        if h_right is not None:
            return h_right, h_fwd
    dr = eye_right[0] * bu[0] + eye_right[1] * bu[1] + eye_right[2] * bu[2]
    h_right = _norm((eye_right[0] - dr * bu[0], eye_right[1] - dr * bu[1], eye_right[2] - dr * bu[2]))
    if h_right is not None:
        h_fwd = _norm(_cross(h_right, bu))
        if h_fwd is not None:
            return h_right, h_fwd
    return None


def compute_gaze_pitch_deg(
    eye_fwd: tuple[float, float, float],
    body_up: tuple[float, float, float],
    body_fwd: tuple[float, float, float],
) -> float | None:
    """Compute signed gaze pitch in degrees (``+`` looking up, ``-`` looking down, ``0`` level)."""
    if not (all(math.isfinite(v) for v in eye_fwd) and all(math.isfinite(v) for v in body_up)):
        return None
    mag = math.sqrt(eye_fwd[0] ** 2 + eye_fwd[1] ** 2 + eye_fwd[2] ** 2)
    if not (0.85 <= mag <= 1.15):
        return None
    ef = (eye_fwd[0] / mag, eye_fwd[1] / mag, eye_fwd[2] / mag)
    # Camera basis column 2 in Cobra points along -view_forward when eye faces opposite body_fwd.
    dot_fwd = ef[0] * body_fwd[0] + ef[1] * body_fwd[1] + ef[2] * body_fwd[2]
    if dot_fwd < -0.25:
        ef = (-ef[0], -ef[1], -ef[2])
    sin_pitch = max(-1.0, min(1.0, ef[0] * body_up[0] + ef[1] * body_up[1] + ef[2] * body_up[2]))
    return round(math.degrees(math.asin(sin_pitch)), 1)


def walk_cobra_pool_slabs(
    session: Any,
    mb: int,
    pool_rva: int,
    vtable_rva: int,
    *,
    max_slabs: int = MAX_SLABS_PER_POOL,
) -> tuple[list[tuple[int, int, int, bytes]], int]:
    """Walk all slabs of a Cobra component pool from head to tail.

    Returns ``(instances, stride)`` where each instance is ``(comp_addr, ent_iface, offset_in_buf, slab_buf)``.
    """
    hdr = session.module_read(pool_rva, 0x70)
    if len(hdr) < 0x70:
        return [], 0
    tail_slab = struct.unpack_from('<Q', hdr, POOL_TAIL_SLAB_OFF)[0]
    head_slab = struct.unpack_from('<Q', hdr, POOL_HEAD_SLAB_OFF)[0]
    n_slabs = struct.unpack_from('<Q', hdr, POOL_SLAB_COUNT_OFF)[0]
    stride = struct.unpack_from('<Q', hdr, POOL_STRIDE_OFF)[0]

    cur = head_slab if _is_plausible_user_ptr(head_slab) else tail_slab
    cur_slot = mb + pool_rva + (POOL_HEAD_SLAB_OFF if cur == head_slab else POOL_TAIL_SLAB_OFF)
    if not _is_plausible_user_ptr(cur):
        return [], int(stride)

    limit_slabs = min(max_slabs, max(1, int(n_slabs) + 1) if 1 <= n_slabs <= 64 else max_slabs)
    target = struct.pack('<Q', mb + vtable_rva)
    visited: set[int] = set()
    slabs_ordered: list[list[tuple[int, int, int, bytes]]] = []

    while _is_plausible_user_ptr(cur) and cur not in visited and len(visited) < limit_slabs:
        visited.add(cur)
        try:
            shdr = session.read(cur, 0x80, cur_slot, cur, 0x200)
        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
            _rethrow_if_packet_dead(session, exc)
            break
        if len(shdr) < 0x50:
            break
        prev_slab = struct.unpack_from('<Q', shdr, SLAB_PREV_OFF)[0]
        slab_sz = struct.unpack_from('<Q', shdr, SLAB_SIZE_OFF)[0]
        if not (0x100 <= slab_sz <= MAX_SLAB_BYTES):
            slab_sz = 0x10000
        try:
            buf = _read_chunked(session, cur, slab_sz, cur_slot, cur, slab_sz)
        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
            _rethrow_if_packet_dead(session, exc)
            break

        slab_insts: list[tuple[int, int, int, bytes]] = []
        pos = SLAB_FIRST_INST_OFF
        while True:
            idx = buf.find(target, pos)
            if idx == -1:
                break
            if (idx & 7) == 0 and idx + COMP_ENTITY_IFACE_OFF + 8 <= len(buf):
                ent_iface = struct.unpack_from('<Q', buf, idx + COMP_ENTITY_IFACE_OFF)[0]
                slab_insts.append((cur + idx, ent_iface, idx, buf))
            pos = idx + 8
        slabs_ordered.append(slab_insts)

        if _is_plausible_user_ptr(prev_slab) and prev_slab not in visited:
            cur_slot = cur + SLAB_PREV_OFF
            cur = prev_slab
        else:
            break

    instances: list[tuple[int, int, int, bytes]] = []
    for slab_insts in reversed(slabs_ordered):
        instances.extend(slab_insts)
    return instances, int(stride)


def resolve_entity_xform(
    session: Any,
    mb: int,
    ent_iface: int,
    tid_xform: int,
    recipe: HumanoidBuildRecipe,
) -> tuple[str, tuple[float, float, float] | None, tuple[float, float, float], tuple[float, float, float] | None, tuple[float, float, float] | None, tuple[float, float, float] | None] | None:
    """Resolve ``EntityInterface -> EntityBase -> ECS TransformComponent`` cleanly inside an active packet."""
    base_ptr = ent_iface - recipe.entity_interface_to_base_offset
    if not _is_plausible_user_ptr(base_ptr):
        return None
    try:
        efields = session.object_fields(base_ptr, recipe.entity_vtable_rva, ((0x10, 16),))
        schema_ptr, comp_arr = struct.unpack('<2Q', efields[(0x10, 16)])
        if not (_is_plausible_user_ptr(schema_ptr) and _is_plausible_user_ptr(comp_arr)):
            return None
        scraw = session.read(schema_ptr, 0x38, base_ptr + 0x10, schema_ptr, 0x38)
        if len(scraw) < 0x38:
            return None
        slot_map = struct.unpack_from('<Q', scraw, 0x30)[0]
        if not _is_plausible_user_ptr(slot_map):
            return None
        sm_off = tid_xform * 16
        sl_raw = session.read(slot_map + sm_off, 8, schema_ptr + 0x30, slot_map, sm_off + 8)
        if len(sl_raw) < 8:
            return None
        slot_idx = struct.unpack('<Q', sl_raw)[0]
        if slot_idx >= _MAX_COMPONENT_SLOT:
            return None
        xf_raw = session.read(comp_arr + slot_idx * 8, 8, base_ptr + 0x18, comp_arr, (slot_idx + 1) * 8)
        if len(xf_raw) < 8:
            return None
        xf_ptr = struct.unpack('<Q', xf_raw)[0]
        if not _is_plausible_user_ptr(xf_ptr):
            return None
        return _read_xform_component(
            session,
            xf_ptr,
            comp_arr + slot_idx * 8,
            module_base=mb,
            dyn_vt_rva=recipe.xform_dynamic_vtable_rva,
            static_vt_rva=recipe.xform_static_vtable_rva,
            static_pos_off=recipe.xform_static_pos_offset,
            dyn_vel_off=recipe.xform_dyn_vel_offset,
        )
    except (NativeReadError, PacketAnchorChanged, ValueError, KeyError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return None


def _resolve_boarding_ring_pos(
    session: Any,
    mb: int,
    comp_addr: int,
    off: int,
    buf: bytes,
    tid_xform: int,
    recipe: HumanoidBuildRecipe,
) -> tuple[int, tuple[float, float, float], tuple[float, float, float] | None] | None:
    """Follow ``BoardableVesselComponent + 0x310 -> * + 0x00 -> + 0xC8`` to the blue boarding ring entity."""
    h_off = recipe.boardable_vessel_trigger_holder_offset
    v_off = recipe.boardable_vessel_trigger_volume_offset
    e_off = recipe.boardable_vessel_trigger_entity_offset
    if h_off <= 0 or e_off <= 0 or off + h_off + 8 > len(buf):
        return None
    holder_ptr = struct.unpack_from('<Q', buf, off + h_off)[0]
    if not _is_plausible_user_ptr(holder_ptr):
        return None
    try:
        hraw = session.read(holder_ptr + v_off, 8, comp_addr + h_off, holder_ptr, v_off + 0x20)
        if len(hraw) < 8:
            return None
        vol_ptr = struct.unpack('<Q', hraw[:8])[0]
        if not _is_plausible_user_ptr(vol_ptr):
            return None
        vraw = session.read(vol_ptr + e_off, 8, holder_ptr + v_off, vol_ptr, e_off + 0x20)
        if len(vraw) < 8:
            return None
        ring_ent = struct.unpack('<Q', vraw[:8])[0]
        if not _is_plausible_user_ptr(ring_ent):
            return None
        rxf = resolve_entity_xform(session, mb, ring_ent, tid_xform, recipe)
        if rxf is not None and rxf[1] is not None and all(math.isfinite(v) for v in rxf[1]):
            rfwd = rxf[5] if (rxf[5] is not None and all(math.isfinite(v) for v in rxf[5])) else None
            return ring_ent, rxf[1], rfwd
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
    return None


def _read_player_eye_frame(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    player_entity: int,
    body_up: tuple[float, float, float],
    body_fwd: tuple[float, float, float],
) -> tuple[
    float | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
]:
    """Read live player eye basis from ``HumanoidEyeComponent`` (0ms yaw + gaze pitch)."""
    eyes, _ = walk_cobra_pool_slabs(
        session, mb, recipe.eye_pool_rva, recipe.eye_vtable_rva, max_slabs=2,
    )
    mat_off = recipe.eye_matrix_offset
    for _comp_addr, ent_iface, off, buf in eyes:
        if ent_iface != player_entity:
            continue
        if off + mat_off + 0x40 > len(buf):
            continue
        right = struct.unpack_from('<3f', buf, off + mat_off + 0x00)
        up = struct.unpack_from('<3f', buf, off + mat_off + 0x10)
        fwd = struct.unpack_from('<3f', buf, off + mat_off + 0x20)
        eye_pos = struct.unpack_from('<3f', buf, off + mat_off + 0x30)
        if not (_is_orthonormal_basis(right, up, fwd) and all(math.isfinite(v) and abs(v) <= _MAX_WORLD_COORD_ABS for v in eye_pos)):
            continue
        proj = project_eye_basis_to_horizontal(right, up, fwd, body_up)
        h_right, h_fwd = proj if proj is not None else (None, None)
        pitch = compute_gaze_pitch_deg(fwd, body_up, h_fwd if h_fwd is not None else body_fwd)
        return pitch, eye_pos, h_right, h_fwd
    return None, None, None, None


def _resolve_local_player_entity(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    hums: list[tuple[int, int, int, bytes]],
) -> int:
    """Identify the local client player's Cobra Entity universally across ship swaps and zone changes.

    1. Primary: ``HumanoidVisorComponent`` singleton pool (client-local HUD visor, n == 1).
    2. Secondary: ``HumanoidComponent`` local-player flag at ``+0x78 != 0``.
    3. Fallback: first plausible ``HumanoidComponent`` slot (synthetic test fixtures).
    """
    if recipe.visor_pool_rva and recipe.visor_vtable_rva:
        try:
            visors, _ = walk_cobra_pool_slabs(
                session, mb, recipe.visor_pool_rva, recipe.visor_vtable_rva, max_slabs=2,
            )
            for _ca, ent_iface, _off, _buf in visors:
                if _is_plausible_user_ptr(ent_iface):
                    return ent_iface
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)

    flag_off = recipe.humanoid_local_flag_offset
    if flag_off > 0:
        for _ca, ent_iface, off, buf in hums:
            if not _is_plausible_user_ptr(ent_iface):
                continue
            if off + flag_off + 8 <= len(buf) and struct.unpack_from('<Q', buf, off + flag_off)[0] != 0:
                return ent_iface

    for _ca, ent_iface, _off, _buf in hums:
        if _is_plausible_user_ptr(ent_iface):
            return ent_iface
    return 0


def read_on_foot_world_in_packet(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    *,
    tid_xform: int,
    zone: str = 'on_foot',
    heading_deg: float | None = None,
    ship_world_pos: tuple[float, float, float] | None = None,
    compass_ship_target: tuple[float, float] | None = None,
    out_meta: dict[str, Any] | None = None,
) -> tuple[int, OnFootPlayerPose | None, tuple[OnFootTarget, ...]]:
    """Read player pose and categorized 3D targets inside an ALREADY-OPEN fast packet."""
    hums, _ = walk_cobra_pool_slabs(session, mb, recipe.humanoid_pool_rva, recipe.humanoid_vtable_rva, max_slabs=8)
    player_ent = _resolve_local_player_entity(session, mb, recipe, hums)
    if not _is_plausible_user_ptr(player_ent):
        return 0, None, ()

    pxf = resolve_entity_xform(session, mb, player_ent, tid_xform, recipe)
    if pxf is None:
        return player_ent, None, ()
    _pkind, p_pos, p_vel, p_right, p_up, p_fwd = pxf
    if p_pos is None or p_right is None or p_up is None or p_fwd is None:
        return player_ent, None, ()
    if not _is_orthonormal_basis(p_right, p_up, p_fwd):
        return player_ent, None, ()

    p_speed = math.sqrt(p_vel[0] ** 2 + p_vel[1] ** 2 + p_vel[2] ** 2)
    gaze_pitch, eye_pos, eye_h_right, eye_h_fwd = _read_player_eye_frame(
        session, mb, recipe, player_ent, p_up, p_fwd,
    )
    if eye_h_right is not None and eye_h_fwd is not None:
        p_right, p_fwd = eye_h_right, eye_h_fwd
    pose = OnFootPlayerPose(
        world_pos=p_pos,
        right=p_right,
        up=p_up,
        forward=p_fwd,
        velocity=p_vel,
        speed_m_s=p_speed,
        heading_deg=heading_deg,
        gaze_pitch_deg=gaze_pitch,
        eye_pos=eye_pos,
    )

    # Read identity names, conversation vendor types, event interactables, and turbolifts
    identities, _ = walk_cobra_pool_slabs(session, mb, recipe.identity_pool_rva, recipe.identity_vtable_rva, max_slabs=6)
    conversations, _ = walk_cobra_pool_slabs(session, mb, recipe.conversation_pool_rva, recipe.conversation_vtable_rva, max_slabs=4)
    event_inters, _ = walk_cobra_pool_slabs(session, mb, recipe.event_interactable_pool_rva, recipe.event_interactable_vtable_rva, max_slabs=4)
    turbolifts, _ = walk_cobra_pool_slabs(session, mb, recipe.turbolift_pool_rva, recipe.turbolift_vtable_rva, max_slabs=4)

    # Map entity -> vendor_type from HumanoidInteractableConversationComponent
    vendor_type_by_ent: dict[int, int] = {}
    v_off = recipe.conversation_vendor_type_offset
    for _caddr, ent_iface, off, buf in conversations:
        if ent_iface == player_ent or not _is_plausible_user_ptr(ent_iface):
            continue
        if off + v_off + 4 <= len(buf):
            vendor_type_by_ent[ent_iface] = int(struct.unpack_from('<I', buf, off + v_off)[0])

    # Map entity -> cleaned NPC name ONLY for talkable NPCs (avoids reading 40+ PropNPC strings)
    name_by_ent: dict[int, str] = {}
    n_off = recipe.identity_name_offset
    for caddr, ent_iface, off, buf in identities:
        if ent_iface not in vendor_type_by_ent:
            continue
        if off + n_off + 8 <= len(buf):
            str_ptr = struct.unpack_from('<Q', buf, off + n_off)[0]
            raw_nm = _read_cobra_str_safe(session, caddr + n_off, str_ptr, max_len=128)
            cleaned = clean_npc_name(raw_nm)
            if cleaned:
                name_by_ent[ent_iface] = cleaned

    # Resolve 3D transforms for talkable NPCs and filter out off-map stacked spawn pools
    npc_positions: list[tuple[int, int, tuple[float, float, float]]] = []
    pos_buckets: Counter[tuple[int, int, int]] = Counter()
    for ent_iface, vtype in vendor_type_by_ent.items():
        xf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
        if xf is None or xf[1] is None:
            continue
        pos = xf[1]
        bucket = (int(round(pos[0] * 2.0)), int(round(pos[1] * 2.0)), int(round(pos[2] * 2.0)))
        pos_buckets[bucket] += 1
        npc_positions.append((ent_iface, vtype, pos))

    pooled_buckets = {b for b, cnt in pos_buckets.items() if cnt >= _POOLED_CLUSTER_MIN_COUNT}

    targets: list[OnFootTarget] = []
    seen_ids: set[str] = set()

    for ent_iface, vtype, pos in npc_positions:
        bucket = (int(round(pos[0] * 2.0)), int(round(pos[1] * 2.0)), int(round(pos[2] * 2.0)))
        if bucket in pooled_buckets:
            continue
        local_xyz, dist, az_deg, el_deg = project_target_to_player_frame(pos, p_pos, p_right, p_up, p_fwd)
        if dist > MAX_SCAN_DISTANCE_M or dist < 0.15:
            continue
        npc_name = name_by_ent.get(ent_iface, '')
        is_vendor = vtype in VENDOR_NATIVE_NAMES
        category = 'vendor' if is_vendor else 'npc'
        kind = VENDOR_ROLE_KEYS.get(vtype, 'mission_giver' if vtype in (VENDOR_TYPE_NONE, VENDOR_TYPE_MISSION_GIVER) else 'npc')
        role = VENDOR_NATIVE_NAMES.get(vtype, '')
        display_name = role if (is_vendor and not npc_name) else (npc_name or role or 'NPC')
        tid = f'{category}:{ent_iface:#x}'
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        targets.append(OnFootTarget(
            target_id=tid,
            category=category,
            kind=kind,
            name=display_name,
            role=role,
            world_pos=pos,
            local_xyz=local_xyz,
            distance_m=dist,
            azimuth_deg=az_deg,
            elevation_deg=el_deg,
            floor_delta_m=local_xyz[1],
            vendor_type=vtype,
            entity_addr=ent_iface,
            has_exact_3d=True,
        ))

    # EventHumanoidInteractable -> Terminals, Inter Astra Holotables, Boarding panels
    p_tag_off = recipe.event_primary_tag_offset
    s_tag_off = recipe.event_started_tag_offset
    for caddr, ent_iface, off, buf in event_inters:
        if not _is_plausible_user_ptr(ent_iface):
            continue
        p_tag = ''
        s_tag = ''
        if off + p_tag_off + 8 <= len(buf):
            p_ptr = struct.unpack_from('<Q', buf, off + p_tag_off)[0]
            p_tag = _read_cobra_str_safe(session, caddr + p_tag_off, p_ptr, max_len=128)
        if off + s_tag_off + 8 <= len(buf):
            s_ptr = struct.unpack_from('<Q', buf, off + s_tag_off)[0]
            s_tag = _read_cobra_str_safe(session, caddr + s_tag_off, s_ptr, max_len=128)
        classified = classify_event_interactable(p_tag, s_tag)
        if classified is None:
            continue
        category, kind, label = classified
        xf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
        if xf is None or xf[1] is None:
            continue
        local_xyz, dist, az_deg, el_deg = project_target_to_player_frame(xf[1], p_pos, p_right, p_up, p_fwd)
        if dist > MAX_SCAN_DISTANCE_M:
            continue
        tid = f'{category}:{ent_iface:#x}'
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        targets.append(OnFootTarget(
            target_id=tid,
            category=category,
            kind=kind,
            name=label,
            world_pos=xf[1],
            local_xyz=local_xyz,
            distance_m=dist,
            azimuth_deg=az_deg,
            elevation_deg=el_deg,
            floor_delta_m=local_xyz[1],
            entity_addr=ent_iface,
            has_exact_3d=True,
        ))

    # TurboLiftTerminal -> active Concourse elevators with live 3D transforms
    tl_off = recipe.turbolift_name_offset
    elevator_positions: list[tuple[float, float, float]] = []
    for caddr, ent_iface, off, buf in turbolifts:
        if not _is_plausible_user_ptr(ent_iface):
            continue
        xf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
        if xf is None or xf[1] is None:
            continue
        local_xyz, dist, az_deg, el_deg = project_target_to_player_frame(xf[1], p_pos, p_right, p_up, p_fwd)
        if dist > MAX_SCAN_DISTANCE_M:
            continue
        raw_nm = ''
        if off + tl_off + 8 <= len(buf):
            tl_ptr = struct.unpack_from('<Q', buf, off + tl_off)[0]
            raw_nm = _read_cobra_str_safe(session, caddr + tl_off, tl_ptr, max_len=96)
        kind, suffix = classify_turbolift_name(raw_nm)
        tid = f'elevator:{ent_iface:#x}'
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        elevator_positions.append(xf[1])
        targets.append(OnFootTarget(
            target_id=tid,
            category='elevator',
            kind=kind,
            name=suffix,
            world_pos=xf[1],
            local_xyz=local_xyz,
            distance_m=dist,
            azimuth_deg=az_deg,
            elevation_deg=el_deg,
            floor_delta_m=local_xyz[1],
            entity_addr=ent_iface,
            has_exact_3d=True,
        ))

    # TurboLiftDoorButton -> interactive Hangar Express Lift booths (also covers any lifts lacking TurboLiftTerminal xform)
    if (
        recipe.turbolift_button_pool_rva
        and recipe.turbolift_button_vtable_rva
        and not (zone == 'concourse' and elevator_positions)
    ):
        lift_btns, _ = walk_cobra_pool_slabs(
            session, mb, recipe.turbolift_button_pool_rva, recipe.turbolift_button_vtable_rva, max_slabs=4,
        )
        btn_candidates: list[tuple[int, tuple[float, float, float], tuple[float, float, float], float, float, float]] = []
        for _caddr, ent_iface, _off, _buf in lift_btns:
            if not _is_plausible_user_ptr(ent_iface):
                continue
            tid = f'elevator:{ent_iface:#x}'
            if tid in seen_ids:
                continue
            xf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
            if xf is None or xf[1] is None:
                continue
            pos = xf[1]
            # Skip buttons that duplicate an already-resolved TurboLiftTerminal bank within 8m
            if any(
                math.sqrt((pos[0] - ep[0]) ** 2 + (pos[1] - ep[1]) ** 2 + (pos[2] - ep[2]) ** 2) < 8.0
                for ep in elevator_positions
            ):
                continue
            local_xyz, dist, az_deg, el_deg = project_target_to_player_frame(pos, p_pos, p_right, p_up, p_fwd)
            if dist > MAX_SCAN_DISTANCE_M:
                continue
            btn_candidates.append((ent_iface, pos, local_xyz, dist, az_deg, el_deg))
        # Assign stable deterministic booth numbers by entity address
        btn_candidates.sort(key=lambda item: item[0])
        for idx, (ent_iface, pos, local_xyz, dist, az_deg, el_deg) in enumerate(btn_candidates, start=1):
            tid = f'elevator:{ent_iface:#x}'
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            btn_floor_delta = 0.0 if (zone == 'hangar' and abs(local_xyz[1]) <= 4.5) else local_xyz[1]
            targets.append(OnFootTarget(
                target_id=tid,
                category='elevator',
                kind='hangar_turbolift',
                name=str(idx),
                world_pos=pos,
                local_xyz=local_xyz,
                distance_m=dist,
                azimuth_deg=az_deg,
                elevation_deg=el_deg,
                floor_delta_m=btn_floor_delta,
                entity_addr=ent_iface,
                has_exact_3d=True,
            ))

    # Own Ship target: prefer live BoardableVesselComponent (verified +0x2F8 player-owned flag)
    # and resolve its exact floor-level blue boarding ring (+0x310 -> +0x00 -> +0xC8) when present;
    # fall back to ship hull center, then explicit ship_world_pos, then HUD Compass TargetList.
    is_station_interior = zone in ('hangar', 'concourse', 'station_interior')
    max_ship_dist = MAX_SCAN_DISTANCE_M if is_station_interior else 5000.0
    resolved_ship_pos: tuple[float, float, float] | None = None
    resolved_ship_hull_pos: tuple[float, float, float] | None = None
    resolved_ship_ent = 0
    resolved_ship_kind = 'own_ship'
    resolved_ship_name = 'Ship'
    resolved_ship_ring_fwd: tuple[float, float, float] | None = None
    if recipe.boardable_vessel_pool_rva and recipe.boardable_vessel_vtable_rva:
        vessels, _ = walk_cobra_pool_slabs(
            session, mb, recipe.boardable_vessel_pool_rva, recipe.boardable_vessel_vtable_rva, max_slabs=4,
        )
        owned_off = recipe.boardable_vessel_owned_offset
        best_owned: tuple[float, int, tuple[float, float, float], str, str, tuple[float, float, float] | None, tuple[float, float, float] | None] | None = None
        best_fallback: tuple[float, int, tuple[float, float, float], str, str, tuple[float, float, float] | None, tuple[float, float, float] | None] | None = None
        for idx, (caddr, ent_iface, off, buf) in enumerate(vessels):
            if not _is_plausible_user_ptr(ent_iface):
                continue
            owned_flag = 0
            if owned_off > 0 and off + owned_off + 8 <= len(buf):
                owned_flag = int(struct.unpack_from('<Q', buf, off + owned_off)[0])
            ring = _resolve_boarding_ring_pos(session, mb, caddr, off, buf, tid_xform, recipe)
            hull_pos: tuple[float, float, float] | None = None
            ring_fwd: tuple[float, float, float] | None = None
            if ring is not None:
                cand_ent, vpos, ring_fwd = ring
                cand_kind, cand_name = 'ship_boarding', 'Ship Boarding'
                # Also resolve the ship hull's 3D center for hangar obstacle avoidance around landing gear
                hxf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
                if hxf is not None and hxf[1] is not None and all(math.isfinite(v) for v in hxf[1]):
                    hull_pos = hxf[1]
            else:
                xf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
                if xf is None or xf[1] is None:
                    continue
                cand_ent, vpos = ent_iface, xf[1]
                hull_pos = xf[1]
                cand_kind, cand_name = 'own_ship', 'Ship'
            vlocal, vdist, _vaz, _vel = project_target_to_player_frame(vpos, p_pos, p_right, p_up, p_fwd)
            if not (0.0 <= vdist <= max_ship_dist):
                continue
            if zone == 'hangar' and abs(vlocal[1]) > 30.0:
                continue
            if owned_flag != 0 or ring is not None:
                if best_owned is None or vdist < best_owned[0]:
                    best_owned = (vdist, cand_ent, vpos, cand_kind, cand_name, hull_pos, ring_fwd)
            elif idx == 0 and vdist <= MAX_SCAN_DISTANCE_M:
                best_fallback = (vdist, cand_ent, vpos, cand_kind, cand_name, hull_pos, ring_fwd)
        chosen = best_owned if best_owned is not None else best_fallback
        if chosen is not None:
            resolved_ship_ent = chosen[1]
            resolved_ship_pos = chosen[2]
            resolved_ship_kind = chosen[3]
            resolved_ship_name = chosen[4]
            resolved_ship_hull_pos = chosen[5]
            resolved_ship_ring_fwd = chosen[6]

    if out_meta is not None:
        if resolved_ship_hull_pos is not None:
            out_meta['own_ship_hull_pos'] = resolved_ship_hull_pos
        if resolved_ship_ring_fwd is not None:
            out_meta['own_ship_ring_fwd'] = resolved_ship_ring_fwd
        if recipe.prop_npc_obstacle_pool_rva and recipe.prop_npc_obstacle_vtable_rva:
            from .physics_grid_reader import read_prop_npc_obstacles_in_packet

            out_meta['dynamic_obstacles'] = read_prop_npc_obstacles_in_packet(
                session,
                mb,
                recipe,
                tid_xform=tid_xform,
                player_ent=player_ent,
                player_pos=p_pos,
                player_up=p_up,
            )

    if resolved_ship_pos is None and ship_world_pos is not None:
        resolved_ship_pos = ship_world_pos

    ship_added = False
    if resolved_ship_pos is not None and all(math.isfinite(v) for v in resolved_ship_pos):
        local_xyz, dist, az_deg, el_deg = project_target_to_player_frame(resolved_ship_pos, p_pos, p_right, p_up, p_fwd)
        hangar_vert_ok = (zone != 'hangar') or (abs(local_xyz[1]) <= 30.0)
        min_ship_dist = 0.0 if resolved_ship_kind == 'ship_boarding' else 0.5
        if min_ship_dist <= dist <= max_ship_dist and hangar_vert_ok:
            # A landed ship's hull center sits 5..25m above the hangar deck / ground;
            # project floor delta to 0 and report horizontal deck distance so walking underneath
            # the ship or stepping into the blue boarding ring counts down cleanly without false "upper floor" tags.
            same_deck_ship = (zone == 'hangar') or (abs(local_xyz[1]) <= 25.0)
            ship_dist = math.hypot(local_xyz[0], local_xyz[2]) if same_deck_ship else dist
            ship_local = (local_xyz[0], 0.0, local_xyz[2]) if same_deck_ship else local_xyz
            ship_floor_delta = 0.0 if same_deck_ship else local_xyz[1]
            ship_el = 0.0 if same_deck_ship else el_deg
            targets.append(OnFootTarget(
                target_id='ship:own',
                category='ship',
                kind=resolved_ship_kind,
                name=resolved_ship_name,
                world_pos=resolved_ship_pos,
                local_xyz=ship_local,
                distance_m=ship_dist,
                azimuth_deg=az_deg,
                elevation_deg=ship_el,
                floor_delta_m=ship_floor_delta,
                entity_addr=resolved_ship_ent,
                has_exact_3d=True,
            ))
            ship_added = True
    if not ship_added and compass_ship_target is not None:
        c_dist, c_rel_az = compass_ship_target
        if math.isfinite(c_dist) and 0.5 <= c_dist <= max_ship_dist and math.isfinite(c_rel_az):
            targets.append(OnFootTarget(
                target_id='ship:compass',
                category='ship',
                kind='own_ship',
                name='Ship',
                world_pos=None,
                local_xyz=None,
                distance_m=float(c_dist),
                azimuth_deg=float(c_rel_az),
                elevation_deg=0.0,
                floor_delta_m=0.0,
                has_exact_3d=False,
            ))

    targets.sort(key=lambda t: (t.distance_m, t.name))
    return player_ent, pose, tuple(targets)
