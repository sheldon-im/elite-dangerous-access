"""Pure read-only ReadProcessMemory bridge for Elite Dangerous 3D Holographic Radar.

Reads the live-verified ``RadarRenderSystem`` singleton (vtable ``0x54f5c50`` on build
``ed5a8f8c...``):

Pointer chain (live-verified on ``EliteDangerous64.exe`` Odyssey 4.4.2.1):
- ``RadarRenderSystem* sys`` (unique heap singleton matching vtable ``0x54f5c50``)
- ``view_count = *(u64*)(sys + 0x80)``, ``views_arr = *(u64*)(sys + 0x88)``
- ``view = *(u64*)(views_arr + i*8)``
- ``pair_count = *(u64*)(view + 0x48)``, ``pairs_arr = *(u64*)(view + 0x50)``
- ``radar_obj = *(u64*)(pairs_arr + j*16)``, ``radar_inst = *(u64*)(pairs_arr + j*16 + 8)``
- ``visible = *(u8*)(radar_inst + off)`` (``+0x2d0`` on 4.4.2.1, ``+0x2f0`` on 4.5.0.2 via ``RADAR_VISIBLE_OFFSET_BY_BUILD``)

Verified Cobra vector buckets on ``radar_inst`` (24-byte header ``[cap, count, data_ptr]``):
- ``+0x30`` (stride 28, 7 floats ``[r,g,b,a,x,y,z]``): solid cubes (NPC ships stowed, wakes, canisters)
- ``+0x48`` (stride 28, 7 floats): hollow cubes (human CMDR ships stowed)
- ``+0x60`` (stride 28, 7 floats): solid pyramids (NPC ships hardpoints deployed)
- ``+0x78`` (stride 28, 7 floats): hollow pyramids (human CMDR ships hardpoints deployed)
- ``+0x90`` (stride 28, 7 floats): selected/targeted cube
- ``+0xa8`` (stride 28, 7 floats): selected/targeted pyramid
- ``+0xc0`` (stride 32, 8 floats ``[r,g,b,a,x,y,z,radius]``): small icosahedron spheres
- ``+0x1e0`` (stride 32, 8 floats ``[r,g,b,a,x,y,z,radius]``): celestial body spheres (stars/planets, shader 9)
- ``+0x1f8`` (stride 32, 8 floats ``[r,g,b,a,x,y,z,radius]``): hot/hazard celestial spheres (exclusion-zone stars, shader 10)

Verified ship-local radar coordinate axes:
- ``+X`` = Right (``-X`` = Left)
- ``+Y`` = Up (``-Y`` = Down)
- ``+Z`` = Forward (``-Z`` = Rear)
- Outer radar disc rim has horizontal/3D radius ``1.0``.

Zero writes, zero injection, zero OCR; fail-closed on unknown builds or transient pointer races.
"""
from __future__ import annotations

import math
import struct
import time
from collections.abc import Mapping
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import number
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.ship_state.bridges.radar_fusion import (
    blip_sort_distance,
    classify_blip_affiliation,
    classify_radar_clock,
    classify_radar_elevation,
    enrich_radar_snapshot_with_sensors,
    maybe_enrich_with_sensors as _maybe_enrich_with_sensors,
)
from native.hubs.ship_state.bridges.radar_models import (
    BLIP_BUCKETS,
    RADAR_INST_READ_SIZE,
    RADAR_TARGET_BRACKET_OFFSET,
    RADAR_TARGET_BRACKET_STRIDE,
    RADAR_VIEWS_OFFSET,
    RADAR_VISIBLE_OFFSET,
    RADAR_VISIBLE_OFFSET_BY_BUILD,
    SPHERE_BUCKETS,
    VIEW_PAIRS_OFFSET,
    RadarBlip,
    RadarBridgeCache,
    RadarSnapshot,
    RadarSphere,
    _MAX_BLIPS_PER_BUCKET,
    _MAX_COORD_ABS,
    _MAX_PAIRS,
    _MAX_RADAR_INST_READS,
    _MAX_SPHERES_PER_BUCKET,
    _MAX_SPHERE_COORD_ABS,
    _MAX_SPHERE_RADIUS,
    _MAX_VIEWS,
    _PACKET_MAX_COMMANDS,
    _finite_coords,
    _finite_rgba,
    _is_plausible_user_ptr,
    _raw_bucket_counts,
    compute_star_escape_vector,
    radar_local_to_compass_vector,
    radar_visible_offset,
)
from native.core.profile_resolvers import resolve_singleton_vtables
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.hubs.ship_state.bridges.sensor_transforms import _read_batch_chunked


