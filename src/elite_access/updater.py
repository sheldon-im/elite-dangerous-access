"""Core auto-updater orchestration for EliteDangerousAccess portable builds."""
from __future__ import annotations

from contextlib import suppress
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json, os, re, shutil, subprocess, tempfile, time, tomllib, uuid, zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from .i18n import pick, t
from .runtime_common import atomic_json, now as utc_now, read_json
from .updater_apply import (
    BACKUP_PREFIX, INSTALLED_RECEIPT_REL, PORTABLE_BUILD_INFO_NAME, STAGE_PREFIX,
    _is_link_or_junction, _load_kernel32, _sanitized_env, compute_content_sha256, is_hex_sha256,
)
from .updater_http import (
    MAX_DOWNLOAD_BYTES, MAX_JSON_BYTES, UpdaterHttpError, UpdaterTransport, WinHttpClient, validate_github_url,
)

DEFAULT_RELEASE_REPO = 'sheldon-im/elite-dangerous-access'
LATEST_RELEASE_API_URL = f'https://api.github.com/repos/{DEFAULT_RELEASE_REPO}/releases/latest'
RELEASE_MANIFEST_ASSET, SHA256SUMS_ASSET = 'RELEASE-MANIFEST.json', 'SHA256SUMS.txt'
ZIP_ASSET_RE = re.compile(r'^EliteDangerousAccess-v[0-9A-Za-z._-]+-win64-portable\.zip$')
MAX_EXTRACTED_BYTES, MAX_EXTRACTED_FILES = 1024 * 1024 * 1024, 25000
EXIT_UP_TO_DATE, EXIT_ERROR, EXIT_UPDATE_AVAILABLE = 0, 1, 10

_SEMVER_RE = re.compile(r'^([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z.-]+))?$')
_SHA_LINE_RE = re.compile(r'^([0-9a-fA-F]{64})[ \t]+\*?(.+?)[ \t]*$')
_DRIVE_RE = re.compile(r'^[A-Za-z]:')
_API_HEADERS = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'}
_STAGING_PREFIX, _EXTRACT_CHUNK = 'eda-update-', 65536
_SEE_MASK_NOCLOSEPROCESS, _SEE_MASK_NOASYNC, _ERROR_CANCELLED = 0x00000040, 0x00000100, 1223
SemVerTuple = tuple[int, int, int, tuple[tuple[int, int | str], ...] | None]

class UpdateError(RuntimeError):
    """Raised when update metadata, verification, or staging fails."""

class UpdateCancelledError(UpdateError):
    """Raised when an in-flight update is cancelled."""

@dataclass(frozen=True)
class InstalledBuild:
    version: str
    tag: str
    git_commit: str
    built_at_utc: str
    content_sha256: str | None
    zip_sha256: str | None
    collector_sha256: str | None
    desktop_helper_sha256: str | None
    managed_entries: tuple[str, ...]
    is_portable: bool
    is_git_checkout: bool
    receipt_tag: str | None = None
    receipt_built_at_utc: str | None = None

@dataclass(frozen=True)
class RemoteRelease:
    tag: str
    version: str
    name: str
    body: str
    html_url: str
    published_at_utc: str
    zip_name: str
    zip_url: str
    zip_size: int
    zip_updated_at_utc: str
    api_zip_sha256: str | None
    sha256sums_url: str | None
    manifest_url: str | None
    manifest_zip_sha256: str | None = None
    manifest_content_sha256: str | None = None
    manifest_built_at_utc: str | None = None
    manifest_git_commit: str | None = None
    sha256sums_zip_sha256: str | None = None
    has_manifest: bool = False

@dataclass(frozen=True)
class UpdateCheckResult:
    status: str
    installed: InstalledBuild
    remote: RemoteRelease | None = None
    reason: str = ''
    error: str | None = None
    can_apply: bool = False
    revocation_soft_failed: bool = False

@dataclass(frozen=True)
class StagedUpdate:
    staging_root: Path
    payload_dir: Path
    zip_path: Path
    applier_python: Path
    applier_script: Path
    done_file: Path
    receipt_file: Path
    remote: RemoteRelease
    zip_sha256: str
    content_sha256: str
    is_hotfix: bool
    revocation_soft_failed: bool = False

@dataclass(frozen=True)
class UpdateApplyLaunchResult:
    launched: bool
    cancelled: bool
    used_uac: bool
    error: str | None = None
    done_file: Path | None = None

