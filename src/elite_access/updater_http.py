"""Strict HTTPS WinHTTP client for EliteDangerousAccess auto-updates."""
from __future__ import annotations

from contextlib import suppress
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field, replace
import hashlib
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urljoin, urlsplit

from .i18n import pick, t

ALLOWED_GITHUB_HOSTS: frozenset[str] = frozenset({
    'api.github.com', 'github.com', 'objects.githubusercontent.com',
    'release-assets.githubusercontent.com', 'github-releases.githubusercontent.com',
})
MAX_REDIRECTS, MAX_JSON_BYTES, MAX_DOWNLOAD_BYTES = 5, 2 * 1024 * 1024, 256 * 1024 * 1024
DEFAULT_TIMEOUT_S = 20.0
ERROR_WINHTTP_SECURE_CERT_REV_FAILED, ERROR_WINHTTP_SECURE_CERT_REVOKED = 12057, 12170
ERROR_WINHTTP_SECURE_FAILURE = 12175
HARD_FAIL_CERT_ERRORS: frozenset[int] = frozenset({12037, 12038, 12044, 12045, 12157, 12169, 12170, 12175, 12179})
WINHTTP_CALLBACK_STATUS_SECURE_FAILURE = 0x00010000
WINHTTP_CALLBACK_FLAG_ALL_NOTIFICATIONS = 0xFFFFFFFF
WINHTTP_CALLBACK_STATUS_FLAG_CERT_REV_FAILED = 0x00000001
WINHTTP_CALLBACK_STATUS_FLAG_CERT_REVOKED = 0x00000004
_INVALID_STATUS_CALLBACK = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
_STATUS_CALLBACK_TYPE = (
    ctypes.WINFUNCTYPE(None, wintypes.HANDLE, ctypes.c_size_t, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    if hasattr(ctypes, 'WINFUNCTYPE') else None
)
_NULL_STATUS_CALLBACK = _STATUS_CALLBACK_TYPE(0) if _STATUS_CALLBACK_TYPE is not None else None
USER_AGENT = 'EliteDangerousAccess-Updater/1.0'

_ACCESS_DEFAULT_PROXY, _ACCESS_AUTOMATIC_PROXY, _FLAG_SECURE = 0, 4, 0x00800000
_OPT_SECURITY_FLAGS, _OPT_DISABLE_FEATURE, _OPT_ENABLE_FEATURE, _OPT_SECURE_PROTOCOLS = 31, 63, 79, 84
_DISABLE_REDIRECTS, _ENABLE_SSL_REVOCATION = 0x00000002, 0x00000001
_TLS1_2, _TLS1_3, _ADDREQ_ADD_REPLACE = 0x00000800, 0x00002000, 0xA0000000
_QUERY_STATUS_CODE, _QUERY_RAW_HEADERS_CRLF = 19 | 0x20000000, 22
_ERR_INVALID_PARAMETER, _CHUNK_SIZE = 87, 65536
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CROSS_HOST_STRIP = frozenset({'authorization', 'cookie', 'x-github-api-version'})


class UpdaterHttpError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None,
                 win32_error: int | None = None, code: str = 'http_error',
                 secure_flags: int = 0) -> None:
        super().__init__(message)
        self.status_code, self.win32_error, self.code = status_code, win32_error, code
        self.secure_flags = int(secure_flags)


class UpdaterCertificateError(UpdaterHttpError):
    pass


class UpdaterHostNotAllowedError(UpdaterHttpError):
    pass


@dataclass(frozen=True)
class HttpResponse:
    url: str
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b''
    revocation_soft_failed: bool = False
    sha256: str = ''
    bytes_read: int = 0


