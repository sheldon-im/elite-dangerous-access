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

    def test_4_axis_celestial_defaults_normalization_legacy_migration_and_merge_non_clobber(self):
        from elite_access.launcher_settings import (
            VALID_BEACON_DETOUR_POLICIES,
            VALID_CELESTIAL_AUDIO_MODES,
            VALID_CELESTIAL_GUARD_MODES,
            VALID_POST_JUMP_BEHAVIORS,
        )
        from elite_access.launcher_sync_helpers import merge_launcher_settings

        # 1. Defaults & constructor normalization for legacy boolean flags.
        defaults = LauncherSettings()
        self.assertEqual(defaults.celestial_guard_mode, 'balanced')
        self.assertEqual(defaults.post_jump_behavior, 'dethrottle_only')
        self.assertEqual(defaults.beacon_detour_policy, 'auto')
        self.assertEqual(defaults.celestial_audio_mode, 'auto')

        cam_off = LauncherSettings(proximity_audio_enabled=False)
        self.assertEqual(cam_off.celestial_audio_mode, 'off')
        self.assertFalse(cam_off.proximity_audio_enabled)

        pjb_off = LauncherSettings(post_jump_avoidance_enabled=False)
        self.assertEqual(pjb_off.post_jump_behavior, 'off')
        self.assertFalse(pjb_off.post_jump_avoidance_enabled)
        self.assertFalse(pjb_off.seamless_post_jump_beacon)

        pjb_turn = LauncherSettings(seamless_post_jump_beacon=False)
        self.assertEqual(pjb_turn.post_jump_behavior, 'dethrottle_and_turn')
        self.assertTrue(pjb_turn.post_jump_avoidance_enabled)
        self.assertFalse(pjb_turn.seamless_post_jump_beacon)

        # 2. from_mapping(to_dict()) round-trip across every valid axis value.
        for cgm in VALID_CELESTIAL_GUARD_MODES:
            for pjb in VALID_POST_JUMP_BEHAVIORS:
                for bdp in VALID_BEACON_DETOUR_POLICIES:
                    for cam in VALID_CELESTIAL_AUDIO_MODES:
                        s = LauncherSettings(
                            celestial_guard_mode=cgm,
                            post_jump_behavior=pjb,
                            beacon_detour_policy=bdp,
                            celestial_audio_mode=cam,
                        )
                        rt = LauncherSettings.from_mapping(s.to_dict())
                        self.assertEqual(rt, s)

        # 3. Legacy JSON migration without 4-axis keys.
        mig_seamless = LauncherSettings.from_mapping({'post_jump_avoidance_enabled': True, 'seamless_post_jump_beacon': True})
        self.assertEqual(mig_seamless.post_jump_behavior, 'dethrottle_only')
        mig_turn = LauncherSettings.from_mapping({'post_jump_avoidance_enabled': True, 'seamless_post_jump_beacon': False})
        self.assertEqual(mig_turn.post_jump_behavior, 'dethrottle_and_turn')

        # 4. merge_launcher_settings preserves non-updated axes cleanly.
        cur = LauncherSettings(
            celestial_guard_mode='alert_only',
            post_jump_behavior='dethrottle_and_turn',
            beacon_detour_policy='emergency_only',
            celestial_audio_mode='emergency_only',
        )
        m1 = merge_launcher_settings(cur, celestial_guard_mode='assisted')
        self.assertEqual(m1.celestial_guard_mode, 'assisted')
        self.assertEqual(m1.post_jump_behavior, 'dethrottle_and_turn')
        self.assertEqual(m1.beacon_detour_policy, 'emergency_only')
        self.assertEqual(m1.celestial_audio_mode, 'emergency_only')

    def test_legacy_on_foot_auto_steer_key_ignored_on_load(self):
        loaded = LauncherSettings.from_mapping({'on_foot_auto_steer_enabled': True, 'verbosity': 'verbose'})
        self.assertEqual(loaded.verbosity, 'verbose')
        self.assertFalse(hasattr(loaded, 'on_foot_auto_steer_enabled'))
        self.assertNotIn('on_foot_auto_steer_enabled', loaded.to_dict())


if __name__ == '__main__':
    unittest.main()
