"""Offline regression tests for v1.0.0-beta.2 hotfix (AudioGames beta feedback)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET

from elite_access.flight_monitor import format_route_readiness
from elite_access.i18n import use_language
from elite_access.input_observation import InputEpochGate
from elite_access.keyboard_preset import PRESET_FILENAME, apply_keyboard_preset
from elite_access.product_provider import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.protocol import SpeechLease, SpeechMessage
from elite_access.runtime.enhanced_beacon_sync import EnhancedBeaconSyncMixin
from elite_access.runtime.hotkeys import HotkeysMixin
from elite_access.runtime.lifecycle import LifecycleMixin
from elite_access.runtime.speech_delivery import SpeechDeliveryMixin
from elite_access.speech_service import SpeechService
from elite_access.ui.provider import UIProvider
from elite_access.windows_input_observer import _KEYBOARD_NEUTRAL_VKS
from native.hubs.scaleform.constants import BUILD_ID
from native.hubs.data_flow.hub import DataFlowHub
from native.hubs.scaleform.models import UIFocusSnapshot
from native.hubs.scaleform.resources import _read_registered_resources_fast
from native.hubs.scaleform.constants import BUTTON_GROUP_VTABLE_RVA, COMPONENT_VTABLE_RVAS, MANAGER_VTABLE_RVA

CONTEXT = ProductContext(
    pid=4242,
    creation=123456789,
    executable='C:/Game/EliteDangerous64.exe',
    build_id=BUILD_ID,
    session_id='beta2-test-session',
    generation=1,
)
CLOSED = ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')


def _make_focus_msg(text: str, seq: int = 1) -> SpeechMessage:
    now = datetime.now(timezone.utc)
    lease = SpeechLease(
        CONTEXT.build_id,
        CONTEXT.session_id,
        CONTEXT.generation,
        'current_menu',
        seq,
        now.isoformat(),
        (now + timedelta(seconds=5)).isoformat(),
    )
    return SpeechMessage(text, 50, f'ui_focus:test:{seq}', lease=lease)


class _DummySpeechBackend:
    name = 'prism:dummy'
    last_error = None

    def __init__(self, *, speak_gate: threading.Event | None = None) -> None:
        self.spoken: list[tuple[str, bool]] = []
        self.stops = 0
        self.speak_gate = speak_gate

    def available(self) -> bool:
        return True

    def speak(self, text: str, *, interrupt: bool = False) -> int:
        if self.speak_gate is not None:
            self.speak_gate.wait(2.0)
        self.spoken.append((text, interrupt))
        return 0

    def braille(self, text: str) -> int:
        return 0

    def stop(self) -> int:
        self.stops += 1
        return 0


def _wait_for_msg(provider: UIProvider, timeout: float = 1.5) -> SpeechMessage:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msgs = provider.poll_messages(verified_only=True)
        if msgs:
            return msgs[0]
        time.sleep(0.005)
    raise AssertionError('Timed out waiting for UIProvider message')


def _wait_for_reason(provider: UIProvider, expected_reason: str, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    last_status = provider.status()
    while last_status.get('reason') != expected_reason and time.monotonic() < deadline:
        time.sleep(0.01)
        last_status = provider.status()
    return last_status


class Beta2HotfixRegressionTests(unittest.TestCase):
    def test_keydown_watermark_prevents_self_interrupt_on_newly_delivered_focus(self) -> None:
        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        gate.event(0x28, True)  # Down arrow
        seq = gate.keydown_press_seq()
        self.assertGreater(seq, 0)
        self.assertTrue(gate.keydown_changed.is_set())

        msg = _make_focus_msg('Item B', seq=1)

        class _FakeProvider:
            def message_press_seq(self, m):
                return seq if m is msg else None

        class _FakeSpeech:
            def __init__(self) -> None:
                self.enqueued: list[SpeechMessage] = []
                self.interrupts = 0

            def enqueue(self, items):
                self.enqueued.extend(items)
                return {'accepted': len(items), 'pending': 0, 'accepting': True}

            def interrupt_focus(self, *, reason='navigation_keydown'):
                self.interrupts += 1
                return True

        class _Harness(SpeechDeliveryMixin):
            def __init__(self) -> None:
                self.provider = _FakeProvider()
                self.speech = _FakeSpeech()
                self.compass_align = None
                self.transport = None
                self.state = {'speech_requests': 0}
                self._last_interrupted_keydown_seq = 0
                self._coalesce_last_mono = {}

            def _is_managed_ui_provider(self, prov):
                return prov is self.provider

            def message_is_current(self, _m):
                return True

            def record(self, *_args, **_kwargs):
                pass

        h = _Harness()
        # Deliver Item B stamped with the new keydown BEFORE poll() clears keydown_changed.
        h.deliver([msg])
        self.assertEqual(h._last_interrupted_keydown_seq, seq)

        # Simulated next poll_loop top check sees stale keydown_changed for the SAME seq.
        kd_seq = gate.keydown_press_seq()
        gate.keydown_changed.clear()
        if kd_seq > h._last_interrupted_keydown_seq:
            h._last_interrupted_keydown_seq = kd_seq
            h.speech.interrupt_focus(reason='navigation_keydown')
        self.assertEqual(h.speech.interrupts, 0)

        # A subsequent fresh keydown (seq + 1) DOES trigger interrupt_focus.
        gate.event(0x28, False)
        gate.event(0x28, True)
        kd_seq2 = gate.keydown_press_seq()
        self.assertGreater(kd_seq2, seq)
        if kd_seq2 > h._last_interrupted_keydown_seq:
            h._last_interrupted_keydown_seq = kd_seq2
            h.speech.interrupt_focus(reason='navigation_keydown')
        self.assertEqual(h.speech.interrupts, 1)

    def test_announced_sig_rolls_back_on_cancel_after_clear_and_immediate_interrupt(self) -> None:
        prov = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
        )
        snap_a = UIFocusSnapshot(
            screen_kind='menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='btnA', control_class='Button', texts=('Continue',), focused_index=0, enabled=True,
        )
        snap_b = UIFocusSnapshot(
            screen_kind='menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='btnB', control_class='Button', texts=('Options',), focused_index=1, enabled=True,
        )
        msg_b = _make_focus_msg('Options', seq=2)
        with prov._lock:
            prov._announced_sig = snap_a.signature
            prov._prev_announced = snap_a
            prov._current_snapshot = snap_b
            prov._current_message = msg_b

        prov.message_started(msg_b)
        self.assertEqual(prov._announced_sig, snap_b.signature)

        # Simulate input clearing _current_message while keeping history before cancel finishes.
        with prov._lock:
            prov._clear_live_locked(keep_history=True)
        prov.message_finished(msg_b, {'outcome': 'cancelled'}, True)
        self.assertEqual(prov._announced_sig, snap_a.signature)
        self.assertIs(prov._prev_announced, snap_a)

        # Immediate async interrupt_focus (<= 0.18s after start) also rolls back _announced_sig.
        msg_b2 = _make_focus_msg('Options', seq=3)
        with prov._lock:
            prov._current_snapshot = snap_b
            prov._current_message = msg_b2
        prov.message_started(msg_b2)
        prov.message_finished(msg_b2, {'outcome': 'completed'}, True)
        prov.message_interrupted(msg_b2)
        self.assertEqual(prov._announced_sig, snap_a.signature)

        # SpeechService skips on_focus_interrupted on completed focus for navigation_keydown
        # while still silencing audio and keeping rollback for non-navigation interrupts.
        interrupted: list[SpeechMessage] = []
        started: list[SpeechMessage] = []
        backend = _DummySpeechBackend()
        svc = SpeechService(
            backend,
            is_current=lambda _m: True,
            on_message_started=started.append,
            on_focus_interrupted=interrupted.append,
        )
        try:
            m = _make_focus_msg('Play', seq=4)
            svc.enqueue([m])
            deadline = time.monotonic() + 1.0
            while len(backend.spoken) < 1 and time.monotonic() < deadline:
                time.sleep(0.005)
            deadline = time.monotonic() + 1.0
            while svc.status()['active_key'] is not None and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(len(started), 1)
            self.assertTrue(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(backend.stops, 1)
            self.assertEqual(interrupted, [])

            m2 = _make_focus_msg('Continue', seq=5)
            svc.enqueue([m2])
            deadline = time.monotonic() + 1.0
            while len(backend.spoken) < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
            deadline = time.monotonic() + 1.0
            while svc.status()['active_key'] is not None and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(svc.interrupt_focus(reason='manual_interrupt'))
            self.assertEqual(backend.stops, 2)
            self.assertEqual(interrupted, [m2])
        finally:
            svc.stop(1.0)

    def test_speech_interrupt_races_with_completion_never_silences_current_item_ko_en(self) -> None:
        snap_a = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='continue', control_class='Button', texts=('Continue',), enabled=True,
        )
        snap_b = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='options', control_class='Button', texts=('Options',), enabled=True,
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. message_started -> message_interrupted -> stale message_finished('completed')
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _p: SimpleNamespace(close=lambda: None),
                )
                prov._context = CONTEXT
                prov._host_stop = threading.Event()
                msg_b = _make_focus_msg('Options', seq=10)
                with prov._lock:
                    prov._announced_sig = snap_a.signature
                    prov._prev_announced = snap_a
                    prov._current_snapshot = snap_b
                    prov._current_message = msg_b
                prov.message_started(msg_b)
                prov.message_interrupted(msg_b)
                self.assertEqual(prov._announced_sig, snap_a.signature)
                # Late completion callback for the already-interrupted message must NOT re-commit snap_b.
                prov.message_finished(msg_b, {'outcome': 'completed'}, True)
                self.assertEqual(prov._announced_sig, snap_a.signature)
                self.assertIs(prov._prev_announced, snap_a)
                # Re-publishing snap_b succeeds instead of being silently suppressed.
                self.assertTrue(prov._publish(snap_b, time.monotonic_ns(), None))

                # 2. SpeechService: cancel while speak() is in flight with a pending focus item
                #    skips stop_in_flight, but MUST still report outcome='cancelled' on finish.
                entered = threading.Event()
                release = threading.Event()
                outcomes: list[tuple[str, str]] = []

                class _BlockingBackend:
                    name = 'dummy-blocking'

                    def speak(self, text: str, interrupt: bool = True) -> int:
                        if text == 'Options':
                            entered.set()
                            release.wait(timeout=2.0)
                        return 0

                    def braille(self, _text: str) -> int:
                        return 0

                    def stop(self) -> int:
                        return 0

                svc = SpeechService(
                    _BlockingBackend(),
                    is_current=lambda _m: True,
                    on_message_finished=lambda m, r, _ok: outcomes.append((m.text, str(r.get('outcome')))),
                )
                try:
                    m1 = _make_focus_msg('Options', seq=11)
                    m2 = _make_focus_msg('Social', seq=12)
                    svc.enqueue([m1])
                    self.assertTrue(entered.wait(timeout=1.5))
                    # Mark m1 cancelled via interrupt_focus, then enqueue m2 before releasing speak().
                    with svc._cond:
                        svc._active_cancelled_seq = svc._active_seq
                        svc._active_cancel_reason = 'navigation_keydown'
                    svc.enqueue([m2])
                    release.set()
                    deadline = time.monotonic() + 2.0
                    while len(outcomes) < 2 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(outcomes[0], ('Options', 'cancelled'))
                    self.assertEqual(outcomes[1], ('Social', 'completed'))
                finally:
                    release.set()
                    svc.stop(1.0)

    def test_rapid_navigation_keydown_within_180ms_does_not_respeak_previous_row(self) -> None:
        def _nav_row(name: str, index: int) -> UIFocusSnapshot:
            return UIFocusSnapshot(
                screen_kind='cockpit_panel',
                root_class='CockpitExternalPanelApp',
                screen_label='External Panel',
                section_name='LocationPanelNew',
                section_label='Navigation',
                popup_label=None,
                control_name=f'row{index}',
                control_class='LocationRow',
                texts=(name,),
                focused_index=index,
                gui_focus=2,
                enabled=True,
            )

        row_1 = _nav_row('Merbold Ring', 0)
        row_2 = _nav_row('Napier Hub', 1)
        row_3 = _nav_row('Blaha Enterprise', 2)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                state = {'snap': row_1, 'stale_reads_left': 0}

                class _Reader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        if state['stale_reads_left'] > 0:
                            state['stale_reads_left'] -= 1
                            return row_2, time.monotonic_ns()
                        return state['snap'], time.monotonic_ns()

                    def close(self):
                        return CLOSED

                stop = threading.Event()
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _p: _Reader(),
                )
                prov.bind_input_gate(gate)
                prov.set_gui_focus(2)
                backend = _DummySpeechBackend()
                finished_keys: list[str] = []
                svc = SpeechService(
                    backend,
                    is_current=prov.message_is_current,
                    on_message_started=prov.message_started,
                    on_message_finished=lambda m, r, ok: (
                        prov.message_finished(m, r, ok),
                        finished_keys.append(m.key),
                    ),
                    on_focus_interrupted=prov.message_interrupted,
                )
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    def _deliver_until_spoken(expected_substr: str, timeout: float = 1.5) -> SpeechMessage:
                        deadline = time.monotonic() + timeout
                        last_msg: SpeechMessage | None = None
                        while time.monotonic() < deadline:
                            for msg in prov.poll_messages(verified_only=True):
                                last_msg = msg
                                svc.enqueue([msg])
                            if last_msg is not None and any(expected_substr in t for t, _ in backend.spoken):
                                fin_deadline = time.monotonic() + 1.0
                                while last_msg.key not in finished_keys and time.monotonic() < fin_deadline:
                                    time.sleep(0.002)
                                return last_msg
                            time.sleep(0.005)
                        raise AssertionError(f'Timed out waiting for {expected_substr!r}; spoken={backend.spoken}')

                    # 1. Observe and speak Row 1.
                    _deliver_until_spoken('Merbold Ring')

                    # 2. Move to Row 2 and finish sending Row 2 to the backend.
                    state['snap'] = row_2
                    gate.event(0x28, True)
                    gate.event(0x28, False)
                    _deliver_until_spoken('Napier Hub')

                    # 3. Within <= 180 ms, press Down again while Scaleform still reports Row 2
                    #    for 2 reads before advancing to Row 3.
                    state['stale_reads_left'] = 2
                    state['snap'] = row_3
                    gate.event(0x28, True)
                    self.assertTrue(svc.interrupt_focus(reason='navigation_keydown'))
                    self.assertGreaterEqual(backend.stops, 1)
                    gate.event(0x28, False)

                    _deliver_until_spoken('Blaha Enterprise')
                    napier_count = sum(1 for text, _ in backend.spoken if 'Napier Hub' in text)
                    blaha_count = sum(1 for text, _ in backend.spoken if 'Blaha Enterprise' in text)
                    self.assertEqual(napier_count, 1, f'Expected Napier Hub once, got {backend.spoken}')
                    self.assertEqual(blaha_count, 1, f'Expected Blaha Enterprise once, got {backend.spoken}')
                finally:
                    stop.set()
                    svc.stop(1.0)
                    self.assertTrue(prov.stop().complete)

    def test_pre_refresh_skips_main_menu_and_external_panel_and_throttles_slow_failure(self) -> None:
        mm_focus = UIFocusSnapshot(
            screen_kind='main_menu', root_class='MainMenuApp', screen_label='Main Menu',
            section_name=None, section_label=None, popup_label=None,
            control_name='continueBtn', control_class='Button', texts=('Continue',), enabled=True,
        )
        ext_focus = UIFocusSnapshot(
            screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='External Panel',
            section_name='LocationPanelNew', section_label='Navigation', popup_label=None,
            control_name='row0', control_class='LocationRow', texts=('Coelho Station',),
            gui_focus=2, enabled=True,
        )
        codex_1 = UIFocusSnapshot(
            screen_kind='codex', root_class='CodexApp', screen_label='Codex',
            section_name=None, section_label=None, popup_label=None,
            control_name='c1', control_class='Button', texts=('Discoveries',), gui_focus=11, enabled=True,
        )
        codex_2 = UIFocusSnapshot(
            screen_kind='codex', root_class='CodexApp', screen_label='Codex',
            section_name=None, section_label=None, popup_label=None,
            control_name='c2', control_class='Button', texts=('Knowledge Base',), gui_focus=11, enabled=True,
        )

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                cur = {'snap': mm_focus}
                calls: list[dict] = []

                class _Reader:
                    def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                        return cur['snap'], time.monotonic_ns()

                    def read_ui_root_snapshot(self, _ctx, **kwargs):
                        calls.append(dict(kwargs))
                        if kwargs.get('include_codex'):
                            # Slow failure > 0.25s must still throttle the immediate follow-up.
                            time.sleep(0.28)
                            return None
                        return None

                    def close(self):
                        return CLOSED

                stop = threading.Event()
                owned = object()
                gate = InputEpochGate(CONTEXT, owned)
                gate.bind()
                gate.foreground(True, neutral=True)
                prov = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _p: _Reader(),
                )
                prov.bind_input_gate(gate)
                prov.start(CONTEXT, owned_handle=owned, stop=stop)
                try:
                    m1 = _wait_for_msg(prov)
                    prov.message_started(m1)
                    prov.message_finished(m1, {'outcome': 'completed'}, True)
                    self.assertEqual(calls, [])

                    cur['snap'] = ext_focus
                    prov.set_gui_focus(2)
                    m2 = _wait_for_msg(prov)
                    prov.message_started(m2)
                    prov.message_finished(m2, {'outcome': 'completed'}, True)
                    self.assertEqual(calls, [])

                    cur['snap'] = codex_1
                    prov.set_gui_focus(11)
                    m3 = _wait_for_msg(prov)
                    prov.message_started(m3)
                    prov.message_finished(m3, {'outcome': 'completed'}, True)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0].get('max_attempts'), 1)
                    self.assertEqual(calls[0].get('timeout_ms'), 800)

                    cur['snap'] = codex_2
                    gate.event(0x28, True)
                    gate.event(0x28, False)
                    m4 = _wait_for_msg(prov)
                    prov.message_started(m4)
                    prov.message_finished(m4, {'outcome': 'completed'}, True)
                    self.assertEqual(len(calls), 1)
                finally:
                    stop.set()
                    self.assertTrue(prov.stop().complete)

    def test_build_mismatch_and_access_denied_backoff_without_125hz_spin(self) -> None:
        for lang in ('ko', 'en'):
            for exc, expected_reason in (
                (ValueError('scaleform_ui_handler_identity_mismatch'), 'ui_build_unsupported'),
                (PermissionError('open_process_failed'), 'ui_access_denied'),
            ):
                with self.subTest(lang=lang, reason=expected_reason), use_language(lang):
                    attempts = 0

                    class _FailingReader:
                        def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                            nonlocal attempts
                            attempts += 1
                            raise exc

                        def close(self):
                            return CLOSED

                    stop = threading.Event()
                    owned = object()
                    gate = InputEpochGate(CONTEXT, owned)
                    gate.bind()
                    gate.foreground(True, neutral=True)
                    prov = UIProvider(
                        Path('C:/synthetic'),
                        host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                        _reader_factory=lambda _p: _FailingReader(),
                    )
                    prov.bind_input_gate(gate)
                    prov.start(CONTEXT, owned_handle=owned, stop=stop)
                    try:
                        st = _wait_for_reason(prov, expected_reason, timeout=2.0)
                        self.assertEqual(st['reason'], expected_reason)
                        # Rapid keypresses and _wake signals during the 5s backoff must NOT break backoff.
                        for _ in range(5):
                            gate.event(ord('W'), True)
                            gate.event(ord('W'), False)
                            prov._wake.set()
                            time.sleep(0.03)
                        self.assertLessEqual(attempts, 2)
                        recs = prov.drain_records()
                        err_recs = [r for r in recs if r.get('kind') == 'ui_read_error']
                        self.assertEqual(len(err_recs), 1)
                        self.assertEqual(err_recs[0].get('reason'), expected_reason)
                    finally:
                        stop.set()
                        self.assertTrue(prov.stop().complete)

    def test_data_flow_hub_uses_single_batched_read_subtrees(self) -> None:
        class _FakeSession:
            packet_id = None
            module_base = 0x140000000
            build_id = CONTEXT.build_id

            def begin(self, *_args, **_kwargs):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                self.packet_id = None

        class _FakeDataStore:
            def __init__(self) -> None:
                self.batch_calls = 0
                self.single_calls = 0

            def read_subtrees(self, _session, _game, specs):
                self.batch_calls += 1
                self.last_specs = list(specs)
                return ['gameState', 'PlayerData'], {'gameState': {}, 'PlayerData': {}}

            def read_subtree(self, *_args, **_kwargs):
                self.single_calls += 1
                return {}

            def list_root_contexts(self, *_args, **_kwargs):
                raise AssertionError('list_root_contexts should not run when read_subtrees exists')

        class _NoopReader:
            def read_in_packet(self, *_a, **_k):
                return None

            def read_fitted_modules_in_packet(self, *_a, **_k):
                return None

            def read_cargo_items_in_packet(self, *_a, **_k):
                return None

            def invalidate(self):
                pass

        hub = DataFlowHub()
        ds = _FakeDataStore()
        hub.datastore = ds
        hub.entity_reader = _NoopReader()
        hub.loadout_reader = _NoopReader()
        hub.mission_reader = _NoopReader()
        hub.route_reader = _NoopReader()
        hub._etds_subsystems = ('dummy',)

        fake_status = SimpleNamespace(is_transient_zero_frame=False, flags=0, flags2=0)
        snap = hub.read_snapshot(
            _FakeSession(),
            {'pid': CONTEXT.pid, 'creation': CONTEXT.creation, 'build_id': CONTEXT.build_id},
            status_snapshot=fake_status,
        )
        self.assertIsNotNone(snap)
        self.assertEqual(ds.batch_calls, 1)
        self.assertEqual(ds.single_calls, 0)
        self.assertEqual(len(ds.last_specs), 8)

    def test_empty_button_group_records_bg_meta(self) -> None:
        module_base = 0x140000000
        comp = 0x20000000
        mgr = 0x20001000
        mgr_slot = 0x20002000
        sentinel = mgr + 0x5b0 + 0x28
        group_raw = bytearray(0x60)
        struct.pack_into('<5Q', group_raw, 0, module_base + BUTTON_GROUP_VTABLE_RVA, 1, 2, 4, 8)
        struct.pack_into('<2Q', group_raw, 0x28, sentinel, sentinel)
        group_raw[0x38] = 0
        struct.pack_into('<I', group_raw, 0x3c, 0)
        mem = {
            (mgr, 8): struct.pack('<Q', module_base + MANAGER_VTABLE_RVA),
            (mgr + 0x760, 8): struct.pack('<Q', comp),
            (mgr + 0x790, 8): struct.pack('<Q', comp + 0x58),
            (mgr + 0x5b0, 0x60): bytes(group_raw),
            (comp + 0x150, 8): struct.pack('<Q', mgr),
        }
        for off, vt in COMPONENT_VTABLE_RVAS:
            mem[(comp + off, 8)] = struct.pack('<Q', module_base + vt)

        class _FakeIO:
            session = SimpleNamespace(build_id=BUILD_ID)

            def read(self, addr, size, *_args):
                if (addr, size) in mem:
                    return mem[(addr, size)]
                raise AssertionError(f'Unexpected read {hex(addr)} {size}')

        io = _FakeIO()
        res = _read_registered_resources_fast(
            io,
            module_base,
            {'component': hex(comp), 'manager': hex(mgr), 'manager_owner_slot': hex(mgr_slot)},
        )
        self.assertTrue(res['settled'])
        self.assertEqual(res['resources'], [])
        self.assertIn(mgr, io._button_group_meta)
        self.assertEqual(io._button_group_meta[mgr]['list_nodes'], ())
        self.assertEqual(io._button_group_meta[mgr]['first'], sentinel)
        self.assertEqual(io._button_group_meta[mgr]['last'], sentinel)

    def test_material_state_key_and_keyboard_neutral_vks(self) -> None:
        class _StateHolder(LifecycleMixin):
            def __init__(self, reason: str) -> None:
                self.state = {
                    'phase': 'product_active',
                    'generation': 1,
                    'product_running': True,
                    'accepting_commands': True,
                    'game_owned': True,
                    'owned_game_handle_retained': True,
                    'game_still_running': True,
                    'nvda': 'ready',
                    'last_error': None,
                    'cleanup_state': None,
                    'stop_reason': None,
                    'menus': {'reason': reason, 'error_type': None},
                    'input_observer': {'error': None, 'foreground': True},
                    'dashboard_gate': {'open': False},
                }

        k1 = _StateHolder('ui_focus:menu')._material_state_key()
        k2 = _StateHolder('observed_input_pending')._material_state_key()
        k3 = _StateHolder('ui_build_unsupported')._material_state_key()
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

        for mouse_vk in (0x01, 0x02, 0x04, 0x05, 0x06):
            self.assertNotIn(mouse_vk, _KEYBOARD_NEUTRAL_VKS)
        for gp_vk in (0xC3, 0xCA, 0xDA):
            self.assertNotIn(gp_vk, _KEYBOARD_NEUTRAL_VKS)
        for kbd_vk in (0x20, 0x26, 0x28, 0x41, 0xA4):
            self.assertIn(kbd_vk, _KEYBOARD_NEUTRAL_VKS)

    def test_keyboard_preset_explicit_ui_keys_and_hotas_secondary_preserved(self) -> None:
        base_xml = """\ufeff<?xml version="1.0" encoding="utf-8"?>
