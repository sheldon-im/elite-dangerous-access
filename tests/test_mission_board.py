"""Mission Board: rows with their reward, and the open mission read line by line from anywhere on its page."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from elite_access.i18n import use_language
from elite_access.line_reader import LineReader
from native.scaleform.focus_extract import _extract_focused_node_hit
from native.scaleform.focus_format import _clean_text_token, format_ui_focus
from native.scaleform.models import UIFocusSnapshot, UISessionCache
from native.scaleform.screens import mission_board
from scaleform_tree import Tree

ITEMS = 'components.NewMissionBoard.components.MissionInformationItemRenderers::'


class _Board(Tree):
    def __init__(self, title='Deliver 3 units of Basic Medicines', objectives=('Take it to Matet.',),
                 details=(('Reward', '19,328 Cr'), ('Cargo', 'Basic Medicines (3)')), rewards=('Financial', '19,328 Cr'),
                 more_rewards=(), shown=True, left='6d 23h 54min'):
        super().__init__()
        self.title = self.text(None, title)
        folders = [
            self.folder('OBJECTIVE', [self.part(None, [self.text(None, o)], ITEMS + 'MissionObjective') for o in objectives],
                        missionTitleContainer=self.title, infoTitleContainer='Threat level', infoDescContainer='0',
                        timeTitleContainer='Time Left', timeDescContainer=left),
            self.folder('LOCATION', [self.pair('System', 'Matet')]),
            *([self.folder('Details', [self.pair(*d) for d in details])] if details else []),
        ]
        items = [self.part(None, [self.text(None, t) for t in (*r, '+')], 'x::MissionDetailsRewardItem')
                 for r in ((rewards,) if rewards else ()) + tuple(more_rewards)]
        box = self.part(None, [self.part(None, [self.text(None, 'Reward Options')]), self.part(None, items)],
                        'x::MissionDetailsRewardContainer')
        self.briefing = self.part(None, [*folders, box], 'core.components::Box', _isFocused=True)
        self.details = self.part(None, [self.briefing], 'components.NewMissionBoard.panels::MissionDetailsPanel', shown)
        self.accept = self.part(None, [self.text(None, 'Accept Mission')], 'core.components::Button', _isFocused=True)
        self.board = self.part(None, [self.details, self.accept], 'components.NewMissionBoard::MissionBoardSelection',
                               missionDetails=self.details)

    def pair(self, label, value):
        return self.part(None, [self.text(None, label), self.text(None, value)], ITEMS + 'MissionInfoIconLabel')

    def folder(self, kind, items, **fields):
        parts = {'typeNameContainer': kind, **fields}
        parts = {k: self.part(None, [v if isinstance(v, dict) else self.text(None, v)]) for k, v in parts.items()}
        # The page draws all labels before the values.
        drawn = [*parts.values(), self.part(None, items)]
        return self.part(None, drawn, 'components.NewMissionBoard.components::MissionInformationFolder', **parts)

    def hit(self, node, *between, cache=None):
        chain = [(n, self.objects[n['address']]['class']) for n in (self.board, *between)]
        obj = self.objects[node['address']]
        return _extract_focused_node_hit(self, node, obj, obj['class'], cache=cache, root_class='MissionBoardApp',
                                         ancestors=tuple(chain))


class MissionBoardTests(unittest.TestCase):
    def setUp(self):
        lang = use_language('en')
        lang.__enter__()
        self.addCleanup(lang.__exit__, None, None, None)

    def test_the_whole_mission_is_there_from_the_accept_button(self):
        board = _Board()
        hit = board.hit(board.accept)
        self.assertEqual(hit['texts'], ('Accept Mission',))
        self.assertEqual(hit['reader_lines'], (
            'Deliver 3 units of Basic Medicines', 'Take it to Matet.', 'Threat level: 0', 'Time Left: 6d 23h 54min',
            'System: Matet', 'Reward: 19,328 Cr', 'Cargo: Basic Medicines (3)'))

    def test_the_briefing_says_each_label_with_its_value(self):
        board = _Board()
        self.assertEqual(board.hit(board.briefing, board.details)['texts'][:4], (
            'Deliver 3 units of Basic Medicines', 'Take it to Matet', 'Threat level: 0', 'Time Left: 6d 23h 54min'))

    def test_rewards_missing_from_the_details_are_added(self):
        def last(**kwargs):
            board = _Board(details=(), **kwargs)
            return board.hit(board.accept)['reader_lines'][5 - 1:]

        self.assertEqual(last(rewards=()), ('System: Matet', 'No reward shown'))
        self.assertEqual(last(), ('System: Matet', 'Reward: Financial 19,328 Cr'))
        self.assertEqual(last(more_rewards=(('Materials', '3 Iron'),)), (
            'System: Matet', 'Reward 1: Financial 19,328 Cr', 'Reward 2: Materials 3 Iron'))

    def test_a_hidden_mission_page_gives_no_lines(self):
        board = _Board(shown=False)
        self.assertEqual(board.hit(board.accept)['reader_lines'], ())

    def test_another_mission_is_read_again_after_the_list(self):
        board, cache = _Board(), UISessionCache(1)
        row = board.part(None, [board.text(None, 'A mission')], 'x::MissionListButton', _isFocused=True)
        now = [100.0]
        with mock.patch.object(mission_board.time, 'monotonic', lambda: now[0]):
            def title():
                return board.hit(board.accept, cache=cache)['reader_lines'][0]

            first = title()
            board.texts[board.title['address']] = 'Second'
            self.assertEqual(title(), first)
            now[0] += 1.1  # not settled yet, so it is read again
            self.assertEqual(title(), 'Second')
            now[0] += 1.1
            title()
            board.texts[board.title['address']] = 'Third'
            now[0] += 5
            self.assertEqual(title(), 'Second')
            self.assertEqual(board.hit(row, cache=cache)['reader_lines'], ())
            self.assertEqual(title(), 'Third')

    def test_a_row_says_its_reward(self):
        tree = _Board()
        deep = [tree.part(None) for _ in range(50)]  # the reward is drawn last, after many icons
        reward = tree.part(None, [tree.text(None, '62,347 Cr')], 'x::MissionListButtonRewardBox')
        skin = tree.part(None, [*(tree.text('labelField', t) for t in ('Mine 7 Units of Cobalt', 'Destination', 'Dromi')),
                                *deep, reward], 'x::MissionListButtonSkin')
        row = tree.part(None, [skin], 'x::MissionListButton', _isFocused=True)
        self.assertEqual(tree.hit(row)['texts'], ('Mine 7 Units of Cobalt', 'Destination Dromi', '62,347 Cr'))

    def test_the_mission_giver_reads_labels_before_values(self):
        for influence in ('100%: Influence', 'Influence: 100%'):
            self.assertEqual(
                mission_board.contact_texts(('Faction', 'Elden Henry', 'Hello.', 'Faction reputation', 'Cordial', influence)),
                ('Faction', 'Elden Henry', 'Hello.', 'Faction reputation: Cordial', 'Influence: 100%'))
        self.assertEqual(_clean_text_token('[quoteLeft]Hello, Commander. [quoteRight]'), 'Hello, Commander.')

    def test_filters_say_one_number_unless_something_is_filtered_out(self):
        def say(*texts):
            snap = UIFocusSnapshot(
                screen_kind='station_service', root_class='MissionBoardApp', screen_label='Mission Board',
                section_name=None, section_label=None, popup_label=None, control_name=None,
                control_class='x::MissionCategoryButton', texts=texts)
            return format_ui_focus(snap, prev_obs=snap)

        self.assertEqual(say('All', '55', '/55'), 'All, 55')
        self.assertEqual(say('Combat', '3', '/10'), 'Combat, 3 of 10')
        self.assertEqual(say('Mission board loading'), 'Mission board loading')

    def test_a_ticking_value_keeps_the_place_and_another_mission_starts_over(self):
        reader = LineReader()
        reader.set_text(('Mission', 'Time Left: 5min', 'System: Matet'))
        self.assertEqual([reader.move(1), reader.move(1)], ['Mission', 'Time Left: 5min'])
        reader.set_text(('Mission', 'Time Left: 4min', 'System: Matet'))
        self.assertEqual(reader.move(1), 'System: Matet')
        reader.set_text(('Other', 'Time Left: 4min', 'System: Orna'))
        self.assertEqual(reader.move(1), 'Other')


if __name__ == '__main__':
    unittest.main()
