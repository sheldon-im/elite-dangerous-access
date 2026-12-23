"""Deterministic offline unit tests for the portable auto-updater engine."""
from __future__ import annotations

import ast
import ctypes
from dataclasses import replace
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile

from elite_access import i18n, updater, updater_apply, updater_http


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _make_portable_dir(root: Path, version: str = '1.0.0', *, extra_files: dict[str, bytes] | None = None,
                       managed_entries: list[str] | None = None, built_at_utc: str = '2026-01-01T00:00:00Z',
                       git_commit: str = 'abc123', with_pythonw: bool = True, with_python: bool = True,
                       include_content_sha: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'access_gui.py').write_text(f'# gui {version}\n', encoding='utf-8')
    (root / 'src').mkdir(exist_ok=True)
    (root / 'src' / 'mod.py').write_text(f'VERSION = {version!r}\n', encoding='utf-8')
    if with_pythonw or with_python:
        py_dir = root / 'python'
        py_dir.mkdir(exist_ok=True)
        if with_pythonw:
            (py_dir / 'pythonw.exe').write_bytes(b'MZ-pyw')
        if with_python:
            (py_dir / 'python.exe').write_bytes(b'MZ-py')
        sp = py_dir / 'Lib' / 'site-packages'
        sp.mkdir(parents=True, exist_ok=True)
        (sp / 'skip_me.py').write_text('X = 1\n', encoding='utf-8')
    for rel, data in (extra_files or {}).items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    info: dict[str, object] = {
        'name': 'EliteDangerousAccess',
        'version': version,
        'git_commit': git_commit,
        'built_at_utc': built_at_utc,
    }
    if managed_entries is not None:
        info['managed_entries'] = managed_entries
    info_path = root / updater_apply.PORTABLE_BUILD_INFO_NAME
    info_path.write_text(json.dumps(info), encoding='utf-8')
    if include_content_sha:
        info['content_sha256'] = updater_apply.compute_content_sha256(root)
        info_path.write_text(json.dumps(info), encoding='utf-8')
    return root


def _zip_directory(src_dir: Path, *, wrap_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src_dir.rglob('*')):
            if path.is_file():
                rel = path.relative_to(src_dir).as_posix()
                arc = f'{wrap_name}/{rel}' if wrap_name else rel
                zf.write(path, arcname=arc)
    return buf.getvalue()


class _FakeTransport:
    def __init__(self, routes: dict[str, tuple[int, bytes, dict[str, str] | None, bool]]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    def get_bytes(self, url: str, *, headers=None, max_bytes=0, timeout_s=15.0, cancel_event=None):
        self.calls.append(('GET', url))
        if cancel_event is not None and cancel_event.is_set():
            raise updater_http.UpdaterHttpError('cancelled', code='cancelled')
        if url not in self.routes:
            return updater_http.HttpResponse(url=url, status=404, body=b'not found')
        status, body, hdrs, rev_soft = self.routes[url]
        return updater_http.HttpResponse(
            url=url, status=status, headers=dict(hdrs or {}), body=body,
            revocation_soft_failed=rev_soft, sha256=_sha256_bytes(body), bytes_read=len(body),
        )

    def download_file(self, url: str, dest_path: Path, *, headers=None, max_bytes=0, timeout_s=60.0,
                      progress_cb=None, cancel_event=None):
        self.calls.append(('DL', url))
        if cancel_event is not None and cancel_event.is_set():
            raise updater_http.UpdaterHttpError('cancelled', code='cancelled')
        if url not in self.routes:
            raise updater_http.UpdaterHttpError('not found', status_code=404, code='http_404')
        status, body, hdrs, rev_soft = self.routes[url]
        if status != 200:
            raise updater_http.UpdaterHttpError('http err', status_code=status, code=f'http_{status}')
        dest_path.write_bytes(body)
        if progress_cb is not None:
            progress_cb(len(body), len(body))
        return updater_http.HttpResponse(
            url=url, status=status, headers=dict(hdrs or {}), body=b'',
            revocation_soft_failed=rev_soft, sha256=_sha256_bytes(body), bytes_read=len(body),
        )


class _FakeWinHttpDll:
    """In-memory mock for the 12 WinHTTP functions invoked by WinHttpClient."""

    def __init__(self, *, status: int = 200, headers: str = 'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n',
                 chunks: list[bytes] | None = None, fail_auto_proxy: bool = False,
                 fail_tls13: bool = False, send_error: int = 0,
                 send_plan: list[tuple[int, int]] | None = None) -> None:
        self.status = status
        self.raw_headers = headers
        self.chunks = list(chunks or [b'{}'])
        self.fail_auto_proxy = fail_auto_proxy
        self.fail_tls13 = fail_tls13
        self.send_error = send_error
        self.send_plan = list(send_plan) if send_plan is not None else None
        self.send_calls = 0
        self.status_cb = None
        self.callbacks_registered = 0
        self.callbacks_cleared = 0
        self.clear_flags: list[int] = []
        self.options: list[tuple[int, int, int]] = []
        self.closed: list[int] = []
        self.open_access_types: list[int] = []
        self.added_headers: list[str] = []

    def WinHttpOpen(self, ua, access, pname, pbypass, flags):
        self.open_access_types.append(access)
        if self.fail_auto_proxy and access == 4:
            ctypes.set_last_error(87)
            return 0
        return 101

    def WinHttpCloseHandle(self, handle):
        self.closed.append(handle)
        return 1

    def WinHttpSetTimeouts(self, h, r, c, s, rv):
        return 1

    def WinHttpSetOption(self, h, opt, buf, size):
        val = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint32)).contents.value
        self.options.append((h, opt, val))
        if self.fail_tls13 and opt == 84 and (val & 0x2000):
            ctypes.set_last_error(87)
            return 0
        return 1

    def WinHttpConnect(self, s, host, port, res):
        return 202

    def WinHttpOpenRequest(self, c, verb, obj, ver, ref, acc, flags):
        assert flags == 0x00800000
        return 303

    def WinHttpAddRequestHeaders(self, r, hdr, length, mods):
        self.added_headers.append(hdr)
        return 1

    def WinHttpSetStatusCallback(self, r, cb, flags, reserved):
        if not cb:
            self.callbacks_cleared += 1
            self.clear_flags.append(int(flags))
            self.status_cb = None
        else:
            self.callbacks_registered += 1
            self.status_cb = cb
        return None

    def WinHttpSendRequest(self, r, hdr, hlen, opt, olen, tlen, ctx):
        self.send_calls += 1
        err, sec_flags = self.send_error, 0
        if self.send_plan is not None and self.send_plan:
            err, sec_flags = self.send_plan.pop(0)
        if sec_flags and self.status_cb is not None:
            flag_val = ctypes.c_uint32(sec_flags)
            self.status_cb(r, ctx, updater_http.WINHTTP_CALLBACK_STATUS_SECURE_FAILURE,
                           ctypes.cast(ctypes.byref(flag_val), ctypes.c_void_p), 4)
        if err:
            ctypes.set_last_error(err)
            return 0
        return 1

    def WinHttpReceiveResponse(self, r, res):
        return 1

    def WinHttpQueryHeaders(self, r, level, name, buf, buflen, idx):
        length_ptr = ctypes.cast(buflen, ctypes.POINTER(ctypes.c_uint32))
        if level == (19 | 0x20000000):
            ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint32)).contents.value = self.status
            return 1
        encoded = (self.raw_headers + '\x00').encode('utf-16-le')
        if buf is None or length_ptr.contents.value < len(encoded):
            length_ptr.contents.value = len(encoded)
            ctypes.set_last_error(122)
            return 0
        ctypes.memmove(buf, encoded, len(encoded))
        length_ptr.contents.value = len(encoded)
        return 1

    def WinHttpQueryDataAvailable(self, r, avail):
        ctypes.cast(avail, ctypes.POINTER(ctypes.c_uint32)).contents.value = len(self.chunks[0]) if self.chunks else 0
        return 1

    def WinHttpReadData(self, r, buf, to_read, read_now):
        data = self.chunks.pop(0) if self.chunks else b''
        ctypes.memmove(buf, data, len(data))
        ctypes.cast(read_now, ctypes.POINTER(ctypes.c_uint32)).contents.value = len(data)
        return 1


