"""Output-only input epoch filter. This never grants observation authority.

No key names, characters, scan codes or other-application events are retained.
The transient VK set is used only to hold output until all observed keys are up.
"""
from dataclasses import dataclass
import threading
import time


@dataclass(frozen=True)
class _InputStamp:
    owner: object
    epoch: int
    started_ns: int


@dataclass(frozen=True)
class _UIInputStamp:
    owner: object
    foreground_epoch: int
    press_seq: int
    started_ns: int


_NON_FLIGHT_MODIFIER_VKS = frozenset({
    0x10, 0xA0, 0xA1,  # Shift (generic/L/R)
    0x11, 0xA2, 0xA3,  # Ctrl (NVDA speech silence & chords)
    0x12, 0xA4, 0xA5,  # Alt (Left Alt HUD hotkeys / Right Alt Hangul)
    0x14,              # CapsLock (NVDA modifier)
    0x2D,              # Insert (NVDA modifier)
    0x5B, 0x5C,        # Left/Right Windows keys
})
_CHORD_MODIFIER_VKS = frozenset({
    0x11, 0xA2, 0xA3,  # Ctrl
    0x12, 0xA4, 0xA5,  # Alt
    0x14,              # CapsLock
    0x2D,              # Insert
    0x5B, 0x5C,        # Win
})


