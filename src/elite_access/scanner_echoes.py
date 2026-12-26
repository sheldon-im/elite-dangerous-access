"""Messages of the Full Spectrum Scanner that the game shows on the screen and writes to its log seconds later."""
from __future__ import annotations

import re

REPEAT_SECONDS = 3.0  # shortest time between two equal messages while the FSS is open
_ECHO_SECONDS = 6.0   # the log repeats a message from the right side 3.1 to 3.8 s later (measured)


class ScannerEchoes:
    """Remembers what was spoken from the screen, so that its line in the log is not spoken again."""

    def __init__(self) -> None:
        self._spoken: dict[str, float] = {}

    def note(self, text: str, now: float) -> None:
        self._spoken = {old: at for old, at in self._spoken.items() if now - at < _ECHO_SECONDS}
        self._spoken[text.lower()] = now

    def is_echo(self, line: str | None, now: float) -> bool:
        """True for the log line of a message that was already spoken from the screen, alone or as a part of it."""
        line = (line or '').lower()
        spoken_at = self._spoken.pop(line, None)
        if spoken_at is not None:
            return now - spoken_at < _ECHO_SECONDS
        part = re.compile(rf'(?<!\w){re.escape(line)}(?!\w)')  # 'A 2' is not a part of 'A 21'
        return len(line) >= 12 and any(
            now - at < _ECHO_SECONDS and part.search(text) for text, at in self._spoken.items())
