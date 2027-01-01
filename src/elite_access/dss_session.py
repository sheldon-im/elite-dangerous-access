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
    DSS_SESSION_LOCK_ENTER_DEG,
    DSS_SESSION_LOCK_EXIT_DEG,
    DssSessionAim,
    ProbePatternTarget,
    _format_side_label,
    _format_status_warning,
    build_probe_pattern,
    compute_dss_aim_error,
    has_non_finite_dot_fields,
    is_ring_body_name,
    ring_parent_body_name,
)
from .dss_guide import DSS_COVERAGE_MILESTONES, DssAudioBackend
from .i18n import pick, plural_en, t

DSS_SESSION_REANNOUNCE_COOLDOWN_S = 1.8
DSS_SESSION_REANNOUNCE_MIN_DELTA_DEG = 8.0
DSS_SESSION_MISS_COOLDOWN_S = 2.0
_MAX_MAPPED_RING_BODIES = 64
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
        self.reset()

    def reset(self) -> None:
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
        if self._owns_audio and self._audio is not None:
            self._audio.close()
        elif self._audio is not None:
            self._audio.silence()

    @property
    def current_target(self) -> ProbePatternTarget:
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

    def _prefer_planet_mode(self, eff_target: int | None = None, body_name: str | None = None) -> bool:
        eff = eff_target if (type(eff_target) is int and eff_target > 0) else self._efficiency_target
        if not (type(eff) is int and eff > 0):
            return False
        return bool(
            self._mapped_rings_for_body(body_name)
            or self._pattern_idx > 0
            or (type(self._num_impacts) is int and self._num_impacts > 0)
            or self._coverage_pct > 0
        )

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
            self._reset_for_body(body_id=body_id, body_name=body_name, eff_target=eff_target)
            if hud_snap is not None:
                self._last_hud_active = True
                self._last_angle_kind = hud_angle_kind
                self._last_dot_visible = hud_dot_vis
                self._last_aim_corrupt = hud_corrupt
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
            mapped_rings = self._mapped_rings_for_body(body_name)
            if mapped_rings:
                parts.append(t('고리 {n}개 완료', '{rings} mapped', n=len(mapped_rings), rings=plural_en(len(mapped_rings), 'ring')))
            elif is_ring:
                parts.append(pick('고리 조준 중', 'aiming at ring') if has_eff else pick('고리 대상', 'ring target'))
            if type(rem_probes) is int:
                parts.append(t('프로브 {n}개 남음', '{probes} remaining', n=rem_probes, probes=plural_en(rem_probes, 'probe')))
            said.append(('dss:enter', ', '.join(parts)))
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

            # Probe launch detection -> advance target only for valid planet-surface shots.
            launched = (
                (self._remaining_probes is not None and rem_probes is not None and rem_probes < self._remaining_probes)
                or (ap_cnt is not None and ap_cnt > self._active_probes_count)
            )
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
                elif len(self._pattern) > 1:
                    self._pattern_idx = (self._pattern_idx + 1) % len(self._pattern)
                    self._locked = False
                    nxt = self.current_target
                    msg = t('프로브 발사, 다음 목표 {lbl}', 'Probe launched, next target {lbl}', lbl=nxt.label)
                    if nxt.side != self._planet_side and self._planet_side in ('front', 'back'):
                        msg += ', ' + pick('V 키로 반대면 전환', 'press V to flip view')
                    said.append(('dss:launch', msg))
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
        if hud_snap is not None and not self._scan_complete:
            cov = getattr(hud_snap, 'coverage_pct', None)
            if type(cov) is int and 0 <= cov <= 100:
                self._coverage_pct = max(self._coverage_pct, cov)
                if self._coverage_pct >= 100:
                    self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
                    said.extend(self._complete_scan(self._body_name))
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

        prefer_planet = self._prefer_planet_mode()
        aim = compute_dss_aim_error(
            hud_snap,
            self.current_target,
            is_ring=is_ring,
            prefer_planet=prefer_planet,
            was_locked=self._locked,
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

        if self._audio is not None:
            if aim.locked or aim.gain <= 0.0:
                self._audio.silence()
            else:
                self._audio.set_aim(aim.pan, aim.gain, aim.pitch_bend)

        if aim.locked and not prev_locked:
            if self._audio is not None:
                self._audio.play_lock_chime()
            self._last_aim_spoken_at = now
            said.append(('dss:locked', aim.direction_text))
        elif (aim.is_miss or (aim.is_ring and not aim.locked)) and (
            prev_locked or (now - self._last_miss_spoken_at) >= DSS_SESSION_MISS_COOLDOWN_S
        ):
            self._last_miss_spoken_at = now
            said.append(('dss:aim', aim.direction_text))
        elif not aim.locked and not aim.is_miss and not aim.is_ring and not entering:
            delta = abs(aim.off_axis_deg - prev_aim.off_axis_deg) if prev_aim is not None else math.inf
            if (
                prev_locked
                or (
                    (now - self._last_aim_spoken_at) >= DSS_SESSION_REANNOUNCE_COOLDOWN_S
                    and delta >= DSS_SESSION_REANNOUNCE_MIN_DELTA_DEG
                )
            ):
                self._last_aim_spoken_at = now
                said.append(('dss:aim', aim.direction_text))

        return said

    def _complete_scan(self, body_name: str | None) -> list[tuple[str, str]]:
        if self._scan_complete:
            return []
        self._scan_complete = True
        self._coverage_pct = 100
        self._locked = False
        self.silence()
        if self._audio is not None:
            self._audio.play_milestone_pip(1.0)
        label = body_name or self._body_name
        parts = [
            t('지표면 스캔 완료, {name}', 'Surface scan complete, {name}', name=label)
            if label
            else pick('지표면 스캔 완료', 'Surface scan complete')
        ]
        if self._num_impacts is not None and self._num_impacts > 0:
            eff = self._efficiency_target
            if eff is not None and eff > 0:
                if self._num_impacts <= eff:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개 달성',
                        '{probes}, efficiency target {target} met',
                        n=self._num_impacts,
                        probes=plural_en(self._num_impacts, 'probe'),
                        target=eff,
                    ))
                else:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개',
                        '{probes}, efficiency target {target}',
                        n=self._num_impacts,
                        probes=plural_en(self._num_impacts, 'probe'),
                        target=eff,
                    ))
        return [('dss:complete', ', '.join(parts))]

    def on_saa_scan_complete(self, body_name: str | None, probes_used: int | None, eff_target: int | None) -> None:
        name = body_name.strip() if isinstance(body_name, str) and body_name.strip() else None
        if is_ring_body_name(name):
            self.note_mapped_ring(name)
            self._locked = False
            return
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
        self.silence()

    def cycle_next_target(self) -> str:
        if not self._pattern:
            self._pattern = build_probe_pattern(self._efficiency_target)
        self._pattern_idx = (self._pattern_idx + 1) % len(self._pattern)
        self._locked = False
        nxt = self.current_target
        msg = t(
            '다음 목표 {idx}/{total}, {lbl}',
            'Next target {idx} of {total}, {lbl}',
            idx=self._pattern_idx + 1,
            total=len(self._pattern),
            lbl=nxt.label,
        )
        if nxt.side != self._planet_side and self._planet_side in ('front', 'back'):
            msg += ', ' + pick('V 키로 반대면 전환', 'press V to flip view')
        return msg

    def format_summary(self) -> str:
        parts: list[str] = []
        if self._body_name:
            parts.append(self._body_name)
        else:
            parts.append(pick('지표면 스캐너', 'Surface scanner'))
        if self._scan_complete:
            parts.append(pick('스캔 완료 100퍼센트', 'scan complete 100 percent'))
        else:
            parts.append(t('진행률 {pct}퍼센트', 'coverage {pct} percent', pct=self._coverage_pct))
        mapped = self._mapped_rings_for_body()
        if mapped:
            parts.append(t('고리 {n}개 완료', '{rings} mapped', n=len(mapped), rings=plural_en(len(mapped), 'ring')))
        if type(self._remaining_probes) is int:
            if type(self._total_probes) is int:
                parts.append(t('프로브 {rem}/{tot}', 'probes {rem} of {tot}', rem=self._remaining_probes, tot=self._total_probes))
            else:
                parts.append(t('프로브 {rem}개 남음', '{probes} remaining', rem=self._remaining_probes, probes=plural_en(self._remaining_probes, 'probe')))
        if type(self._num_impacts) is int and type(self._efficiency_target) is int and self._efficiency_target > 0:
            parts.append(t('충돌 {n}, 효율 목표 {t}', '{n} impacted, target {t}', n=self._num_impacts, t=self._efficiency_target))
        if self._planet_side in ('front', 'back'):
            parts.append(_format_side_label(self._planet_side))
        if self._status_kind:
            warn = _format_status_warning(self._status_kind, self._max_launch_speed_m_s)
            if warn:
                parts.append(warn)
        if self._active_filter:
            parts.append(t('필터 {name}', 'filter {name}', name=self._active_filter))
        return ', '.join(parts)

    def format_aim_readout(self) -> str:
        if self._scan_complete:
            return pick('이미 스캔이 완료되었습니다', 'Surface scan already complete')
        if self._last_aim is not None:
            if self._last_aim.is_ring and self._last_aim.locked:
                return self._last_aim.direction_text
            return t('목표 {lbl}, {dir}', 'Target {lbl}, {dir}', lbl=self.current_target.label, dir=self._last_aim.direction_text)
        if self._status_kind in _BLOCKING_STATUS_KINDS:
            warn = _format_status_warning(self._status_kind, self._max_launch_speed_m_s)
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
            'mapped_rings_count': len(self._mapped_rings_for_body()),
            'prefer_planet': self._prefer_planet_mode(),
        }


__all__ = [
    'DSS_SESSION_LOCK_ENTER_DEG',
    'DSS_SESSION_LOCK_EXIT_DEG',
    'DssSessionAim',
    'DssSessionGuide',
    'ProbePatternTarget',
    'build_probe_pattern',
    'compute_dss_aim_error',
    'has_non_finite_dot_fields',
    'is_ring_body_name',
    'ring_parent_body_name',
]
