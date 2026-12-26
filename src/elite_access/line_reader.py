"""Step through a long menu text or a list of lines without moving the game's focus."""
from __future__ import annotations

import re

_BREAK_RE = re.compile(r'[.!?…]["\'”’)\]]*\s+|\s*\n\s*')
# A full stop after one of these, or after a single initial, does not end a sentence.
# 'No.' is left out because it is a common answer in the facts.
_ABBREVIATIONS = frozenset({'dr', 'mr', 'mrs', 'ms', 'st', 'vs', 'est', 'approx', 'e.g', 'i.e'})


def split_lines(text: str | None) -> tuple[str, ...]:
    """Split text into facts and sentences."""
    if not isinstance(text, str):
        return ()
    lines: list[str] = []
    start = 0
    for match in _BREAK_RE.finditer(text):
        if match.group().startswith('.'):
            words = text[start:match.start()].split()
            word = words[-1].lstrip('("\'') if words else ''
            # A lone letter right after a label is a value, such as "Star Class: K."
            initial = len(word) == 1 and word.isalpha() and word.isupper() and len(words) > 1
            if word.casefold() in _ABBREVIATIONS or (initial and not words[-2].endswith(':')):
                continue
        lines.append(text[start:match.end()].strip())
        start = match.end()
    lines.append(text[start:].strip())
    return tuple(line for line in lines if line)


class LineReader:
    """Hold the player's place in one text. Another text starts from the top."""

    def __init__(self) -> None:
        self._text: str | tuple[str, ...] | None = None
        self._lines: tuple[str, ...] = ()
        self._index = -1

    def set_text(self, text: str | tuple[str, ...] | None) -> bool:
        """Follow the text now on screen, or ready-made lines, and return whether there is anything to read."""
        if text != self._text:
            lines = text if isinstance(text, tuple) else split_lines(text)
            # A value that ticks, such as a mission's time left, keeps the place.
            if not (isinstance(text, tuple) and len(lines) == len(self._lines) and lines[:1] == self._lines[:1]):
                self._index = -1
            self._text, self._lines = text, lines
        return bool(self._lines)

    def move(self, step: int) -> str | None:
        """Return the next or previous line, repeating the last or first one at the ends. None without text."""
        if not self._lines:
            return None
        self._index = max(0, min(self._index + step, len(self._lines) - 1))
        return self._lines[self._index]
