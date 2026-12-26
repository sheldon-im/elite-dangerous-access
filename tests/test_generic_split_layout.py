"""Offline KO and EN regression tests for generic split-screen section headings,
aligned multi-column headers, sibling companion detail panes, list item counts,
and FocusManager list-container child-first focus descent.
"""
from __future__ import annotations

import struct
import unittest
from unittest.mock import Mock, patch

from elite_access.i18n import use_language
from native.current_menu_probe import BUILD_ID
from native.scaleform.focus_extract import _extract_focused_node_hit
from native.scaleform.focus_format import format_ui_focus
from native.scaleform.focus_manager import _read_focus_via_focus_manager
from native.scaleform.models import UIFocusSnapshot, UISessionCache


class _FakeMenu:
    def __init__(self, children_map: dict[int, list[dict]], texts_map: dict[int, str]):
        self._children = children_map
        self._texts = texts_map

    def children(self, node: dict):
        return self._children.get(node['address'], ())

    def text(self, node: dict):
        return self._texts[node['address']]


class _FakeGraph:
    def __init__(
        self,
        nodes: dict[int, dict],
        as3_map: dict[int, dict],
        children_map: dict[int, list[dict]],
        texts_map: dict[int, str],
        io=None,
    ):
        self.nodes = nodes
        self._as3 = as3_map
        self._as3_by_ptr = {obj['as3']: obj for obj in as3_map.values()}
        self.menu = _FakeMenu(children_map, texts_map)
        self.io = io
        self.base = 0x140000000

    def from_display(self, addr: int, slot: int):
        if addr not in self._as3:
            raise ValueError('no_as3')
        return self._as3[addr]

    def instance(self, ptr: int, slot: int):
        if ptr not in self._as3_by_ptr:
            raise ValueError('no_inst')
        return self._as3_by_ptr[ptr]

    def class_name(self, obj: dict):
        return obj['class']

    def value(self, obj: dict, name: str, kind: str):
        if name not in obj.get('values', {}):
            raise ValueError('missing')
        return obj['values'][name]

    def reference(self, obj: dict, name: str, *, text: bool = False):
        raise ValueError('missing_ref')


class _TreeBuilder:
    def __init__(self):
        self._next = 0x1000
        self.nodes: dict[int, dict] = {}
        self.objs: dict[int, dict] = {}
        self.children: dict[int, list[dict]] = {}
        self.texts: dict[int, str] = {}

    def container(
        self,
        parent: int | None,
        name: str | None = None,
        cls: str | None = None,
        *,
        visible: bool = True,
        values: dict | None = None,
    ) -> int:
        addr = self._next
        self._next += 0x10
        nd = {
            'address': addr,
            'owner_slot': addr,
            'name': name,
            'kind': 'container',
            'own_visible': visible,
            'parent': parent or 0,
            'bridge_index': 1 if cls else 0,
        }
        self.nodes[addr] = nd
        if parent is not None:
            self.children.setdefault(parent, []).append(nd)
        if cls:
            self.objs[addr] = {
                'as3': addr + 0x10000,
                'traits': addr + 0x20000,
                'owner_slot': addr,
                'display': addr,
                'instance_vtable_rva': 0x04ec3fe0,
                'class': cls,
                'own_visible': visible,
                'values': dict(values or {}),
            }
        return addr

    def label(self, parent: int, text: str, name: str | None = None) -> int:
        lbl = self.container(parent, name, 'core.components::Label')
        txt_addr = self._next
        self._next += 0x10
        tnd = {
            'address': txt_addr,
            'owner_slot': txt_addr,
            'name': '',
            'kind': 'text',
            'own_visible': True,
            'parent': lbl,
            'bridge_index': 0,
        }
        self.nodes[txt_addr] = tnd
        self.children.setdefault(lbl, []).append(tnd)
        self.texts[txt_addr] = text
        return lbl

    def build(self, io=None) -> _FakeGraph:
        return _FakeGraph(self.nodes, self.objs, self.children, self.texts, io=io)