class TestUpdaterHttp(unittest.TestCase):
    def test_validate_github_url_allowlist(self) -> None:
        for host in updater_http.ALLOWED_GITHUB_HOSTS:
            scheme, norm, port, pq = updater_http.validate_github_url(f'https://{host.upper()}.:443/a/b?x=1')
            self.assertEqual((scheme, norm, port, pq), ('https', host, 443, '/a/b?x=1'))
        self.assertEqual(updater_http.validate_github_url('https://github.com'), ('https', 'github.com', 443, '/'))

    def test_validate_github_url_rejects_unsafe(self) -> None:
        bad = [
            '', 'http://github.com/a', 'ftp://github.com/a', 'file:///C:/Windows/win.ini',
            'https://evil.example/a', 'https://api.github.com.evil.example/a',
            'https://user:pass@github.com/a', 'https://github.com:8443/a',
            'https://github.com:80/a', 'https://github.com/a\r\nX: 1', 'https://github.com/\x00',
        ]
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(updater_http.UpdaterHostNotAllowedError):
                    updater_http.validate_github_url(url)

    def test_resolve_redirect_url(self) -> None:
        base = 'https://github.com/sheldon-im/elite-dangerous-access/releases/download/v1.0.0/a.zip'
        self.assertEqual(
            updater_http.resolve_redirect_url(base, 'https://objects.githubusercontent.com/blob/1'),
            'https://objects.githubusercontent.com/blob/1',
        )
        self.assertEqual(
            updater_http.resolve_redirect_url(base, '/other/path'),
            'https://github.com/other/path',
        )
        for bad in ('', '   ', 'http://github.com/x', 'https://evil.example/x'):
            with self.assertRaises(updater_http.UpdaterHostNotAllowedError):
                updater_http.resolve_redirect_url(base, bad)

    def test_revocation_soft_fail_retries_once(self) -> None:
        client = updater_http.WinHttpClient()
        calls: list[bool] = []

        def fake_send(url, *, check_revocation, **kw):
            calls.append(check_revocation)
            if check_revocation:
                raise updater_http.UpdaterHttpError('rev offline', win32_error=12057)
            return updater_http.HttpResponse(url=url, status=200, body=b'ok')

        with mock.patch.object(client, '_send_once', side_effect=fake_send):
            resp = client.get_bytes('https://api.github.com/test')
        self.assertEqual(calls, [True, False])
        self.assertTrue(resp.revocation_soft_failed)
        self.assertEqual(resp.body, b'ok')

        calls2: list[bool] = []

        def always_12057(url, *, check_revocation, **kw):
            calls2.append(check_revocation)
            raise updater_http.UpdaterHttpError('rev offline', win32_error=12057)

        with mock.patch.object(client, '_send_once', side_effect=always_12057):
            with self.assertRaises(updater_http.UpdaterHttpError):
                client.get_bytes('https://api.github.com/test')
        self.assertEqual(calls2, [True, False])

    def test_hard_cert_errors_never_retry(self) -> None:
        client = updater_http.WinHttpClient()
        for code in updater_http.HARD_FAIL_CERT_ERRORS:
            calls: list[bool] = []

            def fake_send(url, *, check_revocation, _code=code, **kw):
                calls.append(check_revocation)
                updater_http._raise_winhttp_error(_code, 'WinHttpSendRequest')

            with mock.patch.object(client, '_send_once', side_effect=fake_send):
                with self.assertRaises(updater_http.UpdaterCertificateError) as ctx:
                    client.get_bytes('https://api.github.com/test')
            self.assertEqual(calls, [True])
            self.assertEqual(ctx.exception.win32_error, code)

    def test_redirects_strip_headers_and_limit(self) -> None:
        client = updater_http.WinHttpClient()
        seen_headers: list[tuple[str, dict[str, str]]] = []

        def fake_send(url, *, headers, **kw):
            seen_headers.append((url, dict(headers)))
            if url.endswith('/step1'):
                return updater_http.HttpResponse(url=url, status=302, headers={'location': '/step2'}, revocation_soft_failed=True)
            if url.endswith('/step2'):
                return updater_http.HttpResponse(url=url, status=302, headers={'location': 'https://objects.githubusercontent.com/final'})
            return updater_http.HttpResponse(url=url, status=200, body=b'done')

        with mock.patch.object(client, '_send_once', side_effect=fake_send):
            resp = client.get_bytes('https://api.github.com/step1',
                                    headers={'Authorization': 'secret', 'X-GitHub-Api-Version': '2022-11-28', 'Accept': '*/*'})
        self.assertTrue(resp.revocation_soft_failed)
        self.assertIn('Authorization', seen_headers[1][1])
        self.assertNotIn('Authorization', seen_headers[2][1])
        self.assertNotIn('X-GitHub-Api-Version', seen_headers[2][1])
        self.assertEqual(seen_headers[2][1]['Accept'], '*/*')

        loop = lambda url, **kw: updater_http.HttpResponse(url=url, status=302, headers={'location': url})
        with mock.patch.object(client, '_send_once', side_effect=loop):
            with self.assertRaises(updater_http.UpdaterHttpError) as ctx:
                client.get_bytes('https://api.github.com/loop')
        self.assertEqual(ctx.exception.code, 'too_many_redirects')

    def test_fake_winhttp_dll_options_fallbacks_and_streaming(self) -> None:
        payload = b'hello-world-chunked'
        dll = _FakeWinHttpDll(
            headers=f'HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n',
            chunks=[payload[:6], payload[6:]], fail_auto_proxy=True, fail_tls13=True,
        )
        client = updater_http.WinHttpClient(dll=dll)
        progress: list[tuple[int, int | None]] = []
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / 'out.bin'
            resp = client.download_file('https://github.com/a', dest, headers={'Accept': '*/*'}, progress_cb=lambda d, t: progress.append((d, t)))
            self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual(resp.sha256, _sha256_bytes(payload))
        self.assertEqual(progress, [(6, len(payload)), (len(payload), len(payload))])
        self.assertEqual(dll.open_access_types, [4, 0])
        self.assertIn((101, 84, 0x0800 | 0x2000), dll.options)
        self.assertIn((101, 84, 0x0800), dll.options)
        self.assertIn((303, 31, 0), dll.options)  # SECURITY_FLAGS strictly 0
        self.assertIn((303, 63, 2), dll.options)  # DISABLE_REDIRECTS
        self.assertIn((303, 79, 1), dll.options)  # ENABLE_SSL_REVOCATION
        self.assertEqual(dll.closed, [303, 202, 101])

    def test_download_overflow_cancel_and_header_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / 'part.bin'
            dll = _FakeWinHttpDll(headers='HTTP/1.1 200 OK\r\n\r\n', chunks=[b'12345', b'67890'])
            with self.assertRaises(updater_http.UpdaterHttpError) as ctx:
                updater_http.WinHttpClient(dll=dll).download_file('https://github.com/a', dest, max_bytes=8)
            self.assertEqual(ctx.exception.code, 'size_limit')
            self.assertFalse(dest.exists())

            ev = threading.Event()
            dll2 = _FakeWinHttpDll(headers='HTTP/1.1 200 OK\r\n\r\n', chunks=[b'1234', b'5678'])
            with self.assertRaises(updater_http.UpdaterHttpError) as ctx2:
                updater_http.WinHttpClient(dll=dll2).download_file('https://github.com/a', dest, progress_cb=lambda d, t: ev.set(), cancel_event=ev)
            self.assertEqual(ctx2.exception.code, 'cancelled')
            self.assertFalse(dest.exists())

            dll3 = _FakeWinHttpDll()
            with self.assertRaises(updater_http.UpdaterHttpError) as ctx3:
                updater_http.WinHttpClient(dll=dll3).get_bytes('https://github.com/a', headers={'X-Bad': 'a\r\nb'})
            self.assertEqual(ctx3.exception.code, 'invalid_header')

            dll4 = _FakeWinHttpDll(status=404, headers='HTTP/1.1 404 Not Found\r\n\r\n')
            with self.assertRaises(updater_http.UpdaterHttpError) as ctx4:
                updater_http.WinHttpClient(dll=dll4).download_file('https://github.com/missing', dest)
            self.assertEqual(ctx4.exception.status_code, 404)
            self.assertFalse(dest.exists())

    def test_winhttp_12175_status_callback_revocation_handling(self) -> None:
        # 12175 with ONLY CERT_REV_FAILED (0x1) retries once without revocation and keeps SECURITY_FLAGS=0.
        dll = _FakeWinHttpDll(chunks=[b'ok'], send_plan=[(12175, 0x00000001), (0, 0)])
        resp = updater_http.WinHttpClient(dll=dll).get_bytes('https://api.github.com/test')
        self.assertEqual(resp.body, b'ok')
        self.assertTrue(resp.revocation_soft_failed)
        self.assertEqual(dll.send_calls, 2)
        self.assertEqual(dll.callbacks_registered, 2)
        self.assertEqual(dll.callbacks_cleared, 2)
        self.assertEqual(dll.clear_flags, [0xFFFFFFFF, 0xFFFFFFFF])
        self.assertEqual(dll.options.count((303, 31, 0)), 2)
        self.assertEqual(dll.options.count((303, 79, 1)), 1)

        # 12175 with CERT_REV_FAILED on both attempts retries only once then fails.
        dll_both = _FakeWinHttpDll(send_plan=[(12175, 0x00000001), (12175, 0x00000001)])
        with self.assertRaises(updater_http.UpdaterHttpError) as ctx_both:
            updater_http.WinHttpClient(dll=dll_both).get_bytes('https://api.github.com/test')
        self.assertEqual(dll_both.send_calls, 2)
        self.assertIsInstance(ctx_both.exception, updater_http.UpdaterCertificateError)

        # 12175 with revoked, combined flags, or 0 flags MUST hard-fail without retry.
        for flags, expect_revoked in ((0x00000004, True), (0x00000005, True), (0x00000009, False), (0, False)):
            for lang, kw_rev in (('ko', '폐기'), ('en', 'revoked')):
                with self.subTest(flags=flags, lang=lang), i18n.use_language(lang):
                    dll_bad = _FakeWinHttpDll(send_plan=[(12175, flags), (0, 0)])
                    with self.assertRaises(updater_http.UpdaterCertificateError) as ctx:
                        updater_http.WinHttpClient(dll=dll_bad).get_bytes('https://api.github.com/test')
                    self.assertEqual(dll_bad.send_calls, 1)
                    self.assertEqual(ctx.exception.win32_error, 12175)
                    self.assertEqual(dll_bad.callbacks_cleared, 1)
                    if expect_revoked:
                        self.assertIn(kw_rev, str(ctx.exception).lower())
                    else:
                        self.assertNotIn(kw_rev, str(ctx.exception).lower())

    @unittest.skipUnless(os.name == 'nt', 'Windows-only WinHTTP DLL check')
    def test_real_winhttp_dll_binds_offline(self) -> None:
        dll = updater_http._bind_winhttp()
        self.assertIsNotNone(dll.WinHttpOpen.argtypes)
        self.assertIsNotNone(dll.WinHttpReadData.restype)
        self.assertIsNotNone(dll.WinHttpSetStatusCallback.argtypes)
        session = dll.WinHttpOpen(updater_http.USER_AGENT, 0, None, None, 0)
        self.assertTrue(session)
        try:
            cb = updater_http._STATUS_CALLBACK_TYPE(lambda *_a: None)
            prev = dll.WinHttpSetStatusCallback(session, cb, updater_http.WINHTTP_CALLBACK_STATUS_SECURE_FAILURE, 0)
            self.assertNotEqual(prev, updater_http._INVALID_STATUS_CALLBACK)
            clear_prev = dll.WinHttpSetStatusCallback(
                session, updater_http._NULL_STATUS_CALLBACK, updater_http.WINHTTP_CALLBACK_FLAG_ALL_NOTIFICATIONS, 0,
            )
            self.assertNotEqual(clear_prev, updater_http._INVALID_STATUS_CALLBACK)
        finally:
            dll.WinHttpCloseHandle(session)


