"""Runtime synchronization and Left Alt+K hotkey dispatch for pure in-memory MiningMonitor."""
from __future__ import annotations

import time
from typing import Any, Sequence

from ..mining_monitor import is_depletion_ship_computer_text
from ..ui import UIProvider
from .mining_sonar_sync import build_mining_ref_frame_from_collision


class MiningMonitorSyncMixin:
    """Mixin coordinating MiningMonitor alerts, ShipComputer depletion handoff, and Left Alt+K."""

    def _active_mining_hold_id(self) -> tuple[int, int] | None:
        mon = getattr(self, 'mining_monitor', None)
        if mon is None:
            return None
        return getattr(mon, 'active_mining_persist_id', None)

    def _mining_depleted_ids(self) -> frozenset[tuple[int, int]]:
        mon = getattr(self, 'mining_monitor', None)
        if mon is None or not hasattr(mon, 'depleted_ids'):
            return frozenset()
        return mon.depleted_ids()

    def _consume_ship_computer_mining_depletion(self, texts: Sequence[str]) -> bool:
        """Queue live ShipComputer depletion text for MiningMonitor and report deduplication."""
        if not texts:
            return False
        matched = [txt for txt in texts if is_depletion_ship_computer_text(txt)]
        if not matched:
            return False
        if not getattr(self, 'mining_monitor', None):
            return False
        flight_ok_fn = getattr(self, '_is_mining_ring_flight_allowed', None)
        if callable(flight_ok_fn) and not bool(flight_ok_fn()):
            return False
        in_ring_fn = getattr(self, '_mining_in_planetary_ring', None)
        in_ring = bool(in_ring_fn(refresh_from_provider=True)) if callable(in_ring_fn) else bool(
            getattr(self, '_mining_sonar_in_ring', False)
        )
        if not in_ring:
            return False
        buf = getattr(self, '_pending_mining_sc_texts', None)
        if not isinstance(buf, list):
            buf = []
            self._pending_mining_sc_texts = buf
        buf.extend(matched)
        # Immediately advance MiningMonitor so depletion speech fires on this tick without
        # waiting for the next poll cycle and without duplicating ShipComputer's raw text.
        self._poll_mining_monitor()
        return True

    def _poll_mining_monitor(self) -> None:
        """Advance pure in-memory MiningMonitor from live hubs and deliver intervention alerts."""
        mon = getattr(self, 'mining_monitor', None)
        if mon is None or getattr(self, 'engine', None) is None:
            return

        provider = getattr(self, 'provider', None)
        uni_events: list[Any] = []
        if isinstance(provider, UIProvider) and hasattr(provider, 'drain_universe_events'):
            try:
                uni_events = provider.drain_universe_events()
            except Exception:
                uni_events = []

        _val = self._read_valid_state
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        in_game_now = bool(in_game_fn()) if callable(in_game_fn) else True
        vehicle_val = _val('context.vehicle')
        vehicle_ctx = vehicle_val if isinstance(vehicle_val, str) else None
        if vehicle_ctx is None:
            lk_fn = getattr(self, '_last_known_vehicle_context', None)
            if callable(lk_fn):
                vehicle_ctx = lk_fn()

        docked_now = _val('vehicle.docked') is True
        landed_now = _val('vehicle.landed') is True
        supercruise_now = _val('flight.supercruise') is True
        fsd_jump_now = _val('flight.fsd_jump') is True
        glide_now = _val('flight.glide_mode') is True
        gui_focus_now = _val('navigation.gui_focus')
        dash_open_now = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        is_fg_now = bool(self._is_game_foreground()) if callable(getattr(self, '_is_game_foreground', None)) else True
        verbosity = getattr(self.controller, 'verbosity', 'normal') if self.controller is not None else 'normal'

        get_uni = getattr(self, '_latest_universe_snapshot', None)
        get_ship = getattr(self, '_latest_ship_state_snapshot', None)
        get_df = getattr(self, '_latest_data_flow_snapshot', None)
        uni_snap = get_uni() if callable(get_uni) else None
        ship_snap = get_ship() if callable(get_ship) else None
        df_snap = get_df() if callable(get_df) else None

        now_m = time.monotonic()
        col_snap = getattr(self, '_latest_collision_snap', None)
        col_mono = float(getattr(self, '_latest_collision_snap_mono', 0.0) or 0.0)
        ref_frame = (
            build_mining_ref_frame_from_collision(col_snap)
            if (col_snap is not None and col_mono > 0.0 and (now_m - col_mono) <= 2.5)
            else None
        )

        rad_snap = getattr(self, '_latest_radar_snap', None)
        rad_mono = float(getattr(self, '_latest_radar_snap_mono', 0.0) or 0.0)
        if rad_snap is None or rad_mono <= 0.0 or (now_m - rad_mono) > 2.5:
            rad_snap = (
                provider.latest_radar_snapshot(max_age_s=2.5)
                if isinstance(provider, UIProvider)
                else None
            )

        hud_snap = (
            provider.latest_hud_snapshot(max_age_s=2.5)
            if isinstance(provider, UIProvider)
            else None
        )
        hud_tname = getattr(hud_snap, 'target_name', None) if hud_snap is not None else None

        sc_texts: list[str] = []
        pending_sc = getattr(self, '_pending_mining_sc_texts', None)
        if isinstance(pending_sc, list) and pending_sc:
            sc_texts.extend(pending_sc)
            pending_sc.clear()
        ship_sc = getattr(ship_snap, 'ship_computer', None) if ship_snap is not None else None
        if ship_sc is not None:
            cap_mono = float(getattr(ship_snap, 'captured_mono', 0.0) or 0.0)
            ship_sc_fresh = (cap_mono <= 0.0 or (now_m - cap_mono) <= 4.0)
            raw_new = tuple(
                e.strip()
                for e in (getattr(ship_sc, 'new_log_entries', ()) or ())
                if isinstance(e, str) and e.strip()
            )
            if ship_sc_fresh and raw_new:
                sc_key = (cap_mono, getattr(ship_sc, 'log_last_index', None), raw_new)
                if sc_key != getattr(self, '_last_mining_ship_sc_key', None):
                    self._last_mining_ship_sc_key = sc_key
                    sc_texts.extend(raw_new)

        res = mon.update(
            universe_snap=uni_snap,
            universe_events=uni_events,
            ship_snap=ship_snap,
            data_flow_snap=df_snap,
            radar_snap=rad_snap,
            ref_frame=ref_frame,
            hud_target_name=hud_tname,
            ship_computer_texts=sc_texts,
            in_game=in_game_now,
            vehicle_ctx=vehicle_ctx,
            docked=docked_now,
            landed=landed_now,
            supercruise=supercruise_now,
            fsd_jump=fsd_jump_now,
            glide_mode=glide_now,
            gui_focus=gui_focus_now,
            dashboard_open=dash_open_now,
            foreground=is_fg_now,
            mining_sonar_enabled=bool(getattr(self, '_mining_sonar_enabled', False)),
            verbosity=verbosity,
        )
        self.state['mining_monitor'] = mon.status()

        if res.active_mining_changed:
            poll_ms = getattr(self, '_poll_mining_sonar', None)
            if callable(poll_ms):
                poll_ms()

        if res.alerts:
            ordered = sorted(res.alerts, key=lambda item: -item[1])
            seen_txt: list[str] = []
            for txt, _prio, _key in ordered:
                if txt and txt not in seen_txt:
                    seen_txt.append(txt)
            if seen_txt:
                combined_text = '. '.join(seen_txt)
                top_prio = ordered[0][1]
                top_key = ordered[0][2]
                msg = self.engine.make_message(
                    combined_text, top_prio, f'{top_key}:{time.monotonic_ns()}', scope='status',
                )
                self.deliver([msg])
                self.record('system', 'mining_monitor_alert', {
                    'alerts': [{'text': t0, 'priority': p0, 'key': k0} for t0, p0, k0 in ordered],
                    'combined_text': combined_text,
                    'status': self.state.get('mining_monitor'),
                })

    def _dispatch_mining_status_hotkey(self) -> None:
        """Read full live mining, refinery, limpet, and cargo status via Left Alt+K."""
        if self._hotkey_out_of_game_blocked():
            return
        if self.engine is None:
            return
        mon = getattr(self, 'mining_monitor', None)
        if mon is None:
            return

        provider = getattr(self, 'provider', None)
        uni_snap = self._latest_universe_snapshot() if callable(getattr(self, '_latest_universe_snapshot', None)) else None
        ship_snap = self._latest_ship_state_snapshot() if callable(getattr(self, '_latest_ship_state_snapshot', None)) else None
        df_snap = self._latest_data_flow_snapshot() if callable(getattr(self, '_latest_data_flow_snapshot', None)) else None

        if isinstance(provider, UIProvider):
            if ship_snap is None:
                ship_snap = provider.request_ship_state_snapshot(timeout=0.5)
                if not self._refresh_owner_after_blocking_call():
                    return
            if df_snap is None:
                df_snap = provider.latest_data_flow_snapshot(max_age_s=15.0)
            if uni_snap is None:
                uni_snap = provider.request_universe_snapshot(force_macro=False, timeout=0.5)
                if not self._refresh_owner_after_blocking_call():
                    return

        now_m = time.monotonic()
        col_snap = getattr(self, '_latest_collision_snap', None)
        col_mono = float(getattr(self, '_latest_collision_snap_mono', 0.0) or 0.0)
        ref_frame = (
            build_mining_ref_frame_from_collision(col_snap)
            if (col_snap is not None and col_mono > 0.0 and (now_m - col_mono) <= 2.5)
            else None
        )
        hud_snap = (
            provider.latest_hud_snapshot(max_age_s=2.5)
            if isinstance(provider, UIProvider)
            else None
        )
        hud_tname = getattr(hud_snap, 'target_name', None) if hud_snap is not None else None

        text = mon.format_mining_status(
            universe_snap=uni_snap,
            ship_snap=ship_snap,
            data_flow_snap=df_snap,
            ref_frame=ref_frame,
            hud_target_name=hud_tname,
        )
        # L1 Speech-Before-Record: deliver spoken status before writing trace event.
        msg = self.engine.make_message(text, 55, f'hud:mining_status:{time.monotonic_ns()}', scope='hud_query')
        self.deliver([msg])
        self.record('system', 'mining_status_read', {
            'text': text,
            'status': mon.status(),
        })

    def _reset_mining_monitor_state(self) -> None:
        pending_sc = getattr(self, '_pending_mining_sc_texts', None)
        if isinstance(pending_sc, list):
            pending_sc.clear()
        self._last_mining_ship_sc_key = None
        mon = getattr(self, 'mining_monitor', None)
        if mon is not None:
            mon.reset()
            self.state['mining_monitor'] = mon.status()
