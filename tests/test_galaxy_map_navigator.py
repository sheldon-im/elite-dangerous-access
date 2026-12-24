"""Offline regression tests for Galaxy Map 3D keyboard navigator, hotkeys, and anchor state."""
from __future__ import annotations

import math
import queue
import threading
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from elite_access import galaxy_map_navigator as gmn, i18n
from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard import dashboard_help_text
from elite_access.dashboard_input import (
    DashboardKeyGate,
    GALAXY_MAP_HOTKEY_MAP,
    GALAXY_MAP_PLAIN_HOTKEY_MAP,
)
from elite_access.galaxy_map_navigator import (
    GalaxyMapNavigator,
    format_relative_direction,
    star_matches_filter,
)
from elite_access.launcher_controller import shortcut_help_text
from elite_access.protocol import Observation
from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin
from native.data_flow.models import (
    GalaxyMapCameraView,
    GalaxyMapSnapshot,
    GalaxyMapStarView,
)


def _cam(
    *,
    pivot: tuple[float, float, float] = (-0.637, -16.0, 15.777),
    yaw_deg: float = 30.0,
    pitch_deg: float = 45.0,
    zoom: float = 110.65,
) -> GalaxyMapCameraView:
    yr = math.radians(yaw_deg)
    return GalaxyMapCameraView(
        pitch_deg=pitch_deg,
        yaw_deg=yaw_deg,
        zoom=zoom,
        pivot_pos=pivot,
        eye_pos=(pivot[0] - 20.0, pivot[1] + 20.0, pivot[2] - 20.0),
        right_vec=(math.cos(yr), 0.0, -math.sin(yr)),
        up_vec=(0.0, 1.0, 0.0),
        forward_vec=(math.sin(yr), -0.5, math.cos(yr)),
        forward_xz=(math.sin(yr), 0.0, math.cos(yr)),
    )


def _sample_snapshot(cam: GalaxyMapCameraView | None = None, *, empty: bool = False) -> GalaxyMapSnapshot:
    c = cam or _cam()
    if empty:
        return GalaxyMapSnapshot(captured_mono=1.0, build_id='test', camera=c, stars=(), active_render_count=0)
    stars = (
        GalaxyMapStarView(
            system_address=1,
            star_system='Carener',
            star_class='K',
            star_pos=(-5.0, -14.8, 12.0),
            name_source='catalog',
        ),
        GalaxyMapStarView(
            system_address=2,
            star_system='Core Sys Sector BA-A c0-29',
            star_class='G',
            star_pos=(3.0, -11.2, 23.0),
            name_source='region',
        ),
        GalaxyMapStarView(
            system_address=3,
            star_system="Jackson's Lighthouse",
            star_class='N',
            star_pos=(-40.0, 10.0, 60.0),
            name_source='catalog',
        ),
    )
    return GalaxyMapSnapshot(
        captured_mono=1.0,
        build_id='test',
        camera=c,
        stars=stars,
        active_render_count=len(stars),
    )


