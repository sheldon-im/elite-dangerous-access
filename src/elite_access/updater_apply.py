"""Standalone staging applier for EliteDangerousAccess portable updates.

Uses only stdlib and ``ctypes`` so it runs via staged ``pythonw.exe`` without
importing ``elite_access``.
"""
from __future__ import annotations

import argparse
from contextlib import suppress
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable
import uuid

PORTABLE_BUILD_INFO_NAME = 'PORTABLE-BUILD-INFO.json'
INSTALLED_RECEIPT_REL = Path('runtime') / 'installed-release.json'
EXCLUDED_TOP_LEVEL = frozenset({'runtime'})
BACKUP_PREFIX = '_update_backup_'
STAGE_PREFIX = '_update_stage_'
CONTENT_HASH_EXCLUDED_FILES = frozenset({'PORTABLE-BUILD-INFO.json'})
CONTENT_HASH_EXCLUDED_DIRS = frozenset({'__pycache__', '.pytest_cache'})
CONTENT_HASH_EXCLUDED_SUFFIXES = ('.pyc', '.pyo')

_HEX_SHA256_RE = re.compile(r'[0-9a-fA-F]{64}')
_FORBIDDEN = frozenset({'', '.', '..', 'runtime', '.git'})
_REPARSE_LINK_TAGS = frozenset({0xA0000003, 0xA000000C})
_RETRY_WINERRORS = frozenset({5, 32, 33})
_RETRY_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EBUSY})
_SYNCHRONIZE, _WAIT_OBJECT_0, _ERROR_ACCESS_DENIED = 0x00100000, 0x00000000, 5
_LOCK_RETRY_STEP_S, _CHUNK_SIZE = 0.25, 65536


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if os.name == 'nt':
            st = os.lstat(path)
            if getattr(st, 'st_file_attributes', 0) & 0x0400:
                return getattr(st, 'st_reparse_tag', 0) in _REPARSE_LINK_TAGS
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _is_safe_entry_name(name: Any) -> bool:
    if not isinstance(name, str) or name in _FORBIDDEN or any(c in name for c in ('/', '\\', '\x00')):
        return False
    low = name.casefold()
    return low not in _FORBIDDEN and not low.startswith((BACKUP_PREFIX.casefold(), STAGE_PREFIX.casefold()))


def _is_under_windows_dir(resolved: Path) -> bool:
    if os.name != 'nt':
        return False
    for key in ('SystemRoot', 'WINDIR'):
        raw = os.environ.get(key, '').strip()
        if raw:
            with suppress(OSError, ValueError):
                win_dir = Path(raw).resolve(strict=False)
                if resolved == win_dir or resolved.is_relative_to(win_dir):
                    return True
    parts = resolved.parts
    return (len(parts) >= 2 and parts[1].casefold() == 'windows'
            and (len(parts) == 2 or parts[2].casefold() in {'system32', 'syswow64', 'winsxs'}))


def is_hex_sha256(value: str | None) -> bool:
    return isinstance(value, str) and _HEX_SHA256_RE.fullmatch(value) is not None


def is_valid_target_dir(target: Path) -> bool:
    target = Path(target)
    if _is_link_or_junction(target) or target.parent == target or not target.is_dir():
        return False
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        return False
    if resolved.parent == resolved or _is_under_windows_dir(resolved):
        return False
    git_entry = target / '.git'
    if git_entry.exists() or _is_link_or_junction(git_entry):
        return False
    return all((target / req).is_file() and not _is_link_or_junction(target / req)
               for req in (PORTABLE_BUILD_INFO_NAME, 'access_gui.py'))


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(_CHUNK_SIZE), b''):
            digest.update(chunk)
    return digest.hexdigest().lower()


