"""Constants, ship-class pitch budgets, star classifiers, and key-binding helpers for post-jump avoidance."""
from __future__ import annotations

import re

from .i18n import pick

DETHROTTLE_TAP_S = 0.08
DETHROTTLE_SETTLE_S = 0.25
PITCH_PULSE_MAX_S = 0.42
PITCH_PULSE_GAP_S = 0.06
CLEAR_MIN_S = 2.4
CLEAR_MAX_S = 7.2
CLEAR_POLL_S = 0.12
SETTLE_WAIT_S = 0.25
HEAT_SAFE_THRESHOLD_PCT = 60.0
RECENT_HEAT_EVENT_WINDOW_S = 12.0
THROTTLE_ZERO_EPSILON = 0.05
FRESH_HUD_MAX_AGE_S = 2.5
FRESH_RADAR_MAX_AGE_S = 2.5
ARRIVAL_DEDUP_WINDOW_S = 6.0
SUPERCRUISE_GRACE_S = 2.5
NOT_SUPERCRUISE_DEBOUNCE_S = 0.65
MAX_MANEUVER_S = 18.0
MAX_IMPACT_EVADES = 2
IMPACT_ROLL_S = 0.38
IMPACT_PITCH_S = 0.65
HAZARD_STAR_EXTRA_PITCH_S = 0.45
MAX_PITCH_BUDGET_S = 4.30
RADAR_EARLY_CLEAR_MIN_PITCH_S = 1.20

_HEAT_PCT_RE = re.compile(r'^\s*([0-9]+(?:\.[0-9]+)?)\s*%?\s*$')

_NIMBLE_SHIPS = frozenset({
    'sidewinder', 'eagle', 'empire_eagle', 'hauler', 'adder', 'viper',
    'viper_mkiv', 'cobra_mkiii', 'cobra_mkiv', 'cobramkv', 'diamondback',
    'diamondbackxl', 'empire_courier', 'vulture', 'dolphin', 'mandalay',
})
_MEDIUM_SHIPS = frozenset({
    'type6', 'keelback', 'asp', 'asp_scout', 'ferdelance', 'mamba',
    'python', 'python_nx', 'krait_mkii', 'krait_light', 'federation_dropship',
    'federation_dropship_mkii', 'federation_gunship', 'typex', 'typex_2',
    'typex_3', 'empire_trader', 'orca', 'type8', 'corsair',
})
_HEAVY_SHIPS = frozenset({
    'type7', 'type9', 'type9_military', 'anaconda', 'federation_corvette',
    'cutter', 'belugaliner', 'panthermkii',
})

DEFAULT_AVOIDANCE_KEYS: dict[str, tuple[str, tuple[str, ...]]] = {
    'stop_speed': ('Key_X', ()),
    'cruise_speed': ('Key_F3', ()),
    'pitch_up': ('Key_I', ()),
    'roll_right': ('Key_Period', ()),
}


def parse_heat_percent(heat_text: str | None) -> float | None:
    """Parse HUD heat strings like '62%' or '48.5%' into a float percentage."""
    if not isinstance(heat_text, str):
        return None
    m = _HEAT_PCT_RE.match(heat_text)
    if not m:
        return None
    val = float(m.group(1))
    return val if 0.0 <= val <= 500.0 else None


def is_hazardous_arrival_star(star_class: str | None) -> bool:
    """Return True for white dwarfs / neutron stars / black holes with wide exclusion zones."""
    if not isinstance(star_class, str):
        return False
    s = star_class.strip().upper()
    if not s:
        return False
    return s.startswith('D') or s in {'N', 'H', 'SUPERMASSIVEBLACKHOLE'}


def is_wide_exclusion_star(star_class: str | None) -> bool:
    """Return True for hazardous stars AND brown dwarfs (T/L/Y/TTS/AeBe) with wide exclusion zones."""
    if is_hazardous_arrival_star(star_class):
        return True
    if not isinstance(star_class, str):
        return False
    s = star_class.strip().upper()
    return s in {'T', 'L', 'Y', 'TTS', 'AEBE'}


def resolve_pitch_budget_s(ship_name: str | None, *, star_class: str | None = None) -> float:
    """Return conservative cumulative PitchUp duration (seconds) targeting ~85-100 deg at 0% SC throttle."""
    norm = ship_name.strip().lower() if isinstance(ship_name, str) and ship_name.strip() else ''
    if norm in _NIMBLE_SHIPS:
        base = 1.95
    elif norm in _MEDIUM_SHIPS:
        base = 2.70
    elif norm in _HEAVY_SHIPS:
        base = 3.85
    else:
        base = 2.20
    if is_wide_exclusion_star(star_class):
        base = min(MAX_PITCH_BUDGET_S, base + HAZARD_STAR_EXTRA_PITCH_S)
    return round(base, 3)


