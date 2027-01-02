"""Read-only Scaleform OrbitalHudApp reader and bilingual attitude/landing formatter."""
from __future__ import annotations

import math
import re
import struct

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.constants import (
    VECTOR_OBJECT_VTABLE,
    VECTOR_STORAGE_VTABLE,
    is_scaleform_build_supported,
)
from native.collector.packet_session import Limits, identity_key, number
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.watch_reads import ModuleWatchReads
from native.hubs.scaleform._i18n import _format_degrees, _is_korean, _pick, _t
from native.hubs.scaleform.dom import _display_node_for_ref, _read_text_ref
from native.hubs.scaleform.hud._fast_root import (
    _batch_fields,
    _batch_refs,
    capture_hud_fast_entry,
    validate_hud_roots_fast,
)
from native.hubs.scaleform.hud.compass_math import _DISPLAY_GEOM_PTR_OFFSET
from native.hubs.scaleform.labels import _short_class_name
from native.hubs.scaleform.memory import (
    _AS3_USER_LIMIT,
    _cached_class_name,
    _io_read_many,
    _read_field_fast,
    _read_many_chunked,
    _read_number_field,
    _read_plain_ref_ptr,
    _read_reference_fast,
    _resolve_slot_offset,
)
from native.hubs.scaleform.models import (
    OrbitalHudSnapshot,
    SpectrometerSignalSnapshot,
    UIReadAborted,
    UISessionCache,
)
from native.hubs.scaleform.resources import (
    _finish_packet,
    _read_registered_resources_fast,
    _read_resource_chain_fast,
    _sort_resources_for_class,
    _validate_group_non_target_holders,
)
from native.hubs.scaleform.scheduler_discovery import read_ui_scheduler_components


_ORBITAL_HUD_APP_CLASSES = frozenset({'OrbitalHudApp'})
_GRAVITY_RE = re.compile(r'([0-9]+(?:\.[0-9]+)?)\s*G\b', re.IGNORECASE)

LANDING_GUIDE_STATES: dict[int, str] = {
    0: 'none',
    1: 'aligned',
    2: 'too_steep',
    3: 'bad_terrain',
    4: 'too_fast',
    5: 'landed',
}


def normalize_angle_180(deg: float) -> float:
    """Normalize an angle in degrees into (-180.0, +180.0] without -0.0."""
    val = ((float(deg) + 180.0) % 360.0) - 180.0
    if val <= -180.0:
        val = 180.0
    return 0.0 if abs(val) < 1e-9 else val


def parse_gravity_g(text: str | None) -> float | None:
    """Extract planetary surface gravity in G (e.g. '0.41G' -> 0.41) from locationInfo text."""
    if not isinstance(text, str) or not text:
        return None
    m = _GRAVITY_RE.search(text)
    if not m:
        return None
    try:
        val = float(m.group(1))
        return round(val, 3) if math.isfinite(val) and 0.0 <= val <= 100.0 else None
    except ValueError:
        return None


_ORBITAL_MOVIECLIP_DISPLAY_VTABLE_RVA = 0x4E9D4C8
_ORBITAL_MOVIECLIP_FRAME_UNLIT_DANGER = 2
_ORBITAL_MOVIECLIP_FRAME_LIT_DANGER = 4
_SIGNAL_VALUE_KIND_OBJECT = 0x0C
_MAX_SPECTROMETER_SIGNALS = 32
_MAX_SPECTROMETER_VECTOR_LEN = 256


def _read_orbital_pip_frames(
    graph: DiscoveryPacket,
    pip_nodes: list[dict],
) -> list[int | None]:
    """Read 1-based MovieClip.currentFrame for RateOfDescentGaugePip nodes (fail-closed)."""
    io = getattr(graph, 'io', None)
    module_base = getattr(graph, 'base', None)
    if (io is None
            or type(module_base) is not int or module_base <= 0
            or not pip_nodes):
        return [None] * len(pip_nodes)
    expected_vt = struct.pack('<Q', module_base + _ORBITAL_MOVIECLIP_DISPLAY_VTABLE_RVA)
    valid_indices: list[int] = []
    read_keys: list[tuple[int, int, int, int, int]] = []
    for idx, node in enumerate(pip_nodes):
        addr = node.get('address')
        slot = node.get('owner_slot')
        if (type(addr) is int and addr > 0 and (addr & 7) == 0
                and type(slot) is int and slot > 0 and (slot & 7) == 0):
            valid_indices.append(idx)
            read_keys.append((addr, 8, slot, addr, 0x120))
            read_keys.append((addr + 0x110, 16, slot, addr, 0x120))
    frames: list[int | None] = [None] * len(pip_nodes)
    if not read_keys:
        return frames
    try:
        if callable(getattr(io, 'read_many', None)):
            raws = _io_read_many(io, tuple(read_keys))
        else:
            raws = [io.read(*key) for key in read_keys]
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return frames
    for pos, idx in enumerate(valid_indices):
        vt_raw = raws[pos * 2]
        st_raw = raws[pos * 2 + 1]
        if (isinstance(vt_raw, bytes) and len(vt_raw) == 8 and vt_raw == expected_vt
                and isinstance(st_raw, bytes) and len(st_raw) == 16):
            frame_zb = struct.unpack_from('<I', st_raw, 12)[0]
            if frame_zb < 0xFFFFFFFF:
                frames[idx] = frame_zb + 1
    return frames


