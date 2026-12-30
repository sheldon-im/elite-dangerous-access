"""Bilingual (Korean / English) i18n core for mod-owned strings.

Original game strings (Scaleform TextFields, tooltips, Journal *_Localised fields,
and official game module/state terms) should be spoken directly rather than forced
through translation tables. This module serves pure mod-owned features: dashboard
chrome, audio beacons, flight/orbital coaching, instant Status.json toggles,
launcher UI, CLI notices, and genuine icon-only fallback controls.

Language selection precedence:
1. Explicit runtime override via ``set_language('ko' | 'en')`` (from LauncherSettings or tests).
2. ``ELITE_ACCESS_LANG`` environment variable (``'ko'`` or ``'en'``).
3. Windows UI language via ``kernel32.GetUserDefaultUILanguage()`` (Korean ``0x12`` -> ``'ko'``,
   English ``0x09`` and other non-Korean locales -> ``'en'``).
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import locale
import os
import threading
from typing import Any, Iterator
import weakref

SUPPORTED_LANGUAGES: tuple[str, ...] = ('ko', 'en')
VALID_LANGUAGE_SETTINGS: tuple[str, ...] = ('auto', 'ko', 'en')
_LANG_KOREAN_PRIMARY = 0x12

_LOCK = threading.RLock()
_OVERRIDE: str | None = None  # None means 'auto'
_DETECTED_AUTO_LANG: str | None = None
_CONFIGURED_GET_UI_LANG_REF: weakref.ref[Any] | None = None


def _normalize_override(value: str | None) -> str | None:
    if value is None:
        return None
    low = str(value).strip().casefold()
    if low in ('', 'auto'):
        return None
    if low in ('ko', 'ko-kr', 'ko_kr', 'korean'):
        return 'ko'
    if low in ('en', 'en-us', 'en_us', 'en-gb', 'en_gb', 'english'):
        return 'en'
    raise ValueError(f'Unsupported language setting: {value!r}')


def detect_windows_language() -> str:
    """Detect active OS UI language: returns 'ko' for Korean Windows UI, else 'en'."""
    if os.name == 'nt':
        try:
            kernel32 = ctypes.windll.kernel32
            get_ui_lang = kernel32.GetUserDefaultUILanguage
            global _CONFIGURED_GET_UI_LANG_REF
            with _LOCK:
                if _CONFIGURED_GET_UI_LANG_REF is None or _CONFIGURED_GET_UI_LANG_REF() is not get_ui_lang:
                    get_ui_lang.argtypes = []
                    get_ui_lang.restype = ctypes.c_uint16
                    try:
                        _CONFIGURED_GET_UI_LANG_REF = weakref.ref(get_ui_lang)
                    except TypeError:
                        _CONFIGURED_GET_UI_LANG_REF = None
            lang_id = int(get_ui_lang())
            if lang_id:
                primary = lang_id & 0x3FF
                return 'ko' if primary == _LANG_KOREAN_PRIMARY else 'en'
        except Exception:
            pass
    for env_key in ('LC_ALL', 'LC_MESSAGES', 'LANG'):
        raw = os.environ.get(env_key, '').strip().casefold()
        if raw:
            return 'ko' if raw.startswith('ko') else 'en'
    try:
        loc_lang, _ = locale.getlocale()
        if isinstance(loc_lang, str) and loc_lang.strip():
            low = loc_lang.strip().casefold()
            if low.startswith('ko') or 'korean' in low:
                return 'ko'
            return 'en'
    except Exception:
        pass
    return 'en'


_DEFAULT_DETECT_WINDOWS_LANGUAGE = detect_windows_language


def get_language_setting() -> str:
    """Return configured setting: 'auto', 'ko', or 'en'."""
    with _LOCK:
        return _OVERRIDE if _OVERRIDE is not None else 'auto'


def current_language() -> str:
    """Resolve effective active mod UI language ('ko' or 'en')."""
    with _LOCK:
        if _OVERRIDE is not None:
            return _OVERRIDE
    env_raw = os.environ.get('ELITE_ACCESS_LANG')
    if env_raw:
        try:
            env_norm = _normalize_override(env_raw)
        except ValueError:
            env_norm = None
        if env_norm is not None:
            return env_norm
    detector = detect_windows_language
    if detector is not _DEFAULT_DETECT_WINDOWS_LANGUAGE:
        return detector()
    global _DETECTED_AUTO_LANG
    with _LOCK:
        if _DETECTED_AUTO_LANG is not None:
            return _DETECTED_AUTO_LANG
    detected = detector()
    with _LOCK:
        if _DETECTED_AUTO_LANG is None:
            _DETECTED_AUTO_LANG = detected
        return _DETECTED_AUTO_LANG


def set_language(lang: str | None) -> str:
    """Set runtime language preference ('auto' | 'ko' | 'en' | None). Returns effective language."""
    norm = _normalize_override(lang)
    with _LOCK:
        global _OVERRIDE, _DETECTED_AUTO_LANG
        _OVERRIDE = norm
        _DETECTED_AUTO_LANG = None
    return current_language()


@contextmanager
def use_language(lang: str | None) -> Iterator[str]:
    """Temporarily override active language (process-wide so worker threads inherit it)."""
    norm = _normalize_override(lang)
    with _LOCK:
        global _OVERRIDE, _DETECTED_AUTO_LANG
        previous = _OVERRIDE
        _OVERRIDE = norm
        if norm is None:
            _DETECTED_AUTO_LANG = None
    try:
        yield current_language()
    finally:
        with _LOCK:
            _OVERRIDE = previous
            if previous is None:
                _DETECTED_AUTO_LANG = None


def is_korean(lang: str | None = None) -> bool:
    resolved = _normalize_override(lang) if lang is not None else None
    effective = resolved if resolved is not None else current_language()
    return effective == 'ko'


def pick(ko: str, en: str, *, lang: str | None = None) -> str:
    """Select Korean or English string for the active mod language."""
    return ko if is_korean(lang) else en


def t(ko: str, en: str, /, *args: Any, lang: str | None = None, **kwargs: Any) -> str:
    """Select and format a Korean or English template."""
    template = ko if is_korean(lang) else en
    if args or kwargs:
        return template.format(*args, **kwargs)
    return template


def plural_en(count: int, singular: str, plural: str | None = None) -> str:
    """Format an English singular/plural noun phrase."""
    noun = singular if abs(count) == 1 else (plural if plural is not None else f'{singular}s')
    return f'{count} {noun}'


def position_text(index_1based: int, total: int, *, lang: str | None = None) -> str:
    """Format 1-based list position ('3개 중 1' vs '1 of 3')."""
    if is_korean(lang):
        return f'{total}개 중 {index_1based}'
    return f'{index_1based} of {total}'


def ordinal_text(index_1based: int, *, lang: str | None = None) -> str:
    """Format 1-based item ordinal ('1번째' vs 'item 1')."""
    if is_korean(lang):
        return f'{index_1based}번째'
    return f'item {index_1based}'


def format_credits(amount: int, *, lang: str | None = None) -> str:
    if is_korean(lang):
        return f'{amount:,} 크레딧'
    return f'{amount:,} CR' if amount == 0 else (f'{amount:,} credit' if abs(amount) == 1 else f'{amount:,} credits')


def format_tons(count: int | float, *, lang: str | None = None) -> str:
    if isinstance(count, float):
        rounded = round(count, 2)
        if rounded == 0.0:
            rounded = 0.0
        num_str = f'{rounded:.2f}'.rstrip('0').rstrip('.')
        if is_korean(lang):
            return f'{num_str}톤'
        noun = 'ton' if abs(rounded) == 1.0 else 'tons'
        return f'{num_str} {noun}'
    if is_korean(lang):
        return f'{count}톤'
    return plural_en(count, 'ton')


def format_degrees(deg: int | float, *, lang: str | None = None) -> str:
    if is_korean(lang):
        return f'{deg}도'
    return f'{deg} degree' if deg == 1 else f'{deg} degrees'


def format_duration_short(seconds: float, *, lang: str | None = None) -> str:
    """Format short duration in seconds / minutes / hours."""
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f'{sec}초' if is_korean(lang) else plural_en(sec, 'second')
    mins, rem_sec = divmod(sec, 60)
    if mins < 60:
        if rem_sec == 0:
            return f'{mins}분' if is_korean(lang) else plural_en(mins, 'minute')
        if is_korean(lang):
            return f'{mins}분 {rem_sec}초'
        return f'{plural_en(mins, "minute")} {plural_en(rem_sec, "second")}'
    hrs, rem_min = divmod(mins, 60)
    if rem_min == 0:
        return f'{hrs}시간' if is_korean(lang) else plural_en(hrs, 'hour')
    if is_korean(lang):
        return f'{hrs}시간 {rem_min}분'
    return f'{plural_en(hrs, "hour")} {plural_en(rem_min, "minute")}'


def format_ring_guidance_cue(
    event: str,
    *,
    ring_name: str | None = None,
    slant: bool = False,
    lang: str | None = None,
) -> str:
    """Format bilingual KO/EN coaching text for 3D planetary ring guidance events."""
    clean_name = ring_name.strip() if isinstance(ring_name, str) and '\0' not in ring_name else ''
    label = clean_name or pick('고리', 'Ring', lang=lang)
    if event == 'away':
        return t(
            '{ring}, 행성 근접, 비콘이 먼저 행성에서 멀어지도록 안내',
            '{ring} blocking path, too close to planet, beacon guiding you away first',
            ring=label,
            lang=lang,
        )
    if event == 'around':
        if slant:
            return t(
                '{ring} 진입을 위해 비콘이 경사 경로로 우회 안내',
                '{ring} approach, beacon guiding above ring for slanted entry',
                ring=label,
                lang=lang,
            )
        return t(
            '{ring} 길을 막음, 비콘이 우회 안내',
            '{ring} in the way, beacon guiding you around it',
            ring=label,
            lang=lang,
        )
    return pick('경로 개방, 고리 통과 가능', 'Path clear, clear of ring', lang=lang)
