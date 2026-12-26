"""The game's own names for cargo, learned from the journal.

Game memory gives only the internal name, such as "encripteddatastorage". The journal gives both.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_PAIRS = (('Type', 'Type_Localised'), ('Commodity', 'Commodity_Localised'), ('CargoType', 'CargoType_Localised'))


def _key(raw: Any) -> str:
    """'$Coffee_Name;' and 'coffee' are the same goods."""
    if not isinstance(raw, str):
        return ''
    return raw.strip().strip('$;').casefold().removesuffix('_name')


class CargoNames:
    def __init__(self) -> None:
        self._names: dict[str, str] = {}

    def _learn(self, raw: Any, shown: Any) -> None:
        key = _key(raw)
        if key and isinstance(shown, str) and shown.strip() and not shown.startswith('$'):
            self._names[key] = shown.strip()

    def learn(self, event: Mapping[str, Any]) -> None:
        """Remember the names in one journal event. Goods whose names match have no second name there."""
        for raw, shown in _PAIRS:
            self._learn(event.get(raw), event.get(shown))
        if event.get('event') == 'Cargo' and isinstance(event.get('Inventory'), list):
            for item in event['Inventory']:
                if isinstance(item, Mapping):
                    self._learn(item.get('Name'), item.get('Name_Localised'))

    def name(self, item: Mapping[str, Any]) -> str:
        raw, shown = item.get('Name'), item.get('Name_Localised')
        if isinstance(shown, str) and shown.strip() and _key(shown) != _key(raw):
            return shown.strip()
        known = self._names.get(_key(raw))
        if known:
            return known
        text = str(shown or raw or '?')
        return text[:1].upper() + text[1:]
