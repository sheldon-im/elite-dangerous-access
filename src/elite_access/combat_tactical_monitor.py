"""Stateful Phase 2A tactical combat monitor (rear-crossing cues, target vitals, and 5 manual enhancements).

Produces concise, strictly debounced bilingual ``(text, priority, key)`` alerts plus
instant Layer 4 SFX keys (``lock_acquired``, ``lock_lost``, ``hit_confirm``,
``target_shield_down``, ``target_destroyed``).

Implements all 5 combat-manual / key-binding-v2 enhancements:
1. SCB golden-time pre-warning (own shields up & <= 35% -> dynamic SCB + Heat Sink keys).
2. Explicit combat withdrawal threshold alert (shields down + hull <= 60%, critical
   module damage to Thrusters/FSD/Canopy, or heat > 100%).
3. Low-frequency Pips (SYS/ENG/WEP) tactical coaching using ``Status.json`` half-pips
   with strict cooldowns and automatic suppression in ``quiet`` verbosity.
4. Enemy shield-break instant weapon & subsystem switch cue (SFX + dynamic keys).
5. 100% dynamic key-binding lookup via ``format_bound_action`` (zero hardcoded keys).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Any, Mapping, Sequence

from .accessibility import CRITICAL, FOCUS, WARNING
from .combat_arbiter import format_bound_action, parse_distance_meters
from .i18n import pick, t


_PERCENT_RE = re.compile(r'([0-9]+(?:\.[0-9]+)?)\s*%')
_CRITICAL_MODULE_TOKENS = ('thruster', 'frame shift', 'fsd', 'canopy', '추진기', '캐노피')

SCB_WARN_ENTER_PCT = 35.0
SCB_WARN_REARM_PCT = 50.0
PIPS_SYS_MAX_SHIELD_PCT = 65.0
COLLISION_DIST_M = 150.0
WITHDRAW_HULL_PCT = 60.0
OVERHEAT_PCT = 100.0
LOCK_NAME_WAIT_S = 0.9

REAR_CROSS_ENTER_OFF_DEG = 105.0
REAR_CROSS_REARM_OFF_DEG = 75.0

TARGET_HULL_MILESTONES: tuple[int, ...] = (75, 50, 25, 10)


@dataclass
class CombatTacticalOutput:
    alerts: list[tuple[str, int, str]] = field(default_factory=list)
    sfx_events: list[str] = field(default_factory=list)


def _parse_pct(raw: Any) -> float | None:
    """Parse a 0..100 percentage from numeric ``int``/``float`` or ``'NN%'`` string."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0.0:
            return None
        return val
    if isinstance(raw, str):
        m = _PERCENT_RE.search(raw)
        if m:
            try:
                val = float(m.group(1))
            except ValueError:
                return None
            return val if math.isfinite(val) else None
    return None


