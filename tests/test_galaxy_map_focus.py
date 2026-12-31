"""Offline tests for GalaxyMapFocusController, DashboardKeyGate map guard, and zone cues."""
from __future__ import annotations

import os
import threading
import unittest

from elite_access.dashboard_input import (
    DashboardKeyGate, VK_BACK, VK_DOWN, VK_LEFT, VK_RETURN, VK_RIGHT, VK_SPACE, VK_TAB, VK_UP,
)
from elite_access.galaxy_map_focus import (
    GalaxyMapFocusController,
    MapZoneSwitchResult,
    compute_next_map_zone,
    extract_boundary_from_snapshot,
    format_map_edge_cue,
    format_zone_switch_result,
    resolve_map_ui_nav_bindings,
    should_reenter_map_subpanel_on_down,
)
from native.hubs.scaleform.models import UIFocusSnapshot


def _snap(zone: str, subzone: str | None = None, **meta_extra) -> UIFocusSnapshot:
    meta = {
        'zone': zone,
        'subzone': subzone,
        'top_search_visible': True,
        'right_panel_visible': False,
        'search_has_results': False,
        'group_index': 0,
        'group_count': 2,
        'is_top_group': True,
        'is_bottom_group': False,
        'item_index': 0,
        'item_count': 3,
        'at_top': True,
        'at_bottom': False,
        'is_horizontal_control': False,
        'expanded': False,
    }
    meta.update(meta_extra)
    return UIFocusSnapshot(
        screen_kind='map_ui',
        root_class='MapUIApp',
        screen_label='Galaxy Map',
        section_name='leftHandPanel',
        section_label='Left panel',
        popup_label=None,
        control_name='map_selection' if zone == 'map_canvas' else None,
        control_class='MapUIApp',
        texts=('x',),
        map_focus_meta=meta,
    )


