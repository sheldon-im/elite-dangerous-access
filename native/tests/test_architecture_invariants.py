"""AST-verified architectural boundary guards for the layered single-hub native package."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest


NATIVE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = NATIVE_ROOT.parent
SRC_ROOT = REPO_ROOT / 'src' / 'elite_access'

ALLOWED_NATIVE_TOP_FILES: frozenset[str] = frozenset({
    '__init__.py',
    '.gitignore',
    'build.ps1',
})
ALLOWED_NATIVE_TOP_DIRS: frozenset[str] = frozenset({
    'collector',
    'core',
    'hubs',
    're',
    'tests',
    # Ignored / local directories allowed alongside tracked packages
    'build',
    'tools',
    '__pycache__',
})


def _collect_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            if node.level > 0:
                continue
            if mod == 'native':
                for alias in node.names:
                    found.append(f'native.{alias.name}')
            elif mod:
                found.append(mod)
    return found


def _iter_py(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [
        p for p in sorted(root.rglob('*.py'))
        if '__pycache__' not in p.parts and 'tools' not in p.parts
    ]


class NativeArchitectureInvariantsTests(unittest.TestCase):
    def _assert_no_forbidden(self, root_label: str, files: list[Path], forbidden: tuple[str, ...]) -> None:
        violations: list[str] = []
        for py_file in files:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            for imp in _collect_imports(py_file):
                for bad in forbidden:
                    if imp == bad or imp.startswith(bad + '.'):
                        violations.append(f'{rel} imports {imp} (forbidden: {bad})')
        self.assertEqual(
            violations,
            [],
            f'{root_label} violated layer boundaries:\n' + '\n'.join(violations),
        )

    def test_native_root_contains_only_layered_packages(self) -> None:
        extra_files = sorted(
            p.name for p in NATIVE_ROOT.iterdir()
            if p.is_file() and p.name not in ALLOWED_NATIVE_TOP_FILES
        )
        extra_dirs = sorted(
            p.name for p in NATIVE_ROOT.iterdir()
            if p.is_dir() and p.name not in ALLOWED_NATIVE_TOP_DIRS
        )
        self.assertEqual(extra_files, [], f'Unexpected top-level files in native/: {extra_files}')
        self.assertEqual(extra_dirs, [], f'Unexpected top-level dirs in native/: {extra_dirs}')

    def test_collector_layer_is_strictly_bottom_layer(self) -> None:
        self._assert_no_forbidden(
            'native/collector',
            _iter_py(NATIVE_ROOT / 'collector'),
            ('native.core', 'native.hubs', 'native.re', 'native.tests'),
        )

    def test_core_layer_never_imports_hubs_or_re(self) -> None:
        self._assert_no_forbidden(
            'native/core',
            _iter_py(NATIVE_ROOT / 'core'),
            ('native.hubs', 'native.re', 'native.tests'),
        )

    def test_scaleform_never_imports_domain_hubs_or_re(self) -> None:
        self._assert_no_forbidden(
            'native/hubs/scaleform',
            _iter_py(NATIVE_ROOT / 'hubs' / 'scaleform'),
            (
                'native.hubs.ui_root',
                'native.hubs.ship_state',
                'native.hubs.data_flow',
                'native.hubs.universe',
                'native.hubs.build_support',
                'native.re',
                'native.tests',
            ),
        )

    def test_domain_hubs_have_zero_cross_hub_imports_and_no_re_imports(self) -> None:
        domain_hubs = ('ui_root', 'ship_state', 'data_flow', 'universe')
        for hub_name in domain_hubs:
            with self.subTest(hub=hub_name):
                other_hubs = tuple(f'native.hubs.{other}' for other in domain_hubs if other != hub_name)
                forbidden = (*other_hubs, 'native.hubs.build_support', 'native.re', 'native.tests')
                self._assert_no_forbidden(
                    f'native/hubs/{hub_name}',
                    _iter_py(NATIVE_ROOT / 'hubs' / hub_name),
                    forbidden,
                )

    def test_hubs_facade_and_build_support_never_import_re(self) -> None:
        files = [
            NATIVE_ROOT / 'hubs' / '__init__.py',
            NATIVE_ROOT / 'hubs' / 'build_support.py',
        ]
        self._assert_no_forbidden('native/hubs facade', files, ('native.re', 'native.tests'))

    def test_src_uses_public_hub_and_collector_boundaries(self) -> None:
        forbidden = (
            'native.re',
            'native.tests',
            'native.hubs.ship_state.bridges',
            'native.core.datastore',
            'native.core.status',
            'native.core.localisation',
            'native.core.pools',
            'native.core.memory',
            'native.core.profile_resolvers',
            'native.core.singleton_recipes',
        )
        self._assert_no_forbidden('src/elite_access', _iter_py(SRC_ROOT), forbidden)

    def test_scaleform_runtime_takes_per_build_values_only_from_the_profile(self) -> None:
        """Menu readers must read vtables/RVAs from the session's ScaleformBuildProfile."""
        from native.hubs.scaleform import constants

        shared = {'FIELD_TYPES', 'HEAD_FIELDS', 'HINT_NAMES', 'MAX_NODES', 'KNOWN_SCALEFORM_PROFILES_BY_BUILD'}
        per_build = {name for name in constants.__all__ if name.isupper()} - shared
        self.assertTrue({'VT', 'BUILD_ID', 'IMAGE_SIZE', 'MANAGER_VTABLE_RVA', 'DISPLAY_AS3_VTABLES'} <= per_build)
        scaleform_root = NATIVE_ROOT / 'hubs' / 'scaleform'
        offenders: list[str] = []
        for py_file in _iter_py(scaleform_root):
            if py_file.name == 'constants.py' or 'tests' in py_file.parts[len(scaleform_root.parts):]:
                continue
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            for node in ast.walk(ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))):
                if isinstance(node, ast.ImportFrom):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.Attribute):
                    names = [node.attr]
                elif isinstance(node, ast.Name):
                    names = [node.id]
                elif (isinstance(node, ast.Constant) and type(node.value) is int
                        and 0x01000000 <= node.value < constants.IMAGE_SIZE):
                    # An integer inside the game image is a hard-coded RVA of one build.
                    offenders.append(f'{rel}:{node.lineno}: literal {node.value:#x}')
                    continue
                else:
                    continue
                offenders.extend(f'{rel}:{node.lineno}: {name}' for name in names if name in per_build)
        self.assertEqual(
            offenders, [],
            'Scaleform runtime modules must not use fixed per-build constants:\n' + '\n'.join(offenders),
        )

    def test_universe_hub_exposes_fss_reader(self) -> None:
        from native.hubs.universe import UniverseHub

        hub = UniverseHub()
        self.assertTrue(callable(hub.read_fss))
        self.assertIsNotNone(hub.fss_signals)
        self.assertIsNotNone(hub.fss_screen)


if __name__ == '__main__':
    unittest.main()
