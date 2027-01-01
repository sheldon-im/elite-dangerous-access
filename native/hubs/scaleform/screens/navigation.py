"""Navigation tab (LocationRow) states the game shows only as icons and colours."""
from __future__ import annotations

import struct

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform._i18n import _pick
from native.hubs.scaleform.dom import _safe_from_display
from native.hubs.scaleform.constants import scaleform_profile_for
from native.hubs.scaleform.labels import _short_class_name
from native.hubs.scaleform.memory import (
    _AS3_USER_LIMIT, _read_dynamic_object_strings, _read_plain_ref_ptr,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache

# LocationRow._data.type is an icon number. Build b1e9c86c picks it from the location type in the
# function at RVA 0x4700370. Its case order matches the $TDType_* names chosen at RVA 0x2b0a0xx.
# Left out on purpose: 5 and 13 cover several kinds of place, and 21, 23 and 24 are places whose row
# name already says what they are. Star systems are named because only "Ly" set them apart from the
# star of the current system, and a system out of range shows "EXCESS MASS" with no distance.
_LOCATION_TYPES: dict[int, tuple[str, str]] = {
    0: ('성계', 'star system'),
    1: ('항성', 'star'),
    2: ('행성 또는 위성', 'planet or moon'),
    3: ('소행성 벨트', 'asteroid belt'),
    7: ('전초기지', 'outpost'),
    8: ('정착지', 'settlement'),
    9: ('행성 항구', 'planetary port'),
    12: ('엔지니어 기지', 'engineer base'),
    14: ('소행성 기지', 'asteroid base'),
    15: ('메가쉽 스테이션', 'megaship station'),
    18: ('버널 스피어 스테이션', 'Bernal sphere station'),
    19: ('오닐 스테이션', "O'Neill station"),
    20: ('코리올리 스테이션', 'Coriolis station'),
    22: ('관광 비컨', 'tourist beacon'),
    26: ('메가쉽', 'megaship'),
    27: ('시설', 'installation'),
    28: ('착륙 가능한 행성 또는 위성', 'landable planet or moon'),
    29: ('성계', 'star system'),
    32: ('함대 항공모함', 'fleet carrier'),
    44: ('함대 항공모함', 'fleet carrier'),
    46: ('정착지', 'settlement'),
    47: ('정착지', 'settlement'),
    48: ('성계', 'star system'),
    49: ('비행대대 항공모함', 'squadron carrier'),
    50: ('비행대대 항공모함', 'squadron carrier'),
    51: ('도데카헤드론 스테이션', 'dodecahedron station'),
}


# The game has one icon for planets and moons. The row it is nested under tells them apart.
_STAR_TYPES = frozenset({1})
_BODY_TYPES = frozenset({2, 28})
_BODY_NAMES: dict[tuple[int, bool], tuple[str, str]] = {
    (2, False): ('행성', 'planet'),
    (2, True): ('위성', 'moon'),
    (28, False): ('착륙 가능한 행성', 'landable planet'),
    (28, True): ('착륙 가능한 위성', 'landable moon'),
}

# AS3 Array on build b1e9c86c: uint32 length, pointer to 32-byte values, and how many are stored there.
_AS3_ARRAY_LENGTH_OFFSET = 0x40
_AS3_ARRAY_VALUES_OFFSET = 0x78
_AS3_ARRAY_DENSE_COUNT_OFFSET = 0x80
_AS3_ARRAY_SPAN = 0x88
_VALUE_KIND_OBJECT = 0x0C
_MAX_LIST_ROWS = 256


def _list_row_reader(graph: DiscoveryPacket, list_obj: dict, count: int, cache: UISessionCache | None):
    """Return a function giving (type, depth) for one of the first ``count`` list rows, or None."""
    io = getattr(graph, 'io', None)
    if io is None or not hasattr(graph, 'ensure_catalog'):
        rows = (list_obj.get('values') or {}).get('_filteredItems')
        return (lambda i: rows[i]) if isinstance(rows, list) and len(rows) >= count else None
    array = _read_plain_ref_ptr(
        graph, list_obj['as3'], list_obj['owner_slot'], list_obj['traits'], '_filteredItems', cache,
    )
    if array is None:
        return None
    addr, slot = array
    module_base = getattr(graph, 'base', 0) or (cache.module_base if cache is not None else 0)
    profile = scaleform_profile_for(io)
    if profile is None or not module_base or not 0x10000 <= addr < _AS3_USER_LIMIT or addr & 7:
        return None
    try:
        head = io.read(addr, _AS3_ARRAY_SPAN, slot, addr, _AS3_ARRAY_SPAN)
        length = struct.unpack_from('<I', head, _AS3_ARRAY_LENGTH_OFFSET)[0]
        values = struct.unpack_from('<Q', head, _AS3_ARRAY_VALUES_OFFSET)[0]
        dense_count = struct.unpack_from('<Q', head, _AS3_ARRAY_DENSE_COUNT_OFFSET)[0]
        if (
            struct.unpack_from('<Q', head)[0] != module_base + profile.as3_array_vtable_rva
            or not count <= dense_count <= length <= _MAX_LIST_ROWS
            or not 0x10000 <= values < _AS3_USER_LIMIT or values & 7
        ):
            return None
        raw = io.read(values, count * 32, addr + _AS3_ARRAY_VALUES_OFFSET, values, count * 32)
        if len(raw) != count * 32:
            return None
    except (NativeReadError, UIReadAborted, PacketAnchorChanged):
        raise
    except Exception:
        # A read that cannot be made, such as one over the session's size limit, must not silence the row.
        return None

    def read_row(i: int) -> dict:
        flags = struct.unpack_from('<I', raw, i * 32)[0]
        ptr = struct.unpack_from('<Q', raw, i * 32 + 16)[0]
        if (flags & 0x1F) != _VALUE_KIND_OBJECT or flags & 0x200 or not 0x10000 <= ptr < _AS3_USER_LIMIT or ptr & 7:
            return {}
        return _read_dynamic_object_strings(
            graph, list_obj, '', ('type', 'depth'), cache, scalars=True, obj_ref=(ptr, values + i * 32 + 16),
        )

    return read_row


def _is_moon(
    graph: DiscoveryPacket, ancestors: tuple[tuple[dict, str | None], ...], index: int | None, depth: object,
    cache: UISessionCache | None,
) -> bool | None:
    """True for a body nested under a planet, False under a star, None when the list does not say."""
    if type(index) is not int or type(depth) is not int or not 0 < index < _MAX_LIST_ROWS or depth < 1:
        return None
    node = next((n for n, cls in reversed(ancestors) if _short_class_name(cls) == 'VLocationList'), None)
    list_obj = _safe_from_display(graph, node) if node is not None else None
    read_row = _list_row_reader(graph, list_obj, index, cache) if list_obj is not None else None
    if read_row is None:
        return None
    for i in range(index - 1, -1, -1):
        row = read_row(i)
        level = row.get('depth')
        if type(level) is not int:
            return None
        if level < depth:
            # A gap in the levels means a filter has hidden the real parent.
            if level != depth - 1:
                return None
            kind = row.get('type')
            return True if kind in _BODY_TYPES else False if kind in _STAR_TYPES else None
    return None


def _peek_navigation_row(
    graph: DiscoveryPacket, obj: dict, texts: tuple[str, ...], cache: UISessionCache | None,
    *, ancestors: tuple[tuple[dict, str | None], ...] = (), index: int | None = None,
) -> tuple[tuple[str, ...], bool | None]:
    """Return the row texts with type and mission cues, and True when it is the locked destination."""
    data = _read_dynamic_object_strings(
        graph, obj, '_data', ('isTargetLocation', 'isMissionObjective', 'type', 'depth'),
        cache, scalars=True,
    )
    if texts:
        kind = data.get('type')
        names = _LOCATION_TYPES.get(kind) if type(kind) is int else None
        if kind in _BODY_TYPES:
            moon = _is_moon(graph, ancestors, index, data.get('depth'), cache)
            names = _BODY_NAMES.get((kind, moon), names)
        label = _pick(*names) if names else None
        if label and label.casefold() not in texts[0].casefold():
            texts = (texts[0], label, *texts[1:])
        if data.get('isMissionObjective') is True:
            texts = (*texts, _pick('임무 목표', 'mission objective'))
    # LocationRow never sets _toggled, so the locked destination has to come from the row data.
    return texts, (True if data.get('isTargetLocation') is True else None)