def _session_identity_matches(session: Any, game: dict[str, Any]) -> tuple[bool, str | None, int | None, str | None]:
    if session is None or not isinstance(game, dict):
        return False, None, None, None
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return False, None, None, None
    if getattr(session, 'packet_id', None) is not None:
        return False, None, None, None
    pid_raw = game.get('pid')
    try:
        pid = number(pid_raw) if pid_raw is not None else None
    except ValueError:
        return False, None, None, None
    creation_raw = game.get('creation')
    if creation_raw is None:
        creation_raw = game.get('creation_filetime')
    creation = str(creation_raw) if creation_raw is not None else None

    s_game = getattr(session, 'game', None)
    if s_game is not None:
        if not isinstance(s_game, dict):
            return False, None, None, None
        s_pid_raw = s_game.get('pid')
        try:
            s_pid = number(s_pid_raw) if s_pid_raw is not None else None
        except ValueError:
            return False, None, None, None
        s_creation_raw = s_game.get('creation')
        if s_creation_raw is None:
            s_creation_raw = s_game.get('creation_filetime')
        s_creation = str(s_creation_raw) if s_creation_raw is not None else None
        if pid is None or creation is None or s_pid != pid or s_creation != creation:
            return False, None, None, None

    s_build = getattr(session, 'build_id', None)
    g_build = game.get('build_id')
    if g_build is not None and s_build is not None and g_build != s_build:
        return False, None, None, None
    build_id = s_build if isinstance(s_build, str) and s_build else (g_build if isinstance(g_build, str) and g_build else None)
    if not build_id:
        return False, None, None, None
    return True, build_id, pid, creation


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


