"""Unified Native Humanoid State Hub for Odyssey on-foot 3D navigation and telemetry."""
from __future__ import annotations

import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.core.status import LiveStatusSnapshot
from .constants import (
    FLAGS2_BREATHABLE_ATMOSPHERE,
    FLAGS2_LOW_HEALTH,
    FLAGS2_LOW_OXYGEN,
    FLAGS2_ON_FOOT,
    detect_on_foot_zone,
    resolve_humanoid_recipe,
)
from .fast_pose_reader import FastPoseReader
from .navmesh_reader import DetourNavMeshReader, NavMeshGraph
from .physics_grid_reader import DEFAULT_PHYSICS_CELL_M, PhysicsNavGrid, PhysicsNavGridReader
from .views import (
    HumanoidStateSnapshot,
    OnFootInteractionPrompt,
    OnFootPlayerPose,
    OnFootTarget,
    OnFootVitals,
)
from .world_reader import project_target_to_player_frame, read_on_foot_world_in_packet

_CHAR_MARKER_MAX_DIST_M = 4.5
_CHAR_MARKER_MAX_AZ_DEG = 48.0
_CHAR_MARKER_MAX_PITCH_DEG = 35.0


def _normalize_angle_180(deg: float) -> float:
    return ((float(deg) + 180.0) % 360.0) - 180.0


def _is_valid_single_prompt(
    prompt: OnFootInteractionPrompt,
    targets: tuple[OnFootTarget, ...] | list[OnFootTarget],
    pose: OnFootPlayerPose | None,
) -> bool:
    if not prompt.in_interact_range or prompt.is_empty:
        return False
    obj_low = (prompt.object_name or '').strip().lower()
    if obj_low == 'seat':
        if pose is not None and pose.gaze_pitch_deg is not None and math.isfinite(pose.gaze_pitch_deg):
            if abs(pose.gaze_pitch_deg) > _CHAR_MARKER_MAX_PITCH_DEG:
                return False
        if not any(
            tgt.floor_relation == 'same' and float(tgt.distance_m) <= 2.2
            and abs(_normalize_angle_180(float(tgt.azimuth_deg))) <= 25.0
            for tgt in targets
        ):
            # Keep ambient Seat only if no steep pitch and within plausible range,
            # or allow monitor to reject when tracking a real target.
            pass
    if not prompt.from_character_marker:
        return True
    if pose is not None and pose.gaze_pitch_deg is not None and math.isfinite(pose.gaze_pitch_deg):
        if abs(pose.gaze_pitch_deg) > _CHAR_MARKER_MAX_PITCH_DEG:
            return False
    for tgt in targets:
        if tgt.category not in ('vendor', 'npc'):
            continue
        if tgt.floor_relation != 'same' or float(tgt.distance_m) > _CHAR_MARKER_MAX_DIST_M:
            continue
        if abs(_normalize_angle_180(float(tgt.azimuth_deg))) > _CHAR_MARKER_MAX_AZ_DEG:
            continue
        if not obj_low:
            return True
        t_name = (tgt.name or '').strip().lower()
        t_role = (tgt.role or '').strip().lower()
        if (t_name and (t_name == obj_low or t_name in obj_low or obj_low in t_name)) or (
            t_role and (t_role == obj_low or t_role in obj_low or obj_low in t_role)
        ):
            return True
    return False


