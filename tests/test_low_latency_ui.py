"""Unit tests for the ultra-low-latency Scaleform UI, input, and speech pipeline."""
from __future__ import annotations

from pathlib import Path
import struct
import threading
import time
from types import SimpleNamespace
import unittest

from elite_access.input_observation import InputEpochGate
from elite_access.product_provider import HostContextProof
from elite_access.product_provider import ProductContext
from elite_access.protocol import SpeechLease, SpeechMessage
from elite_access.speech_service import PrismBackend, SpeechService
from elite_access.ui import UIProvider
from native.hubs.scaleform.constants import BUILD_ID, VT
from native.collector.packet_session import Limits
from native.hubs.scaleform import focus as focus_mod, root_select as root_select_mod
from native.hubs.scaleform.constants import BUTTON_GROUP_VTABLE_RVA
from native.hubs.scaleform.constants import REGISTRY_RVA as _SCHEDULER_REGISTRY_RVA
from native.hubs.scaleform.models import UIFocusSnapshot, UISessionCache
from native.hubs.scaleform.resources import _scaleform_hash24


CONTEXT = ProductContext(
    build_id='a' * 64,
    executable='C:/Game/EliteDangerous64.exe',
    pid=1234,
    creation=5678,
    session_id='low-latency-test',
    generation=1,
)


class _FakePrismBackendImpl:
    def __init__(self) -> None:
        self.name = 'NVDA'
        self.features = SimpleNamespace(
            is_supported_at_runtime=True,
            supports_braille=True,
            supports_stop=True,
        )
        self.spoken: list[tuple[str, bool]] = []
        self.brailled: list[str] = []
        self.stopped = 0

    def speak(self, text: str, interrupt: bool = False) -> None:
        self.spoken.append((text, interrupt))

    def braille(self, text: str) -> None:
        self.brailled.append(text)

    def stop(self) -> None:
        self.stopped += 1


class _FakePrismModule:
    def __init__(self, impl) -> None:
        self._impl = impl

    def Context(self):
        impl = self._impl
        return SimpleNamespace(create_best=lambda: impl, create=lambda _bid: impl)


def _msg(text: str, *, priority: int = 50, key: str = 'k', scope: str | None = 'current_menu'):
    lease = None
    if scope is not None:
        lease = SpeechLease(
            'a' * 64, 'sess', 1, scope, 1,
            '2026-11-30T00:00:00+00:00', '2026-11-30T00:01:00+00:00',
        )
    return SpeechMessage(text, priority, key, live_eligible=True, lease=lease)


def _snap(text: str, *, root_class: str = 'StationMenu2App', screen_kind: str = 'station_service',
          screen_label: str = '정거장 서비스') -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind=screen_kind,
        root_class=root_class,
        screen_label=screen_label,
        section_name=None,
        section_label=None,
        popup_label=None,
        control_name=None,
        control_class='stationservices.components.ItemRenderers::NavigationStationButton',
        texts=(text,),
        enabled=True,
        gui_focus=5,
        validated=True,
        elapsed_ms=10,
        request_count=74,
    )


