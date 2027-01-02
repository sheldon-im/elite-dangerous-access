"""Single read-only DataFlowHub unifying native DataStore, ExternalToolsDataStore, and delta events."""
from __future__ import annotations

from collections import deque
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.core.datastore import DataStoreBridge
from native.collector.packet_session import PacketAnchorChanged
from native.core.status import LiveStatusSnapshot, NativeStatusBridge

from .datastore_views import (
    parse_commander_view,
    parse_comms_notifications_view,
    parse_game_session_view,
    parse_inventory_modules_view,
    parse_location_route_view,
    parse_missions_view,
)
from .entity_readers import NativeEntityContext, NativeEntityContextReader
from .galaxy_map_reader import NativeGalaxyMapReader
from .loadout_readers import NativeLoadoutCargoReader
from .mining_reader import NativeMiningDataReader
from .mission_reader import NativeActiveMissionsReader
from .models import (
    CargoItemView,
    DataFlowEvent,
    DataFlowSnapshot,
    GalaxyMapSnapshot,
    MissionItemView,
    ModuleItemView,
    RefineryView,
    ResourceIgnoreListView,
    RouteHop,
)
from .route_reader import NativeRouteReader

# High-value DataStore root contexts queried by DataFlowHub (in priority order).
_DATA_FLOW_ROOT_CONTEXTS: tuple[str, ...] = (
    'gameState',
    'PlayerData',
    'CommanderMenuData',
    'Spaceship',
    'MissionBoard',
    'GalaxyMap',
    'StarportMenu',
    'ServerStatus',
)
_ROOT_SUBTREE_DEPTH: dict[str, int] = {
    'gameState': 2,
    'PlayerData': 3,
    'CommanderMenuData': 3,
    'Spaceship': 3,
    'MissionBoard': 2,
    'GalaxyMap': 3,
    'StarportMenu': 2,
    'ServerStatus': 2,
}
_EXTRA_CONTEXT_EXCLUDED: frozenset[str] = frozenset(_DATA_FLOW_ROOT_CONTEXTS) | {'HumanoidHUDDataStore'}
_EXTRA_CONTEXT_MAX_DEPTH = 2
_EXTRA_CONTEXT_MAX_NODES = 64


def _select_extra_roots(avail_roots: Any, max_extra_roots: int) -> list[str]:
    cap = max(0, int(max_extra_roots))
    if cap == 0 or not avail_roots:
        return []
    selected: list[str] = []
    seen: set[str] = set()
    for raw_name in avail_roots:
        if not isinstance(raw_name, str) or not raw_name:
            continue
        if raw_name in _EXTRA_CONTEXT_EXCLUDED or raw_name in seen:
            continue
        seen.add(raw_name)
        selected.append(raw_name)
        if len(selected) >= cap:
            break
    return selected


def _bound_extra_tree(
    tree: dict[str, Any],
    *,
    max_depth: int = _EXTRA_CONTEXT_MAX_DEPTH,
    max_nodes: int = _EXTRA_CONTEXT_MAX_NODES,
) -> dict[str, Any]:
    budget = [max(0, int(max_nodes))]

    def _walk(node: dict[str, Any], depth: int) -> dict[str, Any]:
        if budget[0] <= 0 or depth > max_depth:
            return {}
        out: dict[str, Any] = {}
        for key, val in node.items():
            if budget[0] <= 0:
                break
            budget[0] -= 1
            if isinstance(val, dict):
                out[key] = _walk(val, depth + 1) if depth < max_depth else {}
            else:
                out[key] = val
        return out

    return _walk(tree, 1)