class UpdaterTransport(Protocol):
    def get_bytes(self, url: str, *, headers: Mapping[str, str] | None = None,
                  max_bytes: int = MAX_JSON_BYTES, timeout_s: float = DEFAULT_TIMEOUT_S,
                  cancel_event: Any = None) -> HttpResponse: ...
    def download_file(self, url: str, dest_path: Path, *, headers: Mapping[str, str] | None = None,
                      max_bytes: int = MAX_DOWNLOAD_BYTES, timeout_s: float = 60.0,
                      progress_cb: Callable[[int, int | None], None] | None = None,
                      cancel_event: Any = None) -> HttpResponse: ...


def _reject_host(ko: str, en: str, code: str, **kw: Any) -> Any:
    raise UpdaterHostNotAllowedError(t(ko, en, **kw) if kw else pick(ko, en), code=code)


def validate_github_url(url: str) -> tuple[str, str, int, str]:
    """Validate an HTTPS URL restricted to ``ALLOWED_GITHUB_HOSTS`` on port 443."""
    if not isinstance(url, str) or not url or any(ch in url for ch in ('\r', '\n', '\x00')):
        _reject_host('잘못된 업데이트 URL입니다.', 'Invalid update URL.', 'invalid_url')
    parsed = urlsplit(url)
    if parsed.scheme.lower() != 'https':
        _reject_host('HTTPS 연결만 허용됩니다.', 'Only HTTPS connections are allowed.', 'scheme_not_allowed')
    if parsed.username is not None or parsed.password is not None or not parsed.hostname:
        _reject_host('허용되지 않은 URL 형식입니다.', 'Disallowed URL format.', 'invalid_authority')
    host = parsed.hostname.lower().rstrip('.')
    if host not in ALLOWED_GITHUB_HOSTS:
        _reject_host('허용되지 않은 호스트입니다: {host}', 'Host is not allowed: {host}', 'host_not_allowed', host=host)
    try:
        port = parsed.port
    except ValueError as err:
        raise UpdaterHostNotAllowedError(pick('잘못된 포트 번호입니다.', 'Invalid port number.'), code='invalid_port') from err
    if port not in (None, 443):
        _reject_host('허용되지 않은 포트입니다: {port}', 'Port is not allowed: {port}', 'port_not_allowed', port=port)
    return 'https', host, 443, (parsed.path or '/') + (f'?{parsed.query}' if parsed.query else '')


def resolve_redirect_url(current_url: str, location: str) -> str:
    if not isinstance(location, str) or not location.strip():
        _reject_host('리디렉션 대상 주소가 비어 있습니다.', 'Redirect location is empty.', 'empty_redirect')
    resolved = urljoin(current_url, location.strip())
    validate_github_url(resolved)
    return resolved


def _is_cancelled(ev: Any) -> bool:
    return ev is not None and bool(ev.is_set())


