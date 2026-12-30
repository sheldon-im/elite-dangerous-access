"""Shared read/module batch chunking limits and optional fallback execution."""
from __future__ import annotations

from typing import Any, Sequence

from elite_access.native_client import NativeReadError

_DEFAULT_MAX_ITEMS = 64
_DEFAULT_MAX_BATCH_BYTES = 32768
_MAX_BATCH_BYTES_CAP = 262144
_DEFAULT_MAX_LINE_CHARS = 3960
_MIN_LINE_CHARS = 128


def _int_or(value: Any, default: int) -> int:
    return value if type(value) is int else default


def _packet_invalidated(session: Any) -> bool:
    return hasattr(session, 'packet_id') and getattr(session, 'packet_id', None) is None


def resolve_batch_limits(session: Any) -> tuple[int, int, int]:
    """Return bounded ``(max_items, max_batch_bytes, max_line_chars)`` for a session."""
    max_items = max(1, min(_int_or(getattr(session, 'max_read_batch_items', None), _DEFAULT_MAX_ITEMS), 64))
    eff_bytes = getattr(session, 'effective_max_batch_bytes', None)
    if type(eff_bytes) is int and eff_bytes > 0:
        raw_bytes = eff_bytes
    else:
        legacy_bytes = getattr(session, 'max_read_batch_bytes', None)
        raw_bytes = legacy_bytes if (type(legacy_bytes) is int and legacy_bytes > 0) else _DEFAULT_MAX_BATCH_BYTES
    max_batch_bytes = max(1, min(raw_bytes, _MAX_BATCH_BYTES_CAP))
    max_line_chars = max(_MIN_LINE_CHARS, _int_or(getattr(session, 'max_read_batch_line_chars', None), _DEFAULT_MAX_LINE_CHARS))
    return max_items, max_batch_bytes, max_line_chars


def pack_read_batch_groups(
    reqs: Sequence[tuple[int, int, int, int, int]],
    *,
    max_items: int,
    max_batch_bytes: int,
    max_line_chars: int,
) -> list[tuple[tuple[int, int, int, int, int], ...]]:
    """Pack heap read requests into wire-safe ``read_batch`` groups."""
    if not reqs:
        return []
    max_items = max(1, min(int(max_items), 64))
    max_batch_bytes = max(1, min(int(max_batch_bytes), _MAX_BATCH_BYTES_CAP))
    max_line_chars = max(_MIN_LINE_CHARS, int(max_line_chars))
    groups: list[tuple[tuple[int, int, int, int, int], ...]] = []
    group: list[tuple[int, int, int, int, int]] = []
    total_bytes = 0
    line_chars = 10  # len('read_batch')
    for req in reqs:
        addr, size, owner_slot, expected_owner, span = req
        token_len = 1 + len(f'{addr:#x}:{size}:{owner_slot:#x}:{expected_owner:#x}:{span:#x}')
        if group and (
            len(group) >= max_items
            or total_bytes + size > max_batch_bytes
            or line_chars + token_len > max_line_chars
        ):
            groups.append(tuple(group))
            group = []
            total_bytes = 0
            line_chars = 10
        group.append(req)
        total_bytes += size
        line_chars += token_len
    if group:
        groups.append(tuple(group))
    return groups


def pack_module_batch_groups(
    reqs: Sequence[tuple[int, int]],
    *,
    max_items: int,
    max_batch_bytes: int,
    max_line_chars: int,
) -> list[tuple[tuple[int, int], ...]]:
    """Pack main-image read requests into wire-safe ``module_batch`` groups."""
    if not reqs:
        return []
    max_items = max(1, min(int(max_items), 64))
    max_batch_bytes = max(1, min(int(max_batch_bytes), _MAX_BATCH_BYTES_CAP))
    max_line_chars = max(_MIN_LINE_CHARS, int(max_line_chars))
    groups: list[tuple[tuple[int, int], ...]] = []
    group: list[tuple[int, int]] = []
    total_bytes = 0
    line_chars = 12  # len('module_batch')
    for rva, size in reqs:
        token_len = 1 + len(f'{rva:#x}:{size}')
        if group and (
            len(group) >= max_items
            or total_bytes + size > max_batch_bytes
            or line_chars + token_len > max_line_chars
        ):
            groups.append(tuple(group))
            group = []
            total_bytes = 0
            line_chars = 12
        group.append((rva, size))
        total_bytes += size
        line_chars += token_len
    if group:
        groups.append(tuple(group))
    return groups


def _read_one_optional(
    session: Any,
    req: tuple[int, int, int, int, int],
    anchor_exc_cls: type[BaseException],
) -> bytes | None:
    try:
        return session.read(*req)
    except anchor_exc_cls:
        if _packet_invalidated(session):
            raise
        return None
    except (NativeReadError, ValueError):
        if getattr(session, 'connection_failed', False):
            raise
        return None


def exec_read_batch_optional(
    session: Any,
    reqs: Sequence[tuple[int, int, int, int, int]],
) -> list[bytes | None]:
    """Execute bounded owned reads with per-item fallback on non-fatal batch failures.

    Fatal errors (invalidated packet via ``PacketAnchorChanged`` or dead connection via
    ``connection_failed``) propagate immediately. Non-fatal errors on a multi-item
    chunk retry that chunk sequentially via ``session.read(*req)``, returning ``None``
    for individual failed items.
    """
    if not reqs:
        return []
    from .packet_session import PacketAnchorChanged

    use_batch_soft = (
        getattr(session, 'supports_read_batch_soft', False) is True
        and getattr(session, '_packet_fast_mode', False) is True
        and callable(getattr(session, 'read_batch_soft', None))
    )
    use_batch = (
        use_batch_soft
        or (
            bool(getattr(session, 'supports_read_batch', False))
            and callable(getattr(session, 'read_batch', None))
        )
    )
    if not use_batch or len(reqs) == 1:
        return [_read_one_optional(session, req, PacketAnchorChanged) for req in reqs]

    max_items, max_bytes, max_chars = resolve_batch_limits(session)
    out: list[bytes | None] = []
    for group in pack_read_batch_groups(
        reqs,
        max_items=max_items,
        max_batch_bytes=max_bytes,
        max_line_chars=max_chars,
    ):
        if len(group) == 1:
            out.append(_read_one_optional(session, group[0], PacketAnchorChanged))
            continue
        if use_batch_soft:
            try:
                soft_res = session.read_batch_soft(group)
                if len(soft_res) != len(group):
                    raise ValueError('batch_read_count_mismatch')
                out.extend(raw if ok else None for ok, raw in soft_res)
                continue
            except PacketAnchorChanged:
                if _packet_invalidated(session):
                    raise
                out.extend(_read_one_optional(session, req, PacketAnchorChanged) for req in group)
                continue
            except (NativeReadError, ValueError):
                if getattr(session, 'connection_failed', False):
                    raise
                out.extend(_read_one_optional(session, req, PacketAnchorChanged) for req in group)
                continue
        try:
            raws = session.read_batch(group)
            if len(raws) != len(group):
                raise ValueError('batch_read_count_mismatch')
            out.extend(raws)
        except PacketAnchorChanged:
            if _packet_invalidated(session):
                raise
            out.extend(_read_one_optional(session, req, PacketAnchorChanged) for req in group)
        except (NativeReadError, ValueError):
            if getattr(session, 'connection_failed', False):
                raise
            out.extend(_read_one_optional(session, req, PacketAnchorChanged) for req in group)
    return out