class GalaxyMapNavigatorTests(unittest.TestCase):
    def test_anchor_directions_camera_vs_galactic_bilingual(self) -> None:
        cam = _cam(yaw_deg=30.0)
        origin = (-15.375, -15.84375, -9.75)  # WISE J004945
        # Move strictly along camera forward_xz = (sin(30), 0, cos(30)) by +20 ly + 4 ly up
        yr = math.radians(30.0)
        target = (origin[0] + 20.0 * math.sin(yr), origin[1] + 4.0, origin[2] + 20.0 * math.cos(yr))

        for lang, expect_cam, expect_gal in (
            ('ko', ('앞', '위'), ('은하 중심', '은하 동', '은하면 위')),
            ('en', ('front', 'up'), ('coreward', 'galactic east', 'galactic north')),
        ):
            with i18n.use_language(lang):
                dist, cam_dir = format_relative_direction(origin, target, cam, mode='camera')
                self.assertAlmostEqual(dist, math.hypot(20.0, 4.0), places=2)
                for tok in expect_cam:
                    self.assertIn(tok, cam_dir)
                _, gal_dir = format_relative_direction(origin, target, cam, mode='galactic')
                for tok in expect_gal:
                    self.assertIn(tok, gal_dir)

    def test_settling_prevents_mid_motion_reshuffle_and_handles_void(self) -> None:
        now = [10.0]
        copied: list[str] = []
        nav = GalaxyMapNavigator(
            settle_seconds=0.45,
            clock=lambda: now[0],
            clipboard_writer=lambda text: copied.append(text) or True,
        )
        with i18n.use_language('en'):
            nav.set_anchor(star_pos=(-15.375, -15.84375, -9.75), star_system='WISE J004945')
            nav.set_map_active(True)

            # Initial arrival settles immediately once
            init_msg = nav.consume_snapshot(_sample_snapshot(_cam(pivot=(-0.637, -16.0, 15.777))))
            self.assertIsNotNone(init_msg)
            self.assertIn('Galaxy Map navigator ready', init_msg)
            self.assertIn('1/3 Carener', init_msg)

            # Camera moving: consume_snapshot returns None and does NOT reshuffle list!
            now[0] = 10.2
            self.assertIsNone(nav.consume_snapshot(_sample_snapshot(_cam(pivot=(10.0, -16.0, 30.0)), empty=True)))
            self.assertEqual(nav.status()['item_count'], 3)
            self.assertTrue(nav.status()['camera_moving'])

            # Still below settle_seconds -> holds old settled list
            now[0] = 10.5
            self.assertIsNone(nav.consume_snapshot(_sample_snapshot(_cam(pivot=(10.0, -16.0, 30.0)), empty=True)))

            # Past settle_seconds -> settles onto void message cleanly
            now[0] = 10.7
            void_msg = nav.consume_snapshot(_sample_snapshot(_cam(pivot=(10.0, -16.0, 30.0)), empty=True))
            self.assertIsNotNone(void_msg)
            self.assertIn('No stars visible', void_msg)

            # Manual refresh overrides settle delay immediately
            now[0] = 10.75
            ref_msg = nav.refresh_snapshot(_sample_snapshot(_cam(pivot=(-0.637, -16.0, 15.777))))
            self.assertIn('Carener', ref_msg)

    def test_step_filter_sort_direction_detail_and_clipboard_both_langs(self) -> None:
        copied: list[str] = []
        nav = GalaxyMapNavigator(clipboard_writer=lambda t: copied.append(t) or True)
        snap = _sample_snapshot(_cam(pivot=(-5.0, -14.8, 12.0)))
        for lang in ('ko', 'en'):
            copied.clear()
            with i18n.use_language(lang):
                nav.set_anchor(star_pos=(-15.375, -15.84375, -9.75), star_system='WISE J004945')
                nav.set_map_active(True)
                nav.refresh_snapshot(snap)

                # Step boundaries and items
                self.assertIn('1/3', nav.step(-1))  # clamps at first
                msg2 = nav.step(1)
                self.assertIn('2/3 Core Sys Sector BA-A c0-29', msg2)
                msg3 = nav.step(1)
                self.assertIn("3/3 Jackson's Lighthouse", msg3)
                self.assertIn('3/3', nav.step(1))  # clamps at last

                # Detail & clipboard copy
                det = nav.detail()
                self.assertIn("Jackson's Lighthouse", det)
                ok, cmsg = nav.copy_current()
                self.assertTrue(ok)
                self.assertEqual(copied[-1], "Jackson's Lighthouse")
                self.assertIn("Jackson's Lighthouse", cmsg)

                # Filter cycle: all -> scoopable (2) -> special (1) -> all (3)
                self.assertTrue(star_matches_filter(snap.stars[0], 'scoopable'))
                self.assertFalse(star_matches_filter(snap.stars[2], 'scoopable'))
                self.assertTrue(star_matches_filter(snap.stars[2], 'special'))
                f1 = nav.cycle_filter()
                self.assertIn('2', f1)
                f2 = nav.cycle_filter()
                self.assertIn("Jackson's Lighthouse", f2)
                f3 = nav.cycle_filter()
                self.assertIn('3', f3)

                # Sort & direction mode toggles
                s_msg = nav.toggle_sort()
                self.assertTrue(s_msg)
                d_msg = nav.toggle_direction_mode()
                self.assertTrue(d_msg)


