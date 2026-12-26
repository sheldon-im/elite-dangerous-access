"""File/session/context boundaries exercised without OS process or output APIs."""
from datetime import datetime, timedelta, timezone
import json
import os
import unittest
from unittest.mock import patch

from elite_access.accessibility import AccessibilityEngine
from elite_access.assistive_controls import AssistiveController
from elite_access.official_data import JournalTailer, OfficialSample, StatusReader
from elite_access.protocol import Observation
from elite_access import runtime_common as common
from elite_access.runtime import official_readers, session_bootstrap
from test_official_ingress import make_sample
import test_product_runtime as product_fixtures


class CatalogContextTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 8, 1, tzinfo=timezone.utc)
        self.engine = AccessibilityEngine(now=lambda: self.now,
            expected_build_id='build', expected_session_id='session')
        self.engine.bind_official_reader('status', 'a'*32)
        self.engine.bind_official_reader('journal', 'b'*32)
        self.seq = 0
        self.revisions = {'status': 0, 'journal': 0}

    def consume(self, source, event, *, timestamp=None, **fields):
        payload = {'event': event, 'timestamp': (timestamp or self.now).isoformat(), **fields}
        self.seq += 1
        self.revisions[source] += 1
        sample = make_sample(payload, source=source, reader=('a' if source=='status' else 'b')*32,
            received=self.now, revision=self.revisions[source], started=self.seq*10, completed=self.seq*10+1)
        obs = Observation('build', 'session', self.seq, self.now.isoformat(), source, event, payload)
        return self.engine.consume_official(obs, sample)

    def test_typed_shutdown_retires_older_official_facts_without_ending_live_owner(self):
        self.consume('journal', 'Docked', StarSystem='Sol', StationName='Galileo')
        warnings = self.consume('status', 'Status', Flags=(1<<24)|(1<<19), Fuel={'FuelMain': 5})
        session_message = self.engine.make_message('session notice', 20, 'session', scope='session')
        self.assertTrue(self.engine.message_is_current(warnings[0]))
        self.now += timedelta(seconds=1)
        boundary = self.now
        self.consume('journal', 'Shutdown')
        self.assertTrue(self.engine.session_active)
        self.assertTrue(self.engine.message_is_current(session_message))
        self.assertFalse(self.engine.message_is_current(warnings[0]))
        self.assertEqual(self.engine.read_state('location.station').status, 'last_known')
        self.assertEqual(self.engine.read_state('fuel.main').status, 'last_known')
        self.consume('status', 'Status', timestamp=boundary, Flags=1<<24, Fuel={'FuelMain': 3})
        self.assertEqual(self.engine.last_rejection, 'official_stream_awaiting_new_session')
        self.now += timedelta(seconds=1)
        self.consume('status', 'Status', Flags=1<<24, Fuel={'FuelMain': 7})
        self.assertEqual((self.engine.read_state('fuel.main').status, self.engine.read_state('fuel.main').value),
                         ('last_known', 5.0))
        self.consume('journal', 'LoadGame')
        self.assertEqual(self.engine.last_rejection, 'official_stream_awaiting_new_session')
        self.consume('journal', 'Location', StarSystem='New')
        self.assertEqual(self.engine.read_state('location.system').value, 'Sol')
        self.seq += 1
        payload = {'event':'Status','timestamp':self.now.isoformat(),'Flags':1<<24,'Fuel':{'FuelMain':7}}
        saved = Observation('build', 'session', self.seq, self.now.isoformat(), 'status', 'Status', payload)
        self.engine.consume(saved)
        self.assertEqual(self.engine.last_rejection, 'official_stream_awaiting_new_session')
        self.engine.end_session()
        self.assertFalse(self.engine.session_active)
        self.assertTrue(all(row.status == 'unknown' for row in self.engine.list_states()))
        self.consume('status', 'Status', Flags=1<<24, Fuel={'FuelMain': 9})
        self.assertEqual(self.engine.last_rejection, 'session_ended')
        self.assertIsNone(self.engine.last_known_status_snapshot())

    def test_late_typed_shutdown_retires_already_accepted_newer_status(self):
        before = self.now
        self.now += timedelta(seconds=1)
        self.consume('status', 'Status', Flags=1<<24, Fuel={'FuelMain': 5})
        self.consume('journal', 'Shutdown', timestamp=before)
        self.assertEqual(self.engine.read_state('fuel.main').status, 'last_known')
        self.assertTrue(self.engine.session_active)

    def test_unconnected_value_remains_unknown_in_vehicle_and_not_applicable_on_foot(self):
        self.consume('status', 'Status', Flags=1<<24, Flags2=0)
        self.assertEqual(self.engine.read_state('flight.speed').status, 'unknown')
        self.now += timedelta(seconds=1)
        self.consume('journal', 'Disembark')
        self.assertIsNone(self.engine.read_state('flight.speed').context)
        self.assertEqual(self.engine.read_state('flight.speed').status, 'unknown')
        self.now += timedelta(seconds=1)
        self.consume('status', 'Status', Flags=0, Flags2=1, Health=.75)
        speed = self.engine.read_state('flight.speed')
        self.assertEqual((speed.context, speed.status, speed.value, speed.source),
                         ('on_foot', 'not_applicable', None, None))
        self.assertEqual(self.engine.read_state('suit.health').value, 75.0)
        self.now += timedelta(seconds=6)
        self.assertEqual(self.engine.read_state('flight.speed').status, 'unknown')

    def test_context_conflict_is_current_only_and_never_a_historical_occupancy(self):
        self.consume('status', 'Status', Flags=1<<24, Flags2=1)
        self.assertEqual(self.engine.read_state('context.vehicle').status, 'conflict')
        self.assertEqual(self.engine.read_state('flight.speed').status, 'conflict')
        self.engine.invalidate_official_source('status', 'status_missing')
        vehicle = self.engine.read_state('context.vehicle')
        self.assertEqual((vehicle.status, vehicle.value, vehicle.reason),
                         ('unknown', None, 'historical_context_conflict'))
        self.assertEqual(self.engine.read_state('flight.speed').status, 'unknown')

    def test_disagreeing_expired_sources_are_historical_evidence(self):
        self.consume('journal', 'Docked')
        self.consume('status', 'Status', Flags=1<<24)
        self.assertEqual(self.engine.read_state('vehicle.docked').status, 'conflict')
        self.now += timedelta(seconds=6)
        row = self.engine.read_state('vehicle.docked')
        self.assertEqual((row.status, row.value, row.reason), ('unknown', None, 'historical_sources_disagree'))
        self.assertEqual({item.source: item.value for item in row.evidence}, {'journal': True, 'status': False})


