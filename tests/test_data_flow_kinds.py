"""Per-kind native data-flow support: table mapping, reader choice and mixed RAM/file mode."""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from elite_access.official_data import CompanionJsonReader, JournalTailer, OfficialClockSync, StatusReader
from elite_access.runtime import official_readers
from elite_access.runtime.native_data_readers import (
    HybridEventFlowReader,
    NativeCompanionFlowReader,
    NativeStatusFlowReader,
)
from native.hubs.scaleform.constants import BUILD_ID
from native.core.build_profiles import _LEGACY_CARGO_BAY_OFFSETS_BY_BUILD, resolve_cargo_bay_offsets
from native.hubs.build_support import (
    DATA_FLOW_KINDS,
    HUB_BACKED_KINDS,
    is_native_data_flow_build_supported,
    native_data_flow_kinds,
)
from native.hubs.data_flow import (
    KNOWN_DATA_FLOW_POOLS_BY_BUILD,
    KNOWN_LOADOUT_POOLS_BY_BUILD,
    KNOWN_MISSION_POOLS_BY_BUILD,
    KNOWN_ROUTE_POOLS_BY_BUILD,
    DataFlowEvent,
    DataFlowHub,
)
from native.core.profile_resolvers import _MM_IF_VT_BY_BUILD
from native.hubs.data_flow.route_reader import ROUTE_SENTINEL_OFFSET_BY_BUILD
from native.hubs.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD
from native.core.status import KNOWN_STATUS_PROFILES_BY_BUILD

FAKE_BUILD = 'f' * 64
TABLES = {
    'status': KNOWN_STATUS_PROFILES_BY_BUILD,
    'ship': KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
    'entity': KNOWN_DATA_FLOW_POOLS_BY_BUILD,
    'loadout': KNOWN_LOADOUT_POOLS_BY_BUILD,
    'module_vt': _MM_IF_VT_BY_BUILD,
    'missions': KNOWN_MISSION_POOLS_BY_BUILD,
    'route': KNOWN_ROUTE_POOLS_BY_BUILD,
    'route_sentinel': ROUTE_SENTINEL_OFFSET_BY_BUILD,
    # FAKE_BUILD has no BuildProfile, so the resolver falls back to this table.
    'cargo_offsets': _LEGACY_CARGO_BAY_OFFSETS_BY_BUILD,
}


def _ported(*names: str) -> ExitStack:
    """Give FAKE_BUILD the named tables, copied from the current build."""
    stack = ExitStack()
    for name in names:
        table = TABLES[name]
        if name == 'cargo_offsets':
            value = resolve_cargo_bay_offsets(BUILD_ID)
        else:
            value = table[BUILD_ID]
        stack.enter_context(patch.dict(table, {FAKE_BUILD: value}))
    return stack


def _select(kinds: frozenset[str], jdir: Path, events: list | None = None, *, clock_sync=None):
    pending = list(events or [])

    def _drain():
        out = list(pending)
        pending.clear()
        return out

    provider = SimpleNamespace(drain_data_flow_events=_drain, latest_native_status_dict=lambda: None)
    readers, companions = official_readers.select_official_readers(
        kinds,
        journal_dir=jdir,
        clock_sync=clock_sync or OfficialClockSync(),
        provider=provider,
        executable_path=Path(__file__).resolve(),
        latest_data_flow_snapshot=lambda: None,
        status_enrichment=lambda: None,
    )
    return dict(readers), dict(companions)


def _sources(samples) -> list[tuple[str, bool]]:
    """(event name, came from game memory) for each sample, in order."""
    return [
        (s.payload['event'], s.origin.continuity_reason == 'native_data_flow_hub') for s in samples
    ]