def _has_visible_red_descent_pip(
    graph: DiscoveryPacket,
    pip_ref: dict,
    cache: UISessionCache | None,
    *,
    max_nodes: int = 96,
) -> bool:
    """Return True only when a descent pip in rateOfDescentGauge.pipContainer is actively lit in danger zone.

    Verified against ``components::RateOfDescentGauge.setRateOfDescent`` (OrbitalHudApp ABC):
    - ``pipValue = -((i / (numPips - 1)) - 0.5) * 1.95``: top half (>0) is ascent, bottom half (<0) is descent.
    - Each pip MovieClip frame is ``(inDangerZone ? 2 : 1) + (isLit ? 2 : 0)``:
      frame 1 = normal unlit, frame 2 = danger-zone unlit background (always visible at 0 m/s hover),
      frame 3 = normal lit, frame 4 = danger-zone LIT (active excessive descent).
    """
    pip_node = _display_node_for_ref(graph, pip_ref)
    if pip_node is None or pip_node.get('own_visible') is False:
        return False
    try:
        children = list(graph.menu.children(pip_node))[:32]
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return False
    if not children:
        return False

    # Select descent-side pips (bottom half, pipValue < 0) when the full gauge stack is present.
    total = len(children)
    if total >= 3:
        mid = (total - 1) / 2.0
        descent_pips = [ch for idx, ch in enumerate(children) if idx > mid and ch.get('own_visible') is not False]
    else:
        descent_pips = [ch for ch in children if ch.get('own_visible') is not False]
    if not descent_pips:
        return False

    # Authoritative native check: MovieClip.currentFrame == 4 (inDangerZone && isLit).
    frames = _read_orbital_pip_frames(graph, descent_pips)
    if any(f is not None for f in frames):
        return any(f == _ORBITAL_MOVIECLIP_FRAME_LIT_DANGER for f in frames)

    # Synthetic fallback when MovieClip timeline memory is absent (unit-test mocks):
    # only match visible downward-red pips (never upward ascent pips).
    queue: list[tuple[dict, int]] = [(ch, 1) for ch in descent_pips]
    seen: set[int] = {pip_node.get('address')} if pip_node.get('address') else set()
    while queue and len(seen) < max_nodes:
        cur, depth = queue.pop(0)
        addr = cur.get('address')
        if not addr or addr in seen:
            continue
        seen.add(addr)
        if cur.get('own_visible') is False:
            continue
        cname_low = (cur.get('name') or '').lower()
        if 'red' in cname_low and 'up' not in cname_low:
            return True
        if cur.get('kind') == 'container':
            try:
                cobj = graph.from_display(addr, cur['owner_slot'])
                ccls = _cached_class_name(graph, cobj, cache)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                ccls = None
            short_low = _short_class_name(ccls).lower() if ccls else ''
            if 'red' in short_low and 'up' not in short_low:
                return True
        if depth < 3 and cur.get('kind') == 'container':
            try:
                sub_children = graph.menu.children(cur)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                sub_children = ()
            for ch in sub_children[:32]:
                ch_addr = ch.get('address')
                if ch_addr and ch_addr not in seen:
                    queue.append((ch, depth + 1))
    return False


def _read_display_rotation_deg(io, display_addr: int, as3_addr: int) -> float | None:
    """Read Scaleform DisplayObjectBase::pGeomData->Rotation (double at +0x18)."""
    try:
        geom_ptr = struct.unpack(
            '<Q', io.read(display_addr + _DISPLAY_GEOM_PTR_OFFSET, 8, as3_addr + 0x88, display_addr, 0xe8),
        )[0]
        if not geom_ptr or (geom_ptr & 7):
            return None
        rot = struct.unpack(
            '<d', io.read(geom_ptr + 0x18, 8, display_addr + _DISPLAY_GEOM_PTR_OFFSET, geom_ptr, 0x20),
        )[0]
        if math.isfinite(rot) and -3600.0 <= rot <= 3600.0:
            return float(rot)
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return None
    return None


def _read_display_x_px(io, display_addr: int, as3_addr: int) -> float | None:
    """Read Scaleform DisplayObjectBase::pGeomData->X (int32 twips at +0x00) in pixels."""
    try:
        geom_raw = io.read(
            display_addr + _DISPLAY_GEOM_PTR_OFFSET, 8, as3_addr + 0x88, display_addr, 0xe8,
        )
        if not isinstance(geom_raw, (bytes, bytearray)) or len(geom_raw) != 8:
            return None
        geom_ptr = struct.unpack('<Q', geom_raw)[0]
        if not geom_ptr or (geom_ptr & 7) or not (0x10000 <= geom_ptr < _AS3_USER_LIMIT):
            return None
        xy_raw = io.read(geom_ptr, 4, display_addr + _DISPLAY_GEOM_PTR_OFFSET, geom_ptr, 0x18)
        if not isinstance(xy_raw, (bytes, bytearray)) or len(xy_raw) != 4:
            return None
        raw_x = struct.unpack('<i', xy_raw)[0]
        x_px = round(float(raw_x) / 20.0, 2)
        if not math.isfinite(x_px) or not (-100000.0 <= x_px <= 100000.0):
            return None
        return x_px
    except (UIReadAborted, PacketAnchorChanged):
        raise
    except (NativeReadError, Exception):
        return None