def _ancestors_for(tree: _TreeBuilder, target_addr: int) -> tuple[tuple[dict, str | None], ...]:
    chain: list[tuple[dict, str | None]] = []
    cur = tree.nodes[target_addr]['parent']
    while cur:
        nd = tree.nodes[cur]
        obj = tree.objs.get(cur)
        chain.append((nd, obj['class'] if obj else None))
        cur = nd['parent']
    chain.reverse()
    return tuple(chain)


def _build_split_screen_fixture():
    """Build a synthetic unregistered split-screen app mirroring Scaleform anonymous wrappers."""
    b = _TreeBuilder()
    root = b.container(None, 'root1', 'StarportRosterLoungeApp')
    content = b.container(root, None, 'components::Content')
    outer_vbox = b.container(content, None, 'core.components::VBox')
    outer_vbox_body = b.container(outer_vbox, None, None)

    split_hbox = b.container(outer_vbox_body, None, 'core.components::HBox')
    split_skin = b.container(split_hbox, 'instance4', None)
    b.container(split_skin, None, 'core.skins::AbstractContainerSkin')
    split_content = b.container(split_hbox, None, None)

    # Left panel: 2-column header row + 2-column body row + lower board section with header & balance
    left_panel = b.container(split_content, 'leftPanel', 'core.components::VBox')
    left_body = b.container(left_panel, None, None)

    # 2-column header HBox (with anonymous skin + content holders)
    hdr_hbox = b.container(left_body, None, 'core.components::HBox')
    hdr_skin = b.container(hdr_hbox, 'instance13', None)
    b.container(hdr_skin, None, 'core.skins::AbstractContainerSkin')
    hdr_content = b.container(hdr_hbox, None, None)
    col0_hdr = b.container(hdr_content, None, 'core.components::VBox')
    b.label(col0_hdr, 'Standby')
    b.label(col0_hdr, 'Standby specialists remain at the station.', 'standbyDesc')
    col1_hdr = b.container(hdr_content, None, 'core.components::VBox')
    b.label(col1_hdr, 'Assigned')
    b.label(col1_hdr, 'Take 1 specialist aboard your ship.', 'assignedDesc')

    # 2-column body HBox (with VRule divider + StripedBox chrome fillers in col1)
    body_hbox = b.container(left_body, None, 'core.components::HBox')
    body_content = b.container(body_hbox, None, None)
    col0_box = b.container(body_content, 'standbyContainer', 'core.components::Canvas')
    standby_list = b.container(col0_box, 'standbyList', 'core.components::VMenu')
    standby_items = []
    for _ in range(3):
        it = b.container(standby_list, None, 'components::RosterSlotRenderer', values={'_enabled': True})
        b.label(it, 'Open Slot', 'descLabel')
        standby_items.append(it)
    b.container(body_content, None, 'core.components::VRule')
    col1_box = b.container(body_content, 'assignedContainer', 'core.components::Canvas')
    assigned_list = b.container(col1_box, 'assignedList', 'core.components::VMenu')
    assigned_item = b.container(assigned_list, None, 'components::RosterSlotRenderer', values={'_enabled': True})
    b.label(assigned_item, 'Seat Open', 'descLabel')
    b.container(assigned_list, None, 'components::StripedBox')
    b.container(assigned_list, None, 'components::StripedBox')

    # Lower section with direct preceding header HBox + Balance + 5-item HMenu
    board = b.container(left_body, 'applicantBoard', 'core.components::VBox')
    board_body = b.container(board, None, None)
    b.container(board_body, None, 'core.components::HRule')
    board_hdr = b.container(board_body, None, 'core.components::HBox')
    bh_left = b.container(board_hdr, None, 'core.components::VBox')
    b.label(bh_left, 'Candidate Board')
    b.label(bh_left, 'Recruit up to 3 specialists for your roster.', 'boardDesc')
    bh_right = b.container(board_hdr, None, 'core.components::VBox')
    b.label(bh_right, 'Balance')
    b.label(bh_right, '12,500,000 Cr', 'balanceField')
    board_list_wrap = b.container(board_body, 'candidateWrap', 'core.components::Canvas')
    cand_list = b.container(board_list_wrap, 'candidateList', 'core.components::HMenu')
    cand_items = []
    for cost, rank in (
        ('15,000 Cr', 'Harmless'),
        ('30,000 Cr', 'Mostly Harmless'),
        ('55,000 Cr', 'Novice'),
        ('90,000 Cr', 'Competent'),
        ('150,000 Cr', 'Expert'),
    ):
        it = b.container(cand_list, None, 'components::CandidateItemRenderer', values={'_enabled': True})
        b.label(it, cost, 'initialCost')
        b.label(it, rank, 'combatRank')
        cand_items.append(it)

    # Right companion panel (with Skin holder + content holder -> VDataPane -> Box + action button)
    right_panel = b.container(split_content, 'rightPanel', 'components::RightPanel')
    rp_skin = b.container(right_panel, 'instance56', None)
    b.container(rp_skin, None, 'elite.skins::PanelContainerSkin')
    b.container(rp_skin, 'rightBackground', 'core.components::RectangleShape')
    rp_content = b.container(right_panel, None, None)
    rp_info = b.container(rp_content, 'candidateInfo', 'core.components::VDataPane')
    rp_box = b.container(rp_info, None, 'core.components::Box', values={'_enabled': True})
    b.label(rp_box, 'Elena Rostova', 'candidateName')
    row_rank = b.container(rp_box, None, 'core.components::HBox')
    b.label(row_rank, 'Rank', 'rankLabel')
    b.label(row_rank, 'Harmless', 'rank')
    row_cut = b.container(rp_box, None, 'core.components::HBox')
    b.label(row_cut, 'Profit Share', 'wageCutLabel')
    b.label(row_cut, '2%', 'wageCut')
    row_cost = b.container(rp_box, None, 'core.components::HBox')
    b.label(row_cost, 'Hiring Cost', 'hiringCostLabel')
    b.label(row_cost, '15,000 Cr', 'hiringCost')
    # Bio intentionally includes the word 'slot' to verify anti-stale guard does NOT match 'Open Slot'.
    b.label(
        rp_box,
        'Former cargo scout looking for a steady slot aboard a long-range vessel.',
        'dialogue',
    )
    rp_btns = b.container(rp_content, 'actionButtons', 'core.components::VBox')
    hire_btn = b.container(rp_btns, 'hireBtn', 'core.components::Button', values={'_enabled': True})
    b.label(hire_btn, 'Recruit', 'labelField')

    # Footer Exit button outside both leftPanel and rightPanel
    exit_btn = b.container(outer_vbox_body, 'exitBtn', 'core.components::Button', values={'_enabled': True})
    b.label(exit_btn, 'Exit', 'labelField')

    return b, {
        'standby0': standby_items[0],
        'standby1': standby_items[1],
        'assigned0': assigned_item,
        'cand0': cand_items[0],
        'rp_box': rp_box,
        'hire_btn': hire_btn,
        'exit_btn': exit_btn,
    }