def _parse_radar_inst(
    session,
    radar_inst: int,
    raw: bytes,
    *,
    radar_sys_addr: int,
    radar_obj_addr: int = 0,
    view_count: int = 0,
    pair_count: int = 0,
    allow_batch: bool = True,
    visible_offset: int = RADAR_VISIBLE_OFFSET,
) -> RadarSnapshot:
    raw_visible_byte = int(raw[visible_offset]) if 0 <= visible_offset < len(raw) else 0
    raw_blip_count, raw_sphere_count, raw_bracket_count = _raw_bucket_counts(raw)
    visible = bool(raw_visible_byte)
    if not visible:
        return RadarSnapshot(
            visible=False,
            radar_sys_addr=radar_sys_addr,
            radar_inst_addr=radar_inst,
            radar_obj_addr=radar_obj_addr,
            view_count=view_count,
            pair_count=pair_count,
            raw_visible_byte=raw_visible_byte,
            raw_blip_count=raw_blip_count,
            raw_sphere_count=raw_sphere_count,
            raw_bracket_count=raw_bracket_count,
        )

    spheres: list[RadarSphere] = []
    small_spheres: list[RadarSphere] = []
    blips: list[RadarBlip] = []
    targeted_pos: tuple[float, float, float] | None = None

    sphere_specs: list[tuple[int, str, bool, int, int, tuple[int, int, int, int, int]]] = []
    for off, stride, kind, is_hazard in SPHERE_BUCKETS:
        _cap, cnt, dptr = struct.unpack_from('<QQQ', raw, off)
        if cnt == 0 or cnt > _MAX_SPHERES_PER_BUCKET or not _is_plausible_user_ptr(dptr):
            continue
        n_bytes = int(cnt) * stride
        sphere_specs.append((int(cnt), kind, is_hazard, stride, len(sphere_specs), (dptr, n_bytes, radar_inst + off + 16, dptr, n_bytes)))

    blip_specs: list[tuple[int, int, str, bool, bool, bool, tuple[int, int, int, int, int]]] = []
    for off, stride, shape, hollow, hardpoints, targeted in BLIP_BUCKETS:
        _cap, cnt, dptr = struct.unpack_from('<QQQ', raw, off)
        if cnt == 0 or cnt > _MAX_BLIPS_PER_BUCKET or not _is_plausible_user_ptr(dptr):
            continue
        n_bytes = int(cnt) * stride
        blip_specs.append((int(cnt), stride, shape, hollow, hardpoints, targeted, (dptr, n_bytes, radar_inst + off + 16, dptr, n_bytes)))

    bracket_req: tuple[int, int, int, int, int] | None = None
    _tcap, tcnt, tdptr = struct.unpack_from('<QQQ', raw, RADAR_TARGET_BRACKET_OFFSET)
    if 0 < tcnt <= 4 and _is_plausible_user_ptr(tdptr):
        t_bytes = int(tcnt) * RADAR_TARGET_BRACKET_STRIDE
        bracket_req = (tdptr, t_bytes, radar_inst + RADAR_TARGET_BRACKET_OFFSET + 16, tdptr, t_bytes)

    all_reqs: list[tuple[int, int, int, int, int]] = [item[5] for item in sphere_specs]
    all_reqs.extend(item[6] for item in blip_specs)
    if bracket_req is not None:
        all_reqs.append(bracket_req)

    all_blobs = (
        (_read_batch_chunked(session, all_reqs) if allow_batch else [session.read(*req) for req in all_reqs])
        if all_reqs
        else []
    )
    n_sp = len(sphere_specs)
    n_bl = len(blip_specs)
    sphere_blobs = all_blobs[:n_sp]
    blip_blobs = all_blobs[n_sp:n_sp + n_bl]
    bracket_blob = all_blobs[n_sp + n_bl] if bracket_req is not None else b''

    for (cnt, kind, is_hazard, stride, _idx, req), bdata in zip(sphere_specs, sphere_blobs):
        if len(bdata) < req[1]:
            continue
        for k in range(cnt):
            r, g, b, a, x, y, z, radius = struct.unpack_from('<8f', bdata, k * stride)
            if not (_finite_rgba(r, g, b, a) and _finite_coords(x, y, z, max_abs=_MAX_SPHERE_COORD_ABS)):
                continue
            if not (math.isfinite(radius) and 0.0 <= radius <= _MAX_SPHERE_RADIUS):
                continue
            dist = math.sqrt(x * x + y * y + z * z)
            esc_vec, esc_code, behind_safe = compute_star_escape_vector(x, y, z)
            entry = RadarSphere(
                kind=kind,
                is_hazard=is_hazard,
                x=float(x),
                y=float(y),
                z=float(z),
                radius=float(radius),
                rgba=(float(r), float(g), float(b), float(a)),
                distance_norm=dist,
                clock=classify_radar_clock(x, z),
                elevation=classify_radar_elevation(x, y, z),
                escape_local_ruf=esc_vec,
                escape_direction_code=esc_code,
                behind_safe=behind_safe,
            )
            if kind == 'small_sphere':
                small_spheres.append(entry)
            else:
                spheres.append(entry)

    for (cnt, stride, shape, hollow, hardpoints, targeted, req), bdata in zip(blip_specs, blip_blobs):
        if len(bdata) < req[1]:
            continue
        for k in range(cnt):
            r, g, b, a, x, y, z = struct.unpack_from('<7f', bdata, k * stride)
            if not (_finite_rgba(r, g, b, a) and _finite_coords(x, y, z)):
                continue
            dist = math.sqrt(x * x + y * y + z * z)
            affil = classify_blip_affiliation(r, g, b, a, hardpoints=hardpoints)
            blips.append(RadarBlip(
                shape=shape,
                hollow=hollow,
                hardpoints=hardpoints,
                targeted=targeted,
                affiliation=affil,
                x=float(x),
                y=float(y),
                z=float(z),
                rgba=(float(r), float(g), float(b), float(a)),
                distance_norm=dist,
                clock=classify_radar_clock(x, z),
                elevation=classify_radar_elevation(x, y, z),
            ))

    if bracket_req is not None and len(bracket_blob) >= RADAR_TARGET_BRACKET_STRIDE:
        tr, tg, tb, ta, tx, ty, tz, _tscale = struct.unpack_from('<8f', bracket_blob, 0)
        if _finite_rgba(tr, tg, tb, ta) and _finite_coords(tx, ty, tz):
            targeted_pos = (float(tx), float(ty), float(tz))

    if targeted_pos is not None and blips and not any(b.targeted for b in blips):
        tx, ty, tz = targeted_pos
        best_i = -1
        best_d = 0.08
        for i, b in enumerate(blips):
            d = math.sqrt((b.x - tx) ** 2 + (b.y - ty) ** 2 + (b.z - tz) ** 2)
            if d < best_d:
                best_d = d
                best_i = i
        if best_i >= 0:
            b = blips[best_i]
            blips[best_i] = RadarBlip(
                shape=b.shape,
                hollow=b.hollow,
                hardpoints=b.hardpoints,
                targeted=True,
                affiliation=b.affiliation,
                x=b.x,
                y=b.y,
                z=b.z,
                rgba=b.rgba,
                distance_norm=b.distance_norm,
                clock=b.clock,
                elevation=b.elevation,
            )
    elif targeted_pos is None:
        for b in blips:
            if b.targeted:
                targeted_pos = (b.x, b.y, b.z)
                break

    spheres.sort(key=lambda s: (0 if s.is_hazard else 1, s.distance_norm))
    blips.sort(key=lambda b: (0 if b.targeted else 1, b.distance_norm))
    return RadarSnapshot(
        visible=True,
        spheres=tuple(spheres),
        small_spheres=tuple(small_spheres),
        blips=tuple(blips),
        targeted_position=targeted_pos,
        radar_sys_addr=radar_sys_addr,
        radar_inst_addr=radar_inst,
        radar_obj_addr=radar_obj_addr,
        view_count=view_count,
        pair_count=pair_count,
        raw_visible_byte=raw_visible_byte,
        raw_blip_count=raw_blip_count,
        raw_sphere_count=raw_sphere_count,
        raw_bracket_count=raw_bracket_count,
    )