def _read_spectrometer_signals(
    graph: DiscoveryPacket,
    spec_ref: dict,
    cache: UISessionCache | None,
) -> tuple[SpectrometerSignalSnapshot, ...]:
    """Read bounded typed Vector.<model::Signal> elements from Spectrometer.signalsInThisSlice."""
    io = getattr(graph, 'io', None)
    if io is None or not hasattr(graph, 'ensure_catalog'):
        raw_list = (spec_ref.get('values') or {}).get('signalsInThisSlice')
        if not isinstance(raw_list, (list, tuple)):
            return ()
        out: list[SpectrometerSignalSnapshot] = []
        for entry in raw_list[:_MAX_SPECTROMETER_SIGNALS]:
            if isinstance(entry, SpectrometerSignalSnapshot):
                out.append(entry)
            elif isinstance(entry, dict):
                vals = entry.get('values') if isinstance(entry.get('values'), dict) else entry
                bd = vals.get('bitData', 0)
                st = vals.get('strength', 0.0)
                desc = vals.get('descriptor', 0)
                noise = vals.get('isNoise', False)
                if (type(bd) is int and type(desc) is int and isinstance(noise, bool)
                        and isinstance(st, (int, float)) and not isinstance(st, bool) and math.isfinite(st)):
                    out.append(SpectrometerSignalSnapshot(
                        bit_data=bd,
                        strength=round(float(st), 4),
                        descriptor=desc,
                        is_noise=noise,
                    ))
        return tuple(out)

    module_base = getattr(graph, 'base', None)
    if type(module_base) is not int or module_base <= 0:
        return ()
    vector = _read_plain_ref_ptr(
        graph,
        spec_ref['as3'],
        spec_ref['owner_slot'],
        spec_ref['traits'],
        'signalsInThisSlice',
        cache,
        storage_kinds=('reference_wrapper', 'object_pointer'),
    )
    if vector is None:
        return ()
    vec_addr, vec_slot = vector
    if not 0x10000 <= vec_addr < _AS3_USER_LIMIT or (vec_addr & 7):
        return ()
    try:
        head = io.read(vec_addr, 0x78, vec_slot, vec_addr, 0x78)
        if len(head) != 0x78:
            return ()
        vt = struct.unpack_from('<Q', head, 0)[0]
        storage_vt = struct.unpack_from('<Q', head, 0x40)[0]
        values_ptr, length = struct.unpack_from('<2Q', head, 0x58)
        if vt != module_base + VECTOR_OBJECT_VTABLE or storage_vt != module_base + VECTOR_STORAGE_VTABLE:
            return ()
        if length == 0:
            return ()
        if length > _MAX_SPECTROMETER_VECTOR_LEN or not 0x10000 <= values_ptr < _AS3_USER_LIMIT or (values_ptr & 7):
            return ()
        read_count = min(length, _MAX_SPECTROMETER_SIGNALS)
        raw = io.read(values_ptr, read_count * 32, vec_addr + 0x58, values_ptr, read_count * 32)
        if len(raw) != read_count * 32:
            return ()
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return ()

    elem_ptrs: list[tuple[int, int]] = []
    for idx in range(read_count):
        flags = struct.unpack_from('<I', raw, idx * 32)[0]
        ptr = struct.unpack_from('<Q', raw, idx * 32 + 16)[0]
        if ((flags & 0x1F) != _SIGNAL_VALUE_KIND_OBJECT
                or (flags & 0x200)
                or not 0x10000 <= ptr < _AS3_USER_LIMIT
                or (ptr & 7)):
            continue
        elem_ptrs.append((ptr, values_ptr + idx * 32 + 16))
    if not elem_ptrs:
        return ()

    try:
        tr_raws = _read_many_chunked(
            io, tuple((ptr + 0x28, 8, slot, ptr, 0x90) for ptr, slot in elem_ptrs),
        )
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return ()

    instances = getattr(graph, 'instances', None)
    verified_items: list[tuple[dict, int, int, int, int]] = []
    for (ptr, slot), tr_raw in zip(elem_ptrs, tr_raws):
        if len(tr_raw) != 8:
            continue
        traits = struct.unpack('<Q', tr_raw)[0]
        if not 0x10000 <= traits < _AS3_USER_LIMIT or (traits & 7):
            continue
        sig_obj = {'as3': ptr, 'owner_slot': slot, 'traits': traits}
        if isinstance(instances, dict) and ptr not in instances:
            instances[ptr] = sig_obj
        try:
            cls_name = _cached_class_name(graph, sig_obj, cache)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            continue
        if cls_name != 'model::Signal':
            continue
        off_bd = _resolve_slot_offset(graph, sig_obj, 'bitData', 'int32', cache)
        off_st = _resolve_slot_offset(graph, sig_obj, 'strength', 'number', cache)
        off_desc = _resolve_slot_offset(graph, sig_obj, 'descriptor', 'int32', cache)
        off_noise = _resolve_slot_offset(graph, sig_obj, 'isNoise', 'boolean', cache)
        if None in (off_bd, off_st, off_desc, off_noise):
            continue
        verified_items.append((sig_obj, off_bd, off_st, off_desc, off_noise))

    if not verified_items:
        return ()

    field_keys: list[tuple[int, int, int, int, int]] = []
    for sig_obj, off_bd, off_st, off_desc, off_noise in verified_items:
        as3, slot = sig_obj['as3'], sig_obj['owner_slot']
        field_keys.append((as3 + off_bd, 4, slot, as3, off_bd + 4))
        field_keys.append((as3 + off_st, 8, slot, as3, off_st + 8))
        field_keys.append((as3 + off_desc, 4, slot, as3, off_desc + 4))
        field_keys.append((as3 + off_noise, 1, slot, as3, off_noise + 1))
    try:
        f_raws = _read_many_chunked(io, tuple(field_keys))
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        return ()

    signals: list[SpectrometerSignalSnapshot] = []
    for idx in range(len(verified_items)):
        bd_raw, st_raw, desc_raw, noise_raw = f_raws[idx * 4:(idx + 1) * 4]
        if (len(bd_raw) != 4 or len(st_raw) != 8 or len(desc_raw) != 4
                or len(noise_raw) != 1 or noise_raw[0] not in (0, 1)):
            continue
        strength = struct.unpack('<d', st_raw)[0]
        if not math.isfinite(strength):
            continue
        signals.append(SpectrometerSignalSnapshot(
            bit_data=struct.unpack('<i', bd_raw)[0],
            strength=round(float(strength), 4),
            descriptor=struct.unpack('<i', desc_raw)[0],
            is_noise=(noise_raw[0] == 1),
        ))
    return tuple(signals)


