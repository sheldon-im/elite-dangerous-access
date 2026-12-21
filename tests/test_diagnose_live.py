"""Offline unit tests for scripts/diagnose_live.py and Developer Guide sync."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import diagnose_live  # noqa: E402
from elite_access.product_provider import ProductContext  # noqa: E402
from native.build_support import FEATURES  # noqa: E402

BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
UNKNOWN_BUILD = '0' * 64


@dataclass
class _FakeSessionView:
    mode: str = 'open'


class _FakeFocusSnap:
    def to_record(self):
        return {
            'screen_kind': 'station_menu',
            'root_class': 'StationMenu2App',
            'control_name': 'MissionBoardButton',
            'control_class': 'Button',
            'texts': ['Mission Board'],
        }


class _FakeReader:
    def __init__(self, project: Path, *, fail_data: bool = False) -> None:
        self.project = project
        self.fail_data = fail_data
        self.closed = False
        self.seen_gui_focus: int | None = None

    def read_ship_state_snapshot(self, context, **kwargs):
        snap = SimpleNamespace(
            status=SimpleNamespace(
                flags=151060493,
                flags2=0,
                gui_focus=5,
                altitude=120.5,
                heading=90.0,
                latitude=1.0,
                longitude=2.0,
                pips=(2, 8, 2),
                fuel_main=50.0,
                fuel_reservoir=0.5,
                cargo=4.0,
                legal_state='Clean',
                balance=1000,
            ),
            engine=SimpleNamespace(speed_m_s=150.0, throttle_ratio=0.5),
            physics=SimpleNamespace(speed_m_s=150.0),
            heat=SimpleNamespace(heat_percent=32.0, overheating=False),
            fuel=SimpleNamespace(main_current=50.0, main_capacity=64.0, reservoir_current=0.5, reservoir_capacity=0.8),
            defence=SimpleNamespace(hull_ratio=1.0, shield_ratio=0.9, shield_up=True),
            fsd=SimpleNamespace(state_name='idle', state_code=0),
            cargo=SimpleNamespace(used=4, capacity=64),
            nav_target=SimpleNamespace(target_name='Dromi', best_distance_m=1200.0),
            active_components=('FuelManager',),
        )
        return snap, 1

    def read_focus(self, context, *, gui_focus: int | None = None, should_abort=None):
        self.seen_gui_focus = gui_focus
        return _FakeFocusSnap(), 2

    def read_data_flow_snapshot(self, context, *, ship_snapshot=None, status_snapshot=None):
        if self.fail_data:
            raise RuntimeError(r'failed reading C:\Users\alice\secret.bin')
        snap = SimpleNamespace(
            source_roots=('PlayerData', 'GalaxyMap'),
            entity_pools=('StationComponent',),
            etds_subsystem_count=3,
            session=_FakeSessionView(mode='solo'),
            location_route=SimpleNamespace(
                star_system='Dromi',
                station_name='Mawson Dock',
                body_name=None,
                route_hops=(1, 2),
            ),
            inventory_modules=SimpleNamespace(
                ship_type='Sidewinder',
                cargo_capacity=64,
                modules=('m1', 'm2'),
                cargo_items=('c1',),
            ),
            missions=SimpleNamespace(active_count=1),
        )
        return snap, [], 3

    def read_ui_root_snapshot(self, context, **kwargs):
        snap = SimpleNamespace(
            main_menu=None,
            station_menu=object(),
            outfitting=None,
            mission_board=None,
            external_panel=None,
            role_panel=None,
            map_ui=None,
            codex=None,
            player_data=None,
            audio_player=None,
        )
        return snap, 4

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
            self.assertIn('<user>', diagnose_live.sanitize_text(r'C:\Users\alice\log.txt'))

    def test_live_collection_propagates_gui_focus_isolates_errors_and_closes_reader(self) -> None:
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
        self.assertEqual(fake_reader.seen_gui_focus, 5)
        self.assertTrue(results['ship']['available'])
        self.assertEqual(results['ship']['status']['altitude'], 120.5)
        self.assertTrue(results['focus']['available'])
        self.assertEqual(results['focus']['formatted_speech'], 'Mission Board button')
        self.assertFalse(results['data']['available'])
        self.assertNotIn('alice', results['data']['error'])
        self.assertIn('<user>', results['data']['error'])
        self.assertTrue(results['ui_root']['available'])
        self.assertEqual(results['ui_root']['active_views'], ['station_menu'])
        self.assertEqual(results['ui_root']['context_summary'], 'Station Menu')

        plain = diagnose_live.format_plain_report({'build': {'attached': True, 'build_id': BUILD_4502, 'supported_features': {f: True for f in FEATURES}}, **results})
        self.assertIn('[ShipStateHub]', plain)
        self.assertIn('[Scaleform Focus]', plain)
        self.assertIn('Mission Board button', plain)
        self.assertIn('Unavailable:', plain)
        self.assertNotIn('alice', plain)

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