def _read_radar_system(
    session,
    sys_addr: int,
    radar_vt: int,
    *,
    cache: RadarBridgeCache | None = None,
    allow_batch_scan: bool = True,
    visible_offset: int = RADAR_VISIBLE_OFFSET,
) -> RadarSnapshot | None:
    fields = session.object_fields(sys_addr, radar_vt, ((RADAR_VIEWS_OFFSET, 16),))
    view_count, views_arr = struct.unpack('<QQ', fields[(RADAR_VIEWS_OFFSET, 16)])
    if view_count == 0 or not _is_plausible_user_ptr(views_arr):
        return RadarSnapshot(visible=False, radar_sys_addr=sys_addr, view_count=int(view_count))

    fallback: RadarSnapshot | None = None
    last_pair_count = 0
    inst_reads = 0
    n_views = min(int(view_count), _MAX_VIEWS)
    view_bytes = n_views * 8
    vptrs_raw = session.read(views_arr, view_bytes, sys_addr + RADAR_VIEWS_OFFSET + 8, views_arr, view_bytes)
    if len(vptrs_raw) < view_bytes:
        return None

    # Fast-path hint: validate cached (last_view_idx, last_pair_idx, last_rinst_addr) directly first.
    if cache is not None:
        hv = getattr(cache, 'last_view_idx', None)
        hp = getattr(cache, 'last_pair_idx', None)
        hr = getattr(cache, 'last_rinst_addr', None)
        if (
            isinstance(hv, int)
            and isinstance(hp, int)
            and 0 <= hv < n_views
            and 0 <= hp < _MAX_PAIRS
            and _is_plausible_user_ptr(hr)
        ):
            if getattr(session, 'supports_chase', False) is True and callable(getattr(session, 'chase', None)):
                try:
                    ch = session.chase(
                        start_kind='heap',
                        start_addr=views_arr,
                        owner_slot=sys_addr + RADAR_VIEWS_OFFSET + 8,
                        expected_owner=views_arr,
                        span=view_bytes,
                        max_hops=4,
                        soft=True,
                        steps=[
                            {'next_off': hv * 8, 'span': (hv + 1) * 8, 'captures': []},
                            {'next_off': VIEW_PAIRS_OFFSET + 8, 'span': VIEW_PAIRS_OFFSET + 16, 'captures': [(VIEW_PAIRS_OFFSET, 8)]},
                            {'next_off': hp * 16 + 8, 'span': (hp + 1) * 16, 'captures': [(hp * 16, 8)]},
                            {'next_off': 0xFFFFFFFF, 'span': RADAR_INST_READ_SIZE, 'captures': [(0, RADAR_INST_READ_SIZE)]},
                        ],
                    )
                except PacketAnchorChanged:
                    raise
                except (NativeReadError, ValueError, KeyError, IndexError, struct.error):
                    ch = None
                if (
                    isinstance(ch, dict)
                    and ch.get('stop_reason') == 'completed'
                    and len(ch.get('hops', ())) == 4
                ):
                    hops = ch['hops']
                    pair_count = struct.unpack('<Q', hops[1]['captures'][0])[0]
                    robj = struct.unpack('<Q', hops[2]['captures'][0])[0]
                    rinst = hops[3]['addr']
                    raw = hops[3]['captures'][0]
                    if (
                        hp < min(int(pair_count), _MAX_PAIRS)
                        and rinst == hr
                        and _is_plausible_user_ptr(rinst)
                        and len(raw) >= RADAR_INST_READ_SIZE
                    ):
                        inst_reads += 1
                        snap = _parse_radar_inst(
                            session,
                            rinst,
                            raw,
                            radar_sys_addr=sys_addr,
                            radar_obj_addr=robj if _is_plausible_user_ptr(robj) else 0,
                            view_count=int(view_count),
                            pair_count=int(pair_count),
                            allow_batch=allow_batch_scan,
                            visible_offset=visible_offset,
                        )
                        if snap.visible:
                            return snap
                        fallback = snap
            else:
                vptr = struct.unpack_from('<Q', vptrs_raw, hv * 8)[0]
                if _is_plausible_user_ptr(vptr):
                    vhdr = session.read(vptr + VIEW_PAIRS_OFFSET, 16, views_arr + hv * 8, vptr, VIEW_PAIRS_OFFSET + 16)
                    if len(vhdr) >= 16:
                        pair_count, pairs_arr = struct.unpack('<QQ', vhdr)
                        n_pairs = min(int(pair_count), _MAX_PAIRS)
                        if hp < n_pairs and _is_plausible_user_ptr(pairs_arr):
                            pair_raw = session.read(
                                pairs_arr + hp * 16,
                                16,
                                vptr + VIEW_PAIRS_OFFSET + 8,
                                pairs_arr,
                                (hp + 1) * 16,
                            )
                            if len(pair_raw) >= 16:
                                robj, rinst = struct.unpack('<QQ', pair_raw)
                                if rinst == hr and _is_plausible_user_ptr(rinst):
                                    inst_reads += 1
                                    raw = session.read(
                                        rinst,
                                        RADAR_INST_READ_SIZE,
                                        pairs_arr + hp * 16 + 8,
                                        rinst,
                                        RADAR_INST_READ_SIZE,
                                    )
                                    if len(raw) >= RADAR_INST_READ_SIZE:
                                        snap = _parse_radar_inst(
                                            session,
                                            rinst,
                                            raw,
                                            radar_sys_addr=sys_addr,
                                            radar_obj_addr=robj if _is_plausible_user_ptr(robj) else 0,
                                            view_count=int(view_count),
                                            pair_count=int(pair_count),
                                            allow_batch=allow_batch_scan,
                                            visible_offset=visible_offset,
                                        )
                                        if snap.visible:
                                            return snap
                                        fallback = snap
        cache.last_view_idx = None
        cache.last_pair_idx = None
        cache.last_rinst_addr = None

    use_batch = (
        bool(allow_batch_scan)
        and bool(getattr(session, 'supports_read_batch', False))
        and callable(getattr(session, 'read_batch', None))
    )

    if use_batch:
        valid_views: list[tuple[int, int]] = []
        for i in range(n_views):
            vptr = struct.unpack_from('<Q', vptrs_raw, i * 8)[0]
            if _is_plausible_user_ptr(vptr):
                valid_views.append((i, vptr))
        if valid_views:
            vhdr_blobs = _read_batch_chunked(
                session,
                [(vptr + VIEW_PAIRS_OFFSET, 16, views_arr + i * 8, vptr, VIEW_PAIRS_OFFSET + 16) for i, vptr in valid_views],
            )
            pair_views: list[tuple[int, int, int, int, int]] = []
            for (i, vptr), vhdr in zip(valid_views, vhdr_blobs):
                if len(vhdr) < 16:
                    continue
                pair_count, pairs_arr = struct.unpack('<QQ', vhdr)
                if pair_count == 0 or not _is_plausible_user_ptr(pairs_arr):
                    continue
                last_pair_count = int(pair_count)
                n_pairs = min(int(pair_count), _MAX_PAIRS)
                pair_views.append((i, vptr, int(pair_count), n_pairs, pairs_arr))

            if pair_views:
                pair_blobs = _read_batch_chunked(
                    session,
                    [
                        (pairs_arr, n_pairs * 16, vptr + VIEW_PAIRS_OFFSET + 8, pairs_arr, n_pairs * 16)
                        for _i, vptr, _pc, n_pairs, pairs_arr in pair_views
                    ],
                )
                for (i, _vptr, pair_count, n_pairs, pairs_arr), praw in zip(pair_views, pair_blobs):
                    if inst_reads >= _MAX_RADAR_INST_READS:
                        break
                    if len(praw) < n_pairs * 16:
                        continue
                    view_inst_reqs: list[tuple[int, int, int, tuple[int, int, int, int, int]]] = []
                    for j in range(n_pairs):
                        if inst_reads >= _MAX_RADAR_INST_READS:
                            break
                        robj, rinst = struct.unpack_from('<QQ', praw, j * 16)
                        if not _is_plausible_user_ptr(rinst):
                            continue
                        inst_reads += 1
                        view_inst_reqs.append((
                            j,
                            robj,
                            rinst,
                            (rinst, RADAR_INST_READ_SIZE, pairs_arr + j * 16 + 8, rinst, RADAR_INST_READ_SIZE),
                        ))
                    if not view_inst_reqs:
                        continue
                    rinst_blobs = _read_batch_chunked(session, [item[3] for item in view_inst_reqs])
                    for (j, robj, rinst, _req), raw in zip(view_inst_reqs, rinst_blobs):
                        if len(raw) < RADAR_INST_READ_SIZE:
                            continue
                        snap = _parse_radar_inst(
                            session,
                            rinst,
                            raw,
                            radar_sys_addr=sys_addr,
                            radar_obj_addr=robj if _is_plausible_user_ptr(robj) else 0,
                            view_count=int(view_count),
                            pair_count=pair_count,
                            visible_offset=visible_offset,
                        )
                        if snap.visible:
                            if cache is not None:
                                cache.last_view_idx = i
                                cache.last_pair_idx = j
                                cache.last_rinst_addr = rinst
                            return snap
                        if fallback is None or (
                            (fallback.raw_blip_count + fallback.raw_sphere_count + fallback.raw_bracket_count) == 0
                            and (snap.raw_blip_count + snap.raw_sphere_count + snap.raw_bracket_count) > 0
                        ):
                            fallback = snap
        if fallback is not None:
            return fallback
        return RadarSnapshot(
            visible=False,
            radar_sys_addr=sys_addr,
            view_count=int(view_count),
            pair_count=last_pair_count,
        )

    for i in range(n_views):
        vptr = struct.unpack_from('<Q', vptrs_raw, i * 8)[0]
        if not _is_plausible_user_ptr(vptr):
            continue
        vhdr = session.read(vptr + VIEW_PAIRS_OFFSET, 16, views_arr + i * 8, vptr, VIEW_PAIRS_OFFSET + 16)
        if len(vhdr) < 16:
            continue
        pair_count, pairs_arr = struct.unpack('<QQ', vhdr)
        if pair_count == 0 or not _is_plausible_user_ptr(pairs_arr):
            continue
        last_pair_count = int(pair_count)
        n_pairs = min(int(pair_count), _MAX_PAIRS)
        pbytes = n_pairs * 16
        praw = session.read(pairs_arr, pbytes, vptr + VIEW_PAIRS_OFFSET + 8, pairs_arr, pbytes)
        if len(praw) < pbytes:
            continue
        for j in range(n_pairs):
            if inst_reads >= _MAX_RADAR_INST_READS:
                break
            robj, rinst = struct.unpack_from('<QQ', praw, j * 16)
            if not _is_plausible_user_ptr(rinst):
                continue
            inst_reads += 1
            raw = session.read(rinst, RADAR_INST_READ_SIZE, pairs_arr + j * 16 + 8, rinst, RADAR_INST_READ_SIZE)
            if len(raw) < RADAR_INST_READ_SIZE:
                continue
            snap = _parse_radar_inst(
                session,
                rinst,
                raw,
                radar_sys_addr=sys_addr,
                radar_obj_addr=robj if _is_plausible_user_ptr(robj) else 0,
                view_count=int(view_count),
                pair_count=int(pair_count),
                allow_batch=False,
                visible_offset=visible_offset,
            )
            if snap.visible:
                if cache is not None:
                    cache.last_view_idx = i
                    cache.last_pair_idx = j
                    cache.last_rinst_addr = rinst
                return snap
            if fallback is None or (
                (fallback.raw_blip_count + fallback.raw_sphere_count + fallback.raw_bracket_count) == 0
                and (snap.raw_blip_count + snap.raw_sphere_count + snap.raw_bracket_count) > 0
            ):
                fallback = snap
        if inst_reads >= _MAX_RADAR_INST_READS:
            break
    if fallback is not None:
        return fallback
    return RadarSnapshot(
        visible=False,
        radar_sys_addr=sys_addr,
        view_count=int(view_count),
        pair_count=last_pair_count,
    )