class NativeDataFlowKindsTests(unittest.TestCase):
    def test_current_build_has_every_kind_and_unknown_build_has_none(self):
        self.assertEqual(native_data_flow_kinds(BUILD_ID), DATA_FLOW_KINDS)
        self.assertTrue(is_native_data_flow_build_supported(BUILD_ID))
        for bad in (FAKE_BUILD, '', None):
            self.assertEqual(native_data_flow_kinds(bad), frozenset())
            self.assertFalse(is_native_data_flow_build_supported(bad))

    def test_each_kind_follows_only_its_own_tables(self):
        cases = (
            (('status', 'ship'), {'status'}),
            (('status',), set()),
            # NavRoute needs the route pools and the verified route sentinel offset.
            (('route',), set()),
            (('route_sentinel',), set()),
            (('route', 'route_sentinel'), {'nav_route'}),
            (('missions',), {'missions'}),
            # Cargo needs native status (to find the player's ship) and the cargo bay offsets.
            (('loadout',), set()),
            (('loadout', 'ship'), set()),
            (('loadout', 'cargo_offsets'), set()),
            (('loadout', 'ship', 'cargo_offsets'), set()),
            (('loadout', 'ship', 'cargo_offsets', 'status'), {'status', 'cargo'}),
            (('loadout', 'module_vt'), {'modules_info'}),
            # Loadout needs native status for the same reason.
            (('loadout', 'module_vt', 'entity', 'ship'), {'modules_info'}),
            (('loadout', 'module_vt', 'entity', 'ship', 'status'), {'status', 'modules_info', 'loadout', 'location'}),
            (
                ('loadout', 'module_vt', 'entity', 'ship', 'cargo_offsets', 'status'),
                {'status', 'cargo', 'modules_info', 'loadout', 'location'},
            ),
            # RAM Location is used only with native status, so the status profile alone is not enough.
            (('entity', 'status'), set()),
            (('entity', 'status', 'ship'), {'status', 'location'}),
        )
        for names, expected in cases:
            with self.subTest(tables=names), _ported(*names):
                self.assertEqual(native_data_flow_kinds(FAKE_BUILD), frozenset(expected))
                self.assertFalse(is_native_data_flow_build_supported(FAKE_BUILD))

    def test_one_missing_table_turns_off_only_its_kinds(self):
        every = tuple(TABLES)
        cases = (
            ('route', {'nav_route'}),
            ('route_sentinel', {'nav_route'}),
            ('missions', {'missions'}),
            ('module_vt', {'modules_info', 'loadout'}),
            ('entity', {'loadout', 'location'}),
            ('ship', {'status', 'cargo', 'loadout', 'location'}),
            ('status', {'status', 'cargo', 'loadout', 'location'}),
            ('cargo_offsets', {'cargo'}),
        )
        for missing, off in cases:
            with self.subTest(missing=missing), _ported(*(n for n in every if n != missing)):
                self.assertEqual(native_data_flow_kinds(FAKE_BUILD), DATA_FLOW_KINDS - off)
        with _ported(*every):
            self.assertTrue(is_native_data_flow_build_supported(FAKE_BUILD))

    def test_status_profile_set_to_none_fails_closed(self):
        # NativeStatusBridge treats a None profile as unsupported, so status and location are off.
        with _ported('ship', 'entity'), patch.dict(KNOWN_STATUS_PROFILES_BY_BUILD, {FAKE_BUILD: None}):
            self.assertEqual(native_data_flow_kinds(FAKE_BUILD), frozenset())
        with _ported('ship', 'entity', 'status'):
            self.assertEqual(native_data_flow_kinds(FAKE_BUILD), frozenset({'status', 'location'}))

    def test_status_without_verified_offsets_fails_closed(self):
        # NativeStatusBridge._resolve also requires resolve_status_manager_offsets(build_id).
        with _ported('ship', 'entity', 'status'):
            with patch('native.hubs.build_support.resolve_status_manager_offsets', return_value=None):
                self.assertEqual(native_data_flow_kinds(FAKE_BUILD), frozenset())
            self.assertEqual(native_data_flow_kinds(FAKE_BUILD), frozenset({'status', 'location'}))

    def test_cargo_and_modules_each_need_their_own_component_pool(self):
        specs = {sp.name: sp for sp in KNOWN_LOADOUT_POOLS_BY_BUILD[BUILD_ID]}
        cases = (
            ('CargoBayComponent', {'status', 'cargo'}),
            ('CockpitDataComponent', {'status', 'modules_info'}),
        )
        for name, expected in cases:
            with self.subTest(component=name), _ported('module_vt', 'ship', 'cargo_offsets', 'status'), \
                    patch.dict(KNOWN_LOADOUT_POOLS_BY_BUILD, {FAKE_BUILD: (specs[name],)}):
                self.assertEqual(native_data_flow_kinds(FAKE_BUILD), frozenset(expected))
        # The RAM Loadout event needs the module list, so the cargo pool alone does not turn it on.
        with _ported('module_vt', 'entity', 'ship', 'cargo_offsets', 'status'), \
                patch.dict(KNOWN_LOADOUT_POOLS_BY_BUILD, {FAKE_BUILD: (specs['CargoBayComponent'],)}):
            self.assertEqual(native_data_flow_kinds(FAKE_BUILD), frozenset({'status', 'cargo', 'location'}))


