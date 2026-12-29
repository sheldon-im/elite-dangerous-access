"""ProductWorker mixin for Galaxy Map 3D keyboard navigation and reticle snap assist."""
from __future__ import annotations

import json
import math
from pathlib import Path
import queue
import time

from ..galaxy_map_focus import (
    GalaxyMapFocusController,
    extract_boundary_from_snapshot,
    format_map_edge_cue,
    format_zone_switch_result,
    resolve_map_ui_nav_bindings,
    should_reenter_map_subpanel_on_down,
)
from ..galaxy_map_review import register_galaxy_map_review_surfaces
from ..galaxy_map_snap import GalaxyMapSnapAssist, format_snap_result
from ..ui import UIProvider


def _galaxy_map_has_unsnapped_target(gal_nav) -> bool:
    if gal_nav is None:
        return False
    fn = getattr(gal_nav, 'has_unsnapped_target', None)
    if callable(fn):
        return bool(fn())
    cur = getattr(gal_nav, 'current_star', None)
    return bool(callable(cur) and cur() is not None)


class GalaxyMapRuntimeMixin:
    """Cohesive runtime hooks for GalaxyMapNavigator and GalaxyMapSnapAssist."""

    def _bootstrap_galaxy_anchor_from_latest_journal(self, jdir: Path) -> None:
        """Recover the current StarSystem StarPos from latest Journal.*.log for mid-game launches."""
        try:
            jpath = Path(jdir)
            if not jpath.is_dir():
                return
            logs = sorted(
                (p for p in jpath.glob('Journal.*.log') if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not logs:
                return
            anchor: tuple[str, tuple[float, float, float]] | None = None
            with logs[0].open('r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    if '"Location"' not in line and '"FSDJump"' not in line and '"CarrierJump"' not in line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(ev, dict) or ev.get('event') not in ('Location', 'FSDJump', 'CarrierJump'):
                        continue
                    sys_nm = ev.get('StarSystem')
                    pos_raw = ev.get('StarPos')
                    if isinstance(sys_nm, str) and sys_nm.strip() and isinstance(pos_raw, (list, tuple)) and len(pos_raw) == 3:
                        try:
                            coords = (float(pos_raw[0]), float(pos_raw[1]), float(pos_raw[2]))
                        except (TypeError, ValueError):
                            continue
                        if all(math.isfinite(c) for c in coords):
                            anchor = (sys_nm.strip(), coords)
            if anchor is not None:
                self._journal_bootstrapped_anchor = anchor
        except Exception:
            pass

    def _sync_galaxy_map_anchor(self, gal_nav) -> None:
        """Keep GalaxyMapNavigator anchored to verified current StarSystem coordinates."""
        if gal_nav is None:
            return
        anchor_pos = self._read_valid_state('location.star_pos')
        anchor_sys = self._read_valid_state('location.system')
        if anchor_pos is None:
            boot = getattr(self, '_journal_bootstrapped_anchor', None)
            if (
                isinstance(boot, tuple)
                and len(boot) == 2
                and isinstance(anchor_sys, str)
                and anchor_sys.strip()
                and boot[0].casefold() == anchor_sys.strip().casefold()
            ):
                anchor_pos = boot[1]
        if anchor_pos is None:
            eddn = getattr(self, 'eddn_contributor', None)
            eddn_pos = getattr(eddn, '_star_pos', None) if eddn is not None else None
            eddn_sys = getattr(eddn, '_star_system', None) if eddn is not None else None
            if (
                isinstance(eddn_pos, (list, tuple))
                and len(eddn_pos) == 3
                and (
                    not isinstance(anchor_sys, str)
                    or not anchor_sys.strip()
                    or (isinstance(eddn_sys, str) and eddn_sys.strip().casefold() == anchor_sys.strip().casefold())
                )
            ):
                try:
                    anchor_pos = (float(eddn_pos[0]), float(eddn_pos[1]), float(eddn_pos[2]))
                except (TypeError, ValueError):
                    anchor_pos = None
        if anchor_pos is not None or anchor_sys:
            gal_nav.set_anchor(star_pos=anchor_pos, star_system=anchor_sys)

    def _resolve_galaxy_map_gate_flags(
        self,
        *,
        in_game: bool,
        gui_focus: int | None,
        ui_text_input: bool,
    ) -> tuple[bool, bool]:
        """Return ``(galaxy_map_active, galaxy_map_select_active)`` for DashboardKeyGate."""
        provider = getattr(self, 'provider', None)
        on_map_canvas = bool(
            provider is not None
            and callable(getattr(provider, 'on_map_canvas', None))
            and provider.on_map_canvas()
        )
        gal_nav_ctx = getattr(self, 'galaxy_map_navigator', None)
        has_map_star = _galaxy_map_has_unsnapped_target(gal_nav_ctx)
        gm_active = bool(in_game and gui_focus == 6 and not ui_text_input)
        gm_select_active = bool(gm_active and on_map_canvas and has_map_star)
        return gm_active, gm_select_active

    def _sync_galaxy_map_monitor(
        self,
        *,
        in_game_now: bool,
        is_fg: bool,
        dash_open: bool,
        gui_focus: int | None,
    ) -> None:
        """Start/stop periodic Galaxy Map polling and sync anchor/state with DashboardTacticalSync."""
        gal_nav = getattr(self, 'galaxy_map_navigator', None)
        want_galmap_monitor = bool(
            in_game_now
            and is_fg
            and not dash_open
            and gui_focus == 6
            and isinstance(self.provider, UIProvider)
            and gal_nav is not None
        )
        gal_mon_active = bool(getattr(self, '_galaxy_map_monitor_active', False))
        if gal_nav is not None:
            gal_nav.set_map_active(want_galmap_monitor)
            self._sync_galaxy_map_anchor(gal_nav)
        if isinstance(self.provider, UIProvider) and want_galmap_monitor != gal_mon_active:
            self._galaxy_map_monitor_active = want_galmap_monitor
            self.provider.set_galaxy_map_monitoring(
                want_galmap_monitor,
                callback=(self._on_galaxy_map_sample if want_galmap_monitor else None),
                interval_s=float(getattr(self, '_galaxy_map_monitor_interval_s', 0.16)),
            )
            if not want_galmap_monitor:
                gal_q = getattr(self, '_galaxy_map_samples', None)
                if gal_q is not None:
                    self._drain_queue(gal_q)
                self._cancel_galaxy_map_snap(silent=True)
        if not want_galmap_monitor:
            gal_snap_obj = getattr(self, 'galaxy_map_snap', None)
            if gal_snap_obj is not None and getattr(gal_snap_obj, 'active', False):
                gal_snap_obj.cancel(silent=True)
        if gal_nav is not None:
            self.state['galaxy_map'] = gal_nav.status()
        if want_galmap_monitor or (in_game_now and is_fg and not dash_open and gui_focus in (6, 7, 8)):
            self._ensure_galaxy_map_review_registered()
        self._sync_map_focus_guard(
            in_game_now=in_game_now,
            is_fg=is_fg,
            dash_open=dash_open,
            gui_focus=gui_focus,
        )

    def _sync_map_focus_guard_fast(
        self,
        *,
        in_game_now: bool,
        is_fg: bool,
        dash_open: bool,
    ) -> None:
        """Refresh MapUIApp edge/Tab guard on ``_sync_dashboard_context`` cache hits without catalog reads."""
        gui_focus = getattr(self, '_last_synced_gui_focus', None)
        if gui_focus not in (6, 7, 8) and not getattr(self, '_last_map_focus_guard_on', False):
            return
        self._sync_map_focus_guard(
            in_game_now=in_game_now,
            is_fg=is_fg,
            dash_open=dash_open,
            gui_focus=gui_focus,
        )

    def _sync_map_focus_guard(
        self,
        *,
        in_game_now: bool,
        is_fg: bool,
        dash_open: bool,
        gui_focus: int | None,
    ) -> None:
        """Configure MapUIApp edge boundary guard and Tab/Shift+Tab zone switching."""
        gate = getattr(self, 'dashboard_gate', None)
        cfg_fn = getattr(gate, 'configure_map_focus_guard', None) if gate is not None else None
        if not callable(cfg_fn):
            return
        provider = getattr(self, 'provider', None)
        snap = None
        if provider is not None and callable(getattr(provider, 'current_focus_snapshot', None)):
            try:
                pair = provider.current_focus_snapshot()
                snap = pair[0] if isinstance(pair, tuple) and len(pair) == 2 else pair
            except Exception:
                snap = None
        meta = getattr(snap, 'map_focus_meta', None) if snap is not None else None
        is_editing = bool(getattr(snap, 'is_editing', False)) if snap is not None else False
        zone = meta.get('zone') if isinstance(meta, dict) else None
        snap_running = bool(
            getattr(getattr(self, 'galaxy_map_snap', None), 'active', False)
        )
        focus_running = bool(
            getattr(getattr(self, 'galaxy_map_focus', None), 'active', False)
        )
        on_map = bool(in_game_now and is_fg and not dash_open and gui_focus in (6, 7, 8))
        set_snap = getattr(gate, 'set_galaxy_map_snap_state', None)
        if on_map:
            self._ensure_galaxy_map_review_registered()
        if not on_map:
            self._cancel_map_focus_switch(silent=True)
            if callable(set_snap):
                set_snap(map_canvas_active=True, map_ui_active=False)
            if getattr(self, '_last_map_focus_guard_on', False):
                self._last_map_focus_guard_on = False
                self._last_map_focus_guard_sig = None
                self._last_map_focus_guard_sync_mono = 0.0
                cfg_fn(active=False, tab_enabled=False)
            return

        if zone == 'popup' or is_editing:
            self._cancel_map_focus_switch(silent=True)
            if callable(set_snap):
                set_snap(map_canvas_active=False, map_ui_active=(not is_editing))
            if getattr(self, '_last_map_focus_guard_on', False):
                self._last_map_focus_guard_on = False
                self._last_map_focus_guard_sig = None
                self._last_map_focus_guard_sync_mono = 0.0
                cfg_fn(active=False, tab_enabled=False)
            return
        if not isinstance(meta, dict):
            if focus_running:
                return
            if callable(set_snap):
                on_canvas_fb = bool(
                    gui_focus == 6
                    and not is_editing
                    and provider is not None
                    and callable(getattr(provider, 'on_map_canvas', None))
                    and provider.on_map_canvas()
                )
                set_snap(map_canvas_active=on_canvas_fb, map_ui_active=(not is_editing))
            if getattr(self, '_last_map_focus_guard_on', False):
                self._last_map_focus_guard_on = False
                self._last_map_focus_guard_sig = None
                self._last_map_focus_guard_sync_mono = 0.0
                cfg_fn(active=False, tab_enabled=False)
            return

        if callable(set_snap):
            set_snap(map_canvas_active=(gui_focus == 6 and zone == 'map_canvas'), map_ui_active=True)

        nav = resolve_map_ui_nav_bindings(getattr(self, 'bindings', None))
        block_up, block_down, block_right = extract_boundary_from_snapshot(snap)
        reenter_down = should_reenter_map_subpanel_on_down(snap)
        guard_active = bool(
            zone not in ('map_canvas', 'popup', None)
            and not getattr(snap, 'is_wait_state', False)
            and not snap_running
            and not focus_running
        )
        tab_enabled = bool(not is_editing and zone != 'popup')
        now_mono = time.monotonic()
        last_sig = getattr(self, '_last_map_focus_guard_sig', None)
        cur_sig = (
            guard_active,
            tab_enabled,
            block_up,
            block_down,
            block_right,
            reenter_down,
            nav['up_vks'],
            nav['down_vks'],
            nav['left_vks'],
            nav['right_vks'],
            nav['back_vks'],
        )
        last_sync = float(getattr(self, '_last_map_focus_guard_sync_mono', 0.0))
        if cur_sig != last_sig or ((guard_active or tab_enabled) and now_mono - last_sync >= 0.4):
            cfg_fn(
                active=guard_active,
                tab_enabled=tab_enabled,
                block_up=block_up,
                block_down=block_down,
                block_right=block_right,
                reenter_down=reenter_down,
                up_vks=nav['up_vks'],
                down_vks=nav['down_vks'],
                left_vks=nav['left_vks'],
                right_vks=nav['right_vks'],
                back_vks=nav['back_vks'],
                ttl_s=1.2,
            )
            self._last_map_focus_guard_sig = cur_sig
            self._last_map_focus_guard_sync_mono = now_mono
            self._last_map_focus_guard_on = bool(guard_active or tab_enabled)

    def _map_focus_context_ok(self) -> bool:
        if self.stop.is_set() or not self.state.get('product_running'):
            return False
        if self._read_valid_state('navigation.gui_focus') not in (6, 7, 8):
            return False
        if self.dashboard_gate is not None and self.dashboard_gate.is_open:
            return False
        if not self._is_game_foreground():
            return False
        provider = getattr(self, 'provider', None)
        if provider is not None and callable(getattr(provider, 'current_focus_snapshot', None)):
            try:
                pair = provider.current_focus_snapshot()
                snap = pair[0] if isinstance(pair, tuple) and len(pair) == 2 else pair
                if snap is not None and getattr(snap, 'is_editing', False):
                    return False
            except Exception:
                pass
        return True

    def _on_map_focus_switch_complete(self, result) -> None:
        res_q = getattr(self, '_map_focus_results', None)
        if res_q is None:
            res_q = queue.SimpleQueue()
            self._map_focus_results = res_q
        res_q.put(result)
        wake = getattr(self.provider, 'publication_ready', None)
        if wake is not None:
            wake.set()

    def _ensure_map_focus_controller(self) -> GalaxyMapFocusController:
        ctrl = getattr(self, 'galaxy_map_focus', None)
        if ctrl is not None:
            return ctrl
        ctrl = GalaxyMapFocusController(
            snapshot_reader=(
                lambda: self.provider.current_focus_snapshot()
                if self.provider is not None and callable(getattr(self.provider, 'current_focus_snapshot', None))
                else (None, None)
            ),
            focus_refresher=(
                lambda: self.provider.request_focus_refresh(timeout=0.22)
                if self.provider is not None and callable(getattr(self.provider, 'request_focus_refresh', None))
                else (
                    self.provider.current_focus_snapshot()
                    if self.provider is not None and callable(getattr(self.provider, 'current_focus_snapshot', None))
                    else (None, None)
                )
            ),
            speech_suppressor=(
                lambda flag: self.provider.set_focus_speech_suppressed(flag)
                if self.provider is not None and callable(getattr(self.provider, 'set_focus_speech_suppressed', None))
                else None
            ),
            key_sender=self._send_align_key,
            context_ok=self._map_focus_context_ok,
            on_complete=self._on_map_focus_switch_complete,
            human_input_probe=self._flight_input_probe,
        )
        self.galaxy_map_focus = ctrl
        return ctrl

    def _cancel_map_focus_switch(self, *, silent: bool = True) -> bool:
        ctrl = getattr(self, 'galaxy_map_focus', None)
        if ctrl is None or not getattr(ctrl, 'active', False):
            return False
        return bool(ctrl.cancel(silent=silent))

    def _handle_map_focus_command(self, cmd: str) -> None:
        if self._hotkey_out_of_game_blocked():
            return
        if cmd in ('map_zone_next', 'map_zone_prev'):
            self._cancel_galaxy_map_snap(silent=True)
            provider = getattr(self, 'provider', None)
            snap = None
            if provider is not None and callable(getattr(provider, 'current_focus_snapshot', None)):
                try:
                    pair = provider.current_focus_snapshot()
                    snap = pair[0] if isinstance(pair, tuple) and len(pair) == 2 else pair
                except Exception:
                    snap = None
            ctrl = self._ensure_map_focus_controller()
            direction = -1 if cmd == 'map_zone_prev' else 1
            ctrl.start_zone_switch(direction, snapshot=snap, bindings=getattr(self, 'bindings', None))
            self.state['galaxy_map_focus'] = ctrl.status()
            return

        if cmd == 'map_subpanel_enter':
            self._cancel_galaxy_map_snap(silent=True)
            provider = getattr(self, 'provider', None)
            snap = None
            if provider is not None and callable(getattr(provider, 'current_focus_snapshot', None)):
                try:
                    pair = provider.current_focus_snapshot()
                    snap = pair[0] if isinstance(pair, tuple) and len(pair) == 2 else pair
                except Exception:
                    snap = None
            ctrl = self._ensure_map_focus_controller()
            ctrl.start_subpanel_reentry(snapshot=snap, bindings=getattr(self, 'bindings', None))
            self.state['galaxy_map_focus'] = ctrl.status()
            return

        if cmd in ('map_edge_up', 'map_edge_down', 'map_edge_right'):
            now = time.monotonic()
            last_t = float(getattr(self, '_last_map_edge_cue_mono', 0.0))
            last_cmd = getattr(self, '_last_map_edge_cue_cmd', None)
            if cmd == last_cmd and (now - last_t) < 0.25:
                return
            self._last_map_edge_cue_mono = now
            self._last_map_edge_cue_cmd = cmd
            provider = getattr(self, 'provider', None)
            meta = None
            if provider is not None and callable(getattr(provider, 'current_focus_snapshot', None)):
                try:
                    pair = provider.current_focus_snapshot()
                    snap = pair[0] if isinstance(pair, tuple) and len(pair) == 2 else pair
                    meta = getattr(snap, 'map_focus_meta', None) if snap is not None else None
                except Exception:
                    meta = None
            edge = cmd.split('_', 2)[2]
            text = format_map_edge_cue(edge, meta)
            if text:
                self.record('system', 'galaxy_map_edge', {'edge': edge, 'text': text})
                msg = self.engine.make_message(text, 58, f'galmap:edge:{edge}:{time.monotonic_ns()}', scope='hud_query')
                self.deliver([msg])

    def _poll_map_focus_results(self) -> None:
        res_q = getattr(self, '_map_focus_results', None)
        if self.engine is None or res_q is None or res_q.empty():
            return
        while not self.stop.is_set() and not res_q.empty():
            try:
                res = res_q.get_nowait()
            except Exception:
                break
            ctrl = getattr(self, 'galaxy_map_focus', None)
            if ctrl is not None:
                self.state['galaxy_map_focus'] = ctrl.status()
            if getattr(res, 'silent', False):
                continue
            text = format_zone_switch_result(res)
            self.record('system', 'galaxy_map_zone_switch', {
                'status': res.status,
                'target_zone': res.target_zone,
                'landed_zone': res.landed_zone,
                'pulses': res.pulses,
                'reason': res.reason,
                'elapsed_ms': getattr(res, 'elapsed_ms', None),
                'text': text,
                'trace': list(getattr(res, 'trace', ()) or ()),
            })
            if text:
                msg = self.engine.make_message(text, 60, f'galmap:zone:{time.monotonic_ns()}', scope='hud_query')
                self.deliver([msg])

    def _teardown_galaxy_map_state(self, *, close_snap: bool = False) -> None:
        """Reset monitor state, drain queues, and cancel or close snap assist safely."""
        was_active = bool(getattr(self, '_galaxy_map_monitor_active', False))
        self._galaxy_map_monitor_active = False
        self._galaxy_map_monitor_interval_s = 0.16
        provider = getattr(self, 'provider', None)
        if was_active and isinstance(provider, UIProvider):
            set_fn = getattr(provider, 'set_galaxy_map_monitoring', None)
            if callable(set_fn):
                set_fn(False, callback=None)
        gal_nav = getattr(self, 'galaxy_map_navigator', None)
        if gal_nav is not None:
            gal_nav.reset()
        drain_fn = getattr(self, '_drain_queue', None)
        for q_attr in ('_galaxy_map_samples', '_galaxy_map_snap_results', '_map_focus_results'):
            q = getattr(self, q_attr, None)
            if q is None:
                continue
            if callable(drain_fn):
                drain_fn(q)
            else:
                while not q.empty():
                    try:
                        q.get_nowait()
                    except Exception:
                        break
        gate = getattr(self, 'dashboard_gate', None)
        cfg_fn = getattr(gate, 'configure_map_focus_guard', None) if gate is not None else None
        if callable(cfg_fn):
            cfg_fn(active=False, tab_enabled=False)
        self._last_map_focus_guard_on = False
        self._last_map_focus_guard_sig = None
        self._last_map_focus_guard_sync_mono = 0.0
        gal_focus = getattr(self, 'galaxy_map_focus', None)
        if gal_focus is not None:
            if close_snap:
                try:
                    gal_focus.close()
                except Exception:
                    pass
                self.galaxy_map_focus = None
            else:
                gal_focus.reset()
        gal_snap = getattr(self, 'galaxy_map_snap', None)
        if gal_snap is not None:
            if close_snap:
                try:
                    gal_snap.close()
                except Exception:
                    pass
                self.galaxy_map_snap = None
            elif getattr(gal_snap, 'active', False):
                self._cancel_galaxy_map_snap(silent=True)

    def _ensure_galaxy_map_review_registered(self) -> None:
        if getattr(self, '_galaxy_map_review_registered', False):
            return
        ensure_fn = getattr(self, '_ensure_review_router', None)
        if callable(ensure_fn):
            register_galaxy_map_review_surfaces(ensure_fn())
            self._galaxy_map_review_registered = True

    def _arm_map_snap_if_ready(self, gal_nav) -> None:
        set_snap = getattr(getattr(self, 'dashboard_gate', None), 'set_galaxy_map_snap_state', None)
        if not callable(set_snap):
            return
        if not _galaxy_map_has_unsnapped_target(gal_nav):
            try: set_snap(select_active=False, armed=False)
            except TypeError: set_snap(armed=False)
            return
        mc_fn = getattr(self.provider, 'on_map_canvas', None) if self.provider is not None else None
        if callable(mc_fn) and mc_fn():
            try: set_snap(select_active=True, armed=True)
            except TypeError: set_snap(armed=True)
        else:
            set_snap(armed=True)

    def _step_galaxy_map_review(self, step: int) -> str:
        """Step stars for ``Left Alt + Left/Right`` via ``ReviewCursorRouter`` (zero double speech)."""
        if self._hotkey_out_of_game_blocked():
            return ''
        gal_nav = getattr(self, 'galaxy_map_navigator', None)
        if gal_nav is None:
            return ''
        sync_anchor = getattr(self, '_sync_galaxy_map_anchor', None)
        if callable(sync_anchor):
            sync_anchor(gal_nav)
        cancel_fn = getattr(self, '_cancel_galaxy_map_snap', None)
        if callable(cancel_fn):
            cancel_fn(silent=True)
        text = ''
        need_refresh = (
            gal_nav.needs_refresh_for_step()
            if callable(getattr(gal_nav, 'needs_refresh_for_step', None))
            else gal_nav.needs_initial_snapshot()
        )
        if need_refresh and isinstance(self.provider, UIProvider):
            snap = self.provider.request_galaxy_map_snapshot(timeout=1.2)
            if not self._refresh_owner_after_blocking_call():
                return ''
            if snap is None:
                snap = self.provider.latest_galaxy_map_snapshot(max_age_s=60.0)
            if snap is not None:
                text = gal_nav.refresh_snapshot(snap)
        if not text:
            text = gal_nav.step(-1 if step < 0 else 1)
        self.state['galaxy_map'] = gal_nav.status()
        self._arm_map_snap_if_ready(gal_nav)
        return text

    def _handle_galaxy_map_hotkey(self, topic: str) -> None:
        if self._hotkey_out_of_game_blocked():
            return
        gal_nav = getattr(self, 'galaxy_map_navigator', None)
        if gal_nav is None:
            return
        sync_anchor = getattr(self, '_sync_galaxy_map_anchor', None)
        if callable(sync_anchor):
            sync_anchor(gal_nav)

        if topic == 'map_select':
            cancel_fn = getattr(self, '_cancel_galaxy_map_snap', None)
            snap_obj = getattr(self, 'galaxy_map_snap', None)
            if snap_obj is not None and getattr(snap_obj, 'active', False) and callable(cancel_fn):
                cancel_fn(silent=False)
                return
            need_refresh = (
                gal_nav.needs_refresh_for_step()
                if callable(getattr(gal_nav, 'needs_refresh_for_step', None))
                else gal_nav.needs_initial_snapshot()
            )
            if (gal_nav.current_star() is None or need_refresh) and isinstance(self.provider, UIProvider):
                snap = self.provider.request_galaxy_map_snapshot(timeout=1.2)
                if not self._refresh_owner_after_blocking_call():
                    return
                if snap is None:
                    snap = self.provider.latest_galaxy_map_snapshot(max_age_s=60.0)
                if snap is not None:
                    gal_nav.refresh_snapshot(snap)
                    self.state['galaxy_map'] = gal_nav.status()
            star = gal_nav.current_star()
            start_fn = getattr(self, '_start_galaxy_map_snap', None)
            if star is not None and callable(start_fn) and start_fn(star):
                return
            text = gal_nav.step(0)
            msg = self.engine.make_message(text, 60, f'galmap:map_select:{time.monotonic_ns()}', scope='hud_query')
            self.deliver([msg])
            return

        cancel_fn = getattr(self, '_cancel_galaxy_map_snap', None)
        if callable(cancel_fn):
            cancel_fn(silent=True)

        text = ''
        need_step_refresh = (
            gal_nav.needs_refresh_for_step()
            if callable(getattr(gal_nav, 'needs_refresh_for_step', None))
            else gal_nav.needs_initial_snapshot()
        )
        if topic == 'map_refresh':
            snap = None
            if isinstance(self.provider, UIProvider):
                snap = self.provider.request_galaxy_map_snapshot(timeout=1.2)
                if not self._refresh_owner_after_blocking_call():
                    return
                if snap is None:
                    snap = self.provider.latest_galaxy_map_snapshot(max_age_s=60.0)
            text = gal_nav.refresh_snapshot(snap, force_context=True)
        elif need_step_refresh and isinstance(self.provider, UIProvider):
            snap = self.provider.request_galaxy_map_snapshot(timeout=1.2)
            if not self._refresh_owner_after_blocking_call():
                return
            if snap is None:
                snap = self.provider.latest_galaxy_map_snapshot(max_age_s=60.0)
            if snap is not None:
                loaded_text = gal_nav.refresh_snapshot(snap)
                if topic in ('map_prev', 'map_next'):
                    text = loaded_text
        if not text:
            if topic == 'map_prev':
                text = gal_nav.step(-1)
            elif topic == 'map_next':
                text = gal_nav.step(1)
            elif topic == 'map_detail':
                text = gal_nav.detail()
            elif topic == 'map_copy':
                _, text = gal_nav.copy_current()
            elif topic == 'map_filter':
                text = gal_nav.cycle_filter()
            elif topic == 'map_sort':
                text = gal_nav.toggle_sort()
            elif topic == 'map_direction':
                text = gal_nav.toggle_direction_mode()
            else:
                text = gal_nav.step(0)

        self.state['galaxy_map'] = gal_nav.status()
        if topic in ('map_prev', 'map_next', 'map_refresh', 'map_filter', 'map_sort'):
            self._arm_map_snap_if_ready(gal_nav)
        msg = self.engine.make_message(text, 60, f'galmap:{topic}:{time.monotonic_ns()}', scope='hud_query')
        self.deliver([msg])
        self.record('system', f'galaxy_{topic}', {'text': text, **gal_nav.status()})

    def _on_galaxy_map_sample(self, snap) -> None:
        gal_q = getattr(self, '_galaxy_map_samples', None)
        if gal_q is not None and snap is not None:
            gal_q.put(snap)
            wake = getattr(getattr(self, 'provider', None), 'publication_ready', None)
            if wake is not None:
                wake.set()

    def _poll_galaxy_map_monitor(self) -> None:
        gal_q = getattr(self, '_galaxy_map_samples', None)
        gal_nav = getattr(self, 'galaxy_map_navigator', None)
        if self.engine is None or gal_q is None or gal_nav is None or gal_q.empty():
            return
        latest_snap = None
        while not self.stop.is_set() and not gal_q.empty():
            try:
                snap = gal_q.get_nowait()
            except Exception:
                break
            if snap is not None:
                latest_snap = snap
        if latest_snap is None:
            return
        gui_focus_now = self._read_valid_state('navigation.gui_focus')
        dash_open_now = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        if gui_focus_now != 6 or dash_open_now or not self._is_game_foreground():
            return
        prov = getattr(self, 'provider', None)
        if prov is not None:
            if callable(getattr(prov, 'in_text_input', None)) and prov.in_text_input():
                return
            if callable(getattr(prov, 'on_map_canvas', None)) and not prov.on_map_canvas():
                return
        gal_snap = getattr(self, 'galaxy_map_snap', None)
        if gal_snap is not None and getattr(gal_snap, 'active', False):
            return
        sync_anchor = getattr(self, '_sync_galaxy_map_anchor', None)
        if callable(sync_anchor):
            sync_anchor(gal_nav)
        else:
            anchor_pos = self._read_valid_state('location.star_pos')
            anchor_sys = self._read_valid_state('location.system')
            if anchor_pos is not None or anchor_sys:
                gal_nav.set_anchor(star_pos=anchor_pos, star_system=anchor_sys)
        speech = gal_nav.consume_snapshot(latest_snap)
        self.state['galaxy_map'] = gal_nav.status()
        is_pan_tick = bool(self.state['galaxy_map'].get('camera_moving'))
        if (speech and not is_pan_tick) or not _galaxy_map_has_unsnapped_target(gal_nav):
            self._arm_map_snap_if_ready(gal_nav)
        if speech:
            event_kind = 'galaxy_map_pan' if is_pan_tick else 'galaxy_map_settled'
            msg_prefix = 'galmap:pan' if is_pan_tick else 'galmap:settle'
            msg = self.engine.make_message(speech, 55, f'{msg_prefix}:{time.monotonic_ns()}', scope='hud_query')
            self.deliver([msg])
            self.record('system', event_kind, {'text': speech, **self.state['galaxy_map']})

    def _galaxy_map_snap_context_ok(self) -> bool:
        if self.stop.is_set() or not self.state.get('product_running'):
            return False
        if getattr(self, '_last_synced_gui_focus', None) != 6:
            return False
        if self.dashboard_gate is not None and self.dashboard_gate.is_open:
            return False
        if not self._is_game_foreground():
            return False
        if self.provider is not None and callable(getattr(self.provider, 'in_text_input', None)):
            if self.provider.in_text_input():
                return False
        return True

    def _on_galaxy_map_snap_complete(self, result) -> None:
        if getattr(result, 'status', None) in ('selected', 'already_selected'):
            note_fn = getattr(getattr(self, 'galaxy_map_navigator', None), 'note_star_selected', None)
            if callable(note_fn):
                note_fn(result.system_address)
        gate = getattr(self, 'dashboard_gate', None)
        set_fn = getattr(gate, 'set_galaxy_map_snap_state', None)
        if callable(set_fn):
            if getattr(result, 'silent', False):
                set_fn(running=False)
            else:
                set_fn(running=False, armed=False)
        res_q = getattr(self, '_galaxy_map_snap_results', None)
        if res_q is not None:
            res_q.put(result)
        wake = getattr(self.provider, 'publication_ready', None)
        if wake is not None:
            wake.set()

    def _ensure_galaxy_map_snap(self) -> GalaxyMapSnapAssist:
        snap = getattr(self, 'galaxy_map_snap', None)
        if snap is not None:
            return snap
        snap = GalaxyMapSnapAssist(
            camera_reader=(
                lambda: self.provider.request_galaxy_map_camera(timeout=0.30)
                if isinstance(self.provider, UIProvider)
                else None
            ),
            key_sender=self._send_align_key,
            context_ok=self._galaxy_map_snap_context_ok,
            on_complete=self._on_galaxy_map_snap_complete,
            human_input_probe=self._flight_input_probe,
        )
        self.galaxy_map_snap = snap
        return snap

    def _cancel_galaxy_map_snap(self, *, silent: bool = False) -> bool:
        snap = getattr(self, 'galaxy_map_snap', None)
        if snap is None or not getattr(snap, 'active', False):
            return False
        gate = getattr(self, 'dashboard_gate', None)
        set_fn = getattr(gate, 'set_galaxy_map_snap_state', None)
        if callable(set_fn):
            set_fn(running=False)
        return bool(snap.cancel(silent=silent))

    def _start_galaxy_map_snap(self, star) -> bool:
        if not isinstance(self.provider, UIProvider) or star is None:
            return False
        self._cancel_map_focus_switch(silent=True)
        snap = self._ensure_galaxy_map_snap()
        gate = getattr(self, 'dashboard_gate', None)
        set_fn = getattr(gate, 'set_galaxy_map_snap_state', None)
        if callable(set_fn):
            set_fn(running=True, armed=False)
        started = snap.start_snap(star, bindings=getattr(self, 'bindings', None))
        if not started and callable(set_fn):
            set_fn(running=False)
        self.state['galaxy_map_snap'] = snap.status()
        return started

    def _poll_galaxy_map_snap_results(self) -> None:
        res_q = getattr(self, '_galaxy_map_snap_results', None)
        if self.engine is None or res_q is None or res_q.empty():
            return
        while not self.stop.is_set() and not res_q.empty():
            try:
                res = res_q.get_nowait()
            except Exception:
                break
            snap_obj = getattr(self, 'galaxy_map_snap', None)
            if snap_obj is not None:
                self.state['galaxy_map_snap'] = snap_obj.status()
            if getattr(res, 'silent', False):
                continue
            text = format_snap_result(res)
            self.record('system', 'galaxy_map_snap', {
                'status': res.status,
                'star_system': res.star_system,
                'system_address': res.system_address,
                'distance_ly': res.distance_ly,
                'pulses': res.pulses,
                'reason': res.reason,
                'text': text,
            })
            msg = self.engine.make_message(text, 62, f'galmap:snap:{time.monotonic_ns()}', scope='hud_query')
            self.deliver([msg])
