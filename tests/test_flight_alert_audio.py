"""Offline unit tests for non-interruptible Supercruise deceleration audio chimes."""
from __future__ import annotations

import io
import queue
from types import SimpleNamespace
import unittest
import wave

from elite_access import i18n
from elite_access.flight_alert_audio import (
    FlightAlertAudio,
    synth_sc_decel_seven_chime,
    synth_sc_overspeed_chime,
)
from elite_access.runtime.monitors_flight import FlightMonitorsMixin


class _FakeBackend:
    def __init__(self, *, fail_play: bool = False):
        self.played: list[str] = []
        self.closed = False
        self._fail_play = fail_play

    def play(self, kind: str) -> None:
        if self._fail_play:
            raise RuntimeError('audio device lost')
        self.played.append(kind)

    def close(self) -> None:
        self.closed = True


class _FakeFlightMonitor:
    def __init__(self, alerts):
        self._alerts = list(alerts)

    def update(self, *_args, **_kwargs):
        return list(self._alerts)

    def evaluate_maneuver_coaching(self, *_args, **_kwargs):
        return []


class _PollHost(FlightMonitorsMixin):
    def __init__(self, states: dict, alerts, audio: FlightAlertAudio, *, foreground: bool = True, dash_open: bool = False):
        self._states = dict(states)
        self._foreground = foreground
        self.dashboard_gate = SimpleNamespace(is_open=dash_open)
        self._flight_hud_samples = queue.SimpleQueue()
        self._flight_hud_samples.put(SimpleNamespace(heat_text=None, speed_text=None, throttle_desired=1.0, throttle_ratio=1.0, cruise_alignment=None))
        self.post_jump_avoidance = None
        self.provider = None
        self.ship_computer_monitor = None
        self.controller = SimpleNamespace(verbosity='normal', _ship_feedback=None)
        self.flight_monitor = _FakeFlightMonitor(alerts)
        self.flight_alert_audio = audio
        self.bindings = {}
        self._last_generic_hud_message = None
        self._orbital_monitor_active = False
        self._orbital_hud_live = False
        self._last_beacon_mode_decision = None
        self._cached_combat_context_active = False
        self.delivered: list[str] = []
        self.engine = SimpleNamespace(make_message=lambda text, prio, key, scope='status': (text, prio, key))

    def _read_valid_state(self, sid):
        return self._states.get(sid)

    def _refresh_flight_flags_cache(self):
        return {}

    def _recent_destination_name(self):
        return 'Coelho Station'

    def _is_in_game_cockpit(self):
        return self._states.get('context.vehicle') == 'ship'

    def _is_game_foreground(self):
        return self._foreground

    def deliver(self, msgs):
        self.delivered.extend(m[0] for m in msgs)


class FlightAlertAudioTests(unittest.TestCase):
    def test_wav_synthesis_produces_valid_mono_pcm16(self):
        for fn in (synth_sc_decel_seven_chime, synth_sc_overspeed_chime):
            with self.subTest(synth=fn.__name__):
                data = fn()
                self.assertGreater(len(data), 44)
                with wave.open(io.BytesIO(data), 'rb') as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getsampwidth(), 2)
                    self.assertGreater(wf.getnframes(), 1000)

    def test_context_gate_blocks_all_non_supercruise_or_inactive_states(self):
        base = dict(
            in_game=True, supercruise=True, docked=False, landed=False,
            gui_focus=0, dashboard_open=False, foreground=True,
        )
        self.assertTrue(FlightAlertAudio.context_allows(**base))
        self.assertTrue(FlightAlertAudio.context_allows(**{**base, 'gui_focus': None}))
        for field, bad_val in (
            ('in_game', False),
            ('supercruise', False),
            ('docked', True),
            ('landed', True),
            ('gui_focus', 1),
            ('dashboard_open', True),
            ('foreground', False),
        ):
            with self.subTest(blocked=field):
                self.assertFalse(FlightAlertAudio.context_allows(**{**base, field: bad_val}))

    def test_cooldown_unknown_kind_backend_errors_and_close(self):
        backend = _FakeBackend()
        audio = FlightAlertAudio(backend_factory=lambda: backend, cooldown_s=1.5)
        self.assertFalse(audio.play_cue('unknown', allowed=True, now_mono=1.0))
        self.assertFalse(audio.play_cue('sc_decel_seven', allowed=False, now_mono=1.0))
        self.assertEqual(backend.played, [])

        self.assertTrue(audio.play_cue('sc_decel_seven', allowed=True, now_mono=10.0))
        self.assertFalse(audio.play_cue('sc_decel_seven', allowed=True, now_mono=10.8))
        self.assertTrue(audio.play_cue('sc_decel_overspeed', allowed=True, now_mono=10.9))
        self.assertTrue(audio.play_cue('sc_decel_seven', allowed=True, now_mono=11.6))
        self.assertEqual(backend.played, ['sc_decel_seven', 'sc_decel_overspeed', 'sc_decel_seven'])

        audio.close()
        self.assertTrue(backend.closed)
        self.assertFalse(audio.play_cue('sc_decel_seven', allowed=True, now_mono=30.0))

        failing = FlightAlertAudio(backend_factory=lambda: _FakeBackend(fail_play=True))
        self.assertFalse(failing.play_cue('sc_decel_seven', allowed=True, now_mono=1.0))
        self.assertFalse(failing.play_cue('sc_decel_seven', allowed=True, now_mono=5.0))

    def test_poll_flight_monitor_triggers_chime_with_speech_and_respects_gates_ko_en(self):
        base_states = {
            'context.vehicle': 'ship',
            'flight.supercruise': True,
            'vehicle.docked': False,
            'vehicle.landed': False,
            'navigation.gui_focus': 0,
        }
        for lang, text in (
            ('ko', '도달 7초, 지금 스로틀을 75%로 줄이세요'),
            ('en', 'ETA 7 seconds, set throttle to 75% now'),
        ):
            with self.subTest(lang=lang), i18n.use_language(lang):
                backend = _FakeBackend()
                audio = FlightAlertAudio(backend_factory=lambda: backend)
                host = _PollHost(base_states, [(text, 80, 'flight:eta_seven')], audio)
                host._poll_flight_monitor()
                self.assertEqual(host.delivered, [text])
                self.assertEqual(backend.played, ['sc_decel_seven'])

                # Panel open / dashboard open / docked / unfocused must keep speech but silence chime
                for label, state_override, fg, dash in (
                    ('panel', {'navigation.gui_focus': 1}, True, False),
                    ('dashboard', {}, True, True),
                    ('docked', {'vehicle.docked': True}, True, False),
                    ('unfocused', {}, False, False),
                ):
                    with self.subTest(blocked=label):
                        b2 = _FakeBackend()
                        a2 = FlightAlertAudio(backend_factory=lambda: b2)
                        h2 = _PollHost(
                            {**base_states, **state_override},
                            [('Approaching too fast', 80, 'flight:eta_overspeed')],
                            a2,
                            foreground=fg,
                            dash_open=dash,
                        )
                        h2._poll_flight_monitor()
                        self.assertEqual(h2.delivered, ['Approaching too fast'])
                        self.assertEqual(b2.played, [])


if __name__ == '__main__':
    unittest.main()
