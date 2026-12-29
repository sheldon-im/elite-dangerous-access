"""Choose, per data-flow kind, the game-memory reader or the official file reader."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..official_data import CompanionJsonReader, JournalTailer, StatusReader
from .native_data_readers import (
    HybridEventFlowReader,
    NativeCompanionFlowReader,
    NativeStatusFlowReader,
    seed_clock_sync_from_official_dir,
)

# Journal event name of each RAM snapshot kind that DataFlowHub can add to the Journal stream.
_SNAPSHOT_EVENT_BY_KIND: dict[str, str] = {
    'loadout': 'Loadout',
    'missions': 'Missions',
    'location': 'Location',
}
# (companion name, data-flow kind, official file, event name inside that file)
_COMPANIONS: tuple[tuple[str, str, str, str], ...] = (
    ('Cargo', 'cargo', 'Cargo.json', 'Cargo'),
    ('NavRoute', 'nav_route', 'NavRoute.json', 'NavRoute'),
    ('ModulesInfo', 'modules_info', 'ModulesInfo.json', 'ModuleInfo'),
    ('Market', 'market', 'Market.json', 'Market'),
    ('Outfitting', 'outfitting', 'Outfitting.json', 'Outfitting'),
    ('Shipyard', 'shipyard', 'Shipyard.json', 'Shipyard'),
    ('FCMaterials', 'fc_materials', 'FCMaterials.json', 'FCMaterials'),
    ('Backpack', 'backpack', 'Backpack.json', 'Backpack'),
    ('ShipLocker', 'ship_locker', 'ShipLocker.json', 'ShipLocker'),
)


def _drain_only(drain: Callable[[], list[Any]], events: frozenset[str]) -> Callable[[], list[Any]]:
    """Drop RAM events of kinds that are not native on this build."""
    def _drain() -> list[Any]:
        return [
            ev for ev in (drain() or [])
            if isinstance(getattr(ev, 'payload', None), dict) and ev.payload.get('event') in events
        ]
    return _drain


def select_official_readers(
    native_kinds: frozenset[str],
    *,
    journal_dir: Path,
    clock_sync: Any,
    provider: Any,
    executable_path: str | Path,
    latest_data_flow_snapshot: Callable[[], Any],
    status_enrichment: Callable[[], dict[str, object] | None],
) -> tuple[list[tuple[str, Any]], list[tuple[str, Any]]]:
    """Return ``(readers, companion_readers)`` for one monitoring cycle.

    A kind in ``native_kinds`` is read from game memory. Every other kind is read
    from the official files in ``journal_dir``.
    """
    journal_reader: Any = JournalTailer(journal_dir)
    if callable(getattr(journal_reader, 'set_clock_sync', None)):
        journal_reader.set_clock_sync(clock_sync)
    native_status = 'status' in native_kinds
    snapshot_events = frozenset(
        event for kind, event in _SNAPSHOT_EVENT_BY_KIND.items() if kind in native_kinds
    )
    if not native_status:
        # A RAM Location raises the Status floor with a made-up timestamp. The game does not
        # rewrite Status.json after it, so a valid Status.json would stay rejected. With
        # Status.json as the status source, the Journal alone supplies Location.
        snapshot_events -= {'Location'}
    if native_status or snapshot_events:
        # Native RAM samples carry no game timestamp: calibrate the clock offset once from
        # Status.json / newest Journal mtime before the first RAM sample is emitted.
        seed_clock_sync_from_official_dir(clock_sync, journal_dir)
    if snapshot_events:
        drain = provider.drain_data_flow_events
        if len(snapshot_events) < len(_SNAPSHOT_EVENT_BY_KIND):
            drain = _drain_only(drain, snapshot_events)
        # Real-time JournalTailer plus always-on RAM snapshots of the native kinds.
        journal_reader = HybridEventFlowReader(
            journal_reader,
            drain,
            executable_path=executable_path,
            clock_sync=clock_sync,
        )
    if native_status:
        status_reader: Any = NativeStatusFlowReader(
            provider.latest_native_status_dict,
            executable_path=executable_path,
            clock_sync=clock_sync,
            enrichment_provider=status_enrichment,
        )
    else:
        status_reader = StatusReader(journal_dir / 'Status.json')
        if callable(getattr(status_reader, 'set_clock_sync', None)):
            status_reader.set_clock_sync(clock_sync)
    companions = [
        (
            name,
            NativeCompanionFlowReader(latest_data_flow_snapshot, kind=name)
            if kind in native_kinds
            else CompanionJsonReader(journal_dir / file_name, expected_event=expected_event),
        )
        for name, kind, file_name, expected_event in _COMPANIONS
    ]
    return [('journal', journal_reader), ('status', status_reader)], companions


__all__ = ['select_official_readers']