def _parse_raw_headers(raw: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in raw.split('\r\n')[1:]:
        if ':' in line:
            k, v = line.split(':', 1)
            if k := k.strip().lower():
                parsed[k] = v.strip()
    return parsed


def _parse_content_length(headers: Mapping[str, str]) -> int | None:
    with suppress(ValueError, AttributeError):
        value = int(headers.get('content-length', '').strip())
        return value if value >= 0 else None
    return None


def _is_revocation_offline_only(err: int | None, secure_flags: int) -> bool:
    return (
        err == ERROR_WINHTTP_SECURE_CERT_REV_FAILED
        or (err == ERROR_WINHTTP_SECURE_FAILURE and secure_flags == WINHTTP_CALLBACK_STATUS_FLAG_CERT_REV_FAILED)
    )


def _raise_winhttp_error(err: int, operation: str, *, secure_flags: int = 0, allow_rev_soft_fail: bool = True) -> None:
    if allow_rev_soft_fail and err == ERROR_WINHTTP_SECURE_FAILURE and secure_flags == WINHTTP_CALLBACK_STATUS_FLAG_CERT_REV_FAILED:
        raise UpdaterHttpError(
            t('인증서 폐기 확인 서버에 연결할 수 없습니다 (WinHTTP 오류 {err}).',
              'Could not reach the certificate revocation server (WinHTTP error {err}).', err=err),
            win32_error=err, code='cert_rev_failed', secure_flags=secure_flags,
        )
    if err in HARD_FAIL_CERT_ERRORS:
        revoked = (
            err == ERROR_WINHTTP_SECURE_CERT_REVOKED
            or (err == ERROR_WINHTTP_SECURE_FAILURE and bool(secure_flags & WINHTTP_CALLBACK_STATUS_FLAG_CERT_REVOKED))
        )
        msg = (pick('서버 TLS 인증서가 폐기되어 업데이트를 중단했습니다.',
                    'Update aborted because the server TLS certificate has been revoked.')
               if revoked else
               t('서버 TLS 인증서 검증에 실패했습니다 (WinHTTP 오류 {err}).',
                 'Server TLS certificate verification failed (WinHTTP error {err}).', err=err))
        raise UpdaterCertificateError(msg, win32_error=err, code='cert_error', secure_flags=secure_flags)
    raise UpdaterHttpError(
        t('업데이트 네트워크 요청에 실패했습니다 ({op}, WinHTTP 오류 {err}).',
          'Update network request failed ({op}, WinHTTP error {err}).', op=operation, err=err),
        win32_error=err, code='winhttp_error', secure_flags=secure_flags,
    )


def _bind_winhttp() -> Any:
    if os.name != 'nt':
        raise UpdaterHttpError(pick('WinHTTP는 Windows에서만 사용할 수 있습니다.', 'WinHTTP is only available on Windows.'), code='unsupported_platform')
    dll = ctypes.WinDLL('winhttp', use_last_error=True)
    h, dw, b, ws, vp, dwp = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)
    for name, argtypes, restype in (
        ('WinHttpOpen', [ws, dw, ws, ws, dw], h), ('WinHttpCloseHandle', [h], b),
        ('WinHttpSetOption', [h, dw, vp, dw], b), ('WinHttpSetTimeouts', [h, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int], b),
        ('WinHttpConnect', [h, ws, wintypes.WORD, dw], h), ('WinHttpOpenRequest', [h, ws, ws, ws, ws, vp, dw], h),
        ('WinHttpAddRequestHeaders', [h, ws, dw, dw], b), ('WinHttpSendRequest', [h, ws, dw, vp, dw, dw, ctypes.c_size_t], b),
        ('WinHttpReceiveResponse', [h, vp], b), ('WinHttpQueryHeaders', [h, dw, ws, vp, dwp, dwp], b),
        ('WinHttpQueryDataAvailable', [h, dwp], b), ('WinHttpReadData', [h, vp, dw, dwp], b),
        ('WinHttpSetStatusCallback', [h, _STATUS_CALLBACK_TYPE, dw, ctypes.c_size_t], vp),
    ):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = argtypes, restype
    return dll


def _check(ok: Any, op: str) -> Any:
    if not ok:
        _raise_winhttp_error(ctypes.get_last_error(), op)
    return ok


