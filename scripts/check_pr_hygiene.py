"""Stdlib-only PR hygiene checks for EliteDangerousAccess CI and local verification.

Separates hard-blocking safety gates from non-blocking advisory warnings on the
diff between ``--base`` and ``--head``:
- Blocking violations (exit 1): memory-write/injection APIs, OCR/vision imports,
  hardcoded personal Windows user paths, and private RE imports in the public repo.
- Advisory warnings (exit 0, non-blocking): production Python module 800-line
  target / legacy +20 net-line growth ratchet, and English/Korean documentation
  pair sync (the maintainer handles Korean doc sync after merge).
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

MAX_PROD_MODULE_LINES = 800
LEGACY_GROWTH_TOLERANCE = 20
ROOT_ENTRY_SCRIPTS: frozenset[str] = frozenset({'access.py', 'access_gui.py'})

BILINGUAL_DOC_PAIRS: tuple[tuple[str, str], ...] = (
    ('README.md', 'README-kr.md'),
    ('AGENTS.md', 'AGENTS-kr.md'),
    ('CODE-QA.md', 'CODE-QA-kr.md'),
    ('developer-guide.md', 'developer-guide-kr.md'),
    ('tutorial.md', 'tutorial-kr.md'),
    ('CHANGELOG.md', 'CHANGELOG-kr.md'),
    ('THIRD-PARTY-NOTICES.md', 'THIRD-PARTY-NOTICES-kr.md'),
    ('docs/KNOWN-ISSUES.md', 'docs/KNOWN-ISSUES-kr.md'),
    ('docs/ROADMAP.md', 'docs/ROADMAP-kr.md'),
)

_FORBIDDEN_MEM_WRITE_RE = re.compile(
    r'\b(?:WriteProcessMemory|VirtualAllocEx|CreateRemoteThread|NtWriteVirtualMemory)\b'
)
_FORBIDDEN_DEBUG_API_RE = re.compile(
    r'\b(?:DebugActiveProcess|DebugActiveProcessStop|WaitForDebugEvent|WaitForDebugEventEx|'
    r'ContinueDebugEvent|SetThreadContext|THREAD_SET_CONTEXT)\b'
)
_FORBIDDEN_CODEX_PATH_RE = re.compile(r'(?<![A-Za-z0-9_])\.codex\b', re.IGNORECASE)
_FORBIDDEN_OCR_IMPORT_RE = re.compile(
    r'^\s*(?:import|from)\s+(?:pytesseract|easyocr|paddleocr|cv2|torch|onnxruntime)\b'
)
_HARDCODED_USER_PATH_RE = re.compile(
    r'[A-Za-z]:[\\/]Users[\\/](?!<user>|<name>|example|test)[A-Za-z0-9._\-]+',
    re.IGNORECASE,
)
_FORBIDDEN_PRIVATE_RE_IMPORT_RE = re.compile(
    r'^\s*(?:'
    r'(?:import|from)\s+(?:native\.re\b|native\.(?:re_native_recipes|re_radar_recipes|re_route_recipes|re_scaleform[A-Za-z0-9_]*)\b|(?:re_native_recipes|re_radar_recipes|re_route_recipes|re_scaleform[A-Za-z0-9_]*)\b)'
    r'|from\s+native\s+import\s+[^#\n]*\b(?:re|re_native_recipes|re_radar_recipes|re_route_recipes|re_scaleform[A-Za-z0-9_]*)\b'
    r')'
)

_MEM_WRITE_EXTS = frozenset({'.py', '.cpp', '.c', '.h', '.hpp', '.ps1', '.asm'})
_USER_PATH_EXTS = frozenset({'.py', '.md', '.ps1', '.yml', '.yaml', '.json'})
_PUBLIC_REPO_URL_RE = re.compile(
    r'(?:https?://[^/]+/|ssh://[^/]+/|git@[^:]+:)[^/]+/elite-dangerous-access(?:\.git)?/?$'
)


def _git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['git', '-C', str(repo_root), *args],
        text=True,
        capture_output=True,
        encoding='utf-8',
        errors='replace',
        check=check,
    )


def _norm_rel(path: str) -> str:
    return path.replace('\\', '/').lstrip('./')


def _is_prod_python(rel: str) -> bool:
    norm = _norm_rel(rel)
    if not norm.endswith('.py'):
        return False
    if norm in ROOT_ENTRY_SCRIPTS:
        return True
    if norm.startswith('src/'):
        return True
    if norm.startswith('native/'):
        name = Path(norm).name
        if name.startswith('test_') or norm.startswith(('native/tools/', 'native/tests/')):
            return False
        return True
    return False


def _is_scan_exempt(rel: str) -> bool:
    norm = _norm_rel(rel)
    if norm.startswith(('tests/', '.github/', 'native/tools/', 'native/tests/')):
        return True
    if norm == 'scripts/check_pr_hygiene.py':
        return True
    if norm.startswith('native/') and Path(norm).name.startswith('test_'):
        return True
    return False


def _count_lines(text: str) -> int:
    if not text:
        return 0
    return len(text.splitlines())


def _diff_range(repo_root: Path, base: str, head: str) -> str:
    probe = _git(repo_root, 'merge-base', base, head, check=False)
    return f'{base}...{head}' if probe.returncode == 0 else f'{base}..{head}'


def _collect_changed_files(repo_root: Path, diff_spec: str) -> list[tuple[str, str]]:
    res = _git(repo_root, 'diff', '--name-status', diff_spec)
    items: list[tuple[str, str]] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split('\t')
        status = parts[0][0]
        rel = parts[-1]
        items.append((status, _norm_rel(rel)))
    return items


def _collect_added_lines(repo_root: Path, diff_spec: str, rel: str) -> list[str]:
    res = _git(repo_root, 'diff', '--unified=0', diff_spec, '--', rel, check=False)
    added: list[str] = []
    for line in res.stdout.splitlines():
        if line.startswith('+') and not line.startswith('+++'):
            added.append(line[1:])
    return added


def _git_merge_base(repo_root: Path, base: str, head: str) -> str:
    res = _git(repo_root, 'merge-base', base, head, check=False)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return base


def _git_line_count(repo_root: Path, ref: str, rel: str) -> int | None:
    res = _git(repo_root, 'show', f'{ref}:{rel}', check=False)
    if res.returncode != 0:
        return None
    return _count_lines(res.stdout)


def _detect_is_public_from_git(repo_root: Path) -> bool:
    """Return True iff git remote URLs identify the public ``elite-dangerous-access`` repo.

    Inspects ``origin`` first (returning False if ``origin`` is present and does
    not match the exact lowercase ``elite-dangerous-access`` repository name).
    Only falls back to other configured remotes when ``origin`` is absent.
    Remote-less local repositories default to ``False``.
    """
    origin = _git(repo_root, 'remote', 'get-url', 'origin', check=False)
    if origin.returncode == 0 and origin.stdout.strip():
        return bool(_PUBLIC_REPO_URL_RE.match(origin.stdout.strip()))
    remotes = _git(repo_root, 'remote', '-v', check=False)
    if remotes.returncode != 0 or not remotes.stdout.strip():
        return False
    for line in remotes.stdout.splitlines():
        if '\t' not in line:
            continue
        _, rest = line.split('\t', 1)
        url = rest.rsplit(' ', 1)[0].strip()
        if _PUBLIC_REPO_URL_RE.match(url):
            return True
    return False


def check_hygiene_report(
    repo_root: Path,
    base: str,
    head: str,
    *,
    is_public: bool | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(violations, warnings)`` for blocking gates and non-blocking advisories."""
    repo_root = repo_root.resolve()
    if is_public is None:
        is_public = _detect_is_public_from_git(repo_root)

    merge_base = _git_merge_base(repo_root, base, head)
    diff_spec = _diff_range(repo_root, base, head)
    changed = _collect_changed_files(repo_root, diff_spec)
    changed_paths = {rel for status, rel in changed if status != 'D'}
    changed_all = {rel for _, rel in changed}
    violations: list[str] = []
    warnings: list[str] = []

    # 1. Production Python 800-line guideline and legacy growth ratchet (advisory, non-blocking).
    for status, rel in changed:
        if status == 'D' or not _is_prod_python(rel):
            continue
        git_lines = _git_line_count(repo_root, head, rel)
        if git_lines is None:
            continue
        cur_lines = git_lines
        if cur_lines <= MAX_PROD_MODULE_LINES:
            continue
        base_lines = _git_line_count(repo_root, merge_base, rel)
        if base_lines is not None and base_lines > MAX_PROD_MODULE_LINES:
            if cur_lines > base_lines + LEGACY_GROWTH_TOLERANCE:
                warnings.append(
                    f'[line-ratchet] {rel}: {cur_lines} lines grew by +{cur_lines - base_lines} over '
                    f'legacy baseline {base_lines} (soft max +{LEGACY_GROWTH_TOLERANCE} net lines above '
                    f'{MAX_PROD_MODULE_LINES}-line guideline; non-blocking).'
                )
        else:
            warnings.append(
                f'[line-limit] {rel}: {cur_lines} lines exceeds the {MAX_PROD_MODULE_LINES}-line guideline '
                '(non-blocking; consider splitting cohesive helpers in a follow-up).'
            )

    # 2. Bilingual English/Korean documentation pair sync (advisory — maintainer handles Korean sync).
    def _exists_at_head(rel: str) -> bool:
        return _git_line_count(repo_root, head, rel) is not None

    for en_doc, ko_doc in BILINGUAL_DOC_PAIRS:
        in_base = (
            _git_line_count(repo_root, merge_base, en_doc) is not None
            and _git_line_count(repo_root, merge_base, ko_doc) is not None
        )
        in_head = _exists_at_head(en_doc) and _exists_at_head(ko_doc)
        if not (in_base or in_head):
            continue
        en_changed = en_doc in changed_all
        ko_changed = ko_doc in changed_all
        if en_changed and not ko_changed:
            warnings.append(
                f'[bilingual-docs] {en_doc} changed without companion {ko_doc} '
                '(non-blocking; maintainer handles Korean doc sync after merge).'
            )
        elif ko_changed and not en_changed:
            warnings.append(
                f'[bilingual-docs] {ko_doc} changed without companion {en_doc} '
                '(non-blocking; maintainer handles bilingual doc sync after merge).'
            )

    if is_public:
        for status, rel in changed:
            if status != 'A' or not rel.endswith('.md'):
                continue
            p = Path(rel)
            if len(p.parts) == 1 or (len(p.parts) == 2 and p.parts[0] == 'docs'):
                if rel.endswith('-kr.md'):
                    companion = rel[:-6] + '.md'
                else:
                    companion = rel[:-3] + '-kr.md'
                if companion not in changed_paths and not _exists_at_head(companion):
                    warnings.append(
                        f'[bilingual-docs] {rel} added without companion {companion} '
                        '(non-blocking; maintainer handles Korean doc sync after merge).'
                    )

    # 3. Blocking safety and hygiene scans on added lines.
    for rel in sorted(changed_paths):
        if _is_scan_exempt(rel):
            continue
        ext = Path(rel).suffix.lower()
        added_lines = _collect_added_lines(repo_root, diff_spec, rel)
        for line in added_lines:
            if ext in _MEM_WRITE_EXTS and _FORBIDDEN_MEM_WRITE_RE.search(line):
                violations.append(f'[read-only-violation] {rel}: forbidden memory-write API in added line: {line.strip()}')
            if ext in _MEM_WRITE_EXTS and _FORBIDDEN_DEBUG_API_RE.search(line):
                violations.append(f'[read-only-violation] {rel}: forbidden debugger/context API in added line: {line.strip()}')
            if ext == '.py' and _FORBIDDEN_OCR_IMPORT_RE.search(line):
                violations.append(f'[no-ocr-violation] {rel}: forbidden OCR/vision import in added line: {line.strip()}')
            if ext in _USER_PATH_EXTS and _HARDCODED_USER_PATH_RE.search(line):
                violations.append(f'[personal-path] {rel}: hardcoded Windows user path in added line: {line.strip()}')
            if ext in _USER_PATH_EXTS and _FORBIDDEN_CODEX_PATH_RE.search(line):
                violations.append(f'[personal-path] {rel}: personal .codex path reference in added line: {line.strip()}')
            if is_public and ext == '.py' and _FORBIDDEN_PRIVATE_RE_IMPORT_RE.search(line):
                violations.append(f'[public-export-safety] {rel}: private RE import in added line: {line.strip()}')

    return violations, warnings


