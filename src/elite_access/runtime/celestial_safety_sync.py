"""Runtime bridge wiring Layer 1/2 CelestialSafetyGuard into ProductWorker."""
from __future__ import annotations

from contextlib import nullcontext
import math
import time
from typing import Any

from ..celestial_safety import (
    CelestialSafetyArbiter,
    CelestialSituation,
    CelestialSituationBuilder,
    FlightPhase,
    GuardConfig,
    SafetyDecision,
    SafetySituationInput,
    phase_group_for_phase,
)
from ..i18n import pick, t
from ..proximity_beacon import ProximityAudioBeacon

_STEER_ACTIVE_WINDOW_NS = 450_000_000
_HAS_LAT_LONG_FLAG = 1 << 21


def _is_finite_num(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _ensure_celestial_safety(worker: Any) -> tuple[CelestialSituationBuilder, CelestialSafetyArbiter]:
    builder = getattr(worker, 'celestial_situation_builder', None)
    if builder is None:
        builder = CelestialSituationBuilder()
        worker.celestial_situation_builder = builder
    arbiter = getattr(worker, 'celestial_safety_arbiter', None)
    if arbiter is None:
        arbiter = CelestialSafetyArbiter()
        worker.celestial_safety_arbiter = arbiter
    return builder, arbiter


def _worker_enh_lock(worker: Any):
    return getattr(worker, '_enhanced_lock', None) or nullcontext()


def _reset_celestial_safety_state(worker: Any, *, reset_bypass: bool = True) -> None:
    builder = getattr(worker, 'celestial_situation_builder', None)
    if builder is not None:
        builder.reset()
    arbiter = getattr(worker, 'celestial_safety_arbiter', None)
    if arbiter is not None:
        if reset_bypass:
            arbiter.reset()
        else:
            arbiter._clear_detour_state()
    worker._latest_celestial_situation = None
    worker._latest_safety_decision = None
    worker._prev_safety_threat_off_axis_deg = None
    worker._celestial_last_manual_steer_cache = None


def _guard_config_for_worker(worker: Any) -> GuardConfig:
    guard_mode = getattr(worker, '_celestial_guard_mode', 'balanced')
    detour_policy = getattr(worker, '_beacon_detour_policy', 'auto')
    audio_mode = getattr(worker, '_celestial_audio_mode', None)
    if not isinstance(audio_mode, str) or not audio_mode:
        audio_mode = 'auto' if bool(getattr(worker, '_proximity_audio_enabled', True)) else 'off'
    elif not bool(getattr(worker, '_proximity_audio_enabled', True)):
        audio_mode = 'off'
    return GuardConfig(
        celestial_guard_mode=str(guard_mode),
        beacon_detour_policy=str(detour_policy),
        celestial_audio_mode=str(audio_mode),
    )


def _detect_manual_steering_toward_threat(
    worker: Any,
    *,
    rad_snap: Any,
    from_callback: bool,
    now_mono: float | None = None,
) -> bool:
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    if from_callback:
        cache = getattr(worker, '_celestial_last_manual_steer_cache', None)
        if isinstance(cache, tuple) and len(cache) == 2:
            cached_val, cached_ts = cache
            if 0.0 <= (now_m - float(cached_ts)) <= 0.35:
                return bool(cached_val)
        return False

    def _cache_and_return(val: bool) -> bool:
        worker._celestial_last_manual_steer_cache = (bool(val), now_m)
        return bool(val)

    prev_dec = getattr(worker, '_latest_safety_decision', None)
    if prev_dec is None or not getattr(prev_dec, 'detour_active', False):
        worker._prev_safety_threat_off_axis_deg = None
        return _cache_and_return(False)
    probe_fn = getattr(worker, '_flight_steering_probe', None) or getattr(worker, '_steering_probe', None)
    if not callable(probe_fn):
        return _cache_and_return(False)
    try:
        held, last_ns = probe_fn()
    except Exception:
        return _cache_and_return(False)
    obs = getattr(worker, 'input_observer', None)
    clock_fn = getattr(getattr(obs, 'gate', None), 'clock_ns', None) if obs is not None else None
    now_ns = clock_fn() if callable(clock_fn) else time.perf_counter_ns()
    steering_now = bool(held) or (
        isinstance(last_ns, int) and last_ns > 0 and 0 <= (now_ns - last_ns) <= _STEER_ACTIVE_WINDOW_NS
    )
    if not steering_now:
        worker._prev_safety_threat_off_axis_deg = None
        return _cache_and_return(False)
    prev_sit = getattr(worker, '_latest_celestial_situation', None)
    if prev_sit is None or not getattr(prev_sit, 'threat_present', False) or not getattr(prev_sit, 'threat_in_front', False):
        return _cache_and_return(False)
    cur_off = prev_sit.threat_off_axis_deg
    prev_off = getattr(worker, '_prev_safety_threat_off_axis_deg', None)
    worker._prev_safety_threat_off_axis_deg = cur_off
    slew_err = getattr(prev_dec, 'slew_error_deg', None)
    not_following_detour = _is_finite_num(slew_err) and float(slew_err) > 18.0
    closing_on_threat = prev_off is not None and cur_off <= (float(prev_off) + 0.5)
    return _cache_and_return(bool(not_following_detour and (closing_on_threat or prev_off is None)))


def _resolve_fuel_scoop_rate_active(worker: Any, *, scooping: bool) -> bool | None:
    if not scooping:
        return None
    cs_mon = getattr(worker, 'combat_survival_monitor', None)
    if cs_mon is None or not bool(getattr(cs_mon, '_scoop_active', False)):
        return None
    rate_num = getattr(cs_mon, '_latest_scoop_rate_num', None)
    if not _is_finite_num(rate_num):
        rate_num = getattr(cs_mon, '_scoop_last_rate_num', None)
    if not _is_finite_num(rate_num):
        return None
    return bool(float(rate_num) > 0.01)


def _resolve_fuel_pct(worker: Any, ship_snap: Any, ctx: dict[str, Any], *, is_bg: bool) -> float | None:
    cached_pct = ctx.get('fuel_pct')
    if is_bg:
        return float(cached_pct) if _is_finite_num(cached_pct) else None
    read_val = getattr(worker, '_read_valid_state', None)
    fuel_main = read_val('fuel.main') if callable(read_val) else None
    fuel_cap = read_val('ship.fuel_capacity') if callable(read_val) else None
    ship_fuel = getattr(ship_snap, 'fuel', None) if ship_snap is not None else None
    if not _is_finite_num(fuel_main) and ship_fuel is not None:
        fuel_main = getattr(ship_fuel, 'main_current', None)
    if (not _is_finite_num(fuel_cap) or float(fuel_cap) <= 0.0) and ship_fuel is not None:
        fuel_cap = getattr(ship_fuel, 'main_capacity', None)
    if (not _is_finite_num(fuel_cap) or float(fuel_cap) <= 0.0):
        ctrl = getattr(worker, 'controller', None)
        ship_fb = getattr(ctrl, '_ship_feedback', None) if ctrl is not None else None
        fuel_cap = getattr(ship_fb, '_fuel_capacity', None)
    if _is_finite_num(fuel_main) and _is_finite_num(fuel_cap) and float(fuel_cap) > 0.0:
        return max(0.0, min(100.0, (float(fuel_main) / float(fuel_cap)) * 100.0))
    return float(cached_pct) if _is_finite_num(cached_pct) else None


def _build_safety_situation_input(
    worker: Any,
    *,
    ctx: dict[str, Any],
    ship_snap: Any = None,
    rad_snap: Any = None,
    raw_cmp: Any = None,
    beacon_live: bool = False,
    lookahead_scale: float = 1.0,
    obscured_now: bool = False,
    impact_now: bool = False,
    heat_pct: float | None = None,
    now_mono: float | None = None,
    from_callback: bool = False,
) -> SafetySituationInput:
    now = time.monotonic() if now_mono is None else float(now_mono)
    read_val = getattr(worker, '_read_valid_state', None)
    can_read = not from_callback and callable(read_val)

    docked = bool(ctx.get('docked', False))
    landed = bool(read_val('vehicle.landed') is True) if can_read else bool(ctx.get('landed', False))
    hyperspace = bool(ctx.get('fsd_jump', False) or getattr(worker, '_hyperspace_jump_in_progress', False))
    supercruise = bool(ctx.get('supercruise', False))
    glide_mode = bool(ctx.get('glide', False))
    orbital_active = bool(getattr(worker, '_orbital_monitor_active', False) or getattr(worker, '_orbital_hud_live', False))

    raw_flags = getattr(getattr(ship_snap, 'status', None), 'flags', None)
    if isinstance(raw_flags, int) and not isinstance(raw_flags, bool):
        has_lat_long = bool(raw_flags & _HAS_LAT_LONG_FLAG)
    elif can_read:
        has_lat_long = read_val('position.altitude') is not None
    else:
        has_lat_long = bool(ctx.get('near_planet', False))

    fsd_charging = (
        (read_val('flight.fsd_charging') is True)
        if can_read
        else bool(ctx.get('fsd_charging', False) or getattr(worker, '_fsd_charge_started_mono', None) is not None)
    )
    sco_active = (
        (read_val('flight.supercruise_overcharge') is True)
        if can_read
        else bool(ctx.get('sco_active', False))
    )
    auto_arrival_suppressed = bool(
        raw_cmp is not None and getattr(raw_cmp, 'source', None) == 'auto_arrival_suppressed'
    )
    nav_target = None if auto_arrival_suppressed else (
        getattr(ship_snap, 'nav_target', None) if ship_snap is not None else None
    )
    raw_sys = ctx.get('sys_addr')
    sys_addr = raw_sys if (not isinstance(raw_sys, bool) and isinstance(raw_sys, int) and raw_sys > 0) else 0
    recent_jump_mono = float(getattr(worker, '_last_fsd_jump_arrival_mono', -1e9))
    post_jump_arr = bool(supercruise and 0.0 <= (now - recent_jump_mono) <= 35.0)
    sc_bodies_ok = bool(supercruise and not docked and not landed and not hyperspace and ship_snap is not None)

    return SafetySituationInput(
        now_mono=now,
        docked=docked,
        landed=landed,
        hyperspace=hyperspace,
        supercruise=supercruise,
        glide_mode=glide_mode,
        has_lat_long=has_lat_long,
        orbital_cruise_active=orbital_active,
        fsd_charging=fsd_charging,
        sca_active=bool(ctx.get('supercruise_assist', False)),
        fuel_scooping=bool(ctx.get('scooping', False)),
        fuel_scoop_rate_active=_resolve_fuel_scoop_rate_active(worker, scooping=bool(ctx.get('scooping', False))),
        fuel_pct=_resolve_fuel_pct(worker, ship_snap, ctx, is_bg=from_callback),
        heat_pct=heat_pct,
        overheating=bool(ctx.get('overheating', False)),
        impact_warning=bool(impact_now),
        sco_active=sco_active,
        post_jump_arrival_active=post_jump_arr,
        docking_granted=bool(getattr(worker, '_docking_granted_active', False)),
        system_address=sys_addr,
        location_body=str(ctx.get('body_name') or ''),
        location_body_id=ctx.get('approach_bid'),
        nav_target=nav_target,
        radar_snap=rad_snap,
        compass_snap=raw_cmp,
        beacon_active=bool(beacon_live),
        lookahead_scale=lookahead_scale,
        target_obscured=bool(obscured_now),
        manual_steering_toward_threat=_detect_manual_steering_toward_threat(
            worker, rad_snap=rad_snap, from_callback=from_callback, now_mono=now,
        ),
        gui_focus=ctx.get('gui_focus'),
        window_focused=bool(ctx.get('is_fg', True)),
        dashboard_open=bool(ctx.get('dash_open', False)),
        docking_computer_active=bool(ctx.get('docking_computer', False)),
        compass_mode=getattr(nav_target, 'compass_mode', None),
        body_physics=(getattr(ship_snap, 'body_physics', None) if sc_bodies_ok else None),
        nearby_bodies=(tuple(getattr(ship_snap, 'nearby_bodies', ()) or ()) if sc_bodies_ok else ()),
    )


def _is_star_blocking_forward_path(
    *,
    supercruise: bool,
    docked: bool,
    situation: CelestialSituation | None,
    decision: SafetyDecision | None,
    cfg: GuardConfig,
) -> bool:
    if cfg.celestial_guard_mode == 'off' or not supercruise or docked:
        return False
    if situation is None or decision is None:
        return False
    if getattr(decision, 'bypass_active', False) or getattr(decision, 'planetary_monitor_owns_presentation', False):
        return False
    if situation.phase in (
        FlightPhase.DOCKED_OR_LANDED,
        FlightPhase.HYPERSPACE,
        FlightPhase.SUPERCRUISE_SCA,
    ):
        return False
    return bool(
        getattr(decision, 'detour_active', False)
        or (
            situation.threat_present
            and situation.threat_in_front
            and (situation.threat_clearance_deg < 12.0 or situation.target_obscured)
            and (
                situation.threat_body_class == 'star'
                or situation.threat_is_danger_rgba
                or situation.threat_is_hazard
            )
        )
    )


def evaluate_celestial_safety(
    worker: Any,
    *,
    ctx: dict[str, Any],
    ship_snap: Any = None,
    rad_snap: Any = None,
    raw_cmp: Any = None,
    beacon_live: bool = False,
    lookahead_scale: float = 1.0,
    obscured_now: bool = False,
    impact_now: bool = False,
    heat_pct: float | None = None,
    now_mono: float | None = None,
    from_callback: bool = False,
    _lock_held: bool = False,
) -> tuple[CelestialSituation, SafetyDecision]:
    """Build ``CelestialSituation`` and evaluate ``SafetyDecision`` for one runtime tick."""
    lock_cm = nullcontext() if _lock_held else _worker_enh_lock(worker)
    with lock_cm:
        builder, arbiter = _ensure_celestial_safety(worker)
        cfg = _guard_config_for_worker(worker)
        inp = _build_safety_situation_input(
            worker,
            ctx=ctx,
            ship_snap=ship_snap,
            rad_snap=rad_snap,
            raw_cmp=raw_cmp,
            beacon_live=beacon_live,
            lookahead_scale=lookahead_scale,
            obscured_now=obscured_now,
            impact_now=impact_now,
            heat_pct=heat_pct,
            now_mono=now_mono,
            from_callback=from_callback,
        )
        situation = builder.build(inp)
        decision = arbiter.evaluate(situation, cfg)
        worker._latest_celestial_situation = situation
        worker._latest_safety_decision = decision
        worker._star_blocks_forward_path = _is_star_blocking_forward_path(
            supercruise=bool(inp.supercruise),
            docked=bool(inp.docked),
            situation=situation,
            decision=decision,
            cfg=cfg,
        )
        if not from_callback and isinstance(getattr(worker, 'state', None), dict):
            worker.state['celestial_safety'] = {
                'tier': int(decision.tier),
                'reason': decision.reason,
                'phase': situation.phase.value,
                'target_intent': situation.target_intent.value,
                'body_class': situation.threat_body_class,
                'bypass_active': decision.bypass_active,
                'detour_active': decision.detour_active,
                'audio_cue_active': decision.audio_cue_active,
                'planetary_owns': decision.planetary_monitor_owns_presentation,
                'guard_mode': cfg.celestial_guard_mode,
            }
        return situation, decision


def toggle_celestial_bypass_hotkey(worker: Any) -> tuple[str, bool, dict[str, Any]]:
    """Evaluate current situation and toggle target/body-scoped bypass for ``Left Alt + X``."""
    snap_ctx_fn = getattr(worker, '_snapshot_enhanced_context', None)
    ctx = snap_ctx_fn(from_callback=False) if callable(snap_ctx_fn) else {}
    ship_fn = getattr(worker, '_latest_ship_state_snapshot', None)
    ship_snap = ship_fn() if callable(ship_fn) else None
    heat_fn = getattr(worker, '_fresh_heat_pct', None)
    heat_pct = heat_fn() if callable(heat_fn) else None

    with _worker_enh_lock(worker):
        builder, arbiter = _ensure_celestial_safety(worker)
        cfg = _guard_config_for_worker(worker)
        if cfg.celestial_guard_mode == 'off':
            return (
                pick('천체 안전 가드가 꺼져 있습니다', 'Celestial safety guard is off'),
                False,
                {'status': 'guard_off'},
            )

        rad_snap = getattr(worker, '_latest_radar_snap', None)
        raw_cmp = getattr(worker, '_latest_raw_compass_snap', None)
        sb = getattr(worker, 'spatial_beacon', None)
        beacon_live = bool(sb is not None and getattr(sb, 'enabled', False))

        inp = _build_safety_situation_input(
            worker,
            ctx=ctx,
            ship_snap=ship_snap,
            rad_snap=rad_snap,
            raw_cmp=raw_cmp,
            beacon_live=beacon_live,
            heat_pct=heat_pct,
            from_callback=False,
        )
        situation = builder.build(inp)
        if phase_group_for_phase(situation.phase) == 'reset':
            arbiter.clear_bypass()
            return (
                pick(
                    '현재 상태에서는 천체 우회 일시 해제를 사용할 수 없습니다',
                    'Celestial safety bypass is unavailable right now',
                ),
                False,
                {'status': 'unavailable', 'phase': situation.phase.value},
            )

        armed = arbiter.toggle_bypass(situation)
        worker._latest_celestial_situation = situation
        worker._latest_safety_decision = arbiter.evaluate(situation, cfg)

    if callable(getattr(worker, '_evaluate_enhanced_beacon', None)):
        worker._evaluate_enhanced_beacon(enqueue_speech=False)

    scope = situation.to_bypass_scope()
    label = scope.body_name or situation.target_name
    if armed:
        msg = (
            t('{label} 천체 안전 우회 일시 해제 켜짐', 'Celestial safety bypass armed for {label}', label=label)
            if label
            else pick('천체 안전 우회 일시 해제 켜짐', 'Celestial safety bypass armed')
        )
    else:
        msg = pick(
            '천체 안전 우회 일시 해제 꺼짐, 안전 가드 복원',
            'Celestial safety bypass cleared, safety guard restored',
        )
    return msg, armed, {
        'status': 'armed' if armed else 'cleared',
        'phase': situation.phase.value,
        'body_name': scope.body_name,
        'locked_target_id': scope.locked_target_id,
        'system_address': scope.system_address,
    }


def apply_radar_safety_decision(
    worker: Any,
    latest_snap: Any,
    enh_sol: Any,
    *,
    allow_audio: bool,
    allow_speech: bool,
    supercruise_now: bool,
    docked_now: bool,
    near_planet_now: bool,
    landing_approach_now: bool,
    overheating_now: bool,
    scooping_now: bool,
    impact_now: bool,
) -> None:
    """Apply single-authority ``SafetyDecision`` to tactical radar speech & audio beacons."""
    star_adv = getattr(worker, 'star_avoidance', None)
    if star_adv is None:
        return

    blocks_changed = False
    with _worker_enh_lock(worker):
        safety_dec = getattr(worker, '_latest_safety_decision', None)
        evaluated_here = False
        if enh_sol is None or safety_dec is None:
            snap_ctx_fn = getattr(worker, '_snapshot_enhanced_context', None)
            ctx = snap_ctx_fn(from_callback=False) if callable(snap_ctx_fn) else {
                'docked': docked_now,
                'supercruise': supercruise_now,
                'overheating': overheating_now,
                'scooping': scooping_now,
                'near_planet': near_planet_now,
            }
            ship_fn = getattr(worker, '_latest_ship_state_snapshot', None)
            ship_snap = ship_fn() if callable(ship_fn) else None
            heat_fn = getattr(worker, '_fresh_heat_pct', None)
            heat_pct = heat_fn() if callable(heat_fn) else None
            sb = getattr(worker, 'spatial_beacon', None)
            beacon_live = bool(sb is not None and getattr(sb, 'enabled', False))
            raw_cmp = getattr(worker, '_latest_raw_compass_snap', None)
            _sit, safety_dec = evaluate_celestial_safety(
                worker,
                ctx=ctx,
                ship_snap=ship_snap,
                rad_snap=latest_snap,
                raw_cmp=raw_cmp,
                beacon_live=beacon_live,
                obscured_now=bool(star_adv.is_obscured_armed()),
                impact_now=impact_now,
                heat_pct=heat_pct,
                from_callback=False,
                _lock_held=True,
            )
            evaluated_here = True

        collider_snd = getattr(worker, 'collider_soundscape', None)
        sb = getattr(worker, 'spatial_beacon', None)
        beacon_guiding = bool(sb is not None and sb.enabled)
        soundscape_celestial_active = bool(
            allow_audio
            and beacon_guiding
            and collider_snd is not None
            and collider_snd.enabled
            and not collider_snd.status().get('backend_error')
            and enh_sol is not None
            and any(c.kind in ('hazard_star', 'planet_body') for c in enh_sol.colliders)
        )

        suppress_legacy_speech = (not allow_speech) or bool(
            not evaluated_here
            or (soundscape_celestial_active and enh_sol is not None and enh_sol.detour_active and beacon_guiding)
        )
        heat_fn = getattr(worker, '_fresh_heat_pct', None)
        decision = star_adv.evaluate(
            latest_snap,
            overheating=overheating_now,
            heat_pct=(heat_fn() if callable(heat_fn) else None),
            scooping=scooping_now,
            impact=impact_now,
            supercruise=supercruise_now,
            body_is_planet=near_planet_now,
            suppress_planet_looming=landing_approach_now,
            intentional_body_approach=bool(enh_sol is not None and getattr(enh_sol, 'intentional_body_approach', False)),
            audio_evasion_active=(allow_audio or soundscape_celestial_active),
            suppress_speech=suppress_legacy_speech,
            safety_decision=safety_dec,
        )
        safety_sit = getattr(worker, '_latest_celestial_situation', None)
        cfg_rad = _guard_config_for_worker(worker)
        prev_blocks = bool(getattr(worker, '_star_blocks_forward_path', False))
        new_blocks = bool(
            (decision.blocks_forward_path and supercruise_now and not docked_now)
            or _is_star_blocking_forward_path(
                supercruise=supercruise_now,
                docked=docked_now,
                situation=safety_sit,
                decision=safety_dec,
                cfg=cfg_rad,
            )
        )
        if new_blocks != prev_blocks:
            worker._star_blocks_forward_path = new_blocks
            blocks_changed = True

        audio_mode = str(getattr(worker, '_celestial_audio_mode', 'auto') or 'auto')
        if soundscape_celestial_active or not allow_audio or not bool(getattr(safety_dec, 'audio_cue_active', False)):
            if worker.proximity_beacon is not None:
                if hasattr(worker.proximity_beacon, 'set_celestial_audio_mode'):
                    worker.proximity_beacon.set_celestial_audio_mode(audio_mode)
                worker.proximity_beacon.update_star_evasion(
                    active=False,
                    behind_safe=decision.behind_safe,
                    suppressed=False,
                )
        else:
            if worker.proximity_beacon is None:
                worker.proximity_beacon = ProximityAudioBeacon(enabled=True)
            if hasattr(worker.proximity_beacon, 'set_celestial_audio_mode'):
                worker.proximity_beacon.set_celestial_audio_mode(audio_mode)
            if worker.proximity_beacon.enabled:
                if hasattr(worker.proximity_beacon, 'update_celestial_decision'):
                    worker.proximity_beacon.update_celestial_decision(safety_dec, suppressed=False)
                else:
                    worker.proximity_beacon.update_star_evasion(
                        active=True,
                        escape_local_ruf=decision.escape_local_ruf,
                        escape_direction_code=decision.escape_direction_code,
                        urgency=decision.urgency,
                        behind_safe=decision.behind_safe,
                        suppressed=False,
                    )
                if worker.proximity_beacon.status().get('backend_error'):
                    worker._proximity_error_announced = True

        if worker.proximity_beacon is not None and isinstance(getattr(worker, 'state', None), dict):
            worker.state['proximity_beacon'] = worker.proximity_beacon.status()

    if blocks_changed:
        sync_dash = getattr(worker, '_sync_dashboard_context', None)
        if callable(sync_dash):
            sync_dash()

    if decision.speech and allow_speech:
        msg = worker.engine.make_message(
            decision.speech,
            decision.priority,
            f'{decision.key or "star:evade"}:{time.monotonic_ns()}',
            scope='status',
        )
        worker.deliver([msg])
        worker.record('system', 'star_avoidance_alert', {
            'trigger': 'thermal_radar',
            'text': decision.speech,
            'priority': decision.priority,
            'behind_safe': decision.behind_safe,
            'escape_direction': decision.escape_direction_code,
            'radar': latest_snap.to_record(),
        })


def format_obscured_hint_if_allowed(
    worker: Any,
    rad_snap: Any,
    *,
    supercruise_now: bool,
    near_planet_obs: bool,
) -> str | None:
    """Return obscured guidance unless guard is off, bypassed, SCA, or planetary-owned."""
    star_adv = getattr(worker, 'star_avoidance', None)
    if star_adv is None:
        return None
    dec = getattr(worker, '_latest_safety_decision', None)
    cfg = _guard_config_for_worker(worker)
    if cfg.celestial_guard_mode == 'off':
        return None
    if dec is not None:
        if getattr(dec, 'planetary_monitor_owns_presentation', False):
            return None
        if getattr(dec, 'bypass_active', False):
            return None
        if getattr(dec, 'phase', None) == FlightPhase.SUPERCRUISE_SCA:
            return None
    key_fn = getattr(worker, '_format_bound_action_key', None)
    sc_key = key_fn('Supercruise') if callable(key_fn) else None
    return star_adv.format_target_obscured_guidance(
        rad_snap,
        supercruise=supercruise_now,
        supercruise_key_label=sc_key,
        body_is_planet=near_planet_obs,
    )
