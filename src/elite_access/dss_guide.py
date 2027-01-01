"""Pure DSS (Detailed Surface Scanner) spherical guidance, entry guards, and audio core.

Completely decoupled from live process memory so spherical math, ``GuiFocus == 10``
entry guards, coverage milestone transitions, and Synthizer audio cues can be verified
deterministically offline in both Korean and English.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import threading
import time
from typing import Any, Callable, Mapping

from ._spatial_synth import (
    _elevation_pitch_bend,
    _encode_wav_mono,
    synth_ascending_two_tone,
    synth_dss_entry_pip,
    synth_dss_ring_tone,
)
from .fss_tone import TunerTone
from .i18n import pick, plural_en, t
from .spatial_beacon import acquire_synthizer_context, release_synthizer_context

DSS_GUI_FOCUS = 10
HUD_ANALYSIS_MODE_BIT = 27
SUPERCRUISE_BIT = 4

DSS_COVERAGE_MILESTONES: tuple[int, ...] = (25, 50, 75, 90)
DSS_LOCK_ENTER_DEG = 4.0
DSS_LOCK_EXIT_DEG = 6.5
DSS_TENTHS_DEG = 3.0
DSS_REANNOUNCE_COOLDOWN_S = 1.6
DSS_REANNOUNCE_MIN_DELTA_DEG = 8.0

DSS_AIM_HZ = 220.0
DSS_AIM_MAX_GAIN = 0.42
DSS_LOCK_CHIME_GAIN = 0.50
DSS_ENTRY_PIP_GAIN = 0.36

Vec3 = tuple[float, float, float]


def _valid_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _nonneg_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _wrap_lon_deg(lon_deg: float) -> float:
    wrapped = ((lon_deg + 180.0) % 360.0) - 180.0
    if wrapped == -180.0 and lon_deg > 0.0:
        return 180.0
    return wrapped


def _synth_dss_aim_tone(*, base_hz: float = DSS_AIM_HZ, sample_rate: int = 44100) -> bytes:
    """Synthesize a smooth 1.0s loopable harmonic tone distinct from compass/horizon cues."""
    n = sample_rate
    two_pi = math.tau
    samples = [
        0.74 * math.sin(two_pi * base_hz * (i / sample_rate))
        + 0.20 * math.sin(two_pi * (base_hz * 2.0) * (i / sample_rate))
        + 0.06 * math.sin(two_pi * (base_hz * 3.0) * (i / sample_rate))
        for i in range(n)
    ]
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.68)


@dataclass(frozen=True)
class DssEntryStatus:
    """Evaluated DSS mode readiness from GuiFocus, Analysis Mode, Supercruise, and body."""

    ready: bool
    dss_screen_open: bool
    analysis_mode: bool
    supercruise: bool
    body_name: str | None
    missing_reasons: tuple[str, ...]
    hint_text: str | None = None


def evaluate_dss_entry_guard(
    *,
    gui_focus: int | None = None,
    hud_analysis_mode: bool | None = None,
    supercruise: bool | None = None,
    body_name: str | None = None,
    flags: int | None = None,
) -> DssEntryStatus:
    """Evaluate DSS entry prerequisites (GuiFocus == 10, bit 27, bit 4, location.body)."""
    if type(flags) is int:
        if hud_analysis_mode is None:
            hud_analysis_mode = bool(flags & (1 << HUD_ANALYSIS_MODE_BIT))
        if supercruise is None:
            supercruise = bool(flags & (1 << SUPERCRUISE_BIT))

    dss_screen_open = (gui_focus == DSS_GUI_FOCUS)
    analysis_ok = (hud_analysis_mode is True)
    supercruise_ok = (supercruise is True)
    clean_body = _clean_text(body_name)
    body_ok = (clean_body is not None)

    missing: list[str] = []
    if not supercruise_ok:
        missing.append('not_in_supercruise')
    if not analysis_ok:
        missing.append('not_in_analysis_mode')
    if not body_ok:
        missing.append('no_target_body')
    if not dss_screen_open:
        missing.append('dss_screen_closed')

    hint: str | None = None
    if not supercruise_ok:
        hint = pick(
            '슈퍼크루즈 상태에서 지표면 스캐너를 사용할 수 있습니다',
            'Surface scanner requires supercruise',
        )
    elif not analysis_ok:
        hint = pick(
            '분석 모드로 전환해야 지표면 스캐너를 사용할 수 있습니다',
            'Switch to Analysis Mode to use the surface scanner',
        )
    elif not body_ok:
        hint = pick(
            '탐사할 행성 근처로 접근해야 합니다',
            'Approach a target planet to begin surface mapping',
        )
    elif not dss_screen_open:
        hint = pick(
            '지표면 스캐너를 열 준비가 되었습니다',
            'Ready to open Detailed Surface Scanner',
        )

    ready = bool(dss_screen_open and analysis_ok and supercruise_ok and body_ok)
    return DssEntryStatus(
        ready=ready,
        dss_screen_open=dss_screen_open,
        analysis_mode=analysis_ok,
        supercruise=supercruise_ok,
        body_name=clean_body,
        missing_reasons=tuple(missing),
        hint_text=hint,
    )


def format_dss_entry_status(status: DssEntryStatus) -> str:
    """Format bilingual speech describing DSS readiness or entry confirmation."""
    if status.ready and status.body_name:
        return t('지표면 스캐너 활성, {body}', 'Surface scanner active, {body}', body=status.body_name)
    if status.hint_text:
        return status.hint_text
    return pick('지표면 스캐너를 사용할 수 없습니다', 'Surface scanner unavailable')


@dataclass(frozen=True)
class DssTarget:
    """Target planetary surface sector defined in planetocentric latitude/longitude."""

    lat_deg: float
    lon_deg: float
    label: str = ''


DSS_STANDARD_TARGETS: dict[str, DssTarget] = {
    'equator_front': DssTarget(0.0, 0.0, 'equator_front'),
    'equator_east': DssTarget(0.0, 90.0, 'equator_east'),
    'equator_west': DssTarget(0.0, -90.0, 'equator_west'),
    'equator_back': DssTarget(0.0, 180.0, 'equator_back'),
    'north_pole': DssTarget(90.0, 0.0, 'north_pole'),
    'south_pole': DssTarget(-90.0, 0.0, 'south_pole'),
}


def latlon_to_unit_vec(lat_deg: float, lon_deg: float) -> Vec3:
    """Convert planetocentric latitude [-90, 90] and longitude [-180, 180] to unit 3D vector."""
    lat_val = _valid_number(lat_deg)
    lon_val = _valid_number(lon_deg)
    if lat_val is None or lon_val is None:
        raise ValueError('lat_deg and lon_deg must be finite numbers')
    clamped_lat = max(-90.0, min(90.0, lat_val))
    wrapped_lon = _wrap_lon_deg(lon_val)
    lat_r = math.radians(clamped_lat)
    lon_r = math.radians(wrapped_lon)
    cos_lat = math.cos(lat_r)
    vx = cos_lat * math.sin(lon_r)
    vy = cos_lat * math.cos(lon_r)
    vz = math.sin(lat_r)
    mag = math.sqrt(vx * vx + vy * vy + vz * vz) or 1.0
    return (vx / mag, vy / mag, vz / mag)


def great_circle_error_deg(
    aim_lat_deg: float,
    aim_lon_deg: float,
    target_lat_deg: float,
    target_lon_deg: float,
) -> float:
    """Return exact great-circle angular separation in degrees [0.0, 180.0]."""
    a = latlon_to_unit_vec(aim_lat_deg, aim_lon_deg)
    b = latlon_to_unit_vec(target_lat_deg, target_lon_deg)
    cx = a[1] * b[2] - a[2] * b[1]
    cy = a[2] * b[0] - a[0] * b[2]
    cz = a[0] * b[1] - a[1] * b[0]
    cross_norm = math.sqrt(cx * cx + cy * cy + cz * cz)
    dot_val = max(-1.0, min(1.0, a[0] * b[0] + a[1] * b[1] + a[2] * b[2]))
    return math.degrees(math.atan2(cross_norm, dot_val))


@dataclass(frozen=True)
class DssAimCue:
    """Computed spherical aim offsets, stereo/pitch audio parameters, and speech cue."""

    off_axis_deg: float
    azimuth_deg: float
    elevation_deg: float
    in_front: bool
    locked: bool
    pan: float
    pitch_bend: float
    gain: float
    direction_text: str


def describe_spherical_offset(
    azimuth_deg: float,
    elevation_deg: float,
    off_axis_deg: float,
    *,
    in_front: bool,
    locked: bool,
) -> str:
    """Format concise bilingual KO/EN directional guidance on the planetary sphere."""
    if locked:
        return pick('목표 구역 조준 정렬', 'Target sector centred')
    digits = 1 if off_axis_deg < DSS_TENTHS_DEG else None
    parts: list[str] = []
    if not in_front:
        parts.append(pick('행성 반대편', 'far side'))
    side = round(azimuth_deg, digits)
    height = round(elevation_deg, digits)
    if side:
        parts.append(t('오른쪽 {n}도', '{n} right', n=side) if side > 0 else t('왼쪽 {n}도', '{n} left', n=-side))
    if height:
        parts.append(t('위 {n}도', '{n} up', n=height) if height > 0 else t('아래 {n}도', '{n} down', n=-height))
    return ', '.join(parts) or pick('거의 중앙', 'almost centred')


def spherical_aim_cue(
    aim_lat_deg: float,
    aim_lon_deg: float,
    target_lat_deg: float,
    target_lon_deg: float,
    *,
    lock_enter_deg: float = DSS_LOCK_ENTER_DEG,
    lock_exit_deg: float = DSS_LOCK_EXIT_DEG,
    was_locked: bool = False,
) -> DssAimCue:
    """Compute local tangent-plane azimuth/elevation cues from aim toward target on a sphere."""
    aim_lat_val = _valid_number(aim_lat_deg)
    aim_lon_val = _valid_number(aim_lon_deg)
    if aim_lat_val is None or aim_lon_val is None:
        raise ValueError('aim_lat_deg and aim_lon_deg must be finite numbers')
    clamped_lat = max(-90.0, min(90.0, aim_lat_val))
    wrapped_lon = _wrap_lon_deg(aim_lon_val)
    lat_r = math.radians(clamped_lat)
    lon_r = math.radians(wrapped_lon)

    sin_lat, cos_lat = math.sin(lat_r), math.cos(lat_r)
    sin_lon, cos_lon = math.sin(lon_r), math.cos(lon_r)

    # Local right-handed tangent basis: East (+lon), North (+lat), Radial outward
    east = (cos_lon, -sin_lon, 0.0)
    north = (-sin_lat * sin_lon, -sin_lat * cos_lon, cos_lat)
    outward = (cos_lat * sin_lon, cos_lat * cos_lon, sin_lat)

    target_vec = latlon_to_unit_vec(target_lat_deg, target_lon_deg)
    right = target_vec[0] * east[0] + target_vec[1] * east[1] + target_vec[2] * east[2]
    up = target_vec[0] * north[0] + target_vec[1] * north[1] + target_vec[2] * north[2]
    forward = target_vec[0] * outward[0] + target_vec[1] * outward[1] + target_vec[2] * outward[2]

    horiz = math.hypot(right, forward)
    off_axis_deg = math.degrees(math.atan2(math.hypot(right, up), forward))
    elevation_deg = math.degrees(math.atan2(up, horiz))
    if horiz <= 1e-9:
        azimuth_deg = 0.0
        in_front = (forward >= -1e-9)
    else:
        azimuth_deg = math.degrees(math.atan2(right, forward))
        in_front = (forward >= 0.0)

    threshold = lock_exit_deg if was_locked else lock_enter_deg
    locked = off_axis_deg <= threshold

    clamped_az = max(-90.0, min(90.0, azimuth_deg))
    pan = max(-1.0, min(1.0, math.sin(math.radians(clamped_az))))
    pitch_bend = _elevation_pitch_bend(elevation_deg)
    if locked:
        gain = 0.0
    else:
        gain = round(DSS_AIM_MAX_GAIN * min(1.0, 0.35 + 0.65 * (off_axis_deg / 90.0)), 4)

    text = describe_spherical_offset(
        azimuth_deg,
        elevation_deg,
        off_axis_deg,
        in_front=in_front,
        locked=locked,
    )
    return DssAimCue(
        off_axis_deg=off_axis_deg,
        azimuth_deg=azimuth_deg,
        elevation_deg=elevation_deg,
        in_front=in_front,
        locked=locked,
        pan=pan,
        pitch_bend=pitch_bend,
        gain=gain,
        direction_text=text,
    )


class DssAudioBackend:
    """Thread-safe Synthizer audio backend reusing shared context and TunerTone pips."""

    def __init__(self, *, tone: Any = None) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._sy: Any = None
        self._ctx: Any = None
        self._aim_buf: Any = None
        self._ring_buf: Any = None
        self._chime_buf: Any = None
        self._entry_buf: Any = None
        self._src: Any = None
        self._gen: Any = None
        self._ring_src: Any = None
        self._ring_gen: Any = None
        self._surface_mode: str = 'planet'
        self._oneshots: list[tuple[float, Any, Any]] = []
        self._tone = tone if tone is not None else TunerTone()
        self._owns_tone = tone is None
        self.error: str | None = None

    def _open_locked(self) -> None:
        if self._sy is not None:
            return
        sy, ctx = acquire_synthizer_context()
        self._sy, self._ctx = sy, ctx
        try:
            self._aim_buf = sy.Buffer.from_encoded_data(_synth_dss_aim_tone())
            self._ring_buf = sy.Buffer.from_encoded_data(synth_dss_ring_tone())
            self._chime_buf = sy.Buffer.from_encoded_data(synth_ascending_two_tone())
            self._entry_buf = sy.Buffer.from_encoded_data(synth_dss_entry_pip())
            self._src = sy.ScalarPannedSource(ctx, panning_scalar=0.0)
            self._src.gain.value = 0.0
            self._gen = sy.BufferGenerator(ctx)
            self._gen.buffer.value = self._aim_buf
            self._gen.looping.value = True
            self._src.add_generator(self._gen)
            self._ring_src = sy.ScalarPannedSource(ctx, panning_scalar=0.0)
            self._ring_src.gain.value = 0.0
            self._ring_gen = sy.BufferGenerator(ctx)
            self._ring_gen.buffer.value = self._ring_buf
            self._ring_gen.looping.value = True
            self._ring_src.add_generator(self._ring_gen)
        except Exception:
            self._close_locked(mark_closed=False)
            raise

    def _reap_oneshots_locked(self, now: float) -> None:
        keep: list[tuple[float, Any, Any]] = []
        for expire_at, src, gen in self._oneshots:
            if now >= expire_at:
                try:
                    src.remove_generator(gen)
                except Exception:
                    pass
                for obj in (gen, src):
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
            else:
                keep.append((expire_at, src, gen))
        self._oneshots = keep

    def set_surface(self, mode: str) -> None:
        """Select tactile aim timbre: ``'planet'`` (smooth) or ``'ring'`` (pulsed)."""
        target = 'ring' if mode == 'ring' else 'planet'
        with self._lock:
            self._surface_mode = target

    def set_aim(self, pan: float, gain: float, pitch_bend: float) -> None:
        with self._lock:
            if self._closed or self.error is not None:
                return
            try:
                self._open_locked()
                self._reap_oneshots_locked(time.monotonic())
                clamped_pan = max(-1.0, min(1.0, float(pan)))
                clamped_gain = max(0.0, min(1.0, float(gain)))
                clamped_bend = max(0.65, min(1.5, float(pitch_bend)))
                if self._surface_mode == 'ring' and self._ring_src is not None and self._ring_gen is not None:
                    self._src.gain.value = 0.0
                    self._ring_src.panning_scalar.value = clamped_pan
                    self._ring_src.gain.value = clamped_gain * 0.85
                    self._ring_gen.pitch_bend.value = clamped_bend
                else:
                    if self._ring_src is not None:
                        self._ring_src.gain.value = 0.0
                    self._src.panning_scalar.value = clamped_pan
                    self._src.gain.value = clamped_gain
                    self._gen.pitch_bend.value = clamped_bend
            except Exception as exc:
                self.error = type(exc).__name__

    def silence(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._src is not None:
                try:
                    self._src.gain.value = 0.0
                except Exception:
                    pass
            if self._ring_src is not None:
                try:
                    self._ring_src.gain.value = 0.0
                except Exception:
                    pass

    def play_lock_chime(self) -> None:
        with self._lock:
            if self._closed or self.error is not None:
                return
            try:
                self._open_locked()
                self._reap_oneshots_locked(time.monotonic())
                src = self._sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
                src.gain.value = DSS_LOCK_CHIME_GAIN
                gen = self._sy.BufferGenerator(self._ctx)
                gen.buffer.value = self._chime_buf
                src.add_generator(gen)
                self._oneshots.append((time.monotonic() + 0.65, src, gen))
            except Exception as exc:
                self.error = type(exc).__name__

    def play_entry_pip(self) -> None:
        with self._lock:
            if self._closed or self.error is not None:
                return
            try:
                self._open_locked()
                self._reap_oneshots_locked(time.monotonic())
                src = self._sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
                src.gain.value = DSS_ENTRY_PIP_GAIN
                gen = self._sy.BufferGenerator(self._ctx)
                gen.buffer.value = self._entry_buf
                src.add_generator(gen)
                self._oneshots.append((time.monotonic() + 0.25, src, gen))
            except Exception as exc:
                self.error = type(exc).__name__

    def play_milestone_pip(self, progress_norm: float) -> None:
        with self._lock:
            if self._closed:
                return
            tone = self._tone
        if tone is not None:
            tone.play(max(0.0, min(1.0, float(progress_norm))))

    def _close_locked(self, *, mark_closed: bool) -> None:
        if mark_closed:
            self._closed = True
        if self._sy is not None:
            self._reap_oneshots_locked(math.inf)
            if self._src is not None:
                try:
                    self._src.gain.value = 0.0
                    if self._gen is not None:
                        self._src.remove_generator(self._gen)
                except Exception:
                    pass
            if self._ring_src is not None:
                try:
                    self._ring_src.gain.value = 0.0
                    if self._ring_gen is not None:
                        self._ring_src.remove_generator(self._ring_gen)
                except Exception:
                    pass
            for obj in (
                self._gen, self._src,
                self._ring_gen, self._ring_src,
                self._aim_buf, self._ring_buf,
                self._chime_buf, self._entry_buf,
            ):
                if obj is not None:
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
            self._gen = None
            self._src = None
            self._ring_gen = None
            self._ring_src = None
            self._aim_buf = None
            self._ring_buf = None
            self._chime_buf = None
            self._entry_buf = None
            self._ctx = None
            self._sy = None
            release_synthizer_context()

    def close(self) -> None:
        tone_to_close = None
        with self._lock:
            self._close_locked(mark_closed=True)
            if self._owns_tone and self._tone is not None:
                tone_to_close = self._tone
                self._tone = None
        if tone_to_close is not None:
            tone_to_close.close()


class DssGuide:
    """Pure offline DSS guidance state machine for spherical aim, guards, and coverage."""

    def __init__(
        self,
        *,
        audio: Any = None,
        tone: Any = None,
        audio_enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._audio_enabled = bool(audio_enabled)
        if audio is not None:
            self._audio = audio
            self._owns_audio = False
        elif self._audio_enabled:
            self._audio = DssAudioBackend(tone=tone)
            self._owns_audio = True
        else:
            self._audio = None
            self._owns_audio = False
        self._tone = tone
        self._closed = False
        self._active = False
        self._body_name: str | None = None
        self._coverage_pct = 0.0
        self._probes_used = 0
        self._efficiency_target: int | None = None
        self._scan_complete = False
        self._milestones_spoken: set[int] = set()
        self._target: DssTarget | None = None
        self._locked = False
        self._last_aim_at = -math.inf
        self._last_aim_cue: DssAimCue | None = None

    def reset(self) -> None:
        self._active = False
        self._body_name = None
        self._coverage_pct = 0.0
        self._probes_used = 0
        self._efficiency_target = None
        self._scan_complete = False
        self._milestones_spoken.clear()
        self._target = None
        self._locked = False
        self._last_aim_at = -math.inf
        self._last_aim_cue = None
        if self._audio is not None:
            self._audio.silence()

    def _reset_body_progress(self, body_name: str | None) -> None:
        self._body_name = body_name
        self._coverage_pct = 0.0
        self._probes_used = 0
        self._efficiency_target = None
        self._scan_complete = False
        self._milestones_spoken.clear()
        self._locked = False
        self._last_aim_at = -math.inf
        self._last_aim_cue = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def target(self) -> DssTarget | None:
        return self._target

    def set_target(self, lat_deg: float, lon_deg: float, *, label: str = '') -> DssTarget | None:
        if self._closed:
            return None
        latlon_to_unit_vec(lat_deg, lon_deg)
        self._target = DssTarget(
            lat_deg=max(-90.0, min(90.0, float(lat_deg))),
            lon_deg=_wrap_lon_deg(float(lon_deg)),
            label=label,
        )
        self._locked = False
        self._last_aim_at = -math.inf
        self._last_aim_cue = None
        return self._target

    def clear_target(self) -> None:
        self._target = None
        self._locked = False
        self._last_aim_at = -math.inf
        self._last_aim_cue = None
        if self._audio is not None:
            self._audio.silence()

    def update_entry_state(
        self,
        *,
        gui_focus: int | None = None,
        hud_analysis_mode: bool | None = None,
        supercruise: bool | None = None,
        body_name: str | None = None,
        flags: int | None = None,
    ) -> list[tuple[str, str]]:
        """Evaluate entry guards and emit DSS activation/exit speech transitions."""
        if self._closed:
            return []
        status = evaluate_dss_entry_guard(
            gui_focus=gui_focus,
            hud_analysis_mode=hud_analysis_mode,
            supercruise=supercruise,
            body_name=body_name,
            flags=flags,
        )
        if status.ready:
            body_changed = (
                self._body_name is not None
                and status.body_name is not None
                and status.body_name.casefold() != self._body_name.casefold()
            )
            entering = not self._active
            if entering or body_changed:
                if body_changed or self._body_name is None:
                    self._reset_body_progress(status.body_name)
                self._active = True
                return [('dss:enter', format_dss_entry_status(status))]
            return []

        if self._active:
            self._active = False
            self._locked = False
            self._last_aim_at = -math.inf
            self._last_aim_cue = None
            if self._audio is not None:
                self._audio.silence()
            return [('dss:exit', pick('지표면 스캐너 종료', 'Surface scanner closed'))]
        return []

    def update_aim(self, aim_lat_deg: float, aim_lon_deg: float) -> list[tuple[str, str]]:
        """Update spherical aim cue, Synthizer stereo/pitch audio, and debounced speech."""
        if self._closed or not self._active or self._scan_complete or self._target is None:
            if not self._closed and self._audio is not None:
                self._audio.silence()
            return []

        cue = spherical_aim_cue(
            aim_lat_deg,
            aim_lon_deg,
            self._target.lat_deg,
            self._target.lon_deg,
            was_locked=self._locked,
        )
        now = self._clock()
        if self._audio is not None:
            if cue.locked:
                self._audio.silence()
            else:
                self._audio.set_aim(cue.pan, cue.gain, cue.pitch_bend)

        said: list[tuple[str, str]] = []
        if cue.locked and not self._locked:
            self._locked = True
            self._last_aim_at = now
            self._last_aim_cue = cue
            if self._audio is not None:
                self._audio.play_lock_chime()
            said.append(('dss:locked', cue.direction_text))
            return said

        was_locked = self._locked
        self._locked = cue.locked
        if cue.locked:
            return []

        prev = self._last_aim_cue
        if prev is not None:
            az_delta = abs(((cue.azimuth_deg - prev.azimuth_deg + 180.0) % 360.0) - 180.0)
            el_delta = abs(cue.elevation_deg - prev.elevation_deg)
            angle_delta = max(az_delta, el_delta)
        else:
            angle_delta = math.inf
        hemisphere_changed = (prev is not None and prev.in_front != cue.in_front)
        should_speak = (
            prev is None
            or was_locked
            or hemisphere_changed
            or (
                (now - self._last_aim_at) >= DSS_REANNOUNCE_COOLDOWN_S
                and angle_delta >= DSS_REANNOUNCE_MIN_DELTA_DEG
            )
        )
        if should_speak:
            self._last_aim_at = now
            self._last_aim_cue = cue
            said.append(('dss:aim', cue.direction_text))
        return said

    def _emit_completion(self, *, body_name: str | None) -> list[tuple[str, str]]:
        if self._scan_complete:
            return []
        self._scan_complete = True
        self._coverage_pct = 100.0
        self._locked = False
        if self._audio is not None:
            self._audio.silence()
            self._audio.play_milestone_pip(1.0)
        elif self._tone is not None:
            self._tone.play(1.0)

        label = _clean_text(body_name) or self._body_name
        if label:
            parts = [t('지표면 스캔 완료, {name}', 'Surface scan complete, {name}', name=label)]
        else:
            parts = [pick('지표면 스캔 완료', 'Surface scan complete')]
        if self._probes_used > 0:
            if self._efficiency_target is not None and self._efficiency_target > 0:
                if self._probes_used <= self._efficiency_target:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개 달성',
                        '{probes}, efficiency target {target} met',
                        n=self._probes_used,
                        probes=plural_en(self._probes_used, 'probe'),
                        target=self._efficiency_target,
                    ))
                else:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개',
                        '{probes}, efficiency target {target}',
                        n=self._probes_used,
                        probes=plural_en(self._probes_used, 'probe'),
                        target=self._efficiency_target,
                    ))
            else:
                parts.append(t(
                    '프로브 {n}개',
                    '{probes}',
                    n=self._probes_used,
                    probes=plural_en(self._probes_used, 'probe'),
                ))
        return [('dss:complete', ', '.join(parts))]

    def update_coverage(
        self,
        coverage_pct: float,
        *,
        probes_used: int | None = None,
        efficiency_target: int | None = None,
    ) -> list[tuple[str, str]]:
        """Update surface mapping coverage % and emit milestone/completion cues."""
        if self._closed:
            return []
        val = _valid_number(coverage_pct)
        if val is None:
            return []
        pct = max(0.0, min(100.0, val))
        if not self._active:
            return []

        p_cnt = _nonneg_int(probes_used)
        if p_cnt is not None:
            self._probes_used = p_cnt
        t_cnt = _nonneg_int(efficiency_target)
        if t_cnt is not None:
            self._efficiency_target = t_cnt

        self._coverage_pct = max(self._coverage_pct, pct)
        if self._scan_complete:
            return []

        if self._coverage_pct >= 100.0:
            self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
            return self._emit_completion(body_name=self._body_name)

        crossed = [m for m in DSS_COVERAGE_MILESTONES if m <= self._coverage_pct and m not in self._milestones_spoken]
        if not crossed:
            return []
        self._milestones_spoken.update(crossed)
        highest = crossed[-1]
        if self._audio is not None:
            self._audio.play_milestone_pip(highest / 100.0)
        elif self._tone is not None:
            self._tone.play(highest / 100.0)
        return [('dss:coverage', t('스캔 진행률 {pct}퍼센트', 'Mapping coverage {pct} percent', pct=highest))]

    def on_saa_scan_complete(self, data: Mapping[str, Any]) -> list[tuple[str, str]]:
        """Handle Journal ``SAAScanComplete`` completion even if intermediate coverage jumped."""
        if self._closed or not isinstance(data, Mapping):
            return []
        body_name = _clean_text(data.get('BodyName'))
        probes = _nonneg_int(data.get('ProbesUsed'))
        target = _nonneg_int(data.get('EfficiencyTarget'))
        if body_name is not None:
            if (
                self._body_name is not None
                and body_name.casefold() != self._body_name.casefold()
            ):
                self._reset_body_progress(body_name)
            else:
                self._body_name = body_name
        if probes is not None:
            self._probes_used = probes
        if target is not None:
            self._efficiency_target = target
        self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
        return self._emit_completion(body_name=body_name)

    def state(self) -> dict[str, Any]:
        """Return a JSON-serializable state snapshot (no tuples) for session logging."""
        return {
            'active': self._active,
            'body_name': self._body_name,
            'coverage_pct': round(self._coverage_pct, 2),
            'probes_used': self._probes_used,
            'efficiency_target': self._efficiency_target,
            'scan_complete': self._scan_complete,
            'locked': self._locked,
            'milestones_spoken': sorted(self._milestones_spoken),
            'target': (
                {
                    'lat_deg': self._target.lat_deg,
                    'lon_deg': self._target.lon_deg,
                    'label': self._target.label,
                }
                if self._target is not None
                else None
            ),
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.reset()
        if self._owns_audio and self._audio is not None:
            self._audio.close()
        elif self._audio is not None:
            self._audio.silence()
