"""Real-time ship computer HUD message and runtime module-fault monitor.

Consumes verified ``ShipComputerSnapshot`` updates from ``CockpitInfoPanelApp``
(top-right ``logPanel._logStack`` 30-slot ring buffer, active
``middleNotification`` / ``rightNotification`` banners, ``alarmField``,
``flightAlarmField``, ``genericMessage``, ``lifeSupportAlarm``, and alarm state
flags) and emits concise, deduplicated NVDA alerts speaking the game's original
HUD strings verbatim, with bilingual KO/EN mod chrome via ``elite_access.i18n``.

Also tracks live in-flight module malfunction/inoperable messages so the '/'
dashboard and ``Left Alt + M`` message history immediately surface affected
modules even when ``CockpitInternalPanelApp.moduleManagementPanel`` is closed
and before a new Journal ``Loadout`` event is written.
"""
from __future__ import annotations

from collections import deque
import re
import time
from typing import Any

from .i18n import pick, t
from .scanner_echoes import REPEAT_SECONDS, ScannerEchoes


_CONTACT_NOISE_RE = re.compile(
    r'^>?\s*\d+\s+(?:new\s+contacts?|contacts?\s+lost)\s*$',
    re.IGNORECASE,
)
_LEADING_PROMPT_RE = re.compile(r'^[>\s]+')
_BRACKET_TAG_RE = re.compile(r'^\[[A-Za-z0-9_]+\]\s*')
_BRACKET_WRAPPER_RE = re.compile(r'\[([^\[\]]+)\]')
_DUP_BRACKET_RE = re.compile(r'(\[[^\[\]]+\])(?:\s+\1)+', re.IGNORECASE)
_SPACES_RE = re.compile(r'\s+')
_REPAIR_SEQ_RE = re.compile(
    r'repair\s+sequence\s+success\s*:\s*(\d+)\s+modules?\s+repaired',
    re.IGNORECASE,
)
_MODULE_MALFUNCTION_RE = re.compile(
    r'^module\s+malfunction\s*[:\-]\s*(.+)$',
    re.IGNORECASE,
)
_MODULE_INOPERABLE_RE = re.compile(
    r'^(.+?)\s+(?:inoperable|offline|destroyed|disabled)$',
    re.IGNORECASE,
)
_MODULE_ONLINE_RE = re.compile(
    r'^(.+?)\s+(?:online|restored|operational|repaired)$',
    re.IGNORECASE,
)
_OXYGEN_MMSS_RE = re.compile(r'^(\d{1,2}):(\d{2})$')

# Priority and category classification rules (longer / more-specific substrings first).
# Spoken text is ALWAYS the cleaned original game HUD string verbatim.
# Tuple: (substring_lower, priority, category_key)
_PRIORITY_RULES: tuple[tuple[str, int, str], ...] = (
    ('frame shift drive operating beyond safety limits', 80, 'sc:fsd_overcharge'),
    ('frame shift drive supercharged', 60, 'sc:fsd_supercharged'),
    ('emergency drop', 80, 'sc:emergency_drop'),
    ('canopy compromised', 80, 'sc:canopy_damaged'),
    ('canopy critical', 90, 'sc:canopy_critical'),
    ('canopy breached', 100, 'sc:canopy_breached'),
    ('atmosphere restored', 60, 'sc:atmosphere_restored'),
    ('power capacity exceeded', 85, 'sc:power_exceeded'),
    ('modules disabled', 85, 'sc:modules_disabled'),
    ('main fuel tank drained', 95, 'sc:fuel_drained'),
    ('fuel reserves', 80, 'sc:fuel_reserves'),
    ('jump exceeds drive fuel use limit', 75, 'sc:jump_fuel_limit'),
    ('system permit required', 70, 'sc:permit_required'),
    ('route plotting failed', 70, 'sc:route_failed'),
    ('route unavailable', 70, 'sc:route_failed'),
    ('align with ship trajectory', 65, 'sc:align_trajectory'),
    ('align with escape vector', 75, 'sc:align_escape'),
    ('align with target', 70, 'sc:align_target'),
    ('throttle up to engage', 70, 'sc:throttle_up'),
    ('drive charging', 50, 'sc:fsd_charging'),
    ('fsd cancelled', 60, 'sc:fsd_cancelled'),
    ('frame shift cancelled', 60, 'sc:fsd_cancelled'),
    ('too close', 80, 'sc:too_close'),
    ('gravity well', 55, 'sc:gravity_well'),
    ('supercruise overcharge active', 75, 'sc:sco_active'),
    ('supercruise overcharge disengaged', 60, 'sc:sco_off'),
    ('supercruise overcharge', 75, 'sc:sco_active'),
    ('overcharge active', 75, 'sc:sco_active'),
    ('overcharge disengaged', 60, 'sc:sco_off'),
    ('high fuel usage', 80, 'sc:high_fuel_usage'),
    ('supercruise assist: throttle to blue', 65, 'sc:sc_assist_throttle'),
    ('throttle to blue zone', 65, 'sc:sc_assist_throttle'),
    ('supercruise assist: align with target', 65, 'sc:sc_assist_align'),
    ('supercruise assist deactivated', 60, 'sc:sc_assist_off'),
    ('supercruise assist disengaged', 60, 'sc:sc_assist_off'),
    ('supercruise assist waiting', 55, 'sc:sc_assist_wait'),
    ('orbit established', 65, 'sc:orbit_established'),
    ('supercruise assist active', 55, 'sc:sc_assist'),
    ('dropping from orbital cruise', 60, 'sc:orbital_drop'),
    ('glide failed, too shallow', 75, 'sc:glide_failed'),
    ('glide failed, too steep', 75, 'sc:glide_failed'),
    ('glide failed', 75, 'sc:glide_failed'),
    ('glide aborting', 75, 'sc:glide_aborted'),
    ('glide aborted', 75, 'sc:glide_aborted'),
    ('bounty gained: blocking landing pad', 90, 'sc:pad_bounty'),
    ('fine gained: blocking landing pad', 85, 'sc:pad_fine'),
    ('shield generator attack', 85, 'sc:sgen_attack'),
    ('slow down', 75, 'sc:slow_down'),
    ('impact', 85, 'sc:impact'),
    ('proximity', 80, 'sc:proximity'),
    ('incoming missile', 90, 'sc:missile'),
    ('missile', 90, 'sc:missile'),
    ('cargo scan detected', 70, 'sc:cargo_scan'),
    ('manifest scan', 70, 'sc:cargo_scan'),
    ('ship scan detected', 65, 'sc:scan_detected'),
    ('scan detected', 65, 'sc:scan_detected'),
    ('trespass', 85, 'sc:trespass'),
    ('loitering', 85, 'sc:loitering'),
    ('fine incurred', 75, 'sc:fine'),
    ('bounty incurred', 85, 'sc:bounty'),
    ('reboot/repair', 65, 'sc:reboot_repair'),
    ('cannot comply', 65, 'sc:cannot_comply'),
    ('cargo bay full', 70, 'sc:cargo_full'),
    ('no target selected', 55, 'sc:no_target'),
    ('out of range', 60, 'sc:out_of_range'),
)

