"""Main-image reads in the same bounded packet as owned heap observations.

An image mapping proves the address belongs to the verified executable, not
that it owns a heap object. Pointer traversal still uses the actual stored
pointer slot. No process write, input, VM call, or product enrollment exists.
"""
from __future__ import annotations

import struct

from elite_access.native_client import BIN_MOD_REQ_STRUCT, FLAG_BATCH, NativeReadError, OP_MODULE
from .packet_session import BatchWatchSession, number


def _validate_module_request(session, rva, size):
    if getattr(session, 'closed', False) is True or getattr(session, 'connection_failed', False) is True:
        raise NativeReadError('module_collector_closed_or_failed')
    child = getattr(session, 'child', None)
    if child is not None and child.poll() is not None:
        raise NativeReadError('module_collector_not_running')
    raw_max = getattr(session, 'effective_max_read_size', 4096)
    max_read = raw_max if (type(raw_max) is int and 1 <= raw_max <= 65536) else 4096
    if (type(session.packet_id) is not int or session.packet_id <= 0 or
            type(session.module_size) is not int or type(rva) is not int or type(size) is not int or
            not 0 <= rva < session.module_size or not 1 <= size <= max_read or
            size > session.module_size - rva):
        raise ValueError('module_packet_read_invalid')


class ModuleWatchSession(BatchWatchSession):
    def _read_startup_record(self, *, notify: bool = True) -> dict:
        result = super()._read_startup_record(notify=notify)
        if result.get('kind') == 'native_identity':
            self.module_identity = result['payload']
        elif result.get('kind') == 'native_server_ready':
            self.module_greeting = result['payload']
        return result

    def _next(self):
        result = super()._next()
        if result.get('kind') == 'native_identity':
            self.module_identity = result['payload']
        if result.get('kind') == 'native_server_ready':
            self.module_greeting = result['payload']
        return result

    def __enter__(self):
        try:
            super().__enter__()
            identity = self.module_identity
            self.module_size = identity.get('module_size')
            if (type(self.module_size) is not int or not 4096 <= self.module_size <= 1 << 30 or
                    type(self.module_base) is not int or self.module_base <= 0 or self.module_base % 65536 or
                    self.module_base + self.module_size >= 1 << 47 or
                    identity.get('identity_scope') != 'disk_file_and_remote_pe_headers' or
                    self.module_greeting.get('module_packet_reads') is not True):
                raise NativeReadError('module_packet_capability_or_identity_unverified')
            return self
        except Exception:
            self.close()
            raise

    def _module_line(self, rva, size):
        _validate_module_request(self, rva, size)
        return f'module {rva} {size}'

    def pipeline_reads(self, requests):
        def object_line(address, vtable, fields):
            normalized = tuple((number(offset), number(size)) for offset, size in fields)
            return self._object_line(address, vtable, normalized)

        encoders = {'module': self._module_line, 'read': self._read_line, 'object': object_line}
        if not 1 <= len(requests) <= self.max_pipeline_reads:
            raise ValueError('collector_pipeline_size_invalid')
        return self._pipeline(tuple(encoders[kind](*args) for kind, args in requests))

    def module_batch(self, requests):
        """Read 1..64 bounded main-image ranges in a single packet command."""
        if not requests or len(requests) > self.max_read_batch_items:
            raise ValueError('module_batch_size_invalid')
        tokens = []
        total_bytes = 0
        for rva, size in requests:
            _validate_module_request(self, rva, size)
            tokens.append(f'{rva:#x}:{size}')
            total_bytes += size
        if total_bytes > self.effective_max_batch_bytes:
            raise ValueError('module_batch_bytes_invalid')
        if getattr(self, '_binary_active', False):
            body = struct.pack('<H', len(requests)) + b''.join(
                BIN_MOD_REQ_STRUCT.pack(rva, size) for rva, size in requests
            )
            payload = self._exchange_binary(
                OP_MODULE,
                FLAG_BATCH,
                body,
                'native_pending_module_batch_sample',
            )
        else:
            line = 'module_batch ' + ' '.join(tokens)
            if len(line) > self.max_read_batch_line_chars:
                raise ValueError('module_batch_line_too_long')
            payload = self._exchange(line, 'native_pending_module_batch_sample')
        try:
            self._pending(payload)
            items_bytes = payload.get('items_bytes')
            items = items_bytes if isinstance(items_bytes, list) else payload.get('items')
            fast_mode = bool(getattr(self, '_packet_fast_mode', False))
            expected_verified = not fast_mode
            expected_mode = 'startup_pe_bounds_only' if fast_mode else 'virtual_query_page_ledger'
            if (number(payload.get('module_base', 0)) != self.module_base or
                    payload.get('module_size') != self.module_size or
                    payload.get('count') != len(requests) or type(items) is not list or len(items) != len(requests) or
                    payload.get('double_read_equal') is not True or
                    payload.get('owner_anchor_checked') is not False or
                    payload.get('main_image_mapping_verified') is not expected_verified or
                    ('mapping_verification_mode' in payload and payload.get('mapping_verification_mode') != expected_mode) or
                    payload.get('atomic_snapshot') is not False or
                    payload.get('product_eligible') is not False or
                    payload.get('aba_excluded') is not False or
                    payload.get('object_lifetime') != 'unproven' or
                    payload.get('runtime_semantics') is not None):
                raise ValueError('module_batch_sample_shape')
            if isinstance(items_bytes, list):
                for (_rva, size), raw in zip(requests, items_bytes):
                    if type(raw) is not bytes:
                        raise ValueError('module_batch_item_type')
                    if len(raw) != size:
                        raise ValueError('module_batch_item_size')
                return tuple(items_bytes)
            out = []
            for (_rva, size), hex_str in zip(requests, items):
                if type(hex_str) is not str:
                    raise ValueError('module_batch_item_type')
                raw = bytes.fromhex(hex_str)
                if len(raw) != size:
                    raise ValueError('module_batch_item_size')
                out.append(raw)
            return tuple(out)
        except (KeyError, TypeError, ValueError, NativeReadError) as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_module_batch_sample_mismatch') from error

    def module_read(self, rva, size):
        line = self._module_line(rva, size)
        if getattr(self, '_binary_active', False):
            body = struct.pack('<H', 1) + BIN_MOD_REQ_STRUCT.pack(rva, size)
            payload = self._exchange_binary(OP_MODULE, 0, body, 'native_pending_module_sample')
        else:
            payload = self._exchange(line, 'native_pending_module_sample')
        try:
            self._pending(payload)
            fast_mode = bool(getattr(self, '_packet_fast_mode', False))
            expected_verified = not fast_mode
            expected_mode = 'startup_pe_bounds_only' if fast_mode else 'virtual_query_page_ledger'
            if (number(payload.get('module_base', 0)) != self.module_base or
                    payload.get('module_size') != self.module_size or
                    number(payload.get('rva', -1)) != rva or
                    number(payload.get('address', 0)) != self.module_base + rva or
                    payload.get('size') != size or payload.get('double_read_equal') is not True or
                    payload.get('owner_anchor_checked') is not False or
                    payload.get('main_image_mapping_verified') is not expected_verified or
                    ('mapping_verification_mode' in payload and payload.get('mapping_verification_mode') != expected_mode) or
                    payload.get('atomic_snapshot') is not False or
                    payload.get('product_eligible') is not False or
                    payload.get('aba_excluded') is not False or
                    payload.get('object_lifetime') != 'unproven' or
                    payload.get('runtime_semantics') is not None or
                    'owner_address' in payload or 'expected_owner' in payload):
                raise ValueError('module_sample_shape')
            raw = payload.get('bytes')
            if type(raw) is not bytes:
                raw = bytes.fromhex(payload['bytes_hex'])
            if len(raw) != size:
                raise ValueError('module_sample_size')
            return raw
        except (KeyError, TypeError, ValueError, NativeReadError) as error:
            self.connection_failed = True
            raise NativeReadError('collector_pending_module_sample_mismatch') from error
