"""Live DSS (Detailed Surface Scanner) guidance engine combining native pools and SaaHUDApp.

Uses verified read-only snapshots from ``native.hubs.universe.read_dss_native_state`` and
``native.hubs.scaleform.read_saa_hud`` to provide:
- bilingual KO/EN entry, body-change, probe-launch, status-warning, and milestone speech,
- continuous Synthizer stereo/pitch aim audio toward optimal probe pattern targets (or ring lock),
- ringed-planet priority tracking so mapped rings never mark the parent body complete or hijack aim,
- front/back view tracking, over-efficiency warnings, and post-scan biological/geological filter announcements.
"""
from __future__ import annotations

import math
import time
from typing import Any, Callable

from .dss_aim import (
    DSS_NARROW_TARGET_RADIUS_PX,
    DSS_SESSION_LOCK_ENTER_DEG,
    DSS_SESSION_LOCK_EXIT_DEG,
    DssSessionAim,
    ProbePatternTarget,
    _format_completion_message,
    _format_reposition_message,
    _format_side_label,
    _format_status_warning,
    _format_summary_text,
    _format_surface_coverage_suffix,
    apparent_capture_radius_px,
    build_probe_pattern,
    compute_dss_aim_error,
    direction_cone_signs,
    has_non_finite_dot_fields,
    is_ring_body_name,
    lock_thresholds_for_efficiency,
    probe_footprint_half_angle_deg,
    ring_parent_body_name,
)
from .dss_coverage import (
    estimate_hud_focal_px,
    evaluate_crosshair_surface_state,
    evaluate_dss_coverage,
    predict_aim_world_point,
)
from .dss_guide import DSS_COVERAGE_MILESTONES, DssAudioBackend
from .i18n import pick, plural_en, t

DSS_SESSION_REANNOUNCE_COOLDOWN_S = 1.8
DSS_SESSION_REANNOUNCE_MIN_DELTA_DEG = 8.0
DSS_SESSION_MISS_COOLDOWN_S = 2.0
DSS_SESSION_STATIONARY_REMIND_S = 6.0
DSS_SESSION_FLIP_COOLDOWN_S = 0.35
DSS_SESSION_BLOCKED_REMIND_S = 6.0
DSS_REPOSITION_REMIND_S = 8.0
DSS_RING_OCCLUDED_DWELL_S = 0.45
DSS_RING_POST_LOCK_GRACE_S = 0.85
DSS_LAUNCH_PAIR_WINDOW_S = 0.40
DSS_IN_FLIGHT_TTL_S = 16.0
DSS_REPOSITION_DWELL_S = 0.65
DSS_FOCAL_STATIONARY_MAX_DELTA_PX = 10.0
DSS_REPOSITION_IN_FLIGHT_DONE_PCT = 88.0
_MAX_FOCAL_SAMPLES = 7
_MAX_MAPPED_RING_BODIES = 64
_MAX_BODY_PROGRESS = 64
_MAX_DYNAMIC_SKIPPED = 32
_BLOCKING_STATUS_KINDS = frozenset({'too_fast', 'too_close', 'out_of_range', 'out_of_ammo', 'reloading'})