_INVALIDATE_ERR_TOKENS = (
    'object_vtable_mismatch',
    'owner_anchor_mismatch',
    'read_failed_or_partial',
    'range_not_readable',
)


def _read_radar_packet_with_fallback(
    session,
    sys_addr: int,
    radar_vt: int,
    *,
    cache: RadarBridgeCache | None = None,
    visible_offset: int = RADAR_VISIBLE_OFFSET,
) -> tuple[RadarSnapshot | None, bool]:
    """Read one ``RadarRenderSystem`` packet; retry sequentially once (including buckets) if batch read faults."""
    batch_avail = (
        bool(getattr(session, 'supports_read_batch', False))
        and callable(getattr(session, 'read_batch', None))
    )
    attempts = (True, False) if batch_avail else (False,)
    last_should_invalidate = False
    for idx, allow_batch in enumerate(attempts):
        if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return None, False
        if getattr(session, 'packet_id', None) is not None:
            return None, False
        packet_open = False
        try:
            session.begin(_PACKET_MAX_COMMANDS, 800, fast=True)
            packet_open = True
            snap = _read_radar_system(
                session,
                sys_addr,
                radar_vt,
                cache=cache,
                allow_batch_scan=allow_batch,
                visible_offset=visible_offset,
            )
            validated = _end_packet(session)
            packet_open = False
            if validated:
                return snap, (snap is None)
            last_should_invalidate = False
        except PacketAnchorChanged as exc:
            packet_open = False
            reason = str(getattr(exc, 'reason', str(exc)))
            last_should_invalidate = any(tok in reason for tok in _INVALIDATE_ERR_TOKENS[:3])
        except (NativeReadError, ValueError, KeyError, struct.error) as exc:
            last_should_invalidate = any(tok in str(exc) for tok in _INVALIDATE_ERR_TOKENS)
        finally:
            if packet_open:
                _discard_packet(session)
        if idx == 0 and allow_batch and cache is not None:
            cache.last_view_idx = None
            cache.last_pair_idx = None
            cache.last_rinst_addr = None
    return None, last_should_invalidate


