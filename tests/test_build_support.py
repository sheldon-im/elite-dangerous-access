"""Per-feature game-build support registry and its spoken notice (Refs #10)."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.build_support_speech import build_support_notice
from elite_access.i18n import use_language
from elite_access.runtime.poll_loop import PollLoopMixin
from elite_access.ui import UIProvider
from native.as3_catalog import BUILD_ID
from native.build_support import FEATURES, supported_features
from native.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD

FAKE_BUILD = 'f' * 64
# A new build where only the docking and collision vtables have been ported.
PARTIAL_VTABLES = {FAKE_BUILD: {'DockingHudCtrl': 0x10, 'ShipDockingComponent': 0x20, 'CollisionWarning': 0x30}}


class SupportedFeaturesTests(unittest.TestCase):
    def test_current_menu_build_supports_every_feature(self):
        self.assertEqual(supported_features(BUILD_ID), frozenset(FEATURES))

    def test_unknown_or_missing_build_supports_nothing(self):
        for build_id in (None, '', FAKE_BUILD):
            with self.subTest(build_id=build_id):
                self.assertEqual(supported_features(build_id), frozenset())

    def test_feature_is_on_only_when_its_own_table_has_the_build(self):
        with patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, PARTIAL_VTABLES):
            self.assertEqual(supported_features(FAKE_BUILD), frozenset({'docking', 'collision'}))

    def test_zero_vtable_fails_closed(self):
        broken = {FAKE_BUILD: {'CollisionWarning': 0}}
        with patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, broken):
            self.assertEqual(supported_features(FAKE_BUILD), frozenset())


class BuildSupportNoticeTests(unittest.TestCase):
    def test_fully_supported_build_says_nothing(self):
        for lang in ('en', 'ko'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertIsNone(build_support_notice(BUILD_ID))

    def test_partial_build_names_off_and_working_features(self):
        expected = {
            'en': 'This game build is not fully supported yet. '
                  'Not available: menus, radar, nearby contact distances, and live ship readouts. '
                  'Still working: docking pad guidance, collision warnings, and Journal and status announcements.',
            'ko': '이 게임 빌드는 아직 완전히 지원되지 않습니다. '
                  '사용할 수 없음: 메뉴, 레이더, 주변 대상 거리, 실시간 함선 상태. '
                  '계속 동작: 도킹 패드 안내, 충돌 경고, 저널과 상태 안내.',
        }
        with patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, PARTIAL_VTABLES):
            for lang, text in expected.items():
                with self.subTest(lang=lang), use_language(lang):
                    self.assertEqual(build_support_notice(FAKE_BUILD), text)

    def test_unknown_build_says_only_journal_and_status_work(self):
        expected = {
            'en': 'This game build is not supported yet for memory reading. '
                  'Only Journal and status announcements work.',
            'ko': '이 게임 빌드의 메모리 읽기를 아직 지원하지 않습니다. 저널과 상태 안내만 동작합니다.',
        }
        for lang, text in expected.items():
            with self.subTest(lang=lang), use_language(lang):
                self.assertEqual(build_support_notice(FAKE_BUILD), text)


def _holder(build_id, provider=None):
    spoken = []
    engine = SimpleNamespace(make_message=lambda text, _prio, key, **_kw: (key, text))
    holder = SimpleNamespace(engine=engine, install={'build_id': build_id}, deliver=spoken.extend,
                             provider=provider if provider is not None else Mock(spec=UIProvider))
    return holder, spoken


class AnnounceAccessLimitsTests(unittest.TestCase):
    def test_build_notice_once_per_cycle_and_replaces_menu_line(self):
        holder, spoken = _holder(FAKE_BUILD)
        for _ in range(3):
            PollLoopMixin._announce_access_limits(holder, 'ui_build_unsupported')
        self.assertEqual([key for key, _ in spoken], ['system:build_support'])
        holder._build_support_announced = False  # start_cycle resets this
        PollLoopMixin._announce_access_limits(holder, 'no_active_ui')
        self.assertEqual([key for key, _ in spoken], ['system:build_support'] * 2)

    def test_supported_build_keeps_runtime_menu_lines(self):
        holder, spoken = _holder(BUILD_ID)
        PollLoopMixin._announce_access_limits(holder, 'ui_build_unsupported')
        PollLoopMixin._announce_access_limits(holder, 'ui_access_denied')
        self.assertEqual([key for key, _ in spoken], ['system:ui_build_unsupported', 'system:ui_access_denied'])

    def test_no_build_notice_without_memory_reading_provider(self):
        holder, spoken = _holder(FAKE_BUILD, provider=Mock())
        PollLoopMixin._announce_access_limits(holder, 'no_active_ui')
        self.assertEqual(spoken, [])

    def test_access_denied_still_spoken_on_partial_build(self):
        holder, spoken = _holder(FAKE_BUILD)
        PollLoopMixin._announce_access_limits(holder, 'ui_access_denied')
        self.assertEqual([key for key, _ in spoken], ['system:build_support', 'system:ui_access_denied'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