class GalaxyMapFocusTest(unittest.TestCase):
    def test_prefers_non_camera_arrow_bindings(self) -> None:
        bindings = {
            'actions': {
                'CamTranslateForward': [{'key': 'Key_W', 'modifiers': []}],
                'CamTranslateBackward': [{'key': 'Key_S', 'modifiers': []}],
                'CamTranslateLeft': [{'key': 'Key_A', 'modifiers': []}],
                'CamTranslateRight': [{'key': 'Key_D', 'modifiers': []}],
                'UI_Up': [{'key': 'Key_W', 'modifiers': []}, {'key': 'Key_UpArrow', 'modifiers': []}],
                'UI_Down': [{'key': 'Key_S', 'modifiers': []}, {'key': 'Key_DownArrow', 'modifiers': []}],
                'UI_Left': [{'key': 'Key_A', 'modifiers': []}, {'key': 'Key_LeftArrow', 'modifiers': []}],
                'UI_Right': [{'key': 'Key_D', 'modifiers': []}, {'key': 'Key_RightArrow', 'modifiers': []}],
                'UI_Back': [{'key': 'Key_Backspace', 'modifiers': []}],
            }
        }
        res = resolve_map_ui_nav_bindings(bindings)
        self.assertEqual(res['send']['UI_Up'], ('Key_UpArrow', ()))
        self.assertEqual(res['send']['UI_Down'], ('Key_DownArrow', ()))
        self.assertEqual(res['send']['UI_Left'], ('Key_LeftArrow', ()))
        self.assertEqual(res['send']['UI_Right'], ('Key_RightArrow', ()))
        self.assertEqual(res['send']['UI_Back'], ('Key_Backspace', ()))
        # Guard still clamps both W/S/A/D and Arrow keys when on UI panels.
        self.assertEqual(res['up_vks'], frozenset({ord('W'), VK_UP}))
        self.assertEqual(res['down_vks'], frozenset({ord('S'), VK_DOWN}))

    def test_sighted_order_cycle_and_edge_cues_ko_en(self) -> None:
        self.assertEqual(compute_next_map_zone('top_search', right_panel_visible=True), 'left_menu')
        self.assertEqual(compute_next_map_zone('left_menu', right_panel_visible=True), 'right_panel')
        self.assertEqual(compute_next_map_zone('left_back', right_panel_visible=False), 'map_canvas')
        self.assertEqual(compute_next_map_zone('right_panel', right_panel_visible=True), 'map_canvas')
        self.assertEqual(compute_next_map_zone('map_canvas', right_panel_visible=True), 'top_search')
        self.assertEqual(compute_next_map_zone('top_search', reverse=True, right_panel_visible=False), 'map_canvas')
        is_ko = os.environ.get('ELITE_ACCESS_LANG', 'ko').lower().startswith('ko')
        self.assertIn('목록 처음' if is_ko else 'Top of list', format_map_edge_cue('up', {'zone': 'left_menu'}))
        self.assertIn('검색 결과 없음' if is_ko else 'No search results', format_map_edge_cue('down', {'zone': 'top_search', 'subzone': 'search_field', 'search_has_results': False}))
        self.assertIn('오른쪽 패널 없음' if is_ko else 'No right panel', format_map_edge_cue('right', {'zone': 'left_menu'}))

    def test_dashboard_gate_edge_clamp_tab_and_disarm(self) -> None:
        now = [100.0]
        gate = DashboardKeyGate(_clock=lambda: now[0])
        gate.configure_map_focus_guard(
            active=True,
            tab_enabled=True,
            block_up=True,
            block_down=True,
            block_right=True,
            up_vks={VK_UP, ord('W')},
            down_vks={VK_DOWN, ord('S')},
            left_vks={VK_LEFT, ord('A')},
            right_vks={VK_RIGHT, ord('D')},
            back_vks={0x08},
            ttl_s=1.2,
        )
        # Blocked Up and Down are swallowed and emit cues.
        self.assertTrue(gate.handle_key(VK_UP, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_UP, False))
        self.assertEqual(gate.commands.get_nowait(), 'map_edge_up')
        self.assertTrue(gate.handle_key(ord('S'), True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(ord('S'), False))
        self.assertEqual(gate.commands.get_nowait(), 'map_edge_down')

        # Alt+Tab and Ctrl+Tab always pass through untouched.
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(True, False, False)))
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, True, False)))

        # Tab / Shift+Tab enqueue zone switches and disarm edges.
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False))
        self.assertEqual(gate.commands.get_nowait(), 'map_zone_next')
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, True)))
        self.assertTrue(gate.handle_key(VK_TAB, False))
        self.assertEqual(gate.commands.get_nowait(), 'map_zone_prev')
        self.assertFalse(gate.handle_key(VK_UP, True, live_modifiers=(False, False, False)))

        # 0ms disarm on Space/Enter/Left/Back.
        gate.configure_map_focus_guard(active=True, tab_enabled=True, block_up=True, block_down=True, block_right=True, ttl_s=1.2)
        self.assertFalse(gate.handle_key(VK_SPACE, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_RIGHT, True, live_modifiers=(False, False, False)))
        gate.configure_map_focus_guard(active=True, tab_enabled=True, block_up=True, block_down=True, block_right=True, ttl_s=1.2)
        self.assertFalse(gate.handle_key(VK_RETURN, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_DOWN, True, live_modifiers=(False, False, False)))

        # TTL staleness fails open.
        gate.configure_map_focus_guard(active=True, tab_enabled=True, block_up=True, block_down=False, block_right=False, ttl_s=1.0)
        now[0] += 1.5
        self.assertFalse(gate.handle_key(VK_UP, True, live_modifiers=(False, False, False)))

        # In-flight boost_guard is untouched when map tab guard is disabled.
        gate.configure_map_focus_guard(active=False, tab_enabled=False)
        gate.configure_boost_guard(enabled=True, active=True, reason='landing_gear', boost_vk=VK_TAB)
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')

    def test_controller_never_sends_back_from_canvas_top_search_or_left_back(self) -> None:
        # 1. From map_canvas -> top_search sends UI_Up (Key_UpArrow), never Backspace.
        sent: list[str] = []
        state = {'snap': _snap('map_canvas'), 'ts': 1}
        done = threading.Event()
        results = []

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            if key == 'Key_UpArrow':
                state['snap'] = _snap('top_search', 'search_field')
                state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_UpArrow'])
        self.assertEqual(results[0].status, 'arrived')
        self.assertEqual(results[0].target_zone, 'top_search')

        # 2. From top_search -> left_menu sends UI_Down (never Backspace), then climbs left_back -> left_level0 top.
        sent.clear(); results.clear(); done.clear()
        state['snap'] = _snap('top_search', 'search_field')
        state['ts'] = 10

        def sender2(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            cur = state['snap'].map_focus_meta['zone']
            if key == 'Key_DownArrow' and cur == 'top_search':
                state['snap'] = _snap('left_back')
            elif key == 'Key_UpArrow' and cur == 'left_back':
                state['snap'] = _snap('left_menu', 'left_level0', is_top_group=False, at_top=False)
            elif key == 'Key_UpArrow' and cur == 'left_menu':
                state['snap'] = _snap('left_menu', 'left_level0', is_top_group=True, at_top=True)
            state['ts'] += 1
            return True

        ctrl2 = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            key_sender=sender2,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl2.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl2.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertNotIn('Key_Backspace', sent)
        self.assertEqual(sent, ['Key_DownArrow', 'Key_UpArrow', 'Key_UpArrow'])
        self.assertEqual(results[0].status, 'arrived')

        # 3. From left_back -> map_canvas climbs onto left_level0 FIRST, then sends 1 verified UI_Back (no UI_Right).
        sent.clear(); results.clear(); done.clear()
        state['snap'] = _snap('left_back')
        state['ts'] = 20

        def sender3(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            if key == 'Key_UpArrow':
                state['snap'] = _snap('left_menu', 'left_level0')
            elif key == 'Key_Backspace':
                state['snap'] = _snap('map_canvas')
            state['ts'] += 1
            return True

        ctrl3 = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            key_sender=sender3,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl3.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl3.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_UpArrow', 'Key_Backspace'])
        self.assertEqual(results[0].status, 'arrived')

    def test_controller_cancels_on_human_input(self) -> None:
        human_ns = [100]
        done = threading.Event()
        results = []

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (_snap('map_canvas'), 1),
            key_sender=lambda *_a: False,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            human_input_probe=lambda: (False, human_ns[0]),
            sleep_fn=lambda _s: None,
        )
        human_ns[0] = 200  # advance human input immediately after start
        ctrl._run_switch(ctrl._gen, 'map_canvas', 'top_search', _snap('map_canvas').map_focus_meta, {'UI_Up': ('Key_UpArrow', ())}, 100)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, 'cancelled')
        self.assertTrue(results[0].silent)

    def test_stale_snapshot_never_sends_double_back_from_level0(self) -> None:
        sent: list[str] = []
        done = threading.Event()
        results = []
        snap = _snap('left_menu', 'left_level0', expanded=False, right_panel_visible=False)

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (snap, 100),
            focus_refresher=lambda: (snap, 100),  # stale timestamp & unchanged focus
            key_sender=lambda key, _m, _s: (sent.append(key), True)[1],
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        ctrl.SETTLE_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(1, snapshot=snap))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_Backspace'])
        self.assertEqual(results[0].status, 'failed')

    def test_level0_exits_to_canvas_with_single_back_and_to_top_search_with_up(self) -> None:
        # 1. left_level0 (RHS hidden, collapsed) -> map_canvas sends exactly 1 UI_Back (never UI_Right).
        sent: list[str] = []
        state = {'snap': _snap('left_menu', 'left_level0', expanded=False, right_panel_visible=False), 'ts': 1}
        done = threading.Event()
        results = []

        def sender_canvas(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            if key == 'Key_Backspace':
                state['snap'] = _snap('map_canvas', None, right_panel_visible=False)
                state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender_canvas,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_Backspace'])
        self.assertEqual(results[0].status, 'arrived')
        # Unified speech: arrived on map_canvas emits empty result text so UIProvider speaks '3D 지도, ...' once.
        self.assertEqual(format_zone_switch_result(results[0]), '')

        # 2. left_level0 (is_top_group=True, at_top=True) -> top_search uses UI_Up directly.
        sent.clear(); results.clear(); done.clear()
        state['snap'] = _snap(
            'left_menu', 'left_level0', is_top_group=True, at_top=True,
            expanded=False, right_panel_visible=False,
        )
        state['ts'] = 10

        def sender_top(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            if key == 'Key_UpArrow':
                state['snap'] = _snap('top_search', 'search_field')
                state['ts'] += 1
            return True

        ctrl2 = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender_top,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl2.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl2.start_zone_switch(-1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_UpArrow'])
        self.assertEqual(results[0].status, 'arrived')

    def test_top_search_through_results_to_left_menu_without_group_index(self) -> None:
        sent: list[str] = []
        refreshes = [0]
        state = {'snap': _snap('top_search', 'search_field', group_index=None, group_count=None), 'ts': 1}
        done = threading.Event()
        results = []

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            sub = state['snap'].map_focus_meta['subzone']
            if key == 'Key_DownArrow' and sub == 'search_field':
                state['snap'] = _snap('top_search', 'search_results', group_index=None, group_count=None)
            elif key == 'Key_DownArrow' and sub == 'search_results':
                state['snap'] = _snap(
                    'left_menu', 'left_level0', group_index=None, group_count=None,
                    is_top_group=False, at_top=False,
                )
            state['ts'] += 1
            return True

        def refresher():
            refreshes[0] += 1
            return state['snap'], state['ts']

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=refresher,
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_DownArrow', 'Key_DownArrow'])
        self.assertEqual(refreshes[0], 2)
        self.assertEqual(results[0].status, 'arrived')
        self.assertEqual(results[0].landed_zone, 'left_menu')

    def test_cycle_detector_and_speech_suppressor_bracketing(self) -> None:
        # Simulate unexpected spatial jump ping-pong:
        # left_menu -> right_panel (UI_Right jumps to searchField) -> searchResults -> left_menu -> cycle_detected.
        sent: list[str] = []
        sup_events: list[bool] = []
        state = {
            'snap': _snap('left_menu', 'left_level0', right_panel_visible=True, expanded=False),
            'ts': 1,
        }
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            z = state['snap'].map_focus_meta['zone']
            sub = state['snap'].map_focus_meta['subzone']
            if z == 'left_menu' and key == 'Key_RightArrow':
                state['snap'] = _snap('top_search', 'search_field', right_panel_visible=True)
            elif z == 'top_search' and sub == 'search_field' and key == 'Key_DownArrow':
                state['snap'] = _snap('top_search', 'search_results', right_panel_visible=True)
            elif z == 'top_search' and sub == 'search_results' and key == 'Key_DownArrow':
                state['snap'] = _snap('left_menu', 'left_level0', right_panel_visible=True, expanded=False)
            elif z == 'left_menu' and key == 'Key_Backspace':
                state['snap'] = _snap('top_search', 'search_field', right_panel_visible=True)
            state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            speech_suppressor=sup_events.append,
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sup_events, [True, False])
        self.assertEqual(results[0].status, 'failed')
        self.assertEqual(results[0].reason, 'cycle_detected')
        self.assertLessEqual(len(sent), 4)
        self.assertEqual(format_zone_switch_result(MapZoneSwitchResult('arrived', 'map_canvas', 'map_canvas', 1, 'ok')), '')

    def test_missed_search_results_down_pulse_retries_and_arrives(self) -> None:
        # Reproduce live session 20261222T153318Z-03d8d77c:
        # pulse 1: search_field -> search_results; pulse 2: UI_Down misses (fresh ts, unchanged);
        # pulse 3: bounded same-state retry lands on left_menu.
        sent: list[str] = []
        state = {'snap': _snap('top_search', 'search_field'), 'ts': 1, 'sr_downs': 0}
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            cur = state['snap'].map_focus_meta
            if key == 'Key_DownArrow' and cur['subzone'] == 'search_field':
                state['snap'] = _snap('top_search', 'search_results')
            elif key == 'Key_DownArrow' and cur['subzone'] == 'search_results':
                state['sr_downs'] += 1
                if state['sr_downs'] >= 2:
                    state['snap'] = _snap('left_menu', 'left_level0', is_top_group=True, at_top=True)
            state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_DownArrow', 'Key_DownArrow', 'Key_DownArrow'])
        self.assertEqual(results[0].status, 'arrived')
        self.assertEqual(results[0].landed_zone, 'left_menu')
        self.assertTrue(results[0].trace)

        # Verify UI_Back still NEVER retries on unchanged focus (even with fresh ts).
        sent_back: list[str] = []
        done_back = threading.Event()
        res_back: list[MapZoneSwitchResult] = []
        back_state = {'snap': _snap('left_menu', 'left_level0', expanded=False, right_panel_visible=False), 'ts': 10}

        def back_sender(key: str, _mods, _secs: float) -> bool:
            sent_back.append(key)
            back_state['ts'] += 1
            return True

        ctrl_back = GalaxyMapFocusController(
            snapshot_reader=lambda: (back_state['snap'], back_state['ts']),
            focus_refresher=lambda: (back_state['snap'], back_state['ts']),
            key_sender=back_sender,
            context_ok=lambda: True,
            on_complete=lambda r: (res_back.append(r), done_back.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl_back.POST_PULSE_MIN_WAIT_S = 0.0
        ctrl_back.SETTLE_WAIT_S = 0.0
        self.assertTrue(ctrl_back.start_zone_switch(1, snapshot=back_state['snap']))
        self.assertTrue(done_back.wait(1.0))
        self.assertEqual(sent_back, ['Key_Backspace'])
        self.assertEqual(res_back[0].status, 'failed')

    def test_stuck_non_back_control_fails_cleanly_after_bounded_retries(self) -> None:
        sent: list[str] = []
        state = {'snap': _snap('top_search', 'search_results'), 'ts': 1}
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            state['ts'] += 1  # fresh ts, unchanged focus every time
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        ctrl.SETTLE_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(sent, ['Key_DownArrow', 'Key_DownArrow', 'Key_DownArrow'])
        self.assertEqual(results[0].status, 'failed')
        self.assertEqual(results[0].reason, 'max_pulses_or_no_progress')
        self.assertEqual(results[0].pulses, 3)

    def test_rapid_preemption_keeps_speech_suppressed_until_latest_finishes(self) -> None:
        sup_events: list[bool] = []
        first_entered = threading.Event()
        release_first = threading.Event()
        second_done = threading.Event()
        results: list[MapZoneSwitchResult] = []
        state = {'snap': _snap('map_canvas'), 'ts': 1, 'calls': 0}

        def sender(key: str, _mods, _secs: float) -> bool:
            state['calls'] += 1
            call_no = state['calls']
            if call_no == 1:
                first_entered.set()
                release_first.wait(1.0)
            cur = state['snap'].map_focus_meta
            if key == 'Key_UpArrow' and cur['zone'] == 'map_canvas':
                state['snap'] = _snap('top_search', 'search_field')
            elif key == 'Key_DownArrow' and cur['subzone'] == 'search_field':
                state['snap'] = _snap('top_search', 'search_results')
            elif key == 'Key_DownArrow' and cur['subzone'] == 'search_results':
                state['snap'] = _snap('left_menu', 'left_level0', is_top_group=True, at_top=True)
            state['ts'] += 1
            return True

        def on_complete(r: MapZoneSwitchResult) -> None:
            results.append(r)
            second_done.set()

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            speech_suppressor=sup_events.append,
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=on_complete,
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        try:
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
            self.assertTrue(first_entered.wait(1.0))
            self.assertEqual(sup_events, [True])

            # Retarget single actor while pulse #1 is blocked in key_sender:
            # top_search -> left_menu without spawning a second thread or dropping suppression.
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=_snap('map_canvas')))
            release_first.set()
            self.assertTrue(second_done.wait(1.0))
        finally:
            ctrl.close()
        self.assertEqual(sup_events, [True, False])
        self.assertEqual(results[-1].status, 'arrived')
        self.assertEqual(results[-1].landed_zone, 'left_menu')

    def test_double_tab_on_left_menu_never_sends_double_back(self) -> None:
        # Reproduce live session 20261222T163840Z-f608ebd0 (16:42:46):
        # rapid double-Tab on left_menu/left_level0 while Key_Backspace is mid-flight
        # must retarget to top_search and send strictly ONE Key_Backspace followed by Key_UpArrow.
        sent: list[str] = []
        sup_events: list[bool] = []
        back_entered = threading.Event()
        release_back = threading.Event()
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []
        state = {
            'snap': _snap('left_menu', 'left_level0', expanded=False, right_panel_visible=False),
            'ts': 1,
        }

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            if key == 'Key_Backspace':
                back_entered.set()
                release_back.wait(1.0)
                state['snap'] = _snap('map_canvas', None, right_panel_visible=False)
            elif key == 'Key_UpArrow':
                state['snap'] = _snap('top_search', 'search_field', right_panel_visible=False)
            state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            speech_suppressor=sup_events.append,
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        try:
            # Tab #1 starts left_menu -> map_canvas.
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
            self.assertTrue(back_entered.wait(1.0))
            # Tab #2 arrives while Key_Backspace is still in flight and snapshot still says left_menu.
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
            release_back.set()
            self.assertTrue(done.wait(1.0))
        finally:
            ctrl.close()
        self.assertEqual(sent, ['Key_Backspace', 'Key_UpArrow'])
        self.assertEqual(sent.count('Key_Backspace'), 1)
        self.assertEqual(results[-1].status, 'arrived')
        self.assertEqual(results[-1].landed_zone, 'top_search')
        self.assertEqual(sup_events, [True, False])

    def test_tab_then_shift_tab_retarget_and_single_actor_thread_reuse(self) -> None:
        sent: list[str] = []
        back_entered = threading.Event()
        release_back = threading.Event()
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []
        state = {
            'snap': _snap('left_menu', 'left_level0', expanded=False, right_panel_visible=False),
            'ts': 1,
        }

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            if key == 'Key_Backspace':
                if not back_entered.is_set():
                    back_entered.set()
                    release_back.wait(1.0)
                state['snap'] = _snap('map_canvas', None, right_panel_visible=False)
            elif key == 'Key_LeftArrow':
                state['snap'] = _snap('left_menu', 'left_level0', expanded=False, right_panel_visible=False)
            state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        try:
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
            self.assertTrue(back_entered.wait(1.0))
            tid1 = ctrl._thread.ident
            # Reverse direction mid-flight: map_canvas -> left_menu.
            self.assertTrue(ctrl.start_zone_switch(-1, snapshot=state['snap']))
            release_back.set()
            self.assertTrue(done.wait(1.0))
            self.assertEqual(sent, ['Key_Backspace', 'Key_LeftArrow'])
            self.assertEqual(results[-1].status, 'arrived')
            self.assertEqual(results[-1].landed_zone, 'left_menu')

            # Second sequential switch must reuse the exact same actor thread.
            done.clear()
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
            self.assertTrue(done.wait(1.0))
            self.assertEqual(ctrl._thread.ident, tid1)
            self.assertEqual(results[-1].landed_zone, 'map_canvas')
        finally:
            ctrl.close()
        self.assertFalse(ctrl._thread.is_alive())

    def test_shift_release_does_not_abort_when_using_flight_input_state(self) -> None:
        from elite_access.input_observation import InputEpochGate
        now = [100]
        gate = InputEpochGate(object(), object(), clock_ns=lambda: now[0])
        gate.bind()
        gate.foreground(True, neutral=True)
        now[0] = 110
        gate.event(0x10, True)  # VK_SHIFT held from Shift+Tab

        state = {'snap': _snap('map_canvas'), 'ts': 1}
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []

        def sender_shift_up(key: str, _mods, _secs: float) -> bool:
            now[0] += 10
            gate.event(0x10, False)  # Release Shift mid-switch
            if key == 'Key_LeftArrow':
                state['snap'] = _snap('left_menu', 'left_level0')
            state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender_shift_up,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            human_input_probe=gate.flight_input_state,
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl.start_zone_switch(-1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(results[0].status, 'arrived')

        # Now verify a non-modifier keydown (VK_LEFT) DOES abort silently.
        done.clear()
        results.clear()
        state['snap'] = _snap('map_canvas')
        state['ts'] = 20

        def sender_real_key(_key: str, _mods, _secs: float) -> bool:
            now[0] += 10
            gate.event(VK_LEFT, True)
            return True

        ctrl2 = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender_real_key,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            human_input_probe=gate.flight_input_state,
            sleep_fn=lambda _s: None,
        )
        ctrl2.POST_PULSE_MIN_WAIT_S = 0.0
        self.assertTrue(ctrl2.start_zone_switch(-1, snapshot=state['snap']))
        self.assertTrue(done.wait(1.0))
        self.assertEqual(results[0].status, 'cancelled')
        self.assertTrue(results[0].silent)

    def test_active_retarget_survives_empty_snapshot_and_records_elapsed_ms(self) -> None:
        # Reproduce live session 20261223T000321Z-eadd64f7 seq=356:
        # a retarget Shift+Tab arriving during a 1-frame snapshot=None gap while
        # left_menu -> top_search is mid-flight must NOT cancel or emit no_map_meta.
        sent: list[str] = []
        up_entered = threading.Event()
        release_up = threading.Event()
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []
        clock = [1_000_000_000]  # 1000ms
        state = {
            'snap': _snap('left_menu', 'left_level0', is_top_group=True, at_top=True, right_panel_visible=False),
            'ts': 1,
        }

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            if key == 'Key_UpArrow' and len(sent) == 1:
                up_entered.set()
                release_up.wait(1.0)
                clock[0] += 80_000_000  # +80ms
                state['snap'] = _snap('top_search', 'search_field', right_panel_visible=False)
            elif key == 'Key_DownArrow' and state['snap'].map_focus_meta['subzone'] == 'search_field':
                clock[0] += 60_000_000  # +60ms
                state['snap'] = _snap('top_search', 'search_results', right_panel_visible=False)
            elif key == 'Key_DownArrow' and state['snap'].map_focus_meta['subzone'] == 'search_results':
                clock[0] += 60_000_000  # +60ms
                state['snap'] = _snap('left_menu', 'left_level0', is_top_group=True, at_top=True, right_panel_visible=False)
            elif key == 'Key_Backspace':
                clock[0] += 70_000_000  # +70ms
                state['snap'] = _snap('map_canvas', None, right_panel_visible=False)
            state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            focus_refresher=lambda: (state['snap'], state['ts']),
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
            clock_ns=lambda: clock[0],
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        try:
            # Shift+Tab #1: left_menu -> top_search.
            self.assertTrue(ctrl.start_zone_switch(-1, snapshot=state['snap']))
            self.assertTrue(up_entered.wait(1.0))
            # Shift+Tab #2 arrives 30ms later while provider snapshot is transiently None (no_map_meta).
            clock[0] += 30_000_000
            self.assertTrue(ctrl.start_zone_switch(-1, snapshot=None))
            release_up.set()
            self.assertTrue(done.wait(1.0))
        finally:
            ctrl.close()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, 'arrived')
        self.assertEqual(results[0].landed_zone, 'map_canvas')
        self.assertEqual(results[0].elapsed_ms, 270)
        self.assertEqual(ctrl.status().get('elapsed_ms'), 270)

    def test_idle_missing_meta_recovers_via_refresher_and_guard_keeps_active_switch(self) -> None:
        from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin

        sent: list[str] = []
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []
        clock = [500_000_000]
        state = {'snap': _snap('map_canvas'), 'ts': 10, 'refreshes': 0}

        def refresher():
            state['refreshes'] += 1
            return state['snap'], state['ts']

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            clock[0] += 125_000_000
            if key == 'Key_UpArrow':
                state['snap'] = _snap('top_search', 'search_field')
                state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (None, None),
            focus_refresher=refresher,
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
            clock_ns=lambda: clock[0],
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        try:
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=None))
            self.assertTrue(done.wait(1.0))
        finally:
            ctrl.close()
        self.assertGreaterEqual(state['refreshes'], 2)
        self.assertEqual(results[0].status, 'arrived')
        self.assertEqual(results[0].landed_zone, 'top_search')
        self.assertEqual(results[0].elapsed_ms, 125)

        # Verify _sync_map_focus_guard does NOT cancel an active switch on a 1-frame empty snapshot,
        # while still cancelling immediately when a popup opens.
        cancelled: list[bool] = []
        cfg_calls: list[dict] = []

        class _FakeProvider:
            def __init__(self, snap):
                self._snap = snap

            def current_focus_snapshot(self):
                return self._snap, 1

        class _FakeGate:
            def configure_map_focus_guard(self, **kw):
                cfg_calls.append(kw)

        class _FakeFocus:
            active = True

            def cancel(self, *, silent: bool = True):
                cancelled.append(silent)
                return True

        class _Harness(GalaxyMapRuntimeMixin):
            def __init__(self):
                self.provider = _FakeProvider(None)
                self.dashboard_gate = _FakeGate()
                self.galaxy_map_focus = _FakeFocus()
                self.galaxy_map_snap = None
                self.bindings = None
                self._last_map_focus_guard_on = True

        h = _Harness()
        h._sync_map_focus_guard(in_game_now=True, is_fg=True, dash_open=False, gui_focus=6)
        self.assertEqual(cancelled, [])
        self.assertEqual(cfg_calls, [])

        # Popup snapshot must still cancel immediately and disarm guard.
        h.provider._snap = _snap('popup')
        h._sync_map_focus_guard(in_game_now=True, is_fg=True, dash_open=False, gui_focus=6)
        self.assertEqual(cancelled, [True])
        self.assertEqual(cfg_calls[-1], {'active': False, 'tab_enabled': False})

    def test_dashboard_sync_refreshes_map_focus_guard_on_steady_rev_ko_and_en(self) -> None:
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import patch

        from elite_access.accessibility import AccessibilityEngine
        from elite_access.i18n import use_language
        from elite_access.protocol import Observation
        from elite_access.runtime.dashboard_helpers import DashboardHelpersMixin
        from elite_access.runtime.dashboard_sync import DashboardSyncMixin
        from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin

        class _SyncWorker(DashboardSyncMixin, GalaxyMapRuntimeMixin):
            pass

        now_s = [100.0]
        now_dt = datetime(2026, 12, 24, 6, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now_dt)
        engine.consume(Observation(
            'b', 's', 1, now_dt.isoformat(), 'status', 'Status',
            {'event': 'Status', 'timestamp': now_dt.isoformat(), 'Flags': (1 << 24), 'GuiFocus': 6},
        ))
        gate = DashboardKeyGate(_clock=lambda: now_s[0])
        gate.configure(in_game_blocked=False)
        cur_snap = [_snap('left_menu', 'left_level0', at_top=True, at_bottom=False)]
        in_ti = [False]
        worker = _SyncWorker()
        worker.engine = engine
        worker.dashboard_gate = gate
        worker.state = {'game': {'pid': 101}}
        worker.input_observer = None
        worker.spatial_beacon = None
        worker.horizon_beacon = None
        worker.docking_beacon = None
        worker.proximity_beacon = None
        worker.combat_audio = None
        worker.compass_align = None
        worker.post_jump_avoidance = None
        worker.bindings = {}
        worker._toggle_binding_cache = {}
        worker._beacon_error_announced = False
        worker._horizon_error_announced = False
        worker._docking_error_announced = False
        worker._proximity_error_announced = False
        worker._combat_audio_error_announced = False
        worker._escape_align_active = False
        worker._escape_probe_active = False
        worker._scoop_auto_beacon_active = False
        worker._interdiction_auto_beacon_active = False
        worker._near_body_for_escape = False
        worker._fsd_charge_started_mono = None
        worker._prev_fsd_jump_flag = False
        worker._pending_fsd_jump_arrival = None
        worker._horizon_beacon_enabled = False
        worker._orbital_monitor_active = False
        worker._orbital_hud_live = False
        worker._docking_granted_active = False
        worker._docking_pad_live = False
        worker._docking_monitor_active = False
        worker._hud_monitor_active = False
        worker._hud_monitor_topic = 'distance'
        worker._hud_monitor_interval_s = 1.25
        worker._sc_monitor_active = False
        worker._sc_monitor_interval_s = 1.0
        worker._last_dashboard_sync_key = None
        worker._last_map_focus_guard_on = False
        worker._last_map_focus_guard_sig = None
        worker._last_map_focus_guard_sync_mono = 0.0
        worker._galaxy_map_review_registered = True
        worker.galaxy_map_navigator = SimpleNamespace(current_star=lambda: None)
        worker.galaxy_map_snap = None
        focus_stub = SimpleNamespace(active=False, cancel=lambda silent=True: True)
        worker.galaxy_map_focus = focus_stub
        worker.provider = SimpleNamespace(
            in_text_input=lambda: in_ti[0],
            on_map_canvas=lambda: False,
            _compass_streaming=False,
            has_live_ui_focus_for_cancel=lambda: False,
            current_focus_snapshot=lambda: (cur_snap[0], 1),
        )
        worker._engine_catalog_revision = lambda: engine.catalog_revision
        worker._bindings_fingerprint = lambda: ()
        worker._read_valid_state = lambda sid: engine._catalog.read_valid_value(sid)
        worker._is_in_game_cockpit = lambda: True
        worker._resolve_toggle_binding = lambda _ctx: (0xBF, False)
        worker._check_odyssey_on_foot_warning = lambda _ctx: None
        worker._refresh_flight_flags_cache = lambda: {}
        worker._radar_combat_flags = lambda: (False, False, False, False)
        worker._build_dashboard_sync_key = lambda **kw: DashboardHelpersMixin._build_dashboard_sync_key(worker, **kw)

        def _fake_assists(**kw):
            worker._sync_map_focus_guard(
                in_game_now=kw['in_game'],
                is_fg=kw['is_fg'],
                dash_open=kw['dash_open'],
                gui_focus=kw['gui_focus'],
            )
            worker._last_dashboard_sync_key = worker._build_dashboard_sync_key(
                rev=kw['rev'],
                dash_open=kw['dash_open'],
                is_fg=kw['is_fg'],
                compass_streaming=False,
                post_jump_active=kw['post_jump_active'],
                ui_text_input=kw['ui_text_input'],
                bindings_fp=worker._bindings_fingerprint(),
                in_game=kw['in_game'],
                frontend_blocked=kw['frontend_blocked'],
            )

        worker._sync_dashboard_assists_and_monitors = _fake_assists

        def _drain_cmds() -> list[str]:
            out: list[str] = []
            while not gate.commands.empty():
                out.append(gate.commands.get_nowait())
            return out

        def _tap(vk: int) -> bool:
            blocked = gate.handle_key(vk, True, live_modifiers=(False, False, False))
            gate.handle_key(vk, False)
            return blocked

        with (
            patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=101),
            patch('elite_access.runtime.galaxy_map_mixin.time.monotonic', side_effect=lambda: now_s[0]),
        ):
            # 1) Initial sync arms at_top clamp and Tab zone switch.
            worker._sync_dashboard_context()
            self.assertTrue(_tap(VK_UP))
            self.assertEqual(_drain_cmds(), ['map_edge_up'])
            self.assertTrue(_tap(VK_TAB))
            self.assertEqual(_drain_cmds(), ['map_zone_next'])

            # 2) Intra-panel move to at_bottom with steady rev/on_map_canvas updates edge flags.
            cur_snap[0] = _snap(
                'left_menu',
                'left_level1',
                group_index=1,
                is_top_group=False,
                is_bottom_group=True,
                at_top=False,
                at_bottom=True,
            )
            worker._sync_dashboard_context()
            self.assertTrue(_tap(VK_DOWN))
            self.assertEqual(_drain_cmds(), ['map_edge_down'])
            self.assertFalse(_tap(VK_UP))

            # 3) Focus switch active True -> False re-enables clamping with steady rev.
            focus_stub.active = True
            worker._sync_dashboard_context()
            self.assertFalse(_tap(VK_DOWN))
            focus_stub.active = False
            worker._sync_dashboard_context()
            self.assertTrue(_tap(VK_DOWN))
            self.assertEqual(_drain_cmds(), ['map_edge_down'])

            # 4) Periodic sync past 1.2s TTL refreshes edge-guard lease.
            for t_val in (100.5, 101.0, 101.5):
                now_s[0] = t_val
                worker._sync_dashboard_context()
            self.assertTrue(_tap(VK_DOWN))
            self.assertEqual(_drain_cmds(), ['map_edge_down'])

            # 5) Popup opened with steady rev disarms edge guard and Tab interception.
            cur_snap[0] = _snap('popup', 'dialog')
            worker._sync_dashboard_context()
            self.assertFalse(_tap(VK_TAB))
            self.assertFalse(_tap(VK_DOWN))

            # 6) Entering is_editing on searchField (is_text_input already True, steady rev) disarms Tab.
            in_ti[0] = True
            cur_snap[0] = _snap('top_search', 'search_field', at_top=True, at_bottom=False)
            cur_snap[0] = UIFocusSnapshot(
                screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                section_name='gmNameSearchComponent', section_label='Search', popup_label=None,
                control_name='searchField', control_class='TextInput', texts=('Search',),
                is_text_input=True, is_editing=False, map_focus_meta=cur_snap[0].map_focus_meta,
            )
            worker._sync_dashboard_context()
            self.assertTrue(_tap(VK_TAB))
            self.assertEqual(_drain_cmds(), ['map_zone_next'])
            cur_snap[0] = UIFocusSnapshot(
                screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                section_name='gmNameSearchComponent', section_label='Search', popup_label=None,
                control_name='searchField', control_class='TextInput', texts=('Search',),
                is_text_input=True, is_editing=True, map_focus_meta=cur_snap[0].map_focus_meta,
            )
            worker._sync_dashboard_context()
            self.assertFalse(_tap(VK_TAB))

        for lang, top_cue, bot_cue in (
            ('ko', '목록 처음', '목록 끝'),
            ('en', 'Top of list', 'End of list'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                self.assertEqual(format_map_edge_cue('up', {'zone': 'left_menu'}), top_cue)
                self.assertEqual(format_map_edge_cue('down', {'zone': 'left_menu'}), bot_cue)

    def test_controller_uses_injected_clock_ns_without_time_monotonic(self) -> None:
        from unittest.mock import patch

        sent: list[str] = []
        done = threading.Event()
        results: list[MapZoneSwitchResult] = []
        clock_ns_val = [1_000_000_000]
        sleeps: list[float] = []
        state = {'snap': _snap('top_search', 'search_results'), 'ts': 1}

        def sender(key: str, _mods, _secs: float) -> bool:
            sent.append(key)
            clock_ns_val[0] += 10_000_000
            state['ts'] += 1
            if len(sent) == 1:
                state['snap'] = _snap('top_search', 'search_results', item_index=1)
            elif len(sent) == 2:
                state['snap'] = _snap('left_menu', 'left_level0')
            return True

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            clock_ns_val[0] += int(sec * 1_000_000_000)

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            key_sender=sender,
            context_ok=lambda: True,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=fake_sleep,
            clock_ns=lambda: clock_ns_val[0],
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        with patch('elite_access.galaxy_map_focus.time.monotonic', side_effect=AssertionError('time.monotonic called')):
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
            self.assertTrue(done.wait(1.0))
        ctrl.close()
        self.assertEqual(results[0].status, 'arrived')
        self.assertEqual(results[0].landed_zone, 'left_menu')
        self.assertIn(ctrl.SAME_KEY_COOLDOWN_S, sleeps)

    def test_key_sender_exception_keeps_actor_alive_and_reports_failure(self) -> None:
        results: list[MapZoneSwitchResult] = []
        done = threading.Event()
        suppressed_events: list[bool] = []
        calls = [0]
        thread_ids: list[int] = []
        state = {'snap': _snap('map_canvas'), 'ts': 1}

        def sender(key: str, _mods, _secs: float) -> bool:
            thread_ids.append(threading.get_ident())
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError('foreground_lost')
            if calls[0] == 2:
                raise ValueError('bad_key')
            state['snap'] = _snap('top_search', 'search_field')
            state['ts'] += 1
            return True

        ctrl = GalaxyMapFocusController(
            snapshot_reader=lambda: (state['snap'], state['ts']),
            key_sender=sender,
            context_ok=lambda: True,
            speech_suppressor=suppressed_events.append,
            on_complete=lambda r: (results.append(r), done.set()),
            sleep_fn=lambda _s: None,
        )
        ctrl.POST_PULSE_MIN_WAIT_S = 0.0
        try:
            for _ in range(2):
                done.clear()
                self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
                self.assertTrue(done.wait(1.0))
                self.assertEqual(results[-1].status, 'failed')
                self.assertEqual(results[-1].reason, 'key_send_failed')
                self.assertFalse(ctrl.active)
                self.assertEqual(ctrl.status()['last_status'], 'failed')
                self.assertFalse(suppressed_events[-1])

            done.clear()
            self.assertTrue(ctrl.start_zone_switch(1, snapshot=state['snap']))
            self.assertTrue(done.wait(1.0))
            self.assertEqual(results[-1].status, 'arrived')
            self.assertEqual(results[-1].landed_zone, 'top_search')
            self.assertEqual(len(set(thread_ids)), 1)
        finally:
            ctrl.close()

    def test_map_canvas_tab_recovers_after_foreground_flicker_force_close(self) -> None:
        from unittest.mock import patch
        from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin

        now_s = [200.0]
        gate = DashboardKeyGate(_clock=lambda: now_s[0])
        gate.configure(in_game_blocked=False)
        snap = _snap('map_canvas')

        class _Harness(GalaxyMapRuntimeMixin):
            def __init__(self) -> None:
                self.provider = type('P', (), {'current_focus_snapshot': lambda _s: (snap, 1)})()
                self.dashboard_gate = gate
                self.galaxy_map_focus = None
                self.galaxy_map_snap = None
                self.bindings = None
                self._galaxy_map_review_registered = True
                self._last_map_focus_guard_on = False
                self._last_map_focus_guard_sig = None
                self._last_map_focus_guard_sync_mono = 0.0

        h = _Harness()
        with patch('elite_access.runtime.galaxy_map_mixin.time.monotonic', side_effect=lambda: now_s[0]):
            h._sync_map_focus_guard(in_game_now=True, is_fg=True, dash_open=False, gui_focus=6)
            self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
            gate.handle_key(VK_TAB, False)
            self.assertEqual(gate.commands.get_nowait(), 'map_zone_next')

            # Foreground flicker calls force_close(), clearing _map_focus_tab_enabled silently.
            gate.force_close()
            self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
            gate.handle_key(VK_TAB, False)

            # After 0.45s periodic sync on map_canvas re-arms Tab automatically.
            now_s[0] += 0.45
            h._sync_map_focus_guard(in_game_now=True, is_fg=True, dash_open=False, gui_focus=6)
            self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
            gate.handle_key(VK_TAB, False)
            self.assertEqual(gate.commands.get_nowait(), 'map_zone_next')

    def test_orrery_gui_focus_8_enables_focus_guard_and_zone_switch(self) -> None:
        from unittest.mock import patch
        from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin

        gate = DashboardKeyGate()
        gate.configure(in_game_blocked=False)
        snap = _snap('left_menu', 'left_level0', at_top=True, at_bottom=False)

        class _OrreryHarness(GalaxyMapRuntimeMixin):
            def __init__(self) -> None:
                self.stop = threading.Event()
                self.state = {'product_running': True}
                self.provider = type('P', (), {'current_focus_snapshot': lambda _s: (snap, 1)})()
                self.dashboard_gate = gate
                self.galaxy_map_focus = None
                self.galaxy_map_snap = None
                self.bindings = None
                self._galaxy_map_review_registered = True
                self._last_synced_gui_focus = 8
                self._last_map_focus_guard_on = False
                self._last_map_focus_guard_sig = None
                self._last_map_focus_guard_sync_mono = 0.0

            def _read_valid_state(self, key: str):
                return 8 if key == 'navigation.gui_focus' else None

            def _is_game_foreground(self) -> bool:
                return True

        h = _OrreryHarness()
        with patch('elite_access.runtime.galaxy_map_mixin.time.monotonic', return_value=200.0):
            h._sync_map_focus_guard_fast(in_game_now=True, is_fg=True, dash_open=False)
        self.assertTrue(h._map_focus_context_ok())
        self.assertTrue(gate.handle_key(VK_UP, True, live_modifiers=(False, False, False)))
        gate.handle_key(VK_UP, False)
        self.assertEqual(gate.commands.get_nowait(), 'map_edge_up')
        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        gate.handle_key(VK_TAB, False)
        self.assertEqual(gate.commands.get_nowait(), 'map_zone_next')

    def test_wait_state_disables_guard_and_reentry_bilingual(self) -> None:
        from elite_access.i18n import use_language

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                snap_reentry = _snap(
                    'left_menu', 'left_subpanel',
                    can_escape_up=True, can_escape_down=True, container_reentry_needed=True,
                )
                self.assertTrue(should_reenter_map_subpanel_on_down(snap_reentry))
                self.assertEqual(extract_boundary_from_snapshot(snap_reentry)[:2], (True, True))

                snap_wait = UIFocusSnapshot(
                    screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                    section_name='leftHandPanel', section_label='Bookmarks, System', popup_label=None,
                    control_name='bmPanel', control_class='BookmarkListPanelComponent',
                    texts=(), is_wait_state=True, gui_focus=6,
                    map_focus_meta={**snap_reentry.map_focus_meta, 'is_wait_state': False},
                )
                self.assertFalse(should_reenter_map_subpanel_on_down(snap_wait))
                self.assertEqual(extract_boundary_from_snapshot(snap_wait), (False, False, False))

                snap_meta_wait = _snap(
                    'left_menu', 'left_subpanel',
                    is_wait_state=True, container_reentry_needed=True,
                )
                self.assertFalse(should_reenter_map_subpanel_on_down(snap_meta_wait))
                self.assertEqual(extract_boundary_from_snapshot(snap_meta_wait), (False, False, False))

    def test_dashboard_gate_reenter_down_and_all_disarms(self) -> None:
        now_s = [100.0]
        gate = DashboardKeyGate(_clock=lambda: now_s[0])
        gate.configure(in_game_blocked=False)

        def _arm():
            gate.configure_map_focus_guard(
                active=True, tab_enabled=True,
                block_up=True, block_down=True, block_right=False, reenter_down=True,
                ttl_s=1.0,
            )

        # Down consumes and enqueues map_subpanel_enter once, clearing reenter & block flags.
        _arm()
        self.assertTrue(gate.handle_key(VK_DOWN, True, live_modifiers=(False, False, False)))
        gate.handle_key(VK_DOWN, False)
        self.assertEqual(gate.commands.get_nowait(), 'map_subpanel_enter')
        self.assertFalse(gate.handle_key(VK_DOWN, True, live_modifiers=(False, False, False)))
        gate.handle_key(VK_DOWN, False)

        # Non-blocked UP, non-blocked RIGHT, LEFT, BACK, SPACE, RETURN, TAB, TTL, force_close, in_game_blocked disarm.
        for disarm_vk in (VK_LEFT, VK_BACK, VK_SPACE, VK_RETURN, VK_RIGHT, VK_TAB):
            _arm()
            gate.handle_key(disarm_vk, True, live_modifiers=(False, False, False))
            gate.handle_key(disarm_vk, False)
            while not gate.commands.empty():
                gate.commands.get_nowait()
            self.assertFalse(gate._map_focus_reenter_down, f'Expected disarm on vk={disarm_vk:#x}')

        gate.configure_map_focus_guard(
            active=True, tab_enabled=True,
            block_up=False, block_down=True, block_right=False, reenter_down=True,
            ttl_s=1.0,
        )
        gate.handle_key(VK_UP, True, live_modifiers=(False, False, False))
        gate.handle_key(VK_UP, False)
        self.assertFalse(gate._map_focus_reenter_down)

        _arm()
        now_s[0] += 2.0
        self.assertFalse(gate.handle_key(VK_DOWN, True, live_modifiers=(False, False, False)))
        gate.handle_key(VK_DOWN, False)
        self.assertFalse(gate._map_focus_reenter_down)

        _arm()
        gate.force_close()
        self.assertFalse(gate._map_focus_reenter_down)

        _arm()
        gate.configure(in_game_blocked=True)
        self.assertFalse(gate._map_focus_reenter_down)

    def test_subpanel_reentry_controller_happy_fail_closed_abort_and_tab_supersede(self) -> None:
        from elite_access.i18n import use_language

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Happy path: UI_Left -> left_level1 -> UI_Right -> BookmarkButton (silent arrived).
                sent: list[str] = []
                sup: list[bool] = []
                results: list[MapZoneSwitchResult] = []
                done = threading.Event()
                start_snap = _snap(
                    'left_menu', 'left_subpanel',
                    can_escape_up=True, can_escape_down=True, container_reentry_needed=True,
                )
                l1_snap = _snap('left_menu', 'left_level1', item_index=1)
                btn_snap = _snap('left_menu', 'left_subpanel', item_index=0, container_reentry_needed=False)
                state = {'snap': start_snap, 'ts': 1}

                def sender(key: str, _mods, _secs: float) -> bool:
                    sent.append(key)
                    if key == 'Key_LeftArrow':
                        state['snap'] = l1_snap
                    elif key == 'Key_RightArrow':
                        state['snap'] = btn_snap
                    state['ts'] += 1
                    return True

                ctrl = GalaxyMapFocusController(
                    snapshot_reader=lambda: (state['snap'], state['ts']),
                    focus_refresher=lambda: (state['snap'], state['ts']),
                    speech_suppressor=sup.append,
                    key_sender=sender,
                    context_ok=lambda: True,
                    on_complete=lambda r: (results.append(r), done.set()),
                    sleep_fn=lambda _s: None,
                )
                ctrl.POST_PULSE_MIN_WAIT_S = 0.0
                ctrl.SETTLE_WAIT_S = 0.0
                try:
                    self.assertTrue(ctrl.start_subpanel_reentry(snapshot=start_snap))
                    self.assertTrue(done.wait(1.0))
                finally:
                    ctrl.close()
                self.assertEqual(sent, ['Key_LeftArrow', 'Key_RightArrow'])
                self.assertEqual(results[0].status, 'arrived')
                self.assertFalse(results[0].silent)
                self.assertEqual(format_zone_switch_result(results[0]), '')
                self.assertEqual(sup, [True, False])

                # 2. Fail closed when UI_Left does not reach left_level1/left_level0 (never sends UI_Right).
                sent2: list[str] = []
                res2: list[MapZoneSwitchResult] = []
                done2 = threading.Event()
                st2 = {'snap': start_snap, 'ts': 1}

                def sender2(key: str, _mods, _secs: float) -> bool:
                    sent2.append(key)
                    st2['ts'] += 1
                    return True

                ctrl2 = GalaxyMapFocusController(
                    snapshot_reader=lambda: (st2['snap'], st2['ts']),
                    focus_refresher=lambda: (st2['snap'], st2['ts']),
                    key_sender=sender2,
                    context_ok=lambda: True,
                    on_complete=lambda r: (res2.append(r), done2.set()),
                    sleep_fn=lambda _s: None,
                )
                ctrl2.POST_PULSE_MIN_WAIT_S = 0.0
                ctrl2.SETTLE_WAIT_S = 0.0
                try:
                    self.assertTrue(ctrl2.start_subpanel_reentry(snapshot=start_snap))
                    self.assertTrue(done2.wait(1.0))
                finally:
                    ctrl2.close()
                self.assertEqual(sent2, ['Key_LeftArrow'])
                self.assertEqual(res2[0].status, 'failed')
                self.assertEqual(res2[0].reason, 'reentry_left_unconfirmed')

                # 3. UI_Right staying on trapped container reports reentry_stayed_on_container.
                sent3: list[str] = []
                res3: list[MapZoneSwitchResult] = []
                done3 = threading.Event()
                st3 = {'snap': start_snap, 'ts': 1}

                def sender3(key: str, _mods, _secs: float) -> bool:
                    sent3.append(key)
                    st3['snap'] = l1_snap if key == 'Key_LeftArrow' else start_snap
                    st3['ts'] += 1
                    return True

                ctrl3 = GalaxyMapFocusController(
                    snapshot_reader=lambda: (st3['snap'], st3['ts']),
                    focus_refresher=lambda: (st3['snap'], st3['ts']),
                    key_sender=sender3,
                    context_ok=lambda: True,
                    on_complete=lambda r: (res3.append(r), done3.set()),
                    sleep_fn=lambda _s: None,
                )
                ctrl3.POST_PULSE_MIN_WAIT_S = 0.0
                ctrl3.SETTLE_WAIT_S = 0.0
                try:
                    self.assertTrue(ctrl3.start_subpanel_reentry(snapshot=start_snap))
                    self.assertTrue(done3.wait(1.0))
                finally:
                    ctrl3.close()
                self.assertEqual(sent3, ['Key_LeftArrow', 'Key_RightArrow'])
                self.assertEqual(res3[0].status, 'failed')
                self.assertEqual(res3[0].reason, 'reentry_stayed_on_container')

                # 4. Human input aborts before UI_Right; Tab zone switch supersedes active reentry.
                human_ns = [10]
                res4: list[MapZoneSwitchResult] = []
                done4 = threading.Event()
                st4 = {'snap': start_snap, 'ts': 1}

                def sender4(key: str, _mods, _secs: float) -> bool:
                    human_ns[0] = 20
                    st4['snap'] = l1_snap
                    st4['ts'] += 1
                    return True

                ctrl4 = GalaxyMapFocusController(
                    snapshot_reader=lambda: (st4['snap'], st4['ts']),
                    focus_refresher=lambda: (st4['snap'], st4['ts']),
                    key_sender=sender4,
                    context_ok=lambda: True,
                    human_input_probe=lambda: (False, human_ns[0]),
                    on_complete=lambda r: (res4.append(r), done4.set()),
                    sleep_fn=lambda _s: None,
                )
                ctrl4.POST_PULSE_MIN_WAIT_S = 0.0
                ctrl4.SETTLE_WAIT_S = 0.0
                try:
                    self.assertTrue(ctrl4.start_subpanel_reentry(snapshot=start_snap))
                    self.assertTrue(done4.wait(1.0))
                finally:
                    ctrl4.close()
                self.assertEqual(res4[0].status, 'cancelled')

                left_entered = threading.Event()
                release_left = threading.Event()
                res5: list[MapZoneSwitchResult] = []
                done5 = threading.Event()
                st5 = {'snap': start_snap, 'ts': 1}

                def sender5(key: str, _mods, _secs: float) -> bool:
                    if key == 'Key_LeftArrow':
                        left_entered.set()
                        release_left.wait(1.0)
                        st5['snap'] = _snap('left_menu', 'left_level0', expanded=False, right_panel_visible=False)
                    elif key == 'Key_Backspace':
                        st5['snap'] = _snap('map_canvas', None, right_panel_visible=False)
                    st5['ts'] += 1
                    return True

                ctrl5 = GalaxyMapFocusController(
                    snapshot_reader=lambda: (st5['snap'], st5['ts']),
                    focus_refresher=lambda: (st5['snap'], st5['ts']),
                    key_sender=sender5,
                    context_ok=lambda: True,
                    on_complete=lambda r: (res5.append(r), done5.set()),
                    sleep_fn=lambda _s: None,
                )
                ctrl5.POST_PULSE_MIN_WAIT_S = 0.0
                try:
                    self.assertTrue(ctrl5.start_subpanel_reentry(snapshot=start_snap))
                    self.assertTrue(left_entered.wait(1.0))
                    # Tab supersedes active reentry cleanly instead of retargeting subpanel_reentry.
                    self.assertTrue(ctrl5.start_zone_switch(1, snapshot=start_snap))
                    release_left.set()
                    self.assertTrue(done5.wait(1.0))
                finally:
                    ctrl5.close()
                self.assertEqual(res5[-1].target_zone, 'map_canvas')
                self.assertEqual(res5[-1].status, 'arrived')

    def test_runtime_mixin_wires_reenter_down_and_map_subpanel_enter(self) -> None:
        from unittest.mock import Mock, patch
        from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin

        gate = DashboardKeyGate()
        gate.configure(in_game_blocked=False)
        snap = _snap(
            'left_menu', 'left_subpanel',
            can_escape_up=True, can_escape_down=True, container_reentry_needed=True,
        )
        ctrl_mock = Mock()
        ctrl_mock.active = False
        ctrl_mock.status.return_value = {'active': True, 'last_target': 'subpanel_reentry', 'last_status': 'running'}

        class _MixinHarness(GalaxyMapRuntimeMixin):
            def __init__(self) -> None:
                self.stop = threading.Event()
                self.state = {'product_running': True}
                self.provider = type('P', (), {'current_focus_snapshot': lambda _s: (snap, 1)})()
                self.dashboard_gate = gate
                self.galaxy_map_focus = ctrl_mock
                self.galaxy_map_snap = None
                self.bindings = None
                self._galaxy_map_review_registered = True
                self._last_map_focus_guard_on = False
                self._last_map_focus_guard_sig = None
                self._last_map_focus_guard_sync_mono = 0.0

            def _hotkey_out_of_game_blocked(self) -> bool:
                return False

            def _is_game_foreground(self) -> bool:
                return True

        h = _MixinHarness()
        with patch('elite_access.runtime.galaxy_map_mixin.time.monotonic', return_value=300.0):
            h._sync_map_focus_guard(in_game_now=True, is_fg=True, dash_open=False, gui_focus=6)
        self.assertTrue(gate._map_focus_guard_active)
        self.assertTrue(gate._map_focus_reenter_down)

        h._handle_map_focus_command('map_subpanel_enter')
        ctrl_mock.start_subpanel_reentry.assert_called_once_with(snapshot=snap, bindings=None)
        self.assertEqual(h.state['galaxy_map_focus']['last_target'], 'subpanel_reentry')

        # Wait state disables guard_active and reenter_down.
        wait_snap = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Bookmarks', popup_label=None,
            control_name='bmPanel', control_class='BookmarkListPanelComponent',
            texts=(), is_wait_state=True, gui_focus=6, map_focus_meta=snap.map_focus_meta,
        )
        h.provider = type('P', (), {'current_focus_snapshot': lambda _s: (wait_snap, 2)})()
        with patch('elite_access.runtime.galaxy_map_mixin.time.monotonic', return_value=301.0):
            h._sync_map_focus_guard(in_game_now=True, is_fg=True, dash_open=False, gui_focus=6)
        self.assertFalse(gate._map_focus_guard_active)
        self.assertFalse(gate._map_focus_reenter_down)


if __name__ == '__main__':
    unittest.main()
