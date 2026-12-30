"""Polling of the Detailed Surface Scanner while its screen (GuiFocus 10) is open."""
from __future__ import annotations

import time

from . import collector_loader as _loader

DSS_GUI_FOCUS = 10
DSS_POLL_SECONDS = 0.10
DSS_HUD_SECONDS = 0.10
DSS_MENU_SECONDS = 0.50


def read_dss_from_reader(reader, context, *, with_hud: bool = True):
    """Read DSS native pool state and (when requested) SaaHUDApp screen state."""
    session, cache = reader._ensure_session(context)
    hub = reader._ensure_universe_hub()
    native_snap = hub.read_dss(session)
    hud_snap = None
    if with_hud:
        handler = _loader._scaleform_handler()
        game = {
            'pid': context.pid,
            'creation': context.creation,
            'path': context.executable,
        }
        read_saa = getattr(handler, 'read_saa_hud', None)
        if callable(read_saa):
            hud_snap = read_saa(session, game=game, cache=cache)
    return native_snap, hud_snap


class DssPollingMixin:
    def set_dss_monitoring(self, enabled: bool, *, callback=None) -> None:
        with self._lock:
            self._dss_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def _poll_dss(self, reader, loop_state, gui_focus: int | None, foreground: bool) -> bool:
        """Read DSS once. True means the general menu reader can skip this round."""
        with self._lock:
            callback = self._dss_callback
        read = getattr(reader, 'read_dss', None)
        if callback is None or gui_focus != DSS_GUI_FOCUS or not foreground or not callable(read):
            return False
        now = time.monotonic()
        wait = loop_state.last_dss_poll + DSS_POLL_SECONDS - now
        if wait > 0.0:
            time.sleep(min(wait, DSS_POLL_SECONDS))
            now = time.monotonic()
        loop_state.last_dss_poll = now
        with_hud = now - loop_state.last_dss_hud_poll >= DSS_HUD_SECONDS
        try:
            native_snap, hud_snap = read(self._context, with_hud=with_hud)
        except Exception:
            return False
        if with_hud:
            loop_state.last_dss_hud_poll = now
        if native_snap is None and hud_snap is None:
            return False
        callback(native_snap, hud_snap)
        if now - loop_state.last_dss_menu_poll < DSS_MENU_SECONDS:
            return True
        loop_state.last_dss_menu_poll = now
        return False
