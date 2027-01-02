"""Dedicated 50 Hz read-only fast pose reader for Odyssey on-foot tracking.

Reads cached player ``DynamicTransform``, ECS ``type_id`` ``HumanoidEyeComponent``
(with per-tick vtable + ``ent_iface`` verification and slow-pass fallback), single active
tracked target ``TransformComponent``, and live ``StatusManager Flags2`` in <= 4 small
batched RPM calls. Sets explicit ``pose_yaw_source`` (``'eye'`` or ``'body_fallback'``).
"""
from __future__ import annotations

from dataclasses import dataclass
import inspect
import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.core.memory import _exec_read_batch, _is_plausible_user_ptr, _packet_invalidated, _read_chunked
from native.core.status import resolve_status_manager_offsets, resolve_status_profile_for_build
from ._transforms import _is_orthonormal_basis, _parse_xform_payload
from .constants import (
    COMP_ENTITY_IFACE_OFF,
    MAX_SLAB_BYTES,
    MAX_SLABS_PER_POOL,
    POOL_HEAD_SLAB_OFF,
    POOL_SLAB_COUNT_OFF,
    POOL_TAIL_SLAB_OFF,
    SLAB_FIRST_INST_OFF,
    SLAB_PREV_OFF,
    SLAB_SIZE_OFF,
    HumanoidBuildRecipe,
    XformDynLayout,
)
from .views import OnFootPlayerPose

_MAX_WORLD_COORD_ABS = 1e7
_MAX_COMPONENT_SLOT = 256
_PARSE_HAS_DYN_LAYOUT = 'dyn_layout' in inspect.signature(_parse_xform_payload).parameters


def _parse_xform_with_layout(
    vt_rva: int,
    raw: bytes,
    *,
    recipe: HumanoidBuildRecipe,
) -> tuple[
    str,
    tuple[float, float, float] | None,
    tuple[float, float, float],
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
]:
    if vt_rva == recipe.xform_dynamic_vtable_rva and recipe.xform_dyn_layout is None:
        return ('dynamic', None, (0.0, 0.0, 0.0), None, None, None)
    kwargs: dict[str, Any] = {
        'dyn_vt_rva': recipe.xform_dynamic_vtable_rva,
        'static_vt_rva': recipe.xform_static_vtable_rva,
        'static_pos_off': recipe.xform_static_pos_offset,
        'dyn_vel_off': recipe.xform_dyn_vel_offset,
    }
    if _PARSE_HAS_DYN_LAYOUT:
        kwargs['dyn_layout'] = recipe.xform_dyn_layout
    return _parse_xform_payload(vt_rva, raw, **kwargs)


def _dyn_read_size(recipe: HumanoidBuildRecipe, dyn_layout: XformDynLayout | None) -> int:
    end = max(0x418, recipe.xform_dyn_vel_offset + 12)
    if dyn_layout is not None:
        end = max(
            end,
            dyn_layout.mat_off_primary + 0x40,
            dyn_layout.mat_off_alt + 0x40,
            dyn_layout.mat_flag_off + 1,
        )
    return end


def _rethrow_if_packet_dead(session: Any, exc: Exception) -> None:
    if isinstance(exc, PacketAnchorChanged) and _packet_invalidated(session):
        raise exc
    if isinstance(exc, NativeReadError) and getattr(session, 'connection_failed', False):
        raise exc


def _det_ruf(
    right: tuple[float, float, float],
    up: tuple[float, float, float],
    fwd: tuple[float, float, float],
) -> float:
    """Compute scalar triple product ``right · (up × fwd)`` to guard left/right handedness."""
    cx = up[1] * fwd[2] - up[2] * fwd[1]
    cy = up[2] * fwd[0] - up[0] * fwd[2]
    cz = up[0] * fwd[1] - up[1] * fwd[0]
    return right[0] * cx + right[1] * cy + right[2] * cz