class LowLatencyUITests(unittest.TestCase):
    def test_speech_interrupt_focus_cuts_off_completed_focus_but_preserves_alerts(self) -> None:
        impl = _FakePrismBackendImpl()
        backend = PrismBackend(_prism_module=_FakePrismModule(impl))
        done = threading.Event()
        svc = SpeechService(
            backend,
            is_current=lambda _m: True,
            on_message_finished=lambda _m, _r, _ok: done.set(),
        )
        try:
            # 1. Speak a focus utterance -> async speak() completes quickly, _last_spoken_was_focus=True.
            svc.enqueue([_msg('Mission Board', key='f1', scope='current_menu')])
            self.assertTrue(done.wait(2.0))
            self.assertEqual(impl.stopped, 0)
            # Explicit navigation keydown interrupt cuts off stale NVDA speech once.
            self.assertTrue(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(impl.stopped, 1)
            # Duplicate interrupt without a new focus speech does not spam stop().
            self.assertFalse(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(impl.stopped, 1)

            # 2. Speak a non-focus alert (scope=None) -> interrupt_focus must NOT cut off the alert!
            done.clear()
            svc.enqueue([_msg('연료 부족 경고', priority=95, key='alert1', scope=None)])
            self.assertTrue(done.wait(2.0))
            self.assertFalse(svc.interrupt_focus(reason='navigation_keydown'))
            self.assertEqual(impl.stopped, 1)
        finally:
            self.assertTrue(svc.stop(2.0)['complete'])

    def test_input_gate_ui_stamp_survives_keyup_and_invalidates_on_next_keydown(self) -> None:
        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        wake = threading.Event()
        gate.set_keydown_wake(wake)
        gate.bind()
        gate.foreground(True, neutral=True)

        # Fresh keydown sets keydown_changed and wakes registered Event immediately.
        gate.event(0x28, True)  # VK_DOWN
        self.assertTrue(gate.keydown_changed.is_set())
        self.assertTrue(wake.is_set())
        self.assertFalse(gate.can_observe())  # legacy flight gate still waits for key-up
        self.assertTrue(gate.can_observe_ui())  # active-UI gate observes immediately on keydown

        stamp1 = gate.ui_stamp(CONTEXT, owned, gate.clock_ns())
        self.assertTrue(gate.ui_current(stamp1))

        # Auto-repeat of the same held key does NOT invalidate stamp1 or fire keydown_changed again.
        gate.keydown_changed.clear()
        wake.clear()
        gate.event(0x28, True)
        self.assertFalse(gate.keydown_changed.is_set())
        self.assertFalse(wake.is_set())
        self.assertTrue(gate.ui_current(stamp1))

        # Key-up of the same press does NOT invalidate stamp1!
        gate.event(0x28, False)
        self.assertTrue(gate.ui_current(stamp1))

        # Next fresh keydown DOES invalidate stamp1 immediately.
        gate.event(0x28, True)
        self.assertFalse(gate.ui_current(stamp1))
        self.assertTrue(gate.keydown_changed.is_set())

    def test_ui_provider_reads_on_keydown_and_streams_during_held_scroll(self) -> None:
        owned = object()
        gate = InputEpochGate(CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)

        items = ['Mission Board', 'Commodities Market', 'Outfitting']
        idx = [0]

        class _ScrollingReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                cur = items[min(idx[0], len(items) - 1)]
                return _snap(cur), time.monotonic_ns()

            def close(self):
                from elite_access.product_provider import ProviderStopProof
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: _ScrollingReader(),
        )
        provider.bind_input_gate(gate)
        provider.set_gui_focus(5)
        stop = threading.Event()
        provider.start(CONTEXT, owned_handle=owned, stop=stop)
        try:
            # Wait for initial Mission Board announcement.
            self.assertTrue(provider.publication_ready.wait(1.0))
            msgs = provider.poll_messages(verified_only=True)
            self.assertEqual(len(msgs), 1)
            self.assertIn('Mission Board', msgs[0].text)
            provider.message_started(msgs[0])
            provider.message_finished(msgs[0], {'outcome': 'completed'}, True)
            provider.publication_ready.clear()

            # Press and HOLD Down arrow (NO keyup yet!) -> should still read & publish immediately!
            idx[0] = 1
            gate.event(0x28, True)
            self.assertTrue(provider.publication_ready.wait(1.0))
            msgs2 = provider.poll_messages(verified_only=True)
            self.assertEqual(len(msgs2), 1)
            self.assertIn('Commodities Market', msgs2[0].text)
            provider.message_started(msgs2[0])
            provider.message_finished(msgs2[0], {'outcome': 'completed'}, True)
            provider.publication_ready.clear()

            # Continue holding Down arrow while game highlight moves to Outfitting -> held scroll picks it up!
            idx[0] = 2
            self.assertTrue(provider.publication_ready.wait(1.0))
            msgs3 = provider.poll_messages(verified_only=True)
            self.assertEqual(len(msgs3), 1)
            self.assertIn('Outfitting', msgs3[0].text)
        finally:
            gate.event(0x28, False)
            stop.set()
            self.assertTrue(provider.stop().complete)

    def test_scaleform_hash24_matches_verified_live_asstring_vectors(self) -> None:
        self.assertEqual(_scaleform_hash24(b''), 0x1505)
        self.assertEqual(_scaleform_hash24(b'Array'), 0xd08efc)
        self.assertEqual(_scaleform_hash24(b'void'), 0x6afbb1)
        self.assertEqual(_scaleform_hash24(b'String'), 0xcb1fd0)
        self.assertEqual(_scaleform_hash24(b'FocusManager'), 0xebe2da)
        self.assertEqual(_scaleform_hash24(b'StationMenu2App'), 0x31175f)
        self.assertEqual(_scaleform_hash24(b'core.focus'), 0x62271c)

    def test_try_select_active_root_fast_hits_and_fails_closed_on_dialog_open(self) -> None:
        base = 0x140000000
        mem: dict[tuple[int, int], bytes] = {}
        mod_mem: dict[tuple[int, int], bytes] = {}

        def put(addr: int, data: bytes) -> None:
            mem[(addr, len(data))] = data

        # Scheduler header
        mod_mem[(_SCHEDULER_REGISTRY_RVA + 0x30, 16)] = struct.pack('<2Q', 2, 0x200000)
        # Record vectors (0x30 bytes at rec+0x18)
        rec = 0x210000
        vec_raw = struct.pack('<6Q', 0, 0, 0, 4, 1, 0x220000)
        put(rec + 0x18, vec_raw)
        # Button group at manager+0x5b0 (0x60 bytes)
        mgr = 0x230000
        node1 = 0x240000
        sentinel = mgr + 0x5b0 + 0x28
        grp_buf = bytearray(0x60)
        struct.pack_into('<5Q', grp_buf, 0, base + BUTTON_GROUP_VTABLE_RVA, 1, 2, 4, 8)
        struct.pack_into('<2Q', grp_buf, 0x28, node1, node1)
        grp_buf[0x38] = 0
        struct.pack_into('<I', grp_buf, 0x3c, 1)
        put(mgr + 0x5b0, bytes(grp_buf))
        # Single linked-list node
        res = 0x250000
        put(node1, struct.pack('<3Q', sentinel, sentinel, res))
        # Active root chain
        holder, movie, sr, stage, root_disp, root_as3, root_traits = (
            0x260000, 0x270000, 0x280000, 0x290000, 0x2a0000, 0x2b0000, 0x2c0000,
        )
        put(res + 0x3a8, struct.pack('<Q', holder))
        put(holder + 0x18, struct.pack('<Q', movie))
        put(movie + 0x18, struct.pack('<Q', sr))
        put(sr + 0x198, struct.pack('<Q', stage))
        put(stage + 0x110, struct.pack('<Q', root_disp))
        rd_buf = bytearray(0x70)
        struct.pack_into('<Q', rd_buf, 0, base + VT['container'])
        struct.pack_into('<Q', rd_buf, 0x38, stage)
        struct.pack_into('<H', rd_buf, 0x6a, 0x4000)
        rd_buf[0x6d] = 0x10
        put(root_disp, bytes(rd_buf))
        root_as3_slot = root_disp + 0x50
        put(root_as3_slot, struct.pack('<Q', root_as3))
        ra_buf = bytearray(0x90)
        struct.pack_into('<Q', ra_buf, 0, base + 0x04ec3fe0)
        struct.pack_into('<Q', ra_buf, 0x28, root_traits)
        struct.pack_into('<Q', ra_buf, 0x88, root_disp)
        put(root_as3, bytes(ra_buf))
        put(root_as3 + 0x40, b'\x01')  # isOpen = True
        put(root_as3 + 0x41, b'\x00')  # isClosing = False
        # Resident closed higher-priority DialogBoxApp
        dlg_res, dlg_holder, dlg_as3 = 0x350000, 0x360000, 0x3b0000
        put(dlg_res + 0x3a8, struct.pack('<Q', dlg_holder))
        put(dlg_as3 + 0x40, b'\x00')  # DialogBoxApp isOpen = False

        from native.hubs.scaleform.constants import BUILD_ID as _SF_BUILD_ID

        class _FakeIO:
            session = SimpleNamespace(supports_read_batch=True, build_id=_SF_BUILD_ID)
            limits = Limits(max_requests=500, max_seconds=3.0)
            phase = ''

            def module_read(self, rva: int, size: int) -> bytes:
                return mod_mem[(rva, size)]

            def read(self, addr: int, size: int, _slot: int, _owner: int, _span: int) -> bytes:
                return mem[(addr, size)]

            def read_many(self, keys):
                return tuple(mem[(k[0], k[1])] for k in keys)

        cache = UISessionCache(base)
        fast_payload = {
            'gui_focus': 5,
            'module_base': base,
            'group_count': 2,
            'group_array': 0x200000,
            'records': ({'record': rec, 'record_slot': 0x200008, 'vectors_raw': vec_raw},),
            'groups': ({
                'manager': mgr,
                'manager_slot': 0x2200d0,
                'component': 0x220000,
                'first': node1,
                'last': node1,
                'stored_target_count': 1,
                'list_nodes': ((node1, sentinel, sentinel, sentinel, res),),
            },),
            'higher_prio_checks': ({
                'resource': dlg_res,
                'resource_slot': 0x340010,
                'holder': dlg_holder,
                'prio': 0,
                'screen_kind': 'dialog',
                'root_as3': dlg_as3,
                'root_as3_slot': 0x3a0050,
                'is_open_off': 0x40,
            },),
            'chosen': {
                'prio': 3,
                'cls': 'StationMenu2App',
                'screen_kind': 'station_service',
                'screen_label': '정거장 서비스',
                'resource': res,
                'resource_slot': node1 + 16,
                'manager': mgr,
                'holder': holder,
                'movie': movie,
                'script_root': sr,
                'stage': stage,
                'root': root_disp,
                'root_bridge_index': 0x10,
                'root_as3': root_as3,
                'root_as3_slot': root_as3_slot,
                'root_traits': root_traits,
                'root_instance_vtable_rva': 0x04ec3fe0,
                'is_open_off': 0x40,
                'is_closing_off': 0x41,
                'chain': {'root': hex(root_disp), 'root_owner_slot': hex(stage + 0x110), 'holder': hex(holder)},
            },
        }
        cache.active_root_fast = fast_payload
        io = _FakeIO()

        # 1. Clean hit
        chosen = root_select_mod._try_select_active_root_fast(io, base, gui_focus=5, cache=cache)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen[1], 'StationMenu2App')
        self.assertEqual(chosen[6]['as3'], root_as3)

        # 2. Resident DialogBoxApp flips isOpen=1 -> MUST fail closed and clear active_root_fast!
        put(dlg_as3 + 0x40, b'\x01')
        self.assertIsNone(root_select_mod._try_select_active_root_fast(io, base, gui_focus=5, cache=cache))
        self.assertIsNone(cache.active_root_fast)

        # 3. Restore DialogBoxApp closed, mutate button-group node -> MUST fail closed!
        put(dlg_as3 + 0x40, b'\x00')
        put(node1, struct.pack('<3Q', sentinel, sentinel, 0x999990))
        cache.active_root_fast = fast_payload
        self.assertIsNone(root_select_mod._try_select_active_root_fast(io, base, gui_focus=5, cache=cache))
        self.assertIsNone(cache.active_root_fast)

    def test_windows_input_observer_output_ready_allow_held_permits_active_ui_delivery(self) -> None:
        from elite_access.windows_input_observer import WindowsInputObserver

        owned = object()
        fake_api = SimpleNamespace(foreground=lambda: 0x1234)
        obs = WindowsInputObserver(
            CONTEXT, owned,
            owner_check=lambda _c, _h: None,
            stop=threading.Event(),
            _api_factory=lambda: fake_api,
        )
        obs._api = fake_api
        obs._hook = object()
        obs._thread = SimpleNamespace(is_alive=lambda: True)
        obs._target_hwnd = 0x1234
        obs.gate.bind()
        obs.gate.foreground(True, neutral=True)
        # Hold Down arrow -> legacy output_ready() blocks, active-UI output_ready(allow_held=True) allows!
        obs.gate.event(0x28, True)
        self.assertFalse(obs.output_ready())
        self.assertTrue(obs.output_ready(allow_held=True))
        # Losing foreground STILL blocks even with allow_held=True!
        fake_api.foreground = lambda: 0x9999
        self.assertFalse(obs.output_ready(allow_held=True))

    def test_fast_packet_anchor_race_retries_in_place_without_killing_collector(self) -> None:
        from unittest.mock import patch
        from native.collector.packet_session import PacketAnchorChanged

        game = {'pid': 1234, 'creation': 5678, 'path': 'C:/Game/EliteDangerous64.exe'}

        class _FakeFastSession:
            supports_fast_packet = True
            supports_read_batch = True
            connection_failed = False
            closed = False
            module_base = 0x140000000
            build_id = BUILD_ID
            packet_id = None

            def __init__(self) -> None:
                self.game = game
                self.begins = 0
                self.discards = 0

            def begin(self, max_cmd, max_ms, *, fast=False):
                self.begins += 1
                self.packet_id = self.begins
                return {'packet_id': self.packet_id}

            def end_retry(self):
                self.packet_id = None
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 9}

            def discard(self):
                self.discards += 1
                self.packet_id = None

        sess = _FakeFastSession()
        cache = UISessionCache(0x140000000)
        attempts = [0]
        expected_snap = _snap('Contacts')

        def fake_once(*_a, **_kw):
            attempts[0] += 1
            if attempts[0] == 1:
                sess.packet_id = None  # collector already discarded fast packet non-terminally
                return None, True
            return expected_snap, False

        with patch('native.hubs.scaleform.focus._read_active_ui_focus_once', side_effect=fake_once):
            snap = focus_mod.read_active_ui_focus(sess, game=game, gui_focus=5, cache=cache)
        self.assertEqual(snap, expected_snap)
        self.assertEqual(attempts[0], 2)
        self.assertFalse(sess.connection_failed)


if __name__ == '__main__':
    unittest.main()
