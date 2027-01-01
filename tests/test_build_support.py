"""Per-feature game-build support registry and its spoken notice (Refs #10)."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.build_support_speech import build_support_notice
from elite_access.i18n import use_language
from elite_access.input_observation import InputEpochGate
from elite_access.product_provider import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.runtime.poll_loop import PollLoopMixin
from elite_access.ui import UIProvider
from native.hubs.scaleform.constants import BUILD_ID
from native.hubs.build_support import FEATURES, supported_features
from native.hubs.data_flow import KNOWN_ROUTE_POOLS_BY_BUILD
from native.hubs.data_flow.route_reader import ROUTE_SENTINEL_OFFSET_BY_BUILD
from native.hubs.ship_state.bridges.radar_models import RADAR_VISIBLE_OFFSET_BY_BUILD
from native.hubs.ship_state.bridges.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD
from native.hubs.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.core.status import KNOWN_STATUS_PROFILES_BY_BUILD

FAKE_BUILD = 'f' * 64
# A new build where only the live status reader (status profile and ship
# component pools) and the docking and collision vtables have been ported.
# Collision needs the status reader (or menus) so the cockpit monitor can tell
# that no menu is open.
PARTIAL_VTABLES = {FAKE_BUILD: {'DockingHudCtrl': 0x10, 'ShipDockingComponent': 0x20, 'CollisionWarning': 0x30}}
PARTIAL_STATUS = {FAKE_BUILD: KNOWN_STATUS_PROFILES_BY_BUILD[BUILD_ID]}
RADAR_VTABLES = {FAKE_BUILD: {'RadarRenderSystem': 0x40}}
RADAR_OFFSET = {FAKE_BUILD: RADAR_VISIBLE_OFFSET_BY_BUILD[BUILD_ID]}
SENSORS = {FAKE_BUILD: KNOWN_SENSOR_RECIPES_BY_BUILD[BUILD_ID]}
SHIP_POOLS = {FAKE_BUILD: KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[BUILD_ID]}


def _live_status():
    """Patch the two tables the live status reader needs for FAKE_BUILD."""
    stack = ExitStack()
    stack.enter_context(patch.dict(KNOWN_STATUS_PROFILES_BY_BUILD, PARTIAL_STATUS))
    stack.enter_context(patch.dict(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, SHIP_POOLS))
    return stack


def _partial():
    """Patch the tables for the partial build described above."""
    stack = _live_status()
    stack.enter_context(patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, PARTIAL_VTABLES))
    return stack


class SupportedFeaturesTests(unittest.TestCase):
    def test_current_menu_build_supports_every_feature(self):
        self.assertEqual(supported_features(BUILD_ID), frozenset(FEATURES))

    def test_unknown_or_missing_build_supports_nothing(self):
        for build_id in (None, '', FAKE_BUILD):
            with self.subTest(build_id=build_id):
                self.assertEqual(supported_features(build_id), frozenset())

    def test_feature_is_on_only_when_its_own_table_has_the_build(self):
        with _partial():
            self.assertEqual(
                supported_features(FAKE_BUILD), frozenset({'docking', 'collision', 'ship_readouts'})
            )

    def test_zero_or_bool_vtable_fails_closed(self):
        for value in (0, True):
            with self.subTest(value=value):
                broken = {FAKE_BUILD: {'CollisionWarning': value, 'RadarRenderSystem': value}}
                with patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, broken), _live_status():
                    self.assertEqual(supported_features(FAKE_BUILD), frozenset({'ship_readouts'}))

    def test_cockpit_monitors_need_menus_or_live_status(self):
        # Radar and collision poll only once the provider knows no menu is open
        # (src/elite_access/ui/monitor_polling.py), which needs menus or live status.
        vtables = {FAKE_BUILD: {**PARTIAL_VTABLES[FAKE_BUILD], **RADAR_VTABLES[FAKE_BUILD]}}
        with patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, vtables):
            self.assertEqual(supported_features(FAKE_BUILD), frozenset({'docking'}))

    def test_radar_and_contacts(self):
        with _live_status(), patch.dict(RADAR_VISIBLE_OFFSET_BY_BUILD, RADAR_OFFSET):
            with patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, RADAR_VTABLES):
                self.assertEqual(supported_features(FAKE_BUILD), frozenset({'radar', 'ship_readouts'}))
            with patch.dict(KNOWN_SENSOR_RECIPES_BY_BUILD, SENSORS):
                # Sensor recipes alone fail closed: contacts are read through the radar.
                self.assertEqual(supported_features(FAKE_BUILD), frozenset({'ship_readouts'}))
                with patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, RADAR_VTABLES):
                    self.assertEqual(
                        supported_features(FAKE_BUILD), frozenset({'radar', 'contacts', 'ship_readouts'})
                    )

    def test_radar_needs_the_visible_offset(self):
        # read_radar_snapshot (native/radar_bridge.py) also needs the verified
        # visibility offset, so the vtable alone fails closed for radar and contacts.
        with _live_status(), patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, RADAR_VTABLES), \
                patch.dict(KNOWN_SENSOR_RECIPES_BY_BUILD, SENSORS):
            self.assertEqual(supported_features(FAKE_BUILD), frozenset({'ship_readouts'}))

    def test_historical_builds_without_radar_offset_report_no_radar(self):
        for build_id, vtables in KNOWN_SINGLETON_VTABLES_BY_BUILD.items():
            if 'RadarRenderSystem' in vtables and build_id not in RADAR_VISIBLE_OFFSET_BY_BUILD:
                with self.subTest(build=build_id[:8]):
                    self.assertNotIn('radar', supported_features(build_id))
                    self.assertNotIn('contacts', supported_features(build_id))

    def test_status_profile_set_to_none_fails_closed(self):
        with patch.dict(KNOWN_STATUS_PROFILES_BY_BUILD, {FAKE_BUILD: None}), \
                patch.dict(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, SHIP_POOLS):
            self.assertEqual(supported_features(FAKE_BUILD), frozenset())

    def test_live_status_needs_status_profile_and_ship_pools(self):
        # native/ship_state/hub.py reads live status only for builds in both tables.
        for name, table, value in (('ship_pools', KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, SHIP_POOLS),
                                   ('status', KNOWN_STATUS_PROFILES_BY_BUILD, PARTIAL_STATUS)):
            with self.subTest(only=name), patch.dict(table, value), \
                    patch.dict(KNOWN_SINGLETON_VTABLES_BY_BUILD, PARTIAL_VTABLES):
                self.assertEqual(supported_features(FAKE_BUILD), frozenset({'docking'}))
        with _live_status():
            self.assertEqual(supported_features(FAKE_BUILD), frozenset({'ship_readouts'}))

    def test_live_data_follows_the_data_flow_gate(self):
        with patch('native.hubs.build_support.is_native_data_flow_build_supported', lambda b: b == FAKE_BUILD):
            self.assertEqual(supported_features(FAKE_BUILD), frozenset({'live_data'}))


class BuildSupportNoticeTests(unittest.TestCase):
    def test_fully_supported_build_says_nothing(self):
        for lang in ('en', 'ko'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertIsNone(build_support_notice(BUILD_ID))

    def test_partial_build_names_off_and_working_features(self):
        expected = {
            'en': 'This game build is not fully supported yet. '
                  'Not available: menus, radar, and nearby contact distances. '
                  'Still working: docking pad guidance, collision warnings, live ship readouts, '
                  'and Journal and status announcements.',
            'ko': '이 게임 빌드는 아직 완전히 지원되지 않습니다. '
                  '사용할 수 없음: 메뉴, 레이더, 주변 대상 거리. '
                  '계속 동작: 도킹 패드 안내, 충돌 경고, 실시간 함선 상태, 저널과 상태 안내.',
        }
        with _partial():
            for lang, text in expected.items():
                with self.subTest(lang=lang), use_language(lang):
                    self.assertEqual(build_support_notice(FAKE_BUILD), text)

    def test_english_list_with_one_or_two_missing_features(self):
        cases = (
            (('menus',), 'Not available: menus. '),
            (('menus', 'radar'), 'Not available: menus and radar. '),
        )
        for off, phrase in cases:
            supported = frozenset(f for f in FEATURES if f not in off)
            with self.subTest(off=off), use_language('en'), \
                    patch('elite_access.build_support_speech.supported_features', lambda _b, s=supported: s):
                self.assertIn(phrase, build_support_notice(FAKE_BUILD))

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

    def test_menu_line_kept_without_memory_reading_provider(self):
        holder, spoken = _holder(FAKE_BUILD, provider=Mock())
        PollLoopMixin._announce_access_limits(holder, 'ui_build_unsupported')
        self.assertEqual([key for key, _ in spoken], ['system:ui_build_unsupported'])

    def test_access_denied_still_spoken_on_partial_build(self):
        holder, spoken = _holder(FAKE_BUILD)
        PollLoopMixin._announce_access_limits(holder, 'ui_access_denied')
        self.assertEqual([key for key, _ in spoken], ['system:build_support', 'system:ui_access_denied'])


class MenuRetryCadenceTests(unittest.TestCase):
    """Without menu offsets, the identity check fails on every try before any
    memory read. The provider must not wait 5 s between tries, because the
    cockpit monitors and the DataFlowHub poll run at the top of the same loop."""

    def _attempts_in(self, build_id, seconds):
        attempts = 0

        class _MismatchReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                nonlocal attempts
                attempts += 1
                raise ValueError('scaleform_ui_handler_identity_mismatch')

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        ctx = replace(ProductContext(pid=4242, creation=1, executable='C:/Game/EliteDangerous64.exe',
                                     build_id=BUILD_ID, session_id='build-support', generation=1),
                      build_id=build_id)
        stop, owned = threading.Event(), object()
        gate = InputEpochGate(ctx, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        prov = UIProvider(Path('C:/synthetic'),
                          host_check=lambda c, _h: HostContextProof(c, 'tok', True, True),
                          _reader_factory=lambda _p: _MismatchReader())
        prov.bind_input_gate(gate)
        prov.start(ctx, owned_handle=owned, stop=stop)
        try:
            time.sleep(seconds)
            return attempts
        finally:
            stop.set()
            self.assertTrue(prov.stop().complete)

    def test_unported_menus_retry_at_cockpit_cadence(self):
        # Docking, collision and live status work, so the cockpit monitors need the loop.
        with _partial():
            self.assertGreaterEqual(self._attempts_in(FAKE_BUILD, 0.8), 2)

    def test_partial_data_flow_build_retries_at_cockpit_cadence(self):
        # Only the route table is ported: no cockpit feature, but DataFlowHub polls NavRoute.
        with patch.dict(KNOWN_ROUTE_POOLS_BY_BUILD, {FAKE_BUILD: KNOWN_ROUTE_POOLS_BY_BUILD[BUILD_ID]}), \
                patch.dict(ROUTE_SENTINEL_OFFSET_BY_BUILD, {FAKE_BUILD: ROUTE_SENTINEL_OFFSET_BY_BUILD[BUILD_ID]}):
            self.assertEqual(supported_features(FAKE_BUILD), frozenset())
            self.assertGreaterEqual(self._attempts_in(FAKE_BUILD, 0.8), 2)

    def test_fully_unsupported_build_keeps_five_second_backoff(self):
        # Nothing works on a brand-new build, so there is no monitor to keep running.
        self.assertEqual(self._attempts_in(FAKE_BUILD, 0.8), 1)

    def test_supported_build_mismatch_keeps_five_second_backoff(self):
        self.assertEqual(self._attempts_in(BUILD_ID, 0.8), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