class DssSessionGuide:
    """Stateful live DSS guide coordinating audio, pattern targeting, and event speech."""

    def __init__(
        self,
        *,
        audio: Any = None,
        audio_enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        if audio is not None:
            self._audio = audio
            self._owns_audio = False
        elif audio_enabled:
            self._audio = DssAudioBackend()
            self._owns_audio = True
        else:
            self._audio = None
            self._owns_audio = False
        self._closed = False
        self._mapped_rings_by_body: dict[str, set[str]] = {}
        self._body_progress: dict[str, dict[str, Any]] = {}
        self._completed_bodies: set[str] = set()
        self._active = False
        self.reset()

    def _body_progress_key(self, body_id: int | None = None, body_name: str | None = None) -> str | None:
        name = body_name if body_name is not None else self._body_name
        if isinstance(name, str) and name.strip():
            return name.strip().casefold()
        bid = body_id if body_id is not None else self._body_id
        return f'#{bid}' if bid is not None else None

    def _save_body_progress(self) -> None:
        if not getattr(self, '_active', False):
            return
        key = self._body_progress_key()
        if not key:
            return
        if self._scan_complete:
            self._body_progress.pop(key, None)
            return
        if key not in self._body_progress and len(self._body_progress) >= _MAX_BODY_PROGRESS:
            self._body_progress.pop(next(iter(self._body_progress)), None)
        self._body_progress[key] = {
            'pattern_idx': self._pattern_idx,
            'efficiency_target': self._efficiency_target,
            'milestones_spoken': set(self._milestones_spoken),
        }

    def _note_completed_body(self, body_id: int | None = None, body_name: str | None = None) -> None:
        key = self._body_progress_key(body_id, body_name)
        if not key:
            return
        if key not in self._completed_bodies and len(self._completed_bodies) >= _MAX_BODY_PROGRESS:
            self._completed_bodies.discard(next(iter(self._completed_bodies)))
        self._completed_bodies.add(key)

    def _next_unskipped_index(self) -> int | None:
        n = len(self._pattern)
        if n <= 0:
            return None
        for offset in range(1, n + 1):
            cand = (self._pattern_idx + offset) % n
            if cand not in self._ring_skipped_indices:
                return cand
        return None

    def reset(self) -> None:
        self._save_body_progress()
        self._active = False
        self._body_id: int | None = None
        self._body_name: str | None = None
        self._efficiency_target: int | None = None
        self._remaining_probes: int | None = None
        self._total_probes: int | None = None
        self._active_probes_count = 0
        self._coverage_pct = 0
        self._num_impacts: int | None = None
        self._impacts_over_efficiency = False
        self._planet_side = 'unknown'
        self._status_kind = ''
        self._max_launch_speed_m_s: float | None = None
        self._is_ring = False
        self._active_filter: str | None = None
        self._scan_complete = False
        self._milestones_spoken: set[int] = set()
        self._pattern: tuple[ProbePatternTarget, ...] = build_probe_pattern(None)
        self._pattern_idx = 0
        self._locked = False
        self._last_aim: DssSessionAim | None = None
        self._last_aim_spoken_at = -math.inf
        self._last_miss_spoken_at = -math.inf
        self._last_spoken_dir_sig: tuple[int, int] | None = None
        self._last_spoken_was_miss: bool | None = None
        self._last_spoken_was_ring: bool | None = None
        self._last_spoken_off_axis_deg: float | None = None
        self._last_blocked_spoken_at = -math.inf
        self._last_locked_at = -math.inf
        self._last_rem_drop_at = -math.inf
        self._narrow_hint_spoken = False
        self._last_lock_enter_deg: float | None = None
        self._last_apparent_radius_px: float | None = None
        self._hud_focal_px: float | None = None
        self._hud_focal_samples: list[float] = []
        self._prev_focal_dot_dist_px: float | None = None
        self._reposition_blocked_since: float | None = None
        self._last_valid_ticks: tuple[tuple[float, float], ...] = ()
        self._prev_native_impact_count: int | None = None
        self._saw_unmapped_in_session = False
        self._ring_blocked_since: float | None = None
        self._ring_skipped_indices: set[int] = set()
        self._all_ring_blocked_spoken_at = -math.inf
        self._last_reposition_dir: str | None = None
        self._last_reposition_pair: tuple[str | None, str | None] = (None, None)
        self._last_reposition_spoken_at = -math.inf
        self._dynamic_target: ProbePatternTarget | None = None
        self._dynamic_target_world: tuple[float, float, float] | None = None
        self._dynamic_coverage_active = False
        self._all_remaining_ring_blocked = False
        self._ring_skipped_world: list[tuple[float, float, float]] = []
        self._in_flight_world_pts: list[tuple[tuple[float, float, float], float]] = []
        self._native_mapped_ring_ids: set[int] = set()
        self._native_coverage_pct: float | None = None
        self._prev_native_mapped = False
        self._crosshair_surface = 'unknown'
        self._last_hud_active = False
        self._last_angle_kind = 'none'
        self._last_dot_visible: bool | None = None
        self._last_aim_corrupt = False
        self._last_hud = None
        self._last_native = None
        self.silence()

    def silence(self) -> None:
        if not self._closed and self._audio is not None:
            self._audio.silence()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._mapped_rings_by_body.clear()
        self._body_progress.clear()
        self._completed_bodies.clear()
        if self._owns_audio and self._audio is not None:
            self._audio.close()
        elif self._audio is not None:
            self._audio.silence()

    @property
    def current_target(self) -> ProbePatternTarget:
        if self._dynamic_target is not None:
            return self._dynamic_target
        if not self._pattern:
            self._pattern = build_probe_pattern(self._efficiency_target)
            self._pattern_idx = 0
        return self._pattern[self._pattern_idx % len(self._pattern)]

    def note_mapped_ring(self, body_name: str | None) -> bool:
        """Record a completed ring name under its parent body (bounded to 64 parent bodies)."""
        if not is_ring_body_name(body_name):
            return False
        ring_clean = body_name.strip()
        parent = ring_parent_body_name(ring_clean) or self._body_name
        if not parent:
            return False
        pkey = parent.strip().casefold()
        if not pkey:
            return False
        if pkey not in self._mapped_rings_by_body and len(self._mapped_rings_by_body) >= _MAX_MAPPED_RING_BODIES:
            oldest = next(iter(self._mapped_rings_by_body))
            self._mapped_rings_by_body.pop(oldest, None)
        self._mapped_rings_by_body.setdefault(pkey, set()).add(ring_clean.casefold())
        return True

    def _mapped_rings_for_body(self, body_name: str | None = None) -> set[str]:
        target = body_name if body_name is not None else self._body_name
        if not isinstance(target, str):
            return set()
        key = target.strip().casefold()
        if not key:
            return set()
        return self._mapped_rings_by_body.get(key, set())

    def _mapped_ring_total(self, body_name: str | None = None) -> int:
        return max(len(self._mapped_rings_for_body(body_name)), len(self._native_mapped_ring_ids))

    def _prefer_planet_mode(self, eff_target: int | None = None, body_name: str | None = None) -> bool:
        eff = eff_target if (type(eff_target) is int and eff_target > 0) else self._efficiency_target
        return bool(type(eff) is int and eff > 0)

    def _reset_for_body(self, *, body_id: int | None, body_name: str | None, eff_target: int | None) -> None:
        self._body_id = body_id
        self._body_name = body_name
        self._efficiency_target = eff_target
        self._pattern = build_probe_pattern(eff_target)
        self._pattern_idx = 0
        self._coverage_pct = 0
        self._num_impacts = None
        self._impacts_over_efficiency = False
        self._scan_complete = False
        self._milestones_spoken.clear()
        self._locked = False
        self._last_aim = None
        self._last_aim_spoken_at = -math.inf
        self._last_miss_spoken_at = -math.inf
        self._last_spoken_dir_sig = None
        self._last_spoken_was_miss = None
        self._last_spoken_was_ring = None
        self._last_spoken_off_axis_deg = None
        self._last_blocked_spoken_at = -math.inf
        self._last_locked_at = -math.inf
        self._last_rem_drop_at = -math.inf
        self._narrow_hint_spoken = False
        self._last_lock_enter_deg = None
        self._last_apparent_radius_px = None
        self._hud_focal_px = None
        self._hud_focal_samples = []
        self._prev_focal_dot_dist_px = None
        self._reposition_blocked_since = None
        self._last_valid_ticks = ()
        self._prev_native_impact_count = None
        self._saw_unmapped_in_session = False
        self._ring_blocked_since = None
        self._ring_skipped_indices = set()
        self._all_ring_blocked_spoken_at = -math.inf
        self._last_reposition_dir = None
        self._last_reposition_pair = (None, None)
        self._last_reposition_spoken_at = -math.inf
        self._dynamic_target = None
        self._dynamic_target_world = None
        self._dynamic_coverage_active = False
        self._all_remaining_ring_blocked = False
        self._ring_skipped_world = []
        self._in_flight_world_pts = []
        self._native_mapped_ring_ids = set()
        self._native_coverage_pct = None
        self._prev_native_mapped = False
        self._crosshair_surface = 'unknown'
        self._last_hud_active = False
        self._last_angle_kind = 'none'
        self._last_dot_visible = None
        self._last_aim_corrupt = False
        self._remaining_probes = None
        self._active_probes_count = 0
        self._is_ring = False
        self._status_kind = ''
        self._active_filter = None

    def _resolve_side(self, native_snap: Any, hud_snap: Any) -> str:
        hud_side = getattr(hud_snap, 'planet_side', 'unknown') if hud_snap is not None else 'unknown'
        if hud_side in ('front', 'back'):
            return hud_side
        nat_side = getattr(native_snap, 'planet_side', None) if native_snap is not None else None
        if nat_side == 1:
            return 'back'
        if nat_side == 0:
            return 'front'
        return 'unknown'

    def update(
        self,
        native_snap: Any,
        hud_snap: Any,
        *,
        fallback_body_name: str | None = None,
        dashboard_open: bool = False,
        foreground: bool = True,
    ) -> list[tuple[str, str]]:
        native_active = bool(getattr(native_snap, 'active', False))
        hud_active = bool(getattr(hud_snap, 'active', False))
        if self._closed or not (native_active or hud_active):
            self.silence()
            return []

        native_snap = native_snap if native_active else None
        hud_snap = hud_snap if hud_active else None
        self._last_native = native_snap
        self._last_hud = hud_snap
        said: list[tuple[str, str]] = []
        now = self._clock()

        body_id = getattr(native_snap, 'target_body_id', None) if native_snap is not None else None
        raw_name = (getattr(hud_snap, 'target_name', None) if hud_snap is not None else None) or fallback_body_name
        body_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None

        eff_target = getattr(hud_snap, 'efficiency_target', None) if hud_snap is not None else None
        rem_probes = (
            getattr(hud_snap, 'remaining_probes', None)
            if hud_snap is not None and getattr(hud_snap, 'remaining_probes', None) is not None
            else (getattr(native_snap, 'remaining_probes', None) if native_snap is not None else None)
        )
        tot_probes = (
            getattr(hud_snap, 'total_probes', None)
            if hud_snap is not None and getattr(hud_snap, 'total_probes', None) is not None
            else (getattr(native_snap, 'total_probes', None) if native_snap is not None else None)
        )
        ap_cnt = getattr(native_snap, 'active_probes_count', 0) if native_snap is not None else None
        nat_is_ring = bool(getattr(native_snap, 'is_ring', False)) if native_snap is not None else None
        max_spd = getattr(native_snap, 'max_launch_speed_m_s', None) if native_snap is not None else None
        if max_spd is not None:
            self._max_launch_speed_m_s = max_spd

        hud_angle_kind = 'none'
        hud_dot_vis: bool | None = None
        hud_corrupt = False
        if hud_snap is not None:
            hud_angle_kind = getattr(hud_snap, 'angle_kind', 'none') or 'none'
            hud_dot_vis = getattr(hud_snap, 'target_dot_visible', None)
            hud_corrupt = has_non_finite_dot_fields(hud_snap)
            self._last_hud_active = True
            self._last_angle_kind = hud_angle_kind
            self._last_dot_visible = hud_dot_vis
            self._last_aim_corrupt = hud_corrupt

        entering = not self._active
        body_changed = (
            self._active
            and (
                (body_id is not None and self._body_id is not None and body_id != self._body_id)
                or (body_name is not None and self._body_name is not None and body_name.casefold() != self._body_name.casefold())
            )
        )
        if entering or body_changed:
            if body_changed:
                self._save_body_progress()
            self._reset_for_body(body_id=body_id, body_name=body_name, eff_target=eff_target)
            saved_key = self._body_progress_key(body_id, body_name)
            saved = self._body_progress.get(saved_key) if saved_key else None
            if saved is not None:
                self._milestones_spoken.update(saved.get('milestones_spoken', ()))
                if (saved.get('efficiency_target') == eff_target or eff_target is None) and self._pattern:
                    self._pattern_idx = int(saved.get('pattern_idx', 0)) % len(self._pattern)
            init_cov = getattr(hud_snap, 'coverage_pct', None) if hud_snap is not None else None
            if hud_snap is not None:
                self._last_hud_active = True
                self._last_angle_kind = hud_angle_kind
                self._last_dot_visible = hud_dot_vis
                self._last_aim_corrupt = hud_corrupt
                if type(init_cov) is int and 0 < init_cov < 100:
                    self._coverage_pct = max(self._coverage_pct, init_cov)
                    self._milestones_spoken.update(m for m in DSS_COVERAGE_MILESTONES if m <= init_cov)
            # Sync mapped rings and live coverage ratio directly from ProbeMgr + 0x690.
            self._sync_native_coverage(native_snap)
            nat_mapped = bool(getattr(native_snap, 'native_mapped', False)) if native_snap is not None else False
            nat_cov_present = (
                native_snap is not None
                and getattr(native_snap, 'native_coverage', None) is not None
            )
            if type(init_cov) is int and 0 <= init_cov < 100:
                if saved_key:
                    self._completed_bodies.discard(saved_key)
                self._saw_unmapped_in_session = True
            elif nat_cov_present and not nat_mapped:
                self._saw_unmapped_in_session = True
            already_mapped = bool(
                (init_cov == 100)
                or nat_mapped
                or (saved_key and saved_key in self._completed_bodies and hud_snap is None)
            )
            self._active = True
            self._total_probes = tot_probes
            self._remaining_probes = rem_probes
            self._active_probes_count = ap_cnt if ap_cnt is not None else 0
            self._is_ring = nat_is_ring if nat_is_ring is not None else False
            is_ring = self._is_ring
            self._planet_side = self._resolve_side(native_snap, hud_snap)
            parts = [
                t('지표면 스캐너 활성, {body}', 'Surface scanner active, {body}', body=body_name)
                if body_name
                else pick('지표면 스캐너 활성', 'Surface scanner active')
            ]
            has_eff = (type(eff_target) is int and eff_target > 0)
            if has_eff:
                parts.append(t('효율 목표 {n}개', 'efficiency target {n}', n=eff_target))
            if already_mapped:
                self._scan_complete = True
                self._coverage_pct = 100
                self._prev_native_mapped = True
                self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
                self._note_completed_body(body_id, body_name)
                parts.append(pick('이미 스캔 완료', 'already mapped'))
            else:
                if 0 < self._coverage_pct < 100:
                    parts.append(t('진행률 {pct}퍼센트', 'coverage {pct} percent', pct=self._coverage_pct))
                if self._pattern_idx > 0:
                    parts.append(t('현재 목표 {lbl}', 'current target {lbl}', lbl=self.current_target.label))
                mapped_rings_n = self._mapped_ring_total(body_name)
                if mapped_rings_n > 0:
                    parts.append(t('고리 {n}개 완료', '{rings} mapped', n=mapped_rings_n, rings=plural_en(mapped_rings_n, 'ring')))
                elif is_ring:
                    parts.append(
                        pick('고리 대상', 'ring target')
                        if (hud_snap is not None and not has_eff)
                        else pick('고리 조준 중', 'aiming at ring')
                    )
            if type(rem_probes) is int:
                parts.append(t('프로브 {n}개 남음', '{probes} remaining', n=rem_probes, probes=plural_en(rem_probes, 'probe')))
            said.append(('dss:enter', ', '.join(parts)))
            self._update_hud_focal_px(native_snap, hud_snap)
        else:
            if nat_is_ring is not None:
                self._is_ring = nat_is_ring
            is_ring = self._is_ring
            if body_id is not None and self._body_id is None:
                self._body_id = body_id
            if body_name is not None and self._body_name is None:
                self._body_name = body_name
            if type(eff_target) is int and eff_target > 0 and self._efficiency_target != eff_target:
                self._efficiency_target = eff_target
                self._pattern = build_probe_pattern(eff_target)
                self._pattern_idx = min(self._pattern_idx, len(self._pattern) - 1)
            if type(tot_probes) is int:
                self._total_probes = tot_probes

            self._update_hud_focal_px(native_snap, hud_snap)
            self._sync_native_coverage(native_snap)

            # Deduplicated probe launch detection (remaining drop + delayed active_probes increment = 1 shot).
            rem_dropped = (
                self._remaining_probes is not None
                and rem_probes is not None
                and rem_probes < self._remaining_probes
            )
            ap_increased = (ap_cnt is not None and ap_cnt > self._active_probes_count)
            if rem_dropped:
                self._last_rem_drop_at = now
                launched = True
            elif ap_increased and (now - self._last_rem_drop_at) >= DSS_LAUNCH_PAIR_WINDOW_S:
                launched = True
            else:
                launched = False
            if rem_probes is not None:
                self._remaining_probes = rem_probes
            if ap_cnt is not None:
                self._active_probes_count = ap_cnt
            if launched and not self._scan_complete:
                prefer_planet = self._prefer_planet_mode(eff_target, body_name)
                if hud_snap is not None:
                    shot_on_ring = bool(hud_angle_kind == 'ring' or (is_ring and hud_angle_kind != 'angle'))
                    shot_is_miss = bool(not shot_on_ring and (hud_angle_kind == 'miss' or hud_dot_vis is False or hud_corrupt))
                else:
                    shot_on_ring = bool(is_ring or (self._last_aim is not None and self._last_aim.is_ring))
                    shot_is_miss = bool(not shot_on_ring and (self._last_aim is None or self._last_aim.is_miss))

                if shot_on_ring:
                    if prefer_planet:
                        said.append(('dss:launch', t(
                            '고리 방향 프로브 발사, 현재 목표 {lbl} 유지',
                            'Probe launched toward ring, keeping {lbl}',
                            lbl=self.current_target.label,
                        )))
                    else:
                        said.append(('dss:launch', pick('프로브 발사', 'Probe launched')))
                elif shot_is_miss:
                    said.append(('dss:launch', t(
                        '빗나간 위치에서 프로브 발사, 현재 목표 {lbl} 유지',
                        'Probe launched off target, keeping {lbl}',
                        lbl=self.current_target.label,
                    )))
                else:
                    self._record_in_flight_shot(native_snap, now)
                    if self._dynamic_coverage_active:
                        self._dynamic_target = None
                        self._dynamic_target_world = None
                        self._ring_blocked_since = None
                        self._locked = False
                        self._last_locked_at = -math.inf
                        next_adv = self._compute_live_coverage_advice(native_snap, now, prefer_planet=prefer_planet)
                        if next_adv is not None and next_adv.recommended_target is not None:
                            self._dynamic_target = next_adv.recommended_target
                            self._dynamic_target_world = next_adv.recommended_world_pt
                            said.append(('dss:launch', t('프로브 발사, 다음 목표 {lbl}', 'Probe launched, next target {lbl}', lbl=self.current_target.label)))
                        else:
                            said.append(('dss:launch', pick('프로브 발사', 'Probe launched')))
                    elif len(self._pattern) > 1:
                        self._ring_blocked_since = None
                        nxt_idx = self._next_unskipped_index()
                        self._pattern_idx = nxt_idx if nxt_idx is not None else (self._pattern_idx + 1) % len(self._pattern)
                        self._ring_skipped_indices.discard(self._pattern_idx)
                        self._locked = False
                        self._last_locked_at = -math.inf
                        said.append(('dss:launch', t('프로브 발사, 다음 목표 {lbl}', 'Probe launched, next target {lbl}', lbl=self.current_target.label)))
                    else:
                        said.append(('dss:launch', pick('프로브 발사', 'Probe launched')))

        # Front / back view transition
        side = self._resolve_side(native_snap, hud_snap)
        if not entering and side in ('front', 'back') and side != self._planet_side and self._planet_side in ('front', 'back'):
            self._planet_side = side
            said.append(('dss:side', _format_side_label(side)))
        elif side in ('front', 'back'):
            self._planet_side = side

        # Probe status warnings (too_fast, too_close, out_of_range, out_of_ammo, reloading)
        if hud_snap is not None:
            new_status = getattr(hud_snap, 'status_kind', '')
            if new_status != self._status_kind:
                prev_status = self._status_kind
                self._status_kind = new_status
                if new_status in _BLOCKING_STATUS_KINDS:
                    txt = _format_status_warning(new_status, self._max_launch_speed_m_s)
                    if txt:
                        self._last_blocked_spoken_at = now
                        said.append(('dss:status', txt))
                elif prev_status in _BLOCKING_STATUS_KINDS and new_status == '':
                    said.append(('dss:status', pick('발사 준비 완료', 'Ready to launch')))

        # Impact count & over-efficiency warning
        if hud_snap is not None:
            ni = getattr(hud_snap, 'num_impacts', None)
            if type(ni) is int:
                self._num_impacts = ni
            over = bool(getattr(hud_snap, 'impacts_over_efficiency', False))
            if over and not self._impacts_over_efficiency:
                self._impacts_over_efficiency = True
                said.append(('dss:efficiency', pick('효율 목표 프로브 수 초과', 'Efficiency target exceeded')))
            elif not over:
                self._impacts_over_efficiency = False

        # Coverage milestones & completion
        if not self._scan_complete:
            if hud_snap is not None:
                cov = getattr(hud_snap, 'coverage_pct', None)
                if type(cov) is int and 0 <= cov <= 100:
                    if cov < 100:
                        self._saw_unmapped_in_session = True
                    self._coverage_pct = max(self._coverage_pct, cov)
            elif getattr(native_snap, 'native_mapped', False) and not self._prev_native_mapped:
                self._coverage_pct = 100
            if (
                native_snap is not None
                and getattr(native_snap, 'native_coverage', None) is not None
                and not getattr(native_snap, 'native_mapped', False)
            ):
                self._saw_unmapped_in_session = True
            self._prev_native_mapped = bool(getattr(native_snap, 'native_mapped', False)) if native_snap is not None else self._prev_native_mapped
            if self._coverage_pct >= 100:
                if self._saw_unmapped_in_session:
                    self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
                    said.extend(self._complete_scan(self._body_name))
                else:
                    self._scan_complete = True
                    self._coverage_pct = 100
                    self._locked = False
                    self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
                    self._note_completed_body(self._body_id, self._body_name)
                    self.silence()
                    said.append(('dss:status', pick('이미 스캔 완료', 'Already mapped')))
            else:
                crossed = [m for m in DSS_COVERAGE_MILESTONES if m <= self._coverage_pct and m not in self._milestones_spoken]
                if crossed:
                    self._milestones_spoken.update(crossed)
                    highest = crossed[-1]
                    if self._audio is not None:
                        self._audio.play_milestone_pip(highest / 100.0)
                    said.append(('dss:coverage', t('스캔 진행률 {pct}퍼센트', 'Mapping coverage {pct} percent', pct=highest)))

        # Post-scan surface signal / genus filter cycling
        if hud_snap is not None:
            flt = getattr(hud_snap, 'active_filter', None)
            if flt and flt != self._active_filter:
                prev_flt = self._active_filter
                self._active_filter = flt
                if prev_flt is not None or self._scan_complete:
                    said.append(('dss:filter', t('필터 {name}', 'Filter {name}', name=flt)))

        # Continuous audio + debounced aim cue
        can_audio = bool(foreground and not dashboard_open and not self._scan_complete and hud_snap is not None)
        if not can_audio:
            self.silence()
            return said

        ticks = getattr(hud_snap, 'tick_distances_px', ()) or ()
        if ticks:
            self._last_valid_ticks = ticks
        radius_px = apparent_capture_radius_px(ticks)
        self._last_apparent_radius_px = radius_px
        prefer_planet = self._prefer_planet_mode()

        # Real-time 3D coverage & ring-occlusion target selection when native frame is available.
        cov_advice = self._compute_live_coverage_advice(native_snap, now, prefer_planet=prefer_planet, ticks=ticks)
        if cov_advice is not None:
            self._dynamic_coverage_active = True
            if cov_advice.all_remaining_ring_blocked:
                if (
                    (self._in_flight_world_pts or self._active_probes_count > 0)
                    and cov_advice.estimated_coverage_pct >= DSS_REPOSITION_IN_FLIGHT_DONE_PCT
                ):
                    self._reposition_blocked_since = None
                    self._all_remaining_ring_blocked = False
                    self._last_reposition_pair = (None, None)
                    self.silence()
                    return said
                if self._reposition_blocked_since is None:
                    self._reposition_blocked_since = now
                dwell_met = bool(entering or (now - self._reposition_blocked_since) >= DSS_REPOSITION_DWELL_S)
                if not dwell_met:
                    self._all_remaining_ring_blocked = False
                    return said
                self._all_remaining_ring_blocked = True
                self._dynamic_target = None
                self._dynamic_target_world = None
                self._locked = False
                self._last_aim = None
                self._crosshair_surface = 'unknown'
                self.silence()
                reposition_txt = _format_reposition_message(
                    cov_advice.reposition_direction_ko,
                    cov_advice.reposition_direction_en,
                )
                dir_key = cov_advice.reposition_direction_en or 'plane'
                self._last_reposition_pair = (cov_advice.reposition_direction_ko, cov_advice.reposition_direction_en)
                if (
                    dir_key != self._last_reposition_dir
                    or (now - self._last_reposition_spoken_at) >= DSS_REPOSITION_REMIND_S
                ):
                    self._last_reposition_dir = dir_key
                    self._last_reposition_spoken_at = now
                    said.append(('dss:reposition', reposition_txt))
                return said
            self._reposition_blocked_since = None
            self._all_remaining_ring_blocked = False
            self._last_reposition_pair = (None, None)
            if cov_advice.recommended_target is not None:
                self._dynamic_target = cov_advice.recommended_target
                self._dynamic_target_world = cov_advice.recommended_world_pt
        else:
            self._reposition_blocked_since = None
            self._dynamic_coverage_active = False
            self._all_remaining_ring_blocked = False
            self._dynamic_target = None
            self._dynamic_target_world = None

        lock_enter, lock_exit = lock_thresholds_for_efficiency(
            self._efficiency_target,
            ticks=ticks,
            target_incidence_deg=self.current_target.incidence_deg,
            cap_half_angle_deg=(cov_advice.effective_cap_half_angle_deg if cov_advice is not None else None),
        )
        self._last_lock_enter_deg = lock_enter
        if (
            not self._status_kind
            and not self._narrow_hint_spoken
            and radius_px is not None
            and radius_px < DSS_NARROW_TARGET_RADIUS_PX
        ):
            self._narrow_hint_spoken = True
            said.append((
                'dss:hint',
                pick(
                    '조준 범위가 좁습니다. 더 접근하면 조준이 쉬워집니다',
                    'Target appears small. Moving closer makes aiming easier',
                ),
            ))
        aim = compute_dss_aim_error(
            hud_snap,
            self.current_target,
            is_ring=is_ring,
            prefer_planet=prefer_planet,
            was_locked=self._locked,
            lock_enter_deg=lock_enter,
            lock_exit_deg=lock_exit,
        )
        if aim is None:
            self.silence()
            self._last_aim = None
            self._locked = False
            if (
                self._last_dot_visible is False
                and not self._last_aim_corrupt
                and not self._status_kind
                and not entering
                and (now - self._last_miss_spoken_at) >= DSS_SESSION_MISS_COOLDOWN_S
            ):
                self._last_miss_spoken_at = now
                said.append(('dss:aim', pick('행성 조준 이탈, 행성 쪽으로 이동하세요', 'Off planet, aim toward planet')))
            return said

        prev_locked = self._locked
        prev_aim = self._last_aim
        self._last_aim = aim
        self._locked = aim.locked
        if aim.locked:
            self._last_locked_at = now
        self._crosshair_surface = self._evaluate_crosshair_surface(native_snap, aim)

        if self._status_kind == 'out_of_range' and aim.is_miss:
            self.silence()
            if not entering and (now - self._last_blocked_spoken_at) >= DSS_SESSION_BLOCKED_REMIND_S:
                self._last_blocked_spoken_at = now
                warn = _format_status_warning('out_of_range', self._max_launch_speed_m_s)
                if warn:
                    said.append(('dss:status', warn))
            return said

        if self._audio is not None:
            set_surface = getattr(self._audio, 'set_surface', None)
            if callable(set_surface):
                set_surface('ring' if (aim.is_ring and prefer_planet) else 'planet')
            if aim.locked or aim.gain <= 0.0:
                self._audio.silence()
            else:
                self._audio.set_aim(aim.pan, aim.gain, aim.pitch_bend)
            if prev_aim is not None and prev_aim.is_miss and not aim.is_miss and not aim.locked:
                play_entry = getattr(self._audio, 'play_entry_pip', None)
                if callable(play_entry):
                    play_entry()

        ring_tol = lock_exit if self._ring_blocked_since is not None else lock_enter
        ring_occluding_target = bool(
            prefer_planet
            and hud_angle_kind == 'ring'
            and not aim.locked
            and not aim.is_miss
            and aim.off_axis_deg <= ring_tol
            and (now - self._last_locked_at) >= DSS_RING_POST_LOCK_GRACE_S
        )
        if not ring_occluding_target:
            self._ring_blocked_since = None
        else:
            if self._ring_blocked_since is None:
                self._ring_blocked_since = now
            if (now - self._ring_blocked_since) >= DSS_RING_OCCLUDED_DWELL_S:
                if self._dynamic_coverage_active and self._dynamic_target_world is not None:
                    old_lbl = self.current_target.label
                    self._push_skipped_world(self._dynamic_target_world)
                    self._dynamic_target = None
                    self._dynamic_target_world = None
                    self._ring_blocked_since = None
                    self._locked = False
                    self._last_spoken_dir_sig = None
                    self._last_spoken_was_miss = None
                    self._last_spoken_was_ring = None
                    self._last_spoken_off_axis_deg = None
                    self._last_aim_spoken_at = now
                    self._last_miss_spoken_at = now
                    next_adv = self._compute_live_coverage_advice(native_snap, now, prefer_planet=prefer_planet)
                    if next_adv is not None and next_adv.recommended_target is not None:
                        self._dynamic_target = next_adv.recommended_target
                        self._dynamic_target_world = next_adv.recommended_world_pt
                        said.append(('dss:skip', t(
                            '목표 {old} 고리 가림으로 건너뜀, 다음 목표 {nxt}',
                            'Target {old} blocked by ring, skipping to {nxt}',
                            old=old_lbl,
                            nxt=self.current_target.label,
                        )))
                        return said
                    if next_adv is not None and next_adv.all_remaining_ring_blocked:
                        self.silence()
                        self._last_reposition_dir = next_adv.reposition_direction_en or 'plane'
                        self._last_reposition_pair = (next_adv.reposition_direction_ko, next_adv.reposition_direction_en)
                        self._last_reposition_spoken_at = now
                        said.append(('dss:reposition', _format_reposition_message(
                            next_adv.reposition_direction_ko,
                            next_adv.reposition_direction_en,
                        )))
                        return said
                    return said
                self._ring_skipped_indices.add(self._pattern_idx)
                nxt_idx = self._next_unskipped_index() if len(self._pattern) > 1 else None
                if nxt_idx is not None:
                    old_lbl = self.current_target.label
                    self._pattern_idx = nxt_idx
                    self._locked = False
                    self._ring_blocked_since = None
                    self._last_spoken_dir_sig = None
                    self._last_spoken_was_miss = None
                    self._last_spoken_was_ring = None
                    self._last_spoken_off_axis_deg = None
                    self._last_aim_spoken_at = now
                    self._last_miss_spoken_at = now
                    lock_enter, lock_exit = lock_thresholds_for_efficiency(
                        self._efficiency_target,
                        ticks=ticks,
                        target_incidence_deg=self.current_target.incidence_deg,
                    )
                    self._last_lock_enter_deg = lock_enter
                    new_aim = compute_dss_aim_error(
                        hud_snap, self.current_target, is_ring=is_ring,
                        prefer_planet=prefer_planet, was_locked=False,
                        lock_enter_deg=lock_enter, lock_exit_deg=lock_exit,
                    )
                    self._last_aim = new_aim
                    self._locked = bool(new_aim is not None and new_aim.locked)
                    if self._audio is not None:
                        if new_aim is None or new_aim.locked or new_aim.gain <= 0.0:
                            self._audio.silence()
                        else:
                            self._audio.set_aim(new_aim.pan, new_aim.gain, new_aim.pitch_bend)
                    said.append(('dss:skip', t(
                        '목표 {old} 고리 가림으로 건너뜀, 다음 목표 {nxt}',
                        'Target {old} blocked by ring, skipping to {nxt}',
                        old=old_lbl,
                        nxt=self.current_target.label,
                    )))
                    return said
                self.silence()
                if (now - self._all_ring_blocked_spoken_at) >= DSS_SESSION_BLOCKED_REMIND_S:
                    self._all_ring_blocked_spoken_at = now
                    self._last_miss_spoken_at = now
                    said.append(('dss:skip', pick(
                        '목표 지점이 고리에 가려져 있습니다. 스캐너를 닫고 함선으로 궤도 각도를 조금 옮겨 보세요',
                        'Target area is blocked by the ring. Exit the scanner and shift your ship orbital angle',
                    )))
                return said
            return said

        cur_sig = direction_cone_signs(aim.err_right_px, aim.err_up_px)
        last_any_spoken = max(self._last_aim_spoken_at, self._last_miss_spoken_at)
        prev_sig = self._last_spoken_dir_sig
        dir_flipped = (
            (self._last_spoken_was_miss is not None and self._last_spoken_was_miss != aim.is_miss)
            or (
                prev_sig is not None
                and (
                    (prev_sig[0] != 0 and cur_sig[0] != 0 and prev_sig[0] != cur_sig[0])
                    or (prev_sig[1] != 0 and cur_sig[1] != 0 and prev_sig[1] != cur_sig[1])
                )
            )
        )
        miss_state_changed = (
            self._last_spoken_was_miss != aim.is_miss
            or self._last_spoken_was_ring != aim.is_ring
        )
        miss_delta = (
            abs(aim.off_axis_deg - self._last_spoken_off_axis_deg)
            if self._last_spoken_off_axis_deg is not None
            else math.inf
        )

        if aim.locked and not prev_locked:
            if self._audio is not None:
                self._audio.play_lock_chime()
            self._last_aim_spoken_at = now
            self._last_spoken_dir_sig = cur_sig
            self._last_spoken_was_miss = aim.is_miss
            self._last_spoken_was_ring = aim.is_ring
            self._last_spoken_off_axis_deg = aim.off_axis_deg
            said.append(('dss:locked', aim.direction_text))
        elif (aim.is_miss or (aim.is_ring and not aim.locked)) and (
            prev_locked
            or miss_state_changed
            or (dir_flipped and (now - last_any_spoken) >= DSS_SESSION_FLIP_COOLDOWN_S)
            or (
                (now - self._last_miss_spoken_at) >= DSS_SESSION_MISS_COOLDOWN_S
                and miss_delta >= DSS_SESSION_REANNOUNCE_MIN_DELTA_DEG
            )
            or (now - self._last_miss_spoken_at) >= DSS_SESSION_STATIONARY_REMIND_S
        ):
            self._last_miss_spoken_at = now
            self._last_spoken_dir_sig = cur_sig
            self._last_spoken_was_miss = aim.is_miss
            self._last_spoken_was_ring = aim.is_ring
            self._last_spoken_off_axis_deg = aim.off_axis_deg
            said.append(('dss:aim', aim.direction_text))
        elif not aim.locked and not aim.is_miss and not aim.is_ring and not entering:
            delta = abs(aim.off_axis_deg - prev_aim.off_axis_deg) if prev_aim is not None else math.inf
            if (
                prev_locked
                or (dir_flipped and (now - last_any_spoken) >= DSS_SESSION_FLIP_COOLDOWN_S)
                or (
                    (now - self._last_aim_spoken_at) >= DSS_SESSION_REANNOUNCE_COOLDOWN_S
                    and delta >= DSS_SESSION_REANNOUNCE_MIN_DELTA_DEG
                )
            ):
                self._last_aim_spoken_at = now
                self._last_spoken_dir_sig = cur_sig
                self._last_spoken_was_miss = aim.is_miss
                self._last_spoken_was_ring = aim.is_ring
                self._last_spoken_off_axis_deg = aim.off_axis_deg
                said.append(('dss:aim', aim.direction_text))

        return said

    def _sync_native_coverage(self, native_snap: Any) -> None:
        if native_snap is None:
            return
        pframe = getattr(native_snap, 'planet_frame', None)
        if pframe is not None:
            for ring in getattr(pframe, 'rings', ()) or ():
                if getattr(ring, 'is_mapped', False):
                    self._native_mapped_ring_ids.add(int(ring.ring_id))
        nat_cov = getattr(native_snap, 'native_coverage', None)
        if isinstance(nat_cov, (int, float)) and not isinstance(nat_cov, bool) and math.isfinite(nat_cov):
            clamped = max(0.0, min(1.0, float(nat_cov)))
            self._native_coverage_pct = round(clamped * 100.0, 2)
            nat_pct = min(99, int(math.floor(clamped * 100.0 + 1e-6)))
            if nat_pct > self._coverage_pct:
                self._coverage_pct = nat_pct

    def _push_skipped_world(self, pt: tuple[float, float, float]) -> None:
        if len(self._ring_skipped_world) >= _MAX_DYNAMIC_SKIPPED:
            self._ring_skipped_world.pop(0)
        self._ring_skipped_world.append(pt)

    def _record_in_flight_shot(self, native_snap: Any, now: float) -> None:
        pframe = getattr(native_snap, 'planet_frame', None) if native_snap is not None else None
        cam_axes = getattr(native_snap, 'camera_axes', None) if native_snap is not None else None
        inc = getattr(self._last_aim, 'cur_incidence_deg', None) if self._last_aim is not None else None
        if pframe is None or cam_axes is None or inc is None:
            return
        pred = predict_aim_world_point(cam_axes, pframe.planet_dir_world, inc)
        if pred is not None:
            self._in_flight_world_pts.append((pred, now))

    def _update_hud_focal_px(self, native_snap: Any, hud_snap: Any) -> None:
        if native_snap is None or hud_snap is None:
            return
        dot_dist = getattr(hud_snap, 'target_dot_dist_px', None)
        if (
            isinstance(dot_dist, bool)
            or not isinstance(dot_dist, (int, float))
            or not math.isfinite(dot_dist)
        ):
            self._prev_focal_dot_dist_px = None
            return
        cur_d = float(dot_dist)
        prev_d = self._prev_focal_dot_dist_px
        self._prev_focal_dot_dist_px = cur_d
        is_stationary = (
            prev_d is not None
            and abs(cur_d - prev_d) <= DSS_FOCAL_STATIONARY_MAX_DELTA_PX
        )
        pframe = getattr(native_snap, 'planet_frame', None)
        cam_axes = getattr(native_snap, 'camera_axes', None)
        f_px = estimate_hud_focal_px(
            cam_axes,
            getattr(pframe, 'planet_dir_world', None) if pframe is not None else None,
            cur_d,
        )
        if f_px is None:
            return
        if self._hud_focal_px is None:
            self._hud_focal_px = f_px
            if is_stationary:
                self._hud_focal_samples.append(f_px)
        elif is_stationary:
            if len(self._hud_focal_samples) >= _MAX_FOCAL_SAMPLES:
                self._hud_focal_samples.pop(0)
            self._hud_focal_samples.append(f_px)
            sorted_samples = sorted(self._hud_focal_samples)
            mid = len(sorted_samples) // 2
            if len(sorted_samples) % 2 == 1:
                med = sorted_samples[mid]
            else:
                med = 0.5 * (sorted_samples[mid - 1] + sorted_samples[mid])
            self._hud_focal_px = round(med, 2)

    def _compute_live_coverage_advice(
        self,
        native_snap: Any,
        now: float,
        *,
        prefer_planet: bool,
        ticks: tuple[tuple[float, float], ...] = (),
    ) -> Any:
        if not prefer_planet or native_snap is None:
            return None
        pframe = getattr(native_snap, 'planet_frame', None)
        cam_axes = getattr(native_snap, 'camera_axes', None)
        if pframe is None or cam_axes is None:
            return None
        effective_ticks = (
            ticks
            or (getattr(self._last_hud, 'tick_distances_px', ()) or ())
            or self._last_valid_ticks
        )
        self._in_flight_world_pts = [
            (pt, ts) for pt, ts in self._in_flight_world_pts
            if (now - ts) < DSS_IN_FLIGHT_TTL_S
        ]
        impacts = getattr(native_snap, 'probe_impacts', ()) or ()
        cur_imp_cnt = len(impacts)
        if (
            self._prev_native_impact_count is not None
            and cur_imp_cnt > self._prev_native_impact_count
            and self._in_flight_world_pts
        ):
            drop = min(cur_imp_cnt - self._prev_native_impact_count, len(self._in_flight_world_pts))
            self._in_flight_world_pts = self._in_flight_world_pts[drop:]
        self._prev_native_impact_count = cur_imp_cnt
        return evaluate_dss_coverage(
            pframe,
            cam_axes,
            getattr(native_snap, 'ship_axes', None),
            impacts,
            self._efficiency_target,
            in_flight_world_pts=tuple(self._in_flight_world_pts),
            current_target_world=self._dynamic_target_world,
            ring_skipped_world=tuple(self._ring_skipped_world),
            ticks=effective_ticks,
            hud_focal_px=self._hud_focal_px,
        )

    def _evaluate_crosshair_surface(self, native_snap: Any, aim: DssSessionAim) -> str:
        if native_snap is None or aim.is_ring or aim.is_miss:
            return 'unknown'
        return evaluate_crosshair_surface_state(
            getattr(native_snap, 'camera_axes', None),
            getattr(native_snap, 'planet_frame', None),
            aim.cur_incidence_deg,
            getattr(native_snap, 'probe_impacts', ()) or (),
            efficiency_target=self._efficiency_target,
            in_flight_world_pts=tuple(self._in_flight_world_pts),
        )

    def _complete_scan(self, body_name: str | None) -> list[tuple[str, str]]:
        if self._scan_complete:
            return []
        self._scan_complete = True
        self._coverage_pct = 100
        self._locked = False
        pkey = self._body_progress_key(body_name=body_name)
        if pkey:
            self._body_progress.pop(pkey, None)
        self._note_completed_body(body_name=body_name)
        self.silence()
        if self._audio is not None:
            self._audio.play_milestone_pip(1.0)
        return [('dss:complete', _format_completion_message(body_name or self._body_name, self._num_impacts, self._efficiency_target))]

    def on_saa_scan_complete(self, body_name: str | None, probes_used: int | None, eff_target: int | None) -> None:
        name = body_name.strip() if isinstance(body_name, str) and body_name.strip() else None
        if is_ring_body_name(name):
            self.note_mapped_ring(name)
            self._locked = False
            return
        pkey = self._body_progress_key(body_name=name)
        if pkey:
            self._body_progress.pop(pkey, None)
        if name is not None and self._body_name is not None and name.casefold() != self._body_name.casefold():
            return
        if type(probes_used) is int:
            self._num_impacts = probes_used
        if type(eff_target) is int and eff_target > 0:
            self._efficiency_target = eff_target
        if name and not self._body_name:
            self._body_name = name
        self._scan_complete = True
        self._coverage_pct = 100
        self._locked = False
        self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
        self._note_completed_body(body_name=name)
        self.silence()

    def cycle_next_target(self) -> str:
        if self._dynamic_coverage_active:
            if self._dynamic_target_world is not None:
                self._push_skipped_world(self._dynamic_target_world)
            self._dynamic_target = None
            self._dynamic_target_world = None
            self._ring_blocked_since = None
            self._locked = False
            self._last_locked_at = -math.inf
            adv = self._compute_live_coverage_advice(self._last_native, self._clock(), prefer_planet=self._prefer_planet_mode())
            if adv is not None and adv.recommended_target is not None:
                self._dynamic_target = adv.recommended_target
                self._dynamic_target_world = adv.recommended_world_pt
                return t('다음 목표 {lbl}', 'Next target {lbl}', lbl=self.current_target.label)
            if adv is not None and adv.all_remaining_ring_blocked:
                return _format_reposition_message(adv.reposition_direction_ko, adv.reposition_direction_en)
        if not self._pattern:
            self._pattern = build_probe_pattern(self._efficiency_target)
        self._pattern_idx = (self._pattern_idx + 1) % len(self._pattern)
        self._ring_blocked_since = None
        self._ring_skipped_indices.discard(self._pattern_idx)
        self._locked = False
        self._last_locked_at = -math.inf
        return t(
            '다음 목표 {idx}/{total}, {lbl}',
            'Next target {idx} of {total}, {lbl}',
            idx=self._pattern_idx + 1,
            total=len(self._pattern),
            lbl=self.current_target.label,
        )

    def format_summary(self) -> str:
        return _format_summary_text(
            body_name=self._body_name,
            scan_complete=self._scan_complete,
            coverage_pct=self._coverage_pct,
            mapped_rings_count=self._mapped_ring_total(),
            remaining_probes=self._remaining_probes,
            total_probes=self._total_probes,
            num_impacts=self._num_impacts,
            efficiency_target=self._efficiency_target,
            planet_side=self._planet_side,
            status_kind=self._status_kind,
            max_launch_speed_m_s=self._max_launch_speed_m_s,
            active_filter=self._active_filter,
        )

    def format_aim_readout(self) -> str:
        if self._scan_complete:
            return pick('이미 스캔이 완료되었습니다', 'Surface scan already complete')
        if self._all_remaining_ring_blocked:
            return _format_reposition_message(*self._last_reposition_pair)
        warn = (
            _format_status_warning(self._status_kind, self._max_launch_speed_m_s)
            if self._status_kind in _BLOCKING_STATUS_KINDS
            else ''
        )
        if self._last_aim is not None:
            if self._last_aim.is_ring and self._last_aim.locked:
                body = self._last_aim.direction_text
            else:
                body = t('목표 {lbl}, {dir}', 'Target {lbl}, {dir}', lbl=self.current_target.label, dir=self._last_aim.direction_text)
                if not self._last_aim.is_ring and not self._last_aim.is_miss:
                    cov_sfx = _format_surface_coverage_suffix(self._crosshair_surface)
                    if cov_sfx:
                        body = f'{body}, {cov_sfx}'
            return f'{warn}, {body}' if warn else body
        if warn:
            return warn
        if self._last_hud_active and not self._last_aim_corrupt and (self._last_angle_kind == 'miss' or self._last_dot_visible is False):
            return t(
                '목표 {lbl}, 행성 조준 이탈, 행성 쪽으로 이동하세요',
                'Target {lbl}, off planet, aim toward planet',
                lbl=self.current_target.label,
            )
        return pick('조준 위치를 읽을 수 없습니다', 'Aim position unavailable')

    def state(self) -> dict[str, Any]:
        return {
            'active': self._active,
            'body_id': self._body_id,
            'body_name': self._body_name,
            'coverage_pct': self._coverage_pct,
            'native_coverage_pct': self._native_coverage_pct,
            'remaining_probes': self._remaining_probes,
            'total_probes': self._total_probes,
            'efficiency_target': self._efficiency_target,
            'num_impacts': self._num_impacts,
            'impacts_over_efficiency': self._impacts_over_efficiency,
            'planet_side': self._planet_side,
            'status_kind': self._status_kind,
            'is_ring': self._is_ring,
            'active_filter': self._active_filter,
            'scan_complete': self._scan_complete,
            'pattern_idx': self._pattern_idx,
            'locked': self._locked,
            'mapped_rings_count': self._mapped_ring_total(),
            'prefer_planet': self._prefer_planet_mode(),
            'lock_enter_deg': self._last_lock_enter_deg,
            'apparent_radius_px': self._last_apparent_radius_px,
            'ring_skipped_count': len(self._ring_skipped_indices) + len(self._ring_skipped_world),
            'dynamic_coverage_active': self._dynamic_coverage_active,
            'all_remaining_ring_blocked': self._all_remaining_ring_blocked,
            'reposition_direction': self._last_reposition_dir,
            'crosshair_surface': self._crosshair_surface,
        }


__all__ = [
    'DSS_SESSION_LOCK_ENTER_DEG',
    'DSS_SESSION_LOCK_EXIT_DEG',
    'DssSessionAim',
    'DssSessionGuide',
    'ProbePatternTarget',
    'apparent_capture_radius_px',
    'build_probe_pattern',
    'compute_dss_aim_error',
    'has_non_finite_dot_fields',
    'is_ring_body_name',
    'lock_thresholds_for_efficiency',
    'probe_footprint_half_angle_deg',
    'ring_parent_body_name',
]
