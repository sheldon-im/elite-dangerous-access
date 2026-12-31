"""Offline unit tests for Odyssey Scaleform markers, boarding, dialogue, StationContact tab, and UIRootHub views."""
from __future__ import annotations

import unittest

from native.hubs.scaleform.hud.humanoid_markers import extract_humanoid_markers_from_root
from native.hubs.scaleform.labels import NON_UI_HUD_APPS, ROOT_PRIORITY
from native.hubs.scaleform.screens.humanoid import (
    _peek_humanoid_boarding_context,
    _peek_humanoid_dialogue_context,
)
from native.hubs.scaleform.screens.station_services import _peek_station_contact_context
from native.hubs.ui_root.hub import UIRootHub


class _FakeMenu:
    def __init__(self, children_map: dict[int, list[dict]], text_map: dict[int, str]) -> None:
        self._children = children_map
        self._texts = text_map

    def children(self, node: dict) -> list[dict]:
        return list(self._children.get(node['address'], ()))

    def text(self, node: dict) -> str:
        return self._texts.get(node['address'], '')


class _FakeGraph:
    def __init__(
        self,
        *,
        objects: dict[int, dict],
        children_map: dict[int, list[dict]] | None = None,
        text_map: dict[int, str] | None = None,
        fields: dict[tuple[int, str], object] | None = None,
        refs: dict[tuple[int, str], dict] | None = None,
    ) -> None:
        self._objects = objects
        self.menu = _FakeMenu(children_map or {}, text_map or {})
        self._fields = fields or {}
        self._refs = refs or {}

    def from_display(self, addr: int, _owner_slot: int = 0) -> dict | None:
        return self._objects.get(addr)

    def display_node(self, addr: int, _owner_slot: int = 0) -> dict | None:
        obj = self._objects.get(addr)
        if obj is None:
            return None
        return obj.get('_node')

    def class_name(self, obj: dict) -> str:
        return str(obj.get('class_name', ''))

    def trait_value(self, obj: dict, name: str):
        addr = obj.get('address')
        if (addr, name) in self._refs:
            return self._refs[(addr, name)]
        return self._fields.get((addr, name))


