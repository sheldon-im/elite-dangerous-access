"""Offline unit tests for opt-in anonymized EDDN contributor (KO & EN)."""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
import urllib.error

from elite_access.eddn_contributor import (
    EDDN_GATEWAY_URL,
    EDDN_SOFTWARE_NAME,
    EDDN_SOFTWARE_VERSION,
    SCHEMA_COMMODITY_V3,
    SCHEMA_JOURNAL_V1,
    SCHEMA_OUTFITTING_V2,
    SCHEMA_SHIPYARD_V2,
    EddnContributor,
    anonymize_uploader_id,
    is_live_game_version,
    normalize_commodity_name,
)
from elite_access.launcher_settings import LauncherSettings
from elite_access.runtime.worker import ProductWorker


class EddnContributorTests(unittest.TestCase):
    def _make_recording_transport(self, *, status: int = 200, error: Exception | None = None):
        uploads: list[tuple[str, dict, dict[str, str]]] = []

        def _transport(url: str, body: bytes, headers: dict[str, str], timeout_s: float) -> int:
            self.assertEqual(headers.get('Content-Encoding'), 'gzip')
            self.assertIn(EDDN_SOFTWARE_NAME, headers.get('User-Agent', ''))
            self.assertGreater(timeout_s, 0.0)
            decoded = json.loads(gzip.decompress(body).decode('utf-8'))
            if error is not None:
                raise error
            uploads.append((url, decoded, dict(headers)))
            return status

        return uploads, _transport

    def test_helpers_anonymization_live_version_and_commodity_normalization(self) -> None:
        uid = anonymize_uploader_id('CMDR Sheldon')
        self.assertEqual(len(uid), 32)
        self.assertNotIn('Sheldon', uid)
        self.assertEqual(uid, anonymize_uploader_id('CMDR Sheldon'))
        self.assertEqual(anonymize_uploader_id('  '), '')

        self.assertTrue(is_live_game_version('4.4.2.1'))
        self.assertTrue(is_live_game_version('4.5.0.0'))
        self.assertFalse(is_live_game_version('3.8.0.409'))
        self.assertFalse(is_live_game_version('4.5.0.0 Beta 1'))
        self.assertFalse(is_live_game_version('4.0.0.0 Alpha'))
        self.assertFalse(is_live_game_version(''))
        self.assertFalse(is_live_game_version(None))

        self.assertEqual(normalize_commodity_name('$Gold_Name;'), 'gold')
        self.assertEqual(normalize_commodity_name('$palladium_name;'), 'palladium')
        self.assertEqual(normalize_commodity_name('HydrogenFuel'), 'hydrogenfuel')
        self.assertEqual(normalize_commodity_name(''), '')

    def test_disabled_by_default_spawns_no_thread_and_never_uploads(self) -> None:
        uploads, transport = self._make_recording_transport()
        contrib = EddnContributor(transport=transport)
        self.addCleanup(contrib.close)

        self.assertFalse(contrib.enabled)
        self.assertIsNone(contrib._thread)
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:00Z',
            'event': 'Fileheader',
            'gameversion': '4.4.2.1',
            'build': 'r305123/r0',
            'Horizons': True,
            'Odyssey': True,
        }))
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:05Z',
            'event': 'FSDJump',
            'StarSystem': 'Sol',
            'StarPos': [0.0, 0.0, 0.0],
            'SystemAddress': 10477373803,
        }))
        self.assertIsNone(contrib._thread)
        self.assertEqual(uploads, [])

    def test_journal_v1_scrubs_localised_and_disallowed_fields_and_injects_context(self) -> None:
        uploads, transport = self._make_recording_transport()
        contrib = EddnContributor(enabled=True, transport=transport)
        self.addCleanup(contrib.close)

        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:00Z',
            'event': 'Fileheader',
            'gameversion': '4.4.2.1',
            'build': 'r305123/r0',
            'Horizons': True,
            'Odyssey': False,
        })
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:01Z',
            'event': 'LoadGame',
            'FID': 'F1234567',
            'Commander': 'SecretCmdrName',
            'Horizons': True,
            'Odyssey': False,
            'GameMode': 'Solo',
        })
        enq_jump = contrib.on_journal_event({
            'timestamp': '2026-12-15T08:01:00Z',
            'event': 'FSDJump',
            'StarSystem': 'Sol',
            'StarPos': [0.0, 0.0, 0.0],
            'SystemAddress': 10477373803,
            'SystemAllegiance': 'Federation',
            'SystemEconomy': '$economy_Service;',
            'SystemEconomy_Localised': 'Service',
            'FuelUsed': 1.25,
            'FuelLevel': 14.75,
            'JumpDist': 8.42,
            'BoostUsed': True,
            'Wanted': True,
            'ActiveFine': True,
            'Factions': [{
                'Name': 'Mother Gaia',
                'FactionState': 'Boom',
                'FactionState_Localised': 'Boom',
                'MyReputation': 88.5,
                'HomeSystem': 'Sol',
                'HappiestSystem': 'Sol',
                'SquadronFaction': True,
            }],
        })
        self.assertTrue(enq_jump)

        # Docked event missing StarPos gets StarPos injected from FSDJump context
        enq_dock = contrib.on_journal_event({
            'timestamp': '2026-12-15T08:02:00Z',
            'event': 'Docked',
            'StationName': 'Abraham Lincoln',
            'MarketID': 128000001,
            'StarSystem': 'Sol',
            'SystemAddress': 10477373803,
            'StationEconomy': '$economy_Service;',
            'StationEconomy_Localised': 'Service',
            'StationEconomies': [{'Name': '$economy_Service;', 'Name_Localised': 'Service', 'Proportion': 1.0}],
            'ActiveFine': True,
            'CockpitBreach': True,
            'Wanted': False,
        })
        self.assertTrue(enq_dock)

        # Unlisted personal event must be ignored
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:02:10Z',
            'event': 'MissionAccepted',
            'Name': 'Mission_Courier',
        }))

        # Duplicate exact Docked payload is deduplicated
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:02:00Z',
            'event': 'Docked',
            'StationName': 'Abraham Lincoln',
            'MarketID': 128000001,
            'StarSystem': 'Sol',
            'SystemAddress': 10477373803,
            'StationEconomy': '$economy_Service;',
            'StationEconomy_Localised': 'Service',
            'StationEconomies': [{'Name': '$economy_Service;', 'Name_Localised': 'Service', 'Proportion': 1.0}],
        }))

        self.assertTrue(contrib.flush(timeout_s=2.0))
        self.assertEqual(len(uploads), 2)

        url0, env0, _hdr0 = uploads[0]
        self.assertEqual(url0, EDDN_GATEWAY_URL)
        self.assertEqual(env0['$schemaRef'], SCHEMA_JOURNAL_V1)
        self.assertEqual(env0['header']['uploaderID'], anonymize_uploader_id('F1234567'))
        self.assertNotIn('SecretCmdrName', json.dumps(env0))
        self.assertEqual(env0['header']['softwareName'], EDDN_SOFTWARE_NAME)
        self.assertEqual(env0['header']['softwareVersion'], EDDN_SOFTWARE_VERSION)
        self.assertEqual(env0['header']['gameversion'], '4.4.2.1')
        self.assertEqual(env0['header']['gamebuild'], 'r305123/r0')

        m0 = env0['message']
        self.assertEqual(m0['event'], 'FSDJump')
        self.assertTrue(m0['horizons'])
        self.assertFalse(m0['odyssey'])
        for forbidden in ('FuelUsed', 'FuelLevel', 'JumpDist', 'BoostUsed', 'Wanted', 'ActiveFine', 'SystemEconomy_Localised'):
            self.assertNotIn(forbidden, m0)
        fac0 = m0['Factions'][0]
        self.assertEqual(fac0['Name'], 'Mother Gaia')
        for f_bad in ('MyReputation', 'HomeSystem', 'HappiestSystem', 'SquadronFaction', 'FactionState_Localised'):
            self.assertNotIn(f_bad, fac0)

        m1 = uploads[1][1]['message']
        self.assertEqual(m1['event'], 'Docked')
        self.assertEqual(m1['StarPos'], [0.0, 0.0, 0.0])
        self.assertNotIn('ActiveFine', m1)
        self.assertNotIn('CockpitBreach', m1)
        self.assertNotIn('Name_Localised', m1['StationEconomies'][0])
        self.assertEqual(contrib.status()['sent'], 2)

    def test_commodity_outfitting_and_shipyard_schemas_and_mid_session_seed(self) -> None:
        uploads, transport = self._make_recording_transport()
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            # Seed mid-session from existing Journal log
            (jdir / 'Journal.2026-12-15T080000.01.log').write_text(
                '\n'.join([
                    json.dumps({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '4.4.2.1', 'build': 'r305123/r0', 'Horizons': True, 'Odyssey': True}),
                    json.dumps({'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'FID': 'F999', 'Commander': 'PilotX', 'Horizons': True, 'Odyssey': True, 'GameMode': 'Solo'}),
                ]) + '\n',
                encoding='utf-8',
            )
            (jdir / 'Market.json').write_text(json.dumps({
                'timestamp': '2026-12-15T08:05:00Z',
                'event': 'Market',
                'MarketID': 3228822784,
                'StationName': 'Abraham Lincoln',
                'StationType': 'Orbis',
                'StarSystem': 'Sol',
                'Items': [
                    {
                        'id': 128049152,
                        'Name': '$Gold_Name;',
                        'Name_Localised': 'Gold',
                        'Category': '$MARKET_category_metals;',
                        'BuyPrice': 46000,
                        'SellPrice': 45000,
                        'MeanPrice': 45500,
                        'StockBracket': 2,
                        'DemandBracket': 0,
                        'Stock': 1200,
                        'Demand': 1,
                        'Consumer': False,
                        'Producer': True,
                        'Rare': False,
                    },
                    {
                        'id': 128049999,
                        'Name': '$Drones_Name;',
                        'Category': '$MARKET_category_nonmarketable;',
                        'BuyPrice': 101,
                        'SellPrice': 101,
                        'MeanPrice': 101,
                        'StockBracket': 2,
                        'DemandBracket': 0,
                        'Stock': 999,
                        'Demand': 0,
                    },
                    {
                        'id': 128049888,
                        'Name': '$Narcotics_Name;',
                        'Category': '$MARKET_category_legal_drugs;',
                        'Legality': 'Illegal',
                        'BuyPrice': 0,
                        'SellPrice': 9000,
                        'MeanPrice': 5000,
                        'StockBracket': 0,
                        'DemandBracket': 2,
                        'Stock': 0,
                        'Demand': 50,
                    },
                ],
            }), encoding='utf-8')
            (jdir / 'Outfitting.json').write_text(json.dumps({
                'timestamp': '2026-12-15T08:05:10Z',
                'event': 'Outfitting',
                'MarketID': 3228822784,
                'StationName': 'Abraham Lincoln',
                'StarSystem': 'Sol',
                'Items': [
                    {'id': 1, 'Name': 'Int_Engine_Size3_Class5', 'BuyPrice': 500000},
                    {'id': 2, 'Name': 'Hpt_PulseLaser_Fixed_Small', 'BuyPrice': 2200},
                    {'id': 3, 'Name': 'Sidewinder_Armour_Grade2', 'BuyPrice': 12000},
                    {'id': 4, 'Name': 'PaintJob_Sidewinder_Red', 'BuyPrice': 0},
                    {'id': 5, 'Name': 'Hpt_PowerPlay_Special', 'sku': 'POWERPLAY_ONLY', 'BuyPrice': 1000},
                ],
            }), encoding='utf-8')
            (jdir / 'Shipyard.json').write_text(json.dumps({
                'timestamp': '2026-12-15T08:05:20Z',
                'event': 'Shipyard',
                'MarketID': 3228822784,
                'StationName': 'Abraham Lincoln',
                'StarSystem': 'Sol',
                'PriceList': [
                    {'id': 1, 'ShipType': 'SideWinder', 'ShipPrice': 32000},
                    {'id': 2, 'ShipType': 'CobraMkIII', 'ShipPrice': 349718},
                    {'id': 3, 'ShipType': 'CobraMkIV', 'ShipPrice': 764720},
                ],
            }), encoding='utf-8')

            contrib = EddnContributor(enabled=True, journal_dir=jdir, transport=transport)
            self.addCleanup(contrib.close)

            self.assertTrue(contrib.on_journal_event({'timestamp': '2026-12-15T08:05:00Z', 'event': 'Market', 'MarketID': 3228822784}))
            # Mismatched MarketID must fail closed
            self.assertFalse(contrib.on_journal_event({'timestamp': '2026-12-15T08:05:01Z', 'event': 'Market', 'MarketID': 999999}))
            self.assertTrue(contrib.on_journal_event({'timestamp': '2026-12-15T08:05:10Z', 'event': 'Outfitting', 'MarketID': 3228822784}))
            self.assertTrue(contrib.on_journal_event({'timestamp': '2026-12-15T08:05:20Z', 'event': 'Shipyard', 'MarketID': 3228822784}))
            self.assertTrue(contrib.flush(timeout_s=2.0))

        self.assertEqual(len(uploads), 3)
        by_schema = {env['$schemaRef']: env['message'] for _u, env, _h in uploads}
        self.assertIn(SCHEMA_COMMODITY_V3, by_schema)
        self.assertIn(SCHEMA_OUTFITTING_V2, by_schema)
        self.assertIn(SCHEMA_SHIPYARD_V2, by_schema)

        cmsg = by_schema[SCHEMA_COMMODITY_V3]
        self.assertEqual(cmsg['systemName'], 'Sol')
        self.assertEqual(cmsg['stationName'], 'Abraham Lincoln')
        self.assertEqual(cmsg['marketId'], 3228822784)
        self.assertEqual(len(cmsg['commodities']), 1)
        self.assertEqual(set(cmsg['commodities'][0].keys()), {
            'name', 'meanPrice', 'buyPrice', 'stock', 'stockBracket', 'sellPrice', 'demand', 'demandBracket',
        })
        self.assertEqual(cmsg['commodities'][0]['name'], 'gold')

        omsg = by_schema[SCHEMA_OUTFITTING_V2]
        self.assertEqual(omsg['modules'], [
            'Hpt_PulseLaser_Fixed_Small',
            'Int_Engine_Size3_Class5',
            'Sidewinder_Armour_Grade2',
        ])

        smsg = by_schema[SCHEMA_SHIPYARD_V2]
        self.assertEqual(smsg['ships'], ['CobraMkIII', 'SideWinder'])

    def test_legacy_beta_and_cqc_fail_closed_and_backoff_handles_errors(self) -> None:
        uploads, transport = self._make_recording_transport()
        contrib = EddnContributor(enabled=True, transport=transport)
        self.addCleanup(contrib.close)

        # Legacy 3.8 rejected
        contrib.on_journal_event({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '3.8.0.409'})
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:05Z', 'event': 'FSDJump',
            'StarSystem': 'Sol', 'StarPos': [0.0, 0.0, 0.0], 'SystemAddress': 1,
        }))

        # Live 4.x in CQC rejected
        contrib.on_journal_event({'timestamp': '2026-12-15T08:00:06Z', 'event': 'LoadGame', 'gameversion': '4.4.2.1', 'GameMode': 'CQC'})
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:07Z', 'event': 'FSDJump',
            'StarSystem': 'Sol', 'StarPos': [0.0, 0.0, 0.0], 'SystemAddress': 1,
        }))
        self.assertEqual(uploads, [])

        # Live toggle off stops thread cleanly
        contrib.set_enabled(False)
        self.assertFalse(contrib.enabled)
        self.assertIsNone(contrib._thread)

        # Transport error increments failed count & engages backoff without raising
        now_t = [100.0]
        _u2, err_transport = self._make_recording_transport(
            error=urllib.error.HTTPError(EDDN_GATEWAY_URL, 429, 'Too Many Requests', {}, None),
        )
        c_err = EddnContributor(enabled=True, transport=err_transport, clock=lambda: now_t[0])
        self.addCleanup(c_err.close)
        c_err.on_journal_event({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '4.4.2.1'})
        c_err.on_journal_event({
            'timestamp': '2026-12-15T08:00:01Z',
            'event': 'LoadGame',
            'GameMode': 'Solo',
        })
        self.assertTrue(c_err.on_journal_event({
            'timestamp': '2026-12-15T08:00:05Z', 'event': 'FSDJump',
            'StarSystem': 'Sol', 'StarPos': [0.0, 0.0, 0.0], 'SystemAddress': 1,
        }))
        self.assertTrue(c_err.flush(timeout_s=2.0))
        st = c_err.status()
        self.assertEqual(st['sent'], 0)
        self.assertEqual(st['failed'], 1)
        self.assertEqual(st['last_error'], 'http_429')

    def test_atomic_system_context_ignores_non_authoritative_and_partial_events(self) -> None:
        uploads, transport = self._make_recording_transport()
        contrib = EddnContributor(enabled=True, transport=transport)
        self.addCleanup(contrib.close)

        contrib.on_journal_event({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '4.4.2.1'})
        contrib.on_journal_event({'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'GameMode': 'Open'})

        # Non-authoritative events must never seed system context
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:02Z',
            'event': 'FSDTarget',
            'StarSystem': 'Beagle Point',
            'StarPos': [100.0, 200.0, 300.0],
            'SystemAddress': 999,
        })
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:03Z',
            'event': 'StartJump',
            'StarSystem': 'Colonia',
            'StarPos': [50.0, 60.0, 70.0],
            'SystemAddress': 888,
        })
        self.assertIsNone(contrib._star_system)
        self.assertIsNone(contrib._star_pos)
        self.assertIsNone(contrib._system_address)

        # Docked without authoritative system tuple fails closed
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:04Z',
            'event': 'Docked',
            'StationName': 'Orphan Station',
            'MarketID': 111,
        }))

        # Authoritative Location sets all three fields atomically
        self.assertTrue(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:05Z',
            'event': 'Location',
            'StarSystem': 'Sol',
            'StarPos': [0.0, 0.0, 0.0],
            'SystemAddress': 10477373803,
        }))

        # Partial authoritative events must not overwrite any component
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:06Z',
            'event': 'FSDJump',
            'StarSystem': 'Achenar',
            'StarPos': [67.5, -119.4, 24.8],
            # SystemAddress missing
        })
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:07Z',
            'event': 'CarrierJump',
            'StarSystem': 'Shinrarta Dezhra',
            'StarPos': [float('nan'), 0.0, 0.0],
            'SystemAddress': 3932277478106,
        })
        self.assertEqual(contrib._star_system, 'Sol')
        self.assertEqual(contrib._star_pos, [0.0, 0.0, 0.0])
        self.assertEqual(contrib._system_address, 10477373803)

        # Complete CarrierJump updates all three atomically
        self.assertTrue(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:08Z',
            'event': 'CarrierJump',
            'StarSystem': 'Achenar',
            'StarPos': [67.5, -119.4, 24.8],
            'SystemAddress': 204628489626,
        }))
        self.assertTrue(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:09Z',
            'event': 'Docked',
            'StationName': 'Baker Terminal',
            'MarketID': 222,
        }))
        self.assertTrue(contrib.flush(timeout_s=2.0))
        dock_msg = uploads[-1][1]['message']
        self.assertEqual(dock_msg['StarSystem'], 'Achenar')
        self.assertEqual(dock_msg['StarPos'], [67.5, -119.4, 24.8])
        self.assertEqual(dock_msg['SystemAddress'], 204628489626)

    def test_session_resets_and_strict_game_mode_allowlist(self) -> None:
        uploads, transport = self._make_recording_transport()
        contrib = EddnContributor(enabled=True, transport=transport)
        self.addCleanup(contrib.close)

        # Missing GameMode, Training, and CQC must all be refused
        contrib.on_journal_event({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '4.4.2.1'})
        for bad_mode in (None, 'Training', 'CQC', 'UnknownMode'):
            lg = {'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame'}
            if bad_mode is not None:
                lg['GameMode'] = bad_mode
            contrib.on_journal_event(lg)
            self.assertFalse(contrib.status()['live_eligible'])
            self.assertFalse(contrib.on_journal_event({
                'timestamp': '2026-12-15T08:00:02Z',
                'event': 'FSDJump',
                'StarSystem': 'Sol',
                'StarPos': [0.0, 0.0, 0.0],
                'SystemAddress': 1,
            }))

        # Allowlisted modes (Open, Solo, Group) succeed
        for idx, good_mode in enumerate(('Open', 'Solo', 'Group')):
            contrib.on_journal_event({'timestamp': f'2026-12-15T08:01:0{idx}Z', 'event': 'LoadGame', 'GameMode': good_mode})
            self.assertTrue(contrib.status()['live_eligible'])
            self.assertIsNone(contrib._star_system)
            self.assertIsNone(contrib._star_pos)
            self.assertIsNone(contrib._system_address)
            self.assertTrue(contrib.on_journal_event({
                'timestamp': f'2026-12-15T08:01:1{idx}Z',
                'event': 'FSDJump',
                'StarSystem': f'Sys{idx}',
                'StarPos': [float(idx), 0.0, 0.0],
                'SystemAddress': 10 + idx,
            }))

        # Fileheader(part=2) preserves session & system context
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:02:00Z',
            'event': 'Fileheader',
            'part': 2,
            'gameversion': '4.4.2.1',
            'build': 'r305124/r0',
        })
        self.assertTrue(contrib.status()['live_eligible'])
        self.assertEqual(contrib._star_system, 'Sys2')

        # Fileheader(part=1) resets session & system context
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:03:00Z',
            'event': 'Fileheader',
            'part': 1,
            'gameversion': '4.4.2.1',
        })
        self.assertFalse(contrib.status()['live_eligible'])
        self.assertIsNone(contrib._game_mode)
        self.assertIsNone(contrib._star_system)
        self.assertIsNone(contrib._uploader_id)

        # Shutdown resets session & system context and marks session ended
        contrib.on_journal_event({'timestamp': '2026-12-15T08:04:00Z', 'event': 'LoadGame', 'GameMode': 'Solo', 'FID': 'F1'})
        contrib.on_journal_event({
            'timestamp': '2026-12-15T08:04:01Z',
            'event': 'Location',
            'StarSystem': 'Sol',
            'StarPos': [0.0, 0.0, 0.0],
            'SystemAddress': 10477373803,
        })
        self.assertTrue(contrib.status()['live_eligible'])
        contrib.on_journal_event({'timestamp': '2026-12-15T08:04:02Z', 'event': 'Shutdown'})
        self.assertTrue(contrib._session_ended)
        self.assertFalse(contrib.status()['live_eligible'])
        self.assertIsNone(contrib._gameversion)
        self.assertIsNone(contrib._game_mode)
        self.assertIsNone(contrib._star_system)
        self.assertIsNone(contrib._uploader_id)
        self.assertFalse(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:04:03Z',
            'event': 'FSDJump',
            'StarSystem': 'Sol',
            'StarPos': [0.0, 0.0, 0.0],
            'SystemAddress': 10477373803,
        }))

        self.assertTrue(contrib.flush(timeout_s=2.0))
        self.assertEqual(len(uploads), 4)

    def test_seed_from_journal_dir_walks_back_up_to_three_preceding_files(self) -> None:
        import os

        def _write_log(path: Path, events: list[dict], mtime: float) -> None:
            path.write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
            os.utime(path, (mtime, mtime))

        # 1. Exact 4-file chain (latest + 3 preceding): recovers LoadGame and Location
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            _write_log(jdir / 'Journal.2026-12-15T080000.01.log', [
                {'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'part': 1, 'gameversion': '4.4.2.1', 'Horizons': True, 'Odyssey': True},
                {'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'FID': 'F1', 'GameMode': 'Solo'},
                {'timestamp': '2026-12-15T08:00:02Z', 'event': 'Location', 'StarSystem': 'Sol', 'StarPos': [0.0, 0.0, 0.0], 'SystemAddress': 10477373803},
            ], 100.0)
            _write_log(jdir / 'Journal.2026-12-15T083000.02.log', [
                {'timestamp': '2026-12-15T08:30:00Z', 'event': 'Fileheader', 'part': 2, 'gameversion': '4.4.2.1'},
            ], 200.0)
            _write_log(jdir / 'Journal.2026-12-15T090000.03.log', [
                {'timestamp': '2026-12-15T09:00:00Z', 'event': 'Fileheader', 'part': 3, 'gameversion': '4.4.2.1'},
                {'timestamp': '2026-12-15T09:05:00Z', 'event': 'FSDJump', 'StarSystem': 'Achenar', 'StarPos': [67.5, -119.4, 24.8], 'SystemAddress': 204628489626},
            ], 300.0)
            _write_log(jdir / 'Journal.2026-12-15T093000.04.log', [
                {'timestamp': '2026-12-15T09:30:00Z', 'event': 'Fileheader', 'part': 4, 'gameversion': '4.4.2.1'},
            ], 400.0)
            contrib = EddnContributor(enabled=True, journal_dir=jdir, transport=self._make_recording_transport()[1])
            self.addCleanup(contrib.close)
            self.assertTrue(contrib.status()['live_eligible'])
            self.assertEqual(contrib._game_mode, 'Solo')
            self.assertEqual(contrib._star_system, 'Achenar')

        # 2. 5-file chain exceeds 3-file walk-back cap: stays fail-closed
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            _write_log(jdir / 'Journal.2026-12-15T080000.01.log', [
                {'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'part': 1, 'gameversion': '4.4.2.1'},
                {'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'FID': 'F1', 'GameMode': 'Solo'},
            ], 100.0)
            for idx in (2, 3, 4, 5):
                _write_log(jdir / f'Journal.2026-12-15T08{idx}000.0{idx}.log', [
                    {'timestamp': f'2026-12-15T08:{idx}0:00Z', 'event': 'Fileheader', 'part': idx, 'gameversion': '4.4.2.1'},
                ], 100.0 * idx)
            contrib = EddnContributor(enabled=True, journal_dir=jdir, transport=self._make_recording_transport()[1])
            self.addCleanup(contrib.close)
            self.assertFalse(contrib.status()['live_eligible'])
            self.assertIsNone(contrib._game_mode)

        # 3. Missing Fileheader & LoadGame in latest recovers from preceding file
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            _write_log(jdir / 'Journal.2026-12-15T080000.01.log', [
                {'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'part': 1, 'gameversion': '4.4.2.1'},
                {'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'GameMode': 'Group'},
                {'timestamp': '2026-12-15T08:00:02Z', 'event': 'Location', 'StarSystem': 'Sol', 'StarPos': [0.0, 0.0, 0.0], 'SystemAddress': 10477373803},
            ], 100.0)
            _write_log(jdir / 'Journal.2026-12-15T083000.02.log', [
                {'timestamp': '2026-12-15T08:30:00Z', 'event': 'Docked', 'StationName': 'Abraham Lincoln', 'MarketID': 1},
            ], 200.0)
            contrib = EddnContributor(enabled=True, journal_dir=jdir, transport=self._make_recording_transport()[1])
            self.addCleanup(contrib.close)
            self.assertTrue(contrib.status()['live_eligible'])
            self.assertEqual(contrib._game_mode, 'Group')
            self.assertEqual(contrib._star_system, 'Sol')

        # 4. New session Fileheader(part=1) without LoadGame must NOT leak prior session
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            _write_log(jdir / 'Journal.2026-12-15T080000.01.log', [
                {'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'part': 1, 'gameversion': '4.4.2.1'},
                {'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'GameMode': 'Solo'},
                {'timestamp': '2026-12-15T08:00:02Z', 'event': 'Location', 'StarSystem': 'Sol', 'StarPos': [0.0, 0.0, 0.0], 'SystemAddress': 10477373803},
            ], 100.0)
            _write_log(jdir / 'Journal.2026-12-15T090000.01.log', [
                {'timestamp': '2026-12-15T09:00:00Z', 'event': 'Fileheader', 'part': 1, 'gameversion': '4.4.2.1'},
            ], 200.0)
            contrib = EddnContributor(enabled=True, journal_dir=jdir, transport=self._make_recording_transport()[1])
            self.addCleanup(contrib.close)
            self.assertFalse(contrib.status()['live_eligible'])
            self.assertIsNone(contrib._game_mode)
            self.assertIsNone(contrib._star_system)

    def test_non_2xx_http_responses_engage_exponential_backoff(self) -> None:
        for code in (400, 403, 413, 426):
            with self.subTest(status_code=code, mode='return'):
                now_t = [100.0]
                _u, transport = self._make_recording_transport(status=code)
                contrib = EddnContributor(enabled=True, transport=transport, clock=lambda: now_t[0])
                self.addCleanup(contrib.close)
                contrib.on_journal_event({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '4.4.2.1'})
                contrib.on_journal_event({'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'GameMode': 'Solo'})

                self.assertTrue(contrib.on_journal_event({
                    'timestamp': '2026-12-15T08:00:02Z',
                    'event': 'FSDJump',
                    'StarSystem': 'Sol',
                    'StarPos': [0.0, 0.0, 0.0],
                    'SystemAddress': 1,
                }))
                self.assertTrue(contrib.flush(timeout_s=2.0))
                self.assertEqual(contrib.status()['failed'], 1)
                self.assertEqual(contrib.status()['last_error'], f'http_{code}')
                self.assertEqual(contrib._backoff_until, 130.0)

                # Within backoff window -> dropped without calling transport
                self.assertTrue(contrib.on_journal_event({
                    'timestamp': '2026-12-15T08:00:03Z',
                    'event': 'FSDJump',
                    'StarSystem': 'Achenar',
                    'StarPos': [1.0, 0.0, 0.0],
                    'SystemAddress': 2,
                }))
                self.assertTrue(contrib.flush(timeout_s=2.0))
                self.assertEqual(contrib.status()['failed'], 1)
                self.assertEqual(contrib.status()['dropped'], 1)

                # After first backoff expires, second failure doubles delay to 60s
                now_t[0] = 131.0
                self.assertTrue(contrib.on_journal_event({
                    'timestamp': '2026-12-15T08:00:04Z',
                    'event': 'FSDJump',
                    'StarSystem': 'Lave',
                    'StarPos': [2.0, 0.0, 0.0],
                    'SystemAddress': 3,
                }))
                self.assertTrue(contrib.flush(timeout_s=2.0))
                self.assertEqual(contrib.status()['failed'], 2)
                self.assertEqual(contrib._backoff_until, 191.0)

            with self.subTest(status_code=code, mode='http_error'):
                now_t = [100.0]
                _u, err_transport = self._make_recording_transport(
                    error=urllib.error.HTTPError(EDDN_GATEWAY_URL, code, f'HTTP {code}', {}, None),
                )
                contrib = EddnContributor(enabled=True, transport=err_transport, clock=lambda: now_t[0])
                self.addCleanup(contrib.close)
                contrib.on_journal_event({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '4.4.2.1'})
                contrib.on_journal_event({'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'GameMode': 'Solo'})
                self.assertTrue(contrib.on_journal_event({
                    'timestamp': '2026-12-15T08:00:02Z',
                    'event': 'FSDJump',
                    'StarSystem': 'Sol',
                    'StarPos': [0.0, 0.0, 0.0],
                    'SystemAddress': 1,
                }))
                self.assertTrue(contrib.flush(timeout_s=2.0))
                self.assertEqual(contrib.status()['failed'], 1)
                self.assertEqual(contrib.status()['last_error'], f'http_{code}')
                self.assertEqual(contrib._backoff_until, 130.0)

    def test_threading_lifecycle_queue_isolation_nonblocking_disable_and_bg_seed(self) -> None:
        first_entered = threading.Event()
        release_first = threading.Event()
        delivered: list[str] = []

        def _transport(url: str, body: bytes, headers: dict[str, str], timeout_s: float) -> int:
            msg = json.loads(gzip.decompress(body).decode('utf-8'))['message']
            sys_name = msg['StarSystem']
            if sys_name == 'StaleSystem':
                first_entered.set()
                release_first.wait(timeout=5.0)
            delivered.append(sys_name)
            return 200

        contrib = EddnContributor(enabled=True, transport=_transport)
        self.addCleanup(contrib.close)
        contrib.on_journal_event({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'gameversion': '4.4.2.1'})
        contrib.on_journal_event({'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'GameMode': 'Solo'})

        old_stop = contrib._stop
        old_queue = contrib._queue
        old_thread = contrib._thread
        self.assertIsNotNone(old_thread)

        self.assertTrue(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:02Z',
            'event': 'FSDJump',
            'StarSystem': 'StaleSystem',
            'StarPos': [0.0, 0.0, 0.0],
            'SystemAddress': 1,
        }))
        self.assertTrue(first_entered.wait(timeout=2.0))

        # set_enabled(False) must be non-blocking even while old worker is blocked in transport
        t0 = time.monotonic()
        contrib.set_enabled(False)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(old_stop.is_set())
        self.assertTrue(old_thread.is_alive())
        self.assertIsNot(contrib._stop, old_stop)
        self.assertIsNot(contrib._queue, old_queue)

        # Restarting while old worker is still blocked uses an isolated (stop_event, work_queue)
        contrib.set_enabled(True)
        new_thread = contrib._thread
        self.assertIsNotNone(new_thread)
        self.assertIsNot(new_thread, old_thread)
        self.assertTrue(contrib.on_journal_event({
            'timestamp': '2026-12-15T08:00:03Z',
            'event': 'FSDJump',
            'StarSystem': 'FreshSystem',
            'StarPos': [1.0, 0.0, 0.0],
            'SystemAddress': 2,
        }))
        deadline = time.monotonic() + 2.0
        while 'FreshSystem' not in delivered and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn('FreshSystem', delivered)

        release_first.set()
        old_thread.join(timeout=2.0)
        self.assertFalse(old_thread.is_alive())
        self.assertTrue(contrib.flush(timeout_s=2.0))

        # Mid-session set_enabled(True) runs journal seeding on the background worker thread
        with tempfile.TemporaryDirectory() as td:
            jdir = Path(td)
            (jdir / 'Journal.2026-12-15T080000.01.log').write_text(
                '\n'.join([
                    json.dumps({'timestamp': '2026-12-15T08:00:00Z', 'event': 'Fileheader', 'part': 1, 'gameversion': '4.4.2.1'}),
                    json.dumps({'timestamp': '2026-12-15T08:00:01Z', 'event': 'LoadGame', 'GameMode': 'Solo'}),
                ]) + '\n',
                encoding='utf-8',
            )
            bg_contrib = EddnContributor(enabled=False, journal_dir=jdir, transport=self._make_recording_transport()[1])
            self.addCleanup(bg_contrib.close)

            seed_threads: list[int] = []
            orig_impl = bg_contrib._seed_from_journal_dir_impl

            def _recording_seed(path: Path, **kwargs):
                seed_threads.append(threading.get_ident())
                return orig_impl(path, **kwargs)

            bg_contrib._seed_from_journal_dir_impl = _recording_seed  # type: ignore[method-assign]
            caller_tid = threading.get_ident()
            bg_contrib.set_enabled(True)
            self.assertTrue(bg_contrib.flush(timeout_s=2.0))
            self.assertEqual(len(seed_threads), 1)
            self.assertNotEqual(seed_threads[0], caller_tid)
            self.assertEqual(bg_contrib.status()['gameversion'], '4.4.2.1')
            self.assertTrue(bg_contrib.status()['live_eligible'])

    def test_product_worker_apply_settings_toggles_eddn_live(self) -> None:
        uploads, transport = self._make_recording_transport()
        w = ProductWorker.__new__(ProductWorker)
        w._pending_settings_ops = queue.SimpleQueue()
        w._language = 'ko'
        w._initial_verbosity = 'normal'
        w._horizon_beacon_enabled = True
        w._proximity_audio_enabled = True
        w._seamless_post_jump_beacon = True
        w._post_jump_avoidance_enabled = True
        w._eddn_enabled = False
        w.controller = None
        w.provider = None
        w.horizon_beacon = None
        w.proximity_beacon = None
        w.collider_soundscape = None
        w.post_jump_avoidance = None
        w.state = {}
        w.eddn_contributor = EddnContributor(enabled=False, transport=transport)
        self.addCleanup(w.eddn_contributor.close)

        w.apply_settings(LauncherSettings(eddn_enabled=True))
        w._drain_pending_settings()
        self.assertTrue(w._eddn_enabled)
        self.assertTrue(w.eddn_contributor.enabled)
        self.assertTrue(w.state['eddn']['enabled'])

        w.apply_settings(LauncherSettings(eddn_enabled=False))
        w._drain_pending_settings()
        self.assertFalse(w._eddn_enabled)
        self.assertFalse(w.eddn_contributor.enabled)
        self.assertFalse(w.state['eddn']['enabled'])
        self.assertEqual(uploads, [])

    def test_poll_loop_guard_blocks_synthetic_native_ram_events(self) -> None:
        from pathlib import Path
        poll_src = (Path(__file__).resolve().parents[1] / 'src' / 'elite_access' / 'runtime' / 'poll_loop.py').read_text(encoding='utf-8')
        self.assertIn("getattr(origin, 'identity_method', None) != 'native_ram_hub'", poll_src)
        self.assertIn("getattr(origin, 'continuity_reason', None) != 'native_data_flow_hub'", poll_src)


if __name__ == '__main__':
    unittest.main()