class DataFlowHub:
    """Central read-only query hub for non-ship game data, backed by native RAM.

    Reads Frontier's live DataStore, ExternalToolsDataStore (StatusManager), and
    1-hop component pools directly so Status, Cargo, NavRoute, ModulesInfo, and
    always-on Loadout/Missions/Location snapshots require zero companion JSON I/O.
    """

    def __init__(
        self,
        *,
        datastore_bridge: DataStoreBridge | None = None,
        status_bridge: NativeStatusBridge | None = None,
        entity_reader: NativeEntityContextReader | None = None,
        loadout_reader: NativeLoadoutCargoReader | None = None,
        mission_reader: NativeActiveMissionsReader | None = None,
        route_reader: NativeRouteReader | None = None,
        galaxy_map_reader: NativeGalaxyMapReader | None = None,
        mining_reader: NativeMiningDataReader | None = None,
    ) -> None:
        self.datastore = datastore_bridge or DataStoreBridge()
        self.status_bridge = status_bridge or NativeStatusBridge()
        self.entity_reader = entity_reader or NativeEntityContextReader()
        self.loadout_reader = loadout_reader or NativeLoadoutCargoReader()
        self.mission_reader = mission_reader or NativeActiveMissionsReader()
        self.route_reader = route_reader or NativeRouteReader()
        self.galaxy_map_reader = galaxy_map_reader or NativeGalaxyMapReader()
        self.mining_reader = mining_reader or NativeMiningDataReader()
        self._identity: tuple[int | None, str | None, str, int] | None = None
        self._generation: int = 0
        self._latest: DataFlowSnapshot | None = None
        self._cached_subtrees: dict[str, tuple[Any, float]] = {}
        self._etds_subsystems: dict[str, int] = {}
        self._prev_status_flags: int | None = None
        self._last_loadout_sig: tuple[Any, ...] | None = None
        self._last_location_sig: tuple[Any, ...] | None = None
        self._last_missions_sig: tuple[Any, ...] | None = None
        self._prev_hull_bucket: int | None = None
        self._events: deque[DataFlowEvent] = deque(maxlen=128)
        self._zero_frame_drops: int = 0
        self._last_ship_entity_addr: int = 0

    def invalidate(self) -> None:
        self.datastore.invalidate()
        self.status_bridge.invalidate()
        self.entity_reader.invalidate()
        self.loadout_reader.invalidate()
        self.mission_reader.invalidate()
        self.route_reader.invalidate()
        self.galaxy_map_reader.invalidate()
        self.mining_reader.invalidate()
        self._identity = None
        self._latest = None
        self._cached_subtrees.clear()
        self._etds_subsystems.clear()
        self._prev_status_flags = None
        self._last_loadout_sig = None
        self._last_location_sig = None
        self._last_missions_sig = None
        self._prev_hull_bucket = None
        self._events.clear()
        self._zero_frame_drops = 0
        self._last_ship_entity_addr = 0

    def _ensure_identity(self, session, game: dict[str, Any] | None) -> tuple[bool, str]:
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return False, ''
        s_bid = getattr(session, 'build_id', None)
        g_bid = game.get('build_id') if isinstance(game, dict) else None
        bid = str(s_bid or g_bid or '')
        if not bid:
            return False, ''
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            return False, ''
        s_game = getattr(session, 'game', None)
        pid_raw = (game.get('pid') if isinstance(game, dict) else None) or (s_game.get('pid') if isinstance(s_game, dict) else None)
        pid = int(pid_raw) if isinstance(pid_raw, int) else None
        creation_raw = (game.get('creation') if isinstance(game, dict) else None) or (s_game.get('creation') if isinstance(s_game, dict) else None)
        creation = str(creation_raw) if creation_raw is not None else None
        cur_id = (pid, creation, bid, mb)
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id
        return True, bid

    def latest_snapshot(self) -> DataFlowSnapshot | None:
        return self._latest

    def query(self, domain: str) -> Any:
        snap = self._latest
        if snap is None:
            return None
        return snap.query(domain)

    def drain_events(self) -> list[DataFlowEvent]:
        out = list(self._events)
        self._events.clear()
        return out

    def status(self) -> dict[str, Any]:
        snap = self._latest
        return {
            'ready': snap is not None,
            'generation': self._generation,
            'captured_mono': snap.captured_mono if snap is not None else 0.0,
            'source_roots': list(snap.source_roots) if snap is not None else [],
            'entity_pools': list(snap.entity_pools) if snap is not None else [],
            'etds_subsystem_count': len(self._etds_subsystems),
            'module_count': len(snap.inventory_modules.modules) if snap is not None else 0,
            'cargo_item_count': len(snap.inventory_modules.cargo_items) if snap is not None else 0,
            'active_mission_count': snap.missions.active_count if snap is not None else 0,
            'refinery_installed': bool(snap.refinery.installed) if (snap is not None and snap.refinery is not None) else False,
            'refinery_occupied_bins': snap.refinery.occupied_bins if (snap is not None and snap.refinery is not None) else 0,
            'ignored_resource_count': len(snap.ignore_list.ignored_resources) if (snap is not None and snap.ignore_list is not None) else 0,
            'route_hop_count': len(snap.location_route.route_hops) if snap is not None else 0,
            'zero_frame_drops': self._zero_frame_drops,
            'pending_events': len(self._events),
        }

    @staticmethod
    def _hull_bucket(hull_ratio: float) -> int:
        return sum(1 for thr in (0.20, 0.40, 0.60, 0.80) if hull_ratio > thr)

    def _append_event(self, kind: str, domain: str, payload: dict[str, Any], now_mono: float) -> None:
        self._events.append(DataFlowEvent(kind=kind, domain=domain, payload=payload, observed_mono=now_mono))

    def _emit_deltas(
        self,
        prev: DataFlowSnapshot | None,
        cur: DataFlowSnapshot,
        *,
        ship_snapshot: Any = None,
        status_snapshot: LiveStatusSnapshot | None,
        now_mono: float,
    ) -> None:
        emitted_location_transition = False
        is_docked: bool | None = None
        in_main_ship = False
        # 1. Verified flight-regime / docking transitions from live StatusManager flags
        #    (replaces Journal SupercruiseEntry/Exit, Docked/Undocked, Touchdown/Liftoff, FSDJump).
        if status_snapshot is not None and not status_snapshot.is_transient_zero_frame:
            flags = int(status_snapshot.flags)
            is_docked = bool(flags & 1)
            in_main_ship = bool(flags & (1 << 24))
            in_vehicle = bool(flags & ((1 << 24) | (1 << 25) | (1 << 26)))
            prev_flags = self._prev_status_flags
            self._prev_status_flags = flags
            prev_in_vehicle = bool(prev_flags & ((1 << 24) | (1 << 25) | (1 << 26))) if prev_flags is not None else False
            if prev_flags is not None and flags != prev_flags and prev_in_vehicle and in_vehicle:
                def _bit(val: int, idx: int) -> bool:
                    return bool(val & (1 << idx))

                docked_now, docked_prev = _bit(flags, 0), _bit(prev_flags, 0)
                landed_now, landed_prev = _bit(flags, 1), _bit(prev_flags, 1)
                sc_now, sc_prev = _bit(flags, 4), _bit(prev_flags, 4)
                jump_now, jump_prev = _bit(flags, 30), _bit(prev_flags, 30)

                if docked_now and not docked_prev:
                    emitted_location_transition = True
                    self._append_event('Docked', 'location_route', {
                        'event': 'Docked',
                        'StarSystem': cur.location_route.star_system,
                        'StationName': cur.location_route.station_name or cur.location_route.destination_name,
                    }, now_mono)
                elif not docked_now and docked_prev:
                    emitted_location_transition = True
                    self._append_event('Undocked', 'location_route', {
                        'event': 'Undocked',
                        'StationName': prev.location_route.station_name if prev is not None else cur.location_route.station_name,
                    }, now_mono)

                if landed_now and not landed_prev:
                    self._append_event('Touchdown', 'location_route', {
                        'event': 'Touchdown', 'Body': cur.location_route.body_name,
                    }, now_mono)
                elif not landed_now and landed_prev:
                    self._append_event('Liftoff', 'location_route', {
                        'event': 'Liftoff', 'Body': cur.location_route.body_name,
                    }, now_mono)

                if jump_now and not jump_prev:
                    self._append_event('StartJump', 'location_route', {
                        'event': 'StartJump',
                        'JumpType': 'Hyperspace',
                        'StarSystem': cur.location_route.destination_system or cur.location_route.destination_name,
                    }, now_mono)
                elif not jump_now and jump_prev:
                    emitted_location_transition = True
                    self._append_event('FSDJump', 'location_route', {
                        'event': 'FSDJump',
                        'StarSystem': cur.location_route.star_system or cur.location_route.destination_system,
                    }, now_mono)
                elif sc_now and not sc_prev:
                    self._append_event('SupercruiseEntry', 'location_route', {
                        'event': 'SupercruiseEntry',
                        'StarSystem': cur.location_route.star_system,
                    }, now_mono)
                elif not sc_now and sc_prev and not docked_now:
                    self._append_event('SupercruiseExit', 'location_route', {
                        'event': 'SupercruiseExit',
                        'StarSystem': cur.location_route.star_system,
                        'Body': cur.location_route.destination_name or cur.location_route.body_name,
                    }, now_mono)

        # 1b. Silent native Loadout & Location sync events (replaces Journal Loadout/Location bootstrap)
        inv = cur.inventory_modules
        ship_fuel = getattr(ship_snapshot, 'fuel', None) if ship_snapshot is not None else None
        ship_def = getattr(ship_snapshot, 'defence', None) if ship_snapshot is not None else None
        fuel_cap = getattr(ship_fuel, 'main_capacity', None) if ship_fuel is not None else None
        fuel_res_cap = getattr(ship_fuel, 'reservoir_capacity', None) if ship_fuel is not None else None
        loadout_sig = (
            inv.ship_type,
            inv.ship_name,
            inv.ship_ident,
            inv.cargo_capacity,
            round(fuel_cap, 2) if isinstance(fuel_cap, (int, float)) and fuel_cap > 0 else None,
            len(inv.modules),
        )
        if any(x not in ('', None, 0) for x in loadout_sig) and loadout_sig != self._last_loadout_sig:
            self._last_loadout_sig = loadout_sig
            loadout_payload: dict[str, Any] = {'event': 'Loadout'}
            if inv.ship_type:
                loadout_payload['Ship'] = inv.ship_type
            if inv.ship_name:
                loadout_payload['ShipName'] = inv.ship_name
            if inv.ship_ident:
                loadout_payload['ShipIdent'] = inv.ship_ident
            if inv.cargo_capacity is not None:
                loadout_payload['CargoCapacity'] = inv.cargo_capacity
            if isinstance(fuel_cap, (int, float)) and fuel_cap > 0:
                loadout_payload['FuelCapacity'] = {
                    'Main': round(float(fuel_cap), 4),
                    'Reserve': round(float(fuel_res_cap), 4) if isinstance(fuel_res_cap, (int, float)) and fuel_res_cap >= 0 else 0.0,
                }
            hull_r = getattr(ship_def, 'hull_ratio', None) if ship_def is not None else None
            if isinstance(hull_r, (int, float)) and 0.0 <= float(hull_r) <= 1.0:
                loadout_payload['HullHealth'] = round(float(hull_r), 4)
            if inv.modules:
                loadout_payload['Modules'] = cur.to_modules_info_dict()['Modules']
            self._events.append(DataFlowEvent(
                kind='Loadout',
                domain='inventory_modules',
                payload=loadout_payload,
                observed_mono=now_mono,
            ))

        loc = cur.location_route
        loc_sig = (loc.star_system, is_docked, loc.station_name if is_docked is True else '')
        if loc.star_system and loc_sig != self._last_location_sig:
            self._last_location_sig = loc_sig
            if not emitted_location_transition:
                loc_payload: dict[str, Any] = {
                    'event': 'Location',
                    'StarSystem': loc.star_system,
                }
                if is_docked is not None:
                    loc_payload['Docked'] = is_docked
                if is_docked is True and loc.station_name:
                    loc_payload['StationName'] = loc.station_name
                    if loc.station_type:
                        loc_payload['StationType'] = loc.station_type
                self._events.append(DataFlowEvent(
                    kind='Location',
                    domain='location_route',
                    payload=loc_payload,
                    observed_mono=now_mono,
                ))

        # 1b-2. Silent native Missions snapshot event (syncs AccessibilityEngine._active_missions)
        missions_sig = tuple(
            (m.mission_id, m.name, m.destination_system, m.destination_station, m.reward)
            for m in cur.missions.active
        )
        if missions_sig != self._last_missions_sig and (missions_sig or self._last_missions_sig is not None):
            self._last_missions_sig = missions_sig
            active_entries: list[dict[str, Any]] = []
            for m in cur.missions.active:
                try:
                    mid_int = int(m.mission_id)
                except (TypeError, ValueError):
                    continue
                entry: dict[str, Any] = {'MissionID': mid_int}
                # Omit 'LocalisedName' so AccessibilityEngine preserves authentic Journal
                # MissionAccepted LocalisedName; omit generic English 'Mission <id>' fallback
                # so dashboard._format_mission_name uses its KO/EN bilingual fallback.
                clean_name = (m.name or '').strip()
                if clean_name and clean_name != f'Mission {mid_int}':
                    entry['Name'] = clean_name
                if m.faction:
                    entry['Faction'] = m.faction
                if m.destination_system:
                    entry['DestinationSystem'] = m.destination_system
                if m.destination_station:
                    entry['DestinationStation'] = m.destination_station
                if m.reward is not None:
                    entry['Reward'] = m.reward
                active_entries.append(entry)
            self._events.append(DataFlowEvent(
                kind='Missions',
                domain='missions',
                payload={'event': 'Missions', 'Active': active_entries},
                observed_mono=now_mono,
            ))

        # 1c. Native HullDamage threshold crossing (80/60/40/20%) from live DefenceSystem
        hull_ratio = getattr(ship_def, 'hull_ratio', None) if ship_def is not None else None
        if in_main_ship and isinstance(hull_ratio, (int, float)) and 0.0 <= float(hull_ratio) <= 1.0:
            cur_bucket = self._hull_bucket(float(hull_ratio))
            prev_bucket = self._prev_hull_bucket
            self._prev_hull_bucket = cur_bucket
            if prev_bucket is not None and cur_bucket < prev_bucket:
                self._events.append(DataFlowEvent(
                    kind='HullDamage',
                    domain='ship_defence',
                    payload={
                        'event': 'HullDamage',
                        'Health': round(float(hull_ratio), 4),
                        'PlayerPilot': True,
                    },
                    observed_mono=now_mono,
                ))

        if prev is None:
            return

        # 2. Route updates / clears
        if cur.location_route.route_hops != prev.location_route.route_hops:
            if cur.location_route.route_hops:
                self._events.append(DataFlowEvent(
                    kind='NavRoute',
                    domain='location_route',
                    payload=cur.to_nav_route_dict(),
                    observed_mono=now_mono,
                ))
            else:
                self._events.append(DataFlowEvent(
                    kind='NavRouteClear',
                    domain='location_route',
                    payload={'event': 'NavRouteClear'},
                    observed_mono=now_mono,
                ))

        # 3. Cargo count changes
        if cur.inventory_modules.cargo_used != prev.inventory_modules.cargo_used:
            self._events.append(DataFlowEvent(
                kind='CargoChanged',
                domain='inventory_modules',
                payload={
                    'previous': prev.inventory_modules.cargo_used,
                    'current': cur.inventory_modules.cargo_used,
                    'capacity': cur.inventory_modules.cargo_capacity,
                },
                observed_mono=now_mono,
            ))

        # 4. Credits changes (transactions without Journal MarketBuy/Sell/Refuel/Repair handlers)
        prev_cr = prev.commander.credits
        cur_cr = cur.commander.credits
        if prev_cr is not None and cur_cr is not None and cur_cr != prev_cr:
            self._events.append(DataFlowEvent(
                kind='CreditsChanged',
                domain='commander',
                payload={'previous': prev_cr, 'current': cur_cr, 'delta': cur_cr - prev_cr},
                observed_mono=now_mono,
            ))

        # 5. New native Ship Computer / Info Panel messages
        for msg in cur.comms.new_messages:
            self._events.append(DataFlowEvent(
                kind='ShipMessage',
                domain='comms',
                payload={'text': msg},
                observed_mono=now_mono,
            ))

    def _read_datastore_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        include_extra_contexts: bool,
        max_extra_roots: int,
    ) -> tuple[list[str] | None, dict[str, Any], dict[str, Any]]:
        specs = tuple(
            (ctx_name, _ROOT_SUBTREE_DEPTH.get(ctx_name, 2), 4096)
            for ctx_name in _DATA_FLOW_ROOT_CONTEXTS
        )
        read_capture_fn = getattr(self.datastore, 'read_subtrees_with_capture', None)
        decode_capture_fn = getattr(self.datastore, 'decode_captured_subtrees', None)
        batch_fn = getattr(self.datastore, 'read_subtrees', None)
        extra_trees: dict[str, Any] = {}
        if callable(read_capture_fn) and callable(decode_capture_fn):
            capture_res = read_capture_fn(session, game, specs)
            if capture_res is None:
                return None, {}, {}
            avail_roots, trees, capture = capture_res
            if include_extra_contexts:
                extra_names = _select_extra_roots(avail_roots, max_extra_roots)
                if extra_names:
                    extra_specs = tuple((n, _EXTRA_CONTEXT_MAX_DEPTH, _EXTRA_CONTEXT_MAX_NODES) for n in extra_names)
                    _, extra_trees = decode_capture_fn(session, capture, extra_specs)
            return avail_roots, trees, extra_trees
        if callable(batch_fn):
            batch_res = batch_fn(session, game, specs)
            if batch_res is None:
                return None, {}, {}
            avail_roots, trees = batch_res
            if include_extra_contexts:
                extra_names = _select_extra_roots(avail_roots, max_extra_roots)
                if extra_names:
                    extra_specs = tuple((n, _EXTRA_CONTEXT_MAX_DEPTH, _EXTRA_CONTEXT_MAX_NODES) for n in extra_names)
                    extra_res = batch_fn(session, game, extra_specs)
                    if extra_res is not None:
                        _, extra_trees = extra_res
            return avail_roots, trees, extra_trees
        avail_roots = self.datastore.list_root_contexts(session, game)
        if avail_roots is None:
            return None, {}, {}
        avail_set = set(avail_roots)
        trees: dict[str, Any] = {}
        for ctx_name in _DATA_FLOW_ROOT_CONTEXTS:
            if ctx_name in avail_set:
                sub = self.datastore.read_subtree(session, game, ctx_name, max_depth=_ROOT_SUBTREE_DEPTH.get(ctx_name, 2))
                if sub is not None:
                    trees[ctx_name] = sub
        if include_extra_contexts:
            for name in _select_extra_roots(avail_roots, max_extra_roots):
                try:
                    sub = self.datastore.read_subtree(
                        session, game, name, max_depth=_EXTRA_CONTEXT_MAX_DEPTH, max_properties=_EXTRA_CONTEXT_MAX_NODES,
                    )
                except TypeError:
                    sub = self.datastore.read_subtree(session, game, name, max_depth=_EXTRA_CONTEXT_MAX_DEPTH)
                if sub is not None:
                    extra_trees[name] = sub
        return avail_roots, trees, extra_trees

    def read_snapshot(
        self,
        session,
        game: dict[str, Any],
        *,
        ship_snapshot: Any = None,
        status_snapshot: LiveStatusSnapshot | None = None,
        refresh_etds_subsystems: bool = False,
        include_extra_contexts: bool = False,
        max_extra_roots: int = 12,
        now_mono: float | None = None,
    ) -> DataFlowSnapshot | None:
        """Read live DataStore root contexts and synthesize an immutable DataFlowSnapshot."""
        ok, build_id = self._ensure_identity(session, game)
        if not ok:
            return None
        now = time.monotonic() if now_mono is None else float(now_mono)
        if getattr(session, 'packet_id', None) is not None:
            return self._latest

        eff_status = status_snapshot
        if eff_status is None and ship_snapshot is not None:
            eff_status = getattr(ship_snapshot, 'status', None)
        if eff_status is not None and getattr(eff_status, 'is_transient_zero_frame', False):
            self._zero_frame_drops += 1
            eff_status = None

        live_roots: list[str] = []
        staged_subtrees: dict[str, tuple[Any, float]] = {}
        staged_extra_contexts: dict[str, dict[str, Any]] | None = None
        evicted_roots: list[str] = []
        entity_ctx: NativeEntityContext | None = None
        native_modules: tuple[ModuleItemView, ...] | None = None
        native_cargo_items: tuple[CargoItemView, ...] | None = None
        native_missions: tuple[MissionItemView, ...] | None = None
        native_route_hops: tuple[RouteHop, ...] | None = None
        native_refinery: RefineryView | None = None
        native_ignore_list: ResourceIgnoreListView | None = None
        ship_ent_addr = getattr(ship_snapshot, 'ship_entity_addr', 0) if ship_snapshot is not None else 0
        packet_open = False
        try:
            session.begin(1792, 2500, fast=True)
            packet_open = True
            if eff_status is None:
                st = self.status_bridge.read_snapshot(session, game)
                if st is not None:
                    if st.is_transient_zero_frame:
                        self._zero_frame_drops += 1
                    else:
                        eff_status = st
            if refresh_etds_subsystems or not self._etds_subsystems:
                subs = self.status_bridge.read_etds_subsystems(session, game)
                if subs:
                    self._etds_subsystems = subs

            avail_roots, trees, extra_trees = self._read_datastore_packet(
                session,
                game,
                include_extra_contexts=include_extra_contexts,
                max_extra_roots=max_extra_roots,
            )
            if avail_roots is not None:
                avail_set = set(avail_roots)
                for ctx_name in _DATA_FLOW_ROOT_CONTEXTS:
                    if ctx_name not in avail_set:
                        # Stage eviction so unvalidated packets never mutate _cached_subtrees.
                        evicted_roots.append(ctx_name)
                        continue
                    sub = trees.get(ctx_name)
                    if sub is not None:
                        staged_subtrees[ctx_name] = (sub, now)
                        live_roots.append(ctx_name)
                if include_extra_contexts:
                    staged_extra_contexts = {
                        name: _bound_extra_tree(sub)
                        for name, sub in extra_trees.items()
                        if isinstance(sub, dict)
                    }

            entity_ctx = self.entity_reader.read_in_packet(session, game, build_id=build_id)
            native_modules = self.loadout_reader.read_fitted_modules_in_packet(
                session, game, build_id=build_id,
            )
            native_cargo_items = self.loadout_reader.read_cargo_items_in_packet(
                session,
                game,
                build_id=build_id,
                player_ship_entity=(ship_ent_addr or None),
            )
            native_missions = self.mission_reader.read_in_packet(
                session, game, build_id=build_id,
            )
            native_route_hops = self.route_reader.read_in_packet(
                session, game, build_id=build_id,
            )
            native_refinery, native_ignore_list = self.mining_reader.read_in_packet(
                session, game, build_id=build_id,
            )

            end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
            end_res = end_fn() if callable(end_fn) else None
            packet_open = False
            if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                self.loadout_reader.invalidate()
                self.route_reader.invalidate()
                self.mining_reader.invalidate()
                return self._latest
        except (PacketAnchorChanged, NativeReadError, ValueError, KeyError):
            self.loadout_reader.invalidate()
            self.route_reader.invalidate()
            self.mining_reader.invalidate()
            return self._latest
        finally:
            if packet_open and getattr(session, 'packet_id', None) is not None:
                discard = getattr(session, 'discard', None)
                if callable(discard):
                    try:
                        discard()
                    except Exception:
                        pass

        # Commit staged subtree updates/evictions atomically only after packet validation.
        for ctx_name in evicted_roots:
            self._cached_subtrees.pop(ctx_name, None)
        self._cached_subtrees.update(staged_subtrees)

        def _cached(name: str) -> Any:
            pair = self._cached_subtrees.get(name)
            return pair[0] if pair is not None else None

        prev = self._latest
        game_session = parse_game_session_view(_cached('gameState'))
        commander = parse_commander_view(
            _cached('PlayerData'),
            _cached('CommanderMenuData'),
            status_snapshot=eff_status,
            entity_ctx=entity_ctx,
            prev=(prev.commander if prev is not None else None),
        )
        location_route = parse_location_route_view(
            _cached('GalaxyMap'),
            _cached('StarportMenu'),
            ship_snapshot=ship_snapshot,
            status_snapshot=eff_status,
            entity_ctx=entity_ctx,
            native_route_hops=native_route_hops,
            prev=(prev.location_route if prev is not None else None),
        )
        inventory_modules = parse_inventory_modules_view(
            _cached('PlayerData'),
            _cached('Spaceship'),
            _cached('CommanderMenuData'),
            ship_snapshot=ship_snapshot,
            status_snapshot=eff_status,
            entity_ctx=entity_ctx,
            native_modules=native_modules,
            native_cargo_items=native_cargo_items,
            prev=(prev.inventory_modules if prev is not None else None),
        )
        missions = parse_missions_view(
            _cached('MissionBoard'),
            native_active=native_missions,
            prev=(prev.missions if prev is not None else None),
        )
        comms = parse_comms_notifications_view(
            _cached('ServerStatus'),
            _cached('StarportMenu'),
            ship_snapshot=ship_snapshot,
            prev=(prev.comms if prev is not None else None),
        )

        in_main_ship = bool(eff_status is not None and (getattr(eff_status, 'flags', 0) & (1 << 24)))
        cur_ship_ent = ship_ent_addr if isinstance(ship_ent_addr, int) and ship_ent_addr > 0 else 0
        ship_swapped = bool(
            cur_ship_ent != 0
            and self._last_ship_entity_addr != 0
            and cur_ship_ent != self._last_ship_entity_addr
        )
        if cur_ship_ent != 0:
            self._last_ship_entity_addr = cur_ship_ent
        elif not in_main_ship:
            self._last_ship_entity_addr = 0
        refinery = (
            native_refinery
            if native_refinery is not None
            else (prev.refinery if (prev is not None and in_main_ship and not ship_swapped) else None)
        )
        ignore_list = (
            native_ignore_list
            if native_ignore_list is not None
            else (prev.ignore_list if (prev is not None and in_main_ship) else None)
        )

        self._generation += 1
        snap = DataFlowSnapshot(
            captured_mono=now,
            generation=self._generation,
            build_id=build_id,
            source_roots=tuple(live_roots),
            entity_pools=(entity_ctx.active_pools if entity_ctx is not None else ()),
            etds_subsystem_count=len(self._etds_subsystems),
            session=game_session,
            commander=commander,
            location_route=location_route,
            inventory_modules=inventory_modules,
            missions=missions,
            comms=comms,
            refinery=refinery,
            ignore_list=ignore_list,
            extra_contexts=staged_extra_contexts,
        )
        self._emit_deltas(prev, snap, ship_snapshot=ship_snapshot, status_snapshot=eff_status, now_mono=now)
        self._latest = snap
        return snap

    def read_galaxy_map(
        self,
        session,
        game: dict[str, Any] | None,
        *,
        max_stars: int | None = None,
        monitor_mode: bool = False,
        should_abort=None,
    ) -> GalaxyMapSnapshot | None:
        """Read current Galaxy Map camera state and emitted stars (fail-closed by build)."""
        ok, bid = self._ensure_identity(session, game)
        if not ok:
            return None
        return self.galaxy_map_reader.read_galaxy_map(
            session,
            {'build_id': bid, **(game or {})},
            max_stars=max_stars,
            monitor_mode=monitor_mode,
            should_abort=should_abort,
        )

    def read_galaxy_map_camera(
        self,
        session,
        game: dict[str, Any] | None,
    ):
        """Read only GalaxyMapCamera + hover/selection state in a tiny fast packet."""
        ok, bid = self._ensure_identity(session, game)
        if not ok:
            return None
        return self.galaxy_map_reader.read_camera(
            session,
            {'build_id': bid, **(game or {})},
        )
