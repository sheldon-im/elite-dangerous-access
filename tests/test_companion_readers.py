"""Tests for companion JSON readers and expanded Status/Journal state catalog."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.official_data import CompanionJsonReader
from elite_access.protocol import Observation


class CompanionReaderTests(unittest.TestCase):
    def test_reads_deduplicates_updates_and_clears_on_missing(self):
        now = datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / 'Cargo.json'
            reader = CompanionJsonReader(path, expected_event='Cargo', clock=lambda: now)
            self.assertIsNone(reader.poll_snapshot())

            payload = {
                'timestamp': now.isoformat().replace('+00:00', 'Z'),
                'event': 'Cargo',
                'Vessel': 'Ship',
                'Count': 4,
                'Inventory': [{'Name': 'gold', 'Name_Localised': 'Gold', 'Count': 4, 'Stolen': 0}],
            }
            path.write_text(json.dumps(payload), encoding='utf-8')
            snap = reader.poll_snapshot()
            self.assertIsNotNone(snap)
            self.assertEqual(snap.kind, 'Cargo')
            self.assertEqual(snap.payload['Count'], 4)
            self.assertFalse(snap.writer_process_verified)
            # Identical content is deduplicated.
            self.assertIsNone(reader.poll_snapshot())
            self.assertIsNotNone(reader.latest())

            # Removal clears latest snapshot and reports diagnostic.
            path.unlink()
            self.assertIsNone(reader.poll_snapshot())
            self.assertIsNone(reader.latest())
            diags = reader.drain_diagnostics()
            self.assertTrue(any(d['code'] == 'companion_missing' for d in diags))

    def test_rejects_wrong_event_or_corrupt_json(self):
        now = datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / 'NavRoute.json'
            path.write_text('{"event": "Wrong", "timestamp": "2026-11-25T03:00:00Z"}', encoding='utf-8')
            reader = CompanionJsonReader(path, expected_event='NavRoute', clock=lambda: now)
            self.assertIsNone(reader.poll_snapshot())
            self.assertTrue(any(d['code'] == 'invalid_companion_snapshot' for d in reader.drain_diagnostics()))

    def test_reads_modules_info_with_singular_moduleinfo_event(self):
        now = datetime(2026, 11, 28, 2, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / 'ModulesInfo.json'
            payload = {
                'timestamp': '2026-11-28T02:30:00Z',
                'event': 'ModuleInfo',
                'Modules': [
                    {'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size2_class2', 'Power': 0.18, 'Priority': 2},
                ],
            }
            path.write_text(json.dumps(payload), encoding='utf-8')
            reader = CompanionJsonReader(path, expected_event='ModuleInfo', clock=lambda: now)
            snap = reader.poll_snapshot()
            self.assertIsNotNone(snap)
            self.assertEqual(snap.kind, 'ModuleInfo')
            self.assertEqual(len(snap.payload['Modules']), 1)

    def test_retries_transient_sharing_error_without_diagnostic(self):
        from unittest.mock import patch
        from elite_access import official_data_support as ods

        now = datetime(2026, 11, 28, 2, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / 'Cargo.json'
            payload = {
                'timestamp': '2026-11-28T02:30:00Z',
                'event': 'Cargo',
                'Count': 2,
                'Inventory': [],
            }
            path.write_text(json.dumps(payload), encoding='utf-8')
            reader = CompanionJsonReader(path, expected_event='Cargo', clock=lambda: now)
            real_open = Path.open
            attempts = [0]

            def flaky_open(target, *args, **kwargs):
                if target == path and attempts[0] < 2:
                    attempts[0] += 1
                    err = OSError('sharing violation')
                    err.winerror = 32
                    raise err
                return real_open(target, *args, **kwargs)

            with patch.object(Path, 'open', flaky_open), patch.object(ods.time, 'sleep'):
                snap = reader.poll_snapshot()
            self.assertIsNotNone(snap)
            self.assertEqual(snap.payload['Count'], 2)
            self.assertEqual(attempts[0], 2)
            self.assertEqual(reader.drain_diagnostics(), [])


class ExpandedStateCatalogTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc)
        self.seq = 0
        self.engine = AccessibilityEngine(now=lambda: self.now)

    def _obs(self, source, kind, payload):
        self.seq += 1
        return Observation('build', 'sess', self.seq, self.now.isoformat(), source, kind, payload)

    def test_expanded_status_bits_do_not_fabricate_continuous_values(self):
        flags = (1 << 24) | (1 << 3) | (1 << 8) | (1 << 10) | (1 << 11) | (1 << 27) | (1 << 28)
        flags2 = (1 << 12) | (1 << 19)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status',
            'timestamp': self.now.isoformat(),
            'Flags': flags,
            'Flags2': flags2,
            'Fuel': {'FuelMain': 12.5, 'FuelReservoir': 0.42},
            'Balance': 1500000,
            'LegalState': 'Clean',
        }))
        self.assertTrue(self.engine.read_state('vehicle.shields_up').value)
        self.assertTrue(self.engine.read_state('controls.lights').value)
        self.assertTrue(self.engine.read_state('controls.silent_running').value)
        self.assertTrue(self.engine.read_state('flight.scooping_fuel').value)
        self.assertTrue(self.engine.read_state('controls.hud_analysis_mode').value)
        self.assertTrue(self.engine.read_state('controls.night_vision').value)
        self.assertTrue(self.engine.read_state('flight.fsd_hyperdrive_charging').value)
        self.assertTrue(self.engine.read_state('flight.glide_mode').value)
        self.assertAlmostEqual(self.engine.read_state('fuel.reservoir').value, 0.42)
        self.assertEqual(self.engine.read_state('commander.balance').value, 1500000.0)
        self.assertEqual(self.engine.read_state('commander.legal_state').value, 'Clean')
        # Continuous values remain strictly unknown without verified continuous producers.
        for continuous in ('flight.speed', 'controls.throttle', 'vehicle.heat', 'vehicle.shield', 'vehicle.hull'):
            self.assertEqual(self.engine.read_state(continuous).status, 'unknown')
        # Regression: Flags bit 31 (SrvHighBeam) must NOT set flight.fsd_hyperdrive_charging.
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status',
            'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 31),
            'Flags2': 0,
        }))
        self.assertFalse(self.engine.read_state('flight.fsd_hyperdrive_charging').value)

    def test_journal_ship_target_docking_and_missions_state(self):
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(), 'Flags': 1 << 24,
        }))
        self.engine.consume(self._obs('journal', 'Loadout', {
            'event': 'Loadout', 'timestamp': self.now.isoformat(),
            'Ship': 'CobraMkIII', 'Ship_Localised': 'Cobra MkIII', 'ShipName': 'Starlight',
            'CargoCapacity': 32, 'FuelCapacity': {'Main': 16.0, 'Reserve': 0.63},
        }))
        self.engine.consume(self._obs('journal', 'FSDTarget', {
            'event': 'FSDTarget', 'timestamp': self.now.isoformat(),
            'Name': 'Sol', 'StarClass': 'G', 'RemainingJumpsInRoute': 3,
        }))
        self.engine.consume(self._obs('journal', 'DockingGranted', {
            'event': 'DockingGranted', 'timestamp': self.now.isoformat(), 'LandingPad': 14,
        }))
        self.engine.consume(self._obs('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'Ship_Localised': 'Sidewinder', 'PilotName_Localised': 'Pirate',
            'LegalStatus': 'Wanted', 'ShieldHealth': 75.5, 'HullHealth': 100.0,
            'Subsystem_Localised': 'Power Plant', 'SubsystemHealth': 92.0,
        }))
        self.engine.consume(self._obs('journal', 'Missions', {
            'event': 'Missions', 'timestamp': self.now.isoformat(),
            'Active': [{'MissionID': 101, 'Name': 'Courier', 'LocalisedName': 'Data Delivery'}],
        }))
        self.engine.consume(self._obs('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From_Localised': 'Mawson Dock', 'Message_Localised': 'Welcome Commander', 'Channel': 'npc',
        }))
        self.assertEqual(self.engine.read_state('ship.model').value, 'Cobra MkIII')
        self.assertEqual(self.engine.read_state('ship.name').value, 'Starlight')
        self.assertEqual(self.engine.read_state('navigation.next_jump_system').value, 'Sol')
        self.assertEqual(self.engine.read_state('navigation.remaining_jumps').value, 3)
        self.assertEqual(self.engine.read_state('docking.pad').value, 14)
        self.assertEqual(self.engine.read_state('target.ship').value, 'Sidewinder')
        self.assertEqual(self.engine.read_state('target.subsystem').value, 'Power Plant')
        self.assertEqual(len(self.engine.active_missions()), 1)
        self.assertEqual(len(self.engine.recent_comms()), 1)


if __name__ == '__main__':
    unittest.main()