def compute_content_sha256(root: Path) -> str:
    root = Path(root)
    if not root.is_dir() or _is_link_or_junction(root):
        raise ValueError(f'Invalid content root: {root}')
    entries: list[tuple[bytes, str]] = []
    def _reraise(err: OSError) -> None:
        raise err
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=_reraise, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for dname in dirnames:
            if _is_link_or_junction(current / dname):
                raise ValueError(f'Symlink or junction disallowed: {current / dname}')
            if dname not in CONTENT_HASH_EXCLUDED_DIRS:
                kept.append(dname)
        dirnames[:] = kept
        for fname in filenames:
            fpath = current / fname
            if _is_link_or_junction(fpath):
                raise ValueError(f'Symlink disallowed: {fpath}')
            rel = fpath.relative_to(root).as_posix()
            if rel not in CONTENT_HASH_EXCLUDED_FILES and not fname.endswith(CONTENT_HASH_EXCLUDED_SUFFIXES):
                entries.append((rel.encode('utf-8'), _hash_file(fpath)))
    entries.sort(key=lambda item: item[0])
    manifest = hashlib.sha256()
    for rel_bytes, file_hex in entries:
        manifest.update(rel_bytes + b'\x00' + file_hex.encode('ascii') + b'\n')
    return manifest.hexdigest().lower()