class WinHttpClient:
    """Minimal strict-TLS WinHTTP client with manual allowlisted redirects."""

    def __init__(self, *, user_agent: str = USER_AGENT, dll: Any = None) -> None:
        self._user_agent, self._dll = user_agent, dll

    def _load_dll(self) -> Any:
        if self._dll is None:
            self._dll = _bind_winhttp()
        return self._dll

    def _set_dword(self, dll: Any, handle: Any, option: int, value: int) -> tuple[bool, int]:
        val = wintypes.DWORD(value)
        ok = bool(dll.WinHttpSetOption(handle, option, ctypes.byref(val), ctypes.sizeof(val)))
        return ok, 0 if ok else ctypes.get_last_error()

    def _send_once(self, url: str, *, headers: Mapping[str, str], timeout_s: float, check_revocation: bool,
                   max_bytes: int, dest_path: Path | None, progress_cb: Callable[[int, int | None], None] | None,
                   cancel_event: Any) -> HttpResponse:
        if _is_cancelled(cancel_event):
            raise UpdaterHttpError(pick('업데이트가 취소되었습니다.', 'Update cancelled.'), code='cancelled')
        _, host, port, path_and_query = validate_github_url(url)
        dll = self._load_dll()
        session = dll.WinHttpOpen(self._user_agent, _ACCESS_AUTOMATIC_PROXY, None, None, 0)
        if not session and ctypes.get_last_error() == _ERR_INVALID_PARAMETER:
            session = dll.WinHttpOpen(self._user_agent, _ACCESS_DEFAULT_PROXY, None, None, 0)
        _check(session, 'WinHttpOpen')
        conn = req = None
        secure_flags = [0]
        status_cb: Any = None
        cb_registered = False

        def _check_req(ok: Any, op: str) -> Any:
            if not ok:
                err = ctypes.get_last_error()
                flags = secure_flags[0] if err == ERROR_WINHTTP_SECURE_FAILURE else 0
                _raise_winhttp_error(err, op, secure_flags=flags, allow_rev_soft_fail=check_revocation)
            return ok

        try:
            ms = max(1000, int(round(max(0.5, timeout_s) * 1000)))
            dll.WinHttpSetTimeouts(session, ms, ms, ms, ms)
            ok, err = self._set_dword(dll, session, _OPT_SECURE_PROTOCOLS, _TLS1_2 | _TLS1_3)
            if not ok and err == _ERR_INVALID_PARAMETER:
                ok, err = self._set_dword(dll, session, _OPT_SECURE_PROTOCOLS, _TLS1_2)
            if not ok:
                _raise_winhttp_error(err, 'WinHttpSetOption(SECURE_PROTOCOLS)')
            conn = _check(dll.WinHttpConnect(session, host, port, 0), 'WinHttpConnect')
            req = _check(dll.WinHttpOpenRequest(conn, 'GET', path_and_query, None, None, None, _FLAG_SECURE), 'WinHttpOpenRequest')
            if _STATUS_CALLBACK_TYPE is not None:
                def _on_status(_h: Any, _ctx: int, st: int, info: Any, info_len: int) -> None:
                    if st == WINHTTP_CALLBACK_STATUS_SECURE_FAILURE and info and info_len >= ctypes.sizeof(wintypes.DWORD):
                        secure_flags[0] |= int(ctypes.cast(info, ctypes.POINTER(wintypes.DWORD)).contents.value)

                status_cb = _STATUS_CALLBACK_TYPE(_on_status)
                prev = dll.WinHttpSetStatusCallback(req, status_cb, WINHTTP_CALLBACK_STATUS_SECURE_FAILURE, 0)
                cb_registered = prev != _INVALID_STATUS_CALLBACK
            req_opts = [(_OPT_SECURITY_FLAGS, 0, 'SECURITY_FLAGS'), (_OPT_DISABLE_FEATURE, _DISABLE_REDIRECTS, 'DISABLE_REDIRECTS')]
            if check_revocation:
                req_opts.append((_OPT_ENABLE_FEATURE, _ENABLE_SSL_REVOCATION, 'ENABLE_SSL_REVOCATION'))
            for opt, val, label in req_opts:
                ok, err = self._set_dword(dll, req, opt, val)
                if not ok:
                    _raise_winhttp_error(err, f'WinHttpSetOption({label})')
            for key, value in headers.items():
                if any(ch in f'{key}{value}' for ch in ('\r', '\n', '\x00')):
                    raise UpdaterHttpError(pick('잘못된 요청 헤더입니다.', 'Invalid request header.'), code='invalid_header')
                line = f'{key}: {value}\r\n'
                _check(dll.WinHttpAddRequestHeaders(req, line, len(line), _ADDREQ_ADD_REPLACE), 'WinHttpAddRequestHeaders')
            _check_req(dll.WinHttpSendRequest(req, None, 0, None, 0, 0, 0), 'WinHttpSendRequest')
            _check_req(dll.WinHttpReceiveResponse(req, None), 'WinHttpReceiveResponse')
            status_val, status_len = wintypes.DWORD(0), wintypes.DWORD(ctypes.sizeof(wintypes.DWORD))
            _check(dll.WinHttpQueryHeaders(req, _QUERY_STATUS_CODE, None, ctypes.byref(status_val), ctypes.byref(status_len), None),
                   'WinHttpQueryHeaders(status)')
            status = int(status_val.value)
            raw_len, resp_headers = wintypes.DWORD(0), {}
            dll.WinHttpQueryHeaders(req, _QUERY_RAW_HEADERS_CRLF, None, None, ctypes.byref(raw_len), None)
            if raw_len.value > 0:
                buf = ctypes.create_unicode_buffer(raw_len.value // 2 + 1)
                if dll.WinHttpQueryHeaders(req, _QUERY_RAW_HEADERS_CRLF, None, buf, ctypes.byref(raw_len), None):
                    resp_headers = _parse_raw_headers(buf.value)
            if status in _REDIRECT_STATUSES or (dest_path is not None and not 200 <= status < 300):
                return HttpResponse(url=url, status=status, headers=resp_headers)
            return self._read_body(dll, req, url, status, resp_headers, max_bytes, dest_path, progress_cb, cancel_event)
        finally:
            if req and cb_registered:
                with suppress(Exception):
                    dll.WinHttpSetStatusCallback(req, _NULL_STATUS_CALLBACK, WINHTTP_CALLBACK_FLAG_ALL_NOTIFICATIONS, 0)
            for handle in (req, conn, session):
                if handle:
                    dll.WinHttpCloseHandle(handle)

    def _read_body(self, dll: Any, req: Any, url: str, status: int, resp_headers: dict[str, str], max_bytes: int,
                   dest_path: Path | None, progress_cb: Callable[[int, int | None], None] | None, cancel_event: Any) -> HttpResponse:
        total = _parse_content_length(resp_headers)
        if total is not None and total > max_bytes:
            raise UpdaterHttpError(pick('응답 크기가 허용 한도를 초과했습니다.', 'Response exceeds size limit.'), status_code=status, code='size_limit')
        hasher, chunks, bytes_read, out_stream = hashlib.sha256(), [], 0, None
        if dest_path is not None:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            out_stream = dest_path.open('wb')
        try:
            avail, read_now = wintypes.DWORD(0), wintypes.DWORD(0)
            while True:
                if _is_cancelled(cancel_event):
                    raise UpdaterHttpError(pick('업데이트가 취소되었습니다.', 'Update cancelled.'), code='cancelled')
                _check(dll.WinHttpQueryDataAvailable(req, ctypes.byref(avail)), 'WinHttpQueryDataAvailable')
                if avail.value == 0:
                    break
                buf = ctypes.create_string_buffer(min(int(avail.value), _CHUNK_SIZE))
                _check(dll.WinHttpReadData(req, buf, len(buf), ctypes.byref(read_now)), 'WinHttpReadData')
                if read_now.value == 0:
                    break
                data = buf.raw[:read_now.value]
                bytes_read += len(data)
                if bytes_read > max_bytes:
                    raise UpdaterHttpError(pick('응답 크기가 허용 한도를 초과했습니다.', 'Response exceeds size limit.'), status_code=status, code='size_limit')
                hasher.update(data)
                out_stream.write(data) if out_stream is not None else chunks.append(data)
                if progress_cb is not None:
                    progress_cb(bytes_read, total)
            if total is not None and 'content-encoding' not in resp_headers and bytes_read != total:
                raise UpdaterHttpError(
                    pick('응답이 중간에 끊어졌습니다.', 'Response was truncated before completion.'),
                    status_code=status,
                    code='truncated_response',
                )
        except Exception:
            if out_stream is not None:
                out_stream.close()
                out_stream = None
                with suppress(OSError):
                    dest_path.unlink(missing_ok=True)  # type: ignore[union-attr]
            raise
        finally:
            if out_stream is not None:
                out_stream.close()
        return HttpResponse(url=url, status=status, headers=resp_headers, body=b'' if dest_path is not None else b''.join(chunks),
                            sha256=hasher.hexdigest().lower(), bytes_read=bytes_read)

    def _request_with_revocation(self, url: str, **kwargs: Any) -> HttpResponse:
        try:
            return self._send_once(url, check_revocation=True, **kwargs)
        except UpdaterHttpError as err:
            if isinstance(err, UpdaterCertificateError) or not _is_revocation_offline_only(err.win32_error, err.secure_flags):
                raise
            return replace(self._send_once(url, check_revocation=False, **kwargs), revocation_soft_failed=True)

    def _request(self, url: str, *, headers: Mapping[str, str] | None, max_bytes: int, timeout_s: float,
                 dest_path: Path | None, progress_cb: Callable[[int, int | None], None] | None, cancel_event: Any) -> HttpResponse:
        current_url, active_headers, rev_soft = url, (dict(headers) if headers else {}), False
        _, current_host, _, _ = validate_github_url(current_url)
        for redirects in range(MAX_REDIRECTS + 1):
            resp = self._request_with_revocation(
                current_url, headers=active_headers, timeout_s=timeout_s, max_bytes=max_bytes,
                dest_path=dest_path, progress_cb=progress_cb, cancel_event=cancel_event,
            )
            rev_soft |= resp.revocation_soft_failed
            if resp.status not in _REDIRECT_STATUSES:
                if dest_path is not None and not 200 <= resp.status < 300:
                    raise UpdaterHttpError(t('다운로드에 실패했습니다 (HTTP {status}).', 'Download failed (HTTP {status}).', status=resp.status),
                                           status_code=resp.status, code=f'http_{resp.status}')
                return replace(resp, revocation_soft_failed=rev_soft)
            if redirects >= MAX_REDIRECTS:
                raise UpdaterHttpError(pick('리디렉션 횟수가 너무 많습니다.', 'Too many HTTP redirects.'),
                                       status_code=resp.status, code='too_many_redirects')
            next_url = resolve_redirect_url(current_url, resp.headers.get('location', ''))
            _, next_host, _, _ = validate_github_url(next_url)
            if next_host != current_host:
                active_headers = {k: v for k, v in active_headers.items() if k.lower() not in _CROSS_HOST_STRIP}
            current_url, current_host = next_url, next_host
        raise UpdaterHttpError(pick('리디렉션 횟수가 너무 많습니다.', 'Too many HTTP redirects.'), code='too_many_redirects')

    def get_bytes(self, url: str, *, headers: Mapping[str, str] | None = None, max_bytes: int = MAX_JSON_BYTES,
                  timeout_s: float = DEFAULT_TIMEOUT_S, cancel_event: Any = None) -> HttpResponse:
        return self._request(url, headers=headers, max_bytes=max_bytes, timeout_s=timeout_s,
                             dest_path=None, progress_cb=None, cancel_event=cancel_event)

    def download_file(self, url: str, dest_path: Path, *, headers: Mapping[str, str] | None = None,
                      max_bytes: int = MAX_DOWNLOAD_BYTES, timeout_s: float = 60.0,
                      progress_cb: Callable[[int, int | None], None] | None = None, cancel_event: Any = None) -> HttpResponse:
        return self._request(url, headers=headers, max_bytes=max_bytes, timeout_s=timeout_s,
                             dest_path=Path(dest_path), progress_cb=progress_cb, cancel_event=cancel_event)
