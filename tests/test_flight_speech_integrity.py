"""Unit tests for Stage 1 (speech integrity & focus-cancel precision) and Stage 2 (flight-axis OS auto-repeat filter)."""
from __future__ import annotations

import threading
from types import SimpleNamespace
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard_input import DashboardKeyGate
from elite_access.protocol import SpeechLease, SpeechMessage
from elite_access.runtime import ProductWorker
from elite_access.speech_service import PrismBackend, SpeechService
from elite_access.ui import UIProvider


class _FakePrismImpl:
    def __init__(self, *, name: str = 'NVDA') -> None:
        self.name = name
        self.features = SimpleNamespace(
            is_supported_at_runtime=True,
            supports_braille=True,
            supports_stop=True,
        )
        self.spoken: list[tuple[str, bool]] = []
        self.stopped = 0
        self.gate = threading.Event()
        self.gate.set()

    def speak(self, text: str, interrupt: bool = False) -> None:
        self.gate.wait(2.0)
        self.spoken.append((text, bool(interrupt)))

    def braille(self, text: str) -> None:
        return None

    def stop(self) -> None:
        self.stopped += 1


class _FakePrismModule:
    def __init__(self, impl: _FakePrismImpl) -> None:
        self._impl = impl

    def Context(self):
        impl = self._impl
        return SimpleNamespace(create_best=lambda: impl, create=lambda _bid: impl)


def _msg(text: str, *, priority: int = 50, key: str = 'k', scope: str | None = 'status') -> SpeechMessage:
    lease = None
    if scope is not None:
        lease = SpeechLease(
            'a' * 64, 'sess', 1, scope, 0,
            '2026-12-09T00:00:00+00:00', '2026-12-09T01:00:00+00:00',
        )
    return SpeechMessage(text, priority, key, live_eligible=True, lease=lease)


def _wait_count(spoken: list, count: int, timeout: float = 2.0) -> bool:
    evt = threading.Event()
    for _ in range(int(timeout / 0.01)):
        if len(spoken) >= count:
            return True
        evt.wait(0.01)
    return len(spoken) >= count


