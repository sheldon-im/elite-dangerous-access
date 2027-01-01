"""Single read-only UniverseHub coordinating 2-tier macro/local spatial and FSS reads.

Architectural invariants (0% overlap with UIRootHub, ShipStateHub, DataFlowHub):
- Owns external spatial environment ONLY: star-system topology (bodies, rings,
  stations, signals, space zone), local planetary-ring asteroid geometry, and
  Full Spectrum Scanner (FSS) state, unfound system signals, and screen text.
- Never imports or calls UIRootHub, ShipStateHub, or DataFlowHub.
- Receives observer pose solely as a transient immutable ``ReferenceFrame``.
- Enforces the Fair-Play Gate: mineral/content/motherlode data is unlocked ONLY
  for asteroid persistent IDs present in caller-supplied ``prospected_ids``.
- Pure read-only watch packets; fail-closed on unknown builds or process changes.
"""
from __future__ import annotations

from collections import deque
from dataclasses import replace
import struct
import time
from typing import Any, Collection

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged

from .constants import (
    KNOWN_UNIVERSE_RECIPES_BY_BUILD,
    UniverseBuildRecipe,
    classify_space_zone,
)
from .dss_reader import (
    DssNativeSnapshot,
    DssSystemCache,
    read_dss_native_state,
)
from .fss_reader import (
    FssScreen,
    FssSignals,
    FssSnapshot,
    FssText,
    read_fss_state,
)
from .local_reader import LocalRingAsteroidReader
from .macro_reader import MacroSystemReader
from .models import (
    LocalEnvironmentView,
    MacroSystemView,
    ReferenceFrame,
    UniverseEvent,
    UniverseSnapshot,
)
from .resource_table import ResourceStringTableReader


