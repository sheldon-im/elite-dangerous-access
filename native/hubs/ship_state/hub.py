"""Unified Native Ship State Hub combining 1-hop Cobra Ship Entity Components + Flight Bridges."""
from __future__ import annotations

from collections import deque
from dataclasses import replace
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.hubs.ship_state.bridges.collision import (
    CollisionBridgeCache,
    CollisionSpatialSnapshot,
    read_collision_spatial,
)
from native.hubs.ship_state.bridges.docking import (
    DockingBridgeCache,
    DockingPadSnapshot,
    read_docking_pad_state,
)
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.ship_state.bridges.radar import (
    RadarBridgeCache,
    RadarSnapshot,
    read_radar_snapshot,
)
from native.hubs.ship_state.bridges.system_bodies import (
    SystemBodiesCache,
    read_system_bodies_checked,
)
from native.core.status import LiveStatusSnapshot, NativeStatusBridge
from native.core.pools import CobraPoolRegistry
from .cockpit_reader import CockpitTelemetryMixin
from .constants import (
    KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
    _NATIVE_SC_ALERT_TTL_S,
    _SHIP_COMPUTER_HISTORY_MAX,
    _spec_map_for_build,
)
from .telemetry_reader import ShipTelemetryReaderMixin
from .views import (
    NearbyBodyView,
    NearbyRingView,
    ShipComputerView,
    ShipMiningView,
    ShipStateSnapshot,
    _clean_ship_computer_msg,
    _format_life_support_mmss,
)


