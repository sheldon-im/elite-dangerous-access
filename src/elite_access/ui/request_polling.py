"""UIProvider native status polling and on-demand snapshot request handlers."""
from __future__ import annotations

import re
import time

from native.hubs.build_support import HUB_BACKED_KINDS, native_data_flow_kinds
from native.hubs.ship_state import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD
from native.hubs.universe import KNOWN_UNIVERSE_RECIPES_BY_BUILD

_WIN_PATH_RE = re.compile(
    r"""(?:"[A-Za-z]:[\\/][^"\r\n]*"|'[A-Za-z]:[\\/][^'\r\n]*'|[A-Za-z]:[\\/][^'",;)}\]:\r\n]+)"""
)


class RequestPollingMixin:
    def _poll_native_status_and_requests(self, reader, loop_state, fg_ns: bool) -> bool:
        now_ns_poll = time.monotonic()
        if self._last_native_status is None:
            ns_interval = 0.50
        elif fg_ns:
            ns_interval = 0.03
        else:
            ns_interval = 0.25
        if (now_ns_poll - loop_state.last_native_status_poll) >= ns_interval:
            # Without ship pools, ShipStateHub fails its identity check, and invalidate() wipes
            # the radar, docking and collision caches. Skip the live status read on such builds.
            ship_pools = KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD.get(getattr(self._context, 'build_id', None))
            live_st_fn = getattr(reader, 'read_live_status', None) if ship_pools else None
            if callable(live_st_fn):
                loop_state.last_native_status_poll = now_ns_poll
                try:
                    st_res = live_st_fn(self._context)
                    if getattr(self, '_native_status_last_error', None) is not None:
                        with self._lock:
                            self._native_status_last_error = None
                    if st_res is not None:
                        st_snap, st_ns = st_res
                        if getattr(st_snap, 'is_transient_zero_frame', False):
                            st_res = None
                        else:
                            raw_gf = getattr(st_snap, 'gui_focus', None)
                            norm_gf = raw_gf if type(raw_gf) is int and 1 <= raw_gf <= 11 else None
                            with self._lock:
                                self._last_native_status = st_snap
                                self._last_native_status_ns = st_ns
                                self._native_status_read_seq += 1
                                if not self._paused_for_dashboard and norm_gf != self._gui_focus:
                                    self._gui_focus = norm_gf
                                    self._gui_focus_epoch += 1
                                    self._absent_streak = 0
                                    if norm_gf != 5:
                                        self._outfitting_header_announced = False
                                        self._last_outfitting_header_text = None
                                    if norm_gf not in (6, 7, 8) and getattr(self, '_on_map_canvas', False):
                                        self._on_map_canvas = False
                                        self.publication_ready.set()
                                    if norm_gf is not None:
                                        self._cockpit_ui_absent_confirmed = False
                                        self._settle_retries = max(self._settle_retries, 6)
                                    keep_hist = self._snapshot_matches_gui_focus(self._prev_announced, norm_gf)
                                    if not self._snapshot_matches_gui_focus(self._current_snapshot, norm_gf):
                                        self._clear_live_locked(keep_history=keep_hist)
                    elif self._last_native_status is not None and self._last_native_status_ns is not None:
                        # Hold last valid status briefly across ~240ms SupercruiseExit/FSDJump
                        # zero-frame drops; clear only after sustained absence (> 1.5s).
                        if (time.monotonic_ns() - self._last_native_status_ns) > 1_500_000_000:
                            with self._lock:
                                self._last_native_status = None
                                self._last_native_status_ns = None
                except Exception as exc:
                    safe_msg = _WIN_PATH_RE.sub('<path>', str(exc))[:160]
                    with self._lock:
                        self._native_status_last_error = (
                            f'{type(exc).__name__}: {safe_msg}' if safe_msg else type(exc).__name__
                        )
        with self._lock:
            active_scaleform_ui = (not self._paused_for_dashboard) and self._has_active_ui_locked()
            cur_settle = self._settle_retries
            cur_epoch_seen = self._input_epoch_seen
            cur_press_seen = getattr(self, '_ui_press_epoch_seen', None)
        df_interval = (1.5 if active_scaleform_ui else 0.75) if fg_ns else 2.0
        ctx_build = getattr(self._context, 'build_id', None)
        # DataFlowHub is worth a packet when at least one kind it backs is native on this build.
        df_kinds = native_data_flow_kinds(ctx_build)
        df_build_ok = bool(df_kinds & HUB_BACKED_KINDS)
        elapsed_df = now_ns_poll - loop_state.last_data_flow_poll
        input_busy = False
        gate = self._input_gate
        if gate is not None and active_scaleform_ui and fg_ns:
            can_obs = True
            if hasattr(gate, 'can_observe_ui'):
                try:
                    can_obs = bool(gate.can_observe_ui())
                except Exception:
                    can_obs = False
            if can_obs:
                try:
                    press_now = gate.ui_press_epoch() if hasattr(gate, 'ui_press_epoch') else None
                except Exception:
                    press_now = None
                # Defer DataFlowHub past a fresh keypress or pending settle retries (up to a
                # 15.0s hard starvation ceiling) so a slow synchronous read never stalls the
                # focus read that just woke the loop.
                if elapsed_df < 15.0 and (
                    cur_settle > 0
                    or bool(getattr(self, '_focus_refresh_requested', False))
                    or bool(getattr(self, '_focus_speech_suppressed', False))
                    or (press_now is not None and press_now != cur_press_seen)
                ):
                    input_busy = True
                elif elapsed_df < 3.0:
                    try:
                        g_st = gate.status()
                    except Exception:
                        g_st = None
                    # Defer during held scroll keys or other epoch transitions up to the 3.0s cap
                    # so DataFlowHub still refreshes once the key settles or between bursts.
                    if isinstance(g_st, dict) and (
                        g_st.get('epoch') != cur_epoch_seen
                        or bool(g_st.get('keys_held'))
                    ):
                        input_busy = True
        if df_build_ok and not input_busy and elapsed_df >= df_interval:
            df_fn = getattr(reader, 'read_data_flow_snapshot', None)
            if callable(df_fn):
                try:
                    with self._lock:
                        cur_ship = self._last_ship_state_snapshot
                        cur_st = self._last_native_status
                    st_flags = getattr(cur_st, 'flags', 0) if cur_st is not None else 0
                    on_foot_now = bool(cur_st is not None and (int(getattr(cur_st, 'flags2', 0) or 0) & 1))
                    in_ship_now = bool((st_flags & (1 << 24)) and not on_foot_now)
                    docked_or_landed = bool(st_flags & 3)
                    ship_interval = 5.0 if docked_or_landed else 2.0
                    ship_elapsed = now_ns_poll - loop_state.last_ship_state_poll
                    # Without ship pools, ShipStateHub fails its identity check and
                    # invalidate() wipes the radar, docking and collision caches.
                    need_ship_refresh = (
                        not on_foot_now
                        and bool(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD.get(ctx_build))
                        and (
                            (cur_ship is None and (in_ship_now or ship_elapsed >= 5.0))
                            or (in_ship_now and ship_elapsed >= ship_interval)
                            # Without native status there are no flags to tell "in ship".
                            or ('status' not in df_kinds and ship_elapsed >= 5.0)
                        )
                    )
                    ship_fn = getattr(reader, 'read_ship_state_snapshot', None) if need_ship_refresh else None
                    if callable(ship_fn):
                        try:
                            ss_res = ship_fn(
                                self._context,
                                include_status=False,
                                include_collision=False,
                                include_docking=False,
                                include_radar=False,
                                include_telemetry=True,
                                include_components=False,
                            )
                            if ss_res is not None:
                                ss_snap, ss_ns = ss_res
                                with self._lock:
                                    self._last_ship_state_snapshot = ss_snap
                                    self._last_ship_state_ns = ss_ns
                                    self._ship_state_read_seq += 1
                                cur_ship = ss_snap
                        except Exception:
                            pass
                        finally:
                            loop_state.last_ship_state_poll = time.monotonic()
                    df_res = df_fn(
                        self._context,
                        ship_snapshot=(None if on_foot_now else cur_ship),
                        status_snapshot=cur_st,
                    )
                    if df_res is not None:
                        df_snap, df_events, df_ns = df_res
                        with self._lock:
                            if df_snap is not None:
                                self._last_data_flow_snapshot = df_snap
                                self._last_data_flow_ns = df_ns
                                self._data_flow_read_seq += 1
                            if df_events:
                                self._data_flow_events.extend(df_events)
                except Exception:
                    pass
                finally:
                    loop_state.last_data_flow_poll = time.monotonic()
        uni_build_ok = isinstance(ctx_build, str) and ctx_build in KNOWN_UNIVERSE_RECIPES_BY_BUILD
        if uni_build_ok and not input_busy and hasattr(self, '_last_universe_snapshot'):
            uni_fn = getattr(reader, 'read_universe_snapshot', None)
            if callable(uni_fn):
                with self._lock:
                    cur_ship = self._last_ship_state_snapshot
                    cur_col = self._last_collision_snapshot
                    cur_col_ns = self._last_collision_ns
                    cur_st = self._last_native_status
                    cur_uni = self._last_universe_snapshot
                st_flags = getattr(cur_st, 'flags', 0) if cur_st is not None else 0
                in_ship_now = bool(st_flags & (1 << 24))
                in_hyperspace = bool(st_flags & (1 << 30))
                in_supercruise = bool(st_flags & (1 << 4))
                docked_or_landed = bool(st_flags & ((1 << 0) | (1 << 1)))
                in_normal_space = in_ship_now and not in_supercruise and not docked_or_landed and not in_hyperspace
                in_ring_prev = bool(
                    cur_uni is not None
                    and getattr(getattr(cur_uni, 'local', None), 'in_planetary_ring', False)
                )
                if not fg_ns:
                    uni_interval = 5.0
                elif in_normal_space and in_ring_prev:
                    uni_interval = 0.60
                elif in_normal_space:
                    uni_interval = 2.0
                else:
                    uni_interval = 3.0
                last_uni_poll = float(getattr(loop_state, 'last_universe_poll', 0.0))
                if in_ship_now and not in_hyperspace and (now_ns_poll - last_uni_poll) >= uni_interval:
                    try:
                        now_col_ns = time.monotonic_ns()
                        col_stale = (
                            cur_col is None
                            or cur_col_ns is None
                            or (now_col_ns - cur_col_ns) > 1_000_000_000
                        )
                        if in_normal_space and col_stale:
                            col_fn = getattr(reader, 'read_collision_spatial', None)
                            if callable(col_fn):
                                try:
                                    col_res = col_fn(self._context)
                                    if col_res is not None:
                                        cur_col, cur_col_ns = col_res
                                        with self._lock:
                                            self._last_collision_snapshot = cur_col
                                            self._last_collision_ns = cur_col_ns
                                            self._collision_read_seq += 1
                                except Exception:
                                    pass
                        if (
                            cur_col is not None
                            and cur_col_ns is not None
                            and (now_col_ns - cur_col_ns) > 5_000_000_000
                        ):
                            cur_col = None
                        try:
                            uni_res = uni_fn(
                                self._context,
                                ship_snapshot=cur_ship,
                                collision_snapshot=cur_col,
                                status_snapshot=cur_st,
                                include_macro=True,
                                include_local=(in_normal_space or in_ring_prev),
                                force_macro=(cur_uni is None),
                                macro_interval_s=3.0,
                            )
                        except TypeError:
                            uni_res = uni_fn(
                                self._context,
                                ship_snapshot=cur_ship,
                                status_snapshot=cur_st,
                                include_macro=True,
                                include_local=(in_normal_space or in_ring_prev),
                                force_macro=(cur_uni is None),
                                macro_interval_s=3.0,
                            )
                        if uni_res is not None:
                            u_snap, u_events, u_ns = uni_res
                            with self._lock:
                                if u_snap is not None:
                                    self._last_universe_snapshot = u_snap
                                    self._last_universe_ns = u_ns
                                    self._universe_read_seq += 1
                                if u_events:
                                    self._universe_events.extend(u_events)
                    except Exception:
                        pass
                    finally:
                        if hasattr(loop_state, 'last_universe_poll'):
                            loop_state.last_universe_poll = time.monotonic()
        uni_req_ev = getattr(self, '_universe_req_event', None)
        if uni_req_ev is not None and uni_req_ev.is_set():
            uni_req_ev.clear()
            with self._lock:
                req_force = bool(self._universe_req_force_macro)
                self._universe_req_force_macro = False
                cur_ship = self._last_ship_state_snapshot
                cur_col = self._last_collision_snapshot
                cur_col_ns = self._last_collision_ns
                cur_st = self._last_native_status
            uni_fn = getattr(reader, 'read_universe_snapshot', None)
            if uni_build_ok and callable(uni_fn):
                try:
                    if cur_ship is None:
                        ship_fn = getattr(reader, 'read_ship_state_snapshot', None)
                        if callable(ship_fn):
                            try:
                                ss_res = ship_fn(
                                    self._context,
                                    include_status=(cur_st is None),
                                    include_collision=False,
                                    include_docking=False,
                                    include_radar=False,
                                    include_telemetry=True,
                                    include_components=False,
                                )
                                if ss_res is not None:
                                    ss_snap, ss_ns = ss_res
                                    with self._lock:
                                        self._last_ship_state_snapshot = ss_snap
                                        self._last_ship_state_ns = ss_ns
                                        self._ship_state_read_seq += 1
                                        if getattr(ss_snap, 'status', None) is not None and cur_st is None:
                                            cur_st = ss_snap.status
                                            self._last_native_status = cur_st
                                            self._last_native_status_ns = ss_ns
                                            self._native_status_read_seq += 1
                                    cur_ship = ss_snap
                            except Exception:
                                pass
                    st_flags_req = getattr(cur_st, 'flags', 0) if cur_st is not None else 0
                    in_norm_req = bool(
                        (st_flags_req & (1 << 24))
                        and not (st_flags_req & ((1 << 0) | (1 << 1) | (1 << 4) | (1 << 30)))
                    )
                    now_col_req_ns = time.monotonic_ns()
                    col_stale_req = (
                        cur_col is None
                        or cur_col_ns is None
                        or (now_col_req_ns - cur_col_ns) > 1_000_000_000
                    )
                    if in_norm_req and col_stale_req:
                        col_fn = getattr(reader, 'read_collision_spatial', None)
                        if callable(col_fn):
                            try:
                                col_res = col_fn(self._context)
                                if col_res is not None:
                                    cur_col, cur_col_ns = col_res
                                    with self._lock:
                                        self._last_collision_snapshot = cur_col
                                        self._last_collision_ns = cur_col_ns
                                        self._collision_read_seq += 1
                            except Exception:
                                pass
                    if (
                        cur_col is not None
                        and cur_col_ns is not None
                        and (now_col_req_ns - cur_col_ns) > 5_000_000_000
                    ):
                        cur_col = None
                    try:
                        uni_res = uni_fn(
                            self._context,
                            ship_snapshot=cur_ship,
                            collision_snapshot=cur_col,
                            status_snapshot=cur_st,
                            include_macro=True,
                            include_local=True,
                            force_macro=req_force,
                            macro_interval_s=0.0 if req_force else 2.5,
                        )
                    except TypeError:
                        uni_res = uni_fn(
                            self._context,
                            ship_snapshot=cur_ship,
                            status_snapshot=cur_st,
                            include_macro=True,
                            include_local=True,
                            force_macro=req_force,
                            macro_interval_s=0.0 if req_force else 2.5,
                        )
                    if uni_res is not None:
                        u_snap, u_events, u_ns = uni_res
                        with self._lock:
                            if u_snap is not None:
                                self._last_universe_snapshot = u_snap
                                self._last_universe_ns = u_ns
                                self._universe_read_seq += 1
                            if u_events:
                                self._universe_events.extend(u_events)
                except Exception:
                    pass
            self._universe_done_event.set()
            return True
        if self._ship_state_req_event.is_set():
            self._ship_state_req_event.clear()
            ship_fn = getattr(reader, 'read_ship_state_snapshot', None)
            if callable(ship_fn):
                try:
                    ss_res = ship_fn(
                        self._context,
                        include_status=True,
                        include_collision=False,
                        include_docking=True,
                        include_radar=False,
                        include_telemetry=True,
                        include_components=False,
                    )
                    if ss_res is not None:
                        ss_snap, ss_ns = ss_res
                        with self._lock:
                            self._last_ship_state_snapshot = ss_snap
                            self._last_ship_state_ns = ss_ns
                            self._ship_state_read_seq += 1
                            if getattr(ss_snap, 'status', None) is not None:
                                self._last_native_status = ss_snap.status
                                self._last_native_status_ns = ss_ns
                                self._native_status_read_seq += 1
                            if getattr(ss_snap, 'docking', None) is not None:
                                self._last_docking_snapshot = ss_snap.docking
                                self._last_docking_ns = ss_ns
                                self._docking_read_seq += 1
                except Exception:
                    pass
            self._ship_state_done_event.set()
            return True
        onfoot_req_ev = getattr(self, '_onfoot_req_event', None)
        if onfoot_req_ev is not None and onfoot_req_ev.is_set():
            onfoot_req_ev.clear()
            of_fn = getattr(reader, 'read_humanoid_state', None)
            if callable(of_fn):
                with self._lock:
                    st_hint = self._last_native_status
                    ui_root_cur = self._last_ui_root_snapshot
                    of_cb = self._onfoot_monitor_callback if self._onfoot_monitor_enabled else None
                hhud = getattr(ui_root_cur, 'humanoid_hud', None) if ui_root_cur is not None else None
                hdlg = getattr(ui_root_cur, 'humanoid_dialogue', None) if ui_root_cur is not None else None
                sub_txt = getattr(hdlg, 'subtitle', '') if hdlg is not None else ''
                try:
                    of_res = of_fn(
                        self._context,
                        status_hint=st_hint,
                        humanoid_hud=hhud,
                        dialogue_subtitle=sub_txt,
                        read_markers=(not self.has_active_ui_context()),
                    )
                    if of_res is not None:
                        of_snap, of_ns = of_res
                        with self._lock:
                            self._last_humanoid_snapshot = of_snap
                            self._last_humanoid_ns = of_ns
                            self._onfoot_read_seq += 1
                            need_nav = (self._last_humanoid_navmesh is None)
                        if need_nav and of_snap.on_foot and of_snap.pose is not None:
                            nav_fn = getattr(reader, 'read_humanoid_navmesh', None)
                            if callable(nav_fn):
                                try:
                                    nav_res = nav_fn(self._context, player_pos=of_snap.pose.world_pos)
                                    if nav_res is not None:
                                        with self._lock:
                                            self._last_humanoid_navmesh, self._last_humanoid_navmesh_ns = nav_res
                                except Exception:
                                    pass
                        if callable(of_cb):
                            of_cb(of_snap)
                except Exception:
                    pass
            self._onfoot_done_event.set()
            return True
        if self._ui_root_req_event.is_set():
            self._ui_root_req_event.clear()
            with self._lock:
                req_pp = bool(self._ui_root_req_powerplay)
                self._ui_root_req_powerplay = False
            root_fn = getattr(reader, 'read_ui_root_snapshot', None)
            if callable(root_fn):
                try:
                    try:
                        rres = root_fn(
                            self._context,
                            include_outfitting_items=False,
                            include_powerplay=req_pp,
                        )
                    except TypeError:
                        try:
                            rres = root_fn(self._context, include_powerplay=req_pp)
                        except TypeError:
                            rres = root_fn(self._context)
                    if rres is not None:
                        rsnap, rns = rres
                        with self._lock:
                            self._last_ui_root_snapshot = rsnap
                            self._last_ui_root_ns = rns
                            self._last_ui_root_is_full = True
                            self._ui_root_read_seq += 1
                            if getattr(rsnap, 'outfitting', None) is not None:
                                self._last_outfitting_root = rsnap.outfitting
                                self._last_outfitting_root_ns = rns
                                self._outfitting_root_read_seq += 1
                            if getattr(rsnap, 'status', None) is not None:
                                self._last_native_status = rsnap.status
                                self._last_native_status_ns = rns
                                self._native_status_read_seq += 1
                except Exception:
                    pass
            self._ui_root_done_event.set()
            return True
        if self._hud_req_event.is_set():
            self._hud_req_event.clear()
            with self._lock:
                req_topic = self._hud_req_topic
            hud_fn = getattr(reader, 'read_hud', None)
            if callable(hud_fn):
                try:
                    try:
                        res = hud_fn(self._context, topic=req_topic)
                    except TypeError:
                        res = hud_fn(self._context)
                    if res is not None:
                        hud_snap, completed_ns = res
                        with self._lock:
                            self._hud_cache[req_topic] = (hud_snap, completed_ns)
                            self._last_hud_snapshot = hud_snap
                            self._last_hud_ns = completed_ns
                except Exception:
                    pass
            self._hud_done_event.set()
            return True
        if self._compass_req_event.is_set():
            self._compass_req_event.clear()
            cmp_fn = getattr(reader, 'read_compass', None)
            if callable(cmp_fn):
                try:
                    res = cmp_fn(self._context)
                    if res is not None:
                        cmp_snap, completed_ns = res
                        with self._lock:
                            self._last_compass_snapshot = cmp_snap
                            self._last_compass_ns = completed_ns
                            cb = self._compass_callback
                        if callable(cb):
                            cb(cmp_snap)
                except Exception:
                    pass
            self._compass_done_event.set()
            return True
        if self._sc_reset_pending:
            with self._lock:
                self._sc_reset_pending = False
            reset_sc_fn = getattr(reader, 'reset_ship_computer', None)
            if callable(reset_sc_fn):
                try:
                    reset_sc_fn()
                except Exception:
                    pass
        if self._sc_req_event.is_set():
            self._sc_req_event.clear()
            with self._lock:
                sc_last_idx = self._sc_last_log_index
                sc_req_cb = self._sc_monitor_callback if self._sc_monitor_enabled else None
            sc_fn = getattr(reader, 'read_ship_computer', None)
            if callable(sc_fn):
                try:
                    try:
                        sres = sc_fn(self._context, last_log_index=sc_last_idx)
                    except TypeError:
                        sres = sc_fn(self._context)
                    if sres is not None:
                        sc_snap, completed_ns = sres
                        ship_hub = getattr(reader, '_ship_hub', None)
                        hub_latest = ship_hub.latest_snapshot() if ship_hub is not None else None
                        with self._lock:
                            self._last_sc_snapshot = sc_snap
                            self._last_sc_ns = completed_ns
                            self._sc_read_seq += 1
                            if type(getattr(sc_snap, 'log_last_index', None)) is int:
                                self._sc_last_log_index = sc_snap.log_last_index
                            if hub_latest is not None:
                                self._last_ship_state_snapshot = hub_latest
                        if callable(sc_req_cb):
                            sc_req_cb(sc_snap)
                except Exception:
                    pass
            self._sc_done_event.set()
            return True
        if self._orbital_req_event.is_set():
            self._orbital_req_event.clear()
            with self._lock:
                orb_req_cb = self._orbital_monitor_callback if self._orbital_monitor_enabled else None
            orb_fn = getattr(reader, 'read_orbital', None)
            if callable(orb_fn):
                try:
                    try:
                        ores = orb_fn(self._context, fast_attitude=False)
                    except TypeError:
                        ores = orb_fn(self._context)
                    if ores is not None:
                        orb_snap, completed_ns = ores
                        is_full_req = self._is_full_orbital_snapshot(orb_snap)
                        with self._lock:
                            self._last_orbital_snapshot = orb_snap
                            self._last_orbital_ns = completed_ns
                            if is_full_req:
                                self._last_full_orbital_snapshot = orb_snap
                                self._last_full_orbital_ns = completed_ns
                            self._orbital_read_seq += 1
                        if callable(orb_req_cb):
                            orb_req_cb(orb_snap)
                except Exception:
                    pass
            self._orbital_done_event.set()
            return True
        if self._docking_req_event.is_set():
            self._docking_req_event.clear()
            with self._lock:
                dock_req_cb = self._docking_monitor_callback if self._docking_monitor_enabled else None
            dock_fn = getattr(reader, 'read_docking_pad', None)
            if callable(dock_fn):
                try:
                    try:
                        dres = dock_fn(self._context, read_component_when_inactive=True)
                    except TypeError:
                        dres = dock_fn(self._context)
                    if dres is not None:
                        dock_snap, completed_ns = dres
                        with self._lock:
                            self._last_docking_snapshot = dock_snap
                            self._last_docking_ns = completed_ns
                            self._docking_read_seq += 1
                        if callable(dock_req_cb):
                            dock_req_cb(dock_snap)
                except Exception:
                    pass
            self._docking_done_event.set()
            return True
        if self._combat_req_event.is_set():
            self._combat_req_event.clear()
            cmb_fn = getattr(reader, 'read_combat_hud', None)
            if callable(cmb_fn):
                try:
                    try:
                        cres = cmb_fn(self._context, max_attempts=3)
                    except TypeError:
                        cres = cmb_fn(self._context)
                    if cres is not None:
                        csnap, cns = cres
                        with self._lock:
                            self._last_combat_snapshot = csnap
                            self._last_combat_ns = cns
                            self._combat_read_seq += 1
                except Exception:
                    pass
            self._combat_done_event.set()
            return True
        if self._survival_req_event.is_set():
            self._survival_req_event.clear()
            srv_fn = getattr(reader, 'read_survival_hud', None)
            if callable(srv_fn):
                try:
                    sres = srv_fn(self._context)
                    if sres is not None:
                        ssnap, sns = sres
                        with self._lock:
                            self._last_survival_snapshot = ssnap
                            self._last_survival_ns = sns
                            self._survival_read_seq += 1
                except Exception:
                    pass
            self._survival_done_event.set()
            return True
        galmap_cam_req = getattr(self, '_galmap_cam_req_event', None)
        if galmap_cam_req is not None and galmap_cam_req.is_set():
            galmap_cam_req.clear()
            cam_fn = getattr(reader, 'read_galaxy_map_camera', None)
            if callable(cam_fn):
                try:
                    cres = cam_fn(self._context)
                    if cres is not None:
                        cam_view, cns = cres
                        with self._lock:
                            self._last_galmap_cam = cam_view
                            self._last_galmap_cam_ns = cns
                            self._galmap_cam_read_seq = getattr(self, '_galmap_cam_read_seq', 0) + 1
                except Exception:
                    pass
            galmap_cam_done = getattr(self, '_galmap_cam_done_event', None)
            if galmap_cam_done is not None:
                galmap_cam_done.set()
            return True
        galmap_req = getattr(self, '_galmap_req_event', None)
        if galmap_req is not None and galmap_req.is_set():
            galmap_req.clear()
            with self._lock:
                gm_cb = getattr(self, '_galmap_monitor_callback', None) if getattr(self, '_galmap_monitor_enabled', False) else None
            gm_fn = getattr(reader, 'read_galaxy_map', None)
            if callable(gm_fn):
                try:
                    gres = gm_fn(self._context)
                    if gres is not None:
                        gsnap, gns = gres
                        with self._lock:
                            self._last_galmap_snapshot = gsnap
                            self._last_galmap_ns = gns
                            self._galmap_read_seq = getattr(self, '_galmap_read_seq', 0) + 1
                        if callable(gm_cb):
                            gm_cb(gsnap)
                except Exception:
                    pass
            galmap_done = getattr(self, '_galmap_done_event', None)
            if galmap_done is not None:
                galmap_done.set()
            return True
        if getattr(self, '_galmap_monitor_enabled', False):
            with self._lock:
                gm_enabled = bool(getattr(self, '_galmap_monitor_enabled', False))
                gm_cb = getattr(self, '_galmap_monitor_callback', None)
                gm_iv = float(getattr(self, '_galmap_monitor_interval_s', 0.16))
                gm_gf = getattr(self, '_gui_focus', None)
                gm_paused = bool(getattr(self, '_paused_for_dashboard', False))
                on_map_canvas_now = bool(getattr(self, '_on_map_canvas', False))
                in_map_ui_panel = bool(
                    getattr(self, '_in_text_input', False)
                    or (
                        self._current_snapshot is not None
                        and not on_map_canvas_now
                        and getattr(self._current_snapshot, 'root_class', None) == 'MapUIApp'
                    )
                )
                gm_busy = bool(
                    getattr(self, '_focus_refresh_requested', False)
                    or getattr(self, '_focus_speech_suppressed', False)
                    or (not on_map_canvas_now and self._settle_retries > 0)
                )
                gm_press_seen = getattr(self, '_ui_press_epoch_seen', None)
            if not gm_busy and not on_map_canvas_now and gate is not None and hasattr(gate, 'ui_press_epoch'):
                try:
                    if gate.ui_press_epoch() != gm_press_seen:
                        gm_busy = True
                except Exception:
                    pass
            gm_elapsed = time.monotonic() - getattr(loop_state, 'last_galmap_monitor_poll', 0.0)
            if (
                gm_enabled
                and not gm_paused
                and not in_map_ui_panel
                and fg_ns
                and gm_gf == 6
                and gm_elapsed >= gm_iv
                and not (gm_busy and gm_elapsed < 3.0)
            ):
                gm_fn = getattr(reader, 'read_galaxy_map', None)
                if callable(gm_fn):
                    loop_state.last_galmap_monitor_poll = time.monotonic()

                    def _gm_abort(_gate=gate, _ps=gm_press_seen, _on_canvas=on_map_canvas_now) -> bool:
                        if self._cancel.is_set() or (self._host_stop is not None and self._host_stop.is_set()):
                            return True
                        if getattr(self, '_focus_refresh_requested', False):
                            return True
                        if not _on_canvas and _gate is not None and hasattr(_gate, 'ui_press_epoch'):
                            try:
                                if _gate.ui_press_epoch() != _ps:
                                    return True
                            except Exception:
                                pass
                        return False

                    try:
                        try:
                            gres = gm_fn(self._context, monitor_mode=True, should_abort=_gm_abort)
                        except TypeError:
                            gres = gm_fn(self._context)
                        if gres is not None:
                            gsnap, gns = gres
                            with self._lock:
                                self._last_galmap_snapshot = gsnap
                                self._last_galmap_ns = gns
                                self._galmap_read_seq = getattr(self, '_galmap_read_seq', 0) + 1
                            if callable(gm_cb):
                                gm_cb(gsnap)
                    except Exception:
                        pass
        return False
