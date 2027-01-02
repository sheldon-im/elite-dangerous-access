"""Live combat, interdiction, fuel-scoop HUD, toast, and pre-jump monitor.

Consumes duck-typed ``CombatHudSnapshot``, ``SurvivalHudSnapshot``, and optional
``HudTelemetrySnapshot`` instances and emits concise, debounced, edge-triggered
``(text, priority, key)`` alerts for NVDA, plus an on-demand ``Left Alt + T``
combat/target/weapons briefing.

Original game strings (weapon names, notification labels/descriptions, target
names, security/allegiance/warning text) are preserved verbatim while pure
mod-owned coaching and chrome are bilingual (KO/EN) via ``elite_access.i18n``.
"""
from __future__ import annotations

import math
import re
import time
from typing import Any

from .accessibility import CRITICAL, FOCUS, INFO, WARNING
from .i18n import pick, plural_en, t


# WeaponElement status codes mapped to (alert_key, priority, ko_label, en_label).
# Code 26 (back in range) is handled separately so it only fires after code 6 (out of range).
WEAPON_STATUS_ALERTS: dict[int, tuple[str, int, str, str]] = {
    4: ('combat:weapon_reloading', FOCUS, '재장전 중', 'reloading'),
    5: ('combat:weapon_out_of_ammo', 75, '탄약 소진', 'out of ammo'),
    6: ('combat:weapon_out_of_range', 60, '사거리 이탈', 'out of range'),
    8: ('combat:weapon_low_power', 70, '전력 부족', 'low power'),
    9: ('combat:weapon_thermal', WARNING, '열 과부하', 'thermal overload'),
    10: ('combat:weapon_thermal', WARNING, '열 과부하', 'thermal overload'),
    12: ('combat:weapon_malfunction', WARNING, '고장', 'malfunction'),
    13: ('combat:weapon_damaged', WARNING, '손상', 'damaged'),
}
WEAPON_CODE_OUT_OF_RANGE = 6
WEAPON_CODE_IN_RANGE = 26

INTERDICTION_CRITICAL_TETHER = 0.78
INTERDICTION_CRITICAL_HYSTERESIS = 0.68
INTERDICTION_BALANCE_MARGIN = 0.08

SCOOP_HEAT_CAUTION_RATIO = 0.68
SCOOP_HEAT_CRITICAL_RATIO = 0.78
SCOOP_PACE_CHANGE_DELTA = 0.25
SCOOP_RATE_REL_DELTA = 0.25

_QUIET_MIN_PRIORITY = 75
_SPACES_RE = re.compile(r'\s+')
_PERCENT_RE = re.compile(r'([0-9]+(?:\.[0-9]+)?)\s*%')
_NUMBER_RE = re.compile(r'([0-9]+(?:\.[0-9]+)?)')
_HAZARDOUS_SEC_TOKENS = ('anarchy', 'lawless', 'hostile', '무법', '적대')


