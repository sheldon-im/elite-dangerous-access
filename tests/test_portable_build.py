"""Offline contract tests for portable Windows release scripts and build reproducibility."""
from __future__ import annotations

from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]


class PortableReleasePipelineTests(unittest.TestCase):
    def test_launcher_batch_prefers_portable_pythonw_before_venv(self):
        bat = (REPO_ROOT / 'EliteDangerousAccess.bat').read_text(encoding='utf-8')
        portable_idx = bat.find(r'%ROOT%python\pythonw.exe')
        venv_idx = bat.find(r'%ROOT%.venv\Scripts\access-gui.exe')
        self.assertGreaterEqual(portable_idx, 0)
        self.assertGreater(venv_idx, portable_idx)
        self.assertIn('set "PYTHONPATH="', bat)
        self.assertIn('PYTHONNOUSERSITE=1', bat)
        self.assertIn('PYTHONUTF8=1', bat)

    def test_cpp_build_scripts_support_static_crt_and_cl_in_path(self):
        native_ps1 = (REPO_ROOT / 'native' / 'build.ps1').read_text(encoding='utf-8')
        runner_ps1 = (REPO_ROOT / 'runner' / 'build.ps1').read_text(encoding='utf-8')
        for name, script in (('native/build.ps1', native_ps1), ('runner/build.ps1', runner_ps1)):
            with self.subTest(script=name):
                self.assertIn('/MT', script)
                self.assertIn('/guard:cf', script)
                self.assertIn('Get-Command cl.exe', script)
                self.assertIn('VSCMD_ARG_TGT_ARCH', script)
                self.assertIn('GetUnresolvedProviderPathFromPSPath', script)
                self.assertIn('BuildDirectory', script)

    def test_portable_builder_enforces_locked_deps_and_excludes_source_archives(self):
        ps1 = (REPO_ROOT / 'scripts' / 'build_portable.ps1').read_text(encoding='utf-8')
        self.assertIn('--managed-python', ps1)
        self.assertIn('--no-project', ps1)
        self.assertIn('uv export --frozen --no-dev --no-emit-project', ps1)
        self.assertIn('GetUnresolvedProviderPathFromPSPath', ps1)
        self.assertIn('^[0-9]+\\.[0-9]+\\.[0-9]+', ps1)
        self.assertIn('elite_access_portable.pth', ps1)
        for pkg in ('scaleform', 'ui_root', 'ship_state', 'data_flow', 'profiles'):
            self.assertIn(f"'{pkg}'", ps1)
        self.assertIn('import native.data_flow', ps1)
        self.assertIn('from native.build_profiles import load_build_profile', ps1)
        self.assertIn('prism.dll', ps1)
        self.assertNotIn('nvdaControllerClient.dll', ps1)
        self.assertIn('SHA256SUMS.txt', ps1)
        self.assertIn('RELEASE-MANIFEST.json', ps1)
        self.assertIn('content_sha256', ps1)
        self.assertIn('managed_entries', ps1)
        self.assertIn('compute_content_sha256', ps1)
        self.assertIn('SMOKE_OK', ps1)

    def test_release_workflow_gates_on_bilingual_offline_ci_and_creates_draft(self):
        yml = (REPO_ROOT / '.github' / 'workflows' / 'release.yml').read_text(encoding='utf-8')
        self.assertIn('ELITE_ACCESS_LANG: ko', yml)
        self.assertIn('ELITE_ACCESS_LANG: en', yml)
        self.assertIn('./scripts/build_portable.ps1 -Version $env:RELEASE_VERSION', yml)
        self.assertIn('REF_TYPE: ${{ github.ref_type }}', yml)
        self.assertIn('REF_NAME: ${{ github.ref_name }}', yml)
        self.assertIn('INPUT_VERSION: ${{ inputs.version }}', yml)
        self.assertIn('^[0-9]+\\.[0-9]+\\.[0-9]+', yml)
        self.assertIn('gh release upload $tag $zip $sha $manifest --clobber', yml)
        self.assertIn('$ghArgs', yml)
        self.assertIn("$zip, $sha, $manifest, '--draft'", yml)
        self.assertNotIn('$args =', yml)
        self.assertNotIn("'${{ inputs.version }}'", yml)
        self.assertNotIn("'${{ github.ref_name }}'", yml)
        self.assertIn('--draft', yml)
        self.assertIn('SHA256SUMS.txt', yml)
        self.assertIn('RELEASE-MANIFEST.json', yml)


if __name__ == '__main__':
    unittest.main()