def project_eye_basis_to_horizontal(
    eye_right: tuple[float, float, float],
    eye_up: tuple[float, float, float],
    eye_fwd: tuple[float, float, float],
    body_up: tuple[float, float, float],
) -> tuple[tuple[float, float, float], tuple[float, float, float]] | None:
    """Project live ``HumanoidEyeComponent`` basis onto the gravity-horizontal plane ``body_up``."""
    if not _is_orthonormal_basis(eye_right, eye_up, eye_fwd):
        return None
    if _det_ruf(eye_right, eye_up, eye_fwd) <= 0.85:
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

    def _valid_proj(
        h_right: tuple[float, float, float],
        h_fwd: tuple[float, float, float],
    ) -> bool:
        dot_r = h_right[0] * eye_right[0] + h_right[1] * eye_right[1] + h_right[2] * eye_right[2]
        return dot_r > 0.0 and _det_ruf(h_right, bu, h_fwd) > 0.85

    df = eye_fwd[0] * bu[0] + eye_fwd[1] * bu[1] + eye_fwd[2] * bu[2]
    h_fwd = _norm((eye_fwd[0] - df * bu[0], eye_fwd[1] - df * bu[1], eye_fwd[2] - df * bu[2]))
    if h_fwd is not None:
        h_right = _norm(_cross(bu, h_fwd))
        if h_right is not None and _valid_proj(h_right, h_fwd):
            return h_right, h_fwd
    dr = eye_right[0] * bu[0] + eye_right[1] * bu[1] + eye_right[2] * bu[2]
    h_right = _norm((eye_right[0] - dr * bu[0], eye_right[1] - dr * bu[1], eye_right[2] - dr * bu[2]))
    if h_right is not None:
        h_fwd = _norm(_cross(h_right, bu))
        if h_fwd is not None and _valid_proj(h_right, h_fwd):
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
    dot_fwd = ef[0] * body_fwd[0] + ef[1] * body_fwd[1] + ef[2] * body_fwd[2]
    if dot_fwd < -0.25:
        ef = (-ef[0], -ef[1], -ef[2])
    sin_pitch = max(-1.0, min(1.0, ef[0] * body_up[0] + ef[1] * body_up[1] + ef[2] * body_up[2]))
    return round(math.degrees(math.asin(sin_pitch)), 1)


def parse_eye_component_frame(
    buf: bytes,
    off: int,
    *,
    mat_off: int,
    body_up: tuple[float, float, float],
    body_fwd: tuple[float, float, float],
) -> tuple[
    float | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
] | None:
    """Parse ``HumanoidEyeComponent`` matrix into ``(pitch_deg, eye_pos, h_right, h_fwd)``."""
    if off + mat_off + 0x40 > len(buf):
        return None
    right = struct.unpack_from('<3f', buf, off + mat_off + 0x00)
    up = struct.unpack_from('<3f', buf, off + mat_off + 0x10)
    fwd = struct.unpack_from('<3f', buf, off + mat_off + 0x20)
    eye_pos = struct.unpack_from('<3f', buf, off + mat_off + 0x30)
    if not (
        _is_orthonormal_basis(right, up, fwd)
        and all(math.isfinite(v) and abs(v) <= _MAX_WORLD_COORD_ABS for v in eye_pos)
    ):
        return None
    proj = project_eye_basis_to_horizontal(right, up, fwd, body_up)
    h_right, h_fwd = proj if proj is not None else (None, None)
    pitch = compute_gaze_pitch_deg(fwd, body_up, h_fwd if h_fwd is not None else body_fwd)
    return pitch, eye_pos, h_right, h_fwd


