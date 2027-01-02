"""3D radar star/celestial-body awareness, thermal evasion guidance, and contact summary.

Consumes pure-RPM ``RadarSnapshot`` readings from ``native.radar_bridge`` to solve three
critical blind-flight failure modes:
1. Knowing where the arrival star (or nearby planet) actually sits in 3D around the ship
   (clock bearing + above/below/level + whether it is safely behind).
2. Guiding the pilot away from the star via concise speech + spatial audio cues during
   overheating, ``Impact``, ``Destination target obscured``, or high-heat FSD charging.
3. Summarizing surrounding 3D radar contacts (stars/bodies + hostile/armed/targeted ships)
   on demand via ``Left Alt + B``.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any

from . import i18n


_ESCAPE_ACTION_KO: dict[str, str] = {
    'up': '위로 기수를 올리세요',
    'down': '아래로 기수를 내리세요',
    'left': '왼쪽으로 선회하세요',
    'right': '오른쪽으로 선회하세요',
    'up_left': '왼쪽 위로 선회하세요',
    'up_right': '오른쪽 위로 선회하세요',
    'down_left': '왼쪽 아래로 선회하세요',
    'down_right': '오른쪽 아래로 선회하세요',
    'forward_clear': '전진해 벗어나세요',
}

_ESCAPE_ACTION_EN: dict[str, str] = {
    'up': 'pitch up',
    'down': 'pitch down',
    'left': 'turn left',
    'right': 'turn right',
    'up_left': 'steer up left',
    'up_right': 'steer up right',
    'down_left': 'steer down left',
    'down_right': 'steer down right',
    'forward_clear': 'fly forward to clear',
}

_ELEV_KO: dict[str, str] = {
    'above': '위',
    'below': '아래',
    'level': '',
}

_ELEV_EN: dict[str, str] = {
    'above': 'above',
    'below': 'below',
    'level': '',
}


def format_clock_bearing(clock: int, elevation: str, *, ko: bool | None = None) -> str:
    """Format a 3D radar direction as concise clock bearing + elevation."""
    use_ko = i18n.is_korean() if ko is None else bool(ko)
    hr = max(1, min(12, int(clock or 12)))
    elev = str(elevation or 'level')
    if use_ko:
        if hr == 12:
            base = '정면 12시'
        elif hr == 6:
            base = '등 뒤 6시'
        else:
            base = f'{hr}시'
        el = _ELEV_KO.get(elev, '')
        return f'{base} {el}'.strip()
    if hr == 12:
        base = "12 o'clock ahead"
    elif hr == 6:
        base = "6 o'clock behind"
    else:
        base = f"{hr} o'clock"
    el = _ELEV_EN.get(elev, '')
    return f'{base} {el}'.strip()


def format_blip_bearing(blip: Any, *, ko: bool | None = None) -> str:
    """Format a 3D radar blip bearing with exact elevation degrees when off-level (>= 10 deg)."""
    use_ko = i18n.is_korean() if ko is None else bool(ko)
    clock = getattr(blip, 'clock', 12)
    elev = getattr(blip, 'elevation', 'level')
    dist = getattr(blip, 'distance_norm', 0.0)
    y = getattr(blip, 'y', 0.0)
    if (
        isinstance(dist, (int, float))
        and isinstance(y, (int, float))
        and math.isfinite(dist)
        and math.isfinite(y)
        and dist > 1e-5
    ):
        el_deg = round(math.degrees(math.asin(max(-1.0, min(1.0, float(y) / float(dist))))))
        if abs(el_deg) >= 10:
            hr = max(1, min(12, int(clock or 12)))
            if use_ko:
                base = '정면 12시' if hr == 12 else ('등 뒤 6시' if hr == 6 else f'{hr}시')
                dir_w = '위' if el_deg > 0 else '아래'
                return f'{base} {dir_w} {abs(el_deg)}도'
            base = "12 o'clock ahead" if hr == 12 else ("6 o'clock behind" if hr == 6 else f"{hr} o'clock")
            dir_w = 'up' if el_deg > 0 else 'down'
            return f'{base} {dir_w} {abs(el_deg)} degrees'
    return format_clock_bearing(clock, elev, ko=use_ko)


def format_radar_distance(distance_m: float, *, ko: bool | None = None) -> str:
    """Format a verified sensor meter distance concisely for speech (e.g. '490m', '1.4km')."""
    if isinstance(distance_m, bool) or not isinstance(distance_m, (int, float)) or not math.isfinite(distance_m) or distance_m < 0.0:
        return ''
    use_ko = i18n.is_korean() if ko is None else bool(ko)
    d = float(distance_m)
    if d < 1000.0:
        rounded = int(round(d / 10.0) * 10) if d >= 100.0 else int(round(d))
        if rounded < 1000:
            return f'{rounded}m' if use_ko else f'{rounded} m'
        d = float(rounded)
    km = d / 1000.0
    km_1 = round(km, 1)
    if km_1 < 10.0:
        return f'{km_1:.1f}km' if use_ko else f'{km_1:.1f} km'
    return f'{int(round(km))}km' if use_ko else f'{int(round(km))} km'


def _format_closing_cue(blip: Any, *, ko: bool) -> str:
    cs = getattr(blip, 'closing_speed_mps', None)
    if not isinstance(cs, bool) and isinstance(cs, (int, float)) and math.isfinite(cs):
        if cs >= 35.0:
            return '접근 중' if ko else 'closing'
        if cs <= -35.0:
            return '이탈 중' if ko else 'opening'
    return ''


def _format_blip_metric_suffix(blip: Any, *, ko: bool) -> str:
    """Optional concise distance + closing/opening cue when SensorSystem metrics are present."""
    dm = getattr(blip, 'distance_m', None)
    if isinstance(dm, bool) or not (isinstance(dm, (int, float)) and math.isfinite(dm) and dm >= 0.0):
        return ''
    dist_txt = format_radar_distance(float(dm), ko=ko)
    if not dist_txt:
        return ''
    parts = [dist_txt]
    cue = _format_closing_cue(blip, ko=ko)
    if cue:
        parts.append(cue)
    return ', ' + ', '.join(parts)


def format_escape_action(code: str | None, *, ko: bool | None = None) -> str:
    use_ko = i18n.is_korean() if ko is None else bool(ko)
    key = str(code or 'up')
    if use_ko:
        return _ESCAPE_ACTION_KO.get(key, '위로 기수를 올리세요')
    return _ESCAPE_ACTION_EN.get(key, 'pitch up')


def _body_class_of(body: Any) -> str:
    raw = getattr(body, 'body_class', 'unknown')
    if isinstance(raw, str) and raw.strip():
        val = raw.strip().casefold()
        if val in ('star', 'planet', 'moon', 'other_celestial', 'unknown'):
            return val
    return 'unknown'


def format_star_evasion_callout(
    body: Any,
    *,
    prefix: str | None = None,
    is_planet: bool = False,
    ko: bool | None = None,
) -> str:
    """Format a concise actionable star/planet position + escape instruction."""
    use_ko = i18n.is_korean() if ko is None else bool(ko)
    bearing = format_clock_bearing(getattr(body, 'clock', 12), getattr(body, 'elevation', 'level'), ko=use_ko)
    behind_safe = bool(getattr(body, 'behind_safe', False))
    esc_code = getattr(body, 'escape_direction_code', 'up')
    action = format_escape_action(esc_code, ko=use_ko)
    bcls = _body_class_of(body)
    effective_planet = (bcls in ('planet', 'moon')) or (bcls == 'unknown' and is_planet)
    if use_ko:
        subj = '위성이' if bcls == 'moon' else ('행성이' if effective_planet else '항성이')
        if behind_safe:
            core = f'{subj} {bearing} 방향입니다, {action}'
        else:
            core = f'{subj} {bearing} 방향, {action}'
    else:
        subj = 'Moon' if bcls == 'moon' else ('Planet' if effective_planet else 'Star')
        core = f'{subj} at {bearing}, {action}'
    if prefix:
        return f'{prefix}. {core}'
    return core


SAFE_SCOOPING_HEAT_CEILING_PCT: float = 68.0
STAR_CAUTION_EXIT_HEAT_PCT: float = 60.0
STAR_CRITICAL_EXIT_HEAT_PCT: float = 72.0


def is_safe_fuel_scooping(
    *,
    supercruise: bool,
    scooping: bool,
    overheating: bool = False,
    heat_pct: float | None = None,
    impact: bool = False,
    obscured: bool = False,
) -> bool:
    """Return True when actively scooping fuel in supercruise with verified heat < 68% and no hazard."""
    if not supercruise or not scooping or overheating or impact or obscured:
        return False
    if isinstance(heat_pct, bool) or not isinstance(heat_pct, (int, float)):
        return False
    hp = float(heat_pct)
    return math.isfinite(hp) and 0.0 <= hp < SAFE_SCOOPING_HEAT_CEILING_PCT


@dataclass(frozen=True)
class StarGuidanceDecision:
    """Result of evaluating live 3D radar + thermal/obscured context."""

    speech: str | None = None
    priority: int = 70
    key: str | None = None
    audio_active: bool = False
    escape_local_ruf: tuple[float, float, float] | None = None
    escape_direction_code: str | None = None
    urgency: int = 0
    behind_safe: bool = False
    blocks_forward_path: bool = False
    primary_body_present: bool = False


class StarAvoidanceAdvisor:
    """Tracks 3D star/celestial body threat state and emits low-fatigue voice + audio cues."""

    def __init__(self) -> None:
        self._obscured_until_mono: float = 0.0
        self._last_speech_mono: float = -1e9
        self._last_behind_speech_mono: float = -1e9
        self._last_code: str | None = None
        self._last_urgency: int = 0
        self._was_danger: bool = False
        self._was_behind_safe: bool | None = None
        self._last_fsd_warn_mono: float = -1e9
        self._hot_caution_latched: bool = False
        self._hot_critical_latched: bool = False

    def reset(self) -> None:
        self._obscured_until_mono = 0.0
        self._last_speech_mono = -1e9
        self._last_behind_speech_mono = -1e9
        self._last_code = None
        self._last_urgency = 0
        self._was_danger = False
        self._was_behind_safe = None
        self._last_fsd_warn_mono = -1e9
        self._hot_caution_latched = False
        self._hot_critical_latched = False

    def arm_target_obscured(self, *, duration_s: float = 12.0, now_mono: float | None = None) -> None:
        now = time.monotonic() if now_mono is None else float(now_mono)
        self._obscured_until_mono = max(self._obscured_until_mono, now + max(3.0, float(duration_s)))

    def is_obscured_armed(self, *, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else float(now_mono)
        return now < self._obscured_until_mono

    def clear_obscured(self) -> None:
        self._obscured_until_mono = 0.0

    def format_target_obscured_guidance(
        self,
        radar_snap: Any,
        *,
        supercruise: bool = True,
        supercruise_key_label: str | None = None,
        body_is_planet: bool = False,
        now_mono: float | None = None,
        ko: bool | None = None,
    ) -> str:
        """Return immediate 3D bypass (supercruise, arming evasion audio) or SC-entry guidance."""
        use_ko = i18n.is_korean() if ko is None else bool(ko)
        body = getattr(radar_snap, 'primary_body', None) if (radar_snap is not None and getattr(radar_snap, 'visible', False)) else None
        bcls = _body_class_of(body) if body is not None else 'unknown'
        if bcls in ('planet', 'moon'):
            is_planet = True
        elif bcls in ('star', 'other_celestial'):
            is_planet = False
        else:
            is_planet = bool(body_is_planet and not (body is not None and getattr(body, 'is_hazard', False)))
        if not supercruise:
            self.clear_obscured()
            key_lbl = (supercruise_key_label or '').strip()
            if is_planet:
                if key_lbl:
                    if use_ko:
                        return (
                            f'목표가 행성에 가렸습니다. 현재 일반 공간이라 행성을 돌아나갈 수 없습니다. '
                            f'슈퍼크루즈 전용 키 {key_lbl} 를 눌러 먼저 슈퍼크루즈로 진입한 뒤 우회하세요'
                        )
                    return (
                        f'Target obscured by planet. Cannot fly around a planet in normal space. '
                        f'Press Supercruise key {key_lbl} to enter supercruise first, then clear the planet'
                    )
                if use_ko:
                    return (
                        '목표가 행성에 가렸습니다. 현재 일반 공간이라 행성을 돌아나갈 수 없습니다. '
                        '외부 패널에서 목적지 잠금을 해제하고 FSD로 슈퍼크루즈에 먼저 진입하세요'
                    )
                return (
                    'Target obscured by planet. Cannot fly around a planet in normal space. '
                    'Unlock destination in the external panel and enter supercruise first'
                )
            if key_lbl:
                if use_ko:
                    return (
                        f'목표가 항성에 가렸습니다. 현재 일반 공간이라 항성을 돌아나갈 수 없습니다. '
                        f'슈퍼크루즈 전용 키 {key_lbl} 를 눌러 먼저 슈퍼크루즈로 진입한 뒤 우회하세요'
                    )
                return (
                    f'Target obscured. Cannot fly around a star in normal space. '
                    f'Press Supercruise key {key_lbl} to enter supercruise first, then clear the star'
                )
            if use_ko:
                return (
                    '목표가 항성에 가렸습니다. 현재 일반 공간이라 항성을 돌아나갈 수 없습니다. '
                    '외부 패널에서 목적지 잠금을 해제하고 FSD로 슈퍼크루즈에 먼저 진입하세요'
                )
            return (
                'Target obscured. Cannot fly around a star in normal space. '
                'Unlock destination in the external panel and enter supercruise first'
            )
        self.arm_target_obscured(duration_s=12.0, now_mono=now_mono)
        if body is not None:
            if is_planet:
                prefix = '목표가 행성에 가렸습니다' if use_ko else 'Target obscured by planet'
            else:
                prefix = '목표가 항성에 가렸습니다' if use_ko else 'Target obscured by celestial body'
            now = time.monotonic() if now_mono is None else float(now_mono)
            self._last_speech_mono = now
            self._last_code = getattr(body, 'escape_direction_code', None)
            self._was_danger = True
            self._was_behind_safe = bool(getattr(body, 'behind_safe', False))
            return format_star_evasion_callout(body, prefix=prefix, is_planet=is_planet, ko=use_ko)
        if use_ko:
            return '목표가 천체에 가렸습니다. 항성이나 행성에서 멀어지거나 옆으로 돌아 나가세요'
        return 'Target obscured. Move away from the star or planet to clear line of sight'

    def format_fsd_charge_thermal_warning(
        self,
        radar_snap: Any,
        *,
        overheating: bool = False,
        heat_pct: float | None = None,
        scooping: bool = False,
        now_mono: float | None = None,
        ko: bool | None = None,
    ) -> str | None:
        """Warn immediately if the pilot starts FSD charging while overheating or facing a hazard star."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        if (now - self._last_fsd_warn_mono) < 6.0:
            return None
        body = getattr(radar_snap, 'primary_body', None) if (radar_snap is not None and getattr(radar_snap, 'visible', False)) else None
        bcls = _body_class_of(body) if body is not None else 'unknown'
        is_non_star = bcls in ('planet', 'moon', 'other_celestial')
        heat_high = isinstance(heat_pct, (int, float)) and math.isfinite(heat_pct) and float(heat_pct) >= 85.0
        hot = bool(overheating) or heat_high or (not is_non_star and bool(scooping))
        front_hazard = bool(
            not is_non_star
            and body is not None
            and getattr(body, 'is_hazard', False)
            and not getattr(body, 'behind_safe', False)
        )
        if not hot and not front_hazard:
            return None

        self._last_fsd_warn_mono = now
        use_ko = i18n.is_korean() if ko is None else bool(ko)
        heat_part = ''
        if isinstance(heat_pct, (int, float)) and math.isfinite(heat_pct):
            heat_part = f', 열 {int(round(heat_pct))}%' if use_ko else f', heat {int(round(heat_pct))}%'
        if is_non_star:
            prefix = (
                f'주의, 과열 상태에서 FSD 충전 중입니다{heat_part}'
                if use_ko
                else f'Warning, charging FSD while overheating{heat_part}'
            )
        elif use_ko:
            prefix = f'주의, 항성 열권에서 FSD 충전 중입니다{heat_part}'
        else:
            prefix = f'Warning, charging FSD while hot near star{heat_part}'
        if body is not None:
            return format_star_evasion_callout(body, prefix=prefix, is_planet=is_non_star, ko=use_ko)
        if use_ko:
            return f'{prefix}. 먼저 항성에서 멀어져 열을 식히세요'
        return f'{prefix}. Move away from the star to cool down first'

    def evaluate(
        self,
        radar_snap: Any,
        *,
        overheating: bool = False,
        heat_pct: float | None = None,
        scooping: bool = False,
        impact: bool = False,
        supercruise: bool = False,
        body_is_planet: bool = False,
        suppress_planet_looming: bool = False,
        intentional_body_approach: bool = False,
        audio_evasion_active: bool = False,
        suppress_speech: bool = False,
        safety_decision: Any = None,
        now_mono: float | None = None,
        ko: bool | None = None,
    ) -> StarGuidanceDecision:
        """Evaluate live 3D radar + thermal state or mirror ``SafetyDecision`` without competing cues."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        visible = bool(radar_snap is not None and getattr(radar_snap, 'visible', False))
        body = getattr(radar_snap, 'primary_body', None) if visible else None

        if safety_decision is not None:
            if not supercruise:
                self._obscured_until_mono = 0.0
            if getattr(safety_decision, 'planetary_monitor_owns_presentation', False):
                self._was_danger = False
                self._was_behind_safe = bool(getattr(body, 'behind_safe', False)) if body is not None else None
                return StarGuidanceDecision(
                    behind_safe=bool(getattr(body, 'behind_safe', False)) if body is not None else False,
                    blocks_forward_path=False,
                    primary_body_present=(body is not None),
                )
            use_ko = i18n.is_korean() if ko is None else bool(ko)
            tier_val = int(getattr(safety_decision, 'tier', 0) or 0)
            detour_active = bool(getattr(safety_decision, 'detour_active', False))
            audio_active = bool(getattr(safety_decision, 'audio_cue_active', False))
            esc_vec = getattr(safety_decision, 'detour_local_ruf', None) or (
                getattr(body, 'escape_local_ruf', None) if body is not None else None
            )
            esc_code = getattr(safety_decision, 'detour_direction_code', None) or (
                getattr(body, 'escape_direction_code', None) if body is not None else None
            )
            behind_safe = bool(getattr(body, 'behind_safe', False)) if body is not None else (esc_code == 'forward_clear')
            speech_ev = getattr(safety_decision, 'speech_event', None)
            speech_fn = getattr(safety_decision, 'speech_text', None)
            speech_txt = None
            if not suppress_speech and callable(speech_fn):
                speech_txt = speech_fn('ko' if use_ko else 'en')
            prio = int(getattr(safety_decision, 'speech_priority', 70) or 70)
            self._was_danger = tier_val >= 2
            self._was_behind_safe = behind_safe
            return StarGuidanceDecision(
                speech=speech_txt,
                priority=prio,
                key=(f'star:{speech_ev}:{int(now * 10)}' if speech_txt else None),
                audio_active=audio_active,
                escape_local_ruf=esc_vec,
                escape_direction_code=esc_code,
                urgency=(2 if tier_val >= 3 else (1 if tier_val >= 1 else 0)),
                behind_safe=behind_safe,
                blocks_forward_path=detour_active,
                primary_body_present=(body is not None),
            )

        if not supercruise:
            self._obscured_until_mono = 0.0
        if body is None:
            self._was_danger = False
            self._was_behind_safe = None
            self._hot_caution_latched = False
            self._hot_critical_latched = False
            return StarGuidanceDecision(primary_body_present=False)

        obscured = bool(supercruise and now < self._obscured_until_mono)
        safe_scooping = is_safe_fuel_scooping(
            supercruise=supercruise,
            scooping=scooping,
            overheating=overheating,
            heat_pct=heat_pct,
            impact=impact,
            obscured=obscured,
        )
        heat_valid = (
            not isinstance(heat_pct, bool)
            and isinstance(heat_pct, (int, float))
            and math.isfinite(heat_pct)
        )
        heat_val = float(heat_pct) if heat_valid else None
        if not supercruise or safe_scooping:
            self._hot_caution_latched = False
            self._hot_critical_latched = False
            hot_critical = bool(overheating) or (heat_val is not None and heat_val >= 80.0)
            hot_caution = bool(scooping and not safe_scooping) or (
                heat_val is not None and heat_val >= SAFE_SCOOPING_HEAT_CEILING_PCT
            )
        else:
            if overheating or (heat_val is not None and heat_val >= 80.0):
                self._hot_critical_latched = True
            elif heat_val is None or heat_val <= STAR_CRITICAL_EXIT_HEAT_PCT:
                self._hot_critical_latched = False
            if (scooping and not safe_scooping) or self._hot_critical_latched or (
                heat_val is not None and heat_val >= SAFE_SCOOPING_HEAT_CEILING_PCT
            ):
                self._hot_caution_latched = True
            elif not scooping and (heat_val is None or heat_val <= STAR_CAUTION_EXIT_HEAT_PCT):
                self._hot_caution_latched = False
            hot_critical = self._hot_critical_latched
            hot_caution = self._hot_caution_latched
        is_hazard_sphere = bool(getattr(body, 'is_hazard', False))
        bcls = _body_class_of(body)
        if bcls in ('planet', 'moon', 'other_celestial'):
            is_planet = True
        elif bcls == 'star':
            is_planet = False
        else:
            is_planet = bool(body_is_planet and not is_hazard_sphere and not scooping)
        behind_safe = bool(getattr(body, 'behind_safe', False))
        clear_of_nose = bool(getattr(body, 'clear_of_nose', behind_safe))
        body_dist = float(getattr(body, 'distance_norm', 0.0) or 0.0)
        body_rad = float(getattr(body, 'radius', 0.0) or 0.0)
        body_z = float(getattr(body, 'z', 0.0) or 0.0)
        angular_ratio = (body_rad / body_dist) if body_dist > 1e-4 else 0.0
        # Forward-cone check: a body nearly perpendicular underneath the ship's belly
        # (e.g. z/dist ~= 0.10 -> 84 deg below nose during orbital approach) does not block
        # the forward path even when angular_ratio >= 0.22.
        forward_cos = (body_z / body_dist) if body_dist > 1e-4 else 0.0
        off_axis_deg = math.degrees(math.acos(max(-1.0, min(1.0, forward_cos))))
        ang_rad_deg = math.degrees(math.asin(max(0.0, min(1.0, angular_ratio))))
        in_forward_cone = (
            forward_cos > (0.15 if angular_ratio >= 0.45 else 0.25)
            and off_axis_deg <= (ang_rad_deg + 32.0)
        )
        looming_ahead = bool(
            supercruise
            and not behind_safe
            and not clear_of_nose
            and in_forward_cone
            and angular_ratio >= 0.22
            and not (is_planet and suppress_planet_looming)
        )
        esc_vec = getattr(body, 'escape_local_ruf', None)
        esc_code = getattr(body, 'escape_direction_code', 'up')

        # Active star/celestial danger triggers:
        # - Normal Space gate: never fire on looming/obscured/impact or non-hazard planets;
        #   only genuine star thermal hazard (scooping or hot/hazard star sphere) applies in Normal Space.
        if supercruise:
            if safe_scooping:
                danger = False
            else:
                thermal_trigger = bool(
                    (not is_planet and (hot_critical or (hot_caution and not behind_safe)))
                    or scooping
                )
                impact_trigger = bool(impact and not (is_planet and suppress_planet_looming))
                if intentional_body_approach:
                    danger = bool(thermal_trigger or impact_trigger or obscured)
                else:
                    danger = bool(
                        thermal_trigger
                        or impact_trigger
                        or obscured
                        or looming_ahead
                        or (is_hazard_sphere and not behind_safe)
                    )
        else:
            # Normal space: only active thermal emergency next to a real hot/hazard star.
            danger = bool(
                not is_planet
                and (
                    scooping
                    or (is_hazard_sphere and (hot_critical or (hot_caution and not behind_safe)))
                )
            )
        if not danger:
            self._was_danger = False
            self._was_behind_safe = behind_safe
            return StarGuidanceDecision(
                behind_safe=behind_safe,
                blocks_forward_path=False,
                primary_body_present=True,
            )

        use_ko = i18n.is_korean() if ko is None else bool(ko)
        is_thermal_or_hazard = bool(
            (not is_planet and (hot_critical or hot_caution))
            or scooping
            or is_hazard_sphere
            or (impact and supercruise)
        )
        urgency = 2 if (hot_critical or (impact and supercruise) or is_hazard_sphere or angular_ratio >= 0.38) else 1
        audio_active = not behind_safe
        if looming_ahead and not hot_critical and not impact:
            if is_planet:
                path_prefix = '전방 행성이 경로를 막고 있습니다' if use_ko else 'Planet blocking path ahead'
            else:
                path_prefix = '전방 항성이 경로를 막고 있습니다' if use_ko else 'Star blocking path ahead'
        else:
            path_prefix = None

        speech: str | None = None
        priority = 80 if urgency >= 2 else 74
        key: str | None = None

        if not suppress_speech:
            entered_danger = not self._was_danger
            elapsed_speech = now - self._last_speech_mono
            never_spoke = self._last_speech_mono < -1e8
            periodic_cooldown = (
                (8.5 if audio_evasion_active else 5.0)
                if is_thermal_or_hazard
                else (15.0 if audio_evasion_active else 12.0)
            )
            reentry_min_gap = (
                4.0 if (urgency > self._last_urgency and is_thermal_or_hazard)
                else (6.0 if esc_code != self._last_code else periodic_cooldown)
            )
            entered_danger_due = entered_danger and (never_spoke or elapsed_speech >= reentry_min_gap)
            just_aligned_behind = (
                behind_safe
                and self._was_behind_safe is False
                and elapsed_speech >= 1.2
            )
            direction_flipped = (
                self._last_code is not None
                and esc_code != self._last_code
                and not behind_safe
                and elapsed_speech >= (5.5 if audio_evasion_active else 4.0)
            )
            periodic_due = elapsed_speech >= periodic_cooldown

            if just_aligned_behind:
                if (now - self._last_behind_speech_mono) >= 15.0:
                    speech = format_star_evasion_callout(body, is_planet=is_planet, ko=use_ko)
                    key = f'star:aligned_behind:{int(now * 10)}'
                    priority = 76
                    self._last_behind_speech_mono = now
            elif entered_danger and behind_safe:
                if (now - self._last_behind_speech_mono) >= 15.0:
                    speech = format_star_evasion_callout(body, is_planet=is_planet, ko=use_ko)
                    key = f'star:behind_clear:{int(now * 10)}'
                    priority = 76
                    self._last_behind_speech_mono = now
            elif entered_danger_due or direction_flipped or (periodic_due and not behind_safe):
                speech = format_star_evasion_callout(body, prefix=path_prefix, is_planet=is_planet, ko=use_ko)
                key = f'star:evade:{esc_code}:{int(now * 10)}'

            if speech is not None:
                self._last_speech_mono = now
                self._last_code = esc_code
                self._last_urgency = urgency

        self._was_danger = True
        self._was_behind_safe = behind_safe
        return StarGuidanceDecision(
            speech=speech,
            priority=priority,
            key=key,
            audio_active=audio_active,
            escape_local_ruf=esc_vec,
            escape_direction_code=esc_code,
            urgency=urgency,
            behind_safe=behind_safe,
            blocks_forward_path=looming_ahead,
            primary_body_present=True,
        )

    def format_radar_summary(
        self,
        radar_snap: Any,
        *,
        body_is_planet: bool = False,
        target_name: str | None = None,
        target_distance: str | None = None,
        ko: bool | None = None,
    ) -> str:
        """On-demand ``Left Alt + B`` 3D radar summary (star/body + nearby ships/contacts)."""
        use_ko = i18n.is_korean() if ko is None else bool(ko)
        if radar_snap is None or not getattr(radar_snap, 'visible', False):
            return '현재 3D 레이더가 비활성 상태입니다' if use_ko else '3D radar is currently inactive'

        parts: list[str] = []
        body = getattr(radar_snap, 'primary_body', None)
        if body is not None:
            bcls = _body_class_of(body)
            is_danger_rgba = bool(getattr(body, 'is_danger_rgba', False))
            if bcls == 'planet':
                is_planet = True
            elif bcls == 'moon':
                is_planet = True
            elif bcls in ('star', 'other_celestial'):
                is_planet = False
            else:
                is_planet = bool(body_is_planet and not body.is_hazard)
            bearing = format_clock_bearing(body.clock, body.elevation, ko=use_ko)
            if body.behind_safe:
                if use_ko:
                    lbl = '위성' if bcls == 'moon' else ('행성' if is_planet else ('천체' if bcls == 'other_celestial' else '항성'))
                    parts.append(f'{lbl} {bearing}, 등 뒤 안전')
                else:
                    lbl = 'Moon' if bcls == 'moon' else ('Planet' if is_planet else ('Body' if bcls == 'other_celestial' else 'Star'))
                    parts.append(f'{lbl} at {bearing}, clear behind')
            else:
                action = format_escape_action(body.escape_direction_code, ko=use_ko)
                if bcls == 'moon':
                    tag, en_tag = ('위험 반경 위성', 'Moon hazard') if (is_danger_rgba or body.is_hazard) else ('주변 위성', 'Nearby moon')
                elif bcls == 'planet' or is_planet:
                    tag, en_tag = ('위험 반경 행성', 'Planet hazard') if (is_danger_rgba or body.is_hazard) else ('주변 행성', 'Nearby planet')
                elif bcls == 'other_celestial':
                    tag, en_tag = '주변 천체', 'Nearby body'
                elif body.is_hazard or is_danger_rgba or bcls == 'star':
                    tag, en_tag = ('위험 항성', 'Hazard star') if (body.is_hazard or is_danger_rgba) else ('주변 항성', 'Nearby star')
                else:
                    tag, en_tag = '주변 천체', 'Nearby body'
                if use_ko:
                    parts.append(f'{tag} {bearing}, {action}')
                else:
                    parts.append(f'{en_tag} at {bearing}, {action}')

        blips = tuple(getattr(radar_snap, 'blips', ()) or ())
        if blips:
            from native.hubs.ship_state import blip_sort_distance

            hostiles = sorted(
                (b for b in blips if b.affiliation == 'hostile_red'),
                key=blip_sort_distance,
            )
            armed = sorted(
                (b for b in blips if b.hardpoints),
                key=blip_sort_distance,
            )
            targeted = getattr(radar_snap, 'targeted_blip', None)
            clean_tname = target_name.strip() if isinstance(target_name, str) and target_name.strip() else None
            clean_tdist = target_distance.strip() if isinstance(target_distance, str) and target_distance.strip() else None
            if not clean_tdist and targeted is not None:
                tdm = getattr(targeted, 'distance_m', None)
                if not isinstance(tdm, bool) and isinstance(tdm, (int, float)) and math.isfinite(tdm) and tdm >= 0.0:
                    clean_tdist = format_radar_distance(float(tdm), ko=use_ko) or None
            t_meta_parts = [p for p in (clean_tname, clean_tdist) if p]
            t_meta = f" ({', '.join(t_meta_parts)})" if t_meta_parts else ''
            t_meta_name_only = f' ({clean_tname})' if clean_tname else ''

            if use_ko:
                if hostiles:
                    h0 = hostiles[0]
                    h0_metric = _format_blip_metric_suffix(h0, ko=True)
                    hb = format_blip_bearing(h0, ko=True) + h0_metric
                    extra = ''
                    if targeted is not None:
                        if targeted is h0 or targeted == h0:
                            # Avoid repeating distance when h0 already spoke native distance_m
                            chosen_meta = t_meta_name_only if h0_metric else t_meta
                            extra = f', 잠금 표적{chosen_meta}'
                        else:
                            tb = format_blip_bearing(targeted, ko=True)
                            extra = f', 잠금 표적{t_meta} {tb}'
                    parts.append(f'적대 접촉 {len(hostiles)}개, 가장 가까운 적 {hb}{extra}')
                elif targeted is not None:
                    tb = format_blip_bearing(targeted, ko=True)
                    tcue = _format_closing_cue(targeted, ko=True)
                    tcue_sfx = f', {tcue}' if tcue else ''
                    parts.append(f'접촉 {len(blips)}개, 표적{t_meta} {tb}{tcue_sfx}')
                elif armed:
                    a0 = armed[0]
                    ab = format_blip_bearing(a0, ko=True) + _format_blip_metric_suffix(a0, ko=True)
                    parts.append(f'접촉 {len(blips)}개, 무장 함선 {len(armed)}척, {ab}, 미잠금')
                else:
                    b0 = min(blips, key=blip_sort_distance)
                    bb = format_blip_bearing(b0, ko=True) + _format_blip_metric_suffix(b0, ko=True)
                    parts.append(f'접촉 {len(blips)}개, 가장 가까운 접촉 {bb}')
            else:
                if hostiles:
                    h0 = hostiles[0]
                    h0_metric = _format_blip_metric_suffix(h0, ko=False)
                    hb = format_blip_bearing(h0, ko=False) + h0_metric
                    extra = ''
                    if targeted is not None:
                        if targeted is h0 or targeted == h0:
                            chosen_meta = t_meta_name_only if h0_metric else t_meta
                            extra = f', locked target{chosen_meta}'
                        else:
                            tb = format_blip_bearing(targeted, ko=False)
                            extra = f', locked target{t_meta} at {tb}'
                    parts.append(f'{len(hostiles)} hostile, nearest at {hb}{extra}')
                elif targeted is not None:
                    tb = format_blip_bearing(targeted, ko=False)
                    tcue = _format_closing_cue(targeted, ko=False)
                    tcue_sfx = f', {tcue}' if tcue else ''
                    parts.append(f'{len(blips)} contacts, target{t_meta} at {tb}{tcue_sfx}')
                elif armed:
                    a0 = armed[0]
                    ab = format_blip_bearing(a0, ko=False) + _format_blip_metric_suffix(a0, ko=False)
                    parts.append(f'{len(blips)} contacts, {len(armed)} armed at {ab}, unlocked')
                else:
                    b0 = min(blips, key=blip_sort_distance)
                    bb = format_blip_bearing(b0, ko=False) + _format_blip_metric_suffix(b0, ko=False)
                    parts.append(f'{len(blips)} contacts, nearest at {bb}')

        if not parts:
            return '레이더에 감지된 항성이나 접촉이 없습니다' if use_ko else 'No stars or contacts on 3D radar'
        return ', '.join(parts)
