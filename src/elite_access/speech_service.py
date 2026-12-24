"""Dedicated speech & braille output layer backed by Prism (prismatoid).

Replaces the legacy NVDA-only synchronous SSML callback state machine with a
small, backend-agnostic SpeechService that handles priority ordering, focus
interruption, validity rechecks, and clean shutdown.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import threading
import time
from typing import Callable, Iterable, Protocol
import uuid

from .protocol import SpeechMessage


class SpeechBackendUnavailable(RuntimeError):
    pass


class SpeechBackend(Protocol):
    name: str
    last_error: str | None

    def available(self) -> bool: ...
    def speak(self, text: str, *, interrupt: bool = False) -> int: ...
    def braille(self, text: str) -> int: ...
    def stop(self) -> int: ...


def _event_time() -> tuple[str, int]:
    return datetime.now(timezone.utc).isoformat(), time.monotonic_ns()


def _normalize_text(text: str) -> str:
    if not isinstance(text, str) or not text.strip() or '\0' in text or len(text) > 4096:
        raise ValueError('Speech text must be nonempty without NUL and at most 4096 characters')
    return text.replace('\r\n', '\n').replace('\r', '\n')


class PrismBackend:
    """Thread-safe wrapper around a single prism.Context / prism.Backend instance."""

    _RECONNECT_COOLDOWN_S = 0.5

    def __init__(self, *, _prism_module=None, prefer_backend_id=None, _mono=None) -> None:
        self._prism_module = _prism_module
        self._prefer_backend_id = prefer_backend_id
        self._mono = _mono
        self._lock = threading.Lock()
        self._context = None
        self._backend = None
        self._reconnect_after_mono: float | None = None
        self.name = 'prism:uninitialized'
        self.last_error: str | None = None

    def _now(self) -> float:
        return self._mono() if self._mono is not None else time.monotonic()

    def _ensure_backend_locked(self):
        if self._backend is not None:
            return self._backend
        if self._reconnect_after_mono is not None and self._now() < self._reconnect_after_mono:
            raise SpeechBackendUnavailable(self.last_error or 'backend reconnect cooldown')
        try:
            mod = self._prism_module
            if mod is None:
                import prism as mod  # type: ignore[import-not-found]
            if self._context is None:
                self._context = mod.Context()
            if self._prefer_backend_id is not None:
                backend = self._context.create(self._prefer_backend_id)
            else:
                backend = self._context.create_best()
            self._backend = backend
            self._reconnect_after_mono = None
            backend_name = getattr(backend, 'name', 'unknown')
            self.name = f'prism:{backend_name}'
            self.last_error = None
            return backend
        except Exception as error:
            self._backend = None
            self._context = None
            self._reconnect_after_mono = self._now() + self._RECONNECT_COOLDOWN_S
            self.last_error = f'{type(error).__name__}: {error}'
            raise SpeechBackendUnavailable(self.last_error) from error

    def available(self) -> bool:
        with self._lock:
            try:
                backend = self._ensure_backend_locked()
                features = getattr(backend, 'features', None)
                if features is not None and getattr(features, 'is_supported_at_runtime', True) is False:
                    self.last_error = f'{self.name} is not supported at runtime'
                    return False
                return True
            except SpeechBackendUnavailable:
                return False

    def speak(self, text: str, *, interrupt: bool = False) -> int:
        clean = _normalize_text(text)
        with self._lock:
            backend = self._ensure_backend_locked()
            try:
                backend.speak(clean, interrupt=bool(interrupt))
                self.last_error = None
                return 0
            except Exception as error:
                # Invalidate the dead backend handle with a short cooldown so an NVDA
                # restart auto-recovers without hammering Prism in a tight loop.
                self._backend = None
                self._reconnect_after_mono = self._now() + self._RECONNECT_COOLDOWN_S
                self.last_error = f'{type(error).__name__}: {error}'
                raise SpeechBackendUnavailable(self.last_error) from error

    def braille(self, text: str) -> int:
        clean = _normalize_text(text)
        with self._lock:
            backend = self._ensure_backend_locked()
            features = getattr(backend, 'features', None)
            if features is not None and getattr(features, 'supports_braille', False) is not True:
                return 0
            try:
                backend.braille(clean)
                return 0
            except Exception as error:
                # Braille failure on a display-less host should not break speech.
                self.last_error = f'braille:{type(error).__name__}: {error}'
                return 0

    def stop(self) -> int:
        with self._lock:
            if self._backend is None:
                return 0
            features = getattr(self._backend, 'features', None)
            if features is not None and getattr(features, 'supports_stop', True) is False:
                return 0
            try:
                self._backend.stop()
                return 0
            except Exception as error:
                self.last_error = f'stop:{type(error).__name__}: {error}'
                return 0

    def close(self) -> None:
        with self._lock:
            self._backend = None
            self._context = None
            self._reconnect_after_mono = None


class SpeechService:
    """Single-worker speech queue with priority, focus interruption, and trace logging."""

    _FOCUS_SCOPES = frozenset({'native', 'current_menu', 'dashboard'})
    _HUD_QUERY_SCOPE = 'hud_query'
    _FLIGHT_GUIDANCE_SCOPE = 'flight_guidance'
    _CRITICAL_COALESCE_WINDOW_S = 0.8
    _ALERT_PROTECT_WINDOW_S = 2.5
    _BACKEND_LOCK_TIMEOUT_S = 0.05

    def __init__(
        self,
        backend: SpeechBackend,
        *,
        is_current: Callable[[SpeechMessage], bool],
        max_pending: int = 32,
        on_message_started: Callable[[SpeechMessage], None] | None = None,
        on_message_finished: Callable[[SpeechMessage, dict, bool], None] | None = None,
        on_focus_interrupted: Callable[[SpeechMessage], None] | None = None,
    ) -> None:
        if not callable(is_current) or type(max_pending) is not int or not 1 <= max_pending <= 128:
            raise ValueError('Invalid speech service configuration')
        self.backend = backend
        self.is_current = is_current
        self.max_pending = max_pending
        self.on_message_started = on_message_started
        self.on_message_finished = on_message_finished
        self.on_focus_interrupted = on_focus_interrupted
        self._cond = threading.Condition()
        # Lock order invariant: acquire _backend_lock BEFORE _cond, never _cond -> _backend_lock.
        self._backend_lock = threading.Lock()
        self._pending: dict[tuple[str, str], tuple[int, SpeechMessage]] = {}
        self._sequence = 0
        self._utterance_seq = 0
        self._closing = False
        self._failed = False
        self._last_error: str | None = None
        self._active_key: str | None = None
        self._active_msg: SpeechMessage | None = None
        self._active_seq: int | None = None
        self._active_cancelled_seq: int | None = None
        self._active_cancel_stopped_seq: int | None = None
        self._active_cancel_reason: str | None = None
        self._last_spoken_was_focus = False
        self._last_spoken_focus_msg: SpeechMessage | None = None
        self._last_spoken_scope: str | None = None
        self._last_spoken_priority: int = 0
        self._last_spoken_mono: float = -1e9
        self._results: deque[dict] = deque(maxlen=512)
        self._lost_results = 0
        self._worker = threading.Thread(target=self._run, name='elite-speech-service', daemon=True)
        self._worker.start()

    @classmethod
    def _is_focus(cls, message: SpeechMessage) -> bool:
        return message.lease is not None and message.lease.scope in cls._FOCUS_SCOPES

    @classmethod
    def _is_hud_query(cls, message: SpeechMessage) -> bool:
        return message.lease is not None and message.lease.scope == cls._HUD_QUERY_SCOPE

    @classmethod
    def _is_flight_guidance(cls, message: SpeechMessage) -> bool:
        return message.lease is not None and message.lease.scope == cls._FLIGHT_GUIDANCE_SCOPE

    @classmethod
    def _slot_key(cls, message: SpeechMessage) -> tuple[str, str]:
        if cls._is_focus(message):
            return ('focus', '')
        if cls._is_hud_query(message):
            return ('hud_query', '')
        if cls._is_flight_guidance(message):
            return ('flight_guidance', '')
        return ('message', message.key)

    def _record(self, kind: str, **payload) -> None:
        if len(self._results) == self._results.maxlen:
            self._lost_results += 1
        observed_at, observed_ns = _event_time()
        self._results.append({
            'kind': kind,
            'backend': getattr(self.backend, 'name', 'unknown'),
            'event_observed_at': observed_at,
            'event_observed_monotonic_ns': observed_ns,
            **payload,
        })

    def _valid(self, message: SpeechMessage) -> bool:
        if not isinstance(message, SpeechMessage) or not message.live_eligible:
            return False
        try:
            return self.is_current(message) is True
        except Exception as error:
            self._last_error = 'validity_callback:' + type(error).__name__
            self._record('speech_validity_error', error_type=type(error).__name__)
            return False

    def _prune_locked(self) -> None:
        for key, (_, msg) in list(self._pending.items()):
            if self._closing or not self._valid(msg):
                self._pending.pop(key)
                self._record('speech_discarded', key=msg.key, reason='stopped' if self._closing else 'expired')

    def _bound_pending_locked(self) -> None:
        while len(self._pending) > self.max_pending:
            victim_key, (_, msg) = min(self._pending.items(), key=lambda item: (item[1][1].priority, item[1][0]))
            del self._pending[victim_key]
            self._record('speech_discarded', key=msg.key, reason='queue_capacity')

    def enqueue(self, messages: Iterable[SpeechMessage]) -> dict:
        items = list(messages)
        if any(not isinstance(m, SpeechMessage) for m in items):
            raise ValueError('Only SpeechMessage instances can enter SpeechService')
        accepted = 0
        with self._cond:
            if self._pending:
                self._prune_locked()
            for msg in items:
                if self._closing or self._failed:
                    self._record('speech_discarded', key=msg.key, reason='output_stopped_or_failed')
                    continue
                if not self._valid(msg):
                    self._record('speech_discarded', key=msg.key, reason='expired')
                    continue
                slot = self._slot_key(msg)
                prev = self._pending.get(slot)
                if prev is not None:
                    self._record('speech_discarded', key=prev[1].key, reason='replaced_by_newer')
                self._sequence += 1
                self._pending[slot] = (self._sequence, msg)
                accepted += 1
            if len(self._pending) > self.max_pending:
                self._bound_pending_locked()
            self._cond.notify_all()
            return {'accepted': accepted, 'pending': len(self._pending), 'accepting': not (self._closing or self._failed)}

    def interrupt_focus(self, *, reason: str = 'navigation_keydown') -> bool:
        """Immediately silence stale UI focus speech on a new navigation keydown.

        Never cuts off non-focus alerts or warnings, and preserves SpeechService.refresh()
        semantics for periodic polling.
        """
        stopped = False
        should_stop = False
        is_completed_focus = False
        target_seq: int | None = None
        cancelled_key: str | None = None
        interrupted_msg: SpeechMessage | None = None
        # Cancel pending focus and mark active focus cancelled immediately under _cond
        # without ever acquiring _backend_lock while holding _cond.
        with self._cond:
            if self._closing or self._failed:
                return False
            pending_focus = self._pending.pop(('focus', ''), None)
            if pending_focus is not None:
                self._record('speech_discarded', key=pending_focus[1].key, reason=reason)
            has_non_focus_pending = bool(self._pending)
            if self._active_msg is not None:
                if (self._is_focus(self._active_msg)
                        and self._active_seq is not None
                        and self._active_cancelled_seq != self._active_seq):
                    should_stop = True
                    target_seq = self._active_seq
                    cancelled_key = self._active_msg.key
                    interrupted_msg = self._active_msg
                    self._active_cancelled_seq = self._active_seq
                    self._active_cancel_reason = reason
                    self._last_spoken_was_focus = False
                    self._last_spoken_focus_msg = None
                    self._last_spoken_scope = None
                    self._last_spoken_priority = 0
            elif self._last_spoken_was_focus and not has_non_focus_pending:
                should_stop = True
                is_completed_focus = True
                target_seq = self._utterance_seq
                # A fresh navigation keydown silencing an already-completed async focus
                # utterance means the player is moving away from that item; rolling back
                # _announced_sig here makes UIProvider re-speak the previous item before
                # Scaleform finishes advancing focus.
                interrupted_msg = None if reason == 'navigation_keydown' else self._last_spoken_focus_msg
                self._last_spoken_was_focus = False
                self._last_spoken_focus_msg = None
                self._last_spoken_scope = None
                self._last_spoken_priority = 0
        fired_stop = False
        if should_stop and self._backend_lock.acquire(timeout=self._BACKEND_LOCK_TIMEOUT_S):
            try:
                still_target = False
                with self._cond:
                    already_stopped = (self._active_cancel_stopped_seq == target_seq)
                    if (not self._closing and not self._failed
                            and self._utterance_seq == target_seq
                            and not already_stopped):
                        still_target = (not is_completed_focus) or (not self._pending)
                        if still_target:
                            self._active_cancel_stopped_seq = target_seq
                if still_target:
                    try:
                        self.backend.stop()
                        stopped = True
                        fired_stop = True
                    except Exception:
                        pass
                    with self._cond:
                        self._record('speech_cancelled', key=cancelled_key, reason=reason)
                elif already_stopped:
                    stopped = True
            finally:
                self._backend_lock.release()
        if fired_stop and interrupted_msg is not None and self.on_focus_interrupted is not None:
            try:
                self.on_focus_interrupted(interrupted_msg)
            except Exception:
                pass
        return stopped

    def refresh(self) -> dict:
        target_seq: int | None = None
        target_key: str | None = None
        target_msg: SpeechMessage | None = None
        with self._cond:
            self._prune_locked()
            # Only cancel an in-flight focus utterance before on_message_finished()
            # runs. Once backend.speak() returns (asynchronous for Prism/NVDA),
            # providers intentionally clear their current-message slot in
            # message_finished(), so re-checking is_current() afterwards would
            # immediately call backend.stop() and truncate every utterance.
            if self._active_msg is not None:
                if (self._is_focus(self._active_msg)
                        and ('focus', '') not in self._pending
                        and self._active_seq is not None
                        and self._active_cancelled_seq != self._active_seq
                        and not self._valid(self._active_msg)):
                    target_seq = self._active_seq
                    target_key = self._active_msg.key
                    target_msg = self._active_msg
                    self._active_cancelled_seq = target_seq
                    self._active_cancel_reason = 'focus_expired'
                    self._last_spoken_was_focus = False
                    self._last_spoken_focus_msg = None
                    self._last_spoken_scope = None
                    self._last_spoken_priority = 0
            status = self._status_locked()
        if target_seq is not None:
            should_stop = False
            stopped = False
            if self._backend_lock.acquire(timeout=self._BACKEND_LOCK_TIMEOUT_S):
                try:
                    with self._cond:
                        if (not self._closing
                                and self._utterance_seq == target_seq
                                and self._active_cancel_stopped_seq != target_seq
                                and ('focus', '') not in self._pending):
                            should_stop = True
                            self._active_cancel_stopped_seq = target_seq
                        status = self._status_locked()
                    if should_stop:
                        try:
                            self.backend.stop()
                            stopped = True
                        except Exception:
                            pass
                        with self._cond:
                            self._record('speech_cancelled', key=target_key, reason='focus_expired')
                            status = self._status_locked()
                finally:
                    self._backend_lock.release()
            else:
                status = self.status()
            if stopped and target_msg is not None and self.on_focus_interrupted is not None:
                try:
                    self.on_focus_interrupted(target_msg)
                except Exception:
                    pass
        return status

    def _run(self) -> None:
        try:
            while True:
                with self._cond:
                    while not self._closing and not self._failed:
                        if not self._pending:
                            self._cond.wait()
                            continue
                        slot, (_, msg) = min(self._pending.items(), key=lambda item: (-item[1][1].priority, item[1][0]))
                        del self._pending[slot]
                        if not self._valid(msg):
                            self._record('speech_discarded', key=msg.key, reason='expired_before_send')
                            continue
                        break
                    if self._closing or self._failed:
                        return
                    token = uuid.uuid4().hex
                    self._utterance_seq += 1
                    utterance_seq = self._utterance_seq
                    self._active_key = msg.key
                    self._active_msg = msg
                    self._active_seq = utterance_seq
                    now_mono = time.monotonic()
                    if self._is_focus(msg):
                        interrupt = True
                    elif msg.priority >= 100:
                        # True CRITICAL alerts (Spri.NOW) interrupt immediately, except back-to-back
                        # simultaneous critical alerts within 0.8s so neither clips the other.
                        interrupt = not (
                            self._last_spoken_priority >= 100
                            and (now_mono - self._last_spoken_mono) < self._CRITICAL_COALESCE_WINDOW_S
                        )
                    elif msg.priority >= 80:
                        # WARNING alerts (Spri.NEXT) interrupt stale UI focus chatter but queue
                        # behind non-focus flight warnings/guidance so consecutive alerts never clip.
                        interrupt = self._last_spoken_was_focus
                    elif self._is_hud_query(msg):
                        # Explicit Left Alt + hotkey queries feel snappy over UI focus or a prior
                        # hotkey query, while preserving recent WARNING/CRITICAL flight alerts.
                        recent_alert = (
                            self._last_spoken_priority >= 80
                            and (now_mono - self._last_spoken_mono) < self._ALERT_PROTECT_WINDOW_S
                        )
                        interrupt = (
                            self._last_spoken_was_focus
                            or (self._last_spoken_scope == self._HUD_QUERY_SCOPE and not recent_alert)
                        )
                    else:
                        interrupt = False
                    self._record('speech_submitting', key=msg.key, token=token,
                                 priority=msg.priority, interrupt=interrupt, user_heard=None)
                started_perf_ns = time.perf_counter_ns()
                started_at, started_ns = _event_time()
                cancelled_before_send = False
                cancelled_in_flight = False
                with self._backend_lock:
                    with self._cond:
                        cancelled_before_send = (
                            self._closing
                            or self._failed
                            or self._active_cancelled_seq == utterance_seq
                        )
                    if cancelled_before_send:
                        result = {
                            'outcome': 'cancelled',
                            'status_code': None,
                            'backend': getattr(self.backend, 'name', 'unknown'),
                            'interrupt': interrupt,
                            'user_heard': None,
                        }
                        ok = False
                        cleanup_verified = True
                    else:
                        if self.on_message_started is not None:
                            try:
                                self.on_message_started(msg)
                            except Exception:
                                pass
                        with self._cond:
                            self._record('speech_started', key=msg.key, token=token, user_heard=None,
                                         start_callback_entered_at=started_at,
                                         start_callback_entered_monotonic_ns=started_ns,
                                         start_callback_entered_perf_counter_ns=started_perf_ns)
                        try:
                            status_code = self.backend.speak(msg.text, interrupt=interrupt)
                            if status_code == 0:
                                skip_braille = False
                                stop_in_flight = False
                                cancel_reason: str | None = None
                                with self._cond:
                                    is_cancelled = (self._active_cancelled_seq == utterance_seq)
                                    skip_braille = is_cancelled or self._closing
                                    if (is_cancelled and not self._closing
                                            and self._active_cancel_stopped_seq != utterance_seq
                                            and ('focus', '') not in self._pending):
                                        stop_in_flight = True
                                        cancel_reason = self._active_cancel_reason or 'cancelled'
                                        self._active_cancel_stopped_seq = utterance_seq
                                if stop_in_flight:
                                    try:
                                        self.backend.stop()
                                        cancelled_in_flight = True
                                    except Exception:
                                        pass
                                    with self._cond:
                                        self._record('speech_cancelled', key=msg.key, reason=cancel_reason)
                                elif not skip_braille:
                                    self.backend.braille(msg.text)
                            result = {
                                'outcome': 'cancelled' if cancelled_in_flight else ('completed' if status_code == 0 else 'failed'),
                                'status_code': status_code,
                                'backend': getattr(self.backend, 'name', 'unknown'),
                                'interrupt': interrupt,
                                'user_heard': None,
                            }
                            ok = (status_code == 0) and not cancelled_in_flight
                            cleanup_verified = (status_code == 0) or cancelled_in_flight
                        except Exception as error:
                            result = {
                                'outcome': 'failed',
                                'status_code': None,
                                'error_type': type(error).__name__,
                                'backend': getattr(self.backend, 'name', 'unknown'),
                                'user_heard': None,
                            }
                            ok = False
                            cleanup_verified = False
                with self._cond:
                    if not cancelled_before_send and ok and self._active_cancelled_seq != utterance_seq:
                        is_focus_msg = self._is_focus(msg)
                        self._last_spoken_was_focus = is_focus_msg
                        self._last_spoken_focus_msg = msg if is_focus_msg else None
                        self._last_spoken_scope = msg.lease.scope if msg.lease is not None else None
                        self._last_spoken_priority = int(msg.priority)
                        self._last_spoken_mono = time.monotonic()
                    self._active_key = None
                    self._active_msg = None
                    self._active_seq = None
                    self._record('speech_finished', key=msg.key, token=token,
                                 result=result, cleanup_verified=cleanup_verified, user_heard=None)
                    if not ok and not cancelled_before_send and not cancelled_in_flight:
                        self._last_error = result.get('error_type') or 'speech_failed'
                    self._cond.notify_all()
                if self.on_message_finished is not None:
                    try:
                        self.on_message_finished(msg, result, cleanup_verified)
                    except Exception:
                        pass
                if cancelled_in_flight and self.on_focus_interrupted is not None:
                    try:
                        self.on_focus_interrupted(msg)
                    except Exception:
                        pass
        except Exception as error:
            with self._cond:
                self._failed = True
                self._last_error = 'speech_worker:' + type(error).__name__
                self._record('speech_worker_failed', error_type=type(error).__name__)
        finally:
            with self._cond:
                self._active_key = None
                self._active_msg = None
                self._active_seq = None
                self._cond.notify_all()

    def _status_locked(self) -> dict:
        worker_alive = self._worker.is_alive()
        complete = self._closing and not worker_alive and not self._pending
        return {
            'complete': complete,
            'accepting': not (self._closing or self._failed),
            'closing': self._closing,
            'pending': len(self._pending),
            'worker_alive': worker_alive,
            'recovery_required': self._failed or (self._closing and not complete),
            'active_key': self._active_key,
            'backend': getattr(self.backend, 'name', 'unknown'),
            'last_error': self._last_error,
            'lost_result_records': self._lost_results,
            'user_heard': None,
        }

    def status(self) -> dict:
        with self._cond:
            return self._status_locked()

    def drain_results(self) -> list[dict]:
        with self._cond:
            records = list(self._results)
            self._results.clear()
            return records

    def stop(self, timeout: float = 2.0) -> dict:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 <= timeout <= 10:
            raise ValueError('Speech stop timeout must be between zero and ten seconds')
        deadline = time.monotonic() + float(timeout)
        with self._cond:
            self._closing = True
            self._prune_locked()
            self._cond.notify_all()
        if threading.current_thread() is not self._worker:
            self._worker.join(timeout)
        remaining = max(0.0, deadline - time.monotonic())
        if self._backend_lock.acquire(timeout=remaining):
            try:
                self.backend.stop()
            except Exception:
                pass
            finally:
                self._backend_lock.release()
        return self.status()