def check_hygiene(
    repo_root: Path,
    base: str,
    head: str,
    *,
    is_public: bool | None = None,
) -> list[str]:
    """Return blocking hygiene violation strings only (empty when clean)."""
    violations, _ = check_hygiene_report(repo_root, base, head, is_public=is_public)
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Check PR hygiene rules against a git diff.')
    parser.add_argument('--base', required=True, help='Base git ref or commit SHA')
    parser.add_argument('--head', default='HEAD', help='Head git ref or commit SHA')
    parser.add_argument('--repo-root', default='.', help='Path to git repository root')
    visibility = parser.add_mutually_exclusive_group()
    visibility.add_argument(
        '--public',
        action='store_true',
        help='Force public-repository hygiene checks',
    )
    visibility.add_argument(
        '--private',
        action='store_true',
        help='Force private-repository hygiene checks',
    )
    args = parser.parse_args(argv)

    is_public: bool | None = None
    if args.public:
        is_public = True
    elif args.private:
        is_public = False

    violations, warnings = check_hygiene_report(
        Path(args.repo_root),
        args.base,
        args.head,
        is_public=is_public,
    )
    if warnings:
        print(f'PR hygiene warnings ({len(warnings)}, non-blocking):')
        for w in warnings:
            print(f'  - {w}')
    if violations:
        print(f'PR hygiene check failed with {len(violations)} blocking violation(s):')
        for v in violations:
            print(f'  - {v}')
        return 1
    print(f'PR hygiene check passed ({args.base}..{args.head}).')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
