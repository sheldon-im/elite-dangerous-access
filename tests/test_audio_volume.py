"""Unit tests for Synthizer master audio volume scaling and launcher persistence symmetry."""
from __future__ import annotations

from pathlib import Path
import queue
import tempfile
import unittest
from unittest.mock import Mock, patch

from elite_access import i18n, spatial_beacon as sb
from elite_access.launcher_controller import LauncherController
from elite_access.launcher_settings import LauncherSettings, load_launcher_settings, save_launcher_settings
from elite_access.runtime.lifecycle import LifecycleMixin


class _FakeProp:
    def __init__(self, value=1.0):
        self.value = value


class _FakeContext:
    def __init__(self):
        self.default_panner_strategy = _FakeProp(None)
        self.position = _FakeProp((0.0, 0.0, 0.0))
        self.orientation = _FakeProp((0.0, 1.0, 0.0, 0.0, 0.0, 1.0))
        self.gain = _FakeProp(1.0)
        self.dec_ref = Mock()


class _FakeSynthizer:
    class PannerStrategy:
        HRTF = 'hrtf'

    def __init__(self):
        self.contexts: list[_FakeContext] = []

    def initialize(self):
        pass

    def shutdown(self):
        pass

    def Context(self):
        ctx = _FakeContext()
        self.contexts.append(ctx)
        return ctx


class AudioVolumeTests(unittest.TestCase):
    def setUp(self):
        self._prev_lang = i18n.get_language_setting()
        self.addCleanup(i18n.set_language, self._prev_lang)
        self.addCleanup(sb.set_synthizer_master_gain, 1.0)

    def test_percent_to_gain_bounds_and_invalid_values(self):
        self.assertAlmostEqual(sb.audio_volume_percent_to_gain(100), 1.0)
        self.assertAlmostEqual(sb.audio_volume_percent_to_gain(50), 0.5)
        self.assertAlmostEqual(sb.audio_volume_percent_to_gain(5), 0.05)
        self.assertAlmostEqual(sb.audio_volume_percent_to_gain(0), 0.05)
        self.assertAlmostEqual(sb.audio_volume_percent_to_gain(250), 1.0)
        for bad in (True, False, None, '50', float('nan'), float('inf')):
            with self.subTest(bad=bad):
                self.assertAlmostEqual(sb.audio_volume_percent_to_gain(bad), 1.0)

    def test_master_gain_applies_to_new_and_active_synthizer_context(self):
        fake_sy = _FakeSynthizer()
        sb.set_synthizer_master_gain(0.4)
        self.assertAlmostEqual(sb.get_synthizer_master_gain(), 0.4)

        with (
            patch.object(sb, '_SYNTHIZER_MOD', fake_sy),
            patch.object(sb, '_SYNTHIZER_REFS', 1),
            patch.object(sb, '_SYNTHIZER_CTX', None),
            patch.object(sb, '_SYNTHIZER_CTX_REFS', 0),
        ):
            _sy, ctx = sb.acquire_synthizer_context()
            self.assertAlmostEqual(ctx.gain.value, 0.4)
            sb.set_synthizer_master_gain(0.2)
            self.assertAlmostEqual(ctx.gain.value, 0.2)
            sb.release_synthizer_context()
            ctx.dec_ref.assert_called_once()

    def test_controller_preserves_audio_volume_when_other_settings_change(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            save_launcher_settings(project, LauncherSettings(auto_attach=False, audio_volume_percent=40))
            ctrl = LauncherController(
                project,
                process_finder=lambda _exe: [],
                preset_status_fn=lambda **_kw: {'active': False, 'ship_preset': 'KeyboardMouseOnly'},
            )
            self.addCleanup(ctrl.shutdown)
            self.assertAlmostEqual(sb.get_synthizer_master_gain(), 0.4)

            for lang in ('ko', 'en'):
                with i18n.use_language(lang):
                    ctrl.update_setting(verbosity='quiet')
                    ctrl.update_setting(horizon_beacon_enabled=False)
                    ctrl.update_setting(language=lang)
                    saved = load_launcher_settings(project)
                    self.assertEqual(saved.audio_volume_percent, 40)
                    self.assertAlmostEqual(sb.get_synthizer_master_gain(), 0.4)
                    self.assertIn('40%', ctrl.snapshot().status_text)

            ctrl.update_setting(audio_volume_percent=70)
            self.assertEqual(load_launcher_settings(project).audio_volume_percent, 70)
            self.assertAlmostEqual(sb.get_synthizer_master_gain(), 0.7)

    def test_lifecycle_drain_updates_master_gain_live(self):
        class _Host(LifecycleMixin):
            def __init__(self):
                self._pending_settings_ops = queue.SimpleQueue()
                self._language = 'auto'
                self._initial_verbosity = 'normal'
                self.controller = None
                self.provider = None
                self.horizon_beacon = None
                self.mining_sonar = None
                self.proximity_beacon = None
                self.collider_soundscape = None
                self.post_jump_avoidance = None
                self.eddn_contributor = None
                self.state = {}
                self._audio_volume_percent = 100

            def _wake_provider(self):
                pass

            def _sync_dashboard_context(self):
                pass

        host = _Host()
        host.apply_settings(LauncherSettings(audio_volume_percent=30))
        host._drain_pending_settings()
        self.assertEqual(host._audio_volume_percent, 30)
        self.assertAlmostEqual(sb.get_synthizer_master_gain(), 0.3)

        host.set_audio_volume_percent(80)
        host._drain_pending_settings()
        self.assertEqual(host._audio_volume_percent, 80)
        self.assertAlmostEqual(sb.get_synthizer_master_gain(), 0.8)


if __name__ == '__main__':
    unittest.main()
