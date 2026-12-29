"""Low-level Cobra memory reading primitives and safe decoders shared across hubs."""
from __future__ import annotations

import math
import re
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.batching import (
    exec_read_batch_optional,
    pack_read_batch_groups,
    resolve_batch_limits,
)
from native.collector.packet_session import PacketAnchorChanged

_USER_ADDR_MIN = 0x10000
_USER_ADDR_MAX = 1 << 47

_SLAB_SIZE_HDR_OFFSET = 0x48
_MIN_SLAB_SCAN_BYTES = 0x1000
_MAX_SLAB_SCAN_BYTES = 0x10000
_COMP_ENTITY_OFFSET = 0x38
_SUB_OFF = 0x58

_RE_SYSTEM_NAME_TOKEN = re.compile(r'^\$LOCATION_system_name:#name=([^;]+);?$')


def _is_plausible_user_ptr(addr: int) -> bool:
    return type(addr) is int and _USER_ADDR_MIN <= addr < _USER_ADDR_MAX and (addr & 7) == 0


def _packet_invalidated(session) -> bool:
    return hasattr(session, 'packet_id') and getattr(session, 'packet_id', None) is None


def _rethrow_if_packet_dead(session, exc: Exception) -> None:
    if isinstance(exc, PacketAnchorChanged) and _packet_invalidated(session):
        raise exc
    if isinstance(exc, NativeReadError) and getattr(session, 'connection_failed', False):
        raise exc


def _batch_chunks(
    session,
    reqs: list[tuple[int, int, int, int, int]],
) -> list[list[tuple[int, int, int, int, int]]]:
    """Split read requests into chunks honoring item, byte, and 3960-char wire limits."""
    max_items, max_batch_bytes, max_line_chars = resolve_batch_limits(session)
    return [
        list(group)
        for group in pack_read_batch_groups(
            reqs,
            max_items=max_items,
            max_batch_bytes=max_batch_bytes,
            max_line_chars=max_line_chars,
        )
    ]


def _exec_read_batch(
    session,
    reqs: list[tuple[int, int, int, int, int]],
) -> list[bytes | None]:
    """Execute read requests using bounded ``read_batch`` with safe serial fallback."""
    return exec_read_batch_optional(session, reqs)


def _read_batch_chunked(
    session: Any,
    requests: list[tuple[int, int, int, int, int]],
) -> list[bytes]:
    """Execute bounded owned reads using ``session.read_batch`` when supported."""
    if not requests:
        return []
    use_batch = (
        bool(getattr(session, 'supports_read_batch', False))
        and callable(getattr(session, 'read_batch', None))
    )
    if not use_batch or len(requests) == 1:
        return [session.read(*req) for req in requests]

    max_items, max_batch_bytes, max_line_chars = resolve_batch_limits(session)
    out: list[bytes] = []
    for group in pack_read_batch_groups(
        requests,
        max_items=max_items,
        max_batch_bytes=max_batch_bytes,
        max_line_chars=max_line_chars,
    ):
        if len(group) == 1:
            out.append(session.read(*group[0]))
        else:
            out.extend(session.read_batch(group))
    return out


def _read_chunked(
    session,
    base_addr: int,
    total_bytes: int,
    owner_slot: int,
    expected_owner: int,
    span: int,
) -> bytes:
    """Read a contiguous owned range using the largest safe batch/chunk sizes."""
    max_chunk = min(int(getattr(session, 'effective_max_read_size', 4096)), 65536)
    reqs: list[tuple[int, int, int, int, int]] = []
    off = 0
    while off < total_bytes:
        sz = min(max_chunk, total_bytes - off)
        reqs.append((base_addr + off, sz, owner_slot, expected_owner, span))
        off += sz
    if not reqs:
        return b''
    return b''.join(_read_batch_chunked(session, reqs))


def _decode_utf8_cstr(raw_txt: bytes) -> str:
    nul = raw_txt.find(b'\x00')
    if nul >= 0:
        raw_txt = raw_txt[:nul]
    return raw_txt.decode('utf-8', errors='replace')


def decode_cobra_xor_float(buf: bytes, offset: int) -> float | None:
    """Decode a Cobra 64-bit XOR-masked float (``(raw >> 32) ^ (raw & 0xFFFFFFFF)``).

    Returns ``None`` on bounds error or non-finite values.
    """
    if offset < 0 or offset + 8 > len(buf):
        return None
    raw = struct.unpack_from('<Q', buf, offset)[0]
    bits = ((raw >> 32) ^ (raw & 0xFFFFFFFF)) & 0xFFFFFFFF
    val = struct.unpack('<f', struct.pack('<I', bits))[0]
    return float(val) if math.isfinite(val) else None


def decode_cobra_xor_bool(buf: bytes, offset: int) -> bool | None:
    """Decode a Cobra 16-bit/32-bit XOR-masked bool (``((raw >> 8) ^ raw) & 0xFF``)."""
    if offset < 0 or offset + 2 > len(buf):
        return None
    raw = struct.unpack_from('<H', buf, offset)[0]
    return bool(((raw >> 8) ^ raw) & 0xFF)


def _decode_cobra_ref_string_raw(raw: bytes, max_len: int) -> str:
    if len(raw) < 0x14:
        return ''
    slen, cap = struct.unpack_from('<QQ', raw, 0)
    if 0 < slen <= max_len and slen <= cap <= 8192 and 0x14 + slen <= len(raw):
        return raw[0x14:0x14 + slen].decode('utf-8', 'replace').strip()
    return ''


def _read_cobra_ref_string(session, slot_addr: int, ptr: int, *, max_len: int = 128) -> str:
    """Read a Cobra ref-counted UTF-8 string (len@+0x00, cap@+0x08, ref@+0x10, utf8@+0x14)."""
    if not _is_plausible_user_ptr(ptr):
        return ''
    try:
        raw = session.read(ptr, 0x14 + max_len, slot_addr, ptr, 0x40 + max_len)
        return _decode_cobra_ref_string_raw(raw, max_len)
    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
        _rethrow_if_packet_dead(session, exc)
    return ''


def _read_cobra_ref_strings_batch(
    session,
    requests: list[tuple[int, int, int]],
) -> list[str]:
    """Batch-read multiple Cobra ref-counted UTF-8 strings via ``session.read_batch``."""
    out = [''] * len(requests)
    valid_idxs: list[int] = []
    batch_reqs: list[tuple[int, int, int, int, int]] = []
    for idx, (slot_addr, ptr, max_len) in enumerate(requests):
        if _is_plausible_user_ptr(ptr):
            valid_idxs.append(idx)
            batch_reqs.append((ptr, 0x14 + max_len, slot_addr, ptr, 0x40 + max_len))
    if not batch_reqs:
        return out
    try:
        blobs = _read_batch_chunked(session, batch_reqs)
        for idx, raw in zip(valid_idxs, blobs):
            out[idx] = _decode_cobra_ref_string_raw(raw, requests[idx][2])
        return out
    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
        _rethrow_if_packet_dead(session, exc)
    for idx in valid_idxs:
        slot_addr, ptr, max_len = requests[idx]
        out[idx] = _read_cobra_ref_string(session, slot_addr, ptr, max_len=max_len)
    return out


def _parse_system_name_token(raw: str) -> str:
    if not raw:
        return ''
    m = _RE_SYSTEM_NAME_TOKEN.match(raw.strip())
    return m.group(1).strip() if m else raw.strip()
