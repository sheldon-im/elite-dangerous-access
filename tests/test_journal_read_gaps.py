"""Offline checks on the current product lifecycle with temporary official files."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


MODE = 'candidate'

from elite_access.official_data import JournalTailer
from elite_access.official_ingress import official_diagnostic_breaks_continuity
from test_state_link import ProductStatusContinuityTests


class JournalHostContinuity(unittest.TestCase):
    setUp = ProductStatusContinuityTests.setUp
    rows = ProductStatusContinuityTests.rows

    def record(self, event, **fields):
        return json.dumps({'event': event, 'timestamp': self.now.isoformat(), **fields}).encode() + b'\n'

    def seed(self):
        self.journal_path.write_bytes(self.record('Docked', StarSystem='Sol', StationName='Galileo'))
        self.worker.poll()
        engine = self.worker.engine
        current = engine.read_state('location.system')
        self.assertEqual((current.status, current.value), ('current', 'Sol'))
        warning = next(message for message in self.worker.controller.handle_command('repeat')
                       if message.key == 'repeat:journal_state')
        self.assertTrue(engine.message_is_current(warning))
        self.now += timedelta(seconds=1)
        return current, warning

    def check_gap(self, first, message, expected_code, *, baseline_reports=True):
        engine = self.worker.engine
        after = engine.read_state('location.system')
        diagnostics = [r['payload'] for r in self.rows('system', 'reader_diagnostic')]
        if MODE == 'baseline':
            self.assertEqual(after, first)
            self.assertTrue(engine.message_is_current(message))
            if not baseline_reports:
                self.assertNotIn(expected_code, {r['code'] for r in diagnostics})
                return
        else:
            self.assertEqual((after.status, after.value, after.reason), ('last_known', 'Sol', expected_code))
            self.assertEqual(after.received_timestamp, first.received_timestamp)
            self.assertEqual(after.expires_at, first.expires_at)
            self.assertFalse(engine.message_is_current(message))
        matches = [row for row in diagnostics if row['code'] == expected_code]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]['after_revision'], 1)

    def test_deleted_previously_sampled_file(self):
        first, message = self.seed()
        self.journal_path.unlink()
        self.worker.poll()
        self.check_gap(first, message, 'journal_missing', baseline_reports=False)
        self.worker.poll()
        count = len([r for r in self.rows('system', 'reader_diagnostic')
                     if r['payload']['code'] == 'journal_missing'])
        self.assertEqual(count, 1 if MODE == 'candidate' else 0)

    def test_temporary_unreadable_file_and_new_sample_recovery(self):
        first, message = self.seed()
        original = Path.open

        def checked_open(path, *args, **kwargs):
            if path == self.journal_path and args == ('rb',):
                raise PermissionError('synthetic journal read gap')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'open', checked_open):
            self.worker.poll()
        self.check_gap(first, message, 'journal_read_failed')
        if MODE == 'candidate':
            engine = self.worker.engine
            historical = next(message for message in self.worker.controller.handle_command('repeat')
                              if message.key == 'repeat:journal_last_known')
            after_gap = engine.read_state('location.system')
            with patch.object(Path, 'open', checked_open):
                self.worker.poll()
            self.assertEqual(engine.read_state('location.system'), after_gap)
            self.assertTrue(engine.message_is_current(historical))
        self.worker.poll()
        self.assertEqual(len(self.rows('journal')), 1)
        self.now += timedelta(seconds=1)
        with self.journal_path.open('ab') as stream:
            stream.write(self.record('Location', StarSystem='Achenar', Docked=False))
        self.worker.poll()
        after = self.worker.engine.read_state('location.system')
        self.assertEqual((after.status, after.value), ('current', 'Achenar'))
        self.assertEqual(after.evidence[0].origin.continuity_reason, 'read_gap')

    def test_changed_while_reading(self):
        first, message = self.seed()
        original = os.fstat
        changed = self.journal_path.stat()

        def raced(fd):
            info = original(fd)
            if (info.st_dev, info.st_ino) == (changed.st_dev, changed.st_ino):
                return SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino,
                    st_size=info.st_size, st_mtime_ns=info.st_mtime_ns + 1)
            return info

        with patch('elite_access.official_data.os.fstat', side_effect=raced):
            self.worker.poll()
        self.check_gap(first, message, 'journal_changed_during_read')

    def test_directory_read_gap(self):
        first, message = self.seed()
        original = os.scandir

        def listing(path, *args):
            if Path(path) == self.journal_path.parent:
                raise PermissionError('synthetic journal directory gap')
            return original(path, *args)

        with patch('elite_access.official_data_support.os.scandir', listing):
            self.worker.poll()
        self.check_gap(first, message, 'directory_read_failed')

    def test_observed_contiguous_delayed_shutdown_blocks_following_status(self):
        self.seed()
        with self.journal_path.open('ab') as stream:
            stream.write(self.record('Shutdown'))
        self.now += timedelta(seconds=6)
        self.status_path.write_bytes(self.record('Status', Flags=1 << 24, Fuel={'FuelMain': 5}))
        self.worker.poll()
        self.assertEqual(len(self.rows('journal', 'Shutdown')), 1)
        self.assertEqual(len(self.rows('status')), 1)
        self.assertEqual(self.worker.engine.read_state('fuel.main').status, 'unknown')
        self.assertEqual(self.worker.engine.last_rejection, 'official_stream_awaiting_new_session')
        self.assertTrue(self.worker.engine.session_active)

    def test_rebinding_last_alias_to_another_physical_tail_downgrades_old_evidence(self):
        for alias_name, alternate_name in (('Journal.99.alias.log', 'Journal.00.alternate.log'),
                                           ('Journal.00.alias.log', 'Journal.99.alternate.log')):
            with self.subTest(alias=alias_name):
                alias = self.journal_path.with_name(alias_name)
                alternate = self.journal_path.with_name(alternate_name)
                self.journal_path.write_bytes(self.record('Docked', StarSystem='Sol'))
                alternate.touch()
                os.link(self.journal_path, alias)
                self.worker.poll()
                engine = self.worker.engine
                before = engine.read_state('location.system')
                self.assertEqual(before.status, 'current')
                message, = [item for item in self.worker.controller.handle_command('repeat')
                            if item.key == 'repeat:journal_state']
                self.journal_path.unlink()
                alias.unlink()
                os.link(alternate, alias)
                self.now += timedelta(seconds=1)
                self.worker.poll()
                if MODE == 'candidate':
                    self.assertEqual(engine.read_state('location.system').status, 'last_known')
                    self.assertFalse(engine.message_is_current(message))
                else:
                    self.assertEqual(engine.read_state('location.system'), before)
                    self.assertTrue(engine.message_is_current(message))
                for path in (alias, alternate):
                    path.unlink()
                self.now += timedelta(seconds=1)

    def test_actual_surviving_alias_preserves_file_state_and_lease(self):
        alias = self.journal_path.with_name('Journal.00.alias.log')
        self.journal_path.write_bytes(self.record('Docked', StarSystem='Sol'))
        os.link(self.journal_path, alias)
        self.worker.poll()
        engine = self.worker.engine
        before = engine.read_state('location.system')
        message, = [item for item in self.worker.controller.handle_command('repeat')
                    if item.key == 'repeat:journal_state']
        self.journal_path.unlink()
        self.now += timedelta(seconds=1)
        self.worker.poll()
        self.assertEqual(engine.read_state('location.system'), before)
        self.assertTrue(engine.message_is_current(message))


class JournalPartialContinuity(unittest.TestCase):
    def test_first_recovered_startup_enumeration_sets_baseline_only(self):
        now = datetime(2026, 11, 8, tzinfo=timezone.utc)

        def line(event):
            return (json.dumps({'event': event, 'timestamp': now.isoformat()}) + '\n').encode()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'Journal.startup.log'
            existing = line('Location')
            path.write_bytes(existing)
            original = os.scandir

            def unavailable(target, *args):
                if Path(target) == path.parent:
                    raise PermissionError('synthetic directory access before baseline')
                return original(target, *args)

            with patch('elite_access.official_data_support.os.scandir', unavailable):
                reader = JournalTailer(path.parent, clock=lambda: now)
                self.assertEqual(reader.poll_samples(), [])
            self.assertIn('directory_read_failed', {row['code'] for row in reader.drain_diagnostics()})
            recovered = reader.poll_samples()
            if MODE == 'candidate':
                self.assertEqual(recovered, [])
            else:
                self.assertEqual([sample.payload['event'] for sample in recovered], ['Location'])
            with path.open('ab') as stream:
                stream.write(line('Docked'))
            new, = reader.poll_samples()
            self.assertEqual(new.payload['event'], 'Docked')
            self.assertEqual(new.origin.start_offset, len(existing))
            self.assertEqual(new.origin.revision, 1 if MODE == 'candidate' else 2)

    def test_lost_prefix_cannot_be_reissued_as_a_new_journal_record(self):
        now = datetime(2026, 11, 8, tzinfo=timezone.utc)

        def encoded(event):
            return json.dumps({'event': event, 'timestamp': now.isoformat()}).encode() + b'\n'

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'Journal.test.log'
            prefix = b'broken-prefix-'
            path.write_bytes(prefix)
            reader = JournalTailer(directory, skip_existing=False, clock=lambda: now)
            self.assertEqual(reader.poll_samples(), [])
            original = Path.open

            def unavailable(target, *args, **kwargs):
                if target == path:
                    raise PermissionError('synthetic read gap after partial bytes')
                return original(target, *args, **kwargs)

            with patch.object(Path, 'open', unavailable):
                self.assertEqual(reader.poll_samples(), [])
            self.assertIn('journal_read_failed', {row['code'] for row in reader.drain_diagnostics()})
            suffix = encoded('Shutdown')
            with path.open('ab') as stream:
                stream.write(suffix + encoded('Location'))
            result = reader.poll_samples()
            events = [sample.payload['event'] for sample in result]
            self.assertEqual(events, ['Location'])
            self.assertEqual(result[0].origin.start_offset, len(prefix) + len(suffix))
            self.assertEqual(result[0].origin.continuity_reason, 'partial_discard')

    def test_bare_alias_duplicate_does_not_signal_lost_journal_continuity(self):
        self.assertFalse(official_diagnostic_breaks_continuity('journal', 'journal_alias_duplicate'))


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0]], verbosity=2)