def read_orbital_hud(
    session,
    *,
    game: dict,
    cache: UISessionCache | None = None,
    limits: Limits | None = None,
    fast_attitude: bool = False,
) -> OrbitalHudSnapshot | None:
    """Read live planetary attitude, heading, altitude, gravity, and landing guide from OrbitalHudApp.

    When ``fast_attitude=True``, reads only ``attitudeGauge`` (pitch), ``attitudeContainer``
    (roll rotation), and ``topGauge`` (heading) for low-latency audio/voice streaming (~20-40ms).
    """
    if identity_key(session.game) != identity_key(game) or not is_scaleform_build_supported(session.build_id):
        raise ValueError('scaleform_orbital_hud_identity_mismatch')

    if cache is not None and cache.module_base != session.module_base:
        cache.clear(session.module_base)

    limits = limits or Limits(max_requests=2500, max_seconds=1.2, max_nodes=256, max_depth=16, max_children=256)
    io = ModuleWatchReads(session, limits, emit=None)
    io.pending_late_texts = []
    io.pending_text_validators = []

    if getattr(session, 'supports_fast_packet', False) is True:
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000), fast=True)
    else:
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000))
    found_orbital = False
    active = False
    pitch_deg: float | None = None
    roll_deg: float | None = None
    raw_rot_deg: float | None = None
    heading_deg: float | None = None
    pitch_sweet_min: int | None = None
    pitch_sweet_max: int | None = None
    pitch_danger_min: int | None = None
    pitch_danger_max: int | None = None
    altitude_text: str | None = None
    altitude_ratio: float | None = None
    marker_low_text: str | None = None
    marker_high_text: str | None = None
    gravity_g: float | None = None
    landing_guide_shown = False
    landing_guide_state = 0
    suitable_terrain = False
    landing_locked = False
    pitch_lock_ratio: float | None = None
    roll_lock_ratio: float | None = None
    landing_feedback: str | None = None
    rate_of_descent_shown = False
    rate_of_descent_danger = False
    spectrometer_shown = False
    spectrometer_sweep_x: float | None = None
    spectrometer_signals: tuple[SpectrometerSignalSnapshot, ...] = ()
    packet_end = None
    failed = False

    def _read_orbital_root(graph: DiscoveryPacket, root: dict, root_addr: int) -> None:
        nonlocal active, pitch_deg, roll_deg, raw_rot_deg, heading_deg
        nonlocal pitch_sweet_min, pitch_sweet_max, pitch_danger_min, pitch_danger_max
        nonlocal altitude_text, altitude_ratio, marker_low_text, marker_high_text, gravity_g
        nonlocal landing_guide_shown, landing_guide_state, suitable_terrain, landing_locked
        nonlocal pitch_lock_ratio, roll_lock_ratio, landing_feedback
        nonlocal rate_of_descent_shown, rate_of_descent_danger
        nonlocal spectrometer_shown, spectrometer_sweep_x, spectrometer_signals

        root_node = graph.nodes.get(root_addr, {})
        is_open = _read_field_fast(graph, root, 'isOpen', 'boolean', cache)
        if root_node.get('own_visible') is False or is_open is False:
            active = False
            return

        ref_names: tuple[str, ...] = (
            ('attitudeGauge', 'attitudeContainer', 'topGauge')
            if fast_attitude
            else (
                'attitudeGauge', 'attitudeContainer', 'topGauge',
                'altimeter', 'landingGuide', 'rateOfDescentGauge', 'spectrometer',
            )
        )
        root_refs = _batch_refs(graph, root, ref_names, cache, single_fn=_read_reference_fast)

        # 1. Pitch ladder (attitudeGauge)
        att_shown = False
        att_ref = root_refs.get('attitudeGauge')
        if att_ref is not None and att_ref.get('own_visible') is not False:
            att_specs: tuple[tuple[str, str], ...] = (
                (('_shown', 'boolean'), ('_degrees', 'number'))
                if fast_attitude
                else (
                    ('_shown', 'boolean'),
                    ('_degrees', 'number'),
                    ('sweetSpotMin', 'int32'),
                    ('sweetSpotMax', 'int32'),
                    ('dangerZoneMin', 'int32'),
                    ('dangerZoneMax', 'int32'),
                )
            )
            att_vals = _batch_fields(
                graph, att_ref, att_specs, cache,
                single_fn=_read_field_fast, number_fn=_read_number_field,
            )
            att_shown = (att_vals.get('_shown') is not False)
            if att_shown:
                raw_pitch = att_vals.get('_degrees')
                if isinstance(raw_pitch, (int, float)) and math.isfinite(raw_pitch) and -95.0 <= raw_pitch <= 95.0:
                    pitch_deg = round(max(-90.0, min(90.0, float(raw_pitch))), 2)
                if not fast_attitude:
                    smin = att_vals.get('sweetSpotMin')
                    smax = att_vals.get('sweetSpotMax')
                    dmin = att_vals.get('dangerZoneMin')
                    dmax = att_vals.get('dangerZoneMax')
                    if type(smin) is int and type(smax) is int and (smin != 0 or smax != 0):
                        pitch_sweet_min, pitch_sweet_max = smin, smax
                    if type(dmin) is int and type(dmax) is int and (dmin != 0 or dmax != 0):
                        pitch_danger_min, pitch_danger_max = dmin, dmax

        # 2. Roll angle (attitudeContainer pGeomData + 0x18)
        if att_shown:
            att_cont = root_refs.get('attitudeContainer')
            if att_cont is not None and att_cont.get('own_visible') is not False:
                disp = att_cont.get('display')
                as3_addr = att_cont.get('as3')
                if isinstance(disp, int) and disp and isinstance(as3_addr, int) and as3_addr:
                    raw_rot = _read_display_rotation_deg(io, disp, as3_addr)
                    if raw_rot is not None:
                        raw_rot_deg = round(normalize_angle_180(raw_rot), 2)
                        roll_deg = round(normalize_angle_180(-raw_rot), 2)

        # 3. Heading gauge (topGauge)
        hdg_shown = False
        top_ref = root_refs.get('topGauge')
        if top_ref is not None and top_ref.get('own_visible') is not False:
            top_vals = _batch_fields(
                graph, top_ref, (('_shown', 'boolean'), ('_degrees', 'number')), cache,
                single_fn=_read_field_fast, number_fn=_read_number_field,
            )
            hdg_shown = (top_vals.get('_shown') is not False)
            if hdg_shown:
                raw_hdg = top_vals.get('_degrees')
                if isinstance(raw_hdg, (int, float)) and math.isfinite(raw_hdg):
                    heading_deg = round((-float(raw_hdg)) % 360.0, 2)
                    if heading_deg >= 360.0:
                        heading_deg = 0.0

        alt_shown = False
        if not fast_attitude:
            # 4. Altimeter & surface gravity
            alt_ref = root_refs.get('altimeter')
            if alt_ref is not None and alt_ref.get('own_visible') is not False:
                alt_vals = _batch_fields(
                    graph, alt_ref, (('_shown', 'boolean'), ('_altitude', 'number')), cache,
                    single_fn=_read_field_fast, number_fn=_read_number_field,
                )
                alt_shown = (alt_vals.get('_shown') is not False)
                if alt_shown:
                    alt_r = alt_vals.get('_altitude')
                    if isinstance(alt_r, (int, float)) and math.isfinite(alt_r):
                        altitude_ratio = round(float(alt_r), 4)
                    alt_refs = _batch_refs(
                        graph, alt_ref,
                        ('indicator', 'indicatorMinor0', 'indicatorMinor1', 'locationInfo'),
                        cache, single_fn=_read_reference_fast,
                    )
                    ind = alt_refs.get('indicator')
                    if ind is not None and ind.get('own_visible') is not False:
                        altitude_text = _read_text_ref(graph, ind, 'labelField', cache)
                    ind0 = alt_refs.get('indicatorMinor0')
                    if ind0 is not None and ind0.get('own_visible') is not False:
                        marker_low_text = _read_text_ref(graph, ind0, 'labelField', cache)
                    ind1 = alt_refs.get('indicatorMinor1')
                    if ind1 is not None and ind1.get('own_visible') is not False:
                        marker_high_text = _read_text_ref(graph, ind1, 'labelField', cache)
                    loc_info = alt_refs.get('locationInfo')
                    if loc_info is not None and loc_info.get('own_visible') is not False:
                        loc_tf = _read_text_ref(graph, loc_info, 'tf', cache)
                        gravity_g = parse_gravity_g(loc_tf)

            # 5. Surface landing guide (landingGuide)
            lg_ref = root_refs.get('landingGuide')
            if lg_ref is not None and lg_ref.get('own_visible') is not False:
                lg_shown_v = _read_field_fast(graph, lg_ref, '_shown', 'boolean', cache)
                landing_guide_shown = (lg_shown_v is True)
                if landing_guide_shown:
                    lg_vals = _batch_fields(
                        graph,
                        lg_ref,
                        (
                            ('_state', 'int32'),
                            ('_isShipOverSuitableTerrain', 'boolean'),
                            ('_isLocked', 'boolean'),
                            ('pitchLockRatio', 'number'),
                            ('rollLockRatio', 'number'),
                        ),
                        cache,
                        single_fn=_read_field_fast,
                        number_fn=_read_number_field,
                    )
                    st_v = lg_vals.get('_state')
                    if type(st_v) is int and 0 <= st_v <= 5:
                        landing_guide_state = st_v
                    suitable_terrain = lg_vals.get('_isShipOverSuitableTerrain') is True
                    landing_locked = lg_vals.get('_isLocked') is True
                    plr = lg_vals.get('pitchLockRatio')
                    rlr = lg_vals.get('rollLockRatio')
                    if isinstance(plr, (int, float)) and math.isfinite(plr):
                        pitch_lock_ratio = round(float(plr), 3)
                    if isinstance(rlr, (int, float)) and math.isfinite(rlr):
                        roll_lock_ratio = round(float(rlr), 3)
                    fb_refs = _batch_refs(
                        graph, lg_ref, ('feedbackField', 'feedbackSuccessField'),
                        cache, single_fn=_read_reference_fast,
                    )
                    fb_ref = fb_refs.get('feedbackField')
                    if fb_ref is not None and fb_ref.get('own_visible') is True:
                        landing_feedback = _read_text_ref(graph, fb_ref, 'tf', cache)
                    if not landing_feedback:
                        fbs_ref = fb_refs.get('feedbackSuccessField')
                        if fbs_ref is not None and fbs_ref.get('own_visible') is True:
                            landing_feedback = _read_text_ref(graph, fbs_ref, 'tf', cache)

            # 6. Rate of descent gauge (rateOfDescentGauge)
            rod_ref = root_refs.get('rateOfDescentGauge')
            if rod_ref is not None and rod_ref.get('own_visible') is not False:
                rod_shown_v = _read_field_fast(graph, rod_ref, '_shown', 'boolean', cache)
                rate_of_descent_shown = (rod_shown_v is True)
                if rate_of_descent_shown:
                    pip_ref = _read_reference_fast(graph, rod_ref, 'pipContainer', cache)
                    if pip_ref is not None and pip_ref.get('own_visible') is not False:
                        rate_of_descent_danger = _has_visible_red_descent_pip(graph, pip_ref, cache)

            # 7. SRV wave scanner (spectrometer)
            spec_ref = root_refs.get('spectrometer')
            if spec_ref is not None and spec_ref.get('own_visible') is not False:
                spec_shown_v = _read_field_fast(graph, spec_ref, '_shown', 'boolean', cache)
                spectrometer_shown = (spec_shown_v is True)
                if spectrometer_shown:
                    sweep_ref = _read_reference_fast(graph, spec_ref, 'sweepLine', cache)
                    if sweep_ref is not None and sweep_ref.get('own_visible') is not False:
                        if getattr(graph, 'io', None) is not None and hasattr(graph, 'ensure_catalog'):
                            disp = sweep_ref.get('display')
                            as3_addr = sweep_ref.get('as3')
                            if isinstance(disp, int) and disp and isinstance(as3_addr, int) and as3_addr:
                                spectrometer_sweep_x = _read_display_x_px(io, disp, as3_addr)
                        else:
                            raw_sx = _read_number_field(graph, sweep_ref, 'x', cache)
                            if raw_sx is None:
                                raw_sx = (sweep_ref.get('values') or {}).get('x')
                            if isinstance(raw_sx, (int, float)) and not isinstance(raw_sx, bool) and math.isfinite(raw_sx):
                                spectrometer_sweep_x = round(float(raw_sx), 2)
                    spectrometer_signals = _read_spectrometer_signals(graph, spec_ref, cache)

        active = bool(att_shown or hdg_shown or alt_shown or landing_guide_shown or rate_of_descent_shown)

    try:
        fast_hit = validate_hud_roots_fast(
            io, session.module_base, cache, 'orbital',
            read_chain_fn=_read_resource_chain_fast,
            class_name_fn=_cached_class_name,
            packet_cls=DiscoveryPacket,
        )
        if fast_hit is not None and fast_hit['targets']:
            tgt = fast_hit['targets'][0]
            found_orbital = True
            _read_orbital_root(tgt['graph'], tgt['root'], tgt['root_addr'])
        else:
            registry = read_ui_scheduler_components(
                io.read, io.module_read, build_id=session.build_id, module_base=session.module_base,
                recheck=False,
            )
            seen: set[int] = set()
            all_settled = True
            scan_clean = True
            try:
                io._button_group_meta = {}
            except Exception:
                pass
            comps = registry['components']
            order = list(range(len(comps)))
            if (cache is not None and cache.orbital_component_index is not None
                    and 0 <= cache.orbital_component_index < len(comps)):
                idx0 = cache.orbital_component_index
                order = [idx0] + [i for i in order if i != idx0]
            for comp_idx in order:
                comp = comps[comp_idx]
                if found_orbital:
                    break
                group = _read_registered_resources_fast(io, session.module_base, comp)
                if not group['settled']:
                    all_settled = False
                    continue
                mgr = number(group['manager'])
                verified_holders = _validate_group_non_target_holders(
                    io, cache, group['resources'], _ORBITAL_HUD_APP_CLASSES, seen,
                )
                for row in _sort_resources_for_class(group['resources'], cache, 'OrbitalHudApp'):
                    res = number(row['resource'])
                    if res in seen:
                        continue
                    seen.add(res)
                    if cache is not None and verified_holders and res in verified_holders:
                        pre_cls = cache.get_resource_class(res)
                        if pre_cls is not None and pre_cls != 'OrbitalHudApp':
                            continue
                    graph = DiscoveryPacket(io, session.module_base)
                    try:
                        chain = _read_resource_chain_fast(io, session.module_base, res, number(row['node']) + 16, mgr)
                        root_addr = number(chain['root'])
                        holder_addr = number(chain['holder']) if 'holder' in chain else None
                        if cache is not None:
                            prev_root = cache.resource_roots.get(res)
                            prev_holder = cache.resource_holders.get(res)
                            if ((prev_root is not None and prev_root != root_addr)
                                    or (prev_holder is not None and holder_addr is not None and prev_holder != holder_addr)):
                                cache.invalidate_resource(res, clear_traits=True)
                            cached_cls = cache.get_resource_class(res, root_addr, holder_addr=holder_addr)
                            if cached_cls is not None and cached_cls != 'OrbitalHudApp':
                                continue
                        root = graph.from_display(root_addr, number(chain['root_owner_slot']))
                        cls = _cached_class_name(graph, root, cache)
                        if cache is not None:
                            cache.set_resource_class(res, cls, root_addr, holder_addr=holder_addr)
                    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                        raise
                    except Exception:
                        scan_clean = False
                        continue

                    if cls != 'OrbitalHudApp':
                        continue

                    found_orbital = True
                    if cache is not None:
                        cache.orbital_component_index = comp_idx
                        if all_settled and scan_clean:
                            entry = capture_hud_fast_entry(
                                io, session.module_base, registry,
                                [{
                                    'comp_idx': comp_idx, 'res': res, 'node_addr': number(row['node']),
                                    'mgr': mgr, 'expected_root': root_addr, 'expected_holder': holder_addr,
                                    'expected_cls': cls,
                                }],
                                all_settled=all_settled,
                            )
                            if entry is not None:
                                cache.hud_roots_fast['orbital'] = entry

                    _read_orbital_root(graph, root, root_addr)
                    break
    except BaseException:
        failed = True
        raise
    finally:
        packet_end = _finish_packet(session, discard_only=failed)

    if (not isinstance(packet_end, dict)
            or packet_end.get('validated') is not True
            or packet_end.get('identity_and_file_verified_at_end') is not True
            or not found_orbital):
        return None

    return OrbitalHudSnapshot(
        active=active,
        pitch_deg=pitch_deg,
        roll_deg=roll_deg,
        raw_horizon_rotation_deg=raw_rot_deg,
        heading_deg=heading_deg,
        pitch_sweet_min=pitch_sweet_min,
        pitch_sweet_max=pitch_sweet_max,
        pitch_danger_min=pitch_danger_min,
        pitch_danger_max=pitch_danger_max,
        altitude_text=altitude_text,
        altitude_ratio=altitude_ratio,
        marker_low_text=marker_low_text,
        marker_high_text=marker_high_text,
        gravity_g=gravity_g,
        landing_guide_shown=landing_guide_shown,
        landing_guide_state=landing_guide_state,
        suitable_terrain=suitable_terrain,
        landing_locked=landing_locked,
        pitch_lock_ratio=pitch_lock_ratio,
        roll_lock_ratio=roll_lock_ratio,
        landing_feedback=landing_feedback,
        rate_of_descent_shown=rate_of_descent_shown,
        rate_of_descent_danger=rate_of_descent_danger,
        spectrometer_shown=spectrometer_shown,
        spectrometer_sweep_x=spectrometer_sweep_x,
        spectrometer_signals=spectrometer_signals,
        validated=True,
        elapsed_ms=packet_end.get('elapsed_ms', 0),
        request_count=io.count,
        fast_attitude=bool(fast_attitude),
    )


