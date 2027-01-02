"""Unit and integration tests for PostJumpAvoidanceAssist and its runtime hooks."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.compass_align_assist import CompassAlignAssist
from elite_access.dashboard import ShipDashboard
from elite_access.post_jump_avoidance import (
    CLEAR_MAX_S,
    CLEAR_MIN_S,
    MAX_MANEUVER_S,
    PostJumpAvoidanceAssist,
    is_hazardous_arrival_star,
    parse_heat_percent,
    resolve_avoidance_keys,
    resolve_pitch_budget_s,
)
from elite_access.ship_feedback import ShipOperationFeedback


class _ManualClock:
    def __init__(self, start_s: float = 100.0) -> None:
        self._s = float(start_s)

    def advance(self, delta_s: float) -> None:
        self._s += float(delta_s)

    def __call__(self) -> int:
        return int(self._s * 1_000_000_000)


def _elite_access_bindings() -> dict:
    return {
        'confirmed': True,
        'actions_by_context': {
            'ship': {
                'SetSpeedZero': [{'device': 'Keyboard', 'key': 'Key_X', 'modifiers': []}],
                'SetSpeed50': [{'device': 'Keyboard', 'key': 'Key_F3', 'modifiers': []}],
                'PitchUpButton': [{'device': 'Keyboard', 'key': 'Key_I', 'modifiers': []}],
                'RollRightButton': [{'device': 'Keyboard', 'key': 'Key_Period', 'modifiers': []}],
            },
        },
    }


def _kbm_only_bindings() -> dict:
    return {
        'confirmed': True,
        'actions_by_context': {
            'ship': {
                'SetSpeedZero': [{'device': 'Keyboard', 'key': 'Key_X', 'modifiers': []}],
                'PitchUpButton': [{'device': '{NoDevice}', 'key': '', 'modifiers': []}],
            },
        },
    }


class PostJumpAvoidanceHelpersTests(unittest.TestCase):
    def test_parse_heat_percent_and_hazardous_stars(self):
        self.assertEqual(parse_heat_percent('62%'), 62.0)
        self.assertEqual(parse_heat_percent(' 48.5 % '), 48.5)
        self.assertIsNone(parse_heat_percent(None))
        self.assertIsNone(parse_heat_percent('N/A'))
        self.assertTrue(is_hazardous_arrival_star('DA'))
        self.assertTrue(is_hazardous_arrival_star('N'))
        self.assertTrue(is_hazardous_arrival_star('H'))
        self.assertFalse(is_hazardous_arrival_star('G'))
        self.assertFalse(is_hazardous_arrival_star('K'))

    def test_pitch_budget_scales_by_ship_tier_and_hazard_star(self):
        nimble = resolve_pitch_budget_s('Sidewinder')
        medium = resolve_pitch_budget_s('Asp')
        heavy = resolve_pitch_budget_s('Anaconda')
        unknown = resolve_pitch_budget_s(None)
        self.assertLess(nimble, medium)
        self.assertLess(medium, heavy)
        self.assertGreater(unknown, 1.5)
        self.assertLess(unknown, medium)
        self.assertGreater(resolve_pitch_budget_s('Sidewinder', star_class='N'), nimble)
        self.assertLessEqual(resolve_pitch_budget_s('Type9', star_class='DA'), 4.30)

    def test_resolve_avoidance_keys_respects_confirmed_unbound_keys(self):
        ea = resolve_avoidance_keys(_elite_access_bindings())
        self.assertEqual(ea['stop_speed'], ('Key_X', ()))
        self.assertEqual(ea['cruise_speed'], ('Key_F3', ()))
        self.assertEqual(ea['pitch_up'], ('Key_I', ()))
        self.assertEqual(ea['roll_right'], ('Key_Period', ()))

        kbm = resolve_avoidance_keys(_kbm_only_bindings())
        self.assertEqual(kbm['stop_speed'], ('Key_X', ()))
        self.assertIsNone(kbm['pitch_up'])
        self.assertIsNone(kbm['cruise_speed'])
        self.assertIsNone(kbm['roll_right'])


class PostJumpAvoidanceStateMachineTests(unittest.TestCase):
    def _make_assist(self, *, clock=None, bindings=None, human_probe=None, enabled=True):
        clk = clock or _ManualClock()
        sent: list[tuple[str, tuple[str, ...], float]] = []
        completed: list[str] = []

        def sender(key, mods, dur):
            sent.append((key, mods, dur))
            clk.advance(dur)
            return True

        assist = PostJumpAvoidanceAssist(
            key_sender=sender,
            human_input_probe=human_probe,
            on_complete=completed.append,
            bindings=bindings if bindings is not None else _elite_access_bindings(),
            enabled=enabled,
            clock_ns=clk,
        )
        # Prevent background thread from racing synchronous step_once() calls in unit tests.
        assist._ensure_thread_locked = lambda: None
        assist.update_context(supercruise=True, docked=False, gui_focus=0, dashboard_open=False, foreground=True)
        return assist, clk, sent, completed

    def test_full_sequence_dethrottle_pitch_clear_space_and_stop(self):
        assist, clk, sent, completed = self._make_assist()
        assist.set_ship_name('Sidewinder')
        assist.on_hyperspace_start(star_class='G')
        # Secondary Status-based start without star_class must NOT wipe StarClass.
        assist.on_hyperspace_start()
        self.assertEqual(assist.status()['star_class'], 'G')

        self.assertTrue(assist.on_hyperspace_arrival())
        # Duplicate arrival from second source (Journal vs Status) is ignored.
        self.assertFalse(assist.on_hyperspace_arrival())

        # Step 1: immediate SetSpeedZero
        res = assist.step_once()
        self.assertEqual(res[0], 'stop_speed')
        self.assertEqual(sent[-1][0], 'Key_X')
        clk.advance(0.30)
        assist.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='52%', cruise_alignment=None))

        # Pitch steps until nimble budget (1.95s) completes
        pitch_pulses = 0
        for _ in range(10):
            res = assist.step_once()
            if res is None:
                clk.advance(0.10)
                continue
            if res[0] == 'pitch_up':
                pitch_pulses += 1
                clk.advance(0.10)
            elif res[0] == 'cruise_speed':
                break
        self.assertGreaterEqual(pitch_pulses, 4)
        self.assertEqual(assist.status()['phase'], 'clear_space')
        self.assertEqual(sent[-1][0], 'Key_F3')

        # Before CLEAR_MIN_S, stays in clear_space even with cool heat
        clk.advance(1.0)
        assist.update_hud(SimpleNamespace(throttle_desired=0.5, heat_text='45%', cruise_alignment=None))
        self.assertIsNone(assist.step_once())
        self.assertEqual(assist.status()['phase'], 'clear_space')

        # After CLEAR_MIN_S with safe heat and no scooping -> SetSpeedZero -> settling -> done
        clk.advance(CLEAR_MIN_S)
        assist.update_hud(SimpleNamespace(throttle_desired=0.5, heat_text='44%', cruise_alignment=None))
        res = assist.step_once()
        self.assertEqual(res[0], 'stop_speed')
        self.assertEqual(assist.status()['phase'], 'settling')

        clk.advance(0.30)
        assist.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='42%', cruise_alignment=None))
        assist.step_once()
        self.assertEqual(assist.status()['phase'], 'idle')
        self.assertEqual(completed, ['cleared'])

    def test_thermal_and_scooping_extend_clear_space_up_to_cap(self):
        assist, clk, sent, completed = self._make_assist()
        assist.set_ship_name('Sidewinder')
        assist.on_hyperspace_arrival()
        assist.step_once()  # stop_speed
        clk.advance(0.30)
        for _ in range(10):
            res = assist.step_once()
            clk.advance(0.10)
            if res is not None and res[0] == 'cruise_speed':
                break
        self.assertEqual(assist.status()['phase'], 'clear_space')

        # At CLEAR_MIN_S + 0.5s, still scooping & hot -> must NOT stop yet.
        clk.advance(CLEAR_MIN_S + 0.5)
        assist.update_context(scooping_fuel=True)
        assist.update_hud(SimpleNamespace(throttle_desired=0.5, heat_text='68%', cruise_alignment=None))
        self.assertIsNone(assist.step_once())
        self.assertEqual(assist.status()['phase'], 'clear_space')

        # At CLEAR_MAX_S -> must stop regardless of remaining heat so ship never flies forever.
        clk.advance(CLEAR_MAX_S - CLEAR_MIN_S)
        assist.update_hud(SimpleNamespace(throttle_desired=0.5, heat_text='65%', cruise_alignment=None))
        res = assist.step_once()
        self.assertEqual(res[0], 'stop_speed')
        self.assertEqual(assist.status()['phase'], 'settling')

        clk.advance(0.30)
        assist.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='58%', cruise_alignment=None))
        assist.step_once()
        self.assertEqual(completed, ['cleared'])

    def test_heavy_ship_hazard_star_completes_within_hard_timeout(self):
        assist, clk, sent, completed = self._make_assist()
        assist.set_ship_name('Anaconda')
        assist.on_hyperspace_start(star_class='DA')
        assist.on_hyperspace_arrival()
        assist.step_once()  # stop_speed
        clk.advance(0.30)
        for _ in range(20):
            res = assist.step_once()
            clk.advance(0.08)
            if res is not None and res[0] == 'cruise_speed':
                break
        self.assertEqual(assist.status()['phase'], 'clear_space')
        clk.advance(CLEAR_MAX_S + 0.1)
        assist.update_hud(SimpleNamespace(throttle_desired=0.5, heat_text='66%', cruise_alignment=None))
        res = assist.step_once()
        self.assertEqual(res[0], 'stop_speed')
        clk.advance(0.30)
        assist.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='50%', cruise_alignment=None))
        assist.step_once()
        self.assertEqual(completed, ['cleared'])

    def test_impact_warning_triggers_silent_roll_and_pitch_evade(self):
        assist, clk, sent, completed = self._make_assist()
        assist.set_ship_name('Sidewinder')
        assist.on_hyperspace_arrival()
        assist.step_once()
        clk.advance(0.30)
        for _ in range(10):
            res = assist.step_once()
            clk.advance(0.10)
            if res is not None and res[0] == 'cruise_speed':
                break
        self.assertEqual(assist.status()['phase'], 'clear_space')

        before_len = len(sent)
        clk.advance(0.4)
        assist.update_hud(SimpleNamespace(throttle_desired=0.5, heat_text='58%', cruise_alignment='IMPACT'))
        assist.step_once()
        evade_keys = [k for k, _m, _d in sent[before_len:]]
        self.assertEqual(evade_keys, ['Key_X', 'Key_Period', 'Key_I', 'Key_F3'])
        self.assertEqual(assist.status()['impact_evade_count'], 1)
        # Same stale HUD snapshot does not re-trigger IMPACT evade.
        before_len2 = len(sent)
        clk.advance(0.2)
        assist.step_once()
        self.assertEqual(len(sent), before_len2)

    def test_human_input_aborts_immediately_without_overriding_throttle(self):
        clk = _ManualClock(50.0)
        human = {'held': False, 'last_ns': int(40.0 * 1_000_000_000)}
        assist, clk, sent, completed = self._make_assist(
            clock=clk,
            human_probe=lambda: (human['held'], human['last_ns']),
        )
        assist.on_hyperspace_arrival()
        # Pre-jump human input (t=40s < t=50s) does NOT abort.
        res = assist.step_once()
        self.assertEqual(res[0], 'stop_speed')

        # Pilot touches a key after arrival -> silent instant abort, zero extra keys, zero speech!
        clk.advance(0.3)
        human['last_ns'] = clk()
        before_len = len(sent)
        self.assertIsNone(assist.step_once())
        self.assertEqual(len(sent), before_len)
        self.assertEqual(assist.status()['phase'], 'idle')
        self.assertEqual(assist.status()['last_reason'], 'human_override')
        self.assertEqual(completed, [])

    def test_unbound_pitch_performs_dethrottle_only(self):
        assist, clk, sent, completed = self._make_assist(bindings=_kbm_only_bindings())
        assist.on_hyperspace_arrival()
        res = assist.step_once()
        self.assertEqual(res[0], 'stop_speed')
        clk.advance(0.30)
        assist.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='50%', cruise_alignment=None))
        assist.step_once()
        self.assertEqual([k for k, _m, _d in sent], ['Key_X'])
        self.assertEqual(completed, ['dethrottle_only'])

    def test_context_guards_interdiction_escape_vector_and_hard_timeout(self):
        assist, clk, sent, completed = self._make_assist()
        assist.on_hyperspace_arrival()
        assist.update_context(interdicted=True)
        self.assertEqual(assist.status()['phase'], 'idle')
        self.assertEqual(assist.status()['last_reason'], 'interdicted')

        assist.update_context(interdicted=False)
        assist.on_hyperspace_start()
        assist.on_hyperspace_arrival()
        assist.update_context(escape_vector_active=True)
        self.assertEqual(assist.status()['phase'], 'idle')
        self.assertEqual(assist.status()['last_reason'], 'escape_vector_priority')

        # Hard timeout while in clear_space sends safety SetSpeedZero so ship doesn't drift at 50%.
        assist.update_context(escape_vector_active=False)
        assist.on_hyperspace_start()
        assist.on_hyperspace_arrival()
        assist.step_once()
        clk.advance(0.30)
        for _ in range(10):
            res = assist.step_once()
            clk.advance(0.10)
            if res is not None and res[0] == 'cruise_speed':
                break
        self.assertEqual(assist.status()['phase'], 'clear_space')
        clk.advance(MAX_MANEUVER_S + 1.0)
        res = assist.step_once()
        self.assertEqual(res[0], 'stop_speed')
        self.assertEqual(assist.status()['phase'], 'idle')
        self.assertEqual(completed, ['timeout_stopped'])

    def test_compass_align_assist_suspended_during_avoidance_but_escape_still_runs(self):
        sent = []
        clk = _ManualClock(10.0)
        align = CompassAlignAssist(
            key_sender=lambda k, m, d: (sent.append((k, d)), True)[1],
            clock_ns=clk,
        )
        align.set_enabled(True)
        align.update_context(docked=False, gui_focus=0, dashboard_open=False, foreground=True, suspended=True)
        snap = SimpleNamespace(active=True, in_front=True, off_axis_deg=15.0, azimuth_deg=15.0, elevation_deg=0.0)
        align.update_compass(snap)
        # Normal beacon auto-centering is suspended while post-jump avoidance runs.
        self.assertIsNone(align.step_once())
        self.assertEqual(sent, [])
        # Escape Vector mode overrides suspension.
        align.set_escape_vector_mode(True)
        self.assertIsNotNone(align.step_once())
        self.assertEqual(len(sent), 1)
        align.close()

    def test_dashboard_toggle_and_ship_feedback_arrival_text(self):
        engine = AccessibilityEngine(live=True, expected_build_id='a' * 64, expected_session_id='sess')
        flag = {'on': True}

        def toggle():
            flag['on'] = not flag['on']
            return flag['on']

        dash = ShipDashboard(
            engine,
            bindings=_elite_access_bindings(),
            post_jump_avoidance_getter=lambda: flag['on'],
            on_toggle_post_jump_avoidance=toggle,
        )
        from elite_access.i18n import use_language
        with use_language('ko'):
            items = dash._build_category_items('controls')
            self.assertEqual(items[0].id, 'ctrl.landing_gear')
            self.assertEqual(items[-1].id, 'ctrl.panel_role')
            idx = next(i for i, it in enumerate(items) if it.id == 'ctrl.post_jump_avoidance')
            self.assertIn('켜짐', items[idx].value_text)

            dash.open()
            dash.handle_command('right')  # controls
            dash._item_indices['controls'] = idx
            res = dash.handle_command('activate')
            self.assertFalse(flag['on'])
            self.assertIsNone(res.action)
            self.assertIn('도약 후 자동 안전 회피 꺼짐', res.messages[0].text)

            fb = ShipOperationFeedback(engine)
            fb.post_jump_avoidance_enabled = True
            msgs = fb._on_journal('FSDJump', {'StarSystem': 'Sol', 'FuelLevel': 8.0}, verbosity='normal')
            self.assertEqual(len(msgs), 1)
            self.assertIn('항성 앞 도착, 안전 구역으로 자동 이동 중', msgs[0].text)
            fb.post_jump_avoidance_enabled = False
            msgs2 = fb._on_journal('FSDJump', {'StarSystem': 'Sol', 'FuelLevel': 8.0}, verbosity='normal')
            self.assertIn('항성 앞 도착, X 키로 감속하세요', msgs2[0].text)
        with use_language('en'):
            items_en = dash._build_category_items('controls')
            self.assertIn('Off', items_en[idx].value_text)

    def test_background_worker_completes_and_closes_cleanly(self):
        import threading
        sent = []
        done = threading.Event()
        outcomes = []
        assist = PostJumpAvoidanceAssist(
            key_sender=lambda k, m, d: (sent.append((k, d)), True)[1],
            on_complete=lambda outcome: (outcomes.append(outcome), done.set()),
            bindings=_kbm_only_bindings(),
            enabled=True,
        )
        try:
            assist.update_context(supercruise=True, docked=False, gui_focus=0, dashboard_open=False, foreground=True)
            self.assertTrue(assist.on_hyperspace_arrival())
            self.assertTrue(done.wait(2.5))
            self.assertEqual(outcomes, ['dethrottle_only'])
            self.assertEqual([k for k, _d in sent], ['Key_X'])
            self.assertFalse(assist.active)
        finally:
            assist.close()
            self.assertIsNone(assist._thread)

    def test_on_abort_fires_only_when_active_and_ignores_non_flight_keys_via_gate(self):
        from elite_access.input_observation import InputEpochGate
        from elite_access.product_provider import ProductContext

        clk = _ManualClock(50.0)
        ctx = ProductContext('a' * 64, 'avoid-gate', 1, 11, 123, 'C:/fake/game.exe')
        gate = InputEpochGate(ctx, object(), clock_ns=clk)
        gate.bind()
        gate.foreground(True, neutral=True)

        aborts: list[tuple[str, dict]] = []
        sent: list[tuple[str, tuple[str, ...], float]] = []

        def sender(key, mods, dur):
            sent.append((key, mods, dur))
            clk.advance(dur)
            return True

        assist = PostJumpAvoidanceAssist(
            key_sender=sender,
            human_input_probe=gate.flight_input_state,
            on_abort=lambda reason, info: aborts.append((reason, info)),
            bindings=_elite_access_bindings(),
            enabled=True,
            clock_ns=clk,
        )
        assist._ensure_thread_locked = lambda: None
        assist.update_context(supercruise=True, docked=False, gui_focus=0, dashboard_open=False, foreground=True)

        # Aborting while merely in 'transit' must NOT trigger on_abort callback.
        assist.on_hyperspace_start(star_class='M')
        assist.on_supercruise_exit()
        self.assertEqual(aborts, [])

        # Active maneuver must ignore Ctrl (NVDA silence), Left Alt, Insert+T, and Ctrl+R chords.
        assist.on_hyperspace_start(star_class='M')
        self.assertTrue(assist.on_hyperspace_arrival(ship_name='Sidewinder'))
        self.assertEqual(assist.step_once()[0], 'stop_speed')
        clk.advance(0.30)

        # Tap Left Ctrl, Left Alt, and Ctrl+R chord during avoidance -> must NOT abort!
        gate.event(0xA2, True)
        gate.event(0xA2, False)
        gate.event(0xA4, True)
        gate.event(0xA4, False)
        gate.event(0xA2, True)
        gate.event(ord('R'), True)
        gate.event(0xA2, False)
        gate.event(ord('R'), False)
        res = assist.step_once()
        self.assertIsNotNone(res)
        self.assertEqual(res[0], 'pitch_up')
        self.assertEqual(aborts, [])

        # Real flight key ('W') immediately aborts and fires on_abort with detailed info!
        clk.advance(0.10)
        gate.event(ord('W'), True)
        self.assertIsNone(assist.step_once())
        self.assertEqual(assist.status()['phase'], 'idle')
        self.assertEqual(len(aborts), 1)
        self.assertEqual(aborts[0][0], 'human_override')
        self.assertEqual(aborts[0][1]['phase'], 'pitch_away')
        self.assertAlmostEqual(aborts[0][1]['pitch_accum_s'], 0.42, places=2)
        self.assertEqual(aborts[0][1]['star_class'], 'M')

    def test_runtime_hyperspace_only_gating_and_abort_notice_logging(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from elite_access.dashboard_input import DashboardKeyGate
        from elite_access.runtime import ProductWorker
        from elite_access.protocol import Observation

        now_dt = datetime(2026, 11, 28, 16, 0, 0, tzinfo=timezone.utc)
        rt = ProductWorker({'mode': 'product', 'session_id': 'test-avoid', 'project': '.'})
        rt.engine = AccessibilityEngine(
            live=True, expected_build_id='a' * 64, expected_session_id='sess', now=lambda: now_dt,
        )
        rt.dashboard_gate = DashboardKeyGate()
        delivered = []
        recorded = []
        rt.deliver = lambda msgs: delivered.extend(msgs)
        rt.record = lambda src, kind, payload, **kw: recorded.append((src, kind, payload))
        rt.state['game'] = {'pid': 1234}

        clk = _ManualClock(200.0)
        rt.post_jump_avoidance = PostJumpAvoidanceAssist(
            key_sender=lambda k, m, d: True,
            on_complete=rt._on_post_jump_complete,
            on_abort=rt._on_post_jump_abort,
            bindings=_elite_access_bindings(),
            enabled=True,
            clock_ns=clk,
        )
        rt.post_jump_avoidance._ensure_thread_locked = lambda: None
        rt.post_jump_avoidance.update_context(supercruise=True, docked=False, gui_focus=0, dashboard_open=False, foreground=True)

        seq = 0

        def push_status(flags: int):
            nonlocal seq
            seq += 1
            obs = Observation('a' * 64, 'sess', seq, now_dt.isoformat(), 'status', 'Status', {
                'event': 'Status', 'timestamp': now_dt.isoformat(),
                'Flags': flags, 'GuiFocus': 0,
            })
            rt.engine.consume(obs)

        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=1234):
            # 1. Normal Supercruise entry: Status FSDJump bit turns ON then OFF with SC=True
            #    WITHOUT a Hyperspace StartJump -> PostJumpAvoidanceAssist MUST remain idle!
            rt._hyperspace_jump_in_progress = False
            push_status((1 << 24) | (1 << 3) | (1 << 30))  # InMainShip | Shields | FSDJump
            rt._sync_dashboard_context()
            self.assertEqual(rt.post_jump_avoidance.status()['phase'], 'idle')

            push_status((1 << 24) | (1 << 3) | (1 << 4))   # InMainShip | Shields | Supercruise
            rt._sync_dashboard_context()
            self.assertEqual(rt.post_jump_avoidance.status()['phase'], 'idle')
            self.assertFalse(any(k == 'post_jump_avoidance_started' for _s, k, _p in recorded))

            # 2. Real Hyperspace jump: _hyperspace_jump_in_progress=True -> Status fallback activates!
            rt._hyperspace_jump_in_progress = True
            rt.post_jump_avoidance.on_hyperspace_start(star_class='M')
            push_status((1 << 24) | (1 << 3) | (1 << 30))
            rt._sync_dashboard_context()
            push_status((1 << 24) | (1 << 3) | (1 << 4))
            rt._sync_dashboard_context()
            self.assertTrue(rt.post_jump_avoidance.active)
            self.assertFalse(rt._hyperspace_jump_in_progress)
            self.assertTrue(any(k == 'post_jump_avoidance_started' for _s, k, _p in recorded))

        # 3. Active panel_open abort logs to observations and delivers localized notice on status scope.
        from elite_access.i18n import pick
        rt.post_jump_avoidance.update_context(gui_focus=2)
        rt._poll_post_jump_complete()
        abort_records = [p for _s, k, p in recorded if k == 'post_jump_avoidance_aborted']
        self.assertEqual(len(abort_records), 1)
        self.assertEqual(abort_records[0]['reason'], 'panel_open')
        self.assertEqual(abort_records[0]['phase'], 'dethrottle')
        expected_notice = pick(
            '패널 열림으로 자동 항성 회피 중단',
            'Post-jump star avoidance cancelled because a panel opened',
        )
        self.assertEqual([m.text for m in delivered], [expected_notice])
        self.assertEqual(delivered[0].lease.scope, 'status')

    def test_still_overheating_or_radar_hazard_emits_thermal_warning_not_cleared(self):
        assist, clk, sent, completed = self._make_assist()
        assist.set_ship_name('Sidewinder')
        assist.on_hyperspace_arrival()
        assist.on_heat_event()
        assist.update_context(overheating=True)
        assist.step_once()  # stop_speed
        clk.advance(0.30)
        for _ in range(10):
            res = assist.step_once()
            clk.advance(0.10)
            if res is not None and res[0] == 'cruise_speed':
                break
        self.assertEqual(assist.status()['phase'], 'clear_space')

        # Feed live 3D radar showing hazard star still in front -> triggers roll+pitch evade
        clk.advance(1.5)
        assist.update_radar(SimpleNamespace(
            visible=True,
            primary_body=SimpleNamespace(is_hazard=True, behind_safe=False),
        ))
        res_ev = assist.step_once()
        self.assertIsNotNone(res_ev)
        self.assertEqual(assist.status()['impact_evade_count'], 1)

        # Even after CLEAR_MAX_S stops throttle, still overheating -> emits 'thermal_warning' (never 'cleared'!)
        clk.advance(CLEAR_MAX_S + 0.2)
        assist.update_hud(SimpleNamespace(throttle_desired=0.5, heat_text='92%', cruise_alignment=None))
        res_stop = assist.step_once()
        self.assertEqual(res_stop[0], 'stop_speed')
        clk.advance(0.30)
        assist.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='88%', cruise_alignment=None))
        assist.step_once()
        self.assertEqual(completed, ['thermal_warning'])

    def test_transient_status_race_witchspace_wait_brown_dwarf_and_closed_loop_radar_pitch(self):
        assist, clk, sent, completed = self._make_assist()
        assist.set_ship_name('Sidewinder')
        # 1. Brown dwarf (T) gets wider pitch budget than standard G star
        self.assertGreater(
            resolve_pitch_budget_s('Sidewinder', star_class='T'),
            resolve_pitch_budget_s('Sidewinder', star_class='G'),
        )

        # 2. Arrival while FsdJump=True (witchspace animation still locking controls):
        #    dethrottle sends X, then WAITS without wasting PitchUp until FsdJump=False & SC=True!
        assist.update_context(supercruise=False, fsd_jump=True)
        assist.on_hyperspace_arrival(star_class='T', ship_name='Sidewinder')
        res0 = assist.step_once()
        self.assertEqual(res0[0], 'stop_speed')
        clk.advance(0.4)
        self.assertIsNone(assist.step_once())  # waits cleanly during witchspace exit
        self.assertEqual(assist.status()['pitch_accum_s'], 0.0)

        # Witchspace ends -> SC=True, FsdJump=False -> starts pitch_away
        clk.advance(0.8)
        assist.update_context(supercruise=True, fsd_jump=False)
        res1 = assist.step_once()
        self.assertEqual(res1[0], 'pitch_up')

        # 3. Transient Status.json read race (supercruise=None or brief 0.2s False flicker)
        #    MUST NOT abort post_jump_avoidance!
        clk.advance(2.5)
        assist.update_context(supercruise=None)
        self.assertTrue(assist.active)
        assist.update_context(supercruise=False)
        clk.advance(0.20)  # < 0.65s debounce
        self.assertTrue(assist.active)
        assist.update_context(supercruise=True)
        self.assertTrue(assist.active)

        # 4. Closed-loop 3D radar extends pitch when star is still in front (clear_of_nose=False)
        base_budget = assist.status()['pitch_budget_s']
        for _ in range(12):
            assist.update_radar(SimpleNamespace(
                visible=True,
                primary_body=SimpleNamespace(is_hazard=False, behind_safe=False, clear_of_nose=False),
            ))
            res = assist.step_once()
            clk.advance(0.10)
            if assist.status()['pitch_accum_s'] > base_budget:
                break
        self.assertGreater(assist.status()['pitch_accum_s'], base_budget)

        # Once radar confirms behind_safe=True -> transitions straight into clear_space
        assist.update_radar(SimpleNamespace(
            visible=True,
            primary_body=SimpleNamespace(is_hazard=False, behind_safe=True, clear_of_nose=True),
        ))
        res_c = assist.step_once()
        self.assertEqual(res_c[0], 'cruise_speed')
        self.assertEqual(assist.status()['phase'], 'clear_space')

    def test_reset_aborts_silently_stops_keys_and_allows_fresh_arrival_ko_en(self):
        from elite_access.i18n import use_language

        for lang in ('ko', 'en'):
            for target_phase in ('pitch_away', 'clear_space'):
                with self.subTest(lang=lang, target_phase=target_phase), use_language(lang):
                    clk = _ManualClock(50.0)
                    sent: list[tuple[str, tuple[str, ...], float]] = []
                    completed: list[str] = []
                    aborted: list[tuple[str, dict]] = []

                    def sender(key, mods, dur):
                        sent.append((key, mods, dur))
                        clk.advance(dur)
                        return True

                    assist = PostJumpAvoidanceAssist(
                        key_sender=sender,
                        on_complete=completed.append,
                        on_abort=lambda r, info: aborted.append((r, info)),
                        bindings=_elite_access_bindings(),
                        enabled=True,
                        clock_ns=clk,
                    )
                    assist._ensure_thread_locked = lambda: None
                    assist.set_ship_name('Sidewinder')
                    assist.update_context(
                        supercruise=True, docked=False, gui_focus=0,
                        dashboard_open=False, foreground=True, scooping_fuel=True,
                        overheating=True, interdicted=False, escape_vector_active=False,
                    )
                    assist.on_hyperspace_start(star_class='DA')
                    self.assertTrue(assist.on_hyperspace_arrival())
                    self.assertEqual(assist.step_once()[0], 'stop_speed')
                    clk.advance(0.30)

                    if target_phase == 'pitch_away':
                        res = assist.step_once()
                        self.assertEqual(res[0], 'pitch_up')
                    else:
                        for _ in range(10):
                            res = assist.step_once()
                            clk.advance(0.10)
                            if res is not None and res[0] == 'cruise_speed':
                                break
                    self.assertEqual(assist.status()['phase'], target_phase)
                    self.assertTrue(assist.active)

                    sent_before_reset = len(sent)
                    assist.reset()

                    self.assertFalse(assist.active)
                    self.assertEqual(assist.status()['phase'], 'idle')
                    self.assertEqual(assist.status()['last_reason'], 'session_reset')
                    self.assertEqual(aborted, [])
                    self.assertEqual(completed, [])
                    self.assertIsNone(assist._gui_focus)
                    self.assertFalse(assist._supercruise)
                    self.assertFalse(assist._fsd_jump)
                    self.assertFalse(assist._docked)
                    self.assertFalse(assist._scooping_fuel)
                    self.assertFalse(assist._overheating)
                    self.assertFalse(assist._interdicted)
                    self.assertFalse(assist._escape_vector_active)
                    self.assertTrue(assist.enabled)
                    self.assertEqual(assist.status()['ship_name'], 'Sidewinder')

                    # Subsequent step_once() calls emit zero keys.
                    clk.advance(1.0)
                    self.assertIsNone(assist.step_once())
                    self.assertEqual(len(sent), sent_before_reset)

                    # Fresh jump arrival works immediately once flight context resumes.
                    assist.update_context(supercruise=True, docked=False, gui_focus=0, foreground=True)
                    assist.on_hyperspace_start(star_class='G')
                    self.assertTrue(assist.on_hyperspace_arrival())
                    self.assertTrue(assist.active)
                    self.assertEqual(assist.step_once()[0], 'stop_speed')

    def test_explicit_gui_focus_none_clears_stale_panel_while_omitted_preserves_ko_en(self):
        from elite_access.i18n import use_language

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. PostJumpAvoidanceAssist
                assist, clk, sent, _completed = self._make_assist()
                assist.update_context(gui_focus=6)
                self.assertEqual(assist._gui_focus, 6)

                # Partial update_context omitting gui_focus preserves stale 6.
                assist.update_context(scooping_fuel=True)
                self.assertEqual(assist._gui_focus, 6)
                self.assertFalse(assist.on_hyperspace_arrival())
                self.assertEqual(assist.status()['last_reason'], 'context_ineligible')

                # Explicit gui_focus=None clears stale focus so arrival + dethrottle succeed.
                assist.update_context(gui_focus=None)
                self.assertIsNone(assist._gui_focus)
                self.assertTrue(assist.on_hyperspace_arrival())
                res = assist.step_once()
                self.assertIsNotNone(res)
                self.assertEqual(res[0], 'stop_speed')
                self.assertEqual([k for k, _m, _d in sent], ['Key_X'])

                # 2. CompassAlignAssist
                ca_sent = []
                ca_clk = _ManualClock(20.0)
                align = CompassAlignAssist(
                    key_sender=lambda k, m, d: (ca_sent.append((k, d)), True)[1],
                    clock_ns=ca_clk,
                )
                # Prevent background thread from racing synchronous step_once() calls.
                align._ensure_thread_locked = lambda: None
                align.set_enabled(True)
                align.update_context(
                    docked=False, gui_focus=6, dashboard_open=False,
                    foreground=True, suspended=True,
                )
                snap = SimpleNamespace(
                    active=True, in_front=True, off_axis_deg=15.0,
                    azimuth_deg=15.0, elevation_deg=0.0,
                )
                align.update_compass(snap)
                self.assertEqual(align._gui_focus, 6)

                # Partial update_context omitting gui_focus preserves 6.
                align.update_context(suspended=False)
                self.assertEqual(align._gui_focus, 6)
                with align._lock:
                    self.assertFalse(align._should_poll_locked())
                self.assertIsNone(align.step_once())
                self.assertEqual(ca_sent, [])

                # Explicit gui_focus=None clears stale focus so steering pulse fires.
                align.update_context(gui_focus=None)
                self.assertIsNone(align._gui_focus)
                with align._lock:
                    self.assertTrue(align._should_poll_locked())
                pulse = align.step_once()
                self.assertIsNotNone(pulse)
                self.assertEqual(len(ca_sent), 1)
                align.close()

    def test_flight_steering_probe_combines_keyboard_immunity_and_sticks(self):
        from unittest import mock
        from elite_access.input_observation import InputEpochGate
        from elite_access.runtime.assists import AssistsMixin

        class _Harness(AssistsMixin):
            def __init__(self, gate):
                self.input_observer = SimpleNamespace(gate=gate)
                self.bindings = {'confirmed': True, 'actions_by_context': {}}
                self.install = {'executable': 'EliteDangerous64.exe'}

        now_ns = [100_000_000]
        gate = InputEpochGate('ctx', 1, clock_ns=lambda: now_ns[0])
        gate.bind()
        gate.foreground(True, neutral=True)
        h = _Harness(gate)
        fake_sticks = SimpleNamespace(state=lambda: (False, 0))
        with mock.patch('elite_access.runtime.assists.SteeringSticks.from_bindings', return_value=fake_sticks):
            # Left Ctrl, Left Alt, Insert+T, and Ctrl+R remain immune for flight steering probe.
            gate.event(0xA2, True)  # Left Ctrl
            self.assertEqual(h._flight_steering_probe(), (False, 0))
            gate.event(ord('R'), True)  # Ctrl+R
            gate.event(ord('R'), False)
            self.assertEqual(h._flight_steering_probe(), (False, 0))
            gate.event(0xA2, False)

            gate.event(0xA4, True)  # Left Alt
            self.assertEqual(h._flight_steering_probe(), (False, 0))
            gate.event(0xA4, False)

            gate.event(0x2D, True)  # VK_INSERT (NVDA key) + T
            gate.event(ord('T'), True)
            gate.event(ord('T'), False)
            gate.event(0x2D, False)
            self.assertEqual(h._flight_steering_probe(), (False, 0))

            # Active stick deflection triggers steering probe even with zero flight keys held.
            fake_sticks.state = lambda: (True, 500_000_000)
            held, ts = h._flight_steering_probe()
            self.assertTrue(held)
            self.assertEqual(ts, 500_000_000)

            # Plain flight key triggers keyboard probe as well.
            fake_sticks.state = lambda: (False, 0)
            now_ns[0] = 700_000_000
            gate.event(ord('W'), True)
            self.assertEqual(h._flight_steering_probe(), (True, 700_000_000))

    def test_flags_zero_debounce_rear_star_turn_skip_and_post_jump_behavior_modes(self):
        # 1. post_jump_behavior='off' disables avoidance; 'dethrottle_only' skips pitch turn;
        #    'dethrottle_and_turn' skips pitch turn only when rear star has uz <= -0.35.
        assist_off, _clk0, _sent0, _c0 = self._make_assist()
        assist_off.set_behavior('off')
        self.assertEqual(assist_off.behavior, 'off')
        self.assertFalse(assist_off.status()['enabled'])
        self.assertFalse(assist_off.on_hyperspace_arrival())

        assist_do, clk_do, sent_do, comp_do = self._make_assist()
        assist_do.set_behavior('dethrottle_only')
        self.assertEqual(assist_do.behavior, 'dethrottle_only')
        self.assertTrue(assist_do.on_hyperspace_arrival())
        self.assertEqual(assist_do.step_once()[0], 'stop_speed')
        clk_do.advance(0.9)
        self.assertEqual(assist_do.step_once()[0], 'stop_speed')
        clk_do.advance(0.5)
        self.assertIsNone(assist_do.step_once())
        self.assertEqual(comp_do[-1], 'seamless_ready')
        self.assertFalse(any(k == 'Key_I' for k, _m, _d in sent_do))

        # 2. 0.8s Flags == 0x0 exit debounce + Journal FSDJump context.
        assist, clk, sent, comp = self._make_assist()
        assist.set_behavior('dethrottle_and_turn')
        self.assertTrue(assist.on_hyperspace_arrival())
        assist.update_context(flags=0, supercruise=False, foreground=False, fsd_jump=True)
        clk.advance(0.4)
        # Transient Flags=0x0 < 0.8s does NOT abort maneuver.
        assist.update_context(flags=0, supercruise=False, foreground=False)
        self.assertTrue(assist.active)
        # Once >= 0.8s passes with Flags=0x0 and not supercruise/foreground, maneuver aborts cleanly.
        clk.advance(0.5)
        assist.update_context(flags=0, supercruise=False, foreground=False)
        self.assertFalse(assist.active)

        # 3. Rear-star turn skip (uz <= -0.35) in dethrottle_and_turn mode skips PitchUp.
        assist_r, clk_r, sent_r, comp_r = self._make_assist()
        assist_r.set_behavior('dethrottle_and_turn')
        assist_r.update_radar(SimpleNamespace(
            visible=True,
            primary_body=SimpleNamespace(x=0.1, y=0.0, z=-1.0, is_hazard=False, behind_safe=True, clear_of_nose=True),
        ))
        self.assertTrue(assist_r.on_hyperspace_arrival())
        self.assertEqual(assist_r.step_once()[0], 'stop_speed')
        assist_r.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='35%'))
        clk_r.advance(0.5)
        assist_r.step_once()
        self.assertFalse(any(k == 'Key_I' for k, _m, _d in sent_r))
        self.assertEqual(comp_r[-1], 'cleared')


if __name__ == '__main__':
    unittest.main()