def _probe_radar_candidate(
    session,
    cand: int,
    radar_vt: int,
    *,
    cache: RadarBridgeCache | None = None,
    visible_offset: int = RADAR_VISIBLE_OFFSET,
) -> RadarSnapshot | None:
    snap, _inv = _read_radar_packet_with_fallback(
        session, cand, radar_vt, cache=cache, visible_offset=visible_offset,
    )
    return snap


# Both numbers are our own choice. One slice holds up the other live readings for at most a quarter
# of a second, and the pause lets them run before the next one.
_SEARCH_SLICE_MS = 250
_SEARCH_PAUSE_S = 0.1
_SEARCH_PAUSE_HIDDEN_S = 0.5  # with a hidden radar in hand there is less hurry


# Our own choice. A radar object that is still there but gives no reading for this long is given up.
_GIVE_UP_RADAR_S = 3.0
_SAME_FAILURE_S = 2.0  # failures further apart than this do not add up, as with a panel open in between


def _radar_object_is_there(session, sys_addr: int, radar_vt: int) -> bool:
    """Whether the known address still holds a radar object, or that can't be told right now."""
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False) or getattr(session, 'packet_id', None) is not None:
        return True
    packet_open = False
    try:
        session.begin(4, 200, fast=True)
        packet_open = True
        session.object_fields(sys_addr, radar_vt, ((RADAR_VIEWS_OFFSET, 16),))
        _end_packet(session)
        packet_open = False
    except PacketAnchorChanged as exc:
        packet_open = False
        reason = str(getattr(exc, 'reason', str(exc)))
        return not any(tok in reason for tok in ('object_vtable_mismatch', 'read_failed_or_partial'))
    except (NativeReadError, ValueError, KeyError, struct.error) as exc:
        return not any(tok in str(exc) for tok in ('object_vtable_mismatch', 'read_failed_or_partial', 'range_not_readable'))
    finally:
        if packet_open:
            _discard_packet(session)
    return True