# Priority classification for FSD-blocked reasons (only matched when combined with an
# FSD/jump/cancel context, NOT on routine toggle log entries like '>Landing Gear Deployed').
_FSD_BLOCK_PRIORITY_RULES: tuple[tuple[str, int, str], ...] = (
    ('target obscured', 75, 'sc:target_obscured'),
    ('exceeds drive fuel', 75, 'sc:jump_fuel_limit'),
    ('insufficient fuel', 75, 'sc:insufficient_fuel'),
    ('permit', 75, 'sc:permit_required'),
    ('align with', 70, 'sc:align_target'),
    ('throttle', 70, 'sc:throttle_up'),
    ('hardpoints', 70, 'sc:hardpoints_block'),
    ('landing gear', 70, 'sc:gear_block'),
    ('cargo scoop', 70, 'sc:scoop_block'),
    ('mass locked', 70, 'sc:mass_locked'),
)
_FSD_BLOCK_CONTEXT_HINTS = ('frame shift', 'fsd', 'cancel', 'cannot', 'jump', 'inhibit', 'engage', 'retract')
_FSD_MASS_INHIBITED_RE = re.compile(r'inhibited\s+by\s+(?:a\s+)?factor\s+of\s+(\d+)', re.IGNORECASE)

# Messages already spoken by Status.json / Journal handlers; suppress duplicate HUD echo.
_DUPLICATE_STATUS_TEXTS = frozenset({
    'assist off',
    'assist on',
    'flight assist off',
    'flight assist on',
    'landing gear deployed',
    'landing gear retracted',
    'cargo scoop deployed',
    'cargo scoop retracted',
    'hardpoints deployed',
    'hardpoints retracted',
    'mass locked',
    'silent running',
    'taking heat damage',
    'temperature critical',
    'frame shift operational',
    'frame shift drive operational',
    'frame shift online',
    'frame shift drive online',
    'shields offline',
    'auto launch complete',
    'hyperspace dethrottle engaged',
    'glide engaged',
    'glide complete',
})
_DUPLICATE_STATUS_PREFIXES = (
    'preparing to jump to ',
)
_CHATTER_TEXTS = frozenset({
    'discovered new signal source',
    'fragment processed',
})
# Flight-only proximity/impact/nav alerts that are invalid while docked or before cockpit load settles.
_FLIGHT_ALARM_KEYS = frozenset({
    'sc:impact',
    'sc:proximity',
    'sc:proximity_danger',
    'sc:slow_down',
    'sc:nav_alarm',
})

# Non-module subjects that must NEVER be recorded as disabled ship modules.
_NON_MODULE_FAULT_SUBJECTS = frozenset({
    'ship', 'all', 'system', 'systems', 'module', 'modules',
    'shield', 'shields', 'target', 'limpet', 'drone', 'fighter',
    'skimmer', 'flight assist', 'assist', 'atmosphere', 'turret', 'srv',
    'hardpoints', 'landing gear', 'cargo scoop', 'silent running',
    'night vision', 'lights', 'beacon', 'wing beacon',
})
_NON_MODULE_FAULT_SUFFIXES = (' limpet', ' drone', ' fighter', ' skimmer')


