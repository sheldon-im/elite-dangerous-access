"""Pure adapter gates and closed byte replay; process creation is forbidden."""
from __future__ import annotations

import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from elite_access.menu_acquisition import AcquisitionCancelled, AcquisitionError, AcquisitionNotReady, CaptureControl
from elite_access.product_provider import ProductContext
from native import registered_ui_acquisition as module
from native.module_watch import ModuleWatchSession

ROOT = Path(__file__).resolve().parents[1]
BUILD = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
CLOSED = ROOT / 'runtime/sessions/20261104T020242Z-1254b521/internal/addressless-graphics-adapter-closed-condition-01'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def without_runtime_clock(value):
    if isinstance(value, dict):
        return {key: without_runtime_clock(item) for key, item in value.items()
                if key not in ('started_at', 'finished_at', 'elapsed_seconds')}
    if isinstance(value, list):
        return [without_runtime_clock(item) for item in value]
    return value


def control(seconds=60):
    return CaptureControl(threading.Event(), threading.Event(), time.monotonic() + seconds)


def result(context, *, state='local_settings_focus'):
    return {'build_id': context.build_id, 'session_id': context.session_id,
        'game': {'pid': context.pid, 'creation': context.creation, 'path': context.executable},
        'complete': True, 'product_eligible': False, 'generation': None, 'aba_excluded': False,
        'atomic_snapshot': False, 'active_input_owner_verified': False, 'modal_order_verified': False,
        'global_uniqueness_verified': False, 'input_delivery_verified': False,
        'object_lifetime': 'unproven', 'manual_address_input': False,
        'packet_end': {'validated': True, 'pending': False}, 'candidate_count': 1,
        'candidates': [{'root_class': 'InventedRoot', 'details': {'menu_state': state}}]}


class FakeSession:
    def __init__(self, binary_digest):
        self.digest = binary_digest
        self.child = object()
        self.reader_thread = None
        self.entered = self.closed = False
        self.close_calls = 0
        self.keep_child = False
        self.enter_error = None

    def __enter__(self):
        self.entered = True
        if self.enter_error:
            raise self.enter_error
        return self

    def close(self):
        self.close_calls += 1
        self.closed = True
        if not self.keep_child:
            self.child = None


class FakeBackend(module.RegisteredUiAcquisitionBackend):
    """The test substitutes both the source loader and session creation."""
    def __init__(self, project, pins, **kw):
        super().__init__(project, pins, **kw)
        self.created = []
        self.mutation = None
        self.prepared_session = None
        self.probe_result = None

    def _load_module(self, name):
        return SimpleNamespace(BUILD_ID=BUILD)

    def _new_session(self, context, output, capture_control):
        session = self.prepared_session or FakeSession(self.pins.collector_sha256)
        self.created.append(session)
        return session

    def _probe(self, session, context, capture_control, emit):
        emit({'event': 'invented_fixture_request'})
        if self.mutation:
            self.mutation()
        return copy.deepcopy(self.probe_result if self.probe_result is not None else result(context))


class AdapterFixtures(unittest.TestCase):
    def setUp(self):
        self.no_process = patch('subprocess.Popen', side_effect=AssertionError('process_creation_forbidden'))
        self.no_process.start(); self.addCleanup(self.no_process.stop)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name).resolve()
        for name in ('native/registered_ui_acquisition.py', 'native/registered_ui_probe.py',
                     'native/module_watch.py', 'src/elite_access/menu_acquisition.py'):
            path = self.project / name; path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('# invented inert pin fixture\n', encoding='utf-8')
        self.binary = self.project / module.COLLECTOR_RELATIVE
        self.binary.parent.mkdir(parents=True); self.binary.write_bytes(b'invented nonexecutable collector bytes')
        self.context = ProductContext(BUILD, 'invented-session', 1, 1234, 999, 'C:/fixture/game.exe')
        self.pins = self.make_pins()

    def make_pins(self):
        return module.ReadOnlyPins(BUILD, digest(self.binary), {
            name: digest(self.project / name) for name in module.required_source_paths(self.project)})

    def backend(self, pins='default'):
        b = FakeBackend(self.project, self.pins if pins == 'default' else pins)
        self.addCleanup(b.close)
        return b