def _has_contents(snap: RadarSnapshot) -> bool:
    return (snap.raw_blip_count + snap.raw_sphere_count + snap.raw_bracket_count) > 0


def _search_due(session, state: RadarBridgeCache, now: float, cooldown_s: float, pause_s: float = _SEARCH_PAUSE_S) -> bool:
    """Whether to search now: soon after the last slice, or after the cooldown for a new search."""
    coordinator = getattr(session, 'scan_coordinator', None)
    if coordinator is not None and state.radar_vtable_rva is not None:
        is_ready = getattr(coordinator, 'is_ready', None)
        if callable(is_ready) and is_ready(state.radar_vtable_rva, state.search_from):
            return True
        has_pending = getattr(coordinator, 'has_pending', None)
        if callable(has_pending) and has_pending(state.radar_vtable_rva):
            cooldown_s = pause_s
    if state.search_from and getattr(session, 'supports_vtable_scan_resume', False) is True:
        cooldown_s = pause_s
    return (now - state.last_scan_mono) >= cooldown_s


def _find_radar_hits(session, radar_vt: int, state: RadarBridgeCache | None) -> tuple[int, ...]:
    """Search one slice further (non-blocking via scan_coordinator when attached), or synchronously."""
    coordinator = getattr(session, 'scan_coordinator', None)
    if state is not None and coordinator is not None and callable(getattr(coordinator, 'poll_or_submit', None)):
        start = state.search_from
        res = coordinator.poll_or_submit(radar_vt, start, max_hits=4, max_ms=_SEARCH_SLICE_MS)
        if isinstance(res, tuple) and len(res) == 3:
            hits, next_addr, pending = res
            if pending:
                state.search_from = start
                return ()
            state.search_from = next_addr
            return hits
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], bool):
            hits_or_empty, pending = res
            if pending:
                state.search_from = start
                return ()
            return hits_or_empty
    if state is None or getattr(session, 'supports_vtable_scan_resume', False) is not True:
        return session.scan_vtable(radar_vt, max_hits=4, max_ms=3000)
    start, state.search_from = state.search_from, 0
    hits, state.search_from = session.scan_vtable_slice(radar_vt, start=start, max_hits=4, max_ms=_SEARCH_SLICE_MS)
    return hits


def _scan_radar_candidates(
    session,
    radar_vt: int,
    *,
    skip_addr: int | None = None,
    visible_only: bool = False,
    cache: RadarBridgeCache | None = None,
    visible_offset: int = RADAR_VISIBLE_OFFSET,
) -> tuple[int | None, RadarSnapshot | None]:
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return None, None
    if getattr(session, 'packet_id', None) is not None:
        return None, None
    try:
        hits = _find_radar_hits(session, radar_vt, cache)
    except (NativeReadError, ValueError):
        return None, None
    plausible = [h for h in hits if _is_plausible_user_ptr(h)]
    if not plausible:
        return None, None
    fallback_cand: int | None = None
    fallback_snap: RadarSnapshot | None = None
    for cand in plausible:
        if skip_addr is not None and cand == skip_addr:
            continue
        probe_cache = RadarBridgeCache() if cache is not None else None
        snap = _probe_radar_candidate(session, cand, radar_vt, cache=probe_cache, visible_offset=visible_offset)
        if snap is None:
            continue
        if snap.visible:
            if cache is not None and probe_cache is not None:
                cache.last_view_idx = probe_cache.last_view_idx
                cache.last_pair_idx = probe_cache.last_pair_idx
                cache.last_rinst_addr = probe_cache.last_rinst_addr
                cache.search_from = 0
            return cand, snap
        if not visible_only and (
            fallback_snap is None
            or (
                (fallback_snap.raw_blip_count + fallback_snap.raw_sphere_count + fallback_snap.raw_bracket_count) == 0
                and (snap.raw_blip_count + snap.raw_sphere_count + snap.raw_bracket_count) > 0
            )
        ):
            fallback_cand = cand
            fallback_snap = snap
    return fallback_cand, fallback_snap