def sanitize_character_interaction_prompt(
    prompt: OnFootInteractionPrompt | None,
    targets: tuple[OnFootTarget, ...] | list[OnFootTarget],
    pose: OnFootPlayerPose | None,
) -> OnFootInteractionPrompt | None:
    """Validate cached RTT-atlas CharacterInfoVendor/CharacterInfo [E] prompts against live 3D pose.

    Supports multi-``[E]`` ``candidates``: filters stale RTT-atlas or off-angle prompts
    independently so an earlier stale vendor never hides a live facing vendor.
    """
    if prompt is None:
        return None
    raw_cands = getattr(prompt, 'candidates', ())
    if raw_cands:
        valid = [c for c in raw_cands if _is_valid_single_prompt(c, targets, pose)]
        non_seat = [c for c in valid if (c.object_name or '').strip().lower() != 'seat']
        chosen_list = non_seat if non_seat else valid
        if chosen_list:
            best = chosen_list[0]
            if (
                len(chosen_list) == len(raw_cands)
                and best.object_name == prompt.object_name
                and best.binding_text == prompt.binding_text
                and best.in_interact_range == prompt.in_interact_range
            ):
                return prompt
            prompt_cls = type(prompt)
            try:
                return prompt_cls(
                    object_name=best.object_name,
                    action_text=best.action_text,
                    binding_text=best.binding_text,
                    in_interact_range=best.in_interact_range,
                    vendor_name=best.vendor_name,
                    vendor_class=best.vendor_class,
                    from_character_marker=best.from_character_marker,
                    candidates=tuple(chosen_list),
                )
            except TypeError:
                return best
        if not prompt.from_character_marker and not any(c.from_character_marker for c in raw_cands):
            return prompt
        return OnFootInteractionPrompt(
            vendor_name=prompt.vendor_name,
            vendor_class=prompt.vendor_class,
            from_character_marker=True,
        )

    if not prompt.from_character_marker or not prompt.in_interact_range:
        if (
            prompt.in_interact_range
            and (prompt.object_name or '').strip().lower() == 'seat'
            and pose is not None
            and pose.gaze_pitch_deg is not None
            and math.isfinite(pose.gaze_pitch_deg)
            and abs(pose.gaze_pitch_deg) > _CHAR_MARKER_MAX_PITCH_DEG
        ):
            return OnFootInteractionPrompt(object_name=prompt.object_name, action_text=prompt.action_text)
        return prompt
    if _is_valid_single_prompt(prompt, targets, pose):
        return prompt
    return OnFootInteractionPrompt(
        vendor_name=prompt.vendor_name,
        vendor_class=prompt.vendor_class,
        from_character_marker=True,
    )


def _extract_compass_ship_target(
    humanoid_hud: Any,
) -> tuple[float | None, tuple[float, float] | None, str, str, bool | None, OnFootVitals]:
    """Extract compass heading, own-ship relative azimuth/distance, and suit metadata from UIRootHub."""
    heading_deg: float | None = None
    ship_target: tuple[float, float] | None = None
    body_name = ''
    system_name = ''
    non_combat: bool | None = None
    suit_name = ''
    suit_type = ''
    suit_grade: int | None = None
    loadout_name = ''
    temp_k: float | None = None
    tool_prog: float | None = None
    tool_txt = ''

    if humanoid_hud is not None:
        raw_h = getattr(humanoid_hud, 'heading_deg', None)
        if isinstance(raw_h, (int, float)) and math.isfinite(raw_h):
            heading_deg = float(raw_h) % 360.0
        raw_sdist = getattr(humanoid_hud, 'ship_distance_m', None)
        raw_shdg = getattr(humanoid_hud, 'ship_heading_deg', None)
        if (
            isinstance(raw_sdist, (int, float))
            and math.isfinite(raw_sdist)
            and raw_sdist > 0.0
            and isinstance(raw_shdg, (int, float))
            and math.isfinite(raw_shdg)
            and heading_deg is not None
        ):
            rel_az = _normalize_angle_180(float(raw_shdg) - heading_deg)
            ship_target = (float(raw_sdist), rel_az)
        body_name = str(getattr(humanoid_hud, 'current_body_name', '') or '')
        system_name = str(getattr(humanoid_hud, 'current_system_name', '') or '')
        non_combat = getattr(humanoid_hud, 'is_non_combat_environment', None)
        suit_name = str(getattr(humanoid_hud, 'suit_name', '') or '')
        suit_type = str(getattr(humanoid_hud, 'suit_type', '') or '')
        sg = getattr(humanoid_hud, 'suit_grade', None)
        suit_grade = int(sg) if isinstance(sg, int) else None
        loadout_name = str(getattr(humanoid_hud, 'loadout_name', '') or '')
        tk = getattr(humanoid_hud, 'temperature_k', None)
        if isinstance(tk, (int, float)) and math.isfinite(tk) and 0.0 < tk < 5000.0:
            temp_k = float(tk)
        tp = getattr(humanoid_hud, 'tool_progress', None)
        if isinstance(tp, (int, float)) and math.isfinite(tp) and 0.0 <= tp <= 1.0:
            tool_prog = float(tp)
        tool_txt = str(getattr(humanoid_hud, 'tool_progress_text', '') or '')

    vitals = OnFootVitals(
        temperature_k=temp_k,
        suit_name=suit_name,
        suit_type=suit_type,
        suit_grade=suit_grade,
        loadout_name=loadout_name,
        tool_progress=tool_prog,
        tool_progress_text=tool_txt,
    )
    return heading_deg, ship_target, body_name, system_name, non_combat, vitals


