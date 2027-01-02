"""UIProvider background cockpit and 3D telemetry monitor polling."""
from __future__ import annotations

import time

from .fss_polling import FSS_GUI_FOCUS


class MonitorPollingMixin:
    def _poll_cockpit_monitors(self, reader, loop_state, cfg: dict, fg_ns: bool) -> bool:
        input_epoch = cfg['input_epoch']
        gui_focus = cfg['gui_focus']
        compass_streaming = cfg['compass_streaming']
        compass_cb = cfg['compass_cb']
        hud_monitor = cfg['hud_monitor']
        hud_monitor_cb = cfg['hud_monitor_cb']
        hud_monitor_iv = cfg['hud_monitor_iv']
        hud_monitor_topic = cfg['hud_monitor_topic']
        sc_monitor = cfg['sc_monitor']
        sc_monitor_cb = cfg['sc_monitor_cb']
        sc_monitor_iv = cfg['sc_monitor_iv']
        sc_last_idx = cfg['sc_last_idx']
        orbital_monitor = cfg['orbital_monitor']
        orbital_monitor_cb = cfg['orbital_monitor_cb']
        orbital_monitor_iv = cfg['orbital_monitor_iv']
        docking_monitor = cfg['docking_monitor']
        docking_monitor_cb = cfg['docking_monitor_cb']
        docking_monitor_iv = cfg['docking_monitor_iv']
        cs_monitor = cfg['cs_monitor']
        cs_monitor_cb = cfg['cs_monitor_cb']
        cs_monitor_iv = cfg['cs_monitor_iv']
        cs_monitor_read_combat = cfg['cs_monitor_read_combat']
        collision_monitor = cfg['collision_monitor']
        collision_monitor_cb = cfg['collision_monitor_cb']
        collision_monitor_iv = cfg['collision_monitor_iv']
        radar_monitor = cfg['radar_monitor']
        radar_monitor_cb = cfg['radar_monitor_cb']
        radar_monitor_iv = cfg['radar_monitor_iv']
        cockpit_monitors_allowed = (gui_focus is None) and (not self.has_active_ui_context())
        heavy_3d_monitors_allowed = cockpit_monitors_allowed and (
            self._cockpit_ui_absent_confirmed or self._last_native_status is not None
        )
        if cockpit_monitors_allowed and fg_ns:
            with self._lock:
                cur_st = self._last_native_status
                cur_ship = self._last_ship_state_snapshot
            if cur_st is not None:
                st_flags = getattr(cur_st, 'flags', 0)
                in_ship = bool(st_flags & (1 << 24))
                docked_or_landed = bool(st_flags & 3)
                supercruise_sc = (
                    bool(st_flags & (1 << 4))
                    and not docked_or_landed
                    and not bool(st_flags & ((1 << 16) | (1 << 30)))
                )
                ship_interval = 5.0 if (cur_ship is not None and docked_or_landed) else 1.0
                if (in_ship or cur_ship is None) and (time.monotonic() - loop_state.last_ship_state_poll) >= ship_interval:
                    ship_fn = getattr(reader, 'read_ship_state_snapshot', None)
                    if callable(ship_fn):
                        try:
                            kw = dict(
                                include_status=False,
                                include_collision=False,
                                include_docking=False,
                                include_radar=False,
                                include_telemetry=True,
                                include_components=False,
                            )
                            try:
                                ss_res = ship_fn(self._context, include_system_bodies=supercruise_sc, **kw)
                            except TypeError:
                                ss_res = ship_fn(self._context, **kw)
                            if ss_res is not None:
                                ss_snap, ss_ns = ss_res
                                with self._lock:
                                    self._last_ship_state_snapshot = ss_snap
                                    self._last_ship_state_ns = ss_ns
                                    self._ship_state_read_seq += 1
                        except Exception:
                            pass
                        finally:
                            loop_state.last_ship_state_poll = time.monotonic()
        if sc_monitor and (cockpit_monitors_allowed or gui_focus == FSS_GUI_FOCUS):
            fg_sc = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            now_s = time.monotonic()
            if fg_sc and (now_s - loop_state.last_sc_monitor_poll) >= sc_monitor_iv:
                sc_fn = getattr(reader, 'read_ship_computer', None)
                if callable(sc_fn):
                    try:
                        try:
                            sres = sc_fn(self._context, last_log_index=sc_last_idx, max_attempts=1)
                        except TypeError:
                            try:
                                sres = sc_fn(self._context, last_log_index=sc_last_idx)
                            except TypeError:
                                sres = sc_fn(self._context)
                        if sres is not None:
                            sc_snap, sns = sres
                            ship_hub = getattr(reader, '_ship_hub', None)
                            hub_latest = ship_hub.latest_snapshot() if ship_hub is not None else None
                            with self._lock:
                                self._last_sc_snapshot = sc_snap
                                self._last_sc_ns = sns
                                if type(getattr(sc_snap, 'log_last_index', None)) is int:
                                    self._sc_last_log_index = sc_snap.log_last_index
                                if hub_latest is not None:
                                    self._last_ship_state_snapshot = hub_latest
                            if callable(sc_monitor_cb):
                                sc_monitor_cb(sc_snap)
                    except Exception:
                        pass
                    finally:
                        loop_state.last_sc_monitor_poll = time.monotonic()
                else:
                    loop_state.last_sc_monitor_poll = now_s
        if hud_monitor and cockpit_monitors_allowed:
            fg_hud = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            now_h = time.monotonic()
            if fg_hud and (now_h - loop_state.last_hud_monitor_poll) >= hud_monitor_iv:
                hud_fn = getattr(reader, 'read_hud', None)
                if callable(hud_fn):
                    try:
                        try:
                            hres = hud_fn(self._context, topic=hud_monitor_topic, max_attempts=1)
                        except TypeError:
                            try:
                                hres = hud_fn(self._context, topic=hud_monitor_topic)
                            except TypeError:
                                hres = hud_fn(self._context)
                        if hres is not None:
                            hsnap, hns = hres
                            with self._lock:
                                self._hud_cache[hud_monitor_topic] = (hsnap, hns)
                                self._last_hud_snapshot = hsnap
                                self._last_hud_ns = hns
                            if callable(hud_monitor_cb):
                                hud_monitor_cb(hsnap)
                    except Exception:
                        pass
                    finally:
                        loop_state.last_hud_monitor_poll = time.monotonic()
                else:
                    loop_state.last_hud_monitor_poll = now_h
        if orbital_monitor and cockpit_monitors_allowed:
            fg_orb = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            now_o = time.monotonic()
            if fg_orb and (now_o - loop_state.last_orbital_monitor_poll) >= orbital_monitor_iv:
                need_full = (loop_state.last_orbital_full_attempt == 0.0) or ((now_o - loop_state.last_orbital_full_attempt) >= 1.5)
                orb_fn = getattr(reader, 'read_orbital', None)
                if callable(orb_fn):
                    try:
                        try:
                            ores = orb_fn(self._context, fast_attitude=(not need_full), max_attempts=1)
                        except TypeError:
                            try:
                                ores = orb_fn(self._context, fast_attitude=(not need_full))
                            except TypeError:
                                ores = orb_fn(self._context)
                        if ores is not None:
                            osnap, ons = ores
                            is_full_snap = need_full and self._is_full_orbital_snapshot(osnap)
                            with self._lock:
                                self._last_orbital_snapshot = osnap
                                self._last_orbital_ns = ons
                                if is_full_snap:
                                    self._last_full_orbital_snapshot = osnap
                                    self._last_full_orbital_ns = ons
                            if callable(orbital_monitor_cb):
                                orbital_monitor_cb(osnap)
                    except Exception:
                        pass
                    finally:
                        done_o = time.monotonic()
                        loop_state.last_orbital_monitor_poll = done_o
                        if need_full:
                            loop_state.last_orbital_full_attempt = done_o
                else:
                    loop_state.last_orbital_monitor_poll = now_o
                    if need_full:
                        loop_state.last_orbital_full_attempt = now_o
        if docking_monitor and cockpit_monitors_allowed:
            fg_dock = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            now_d = time.monotonic()
            if fg_dock and (now_d - loop_state.last_docking_monitor_poll) >= docking_monitor_iv:
                dock_fn = getattr(reader, 'read_docking_pad', None)
                if callable(dock_fn):
                    try:
                        dres = dock_fn(self._context)
                        if dres is not None:
                            dsnap, dns = dres
                            with self._lock:
                                self._last_docking_snapshot = dsnap
                                self._last_docking_ns = dns
                                self._docking_read_seq += 1
                            if callable(docking_monitor_cb):
                                docking_monitor_cb(dsnap)
                    except Exception:
                        pass
                    finally:
                        loop_state.last_docking_monitor_poll = time.monotonic()
                else:
                    loop_state.last_docking_monitor_poll = now_d
        if collision_monitor and heavy_3d_monitors_allowed:
            fg_col = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            now_col = time.monotonic()
            if fg_col and (now_col - loop_state.last_collision_monitor_poll) >= collision_monitor_iv:
                col_fn = getattr(reader, 'read_collision_spatial', None)
                if callable(col_fn):
                    try:
                        col_res = col_fn(self._context)
                        if col_res is not None:
                            col_snap, col_ns = col_res
                            with self._lock:
                                self._last_collision_snapshot = col_snap
                                self._last_collision_ns = col_ns
                                self._collision_read_seq += 1
                            if callable(collision_monitor_cb):
                                collision_monitor_cb(col_snap)
                    except Exception:
                        pass
                    finally:
                        loop_state.last_collision_monitor_poll = time.monotonic()
                else:
                    loop_state.last_collision_monitor_poll = now_col
        if radar_monitor and heavy_3d_monitors_allowed:
            fg_rad = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            now_rad = time.monotonic()
            if fg_rad and (now_rad - loop_state.last_radar_monitor_poll) >= radar_monitor_iv:
                rad_fn = getattr(reader, 'read_radar_snapshot', None)
                if callable(rad_fn):
                    with self._lock:
                        cur_st_rad = self._last_native_status
                    st_flags_rad = getattr(cur_st_rad, 'flags', 0) if cur_st_rad is not None else 0
                    supercruise_sc = (
                        bool(st_flags_rad & (1 << 4))
                        and not bool(st_flags_rad & 3)
                        and not bool(st_flags_rad & ((1 << 16) | (1 << 30)))
                    )
                    try:
                        if supercruise_sc:
                            try:
                                rad_res = rad_fn(self._context, include_system_bodies=True)
                            except TypeError:
                                rad_res = rad_fn(self._context)
                        else:
                            rad_res = rad_fn(self._context)
                        if rad_res is not None:
                            rad_snap, rad_ns = rad_res
                            ship_hub = getattr(reader, '_ship_hub', None)
                            hub_latest = ship_hub.latest_snapshot() if (supercruise_sc and ship_hub is not None) else None
                            with self._lock:
                                self._last_radar_snapshot = rad_snap
                                self._last_radar_ns = rad_ns
                                self._radar_read_seq += 1
                                if hub_latest is not None:
                                    self._last_ship_state_snapshot = hub_latest
                            if callable(radar_monitor_cb):
                                radar_monitor_cb(rad_snap)
                    except Exception:
                        pass
                    finally:
                        loop_state.last_radar_monitor_poll = time.monotonic()
                else:
                    loop_state.last_radar_monitor_poll = now_rad
        if cs_monitor and cockpit_monitors_allowed:
            fg_cs = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            now_cs = time.monotonic()
            if fg_cs and (now_cs - loop_state.last_cs_monitor_poll) >= cs_monitor_iv:
                csnap = None
                ssnap = None
                try:
                    if cs_monitor_read_combat:
                        cmb_fn = getattr(reader, 'read_combat_hud', None)
                        if callable(cmb_fn):
                            try:
                                try:
                                    cres = cmb_fn(self._context, max_attempts=1)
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
                    if (csnap is not None or ssnap is not None) and callable(cs_monitor_cb):
                        try:
                            cs_monitor_cb(csnap, ssnap)
                        except Exception:
                            pass
                finally:
                    loop_state.last_cs_monitor_poll = time.monotonic()
        if compass_streaming and cockpit_monitors_allowed:
            # Flight steering keys (I/K/A/D) are held continuously while aiming;
            # stream compass whenever the owned game window is foreground without
            # waiting for all held keys to be released.
            fg_ok = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            if not fg_ok:
                self._wait_foreground(0.15)
                self._backoff_if_gate_terminal(0.05)
                return True
            cmp_fn = getattr(reader, 'read_compass', None)
            if callable(cmp_fn):
                try:
                    res = cmp_fn(self._context)
                    if res is not None:
                        cmp_snap, completed_ns = res
                        with self._lock:
                            self._last_compass_snapshot = cmp_snap
                            self._last_compass_ns = completed_ns
                        if callable(compass_cb):
                            compass_cb(cmp_snap)
                except Exception:
                    pass
            can_focus = (
                True
                if self._input_gate is None
                else self._input_gate.can_observe()
            )
            now_m = time.monotonic()
            if (not can_focus
                    or (input_epoch == loop_state.last_focus_epoch
                        and (now_m - loop_state.last_focus_poll) < self.IDLE_POLL_SECONDS)):
                # Wait smoothly without waking on every Windows key-repeat event.
                if not self._wake.wait(self.COMPASS_POLL_SECONDS):
                    pass
                return True
            loop_state.last_focus_poll = now_m
            loop_state.last_focus_epoch = input_epoch
        elif (((orbital_monitor or docking_monitor) and cockpit_monitors_allowed)
              or ((collision_monitor or radar_monitor) and heavy_3d_monitors_allowed)):
            fg_orb_wait = (
                True
                if self._input_gate is None
                else self._input_gate.is_foreground_active()
            )
            if not fg_orb_wait:
                self._wait_foreground(0.15)
                self._backoff_if_gate_terminal(0.05)
                return True
            can_focus = (
                True
                if self._input_gate is None
                else self._input_gate.can_observe()
            )
            now_m = time.monotonic()
            if (not can_focus
                    or (input_epoch == loop_state.last_focus_epoch
                        and (now_m - loop_state.last_focus_poll) < self.IDLE_POLL_SECONDS)):
                waits: list[float] = []
                if orbital_monitor and cockpit_monitors_allowed:
                    waits.append(orbital_monitor_iv - (now_m - loop_state.last_orbital_monitor_poll))
                if docking_monitor and cockpit_monitors_allowed:
                    waits.append(docking_monitor_iv - (now_m - loop_state.last_docking_monitor_poll))
                if collision_monitor and heavy_3d_monitors_allowed:
                    waits.append(collision_monitor_iv - (now_m - loop_state.last_collision_monitor_poll))
                if radar_monitor and heavy_3d_monitors_allowed:
                    waits.append(radar_monitor_iv - (now_m - loop_state.last_radar_monitor_poll))
                if self._last_native_status is not None and fg_orb_wait:
                    waits.append(0.03 - (now_m - loop_state.last_native_status_poll))
                if can_focus:
                    waits.append(self.IDLE_POLL_SECONDS - (now_m - loop_state.last_focus_poll))
                wait_s = max(0.005, min(waits) if waits else 0.14)
                if can_focus:
                    self._wait_slice(input_epoch, wait_s)
                else:
                    self._wait_unobservable(wait_s)
                    self._backoff_if_gate_terminal(0.05)
                return True
            loop_state.last_focus_poll = now_m
            loop_state.last_focus_epoch = input_epoch
        return False
