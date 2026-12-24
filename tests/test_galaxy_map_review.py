"""Offline tests for Galaxy Map integration with the shared 4-way ReviewCursorRouter."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from elite_access.dashboard import VK_DOWN, VK_LEFT, VK_OEM_2, VK_RIGHT, VK_SPACE, VK_UP
from elite_access.dashboard_input import DashboardKeyGate
from elite_access.galaxy_map_navigator import GalaxyMapNavigator
from elite_access.galaxy_map_review import (
    GalaxyMapCanvasReviewSurface,
    extract_map_panel_review_text,
    register_galaxy_map_review_surfaces,
)
from elite_access.i18n import use_language
from elite_access.review_cursor import ReviewAxes, ReviewCursorRouter, TextLineReviewSurface
from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin
from elite_access.runtime.hotkeys import HotkeysMixin
from native.data_flow.models import GalaxyMapCameraView, GalaxyMapSnapshot, GalaxyMapStarView
from native.scaleform.models import UIFocusSnapshot
from native.ui_root import MapPowerplayInfoView, MapUIRootView, ScaleformRootGate, UIRootSnapshot

ALT = {'live_modifiers': (True, False, False), 'alt_sides': (True, False)}


def _map_snap(
    zone: str,
    *,
    subzone: str | None = None,
    root: str = 'MapUIApp',
    texts: tuple[str, ...] = ('Summary',),
    description: str | None = None,
    is_editing: bool = False,
    popup_label: str | None = None,
) -> UIFocusSnapshot:
    meta: dict = {'zone': zone}
    if subzone is not None:
        meta['subzone'] = subzone
    return UIFocusSnapshot(
        screen_kind='map_ui',
        root_class=root,
        screen_label='Galaxy Map',
        section_name=None,
        section_label=None,
        popup_label=popup_label,
        control_name='map_selection' if zone == 'map_canvas' else None,
        control_class='MapUIApp',
        texts=texts,
        description=description,
        is_editing=is_editing,
        map_focus_meta=meta,
    )


def _galaxy_snapshot() -> GalaxyMapSnapshot:
    cam = GalaxyMapCameraView(
        pivot_pos=(0.0, 0.0, 0.0),
        eye_pos=(0.0, 20.0, -50.0),
        zoom=50.0,
        yaw_deg=0.0,
        pitch_deg=0.0,
        forward_xz=(0.0, 0.0, 1.0),
        right_vec=(1.0, 0.0, 0.0),
        up_vec=(0.0, 1.0, 0.0),
        forward_vec=(0.0, 0.0, 1.0),
        camera_sector='Inner Orion Spur',
    )
    stars = (
        GalaxyMapStarView(system_address=101, star_system='Alpha Star', star_class='G', star_pos=(0.0, 0.0, 10.0), name_source='catalog'),
        GalaxyMapStarView(system_address=102, star_system='Beta Star', star_class='K', star_pos=(10.0, 0.0, 20.0), name_source='region'),
    )
    return GalaxyMapSnapshot(
        build_id='test',
        camera=cam,
        stars=stars,
        active_render_count=2,
    )


class _FakeProvider:
    def __init__(
        self,
        snap: UIFocusSnapshot | None,
        *,
        on_canvas: bool = True,
        text_input: bool = False,
        ui_root: UIRootSnapshot | None = None,
        current_ui_root: UIRootSnapshot | None = None,
    ) -> None:
        self._snap = snap
        self._on_canvas = on_canvas
        self._text_input = text_input
        self._ui_root = ui_root
        self._current_ui_root = current_ui_root

    def current_review_snapshot(self) -> UIFocusSnapshot | None:
        return self._snap

    def current_ui_root_snapshot(self) -> UIRootSnapshot | None:
        return self._current_ui_root

    def latest_ui_root_snapshot(self, *, max_age_s: float = 5.0, full_only: bool = False) -> UIRootSnapshot | None:
        return self._ui_root

    def current_details_text(self) -> str | None:
        if (
            self._snap is not None
            and self._snap.root_class == 'CockpitExternalPanelApp'
            and self._snap.popup_label == 'Details'
        ):
            return self._snap.description
        return None

    def on_map_canvas(self) -> bool:
        return self._on_canvas

    def in_text_input(self) -> bool:
        return self._text_input


class _FakeWorker(GalaxyMapRuntimeMixin, HotkeysMixin):
    def __init__(self, provider: _FakeProvider, nav: GalaxyMapNavigator | None, gui_focus: int | None = 6) -> None:
        self.provider = provider
        self.galaxy_map_navigator = nav
        self.gui_focus = gui_focus
        self.dashboard_gate = DashboardKeyGate()
        self.engine = SimpleNamespace(
            make_message=lambda text, prio, key, scope: SimpleNamespace(text=text, key=key, scope=scope),
        )
        self.state: dict = {}
        self.delivered: list = []
        self.recorded: list = []

    def _read_valid_state(self, key: str):
        if key == 'navigation.gui_focus':
            return self.gui_focus
        if key == 'location.star_pos':
            return (0.0, 0.0, 0.0)
        if key == 'location.system':
            return 'Sol'
        return None

    def _hotkey_out_of_game_blocked(self) -> bool:
        return False

    def _cancel_galaxy_map_snap(self, *, silent: bool = False) -> bool:
        return False

    def deliver(self, msgs) -> None:
        self.delivered.extend(msgs)

    def record(self, src, kind, payload) -> None:
        self.recorded.append((src, kind, payload))


class GalaxyMapReviewTests(unittest.TestCase):
    def test_canvas_surface_active_only_on_map_canvas_and_routes_both_axes(self) -> None:
        nav = GalaxyMapNavigator()
        nav.set_map_active(True)
        nav.set_anchor(star_pos=(0.0, 0.0, 0.0), star_system='Sol')
        nav.consume_snapshot(_galaxy_snapshot())

        provider = _FakeProvider(_map_snap('map_canvas', texts=('Inner Orion Spur',)))
        worker = _FakeWorker(provider, nav, gui_focus=6)
        worker.dashboard_gate.configure(galaxy_map_active=True, galaxy_map_select_active=True, text_input_blocked=True)
        worker._ensure_galaxy_map_review_registered()
        worker._sync_review_cursor()

        st = worker.dashboard_gate.status()
        self.assertTrue(st['review_v_active'])
        self.assertTrue(st['review_h_active'])
        self.assertTrue(worker.dashboard_gate._review_h_repeat)
        self.assertFalse(worker.dashboard_gate._review_v_repeat)

        with use_language('en'):
            # Horizontal move steps to Beta Star, arms Space snap, and resets vertical reader to Beta Star.
            worker._handle_hud_hotkey('review_right')
            self.assertIn('Beta Star', worker.delivered[-1].text)
            self.assertTrue(worker.dashboard_gate._map_select_armed)

            # Vertical moves step through Beta Star's detail lines without disarming Space.
            worker._handle_hud_hotkey('review_down')
            self.assertIn('Beta Star', worker.delivered[-1].text)
            self.assertIn('Class K scoopable', worker.delivered[-1].text)
            self.assertTrue(worker.dashboard_gate._map_select_armed)
            worker._handle_hud_hotkey('review_down')
            self.assertIn('Sol', worker.delivered[-1].text)

        # Leaving map_canvas (e.g. top_search or left_menu or editing or GuiFocus != 6) disables canvas surface.
        for bad_snap, bad_gf in (
            (_map_snap('top_search', is_editing=True), 6),
            (_map_snap('left_menu'), 6),
            (_map_snap('map_canvas'), 0),
        ):
            provider._snap = bad_snap
            worker.gui_focus = bad_gf
            worker._sync_review_cursor()
            st = worker.dashboard_gate.status()
            self.assertFalse(st['review_v_active'])
            self.assertFalse(st['review_h_active'])

    def test_map_panel_text_surface_active_on_right_panel_and_popup_only(self) -> None:
        provider = _FakeProvider(_map_snap('right_panel', texts=('System: Sol', 'Economy: High Tech'), description='Allegiance: Federation'))
        worker = _FakeWorker(provider, None, gui_focus=6)
        worker._ensure_galaxy_map_review_registered()
        worker._sync_review_cursor()

        st = worker.dashboard_gate.status()
        self.assertTrue(st['review_v_active'])
        self.assertFalse(st['review_h_active'])
        self.assertEqual(worker._ensure_review_router().active_surface_name, 'map_panel_text')
        worker._handle_hud_hotkey('review_down')
        self.assertEqual(worker.delivered[-1].text, 'System: Sol')

        provider._snap = _map_snap('popup', texts=('Bookmark added',), description='Saved to favourites.')
        self.assertIn('Bookmark added', extract_map_panel_review_text(worker) or '')

        for other in (
            _map_snap('left_menu', texts=('Bookmarks',)),
            _map_snap('top_search', texts=('Search',)),
            _map_snap('popup', texts=('Rename',), is_editing=True),
        ):
            provider._snap = other
            self.assertIsNone(extract_map_panel_review_text(worker))

    def test_gate_allows_review_arrows_on_galaxy_map_without_unblocking_text_input_or_dashboard(self) -> None:
        now = [20.0]
        gate = DashboardKeyGate(_clock=lambda: now[0], review_repeat_interval_s=0.16)
        gate.configure(
            in_game_blocked=False,
            text_input_blocked=True,
            galaxy_map_active=True,
            galaxy_map_select_active=True,
            review_v_active=True,
            review_h_active=True,
            review_v_repeat=False,
            review_h_repeat=True,
        )

        # '/' dashboard and cockpit Left Alt + S remain blocked on Galaxy Map.
        self.assertFalse(gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(ord('V'), True, **ALT))

        # Left Alt + Right steps stars, repeats at 160 ms, and arms Space snap.
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_right')
        self.assertTrue(gate._map_select_armed)
        now[0] += 0.10
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertTrue(gate.commands.empty())
        now[0] += 0.08
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_right')
        self.assertTrue(gate.handle_key(VK_RIGHT, False, **ALT))

        # Left Alt + Down reads detail lines WITHOUT disarming Space snap.
        self.assertTrue(gate.handle_key(VK_DOWN, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_down')
        self.assertTrue(gate._map_select_armed)
        self.assertTrue(gate.handle_key(VK_DOWN, False, **ALT))

        # Plain arrow key still disarms Space snap at 0 ms.
        self.assertFalse(gate.handle_key(VK_UP, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate._map_select_armed)

        # Re-arm via Left Alt + Left, then Space fires map_select.
        self.assertTrue(gate.handle_key(VK_LEFT, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_left')
        self.assertTrue(gate.handle_key(VK_LEFT, False, **ALT))
        self.assertTrue(gate.handle_key(VK_SPACE, True, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_select')

        # Entering searchField (galaxy_map_active=False while text_input_blocked=True) blocks review keys & repeats.
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_right')
        gate.configure(galaxy_map_active=False)
        now[0] += 0.50
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(VK_RIGHT, False, **ALT))
        self.assertFalse(gate.handle_key(VK_LEFT, True, **ALT))

    def test_router_priority_and_pause_resets_cursor(self) -> None:
        from elite_access.review_cursor import build_default_review_router

        nav = GalaxyMapNavigator()
        nav.set_map_active(True)
        nav.consume_snapshot(_galaxy_snapshot())
        provider = _FakeProvider(_map_snap('map_canvas'))
        worker = _FakeWorker(provider, nav, gui_focus=6)
        router = build_default_review_router(lambda: provider)
        register_galaxy_map_review_surfaces(router)
        worker._review_router = router

        self.assertEqual(router.sync(worker), ReviewAxes(vertical=True, horizontal=True, vertical_repeat=False, horizontal_repeat=True))
        self.assertEqual(router.active_surface_name, 'galaxy_map_3d')

        provider._snap = _map_snap('right_panel', texts=('Panel line 1', 'Panel line 2'))
        self.assertEqual(router.sync(worker), ReviewAxes(vertical=True, horizontal=False))
        self.assertEqual(router.active_surface_name, 'map_panel_text')

        # External Panel Details popup retains highest priority AND disables galaxy_map_3d even if gui_focus lags at 6.
        provider._snap = UIFocusSnapshot(
            screen_kind='cockpit_panel',
            root_class='CockpitExternalPanelApp',
            screen_label='External Panel',
            section_name=None,
            section_label=None,
            popup_label='Details',
            control_name=None,
            control_class='components::IconOnlyButton',
            texts=('Lock destination',),
            description='Has Rings: Yes.',
        )
        self.assertEqual(router.sync(worker), ReviewAxes(vertical=True, horizontal=False))
        self.assertEqual(router.active_surface_name, 'details_popup')

        # Non-MapUIApp snapshot without Details popup also deactivates galaxy_map_3d safely.
        provider._snap = UIFocusSnapshot(
            screen_kind='cockpit_panel',
            root_class='CockpitExternalPanelApp',
            screen_label='External Panel',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name=None,
            control_class='components::IconOnlyButton',
            texts=('Navigation',),
            description=None,
        )
        self.assertEqual(router.sync(worker), ReviewAxes())
        self.assertIsNone(router.active_surface_name)

        # Reset clears active surface and key gate flags cleanly.
        provider._snap = _map_snap('map_canvas')
        worker._sync_review_cursor()
        self.assertTrue(worker.dashboard_gate.status()['review_h_active'])
        worker._reset_review_cursor()
        self.assertIsNone(router.active_surface_name)
        self.assertFalse(worker.dashboard_gate.status()['review_v_active'])
        self.assertFalse(worker.dashboard_gate.status()['review_h_active'])

    def test_right_subpanel_review_cursor_appends_ui_root_details_with_guards(self) -> None:
        map_ui = MapUIRootView(
            selected_system_name='Ross 780',
            distance_label='Distance: 11.74Ly',
            political_details=('Allegiance: Federation', 'Population: 113020', 'Security Level: High Security'),
            astronomical_details=('Star type: M4 V',),
            powerplay_details=('Jerome Archer', 'Fortified'),
        )
        ui_root = UIRootSnapshot(
            status=None,
            active_contexts=('GalaxyMap',),
            game_state={},
            gate=ScaleformRootGate(),
            map_ui=map_ui,
        )
        provider = _FakeProvider(
            _map_snap(
                'right_panel',
                subzone='right_subpanel',
                texts=('System Information', 'Ross 780', 'Distance: 11.74Ly', 'Astronomical Information'),
            ),
            ui_root=ui_root,
        )
        worker = _FakeWorker(provider, None, gui_focus=6)
        worker._ensure_galaxy_map_review_registered()
        worker._sync_review_cursor()

        # Walk through every line via Left Alt + Down; verify order, dedup, and zero raw '&' or sortField leaks.
        spoken_lines: list[str] = []
        for _ in range(12):
            worker._handle_hud_hotkey('review_down')
            txt = worker.delivered[-1].text
            if spoken_lines and txt == spoken_lines[-1]:
                break
            spoken_lines.append(txt)
        self.assertEqual(spoken_lines[:4], [
            'System Information',
            'Ross 780',
            'Distance: 11.74Ly',
            'Astronomical Information',
        ])
        self.assertIn('Star type: M4 V', spoken_lines)
        self.assertIn('Allegiance: Federation', spoken_lines)
        self.assertIn('Population: 113020', spoken_lines)
        self.assertIn('Security Level: High Security', spoken_lines)
        self.assertEqual(spoken_lines.count('Ross 780'), 1)
        self.assertEqual(spoken_lines.count('Distance: 11.74Ly'), 1)
        self.assertFalse(any('&' in line for line in spoken_lines))

        # Guard 1: 'System data unavailable' does not mix DataStore details.
        provider._snap = _map_snap('right_panel', subzone='right_subpanel', texts=('System data unavailable', 'Ross 780'))
        self.assertEqual(extract_map_panel_review_text(worker), 'System data unavailable\nRoss 780')

        # Guard 2: Mismatched selected_system_name ('Sol' vs 'Ross 780') does not leak.
        provider._ui_root = UIRootSnapshot(
            status=None,
            active_contexts=('GalaxyMap',),
            game_state={},
            gate=ScaleformRootGate(),
            map_ui=MapUIRootView(
                selected_system_name='Sol',
                political_details=('Population: 6632000000',),
            ),
        )
        provider._snap = _map_snap('right_panel', subzone='right_subpanel', texts=('System Information', 'Ross 780'))
        self.assertEqual(extract_map_panel_review_text(worker), 'System Information\nRoss 780')

        # Guard 3: right_level0 action button does not dump full system details.
        provider._ui_root = ui_root
        provider._snap = _map_snap('right_panel', subzone='right_level0', texts=('Set Target',))
        self.assertEqual(extract_map_panel_review_text(worker), 'Set Target')

        # Guard 4: Powerplay Information subpanel attaches only powerplay_details.
        provider._snap = _map_snap('right_panel', subzone='right_subpanel', texts=('Powerplay Information', 'Ross 780'))
        pp_text = extract_map_panel_review_text(worker) or ''
        self.assertIn('Jerome Archer', pp_text)
        self.assertIn('Fortified', pp_text)
        self.assertNotIn('Population: 113020', pp_text)
        self.assertNotIn('Star type: M4 V', pp_text)

        # Guard 5: Powerplay Information for a different system fails closed in both KO and EN.
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                provider._snap = _map_snap('right_panel', subzone='right_subpanel', texts=('Powerplay Information', 'Sol'))
                pp_mismatch = extract_map_panel_review_text(worker) or ''
                self.assertNotIn('Jerome Archer', pp_mismatch)
                self.assertNotIn('Fortified', pp_mismatch)

                # Unrelated right subpanel with matching system name must not leak System Info.
                provider._snap = _map_snap('right_panel', subzone='right_subpanel', texts=('Stored Ships', 'Ross 780'))
                stored_txt = extract_map_panel_review_text(worker) or ''
                self.assertNotIn('Population: 113020', stored_txt)
                self.assertNotIn('Star type: M4 V', stored_txt)

                # Substring collision (Sol vs Solaris) must fail closed for both System and Powerplay.
                sol_root = UIRootSnapshot(
                    status=None, active_contexts=('GalaxyMap',), game_state={}, gate=ScaleformRootGate(),
                    map_ui=MapUIRootView(
                        selected_system_name='Sol',
                        astronomical_details=('Star type: G2 V',),
                        powerplay_details=('Power: Test Power',),
                    ),
                )
                provider._ui_root = sol_root
                for heading in ('System Information', 'Powerplay Information'):
                    provider._snap = _map_snap('right_panel', subzone='right_subpanel', texts=(heading, 'Solaris'))
                    col_txt = extract_map_panel_review_text(worker) or ''
                    self.assertNotIn('Star type: G2 V', col_txt)
                    self.assertNotIn('Power: Test Power', col_txt)
                provider._ui_root = ui_root

    def test_labeled_powerplay_info_and_current_ui_root_persistence_ko_and_en(self) -> None:
        pp_info = MapPowerplayInfoView(
            power_name='Nakato Kaine',
            state_name='Stronghold',
            state_description='Stronghold systems maintain nearby Exploited systems.',
            control_points=703,
            opposing_control_points=24000,
            fortification_value=124,
            undermining_value=0,
            territory_defence='Very High',
            frontline_defence='Standard',
        )
        map_ui = MapUIRootView(
            selected_system_name='Kitchang Mu',
            distance_label='166.36Ly',
            astronomical_details=('Star type: M3 Va', 'Distance: 166.36Ly'),
            political_details=('Allegiance: Empire', 'Population: 9.9 million', 'State: Boom'),
            powerplay_info=pp_info,
        )
        pinned_root = UIRootSnapshot(
            status=None,
            active_contexts=('GalaxyMap',),
            game_state={},
            gate=ScaleformRootGate(),
            map_ui=map_ui,
        )
        # latest_ui_root_snapshot returns None (simulating >30s elapsed while reading),
        # while current_ui_root_snapshot keeps the mounted screen data alive.
        provider = _FakeProvider(
            _map_snap(
                'right_panel',
                subzone='right_subpanel',
                texts=('System Information', 'Kitchang Mu', 'Distance: 166.36Ly', 'Astronomical Information'),
            ),
            ui_root=None,
            current_ui_root=pinned_root,
        )
        worker = _FakeWorker(provider, None, gui_focus=6)

        for lang, brief_pp, ctrl_lbl, opp_lbl, td_lbl in (
            ('ko', '파워플레이: Nakato Kaine, Stronghold', '통제 점수: 703', '경쟁 통제 점수: 24,000', '영역 방어: Very High'),
            ('en', 'Powerplay: Nakato Kaine, Stronghold', 'Control Points: 703', 'Opposing Control Points: 24,000', 'Territory Defence: Very High'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                provider._snap = _map_snap(
                    'right_panel',
                    subzone='right_subpanel',
                    texts=('System Information', 'Kitchang Mu', 'Distance: 166.36Ly', 'Astronomical Information'),
                )
                sys_lines = (extract_map_panel_review_text(worker) or '').splitlines()
                self.assertIn('Star type: M3 Va', sys_lines)
                self.assertIn('State: Boom', sys_lines)
                self.assertIn(brief_pp, sys_lines)
                self.assertNotIn('166.36Ly', sys_lines)
                self.assertEqual(sum(1 for ln in sys_lines if '166.36Ly' in ln), 1)
                for bare in ('24000', '703', '0.8406', '3', '0', 'Very High', 'Standard'):
                    self.assertNotIn(bare, sys_lines)

                provider._snap = _map_snap(
                    'right_panel',
                    subzone='right_subpanel',
                    texts=('Powerplay Information', 'Kitchang Mu'),
                )
                pp_lines = (extract_map_panel_review_text(worker) or '').splitlines()
                self.assertIn(ctrl_lbl, pp_lines)
                self.assertIn(opp_lbl, pp_lines)
                self.assertIn(td_lbl, pp_lines)
                self.assertNotIn('Population: 9.9 million', pp_lines)

    def test_map_panel_review_cursor_survives_left_alt_clear_live_past_30s_ko_and_en(self) -> None:
        import threading
        import time
        from pathlib import Path

        from elite_access.menu_acquisition import HostContextProof
        from elite_access.product_provider import ProductContext
        from elite_access.ui import UIProvider

        ctx = ProductContext('a' * 64, 'galmap-review-test', 1, 100, 123456, 'C:/synthetic/Game.exe')
        snap = _map_snap(
            'right_panel',
            subzone='right_subpanel',
            texts=('System Information', 'Kitchang Mu'),
        )
        map_ui = MapUIRootView(
            selected_system_name='Kitchang Mu',
            distance_label='166.36Ly',
            astronomical_details=('Star type: M3 Va',),
            political_details=('Allegiance: Empire', 'State: Boom'),
        )
        root_snap = UIRootSnapshot(
            status=None, active_contexts=('GalaxyMap',), game_state={}, gate=ScaleformRootGate(), map_ui=map_ui,
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda c, _h: HostContextProof(c, 'tok', True, True),
                    _reader_factory=lambda _proj: None,
                )
                prov._context = ctx
                prov._host_stop = threading.Event()
                prov._gui_focus = 6
                prov._last_ui_root_snapshot = root_snap
                prov._last_ui_root_class = 'MapUIApp'
                prov._last_ui_root_ns = time.monotonic_ns()
                self.assertTrue(prov._publish(snap, time.monotonic_ns(), None))
                m0 = prov._pending
                self.assertIsNotNone(m0)
                prov.message_started(m0)
                prov.message_finished(m0, {'outcome': 'completed'}, True)

                worker = _FakeWorker(prov, None, gui_focus=6)
                router = ReviewCursorRouter()
                register_galaxy_map_review_surfaces(router)

                res1 = router.move('vertical', 1, context=worker)
                res2 = router.move('vertical', 1, context=worker)
                self.assertIsNotNone(res1)
                self.assertIsNotNone(res2)
                self.assertNotEqual(res1.text, res2.text)

                # Age UIRootSnapshot past 30s and simulate Left Alt clearing live state.
                prov._last_ui_root_ns = time.monotonic_ns() - int(35.0 * 1_000_000_000)
                prov._clear_live_locked(keep_history=True)
                res3 = router.move('vertical', 1, context=worker)
                self.assertIsNotNone(res3)
                expected_dist = '거리: 166.36Ly' if lang == 'ko' else 'Distance: 166.36Ly'
                self.assertEqual(res3.text, expected_dist)
                res4 = router.move('vertical', 1, context=worker)
                self.assertIsNotNone(res4)
                self.assertIn('Star type: M3 Va', res4.text)
                self.assertNotEqual(res3.text, res1.text)

    def test_first_alt_arrow_step_arms_space_snap_before_sync_catches_up(self) -> None:
        from unittest.mock import patch

        gate = DashboardKeyGate()
        gate.configure(in_game_blocked=False, galaxy_map_active=True, galaxy_map_select_active=False)
        snap = _galaxy_snapshot()

        class _StepHarness(GalaxyMapRuntimeMixin):
            def __init__(self) -> None:
                self.galaxy_map_navigator = GalaxyMapNavigator()
                self.galaxy_map_navigator.set_map_active(True)
                self.galaxy_map_navigator.set_anchor(star_pos=(0.0, 0.0, 0.0), star_system='Sol')
                self.dashboard_gate = gate
                self.state: dict = {}
                self.provider = SimpleNamespace(
                    on_map_canvas=lambda: True,
                    request_galaxy_map_snapshot=lambda timeout=1.2: snap,
                    latest_galaxy_map_snapshot=lambda max_age_s=60.0: snap,
                )

            def _hotkey_out_of_game_blocked(self) -> bool:
                return False

            def _refresh_owner_after_blocking_call(self) -> bool:
                return True

            def _read_valid_state(self, _sid: str):
                return None

        h = _StepHarness()
        with patch('elite_access.runtime.galaxy_map_mixin.UIProvider', SimpleNamespace):
            spoken = h._step_galaxy_map_review(1)
        self.assertTrue(spoken)
        self.assertIsNotNone(h.galaxy_map_navigator.current_star())
        self.assertTrue(gate.handle_key(VK_SPACE, True, live_modifiers=(False, False, False)))
        gate.handle_key(VK_SPACE, False)
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_select')

        # Companion check: first J/K hotkey load on map_canvas also arms Space immediately.
        gate2 = DashboardKeyGate()
        gate2.configure(in_game_blocked=False, galaxy_map_active=True, galaxy_map_select_active=False)

        class _JKHarness(_StepHarness):
            def __init__(self) -> None:
                super().__init__()
                self.dashboard_gate = gate2
                self.delivered: list = []
                self.recorded: list = []
                self.engine = SimpleNamespace(make_message=lambda txt, prio, key, scope=None: SimpleNamespace(text=txt, key=key))

            def deliver(self, msgs) -> None:
                self.delivered.extend(msgs)

            def record(self, src, kind, payload) -> None:
                self.recorded.append((src, kind, payload))

        h2 = _JKHarness()
        with patch('elite_access.runtime.galaxy_map_mixin.UIProvider', SimpleNamespace):
            h2._handle_galaxy_map_hotkey('map_next')
        self.assertIsNotNone(h2.galaxy_map_navigator.current_star())
        self.assertTrue(gate2.handle_key(VK_SPACE, True, live_modifiers=(False, False, False)))
        gate2.handle_key(VK_SPACE, False)
        self.assertEqual(gate2.commands.get_nowait(), 'hud:map_select')


if __name__ == '__main__':
    unittest.main()
