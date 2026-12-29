"""Host-owned read-only Scaleform and native bridge reader."""
from __future__ import annotations

from dataclasses import replace as _dc_replace
import os
from pathlib import Path
import sys
import time
import uuid

from ..product_provider import ProductContext, ProviderStopProof
from . import collector_loader as _loader
from .collector_loader import _accepts_kwarg
from .fss_polling import read_fss_from_reader as _read_fss_from_reader
from .vtable_scanner import AsyncVtableScanner

_UNSET = object()


class _DefaultScaleformReader:
    """Owns one read-only ModuleWatchSession + UISessionCache on the provider worker thread."""

    def __init__(self, project: Path) -> None:
        self.project = Path(project).resolve()
        proj_str = str(self.project)
        if proj_str not in sys.path:
            sys.path.insert(0, proj_str)
        self._session = None
        self._vtable_scanner: AsyncVtableScanner | None = None
        self._scanner_ident: tuple[int, int, str, str] | None = None
        self._close_pending = False
        self._cache = None
        self._root_hub = None
        self._ship_hub = None
        self._kept_radar = None  # where the radar was, for when only the collector restarts
        self._data_hub = None
        self._universe_hub = None
        self._collector_sha: str | None = None
        self._ds_context_cache: dict[tuple[str | None, str], tuple[tuple[str, ...], float | None]] = {}
        self._ds_context_root_class: str | None = None

    def _ensure_session(self, context: ProductContext):
        cur_ident = (context.pid, context.creation, context.build_id, context.executable)
        if self._session is not None and self._scanner_ident is not None and self._scanner_ident != cur_ident:
            proof = self.close()
            if not proof.complete:
                from ..native_client import NativeReadError
                raise NativeReadError(f'collector_close_incomplete:{proof.detail}')
        if self._session is not None:
            if (self._session.packet_id is not None and not self._session.connection_failed
                    and not self._session.closed and not self._close_pending
                    and getattr(self._session, 'supports_packet_discard', False)):
                try:
                    self._session.discard()
                except Exception:
                    pass
            if (
                self._session.packet_id is not None
                or self._session.connection_failed
                or self._session.closed
                or self._close_pending
            ):
                proof = self.close()
                if not proof.complete:
                    from ..native_client import NativeReadError
                    raise NativeReadError(f'collector_close_incomplete:{proof.detail}')
        if self._session is None:
            from native.collector.module_watch import ModuleWatchSession
            from native.hubs.scaleform.models import UISessionCache

            collector, actual_sha = _loader._resolve_collector_binary(self.project)
            self._collector_sha = actual_sha
            if self._vtable_scanner is not None:
                if not self._vtable_scanner.close():
                    self._close_pending = True
                    from ..native_client import NativeReadError
                    raise NativeReadError('collector_close_incomplete:ui_provider_close_incomplete')
                self._vtable_scanner = None
            out_log = None
            if os.environ.get('ELITE_ACCESS_RAW_COLLECTOR_LOG') == '1':
                out_dir = self.project / 'runtime' / 'ui-handler' / context.session_id
                out_dir.mkdir(parents=True, exist_ok=True)
                out_log = out_dir / f'gen-{context.generation}-{uuid.uuid4().hex[:8]}.raw.jsonl'
            game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
            session_kwargs = {'output': out_log}
            if _accepts_kwarg(ModuleWatchSession, 'metrics'):
                session_kwargs['metrics'] = False
            session = ModuleWatchSession(collector, game, context.build_id, **session_kwargs)
            session.max_pipeline_reads = 128
            session.max_pipeline_bytes = 12288
            session.__enter__()
            self._scanner_ident = cur_ident
            self._vtable_scanner = AsyncVtableScanner(self.project, context, collector_path=collector)
            session.scan_coordinator = self._vtable_scanner
            self._session = session
            self._cache = UISessionCache(session.module_base)
            if self._ship_hub is not None:
                self._ship_hub.invalidate()
            if self._data_hub is not None:
                self._data_hub.invalidate()
            if self._universe_hub is not None:
                self._universe_hub.invalidate()
        return self._session, self._cache

    def read_focus(self, context: ProductContext, *, gui_focus: int | None, should_abort=None):
        handler = _loader._scaleform_handler()
        session, cache = self._ensure_session(context)
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        snapshot = handler.read_active_ui_focus(
            session, game=game, gui_focus=gui_focus, cache=cache, should_abort=should_abort,
        )
        if snapshot is None:
            return None
        return snapshot, time.monotonic_ns()

    @staticmethod
    def _format_ship_state_speed_text(speed_m_s: float | None) -> str | None:
        if speed_m_s is None:
            return None
        try:
            spd = float(speed_m_s)
        except (TypeError, ValueError):
            return None
        if spd != spd or spd < 0.0:
            return None
        c_m_s = 299_792_458.0
        if spd >= 0.01 * c_m_s:
            return f'{spd / c_m_s:.2f}c'
        if spd >= 1_000_000.0:
            return f'{spd / 1_000_000.0:.2f}Mm/s'
        if spd >= 10_000.0:
            return f'{spd / 1_000.0:.1f}km/s'
        return f'{int(round(spd))}'

    @classmethod
    def _merge_hud_with_ship_state(cls, hud_snap, ship_snap, handler_mod):
        """Fill missing core HUD telemetry fields from 1-hop ShipStateHub without overwriting Scaleform values."""
        if ship_snap is None:
            return hud_snap
        speed_txt = getattr(hud_snap, 'speed_text', None) if hud_snap is not None else None
        heat_txt = getattr(hud_snap, 'heat_text', None) if hud_snap is not None else None
        heat_warn = bool(getattr(hud_snap, 'heat_warning', False)) if hud_snap is not None else False
        tgt_name = getattr(hud_snap, 'target_name', None) if hud_snap is not None else None
        tgt_dist = getattr(hud_snap, 'target_distance', None) if hud_snap is not None else None

        changed = False
        if speed_txt is None:
            alt_spd = cls._format_ship_state_speed_text(getattr(ship_snap, 'best_speed_m_s', None))
            if alt_spd is not None:
                speed_txt = alt_spd
                changed = True
        if heat_txt is None:
            best_heat = getattr(ship_snap, 'best_heat_percent', None)
            if isinstance(best_heat, (int, float)):
                heat_txt = f'{int(round(float(best_heat)))}%'
                changed = True
        if not heat_warn:
            heat_v = getattr(ship_snap, 'heat', None)
            if heat_v is not None and bool(getattr(heat_v, 'overheating', False)):
                heat_warn = True
                changed = True
        nav_t = getattr(ship_snap, 'nav_target', None)
        if nav_t is not None and bool(getattr(nav_t, 'has_locked_target', False)):
            if tgt_name is None and getattr(nav_t, 'target_name', None):
                tgt_name = nav_t.target_name
                changed = True
            if tgt_dist is None and getattr(nav_t, 'best_distance_m', None) is not None:
                d_str = _loader._ship_state_hub_mod().format_nav_distance(nav_t.best_distance_m)
                if d_str:
                    tgt_dist = d_str
                    changed = True

        if not changed:
            return hud_snap
        if hud_snap is None:
            from native.hubs.scaleform.models import HudTelemetrySnapshot
            return HudTelemetrySnapshot(
                speed_text=speed_txt,
                heat_text=heat_txt,
                heat_warning=heat_warn,
                target_name=tgt_name,
                target_distance=tgt_dist,
                validated=True,
                elapsed_ms=0,
            )
        return _dc_replace(
            hud_snap,
            speed_text=speed_txt,
            heat_text=heat_txt,
            heat_warning=heat_warn,
            target_name=tgt_name,
            target_distance=tgt_dist,
        )

    def read_hud(self, context: ProductContext, *, topic: str = 'all', max_attempts: int = 3):
        handler = _loader._scaleform_handler()
        session, cache = self._ensure_session(context)
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        snapshot = None
        for _attempt in range(max(1, int(max_attempts))):
            snapshot = handler.read_hud_telemetry(session, game=game, topic=topic, cache=cache)
            if snapshot is not None:
                break
        need_speed = topic in ('all', 'speed', 'summary')
        need_heat = topic in ('all', 'vitals', 'summary')
        need_distance = topic in ('all', 'distance', 'summary')
        needs_ship_fallback = (
            snapshot is None
            or (need_speed and snapshot.speed_text is None)
            or (need_heat and snapshot.heat_text is None)
            or (need_distance and snapshot.target_distance is None)
        )
        if needs_ship_fallback:
            try:
                ss_res = self.read_ship_state_snapshot(
                    context,
                    include_status=False,
                    include_collision=False,
                    include_docking=False,
                    include_radar=False,
                    include_telemetry=True,
                    include_components=False,
                )
                if ss_res is not None:
                    snapshot = self._merge_hud_with_ship_state(snapshot, ss_res[0], handler)
            except Exception:
                pass
        if snapshot is not None:
            return snapshot, time.monotonic_ns()
        return None

    def read_compass(self, context: ProductContext):
        handler = _loader._scaleform_handler()
        session, cache = self._ensure_session(context)
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        for _attempt in range(2):
            snapshot = handler.read_compass_state(session, game=game, cache=cache)
            if snapshot is not None:
                return snapshot, time.monotonic_ns()
        return None

    def read_ship_computer(
        self,
        context: ProductContext,
        *,
        last_log_index: int | None = None,
        max_attempts: int = 2,
    ):
        session = self._ensure_session(context)[0]
        hub = self._ensure_ship_hub()
        game = self._game_dict(context)
        for _attempt in range(max(1, int(max_attempts))):
            snapshot = hub.read_ship_computer(
                session,
                game,
                cache=self._cache,
                last_log_index=last_log_index,
            )
            if snapshot is not None:
                return snapshot, time.monotonic_ns()
        return None

    def reset_ship_computer(self) -> None:
        if self._ship_hub is not None:
            self._ship_hub.reset_ship_computer()

    def read_orbital(
        self,
        context: ProductContext,
        *,
        fast_attitude: bool = False,
        max_attempts: int = 2,
    ):
        handler = _loader._scaleform_handler()
        session, cache = self._ensure_session(context)
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        for _attempt in range(max(1, int(max_attempts))):
            snapshot = handler.read_orbital_hud(
                session, game=game, cache=cache, fast_attitude=fast_attitude,
            )
            if snapshot is not None:
                return snapshot, time.monotonic_ns()
        if not fast_attitude:
            # During rapid Orbital Cruise or Glide descent, altimeter/locationInfo text can mutate
            # mid-frame and trip end_retry; fall back to a compact attitude-only packet so live
            # pitch/roll/heading remain available instead of returning None.
            snapshot = handler.read_orbital_hud(
                session, game=game, cache=cache, fast_attitude=True,
            )
            if snapshot is not None:
                return snapshot, time.monotonic_ns()
        return None

    def read_fss(self, context: ProductContext, *, with_text: bool = True):
        return _read_fss_from_reader(self, context, with_text=with_text)

    @staticmethod
    def _game_dict(context: ProductContext, *, include_build: bool = True) -> dict:
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        if include_build:
            game['build_id'] = context.build_id
        return game

    def _ensure_ship_hub(self):
        if self._ship_hub is None:
            self._ship_hub = _loader._ship_state_hub_mod().ShipStateHub()
            if self._kept_radar is not None:
                self._ship_hub.radar_cache, self._kept_radar = self._kept_radar, None
        return self._ship_hub

    def _ensure_data_hub(self):
        if self._data_hub is None:
            ship_hub = self._ensure_ship_hub()
            self._data_hub = _loader._data_flow_hub_mod().DataFlowHub(status_bridge=ship_hub.status_bridge)
        return self._data_hub

    def read_data_flow_snapshot(
        self,
        context: ProductContext,
        *,
        ship_snapshot=None,
        status_snapshot=None,
    ):
        """Read unified read-only DataFlowSnapshot + delta events via DataFlowHub."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_data_hub()
        game = self._game_dict(context)
        snap = hub.read_snapshot(
            session,
            game,
            ship_snapshot=ship_snapshot,
            status_snapshot=status_snapshot,
        )
        events = hub.drain_events()
        if snap is None and not events:
            return None
        return snap, events, time.monotonic_ns()

    def read_galaxy_map(
        self, context: ProductContext, *, max_stars: int | None = None,
        monitor_mode: bool = False, should_abort=None,
    ):
        """Read current Galaxy Map camera state and emitted stars via DataFlowHub."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_data_hub()
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable, 'build_id': context.build_id}
        snap = hub.read_galaxy_map(
            session, game, max_stars=max_stars, monitor_mode=monitor_mode, should_abort=should_abort,
        )
        return None if snap is None else (snap, time.monotonic_ns())

    def read_galaxy_map_camera(self, context: ProductContext):
        """Read only GalaxyMapCamera + hover/selection state via DataFlowHub."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_data_hub()
        game = self._game_dict(context)
        cam = hub.read_galaxy_map_camera(session, game)
        if cam is None:
            return None
        return cam, time.monotonic_ns()

    def _ensure_universe_hub(self):
        if self._universe_hub is None:
            self._universe_hub = _loader._universe_hub_mod().UniverseHub()
        return self._universe_hub

    @staticmethod
    def _build_universe_ref_frame(ship_snapshot, collision_snapshot=_UNSET):
        """Build instance-local ReferenceFrame strictly from CollisionSpatialSnapshot.

        ``RingAsteroid`` world positions share ``CollisionWarning``'s instance-local
        coordinate frame (``ship_position``), whereas ``ShipPhysicsComponent`` can sit
        in a different parent-body frame (~1,000+ km offset). Never mix frames.
        Explicit ``collision_snapshot=None`` fails closed without reviving cached poses.
        """
        if collision_snapshot is None:
            return None
        if collision_snapshot is _UNSET:
            pose_src = getattr(ship_snapshot, 'collision', None) if ship_snapshot is not None else None
        else:
            pose_src = collision_snapshot
        if pose_src is None:
            return None
        pos = getattr(pose_src, 'ship_position', None)
        right = getattr(pose_src, 'ship_right', None)
        up = getattr(pose_src, 'ship_up', None)
        forward = getattr(pose_src, 'ship_forward', None)
        if pos is None or right is None or up is None or forward is None:
            return None
        return _loader._universe_hub_mod().ReferenceFrame(
            origin=pos, right=right, up=up, forward=forward,
        )

    def read_universe_snapshot(
        self,
        context: ProductContext,
        *,
        ship_snapshot=None,
        collision_snapshot=_UNSET,
        status_snapshot=None,
        include_macro: bool = True,
        include_local: bool = True,
        force_macro: bool = False,
        macro_interval_s: float = 2.5,
    ):
        """Read 2-tier pure in-memory UniverseSnapshot + delta events via UniverseHub."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_universe_hub()
        game = self._game_dict(context)
        if collision_snapshot is None:
            eff_collision = None
        elif collision_snapshot is _UNSET:
            eff_collision = None
            if self._ship_hub is not None:
                latest_ss = self._ship_hub.latest_snapshot()
                if latest_ss is not None:
                    eff_collision = getattr(latest_ss, 'collision', None)
            if eff_collision is None and ship_snapshot is not None:
                eff_collision = getattr(ship_snapshot, 'collision', None)
        else:
            eff_collision = collision_snapshot
        ref_frame = self._build_universe_ref_frame(ship_snapshot, eff_collision)
        raw_ent = getattr(ship_snapshot, 'ship_entity_addr', 0) if ship_snapshot is not None else 0
        ship_ent = int(raw_ent) if isinstance(raw_ent, int) and raw_ent > 0 else None
        mining = getattr(ship_snapshot, 'mining', None) if ship_snapshot is not None else None
        prospected_ids = getattr(mining, 'prospected_ids', ()) if mining is not None else ()
        eff_status = status_snapshot if status_snapshot is not None else (
            getattr(ship_snapshot, 'status', None) if ship_snapshot is not None else None
        )
        status_flags = getattr(eff_status, 'flags', None) if eff_status is not None else None
        fsd = getattr(ship_snapshot, 'fsd', None) if ship_snapshot is not None else None
        fsd_state = getattr(fsd, 'state_name', '') if fsd is not None else ''
        snap = hub.read_snapshot(
            session,
            game,
            ref_frame=ref_frame,
            include_macro=include_macro,
            include_local=include_local,
            force_macro=force_macro,
            macro_interval_s=macro_interval_s,
            ship_entity_addr=ship_ent,
            prospected_ids=prospected_ids,
            status_flags=status_flags,
            fsd_state=fsd_state,
        )
        events = hub.drain_events()
        if snap is None and not events:
            return None
        return snap, events, time.monotonic_ns()

    def read_docking_pad(
        self,
        context: ProductContext,
        *,
        read_component_when_inactive: bool = False,
    ):
        session, _cache = self._ensure_session(context)
        hub = self._ensure_ship_hub()
        game = self._game_dict(context)
        snapshot = hub.read_docking(
            session,
            game,
            read_component_when_inactive=read_component_when_inactive,
        )
        if snapshot is None:
            return None
        return snapshot, time.monotonic_ns()

    def read_combat_hud(self, context: ProductContext, *, max_attempts: int = 2):
        handler = _loader._scaleform_handler()
        session, cache = self._ensure_session(context)
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        from native.collector.packet_session import PacketAnchorChanged as _default_anchor_exc
        anchor_exc = getattr(handler, 'PacketAnchorChanged', None) or _default_anchor_exc
        retry_excs = (anchor_exc,) if isinstance(anchor_exc, type) and issubclass(anchor_exc, Exception) else ()
        for _attempt in range(max(1, int(max_attempts))):
            try:
                snapshot = handler.read_combat_hud(session, game=game, cache=cache)
            except retry_excs:
                snapshot = None
            if snapshot is not None:
                return snapshot, time.monotonic_ns()
        # Fallback: read CockpitHUDRingApp alone if TargetSightsApp churn invalidated the packet.
        try:
            snapshot = handler.read_combat_hud(
                session, game=game, cache=cache, include_target_sights=False,
            )
        except TypeError:
            return None
        except retry_excs:
            return None
        if snapshot is None:
            return None
        return snapshot, time.monotonic_ns()

    def read_survival_hud(self, context: ProductContext):
        handler = _loader._scaleform_handler()
        session, cache = self._ensure_session(context)
        game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable}
        snapshot = handler.read_survival_hud(session, game=game, cache=cache)
        if snapshot is None:
            return None
        return snapshot, time.monotonic_ns()

    def read_collision_spatial(self, context: ProductContext):
        session, _cache = self._ensure_session(context)
        hub = self._ensure_ship_hub()
        snapshot = hub.read_collision(session, self._game_dict(context))
        if snapshot is None:
            return None
        return snapshot, time.monotonic_ns()

    def read_radar_snapshot(self, context: ProductContext):
        session, _cache = self._ensure_session(context)
        hub = self._ensure_ship_hub()
        snapshot = hub.read_radar(session, self._game_dict(context))
        if snapshot is None:
            return None
        return snapshot, time.monotonic_ns()

    def _ensure_root_hub(self):
        if self._root_hub is None:
            self._root_hub = _loader._root_hub_mod().UIRootHub()
        return self._root_hub

    def read_live_status(self, context: ProductContext):
        """Read live StatusManager directly from RAM (~0.16ms) via ShipStateHub."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_ship_hub()
        snap = hub.read_status(session, self._game_dict(context))
        if snap is None:
            return None
        return snap, time.monotonic_ns()

    def read_ship_state_snapshot(
        self,
        context: ProductContext,
        *,
        include_status: bool = True,
        include_collision: bool = False,
        include_docking: bool = False,
        include_radar: bool = False,
        include_telemetry: bool = True,
        include_components: bool = False,
    ):
        """Read unified direct-memory ShipStateSnapshot via ShipStateHub."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_ship_hub()
        snap = hub.read_snapshot(
            session,
            self._game_dict(context),
            include_status=include_status,
            include_collision=include_collision,
            include_docking=include_docking,
            include_radar=include_radar,
            include_telemetry=include_telemetry,
            include_components=include_components,
        )
        if snap is None:
            return None
        return snap, time.monotonic_ns()

    def read_outfitting_root(self, context: ProductContext):
        """Read live /outfitting DataStore + 179k NativeLocalisation semantic view."""
        res = self.read_ui_root_snapshot(
            context,
            include_outfitting=True,
            include_mission_board=False,
            include_role_panel=False,
            include_player_data=False,
            include_audio_player=False,
            include_station_menu=False,
            include_external_panel=False,
            include_map_ui=False,
            include_codex=False,
            include_main_menu=False,
            include_extra_contexts=False,
            include_components=False,
        )
        if res is None or res[0].outfitting is None:
            return None
        return res[0].outfitting, res[1]

    def read_ui_root_snapshot(
        self,
        context: ProductContext,
        *,
        include_outfitting: bool = True,
        include_outfitting_items: bool = True,
        include_mission_board: bool = True,
        include_role_panel: bool = True,
        include_player_data: bool = True,
        include_audio_player: bool = True,
        include_station_menu: bool = True,
        include_external_panel: bool = True,
        include_map_ui: bool = True,
        include_codex: bool = True,
        include_main_menu: bool = True,
        include_powerplay: bool = False,
        include_extra_contexts: bool = True,
        include_components: bool = False,
        max_attempts: int = 2,
        timeout_ms: int = 3000,
    ):
        """Read unified direct-memory UIRootSnapshot inside one bounded collector packet."""
        from native.collector.packet_session import PacketAnchorChanged
        from ..native_client import NativeReadError

        game = self._game_dict(context)
        attempts = max(1, int(max_attempts))
        budget_ms = max(100, int(timeout_ms))
        last_err: Exception | None = None
        for _attempt in range(attempts):
            session, _cache = self._ensure_session(context)
            hub = self._ensure_root_hub()
            fast = bool(getattr(session, 'supports_fast_packet', False))
            session.begin(6000, budget_ms, fast=fast)
            try:
                snap = hub.read_snapshot(
                    session,
                    game,
                    include_outfitting=include_outfitting,
                    include_outfitting_items=include_outfitting_items,
                    include_mission_board=include_mission_board,
                    include_role_panel=include_role_panel,
                    include_player_data=include_player_data,
                    include_audio_player=include_audio_player,
                    include_station_menu=include_station_menu,
                    include_external_panel=include_external_panel,
                    include_map_ui=include_map_ui,
                    include_codex=include_codex,
                    include_main_menu=include_main_menu,
                    include_powerplay=include_powerplay,
                    include_extra_contexts=include_extra_contexts,
                    include_components=include_components,
                )
                end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
                end_res = end_fn() if callable(end_fn) else None
                if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                    continue
                return snap, time.monotonic_ns()
            except (PacketAnchorChanged, NativeReadError) as exc:
                last_err = exc
                continue
            finally:
                if getattr(session, 'packet_id', None) is not None:
                    try:
                        session.discard()
                    except Exception:
                        pass
        if last_err is not None:
            raise last_err
        return None

    def resolve_ds_context_label(
        self, context: ProductContext, ds_context: str, *, root_class: str | None = None,
    ) -> tuple[str, ...]:
        """Lazily resolve a Scaleform control's DataStore `context` path with bounded caching."""
        if not isinstance(ds_context, str) or not ds_context.startswith('/'):
            return ()
        if root_class != self._ds_context_root_class:
            self._ds_context_cache.clear()
            self._ds_context_root_class = root_class
        cache_key = (root_class, ds_context)
        now_m = time.monotonic()
        cached = self._ds_context_cache.get(cache_key)
        if cached is not None and (cached[1] is None or now_m < cached[1]):
            return cached[0]
        session = None
        try:
            session, _cache = self._ensure_session(context)
            hub = self._ensure_root_hub()
            game = {'pid': context.pid, 'creation': context.creation, 'path': context.executable, 'build_id': context.build_id}
            begin_fn = getattr(session, 'begin', None)
            if callable(begin_fn):
                try:
                    begin_fn(2000, 600, fast=bool(getattr(session, 'supports_fast_packet', False)))
                except TypeError:
                    begin_fn(2000, 600)
            res = hub.datastore.read_subtrees(session, game, [(ds_context, 1, 24)])
            node = res[1].get(ds_context) if (res is not None and isinstance(res[1], dict)) else None
            texts: list[str] = []
            if isinstance(node, dict):
                pref = ('label', 'title', 'name', 'tooltip', 'tooltipDescription', 'description')
                skip = ('id', 'context', 'sortfield')
                drop_sfx = ('icon', 'asset', 'image', 'colour', 'color')
                groups = ([node.get(k) for k in pref], [v for k, v in node.items() if str(k).lower() not in skip and not str(k).lower().endswith(drop_sfx)])
                for group in groups:
                    for raw in group:
                        if not isinstance(raw, str) or not raw.strip() or raw.strip().startswith('img://'):
                            continue
                        txt = hub.translate(session, game, raw)
                        if txt and not txt.startswith('$') and txt not in texts:
                            texts.append(txt)
                        if len(texts) >= 2:
                            break
                    if texts:
                        break
            end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
            end_res = end_fn() if callable(end_fn) else None
            if res is None or (isinstance(end_res, dict) and end_res.get('validated', True) is not True):
                return ()
            resolved = tuple(texts)
        except Exception:
            return ()
        finally:
            if session is not None and getattr(session, 'packet_id', None) is not None:
                try:
                    session.discard()
                except Exception:
                    pass
        if len(self._ds_context_cache) >= 64:
            self._ds_context_cache.pop(next(iter(self._ds_context_cache)), None)
        # Positive hits persist until root change/close(); empty validated misses retry after 500ms for hydration.
        self._ds_context_cache[cache_key] = (resolved, None if resolved else (time.monotonic() + 0.5))
        return resolved

    def close(self) -> ProviderStopProof:
        session = self._session
        scanner = self._vtable_scanner
        self._cache = None
        self._ds_context_cache.clear()
        self._ds_context_root_class = None
        if self._root_hub is not None:
            self._root_hub.invalidate()
            self._root_hub = None
        if self._ship_hub is not None:
            radar = getattr(self._ship_hub, 'radar_cache', None)
            self._kept_radar = radar.carried_over() if hasattr(radar, 'carried_over') else None
            self._ship_hub.invalidate()
            self._ship_hub = None
        if self._data_hub is not None:
            self._data_hub.invalidate()
            self._data_hub = None
        if self._universe_hub is not None:
            self._universe_hub.invalidate()
            self._universe_hub = None
        if session is None and scanner is None:
            self._scanner_ident = None
            self._close_pending = False
            return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ui_provider_collector_not_opened')
        scanner_ok = True
        if scanner is not None:
            scanner_ok = scanner.close(timeout=2.0)
            if scanner_ok:
                self._vtable_scanner = None
        if session is not None:
            try:
                session.__exit__(None, None, None)
            except Exception as error:
                self._close_pending = True
                return ProviderStopProof(detail='ui_provider_close_' + type(error).__name__)
            if (
                getattr(session, 'child', None) is not None
                or (
                    getattr(session, 'reader_thread', None) is not None
                    and session.reader_thread.is_alive()
                )
                or getattr(session, 'closed', True) is not True
            ):
                self._close_pending = True
                return ProviderStopProof(pending_jobs=1, detail='ui_provider_close_incomplete')
            self._session = None
        if not scanner_ok:
            self._close_pending = True
            return ProviderStopProof(pending_jobs=1, detail='ui_provider_close_incomplete')
        self._scanner_ident = None
        self._close_pending = False
        return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='read_only_collector_closed_no_game_exit_requested')
