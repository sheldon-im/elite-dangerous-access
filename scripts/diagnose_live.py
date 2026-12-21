"""Pure read-only contributor diagnostic snapshot tool for EliteDangerousAccess.

Reuses the repository's existing read-only native collector, BuildProfile
loader, feature-support registry, and runtime hubs to inspect:
  - Game EXE SHA-256 build ID, bundled BuildProfile status, and feature flags
  - Optional 1-shot live snapshots: ship state, Scaleform focus, data flow, UI root
  - Recent diagnostic/error records from observations.jsonl

Strictly read-only: performs zero memory writes, zero DLL injection, zero
synthetic input, and zero game archive extraction. Personal Windows user paths
are redacted from output so reports are safe to share in issue discussions.
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from dataclasses import asdict, is_dataclass
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / 'src'
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from elite_access.product_provider import ProductContext
from elite_access.ui.collector_loader import _resolve_collector_binary
from elite_access.ui.reader import _DefaultScaleformReader
from elite_access.windows import processes
from native.build_profiles import (
    BUNDLED_PROFILES_DIR,
    BuildProfileError,
    is_valid_build_id,
    load_build_profile,
    load_build_profile_from_file,
)
from native.build_support import FEATURES, supported_features
from native.scaleform import format_ui_focus
from native.ui_root import format_ui_root_context_summary

VALID_SECTIONS: tuple[str, ...] = ('build', 'focus', 'ship', 'data', 'ui_root', 'logs')
_DIAG_KIND_RE = re.compile(
    r'(?:error|fail|reject|timeout|unlabelled|abort|unsupported|stall|drop|warn)',
    re.IGNORECASE,
)
_DIAG_REASON_RE = re.compile(
    r'(?:fail|error|denied|unsupported|timeout|absent|reject|mismatch)',
    re.IGNORECASE,
)
_USER_PATH_RE = re.compile(
    r'([A-Za-z]:)([\\/]+)Users([\\/]+)'
    r'(?:'
    r'(?!(?:<user>|<name>|example|test)(?=[\\/]))'
    r'[^\\/"\'<>\r\n|;,:=()\[\]{}]+?(?=\3)'
    r'|'
    r'(?!(?:<user>|<name>|example|test)(?:$|[\s\\/"\'<>\r\n|;,\)\]\}]))'
    r'[^\s\\/"\'<>\r\n|;,\)\]\}]+'
    r')',
    re.IGNORECASE,
)
_UI_ROOT_VIEW_ATTRS: tuple[str, ...] = (
    'main_menu',
    'station_menu',
    'outfitting',
    'mission_board',
    'external_panel',
    'role_panel',
    'map_ui',
    'codex',
    'player_data',
    'audio_player',
)


def sanitize_text(text: str) -> str:
    """Redact personal Windows user directory names before displaying or logging."""
    return _USER_PATH_RE.sub(lambda m: f'{m.group(1)}{m.group(2)}Users{m.group(3)}<user>', text)


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, list):
        return [_sanitize_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return [_sanitize_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _sanitize_obj(v) for k, v in obj.items()}
    return obj


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _parse_sections(raw: str) -> set[str]:
    items = [part.strip().lower() for part in raw.split(',') if part.strip()]
    if not items:
        raise ValueError('At least one section is required.')
    unknown = [name for name in items if name not in VALID_SECTIONS]
    if unknown:
        valid_str = ', '.join(VALID_SECTIONS)
        raise ValueError(f'Unknown section(s): {", ".join(unknown)}. Valid sections: {valid_str}')
    return set(items)


def _list_bundled_profiles(profiles_dir: Path | None = None) -> list[dict[str, Any]]:
    target = BUNDLED_PROFILES_DIR if profiles_dir is None else profiles_dir
    if not target.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(target.glob('*.json')):
        try:
            prof = load_build_profile_from_file(path)
            out.append({
                'build_id': prof.build_id,
                'game_version': prof.game_version,
                'schema_version': prof.schema_version,
                'valid': True,
            })
        except (BuildProfileError, OSError) as exc:
            out.append({
                'file': path.name,
                'valid': False,
                'error': sanitize_text(str(exc)),
            })
    return out


def inspect_build_section(
    project: Path,
    *,
    build_id: str | None,
    game_identity: dict[str, Any] | None,
    profiles_dir: Path | None = None,
    build_error: str | None = None,
) -> dict[str, Any]:
    """Summarize collector readiness, game process identity, and BuildProfile support."""
    bundled = _list_bundled_profiles(profiles_dir)
    profile = None
    if build_id and is_valid_build_id(build_id):
        profile = load_build_profile(build_id, bundled_dir=profiles_dir)
    supported = supported_features(build_id)
    feature_map = {feat: (feat in supported) for feat in FEATURES}

    collector_info: dict[str, Any]
    try:
        collector_path, collector_sha = _resolve_collector_binary(project)
        collector_info = {
            'collector_ready': True,
            'collector_name': collector_path.name,
            'collector_sha256_prefix': collector_sha[:12],
        }
    except Exception as exc:
        collector_info = {
            'collector_ready': False,
            'collector_error': sanitize_text(str(exc)),
            'collector_hint': 'Build with ./native/build.ps1 -Test',
        }

    exe_name = Path(game_identity['path']).name if game_identity and game_identity.get('path') else None
    result: dict[str, Any] = {
        'attached': game_identity is not None,
        'pid': game_identity.get('pid') if game_identity else None,
        'exe_name': exe_name,
        'build_id': build_id,
        'profile_loaded': profile is not None,
        'profile_game_version': profile.game_version if profile is not None else None,
        'bundled_profiles': bundled,
        'supported_features': feature_map,
        **collector_info,
    }
    if build_error:
        result['build_error'] = sanitize_text(build_error)
    return result


def _find_latest_observations(project: Path) -> Path | None:
    sessions_dir = project / 'runtime' / 'sessions'
    try:
        if not sessions_dir.is_dir():
            return None
        candidates = list(sessions_dir.rglob('observations.jsonl'))
    except OSError:
        return None
    best_path: Path | None = None
    best_mtime: float = -1.0
    for candidate in candidates:
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue
        if best_path is None or mtime > best_mtime:
            best_path = candidate
            best_mtime = mtime
    return best_path


def _is_diagnostic_record(record: dict[str, Any]) -> bool:
    kind = str(record.get('kind') or '')
    if _DIAG_KIND_RE.search(kind):
        return True
    payload = record.get('payload')
    if isinstance(payload, dict):
        if payload.get('error') or payload.get('last_error'):
            return True
        reason = payload.get('reason')
        if isinstance(reason, str) and _DIAG_REASON_RE.search(reason):
            return True
    return False


def summarize_observations_log(
    project: Path,
    *,
    log_path: Path | None = None,
    tail: int = 15,
) -> dict[str, Any]:
    """Stream observations.jsonl and summarize recent diagnostic/error entries."""
    target = log_path if log_path is not None else _find_latest_observations(project)
    if target is None:
        return {'available': False, 'reason': 'no_observations_log_found'}
    try:
        if not target.is_file():
            return {
                'available': False,
                'reason': 'observations_log_missing',
                'path': sanitize_text(str(target)),
            }
    except OSError as exc:
        return {
            'available': False,
            'reason': 'observations_log_unreadable',
            'path': sanitize_text(str(target)),
            'error': sanitize_text(str(exc)),
        }

    total_records = 0
    malformed_lines = 0
    build_ids: list[str] = []
    seen_builds: set[str] = set()
    latest_observed_at: str | None = None
    diag_counts: Counter[str] = Counter()
    recent_diag: deque[dict[str, Any]] = deque(maxlen=max(0, int(tail)))

    try:
        with target.open('r', encoding='utf-8', errors='replace') as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if not isinstance(record, dict):
                    malformed_lines += 1
                    continue
                total_records += 1
                bid = record.get('build_id')
                if isinstance(bid, str) and bid and bid not in seen_builds:
                    seen_builds.add(bid)
                    build_ids.append(bid)
                obs_at = record.get('observed_at')
                if isinstance(obs_at, str) and obs_at:
                    latest_observed_at = obs_at
                if _is_diagnostic_record(record):
                    kind = str(record.get('kind') or 'unknown')
                    diag_counts[kind] += 1
                    payload = record.get('payload') if isinstance(record.get('payload'), dict) else {}
                    compact_payload: dict[str, Any] = {}
                    for key in ('reason', 'error', 'last_error', 'text', 'class_path', 'screen_kind', 'control_name'):
                        if key in payload and payload[key] is not None:
                            compact_payload[key] = _sanitize_obj(payload[key])
                    recent_diag.append({
                        'seq': record.get('seq'),
                        'observed_at': obs_at,
                        'source': record.get('source'),
                        'kind': kind,
                        'payload': compact_payload,
                    })
    except OSError as exc:
        return {
            'available': False,
            'reason': 'observations_log_unreadable',
            'path': sanitize_text(str(target)),
            'error': sanitize_text(str(exc)),
        }

    return {
        'available': True,
        'log_name': target.name,
        'log_path': sanitize_text(str(target)),
        'total_records': total_records,
        'malformed_lines': malformed_lines,
        'build_ids': build_ids,
        'latest_observed_at': latest_observed_at,
        'diagnostic_counts': dict(diag_counts.most_common()),
        'recent_diagnostics': list(recent_diag),
    }


def _summarize_status(status: Any) -> dict[str, Any] | None:
    if status is None:
        return None
    fields = (
        'flags',
        'flags2',
        'gui_focus',
        'altitude',
        'heading',
        'latitude',
        'longitude',
        'pips',
        'fuel_main',
        'fuel_reservoir',
        'cargo',
        'legal_state',
        'balance',
    )
    out: dict[str, Any] = {}
    for key in fields:
        val = getattr(status, key, None)
        if val is not None:
            out[key] = _sanitize_obj(val)
    return out


def _summarize_ship_snapshot(ship_snap: Any) -> dict[str, Any]:
    engine = getattr(ship_snap, 'engine', None)
    physics = getattr(ship_snap, 'physics', None)
    heat = getattr(ship_snap, 'heat', None)
    fuel = getattr(ship_snap, 'fuel', None)
    defence = getattr(ship_snap, 'defence', None)
    fsd = getattr(ship_snap, 'fsd', None)
    cargo = getattr(ship_snap, 'cargo', None)
    nav_target = getattr(ship_snap, 'nav_target', None)
    components = getattr(ship_snap, 'active_components', None)

    speed_m_s = getattr(ship_snap, 'best_speed_m_s', None)
    if speed_m_s is None:
        speed_m_s = getattr(engine, 'speed_m_s', None)
    if speed_m_s is None:
        speed_m_s = getattr(physics, 'speed_m_s', None)

    return _sanitize_obj({
        'status': _summarize_status(getattr(ship_snap, 'status', None)),
        'speed_m_s': speed_m_s,
        'throttle_ratio': getattr(engine, 'throttle_ratio', None),
        'heat_percent': getattr(heat, 'heat_percent', None),
        'overheating': getattr(heat, 'overheating', None),
        'fuel_main': getattr(fuel, 'main_current', None),
        'fuel_main_capacity': getattr(fuel, 'main_capacity', None),
        'fuel_reservoir': getattr(fuel, 'reservoir_current', None),
        'hull_ratio': getattr(defence, 'hull_ratio', None),
        'shield_ratio': getattr(defence, 'shield_ratio', None),
        'shields_up': getattr(defence, 'shields_up', None),
        'fsd_state': getattr(fsd, 'state_name', None),
        'cargo_used': getattr(cargo, 'used', None),
        'cargo_capacity': getattr(cargo, 'capacity', None),
        'nav_target_name': getattr(nav_target, 'target_name', None),
        'nav_target_distance_m': getattr(nav_target, 'best_distance_m', None),
        'active_components': list(components) if components else [],
    })


def _summarize_data_flow_snapshot(data_snap: Any) -> dict[str, Any]:
    session_view = getattr(data_snap, 'session', None)
    if is_dataclass(session_view):
        session_info = asdict(session_view)
    else:
        session_info = None
    loc = getattr(data_snap, 'location_route', None)
    inv = getattr(data_snap, 'inventory_modules', None)
    missions = getattr(data_snap, 'missions', None)
    route_hops = getattr(loc, 'route_hops', ()) or ()
    modules = getattr(inv, 'modules', ()) or ()
    cargo_items = getattr(inv, 'cargo_items', ()) or ()
    return _sanitize_obj({
        'source_roots': list(getattr(data_snap, 'source_roots', ()) or ()),
        'entity_pools': list(getattr(data_snap, 'entity_pools', ()) or ()),
        'etds_subsystem_count': getattr(data_snap, 'etds_subsystem_count', 0),
        'session': session_info,
        'location_route': {
            'star_system': getattr(loc, 'star_system', None),
            'station_name': getattr(loc, 'station_name', None),
            'body_name': getattr(loc, 'body_name', None),
            'route_hop_count': len(route_hops),
        },
        'inventory_modules': {
            'ship_type': getattr(inv, 'ship_type', None),
            'cargo_capacity': getattr(inv, 'cargo_capacity', None),
            'module_count': len(modules),
            'cargo_item_count': len(cargo_items),
        },
        'missions': {
            'active_count': getattr(missions, 'active_count', 0),
        },
    })


def collect_live_sections(
    project: Path,
    context: ProductContext,
    *,
    sections: set[str],
    supported: frozenset[str],
    gui_focus: int | None,
    reader_factory=None,
) -> dict[str, dict[str, Any]]:
    """Capture requested 1-shot read-only live snapshots and always close the collector."""
    results: dict[str, dict[str, Any]] = {}
    live_wanted = sections & {'ship', 'focus', 'data', 'ui_root'}
    if not live_wanted:
        return results

    reader = (reader_factory or _DefaultScaleformReader)(project)
    ship_snap = None
    live_status = None
    detected_gui_focus: int | None = None
    detected_root_class: str | None = None
    try:
        if 'ship' in sections:
            if 'ship_readouts' not in supported:
                results['ship'] = {'available': False, 'reason': 'build_feature_unsupported:ship_readouts'}
            else:
                try:
                    res = reader.read_ship_state_snapshot(
                        context,
                        include_status=True,
                        include_collision=False,
                        include_docking=False,
                        include_radar=False,
                        include_telemetry=True,
                        include_components=False,
                    )
                    if res is None:
                        results['ship'] = {'available': False, 'reason': 'snapshot_unavailable'}
                    else:
                        ship_snap = res[0]
                        live_status = getattr(ship_snap, 'status', None)
                        raw_gf = getattr(live_status, 'gui_focus', None)
                        if isinstance(raw_gf, int) and not isinstance(raw_gf, bool):
                            detected_gui_focus = raw_gf
                        results['ship'] = {
                            'available': True,
                            **_summarize_ship_snapshot(ship_snap),
                        }
                except Exception as exc:
                    results['ship'] = {
                        'available': False,
                        'error': f'{type(exc).__name__}: {sanitize_text(str(exc))}',
                    }

        if 'focus' in sections:
            if 'menus' not in supported:
                results['focus'] = {'available': False, 'reason': 'build_feature_unsupported:menus'}
            else:
                try:
                    eff_gf = gui_focus if gui_focus is not None else detected_gui_focus
                    res = reader.read_focus(context, gui_focus=eff_gf)
                    if res is None:
                        results['focus'] = {'available': False, 'reason': 'focus_unavailable'}
                    else:
                        focus_snap = res[0]
                        rec = focus_snap.to_record() if hasattr(focus_snap, 'to_record') else {}
                        raw_rc = getattr(focus_snap, 'root_class', None) or (
                            rec.get('root_class') if isinstance(rec, dict) else None
                        )
                        if isinstance(raw_rc, str) and raw_rc:
                            detected_root_class = raw_rc
                        try:
                            speech = format_ui_focus(focus_snap)
                        except Exception:
                            speech = None
                        results['focus'] = {
                            'available': True,
                            'formatted_speech': sanitize_text(speech) if isinstance(speech, str) else None,
                            'snapshot': _sanitize_obj(rec),
                        }
                except Exception as exc:
                    results['focus'] = {
                        'available': False,
                        'error': f'{type(exc).__name__}: {sanitize_text(str(exc))}',
                    }

        if 'data' in sections:
            if 'live_data' not in supported:
                results['data'] = {'available': False, 'reason': 'build_feature_unsupported:live_data'}
            else:
                try:
                    res = reader.read_data_flow_snapshot(
                        context,
                        ship_snapshot=ship_snap,
                        status_snapshot=live_status,
                    )
                    if res is None or res[0] is None:
                        results['data'] = {'available': False, 'reason': 'data_flow_unavailable'}
                    else:
                        results['data'] = {
                            'available': True,
                            **_summarize_data_flow_snapshot(res[0]),
                        }
                except Exception as exc:
                    results['data'] = {
                        'available': False,
                        'error': f'{type(exc).__name__}: {sanitize_text(str(exc))}',
                    }

        if 'ui_root' in sections:
            if not ('menus' in supported or 'live_data' in supported):
                results['ui_root'] = {'available': False, 'reason': 'build_feature_unsupported:ui_root'}
            else:
                try:
                    res = reader.read_ui_root_snapshot(
                        context,
                        include_outfitting_items=False,
                        include_powerplay=False,
                        max_attempts=1,
                        timeout_ms=2000,
                    )
                    if res is None or res[0] is None:
                        results['ui_root'] = {'available': False, 'reason': 'ui_root_unavailable'}
                    else:
                        root_snap = res[0]
                        active_views = [
                            name for name in _UI_ROOT_VIEW_ATTRS
                            if getattr(root_snap, name, None) is not None
                        ]
                        try:
                            summary = format_ui_root_context_summary(
                                root_snap,
                                active_root_class=detected_root_class,
                            )
                        except Exception:
                            summary = None
                        results['ui_root'] = {
                            'available': True,
                            'active_views': active_views,
                            'context_summary': sanitize_text(summary) if isinstance(summary, str) else None,
                        }
                except Exception as exc:
                    results['ui_root'] = {
                        'available': False,
                        'error': f'{type(exc).__name__}: {sanitize_text(str(exc))}',
                    }
    finally:
        reader.close()
    return results


def format_plain_report(report: dict[str, Any]) -> str:
    """Format diagnostic JSON into concise, screen-reader friendly plain text."""
    lines: list[str] = ['EliteDangerousAccess Read-Only Diagnostic Report']

    build = report.get('build')
    if isinstance(build, dict):
        lines.append('')
        lines.append('[Build & Collector]')
        lines.append(f'Attached: {build.get("attached")}')
        if build.get('pid') is not None:
            lines.append(f'PID: {build["pid"]}')
        if build.get('exe_name'):
            lines.append(f'Executable: {build["exe_name"]}')
        lines.append(f'Build ID: {build.get("build_id") or "unknown"}')
        if build.get('build_error'):
            lines.append(f'Build error: {build["build_error"]}')
        lines.append(
            f'Profile loaded: {build.get("profile_loaded")}'
            + (f' ({build["profile_game_version"]})' if build.get('profile_game_version') else '')
        )
        lines.append(f'Collector ready: {build.get("collector_ready")}')
        if build.get('collector_ready'):
            lines.append(
                f'Collector binary: {build.get("collector_name")} '
                f'(sha256 {build.get("collector_sha256_prefix")})'
            )
        else:
            if build.get('collector_error'):
                lines.append(f'Collector error: {build["collector_error"]}')
            if build.get('collector_hint'):
                lines.append(f'Collector hint: {build["collector_hint"]}')
        feat_map = build.get('supported_features') or {}
        if feat_map:
            enabled = [k for k, v in feat_map.items() if v]
            disabled = [k for k, v in feat_map.items() if not v]
            lines.append(f'Supported features: {", ".join(enabled) if enabled else "none"}')
            lines.append(f'Unsupported features: {", ".join(disabled) if disabled else "none"}')

    for name, heading in (
        ('ship', '[ShipStateHub]'),
        ('focus', '[Scaleform Focus]'),
        ('data', '[DataFlowHub]'),
        ('ui_root', '[UIRootHub]'),
    ):
        sec = report.get(name)
        if not isinstance(sec, dict):
            continue
        lines.append('')
        lines.append(heading)
        if not sec.get('available'):
            detail = sec.get('error') or sec.get('reason') or 'unavailable'
            lines.append(f'Unavailable: {detail}')
            continue
        if name == 'ship':
            st = sec.get('status') or {}
            if st:
                lines.append(f'GuiFocus: {st.get("gui_focus")}, Flags: {st.get("flags")}, Altitude: {st.get("altitude")}')
            lines.append(
                f'Speed (m/s): {sec.get("speed_m_s")}, Heat (%): {sec.get("heat_percent")}, '
                f'Fuel: {sec.get("fuel_main")}/{sec.get("fuel_main_capacity")}'
            )
            lines.append(
                f'Hull ratio: {sec.get("hull_ratio")}, Shield ratio: {sec.get("shield_ratio")}, '
                f'FSD: {sec.get("fsd_state")}'
            )
            lines.append(f'Cargo: {sec.get("cargo_used")}/{sec.get("cargo_capacity")}')
        elif name == 'focus':
            snap = sec.get('snapshot') or {}
            lines.append(f'Screen: {snap.get("screen_kind")} ({snap.get("root_class")})')
            lines.append(f'Control: {snap.get("control_name")} ({snap.get("control_class")})')
            lines.append(f'Speech: {sec.get("formatted_speech") or ""}')
        elif name == 'data':
            loc = sec.get('location_route') or {}
            inv = sec.get('inventory_modules') or {}
            mis = sec.get('missions') or {}
            lines.append(
                f'Location: {loc.get("star_system")} / {loc.get("station_name") or loc.get("body_name")} '
                f'(route hops: {loc.get("route_hop_count")})'
            )
            lines.append(
                f'Ship: {inv.get("ship_type")}, Modules: {inv.get("module_count")}, '
                f'Cargo items: {inv.get("cargo_item_count")}, Active missions: {mis.get("active_count")}'
            )
        elif name == 'ui_root':
            views = sec.get('active_views') or []
            lines.append(f'Active views: {", ".join(views) if views else "none"}')
            if sec.get('context_summary'):
                lines.append(f'Context: {sec["context_summary"]}')

    logs = report.get('logs')
    if isinstance(logs, dict):
        lines.append('')
        lines.append('[Observations Log]')
        if not logs.get('available'):
            lines.append(f'Unavailable: {logs.get("reason")}')
            if logs.get('error'):
                lines.append(f'Error: {logs["error"]}')
        else:
            lines.append(
                f'Records: {logs.get("total_records")}, Malformed: {logs.get("malformed_lines")}, '
                f'Latest: {logs.get("latest_observed_at")}'
            )
            counts = logs.get('diagnostic_counts') or {}
            if counts:
                summary = ', '.join(f'{k}={v}' for k, v in counts.items())
                lines.append(f'Diagnostic counts: {summary}')
            else:
                lines.append('Diagnostic counts: none')
            for entry in logs.get('recent_diagnostics') or []:
                lines.append(
                    f'- seq {entry.get("seq")} {entry.get("kind")}: {json.dumps(entry.get("payload"), ensure_ascii=False)}'
                )

    return sanitize_text('\n'.join(lines))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='diagnose_live.py',
        description='Read-only contributor diagnostic snapshot for EliteDangerousAccess.',
    )
    parser.add_argument('--project', type=Path, default=REPO_ROOT)
    override_group = parser.add_mutually_exclusive_group()
    override_group.add_argument('--build-id', help='Optional 64-hex EliteDangerous64.exe SHA-256 override.')
    override_group.add_argument('--exe', type=Path, help='Optional path to EliteDangerous64.exe to hash offline.')
    parser.add_argument('--no-live', action='store_true', help='Skip attaching to a running game process.')
    parser.add_argument(
        '--only',
        default=','.join(VALID_SECTIONS),
        help=f'Comma-separated sections to inspect ({",".join(VALID_SECTIONS)}).',
    )
    parser.add_argument('--gui-focus', type=int, help='Optional Scaleform gui_focus override.')
    parser.add_argument('--observations', type=Path, help='Optional path to an observations.jsonl log.')
    parser.add_argument('--log-tail', type=int, default=15, help='Max recent diagnostic log entries.')
    parser.add_argument('--json', action='store_true', help='Emit JSON instead of plain text.')
    return parser


def main(argv: list[str] | None = None, *, reader_factory=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        sections = _parse_sections(args.only)
    except ValueError as exc:
        parser.error(str(exc))

    if (args.build_id is not None or args.exe is not None) and not args.no_live:
        parser.error(
            '--build-id and --exe require --no-live so offline overrides are never mixed with a live game process.'
        )

    project = args.project.resolve()
    game_identity: dict[str, Any] | None = None
    build_id: str | None = None
    live_error: str | None = None

    if args.build_id is not None:
        candidate = args.build_id.strip().lower()
        if not is_valid_build_id(candidate):
            print('Error: --build-id must be a 64-character lowercase hex SHA-256.', file=sys.stderr)
            return 1
        build_id = candidate

    if args.exe is not None:
        try:
            if not args.exe.is_file():
                print(f'Error: --exe file not found: {sanitize_text(str(args.exe))}', file=sys.stderr)
                return 1
            build_id = _sha256_file(args.exe)
        except OSError as exc:
            print(f'Error: --exe unreadable: {sanitize_text(str(exc))}', file=sys.stderr)
            return 1

    if not args.no_live and (sections & {'build', 'ship', 'focus', 'data', 'ui_root'}):
        try:
            found = processes('EliteDangerous64.exe')
        except OSError as exc:
            found = []
            live_error = f'{type(exc).__name__}: {sanitize_text(str(exc))}'
        if found:
            game_identity = found[0]
            if build_id is None:
                exe_path_raw = game_identity.get('path')
                if exe_path_raw:
                    exe_path = Path(exe_path_raw)
                    try:
                        if exe_path.is_file():
                            build_id = _sha256_file(exe_path)
                        else:
                            live_error = 'game_exe_missing'
                    except OSError as exc:
                        live_error = f'{type(exc).__name__}: {sanitize_text(str(exc))}'
                else:
                    live_error = 'game_exe_missing'

    supported = supported_features(build_id)
    report: dict[str, Any] = {}

    if 'build' in sections:
        report['build'] = inspect_build_section(
            project,
            build_id=build_id,
            game_identity=game_identity,
            build_error=live_error,
        )

    live_wanted = sections & {'ship', 'focus', 'data', 'ui_root'}
    if live_wanted:
        if args.no_live:
            for name in ('ship', 'focus', 'data', 'ui_root'):
                if name in sections:
                    report[name] = {'available': False, 'reason': 'skipped_no_live'}
        elif game_identity is None:
            for name in ('ship', 'focus', 'data', 'ui_root'):
                if name in sections:
                    entry: dict[str, Any] = {'available': False, 'reason': 'game_not_running'}
                    if live_error:
                        entry['error'] = live_error
                    report[name] = entry
        elif build_id is None:
            for name in ('ship', 'focus', 'data', 'ui_root'):
                if name in sections:
                    entry = {'available': False, 'reason': 'build_id_unavailable'}
                    if live_error:
                        entry['error'] = live_error
                    report[name] = entry
        else:
            try:
                context = ProductContext.current(build_id, 'diagnose-live', 1, game_identity)
            except ValueError as exc:
                for name in ('ship', 'focus', 'data', 'ui_root'):
                    if name in sections:
                        report[name] = {
                            'available': False,
                            'reason': 'invalid_game_identity',
                            'error': sanitize_text(str(exc)),
                        }
            else:
                live_results = collect_live_sections(
                    project,
                    context,
                    sections=sections,
                    supported=supported,
                    gui_focus=args.gui_focus,
                    reader_factory=reader_factory,
                )
                report.update(live_results)

    if 'logs' in sections:
        report['logs'] = summarize_observations_log(
            project,
            log_path=args.observations,
            tail=args.log_tail,
        )

    if args.json:
        print(json.dumps(_sanitize_obj(report), ensure_ascii=False, indent=2))
    else:
        print(format_plain_report(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