def read_radar_snapshot(
    session,
    *,
    game: dict[str, Any],
    cache: RadarBridgeCache | None = None,
    now_mono: float | None = None,
) -> RadarSnapshot | None:
    """Read live 3D radar spheres and blips purely via ReadProcessMemory.

    Fails closed (returns ``None``) on unknown builds, missing vtable scan support,
    or transient read/anchor errors.
    """
    ok, build_id, pid, creation = _session_identity_matches(session, game)
    if not ok or build_id is None:
        return None
    if not getattr(session, 'supports_vtable_scan', False):
        return None
    vtables = resolve_singleton_vtables(build_id, legacy_map=KNOWN_SINGLETON_VTABLES_BY_BUILD)
    if not isinstance(vtables, Mapping):
        return None
    radar_vt = vtables.get('RadarRenderSystem')
    if not isinstance(radar_vt, int) or radar_vt <= 0:
        return None
    visible_offset = radar_visible_offset(build_id)
    if visible_offset is None:
        return None

    now = time.monotonic() if now_mono is None else float(now_mono)
    state = cache if cache is not None else RadarBridgeCache()
    bid = build_id
    mod_base = getattr(session, 'module_base', None)
    if (
        state.pid != pid
        or state.creation != creation
        or state.build_id != bid
        or state.module_base != mod_base
        or state.radar_vtable_rva != radar_vt
    ):
        state.pid = pid
        state.creation = creation
        state.build_id = bid
        state.module_base = mod_base
        state.radar_vtable_rva = radar_vt
        state.xform_type_id = None
        state.invalidate()
        state.last_scan_mono = -1e9

    if state.radar_sys_addr is None:
        if not _search_due(session, state, now, state.scan_cooldown_s):
            return None
        state.last_scan_mono = now
        try:
            cand, snap = _scan_radar_candidates(session, radar_vt, cache=state, visible_offset=visible_offset)
        finally:
            state.last_scan_mono = time.monotonic() if now_mono is None else now
        if cand is not None and snap is not None:
            state.radar_sys_addr = cand
            return _maybe_enrich_with_sensors(session, snap, build_id=bid, cache=state)
        return None

    sys_addr = state.radar_sys_addr
    snap, should_invalidate = _read_radar_packet_with_fallback(session, sys_addr, radar_vt, cache=state, visible_offset=visible_offset)
    if snap is None:
        if should_invalidate:
            # Often only a list inside the radar moved during the read. Finding the object again takes long.
            if state.failing_since is None or now - state.failed_at > _SAME_FAILURE_S:
                state.failing_since = now
            state.failed_at = now
            if now - state.failing_since >= _GIVE_UP_RADAR_S or not _radar_object_is_there(session, sys_addr, radar_vt):
                state.invalidate()
        return None
    state.failing_since = None

    if not snap.visible:
        rescan_cd = state.invisible_rescan_cooldown_s
        if rescan_cd is None:
            rescan_cd = state.scan_cooldown_s
        rescan_cd = max(0.0, float(rescan_cd))
        if _search_due(session, state, now, rescan_cd, _SEARCH_PAUSE_HIDDEN_S):
            state.last_scan_mono = now
            try:
                better_cand, better_snap = _scan_radar_candidates(
                    session,
                    radar_vt,
                    skip_addr=sys_addr,
                    visible_only=_has_contents(snap),
                    cache=state,
                    visible_offset=visible_offset,
                )
            finally:
                state.last_scan_mono = time.monotonic() if now_mono is None else now
            if better_cand is not None and better_snap is not None and not better_snap.visible and _has_contents(better_snap):
                # Both are hidden, and the one in hand is empty. The other is more likely the radar in use.
                state.radar_sys_addr = better_cand
                state.last_view_idx = state.last_pair_idx = state.last_rinst_addr = None
                return better_snap
            if better_cand is not None and better_snap is not None and better_snap.visible:
                state.radar_sys_addr = better_cand
                return _maybe_enrich_with_sensors(session, better_snap, build_id=bid, cache=state)
        return snap
    state.search_from = 0
    return _maybe_enrich_with_sensors(session, snap, build_id=bid, cache=state)