def _load_kernel32() -> Any:
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.argtypes, k32.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
    k32.WaitForSingleObject.argtypes, k32.WaitForSingleObject.restype = [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD
    k32.CloseHandle.argtypes, k32.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    return k32


def wait_for_pid_exit(pid: int, timeout_s: float = 15.0) -> bool:
    if pid <= 0 or pid == os.getpid() or os.name != 'nt':
        return True
    k32 = _load_kernel32()
    handle = k32.OpenProcess(_SYNCHRONIZE, False, int(pid))
    if not handle:
        return True
    try:
        return int(k32.WaitForSingleObject(handle, max(0, int(round(max(0.0, timeout_s) * 1000))))) == _WAIT_OBJECT_0
    finally:
        k32.CloseHandle(handle)


def _is_pid_access_denied(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid() or os.name != 'nt':
        return False
    k32 = _load_kernel32()
    handle = k32.OpenProcess(_SYNCHRONIZE, False, int(pid))
    if handle:
        k32.CloseHandle(handle)
        return False
    return ctypes.get_last_error() == _ERROR_ACCESS_DENIED


def _atomic_write_json(path: Path, payload: dict[str, Any], *, retry_timeout_s: float = 5.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{uuid.uuid4().hex}.tmp')
    deadline = time.monotonic() + max(0.0, retry_timeout_s)
    try:
        with tmp.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        while True:
            try:
                os.replace(tmp, path)
                return
            except OSError as err:
                remaining = deadline - time.monotonic()
                if not _is_retryable_os_error(err) or remaining <= 0:
                    raise
                time.sleep(min(_LOCK_RETRY_STEP_S, remaining))
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def _read_old_managed(target: Path) -> tuple[str, ...]:
    with suppress(OSError, ValueError):
        data = json.loads((target / PORTABLE_BUILD_INFO_NAME).read_text(encoding='utf-8-sig'))
        raw = data.get('managed_entries') if isinstance(data, dict) else None
        if isinstance(raw, list):
            return tuple(x for x in raw if _is_safe_entry_name(x))
    return ()


def _ensure_no_symlinks(root: Path) -> None:
    if _is_link_or_junction(root):
        raise ValueError(f'Symlink or junction disallowed: {root}')
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for name in (*dirnames, *filenames):
            if _is_link_or_junction(current / name):
                raise ValueError(f'Symlink or junction disallowed: {current / name}')


def _remove_path(path: Path) -> None:
    if os.path.lexists(path):
        shutil.rmtree(path) if (path.is_dir() and not _is_link_or_junction(path)) else path.unlink()


def _is_retryable_os_error(err: OSError) -> bool:
    winerr = getattr(err, 'winerror', None)
    return (isinstance(err, PermissionError) or winerr in _RETRY_WINERRORS
            or (winerr is None and getattr(err, 'errno', None) in _RETRY_ERRNOS))


def _same_volume(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return a.drive.casefold() == b.drive.casefold() if os.name == 'nt' else False


def _copy_nondestructive(src: Path, dst: Path) -> None:
    if os.path.lexists(dst):
        _remove_path(dst)
    if src.is_dir() and not _is_link_or_junction(src):
        shutil.copytree(src, dst, symlinks=False)
    else:
        shutil.copy2(src, dst)


def _remove_with_retry(path: Path, deadline: float) -> None:
    while True:
        try:
            _remove_path(path)
            return
        except OSError as err:
            remaining = deadline - time.monotonic()
            if not _is_retryable_os_error(err) or remaining <= 0:
                raise
            time.sleep(min(_LOCK_RETRY_STEP_S, remaining))


def _move_with_retry(src: Path, dst: Path, deadline: float) -> None:
    while True:
        try:
            try:
                os.replace(src, dst)
            except OSError as err:
                if getattr(err, 'errno', None) != errno.EXDEV and getattr(err, 'winerror', None) != 17:
                    raise
                _copy_nondestructive(src, dst)
            return
        except OSError as err:
            remaining = deadline - time.monotonic()
            if not _is_retryable_os_error(err) or remaining <= 0:
                raise
            time.sleep(min(_LOCK_RETRY_STEP_S, remaining))


def _dedupe_names(names: list[str]) -> list[str]:
    if os.name != 'nt':
        return sorted(set(names))
    seen: dict[str, str] = {}
    for name in sorted(names):
        seen.setdefault(name.casefold(), name)
    return sorted(seen.values())


def _base_result(receipt: dict[str, Any] | None, expected_sha: str, staging_root: Path | str | None) -> dict[str, Any]:
    r = receipt if isinstance(receipt, dict) else {}
    return {
        'ok': False, 'error': None, 'rolled_back': False,
        'version': r.get('version'), 'tag': r.get('tag'), 'zip_sha256': r.get('zip_sha256'),
        'content_sha256': expected_sha.lower() if expected_sha else None,
        'is_hotfix': bool(r.get('is_hotfix', False)),
        'staging_root': str(staging_root) if staging_root is not None else None,
    }


def _rmdir_if_empty(path: Path | None) -> None:
    if path is not None and path.is_dir():
        with suppress(OSError):
            if not any(path.iterdir()):
                path.rmdir()


def _cleanup_target_work_dirs(target: Path, *, exclude: Path | None = None) -> None:
    prefixes = (BACKUP_PREFIX.casefold(), STAGE_PREFIX.casefold())
    with suppress(OSError):
        for entry in target.iterdir():
            if exclude is not None and entry == exclude:
                continue
            if entry.name.casefold().startswith(prefixes) and not _is_link_or_junction(entry) and entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)


def apply_staged_update(
    *, target: Path, source: Path, expected_content_sha256: str, wait_pid: int = 0,
    pid_timeout_s: float = 20.0, lock_retry_timeout_s: float = 20.0, receipt: dict[str, Any] | None = None,
    elevated_toctou_copy: bool = False, done_file: Path | None = None, staging_root: Path | str | None = None,
) -> dict[str, Any]:
    """Verify and swap a staged portable update into *target* with rollback."""
    target, source = Path(target), Path(source)
    result = _base_result(receipt, expected_content_sha256, staging_root)
    run_id = uuid.uuid4().hex[:12]
    copied_stage = backup_dir = None
    try:
        if not is_valid_target_dir(target):
            raise RuntimeError('invalid_target_directory')
        if not source.is_dir() or _is_link_or_junction(source):
            raise RuntimeError('invalid_source_directory')
        if not is_hex_sha256(expected_content_sha256):
            raise RuntimeError('invalid_expected_content_sha256')
        if not wait_for_pid_exit(wait_pid, pid_timeout_s):
            raise RuntimeError('timeout waiting for launcher exit')
        effective = source
        if elevated_toctou_copy or not _same_volume(source, target):
            _ensure_no_symlinks(source)
            copied_stage = target / f'{STAGE_PREFIX}{run_id}'
            shutil.copytree(source, copied_stage, symlinks=False)
            effective = copied_stage
        actual_sha = compute_content_sha256(effective)
        result['content_sha256'] = actual_sha
        if actual_sha != expected_content_sha256.lower():
            if copied_stage is not None:
                shutil.rmtree(copied_stage, ignore_errors=True)
                copied_stage = None
            raise RuntimeError('staged_content_sha256_mismatch')
        new_entries = sorted(p.name for p in effective.iterdir())
        for name in new_entries:
            if not _is_safe_entry_name(name) or _is_link_or_junction(effective / name):
                raise RuntimeError(f'unsafe_payload_entry:{name}')
        replace_names = [n for n in _dedupe_names([*_read_old_managed(target), *new_entries]) if _is_safe_entry_name(n)]
        backup_dir = target / f'{BACKUP_PREFIX}{run_id}'
        backup_dir.mkdir(parents=False, exist_ok=False)
        moved_backup: list[str] = []
        moved_target: list[str] = []
        swap_budget = max(0.0, lock_retry_timeout_s)
        swap_start = time.monotonic()
        deadline = swap_start + swap_budget
        hard_cap = swap_start + swap_budget + (15.0 if swap_budget > 0.0 else 0.0)
        entry_headroom = min(5.0, swap_budget)
        try:
            for name in replace_names:
                if os.path.lexists(target / name):
                    entry_deadline = max(deadline, min(hard_cap, time.monotonic() + entry_headroom))
                    _move_with_retry(target / name, backup_dir / name, entry_deadline)
                    moved_backup.append(name)
            for name in new_entries:
                entry_deadline = max(deadline, min(hard_cap, time.monotonic() + entry_headroom))
                moved_target.append(name)
                _move_with_retry(effective / name, target / name, entry_deadline)
            if receipt is not None:
                rc = dict(receipt)
                rc.setdefault('applied_at_utc', datetime.now(timezone.utc).isoformat())
                _atomic_write_json(target / INSTALLED_RECEIPT_REL, rc, retry_timeout_s=entry_headroom)
        except Exception as swap_err:
            rb_errs: list[str] = []
            rb_deadline = time.monotonic() + max(5.0, min(lock_retry_timeout_s, 20.0))
            for name in reversed(moved_target):
                try:
                    _remove_with_retry(target / name, rb_deadline)
                except Exception as err:
                    rb_errs.append(f'remove {name}: {err}')
            for name in reversed(moved_backup):
                if os.path.lexists(backup_dir / name):
                    try:
                        _move_with_retry(backup_dir / name, target / name, rb_deadline)
                    except Exception as err:
                        rb_errs.append(f'restore {name}: {err}')
            _rmdir_if_empty(backup_dir)
            result['rolled_back'] = not rb_errs
            result['error'] = f'{swap_err} (rollback errors: {"; ".join(rb_errs)})' if rb_errs else str(swap_err)
            return result
        shutil.rmtree(backup_dir, ignore_errors=True)
        _cleanup_target_work_dirs(target, exclude=copied_stage)
        result['ok'] = True
        return result
    except Exception as err:
        _rmdir_if_empty(backup_dir)
        result['error'] = str(err)
        return result
    finally:
        if copied_stage is not None and copied_stage.exists():
            shutil.rmtree(copied_stage, ignore_errors=True)
        if done_file is not None:
            with suppress(OSError):
                _atomic_write_json(Path(done_file), result, retry_timeout_s=min(5.0, max(0.0, lock_retry_timeout_s)))


def _sanitized_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {'VIRTUAL_ENV', 'PYTHONHOME'}}
    env.update({'PYTHONPATH': '', 'PYTHONNOUSERSITE': '1', 'PYTHONUTF8': '1'})
    return env


def _relaunch_launcher(target: Path, done_file: Path | None, install_root: str | None = None,
                       wait_pid: int = 0, launch_fn: Callable[..., Any] | None = None) -> None:
    target = Path(target)
    pyw, py = target / 'python' / 'pythonw.exe', target / 'python' / 'python.exe'
    interp = pyw if pyw.is_file() else (py if py.is_file() else Path(sys.executable))
    cmd = [str(interp), str(target / 'access_gui.py'), '--project', str(target)]
    if int(wait_pid) > 0:
        cmd.extend(['--wait-pid', str(int(wait_pid))])
    if done_file is not None:
        cmd.extend(['--update-result-file', str(done_file)])
    if install_root:
        cmd.extend(['--install-root', install_root])
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    (subprocess.Popen if launch_fn is None else launch_fn)(
        cmd, cwd=str(target), env=_sanitized_env(), stdin=subprocess.DEVNULL, close_fds=True, creationflags=flags,
    )


def wait_and_relaunch(
    *, target: Path, done_file: Path, staging_root: Path | None = None, elevated_pid: int = 0,
    wait_pid: int = 0, install_root: str | None = None, timeout_s: float = 180.0,
    launch_fn: Callable[..., Any] | None = None,
) -> int:
    done_file, deadline = Path(done_file), time.monotonic() + max(0.0, timeout_s)
    exited_at, watch_pid = None, int(elevated_pid)
    while not done_file.is_file():
        now = time.monotonic()
        if now >= deadline:
            _atomic_write_json(done_file, _base_result(None, '', staging_root) | {'error': 'timeout_waiting_for_update_result'})
            break
        if watch_pid > 0 and exited_at is None:
            if _is_pid_access_denied(watch_pid):
                watch_pid = 0
            elif wait_for_pid_exit(watch_pid, 0.0):
                exited_at = now
        if exited_at is not None and now - exited_at >= 2.0:
            _atomic_write_json(done_file, _base_result(None, '', staging_root) | {'error': 'elevated_applier_exited_without_result'})
            break
        time.sleep(min(0.2, max(0.01, deadline - now)))
    _relaunch_launcher(Path(target), done_file, install_root=install_root, wait_pid=wait_pid, launch_fn=launch_fn)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description='Apply a staged EliteDangerousAccess portable update.')
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--wait-relaunch', action='store_true')
    for flag, kw in (('--target', {'type': Path, 'required': True}), ('--source', {'type': Path}),
                     ('--expected-content-sha256', {'default': ''}), ('--wait-pid', {'type': int, 'default': 0}),
                     ('--done-file', {'type': Path}), ('--receipt-file', {'type': Path}),
                     ('--staging-root', {'type': Path}), ('--elevated', {'action': 'store_true'}),
                     ('--no-relaunch', {'action': 'store_true'}), ('--elevated-pid', {'type': int, 'default': 0}),
                     ('--install-root', {'default': None}), ('--timeout', {'type': float, 'default': 180.0})):
        p.add_argument(flag, **kw)
    args = p.parse_args(argv)
    if args.wait_relaunch:
        if args.done_file is None:
            p.error('--wait-relaunch requires --done-file')
        return wait_and_relaunch(target=args.target, done_file=args.done_file, staging_root=args.staging_root,
                                 elevated_pid=args.elevated_pid, wait_pid=args.wait_pid,
                                 install_root=args.install_root, timeout_s=args.timeout)
    if args.source is None:
        p.error('--apply requires --source')
    receipt = None
    if args.receipt_file is not None and args.receipt_file.is_file():
        with suppress(OSError, ValueError):
            loaded = json.loads(args.receipt_file.read_text(encoding='utf-8'))
            receipt = loaded if isinstance(loaded, dict) else None
    outcome = apply_staged_update(
        target=args.target, source=args.source, expected_content_sha256=args.expected_content_sha256,
        wait_pid=args.wait_pid, receipt=receipt, elevated_toctou_copy=args.elevated,
        done_file=args.done_file, staging_root=args.staging_root,
    )
    if not args.no_relaunch:
        with suppress(OSError):
            _relaunch_launcher(args.target, args.done_file, install_root=args.install_root, wait_pid=args.wait_pid)
    return 0 if outcome.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
