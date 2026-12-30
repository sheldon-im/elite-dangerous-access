"""Stardew Access-style zero-modal object scanner for Odyssey on-foot navigation.

Hotkeys (active only when on foot with no UI menu, dashboard, or text input open):
- ``Ctrl + PageDown`` / ``Ctrl + PageUp``: cycle populated categories
- ``PageDown`` / ``PageUp``: cycle nearest-sorted targets in current category
- ``Home``: speak detailed direction, distance, floor, and beacon state of current target
- ``End``: toggle 3D A-note chime beacon for current target
- ``Ctrl + End``: speak player zone, compass heading, and gaze pitch
"""
from __future__ import annotations

import math
from typing import Any, Sequence

from elite_access.i18n import pick, position_text, t
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootTarget

CATEGORY_ORDER: tuple[str, ...] = (
    'vendor',
    'terminal',
    'elevator',
    'npc',
    'ship',
    'interactable',
)


def category_display_name(category: str, *, lang: str | None = None) -> str:
    names: dict[str, tuple[str, str]] = {
        'vendor': ('상점·벤더', 'Vendors and shops'),
        'terminal': ('터미널', 'Terminals'),
        'elevator': ('엘리베이터', 'Elevators'),
        'npc': ('NPC·미션', 'NPCs and mission givers'),
        'ship': ('내 함선', 'My ship'),
        'interactable': ('상호작용 대상', 'Interactables'),
    }
    ko, en = names.get(category, ('대상', 'Targets'))
    return pick(ko, en, lang=lang)


def zone_display_name(zone: str, *, lang: str | None = None) -> str:
    names: dict[str, tuple[str, str]] = {
        'hangar': ('격납고', 'Hangar'),
        'concourse': ('콩코스', 'Concourse'),
        'station_interior': ('정거장 내부', 'Station interior'),
        'planet_exterior': ('행성 표면', 'Planet surface'),
        'planet_interior': ('행성 시설 내부', 'Settlement interior'),
        'on_foot': ('도보 구역', 'On foot'),
    }
    ko, en = names.get(zone, ('도보 구역', 'On foot'))
    return pick(ko, en, lang=lang)


def format_distance_m(distance_m: float, *, lang: str | None = None) -> str:
    d = max(0.0, float(distance_m))
    if d >= 1000.0:
        km = d / 1000.0
        return t('{:.1f}킬로미터', '{:.1f} km', km, lang=lang)
    if d < 10.0:
        val = round(d, 1)
        if abs(val - round(val)) < 0.05:
            return t('{}미터', '{} meters', int(round(val)), lang=lang)
        return t('{:.1f}미터', '{:.1f} meters', val, lang=lang)
    return t('{}미터', '{} meters', int(round(d)), lang=lang)


def format_relative_direction(az_deg: float, *, lang: str | None = None) -> str:
    """Format player-relative horizontal angle (-180..+180, 0=front, +=right) clearly."""
    az = ((float(az_deg) + 180.0) % 360.0) - 180.0
    abs_az = abs(az)
    deg = int(round(abs_az))
    if abs_az <= 10.0:
        return pick('정면', 'straight ahead', lang=lang)
    if abs_az >= 165.0:
        return pick('정뒤', 'directly behind', lang=lang)
    is_right = az > 0.0
    if abs_az <= 25.0:
        if is_right:
            return t('약간 오른쪽 {}도', 'slightly right {} degrees', deg, lang=lang)
        return t('약간 왼쪽 {}도', 'slightly left {} degrees', deg, lang=lang)
    if abs_az <= 70.0:
        if is_right:
            return t('오른쪽 앞 {}도', 'front right {} degrees', deg, lang=lang)
        return t('왼쪽 앞 {}도', 'front left {} degrees', deg, lang=lang)
    if abs_az <= 110.0:
        if is_right:
            return t('오른쪽 {}도', 'right {} degrees', deg, lang=lang)
        return t('왼쪽 {}도', 'left {} degrees', deg, lang=lang)
    if is_right:
        return t('오른쪽 뒤 {}도', 'behind right {} degrees', deg, lang=lang)
    return t('왼쪽 뒤 {}도', 'behind left {} degrees', deg, lang=lang)