class HumanoidScaleformTests(unittest.TestCase):
    def test_odyssey_apps_registered_in_root_priority_and_non_ui_hud(self) -> None:
        self.assertIn('HumanoidBoardingPanelApp', ROOT_PRIORITY)
        self.assertIn('HumanoidDialogueApp', ROOT_PRIORITY)
        self.assertIn('HumanoidHUDApp', ROOT_PRIORITY)
        self.assertEqual(ROOT_PRIORITY['HumanoidHUDApp'][1], 'humanoid_hud_overlay')
        self.assertNotIn('HumanoidHUDApp', NON_UI_HUD_APPS)
        for hud_app in ('HumanoidMarkersApp', 'HumanoidARApp', 'HumanoidSubtitlesApp'):
            self.assertIn(hud_app, NON_UI_HUD_APPS)

    def test_extract_humanoid_markers_interaction_and_vendor(self) -> None:
        root_obj = {'address': 1, 'own_visible': True, 'class_name': 'HumanoidMarkersApp'}
        large_node = {'address': 10, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        large_ref = {'address': 10, 'own_visible': True, '_node': large_node}
        im_node = {'address': 11, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        im_obj = {'address': 11, 'class_name': 'components::InteractionMarker', '_node': im_node}
        t_obj = {'address': 12, 'kind': 'text', 'name': 'objectName', 'own_visible': True}
        t_act = {'address': 13, 'kind': 'text', 'name': 'text', 'own_visible': True}
        t_key = {'address': 14, 'kind': 'text', 'name': 'text', 'own_visible': True}

        med_node = {'address': 20, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        med_ref = {'address': 20, 'own_visible': True, '_node': med_node}
        vend_node = {'address': 21, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        vend_obj = {'address': 21, 'class_name': 'components::CharacterInfoVendor', '_node': vend_node}
        v_nm = {'address': 22, 'kind': 'text', 'name': 'nameField', 'own_visible': True}
        v_cls = {'address': 23, 'kind': 'text', 'name': 'classField', 'own_visible': True}

        graph = _FakeGraph(
            objects={1: root_obj, 10: large_ref, 11: im_obj, 20: med_ref, 21: vend_obj},
            children_map={10: [im_node], 11: [t_obj, t_act, t_key], 20: [vend_node], 21: [v_nm, v_cls]},
            text_map={12: 'Terminal', 13: 'Interact', 14: '[E]', 22: 'Hadassah Chase', 23: 'Bartender'},
            refs={(1, '_largeIndicators'): large_ref, (1, '_mediumIndicators'): med_ref},
            fields={(11, '_wasInInteractRange'): True},
        )
        # Patch _read_reference_fast & _read_field_fast behavior via simple monkey-compatible helper test
        import unittest.mock as mock

        def fake_ref(_g, obj, fld, _c=None):
            return graph._refs.get((obj['address'], fld))

        def fake_field(_g, obj, fld, _kind, _c=None):
            return graph._fields.get((obj['address'], fld))

        with mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_reference_fast', side_effect=fake_ref), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_field_fast', side_effect=fake_field), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._display_node_for_ref', side_effect=lambda _g, r: r.get('_node')), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._safe_short_class_name', side_effect=lambda _g, o, _c=None: o['class_name'].rsplit('::', 1)[-1]):
            prompt = extract_humanoid_markers_from_root(graph, root_obj)

        self.assertIsNotNone(prompt)
        assert prompt is not None
        self.assertTrue(prompt.in_interact_range)
        self.assertFalse(prompt.from_character_marker)
        self.assertEqual(prompt.object_name, 'Terminal')
        self.assertEqual(prompt.action_text, 'Interact')
        self.assertEqual(prompt.binding_text, '[E]')
        # Distant Bartender nameplate must NOT pollute an unrelated Terminal prompt
        self.assertEqual(prompt.vendor_name, '')
        self.assertEqual(prompt.vendor_class, '')

        # When interacting with Ambrose Jimenez, match Ambrose Jimenez (not Hadassah Chase)
        vend2_node = {'address': 24, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        vend2_obj = {'address': 24, 'class_name': 'components::CharacterInfoVendor', '_node': vend2_node}
        v2_nm = {'address': 25, 'kind': 'text', 'name': 'nameField', 'own_visible': True}
        v2_cls = {'address': 26, 'kind': 'text', 'name': 'classField', 'own_visible': True}
        graph2 = _FakeGraph(
            objects={1: root_obj, 10: large_ref, 11: im_obj, 20: med_ref, 21: vend_obj, 24: vend2_obj},
            children_map={
                10: [im_node], 11: [t_obj, t_act, t_key],
                20: [vend_node, vend2_node], 21: [v_nm, v_cls], 24: [v2_nm, v2_cls],
            },
            text_map={
                12: 'Ambrose Jimenez', 13: 'Talk', 14: '[E]',
                22: 'Hadassah Chase', 23: 'Bartender',
                25: 'Ambrose Jimenez', 26: 'Inter Astra',
            },
            refs={(1, '_largeIndicators'): large_ref, (1, '_mediumIndicators'): med_ref},
            fields={(11, '_wasInInteractRange'): True},
        )
        with mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_reference_fast', side_effect=lambda _g, o, f, _c=None: graph2._refs.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_field_fast', side_effect=lambda _g, o, f, _k, _c=None: graph2._fields.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._display_node_for_ref', side_effect=lambda _g, r: r.get('_node')), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._safe_short_class_name', side_effect=lambda _g, o, _c=None: o['class_name'].rsplit('::', 1)[-1]):
            prompt2 = extract_humanoid_markers_from_root(graph2, root_obj)

        self.assertIsNotNone(prompt2)
        assert prompt2 is not None
        self.assertEqual(prompt2.object_name, 'Ambrose Jimenez')
        self.assertEqual(prompt2.vendor_name, 'Ambrose Jimenez')
        self.assertEqual(prompt2.vendor_class, 'Inter Astra')

        # "Seat / Too far" without a key binding must report in_interact_range=False
        graph_far = _FakeGraph(
            objects={1: root_obj, 10: large_ref, 11: im_obj},
            children_map={10: [im_node], 11: [t_obj, t_act]},
            text_map={12: 'Seat', 13: 'Too far'},
            refs={(1, '_largeIndicators'): large_ref},
            fields={(11, '_wasInInteractRange'): None},
        )
        with mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_reference_fast', side_effect=lambda _g, o, f, _c=None: graph_far._refs.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_field_fast', side_effect=lambda _g, o, f, _k, _c=None: graph_far._fields.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._display_node_for_ref', side_effect=lambda _g, r: r.get('_node')), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._safe_short_class_name', side_effect=lambda _g, o, _c=None: o['class_name'].rsplit('::', 1)[-1]):
            prompt_far = extract_humanoid_markers_from_root(graph_far, root_obj)

        self.assertIsNotNone(prompt_far)
        assert prompt_far is not None
        self.assertEqual(prompt_far.object_name, 'Seat')
        self.assertEqual(prompt_far.action_text, 'Too far')
        self.assertFalse(prompt_far.in_interact_range)

        # 2026-12-14 13:56 live regression: Concourse vendors show [E] inside CharacterInfoVendor
        # (BindingIcon -> text='[E]') while InteractionMarker stays hidden!
        im_hidden = {'address': 31, 'kind': 'container', 'own_visible': False, 'owner_slot': 1}
        v_live_node = {'address': 32, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        v_live_obj = {'address': 32, 'class_name': 'components::CharacterInfoVendor', '_node': v_live_node}
        v_bind_box = {'address': 33, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        v_bind_txt = {'address': 34, 'kind': 'text', 'name': 'text', 'own_visible': True}
        v_live_nm = {'address': 35, 'kind': 'text', 'name': 'nameField', 'own_visible': True}
        v_live_cls = {'address': 36, 'kind': 'text', 'name': 'classField', 'own_visible': True}
        graph_vendor_e = _FakeGraph(
            objects={1: root_obj, 10: large_ref, 20: med_ref, 32: v_live_obj},
            children_map={
                10: [im_hidden],
                20: [v_live_node],
                32: [v_bind_box, v_live_nm, v_live_cls],
                33: [v_bind_txt],
            },
            text_map={34: '[E]', 35: 'Rowen Barnes', 36: 'Talk'},
            refs={(1, '_largeIndicators'): large_ref, (1, '_mediumIndicators'): med_ref},
        )
        with mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_reference_fast', side_effect=lambda _g, o, f, _c=None: graph_vendor_e._refs.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_field_fast', side_effect=lambda _g, o, f, _k, _c=None: None), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._display_node_for_ref', side_effect=lambda _g, r: r.get('_node')), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._safe_short_class_name', side_effect=lambda _g, o, _c=None: o['class_name'].rsplit('::', 1)[-1]):
            prompt_ve = extract_humanoid_markers_from_root(graph_vendor_e, root_obj)
        self.assertIsNotNone(prompt_ve)
        assert prompt_ve is not None
        self.assertTrue(prompt_ve.in_interact_range)
        self.assertTrue(prompt_ve.from_character_marker)
        self.assertEqual(prompt_ve.object_name, 'Rowen Barnes')
        self.assertEqual(prompt_ve.action_text, 'Talk')
        self.assertEqual(prompt_ve.binding_text, '[E]')
        self.assertEqual(prompt_ve.vendor_class, '')

        # Distant vendor nameplate whose BindingIcon is hidden (own_visible=False) MUST remain in_interact_range=False!
        v_bind_hidden = {'address': 33, 'kind': 'container', 'own_visible': False, 'owner_slot': 1}
        graph_vendor_far = _FakeGraph(
            objects={1: root_obj, 10: large_ref, 20: med_ref, 32: v_live_obj},
            children_map={
                10: [im_hidden],
                20: [v_live_node],
                32: [v_bind_hidden, v_live_nm, v_live_cls],
                33: [v_bind_txt],
            },
            text_map={34: '[E]', 35: 'Rowen Barnes', 36: 'Frontline Solutions'},
            refs={(1, '_largeIndicators'): large_ref, (1, '_mediumIndicators'): med_ref},
        )
        with mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_reference_fast', side_effect=lambda _g, o, f, _c=None: graph_vendor_far._refs.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_field_fast', side_effect=lambda _g, o, f, _k, _c=None: None), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._display_node_for_ref', side_effect=lambda _g, r: r.get('_node')), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._safe_short_class_name', side_effect=lambda _g, o, _c=None: o['class_name'].rsplit('::', 1)[-1]):
            prompt_vf = extract_humanoid_markers_from_root(graph_vendor_far, root_obj)
        self.assertIsNotNone(prompt_vf)
        assert prompt_vf is not None
        self.assertFalse(prompt_vf.in_interact_range)
        self.assertEqual(prompt_vf.binding_text, '')

        # Mission NPC CharacterInfo in _largeIndicators with visible [E] also promotes to in_interact_range=True
        ci_node = {'address': 40, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        ci_obj = {'address': 40, 'class_name': 'components::CharacterInfo', '_node': ci_node}
        graph_npc_e = _FakeGraph(
            objects={1: root_obj, 10: large_ref, 40: ci_obj},
            children_map={10: [ci_node], 40: [v_bind_box, v_live_nm, v_live_cls], 33: [v_bind_txt]},
            text_map={34: '[E]', 35: 'Dorian Compton', 36: 'Talk'},
            refs={(1, '_largeIndicators'): large_ref},
        )
        with mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_reference_fast', side_effect=lambda _g, o, f, _c=None: graph_npc_e._refs.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_field_fast', side_effect=lambda _g, o, f, _k, _c=None: None), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._display_node_for_ref', side_effect=lambda _g, r: r.get('_node')), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._safe_short_class_name', side_effect=lambda _g, o, _c=None: o['class_name'].rsplit('::', 1)[-1]):
            prompt_ne = extract_humanoid_markers_from_root(graph_npc_e, root_obj)
        self.assertIsNotNone(prompt_ne)
        assert prompt_ne is not None
        self.assertTrue(prompt_ne.in_interact_range)
        self.assertTrue(prompt_ne.from_character_marker)
        self.assertEqual(prompt_ne.object_name, 'Dorian Compton')
        self.assertEqual(prompt_ne.binding_text, '[E]')

        # 2026-12-14 14:40 live regression: stale RTT-atlas CharacterInfoVendor [E] cached at 8.17m/-147 deg
        # or while turned 106 deg away MUST be demoted to in_interact_range=False!
        from native.hubs.humanoid_state.hub import sanitize_character_interaction_prompt
        from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget

        pose_lvl = OnFootPlayerPose(world_pos=(0, 0, 0), right=(1, 0, 0), up=(0, 1, 0), forward=(0, 0, 1), gaze_pitch_deg=-8.0)
        rowen_facing = OnFootTarget(
            target_id='vendor:fl', category='vendor', kind='frontline',
            name='Rowen Barnes', role='Frontline Solutions', distance_m=1.6, azimuth_deg=2.0, floor_delta_m=0.0,
        )
        rowen_turned = OnFootTarget(
            target_id='vendor:fl', category='vendor', kind='frontline',
            name='Rowen Barnes', role='Frontline Solutions', distance_m=1.6, azimuth_deg=106.0, floor_delta_m=0.0,
        )
        rowen_far = OnFootTarget(
            target_id='vendor:fl', category='vendor', kind='frontline',
            name='Rowen Barnes', role='Frontline Solutions', distance_m=8.17, azimuth_deg=-147.3, floor_delta_m=0.0,
        )
        p_ok = sanitize_character_interaction_prompt(prompt_ve, (rowen_facing,), pose_lvl)
        self.assertTrue(p_ok is not None and p_ok.in_interact_range)

        p_turned = sanitize_character_interaction_prompt(prompt_ve, (rowen_turned,), pose_lvl)
        self.assertTrue(p_turned is not None and not p_turned.in_interact_range and p_turned.is_empty)

        p_far = sanitize_character_interaction_prompt(prompt_ve, (rowen_far,), pose_lvl)
        self.assertTrue(p_far is not None and not p_far.in_interact_range and p_far.is_empty)

        # InteractionMarker (non-character) passes through unmodified
        p_term = sanitize_character_interaction_prompt(prompt, (rowen_far,), pose_lvl)
        self.assertIs(p_term, prompt)

        # Multi-[E] collection: stale RTT-atlas Rowen Barnes [E] at index 0 MUST NOT
        # prevent collecting & promoting live facing Ambrose Jimenez [E] at index 1!
        v_amb_node = {'address': 52, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        v_amb_obj = {'address': 52, 'class_name': 'components::CharacterInfoVendor', '_node': v_amb_node}
        v_amb_bind = {'address': 53, 'kind': 'container', 'own_visible': True, 'owner_slot': 1}
        v_amb_btxt = {'address': 54, 'kind': 'text', 'name': 'text', 'own_visible': True}
        v_amb_nm = {'address': 55, 'kind': 'text', 'name': 'nameField', 'own_visible': True}
        v_amb_cls = {'address': 56, 'kind': 'text', 'name': 'classField', 'own_visible': True}
        graph_multi = _FakeGraph(
            objects={1: root_obj, 10: large_ref, 20: med_ref, 32: v_live_obj, 52: v_amb_obj},
            children_map={
                10: [im_hidden],
                20: [v_live_node, v_amb_node],
                32: [v_bind_box, v_live_nm, v_live_cls],
                33: [v_bind_txt],
                52: [v_amb_bind, v_amb_nm, v_amb_cls],
                53: [v_amb_btxt],
            },
            text_map={
                34: '[E]', 35: 'Rowen Barnes', 36: 'Talk',
                54: '[E]', 55: 'Ambrose Jimenez', 56: 'Talk',
            },
            refs={(1, '_largeIndicators'): large_ref, (1, '_mediumIndicators'): med_ref},
        )
        with mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_reference_fast', side_effect=lambda _g, o, f, _c=None: graph_multi._refs.get((o['address'], f))), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._read_field_fast', side_effect=lambda _g, o, f, _k, _c=None: None), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._display_node_for_ref', side_effect=lambda _g, r: r.get('_node')), \
             mock.patch('native.hubs.scaleform.hud.humanoid_markers._safe_short_class_name', side_effect=lambda _g, o, _c=None: o['class_name'].rsplit('::', 1)[-1]):
            prompt_multi = extract_humanoid_markers_from_root(graph_multi, root_obj)

        self.assertIsNotNone(prompt_multi)
        cands = getattr(prompt_multi, 'candidates', ())
        self.assertEqual([c.object_name for c in cands], ['Rowen Barnes', 'Ambrose Jimenez'])

        ambrose_facing = OnFootTarget(
            target_id='vendor:ia', category='vendor', kind='inter_astra',
            name='Ambrose Jimenez', role='Inter Astra', distance_m=3.8, azimuth_deg=42.0, floor_delta_m=0.0,
        )
        sanitized = sanitize_character_interaction_prompt(prompt_multi, (rowen_far, ambrose_facing), pose_lvl)
        self.assertIsNotNone(sanitized)
        assert sanitized is not None
        self.assertTrue(sanitized.in_interact_range)
        self.assertEqual(sanitized.object_name, 'Ambrose Jimenez')
        self.assertEqual([c.object_name for c in getattr(sanitized, 'candidates', ())], ['Ambrose Jimenez'])

    def test_read_humanoid_markers_hud_identity_and_cache_clear(self) -> None:
        import unittest.mock as mock
        from native.hubs.scaleform.constants import BUILD_ID
        from native.hubs.scaleform.hud.humanoid_markers import read_humanoid_markers_hud
        from native.hubs.scaleform.models import UISessionCache

        game = {'pid': 100, 'creation': 200, 'path': r'C:\Games\EliteDangerous64.exe', 'build_id': BUILD_ID}

        class _StubSession:
            def __init__(self) -> None:
                self.game = dict(game)
                self.build_id = BUILD_ID
                self.closed = False
                self.packet_id = None
                self.module_base = 0x140000000
                self.supports_fast_packet = True

            def begin(self, *_a, **_kw) -> None:
                self.packet_id = 1

            def end_retry(self) -> dict:
                self.packet_id = None
                return {'validated': True, 'identity_and_file_verified_at_end': True}

            def discard(self) -> None:
                self.packet_id = None

        cache = UISessionCache()
        cache.module_base = 0x999
        sess = _StubSession()
        with mock.patch('native.hubs.scaleform.hud.humanoid_markers.read_ui_scheduler_components', return_value={'components': []}):
            res = read_humanoid_markers_hud(sess, game=game, cache=cache)
        self.assertIsNone(res)
        self.assertEqual(cache.module_base, 0x140000000)

        # Mismatched identity fails closed cleanly without raising
        bad_game = dict(game, pid=999)
        self.assertIsNone(read_humanoid_markers_hud(sess, game=bad_game, cache=cache))

    def test_boarding_panel_and_dialogue_context_enrichment(self) -> None:
        btn_node = {'address': 100, 'kind': 'container', 'name': 'hangerBtn', 'own_visible': True, 'owner_slot': 1}
        btn_obj = {'address': 100, 'class_name': 'components::HangerButton'}
        t_lbl = {'address': 101, 'kind': 'text', 'name': 'buttonLabel', 'own_visible': True}
        t_ship = {'address': 102, 'kind': 'text', 'name': 'shipName', 'own_visible': True}
        t_det = {'address': 103, 'kind': 'text', 'name': 'shipDetail', 'own_visible': True}
        graph = _FakeGraph(
            objects={100: btn_obj},
            children_map={100: [t_lbl, t_ship, t_det]},
            text_map={101: 'Board', 102: 'Type-8 Transporter', 103: 'Pad 19'},
        )
        sec, texts, _desc = _peek_humanoid_boarding_context(
            graph, btn_node, btn_obj, 'HangerButton', (), None, ('Board',), None, None,
        )
        self.assertIn('Board', texts)
        self.assertIn('Type-8 Transporter', texts)
        self.assertIn('Pad 19', texts)

        dlg_node = {'address': 200, 'kind': 'container', 'name': 'opt0', 'own_visible': True, 'owner_slot': 1}
        dlg_obj = {'address': 200, 'class_name': 'components::DialogueOptionBtn'}
        dlg_root_node = {'address': 201, 'kind': 'container', 'name': 'root', 'own_visible': True, 'owner_slot': 1}
        dlg_root_obj = {'address': 201, 'class_name': 'HumanoidDialogueApp'}
        sp_txt = {'address': 202, 'kind': 'text', 'name': 'speakerField', 'own_visible': True}
        sub_txt = {'address': 203, 'kind': 'text', 'name': 'subtitleField', 'own_visible': True}
        dgraph = _FakeGraph(
            objects={200: dlg_obj, 201: dlg_root_obj},
            children_map={201: [sp_txt, sub_txt]},
            text_map={202: 'Ambrose Jimenez', 203: 'Welcome to Inter Astra.'},
        )
        import unittest.mock as mock
        with mock.patch('native.hubs.scaleform.screens.humanoid._read_string_field_fast', return_value=None):
            dsec, dtexts, ddesc = _peek_humanoid_dialogue_context(
                dgraph, dlg_node, dlg_obj, 'DialogueOptionBtn',
                ((dlg_root_node, 'HumanoidDialogueApp'),),
                None, ("I'm interested in your services.",), None, None,
            )
        self.assertEqual(dsec, 'Ambrose Jimenez')
        self.assertEqual(ddesc, 'Welcome to Inter Astra.')
        self.assertEqual(dtexts, ("I'm interested in your services.",))

    def test_station_contact_category_tab_resolves_generic_tabbed_layout_tooltip(self) -> None:
        layout_node = {'address': 300, 'kind': 'container', 'name': 'layout', 'own_visible': True, 'owner_slot': 1}
        layout_obj = {'address': 300, 'class_name': 'stationservices.components.layouts::GenericTabbedLayout'}
        list_node = {'address': 301, 'kind': 'container', 'name': 'categories', 'own_visible': True, 'owner_slot': 1}
        tip_node = {'address': 302, 'kind': 'container', 'name': 'tabToolTip', 'own_visible': True, 'owner_slot': 1}
        title_node = {'address': 303, 'kind': 'text', 'name': 'titleContainer', 'own_visible': True}
        tab_node = {'address': 304, 'kind': 'container', 'name': 'tab0', 'own_visible': True, 'owner_slot': 1}
        graph = _FakeGraph(
            objects={300: layout_obj},
            children_map={300: [list_node, tip_node], 302: [title_node]},
            text_map={303: 'Authority Contact'},
        )
        _sec, texts, _desc = _peek_station_contact_context(
            graph, tab_node, 'CategoryTabButton',
            ((layout_node, 'stationservices.components.layouts::GenericTabbedLayout'), (list_node, 'core.components::VBox')),
            None, (), None, None,
        )
        self.assertEqual(texts, ('Authority Contact',))

    def test_ui_root_builders_for_humanoid_hud_and_dialogue(self) -> None:
        hub = UIRootHub()
        hhud = hub.build_humanoid_hud_view(
            None, {},
            {
                'headingDegrees': 134.95,
                'currentBodyName': 'Birkeland City',
                'currentSystemName': 'Ross 154',
                'temperature': 293.0,
                'isNonCombatEnvironment': True,
                'TargetList': {'0': {'targetType': 5, 'distance': 75.81, 'headingToReachTarget': 12.0}},
            },
            {'progress': 0.8, 'progressText': 'Recharging'},
            {'Loadout': {'suitName': 'Maverick Suit', 'suitType': 'Utility', 'suitGrade': 2, 'loadoutName': 'Salvage'}},
        )
        self.assertAlmostEqual(hhud.heading_deg or 0.0, 134.95, delta=0.01)
        self.assertAlmostEqual(hhud.ship_distance_m or 0.0, 75.81, delta=0.01)
        self.assertEqual(hhud.suit_name, 'Maverick Suit')
        self.assertEqual(hhud.suit_grade, 2)

        # Fallback distance parsing from subLabel '$DISTANCE:#value=855.736877;'
        hhud2 = hub.build_humanoid_hud_view(
            None, {},
            {
                'headingDegrees': -22.5,
                'TargetList': {'ACE1ED99006': {'targetType': 5, 'subLabel': '$DISTANCE:#value=855.736877;', 'headingToReachTarget': -6.8}},
            },
            None,
            None,
        )
        self.assertAlmostEqual(hhud2.ship_distance_m or 0.0, 855.74, delta=0.05)
        self.assertAlmostEqual(hhud2.ship_heading_deg or 0.0, -6.8, delta=0.01)

        hdlg = hub.build_humanoid_dialogue_view(
            None, {},
            {
                'subtitle': 'Welcome to Inter Astra.',
                '0': {'label': "I'm interested in your services.", 'selectable': True},
                '1': {'label': 'Goodbye.', 'selectable': True},
            },
        )
        self.assertEqual(hdlg.subtitle, 'Welcome to Inter Astra.')
        self.assertEqual(len(hdlg.options), 2)
        self.assertEqual(hdlg.options[0].label, "I'm interested in your services.")


if __name__ == '__main__':
    unittest.main()
