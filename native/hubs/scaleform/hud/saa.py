"""Read-only Scaleform SaaHUDApp (Detailed Surface Scanner) HUD reader and helpers.

All slot names and geometry transforms come directly from the verified AS3 classes
inside ``SaaHUDApp`` (``Reticle``, ``TargetLine``, ``ScanSummary``, ``ScanPercentage``,
``ProbeStatus``, ``PlanetSide``, ``GravityGauge``, ``DiscoveredAndMappedBy``, ``DSSFilters``).
Never fabricates unknown states or leaks raw ``$...;`` Frontier localization tokens.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import Limits, PacketAnchorChanged, identity_key, number
from native.hubs.scaleform.constants import is_scaleform_build_supported
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.hubs.scaleform.dom import _clean_hud_text, _read_text_ref
from native.hubs.scaleform.hud._fast_root import (
    _batch_fields,
    _batch_refs,
    capture_hud_fast_entry,
    validate_hud_roots_fast,
)
from native.hubs.scaleform.hud.compass_math import _DISPLAY_GEOM_PTR_OFFSET
from native.hubs.scaleform.memory import (
    _AS3_USER_LIMIT,
    _cached_class_name,
    _read_field_fast,
    _read_reference_fast,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.resources import (
    _finish_packet,
    _read_registered_resources_fast,
    _read_resource_chain_fast,
    _sort_resources_for_class,
    _validate_group_non_target_holders,
)
from native.hubs.scaleform.scheduler_discovery import read_ui_scheduler_components
from native.hubs.scaleform.watch_reads import ModuleWatchReads

_SAA_HUD_APP_CLASSES = frozenset({'SaaHUDApp'})
_TICK_SPECS: tuple[tuple[str, float], ...] = (
    ('tick30', 30.0),
    ('tick60', 60.0),
    ('tick90', 90.0),
    ('tick120', 120.0),
    ('tick150', 150.0),
    ('tick180', 180.0),
)
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_TOKEN_ONLY_RE = re.compile(r'^\$[A-Za-z0-9_:=#%\s.-]+;$')
_NUMBER_RE = re.compile(r'-?\d+(?:\.\d+)?')
_INT_RE = re.compile(r'\d+')

_STATUS_TOKEN_MAP: tuple[tuple[tuple[str, ...], str], ...] = (
    (('out_of_ammo', 'out of ammo', '탄약', '프로브 소진', '프로브 없음'), 'out_of_ammo'),
    (('too_close', 'too close', '너무 가까', '근접'), 'too_close'),
    (('outofrange', 'out of range', '사거리', '범위 밖'), 'out_of_range'),
    (('too_fast', 'too fast', '너무 빠', '속도 초과'), 'too_fast'),
    (('reloading', '재장전'), 'reloading'),
)


def _heap(ptr: int) -> bool:
    return (ptr & 7) == 0 and 0x10000 <= ptr < _AS3_USER_LIMIT


def _clean_text_safe(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    stripped = _HTML_TAG_RE.sub('', raw).strip()
    if not stripped:
        return None
    cleaned = _clean_hud_text(stripped)
    if not cleaned:
        return None
    cleaned = cleaned.strip()
    if not cleaned or _TOKEN_ONLY_RE.match(cleaned) or ('$' in cleaned and ';' in cleaned):
        return None
    return cleaned


def _parse_int_from_text(raw: str | None) -> int | None:
    if not isinstance(raw, str):
        return None
    m = _INT_RE.search(raw)
    if m is None:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def classify_saa_status_text(raw: str | None) -> str:
    """Classify a ProbeStatus status TextField into a canonical key without leaking tokens."""
    if not isinstance(raw, str):
        return ''
    text = _HTML_TAG_RE.sub('', raw).strip()
    if not text:
        return ''
    low = text.casefold()
    for needles, kind in _STATUS_TOKEN_MAP:
        if any(needle in low for needle in needles):
            return kind
    return 'unknown'


def classify_saa_angle_text(raw: str | None) -> tuple[str, float | None]:
    """Classify Reticle.angleReadout into ``(kind, angle_deg)`` without leaking raw tokens."""
    if not isinstance(raw, str):
        return ('none', None)
    text = _HTML_TAG_RE.sub('', raw).strip()
    if not text:
        return ('none', None)
    low = text.casefold()
    if 'saa_ring' in low or low in ('ring', '고리', '링'):
        return ('ring', None)
    if 'saa_miss' in low or low in ('miss', '빗나감', '미스', '빗나감!'):
        return ('miss', None)
    m = _NUMBER_RE.search(text)
    if m is not None:
        try:
            val = float(m.group(0))
        except ValueError:
            val = math.nan
        if math.isfinite(val) and 0.0 <= val <= 180.0:
            return ('angle', round(val, 2))
    return ('none', None)


def _normalize_ticks(ticks: tuple[tuple[float, float], ...]) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for deg, dist in ticks:
        if (
            isinstance(deg, (int, float))
            and isinstance(dist, (int, float))
            and not isinstance(deg, bool)
            and not isinstance(dist, bool)
            and math.isfinite(deg)
            and math.isfinite(dist)
            and deg > 0.0
            and dist > 0.0
        ):
            pts.append((float(deg), abs(float(dist))))
    pts.sort(key=lambda item: item[0])
    out: list[tuple[float, float]] = []
    for deg, dist in pts:
        if out and (deg <= out[-1][0] or dist <= out[-1][1]):
            continue
        out.append((deg, dist))
    return out


def interpolate_incidence_deg(
    dist_px: float,
    ticks: tuple[tuple[float, float], ...],
) -> float | None:
    """Estimate planetary incidence angle (degrees 0..180) from dot pixel distance and ticks."""
    if isinstance(dist_px, bool) or not isinstance(dist_px, (int, float)) or not math.isfinite(dist_px):
        return None
    d = abs(float(dist_px))
    if d == 0.0:
        return 0.0
    pts = _normalize_ticks(ticks)
    if not pts:
        return None
    prev_deg, prev_d = 0.0, 0.0
    for deg, tick_d in pts:
        if d <= tick_d:
            span = tick_d - prev_d
            if span <= 1e-9:
                return deg
            ratio = (d - prev_d) / span
            return round(prev_deg + ratio * (deg - prev_deg), 2)
        prev_deg, prev_d = deg, tick_d
    # Clamp at highest verified tick (typically 180 deg) so we never overshoot the antipode.
    return round(min(180.0, prev_deg), 2)


def extrapolate_incidence_deg(
    dist_px: float,
    ticks: tuple[tuple[float, float], ...],
) -> float | None:
    """Like ``interpolate_incidence_deg``, but extrapolates linearly past the outer tick."""
    if isinstance(dist_px, bool) or not isinstance(dist_px, (int, float)) or not math.isfinite(dist_px):
        return None
    d = abs(float(dist_px))
    if d == 0.0:
        return 0.0
    pts = _normalize_ticks(ticks)
    if not pts:
        return None
    prev_deg, prev_d = 0.0, 0.0
    for deg, tick_d in pts:
        if d <= tick_d:
            span = tick_d - prev_d
            if span <= 1e-9:
                return deg
            ratio = (d - prev_d) / span
            return round(prev_deg + ratio * (deg - prev_deg), 2)
        prev_deg, prev_d = deg, tick_d
    # Extrapolate using the outermost segment slope so outer-ring steering never freezes at 180 deg.
    if len(pts) >= 2:
        p0_deg, p0_d = pts[-2]
        p1_deg, p1_d = pts[-1]
    else:
        p0_deg, p0_d = 0.0, 0.0
        p1_deg, p1_d = pts[-1]
    span = p1_d - p0_d
    if span <= 1e-9:
        return round(min(360.0, p1_deg), 2)
    slope = (p1_deg - p0_deg) / span
    return round(min(360.0, p1_deg + (d - p1_d) * slope), 2)


def interpolate_angle_to_px(
    angle_deg: float,
    ticks: tuple[tuple[float, float], ...],
) -> float | None:
    """Convert planetary incidence angle (degrees 0..180) to screen pixel radius via ticks."""
    if isinstance(angle_deg, bool) or not isinstance(angle_deg, (int, float)) or not math.isfinite(angle_deg):
        return None
    ang = max(0.0, min(180.0, float(angle_deg)))
    if ang == 0.0:
        return 0.0
    pts = _normalize_ticks(ticks)
    if not pts:
        return None
    prev_deg, prev_d = 0.0, 0.0
    for deg, tick_d in pts:
        if ang <= deg:
            span = deg - prev_deg
            if span <= 1e-9:
                return tick_d
            ratio = (ang - prev_deg) / span
            return round(prev_d + ratio * (tick_d - prev_d), 2)
        prev_deg, prev_d = deg, tick_d
    return round(prev_d, 2)


def _read_display_xy_rot(io, ref: dict | None) -> tuple[float | None, float | None, float | None]:
    """Read DisplayObjectBase::pGeomData (X/Y twips at +0x00/+0x04, Rotation double at +0x18)."""
    if not isinstance(ref, dict):
        return (None, None, None)
    disp = ref.get('display') or ref.get('address')
    as3_addr = ref.get('as3')
    if type(disp) is not int or type(as3_addr) is not int or disp <= 0 or as3_addr <= 0:
        return (None, None, None)
    try:
        raw_ptr = io.read(disp + _DISPLAY_GEOM_PTR_OFFSET, 8, as3_addr + 0x88, disp, 0xE8)
        if not isinstance(raw_ptr, (bytes, bytearray)) or len(raw_ptr) != 8:
            return (None, None, None)
        geom_ptr = struct.unpack('<Q', raw_ptr)[0]
        if not _heap(geom_ptr):
            return (None, None, None)
        g = io.read(geom_ptr, 0x20, disp + _DISPLAY_GEOM_PTR_OFFSET, geom_ptr, 0x40)
        if not isinstance(g, (bytes, bytearray)) or len(g) < 0x20:
            return (None, None, None)
        x_tw, y_tw = struct.unpack_from('<ii', g, 0x00)
        rot = struct.unpack_from('<d', g, 0x18)[0]
        x_px = round(x_tw / 20.0, 2)
        y_px = round(y_tw / 20.0, 2)
        rot_deg = round(rot, 3) if math.isfinite(rot) and -3600.0 <= rot <= 3600.0 else None
        if not (math.isfinite(x_px) and -100000.0 <= x_px <= 100000.0):
            x_px = None
        if not (math.isfinite(y_px) and -100000.0 <= y_px <= 100000.0):
            y_px = None
        return (x_px, y_px, rot_deg)
    except (UIReadAborted, PacketAnchorChanged):
        raise
    except (NativeReadError, Exception):
        return (None, None, None)


def _read_cmdr_name(graph: DiscoveryPacket, node: dict | None, cache: UISessionCache | None) -> str | None:
    if node is None or node.get('own_visible') is not True:
        return None
    raw = _read_text_ref(graph, node, 'cmdrName', cache)
    return _clean_text_safe(raw)


@dataclass(frozen=True)
class SaaHudSnapshot:
    """Immutable snapshot of the live Detailed Surface Scanner (SaaHUDApp) screen."""

    active: bool = False
    target_name: str | None = None
    coverage_pct: int | None = None
    coverage_value_set: bool = False
    total_probes: int | None = None
    remaining_probes: int | None = None
    efficiency_target: int | None = None
    probe_state: str = 'unknown'
    status_kind: str = ''
    status_text: str | None = None
    num_impacts: int | None = None
    impacts_over_efficiency: bool = False
    planet_side: str = 'unknown'
    side_label: str | None = None
    mass_text: str | None = None
    discovered_by: str | None = None
    mapped_by: str | None = None
    active_filter: str | None = None
    angle_kind: str = 'none'
    angle_deg: float | None = None
    screen_angle_deg: float | None = None
    target_dot_visible: bool | None = None
    target_dot_x_px: float | None = None
    target_dot_y_px: float | None = None
    target_dot_dist_px: float | None = None
    tick_distances_px: tuple[tuple[float, float], ...] = ()
    validated: bool = False
    elapsed_ms: int = 0
    request_count: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            'active': self.active,
            'target_name': self.target_name,
            'coverage_pct': self.coverage_pct,
            'coverage_value_set': self.coverage_value_set,
            'total_probes': self.total_probes,
            'remaining_probes': self.remaining_probes,
            'efficiency_target': self.efficiency_target,
            'probe_state': self.probe_state,
            'status_kind': self.status_kind,
            'status_text': self.status_text,
            'num_impacts': self.num_impacts,
            'impacts_over_efficiency': self.impacts_over_efficiency,
            'planet_side': self.planet_side,
            'side_label': self.side_label,
            'mass_text': self.mass_text,
            'discovered_by': self.discovered_by,
            'mapped_by': self.mapped_by,
            'active_filter': self.active_filter,
            'angle_kind': self.angle_kind,
            'angle_deg': self.angle_deg,
            'screen_angle_deg': self.screen_angle_deg,
            'target_dot_visible': self.target_dot_visible,
            'target_dot_x_px': self.target_dot_x_px,
            'target_dot_y_px': self.target_dot_y_px,
            'target_dot_dist_px': self.target_dot_dist_px,
            'tick_distances_px': {str(int(deg)): dist for deg, dist in self.tick_distances_px},
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
        }


def _read_saa_content(
    graph: DiscoveryPacket,
    io: ModuleWatchReads,
    root: dict,
    root_addr: int,
    cache: UISessionCache | None,
) -> dict[str, Any]:
    root_node = graph.nodes.get(root_addr, {})
    if root_node.get('own_visible') is False:
        return {'active': False}
    is_open = _read_field_fast(graph, root, 'isOpen', 'boolean', cache)
    if is_open is False:
        return {'active': False}
    content = _read_reference_fast(graph, root, '_content', cache)
    if content is None:
        return {'active': False}

    content_refs = _batch_refs(
        graph,
        content,
        (
            'reticle',
            'scanSummary',
            'probeStatus',
            'planetSide',
            'gravityGauge',
            'discoveredAndMappedBy',
            'dssFilters',
        ),
        cache,
        single_fn=_read_reference_fast,
    )

    out: dict[str, Any] = {'active': True}

    # 1. Scan summary (body name + coverage percentage)
    ss = content_refs.get('scanSummary')
    if ss is not None:
        out['target_name'] = _clean_text_safe(_read_text_ref(graph, ss, 'targetName', cache))
        pct_mc = _read_reference_fast(graph, ss, 'percentage', cache)
        if pct_mc is not None:
            pct_vals = _batch_fields(
                graph,
                pct_mc,
                (('_valueSet', 'boolean'), ('_value', 'int32')),
                cache,
                single_fn=_read_field_fast,
            )
            vset = pct_vals.get('_valueSet') is True
            out['coverage_value_set'] = vset
            pval = pct_vals.get('_value')
            if type(pval) is int and 0 <= pval <= 100 and vset:
                out['coverage_pct'] = pval
            else:
                glow = _parse_int_from_text(_read_text_ref(graph, pct_mc, 'glowText', cache))
                if glow is not None and 0 <= glow <= 100:
                    out['coverage_pct'] = glow
                elif type(pval) is int and 0 <= pval <= 100:
                    out['coverage_pct'] = pval

    # 2. Probe status (ammo, reload/block warnings, efficiency target, impact count)
    ps = content_refs.get('probeStatus')
    if ps is not None:
        ps_vals = _batch_fields(
            graph,
            ps,
            (
                ('_totalNumProbes', 'int32'),
                ('_numProbesRemaining', 'int32'),
                ('_efficiencyTarget', 'int32'),
            ),
            cache,
            single_fn=_read_field_fast,
        )
        t_p = ps_vals.get('_totalNumProbes')
        r_p = ps_vals.get('_numProbesRemaining')
        e_p = ps_vals.get('_efficiencyTarget')
        if type(t_p) is int and t_p >= 0:
            out['total_probes'] = t_p
        if type(r_p) is int and r_p >= 0:
            out['remaining_probes'] = r_p
        if type(e_p) is int and e_p >= 0:
            out['efficiency_target'] = e_p

        ps_refs = _batch_refs(
            graph,
            ps,
            ('count', ('status', True), ('numImpacts', True), ('numImpactsRed', True)),
            cache,
            single_fn=_read_reference_fast,
        )
        cnt_mc = ps_refs.get('count')
        st_tf = ps_refs.get('status')
        raw_status = _read_text_ref(graph, ps, 'status', cache) if (st_tf is not None and st_tf.get('own_visible') is True) else None
        status_kind = classify_saa_status_text(raw_status)
        out['status_kind'] = status_kind
        out['status_text'] = _clean_text_safe(raw_status)
        if cnt_mc is not None and cnt_mc.get('own_visible') is True:
            out['probe_state'] = 'ready'
        elif st_tf is not None and st_tf.get('own_visible') is True:
            out['probe_state'] = 'reloading' if status_kind == 'reloading' else 'blocked'

        ni_red = ps_refs.get('numImpactsRed')
        ni_norm = ps_refs.get('numImpacts')
        if ni_red is not None and ni_red.get('own_visible') is True:
            ni_txt = _read_text_ref(graph, ps, 'numImpactsRed', cache)
            out['num_impacts'] = _parse_int_from_text(ni_txt)
            out['impacts_over_efficiency'] = True
        elif ni_norm is not None and ni_norm.get('own_visible') is True:
            ni_txt = _read_text_ref(graph, ps, 'numImpacts', cache)
            ni_val = _parse_int_from_text(ni_txt)
            out['num_impacts'] = ni_val
            if ni_val is not None and type(e_p) is int and e_p > 0:
                out['impacts_over_efficiency'] = ni_val > e_p

    # 3. Reticle (direction angle, targetDot x/y, tickScreenDistances, angleReadout)
    ret = content_refs.get('reticle')
    if ret is not None:
        raw_angle = _read_text_ref(graph, ret, 'angleReadout', cache)
        angle_kind, angle_deg = classify_saa_angle_text(raw_angle)
        out['angle_kind'] = angle_kind
        out['angle_deg'] = angle_deg

        ret_refs = _batch_refs(
            graph,
            ret,
            ('direction', 'targetDot', 'targetLine'),
            cache,
            single_fn=_read_reference_fast,
        )
        dir_ref = ret_refs.get('direction')
        if dir_ref is not None:
            _dx, _dy, dir_rot = _read_display_xy_rot(io, dir_ref)
            if dir_rot is not None:
                out['screen_angle_deg'] = round((dir_rot + 90.0) % 360.0, 2)

        dot_ref = ret_refs.get('targetDot')
        if dot_ref is not None:
            dot_vis = dot_ref.get('own_visible')
            if isinstance(dot_vis, bool):
                out['target_dot_visible'] = dot_vis
            dot_x, dot_y, _dot_rot = _read_display_xy_rot(io, dot_ref)
            out['target_dot_x_px'] = dot_x
            out['target_dot_y_px'] = dot_y
            if dot_x is not None and dot_y is not None:
                out['target_dot_dist_px'] = round(math.hypot(dot_x, dot_y), 2)

        tline = ret_refs.get('targetLine')
        if tline is not None:
            tick_refs = _batch_refs(
                graph,
                tline,
                tuple(name for name, _deg in _TICK_SPECS),
                cache,
                single_fn=_read_reference_fast,
            )
            ticks: list[tuple[float, float]] = []
            for tname, tdeg in _TICK_SPECS:
                tnode = tick_refs.get(tname)
                if tnode is None:
                    continue
                tx, _ty, _trot = _read_display_xy_rot(io, tnode)
                if tx is not None and abs(tx) > 0.0:
                    ticks.append((tdeg, round(abs(tx), 2)))
            out['tick_distances_px'] = tuple(ticks)

    # 4. Planet side (Front / Back view)
    side = content_refs.get('planetSide')
    if side is not None:
        side_refs = _batch_refs(
            graph,
            side,
            ('frontViewIcon', 'backViewIcon'),
            cache,
            single_fn=_read_reference_fast,
        )
        f_icon = side_refs.get('frontViewIcon')
        b_icon = side_refs.get('backViewIcon')
        if b_icon is not None and b_icon.get('own_visible') is True:
            out['planet_side'] = 'back'
        elif f_icon is not None and f_icon.get('own_visible') is True:
            out['planet_side'] = 'front'
        out['side_label'] = _clean_text_safe(_read_text_ref(graph, side, 'sideLabel', cache))

    # 5. Gravity / mass gauge
    gg = content_refs.get('gravityGauge')
    if gg is not None:
        out['mass_text'] = _clean_text_safe(_read_text_ref(graph, gg, 'massText', cache))

    # 6. Discovered & mapped credits
    dm = content_refs.get('discoveredAndMappedBy')
    if dm is not None:
        dm_refs = _batch_refs(graph, dm, ('discoveredBy', 'mappedBy'), cache, single_fn=_read_reference_fast)
        out['discovered_by'] = _read_cmdr_name(graph, dm_refs.get('discoveredBy'), cache)
        out['mapped_by'] = _read_cmdr_name(graph, dm_refs.get('mappedBy'), cache)

    # 7. DSS surface signal / biological genus filter (visible after mapping if signals exist)
    flt = content_refs.get('dssFilters')
    if flt is not None and flt.get('own_visible') is True:
        out['active_filter'] = _clean_text_safe(_read_text_ref(graph, flt, 'filterName', cache))

    return out


def read_saa_hud(
    session,
    *,
    game: dict | None = None,
    cache: UISessionCache | None = None,
    limits: Limits | None = None,
) -> SaaHudSnapshot | None:
    """Read live Detailed Surface Scanner HUD state from ``SaaHUDApp`` (read-only)."""
    if game is not None and identity_key(session.game) != identity_key(game):
        raise ValueError('scaleform_saa_hud_identity_mismatch')
    if not is_scaleform_build_supported(session.build_id):
        return None
    if getattr(session, 'packet_id', None) is not None:
        return None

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

    found_saa = False
    payload: dict[str, Any] = {'active': False}
    packet_end = None
    failed = False
    try:
        fast_hit = validate_hud_roots_fast(
            io,
            session.module_base,
            cache,
            'saa',
            read_chain_fn=_read_resource_chain_fast,
            class_name_fn=_cached_class_name,
            packet_cls=DiscoveryPacket,
        )
        if fast_hit is not None and fast_hit['targets']:
            tgt = fast_hit['targets'][0]
            found_saa = True
            payload = _read_saa_content(tgt['graph'], io, tgt['root'], tgt['root_addr'], cache)
        else:
            registry = read_ui_scheduler_components(
                io.read,
                io.module_read,
                build_id=session.build_id,
                module_base=session.module_base,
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
            for comp_idx, comp in enumerate(comps):
                if found_saa:
                    break
                group = _read_registered_resources_fast(io, session.module_base, comp)
                if not group['settled']:
                    all_settled = False
                    continue
                mgr = number(group['manager'])
                verified_holders = _validate_group_non_target_holders(
                    io, cache, group['resources'], _SAA_HUD_APP_CLASSES, seen,
                )
                for row in _sort_resources_for_class(group['resources'], cache, 'SaaHUDApp'):
                    res = number(row['resource'])
                    if res in seen:
                        continue
                    seen.add(res)
                    if cache is not None and verified_holders and res in verified_holders:
                        pre_cls = cache.get_resource_class(res)
                        if pre_cls is not None and pre_cls != 'SaaHUDApp':
                            continue
                    graph = DiscoveryPacket(io, session.module_base)
                    try:
                        chain = _read_resource_chain_fast(
                            io, session.module_base, res, number(row['node']) + 16, mgr,
                        )
                        root_addr = number(chain['root'])
                        holder_addr = number(chain['holder']) if 'holder' in chain else None
                        if cache is not None:
                            prev_root = cache.resource_roots.get(res)
                            prev_holder = cache.resource_holders.get(res)
                            if (
                                (prev_root is not None and prev_root != root_addr)
                                or (prev_holder is not None and holder_addr is not None and prev_holder != holder_addr)
                            ):
                                cache.invalidate_resource(res, clear_traits=True)
                            cached_cls = cache.get_resource_class(res, root_addr, holder_addr=holder_addr)
                            if cached_cls is not None and cached_cls != 'SaaHUDApp':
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
                    if cls != 'SaaHUDApp':
                        continue
                    found_saa = True
                    if cache is not None and all_settled and scan_clean:
                        entry = capture_hud_fast_entry(
                            io,
                            session.module_base,
                            registry,
                            [{
                                'comp_idx': comp_idx,
                                'res': res,
                                'node_addr': number(row['node']),
                                'mgr': mgr,
                                'expected_root': root_addr,
                                'expected_holder': holder_addr,
                                'expected_cls': cls,
                            }],
                            all_settled=all_settled,
                        )
                        if entry is not None:
                            cache.hud_roots_fast['saa'] = entry
                    payload = _read_saa_content(graph, io, root, root_addr, cache)
                    break
    except (PacketAnchorChanged, UIReadAborted):
        failed = True
        return None
    except BaseException:
        failed = True
        raise
    finally:
        packet_end = _finish_packet(session, discard_only=failed)

    if (
        not isinstance(packet_end, dict)
        or packet_end.get('validated') is not True
        or not found_saa
    ):
        return None
    if 'identity_and_file_verified_at_end' in packet_end and packet_end.get('identity_and_file_verified_at_end') is not True:
        return None

    return SaaHudSnapshot(
        active=bool(payload.get('active', False)),
        target_name=payload.get('target_name'),
        coverage_pct=payload.get('coverage_pct'),
        coverage_value_set=bool(payload.get('coverage_value_set', False)),
        total_probes=payload.get('total_probes'),
        remaining_probes=payload.get('remaining_probes'),
        efficiency_target=payload.get('efficiency_target'),
        probe_state=payload.get('probe_state', 'unknown'),
        status_kind=payload.get('status_kind', ''),
        status_text=payload.get('status_text'),
        num_impacts=payload.get('num_impacts'),
        impacts_over_efficiency=bool(payload.get('impacts_over_efficiency', False)),
        planet_side=payload.get('planet_side', 'unknown'),
        side_label=payload.get('side_label'),
        mass_text=payload.get('mass_text'),
        discovered_by=payload.get('discovered_by'),
        mapped_by=payload.get('mapped_by'),
        active_filter=payload.get('active_filter'),
        angle_kind=payload.get('angle_kind', 'none'),
        angle_deg=payload.get('angle_deg'),
        screen_angle_deg=payload.get('screen_angle_deg'),
        target_dot_visible=payload.get('target_dot_visible'),
        target_dot_x_px=payload.get('target_dot_x_px'),
        target_dot_y_px=payload.get('target_dot_y_px'),
        target_dot_dist_px=payload.get('target_dot_dist_px'),
        tick_distances_px=tuple(payload.get('tick_distances_px') or ()),
        validated=True,
        elapsed_ms=int(packet_end.get('elapsed_ms', 0) or 0),
        request_count=int(io.count),
    )


__all__ = [
    'SaaHudSnapshot',
    'classify_saa_angle_text',
    'classify_saa_status_text',
    'extrapolate_incidence_deg',
    'interpolate_angle_to_px',
    'interpolate_incidence_deg',
    'read_saa_hud',
]
