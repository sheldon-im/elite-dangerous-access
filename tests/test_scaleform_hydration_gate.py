"""Offline tests for unified bounded Scaleform hydration settling gate and wait-state detection."""
from __future__ import annotations

import unittest

from elite_access.ui.transitions import TransitionsMixin
from native.scaleform import focus_extract
from native.scaleform.models import UIFocusSnapshot


def _make_snap(
    *,
    root_class: str = 'ShipShop2App',
    control_name: str | None = None,
    control_class: str | None = 'core.components::VBox',
    texts: tuple[str, ...] = ('Your ships',),
    root_settled: bool | None = None,
) -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind='station_service',
        root_class=root_class,
        screen_label='Shipyard',
        section_name=None,
        section_label=None,
        popup_label=None,
        control_name=control_name,
        control_class=control_class,
        texts=texts,
        root_settled=root_settled,
    )


class TestHydrationSettlingGate(unittest.TestCase):
    def test_root_unsettled_defers_120ms(self) -> None:
        snap = _make_snap(control_name='btn', control_class='Button', root_settled=False)
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(snap, snap), 0.12)

    def test_data_hydrated_entry_layout_container_defers_350ms(self) -> None:
        prev = _make_snap(root_class='StationMenu2App', control_name='shipyardBtn', control_class='Button')
        cur = _make_snap(root_class='ShipShop2App', control_name=None, control_class='core.components::VBox', root_settled=True)
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(prev, cur), 0.35)
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(None, cur), 0.35)

    def test_steady_state_or_interactive_control_does_not_defer(self) -> None:
        prev = _make_snap(root_class='ShipShop2App', control_name=None, control_class='core.components::VBox')
        same_root = _make_snap(root_class='ShipShop2App', control_name=None, control_class='core.components::VBox', root_settled=True)
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(prev, same_root))

        interactive = _make_snap(root_class='ShipShop2App', control_name='storedBtn', control_class='StoredShipMenuItem', root_settled=True)
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(None, interactive))

    def test_flash_auto_instance_entry_container_defers_350ms_while_named_does_not(self) -> None:
        prev = _make_snap(root_class='StationMenu2App', control_name='shipyardBtn', control_class='Button')
        anon = _make_snap(root_class='ShipShop2App', control_name='instance1234', control_class='core.components::VBox', root_settled=True)
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(prev, anon), 0.35)
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(None, anon), 0.35)

        named_list = _make_snap(root_class='ShipShop2App', control_name='shipList', control_class='core.components::VBox', root_settled=True)
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(prev, named_list))

        named_instance = _make_snap(root_class='ShipShop2App', control_name='instanceList', control_class='core.components::VBox', root_settled=True)
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(prev, named_instance))

    def test_entry_container_with_unsettled_root_uses_350ms_not_120ms(self) -> None:
        prev = _make_snap(root_class='StationMenu2App', control_name='shipyardBtn', control_class='Button')
        cur = _make_snap(root_class='ShipShop2App', control_name=None, control_class='core.components::VBox', root_settled=False)
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(prev, cur), 0.35)
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(None, cur), 0.35)

    def test_empty_wait_state_defers_350ms_while_explicit_loading_text_speaks(self) -> None:
        empty_wait = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name=None, section_label=None, popup_label=None,
            control_name='shipList', control_class='ShipBrowserScreen', texts=(), is_wait_state=True,
        )
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(empty_wait, empty_wait), 0.35)
        mb_wait = UIFocusSnapshot(
            screen_kind='station_service', root_class='MissionBoardApp', screen_label='Mission Board',
            section_name=None, section_label=None, popup_label=None,
            control_name='wait', control_class='Content', texts=('Stand by',), is_wait_state=True,
        )
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(mb_wait, mb_wait))
        map_wait = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name=None, section_label=None, popup_label=None,
            control_name='bookmarkList', control_class='BookmarkListPanelComponent', texts=(), is_wait_state=True,
        )
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(map_wait, map_wait))

    def test_extract_spinner_before_fix1c_and_publish_defers_then_publishes(self) -> None:
        sec_node = {'address': 1, 'name': 'AdvancedMaintenanceLayout', 'kind': 'container', 'own_visible': True, 'owner_slot': 0}
        box_node = {'address': 2, 'name': None, 'kind': 'container', 'own_visible': True, 'owner_slot': 0}
        spinner = {'address': 3, 'name': 'spinner', 'kind': 'container', 'own_visible': True, 'owner_slot': 0}

        class _Menu:
            def children(self, node):
                return (spinner,) if node['address'] == 2 else (box_node,)

        class _Graph:
            menu = _Menu()

            def from_display(self, addr, _slot):
                return {'as3': addr, 'traits': addr, 'owner_slot': 0, 'values': {}}

            def value(self, _item, _name, _kind):
                return None

        hit = focus_extract._extract_focused_node_hit(
            _Graph(), box_node, {'as3': 2, 'traits': 2, 'owner_slot': 0, 'values': {}},
            'core.components::VBox', root_class='StationContactApp',
            section_name='AdvancedMaintenanceLayout', section_label='Advanced Maintenance',
            ancestors=((sec_node, 'components::AdvancedMaintenanceLayout'),),
        )
        self.assertIsNotNone(hit)
        self.assertTrue(hit['is_wait_state'])
        self.assertNotIn('No items', hit['texts'])
        self.assertNotIn('항목 없음', hit['texts'])

        snap = UIFocusSnapshot(
            screen_kind='station_service', root_class='StationContactApp', screen_label='Station Facilities',
            section_name=hit['section_name'], section_label=hit['section_label'], popup_label=None,
            control_name=hit['control_name'], control_class=hit['control_class'],
            texts=hit['texts'], is_wait_state=hit['is_wait_state'],
        )

        pub = self._make_pub()
        self.assertFalse(pub._publish(snap, 1_000_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._transition_confirm_pending)
        self.assertFalse(pub._publish(snap, 1_200_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._publish(snap, 1_400_000_000, None, gui_focus_epoch=1))
        self.assertIsNotNone(pub._pending)

    @staticmethod
    def _make_pub(confirm_s: float = 0.08):
        import threading
        from types import SimpleNamespace

        class _Pub(TransitionsMixin):
            SUBMENU_TRANSITION_CONFIRM_S = confirm_s

            def __init__(self):
                self._lock = threading.Lock()
                self._cancel = threading.Event()
                self._host_stop = None
                self._paused_for_dashboard = False
                self._gui_focus = 5
                self._gui_focus_epoch = 1
                self._announced_sig = None
                self._prev_announced = None
                self._current_snapshot = None
                self._current_completed_ns = 0
                self._current_stamp = None
                self._transition_candidate_sig = None
                self._transition_candidate_since_ns = None
                self._transition_confirm_pending = False
                self._in_text_input = False
                self._on_map_canvas = False
                self._reason = self._last_observed_reason = ''
                self._error_type = None
                self._verbosity = 'normal'
                self._outfitting_header_announced = False
                self._last_ui_root_snapshot = None
                self._current_ui_root = None
                self._prev_announced_ui_root = None
                self._seq = 0
                self._run_id = 't'
                self._context = SimpleNamespace(build_id='b', session_id='s', generation=1)
                self._current_message = None
                self._pending = None
                self.publication_ready = threading.Event()

            def _sync_input_locked(self):
                pass

            def _input_allows_locked(self, _stamp):
                return True

            def _ui_root_usable_locked(self, _cls, _ns):
                return False

            def _record(self, *_a, **_kw):
                pass

        return _Pub()

    def test_persistent_empty_wait_state_does_not_rearm_fast_poll_cycle(self) -> None:
        pub = self._make_pub()
        prev = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name='ShipBrowserScreen', section_label='Stored Ships', popup_label=None,
            control_name='shipA', control_class='StoredShipMenuItem', texts=('Asp Explorer',),
        )
        pub._prev_announced = prev
        pub._announced_sig = prev.signature
        empty_wait = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name='ShipBrowserScreen', section_label='Stored Ships', popup_label=None,
            control_name='shipList', control_class='ShipBrowserScreen', texts=(), is_wait_state=True,
        )
        self.assertFalse(pub._publish(empty_wait, 1_000_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._transition_confirm_pending)
        self.assertFalse(pub._publish(empty_wait, 1_200_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._transition_confirm_pending)
        self.assertFalse(pub._publish(empty_wait, 1_400_000_000, None, gui_focus_epoch=1))
        self.assertFalse(pub._transition_confirm_pending)
        self.assertFalse(pub._publish(empty_wait, 1_500_000_000, None, gui_focus_epoch=1))
        self.assertFalse(pub._transition_confirm_pending)
        self.assertFalse(pub._publish(empty_wait, 1_600_000_000, None, gui_focus_epoch=1))
        self.assertFalse(pub._transition_confirm_pending)

        ready = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name='ShipBrowserScreen', section_label='Stored Ships', popup_label=None,
            control_name='shipB', control_class='StoredShipMenuItem', texts=('Krait Phantom',),
        )
        self.assertTrue(pub._publish(ready, 1_700_000_000, None, gui_focus_epoch=1))
        self.assertIsNone(pub._transition_candidate_sig)
        self.assertIsNone(pub._transition_candidate_since_ns)

    def test_confirm_s_uses_max_when_submenu_confirm_exceeds_root_unsettled(self) -> None:
        pub = self._make_pub(confirm_s=0.25)
        prev = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name='Options', section_label='Options', popup_label=None,
            control_name='btn0', control_class='core.components::HMenuGlowButton',
            texts=('Graphics',), focused_index=0,
        )
        pub._prev_announced = prev
        pub._announced_sig = prev.signature
        cur = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name='Options', section_label='Options', popup_label=None,
            control_name='btn0', control_class='core.components::HMenuGlowButton',
            texts=('Controls',), focused_index=0, root_settled=False,
        )
        self.assertFalse(pub._publish(cur, 1_000_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._transition_confirm_pending)
        self.assertFalse(pub._publish(cur, 1_150_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._transition_confirm_pending)
        self.assertTrue(pub._publish(cur, 1_260_000_000, None, gui_focus_epoch=1))
        self.assertIsNotNone(pub._pending)

    def test_text_bearing_wait_container_defers_intra_root_and_wait_clear_does_not_double_speak(self) -> None:
        pub = self._make_pub()
        prev = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name='HomeScreen', section_label='Home', popup_label=None,
            control_name='homeBtn', control_class='Button', texts=('Stored ships',),
        )
        pub._prev_announced = prev
        pub._announced_sig = prev.signature
        wait_vbox = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name='ShipBrowserScreen', section_label='Ship Browser', popup_label=None,
            control_name='browserBox', control_class='core.components::VBox',
            texts=('Your ships',), is_wait_state=True, root_settled=True,
        )
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(prev, wait_vbox), 0.35)
        self.assertFalse(pub._publish(wait_vbox, 1_000_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._transition_confirm_pending)
        self.assertFalse(pub._publish(wait_vbox, 1_200_000_000, None, gui_focus_epoch=1))
        self.assertTrue(pub._transition_confirm_pending)
        self.assertTrue(pub._publish(wait_vbox, 1_400_000_000, None, gui_focus_epoch=1))
        self.assertIsNotNone(pub._pending)

        # Once wait_state clears with identical text, _publish must absorb without double-speaking.
        pub._prev_announced = wait_vbox
        pub._announced_sig = wait_vbox.signature
        pub._pending = None
        cleared_vbox = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name='ShipBrowserScreen', section_label='Ship Browser', popup_label=None,
            control_name='browserBox', control_class='core.components::VBox',
            texts=('Your ships',), is_wait_state=False, root_settled=True,
        )
        self.assertFalse(pub._publish(cleared_vbox, 1_600_000_000, None, gui_focus_epoch=1))
        self.assertIsNone(pub._pending)
        self.assertEqual(pub._announced_sig, cleared_vbox.signature)

        mb_vbox = UIFocusSnapshot(
            screen_kind='station_service', root_class='MissionBoardApp', screen_label='Mission Board',
            section_name=None, section_label=None, popup_label=None,
            control_name='waitBox', control_class='core.components::VBox',
            texts=('Stand by',), is_wait_state=True, root_settled=True,
        )
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(mb_vbox, mb_vbox))

    def test_detect_generic_wait_state_ship_location_and_spinner(self) -> None:
        class _Menu:
            def __init__(self, cmap):
                self._cmap = cmap

            def children(self, node):
                return self._cmap.get(node['address'], ())

        class _Graph:
            def __init__(self, cmap, objs):
                self.menu = _Menu(cmap)
                self._objs = objs

            def from_display(self, addr, _slot):
                return self._objs.get(addr)

            def value(self, item, name, _kind):
                return item.get('values', {}).get(name)

        sbs_node = {'address': 1, 'name': 'shipBrowserScreen', 'kind': 'container', 'own_visible': True, 'owner_slot': 0}
        card_node = {'address': 2, 'name': 'card', 'kind': 'container', 'own_visible': True, 'owner_slot': 0}
        spinner = {'address': 3, 'name': 'spinner', 'kind': 'container', 'own_visible': True, 'owner_slot': 0}

        g_wait = _Graph({2: ()}, {1: {'as3': 1, 'traits': 1, 'owner_slot': 0, 'values': {'_shipLocationWaitState': True}}})
        self.assertTrue(focus_extract._detect_generic_wait_state(
            g_wait, card_node, ((sbs_node, 'screens::ShipBrowserScreen'),), 'ShipShop2App', None,
        ))

        g_spin = _Graph({2: (spinner,)}, {})
        self.assertTrue(focus_extract._detect_generic_wait_state(g_spin, card_node, (), 'UnknownApp', None))

        # Visible sibling spinner on enclosing section panel is also detected.
        g_sib = _Graph({1: (card_node, spinner), 2: ()}, {})
        self.assertTrue(focus_extract._detect_generic_wait_state(
            g_sib, card_node, ((sbs_node, 'screens::ShipBrowserScreen'),), 'UnknownApp', None,
        ))

        # Focus landing directly on ShipBrowserScreen (by name or short_cls) also checks wait flag.
        g_self_name = _Graph({1: ()}, {1: {'as3': 1, 'traits': 1, 'owner_slot': 0, 'values': {'_shipLocationWaitState': True}}})
        self.assertTrue(focus_extract._detect_generic_wait_state(
            g_self_name, sbs_node, (), 'ShipShop2App', None,
        ))
        renamed_sbs = {'address': 4, 'name': 'panel', 'kind': 'container', 'own_visible': True, 'owner_slot': 0}
        sbs_obj = {'as3': 4, 'traits': 4, 'owner_slot': 0, 'values': {'_shipLocationWaitState': True}}
        g_self_cls = _Graph({4: ()}, {})
        self.assertTrue(focus_extract._detect_generic_wait_state(
            g_self_cls, renamed_sbs, (), 'ShipShop2App', None, obj=sbs_obj, short_cls='ShipBrowserScreen',
        ))


if __name__ == '__main__':
    unittest.main()
