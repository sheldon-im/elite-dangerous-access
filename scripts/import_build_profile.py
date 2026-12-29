"""Fail-closed Tier 3 BuildProfile importer for EliteDangerousAccess.

Validates an exported Tier 3 ``BuildProfile`` JSON payload (file size <= 256 KiB,
strict JSON without NaN/Infinity, ``validate_profile_dict`` schema +
``content_sha256`` verification, ``is_valid_build_id``, and anti-leak checks
rejecting raw ``.abc``, Frontier localisation tables, and personal Windows user
paths), prints a deterministic semantic diff against the existing bundled profile
(or ``new_profile``), and writes canonical LF-only JSON to
``native/core/profiles/<build_id>.json`` unless ``--dry-run`` is set.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from native.core.build_profiles import (  # noqa: E402
    BUNDLED_PROFILES_DIR,
    BuildProfile,
    BuildProfileError,
    MAX_PROFILE_BYTES,
    is_valid_build_id,
    load_build_profile_from_file,
    validate_profile_dict,
)

_FORBIDDEN_KEY_MARKERS: tuple[str, ...] = (
    'raw_abc',
    'abc_bytes',
    'abc_bytecode',
    'do_abc',
    'doabc',
    'localisation_strings',
    'raw_localisation',
    'loc_strings',
    'fgdk_text',
    'raw_text_table',
)
_FORBIDDEN_USER_PATH_RE = re.compile(
    r'[A-Za-z]:[\\/]Users[\\/](?!<user>|<name>|example|test)[A-Za-z0-9._\-]+',
    re.IGNORECASE,
)
_FORBIDDEN_ASSET_PAYLOAD_RE = re.compile(
    r'(?:FGDK:(?:Text:txt|GFx4:gfx)|\.(?:abc|swf)\b|\bDoABC2?\b)',
    re.IGNORECASE,
)
_FRONTIER_LOC_TOKEN_RE = re.compile(r'\$[A-Za-z0-9_#:-]+;')


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 for ch in text)


def _reject_json_constant(token: str) -> Any:
    raise BuildProfileError(f'invalid_json_constant:{token}')


def _scan_forbidden_payload(value: Any, *, path: str = '$') -> None:
    """Reject personal paths, raw .abc markers, or localisation payload leaks."""
    if isinstance(value, Mapping):
        for raw_key, child in sorted(value.items(), key=lambda item: str(item[0])):
            if not isinstance(raw_key, str):
                raise BuildProfileError(f'non_string_key:{path}')
            lowered = raw_key.lower()
            for marker in _FORBIDDEN_KEY_MARKERS:
                if marker in lowered:
                    raise BuildProfileError(f'forbidden_key:{path}.{raw_key}')
            if _has_control_chars(raw_key):
                raise BuildProfileError(f'forbidden_control_char_key:{path}.{raw_key}')
            if _FORBIDDEN_USER_PATH_RE.search(raw_key):
                raise BuildProfileError(f'forbidden_user_path_key:{path}.{raw_key}')
            if _FORBIDDEN_ASSET_PAYLOAD_RE.search(raw_key):
                raise BuildProfileError(f'forbidden_asset_marker_key:{path}.{raw_key}')
            if _FRONTIER_LOC_TOKEN_RE.search(raw_key):
                raise BuildProfileError(f'forbidden_frontier_token_key:{path}.{raw_key}')
            _scan_forbidden_payload(child, path=f'{path}.{raw_key}')
        return
    if isinstance(value, list):
        for idx, item in enumerate(value):
            _scan_forbidden_payload(item, path=f'{path}[{idx}]')
        return
    if isinstance(value, str):
        if _has_control_chars(value):
            raise BuildProfileError(f'forbidden_control_char_value:{path}')
        if _FORBIDDEN_USER_PATH_RE.search(value):
            raise BuildProfileError(f'forbidden_user_path_value:{path}')
        if _FORBIDDEN_ASSET_PAYLOAD_RE.search(value):
            raise BuildProfileError(f'forbidden_asset_marker_value:{path}')
        if _FRONTIER_LOC_TOKEN_RE.search(value):
            raise BuildProfileError(f'forbidden_frontier_token_value:{path}')


def load_and_validate_tier3_json(input_path: Path) -> BuildProfile:
    """Read, size-check, strict-parse, anti-leak scan, and validate a Tier 3 JSON."""
    try:
        if not input_path.is_file():
            raise BuildProfileError('input_not_regular_file')
        with input_path.open('rb') as fh:
            raw_bytes = fh.read(MAX_PROFILE_BYTES + 1)
    except BuildProfileError:
        raise
    except OSError as exc:
        raise BuildProfileError(f'unreadable_input:{exc}') from exc

    if len(raw_bytes) <= 0 or len(raw_bytes) > MAX_PROFILE_BYTES:
        raise BuildProfileError(f'invalid_profile_size:{len(raw_bytes)}')
    try:
        text = raw_bytes.decode('utf-8')
        raw = json.loads(text, parse_constant=_reject_json_constant)
    except BuildProfileError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise BuildProfileError(f'malformed_profile_json:{exc}') from exc

    _scan_forbidden_payload(raw)
    profile = validate_profile_dict(raw)
    if not is_valid_build_id(profile.build_id):
        raise BuildProfileError('invalid_build_id')
    return profile


def _format_scalar(val: Any) -> str:
    return json.dumps(val, sort_keys=True, ensure_ascii=True)


def _diff_values(prefix: str, old_val: Any, new_val: Any, lines: list[str]) -> None:
    if old_val == new_val:
        return
    if isinstance(old_val, Mapping) and isinstance(new_val, Mapping):
        all_keys = sorted(set(old_val.keys()) | set(new_val.keys()))
        for key in all_keys:
            child_path = f'{prefix}.{key}' if prefix else str(key)
            if key not in old_val:
                lines.append(f'+ {child_path}: {_format_scalar(new_val[key])}')
            elif key not in new_val:
                lines.append(f'- {child_path}: {_format_scalar(old_val[key])}')
            else:
                _diff_values(child_path, old_val[key], new_val[key], lines)
        return
    if (
        isinstance(old_val, list)
        and isinstance(new_val, list)
        and all(isinstance(x, Mapping) and 'name' in x for x in old_val + new_val)
    ):
        old_by_name = {str(item['name']): item for item in old_val}
        new_by_name = {str(item['name']): item for item in new_val}
        for name in sorted(set(old_by_name.keys()) | set(new_by_name.keys())):
            child_path = f'{prefix}[{name}]'
            if name not in old_by_name:
                lines.append(f'+ {child_path}: {_format_scalar(new_by_name[name])}')
            elif name not in new_by_name:
                lines.append(f'- {child_path}: {_format_scalar(old_by_name[name])}')
            else:
                _diff_values(child_path, old_by_name[name], new_by_name[name], lines)
        return
    lines.append(f'~ {prefix}: {_format_scalar(old_val)} -> {_format_scalar(new_val)}')


def compute_semantic_diff(
    existing_profile: BuildProfile | None,
    new_profile: BuildProfile,
) -> list[str]:
    """Return deterministic semantic diff lines comparing ``existing_profile`` and ``new_profile``."""
    if existing_profile is None:
        return [
            f'new_profile: build_id={new_profile.build_id} '
            f'game_version={new_profile.game_version or "unknown"}'
        ]
    diff_lines: list[str] = []
    _diff_values('', existing_profile.to_body_dict(), new_profile.to_body_dict(), diff_lines)
    if not diff_lines:
        return [f'no_changes: build_id={new_profile.build_id}']
    return diff_lines


def import_build_profile(
    input_path: Path,
    *,
    out_dir: Path = BUNDLED_PROFILES_DIR,
    dry_run: bool = False,
) -> tuple[BuildProfile, Path, list[str]]:
    """Validate ``input_path``, compute semantic diff, and write canonical JSON unless ``dry_run``."""
    profile = load_and_validate_tier3_json(input_path)
    target_path = Path(out_dir) / f'{profile.build_id}.json'

    existing_profile: BuildProfile | None = None
    existing_invalid_reason: str | None = None
    if target_path.exists():
        if not target_path.is_file():
            raise BuildProfileError('target_not_regular_file')
        try:
            existing_profile = load_build_profile_from_file(
                target_path,
                expected_build_id=profile.build_id,
            )
        except BuildProfileError as exc:
            existing_invalid_reason = str(exc)

    if existing_invalid_reason is not None:
        diff_lines = [f'replace_invalid_existing: {existing_invalid_reason}']
    else:
        diff_lines = compute_semantic_diff(existing_profile, profile)

    if not dry_run:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        canonical_bytes = profile.to_canonical_json().encode('utf-8')
        target_path.write_bytes(canonical_bytes)

    return profile, target_path, diff_lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Validate and import a Tier 3 BuildProfile JSON into native/core/profiles/.',
    )
    parser.add_argument('--input', required=True, help='Path to exported Tier 3 BuildProfile JSON')
    parser.add_argument(
        '--out-dir',
        default=str(BUNDLED_PROFILES_DIR),
        help='Target profile directory (default: native/core/profiles/)',
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Validate and print semantic diff without writing target file',
    )
    args = parser.parse_args(argv)

    try:
        profile, target_path, diff_lines = import_build_profile(
            Path(args.input),
            out_dir=Path(args.out_dir),
            dry_run=args.dry_run,
        )
    except BuildProfileError as exc:
        print(f'BuildProfile import rejected: {exc}', file=sys.stderr)
        return 1

    mode = 'dry-run' if args.dry_run else 'imported'
    print(f'{mode}: {target_path} (build_id={profile.build_id}, sha256={profile.content_sha256})')
    for line in diff_lines:
        print(f'  {line}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
