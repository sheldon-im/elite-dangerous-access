"""Multi-emitter 3D HRTF collider soundscape backend and thread-safe engine."""
from __future__ import annotations

import io
import math
from pathlib import Path
import threading
import time
from typing import Any, Callable
import wave

from ..spatial_beacon import (
    SAMPLE_RATE,
    _encode_wav_mono,
    acquire_synthizer_context,
    release_synthizer_context,
)
from .models import (
    ASSETS_DIR,
    COLLIDER_MAX_GAIN,
    ColliderPoint,
    DETOUR_WARNING_CHIME_GAIN,
    DETOUR_WARNING_COOLDOWN_S,
    IMPACT_COOLDOWN_S,
    IMPACT_MAX_GAIN,
    MAX_COLLIDER_EMITTERS,
    PATH_CLEAR_CHIME_GAIN,
    SOUNDSCAPE_RADIUS,
    STALE_COLLIDER_TIMEOUT_NS,
    _is_finite_number,
    _norm3,
)

_UNSET = object()


def _synth_fallback_loop(base_hz: float, *, mod_hz: float = 3.0) -> bytes:
    """Lightweight procedural mono WAV fallback when an asset file is missing."""
    n = SAMPLE_RATE
    two_pi = 2.0 * math.pi
    samples = [
        (0.55 * math.sin(two_pi * base_hz * (i / SAMPLE_RATE))
         + 0.25 * math.sin(two_pi * (base_hz * 1.5) * (i / SAMPLE_RATE)))
        * (0.75 + 0.25 * math.sin(two_pi * mod_hz * (i / SAMPLE_RATE)))
        for i in range(n)
    ]
    return _encode_wav_mono(samples, sample_rate=SAMPLE_RATE, peak_target=0.50)


def _synth_fallback_oneshot(freq_hi: float, freq_lo: float, dur_s: float = 0.45) -> bytes:
    n = max(1, int(SAMPLE_RATE * dur_s))
    two_pi = 2.0 * math.pi
    samples = []
    for i in range(n):
        t_s = i / SAMPLE_RATE
        frac = i / float(n)
        f = freq_hi + (freq_lo - freq_hi) * frac
        env = math.exp(-5.5 * t_s)
        samples.append(math.sin(two_pi * f * t_s) * env)
    return _encode_wav_mono(samples, sample_rate=SAMPLE_RATE, peak_target=0.65)