def resolve_ecs_component_ptr(
    session: Any,
    ent_iface: int,
    tid: int,
    recipe: HumanoidBuildRecipe,
) -> tuple[int, int] | None:
    """Resolve ``(comp_ptr, comp_slot_addr)`` on ``ent_iface`` by ECS ``type_id``."""
    if not _is_plausible_user_ptr(ent_iface) or not (1 <= tid <= 65535):
        return None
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
        sm_off = tid * 16
        sl_raw = session.read(slot_map + sm_off, 16, schema_ptr + 0x30, slot_map, sm_off + 16)
        if len(sl_raw) < 16:
            return None
        slot_idx, slot_end = struct.unpack('<2Q', sl_raw)
        if (slot_idx == 0 and slot_end == 0) or slot_idx >= _MAX_COMPONENT_SLOT:
            return None
        slot_addr = comp_arr + slot_idx * 8
        cp_raw = session.read(slot_addr, 8, base_ptr + 0x18, comp_arr, (slot_idx + 1) * 8)
        if len(cp_raw) < 8:
            return None
        comp_ptr = struct.unpack('<Q', cp_raw)[0]
        if not _is_plausible_user_ptr(comp_ptr):
            return None
        return comp_ptr, slot_addr
    except (NativeReadError, PacketAnchorChanged, ValueError, KeyError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return None


def _find_player_eye_in_pool_anchored(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    player_entity: int,
) -> tuple[int, int, int, int, bytes, int] | None:
    """Slow-pass fallback scanning all slabs of ``eye_pool`` and returning owner-anchor metadata.

    Returns ``(comp_addr, slab_slot_addr, slab_base, slab_sz, buf, off)``.
    """
    hdr = session.module_read(recipe.eye_pool_rva, 0x70)
    if len(hdr) < 0x70:
        return None
    tail_slab = struct.unpack_from('<Q', hdr, POOL_TAIL_SLAB_OFF)[0]
    head_slab = struct.unpack_from('<Q', hdr, POOL_HEAD_SLAB_OFF)[0]
    n_slabs = struct.unpack_from('<Q', hdr, POOL_SLAB_COUNT_OFF)[0]

    cur = head_slab if _is_plausible_user_ptr(head_slab) else tail_slab
    cur_slot = mb + recipe.eye_pool_rva + (POOL_HEAD_SLAB_OFF if cur == head_slab else POOL_TAIL_SLAB_OFF)
    if not _is_plausible_user_ptr(cur):
        return None

    limit_slabs = min(MAX_SLABS_PER_POOL, max(1, int(n_slabs) + 1) if 1 <= n_slabs <= 64 else MAX_SLABS_PER_POOL)
    target = struct.pack('<Q', mb + recipe.eye_vtable_rva)
    visited: set[int] = set()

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

        pos = SLAB_FIRST_INST_OFF
        while True:
            idx = buf.find(target, pos)
            if idx == -1:
                break
            if (idx & 7) == 0 and idx + COMP_ENTITY_IFACE_OFF + 8 <= len(buf):
                ent_iface = struct.unpack_from('<Q', buf, idx + COMP_ENTITY_IFACE_OFF)[0]
                if ent_iface == player_entity:
                    return cur + idx, cur_slot, cur, slab_sz, buf, idx
            pos = idx + 8

        if _is_plausible_user_ptr(prev_slab) and prev_slab not in visited:
            cur_slot = cur + SLAB_PREV_OFF
            cur = prev_slab
        else:
            break
    return None


def find_player_eye_in_pool(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    player_entity: int,
) -> tuple[int, int, bytes, int] | None:
    """Slow-pass fallback scanning all slabs (``MAX_SLABS_PER_POOL``) of ``eye_pool``."""
    found = _find_player_eye_in_pool_anchored(session, mb, recipe, player_entity)
    if found is None:
        return None
    comp_addr, slab_slot_addr, _slab_base, _slab_sz, buf, off = found
    return comp_addr, slab_slot_addr, buf, off


def read_player_eye_frame(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    player_entity: int,
    body_up: tuple[float, float, float],
    body_fwd: tuple[float, float, float],
    *,
    tid_eye: int | None = None,
    out_anchor: dict[str, int] | None = None,
) -> tuple[
    float | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    int,
    int,
]:
    """Read live player eye basis, preferring ECS ``type_id`` lookup with pool fallback.

    Returns ``(pitch, eye_pos, h_right, h_fwd, eye_ptr, eye_slot_addr)``.
    """
    mat_off = recipe.eye_matrix_offset
    need = mat_off + 0x40
    if tid_eye is not None and 1 <= tid_eye <= 65535:
        resolved = resolve_ecs_component_ptr(session, player_entity, tid_eye, recipe)
        if resolved is not None:
            eye_ptr, eye_slot = resolved
            try:
                raw = session.read(eye_ptr, need, eye_slot, eye_ptr, need)
                if (
                    len(raw) >= need
                    and struct.unpack_from('<Q', raw, 0)[0] - mb == recipe.eye_vtable_rva
                    and struct.unpack_from('<Q', raw, COMP_ENTITY_IFACE_OFF)[0] == player_entity
                ):
                    parsed = parse_eye_component_frame(
                        raw, 0, mat_off=mat_off, body_up=body_up, body_fwd=body_fwd,
                    )
                    if parsed is not None:
                        if out_anchor is not None:
                            out_anchor['owner'] = eye_ptr
                            out_anchor['span'] = need
                        return (*parsed, eye_ptr, eye_slot)
            except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                _rethrow_if_packet_dead(session, exc)

    found = _find_player_eye_in_pool_anchored(session, mb, recipe, player_entity)
    if found is not None:
        comp_addr, slot_addr, slab_base, slab_sz, buf, off = found
        parsed = parse_eye_component_frame(
            buf, off, mat_off=mat_off, body_up=body_up, body_fwd=body_fwd,
        )
        if parsed is not None:
            if out_anchor is not None:
                out_anchor['owner'] = slab_base
                out_anchor['span'] = slab_sz
            return (*parsed, comp_addr, slot_addr)
    return None, None, None, None, 0, 0


@dataclass(frozen=True)
class FastPoseResult:
    """Result from one bounded 50 Hz fast-pose read packet."""

    pose: OnFootPlayerPose
    tracked_entity_addr: int = 0
    tracked_world_pos: tuple[float, float, float] | None = None
    flags2: int | None = None
    read_duration_ms: float = 0.0
    rpm_requests: int = 0


class FastPoseReader:
    """Dedicated 50 Hz read-only fast-pose reader (<= 4 small batched RPM calls)."""

    def __init__(self) -> None:
        self._identity: tuple[str, int] | None = None
        self._player_ent: int = 0
        self._player_xform_ptr: int = 0
        self._player_xform_slot: int = 0
        self._player_eye_ptr: int = 0
        self._player_eye_slot: int = 0
        self._player_eye_owner: int = 0
        self._player_eye_span: int = 0
        self._tid_xform: int | None = None
        self._tid_eye: int | None = None
        self._tracked_ent: int = 0
        self._tracked_xform_ptr: int = 0
        self._tracked_xform_slot: int = 0
        self._tracked_xform_read_size: int = 0
        self._last_good_eye_basis: tuple[tuple[float, float, float], tuple[float, float, float]] | None = None
        self._eye_fallback_hold_ticks: int = 0

    def invalidate(self) -> None:
        self._identity = None
        self._player_ent = 0
        self._player_xform_ptr = 0
        self._player_xform_slot = 0
        self._player_eye_ptr = 0
        self._player_eye_slot = 0
        self._player_eye_owner = 0
        self._player_eye_span = 0
        self._tid_xform = None
        self._tid_eye = None
        self._tracked_ent = 0
        self._tracked_xform_ptr = 0
        self._tracked_xform_slot = 0
        self._tracked_xform_read_size = 0
        self._last_good_eye_basis = None
        self._eye_fallback_hold_ticks = 0

    def seed_from_world_read(
        self,
        *,
        build_id: str,
        module_base: int,
        player_ent: int,
        tid_xform: int | None = None,
        tid_eye: int | None = None,
        player_xform_ptr: int = 0,
        player_xform_slot: int = 0,
        player_eye_ptr: int = 0,
        player_eye_slot: int = 0,
        player_eye_owner: int = 0,
        player_eye_span: int = 0,
        tracked_ent: int = 0,
        tracked_xform_ptr: int = 0,
        tracked_xform_slot: int = 0,
    ) -> None:
        ident = (build_id, module_base)
        if self._identity != ident or (player_ent and player_ent != self._player_ent):
            self.invalidate()
            self._identity = ident
        self._player_ent = player_ent
        if tid_xform is not None and 1 <= tid_xform <= 65535:
            self._tid_xform = tid_xform
        if tid_eye is not None and 1 <= tid_eye <= 65535:
            self._tid_eye = tid_eye
        if _is_plausible_user_ptr(player_xform_ptr):
            self._player_xform_ptr = player_xform_ptr
            self._player_xform_slot = player_xform_slot or player_xform_ptr
        if _is_plausible_user_ptr(player_eye_ptr):
            self._player_eye_ptr = player_eye_ptr
            self._player_eye_slot = player_eye_slot or player_eye_ptr
            self._player_eye_owner = player_eye_owner or player_eye_ptr
            self._player_eye_span = int(player_eye_span) if player_eye_span > 0 else 0
        if tracked_ent:
            self._tracked_ent = tracked_ent
            if _is_plausible_user_ptr(tracked_xform_ptr):
                self._tracked_xform_ptr = tracked_xform_ptr
                self._tracked_xform_slot = tracked_xform_slot or tracked_xform_ptr

    def _ensure_type_ids(self, session: Any, recipe: HumanoidBuildRecipe) -> bool:
        if self._tid_xform is None or not (1 <= self._tid_xform <= 65535):
            raw = session.module_read(recipe.xform_type_id_rva, 4)
            if len(raw) < 4:
                return False
            tid = struct.unpack('<I', raw)[0]
            if not (1 <= tid <= 65535):
                return False
            self._tid_xform = tid
        if (
            self._tid_eye is None
            and recipe.eye_ecs_type_id_rva > 0
            and callable(getattr(session, 'module_read', None))
        ):
            try:
                eraw = session.module_read(recipe.eye_ecs_type_id_rva, 4)
                if len(eraw) >= 4:
                    etid = struct.unpack('<I', eraw)[0]
                    if 1 <= etid <= 65535:
                        self._tid_eye = etid
            except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                _rethrow_if_packet_dead(session, exc)
        return True

    def _ensure_cached_pointers(
        self,
        session: Any,
        mb: int,
        recipe: HumanoidBuildRecipe,
        *,
        player_ent: int,
        tracked_entity_addr: int,
    ) -> bool:
        if not self._ensure_type_ids(session, recipe):
            return False
        if player_ent != self._player_ent:
            self._player_ent = player_ent
            self._player_xform_ptr = 0
            self._player_xform_slot = 0
            self._player_eye_ptr = 0
            self._player_eye_slot = 0
            self._player_eye_owner = 0
            self._player_eye_span = 0
        if not _is_plausible_user_ptr(self._player_ent):
            return False
        if not _is_plausible_user_ptr(self._player_xform_ptr) and self._tid_xform is not None:
            res = resolve_ecs_component_ptr(session, self._player_ent, self._tid_xform, recipe)
            if res is None:
                return False
            self._player_xform_ptr, self._player_xform_slot = res
        if not _is_plausible_user_ptr(self._player_eye_ptr):
            if self._tid_eye is not None:
                eres = resolve_ecs_component_ptr(session, self._player_ent, self._tid_eye, recipe)
                if eres is not None:
                    self._player_eye_ptr, self._player_eye_slot = eres
                    self._player_eye_owner = eres[0]
                    self._player_eye_span = recipe.eye_matrix_offset + 0x40
            if not _is_plausible_user_ptr(self._player_eye_ptr):
                found = _find_player_eye_in_pool_anchored(session, mb, recipe, self._player_ent)
                if found is not None:
                    comp_addr, slab_slot, slab_base, slab_sz, _buf, _off = found
                    self._player_eye_ptr = comp_addr
                    self._player_eye_slot = slab_slot
                    self._player_eye_owner = slab_base
                    self._player_eye_span = slab_sz
        if tracked_entity_addr != self._tracked_ent:
            self._tracked_ent = tracked_entity_addr
            self._tracked_xform_ptr = 0
            self._tracked_xform_slot = 0
            self._tracked_xform_read_size = 0
        if (
            _is_plausible_user_ptr(self._tracked_ent)
            and not _is_plausible_user_ptr(self._tracked_xform_ptr)
            and self._tid_xform is not None
        ):
            tres = resolve_ecs_component_ptr(session, self._tracked_ent, self._tid_xform, recipe)
            if tres is not None:
                txf_ptr, txf_slot = tres
                try:
                    vt_raw = session.read(txf_ptr, 8, txf_slot, txf_ptr, 8)
                    if len(vt_raw) >= 8:
                        vt_rva = struct.unpack_from('<Q', vt_raw, 0)[0] - mb
                        if vt_rva == recipe.xform_static_vtable_rva:
                            self._tracked_xform_ptr = txf_ptr
                            self._tracked_xform_slot = txf_slot
                            self._tracked_xform_read_size = recipe.xform_static_pos_offset + 12
                        elif vt_rva == recipe.xform_dynamic_vtable_rva:
                            self._tracked_xform_ptr = txf_ptr
                            self._tracked_xform_slot = txf_slot
                            self._tracked_xform_read_size = _dyn_read_size(recipe, recipe.xform_dyn_layout)
                except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                    _rethrow_if_packet_dead(session, exc)
        return _is_plausible_user_ptr(self._player_xform_ptr)

    def read_fast_pose(
        self,
        session: Any,
        mb: int,
        recipe: HumanoidBuildRecipe,
        *,
        build_id: str,
        player_ent: int,
        tracked_entity_addr: int = 0,
        status_mgr_addr: int = 0,
        status_mgr_slab_base: int = 0,
        heading_deg: float | None = None,
    ) -> FastPoseResult | None:
        """Read player pose, eye yaw/pitch, tracked target pos, and Flags2 inside an open packet."""
        if recipe.xform_dyn_layout is None:
            return None
        ident = (build_id, mb)
        if self._identity != ident:
            self.invalidate()
            self._identity = ident
        if not self._ensure_cached_pointers(
            session, mb, recipe, player_ent=player_ent, tracked_entity_addr=tracked_entity_addr,
        ):
            return None

        t0 = time.monotonic()
        dyn_sz = _dyn_read_size(recipe, recipe.xform_dyn_layout)
        eye_sz = recipe.eye_matrix_offset + 0x40
        reqs: list[tuple[int, int, int, int, int]] = [
            (self._player_xform_ptr, dyn_sz, self._player_xform_slot, self._player_xform_ptr, dyn_sz),
        ]
        idx_eye = -1
        if _is_plausible_user_ptr(self._player_eye_ptr):
            eye_owner = self._player_eye_owner or self._player_eye_ptr
            eye_span = max(self._player_eye_span, (self._player_eye_ptr - eye_owner) + eye_sz)
            idx_eye = len(reqs)
            reqs.append((self._player_eye_ptr, eye_sz, self._player_eye_slot, eye_owner, eye_span))
        idx_tracked = -1
        if _is_plausible_user_ptr(self._tracked_xform_ptr) and self._tracked_xform_read_size > 0:
            idx_tracked = len(reqs)
            tsz = self._tracked_xform_read_size
            reqs.append((
                self._tracked_xform_ptr, tsz, self._tracked_xform_slot, self._tracked_xform_ptr, tsz,
            ))
        idx_flags2 = -1
        flags_base: int | None = None
        if _is_plausible_user_ptr(status_mgr_addr):
            sm_off = resolve_status_manager_offsets(build_id)
            sm_prof = resolve_status_profile_for_build(build_id)
            if sm_off is not None and sm_prof is not None:
                sm_owner = 0
                if (
                    _is_plausible_user_ptr(status_mgr_slab_base)
                    and 0 <= status_mgr_addr - status_mgr_slab_base <= 0x20000
                ):
                    sm_owner = status_mgr_slab_base
                elif status_mgr_slab_base == 0 and status_mgr_addr > sm_prof.slab_instance_offset:
                    sm_owner = status_mgr_addr - sm_prof.slab_instance_offset
                if sm_owner:
                    flags_base = sm_off.flags_base
                    sm_slot = mb + sm_prof.pool_slab_rva
                    sm_span = (status_mgr_addr - sm_owner) + flags_base + 56
                    idx_flags2 = len(reqs)
                    reqs.append((
                        status_mgr_addr + flags_base + 32,
                        24,
                        sm_slot,
                        sm_owner,
                        sm_span,
                    ))

        blobs = _exec_read_batch(session, reqs)
        rpm_count = len(reqs)

        p_raw = blobs[0] if len(blobs) > 0 else None
        if p_raw is None or len(p_raw) < 8:
            self._player_xform_ptr = 0
            return None
        p_vt_rva = struct.unpack_from('<Q', p_raw, 0)[0] - mb
        pxf = _parse_xform_with_layout(p_vt_rva, p_raw, recipe=recipe)
        _pkind, p_pos, p_vel, p_right, p_up, p_fwd = pxf
        if p_pos is None or p_right is None or p_up is None or p_fwd is None:
            self._player_xform_ptr = 0
            return None
        if not _is_orthonormal_basis(p_right, p_up, p_fwd):
            self._player_xform_ptr = 0
            return None

        # Per-tick vtable + ent_iface validation for HumanoidEyeComponent with slow-pass fallback
        eye_pitch: float | None = None
        eye_pos: tuple[float, float, float] | None = None
        pose_yaw_source = 'body_fallback'
        e_raw = blobs[idx_eye] if (idx_eye >= 0 and idx_eye < len(blobs)) else None
        eye_ok = False
        if (
            e_raw is not None
            and len(e_raw) >= eye_sz
            and struct.unpack_from('<Q', e_raw, 0)[0] - mb == recipe.eye_vtable_rva
            and struct.unpack_from('<Q', e_raw, COMP_ENTITY_IFACE_OFF)[0] == self._player_ent
        ):
            parsed = parse_eye_component_frame(
                e_raw, 0, mat_off=recipe.eye_matrix_offset, body_up=p_up, body_fwd=p_fwd,
            )
            if parsed is not None:
                eye_pitch, eye_pos, h_right, h_fwd = parsed
                if h_right is not None and h_fwd is not None:
                    p_right, p_fwd = h_right, h_fwd
                    pose_yaw_source = 'eye'
                eye_ok = True
        if not eye_ok:
            # Slow-pass fallback when cached eye pointer misses or fails validation
            self._player_eye_ptr = 0
            self._player_eye_slot = 0
            self._player_eye_owner = 0
            self._player_eye_span = 0
            fb_anchor: dict[str, int] = {}
            fb_pitch, fb_epos, fb_r, fb_f, fb_ptr, fb_slot = read_player_eye_frame(
                session, mb, recipe, self._player_ent, p_up, p_fwd, tid_eye=self._tid_eye, out_anchor=fb_anchor,
            )
            if _is_plausible_user_ptr(fb_ptr):
                self._player_eye_ptr = fb_ptr
                self._player_eye_slot = fb_slot or fb_ptr
                self._player_eye_owner = fb_anchor.get('owner', fb_ptr)
                self._player_eye_span = fb_anchor.get('span', eye_sz)
            if fb_r is not None and fb_f is not None:
                p_right, p_fwd = fb_r, fb_f
                eye_pitch, eye_pos = fb_pitch, fb_epos
                pose_yaw_source = 'eye'

        if pose_yaw_source == 'eye':
            self._last_good_eye_basis = (p_right, p_fwd)
            self._eye_fallback_hold_ticks = 0
        elif self._last_good_eye_basis is not None:
            _lg_r, lg_f = self._last_good_eye_basis
            dot_f = max(-1.0, min(1.0, p_fwd[0] * lg_f[0] + p_fwd[1] * lg_f[1] + p_fwd[2] * lg_f[2]))
            jump_deg = math.degrees(math.acos(dot_f))
            if jump_deg >= 15.0 and self._eye_fallback_hold_ticks < 3:
                p_right, p_fwd = self._last_good_eye_basis
                self._eye_fallback_hold_ticks += 1
                pose_yaw_source = 'eye_held'
            else:
                self._last_good_eye_basis = None
                self._eye_fallback_hold_ticks = 0

        # Tracked target transform
        tracked_world_pos: tuple[float, float, float] | None = None
        if idx_tracked >= 0 and idx_tracked < len(blobs):
            t_raw = blobs[idx_tracked]
            if t_raw is not None and len(t_raw) >= 8:
                t_vt_rva = struct.unpack_from('<Q', t_raw, 0)[0] - mb
                txf = _parse_xform_with_layout(t_vt_rva, t_raw, recipe=recipe)
                if txf[1] is not None and all(math.isfinite(v) for v in txf[1]):
                    tracked_world_pos = txf[1]
                else:
                    self._tracked_xform_ptr = 0
            else:
                self._tracked_xform_ptr = 0

        # Live StatusManager Flags2
        flags2_val: int | None = None
        if idx_flags2 >= 0 and idx_flags2 < len(blobs) and flags_base is not None:
            f_raw = blobs[idx_flags2]
            if f_raw is not None and len(f_raw) >= 24:
                f2 = 0
                for i in range(24):
                    if f_raw[i]:
                        f2 |= (1 << i)
                flags2_val = f2

        p_speed = math.sqrt(p_vel[0] ** 2 + p_vel[1] ** 2 + p_vel[2] ** 2)
        pose = OnFootPlayerPose(
            world_pos=p_pos,
            right=p_right,
            up=p_up,
            forward=p_fwd,
            velocity=p_vel,
            speed_m_s=p_speed,
            heading_deg=heading_deg,
            gaze_pitch_deg=eye_pitch,
            eye_pos=eye_pos,
            pose_yaw_source=pose_yaw_source,
        )
        return FastPoseResult(
            pose=pose,
            tracked_entity_addr=self._tracked_ent,
            tracked_world_pos=tracked_world_pos,
            flags2=flags2_val,
            read_duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
            rpm_requests=rpm_count,
        )