<Root PresetName="KeyboardMouseOnly" SortOrder="0">
  <UI_Select>
    <Primary Device="Keyboard" Key="Key_Enter" />
    <Secondary Device="{NoDevice}" Key="" />
  </UI_Select>
  <UI_Up>
    <Primary Device="Keyboard" Key="Key_UpArrow" />
    <Secondary Device="SaitekX52" Key="Joy_POV1Up" />
  </UI_Up>
  <UI_Down>
    <Primary Device="Keyboard" Key="Key_DownArrow" />
    <Secondary Device="{NoDevice}" Key="" />
  </UI_Down>
</Root>
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            schemes = root / 'install' / 'Products' / 'elite-dangerous-odyssey-64' / 'ControlSchemes'
            schemes.mkdir(parents=True)
            (schemes / 'KeyboardMouseOnly.binds').write_text(base_xml, encoding='utf-8')
            bdir = root / 'Bindings'
            bdir.mkdir(parents=True)
            (bdir / 'StartPreset.4.start').write_text('KeyboardMouseOnly\n' * 4, encoding='utf-8')

            apply_keyboard_preset(directory=bdir, install_root=root / 'install')
            out = ET.fromstring((bdir / PRESET_FILENAME).read_text(encoding='utf-8-sig'))
            ui_sel = out.find('UI_Select')
            self.assertEqual(ui_sel.find('Primary').get('Key'), 'Key_Space')
            self.assertEqual(ui_sel.find('Secondary').get('Key'), 'Key_Enter')
            ui_up = out.find('UI_Up')
            self.assertEqual(ui_up.find('Primary').get('Key'), 'Key_W')
            self.assertEqual(ui_up.find('Secondary').get('Device'), 'SaitekX52')
            self.assertEqual(ui_up.find('Secondary').get('Key'), 'Joy_POV1Up')
            ui_down = out.find('UI_Down')
            self.assertEqual(ui_down.find('Primary').get('Key'), 'Key_S')
            self.assertEqual(ui_down.find('Secondary').get('Key'), 'Key_DownArrow')

    def test_format_route_readiness_reports_deploy_blockers_ko_and_en(self) -> None:
        for lang, expected in (
            ('ko', ('FSD 도약 불가', '착륙장치 전개 중', '화물 스쿠프 전개 중', '무장 전개 중')),
            ('en', ('FSD blocked', 'landing gear deployed', 'cargo scoop deployed', 'hardpoints deployed')),
        ):
            with self.subTest(lang=lang), use_language(lang):
                txt = format_route_readiness(
                    system_name='Matet',
                    destination='Sharur',
                    fuel_main=2.0,
                    fuel_capacity=4.0,
                    supercruise=False,
                    docked=False,
                    mass_locked=False,
                    fsd_cooldown=False,
                    fsd_charging=False,
                    nav_route=None,
                    scoopable_classes=frozenset('KGBFOAM'),
                    landing_gear=True,
                    cargo_scoop=True,
                    hardpoints=True,
                )
                for token in expected:
                    self.assertIn(token, txt)

    def test_enhanced_context_and_hotkey_suspend_compass_align_during_sca(self) -> None:
        class _CtxHarness(EnhancedBeaconSyncMixin):
            _owner_thread_id = threading.get_ident()
            dashboard_gate = None
            controller = None
            post_jump_avoidance = None

            def _read_valid_state(self, key: str):
                return {'flight.supercruise_assist': True, 'context.vehicle': 'ship'}.get(key)

            def _is_game_foreground(self) -> bool:
                return True

        ctx = _CtxHarness()._snapshot_enhanced_context()
        self.assertTrue(ctx['supercruise_assist'])

        class _FakeAlign:
            def __init__(self) -> None:
                self.enabled = False
                self.suspended = False

            def set_enabled(self, v: bool) -> None:
                self.enabled = v

            def update_context(self, **kwargs) -> None:
                if 'suspended' in kwargs:
                    self.suspended = bool(kwargs['suspended'])

            def status(self) -> dict:
                return {'enabled': self.enabled, 'suspended': self.suspended}

        class _FakeBeacon:
            enabled = True

            def toggle(self) -> bool:
                self.enabled = True
                return True

            def status(self) -> dict:
                return {'enabled': self.enabled}

        class _HkHarness(HotkeysMixin):
            def __init__(self) -> None:
                self.spatial_beacon = _FakeBeacon()
                self.compass_align = _FakeAlign()
                self.provider = None
                self._escape_align_active = False
                self._escape_probe_active = False
                self._interdiction_auto_beacon_active = False
                self.state = {}
                self.engine = SimpleNamespace(
                    make_message=lambda text, prio, key, scope=None: SpeechMessage(text, prio, key),
                )

            def _hotkey_out_of_game_blocked(self) -> bool:
                return False

            def _ensure_beacon_and_align(self) -> None:
                pass

            def _read_valid_state(self, key: str):
                return {'flight.supercruise_assist': True, 'warning.interdicted': False}.get(key)

            def _sync_dashboard_context(self) -> None:
                pass

            def _resolve_live_compass_snapshot(self, *_a, **_k):
                return None

            def _recent_destination_name(self):
                return 'Otegine'

            def _latest_ship_state_snapshot(self):
                return None

            def record(self, *_a, **_k) -> None:
                pass

            def deliver(self, msgs) -> None:
                spoken.extend(m.text for m in msgs)

        spoken: list[str] = []
        hk = _HkHarness()
        hk._handle_compass_beacon_toggle()
        self.assertTrue(hk.compass_align.suspended)
        self.assertEqual(len(spoken), 1)
        self.assertNotIn('Otegine', spoken[0])  # Left Alt + D names the destination.

    def test_text_input_survives_builtin_sibling_class_lookup_error(self) -> None:
        from unittest.mock import patch
        from native.hubs.scaleform.screens import text_input as ti

        node = {'address': 0x100, 'name': 'shipNameInput', 'kind': 'container', 'own_visible': True}
        parent = {'address': 0x200, 'name': 'form', 'kind': 'container', 'own_visible': True}
        sib = {'address': 0x300, 'name': 'titleLabel', 'kind': 'container', 'own_visible': True}
        graph = SimpleNamespace(menu=SimpleNamespace(children=lambda n: (sib,) if n is parent else ()))

        def _boom(*_a, **_k):
            raise ValueError('builtin_flash_sprite_no_custom_traits')

        with (
            patch.object(ti, '_safe_from_display', return_value={'address': 0x300}),
            patch.object(ti, '_cached_class_name', side_effect=_boom),
            patch.object(ti, '_read_node_first_text', return_value='Ship Name'),
            patch.object(ti, '_read_fields_fast', return_value={}),
            patch.object(ti, '_read_text_ref', return_value=None),
            patch.object(ti, '_read_ref_or_child_text', return_value=None),
            patch.object(ti, '_read_string_field_fast', return_value=None),
            patch.object(ti, '_read_reference_fast', return_value=None),
            patch.object(ti, '_read_field_fast', return_value=None),
        ):
            texts, _desc, _val, _editing = ti._extract_text_input_context(
                graph, node, None, 'core.components::InputField', ((parent, 'Container'),), None,
                root_class='NewCommanderScreenApp',
            )
        self.assertTrue(any('Ship Name' in t for t in texts))


if __name__ == '__main__':
    unittest.main()
