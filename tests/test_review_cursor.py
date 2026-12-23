"""Offline tests for the shared 4-way Left Alt + Arrow review-cursor adapter."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from elite_access.dashboard import VK_DOWN, VK_LEFT, VK_RIGHT, VK_UP
from elite_access.dashboard_input import DashboardKeyGate
from elite_access.review_cursor import (
    GridReviewSurface,
    GridTable,
    ReviewAxes,
    ReviewCursorRouter,
    TextLineReviewSurface,
)
from elite_access.runtime.hotkeys import HotkeysMixin
from elite_access.ui import UIProvider
from native.scaleform.models import UIFocusSnapshot

ALT = {'live_modifiers': (True, False, False), 'alt_sides': (True, False)}


def _details_snap(description: str = 'Has Rings: Yes. Mapped: No.') -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind='cockpit_panel',
        root_class='CockpitExternalPanelApp',
        screen_label='External Panel',
        section_name=None,
        section_label=None,
        popup_label='Details',
        control_name=None,
        control_class='components::IconOnlyButton',
        texts=('Lock destination',),
        description=description,
    )


class ReviewCursorTests(unittest.TestCase):
    def test_text_line_surface_wraps_line_reader_vertical_only(self) -> None:
        state = {'text': 'First line. Second line.'}
        surface = TextLineReviewSurface('details', lambda _ctx: state['text'])
        axes = surface.sync(None)
        self.assertEqual(axes, ReviewAxes(vertical=True, horizontal=False))
        self.assertIsNone(surface.move('horizontal', 1))
        self.assertEqual(surface.move('vertical', 1), 'First line.')
        self.assertEqual(surface.move('vertical', 1), 'Second line.')
        self.assertEqual(surface.move('vertical', 1), 'Second line.')
        self.assertEqual(surface.move('vertical', -1), 'First line.')
        self.assertEqual(surface.move('vertical', -1), 'First line.')
        surface.reset()
        self.assertIsNone(surface.move('vertical', 1))

        state['text'] = None
        self.assertEqual(surface.sync(None), ReviewAxes())

    def test_grid_surface_1d_leaves_horizontal_axis_free_and_clamps_concisely(self) -> None:
        table = GridTable(
            key='module_a',
            rows=(('2.0 t',), ('0.40 MW',)),
            row_headers=('Mass', 'Power Draw'),
        )
        surface = GridReviewSurface('specs', lambda _ctx: table)
        axes = surface.sync(None)
        self.assertEqual(axes, ReviewAxes(vertical=True, horizontal=False))
        self.assertIsNone(surface.move('horizontal', 1))
        self.assertEqual(surface.move('vertical', 1), 'Mass: 2.0 t')
        self.assertEqual(surface.move('vertical', -1), 'Mass: 2.0 t')
        self.assertEqual(surface.move('vertical', 1), 'Power Draw: 0.40 MW')
        self.assertEqual(surface.move('vertical', 1), 'Power Draw: 0.40 MW')

    def test_grid_surface_2d_navigation_and_comparison_position_retention(self) -> None:
        item_a = GridTable(
            key='shield_e',
            row_headers=('Mass', 'Power Draw', 'Integrity'),
            col_headers=('Equipped', 'Selected', 'Delta'),
            rows=(
                ('4.0 t', '5.0 t', '+1.0 t'),
                ('0.30 MW', '0.50 MW', '+0.20 MW'),
                ('100', '120', '+20'),
            ),
        )
        # Item B reorders rows so Power Draw moves from index 1 to index 0, and drops Integrity.
        item_b = GridTable(
            key='shield_a',
            row_headers=('Power Draw', 'Mass'),
            col_headers=('Equipped', 'Selected', 'Delta'),
            rows=(
                ('0.30 MW', '1.20 MW', '+0.90 MW'),
                ('4.0 t', '10.0 t', '+6.0 t'),
            ),
        )
        state: dict[str, GridTable | None] = {'table': item_a}
        surface = GridReviewSurface('outfitting', lambda _ctx: state['table'], preserve_position=True)

        axes = surface.sync(None)
        self.assertEqual(axes, ReviewAxes(vertical=True, horizontal=True))

        # First vertical entry reads row + col header concisely; subsequent vertical moves omit unchanged col header.
        self.assertEqual(surface.move('vertical', 1), 'Mass, Equipped: 4.0 t')
        self.assertEqual(surface.move('vertical', 1), 'Power Draw: 0.30 MW')
        # Horizontal move speaks column header and clamps concisely at edges.
        self.assertEqual(surface.move('horizontal', 1), 'Selected: 0.50 MW')
        self.assertEqual(surface.move('horizontal', 1), 'Delta: +0.20 MW')
        self.assertEqual(surface.move('horizontal', 1), 'Delta: +0.20 MW')
        self.assertEqual(surface.move('horizontal', -1), 'Selected: 0.50 MW')

        # Switching to item_b matches 'Power Draw' by header even though its row index changed,
        # retains column 'Selected', reads the preserved row without skipping it on first move,
        # and then advances normally on the next move.
        state['table'] = item_b
        surface.sync(None)
        self.assertEqual(surface.move('vertical', 1), 'Power Draw: 1.20 MW')
        self.assertEqual(surface.move('vertical', 1), 'Mass: 10.0 t')
        self.assertEqual(surface.move('vertical', 1), 'Mass: 10.0 t')

        # Horizontal entry from unentered state reads (0, 0) with row + col headers (never skips col 0).
        surface.reset()
        state['table'] = item_a
        surface.sync(None)
        self.assertEqual(surface.move('horizontal', 1), 'Mass, Equipped: 4.0 t')
        self.assertEqual(surface.move('horizontal', 1), 'Selected: 5.0 t')

        # Leaving screen resets cursor cleanly to top-left on return.
        state['table'] = None
        self.assertEqual(surface.sync(None), ReviewAxes())
        state['table'] = item_a
        surface.sync(None)
        self.assertEqual(surface.move('vertical', 1), 'Mass, Equipped: 4.0 t')

    def test_grid_surface_preserve_position_false_resets_on_item_change(self) -> None:
        item_a = GridTable(key='a', row_headers=('Mass', 'Power Draw'), rows=(('1 t',), ('1 MW',)))
        item_b = GridTable(key='b', row_headers=('Mass', 'Power Draw'), rows=(('2 t',), ('2 MW',)))
        state = {'table': item_a}
        surface = GridReviewSurface('specs', lambda _ctx: state['table'], preserve_position=False)
        surface.sync(None)
        self.assertEqual(surface.move('vertical', 1), 'Mass: 1 t')
        self.assertEqual(surface.move('vertical', 1), 'Power Draw: 1 MW')
        state['table'] = item_b
        surface.sync(None)
        self.assertEqual(surface.move('vertical', 1), 'Mass: 2 t')

    def test_router_priority_switching_and_reset(self) -> None:
        state = {'popup': None, 'grid': GridTable(key='g1', row_headers=('Mass', 'Power'), col_headers=('Cur', 'New'), rows=(('1', '2'), ('3', '4')))}
        popup = TextLineReviewSurface('popup', lambda _ctx: state['popup'])
        grid = GridReviewSurface('grid', lambda _ctx: state['grid'])
        router = ReviewCursorRouter()
        router.register(grid)
        router.register(popup, priority=0)

        self.assertEqual(router.sync(None), ReviewAxes(vertical=True, horizontal=True))
        self.assertEqual(router.active_surface_name, 'grid')
        self.assertEqual(router.move('vertical', 1).text, 'Mass, Cur: 1')
        self.assertEqual(router.move('vertical', 1).text, 'Power: 3')

        # Higher-priority popup takes over and resets the grid.
        state['popup'] = 'Alert one. Alert two.'
        self.assertEqual(router.sync(None), ReviewAxes(vertical=True, horizontal=False))
        self.assertEqual(router.active_surface_name, 'popup')
        self.assertIsNone(router.move('horizontal', 1))
        self.assertEqual(router.move('vertical', 1).text, 'Alert one.')

        # Closing popup falls back to grid, which was reset to row 0.
        state['popup'] = None
        self.assertEqual(router.sync(None), ReviewAxes(vertical=True, horizontal=True))
        self.assertEqual(router.active_surface_name, 'grid')
        self.assertEqual(router.move('vertical', 1).text, 'Mass, Cur: 1')

        # Replacing surface by name keeps priority order without duplicating entries.
        replacement = TextLineReviewSurface('popup', lambda _ctx: 'Updated.')
        router.register(replacement, priority=0)
        self.assertEqual(len(router.surfaces), 2)
        router.reset()
        self.assertIsNone(router.active_surface_name)
        self.assertEqual(router.axes, ReviewAxes())

    def test_gate_axis_isolation_modifiers_and_per_axis_repeat(self) -> None:
        now = [10.0]
        gate = DashboardKeyGate(_clock=lambda: now[0], review_repeat_interval_s=0.16)

        # Vertical only: Left/Right stay with the game.
        gate.configure(review_v_active=True, review_h_active=False, review_v_repeat=False, review_h_repeat=False)
        self.assertTrue(gate.handle_key(VK_DOWN, True, **ALT))
        self.assertTrue(gate.handle_key(VK_DOWN, True, **ALT))  # OS auto-repeat suppressed when repeat=False
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_down')
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(VK_DOWN, False, **ALT))
        self.assertFalse(gate.handle_key(VK_LEFT, True, **ALT))
        self.assertFalse(gate.handle_key(VK_RIGHT, True, **ALT))

        # Horizontal only with repeat=True: Up/Down stay with the game; holding Right repeats at 160ms.
        gate.configure(review_v_active=False, review_h_active=True, review_v_repeat=False, review_h_repeat=True)
        self.assertFalse(gate.handle_key(VK_UP, True, **ALT))
        self.assertFalse(gate.handle_key(VK_DOWN, True, **ALT))
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_right')
        now[0] += 0.10
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertTrue(gate.commands.empty())
        now[0] += 0.08
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_right')

        # Disabling horizontal axis stops repeat immediately even while held.
        gate.configure(review_h_active=False)
        now[0] += 0.50
        self.assertTrue(gate.handle_key(VK_RIGHT, True, **ALT))
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(VK_RIGHT, False, **ALT))

        # Right Alt, Ctrl, Shift, and bare arrows always pass through.
        gate.configure(review_v_active=True, review_h_active=True, review_h_repeat=True)
        for mods, sides in (
            ((False, False, False), (False, False)),
            ((True, False, False), (False, True)),
            ((True, True, False), (True, False)),
            ((True, False, True), (True, False)),
        ):
            self.assertFalse(gate.handle_key(VK_LEFT, True, live_modifiers=mods, alt_sides=sides))

        # text_input_blocked and force_close clear active axes and repeat timers.
        self.assertTrue(gate.handle_key(VK_LEFT, True, **ALT))
        self.assertEqual(gate.commands.get_nowait(), 'hud:review_left')
        gate.configure(text_input_blocked=True)
        now[0] += 0.50
        self.assertTrue(gate.handle_key(VK_LEFT, True, **ALT))
        self.assertTrue(gate.commands.empty())
        self.assertTrue(gate.handle_key(VK_LEFT, False, **ALT))
        gate.force_close()
        st = gate.status()
        self.assertFalse(st['review_v_active'])
        self.assertFalse(st['review_h_active'])
        self.assertFalse(st['line_reader_active'])

    def test_provider_review_snapshot_clears_immediately_on_confirmed_absence(self) -> None:
        provider = UIProvider('.', host_check=lambda *a, **k: True)
        provider._current_snapshot = provider._prev_announced = _details_snap()
        self.assertIsNotNone(provider.current_review_snapshot())
        self.assertEqual(provider.current_details_text(), 'Has Rings: Yes. Mapped: No.')

        # Key press drops _current_snapshot while UI is still open -> fallback preserves state.
        provider._clear_live_locked(keep_history=True)
        self.assertIsNotNone(provider.current_review_snapshot())
        self.assertEqual(provider.current_details_text(), 'Has Rings: Yes. Mapped: No.')

        # Confirmed cockpit UI absence releases Left Alt + Arrows immediately.
        provider._gui_focus = None
        provider._cockpit_ui_absent_confirmed = True
        self.assertIsNone(provider.current_review_snapshot())
        self.assertIsNone(provider.current_details_text())

        # Dashboard open also suspends review snapshots.
        provider._cockpit_ui_absent_confirmed = False
        provider._paused_for_dashboard = True
        self.assertIsNone(provider.current_review_snapshot())
        self.assertIsNone(provider.current_details_text())

    def test_hotkeys_mixin_routes_custom_2d_grid_without_gate_changes(self) -> None:
        delivered, records = [], []
        state = {
            'table': GridTable(
                key='thrusters_a',
                row_headers=('Mass', 'Optimal Mass'),
                col_headers=('Equipped', 'Selected'),
                rows=(('4.0 t', '5.0 t'), ('90 t', '120 t')),
            )
        }

        class Worker(HotkeysMixin):
            pass

        worker = Worker()
        worker.provider = None
        worker.dashboard_gate = DashboardKeyGate()
        worker.engine = SimpleNamespace(
            make_message=lambda text, prio, key, scope: SimpleNamespace(text=text, key=key, scope=scope),
        )
        worker.deliver = delivered.extend
        worker.record = lambda *args: records.append(args)

        router = worker._ensure_review_router()
        router.register(GridReviewSurface('mock_outfitting', lambda _ctx: state['table']))

        worker._sync_review_cursor()
        self.assertTrue(worker.dashboard_gate.status()['review_v_active'])
        self.assertTrue(worker.dashboard_gate.status()['review_h_active'])

        worker._handle_hud_hotkey('review_down')
        worker._handle_hud_hotkey('review_right')
        worker._handle_hud_hotkey('review_down')
        self.assertEqual(
            [m.text for m in delivered],
            ['Mass, Equipped: 4.0 t', 'Selected: 5.0 t', 'Optimal Mass: 120 t'],
        )
        self.assertEqual(records[-1][1], 'review_cursor_read')
        self.assertEqual(records[-1][2]['surface'], 'mock_outfitting')

        # Reset releases gate flags cleanly.
        worker._reset_review_cursor()
        self.assertFalse(worker.dashboard_gate.status()['review_v_active'])
        self.assertFalse(worker.dashboard_gate.status()['review_h_active'])

    def test_horizontal_move_announces_row_header_after_table_switch_fallback(self) -> None:
        item_a = GridTable(
            key='shield_a',
            row_headers=('Mass', 'Power Draw', 'Integrity'),
            col_headers=('Equipped', 'Selected', 'Delta'),
            rows=(
                ('4.0 t', '5.0 t', '+1.0 t'),
                ('0.30 MW', '0.50 MW', '+0.20 MW'),
                ('100', '120', '+20'),
            ),
        )
        # Item B drops 'Integrity', so preserved row index 2 clamps to row 1 ('Power Draw').
        item_b = GridTable(
            key='shield_b',
            row_headers=('Mass', 'Power Draw'),
            col_headers=('Equipped', 'Selected', 'Delta'),
            rows=(
                ('4.0 t', '6.0 t', '+2.0 t'),
                ('0.30 MW', '0.80 MW', '+0.50 MW'),
            ),
        )
        state = {'table': item_a}
        surface = GridReviewSurface('outfitting', lambda _ctx: state['table'], preserve_position=True)
        surface.sync(None)
        self.assertEqual(surface.move('vertical', 1), 'Mass, Equipped: 4.0 t')
        self.assertEqual(surface.move('vertical', 1), 'Power Draw: 0.30 MW')
        self.assertEqual(surface.move('vertical', 1), 'Integrity: 100')

        state['table'] = item_b
        surface.sync(None)
        # First horizontal move after switching tables must include the fallback row header.
        self.assertEqual(surface.move('horizontal', 1), 'Power Draw, Selected: 0.80 MW')
        # Subsequent horizontal moves on the same row stay concise.
        self.assertEqual(surface.move('horizontal', 1), 'Delta: +0.50 MW')

    def test_gate_and_poll_dashboard_reset_review_axes_when_out_of_cockpit(self) -> None:
        import queue
        from elite_access.runtime.dashboard_helpers import DashboardHelpersMixin

        gate = DashboardKeyGate()
        gate.configure(in_game_blocked=True)
        # Subsequent axis configure without in_game_blocked must stay cleared while blocked.
        gate.configure(review_v_active=True, review_h_active=True, review_v_repeat=True, review_h_repeat=True)
        st = gate.status()
        self.assertFalse(st['review_v_active'])
        self.assertFalse(st['review_h_active'])
        self.assertFalse(st['line_reader_active'])

        calls: list[str] = []

        class Worker(DashboardHelpersMixin):
            def __init__(self) -> None:
                self.dashboard = SimpleNamespace(is_open=False, close=lambda **kw: None)
                self.dashboard_gate = SimpleNamespace(
                    status=lambda: {},
                    commands=queue.SimpleQueue(),
                    close_from_worker=lambda: None,
                )
                self.engine = SimpleNamespace(bump_dashboard_revision=lambda: None)
                self.stop = SimpleNamespace(is_set=lambda: False)
                self.state = {}
                self.in_cockpit = False

            def _is_in_game_cockpit(self) -> bool:
                return self.in_cockpit

            def _sync_review_cursor(self) -> None:
                calls.append('sync')

            def _reset_review_cursor(self) -> None:
                calls.append('reset')

        w = Worker()
        w._poll_dashboard()
        self.assertEqual(calls, ['reset'])
        w.in_cockpit = True
        w._poll_dashboard()
        self.assertEqual(calls, ['reset', 'sync'])

    def test_router_replace_active_surface_resets_and_clears_active_ref(self) -> None:
        resets: list[str] = []

        class _CountingSurface:
            def __init__(self, name: str, tag: str) -> None:
                self.name = name
                self._tag = tag

            def sync(self, _ctx) -> ReviewAxes:
                return ReviewAxes(vertical=True)

            def move(self, _axis: str, _step: int) -> str:
                return self._tag

            def reset(self) -> None:
                resets.append(self._tag)

        router = ReviewCursorRouter((_CountingSurface('s1', 'old'),))
        router.sync(None)
        self.assertEqual(router.active_surface_name, 's1')
        router.register(_CountingSurface('s1', 'new'))
        self.assertEqual(resets, ['old'])
        self.assertIsNone(router.active_surface_name)
        self.assertEqual(router.axes, ReviewAxes())
        router.sync(None)
        self.assertEqual(router.move('vertical', 1).text, 'new')


if __name__ == '__main__':
    unittest.main()
