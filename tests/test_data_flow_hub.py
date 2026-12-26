"""Offline unit tests for DataFlowHub, ShipStateHub zero-frame guard, and native-only runtime readers."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest

from elite_access.official_ingress import ordered_official_batch
from elite_access.runtime.native_data_readers import (
    NativeCompanionFlowReader,
    NativeEventFlowReader,
    NativeStatusFlowReader,
    is_transient_zero_status_dict,
)
from native.data_flow import DataFlowHub
from native.data_flow.datastore_views import parse_clean_text, parse_token_int
from native.status_bridge import LiveStatusSnapshot


def _status_snap(
    *,
    flags: int = 150994952,
    pips: tuple[int, int, int] = (4, 4, 4),
    balance: int = 790702,
    fuel_main: float = 15.59,
    fuel_reservoir: float = 0.35,
    cargo: float = 0.0,
    gui_focus: int = 0,
) -> LiveStatusSnapshot:
    return LiveStatusSnapshot(
        flags=flags,
        flags2=0,
        fire_group=0,
        pips=pips,
        gui_focus=gui_focus,
        balance=balance,
        fuel_main=fuel_main,
        fuel_reservoir=fuel_reservoir,
        cargo=cargo,
        latitude=None,
        longitude=None,
        heading=0,
        altitude=0,
        planet_radius=0.0,
        legal_state='Clean',
        disk_throttle_elapsed_s=0.1,
        dirty=False,
        status_mgr_addr=0x2162BBD0080,
    )


class _FakeDataStoreBridge:
    def __init__(self, trees: dict[str, dict]) -> None:
        self.trees = trees
        self.invalidated = 0

    def invalidate(self) -> None:
        self.invalidated += 1

    def list_root_contexts(self, _session, _game):
        return list(self.trees.keys())

    def read_subtree(self, _session, _game, root_name: str, max_depth: int = 3):
        del max_depth
        return self.trees.get(root_name)


class _FakeStatusBridge:
    def __init__(self, snap: LiveStatusSnapshot | None, subs: dict[str, int] | None = None) -> None:
        self.snap = snap
        self.subs = subs or {'player_manager': 0x21629BCF4D8, 'defence_system': 0x2162BA40148}
        self.invalidated = 0

    def invalidate(self) -> None:
        self.invalidated += 1

    def read_snapshot(self, _session, _game):
        return self.snap

    def read_etds_subsystems(self, _session, _game):
        return dict(self.subs)


class _FakeWatchSession:
    def __init__(self, build_id: str = 'build-test') -> None:
        self.build_id = build_id
        self.module_base = 0x7FF6857D0000
        self.closed = False
        self.connection_failed = False
        self.packet_id = None
        self.game = {'pid': 1234, 'creation': '100'}

    def begin(self, _max_cmds: int, _max_ms: int, fast: bool = False) -> None:
        del fast
        self.packet_id = 1

    def end_retry(self):
        self.packet_id = None
        return {'validated': True}

    def discard(self) -> None:
        self.packet_id = None


class ZeroFrameGuardTests(unittest.TestCase):
    def test_transient_zero_frame_detected_and_real_flight_preserved(self) -> None:
        # Exact 11:33:50.620 live SupercruiseExit transition zero frame -> MUST be flagged.
        zero_snap = _status_snap(flags=16777216, pips=(0, 0, 0), balance=0, fuel_main=0.0, fuel_reservoir=0.0)
        self.assertTrue(zero_snap.is_transient_zero_frame)
        self.assertTrue(is_transient_zero_status_dict(zero_snap.to_status_dict()))

        # Normal flight frame 240ms later -> valid.
        ok_snap = _status_snap(flags=150994952, pips=(4, 4, 4), balance=671777, fuel_main=15.59, fuel_reservoir=0.35)
        self.assertFalse(ok_snap.is_transient_zero_frame)
        self.assertFalse(is_transient_zero_status_dict(ok_snap.to_status_dict()))

        # Real empty main tank (still has distributor pips + reservoir fuel) -> MUST NOT be suppressed!
        real_empty = _status_snap(flags=150994952, pips=(4, 4, 4), balance=671777, fuel_main=0.0, fuel_reservoir=0.20)
        self.assertFalse(real_empty.is_transient_zero_frame)
        self.assertFalse(is_transient_zero_status_dict(real_empty.to_status_dict()))

        # Docked ship -> not flagged as mid-spawn flight zero frame.
        docked_snap = _status_snap(flags=(1 << 24) | 1, pips=(0, 0, 0), balance=0, fuel_main=0.0, fuel_reservoir=0.0)
        self.assertFalse(docked_snap.is_transient_zero_frame)


class DataFlowHubTests(unittest.TestCase):
    def test_token_parsers_clean_raw_frontier_placeholders(self) -> None:
        self.assertEqual(parse_token_int('$PRICE:#value=790702;'), 790702)
        self.assertEqual(parse_token_int('$PowerContact_PP2_PopUp_Merits:#value=120;'), 120)
        self.assertEqual(parse_clean_text('$MissionUtil_Categories_StarportServices_Combat;'), '')
        self.assertEqual(
            parse_clean_text('Jump LIGHT_YEAR_DISTANCE_NO_SYMBOL$LIGHT_YEAR_SYMBOL; Dromi'),
            'Jump Dromi',
        )

    def test_data_flow_hub_queries_all_domains_retains_mounted_roots_and_emits_deltas(self) -> None:
        ds = _FakeDataStoreBridge({
            'gameState': {'isOnline': True, 'isSupercruise': True, 'platform': 'PC'},
            'PlayerData': {
                'commanderName': 'SHELDON IM',
                'balanceStr': '$PRICE:#value=790702;',
                'arxValue': 239,
                'totalMerits': '$PowerContact_PP2_PopUp_Merits:#value=15;',
                'CommodityList': [{'name': 'gold', 'localisedName': 'Gold', 'count': 4, 'stolen': 0}],
            },
            'Spaceship': {
                'Modules': [
                    {'slot': 'FrameShiftDrive', 'item': 'int_hyperdrive_size4_class5', 'localisedName': '4A FSD', 'health': 0.95, 'on': True},
                ],
            },
            'GalaxyMap': {
                'currentMarker': {'name': 'Dromi'},
                'RouteTracker': {
                    'hops': [
                        {'StarSystem': 'Dromi', 'StarClass': 'G'},
                        {'StarSystem': 'Matet', 'StarClass': 'K', 'Distance': 6.4},
                    ],
                },
            },
            'MissionBoard': {
                'Missions': [{'missionId': 'm1', 'name': 'Courier to Matet', 'destinationSystem': 'Matet', 'reward': 25000}],
                'CompleteMissions': [],
            },
            'StarportMenu': {
                'header': {'stationName': 'Mawson Dock', 'starSystem': 'Dromi'},
                'locationType': 'Coriolis',
            },
        })
        st_bridge = _FakeStatusBridge(_status_snap(flags=(1 << 24) | (1 << 4), balance=790702))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=st_bridge)
        sess = _FakeWatchSession()
        game = {'pid': 1234, 'creation': '100', 'build_id': 'build-test'}
        ship_snap = SimpleNamespace(
            cargo=SimpleNamespace(used=4, capacity=28, mass_tonnes=4.0),
            nav_target=SimpleNamespace(target_name='Mawson Dock', target_system='Dromi', body_address=12),
            ship_computer=SimpleNamespace(recent_messages=('Welcome',), new_log_entries=('Destination lock engaged',)),
        )

        snap1 = hub.read_snapshot(sess, game, ship_snapshot=ship_snap, now_mono=10.0)
        self.assertIsNotNone(snap1)
        self.assertEqual(snap1.query('commander').commander_name, 'SHELDON IM')
        self.assertEqual(snap1.query('commander').credits, 790702)
        self.assertEqual(snap1.query('commander').arx, 239)
        self.assertEqual(snap1.query('location_route').star_system, 'Dromi')
        self.assertEqual(snap1.query('location_route').route_destination, 'Matet')
        self.assertEqual(snap1.query('inventory_modules').cargo_used, 4)
        self.assertEqual(len(snap1.query('inventory_modules').modules), 1)
        self.assertEqual(snap1.query('missions').active_count, 1)
        self.assertEqual(snap1.etds_subsystem_count, 2)
        self.assertEqual(snap1.to_cargo_dict()['Count'], 4)
        self.assertEqual(len(snap1.to_nav_route_dict()['Route']), 2)
        self.assertEqual(len(snap1.to_modules_info_dict()['Modules']), 1)

        # Transition: Supercruise -> Normal space + Docked + Credits increased, while UI-only
        # roots (/Spaceship, /MissionBoard, /GalaxyMap) temporarily unmount -> cached data retained
        # and native state-delta events emitted cleanly without Journal!
        ds.trees = {
            'gameState': {'isOnline': True, 'isSupercruise': False, 'platform': 'PC'},
            'PlayerData': {'commanderName': 'SHELDON IM', 'balanceStr': '$PRICE:#value=815702;', 'arxValue': 239},
        }
        st_bridge.snap = _status_snap(flags=(1 << 24) | 1, balance=815702)
        snap2 = hub.read_snapshot(sess, game, ship_snapshot=ship_snap, now_mono=12.0)
        self.assertIsNotNone(snap2)
        self.assertEqual(len(snap2.query('inventory_modules').modules), 1)
        self.assertEqual(snap2.query('missions').active_count, 1)
        self.assertEqual(snap2.query('commander').credits, 815702)

        events = hub.drain_events()
        kinds = [e.kind for e in events]
        self.assertIn('Docked', kinds)
        self.assertIn('CreditsChanged', kinds)
        self.assertIn('ShipMessage', kinds)

    def test_native_readers_emit_valid_official_samples_and_drop_zero_frames(self) -> None:
        exe = r'C:\Fake\EliteDangerous64.exe'
        fixed_dt = datetime(2026, 12, 9, 3, 0, 0, tzinfo=timezone.utc)
        ticks = iter(range(1000, 20000, 10))
        cur_status = {'val': _status_snap(flags=16777216, pips=(0, 0, 0), balance=0, fuel_main=0.0, fuel_reservoir=0.0).to_status_dict()}

        st_reader = NativeStatusFlowReader(
            lambda: cur_status['val'],
            executable_path=exe,
            clock=lambda: fixed_dt,
            monotonic_ns=lambda: next(ticks),
        )
        # Transient zero frame MUST be dropped (0 samples emitted).
        self.assertEqual(st_reader.poll_samples(), [])
        self.assertEqual(st_reader._zero_frame_drops, 1)

        # Valid status emits 1 OfficialSample that passes ordered_official_batch validation.
        cur_status['val'] = _status_snap(flags=150994952, pips=(4, 4, 4), balance=790702).to_status_dict()
        samples = st_reader.poll_samples()
        self.assertEqual(len(samples), 1)
        batch = ordered_official_batch(samples, st_reader.drain_diagnostics(), source='status', reader_run_id=st_reader.reader_run_id)
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch[0][1].origin.identity_method, 'native_ram_hub')
        # Unchanged status emits nothing on next poll.
        self.assertEqual(st_reader.poll_samples(), [])

        # NativeEventFlowReader converts DataFlowHub transitions into valid journal-channel samples.
        pending_evs = [
            SimpleNamespace(kind='Docked', payload={'event': 'Docked', 'StarSystem': 'Dromi', 'StationName': 'Mawson Dock'}),
            SimpleNamespace(kind='CreditsChanged', payload={'delta': 25000}),  # non-journal internal delta ignored
        ]
        ev_reader = NativeEventFlowReader(
            lambda: pending_evs[:] if not pending_evs.clear() else [],
            executable_path=exe,
            clock=lambda: fixed_dt,
            monotonic_ns=lambda: next(ticks),
        )
        # Re-populate for clean drain lambda.
        q = [
            SimpleNamespace(kind='Docked', payload={'event': 'Docked', 'StarSystem': 'Dromi', 'StationName': 'Mawson Dock'}),
            SimpleNamespace(kind='CreditsChanged', payload={'delta': 25000}),
        ]
        ev_reader = NativeEventFlowReader(
            lambda: [q.pop(0) for _ in range(len(q))],
            executable_path=exe,
            clock=lambda: fixed_dt,
            monotonic_ns=lambda: next(ticks),
        )
        ev_samples = ev_reader.poll_samples()
        self.assertEqual(len(ev_samples), 1)
        ev_batch = ordered_official_batch(ev_samples, ev_reader.drain_diagnostics(), source='journal', reader_run_id=ev_reader.reader_run_id)
        self.assertEqual(ev_batch[0][1].payload['event'], 'Docked')

        # NativeCompanionFlowReader projects Cargo / NavRoute / ModulesInfo with dedup.
        hub_snap = SimpleNamespace(
            to_cargo_dict=lambda: {'event': 'Cargo', 'Vessel': 'Ship', 'Count': 2, 'Inventory': []},
            to_nav_route_dict=lambda: {'event': 'NavRoute', 'Route': [{'StarSystem': 'Matet'}]},
            to_modules_info_dict=lambda: {'event': 'ModuleInfo', 'Modules': []},
        )
        comp = NativeCompanionFlowReader(lambda: hub_snap, kind='Cargo')
        first = comp.poll_snapshot()
        self.assertIsNotNone(first)
        self.assertEqual(first.payload['Count'], 2)
        self.assertIsNone(comp.poll_snapshot())
        self.assertEqual(comp.latest().payload['Count'], 2)

    def test_entity_readers_and_always_on_bootstrap_events(self):
        from native.data_flow.entity_readers import (
            NativeEntityContext,
            clean_named_token,
            parse_localplayer_ship_signature,
            parse_station_market_id,
        )
        from native.ship_state.views import (
            ShipCargoView,
            ShipDefenceView,
            ShipFuelView,
            ShipIdentityView,
            ShipStateSnapshot,
        )

        self.assertEqual(parse_station_market_id('station:128932277'), 128932277)
        self.assertIsNone(parse_station_market_id('invalid'))
        self.assertEqual(
            parse_localplayer_ship_signature('localplayer_ship:SHELDON IM:cobramkiii-normal:1213084977515'),
            ('SHELDON IM', 'cobramkiii'),
        )
        self.assertEqual(clean_named_token('$government_Corporate;'), 'Corporate')
        self.assertEqual(clean_named_token('$economy_HighTech;'), 'HighTech')
        self.assertEqual(clean_named_token('$CORIOLIS_NAME;'), 'Coriolis')

        class _StubEntityReader:
            def __init__(self, ctx):
                self.ctx = ctx

            def invalidate(self):
                pass

            def read_in_packet(self, session, game, *, build_id):
                return self.ctx

        ent_ctx = NativeEntityContext(
            commander_name='SHELDON IM',
            star_system='Dromi',
            station_name='Mawson Dock',
            station_type='Coriolis',
            station_faction="Pilots' Federation Administration",
            station_government='Corporate',
            station_economy='HighTech',
            station_market_id=128932277,
            ship_type='cobramkiii',
            active_pools=('CockpitServicesActivity', 'PlayerManager'),
        )
        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}})
        sb = _FakeStatusBridge(
            _status_snap(flags=(1 << 24) | 1, balance=790702),
            subs={'defence_system': 0x200001000},
        )
        hub = DataFlowHub(
            datastore_bridge=ds,
            status_bridge=sb,
            entity_reader=_StubEntityReader(ent_ctx),
        )
        sess = _FakeWatchSession()
        game = {'pid': 99, 'creation': '1', 'build_id': 'test-build'}
        ship_snap = ShipStateSnapshot(
            fuel=ShipFuelView(16.0, 16.0, 0.49, 0.49, 0.0),
            cargo=ShipCargoView(0, 28, 0.0),
            defence=ShipDefenceView(hull_ratio=1.0, hull_max=120.0, shield_ratio=1.0, shield_max_mj=92.0, shields_up=True),
            identity=ShipIdentityView(ship_type='cobramkiii', ship_type_token='$cobramkiii_name;', ship_name='Cobra Mk III', ship_ident='SH-06C'),
        )

        # 1. Docked with zero Scaleform menus open: still resolves system, station, commander, ship!
        snap1 = hub.read_snapshot(sess, game, ship_snapshot=ship_snap, now_mono=10.0)
        self.assertIsNotNone(snap1)
        self.assertEqual(snap1.commander.commander_name, 'SHELDON IM')
        self.assertEqual(snap1.location_route.star_system, 'Dromi')
        self.assertEqual(snap1.location_route.station_name, 'Mawson Dock')
        self.assertEqual(snap1.location_route.station_type, 'Coriolis')
        self.assertEqual(snap1.location_route.station_market_id, 128932277)
        self.assertEqual(snap1.inventory_modules.ship_type, 'cobramkiii')
        self.assertEqual(snap1.inventory_modules.ship_name, 'Cobra Mk III')
        self.assertEqual(snap1.inventory_modules.ship_ident, 'SH-06C')
        self.assertEqual(snap1.inventory_modules.cargo_capacity, 28)
        self.assertEqual(ship_snap.to_summary_dict()['hull_percent'], 100.0)
        self.assertEqual(ship_snap.to_summary_dict()['ship_ident'], 'SH-06C')

        evs1 = hub.drain_events()
        self.assertEqual([e.kind for e in evs1], ['Loadout', 'Location'])
        self.assertEqual(evs1[0].payload['ShipName'], 'Cobra Mk III')
        self.assertEqual(evs1[0].payload['HullHealth'], 1.0)
        self.assertEqual(evs1[1].payload['StarSystem'], 'Dromi')
        self.assertEqual(evs1[1].payload['StationName'], 'Mawson Dock')

        # 2. Undocking clears stale station_name & emits Undocked with previous station name
        sb.snap = _status_snap(flags=(1 << 24), balance=790702)
        snap2 = hub.read_snapshot(sess, game, ship_snapshot=ship_snap, now_mono=11.0)
        self.assertEqual(snap2.location_route.station_name, '')
        self.assertEqual(snap2.location_route.star_system, 'Dromi')
        evs2 = hub.drain_events()
        self.assertEqual([e.kind for e in evs2], ['Undocked'])
        self.assertEqual(evs2[0].payload['StationName'], 'Mawson Dock')

        # 3. Hull drops across 80% threshold -> emits native HullDamage; repair does not re-fire
        damaged_ship = ShipStateSnapshot(
            fuel=ship_snap.fuel,
            cargo=ship_snap.cargo,
            defence=ShipDefenceView(hull_ratio=0.78, hull_max=120.0, shield_ratio=0.0, shield_max_mj=92.0, shields_up=False),
            identity=ship_snap.identity,
        )
        hub.read_snapshot(sess, game, ship_snapshot=damaged_ship, now_mono=12.0)
        evs3 = hub.drain_events()
        self.assertEqual([e.kind for e in evs3], ['HullDamage'])
        self.assertAlmostEqual(evs3[0].payload['Health'], 0.78, places=2)

        # Repair back to 100% -> silent
        hub.read_snapshot(sess, game, ship_snapshot=ship_snap, now_mono=13.0)
        self.assertEqual(hub.drain_events(), [])

    def test_state_catalog_accepts_native_loadout_location_and_hull_damage(self):
        from datetime import datetime, timezone
        from pathlib import Path
        import tempfile
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.assistive_controls import AssistiveController
        from elite_access.official_ingress import append_official_sample
        from elite_access.runtime.native_data_readers import NativeEventFlowReader
        from elite_access.trace import TraceStore

        exe = Path(__file__).resolve()
        fixed_dt = datetime.now(timezone.utc)
        ticks = iter(range(1_000_000, 10_000_000, 50_000))
        q = [
            SimpleNamespace(kind='Loadout', payload={
                'event': 'Loadout',
                'Ship': 'cobramkiii',
                'ShipName': 'Cobra Mk III',
                'Ship_Localised': 'Cobra Mk III',
                'CargoCapacity': 28,
                'FuelCapacity': {'Main': 16.0, 'Reserve': 0.49},
                'HullHealth': 1.0,
            }),
            SimpleNamespace(kind='Location', payload={
                'event': 'Location',
                'StarSystem': 'Dromi',
                'Docked': True,
                'StationName': 'Mawson Dock',
            }),
            SimpleNamespace(kind='HullDamage', payload={
                'event': 'HullDamage',
                'Health': 0.76,
                'PlayerPilot': True,
            }),
        ]
        ev_reader = NativeEventFlowReader(
            lambda: [q.pop(0) for _ in range(len(q))],
            executable_path=exe,
            clock=lambda: fixed_dt,
            monotonic_ns=lambda: next(ticks),
        )
        engine = AccessibilityEngine(live=True, expected_build_id='build-1', expected_session_id='sess-1')
        engine.bind_official_reader('journal', ev_reader.reader_run_id)
        controller = AssistiveController(engine, mode='product')
        samples = ev_reader.poll_samples()
        self.assertEqual(len(samples), 3)
        spoken_keys = []
        with tempfile.TemporaryDirectory() as tmpdir:
            store = TraceStore(Path(tmpdir), 'build-1', 'sess-1', durable=False)
            try:
                for sample in samples:
                    ev_dict = append_official_sample(
                        store.append,
                        sample,
                        source='journal',
                        reader_run_id=ev_reader.reader_run_id,
                    )
                    msgs = controller.consume_official(ev_dict, sample)
                    spoken_keys.extend(m.key for m in msgs)
            finally:
                store.close()
        # Loadout and Location bootstrap silently; only HullDamage speaks!
        self.assertEqual(spoken_keys, ['ship:hull_damage'])
        self.assertEqual(engine._catalog.read_state('ship.model').value, 'Cobra Mk III')
        self.assertEqual(engine._catalog.read_state('ship.cargo_capacity').value, 28)
        self.assertEqual(engine._catalog.read_state('location.system').value, 'Dromi')
        self.assertEqual(engine._catalog.read_state('location.station').value, 'Mawson Dock')
        self.assertAlmostEqual(engine._catalog.read_state('vehicle.hull').value, 76.0, places=1)

    def test_sca_double_speech_coalesced_while_guidance_preserved(self):
        from elite_access.protocol import SpeechMessage
        from elite_access.runtime.speech_delivery import SpeechDeliveryMixin

        class _Host(SpeechDeliveryMixin):
            def __init__(self):
                self._coalesce_last_mono = {}

        host = _Host()
        m_status = SpeechMessage(text='슈퍼크루즈 어시스트 활성화', priority=70, key='ship:sca')
        m_sc = SpeechMessage(text='Supercruise assist active', priority=55, key='sc:sc_assist')
        m_throttle = SpeechMessage(text='Supercruise assist: throttle to blue', priority=65, key='sc:sc_assist_throttle')
        kept, dropped = host._coalesce_heat_alerts([m_status, m_sc, m_throttle])
        self.assertEqual([m.key for m in kept], ['ship:sca', 'sc:sc_assist_throttle'])
        self.assertEqual(dropped, ['sc:sc_assist'])

    def test_native_fitted_modules_and_cargo_canister_readers(self):
        from native.data_flow import (
            CargoItemView,
            ModuleItemView,
            aggregate_cargo_canisters,
            is_gameplay_module_slot,
        )

        # Slot filter keeps real equipment and drops livery/rig FX
        self.assertTrue(is_gameplay_module_slot('PowerPlant'))
        self.assertTrue(is_gameplay_module_slot('FrameShiftDrive'))
        self.assertTrue(is_gameplay_module_slot('Slot07_Size1'))
        self.assertTrue(is_gameplay_module_slot('MediumHardpoint1'))
        self.assertFalse(is_gameplay_module_slot('TestLegsLR'))
        self.assertFalse(is_gameplay_module_slot('DriveUnit0'))
        self.assertFalse(is_gameplay_module_slot('PaintJob'))
        self.assertFalse(is_gameplay_module_slot('CobraMkIII_Shield'))
        self.assertFalse(is_gameplay_module_slot('HeatRadiator'))

        # Canister aggregation groups duplicates and tracks stolen counts
        agg = aggregate_cargo_canisters([
            ('gold', False),
            ('biowaste', False),
            ('gold', True),
            ('gold', False),
            ('', False),
        ])
        self.assertEqual(len(agg), 2)
        self.assertEqual(agg[0], CargoItemView(name='gold', localised_name='gold', count=3, stolen=1))
        self.assertEqual(agg[1], CargoItemView(name='biowaste', localised_name='biowaste', count=1, stolen=0))

        class _StubLoadoutReader:
            def __init__(self, mods, cargo):
                self.mods = mods
                self.cargo = cargo

            def invalidate(self):
                pass

            def read_fitted_modules_in_packet(self, session, game, *, build_id):
                return self.mods

            def read_cargo_items_in_packet(self, session, game, *, build_id, player_ship_entity=None):
                return self.cargo

        lr = _StubLoadoutReader(
            mods=(
                ModuleItemView(slot='PowerPlant', item='int_powerplant_size4_class1', localised_name='int_powerplant_size4_class1', on=True),
                ModuleItemView(slot='Slot07_Size1', item='Int_SupercruiseAssist', localised_name='Int_SupercruiseAssist', on=True),
            ),
            cargo=agg,
        )
        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}})
        sb = _FakeStatusBridge(_status_snap(flags=(1 << 24) | 1, cargo=4.0))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb, loadout_reader=lr)
        sess = _FakeWatchSession()
        game = {'pid': 10, 'creation': '1', 'build_id': 'test-build'}

        # Zero menus mounted: fitted modules and cargo items populate directly from 1-hop RAM
        snap1 = hub.read_snapshot(sess, game, now_mono=1.0)
        self.assertEqual(len(snap1.inventory_modules.modules), 2)
        self.assertEqual(snap1.inventory_modules.modules[1].item, 'Int_SupercruiseAssist')
        self.assertEqual(len(snap1.inventory_modules.cargo_items), 2)
        self.assertEqual(snap1.to_modules_info_dict()['Modules'][0]['Slot'], 'PowerPlant')
        self.assertEqual(snap1.to_cargo_dict()['Count'], 4)
        self.assertEqual(hub.status()['module_count'], 2)
        self.assertEqual(hub.status()['cargo_item_count'], 2)
        evs = hub.drain_events()
        self.assertEqual(evs[0].kind, 'Loadout')
        self.assertEqual(len(evs[0].payload['Modules']), 2)

        # Selling/ejecting all cargo clears cargo_items immediately when CargoBay reports ()
        lr.cargo = ()
        sb.snap = _status_snap(flags=(1 << 24) | 1, cargo=0.0)
        snap2 = hub.read_snapshot(sess, game, now_mono=2.0)
        self.assertEqual(snap2.inventory_modules.cargo_items, ())
        self.assertEqual(snap2.to_cargo_dict()['Count'], 0)

    def test_native_active_missions_parser_and_hub_integration(self):
        from native.data_flow import (
            MissionItemView,
            build_mission_item_from_params,
            parse_mission_param_blob,
        )

        # 1. Commodity delivery mission param blob (live verified format)
        grain_blob = (
            ':#CommodityName=$Grain_Name;:#CommodityQuantity=6'
            ':#destinationStationName=Mawson Dock:#destinationStationSystemName=Dromi'
            ':#reward=22669.000000:#missionGiverFactionContact=Bennett Roberts'
        )
        grain_params = parse_mission_param_blob(grain_blob)
        grain_item = build_mission_item_from_params(1073311234, grain_params)
        self.assertEqual(grain_item.mission_id, '1073311234')
        self.assertEqual(grain_item.name, 'Grain x6')
        self.assertEqual(grain_item.destination_system, 'Dromi')
        self.assertEqual(grain_item.destination_station, 'Mawson Dock')
        self.assertEqual(grain_item.reward, 22669)
        self.assertEqual(grain_item.faction, '')

        # 2. Assassination mission param blob (live verified format)
        pirate_blob = (
            ':#TargetType=$MissionUtil_FactionTag_PirateLord;'
            ':#minorFaction=Pilots\' Federation Administration'
            ':#factionToKill=Raven Corsairs:#pilotName1=Neill Murdoch'
            ':#Reward=26022.000000:#destinationStationName=Archias Port'
            ':#destinationStationSystemName=Sharur'
        )
        pirate_params = parse_mission_param_blob(pirate_blob)
        pirate_item = build_mission_item_from_params(1073216752, pirate_params)
        self.assertEqual(pirate_item.mission_id, '1073216752')
        self.assertEqual(pirate_item.name, 'Pirate Lord: Neill Murdoch')
        self.assertEqual(pirate_item.faction, "Pilots' Federation Administration")
        self.assertEqual(pirate_item.destination_system, 'Sharur')
        self.assertEqual(pirate_item.destination_station, 'Archias Port')
        self.assertEqual(pirate_item.reward, 26022)

        # 3. DataFlowHub integration with zero MissionBoard DataStore mounted: 1 -> 2 -> 0 missions
        class _StubMissionReader:
            def __init__(self, items: tuple[MissionItemView, ...]) -> None:
                self.items = items

            def invalidate(self) -> None:
                pass

            def read_in_packet(self, session, game, *, build_id):
                return self.items

        mr = _StubMissionReader((pirate_item,))
        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}})
        sb = _FakeStatusBridge(_status_snap(flags=(1 << 24) | 1, balance=790702))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb, mission_reader=mr)
        sess = _FakeWatchSession()
        game = {'pid': 10, 'creation': '1', 'build_id': 'test-build'}

        snap1 = hub.read_snapshot(sess, game, now_mono=1.0)
        self.assertEqual(snap1.missions.active_count, 1)
        self.assertEqual(snap1.missions.active[0].mission_id, '1073216752')
        self.assertEqual(hub.status()['active_mission_count'], 1)

        # Accepting a second mission updates immediately without opening MissionBoard
        mr.items = (pirate_item, grain_item)
        snap2 = hub.read_snapshot(sess, game, now_mono=2.0)
        self.assertEqual(snap2.missions.active_count, 2)
        self.assertEqual([m.name for m in snap2.missions.active], ['Pirate Lord: Neill Murdoch', 'Grain x6'])
        self.assertEqual(hub.status()['active_mission_count'], 2)

        # Completing / abandoning all missions clears active list immediately when reader returns ()
        mr.items = ()
        snap3 = hub.read_snapshot(sess, game, now_mono=3.0)
        self.assertEqual(snap3.missions.active_count, 0)
        self.assertEqual(snap3.missions.active, ())
        self.assertEqual(hub.status()['active_mission_count'], 0)

    def test_native_route_reader_decoders_and_hub_integration(self):
        from native.data_flow import (
            build_route_hops_from_raw,
            decode_route_star_pos,
            decode_star_class,
        )

        # 1. Verified Frontier StarClass enum mapping
        self.assertEqual(decode_star_class(4), 'G')
        self.assertEqual(decode_star_class(6), 'M')
        self.assertEqual(decode_star_class(8), 'T')
        self.assertEqual(decode_star_class(9), 'TTS')
        self.assertEqual(decode_star_class(40), 'N')
        self.assertEqual(decode_star_class(41), 'H')
        self.assertEqual(decode_star_class(42), 'SupermassiveBlackHole')
        self.assertEqual(decode_star_class(47), '')  # NoSystem filtered out
        self.assertEqual(decode_star_class(999), '')

        # 2. Sol-centered coordinate conversion + 3D jump distances (live Dromi -> Lia Fail -> Azoth)
        p0 = decode_route_star_pos(50010.40625, 40953.9375, 24146.625)
        p1 = decode_route_star_pos(50006.0, 40958.875, 24147.53125)
        p2 = decode_route_star_pos(50002.0, 40959.71875, 24147.84375)
        self.assertEqual(p0, (25.40625, -31.0625, 41.625))
        hops = build_route_hops_from_raw([
            ('Dromi', 1213084977515, p0, 4),
            ('Lia Fail', 7268292568505, p1, 6),
            ('Azoth', 40553617967984, p2, 9),
        ])
        self.assertEqual(len(hops), 3)
        self.assertIsNone(hops[0].distance_ly)
        self.assertAlmostEqual(hops[1].distance_ly, 6.68, places=2)
        self.assertAlmostEqual(hops[2].distance_ly, 4.10, places=2)
        self.assertEqual([h.star_class for h in hops], ['G', 'M', 'TTS'])

        # 3. DataFlowHub integration with zero GalaxyMap mounted + NavRouteClear update
        class _StubRouteReader:
            def __init__(self, route_hops):
                self.route_hops = route_hops

            def invalidate(self):
                pass

            def read_in_packet(self, session, game, *, build_id):
                return self.route_hops

        rr = _StubRouteReader(hops)
        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}})
        sb = _FakeStatusBridge(_status_snap(flags=(1 << 24) | 1, balance=790702))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb, route_reader=rr)
        sess = _FakeWatchSession()
        game = {'pid': 10, 'creation': '1', 'build_id': 'test-build'}

        snap1 = hub.read_snapshot(sess, game, now_mono=1.0)
        self.assertEqual(len(snap1.location_route.route_hops), 3)
        self.assertEqual(snap1.location_route.route_remaining_jumps, 2)
        self.assertEqual(snap1.location_route.route_destination, 'Azoth')
        self.assertEqual(hub.status()['route_hop_count'], 3)
        nav_dict = snap1.to_nav_route_dict()
        self.assertEqual(nav_dict['Route'][0]['SystemAddress'], 1213084977515)
        self.assertEqual(nav_dict['Route'][0]['StarPos'], [25.40625, -31.0625, 41.625])
        self.assertEqual(nav_dict['Route'][2]['StarClass'], 'TTS')

        # Clearing route immediately clears route_hops even with GalaxyMap closed
        rr.route_hops = ()
        snap2 = hub.read_snapshot(sess, game, now_mono=2.0)
        self.assertEqual(snap2.location_route.route_hops, ())
        self.assertEqual(snap2.location_route.route_remaining_jumps, 0)
        self.assertEqual(hub.status()['route_hop_count'], 0)

    def test_status_reader_unwraps_tuple_and_hub_syncs_missions_without_load_docked_spike(self):
        from pathlib import Path
        import tempfile
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.assistive_controls import AssistiveController
        from elite_access.official_ingress import append_official_sample
        from elite_access.trace import TraceStore
        from native.data_flow import MissionItemView

        # 1. NativeStatusFlowReader MUST unwrap (dict, ts_ns), emit heartbeat only on fresh reads,
        #    and stay silent if source_ts stalls (honest TTL degradation on collector stall).
        from datetime import timedelta
        exe = Path(__file__).resolve()
        fixed_dt = datetime.now(timezone.utc)
        now_box = {'ns': 1_000_000_000, 'dt': fixed_dt, 'src_ts': 1_000_000_000}
        st_dict = _status_snap(flags=(1 << 24) | 1, pips=(4, 4, 4), balance=790702).to_status_dict()
        st_reader = NativeStatusFlowReader(
            lambda: (st_dict, now_box['src_ts']),
            executable_path=exe,
            clock=lambda: now_box['dt'],
            monotonic_ns=lambda: now_box['ns'],
            heartbeat_interval_s=2.0,
        )
        samples = st_reader.poll_samples()
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].payload['Balance'], 790702)
        self.assertEqual(samples[0].payload['Pips'], [4, 4, 4])
        # Within 2.0s with unchanged payload -> silent
        now_box['ns'] = 2_000_000_000
        now_box['src_ts'] = 2_000_000_000
        now_box['dt'] = fixed_dt + timedelta(seconds=1)
        self.assertEqual(st_reader.poll_samples(), [])
        # Past 2.0s BUT collector stalled (src_ts unchanged at 1_000_000_000) -> silent!
        now_box['ns'] = 3_500_000_000
        now_box['src_ts'] = 1_000_000_000
        now_box['dt'] = fixed_dt + timedelta(seconds=3)
        self.assertEqual(st_reader.poll_samples(), [])
        # Past 2.0s WITH fresh live collector read -> emits heartbeat with fresh timestamp!
        now_box['src_ts'] = 3_500_000_000
        hb = st_reader.poll_samples()
        self.assertEqual(len(hb), 1)
        self.assertNotEqual(hb[0].origin.canonical_payload_sha256, samples[0].origin.canonical_payload_sha256)
        ticks = iter(range(1_000_000, 10_000_000, 50_000))

        # 2. Loading screen (flags=0) -> already-docked cockpit MUST NOT emit false Docked;
        #    active missions MUST emit silent Missions snapshot event that populates AccessibilityEngine.
        class _StubMissions:
            def __init__(self, items):
                self.items = items

            def invalidate(self):
                pass

            def read_in_packet(self, session, game, *, build_id):
                return self.items

        m1 = MissionItemView(
            mission_id='1073216752',
            name='Pirate Lord: Neill Murdoch',
            faction="Pilots' Federation Administration",
            destination_system='Sharur',
            destination_station='Archias Port',
            reward=26022,
        )
        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}})
        sb = _FakeStatusBridge(_status_snap(flags=0, pips=(0, 0, 0), balance=0, fuel_main=0.0, fuel_reservoir=0.0))
        mr = _StubMissions((m1,))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb, mission_reader=mr)
        sess = _FakeWatchSession()
        game = {'pid': 9500, 'creation': '1', 'build_id': 'test-build'}

        # Tick 1: loading screen (flags=0)
        hub.read_snapshot(sess, game, now_mono=1.0)
        evs1 = hub.drain_events()
        self.assertNotIn('Docked', [e.kind for e in evs1])
        self.assertIn('Missions', [e.kind for e in evs1])

        # Tick 2: spawn into already-docked cockpit (0 -> InMainShip | Docked) -> NO false Docked!
        sb.snap = _status_snap(flags=(1 << 24) | 1, pips=(4, 4, 4), balance=790702)
        hub.read_snapshot(sess, game, now_mono=2.0)
        evs2 = hub.drain_events()
        self.assertNotIn('Docked', [e.kind for e in evs2])

        # Tick 3: real Undocked -> Docked while in ship DOES emit Undocked and Docked
        sb.snap = _status_snap(flags=(1 << 24), pips=(4, 4, 4), balance=790702)
        hub.read_snapshot(sess, game, now_mono=3.0)
        self.assertIn('Undocked', [e.kind for e in hub.drain_events()])
        sb.snap = _status_snap(flags=(1 << 24) | 1, pips=(4, 4, 4), balance=790702)
        hub.read_snapshot(sess, game, now_mono=4.0)
        self.assertIn('Docked', [e.kind for e in hub.drain_events()])

        # 3. Verify emitted Missions event silently populates AccessibilityEngine.active_missions()
        mission_evs = [e for e in evs1 if e.kind == 'Missions']
        ev_reader = NativeEventFlowReader(
            lambda: [mission_evs.pop(0) for _ in range(len(mission_evs))],
            executable_path=exe,
            clock=lambda: fixed_dt,
            monotonic_ns=lambda: next(ticks),
        )
        engine = AccessibilityEngine(live=True, expected_build_id='build-1', expected_session_id='sess-1')
        engine.bind_official_reader('journal', ev_reader.reader_run_id)
        controller = AssistiveController(engine, mode='product')
        spoken = []
        with tempfile.TemporaryDirectory() as tmpdir:
            store = TraceStore(Path(tmpdir), 'build-1', 'sess-1', durable=False)
            try:
                for sample in ev_reader.poll_samples():
                    ev_dict = append_official_sample(
                        store.append, sample, source='journal', reader_run_id=ev_reader.reader_run_id,
                    )
                    spoken.extend(controller.consume_official(ev_dict, sample))
            finally:
                store.close()
        self.assertEqual(spoken, [])
        active = engine.active_missions()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]['MissionID'], 1073216752)
        self.assertEqual(active[0]['DestinationSystem'], 'Sharur')

    def test_build_sha256_gating_falls_back_to_disk_readers_on_unknown_build(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from elite_access.official_data import CompanionJsonReader, JournalTailer, StatusReader
        from elite_access.runtime.native_data_readers import (
            HybridEventFlowReader,
            NativeCompanionFlowReader,
            NativeStatusFlowReader,
        )
        from elite_access.runtime.session_bootstrap import SessionBootstrapMixin
        from elite_access.ui import UIProvider
        from native.data_flow import KNOWN_DATA_FLOW_POOLS_BY_BUILD, is_native_data_flow_build_supported

        verified_bid = next(iter(KNOWN_DATA_FLOW_POOLS_BY_BUILD))
        self.assertTrue(is_native_data_flow_build_supported(verified_bid))
        self.assertFalse(is_native_data_flow_build_supported('0' * 64))
        self.assertFalse(is_native_data_flow_build_supported(''))
        self.assertFalse(is_native_data_flow_build_supported(None))

        # Exercise SessionBootstrapMixin.start_cycle reader wiring for unknown vs verified build_id.
        class _DummyProvider(UIProvider):
            def __init__(self):
                self.publication_ready = None

            def set_verbosity(self, _v):
                pass

            def drain_data_flow_events(self):
                return []

            def latest_native_status_dict(self):
                return None

            def bind_input_gate(self, _gate):
                pass

            def start(self, *_a, **_kw):
                pass

            def status(self):
                return {'text': 'ok'}

        class _DummyMonitor:
            def reset(self):
                pass

            def runtime_module_faults(self):
                return []

            def recent_messages(self):
                return []

        def _run_bootstrap_for_build(bid: str):
            import threading
            from elite_access.product_provider import ProviderStopProof

            class _Harness(SessionBootstrapMixin):
                pass

            h = _Harness()
            h.stop = threading.Event()
            h.stop_transition = threading.Lock()
            h.cleanup_proof = ProviderStopProof(
                instrumentation_used=False, restoration_verified=False,
                no_attach_verified=True, pending_jobs=0, recovery_required=False, detail='clean',
            )
            h.speech = None
            h.input_observer = None
            h.transport = None
            h.hotkeys = None
            h.project = Path(tempfile.gettempdir())
            exe_path = str(Path(__file__).resolve())
            h.state = {
                'generation': 0,
                'session_id': 'sess-test',
                'game': {'pid': 1, 'creation': 133000000000000000, 'path': exe_path},
            }
            h.install = {
                'build_id': bid,
                'executable': exe_path,
                'install_root': str(Path(__file__).resolve().parent),
            }
            h.signature = {}
            h.bindings = {}
            h.owned_handle = 1
            h.provider_factory = _DummyProvider
            h._initial_verbosity = 'normal'
            h._post_jump_avoidance_enabled = False
            h._toggle_binding_cache = {}
            h.flight_monitor = _DummyMonitor()
            h.ship_computer_monitor = _DummyMonitor()
            h.attitude_monitor = _DummyMonitor()
            h.planetary_monitor = _DummyMonitor()
            h._fuel_burn = _DummyMonitor()
            h._coalesce_last_mono = {}
            h._flight_hud_samples = []
            h._ship_computer_samples = []
            h._orbital_samples = []
            h._docking_samples = []
            h._combat_survival_samples = []
            h._escape_aligned_queue = []
            h._post_jump_complete_queue = []
            h._post_jump_abort_queue = []
            h._bootstrapped_journal = False
            h.publish = lambda *_a, **_kw: None
            h.record = lambda *_a, **_kw: None
            h.notice = lambda *_a, **_kw: None
            h.prepare_output = lambda: None
            h.retained_game = lambda: {'status': 'running'}
            h._is_managed_ui_provider = lambda _p: False
            h._drain_queue = lambda _q: None
            h._resolve_toggle_binding = lambda _k: (0xBF, False)
            h._get_post_jump_avoidance_enabled = lambda: False
            h._toggle_post_jump_avoidance = lambda: False
            h._latest_orbital_snapshot = lambda: None
            h._latest_ui_root_snapshot = lambda: None
            h._latest_ship_state_snapshot = lambda: None
            h._latest_data_flow_snapshot = lambda: None
            h._send_align_key = lambda *_a, **_kw: None
            h._flight_input_probe = lambda: False
            h._on_post_jump_complete = lambda: None
            h._on_post_jump_abort = lambda *_a, **_kw: None
            h._bootstrap_ship_from_latest_journal = lambda _jdir: setattr(h, '_bootstrapped_journal', True)

            class _FakeAcq:
                def start(self, *_a, **_kw):
                    pass

                def status(self):
                    return {'run_id': 'acq-1'}

            h.acquisition_factory = lambda _proj: _FakeAcq()
            h.acquisition_host_check = lambda *_a, **_kw: None

            with tempfile.TemporaryDirectory() as tmpdir:
                jdir = Path(tmpdir)
                with (
                    mock.patch('elite_access.runtime.session_bootstrap.common.verify_executable'),
                    mock.patch('elite_access.runtime.session_bootstrap.journal_directory', return_value=jdir),
                ):
                    ok = h.start_cycle()
            self.assertTrue(ok)
            return h

        unknown_h = _run_bootstrap_for_build('0' * 64)
        unknown_readers = dict(unknown_h.readers)
        unknown_companions = dict(unknown_h.companion_readers)
        self.assertIsInstance(unknown_readers['journal'], JournalTailer)
        self.assertIsInstance(unknown_readers['status'], StatusReader)
        self.assertIsInstance(unknown_companions['Cargo'], CompanionJsonReader)
        self.assertIsInstance(unknown_companions['NavRoute'], CompanionJsonReader)
        self.assertIsInstance(unknown_companions['ModulesInfo'], CompanionJsonReader)
        self.assertTrue(unknown_h._bootstrapped_journal)

        verified_h = _run_bootstrap_for_build(verified_bid)
        verified_readers = dict(verified_h.readers)
        verified_companions = dict(verified_h.companion_readers)
        self.assertIsInstance(verified_readers['journal'], HybridEventFlowReader)
        self.assertIsInstance(verified_readers['status'], NativeStatusFlowReader)
        self.assertIsInstance(verified_companions['Cargo'], NativeCompanionFlowReader)
        self.assertIsInstance(verified_companions['NavRoute'], NativeCompanionFlowReader)
        self.assertIsInstance(verified_companions['ModulesInfo'], NativeCompanionFlowReader)
        self.assertFalse(verified_h._bootstrapped_journal)

        # Partial build: each kind follows its own tables.
        from native.data_flow import KNOWN_ROUTE_POOLS_BY_BUILD
        from native.data_flow.route_reader import ROUTE_SENTINEL_OFFSET_BY_BUILD
        from native.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD
        from native.status_bridge import KNOWN_STATUS_PROFILES_BY_BUILD

        partial_bid = 'f' * 64
        with (
            mock.patch.dict(KNOWN_STATUS_PROFILES_BY_BUILD, {partial_bid: KNOWN_STATUS_PROFILES_BY_BUILD[verified_bid]}),
            mock.patch.dict(
                KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
                {partial_bid: KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[verified_bid]},
            ),
            mock.patch.dict(KNOWN_ROUTE_POOLS_BY_BUILD, {partial_bid: KNOWN_ROUTE_POOLS_BY_BUILD[verified_bid]}),
            mock.patch.dict(
                ROUTE_SENTINEL_OFFSET_BY_BUILD,
                {partial_bid: ROUTE_SENTINEL_OFFSET_BY_BUILD[verified_bid]},
            ),
        ):
            partial_h = _run_bootstrap_for_build(partial_bid)
        partial_readers = dict(partial_h.readers)
        partial_companions = dict(partial_h.companion_readers)
        self.assertIsInstance(partial_readers['journal'], JournalTailer)
        self.assertIsInstance(partial_readers['status'], NativeStatusFlowReader)
        self.assertIsInstance(partial_companions['Cargo'], CompanionJsonReader)
        self.assertIsInstance(partial_companions['NavRoute'], NativeCompanionFlowReader)
        self.assertIsInstance(partial_companions['ModulesInfo'], CompanionJsonReader)
        # No RAM Loadout snapshot on this build, so the ship comes from the Journal.
        self.assertTrue(partial_h._bootstrapped_journal)

    def test_hybrid_event_flow_reader_preserves_docking_and_lifecycle_events_without_duplicates(self):
        from datetime import timedelta
        import json
        from pathlib import Path
        import tempfile

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.assistive_controls import AssistiveController
        from elite_access.official_data import JournalTailer, OfficialClockSync
        from elite_access.official_ingress import append_official_sample, ordered_official_batch
        from elite_access.runtime.native_data_readers import HybridEventFlowReader
        from elite_access.trace import TraceStore
        from native.data_flow import DataFlowEvent

        exe = Path(__file__).resolve()
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        ts_prev = (now_dt - timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        ts_now = now_dt.strftime('%Y-%m-%dT%H:%M:%SZ')

        with tempfile.TemporaryDirectory() as tmpdir:
            jdir = Path(tmpdir)
            jfile = jdir / 'Journal.2026-12-09T000000.01.log'
            jfile.write_text('', encoding='utf-8')
            tailer = JournalTailer(jdir)
            clock_sync = OfficialClockSync()
            tailer.set_clock_sync(clock_sync)
            # Prime tailer at EOF
            self.assertEqual(tailer.poll_samples(), [])

            pending_native: list[DataFlowEvent] = [
                DataFlowEvent('Loadout', 'inventory_modules', {
                    'event': 'Loadout', 'Ship': 'cobramkiii', 'ShipName': 'Star Hopper', 'ShipIdent': 'SH-01',
                }, 1.0),
                DataFlowEvent('Location', 'location_route', {
                    'event': 'Location', 'StarSystem': 'Dromi', 'Docked': False,
                }, 1.0),
                DataFlowEvent('Missions', 'missions', {
                    'event': 'Missions', 'Active': [{'MissionID': 42, 'Name': 'Courier', 'LocalisedName': 'Courier'}],
                }, 1.0),
                # Transition events already owned by JournalTailer must NOT be duplicated in hybrid mode
                DataFlowEvent('Docked', 'location_route', {
                    'event': 'Docked', 'StarSystem': 'Dromi', 'StationName': 'Mawson Dock',
                }, 1.0),
                DataFlowEvent('NavRouteClear', 'location_route', {'event': 'NavRouteClear'}, 1.0),
            ]
            hybrid = HybridEventFlowReader(
                tailer,
                lambda: [pending_native.pop(0) for _ in range(len(pending_native))],
                executable_path=exe,
                clock_sync=clock_sync,
                clock=lambda: now_dt,
            )

            engine = AccessibilityEngine(
                live=True,
                expected_build_id='build-1',
                expected_session_id='sess-1',
                now=lambda: now_dt,
            )
            engine.bind_official_reader('journal', hybrid.reader_run_id)
            controller = AssistiveController(engine, mode='product')
            store = TraceStore(jdir / 'trace', 'build-1', 'sess-1', durable=False)
            seen_events: list[tuple[str, dict]] = []
            try:
                # Poll 1: native RAM bootstrap emits Loadout, Location, Missions (NO synthetic Docked/NavRouteClear)
                s1 = hybrid.poll_samples()
                b1 = ordered_official_batch(
                    s1, hybrid.drain_diagnostics(), source='journal', reader_run_id=hybrid.reader_run_id,
                )
                for kind, item in b1:
                    self.assertEqual(kind, 'sample')
                    ev = append_official_sample(
                        store.append, item, source='journal', reader_run_id=hybrid.reader_run_id,
                    )
                    ev['observed_at'] = max(now_dt.isoformat(), item.origin.read_completed_at)
                    seen_events.append((ev['kind'], ev['payload']))
                    controller.consume_official(ev, item)
                    self.assertIsNone(engine.last_rejection)
                self.assertEqual([k for k, _ in seen_events], ['Loadout', 'Location', 'Missions'])

                # Poll 2: Journal writes DockingGranted (even 1s behind wall clock!) + LoadGame + Died + Resurrect
                lines = [
                    {'timestamp': ts_prev, 'event': 'DockingGranted', 'StationName': 'Mawson Dock', 'LandingPad': 17},
                    {'timestamp': ts_now, 'event': 'StartJump', 'JumpType': 'Hyperspace', 'StarSystem': 'Matet', 'StarClass': 'D'},
                    {'timestamp': ts_now, 'event': 'SupercruiseExit', 'StarSystem': 'Matet', 'Body': 'Coelho Station', 'BodyType': 'Station'},
                    {'timestamp': ts_now, 'event': 'Died'},
                    {'timestamp': ts_now, 'event': 'Resurrect', 'Option': 'rebuy'},
                    {'timestamp': ts_now, 'event': 'LoadGame', 'Commander': 'Sheldon', 'Ship': 'cobramkiii'},
                ]
                with jfile.open('a', encoding='utf-8') as fh:
                    for row in lines:
                        fh.write(json.dumps(row) + '\n')
                # Also queue a native Location after LoadGame -> must be suppressed once Journal owns location
                pending_native.append(DataFlowEvent('Location', 'location_route', {
                    'event': 'Location', 'StarSystem': 'Matet', 'Docked': True,
                }, 2.0))
                s2 = hybrid.poll_samples()
                b2 = ordered_official_batch(
                    s2, hybrid.drain_diagnostics(), source='journal', reader_run_id=hybrid.reader_run_id,
                )
                batch2_kinds = []
                docking_pad = None
                for kind, item in b2:
                    if kind != 'sample':
                        continue
                    ev = append_official_sample(
                        store.append, item, source='journal', reader_run_id=hybrid.reader_run_id,
                    )
                    ev['observed_at'] = max(now_dt.isoformat(), item.origin.read_completed_at)
                    batch2_kinds.append(ev['kind'])
                    if ev['kind'] == 'DockingGranted':
                        docking_pad = ev['payload'].get('LandingPad')
                    controller.consume_official(ev, item)
                    self.assertIsNone(engine.last_rejection)
                self.assertEqual(
                    batch2_kinds,
                    ['DockingGranted', 'StartJump', 'SupercruiseExit', 'Died', 'Resurrect', 'LoadGame'],
                )
                self.assertEqual(docking_pad, 17)
            finally:
                store.close()

    def test_custom_ship_name_does_not_overwrite_ship_model_in_state_catalog(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.official_ingress import append_official_sample
        from elite_access.state_catalog import state_entry_value
        from elite_access.trace import TraceStore
        from native.data_flow import DataFlowHub

        ship_snap = SimpleNamespace(
            identity=SimpleNamespace(ship_type='cobramkiii', ship_name='Star Hopper', ship_ident='SH-01'),
            fuel=None,
            defence=None,
            cargo=None,
            nav_target=None,
            status=None,
            ship_entity_addr=0,
        )
        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}})
        sb = _FakeStatusBridge(_status_snap(flags=(1 << 24) | 1, pips=(4, 4, 4), balance=500000))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb)
        hub.read_snapshot(
            _FakeWatchSession(),
            {'pid': 1, 'creation': '1', 'build_id': 'test-build'},
            ship_snapshot=ship_snap,
            now_mono=1.0,
        )
        loadout_evs = [e for e in hub.drain_events() if e.kind == 'Loadout']
        self.assertEqual(len(loadout_evs), 1)
        payload = loadout_evs[0].payload
        self.assertEqual(payload['Ship'], 'cobramkiii')
        self.assertEqual(payload['ShipName'], 'Star Hopper')
        self.assertEqual(payload['ShipIdent'], 'SH-01')
        self.assertNotIn('Ship_Localised', payload)

        # Verify StateCatalog preserves ship.model == 'cobramkiii' (never overwritten by 'Star Hopper').
        exe = Path(__file__).resolve()
        now_dt = datetime.now(timezone.utc)
        ev_reader = NativeEventFlowReader(
            lambda: [loadout_evs.pop(0)] if loadout_evs else [],
            executable_path=exe,
            clock=lambda: now_dt,
            monotonic_ns=lambda: 1_000_000,
        )
        engine = AccessibilityEngine(live=True, expected_build_id='build-1', expected_session_id='sess-1')
        engine.bind_official_reader('journal', ev_reader.reader_run_id)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = TraceStore(Path(tmpdir), 'build-1', 'sess-1', durable=False)
            try:
                for sample in ev_reader.poll_samples():
                    ev = append_official_sample(
                        store.append, sample, source='journal', reader_run_id=ev_reader.reader_run_id,
                    )
                    engine.consume_official(ev, sample)
                    self.assertIsNone(engine.last_rejection)
            finally:
                store.close()
        self.assertEqual(state_entry_value(engine.read_state('ship.model')), 'cobramkiii')
        self.assertEqual(state_entry_value(engine.read_state('ship.name')), 'Star Hopper')

    def test_sca_direction_scoped_coalescing_allows_rapid_reversal(self):
        from dataclasses import dataclass
        from elite_access.runtime.speech_delivery import SpeechDeliveryMixin

        @dataclass(frozen=True)
        class _Msg:
            key: str
            text: str
            priority: int = 70

        class _Harness(SpeechDeliveryMixin):
            def __init__(self):
                self._coalesce_last_mono = {}

        h = _Harness()
        # 1. Engage: localized Status toggle wins over same-batch timestamped sc:sc_assist:<ns> echo
        kept1, drop1 = h._coalesce_heat_alerts([
            _Msg('sc:sc_assist:100001', 'Supercruise Assist active'),
            _Msg('ship:sca', '슈퍼크루즈 어시스트 활성화'),
            _Msg('sc:sc_assist_throttle:100002', 'Supercruise assist: throttle to blue'),
        ])
        self.assertEqual([m.key for m in kept1], ['ship:sca', 'sc:sc_assist_throttle:100002'])
        self.assertEqual(drop1, ['sc:sc_assist:100001'])

        # 2. Same-direction repeat with timestamped sc:sc_assist:<ns> within 2.5s -> coalesced
        kept2, drop2 = h._coalesce_heat_alerts([_Msg('sc:sc_assist:100003', 'Supercruise Assist active')])
        self.assertEqual(kept2, [])
        self.assertEqual(drop2, ['sc:sc_assist:100003'])

        # 3. Immediate disengage reversal with timestamped sc:sc_assist_off:<ns> -> MUST NOT be dropped!
        kept3, drop3 = h._coalesce_heat_alerts([_Msg('sc:sc_assist_off:100004', 'Supercruise Assist disengaged')])
        self.assertEqual([m.key for m in kept3], ['sc:sc_assist_off:100004'])
        self.assertEqual(drop3, [])

        # 4. Ship Computer arrived first (sc:sc_assist_off:<ns>) -> subsequent ship:sca disengage coalesced
        kept4, drop4 = h._coalesce_heat_alerts([_Msg('ship:sca', '슈퍼크루즈 어시스트 해제')])
        self.assertEqual(kept4, [])
        self.assertEqual(drop4, ['ship:sca'])

        # 5. Immediate re-engage after disengage -> MUST NOT be dropped (opposite cleared sca_on)!
        kept5, drop5 = h._coalesce_heat_alerts([_Msg('ship:sca', 'Supercruise Assist active')])
        self.assertEqual([m.key for m in kept5], ['ship:sca'])
        self.assertEqual(drop5, [])

    def test_native_status_reader_clock_skew_status_floor_and_destination_enrichment(self):
        from datetime import timedelta
        from pathlib import Path
        import tempfile

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.official_data import OfficialClockSync
        from elite_access.official_ingress import append_official_sample
        from elite_access.state_catalog import state_entry_value
        from elite_access.trace import TraceStore

        exe = Path(__file__).resolve()
        base_local = datetime.now(timezone.utc).replace(microsecond=0)
        # Simulate +12s game-vs-PC clock skew (exceeds AccessibilityEngine's 5s window if unshifted)
        skew_s = 12.0
        clock_sync = OfficialClockSync()
        clock_sync.observe_live_write(
            base_local + timedelta(seconds=skew_s),
            base_local,
            mtime_lag_seconds=0.1,
        )
        self.assertAlmostEqual(clock_sync.offset_seconds(), skew_s, delta=0.5)

        now_box = {'dt': base_local, 'ns': 1_000_000_000}
        st_dict = _status_snap(flags=(1 << 24) | (1 << 4), pips=(4, 4, 4), balance=790702).to_status_dict()
        packed_dest_addr = (7 << 55) | 1213084977515
        enrichment = {
            'Destination': {
                'Name': 'Mawson Dock',
                'Body': (packed_dest_addr >> 55) & 0x1FF,
                'System': packed_dest_addr & ((1 << 55) - 1),
            },
            'BodyName': 'Dromi 1',
        }
        st_reader = NativeStatusFlowReader(
            lambda: (st_dict, now_box['ns']),
            executable_path=exe,
            clock_sync=clock_sync,
            enrichment_provider=lambda: enrichment,
            clock=lambda: now_box['dt'],
            monotonic_ns=lambda: now_box['ns'],
            heartbeat_interval_s=2.0,
        )

        engine = AccessibilityEngine(
            live=True,
            expected_build_id='build-1',
            expected_session_id='sess-1',
            now=lambda: now_box['dt'],
        )
        engine.set_official_clock_offset(clock_sync.offset_seconds)
        engine.bind_official_reader('status', st_reader.reader_run_id)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = TraceStore(Path(tmpdir), 'build-1', 'sess-1', durable=False)
            try:
                # 1. Under +12s clock skew, calibrated status sample is accepted AND enriched!
                s1 = st_reader.poll_samples()
                self.assertEqual(len(s1), 1)
                self.assertEqual(s1[0].payload['Destination']['Name'], 'Mawson Dock')
                self.assertEqual(s1[0].payload['Destination']['Body'], 7)
                self.assertEqual(s1[0].payload['BodyName'], 'Dromi 1')
                ev1 = append_official_sample(
                    store.append, s1[0], source='status', reader_run_id=st_reader.reader_run_id,
                )
                ev1['observed_at'] = now_box['dt'].isoformat()
                engine.consume_official(ev1, s1[0])
                self.assertIsNone(engine.last_rejection)
                self.assertEqual(state_entry_value(engine.read_state('navigation.destination')), 'Mawson Dock')
                self.assertEqual(state_entry_value(engine.read_state('location.body')), 'Dromi 1')

                # 2. Same-second Journal context transition sets status_floor = stamp_sec:
                #    same-second poll defers cleanly WITHOUT updating _last_digest/_last_emit_ns.
                floor_dt = base_local + timedelta(seconds=skew_s)
                clock_sync.observe_status_floor(floor_dt)
                now_box['ns'] += 100_000_000  # +0.1s (< 2.0s heartbeat!)
                self.assertEqual(st_reader.poll_samples(), [])

                # 3. Next second (T + 1s, still < 2.0s heartbeat with UNCHANGED status payload):
                #    floor_unacked triggers IMMEDIATE re-emission!
                now_box['dt'] = base_local + timedelta(seconds=1)
                now_box['ns'] += 1_000_000_000
                s2 = st_reader.poll_samples()
                self.assertEqual(len(s2), 1)
                ev2 = append_official_sample(
                    store.append, s2[0], source='status', reader_run_id=st_reader.reader_run_id,
                )
                ev2['observed_at'] = now_box['dt'].isoformat()
                engine.consume_official(ev2, s2[0])
                self.assertIsNone(engine.last_rejection)
            finally:
                store.close()

    def test_data_flow_hub_evicts_unmounted_ui_roots_and_prefers_live_1hop_ram(self):
        from native.data_flow import CargoItemView, DataFlowHub, ModuleItemView, NativeEntityContext

        class _StubEntity:
            def __init__(self, ctx):
                self.ctx = ctx

            def invalidate(self):
                pass

            def read_in_packet(self, session, game, *, build_id):
                return self.ctx

        class _StubLoadout:
            def __init__(self, mods, cargo):
                self.mods = mods
                self.cargo = cargo

            def invalidate(self):
                pass

            def read_fitted_modules_in_packet(self, session, game, *, build_id):
                return self.mods

            def read_cargo_items_in_packet(self, session, game, *, build_id, player_ship_entity=None):
                return self.cargo

        # Tick 1: Docked in Dromi with StarportMenu, GalaxyMap, Spaceship, PlayerData mounted
        ds = _FakeDataStoreBridge({
            'gameState': {'isOnline': True},
            'StarportMenu': {
                'header': {'stationName': 'Mawson Dock', 'starSystem': 'Dromi', 'bodyName': 'Dromi 1'},
                'locationType': 'Coriolis',
            },
            'GalaxyMap': {'currentMarker': {'name': 'Dromi'}},
            'Spaceship': {
                'Modules': [
                    {'slot': 'MediumHardpoint1', 'item': 'hpt_pulselaser_fixed_medium', 'localisedName': 'Old Pulse Laser', 'on': True},
                ],
            },
            'PlayerData': {
                'CommodityList': [{'name': 'biowaste', 'localisedName': 'Biowaste', 'count': 1, 'stolen': 0}],
            },
        })
        ent = _StubEntity(NativeEntityContext(
            star_system='Dromi', station_name='Mawson Dock', station_type='Coriolis',
            active_pools=('cockpit_services',),
        ))
        lr = _StubLoadout(
            mods=(ModuleItemView(slot='MediumHardpoint1', item='hpt_beamlaser_gimbal_medium', localised_name='Live Beam Laser'),),
            cargo=(CargoItemView(name='gold', localised_name='Gold', count=5),),
        )
        sb = _FakeStatusBridge(_status_snap(flags=(1 << 24) | 1, balance=790702))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb, entity_reader=ent, loadout_reader=lr)
        sess = _FakeWatchSession()
        game = {'pid': 1, 'creation': '1', 'build_id': 'test-build'}

        snap1 = hub.read_snapshot(sess, game, now_mono=1.0)
        self.assertEqual(snap1.location_route.star_system, 'Dromi')
        self.assertEqual(snap1.location_route.station_name, 'Mawson Dock')
        # Even while Spaceship/PlayerData are mounted, live 1-hop RAM takes precedence
        self.assertEqual(snap1.inventory_modules.modules[0].localised_name, 'Live Beam Laser')
        self.assertEqual(snap1.inventory_modules.cargo_items[0].name, 'gold')

        # Tick 2: Unmount UI roots, undock (is_docked=False), jump to Matet, swap module & cargo
        ds.trees = {'gameState': {'isOnline': True}}
        sb.snap = _status_snap(flags=(1 << 24) | (1 << 4), balance=790702)
        ent.ctx = NativeEntityContext(star_system='Matet', active_pools=('mission_progression',))
        lr.mods = (ModuleItemView(slot='MediumHardpoint1', item='hpt_multicannon_gimbal_medium', localised_name='Multi-Cannon'),)
        lr.cargo = (CargoItemView(name='silver', localised_name='Silver', count=2),)

        snap2 = hub.read_snapshot(sess, game, now_mono=2.0)
        self.assertEqual(snap2.location_route.star_system, 'Matet')
        self.assertEqual(snap2.location_route.station_name, '')
        self.assertEqual(snap2.location_route.body_name, '')
        self.assertEqual(snap2.inventory_modules.modules[0].localised_name, 'Multi-Cannon')
        self.assertEqual(snap2.inventory_modules.cargo_items[0].name, 'silver')

    def test_hybrid_event_flow_reader_suppresses_native_loadout_after_journal_loadout(self):
        import json
        from pathlib import Path
        import tempfile

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.official_data import JournalTailer, OfficialClockSync
        from elite_access.official_ingress import append_official_sample
        from elite_access.runtime.native_data_readers import HybridEventFlowReader
        from elite_access.trace import TraceStore
        from native.data_flow import DataFlowEvent

        exe = Path(__file__).resolve()
        ts_now = datetime.now(timezone.utc).replace(microsecond=0).strftime('%Y-%m-%dT%H:%M:%SZ')
        with tempfile.TemporaryDirectory() as tmpdir:
            jdir = Path(tmpdir)
            jfile = jdir / 'Journal.2026-12-09T000000.01.log'
            jfile.write_text('', encoding='utf-8')
            tailer = JournalTailer(jdir)
            clock_sync = OfficialClockSync()
            tailer.set_clock_sync(clock_sync)
            self.assertEqual(tailer.poll_samples(), [])

            pending_native: list[DataFlowEvent] = []
            hybrid = HybridEventFlowReader(
                tailer,
                lambda: [pending_native.pop(0) for _ in range(len(pending_native))],
                executable_path=exe,
                clock_sync=clock_sync,
            )
            engine = AccessibilityEngine(live=True, expected_build_id='build-1', expected_session_id='sess-1')
            engine.bind_official_reader('journal', hybrid.reader_run_id)
            store = TraceStore(jdir / 'trace', 'build-1', 'sess-1', durable=False)
            try:
                # 1. Real Journal Loadout arrives with damaged/disabled FSD (Health=0.42, On=False, Priority=2)
                j_loadout = {
                    'timestamp': ts_now,
                    'event': 'Loadout',
                    'Ship': 'cobramkiii',
                    'Modules': [
                        {'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size4_class5', 'On': False, 'Priority': 2, 'Health': 0.42},
                    ],
                }
                with jfile.open('a', encoding='utf-8') as fh:
                    fh.write(json.dumps(j_loadout) + '\n')
                # Also queue a native Loadout with default On=True, no Health
                pending_native.append(DataFlowEvent('Loadout', 'inventory_modules', {
                    'event': 'Loadout',
                    'Ship': 'cobramkiii',
                    'Modules': [{'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size4_class5', 'On': True}],
                }, 1.0))
                s1 = hybrid.poll_samples()
                self.assertEqual(len(s1), 1)  # Native Loadout suppressed!
                ev1 = append_official_sample(
                    store.append, s1[0], source='journal', reader_run_id=hybrid.reader_run_id,
                )
                engine.consume_official(ev1, s1[0])
                self.assertIsNone(engine.last_rejection)
                mods = engine.loadout_modules()
                self.assertEqual(len(mods), 1)
                self.assertAlmostEqual(mods[0]['Health'], 0.42)
                self.assertFalse(mods[0]['On'])

                # 2. Ship swap resets suppression so native Loadout can bootstrap again until next Journal Loadout
                with jfile.open('a', encoding='utf-8') as fh:
                    fh.write(json.dumps({'timestamp': ts_now, 'event': 'ShipyardSwap', 'ShipType': 'sidewinder'}) + '\n')
                pending_native.append(DataFlowEvent('Loadout', 'inventory_modules', {
                    'event': 'Loadout',
                    'Ship': 'sidewinder',
                    'Modules': [{'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size2_class1', 'On': True}],
                }, 2.0))
                s2 = hybrid.poll_samples()
                self.assertEqual([s.payload['event'] for s in s2], ['ShipyardSwap', 'Loadout'])
            finally:
                store.close()

    def test_native_missions_preserves_mission_accepted_localised_name_and_bilingual_fallback(self):
        from pathlib import Path
        import tempfile

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.dashboard import _format_mission_name
        from elite_access.i18n import t
        from elite_access.official_ingress import append_official_sample
        from elite_access.trace import TraceStore
        from native.data_flow import DataFlowHub, MissionItemView

        class _StubMissions:
            def __init__(self, items):
                self.items = items

            def invalidate(self):
                pass

            def read_in_packet(self, session, game, *, build_id):
                return self.items

        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}})
        sb = _FakeStatusBridge(_status_snap(flags=(1 << 24) | 1, balance=500000))
        mr = _StubMissions((
            MissionItemView(mission_id='901', name='Grain x6', destination_system='Matet'),
            MissionItemView(mission_id='902', name='Mission 902'),
        ))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb, mission_reader=mr)
        hub.read_snapshot(_FakeWatchSession(), {'pid': 1, 'creation': '1', 'build_id': 'test-build'}, now_mono=1.0)
        mission_evs = [e for e in hub.drain_events() if e.kind == 'Missions']
        self.assertEqual(len(mission_evs), 1)
        by_id = {m['MissionID']: m for m in mission_evs[0].payload['Active']}
        self.assertNotIn('LocalisedName', by_id[901])
        self.assertEqual(by_id[901].get('Name'), 'Grain x6')
        self.assertNotIn('LocalisedName', by_id[902])
        self.assertNotIn('Name', by_id[902])

        exe = Path(__file__).resolve()
        now_dt = datetime.now(timezone.utc)
        ts_str = now_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        ev_queue = [
            SimpleNamespace(kind='MissionAccepted', payload={
                'event': 'MissionAccepted',
                'timestamp': ts_str,
                'MissionID': 901,
                'Name': 'Mission_Collect_Industrial',
                'LocalisedName': 'Source and Return 6 units of Grain',
            }),
            mission_evs[0],
        ]
        ticks = iter(range(1_000_000, 10_000_000, 50_000))
        ev_reader = NativeEventFlowReader(
            lambda: [ev_queue.pop(0) for _ in range(len(ev_queue))],
            executable_path=exe,
            clock=lambda: now_dt,
            monotonic_ns=lambda: next(ticks),
        )
        engine = AccessibilityEngine(live=True, expected_build_id='build-1', expected_session_id='sess-1')
        engine.bind_official_reader('journal', ev_reader.reader_run_id)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = TraceStore(Path(tmpdir), 'build-1', 'sess-1', durable=False)
            try:
                for sample in ev_reader.poll_samples():
                    ev = append_official_sample(
                        store.append, sample, source='journal', reader_run_id=ev_reader.reader_run_id,
                    )
                    engine.consume_official(ev, sample)
                    self.assertIsNone(engine.last_rejection)
            finally:
                store.close()
        active_by_id = {m['MissionID']: m for m in engine.active_missions()}
        self.assertEqual(_format_mission_name(active_by_id[901]), 'Source and Return 6 units of Grain')
        self.assertEqual(_format_mission_name(active_by_id[902]), t('임무 {mid}', 'Mission {mid}', mid=902))

    def test_loadout_cache_not_poisoned_by_slot_error_or_unvalidated_packet(self):
        import struct
        from native.data_flow import DataFlowHub, KNOWN_LOADOUT_POOLS_BY_BUILD, NativeLoadoutCargoReader
        from native.data_flow.loadout_readers import _MM_IF_VT_BY_BUILD

        bid = next(iter(KNOWN_LOADOUT_POOLS_BY_BUILD))
        mod_base = 0x140000000
        cdc_va = 0x20000000100
        mm_va = 0x20000010000
        mod_arr_va = 0x20000100000
        mod_if1 = 0x20000200000
        slot_str_va = 0x20000300000
        desc_va = 0x20000400000
        sym_str_va = 0x20000500000

        def _make_cobra_str(text: str) -> bytes:
            raw = text.encode('utf-8')
            return struct.pack('<QQI', len(raw), len(raw) + 1, 1) + raw + b'\x00'

        mm_buf = bytearray(0x1F0)
        struct.pack_into('<Q', mm_buf, 0x00, mod_base + _MM_IF_VT_BY_BUILD[bid])
        struct.pack_into('<I', mm_buf, 0x1D0, 1)
        struct.pack_into('<Q', mm_buf, 0x1D8, mod_arr_va)

        mod_arr = bytearray(0x30)
        struct.pack_into('<Q', mod_arr, 0x10, mod_if1)

        mod_hdr = bytearray(0x28)
        struct.pack_into('<Q', mod_hdr, 0x00, slot_str_va)
        struct.pack_into('<Q', mod_hdr, 0x20, desc_va)

        mem = {
            cdc_va + 0xBE8: struct.pack('<Q', mm_va),
            mm_va: bytes(mm_buf),
            mod_arr_va: bytes(mod_arr),
            mod_if1 + 0x150: bytes(mod_hdr),
            slot_str_va: _make_cobra_str('FrameShiftDrive'),
            desc_va + 0x80: struct.pack('<Q', sym_str_va),
            sym_str_va: _make_cobra_str('int_hyperdrive_size4_class5'),
        }

        class _MemSession:
            def __init__(self, fail_slot: bool):
                self.module_base = mod_base
                self.fail_slot = fail_slot

            def read(self, addr: int, size: int, *_a):
                if self.fail_slot and addr == mod_if1 + 0x150:
                    return b''  # transient short read on slot header
                for base, blob in mem.items():
                    if base <= addr < base + len(blob):
                        off = addr - base
                        return blob[off:off + size]
                return b''

        reader = NativeLoadoutCargoReader()
        reader.pool_registry.resolve_active_components = lambda *_a, **_kw: {'CockpitDataComponent': cdc_va}
        # Tick 1: transient slot read failure -> must NOT poison _module_sig/_cached_modules!
        res_err = reader.read_fitted_modules_in_packet(_MemSession(fail_slot=True), {}, build_id=bid)
        self.assertEqual(res_err, ())
        self.assertIsNone(reader._module_sig)

        # Tick 2: clean read -> immediately recovers the fitted module and caches it!
        res_ok = reader.read_fitted_modules_in_packet(_MemSession(fail_slot=False), {}, build_id=bid)
        self.assertEqual(len(res_ok), 1)
        self.assertEqual(res_ok[0].slot, 'FrameShiftDrive')
        self.assertIsNotNone(reader._module_sig)

        # Unvalidated watch packet in DataFlowHub.read_snapshot invalidates loadout & route caches!
        class _TrackInvalid:
            def __init__(self):
                self.invalidated = 0

            def invalidate(self):
                self.invalidated += 1

            def read_fitted_modules_in_packet(self, *_a, **_kw):
                return ()

            def read_cargo_items_in_packet(self, *_a, **_kw):
                return ()

            def read_in_packet(self, *_a, **_kw):
                return ()

        class _InvalidWatchSession(_FakeWatchSession):
            def end_retry(self):
                self.packet_id = None
                return {'validated': False}

        lr_track, rr_track = _TrackInvalid(), _TrackInvalid()
        hub = DataFlowHub(
            datastore_bridge=_FakeDataStoreBridge({'gameState': {'isOnline': True}}),
            status_bridge=_FakeStatusBridge(_status_snap(flags=(1 << 24) | 1)),
            loadout_reader=lr_track,
            route_reader=rr_track,
        )
        hub.read_snapshot(_InvalidWatchSession(), {'pid': 1, 'creation': '1', 'build_id': 'test-build'}, now_mono=1.0)
        self.assertEqual(lr_track.invalidated, 1)
        self.assertEqual(rr_track.invalidated, 1)

    def test_datastore_views_no_dest_sys_fallback_zero_fields_and_slf_hull_filter(self):
        from pathlib import Path
        import tempfile

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.official_ingress import append_official_sample
        from elite_access.state_catalog import state_entry_value
        from elite_access.trace import TraceStore
        from native.data_flow.datastore_views import parse_inventory_modules_view, parse_location_route_view
        from native.data_flow.models import LocationRouteView, RouteHop

        # 1. Locked hyperspace target system (dest_sys='Matet') must NEVER overwrite current star_system ('Dromi')
        prev_loc = LocationRouteView(star_system='Dromi')
        ship_snap = SimpleNamespace(nav_target=SimpleNamespace(target_name='Matet', target_system='Matet', body_address=0))
        loc = parse_location_route_view(
            None,
            None,
            ship_snapshot=ship_snap,
            native_route_hops=(RouteHop(star_system='Dromi'),),
            prev=prev_loc,
        )
        self.assertEqual(loc.star_system, 'Dromi')
        self.assertEqual(loc.route_remaining_jumps, 0)

        # 2. Zero-valued module health/power/priority in DataStore fallback must be preserved, not dropped to None
        inv = parse_inventory_modules_view(
            None,
            {'Modules': [{'slot': 'PowerPlant', 'item': 'int_powerplant', 'health': 0.0, 'power': 0.0, 'priority': 0, 'on': False}]},
            None,
        )
        self.assertEqual(len(inv.modules), 1)
        self.assertEqual(inv.modules[0].health_pct, 0.0)
        self.assertEqual(inv.modules[0].power, 0.0)
        self.assertEqual(inv.modules[0].priority, 0)

        # 3. AI Ship-Launched Fighter HullDamage (PlayerPilot=False) must NOT overwrite mothership vehicle.hull
        exe = Path(__file__).resolve()
        now_dt = datetime.now(timezone.utc)
        ts_str = now_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
        q = [
            SimpleNamespace(kind='Loadout', payload={'event': 'Loadout', 'timestamp': ts_str, 'Ship': 'anaconda', 'HullHealth': 1.0}),
            SimpleNamespace(kind='HullDamage', payload={'event': 'HullDamage', 'timestamp': ts_str, 'Health': 0.25, 'PlayerPilot': False}),
        ]
        ticks = iter(range(1_000_000, 10_000_000, 50_000))
        ev_reader = NativeEventFlowReader(
            lambda: [q.pop(0) for _ in range(len(q))],
            executable_path=exe,
            clock=lambda: now_dt,
            monotonic_ns=lambda: next(ticks),
        )
        engine = AccessibilityEngine(live=True, expected_build_id='build-1', expected_session_id='sess-1')
        engine.bind_official_reader('journal', ev_reader.reader_run_id)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = TraceStore(Path(tmpdir), 'build-1', 'sess-1', durable=False)
            try:
                for sample in ev_reader.poll_samples():
                    ev = append_official_sample(
                        store.append, sample, source='journal', reader_run_id=ev_reader.reader_run_id,
                    )
                    engine.consume_official(ev, sample)
                    self.assertIsNone(engine.last_rejection)
            finally:
                store.close()
        self.assertEqual(state_entry_value(engine.read_state('vehicle.hull')), 100.0)

    def test_request_polling_only_defers_data_flow_on_active_scaleform_ui_with_cap(self):
        import threading
        import time

        from elite_access.ui.request_polling import RequestPollingMixin
        from native.data_flow import KNOWN_DATA_FLOW_POOLS_BY_BUILD

        verified_bid = next(iter(KNOWN_DATA_FLOW_POOLS_BY_BUILD))

        class _Gate:
            def __init__(self, epoch: int):
                self.epoch = epoch

            def status(self):
                return {'epoch': self.epoch, 'foreground': True, 'keys_held': True}

        class _Reader:
            def __init__(self):
                self.df_calls = 0

            def read_data_flow_snapshot(self, *_a, **_kw):
                self.df_calls += 1
                return (SimpleNamespace(), [], 100)

        class _Harness(RequestPollingMixin):
            def __init__(self):
                self._lock = threading.Lock()
                self._context = SimpleNamespace(build_id=verified_bid)
                self._input_gate = _Gate(epoch=5)
                self._input_epoch_seen = 4
                self._settle_retries = 12
                self._paused_for_dashboard = False
                self._active_ui = False
                self._last_native_status = None
                self._last_native_status_ns = None
                self._last_ship_state_snapshot = SimpleNamespace()
                self._last_ship_state_ns = 0
                self._ship_state_read_seq = 0
                self._last_data_flow_snapshot = None
                self._last_data_flow_ns = 0
                self._data_flow_read_seq = 0
                self._data_flow_events = []
                self._ship_state_req_event = threading.Event()
                self._ui_root_req_event = threading.Event()
                self._hud_req_event = threading.Event()
                self._compass_req_event = threading.Event()
                self._sc_req_event = threading.Event()
                self._sc_reset_pending = False
                self._orbital_req_event = threading.Event()
                self._docking_req_event = threading.Event()
                self._combat_req_event = threading.Event()
                self._survival_req_event = threading.Event()

            def _has_active_ui_locked(self) -> bool:
                return self._active_ui

        def _make_loop_state(age_s: float):
            now = time.monotonic()
            return SimpleNamespace(
                last_native_status_poll=now,
                last_data_flow_poll=now - age_s,
                last_ship_state_poll=now,
            )

        # 1. '/' dashboard paused with stale _settle_retries=12 -> MUST NOT starve DataFlowHub!
        h = _Harness()
        h._paused_for_dashboard = True
        h._active_ui = True
        r = _Reader()
        h._poll_native_status_and_requests(r, _make_loop_state(1.0), True)
        self.assertEqual(r.df_calls, 1)

        # 2. Cockpit flight (no active Scaleform UI) with held flight keys -> MUST NOT starve!
        h._paused_for_dashboard = False
        h._active_ui = False
        r = _Reader()
        h._poll_native_status_and_requests(r, _make_loop_state(1.0), True)
        self.assertEqual(r.df_calls, 1)

        # 3. Active Scaleform menu with pending navigation input (< 3.0s cap) -> DEFERS cleanly!
        h._paused_for_dashboard = False
        h._active_ui = True
        r = _Reader()
        h._poll_native_status_and_requests(r, _make_loop_state(1.0), True)
        self.assertEqual(r.df_calls, 0)

        # 4. Active Scaleform menu once settled (no pending settle retries) past 3.0s cap -> refreshes cleanly!
        h._settle_retries = 0
        r = _Reader()
        h._poll_native_status_and_requests(r, _make_loop_state(3.5), True)
        self.assertEqual(r.df_calls, 1)

    def test_seed_clock_sync_fast_pc_clock_and_native_location_status_floor(self):
        from datetime import timedelta
        import json
        from pathlib import Path
        import tempfile

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.official_data import JournalTailer, OfficialClockSync
        from elite_access.official_ingress import append_official_sample
        from elite_access.runtime.native_data_readers import (
            HybridEventFlowReader,
            NativeStatusFlowReader,
            seed_clock_sync_from_official_dir,
        )
        from elite_access.trace import TraceStore
        from native.data_flow import DataFlowEvent

        exe = Path(__file__).resolve()
        # Simulate a fast Windows PC clock running 10s ahead of Frontier UTC (offset_s = -10.0s)
        local_now = datetime.now(timezone.utc).replace(microsecond=0)
        frontier_now = local_now - timedelta(seconds=10)
        frontier_ts = frontier_now.strftime('%Y-%m-%dT%H:%M:%SZ')

        with tempfile.TemporaryDirectory() as tmpdir:
            jdir = Path(tmpdir)
            (jdir / 'Status.json').write_text(
                json.dumps({'timestamp': frontier_ts, 'event': 'Status', 'Flags': 16777216}),
                encoding='utf-8',
            )
            jfile = jdir / 'Journal.2026-12-09T000000.01.log'
            jfile.write_text('', encoding='utf-8')

            clock_sync = OfficialClockSync()
            seeded = seed_clock_sync_from_official_dir(clock_sync, jdir, now_wall=local_now)
            self.assertTrue(seeded)
            self.assertTrue(clock_sync.calibrated)
            self.assertAlmostEqual(clock_sync.offset_seconds(), -10.0, delta=1.5)

            tailer = JournalTailer(jdir)
            tailer.set_clock_sync(clock_sync)
            self.assertEqual(tailer.poll_samples(), [])

            pending_native = [
                DataFlowEvent('Location', 'location_route', {'event': 'Location', 'StarSystem': 'Dromi', 'Docked': False}, 1.0),
            ]
            hybrid = HybridEventFlowReader(
                tailer,
                lambda: [pending_native.pop(0) for _ in range(len(pending_native))],
                executable_path=exe,
                clock_sync=clock_sync,
                clock=lambda: local_now,
            )
            st_dict = _status_snap(flags=(1 << 24), pips=(4, 4, 4), balance=500000).to_status_dict()
            now_box = {'dt': local_now, 'ns': 1_000_000_000}
            st_reader = NativeStatusFlowReader(
                lambda: (st_dict, now_box['ns']),
                executable_path=exe,
                clock_sync=clock_sync,
                clock=lambda: now_box['dt'],
                monotonic_ns=lambda: now_box['ns'],
            )
            engine = AccessibilityEngine(
                live=True,
                expected_build_id='build-1',
                expected_session_id='sess-1',
                now=lambda: now_box['dt'],
            )
            engine.set_official_clock_offset(clock_sync.offset_seconds)
            engine.bind_official_reader('journal', hybrid.reader_run_id)
            engine.bind_official_reader('status', st_reader.reader_run_id)

            store = TraceStore(jdir / 'trace', 'build-1', 'sess-1', durable=False)
            try:
                # 1. Native Location emits at calibrated Frontier UTC and sets clock_sync.status_floor()!
                s_loc = hybrid.poll_samples()
                self.assertEqual(len(s_loc), 1)
                self.assertIsNotNone(clock_sync.status_floor())
                ev_loc = append_official_sample(
                    store.append, s_loc[0], source='journal', reader_run_id=hybrid.reader_run_id,
                )
                ev_loc['observed_at'] = max(now_box['dt'].isoformat(), s_loc[0].origin.read_completed_at)
                engine.consume_official(ev_loc, s_loc[0])
                self.assertIsNone(engine.last_rejection)

                # 2. First real Journal DockingGranted at Frontier UTC (local_now - 10s) is ACCEPTED!
                with jfile.open('a', encoding='utf-8') as fh:
                    fh.write(json.dumps({
                        'timestamp': frontier_ts,
                        'event': 'DockingGranted',
                        'StationName': 'Mawson Dock',
                        'LandingPad': 12,
                    }) + '\n')
                s_dg = hybrid.poll_samples()
                self.assertEqual(len(s_dg), 1)
                ev_dg = append_official_sample(
                    store.append, s_dg[0], source='journal', reader_run_id=hybrid.reader_run_id,
                )
                ev_dg['observed_at'] = max(now_box['dt'].isoformat(), s_dg[0].origin.read_completed_at)
                engine.consume_official(ev_dg, s_dg[0])
                self.assertIsNone(engine.last_rejection)

                # 3. Calibrated NativeStatusFlowReader emits valid Status accepted by AccessibilityEngine!
                s_st = st_reader.poll_samples()
                self.assertEqual(len(s_st), 1)
                ev_st = append_official_sample(
                    store.append, s_st[0], source='status', reader_run_id=st_reader.reader_run_id,
                )
                ev_st['observed_at'] = max(now_box['dt'].isoformat(), s_st[0].origin.read_completed_at)
                engine.consume_official(ev_st, s_st[0])
                self.assertIsNone(engine.last_rejection)
            finally:
                store.close()

    def test_empty_cobra_string_read_and_unvalidated_packet_atomic_subtrees(self):
        import struct
        from native.data_flow import DataFlowHub, KNOWN_LOADOUT_POOLS_BY_BUILD, NativeLoadoutCargoReader
        from native.data_flow.loadout_readers import _MM_IF_VT_BY_BUILD

        bid = next(iter(KNOWN_LOADOUT_POOLS_BY_BUILD))
        mod_base = 0x140000000
        cdc_va = 0x20000000100
        mm_va = 0x20000010000
        mod_arr_va = 0x20000100000
        mod_if1 = 0x20000200000
        slot_str_va = 0x20000300000
        desc_va = 0x20000400000
        sym_str_va = 0x20000500000

        def _make_cobra_str(text: str) -> bytes:
            raw = text.encode('utf-8')
            return struct.pack('<QQI', len(raw), len(raw) + 1, 1) + raw + b'\x00'

        mm_buf = bytearray(0x1F0)
        struct.pack_into('<Q', mm_buf, 0x00, mod_base + _MM_IF_VT_BY_BUILD[bid])
        struct.pack_into('<I', mm_buf, 0x1D0, 1)
        struct.pack_into('<Q', mm_buf, 0x1D8, mod_arr_va)
        mod_arr = bytearray(0x30)
        struct.pack_into('<Q', mod_arr, 0x10, mod_if1)
        mod_hdr = bytearray(0x28)
        struct.pack_into('<Q', mod_hdr, 0x00, slot_str_va)
        struct.pack_into('<Q', mod_hdr, 0x20, desc_va)
        mem = {
            cdc_va + 0xBE8: struct.pack('<Q', mm_va),
            mm_va: bytes(mm_buf),
            mod_arr_va: bytes(mod_arr),
            mod_if1 + 0x150: bytes(mod_hdr),
            slot_str_va: _make_cobra_str('FrameShiftDrive'),
            desc_va + 0x80: struct.pack('<Q', sym_str_va),
            sym_str_va: _make_cobra_str('int_hyperdrive_size4_class5'),
        }

        class _MemSession:
            def __init__(self, blank_addr: int | None):
                self.module_base = mod_base
                self.blank_addr = blank_addr

            def read(self, addr: int, size: int, *_a):
                if self.blank_addr is not None and addr == self.blank_addr:
                    return b''  # simulates _read_cobra_ref_string catching transient error -> ''
                for base, blob in mem.items():
                    if base <= addr < base + len(blob):
                        off = addr - base
                        return blob[off:off + size]
                return b''

        reader = NativeLoadoutCargoReader()
        reader.pool_registry.resolve_active_components = lambda *_a, **_kw: {'CockpitDataComponent': cdc_va}
        # Transient empty string on plausible slot_ptr -> MUST NOT poison _module_sig!
        self.assertEqual(reader.read_fitted_modules_in_packet(_MemSession(slot_str_va), {}, build_id=bid), ())
        self.assertIsNone(reader._module_sig)
        # Transient empty string on plausible sym_ptr -> MUST NOT poison _module_sig!
        self.assertEqual(reader.read_fitted_modules_in_packet(_MemSession(sym_str_va), {}, build_id=bid), ())
        self.assertIsNone(reader._module_sig)
        # Clean read recovers and caches cleanly
        ok_mods = reader.read_fitted_modules_in_packet(_MemSession(None), {}, build_id=bid)
        self.assertEqual(len(ok_mods), 1)
        self.assertIsNotNone(reader._module_sig)

        # Unvalidated watch packet MUST NOT mutate DataFlowHub._cached_subtrees!
        class _InvalidWatchSession(_FakeWatchSession):
            def end_retry(self):
                self.packet_id = None
                return {'validated': False}

        ds = _FakeDataStoreBridge({'gameState': {'isOnline': True}, 'StarportMenu': {'locationType': 'Coriolis'}})
        sb = _FakeStatusBridge(_status_snap(flags=(1 << 24) | 1))
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=sb)
        hub.read_snapshot(_FakeWatchSession(), {'pid': 1, 'creation': '1', 'build_id': 'test-build'}, now_mono=1.0)
        self.assertIn('StarportMenu', hub._cached_subtrees)
        # Second tick drops StarportMenu from avail_roots BUT fails packet validation -> cache untouched!
        ds.trees = {'gameState': {'isOnline': True}}
        hub.read_snapshot(_InvalidWatchSession(), {'pid': 1, 'creation': '1', 'build_id': 'test-build'}, now_mono=2.0)
        self.assertIn('StarportMenu', hub._cached_subtrees)

    def test_seed_clock_sync_ignores_journal_ending_in_shutdown(self):
        from datetime import timedelta
        import json
        from pathlib import Path
        import tempfile

        from elite_access.official_data import OfficialClockSync
        from elite_access.runtime.native_data_readers import seed_clock_sync_from_official_dir

        local_now = datetime.now(timezone.utc).replace(microsecond=0)
        older_ts = (local_now - timedelta(seconds=60)).strftime('%Y-%m-%dT%H:%M:%SZ')
        shutdown_ts = local_now.strftime('%Y-%m-%dT%H:%M:%SZ')
        with tempfile.TemporaryDirectory() as tmpdir:
            jdir = Path(tmpdir)
            # No Status.json; journal ends in Shutdown written 60s after the prior gameplay record.
            # Must NOT walk backward past Shutdown and poison OfficialClockSync with a -60s offset!
            jfile = jdir / 'Journal.2026-12-09T000000.01.log'
            jfile.write_text(
                json.dumps({'timestamp': older_ts, 'event': 'Docked', 'StationName': 'Mawson Dock'}) + '\n'
                + json.dumps({'timestamp': shutdown_ts, 'event': 'Shutdown'}) + '\n',
                encoding='utf-8',
            )
            clock_sync = OfficialClockSync()
            seeded = seed_clock_sync_from_official_dir(clock_sync, jdir, now_wall=local_now)
            self.assertFalse(seeded)
            self.assertFalse(clock_sync.calibrated)
            self.assertEqual(clock_sync.offset_seconds(), 0.0)

    def test_hybrid_pre_sample_diagnostic_order_and_status_floor_requires_fresh_read(self):
        from datetime import timedelta
        from pathlib import Path

        from elite_access.official_data import OfficialClockSync
        from elite_access.official_ingress import ordered_official_batch
        from elite_access.runtime.native_data_readers import (
            HybridEventFlowReader,
            NativeStatusFlowReader,
            _make_native_sample,
        )

        exe = Path(__file__).resolve()
        base_dt = datetime.now(timezone.utc).replace(microsecond=0)
        ts_str = base_dt.strftime('%Y-%m-%dT%H:%M:%SZ')

        # 1. Pre-sample continuity diagnostic (after_revision == previous journal rev 1)
        #    MUST remain ordered BEFORE the new journal sample (rev 2) in ordered_official_batch!
        inner_run_id = 'a' * 32
        s_rev1 = _make_native_sample(
            source='journal', reader_run_id=inner_run_id, executable_path=str(exe),
            revision=1, payload={'event': 'Docked', 'timestamp': ts_str},
            clock=lambda: base_dt, monotonic_ns=lambda: 1_000_000, continuity_reason='test',
        )
        s_rev2 = _make_native_sample(
            source='journal', reader_run_id=inner_run_id, executable_path=str(exe),
            revision=2, payload={'event': 'Undocked', 'timestamp': ts_str},
            clock=lambda: base_dt, monotonic_ns=lambda: 2_000_000, continuity_reason='test',
        )

        class _FakeJournalTailer:
            def __init__(self):
                self.turn = 0
                self._diags = []

            def poll_samples(self, idle_checkpoint=None):
                self.turn += 1
                if self.turn == 1:
                    self._diags = []
                    return [s_rev1]
                # Turn 2: journal_rotated occurred BEFORE s_rev2 (after_revision == 1)
                self._diags = [{'code': 'journal_rotated', 'after_revision': 1}]
                return [s_rev2]

            def drain_diagnostics(self):
                d = list(self._diags)
                self._diags.clear()
                return d

        hybrid = HybridEventFlowReader(
            _FakeJournalTailer(),
            lambda: [],
            executable_path=exe,
            clock=lambda: base_dt,
            monotonic_ns=lambda: 3_000_000,
        )
        first = hybrid.poll_samples()
        self.assertEqual(len(first), 1)
        self.assertEqual(hybrid.drain_diagnostics(), [])

        second = hybrid.poll_samples()
        diags = hybrid.drain_diagnostics()
        batch = ordered_official_batch(second, diags, source='journal', reader_run_id=hybrid.reader_run_id)
        self.assertEqual([kind for kind, _ in batch], ['diagnostic', 'sample'])
        self.assertEqual(batch[0][1]['code'], 'journal_rotated')
        self.assertEqual(batch[1][1].payload['event'], 'Undocked')

        # 2. NativeStatusFlowReader MUST NOT re-stamp a stale cached dict (unchanged source_ts_ns)
        #    across status_floor when floor_unacked is True; must wait for a fresh collector read!
        clock_sync = OfficialClockSync()
        now_box = {'dt': base_dt, 'ns': 1_000_000_000, 'src_ts': 1_000_000_000}
        st_dict = _status_snap(flags=(1 << 24) | (1 << 4), pips=(4, 4, 4), balance=790702).to_status_dict()
        st_reader = NativeStatusFlowReader(
            lambda: (st_dict, now_box['src_ts']),
            executable_path=exe,
            clock_sync=clock_sync,
            clock=lambda: now_box['dt'],
            monotonic_ns=lambda: now_box['ns'],
            heartbeat_interval_s=2.0,
        )
        self.assertEqual(len(st_reader.poll_samples()), 1)
        clock_sync.observe_status_floor(base_dt)
        # Next second (stamp_sec > floor -> floor_unacked=True), BUT collector is stalled (same src_ts)!
        now_box['dt'] = base_dt + timedelta(seconds=1)
        now_box['ns'] = 2_000_000_000
        self.assertEqual(st_reader.poll_samples(), [])
        # Once collector completes a genuinely fresh read (src_ts advances) -> immediate re-emission!
        now_box['src_ts'] = 2_000_000_000
        res = st_reader.poll_samples()
        self.assertEqual(len(res), 1)


class NativeMiningDataReaderTests(unittest.TestCase):
    """Offline tests for RefineryModule (NPC filter + switch_27c + jam) & ResourceIgnoreList."""

    def test_refinery_and_ignore_list_decode_and_filter_npcs(self) -> None:
        import struct
        from native.data_flow import (
            KNOWN_MINING_DATA_POOLS_BY_BUILD,
            NativeMiningDataReader,
        )

        mod_base = 0x7FF600000000

        class _MemSess:
            def __init__(self, bid: str) -> None:
                self.build_id = bid
                self.module_base = mod_base
                self.closed = False
                self.connection_failed = False
                self.packet_id = 1
                self.game = {'pid': 999, 'creation': '1', 'build_id': bid}
                self._mod: dict[int, bytes] = {}
                self._heap: dict[int, bytearray] = {}

            def put_mod(self, rva: int, data: bytes) -> None:
                self._mod[rva] = bytes(data)

            def put_heap(self, addr: int, data: bytes | bytearray) -> None:
                self._heap[addr] = bytearray(data)

            def module_batch(self, reqs):
                out = []
                for rva, sz in reqs:
                    raw = self._mod.get(rva)
                    if raw is None or len(raw) < sz:
                        raise ValueError(f'unmapped_mod:{hex(rva)}')
                    out.append(raw[:sz])
                return out

            def read(self, addr, size, _slot, _owner, _span):
                for base, buf in self._heap.items():
                    if base <= addr and addr + size <= base + len(buf):
                        off = addr - base
                        return bytes(buf[off:off + size])
                raise ValueError(f'unmapped_heap:{hex(addr)}+{hex(size)}')

            def begin(self, _c, _t, fast=False):
                del fast
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                self.packet_id = None

        def _ref_str(text: str) -> bytes:
            b = text.encode('utf-8')
            return struct.pack('<QQI', len(b), max(len(b), 16), 1) + b + b'\x00' + bytes(128)

        builds = (
            ('337337', 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd', 0x56554A8),
            ('4.5.0.2', 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae', 0x56557E8),
        )
        for label, build_id, mm_vt in builds:
            with self.subTest(build=label):
                specs = {sp.name: sp for sp in KNOWN_MINING_DATA_POOLS_BY_BUILD[build_id]}
                sess = _MemSess(build_id)
                off0 = 0x80
                player_mm_if = 0x22000010000
                npc_mm_if = 0x22000011000
                mm_raw = bytearray(0x80)
                struct.pack_into('<Q', mm_raw, 0, mod_base + mm_vt)
                sess.put_heap(player_mm_if, mm_raw)

                # CockpitDataComponent -> player_mm_if
                cd_sp = specs['CockpitDataComponent']
                cd_slab = 0x22000020000
                sess.put_mod(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
                cd_buf = bytearray(0x2000)
                struct.pack_into('<Q', cd_buf, 0x48, 0x2000)
                struct.pack_into('<Q', cd_buf, off0, mod_base + cd_sp.vtable_rva)
                struct.pack_into('<Q', cd_buf, off0 + 0xBE8, player_mm_if)
                sess.put_heap(cd_slab, cd_buf)

                def _install_desc(desc_addr: int, str_addr: int, *, sym: str = '', tok: str = '') -> None:
                    d = bytearray(0xB0)
                    if sym:
                        struct.pack_into('<Q', d, 0x08, str_addr)
                        sess.put_heap(str_addr, _ref_str(sym))
                    if tok:
                        struct.pack_into('<Q', d, 0x98, str_addr + 0x100)
                        sess.put_heap(str_addr + 0x100, _ref_str(tok))
                    sess.put_heap(desc_addr, d)

                d_plat, d_osm, d_bert, d_gall = 0x22000030000, 0x22000030200, 0x22000030400, 0x22000030600
                _install_desc(d_plat, 0x22000031000, sym='platinum')
                _install_desc(d_osm, 0x22000032000, tok='$osmium_name;')
                _install_desc(d_bert, 0x22000033000, sym='bertrandite')
                _install_desc(d_gall, 0x22000034000, tok='$gallite_name;')

                # RefineryModule slab: slot 0 = NPC (excluded!), slot 1 = Player 2-bin full + 1 unallocated -> JAMMED!
                ref_sp = specs['RefineryModule']
                ref_slab = 0x22000040000
                sess.put_mod(ref_sp.pool_rva + ref_sp.slab_offset, struct.pack('<Q', ref_slab))
                ref_buf = bytearray(0x2000)
                struct.pack_into('<Q', ref_buf, 0x48, 0x2000)
                struct.pack_into('<Q', ref_buf, off0, mod_base + ref_sp.vtable_rva)
                struct.pack_into('<Q', ref_buf, off0 + 0xB8, npc_mm_if)
                off1 = off0 + 0x340
                bins_arr = 0x22000048000
                unalloc_arr = 0x22000048200
                hopper_arr = 0x22000048400
                struct.pack_into('<Q', ref_buf, off1, mod_base + ref_sp.vtable_rva)
                struct.pack_into('<Q', ref_buf, off1 + 0xB8, player_mm_if)
                ref_buf[off1 + 0x2D4] = 1
                struct.pack_into('<QQQQ', ref_buf, off1 + 0x1F8, 1, 0, 1, hopper_arr)
                struct.pack_into('<QQQQ', ref_buf, off1 + 0x220, 1, 0, 1, unalloc_arr)
                struct.pack_into('<QQQQ', ref_buf, off1 + 0x240, 2, 0, 2, bins_arr)
                sess.put_heap(ref_slab, ref_buf)
                bins_exact = bytearray(32)
                struct.pack_into('<QB', bins_exact, 0, d_plat, 85)
                struct.pack_into('<QB', bins_exact, 16, d_osm, 40)
                sess.put_heap(bins_arr, bins_exact)
                unalloc_exact = bytearray(16)
                struct.pack_into('<QB', unalloc_exact, 0, d_bert, 25)
                sess.put_heap(unalloc_arr, unalloc_exact)
                hopper_exact = bytearray(16)
                struct.pack_into('<QB', hopper_exact, 0, d_plat, 15)
                sess.put_heap(hopper_arr, hopper_exact)

                # PlayerResourceIgnoreListComponent
                ign_sp = specs['PlayerResourceIgnoreListComponent']
                ign_slab = 0x22000050000
                ign_map = 0x22000058000
                sess.put_mod(ign_sp.pool_rva + ign_sp.slab_offset, struct.pack('<Q', ign_slab))
                ign_buf = bytearray(0x2000)
                struct.pack_into('<Q', ign_buf, 0x48, 0x2000)
                struct.pack_into('<Q', ign_buf, off0, mod_base + ign_sp.vtable_rva)
                struct.pack_into('<QQQ', ign_buf, off0 + 0x108, 2, 32, ign_map)
                sess.put_heap(ign_slab, ign_buf)
                ign_raw = bytearray(8 + 32 * 8)
                struct.pack_into('<Q', ign_raw, 0, (1 << 3) | (1 << 19))
                struct.pack_into('<Q', ign_raw, 8 + 3 * 8, d_gall)
                struct.pack_into('<Q', ign_raw, 8 + 19 * 8, d_bert)
                sess.put_heap(ign_map, ign_raw)

                reader = NativeMiningDataReader()
                ref_v, ign_v = reader.read_in_packet(sess, sess.game, build_id=build_id)
                self.assertIsNotNone(ref_v)
                assert ref_v is not None
                self.assertTrue(ref_v.installed)
                self.assertEqual(ref_v.capacity, 2)
                self.assertEqual(ref_v.occupied_bins, 2)
                self.assertEqual(ref_v.empty_bins, 0)
                self.assertTrue(ref_v.is_jammed)
                self.assertEqual([(b.name, b.fill_pct) for b in ref_v.bins], [('platinum', 85), ('osmium', 40)])
                self.assertEqual([(u.name, u.fill_pct) for u in ref_v.unallocated], [('bertrandite', 25)])
                self.assertEqual([(h.name, h.fill_pct) for h in ref_v.hopper], [('platinum', 15)])

                self.assertIsNotNone(ign_v)
                assert ign_v is not None
                self.assertEqual(ign_v.ignored_resources, ('bertrandite', 'gallite'))

                # Verify switch_27c == 0 path (bins at +0x288, unallocated at +0x260) with 1 empty bin -> NOT jammed
                ref_buf[off1 + 0x2D4] = 0
                bins_alt = bytearray(32)
                struct.pack_into('<QB', bins_alt, 0, d_plat, 50)
                struct.pack_into('<QB', bins_alt, 16, 0, 0)
                sess.put_heap(bins_arr, bins_alt)
                struct.pack_into('<QQQQ', ref_buf, off1 + 0x260, 1, 0, 1, unalloc_arr)
                struct.pack_into('<QQQQ', ref_buf, off1 + 0x288, 2, 0, 2, bins_arr)
                sess.put_heap(ref_slab, ref_buf)
                ref_v0, _ = reader.read_in_packet(sess, sess.game, build_id=build_id)
                assert ref_v0 is not None
                self.assertEqual(ref_v0.occupied_bins, 1)
                self.assertEqual(ref_v0.empty_bins, 1)
                self.assertFalse(ref_v0.is_jammed)

                # Genuine null RefineryModule pool slab (0) -> RefineryView(installed=False)
                sess.put_mod(ref_sp.pool_rva + ref_sp.slab_offset, struct.pack('<Q', 0))
                ref_null, _ = reader.read_in_packet(sess, sess.game, build_id=build_id)
                self.assertIsNotNone(ref_null)
                assert ref_null is not None
                self.assertFalse(ref_null.installed)

                # Non-null RefineryModule slab with heap read failure or truncated buffer -> fail closed (None)
                sess.put_mod(ref_sp.pool_rva + ref_sp.slab_offset, struct.pack('<Q', 0x22000099000))
                ref_err, _ = reader.read_in_packet(sess, sess.game, build_id=build_id)
                self.assertIsNone(ref_err)
                trunc_slab = 0x2200009A000
                trunc_buf = bytearray(0x100)
                struct.pack_into('<Q', trunc_buf, 0x48, 0x2000)
                sess.put_heap(trunc_slab, trunc_buf)
                sess.put_mod(ref_sp.pool_rva + ref_sp.slab_offset, struct.pack('<Q', trunc_slab))
                ref_trunc, _ = reader.read_in_packet(sess, sess.game, build_id=build_id)
                self.assertIsNone(ref_trunc)

                # Transient vector/descriptor read failure when cnt > 0 -> fail closed (None, not empty)
                sess.put_mod(ref_sp.pool_rva + ref_sp.slab_offset, struct.pack('<Q', ref_slab))
                bad_bins_buf = bytearray(ref_buf)
                struct.pack_into('<QQQQ', bad_bins_buf, off1 + 0x288, 2, 0, 2, 0x220000EE000)
                sess.put_heap(ref_slab, bad_bins_buf)
                ref_bad_vec, _ = reader.read_in_packet(sess, sess.game, build_id=build_id)
                self.assertIsNone(ref_bad_vec)

                bad_ign_raw = bytearray(8 + 32 * 8)
                struct.pack_into('<Q', bad_ign_raw, 0, (1 << 3))
                struct.pack_into('<Q', bad_ign_raw, 8 + 3 * 8, 0x220000FF000)
                sess.put_heap(ign_map, bad_ign_raw)
                _, ign_bad_desc = reader.read_in_packet(sess, sess.game, build_id=build_id)
                self.assertIsNone(ign_bad_desc)

                # Unknown build and minimal sessions without module_batch/read fail closed cleanly
                self.assertEqual(reader.read_in_packet(sess, sess.game, build_id='0' * 64), (None, None))
                self.assertEqual(
                    reader.read_in_packet(SimpleNamespace(module_base=sess.module_base), sess.game, build_id=build_id),
                    (None, None),
                )

    def test_data_flow_hub_leaves_unobserved_and_out_of_ship_mining_as_none(self) -> None:
        from native.data_flow import DataFlowHub, DataFlowSnapshot, RefineryView, ResourceIgnoreListView

        self.assertIsNone(DataFlowSnapshot().refinery)
        self.assertIsNone(DataFlowSnapshot().ignore_list)

        class _MinSess:
            module_base = 0x140000000
            packet_id = None

            def begin(self, *_a, **_k):
                self.packet_id = 1

            def begin_retry(self, *_a, **_k):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                self.packet_id = None

        class _FakeDS:
            def read_subtrees(self, *_a, **_k):
                return ['gameState'], {'gameState': {}}

            def invalidate(self):
                pass

        class _Noop:
            def read_in_packet(self, *_a, **_k):
                return None

            def read_fitted_modules_in_packet(self, *_a, **_k):
                return None

            def read_cargo_items_in_packet(self, *_a, **_k):
                return None

            def invalidate(self):
                pass

        mining_returns: list[tuple[RefineryView | None, ResourceIgnoreListView | None]] = [
            (None, None),
            (RefineryView(installed=True, capacity=6), ResourceIgnoreListView(ignored_resources=('gold',))),
            (None, None),
            (None, None),
        ]

        class _StubMining:
            def read_in_packet(self, *_a, **_k):
                return mining_returns.pop(0)

            def invalidate(self):
                pass

        hub = DataFlowHub()
        hub.datastore = _FakeDS()
        hub.entity_reader = _Noop()
        hub.loadout_reader = _Noop()
        hub.mission_reader = _Noop()
        hub.route_reader = _Noop()
        hub.mining_reader = _StubMining()
        hub._etds_subsystems = ('dummy',)
        game = {'pid': 1, 'creation': 1, 'build_id': 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'}

        # 1. Unobserved first poll -> refinery & ignore_list stay None (not fabricated)
        snap1 = hub.read_snapshot(_MinSess(), game, status_snapshot=SimpleNamespace(is_transient_zero_frame=False, flags=0, flags2=0))
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        self.assertIsNone(snap1.refinery)
        self.assertIsNone(snap1.ignore_list)

        # 2. Observed in main ship -> populated
        snap2 = hub.read_snapshot(_MinSess(), game, status_snapshot=SimpleNamespace(is_transient_zero_frame=False, flags=(1 << 24), flags2=0))
        assert snap2 is not None
        self.assertIsNotNone(snap2.refinery)
        self.assertTrue(snap2.refinery.installed)
        self.assertEqual(snap2.ignore_list.ignored_resources, ('gold',))

        # 3. Transient single miss while still in main ship -> retains previous observed value
        snap3 = hub.read_snapshot(_MinSess(), game, status_snapshot=SimpleNamespace(is_transient_zero_frame=False, flags=(1 << 24), flags2=0))
        assert snap3 is not None
        self.assertIsNotNone(snap3.refinery)
        self.assertEqual(snap3.ignore_list.ignored_resources, ('gold',))

        # 4. Disembarked / out of main ship (flags=0) -> clears stale ship mining state to None
        snap4 = hub.read_snapshot(_MinSess(), game, status_snapshot=SimpleNamespace(is_transient_zero_frame=False, flags=0, flags2=0))
        assert snap4 is not None
        self.assertIsNone(snap4.refinery)
        self.assertIsNone(snap4.ignore_list)


if __name__ == '__main__':
    unittest.main()
