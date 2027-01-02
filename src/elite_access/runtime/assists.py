"""Flight action dispatch, escape-vector alignment, post-jump avoidance, and compass whisper assists."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import threading
import time

from ..accessibility import FOCUS
from ..celestial_safety import VALID_AUDIO_MODES, VALID_DETOUR_POLICIES, VALID_GUARD_MODES
from ..combat_audio import CombatAudioEngine
from ..compass_align_assist import CAPTURE_CONE_DEG, CompassAlignAssist
from ..destination import _read_status_destination
from ..enhanced_beacon import (
    evaluate_arrival_auto_target_suppression,
    format_turn_directive,
    suppress_compass_snapshot,
)
from ..environment import bindings_unchanged, read_bindings
from ..i18n import pick, t
from ..launcher_settings import load_launcher_settings, save_launcher_settings
from ..post_jump_avoidance import VALID_POST_JUMP_BEHAVIORS, normalize_post_jump_behavior
from ..spatial_beacon import SpatialCompassBeacon
from ..star_avoidance import format_star_evasion_callout
from ..stick_input import SteeringSticks
from ..ui import UIProvider
from ..windows import InputGuard, foreground_pid


class AssistsMixin:
    """Mixin handling ship input dispatch, escape/post-jump assists, and compass angle whispers."""

    _POST_JUMP_OVERVIEW_FALLBACK_S: float = 3.0
    _POST_JUMP_OVERVIEW_IDLE_GRACE_S: float = 0.15
    _POST_JUMP_OVERVIEW_ABORT_DROP_REASONS: frozenset[str] = frozenset({
        'interdicted', 'docked', 'supercruise_exit', 'not_supercruise',
    })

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

    def _flight_steering_probe(self) -> tuple[bool, int]:
        """Combine ``_flight_input_probe`` (preserving Ctrl/Alt/NVDA immunity) + ``SteeringSticks.state()``."""
        held, last_ns = self._flight_input_probe()
        bindings, sticks = getattr(self, '_steering_sticks', (None, None))
        if sticks is None or bindings is not self.bindings:
            executable = (getattr(self, 'install', None) or {}).get('executable')
            sticks = SteeringSticks.from_bindings(
                self.bindings,
                Path(executable).parent if isinstance(executable, str) else None,
                clock_ns=self.input_observer.gate.clock_ns if self.input_observer is not None else time.perf_counter_ns,
            )
            self._steering_sticks = (self.bindings, sticks)
        stick_held, stick_ns = sticks.state()
        return held or stick_held, max(last_ns, stick_ns)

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
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        if callable(in_game_fn) and not in_game_fn():
            while not self._escape_aligned_queue.empty():
                try:
                    self._escape_aligned_queue.get_nowait()
                except Exception:
                    break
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
        seamless = bool(getattr(self, '_seamless_post_jump_beacon', True))
        self._post_jump_behavior = (
            ('dethrottle_only' if seamless else 'dethrottle_and_turn')
            if self._post_jump_avoidance_enabled
            else 'off'
        )
        if self.post_jump_avoidance is not None:
            if hasattr(self.post_jump_avoidance, 'set_behavior'):
                self.post_jump_avoidance.set_behavior(self._post_jump_behavior)
            else:
                self.post_jump_avoidance.set_enabled(self._post_jump_avoidance_enabled)
            self.state['post_jump_avoidance'] = self.post_jump_avoidance.status()
        if self.controller is not None and getattr(self.controller, '_ship_feedback', None) is not None:
            self.controller._ship_feedback.post_jump_avoidance_enabled = self._post_jump_avoidance_enabled
        self._last_dashboard_sync_key = None
        self.record('system', 'post_jump_avoidance_toggled', {
            'enabled': self._post_jump_avoidance_enabled,
            'behavior': self._post_jump_behavior,
        })
        return self._post_jump_avoidance_enabled

    def _get_celestial_settings(self) -> dict[str, str]:
        pja_beh = normalize_post_jump_behavior(
            getattr(self, '_post_jump_behavior', None),
            enabled=bool(getattr(self, '_post_jump_avoidance_enabled', True)),
            seamless_dethrottle_only=bool(getattr(self, '_seamless_post_jump_beacon', True)),
        )
        guard_mode = getattr(self, '_celestial_guard_mode', 'balanced')
        if guard_mode not in VALID_GUARD_MODES:
            guard_mode = 'balanced'
        detour_policy = getattr(self, '_beacon_detour_policy', 'auto')
        if detour_policy not in VALID_DETOUR_POLICIES:
            detour_policy = 'auto'
        audio_mode = getattr(self, '_celestial_audio_mode', None)
        if audio_mode not in VALID_AUDIO_MODES:
            audio_mode = 'auto' if bool(getattr(self, '_proximity_audio_enabled', True)) else 'off'
        return {
            'celestial_guard_mode': guard_mode,
            'post_jump_behavior': pja_beh,
            'beacon_detour_policy': detour_policy,
            'celestial_audio_mode': audio_mode,
        }

    def _cycle_celestial_setting(self, axis_key: str) -> str:
        cur = self._get_celestial_settings()
        cycles: dict[str, tuple[str, ...]] = {
            'celestial_guard_mode': VALID_GUARD_MODES,
            'post_jump_behavior': VALID_POST_JUMP_BEHAVIORS,
            'beacon_detour_policy': VALID_DETOUR_POLICIES,
            'celestial_audio_mode': VALID_AUDIO_MODES,
        }
        options = cycles.get(axis_key)
        if not options:
            return ''
        cur_val = cur.get(axis_key, options[0])
        idx = options.index(cur_val) if cur_val in options else -1
        new_val = options[(idx + 1) % len(options)]

        if axis_key == 'celestial_guard_mode':
            self._celestial_guard_mode = new_val
        elif axis_key == 'post_jump_behavior':
            self._post_jump_behavior = new_val
            self._post_jump_avoidance_enabled = (new_val != 'off')
            self._seamless_post_jump_beacon = (new_val == 'dethrottle_only')
            if self.post_jump_avoidance is not None:
                if hasattr(self.post_jump_avoidance, 'set_behavior'):
                    self.post_jump_avoidance.set_behavior(new_val)
                else:
                    self.post_jump_avoidance.set_enabled(self._post_jump_avoidance_enabled)
                    self.post_jump_avoidance.set_seamless_dethrottle_only(self._seamless_post_jump_beacon)
                self.state['post_jump_avoidance'] = self.post_jump_avoidance.status()
            if self.controller is not None and getattr(self.controller, '_ship_feedback', None) is not None:
                self.controller._ship_feedback.post_jump_avoidance_enabled = self._post_jump_avoidance_enabled
                self.controller._ship_feedback.seamless_post_jump_beacon = self._seamless_post_jump_beacon
        elif axis_key == 'beacon_detour_policy':
            self._beacon_detour_policy = new_val
        elif axis_key == 'celestial_audio_mode':
            self._celestial_audio_mode = new_val
            self._proximity_audio_enabled = (new_val != 'off')
            if self.proximity_beacon is not None:
                self.proximity_beacon.set_enabled(self._proximity_audio_enabled)
                if hasattr(self.proximity_beacon, 'set_celestial_audio_mode'):
                    self.proximity_beacon.set_celestial_audio_mode(new_val)
            collider_snd = getattr(self, 'collider_soundscape', None)
            if collider_snd is not None:
                collider_snd.set_enabled(self._proximity_audio_enabled)

        self._last_dashboard_sync_key = None
        proj = getattr(self, 'project', None)
        if isinstance(proj, Path) and (proj / 'runtime').is_dir():
            try:
                loaded = load_launcher_settings(proj).to_dict()
                loaded[axis_key] = new_val
                if axis_key == 'post_jump_behavior':
                    loaded['post_jump_avoidance_enabled'] = (new_val != 'off')
                    loaded['seamless_post_jump_beacon'] = (new_val == 'dethrottle_only')
                elif axis_key == 'celestial_audio_mode':
                    loaded['proximity_audio_enabled'] = (new_val != 'off')
                save_launcher_settings(proj, loaded)
            except OSError:
                pass
        self.record('system', 'celestial_setting_cycled', {'axis': axis_key, 'value': new_val})
        return new_val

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

    def _maybe_defer_post_jump_overview(self, messages: list) -> list:
        """Hold ship:fsd_system_overview until post-jump key injection completes.

        NVDA intercepts Win32 SendInput character keys (e.g. SetSpeedZero / Key_X)
        globally and cancels queued speech. Deferring the overview until avoidance
        completes or aborts prevents NVDA from dropping it silently.
        """
        if not messages:
            return messages
        pja = getattr(self, 'post_jump_avoidance', None)
        if pja is None or not bool(getattr(self, '_post_jump_avoidance_enabled', False)):
            return messages
        kept = []
        overview_text: str | None = None
        for msg in messages:
            if getattr(msg, 'key', None) == 'ship:fsd_system_overview':
                raw_txt = getattr(msg, 'text', None)
                if isinstance(raw_txt, str) and raw_txt.strip():
                    overview_text = raw_txt.strip()
                continue
            kept.append(msg)
        if overview_text is not None:
            self._deferred_post_jump_overview = {
                'text': overview_text,
                'armed_mono': time.monotonic(),
                'seen_active': bool(getattr(pja, 'active', False)),
                'idle_since_mono': None,
            }
        return kept

    def _take_deferred_post_jump_overview_message(self):
        """Pop deferred system overview and rebuild with a fresh SpeechMessage lease."""
        deferred = getattr(self, '_deferred_post_jump_overview', None)
        self._deferred_post_jump_overview = None
        if not isinstance(deferred, dict) or self.engine is None:
            return None
        ctrl = getattr(self, 'controller', None)
        if ctrl is not None and getattr(ctrl, 'verbosity', 'normal') == 'quiet':
            return None
        raw_txt = deferred.get('text')
        if not isinstance(raw_txt, str) or not raw_txt.strip():
            return None
        return self.engine.make_message(
            raw_txt.strip(),
            FOCUS + 1,
            'ship:fsd_system_overview',
            scope='journal_event',
        )

    def _has_pending_post_jump_drain(self) -> bool:
        """True while a deferred post-jump overview or completion/abort cue awaits draining."""
        if getattr(self, '_deferred_post_jump_overview', None) is not None:
            return True
        for q_name in ('_post_jump_complete_queue', '_post_jump_abort_queue'):
            q = getattr(self, q_name, None)
            if q is not None and not q.empty():
                return True
        return False

    def _can_retain_deferred_post_jump_overview_while_not_in_game(self) -> bool:
        """Preserve deferred overview only across transient witchspace Flags=0 gaps."""
        engine = getattr(self, 'engine', None)
        if (
            engine is None
            or getattr(engine, '_official_stream_ended', False)
            or not getattr(engine, 'session_active', True)
        ):
            return False
        if getattr(self, '_awaiting_cockpit_location', False) or getattr(self, '_ship_destroyed', False):
            return False
        blocked_fn = getattr(self, '_provider_frontend_blocked', None)
        if callable(blocked_fn) and blocked_fn():
            return False
        pja = getattr(self, 'post_jump_avoidance', None)
        pja_active = bool(pja is not None and getattr(pja, 'active', False))
        return (
            pja_active
            or getattr(self, '_pending_fsd_jump_arrival', None) is not None
            or bool(getattr(self, '_native_sc_ready_for_pja', False))
        )

    def _poll_post_jump_complete(self) -> None:
        if self.engine is None:
            return
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        in_game_now = (not callable(in_game_fn)) or bool(in_game_fn())
        native_sc_ready = bool(getattr(self, '_native_sc_ready_for_pja', False))
        effective_in_game = in_game_now or (
            native_sc_ready and self._can_retain_deferred_post_jump_overview_while_not_in_game()
        )
        if not effective_in_game:
            for q in (self._post_jump_complete_queue, self._post_jump_abort_queue):
                while not q.empty():
                    try:
                        q.get_nowait()
                    except Exception:
                        break
            if (getattr(self, '_deferred_post_jump_overview', None) is not None
                    and not self._can_retain_deferred_post_jump_overview_while_not_in_game()):
                self._deferred_post_jump_overview = None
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
            complete_msg = self.engine.make_message(
                text, prio, f'flight:post_jump_avoidance_complete:{time.monotonic_ns()}', scope='status',
            )
            overview_msg = self._take_deferred_post_jump_overview_message()
            if overview_msg is not None:
                batch = [complete_msg, overview_msg] if prio >= 80 else [overview_msg, complete_msg]
            else:
                batch = [complete_msg]
            self.deliver(batch)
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
            if reason in self._POST_JUMP_OVERVIEW_ABORT_DROP_REASONS:
                self._deferred_post_jump_overview = None
                overview_msg = None
            else:
                overview_msg = self._take_deferred_post_jump_overview_message()
            batch = []
            if text:
                batch.append(self.engine.make_message(
                    text, prio, f'flight:post_jump_avoidance_abort:{time.monotonic_ns()}', scope='status',
                ))
            if overview_msg is not None:
                batch.append(overview_msg)
            if batch:
                self.deliver(batch)
        deferred = getattr(self, '_deferred_post_jump_overview', None)
        if isinstance(deferred, dict) and not self.stop.is_set():
            pja = getattr(self, 'post_jump_avoidance', None)
            pja_active = bool(pja is not None and getattr(pja, 'active', False))
            now_m = time.monotonic()
            if pja_active:
                deferred['seen_active'] = True
                deferred['idle_since_mono'] = None
            else:
                pja_enabled = bool(getattr(self, '_post_jump_avoidance_enabled', False)) and pja is not None
                pending_arr = getattr(self, '_pending_fsd_jump_arrival', None) is not None
                seen_active = bool(deferred.get('seen_active', False))
                should_flush = False
                if not pja_enabled:
                    should_flush = True
                elif seen_active:
                    idle_since = deferred.get('idle_since_mono')
                    if idle_since is None:
                        deferred['idle_since_mono'] = now_m
                    elif (now_m - float(idle_since)) >= self._POST_JUMP_OVERVIEW_IDLE_GRACE_S:
                        should_flush = True
                elif not pending_arr:
                    should_flush = True
                elif (now_m - float(deferred.get('armed_mono', now_m))) >= self._POST_JUMP_OVERVIEW_FALLBACK_S:
                    should_flush = True
                if should_flush:
                    overview_msg = self._take_deferred_post_jump_overview_message()
                    if overview_msg is not None:
                        self.deliver([overview_msg])

    def _poll_compass_angle_whisper(self) -> None:
        """Deliver real-time TurnCountdownMonitor cues (and legacy pause whisper fallback)."""
        if callable(getattr(self, '_drain_enhanced_speech', None)):
            self._drain_enhanced_speech()
        if (self.spatial_beacon is None or not self.spatial_beacon.enabled
                or not isinstance(self.provider, UIProvider) or self.engine is None):
            return
        if getattr(self, '_latest_enhanced_solution', None) is not None:
            return
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        if callable(in_game_fn) and not in_game_fn():
            return
        if self._read_valid_state('context.vehicle') == 'on_foot':
            return
        fg_fn = getattr(self, '_is_game_foreground', None)
        if callable(fg_fn) and not fg_fn():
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
        resolve_fn = getattr(self, '_resolve_live_compass_snapshot', None)
        if callable(resolve_fn):
            snap = resolve_fn(snap)
        if snap is None or not snap.active or snap.aligned:
            return
        if getattr(snap, 'source', 'compass') == 'cargo_scoop' and getattr(snap, 'scoop_out_of_cone', False):
            self._last_whispered_input_ns = last_human_ns
            return
        # Inside the magnetic auto-centering cone, let smooth auto-align finish silently into the chime.
        if snap.in_front and snap.off_axis_deg <= CAPTURE_CONE_DEG:
            self._last_whispered_input_ns = last_human_ns
            return
        from native.hubs.scaleform import format_compass_direction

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

    def _refresh_arrival_auto_target_cache(
        self,
        dest_name: str | None = None,
        dest_bid: int | None = None,
    ) -> tuple[str | None, int | None]:
        """Refresh disk Status.json destination cache on the main thread and enrich missing fields."""
        readable, dest = _read_status_destination(self)
        st_dest = dest if isinstance(dest, dict) else None
        self._cached_status_dest = (bool(readable), st_dest)
        if st_dest is not None:
            if not dest_name:
                raw_n = st_dest.get('Name_Localised') or st_dest.get('Name')
                if isinstance(raw_n, str) and raw_n.strip():
                    dest_name = raw_n.strip()
            if dest_bid is None and type(st_dest.get('Body')) is int:
                dest_bid = st_dest['Body']
        return (dest_name, dest_bid)

    def _eval_arrival_auto_target_state(
        self,
        snapshot=None,
        *,
        from_callback: bool = False,
    ) -> tuple[bool, bool]:
        if getattr(self, '_arrival_auto_target', None) is None:
            return (False, False)
        owner_tid = getattr(self, '_owner_thread_id', None)
        is_bg = from_callback or (owner_tid is not None and threading.get_ident() != owner_tid)
        if is_bg:
            st_known, st_dest = getattr(self, '_cached_status_dest', (False, None))
            cached_flags = getattr(self, '_cached_flight_flags', None)
            cached_ctx = getattr(self, '_cached_enhanced_ctx', None)
            sc = bool(
                cached_flags['supercruise']
                if isinstance(cached_flags, dict) and 'supercruise' in cached_flags
                else (cached_ctx.get('supercruise', False) if isinstance(cached_ctx, dict) else getattr(self, '_cached_supercruise_active', False))
            )
            sca = bool(cached_ctx.get('supercruise_assist', False)) if isinstance(cached_ctx, dict) else False
            interdicted = bool(
                cached_flags.get('interdicted', False) if isinstance(cached_flags, dict)
                else (cached_ctx.get('interdicted', False) if isinstance(cached_ctx, dict) else False)
            )
            dest_name = cached_ctx.get('dest_name') if isinstance(cached_ctx, dict) else None
            dest_bid = cached_ctx.get('dest_bid') if isinstance(cached_ctx, dict) else None
            hud_name = None
        else:
            st_known, st_dest = _read_status_destination(self)
            st_dest = st_dest if isinstance(st_dest, dict) else None
            self._cached_status_dest = (bool(st_known), st_dest)
            read_val = getattr(self, '_read_valid_state', None)
            sc = (read_val('flight.supercruise') is True) if callable(read_val) else False
            sca = (read_val('flight.supercruise_assist') is True) if callable(read_val) else False
            interdicted = (read_val('warning.interdicted') is True) if callable(read_val) else False
            dest_name = read_val('navigation.destination') if callable(read_val) else None
            dest_bid = getattr(self, '_status_dest_body_id', None)
            hud_name = None
            if st_dest is None and not st_known:
                hud_fn = getattr(self, '_fresh_hud_target_meta', None)
                if callable(hud_fn):
                    try:
                        hud_name, _hud_dist = hud_fn(max_age_s=6.0, from_callback=False)
                    except TypeError:
                        hud_name, _hud_dist = hud_fn(max_age_s=6.0)
        ship_fn = getattr(self, '_latest_ship_state_snapshot', None)
        ship_snap = ship_fn() if callable(ship_fn) else None
        nav_target = getattr(ship_snap, 'nav_target', None) if ship_snap is not None else None
        esc_active = bool(getattr(self, '_escape_align_active', False))
        now_m = time.monotonic()
        with getattr(self, '_enhanced_lock', None) or nullcontext():
            cur_state = getattr(self, '_arrival_auto_target', None)
            if cur_state is None:
                return (False, False)
            suppress_cmp, suppress_app, next_state = evaluate_arrival_auto_target_suppression(
                cur_state,
                compass_snap=snapshot,
                supercruise=sc,
                supercruise_assist=sca,
                escape_align_active=esc_active,
                interdicted=interdicted,
                nav_target=nav_target,
                status_dest=st_dest,
                status_dest_known=bool(st_known),
                dest_name=dest_name if isinstance(dest_name, str) else None,
                dest_bid=dest_bid if type(dest_bid) is int else None,
                hud_target_name=hud_name if isinstance(hud_name, str) else None,
                now_mono=now_m,
            )
            self._arrival_auto_target = next_state
        return (suppress_cmp, suppress_app)

    def _apply_arrival_auto_target_filter(self, snapshot, *, from_callback: bool = False):
        suppress_cmp, _ = self._eval_arrival_auto_target_state(snapshot, from_callback=from_callback)
        return suppress_compass_snapshot(snapshot) if suppress_cmp else snapshot

    def _is_arrival_auto_target_suppressed(self, *, from_callback: bool = False) -> bool:
        _, suppress_app = self._eval_arrival_auto_target_state(None, from_callback=from_callback)
        return suppress_app
