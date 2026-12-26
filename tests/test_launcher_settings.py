"""Unit tests for persistent launcher settings."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from elite_access.launcher_settings import (
    DEFAULT_AUDIO_VOLUME_PERCENT,
    LauncherSettings,
    VALID_AUDIO_VOLUMES,
    VALID_LANGUAGES,
    load_launcher_settings,
    save_launcher_settings,
    settings_path,
)


class LauncherSettingsTests(unittest.TestCase):
    def test_defaults_when_missing_or_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            loaded = load_launcher_settings(project)
            self.assertEqual(loaded, LauncherSettings())
            self.assertEqual(loaded.language, 'auto')

            path = settings_path(project)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{not valid json', encoding='utf-8')
            self.assertEqual(load_launcher_settings(project), LauncherSettings())

    def test_roundtrip_and_invalid_field_normalization(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            saved = save_launcher_settings(project, LauncherSettings(
                verbosity='verbose',
                horizon_beacon_enabled=False,
                post_jump_avoidance_enabled=False,
                auto_attach=False,
                install_root=r'C:\Games\Elite',
                language='en',
            ))
            self.assertEqual(saved.verbosity, 'verbose')
            self.assertFalse(saved.horizon_beacon_enabled)
            self.assertEqual(saved.language, 'en')
            self.assertEqual(load_launcher_settings(project), saved)

            # Invalid field values normalize back to safe defaults
            normalized = LauncherSettings.from_mapping({
                'verbosity': 'screaming',
                'horizon_beacon_enabled': 'yes',
                'post_jump_avoidance_enabled': 1,
                'auto_attach': None,
                'install_root': '   ',
                'language': 'fr',
            })
            self.assertEqual(normalized, LauncherSettings())

    def test_language_persistence_normalization_and_legacy_json_compat(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            for lang in VALID_LANGUAGES:
                with self.subTest(language=lang):
                    saved = save_launcher_settings(project, LauncherSettings(language=lang))
                    self.assertEqual(saved.language, lang)
                    loaded = load_launcher_settings(project)
                    self.assertEqual(loaded.language, lang)

            # Invalid language types/values fall back cleanly to 'auto'
            for bad in ('', 'ja', 'KO', 'EN', 123, None, True):
                with self.subTest(bad_language=bad):
                    normalized = LauncherSettings.from_mapping({'language': bad})
                    self.assertEqual(normalized.language, 'auto')

            # Legacy JSON saved before the 'language' field existed loads cleanly
            path = settings_path(project)
            path.parent.mkdir(parents=True, exist_ok=True)
            legacy_payload = {
                'verbosity': 'quiet',
                'horizon_beacon_enabled': False,
                'post_jump_avoidance_enabled': True,
                'auto_attach': False,
                'install_root': r'C:\Legacy\Elite',
            }
            path.write_text(json.dumps(legacy_payload), encoding='utf-8')
            loaded_legacy = load_launcher_settings(project)
            self.assertEqual(loaded_legacy.verbosity, 'quiet')
            self.assertFalse(loaded_legacy.horizon_beacon_enabled)
            self.assertTrue(loaded_legacy.post_jump_avoidance_enabled)
            self.assertFalse(loaded_legacy.auto_attach)
            self.assertEqual(loaded_legacy.install_root, r'C:\Legacy\Elite')
            self.assertEqual(loaded_legacy.language, 'auto')
            self.assertTrue(loaded_legacy.proximity_audio_enabled)

    def test_proximity_audio_enabled_default_roundtrip_and_normalization(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            self.assertTrue(LauncherSettings().proximity_audio_enabled)
            saved_off = save_launcher_settings(project, LauncherSettings(proximity_audio_enabled=False))
            self.assertFalse(saved_off.proximity_audio_enabled)
            self.assertFalse(load_launcher_settings(project).proximity_audio_enabled)

            saved_on = save_launcher_settings(project, LauncherSettings(proximity_audio_enabled=True))
            self.assertTrue(saved_on.proximity_audio_enabled)
            self.assertTrue(load_launcher_settings(project).proximity_audio_enabled)

            for bad in ('false', 0, None, []):
                with self.subTest(bad_prox=bad):
                    norm = LauncherSettings.from_mapping({'proximity_audio_enabled': bad})
                    self.assertTrue(norm.proximity_audio_enabled)

    def test_eddn_enabled_defaults_false_roundtrips_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            self.assertFalse(LauncherSettings().eddn_enabled)
            self.assertFalse(load_launcher_settings(project).eddn_enabled)

            saved_on = save_launcher_settings(project, LauncherSettings(eddn_enabled=True))
            self.assertTrue(saved_on.eddn_enabled)
            self.assertTrue(load_launcher_settings(project).eddn_enabled)

            saved_off = save_launcher_settings(project, LauncherSettings(eddn_enabled=False))
            self.assertFalse(saved_off.eddn_enabled)
            self.assertFalse(load_launcher_settings(project).eddn_enabled)

            for bad in ('true', 1, None, [], {}):
                with self.subTest(bad_eddn=bad):
                    norm = LauncherSettings.from_mapping({'eddn_enabled': bad})
                    self.assertFalse(norm.eddn_enabled)

    def test_auto_check_updates_defaults_true_roundtrips_and_normalizes(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            self.assertTrue(LauncherSettings().auto_check_updates)
            self.assertTrue(load_launcher_settings(project).auto_check_updates)

            saved_off = save_launcher_settings(project, LauncherSettings(auto_check_updates=False))
            self.assertFalse(saved_off.auto_check_updates)
            self.assertFalse(load_launcher_settings(project).auto_check_updates)

            saved_on = save_launcher_settings(project, LauncherSettings(auto_check_updates=True))
            self.assertTrue(saved_on.auto_check_updates)
            self.assertTrue(load_launcher_settings(project).auto_check_updates)

            for bad in ('false', 0, None, [], {}):
                with self.subTest(bad_auto_check=bad):
                    norm = LauncherSettings.from_mapping({'auto_check_updates': bad})
                    self.assertTrue(norm.auto_check_updates)

    def test_audio_volume_percent_default_roundtrip_and_normalization(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            self.assertEqual(LauncherSettings().audio_volume_percent, DEFAULT_AUDIO_VOLUME_PERCENT)
            self.assertEqual(load_launcher_settings(project).audio_volume_percent, 100)

            for vol in VALID_AUDIO_VOLUMES:
                with self.subTest(audio_volume_percent=vol):
                    saved = save_launcher_settings(project, LauncherSettings(audio_volume_percent=vol))
                    self.assertEqual(saved.audio_volume_percent, vol)
                    self.assertEqual(load_launcher_settings(project).audio_volume_percent, vol)

            for bad in (0, -10, 150, 35, 50.0, '50', True, False, None, [], {}):
                with self.subTest(bad_audio_volume=bad):
                    norm = LauncherSettings.from_mapping({'audio_volume_percent': bad})
                    self.assertEqual(norm.audio_volume_percent, 100)

            path = settings_path(project)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'verbosity': 'normal'}), encoding='utf-8')
            self.assertEqual(load_launcher_settings(project).audio_volume_percent, 100)


if __name__ == '__main__':
    unittest.main()