class GalaxyMapHotkeysAndStateTests(unittest.TestCase):
    def test_dashboard_key_gate_routes_left_alt_map_hotkeys_only_outside_text_input(self) -> None:
        gate = DashboardKeyGate()
        # Simulate Galaxy Map active outside text search input
        gate.configure(text_input_blocked=True, in_game_blocked=False, galaxy_map_active=True)

        # '/' dashboard and cockpit flight hotkeys (Alt+H, Alt+B) stay blocked on the map
        self.assertFalse(gate.handle_key(0xBF, True))
        self.assertFalse(gate.handle_key(ord('B'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('H'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))

        # Step hotkeys J/K trigger without Alt cleanly, and do not trigger with Left/Right Alt
        for ch, expected_topic in GALAXY_MAP_PLAIN_HOTKEY_MAP.items():
            vk = ord(ch.upper())
            self.assertFalse(gate.handle_key(vk, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertTrue(gate.handle_key(vk, True, live_modifiers=(False, False, False), alt_sides=(False, False)))
            self.assertEqual(gate.commands.get_nowait(), f'hud:{expected_topic}')
            gate.handle_key(vk, False, live_modifiers=(False, False, False), alt_sides=(False, False))

        # Action hotkeys trigger only with Left Alt (never Right Alt)
        for ch, expected_topic in GALAXY_MAP_HOTKEY_MAP.items():
            vk = ord(ch.upper())
            # Right Alt (Hangul/English toggle) never triggers map hotkey
            self.assertFalse(gate.handle_key(vk, True, live_modifiers=(True, False, False), alt_sides=(False, True)))
            self.assertTrue(gate.handle_key(vk, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
            self.assertEqual(gate.commands.get_nowait(), f'hud:{expected_topic}')
            gate.handle_key(vk, False, live_modifiers=(True, False, False), alt_sides=(True, False))

        # When searchField text input opens -> galaxy_map_active=False -> passes all keys to game!
        gate.configure(text_input_blocked=True, in_game_blocked=False, galaxy_map_active=False)
        self.assertFalse(gate.handle_key(ord('K'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertFalse(gate.handle_key(ord('I'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))

    def test_held_j_and_k_repeat_without_alt_while_actions_stay_single_shot(self) -> None:
        clock = [10.0]
        gate = DashboardKeyGate(_clock=lambda: clock[0], map_repeat_interval_s=0.16)
        gate.configure(text_input_blocked=True, in_game_blocked=False, galaxy_map_active=True)

        # Holding K repeats at paced intervals (not 30 Hz flooding) and releases cleanly.
        self.assertTrue(gate.handle_key(ord('K'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        clock[0] = 10.05
        self.assertTrue(gate.handle_key(ord('K'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        clock[0] = 10.20
        self.assertTrue(gate.handle_key(ord('K'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        clock[0] = 10.40
        self.assertTrue(gate.handle_key(ord('K'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(gate.handle_key(ord('K'), False, live_modifiers=(False, False, False), alt_sides=(False, False)))

        cmds = []
        while not gate.commands.empty():
            cmds.append(gate.commands.get_nowait())
        self.assertEqual(cmds, ['hud:map_next', 'hud:map_next', 'hud:map_next'])

        # Holding J repeats backwards too.
        clock[0] = 11.0
        self.assertTrue(gate.handle_key(ord('J'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        clock[0] = 11.25
        self.assertTrue(gate.handle_key(ord('J'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(gate.handle_key(ord('J'), False, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_prev')
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_prev')
        self.assertTrue(gate.commands.empty())

        # Copy / Filter remain single-shot even when held past repeat interval.
        clock[0] = 12.0
        self.assertTrue(gate.handle_key(ord('C'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        clock[0] = 12.5
        self.assertTrue(gate.handle_key(ord('C'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('C'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertEqual(gate.commands.get_nowait(), 'hud:map_copy')
        self.assertTrue(gate.commands.empty())

    def test_state_catalog_tracks_location_star_pos(self) -> None:
        ts = datetime(2026, 12, 16, 9, 0, 0, tzinfo=timezone.utc)
        now_cur = [ts]
        engine = AccessibilityEngine(now=lambda: now_cur[0])
        engine.consume(Observation(
            build_id='build',
            session_id='run',
            seq=1,
            observed_at=now_cur[0].isoformat(),
            source='journal',
            kind='Location',
            payload={
                'timestamp': now_cur[0].isoformat(),
                'event': 'Location',
                'StarSystem': 'WISE J004945',
                'StarPos': [-15.375, -15.84375, -9.75],
                'Docked': False,
            },
        ))
        self.assertEqual(engine.read_state('location.star_pos').value, (-15.375, -15.84375, -9.75))

        # Hyperspace StartJump clears location.star_pos
        now_cur[0] = ts + timedelta(seconds=5)
        engine.consume(Observation(
            build_id='build',
            session_id='run',
            seq=2,
            observed_at=now_cur[0].isoformat(),
            source='journal',
            kind='StartJump',
            payload={'timestamp': now_cur[0].isoformat(), 'event': 'StartJump', 'JumpType': 'Hyperspace', 'StarSystem': 'Carener'},
        ))
        self.assertEqual(engine.read_state('location.star_pos').status, 'unknown')

        # FSDJump sets new anchor StarPos
        now_cur[0] = ts + timedelta(seconds=20)
        engine.consume(Observation(
            build_id='build',
            session_id='run',
            seq=3,
            observed_at=now_cur[0].isoformat(),
            source='journal',
            kind='FSDJump',
            payload={'timestamp': now_cur[0].isoformat(), 'event': 'FSDJump', 'StarSystem': 'Carener', 'StarPos': [-5.0, -14.8, 12.0]},
        ))
        self.assertEqual(engine.read_state('location.star_pos').value, (-5.0, -14.8, 12.0))

    def test_launcher_and_dashboard_help_include_galaxy_map_hotkeys_both_langs(self) -> None:
        for lang in ('ko', 'en'):
            with mock.patch.dict(os.environ, {'ELITE_ACCESS_LANG': lang}, clear=False):
                help_txt = shortcut_help_text(lang=lang)
                self.assertIn('J / K', help_txt)
                self.assertIn('Left Alt + Left/Right' if lang == 'en' else '왼쪽 Alt + 좌/우', help_txt)
                self.assertIn('Ctrl+V', help_txt)
                with i18n.use_language(lang):
                    dash_txt = dashboard_help_text()
                    self.assertIn('J/K', dash_txt)

    def test_poll_galaxy_map_monitor_settles_without_radar_decision_error(self) -> None:
        class _DummyEngine:
            def make_message(self, text: str, priority: int, key: str, scope: str = 'status') -> dict[str, object]:
                return {'text': text, 'priority': priority, 'key': key, 'scope': scope}

        class _DummyWorker(GalaxyMapRuntimeMixin):
            def __init__(self, now_fn) -> None:
                self.stop = threading.Event()
                self._galaxy_map_samples = queue.SimpleQueue()
                self.galaxy_map_navigator = GalaxyMapNavigator(settle_seconds=0.45, clock=now_fn)
                self.dashboard_gate = None
                self.engine = _DummyEngine()
                self.state: dict[str, object] = {}
                self.recorded: list[tuple[str, str, dict[str, object]]] = []
                self.delivered: list[dict[str, object]] = []

            def _is_game_foreground(self) -> bool:
                return True

            def _read_valid_state(self, key: str):
                if key == 'navigation.gui_focus':
                    return 6
                if key == 'location.star_pos':
                    return (-15.375, -15.84375, -9.75)
                if key == 'location.system':
                    return 'WISE J004945'
                return None

            def record(self, source: str, kind: str, payload: dict[str, object]) -> None:
                self.recorded.append((source, kind, payload))

            def deliver(self, msgs) -> None:
                self.delivered.extend(msgs)

        clock = [100.0]
        snap = _sample_snapshot(_cam(pivot=(-5.0, -14.8, 12.0)))
        with i18n.use_language('ko'):
            worker = _DummyWorker(lambda: clock[0])
            worker.galaxy_map_navigator.set_map_active(True)
            worker._on_galaxy_map_sample(snap)
            worker._poll_galaxy_map_monitor()
            self.assertEqual(len(worker.delivered), 1)
            self.assertIn('Carener', str(worker.delivered[0]['text']))
            self.assertTrue(any(kind == 'galaxy_map_settled' for _, kind, _ in worker.recorded))
            self.assertEqual(worker.state['galaxy_map']['current_system'], 'Carener')

    def test_zoomed_out_overview_reports_camera_sector_anchor_distance_and_zoom_in_hint_both_langs(self) -> None:
        stars = (
            GalaxyMapStarView(
                system_address=101,
                star_system='Sharur',
                star_class='K',
                star_pos=(-55.0, -20.0, -30.0),
                name_source='catalog',
            ),
            GalaxyMapStarView(
                system_address=102,
                star_system='Rohini',
                star_class='G',
                star_pos=(-6370.0, -31.8, 3000.0),
                name_source='custom_db',
            ),
        )
        cam = GalaxyMapCameraView(
            pitch_deg=45.0,
            yaw_deg=0.0,
            zoom=1400.0,
            pivot_pos=(-15.375, -16.0, 4000.0),
            eye_pos=(-15.375, 1000.0, 3000.0),
            right_vec=(1.0, 0.0, 0.0),
            up_vec=(0.0, 1.0, 0.0),
            forward_vec=(0.0, 0.0, 1.0),
            forward_xz=(0.0, 0.0, 1.0),
            camera_sector='Blu Euq',
        )
        snap = GalaxyMapSnapshot(
            captured_mono=2.0,
            build_id='test',
            camera=cam,
            stars=stars,
            active_render_count=27,
        )
        for lang, expect_toks in (
            ('ko', ('WISE J004945에서', 'Blu Euq', '원거리 줌 아웃', 'Z 키로 줌 인', 'Sharur')),
            ('en', ('from WISE J004945', 'Sector Blu Euq', 'Zoomed out too far', 'Hold Z to zoom in', 'Sharur')),
        ):
            with i18n.use_language(lang):
                nav = GalaxyMapNavigator()
                nav.set_anchor(star_pos=(-15.375, -15.84375, -9.75), star_system='WISE J004945')
                nav.set_map_active(True)
                msg = nav.consume_snapshot(snap)
                self.assertIsNotNone(msg)
                assert msg is not None
                for tok in expect_toks:
                    self.assertIn(tok, msg)
                self.assertTrue(nav.status()['zoomed_out_overview'])
                self.assertEqual(nav.status()['camera_sector'], 'Blu Euq')
                self.assertIn('Blu Euq', nav.detail())

    def test_journal_anchor_bootstrap_recovers_star_pos_for_midgame_attach(self) -> None:
        class _BootStub(GalaxyMapRuntimeMixin):
            def __init__(self) -> None:
                self._journal_bootstrapped_anchor = None
                self.eddn_contributor = None

            def _read_valid_state(self, key: str):
                if key == 'location.star_pos':
                    return None
                if key == 'location.system':
                    return 'WISE J004945'
                return None

        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / 'Journal.2026-12-16T190000.01.log'
            jpath.write_text(
                '{"event":"LoadGame","StarSystem":"Other"}\n'
                '{"event":"Location","StarSystem":"WISE J004945","StarPos":[-15.375,-15.84375,-9.75]}\n',
                encoding='utf-8',
            )
            stub = _BootStub()
            stub._bootstrap_galaxy_anchor_from_latest_journal(Path(tmp))
            nav = GalaxyMapNavigator()
            stub._sync_galaxy_map_anchor(nav)
            self.assertEqual(nav._anchor_name, 'WISE J004945')
            self.assertEqual(nav._anchor_pos, (-15.375, -15.84375, -9.75))

    def test_clipboard_dlls_bind_64bit_handle_signatures(self) -> None:
        if os.name != 'nt':
            self.skipTest('Windows-only clipboard signature test')
        u32, k32 = gmn._get_clipboard_dlls()
        self.assertIs(k32.GlobalAlloc.restype, wintypes.HGLOBAL)
        self.assertIs(k32.GlobalLock.restype, ctypes.c_void_p)
        self.assertIs(u32.SetClipboardData.restype, wintypes.HANDLE)

        fake_u32 = mock.MagicMock()
        fake_k32 = mock.MagicMock()
        high_hmem = 0x18000001234
        buf = ctypes.create_string_buffer(64)
        fake_k32.GlobalAlloc.return_value = high_hmem
        fake_k32.GlobalLock.return_value = ctypes.addressof(buf)
        fake_u32.OpenClipboard.return_value = 1
        fake_u32.SetClipboardData.return_value = high_hmem

        with mock.patch.object(gmn, '_get_clipboard_dlls', return_value=(fake_u32, fake_k32)):
            ok = gmn.copy_text_to_clipboard('Core Sys Sector BA-A c0-29')
        self.assertTrue(ok)
        fake_k32.GlobalUnlock.assert_called_once_with(high_hmem)
        fake_u32.SetClipboardData.assert_called_once_with(gmn._CF_UNICODETEXT, high_hmem)
        fake_u32.CloseClipboard.assert_called_once()

    def test_detail_lines_returns_concise_localized_lines_and_empty_before_load(self) -> None:
        nav = GalaxyMapNavigator()
        self.assertEqual(nav.detail_lines(), ())
        snap = GalaxyMapSnapshot(
            build_id='test',
            stars=(
                GalaxyMapStarView(
                    system_address=1,
                    star_system='Synuefe XR-H d11-102',
                    star_pos=(10.0, 0.0, 20.0),
                    star_class='K',
                    name_source='region',
                ),
            ),
            camera=GalaxyMapCameraView(pivot_pos=(8.0, 0.0, 20.0), zoom=50.0, camera_sector='Synuefe'),
            active_render_count=1,
        )
        nav.set_map_active(True)
        nav.set_anchor(star_pos=(0.0, 0.0, 0.0), star_system='Sol')
        nav.consume_snapshot(snap)
        for lang, head_tok, sec_tok in (('ko', 'K형 주유 가능', '카메라 구역: Synuefe'), ('en', 'Class K scoopable', 'Camera sector: Synuefe')):
            with self.subTest(lang=lang), i18n.use_language(lang):
                lines = nav.detail_lines()
                self.assertEqual(len(lines), 4)
                self.assertIn('Synuefe XR-H d11-102', lines[0])
                self.assertIn(head_tok, lines[0])
                self.assertIn('Sol', lines[1])
                self.assertIn(sec_tok, lines[3])
                self.assertEqual(nav.detail(), ', '.join(lines))

    def test_detail_lines_omits_current_system_line_when_anchor_pos_missing_ko_and_en(self) -> None:
        nav = GalaxyMapNavigator()
        snap = GalaxyMapSnapshot(
            build_id='test',
            camera=GalaxyMapCameraView(pivot_pos=(0.0, 0.0, 0.0), zoom=50.0, camera_sector='Synuefe'),
            stars=(
                GalaxyMapStarView(
                    system_address=123,
                    star_system='Synuefe XR-H d11-102',
                    star_pos=(10.0, 0.0, 20.0),
                    star_class='K',
                    name_source='region',
                ),
            ),
            active_render_count=1,
        )
        nav.set_map_active(True)
        nav.set_anchor(star_pos=None, star_system='Sol')
        nav.consume_snapshot(snap)
        for lang, bad_tokens, cam_tok in (
            ('ko', ('현재 성계에서', 'Sol에서'), '카메라에서'),
            ('en', ('from current system', 'from Sol'), 'from camera'),
        ):
            with self.subTest(lang=lang), i18n.use_language(lang):
                lines = nav.detail_lines()
                self.assertEqual(len(lines), 3)
                joined = '\n'.join(lines)
                for bad in bad_tokens:
                    self.assertNotIn(bad, joined)
                self.assertIn(cam_tok, lines[1])
                self.assertEqual(joined.count('22.4'), 1)

    def test_first_action_hotkey_loads_snapshot_and_executes_action_ko_and_en(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        from elite_access.runtime.galaxy_map_mixin import GalaxyMapRuntimeMixin
        from elite_access.ui import UIProvider

        snap = GalaxyMapSnapshot(
            build_id='test',
            camera=GalaxyMapCameraView(pivot_pos=(0.0, 0.0, 0.0), zoom=50.0, camera_sector='Sol'),
            stars=(
                GalaxyMapStarView(system_address=1, star_system='Alpha', star_pos=(10.0, 0.0, 0.0), star_class='K', name_source='catalog'),
                GalaxyMapStarView(system_address=2, star_system='Beta', star_pos=(5.0, 0.0, 0.0), star_class='M', name_source='catalog'),
            ),
            active_render_count=2,
        )

        class _HotkeyHarness(GalaxyMapRuntimeMixin):
            def __init__(self) -> None:
                self.galaxy_map_navigator = GalaxyMapNavigator(clipboard_writer=lambda _s: True)
                self.galaxy_map_navigator.set_map_active(True)
                self.galaxy_map_navigator.set_anchor(star_pos=(0.0, 0.0, 0.0), star_system='Sol')
                self.provider = SimpleNamespace(
                    request_galaxy_map_snapshot=lambda timeout=1.2: snap,
                    latest_galaxy_map_snapshot=lambda max_age_s=60.0: snap,
                )
                self.state: dict = {}
                self.delivered: list = []
                self.recorded: list = []
                self.engine = SimpleNamespace(make_message=lambda txt, prio, key, scope=None: SimpleNamespace(text=txt, key=key))

            def _hotkey_out_of_game_blocked(self) -> bool:
                return False

            def _refresh_owner_after_blocking_call(self) -> bool:
                return True

            def _read_valid_state(self, _sid: str):
                return None

            def deliver(self, msgs) -> None:
                self.delivered.extend(msgs)

            def record(self, src, kind, payload) -> None:
                self.recorded.append((src, kind, payload))

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), i18n.use_language(lang), patch(
                'elite_access.runtime.galaxy_map_mixin.UIProvider', SimpleNamespace,
            ):
                for topic, check in (
                    ('map_filter', lambda h: h.galaxy_map_navigator.status()['filter_mode'] != 'all'),
                    ('map_sort', lambda h: h.galaxy_map_navigator.status()['sort_mode'] != 'camera'),
                    ('map_direction', lambda h: h.galaxy_map_navigator.status()['direction_mode'] != 'camera'),
                    ('map_detail', lambda h: any('Alpha' in m.text or 'Beta' in m.text for m in h.delivered) and ('광년' in h.delivered[0].text or 'ly' in h.delivered[0].text)),
                    ('map_copy', lambda h: bool(h.delivered) and ('복사' in h.delivered[0].text or 'Copied' in h.delivered[0].text)),
                ):
                    harness = _HotkeyHarness()
                    self.assertTrue(harness.galaxy_map_navigator.needs_initial_snapshot())
                    harness._handle_galaxy_map_hotkey(topic)
                    self.assertFalse(harness.galaxy_map_navigator.needs_initial_snapshot())
                    self.assertTrue(check(harness), f'{lang}/{topic} failed: {harness.delivered!r} {harness.galaxy_map_navigator.status()!r}')

                # Stepping key loads initial snapshot and speaks the first star without skipping.
                harness_next = _HotkeyHarness()
                harness_next._handle_galaxy_map_hotkey('map_next')
                self.assertIn('1/2', harness_next.delivered[0].text)


if __name__ == '__main__':
    unittest.main()