class InputEpochGate:
    def __init__(self, context, owned_handle, *, clock_ns=time.perf_counter_ns):
        self.context, self.owned_handle = context, owned_handle
        self._clock = clock_ns
        self._lock = threading.Lock()
        self._epoch_changed = threading.Condition(self._lock)
        self.changed = threading.Event()
        self.keydown_changed = threading.Event()
        self._keydown_wake: threading.Event | None = None
        self._epoch = 0
        self._epoch_reason = 'unbound'
        self._foreground_epoch = 0
        self._keyboard_epoch = 0
        self._press_seq = 0
        self._keydown_press_seq = 0
        self._cutoff = self._last_time = -1
        self._cutoff_perf_counter_ns = None
        self._bound = self._foreground = self._neutral = False
        self._stopped = False
        self._error = None
        self._held = set()
        self._flight_held = set()
        self._last_flight_key_ns = -1
        self._onfoot_walk_vks: frozenset[int] = frozenset({0x57, 0x10, 0xA0, 0xA1})
        self._last_onfoot_steer_ns = -1

    def clock_ns(self) -> int:
        return self._clock()

    def _signal_epoch(self, reason, *, notify=True):
        self._epoch += 1
        self._epoch_reason = reason
        self._cutoff_perf_counter_ns = None
        if notify:
            self.changed.set()
            self._epoch_changed.notify_all()

    def _advance(self, reason, *, notify=True):
        self._signal_epoch(reason, notify=notify)
        try:
            value = self._clock()
        except BaseException:
            self._error = 'input_clock_failed'
            self._bound = False
            if not notify:
                self.changed.set()
                self._epoch_changed.notify_all()
            raise
        if type(value) is not int or value < 0 or value < self._last_time:
            self._error = 'input_clock_invalid'
            self._bound = False
            if not notify:
                self.changed.set()
                self._epoch_changed.notify_all()
            raise RuntimeError(self._error)
        self._last_time = self._cutoff = value
        self._cutoff_perf_counter_ns = (
            value if self._clock is time.perf_counter_ns else time.perf_counter_ns()
        )

    def bind(self):
        with self._lock:
            if self._stopped or self._error or self._bound:
                raise RuntimeError('input_cycle_not_bindable')
            self._advance('bound')
            self._bound = True

    def foreground(self, active, *, neutral=False):
        if type(active) is not bool or type(neutral) is not bool:
            raise TypeError('input_foreground_bool_required')
        with self._lock:
            if self._stopped or self._error or not self._bound:
                return
            if active != self._foreground:
                self._advance('foreground_gained' if active else 'foreground_lost')
                self._foreground_epoch = self._epoch
                self._foreground = active
                self._neutral = False
                self._held.clear()
                self._flight_held.clear()
            if active and neutral and not self._neutral:
                self._advance('neutral_armed')
                self._neutral = True
                self._held.clear()
                self._flight_held.clear()

    def event(self, vk, down):
        with self._lock:
            if self._stopped or self._error or not self._bound or not self._foreground:
                return
            if type(vk) is not int or not 1 <= vk <= 255 or type(down) is not bool:
                self._error = 'input_event_invalid'
                self._bound = False
                self._advance('input_failed')
                return
            already_held = down and vk in self._held
            if down and not already_held:
                self._press_seq += 1
            self._advance('keyboard_activity', notify=not already_held)  # repeats, injected events and every key-up count.
            self._keyboard_epoch = self._epoch
            if down:
                self._held.add(vk)
                if not already_held and vk not in _NON_FLIGHT_MODIFIER_VKS:
                    self._keydown_press_seq = self._press_seq
                    self.keydown_changed.set()
                    if self._keydown_wake is not None:
                        self._keydown_wake.set()
                if vk not in _NON_FLIGHT_MODIFIER_VKS and not (self._held & _CHORD_MODIFIER_VKS):
                    self._flight_held.add(vk)
                    self._last_flight_key_ns = self._last_time
                if vk not in self._onfoot_walk_vks:
                    self._last_onfoot_steer_ns = self._last_time
            else:
                self._held.discard(vk)
                if vk in self._flight_held:
                    self._flight_held.discard(vk)
                    self._last_flight_key_ns = self._last_time
                if vk not in self._onfoot_walk_vks:
                    self._last_onfoot_steer_ns = self._last_time
            # An unknown initial state is not repaired by a single key-up.
            # Only an independent foreground neutral sample can arm it.

    def release_held(self, vk):
        """Clear a held key whose KEY_UP was consumed by a modal key gate."""
        with self._lock:
            if self._stopped or self._error or not self._bound or not self._foreground:
                return
            if type(vk) is not int or not 1 <= vk <= 255:
                return
            if vk in self._held:
                self._advance('keyboard_activity')
                self._keyboard_epoch = self._epoch
                self._held.discard(vk)
                self._flight_held.discard(vk)
                if vk not in self._onfoot_walk_vks:
                    self._last_onfoot_steer_ns = self._last_time

    def arm_neutral(self, expected_epoch):
        # Commit the external neutral sample only if no callback/foreground
        # revocation intervened. A missing observed key-up is never repaired.
        with self._lock:
            if (type(expected_epoch) is not int or expected_epoch != self._epoch
                    or not self._bound or not self._foreground or self._neutral
                    or self._held or self._stopped or self._error):
                return False
            self._advance('neutral_armed')
            self._neutral = True
            return True

    def fail(self, reason):
        with self._lock:
            self._error = reason
            self._bound = False
            self._neutral = False
            self._held.clear()
            self._flight_held.clear()
            self._signal_epoch('input_failed')

    def stop(self):
        with self._lock:
            self._stopped = True
            self._bound = self._foreground = self._neutral = False
            self._held.clear()
            self._flight_held.clear()
            self._signal_epoch('stopped')

    def wait_for_epoch_change(self, epoch, timeout, *, cancelled, wake=None):
        # The speech-cancellation event has a separate consumer.
        with self._epoch_changed:
            self._epoch_changed.wait_for(
                lambda: self._epoch != epoch or cancelled.is_set() or (wake is not None and wake.is_set()),
                timeout,
            )

    def wait_until_observable(self, timeout, *, cancelled, wake=None):
        """Wait without waking on held-key auto-repeat until observable, terminal, cancelled, or woken."""
        with self._epoch_changed:
            self._epoch_changed.wait_for(
                lambda: (
                    self._ready()
                    or self._stopped
                    or self._error is not None
                    or cancelled.is_set()
                    or (wake is not None and wake.is_set())
                ),
                timeout,
            )

    def wait_until_foreground(self, timeout, *, cancelled, wake=None):
        """Wait until owned window is foreground (ignoring held keys), terminal, cancelled, or woken."""
        with self._epoch_changed:
            self._epoch_changed.wait_for(
                lambda: (
                    (self._bound and self._foreground and not self._stopped and self._error is None)
                    or self._stopped
                    or self._error is not None
                    or cancelled.is_set()
                    or (wake is not None and wake.is_set())
                ),
                timeout,
            )

    def set_keydown_wake(self, event: threading.Event | None) -> None:
        """Register an optional Event signaled immediately on fresh non-modifier keydown."""
        with self._lock:
            self._keydown_wake = event

    def wake_waiters(self):
        with self._epoch_changed:
            self._epoch_changed.notify_all()

    def _can_observe_ui_locked(self) -> bool:
        return (self._bound and self._foreground and self._neutral
                and not self._stopped and self._error is None)

    def can_observe_ui(self) -> bool:
        """True when active UI navigation may observe immediately (including on keydown / held scroll)."""
        with self._lock:
            return self._can_observe_ui_locked()

    def ui_press_epoch(self) -> tuple[int, int]:
        """Return (foreground_epoch, press_seq) that advances on fresh keydowns and foreground changes."""
        with self._lock:
            return self._foreground_epoch, self._press_seq

    def keydown_press_seq(self) -> int:
        """Return the ``press_seq`` of the most recent fresh non-modifier keydown."""
        with self._lock:
            return self._keydown_press_seq

    def ui_stamp(self, context, owned_handle, started_ns):
        """Stamp an active-UI read against fresh keydown/foreground state (never aborted by keyup)."""
        with self._lock:
            if (context is not self.context or owned_handle is not self.owned_handle
                    or type(started_ns) is not int or not self._can_observe_ui_locked()):
                return None
            return _UIInputStamp(self, self._foreground_epoch, self._press_seq, started_ns)

    def ui_current(self, stamp) -> bool:
        with self._lock:
            return (type(stamp) is _UIInputStamp and stamp.owner is self
                    and stamp.foreground_epoch == self._foreground_epoch
                    and stamp.press_seq == self._press_seq
                    and self._can_observe_ui_locked())

    def wait_for_ui_change(self, press_epoch: tuple[int, int], timeout: float, *, cancelled, wake=None) -> None:
        """Wait for fresh keydown, foreground change, stop/error, cancellation, or wake."""
        with self._epoch_changed:
            self._epoch_changed.wait_for(
                lambda: (
                    (self._foreground_epoch, self._press_seq) != press_epoch
                    or self._stopped
                    or self._error is not None
                    or cancelled.is_set()
                    or (wake is not None and wake.is_set())
                ),
                timeout,
            )

    def can_observe(self):
        with self._lock:
            return self._ready()

    def needs_neutral(self):
        """True only when foreground is active and neutral state has not been armed yet."""
        with self._lock:
            return (self._bound and self._foreground and not self._neutral
                    and not self._held and not self._stopped and self._error is None)

    def is_foreground_active(self):
        """True while the owned game window is foreground, even if flight keys are held."""
        with self._lock:
            return (self._bound and self._foreground
                    and not self._stopped and self._error is None)

    def human_input_state(self) -> tuple[bool, int]:
        """Return (keys_held, last_input_ns) for human keyboard events."""
        with self._lock:
            return bool(self._held), int(self._last_time)

    def flight_input_state(self) -> tuple[bool, int]:
        """Return (flight_keys_held, last_flight_key_ns), ignoring modifiers/NVDA/HUD chords and neutral-arm ticks."""
        with self._lock:
            return bool(self._flight_held), int(self._last_flight_key_ns)

    def set_onfoot_walk_vks(self, vks: frozenset[int]) -> None:
        """Configure verified forward-walk + sprint VK set ignored by on-foot magnetic yaw align."""
        cleaned = frozenset(int(vk) for vk in vks if type(vk) is int and 1 <= vk <= 255)
        with self._lock:
            self._onfoot_walk_vks = cleaned

    def onfoot_steer_input_state(self) -> tuple[bool, int]:
        """Return (non_walk_keys_held, last_non_walk_key_ns) for on-foot yaw fine-alignment."""
        with self._lock:
            other_held = bool(self._held - self._onfoot_walk_vks)
            return other_held, int(self._last_onfoot_steer_ns)

    def _ready(self):
        return (self._bound and self._foreground and self._neutral
                and not self._held and not self._stopped and self._error is None)

    def stamp(self, context, owned_handle, started_ns):
        with self._lock:
            if (context is not self.context or owned_handle is not self.owned_handle
                    or type(started_ns) is not int or not self._ready()
                    or started_ns <= self._cutoff):
                return None
            return _InputStamp(self, self._epoch, started_ns)

    def _current_locked(self, stamp):
        return (type(stamp) is _InputStamp and stamp.owner is self
                and type(stamp.epoch) is int and stamp.epoch == self._epoch
                and type(stamp.started_ns) is int and stamp.started_ns > self._cutoff
                and self._ready())

    def current(self, stamp):
        with self._lock:
            return self._current_locked(stamp)

    def foreground_only_since(self, epoch, stamp):
        """Test a fresh stamp without losing a key to a later foreground epoch."""
        with self._lock:
            return (type(epoch) is int and self._keyboard_epoch <= epoch < self._foreground_epoch
                    and self._current_locked(stamp))

    def status(self):
        with self._lock:
            return {'epoch': self._epoch, 'cutoff_ns': self._cutoff,
                'cutoff_perf_counter_ns': self._cutoff_perf_counter_ns,
                'epoch_reason': self._epoch_reason, 'foreground_epoch': self._foreground_epoch,
                'lifecycle_bound': self._bound, 'foreground': self._foreground,
                'neutral': self._neutral,
                'ready': self._ready(), 'keys_held': bool(self._held),
                'stopped': self._stopped, 'error': self._error}
