"""Offline unit tests for scripts/check_pr_hygiene.py."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_pr_hygiene  # noqa: E402


def _git(root: Path, *args: str) -> str:
    res = subprocess.run(
        ['git', '-C', str(root), *args],
        text=True,
        capture_output=True,
        encoding='utf-8',
        check=True,
    )
    return res.stdout.strip()


def _init_repo(root: Path, *, with_research: bool = False) -> str:
    _git(root, 'init', '-b', 'main')
    _git(root, 'config', 'user.email', 'test@example.com')
    _git(root, 'config', 'user.name', 'Test User')
    (root / 'src' / 'pkg').mkdir(parents=True)
    (root / 'native').mkdir(parents=True)
    (root / 'README.md').write_text('# EN\n', encoding='utf-8')
    (root / 'README-kr.md').write_text('# KO\n', encoding='utf-8')
    if with_research:
        (root / 'research.py').write_text('# internal marker\n', encoding='utf-8')
    _git(root, 'add', '.')
    _git(root, 'commit', '-m', 'init')
    return _git(root, 'rev-parse', 'HEAD')


class PRHygieneTests(unittest.TestCase):
    def test_clean_paired_docs_and_small_module_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            (root / 'README.md').write_text('# EN\nUpdated\n', encoding='utf-8')
            (root / 'README-kr.md').write_text('# KO\n업데이트\n', encoding='utf-8')
            (root / 'src' / 'pkg' / 'small.py').write_text('x = 1\n', encoding='utf-8')
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'clean')
            head = _git(root, 'rev-parse', 'HEAD')
            self.assertEqual(check_pr_hygiene.check_hygiene(root, base, head), [])

    def test_line_limit_and_legacy_mega_module_ratchet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            legacy = root / 'src' / 'pkg' / 'legacy_big.py'
            legacy.write_text('a = 1\n' * 850, encoding='utf-8')
            crossed = root / 'src' / 'pkg' / 'crossed.py'
            crossed.write_text('c = 1\n' * 795, encoding='utf-8')
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'add legacy and near-limit')
            base = _git(root, 'rev-parse', 'HEAD')

            # Shrinking legacy passes; new >800 module and <=800 crossing 800 fail [line-limit].
            legacy.write_text('a = 1\n' * 845, encoding='utf-8')
            crossed.write_text('c = 1\n' * 805, encoding='utf-8')
            (root / 'src' / 'pkg' / 'too_big.py').write_text('x = 1\n' * 805, encoding='utf-8')
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'shrink legacy and cross limit')
            head = _git(root, 'rev-parse', 'HEAD')
            viols = check_pr_hygiene.check_hygiene(root, base, head)
            self.assertTrue(any('[line-limit]' in v and 'too_big.py' in v for v in viols), viols)
            self.assertTrue(any('[line-limit]' in v and 'crossed.py' in v for v in viols), viols)
            self.assertFalse(any('legacy_big.py' in v for v in viols), viols)

            # Small edit within +20 tolerance on legacy >800 file passes.
            legacy.write_text('a = 1\n' * 860, encoding='utf-8')
            _git(root, 'add', 'src/pkg/legacy_big.py')
            _git(root, 'commit', '-m', 'small legacy edit')
            head_ok = _git(root, 'rev-parse', 'HEAD')
            viols_ok = check_pr_hygiene.check_hygiene(root, base, head_ok)
            self.assertFalse(any('legacy_big.py' in v for v in viols_ok), viols_ok)

            # Growth exceeding +20 tolerance on legacy >800 file fails [line-ratchet].
            legacy.write_text('a = 1\n' * 875, encoding='utf-8')
            _git(root, 'add', 'src/pkg/legacy_big.py')
            _git(root, 'commit', '-m', 'grow legacy beyond tolerance')
            head_bad = _git(root, 'rev-parse', 'HEAD')
            viols_bad = check_pr_hygiene.check_hygiene(root, base, head_bad)
            self.assertTrue(any('[line-ratchet]' in v and 'legacy_big.py' in v for v in viols_bad), viols_bad)

    def test_bilingual_doc_drift_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            (root / 'README.md').write_text('# EN\nOnly EN changed\n', encoding='utf-8')
            _git(root, 'add', 'README.md')
            _git(root, 'commit', '-m', 'en only')
            head = _git(root, 'rev-parse', 'HEAD')
            viols = check_pr_hygiene.check_hygiene(root, base, head)
            self.assertEqual(len(viols), 1)
            self.assertIn('[bilingual-docs]', viols[0])
            self.assertIn('README-kr.md', viols[0])

    def test_bilingual_doc_deletion_and_new_unpaired_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            (root / 'README-kr.md').unlink()
            _git(root, 'rm', 'README-kr.md')
            _git(root, 'commit', '-m', 'delete kr readme only')
            head_del = _git(root, 'rev-parse', 'HEAD')
            viols_del = check_pr_hygiene.check_hygiene(root, base, head_del)
            self.assertTrue(any('[bilingual-docs]' in v and 'README-kr.md' in v for v in viols_del), viols_del)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            (root / 'docs').mkdir()
            (root / 'docs' / 'GUIDE.md').write_text('# Guide\n', encoding='utf-8')
            (root / 'NEWTOP.md').write_text('# Top\n', encoding='utf-8')
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'add unpaired docs')
            head_add = _git(root, 'rev-parse', 'HEAD')
            pub_viols = check_pr_hygiene.check_hygiene(root, base, head_add, is_public=True)
            self.assertTrue(any('docs/GUIDE-kr.md' in v for v in pub_viols), pub_viols)
            self.assertTrue(any('NEWTOP-kr.md' in v for v in pub_viols), pub_viols)
            int_viols = check_pr_hygiene.check_hygiene(root, base, head_add, is_public=False)
            self.assertFalse(any('[bilingual-docs]' in v for v in int_viols), int_viols)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            (root / 'docs').mkdir()
            (root / 'docs' / 'GUIDE.md').write_text('# Guide\n', encoding='utf-8')
            (root / 'docs' / 'GUIDE-kr.md').write_text('# 가이드\n', encoding='utf-8')
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'add paired docs')
            head_pair = _git(root, 'rev-parse', 'HEAD')
            self.assertEqual(check_pr_hygiene.check_hygiene(root, base, head_pair, is_public=True), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            (root / 'CODE-QA.md').write_text('# Code QA\n', encoding='utf-8')
            _git(root, 'add', 'CODE-QA.md')
            _git(root, 'commit', '-m', 'add listed pair en only')
            head_single = _git(root, 'rev-parse', 'HEAD')
            pub_viols = check_pr_hygiene.check_hygiene(root, base, head_single, is_public=True)
            self.assertTrue(any('CODE-QA-kr.md' in v for v in pub_viols), pub_viols)
            int_viols = check_pr_hygiene.check_hygiene(root, base, head_single, is_public=False)
            self.assertFalse(any('[bilingual-docs]' in v for v in int_viols), int_viols)
            # Adding the companion in a later commit must not hide the violation at head_single.
            (root / 'CODE-QA-kr.md').write_text('# 코드 QA\n', encoding='utf-8')
            _git(root, 'add', 'CODE-QA-kr.md')
            _git(root, 'commit', '-m', 'add listed pair ko later')
            older_ref_viols = check_pr_hygiene.check_hygiene(root, base, head_single, is_public=True)
            self.assertTrue(any('CODE-QA-kr.md' in v for v in older_ref_viols), older_ref_viols)

    def test_forbidden_patterns_and_public_private_re_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root, with_research=False)
            (root / 'src' / 'pkg' / 'bad.py').write_text(
                'import pytesseract\n'
                'from native import re_radar_recipes\n'
                'p = r"C:\\Users\\alice\\notes.txt"\n'
                'ok = r"C:\\Users\\<user>\\notes.txt"\n',
                encoding='utf-8',
            )
            (root / 'native' / 'bad.cpp').write_text('WriteProcessMemory(0, 0, 0, 0, 0);\n', encoding='utf-8')
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'bad')
            head = _git(root, 'rev-parse', 'HEAD')

            pub_viols = check_pr_hygiene.check_hygiene(root, base, head, is_public=True)
            joined = '\n'.join(pub_viols)
            self.assertIn('[no-ocr-violation]', joined)
            self.assertIn('[public-export-safety]', joined)
            self.assertIn('[personal-path]', joined)
            self.assertIn('[read-only-violation]', joined)
            self.assertNotIn('<user>', joined)

            int_viols = check_pr_hygiene.check_hygiene(root, base, head, is_public=False)
            self.assertFalse(any('[public-export-safety]' in v for v in int_viols))


if __name__ == '__main__':
    unittest.main()