class SelectOfficialReadersTests(unittest.TestCase):
    def test_reader_class_is_chosen_per_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp)
            readers, comps = _select(frozenset(), jdir)
            self.assertIsInstance(readers['journal'], JournalTailer)
            self.assertIsInstance(readers['status'], StatusReader)
            for name in ('Cargo', 'NavRoute', 'ModulesInfo'):
                self.assertIsInstance(comps[name], CompanionJsonReader)

            readers, comps = _select(DATA_FLOW_KINDS, jdir)
            self.assertIsInstance(readers['journal'], HybridEventFlowReader)
            self.assertIsInstance(readers['status'], NativeStatusFlowReader)
            for name in ('Cargo', 'NavRoute', 'ModulesInfo'):
                self.assertIsInstance(comps[name], NativeCompanionFlowReader)

            readers, comps = _select(frozenset({'status'}), jdir)
            self.assertIsInstance(readers['journal'], JournalTailer)
            self.assertIsInstance(readers['status'], NativeStatusFlowReader)
            self.assertIsInstance(comps['Cargo'], CompanionJsonReader)

            readers, comps = _select(DATA_FLOW_KINDS - {'nav_route', 'status'}, jdir)
            self.assertIsInstance(readers['journal'], HybridEventFlowReader)
            self.assertIsInstance(readers['status'], StatusReader)
            self.assertIsInstance(comps['Cargo'], NativeCompanionFlowReader)
            self.assertIsInstance(comps['NavRoute'], CompanionJsonReader)
            self.assertIsInstance(comps['ModulesInfo'], NativeCompanionFlowReader)

            readers, _comps = _select(frozenset({'missions'}), jdir)
            self.assertIsInstance(readers['journal'], HybridEventFlowReader)
            self.assertIsInstance(readers['status'], StatusReader)

    def test_clock_is_seeded_only_when_a_ram_sample_can_be_emitted(self):
        cases = (
            (frozenset(), 0),
            (frozenset({'cargo', 'nav_route', 'modules_info'}), 0),
            (frozenset({'status'}), 1),
            (frozenset({'location'}), 0),
            (frozenset({'missions'}), 1),
            (DATA_FLOW_KINDS, 1),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for kinds, calls in cases:
                with self.subTest(kinds=sorted(kinds)), \
                        patch.object(official_readers, 'seed_clock_sync_from_official_dir') as seed:
                    _select(kinds, Path(tmp))
                    self.assertEqual(seed.call_count, calls)

    def test_mixed_mode_emits_each_snapshot_once_from_its_own_source(self):
        ram = [
            DataFlowEvent('Loadout', 'inventory_modules', {'event': 'Loadout', 'Ship': 'cobramkiii'}, 1.0),
            DataFlowEvent('Location', 'location_route', {'event': 'Location', 'StarSystem': 'Dromi'}, 1.0),
            DataFlowEvent('Missions', 'missions', {'event': 'Missions', 'Active': []}, 1.0),
        ]
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp)
            jfile = jdir / 'Journal.2026-12-09T000000.01.log'
            jfile.write_text('', encoding='utf-8')

            # Missions is not native: its RAM snapshot is dropped, the Journal line is kept.
            readers, _c = _select(DATA_FLOW_KINDS - {'missions'}, jdir, ram)
            hybrid = readers['journal']
            self.assertEqual(_sources(hybrid.poll_samples()), [('Loadout', True), ('Location', True)])
            with jfile.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps({'timestamp': stamp, 'event': 'Missions', 'Active': []}) + '\n')
            self.assertEqual(_sources(hybrid.poll_samples()), [('Missions', False)])

            # Only Missions is native: Loadout and Location come from the Journal alone.
            readers, _c = _select(frozenset({'missions'}), jdir, ram)
            hybrid = readers['journal']
            self.assertEqual(_sources(hybrid.poll_samples()), [('Missions', True)])
            with jfile.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps({'timestamp': stamp, 'event': 'Loadout', 'Ship': 'sidewinder'}) + '\n')
            self.assertEqual(_sources(hybrid.poll_samples()), [('Loadout', False)])

            # Every snapshot kind native: all three RAM snapshots pass through.
            readers, _c = _select(DATA_FLOW_KINDS, jdir, ram)
            self.assertEqual(
                _sources(readers['journal'].poll_samples()),
                [('Loadout', True), ('Location', True), ('Missions', True)],
            )


    def test_ram_location_is_left_to_the_journal_when_status_comes_from_the_file(self):
        ram = [
            DataFlowEvent('Location', 'location_route', {'event': 'Location', 'StarSystem': 'Dromi'}, 1.0),
            DataFlowEvent('Missions', 'missions', {'event': 'Missions', 'Active': []}, 1.0),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp)
            # Status.json is the status source: a RAM Location would raise the Status floor
            # with a made-up timestamp and the game would not rewrite Status.json after it.
            clock_sync = OfficialClockSync()
            readers, _c = _select(DATA_FLOW_KINDS - {'status'}, jdir, list(ram), clock_sync=clock_sync)
            self.assertIsInstance(readers['status'], StatusReader)
            self.assertEqual(_sources(readers['journal'].poll_samples()), [('Missions', True)])
            self.assertIsNone(clock_sync.status_floor())

            # Only Location is native and Status is a file: no RAM sample at all, so plain Journal.
            with patch.object(official_readers, 'seed_clock_sync_from_official_dir') as seed:
                readers, _c = _select(frozenset({'location'}), jdir, list(ram))
            self.assertIsInstance(readers['journal'], JournalTailer)
            self.assertEqual(seed.call_count, 0)

            # Native status stamps itself past the floor, so RAM Location stays on.
            clock_sync = OfficialClockSync()
            readers, _c = _select(frozenset({'status', 'location'}), jdir, list(ram), clock_sync=clock_sync)
            self.assertEqual(_sources(readers['journal'].poll_samples()), [('Location', True)])
            self.assertIsNotNone(clock_sync.status_floor())