class TestUpdaterApply(unittest.TestCase):
    def test_standalone_no_elite_access_imports(self) -> None:
        src_path = Path(updater_apply.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith('elite_access'), alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, 'relative import disallowed in updater_apply.py')
                self.assertFalse((node.module or '').startswith('elite_access'), node.module)

    def test_is_hex_sha256(self) -> None:
        self.assertTrue(updater_apply.is_hex_sha256('a' * 64))
        self.assertTrue(updater_apply.is_hex_sha256('0123456789ABCDEF' * 4))
        for bad in (None, '', 'a' * 63, 'a' * 65, 'g' * 64, 123):
            self.assertFalse(updater_apply.is_hex_sha256(bad))  # type: ignore[arg-type]

    def test_compute_content_sha256_deterministic_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            r1 = Path(td) / 'r1'
            r1.mkdir()
            (r1 / 'PORTABLE-BUILD-INFO.json').write_text('{"v":1}', encoding='utf-8')
            (r1 / 'a.txt').write_bytes(b'alpha')
            (r1 / '가.txt').write_bytes(b'hangul')
            (r1 / 'x.pyc').write_bytes(b'junk')
            (r1 / 'x.pyo').write_bytes(b'junk2')
            (r1 / '__pycache__').mkdir()
            (r1 / '__pycache__' / 'a.cpython-311.pyc').write_bytes(b'cache')
            (r1 / '.pytest_cache').mkdir()
            (r1 / '.pytest_cache' / 'v').write_bytes(b'p')
            h1 = updater_apply.compute_content_sha256(r1)

            # Changing excluded files does not change hash
            (r1 / 'PORTABLE-BUILD-INFO.json').write_text('{"v":999}', encoding='utf-8')
            (r1 / 'x.pyc').write_bytes(b'different')
            self.assertEqual(updater_apply.compute_content_sha256(r1), h1)

            # Changing included file changes hash
            (r1 / 'a.txt').write_bytes(b'beta')
            self.assertNotEqual(updater_apply.compute_content_sha256(r1), h1)

            # Symlink rejected
            with mock.patch.object(updater_apply, '_is_link_or_junction', side_effect=lambda p: p.name == 'a.txt'):
                with self.assertRaises(ValueError):
                    updater_apply.compute_content_sha256(r1)

    def test_is_valid_target_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = _make_portable_dir(Path(td) / 'ok')
            self.assertTrue(updater_apply.is_valid_target_dir(tdir))
            self.assertFalse(updater_apply.is_valid_target_dir(Path(td) / 'missing'))
            self.assertFalse(updater_apply.is_valid_target_dir(Path(tdir.anchor)))
            git_dir = _make_portable_dir(Path(td) / 'git')
            (git_dir / '.git').mkdir()
            self.assertFalse(updater_apply.is_valid_target_dir(git_dir))
            no_info = _make_portable_dir(Path(td) / 'noinfo')
            (no_info / updater_apply.PORTABLE_BUILD_INFO_NAME).unlink()
            self.assertFalse(updater_apply.is_valid_target_dir(no_info))
            with mock.patch.object(updater_apply, '_is_link_or_junction', return_value=True):
                self.assertFalse(updater_apply.is_valid_target_dir(tdir))
            if os.name == 'nt':
                self.assertFalse(updater_apply.is_valid_target_dir(Path(os.environ.get('SystemRoot', r'C:\Windows'))))

    def test_wait_for_pid_exit(self) -> None:
        self.assertTrue(updater_apply.wait_for_pid_exit(0, 0.1))
        self.assertTrue(updater_apply.wait_for_pid_exit(-5, 0.1))
        self.assertTrue(updater_apply.wait_for_pid_exit(os.getpid(), 0.1))
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], stdin=subprocess.DEVNULL)
        try:
            self.assertFalse(updater_apply.wait_for_pid_exit(proc.pid, 0.05))
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        self.assertTrue(updater_apply.wait_for_pid_exit(proc.pid, 1.0))

    def test_apply_staged_update_success_and_elevated_toctou_copy(self) -> None:
        for elevated in (False, True):
            with self.subTest(elevated=elevated), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                target = _make_portable_dir(
                    root / 'target', '1.0.0',
                    extra_files={'obsolete.txt': b'old', 'runtime/user.json': b'{"keep":true}'},
                    managed_entries=['access_gui.py', 'src', 'python', 'obsolete.txt', 'PORTABLE-BUILD-INFO.json'],
                )
                source = _make_portable_dir(
                    root / 'source', '1.1.0',
                    extra_files={'added.txt': b'new'},
                    managed_entries=['access_gui.py', 'src', 'python', 'added.txt', 'PORTABLE-BUILD-INFO.json'],
                )
                expected = updater_apply.compute_content_sha256(source)
                done = root / 'done.json'
                receipt = {'tag': 'v1.1.0', 'version': '1.1.0', 'zip_sha256': 'b' * 64, 'is_hotfix': False}
                res = updater_apply.apply_staged_update(
                    target=target, source=source, expected_content_sha256=expected,
                    receipt=receipt, elevated_toctou_copy=elevated, done_file=done, staging_root=root / 'stage',
                )
                self.assertTrue(res['ok'], res)
                self.assertEqual((target / 'src' / 'mod.py').read_text(encoding='utf-8'), "VERSION = '1.1.0'\n")
                self.assertEqual((target / 'added.txt').read_bytes(), b'new')
                self.assertFalse((target / 'obsolete.txt').exists())
                self.assertEqual((target / 'runtime' / 'user.json').read_bytes(), b'{"keep":true}')
                saved_receipt = json.loads((target / updater_apply.INSTALLED_RECEIPT_REL).read_text(encoding='utf-8'))
                self.assertEqual(saved_receipt['version'], '1.1.0')
                self.assertFalse(any(p.name.startswith(updater_apply.BACKUP_PREFIX) for p in target.iterdir()))
                self.assertFalse(any(p.name.startswith(updater_apply.STAGE_PREFIX) for p in target.iterdir()))
                done_data = json.loads(done.read_text(encoding='utf-8'))
                self.assertTrue(done_data['ok'])
                self.assertEqual(done_data['content_sha256'], expected)

    def test_apply_mismatch_timeout_and_unsafe_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _make_portable_dir(root / 'target', '1.0.0')
            source = _make_portable_dir(root / 'source', '1.1.0')
            done = root / 'done.json'
            res = updater_apply.apply_staged_update(
                target=target, source=source, expected_content_sha256='0' * 64,
                elevated_toctou_copy=True, done_file=done,
            )
            self.assertFalse(res['ok'])
            self.assertEqual(res['error'], 'staged_content_sha256_mismatch')
            self.assertEqual((target / 'src' / 'mod.py').read_text(encoding='utf-8'), "VERSION = '1.0.0'\n")
            self.assertFalse(any(p.name.startswith(updater_apply.STAGE_PREFIX) for p in target.iterdir()))

            expected = updater_apply.compute_content_sha256(source)
            with mock.patch.object(updater_apply, 'wait_for_pid_exit', return_value=False):
                res_to = updater_apply.apply_staged_update(
                    target=target, source=source, expected_content_sha256=expected, wait_pid=99999, done_file=done,
                )
            self.assertEqual(res_to['error'], 'timeout waiting for launcher exit')

            (source / 'runtime').mkdir()
            (source / 'runtime' / 'evil.txt').write_bytes(b'x')
            res_bad = updater_apply.apply_staged_update(
                target=target, source=source, expected_content_sha256=updater_apply.compute_content_sha256(source),
            )
            self.assertFalse(res_bad['ok'])
            self.assertIn('unsafe_payload_entry:runtime', res_bad['error'])

    def test_apply_retries_transient_lock_and_rolls_back_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _make_portable_dir(root / 'target', '1.0.0', extra_files={'runtime/keep.txt': b'ok'})
            source = _make_portable_dir(root / 'source', '1.1.0', extra_files={'z_fail.txt': b'boom'})
            expected = updater_apply.compute_content_sha256(source)
            real_replace = os.replace
            attempts = {'n': 0}

            def flaky_replace(src, dst):
                attempts['n'] += 1
                if attempts['n'] <= 2:
                    raise PermissionError('transient AV lock')
                return real_replace(src, dst)

            with mock.patch.object(updater_apply.os, 'replace', side_effect=flaky_replace), \
                 mock.patch.object(updater_apply.time, 'sleep', return_value=None):
                res = updater_apply.apply_staged_update(target=target, source=source, expected_content_sha256=expected)
            self.assertTrue(res['ok'], res)
            self.assertGreaterEqual(attempts['n'], 3)

            # Rollback when moving z_fail.txt into target fails permanently
            source2 = _make_portable_dir(root / 'source2', '1.2.0', extra_files={'z_fail.txt': b'boom2'})
            expected2 = updater_apply.compute_content_sha256(source2)

            def fail_on_z(src, dst):
                if Path(src) == source2 / 'z_fail.txt' and Path(dst) == target / 'z_fail.txt':
                    raise OSError('disk error')
                return real_replace(src, dst)

            done = root / 'rb.json'
            with mock.patch.object(updater_apply.os, 'replace', side_effect=fail_on_z):
                res_rb = updater_apply.apply_staged_update(
                    target=target, source=source2, expected_content_sha256=expected2,
                    lock_retry_timeout_s=0.05, done_file=done,
                )
            self.assertFalse(res_rb['ok'])
            self.assertTrue(res_rb['rolled_back'], res_rb)
            self.assertEqual((target / 'src' / 'mod.py').read_text(encoding='utf-8'), "VERSION = '1.1.0'\n")
            self.assertEqual((target / 'z_fail.txt').read_bytes(), b'boom')
            self.assertEqual((target / 'runtime' / 'keep.txt').read_bytes(), b'ok')
            self.assertFalse(any(p.name.startswith(updater_apply.BACKUP_PREFIX) for p in target.iterdir()))

            # Rollback itself failing sets rolled_back=False and attaches rollback detail
            source3 = _make_portable_dir(root / 'source3', '1.3.0', extra_files={'z_fail.txt': b'boom3'})
            expected3 = updater_apply.compute_content_sha256(source3)

            def fail_swap_and_restore(src, dst):
                if Path(src).name == 'z_fail.txt' and Path(dst).parent == target:
                    raise OSError('io failure')
                return real_replace(src, dst)

            with mock.patch.object(updater_apply.os, 'replace', side_effect=fail_swap_and_restore):
                res_rb_fail = updater_apply.apply_staged_update(
                    target=target, source=source3, expected_content_sha256=expected3, lock_retry_timeout_s=0.05,
                )
            self.assertFalse(res_rb_fail['ok'])
            self.assertFalse(res_rb_fail['rolled_back'])
            self.assertIn('rollback errors', res_rb_fail['error'])

            # Rollback removal retries transient PermissionError locks and restores cleanly
            source4 = _make_portable_dir(root / 'source4', '1.4.0', extra_files={'z_fail.txt': b'boom4'})
            expected4 = updater_apply.compute_content_sha256(source4)
            real_remove = updater_apply._remove_path
            rm_attempts = {'n': 0}

            def flaky_remove(path: Path) -> None:
                if Path(path) == target / 'src':
                    rm_attempts['n'] += 1
                    if rm_attempts['n'] < 3:
                        raise PermissionError('av lock')
                return real_remove(path)

            def fail_on_z4(src, dst):
                if Path(src) == source4 / 'z_fail.txt' and Path(dst) == target / 'z_fail.txt':
                    raise OSError('disk error')
                return real_replace(src, dst)

            with mock.patch.object(updater_apply.os, 'replace', side_effect=fail_on_z4), \
                 mock.patch.object(updater_apply, '_remove_path', side_effect=flaky_remove), \
                 mock.patch.object(updater_apply.time, 'sleep', return_value=None):
                res_rb_retry = updater_apply.apply_staged_update(
                    target=target, source=source4, expected_content_sha256=expected4, lock_retry_timeout_s=5.0,
                )
            self.assertFalse(res_rb_retry['ok'])
            self.assertTrue(res_rb_retry['rolled_back'], res_rb_retry)
            self.assertGreaterEqual(rm_attempts['n'], 3)
            self.assertEqual((target / 'src' / 'mod.py').read_text(encoding='utf-8'), "VERSION = '1.1.0'\n")

    def test_exdev_nondestructive_retry_and_cross_volume_staging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / 'src_pkg'
            src_dir.mkdir()
            (src_dir / 'a.txt').write_text('alpha', encoding='utf-8')
            (src_dir / 'b.txt').write_text('beta', encoding='utf-8')
            dst_dir = root / 'dst_pkg'

            real_copytree = updater_apply.shutil.copytree
            attempts = {'n': 0}

            def flaky_copytree(s, d, *a, **kw):
                attempts['n'] += 1
                if attempts['n'] == 1:
                    Path(d).mkdir(parents=True, exist_ok=True)
                    (Path(d) / 'a.txt').write_text('partial', encoding='utf-8')
                    raise PermissionError('transient lock on b.txt')
                return real_copytree(s, d, *a, **kw)

            def raise_exdev(s, d):
                raise OSError(errno.EXDEV, 'Invalid cross-device link')

            with mock.patch.object(updater_apply.os, 'replace', side_effect=raise_exdev), \
                 mock.patch.object(updater_apply.shutil, 'copytree', side_effect=flaky_copytree), \
                 mock.patch.object(updater_apply.time, 'sleep', return_value=None):
                updater_apply._move_with_retry(src_dir, dst_dir, time.monotonic() + 5.0)
            self.assertEqual(attempts['n'], 2)
            self.assertEqual((dst_dir / 'a.txt').read_text(encoding='utf-8'), 'alpha')
            self.assertEqual((dst_dir / 'b.txt').read_text(encoding='utf-8'), 'beta')
            # Source directory remains completely intact for safe retries.
            self.assertEqual((src_dir / 'a.txt').read_text(encoding='utf-8'), 'alpha')
            self.assertEqual((src_dir / 'b.txt').read_text(encoding='utf-8'), 'beta')

            # Cross-volume apply stages locally inside target so source stays untouched,
            # and cleans up leftover stale backup/stage dirs on success.
            target = _make_portable_dir(root / 'target_xv', '1.0.0')
            (target / f'{updater_apply.BACKUP_PREFIX}stale1').mkdir()
            (target / f'{updater_apply.STAGE_PREFIX}stale2').mkdir()
            (target / 'user_keep').mkdir()
            source = _make_portable_dir(root / 'source_xv', '1.1.0')
            expected = updater_apply.compute_content_sha256(source)
            with mock.patch.object(updater_apply, '_same_volume', return_value=False):
                res = updater_apply.apply_staged_update(
                    target=target, source=source, expected_content_sha256=expected, elevated_toctou_copy=False,
                )
            self.assertTrue(res['ok'], res)
            self.assertEqual((target / 'src' / 'mod.py').read_text(encoding='utf-8'), "VERSION = '1.1.0'\n")
            self.assertTrue((source / 'src' / 'mod.py').is_file())
            self.assertFalse(any(p.name.startswith((updater_apply.STAGE_PREFIX, updater_apply.BACKUP_PREFIX)) for p in target.iterdir()))
            self.assertTrue((target / 'user_keep').is_dir())

    def test_wait_and_relaunch_and_standalone_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _make_portable_dir(root / 'target', '1.0.0')
            done = root / 'done.json'
            done.write_text('{"ok": true}', encoding='utf-8')
            launched: list[tuple[list[str], dict[str, object]]] = []
            rc = updater_apply.wait_and_relaunch(
                target=target, done_file=done, wait_pid=4242, install_root=r'C:\Game',
                launch_fn=lambda cmd, **kw: launched.append((cmd, kw)),
            )
            self.assertEqual(rc, 0)
            cmd, kw = launched[0]
            self.assertTrue(cmd[0].endswith('pythonw.exe'))
            self.assertIn('--wait-pid', cmd)
            self.assertEqual(cmd[cmd.index('--wait-pid') + 1], '4242')
            self.assertIn('--update-result-file', cmd)
            self.assertIn('--install-root', cmd)
            self.assertEqual(kw['env']['PYTHONPATH'], '')  # type: ignore[index]
            self.assertNotIn('VIRTUAL_ENV', kw['env'])  # type: ignore[operator]

            # main(--wait-relaunch) and early-failing main(--apply) both forward --wait-pid
            popen_cmds: list[list[str]] = []
            with mock.patch.object(updater_apply.subprocess, 'Popen', side_effect=lambda c, **k: popen_cmds.append(list(c))):
                rc_wr = updater_apply.main([
                    '--wait-relaunch', '--target', str(target), '--done-file', str(done), '--wait-pid', '5151',
                ])
                self.assertEqual(rc_wr, 0)
                self.assertEqual(popen_cmds[-1][popen_cmds[-1].index('--wait-pid') + 1], '5151')

                bad_target = root / 'not-a-target'
                bad_target.mkdir()
                rc_early = updater_apply.main([
                    '--apply', '--target', str(bad_target), '--source', str(root / 'missing'),
                    '--wait-pid', '6161', '--done-file', str(root / 'early.json'),
                ])
                self.assertEqual(rc_early, 1)
                self.assertEqual(popen_cmds[-1][popen_cmds[-1].index('--wait-pid') + 1], '6161')

            # Timeout synthesizes done file
            done_to = root / 'timeout.json'
            updater_apply.wait_and_relaunch(
                target=target, done_file=done_to, staging_root=root / 'eda-update-x',
                timeout_s=0.0, launch_fn=lambda cmd, **kw: None,
            )
            self.assertEqual(json.loads(done_to.read_text(encoding='utf-8'))['error'], 'timeout_waiting_for_update_result')

            # Elevated PID exits without done_file -> waits extra 2s then synthesizes failure
            done_ex = root / 'exited.json'
            clock = {'t': 100.0}

            def fake_sleep(dt: float) -> None:
                clock['t'] += dt

            with mock.patch.object(updater_apply.time, 'monotonic', side_effect=lambda: clock['t']), \
                 mock.patch.object(updater_apply.time, 'sleep', side_effect=fake_sleep), \
                 mock.patch.object(updater_apply, '_is_pid_access_denied', return_value=False), \
                 mock.patch.object(updater_apply, 'wait_for_pid_exit', return_value=True):
                updater_apply.wait_and_relaunch(
                    target=target, done_file=done_ex, elevated_pid=88888, timeout_s=60.0,
                    launch_fn=lambda cmd, **kw: None,
                )
            self.assertEqual(json.loads(done_ex.read_text(encoding='utf-8'))['error'], 'elevated_applier_exited_without_result')
            self.assertGreaterEqual(clock['t'], 102.0)

            # High-IL ERROR_ACCESS_DENIED does not trigger premature 2s abort
            done_hi = root / 'high_il.json'
            ticks = {'n': 0}

            def delayed_done(dt: float) -> None:
                ticks['n'] += 1
                if ticks['n'] == 2:
                    done_hi.write_text('{"ok": true}', encoding='utf-8')

            with mock.patch.object(updater_apply, '_is_pid_access_denied', return_value=True), \
                 mock.patch.object(updater_apply.time, 'sleep', side_effect=delayed_done):
                updater_apply.wait_and_relaunch(
                    target=target, done_file=done_hi, elevated_pid=77777, timeout_s=10.0,
                    launch_fn=lambda cmd, **kw: None,
                )
            self.assertTrue(json.loads(done_hi.read_text(encoding='utf-8'))['ok'])

            # Standalone subprocess run in isolated mode (-I -X utf8) ignores poisoned PYTHONPATH
            source = _make_portable_dir(root / 'source', '1.0.1')
            expected = updater_apply.compute_content_sha256(source)
            cli_done = root / 'cli-done.json'
            poison = root / 'poison'
            poison.mkdir()
            (poison / 'json.py').write_text("raise RuntimeError('PYTHONPATH hijack')\n", encoding='utf-8')
            env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
            env['PYTHONPATH'] = str(poison)
            proc = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', str(Path(updater_apply.__file__).resolve()), '--apply', '--no-relaunch',
                 '--target', str(target), '--source', str(source),
                 '--expected-content-sha256', expected, '--done-file', str(cli_done)],
                env=env, cwd=str(root), capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(cli_done.read_text(encoding='utf-8'))['ok'])

            # main() relaunches even on mismatch failure when --no-relaunch is omitted
            relaunch_calls: list[Path] = []
            fail_done = root / 'fail-done.json'
            source_bad = _make_portable_dir(root / 'source-bad', '1.0.2')
            with mock.patch.object(updater_apply, '_relaunch_launcher', side_effect=lambda t, *a, **kw: relaunch_calls.append(t)):
                rc_fail = updater_apply.main([
                    '--apply', '--target', str(target), '--source', str(source_bad),
                    '--expected-content-sha256', '0' * 64, '--done-file', str(fail_done),
                ])
            self.assertEqual(rc_fail, 1)
            self.assertEqual(relaunch_calls, [target])
            self.assertEqual(json.loads(fail_done.read_text(encoding='utf-8'))['error'], 'staged_content_sha256_mismatch')