def _synth_detour_warning_chime(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a crisp 2-note rising alert chime (F#5 -> B5, ~0.26s)."""
    dur = 0.26
    n = max(1, int(sample_rate * dur))
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    notes = (
        (0.000, 739.99, 0.090),
        (0.095, 987.77, 0.140),
    )
    for start_t, f0, ndur in notes:
        s0 = int(start_t * sample_rate)
        sn = max(1, int(ndur * sample_rate))
        att = max(1, int(0.005 * sample_rate))
        rel = max(1, int(0.025 * sample_rate))
        for j in range(sn):
            idx = s0 + j
            if idx >= n:
                break
            t_s = j / sample_rate
            env = math.exp(-9.0 * t_s)
            if j < att:
                env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env *= 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            v = (
                0.85 * math.sin(two_pi * f0 * t_s)
                + 0.15 * math.exp(-16.0 * t_s) * math.sin(two_pi * (f0 * 2.0) * t_s)
            )
            samples[idx] += v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.74)


def load_soundscape_wav_bytes(assets_dir: Path = ASSETS_DIR) -> dict[str, bytes]:
    """Load the 5 approved mono 44.1 kHz WAV assets with safe procedural fallbacks."""
    specs = (
        ('hazard_star', 'hazard_star_loop.wav', lambda: _synth_fallback_loop(92.0, mod_hz=5.0)),
        ('planet_body', 'planet_body_loop.wav', lambda: _synth_fallback_loop(118.0, mod_hz=1.5)),
        ('normal_obstacle', 'normal_obstacle_loop.wav', lambda: _synth_fallback_loop(240.0, mod_hz=6.0)),
        ('collision_impact', 'collision_impact.wav', lambda: _synth_fallback_oneshot(140.0, 52.0, 0.55)),
        ('path_clear_chime', 'path_clear_chime.wav', lambda: _synth_fallback_oneshot(1046.5, 1318.5, 0.35)),
    )
    out: dict[str, bytes] = {}
    for key, fname, fallback in specs:
        p = Path(assets_dir) / fname
        if p.is_file():
            try:
                data = p.read_bytes()
                if len(data) > 44 and data[:4] == b'RIFF' and data[8:12] == b'WAVE':
                    with wave.open(io.BytesIO(data), 'rb') as wf:
                        if wf.getnframes() > 0 and wf.getnchannels() >= 1 and wf.getframerate() > 0:
                            out[key] = data
                            continue
            except (OSError, wave.Error, EOFError):
                pass
        out[key] = fallback()
    return out


class SynthizerSoundscapeBackend:
    """Multi-emitter Synthizer 3D HRTF soundscape backend sharing the global WASAPI Context."""

    def __init__(
        self,
        *,
        wav_assets: dict[str, bytes],
        max_emitters: int = MAX_COLLIDER_EMITTERS,
    ) -> None:
        sy, ctx = acquire_synthizer_context()
        self._sy = sy
        self._ctx = ctx
        self._closed = False
        self._max_emitters = max(1, int(max_emitters))
        self._buffers: dict[str, Any] = {}
        self._slots: list[dict[str, Any]] = []
        self._oneshots: list[tuple[float, Any, Any]] = []
        try:
            for key, raw in wav_assets.items():
                self._buffers[key] = sy.Buffer.from_encoded_data(raw)
            if 'detour_warning_chime' not in self._buffers:
                self._buffers['detour_warning_chime'] = sy.Buffer.from_encoded_data(_synth_detour_warning_chime())
            for _ in range(self._max_emitters):
                src = sy.Source3D(self._ctx, sy.PannerStrategy.HRTF)
                if hasattr(sy, 'DistanceModel') and hasattr(src, 'distance_model'):
                    src.distance_model.value = sy.DistanceModel.NONE
                src.position.value = (0.0, SOUNDSCAPE_RADIUS, 0.0)
                src.gain.value = 0.0
                self._slots.append({'src': src, 'gen': None, 'kind': None})
        except Exception:
            self.close()
            raise

    def _reap_oneshots(self) -> None:
        now = time.monotonic()
        keep = []
        for exp, src, gen in self._oneshots:
            if now >= exp:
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
                keep.append((exp, src, gen))
        self._oneshots = keep

    def reap_oneshots(self) -> bool:
        """Reap expired oneshot handles and return whether any remain active."""
        if self._closed:
            return False
        self._reap_oneshots()
        return bool(self._oneshots)

    def set_emitter(
        self,
        slot_idx: int,
        kind: str | None,
        position: tuple[float, float, float],
        gain: float,
        pitch_bend: float,
    ) -> None:
        if self._closed or not (0 <= slot_idx < len(self._slots)):
            return
        self._reap_oneshots()
        slot = self._slots[slot_idx]
        src = slot['src']
        clamped_gain = max(0.0, min(1.0, float(gain))) if _is_finite_number(gain) else 0.0
        if kind is None or clamped_gain <= 0.001:
            src.gain.value = 0.0
            return
        buf = self._buffers.get(kind)
        if buf is None:
            src.gain.value = 0.0
            return
        if slot['kind'] != kind or slot['gen'] is None:
            src.gain.value = 0.0
            old_gen = slot['gen']
            if old_gen is not None:
                try:
                    src.remove_generator(old_gen)
                except Exception:
                    pass
                try:
                    old_gen.dec_ref()
                except Exception:
                    pass
            gen = self._sy.BufferGenerator(self._ctx)
            gen.buffer.value = buf
            gen.looping.value = True
            src.add_generator(gen)
            slot['gen'] = gen
            slot['kind'] = kind
        src.position.value = position
        src.gain.value = clamped_gain
        clamped_pitch = max(0.75, min(1.35, float(pitch_bend))) if _is_finite_number(pitch_bend) else 1.0
        slot['gen'].pitch_bend.value = clamped_pitch

    def play_oneshot(self, kind: str, position: tuple[float, float, float], gain: float) -> None:
        if self._closed:
            return
        self._reap_oneshots()
        buf = self._buffers.get(kind)
        if buf is None:
            return
        src = self._sy.Source3D(self._ctx, self._sy.PannerStrategy.HRTF)
        if hasattr(self._sy, 'DistanceModel') and hasattr(src, 'distance_model'):
            src.distance_model.value = self._sy.DistanceModel.NONE
        src.position.value = position
        src.gain.value = max(0.0, min(1.0, float(gain))) if _is_finite_number(gain) else 0.0
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = buf
        src.add_generator(gen)
        ttl = 1.75 if kind == 'collision_impact' else (0.65 if kind == 'detour_warning_chime' else 1.25)
        self._oneshots.append((time.monotonic() + ttl, src, gen))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _exp, src, gen in self._oneshots:
            try:
                src.remove_generator(gen)
            except Exception:
                pass
            for obj in (gen, src):
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        self._oneshots.clear()
        for slot in self._slots:
            src = slot.get('src')
            gen = slot.get('gen')
            if src is not None:
                try:
                    src.gain.value = 0.0
                except Exception:
                    pass
                if gen is not None:
                    try:
                        src.remove_generator(gen)
                    except Exception:
                        pass
            for obj in (gen, src):
                if obj is not None:
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
        self._slots.clear()
        for buf in self._buffers.values():
            try:
                buf.dec_ref()
            except Exception:
                pass
        self._buffers.clear()
        release_synthizer_context()


class ColliderSoundscapeEngine:
    """Thread-safe 4-slot 3D HRTF collider soundscape + impact/path-clear SFX controller."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        max_emitters: int = MAX_COLLIDER_EMITTERS,
        radius: float = SOUNDSCAPE_RADIUS,
        assets_dir: Path = ASSETS_DIR,
        backend_factory: Callable[..., Any] | None = None,
        lazy_init: bool | None = None,
        start_thread: bool = True,
    ) -> None:
        self._enabled = bool(enabled)
        self._max_emitters = max(1, min(6, int(max_emitters)))
        self._radius = float(radius)
        self._assets_dir = Path(assets_dir)
        self._backend_factory = backend_factory
        self._lazy_init = (backend_factory is None) if lazy_init is None else bool(lazy_init)
        self._start_thread = bool(start_thread)

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        # Lock order invariant: acquire _backend_lock BEFORE _lock.
        self._backend_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._backend: Any = None
        self._backend_error: str | None = None
        self._closed = False
        self._wav_assets: dict[str, bytes] | None = None

        self._docked = False
        self._landed = False
        self._gui_focus: int | None = 0
        self._dashboard_open = False
        self._foreground = True
        self._sca_active = False
        self._celestial_audio_allowed = True

        self._target_colliders: tuple[ColliderPoint, ...] = ()
        self._last_update_ns: int | None = None
        self._pending_oneshots: list[tuple[str, tuple[float, float, float], float]] = []
        self._last_impact_mono = -1e9

        self._slot_state: list[dict[str, Any]] = [
            {'cid': None, 'kind': None, 'vec': (0.0, 1.0, 0.0), 'gain': 0.0, 'pitch': 1.0}
            for _ in range(self._max_emitters)
        ]
        self._oneshot_reap_until_mono = 0.0
        self._impact_count = 0
        self._path_clear_count = 0
        self._last_detour_warn_mono = -1e9
        self._detour_warning_count = 0

    def _ensure_backend(self) -> bool:
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            if self._backend is not None:
                return True
            wavs = self._wav_assets
            factory = self._backend_factory
            max_em = self._max_emitters
            assets_dir = self._assets_dir
        try:
            if wavs is None:
                wavs = load_soundscape_wav_bytes(assets_dir)
            if factory is not None:
                backend = factory(wav_assets=wavs, max_emitters=max_em)
            else:
                backend = SynthizerSoundscapeBackend(wav_assets=wavs, max_emitters=max_em)
        except Exception as exc:
            with self._cond:
                self._backend_error = type(exc).__name__
                self._enabled = False
                self._pending_oneshots.clear()
                self._cond.notify_all()
            return False
        discard = False
        with self._lock:
            self._wav_assets = wavs
            if self._closed:
                discard = True
            else:
                self._backend = backend
        if discard:
            try:
                backend.close()
            except Exception:
                pass
            return False
        return True

    def _ensure_thread_locked(self) -> None:
        if not self._start_thread:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._audio_loop, name='elite-collider-soundscape', daemon=True)
        self._thread.start()

    def _context_allows_locked(self) -> bool:
        return (
            self._enabled
            and not self._docked
            and not self._landed
            and not self._dashboard_open
            and self._foreground
            and not self._sca_active
            and self._gui_focus in (None, 0)
        )

    def _is_fresh_locked(self, now_ns: int | None = None) -> bool:
        if self._last_update_ns is None:
            return False
        ts = time.monotonic_ns() if now_ns is None else now_ns
        return (ts - self._last_update_ns) <= STALE_COLLIDER_TIMEOUT_NS

    def _has_active_audio_locked(self, now_ns: int | None = None) -> bool:
        if self._pending_oneshots and self._context_allows_locked():
            return True
        if self._context_allows_locked() and bool(self._target_colliders) and self._is_fresh_locked(now_ns):
            return True
        return any(s['gain'] > 0.0 for s in self._slot_state)

    def _should_tick_locked(self) -> bool:
        if self._closed or self._stop.is_set() or self._backend_error is not None:
            return False
        return self._has_active_audio_locked()

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def active_collider_count(self) -> int:
        with self._lock:
            if not self._context_allows_locked():
                return 0
            return len(self._target_colliders)

    def set_enabled(self, enabled: bool) -> bool:
        want = bool(enabled)
        with self._cond:
            if self._closed:
                return False
            was_ticking = self._should_tick_locked()
            was_enabled = self._enabled
            self._enabled = want
            if not want:
                self._target_colliders = ()
                self._pending_oneshots.clear()
            elif self._has_active_audio_locked():
                self._ensure_thread_locked()
            now_ticking = self._should_tick_locked()
            if (was_ticking != now_ticking) or (was_enabled != want and now_ticking):
                self._cond.notify_all()
            return self._enabled

    def update_context(
        self,
        *,
        docked: bool | None = None,
        landed: bool | None = None,
        gui_focus: Any = _UNSET,
        dashboard_open: bool | None = None,
        foreground: bool | None = None,
        sca_active: bool | None = None,
        celestial_audio_allowed: bool | None = None,
    ) -> None:
        with self._cond:
            was_ticking = self._should_tick_locked()
            prev = (
                self._docked,
                self._landed,
                self._gui_focus,
                self._dashboard_open,
                self._foreground,
                self._sca_active,
                self._celestial_audio_allowed,
            )
            if docked is not None:
                self._docked = bool(docked)
            if landed is not None:
                self._landed = bool(landed)
            if gui_focus is not _UNSET:
                self._gui_focus = gui_focus
            if dashboard_open is not None:
                self._dashboard_open = bool(dashboard_open)
            if foreground is not None:
                self._foreground = bool(foreground)
            if sca_active is not None:
                self._sca_active = bool(sca_active)
            if celestial_audio_allowed is not None:
                self._celestial_audio_allowed = bool(celestial_audio_allowed)
                if not self._celestial_audio_allowed:
                    self._target_colliders = tuple(
                        c for c in self._target_colliders if c.kind not in ('hazard_star', 'planet_body')
                    )
            cleared_oneshots = False
            if not self._context_allows_locked() and self._pending_oneshots:
                self._pending_oneshots.clear()
                cleared_oneshots = True
            changed = (
                self._docked,
                self._landed,
                self._gui_focus,
                self._dashboard_open,
                self._foreground,
                self._sca_active,
                self._celestial_audio_allowed,
            ) != prev
            now_ticking = self._should_tick_locked()
            if now_ticking:
                self._ensure_thread_locked()
            if (was_ticking != now_ticking) or ((changed or cleared_oneshots) and now_ticking):
                self._cond.notify_all()

    def update_colliders(self, colliders: tuple[ColliderPoint, ...] | list[ColliderPoint]) -> None:
        with self._cond:
            if self._closed:
                return
            was_ticking = self._should_tick_locked()
            filtered: list[ColliderPoint] = []
            for c in colliders:
                if getattr(c, 'kind', None) in ('hazard_star', 'planet_body') and not self._celestial_audio_allowed:
                    continue
                filtered.append(c)
                if len(filtered) >= self._max_emitters:
                    break
            new_colliders = tuple(filtered)
            changed = new_colliders != self._target_colliders
            self._target_colliders = new_colliders
            self._last_update_ns = time.monotonic_ns()
            now_ticking = self._should_tick_locked()
            if now_ticking:
                self._ensure_thread_locked()
            if (was_ticking != now_ticking) or (changed and self._context_allows_locked()):
                self._cond.notify_all()

    def play_path_clear_chime(self) -> None:
        with self._cond:
            if self._closed or self._backend_error is not None or not self._context_allows_locked():
                return
            self._pending_oneshots.append(('path_clear_chime', (0.0, self._radius, 0.0), PATH_CLEAR_CHIME_GAIN))
            self._path_clear_count += 1
            self._ensure_thread_locked()
            self._cond.notify_all()

    def play_detour_warning_chime(self, *, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._cond:
            if (
                self._closed
                or self._backend_error is not None
                or not self._context_allows_locked()
                or not self._celestial_audio_allowed
            ):
                return False
            if (now - self._last_detour_warn_mono) < DETOUR_WARNING_COOLDOWN_S:
                return False
            self._last_detour_warn_mono = now
            self._pending_oneshots.append(('detour_warning_chime', (0.0, self._radius, 0.0), DETOUR_WARNING_CHIME_GAIN))
            self._detour_warning_count += 1
            self._ensure_thread_locked()
            self._cond.notify_all()
            return True

    def play_impact(
        self,
        position_unit: tuple[float, float, float] | None = None,
        *,
        intensity: float = 1.0,
        now_mono: float | None = None,
    ) -> bool:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._cond:
            if self._closed or self._backend_error is not None or not self._context_allows_locked():
                return False
            if (now - self._last_impact_mono) < IMPACT_COOLDOWN_S:
                return False
            self._last_impact_mono = now
            u = _norm3(position_unit) if position_unit is not None else (0.0, 1.0, 0.0)
            pos = (u[0] * self._radius, u[1] * self._radius, u[2] * self._radius)
            inten = float(intensity) if _is_finite_number(intensity) else 1.0
            gain = max(0.35, min(1.0, IMPACT_MAX_GAIN * inten))
            self._pending_oneshots.append(('collision_impact', pos, gain))
            self._impact_count += 1
            self._ensure_thread_locked()
            self._cond.notify_all()
            return True

    def step_once(self) -> None:
        with self._backend_lock:
            with self._lock:
                need_init = (
                    self._backend is None
                    and self._backend_error is None
                    and not self._closed
                    and self._has_active_audio_locked()
                )
            if need_init and not self._ensure_backend():
                return

            emitter_cmds: list[tuple[int, str | None, tuple[float, float, float], float, float]] = []
            oneshots: list[tuple[str, tuple[float, float, float], float]] = []
            with self._lock:
                backend = self._backend
                if backend is None or self._closed or self._backend_error is not None:
                    return
                stale = (
                    self._last_update_ns is None
                    or (time.monotonic_ns() - self._last_update_ns) > STALE_COLLIDER_TIMEOUT_NS
                )
                can_play = self._context_allows_locked() and not stale
                targets = self._target_colliders if can_play else ()
                oneshots = list(self._pending_oneshots) if self._context_allows_locked() else []
                self._pending_oneshots.clear()

                assigned: dict[int, ColliderPoint] = {}
                used_slots: set[int] = set()
                unmatched: list[ColliderPoint] = []
                # Pass 1: exact collider_id + kind match keeps moving bodies pinned to their slot.
                for c in targets:
                    hit = next(
                        (i for i in range(self._max_emitters)
                         if i not in used_slots
                         and self._slot_state[i]['cid'] == c.collider_id
                         and self._slot_state[i]['kind'] == c.kind),
                        None,
                    )
                    if hit is not None:
                        assigned[hit] = c
                        used_slots.add(hit)
                    else:
                        unmatched.append(c)
                # Pass 2: reuse any unclaimed active slot of the same kind.
                rem_targets: list[ColliderPoint] = []
                for c in unmatched:
                    hit = next(
                        (i for i in range(self._max_emitters)
                         if i not in used_slots
                         and self._slot_state[i]['kind'] == c.kind
                         and self._slot_state[i]['gain'] > 0.005),
                        None,
                    )
                    if hit is not None:
                        assigned[hit] = c
                        used_slots.add(hit)
                    else:
                        rem_targets.append(c)
                # Pass 3: prefer silent unclaimed slots, otherwise quietest unclaimed slot.
                for c in rem_targets:
                    avail = [i for i in range(self._max_emitters) if i not in used_slots]
                    if not avail:
                        break
                    silent = [i for i in avail if self._slot_state[i]['gain'] <= 0.005]
                    pick_idx = silent[0] if silent else min(avail, key=lambda i: self._slot_state[i]['gain'])
                    assigned[pick_idx] = c
                    used_slots.add(pick_idx)

                for idx in range(self._max_emitters):
                    st = self._slot_state[idx]
                    c = assigned.get(idx)
                    if c is not None:
                        t_kind = c.kind
                        t_vec = _norm3(c.position_unit)
                        raw_g = float(c.gain) if _is_finite_number(c.gain) else 0.0
                        t_gain = max(0.0, min(COLLIDER_MAX_GAIN, raw_g * COLLIDER_MAX_GAIN))
                        raw_p = float(c.pitch_bend) if _is_finite_number(c.pitch_bend) else 1.0
                        t_pitch = max(0.75, min(1.35, raw_p))
                        if st['kind'] is not None and st['kind'] != t_kind and st['gain'] > 0.008:
                            # Crossfade through zero before swapping the underlying buffer generator.
                            st['gain'] *= 0.45
                            if st['gain'] <= 0.008:
                                st['gain'] = 0.0
                                st['kind'] = t_kind
                                st['cid'] = c.collider_id
                                st['vec'] = t_vec
                        else:
                            if st['gain'] <= 0.005 or st['kind'] != t_kind:
                                st['vec'] = t_vec
                                st['kind'] = t_kind
                                st['cid'] = c.collider_id
                            else:
                                st['cid'] = c.collider_id
                                av = 0.35
                                st['vec'] = _norm3((
                                    st['vec'][0] + (t_vec[0] - st['vec'][0]) * av,
                                    st['vec'][1] + (t_vec[1] - st['vec'][1]) * av,
                                    st['vec'][2] + (t_vec[2] - st['vec'][2]) * av,
                                ))
                            ag = 0.25 if t_gain > st['gain'] else 0.32
                            st['gain'] += (t_gain - st['gain']) * ag
                            st['pitch'] += (t_pitch - st['pitch']) * 0.25
                    else:
                        st['gain'] *= 0.62
                        if st['gain'] < 0.008:
                            st['gain'] = 0.0
                            st['kind'] = None
                            st['cid'] = None
                    vx, vy, vz = st['vec']
                    pos = (vx * self._radius, vy * self._radius, vz * self._radius)
                    emitter_cmds.append((idx, st['kind'], pos, st['gain'], st['pitch']))

                if oneshots and callable(getattr(backend, 'reap_oneshots', None)):
                    self._oneshot_reap_until_mono = max(self._oneshot_reap_until_mono, time.monotonic() + 2.0)

            try:
                for idx, kind, pos, gain, pitch in emitter_cmds:
                    backend.set_emitter(idx, kind, pos, gain, pitch)
                for o_kind, o_pos, o_gain in oneshots:
                    backend.play_oneshot(o_kind, o_pos, o_gain)
            except Exception as exc:
                with self._cond:
                    self._backend_error = type(exc).__name__
                    self._enabled = False
                    self._pending_oneshots.clear()
                    self._oneshot_reap_until_mono = 0.0
                    for st in self._slot_state:
                        st['gain'] = 0.0
                        st['kind'] = None
                        st['cid'] = None
                    self._cond.notify_all()

    def _reap_backend_oneshots(self) -> None:
        with self._backend_lock:
            with self._lock:
                backend = self._backend
                if backend is None or self._closed:
                    self._oneshot_reap_until_mono = 0.0
                    return
                reap_fn = getattr(backend, 'reap_oneshots', None)
            if not callable(reap_fn):
                with self._lock:
                    self._oneshot_reap_until_mono = 0.0
                return
            try:
                still_active = bool(reap_fn())
            except Exception:
                still_active = False
            with self._lock:
                if still_active:
                    self._oneshot_reap_until_mono = time.monotonic() + 0.5
                else:
                    self._oneshot_reap_until_mono = 0.0

    def _audio_loop(self) -> None:
        while True:
            do_reap = False
            with self._cond:
                while not self._stop.is_set() and not self._should_tick_locked():
                    reap_at = self._oneshot_reap_until_mono
                    if reap_at > 0.0:
                        rem = reap_at - time.monotonic()
                        if rem <= 0.0:
                            do_reap = True
                            break
                        self._cond.wait(min(0.5, rem))
                    else:
                        self._cond.wait()
                if self._stop.is_set():
                    return
            if do_reap:
                self._reap_backend_oneshots()
                continue
            self.step_once()
            with self._cond:
                if self._stop.is_set():
                    return
                if self._should_tick_locked():
                    self._cond.wait(1.0 / 60.0)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                'enabled': self._enabled,
                'backend_ready': self._backend is not None,
                'backend_error': self._backend_error,
                'active_colliders': len(self._target_colliders) if self._context_allows_locked() else 0,
                'impact_count': self._impact_count,
                'path_clear_count': self._path_clear_count,
                'detour_warning_count': self._detour_warning_count,
            }

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._enabled = False
            self._target_colliders = ()
            self._pending_oneshots.clear()
            self._stop.set()
            self._cond.notify_all()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(1.0)
        with self._backend_lock:
            with self._lock:
                backend = self._backend
                self._backend = None
            if backend is not None:
                try:
                    backend.close()
                except Exception:
                    pass