def _first_keyboard_entry(actions: dict, action_name: str) -> tuple[str, tuple[str, ...]] | None:
    candidates = actions.get(action_name)
    if not isinstance(candidates, list):
        return None
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        dev = cand.get('device')
        key = cand.get('key')
        if dev in (None, 'Keyboard') and isinstance(key, str) and key.strip() and key != '{NoDevice}':
            mods = tuple(m for m in (cand.get('modifiers') or ()) if isinstance(m, str) and m)
            return key.strip(), mods
    return None


def resolve_avoidance_keys(bindings: dict | None) -> dict[str, tuple[str, tuple[str, ...]] | None]:
    """Resolve active keyboard ship bindings for post-jump avoidance.

    When confirmed bindings are supplied, unbound keys (such as PitchUpButton on raw
    KeyboardMouseOnly) resolve to None instead of guessing a key that does nothing.
    """
    if not isinstance(bindings, dict):
        return dict(DEFAULT_AVOIDANCE_KEYS)
    if 'confirmed' in bindings and not bindings.get('confirmed'):
        return dict(DEFAULT_AVOIDANCE_KEYS)
    by_ctx = bindings.get('actions_by_context')
    ship_actions = by_ctx.get('ship') if isinstance(by_ctx, dict) else None
    actions = ship_actions if isinstance(ship_actions, dict) else bindings.get('actions')
    if not isinstance(actions, dict):
        return dict(DEFAULT_AVOIDANCE_KEYS)

    stop_key = _first_keyboard_entry(actions, 'SetSpeedZero') or DEFAULT_AVOIDANCE_KEYS['stop_speed']
    cruise_key = (
        _first_keyboard_entry(actions, 'SetSpeed50')
        or _first_keyboard_entry(actions, 'SetSpeed75')
    )
    pitch_key = _first_keyboard_entry(actions, 'PitchUpButton')
    roll_key = _first_keyboard_entry(actions, 'RollRightButton')
    return {
        'stop_speed': stop_key,
        'cruise_speed': cruise_key,
        'pitch_up': pitch_key,
        'roll_right': roll_key,
    }


def format_post_jump_arrival_lead(
    post_jump_avoidance_enabled: bool,
    seamless_post_jump_beacon: bool,
) -> str:
    """Return localized FSDJump arrival guidance matching the active post-jump mode."""
    if post_jump_avoidance_enabled and seamless_post_jump_beacon:
        return pick(
            '항성 앞 도착, 자동 감속 후 3D 우회 비콘을 켭니다',
            'Arrived at star, auto-dethrottling and enabling 3D detour beacon',
        )
    if post_jump_avoidance_enabled:
        return pick(
            '항성 앞 도착, 안전 구역으로 자동 이동 중',
            'Arrived at star, auto-avoiding to safe clearance',
        )
    return pick(
        '항성 앞 도착, X 키로 감속하세요',
        'Arrived at star, press X to zero throttle',
    )


_NATIVE_SC_REQ_MASK = (1 << 24) | (1 << 4)
_NATIVE_SC_BAD_MASK = (1 << 0) | (1 << 1) | (1 << 17) | (1 << 25) | (1 << 26) | (1 << 30)


def is_native_post_jump_supercruise_ready(
    *,
    native_raw: dict | None,
    native_ts_ns: int,
    is_transient_zero: bool,
    pending_arrival: bool,
    last_arr_mono: float,
    jump_in_prog: bool,
    tunnel_seen: bool,
    tunnel_ts: int,
    post_jump_active: bool,
    trig_ts: int,
) -> bool:
    """Return True when a fresh live-RAM Status snapshot confirms Supercruise arrival."""
    if native_raw is None or is_transient_zero:
        return False
    flags = native_raw.get('Flags')
    if type(flags) is not int or flags < 0:
        return False
    flags2 = native_raw.get('Flags2')
    if (
        (flags & _NATIVE_SC_REQ_MASK) != _NATIVE_SC_REQ_MASK
        or (flags & _NATIVE_SC_BAD_MASK)
        or (type(flags2) is int and bool(flags2 & 1))
    ):
        return False
    if post_jump_active and trig_ts > 0 and native_ts_ns >= trig_ts:
        return True
    if pending_arrival:
        return last_arr_mono <= 0.0 or native_ts_ns >= int(last_arr_mono * 1_000_000_000)
    if jump_in_prog and tunnel_seen:
        return tunnel_ts == 0 or native_ts_ns > tunnel_ts
    return False
