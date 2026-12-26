"""Polling of the Full Spectrum Scanner while its screen (GuiFocus 9) is open."""
from __future__ import annotations

import time

FSS_GUI_FOCUS = 9
FSS_POLL_SECONDS = 0.1
FSS_TEXT_SECONDS = 0.2
FSS_MENU_SECONDS = 0.5   # the general menu reader is much slower, so it gets a turn only this often


def read_fss_from_reader(reader, context, *, with_text: bool = True):
    """Read scanner state and (when requested) screen text via the reader's session."""
    from native import fss_bridge

    session, _cache = reader._ensure_session(context)
    if getattr(reader, '_fss_signals', None) is None:
        reader._fss_signals = fss_bridge.FssSignals()
    snapshot = fss_bridge.read_fss_state(session, reader._fss_signals)
    if snapshot is None or not with_text:
        return snapshot, None
    if getattr(reader, '_fss_screen', None) is None:
        reader._fss_screen = fss_bridge.FssScreen()
    return snapshot, reader._fss_screen.read_text(session)


class FssPollingMixin:
    def set_fss_monitoring(self, enabled: bool, *, callback=None) -> None:
        with self._lock:
            self._fss_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def _poll_fss(self, reader, loop_state, gui_focus: int | None, foreground: bool) -> bool:
        """Read the scanner once. True means the menu reader can skip this round."""
        with self._lock:
            callback = self._fss_callback
        read = getattr(reader, 'read_fss', None)
        if callback is None or gui_focus != FSS_GUI_FOCUS or not foreground or not callable(read):
            return False
        now = time.monotonic()
        wait = loop_state.last_fss_poll + FSS_POLL_SECONDS - now
        if wait > 0.0:
            time.sleep(min(wait, FSS_POLL_SECONDS))
            now = time.monotonic()
        loop_state.last_fss_poll = now
        with_text = now - loop_state.last_fss_text_poll >= FSS_TEXT_SECONDS
        try:
            snapshot, text = read(self._context, with_text=with_text)
        except Exception:
            return False  # the menu reader reports a lost connection and waits before the next try
        if with_text:
            loop_state.last_fss_text_poll = now
        if snapshot is None:
            return False
        callback(snapshot, text)
        if now - loop_state.last_fss_menu_poll < FSS_MENU_SECONDS:
            return True
        loop_state.last_fss_menu_poll = now
        return False
