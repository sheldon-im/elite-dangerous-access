"""Immutable Scaleform UI/HUD snapshot dataclasses and per-process session cache."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class UIFocusSnapshot:
    screen_kind: str
    root_class: str
    screen_label: str
    section_name: str | None
    section_label: str | None
    popup_label: str | None
    control_name: str | None
    control_class: str | None
    texts: tuple[str, ...]
    description: str | None = None
    focused_index: int | None = None
    list_count: int | None = None
    enabled: bool | None = None
    toggled: bool | None = None
    expanded: bool | None = None
    gui_focus: int | None = None
    validated: bool = True
    elapsed_ms: float | int = 0
    request_count: int = 0
    is_text_input: bool = False
    input_value: str | None = None
    is_editing: bool = False
    slot_id: int | None = None
    is_wait_state: bool = False
    # Never-silent fallback: True when the control had no readable text and `texts` holds only
    # its spoken role. class_path (root -> control short class names) is kept for the log.
    unlabelled: bool = False
    class_path: tuple[str, ...] = ()
    map_focus_meta: dict[str, Any] | None = None
    companion_texts: tuple[str, ...] = ()
    focus_locked: bool = False
    ds_context: str | None = None
    root_settled: bool | None = None
    reader_lines: tuple[str, ...] = ()  # read with Left Alt and the arrows, not part of the signature

    @property
    def signature(self) -> tuple[Any, ...]:
        return (
            self.screen_kind,
            self.root_class,
            self.screen_label,
            self.section_name,
            self.popup_label,
            self.control_name,
            self.control_class,
            self.texts,
            self.description,
            self.focused_index,
            self.enabled,
            self.toggled,
            self.expanded,
            self.is_text_input,
            self.input_value,
            self.is_editing,
            self.slot_id,
            self.is_wait_state,
            self.companion_texts,
            self.focus_locked,
        )

    def to_record(self) -> dict[str, Any]:
        return {
            'screen_kind': self.screen_kind,
            'root_class': self.root_class,
            'screen_label': self.screen_label,
            'section_name': self.section_name,
            'section_label': self.section_label,
            'popup_label': self.popup_label,
            'control_name': self.control_name,
            'control_class': self.control_class,
            'texts': list(self.texts),
            'description': self.description,
            'focused_index': self.focused_index,
            'list_count': self.list_count,
            'enabled': self.enabled,
            'toggled': self.toggled,
            'expanded': self.expanded,
            'gui_focus': self.gui_focus,
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
            'is_text_input': self.is_text_input,
            'input_value': self.input_value,
            'is_editing': self.is_editing,
            'slot_id': self.slot_id,
            'is_wait_state': self.is_wait_state,
            'unlabelled': self.unlabelled,
            'class_path': list(self.class_path),
            'map_focus_meta': self.map_focus_meta,
            'companion_texts': list(self.companion_texts),
            'focus_locked': self.focus_locked,
            'ds_context': self.ds_context,
            'root_settled': self.root_settled,
        }


class UIReadAborted(Exception):
    """Raised when a fresher keyboard input epoch supersedes an in-flight UI focus read."""


class UISessionCache:
    """Lightweight per-process slot-offset & class-name cache validated by traits address."""

    MAX_RESOURCE_CLASSES = 512

    def __init__(self, module_base: int = 0) -> None:
        self.module_base = module_base
        self.class_names: dict[int, str] = {}
        self.unqualified_traits: set[int] = set()
        self.field_offsets: dict[tuple[int, str, str], int | None] = {}
        self.cataloged_traits: set[int] = set()
        self.reflected_slot_schemas: dict[int, dict[str, tuple[str, int]]] = {}
        self._tick_reflected_traits: set[int] = set()
        self._reflection_tick_token: Any = None
        self.reflection_tick_seq: int = 0
        self.resource_classes: dict[int, str] = {}
        self.resource_roots: dict[int, int] = {}
        self.resource_holders: dict[int, int] = {}
        self.gauge_component_index: int | None = None
        self.info_component_index: int | None = None
        self.orbital_component_index: int | None = None
        self.combat_component_index: int | None = None
        self.survival_component_index: int | None = None
        self.galaxy_map_labels_component_index: int | None = None
        self.last_active_root_class: str | None = None
        self.active_root_fast: dict[str, Any] | None = None
        self.focus_managers: dict[int, dict[str, Any] | None] = {}
        self.root_managers: dict[int, dict[str, Any] | None] = {}
        self.ancestor_chains: dict[tuple[int, int], dict[str, Any]] = {}
        self.generic_sections: dict[tuple[int, int], tuple[float, Any]] = {}
        self.hud_roots_fast: dict[str, dict[str, Any]] = {}
        self.humanoid_wheel_parts: dict[int, dict[str, Any]] = {}
        # Last reading of all Fire Groups rows: key, time, rows and summary lines (screens/fire_groups.py).
        self.fire_groups: tuple | None = None
        # Last reading of the open mission: details address, time, lines and whether they settled (screens/mission_board.py).
        self.mission_page: tuple | None = None
        # Commodities Market (screens/market.py): headings of the list, details, buy window, and names of categories.
        self.market_headings: tuple | None = None
        self.market_details: tuple | None = None
        self.market_popup: tuple | None = None
        self.market_categories: dict[str, str] = {}
        self.market_careful: str | None = None  # the last focused goods, when a mission needs them and they are on board
        self._root_to_holder: dict[int, int] = {}
        self._trait_holders: dict[int, set[int]] = {}
        self._pending_trait_roots: dict[int, set[int]] = {}
        self._pending_invalidated_holders: set[int] = set()
        self._pending_unscoped_invalidation: bool = False

    def begin_tick(self, tick_token: Any = None) -> None:
        """Reset per-tick cold slot-reflection counters while keeping warm schema caches."""
        self._tick_reflected_traits.clear()
        self._reflection_tick_token = tick_token
        self.reflection_tick_seq += 1

    def bind_trait_owner(self, traits: int, *, holder_addr: int | None = None, root_addr: int | None = None) -> None:
        if holder_addr is not None:
            self._trait_holders.setdefault(traits, set()).add(holder_addr)
        elif root_addr is not None:
            mapped = self._root_to_holder.get(root_addr)
            if mapped is not None:
                self._trait_holders.setdefault(traits, set()).add(mapped)
            elif traits in self._pending_trait_roots or len(self._pending_trait_roots) < 512:
                roots = self._pending_trait_roots.setdefault(traits, set())
                if len(roots) < 64:
                    roots.add(root_addr)

    def _discard_pending_root(self, target_root: int, bind_holder: int | None = None) -> None:
        for tr, roots in list(self._pending_trait_roots.items()):
            if target_root in roots:
                roots.discard(target_root)
                if bind_holder is not None:
                    self._trait_holders.setdefault(tr, set()).add(bind_holder)
                if not roots:
                    self._pending_trait_roots.pop(tr, None)

    def _cleanup_unused_root(self, old_root: int | None) -> None:
        if old_root is not None and old_root not in self.resource_roots.values():
            self._root_to_holder.pop(old_root, None)
            self._discard_pending_root(old_root)
            for k in [key for key in self.generic_sections if key[0] == old_root]:
                self.generic_sections.pop(k, None)
            self.humanoid_wheel_parts.pop(old_root, None)

    def _drop_hud_roots_for(self, *, resource: int | None = None, holder: int | None = None) -> None:
        for k in [
            key for key, entry in self.hud_roots_fast.items()
            if (resource is not None and resource in entry.get('resources', ()))
            or (holder is not None and holder in entry.get('holders', ()))
        ]:
            self.hud_roots_fast.pop(k, None)

    def _drop_holder_caches(self, holder: int) -> None:
        self.focus_managers.pop(holder, None)
        self.root_managers.pop(holder, None)
        for key in [k for k in self.ancestor_chains if k[0] == holder]:
            self.ancestor_chains.pop(key, None)
        self._drop_hud_roots_for(holder=holder)
        self.humanoid_wheel_parts.clear()

    def get_resource_class(self, resource: int, root_addr: int | None = None, holder_addr: int | None = None) -> str | None:
        cls = self.resource_classes.get(resource)
        if cls is None or (root_addr is not None and self.resource_roots.get(resource) not in (None, root_addr)):
            return None
        if holder_addr is not None and self.resource_holders.get(resource) not in (None, holder_addr):
            return None
        return cls

    def set_resource_class(self, resource: int, cls: str, root_addr: int | None = None, holder_addr: int | None = None) -> None:
        if not cls:
            return
        if resource not in self.resource_classes and len(self.resource_classes) >= self.MAX_RESOURCE_CLASSES:
            self._evict_resource(next(iter(self.resource_classes)), track_invalidation=False)
        prev_root, prev_holder = self.resource_roots.get(resource), self.resource_holders.get(resource)
        if prev_holder is not None and holder_addr != prev_holder:
            self._drop_holder_caches(prev_holder)
            self._pending_invalidated_holders.add(prev_holder)
            self.active_root_fast = None
            self._drop_hud_roots_for(resource=resource)
        elif prev_root is not None and root_addr != prev_root:
            if prev_holder is not None:
                self._drop_holder_caches(prev_holder)
                self._pending_invalidated_holders.add(prev_holder)
            else:
                self._pending_unscoped_invalidation = True
            self.active_root_fast = None
            self._drop_hud_roots_for(resource=resource, holder=prev_holder)
        self.resource_classes[resource] = cls
        for col, val in ((self.resource_roots, root_addr), (self.resource_holders, holder_addr)):
            col.pop(resource, None) if val is None else col.__setitem__(resource, val)
        if prev_root is not None and prev_root != root_addr:
            self._cleanup_unused_root(prev_root)
        if root_addr is not None and holder_addr is not None:
            self._root_to_holder[root_addr] = holder_addr
            self._discard_pending_root(root_addr, bind_holder=holder_addr)
        elif root_addr is not None:
            self._root_to_holder.pop(root_addr, None)

    def _evict_resource(self, resource: int, *, track_invalidation: bool = True) -> None:
        old_cls = self.resource_classes.pop(resource, None)
        old_root, old_holder = self.resource_roots.pop(resource, None), self.resource_holders.pop(resource, None)
        self._drop_hud_roots_for(resource=resource)
        if old_holder is not None:
            if track_invalidation:
                self._pending_invalidated_holders.add(old_holder)
            self._drop_holder_caches(old_holder)
        elif track_invalidation and (old_cls is not None or old_root is not None):
            self._pending_unscoped_invalidation = True
        self._cleanup_unused_root(old_root)

    def invalidate_traits(self, holders: set[int] | frozenset[int] | tuple[int, ...] | list[int] | None = None) -> None:
        """Clear InstanceTraits-keyed caches, scoped to evicted holders when known."""
        self.active_root_fast = None
        if holders is not None:
            target_holders = set(holders)
        else:
            pending_holders = self._pending_invalidated_holders
            unscoped = self._pending_unscoped_invalidation
            self._pending_invalidated_holders, self._pending_unscoped_invalidation = set(), False
            if unscoped or not pending_holders:
                self.hud_roots_fast.clear()
                self.humanoid_wheel_parts.clear()
                for col in (self.class_names, self.unqualified_traits, self.field_offsets, self.cataloged_traits,
                            self.reflected_slot_schemas, self._tick_reflected_traits,
                            self.focus_managers, self.root_managers, self.ancestor_chains, self.generic_sections,
                            self._trait_holders, self._pending_trait_roots):
                    col.clear()
                self._reflection_tick_token = None
                return
            target_holders = pending_holders
        for h in target_holders:
            self._drop_holder_caches(h)
        for k in [key for key, entry in self.hud_roots_fast.items() if not entry.get('holders')]:
            self.hud_roots_fast.pop(k, None)
        all_tr = (set(self.class_names) | self.unqualified_traits | self.cataloged_traits
                  | set(self.reflected_slot_schemas)
                  | set(self._trait_holders) | {k[0] for k in self.field_offsets})
        evicted = {tr for tr in all_tr if not (o := self._trait_holders.get(tr)) or (o & target_holders)}
        for tr in evicted:
            self.class_names.pop(tr, None)
            self.unqualified_traits.discard(tr)
            self.cataloged_traits.discard(tr)
            self.reflected_slot_schemas.pop(tr, None)
            self._tick_reflected_traits.discard(tr)
            self._trait_holders.pop(tr, None)
        for k in [k for k in self.field_offsets if k[0] in evicted]:
            self.field_offsets.pop(k, None)

    def invalidate_resource(self, resource: int, *, clear_traits: bool = False) -> None:
        self._evict_resource(resource)
        self.active_root_fast = None
        if clear_traits:
            self.invalidate_traits()

    def prune_resources(self, live_resources: set[int]) -> bool:
        """Remove cached entries for resources no longer registered; return True if any removed."""
        stale = [res for res in self.resource_classes if res not in live_resources]
        for res in stale:
            self._evict_resource(res)
        for res in [r for r in (set(self.resource_roots) | set(self.resource_holders)) if r not in live_resources]:
            self._evict_resource(res)
        if stale:
            self.active_root_fast = None
            self.hud_roots_fast.clear()
        return bool(stale)

    def clear(self, module_base: int = 0) -> None:
        self.module_base = module_base
        self._pending_invalidated_holders.clear()
        self._pending_unscoped_invalidation = False
        self.hud_roots_fast.clear()
        self.humanoid_wheel_parts.clear()
        self.fire_groups = self.mission_page = None
        self.market_headings = self.market_details = self.market_popup = None
        self.market_categories = {}
        self.market_careful = None
        self.invalidate_traits()
        for col in (self.resource_classes, self.resource_roots, self.resource_holders, self._root_to_holder):
            col.clear()
        self.gauge_component_index = self.info_component_index = self.orbital_component_index = None
        self.combat_component_index = self.survival_component_index = None
        self.galaxy_map_labels_component_index = self.last_active_root_class = None


@dataclass(frozen=True)
class HudTelemetrySnapshot:
    """Verified read-only snapshot of live cockpit HUD telemetry (speed, distance, vitals)."""

    speed_text: str | None = None
    throttle_desired: float | None = None
    heat_text: str | None = None
    shield_text: str | None = None
    hull_text: str | None = None
    target_name: str | None = None
    target_type: str | None = None
    target_distance: str | None = None
    cruise_name: str | None = None
    cruise_distance: str | None = None
    cruise_speed: str | None = None
    cruise_alignment: str | None = None
    location_name: str | None = None
    heat_warning: bool = False
    hull_warning: bool = False
    fsd_cooldown_hud: bool = False
    docking_info_text: str | None = None
    docking_speed_text: str | None = None
    docking_speed_correct: bool | None = None
    docking_speed_too_fast: bool | None = None
    target_shield_state: str | None = None
    target_shield_pct: int | None = None
    target_hull_text: str | None = None
    target_info_lines: tuple[str, ...] = ()
    target_module_name: str | None = None
    target_module_health: str | None = None
    legal_plate_text: str | None = None
    mining_active: bool = False
    mining_progress: float | None = None
    mining_minigame_active: bool = False
    mining_minigame_progress: float | None = None
    mining_drill_state: int | None = None
    mining_minigame_header: str | None = None
    mining_minigame_footer: str | None = None
    mining_density_header: str | None = None
    mining_quality_header: str | None = None
    mining_drill_controls: str | None = None
    mining_prep_header: str | None = None
    mining_prep_description: str | None = None
    mining_extraction_succeeded: bool | None = None
    mining_extraction_text: str | None = None
    validated: bool = False
    elapsed_ms: int = 0
    request_count: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            'speed_text': self.speed_text,
            'throttle_desired': self.throttle_desired,
            'heat_text': self.heat_text,
            'shield_text': self.shield_text,
            'hull_text': self.hull_text,
            'target_name': self.target_name,
            'target_type': self.target_type,
            'target_distance': self.target_distance,
            'cruise_name': self.cruise_name,
            'cruise_distance': self.cruise_distance,
            'cruise_speed': self.cruise_speed,
            'cruise_alignment': self.cruise_alignment,
            'location_name': self.location_name,
            'heat_warning': self.heat_warning,
            'hull_warning': self.hull_warning,
            'fsd_cooldown_hud': self.fsd_cooldown_hud,
            'docking_info_text': self.docking_info_text,
            'docking_speed_text': self.docking_speed_text,
            'docking_speed_correct': self.docking_speed_correct,
            'docking_speed_too_fast': self.docking_speed_too_fast,
            'target_shield_state': self.target_shield_state,
            'target_shield_pct': self.target_shield_pct,
            'target_hull_text': self.target_hull_text,
            'target_info_lines': list(self.target_info_lines),
            'target_module_name': self.target_module_name,
            'target_module_health': self.target_module_health,
            'legal_plate_text': self.legal_plate_text,
            'mining_active': self.mining_active,
            'mining_progress': self.mining_progress,
            'mining_minigame_active': self.mining_minigame_active,
            'mining_minigame_progress': self.mining_minigame_progress,
            'mining_drill_state': self.mining_drill_state,
            'mining_minigame_header': self.mining_minigame_header,
            'mining_minigame_footer': self.mining_minigame_footer,
            'mining_density_header': self.mining_density_header,
            'mining_quality_header': self.mining_quality_header,
            'mining_drill_controls': self.mining_drill_controls,
            'mining_prep_header': self.mining_prep_header,
            'mining_prep_description': self.mining_prep_description,
            'mining_extraction_succeeded': self.mining_extraction_succeeded,
            'mining_extraction_text': self.mining_extraction_text,
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
        }


@dataclass(frozen=True)
class CompassSnapshot:
    """Verified read-only 3D compass (or active Cargo Scoop reticle) snapshot in Z-up ship coords.

    Coordinate axes match Synthizer default listener orientation:
    - +X = Right, -X = Left
    - +Y = Forward, -Y = Behind
    - +Z = Up, -Z = Down
    """

    active: bool = False
    in_front: bool = False
    prev_dir: int = 0
    raw_x: int = 0
    raw_y: int = 0
    vector: tuple[float, float, float] = (0.0, 1.0, 0.0)
    azimuth_deg: float = 0.0
    elevation_deg: float = 0.0
    off_axis_deg: float = 0.0
    aligned: bool = False
    validated: bool = False
    elapsed_ms: int = 0
    request_count: int = 0
    source: str = 'compass'
    scoop_in_range: bool | None = None
    scoop_out_of_cone: bool = False
    scoop_path_error: float | None = None  # predicted miss / allowed miss; 1 or less is lined up
    scoop_warning: str | None = None
    target_name: str | None = None
    target_distance: str | None = None

    def to_record(self) -> dict[str, Any]:
        rec: dict[str, Any] = {
            'active': self.active,
            'in_front': self.in_front,
            'prev_dir': self.prev_dir,
            'raw_x': self.raw_x,
            'raw_y': self.raw_y,
            'vector': list(self.vector),
            'azimuth_deg': self.azimuth_deg,
            'elevation_deg': self.elevation_deg,
            'off_axis_deg': self.off_axis_deg,
            'aligned': self.aligned,
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
            'source': self.source,
        }
        if self.scoop_in_range is not None:
            rec['scoop_in_range'] = self.scoop_in_range
        if self.scoop_out_of_cone:
            rec['scoop_out_of_cone'] = True
        if self.scoop_path_error is not None:
            rec['scoop_path_error'] = self.scoop_path_error
        if self.scoop_warning is not None:
            rec['scoop_warning'] = self.scoop_warning
        if self.target_name is not None:
            rec['target_name'] = self.target_name
        if self.target_distance is not None:
            rec['target_distance'] = self.target_distance
        return rec


@dataclass(frozen=True)
class ShipComputerSnapshot:
    """Verified read-only snapshot of CockpitInfoPanelApp ship computer feed & alarms."""

    log_last_index: int | None = None
    log_num_added: int | None = None
    log_any_visible: bool = False
    new_log_entries: tuple[str, ...] = ()
    middle_notification: str | None = None
    right_notification: str | None = None
    alarm_text: str | None = None
    flight_alarm_text: str | None = None
    generic_message: str | None = None
    life_support_visible: bool = False
    life_support_time: str | None = None
    danger_visible: bool = False
    navigation_alarm_state: int = 0
    proximity_alarm_state: int = 0
    missile_alarm_state: int = 0
    flight_alarm_state: int = 0
    alarm_active: bool = False
    flight_alarm_active: bool = False
    validated: bool = False
    elapsed_ms: int = 0
    request_count: int = 0
    life_support_label: str | None = None
    objectives: tuple[dict[str, Any], ...] = ()
    headlocked_text: str | None = None
    tutorial_checklist: tuple[str, ...] = ()
    tutorial_control_info: str | None = None
    material_scan_visible: bool = False
    material_scan_remaining_header: str | None = None
    material_scan_remaining_value: str | None = None
    material_scan_details_header: str | None = None
    material_scan_page: int | None = None
    material_scan_total_pages: int | None = None
    material_scan_rows: tuple[dict[str, str], ...] = ()
    motherlode_detonation_visible: bool = False
    motherlode_time_header: str | None = None
    motherlode_time_value: str | None = None
    motherlode_yield_header: str | None = None
    motherlode_yield_status: str | None = None
    motherlode_detonation_succeeded: bool | None = None
    motherlode_detonation_text: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            'log_last_index': self.log_last_index,
            'log_num_added': self.log_num_added,
            'log_any_visible': self.log_any_visible,
            'new_log_entries': list(self.new_log_entries),
            'middle_notification': self.middle_notification,
            'right_notification': self.right_notification,
            'alarm_text': self.alarm_text,
            'flight_alarm_text': self.flight_alarm_text,
            'generic_message': self.generic_message,
            'life_support_visible': self.life_support_visible,
            'life_support_time': self.life_support_time,
            'life_support_label': self.life_support_label,
            'danger_visible': self.danger_visible,
            'navigation_alarm_state': self.navigation_alarm_state,
            'proximity_alarm_state': self.proximity_alarm_state,
            'missile_alarm_state': self.missile_alarm_state,
            'flight_alarm_state': self.flight_alarm_state,
            'alarm_active': self.alarm_active,
            'flight_alarm_active': self.flight_alarm_active,
            'objectives': [dict(item) for item in self.objectives],
            'headlocked_text': self.headlocked_text,
            'tutorial_checklist': list(self.tutorial_checklist),
            'tutorial_control_info': self.tutorial_control_info,
            'material_scan_visible': self.material_scan_visible,
            'material_scan_remaining_header': self.material_scan_remaining_header,
            'material_scan_remaining_value': self.material_scan_remaining_value,
            'material_scan_details_header': self.material_scan_details_header,
            'material_scan_page': self.material_scan_page,
            'material_scan_total_pages': self.material_scan_total_pages,
            'material_scan_rows': [dict(item) for item in self.material_scan_rows],
            'motherlode_detonation_visible': self.motherlode_detonation_visible,
            'motherlode_time_header': self.motherlode_time_header,
            'motherlode_time_value': self.motherlode_time_value,
            'motherlode_yield_header': self.motherlode_yield_header,
            'motherlode_yield_status': self.motherlode_yield_status,
            'motherlode_detonation_succeeded': self.motherlode_detonation_succeeded,
            'motherlode_detonation_text': self.motherlode_detonation_text,
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
        }


@dataclass(frozen=True)
class OrbitalHudSnapshot:
    """Verified live snapshot of OrbitalHudApp (pitch, roll, heading, altitude, gravity, landing guide)."""
    active: bool
    pitch_deg: float | None = None
    roll_deg: float | None = None
    raw_horizon_rotation_deg: float | None = None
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
    landing_guide_shown: bool = False
    landing_guide_state: int = 0
    suitable_terrain: bool = False
    landing_locked: bool = False
    pitch_lock_ratio: float | None = None
    roll_lock_ratio: float | None = None
    landing_feedback: str | None = None
    rate_of_descent_shown: bool = False
    rate_of_descent_danger: bool = False
    spectrometer_shown: bool = False
    spectrometer_sweep_x: float | None = None
    spectrometer_signals: tuple[SpectrometerSignalSnapshot, ...] = ()
    validated: bool = False
    elapsed_ms: int = 0
    request_count: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            'active': self.active,
            'pitch_deg': self.pitch_deg,
            'roll_deg': self.roll_deg,
            'raw_horizon_rotation_deg': self.raw_horizon_rotation_deg,
            'heading_deg': self.heading_deg,
            'pitch_sweet_min': self.pitch_sweet_min,
            'pitch_sweet_max': self.pitch_sweet_max,
            'pitch_danger_min': self.pitch_danger_min,
            'pitch_danger_max': self.pitch_danger_max,
            'altitude_text': self.altitude_text,
            'altitude_ratio': self.altitude_ratio,
            'marker_low_text': self.marker_low_text,
            'marker_high_text': self.marker_high_text,
            'gravity_g': self.gravity_g,
            'landing_guide_shown': self.landing_guide_shown,
            'landing_guide_state': self.landing_guide_state,
            'suitable_terrain': self.suitable_terrain,
            'landing_locked': self.landing_locked,
            'pitch_lock_ratio': self.pitch_lock_ratio,
            'roll_lock_ratio': self.roll_lock_ratio,
            'landing_feedback': self.landing_feedback,
            'rate_of_descent_shown': self.rate_of_descent_shown,
            'rate_of_descent_danger': self.rate_of_descent_danger,
            'spectrometer_shown': self.spectrometer_shown,
            'spectrometer_sweep_x': self.spectrometer_sweep_x,
            'spectrometer_signals': [s.to_record() for s in self.spectrometer_signals],
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
        }


@dataclass(frozen=True)
class WeaponSlotSnapshot:
    """Verified read-only snapshot of one active hardpoint or utility slot on CockpitHUDRingApp."""

    name: str | None = None
    side: str | None = None
    is_utility: bool = False
    status_code: int | None = None
    status_name: str | None = None
    status_text: str | None = None
    blocked_by_ui_mode: bool = False
    analysis_mode: bool | None = None
    tracking: bool = False

    def to_record(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'side': self.side,
            'is_utility': self.is_utility,
            'status_code': self.status_code,
            'status_name': self.status_name,
            'status_text': self.status_text,
            'blocked_by_ui_mode': self.blocked_by_ui_mode,
            'analysis_mode': self.analysis_mode,
            'tracking': self.tracking,
        }


@dataclass(frozen=True)
class TargetSightSnapshot:
    """Verified read-only snapshot of active combat reticles in TargetSightsApp."""

    leading_sight_visible: bool = False
    subtarget_box_visible: bool = False
    gunsight_state: int | None = None
    gunsight_firing: bool = False
    gunsight_lock_text: str | None = None
    missile_locking: bool = False
    missile_locked: bool = False
    mining_marker_count: int = 0
    mining_marker_highlighted: bool = False
    mining_marker_ignored: bool = False
    mining_marker_highlighted_count: int = 0
    mining_marker_ignored_count: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            'leading_sight_visible': self.leading_sight_visible,
            'subtarget_box_visible': self.subtarget_box_visible,
            'gunsight_state': self.gunsight_state,
            'gunsight_firing': self.gunsight_firing,
            'gunsight_lock_text': self.gunsight_lock_text,
            'missile_locking': self.missile_locking,
            'missile_locked': self.missile_locked,
            'mining_marker_count': self.mining_marker_count,
            'mining_marker_highlighted': self.mining_marker_highlighted,
            'mining_marker_ignored': self.mining_marker_ignored,
            'mining_marker_highlighted_count': self.mining_marker_highlighted_count,
            'mining_marker_ignored_count': self.mining_marker_ignored_count,
        }


@dataclass(frozen=True)
class CombatHudSnapshot:
    """Verified read-only snapshot of live CockpitHUDRingApp hardpoints and TargetSightsApp sights."""

    hardpoints: tuple[WeaponSlotSnapshot, ...] = ()
    utility_hardpoints: tuple[WeaponSlotSnapshot, ...] = ()
    analysis_mode: bool | None = None
    show_firegroup_warning: bool = False
    firegroup_lhs: str | None = None
    firegroup_rhs: str | None = None
    target_sights: TargetSightSnapshot = TargetSightSnapshot()
    validated: bool = False
    elapsed_ms: int = 0
    request_count: int = 0

    @property
    def weapons(self) -> tuple[WeaponSlotSnapshot, ...]:
        return self.hardpoints + self.utility_hardpoints

    @property
    def leading_sight_visible(self) -> bool:
        return bool(self.target_sights is not None and self.target_sights.leading_sight_visible)

    @property
    def subtarget_box_visible(self) -> bool:
        return bool(self.target_sights is not None and self.target_sights.subtarget_box_visible)

    @property
    def gunsight_state(self) -> int | None:
        return None if self.target_sights is None else self.target_sights.gunsight_state

    @property
    def gunsight_firing(self) -> bool:
        return bool(self.target_sights is not None and self.target_sights.gunsight_firing)

    @property
    def gunsight_lock_text(self) -> str | None:
        return None if self.target_sights is None else self.target_sights.gunsight_lock_text

    @property
    def missile_locking(self) -> bool:
        return bool(self.target_sights is not None and self.target_sights.missile_locking)

    @property
    def missile_locked(self) -> bool:
        return bool(self.target_sights is not None and self.target_sights.missile_locked)

    def to_record(self) -> dict[str, Any]:
        return {
            'hardpoints': [hp.to_record() for hp in self.hardpoints],
            'utility_hardpoints': [uhp.to_record() for uhp in self.utility_hardpoints],
            'analysis_mode': self.analysis_mode,
            'show_firegroup_warning': self.show_firegroup_warning,
            'firegroup_lhs': self.firegroup_lhs,
            'firegroup_rhs': self.firegroup_rhs,
            'target_sights': self.target_sights.to_record(),
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
        }


@dataclass(frozen=True)
class ToastNotification:
    """Verified active toast notification from NotificationsApp (components::Notification)."""

    label: str | None = None
    description: str | None = None
    colour: int | None = None
    colour_name: str | None = None
    show_legal_icon: bool = False

    def to_record(self) -> dict[str, Any]:
        return {
            'label': self.label,
            'description': self.description,
            'colour': self.colour,
            'colour_name': self.colour_name,
            'show_legal_icon': self.show_legal_icon,
        }


@dataclass(frozen=True)
class HyperspaceSystemInfo:
    """Verified hyperspace jump timer & destination system info from CockpitInfoPanelApp."""

    timer_type: int | None = None
    timer_type_name: str | None = None
    message: str | None = None
    label: str | None = None
    warning: str | None = None
    abort_label: str | None = None
    destination_system: str | None = None
    region_name: str | None = None
    stats: tuple[str, ...] = ()

    @property
    def security_text(self) -> str | None:
        sec_tokens = ('security', 'anarchy', 'lawless', 'hostile', '보안', '무법', '적대')
        for item in self.stats:
            low = item.casefold()
            if any(tok in low for tok in sec_tokens):
                return item
        return None

    @property
    def allegiance_text(self) -> str | None:
        sec = self.security_text
        alleg_tokens = ('federation', 'empire', 'alliance', 'independent', 'thargoid', 'guardian', '연방', '제국', '동맹', '독립')
        for item in self.stats:
            if item == sec:
                continue
            low = item.casefold()
            if any(tok in low for tok in alleg_tokens):
                return item
        for item in self.stats:
            if item != sec:
                return item
        return None

    def to_record(self) -> dict[str, Any]:
        return {
            'timer_type': self.timer_type,
            'timer_type_name': self.timer_type_name,
            'message': self.message,
            'label': self.label,
            'warning': self.warning,
            'abort_label': self.abort_label,
            'destination_system': self.destination_system,
            'region_name': self.region_name,
            'stats': list(self.stats),
        }


@dataclass(frozen=True)
class SurvivalHudSnapshot:
    """Verified read-only snapshot of Interdiction, Fuel Scoop, Notifications, and Hyperspace HUDs."""

    interdiction_active: bool = False
    interdiction_escape_progress: float | None = None
    interdiction_tether_progress: float | None = None
    fuel_scoop_active: bool = False
    fuel_scoop_active_text: str | None = None
    fuel_scoop_rate_text: str | None = None
    fuel_scoop_heat_text: str | None = None
    fuel_scoop_heat_value: float | None = None
    fuel_scoop_pace: float | None = None
    notifications: tuple[ToastNotification, ...] = ()
    hyperspace_info: HyperspaceSystemInfo | None = None
    validated: bool = False
    elapsed_ms: int = 0
    request_count: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            'interdiction_active': self.interdiction_active,
            'interdiction_escape_progress': self.interdiction_escape_progress,
            'interdiction_tether_progress': self.interdiction_tether_progress,
            'fuel_scoop_active': self.fuel_scoop_active,
            'fuel_scoop_active_text': self.fuel_scoop_active_text,
            'fuel_scoop_rate_text': self.fuel_scoop_rate_text,
            'fuel_scoop_heat_text': self.fuel_scoop_heat_text,
            'fuel_scoop_heat_value': self.fuel_scoop_heat_value,
            'fuel_scoop_pace': self.fuel_scoop_pace,
            'notifications': [n.to_record() for n in self.notifications],
            'hyperspace_info': self.hyperspace_info.to_record() if self.hyperspace_info is not None else None,
            'validated': self.validated,
            'elapsed_ms': self.elapsed_ms,
            'request_count': self.request_count,
        }


@dataclass(frozen=True)
class SpectrometerSignalSnapshot:
    """Verified read-only snapshot of one model::Signal in OrbitalHudApp.spectrometer."""

    bit_data: int = 0
    strength: float = 0.0
    descriptor: int = 0
    is_noise: bool = False

    def to_record(self) -> dict[str, Any]:
        return {
            'bit_data': self.bit_data,
            'strength': self.strength,
            'descriptor': self.descriptor,
            'is_noise': self.is_noise,
        }