def format_compass_heading(heading_deg: float | None, *, lang: str | None = None) -> str:
    if heading_deg is None or not math.isfinite(heading_deg):
        return ''
    h = float(heading_deg) % 360.0
    dirs_ko = ('북', '북동', '동', '남동', '남', '남서', '서', '북서')
    dirs_en = ('North', 'Northeast', 'East', 'Southeast', 'South', 'Southwest', 'West', 'Northwest')
    idx = int(((h + 22.5) % 360.0) // 45.0)
    deg = int(round(h)) % 360
    return t('{} {}도', '{} {} degrees', dirs_ko[idx] if pick('k', 'e', lang=lang) == 'k' else dirs_en[idx], deg, lang=lang)


def format_gaze_pitch(pitch_deg: float | None, *, lang: str | None = None) -> str:
    if pitch_deg is None or not math.isfinite(pitch_deg):
        return ''
    p = float(pitch_deg)
    if abs(p) < 8.0:
        return pick('시선 수평', 'gaze level', lang=lang)
    deg = int(round(abs(p)))
    if p > 0.0:
        return t('시선 위 {}도', 'looking up {} degrees', deg, lang=lang)
    return t('시선 아래 {}도', 'looking down {} degrees', deg, lang=lang)


def format_floor_tag(target: OnFootTarget, *, lang: str | None = None) -> str:
    rel = target.floor_relation
    if rel == 'upper':
        return pick('위층', 'upper floor', lang=lang)
    if rel == 'lower':
        return pick('아래층', 'lower floor', lang=lang)
    return ''


def format_target_label(target: OnFootTarget, *, lang: str | None = None) -> str:
    """Format target name faithfully preserving native Frontier shop/NPC strings."""
    if target.category == 'vendor':
        if target.role and target.name and target.role.lower() != target.name.lower():
            return f'{target.role}, {target.name}'
        return target.role or target.name
    if target.category == 'elevator':
        if target.kind == 'hangar_turbolift':
            base = pick('격납고 엘리베이터', 'Hangar elevator', lang=lang)
        elif target.kind == 'concourse_turbolift':
            base = pick('콩코스 엘리베이터', 'Concourse elevator', lang=lang)
        else:
            base = pick('엘리베이터', 'Elevator', lang=lang)
        return f'{base} {target.name}'.strip() if target.name else base
    if target.category == 'terminal':
        return pick('터미널', 'Terminal', lang=lang) if target.name.lower() == 'terminal' else target.name
    if target.category == 'ship':
        if target.kind == 'ship_boarding':
            return pick('내 함선 탑승구', 'My ship boarding ring', lang=lang)
        return pick('내 함선', 'My ship', lang=lang) if target.name.lower() == 'ship' else target.name
    if target.category == 'npc':
        if target.kind == 'mission_giver' and target.name:
            return t('{} (미션 NPC)', '{} (Mission NPC)', target.name, lang=lang)
        return target.name or pick('NPC', 'NPC', lang=lang)
    return target.name or pick('상호작용 대상', 'Interactable', lang=lang)


class OnFootScanner:
    """Zero-modal categorized target selector for Odyssey on-foot exploration."""

    def __init__(self) -> None:
        self._snapshot: HumanoidStateSnapshot | None = None
        self._by_category: dict[str, tuple[OnFootTarget, ...]] = {}
        self._active_categories: tuple[str, ...] = ()
        self._current_category: str | None = None
        self._selected_id_by_cat: dict[str, str] = {}
        self._tracked_target_id: str | None = None
        self._beacon_enabled: bool = False
        self._last_zone: str | None = None

    @property
    def beacon_enabled(self) -> bool:
        return self._beacon_enabled

    @property
    def current_category(self) -> str | None:
        return self._current_category

    @property
    def active_categories(self) -> tuple[str, ...]:
        return self._active_categories

    def reset(self) -> None:
        self._snapshot = None
        self._by_category = {}
        self._active_categories = ()
        self._current_category = None
        self._selected_id_by_cat.clear()
        self._tracked_target_id = None
        self._beacon_enabled = False
        self._last_zone = None

    def clear_beacon(self) -> bool:
        """Disable active beacon tracking (e.g., on target arrival/interaction) while keeping selection."""
        was_enabled = self._beacon_enabled
        self._beacon_enabled = False
        self._tracked_target_id = None
        return was_enabled

    def update_snapshot(self, snapshot: HumanoidStateSnapshot | None) -> None:
        """Ingest a fresh ``HumanoidStateSnapshot``, keeping category & target selection stable."""
        self._snapshot = snapshot
        if snapshot is None or not snapshot.on_foot:
            self._by_category = {}
            self._active_categories = ()
            self._beacon_enabled = False
            self._tracked_target_id = None
            self._last_zone = None
            return

        # Auto-clear stale beacon & selection on zone transition (e.g. Concourse -> Hangar lift)
        # so the old zone's elevator target does not linger 1m behind the player in the new zone.
        zone_changed = (
            self._last_zone is not None
            and snapshot.zone != self._last_zone
            and snapshot.zone != 'not_on_foot'
            and self._last_zone != 'not_on_foot'
        )
        if zone_changed:
            self._beacon_enabled = False
            self._tracked_target_id = None
            self._current_category = None
            self._selected_id_by_cat.clear()
        self._last_zone = snapshot.zone

        grouped: dict[str, list[OnFootTarget]] = {}
        for tgt in snapshot.targets:
            grouped.setdefault(tgt.category, []).append(tgt)
        for cat, items in grouped.items():
            items.sort(key=lambda item: (item.distance_m, item.name, item.target_id))

        self._by_category = {cat: tuple(items) for cat, items in grouped.items()}
        self._active_categories = tuple(cat for cat in CATEGORY_ORDER if cat in self._by_category)

        if self._current_category not in self._by_category:
            if snapshot.zone == 'hangar' and 'ship' in self._by_category:
                self._current_category = 'ship'
            else:
                self._current_category = self._active_categories[0] if self._active_categories else None

        # Keep per-category selection anchored to target_id when still present
        for cat, items in self._by_category.items():
            prev_id = self._selected_id_by_cat.get(cat)
            if not prev_id or not any(it.target_id == prev_id for it in items):
                self._selected_id_by_cat[cat] = items[0].target_id

        # If tracked target disappeared, follow currently selected target (or keep beacon off if none)
        if self._beacon_enabled:
            if self._tracked_target_id and self.find_target_by_id(self._tracked_target_id) is None:
                cur = self.current_target()
                self._tracked_target_id = cur.target_id if cur is not None else None

    def find_target_by_id(self, target_id: str | None) -> OnFootTarget | None:
        if not target_id or self._snapshot is None:
            return None
        for tgt in self._snapshot.targets:
            if tgt.target_id == target_id:
                return tgt
        return None

    def current_items(self) -> tuple[OnFootTarget, ...]:
        if self._current_category is None:
            return ()
        return self._by_category.get(self._current_category, ())

    def current_index(self) -> int:
        items = self.current_items()
        if not items or self._current_category is None:
            return -1
        sel_id = self._selected_id_by_cat.get(self._current_category)
        for idx, it in enumerate(items):
            if it.target_id == sel_id:
                return idx
        return 0

    def current_target(self) -> OnFootTarget | None:
        items = self.current_items()
        idx = self.current_index()
        if 0 <= idx < len(items):
            return items[idx]
        return None

    def tracked_target(self) -> OnFootTarget | None:
        if not self._beacon_enabled:
            return None
        if self._tracked_target_id:
            found = self.find_target_by_id(self._tracked_target_id)
            if found is not None:
                return found
        return self.current_target()

    def _format_item_announcement(
        self,
        target: OnFootTarget,
        *,
        idx: int,
        total: int,
        include_position: bool = True,
        include_beacon: bool = False,
        include_direct_vec: bool = True,
        lang: str | None = None,
    ) -> str:
        parts = [format_target_label(target, lang=lang)]
        if include_direct_vec:
            parts.append(format_distance_m(target.distance_m, lang=lang))
            parts.append(format_relative_direction(target.azimuth_deg, lang=lang))
        floor_tag = format_floor_tag(target, lang=lang)
        if floor_tag:
            parts.append(floor_tag)
        if include_beacon:
            if self._beacon_enabled and self._tracked_target_id == target.target_id:
                parts.append(pick('비콘 켜짐', 'beacon on', lang=lang))
        if include_position and total > 1:
            parts.append(position_text(idx + 1, total, lang=lang))
        return ', '.join(p for p in parts if p)

    def _no_targets_message(self, *, lang: str | None = None) -> str:
        return pick('주변에 감지된 도보 대상이 없습니다.', 'No on-foot targets detected nearby.', lang=lang)

    def cycle_category(self, delta: int, *, lang: str | None = None) -> str:
        """Switch category by ``delta`` (+1 / -1) across populated categories only."""
        if not self._active_categories:
            return self._no_targets_message(lang=lang)
        if self._current_category in self._active_categories:
            cur_i = self._active_categories.index(self._current_category)
            new_i = (cur_i + delta) % len(self._active_categories)
        else:
            new_i = 0
        self._current_category = self._active_categories[new_i]
        items = self._by_category[self._current_category]
        # Always land on nearest target when switching categories
        self._selected_id_by_cat[self._current_category] = items[0].target_id
        if self._beacon_enabled:
            self._tracked_target_id = items[0].target_id
        cat_label = category_display_name(self._current_category, lang=lang)
        count_txt = t('{}개', '{} items', len(items), lang=lang) if len(items) != 1 else pick('1개', '1 item', lang=lang)
        item_txt = self._format_item_announcement(items[0], idx=0, total=len(items), include_position=False, lang=lang)
        return f'{cat_label}, {count_txt}. {item_txt}'

    def next_category(self, *, lang: str | None = None) -> str:
        return self.cycle_category(+1, lang=lang)

    def prev_category(self, *, lang: str | None = None) -> str:
        return self.cycle_category(-1, lang=lang)

    def cycle_target(self, delta: int, *, lang: str | None = None) -> str:
        """Cycle targets within the current category (nearest-first)."""
        items = self.current_items()
        if not items or self._current_category is None:
            return self._no_targets_message(lang=lang)
        cur_i = self.current_index()
        new_i = (cur_i + delta) % len(items)
        chosen = items[new_i]
        self._selected_id_by_cat[self._current_category] = chosen.target_id
        if self._beacon_enabled:
            self._tracked_target_id = chosen.target_id
        return self._format_item_announcement(chosen, idx=new_i, total=len(items), include_position=True, lang=lang)

    def next_target(self, *, lang: str | None = None) -> str:
        return self.cycle_target(+1, lang=lang)

    def prev_target(self, *, lang: str | None = None) -> str:
        return self.cycle_target(-1, lang=lang)

    def announce_current(self, *, guidance=None, lang: str | None = None) -> str:
        """Speak current target's full direction, distance, floor, path cue, and beacon state (``Home``)."""
        items = self.current_items()
        idx = self.current_index()
        if not items or idx < 0:
            return self._no_targets_message(lang=lang)
        tgt = items[idx]
        has_detour = bool(
            guidance is not None
            and getattr(guidance, 'using_structured_route', getattr(guidance, 'using_navmesh', False))
            and getattr(guidance, 'is_detour', False)
        )
        path_txt = ''
        if has_detour:
            from .onfoot_pathfinder import format_path_announcement_suffix
            path_txt = format_path_announcement_suffix(guidance, lang=lang)
        parts = [self._format_item_announcement(
            tgt,
            idx=idx,
            total=len(items),
            include_position=True,
            include_beacon=True,
            include_direct_vec=not bool(path_txt),
            lang=lang,
        )]
        if path_txt:
            parts.insert(1, path_txt)
        snap = self._snapshot
        prompt = snap.interaction_prompt if snap is not None else None
        if (
            prompt is not None
            and prompt.in_interact_range
            and not prompt.is_empty
            and tgt.floor_relation == 'same'
            and tgt.distance_m <= 6.0
        ):
            parts.append(pick('지금 E 키로 상호작용 가능', 'ready to interact with E', lang=lang))
        elif tgt.distance_m <= 5.0 and snap is not None and snap.pose is not None:
            pitch = snap.pose.gaze_pitch_deg
            if pitch is not None and math.isfinite(pitch) and abs(pitch) >= 12.0:
                gaze_txt = format_gaze_pitch(pitch, lang=lang)
                if gaze_txt:
                    parts.append(gaze_txt)
        return ', '.join(parts)

    def toggle_beacon(self, *, guidance=None, lang: str | None = None) -> tuple[bool, OnFootTarget | None, str]:
        """Toggle 3D A-note chime beacon on/off for the currently selected target (``End``)."""
        tgt = self.current_target()
        if tgt is None:
            self._beacon_enabled = False
            self._tracked_target_id = None
            return False, None, self._no_targets_message(lang=lang)

        if self._beacon_enabled and self._tracked_target_id == tgt.target_id:
            self._beacon_enabled = False
            self._tracked_target_id = None
            return False, None, pick('도보 오디오 비콘 끔.', 'On-foot audio beacon off.', lang=lang)

        self._beacon_enabled = True
        self._tracked_target_id = tgt.target_id
        label = format_target_label(tgt, lang=lang)
        if (
            guidance is not None
            and getattr(guidance, 'using_structured_route', getattr(guidance, 'using_navmesh', False))
            and getattr(guidance, 'is_detour', False)
        ):
            from .onfoot_pathfinder import format_path_announcement_suffix
            path_txt = format_path_announcement_suffix(guidance, lang=lang)
            if path_txt:
                msg = t(
                    '경로 비콘 추적 시작: {}, {}.',
                    'Path beacon tracking: {}, {}.',
                    label, path_txt,
                    lang=lang,
                )
                return True, tgt, msg
        dist = format_distance_m(tgt.distance_m, lang=lang)
        dir_txt = format_relative_direction(tgt.azimuth_deg, lang=lang)
        floor_tag = format_floor_tag(tgt, lang=lang)
        suffix = f', {floor_tag}' if floor_tag else ''
        msg = t(
            '비콘 추적 시작: {}, {}, {}{}.',
            'Beacon tracking: {}, {}, {}{}.',
            label, dist, dir_txt, suffix,
            lang=lang,
        )
        return True, tgt, msg

    def announce_orientation(self, *, lang: str | None = None) -> str:
        """Speak player's current zone, compass heading, and gaze pitch (``Ctrl + End``)."""
        snap = self._snapshot
        if snap is None or not snap.on_foot:
            return pick('도보 상태가 아닙니다.', 'Not currently on foot.', lang=lang)
        parts: list[str] = [zone_display_name(snap.zone, lang=lang)]
        if snap.pose is not None:
            hdg = format_compass_heading(snap.pose.heading_deg, lang=lang)
            if hdg:
                parts.append(hdg)
            pitch = format_gaze_pitch(snap.pose.gaze_pitch_deg, lang=lang)
            if pitch:
                parts.append(pitch)
        if snap.targets:
            nearest = snap.targets[0]
            parts.append(t(
                '가장 가까운 대상 {}, {}',
                'Nearest target {}, {}',
                format_target_label(nearest, lang=lang),
                format_distance_m(nearest.distance_m, lang=lang),
                lang=lang,
            ))
        return ', '.join(parts) + '.'


def format_onfoot_dashboard_summary(humanoid_snap: Any, ui_root: Any) -> str:
    """Format a concise Odyssey on-foot status summary line for the '/' dashboard."""
    parts: list[str] = []
    zone = getattr(humanoid_snap, 'zone', None) if humanoid_snap is not None else None
    if isinstance(zone, str) and zone and zone != 'not_on_foot':
        parts.append(zone_display_name(zone))
    vitals = getattr(humanoid_snap, 'vitals', None) if humanoid_snap is not None else None
    hhud = getattr(ui_root, 'humanoid_hud', None) if ui_root is not None else None
    suit_nm = (getattr(vitals, 'suit_name', '') if vitals is not None else '') or (
        getattr(hhud, 'suit_name', '') if hhud is not None else ''
    )
    suit_grade = getattr(vitals, 'suit_grade', None) if vitals is not None else (
        getattr(hhud, 'suit_grade', None) if hhud is not None else None
    )
    if suit_nm:
        if isinstance(suit_grade, int) and suit_grade > 0:
            parts.append(t('{suit} {g}등급', '{suit} grade {g}', suit=suit_nm, g=suit_grade))
        else:
            parts.append(suit_nm)
    health = getattr(vitals, 'health', None) if vitals is not None else None
    if isinstance(health, (int, float)):
        parts.append(t('체력 {p}%', 'Health {p}%', p=int(round(health * 100.0))))
    oxygen = getattr(vitals, 'oxygen', None) if vitals is not None else None
    if isinstance(oxygen, (int, float)):
        parts.append(t('산소 {p}%', 'Oxygen {p}%', p=int(round(oxygen * 100.0))))
    temp_k = (getattr(vitals, 'temperature_k', None) if vitals is not None else None) or (
        getattr(hhud, 'temperature_k', None) if hhud is not None else None
    )
    if isinstance(temp_k, (int, float)) and temp_k > 0.0:
        temp_c = int(round(temp_k - 273.15))
        parts.append(t('온도 {k}K ({c}°C)', 'Temperature {k} K ({c}°C)', k=int(round(temp_k)), c=temp_c))
    grav = getattr(vitals, 'gravity_g', None) if vitals is not None else None
    if isinstance(grav, (int, float)) and grav > 0.0:
        parts.append(t('중력 {g:.2f}G', 'Gravity {g:.2f} G', g=grav))
    targets = getattr(humanoid_snap, 'targets', ()) if humanoid_snap is not None else ()
    if targets:
        parts.append(t('주변 대상 {n}개', '{n} nearby targets', n=len(targets)))
    return ', '.join(parts) if parts else pick('도보 상태', 'On foot')
