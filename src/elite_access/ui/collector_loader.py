"""Native collector binary resolution and lazy native-module loaders."""
from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path


STANDARD_COLLECTOR_RELATIVE = Path('native/build/elite-native-collector.exe')
COLLECTOR_RELATIVE = Path('native/build-read-format-v4/elite-native-collector.exe')
FAST_COLLECTOR_RELATIVE = Path('native/build-fast-v7/elite-native-collector.exe')
FAST_COLLECTOR_SHA256 = 'fcb6db2bb6567c751d6f875863758d46c9daa250d3f34ab83545dedad8b57042'
_FAST_COLLECTOR_FALLBACKS: tuple[tuple[Path, str], ...] = (
    (Path('native/build-fast-v6/elite-native-collector.exe'),
     'cf581b03e73d7e00df2cbc9898577dddfe0b407ccd647902a4fa1542a687614d'),
)
_SCALEFORM_HANDLER = None
_DOCKING_BRIDGE = None
_COLLISION_BRIDGE = None
_RADAR_BRIDGE = None
_ROOT_HUB_MOD = None
_SHIP_STATE_HUB_MOD = None
_DATA_FLOW_HUB_MOD = None
_UNIVERSE_HUB_MOD = None


def _universe_hub_mod():
    global _UNIVERSE_HUB_MOD
    mod = _UNIVERSE_HUB_MOD
    if mod is None:
        from native import universe as mod
        _UNIVERSE_HUB_MOD = mod
    return mod


def _data_flow_hub_mod():
    global _DATA_FLOW_HUB_MOD
    mod = _DATA_FLOW_HUB_MOD
    if mod is None:
        from native import data_flow as mod
        _DATA_FLOW_HUB_MOD = mod
    return mod


def _ship_state_hub_mod():
    global _SHIP_STATE_HUB_MOD
    mod = _SHIP_STATE_HUB_MOD
    if mod is None:
        from native import ship_state as mod
        _SHIP_STATE_HUB_MOD = mod
    return mod


def _root_hub_mod():
    global _ROOT_HUB_MOD
    mod = _ROOT_HUB_MOD
    if mod is None:
        from native import ui_root as mod
        _ROOT_HUB_MOD = mod
    return mod


def _docking_bridge():
    global _DOCKING_BRIDGE
    mod = _DOCKING_BRIDGE
    if mod is None:
        from native import docking_bridge as mod
        _DOCKING_BRIDGE = mod
    return mod


def _collision_bridge():
    global _COLLISION_BRIDGE
    mod = _COLLISION_BRIDGE
    if mod is None:
        from native import collision_bridge as mod
        _COLLISION_BRIDGE = mod
    return mod


def _radar_bridge():
    global _RADAR_BRIDGE
    mod = _RADAR_BRIDGE
    if mod is None:
        from native import radar_bridge as mod
        _RADAR_BRIDGE = mod
    return mod


def _scaleform_handler():
    global _SCALEFORM_HANDLER
    mod = _SCALEFORM_HANDLER
    if mod is None:
        from native import scaleform as mod
        _SCALEFORM_HANDLER = mod
    return mod


def _accepts_kwarg(cls, name: str) -> bool:
    for base in getattr(cls, '__mro__', (cls,)):
        init = base.__dict__.get('__init__')
        if init is None:
            continue
        try:
            params = inspect.signature(init).parameters
        except (TypeError, ValueError):
            continue
        if name in params:
            return True
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return False
    return False


def _default_collector_path(project: Path) -> Path:
    return (Path(project).resolve() / COLLECTOR_RELATIVE).resolve(strict=True)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_expected_collector_sha(project: Path) -> str | None:
    cfg = Path(project).resolve() / 'config' / 'current-menu-observation-pins.json'
    if not cfg.is_file():
        return None
    try:
        data = json.loads(cfg.read_text(encoding='utf-8'))
        sha = data.get('collector_sha256')
        return sha if isinstance(sha, str) and len(sha) == 64 else None
    except (OSError, ValueError):
        return None


def _resolve_contained_collector(candidate: Path, native_root: Path) -> Path:
    resolved = candidate.resolve(strict=True)
    if not resolved.is_relative_to(native_root):
        raise RuntimeError('ui_provider_collector_path_outside_native')
    return resolved


def _resolve_collector_binary(project: Path) -> tuple[Path, str]:
    """Locate the read-only native collector binary under ``native/``.

    Prefers the standard ``./native/build.ps1`` output
    (``native/build/elite-native-collector.exe``) so local development runs the
    same collector binary contract as portable releases, then falls back to
    pinned legacy build directories (``build-fast-v7``, ``build-fast-v6``, and
    ``build-read-format-v4``).
    """
    project_root = Path(project).resolve()
    native_root = (project_root / 'native').resolve()

    standard = project_root / STANDARD_COLLECTOR_RELATIVE
    if standard.is_file():
        resolved = _resolve_contained_collector(standard, native_root)
        return resolved, _file_sha256(resolved)

    fast = project_root / FAST_COLLECTOR_RELATIVE
    if fast.is_file():
        resolved = _resolve_contained_collector(fast, native_root)
        cand_sha = _file_sha256(resolved)
        if cand_sha == FAST_COLLECTOR_SHA256:
            return resolved, cand_sha

    for rel_path, pinned_sha in _FAST_COLLECTOR_FALLBACKS:
        candidate = project_root / rel_path
        if candidate.is_file():
            resolved = _resolve_contained_collector(candidate, native_root)
            cand_sha = _file_sha256(resolved)
            if cand_sha == pinned_sha:
                return resolved, cand_sha

    legacy = project_root / COLLECTOR_RELATIVE
    if legacy.is_file():
        resolved = _resolve_contained_collector(legacy, native_root)
        actual_sha = _file_sha256(resolved)
        expected_sha = _load_expected_collector_sha(project_root)
        if expected_sha is not None and actual_sha != expected_sha:
            raise RuntimeError('ui_provider_collector_sha256_mismatch')
        return resolved, actual_sha

    raise FileNotFoundError(
        f'Native collector binary not found at {standard}; build it with ./native/build.ps1 -Test'
    )