class ProductStatusContinuityTests(unittest.TestCase):
    def setUp(self):
        fixture = product_fixtures.ProductWorkerTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.worker, self.fixture = fixture.worker, fixture
        self.now = datetime(2026, 11, 8, 1, tzinfo=timezone.utc)
        directory = fixture.root/'journals'
        directory.mkdir()
        self.status_path = directory/'Status.json'
        self.journal_path = directory/'Journal.synthetic.log'
        clock = lambda: self.now
        for module, target, change in (
                (session_bootstrap, 'AccessibilityEngine', {'side_effect': lambda **kwargs: AccessibilityEngine(now=clock, **kwargs)}),
                (session_bootstrap, 'AssistiveController', {'side_effect': AssistiveController}),
                (official_readers, 'StatusReader', {'side_effect': lambda path: StatusReader(path, clock=clock)}),
                (official_readers, 'JournalTailer', {'side_effect': lambda path: JournalTailer(path, clock=clock)})):
            patcher = patch.object(module, target, **change)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(common, 'now', side_effect=lambda: self.now.isoformat())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertTrue(self.worker.start_cycle())

    def status(self, *, value=5):
        return {'event': 'Status', 'timestamp': self.now.isoformat(),
                'Flags': (1<<24)|(1<<19), 'Fuel': {'FuelMain': value}}

    def write(self, payload, *, indent=None):
        self.status_path.write_text(json.dumps(payload, indent=indent), encoding='utf-8')

    def rows(self, source, kind=None):
        return [row for row in self.fixture.records if row['source'] == source
                and (kind is None or row['kind'] == kind)]

    def test_gap_downgrades_before_ttl_and_unchanged_rewrite_cannot_renew(self):
        payload = self.status()
        self.write(payload)
        self.worker.poll()
        engine = self.worker.engine
        first = engine.read_state('fuel.main')
        self.assertEqual((first.status, first.value), ('current', 5.0))
        self.now += timedelta(seconds=1)
        self.write(payload, indent=2)
        self.worker.poll()
        self.assertEqual(engine.read_state('fuel.main'), first)
        self.status_path.write_bytes(b'{')
        self.worker.poll()
        stale = engine.read_state('fuel.main')
        self.assertEqual((stale.status, stale.value), ('last_known', 5.0))
        self.assertIsNone(engine.status_snapshot())
        self.assertEqual(stale.reason, 'invalid_status_snapshot')
        self.worker.poll()
        self.assertEqual(engine.read_state('fuel.main'), stale)
        self.write(payload)
        self.worker.poll()
        self.assertEqual(engine.read_state('fuel.main'), stale)
        self.assertEqual(len(self.rows('status')), 1)
        self.assertEqual(len(self.rows('system', 'official_source_receipt')), 1)
        self.assertEqual(stale.received_timestamp, first.received_timestamp)
        self.assertEqual(stale.expires_at, first.expires_at)
        self.now += timedelta(seconds=1)
        self.write(self.status(value=7))
        self.worker.poll()
        current = engine.read_state('fuel.main')
        self.assertEqual((current.status, current.value), ('current', 7.0))
        self.assertEqual(len(self.rows('status')), 2)

    def test_replaced_identical_and_missing_status_cannot_keep_prior_current(self):
        payload = self.status()
        self.write(payload)
        self.worker.poll()
        original = self.worker.engine.read_state('fuel.main')
        for action, reason in (('replace', 'status_replaced_without_new_snapshot'), ('delete', 'status_missing')):
            with self.subTest(action=action):
                self.now += timedelta(seconds=1)
                if action == 'replace':
                    other = self.status_path.with_name('replacement.json')
                    other.write_bytes(self.status_path.read_bytes())
                    os.replace(other, self.status_path)
                else:
                    self.status_path.unlink()
                self.worker.poll()
                last = self.worker.engine.read_state('fuel.main')
                self.assertEqual(last.status, 'last_known')
                self.assertEqual(last.reason, reason)
                self.assertEqual(last.received_timestamp, original.received_timestamp)
                self.assertEqual(self.rows('system', 'reader_diagnostic')[-1]['payload']['after_revision'],
                                 len(self.rows('status')))
                self.now += timedelta(seconds=1)
                self.write(self.status())
                self.worker.poll()
                original = self.worker.engine.read_state('fuel.main')
                self.assertEqual(original.status, 'current')

    def test_valid_new_file_replacement_keeps_original_value_semantics(self):
        self.write(self.status())
        self.worker.poll()
        self.now += timedelta(seconds=1)
        other = self.status_path.with_name('new-status.json')
        other.write_text(json.dumps(self.status(value=8)), encoding='utf-8')
        os.replace(other, self.status_path)
        self.worker.poll()
        row = self.worker.engine.read_state('fuel.main')
        self.assertEqual((row.status,row.value), ('current', 8.0))
        self.assertEqual(row.evidence[0].origin.continuity_reason, 'replaced')
        self.assertFalse(self.rows('system','reader_diagnostic'))

    def test_product_resume_skips_status_and_journal_already_on_disk(self):
        payload = self.status()
        self.write(payload)
        self.journal_path.write_text(json.dumps({
            'event':'Location','timestamp':self.now.isoformat(),'StarSystem':'Sol'})+'\n', encoding='utf-8')
        self.worker.poll()
        engine = self.worker.engine
        self.assertEqual(engine.read_state('fuel.main').status, 'unknown')  # Equal timestamp to Location.
        self.now += timedelta(seconds=1)
        self.write(self.status())
        self.worker.poll()
        self.assertEqual(engine.read_state('fuel.main').value, 5)
        old_origin = engine.read_state('fuel.main').evidence[0].origin
        old_row = self.rows('status')[-1]
        old_sample = OfficialSample(old_row['payload'], old_origin)
        previous_status_count, previous_journal_count = len(self.rows('status')), len(self.rows('journal'))
        self.assertTrue(self.worker.pause())
        self.assertFalse(engine.session_active)
        self.assertIsNone(engine.last_known_status_snapshot())
        self.assertTrue(self.worker.start_cycle())
        self.worker.poll()
        self.assertIsNot(self.worker.engine, engine)
        self.assertEqual(self.worker.engine.read_state('fuel.main').status, 'unknown')
        self.assertEqual(self.worker.engine.read_state('location.system').status, 'unknown')
        self.assertEqual((len(self.rows('status')), len(self.rows('journal'))),
                         (previous_status_count, previous_journal_count))
        self.assertNotEqual(dict(self.worker.readers)['status'].reader_run_id, old_origin.reader_run_id)
        self.worker.engine.consume_official(Observation.from_dict(old_row), old_sample)
        self.assertEqual(self.worker.engine.last_rejection, 'official_sample_reader_mismatch')
        self.assertEqual(self.worker.engine.read_state('fuel.main').status, 'unknown')
        self.fixture.handle.close.assert_not_called()

    def test_shutdown_then_r53_teardown_snapshot_stays_trace_only_until_new_readers(self):
        self.write(self.status())
        self.worker.poll()
        engine = self.worker.engine
        original = engine.read_state('fuel.main')
        self.now += timedelta(seconds=1)
        self.journal_path.write_text(json.dumps({'event':'Shutdown','timestamp':self.now.isoformat()})+'\n',
                                     encoding='utf-8')
        self.status_path.write_bytes(b'{')
        self.worker.poll()
        self.assertTrue(engine.session_active)
        self.assertEqual(engine.read_state('fuel.main').status, 'last_known')
        self.now += timedelta(seconds=1)
        teardown = {'event':'Status','timestamp':self.now.isoformat(),'Flags':0}
        self.write(teardown)
        self.worker.poll()
        self.assertEqual(self.rows('status')[-1]['payload'], teardown)
        receipts = self.rows('system','official_source_receipt')
        self.assertEqual(receipts[-1]['payload']['observation_seq'], self.rows('status')[-1]['seq'])
        self.assertFalse(receipts[-1]['payload']['writer_process_verified'])
        self.assertEqual(engine.last_rejection, 'official_stream_awaiting_new_session')
        self.assertIsNone(engine.status_snapshot())
        self.assertEqual(engine.read_state('fuel.main').received_timestamp, original.received_timestamp)
        self.assertTrue(self.worker.pause())
        self.assertFalse(engine.session_active)
        self.assertTrue(self.worker.start_cycle())
        self.worker.poll()
        self.assertTrue(self.worker.engine.session_active)
        self.assertIsNone(self.worker.engine.status_snapshot())
        self.now += timedelta(seconds=1)
        self.write(self.status(value=9))
        self.worker.poll()
        self.assertEqual(self.worker.engine.read_state('fuel.main').value, 9.0)