class _UntouchableSession:
    """A session whose memory must not be read: it has no read methods at all."""

    build_id = FAKE_BUILD
    module_base = 0x7FF600000000
    game = {'pid': 1, 'creation': '1'}


class HubSubReaderGateTests(unittest.TestCase):
    def test_sub_readers_without_their_table_return_none_without_reading(self):
        hub = DataFlowHub()
        session = _UntouchableSession()
        game = dict(session.game)
        self.assertEqual(native_data_flow_kinds(FAKE_BUILD) & HUB_BACKED_KINDS, frozenset())
        self.assertIsNone(hub.entity_reader.read_in_packet(session, game, build_id=FAKE_BUILD))
        self.assertIsNone(hub.loadout_reader.read_fitted_modules_in_packet(session, game, build_id=FAKE_BUILD))
        self.assertIsNone(hub.loadout_reader.read_cargo_items_in_packet(
            session, game, build_id=FAKE_BUILD, player_ship_entity=None,
        ))
        self.assertIsNone(hub.mission_reader.read_in_packet(session, game, build_id=FAKE_BUILD))
        self.assertIsNone(hub.route_reader.read_in_packet(session, game, build_id=FAKE_BUILD))
        # One ported table does not turn on the other sub-readers.
        with _ported('route'):
            self.assertIsNone(hub.mission_reader.read_in_packet(session, game, build_id=FAKE_BUILD))
            self.assertIsNone(hub.loadout_reader.read_cargo_items_in_packet(
                session, game, build_id=FAKE_BUILD, player_ship_entity=None,
            ))
        # The module list needs its vtable as well as the loadout pools.
        with _ported('loadout'):
            self.assertIsNone(hub.loadout_reader.read_fitted_modules_in_packet(session, game, build_id=FAKE_BUILD))


if __name__ == '__main__':
    unittest.main()
