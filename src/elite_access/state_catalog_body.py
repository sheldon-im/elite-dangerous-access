"""Cohesive Journal and Status ``location.body`` reconciliation helpers for ``StateCatalog``."""
from __future__ import annotations

from typing import Any, Callable

from .state_catalog_helpers import _parse_ts, _text

_PLANET_BODY_TYPES = frozenset({'planet', 'landableplanet', 'surface'})


def _is_planet_body_type(raw_type: Any) -> bool:
    return isinstance(raw_type, str) and raw_type.strip().casefold() in _PLANET_BODY_TYPES


def _status_body_has_lat_long(values: dict[str, dict[str, Any]], status_ev: Any) -> bool:
    pos_ev = values.get('position.altitude_mean_radius', {}).get('status')
    return (
        pos_ev is not None
        and pos_ev.value is not None
        and not pos_ev.invalidated
        and pos_ev.source_timestamp == status_ev.source_timestamp
    )


def _status_is_newer(existing_status: Any, event_ts: str) -> bool:
    return (
        existing_status is not None
        and existing_status.value is not None
        and not existing_status.invalidated
        and _parse_ts(existing_status.source_timestamp) > _parse_ts(event_ts)
    )


def apply_status_location_body(
    values: dict[str, dict[str, Any]],
    data: dict[str, Any],
    source_time: str,
    put: Callable[[str, Any], None],
) -> None:
    """Apply ``Status.BodyName`` while keeping valid or newer Journal ``location.body`` intact."""
    existing_journal = values.get('location.body', {}).get('journal')
    if (
        existing_journal is not None
        and not existing_journal.invalidated
        and _parse_ts(source_time) < _parse_ts(existing_journal.source_timestamp)
    ):
        return

    body_name = _text(data.get('BodyName'))
    if body_name is not None:
        put('location.body', body_name)
        values.get('location.body', {}).pop('journal', None)
        return

    has_active_journal_entry = (
        existing_journal is not None
        and not existing_journal.invalidated
    )
    if has_active_journal_entry:
        values.get('location.body', {}).pop('status', None)
    else:
        put('location.body', None)


def apply_journal_location_body(
    values: dict[str, dict[str, Any]],
    event: str,
    data: dict[str, Any],
    updates: dict[str, Any],
    journal_context: str | None,
) -> str | None:
    """Apply Journal ``location.body`` updates and pop stale ``status`` evidence."""
    ts = data['timestamp']
    existing_status = values.get('location.body', {}).get('status')

    if event in {'LoadGame', 'Died', 'Resurrect'}:
        if (
            existing_status is None
            or existing_status.invalidated
            or _parse_ts(ts) >= _parse_ts(existing_status.source_timestamp)
        ):
            values.get('location.body', {}).pop('status', None)
            updates['location.body'] = None
        return journal_context

    if event == 'ApproachBody':
        body = _text(data.get('Body'))
        if body:
            journal_context = 'ship'
            if not _status_is_newer(existing_status, ts):
                updates['location.body'] = body
                values.get('location.body', {}).pop('status', None)
        return journal_context

    if event == 'LeaveBody':
        journal_context = 'ship'
        status_is_newer_surface = (
            _status_is_newer(existing_status, ts)
            and _status_body_has_lat_long(values, existing_status)
        )
        if not status_is_newer_surface:
            values.get('location.body', {}).pop('status', None)
            updates['location.body'] = None
        return journal_context

    if event == 'Location':
        loc_body = _text(data.get('Body')) if _is_planet_body_type(data.get('BodyType')) else None
        if not _status_is_newer(existing_status, ts):
            updates['location.body'] = loc_body
            values.get('location.body', {}).pop('status', None)
        return journal_context

    if event in {'FSDJump', 'CarrierJump'}:
        jump_body = (
            _text(data.get('Body'))
            if (data.get('Docked') is True and _is_planet_body_type(data.get('BodyType')))
            else None
        )
        if not _status_is_newer(existing_status, ts):
            updates['location.body'] = jump_body
            values.get('location.body', {}).pop('status', None)
        return journal_context

    if event == 'StartJump' and data.get('JumpType') == 'Hyperspace':
        if not _status_is_newer(existing_status, ts):
            updates['location.body'] = None
            values.get('location.body', {}).pop('status', None)
        return journal_context

    return journal_context