def _parse_pips(raw: Any) -> tuple[float, float, float] | None:
    """Normalize Pips to full-pip units (0.0..4.0 per subsystem).

    Accepts both ``StateCatalog`` full pips (e.g. ``(2.0, 2.0, 2.0)`` or ``(1.0, 4.0, 1.0)``)
    and raw ``Status.json`` half-pips (e.g. ``[4, 4, 4]`` or ``[2, 8, 2]``).
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        return None
    vals: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        v = float(item)
        if not math.isfinite(v) or v < 0.0 or v > 8.0:
            return None
        vals.append(v)
    if max(vals) > 4.0 or sum(vals) > 6.5:
        vals = [v * 0.5 for v in vals]
    return (vals[0], vals[1], vals[2])


def _with_key(label: str, key: str | None) -> str:
    return f'{label}({key})' if key else label


class CombatTacticalMonitor:
    """Stateful edge detector for combat target vitals, rear-crossing, survival thresholds, and Pips."""

    def __init__(
        self,
        *,
        rear_cooldown_s: float = 12.0,
        hit_sfx_cooldown_s: float = 0.18,
        scb_cooldown_s: float = 18.0,
        withdraw_cooldown_s: float = 25.0,
        heat_cooldown_s: float = 12.0,
        pips_global_cooldown_s: float = 18.0,
        pips_category_cooldown_s: float = 60.0,
        range_cooldown_s: float = 12.0,
        collision_cooldown_s: float = 25.0,
        lock_loss_debounce_s: float = 0.6,
    ) -> None:
        self._rear_cooldown_s = float(rear_cooldown_s)
        self._hit_sfx_cooldown_s = float(hit_sfx_cooldown_s)
        self._scb_cooldown_s = float(scb_cooldown_s)
        self._withdraw_cooldown_s = float(withdraw_cooldown_s)
        self._heat_cooldown_s = float(heat_cooldown_s)
        self._pips_global_cooldown_s = float(pips_global_cooldown_s)
        self._pips_category_cooldown_s = float(pips_category_cooldown_s)
        self._range_cooldown_s = float(range_cooldown_s)
        self._collision_cooldown_s = float(collision_cooldown_s)
        self._lock_loss_debounce_s = float(lock_loss_debounce_s)
        self.reset()

    def no_reading(self) -> None:
        """Nothing was read, as while another window is in front. A missing target counts afresh afterwards."""
        self._lock_lost_since = None

    def reset(self) -> None:
        self._was_target_locked: bool = False
        self._lock_lost_since: float | None = None
        self._lock_pending_voice_since: float | None = None
        self._lock_spoken_name: str | None = None
        self._scan_complete_announced: bool = False
        self._pilot_name_resolved: bool = False
        self._saw_scanning_text: bool = False
        self._active_target_key: str | None = None
        self._prev_target_shield: float | None = None
        self._prev_target_hull: float | None = None
        self._target_shield_50_spoken: bool = False
        self._target_shield_down_spoken: bool = False
        self._target_hull_spoken: set[int] = set()
        self._target_destroyed_spoken: bool = False
        self._last_hit_sfx_at: float = -1e9

        self._rear_state: bool = False
        self._rear_since: float | None = None
        self._last_rear_cue_at: float = -1e9

        self._range_band: str | None = None
        self._last_range_cue_at: float = -1e9
        self._last_collision_cue_at: float = -1e9

        self._prev_own_shield: float | None = None
        self._prev_own_hull: float | None = None
        self._last_own_damage_at: float = -1e9
        self._scb_armed: bool = True
        self._last_scb_at: float = -1e9
        self._last_withdraw_at: float = -1e9
        self._last_heat_at: float = -1e9
        self._last_pips_global_at: float = -1e9
        self._last_pips_cat_at: dict[str, float] = {}

    def _reset_target_vitals(self, target_key: str | None) -> None:
        self._active_target_key = target_key
        self._prev_target_shield = None
        self._prev_target_hull = None
        self._target_shield_50_spoken = False
        self._target_shield_down_spoken = False
        self._target_hull_spoken.clear()
        self._target_destroyed_spoken = False
        self._range_band = None

    def update(
        self,
        *,
        now: float,
        combat_active: bool,
        target_locked: bool = False,
        target_name: str | None = None,
        target_legal_text: str | None = None,
        journal_target_active: bool = False,
        target_in_front: bool | None = None,
        target_off_axis_deg: float | None = None,
        target_distance_text: str | None = None,
        target_shield_pct: Any = None,
        target_hull_pct: Any = None,
        own_shields_up: bool | None = None,
        own_shield_pct: Any = None,
        own_hull_pct: Any = None,
        own_heat_pct: Any = None,
        overheating: bool = False,
        hardpoints: bool | None = None,
        mass_locked: bool = False,
        pips: Any = None,
        weapon_low_power: bool = False,
        weapon_out_of_range: bool = False,
        has_scb: bool | None = None,
        has_heatsink: bool | None = None,
        critical_module_damaged: str | Sequence[str] | None = None,
        bindings: Mapping[str, Any] | None = None,
        verbosity: str = 'normal',
    ) -> CombatTacticalOutput:
        out = CombatTacticalOutput()
        quiet = (verbosity == 'quiet')
        just_locked = False
        just_finished_scan = False

        clean_name = target_name.strip() if isinstance(target_name, str) and target_name.strip() else None
        is_scanning_name = bool(clean_name and 'scanning' in clean_name.casefold())
        if is_scanning_name:
            self._saw_scanning_text = True
        clean_legal = target_legal_text.strip() if isinstance(target_legal_text, str) and target_legal_text.strip() else None
        t_sh_preview = _parse_pct(target_shield_pct)
        t_hu_preview = _parse_pct(target_hull_pct)
        vitals_jumped_up = bool(
            (
                self._prev_target_hull is not None
                and t_hu_preview is not None
                and t_hu_preview >= (self._prev_target_hull + 15.0)
            )
            or (
                self._prev_target_shield is not None
                and t_sh_preview is not None
                and t_sh_preview >= (self._prev_target_shield + 15.0)
            )
        )

        # 1. Target lock acquired / scan completed / debounced lock lost.
        # Runs in normal space even before hardpoints deploy so Combat Training & HUD-only
        # locks get crisp feedback without duplicating Live Galaxy Journal ShipTargeted speech.
        if target_locked:
            self._lock_lost_since = None
            if not self._was_target_locked:
                just_locked = True
                self._was_target_locked = True
                # If a newly locked ship is already behind us, seed rear state so we only
                # speak "Target behind" when an opponent crosses behind mid-engagement.
                self._rear_state = bool(target_in_front is False)
                self._rear_since = (now if self._rear_state else None)
                self._scan_complete_announced = False
                self._pilot_name_resolved = False
                self._saw_scanning_text = is_scanning_name
                self._lock_spoken_name = None if is_scanning_name else clean_name
                if combat_active:
                    out.sfx_events.append('lock_acquired')
                if not journal_target_active and not quiet:
                    if self._lock_spoken_name:
                        self._lock_pending_voice_since = None
                        out.alerts.append((
                            t('표적 잠금: {name}', 'Target locked: {name}', name=self._lock_spoken_name),
                            FOCUS,
                            'combat:target_locked',
                        ))
                    else:
                        # Wait briefly for HUD topic='all' to populate target_name before bare fallback.
                        self._lock_pending_voice_since = now
            elif not journal_target_active and not quiet and self._lock_pending_voice_since is not None:
                if clean_name and not is_scanning_name:
                    self._lock_spoken_name = clean_name
                    self._lock_pending_voice_since = None
                    self._saw_scanning_text = False
                    out.alerts.append((
                        t('표적 잠금: {name}', 'Target locked: {name}', name=clean_name),
                        FOCUS,
                        'combat:target_locked',
                    ))
                elif (now - self._lock_pending_voice_since) >= LOCK_NAME_WAIT_S:
                    self._lock_pending_voice_since = None
                    out.alerts.append((
                        pick('표적 잠금', 'Target locked'),
                        FOCUS,
                        'combat:target_locked',
                    ))
            else:
                # Track ship-class -> pilot-name resolution regardless of journal_target_active,
                # quiet verbosity, or whether legal status arrived on an earlier tick.
                name_changed = (
                    clean_name is not None
                    and not is_scanning_name
                    and self._lock_spoken_name is not None
                    and clean_name.casefold() != self._lock_spoken_name.casefold()
                )
                if self._target_destroyed_spoken or vitals_jumped_up:
                    name_resolved = False
                else:
                    name_resolved = (
                        clean_name is not None
                        and not is_scanning_name
                        and (
                            self._saw_scanning_text
                            or (name_changed and not self._pilot_name_resolved)
                        )
                    )
                if name_resolved:
                    self._saw_scanning_text = False
                    self._pilot_name_resolved = True
                    just_finished_scan = True
                    self._lock_spoken_name = clean_name
                elif clean_name and not is_scanning_name and self._lock_spoken_name is None:
                    self._lock_spoken_name = clean_name
                if not journal_target_active and not quiet and not self._scan_complete_announced:
                    if name_resolved or clean_legal is not None:
                        self._scan_complete_announced = True
                        disp_name = clean_name if (clean_name and not is_scanning_name) else self._lock_spoken_name
                        if disp_name:
                            self._lock_spoken_name = disp_name
                        if disp_name and clean_legal:
                            scan_msg = t(
                                '스캔 완료: {name}, {legal}',
                                'Scan complete: {name}, {legal}',
                                name=disp_name, legal=clean_legal,
                            )
                        elif disp_name:
                            scan_msg = t('스캔 완료: {name}', 'Scan complete: {name}', name=disp_name)
                        else:
                            scan_msg = t('스캔 완료: {legal}', 'Scan complete: {legal}', legal=clean_legal)
                        out.alerts.append((scan_msg, FOCUS, 'combat:target_scan_complete'))
        elif self._was_target_locked:
            if self._lock_lost_since is None:
                self._lock_lost_since = now
            if (now - self._lock_lost_since) >= self._lock_loss_debounce_s:
                was_destroyed = self._target_destroyed_spoken
                self._was_target_locked = False
                self._lock_lost_since = None
                self._lock_pending_voice_since = None
                self._lock_spoken_name = None
                self._scan_complete_announced = False
                self._pilot_name_resolved = False
                self._saw_scanning_text = False
                self._reset_target_vitals(None)
                self._rear_state = False
                self._rear_since = None
                if not was_destroyed:
                    if combat_active:
                        out.sfx_events.append('lock_lost')
                    if not journal_target_active and not quiet:
                        out.alerts.append((
                            pick('표적 해제', 'Target cleared'),
                            FOCUS,
                            'combat:target_lost',
                        ))

        if not combat_active:
            self._rear_state = False
            self._rear_since = None
            return out

        effective_locked = self._was_target_locked

        # 2. Track target identity switches cleanly (ignore transient 'Scanning...' transitions)
        t_key = clean_name.casefold() if (clean_name and not is_scanning_name) else None
        if effective_locked and t_key is not None and self._active_target_key is not None and t_key != self._active_target_key:
            # Pilot name resolving from ship class on same locked ship keeps vitals if scan just finished;
            # never mistake a post-kill or vitals-jump direct target switch for scan completion.
            if (
                (just_finished_scan or self._saw_scanning_text)
                and not self._target_destroyed_spoken
                and not vitals_jumped_up
            ):
                self._active_target_key = t_key
                self._saw_scanning_text = False
                self._pilot_name_resolved = True
            else:
                self._reset_target_vitals(t_key)
                self._scan_complete_announced = False
                self._pilot_name_resolved = False
                self._saw_scanning_text = False
                self._lock_pending_voice_since = None
                self._lock_spoken_name = clean_name
                self._rear_state = bool(target_in_front is False)
                self._rear_since = (now if self._rear_state else None)
                out.sfx_events.append('lock_acquired')
                if not journal_target_active and not quiet:
                    out.alerts.append((
                        t('표적 잠금: {name}', 'Target locked: {name}', name=clean_name),
                        FOCUS,
                        'combat:target_locked',
                    ))
        elif effective_locked and self._active_target_key is None and t_key is not None:
            self._active_target_key = t_key
            self._saw_scanning_text = False

        # 3. Rear-crossing 1-shot voice cue (Topic 2: suppress turn countdowns, speak ONLY on crossing behind)
        if effective_locked and target_in_front is not None:
            off = float(target_off_axis_deg) if isinstance(target_off_axis_deg, (int, float)) else (0.0 if target_in_front else 180.0)
            if not self._rear_state:
                if (not target_in_front) and off >= REAR_CROSS_ENTER_OFF_DEG:
                    self._rear_state = True
                    self._rear_since = now
                    if (now - self._last_rear_cue_at) >= self._rear_cooldown_s:
                        self._last_rear_cue_at = now
                        out.alerts.append((
                            pick('적 후방', 'Target behind'),
                            FOCUS + 5,
                            'combat:target_behind',
                        ))
            else:
                if target_in_front and off <= REAR_CROSS_REARM_OFF_DEG:
                    self._rear_state = False
                    self._rear_since = None

        # 4. Target vitals: hit-confirm SFX, Enhancement 4 (shield break + weapon/subsystem switch), hull milestones
        t_sh = _parse_pct(target_shield_pct)
        t_hu = _parse_pct(target_hull_pct)
        if target_locked:
            hit_detected = False
            if t_sh is not None:
                if self._prev_target_shield is not None and t_sh <= (self._prev_target_shield - 0.5):
                    hit_detected = True
                if (
                    self._prev_target_shield is not None
                    and self._prev_target_shield > 0.0
                    and t_sh <= 0.0
                    and not self._target_shield_down_spoken
                ):
                    self._target_shield_down_spoken = True
                    out.sfx_events.append('target_shield_down')
                    if not journal_target_active:
                        sec_k = format_bound_action(bindings, 'SecondaryFire')
                        sub_k = format_bound_action(bindings, 'CycleNextSubsystem')
                        sec_lbl = _with_key(pick('실탄', 'secondary'), sec_k)
                        sub_lbl = _with_key(pick('서브시스템', 'subsystems'), sub_k)
                        out.alerts.append((
                            t(
                                '표적 보호막 해제, {sec}·{sub} 공략',
                                'Target shields down, switch to {sec} and {sub}',
                                sec=sec_lbl,
                                sub=sub_lbl,
                            ),
                            WARNING - 5,
                            'combat:target_shield_down',
                        ))
                elif (
                    not quiet
                    and not journal_target_active
                    and self._prev_target_shield is not None
                    and self._prev_target_shield > 50.0
                    and 0.0 < t_sh <= 50.0
                    and not self._target_shield_50_spoken
                ):
                    self._target_shield_50_spoken = True
                    out.alerts.append((
                        pick('표적 보호막 50%', 'Target shields 50%'),
                        FOCUS,
                        'combat:target_shield_50',
                    ))
                if t_sh >= 15.0:
                    self._target_shield_down_spoken = False
                self._prev_target_shield = t_sh

            if t_hu is not None:
                if self._prev_target_hull is not None and t_hu <= (self._prev_target_hull - 0.5):
                    hit_detected = True
                if (
                    self._prev_target_hull is not None
                    and self._prev_target_hull > 0.0
                    and t_hu <= 0.0
                    and not self._target_destroyed_spoken
                ):
                    self._target_destroyed_spoken = True
                    out.sfx_events.append('target_destroyed')
                    out.alerts.append((
                        pick('표적 격파', 'Target destroyed'),
                        WARNING,
                        'combat:target_destroyed',
                    ))
                elif self._prev_target_hull is not None and t_hu > 0.0:
                    crossed = [
                        ms for ms in TARGET_HULL_MILESTONES
                        if self._prev_target_hull > ms >= t_hu and ms not in self._target_hull_spoken
                    ]
                    if crossed:
                        lowest = min(crossed)
                        for ms in TARGET_HULL_MILESTONES:
                            if ms >= lowest:
                                self._target_hull_spoken.add(ms)
                        if not journal_target_active and (not quiet or lowest <= 25):
                            out.alerts.append((
                                t('표적 선체 {pct}%', 'Target hull {pct}%', pct=lowest),
                                FOCUS + (10 if lowest <= 25 else 0),
                                f'combat:target_hull_{lowest}',
                            ))
                self._prev_target_hull = t_hu

            if hit_detected and (now - self._last_hit_sfx_at) >= self._hit_sfx_cooldown_s:
                self._last_hit_sfx_at = now
                out.sfx_events.append('hit_confirm')

            # 5. Range alerts: speak ONLY actionable boundaries (imminent front collision & out-of-range exit).
            # Entering firing range is already signaled instantaneously by the 1 kHz crosshair.
            dist_m = parse_distance_meters(target_distance_text)
            if dist_m is not None:
                if dist_m <= COLLISION_DIST_M and target_in_front is True:
                    band = 'collision'
                elif dist_m > 3500.0:
                    band = 'out_of_range'
                elif dist_m <= 2800.0:
                    band = 'in_range'
                else:
                    band = self._range_band or 'in_range'
                if band != self._range_band:
                    prev_band = self._range_band
                    self._range_band = band
                    if band == 'collision' and (now - self._last_collision_cue_at) >= self._collision_cooldown_s:
                        self._last_collision_cue_at = now
                        out.alerts.append((
                            pick('표적 초근접, 충돌 주의', 'Target very close, watch collision'),
                            FOCUS + 15,
                            'combat:range_collision',
                        ))
                    elif (
                        band == 'out_of_range'
                        and prev_band is not None
                        and not quiet
                        and not weapon_out_of_range
                        and (now - self._last_range_cue_at) >= self._range_cooldown_s
                    ):
                        self._last_range_cue_at = now
                        km_txt = f'{dist_m / 1000.0:.1f}km'
                        out.alerts.append((
                            t('표적 {dist}, 사거리 밖', 'Target {dist}, out of range', dist=km_txt),
                            FOCUS,
                            'combat:range_out',
                        ))
                elif self._range_band is None:
                    self._range_band = band

        # 6. Own vitals damage tracking
        own_sh = _parse_pct(own_shield_pct)
        own_hu = _parse_pct(own_hull_pct)
        own_ht = _parse_pct(own_heat_pct)

        if own_sh is not None:
            if self._prev_own_shield is not None and own_sh <= (self._prev_own_shield - 1.0):
                self._last_own_damage_at = now
            self._prev_own_shield = own_sh
        if own_hu is not None:
            if self._prev_own_hull is not None and own_hu <= (self._prev_own_hull - 1.0):
                self._last_own_damage_at = now
            self._prev_own_hull = own_hu

        # 7. Enhancement 1: Low-shield / SCB golden-time pre-warning (own shields up & <= 35%)
        # Only recommend SCB / Heat Sink keys when confirmed installed in ModulesInfo.
        shields_active = (own_shields_up is True) or (own_shields_up is None and own_sh is not None and own_sh > 0.0)
        if own_sh is not None and shields_active:
            if own_sh >= SCB_WARN_REARM_PCT:
                self._scb_armed = True
            elif (
                0.0 < own_sh <= SCB_WARN_ENTER_PCT
                and self._scb_armed
                and (now - self._last_scb_at) >= self._scb_cooldown_s
            ):
                self._scb_armed = False
                self._last_scb_at = now
                pct_i = int(round(own_sh))
                if has_scb is True:
                    scb_k = format_bound_action(bindings, 'UseShieldCell')
                    hs_k = format_bound_action(bindings, 'DeployHeatSink') if has_heatsink is True else None
                    scb_lbl = _with_key(pick('실드 셀', 'Shield Cell'), scb_k)
                    if has_heatsink is True:
                        hs_lbl = _with_key(pick('히트싱크', 'Heat Sink'), hs_k)
                        msg = t(
                            '보호막 {pct}%, {scb}·{hs} 타이밍',
                            'Shields {pct}%, {scb} and {hs} window',
                            pct=pct_i, scb=scb_lbl, hs=hs_lbl,
                        )
                    else:
                        msg = t(
                            '보호막 {pct}%, {scb} 타이밍',
                            'Shields {pct}%, {scb} window',
                            pct=pct_i, scb=scb_lbl,
                        )
                else:
                    msg = t('보호막 {pct}%', 'Shields {pct}%', pct=pct_i)
                out.alerts.append((msg, WARNING + 5, 'combat:scb_window'))

        # 8. Enhancement 2: Heat > 100% & clear combat withdrawal thresholds
        if (overheating or (own_ht is not None and own_ht > OVERHEAT_PCT)) and (now - self._last_heat_at) >= self._heat_cooldown_s:
            self._last_heat_at = now
            if has_heatsink is True:
                hs_k = format_bound_action(bindings, 'DeployHeatSink')
                hs_lbl = _with_key(pick('히트싱크', 'Heat Sink'), hs_k)
                heat_msg = t('과열, {hs} 발사 또는 사격 중단', 'Overheating, fire {hs} or cease fire', hs=hs_lbl)
            else:
                heat_msg = pick('과열, 사격 중단', 'Overheating, cease fire')
            out.alerts.append((heat_msg, CRITICAL - 5, 'combat:overheat_heatsink'))

        crit_mod = None
        if isinstance(critical_module_damaged, str):
            fault_candidates: Sequence[str] = (critical_module_damaged,)
        elif isinstance(critical_module_damaged, Sequence):
            fault_candidates = critical_module_damaged
        else:
            fault_candidates = ()
        for raw_fault in fault_candidates:
            if isinstance(raw_fault, str) and raw_fault.strip():
                low_mod = raw_fault.casefold()
                if any(tok in low_mod for tok in _CRITICAL_MODULE_TOKENS):
                    crit_mod = raw_fault.strip()
                    break

        shields_down = (own_shields_up is False) or (own_sh is not None and own_sh <= 0.0)
        hull_critical = (shields_down and own_hu is not None and own_hu <= WITHDRAW_HULL_PCT)
        if (hull_critical or crit_mod is not None) and (now - self._last_withdraw_at) >= self._withdraw_cooldown_s:
            self._last_withdraw_at = now
            hp_k = format_bound_action(bindings, 'DeployHardpointToggle')
            jump_k = format_bound_action(bindings, 'HyperSuperCombination')
            steps_ko: list[str] = ['SYS 4핍']
            steps_en: list[str] = ['4 pips SYS']
            if hardpoints is not False:
                steps_ko.append(_with_key('하드포인트 수납', hp_k))
                steps_en.append(_with_key('retract hardpoints', hp_k))
            wake_ko = _with_key('하이웨이크' if mass_locked else '성계 도약', jump_k)
            wake_en = _with_key('high-wake' if mass_locked else 'system jump', jump_k)
            steps_ko.append(wake_ko)
            steps_en.append(wake_en)
            if crit_mod is not None:
                prefix_ko = f'{crit_mod} 손상, 철수 권장: '
                prefix_en = f'{crit_mod} damaged, disengage: '
            else:
                prefix_ko = f'선체 {int(round(own_hu or 0))}%, 철수 권장: '
                prefix_en = f'Hull {int(round(own_hu or 0))}%, disengage: '
            out.alerts.append((
                pick(prefix_ko + ', '.join(steps_ko), prefix_en + ', '.join(steps_en)),
                CRITICAL,
                'combat:withdraw_threshold',
            ))

        # 9. Enhancement 3: Strictly situational Pips alerts (meaningful shield drop / weapon capacitor only)
        parsed_pips = _parse_pips(pips)
        if not quiet and not just_locked and parsed_pips is not None and (now - self._last_pips_global_at) >= self._pips_global_cooldown_s:
            sys_p, _eng_p, wep_p = parsed_pips
            under_fire = (now - self._last_own_damage_at) <= 2.5
            shields_stressed = (own_sh is None or own_sh <= PIPS_SYS_MAX_SHIELD_PCT)
            pips_cue: tuple[str, str, str] | None = None
            if under_fire and shields_active and shields_stressed and sys_p < 4.0:
                if (now - self._last_pips_cat_at.get('sys', -1e9)) >= self._pips_category_cooldown_s:
                    pips_cue = ('sys', pick('피격 중, SYS 올리세요', 'Under fire, raise SYS'), 'combat:pips_sys')
            elif weapon_low_power and wep_p <= 2.0:
                if (now - self._last_pips_cat_at.get('wep', -1e9)) >= self._pips_category_cooldown_s:
                    pips_cue = ('wep', pick('무기 전력 부족, WEP 배분', 'Weapons low power, pips to WEP'), 'combat:pips_wep')

            if pips_cue is not None:
                cat, text, key = pips_cue
                self._last_pips_global_at = now
                self._last_pips_cat_at[cat] = now
                out.alerts.append((text, FOCUS, key))

        return out