def orbital_is_level(snap: OrbitalHudSnapshot | None, *, level_tol: float = 2.5) -> bool:
    """Return True when both pitch and roll are within the level tolerance."""
    if snap is None or snap.pitch_deg is None or snap.roll_deg is None:
        return False
    return abs(snap.pitch_deg) <= level_tol and abs(snap.roll_deg) <= level_tol


def format_pitch_korean(pitch_deg: float | None, *, level_tol: float = 2.5) -> str | None:
    if pitch_deg is None:
        return None
    if abs(pitch_deg) <= level_tol:
        return _pick('기수 수평', 'Nose level')
    deg_i = max(1, int(round(abs(pitch_deg))))
    deg_txt = _format_degrees(deg_i)
    return (
        _t('기수 수평 위 {}', 'Nose {} above horizon', deg_txt)
        if pitch_deg > 0
        else _t('기수 수평 아래 {}', 'Nose {} below horizon', deg_txt)
    )


def format_roll_korean(roll_deg: float | None, *, level_tol: float = 2.5) -> str | None:
    if roll_deg is None:
        return None
    if abs(roll_deg) <= level_tol:
        return _pick('롤 수평', 'Roll level')
    deg_i = max(1, int(round(abs(roll_deg))))
    deg_txt = _format_degrees(deg_i)
    if _is_korean():
        side = '왼쪽으로' if roll_deg > 0.0 else '오른쪽으로'
        if abs(roll_deg) > 90.0:
            return f'기체 뒤집힘 {side} 롤 {deg_txt}'
        return f'롤 {side} {deg_txt}'
    side_en = 'left' if roll_deg > 0.0 else 'right'
    if abs(roll_deg) > 90.0:
        return f'Inverted, roll {side_en} {deg_txt}'
    return f'Roll {side_en} {deg_txt}'