def clean_ship_computer_text(raw: str | None) -> str | None:
    if not isinstance(raw, str) or '\0' in raw:
        return None
    cleaned = _SPACES_RE.sub(' ', raw.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ')).strip()
    cleaned = _LEADING_PROMPT_RE.sub('', cleaned).strip()
    cleaned = _BRACKET_TAG_RE.sub('', cleaned).strip()
    if not cleaned or cleaned.startswith('$') or cleaned.startswith('&'):
        return None
    return cleaned


def clean_objective_text(raw: str | None) -> str | None:
    """Clean tutorial/objective/headlocked HUD text while preserving keybinding brackets like [I], [A], [.]."""
    if not isinstance(raw, str) or '\0' in raw:
        return None
    cleaned = _SPACES_RE.sub(' ', raw.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ')).strip()
    if not cleaned or cleaned.startswith('$') or cleaned.startswith('&'):
        return None
    cleaned = _DUP_BRACKET_RE.sub(r'\1', cleaned)
    return cleaned


def _normalize_prompt_for_dedup(text: str | None) -> str:
    """Normalize objective/headlocked text by unwrapping [KEY] brackets and collapsing whitespace/case."""
    if not isinstance(text, str):
        return ''
    unwrapped = _BRACKET_WRAPPER_RE.sub(r'\1', text)
    return _SPACES_RE.sub(' ', unwrapped).strip().casefold()


def _matches_any_objective_prompt(hl_norm: str, obj_norms: set[str]) -> bool:
    if not hl_norm:
        return False
    if hl_norm in obj_norms:
        return True
    if len(hl_norm) >= 6:
        for on in obj_norms:
            if on and hl_norm in on:
                return True
    return False


def _normalize_objectives(raw_items: Any) -> tuple[dict[str, Any], ...]:
    if not raw_items:
        return ()
    out: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        label = clean_objective_text(raw.get('label'))
        if not label:
            continue
        out.append({
            'label': label,
            'is_child': bool(raw.get('is_child')),
            'progress': clean_objective_text(raw.get('progress')),
            'time_remaining': clean_objective_text(raw.get('time_remaining')),
            'outcome': clean_objective_text(raw.get('outcome')),
            'succeeded': bool(raw.get('succeeded')),
            'failed': bool(raw.get('failed')),
        })
    return tuple(out)


def _format_objective_item(item: dict[str, Any], *, include_status: bool = False) -> str:
    text = item['label']
    progress = item.get('progress')
    if progress and progress not in text:
        text = f'{text} {progress}' if text.endswith(':') else f'{text} ({progress})'
    if include_status:
        time_rem = item.get('time_remaining')
        if time_rem:
            text += t(', 남은 시간 {rem}', ', {rem} remaining', rem=time_rem)
        outcome = item.get('outcome')
        if item.get('succeeded'):
            text += f', {outcome}' if outcome else pick(', 완료', ', completed')
        elif item.get('failed'):
            text += f', {outcome}' if outcome else pick(', 실패', ', failed')
        elif outcome:
            text += f', {outcome}'
    return text


def _format_objectives_group(items: tuple[dict[str, Any], ...], *, include_status: bool = False) -> str | None:
    if not items:
        return None
    groups: list[tuple[str | None, list[str]]] = []
    for item in items:
        formatted = _format_objective_item(item, include_status=include_status)
        if not item.get('is_child'):
            groups.append((formatted, []))
        elif groups:
            groups[-1][1].append(formatted)
        else:
            groups.append((None, [formatted]))
    parts: list[str] = []
    for heading, children in groups:
        if heading and children:
            parts.append(f'{heading}. {", ".join(children)}')
        elif heading:
            parts.append(heading)
        elif children:
            parts.append(', '.join(children))
    return '. '.join(parts) if parts else None


def is_benign_contact_chatter(text: str) -> bool:
    return bool(_CONTACT_NOISE_RE.match(text.strip()))


def _clean_module_name(raw_name: str) -> str:
    return _SPACES_RE.sub(' ', raw_name).strip().strip(':.- ')


def is_safe_disengage_text(raw: str | None) -> bool:
    cleaned = clean_ship_computer_text(raw)
    if not cleaned:
        return False
    low = cleaned.lower()
    if 'safe disengage' in low:
        return True
    return 'disengage' in low and ('press' in low or 'ready' in low)


def _is_non_module_subject(raw_mod: str) -> bool:
    low = raw_mod.strip().lower()
    if not low or low in _NON_MODULE_FAULT_SUBJECTS:
        return True
    return any(low.endswith(sfx) for sfx in _NON_MODULE_FAULT_SUFFIXES)


def _format_fault_entry(mod_name: str, fault_kind: str) -> str:
    if fault_kind == 'power_exceeded':
        return pick('전력 초과로 일부 모듈 비활성', 'Modules disabled (power capacity exceeded)')
    if fault_kind == 'inoperable':
        return t('{mod} 비활성', '{mod} inoperable', mod=mod_name)
    return t('{mod} 오작동', '{mod} malfunction', mod=mod_name)


def translate_ship_computer_message(
    raw: str | None,
    *,
    source: str = 'log',
    verbosity: str = 'normal',
    suppress_safe_disengage: bool = False,
    nearby_ship_confirmed: bool = False,
) -> tuple[str, int, str, tuple[str, str, str] | None] | None:
    """Classify a live ship computer HUD string into ``(verbatim_text, prio, key, fault_op)``.

    Speaks the cleaned game HUD string verbatim without forced translation.
    ``fault_op`` is ``('fault', mod_name, fault_kind)`` when a module malfunctions or goes
    offline/inoperable, ``('clear', mod_name, '')`` when a module comes back online,
    ``('clear_all', '', '')`` when a repair sequence succeeds, or ``None``.
    Returns ``None`` when the string should be suppressed as noise/duplicate.
    """
    cleaned = clean_ship_computer_text(raw)
    if not cleaned:
        return None
    low = cleaned.lower()

    if is_benign_contact_chatter(cleaned) or low in _CHATTER_TEXTS:
        if verbosity == 'verbose':
            return (cleaned, 10, 'sc:contact', None)
        return None

    # Suppress exact routine toggle / Status / Journal echoes across all sources.
    if low in _DUPLICATE_STATUS_TEXTS or any(low.startswith(pfx) for pfx in _DUPLICATE_STATUS_PREFIXES):
        return None

    if low == 'prox':
        return (cleaned, 80, 'sc:proximity', None)

    # Repair Sequence Success: N Modules Repaired
    if _REPAIR_SEQ_RE.search(cleaned):
        return (cleaned, 65, 'sc:repair_seq', ('clear_all', '', ''))

    # Module Malfunction: <Module>
    m_mal = _MODULE_MALFUNCTION_RE.match(cleaned)
    if m_mal:
        mod_name = _clean_module_name(m_mal.group(1))
        if mod_name:
            return (cleaned, 85, f'sc:mod_malfunction:{mod_name.casefold()}', ('fault', mod_name, 'malfunction'))
        return (cleaned, 85, 'sc:mod_malfunction', None)

    # <Module> Inoperable / Offline / Destroyed / Disabled
    m_inop = _MODULE_INOPERABLE_RE.match(cleaned)
    if m_inop and len(m_inop.group(1)) <= 48:
        raw_mod = _clean_module_name(m_inop.group(1))
        if raw_mod and not _is_non_module_subject(raw_mod):
            return (cleaned, 90, f'sc:mod_inop:{raw_mod.casefold()}', ('fault', raw_mod, 'inoperable'))

    # <Module> Online / Restored / Operational / Repaired
    m_on = _MODULE_ONLINE_RE.match(cleaned)
    if m_on and len(m_on.group(1)) <= 48:
        raw_mod = _clean_module_name(m_on.group(1))
        if raw_mod and not _is_non_module_subject(raw_mod):
            return (cleaned, 60, f'sc:mod_online:{raw_mod.casefold()}', ('clear', raw_mod, ''))

    if is_safe_disengage_text(cleaned):
        if suppress_safe_disengage:
            return None
        return (cleaned, 80, 'flight:safe_disengage', None)

    # Disruptive mass-lock during Supercruise charge (e.g. 'Frame shift inhibited by a factor of 23: disruptive mass').
    # Only attribute to a nearby ship when confirmed by live 3D radar ship contacts; otherwise stay neutral
    # because nearby planetary/station/ring mass or unverified context should not falsely claim a large ship.
    m_inhib = _FSD_MASS_INHIBITED_RE.search(cleaned)
    if m_inhib:
        factor = int(m_inhib.group(1))
        if factor >= 10:
            if nearby_ship_confirmed:
                msg = pick(
                    f'주변 함선 질량 방해 {factor}배로 슈퍼크루즈 충전이 매우 느립니다. '
                    f'FSD를 취소해 함선에서 멀어지거나 다른 성계로 성간 도약하세요',
                    f'Nearby ship mass disruption factor of {factor}, supercruise charge is severely slowed. '
                    f'Cancel FSD and boost away or high-wake to another star system',
                )
            else:
                msg = pick(
                    f'질량 방해 {factor}배로 슈퍼크루즈 충전이 매우 느립니다. '
                    f'FSD를 취소해 주변 천체나 함선에서 멀어지거나 다른 성계로 성간 도약하세요',
                    f'Mass disruption factor of {factor}, supercruise charge is severely slowed. '
                    f'Cancel FSD and move clear or high-wake to another star system',
                )
            return (msg, 92, 'sc:mass_inhibited', None)
        if nearby_ship_confirmed:
            msg = pick(
                f'주변 함선 질량 방해 {factor}배로 슈퍼크루즈 충전이 느려졌습니다. 함선에서 멀어지거나 성간 도약하세요',
                f'Nearby ship mass disruption factor of {factor}, supercruise charge slowed. Boost away or high-wake',
            )
        else:
            msg = pick(
                f'질량 방해 {factor}배로 슈퍼크루즈 충전이 느려졌습니다. 멀어지거나 다른 성계로 성간 도약하세요',
                f'Mass disruption factor of {factor}, supercruise charge slowed. Move clear or high-wake',
            )
        return (msg, 78, 'sc:mass_inhibited', None)

    # FSD-blocked specific messages (e.g. 'Frame Shift Cancelled: Destination target obscured').
    if any(ctx in low for ctx in _FSD_BLOCK_CONTEXT_HINTS):
        for needle, prio, key in _FSD_BLOCK_PRIORITY_RULES:
            if needle in low:
                if verbosity == 'quiet' and prio < 75:
                    return None
                return (cleaned, prio, key, None)

    for needle, prio, key in _PRIORITY_RULES:
        if needle in low:
            # FlightStateMonitor already owns Supercruise SLOW DOWN / IMPACT callouts.
            if suppress_safe_disengage and key in ('sc:slow_down', 'sc:impact'):
                return None
            if verbosity == 'quiet' and prio < 75:
                return None
            fault_op = (
                ('fault', '__power_exceeded__', 'power_exceeded')
                if key in ('sc:power_exceeded', 'sc:modules_disabled')
                else None
            )
            return (cleaned, prio, key, fault_op)

    if verbosity == 'quiet':
        return None
    prio = 65 if source in ('middle', 'right', 'alarm', 'generic') else 50
    return (cleaned, prio, f'sc:{source}', None)


class ShipComputerMonitor:
    """Stateful edge detector for live ``ShipComputerSnapshot`` updates."""

    def __init__(
        self,
        *,
        repeat_cooldown_s: float = 6.0,
        history_limit: int = 8,
        objectives_cache_ttl_s: float = 180.0,
    ) -> None:
        self._repeat_cooldown_s = float(repeat_cooldown_s)
        self._objectives_cache_ttl_s = max(1.0, float(objectives_cache_ttl_s))
        self._seeded = False
        self._last_log_index: int | None = None
        self._last_middle_text: str | None = None
        self._last_right_text: str | None = None
        self._last_alarm_text: str | None = None
        self._last_flight_alarm_text: str | None = None
        self._last_generic_text: str | None = None
        self._life_support_active = False
        self._life_support_last_bucket: int | None = None
        self._prev_nav_alarm = 0
        self._prev_prox_alarm = 0
        self._prox_active_since: float | None = None
        self._prox_last_active_at: float | None = None
        self._prox_zero_streak = 0
        self._prox_text_zero_streak = 0
        self._prox_episode_max_level = 0
        self._prox_episode_impact_spoken = False
        self._prox_last_spoken_at: float = -1e9
        self._impact_last_spoken_at: float = -1e9
        self._last_impact_mono: float | None = None
        self._flight_alarms_suppressed_now = False
        self._prev_missile_alarm = 0
        self._last_spoken_by_key: dict[str, tuple[str, float]] = {}
        self._last_spoken_raw: dict[str, float] = {}
        self._scanner_echoes = ScannerEchoes()
        # Structured live faults: mod_key_casefold -> (original_mod_name, fault_kind)
        self._runtime_faults: dict[str, tuple[str, str]] = {}
        self._history: deque[str] = deque(maxlen=max(4, int(history_limit)))
        # Live tutorial / scenario objectives and overlays.
        self._active_objectives: tuple[dict[str, Any], ...] = ()
        self._cached_objectives: tuple[dict[str, Any], ...] = ()
        self._cached_objectives_at: float | None = None
        self._last_banner_mono: float | None = None
        self._last_update_mono: float | None = None
        self._using_custom_clock: bool = False
        # label_casefold -> (is_child, original_label, succeeded, failed, progress)
        self._announced_objectives: dict[str, tuple[bool, str, bool, bool, str | None]] = {}
        self._active_headlocked_text: str | None = None
        self._last_headlocked_text: str | None = None
        self._last_headlocked_norm: str = ''
        self._active_checklist: tuple[str, ...] = ()
        self._last_checklist_sig: tuple[str, ...] = ()
        self._active_control_info: str | None = None
        self._last_control_info: str | None = None

    @property
    def last_log_index(self) -> int | None:
        return self._last_log_index

    def reset(self) -> None:
        self._seeded = False
        self._last_log_index = None
        self._last_middle_text = None
        self._last_right_text = None
        self._last_alarm_text = None
        self._last_flight_alarm_text = None
        self._last_generic_text = None
        self._life_support_active = False
        self._life_support_last_bucket = None
        self._prev_nav_alarm = 0
        self._prev_prox_alarm = 0
        self._prox_active_since = None
        self._prox_last_active_at = None
        self._prox_zero_streak = 0
        self._prox_text_zero_streak = 0
        self._prox_episode_max_level = 0
        self._prox_episode_impact_spoken = False
        self._prox_last_spoken_at = -1e9
        self._impact_last_spoken_at = -1e9
        self._last_impact_mono = None
        self._flight_alarms_suppressed_now = False
        self._prev_missile_alarm = 0
        self._last_spoken_by_key.clear()
        self._last_spoken_raw.clear()
        self._scanner_echoes = ScannerEchoes()
        self._runtime_faults.clear()
        self._history.clear()
        self._active_objectives = ()
        self._cached_objectives = ()
        self._cached_objectives_at = None
        self._last_banner_mono = None
        self._last_update_mono = None
        self._using_custom_clock = False
        self._announced_objectives.clear()
        self._active_headlocked_text = None
        self._last_headlocked_text = None
        self._last_headlocked_norm = ''
        self._active_checklist = ()
        self._last_checklist_sig = ()
        self._active_control_info = None
        self._last_control_info = None

    def active_objectives(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(item) for item in self._active_objectives)

    def proximity_active(self) -> bool:
        return self._prev_prox_alarm > 0

    def recent_impact(self, *, now_mono: float | None = None, within_s: float = 4.0) -> bool:
        if self._last_impact_mono is None:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        return 0.0 <= (now - self._last_impact_mono) <= float(within_s)

    def _get_recent_cached_objectives(self, *, now_mono: float | None = None) -> tuple[dict[str, Any], ...]:
        if not self._cached_objectives or self._cached_objectives_at is None:
            return ()
        if now_mono is not None:
            ref_now = float(now_mono)
        elif self._using_custom_clock and self._last_update_mono is not None:
            ref_now = self._last_update_mono
        else:
            ref_now = time.monotonic()
        age = ref_now - self._cached_objectives_at
        if 0.0 <= age <= self._objectives_cache_ttl_s:
            return self._cached_objectives
        return ()

    def format_objectives_summary(
        self,
        *,
        snapshot: Any = None,
        now_mono: float | None = None,
    ) -> str:
        """Format live objectives, headlocked tutorial prompt, and Training checklist (Left Alt + O)."""
        objs = self._active_objectives
        hl = self._active_headlocked_text
        chk = self._active_checklist
        cinfo = self._active_control_info
        if snapshot is not None:
            if not objs:
                objs = _normalize_objectives(getattr(snapshot, 'objectives', ()))
            if not hl:
                hl = clean_objective_text(getattr(snapshot, 'headlocked_text', None))
            if not chk:
                raw_chk = getattr(snapshot, 'tutorial_checklist', ()) or ()
                chk = tuple(c for c in (clean_objective_text(x) for x in raw_chk) if c)
            if not cinfo:
                cinfo = clean_objective_text(getattr(snapshot, 'tutorial_control_info', None))

        if not objs and not hl and not chk and not cinfo:
            objs = self._get_recent_cached_objectives(now_mono=now_mono)

        parts: list[str] = []
        obj_norms = {_normalize_prompt_for_dedup(it['label']) for it in objs}
        obj_body = _format_objectives_group(objs, include_status=True)
        if obj_body:
            parts.append(t('목표: {body}', 'Objectives: {body}', body=obj_body))
        if hl and not _matches_any_objective_prompt(_normalize_prompt_for_dedup(hl), obj_norms):
            parts.append(hl)
        if chk:
            parts.append(t(
                '훈련 안내: {items}',
                'Training checklist: {items}',
                items=', '.join(chk[:8]),
            ))
        if cinfo:
            parts.append(cinfo)
        if not parts:
            return pick(
                '현재 진행 중인 목표나 튜토리얼 안내가 없습니다',
                'No active objectives or tutorial prompts',
            )
        return '. '.join(parts)

    def clear_runtime_faults(self) -> None:
        """Clear runtime module-fault flags after RepairAll / RebootRepair / Docked."""
        self._runtime_faults.clear()

    def runtime_module_faults(self) -> tuple[str, ...]:
        return tuple(
            _format_fault_entry(mod_name, fault_kind)
            for mod_name, fault_kind in self._runtime_faults.values()
        )

    def recent_messages(self, limit: int = 5) -> tuple[str, ...]:
        items = list(self._history)
        return tuple(items[-max(1, int(limit)):])

    def format_recent_summary(self, *, limit: int = 4) -> str:
        parts: list[str] = []
        faults = self.runtime_module_faults()
        if faults:
            parts.append(t(
                '실시간 모듈 이상: {faults}',
                'Live module faults: {faults}',
                faults=', '.join(faults[:4]),
            ))
        msgs = self.recent_messages(limit=limit)
        if msgs:
            parts.append(t(
                '최근 함선 메시지: {msgs}',
                'Recent ship messages: {msgs}',
                msgs=' / '.join(reversed(msgs)),
            ))
        if not parts:
            return pick(
                '최근 함선 컴퓨터 메시지나 실시간 모듈 이상이 없습니다',
                'No recent ship computer messages or live module faults',
            )
        return '. '.join(parts)

    def _apply_fault_op(self, fault_op: tuple[str, str, str] | None) -> None:
        if fault_op is None:
            return
        op, mod_name, fault_kind = fault_op
        if op == 'clear_all':
            self._runtime_faults.clear()
        elif op == 'clear' and mod_name:
            self._runtime_faults.pop(mod_name.casefold(), None)
        elif op == 'fault' and mod_name and fault_kind:
            self._runtime_faults[mod_name.casefold()] = (mod_name, fault_kind)

    def _emit(
        self,
        alerts: list[tuple[str, int, str]],
        text: str,
        priority: int,
        key: str,
        now: float,
        *,
        raw_text: str | None = None,
        record_history: bool = True,
        prox_state: int = 0,
        proximity_audio_active: bool = False,
    ) -> bool:
        if getattr(self, '_flight_alarms_suppressed_now', False) and key in _FLIGHT_ALARM_KEYS:
            return False
        bypass_cooldown = False
        if key == 'sc:impact':
            self._last_impact_mono = now
            self._prox_text_zero_streak = 0
            if getattr(self, '_suppress_impact_speech_now', False):
                self._prox_episode_impact_spoken = True
                return False
            if proximity_audio_active:
                if self._prox_episode_impact_spoken:
                    return False
                bypass_cooldown = True
            else:
                if not self._prox_episode_impact_spoken:
                    bypass_cooldown = True
                else:
                    if (now - self._impact_last_spoken_at) < max(5.0, self._repeat_cooldown_s):
                        return False
                    bypass_cooldown = True
        elif key in ('sc:proximity', 'sc:proximity_danger'):
            self._prox_text_zero_streak = 0
            eff_lvl = 2 if (key == 'sc:proximity_danger' or prox_state >= 2) else 1
            is_escalation = eff_lvl > self._prox_episode_max_level
            if proximity_audio_active:
                if not is_escalation:
                    return False
                bypass_cooldown = True
            else:
                if is_escalation:
                    bypass_cooldown = True
                else:
                    if (now - self._prox_last_spoken_at) < max(5.0, self._repeat_cooldown_s):
                        return False
                    bypass_cooldown = True

        raw_key = clean_ship_computer_text(raw_text)
        raw_norm = raw_key.lower() if raw_key else None
        if not bypass_cooldown:
            raw_wait, wait = max(12.0, self._repeat_cooldown_s), self._repeat_cooldown_s
            if getattr(self, '_scanner_open_now', False):
                # Each try to zoom in the FSS can fail with the same words, and each failure matters.
                raw_wait, wait = REPEAT_SECONDS, min(wait, REPEAT_SECONDS)
            if raw_norm is not None:
                prev_raw_ts = self._last_spoken_raw.get(raw_norm)
                if prev_raw_ts is not None and (now - prev_raw_ts) < raw_wait:
                    return False
            prev = self._last_spoken_by_key.get(key)
            if prev is not None and prev[0] == text and (now - prev[1]) < wait:
                return False

        self._last_spoken_by_key[key] = (text, now)
        if raw_norm is not None:
            if len(self._last_spoken_raw) >= 64 and raw_norm not in self._last_spoken_raw:
                oldest_key = min(self._last_spoken_raw, key=self._last_spoken_raw.__getitem__)
                self._last_spoken_raw.pop(oldest_key, None)
            self._last_spoken_raw[raw_norm] = now
        if key == 'sc:impact':
            self._prox_episode_impact_spoken = True
            self._impact_last_spoken_at = now
        elif key in ('sc:proximity', 'sc:proximity_danger'):
            eff_lvl = 2 if (key == 'sc:proximity_danger' or prox_state >= 2) else 1
            self._prox_episode_max_level = max(self._prox_episode_max_level, eff_lvl)
            self._prox_last_spoken_at = now
        if record_history and (not self._history or self._history[-1] != text):
            self._history.append(text)
        alerts.append((text, priority, key))
        return True

    def _parse_oxygen_seconds(self, raw_time: str | None) -> int | None:
        cleaned = clean_ship_computer_text(raw_time)
        if not cleaned:
            return None
        m = _OXYGEN_MMSS_RE.match(cleaned)
        if not m:
            return None
        return int(m.group(1)) * 60 + int(m.group(2))

    def update(
        self,
        snapshot: Any,
        *,
        docked: bool = False,
        verbosity: str = 'normal',
        suppress_safe_disengage: bool = False,
        proximity_audio_active: bool = False,
        suppress_impact_speech: bool = False,
        suppress_flight_alarms: bool = False,
        nearby_ship_confirmed: bool = False,
        scanner_open: bool = False,
        now_mono: float | None = None,
    ) -> list[tuple[str, int, str]]:
        """Process one verified ``ShipComputerSnapshot`` and return ``(text, priority, key)`` alerts."""
        if snapshot is None:
            return []
        self._suppress_impact_speech_now = bool(suppress_impact_speech)
        self._scanner_open_now = bool(scanner_open)
        flight_alarms_suppressed = bool(docked or suppress_flight_alarms)
        self._flight_alarms_suppressed_now = flight_alarms_suppressed
        self._using_custom_clock = now_mono is not None
        now = time.monotonic() if now_mono is None else float(now_mono)
        self._last_update_mono = now
        alerts: list[tuple[str, int, str]] = []
        prox_state = 0 if flight_alarms_suppressed else max(0, int(getattr(snapshot, 'proximity_alarm_state', 0) or 0))
        saw_prox_or_impact_text = False

        if flight_alarms_suppressed:
            self._life_support_active = False
            self._life_support_last_bucket = None

        curr_idx = getattr(snapshot, 'log_last_index', None)
        new_entries = tuple(getattr(snapshot, 'new_log_entries', ()) or ())

        # Seed initial log cursor silently once a valid log_last_index is observed.
        if not self._seeded:
            if type(curr_idx) is int:
                self._seeded = True
                self._last_log_index = curr_idx
            for raw in new_entries:
                tr = translate_ship_computer_message(
                    raw, source='log', verbosity=verbosity,
                    suppress_safe_disengage=suppress_safe_disengage,
                    nearby_ship_confirmed=nearby_ship_confirmed,
                )
                if tr is not None and not (flight_alarms_suppressed and tr[2] in _FLIGHT_ALARM_KEYS):
                    self._history.append(tr[0])
            # Still surface already-active critical alerts (life support / active banners) on first read.
        else:
            if type(curr_idx) is int:
                self._last_log_index = curr_idx
            for raw in new_entries:
                tr = translate_ship_computer_message(
                    raw, source='log', verbosity=verbosity,
                    suppress_safe_disengage=suppress_safe_disengage,
                    nearby_ship_confirmed=nearby_ship_confirmed,
                )
                if tr is None:
                    continue
                msg_text, prio, key, fault_op = tr
                if key in ('sc:proximity', 'sc:impact'):
                    saw_prox_or_impact_text = True
                self._apply_fault_op(fault_op)
                if self._scanner_echoes.is_echo(clean_ship_computer_text(raw), now):
                    continue
                self._emit(
                    alerts, msg_text, prio, key, now,
                    raw_text=raw,
                    prox_state=prox_state,
                    proximity_audio_active=proximity_audio_active,
                )

        # Active center / right NotificationQueue banners (already visibility-gated by reader).
        mid_raw = clean_ship_computer_text(getattr(snapshot, 'middle_notification', None))
        if mid_raw:
            if mid_raw != self._last_middle_text:
                self._last_middle_text = mid_raw
                tr = translate_ship_computer_message(
                    mid_raw, source='middle', verbosity=verbosity,
                    suppress_safe_disengage=suppress_safe_disengage,
                    nearby_ship_confirmed=nearby_ship_confirmed,
                )
                if tr is not None:
                    if tr[2] in ('sc:proximity', 'sc:impact'):
                        saw_prox_or_impact_text = True
                    self._apply_fault_op(tr[3])
                    spoken = self._emit(
                        alerts, tr[0], max(tr[1], 65), tr[2], now,
                        raw_text=mid_raw,
                        prox_state=prox_state,
                        proximity_audio_active=proximity_audio_active,
                    )
                    if spoken:
                        self._scanner_echoes.note(mid_raw, now)
        else:
            self._last_middle_text = None

        right_raw = clean_ship_computer_text(getattr(snapshot, 'right_notification', None))
        if right_raw:
            if right_raw != self._last_right_text:
                self._last_right_text = right_raw
                tr = translate_ship_computer_message(
                    right_raw, source='right', verbosity=verbosity,
                    suppress_safe_disengage=suppress_safe_disengage,
                    nearby_ship_confirmed=nearby_ship_confirmed,
                )
                if tr is not None:
                    if tr[2] in ('sc:proximity', 'sc:impact'):
                        saw_prox_or_impact_text = True
                    self._apply_fault_op(tr[3])
                    spoken = self._emit(
                        alerts, tr[0], max(tr[1], 65), tr[2], now,
                        raw_text=right_raw,
                        prox_state=prox_state,
                        proximity_audio_active=proximity_audio_active,
                    )
                    if spoken:
                        self._scanner_echoes.note(right_raw, now)
        else:
            self._last_right_text = None

        # Active alarmField / flightAlarmField / genericMessage texts.
        alarm_raw = clean_ship_computer_text(getattr(snapshot, 'alarm_text', None))
        if alarm_raw:
            if alarm_raw != self._last_alarm_text:
                self._last_alarm_text = alarm_raw
                tr = translate_ship_computer_message(
                    alarm_raw, source='alarm', verbosity=verbosity,
                    suppress_safe_disengage=suppress_safe_disengage,
                    nearby_ship_confirmed=nearby_ship_confirmed,
                )
                if tr is not None:
                    if tr[2] in ('sc:proximity', 'sc:impact'):
                        saw_prox_or_impact_text = True
                    self._apply_fault_op(tr[3])
                    if tr[2] == 'sc:proximity' and prox_state >= 2 and self._prox_episode_max_level == 1:
                        # Escalation from Level 1 -> Level 2 speaks a distinct danger cue.
                        self._emit(
                            alerts,
                            pick('근접 충돌 위험', 'Proximity danger'),
                            85, 'sc:proximity_danger', now,
                            raw_text=alarm_raw,
                            prox_state=prox_state,
                            proximity_audio_active=proximity_audio_active,
                        )
                    else:
                        self._emit(
                            alerts, tr[0], max(tr[1], 80), tr[2], now,
                            raw_text=alarm_raw,
                            prox_state=prox_state,
                            proximity_audio_active=proximity_audio_active,
                        )
        else:
            self._last_alarm_text = None

        flight_alarm_raw = clean_ship_computer_text(getattr(snapshot, 'flight_alarm_text', None))
        if flight_alarm_raw:
            if flight_alarm_raw != self._last_flight_alarm_text:
                self._last_flight_alarm_text = flight_alarm_raw
                tr = translate_ship_computer_message(
                    flight_alarm_raw, source='flight_alarm', verbosity=verbosity,
                    suppress_safe_disengage=suppress_safe_disengage,
                    nearby_ship_confirmed=nearby_ship_confirmed,
                )
                if tr is not None:
                    if tr[2] in ('sc:proximity', 'sc:impact'):
                        saw_prox_or_impact_text = True
                    self._apply_fault_op(tr[3])
                    self._emit(
                        alerts, tr[0], max(tr[1], 75), tr[2], now,
                        raw_text=flight_alarm_raw,
                        prox_state=prox_state,
                        proximity_audio_active=proximity_audio_active,
                    )
        else:
            self._last_flight_alarm_text = None

        generic_raw = clean_ship_computer_text(getattr(snapshot, 'generic_message', None))
        if generic_raw:
            if generic_raw != self._last_generic_text:
                self._last_generic_text = generic_raw
                tr = translate_ship_computer_message(
                    generic_raw, source='generic', verbosity=verbosity,
                    suppress_safe_disengage=suppress_safe_disengage,
                    nearby_ship_confirmed=nearby_ship_confirmed,
                )
                if tr is not None:
                    if tr[2] in ('sc:proximity', 'sc:impact'):
                        saw_prox_or_impact_text = True
                    self._apply_fault_op(tr[3])
                    self._emit(
                        alerts, tr[0], tr[1], tr[2], now,
                        raw_text=generic_raw,
                        prox_state=prox_state,
                        proximity_audio_active=proximity_audio_active,
                    )
        else:
            self._last_generic_text = None

        # Integer alarm state edges (backup when alarmField text is empty or flashing).
        missile_state = int(getattr(snapshot, 'missile_alarm_state', 0) or 0)
        if missile_state > 0 and self._prev_missile_alarm <= 0 and not alarm_raw and not flight_alarms_suppressed:
            self._emit(
                alerts,
                pick('미사일 접근 경고', 'Incoming missile warning'),
                95, 'sc:missile', now,
            )
        self._prev_missile_alarm = 0 if flight_alarms_suppressed else missile_state

        if flight_alarms_suppressed:
            self._prox_active_since = None
            self._prox_last_active_at = None
            self._prox_zero_streak = 0
            self._prox_text_zero_streak = 0
            self._prox_episode_max_level = 0
            self._prox_episode_impact_spoken = False
            self._last_impact_mono = None
        elif prox_state > 0:
            if self._prox_active_since is None:
                self._prox_active_since = now
            self._prox_last_active_at = now
            self._prox_zero_streak = 0
            self._prox_text_zero_streak = 0
            if prox_state >= 2 and self._prox_episode_max_level < 2:
                self._emit(
                    alerts,
                    pick('근접 충돌 위험', 'Proximity danger'),
                    85, 'sc:proximity_danger', now,
                    prox_state=prox_state,
                    proximity_audio_active=proximity_audio_active,
                )
            elif prox_state == 1 and self._prev_prox_alarm <= 0 and not alarm_raw and self._prox_episode_max_level < 1:
                self._emit(
                    alerts,
                    pick('근접 충돌 경고', 'Proximity warning'),
                    80, 'sc:proximity', now,
                    prox_state=prox_state,
                    proximity_audio_active=proximity_audio_active,
                )
        else:
            if self._prox_active_since is not None:
                self._prox_zero_streak += 1
                if self._prox_zero_streak >= 2:
                    active_dur = (
                        (self._prox_last_active_at - self._prox_active_since)
                        if self._prox_last_active_at is not None
                        else 0.0
                    )
                    if active_dur >= 2.0 and verbosity != 'quiet':
                        self._emit(
                            alerts,
                            pick('근접 경고 해제', 'Proximity clear'),
                            45, 'sc:prox_clear', now,
                            record_history=False,
                        )
                    self._prox_active_since = None
                    self._prox_last_active_at = None
                    self._prox_zero_streak = 0
                    self._prox_text_zero_streak = 0
                    self._prox_episode_max_level = 0
                    self._prox_episode_impact_spoken = False
            elif self._prox_episode_max_level > 0 or self._prox_episode_impact_spoken:
                if not saw_prox_or_impact_text:
                    self._prox_text_zero_streak += 1
                    last_evt = max(self._prox_last_spoken_at, self._impact_last_spoken_at)
                    if self._prox_text_zero_streak >= 2 and (now - last_evt) >= 4.0:
                        self._prox_episode_max_level = 0
                        self._prox_episode_impact_spoken = False
                        self._prox_text_zero_streak = 0
        self._prev_prox_alarm = prox_state

        nav_state = int(getattr(snapshot, 'navigation_alarm_state', 0) or 0)
        if nav_state > 0 and self._prev_nav_alarm <= 0 and not alarm_raw and not flight_alarm_raw and not flight_alarms_suppressed:
            self._emit(
                alerts,
                pick('항법 경고', 'Navigation warning'),
                75, 'sc:nav_alarm', now,
            )
        self._prev_nav_alarm = 0 if flight_alarms_suppressed else nav_state

        # Emergency life-support countdown timer (never spam while docked or loading).
        ls_visible = bool(getattr(snapshot, 'life_support_visible', False))
        ls_time = clean_ship_computer_text(getattr(snapshot, 'life_support_time', None))
        ls_label = clean_ship_computer_text(getattr(snapshot, 'life_support_label', None))
        if ls_visible and not flight_alarms_suppressed:
            secs = self._parse_oxygen_seconds(ls_time)
            bucket = None if secs is None else (-2 if secs <= 15 else (-1 if secs <= 30 else secs // 60))
            if not self._life_support_active:
                self._life_support_active = True
                if ls_label:
                    text = f'{ls_label}, {ls_time}' if ls_time else ls_label
                elif ls_time:
                    text = t(
                        '비상 산소 작동 중, 잔여 시간 {time}',
                        'Emergency oxygen active, {time} remaining',
                        time=ls_time,
                    )
                else:
                    text = pick('비상 산소 작동 중', 'Emergency oxygen active')
                self._emit(alerts, text, 100, 'sc:life_support', now)
                self._life_support_last_bucket = bucket
            elif bucket is not None:
                # Remind cleanly at 2:00, 1:00, 0:59->0:30, 0:15 without per-second spam.
                if self._life_support_last_bucket is None:
                    self._life_support_last_bucket = bucket
                elif bucket < self._life_support_last_bucket:
                    self._life_support_last_bucket = bucket
                    if ls_label:
                        rem_text = f'{ls_label}, {ls_time}'
                    else:
                        rem_text = t(
                            '비상 산소 잔여 {time}',
                            'Emergency oxygen {time} remaining',
                            time=ls_time,
                        )
                    self._emit(alerts, rem_text, 100, f'sc:life_support:{bucket}', now)
        else:
            self._life_support_active = False
            self._life_support_last_bucket = None

        # Live tutorial / scenario ObjectivesPanel updates (preserving [KEY] brackets verbatim).
        danger_visible = bool(getattr(snapshot, 'danger_visible', False))
        alarm_active = bool(getattr(snapshot, 'alarm_active', False))
        flight_alarm_active = bool(getattr(snapshot, 'flight_alarm_active', False))
        banner_active = bool(
            mid_raw
            or right_raw
            or alarm_raw
            or flight_alarm_raw
            or generic_raw
            or danger_visible
            or alarm_active
            or flight_alarm_active
            or missile_state > 0
            or prox_state > 0
            or nav_state > 0
            or (ls_visible and not flight_alarms_suppressed)
        )
        if banner_active:
            self._last_banner_mono = now

        cleaned_objs = _normalize_objectives(getattr(snapshot, 'objectives', ()))
        self._active_objectives = cleaned_objs
        newly_announced_obj_norms: set[str] = set()
        if not cleaned_objs:
            recently_bannered = (
                self._last_banner_mono is not None
                and 0.0 <= (now - self._last_banner_mono) <= 10.0
            )
            cache_fresh = (
                bool(self._cached_objectives)
                and self._cached_objectives_at is not None
                and 0.0 <= (now - self._cached_objectives_at) <= self._objectives_cache_ttl_s
            )
            if docked or not cache_fresh or not (banner_active or recently_bannered):
                self._cached_objectives = ()
                self._cached_objectives_at = None
                self._announced_objectives.clear()
        else:
            self._cached_objectives = cleaned_objs
            self._cached_objectives_at = now
            prev_map = self._announced_objectives
            has_new_parent = any(
                (not it['is_child']) and (it['label'].casefold() not in prev_map)
                for it in cleaned_objs
            )
            if not prev_map or has_new_parent:
                pending_items = tuple(
                    it for it in cleaned_objs
                    if not it['succeeded'] and not it['failed']
                )
                to_speak = pending_items if pending_items else cleaned_objs
                body = _format_objectives_group(to_speak, include_status=(not pending_items))
                if body:
                    text = t('목표: {body}', 'Objectives: {body}', body=body)
                    self._emit(alerts, text, 70, 'sc:objectives', now, raw_text=None)
                    newly_announced_obj_norms = {
                        _normalize_prompt_for_dedup(it['label']) for it in cleaned_objs
                    }
            else:
                added_steps: list[dict[str, Any]] = []
                curr_keys = {it['label'].casefold() for it in cleaned_objs}
                vanished_done: list[str] = []
                for prev_k, (prev_child, prev_lbl, prev_succ, prev_fail, _prev_prog) in prev_map.items():
                    if prev_child and not prev_succ and not prev_fail and prev_k not in curr_keys:
                        vanished_done.append(prev_lbl)
                for it in cleaned_objs:
                    lk = it['label'].casefold()
                    if lk not in prev_map:
                        added_steps.append(it)
                        newly_announced_obj_norms.add(_normalize_prompt_for_dedup(it['label']))
                        continue
                    _prev_child, _prev_lbl, prev_succ, prev_fail, prev_prog = prev_map[lk]
                    if it['succeeded'] and not prev_succ:
                        done_txt = (
                            f"{it['label']}, {it['outcome']}"
                            if it['outcome']
                            else t('{label}, 완료', '{label}, completed', label=it['label'])
                        )
                        self._emit(alerts, done_txt, 68, f'sc:obj_done:{lk}', now, raw_text=None)
                    elif it['failed'] and not prev_fail:
                        fail_txt = (
                            f"{it['label']}, {it['outcome']}"
                            if it['outcome']
                            else t('{label}, 실패', '{label}, failed', label=it['label'])
                        )
                        self._emit(alerts, fail_txt, 72, f'sc:obj_fail:{lk}', now, raw_text=None)
                    elif it['progress'] and it['progress'] != prev_prog:
                        prog_txt = (
                            f"{it['label']} {it['progress']}"
                            if it['label'].endswith(':')
                            else f"{it['label']}, {it['progress']}"
                        )
                        self._emit(alerts, prog_txt, 62, f'sc:obj_prog:{lk}', now, raw_text=None)
                if vanished_done and added_steps:
                    done_label = ', '.join(vanished_done)
                    steps_txt = ', '.join(_format_objective_item(s) for s in added_steps)
                    merged_txt = t(
                        '{done}, 완료. 다음 단계: {steps}',
                        '{done}, completed. Next step: {steps}',
                        done=done_label,
                        steps=steps_txt,
                    )
                    self._emit(
                        alerts,
                        merged_txt,
                        70,
                        f'sc:obj_done:{done_label.casefold()}',
                        now,
                        raw_text=None,
                    )
                elif vanished_done:
                    remaining = [
                        _format_objective_item(it)
                        for it in cleaned_objs
                        if it['is_child'] and not it['succeeded'] and not it['failed']
                    ]
                    done_label = ', '.join(vanished_done)
                    if remaining:
                        vanished_txt = t(
                            '{done}, 완료. 남은 단계: {rem}',
                            '{done}, completed. Remaining: {rem}',
                            done=done_label,
                            rem=', '.join(remaining[:4]),
                        )
                    else:
                        vanished_txt = t('{done}, 완료', '{done}, completed', done=done_label)
                    self._emit(
                        alerts,
                        vanished_txt,
                        68,
                        f'sc:obj_done:{done_label.casefold()}',
                        now,
                        raw_text=None,
                    )
                elif added_steps:
                    steps_txt = ', '.join(_format_objective_item(s) for s in added_steps)
                    self._emit(
                        alerts,
                        t('다음 단계: {steps}', 'Next step: {steps}', steps=steps_txt),
                        70,
                        'sc:obj_step',
                        now,
                        raw_text=None,
                    )
            self._announced_objectives = {
                it['label'].casefold(): (
                    bool(it['is_child']),
                    it['label'],
                    bool(it['succeeded']),
                    bool(it['failed']),
                    it['progress'],
                )
                for it in cleaned_objs
            }

        # Center-screen HeadlockedTextApp tutorial prompt (e.g. 'Select AUTO LAUNCH to begin').
        hl_text = clean_objective_text(getattr(snapshot, 'headlocked_text', None))
        if hl_text:
            self._active_headlocked_text = hl_text
            hl_norm = _normalize_prompt_for_dedup(hl_text)
            if hl_norm != self._last_headlocked_norm:
                self._last_headlocked_text = hl_text
                self._last_headlocked_norm = hl_norm
                known_obj_norms = set(newly_announced_obj_norms)
                for it in cleaned_objs:
                    known_obj_norms.add(_normalize_prompt_for_dedup(it['label']))
                for _is_ch, ann_lbl, _s, _f, _p in self._announced_objectives.values():
                    known_obj_norms.add(_normalize_prompt_for_dedup(ann_lbl))
                if not _matches_any_objective_prompt(hl_norm, known_obj_norms):
                    self._emit(alerts, hl_text, 72, 'sc:headlocked', now, raw_text=None)
        else:
            self._active_headlocked_text = None
            self._last_headlocked_text = None
            self._last_headlocked_norm = ''

        # Training Simulation TutorialApp checklist & control info overlays.
        raw_chk = getattr(snapshot, 'tutorial_checklist', ()) or ()
        cleaned_chk = tuple(c for c in (clean_objective_text(x) for x in raw_chk) if c)
        self._active_checklist = cleaned_chk
        if cleaned_chk:
            if cleaned_chk != self._last_checklist_sig:
                prev_set = set(self._last_checklist_sig)
                new_items = [x for x in cleaned_chk if x not in prev_set] if prev_set else list(cleaned_chk)
                self._last_checklist_sig = cleaned_chk
                if new_items:
                    self._emit(
                        alerts,
                        t(
                            '훈련 안내: {items}',
                            'Training checklist: {items}',
                            items=', '.join(new_items[:6]),
                        ),
                        68,
                        'sc:tutorial_checklist',
                        now,
                        raw_text=None,
                    )
        else:
            self._last_checklist_sig = ()

        cinfo = clean_objective_text(getattr(snapshot, 'tutorial_control_info', None))
        self._active_control_info = cinfo
        if cinfo:
            if cinfo != self._last_control_info:
                self._last_control_info = cinfo
                self._emit(alerts, cinfo, 66, 'sc:tutorial_control', now, raw_text=None)
        else:
            self._last_control_info = None

        return alerts
