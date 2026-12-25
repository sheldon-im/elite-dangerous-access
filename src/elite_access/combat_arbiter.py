"""Deterministic Navigation-vs-Combat beacon arbiter, auto weapon mount detector, and dynamic key hints.

Enforces strict hard safety boundaries so:
- Navigation contexts (supercruise, FSD jump, glide, docked, landed, interdiction,
  cargo scooping canisters, analysis-mode scanning, normal-space station/system/planet
  navigation with stowed hardpoints, and deliberate combat retreat to an escape target)
  NEVER get misclassified as combat.
- Active combat contexts (normal-space ship target lock, out-of-range pursuit, rear
  hemisphere dogfighting, unlocked hostile ships on radar, or accidental analysis mode
  mid-fight) NEVER silently degrade into navigation.

Also provides zero-manual-toggle 3-tier Fixed/Gimballed/Turreted cone detection using
official ``ModulesInfo.json`` / ``Loadout`` hardpoints paired with live Scaleform
``CombatHudSnapshot`` weapon names and native tracking/reticle signals.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Mapping, Sequence

from .combat_audio import HOSTILE_LOOP_MAX_GAIN, MAX_HOSTILE_EMITTERS, HostileEmitterSpec
from .dashboard import format_binding_entry
from .i18n import pick, t


GIMBAL_CONE_ENTER_DEG = 10.0
GIMBAL_CONE_EXIT_DEG = 13.0
FIXED_CONE_ENTER_DEG = 3.5
FIXED_CONE_EXIT_DEG = 5.0

RANGE_ENTER_FALLBACK_M = 3000.0
RANGE_EXIT_FALLBACK_M = 3800.0

_WEAPON_IN_RANGE_CODES = frozenset({3, 14, 19, 21, 23, 26})
_WEAPON_OUT_OF_RANGE_CODE = 6
_WEAPON_INACTIVE_CODES = frozenset({0, 1, 2, 18})

_DIST_RE = re.compile(r'([0-9]+(?:\.[0-9]+)?)\s*(m|km|mm|ls|ly)\b', re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r'[^a-z0-9]+')

# Maps normalized HUD display name fragments to normalized Frontier internal item substrings.
_WEAPON_FAMILY_TOKENS: tuple[tuple[str, str], ...] = (
    ('pulselaserburst', 'pulselaserburst'),
    ('burstlaser', 'pulselaserburst'),
    ('pulselaser', 'pulselaser'),
    ('beamlaser', 'beamlaser'),
    ('multicannon', 'multicannon'),
    ('fragmentcannon', 'slugshot'),
    ('fragcannon', 'slugshot'),
    ('plasmaaccelerator', 'plasmaaccelerator'),
    ('railgun', 'railgun'),
    ('shockcannon', 'shockcannon'),
    ('cannon', 'cannon'),
    ('dumbfiremissile', 'dumbfiremissilerack'),
    ('packhound', 'drunkmissilerack'),
    ('seekermissile', 'basicmissilerack'),
    ('subsurface', 'miningsubsurfdispmisle'),
    ('missile', 'missilerack'),
    ('torpedo', 'advancedtorppylon'),
    ('mininglaser', 'mininglaser'),
    ('abrasionblaster', 'miningabrblstr'),
    ('seismiccharge', 'miningseismchrgwarhd'),
)

_ALWAYS_FIXED_ITEMS = ('railgun', 'plasmaaccelerator', 'dumbfiremissilerack', 'mining_')
_ALWAYS_WIDE_ITEMS = ('basicmissilerack', 'drunkmissilerack', 'advancedtorppylon', 'packhound')


@dataclass(frozen=True)
class BeaconModeDecision:
    """Result of the deterministic 3-tier Combat > Mining > Navigation arbiter."""

    mode: str  # 'navigation' | 'mining_sonar' | 'combat_pursuit' | 'combat_crosshair'
    reason: str
    allow_compass_align: bool
    allow_crosshair: bool
    allow_hostile_soundscape: bool
    suppress_nav_whispers: bool
    allow_mining_sonar: bool = False

    @property
    def is_combat(self) -> bool:
        return self.mode in ('combat_pursuit', 'combat_crosshair')

    @property
    def is_mining(self) -> bool:
        return self.mode == 'mining_sonar'


@dataclass(frozen=True)
class FiringConeDecision:
    """Resolved firing cone parameters from 3-tier automatic mount detection."""

    enter_deg: float
    exit_deg: float
    mount_kind: str  # 'gimbal' | 'fixed' | 'turret'
    source: str
    native_locked: bool = False


def format_bound_action(
    bindings: Mapping[str, Any] | None,
    action_name: str,
    *,
    context: str = 'ship',
) -> str | None:
    """Return a localized key label for ``action_name`` from confirmed bindings, or None.

    Never guesses a key when bindings are missing, unconfirmed, or unbound so
    v1 and v2 presets both announce exact live controls without hazardous advice.
    """
    if not isinstance(bindings, Mapping):
        return None
    if 'confirmed' in bindings and not bindings.get('confirmed'):
        return None
    by_ctx = bindings.get('actions_by_context')
    actions = None
    if isinstance(by_ctx, Mapping):
        ctx_map = by_ctx.get(context)
        if isinstance(ctx_map, Mapping):
            actions = ctx_map
    if not isinstance(actions, Mapping):
        fallback = bindings.get('actions')
        actions = fallback if isinstance(fallback, Mapping) else None
    if not isinstance(actions, Mapping):
        return None
    entries = actions.get(action_name)
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return None
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        key = entry.get('key')
        if isinstance(key, str) and key and key != '{NoDevice}':
            formatted = format_binding_entry(entry)
            if formatted:
                return formatted
    return None


def format_bound_pair(
    bindings: Mapping[str, Any] | None,
    first_action: str,
    second_action: str,
    *,
    context: str = 'ship',
) -> str | None:
    """Format a pair of bound actions (e.g. Roll Left / Roll Right) if both are confirmed."""
    k1 = format_bound_action(bindings, first_action, context=context)
    k2 = format_bound_action(bindings, second_action, context=context)
    if k1 and k2:
        return f'{k1}, {k2}'
    return k1 or k2


def format_landing_gear_status(landing_gear: bool, bindings: Mapping[str, Any] | None = None) -> str:
    """Format bilingual landing gear status with dynamic active binding key when retracted."""
    if landing_gear:
        return pick('랜딩 기어 전개', 'Landing gear deployed')
    gear_key = format_bound_action(bindings, 'LandingGearToggle') if bindings is not None else 'L'
    if gear_key:
        return t('랜딩 기어 미전개, {key} 키', 'Landing gear retracted, {key}', key=gear_key)
    return pick('랜딩 기어 미전개', 'Landing gear retracted')


def format_roll_pitch_coaching(bindings: Mapping[str, Any] | None = None) -> str:
    """Format normal-space Roll+Pitch maneuver coaching using active bindings when available."""
    if bindings is not None:
        roll_keys = format_bound_pair(bindings, 'RollLeftButton', 'RollRightButton')
        pitch_keys = format_bound_pair(bindings, 'PitchUpButton', 'PitchDownButton')
        if roll_keys and pitch_keys:
            return t(
                '큰 각도 선회: 롤({roll}) 후 피치({pitch})가 요보다 빠릅니다',
                'Large turn: roll ({roll}) then pitch ({pitch}), faster than yaw',
                roll=roll_keys,
                pitch=pitch_keys,
            )
        return pick(
            '큰 각도 선회: 롤 후 피치가 요보다 빠릅니다',
            'Large turn: roll then pitch, faster than yaw',
        )
    return pick(
        '큰 각도 선회: 롤(쉼표, 마침표) 후 피치(I, K)가 요보다 빠릅니다',
        'Large turn: roll with comma or period then pitch with I or K, faster than yaw',
    )


def format_precision_speed_warning(bindings: Mapping[str, Any] | None = None) -> str:
    """Format obstacle-proximity high-speed warning using active ``SetSpeed25`` binding."""
    if bindings is not None:
        speed25_key = format_bound_action(bindings, 'SetSpeed25')
        if speed25_key:
            return t(
                '장애물 근접 고속 비행 중, {key} 25퍼센트로 감속하세요',
                'High speed in tight space, press {key} for 25% throttle',
                key=speed25_key,
            )
        return pick(
            '장애물 근접 고속 비행 중, 25퍼센트로 감속하세요',
            'High speed in tight space, slow to 25% throttle',
        )
    return pick(
        '장애물 근접 고속 비행 중, Shift+1 25퍼센트로 감속하세요',
        'High speed in tight space, press Shift+1 for 25% throttle',
    )


def parse_distance_meters(raw_text: Any) -> float | None:
    """Parse an Elite HUD distance string (e.g. ``'1.82 km'``, ``'850 m'``) into meters."""
    if not isinstance(raw_text, str):
        return None
    cleaned = raw_text.replace(',', '').strip()
    m = _DIST_RE.search(cleaned)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    unit = m.group(2).lower()
    if unit == 'm':
        return val
    if unit == 'km':
        return val * 1_000.0
    if unit == 'mm':
        return val * 1_000_000.0
    if unit == 'ls':
        return val * 299_792_458.0
    if unit == 'ly':
        return val * 9.4607e15
    return None


def evaluate_combat_range(
    combat_snap: Any = None,
    *,
    target_distance_text: str | None = None,
    was_in_range: bool = False,
) -> tuple[bool, str, float | None]:
    """Determine whether the locked target is within weapon firing range.

    Returns ``(in_range, reason, distance_m)``. Fails closed (``False``) when
    neither weapon HUD status codes nor target distance confirm range.
    """
    dist_m = parse_distance_meters(target_distance_text)

    if combat_snap is not None:
        hardpoints = getattr(combat_snap, 'hardpoints', None) or ()
        saw_out_of_range = False
        for wp in hardpoints:
            code = getattr(wp, 'status_code', None)
            tracking = bool(getattr(wp, 'tracking', False))
            if tracking or code in _WEAPON_IN_RANGE_CODES:
                return (True, 'weapon_hud_in_range', dist_m)
            if code == _WEAPON_OUT_OF_RANGE_CODE:
                saw_out_of_range = True
            elif code is not None and code not in _WEAPON_INACTIVE_CODES:
                # Active states like reloading/firing/thermal still imply engagement range
                # unless an explicit distance says otherwise.
                if dist_m is not None and dist_m > RANGE_EXIT_FALLBACK_M:
                    saw_out_of_range = True
        if saw_out_of_range:
            return (False, 'weapon_hud_out_of_range', dist_m)

    if dist_m is not None:
        if was_in_range:
            in_rng = dist_m <= RANGE_EXIT_FALLBACK_M
        else:
            in_rng = dist_m <= RANGE_ENTER_FALLBACK_M
        return (in_rng, ('distance_in_range' if in_rng else 'distance_out_of_range'), dist_m)

    return (False, 'range_unverified', None)


def _normalize_weapon_token(name: str) -> str:
    return _NON_ALNUM_RE.sub('', name.casefold())


def _item_mount_kind(item_name: str) -> str | None:
    low = item_name.casefold()
    if any(tok in low for tok in _ALWAYS_FIXED_ITEMS):
        return 'fixed'
    if any(tok in low for tok in _ALWAYS_WIDE_ITEMS):
        return 'gimbal'
    if '_turret_' in low or low.endswith('_turret'):
        return 'turret'
    if '_gimbal_' in low or low.endswith('_gimbal'):
        return 'gimbal'
    if '_fixed_' in low or low.endswith('_fixed'):
        return 'fixed'
    return None


_MOUNT_OR_SIZE_PARTS = frozenset({'fixed', 'gimbal', 'turret', 'tiny', 'small', 'medium', 'large', 'huge'})


def _extract_item_family(item_name: str) -> str:
    """Extract normalized weapon family from a Frontier internal hardpoint item ID."""
    parts = [p for p in item_name.casefold().split('_') if p]
    if parts and parts[0] == 'hpt':
        parts = parts[1:]
    fam: list[str] = []
    for p in parts:
        if p in _MOUNT_OR_SIZE_PARTS:
            break
        fam.append(p)
    return _normalize_weapon_token(''.join(fam)) if fam else _normalize_weapon_token(item_name)


def _item_matches_hud_weapon(item_name: str, hud_norm: str) -> bool:
    if not hud_norm:
        return False
    fam = _extract_item_family(item_name)
    for hud_tok, item_tok in _WEAPON_FAMILY_TOKENS:
        if hud_tok in hud_norm:
            if item_tok == 'missilerack':
                return 'missilerack' in fam
            return fam == item_tok
    return hud_norm == fam or hud_norm in fam


def _extract_hardpoint_items(
    modules_info: Mapping[str, Any] | None,
    loadout_modules: Sequence[Mapping[str, Any]] | None,
) -> list[str]:
    """Collect equipped hardpoint internal item IDs from ModulesInfo.json or Journal Loadout."""
    items: list[str] = []
    sources: list[Sequence[Any]] = []
    if isinstance(modules_info, Mapping):
        mods = modules_info.get('Modules')
        if isinstance(mods, Sequence) and not isinstance(mods, (str, bytes)):
            sources.append(mods)
    if isinstance(loadout_modules, Sequence) and not isinstance(loadout_modules, (str, bytes)):
        sources.append(loadout_modules)
    for mods in sources:
        for mod in mods:
            if not isinstance(mod, Mapping):
                continue
            slot = str(mod.get('Slot') or '')
            item = str(mod.get('Item') or '')
            if not item:
                continue
            low_item = item.casefold()
            if 'hardpoint' in slot.casefold() or low_item.startswith('hpt_'):
                if 'tinyhardpoint' in slot.casefold():
                    continue  # Utility mounts (chaff/heatsink/booster) are not aiming weapons
                items.append(item)
        if items:
            break
    return items


def resolve_firing_cone_deg(
    combat_snap: Any = None,
    *,
    modules_info: Mapping[str, Any] | None = None,
    loadout_modules: Sequence[Mapping[str, Any]] | None = None,
    override_mode: str | None = None,
) -> FiringConeDecision:
    """Automatically resolve Fixed (3.5 deg) vs Gimbal/Turret (10.0 deg) firing cone without manual toggling.

    Tier 1: Matches active Fire Group weapon names from ``CombatHudSnapshot.hardpoints``
            against ``ModulesInfo.json`` / Journal ``Loadout`` internal item mounts.
    Tier 2: Live Scaleform native reticle tracking (``tracking=True`` / ``status_code==19``).
    Tier 3: Safe fallback to 10.0 deg enter / 13.0 deg exit (gimbal default).
    """
    if override_mode == 'fixed':
        return FiringConeDecision(FIXED_CONE_ENTER_DEG, FIXED_CONE_EXIT_DEG, 'fixed', 'user_override')
    if override_mode == 'gimbal':
        return FiringConeDecision(GIMBAL_CONE_ENTER_DEG, GIMBAL_CONE_EXIT_DEG, 'gimbal', 'user_override')

    hardpoints = tuple(getattr(combat_snap, 'hardpoints', None) or ()) if combat_snap is not None else ()
    native_tracking = any(
        bool(getattr(wp, 'tracking', False)) or getattr(wp, 'status_code', None) == 19
        for wp in hardpoints
    )

    # Tier 1: Official ModulesInfo / Loadout hardpoint match against active Fire Group
    hp_items = _extract_hardpoint_items(modules_info, loadout_modules)
    if hp_items:
        active_names = [
            _normalize_weapon_token(str(getattr(wp, 'name', '') or ''))
            for wp in hardpoints
            if getattr(wp, 'name', None)
        ]
        matched_mounts: list[str] = []
        if active_names:
            for aname in active_names:
                for item in hp_items:
                    if _item_matches_hud_weapon(item, aname):
                        mk = _item_mount_kind(item)
                        if mk is not None:
                            matched_mounts.append(mk)
        if matched_mounts:
            if any(m in ('gimbal', 'turret') for m in matched_mounts):
                mk = 'turret' if all(m == 'turret' for m in matched_mounts) else 'gimbal'
                return FiringConeDecision(
                    GIMBAL_CONE_ENTER_DEG, GIMBAL_CONE_EXIT_DEG, mk, 'loadout_firegroup_match',
                    native_locked=native_tracking,
                )
            return FiringConeDecision(
                FIXED_CONE_ENTER_DEG, FIXED_CONE_EXIT_DEG, 'fixed', 'loadout_firegroup_match',
                native_locked=False,
            )
        all_mounts = [mk for item in hp_items if (mk := _item_mount_kind(item)) is not None]
        if all_mounts:
            if all(m == 'fixed' for m in all_mounts):
                return FiringConeDecision(
                    FIXED_CONE_ENTER_DEG, FIXED_CONE_EXIT_DEG, 'fixed', 'loadout_ship_all_fixed',
                    native_locked=False,
                )
            return FiringConeDecision(
                GIMBAL_CONE_ENTER_DEG, GIMBAL_CONE_EXIT_DEG, 'gimbal', 'loadout_ship_has_gimbal',
                native_locked=native_tracking,
            )

    # Tier 2: Live Scaleform native reticle confirmation (works in Combat Training too).
    # Note: LeadingSight appears for BOTH gimballed and fixed projectile weapons in Elite,
    # so only explicit ModulesInfo/Loadout _fixed_ items narrow the cone to fixed.
    if native_tracking:
        return FiringConeDecision(
            GIMBAL_CONE_ENTER_DEG, GIMBAL_CONE_EXIT_DEG, 'gimbal', 'native_tracking',
            native_locked=True,
        )

    # Tier 3: Safe gimbal default
    return FiringConeDecision(
        GIMBAL_CONE_ENTER_DEG, GIMBAL_CONE_EXIT_DEG, 'gimbal', 'default_gimbal',
        native_locked=False,
    )


def evaluate_beacon_mode(
    *,
    supercruise: bool = False,
    fsd_jump: bool = False,
    glide_mode: bool = False,
    docked: bool = False,
    landed: bool = False,
    interdicted: bool = False,
    docking_computer: bool = False,
    cargo_scoop: bool = False,
    hardpoints: bool = False,
    hud_analysis_mode: bool = False,
    in_danger: bool = False,
    compass_source: str | None = None,
    compass_active: bool = False,
    compass_in_front: bool = False,
    target_is_hostile: bool = False,
    radar_has_hostile: bool = False,
    radar_has_armed: bool = False,
    radar_target_is_ship: bool = False,
    in_range: bool = False,
    mining_sonar_enabled: bool = False,
    in_planetary_ring: bool = False,
) -> BeaconModeDecision:
    """Deterministic 3-tier Combat > Mining > Navigation arbiter with hard safety locks."""
    # --- Hard Navigation / Non-Hazard Locks (NEVER enter combat or mining sonar) ---
    if supercruise or fsd_jump or glide_mode or docked or landed:
        return BeaconModeDecision(
            mode='navigation',
            reason='flight_phase_navigation_lock',
            allow_compass_align=not (docked or landed or fsd_jump),
            allow_crosshair=False,
            allow_hostile_soundscape=False,
            suppress_nav_whispers=False,
            allow_mining_sonar=False,
        )

    if interdicted:
        return BeaconModeDecision(
            mode='navigation',
            reason='interdiction_escape_lock',
            allow_compass_align=False,
            allow_crosshair=False,
            allow_hostile_soundscape=False,
            suppress_nav_whispers=False,
            allow_mining_sonar=False,
        )

    if docking_computer:
        return BeaconModeDecision(
            mode='navigation',
            reason='auto_docking_lock',
            allow_compass_align=False,
            allow_crosshair=False,
            allow_hostile_soundscape=False,
            suppress_nav_whispers=False,
            allow_mining_sonar=False,
        )

    mining_eligible = bool(mining_sonar_enabled and in_planetary_ring)

    # Manual canister scooping always stays in navigation; during laser mining, an open
    # cargo scoop for collector limpets (without a canister scoop compass) does NOT block
    # mining sonar or combat preemption.
    if cargo_scoop and (compass_source == 'cargo_scoop' or (not radar_target_is_ship and not mining_eligible)):
        return BeaconModeDecision(
            mode='navigation',
            reason='cargo_scoop_lock',
            allow_compass_align=True,
            allow_crosshair=False,
            allow_hostile_soundscape=bool(radar_has_hostile),
            suppress_nav_whispers=False,
            allow_mining_sonar=False,
        )

    # Deliberate non-ship navigation destination (station/system/planet/retreat High-Wake)
    # with hardpoints stowed stays in navigation unless peaceful mining sonar is active
    # inside a planetary ring (deliberate stowed-hardpoint High-Wake retreat under threat
    # always keeps navigation alignment active without forcing the pilot to toggle Alt+N).
    if (
        (not mining_eligible or radar_has_hostile or in_danger)
        and not hardpoints
        and compass_active
        and compass_source in ('compass', 'location_pointer')
        and not radar_target_is_ship
    ):
        return BeaconModeDecision(
            mode='navigation',
            reason='stowed_nav_destination_lock',
            allow_compass_align=True,
            allow_crosshair=False,
            allow_hostile_soundscape=bool(radar_has_hostile),
            suppress_nav_whispers=False,
            allow_mining_sonar=False,
        )

    # --- Tier 1: Combat (ALWAYS preempts Mining and Navigation) ---
    ship_locked = (compass_source == 'radar_target') or radar_target_is_ship
    analysis_noncombat = (
        hud_analysis_mode
        and not target_is_hostile
        and not in_danger
        and not (hardpoints and ship_locked and radar_has_hostile)
        and not (mining_eligible and radar_has_hostile)
    )
    if analysis_noncombat:
        if mining_eligible:
            return BeaconModeDecision(
                mode='mining_sonar',
                reason='mining_sonar_active',
                allow_compass_align=False,
                allow_crosshair=False,
                allow_hostile_soundscape=bool(radar_has_hostile),
                suppress_nav_whispers=True,
                allow_mining_sonar=True,
            )
        return BeaconModeDecision(
            mode='navigation',
            reason='analysis_mode_noncombat_lock',
            allow_compass_align=(compass_source not in ('radar_target', 'radar_contact')),
            allow_crosshair=False,
            allow_hostile_soundscape=bool(radar_has_hostile),
            suppress_nav_whispers=False,
            allow_mining_sonar=False,
        )

    combat_engaged = (
        (ship_locked and (hardpoints or target_is_hostile or in_danger))
        or (compass_source == 'radar_contact' and (radar_has_hostile or (hardpoints and radar_has_armed)))
        or (hardpoints and radar_has_hostile)
        or (not compass_active and radar_has_hostile and in_danger)
        or (mining_eligible and radar_has_hostile)
    )

    if not combat_engaged:
        if mining_eligible:
            return BeaconModeDecision(
                mode='mining_sonar',
                reason='mining_sonar_active',
                allow_compass_align=False,
                allow_crosshair=False,
                allow_hostile_soundscape=bool(radar_has_hostile),
                suppress_nav_whispers=True,
                allow_mining_sonar=True,
            )
        return BeaconModeDecision(
            mode='navigation',
            reason='no_active_combat_engagement',
            allow_compass_align=(compass_source not in ('radar_target', 'radar_contact')),
            allow_crosshair=False,
            allow_hostile_soundscape=bool(radar_has_hostile),
            suppress_nav_whispers=False,
            allow_mining_sonar=False,
        )

    # 5 strict gates required before emitting the 1 kHz auditory crosshair:
    # (1) normal space (already proven), (2) Combat HUD mode, (3) hardpoints out,
    # (4) ship target locked, (5) verified in range & in front hemisphere.
    if (
        not hud_analysis_mode
        and hardpoints
        and ship_locked
        and compass_active
        and in_range
        and compass_in_front
    ):
        return BeaconModeDecision(
            mode='combat_crosshair',
            reason='combat_in_range_front_hemisphere',
            allow_compass_align=False,
            allow_crosshair=True,
            allow_hostile_soundscape=True,
            suppress_nav_whispers=True,
        )

    if hud_analysis_mode:
        pursuit_reason = 'combat_pursuit_analysis_mode_blocked'
    elif not hardpoints:
        pursuit_reason = 'combat_pursuit_hardpoints_stowed'
    elif not ship_locked:
        pursuit_reason = 'combat_pursuit_unlocked_hostile'
    elif not in_range:
        pursuit_reason = 'combat_pursuit_out_of_range'
    else:
        pursuit_reason = 'combat_pursuit_target_behind'

    return BeaconModeDecision(
        mode='combat_pursuit',
        reason=pursuit_reason,
        allow_compass_align=False,
        allow_crosshair=False,
        allow_hostile_soundscape=True,
        suppress_nav_whispers=True,
    )


def select_hostile_emitters(radar_snap: Any, *, max_emitters: int = MAX_HOSTILE_EMITTERS) -> tuple[HostileEmitterSpec, ...]:
    """Select up to ``max_emitters`` non-targeted hostile/rear-armed ships for Layer 3 3D soundscape."""
    if radar_snap is None or not getattr(radar_snap, 'visible', False):
        return ()
    blips = tuple(getattr(radar_snap, 'blips', None) or ())
    if not blips:
        return ()

    from native.radar_bridge import radar_local_to_compass_vector

    scored: list[tuple[int, float, HostileEmitterSpec]] = []
    for b in blips:
        if getattr(b, 'targeted', False):
            continue
        aff = getattr(b, 'affiliation', '')
        is_hostile = (aff == 'hostile_red')
        is_armed = bool(getattr(b, 'hardpoints', False) or aff == 'armed_orange')
        if not (is_hostile or is_armed):
            continue
        vec, _az, _el, _off, in_front, _al = radar_local_to_compass_vector(
            float(getattr(b, 'x', 0.0)),
            float(getattr(b, 'y', 0.0)),
            float(getattr(b, 'z', 0.0)),
        )
        dist_n = max(0.05, min(1.5, float(getattr(b, 'distance_norm', 1.0))))
        # Non-hostile armed ships only join soundscape if close & behind (flanking risk).
        if not is_hostile and (in_front or dist_n > 0.55):
            continue
        tier = 0 if (is_hostile and not in_front) else (1 if is_hostile else 2)
        proximity = max(0.0, min(1.0, 1.0 - min(dist_n, 1.0)))
        gain = round(0.14 + (HOSTILE_LOOP_MAX_GAIN - 0.14) * proximity, 3)
        pitch = round(0.92 + 0.22 * proximity, 3)
        scored.append((tier, dist_n, HostileEmitterSpec(vector=vec, gain=gain, pitch_bend=pitch)))

    scored.sort(key=lambda item: (item[0], item[1]))
    return tuple(spec for _t, _d, spec in scored[:max_emitters])


def detect_defense_modules(
    modules_info: Mapping[str, Any] | None,
    *,
    loadout_modules: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[bool | None, bool | None]:
    """Return ``(has_scb, has_heatsink)`` from verified ``ModulesInfo`` / ``Loadout`` payload.

    Returns ``(None, None)`` when module data is unavailable (e.g. Combat Training) so callers
    never advise pressing keys for modules that are not confirmed to be installed.
    """
    raw_mods: Sequence[Any] | None = None
    if isinstance(modules_info, Mapping):
        cand = modules_info.get('Modules')
        if isinstance(cand, Sequence) and not isinstance(cand, (str, bytes)) and cand:
            raw_mods = cand
    if raw_mods is None and isinstance(loadout_modules, Sequence) and not isinstance(loadout_modules, (str, bytes)) and loadout_modules:
        raw_mods = loadout_modules
    if raw_mods is None:
        return (None, None)
    has_scb = False
    has_heatsink = False
    for entry in raw_mods:
        if not isinstance(entry, Mapping):
            continue
        item = str(entry.get('Item') or '').casefold()
        if not item:
            continue
        if 'shieldcellbank' in item:
            has_scb = True
        if 'heatsinklauncher' in item:
            has_heatsink = True
    return (has_scb, has_heatsink)


def format_beacon_mode_label(mode: str) -> str:
    """Short bilingual status label for beacon mode transitions or Alt+C readout."""
    if mode == 'combat_crosshair':
        return pick('전투 조준 모드', 'Combat crosshair mode')
    if mode == 'combat_pursuit':
        return pick('전투 추격 모드', 'Combat pursuit mode')
    if mode == 'mining_sonar':
        return pick('채굴 소행성 소나 모드', 'Mining asteroid sonar mode')
    return pick('항법 나침반 모드', 'Navigation compass mode')
