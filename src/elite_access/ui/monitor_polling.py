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
        onfoot_monitor = cfg.get('onfoot_monitor', False) is True
        onfoot_monitor_cb = cfg.get('onfoot_monitor_cb')
        raw_of_iv = cfg.get('onfoot_monitor_iv', 0.24)
        onfoot_monitor_iv = (
            float(raw_of_iv)
            if isinstance(raw_of_iv, (int, float)) and not isinstance(raw_of_iv, bool)
            else 0.24
        )
        cockpit_monitors_allowed = (gui_focus is None) and (not self.has_active_ui_context())
        heavy_3d_monitors_allowed = cockpit_monitors_allowed and (
            self._cockpit_ui_absent_confirmed or self._last_native_status is not None
        )
        if onfoot_monitor and fg_ns:
            now_of = time.monotonic()
            eff_iv = onfoot_monitor_iv if cockpit_monitors_allowed else max(0.65, onfoot_monitor_iv * 2.5)
            if (now_of - loop_state.last_onfoot_monitor_poll) >= eff_iv:
                loop_state.last_onfoot_monitor_poll = now_of
                of_fn = getattr(reader, 'read_humanoid_state', None)
                if callable(of_fn):
                    with self._lock:
                        st_hint = self._last_native_status
                        ui_root_cur = self._last_ui_root_snapshot
                        prev_of = self._last_humanoid_snapshot
                        disc_iv = float(getattr(self, '_onfoot_discovery_interval_s', 0.20) or 0.20)
                        markers_iv = float(getattr(self, '_onfoot_markers_interval_s', 0.06) or 0.06)
                        tracked_ent = int(getattr(self, '_onfoot_tracked_entity_addr', 0) or 0)
                        turning_fast = bool(getattr(self, '_onfoot_turning_fast', False))
                        turning_since = float(getattr(self, '_onfoot_turning_fast_since', 0.0) or 0.0)
                        elevator_active = bool(getattr(self, '_onfoot_elevator_active', False))
                    hhud = getattr(ui_root_cur, 'humanoid_hud', None) if ui_root_cur is not None else None
                    hdlg = getattr(ui_root_cur, 'humanoid_dialogue', None) if ui_root_cur is not None else None
                    sub_txt = getattr(hdlg, 'subtitle', '') if hdlg is not None else ''
                    last_disc = float(getattr(self, '_onfoot_discovery_mono', 0.0) or 0.0)
                    last_markers = float(getattr(self, '_onfoot_markers_mono', 0.0) or 0.0)
                    defer_heavy = bool(
                        turning_fast
                        and turning_since > 0.0
                        and (now_of - turning_since) < 0.45
                        and prev_of is not None
                        and getattr(prev_of, 'on_foot', False)
                        and last_disc > 0.0
                    )
                    do_markers = bool(
                        not defer_heavy
                        and cockpit_monitors_allowed
                        and (last_markers == 0.0 or (now_of - last_markers) >= markers_iv)
                    )
                    do_fast_pose = bool(
                        defer_heavy
                        or (
                            prev_of is not None
                            and getattr(prev_of, 'on_foot', False)
                            and last_disc > 0.0
                            and (now_of - last_disc) < disc_iv
                        )
                    )
                    try:
                        try:
                            of_res = of_fn(
                                self._context,
                                status_hint=st_hint,
                                humanoid_hud=hhud,
                                dialogue_subtitle=sub_txt,
                                read_markers=do_markers,
                                fast_pose_only=do_fast_pose,
                                tracked_entity_addr=tracked_ent,
                            )
                        except TypeError:
                            of_res = of_fn(
                                self._context,
                                status_hint=st_hint,
                                humanoid_hud=hhud,
                                dialogue_subtitle=sub_txt,
                                read_markers=do_markers,
                            )
                        if do_markers:
                            self._onfoot_markers_mono = now_of
                        if of_res is not None:
                            if not do_fast_pose:
                                self._onfoot_discovery_mono = now_of
                            of_snap, of_ns = of_res
                            with self._lock:
                                self._last_humanoid_snapshot = of_snap
                                self._last_humanoid_ns = of_ns
                                self._onfoot_read_seq += 1
                            # Refresh/reuse cached Detour v7 NavMesh on zone entry or every 4s (0ms warm cache hit)
                            if of_snap.on_foot and of_snap.pose is not None:
                                need_nav = (
                                    loop_state.last_onfoot_navmesh_zone != of_snap.zone
                                    or loop_state.last_onfoot_navmesh_poll == 0.0
                                    or (now_of - loop_state.last_onfoot_navmesh_poll) >= 4.0
                                )
                                if need_nav:
                                    loop_state.last_onfoot_navmesh_poll = now_of
                                    loop_state.last_onfoot_navmesh_zone = of_snap.zone
                                    nav_fn = getattr(reader, 'read_humanoid_navmesh', None)
                                    if callable(nav_fn):
                                        try:
                                            nav_res = nav_fn(self._context, player_pos=of_snap.pose.world_pos)
                                            with self._lock:
                                                if nav_res is not None:
                                                    self._last_humanoid_navmesh, self._last_humanoid_navmesh_ns = nav_res
                                                else:
                                                    self._last_humanoid_navmesh = None
                                                    self._last_humanoid_navmesh_ns = None
                                        except Exception:
                                            pass
                                # When no NavMesh covers the player (e.g., Hangar), build/reuse fPhysics 2.5D grid once
                                with self._lock:
                                    cur_nav = self._last_humanoid_navmesh
                                    cur_phys = self._last_humanoid_physics_grid
                                nav_covers = bool(
                                    cur_nav is not None
                                    and getattr(cur_nav, 'polys', None)
                                    and cur_nav.contains_world_point(of_snap.pose.world_pos, margin_m=8.0)
                                )
                                if nav_covers:
                                    has_pending_fn = getattr(reader, 'has_pending_humanoid_physics_grid', None)
                                    had_pending = bool(callable(has_pending_fn) and has_pending_fn())
                                    if cur_phys is not None or had_pending:
                                        with self._lock:
                                            self._last_humanoid_physics_grid = None
                                            self._last_humanoid_physics_grid_ns = None
                                        inv_fn = getattr(reader, 'invalidate_humanoid_physics_grid', None)
                                        if callable(inv_fn):
                                            try:
                                                inv_fn()
                                            except Exception:
                                                pass
                                    loop_state.last_onfoot_physics_fail_mono = 0.0
                                    loop_state.last_onfoot_physics_fail_pos = None
                                    loop_state.last_onfoot_physics_was_pending = False
                                elif of_snap.zone == 'concourse':
                                    # Concourse always uses Detour NavMesh; skip wasteful PhysicsNavGrid builds
                                    # during initial NavMesh hydration or pre-Flags2 teleport lag.
                                    has_pending_fn = getattr(reader, 'has_pending_humanoid_physics_grid', None)
                                    had_pending = bool(callable(has_pending_fn) and has_pending_fn())
                                    if cur_phys is not None or had_pending:
                                        with self._lock:
                                            self._last_humanoid_physics_grid = None
                                            self._last_humanoid_physics_grid_ns = None
                                        inv_fn = getattr(reader, 'invalidate_humanoid_physics_grid', None)
                                        if callable(inv_fn):
                                            try:
                                                inv_fn()
                                            except Exception:
                                                pass
                                    loop_state.last_onfoot_physics_fail_mono = 0.0
                                    loop_state.last_onfoot_physics_fail_pos = None
                                    loop_state.last_onfoot_physics_was_pending = False
                                else:
                                    need_phys = (
                                        loop_state.last_onfoot_physics_zone != of_snap.zone
                                        or cur_phys is None
                                        or not cur_phys.contains_world_point(of_snap.pose.world_pos, margin_m=3.0)
                                        or (now_of - loop_state.last_onfoot_physics_poll) >= 12.0
                                    )
                                    phys_pending = bool(
                                        cur_phys is None
                                        and callable(getattr(reader, 'has_pending_humanoid_physics_grid', None))
                                        and reader.has_pending_humanoid_physics_grid()
                                    )
                                    defer_new_phys = bool(
                                        (not phys_pending)
                                        and (turning_fast or (elevator_active and of_snap.zone == 'hangar'))
                                    )
                                    fail_pos = getattr(loop_state, 'last_onfoot_physics_fail_pos', None)
                                    fail_mono = float(getattr(loop_state, 'last_onfoot_physics_fail_mono', 0.0) or 0.0)
                                    p_cur = of_snap.pose.world_pos
                                    if fail_pos is None or loop_state.last_onfoot_physics_zone != of_snap.zone:
                                        moved_since_fail = True
                                    else:
                                        fdx = p_cur[0] - fail_pos[0]
                                        fdy = p_cur[1] - fail_pos[1]
                                        fdz = p_cur[2] - fail_pos[2]
                                        moved_since_fail = (fdx * fdx + fdy * fdy + fdz * fdz) >= 1.0
                                    fail_backoff = bool(
                                        cur_phys is None
                                        and not phys_pending
                                        and fail_mono > 0.0
                                        and not moved_since_fail
                                        and (now_of - fail_mono) < 6.0
                                    )
                                    phys_retry_s = 0.25 if phys_pending else 2.5
                                    if (
                                        need_phys
                                        and not defer_new_phys
                                        and not fail_backoff
                                        and (
                                            loop_state.last_onfoot_physics_zone != of_snap.zone
                                            or (now_of - loop_state.last_onfoot_physics_poll) >= phys_retry_s
                                        )
                                    ):
                                        phys_fn = getattr(reader, 'read_humanoid_physics_grid', None)
                                        if callable(phys_fn):
                                            try:
                                                anchors = tuple(
                                                    t.world_pos for t in of_snap.targets if t.world_pos is not None
                                                )
                                                pres = phys_fn(
                                                    self._context,
                                                    origin_world=of_snap.pose.world_pos,
                                                    right_world=of_snap.pose.right,
                                                    up_world=of_snap.pose.up,
                                                    forward_world=of_snap.pose.forward,
                                                    zone=of_snap.zone,
                                                    anchor_points_world=anchors,
                                                )
                                                t_phys1 = time.monotonic()
                                                loop_state.last_onfoot_physics_poll = t_phys1
                                                loop_state.last_onfoot_physics_zone = of_snap.zone
                                                still_pending = bool(
                                                    callable(getattr(reader, 'has_pending_humanoid_physics_grid', None))
                                                    and reader.has_pending_humanoid_physics_grid()
                                                )
                                                with self._lock:
                                                    if pres is not None:
                                                        self._last_humanoid_physics_grid, self._last_humanoid_physics_grid_ns = pres
                                                    else:
                                                        self._last_humanoid_physics_grid = None
                                                        self._last_humanoid_physics_grid_ns = None
                                                if pres is not None:
                                                    loop_state.last_onfoot_physics_fail_mono = 0.0
                                                    loop_state.last_onfoot_physics_fail_pos = None
                                                    loop_state.last_onfoot_physics_was_pending = False
                                                elif not still_pending:
                                                    loop_state.last_onfoot_physics_fail_mono = t_phys1
                                                    loop_state.last_onfoot_physics_fail_pos = of_snap.pose.world_pos
                                                    loop_state.last_onfoot_physics_was_pending = False
                                                else:
                                                    loop_state.last_onfoot_physics_was_pending = True
                                            except Exception:
                                                t_phys1 = time.monotonic()
                                                loop_state.last_onfoot_physics_poll = t_phys1
                                                loop_state.last_onfoot_physics_zone = of_snap.zone
                                                loop_state.last_onfoot_physics_fail_mono = t_phys1
                                                loop_state.last_onfoot_physics_fail_pos = of_snap.pose.world_pos
                                                loop_state.last_onfoot_physics_was_pending = False
                            elif not of_snap.on_foot:
                                # Boarding/switching ships: drop cached Hangar physics grid so next disembark rebuilds fresh
                                with self._lock:
                                    had_phys = self._last_humanoid_physics_grid is not None
                                    self._last_humanoid_physics_grid = None
                                    self._last_humanoid_physics_grid_ns = None
                                has_pending_fn = getattr(reader, 'has_pending_humanoid_physics_grid', None)
                                had_pending = bool(callable(has_pending_fn) and has_pending_fn())
                                loop_state.last_onfoot_physics_zone = None
                                loop_state.last_onfoot_physics_fail_mono = 0.0
                                loop_state.last_onfoot_physics_fail_pos = None
                                loop_state.last_onfoot_physics_was_pending = False
                                if had_phys or had_pending:
                                    inv_fn = getattr(reader, 'invalidate_humanoid_physics_grid', None)
                                    if callable(inv_fn):
                                        try:
                                            inv_fn()
                                        except Exception:
                                            pass
                            if callable(onfoot_monitor_cb):
                                onfoot_monitor_cb(of_snap)
                    except Exception:
                        pass
        on_foot_now = bool(
            self._last_native_status is not None
            and (int(getattr(self._last_native_status, 'flags2', 0) or 0) & 1)
        )
        if cockpit_monitors_allowed and fg_ns and not onfoot_monitor and not on_foot_now:
            with self._lock:
                cur_st = self._last_native_status
                cur_ship = self._last_ship_state_snapshot
            if cur_st is not None:
                st_flags = getattr(cur_st, 'flags', 0)
                in_ship = bool(st_flags & (1 << 24))
                docked_or_landed = bool(st_flags & 3)
                ship_interval = 5.0 if (cur_ship is not None and docked_or_landed) else 1.0
                if (in_ship or cur_ship is None) and (time.monotonic() - loop_state.last_ship_state_poll) >= ship_interval:
                    ship_fn = getattr(reader, 'read_ship_state_snapshot', None)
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
                    try:
                        rad_res = rad_fn(self._context)
                        if rad_res is not None:
                            rad_snap, rad_ns = rad_res
                            with self._lock:
                                self._last_radar_snapshot = rad_snap
                                self._last_radar_ns = rad_ns
                                self._radar_read_seq += 1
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
        elif (((orbital_monitor or docking_monitor or onfoot_monitor) and cockpit_monitors_allowed)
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
            onfoot_ui_hold = bool(
                onfoot_monitor
                and cockpit_monitors_allowed
                and gui_focus is None
                and self._input_gate is not None
                and hasattr(self._input_gate, 'can_observe_ui')
            )
            focus_epoch = None
            if onfoot_ui_hold:
                can_focus = self._input_gate.can_observe_ui()
                focus_epoch = self._input_gate.ui_press_epoch()
                same_focus_epoch = (focus_epoch == loop_state.last_focus_press_epoch)
                focus_poll_iv = self.IDLE_POLL_SECONDS
                hold_iv = min(self.IDLE_POLL_SECONDS, float(getattr(self, 'ONFOOT_HOLD_UI_POLL_SECONDS', 0.06)))
                steer_fn = getattr(self._input_gate, 'onfoot_steer_input_state', None)
                if callable(steer_fn):
                    other_held, last_other_ns = steer_fn()
                    if other_held or (last_other_ns > 0 and 0 <= self._input_gate.clock_ns() - last_other_ns <= 450_000_000):
                        focus_poll_iv = hold_iv
                elif bool(self._input_gate.status().get('keys_held')):
                    focus_poll_iv = hold_iv
            else:
                can_focus = (
                    True
                    if self._input_gate is None
                    else self._input_gate.can_observe()
                )
                same_focus_epoch = (input_epoch == loop_state.last_focus_epoch)
                focus_poll_iv = self.IDLE_POLL_SECONDS
            now_m = time.monotonic()
            if (not can_focus
                    or (same_focus_epoch
                        and (now_m - loop_state.last_focus_poll) < focus_poll_iv)):
                waits: list[float] = []
                if orbital_monitor and cockpit_monitors_allowed:
                    waits.append(orbital_monitor_iv - (now_m - loop_state.last_orbital_monitor_poll))
                if docking_monitor and cockpit_monitors_allowed:
                    waits.append(docking_monitor_iv - (now_m - loop_state.last_docking_monitor_poll))
                if onfoot_monitor and cockpit_monitors_allowed:
                    waits.append(onfoot_monitor_iv - (now_m - loop_state.last_onfoot_monitor_poll))
                if collision_monitor and heavy_3d_monitors_allowed:
                    waits.append(collision_monitor_iv - (now_m - loop_state.last_collision_monitor_poll))
                if radar_monitor and heavy_3d_monitors_allowed:
                    waits.append(radar_monitor_iv - (now_m - loop_state.last_radar_monitor_poll))
                if self._last_native_status is not None and fg_orb_wait:
                    waits.append(0.03 - (now_m - loop_state.last_native_status_poll))
                if can_focus:
                    waits.append(focus_poll_iv - (now_m - loop_state.last_focus_poll))
                wait_s = max(0.005, min(waits) if waits else 0.14)
                if can_focus:
                    if onfoot_ui_hold:
                        self._wait_slice(input_epoch, wait_s, ui_press_epoch=focus_epoch)
                    else:
                        self._wait_slice(input_epoch, wait_s)
                else:
                    self._wait_unobservable(wait_s)
                    self._backoff_if_gate_terminal(0.05)
                return True
            loop_state.last_focus_poll = now_m
            if onfoot_ui_hold:
                loop_state.last_focus_press_epoch = focus_epoch
            else:
                loop_state.last_focus_epoch = input_epoch
        return False