def format_heading_korean(heading_deg: float | None) -> str | None:
    if heading_deg is None:
        return None
    hdg = int(round(heading_deg)) % 360
    if _is_korean():
        cardinal = {0: ' 북쪽', 90: ' 동쪽', 180: ' 남쪽', 270: ' 서쪽'}.get(hdg, '')
        return f'방위 {hdg}도{cardinal}'
    cardinal_en = {0: ' north', 90: ' east', 180: ' south', 270: ' west'}.get(hdg, '')
    return f'Heading {_format_degrees(hdg)}{cardinal_en}'


def _format_orbital_altitude_m(altitude_m: float) -> str:
    if altitude_m >= 1_000_000.0:
        return _t('고도 {:.2f}Mm', 'Altitude {:.2f}Mm', altitude_m / 1_000_000.0)
    if altitude_m >= 1000.0:
        return _t('고도 {:.1f}km', 'Altitude {:.1f}km', altitude_m / 1000.0)
    return _t('고도 {}m', 'Altitude {}m', int(round(altitude_m)))


def format_orbital_hud(
    snap: OrbitalHudSnapshot | None,
    *,
    body_name: str | None = None,
    altitude_m: float | None = None,
    heading_deg: float | None = None,
    mass_locked: bool | None = None,
    glide_mode: bool = False,
    supercruise: bool = False,
) -> str:
    """Format a concise bilingual planetary attitude, altitude, gravity, and landing-guide briefing."""
    has_alt = isinstance(altitude_m, (int, float)) and math.isfinite(altitude_m)
    has_hdg = isinstance(heading_deg, (int, float)) and math.isfinite(heading_deg)
    if snap is None or not snap.active:
        if has_alt:
            fb_parts: list[str] = []
            if body_name:
                fb_parts.append(body_name)
            if glide_mode:
                fb_parts.append(_pick('글라이드 중', 'Gliding'))
            elif supercruise:
                fb_parts.append(_pick('궤도 크루즈', 'Orbital cruise'))
            fb_parts.append(_format_orbital_altitude_m(float(altitude_m)))
            if has_hdg:
                hdg_fb = format_heading_korean(float(heading_deg))
                if hdg_fb:
                    fb_parts.append(hdg_fb)
            if mass_locked is True:
                fb_parts.append(_pick('질량 잠금', 'Mass locked'))
            if snap is None:
                fb_parts.append(_pick('자세 HUD 일시 미수신', 'Attitude HUD temporarily unavailable'))
            else:
                fb_parts.append(_pick('행성 지평선 HUD 미활성', 'Orbital HUD inactive'))
            return ', '.join(fb_parts)
        inactive_msg = _pick(
            '행성 지평선 HUD가 활성화되어 있지 않습니다.',
            'Orbital HUD is not active.',
        )
        if body_name:
            return f'{body_name}, {inactive_msg}'
        return inactive_msg

    parts: list[str] = []
    if body_name:
        parts.append(body_name)
    if glide_mode:
        parts.append(_pick('글라이드 중', 'Gliding'))
    elif supercruise:
        parts.append(_pick('궤도 크루즈', 'Orbital cruise'))
    if snap.gravity_g is not None:
        g_str = _t('중력 {:.2f}G', 'Gravity {:.2f}G', snap.gravity_g)
        if snap.gravity_g >= 1.5:
            g_str += _pick(' 고중력 주의', ', high gravity caution')
        parts.append(g_str)

    if snap.altitude_text:
        parts.append(_t('고도 {}', 'Altitude {}', snap.altitude_text))
    elif has_alt:
        parts.append(_format_orbital_altitude_m(float(altitude_m)))

    if orbital_is_level(snap):
        parts.append(_pick('완전 수평', 'Level'))
    else:
        pitch_txt = format_pitch_korean(snap.pitch_deg)
        roll_txt = format_roll_korean(snap.roll_deg)
        if pitch_txt:
            parts.append(pitch_txt)
        if roll_txt:
            parts.append(roll_txt)

    eff_hdg = snap.heading_deg if snap.heading_deg is not None else (float(heading_deg) if has_hdg else None)
    hdg_txt = format_heading_korean(eff_hdg)
    if hdg_txt:
        parts.append(hdg_txt)

    if mass_locked is True:
        parts.append(_pick('질량 잠금', 'Mass locked'))

    if snap.landing_guide_shown:
        fb = snap.landing_feedback.strip() if isinstance(snap.landing_feedback, str) else ''
        if fb:
            parts.append(fb)
        else:
            st = snap.landing_guide_state
            if st == 1 or (snap.suitable_terrain and snap.landing_locked):
                parts.append(_pick('착륙 가능 지형 수평 정렬 완료', 'Suitable terrain, level aligned'))
            elif st == 2:
                parts.append(_pick('착륙 불가 기울기 과다', 'Unsuitable, attitude too steep'))
            elif st == 3 or not snap.suitable_terrain:
                parts.append(_pick('착륙 불가 지형', 'Unsuitable terrain'))
            elif st == 4:
                parts.append(_pick('착륙 불가 속도 과다', 'Unsuitable, speed too fast'))
            elif st == 5:
                parts.append(_pick('착륙 완료', 'Touchdown'))

    return ', '.join(parts) if parts else _pick(
        '행성 자세 정보를 확인할 수 없습니다.',
        'Planetary attitude unavailable.',
    )
