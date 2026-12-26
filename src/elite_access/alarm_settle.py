"""Hold back cockpit alarm flags that light up while the ship changes flight mode.

For a moment after a drop from Supercruise or a hyperspace arrival, the cockpit can report
its missile, proximity, navigation and life-support alarms together although none is real.
An alarm first seen in that moment has to stay on before it counts.
"""
from __future__ import annotations

import dataclasses
from typing import Any

SETTLE_WINDOW_S = 3.0
SETTLE_HOLD_S = 2.0
TRANSITION_EVENTS = frozenset({'SupercruiseDestinationDrop', 'SupercruiseExit', 'SupercruiseEntry', 'FSDJump'})

# Alarm field on ShipComputerSnapshot -> its value when the alarm is off.
_ALARM_FIELDS: dict[str, Any] = {
    'missile_alarm_state': 0,
    'proximity_alarm_state': 0,
    'navigation_alarm_state': 0,
    'life_support_visible': False,
}


class AlarmSettle:
    """Filter ship computer snapshots around changes of flight mode."""

    def __init__(self) -> None:
        self._window_until = float('-inf')
        self._on: set[str] = set()
        self._held_since: dict[str, float] = {}

    def on_journal_event(self, event: str, now: float) -> None:
        if event in TRANSITION_EVENTS:
            self._window_until = now + SETTLE_WINDOW_S

    def apply(self, snapshot: Any, now: float) -> Any:
        """Return ``snapshot`` with alarms that have not settled yet switched off."""
        held: dict[str, Any] = {}
        for field, off in _ALARM_FIELDS.items():
            if not getattr(snapshot, field, off):
                self._on.discard(field)
                self._held_since.pop(field, None)
                continue
            if field in self._on:
                continue
            if field not in self._held_since and now < self._window_until:
                self._held_since[field] = now
            since = self._held_since.get(field)
            if since is not None and now - since < SETTLE_HOLD_S:
                held[field] = off
                continue
            self._held_since.pop(field, None)
            self._on.add(field)
        if not held or not dataclasses.is_dataclass(snapshot):
            return snapshot
        return dataclasses.replace(snapshot, **held)
