"""Deterministic regression tests for UIProvider polling hotpath optimizations (H6-H9, H22)."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from elite_access.i18n import use_language
from elite_access.input_observation import InputEpochGate
from elite_access.menu_acquisition import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.ui import (
    UIProvider,
    collector_loader,
    monitor_polling,
    polling,
    reader as ui_reader,
    request_polling,
    transitions,
)
from elite_access.ui.polling import _PollLoopState
from native.data_flow import KNOWN_DATA_FLOW_POOLS_BY_BUILD, KNOWN_ROUTE_POOLS_BY_BUILD
from native.data_flow.route_reader import ROUTE_SENTINEL_OFFSET_BY_BUILD
from native.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD
from native.scaleform.models import HudTelemetrySnapshot, UIFocusSnapshot
from native.ui_root import (
    MissionBoardRootView,
    MissionCategoryCountView,
    OutfittingRootView,
    ScaleformRootGate,
    UIRootSnapshot,
)


CONTEXT = ProductContext('a' * 64, 'ui-perf-test', 1, 11, 123456, 'C:/synthetic/Game.exe')
CLOSED = ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')
VERIFIED_DF_BUILD = next(iter(KNOWN_DATA_FLOW_POOLS_BY_BUILD))


class _FakeClock:
    def __init__(self, start_s: float = 100.0) -> None:
        self.now_s = float(start_s)

    def advance(self, delta_s: float) -> float:
        self.now_s += float(delta_s)
        return self.now_s

    def monotonic(self) -> float:
        return self.now_s

    def monotonic_ns(self) -> int:
        return int(round(self.now_s * 1_000_000_000))

    def perf_counter_ns(self) -> int:
        return self.monotonic_ns()


def _make_snap(
    root_class: str,
    *,
    screen_kind: str = 'station_service',
    screen_label: str = 'Screen',
    section_name: str | None = None,
    control_name: str | None = None,
    control_class: str | None = 'Button',
    texts: tuple[str, ...] = ('Item',),
    focused_index: int | None = 0,
    gui_focus: int | None = 5,
    popup_label: str | None = None,
    slot_id: int | None = None,
) -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind=screen_kind,
        root_class=root_class,
        screen_label=screen_label,
        section_name=section_name,
        section_label=None,
        popup_label=popup_label,
        control_name=control_name,
        control_class=control_class,
        texts=texts,
        focused_index=focused_index,
        gui_focus=gui_focus,
        enabled=True,
        slot_id=slot_id,
    )


def _make_empty_root(
    *,
    outfitting: OutfittingRootView | None = None,
    mission_board: MissionBoardRootView | None = None,
) -> UIRootSnapshot:
    return UIRootSnapshot(
        status=None,
        active_contexts=(),
        game_state={},
        gate=ScaleformRootGate(),
        outfitting=outfitting,
        mission_board=mission_board,
    )


def _make_provider(reader, *, gate: InputEpochGate | None = None, gui_focus: int | None = 5) -> UIProvider:
    owned = gate.owned_handle if gate is not None else object()
    prov = UIProvider(
        Path('C:/synthetic'),
        host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
        _reader_factory=lambda _p: reader,
    )
    if gate is not None:
        prov.bind_input_gate(gate)
    prov._context = CONTEXT
    prov._owned_handle = owned
    prov._host_stop = threading.Event()
    if gui_focus is not None:
        prov.set_gui_focus(gui_focus)
    return prov


def _make_request_harness(
    *,
    gate=None,
    active_ui: bool = True,
    paused: bool = False,
    settle_retries: int = 0,
    epoch_seen: int | None = 1,
    press_seen: tuple[int, int] | None = (1, 1),
    last_status=None,
    last_ship=None,
):
    class _Harness(request_polling.RequestPollingMixin):
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._context = SimpleNamespace(build_id=VERIFIED_DF_BUILD)
            self._input_gate = gate
            self._input_epoch_seen = epoch_seen
            self._ui_press_epoch_seen = press_seen
            self._settle_retries = settle_retries
            self._paused_for_dashboard = paused
            self._active_ui = active_ui
            self._last_native_status = last_status
            self._last_native_status_ns = None
            self._native_status_read_seq = 0
            self._last_ship_state_snapshot = last_ship
            self._last_ship_state_ns = 0
            self._ship_state_read_seq = 0
            self._last_data_flow_snapshot = None
            self._last_data_flow_ns = 0
            self._data_flow_read_seq = 0
            self._data_flow_events = []
            self._ship_state_req_event = threading.Event()
            self._ui_root_req_event = threading.Event()
            self._hud_req_event = threading.Event()
            self._compass_req_event = threading.Event()
            self._sc_req_event = threading.Event()
            self._sc_reset_pending = False
            self._orbital_req_event = threading.Event()
            self._docking_req_event = threading.Event()
            self._combat_req_event = threading.Event()
            self._survival_req_event = threading.Event()

        def _has_active_ui_locked(self) -> bool:
            return self._active_ui

    return _Harness()


def _make_monitor_harness(*, last_status=None, last_ship=None):
    class _Harness(monitor_polling.MonitorPollingMixin):
        IDLE_POLL_SECONDS = 0.22
        COMPASS_POLL_SECONDS = 0.05

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._context = CONTEXT
            self._input_gate = None
            self._wake = threading.Event()
            self._cockpit_ui_absent_confirmed = True
            self._last_native_status = last_status
            self._last_ship_state_snapshot = last_ship
            self._last_ship_state_ns = 0
            self._ship_state_read_seq = 0
            self._last_sc_snapshot = None
            self._last_sc_ns = 0
            self._sc_last_log_index = None
            self._hud_cache = {}
            self._last_hud_snapshot = None
            self._last_hud_ns = 0
            self._last_orbital_snapshot = None
            self._last_orbital_ns = 0
            self._last_full_orbital_snapshot = None
            self._last_full_orbital_ns = 0
            self._last_docking_snapshot = None
            self._last_docking_ns = 0
            self._docking_read_seq = 0
            self._last_collision_snapshot = None
            self._last_collision_ns = 0
            self._collision_read_seq = 0
            self._last_radar_snapshot = None
            self._last_radar_ns = 0
            self._radar_read_seq = 0
            self._last_combat_snapshot = None
            self._last_combat_ns = 0
            self._combat_read_seq = 0
            self._last_survival_snapshot = None
            self._last_survival_ns = 0
            self._survival_read_seq = 0

        def has_active_ui_context(self) -> bool:
            return False

        @staticmethod
        def _is_full_orbital_snapshot(snap) -> bool:
            return bool(getattr(snap, 'altitude_text', None) is not None)

    return _Harness()


def _base_monitor_cfg(**overrides) -> dict:
    cfg = {
        'input_epoch': 1,
        'gui_focus': None,
        'compass_streaming': False,
        'compass_cb': None,
        'hud_monitor': False,
        'hud_monitor_cb': None,
        'hud_monitor_iv': 1.0,
        'hud_monitor_topic': 'distance',
        'sc_monitor': False,
        'sc_monitor_cb': None,
        'sc_monitor_iv': 1.0,
        'sc_last_idx': None,
        'orbital_monitor': False,
        'orbital_monitor_cb': None,
        'orbital_monitor_iv': 0.5,
        'docking_monitor': False,
        'docking_monitor_cb': None,
        'docking_monitor_iv': 0.5,
        'cs_monitor': False,
        'cs_monitor_cb': None,
        'cs_monitor_iv': 1.0,
        'cs_monitor_read_combat': True,
        'collision_monitor': False,
        'collision_monitor_cb': None,
        'collision_monitor_iv': 0.5,
        'radar_monitor': False,
        'radar_monitor_cb': None,
        'radar_monitor_iv': 0.5,
    }
    cfg.update(overrides)
    return cfg


class PreRefreshHotpathTests(unittest.TestCase):
    def test_dead_mission_board_and_external_panel_triggers_removed_and_zero_hydration_kept(self) -> None:
        empty_root = _make_empty_root()
        prev_mb = _make_snap('MissionBoardApp', control_class='MissionRow', texts=('Row A',))
        for keyword in ('detail', 'reward', 'complete', 'accept'):
            snap = _make_snap(
                'MissionBoardApp',
                section_name=f'mission_{keyword}',
                control_class=f'Mission{keyword.title()}Button',
                texts=('Row B',),
            )
            self.assertFalse(
                UIProvider._needs_intra_screen_ui_root_refresh(
                    'MissionBoardApp', snap, prev_mb, empty_root, elapsed_since_poll=5.0,
                )
            )

        prev_ext = _make_snap(
            'CockpitExternalPanelApp', screen_kind='cockpit_panel', section_name='navigation', texts=('Nav',), gui_focus=2,
        )
        for root_cls in ('CockpitExternalPanelApp', 'CockpitLeftPanelApp'):
            for sec in ('transactions', 'mission_list'):
                snap = _make_snap(
                    root_cls, screen_kind='cockpit_panel', section_name=sec, texts=('Courier',), gui_focus=2,
                )
                self.assertFalse(
                    UIProvider._needs_intra_screen_ui_root_refresh(
                        root_cls, snap, prev_ext, empty_root, elapsed_since_poll=5.0,
                    )
                )

        mb_zero = _make_snap(
            'MissionBoardApp', control_class='MissionCategoryButton', texts=('Transport', '0', '/0'),
        )
        mb_pop = _make_snap(
            'MissionBoardApp', control_class='MissionCategoryButton', texts=('Transport', '5', '/10'),
        )
        self.assertNotEqual(mb_zero.signature, mb_pop.signature)
        hydrated_root = _make_empty_root(
            mission_board=MissionBoardRootView(
                commander_name='', credits_text='', missions_progress='0/20',
                cargo_capacity='', jump_range_text='', status='DigestRecieved',
                depot_available=0, complete_available=0,
                categories=(MissionCategoryCountView(1, 0, 'Transport', 5, 10, True),),
            ),
        )
        self.assertTrue(
            UIProvider._needs_intra_screen_ui_root_refresh(
                'MissionBoardApp', mb_pop, mb_zero, hydrated_root, elapsed_since_poll=0.0,
            )
        )

    def test_datastore_app_allowlist_powerplay_and_player_data_flags(self) -> None:
        clock = _FakeClock()
        snaps = [
            _make_snap('StationServicesApp', texts=('Services',)),
            _make_snap('StationContactApp', texts=('Contacts',)),
            _make_snap('MapUIApp', screen_kind='map_ui', texts=('Sol',), gui_focus=6),
            _make_snap('PowerplayPledgeApp', texts=('Powerplay',)),
        ]
        root_calls: list[dict] = []
        idx = [0]

        class _Reader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                s = snaps[idx[0]]
                idx[0] += 1
                return s, clock.monotonic_ns()

            def read_ui_root_snapshot(self, _ctx, **kwargs):
                root_calls.append(dict(kwargs))
                return _make_empty_root(), clock.monotonic_ns()

            def close(self):
                return CLOSED

        prov = _make_provider(_Reader(), gui_focus=5)

        def _wait(_epoch, _delay, *, ui_press_epoch=None):
            clock.advance(0.1)
            if idx[0] >= len(snaps):
                prov._cancel.set()

        prov._wait_slice = _wait
        prov._poll_native_status_and_requests = lambda *_a: False
        prov._poll_cockpit_monitors = lambda *_a: False
        with patch.object(polling, 'time', clock):
            prov._run()

        self.assertEqual(len(root_calls), 2)
        self.assertTrue(root_calls[0]['include_map_ui'])
        self.assertFalse(root_calls[0]['include_powerplay'])
        self.assertFalse(root_calls[0]['include_player_data'])
        self.assertTrue(root_calls[1]['include_powerplay'])
        self.assertFalse(root_calls[1]['include_player_data'])
        self.assertFalse(root_calls[1]['include_map_ui'])

    def test_same_class_fail_throttle_and_post_stamp_cooldown_root_and_outf(self) -> None:
        # 1. Fail throttle applies to _needs_intra_screen_ui_root_refresh (ShopItem focus change < 0.25s).
        clock = _FakeClock(100.0)
        shop_a = _make_snap('Outfitting3App', control_class='ShopItem', texts=('1E Rack',))
        shop_b = _make_snap('Outfitting3App', control_class='ShopItem', texts=('2E Rack',))
        shop_c = _make_snap('Outfitting3App', control_class='ShopItem', texts=('3E Rack',))
        steps = [
            (0.0, shop_a),
            (0.10, shop_b),  # still within 0.25s fail throttle -> skipped
            (0.30, shop_c),  # past 0.25s fail throttle -> allowed
        ]
        calls: list[float] = []
        idx = [0]

        class _FailingRootReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                return steps[idx[0]][1], clock.monotonic_ns()

            def read_ui_root_snapshot(self, _ctx, **kwargs):
                calls.append(clock.monotonic())
                return None

            def close(self):
                return CLOSED

        prov = _make_provider(_FailingRootReader(), gui_focus=5)
        prov._last_ui_root_snapshot = _make_empty_root(
            outfitting=OutfittingRootView(
                ship_name='Sidewinder', credits_balance=1000, insurance_cost=50,
                stored_modules_count=0, max_stored_modules=200, ship_is_hot=False,
                invalid_slot_reason='', groups=(), items_by_category={},
            ),
        )

        def _wait_fail(_epoch, _delay, *, ui_press_epoch=None):
            idx[0] += 1
            if idx[0] >= len(steps):
                prov._cancel.set()
            else:
                clock.advance(steps[idx[0]][0])

        prov._wait_slice = _wait_fail
        prov._poll_native_status_and_requests = lambda *_a: False
        prov._poll_cockpit_monitors = lambda *_a: False
        with patch.object(polling, 'time', clock):
            prov._run()
        self.assertEqual([round(c, 6) for c in calls], [100.0, 100.4])

        # 2. Post-stamping: slow root_fn (0.50s) gets full 0.45s cooldown after completion.
        clock2 = _FakeClock(200.0)
        slot_snap = _make_snap('Outfitting3App', control_class='ItemSlot', texts=('Class 1',))
        empty_outf = _make_empty_root(outfitting=None)
        calls2: list[float] = []
        deltas2 = [0.20, 0.30]  # +0.20 after completion (200.70 < 200.95 -> skip), +0.30 (201.00 -> run)
        step2 = [0]

        class _SlowRootReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                return slot_snap, clock2.monotonic_ns()

            def read_ui_root_snapshot(self, _ctx, **kwargs):
                calls2.append(clock2.monotonic())
                clock2.advance(0.50)
                return empty_outf, clock2.monotonic_ns()

            def close(self):
                return CLOSED

        prov2 = _make_provider(_SlowRootReader(), gui_focus=5)

        def _wait2(_epoch, _delay, *, ui_press_epoch=None):
            if step2[0] >= len(deltas2):
                prov2._cancel.set()
                return
            clock2.advance(deltas2[step2[0]])
            step2[0] += 1

        prov2._wait_slice = _wait2
        prov2._poll_native_status_and_requests = lambda *_a: False
        prov2._poll_cockpit_monitors = lambda *_a: False
        with patch.object(polling, 'time', clock2):
            prov2._run()
        self.assertEqual([round(c, 6) for c in calls2], [200.0, 201.0])

        # 3. Post-stamping on outf_fn fallback (when read_ui_root_snapshot is absent).
        clock3 = _FakeClock(300.0)
        calls3: list[float] = []
        deltas3 = [0.20, 0.30]
        step3 = [0]
        valid_outf = OutfittingRootView(
            ship_name='', credits_balance=0, insurance_cost=0,
            stored_modules_count=0, max_stored_modules=200, ship_is_hot=False,
            invalid_slot_reason='', groups=(), items_by_category={},
        )

        class _SlowOutfReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                return slot_snap, clock3.monotonic_ns()

            def read_outfitting_root(self, _ctx):
                calls3.append(clock3.monotonic())
                clock3.advance(0.50)
                return valid_outf, clock3.monotonic_ns()

            def close(self):
                return CLOSED

        prov3 = _make_provider(_SlowOutfReader(), gui_focus=5)
        prov3._last_ui_root_snapshot = empty_outf

        def _wait3(_epoch, _delay, *, ui_press_epoch=None):
            if step3[0] >= len(deltas3):
                prov3._cancel.set()
                return
            clock3.advance(deltas3[step3[0]])
            step3[0] += 1

        prov3._wait_slice = _wait3
        prov3._poll_native_status_and_requests = lambda *_a: False
        prov3._poll_cockpit_monitors = lambda *_a: False
        with patch.object(polling, 'time', clock3):
            prov3._run()
        self.assertEqual([round(c, 6) for c in calls3], [300.0, 301.0])

    def test_pre_refresh_publishability_precheck_blocks_stale_reads(self) -> None:
        cases = ('paused', 'gui_focus_epoch', 'stale_stamp', 'cockpit_panel_closed', 'cancel')
        for reason in cases:
            with self.subTest(reason=reason):
                clock = _FakeClock(50.0)
                owned = object()
                gate = InputEpochGate(CONTEXT, owned, clock_ns=clock.perf_counter_ns)
                gate.bind()
                gate.foreground(True, neutral=True)
                clock.advance(0.01)
                snap = (
                    _make_snap('RolePanel3App', screen_kind='cockpit_panel', texts=('Ship',), gui_focus=4)
                    if reason == 'cockpit_panel_closed'
                    else _make_snap('StationMenu2App', texts=('Market',), gui_focus=5)
                )
                root_calls = 0

                class _Reader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        if reason == 'paused':
                            prov._paused_for_dashboard = True
                        elif reason == 'gui_focus_epoch':
                            prov._gui_focus_epoch += 1
                        elif reason == 'stale_stamp':
                            clock.advance(0.001)
                            gate.event(ord('S'), True)
                        elif reason == 'cockpit_panel_closed':
                            prov._gui_focus = None
                        elif reason == 'cancel':
                            prov._cancel.set()
                        return snap, clock.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx, **kwargs):
                        nonlocal root_calls
                        root_calls += 1
                        return _make_empty_root(), clock.monotonic_ns()

                    def close(self):
                        return CLOSED

                gf = 4 if reason == 'cockpit_panel_closed' else 5
                prov = _make_provider(_Reader(), gate=gate, gui_focus=gf)
                prov._host = lambda: None
                prov._wait_slice = lambda *_a, **_kw: prov._cancel.set()
                prov._publish = lambda *_a, **_kw: (prov._cancel.set() or False)
                prov._poll_native_status_and_requests = lambda *_a: False
                prov._poll_cockpit_monitors = lambda *_a: False
                with patch.object(polling, 'time', clock):
                    prov._run()
                self.assertEqual(root_calls, 0)

    def test_idle_same_signature_skips_itemslot_and_mb_unhydrated_repolls_ko_en(self) -> None:
        for lang, occupied_tok in (('ko', '점유됨'), ('en', 'Occupied')):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Outfitting3App occupied ItemSlot idle repoll skipped once announced & header announced.
                clock = _FakeClock(10.0)
                slot_snap = _make_snap(
                    'Outfitting3App', control_class='itemRenderers::ItemSlot',
                    texts=('Class 1', occupied_tok), slot_id=4500,
                )
                outf_root = _make_empty_root(
                    outfitting=OutfittingRootView(
                        ship_name='Cobra Mk III', credits_balance=50000, insurance_cost=2500,
                        stored_modules_count=0, max_stored_modules=200, ship_is_hot=False,
                        invalid_slot_reason='', groups=(), items_by_category={},
                    ),
                )
                root_calls = 0
                iters = [0]

                class _OutfReader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        return slot_snap, clock.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx, **kwargs):
                        nonlocal root_calls
                        root_calls += 1
                        return outf_root, clock.monotonic_ns()

                    def close(self):
                        return CLOSED

                prov = _make_provider(_OutfReader(), gui_focus=5)

                def _wait_outf(_epoch, _delay, *, ui_press_epoch=None):
                    if iters[0] == 0:
                        prov._announced_sig = slot_snap.signature
                        prov._prev_announced = slot_snap
                        prov._outfitting_header_announced = True
                    iters[0] += 1
                    clock.advance(2.5)
                    if iters[0] >= 3:
                        prov._cancel.set()

                prov._wait_slice = _wait_outf
                prov._poll_native_status_and_requests = lambda *_a: False
                prov._poll_cockpit_monitors = lambda *_a: False
                with patch.object(polling, 'time', clock):
                    prov._run()
                self.assertEqual(root_calls, 1)

                # 2. Outfitting3App still retries on identical signature while header is NOT yet announced.
                clock_h = _FakeClock(20.0)
                empty_outf = _make_empty_root(outfitting=None)
                root_calls_h = 0
                iters_h = [0]

                class _OutfPendingReader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        return slot_snap, clock_h.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx, **kwargs):
                        nonlocal root_calls_h
                        root_calls_h += 1
                        return empty_outf, clock_h.monotonic_ns()

                    def close(self):
                        return CLOSED

                prov_h = _make_provider(_OutfPendingReader(), gui_focus=5)

                def _wait_outf_h(_epoch, _delay, *, ui_press_epoch=None):
                    if iters_h[0] == 0:
                        prov_h._announced_sig = slot_snap.signature
                        prov_h._prev_announced = slot_snap
                        prov_h._outfitting_header_announced = False
                    iters_h[0] += 1
                    clock_h.advance(0.6)
                    if iters_h[0] >= 2:
                        prov_h._cancel.set()

                prov_h._wait_slice = _wait_outf_h
                prov_h._poll_native_status_and_requests = lambda *_a: False
                prov_h._poll_cockpit_monitors = lambda *_a: False
                with patch.object(polling, 'time', clock_h):
                    prov_h._run()
                self.assertEqual(root_calls_h, 2)

                # 3. MissionBoardApp mb_unhydrated idle repoll skipped once announced;
                #    moving to a new category (different signature) still refreshes.
                clock_m = _FakeClock(30.0)
                mb_1 = _make_snap(
                    'MissionBoardApp', control_class='MissionCategoryButton', texts=('Transport', '3', '/5'),
                )
                mb_2 = _make_snap(
                    'MissionBoardApp', control_class='MissionCategoryButton', texts=('Combat', '2', '/4'), focused_index=1,
                )
                unhydrated_mb = _make_empty_root(
                    mission_board=MissionBoardRootView(
                        commander_name='', credits_text='', missions_progress='0/20',
                        cargo_capacity='', jump_range_text='', status='DigestRecieved',
                        depot_available=0, complete_available=0, categories=(),
                    ),
                )
                mb_calls = 0
                mb_snaps = [mb_1, mb_1, mb_2]
                mb_idx = [0]

                class _MbReader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        return mb_snaps[mb_idx[0]], clock_m.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx, **kwargs):
                        nonlocal mb_calls
                        mb_calls += 1
                        return unhydrated_mb, clock_m.monotonic_ns()

                    def close(self):
                        return CLOSED

                prov_m = _make_provider(_MbReader(), gui_focus=5)

                def _wait_mb(_epoch, _delay, *, ui_press_epoch=None):
                    if mb_idx[0] == 0:
                        prov_m._announced_sig = mb_1.signature
                        prov_m._prev_announced = mb_1
                    mb_idx[0] += 1
                    clock_m.advance(0.5)
                    if mb_idx[0] >= len(mb_snaps):
                        prov_m._cancel.set()

                prov_m._wait_slice = _wait_mb
                prov_m._poll_native_status_and_requests = lambda *_a: False
                prov_m._poll_cockpit_monitors = lambda *_a: False
                with patch.object(polling, 'time', clock_m):
                    prov_m._run()
                self.assertEqual(mb_calls, 2)


class RequestAndMonitorPollingTests(unittest.TestCase):
    def test_data_flow_defers_past_3s_on_fresh_press_or_settle_and_refreshes_when_settled(self) -> None:
        clock = _FakeClock(100.0)

        class _Gate:
            def __init__(self, epoch: int, press: tuple[int, int], keys_held: bool = False) -> None:
                self.epoch = epoch
                self.press = press
                self.keys_held = keys_held

            def status(self):
                return {'epoch': self.epoch, 'foreground': True, 'keys_held': self.keys_held}

            def ui_press_epoch(self):
                return self.press

        class _Reader:
            def __init__(self) -> None:
                self.df_calls = 0

            def read_data_flow_snapshot(self, *_a, **_kw):
                self.df_calls += 1
                return SimpleNamespace(), [], clock.monotonic_ns()

        def _ls(age_s: float) -> _PollLoopState:
            ls = _PollLoopState()
            ls.last_native_status_poll = clock.now_s
            ls.last_ship_state_poll = clock.now_s
            ls.last_data_flow_poll = clock.now_s - age_s
            return ls

        with patch.object(request_polling, 'time', clock):
            # Fresh press_now != cur_press_seen defers even at elapsed_df=5.0s.
            h = _make_request_harness(gate=_Gate(2, (1, 2)), settle_retries=0, epoch_seen=2, press_seen=(1, 1))
            r = _Reader()
            h._poll_native_status_and_requests(r, _ls(5.0), True)
            self.assertEqual(r.df_calls, 0)

            # Pending settle retries defer even at elapsed_df=5.0s when press_now matches.
            h2 = _make_request_harness(gate=_Gate(2, (1, 2)), settle_retries=3, epoch_seen=2, press_seen=(1, 2))
            r2 = _Reader()
            h2._poll_native_status_and_requests(r2, _ls(5.0), True)
            self.assertEqual(r2.df_calls, 0)

            # Once settled (cur_settle==0, press_now==cur_press_seen), keys_held defers < 3.0s and runs >= 3.0s.
            h3 = _make_request_harness(
                gate=_Gate(3, (1, 2), keys_held=True), settle_retries=0, epoch_seen=2, press_seen=(1, 2),
            )
            r3 = _Reader()
            h3._poll_native_status_and_requests(r3, _ls(2.0), True)
            self.assertEqual(r3.df_calls, 0)
            h3._poll_native_status_and_requests(r3, _ls(3.5), True)
            self.assertEqual(r3.df_calls, 1)

            # Unfocused game (fg_ns=False) never starves DataFlowHub on stale settle retries.
            h4 = _make_request_harness(gate=_Gate(2, (1, 2)), settle_retries=3, epoch_seen=2, press_seen=(1, 2))
            r4 = _Reader()
            h4._poll_native_status_and_requests(r4, _ls(2.5), False)
            self.assertEqual(r4.df_calls, 1)

            # A build with one hub-backed table is polled; a build with none is not.
            fake_build = 'f' * 64
            route_tables = (KNOWN_ROUTE_POOLS_BY_BUILD, ROUTE_SENTINEL_OFFSET_BY_BUILD)
            for tables, calls in ((route_tables, 1), ((), 0)):
                with ExitStack() as stack:
                    for table in tables:
                        stack.enter_context(patch.dict(table, {fake_build: table[VERIFIED_DF_BUILD]}))
                    h5 = _make_request_harness(gate=None)
                    h5._context = SimpleNamespace(build_id=fake_build)
                    r5 = _Reader()
                    h5._poll_native_status_and_requests(r5, _ls(5.0), False)
                    self.assertEqual(r5.df_calls, calls)

    def test_live_status_is_read_only_on_builds_with_ship_pools(self) -> None:
        # Without ship pools, ShipStateHub.read_status fails its identity check, and
        # invalidate() wipes the radar, docking and collision caches.
        clock = _FakeClock(100.0)

        class _Reader:
            def __init__(self) -> None:
                self.status_calls = 0

            def read_live_status(self, _ctx):
                self.status_calls += 1
                return None

        for build, calls in ((VERIFIED_DF_BUILD, 1), ('f' * 64, 0), (None, 0)):
            with self.subTest(build=build), patch.object(request_polling, 'time', clock):
                h = _make_request_harness(active_ui=False)
                h._context = SimpleNamespace(build_id=build)
                r = _Reader()
                ls = _PollLoopState()
                ls.last_native_status_poll = clock.now_s - 1.0
                ls.last_ship_state_poll = clock.now_s
                ls.last_data_flow_poll = clock.now_s
                h._poll_native_status_and_requests(r, ls, False)
                self.assertEqual(r.status_calls, calls)

    def test_request_polling_relaxes_docked_landed_ship_state_and_post_stamps(self) -> None:
        clock = _FakeClock(200.0)
        in_ship = 1 << 24

        class _Reader:
            def __init__(self, ship_dur: float = 0.0, df_dur: float = 0.0, fail: bool = False) -> None:
                self.ship_calls = 0
                self.df_calls = 0
                self.ship_dur = ship_dur
                self.df_dur = df_dur
                self.fail = fail

            def read_ship_state_snapshot(self, *_a, **_kw):
                self.ship_calls += 1
                clock.advance(self.ship_dur)
                if self.fail:
                    raise RuntimeError('ship_boom')
                return SimpleNamespace(tag='ship'), clock.monotonic_ns()

            def read_data_flow_snapshot(self, *_a, **_kw):
                self.df_calls += 1
                clock.advance(self.df_dur)
                if self.fail:
                    raise RuntimeError('df_boom')
                return SimpleNamespace(tag='df'), [], clock.monotonic_ns()

        with patch.object(request_polling, 'time', clock):
            # Docked or landed with cached ship: skipped at 3.0s, refreshed at 5.0s.
            for extra_flag in (1, 2):
                h = _make_request_harness(
                    active_ui=False, last_status=SimpleNamespace(flags=in_ship | extra_flag), last_ship=SimpleNamespace(),
                )
                r = _Reader()
                ls = _PollLoopState()
                ls.last_native_status_poll = clock.now_s
                ls.last_data_flow_poll = clock.now_s - 2.0
                ls.last_ship_state_poll = clock.now_s - 3.0
                h._poll_native_status_and_requests(r, ls, True)
                self.assertEqual(r.ship_calls, 0)
                ls.last_data_flow_poll = clock.now_s - 2.0
                ls.last_ship_state_poll = clock.now_s - 5.0
                h._poll_native_status_and_requests(r, ls, True)
                self.assertEqual(r.ship_calls, 1)

            # Docked with cur_ship is None -> immediate initial read even when ship_elapsed < 1.0.
            h_init = _make_request_harness(
                active_ui=False, last_status=SimpleNamespace(flags=in_ship | 1), last_ship=None,
            )
            r_init = _Reader()
            ls_init = _PollLoopState()
            ls_init.last_native_status_poll = clock.now_s
            ls_init.last_data_flow_poll = clock.now_s - 2.0
            ls_init.last_ship_state_poll = clock.now_s - 0.5
            h_init._poll_native_status_and_requests(r_init, ls_init, True)
            self.assertEqual(r_init.ship_calls, 1)

            # No status flags. A build with ship pools but no native status still refreshes ship
            # telemetry every 5.0s. A build without ship pools never calls ShipStateHub, whose
            # identity check would wipe the cockpit caches. A full build is unchanged.
            fake_build = 'f' * 64
            route = {fake_build: KNOWN_ROUTE_POOLS_BY_BUILD[VERIFIED_DF_BUILD]}
            sentinel = {fake_build: ROUTE_SENTINEL_OFFSET_BY_BUILD[VERIFIED_DF_BUILD]}
            pools = {fake_build: KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[VERIFIED_DF_BUILD]}
            cached = SimpleNamespace()
            for build, ship_pools, last_ship, elapsed, calls in (
                (fake_build, pools, cached, 3.0, 0),
                (fake_build, pools, cached, 5.0, 1),
                (fake_build, {}, cached, 5.0, 0),
                (fake_build, {}, None, 5.0, 0),
                (VERIFIED_DF_BUILD, {}, cached, 5.0, 0),
            ):
                with patch.dict(KNOWN_ROUTE_POOLS_BY_BUILD, route), \
                        patch.dict(ROUTE_SENTINEL_OFFSET_BY_BUILD, sentinel), \
                        patch.dict(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, ship_pools):
                    h_ns = _make_request_harness(active_ui=False, last_status=None, last_ship=last_ship)
                    h_ns._context = SimpleNamespace(build_id=build)
                    r_ns = _Reader()
                    ls_ns = _PollLoopState()
                    ls_ns.last_native_status_poll = clock.now_s
                    ls_ns.last_data_flow_poll = clock.now_s - 2.0
                    ls_ns.last_ship_state_poll = clock.now_s - elapsed
                    h_ns._poll_native_status_and_requests(r_ns, ls_ns, True)
                    self.assertEqual(
                        (r_ns.ship_calls, r_ns.df_calls), (calls, 1), (build[:4], bool(ship_pools), elapsed)
                    )

            # Post-stamping on slow calls (and on exception).
            for fail in (False, True):
                clock.now_s = 300.0
                h_slow = _make_request_harness(
                    active_ui=False, last_status=SimpleNamespace(flags=in_ship), last_ship=SimpleNamespace(),
                )
                r_slow = _Reader(ship_dur=1.5, df_dur=2.25, fail=fail)
                ls_slow = _PollLoopState()
                ls_slow.last_native_status_poll = 300.0
                ls_slow.last_data_flow_poll = 295.0
                ls_slow.last_ship_state_poll = 295.0
                h_slow._poll_native_status_and_requests(r_slow, ls_slow, True)
                self.assertEqual(ls_slow.last_ship_state_poll, 301.5)
                self.assertEqual(ls_slow.last_data_flow_poll, 303.75)

    def test_monitor_polling_ship_state_gating_and_all_post_stamps(self) -> None:
        clock = _FakeClock(500.0)
        in_ship = 1 << 24

        class _SlowMonitorReader:
            def __init__(self, fail: bool = False) -> None:
                self.ship_calls = 0
                self.fail = fail

            def _tick(self, dt: float, payload):
                clock.advance(dt)
                if self.fail:
                    raise RuntimeError('boom')
                return payload

            def read_ship_state_snapshot(self, *_a, **_kw):
                self.ship_calls += 1
                return self._tick(0.4, (SimpleNamespace(), clock.monotonic_ns()))

            def read_ship_computer(self, *_a, **_kw):
                return self._tick(0.5, (SimpleNamespace(log_last_index=1), clock.monotonic_ns()))

            def read_hud(self, *_a, **_kw):
                return self._tick(0.6, (SimpleNamespace(), clock.monotonic_ns()))

            def read_orbital(self, *_a, **_kw):
                return self._tick(0.7, (SimpleNamespace(altitude_text='10km'), clock.monotonic_ns()))

            def read_docking_pad(self, *_a, **_kw):
                return self._tick(0.8, (SimpleNamespace(), clock.monotonic_ns()))

            def read_collision_spatial(self, *_a, **_kw):
                return self._tick(0.9, (SimpleNamespace(), clock.monotonic_ns()))

            def read_radar_snapshot(self, *_a, **_kw):
                return self._tick(1.0, (SimpleNamespace(), clock.monotonic_ns()))

            def read_combat_hud(self, *_a, **_kw):
                return self._tick(0.3, (SimpleNamespace(), clock.monotonic_ns()))

            def read_survival_hud(self, *_a, **_kw):
                return self._tick(0.2, (SimpleNamespace(), clock.monotonic_ns()))

        with patch.object(monitor_polling, 'time', clock):
            # Not in_ship + cur_ship cached -> skipped.
            h_foot = _make_monitor_harness(last_status=SimpleNamespace(flags=0), last_ship=SimpleNamespace())
            r_foot = _SlowMonitorReader()
            ls_foot = _PollLoopState()
            h_foot._poll_cockpit_monitors(r_foot, ls_foot, _base_monitor_cfg(), True)
            self.assertEqual(r_foot.ship_calls, 0)

            # Not in_ship + cur_ship None -> allowed.
            h_foot_init = _make_monitor_harness(last_status=SimpleNamespace(flags=0), last_ship=None)
            r_foot_init = _SlowMonitorReader()
            ls_foot_init = _PollLoopState()
            h_foot_init._poll_cockpit_monitors(r_foot_init, ls_foot_init, _base_monitor_cfg(), True)
            self.assertEqual(r_foot_init.ship_calls, 1)

            # Docked or landed + cur_ship cached -> 5.0s interval (skip at 3.0s, run at 5.0s).
            for extra_flag in (1, 2):
                clock.now_s = 600.0
                h_d = _make_monitor_harness(
                    last_status=SimpleNamespace(flags=in_ship | extra_flag), last_ship=SimpleNamespace(),
                )
                r_d = _SlowMonitorReader()
                ls_d = _PollLoopState()
                ls_d.last_ship_state_poll = 597.0
                h_d._poll_cockpit_monitors(r_d, ls_d, _base_monitor_cfg(), True)
                self.assertEqual(r_d.ship_calls, 0)
                clock.now_s = 602.0
                h_d._poll_cockpit_monitors(r_d, ls_d, _base_monitor_cfg(), True)
                self.assertEqual(r_d.ship_calls, 1)
                self.assertAlmostEqual(ls_d.last_ship_state_poll, 602.4)

            # All monitor blocks post-stamp (both success and exception paths).
            for fail in (False, True):
                clock.now_s = 1000.0
                h_all = _make_monitor_harness(
                    last_status=SimpleNamespace(flags=in_ship), last_ship=SimpleNamespace(),
                )
                r_all = _SlowMonitorReader(fail=fail)
                ls_all = _PollLoopState()
                cfg = _base_monitor_cfg(
                    sc_monitor=True,
                    hud_monitor=True,
                    orbital_monitor=True,
                    docking_monitor=True,
                    collision_monitor=True,
                    radar_monitor=True,
                    cs_monitor=True,
                )
                h_all._poll_cockpit_monitors(r_all, ls_all, cfg, True)
                self.assertAlmostEqual(ls_all.last_ship_state_poll, 1000.4)
                self.assertAlmostEqual(ls_all.last_sc_monitor_poll, 1000.9)
                self.assertAlmostEqual(ls_all.last_hud_monitor_poll, 1001.5)
                self.assertAlmostEqual(ls_all.last_orbital_monitor_poll, 1002.2)
                self.assertAlmostEqual(ls_all.last_orbital_full_attempt, 1002.2)
                self.assertAlmostEqual(ls_all.last_docking_monitor_poll, 1003.0)
                self.assertAlmostEqual(ls_all.last_collision_monitor_poll, 1003.9)
                self.assertAlmostEqual(ls_all.last_radar_monitor_poll, 1004.9)
                self.assertAlmostEqual(ls_all.last_cs_monitor_poll, 1005.4)


class WakeAndReaderHotpathTests(unittest.TestCase):
    def test_wait_for_epoch_change_and_wait_slice_honor_wake_event(self) -> None:
        gate = InputEpochGate(CONTEXT, object())
        gate.bind()
        epoch = gate.status()['epoch']
        cancelled = threading.Event()
        wake = threading.Event()

        # Pre-set wake returns immediately without waiting for timeout.
        wake.set()
        t0 = time.monotonic()
        gate.wait_for_epoch_change(epoch, 5.0, cancelled=cancelled, wake=wake)
        self.assertLess(time.monotonic() - t0, 0.5)

        # Setting wake + wake_waiters() unblocks a waiting thread promptly.
        wake.clear()
        done = threading.Event()

        def _waiter() -> None:
            gate.wait_for_epoch_change(epoch, 5.0, cancelled=cancelled, wake=wake)
            done.set()

        th = threading.Thread(target=_waiter, daemon=True)
        th.start()
        deadline = time.monotonic() + 2.0
        while not done.is_set() and time.monotonic() < deadline:
            wake.set()
            gate.wake_waiters()
            done.wait(0.01)
        th.join(1.0)
        self.assertTrue(done.is_set())

        # _wait_slice passes wake=self._wake and returns immediately when wake is set during wait.
        seen_kwargs: list[dict] = []
        status_calls = [0]
        wake_ev = threading.Event()

        class _StubGate:
            def wait_for_epoch_change(self, ep, step, *, cancelled, wake=None):
                seen_kwargs.append({'ep': ep, 'cancelled': cancelled, 'wake': wake})
                wake_ev.set()

            def status(self):
                status_calls[0] += 1
                return {'epoch': epoch}

        class _SliceHarness(transitions.TransitionsMixin):
            def __init__(self) -> None:
                self._cancel = threading.Event()
                self._host_stop = threading.Event()
                self._wake = wake_ev
                self._input_gate = _StubGate()

        sh = _SliceHarness()
        sh._wait_slice(epoch, 1.0)
        self.assertEqual(len(seen_kwargs), 1)
        self.assertIs(seen_kwargs[0]['wake'], wake_ev)
        self.assertEqual(status_calls[0], 0)

    def test_ensure_session_discards_leaked_packet_before_closing(self) -> None:
        class _FakeSession:
            def __init__(self, *, packet_id=1, supports_discard=True, failed=False, closed=False, mode='clear') -> None:
                self.packet_id = packet_id
                self.supports_packet_discard = supports_discard
                self.connection_failed = failed
                self.closed = closed
                self.mode = mode
                self.discard_calls = 0

            def discard(self):
                self.discard_calls += 1
                if self.mode == 'clear':
                    self.packet_id = None
                elif self.mode == 'raise':
                    raise RuntimeError('discard_failed')
                elif self.mode == 'fail_conn':
                    self.packet_id = None
                    self.connection_failed = True
                elif self.mode == 'stuck':
                    pass

        for name, kwargs, expect_discard, expect_close in (
            ('healthy_discard_clears', dict(packet_id=7, supports_discard=True, mode='clear'), 1, 0),
            ('discard_raises', dict(packet_id=7, supports_discard=True, mode='raise'), 1, 1),
            ('discard_marks_failed', dict(packet_id=7, supports_discard=True, mode='fail_conn'), 1, 1),
            ('discard_leaves_packet', dict(packet_id=7, supports_discard=True, mode='stuck'), 1, 1),
            ('unsupported_discard', dict(packet_id=7, supports_discard=False), 0, 1),
            ('already_failed', dict(packet_id=7, supports_discard=True, failed=True), 0, 1),
            ('already_closed', dict(packet_id=7, supports_discard=True, closed=True), 0, 1),
        ):
            with self.subTest(case=name):
                r = ui_reader._DefaultScaleformReader(Path('C:/synthetic'))
                sess = _FakeSession(**kwargs)
                r._session = sess
                r._cache = object()
                close_calls = [0]

                def _fake_close():
                    close_calls[0] += 1
                    r._session = None
                    return CLOSED

                r.close = _fake_close
                if expect_close == 0:
                    got_sess, _got_cache = r._ensure_session(CONTEXT)
                    self.assertIs(got_sess, sess)
                else:
                    sentinel_err = RuntimeError('stop_before_spawn')
                    with patch.object(collector_loader, '_resolve_collector_binary', side_effect=sentinel_err):
                        with self.assertRaises(RuntimeError) as cm:
                            r._ensure_session(CONTEXT)
                    self.assertIs(cm.exception, sentinel_err)
                self.assertEqual(sess.discard_calls, expect_discard)
                self.assertEqual(close_calls[0], expect_close)

    def test_read_hud_scopes_ship_state_fallback_to_requested_topic(self) -> None:
        cases = (
            ('distance', HudTelemetrySnapshot(target_distance='1.5km', validated=True), False),
            ('distance', HudTelemetrySnapshot(speed_text='100', heat_text='40%', validated=True), True),
            ('speed', HudTelemetrySnapshot(speed_text='120', validated=True), False),
            ('speed', HudTelemetrySnapshot(target_distance='1.5km', heat_text='40%', validated=True), True),
            ('vitals', HudTelemetrySnapshot(heat_text='42%', validated=True), False),
            ('vitals', HudTelemetrySnapshot(speed_text='120', target_distance='1.5km', validated=True), True),
            ('summary', HudTelemetrySnapshot(speed_text='120', heat_text='42%', target_distance='1.5km', validated=True), False),
            ('summary', HudTelemetrySnapshot(speed_text='120', heat_text='42%', validated=True), True),
            ('all', HudTelemetrySnapshot(speed_text='120', heat_text='42%', target_distance='1.5km', validated=True), False),
            ('all', HudTelemetrySnapshot(speed_text='120', target_distance='1.5km', validated=True), True),
            ('distance', None, True),
            ('combat', HudTelemetrySnapshot(validated=True), False),
        )
        for topic, snap, expect_fallback in cases:
            with self.subTest(topic=topic, snap=snap):
                r = ui_reader._DefaultScaleformReader(Path('C:/synthetic'))
                fake_handler = SimpleNamespace(read_hud_telemetry=lambda *_a, **_kw: snap)
                fallback_calls = [0]

                def _fake_ship(*_a, **_kw):
                    fallback_calls[0] += 1
                    return SimpleNamespace(best_speed_m_s=150.0, best_heat_percent=35.0, heat=None, nav_target=None), 1

                r.read_ship_state_snapshot = _fake_ship
                with patch.object(collector_loader, '_scaleform_handler', return_value=fake_handler), \
                        patch.object(r, '_ensure_session', return_value=(object(), object())):
                    res = r.read_hud(CONTEXT, topic=topic, max_attempts=1)
                self.assertEqual(fallback_calls[0], 1 if expect_fallback else 0)
                if snap is not None:
                    self.assertIsNotNone(res)

    def test_reader_close_retains_session_on_failure_and_blocks_replacement_spawn(self) -> None:
        from elite_access.native_client import NativeReadError
        from elite_access.ui import collector_loader, reader as ui_reader

        class _FlakyExitSession:
            def __init__(self, *, exit_raises=False, leave_child=False, leave_open=False, live_thread=False) -> None:
                self.packet_id = None
                self.connection_failed = True
                self.closed = False
                self.supports_packet_discard = False
                self.exit_raises = exit_raises
                self.leave_child = leave_child
                self.leave_open = leave_open
                self.child = object() if leave_child else None
                self.reader_thread = SimpleNamespace(is_alive=lambda: live_thread) if live_thread else None
                self.exit_calls = 0

            def __exit__(self, *_args):
                self.exit_calls += 1
                if self.exit_raises:
                    raise OSError('collector_terminate_failed')
                if not self.leave_open:
                    self.closed = True
                if not self.leave_child:
                    self.child = None

        # Case 1: __exit__ raises -> retain same session, block replacement spawn, retry closes same session.
        r = ui_reader._DefaultScaleformReader(Path('C:/synthetic'))
        sess = _FlakyExitSession(exit_raises=True)
        r._session = sess
        proof1 = r.close()
        self.assertFalse(proof1.complete)
        self.assertIs(r._session, sess)
        self.assertEqual(sess.exit_calls, 1)

        with patch.object(collector_loader, '_resolve_collector_binary') as spawn_mock:
            with self.assertRaises(NativeReadError):
                r._ensure_session(CONTEXT)
        spawn_mock.assert_not_called()
        self.assertIs(r._session, sess)
        self.assertEqual(sess.exit_calls, 2)

        sess.exit_raises = False
        proof2 = r.close()
        self.assertTrue(proof2.complete)
        self.assertIsNone(r._session)
        self.assertEqual(sess.exit_calls, 3)

        # Case 2: __exit__ returns cleanly but leaves child / open / live thread -> still incomplete & retained.
        for label, kw in (
            ('child_present', dict(leave_child=True)),
            ('still_open', dict(leave_open=True)),
            ('reader_thread_alive', dict(live_thread=True)),
        ):
            with self.subTest(case=label):
                r2 = ui_reader._DefaultScaleformReader(Path('C:/synthetic'))
                s2 = _FlakyExitSession(**kw)
                r2._session = s2
                p = r2.close()
                self.assertFalse(p.complete)
                self.assertIs(r2._session, s2)
                with patch.object(collector_loader, '_resolve_collector_binary') as spawn_mock:
                    with self.assertRaises(NativeReadError):
                        r2._ensure_session(CONTEXT)
                spawn_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