def _opt_str(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ''

def _strip_v(v: str) -> str:
    return v[1:] if v.startswith('v') else v

def _opt_sha(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    cleaned = v.strip().lower()
    return cleaned if is_hex_sha256(cleaned) else None

def _is_cancelled(ev: Any) -> bool:
    return ev is not None and bool(ev.is_set())

def _require(cond: Any, ko: str, en: str) -> None:
    if not cond:
        raise UpdateError(pick(ko, en))

def _check_cancel(ev: Any) -> None:
    if _is_cancelled(ev):
        raise UpdateCancelledError(pick('업데이트가 취소되었습니다.', 'Update cancelled.'))

def parse_semver(raw: str) -> SemVerTuple:
    text = _strip_v(str(raw).strip())
    m = _SEMVER_RE.fullmatch(text)
    if not m:
        raise ValueError(f'Invalid SemVer: {raw!r}')
    pre = m.group(4)
    if pre is None:
        return int(m.group(1)), int(m.group(2)), int(m.group(3)), None
    tokens = pre.split('.')
    if '' in tokens:
        raise ValueError(f'Invalid SemVer prerelease: {raw!r}')
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), tuple((0, int(x)) if x.isdigit() else (1, x) for x in tokens)

def compare_semver(a: str, b: str) -> int:
    ma, na, pa, pra = parse_semver(a)
    mb, nb, pb, prb = parse_semver(b)
    if (ma, na, pa) != (mb, nb, pb):
        return -1 if (ma, na, pa) < (mb, nb, pb) else 1
    if pra == prb:
        return 0
    return 1 if pra is None else (-1 if prb is None else (-1 if pra < prb else 1))

def _parse_utc(raw: str | None) -> datetime | None:
    text = raw.strip() if isinstance(raw, str) else ''
    if not text:
        return None
    with suppress(ValueError):
        dt = datetime.fromisoformat(text[:-1] + '+00:00' if text.endswith(('Z', 'z')) else text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None

def _read_dict_json(path: Path, encoding: str = 'utf-8-sig') -> dict[str, Any]:
    if path.is_file():
        with suppress(OSError, ValueError):
            loaded = read_json(path, encoding=encoding)
            if isinstance(loaded, dict):
                return loaded
    return {}

def is_portable_install(project: Path) -> bool:
    p = Path(project)
    has_py = (p / 'python' / 'pythonw.exe').is_file() or (p / 'python' / 'python.exe').is_file()
    return (p / PORTABLE_BUILD_INFO_NAME).is_file() and has_py and not (p / '.git').exists()

def read_installed_build(project: Path) -> InstalledBuild:
    p = Path(project)
    info = _read_dict_json(p / PORTABLE_BUILD_INFO_NAME)
    version = _opt_str(info.get('version'))
    if not version and (p / 'pyproject.toml').is_file():
        with suppress(OSError, ValueError):
            proj = tomllib.loads((p / 'pyproject.toml').read_text(encoding='utf-8')).get('project')
            if isinstance(proj, dict):
                version = _opt_str(proj.get('version'))
    tag = _opt_str(info.get('tag')) or (f'v{_strip_v(version)}' if version else '')
    built_at = _opt_str(info.get('built_at_utc'))
    content_sha, zip_sha = _opt_sha(info.get('content_sha256')), _opt_sha(info.get('zip_sha256'))
    raw_managed = info.get('managed_entries')
    managed = tuple(x for x in raw_managed if isinstance(x, str) and x) if isinstance(raw_managed, list) else ()
    receipt_tag = receipt_built = None
    receipt = _read_dict_json(p / INSTALLED_RECEIPT_REL)
    r_tag, r_ver = _opt_str(receipt.get('tag')), _opt_str(receipt.get('version'))
    r_csha = _opt_sha(receipt.get('content_sha256'))
    same_id = (r_tag and tag and r_tag == tag) or (r_ver and version and _strip_v(r_ver) == _strip_v(version))
    if receipt and same_id and not (content_sha and r_csha and content_sha != r_csha):
        receipt_tag, receipt_built = r_tag or None, _opt_str(receipt.get('built_at_utc')) or None
        zip_sha = zip_sha or _opt_sha(receipt.get('zip_sha256'))
        content_sha = content_sha or r_csha
        built_at = built_at or (receipt_built or '')
    return InstalledBuild(
        version, tag, _opt_str(info.get('git_commit')), built_at, content_sha, zip_sha,
        _opt_sha(info.get('collector_sha256')), _opt_sha(info.get('desktop_helper_sha256')),
        managed, is_portable_install(p), (p / '.git').exists(), receipt_tag, receipt_built,
    )

def parse_sha256sums(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith('#') and (m := _SHA_LINE_RE.fullmatch(s)):
            if name := m.group(2).strip().rsplit('/', 1)[-1].rsplit('\\', 1)[-1]:
                out[name] = m.group(1).lower()
    return out

def parse_github_release(payload: Mapping[str, Any]) -> RemoteRelease:
    _require(isinstance(payload, Mapping), '릴리스 메타데이터 형식이 올바르지 않습니다.', 'Invalid release metadata format.')
    _require(not (payload.get('draft') or payload.get('prerelease')), '정식 릴리스만 자동 업데이트할 수 있습니다.', 'Only stable releases are eligible for auto-update.')
    tag = _opt_str(payload.get('tag_name'))
    _require(tag, '릴리스 태그가 비어 있습니다.', 'Release tag is missing.')
    version = _strip_v(tag)
    parse_semver(version)
    assets = payload.get('assets')
    _require(isinstance(assets, list), '릴리스 첨부 파일 목록이 없습니다.', 'Release asset list is missing.')
    expected_zip = f'EliteDangerousAccess-v{version}-win64-portable.zip'
    zip_asset: Mapping[str, Any] | None = None
    sha_url = manifest_url = None
    for asset in assets:
        if not isinstance(asset, Mapping):
            continue
        name, dl_url = _opt_str(asset.get('name')), _opt_str(asset.get('browser_download_url'))
        if not name or not dl_url:
            continue
        if name == SHA256SUMS_ASSET:
            validate_github_url(dl_url)
            sha_url = dl_url
        elif name == RELEASE_MANIFEST_ASSET:
            validate_github_url(dl_url)
            manifest_url = dl_url
        elif ZIP_ASSET_RE.fullmatch(name):
            validate_github_url(dl_url)
            if zip_asset is None or name == expected_zip:
                zip_asset = asset
    _require(zip_asset is not None, '포터블 ZIP 릴리스 파일을 찾을 수 없습니다.', 'Portable ZIP release asset was not found.')
    api_digest, raw_size = _opt_str(zip_asset.get('digest')), zip_asset.get('size', 0)
    api_sha = _opt_sha(api_digest[7:]) if api_digest.lower().startswith('sha256:') else None
    return RemoteRelease(
        tag, version, _opt_str(payload.get('name')) or tag,
        payload.get('body') if isinstance(payload.get('body'), str) else '',
        _opt_str(payload.get('html_url')), _opt_str(payload.get('published_at')),
        _opt_str(zip_asset.get('name')), _opt_str(zip_asset.get('browser_download_url')),
        raw_size if type(raw_size) is int and raw_size >= 0 else 0,
        _opt_str(zip_asset.get('updated_at')), api_sha, sha_url, manifest_url,
    )

def decide_update(installed: InstalledBuild, remote: RemoteRelease) -> tuple[str, str]:
    cmp = compare_semver(installed.version, remote.version)
    if cmp != 0:
        return ('update_available', 'newer_semver') if cmp < 0 else ('up_to_date', 'local_semver_newer')
    remote_zip = remote.manifest_zip_sha256 or remote.sha256sums_zip_sha256 or remote.api_zip_sha256
    hash_match: bool | None = None
    if installed.content_sha256 and remote.manifest_content_sha256:
        hash_match = installed.content_sha256.lower() == remote.manifest_content_sha256.lower()
    elif installed.zip_sha256 and remote_zip:
        hash_match = installed.zip_sha256.lower() == remote_zip.lower()
    elif installed.git_commit and remote.manifest_git_commit:
        hash_match = installed.git_commit.lower() == remote.manifest_git_commit.lower()
    if hash_match is True:
        return 'up_to_date', 'same_tag_same_hash'
    r_dt = _parse_utc(remote.manifest_built_at_utc or remote.zip_updated_at_utc or remote.published_at_utc)
    l_dt = _parse_utc(installed.built_at_utc)
    if r_dt is not None and l_dt is not None and r_dt > l_dt:
        return 'hotfix_available', ('same_tag_newer_hash' if hash_match is False else 'same_tag_newer_timestamp_legacy')
    return 'up_to_date', 'same_tag_not_newer'

def _fetch_json(transport: UpdaterTransport, url: str, *, headers: Mapping[str, str] | None = None,
                timeout_s: float = 15.0, cancel_event: Any = None) -> tuple[dict[str, Any], bool]:
    resp = transport.get_bytes(url, headers=headers, max_bytes=MAX_JSON_BYTES, timeout_s=timeout_s, cancel_event=cancel_event)
    if resp.status != 200:
        raise UpdaterHttpError(t('릴리스 서버가 오류를 반환했습니다 (HTTP {status}).',
                                 'Release server returned an error (HTTP {status}).', status=resp.status),
                               status_code=resp.status, code=f'http_{resp.status}')
    data = json.loads(resp.body.decode('utf-8-sig'))
    _require(isinstance(data, dict), 'JSON 객체 형식이 아닙니다.', 'Expected a JSON object response.')
    return data, resp.revocation_soft_failed

def _enrich_manifest(remote: RemoteRelease, transport: UpdaterTransport, timeout_s: float, cancel_event: Any) -> tuple[RemoteRelease, bool]:
    if not remote.manifest_url or remote.has_manifest:
        return remote, False
    data, rev = _fetch_json(transport, remote.manifest_url, timeout_s=timeout_s, cancel_event=cancel_event)
    _require(_opt_str(data.get('tag')) == remote.tag and _opt_str(data.get('version')) == remote.version and _opt_str(data.get('zip_name')) == remote.zip_name,
             '릴리스 매니페스트가 릴리스 정보와 일치하지 않습니다.', 'Release manifest does not match release metadata.')
    mz, mc = _opt_sha(data.get('zip_sha256')), _opt_sha(data.get('content_sha256'))
    _require((data.get('zip_sha256') is None or mz is not None) and (data.get('content_sha256') is None or mc is not None),
             '릴리스 매니페스트의 SHA-256 해시가 잘못되었습니다.', 'Invalid SHA-256 in release manifest.')
    return replace(remote, manifest_zip_sha256=mz, manifest_content_sha256=mc,
                   manifest_built_at_utc=_opt_str(data.get('built_at_utc')) or None,
                   manifest_git_commit=_opt_str(data.get('git_commit')) or None, has_manifest=True), rev

def _enrich_sha256sums(remote: RemoteRelease, transport: UpdaterTransport, timeout_s: float, cancel_event: Any) -> tuple[RemoteRelease, bool]:
    if not remote.sha256sums_url or remote.sha256sums_zip_sha256 is not None:
        return remote, False
    resp = transport.get_bytes(remote.sha256sums_url, max_bytes=MAX_JSON_BYTES, timeout_s=timeout_s, cancel_event=cancel_event)
    if resp.status != 200:
        raise UpdaterHttpError(t('SHA256SUMS.txt를 가져오지 못했습니다 (HTTP {status}).',
                                 'Failed to fetch SHA256SUMS.txt (HTTP {status}).', status=resp.status),
                               status_code=resp.status, code=f'http_{resp.status}')
    digest = parse_sha256sums(resp.body.decode('utf-8-sig')).get(remote.zip_name)
    _require(digest is not None,
             'SHA256SUMS.txt에서 릴리스 ZIP 해시를 찾지 못했습니다.',
             'SHA256SUMS.txt did not contain an entry for the release ZIP.')
    return replace(remote, sha256sums_zip_sha256=digest), resp.revocation_soft_failed

def _cross_check_zip_digests(remote: RemoteRelease) -> str | None:
    digests = [d for d in (remote.manifest_zip_sha256, remote.sha256sums_zip_sha256, remote.api_zip_sha256) if d]
    _require(len(set(digests)) <= 1, '릴리스 ZIP SHA-256 해시가 출처 간에 서로 다릅니다.', 'Release ZIP SHA-256 digests disagree across sources.')
    return digests[0] if digests else None

def check_for_update(project: Path, *, transport: UpdaterTransport | None = None,
                     timeout_s: float = 15.0, cancel_event: Any = None) -> UpdateCheckResult:
    installed, client, rev_soft, remote = read_installed_build(project), (WinHttpClient() if transport is None else transport), False, None
    try:
        _require(installed.version, '현재 설치 버전을 확인할 수 없습니다.', 'Could not determine the installed version.')
        payload, r1 = _fetch_json(client, LATEST_RELEASE_API_URL, headers=_API_HEADERS, timeout_s=timeout_s, cancel_event=cancel_event)
        rev_soft |= r1
        remote, r2 = _enrich_manifest(parse_github_release(payload), client, timeout_s, cancel_event)
        rev_soft |= r2
        same_sv = compare_semver(installed.version, remote.version) == 0
        if remote.sha256sums_url and (not remote.has_manifest or (same_sv and not remote.manifest_zip_sha256 and not remote.api_zip_sha256)):
            remote, r3 = _enrich_sha256sums(remote, client, timeout_s, cancel_event)
            rev_soft |= r3
        _cross_check_zip_digests(remote)
        status, reason = decide_update(installed, remote)
        return UpdateCheckResult(status, installed, remote, reason, None,
                                 installed.is_portable and status in ('update_available', 'hotfix_available'), rev_soft)
    except Exception as err:
        return UpdateCheckResult('error', installed, remote, '', str(err), False, rev_soft)

def _safe_extract_zip(zip_path: Path, extract_dir: Path, cancel_event: Any = None) -> Path:
    extract_dir.mkdir(parents=True, exist_ok=True)
    root_res = extract_dir.resolve(strict=True)
    file_count = total_bytes = 0
    with zipfile.ZipFile(zip_path, 'r') as zf:
        infos = zf.infolist()
        _require(len(infos) <= MAX_EXTRACTED_FILES, '압축 파일 내 항목 수가 너무 많습니다.', 'Archive contains too many entries.')
        for info in infos:
            _check_cancel(cancel_event)
            raw = info.filename
            _require(raw and '\x00' not in raw and not raw.startswith(('/', '\\')) and not _DRIVE_RE.match(raw),
                     '안전하지 않은 압축 경로가 포함되어 있습니다.', 'Archive contains an unsafe path.')
            _require(((info.external_attr >> 16) & 0o170000) != 0o120000,
                     '압축 파일에 심볼릭 링크가 포함되어 있습니다.', 'Archive contains a symbolic link.')
            parts = [p for p in re.split(r'[/\\]', raw) if p]
            _require(parts and not any(p in ('.', '..') for p in parts),
                     '안전하지 않은 압축 경로가 포함되어 있습니다.', 'Archive contains an unsafe path.')
            dest = (root_res / PurePosixPath(*parts)).resolve(strict=False)
            _require(dest.is_relative_to(root_res), '압축 해제 경로가 대상 폴더를 벗어납니다.', 'Archive entry escapes extraction directory.')
            if info.is_dir() or raw.endswith(('/', '\\')):
                dest.mkdir(parents=True, exist_ok=True)
                continue
            file_count += 1
            _require(file_count <= MAX_EXTRACTED_FILES and total_bytes + max(0, info.file_size) <= MAX_EXTRACTED_BYTES,
                     '압축 해제 크기가 허용 한도를 초과했습니다.', 'Extracted archive exceeds size or file limit.')
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, 'r') as src, dest.open('wb') as dst:
                while chunk := src.read(_EXTRACT_CHUNK):
                    _check_cancel(cancel_event)
                    total_bytes += len(chunk)
                    _require(total_bytes <= MAX_EXTRACTED_BYTES, '압축 해제 크기가 허용 한도를 초과했습니다.', 'Extracted archive exceeds size limit.')
                    dst.write(chunk)
    top = list(extract_dir.iterdir())
    payload = extract_dir if (extract_dir / PORTABLE_BUILD_INFO_NAME).is_file() else (top[0] if len(top) == 1 and top[0].is_dir() else None)
    _require(payload is not None and (payload / PORTABLE_BUILD_INFO_NAME).is_file() and (payload / 'access_gui.py').is_file(),
             '포터블 압축 파일 구조가 올바르지 않거나 필수 파일이 없습니다.', 'Invalid portable archive layout or missing required files.')
    _require(not any(e.name.casefold() in {'runtime', '.git'} or e.name.casefold().startswith((BACKUP_PREFIX.casefold(), STAGE_PREFIX.casefold()))
                     for e in payload.iterdir()),
             '압축 파일에 허용되지 않은 최상위 항목이 있습니다.', 'Archive contains a disallowed top-level entry.')
    return payload

def _stage_runner(payload_dir: Path, staging_root: Path) -> tuple[Path, Path]:
    src_py = payload_dir / 'python'
    _require(src_py.is_dir() and ((src_py / 'pythonw.exe').is_file() or (src_py / 'python.exe').is_file()),
             '압축 파일에 내장 Python 런타임이 없습니다.', 'Archive is missing the bundled Python runtime.')
    dst_py = staging_root / 'runner' / 'python'
    def _ignore(directory: str, names: list[str]) -> set[str]:
        skip = {n for n in names if n in {'__pycache__', '.pytest_cache'}}
        return (skip | {'site-packages'}) if Path(directory).name.casefold() == 'lib' else skip
    shutil.copytree(src_py, dst_py, symlinks=False, ignore=_ignore)
    script_dst = staging_root / 'runner' / 'updater_apply.py'
    shutil.copy2(Path(__file__).with_name('updater_apply.py'), script_dst)
    return (dst_py / 'pythonw.exe' if (dst_py / 'pythonw.exe').is_file() else dst_py / 'python.exe'), script_dst

def download_and_stage_update(
    result: UpdateCheckResult, *, transport: UpdaterTransport | None = None, staging_parent: Path | None = None,
    progress_cb: Callable[[int, int | None], None] | None = None, cancel_event: Any = None,
) -> StagedUpdate:
    _require(result.can_apply and result.remote is not None, '적용할 수 있는 업데이트가 없습니다.', 'No applicable update is available.')
    client, rev_soft, remote, staging_root = (WinHttpClient() if transport is None else transport), result.revocation_soft_failed, result.remote, None
    try:
        _check_cancel(cancel_event)
        remote, r_m = _enrich_manifest(remote, client, 20.0, cancel_event)
        remote, r_s = _enrich_sha256sums(remote, client, 20.0, cancel_event)
        rev_soft |= r_m or r_s
        expected_zip = _cross_check_zip_digests(remote)
        _require(expected_zip, '검증할 수 있는 릴리스 SHA-256 해시가 없습니다.', 'No verified release SHA-256 digest is available.')
        staging_root = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=str(staging_parent) if staging_parent else None))
        zip_path = staging_root / remote.zip_name
        resp = client.download_file(remote.zip_url, zip_path, max_bytes=MAX_DOWNLOAD_BYTES, timeout_s=60.0,
                                    progress_cb=progress_cb, cancel_event=cancel_event)
        rev_soft |= resp.revocation_soft_failed
        _require(remote.zip_size <= 0 or resp.bytes_read == remote.zip_size, '다운로드한 파일 크기가 일치하지 않습니다.', 'Downloaded file size mismatch.')
        _require(resp.sha256.lower() == expected_zip, '다운로드한 파일의 SHA-256 해시가 일치하지 않습니다.', 'Downloaded ZIP SHA-256 mismatch.')
        payload_dir = _safe_extract_zip(zip_path, staging_root / 'extract', cancel_event=cancel_event)
        _check_cancel(cancel_event)
        actual_sha = compute_content_sha256(payload_dir)
        _check_cancel(cancel_event)
        _require(not remote.manifest_content_sha256 or actual_sha == remote.manifest_content_sha256.lower(),
                 '추출된 파일의 콘텐츠 해시가 매니페스트와 다릅니다.', 'Extracted content SHA-256 mismatch against manifest.')
        info = read_json(payload_dir / PORTABLE_BUILD_INFO_NAME, encoding='utf-8-sig')
        _require(isinstance(info, dict) and _opt_str(info.get('version')) == remote.version,
                 '추출된 빌드 버전이 릴리스와 일치하지 않습니다.', 'Extracted build version does not match release.')
        _require(info.get('content_sha256') is None or _opt_sha(info.get('content_sha256')) == actual_sha,
                 '추출된 파일의 콘텐츠 해시가 빌드 정보와 다릅니다.', 'Extracted content SHA-256 mismatch against build info.')
        applier_py, applier_script = _stage_runner(payload_dir, staging_root)
        _check_cancel(cancel_event)
        done_file, receipt_file, is_hotfix = staging_root / 'update-done.json', staging_root / 'receipt.json', result.status == 'hotfix_available'
        atomic_json(receipt_file, {
            'tag': remote.tag, 'version': remote.version, 'zip_name': remote.zip_name,
            'zip_sha256': expected_zip, 'content_sha256': actual_sha,
            'built_at_utc': remote.manifest_built_at_utc or _opt_str(info.get('built_at_utc')) or remote.published_at_utc,
            'git_commit': remote.manifest_git_commit or _opt_str(info.get('git_commit')),
            'applied_at_utc': utc_now(), 'is_hotfix': is_hotfix,
        })
        return StagedUpdate(staging_root, payload_dir, zip_path, applier_py, applier_script, done_file, receipt_file,
                            remote, expected_zip, actual_sha, is_hotfix, rev_soft)
    except Exception as err:
        if staging_root is not None:
            shutil.rmtree(staging_root, ignore_errors=True)
        if isinstance(err, UpdateCancelledError):
            raise
        if (isinstance(err, UpdaterHttpError) and err.code == 'cancelled') or _is_cancelled(cancel_event):
            raise UpdateCancelledError(str(err) or pick('업데이트가 취소되었습니다.', 'Update cancelled.')) from err
        raise err if isinstance(err, UpdateError) else UpdateError(str(err)) from err

