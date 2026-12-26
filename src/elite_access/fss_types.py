"""The type of an FSS signal from its place on the tuning bar.

The ranges are those of the game's own table (210 rows, read from build 4.5.0.2). That table splits most types
further, by volcanism, atmosphere and life. The scanner does not show that before a scan, so it is left out here.
The English names are the ones the scanner writes. Where nothing is certain, the type is ''.
"""
from __future__ import annotations

from collections import Counter
from typing import Iterable

from .i18n import pick, t

# Lower end, upper end, English singular and plural, Korean. The game's table ends the first two at 0.05 and 0.29, but its
# scanner goes on naming them up to at least 0.0986 and 0.2937 (seen on 25 December 2026), so they are longer here.
_TYPES = (
    (0.0, 0.1, 'transient signal source', 'transient signal sources', '일시적 신호원'),
    (0.1, 0.3, 'concentrated signal source', 'concentrated signal sources', '집중 신호원'),
    (0.32, 0.35, 'asteroid cluster', 'asteroid clusters', '소행성 군집'),
    (0.36, 0.392, 'metal rich body', 'metal rich bodies', '금속 풍부 천체'),
    (0.392, 0.424, 'high metal content world', 'high metal content worlds', '고금속 함량 행성'),
    (0.424, 0.456, 'rocky body', 'rocky bodies', '암석 천체'),
    (0.456, 0.488, 'icy body', 'icy bodies', '얼음 천체'),
    (0.488, 0.52, 'rocky ice world', 'rocky ice worlds', '암석 얼음 행성'),
    (0.52, 0.55, 'Earth-like world', 'Earth-like worlds', '지구형 행성'),
    (0.55, 0.58, 'ammonia world', 'ammonia worlds', '암모니아 행성'),
    (0.58, 0.61, 'water world', 'water worlds', '물의 행성'),
    (0.61, 0.975, 'gas giant', 'gas giants', '가스 행성'),
)

FIRST_BODY_TUNING = 0.36  # below it are signal sources and asteroid clusters


def _find(tuning: float) -> tuple[float, float, str, str, str] | None:
    return next((row for row in _TYPES if row[0] <= tuning < row[1]), None)


def describe_types(tunings: Iterable[float]) -> str:
    """'icy body' for one signal, 'icy bodies' for several alike, '15 icy bodies, 1 gas giant' for a mix."""
    rows = [_find(tuning) for tuning in tunings]
    if not rows or None in rows:
        return ''
    counts = Counter(rows).most_common()
    if len(counts) == 1:
        (_low, _high, one, many, korean), n = counts[0]
        return pick(korean, one if n == 1 else many)
    return ', '.join(t('{name} {n}개', '{n} {en}', n=n, name=row[4], en=row[2] if n == 1 else row[3])
                     for row, n in counts)


def same_type(tuner: float, tuning: float) -> bool:
    """Whether the tuner is on the type of the signal with this place on the bar."""
    row = _find(tuner)
    # The gas giants are several types. Which ones is not known here, so only close ones count.
    return row is not None and row is _find(tuning) and (row is not _TYPES[-1] or abs(tuner - tuning) <= 0.03)


def none_of_type(tuner: float, tunings: Iterable[float]) -> bool:
    """Whether nothing is left of the type the tuner is on. False when the type is not certain."""
    row = _find(tuner)
    return row is not None and all(_find(tuning) is not row for tuning in tunings)


def describe_left(tunings: Iterable[float]) -> str:
    """'1 icy body, 12 asteroid clusters': the types in the order of the bar from its upper end."""
    counts = Counter(_find(tuning) for tuning in tunings)
    parts = [t('{name} {n}개', '{n} {en}', n=counts[row], name=row[4], en=row[2] if counts[row] == 1 else row[3])
             for row in reversed(_TYPES) if counts[row]]
    if counts[None]:
        parts.append(t('알 수 없는 신호 {n}개', '{n} unknown', n=counts[None]))
    return ', '.join(parts)