def _snap_from_hit(hit: dict) -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind='generic_ui',
        root_class='StarportRosterLoungeApp',
        screen_label='Starport Roster Lounge',
        section_name=hit['section_name'],
        section_label=hit['section_label'],
        popup_label=hit['popup_label'],
        control_name=hit['control_name'],
        control_class=hit['control_class'],
        texts=hit['texts'],
        description=hit['description'],
        focused_index=hit['focused_index'],
        list_count=hit.get('list_count'),
        enabled=hit['enabled'],
        gui_focus=5,
        reader_lines=tuple(hit.get('reader_lines') or ()),
    )


class GenericSplitScreenLayoutTests(unittest.TestCase):
    def test_split_screen_sections_companion_anti_stale_list_count_and_repeat_ko_and_en(self):
        tree, ids = _build_split_screen_fixture()
        graph = tree.build()

        def _extract(key: str, fidx: int | None, cache: UISessionCache) -> UIFocusSnapshot:
            addr = ids[key]
            nd = tree.nodes[addr]
            obj = tree.objs[addr]
            hit = _extract_focused_node_hit(
                graph, nd, obj, obj['class'],
                cache=cache, root_class='StarportRosterLoungeApp',
                section_name=None, section_label=None, popup_label=None,
                focused_index=fidx, ancestors=_ancestors_for(tree, addr),
            )
            self.assertIsNotNone(hit)
            return _snap_from_hit(hit)

        for lang, pos_1_3, pos_2_3, pos_1_1, pos_1_5, right_lbl, desc_pfx in (
            ('ko', '3개 중 1', '3개 중 2', '1개 중 1', '5개 중 1', '우측 패널', '설명: '),
            ('en', '1 of 3', '2 of 3', '1 of 1', '1 of 5', 'Right panel', 'Description: '),
        ):
            with self.subTest(lang=lang), use_language(lang):
                cache = UISessionCache()

                # 1. Column 0 (Standby): resolves aligned header, count=3, and rejects stale bio match.
                s_st0 = _extract('standby0', 0, cache)
                self.assertEqual(s_st0.section_label, 'Standby')
                self.assertEqual(s_st0.list_count, 3)
                self.assertEqual(s_st0.texts, ('Open Slot',))
                self.assertEqual(
                    format_ui_focus(s_st0),
                    f'Starport Roster Lounge, Standby, Open Slot, {pos_1_3}, {desc_pfx}Standby specialists remain at the station.',
                )

                # 2. Same section item 2: concise delta — no repeated section label or subtitle!
                s_st1 = _extract('standby1', 1, cache)
                self.assertEqual(format_ui_focus(s_st1, prev_obs=s_st0), f'Open Slot, {pos_2_3}')

                # 3. Column 1 (Assigned): switches section header to 'Assigned'; StripedBox chrome excluded -> count=1.
                s_as0 = _extract('assigned0', 0, cache)
                self.assertEqual(s_as0.section_label, 'Assigned')
                self.assertEqual(s_as0.list_count, 1)
                self.assertEqual(
                    format_ui_focus(s_as0, prev_obs=s_st1),
                    f'Assigned, Seat Open, {pos_1_1}, {desc_pfx}Take 1 specialist aboard your ship.',
                )

                # 4. Lower Candidate Board: direct vertical header + live companion rightPanel match + Balance in reader_lines.
                s_c0 = _extract('cand0', 0, cache)
                self.assertEqual(s_c0.section_label, 'Candidate Board')
                self.assertEqual(s_c0.list_count, 5)
                self.assertEqual(s_c0.texts, ('Elena Rostova', '15,000 Cr', 'Harmless', 'Profit Share: 2%'))
                self.assertEqual(
                    format_ui_focus(s_c0, prev_obs=s_as0),
                    f'Candidate Board, Elena Rostova, 15,000 Cr, Harmless, Profit Share: 2%, {pos_1_5}',
                )
                self.assertIn('Balance: 12,500,000 Cr', s_c0.reader_lines)
                self.assertTrue(any('Former cargo scout' in ln for ln in s_c0.reader_lines))
                # Full repeat appends remaining reader_lines without repeating the description twice.
                full_c0 = format_ui_focus(s_c0, full=True)
                self.assertIn('Balance: 12,500,000 Cr', full_c0)
                self.assertIn('Former cargo scout', full_c0)

                # 5. Inside RightPanel -> semantic split-pane announcement ('우측 패널' / 'Right panel').
                s_hire = _extract('hire_btn', None, cache)
                self.assertEqual(s_hire.section_label, right_lbl)
                self.assertEqual(format_ui_focus(s_hire, prev_obs=s_c0), f'{right_lbl}, Recruit')

                # 6. Multi-line Box inside RightPanel populates reader_lines for Left Alt + Up/Down.
                s_box = _extract('rp_box', None, cache)
                self.assertEqual(s_box.section_label, right_lbl)
                self.assertGreaterEqual(len(s_box.reader_lines), 4)

                # 7. Footer Exit button outside panels has no stale section label.
                s_exit = _extract('exit_btn', None, cache)
                self.assertIsNone(s_exit.section_label)
                self.assertEqual(format_ui_focus(s_exit, prev_obs=s_hire), 'Exit')

    def test_registered_root_is_not_altered_by_generic_layout_enrichment(self):
        tree, ids = _build_split_screen_fixture()
        graph = tree.build()
        addr = ids['cand0']
        hit = _extract_focused_node_hit(
            graph, tree.nodes[addr], tree.objs[addr], tree.objs[addr]['class'],
            cache=UISessionCache(), root_class='StationMenu2App',
            section_name=None, section_label=None, popup_label=None,
            focused_index=0, ancestors=_ancestors_for(tree, addr),
        )
        self.assertIsNotNone(hit)
        self.assertIsNone(hit['section_label'])
        self.assertIsNone(hit.get('list_count'))
        self.assertEqual(hit['texts'], ('15,000 Cr', 'Harmless'))

    def test_focus_manager_descends_into_focused_list_child_before_extracting_outer_vmenu(self):
        b = _TreeBuilder()
        root = b.container(None, 'root1', 'StarportRosterLoungeApp', values={'isOpen': True, 'isClosing': False})
        vmenu = b.container(
            root, 'assignedList', 'core.components::VMenu',
            values={'_isFocused': True, '_isChildFocused': True, '_focusedIndex': 0},
        )
        child = b.container(
            vmenu, None, 'components::RosterSlotRenderer',
            values={'_isFocused': True, '_enabled': True},
        )
        b.label(child, 'Seat Open', 'descLabel')

        fm_it = 0x7777
        fm_inst = 0x8000
        io = Mock()
        io.session = Mock(supports_read_batch=True, build_id=BUILD_ID)
        io.read_many = Mock(return_value=[
            struct.pack('<Q', fm_inst),
            struct.pack('<Q', fm_it),
            struct.pack('<Q', b.objs[vmenu]['as3']),
        ])
        graph = b.build(io=io)
        fm_entry = {
            'fm_cls': 0x7000,
            'fm_cls_slot': 0x7008,
            'inst_offset': 0x10,
            'fm_inst': fm_inst,
            'fm_inst_slot': 0x7010,
            'fm_it': fm_it,
            'cf_offset': 0x58,
            'root_display': root,
        }
        chain = {'root': hex(root), 'holder': hex(0x9000)}
        with patch('native.scaleform.focus_manager._resolve_focus_manager_for_root', return_value=fm_entry), \
             patch('native.scaleform.focus_manager._resolve_ancestors_fast', return_value=(((b.nodes[root], 'StarportRosterLoungeApp'),), None, None, None, None)):
            hit = _read_focus_via_focus_manager(
                graph, chain=chain, root=b.objs[root], root_class='StarportRosterLoungeApp', cache=UISessionCache(),
            )
        self.assertIsNotNone(hit)
        self.assertEqual(hit['control_class'], 'components::RosterSlotRenderer')
        self.assertEqual(hit['focused_index'], 0)
        self.assertEqual(hit['texts'], ('Seat Open',))

    def test_focus_manager_fire_group_selector_delegates_to_fire_group_row_ko_and_en(self):
        # Regression: FocusManager._currentFocus on FireGroupSelector (with either no boolean
        # focus slot or _inFocus=True) must delegate to FireGroupRow's check_fire_group_row_focus,
        # never reading bare '1'/'2' or weapon name alone without group and state.
        for sel_values in ({'_currentState': 1}, {'_inFocus': True, '_currentState': 1}):
            b = _TreeBuilder()
            root = b.container(None, 'root1', 'CockpitInternalPanelApp', values={'isOpen': True, 'isClosing': False})
            panel = b.container(root, 'fireGroupManagementPanel', 'components.fireGroups::FireGroupManagementPanel')
            row = b.container(panel, None, 'components.fireGroups::FireGroupRow')
            b.label(row, 'Burst Laser', 'moduleName')
            cell0 = b.container(row, None, 'components.fireGroups::FireGroupSelector', values=sel_values)
            b.container(cell0, 'focusIndicator', None, visible=True)
            b.label(cell0, '1')
            cell1 = b.container(row, None, 'components.fireGroups::FireGroupSelector', values={'_currentState': 0})
            b.container(cell1, 'focusIndicator', None, visible=False)

            fm_it = 0x7777
            fm_inst = 0x8000
            ancs = (
                (b.nodes[root], 'CockpitInternalPanelApp'),
                (b.nodes[panel], 'components.fireGroups::FireGroupManagementPanel'),
                (b.nodes[row], 'components.fireGroups::FireGroupRow'),
            )
            fm_entry = {
                'fm_cls': 0x7000, 'fm_cls_slot': 0x7008, 'inst_offset': 0x10,
                'fm_inst': fm_inst, 'fm_inst_slot': 0x7010, 'fm_it': fm_it,
                'cf_offset': 0x58, 'root_display': root,
            }
            for lang, exp_group, exp_state in (('ko', '그룹 A', '1차 발사'), ('en', 'group A', 'primary fire')):
                with self.subTest(sel_values=sel_values, lang=lang), use_language(lang):
                    io = Mock()
                    io.session = Mock(supports_read_batch=True, build_id=BUILD_ID)
                    io.read_many = Mock(side_effect=[
                        [
                            struct.pack('<Q', fm_inst),
                            struct.pack('<Q', fm_it),
                            struct.pack('<Q', b.objs[cell0]['as3']),
                        ],
                        RuntimeError('synthetic_no_raw_batch'),
                    ])
                    graph = b.build(io=io)
                    with patch('native.scaleform.focus_manager._resolve_focus_manager_for_root', return_value=fm_entry), \
                         patch('native.scaleform.focus_manager._resolve_ancestors_fast', return_value=(ancs, 'fireGroupManagementPanel', 'Fire Groups', None, 0)):
                        hit = _read_focus_via_focus_manager(
                            graph,
                            chain={'root': hex(root), 'holder': hex(0x9000)},
                            root=b.objs[root],
                            root_class='CockpitInternalPanelApp',
                            cache=UISessionCache(),
                        )
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit['control_name'], 'fire_group_col_0')
                    self.assertEqual(hit['control_class'], 'components.fireGroups::FireGroupSelector')
                    self.assertEqual(hit['texts'], ('Burst Laser', exp_group, exp_state))

    def test_focus_manager_slotless_fallback_never_hijacks_registered_roots(self):
        b = _TreeBuilder()
        root = b.container(None, 'root1', 'CockpitInternalPanelApp', values={'isOpen': True, 'isClosing': False})
        item = b.container(root, None, 'components::CustomSelector', values={'_enabled': True})
        b.label(item, 'Raw Cell')
        fm_it = 0x7777
        fm_inst = 0x8000
        io = Mock()
        io.session = Mock(supports_read_batch=True, build_id=BUILD_ID)
        io.read_many = Mock(return_value=[
            struct.pack('<Q', fm_inst),
            struct.pack('<Q', fm_it),
            struct.pack('<Q', b.objs[item]['as3']),
        ])
        graph = b.build(io=io)
        fm_entry = {
            'fm_cls': 0x7000, 'fm_cls_slot': 0x7008, 'inst_offset': 0x10,
            'fm_inst': fm_inst, 'fm_inst_slot': 0x7010, 'fm_it': fm_it,
            'cf_offset': 0x58, 'root_display': root,
        }
        with patch('native.scaleform.focus_manager._resolve_focus_manager_for_root', return_value=fm_entry), \
             patch('native.scaleform.focus_manager._resolve_ancestors_fast', return_value=(((b.nodes[root], 'CockpitInternalPanelApp'),), None, None, None, None)):
            hit = _read_focus_via_focus_manager(
                graph,
                chain={'root': hex(root), 'holder': hex(0x9000)},
                root=b.objs[root],
                root_class='CockpitInternalPanelApp',
                cache=UISessionCache(),
            )
        self.assertIsNone(hit)

    def test_section_cache_does_not_collide_for_siblings_under_shared_vbox_or_hbox(self):
        # Round 2 MUST regression: non-list VBox/HBox sibling controls navigated within the
        # 1.5s section cache TTL must keep distinct section_name/section_label values so
        # format_ui_focus announces each section transition instead of suppressing it.
        b = _TreeBuilder()
        root = b.container(None, 'root1', 'UnregisteredSplitApp')
        vbox = b.container(root, 'mainVBox', 'core.components::VBox')
        hdr_a = b.container(vbox, 'headerA', 'core.components::Box')
        b.label(hdr_a, 'Standby')
        btn_a = b.container(vbox, 'btnA', 'core.components::Button', values={'_isFocused': True})
        b.label(btn_a, 'Slot A')
        hdr_b = b.container(vbox, 'headerB', 'core.components::Box')
        b.label(hdr_b, 'Active')
        btn_b = b.container(vbox, 'btnB', 'core.components::Button', values={'_isFocused': True})
        b.label(btn_b, 'Slot B')

        # Multi-column HBox with aligned header/body rows.
        hdr_row = b.container(root, 'hdrRow', 'core.components::HBox')
        hc0 = b.container(hdr_row, None, 'core.components::Box')
        b.label(hc0, 'Left Column')
        hc1 = b.container(hdr_row, None, 'core.components::Box')
        b.label(hc1, 'Right Column')
        body_row = b.container(root, 'bodyRow', 'core.components::HBox')
        bc0 = b.container(body_row, 'colBtn0', 'core.components::Button', values={'_isFocused': True})
        b.label(bc0, 'Item L')
        bc1 = b.container(body_row, 'colBtn1', 'core.components::Button', values={'_isFocused': True})
        b.label(bc1, 'Item R')

        graph = b.build()
        cache = UISessionCache()
        vbox_ancs = ((b.nodes[root], 'UnregisteredSplitApp'), (b.nodes[vbox], 'core.components::VBox'))
        hbox_ancs = ((b.nodes[root], 'UnregisteredSplitApp'), (b.nodes[body_row], 'core.components::HBox'))

        hit_a = _extract_focused_node_hit(
            graph, b.nodes[btn_a], b.objs[btn_a], 'core.components::Button',
            cache=cache, root_class='UnregisteredSplitApp', ancestors=vbox_ancs,
        )
        hit_b = _extract_focused_node_hit(
            graph, b.nodes[btn_b], b.objs[btn_b], 'core.components::Button',
            cache=cache, root_class='UnregisteredSplitApp', ancestors=vbox_ancs,
        )
        self.assertEqual(hit_a['section_label'], 'Standby')
        self.assertEqual(hit_b['section_label'], 'Active')
        self.assertNotEqual(hit_a['section_name'], hit_b['section_name'])

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                snap_a = UIFocusSnapshot(
                    screen_kind='generic_ui', root_class='UnregisteredSplitApp',
                    screen_label='Unregistered Split',
                    section_name=hit_a['section_name'], section_label=hit_a['section_label'],
                    popup_label=None, control_name='btnA', control_class='core.components::Button',
                    texts=hit_a['texts'],
                )
                snap_b = UIFocusSnapshot(
                    screen_kind='generic_ui', root_class='UnregisteredSplitApp',
                    screen_label='Unregistered Split',
                    section_name=hit_b['section_name'], section_label=hit_b['section_label'],
                    popup_label=None, control_name='btnB', control_class='core.components::Button',
                    texts=hit_b['texts'],
                )
                self.assertIn('Active', format_ui_focus(snap_b, prev_obs=snap_a))

        hit_l = _extract_focused_node_hit(
            graph, b.nodes[bc0], b.objs[bc0], 'core.components::Button',
            cache=cache, root_class='UnregisteredSplitApp', ancestors=hbox_ancs,
        )
        hit_r = _extract_focused_node_hit(
            graph, b.nodes[bc1], b.objs[bc1], 'core.components::Button',
            cache=cache, root_class='UnregisteredSplitApp', ancestors=hbox_ancs,
        )
        self.assertEqual(hit_l['section_label'], 'Left Column')
        self.assertEqual(hit_r['section_label'], 'Right Column')
        self.assertNotEqual(hit_l['section_name'], hit_r['section_name'])

    def test_companion_panel_rejects_action_bar_only_pane(self):
        # Round 2 FOLLOW-UP regression: a companion pane whose only visible children are
        # action-button bars must return no companion texts instead of falling back to comp_node.
        b = _TreeBuilder()
        root = b.container(None, 'root1', 'UnregisteredSplitApp')
        hbox = b.container(root, 'split', 'core.components::HBox')
        vlist = b.container(hbox, 'items', 'core.components::VMenu')
        row0 = b.container(vlist, 'row0', 'components::RosterItemRenderer', values={'_isFocused': True})
        b.label(row0, 'Hire')
        comp = b.container(hbox, 'rightPanel', 'components::RightPanel')
        bar = b.container(comp, 'buttonBar', 'core.components::HBox')
        hire_btn = b.container(bar, 'hireBtn', 'core.components::Button')
        b.label(hire_btn, 'Hire')

        graph = b.build()
        ancs = (
            (b.nodes[root], 'UnregisteredSplitApp'),
            (b.nodes[hbox], 'core.components::HBox'),
            (b.nodes[vlist], 'core.components::VMenu'),
        )
        hit = _extract_focused_node_hit(
            graph, b.nodes[row0], b.objs[row0], 'components::RosterItemRenderer',
            cache=UISessionCache(), root_class='UnregisteredSplitApp', ancestors=ancs,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Hire',))
        self.assertEqual(hit['reader_lines'], ())

    def test_unregistered_popup_extracts_title_and_body_without_bleeding_section(self):
        b = _TreeBuilder()
        root = b.container(None, 'root1', 'UnregisteredStationSubApp')
        bg_hdr = b.container(root, 'bgHdr', 'core.components::Box')
        b.label(bg_hdr, 'Background Section')
        popup = b.container(root, 'hirePopup', 'components.popups::HireConfirmationPopup')
        b.label(popup, 'Confirm Hire', 'titleField')
        body_box = b.container(popup, 'bodyBox', 'core.components::VBox')
        b.label(body_box, 'This pilot will join your active crew roster.')
        actions = b.container(popup, 'buttonBar', 'core.components::HBox')
        ok_btn = b.container(actions, 'okBtn', 'core.components::Button', values={'_isFocused': True})
        b.label(ok_btn, 'Confirm')

        graph = b.build()
        ancs = (
            (b.nodes[root], 'UnregisteredStationSubApp'),
            (b.nodes[popup], 'components.popups::HireConfirmationPopup'),
            (b.nodes[actions], 'core.components::HBox'),
        )
        hit = _extract_focused_node_hit(
            graph, b.nodes[ok_btn], b.objs[ok_btn], 'core.components::Button',
            cache=UISessionCache(), root_class='UnregisteredStationSubApp', ancestors=ancs,
        )
        self.assertEqual(hit['popup_label'], 'Confirm Hire')
        self.assertIsNone(hit['section_label'])
        self.assertEqual(hit['description'], 'This pilot will join your active crew roster.')
        self.assertIn('This pilot will join your active crew roster.', hit['reader_lines'])

        # Fallback title humanization when popup has no named title field.
        b2 = _TreeBuilder()
        r2 = b2.container(None, 'r2', 'UnregisteredStationSubApp')
        p2 = b2.container(r2, 'p2', 'components.popups::HireConfirmationPopup')
        ok2 = b2.container(p2, 'ok2', 'core.components::Button', values={'_isFocused': True})
        b2.label(ok2, 'Accept')
        hit2 = _extract_focused_node_hit(
            b2.build(), b2.nodes[ok2], b2.objs[ok2], 'core.components::Button',
            cache=UISessionCache(), root_class='UnregisteredStationSubApp',
            ancestors=((b2.nodes[r2], 'UnregisteredStationSubApp'), (b2.nodes[p2], 'components.popups::HireConfirmationPopup')),
        )
        self.assertEqual(hit2['popup_label'], 'Hire Confirmation')

        for lang, expected_desc in (
            ('ko', '설명: This pilot will join your active crew roster.'),
            ('en', 'Description: This pilot will join your active crew roster.'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                snap = UIFocusSnapshot(
                    screen_kind='generic_ui', root_class='UnregisteredStationSubApp',
                    screen_label='Unregistered Station Sub',
                    section_name=hit['section_name'], section_label=hit['section_label'],
                    popup_label=hit['popup_label'], control_name='okBtn',
                    control_class='core.components::Button',
                    texts=hit['texts'], description=hit['description'],
                    reader_lines=hit['reader_lines'],
                )
                spoken = format_ui_focus(snap)
                self.assertIn('Confirm Hire', spoken)
                self.assertNotIn('Background Section', spoken)
                self.assertIn(expected_desc, spoken)


if __name__ == '__main__':
    unittest.main()
