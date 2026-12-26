"""Mission Board: what a row of the mission list and the page of one mission show, in reading order.

Build b1e9c86c, recorded on 2026-12-24: ``MissionBoardSelection.missionDetails`` holds one
``MissionInformationFolder`` each for the objective, the location and the details, and a
``MissionDetailsRewardContainer``. A mission without rewards leaves nothing on the page to focus.
"""
from __future__ import annotations

import re
import time
from typing import Any

from native.scaleform._i18n import _pick
from native.scaleform.dom import _collect_named_texts, _find_ancestor, _read_ref_or_child_node, _safe_from_display
from native.scaleform.focus_format import _clean_text_token
from native.scaleform.models import UISessionCache
from native.scaleform.screens._batch import _find_class

_DETAILS_FIELDS = ('missionDetails', 'passengerMissionDetails')
_LIST_CLASSES = frozenset({'MissionListButton', 'MissionCategoryButton', 'MissionContactFilter'})
# Reading the page takes about 0.07 s. It is kept this long, and longer once two readings agree.
_SCAN_SECONDS, _SETTLED_SECONDS = 1.0, 10.0
_PERCENT_RE = re.compile(r'^(?:(\d+%): (.+)|(.+): (\d+%))$')


def _texts(graph: Any, node: dict | None, *, max_nodes: int = 32) -> list[str]:
    """Texts below a part in the order they are drawn, without sorting."""
    if node is None:
        return []
    cleaned = (_clean_text_token(raw) for _name, raw in _collect_named_texts(graph, node, max_nodes=max_nodes))
    return [t for t in cleaned if t and t != '+']


def _field_text(graph: Any, obj: dict, node: dict, field: str, cache: UISessionCache | None) -> str:
    _obj, part = _read_ref_or_child_node(graph, obj, node, field, cache, max_depth=2)
    return ' '.join(_texts(graph, part, max_nodes=8))


def mission_row_texts(graph: Any, node: dict, texts: tuple[str, ...], cache: UISessionCache | None) -> tuple[str, ...]:
    """Join the destination with its heading and add the reward, which is drawn last in the row."""
    if len(texts) >= 3:
        texts = (texts[0], f'{texts[1]} {texts[2]}', *texts[3:])
    extra: list[str] = []
    for box, _obj in _find_class(graph, node, 'MissionListButtonRewardBox', cache, depth=4):
        extra.extend(t for t in _texts(graph, box) if t not in texts and t not in extra)
    return (*texts, *extra)


def contact_texts(texts: tuple[str, ...]) -> tuple[str, ...]:
    """Put the labels of the mission giver's panel in front of their values."""
    out = list(texts)
    for i, text in enumerate(out):
        found = _PERCENT_RE.match(text)
        if not found:
            continue
        out[i] = f'{found[2] or found[3]}: {found[1] or found[4]}'
        if i >= 2 and ':' not in out[i - 2] + out[i - 1]:
            out[i - 2:i] = [f'{out[i - 2]}: {out[i - 1]}']
        break
    return tuple(out)


def _folder_lines(graph: Any, node: dict, obj: dict, cache: UISessionCache | None) -> list[str]:
    lines = []
    title = _field_text(graph, obj, node, 'missionTitleContainer', cache)
    if title:
        lines.append(title)
    for part, _obj in _find_class(graph, node, 'MissionObjective', cache, depth=4):
        lines.append(' '.join(_texts(graph, part)))
    illegal = _field_text(graph, obj, node, 'illegalMissionText', cache)
    if illegal:
        lines.append(illegal)
    for label, value in (('infoTitleContainer', 'infoDescContainer'), ('timeTitleContainer', 'timeDescContainer')):
        pair = [_field_text(graph, obj, node, field, cache) for field in (label, value)]
        if all(pair):
            lines.append(': '.join(pair))
    for part, _obj in _find_class(graph, node, 'MissionInfoIconLabel', cache, depth=4):
        texts = _texts(graph, part)
        lines.append(f'{texts[0]}: {" ".join(texts[1:])}' if len(texts) > 1 else ' '.join(texts))
    return [line for line in lines if line]


def _details_lines(graph: Any, details: dict, cache: UISessionCache | None) -> tuple[str, ...]:
    lines: list[str] = []
    for node, obj in _find_class(graph, details, 'MissionInformationFolder', cache, depth=4):
        lines.extend(_folder_lines(graph, node, obj, cache))
    if not lines:
        return ()
    rewards = _find_class(graph, details, 'MissionDetailsRewardContainer', cache, depth=4)
    options = [_texts(graph, item)
               for box, _obj in rewards for item, _o in _find_class(graph, box, 'MissionDetailsRewardItem', cache, depth=6)]
    options = [o for o in options if o]
    if options:
        # One option repeats the reward line of the details. Several are a choice.
        word = _pick('보상', 'Reward')
        if len(options) > 1:
            lines.extend(f'{word} {i}: {" ".join(o)}' for i, o in enumerate(options, 1))
        elif not any(line.endswith(f': {options[0][-1]}') for line in lines):
            lines.append(f'{word}: {" ".join(options[0])}')
    elif rewards:
        lines.append(_pick('표시된 보상 없음', 'No reward shown'))
    return tuple(lines)


def mission_page_lines(
    graph: Any, short_cls: str, ancestors: tuple[tuple[dict, str | None], ...], cache: UISessionCache | None,
    *, fresh: bool = False,
) -> tuple[str, ...]:
    """The open mission's page, one fact a line, from wherever the focus is on that page."""
    if short_cls in _LIST_CLASSES:
        if cache is not None:
            cache.mission_page = None  # the next mission is opened from here
        return ()
    board = _find_ancestor(ancestors, classes=('MissionBoardSelection',))
    board_obj = _safe_from_display(graph, board[0]) if board is not None else None
    if board_obj is None:
        return ()
    for field in _DETAILS_FIELDS:
        _obj, details = _read_ref_or_child_node(graph, board_obj, None, field, cache)
        if details is None:
            continue
        kept, now = getattr(cache, 'mission_page', None), time.monotonic()
        if kept is not None and kept[0] != details['address']:
            kept = None
        if not fresh and kept is not None and 0 <= now - kept[1] < (_SETTLED_SECONDS if kept[3] else _SCAN_SECONDS):
            return kept[2]
        lines = _details_lines(graph, details, cache)
        if cache is not None:
            settled = kept is not None and kept[2] == lines and now - kept[1] >= _SCAN_SECONDS
            cache.mission_page = (details['address'], now, lines, settled)
        return lines
    return ()
