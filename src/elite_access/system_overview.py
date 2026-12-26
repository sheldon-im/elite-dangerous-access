"""Verified Journal-based concise post-jump star system overview (Issue #78 / #234)."""
from __future__ import annotations

from typing import Any

from .i18n import pick, t

_SCOOPABLE_STAR_CLASSES = frozenset({'K', 'G', 'B', 'F', 'O', 'A', 'M'})

_SECURITY_MAP: dict[str, tuple[str, str]] = {
    'un-policed': ('치안 없음', 'Un-policed'),
    'unpoliced': ('치안 없음', 'Un-policed'),
    'high': ('높은 보안', 'High Security'),
    'medium': ('보통 보안', 'Medium Security'),
    'low': ('낮은 보안', 'Low Security'),
    'anarchy': ('무법 지대', 'Anarchy'),
    'lawless': ('치안 없음', 'Lawless'),
}

_SECURITY_EXACT_KO: dict[str, str] = {
    'un-policed': '치안 없음',
    'unpoliced': '치안 없음',
    'high security': '높은 보안',
    'medium security': '보통 보안',
    'low security': '낮은 보안',
    'anarchy': '무법 지대',
    'lawless': '치안 없음',
    'high': '높은 보안',
    'medium': '보통 보안',
    'low': '낮은 보안',
}

_ALLEGIANCE_KO: dict[str, str] = {
    'federation': '연방',
    'empire': '제국',
    'alliance': '동맹',
    'independent': '독립',
    'pilotsfederation': '파일럿 연맹',
    'pilots federation': '파일럿 연맹',
    'guardian': '가디언',
    'thargoid': '타르고이드',
}

_EMPTY_LABELS = frozenset({'', 'none', 'unknown'})


def _clean_verified_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or stripped.startswith('$') or len(stripped) > 128:
        return None
    if stripped.casefold() in _EMPTY_LABELS:
        return None
    if any(ord(ch) < 32 for ch in stripped):
        return None
    return stripped


def _resolve_security(data: dict[str, Any]) -> str | None:
    loc = _clean_verified_str(data.get('SystemSecurity_Localised'))
    if loc:
        ko_txt = _SECURITY_EXACT_KO.get(loc.casefold())
        return pick(ko_txt, loc) if ko_txt else loc
    raw = data.get('SystemSecurity')
    if not isinstance(raw, str):
        return None
    norm = raw.strip().casefold()
    ko_exact = _SECURITY_EXACT_KO.get(norm)
    if ko_exact:
        return pick(ko_exact, _clean_verified_str(raw) or raw.strip())
    for key, (ko_txt, en_txt) in _SECURITY_MAP.items():
        if key in norm:
            return pick(ko_txt, en_txt)
    return _clean_verified_str(raw)


def _resolve_allegiance(data: dict[str, Any]) -> str | None:
    clean = _clean_verified_str(data.get('SystemAllegiance'))
    if not clean:
        return None
    ko_txt = _ALLEGIANCE_KO.get(clean.casefold())
    return pick(ko_txt, clean) if ko_txt else clean


def _resolve_economy(data: dict[str, Any]) -> str | None:
    loc = _clean_verified_str(data.get('SystemEconomy_Localised'))
    if loc:
        return loc
    raw = data.get('SystemEconomy')
    if isinstance(raw, str) and raw.strip().casefold() in ('$economy_none;', 'economy_none', 'none'):
        return None
    return _clean_verified_str(raw)


def _resolve_population_status(data: dict[str, Any]) -> str | None:
    pop = data.get('Population')
    if type(pop) is not int or pop < 0:
        return None
    return pick('유인 성계', 'Inhabited') if pop > 0 else pick('무인 성계', 'Uninhabited')


def _format_star_scoopable(star_class: str | None) -> str | None:
    clean = _clean_verified_str(star_class)
    if not clean:
        return None
    primary = clean.split('_', 1)[0].upper()
    if primary in _SCOOPABLE_STAR_CLASSES:
        return t('{star}형 연료 보충 가능', 'Class {star} scoopable', star=clean)
    return t('{star}형 연료 보충 불가', 'Class {star} not scoopable', star=clean)


def format_system_overview(data: dict[str, Any], *, star_class: str | None = None) -> str | None:
    """Return a concise verified overview of a star system, or None if no overview fields exist."""
    if not isinstance(data, dict):
        return None
    star_val = star_class if star_class is not None else data.get('StarClass')
    parts = [
        item
        for item in (
            _format_star_scoopable(star_val),
            _resolve_security(data),
            _resolve_allegiance(data),
            _resolve_economy(data),
            _resolve_population_status(data),
        )
        if item
    ]
    return ', '.join(parts) if parts else None


def _raw_verified_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > 128 or any(ord(ch) < 32 for ch in stripped):
        return None
    if stripped.casefold() in _EMPTY_LABELS:
        return None
    return stripped


def resolve_arrival_star_class(
    data: dict[str, Any],
    pending_jump_star: tuple[str, str] | None,
) -> str | None:
    """Return FSDJump StarClass or a matching StartJump star class for the same system."""
    direct = _clean_verified_str(data.get('StarClass'))
    if direct:
        return direct
    cur_sys = data.get('StarSystem')
    if (
        pending_jump_star is not None
        and isinstance(cur_sys, str)
        and pending_jump_star[0] == cur_sys.strip()
    ):
        return _clean_verified_str(pending_jump_star[1])
    return None


def extract_system_overview_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Extract language-neutral verified system-overview fields for StateCatalog."""
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    star = _clean_verified_str(data.get('StarClass'))
    if star:
        out['location.star_class'] = star
    sec = _clean_verified_str(data.get('SystemSecurity_Localised')) or _raw_verified_str(data.get('SystemSecurity'))
    if sec:
        out['location.system_security'] = sec
    alleg = _clean_verified_str(data.get('SystemAllegiance'))
    if alleg:
        out['location.system_allegiance'] = alleg
    econ = _clean_verified_str(data.get('SystemEconomy_Localised'))
    if not econ:
        raw_econ = _raw_verified_str(data.get('SystemEconomy'))
        if raw_econ and raw_econ.casefold() not in ('$economy_none;', 'economy_none', 'none'):
            econ = raw_econ
    if econ:
        out['location.system_economy'] = econ
    pop = data.get('Population')
    if type(pop) is int and pop >= 0:
        out['location.system_population'] = pop
    return out