def _clean_text(raw: Any) -> str | None:
    if not isinstance(raw, str) or '\0' in raw:
        return None
    cleaned = _SPACES_RE.sub(' ', raw.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ')).strip()
    if not cleaned or cleaned.startswith('$') or not any(ch.isalnum() for ch in cleaned):
        return None
    return cleaned


def _finite_float(raw: Any) -> float | None:
    if type(raw) not in (int, float):
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def _normalize_unit_ratio(val: float | None) -> float | None:
    if val is None or val < 0.0:
        return None
    return val / 100.0 if val > 1.5 else val


def _extract_heat_ratio(heat_value: Any, heat_text: Any) -> float | None:
    val = _finite_float(heat_value)
    if val is not None and val >= 0.0:
        return val / 100.0 if val > 1.5 else val
    text = _clean_text(heat_text)
    if text:
        m = _PERCENT_RE.search(text)
        if m:
            return float(m.group(1)) / 100.0
    return None


def _extract_rate_number(rate_text: str | None) -> float | None:
    if not rate_text:
        return None
    m = _NUMBER_RE.search(rate_text)
    if not m:
        return None
    val = float(m.group(1))
    return val if math.isfinite(val) else None


def _dedup_preserve(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            out.append(name)
    return out


class CombatSurvivalMonitor:
    """Stateful edge detector for combat HUD, interdiction, scoop gauge, toasts, and pre-jump info."""

    def __init__(
        self,
        *,
        weapon_cooldown_s: float = 6.0,
        interdiction_cooldown_s: float = 3.5,
        scoop_heat_cooldown_s: float = 7.0,
        scoop_rate_cooldown_s: float = 4.0,
        notification_cooldown_s: float = 15.0,
        hyperspace_rearm_s: float = 10.0,
    ) -> None:
        self._weapon_cooldown_s = float(weapon_cooldown_s)
        self._interdiction_cooldown_s = float(interdiction_cooldown_s)
        self._scoop_heat_cooldown_s = float(scoop_heat_cooldown_s)
        self._scoop_rate_cooldown_s = float(scoop_rate_cooldown_s)
        self._notification_cooldown_s = float(notification_cooldown_s)
        self._hyperspace_rearm_s = float(hyperspace_rearm_s)

        # Weapon & missile edge state
        self._prev_weapon_codes: dict[tuple[int, str], int | None] = {}
        self._weapons_out_of_range: set[tuple[int, str]] = set()
        self._last_weapon_alert_at: dict[str, float] = {}
        self._prev_ui_mode_blocked: bool = False
        self._last_ui_mode_blocked_at: float = -1e9
        self._prev_missile_locking: bool = False
        self._prev_missile_locked: bool = False

        # Interdiction ring balance state
        self._interdiction_band: str | None = None
        self._last_interdiction_cue_at: float = -1e9
        self._interdiction_critical_announced: bool = False
        self._last_interdiction_crit_at: float = -1e9

        # Fuel scoop live HUD gauge state
        self._scoop_active: bool = False
        self._scoop_last_rate_text: str | None = None
        self._scoop_last_rate_num: float | None = None
        self._latest_scoop_rate_num: float | None = None
        self._scoop_last_pace: float | None = None
        self._scoop_last_rate_at: float = -1e9
        self._scoop_heat_caution_at: float = -1e9
        self._scoop_heat_critical_at: float = -1e9

        # NotificationsApp toast dedup state
        self._active_notif_keys: set[tuple[str, str, bool]] = set()
        self._notif_emitted_at: dict[tuple[str, str, bool], float] = {}

        # Pre-jump HyperspaceInfo dedup state
        self._last_hyperspace_sig: tuple[str, str] | None = None
        self._hyperspace_absent_since: float | None = None

    def _reset_combat_state(self) -> None:
        self._prev_weapon_codes.clear()
        self._weapons_out_of_range.clear()
        self._last_weapon_alert_at.clear()
        self._prev_ui_mode_blocked = False
        self._last_ui_mode_blocked_at = -1e9
        self._prev_missile_locking = False
        self._prev_missile_locked = False

    def _reset_interdiction_state(self) -> None:
        self._interdiction_band = None
        self._last_interdiction_cue_at = -1e9
        self._interdiction_critical_announced = False
        self._last_interdiction_crit_at = -1e9

    def _reset_scoop_state(self) -> None:
        self._scoop_active = False
        self._scoop_last_rate_text = None
        self._scoop_last_rate_num = None
        self._latest_scoop_rate_num = None
        self._scoop_last_pace = None
        self._scoop_last_rate_at = -1e9
        self._scoop_heat_caution_at = -1e9
        self._scoop_heat_critical_at = -1e9

    def reset(self) -> None:
        self._reset_combat_state()
        self._reset_interdiction_state()
        self._reset_scoop_state()
        self._active_notif_keys.clear()
        self._notif_emitted_at.clear()
        self._last_hyperspace_sig = None
        self._hyperspace_absent_since = None

    def update(
        self,
        combat_snap: Any = None,
        survival_snap: Any = None,
        hud_snap: Any = None,
        *,
        docked: bool = False,
        supercruise: bool = False,
        hardpoints: bool | None = None,
        verbosity: str = 'normal',
        now_mono: float | None = None,
        bindings: Any = None,
        suppress_reloading: bool = False,
        suppress_scoop_heat_alerts: bool = False,
    ) -> list[tuple[str, int, str]]:
        """Process live snapshots and return ``(text, priority, key)`` alerts."""
        if docked:
            self.reset()
            return []

        now = time.monotonic() if now_mono is None else float(now_mono)
        alerts: list[tuple[str, int, str]] = []

        if supercruise:
            self._reset_combat_state()
        elif combat_snap is not None:
            self._update_combat(
                combat_snap,
                now=now,
                hardpoints=hardpoints,
                bindings=bindings,
                suppress_reloading=suppress_reloading,
                alerts=alerts,
            )

        if survival_snap is not None:
            self._update_interdiction(survival_snap, now=now, alerts=alerts)
            self._update_fuel_scoop(
                survival_snap,
                now=now,
                verbosity=verbosity,
                suppress_scoop_heat_alerts=suppress_scoop_heat_alerts,
                alerts=alerts,
            )
            self._update_notifications(survival_snap, now=now, alerts=alerts)
            self._update_hyperspace_info(survival_snap, now=now, verbosity=verbosity, alerts=alerts)

        if verbosity == 'quiet':
            return [a for a in alerts if a[1] >= _QUIET_MIN_PRIORITY]
        return alerts

    def _update_combat(
        self,
        combat_snap: Any,
        *,
        now: float,
        hardpoints: bool | None = None,
        bindings: Any = None,
        suppress_reloading: bool = False,
        alerts: list[tuple[str, int, str]],
    ) -> None:
        raw_weapons = getattr(combat_snap, 'weapons', None) or ()
        weapons = list(raw_weapons)
        analysis_mode = bool(getattr(combat_snap, 'analysis_mode', False))
        show_fg_warn = bool(getattr(combat_snap, 'show_firegroup_warning', False))

        any_blocked = show_fg_warn
        cur_keys: set[tuple[int, str]] = set()
        # Group newly-entered actionable states by alert_key -> (priority, ko_label, en_label, weapon_names)
        grouped: dict[str, tuple[int, str, str, list[str]]] = {}

        for idx, weap in enumerate(weapons):
            wname = _clean_text(getattr(weap, 'name', None)) or pick('무기', 'Weapon')
            wkey = (idx, wname.casefold())
            cur_keys.add(wkey)
            code = getattr(weap, 'status_code', None)
            if type(code) is not int:
                code = None
            blocked = bool(getattr(weap, 'blocked_by_ui_mode', False))
            if blocked:
                any_blocked = True

            prev_code = self._prev_weapon_codes.get(wkey)
            self._prev_weapon_codes[wkey] = code

            if code == WEAPON_CODE_OUT_OF_RANGE:
                self._weapons_out_of_range.add(wkey)
                if prev_code != WEAPON_CODE_OUT_OF_RANGE:
                    akey, prio, ko_l, en_l = WEAPON_STATUS_ALERTS[WEAPON_CODE_OUT_OF_RANGE]
                    entry = grouped.setdefault(akey, (prio, ko_l, en_l, []))
                    entry[3].append(wname)
            elif code == WEAPON_CODE_IN_RANGE:
                if wkey in self._weapons_out_of_range:
                    self._weapons_out_of_range.discard(wkey)
                    akey = 'combat:weapon_in_range'
                    entry = grouped.setdefault(akey, (55, '사거리 진입', 'back in range', []))
                    entry[3].append(wname)
            elif code in WEAPON_STATUS_ALERTS and code != prev_code:
                if suppress_reloading and code == 4:
                    continue
                akey, prio, ko_l, en_l = WEAPON_STATUS_ALERTS[code]
                entry = grouped.setdefault(akey, (prio, ko_l, en_l, []))
                entry[3].append(wname)

        # Prune vanished weapon slots (e.g. fire group switch or hardpoints stowed)
        stale_keys = set(self._prev_weapon_codes) - cur_keys
        for sk in stale_keys:
            self._prev_weapon_codes.pop(sk, None)
            self._weapons_out_of_range.discard(sk)

        # UI cockpit mode mismatch alert (edge-triggered with cooldown).
        # Never fire while hardpoints are explicitly stowed (avoids false alerts on station/star drop).
        if any_blocked and hardpoints is not False:
            if not self._prev_ui_mode_blocked and (now - self._last_ui_mode_blocked_at) >= self._weapon_cooldown_s:
                self._last_ui_mode_blocked_at = now
                mode_key = None
                if bindings is not None:
                    from .combat_arbiter import format_bound_action
                    mode_key = format_bound_action(bindings, 'PlayerHUDModeToggle')
                else:
                    mode_key = 'M'
                if analysis_mode:
                    if mode_key:
                        msg = t(
                            '분석 모드에서는 해당 무기를 사용할 수 없습니다, {key} 키로 전투 모드로 전환하세요',
                            'Weapon blocked in analysis mode, press {key} to switch to combat mode',
                            key=mode_key,
                        )
                    else:
                        msg = pick(
                            '분석 모드에서는 해당 무기를 사용할 수 없습니다, 전투 모드로 전환하세요',
                            'Weapon blocked in analysis mode, switch to combat mode',
                        )
                else:
                    if mode_key:
                        msg = t(
                            '현재 조종석 모드에서는 무기를 사용할 수 없습니다, {key} 키로 모드를 전환하세요',
                            'Weapon blocked by cockpit mode, press {key} to switch mode',
                            key=mode_key,
                        )
                    else:
                        msg = pick(
                            '현재 조종석 모드에서는 무기를 사용할 수 없습니다, 조종석 모드를 전환하세요',
                            'Weapon blocked by cockpit mode, switch cockpit mode',
                        )
                alerts.append((msg, 75, 'combat:ui_mode_blocked'))
            self._prev_ui_mode_blocked = True
        else:
            self._prev_ui_mode_blocked = False

        # Emit grouped weapon status alerts with per-key debounce cooldown
        for akey, (prio, ko_l, en_l, names) in grouped.items():
            last_at = self._last_weapon_alert_at.get(akey, -1e9)
            if (now - last_at) < self._weapon_cooldown_s:
                continue
            self._last_weapon_alert_at[akey] = now
            uniq = _dedup_preserve(names)
            label_names = ', '.join(uniq[:3])
            text = t('{names} {state}', '{names} {state}', names=label_names, state=pick(ko_l, en_l))
            alerts.append((text, prio, akey))

        # Missile lock transitions
        m_locked = bool(getattr(combat_snap, 'missile_locked', False))
        m_locking = bool(getattr(combat_snap, 'missile_locking', False))
        if m_locked:
            if not self._prev_missile_locked:
                alerts.append((
                    pick('미사일 조준 완료', 'Missile lock acquired'),
                    75, 'combat:missile_locked',
                ))
        elif m_locking:
            if not self._prev_missile_locking and not self._prev_missile_locked:
                alerts.append((
                    pick('미사일 조준 중', 'Missile locking'),
                    55, 'combat:missile_locking',
                ))
        self._prev_missile_locked = m_locked
        self._prev_missile_locking = m_locking

    def _update_interdiction(
        self,
        survival_snap: Any,
        *,
        now: float,
        alerts: list[tuple[str, int, str]],
    ) -> None:
        active = bool(getattr(survival_snap, 'interdiction_active', False))
        if not active:
            self._reset_interdiction_state()
            return

        escape = _normalize_unit_ratio(_finite_float(getattr(survival_snap, 'interdiction_escape_progress', None)))
        tether = _normalize_unit_ratio(_finite_float(getattr(survival_snap, 'interdiction_tether_progress', None)))
        if escape is None or tether is None:
            return

        if tether >= INTERDICTION_CRITICAL_TETHER:
            if (
                not self._interdiction_critical_announced
                or (now - self._last_interdiction_crit_at) >= max(self._interdiction_cooldown_s, 4.0)
            ):
                self._interdiction_critical_announced = True
                self._last_interdiction_crit_at = now
                self._last_interdiction_cue_at = now
                self._interdiction_band = 'losing'
                alerts.append((
                    pick(
                        '인터딕션 이탈 임박, 즉시 탈출 벡터로 재정렬하거나 X 키로 항복하세요',
                        'Interdiction tether critical, realign to escape vector now or press X to submit',
                    ),
                    CRITICAL - 5, 'survival:interdiction_critical',
                ))
            return

        if tether < INTERDICTION_CRITICAL_HYSTERESIS:
            self._interdiction_critical_announced = False

        diff = escape - tether
        if diff >= INTERDICTION_BALANCE_MARGIN:
            band = 'winning'
            text = pick('탈출 우세', 'Escape winning')
            prio = 65
        elif diff <= -INTERDICTION_BALANCE_MARGIN:
            band = 'losing'
            text = pick('위험, 탈출 벡터로 재정렬', 'Losing, realign to escape vector')
            prio = WARNING
        else:
            band = 'contested'
            text = pick('경합 중', 'Contested')
            prio = 65

        if band != self._interdiction_band and (now - self._last_interdiction_cue_at) >= self._interdiction_cooldown_s:
            self._interdiction_band = band
            self._last_interdiction_cue_at = now
            alerts.append((text, prio, 'survival:interdiction_balance'))

    def _update_fuel_scoop(
        self,
        survival_snap: Any,
        *,
        now: float,
        verbosity: str,
        suppress_scoop_heat_alerts: bool = False,
        alerts: list[tuple[str, int, str]],
    ) -> None:
        active = bool(getattr(survival_snap, 'fuel_scoop_active', False))
        if not active:
            self._reset_scoop_state()
            return

        # 1. Live HUD scoop heat caution (>=68%) and critical (>=78%) warnings
        if not suppress_scoop_heat_alerts:
            heat_ratio = _extract_heat_ratio(
                getattr(survival_snap, 'fuel_scoop_heat_value', None),
                getattr(survival_snap, 'fuel_scoop_heat_text', None),
            )
            if heat_ratio is not None:
                heat_pct = round(heat_ratio * 100.0)
                if heat_ratio >= SCOOP_HEAT_CRITICAL_RATIO and (now - self._scoop_heat_critical_at) >= self._scoop_heat_cooldown_s:
                    self._scoop_heat_critical_at = now
                    self._scoop_heat_caution_at = now
                    alerts.append((
                        t(
                            '스쿠핑 열 위험 {pct}%, 즉시 항성에서 벗어나세요',
                            'Fuel scoop heat critical {pct}%, pull away from the star immediately',
                            pct=heat_pct,
                        ),
                        90, 'survival:scoop_heat_critical',
                    ))
                elif heat_ratio >= SCOOP_HEAT_CAUTION_RATIO and (now - self._scoop_heat_caution_at) >= (self._scoop_heat_cooldown_s + 2.0):
                    self._scoop_heat_caution_at = now
                    alerts.append((
                        t(
                            '스쿠핑 열 주의 {pct}%, 항성에서 조금 멀어지세요',
                            'Fuel scoop heat caution {pct}%, edge away from the star',
                            pct=heat_pct,
                        ),
                        75, 'survival:scoop_heat_caution',
                    ))

        # 2. Live scoop rate cue on start or significant rate/pace change
        rate_text = _clean_text(getattr(survival_snap, 'fuel_scoop_rate_text', None))
        rate_num = _extract_rate_number(rate_text)
        if rate_num is not None:
            self._latest_scoop_rate_num = rate_num
        pace = _finite_float(getattr(survival_snap, 'fuel_scoop_pace', None))
        if pace is not None and pace > 1.5:
            pace = pace / 100.0

        is_start = not self._scoop_active
        self._scoop_active = True

        if rate_text:
            should_announce = False
            prio = FOCUS
            if is_start or self._scoop_last_rate_text is None:
                should_announce = True
            elif rate_text != self._scoop_last_rate_text and (now - self._scoop_last_rate_at) >= self._scoop_rate_cooldown_s:
                pace_changed = (
                    pace is not None
                    and self._scoop_last_pace is not None
                    and abs(pace - self._scoop_last_pace) >= SCOOP_PACE_CHANGE_DELTA
                )
                num_changed = False
                if rate_num is not None and self._scoop_last_rate_num is not None:
                    base = max(abs(self._scoop_last_rate_num), 0.1)
                    num_changed = abs(rate_num - self._scoop_last_rate_num) / base >= SCOOP_RATE_REL_DELTA
                if pace_changed or num_changed:
                    should_announce = True
                    prio = 45

            if should_announce:
                self._scoop_last_rate_text = rate_text
                self._scoop_last_rate_num = rate_num
                self._scoop_last_pace = pace
                self._scoop_last_rate_at = now
                if verbosity != 'quiet':
                    alerts.append((
                        t('연료 채취 속도 {rate}', 'Fuel scoop rate {rate}', rate=rate_text),
                        prio, 'survival:scoop_rate',
                    ))

    def _update_notifications(
        self,
        survival_snap: Any,
        *,
        now: float,
        alerts: list[tuple[str, int, str]],
    ) -> None:
        raw_notifs = getattr(survival_snap, 'notifications', None) or ()
        cur_keys: set[tuple[str, str, bool]] = set()

        for notif in raw_notifs:
            label = _clean_text(getattr(notif, 'label', None))
            desc = _clean_text(getattr(notif, 'description', None))
            if not label and not desc:
                continue
            show_legal = bool(getattr(notif, 'show_legal_icon', False))
            nkey = ((label or '').casefold(), (desc or '').casefold(), show_legal)
            cur_keys.add(nkey)

            if nkey in self._active_notif_keys:
                continue
            last_at = self._notif_emitted_at.get(nkey, -1e9)
            if (now - last_at) < self._notification_cooldown_s:
                continue

            self._notif_emitted_at[nkey] = now
            if label and desc:
                if desc.casefold() == label.casefold() or desc.casefold().startswith(label.casefold() + ':'):
                    body = desc
                else:
                    body = f'{label}: {desc}'
            else:
                body = label or desc or ''

            if show_legal:
                text = t('법적 경고, {body}', 'Legal warning, {body}', body=body)
                alerts.append((text, 85, 'survival:notification_legal'))
            else:
                alerts.append((body, 55, 'survival:notification'))

        self._active_notif_keys = cur_keys
        if len(self._notif_emitted_at) > 64:
            cutoff = now - max(self._notification_cooldown_s * 2.0, 60.0)
            self._notif_emitted_at = {k: ts for k, ts in self._notif_emitted_at.items() if ts >= cutoff}

    def _update_hyperspace_info(
        self,
        survival_snap: Any,
        *,
        now: float,
        verbosity: str,
        alerts: list[tuple[str, int, str]],
    ) -> None:
        info = getattr(survival_snap, 'hyperspace_info', None)
        dest = _clean_text(getattr(info, 'destination_system', None)) if info is not None else None
        warn = _clean_text(getattr(info, 'warning', None)) if info is not None else None
        if info is None or (not dest and not warn):
            if self._hyperspace_absent_since is None:
                self._hyperspace_absent_since = now
            elif (now - self._hyperspace_absent_since) >= self._hyperspace_rearm_s:
                self._last_hyperspace_sig = None
            return

        self._hyperspace_absent_since = None
        sig = ((dest or '').casefold(), (warn or '').casefold())
        if sig == self._last_hyperspace_sig:
            return
        self._last_hyperspace_sig = sig

        sec = _clean_text(getattr(info, 'security_text', None))
        alleg = _clean_text(getattr(info, 'allegiance_text', None))
        region = _clean_text(getattr(info, 'region_name', None))

        sec_cf = (sec or '').casefold()
        is_hazard_sec = any(tok in sec_cf for tok in _HAZARDOUS_SEC_TOKENS)
        highlighted = bool(warn) or is_hazard_sec

        parts: list[str] = []
        if dest:
            parts.append(t('도약 목적지 {sys}', 'Jumping to {sys}', sys=dest))
        if sec:
            if is_hazard_sec:
                parts.append(t('보안 주의: {sec}', 'Security warning: {sec}', sec=sec))
            else:
                parts.append(sec)
        if alleg:
            parts.append(alleg)
        if region and verbosity == 'verbose':
            parts.append(region)
        if warn:
            parts.append(t('경고: {warn}', 'Warning: {warn}', warn=warn))

        if parts:
            prio = WARNING if highlighted else 60
            alerts.append((', '.join(parts), prio, 'survival:hyperspace_info'))

    def format_combat_summary(
        self,
        combat_snap: Any = None,
        hud_snap: Any = None,
        *,
        docked: bool = False,
        hardpoints: bool | None = None,
        analysis_mode: bool | None = None,
        fire_group: int | None = None,
        supercruise: bool = False,
        bindings: Any = None,
    ) -> str:
        """Build an on-demand KO/EN combat, target, and weapons briefing (Left Alt + T)."""
        if docked:
            return pick(
                '정거장에 도킹 중입니다. 전투 및 표적 정보가 비활성 상태입니다',
                'Docked at station. Combat and target info inactive',
            )

        sections: list[str] = []

        # 1. Target telemetry from HudTelemetrySnapshot
        if hud_snap is not None:
            t_name = _clean_text(getattr(hud_snap, 'target_name', None))
            t_dist = _clean_text(getattr(hud_snap, 'target_distance', None))
            t_legal = _clean_text(getattr(hud_snap, 'legal_plate_text', None))
            t_shield_pct = _finite_float(getattr(hud_snap, 'target_shield_pct', None))
            t_shield_state = _clean_text(getattr(hud_snap, 'target_shield_state', None))
            t_hull = _clean_text(getattr(hud_snap, 'target_hull_text', None))
            t_mod = _clean_text(getattr(hud_snap, 'target_module_name', None))
            t_mod_hp_raw = getattr(hud_snap, 'target_module_health', None)
            t_info_lines = getattr(hud_snap, 'target_info_lines', None) or ()

            t_parts: list[str] = []
            if t_name:
                t_parts.append(t_name)
            if t_dist:
                t_parts.append(t_dist)
            if t_shield_pct is not None:
                pct_val = round(t_shield_pct)
                if pct_val <= 0:
                    t_parts.append(pick('보호막 해제', 'Shields down'))
                else:
                    t_parts.append(t('보호막 {pct}%', 'Shields {pct}%', pct=pct_val))
            elif t_shield_state:
                t_parts.append(t('보호막 {state}', 'Shields {state}', state=t_shield_state))
            if t_hull:
                hull_s = t_hull if '%' in t_hull else f'{t_hull}%'
                t_parts.append(t('선체 {hull}', 'Hull {hull}', hull=hull_s))
            if t_mod:
                mod_hp_s = ''
                if type(t_mod_hp_raw) in (int, float) and math.isfinite(float(t_mod_hp_raw)):
                    mod_hp_s = f' {round(float(t_mod_hp_raw))}%'
                else:
                    clean_hp = _clean_text(t_mod_hp_raw)
                    if clean_hp:
                        mod_hp_s = f' {clean_hp}' if '%' in clean_hp else f' {clean_hp}%'
                t_parts.append(t('서브시스템 {mod}{hp}', 'Subsystem {mod}{hp}', mod=t_mod, hp=mod_hp_s))

            if t_parts:
                if t_legal:
                    insert_at = (1 if t_name else 0) + (1 if t_dist else 0)
                    t_parts.insert(insert_at, t_legal)
                seen_cf = {p.casefold() for p in t_parts}
                extra_lines: list[str] = []
                for line in t_info_lines:
                    cl = _clean_text(line)
                    if cl and cl.casefold() not in seen_cf and (not t_name or cl.casefold() != t_name.casefold()):
                        extra_lines.append(cl)
                        if len(extra_lines) >= 2:
                            break
                t_parts.extend(extra_lines)
                sections.append(', '.join(t_parts))
            else:
                no_target_parts = [pick('선택된 표적 없음', 'No target selected')]
                if t_legal:
                    no_target_parts.append(t('법적 상태 {legal}', 'Legal status {legal}', legal=t_legal))
                sections.append(', '.join(no_target_parts))

        # 2. Cockpit HUD mode, hardpoints, fire group, missile lock, and weapon status
        resolved_analysis_mode: bool | None = None
        if isinstance(analysis_mode, bool):
            resolved_analysis_mode = analysis_mode
        elif combat_snap is not None:
            snap_am = getattr(combat_snap, 'analysis_mode', None)
            resolved_analysis_mode = bool(snap_am) if isinstance(snap_am, bool) else False

        has_status_meta = (
            resolved_analysis_mode is not None
            or isinstance(hardpoints, bool)
            or (type(fire_group) is int and fire_group >= 0)
        )
        if combat_snap is not None or has_status_meta:
            c_parts: list[str] = []
            if resolved_analysis_mode is not None:
                c_parts.append(
                    pick('분석 모드', 'Analysis mode')
                    if resolved_analysis_mode
                    else pick('전투 모드', 'Combat mode')
                )
            if isinstance(hardpoints, bool):
                c_parts.append(
                    pick('하드포인트 전개', 'Hardpoints deployed')
                    if hardpoints
                    else pick('하드포인트 수납', 'Hardpoints retracted')
                )
            if type(fire_group) is int and fire_group >= 0:
                c_parts.append(t('사격 그룹 {n}', 'Fire group {n}', n=fire_group + 1))

            if combat_snap is not None and not supercruise:
                raw_weapons = list(getattr(combat_snap, 'weapons', None) or ())
                any_blocked = bool(getattr(combat_snap, 'show_firegroup_warning', False)) or any(
                    bool(getattr(w, 'blocked_by_ui_mode', False)) for w in raw_weapons
                )
                if any_blocked and hardpoints is not False:
                    mode_key = None
                    if bindings is not None:
                        from .combat_arbiter import format_bound_action
                        mode_key = format_bound_action(bindings, 'PlayerHUDModeToggle')
                    else:
                        mode_key = 'M'
                    if mode_key:
                        c_parts.append(t(
                            '조종석 모드 불일치로 무기 차단됨, {key} 키로 전환',
                            'Weapons blocked by cockpit mode, press {key} to switch',
                            key=mode_key,
                        ))
                    else:
                        c_parts.append(pick(
                            '조종석 모드 불일치로 무기 차단됨, 모드 전환 필요',
                            'Weapons blocked by cockpit mode, switch cockpit mode',
                        ))

                if bool(getattr(combat_snap, 'missile_locked', False)):
                    c_parts.append(pick('미사일 조준 완료', 'Missile locked'))
                elif bool(getattr(combat_snap, 'missile_locking', False)):
                    c_parts.append(pick('미사일 조준 중', 'Missile locking'))

                if raw_weapons and hardpoints is not False:
                    issue_descs: list[str] = []
                    ready_names: list[str] = []
                    for weap in raw_weapons:
                        wname = _clean_text(getattr(weap, 'name', None)) or pick('무기', 'Weapon')
                        code = getattr(weap, 'status_code', None)
                        wtext = _clean_text(getattr(weap, 'status_text', None))
                        blocked = bool(getattr(weap, 'blocked_by_ui_mode', False))
                        if blocked:
                            issue_descs.append(t('{name} 모드 차단', '{name} mode blocked', name=wname))
                        elif type(code) is int and code in WEAPON_STATUS_ALERTS:
                            _, _, ko_l, en_l = WEAPON_STATUS_ALERTS[code]
                            issue_descs.append(t('{name} {state}', '{name} {state}', name=wname, state=pick(ko_l, en_l)))
                        elif wtext and wtext.casefold() not in ('ready', 'ok', 'in range'):
                            issue_descs.append(f'{wname} {wtext}')
                        else:
                            ready_names.append(wname)

                    if issue_descs:
                        c_parts.append(', '.join(_dedup_preserve(issue_descs)[:4]))
                    if ready_names:
                        uniq_ready = _dedup_preserve(ready_names)
                        if issue_descs:
                            c_parts.append(t(
                                '준비 무기: {names}',
                                'Ready: {names}',
                                names=', '.join(uniq_ready[:3]),
                            ))
                        else:
                            c_parts.append(t(
                                '무기 {cnt}개 준비: {names}',
                                '{weaps} ready: {names}',
                                cnt=len(raw_weapons),
                                weaps=plural_en(len(raw_weapons), 'weapon'),
                                names=', '.join(uniq_ready[:3]),
                            ))
                elif not raw_weapons and hardpoints is None:
                    c_parts.append(pick('전개된 활성 무기 없음', 'No active weapons deployed'))

            if c_parts:
                sections.append(', '.join(c_parts))

        if not sections:
            return pick('표적 및 전투 정보를 확인할 수 없습니다', 'Combat and target status unavailable')
        return '. '.join(sections)