class HumanoidStateHub:
    """Single read-only coordinator for Odyssey on-foot 3D world pose, targets, and vitals.

    Mirrors ``ShipStateHub``: fail-closed on unverified builds, auto-invalidates on process
    identity change, and stays dormant when ``Flags2 & OnFoot`` is unset.
    """

    def __init__(self) -> None:
        self._identity: tuple[int | None, str | None, str, int] | None = None
        self._tid_xform: int | None = None
        self._tid_eye: int | None = None
        self._latest: HumanoidStateSnapshot | None = None
        self._navmesh_reader = DetourNavMeshReader()
        self._physics_grid_reader = PhysicsNavGridReader()
        self._fast_pose_reader = FastPoseReader()
        self._concourse_turbolift_seen_mono: float = 0.0
        self._booth_index_by_addr: dict[int, int] = {}
        self._last_zone: str = ''
        self._last_status_mgr_addr: int = 0
        self._last_status_mgr_slab_base: int = 0

    def invalidate(self) -> None:
        self._identity = None
        self._tid_xform = None
        self._tid_eye = None
        self._latest = None
        self._navmesh_reader.invalidate()
        self._physics_grid_reader.invalidate()
        self._fast_pose_reader.invalidate()
        self._concourse_turbolift_seen_mono = 0.0
        self._booth_index_by_addr.clear()
        self._last_zone = ''
        self._last_status_mgr_addr = 0
        self._last_status_mgr_slab_base = 0

    def invalidate_physics_grid(self) -> None:
        self._physics_grid_reader.invalidate()

    def latest_snapshot(self) -> HumanoidStateSnapshot | None:
        return self._latest

    def cached_navmesh(self) -> NavMeshGraph | None:
        return self._navmesh_reader.cached_graph()

    def cached_physics_grid(self) -> PhysicsNavGrid | None:
        return self._physics_grid_reader.cached_grid()

    def has_pending_physics_grid(self) -> bool:
        return self._physics_grid_reader.has_pending_job()

    def read_navmesh(
        self,
        session: Any,
        game: dict[str, Any],
        *,
        player_pos: tuple[float, float, float] | None = None,
    ) -> NavMeshGraph | None:
        """Read or reuse the cached live Detour v7 NavMesh graph for the current zone."""
        return self._navmesh_reader.read_navmesh(session, game, player_pos=player_pos)

    def read_physics_grid(
        self,
        session: Any,
        game: dict[str, Any],
        *,
        origin_world: tuple[float, float, float],
        right_world: tuple[float, float, float],
        up_world: tuple[float, float, float],
        forward_world: tuple[float, float, float],
        zone: str = '',
        anchor_points_world: tuple[tuple[float, float, float], ...] = (),
        cell_m: float = DEFAULT_PHYSICS_CELL_M,
    ) -> PhysicsNavGrid | None:
        """Read or reuse the cached live fPhysics 2.5D walkable heightfield for non-NavMesh zones."""
        return self._physics_grid_reader.read_physics_grid(
            session,
            game,
            origin_world=origin_world,
            right_world=right_world,
            up_world=up_world,
            forward_world=forward_world,
            zone=zone,
            anchor_points_world=anchor_points_world,
            cell_m=cell_m,
        )

    def _ensure_identity(self, session: Any, game: dict[str, Any] | None) -> tuple[bool, str | None, int | None]:
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return False, None, None
        s_bid = getattr(session, 'build_id', None)
        g_bid = game.get('build_id') if isinstance(game, dict) else None
        if isinstance(s_bid, str) and s_bid and isinstance(g_bid, str) and g_bid and s_bid != g_bid:
            self.invalidate()
            return False, None, None
        bid = s_bid or g_bid
        if not isinstance(bid, str) or resolve_humanoid_recipe(bid) is None:
            self.invalidate()
            return False, None, None
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            self.invalidate()
            return False, None, None
        s_game = getattr(session, 'game', None)
        pid_raw = (game.get('pid') if isinstance(game, dict) else None) or (s_game.get('pid') if isinstance(s_game, dict) else None)
        pid = int(pid_raw) if isinstance(pid_raw, int) else None
        creation_raw = (game.get('creation') if isinstance(game, dict) else None) or (s_game.get('creation') if isinstance(s_game, dict) else None)
        creation = str(creation_raw) if creation_raw is not None else None
        cur_id = (pid, creation, bid, mb)
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id
        return True, bid, mb

    def read_snapshot(
        self,
        session: Any,
        game: dict[str, Any],
        *,
        status_hint: LiveStatusSnapshot | None = None,
        humanoid_hud: Any = None,
        dialogue_subtitle: str = '',
        interaction_prompt: OnFootInteractionPrompt | None = None,
        ship_world_pos: tuple[float, float, float] | None = None,
        tracked_entity_addr: int = 0,
        now_mono: float | None = None,
    ) -> HumanoidStateSnapshot | None:
        """Read a fresh on-foot 3D world snapshot inside a bounded fast packet."""
        ok, bid, mb = self._ensure_identity(session, game)
        if not ok or bid is None or mb is None:
            return None
        recipe = resolve_humanoid_recipe(bid)
        if recipe is None:
            return None

        if status_hint is not None and getattr(status_hint, 'status_mgr_addr', 0):
            self._last_status_mgr_addr = int(status_hint.status_mgr_addr)
            self._last_status_mgr_slab_base = int(getattr(status_hint, 'status_mgr_slab_base', 0) or 0)
        flags2 = int(status_hint.flags2) if status_hint is not None else 0
        on_foot = bool(flags2 & FLAGS2_ON_FOOT) if status_hint is not None else True
        zone = detect_on_foot_zone(flags2) if status_hint is not None else 'on_foot'
        if status_hint is not None and not on_foot:
            self._fast_pose_reader.invalidate()
            self._concourse_turbolift_seen_mono = 0.0
            self._booth_index_by_addr.clear()
            self._last_zone = 'not_on_foot'
            snap = HumanoidStateSnapshot(
                captured_mono=now_mono if now_mono is not None else time.monotonic(),
                on_foot=False,
                flags2=flags2,
                zone='not_on_foot',
            )
            self._latest = snap
            return snap

        if self._last_zone and zone != self._last_zone:
            self._concourse_turbolift_seen_mono = 0.0
            self._booth_index_by_addr.clear()
        self._last_zone = zone

        if getattr(session, 'packet_id', None) is not None:
            return None
        if not callable(getattr(session, 'module_read', None)):
            return None

        heading_deg, compass_ship, body_name, system_name, non_combat, base_vitals = _extract_compass_ship_target(
            humanoid_hud,
        )
        temp_k = base_vitals.temperature_k
        if temp_k is None and status_hint is not None and getattr(status_hint, 'temperature', None) is not None:
            temp_k = status_hint.temperature
        vitals = OnFootVitals(
            health=status_hint.health if status_hint is not None else None,
            oxygen=status_hint.oxygen if status_hint is not None else None,
            temperature_k=temp_k,
            gravity_g=getattr(status_hint, 'gravity', None) if status_hint is not None else None,
            suit_name=base_vitals.suit_name,
            suit_type=base_vitals.suit_type,
            suit_grade=base_vitals.suit_grade,
            loadout_name=base_vitals.loadout_name,
            low_oxygen=bool(flags2 & FLAGS2_LOW_OXYGEN),
            low_health=bool(flags2 & FLAGS2_LOW_HEALTH),
            breathable_atmosphere=bool(flags2 & FLAGS2_BREATHABLE_ATMOSPHERE),
            tool_progress=base_vitals.tool_progress,
            tool_progress_text=base_vitals.tool_progress_text,
        )

        t0 = time.monotonic()
        now_val = now_mono if now_mono is not None else t0
        suppress_tl_btn = bool(
            zone == 'concourse'
            and self._concourse_turbolift_seen_mono > 0.0
            and (now_val - self._concourse_turbolift_seen_mono) <= 3.0
        )
        packet_open = False
        try:
            session.begin(3500, 1800, fast=True)
            packet_open = True
            tid = self._tid_xform
            if tid is None or not (1 <= tid <= 65535):
                tid_raw = session.module_read(recipe.xform_type_id_rva, 4)
                if len(tid_raw) < 4:
                    return None
                tid = struct.unpack('<I', tid_raw)[0]
                if not (1 <= tid <= 65535):
                    return None
                self._tid_xform = tid
            if self._tid_eye is None and recipe.eye_ecs_type_id_rva > 0:
                eraw = session.module_read(recipe.eye_ecs_type_id_rva, 4)
                if len(eraw) >= 4:
                    etid = struct.unpack('<I', eraw)[0]
                    if 1 <= etid <= 65535:
                        self._tid_eye = etid

            world_meta: dict[str, Any] = {}
            player_ent, pose, targets = read_on_foot_world_in_packet(
                session,
                mb,
                recipe,
                tid_xform=tid,
                tid_eye=self._tid_eye,
                zone=zone,
                heading_deg=heading_deg,
                ship_world_pos=ship_world_pos,
                compass_ship_target=compass_ship,
                tracked_entity_addr=tracked_entity_addr,
                suppress_turbolift_button_fallback=suppress_tl_btn,
                booth_index_by_addr=self._booth_index_by_addr,
                out_meta=world_meta,
            )
            end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
            end_res = end_fn() if callable(end_fn) else None
            packet_open = False
            if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                return None

            if any(t.kind == 'concourse_turbolift' for t in targets):
                self._concourse_turbolift_seen_mono = now_val
            if player_ent:
                self._fast_pose_reader.seed_from_world_read(
                    build_id=bid,
                    module_base=mb,
                    player_ent=player_ent,
                    tid_xform=tid,
                    tid_eye=self._tid_eye,
                    player_xform_ptr=int(world_meta.get('player_xform_ptr', 0) or 0),
                    player_xform_slot=int(world_meta.get('player_xform_slot', 0) or 0),
                    player_eye_ptr=int(world_meta.get('player_eye_ptr', 0) or 0),
                    player_eye_slot=int(world_meta.get('player_eye_slot', 0) or 0),
                    player_eye_owner=int(world_meta.get('player_eye_owner', 0) or 0),
                    player_eye_span=int(world_meta.get('player_eye_span', 0) or 0),
                )

            elapsed_ms = (time.monotonic() - t0) * 1000.0
            validated_prompt = sanitize_character_interaction_prompt(interaction_prompt, targets, pose)
            snap = HumanoidStateSnapshot(
                captured_mono=now_val,
                on_foot=on_foot,
                flags2=flags2,
                zone=zone,
                player_entity_addr=player_ent,
                pose=pose,
                vitals=vitals,
                targets=targets,
                interaction_prompt=validated_prompt,
                dialogue_subtitle=dialogue_subtitle,
                current_body_name=body_name,
                current_system_name=system_name,
                is_non_combat_environment=non_combat,
                own_ship_hull_pos=world_meta.get('own_ship_hull_pos'),
                own_ship_ring_fwd=world_meta.get('own_ship_ring_fwd'),
                dynamic_obstacles=world_meta.get('dynamic_obstacles', ()),
                read_duration_ms=round(elapsed_ms, 2),
            )
            self._latest = snap
            return snap
        except (PacketAnchorChanged, NativeReadError, ValueError, KeyError, struct.error):
            return None
        finally:
            if packet_open and getattr(session, 'packet_id', None) is not None:
                discard = getattr(session, 'discard', None)
                if callable(discard):
                    try:
                        discard()
                    except Exception:
                        pass

    def read_fast_pose(
        self,
        session: Any,
        game: dict[str, Any],
        *,
        status_hint: LiveStatusSnapshot | None = None,
        humanoid_hud: Any = None,
        dialogue_subtitle: str = '',
        interaction_prompt: OnFootInteractionPrompt | None = None,
        tracked_entity_addr: int = 0,
        now_mono: float | None = None,
    ) -> HumanoidStateSnapshot | None:
        """Read 50 Hz fast pose (<= 4 batched RPMs) and reproject targets from latest world scan."""
        base_snap = self._latest
        if base_snap is None or not base_snap.on_foot or not base_snap.player_entity_addr:
            return None
        ok, bid, mb = self._ensure_identity(session, game)
        if not ok or bid is None or mb is None:
            return None
        recipe = resolve_humanoid_recipe(bid)
        if recipe is None or recipe.xform_dyn_layout is None:
            return None
        if getattr(session, 'packet_id', None) is not None:
            return None

        if status_hint is not None and getattr(status_hint, 'status_mgr_addr', 0):
            self._last_status_mgr_addr = int(status_hint.status_mgr_addr)
            self._last_status_mgr_slab_base = int(getattr(status_hint, 'status_mgr_slab_base', 0) or 0)
        heading_deg = None
        if humanoid_hud is not None:
            raw_h = getattr(humanoid_hud, 'heading_deg', None)
            if isinstance(raw_h, (int, float)) and math.isfinite(raw_h):
                heading_deg = float(raw_h) % 360.0
        elif base_snap.pose is not None:
            heading_deg = base_snap.pose.heading_deg

        packet_open = False
        try:
            session.begin(1200, 600, fast=True)
            packet_open = True
            fres = self._fast_pose_reader.read_fast_pose(
                session,
                mb,
                recipe,
                build_id=bid,
                player_ent=base_snap.player_entity_addr,
                tracked_entity_addr=tracked_entity_addr,
                status_mgr_addr=self._last_status_mgr_addr,
                status_mgr_slab_base=self._last_status_mgr_slab_base,
                heading_deg=heading_deg,
            )
            end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
            end_res = end_fn() if callable(end_fn) else None
            packet_open = False
            if fres is None or (isinstance(end_res, dict) and end_res.get('validated', True) is not True):
                return None

            flags2 = fres.flags2 if fres.flags2 is not None else (
                int(status_hint.flags2) if status_hint is not None else base_snap.flags2
            )
            on_foot = bool(flags2 & FLAGS2_ON_FOOT)
            zone = detect_on_foot_zone(flags2)
            if not on_foot or zone != base_snap.zone:
                return None

            pose = fres.pose
            reprojected: list[OnFootTarget] = []
            for tgt in base_snap.targets:
                wpos = tgt.world_pos
                if (
                    tracked_entity_addr
                    and tgt.entity_addr == tracked_entity_addr
                    and fres.tracked_world_pos is not None
                ):
                    wpos = fres.tracked_world_pos
                if wpos is not None and tgt.has_exact_3d:
                    lxyz, dist, az, el = project_target_to_player_frame(
                        wpos, pose.world_pos, pose.right, pose.up, pose.forward,
                    )
                    if tgt.category == 'ship' and (zone == 'hangar' or abs(lxyz[1]) <= 25.0):
                        dist = math.hypot(lxyz[0], lxyz[2])
                        lxyz = (lxyz[0], 0.0, lxyz[2])
                        fdelta = 0.0
                        el = 0.0
                    else:
                        fdelta = lxyz[1]
                    reprojected.append(OnFootTarget(
                        target_id=tgt.target_id,
                        category=tgt.category,
                        kind=tgt.kind,
                        name=tgt.name,
                        role=tgt.role,
                        world_pos=wpos,
                        local_xyz=lxyz,
                        distance_m=dist,
                        azimuth_deg=az,
                        elevation_deg=el,
                        floor_delta_m=fdelta,
                        vendor_type=tgt.vendor_type,
                        entity_addr=tgt.entity_addr,
                        has_exact_3d=True,
                    ))
                else:
                    reprojected.append(tgt)
            reprojected.sort(key=lambda t: (t.distance_m, t.name))
            targets_out = tuple(reprojected)
            validated_prompt = sanitize_character_interaction_prompt(interaction_prompt, targets_out, pose)
            snap = HumanoidStateSnapshot(
                captured_mono=now_mono if now_mono is not None else time.monotonic(),
                on_foot=on_foot,
                flags2=flags2,
                zone=zone,
                player_entity_addr=base_snap.player_entity_addr,
                pose=pose,
                vitals=base_snap.vitals,
                targets=targets_out,
                interaction_prompt=validated_prompt,
                dialogue_subtitle=dialogue_subtitle or base_snap.dialogue_subtitle,
                current_body_name=base_snap.current_body_name,
                current_system_name=base_snap.current_system_name,
                is_non_combat_environment=base_snap.is_non_combat_environment,
                own_ship_hull_pos=base_snap.own_ship_hull_pos,
                own_ship_ring_fwd=base_snap.own_ship_ring_fwd,
                dynamic_obstacles=base_snap.dynamic_obstacles,
                read_duration_ms=fres.read_duration_ms,
            )
            self._latest = snap
            return snap
        except (PacketAnchorChanged, NativeReadError, ValueError, KeyError, struct.error):
            return None
        finally:
            if packet_open and getattr(session, 'packet_id', None) is not None:
                discard = getattr(session, 'discard', None)
                if callable(discard):
                    try:
                        discard()
                    except Exception:
                        pass