def is_install_dir_writable(project: Path) -> bool:
    probe = Path(project) / f'.eda-write-probe-{uuid.uuid4().hex[:8]}'
    try:
        probe.open('xb').close()
        return True
    except OSError:
        return False
    finally:
        with suppress(OSError):
            probe.unlink(missing_ok=True)

class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD), ('fMask', wintypes.ULONG), ('hwnd', wintypes.HWND),
        ('lpVerb', wintypes.LPCWSTR), ('lpFile', wintypes.LPCWSTR), ('lpParameters', wintypes.LPCWSTR),
        ('lpDirectory', wintypes.LPCWSTR), ('nShow', ctypes.c_int), ('hInstApp', wintypes.HINSTANCE),
        ('lpIDList', ctypes.c_void_p), ('lpClass', wintypes.LPCWSTR), ('hkeyClass', wintypes.HKEY),
        ('dwHotKey', wintypes.DWORD), ('hMonitor', wintypes.HANDLE), ('hProcess', wintypes.HANDLE),
    ]

def _default_shell_execute(verb: str, file_path: str, params: str, directory: str, show_cmd: int) -> tuple[bool, int, int, Any]:
    if os.name != 'nt':
        return False, 0, 50, None
    s32, k32 = ctypes.WinDLL('shell32', use_last_error=True), _load_kernel32()
    s32.ShellExecuteExW.argtypes, s32.ShellExecuteExW.restype = [ctypes.POINTER(_SHELLEXECUTEINFOW)], wintypes.BOOL
    k32.GetProcessId.argtypes, k32.GetProcessId.restype = [wintypes.HANDLE], wintypes.DWORD
    sei = _SHELLEXECUTEINFOW(cbSize=ctypes.sizeof(_SHELLEXECUTEINFOW), fMask=_SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_NOASYNC,
                             lpVerb=verb, lpFile=file_path, lpParameters=params, lpDirectory=directory, nShow=show_cmd)
    if not s32.ShellExecuteExW(ctypes.byref(sei)):
        return False, 0, ctypes.get_last_error(), None
    return True, (int(k32.GetProcessId(sei.hProcess)) if sei.hProcess else 0), 0, sei.hProcess