class TestUpdaterCore(unittest.TestCase):
    def test_semver_ordering(self) -> None:
        ordered = [
            '1.0.0-alpha', '1.0.0-alpha.1', '1.0.0-alpha.beta', '1.0.0-beta',
            'v1.0.0-beta.2', '1.0.0-beta.11', '1.0.0-rc.1', '1.0.0', 'v1.0.1', '1.1.0', '2.0.0',
        ]
        for a, b in zip(ordered, ordered[1:]):
            self.assertEqual(updater.compare_semver(a, b), -1, (a, b))
            self.assertEqual(updater.compare_semver(b, a), 1, (b, a))
            self.assertEqual(updater.compare_semver(a, a), 0)
        for bad in ('', '1.0', '1.0.0-', '1.0.0-alpha..1', 'abc', 'vv1.0.0'):
            with self.assertRaises(ValueError):
                updater.parse_semver(bad)

    def test_read_installed_build_and_receipt_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port = _make_portable_dir(root / 'port', '1.0.0')
            (port / 'runtime').mkdir()
            (port / 'runtime' / 'installed-release.json').write_text(json.dumps({
                'tag': 'v1.0.0', 'zip_sha256': 'a' * 64, 'content_sha256': 'b' * 64, 'built_at_utc': '2026-01-02T00:00:00Z',
            }), encoding='utf-8')
            inst = updater.read_installed_build(port)
            self.assertTrue(inst.is_portable)
            self.assertFalse(inst.is_git_checkout)
            self.assertEqual(inst.zip_sha256, 'a' * 64)
            self.assertEqual(inst.content_sha256, 'b' * 64)
            self.assertEqual(inst.receipt_tag, 'v1.0.0')

            # Mismatched tag receipt is NOT merged
            (port / 'runtime' / 'installed-release.json').write_text(json.dumps({
                'tag': 'v0.9.0', 'zip_sha256': 'f' * 64,
            }), encoding='utf-8')
            inst2 = updater.read_installed_build(port)
            self.assertIsNone(inst2.zip_sha256)
            self.assertIsNone(inst2.receipt_tag)

            # Same-tag receipt with conflicting content_sha256 (manual overlay) is NOT merged
            port_ov = _make_portable_dir(root / 'port_ov', '1.0.0', include_content_sha=True)
            real_csha = json.loads((port_ov / updater_apply.PORTABLE_BUILD_INFO_NAME).read_text(encoding='utf-8'))['content_sha256']
            (port_ov / 'runtime').mkdir()
            (port_ov / 'runtime' / 'installed-release.json').write_text(json.dumps({
                'tag': 'v1.0.0', 'zip_sha256': 'e' * 64, 'content_sha256': '0' * 64,
            }), encoding='utf-8')
            inst_ov = updater.read_installed_build(port_ov)
            self.assertEqual(inst_ov.content_sha256, real_csha)
            self.assertIsNone(inst_ov.zip_sha256)
            self.assertIsNone(inst_ov.receipt_tag)

            # Dev git checkout falls back to pyproject.toml
            dev = root / 'dev'
            dev.mkdir()
            (dev / '.git').mkdir()
            (dev / 'pyproject.toml').write_text('[project]\nversion = "2.3.4-beta.1"\n', encoding='utf-8')
            inst_dev = updater.read_installed_build(dev)
            self.assertFalse(inst_dev.is_portable)
            self.assertTrue(inst_dev.is_git_checkout)
            self.assertEqual(inst_dev.version, '2.3.4-beta.1')

    def test_parse_sha256sums_and_github_release(self) -> None:
        h1, h2 = 'A' * 64, '1' * 64
        parsed = updater.parse_sha256sums(f'# comment\n{h1} *dist/foo.zip\n\n{h2}  bar.zip\nbad line\n')
        self.assertEqual(parsed, {'foo.zip': 'a' * 64, 'bar.zip': '1' * 64})

        payload = {
            'tag_name': 'v1.1.0', 'name': 'Release 1.1.0', 'body': 'notes',
            'html_url': 'https://github.com/sheldon-im/elite-dangerous-access/releases/tag/v1.1.0',
            'published_at': '2026-02-01T00:00:00Z', 'draft': False, 'prerelease': False,
            'assets': [
                {'name': 'EliteDangerousAccess-v1.1.0-win64-portable.zip',
                 'browser_download_url': 'https://github.com/sheldon-im/elite-dangerous-access/releases/download/v1.1.0/EliteDangerousAccess-v1.1.0-win64-portable.zip',
                 'size': 123, 'digest': f'sha256:{h1}', 'updated_at': '2026-02-01T01:00:00Z'},
                {'name': 'SHA256SUMS.txt',
                 'browser_download_url': 'https://github.com/sheldon-im/elite-dangerous-access/releases/download/v1.1.0/SHA256SUMS.txt'},
                {'name': 'RELEASE-MANIFEST.json',
                 'browser_download_url': 'https://github.com/sheldon-im/elite-dangerous-access/releases/download/v1.1.0/RELEASE-MANIFEST.json'},
            ],
        }
        rel = updater.parse_github_release(payload)
        self.assertEqual(rel.name, 'Release 1.1.0')
        self.assertEqual(rel.api_zip_sha256, 'a' * 64)
        for bad_patch in ({'draft': True}, {'prerelease': True}, {'assets': []}):
            with self.assertRaises(updater.UpdateError):
                updater.parse_github_release(payload | bad_patch)

    def test_decide_update_all_branches(self) -> None:
        base_inst = updater.InstalledBuild(
            '1.0.0', 'v1.0.0', 'git1', '2026-01-02T00:00:00Z', 'c' * 64, 'z' * 64, None, None, (), True, False,
        )
        base_rem = updater.RemoteRelease(
            'v1.0.0', '1.0.0', 'v1.0.0', '', '', '2026-01-03T00:00:00Z', 'a.zip', 'https://github.com/a.zip', 10,
            '2026-01-03T00:00:00Z', 'z' * 64, None, None, 'z' * 64, 'c' * 64, '2026-01-03T00:00:00Z', 'git1', None, True,
        )
        self.assertEqual(updater.decide_update(base_inst, replace(base_rem, version='1.0.1')), ('update_available', 'newer_semver'))
        self.assertEqual(updater.decide_update(replace(base_inst, version='1.1.0'), base_rem), ('up_to_date', 'local_semver_newer'))
        self.assertEqual(updater.decide_update(base_inst, base_rem), ('up_to_date', 'same_tag_same_hash'))
        self.assertEqual(updater.decide_update(base_inst, replace(base_rem, manifest_content_sha256='d' * 64)), ('hotfix_available', 'same_tag_newer_hash'))
        # Same tag older timestamp -> strictly no downgrade!
        self.assertEqual(
            updater.decide_update(base_inst, replace(base_rem, manifest_content_sha256='d' * 64, manifest_built_at_utc='2026-01-01T00:00:00Z')),
            ('up_to_date', 'same_tag_not_newer'),
        )
        # Legacy manual install (no hashes) + newer timestamp
        legacy = replace(base_inst, content_sha256=None, zip_sha256=None, git_commit='')
        self.assertEqual(updater.decide_update(legacy, replace(base_rem, manifest_content_sha256=None, manifest_git_commit=None)),
                         ('hotfix_available', 'same_tag_newer_timestamp_legacy'))
        # zip_sha256 and git_commit fallback hash matches
        self.assertEqual(updater.decide_update(replace(base_inst, content_sha256=None), base_rem), ('up_to_date', 'same_tag_same_hash'))
        self.assertEqual(updater.decide_update(replace(base_inst, content_sha256=None, zip_sha256=None), base_rem), ('up_to_date', 'same_tag_same_hash'))

    def _build_release_fixture(self, td: Path, version: str = '1.1.0', *, wrap: bool = True,
                               built_at: str = '2026-02-01T00:00:00Z', zip_override: bytes | None = None,
                               manifest_override: dict | None = None, sums_override: str | None = None,
                               api_digest_override: str | None = None, include_manifest: bool = True,
                               include_sums: bool = True, rev_soft: bool = False):
        bundle_name = f'EliteDangerousAccess-v{version}-win64-portable'
        zip_name = f'{bundle_name}.zip'
        src = _make_portable_dir(td / f'build-{version}', version, built_at_utc=built_at, include_content_sha=True)
        content_sha = updater_apply.compute_content_sha256(src)
        zip_bytes = _zip_directory(src, wrap_name=bundle_name if wrap else None) if zip_override is None else zip_override
        zip_sha = _sha256_bytes(zip_bytes)
        base = f'https://github.com/sheldon-im/elite-dangerous-access/releases/download/v{version}'
        zip_url, sums_url, man_url = f'{base}/{zip_name}', f'{base}/SHA256SUMS.txt', f'{base}/RELEASE-MANIFEST.json'
        assets = [{'name': zip_name, 'browser_download_url': zip_url, 'size': len(zip_bytes),
                   'digest': api_digest_override if api_digest_override is not None else f'sha256:{zip_sha}',
                   'updated_at': built_at}]
        routes = {}
        if include_sums:
            assets.append({'name': 'SHA256SUMS.txt', 'browser_download_url': sums_url})
            routes[sums_url] = (200, (sums_override if sums_override is not None else f'{zip_sha} *{zip_name}\n').encode('utf-8'), None, False)
        if include_manifest:
            assets.append({'name': 'RELEASE-MANIFEST.json', 'browser_download_url': man_url})
            man = {'tag': f'v{version}', 'version': version, 'zip_name': zip_name, 'zip_sha256': zip_sha,
                   'content_sha256': content_sha, 'built_at_utc': built_at, 'git_commit': 'def456'}
            if manifest_override:
                man.update(manifest_override)
            routes[man_url] = (200, json.dumps(man).encode('utf-8'), None, rev_soft)
        routes[updater.LATEST_RELEASE_API_URL] = (200, json.dumps({
            'tag_name': f'v{version}', 'name': f'v{version}', 'body': 'ok', 'published_at': built_at,
            'draft': False, 'prerelease': False, 'assets': assets,
        }).encode('utf-8'), None, False)
        routes[zip_url] = (200, zip_bytes, None, False)
        return _FakeTransport(routes), zip_sha, content_sha

    def test_check_download_stage_and_launch_end_to_end(self) -> None:
        for wrap in (True, False):
            with self.subTest(wrap=wrap), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                installed = _make_portable_dir(root / 'app', '1.0.0')
                transport, zip_sha, content_sha = self._build_release_fixture(root, '1.1.0', wrap=wrap, rev_soft=True)
                chk = updater.check_for_update(installed, transport=transport)
                self.assertEqual(chk.status, 'update_available')
                self.assertTrue(chk.can_apply)
                self.assertTrue(chk.revocation_soft_failed)
                self.assertEqual(updater.update_check_exit_code(chk), 10)

                staged = updater.download_and_stage_update(chk, transport=transport, staging_parent=root)
                self.assertEqual(staged.zip_sha256, zip_sha)
                self.assertEqual(staged.content_sha256, content_sha)
                self.assertTrue(staged.applier_python.is_file())
                self.assertTrue(staged.applier_script.is_file())
                self.assertFalse((staged.applier_python.parent / 'Lib' / 'site-packages').exists())
                self.assertTrue(staged.receipt_file.is_file())

                # Non-UAC launch
                pop_calls: list[tuple[list[str], dict]] = []
                lr = updater.launch_update_applier(
                    installed, staged, current_pid=4242, install_root=r'C:\ED',
                    force_uac=False, popen_fn=lambda cmd, **kw: pop_calls.append((cmd, kw)),
                )
                self.assertTrue(lr.launched and not lr.used_uac and not lr.cancelled)
                self.assertEqual(pop_calls[0][0][1:4], ['-I', '-X', 'utf8'])
                self.assertEqual(pop_calls[0][1]['cwd'], str(staged.staging_root))
                self.assertIn('--wait-pid', pop_calls[0][0])

                # UAC cancelled -> no waiter spawned
                pop_calls.clear()
                lr_c = updater.launch_update_applier(
                    installed, staged, force_uac=True,
                    popen_fn=lambda cmd, **kw: pop_calls.append((cmd, kw)),
                    shell_execute_fn=lambda *a: (False, 0, 1223, None),
                )
                self.assertTrue(not lr_c.launched and lr_c.cancelled and lr_c.used_uac)
                self.assertEqual(pop_calls, [])

                # UAC success -> waiter spawned with --elevated-pid and --wait-pid
                se_calls: list[tuple] = []
                lr_u = updater.launch_update_applier(
                    installed, staged, current_pid=4242, force_uac=True,
                    popen_fn=lambda cmd, **kw: pop_calls.append((cmd, kw)),
                    shell_execute_fn=lambda *a: (se_calls.append(a), (True, 7777, 0, 999))[1],
                )
                self.assertTrue(lr_u.launched and lr_u.used_uac and not lr_u.cancelled)
                self.assertEqual(se_calls[0][0], 'runas')
                self.assertTrue(se_calls[0][2].startswith('-I -X utf8 '))
                self.assertIn('--elevated', se_calls[0][2])
                self.assertIn('--no-relaunch', se_calls[0][2])
                self.assertEqual(pop_calls[0][0][1:4], ['-I', '-X', 'utf8'])
                self.assertIn('--wait-relaunch', pop_calls[0][0])
                self.assertIn('7777', pop_calls[0][0])
                self.assertIn('--wait-pid', pop_calls[0][0])
                self.assertEqual(pop_calls[0][0][pop_calls[0][0].index('--wait-pid') + 1], '4242')

                # UAC other error -> launched=False, cancelled=False
                lr_e = updater.launch_update_applier(installed, staged, force_uac=True, shell_execute_fn=lambda *a: (False, 0, 5, None))
                self.assertTrue(not lr_e.launched and not lr_e.cancelled and lr_e.used_uac)

                # Waiter OSError after UAC succeeds -> launched=True with error recorded
                def boom_popen(*a, **kw):
                    raise OSError('spawn failed')

                lr_w = updater.launch_update_applier(
                    installed, staged, force_uac=True, popen_fn=boom_popen,
                    shell_execute_fn=lambda *a: (True, 7777, 0, 999),
                )
                self.assertTrue(lr_w.launched and lr_w.used_uac and lr_w.error is not None)

    def test_security_failures_fail_closed_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            installed = _make_portable_dir(root / 'app', '1.0.0')
            stage_parent = root / 'stages'
            stage_parent.mkdir()

            # Cross-source digest mismatch
            tr, _, _ = self._build_release_fixture(root / 'c1', '1.1.0', api_digest_override='sha256:' + 'f' * 64)
            self.assertEqual(updater.check_for_update(installed, transport=tr).status, 'error')

            # Manifest metadata mismatch
            tr2, _, _ = self._build_release_fixture(root / 'c2', '1.1.0', manifest_override={'version': '9.9.9'})
            self.assertEqual(updater.check_for_update(installed, transport=tr2).status, 'error')

            # No digest anywhere -> fail closed on stage
            tr3, _, _ = self._build_release_fixture(root / 'c3', '1.1.0', include_manifest=False, include_sums=False, api_digest_override='')
            chk3 = updater.check_for_update(installed, transport=tr3)
            with self.assertRaises(updater.UpdateError):
                updater.download_and_stage_update(chk3, transport=tr3, staging_parent=stage_parent)

            # ZipSlip, symlink, runtime top-level, zip bomb
            for label, arcname, data, mode in (
                ('zipslip', '../evil.txt', b'x', 0),
                ('abs', '/etc/passwd', b'x', 0),
                ('drive', 'C:\\evil.txt', b'x', 0),
                ('symlink', 'pkg/link', b'target', 0o120777 << 16),
                ('runtime', 'runtime/x.json', b'{}', 0),
            ):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w') as zf:
                    info = zipfile.ZipInfo(arcname)
                    info.external_attr = mode
                    zf.writestr(info, data)
                with self.subTest(label=label):
                    with self.assertRaises(updater.UpdateError):
                        zp = root / f'{label}.zip'
                        zp.write_bytes(buf.getvalue())
                        updater._safe_extract_zip(zp, root / f'ex-{label}')

            # Zip bomb limit
            bomb_buf = io.BytesIO()
            with zipfile.ZipFile(bomb_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.writestr('pkg/big.bin', b'0' * 2048)
            bomb_path = root / 'bomb.zip'
            bomb_path.write_bytes(bomb_buf.getvalue())
            with mock.patch.object(updater, 'MAX_EXTRACTED_BYTES', 512):
                with self.assertRaises(updater.UpdateError):
                    updater._safe_extract_zip(bomb_path, root / 'ex-bomb')
            with mock.patch.object(updater, 'MAX_EXTRACTED_FILES', 0):
                with self.assertRaises(updater.UpdateError):
                    updater._safe_extract_zip(bomb_path, root / 'ex-files')

            # Downloaded ZIP SHA mismatch, size mismatch, manifest content_sha256 mismatch
            tr_bad, _, _ = self._build_release_fixture(root / 'c_bad', '1.1.0')
            chk_bad = updater.check_for_update(installed, transport=tr_bad)
            assert chk_bad.remote is not None
            tr_bad.routes[chk_bad.remote.zip_url] = (200, b'tampered' + b'x' * (chk_bad.remote.zip_size - 8), None, False)
            with self.assertRaises(updater.UpdateError):
                updater.download_and_stage_update(chk_bad, transport=tr_bad, staging_parent=stage_parent)
            self.assertEqual(list(stage_parent.iterdir()), [])

            tr_cm, _, _ = self._build_release_fixture(root / 'c_cm', '1.1.0', manifest_override={'content_sha256': '9' * 64})
            chk_cm = updater.check_for_update(installed, transport=tr_cm)
            with self.assertRaises(updater.UpdateError):
                updater.download_and_stage_update(chk_cm, transport=tr_cm, staging_parent=stage_parent)
            self.assertEqual(list(stage_parent.iterdir()), [])

            # Cancel during download cleans up staging dir
            tr_ok, _, _ = self._build_release_fixture(root / 'c4', '1.1.0')
            chk_ok = updater.check_for_update(installed, transport=tr_ok)
            ev = threading.Event()
            ev.set()
            with self.assertRaises(updater.UpdateCancelledError):
                updater.download_and_stage_update(chk_ok, transport=tr_ok, staging_parent=stage_parent, cancel_event=ev)
            self.assertEqual(list(stage_parent.iterdir()), [])

            # Late cancel after extract / during hash verification or runner staging aborts and cleans up
            for hook_name in ('_safe_extract_zip', 'compute_content_sha256', '_stage_runner'):
                ev_late = threading.Event()
                real_fn = getattr(updater, hook_name)

                def _cancel_after(*a, _real=real_fn, _ev=ev_late, **kw):
                    out = _real(*a, **kw)
                    _ev.set()
                    return out

                with self.subTest(late_cancel=hook_name), mock.patch.object(updater, hook_name, side_effect=_cancel_after):
                    with self.assertRaises(updater.UpdateCancelledError):
                        updater.download_and_stage_update(chk_ok, transport=tr_ok, staging_parent=stage_parent, cancel_event=ev_late)
                self.assertEqual(list(stage_parent.iterdir()), [])

    def test_consume_result_and_stale_cleanup_safety(self) -> None:
        with tempfile.TemporaryDirectory() as fake_tmp, tempfile.TemporaryDirectory() as outside:
            with mock.patch.object(updater.tempfile, 'gettempdir', return_value=fake_tmp):
                st = Path(fake_tmp) / 'eda-update-abc123'
                st.mkdir()
                done = st / 'done.json'
                done.write_text(json.dumps({'ok': True, 'staging_root': str(st)}), encoding='utf-8')
                data = updater.consume_update_result_file(done)
                self.assertEqual(data['ok'], True)  # type: ignore[index]
                self.assertFalse(st.exists())

                # Never delete a path outside temp or without prefix
                victim = Path(outside) / 'eda-update-keep'
                victim.mkdir()
                done2 = Path(fake_tmp) / 'done2.json'
                done2.write_text(json.dumps({'ok': True, 'staging_root': str(victim)}), encoding='utf-8')
                updater.consume_update_result_file(done2)
                self.assertTrue(victim.exists())
                self.assertFalse(done2.exists())

                old_dir = Path(fake_tmp) / 'eda-update-old'
                new_dir = Path(fake_tmp) / 'eda-update-new'
                old_dir.mkdir()
                new_dir.mkdir()
                old_ts = time.time() - 7200
                os.utime(old_dir, (old_ts, old_ts))
                self.assertEqual(updater.cleanup_stale_staging_dirs(3600.0), 1)
                self.assertFalse(old_dir.exists())
                self.assertTrue(new_dir.exists())

    def test_bilingual_formatting_and_writable_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(updater.is_install_dir_writable(Path(td)))
            with mock.patch.object(Path, 'open', side_effect=PermissionError('ro')):
                self.assertFalse(updater.is_install_dir_writable(Path(td)))

        inst = updater.InstalledBuild('1.0.0', 'v1.0.0', '', '', None, None, None, None, (), False, True)
        rem = updater.RemoteRelease('v1.1.0', '1.1.0', 'v1.1.0', '', '', '', 'a.zip', 'https://github.com/a.zip', 1, '', None, None, None)
        chk = updater.UpdateCheckResult('update_available', inst, rem, can_apply=False, revocation_soft_failed=True)
        with i18n.use_language('ko'):
            s_ko = updater.format_update_check_summary(chk)
            self.assertIn('새 업데이트', s_ko)
            self.assertIn('수동', s_ko)
            self.assertIn('폐기 확인', s_ko)
            self.assertIn('복구', updater.format_update_result_message({'ok': False, 'rolled_back': True, 'error': 'boom'}))
            self.assertIn('핫픽스', updater.format_update_result_message({'ok': True, 'is_hotfix': True, 'version': '1.0.0'}))
        with i18n.use_language('en'):
            s_en = updater.format_update_check_summary(chk)
            self.assertIn('new update', s_en)
            self.assertIn('manually', s_en)
            self.assertIn('revocation', s_en)
            self.assertIn('rolled back', updater.format_update_result_message({'ok': False, 'rolled_back': True, 'error': 'boom'}))
            self.assertIn('Hotfix', updater.format_update_result_message({'ok': True, 'is_hotfix': True, 'version': '1.0.0'}))

        if os.name == 'nt' and ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(updater._SHELLEXECUTEINFOW), 112)
        self.assertEqual(updater.update_check_exit_code(updater.UpdateCheckResult('up_to_date', inst)), 0)
        self.assertEqual(updater.update_check_exit_code(updater.UpdateCheckResult('hotfix_available', inst, rem)), 10)
        self.assertEqual(updater.update_check_exit_code(updater.UpdateCheckResult('error', inst, error='x')), 1)

    def test_atomic_write_json_retries_transient_sharing_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _make_portable_dir(root / 'target', '1.0.0')
            source = _make_portable_dir(root / 'source', '1.1.0')
            expected = updater_apply.compute_content_sha256(source)
            done_file = root / 'done.json'
            real_replace = updater_apply.os.replace
            counts = {'receipt': 0, 'done': 0}

            def flaky_replace(src, dst):
                dst_path = Path(dst)
                if dst_path.name == updater_apply.INSTALLED_RECEIPT_REL.name and counts['receipt'] < 2:
                    counts['receipt'] += 1
                    err = PermissionError('locked receipt')
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err
                if dst_path == done_file and counts['done'] < 2:
                    counts['done'] += 1
                    err = PermissionError('locked done file')
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err
                return real_replace(src, dst)

            with mock.patch.object(updater_apply.os, 'replace', side_effect=flaky_replace), \
                 mock.patch.object(updater_apply.time, 'sleep', return_value=None):
                res = updater_apply.apply_staged_update(
                    target=target, source=source, expected_content_sha256=expected,
                    receipt={'version': '1.1.0', 'tag': 'v1.1.0'}, done_file=done_file,
                )
            self.assertTrue(res['ok'], res)
            self.assertFalse(res['rolled_back'])
            self.assertEqual(counts['receipt'], 2)
            self.assertEqual(counts['done'], 2)
            self.assertTrue(done_file.is_file())
            self.assertTrue(json.loads(done_file.read_text(encoding='utf-8'))['ok'])

    def test_winhttp_truncated_response_and_missing_sha256sums_entry_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / 'trunc.bin'
            dll = _FakeWinHttpDll(
                headers='HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n',
                chunks=[b'short-body'],
            )
            with self.assertRaises(updater_http.UpdaterHttpError) as ctx:
                updater_http.WinHttpClient(dll=dll).download_file('https://github.com/a', dest)
            self.assertEqual(ctx.exception.code, 'truncated_response')
            self.assertFalse(dest.exists())

            installed = _make_portable_dir(Path(td) / 'app', '1.0.0')
            tr, _, _ = self._build_release_fixture(
                Path(td) / 'rel', '1.1.0', include_manifest=False, include_sums=True,
                sums_override=('a' * 64) + ' *other-file.zip\n',
            )
            chk = updater.check_for_update(installed, transport=tr)
            self.assertEqual(chk.status, 'error')
            self.assertTrue(chk.error)

    def test_apply_swap_entry_headroom_hard_cap_and_zero_timeout(self) -> None:
        # Case A: entry_headroom lets a late entry retry past swap_budget deadline.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _make_portable_dir(root / 'target', '1.0.0')
            source = _make_portable_dir(root / 'source', '1.1.0', extra_files={'late.txt': b'ok'})
            expected = updater_apply.compute_content_sha256(source)
            real_replace = updater_apply.os.replace
            now = [100.0]
            late_attempts = {'n': 0}
            slept: list[float] = []

            def fake_sleep(dt: float) -> None:
                slept.append(dt)
                now[0] += dt

            def flaky_late(src, dst):
                src_p = Path(src)
                dst_p = Path(dst)
                if dst_p.parent.name.startswith(updater_apply.BACKUP_PREFIX) and now[0] < 111.0:
                    now[0] = 111.0  # Exhaust swap_budget deadline (100 + 10 = 110).
                if src_p.name == 'late.txt' and dst_p.parent == target and late_attempts['n'] < 2:
                    late_attempts['n'] += 1
                    err = PermissionError('late transient lock')
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err
                return real_replace(src, dst)

            with mock.patch.object(updater_apply.time, 'monotonic', side_effect=lambda: now[0]), \
                 mock.patch.object(updater_apply.time, 'sleep', side_effect=fake_sleep), \
                 mock.patch.object(updater_apply.os, 'replace', side_effect=flaky_late):
                res = updater_apply.apply_staged_update(
                    target=target, source=source, expected_content_sha256=expected,
                    lock_retry_timeout_s=10.0,
                )
            self.assertTrue(res['ok'], res)
            self.assertEqual(late_attempts['n'], 2)
            self.assertGreater(now[0], 111.0)
            self.assertLessEqual(now[0], 125.0 + 1e-6)
            self.assertTrue(slept)

        # Case B: hard_cap bounds total retry time even when entry_headroom would extend further.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _make_portable_dir(root / 'target', '1.0.0')
            source = _make_portable_dir(root / 'source', '1.1.0', extra_files={'stuck.txt': b'no'})
            expected = updater_apply.compute_content_sha256(source)
            real_replace = updater_apply.os.replace
            now = [100.0]

            def fake_sleep_b(dt: float) -> None:
                now[0] += dt

            def stuck_late(src, dst):
                src_p = Path(src)
                dst_p = Path(dst)
                if dst_p.parent.name.startswith(updater_apply.BACKUP_PREFIX) and now[0] < 124.5:
                    now[0] = 124.5  # Near hard_cap (100 + 10 + 15 = 125).
                if src_p.name == 'stuck.txt' and dst_p.parent == target:
                    err = PermissionError('persistent lock')
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err
                return real_replace(src, dst)

            with mock.patch.object(updater_apply.time, 'monotonic', side_effect=lambda: now[0]), \
                 mock.patch.object(updater_apply.time, 'sleep', side_effect=fake_sleep_b), \
                 mock.patch.object(updater_apply.os, 'replace', side_effect=stuck_late):
                res = updater_apply.apply_staged_update(
                    target=target, source=source, expected_content_sha256=expected,
                    lock_retry_timeout_s=10.0,
                )
            self.assertFalse(res['ok'])
            self.assertTrue(res['rolled_back'], res)
            self.assertLessEqual(now[0], 125.0 + 1e-6)

        # Case C: lock_retry_timeout_s=0.0 fast-fails with zero sleeps.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = _make_portable_dir(root / 'target', '1.0.0')
            source = _make_portable_dir(root / 'source', '1.1.0', extra_files={'zero.txt': b'z'})
            expected = updater_apply.compute_content_sha256(source)
            real_replace = updater_apply.os.replace
            sleeps_c: list[float] = []

            def fail_once(src, dst):
                if Path(src).name == 'zero.txt' and Path(dst).parent == target:
                    err = PermissionError('immediate lock')
                    err.winerror = 32  # type: ignore[attr-defined]
                    raise err
                return real_replace(src, dst)

            with mock.patch.object(updater_apply.time, 'sleep', side_effect=sleeps_c.append), \
                 mock.patch.object(updater_apply.os, 'replace', side_effect=fail_once):
                res = updater_apply.apply_staged_update(
                    target=target, source=source, expected_content_sha256=expected,
                    lock_retry_timeout_s=0.0,
                )
            self.assertFalse(res['ok'])
            self.assertTrue(res['rolled_back'], res)
            self.assertEqual(sleeps_c, [])


if __name__ == '__main__':
    unittest.main()
