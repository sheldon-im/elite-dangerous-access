"""Offline regression tests for the single authoritative in-game cockpit session gate (#124)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import queue
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from elite_access.accessibility import AccessibilityEngine
from elite_access.assistive_controls import AssistiveController
from elite_access.dashboard import ShipDashboard, VK_OEM_2
from elite_access.dashboard_input import FLIGHT_HOTKEY_MAP, VK_DIVIDE, VK_TAB, DashboardKeyGate
from elite_access.i18n import use_language
from elite_access.official_data import OfficialOrigin, OfficialSample
from elite_access.product_provider import MenuObservation, ProviderStopProof
from elite_access import runtime as product
from elite_access import runtime_common as common
from elite_access.ui import UIProvider
from native.hubs.scaleform.models import HudTelemetrySnapshot, UIFocusSnapshot


def _make_sample(source: str, payload: dict, rev: int, *, reader_run_id: str, path: str) -> OfficialSample:
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    sha = hashlib.sha256(raw).hexdigest()
    origin = OfficialOrigin(
        source=source,
        reader_run_id=reader_run_id,
        path=path,
        device_id='0x1',
        file_id='0x2',
        identity_method='os.fstat.st_dev_st_ino',
        continuity_epoch=1,
        continuity_reason='initial',
        start_offset=0,
        end_offset=len(raw),
        raw_sha256=sha,
        canonical_payload_sha256=sha,
        read_started_monotonic_ns=rev * 100,
        read_completed_monotonic_ns=rev * 100 + 10,
        read_completed_at=payload['timestamp'],
        revision=rev,
    )
    return OfficialSample(payload, origin)


def _make_ui_snapshot(*, root_class: str, screen_kind: str, screen_label: str, texts: tuple[str, ...]) -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind=screen_kind,
        root_class=root_class,
        screen_label=screen_label,
        section_name=None,
        section_label=None,
        popup_label=None,
        control_name='btn',
        control_class='Button',
        focused_index=0,
        slot_id=None,
        texts=texts,
        enabled=True,
        toggled=None,
        expanded=None,
        is_text_input=False,
        input_value=None,
        is_editing=False,
        description=None,
    )


class DashboardKeyGateInGameTests(unittest.TestCase):
    def test_in_game_blocked_rejects_dashboard_hotkeys_boost_and_repeat_while_allowing_ctrl_alt_f(self) -> None:
        wake = threading.Event()
        gate = DashboardKeyGate(wake_event=wake)
        self.assertFalse(gate.status()['in_game_blocked'])

        gate.configure(in_game_blocked=True)
        gate.configure_boost_guard(enabled=True, active=True, reason='landing_gear')
        gate.configure_flight_repeat_filter(active=True, axis_vks=(0x57,))  # 'W'
        self.assertTrue(gate.status()['in_game_blocked'])

        # '/' and Numpad '/' pass through cleanly without opening dashboard.
        for toggle_vk in (VK_OEM_2, VK_DIVIDE):
            self.assertFalse(gate.handle_key(toggle_vk, True, live_modifiers=(False, False, False)))
            self.assertFalse(gate.handle_key(toggle_vk, False, live_modifiers=(False, False, False)))
            self.assertFalse(gate.is_open)
            self.assertEqual(gate.status()['last_reject_reason'], 'not_in_game')

        # Left Alt + letter flight/tactical/beacon hotkeys pass through with zero queued commands.
        for letter in sorted(FLIGHT_HOTKEY_MAP):
            vk = ord(letter.upper())
            self.assertFalse(gate.handle_key(vk, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertFalse(gate.handle_key(vk, False, live_modifiers=(True, False, False), alt_sides=(True, False)))

        # Tab boost guard does not consume Tab outside cockpit gameplay.
        self.assertFalse(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))

        # Flight repeat filter does not suppress keys outside cockpit gameplay.
        self.assertFalse(gate.handle_key(0x57, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(0x57, True, live_modifiers=(False, False, False)))
        self.assertFalse(gate.handle_key(0x57, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.status()['flight_repeat_suppressed_count'], 0)

        # Global Ctrl+Alt+F9..F12 continue passing through untouched.
        for f_vk in (0x78, 0x79, 0x7A, 0x7B):
            self.assertFalse(gate.handle_key(f_vk, True, live_modifiers=(True, True, False), alt_sides=(True, False)))
            self.assertFalse(gate.handle_key(f_vk, False, live_modifiers=(True, True, False), alt_sides=(True, False)))

        self.assertTrue(gate.commands.empty())
        self.assertFalse(wake.is_set())

        # Restoring in_game_blocked=False immediately restores '/', Left Alt hotkeys, and Tab boost guard.
        gate.configure(in_game_blocked=False)
        self.assertFalse(gate.status()['in_game_blocked'])

        # When both text_input_blocked and in_game_blocked are True, text_input_blocked takes priority.
        gate.configure(text_input_blocked=True, in_game_blocked=True)
        self.assertFalse(gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
        self.assertEqual(gate.status()['last_reject_reason'], 'text_input_blocked')
        gate.configure(text_input_blocked=False, in_game_blocked=False)
        self.assertTrue(gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_OEM_2, False, live_modifiers=(False, False, False)))
        self.assertTrue(gate.is_open)
        self.assertIsNone(gate.status()['last_reject_reason'])
        self.assertEqual(gate.commands.get_nowait(), 'toggle')
        gate.close_from_worker()

        self.assertTrue(gate.handle_key(ord('S'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('S'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:speed')

        self.assertTrue(gate.handle_key(VK_TAB, True, live_modifiers=(False, False, False)))
        self.assertTrue(gate.handle_key(VK_TAB, False, live_modifiers=(False, False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'boost_guard_blocked')


class ProductWorkerInGameGateTests(unittest.TestCase):
    def _build_worker(self, tmpdir: Path, *, build_id: str = 'a' * 64, session_id: str = 'sess-124'):
        now_dt = [datetime.now(timezone.utc) - timedelta(seconds=2)]
        cfg = {
            'mode': 'product',
            'project': str(tmpdir),
            'session_id': session_id,
            'attach_existing': True,
            'auto_launch': False,
        }
        w = product.ProductWorker(cfg)
        exe_path = tmpdir / 'EliteDangerous64.exe'
        exe_path.write_bytes(b'dummy-exe')
        w.install = {'build_id': build_id, 'install_root': str(tmpdir), 'executable': str(exe_path)}
        w.signature = common.executable_signature(exe_path)
        w.state['game'] = {'pid': 4242}
        w.state['product_running'] = True
        w.bindings = {}

        engine = AccessibilityEngine(
            live=True,
            expected_build_id=build_id,
            expected_session_id=session_id,
            now=lambda: now_dt[0],
        )
        j_run = '1' * 32
        s_run = '2' * 32
        engine.bind_official_reader('journal', j_run)
        engine.bind_official_reader('status', s_run)

        w.engine = engine
        w.controller = AssistiveController(engine, mode='product')
        w.dashboard = ShipDashboard(engine)
        w.dashboard_gate = DashboardKeyGate()

        delivered: list = []
        recorded: list = []
        rec_seq = [0]

        def _record(src, kind, payload, **_kw):
            rec_seq[0] += 1
            recorded.append((src, kind, payload))
            return {
                'schema': 1,
                'build_id': build_id,
                'session_id': session_id,
                'seq': rec_seq[0],
                'observed_at': now_dt[0].isoformat().replace('+00:00', 'Z'),
                'source': src,
                'kind': kind,
                'payload': payload,
            }

        w.deliver = lambda msgs: delivered.extend(msgs)
        w.record = _record
        w.refresh_speech = lambda: None
        w._refresh_owner_after_blocking_call = lambda: True
        w.retained_game = lambda: {'status': 'running', 'running': True}

        revs = {'journal': 0, 'status': 0}

        def feed(source: str, payload: dict, *, step_ms: int = 50) -> None:
            now_dt[0] = now_dt[0] + timedelta(milliseconds=step_ms)
            ts = now_dt[0].isoformat().replace('+00:00', 'Z')
            revs[source] += 1
            rev = revs[source]
            body = dict(payload)
            body.setdefault('timestamp', ts)
            run_id = j_run if source == 'journal' else s_run
            path = str(tmpdir / ('Journal.log' if source == 'journal' else 'Status.json'))
            sample = _make_sample(source, body, rev, reader_run_id=run_id, path=path)
            buf = [sample]

            class _Reader:
                reader_run_id = run_id

                def poll_samples(self, **_kw):
                    out = list(buf)
                    buf.clear()
                    return out

                def drain_diagnostics(self):
                    return []

            w.readers = [(source, _Reader())]

        return w, engine, now_dt, delivered, recorded, feed

    def test_main_menu_suppression_activation_after_loadgame_and_shutdown_teardown_ko_en(self) -> None:
        class _DummyBeacon:
            def __init__(self, *, initially_enabled: bool = False):
                self.enabled = initially_enabled
                self.foreground = True
                self.docked = False
                self.gui_focus = 0
                self.dashboard_open = False
                self.backend_error = None
                self.suppressed = False
                self.colliders = ()
                self.orbital_updates = []
                self.pad_updates = []

            def set_enabled(self, val: bool) -> bool:
                self.enabled = bool(val)
                return self.enabled

            def toggle(self) -> bool:
                return self.set_enabled(not self.enabled)

            def status(self) -> dict:
                return {
                    'enabled': self.enabled,
                    'backend_error': self.backend_error,
                    'foreground': self.foreground,
                    'suppressed': self.suppressed,
                }

            def update_context(self, *, docked=None, landed=None, suspended=None, gui_focus=None, dashboard_open=None, foreground=None) -> None:
                if docked is not None:
                    self.docked = bool(docked)
                if gui_focus is not None:
                    self.gui_focus = gui_focus
                if dashboard_open is not None:
                    self.dashboard_open = bool(dashboard_open)
                if foreground is not None:
                    self.foreground = bool(foreground)

            def set_combat_state(self, **_kw) -> None:
                pass

            def set_duck_scale(self, _s: float) -> None:
                pass

            def update_compass(self, *_a, **_kw) -> None:
                pass

            def update_crosshair(self, *_a, **_kw) -> None:
                pass

            def update_hostiles(self, *_a, **_kw) -> None:
                pass

            def update_orbital(self, snap) -> None:
                self.orbital_updates.append(snap)

            def update_pad(self, snap) -> None:
                self.pad_updates.append(snap)

            def update_proximity(self, _lvl, *, impact=False, suppressed=False) -> None:
                self.suppressed = bool(suppressed)

            def update_obstacle_evasion(self, **_kw) -> bool:
                return False

            def update_star_evasion(self, **_kw) -> bool:
                return False

            def update_colliders(self, cols) -> None:
                self.colliders = tuple(cols)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang), tempfile.TemporaryDirectory() as tmp:
                w, engine, _now_dt, delivered, _recorded, feed = self._build_worker(Path(tmp))
                main_menu_snap = _make_ui_snapshot(
                    root_class='MainMenuApp',
                    screen_kind='main_menu',
                    screen_label='Main Menu',
                    texts=('Continue',),
                )

                class _FakeUIProvider(UIProvider):
                    def __init__(self):
                        super().__init__(Path(tmp), host_check=lambda: None)
                        self._current_snapshot = main_menu_snap
                        self.hud_monitoring = False
                        self.sc_monitoring = False
                        self.radar_monitoring = False
                        self.poll_obs = [
                            MenuObservation(
                                context=None,
                                kind='ui_focus',
                                payload={'text': 'Main Menu, Continue'},
                                received_at='2026-12-13T12:00:00Z',
                            )
                        ]
                        self.pending_ui_msgs = [
                            engine.make_message('메인 메뉴, Continue' if lang == 'ko' else 'Main Menu, Continue', 60, 'ui:main_menu')
                        ]

                    def status(self):
                        return {'ready': True}

                    def poll(self):
                        out = list(self.poll_obs)
                        self.poll_obs.clear()
                        return out

                    def poll_messages(self):
                        out = list(self.pending_ui_msgs)
                        self.pending_ui_msgs.clear()
                        return out

                    def is_alive_healthy(self):
                        return True

                    def in_text_input(self):
                        return False

                    def has_live_ui_focus_for_cancel(self):
                        return self._current_snapshot is not None

                    def set_gui_focus(self, gui_focus, *, paused_for_dashboard=False):
                        self._gui_focus = gui_focus
                        self._paused = paused_for_dashboard

                    def set_compass_streaming(self, enabled, *, callback=None):
                        self._compass_streaming = bool(enabled)

                    def set_hud_monitoring(self, enabled, *, callback=None, interval_s=1.25, topic='distance'):
                        self.hud_monitoring = bool(enabled)

                    def set_ship_computer_monitoring(self, enabled, *, callback=None, interval_s=1.0):
                        self.sc_monitoring = bool(enabled)

                    def set_orbital_monitoring(self, enabled, *, callback=None, interval_s=0.14):
                        pass

                    def set_docking_monitoring(self, enabled, *, callback=None, interval_s=0.35):
                        pass

                    def set_combat_survival_monitoring(self, enabled, *, callback=None, interval_s=1.1, read_combat=True):
                        pass

                    def set_collision_monitoring(self, enabled, *, callback=None, interval_s=0.28):
                        pass

                    def set_radar_monitoring(self, enabled, *, callback=None, interval_s=0.35):
                        self.radar_monitoring = bool(enabled)

                    def latest_compass_snapshot(self, max_age_s=1.5):
                        return None

                    def latest_radar_snapshot(self, max_age_s=2.5):
                        return None

                    def latest_ship_state_snapshot(self, max_age_s=6.0):
                        return None

                    def latest_data_flow_snapshot(self, max_age_s=15.0):
                        return None

                    def query_data_flow(self, domain, max_age_s=15.0):
                        return None

                    def native_status_read_seq(self):
                        return 0

                    def request_hud_snapshot(self, *, topic='all', timeout=0.8):
                        return HudTelemetrySnapshot(speed_text='0', validated=True)

                prov = _FakeUIProvider()
                w.provider = prov
                w._horizon_beacon_enabled = False
                w.spatial_beacon = _DummyBeacon(initially_enabled=False)
                w.horizon_beacon = _DummyBeacon(initially_enabled=False)
                w.combat_audio = _DummyBeacon(initially_enabled=False)
                w.docking_beacon = _DummyBeacon(initially_enabled=False)
                w.proximity_beacon = _DummyBeacon(initially_enabled=True)
                w.collider_soundscape = _DummyBeacon(initially_enabled=True)
                w.compass_align = SimpleNamespace(
                    set_bindings=lambda _b: None,
                    set_enabled=lambda v: setattr(w, '_align_enabled_test', bool(v)),
                    set_escape_vector_mode=lambda _v: None,
                    update_context=lambda **_kw: None,
                    update_compass=lambda _s: None,
                    status=lambda: {'enabled': getattr(w, '_align_enabled_test', False)},
                )
                w.post_jump_avoidance = SimpleNamespace(
                    active=False,
                    update_context=lambda **_kw: None,
                    status=lambda: {'active': False},
                    reset=lambda: None,
                    set_ship_name=lambda _s: None,
                )

                with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=4242), \
                        patch('elite_access.runtime.assists.foreground_pid', return_value=4242):
                    # 1) Main Menu: Fileheader + MainMenuApp, no Status
                    feed('journal', {'event': 'Fileheader', 'part': 1, 'language': 'English/UK'})
                    w.poll(_owner_verified=True)

                    self.assertFalse(w._is_in_game_cockpit())
                    self.assertTrue(w._has_explicit_out_of_game_evidence())
                    self.assertTrue(w.dashboard_gate.status()['in_game_blocked'])
                    # Main Menu UI focus still delivers normally!
                    menu_texts = [m.text for m in delivered]
                    self.assertTrue(any('Continue' in txt for txt in menu_texts), menu_texts)

                    # '/' and Left Alt + V/R/L/C are rejected by gate AND direct/queued handlers
                    delivered.clear()
                    self.assertFalse(w.dashboard_gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
                    self.assertFalse(w.dashboard.is_open)
                    for ch in ('V', 'R', 'L', 'C'):
                        self.assertFalse(w.dashboard_gate.handle_key(ord(ch), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    w.dashboard_gate.commands.put('toggle')
                    w.dashboard_gate.commands.put('hud:compass_beacon')
                    w._poll_dashboard()
                    w._handle_hud_hotkey('summary')
                    w._handle_hud_hotkey('route_status')
                    w._handle_hud_hotkey('docking_status')
                    w._handle_compass_beacon_toggle()
                    w._handle_attitude_beacon_toggle()
                    w._handle_compass_angle_hotkey()
                    self.assertEqual(delivered, [])
                    self.assertFalse(w.spatial_beacon.enabled)
                    self.assertFalse(w._manual_beacon_enabled)
                    self.assertFalse(w._horizon_beacon_enabled)

                    # Ctrl+Alt+F12 still passes through cleanly
                    self.assertFalse(w.dashboard_gate.handle_key(0x7B, True, live_modifiers=(True, True, False), alt_sides=(True, False)))

                    # 2) LoadGame (still awaiting Location/Status) -> stays blocked
                    feed('journal', {'event': 'LoadGame', 'Ship': 'SideWinder'})
                    w.poll(_owner_verified=True)
                    self.assertFalse(w._is_in_game_cockpit())
                    self.assertTrue(w.dashboard_gate.status()['in_game_blocked'])
                    delivered.clear()
                    w._handle_hud_hotkey('speed')
                    self.assertEqual(delivered, [])

                    # 3) Location + live Status (InMainShip, GuiFocus=0) + MainMenu cleared -> active!
                    with prov._lock:
                        prov._current_snapshot = None
                    feed('journal', {'event': 'Location', 'StarSystem': 'Dromi', 'Docked': False})
                    w.poll(_owner_verified=True)
                    feed('status', {'event': 'Status', 'Flags': (1 << 24), 'GuiFocus': 0})
                    w.poll(_owner_verified=True)

                    self.assertTrue(w._is_in_game_cockpit())
                    self.assertFalse(w._has_explicit_out_of_game_evidence())
                    self.assertFalse(w.dashboard_gate.status()['in_game_blocked'])
                    self.assertTrue(prov.hud_monitoring)
                    self.assertTrue(prov.radar_monitoring)

                    delivered.clear()
                    self.assertTrue(w.dashboard_gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
                    self.assertTrue(w.dashboard_gate.handle_key(VK_OEM_2, False, live_modifiers=(False, False, False)))
                    w._poll_dashboard()
                    self.assertTrue(w.dashboard.is_open)
                    self.assertTrue(delivered, 'Dashboard open should speak inside cockpit')
                    # Close dashboard
                    self.assertTrue(w.dashboard_gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
                    self.assertTrue(w.dashboard_gate.handle_key(VK_OEM_2, False, live_modifiers=(False, False, False)))
                    w._poll_dashboard()
                    self.assertFalse(w.dashboard.is_open)

                    # Left Alt + V & C work inside cockpit
                    delivered.clear()
                    self.assertTrue(w.dashboard_gate.handle_key(ord('V'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    self.assertTrue(w.dashboard_gate.handle_key(ord('V'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    self.assertTrue(w.dashboard_gate.handle_key(ord('C'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    self.assertTrue(w.dashboard_gate.handle_key(ord('C'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    w._poll_dashboard()
                    self.assertTrue(w.spatial_beacon.enabled)
                    self.assertTrue(w._manual_beacon_enabled)
                    self.assertTrue(prov._compass_streaming)
                    self.assertGreaterEqual(len(delivered), 2)

                    # Enable horizon beacon too so we verify temporary suspension vs Shutdown teardown
                    w._horizon_beacon_enabled = True
                    w.horizon_beacon.set_enabled(True)
                    w.combat_audio.set_enabled(True)
                    w.docking_beacon.set_enabled(True)

                    # 4) Esc Pause Menu (BasicMenuApp) temporarily suspends audio WITHOUT wiping toggle flags
                    with prov._lock:
                        prov._current_snapshot = _make_ui_snapshot(
                            root_class='BasicMenuApp',
                            screen_kind='menu',
                            screen_label='Pause Menu',
                            texts=('Resume',),
                        )
                    w.readers = []
                    w.poll(_owner_verified=True)
                    self.assertFalse(w._is_in_game_cockpit())
                    self.assertTrue(w.dashboard_gate.status()['in_game_blocked'])
                    self.assertFalse(prov.hud_monitoring)
                    self.assertFalse(prov.radar_monitoring)
                    self.assertFalse(w.spatial_beacon.foreground)
                    self.assertFalse(w.horizon_beacon.foreground)
                    self.assertTrue(w.proximity_beacon.suppressed)
                    # Toggle flags stay preserved across Esc Pause Menu!
                    self.assertTrue(w._manual_beacon_enabled)
                    self.assertTrue(w.spatial_beacon.enabled)
                    self.assertTrue(w._horizon_beacon_enabled)
                    self.assertTrue(w.horizon_beacon.enabled)
                    self.assertIsNone(w._evaluate_enhanced_beacon(enqueue_speech=False))

                    # Exiting Esc Pause Menu restores active beacons immediately
                    with prov._lock:
                        prov._current_snapshot = None
                    w.poll(_owner_verified=True)
                    self.assertTrue(w._is_in_game_cockpit())
                    self.assertFalse(w.dashboard_gate.status()['in_game_blocked'])
                    self.assertTrue(w.spatial_beacon.foreground)
                    self.assertTrue(w.horizon_beacon.foreground)
                    self.assertTrue(w._manual_beacon_enabled)
                    self.assertTrue(w.spatial_beacon.enabled)

                    # 5) Shutdown event in same tick as queued commands & sample queues:
                    #    drains all 7 sample queues, tears down all beacons, and ignores queued commands!
                    delivered.clear()
                    w.spatial_beacon.set_enabled(False)
                    w._manual_beacon_enabled = False
                    prov.set_compass_streaming(False)
                    w._flight_hud_samples.put(HudTelemetrySnapshot(speed_text='200', validated=True))
                    w._ship_computer_samples.put(SimpleNamespace(
                        log_last_index=0, new_log_entries=(), middle_notification=None,
                        right_notification=None, alarm_text='IMPACT', flight_alarm_text='IMPACT',
                        generic_message=None, danger_visible=True, alarm_active=True,
                        flight_alarm_active=True, missile_alarm_state=0, proximity_alarm_state=2,
                        navigation_alarm_state=0, life_support_visible=False, life_support_time=None,
                        life_support_label=None, objectives=(), headlocked_text=None,
                        tutorial_checklist=(), tutorial_control_info=None,
                    ))
                    w._orbital_samples.put(SimpleNamespace(active=True, pitch_deg=-35.0, roll_deg=20.0, heading_deg=180.0))
                    w._docking_samples.put(SimpleNamespace(active=True, docked_native=False, is_aligned=True))
                    w._combat_survival_samples.put((None, None))
                    w._collision_samples.put(SimpleNamespace(impact_state=2, proximity_state=2, impact_distance_m=10.0, escape_direction_code='up', escape_local_ruf=(0.0, 1.0, 0.0)))
                    w._radar_samples.put(SimpleNamespace(visible=True, blips=()))
                    w._latest_radar_snap = SimpleNamespace(visible=True)
                    w._latest_collision_snap = SimpleNamespace(impact_state=2)
                    w.dashboard_gate.commands.put('toggle')
                    w.dashboard_gate.commands.put('hud:compass_beacon')

                    # Re-arm horizon/combat/docking/proximity/soundscape to verify full Shutdown teardown
                    w._horizon_beacon_enabled = True
                    w.horizon_beacon.set_enabled(True)
                    w.combat_audio.set_enabled(True)
                    w.docking_beacon.set_enabled(True)
                    w.proximity_beacon.set_enabled(True)
                    w.collider_soundscape.set_enabled(True)

                    feed('journal', {'event': 'Shutdown'})
                    w.poll(_owner_verified=True)

                    self.assertTrue(engine._official_stream_ended)
                    self.assertFalse(w._is_in_game_cockpit())
                    self.assertTrue(w.dashboard_gate.status()['in_game_blocked'])
                    self.assertFalse(w.dashboard.is_open)
                    self.assertFalse(w._manual_beacon_enabled)
                    self.assertFalse(w._horizon_beacon_enabled)
                    self.assertFalse(w.spatial_beacon.enabled)
                    self.assertFalse(w.horizon_beacon.enabled)
                    self.assertFalse(w.combat_audio.enabled)
                    self.assertFalse(w.docking_beacon.enabled)
                    self.assertFalse(w.proximity_beacon.enabled)
                    self.assertFalse(w.collider_soundscape.enabled)
                    self.assertFalse(prov._compass_streaming)
                    self.assertIsNone(w._latest_radar_snap)
                    self.assertIsNone(w._latest_collision_snap)
                    self.assertTrue(w._flight_hud_samples.empty())
                    self.assertTrue(w._ship_computer_samples.empty())
                    self.assertTrue(w._orbital_samples.empty())
                    self.assertTrue(w._docking_samples.empty())
                    self.assertTrue(w._combat_survival_samples.empty())
                    self.assertTrue(w._collision_samples.empty())
                    self.assertTrue(w._radar_samples.empty())
                    self.assertEqual(delivered, [])
                    self.assertFalse(w.dashboard_gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
                    self.assertFalse(w.dashboard_gate.handle_key(ord('C'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))

    def test_transient_status_invalidation_preserved_and_frontend_probe_fail_closed_against_mocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            w, engine, _now_dt, _delivered, _recorded, feed = self._build_worker(Path(tmp))

            # Mock / MagicMock UIProvider must never trigger _provider_frontend_blocked()
            w.provider = Mock(spec=UIProvider)
            self.assertFalse(w._provider_frontend_blocked())
            w.provider = MagicMock(spec=UIProvider)
            self.assertFalse(w._provider_frontend_blocked())

            # Stale _prev_announced with _current_snapshot=None must not false-block
            real_prov = UIProvider(Path(tmp), host_check=lambda: None)
            with real_prov._lock:
                real_prov._prev_announced = _make_ui_snapshot(
                    root_class='BasicMenuApp', screen_kind='menu', screen_label='Pause Menu', texts=('Resume',),
                )
                real_prov._current_snapshot = None
            w.provider = real_prov
            self.assertFalse(w._provider_frontend_blocked())

            # Unseen Status -> False
            self.assertFalse(w._is_in_game_cockpit())

            # Status with Flags=0 (no vehicle bit) -> False and explicit out-of-game evidence
            feed('status', {'event': 'Status', 'Flags': 0, 'GuiFocus': 0})
            w.poll(_owner_verified=True)
            self.assertFalse(w._is_in_game_cockpit())
            self.assertTrue(w._has_explicit_out_of_game_evidence())

            # Live Status with InMainShip -> True
            feed('status', {'event': 'Status', 'Flags': (1 << 24), 'GuiFocus': 0})
            w.poll(_owner_verified=True)
            self.assertTrue(w._is_in_game_cockpit())

            # Brief 50ms status_changed_during_read invalidation -> stays True via last_known_status_snapshot
            engine.invalidate_official_source('status', 'status_changed_during_read')
            self.assertTrue(w._is_in_game_cockpit())
            self.assertFalse(w._has_explicit_out_of_game_evidence())

            # Died -> False even while last_known_status_snapshot still exists
            feed('journal', {'event': 'Died'})
            w.poll(_owner_verified=True)
            self.assertFalse(w._is_in_game_cockpit())
            self.assertTrue(w._has_explicit_out_of_game_evidence())

    def test_odyssey_on_foot_alt_slash_dashboard_and_docked_avatar_editor_text_input_ko_en(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang), tempfile.TemporaryDirectory() as tmp:
                w, engine, _now_dt, delivered, _recorded, feed = self._build_worker(Path(tmp))
                prov = UIProvider(Path(tmp), host_check=lambda: None)
                ti_active = {'val': False}
                prov.in_text_input = lambda: ti_active['val']
                w.provider = prov
                w.bindings = {
                    'confirmed': True,
                    'actions_by_context': {
                        'general': {},
                        'ship': {},
                        'srv': {},
                        'on_foot': {
                            'HumanoidWalkButton': [{'key': 'Key_Slash', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
                        },
                    },
                }

                with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=4242):
                    # 1) Pre-LoadGame AvatarEditorApp (no active ship session) -> still treated as frontend blocked
                    with prov._lock:
                        prov._current_snapshot = _make_ui_snapshot(
                            root_class='AvatarEditorApp',
                            screen_kind='avatar_editor',
                            screen_label='Holo-Me',
                            texts=('Commander Name',),
                        )
                    self.assertTrue(w._provider_frontend_blocked())
                    self.assertFalse(w._is_in_game_cockpit())

                    # 2) Docked in ship -> Holo-Me (AvatarEditorApp) with text input active:
                    #    _provider_frontend_blocked() is False, last_reject_reason == 'text_input_blocked'
                    feed('journal', {'event': 'Location', 'StarSystem': 'Dromi', 'Docked': True})
                    w.poll(_owner_verified=True)
                    feed('status', {'event': 'Status', 'Flags': (1 << 24) | (1 << 0), 'GuiFocus': 5})
                    w.poll(_owner_verified=True)
                    ti_active['val'] = True
                    w._sync_dashboard_context()
                    self.assertFalse(w._provider_frontend_blocked())
                    self.assertTrue(w._is_in_game_cockpit())
                    self.assertFalse(w.dashboard_gate.status()['in_game_blocked'])
                    self.assertTrue(w.dashboard_gate.status()['text_input_blocked'])
                    self.assertFalse(w.dashboard_gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
                    self.assertEqual(w.dashboard_gate.status()['last_reject_reason'], 'text_input_blocked')

                    # 3) Odyssey on_foot (Flags2 & 1): in_game_blocked is False, require_alt=True,
                    #    bare '/' passes through and Left Alt + '/' opens dashboard cleanly!
                    with prov._lock:
                        prov._current_snapshot = None
                    ti_active['val'] = False
                    feed('status', {'event': 'Status', 'Flags': 0, 'Flags2': 1, 'GuiFocus': 0})
                    w.poll(_owner_verified=True)
                    self.assertTrue(w._is_in_game_cockpit())
                    self.assertFalse(w._has_explicit_out_of_game_evidence())
                    gstat = w.dashboard_gate.status()
                    self.assertFalse(gstat['in_game_blocked'])
                    self.assertTrue(gstat['require_alt'])
                    self.assertFalse(w._hud_monitor_active)
                    self.assertFalse(w._radar_monitor_active)

                    # Bare '/' passes through without opening dashboard
                    self.assertFalse(w.dashboard_gate.handle_key(VK_OEM_2, True, live_modifiers=(False, False, False)))
                    self.assertFalse(w.dashboard_gate.is_open)

                    # Left Alt + '/' opens dashboard in on_foot gameplay
                    delivered.clear()
                    self.assertFalse(w.dashboard_gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    self.assertTrue(w.dashboard_gate.handle_key(VK_OEM_2, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    self.assertTrue(w.dashboard_gate.handle_key(VK_OEM_2, False, live_modifiers=(True, False, False), alt_sides=(True, False)))
                    self.assertFalse(w.dashboard_gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
                    self.assertTrue(w.dashboard_gate.is_open)
                    w._poll_dashboard()
                    self.assertTrue(w.dashboard.is_open)
                    self.assertTrue(delivered)

    def test_pause_menu_whisper_and_post_shutdown_assist_queues_respect_in_game_gate_ko_en(self) -> None:
        from native.hubs.scaleform.models import CompassSnapshot
        import time as _time

        active_cmp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.5, 0.866, 0.0),
            azimuth_deg=30.0, elevation_deg=0.0, off_axis_deg=30.0,
            aligned=False, validated=True, source='compass',
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang), tempfile.TemporaryDirectory() as tmp:
                w, _engine, _now_dt, delivered, _recorded, feed = self._build_worker(Path(tmp))
                prov = UIProvider(Path(tmp), host_check=lambda: None)
                prov.latest_compass_snapshot = lambda max_age_s=1.0: active_cmp
                w.provider = prov
                w.spatial_beacon = SimpleNamespace(
                    enabled=True,
                    set_enabled=lambda v: setattr(w.spatial_beacon, 'enabled', bool(v)),
                    update_context=lambda **_kw: None,
                    update_compass=lambda *_a, **_kw: None,
                    status=lambda: {'enabled': w.spatial_beacon.enabled, 'backend_error': None},
                )
                w._latest_enhanced_solution = None
                w._last_whisper_mono = 0.0
                w._last_whispered_input_ns = 0
                now_ns = _time.perf_counter_ns()
                w._human_input_probe = lambda: (False, now_ns - 1_000_000_000)

                with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=4242):
                    # 1. Pause Menu (in_game_cockpit=False): compass whisper fallback stays silent.
                    with prov._lock:
                        prov._current_snapshot = _make_ui_snapshot(
                            root_class='PauseMenuApp', screen_kind='pause_menu',
                            screen_label='Pause Menu', texts=('Resume',),
                        )
                    w._poll_compass_angle_whisper()
                    self.assertEqual(delivered, [])

                    # 2. On-foot gameplay (Flags2 & 1): compass whisper fallback stays silent.
                    with prov._lock:
                        prov._current_snapshot = None
                    feed('journal', {'event': 'Location', 'StarSystem': 'Dromi', 'Docked': False})
                    w.poll(_owner_verified=True)
                    feed('status', {'event': 'Status', 'Flags': 0, 'Flags2': 1, 'GuiFocus': 0})
                    w.poll(_owner_verified=True)
                    delivered.clear()
                    w._poll_compass_angle_whisper()
                    self.assertEqual(delivered, [])

                    # 3. In ship but background window (unfocused): compass whisper stays silent.
                    feed('status', {'event': 'Status', 'Flags': (1 << 24), 'GuiFocus': 0})
                    w.poll(_owner_verified=True)
                    delivered.clear()
                    with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=9999):
                        w._poll_compass_angle_whisper()
                    self.assertEqual(delivered, [])

                    # 4. Post-Shutdown: assist queues drained & blocked; _activate_seamless_beacon fails closed.
                    w.spatial_beacon.enabled = False
                    w._post_jump_complete_queue.put('seamless_ready')
                    w._post_jump_abort_queue.put(('timeout', {}))
                    w._escape_aligned_queue.put(True)
                    feed('journal', {'event': 'Shutdown'})
                    w.poll(_owner_verified=True)
                    self.assertTrue(w._post_jump_complete_queue.empty())
                    self.assertTrue(w._post_jump_abort_queue.empty())
                    self.assertTrue(w._escape_aligned_queue.empty())

                    # Even if a worker thread enqueues right after Shutdown, poll methods drop silently.
                    delivered.clear()
                    w._post_jump_complete_queue.put('seamless_ready')
                    w._post_jump_abort_queue.put(('timeout', {}))
                    w._escape_aligned_queue.put(False)
                    w._poll_escape_aligned()
                    w._poll_post_jump_complete()
                    self.assertFalse(w._activate_seamless_beacon())
                    self.assertFalse(w.spatial_beacon.enabled)
                    self.assertEqual(delivered, [])
                    self.assertTrue(w._post_jump_complete_queue.empty())
                    self.assertTrue(w._post_jump_abort_queue.empty())
                    self.assertTrue(w._escape_aligned_queue.empty())


if __name__ == '__main__':
    unittest.main()
