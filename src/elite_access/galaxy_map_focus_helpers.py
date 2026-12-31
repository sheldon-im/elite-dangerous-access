"""Stateless MapUIApp focus zone order, verified UI key resolver, and edge/result cues."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .i18n import pick

_CAM_ACTIONS = (
    'CamTranslateForward', 'CamTranslateBackward',
    'CamTranslateLeft', 'CamTranslateRight',
    'CamTranslateUp', 'CamTranslateDown',
    'CamYawLeft', 'CamYawRight',
    'CamPitchUp', 'CamPitchDown',
    'CamZoomIn', 'CamZoomOut',
)

_ELITE_KEY_TO_VK: dict[str, int] = {
    'Key_UpArrow': 0x26,
    'Key_Up': 0x26,
    'Key_DownArrow': 0x28,
    'Key_Down': 0x28,
    'Key_LeftArrow': 0x25,
    'Key_Left': 0x25,
    'Key_RightArrow': 0x27,
    'Key_Right': 0x27,
    'Key_Backspace': 0x08,
    'Key_Escape': 0x1B,
    'Key_Space': 0x20,
    'Key_Enter': 0x0D,
    'Key_Return': 0x0D,
    'Key_Tab': 0x09,
    'Key_Home': 0x24,
    'Key_End': 0x23,
    'Key_PageUp': 0x21,
    'Key_PageDown': 0x22,
    'Key_Insert': 0x2D,
    'Key_Delete': 0x2E,
    'Key_Comma': 0xBC,
    'Key_Period': 0xBE,
    'Key_Slash': 0xBF,
    'Key_SemiColon': 0xBA,
    'Key_Equals': 0xBB,
    'Key_Minus': 0xBD,
}
for _ch in range(ord('A'), ord('Z') + 1):
    _ELITE_KEY_TO_VK[f'Key_{chr(_ch)}'] = _ch
for _dg in range(10):
    _ELITE_KEY_TO_VK[f'Key_{_dg}'] = ord(str(_dg))
for _fn in range(1, 13):
    _ELITE_KEY_TO_VK[f'Key_F{_fn}'] = 0x6F + _fn


def _key_name_to_vk(key: str | None) -> int | None:
    if not isinstance(key, str) or not key:
        return None
    if key in _ELITE_KEY_TO_VK:
        return _ELITE_KEY_TO_VK[key]
    low = key.casefold()
    for name, vk in _ELITE_KEY_TO_VK.items():
        if name.casefold() == low:
            return vk
    return None


def _iter_binding_slots(bindings: dict | None, action: str) -> list[tuple[str, tuple[str, ...]]]:
    if not isinstance(bindings, dict):
        return []
    actions = bindings.get('actions')
    if not isinstance(actions, dict):
        return []
    raw = actions.get(action)
    if not isinstance(raw, list):
        return []
    out: list[tuple[str, tuple[str, ...]]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        key = entry.get('key')
        if not isinstance(key, str) or not key:
            continue
        mods_raw = entry.get('modifiers') or ()
        mods = tuple(str(m) for m in mods_raw if isinstance(m, str) and m)
        out.append((key, mods))
    return out


def resolve_map_ui_nav_bindings(bindings: dict | None) -> dict[str, Any]:
    """Resolve non-camera-colliding send bindings plus full VK guard sets for UI nav."""
    cam_keys: set[str] = set()
    for act in _CAM_ACTIONS:
        for k, mods in _iter_binding_slots(bindings, act):
            if not mods:
                cam_keys.add(k.casefold())

    send_map: dict[str, tuple[str, tuple[str, ...]] | None] = {}
    vk_sets: dict[str, frozenset[int]] = {}
    defaults = {
        'UI_Up': ('Key_UpArrow', 0x26),
        'UI_Down': ('Key_DownArrow', 0x28),
        'UI_Left': ('Key_LeftArrow', 0x25),
        'UI_Right': ('Key_RightArrow', 0x27),
        'UI_Back': ('Key_Backspace', 0x08),
    }
    for action, (fallback_key, fallback_vk) in defaults.items():
        slots = _iter_binding_slots(bindings, action)
        vks: set[int] = set()
        preferred: tuple[str, tuple[str, ...]] | None = None
        first_slot: tuple[str, tuple[str, ...]] | None = None
        for key, mods in slots:
            if first_slot is None:
                first_slot = (key, mods)
            if not mods:
                vk = _key_name_to_vk(key)
                if vk is not None:
                    vks.add(vk)
                if preferred is None and key.casefold() not in cam_keys:
                    preferred = (key, mods)
            elif preferred is None and key.casefold() not in cam_keys:
                preferred = (key, mods)
        if not slots:
            vks.add(fallback_vk)
            send_map[action] = (fallback_key, ())
        else:
            send_map[action] = preferred if preferred is not None else first_slot
        vk_sets[action] = frozenset(vks)

    return {
        'send': send_map,
        'up_vks': vk_sets['UI_Up'],
        'down_vks': vk_sets['UI_Down'],
        'left_vks': vk_sets['UI_Left'],
        'right_vks': vk_sets['UI_Right'],
        'back_vks': vk_sets['UI_Back'],
    }


def compute_next_map_zone(
    current_zone: str | None,
    *,
    reverse: bool = False,
    top_search_visible: bool = True,
    right_panel_visible: bool = False,
) -> str | None:
    """Return the next zone in sighted order: top_search -> left_menu -> right_panel -> map_canvas."""
    zones: list[str] = []
    if top_search_visible:
        zones.append('top_search')
    zones.append('left_menu')
    if right_panel_visible:
        zones.append('right_panel')
    zones.append('map_canvas')
    if len(zones) <= 1:
        return None
    norm = 'left_menu' if current_zone == 'left_back' else current_zone
    if norm not in zones:
        return zones[-1] if reverse else zones[0]
    idx = zones.index(norm)
    step = -1 if reverse else 1
    return zones[(idx + step) % len(zones)]


def format_map_zone_cue(zone: str | None) -> str:
    if zone == 'top_search':
        return pick('상단 검색', 'Top search')
    if zone == 'left_menu':
        return pick('왼쪽 메뉴', 'Left menu')
    if zone == 'right_panel':
        return pick('오른쪽 패널', 'Right panel')
    if zone == 'map_canvas':
        return pick('3D 지도', '3D map')
    return ''


def format_map_edge_cue(edge: str, meta: dict[str, Any] | None) -> str:
    zone = meta.get('zone') if isinstance(meta, dict) else None
    subzone = meta.get('subzone') if isinstance(meta, dict) else None
    has_results = bool(meta.get('search_has_results', False)) if isinstance(meta, dict) else False
    if edge == 'up':
        if zone == 'top_search' and subzone == 'search_field':
            return pick('검색창 처음', 'Top of search')
        return pick('목록 처음', 'Top of list')
    if edge == 'down':
        if zone == 'top_search' and subzone == 'search_field' and not has_results:
            return pick('검색 결과 없음. 탭으로 왼쪽 메뉴 이동', 'No search results. Press Tab for left menu')
        if zone == 'top_search' and subzone == 'search_results':
            return pick('검색 결과 끝', 'End of search results')
        return pick('목록 끝', 'End of list')
    if edge == 'right':
        return pick('오른쪽 패널 없음', 'No right panel')
    return ''


def extract_boundary_from_snapshot(snapshot) -> tuple[bool, bool, bool]:
    if snapshot is None or getattr(snapshot, 'is_wait_state', False):
        return False, False, False
    from native.hubs.scaleform import compute_map_boundary_flags
    return compute_map_boundary_flags(getattr(snapshot, 'map_focus_meta', None))


def should_reenter_map_subpanel_on_down(snapshot) -> bool:
    """True when pressing Down should perform a Left -> Right re-entry into a MapUIApp subpanel."""
    if (
        snapshot is None
        or getattr(snapshot, 'is_wait_state', False)
        or getattr(snapshot, 'is_editing', False)
    ):
        return False
    meta = getattr(snapshot, 'map_focus_meta', None)
    if not isinstance(meta, dict) or meta.get('is_wait_state'):
        return False
    return (
        meta.get('zone') == 'left_menu'
        and meta.get('subzone') == 'left_subpanel'
        and bool(meta.get('container_reentry_needed', False))
    )


@dataclass(frozen=True)
class MapZoneSwitchResult:
    status: str  # 'arrived', 'cancelled', 'failed', 'unavailable'
    target_zone: str
    landed_zone: str | None
    pulses: int
    reason: str
    silent: bool = False
    trace: tuple[str, ...] = ()
    elapsed_ms: int | None = None


def format_zone_switch_result(res: MapZoneSwitchResult) -> str:
    if res.target_zone == 'subpanel_reentry':
        return ''
    if res.status == 'arrived':
        return ''
    if res.status == 'unavailable':
        return pick('이동할 구역이 없습니다', 'No target zone available')
    if res.status == 'failed':
        return pick('구역 이동에 실패했습니다', 'Zone switch failed')
    return ''