class UniverseHub:
    """2-tier pure in-memory hub for macro star-system topology and local ring asteroids."""

    def __init__(
        self,
        *,
        recipes_by_build: dict[str, UniverseBuildRecipe] | None = None,
        local_reader: LocalRingAsteroidReader | None = None,
        macro_reader: MacroSystemReader | None = None,
        resource_table: ResourceStringTableReader | None = None,
        fss_signals: FssSignals | None = None,
        fss_screen: FssScreen | None = None,
    ) -> None:
        self._recipes_by_build = (
            recipes_by_build if recipes_by_build is not None else KNOWN_UNIVERSE_RECIPES_BY_BUILD
        )
        if resource_table is not None:
            self.resource_table = resource_table
        elif local_reader is not None:
            self.resource_table = local_reader.resource_table
        else:
            self.resource_table = ResourceStringTableReader()
        self.local_reader = local_reader or LocalRingAsteroidReader(resource_table=self.resource_table)
        self.macro_reader = macro_reader or MacroSystemReader()
        self.fss_signals = fss_signals if fss_signals is not None else FssSignals()
        self.fss_screen = fss_screen if fss_screen is not None else FssScreen()
        self.dss_cache = DssSystemCache()
        self._identity: tuple[int | None, str | None, str, int] | None = None
        self._generation: int = 0
        self._latest: UniverseSnapshot | None = None
        self._last_macro_mono: float = 0.0
        self._events: deque[UniverseEvent] = deque(maxlen=128)
        # Pending staged transaction for atomic commit/rollback across shared or owned watch packets
        self._staged_tx: tuple[UniverseSnapshot | None, bool, float, Any, Any] | None = None

    def invalidate(self) -> None:
        self.local_reader.invalidate()
        self.macro_reader.invalidate()
        self.resource_table.invalidate()
        self.fss_signals = FssSignals()
        self.fss_screen.invalidate()
        self.dss_cache.invalidate()
        self._identity = None
        self._latest = None
        self._last_macro_mono = 0.0
        self._events.clear()
        self._staged_tx = None

    def read_fss(self, session, *, with_text: bool = True) -> tuple[FssSnapshot | None, FssText | None]:
        """Read Full Spectrum Scanner state and (when requested) screen text."""
        snapshot = read_fss_state(session, self.fss_signals)
        if snapshot is None or not with_text:
            return snapshot, None
        return snapshot, self.fss_screen.read_text(session)

    def read_dss(self, session) -> DssNativeSnapshot | None:
        """Read Detailed Surface Scanner native state from SAAModeActivity and ProbeMgr pools."""
        return read_dss_native_state(session, cache=self.dss_cache)

    def _ensure_identity(
        self,
        session,
        game: dict[str, Any] | None,
    ) -> tuple[bool, UniverseBuildRecipe | None, int]:
        """Validate session/build identity and auto-invalidate on process or build change."""
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return False, None, 0
        s_bid = getattr(session, 'build_id', None)
        g_bid = game.get('build_id') if isinstance(game, dict) else None
        if isinstance(s_bid, str) and s_bid and isinstance(g_bid, str) and g_bid and s_bid != g_bid:
            self.invalidate()
            return False, None, 0
        bid = s_bid or g_bid
        if not isinstance(bid, str) or not bid:
            self.invalidate()
            return False, None, 0
        recipe = self._recipes_by_build.get(bid)
        if recipe is None:
            self.invalidate()
            return False, None, 0
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            self.invalidate()
            return False, None, 0

        s_game = getattr(session, 'game', None)
        pid_raw = (game.get('pid') if isinstance(game, dict) else None) or (
            s_game.get('pid') if isinstance(s_game, dict) else None
        )
        pid = int(pid_raw) if isinstance(pid_raw, int) else None
        creation_raw = (game.get('creation') if isinstance(game, dict) else None) or (
            s_game.get('creation') if isinstance(s_game, dict) else None
        )
        creation = str(creation_raw) if creation_raw is not None else None
        cur_id = (pid, creation, bid, mb)
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id
        return True, recipe, mb

    def latest_snapshot(self) -> UniverseSnapshot | None:
        return self._latest

    def query(self, domain: str) -> Any:
        snap = self._latest
        if snap is None:
            return None
        return snap.query(domain)

    def drain_events(self) -> list[UniverseEvent]:
        out = list(self._events)
        self._events.clear()
        return out

    def status(self) -> dict[str, Any]:
        snap = self._latest
        return {
            'ready': snap is not None,
            'generation': self._generation,
            'captured_mono': snap.captured_mono if snap is not None else 0.0,
            'star_system': snap.macro.star_system if snap is not None else '',
            'space_zone': snap.macro.space_zone if snap is not None else 'unknown',
            'body_count': len(snap.macro.bodies) if snap is not None else 0,
            'ring_count': len(snap.macro.rings_and_belts) if snap is not None else 0,
            'station_count': len(snap.macro.stations_and_ports) if snap is not None else 0,
            'signal_count': len(snap.macro.signals_and_sites) if snap is not None else 0,
            'in_planetary_ring': snap.local.in_planetary_ring if snap is not None else False,
            'active_ring_cells': snap.local.active_ring_cell_count if snap is not None else 0,
            'nearby_asteroid_count': len(snap.local.asteroids) if snap is not None else 0,
            'pending_events': len(self._events),
        }

    def _emit_deltas(
        self,
        prev: UniverseSnapshot | None,
        cur: UniverseSnapshot,
        *,
        now_mono: float,
    ) -> None:
        if prev is None:
            return
        if cur.macro.star_system and prev.macro.star_system and cur.macro.star_system != prev.macro.star_system:
            self._events.append(
                UniverseEvent(
                    kind='system_changed',
                    domain='macro',
                    payload={
                        'from_system': prev.macro.star_system,
                        'to_system': cur.macro.star_system,
                        'system_address': cur.macro.system_address,
                    },
                    observed_mono=now_mono,
                )
            )
        if cur.macro.space_zone != prev.macro.space_zone and cur.macro.space_zone != 'unknown':
            self._events.append(
                UniverseEvent(
                    kind='zone_changed',
                    domain='macro',
                    payload={
                        'from_zone': prev.macro.space_zone,
                        'to_zone': cur.macro.space_zone,
                    },
                    observed_mono=now_mono,
                )
            )
        if cur.local.in_planetary_ring != prev.local.in_planetary_ring:
            self._events.append(
                UniverseEvent(
                    kind='entered_ring' if cur.local.in_planetary_ring else 'left_ring',
                    domain='local',
                    payload={
                        'active_ring_cells': cur.local.active_ring_cell_count,
                        'nearest_surface_m': cur.local.nearest_surface_m,
                    },
                    observed_mono=now_mono,
                )
            )

    def _build_snapshot_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        recipe: UniverseBuildRecipe,
        mb: int,
        ref_frame: ReferenceFrame | None,
        include_macro: bool,
        include_local: bool,
        force_macro: bool,
        macro_interval_s: float,
        ship_entity_addr: int | None,
        prospected_ids: Collection[tuple[int, int]],
        depleted_ids: Collection[tuple[int, int]],
        status_flags: int | None,
        fsd_state: str,
        max_asteroids: int,
        ts: float,
        commit_local_anchors: bool = True,
    ) -> tuple[UniverseSnapshot, bool] | None:
        prev = self._latest

        local_view: LocalEnvironmentView | None = None
        if include_local:
            local_view = self.local_reader.read_in_packet(
                session,
                mb=mb,
                recipe=recipe,
                ref_frame=ref_frame,
                prospected_ids=prospected_ids,
                depleted_ids=depleted_ids,
                max_asteroids=max_asteroids,
                commit_anchors=commit_local_anchors,
            )

        effective_local = (
            local_view
            if local_view is not None
            else (prev.local if prev is not None else LocalEnvironmentView())
        )
        in_ring = effective_local.in_planetary_ring

        want_macro = include_macro and (
            force_macro
            or prev is None
            or self._last_macro_mono <= 0.0
            or (ts - self._last_macro_mono) >= max(0.0, float(macro_interval_s))
        )

        macro_view: MacroSystemView | None = None
        if want_macro:
            macro_view = self.macro_reader.read_in_packet(
                session,
                game,
                mb=mb,
                recipe=recipe,
                ship_entity_addr=ship_entity_addr,
                in_planetary_ring=in_ring,
                status_flags=status_flags,
                fsd_state=fsd_state,
            )

        if local_view is None and macro_view is None:
            return None

        macro_updated = macro_view is not None
        if macro_view is not None:
            effective_macro = macro_view
            macro_ts = ts
        elif prev is not None:
            # Refresh zone dynamically when local ring presence or status flags changed
            updated_zone = classify_space_zone(
                in_planetary_ring=in_ring,
                status_flags=status_flags,
                fsd_state=fsd_state,
            )
            if updated_zone != 'unknown' and updated_zone != prev.macro.space_zone:
                effective_macro = replace(prev.macro, space_zone=updated_zone)
            elif not in_ring and prev.macro.space_zone == 'planetary_ring':
                # Left planetary ring without status/FSD hints: clear stale ring zone without guessing
                effective_macro = replace(prev.macro, space_zone='unknown')
            else:
                effective_macro = prev.macro
            macro_ts = prev.macro_captured_mono
        else:
            effective_macro = MacroSystemView(
                space_zone=classify_space_zone(
                    in_planetary_ring=in_ring,
                    status_flags=status_flags,
                    fsd_state=fsd_state,
                )
            )
            macro_ts = 0.0

        local_ts = ts if local_view is not None else (prev.local_captured_mono if prev is not None else 0.0)
        snap = UniverseSnapshot(
            captured_mono=ts,
            macro_captured_mono=macro_ts,
            local_captured_mono=local_ts,
            generation=self._generation + 1,
            macro=effective_macro,
            local=effective_local,
        )
        return snap, macro_updated

    def _commit_snapshot(self, snap: UniverseSnapshot, *, macro_updated: bool, ts: float) -> UniverseSnapshot:
        prev = self._latest
        self.local_reader.commit_staged_anchors()
        self._generation = snap.generation
        if macro_updated:
            self._last_macro_mono = ts
        self._emit_deltas(prev, snap, now_mono=ts)
        self._latest = snap
        return snap

    def commit_staged(self) -> UniverseSnapshot | None:
        """Promote the staged snapshot and sub-reader caches after packet validation succeeds."""
        tx = self._staged_tx
        self._staged_tx = None
        if tx is None:
            return None
        snap, macro_updated, ts, _res_backup, _ssdc_backup = tx
        if snap is None:
            self.local_reader.discard_staged_anchors()
            return None
        return self._commit_snapshot(snap, macro_updated=macro_updated, ts=ts)

    def discard_staged(self) -> None:
        """Roll back all sub-reader caches and drop staged snapshot on validation failure or abort."""
        tx = self._staged_tx
        self._staged_tx = None
        self.local_reader.discard_staged_anchors()
        if tx is not None:
            _snap, _macro_updated, _ts, res_backup, ssdc_backup = tx
            self.resource_table.restore_state(res_backup)
            self.macro_reader.restore_cache_state(ssdc_backup)

    def read_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        ref_frame: ReferenceFrame | None = None,
        include_macro: bool = True,
        include_local: bool = True,
        force_macro: bool = False,
        macro_interval_s: float = 2.0,
        ship_entity_addr: int | None = None,
        prospected_ids: Collection[tuple[int, int]] = (),
        depleted_ids: Collection[tuple[int, int]] = (),
        status_flags: int | None = None,
        fsd_state: str = '',
        max_asteroids: int = 32,
        now_mono: float | None = None,
        commit: bool = True,
    ) -> UniverseSnapshot | None:
        """Read a 2-tier universe snapshot inside an ALREADY-OPEN watch packet.

        Pass ``commit=False`` when sharing a watch packet across hubs, then call
        ``commit_staged()`` after the packet validates or ``discard_staged()`` on abort.
        """
        if self._staged_tx is not None:
            self.discard_staged()
        ok, recipe, mb = self._ensure_identity(session, game)
        if not ok or recipe is None:
            return None
        ts = float(now_mono) if now_mono is not None else time.monotonic()
        res_backup = self.resource_table.snapshot_state()
        ssdc_backup = self.macro_reader.snapshot_cache_state()
        self._staged_tx = (None, False, ts, res_backup, ssdc_backup)
        try:
            built = self._build_snapshot_in_packet(
                session,
                game,
                recipe=recipe,
                mb=mb,
                ref_frame=ref_frame,
                include_macro=include_macro,
                include_local=include_local,
                force_macro=force_macro,
                macro_interval_s=macro_interval_s,
                ship_entity_addr=ship_entity_addr,
                prospected_ids=prospected_ids,
                depleted_ids=depleted_ids,
                status_flags=status_flags,
                fsd_state=fsd_state,
                max_asteroids=max_asteroids,
                ts=ts,
                commit_local_anchors=False,
            )
        except Exception:
            self.discard_staged()
            raise
        if built is None:
            self.discard_staged()
            return None
        snap, macro_updated = built
        self._staged_tx = (snap, macro_updated, ts, res_backup, ssdc_backup)
        if commit:
            return self.commit_staged()
        return snap

    def read_snapshot(
        self,
        session,
        game: dict[str, Any],
        *,
        ref_frame: ReferenceFrame | None = None,
        include_macro: bool = True,
        include_local: bool = True,
        force_macro: bool = False,
        macro_interval_s: float = 2.0,
        ship_entity_addr: int | None = None,
        prospected_ids: Collection[tuple[int, int]] = (),
        depleted_ids: Collection[tuple[int, int]] = (),
        status_flags: int | None = None,
        fsd_state: str = '',
        max_asteroids: int = 32,
        now_mono: float | None = None,
    ) -> UniverseSnapshot | None:
        """Open a bounded watch packet, read the 2-tier universe snapshot, and commit ONLY if validated."""
        ok, recipe, mb = self._ensure_identity(session, game)
        if not ok or recipe is None:
            return None
        if getattr(session, 'packet_id', None) is not None:
            return None

        packet_open = False
        try:
            if include_local and include_macro:
                max_cmds = 8192
            elif include_local:
                max_cmds = 6000
            else:
                max_cmds = 2048
            session.begin(max_cmds, 4000, fast=bool(getattr(session, 'supports_fast_packet', False)))
            packet_open = True
            snap = self.read_in_packet(
                session,
                game,
                ref_frame=ref_frame,
                include_macro=include_macro,
                include_local=include_local,
                force_macro=force_macro,
                macro_interval_s=macro_interval_s,
                ship_entity_addr=ship_entity_addr,
                prospected_ids=prospected_ids,
                depleted_ids=depleted_ids,
                status_flags=status_flags,
                fsd_state=fsd_state,
                max_asteroids=max_asteroids,
                now_mono=now_mono,
                commit=False,
            )
            end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
            end_res = end_fn() if callable(end_fn) else None
            packet_open = False
            if not isinstance(end_res, dict) or end_res.get('validated') is not True:
                self.discard_staged()
                return None
            if snap is None:
                self.discard_staged()
                return None
            return self.commit_staged()
        except (PacketAnchorChanged, NativeReadError, ValueError, KeyError, struct.error):
            self.discard_staged()
            return None
        finally:
            self.discard_staged()
            if packet_open and getattr(session, 'packet_id', None) is not None:
                discard = getattr(session, 'discard', None)
                if callable(discard):
                    try:
                        discard()
                    except Exception:
                        pass
