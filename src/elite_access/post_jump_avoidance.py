"""Automatic post-hyperspace open-space avoidance assist.

Right after a Hyperspace jump (FSDJump), Elite Dangerous spawns the ship nose-first
at the arrival star on the ecliptic plane. Without spamming per-body collision alerts,
this controller smoothly:
1. Cuts throttle immediately (`SetSpeedZero`) so the ship drops to 30 km/s.
2. Pulses `PitchUpButton` across ship-tier-calibrated segments to swing ~85-100 deg
   up above the star's exclusion zone and ecliptic plane.
3. Gently clears the arrival star's immediate gravity well / thermal corona at 50%
   throttle (`SetSpeed50`) for a short bounded window (default 2.4s, extending up to
   4.8s while scooping fuel or heat >= 60%), silently rolling/pitching away if
   `IMPACT` appears, then stops cleanly back at `SetSpeedZero`.

Safety & agency guarantees:
- Yields immediately and silently if any human key is held or pressed after maneuver start
  (never sends `SetSpeedZero` over the pilot's manual input).
- Never runs while docked, interdicted, in a panel (`GuiFocus != 0`), in the `/` dashboard,
  when unfocused, or while `Escape Vector` FSD charging is active.
- Uses `InputGuard` (`ED_SYNTHETIC_EXTRA_INFO`) so our own `WindowsInputObserver` ignores
  synthetic keys (preventing false speech cancellation or human-input corruption inside
  the mod). Note that NVDA's global keyboard hook does not inspect `ED_SYNTHETIC_EXTRA_INFO`
  and can still cancel queued speech on injected character keys when `handleInjectedKeys`
  is enabled, so `ProductWorker` defers the post-jump system overview until avoidance finishes.
- Hard duration caps prevent any ship class from over-pitching back toward the star or
  cruising indefinitely.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable

from .post_jump_avoidance_helpers import (
    ARRIVAL_DEDUP_WINDOW_S,
    CLEAR_MAX_S,
    CLEAR_MIN_S,
    CLEAR_POLL_S,
    DEFAULT_AVOIDANCE_KEYS,
    DETHROTTLE_SETTLE_S,
    DETHROTTLE_TAP_S,
    FRESH_HUD_MAX_AGE_S,
    FRESH_RADAR_MAX_AGE_S,
    HAZARD_STAR_EXTRA_PITCH_S,
    HEAT_SAFE_THRESHOLD_PCT,
    IMPACT_PITCH_S,
    IMPACT_ROLL_S,
    MAX_IMPACT_EVADES,
    MAX_MANEUVER_S,
    MAX_PITCH_BUDGET_S,
    NOT_SUPERCRUISE_DEBOUNCE_S,
    PITCH_PULSE_GAP_S,
    PITCH_PULSE_MAX_S,
    RADAR_EARLY_CLEAR_MIN_PITCH_S,
    RECENT_HEAT_EVENT_WINDOW_S,
    SETTLE_WAIT_S,
    SUPERCRUISE_GRACE_S,
    THROTTLE_ZERO_EPSILON,
    _HEAVY_SHIPS,
    _MEDIUM_SHIPS,
    _NIMBLE_SHIPS,
    is_hazardous_arrival_star,
    is_wide_exclusion_star,
    parse_heat_percent,
    resolve_avoidance_keys,
    resolve_pitch_budget_s,
)

_UNSET = object()
FLAGS_ZERO_EXIT_DEBOUNCE_S = 0.8
REAR_STAR_SKIP_TURN_MAX_UZ = -0.35
VALID_POST_JUMP_BEHAVIORS: tuple[str, ...] = ('off', 'dethrottle_only', 'dethrottle_and_turn')


def normalize_post_jump_behavior(
    behavior: Any,
    *,
    enabled: bool = True,
    seamless_dethrottle_only: bool = False,
) -> str:
    if isinstance(behavior, str):
        norm = behavior.strip().casefold()
        if norm in VALID_POST_JUMP_BEHAVIORS:
            return norm
    if not enabled:
        return 'off'
    return 'dethrottle_only' if seamless_dethrottle_only else 'dethrottle_and_turn'


class PostJumpAvoidanceAssist:
    """Background post-hyperspace dethrottle + smooth open-space pull-away controller."""

    _ACTIVE_PHASES = frozenset({'dethrottle', 'pitch_away', 'clear_space', 'settling'})

    def __init__(
        self,
        *,
        key_sender: Callable[[str, tuple[str, ...], float], bool],
        human_input_probe: Callable[[], tuple[bool, int]] | None = None,
        on_complete: Callable[[str], None] | None = None,
        on_abort: Callable[[str, dict[str, Any]], None] | None = None,
        bindings: dict | None = None,
        enabled: bool = True,
        seamless_dethrottle_only: bool = False,
        behavior: str | None = None,
        clock_ns: Callable[[], int] = time.perf_counter_ns,
    ) -> None:
        self._key_sender = key_sender
        self._human_input_probe = human_input_probe
        self._on_complete = on_complete
        self._on_abort = on_abort
        self._keys = resolve_avoidance_keys(bindings)
        self._clock_ns = clock_ns

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        eff_behavior = normalize_post_jump_behavior(
            behavior,
            enabled=bool(enabled),
            seamless_dethrottle_only=bool(seamless_dethrottle_only),
        )
        self._behavior = eff_behavior
        self._enabled = (eff_behavior != 'off')
        self._seamless_dethrottle_only = (eff_behavior == 'dethrottle_only')
        self._phase = 'idle'
        self._run_gen = 0

        self._docked = False
        self._supercruise = False
        self._fsd_jump = False
        self._not_supercruise_since_s: float | None = None
        self._flags_zero = False
        self._flags_zero_since_s: float | None = None
        self._journal_fsd_jump_corroborated = False
        self._scooping_fuel = False
        self._overheating = False
        self._interdicted = False
        self._gui_focus: int | None = 0
        self._dashboard_open = False
        self._foreground = True
        self._escape_vector_active = False
        self._ship_name: str | None = None

        self._star_class: str | None = None
        self._transit_started_s: float | None = None
        self._last_arrival_s: float | None = None
        self._maneuver_start_ns = 0
        self._maneuver_start_s = 0.0
        self._phase_wait_until_s = 0.0
        self._dethrottle_sent = False
        self._dethrottle_retried = False
        self._pitch_accum_s = 0.0
        self._pitch_budget_s = 2.20
        self._clear_started_s: float | None = None
        self._clear_throttle_sent = False
        self._settle_retried = False
        self._impact_evade_count = 0
        self._last_impact_hud_ns = 0
        self._last_reason: str | None = None
        self._completed_count = 0

        self._latest_hud = None
        self._latest_hud_ns = 0
        self._last_heat_event_ns = 0
        self._star_hazard_present = False
        self._star_behind_safe: bool | None = None
        self._star_clear_of_nose: bool | None = None
        self._star_uz: float | None = None
        self._latest_radar_ns = 0

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def active(self) -> bool:
        with self._lock:
            return self._phase in self._ACTIVE_PHASES

    def set_bindings(self, bindings: dict | None) -> None:
        with self._lock:
            self._keys = resolve_avoidance_keys(bindings)

    def set_ship_name(self, ship_name: str | None) -> None:
        with self._lock:
            if isinstance(ship_name, str) and ship_name.strip():
                self._ship_name = ship_name.strip()

    def set_enabled(self, enabled: bool) -> bool:
        abort_spec = None
        with self._cond:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._behavior = 'off'
                if self._phase != 'idle':
                    abort_spec = self._abort_locked('disabled')
            elif self._behavior == 'off':
                self._behavior = 'dethrottle_only' if self._seamless_dethrottle_only else 'dethrottle_and_turn'
            self._cond.notify_all()
            result = self._enabled
        self._emit_abort(abort_spec)
        return result

    @property
    def behavior(self) -> str:
        with self._lock:
            return self._behavior

    def set_behavior(self, behavior: str) -> str:
        norm = normalize_post_jump_behavior(
            behavior,
            enabled=True,
            seamless_dethrottle_only=self._seamless_dethrottle_only,
        )
        abort_spec = None
        with self._cond:
            self._behavior = norm
            self._enabled = (norm != 'off')
            if norm != 'off':
                self._seamless_dethrottle_only = (norm == 'dethrottle_only')
            elif self._phase != 'idle':
                abort_spec = self._abort_locked('disabled')
            self._cond.notify_all()
            result = self._behavior
        self._emit_abort(abort_spec)
        return result

    @property
    def seamless_dethrottle_only(self) -> bool:
        with self._lock:
            return self._seamless_dethrottle_only

    def set_seamless_dethrottle_only(self, enabled: bool) -> bool:
        with self._cond:
            self._seamless_dethrottle_only = bool(enabled)
            if self._enabled:
                self._behavior = 'dethrottle_only' if self._seamless_dethrottle_only else 'dethrottle_and_turn'
            self._cond.notify_all()
            return self._seamless_dethrottle_only

    def toggle(self) -> bool:
        with self._cond:
            target = not self._enabled
        return self.set_enabled(target)

    def _ensure_thread_locked(self) -> None:
        if self._phase in self._ACTIVE_PHASES and (self._thread is None or not self._thread.is_alive()):
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name='elite-post-jump-avoidance', daemon=True,
            )
            self._thread.start()

    def _abort_locked(self, reason: str):
        prev_phase = self._phase
        was_active = prev_phase in self._ACTIVE_PHASES
        info = {
            'phase': prev_phase,
            'pitch_accum_s': self._pitch_accum_s,
            'pitch_budget_s': self._pitch_budget_s,
            'impact_evade_count': self._impact_evade_count,
            'star_class': self._star_class,
        }
        self._phase = 'idle'
        self._run_gen += 1
        self._last_reason = reason
        self._phase_wait_until_s = 0.0
        self._cond.notify_all()
        if was_active and self._on_abort is not None:
            return (self._on_abort, reason, info)
        return None

    @staticmethod
    def _emit_abort(abort_spec) -> None:
        if abort_spec is None:
            return
        cb, reason, info = abort_spec
        try:
            cb(reason, info)
        except Exception:
            pass

    def on_hyperspace_start(self, *, star_class: str | None = None) -> None:
        with self._cond:
            if not self._enabled or self._stop.is_set():
                return
            now_s = self._clock_ns() / 1_000_000_000.0
            already_transit = (self._phase == 'transit')
            self._phase = 'transit'
            self._run_gen += 1
            if isinstance(star_class, str) and star_class.strip():
                self._star_class = star_class.strip()
            elif not already_transit:
                self._star_class = None
            self._transit_started_s = now_s
            self._last_arrival_s = None
            self._journal_fsd_jump_corroborated = False
            self._flags_zero = False
            self._flags_zero_since_s = None
            self._star_uz = None
            self._last_reason = None
            self._cond.notify_all()

    def on_journal_fsd_jump(
        self,
        *,
        star_class: str | None = None,
        ts_mono: float | None = None,
    ) -> None:
        """Corroborate hyperspace arrival from Journal ``FSDJump``."""
        with self._cond:
            self._journal_fsd_jump_corroborated = True
            if isinstance(star_class, str) and star_class.strip():
                self._star_class = star_class.strip()
            self._cond.notify_all()

    def on_hyperspace_arrival(
        self,
        *,
        star_class: str | None = None,
        ship_name: str | None = None,
        journal_corroborated: bool | None = None,
    ) -> bool:
        with self._cond:
            if not self._enabled or self._stop.is_set():
                return False
            if isinstance(ship_name, str) and ship_name.strip():
                self._ship_name = ship_name.strip()
            if isinstance(star_class, str) and star_class.strip():
                self._star_class = star_class.strip()
            if journal_corroborated is True:
                self._journal_fsd_jump_corroborated = True
            now_ns = self._clock_ns()
            now_s = now_ns / 1_000_000_000.0
            if self._phase in self._ACTIVE_PHASES:
                return False
            if self._last_arrival_s is not None and (now_s - self._last_arrival_s) < ARRIVAL_DEDUP_WINDOW_S:
                return False
            if (self._docked or self._interdicted or self._dashboard_open
                    or not self._foreground or self._gui_focus not in (None, 0)
                    or self._escape_vector_active):
                self._phase = 'idle'
                self._last_reason = 'context_ineligible'
                return False
            self._last_arrival_s = now_s
            self._maneuver_start_ns = now_ns
            self._maneuver_start_s = now_s
            self._phase = 'dethrottle'
            self._run_gen += 1
            self._phase_wait_until_s = 0.0
            self._dethrottle_sent = False
            self._dethrottle_retried = False
            self._pitch_accum_s = 0.0
            self._pitch_budget_s = resolve_pitch_budget_s(self._ship_name, star_class=self._star_class)
            self._clear_started_s = None
            self._clear_throttle_sent = False
            self._settle_retried = False
            self._impact_evade_count = 0
            self._last_impact_hud_ns = 0
            self._not_supercruise_since_s = None
            self._flags_zero = False
            self._flags_zero_since_s = None
            self._last_reason = None
            self._ensure_thread_locked()
            self._cond.notify_all()
            return True

    def on_supercruise_exit(self) -> None:
        abort_spec = None
        with self._cond:
            if self._phase != 'idle':
                abort_spec = self._abort_locked('supercruise_exit')
        self._emit_abort(abort_spec)

    def reset(self) -> None:
        """Silently abort any active avoidance and reset cross-session flight/context state."""
        with self._cond:
            self._phase = 'idle'
            self._run_gen += 1
            self._phase_wait_until_s = 0.0
            self._star_class = None
            self._transit_started_s = None
            self._last_arrival_s = None
            self._not_supercruise_since_s = None
            self._maneuver_start_ns = 0
            self._maneuver_start_s = 0.0
            self._dethrottle_sent = False
            self._dethrottle_retried = False
            self._pitch_accum_s = 0.0
            self._clear_started_s = None
            self._clear_throttle_sent = False
            self._settle_retried = False
            self._impact_evade_count = 0
            self._last_impact_hud_ns = 0
            self._last_heat_event_ns = 0
            self._latest_hud = None
            self._latest_hud_ns = 0
            self._star_hazard_present = False
            self._star_behind_safe = None
            self._star_clear_of_nose = None
            self._star_uz = None
            self._latest_radar_ns = 0
            self._last_reason = 'session_reset'

            self._supercruise = False
            self._fsd_jump = False
            self._flags_zero = False
            self._flags_zero_since_s = None
            self._journal_fsd_jump_corroborated = False
            self._docked = False
            self._scooping_fuel = False
            self._overheating = False
            self._interdicted = False
            self._escape_vector_active = False
            self._gui_focus = None
            self._cond.notify_all()

    def update_context(
        self,
        *,
        docked: bool | None = None,
        supercruise: bool | None = None,
        fsd_jump: bool | None = None,
        flags: int | None = None,
        journal_fsd_jump: bool | None = None,
        scooping_fuel: bool | None = None,
        overheating: bool | None = None,
        interdicted: bool | None = None,
        gui_focus: Any = _UNSET,
        dashboard_open: bool | None = None,
        foreground: bool | None = None,
        escape_vector_active: bool | None = None,
    ) -> None:
        abort_spec = None
        with self._cond:
            now_s = self._clock_ns() / 1_000_000_000.0
            if flags is not None:
                is_zero = (type(flags) is int and flags == 0)
                self._flags_zero = is_zero
                if is_zero:
                    if self._flags_zero_since_s is None:
                        self._flags_zero_since_s = now_s
                else:
                    self._flags_zero_since_s = None
            if journal_fsd_jump is True:
                self._journal_fsd_jump_corroborated = True
            if docked is not None:
                self._docked = bool(docked)
            if supercruise is not None:
                sc_val = bool(supercruise)
                self._supercruise = sc_val
                if sc_val:
                    self._not_supercruise_since_s = None
                elif self._not_supercruise_since_s is None:
                    self._not_supercruise_since_s = now_s
            if fsd_jump is not None:
                self._fsd_jump = bool(fsd_jump)
            if scooping_fuel is not None:
                self._scooping_fuel = bool(scooping_fuel)
            if overheating is not None:
                self._overheating = bool(overheating)
            if interdicted is not None:
                self._interdicted = bool(interdicted)
            if gui_focus is not _UNSET:
                self._gui_focus = gui_focus
            if dashboard_open is not None:
                self._dashboard_open = bool(dashboard_open)
            if foreground is not None:
                self._foreground = bool(foreground)
            if escape_vector_active is not None:
                self._escape_vector_active = bool(escape_vector_active)
            if self._phase in self._ACTIVE_PHASES:
                abort_reason = self._context_abort_reason_locked(now_s)
                if abort_reason is not None:
                    abort_spec = self._abort_locked(abort_reason)
            self._cond.notify_all()
        self._emit_abort(abort_spec)

    def update_hud(self, snapshot) -> None:
        with self._cond:
            self._latest_hud = snapshot
            self._latest_hud_ns = self._clock_ns()
            self._cond.notify_all()

    def on_heat_event(self) -> None:
        """Record a Journal HeatWarning/HeatDamage event so avoidance never falsely reports clear."""
        with self._cond:
            self._last_heat_event_ns = self._clock_ns()
            self._cond.notify_all()

    def update_radar(self, radar_snap) -> None:
        """Update live 3D radar primary star position (hazard & behind-ship safety)."""
        with self._cond:
            self._latest_radar_ns = self._clock_ns()
            visible = bool(radar_snap is not None and getattr(radar_snap, 'visible', False))
            body = getattr(radar_snap, 'primary_body', None) if visible else None
            if body is None:
                self._star_hazard_present = False
                self._star_behind_safe = None
                self._star_clear_of_nose = None
                self._star_uz = None
            else:
                self._star_hazard_present = bool(getattr(body, 'is_hazard', False))
                self._star_behind_safe = bool(getattr(body, 'behind_safe', False))
                self._star_clear_of_nose = bool(getattr(body, 'clear_of_nose', self._star_behind_safe))
                bx = getattr(body, 'x', None)
                by = getattr(body, 'y', None)
                bz = getattr(body, 'z', None)
                if (
                    not isinstance(bx, bool) and isinstance(bx, (int, float))
                    and not isinstance(by, bool) and isinstance(by, (int, float))
                    and not isinstance(bz, bool) and isinstance(bz, (int, float))
                ):
                    bdist = math.sqrt(float(bx) ** 2 + float(by) ** 2 + float(bz) ** 2)
                    self._star_uz = (float(bz) / bdist) if (math.isfinite(bdist) and bdist > 1e-5) else None
                else:
                    self._star_uz = None
            self._cond.notify_all()

    def _is_thermal_or_star_unsafe_locked(self, now_ns: int, hud) -> bool:
        """Return True when the ship is still overheating/hot or facing a hazard star."""
        heat_pct = parse_heat_percent(getattr(hud, 'heat_text', None)) if hud is not None else None
        if self._overheating:
            return True
        if heat_pct is not None:
            if heat_pct >= HEAT_SAFE_THRESHOLD_PCT:
                return True
        elif self._last_heat_event_ns > 0 and (now_ns - self._last_heat_event_ns) <= int(RECENT_HEAT_EVENT_WINDOW_S * 1_000_000_000):
            # Journal reported HeatWarning/HeatDamage recently and HUD has not confirmed cooling below 60%.
            return True
        radar_fresh = (
            self._latest_radar_ns > 0
            and (now_ns - self._latest_radar_ns) <= int(FRESH_RADAR_MAX_AGE_S * 1_000_000_000)
        )
        if radar_fresh and self._star_hazard_present and self._star_behind_safe is False:
            return True
        return False

    def _context_abort_reason_locked(self, now_s: float) -> str | None:
        if not self._enabled or self._stop.is_set():
            return 'disabled'
        if self._docked:
            return 'docked'
        if self._interdicted:
            return 'interdicted'
        if self._escape_vector_active:
            return 'escape_vector_priority'
        if self._dashboard_open:
            return 'dashboard_open'
        flags_zero_holding = bool(
            self._flags_zero
            and self._flags_zero_since_s is not None
            and (now_s - self._flags_zero_since_s) < FLAGS_ZERO_EXIT_DEBOUNCE_S
        )
        if not self._foreground and not flags_zero_holding:
            return 'not_foreground'
        if self._gui_focus not in (None, 0):
            return 'panel_open'
        exit_debounce_s = max(NOT_SUPERCRUISE_DEBOUNCE_S, FLAGS_ZERO_EXIT_DEBOUNCE_S)
        if not self._supercruise and not flags_zero_holding and (now_s - self._maneuver_start_s) >= SUPERCRUISE_GRACE_S:
            # Debounce transient Status.json Flags=0x0 / supercruise=False for 0.8s;
            # genuine SupercruiseExit journal events abort immediately via on_supercruise_exit().
            if self._not_supercruise_since_s is None:
                self._not_supercruise_since_s = now_s
            if (now_s - self._not_supercruise_since_s) >= exit_debounce_s:
                return 'not_supercruise'
        return None

    def _fresh_hud_locked(self, now_ns: int):
        if self._latest_hud is None:
            return None
        if (now_ns - self._latest_hud_ns) > int(FRESH_HUD_MAX_AGE_S * 1_000_000_000):
            return None
        return self._latest_hud

    def step_once(self) -> tuple[str, float] | None:
        """Advance the post-jump avoidance state machine by at most one action."""
        actions_to_send: list[tuple[str, str, tuple[str, ...], float]] = []
        complete_outcome: str | None = None
        complete_cb = None
        abort_spec = None
        post_action: str | None = None
        run_gen = 0

        with self._lock:
            if self._phase not in self._ACTIVE_PHASES:
                return None
            now_ns = self._clock_ns()
            now_s = now_ns / 1_000_000_000.0

            abort_reason = self._context_abort_reason_locked(now_s)
            if abort_reason is not None:
                abort_spec = self._abort_locked(abort_reason)
            elif self._human_input_probe is not None:
                keys_held, last_human_ns = self._human_input_probe()
                if keys_held or (last_human_ns > self._maneuver_start_ns):
                    abort_spec = self._abort_locked('human_override')

            if abort_spec is None and (now_s - self._maneuver_start_s) >= MAX_MANEUVER_S:
                # Never leave the ship cruising at 50% if hard timeout hits during clear_space.
                if self._phase == 'clear_space' and self._clear_throttle_sent and self._keys['stop_speed'] is not None:
                    k, mods = self._keys['stop_speed']
                    actions_to_send.append(('stop_speed', k, mods, DETHROTTLE_TAP_S))
                    post_action = 'timeout_complete'
                    run_gen = self._run_gen
                elif self._phase == 'settling':
                    hud_now = self._fresh_hud_locked(now_ns)
                    unsafe = self._is_thermal_or_star_unsafe_locked(now_ns, hud_now)
                    outcome = 'thermal_warning' if unsafe else 'cleared'
                    self._phase = 'idle'
                    self._last_reason = outcome
                    self._completed_count += 1
                    complete_outcome = outcome
                    complete_cb = self._on_complete
                else:
                    abort_spec = self._abort_locked('timeout')
            elif abort_spec is not None:
                pass
            elif now_s < self._phase_wait_until_s:
                return None
            else:
                hud = self._fresh_hud_locked(now_ns)
                run_gen = self._run_gen

                if self._phase == 'dethrottle':
                    if not self._dethrottle_sent:
                        k, mods = self._keys['stop_speed']
                        actions_to_send.append(('stop_speed', k, mods, DETHROTTLE_TAP_S))
                        post_action = 'dethrottle_first'
                    else:
                        thr = getattr(hud, 'throttle_desired', None) if hud is not None else None
                        thr_valid = not isinstance(thr, bool) and isinstance(thr, (int, float)) and math.isfinite(thr)
                        if self._seamless_dethrottle_only:
                            # Wait for witchspace tunnel exit (FsdJump=False, Supercruise=True) BEFORE
                            # spending the confirmation SetSpeedZero retry so ship controls are unlocked.
                            if (self._fsd_jump or not self._supercruise) and (now_s - self._maneuver_start_s) < SUPERCRUISE_GRACE_S:
                                return None
                            hud_zero_ok = thr_valid and float(thr) <= THROTTLE_ZERO_EPSILON
                            if not self._dethrottle_retried and (not hud_zero_ok or (now_s - self._maneuver_start_s) >= 0.8):
                                k, mods = self._keys['stop_speed']
                                actions_to_send.append(('stop_speed', k, mods, DETHROTTLE_TAP_S))
                                post_action = 'dethrottle_retry'
                            else:
                                self._phase = 'idle'
                                self._last_reason = 'seamless_ready'
                                self._completed_count += 1
                                complete_outcome = 'seamless_ready'
                                complete_cb = self._on_complete
                        elif thr_valid and float(thr) > THROTTLE_ZERO_EPSILON and not self._dethrottle_retried:
                            k, mods = self._keys['stop_speed']
                            actions_to_send.append(('stop_speed', k, mods, DETHROTTLE_TAP_S))
                            post_action = 'dethrottle_retry'
                        elif self._keys['pitch_up'] is not None:
                            # Wait for witchspace exit animation (FsdJump=False, Supercruise=True)
                            # before burning PitchUp budget while ship controls are locked.
                            if (self._fsd_jump or not self._supercruise) and (now_s - self._maneuver_start_s) < SUPERCRUISE_GRACE_S:
                                return None
                            radar_fresh_d = (
                                self._latest_radar_ns > 0
                                and (now_ns - self._latest_radar_ns) <= int(FRESH_RADAR_MAX_AGE_S * 1_000_000_000)
                            )
                            if (
                                radar_fresh_d
                                and self._star_uz is not None
                                and self._star_uz <= REAR_STAR_SKIP_TURN_MAX_UZ
                            ):
                                # Star is already behind (uz <= -0.35): skip arrival pitch turn!
                                unsafe_rear = self._is_thermal_or_star_unsafe_locked(now_ns, hud)
                                if unsafe_rear and self._keys['cruise_speed'] is not None:
                                    k, mods = self._keys['cruise_speed']
                                    actions_to_send.append(('cruise_speed', k, mods, DETHROTTLE_TAP_S))
                                    post_action = 'enter_clear_space'
                                else:
                                    self._phase = 'idle'
                                    self._last_reason = 'cleared'
                                    self._completed_count += 1
                                    complete_outcome = 'cleared'
                                    complete_cb = self._on_complete
                            else:
                                self._phase = 'pitch_away'
                                self._phase_wait_until_s = 0.0
                        else:
                            self._phase = 'idle'
                            self._last_reason = 'dethrottle_only'
                            self._completed_count += 1
                            complete_outcome = 'dethrottle_only'
                            complete_cb = self._on_complete

                if not actions_to_send and complete_outcome is None and self._phase == 'pitch_away':
                    radar_fresh_p = (
                        self._latest_radar_ns > 0
                        and (now_ns - self._latest_radar_ns) <= int(FRESH_RADAR_MAX_AGE_S * 1_000_000_000)
                    )
                    rem = self._pitch_budget_s - self._pitch_accum_s
                    # Closed-loop 3D radar pitch guard:
                    # 1) If star is already confirmed behind after >=1.2s pitch, proceed to clear_space.
                    # 2) If budget finished but star is STILL in front of the nose, extend up to MAX_PITCH_BUDGET_S.
                    if radar_fresh_p and self._star_behind_safe is True and self._pitch_accum_s >= RADAR_EARLY_CLEAR_MIN_PITCH_S:
                        rem = 0.0
                    elif rem <= 0.02 and radar_fresh_p and self._star_clear_of_nose is False and self._pitch_accum_s < MAX_PITCH_BUDGET_S - 0.05:
                        self._pitch_budget_s = round(min(MAX_PITCH_BUDGET_S, self._pitch_accum_s + PITCH_PULSE_MAX_S), 3)
                        rem = self._pitch_budget_s - self._pitch_accum_s
                    if rem <= 0.02:
                        if self._keys['cruise_speed'] is not None:
                            k, mods = self._keys['cruise_speed']
                            actions_to_send.append(('cruise_speed', k, mods, DETHROTTLE_TAP_S))
                            post_action = 'enter_clear_space'
                        else:
                            self._phase = 'idle'
                            self._last_reason = 'pitched_clear'
                            self._completed_count += 1
                            complete_outcome = 'pitched_clear'
                            complete_cb = self._on_complete
                    else:
                        dur = round(min(PITCH_PULSE_MAX_S, rem), 3)
                        k, mods = self._keys['pitch_up']
                        actions_to_send.append(('pitch_up', k, mods, dur))
                        post_action = 'pitch_step'

                elif not actions_to_send and complete_outcome is None and self._phase == 'clear_space':
                    elapsed = 0.0 if self._clear_started_s is None else (now_s - self._clear_started_s)
                    align_up = ((getattr(hud, 'cruise_alignment', None) or '').strip().upper()
                                if hud is not None else '')
                    has_new_impact = (
                        'IMPACT' in align_up
                        and self._latest_hud_ns > 0
                        and self._latest_hud_ns != self._last_impact_hud_ns
                    )
                    radar_fresh = (
                        self._latest_radar_ns > 0
                        and (now_ns - self._latest_radar_ns) <= int(FRESH_RADAR_MAX_AGE_S * 1_000_000_000)
                    )
                    radar_front_hazard = (
                        radar_fresh
                        and self._star_hazard_present
                        and self._star_behind_safe is False
                        and elapsed >= 1.2
                    )
                    if (has_new_impact or radar_front_hazard) and self._impact_evade_count < MAX_IMPACT_EVADES:
                        if has_new_impact:
                            self._last_impact_hud_ns = self._latest_hud_ns
                        sk, smods = self._keys['stop_speed']
                        actions_to_send.append(('stop_speed', sk, smods, DETHROTTLE_TAP_S))
                        if self._keys['roll_right'] is not None:
                            rk, rmods = self._keys['roll_right']
                            actions_to_send.append(('roll_right', rk, rmods, IMPACT_ROLL_S))
                        if self._keys['pitch_up'] is not None:
                            pk, pmods = self._keys['pitch_up']
                            actions_to_send.append(('pitch_up', pk, pmods, IMPACT_PITCH_S))
                        if self._keys['cruise_speed'] is not None:
                            ck, cmods = self._keys['cruise_speed']
                            actions_to_send.append(('cruise_speed', ck, cmods, DETHROTTLE_TAP_S))
                        post_action = 'impact_evade'
                    else:
                        thermal_hot = (
                            self._scooping_fuel
                            or self._is_thermal_or_star_unsafe_locked(now_ns, hud)
                        )
                        if elapsed >= CLEAR_MAX_S or (elapsed >= CLEAR_MIN_S and not thermal_hot):
                            k, mods = self._keys['stop_speed']
                            actions_to_send.append(('stop_speed', k, mods, DETHROTTLE_TAP_S))
                            post_action = 'enter_settling'

                elif not actions_to_send and complete_outcome is None and self._phase == 'settling':
                    thr = getattr(hud, 'throttle_desired', None) if hud is not None else None
                    if isinstance(thr, (int, float)) and thr > THROTTLE_ZERO_EPSILON and not self._settle_retried:
                        k, mods = self._keys['stop_speed']
                        actions_to_send.append(('stop_speed', k, mods, DETHROTTLE_TAP_S))
                        post_action = 'settle_retry'
                    else:
                        unsafe = self._is_thermal_or_star_unsafe_locked(now_ns, hud)
                        outcome = 'thermal_warning' if unsafe else 'cleared'
                        self._phase = 'idle'
                        self._last_reason = outcome
                        self._completed_count += 1
                        complete_outcome = outcome
                        complete_cb = self._on_complete

        if abort_spec is not None:
            self._emit_abort(abort_spec)
            return None

        if complete_outcome is not None:
            if complete_cb is not None:
                try:
                    complete_cb(complete_outcome)
                except Exception:
                    pass
            return None

        if not actions_to_send:
            return None

        last_sent: tuple[str, float] | None = None
        for idx, (label, key, mods, dur) in enumerate(actions_to_send):
            if idx > 0 and self._human_input_probe is not None:
                keys_held, last_human_ns = self._human_input_probe()
                mid_abort = None
                should_stop = False
                with self._lock:
                    if self._run_gen != run_gen or self._stop.is_set():
                        should_stop = True
                    elif keys_held or last_human_ns > self._maneuver_start_ns:
                        mid_abort = self._abort_locked('human_override')
                        should_stop = True
                self._emit_abort(mid_abort)
                if should_stop:
                    return None
            else:
                with self._lock:
                    if self._run_gen != run_gen or self._stop.is_set():
                        return None
            sent = False
            try:
                sent = bool(self._key_sender(key, mods, dur))
            except Exception:
                sent = False
            if not sent:
                fail_abort = None
                with self._lock:
                    if self._run_gen == run_gen:
                        fail_abort = self._abort_locked('key_send_failed')
                self._emit_abort(fail_abort)
                return None
            last_sent = (label, dur)

        cb_after = None
        cb_outcome = None
        with self._lock:
            if self._run_gen != run_gen or self._stop.is_set():
                return last_sent
            after_s = self._clock_ns() / 1_000_000_000.0
            if post_action == 'dethrottle_first':
                self._dethrottle_sent = True
                self._phase_wait_until_s = after_s + DETHROTTLE_SETTLE_S
            elif post_action == 'dethrottle_retry':
                self._dethrottle_retried = True
                self._phase_wait_until_s = after_s + DETHROTTLE_SETTLE_S
            elif post_action == 'pitch_step':
                self._pitch_accum_s = round(self._pitch_accum_s + last_sent[1], 3)
                self._phase_wait_until_s = after_s + PITCH_PULSE_GAP_S
            elif post_action == 'enter_clear_space':
                self._phase = 'clear_space'
                self._clear_throttle_sent = True
                self._clear_started_s = after_s
                self._phase_wait_until_s = after_s + CLEAR_POLL_S
            elif post_action == 'impact_evade':
                self._impact_evade_count += 1
                self._phase_wait_until_s = after_s + CLEAR_POLL_S
            elif post_action == 'enter_settling':
                self._phase = 'settling'
                self._phase_wait_until_s = after_s + SETTLE_WAIT_S
            elif post_action == 'settle_retry':
                self._settle_retried = True
                self._phase_wait_until_s = after_s + SETTLE_WAIT_S
            elif post_action == 'timeout_complete':
                self._phase = 'idle'
                self._last_reason = 'timeout_stopped'
                self._completed_count += 1
                cb_outcome = 'timeout_stopped'
                cb_after = self._on_complete

        if cb_after is not None and cb_outcome is not None:
            try:
                cb_after(cb_outcome)
            except Exception:
                pass
        return last_sent

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop.is_set() and self._phase not in self._ACTIVE_PHASES:
                    self._cond.wait()
                if self._stop.is_set():
                    return
            self.step_once()
            with self._cond:
                if self._stop.is_set():
                    return
                if self._phase in self._ACTIVE_PHASES:
                    now_s = self._clock_ns() / 1_000_000_000.0
                    wait_s = max(0.04, min(0.15, self._phase_wait_until_s - now_s)) if self._phase_wait_until_s > now_s else 0.05
                    self._cond.wait(wait_s)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                'enabled': self._enabled,
                'behavior': self._behavior,
                'seamless_dethrottle_only': self._seamless_dethrottle_only,
                'journal_corroborated': self._journal_fsd_jump_corroborated,
                'active': self._phase in self._ACTIVE_PHASES,
                'phase': self._phase,
                'ship_name': self._ship_name,
                'star_class': self._star_class,
                'pitch_budget_s': self._pitch_budget_s,
                'pitch_accum_s': self._pitch_accum_s,
                'impact_evade_count': self._impact_evade_count,
                'completed_count': self._completed_count,
                'last_reason': self._last_reason,
            }

    def close(self) -> None:
        with self._cond:
            self._phase = 'idle'
            self._run_gen += 1
            self._stop.set()
            self._cond.notify_all()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(0.5)
