"""Offline unit tests for scripts/diagnose_live.py and Developer Guide sync."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import diagnose_live  # noqa: E402
from elite_access.product_provider import ProductContext  # noqa: E402
from native.build_support import FEATURES  # noqa: E402
from native.data_flow.models import (  # noqa: E402
    CargoItemView,
    DataFlowSnapshot,
    GameSessionView,
    InventoryModulesView,
    LocationRouteView,
    MissionItemView,
    MissionsView,
    ModuleItemView,
    RouteHop,
)
from native.scaleform.models import UIFocusSnapshot  # noqa: E402
from native.ship_state.views import (  # noqa: E402
    ShipCargoView,
    ShipDefenceView,
    ShipEngineView,
    ShipFsdView,
    ShipFuelView,
    ShipHeatView,
    ShipNavTargetView,
    ShipPhysicsView,
    ShipStateSnapshot,
)
from native.status_bridge import LiveStatusSnapshot  # noqa: E402
from native.ui_root.views import (  # noqa: E402
    ScaleformRootGate,
    StationMenuRootView,
    UIRootSnapshot,
)

BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
UNKNOWN_BUILD = '0' * 64


def _make_real_ship_snapshot() -> ShipStateSnapshot:
    status = LiveStatusSnapshot(
        flags=151060493,
        flags2=0,
        fire_group=0,
        pips=(2, 8, 2),
        gui_focus=5,
        balance=1000,
        fuel_main=50.0,
        fuel_reservoir=0.5,
        cargo=4.0,
        latitude=1.0,
        longitude=2.0,
        heading=90,
        altitude=120,
        planet_radius=1_000_000.0,
        legal_state='Clean',
        disk_throttle_elapsed_s=0.1,
        dirty=False,
        status_mgr_addr=0x1000,
    )
    return ShipStateSnapshot(
        status=status,
        engine=ShipEngineView(speed_m_s=0.0, throttle_ratio=0.5),
        physics=ShipPhysicsView(
            ship_pos=(0.0, 0.0, 0.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, 150.0),
            angular_velocity=(0.0, 0.0, 0.0),
            speed_m_s=150.0,
        ),
        heat=ShipHeatView(heat_ratio=0.32),
        fuel=ShipFuelView(
            main_current=50.0,
            main_capacity=64.0,
            reservoir_current=0.5,
            reservoir_capacity=0.8,
        ),
        defence=ShipDefenceView(hull_ratio=1.0, shield_ratio=0.9, shields_up=True),
        fsd=ShipFsdView(state_code=0, state_name='idle'),
        cargo=ShipCargoView(used=4, capacity=64),
        nav_target=ShipNavTargetView(target_name='Dromi', distance_m=1200.0),
        active_components=('FuelManager',),
    )


def _make_real_focus_snapshot() -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind='station_menu',
        root_class='StationMenu2App',
        screen_label='Station Services',
        section_name='main',
        section_label='Main',
        popup_label=None,
        control_name='MissionBoardButton',
        control_class='Button',
        texts=('Mission Board',),
        gui_focus=5,
    )


def _make_real_data_flow_snapshot() -> DataFlowSnapshot:
    return DataFlowSnapshot(
        build_id=BUILD_4502,
        source_roots=('PlayerData', 'GalaxyMap'),
        entity_pools=('StationComponent',),
        etds_subsystem_count=3,
        session=GameSessionView(is_online=True),
        location_route=LocationRouteView(
            star_system='Dromi',
            station_name='Mawson Dock',
            route_hops=(RouteHop(star_system='Dromi'), RouteHop(star_system='Matet')),
        ),
        inventory_modules=InventoryModulesView(
            ship_type='Sidewinder',
            cargo_capacity=64,
            modules=(ModuleItemView(slot='FrameShiftDrive', item='int_hyperdrive_size2_class5'),),
            cargo_items=(CargoItemView(name='gold', count=4),),
        ),
        missions=MissionsView(
            active=(MissionItemView(mission_id='m1', name='Courier'),),
        ),
    )


def _make_real_ui_root_snapshot() -> UIRootSnapshot:
    return UIRootSnapshot(
        status=None,
        active_contexts=('StationMenu',),
        game_state={},
        gate=ScaleformRootGate(focused_class='Button'),
        station_menu=StationMenuRootView(station_name='Mawson Dock'),
    )


class _FakeReader:
    def __init__(self, project: Path, *, fail_data: bool = False) -> None:
        self.project = project
        self.fail_data = fail_data
        self.closed = False
        self.seen_gui_focus: int | None = None

    def read_ship_state_snapshot(self, context, **kwargs):
        return _make_real_ship_snapshot(), 1

    def read_focus(self, context, *, gui_focus: int | None = None, should_abort=None):
        self.seen_gui_focus = gui_focus
        return _make_real_focus_snapshot(), 2

    def read_data_flow_snapshot(self, context, *, ship_snapshot=None, status_snapshot=None):
        if self.fail_data:
            raise RuntimeError(r'failed reading C:\Users\홍길동\secret.bin')
        return _make_real_data_flow_snapshot(), [], 3

    def read_ui_root_snapshot(self, context, **kwargs):
        return _make_real_ui_root_snapshot(), 4

    def close(self) -> None:
        self.closed = True


class DiagnoseLiveTests(unittest.TestCase):
    def test_offline_known_and_unknown_build_support(self) -> None:
        with redirect_stdout(io.StringIO()) as out:
            rc = diagnose_live.main(['--project', str(REPO_ROOT), '--no-live', '--only', 'build', '--build-id', BUILD_4502, '--json'])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data['build']['profile_loaded'])
        self.assertEqual(data['build']['profile_game_version'], '4.5.0.2')
        for feat in FEATURES:
            self.assertTrue(data['build']['supported_features'][feat], f'Expected {feat} supported')

        with redirect_stdout(io.StringIO()) as out_unk:
            rc_unk = diagnose_live.main(['--project', str(REPO_ROOT), '--no-live', '--only', 'build', '--build-id', UNKNOWN_BUILD, '--json'])
        self.assertEqual(rc_unk, 0)
        data_unk = json.loads(out_unk.getvalue())
        self.assertFalse(data_unk['build']['profile_loaded'])
        self.assertTrue(all(not v for v in data_unk['build']['supported_features'].values()))

    def test_exe_hashing_and_invalid_cli_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'EliteDangerous64.exe'
            payload = b'fake-exe-bytes'
            exe.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()
            with redirect_stdout(io.StringIO()) as out:
                rc = diagnose_live.main(['--project', str(REPO_ROOT), '--no-live', '--only', 'build', '--exe', str(exe), '--json'])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())['build']['build_id'], expected_sha)

            with redirect_stderr(io.StringIO()):
                self.assertEqual(diagnose_live.main(['--no-live', '--exe', str(Path(tmp) / 'missing.exe')]), 1)

        with redirect_stderr(io.StringIO()):
            self.assertEqual(diagnose_live.main(['--no-live', '--build-id', 'not-a-sha']), 1)

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as done:
            diagnose_live.main(['--no-live', '--only', 'bogus'])
        self.assertEqual(done.exception.code, 2)

    def test_cli_rejects_conflicting_offline_and_live_override_flags(self) -> None:
        cases = (
            ['--no-live', '--build-id', BUILD_4502, '--exe', 'EliteDangerous64.exe'],
            ['--build-id', BUILD_4502],
            ['--exe', 'EliteDangerous64.exe'],
        )
        for argv in cases:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as done:
                diagnose_live.main(argv)
            self.assertEqual(done.exception.code, 2)

    def test_sanitize_text_redacts_non_ascii_spaces_prefixes_and_mixed_separators(self) -> None:
        cases = (
            (r'C:\Users\홍길동\Documents\log.txt', r'C:\Users\<user>\Documents\log.txt'),
            (r'C:\Users\John Doe\AppData\Local\x.exe', r'C:\Users\<user>\AppData\Local\x.exe'),
            ('C:/Users/John Doe/repo/file.py', 'C:/Users/<user>/repo/file.py'),
            (r'C:\Users\testuser\repo\a.py', r'C:\Users\<user>\repo\a.py'),
            (r'C:\Users\example_dev\repo\a.py', r'C:\Users\<user>\repo\a.py'),
            (r'C:\Users/mixed_sep\repo\a.py', r'C:\Users/<user>\repo\a.py'),
            (r'Home is C:\Users\alice and see a/b', r'Home is C:\Users\<user> and see a/b'),
            (r'C:\Users\<user>\repo\a.py', r'C:\Users\<user>\repo\a.py'),
            (r'C:\Users\test\repo\a.py', r'C:\Users\test\repo\a.py'),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(diagnose_live.sanitize_text(raw), expected)

    def test_observations_log_summary_redacts_paths_and_skips_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            log_dir = project / 'runtime' / 'sessions' / 's1'
            log_dir.mkdir(parents=True)
            log_path = log_dir / 'observations.jsonl'
            lines = [
                'not json',
                json.dumps({'seq': 1, 'build_id': BUILD_4502, 'observed_at': '2026-12-21T01:00:00Z', 'source': 'status', 'kind': 'Status', 'payload': {'GuiFocus': 0}}),
                json.dumps({'seq': 2, 'build_id': BUILD_4502, 'observed_at': '2026-12-21T01:01:00Z', 'source': 'ui', 'kind': 'ui_focus_unlabelled', 'payload': {'class_path': 'Btn', 'text': r'C:\Users\alice\log.txt'}}),
                json.dumps({'seq': 3, 'build_id': BUILD_4502, 'observed_at': '2026-12-21T01:02:00Z', 'source': 'native', 'kind': 'notice', 'payload': {'reason': 'read_timeout'}}),
            ]
            log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            summary = diagnose_live.summarize_observations_log(project, tail=1)
            self.assertTrue(summary['available'])
            self.assertEqual(summary['total_records'], 3)
            self.assertEqual(summary['malformed_lines'], 1)
            self.assertEqual(summary['diagnostic_counts']['ui_focus_unlabelled'], 1)
            self.assertEqual(summary['diagnostic_counts']['notice'], 1)
            self.assertEqual(len(summary['recent_diagnostics']), 1)
            self.assertEqual(summary['recent_diagnostics'][0]['seq'], 3)
            self.assertNotIn('alice', json.dumps(summary))

    def test_observations_log_oserror_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            log_dir = project / 'runtime' / 'sessions' / 's1'
            log_dir.mkdir(parents=True)
            log_path = log_dir / 'observations.jsonl'
            log_path.write_text('{}\n', encoding='utf-8')
            with patch.object(Path, 'open', side_effect=PermissionError(r'denied C:\Users\홍길동\observations.jsonl')):
                summary = diagnose_live.summarize_observations_log(project, log_path=log_path)
            self.assertFalse(summary['available'])
            self.assertEqual(summary['reason'], 'observations_log_unreadable')
            self.assertNotIn('홍길동', summary['error'])
            self.assertIn('<user>', summary['error'])

    def test_live_collection_all_sections_success_with_real_dataclasses(self) -> None:
        fake_reader = _FakeReader(REPO_ROOT, fail_data=False)
        ctx = ProductContext.current(
            BUILD_4502,
            'test-diag',
            1,
            {'pid': 1234, 'creation': 999, 'path': r'C:\Games\EliteDangerous64.exe'},
        )
        with patch.object(diagnose_live, 'format_ui_focus', return_value='Mission Board button'), \
             patch.object(diagnose_live, 'format_ui_root_context_summary', return_value='Station Menu') as mock_root_summary:
            results = diagnose_live.collect_live_sections(
                REPO_ROOT,
                ctx,
                sections={'ship', 'focus', 'data', 'ui_root'},
                supported=frozenset(FEATURES),
                gui_focus=None,
                reader_factory=lambda _proj: fake_reader,
            )

        self.assertTrue(fake_reader.closed)
        self.assertEqual(fake_reader.seen_gui_focus, 5)
        mock_root_summary.assert_called_once()
        self.assertEqual(mock_root_summary.call_args.kwargs.get('active_root_class'), 'StationMenu2App')
        self.assertTrue(results['ship']['available'])
        self.assertIs(results['ship']['shields_up'], True)
        self.assertEqual(results['ship']['speed_m_s'], 150.0)
        self.assertTrue(results['data']['available'])
        self.assertEqual(results['data']['source_roots'], ['PlayerData', 'GalaxyMap'])
        self.assertEqual(results['data']['location_route']['star_system'], 'Dromi')
        self.assertEqual(results['data']['location_route']['station_name'], 'Mawson Dock')
        self.assertEqual(results['data']['location_route']['route_hop_count'], 2)
        self.assertEqual(results['data']['inventory_modules']['ship_type'], 'Sidewinder')
        self.assertEqual(results['data']['inventory_modules']['module_count'], 1)
        self.assertEqual(results['data']['inventory_modules']['cargo_item_count'], 1)
        self.assertEqual(results['data']['missions']['active_count'], 1)
        self.assertEqual(results['ui_root']['active_views'], ['station_menu'])

        plain = diagnose_live.format_plain_report({
            'build': {'attached': True, 'build_id': BUILD_4502, 'supported_features': {f: True for f in FEATURES}},
            **results,
        })
        self.assertIn('[DataFlowHub]', plain)
        self.assertIn('Location: Dromi / Mawson Dock (route hops: 2)', plain)
        self.assertIn('Ship: Sidewinder, Modules: 1, Cargo items: 1, Active missions: 1', plain)
        self.assertIn('[UIRootHub]', plain)
        self.assertIn('Active views: station_menu', plain)

    def test_live_collection_isolates_errors_and_closes_reader(self) -> None:
        fake_reader = _FakeReader(REPO_ROOT, fail_data=True)
        ctx = ProductContext.current(
            BUILD_4502,
            'test-diag',
            1,
            {'pid': 1234, 'creation': 999, 'path': r'C:\Games\EliteDangerous64.exe'},
        )
        with patch.object(diagnose_live, 'format_ui_focus', return_value='Mission Board button'), \
             patch.object(diagnose_live, 'format_ui_root_context_summary', return_value='Station Menu'):
            results = diagnose_live.collect_live_sections(
                REPO_ROOT,
                ctx,
                sections={'ship', 'focus', 'data', 'ui_root'},
                supported=frozenset(FEATURES),
                gui_focus=None,
                reader_factory=lambda _proj: fake_reader,
            )

        self.assertTrue(fake_reader.closed)
        self.assertTrue(results['ship']['available'])
        self.assertIs(results['ship']['shields_up'], True)
        self.assertEqual(results['ship']['speed_m_s'], 150.0)
        self.assertTrue(results['focus']['available'])
        self.assertFalse(results['data']['available'])
        self.assertNotIn('홍길동', results['data']['error'])
        self.assertIn('<user>', results['data']['error'])
        self.assertTrue(results['ui_root']['available'])

        plain = diagnose_live.format_plain_report({'build': {'attached': True, 'build_id': BUILD_4502, 'supported_features': {f: True for f in FEATURES}}, **results})
        self.assertIn('Unavailable:', plain)
        self.assertNotIn('홍길동', plain)

    def test_exe_and_live_discovery_oserror_fail_closed_with_sanitized_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'EliteDangerous64.exe'
            exe.write_bytes(b'dummy')
            with patch.object(
                diagnose_live,
                '_sha256_file',
                side_effect=PermissionError(r'locked C:\Users\홍길동\EliteDangerous64.exe'),
            ), redirect_stderr(io.StringIO()) as err:
                rc = diagnose_live.main(['--project', str(REPO_ROOT), '--no-live', '--exe', str(exe)])
            self.assertEqual(rc, 1)
            self.assertNotIn('홍길동', err.getvalue())
            self.assertIn('<user>', err.getvalue())

            live_identity = {'pid': 4242, 'creation': 999, 'path': str(exe)}
            with patch.object(diagnose_live, 'processes', return_value=[live_identity]), \
                 patch.object(
                     diagnose_live,
                     '_sha256_file',
                     side_effect=PermissionError(r'locked C:\Users\홍길동\EliteDangerous64.exe'),
                 ), \
                 redirect_stdout(io.StringIO()) as out:
                rc_live = diagnose_live.main(['--project', str(REPO_ROOT), '--only', 'build,ship', '--json'])
            self.assertEqual(rc_live, 0)
            payload = json.loads(out.getvalue())
            self.assertTrue(payload['build']['attached'])
            self.assertIsNone(payload['build']['build_id'])
            self.assertIn('<user>', payload['build']['build_error'])
            self.assertNotIn('홍길동', payload['build']['build_error'])
            self.assertEqual(payload['ship']['reason'], 'build_id_unavailable')
            self.assertIn('<user>', payload['ship']['error'])
            self.assertNotIn('홍길동', payload['ship']['error'])

        with patch.object(diagnose_live, 'processes', side_effect=OSError(r'denied C:\Users\홍길동')), \
             redirect_stdout(io.StringIO()) as out_proc:
            rc_proc = diagnose_live.main(['--project', str(REPO_ROOT), '--only', 'build,ship', '--json'])
        self.assertEqual(rc_proc, 0)
        proc_payload = json.loads(out_proc.getvalue())
        self.assertFalse(proc_payload['build']['attached'])
        self.assertEqual(proc_payload['ship']['reason'], 'game_not_running')
        self.assertIn('<user>', proc_payload['ship']['error'])
        self.assertNotIn('홍길동', proc_payload['ship']['error'])

    def test_plain_report_surfaces_sanitized_collector_build_and_log_errors(self) -> None:
        report = {
            'build': {
                'attached': True,
                'pid': 1234,
                'build_id': None,
                'build_error': r'PermissionError: locked C:\Users\홍길동\EliteDangerous64.exe',
                'profile_loaded': False,
                'collector_ready': False,
                'collector_error': r'sha mismatch at C:\Users\홍길동\native\build\elite-native-collector.exe',
                'collector_hint': 'Build with ./native/build.ps1 -Test',
                'supported_features': {f: False for f in FEATURES},
            },
            'logs': {
                'available': False,
                'reason': 'observations_log_unreadable',
                'error': r'denied C:\Users\홍길동\observations.jsonl',
            },
        }
        plain = diagnose_live.format_plain_report(report)
        self.assertIn('Build error:', plain)
        self.assertIn('Collector error:', plain)
        self.assertIn('Collector hint:', plain)
        self.assertIn('Error:', plain)
        self.assertNotIn('홍길동', plain)
        self.assertIn('<user>', plain)

    def test_developer_guides_document_stage1_diagnostics_in_sync(self) -> None:
        required = (
            'scripts/diagnose_live.py',
            'native/build_profiles.py',
            'native/profiles/',
            'native/build_support.py',
            'scripts/check_pr_hygiene.py',
        )
        for name in ('developer-guide.md', 'developer-guide-kr.md'):
            with self.subTest(doc=name):
                text = (REPO_ROOT / name).read_text(encoding='utf-8')
                for token in required:
                    self.assertIn(token, text, f'{name} missing {token}')


if __name__ == '__main__':
    unittest.main()
