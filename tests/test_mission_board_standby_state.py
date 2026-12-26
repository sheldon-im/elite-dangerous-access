"""Offline regression tests for MissionBoardApp 'Stand by' wait state (#24)."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from elite_access.i18n import use_language
from elite_access.ui.transitions import TransitionsMixin
from native.scaleform.focus_format import format_ui_focus
from native.scaleform.models import UIFocusSnapshot
from native.scaleform.screens.missions_and_codex import _peek_mission_board_context
from native.ui_root.formatters import enrich_focus_text_from_ui_root


class _FakeMenu:
    def __init__(self, children_map: dict[int, list[dict]], text_map: dict[int, str]) -> None:
        self._children = children_map
        self._texts = text_map

    def children(self, node: dict) -> list[dict]:
        return list(self._children.get(node['address'], ()))

    def text(self, node: dict) -> str | None:
        return self._texts.get(node['address'])


class _FakeGraph:
    def __init__(
        self,
        objs: dict[int, dict],
        children_map: dict[int, list[dict]],
        text_map: dict[int, str],
        values: dict[tuple[int, str], object],
    ) -> None:
        self._objs = objs
        self.menu = _FakeMenu(children_map, text_map)
        self._values = values

    def from_display(self, addr: int, _owner_slot: object = None) -> dict | None:
        return self._objs.get(addr)

    def value(self, item: dict, name: str, _kind: str) -> object:
        return self._values.get((item['address'], name))


def _node(addr: int, name: str, *, kind: str = 'container', visible: bool = True) -> dict:
    return {'address': addr, 'name': name, 'kind': kind, 'owner_slot': 1, 'own_visible': visible}


def _snap(
    texts: tuple[str, ...],
    *,
    control_name: str = 'all',
    control_class: str = 'MissionCategoryButton',
    focused_index: int = 0,
    is_wait_state: bool = False,
) -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind='station_service',
        root_class='MissionBoardApp',
        screen_label='Mission Board',
        section_name=None,
        section_label=None,
        popup_label=None,
        control_name=control_name,
        control_class=control_class,
        texts=texts,
        description=None,
        focused_index=focused_index,
        enabled=True,
        validated=True,
        is_wait_state=is_wait_state,
    )


def _fake_ui_root() -> SimpleNamespace:
    mb = SimpleNamespace(
        missions_progress='2/20',
        complete_available=0,
        depot_available=0,
        cargo_capacity='',
        jump_range_text='',
        categories=(SimpleNamespace(title='All', current_available=40, max_available=40),),
    )
    return SimpleNamespace(mission_board=mb)


class MissionBoardStandbyStateTests(unittest.TestCase):
    def test_stuck_wait_state_announces_native_stand_by_instead_of_zero_placeholder(self) -> None:
        content = _node(0x10, 'content')
        wait_box = _node(0x11, 'waitContainer')
        stand_by = _node(0x12, 'waitLabel', kind='text')
        panel = _node(0x20, 'newMissionsPanel')
        btn = _node(0x30, 'all')
        graph = _FakeGraph(
            objs={0x10: {'address': 0x10, 'owner_slot': 1}},
            children_map={
                0x10: [panel, wait_box],
                0x11: [stand_by],
                0x20: [btn],
            },
            text_map={0x12: 'Stand by'},
            values={(0x10, '_inWaitState'): True},
        )
        ancestors = ((content, 'components::Content'), (panel, 'components.NewMissionBoard::MissionBoardSelection'))
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                texts, desc = _peek_mission_board_context(
                    graph, btn, 'MissionCategoryButton', ancestors, ('All', '0', '/0'), 'Active missions 2/20', None,
                )
                self.assertEqual(texts, ('Stand by',))
                self.assertIsNone(desc)
                spoken = format_ui_focus(_snap(texts))
                self.assertIn('Stand by', spoken)
                self.assertNotIn('/0', spoken)

    def test_stuck_wait_state_without_text_node_uses_bilingual_fallback(self) -> None:
        content = _node(0x10, 'content')
        btn = _node(0x30, 'all')
        graph = _FakeGraph(
            objs={0x10: {'address': 0x10, 'owner_slot': 1}},
            children_map={0x10: []},
            text_map={},
            values={(0x10, '_inWaitState'): True},
        )
        ancestors = ((content, 'components::Content'),)
        with use_language('ko'):
            texts_ko, _ = _peek_mission_board_context(
                graph, btn, 'MissionCategoryButton', ancestors, ('All', '0', '/0'), None, None,
            )
            self.assertEqual(texts_ko, ('임무 게시판 불러오는 중',))
        with use_language('en'):
            texts_en, _ = _peek_mission_board_context(
                graph, btn, 'MissionCategoryButton', ancestors, ('All', '0', '/0'), None, None,
            )
            self.assertEqual(texts_en, ('Mission board loading',))

    def test_genuinely_empty_board_keeps_zero_counts(self) -> None:
        content = _node(0x10, 'content')
        btn = _node(0x30, 'all')
        graph = _FakeGraph(
            objs={0x10: {'address': 0x10, 'owner_slot': 1}},
            children_map={0x10: []},
            text_map={},
            values={(0x10, '_inWaitState'): False},
        )
        ancestors = ((content, 'components::Content'),)
        texts, desc = _peek_mission_board_context(
            graph, btn, 'MissionCategoryButton', ancestors, ('All', '0', '/0'), 'Empty', None,
        )
        self.assertEqual(texts, ('All', '0', '/0'))
        self.assertEqual(desc, 'Empty')

    def test_recovery_from_stand_by_triggers_intra_screen_refresh(self) -> None:
        prev = _snap(('Stand by',))
        cur = _snap(('All', '40', '/40'))
        self.assertTrue(
            TransitionsMixin._needs_intra_screen_ui_root_refresh(
                'MissionBoardApp', cur, prev, None, elapsed_since_poll=0.0,
            )
        )

    def test_staying_in_wait_state_suppresses_pre_refresh_even_when_focus_moves(self) -> None:
        prev = _snap(('Stand by',), control_name='all', focused_index=0, is_wait_state=True)
        cur = _snap(('Stand by',), control_name='transport', focused_index=1, is_wait_state=True)
        self.assertFalse(
            TransitionsMixin._needs_intra_screen_ui_root_refresh(
                'MissionBoardApp', cur, prev, None, elapsed_since_poll=1.0,
            )
        )

    def test_localized_wait_flag_controls_refresh_and_recovery_summary(self) -> None:
        prev_wait = _snap(('Bitte warten',), control_name='all', focused_index=0, is_wait_state=True)
        still_wait = _snap(('Bitte warten',), control_name='combat', focused_index=1, is_wait_state=True)
        recovered = _snap(('Alle', '40', '/40'), control_name='all', focused_index=0, is_wait_state=False)
        self.assertNotEqual(prev_wait.signature, _snap(('Bitte warten',), control_name='all', focused_index=0, is_wait_state=False).signature)
        self.assertTrue(prev_wait.to_record()['is_wait_state'])
        self.assertFalse(
            TransitionsMixin._needs_intra_screen_ui_root_refresh(
                'MissionBoardApp', still_wait, prev_wait, None, elapsed_since_poll=1.0,
            )
        )
        self.assertTrue(
            TransitionsMixin._needs_intra_screen_ui_root_refresh(
                'MissionBoardApp', recovered, prev_wait, None, elapsed_since_poll=0.0,
            )
        )
        ui_root = _fake_ui_root()
        for lang, expected in (('ko', '진행 임무 2/20'), ('en', 'Active missions 2/20')):
            with self.subTest(lang=lang), use_language(lang):
                enriched = enrich_focus_text_from_ui_root(
                    recovered, ui_root, 'Alle 40 /40', prev_obs=prev_wait, lang=lang,
                )
                self.assertIn(expected, enriched)

    def test_enrich_suppresses_summary_on_wait_entry_and_appends_on_recovery(self) -> None:
        ui_root = _fake_ui_root()
        wait_snap = _snap(('Stand by',), is_wait_state=True)
        loaded_snap = _snap(('All', '40', '/40'), is_wait_state=False)
        for lang, expected in (('ko', '진행 임무 2/20'), ('en', 'Active missions 2/20')):
            with self.subTest(lang=lang), use_language(lang):
                on_entry = enrich_focus_text_from_ui_root(
                    wait_snap, ui_root, 'Stand by', prev_obs=None, lang=lang,
                )
                self.assertEqual(on_entry, 'Stand by')
                on_recover = enrich_focus_text_from_ui_root(
                    loaded_snap, ui_root, 'All 40 /40', prev_obs=wait_snap, lang=lang,
                )
                self.assertIn(expected, on_recover)

    def test_goods_to_hand_in_are_said_first(self) -> None:
        ui_root, loaded = _fake_ui_root(), _snap(('All', '56', '/56'), is_wait_state=False)
        for depot, expected in ((1, 'Mission Depot, 1. All, 56. Active missions 2/20'), (0, 'All, 56. Active missions 2/20')):
            ui_root.mission_board.depot_available = depot
            with self.subTest(depot=depot), use_language('en'):
                said = enrich_focus_text_from_ui_root(loaded, ui_root, 'All, 56', prev_obs=None, lang='en')
                self.assertTrue(said.startswith(expected), said)
                self.assertEqual(said.count('Depot'), depot)

    def test_wait_overlay_prefers_reverse_zorder_wait_container_and_skips_non_containers(self) -> None:
        content = _node(0x10, 'content')
        bg_chrome = _node(0x11, 'headerChrome')
        bg_label = _node(0x12, 'headerLabel', kind='text')
        wait_box = _node(0x13, 'waitOverlay')
        wait_label = _node(0x14, 'waitLabel', kind='text')
        top_shape = _node(0x15, 'topBackdrop', kind='shape')
        btn = _node(0x30, 'all')

        children_calls: list[int] = []

        class _TrackingMenu(_FakeMenu):
            def children(self, node: dict) -> list[dict]:
                children_calls.append(node['address'])
                return super().children(node)

        graph = _FakeGraph(
            objs={0x10: {'address': 0x10, 'owner_slot': 1}},
            children_map={
                0x10: [bg_chrome, wait_box, top_shape],
                0x11: [bg_label],
                0x13: [wait_label],
                0x15: [_node(0x16, 'ignoredShapeText', kind='text')],
            },
            text_map={0x12: 'Station Header', 0x14: 'Stand by', 0x16: 'Should Ignore'},
            values={(0x10, '_inWaitState'): True},
        )
        graph.menu = _TrackingMenu(graph.menu._children, graph.menu._texts)
        ancestors = ((content, 'components::Content'),)
        texts, desc = _peek_mission_board_context(
            graph, btn, 'MissionCategoryButton', ancestors, ('All', '0', '/0'), 'Empty', None,
        )
        self.assertEqual(texts, ('Stand by',))
        self.assertIsNone(desc)
        self.assertNotIn(0x15, children_calls)


if __name__ == '__main__':
    unittest.main()
