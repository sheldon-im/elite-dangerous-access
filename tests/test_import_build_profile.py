"""Offline fail-closed tests for scripts/import_build_profile.py."""
from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
for entry in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import import_build_profile  # noqa: E402
from native.core.build_profiles import (  # noqa: E402
    BuildProfileError,
    MAX_PROFILE_BYTES,
    compute_content_sha256,
    load_build_profile,
    load_build_profile_from_file,
)

BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
NEW_BUILD = '3' * 64


def _make_base_dict(build_id: str = NEW_BUILD) -> dict:
    base = load_build_profile(BUILD_4502)
    assert base is not None
    doc = copy.deepcopy(base.to_dict())
    doc['build_id'] = build_id
    doc['content_sha256'] = compute_content_sha256(doc)
    return doc


class ImportBuildProfileTests(unittest.TestCase):
    def test_imports_valid_profile_with_lf_bytes_and_new_profile_diff(self) -> None:
        doc = _make_base_dict(NEW_BUILD)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'tier3.json'
            out_dir = root / 'profiles'
            # Deliberately write CRLF non-canonical formatting in input.
            src.write_text(json.dumps(doc, indent=4).replace('\n', '\r\n'), encoding='utf-8')

            stdout = io.StringIO()
            with patch('sys.stdout', stdout):
                rc = import_build_profile.main([
                    '--input', str(src),
                    '--out-dir', str(out_dir),
                ])
            self.assertEqual(rc, 0)
            out_text = stdout.getvalue()
            self.assertIn('new_profile', out_text)
            self.assertIn(NEW_BUILD, out_text)

            target = out_dir / f'{NEW_BUILD}.json'
            self.assertTrue(target.is_file())
            raw_bytes = target.read_bytes()
            self.assertNotIn(b'\r', raw_bytes)
            loaded = load_build_profile_from_file(target, expected_build_id=NEW_BUILD)
            self.assertEqual(raw_bytes, loaded.to_canonical_json().encode('utf-8'))

    def test_dry_run_does_not_write_and_prints_semantic_diff(self) -> None:
        doc_v1 = _make_base_dict(NEW_BUILD)
        doc_v2 = copy.deepcopy(doc_v1)
        doc_v2['scalars']['radar_visible_offset'] = '0x2f8'
        doc_v2['struct_offsets']['radar_visible_offset'] = '0x2f8'
        doc_v2['content_sha256'] = compute_content_sha256(doc_v2)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / 'profiles'
            src_v1 = root / 'v1.json'
            src_v2 = root / 'v2.json'
            src_v1.write_text(json.dumps(doc_v1), encoding='utf-8')
            src_v2.write_text(json.dumps(doc_v2), encoding='utf-8')

            # Dry run on missing target writes nothing.
            self.assertEqual(
                import_build_profile.main([
                    '--input', str(src_v1),
                    '--out-dir', str(out_dir),
                    '--dry-run',
                ]),
                0,
            )
            self.assertFalse((out_dir / f'{NEW_BUILD}.json').exists())

            # Real import v1, then dry-run v2 shows semantic diff and preserves v1 on disk.
            self.assertEqual(
                import_build_profile.main(['--input', str(src_v1), '--out-dir', str(out_dir)]),
                0,
            )
            stdout = io.StringIO()
            with patch('sys.stdout', stdout):
                rc = import_build_profile.main([
                    '--input', str(src_v2),
                    '--out-dir', str(out_dir),
                    '--dry-run',
                ])
            self.assertEqual(rc, 0)
            diff_out = stdout.getvalue()
            self.assertIn('scalars.radar_visible_offset', diff_out)
            self.assertIn('0x2f0', diff_out)
            self.assertIn('0x2f8', diff_out)

            loaded = load_build_profile_from_file(out_dir / f'{NEW_BUILD}.json', expected_build_id=NEW_BUILD)
            self.assertEqual(loaded.scalars['radar_visible_offset'], 0x2F0)

    def test_rejects_oversized_nan_bad_sha_bad_build_id_and_leaks_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / 'profiles'

            # 1. Oversized (> 256 KiB)
            oversized = root / 'big.json'
            oversized.write_bytes(b' ' * (MAX_PROFILE_BYTES + 1))
            with self.assertRaisesRegex(BuildProfileError, 'invalid_profile_size'):
                import_build_profile.load_and_validate_tier3_json(oversized)

            # 2. NaN / Infinity
            for const in ('NaN', 'Infinity', '-Infinity'):
                bad_const = root / f'{const}.json'
                bad_const.write_text(f'{{"schema_version": 1, "bad": {const}}}', encoding='utf-8')
                with self.assertRaisesRegex(BuildProfileError, 'invalid_json_constant'):
                    import_build_profile.load_and_validate_tier3_json(bad_const)

            # 3. Tampered content_sha256
            bad_sha = _make_base_dict(NEW_BUILD)
            bad_sha['scalars']['radar_visible_offset'] = '0x2d0'
            bad_sha_path = root / 'bad_sha.json'
            bad_sha_path.write_text(json.dumps(bad_sha), encoding='utf-8')
            with self.assertRaisesRegex(BuildProfileError, 'content_sha256_mismatch'):
                import_build_profile.load_and_validate_tier3_json(bad_sha_path)

            # 4. Invalid build_id
            bad_bid = _make_base_dict(NEW_BUILD)
            bad_bid['build_id'] = 'Z' * 64
            bad_bid['content_sha256'] = compute_content_sha256(bad_bid)
            bad_bid_path = root / 'bad_bid.json'
            bad_bid_path.write_text(json.dumps(bad_bid), encoding='utf-8')
            with self.assertRaisesRegex(BuildProfileError, 'invalid_build_id'):
                import_build_profile.load_and_validate_tier3_json(bad_bid_path)

            # 5. Anti-leak checks: raw .abc/.swf/FGDK/DoABC/DoABC2, Frontier tokens, control bytes, user path, forbidden key
            leak_cases = [
                ('game_version', '4.5.0.2-foo.abc', 'forbidden_asset_marker_value'),
                ('game_version', '4.5.0.2 movie.swf', 'forbidden_asset_marker_value'),
                ('game_version', 'FGDK:Text:txt leak', 'forbidden_asset_marker_value'),
                ('game_version', 'FGDK:GFx4:gfx leak', 'forbidden_asset_marker_value'),
                ('game_version', 'DoABC payload', 'forbidden_asset_marker_value'),
                ('game_version', '4.5.0.2 DoABC2 payload', 'forbidden_asset_marker_value'),
                ('game_version', '$Market_Commodity;', 'forbidden_frontier_token_value'),
                ('game_version', '$UI_Title;', 'forbidden_frontier_token_value'),
                ('game_version', '\x10\x00\x2e\x00', 'forbidden_control_char_value'),
                ('game_version', r'C:\Users\alice\dump.json', 'forbidden_user_path_value'),
            ]
            for field, bad_val, expected_err in leak_cases:
                doc = _make_base_dict(NEW_BUILD)
                doc[field] = bad_val
                doc['content_sha256'] = compute_content_sha256(doc)
                p = root / 'leak.json'
                p.write_text(json.dumps(doc), encoding='utf-8')
                with self.subTest(bad_val=bad_val):
                    with self.assertRaisesRegex(BuildProfileError, expected_err):
                        import_build_profile.load_and_validate_tier3_json(p)

            key_leak_cases = [
                ('raw_abc', 'forbidden_key'),
                ('localisation_strings', 'forbidden_key'),
                ('$UI_Title;', 'forbidden_frontier_token_key'),
                ('bad\x00key', 'forbidden_control_char_key'),
            ]
            for bad_key, expected_err in key_leak_cases:
                doc = _make_base_dict(NEW_BUILD)
                doc[bad_key] = 'x'
                doc['content_sha256'] = compute_content_sha256(doc)
                p = root / 'key_leak.json'
                p.write_text(json.dumps(doc), encoding='utf-8')
                with self.subTest(bad_key=bad_key):
                    with self.assertRaisesRegex(BuildProfileError, expected_err):
                        import_build_profile.load_and_validate_tier3_json(p)

            # 6. Bundled 4.5.0.2 profile passes Tier 3 validation cleanly.
            bundled_path = REPO_ROOT / 'native' / 'core' / 'profiles' / f'{BUILD_4502}.json'
            bundled_profile = import_build_profile.load_and_validate_tier3_json(bundled_path)
            self.assertEqual(bundled_profile.build_id, BUILD_4502)

            # CLI exit code 1 and no output written on failure.
            self.assertEqual(
                import_build_profile.main(['--input', str(bad_sha_path), '--out-dir', str(out_dir)]),
                1,
            )
            self.assertFalse(out_dir.exists())


if __name__ == '__main__':
    unittest.main()
