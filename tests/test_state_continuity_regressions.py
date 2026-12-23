"""Independent product-worker and engine regression checks for the two overlays."""
from datetime import timedelta
from hashlib import sha256
import json
import os
from tempfile import TemporaryDirectory
from unittest.mock import patch
from pathlib import Path
import sys
import unittest

from elite_access import official_data, official_ingress, state_catalog, accessibility
from tests.test_delayed_shutdown_boundary import DelayedShutdownChecks as _EngineFixture
from test_state_link import ProductStatusContinuityTests as _WorkerFixture

class WorkerContinuity(unittest.TestCase):
    setUp = _WorkerFixture.setUp
    rows = _WorkerFixture.rows

    def line(self, kind, **fields):
        value = {'event': kind, 'timestamp': self.now.isoformat(), **fields}
        return (json.dumps(value)+'\n').encode()

    def seed(self):
        self.journal_path.write_bytes(self.line('Docked', StarSystem='Sol', StationName='Galileo'))
        self.worker.poll()
        current = self.worker.engine.read_state('location.system')
        self.assertEqual((current.status,current.value),('current','Sol'))
        warning, = [m for m in self.worker.controller.handle_command('repeat') if m.key=='repeat:journal_state']
        self.assertTrue(self.worker.engine.message_is_current(warning))
        return current, warning

    def _alias_scenario(self, names):
        original = self.journal_path
        known_alias = original.with_name(names[0])
        alternate = original.with_name(names[1])
        self.journal_path.write_bytes(self.line('Docked', StarSystem='Sol', StationName='Galileo'))
        alternate.touch()
        os.link(original, known_alias)
        self.worker.poll()
        engine = self.worker.engine
        current = engine.read_state('location.system')
        self.assertEqual((current.status,current.value),('current','Sol'))
        warning, = [m for m in self.worker.controller.handle_command('repeat') if m.key=='repeat:journal_state']
        self.assertTrue(engine.message_is_current(warning))
        original.unlink()
        known_alias.unlink()
        os.link(alternate, known_alias)
        self.now += timedelta(seconds=1)
        self.worker.poll()
        return engine, warning

    def test_startup_directory_gap_recovery_with_unknown_existing_baseline(self):
        # A reader created while the directory is inaccessible cannot prove
        # that the first paths it sees after recovery arrived after enrollment.
        with TemporaryDirectory() as directory:
            directory=Path(directory)
            path=directory/'Journal.preexisting.log'
            path.write_bytes(self.line('Location', StarSystem='Sol'))
            real_scandir=os.scandir
            def deny_once(target):
                if Path(target)==directory:
                    raise PermissionError('synthetic directory startup gap')
                return real_scandir(target)
            with patch('elite_access.official_data_support.os.scandir',deny_once):
                reader=official_data.JournalTailer(directory,skip_existing=True,clock=lambda:self.now)
            self.assertEqual([row['code'] for row in reader.drain_diagnostics()],['directory_read_failed'])
            self.assertEqual(reader.poll_samples(),[])
            self.assertEqual(reader.poll_samples(),[])
            with path.open('ab') as stream:
                stream.write(self.line('Location', StarSystem='Achenar'))
            sample, = reader.poll_samples()
            self.assertEqual(sample.payload['StarSystem'],'Achenar')
            self.assertEqual(sample.origin.revision,1)
            self.assertEqual(sample.origin.continuity_reason,'baseline_skipped')

    def test_missing_last_physical_path_when_known_alias_rebinds_to_earlier_cursor(self):
        engine, warning = self._alias_scenario(('Journal.99.alias.log','Journal.00.alternate.log'))
        self.assertEqual((engine.read_state('location.system').status,engine.message_is_current(warning)),
                         ('last_known',False))

    def test_missing_last_physical_path_when_known_alias_rebinds_to_later_cursor(self):
        engine, warning = self._alias_scenario(('Journal.00.alias.log','Journal.99.alternate.log'))
        self.assertEqual((engine.read_state('location.system').status,engine.message_is_current(warning)),
                         ('last_known',False))

    def test_remaining_real_alias_preserves_current_value_and_reread(self):
        alias = self.journal_path.with_name('Journal.99.alias.log')
        self.journal_path.write_bytes(self.line('Docked', StarSystem='Sol', StationName='Galileo'))
        os.link(self.journal_path, alias)
        self.worker.poll()
        engine = self.worker.engine
        before = engine.read_state('location.system')
        message, = [m for m in self.worker.controller.handle_command('repeat') if m.key=='repeat:journal_state']
        self.journal_path.unlink()
        self.now += timedelta(seconds=1)
        self.worker.poll()
        self.assertEqual(engine.read_state('location.system'),before)
        self.assertTrue(engine.message_is_current(message))

    def test_missing_alias_boundary_precedes_fresh_independent_file_row(self):
        first = self.journal_path
        old_alias = first.with_name('Journal.99.alias.log')
        alternate = first.with_name('Journal.00.alternate.log')
        first.write_bytes(self.line('Docked',StarSystem='Sol'))
        alternate.touch()
        os.link(first,old_alias)
        self.worker.poll()
        first.unlink()
        old_alias.unlink()
        os.link(alternate,old_alias)
        self.now += timedelta(seconds=1)
        alternate.write_bytes(self.line('Location',StarSystem='Achenar'))
        self.worker.poll()
        engine=self.worker.engine
        self.assertEqual((engine.read_state('location.system').status,engine.read_state('location.system').value),
                         ('current','Achenar'))
        missing, = [row for row in self.rows('system','reader_diagnostic') if row['payload']['code']=='journal_missing']
        self.assertEqual(missing['payload']['after_revision'],1)

    def test_gap_after_new_location_retires_it_in_issuance_order(self):
        self.seed()
        self.now += timedelta(seconds=1)
        with self.journal_path.open('ab') as stream:
            stream.write(self.line('Location', StarSystem='Achenar') + b'{broken JSON\n')
        self.worker.poll()
        value = self.worker.engine.read_state('location.system')
        self.assertEqual((value.status,value.value,value.reason),('last_known','Achenar','invalid_journal_record'))
        diagnostic = self.rows('system','reader_diagnostic')[-1]
        self.assertEqual(diagnostic['payload']['after_revision'],2)
        self.now += timedelta(seconds=1)
        with self.journal_path.open('ab') as stream:
            stream.write(self.line('Location', StarSystem='Lave'))
        self.worker.poll()
        value = self.worker.engine.read_state('location.system')
        self.assertEqual((value.status,value.value),('current','Lave'))