class AdapterTests(AdapterFixtures):
    def test_no_pins_never_constructs_session(self):
        b = self.backend(None)
        with self.assertRaisesRegex(AcquisitionNotReady, 'pins_not_configured'):
            b.capture(self.context, control())
        self.assertEqual(b.created, []); self.assertTrue(b.close().complete)

    def test_source_and_binary_changes_reject_before_session(self):
        for path in (self.binary, self.project / 'native/module_watch.py'):
            with self.subTest(path=path):
                original = path.read_bytes(); path.write_bytes(original + b'\n# changed')
                b = self.backend()
                with self.assertRaisesRegex(AcquisitionNotReady, 'pin_mismatch'):
                    b.capture(self.context, control())
                self.assertFalse(b.created); path.write_bytes(original)

    def test_missing_binary_is_explicit_not_ready_before_session(self):
        self.binary.unlink()
        b = self.backend()
        with self.assertRaisesRegex(AcquisitionNotReady, 'pin_files_unavailable'):
            b.capture(self.context, control())
        self.assertFalse(b.created); self.assertTrue(b.close().complete)

    def test_static_closure_includes_conditional_and_relative_imports(self):
        source = self.project / 'native/registered_ui_probe.py'
        source.write_text('if False:\n    from . import invented_dependency\n', encoding='utf-8')
        dependency = self.project / 'native/invented_dependency.py'
        dependency.write_text('from elite_access import invented_second\n', encoding='utf-8')
        second = self.project / 'src/elite_access/invented_second.py'
        second.write_text('# inert\n', encoding='utf-8')
        paths = module.required_source_paths(self.project)
        self.assertIn('native/invented_dependency.py', paths)
        self.assertIn('src/elite_access/invented_second.py', paths)
        b = self.backend()
        with self.assertRaisesRegex(AcquisitionNotReady, 'manifest_incomplete_or_extra'):
            b.capture(self.context, control())
        self.assertFalse(b.created)

    def test_extra_pin_and_mutable_mapping_are_not_trusted(self):
        supplied = dict(self.pins.sources)
        pins = module.ReadOnlyPins(BUILD, self.pins.collector_sha256, supplied)
        supplied['native/not_used.py'] = 'a'*64
        self.assertNotIn('native/not_used.py', pins.sources)
        b = self.backend(module.ReadOnlyPins(BUILD, self.pins.collector_sha256, supplied))
        with self.assertRaisesRegex(AcquisitionNotReady, 'manifest_incomplete_or_extra'):
            b.capture(self.context, control())

    def test_bad_pin_paths_and_sha_are_rejected(self):
        for key in ('../escape.py', 'native/../escape.py', 'C:/escape.py', 'native\\escape.py', 'native/file.exe'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                module.ReadOnlyPins(BUILD, 'a'*64, {key: 'b'*64})
        with self.assertRaises(ValueError):
            module.ReadOnlyPins(BUILD, 'NOT_A_HASH', dict(self.pins.sources))

    def test_build_and_session_rejected_before_session(self):
        for context in (replace(self.context, build_id='b'*64), replace(self.context, session_id='../escape')):
            with self.subTest(context=context):
                b = self.backend()
                with self.assertRaises(AcquisitionNotReady):
                    b.capture(context, control())
                self.assertFalse(b.created)

    def test_known_probe_build_is_checked_before_opening_collector(self):
        b = self.backend(); b._load_module = lambda _: SimpleNamespace(BUILD_ID='b'*64)
        with self.assertRaisesRegex(AcquisitionNotReady, 'probe_build_mismatch'):
            b.capture(self.context, control())
        self.assertFalse(b.created)

    def test_loaded_import_from_other_checkout_is_not_pinned_disk_source(self):
        b = module.RegisteredUiAcquisitionBackend(self.project, self.pins)
        with self.assertRaisesRegex(AcquisitionNotReady, 'import_origin_mismatch'):
            b._load_module('native.module_watch')

    def test_fixed_session_arguments_have_no_address_or_selector(self):
        b = self.backend(); constructor = Mock(return_value=object())
        b._load_module = lambda _: SimpleNamespace(ModuleWatchSession=constructor)
        module.RegisteredUiAcquisitionBackend._new_session(b, self.context, self.project, control())
        args, kw = constructor.call_args
        self.assertEqual(args, (self.binary, {'pid': 1234, 'creation': 999, 'path': 'C:/fixture/game.exe'}, BUILD))
        self.assertEqual(set(kw), {'output', 'timeout'})
        self.assertLessEqual(kw['timeout'], 1)

    def test_fixed_probe_details_and_limits_preserve_existing_gates(self):
        from native.registered_ui_probe import Limits
        b = self.backend(); probe = Mock(return_value=result(self.context))
        b._load_module = lambda _: SimpleNamespace(BUILD_ID=BUILD, Limits=Limits, probe_registered_ui=probe)
        session = object(); emit = Mock()
        module.RegisteredUiAcquisitionBackend._probe(b, session, self.context, control(8), emit)
        args, kw = probe.call_args
        self.assertEqual(args, (session,))
        self.assertEqual(set(kw), {'game', 'session_id', 'details', 'emit', 'limits'})
        self.assertIs(kw['details'], True); self.assertEqual(kw['limits'].max_requests, 12000)
        self.assertGreater(kw['limits'].max_seconds, 1); self.assertLessEqual(kw['limits'].max_seconds, 8)

    def test_completed_capture_stays_diagnostic_and_closes_only_original_session(self):
        b = self.backend(); captured = b.capture(self.context, control())
        self.assertEqual(captured.outcome, 'captured')
        self.assertEqual(captured.local_fields, ('InventedRoot/local_settings_focus',))
        self.assertFalse(captured.diagnostics['product_eligible'])
        self.assertFalse(captured.diagnostics['acquisition_complete'])
        self.assertEqual(captured.diagnostics['host_context_validation'], 'caller_before_and_after_required')
        self.assertIsNone(captured.diagnostics['lifetime_generation'])
        self.assertFalse(b.created[0].closed)
        self.assertTrue(b.close().complete); self.assertEqual(b.created[0].close_calls, 1)
        with self.assertRaisesRegex(AcquisitionError, 'already_used'):
            b.capture(self.context, control())

    def test_unsupported_complete_root_has_no_local_fields(self):
        b = self.backend(); b.probe_result = result(self.context, state='not_supported')
        captured = b.capture(self.context, control())
        self.assertEqual(captured.outcome, 'unsupported'); self.assertEqual(captured.local_fields, ())

    def test_settings_dialog_is_only_a_local_diagnostic_after_packet_validation(self):
        b = self.backend(); b.probe_result = result(self.context, state='local_settings_dialog')
        captured = b.capture(self.context, control())
        self.assertEqual(captured.outcome, 'captured')
        self.assertEqual(captured.local_fields, ('InventedRoot/local_settings_dialog',))
        self.assertFalse(captured.diagnostics['product_eligible'])
        self.assertIsNone(captured.diagnostics['lifetime_generation'])

    def test_failed_packet_requires_all_candidates_discarded(self):
        base = result(self.context); base['complete'] = False
        b = self.backend(); b.probe_result = base
        with self.assertRaisesRegex(AcquisitionError, 'retained_candidates'):
            b.capture(self.context, control())
        for key in ('candidate_count', 'candidates'):
            del base[key]
        b = self.backend(); b.probe_result = base
        self.assertEqual(b.capture(self.context, control()).outcome, 'invalidated')

    def test_native_end_identity_scope_and_strict_count_are_required(self):
        changes = ({'packet_end': {'validated': False, 'pending': True}}, {'session_id': 'old'},
            {'game': {'pid': 4321, 'creation': 999, 'path': 'C:/fixture/game.exe'}},
            {'product_eligible': True}, {'generation': 1}, {'aba_excluded': True},
            {'global_uniqueness_verified': True}, {'input_delivery_verified': True},
            {'candidate_count': True})
        for change in changes:
            with self.subTest(change=change):
                b = self.backend(); b.probe_result = {**result(self.context), **change}
                with self.assertRaises(AcquisitionError):
                    b.capture(self.context, control())

    def test_post_capture_pin_change_cannot_publish_pending_result(self):
        b = self.backend()
        b.mutation = lambda: self.binary.write_bytes(b'different inert fixture binary')
        with self.assertRaisesRegex(AcquisitionNotReady, 'collector_pin_mismatch'):
            b.capture(self.context, control())
        self.assertTrue(b.close().complete)
        self.assertFalse(list(self.project.glob('runtime/menu-acquisition/**/summary.json')))

    def test_opened_digest_change_and_enter_failure_remain_owned_for_close(self):
        for error in (None, RuntimeError('fixture_enter_failed')):
            with self.subTest(error=error):
                b = self.backend(); session = FakeSession('f'*64); session.enter_error = error
                b.prepared_session = session
                with self.assertRaises((AcquisitionError, RuntimeError)):
                    b.capture(self.context, control())
                self.assertIs(b.session, session); self.assertTrue(b.close().complete)
                self.assertTrue(session.closed)

    def test_close_pending_retains_same_child_and_does_not_claim_cleanup(self):
        b = self.backend(); b.capture(self.context, control()); session = b.session
        session.keep_child = True
        self.assertFalse(b.close().complete); self.assertIs(b.session, session)
        session.keep_child = False
        self.assertTrue(b.close().complete); self.assertEqual(session.close_calls, 2)

    def test_close_from_other_thread_rejected_without_touching_child(self):
        b = self.backend(); b.capture(self.context, control()); errors = []
        def wrong_thread():
            try: b.close()
            except AcquisitionError as error: errors.append(str(error))
        thread = threading.Thread(target=wrong_thread); thread.start(); thread.join(1)
        self.assertEqual(errors, ['read_only_backend_wrong_cleanup_thread'])
        self.assertEqual(b.session.close_calls, 0)

    def test_cancel_before_and_after_read_blocks_bytes(self):
        c = control(); target = Mock(); guarded = module._GuardedSession(target, c)
        c.cancel.set()
        with self.assertRaises(AcquisitionCancelled): guarded.read(1, 1, 1, 1, 1)
        target.read.assert_not_called(); c.cancel.clear()
        target.read.side_effect = lambda *_: (c.host_cancel.set(), b'not-delivered')[1]
        with self.assertRaises(AcquisitionCancelled): guarded.read(1, 1, 1, 1, 1)


class ClosedPacketTests(AdapterFixtures):
    """Replay closed rows using their original URI header and eager text contracts."""
    def setUp(self):
        super().setUp()
        if not (CLOSED / 'summary.json').is_file():
            self.skipTest('clone-local closed packet is not distributed')

    def replay(self, *, failed_end=False):
        from native.registered_ui_probe import DiscoveryPacket, HomeDiscoveryPacket, probe_registered_ui
        summary = json.loads((CLOSED / 'summary.json').read_text(encoding='utf-8-sig'))
        paths = [CLOSED / name for name in ('summary.json', 'reads.jsonl', 'requests.jsonl')]
        hashes = {p: digest(p) for p in paths}
        rows = [json.loads(line) for line in paths[1].read_text(encoding='utf-8-sig').splitlines()]
        requests = [json.loads(line) for line in paths[2].read_text(encoding='utf-8-sig').splitlines()]
        self.assertTrue(all(row['source'] == 'native' and row['schema'] == 1 for row in rows))
        commands = {row['payload']['command_id']: row for row in rows if 'command_id' in row['payload']}
        attempts = {row['collector_command_id_expected']: row for row in requests if row['event'] == 'attempt'}
        identity = next(row['payload'] for row in rows if row['kind'] == 'native_identity')
        total = summary['request_count']; self.assertEqual(total, 5471)
        self.assertEqual(set(commands), set(range(1, total + 3)))
        self.assertEqual(identity['image_sha256'], summary['build_id'])
        self.assertEqual(identity['pid'], summary['game']['pid'])
        self.assertEqual(int(identity['creation_filetime']), summary['game']['creation'])
        owner_test = self
        class RecordedSession(ModuleWatchSession):
            """Test-only historical v1 replay; never accepts a live collector."""
            max_pipeline_reads = 0  # Closed replay has no pipe.

            def __init__(self):
                self.game = copy.deepcopy(summary['game']); self.build_id = summary['build_id']
                self.module_base = int(summary['module_base'], 0); self.module_size = identity['module_size']
                self.command_id = 0; self.packet_id = None; self.child = None
                self.closed = False; self.connection_failed = False; self.reader_thread = None
                self.digest = owner_test.pins.collector_sha256
            def __enter__(self): return self
            def close(self): self.closed = True
            def begin(self, max_commands, max_elapsed_ms):
                if (self.packet_id is not None or type(max_commands) is not int or
                        type(max_elapsed_ms) is not int or not 1 <= max_commands <= 12000 or
                        not 1 <= max_elapsed_ms <= 300000):
                    raise ValueError('packet_begin_invalid')
                value = self._exchange(f'begin {max_commands} {max_elapsed_ms}', 'native_packet_started')
                if (not self._identity_matches(value) or value.get('packet_id') != self.command_id or
                        value.get('pending') is not True or value.get('validated') is not False or
                        value.get('max_commands') != max_commands or value.get('max_elapsed_ms') != max_elapsed_ms or
                        value.get('mapping_validation') != 'packet_end_pending'):
                    raise ValueError('closed_v1_packet_begin_mismatch')
                self.packet_id, self.pending_commands = self.command_id, 0
                self._packet_command_limit = max_commands
                return value
            def _pending(self, payload):
                if (not self._identity_matches(payload) or self.packet_id is None or
                        payload.get('packet_id') != self.packet_id or payload.get('pending') is not True or
                        payload.get('validated') is not False or
                        payload.get('mapping_validation') != 'packet_end_pending'):
                    raise ValueError('closed_v1_pending_mismatch')
                self.pending_commands += 1
                if self.pending_commands > self._packet_command_limit:
                    raise ValueError('closed_v1_command_limit_exceeded')
            def end(self):
                if self.packet_id is None:
                    raise ValueError('packet_not_started')
                packet, count = self.packet_id, self.pending_commands
                value = self._exchange(f'end {packet}', 'native_packet_finished')
                if (not self._identity_matches(value) or value.get('packet_id') != packet or
                        value.get('validated') is not True or value.get('pending') is not False or
                        value.get('commands') != count or
                        value.get('first_command_id') != (packet + 1 if count else 0) or
                        value.get('last_command_id') != (self.command_id - 1 if count else 0) or
                        value.get('mapping_validation') != 'packet_first_use_and_end' or
                        value.get('anchor_validation') != 'per_request_and_end' or
                        value.get('identity_and_file_verified_at_end') is not True or
                        value.get('atomic_snapshot') is not False or value.get('aba_excluded') is not False):
                    raise ValueError('closed_v1_packet_end_mismatch')
                self.packet_id = None
                return value
            def _exchange(self, line, kind):
                self.command_id += 1; row = commands[self.command_id]
                owner_test.assertEqual(row['kind'], kind)
                if self.command_id == 1:
                    expected = 'begin 12000 20000'
                elif self.command_id == total + 2:
                    expected = 'end 1'
                else:
                    request = attempts[self.command_id]; args = request['request']; tag = request['kind']
                    expected = (f"object {args['address']} {args['vtable_rva']} " +
                        ' '.join(f'{o}:{n}' for o,n in args['fields'])) if tag == 'object' else \
                        tag + ' ' + ' '.join(map(str, args))
                owner_test.assertEqual(line, expected, 'closed owner/span/request order changed')
                payload = copy.deepcopy(row['payload'])
                if failed_end and self.command_id == total + 2: payload['validated'] = False
                return payload
        class ReplayBackend(FakeBackend):
            def _probe(self, session, context, capture_control, emit):
                return probe_registered_ui(session, game=summary['game'], session_id=summary['session_id'],
                                           details=True, emit=emit)
        backend = ReplayBackend(self.project, self.pins); self.addCleanup(backend.close)
        recorded = backend.prepared_session = RecordedSession()
        context = ProductContext.current(summary['build_id'], summary['session_id'], 1, summary['game'])
        def legacy_uri_header(read, node, slot, *, with_hash=False):
            # This archived packet predates typed URI reads. Replay its exact
            # wire requests here. Typed production behavior is tested separately.
            raw = read(node, 40, slot, node, 40)
            pointer, = struct.unpack_from('<Q', raw)
            hash_value, length = struct.unpack_from('<2I', raw, 0x1c)
            return pointer, length, hash_value if with_hash else None

        def legacy_text_contract(collect):
            def run(packet, chain, *, defer_text):
                owner_test.assertIs(defer_text, True)
                # This archived packet contains the exact old eager text order.
                # Only the closed replay uses it. Current production never does.
                return collect(packet, chain, defer_text=False)
            return run

        with (patch('native.as3_catalog._namespace_uri_header', legacy_uri_header),
              patch('native.focus_manager_domain._namespace_uri_header', legacy_uri_header),
              patch.object(HomeDiscoveryPacket, 'collect_current_chain',
                           legacy_text_contract(HomeDiscoveryPacket.collect_current_chain)),
              patch.object(DiscoveryPacket, 'collect_current_chain',
                           legacy_text_contract(DiscoveryPacket.collect_current_chain))):
            captured = backend.capture(context, control())
        self.assertEqual(recorded.command_id, total + 2)
        self.assertEqual({p: digest(p) for p in paths}, hashes)
        self.assertTrue(backend.close().complete)
        return captured, summary

    def test_closed_native_packet_exact_owner_order_and_end_are_replayed(self):
        captured, summary = self.replay()
        self.assertEqual(captured.outcome, 'captured')
        replay = captured.diagnostics['raw_result']
        self.assertTrue(replay['complete']); self.assertFalse(replay['product_eligible'])
        self.assertEqual(replay['packet_end'], summary['packet_end'])
        self.assertEqual(without_runtime_clock(replay['candidates']),
                         without_runtime_clock(summary['candidates']))
        self.assertIsNone(replay['generation']); self.assertFalse(replay['aba_excluded'])

    def test_closed_packet_end_failure_discards_all_candidates(self):
        captured, _ = self.replay(failed_end=True)
        self.assertEqual(captured.outcome, 'invalidated'); self.assertEqual(captured.local_fields, ())
        self.assertFalse(captured.diagnostics['raw_result']['complete'])
        for name in ('registry', 'button_groups', 'candidates', 'candidate_count'):
            self.assertNotIn(name, captured.diagnostics['raw_result'])


if __name__ == '__main__':
    unittest.main()