def launch_update_applier(
    project: Path, staged: StagedUpdate, *, current_pid: int | None = None, install_root: str | None = None,
    force_uac: bool | None = None, popen_fn: Callable[..., Any] = subprocess.Popen,
    shell_execute_fn: Callable[..., Any] | None = None,
) -> UpdateApplyLaunchResult:
    project, pid = Path(project), (os.getpid() if current_pid is None else int(current_pid))
    need_uac = (not is_install_dir_writable(project)) if force_uac is None else bool(force_uac)
    pop_kw = {'cwd': str(staged.staging_root), 'env': _sanitized_env(), 'stdin': subprocess.DEVNULL,
              'close_fds': True, 'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0}
    extra = ['--install-root', install_root] if install_root else []
    apply_args = [
        '-I', '-X', 'utf8',
        str(staged.applier_script), '--apply', '--target', str(project), '--source', str(staged.payload_dir),
        '--expected-content-sha256', staged.content_sha256, '--wait-pid', str(pid),
        '--done-file', str(staged.done_file), '--receipt-file', str(staged.receipt_file),
        '--staging-root', str(staged.staging_root), *extra,
    ]
    if not need_uac:
        try:
            popen_fn([str(staged.applier_python), *apply_args], **pop_kw)
            return UpdateApplyLaunchResult(True, False, False, done_file=staged.done_file)
        except OSError as err:
            return UpdateApplyLaunchResult(False, False, False, error=str(err))
    res = (_default_shell_execute if shell_execute_fn is None else shell_execute_fn)(
        'runas', str(staged.applier_python), subprocess.list2cmdline([*apply_args, '--elevated', '--no-relaunch']),
        str(staged.staging_root), 0,
    )
    ok, elevated_pid, err_code, handle = res if len(res) == 4 else (*res, None)
    try:
        if not ok:
            if err_code == _ERROR_CANCELLED:
                return UpdateApplyLaunchResult(False, True, True, pick('관리자 권한 승인이 취소되었습니다.', 'Administrator elevation was cancelled.'))
            return UpdateApplyLaunchResult(False, False, True, t('관리자 권한 실행에 실패했습니다 (오류 {err}).', 'Failed to launch elevated applier (error {err}).', err=err_code))
        waiter_cmd = [
            str(staged.applier_python), '-I', '-X', 'utf8', str(staged.applier_script), '--wait-relaunch', '--target', str(project),
            '--done-file', str(staged.done_file), '--staging-root', str(staged.staging_root),
            '--elevated-pid', str(elevated_pid), '--wait-pid', str(pid), *extra,
        ]
        try:
            popen_fn(waiter_cmd, **pop_kw)
            return UpdateApplyLaunchResult(True, False, True, done_file=staged.done_file)
        except OSError as err:
            return UpdateApplyLaunchResult(True, False, True, str(err), staged.done_file)
    finally:
        if shell_execute_fn is None and handle and os.name == 'nt':
            _load_kernel32().CloseHandle(handle)

def _remove_staging_dir_if_safe(path: Path) -> bool:
    with suppress(OSError):
        temp_root, resolved = Path(tempfile.gettempdir()).resolve(strict=False), path.resolve(strict=False)
        if path.name.startswith(_STAGING_PREFIX) and not _is_link_or_junction(path) and resolved.is_relative_to(temp_root) and resolved != temp_root:
            shutil.rmtree(path, ignore_errors=True)
            return not path.exists()
    return False

def consume_update_result_file(result_file: Path | None) -> dict[str, Any] | None:
    if result_file is None or not (path := Path(result_file)).is_file():
        return None
    data = _read_dict_json(path, encoding='utf-8') or None
    with suppress(OSError):
        path.unlink(missing_ok=True)
    if data is None:
        return None
    staging_raw = data.get('staging_root')
    if isinstance(staging_raw, str) and staging_raw:
        _remove_staging_dir_if_safe(Path(staging_raw))
    elif path.parent.name.startswith(_STAGING_PREFIX):
        _remove_staging_dir_if_safe(path.parent)
    return data

def cleanup_stale_staging_dirs(max_age_s: float = 3600.0) -> int:
    temp_root, now, removed = Path(tempfile.gettempdir()), time.time(), 0
    with suppress(OSError):
        for entry in temp_root.iterdir():
            if entry.name.startswith(_STAGING_PREFIX) and not _is_link_or_junction(entry) and entry.is_dir():
                with suppress(OSError):
                    if now - entry.stat().st_mtime >= max_age_s and _remove_staging_dir_if_safe(entry):
                        removed += 1
    return removed

def format_update_check_summary(result: UpdateCheckResult) -> str:
    parts: list[str] = []
    if result.status == 'error':
        parts.append(t('업데이트 확인에 실패했습니다: {err}', 'Update check failed: {err}', err=result.error or pick('알 수 없는 오류', 'Unknown error')))
    elif result.status == 'up_to_date':
        parts.append(t('최신 버전을 사용 중입니다 (v{ver}).', 'You are up to date (v{ver}).', ver=_strip_v(result.installed.version)))
    elif result.status == 'hotfix_available' and result.remote is not None:
        parts.append(t('같은 버전(v{ver})의 새 핫픽스 빌드가 있습니다.', 'A newer hotfix build is available for v{ver}.', ver=result.remote.version))
    elif result.status == 'update_available' and result.remote is not None:
        parts.append(t('새 업데이트가 있습니다: v{cur} -> v{new}.', 'A new update is available: v{cur} -> v{new}.', cur=_strip_v(result.installed.version), new=result.remote.version))
    if result.status in ('update_available', 'hotfix_available') and not result.can_apply:
        parts.append(pick('포터블 설치가 아니므로 수동으로 업데이트해야 합니다.', 'This is not a portable install; please update manually.'))
    if result.revocation_soft_failed:
        parts.append(pick('참고: 인증서 폐기 확인 서버에 연결하지 못해 기본 TLS 검증만 수행했습니다.', 'Note: Certificate revocation server was unreachable; basic TLS verification succeeded.'))
    return ' '.join(parts)

def format_update_result_message(payload: Mapping[str, Any]) -> str:
    ver = _opt_str(payload.get('version')) or _strip_v(_opt_str(payload.get('tag')))
    if payload.get('ok'):
        if payload.get('is_hotfix'):
            return t('v{ver} 핫픽스 업데이트가 완료되었습니다.', 'Hotfix update to v{ver} is complete.', ver=ver) if ver else pick('핫픽스 업데이트가 완료되었습니다.', 'Hotfix update is complete.')
        return t('v{ver} 업데이트가 완료되었습니다.', 'Update to v{ver} is complete.', ver=ver) if ver else pick('업데이트가 완료되었습니다.', 'Update is complete.')
    err = _opt_str(payload.get('error')) or pick('알 수 없는 오류', 'Unknown error')
    if payload.get('rolled_back'):
        return t('업데이트에 실패하여 이전 버전으로 복구했습니다: {err}', 'Update failed and was rolled back to the previous version: {err}', err=err)
    return t('업데이트에 실패했습니다: {err}', 'Update failed: {err}', err=err)

def update_check_exit_code(result: UpdateCheckResult) -> int:
    return EXIT_UP_TO_DATE if result.status == 'up_to_date' else (EXIT_UPDATE_AVAILABLE if result.status in ('update_available', 'hotfix_available') else EXIT_ERROR)
