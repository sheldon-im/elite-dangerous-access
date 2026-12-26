"""Turns the scanner guidance on with the FSS screen and off again when it closes."""
from __future__ import annotations

import re
import time

from ..accessibility import FOCUS
from ..exploration_speech import ExplorationSpeech
from ..fss_guide import FssGuide
from ..fss_tone import TunerTone
from ..i18n import pick
from ..spatial_beacon import SpatialCompassBeacon
from ..ui import UIProvider
from ..ui.fss_polling import FSS_GUI_FOCUS


FOUND_WAIT_SECONDS = 0.8    # the journal's line about a found body comes about 0.2 s after the screen shows it
ALL_FOUND_WAIT_SECONDS = 3.0  # the screen said 'System Fully Scanned' 1.2 s after the journal
COUNT_REPEAT_SECONDS = 5.0  # the screen gave the number of bodies 0.8 s after the journal
UNREAD_SECONDS = 5.0  # the first reading came 2 s after the scanner was opened
FOUND_REPEAT_SECONDS = 10.0  # the ship computer names it again 1.5 and 5 s later


class FssSyncMixin:
    _fss_found_line = None  # (name, text, when it was shown), while waiting for the journal
    _fss_found_last = ('', 0.0)
    _fss_screen_said = ('', 0.0)  # the last message from the middle of the screen that was spoken
    _fss_guide = None
    _fss_active = False
    _fss_watched = False  # the scanner is open and in front, so it should be read all the time
    _fss_read_at = 0.0
    _fss_unread_said = False
    _fss_logged = 0.0
    _fss_state = None
    _fss_speech = None  # a queue, made with the worker

    def _sync_fss(self, *, gui_focus, in_game: bool, dash_open: bool, foreground: bool) -> None:
        if not isinstance(self.provider, UIProvider):
            return
        want = bool(in_game and gui_focus == FSS_GUI_FOCUS)
        guide = self._fss_guide
        if want and guide is None:
            guide = self._fss_guide = FssGuide(beacon=SpatialCompassBeacon(), tone=TunerTone())
        if guide is None:
            return
        if want != self._fss_active:
            self._fss_active = want
            self.provider.set_fss_monitoring(want, callback=self._on_fss_sample if want else None)
            guide.reset()
            guide.beacon.set_enabled(want)
            self._fss_read_at, self._fss_unread_said = time.monotonic(), False
            self._drain_queue(self._fss_speech)
        self._fss_watched = want and foreground and not dash_open
        # The beacon is silent while a game screen is open; for this one the FSS counts as the cockpit.
        guide.beacon.update_context(docked=False, gui_focus=0, dashboard_open=dash_open, foreground=foreground)

    def _on_fss_sample(self, snapshot, text) -> None:
        """Runs on the reader thread, so the sounds follow the keys without waiting for the main loop."""
        guide = self._fss_guide
        if guide is None or not self._fss_active:
            return
        self._fss_read_at, self._fss_unread_said = time.monotonic(), False
        for item in guide.update(snapshot, *((text.tuned_type, text.found, text.prompt) if text else ())):
            self._fss_speech.put((*item, guide.found_name))

    def _poll_fss_speech(self) -> None:
        if self._fss_active and self._fss_guide is not None and time.monotonic() - self._fss_logged >= 1.0:
            self._fss_logged = time.monotonic()
            state = self._fss_guide.state()
            if state != self._fss_state:
                self._fss_state = state
                self.record('system', 'fss_state', state)
        self._say_unread()
        exploration = self._exploration()
        if self._fss_guide is not None and exploration is not None:
            self._fss_guide.body_count = exploration.body_count
        self._say_found_signal()
        self._say_all_found()
        if self.engine is None or self._fss_speech is None or self._fss_speech.empty():
            return
        latest: dict[str, str] = {}  # while the tuner sweeps, only the newest body type matters
        while not self._fss_speech.empty():
            key, text, name = self._fss_speech.get_nowait()
            if key == 'fss:found':
                now = time.monotonic()
                self._fss_found_line, self._fss_found_last = (name, text, now), (name, now)
            else:
                latest[key] = text
        if not self._fss_active or not latest:
            return
        self.deliver([self.engine.make_message(text, FOCUS, key, scope='status') for key, text in latest.items()])
        self.record('system', 'fss_guide', {
            'spoken': latest, **self._fss_guide.state(), 'at': time.monotonic()})

    def _say_unread(self) -> None:
        """Say once that there is no guidance, instead of just being silent."""
        now = time.monotonic()
        if not self._fss_active or not self._fss_watched:
            self._fss_read_at = now
        elif self.engine is not None and not self._fss_unread_said and now - self._fss_read_at >= UNREAD_SECONDS:
            self._fss_unread_said = True
            self.deliver([self.engine.make_message(
                pick('스캐너를 읽을 수 없어 안내가 없습니다.', 'The scanner cannot be read, so there is no guidance.'),
                FOCUS, 'fss:unread', scope='status')])
            self.record('system', 'fss_unread', {'seconds': round(now - self._fss_read_at, 1)})

    def _exploration(self) -> ExplorationSpeech | None:
        feedback = getattr(getattr(self, 'controller', None), '_ship_feedback', None)
        exploration = getattr(feedback, 'exploration', None)
        return exploration if isinstance(exploration, ExplorationSpeech) else None

    def _say_all_found(self) -> None:
        """Say the journal's 'all bodies found', unless the screen has said it with the same number of bodies."""
        exploration = self._exploration()
        if self.engine is None or exploration is None or exploration.held_all_found is None:
            return
        text, count, since = exploration.held_all_found
        screen, said = self._fss_screen_said
        name = self._fss_found_last[0]
        if name:  # a number in the name of the body is not the number of bodies
            screen = re.sub(re.escape(name), ' ', screen, flags=re.IGNORECASE)
        if count is not None and abs(said - since) < ALL_FOUND_WAIT_SECONDS and str(count) in re.findall(r'\d+', screen):
            exploration.held_all_found = None
        elif time.monotonic() - since >= ALL_FOUND_WAIT_SECONDS:
            exploration.held_all_found = None
            self.deliver([self.engine.make_message(text, FOCUS, 'explore:all_bodies', scope='status')])

    def _say_found_signal(self) -> None:
        """Say what the screen shows as found, unless the journal has said more about the same body."""
        if self._fss_found_line is None or self.engine is None:
            return
        name, text, shown = self._fss_found_line
        exploration = self._exploration()
        body, said = (exploration.last_body if exploration is not None else None) or ('', 0.0)
        if name and body.casefold() == name.casefold() and abs(said - shown) < FOUND_WAIT_SECONDS * 2:
            self._fss_found_line = None
        elif time.monotonic() - shown >= FOUND_WAIT_SECONDS:
            self._fss_found_line = None
            self.deliver([self.engine.make_message(text, FOCUS, 'fss:found', scope='status')])
            self.record('system', 'fss_guide', {'spoken': {'fss:found': text}, 'at': time.monotonic()})

    def _only_repeats_count(self, text: str) -> bool:
        """'Orbital Plane Established. Bodies: 14' right after the discovery scan was spoken with 14 bodies."""
        exploration = self._exploration()
        count, said = (exploration.last_count if exploration is not None else None) or (None, 0.0)
        return (count is not None and time.monotonic() - said < COUNT_REPEAT_SECONDS
                and re.findall(r'\d+', text) == [str(count)])

    def _only_names_found_signal(self, text: str) -> bool:
        """'Discovered AY Indi A 2' right after that was said. A message that tells more is not meant."""
        name, shown = self._fss_found_last
        if not name or time.monotonic() - shown > FOUND_REPEAT_SECONDS:
            return False
        before, found, after = text.casefold().partition(name.casefold())
        return bool(found) and not after.strip(' .') and len(before.split()) <= 2

    def _close_fss(self) -> None:
        guide, self._fss_guide, self._fss_active = self._fss_guide, None, False
        if guide is not None:
            for part in (guide.beacon, guide.tone):
                try:
                    part.close()
                except Exception:
                    pass
            self._drain_queue(self._fss_speech)
