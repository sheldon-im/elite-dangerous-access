"""Tests for the 6 newly registered companion JSONs and bilingual Journal fallback."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from elite_access.accessibility import AccessibilityEngine, FOCUS, INFO
from elite_access.assistive_controls import AssistiveController
from elite_access.i18n import use_language
from elite_access.journal_fallback import (
    OWNED_OR_SUPPRESSED_JOURNAL_EVENTS,
    format_journal_fallback,
)
from elite_access.official_data import CompanionJsonReader, OfficialClockSync
from elite_access.protocol import Observation
from elite_access.runtime.native_data_readers import NativeCompanionFlowReader
from elite_access.runtime.official_readers import select_official_readers
from native.hubs.build_support import DATA_FLOW_KINDS


class OfficialReadersSixCompanionsTests(unittest.TestCase):
    def test_registers_all_six_missing_companion_jsons_and_keeps_ram_bypass(self) -> None:
        new_six = (
            ('Market', 'Market.json', 'Market'),
            ('Outfitting', 'Outfitting.json', 'Outfitting'),
            ('Shipyard', 'Shipyard.json', 'Shipyard'),
            ('FCMaterials', 'FCMaterials.json', 'FCMaterials'),
            ('Backpack', 'Backpack.json', 'Backpack'),
            ('ShipLocker', 'ShipLocker.json', 'ShipLocker'),
        )
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp)
            provider = SimpleNamespace(
                drain_data_flow_events=lambda: [],
                latest_native_status_dict=lambda: None,
            )
            _readers, companions = select_official_readers(
                DATA_FLOW_KINDS,
                journal_dir=jdir,
                clock_sync=OfficialClockSync(),
                provider=provider,
                executable_path=Path(__file__).resolve(),
                latest_data_flow_snapshot=lambda: None,
                status_enrichment=lambda: None,
            )
            comp_map = dict(companions)
            for ram_name in ('Cargo', 'NavRoute', 'ModulesInfo'):
                self.assertIsInstance(comp_map[ram_name], NativeCompanionFlowReader)

            stamp = '2026-12-29T12:00:00Z'
            for comp_name, filename, event_name in new_six:
                reader = comp_map[comp_name]
                self.assertIsInstance(reader, CompanionJsonReader)
                (jdir / filename).write_text(
                    json.dumps({'timestamp': stamp, 'event': event_name, 'Items': [{'Name': 'Item'}]}),
                    encoding='utf-8',
                )
                snap = reader.poll_snapshot()
                self.assertIsNotNone(snap, f'{comp_name} failed to poll {filename}')
                assert snap is not None
                self.assertEqual(snap.kind, event_name)
                self.assertEqual(snap.payload['event'], event_name)


class JournalFallbackTests(unittest.TestCase):
    _UNOWNED_SHIP_EVENTS: tuple[tuple[str, dict], ...] = (
        ('CodexEntry', {'Name_Localised': 'Water Geysers', 'IsNewEntry': True, 'VoucherAmount': 50000}),
        ('ColonisationSystemClaim', {'StarSystem': 'Synuefe AA-A h1'}),
        ('EngineerCraft', {'Engineer': 'Felicity Farseer', 'BlueprintName': 'FSD_LongRange', 'Level': 5}),
        ('DiscoveryScan', {'SystemAddress': 123, 'Bodies': 7}),
        ('BuyExplorationData', {'System': 'Lave', 'Cost': 1000}),
        ('DatalinkVoucher', {'PayeeFaction': 'Pilots Federation', 'Reward': 12500}),
        ('ColonisationConstructionDepot', {'ConstructionProgress': 0.45}),
        ('SearchAndRescue', {'Name_Localised': 'Occupied Escape Pod', 'Count': 2, 'Reward': 30000}),
        ('FCMaterials', {'CarrierName': 'K7G-22T', 'Items': []}),
        ('PowerplayVoucherRedeem', {'Power': 'Aisling Duval', 'Type_Localised': 'Media Materials', 'Count': 10}),
        ('EngineerContribution', {'Engineer': 'Elvira Martuuk', 'Commodity_Localised': 'Soontill Relics', 'Quantity': 3}),
        ('ScientificResearch', {'Name_Localised': 'Guardian Relic', 'Count': 1}),
        ('TechnologyBroker', {'BrokerType': 'Guardian', 'ItemsUnlocked': [{'Name_Localised': 'Guardian FSD Booster'}]}),
        ('CarrierDepositFuel', {'Amount': 150, 'Total': 850}),
        ('CarrierBuy', {'Callsign': 'X12-ABC', 'Location': 'Dromi', 'Price': 5000000000}),
        ('MaterialTrade', {
            'TraderType': 'Manufactured',
            'Paid': {'Material_Localised': 'Heat Conduction Wiring', 'Quantity': 6},
            'Received': {'Material_Localised': 'Heat Vanes', 'Quantity': 1},
        }),
        ('CollectItems', {'Name_Localised': 'Optical Lens', 'Count': 2, 'Stolen': False}),
        ('JoinACrew', {'Captain': 'CMDR Nova'}),
        ('NpcCrewPaidWage', {'NpcCrewName': 'Avery', 'Amount': 12000}),
        ('NpcCrewRank', {'NpcCrewName': 'Avery', 'RankCombat': 4}),
        ('FactionKillBond', {'AwardingFaction': 'Federal Navy', 'Reward': 80000}),
        ('CarrierJumpRequest', {'SystemName': 'Sol', 'Body': 'Sol'}),
        ('CommunityGoal', {'CurrentGoals': [{'Title': 'Support Trailblazer'}]}),
        ('WingJoin', {'Name': 'CMDR Wingmate'}),
        ('CommunityGoalDiscard', {'Name': 'Support Trailblazer', 'System': 'Sol'}),
        ('CommunityGoalJoin', {'Name': 'Support Trailblazer', 'System': 'Sol'}),
        ('LaunchFighter', {'Loadout': 'Fixed Beam'}),
        ('CargoTransfer', {'Transfers': [{'Type_Localised': 'Tritium', 'Count': 25, 'Direction': 'tocarrier'}]}),
        ('JetConeDamage', {'Module_Localised': 'Frame Shift Drive'}),
        ('TraderSell', {'Type_Localised': 'Gold', 'Count': 4, 'TotalSale': 180000}),
        ('CapShipBond', {'AwardingFaction': 'Empire', 'Reward': 500000}),
        ('SendText', {'To_Localised': 'CMDR Wingmate', 'Message': 'Ready'}),
        ('CarrierNameChange', {'Name': 'Horizon One', 'Callsign': 'X12-ABC'}),
        ('CarrierStats', {'Name': 'Horizon One'}),
        ('CarrierTradeOrder', {'Commodity_Localised': 'Tritium', 'PurchaseOrder': 500, 'Price': 55000}),
        ('CrewHire', {'Name': 'Avery', 'Cost': 150000}),
        ('SetUserShipName', {'UserShipName': 'Starlight', 'UserShipId': 'SH-01'}),
        ('Bounty', {'Target_Localised': 'Pirate', 'TotalReward': 42000}),
        ('NewCommander', {'Name': 'CMDR Sheldon'}),
    )

    def setUp(self) -> None:
        self.now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        self.seq = 0

    def _obs(self, event: str, payload: dict) -> Observation:
        self.seq += 1
        self.now += timedelta(seconds=1)
        return Observation(
            'build-1',
            'sess-1',
            self.seq,
            self.now.isoformat(),
            'journal',
            event,
            {'event': event, 'timestamp': self.now.isoformat(), **payload},
        )

    def test_unowned_ship_events_speak_bilingually_without_tokens_or_unknown_guesses(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                engine = AccessibilityEngine(now=lambda: self.now)
                for event, payload in self._UNOWNED_SHIP_EVENTS:
                    msgs = engine.consume(self._obs(event, payload))
                    self.assertEqual(len(msgs), 1, f'{lang} {event} produced {msgs!r}')
                    self.assertEqual(msgs[0].priority, INFO)
                    self.assertTrue(msgs[0].text.strip())
                    self.assertNotIn('$', msgs[0].text)
                    self.assertNotIn('unknown', msgs[0].text.lower())

                # Raw unresolved $-tokens must be stripped cleanly without leaking $...; or guessing 'unknown'.
                token_payload = {
                    'Name': '$Codex_Ent_Unknown_Name;',
                    'Name_Localised': '$Codex_Ent_Unknown_Name;',
                    'System': '$STAR_SYSTEM_TOKEN;',
                    'Module': '$int_hyperdrive_name;',
                    'Module_Localised': '$int_hyperdrive_name;',
                    'Engineer': '$ENG_RAW;',
                    'BlueprintName': '$BP_RAW;',
                    'Target_Localised': '$SHIP_RAW;',
                }
                for event, _ in self._UNOWNED_SHIP_EVENTS:
                    res = format_journal_fallback(event, token_payload)
                    self.assertIsNotNone(res, f'{lang} {event} failed token fallback')
                    assert res is not None
                    text, prio = res
                    self.assertEqual(prio, INFO)
                    self.assertTrue(text.strip())
                    self.assertNotIn('$', text)
                    self.assertNotIn(';', text)
                    self.assertNotIn('unknown', text.lower())

    def test_no_double_speak_and_downstream_suppression_integrity(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                engine = AccessibilityEngine(now=lambda: self.now)
                controller = AssistiveController(engine, verbosity='normal', mode='product')

                # Owned events handled by ShipOperationFeedback / ExplorationSpeech / MiningMonitor
                # MUST be excluded from journal_fallback so they never double-speak or bypass filters.
                owned_cases = (
                    ('FSSDiscoveryScan', {'Progress': 0.5, 'BodyCount': 8, 'NonBodyCount': 2}),
                    ('FSSAllBodiesFound', {'SystemName': 'Sol', 'Count': 8}),
                    ('FSSBodySignals', {
                        'BodyName': 'Sol 1', 'BodyID': 1, 'SystemAddress': 1,
                        'Signals': [{'Type_Localised': 'Biological', 'Count': 2}],
                    }),
                    ('FSSSignalDiscovered', {'SystemAddress': 1, 'SignalName': 'Jameson Memorial', 'IsStation': True, 'SignalType': 'Station'}),
                    ('SAAScanComplete', {'BodyName': 'Sol 1', 'BodyID': 1, 'SystemAddress': 1, 'ProbesUsed': 4, 'EfficiencyTarget': 6}),
                    ('SAASignalsFound', {'BodyName': 'Sol 1', 'BodyID': 1, 'SystemAddress': 1, 'Signals': [{'Type_Localised': 'Biological', 'Count': 2}]}),
                    ('Scan', {'ScanType': 'Detailed', 'BodyName': 'Sol 1', 'BodyID': 1, 'StarSystem': 'Sol', 'PlanetClass': 'Icy body'}),
                    ('ShipTargeted', {'TargetLocked': True, 'Ship_Localised': 'Cobra Mk III'}),
                    ('CommitCrime', {'CrimeType': 'assault', 'Bounty': 400}),
                    ('RepairDrone', {'HullRepaired': 50.0}),
                    ('SellExplorationData', {'TotalEarnings': 120000}),
                    ('MultiSellExplorationData', {'TotalEarnings': 250000}),
                    ('PowerplayJoin', {'Power': 'Aisling Duval'}),
                    ('PowerplayMerits', {'Power': 'Aisling Duval', 'MeritsGained': 100, 'TotalMerits': 500}),
                    ('PowerplayFastTrack', {'Power': 'Aisling Duval', 'Cost': 10000}),
                    ('FSDJump', {'StarSystem': 'Sol', 'FuelLevel': 12.0}),
                )
                for event, payload in owned_cases:
                    self.assertIn(event, OWNED_OR_SUPPRESSED_JOURNAL_EVENTS)
                    self.assertIsNone(format_journal_fallback(event, payload))
                    msgs = controller.consume(self._obs(event, payload))
                    self.assertTrue(msgs, f'{lang} {event} produced no messages')
                    fallback_msgs = [m for m in msgs if m.key == f'journal:{event}' and event != 'FSDJump']
                    self.assertEqual(fallback_msgs, [], f'{lang} {event} double-spoke via fallback: {msgs!r}')

                # Intentionally suppressed downstream sub-cases MUST remain completely silent.
                silent_cases = (
                    ('Scan', {'ScanType': 'AutoScan', 'BodyName': 'Sol', 'BodyID': 0, 'StarSystem': 'Sol', 'StarType': 'G'}),
                    ('FSSSignalDiscovered', {'SystemAddress': 1, 'SignalName': 'X12-ABC', 'IsStation': True, 'SignalType': 'FleetCarrier'}),
                    ('ProspectedAsteroid', {'Content': '$AsteroidMaterialContent_High;', 'Remaining': 100.0, 'Materials': []}),
                    ('CarrierJump', {'StarSystem': 'Colonia', 'SystemAddress': 99}),
                    ('PowerplayMerits', {'Power': '$UNRESOLVED;'}),
                )
                for event, payload in silent_cases:
                    self.assertIsNone(format_journal_fallback(event, payload))
                    self.assertEqual(controller.consume(self._obs(event, payload)), [], f'{lang} {event} should stay silent')

    def test_noise_events_suppressed_and_quiet_mode_filters_fallback(self) -> None:
        noise_events = (
            'Fileheader', 'Music', 'Materials', 'LoadGame', 'Location',
            'Missions', 'Loadout', 'ShipyardSwap', 'StoredShips', 'StoredModules',
            'Statistics', 'Commander', 'Rank', 'Progress', 'Reputation',
            'SquadronStartup', 'Powerplay', 'Shutdown',
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                engine = AccessibilityEngine(now=lambda: self.now)
                for ev in noise_events:
                    self.assertIn(ev, OWNED_OR_SUPPRESSED_JOURNAL_EVENTS)
                    self.assertIsNone(format_journal_fallback(ev, {'Name': 'Test'}))
                    self.assertEqual(engine.consume(self._obs(ev, {'MusicTrack': 'NoTrack'})), [])

                # Quiet mode suppresses INFO fallback cues while preserving CRITICAL alerts.
                quiet_engine = AccessibilityEngine(now=lambda: self.now)
                quiet_ctrl = AssistiveController(quiet_engine, verbosity='quiet', mode='product')
                self.assertEqual(
                    quiet_ctrl.consume(self._obs('CodexEntry', {'Name_Localised': 'Water Geysers'})),
                    [],
                )
                self.assertEqual(
                    quiet_ctrl.consume(self._obs('EngineerCraft', {'Engineer': 'Farseer', 'Level': 3})),
                    [],
                )
                died = quiet_ctrl.consume(self._obs('Died', {}))
                self.assertEqual([m.key for m in died], ['journal:Died'])
                self.assertGreaterEqual(died[0].priority, FOCUS)


if __name__ == '__main__':
    unittest.main()
