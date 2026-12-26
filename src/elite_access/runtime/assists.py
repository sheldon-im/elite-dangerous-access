"""Flight action dispatch, escape-vector alignment, post-jump avoidance, and compass whisper assists."""
from __future__ import annotations

from pathlib import Path
import threading
import time

from ..combat_audio import CombatAudioEngine
from ..compass_align_assist import CAPTURE_CONE_DEG, CompassAlignAssist
from ..enhanced_beacon import format_turn_directive
from ..environment import bindings_unchanged, read_bindings
from ..i18n import pick, t
from ..spatial_beacon import SpatialCompassBeacon
from ..star_avoidance import format_star_evasion_callout
from ..stick_input import SteeringSticks
from ..ui import UIProvider
from ..windows import InputGuard, foreground_pid


class AssistsMixin:
    """Mixin handling ship input dispatch, escape/post-jump assists, and compass angle whispers."""

    def _dispatch_ship_action(self, action):
        """Send one explicit user-requested ship control key from verified active bindings."""
        if (self.stop.is_set() or not self.state['product_running']
                or self.retained_game()['status'] != 'running'):
            return
        game = self.state.get('game')
        if not isinstance(game, dict) or foreground_pid() != game.get('pid'):
            self.deliver([self.engine.make_message(
                pick(
                    '게임 창이 활성화되어 있지 않아 함선 제어를 실행하지 않았습니다.',
                    'Game window is not active; ship control was not sent.',
                ),
                50,
                'dashboard:action_not_foreground', scope='dashboard',
            )])
            return
        if self.bindings is not None and not bindings_unchanged(self.bindings):
            try:
                self.bindings = read_bindings(install_root=Path(self.install['install_root']))
                self._toggle_binding_cache.clear()
                self._last_dashboard_sync_key = None
                if self.dashboard is not None:
                    self.dashboard.set_bindings(self.bindings)
                if self.post_jump_avoidance is not None:
                    self.post_jump_avoidance.set_bindings(self.bindings)
            except OSError:
                pass
        guard = InputGuard(game, self.stop)
        outcome = {'action': action.action_name, 'key': action.key, 'modifiers': list(action.modifiers), 'sent': False}
        try:
            guard.press(action.key, list(action.modifiers), seconds=0.06)
            outcome['sent'] = True
        except Exception as error:
            outcome['error'] = type(error).__name__
            self.deliver([self.engine.make_message(
                t('{label} 키 전달에 실패했습니다.', 'Failed to send key for {label}.', label=action.label),
                50,
                'dashboard:action_failed', scope='dashboard',
            )])
        self.record('system', 'dashboard_ship_action', outcome)

    def _send_align_key(self, key: str, modifiers: tuple[str, ...], seconds: float) -> bool:
        if self.stop.is_set() or not self.state['product_running']:
            return False
        owner_tid = getattr(self, '_owner_thread_id', None)
        on_owner_thread = (owner_tid is None or threading.get_ident() == owner_tid)
        if on_owner_thread:
            if self.retained_game()['status'] != 'running':
                return False
        elif not self._is_owner_live_for_worker():
            return False
        game = self.state.get('game')
        if not isinstance(game, dict) or foreground_pid() != game.get('pid'):
            return False
        guard = InputGuard(game, self.stop)
        guard.press(key, list(modifiers), seconds=seconds)
        return True

    def _human_input_probe(self) -> tuple[bool, int]:
        obs = self.input_observer
        if obs is None:
            return False, 0
        return obs.gate.human_input_state()

    def _steering_probe(self) -> tuple[bool, int]:
        """Like ``_human_input_probe``, and it also notices the stick or controller that turns the ship."""
        held, last_ns = self._human_input_probe()
        bindings, sticks = getattr(self, '_steering_sticks', (None, None))
        if sticks is None or bindings is not self.bindings:
            executable = (getattr(self, 'install', None) or {}).get('executable')
            sticks = SteeringSticks.from_bindings(
                self.bindings, Path(executable).parent if isinstance(executable, str) else None,
                clock_ns=self.input_observer.gate.clock_ns if self.input_observer is not None else time.perf_counter_ns,
            )
            self._steering_sticks = (self.bindings, sticks)
        stick_held, stick_ns = sticks.state()
        return held or stick_held, max(last_ns, stick_ns)

    def _flight_input_probe(self) -> tuple[bool, int]:
        obs = self.input_observer
        if obs is None:
            return False, 0
        flight_fn = getattr(obs.gate, 'flight_input_state', None)
        if callable(flight_fn):
            return flight_fn()
        return obs.gate.human_input_state()

    def _on_escape_aligned(self) -> None:
        # Runs on CompassAlignAssist worker thread; enqueue for main-thread poll().
        if self.stop.is_set() or not self._escape_align_active:
            return
        self._escape_aligned_queue.put(bool(self._escape_align_is_jump))
        wake = getattr(self.provider, 'publication_ready', None)
        if wake is not None:
            wake.set()

    def _poll_escape_aligned(self) -> None:
        if self.engine is None or self._escape_aligned_queue.empty():
            return
        while not self.stop.is_set() and not self._escape_aligned_queue.empty():
            try:
                is_jump = self._escape_aligned_queue.get_nowait()
            except Exception:
                break
            text = (
                pick('도약 목표 정렬 완료', 'Jump target aligned')
                if is_jump
                else pick('탈출 벡터 정렬 완료', 'Escape vector aligned')
            )
            self.deliver([self.engine.make_message(
                text, 60, 'flight:escape_vector_aligned', scope='status',
            )])
            self.record('system', 'escape_vector_aligned', {'is_jump': is_jump, 'text': text})

    def _get_post_jump_avoidance_enabled(self) -> bool:
        return bool(self._post_jump_avoidance_enabled)

    def _toggle_post_jump_avoidance(self) -> bool:
        self._post_jump_avoidance_enabled = not self._post_jump_avoidance_enabled
        if self.post_jump_avoidance is not None:
            self.post_jump_avoidance.set_enabled(self._post_jump_avoidance_enabled)
            self.state['post_jump_avoidance'] = self.post_jump_avoidance.status()
        if self.controller is not None and getattr(self.controller, '_ship_feedback', None) is not None:
            self.controller._ship_feedback.post_jump_avoidance_enabled = self._post_jump_avoidance_enabled
        self._last_dashboard_sync_key = None
        self.record('system', 'post_jump_avoidance_toggled', {'enabled': self._post_jump_avoidance_enabled})
        return self._post_jump_avoidance_enabled

    def _on_post_jump_complete(self, outcome: str) -> None:
        # Runs on PostJumpAvoidanceAssist worker thread; enqueue for main-thread poll().
        if self.stop.is_set():
            return
        self._post_jump_complete_queue.put(str(outcome))
        wake = getattr(self.provider, 'publication_ready', None)
        if wake is not None:
            wake.set()

    def _on_post_jump_abort(self, reason: str, info: dict) -> None:
        # Runs on PostJumpAvoidanceAssist worker thread or context-update path; enqueue for poll().
        if self.stop.is_set():
            return
        self._post_jump_abort_queue.put((str(reason), dict(info) if isinstance(info, dict) else {}))
        wake = getattr(self.provider, 'publication_ready', None)
        if wake is not None:
            wake.set()

    @staticmethod
    def _post_jump_abort_notice(reason: str) -> tuple[str | None, int]:
        notices: dict[str, tuple[str, str, int]] = {
            'human_override': (
                '수동 입력으로 자동 항성 회피 중단',
                'Post-jump star avoidance cancelled by manual input',
                55,
            ),
            'panel_open': (
                '패널 열림으로 자동 항성 회피 중단',
                'Post-jump star avoidance cancelled because a panel opened',
                55,
            ),
            'dashboard_open': (
                '대시보드 열림으로 자동 항성 회피 중단',
                'Post-jump star avoidance cancelled because the dashboard opened',
                55,
            ),
            'not_foreground': (
                '게임 창 비활성으로 자동 항성 회피 중단',
                'Post-jump star avoidance cancelled because the game lost focus',
                55,
            ),
            'supercruise_exit': (
                '슈퍼크루즈 이탈로 자동 항성 회피 중단',
                'Post-jump star avoidance cancelled on supercruise exit',
                55,
            ),
            'not_supercruise': (
                '슈퍼크루즈 이탈로 자동 항성 회피 중단',
                'Post-jump star avoidance cancelled on supercruise exit',
                55,
            ),
            'interdicted': (
                '인터딕션으로 자동 항성 회피 중단',
                'Post-jump star avoidance cancelled due to interdiction',
                65,
            ),
            'key_send_failed': (
                '키 전달 실패로 자동 항성 회피 중단, 직접 감속하고 항성을 피하세요',
                'Post-jump star avoidance failed to send keys; throttle down and steer clear of the star manually',
                70,
            ),
            'timeout': (
                '시간 초과로 자동 항성 회피 중단, 항성 위치와 속도를 확인하세요',
                'Post-jump star avoidance timed out; check star position and speed',
                70,
            ),
        }
        entry = notices.get(reason)
        if entry is None:
            return (None, 55)
        return (pick(entry[0], entry[1]), entry[2])

    def _poll_post_jump_complete(self) -> None:
        if self.engine is None:
            return
        while not self.stop.is_set() and not self._post_jump_complete_queue.empty():
            try:
                outcome = self._post_jump_complete_queue.get_nowait()
            except Exception:
                break
            prio = 50
            if outcome == 'seamless_ready':
                activated = self._activate_seamless_beacon()
                sol = getattr(self, '_latest_enhanced_solution', None)
                if activated and sol is not None and sol.detour_active and sol.guided_snapshot is not None:
                    dir_txt = format_turn_directive(
                        sol.guided_snapshot,
                        detour_active=True,
                        detour_kind=sol.detour_kind,
                        concise=True,
                    )
                    text = t('감속 완료, {direction}', 'Dethrottled, {direction}', direction=dir_txt)
                elif activated:
                    text = pick('감속 완료, 3D 비콘 활성', 'Dethrottled, 3D beacon active')
                else:
                    text = pick('자동 감속 완료', 'Auto dethrottle complete')
            elif outcome == 'dethrottle_only':
                text = pick('자동 감속 완료', 'Auto dethrottle complete')
            elif outcome == 'thermal_warning':
                prio = 82
                rad_snap = (
                    self.provider.latest_radar_snapshot(max_age_s=2.0)
                    if isinstance(self.provider, UIProvider)
                    else None
                )
                body = (
                    getattr(rad_snap, 'primary_body', None)
                    if (rad_snap is not None and getattr(rad_snap, 'visible', False))
                    else None
                )
                heat_val = self._fresh_heat_pct()
                heat_str = (
                    f', 열 {int(round(heat_val))}%'
                    if (isinstance(heat_val, (int, float)) and pick('k', 'e') == 'k')
                    else (f', heat {int(round(heat_val))}%' if isinstance(heat_val, (int, float)) else '')
                )
                prefix = pick(
                    f'주의, 아직 항성 열권입니다{heat_str}',
                    f'Warning, still in star thermal zone{heat_str}',
                )
                if body is not None:
                    text = format_star_evasion_callout(body, prefix=prefix)
                else:
                    text = pick(
                        f'{prefix}. 항성 반대 방향으로 더 벗어나세요',
                        f'{prefix}. Move further away from the star',
                    )
            else:
                text = pick('안전 구역 정지 완료', 'Clear of star, stopped safely')
            self.deliver([self.engine.make_message(
                text, prio, f'flight:post_jump_avoidance_complete:{time.monotonic_ns()}', scope='status',
            )])
            self.record('system', 'post_jump_avoidance_completed', {'outcome': outcome, 'text': text})
        while not self.stop.is_set() and not self._post_jump_abort_queue.empty():
            try:
                reason, info = self._post_jump_abort_queue.get_nowait()
            except Exception:
                break
            text, prio = self._post_jump_abort_notice(reason)
            self.record('system', 'post_jump_avoidance_aborted', {
                'reason': reason,
                **info,
                'text': text,
            })
            if text:
                self.deliver([self.engine.make_message(
                    text, prio, f'flight:post_jump_avoidance_abort:{time.monotonic_ns()}', scope='status',
                )])

    def _poll_compass_angle_whisper(self) -> None:
        """Deliver real-time TurnCountdownMonitor cues (and legacy pause whisper fallback)."""
        if callable(getattr(self, '_drain_enhanced_speech', None)):
            self._drain_enhanced_speech()
        if (self.spatial_beacon is None or not self.spatial_beacon.enabled
                or not isinstance(self.provider, UIProvider) or self.engine is None):
            return
        if getattr(self, '_latest_enhanced_solution', None) is not None:
            return
        last_mode = getattr(self, '_last_beacon_mode_decision', None)
        if last_mode is not None and getattr(last_mode, 'suppress_nav_whispers', False):
            return
        if getattr(self, '_cached_combat_context_active', False):
            return
        if self.dashboard_gate is not None and self.dashboard_gate.is_open:
            return
        gui_val = self._read_valid_state('navigation.gui_focus')
        if type(gui_val) is int and gui_val != 0:
            return
        keys_held, last_human_ns = self._human_input_probe()
        if keys_held or last_human_ns <= 0 or last_human_ns == self._last_whispered_input_ns:
            return
        now_ns = (
            self.input_observer.gate.clock_ns()
            if self.input_observer is not None
            else time.perf_counter_ns()
        )
        idle_s = (now_ns - last_human_ns) / 1_000_000_000.0
        if idle_s < 0.65 or idle_s > 2.2:
            return
        now_m = time.monotonic()
        if now_m - self._last_whisper_mono < 2.0:
            return
        snap = self.provider.latest_compass_snapshot(max_age_s=1.0)
        if snap is None or not snap.active or snap.aligned:
            return
        if getattr(snap, 'source', 'compass') == 'cargo_scoop' and getattr(snap, 'scoop_out_of_cone', False):
            self._last_whispered_input_ns = last_human_ns
            return
        # Inside the magnetic auto-centering cone, let smooth auto-align finish silently into the chime.
        if snap.in_front and snap.off_axis_deg <= CAPTURE_CONE_DEG:
            self._last_whispered_input_ns = last_human_ns
            return
        from native.scaleform.hud.compass_math import format_compass_direction

        self._last_whispered_input_ns = last_human_ns
        text = format_compass_direction(snap, concise=True)
        whisper_gate = getattr(self, '_whisper_gate', None)
        if whisper_gate is not None and not whisper_gate.should_whisper(snap, label_text=text, now_mono=now_m):
            return
        self._last_whisper_mono = now_m
        msg = self.engine.make_message(text, 45, f'hud:compass_whisper:{time.monotonic_ns()}', scope='flight_guidance')
        self.deliver([msg])

    def _ensure_beacon_and_align(self) -> None:
        if self.spatial_beacon is None:
            self.spatial_beacon = SpatialCompassBeacon()
            self._beacon_error_announced = False
        if self.combat_audio is None:
            self.combat_audio = CombatAudioEngine()
            self._combat_audio_error_announced = False
        if self.compass_align is None:
            align_clock = (
                self.input_observer.gate.clock_ns
                if self.input_observer is not None
                else time.perf_counter_ns
            )
            self.compass_align = CompassAlignAssist(
                key_sender=self._send_align_key,
                human_input_probe=self._steering_probe,
                on_escape_aligned=self._on_escape_aligned,
                bindings=self.bindings,
                clock_ns=align_clock,
            )
        else:
            self.compass_align.set_bindings(self.bindings)