class Stage1SpeechIntegrityTests(unittest.TestCase):
    def test_protocol_and_engine_accept_hud_query_and_flight_guidance_scopes(self) -> None:
        eng = AccessibilityEngine(live=True)
        eng.reset_session('build-1', 'sess-1')
        m_q = eng.make_message('Speed 50%', 55, 'hud:speed:1', scope='hud_query')
        m_g = eng.make_message('Right 45 degrees', 46, 'beacon:countdown:45:1', scope='flight_guidance')
        self.assertTrue(eng.message_is_current(m_q))
        self.assertTrue(eng.message_is_current(m_g))
        # Bumping dashboard revision invalidates dashboard messages only, never hud_query or flight_guidance.
        m_d = eng.make_message('Dashboard open', 60, 'dashboard:open', scope='dashboard')
        eng.bump_dashboard_revision()
        self.assertFalse(eng.message_is_current(m_d))
        self.assertTrue(eng.message_is_current(m_q))
        self.assertTrue(eng.message_is_current(m_g))

    def test_consecutive_warnings_and_critical_alerts_do_not_clip_each_other(self) -> None:
        impl = _FakePrismImpl()
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        svc = SpeechService(backend, is_current=lambda _m: True)
        try:
            # 1. Menu focus speaks with interrupt=True.
            svc.enqueue([_msg('Navigation', priority=50, key='menu-1', scope='current_menu')])
            self.assertTrue(_wait_count(impl.spoken, 1))
            self.assertEqual(impl.spoken[-1], ('Navigation', True))

            # 2. First WARNING (80) cuts off stale menu focus (interrupt=True).
            svc.enqueue([_msg('Overheating', priority=80, key='warn-1', scope='status')])
            self.assertTrue(_wait_count(impl.spoken, 2))
            self.assertEqual(impl.spoken[-1], ('Overheating', True))

            # 3. Second WARNING (85) right behind it must NOT clip the first warning (interrupt=False).
            svc.enqueue([_msg('Fuel low', priority=85, key='warn-2', scope='status')])
            self.assertTrue(_wait_count(impl.spoken, 3))
            self.assertEqual(impl.spoken[-1], ('Fuel low', False))

            # 4. First CRITICAL (100) interrupts immediately (interrupt=True).
            svc.enqueue([_msg('Shields offline', priority=100, key='crit-1', scope='status')])
            self.assertTrue(_wait_count(impl.spoken, 4))
            self.assertEqual(impl.spoken[-1], ('Shields offline', True))

            # 5. Immediate back-to-back CRITICAL (100) queues cleanly (interrupt=False) so both play!
            svc.enqueue([_msg('Hull damage', priority=100, key='crit-2', scope='status')])
            self.assertTrue(_wait_count(impl.spoken, 5))
            self.assertEqual(impl.spoken[-1], ('Hull damage', False))
        finally:
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_flight_guidance_and_hud_query_interrupt_and_focus_cancel_boundaries(self) -> None:
        impl = _FakePrismImpl()
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        svc = SpeechService(backend, is_current=lambda _m: True)
        try:
            # 1. Flight guidance never clips warnings and is never cancelled by interrupt_focus().
            svc.enqueue([_msg('Overheating', priority=80, key='w1', scope='status')])
            self.assertTrue(_wait_count(impl.spoken, 1))
            svc.enqueue([_msg('Right 30 degrees', priority=46, key='g1', scope='flight_guidance')])
            self.assertTrue(_wait_count(impl.spoken, 2))
            self.assertEqual(impl.spoken[-1], ('Right 30 degrees', False))
            self.assertFalse(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(impl.stopped, 0)

            # 2. HUD query after a recent WARNING does not clip the warning (interrupt=False),
            #    while consecutive HUD queries after focus/query stay snappy.
            svc.enqueue([_msg('Thermal alert', priority=80, key='w2', scope='status')])
            self.assertTrue(_wait_count(impl.spoken, 3))
            svc.enqueue([_msg('Speed 75%', priority=55, key='q1', scope='hud_query')])
            self.assertTrue(_wait_count(impl.spoken, 4))
            self.assertEqual(impl.spoken[-1], ('Speed 75%', False))
            self.assertFalse(svc.interrupt_focus(reason='navigation_keydown'))

            # 3. Real dashboard focus speaks with interrupt=True and IS cancelled by interrupt_focus().
            svc.enqueue([_msg('Dashboard, Flight', priority=60, key='d1', scope='dashboard')])
            self.assertTrue(_wait_count(impl.spoken, 5))
            self.assertEqual(impl.spoken[-1], ('Dashboard, Flight', True))
            self.assertTrue(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(impl.stopped, 1)
        finally:
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_flight_guidance_pending_slot_replaces_stale_step(self) -> None:
        impl = _FakePrismImpl()
        impl.gate.clear()
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        svc = SpeechService(backend, is_current=lambda _m: True)
        try:
            svc.enqueue([_msg('Holding', priority=50, key='hold', scope='status')])
            for _ in range(50):
                if svc.status()['active_key'] == 'hold':
                    break
                threading.Event().wait(0.01)
            svc.enqueue([_msg('Right 60 degrees', priority=46, key='g60', scope='flight_guidance')])
            svc.enqueue([_msg('Right 45 degrees', priority=46, key='g45', scope='flight_guidance')])
            impl.gate.set()
            self.assertTrue(_wait_count(impl.spoken, 2))
            self.assertEqual(impl.spoken, [('Holding', False), ('Right 45 degrees', False)])
        finally:
            impl.gate.set()
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_ui_provider_live_focus_for_cancel_ignores_cockpit_absent_history(self) -> None:
        provider = object.__new__(UIProvider)
        provider._lock = threading.Lock()
        provider._paused_for_dashboard = False
        provider._gui_focus = None
        provider._cockpit_ui_absent_confirmed = True
        provider._current_snapshot = None
        provider._prev_announced = SimpleNamespace(signature='stale-menu')
        # Pure cockpit with confirmed UI absence -> must NOT cancel speech on flight keys.
        self.assertFalse(provider.has_live_ui_focus_for_cancel())

        # Active pause/main menu (cockpit_ui_absent_confirmed=False) -> MUST cancel.
        provider._cockpit_ui_absent_confirmed = False
        self.assertTrue(provider.has_live_ui_focus_for_cancel())

        # Active cockpit panel / station / map (_gui_focus=1) -> MUST cancel even if absent flag were set.
        provider._cockpit_ui_absent_confirmed = True
        provider._gui_focus = 1
        self.assertTrue(provider.has_live_ui_focus_for_cancel())

        # Paused for '/' dashboard -> UI provider yields to dashboard_gate.
        provider._paused_for_dashboard = True
        self.assertFalse(provider.has_live_ui_focus_for_cancel())


class Stage2FlightRepeatFilterTests(unittest.TestCase):
    def test_pure_flight_axis_repeat_swallows_repeats_only_and_never_sticks_keyup(self) -> None:
        gate = DashboardKeyGate()
        vk_j = ord('J')
        vk_b = ord('B')
        gate.configure_flight_repeat_filter(active=True, axis_vks={vk_j})

        # 1st physical KEY_DOWN passes to Elite Dangerous.
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        # Subsequent OS 30 Hz auto-repeat KEY_DOWN events are swallowed before NVDA sees them.
        self.assertTrue(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertEqual(gate.status()['flight_repeat_suppressed_count'], 2)

        # KEY_UP ALWAYS passes through to Elite Dangerous so the axis never sticks.
        self.assertFalse(gate.handle_key(vk_j, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
        # Next fresh press passes through again.
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertFalse(gate.handle_key(vk_j, False, live_modifiers=(False, False, False), alt_sides=(False, False)))

        # Unrelated non-axis key is never swallowed even on repeat.
        self.assertFalse(gate.handle_key(vk_b, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertFalse(gate.handle_key(vk_b, True, live_modifiers=(False, False, False), alt_sides=(False, False)))

        # Modifier chord (Ctrl+J) is never swallowed.
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, True, False), alt_sides=(False, False)))
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, True, False), alt_sides=(False, False)))

    def test_filter_disables_cleanly_on_menu_dashboard_text_input_and_foreground_loss(self) -> None:
        gate = DashboardKeyGate()
        vk_j = ord('J')
        gate.configure_flight_repeat_filter(active=True, axis_vks={vk_j})

        # Hold J, then menu opens (active=False) -> repeats pass through normally for menu navigation.
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        gate.configure_flight_repeat_filter(active=False)
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))

        # Re-enable in flight, then text input blocks -> repeats pass through.
        gate.configure_flight_repeat_filter(active=True)
        gate.configure(text_input_blocked=True)
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        gate.configure(text_input_blocked=False)

        # Force close (foreground loss / stop) clears active flag & held state fail-closed.
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        gate.force_close()
        self.assertFalse(gate.status()['flight_repeat_active'])
        self.assertFalse(gate.handle_key(vk_j, True, live_modifiers=(False, False, False), alt_sides=(False, False)))

    def test_resolve_flight_axis_vks_uses_confirmed_unmodified_ship_bindings_only(self) -> None:
        w = object.__new__(ProductWorker)
        w.bindings = {'confirmed': False}
        self.assertEqual(w._resolve_flight_axis_vks(), frozenset())

        w.bindings = {
            'confirmed': True,
            'actions_by_context': {
                'ship': {
                    'PitchUpButton': [{'key': 'Key_I', 'modifiers': []}],
                    'PitchDownButton': [{'key': 'Key_K', 'modifiers': []}],
                    'YawLeftButton': [{'key': 'Key_LeftArrow', 'modifiers': []}],
                    'RollLeftButton': [{'key': 'Key_U', 'modifiers': ['Key_LeftShift']}],
                    'SetSpeed100': [{'key': 'Key_4', 'modifiers': []}],
                },
            },
        }
        vks = w._resolve_flight_axis_vks()
        self.assertEqual(vks, frozenset({ord('I'), ord('K'), 0x25}))
        self.assertNotIn(ord('U'), vks)
        self.assertNotIn(ord('4'), vks)

    def test_coalesce_toggle_echoes_dedups_mode_and_hardpoints_while_allowing_reversals(self) -> None:
        from elite_access.protocol import SpeechMessage
        from elite_access.runtime.speech_delivery import SpeechDeliveryMixin

        class _Host(SpeechDeliveryMixin):
            def __init__(self) -> None:
                self._coalesce_last_mono: dict[str, float] = {}

        host = _Host()
        # 1. HUD Combat mode + English Ship Computer echo -> keeps localized ship:hud_mode only
        m_ko = SpeechMessage(text='HUD 전투 모드', priority=60, key='ship:hud_mode')
        m_sc = SpeechMessage(text='Combat mode activated', priority=65, key='sc:right:1')
        kept, dropped = host._coalesce_toggle_echoes([m_sc, m_ko])
        self.assertEqual([m.key for m in kept], ['ship:hud_mode'])
        self.assertEqual(dropped, ['sc:right:1'])

        # 2. Immediate reversal to Analysis mode -> MUST speak immediately, and drop its SC echo
        m_ana = SpeechMessage(text='HUD 분석 모드', priority=60, key='ship:hud_mode')
        m_ana_sc = SpeechMessage(text='Analysis mode activated', priority=65, key='sc:right:2')
        kept2, dropped2 = host._coalesce_toggle_echoes([m_ana])
        self.assertEqual([m.key for m in kept2], ['ship:hud_mode'])
        self.assertEqual(dropped2, [])
        kept3, dropped3 = host._coalesce_toggle_echoes([m_ana_sc])
        self.assertEqual(kept3, [])
        self.assertEqual(dropped3, ['sc:right:2'])

        # 3. Switching back to Combat right after Analysis reversal -> speaks cleanly again
        kept4, dropped4 = host._coalesce_toggle_echoes([m_ko])
        self.assertEqual([m.key for m in kept4], ['ship:hud_mode'])
        self.assertEqual(dropped4, [])

        # 4. Hardpoints deploy + English echo -> deduplicated, while FSD-cancelled warning is NEVER dropped
        m_hp = SpeechMessage(text='하드포인트 전개', priority=60, key='ship:hardpoints')
        m_hp_sc = SpeechMessage(text='Hardpoints deploying', priority=50, key='sc:log:1')
        m_fsd_blk = SpeechMessage(text='Frame shift cancelled: Hardpoints deployed', priority=70, key='sc:hardpoints_block:2')
        kept5, dropped5 = host._coalesce_toggle_echoes([m_hp, m_hp_sc, m_fsd_blk])
        self.assertEqual([m.key for m in kept5], ['ship:hardpoints', 'sc:hardpoints_block:2'])
        self.assertEqual(dropped5, ['sc:log:1'])

        # 5. Immediate retract -> speaks cleanly, and English retracting echo dropped
        m_ret = SpeechMessage(text='하드포인트 수납', priority=60, key='ship:hardpoints')
        m_ret_sc = SpeechMessage(text='Hardpoints retracting', priority=70, key='sc:hardpoints_block:3')
        kept6, dropped6 = host._coalesce_toggle_echoes([m_ret, m_ret_sc])
        self.assertEqual([m.key for m in kept6], ['ship:hardpoints'])
        self.assertEqual(dropped6, ['sc:hardpoints_block:3'])

    def test_coalesce_fuel_scoop_full_same_batch_split_and_rearm(self) -> None:
        from elite_access.protocol import SpeechMessage
        from elite_access.runtime.speech_delivery import SpeechDeliveryMixin

        class _Host(SpeechDeliveryMixin):
            def __init__(self) -> None:
                self._coalesce_last_mono: dict[str, float] = {}

        for full_text, start_text in (
            ('연료 보충 완료, 항성에서 벗어나세요', '연료 스쿠핑 시작, 현재 연료 55%'),
            ('Fuel tank full, move away from the star', 'Fuel scooping started, fuel 55%'),
        ):
            with self.subTest(full_text=full_text):
                host = _Host()
                m_ship = SpeechMessage(text=full_text, priority=50, key='ship:fuel_scoop_full')
                m_flight = SpeechMessage(text=full_text, priority=70, key='flight:fuel_scoop_100:123')
                # Same batch: keeps ship:fuel_scoop_full only
                kept, dropped = host._coalesce_heat_alerts([m_flight, m_ship])
                self.assertEqual([m.key for m in kept], ['ship:fuel_scoop_full'])
                self.assertEqual(dropped, ['flight:fuel_scoop_100:123'])
                # Split call 0.2s later: still suppressed
                kept_dup, dropped_dup = host._coalesce_heat_alerts([m_flight])
                self.assertEqual(kept_dup, [])
                self.assertEqual(dropped_dup, ['flight:fuel_scoop_100:123'])
                # Brand-new scooping start re-arms the full announcement
                m_start = SpeechMessage(text=start_text, priority=10, key='ship:fuel_scoop')
                kept_rearm, dropped_rearm = host._coalesce_heat_alerts([m_start, m_ship])
                self.assertEqual([m.key for m in kept_rearm], ['ship:fuel_scoop', 'ship:fuel_scoop_full'])
                self.assertEqual(dropped_rearm, [])


if __name__ == '__main__':
    unittest.main()
