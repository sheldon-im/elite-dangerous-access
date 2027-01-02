from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / 'src') not in sys.path:
    sys.path.insert(0, str(_ROOT / 'src'))

from elite_access.desktop import Desktop, DesktopCancelled, LIVE_HORIZONS_PRODUCT, is_live_horizons_product
from elite_access.i18n import use_language
from elite_access import runtime_common as common
from elite_access.runtime import ProductWorker, session_bootstrap


class LauncherHorizonsAndOnFootTests(unittest.TestCase):
    def test_is_live_horizons_product_is_case_insensitive_and_rejects_odyssey_or_legacy(self):
        self.assertTrue(is_live_horizons_product(LIVE_HORIZONS_PRODUCT))
        self.assertTrue(is_live_horizons_product('ELITE DANGEROUS: HORIZONS (FORC-FDEV-DO-38-IN-40)'))
        self.assertFalse(is_live_horizons_product('ELITE DANGEROUS: ODYSSEY (FORC-FDEV-DO-1000)'))
        self.assertFalse(is_live_horizons_product('Legacy Horizons (FORC-FDEV-D-1013)'))
        self.assertFalse(is_live_horizons_product(None))
        self.assertFalse(is_live_horizons_product(''))

    def test_ensure_live_horizons_switches_odyssey_and_skips_when_already_horizons(self):
        desktop = Desktop(_ROOT)
        target = {'pid': 123, 'creation': 456, 'path': r'C:\Games\EDLaunch.exe'}

        # 1. Login required -> returns without calling select-product
        with patch.object(desktop, 'call', return_value={'kind': 'launcher_login_required'}) as mock_call:
            res = desktop.ensure_live_horizons(target)
        self.assertEqual(res['status'], 'launcher_login_required')
        mock_call.assert_called_once_with('inspect', target, stop=None, timeout=15.0)

        # 2. Already Live Horizons (uppercase) -> no switch needed
        with patch.object(desktop, 'call', return_value={
            'kind': 'launcher',
            'product': 'ELITE DANGEROUS: HORIZONS (FORC-FDEV-DO-38-IN-40)',
            'button': 'PLAY',
            'enabled': True,
        }) as mock_call:
            res = desktop.ensure_live_horizons(target)
        self.assertEqual(res['status'], 'already_horizons')
        mock_call.assert_called_once()

        # 3. Odyssey selected -> invokes select-product
        calls = [
            {
                'kind': 'launcher',
                'product': 'ELITE DANGEROUS: ODYSSEY (FORC-FDEV-DO-1000)',
                'button': 'PLAY',
                'enabled': True,
            },
            {
                'kind': 'launcher',
                'product': LIVE_HORIZONS_PRODUCT,
                'button': 'PLAY',
                'enabled': True,
                'selected': True,
                'already_selected': False,
            },
        ]
        with patch.object(desktop, 'call', side_effect=calls) as mock_call:
            res = desktop.ensure_live_horizons(target)
        self.assertEqual(res['status'], 'switched')
        self.assertEqual(res['previous_product'], 'ELITE DANGEROUS: ODYSSEY (FORC-FDEV-DO-1000)')
        self.assertEqual(mock_call.call_count, 2)
        self.assertEqual(mock_call.call_args_list[1].args[0], 'select-product')

    def test_proactive_waiting_for_game_switches_launcher_once_per_instance(self):
        worker = object.__new__(ProductWorker)
        worker.project = _ROOT
        worker.install = {'launcher': r'C:\Games\EDLaunch.exe'}
        worker.stop = MagicMock()
        worker._launcher_horizons_checked = set()
        notices: list[str] = []
        records: list[tuple[str, str, dict]] = []
        worker.notice = lambda msg: notices.append(msg)
        worker.record = lambda ch, kind, payload: records.append((ch, kind, payload))

        fake_proc = {'pid': 9001, 'creation': 777, 'path': r'C:\Games\EDLaunch.exe'}
        fake_desktop = MagicMock()
        fake_desktop.helper = MagicMock()
        fake_desktop.helper.is_file.return_value = True
        fake_desktop.ensure_live_horizons.return_value = {
            'status': 'switched',
            'previous_product': 'ELITE DANGEROUS: ODYSSEY (FORC-FDEV-DO-1000)',
            'observation': {'kind': 'launcher', 'product': LIVE_HORIZONS_PRODUCT},
        }

        with use_language('ko'), \
             patch('elite_access.runtime.game_attach.Desktop', return_value=fake_desktop), \
             patch('elite_access.runtime.game_attach.processes', return_value=[fake_proc]):
            worker._proactively_select_horizons_if_launcher_open()
            # Second poll for same launcher instance must be a no-op
            worker._proactively_select_horizons_if_launcher_open()

        self.assertEqual(fake_desktop.ensure_live_horizons.call_count, 1)
        self.assertEqual(len(notices), 1)
        self.assertIn('Live Horizons', notices[0])
        self.assertEqual(records[0][1], 'launcher_horizons_switched')

    def test_on_foot_warning_announces_once_and_resets_when_back_in_ship(self):
        worker = object.__new__(ProductWorker)
        worker._on_foot_warning_spoken = False
        notices: list[str] = []
        records: list[tuple[str, str, dict]] = []
        worker.notice = lambda msg: notices.append(msg)
        worker.record = lambda ch, kind, payload: records.append((ch, kind, payload))

        # Trigger on_foot twice -> only 1 announcement
        with use_language('ko'):
            worker._check_odyssey_on_foot_warning('on_foot')
            worker._check_odyssey_on_foot_warning('on_foot')
        self.assertEqual(len(notices), 1)
        self.assertIn('Odyssey 도보', notices[0])
        self.assertIn('PageUp', notices[0])
        self.assertEqual(records[0][1], 'odyssey_on_foot_detected')

        # Switch to ship, then back to on_foot in EN -> resets and announces in English
        worker._check_odyssey_on_foot_warning('ship')
        with use_language('en'):
            worker._check_odyssey_on_foot_warning('on_foot')
        self.assertEqual(len(notices), 2)
        self.assertIn('Odyssey on-foot navigation', notices[1])
        self.assertIn('PageUp', notices[1])

    def test_ensure_live_horizons_wait_for_play_retries_transient_disabled_play(self):
        desktop = Desktop(_ROOT)
        target = {'pid': 321, 'creation': 654, 'path': r'C:\Games\EDLaunch.exe'}
        odyssey = {
            'kind': 'launcher',
            'product': 'ELITE DANGEROUS: ODYSSEY (FORC-FDEV-DO-1000)',
            'button': 'PLAY',
            'enabled': True,
        }
        disabled_play = {
            'kind': 'launcher',
            'product': LIVE_HORIZONS_PRODUCT,
            'button': 'PLAY',
            'enabled': False,
        }
        enabled_play = {
            'kind': 'launcher',
            'product': LIVE_HORIZONS_PRODUCT,
            'button': 'PLAY',
            'enabled': True,
        }

        # 1. select-product returns disabled Play -> retries inspect until enabled
        now = {'t': 0.0}
        def advance(dt):
            now['t'] += dt
        with patch('elite_access.desktop.time.monotonic', side_effect=lambda: now['t']), \
             patch('elite_access.desktop.time.sleep', side_effect=advance), \
             patch.object(desktop, 'call', side_effect=[odyssey, dict(disabled_play, selected=True), disabled_play, enabled_play]) as mock_call:
            res = desktop.ensure_live_horizons(target, wait_for_play=True, play_timeout=5.0, poll_interval=0.25)
        self.assertEqual(res['status'], 'switched')
        self.assertTrue(res['observation']['enabled'])
        self.assertEqual([c.args[0] for c in mock_call.call_args_list], ['inspect', 'select-product', 'inspect', 'inspect'])
        self.assertEqual(now['t'], 0.5)

        # 2. select-product returns enabled, then follow-up inspect transiently sees disabled Play -> retries until enabled
        now['t'] = 0.0
        with patch('elite_access.desktop.time.monotonic', side_effect=lambda: now['t']), \
             patch('elite_access.desktop.time.sleep', side_effect=advance), \
             patch.object(desktop, 'call', side_effect=[odyssey, dict(enabled_play, selected=True), disabled_play, enabled_play]) as mock_call:
            res = desktop.ensure_live_horizons(target, wait_for_play=True, play_timeout=5.0, poll_interval=0.25)
        self.assertEqual(res['status'], 'switched')
        self.assertTrue(res['observation']['enabled'])
        self.assertEqual([c.args[0] for c in mock_call.call_args_list], ['inspect', 'select-product', 'inspect', 'inspect'])
        self.assertEqual(now['t'], 0.25)

        # 3. Non-Play action (UPDATE) is never retried
        now['t'] = 0.0
        update_state = {'kind': 'launcher', 'product': LIVE_HORIZONS_PRODUCT, 'button': 'UPDATE', 'enabled': False}
        with patch('elite_access.desktop.time.monotonic', side_effect=lambda: now['t']), \
             patch('elite_access.desktop.time.sleep', side_effect=advance), \
             patch.object(desktop, 'call', side_effect=[odyssey, dict(update_state, selected=True), update_state]) as mock_call:
            res = desktop.ensure_live_horizons(target, wait_for_play=True, play_timeout=5.0, poll_interval=0.25)
        self.assertEqual(res['observation']['button'], 'UPDATE')
        self.assertEqual([c.args[0] for c in mock_call.call_args_list], ['inspect', 'select-product', 'inspect'])
        self.assertEqual(now['t'], 0.0)

        # 4. Bounded timeout returns last disabled state without looping forever
        now['t'] = 0.0
        with patch('elite_access.desktop.time.monotonic', side_effect=lambda: now['t']), \
             patch('elite_access.desktop.time.sleep', side_effect=advance), \
             patch.object(desktop, 'call', side_effect=[odyssey, dict(disabled_play, selected=True), disabled_play, disabled_play, disabled_play]) as mock_call:
            res = desktop.ensure_live_horizons(target, wait_for_play=True, play_timeout=0.5, poll_interval=0.25)
        self.assertFalse(res['observation']['enabled'])
        self.assertEqual(now['t'], 0.5)

        # 5. Stop event cancels immediately during post-switch wait
        stop = threading.Event()
        def cancel_on_wait(_dt):
            stop.set()
            return True
        now['t'] = 0.0
        with patch('elite_access.desktop.time.monotonic', side_effect=lambda: now['t']), \
             patch.object(stop, 'wait', side_effect=cancel_on_wait), \
             patch.object(desktop, 'call', side_effect=[odyssey, dict(disabled_play, selected=True)]) as mock_call:
            with self.assertRaises(DesktopCancelled):
                desktop.ensure_live_horizons(target, stop=stop, wait_for_play=True, play_timeout=5.0, poll_interval=0.25)
        self.assertEqual([c.args[0] for c in mock_call.call_args_list], ['inspect', 'select-product'])

    def test_cli_bootstrap_auto_launch_post_switch_play_readiness_retry_ko_and_en(self):
        launcher_proc = {'pid': 88, 'creation': 1001, 'path': r'C:\Games\EDLaunch.exe'}
        odyssey = {
            'kind': 'launcher',
            'product': 'ELITE DANGEROUS: ODYSSEY (FORC-FDEV-DO-1000)',
            'button': 'PLAY',
            'enabled': True,
        }
        disabled_play = {
            'kind': 'launcher',
            'product': LIVE_HORIZONS_PRODUCT,
            'button': 'PLAY',
            'enabled': False,
        }
        enabled_play = {
            'kind': 'launcher',
            'product': LIVE_HORIZONS_PRODUCT,
            'button': 'PLAY',
            'enabled': True,
        }

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), tempfile.TemporaryDirectory() as td, use_language(lang):
                root = Path(td)
                exe = root / 'EliteDangerous64.exe'
                exe.write_bytes(b'fixture-exe')
                install = {
                    'build_id': 'a' * 64,
                    'executable': str(exe),
                    'install_root': str(root),
                    'launcher': r'C:\Games\EDLaunch.exe',
                    'present_additions': [],
                }
                worker = ProductWorker({'mode': 'product', 'project': str(root), 'session_id': f'cli-{lang}'})
                notices: list[str] = []
                records: list[tuple[str, str, dict]] = []
                worker.notice = lambda msg: notices.append(msg)
                worker.record = lambda ch, kind, payload: records.append((ch, kind, payload))
                worker.publish = lambda *_a, **_kw: None
                worker.prepare_output = lambda: None
                worker.adopt_launched_game = MagicMock()

                real_desktop = Desktop(root)
                now = {'t': 0.0}
                def fake_wait(dt):
                    now['t'] += dt
                    return False

                with patch.object(session_bootstrap, 'discover_install', return_value=install), \
                     patch.object(session_bootstrap, 'read_bindings', return_value={}), \
                     patch.object(session_bootstrap, 'TraceStore', return_value=MagicMock(path=root / 'trace.jsonl')), \
                     patch.object(session_bootstrap, 'processes', return_value=[]), \
                     patch.object(common, 'verify_executable', return_value={'size': 11}), \
                     patch.object(session_bootstrap, 'Desktop', return_value=real_desktop), \
                     patch.object(real_desktop, 'launcher', return_value=launcher_proc), \
                     patch.object(real_desktop, 'call', side_effect=[
                         odyssey,
                         dict(disabled_play, selected=True),
                         disabled_play,
                         enabled_play,
                         dict(enabled_play, play_requested=True),
                     ]) as mock_call, \
                     patch('elite_access.desktop.time.monotonic', side_effect=lambda: now['t']), \
                     patch.object(worker.stop, 'wait', side_effect=fake_wait):
                    worker.bootstrap()

                self.assertEqual(
                    [c.args[0] for c in mock_call.call_args_list],
                    ['inspect', 'select-product', 'inspect', 'inspect', 'play'],
                )
                worker.adopt_launched_game.assert_called_once()
                self.assertTrue(any(kind == 'launcher_horizons_switched' for _, kind, _ in records))
                if lang == 'ko':
                    self.assertTrue(any('Live Horizons로 자동 전환' in m for m in notices))
                else:
                    self.assertTrue(any('Switching automatically to Live Horizons' in m for m in notices))

                # Also verify bounded timeout when Play stays disabled after switching (no play call)
                worker_timeout = ProductWorker({'mode': 'product', 'project': str(root), 'session_id': f'cli-to-{lang}'})
                worker_timeout.notice = lambda _msg: None
                worker_timeout.record = lambda *_a: None
                worker_timeout.publish = lambda *_a, **_kw: None
                worker_timeout.prepare_output = lambda: None
                worker_timeout.adopt_launched_game = MagicMock()
                desktop_to = Desktop(root)
                now['t'] = 0.0
                def advance_big(dt):
                    now['t'] += max(dt, 10.0)
                    return False

                with patch.object(session_bootstrap, 'discover_install', return_value=install), \
                     patch.object(session_bootstrap, 'read_bindings', return_value={}), \
                     patch.object(session_bootstrap, 'TraceStore', return_value=MagicMock(path=root / 'trace2.jsonl')), \
                     patch.object(session_bootstrap, 'processes', return_value=[]), \
                     patch.object(common, 'verify_executable', return_value={'size': 11}), \
                     patch.object(session_bootstrap, 'Desktop', return_value=desktop_to), \
                     patch.object(desktop_to, 'launcher', return_value=launcher_proc), \
                     patch.object(desktop_to, 'call', side_effect=[
                         odyssey,
                         dict(disabled_play, selected=True),
                         disabled_play,
                         disabled_play,
                     ]) as mock_call_to, \
                     patch('elite_access.desktop.time.monotonic', side_effect=lambda: now['t']), \
                     patch.object(worker_timeout.stop, 'wait', side_effect=advance_big):
                    with self.assertRaises(RuntimeError) as ctx:
                        worker_timeout.bootstrap()

                self.assertNotIn('play', [c.args[0] for c in mock_call_to.call_args_list])
                worker_timeout.adopt_launched_game.assert_not_called()
                if lang == 'ko':
                    self.assertIn('준비 상태가 아닙니다', str(ctx.exception))
                else:
                    self.assertIn('not ready to start the game', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