class ShutdownContinuity(unittest.TestCase):
    setUp = _EngineFixture.setUp
    make = _EngineFixture.make
    predecessor = _EngineFixture.predecessor

    def test_fresh_shutdown_still_closes_stream_as_first_journal_row(self):
        self.engine.consume_official(*self.make('Shutdown'))
        self.assertIsNone(self.engine.last_rejection)
        self.engine.consume_official(*self.make('Status', source='status'))
        self.assertEqual(self.engine.last_rejection,'official_stream_awaiting_new_session')
        self.assertTrue(self.engine.session_active)

    def test_same_read_interval_for_adjacent_rows_can_close(self):
        # Previously accepted event already aged five seconds at receipt.
        event_time = self.start
        self.now += timedelta(seconds=5)
        obs, sample = self.make('Location',time=event_time)
        self.engine.consume_official(obs,sample)
        self.assertIsNone(self.engine.last_rejection)
        self.now += timedelta(microseconds=1)
        self.engine.consume_official(*self.make('Shutdown',time=event_time,revision=2,
            offset=sample.origin.end_offset,received=self.now,
            started=sample.origin.read_started_monotonic_ns, completed=sample.origin.read_completed_monotonic_ns))
        self.assertIsNone(self.engine.last_rejection)
        self.engine.consume_official(*self.make('Status',source='status'))
        self.assertEqual(self.engine.last_rejection,'official_stream_awaiting_new_session')

    def test_reversed_monotonic_completion_rejects_otherwise_contiguous_shutdown(self):
        offset = self.predecessor()
        self.now += timedelta(seconds=6)
        self.engine.consume_official(*self.make('Shutdown',time=self.start,revision=2,
            offset=offset,started=9,completed=10))
        self.assertEqual(self.engine.last_rejection,'official_receipt_not_increasing')
        self.engine.consume_official(*self.make('Status',source='status'))
        self.assertIsNone(self.engine.last_rejection)

    def test_status_before_gap_does_not_replace_journal_predecessor(self):
        offset = self.predecessor()
        self.now += timedelta(seconds=6)
        self.engine.invalidate_official_source('status','synthetic_status_gap')
        self.engine.consume_official(*self.make('Status',source='status'))
        self.assertIsNone(self.engine.last_rejection)
        self.engine.consume_official(*self.make('Shutdown',time=self.start,revision=2,offset=offset))
        self.assertIsNone(self.engine.last_rejection)
        self.assertEqual(self.engine.read_state('fuel.main').status,'last_known')


if __name__ == '__main__':
    unittest.main()