class ShipStateHub(ShipTelemetryReaderMixin, CockpitTelemetryMixin):
    """Single read-only coordinator for native ship entity components and flight bridges."""

    def __init__(self) -> None:
        self.status_bridge = NativeStatusBridge()
        self.collision_cache = CollisionBridgeCache()
        self.docking_cache = DockingBridgeCache()
        self.radar_cache = RadarBridgeCache(invisible_rescan_cooldown_s=8.0)
        self.system_bodies_cache = SystemBodiesCache()
        self.pool_registry = CobraPoolRegistry(
            KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
            pool_group='ship_component',
        )
        self._player_ship_entity: int = 0
        self._comp_slot_cache: dict[str, tuple[int, int]] = {}
        self._nav_target_meta_cache: tuple[int, int, int, int, float | None] | None = None
        self._ship_computer_messages: deque[str] = deque(maxlen=_SHIP_COMPUTER_HISTORY_MAX)
        self._native_sc_alerts: dict[str, Any] | None = None
        self._native_sc_alerts_mono: float = 0.0
        self._identity: tuple[int | None, str | None, str, int] | None = None
        self._latest: ShipStateSnapshot | None = None
        self._zero_frame_drops: int = 0
        self._etds_subsystems: dict[str, int] = {}

    def invalidate(self) -> None:
        self.status_bridge.invalidate()
        self.collision_cache.invalidate()
        self.docking_cache.clear()
        self.radar_cache = RadarBridgeCache(invisible_rescan_cooldown_s=8.0)
        self.system_bodies_cache.invalidate()
        self.pool_registry.invalidate()
        self._player_ship_entity = 0
        self._comp_slot_cache.clear()
        self._nav_target_meta_cache = None
        self._ship_computer_messages.clear()
        self._native_sc_alerts = None
        self._native_sc_alerts_mono = 0.0
        self._identity = None
        self._latest = None
        self._zero_frame_drops = 0
        self._etds_subsystems.clear()

    def _ensure_identity(self, session, game: dict[str, Any] | None) -> tuple[bool, str | None, int | None]:
        """Validate build_id/module_base and auto-invalidate all caches on process/build change."""
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return False, None, None
        s_bid = getattr(session, 'build_id', None)
        g_bid = game.get('build_id') if isinstance(game, dict) else None
        if isinstance(s_bid, str) and s_bid and isinstance(g_bid, str) and g_bid and s_bid != g_bid:
            self.invalidate()
            return False, None, None
        bid = s_bid or g_bid
        if not isinstance(bid, str) or not _spec_map_for_build(bid):
            # Clear only a ship identity held from before; a build that never had ship pools
            # keeps the radar, docking and collision caches its own bridges fill.
            if self._identity is not None:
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

    def reset_ship_computer(self) -> None:
        """Clear rolling Ship Computer message history and transient alert state cleanly."""
        self._ship_computer_messages.clear()
        self._native_sc_alerts = None
        self._native_sc_alerts_mono = 0.0
        prev = self._latest
        if prev is not None and prev.ship_computer is not None:
            sc = prev.ship_computer
            self._merge_latest(
                ship_computer=replace(
                    sc,
                    navigation_alert=0,
                    proximity_alert=0,
                    missile_alert=0,
                    torpedo_alert=0,
                    limpet_alert=0,
                    heat_alert_level=0,
                    flight_alert=0,
                    life_support_alarm=0,
                    life_support_failure_s=None,
                    leaving_scenario_alert=0,
                    danger_indicator_visible=False,
                    info_panel_res_addr=0,
                    info_panel_res_owner_slot=0,
                    pending_native_messages=(),
                    recent_messages=(),
                    new_log_entries=(),
                    log_last_index=None,
                    log_num_added=None,
                    middle_notification=None,
                    right_notification=None,
                    alarm_text=None,
                    flight_alarm_text=None,
                    generic_message=None,
                    life_support_time=None,
                    life_support_label=None,
                    objectives=(),
                    headlocked_text=None,
                    raw_snapshot=None,
                )
            )

    def latest_snapshot(self) -> ShipStateSnapshot | None:
        return self._latest

    def _merge_latest(self, **updates: Any) -> ShipStateSnapshot:
        prev = self._latest or ShipStateSnapshot()
        merged = ShipStateSnapshot(
            ship_entity_addr=updates.get('ship_entity_addr', prev.ship_entity_addr),
            captured_mono=updates.get('captured_mono', time.monotonic()),
            status=updates['status'] if 'status' in updates else prev.status,
            collision=updates['collision'] if 'collision' in updates else prev.collision,
            docking=updates['docking'] if 'docking' in updates else prev.docking,
            radar=updates['radar'] if 'radar' in updates else prev.radar,
            physics=updates['physics'] if 'physics' in updates else prev.physics,
            engine=updates['engine'] if 'engine' in updates else prev.engine,
            fuel=updates['fuel'] if 'fuel' in updates else prev.fuel,
            heat=updates['heat'] if 'heat' in updates else prev.heat,
            cargo=updates['cargo'] if 'cargo' in updates else prev.cargo,
            fsd=updates['fsd'] if 'fsd' in updates else prev.fsd,
            assist=updates['assist'] if 'assist' in updates else prev.assist,
            defence=updates['defence'] if 'defence' in updates else prev.defence,
            identity=updates['identity'] if 'identity' in updates else prev.identity,
            nav_target=updates['nav_target'] if 'nav_target' in updates else prev.nav_target,
            ship_computer=updates['ship_computer'] if 'ship_computer' in updates else prev.ship_computer,
            mining=updates['mining'] if 'mining' in updates else prev.mining,
            body_physics=updates['body_physics'] if 'body_physics' in updates else prev.body_physics,
            nearby_bodies=updates['nearby_bodies'] if 'nearby_bodies' in updates else prev.nearby_bodies,
            nearby_rings=updates['nearby_rings'] if 'nearby_rings' in updates else prev.nearby_rings,
            active_components=updates.get('active_components', prev.active_components),
        )
        self._latest = merged
        return merged

    def _record_ship_computer_messages(self, entries: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        for raw in entries:
            cleaned = _clean_ship_computer_msg(raw)
            if not cleaned:
                continue
            if self._ship_computer_messages and self._ship_computer_messages[-1] == cleaned:
                continue
            self._ship_computer_messages.append(cleaned)
        return tuple(self._ship_computer_messages)

    def read_status(self, session, game: dict[str, Any]) -> LiveStatusSnapshot | None:
        """Read live 1-hop StatusManager inside its own tiny fast packet (~0.4ms)."""
        ok, _bid, _mb = self._ensure_identity(session, game)
        if not ok:
            return None
        if getattr(session, 'packet_id', None) is not None:
            return None
        packet_open = False
        try:
            session.begin(16, 400, fast=True)
            packet_open = True
            snap = self.status_bridge.read_snapshot(session, game)
            end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
            end_res = end_fn() if callable(end_fn) else None
            packet_open = False
            if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                return None
            if snap is not None:
                if snap.is_transient_zero_frame:
                    self._zero_frame_drops += 1
                    return None
                self._merge_latest(status=snap)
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

    def read_collision(
        self,
        session,
        game: dict[str, Any],
        *,
        now_mono: float | None = None,
    ) -> CollisionSpatialSnapshot | None:
        """Read 1-hop CollisionWarning + 4x4 ship world transform via collision_bridge."""
        snap = read_collision_spatial(
            session,
            game=game,
            cache=self.collision_cache,
            now_mono=now_mono,
            preferred_entity=(self._player_ship_entity or None),
        )
        if snap is not None:
            self._merge_latest(collision=snap)
        return snap

    def read_docking(
        self,
        session,
        game: dict[str, Any],
        *,
        read_component_when_inactive: bool = False,
        now_mono: float | None = None,
    ) -> DockingPadSnapshot | None:
        """Read 1-hop ShipDockingComponent (or DockingHudCtrl fallback) via docking_bridge."""
        snap = read_docking_pad_state(
            session,
            game=game,
            cache=self.docking_cache,
            read_component_when_inactive=read_component_when_inactive,
            now_mono=now_mono,
            player_ship_entity=(self._player_ship_entity or None),
        )
        if snap is not None:
            self._merge_latest(docking=snap)
        return snap

    def read_system_bodies(
        self,
        session,
        game: dict[str, Any],
        *,
        radar_obj_addr: int | None = None,
        own_pos: tuple[float, float, float] | None = None,
        own_axes: tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ] | None = None,
    ) -> tuple[tuple[NearbyBodyView, ...], tuple[NearbyRingView, ...]]:
        """Read ``SensorSystem + 0xB40`` nearby bodies & planetary rings in ``RUF`` coords."""
        ok, bid, _mb = self._ensure_identity(session, game)
        if not ok or bid is None:
            return (), ()
        robj = radar_obj_addr if radar_obj_addr is not None else (
            self._latest.radar.radar_obj_addr if (self._latest is not None and self._latest.radar is not None) else 0
        )
        if not robj:
            return (), ()
        bodies, rings, read_ok = read_system_bodies_checked(
            session,
            radar_obj_addr=robj,
            build_id=bid,
            cache=self.system_bodies_cache,
            own_pos=own_pos,
            own_axes=own_axes,
        )
        if read_ok:
            self._merge_latest(nearby_bodies=bodies, nearby_rings=rings)
        return bodies, rings

    def read_radar(
        self,
        session,
        game: dict[str, Any],
        *,
        now_mono: float | None = None,
        include_system_bodies: bool = False,
    ) -> RadarSnapshot | None:
        """Read 3D holographic RadarRenderSystem blips & celestial spheres via radar_bridge."""
        snap = read_radar_snapshot(session, game=game, cache=self.radar_cache, now_mono=now_mono)
        if snap is not None:
            self._merge_latest(radar=snap)
            if include_system_bodies and snap.radar_obj_addr:
                self.read_system_bodies(session, game, radar_obj_addr=snap.radar_obj_addr)
        return snap

    def read_ship_computer(
        self,
        session,
        game: dict[str, Any],
        *,
        cache: Any = None,
        last_log_index: int | None = None,
        skip_overlay_scan: bool = False,
        limits: Any = None,
        now_mono: float | None = None,
    ):
        """Read Ship Computer messages & alerts via 1-hop CockpitInfoPanelController + CockpitInfoPanelApp.

        Returns the enriched ``ShipComputerSnapshot`` (compatible with ``ShipComputerMonitor``)
        while also updating ``ShipStateHub.latest_snapshot().ship_computer`` (``ShipComputerView``).
        """
        from native.hubs.scaleform.hud.ship_computer import read_ship_computer_hud

        prev_sc = self._latest.ship_computer if self._latest is not None else None
        direct_info_res: tuple[int, int] | None = None
        if (
            prev_sc is not None
            and prev_sc.info_panel_res_addr > 0
            and prev_sc.info_panel_res_owner_slot > 0
        ):
            direct_info_res = (prev_sc.info_panel_res_addr, prev_sc.info_panel_res_owner_slot)

        raw_snap = None
        try:
            raw_snap = read_ship_computer_hud(
                session,
                game=game,
                cache=cache,
                last_log_index=last_log_index,
                limits=limits,
                direct_info_res=direct_info_res,
                skip_overlay_scan=skip_overlay_scan,
            )
        except (PacketAnchorChanged, NativeReadError):
            if direct_info_res is None or getattr(session, 'connection_failed', False):
                raise
            raw_snap = None

        # If a stale 1-hop res anchor returned None or failed non-terminally, clear it and retry once.
        if raw_snap is None and direct_info_res is not None:
            if prev_sc is not None:
                cleared_sc = replace(prev_sc, info_panel_res_addr=0, info_panel_res_owner_slot=0)
                self._merge_latest(ship_computer=cleared_sc)
                prev_sc = cleared_sc
            raw_snap = read_ship_computer_hud(
                session,
                game=game,
                cache=cache,
                last_log_index=last_log_index,
                limits=limits,
                direct_info_res=None,
                skip_overlay_scan=skip_overlay_scan,
            )
        if raw_snap is None:
            return None

        # Merge ONLY fresh 1-hop native C++ alert states (never previously merged Scaleform values)
        # so cleared alarms de-assert immediately on the next poll instead of latching forever.
        now_val = time.monotonic() if now_mono is None else float(now_mono)
        fresh_native: dict[str, Any] | None = None
        if (
            self._native_sc_alerts is not None
            and 0.0 <= (now_val - self._native_sc_alerts_mono) <= _NATIVE_SC_ALERT_TTL_S
        ):
            fresh_native = self._native_sc_alerts

        nav_alert = max(
            int(getattr(raw_snap, 'navigation_alarm_state', 0) or 0),
            fresh_native['navigation_alert'] if fresh_native else 0,
        )
        prox_alert = max(
            int(getattr(raw_snap, 'proximity_alarm_state', 0) or 0),
            fresh_native['proximity_alert'] if fresh_native else 0,
        )
        mis_alert = max(
            int(getattr(raw_snap, 'missile_alarm_state', 0) or 0),
            fresh_native['missile_alert'] if fresh_native else 0,
        )
        flt_alert = max(
            int(getattr(raw_snap, 'flight_alarm_state', 0) or 0),
            fresh_native['flight_alert'] if fresh_native else 0,
        )
        danger_vis = bool(
            getattr(raw_snap, 'danger_visible', False)
            or (fresh_native['danger_indicator_visible'] if fresh_native else False)
        )
        native_ls_a = fresh_native['life_support_alarm'] if fresh_native else 0
        native_ls_s = fresh_native['life_support_failure_s'] if (fresh_native and native_ls_a > 0) else None
        raw_ls_vis = bool(getattr(raw_snap, 'life_support_visible', False))
        ls_vis = bool(raw_ls_vis or native_ls_a > 0)
        raw_ls_time = getattr(raw_snap, 'life_support_time', None) if raw_ls_vis else None
        ls_time = raw_ls_time or (_format_life_support_mmss(native_ls_s) if native_ls_a > 0 else None)

        enriched_snap = replace(
            raw_snap,
            navigation_alarm_state=nav_alert,
            proximity_alarm_state=prox_alert,
            missile_alarm_state=mis_alert,
            flight_alarm_state=flt_alert,
            danger_visible=danger_vis,
            life_support_visible=ls_vis,
            life_support_time=ls_time,
        )

        # Record cleaned log entries & active notifications into rolling ShipStateHub history.
        new_entries = tuple(getattr(enriched_snap, 'new_log_entries', ()) or ())
        recent = self._record_ship_computer_messages(new_entries)
        for banner in (
            getattr(enriched_snap, 'middle_notification', None),
            getattr(enriched_snap, 'right_notification', None),
        ):
            cleaned_b = _clean_ship_computer_msg(banner)
            if cleaned_b and (not self._ship_computer_messages or self._ship_computer_messages[-1] != cleaned_b):
                recent = self._record_ship_computer_messages((cleaned_b,))

        view = ShipComputerView(
            navigation_alert=nav_alert,
            proximity_alert=prox_alert,
            missile_alert=mis_alert,
            torpedo_alert=fresh_native['torpedo_alert'] if fresh_native else 0,
            limpet_alert=fresh_native['limpet_alert'] if fresh_native else 0,
            heat_alert_level=fresh_native['heat_alert_level'] if fresh_native else 0,
            flight_alert=flt_alert,
            life_support_alarm=native_ls_a if native_ls_a > 0 else (1 if raw_ls_vis else 0),
            life_support_failure_s=native_ls_s,
            leaving_scenario_alert=fresh_native['leaving_scenario_alert'] if fresh_native else 0,
            danger_indicator_visible=danger_vis,
            info_panel_res_addr=prev_sc.info_panel_res_addr if prev_sc else 0,
            info_panel_res_owner_slot=prev_sc.info_panel_res_owner_slot if prev_sc else 0,
            pending_native_messages=prev_sc.pending_native_messages if prev_sc else (),
            recent_messages=recent,
            new_log_entries=new_entries,
            log_last_index=getattr(enriched_snap, 'log_last_index', None),
            log_num_added=getattr(enriched_snap, 'log_num_added', None),
            middle_notification=getattr(enriched_snap, 'middle_notification', None),
            right_notification=getattr(enriched_snap, 'right_notification', None),
            alarm_text=getattr(enriched_snap, 'alarm_text', None),
            flight_alarm_text=getattr(enriched_snap, 'flight_alarm_text', None),
            generic_message=getattr(enriched_snap, 'generic_message', None),
            life_support_time=ls_time,
            life_support_label=getattr(enriched_snap, 'life_support_label', None) if ls_vis else None,
            objectives=tuple(getattr(enriched_snap, 'objectives', ()) or ()),
            headlocked_text=getattr(enriched_snap, 'headlocked_text', None),
            raw_snapshot=raw_snap,
        )
        self._merge_latest(
            captured_mono=now_val,
            ship_computer=view,
        )
        return enriched_snap

    def read_snapshot(
        self,
        session,
        game: dict[str, Any],
        *,
        include_status: bool = True,
        include_collision: bool = False,
        include_docking: bool = False,
        include_radar: bool = False,
        include_system_bodies: bool = False,
        include_telemetry: bool = True,
        include_ship_computer: bool = False,
        include_components: bool = False,
        ui_cache: Any = None,
        last_log_index: int | None = None,
        now_mono: float | None = None,
    ) -> ShipStateSnapshot | None:
        """Read a centralized ShipStateSnapshot combining selected ship & flight readers."""
        ok, _bid, _mb = self._ensure_identity(session, game)
        if not ok:
            return None
        if getattr(session, 'packet_id', None) is not None:
            return None

        updates: dict[str, Any] = {'captured_mono': time.monotonic() if now_mono is None else float(now_mono)}

        # Single fast packet for StatusManager + 1-hop ship telemetry (+ optional full pool registry)
        if include_status or include_telemetry or include_components:
            packet_open = False
            pkt_updates: dict[str, Any] = {}
            saved_player_ent = self._player_ship_entity
            saved_slot_cache = dict(self._comp_slot_cache)
            saved_nav_meta = self._nav_target_meta_cache
            saved_native_alerts = dict(self._native_sc_alerts) if self._native_sc_alerts is not None else None
            saved_native_alerts_mono = self._native_sc_alerts_mono
            pkt_committed = False
            try:
                max_cmds = 384 if include_components else 256
                session.begin(max_cmds, 1200, fast=True)
                packet_open = True
                st_live = None
                if include_status:
                    st_live = self.status_bridge.read_snapshot(session, game)
                    if st_live is not None:
                        if st_live.is_transient_zero_frame:
                            self._zero_frame_drops += 1
                            st_live = None
                        else:
                            pkt_updates['status'] = st_live
                if include_telemetry or include_components:
                    tele = self.read_telemetry_in_packet(
                        session,
                        game,
                        include_components=include_components,
                        status_hint=st_live,
                        now_mono=updates['captured_mono'],
                    )
                    for k, v in tele.items():
                        if k == 'active_components':
                            if include_components:
                                pkt_updates[k] = v
                        elif v is not None and (k != 'ship_entity_addr' or v != 0):
                            pkt_updates[k] = v
                    eff_st = st_live if st_live is not None else (self._latest.status if self._latest is not None else None)
                    out_of_main_ship = eff_st is not None and not bool(eff_st.flags & (1 << 24))
                    same_ship_entity = (
                        saved_player_ent == 0 or saved_player_ent == self._player_ship_entity
                    )
                    if (out_of_main_ship or not same_ship_entity) and tele.get('mining') is None:
                        pkt_updates['mining'] = None
                    elif (
                        'mining' in pkt_updates
                        and pkt_updates['mining'] is not None
                        and not getattr(pkt_updates['mining'], 'controllers_observed', True)
                    ):
                        prev_mining = self._latest.mining if self._latest is not None else None
                        if (
                            not out_of_main_ship
                            and same_ship_entity
                            and prev_mining is not None
                            and getattr(prev_mining, 'controllers_observed', True)
                        ):
                            pkt_updates['mining'] = ShipMiningView(
                                controllers=prev_mining.controllers,
                                prospected_ids=pkt_updates['mining'].prospected_ids,
                                controllers_observed=True,
                            )
                end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
                end_res = end_fn() if callable(end_fn) else None
                packet_open = False
                if not isinstance(end_res, dict) or end_res.get('validated', True) is True:
                    updates.update(pkt_updates)
                    pkt_committed = True
            except (PacketAnchorChanged, NativeReadError, ValueError, KeyError, struct.error):
                pass
            finally:
                if not pkt_committed:
                    self._player_ship_entity = saved_player_ent
                    self._comp_slot_cache = saved_slot_cache
                    self._nav_target_meta_cache = saved_nav_meta
                    self._native_sc_alerts = saved_native_alerts
                    self._native_sc_alerts_mono = saved_native_alerts_mono
                if packet_open and getattr(session, 'packet_id', None) is not None:
                    discard = getattr(session, 'discard', None)
                    if callable(discard):
                        try:
                            discard()
                        except Exception:
                            pass

        if include_collision:
            coll = read_collision_spatial(
                session,
                game=game,
                cache=self.collision_cache,
                now_mono=now_mono,
                preferred_entity=(self._player_ship_entity or None),
            )
            if coll is not None:
                updates['collision'] = coll

        if include_docking:
            dock = read_docking_pad_state(
                session,
                game=game,
                cache=self.docking_cache,
                now_mono=now_mono,
                player_ship_entity=(self._player_ship_entity or None),
            )
            if dock is not None:
                updates['docking'] = dock

        if include_radar:
            rad = read_radar_snapshot(session, game=game, cache=self.radar_cache, now_mono=now_mono)
            if rad is not None:
                updates['radar'] = rad

        if include_system_bodies:
            rad_for_sys = updates.get('radar') or (self._latest.radar if self._latest is not None else None)
            robj = rad_for_sys.radar_obj_addr if rad_for_sys is not None else 0
            if robj:
                bodies, rings, sys_ok = read_system_bodies_checked(
                    session,
                    radar_obj_addr=robj,
                    build_id=_bid,
                    cache=self.system_bodies_cache,
                )
                if sys_ok:
                    updates['nearby_bodies'] = bodies
                    updates['nearby_rings'] = rings

        if len(updates) > 1:
            self._merge_latest(**updates)

        if include_ship_computer:
            self.read_ship_computer(
                session,
                game,
                cache=ui_cache,
                last_log_index=last_log_index,
                now_mono=now_mono,
            )

        return self._latest
