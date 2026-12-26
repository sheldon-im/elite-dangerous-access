<#
.SYNOPSIS
    Build a self-contained, relocatable Windows x64 portable ZIP release of EliteDangerousAccess.
.DESCRIPTION
    Reproducible across any Windows x64 PC and GitHub Actions (windows-latest):
      1. Resolves a standalone managed CPython 3.11 runtime via uv (no .venv absolute paths).
      2. Compiles native/collector.cpp and runner/desktop.cpp with static CRT (/MT) and CFG (/guard:cf).
      3. Installs exact locked production dependencies from uv.lock directly into the bundled Python.
      4. Stages only clean runtime files (excluding runtime/, tests/, __pycache__/, and source archives).
      5. Packages a portable ZIP + SHA256SUMS.txt + RELEASE-MANIFEST.json and smoke-tests the extracted ZIP in an isolated temp dir.
#>
[CmdletBinding()]
param(
    [string]$Version = '',
    [string]$OutputDir = '',
    [switch]$SkipNativeTests,
    [switch]$SkipSmokeTest
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot

function Get-ProjectVersion {
    param([string]$Root)
    $pyproject = Join-Path $Root 'pyproject.toml'
    $content = Get-Content -Path $pyproject -Raw -Encoding UTF8
    if ($content -match '(?m)^version\s*=\s*"([^"]+)"') {
        return $Matches[1]
    }
    throw "Could not parse version from $pyproject"
}

function Invoke-Checked {
    param(
        [string]$FilePath,
        [string[]]$Arguments,
        [string]$Label
    )
    Write-Host "==> $Label"
    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Label failed with exit code $LASTEXITCODE"
    }
}

function Copy-CleanTree {
    param(
        [string]$Source,
        [string]$Destination,
        [string[]]$ExcludeDirs = @('__pycache__', '.pytest_cache'),
        [string[]]$ExcludeFiles = @('*.pyc', '*.pyo')
    )
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    $rcArgs = @($Source, $Destination, '/E', '/NFL', '/NDL', '/NJH', '/NJS', '/NC', '/NS', '/NP')
    if ($ExcludeDirs.Count -gt 0) {
        $rcArgs += '/XD'
        $rcArgs += $ExcludeDirs
    }
    if ($ExcludeFiles.Count -gt 0) {
        $rcArgs += '/XF'
        $rcArgs += $ExcludeFiles
    }
    & robocopy @rcArgs | Out-Null
    # Robocopy exit codes 0-7 indicate success (bits 0..2 are informational copy counts).
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy failed ($LASTEXITCODE): $Source -> $Destination"
    }
    $global:LASTEXITCODE = 0
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'uv is required to build a reproducible portable release (https://docs.astral.sh/uv/).'
}

$resolvedVersion = if ($Version) { $Version.Trim().TrimStart('v') } else { (Get-ProjectVersion -Root $repoRoot).Trim() }
if ($resolvedVersion -notmatch '^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$') {
    throw "Invalid semantic release version: $resolvedVersion"
}
$outRoot = if ($OutputDir) {
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
} else {
    Join-Path $repoRoot 'build\portable'
}
$bundleName = "EliteDangerousAccess-v$resolvedVersion-win64-portable"
$stageRoot = Join-Path $outRoot $bundleName
$workRoot = Join-Path $outRoot '_work'
$zipPath = Join-Path $outRoot "$bundleName.zip"
$shaPath = Join-Path $outRoot 'SHA256SUMS.txt'
$manifestPath = Join-Path $outRoot 'RELEASE-MANIFEST.json'

Write-Host "Building portable bundle: $bundleName"
Write-Host "Output directory: $outRoot"

if (Test-Path $stageRoot) { Remove-Item -Recurse -Force $stageRoot }
if (Test-Path $workRoot) { Remove-Item -Recurse -Force $workRoot }
if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
if (Test-Path $manifestPath) { Remove-Item -Force $manifestPath }
New-Item -ItemType Directory -Force -Path $stageRoot, $workRoot | Out-Null

# 1. Ensure standalone managed CPython 3.11 is available (never copy a local .venv)
Push-Location $repoRoot
try {
    $pythonSpec = '3.11'
    $pyVersionFile = Join-Path $repoRoot '.python-version'
    if (Test-Path $pyVersionFile) {
        $rawSpec = (Get-Content -Path $pyVersionFile -Raw -Encoding UTF8).Trim()
        if ($rawSpec -match '^3\.11(?:\.\d+)?$') {
            $pythonSpec = $rawSpec
        }
    }
    Invoke-Checked -FilePath 'uv' -Arguments @('python', 'install', $pythonSpec, '--managed-python') -Label "Ensure standalone managed CPython $pythonSpec"
    $uvPyRaw = @(& uv python find --managed-python --no-project $pythonSpec)
    if ($LASTEXITCODE -ne 0 -or $uvPyRaw.Count -eq 0) {
        throw 'Failed to locate managed CPython 3.11 interpreter.'
    }
    $uvPyRoot = ([string]$uvPyRaw[0]).Trim()
    if (-not $uvPyRoot -or -not (Test-Path $uvPyRoot)) {
        throw "Failed to locate managed CPython 3.11 interpreter (got: $uvPyRoot)."
    }
    # Resolve sys.base_prefix so we ALWAYS copy the standalone CPython installation, never a .venv.
    $managedPyRaw = @(& $uvPyRoot -c "import sys; print(sys.base_prefix)")
    if ($LASTEXITCODE -ne 0 -or $managedPyRaw.Count -eq 0) {
        throw "Failed to resolve standalone CPython base_prefix from $uvPyRoot"
    }
    $managedPyDir = ([string]$managedPyRaw[0]).Trim()
    if (-not $managedPyDir -or -not (Test-Path (Join-Path $managedPyDir 'python.exe'))) {
        throw "Failed to resolve standalone CPython base_prefix from $uvPyRoot (got: $managedPyDir)"
    }
    if (Test-Path (Join-Path $managedPyDir 'pyvenv.cfg')) {
        throw "Refusing to bundle a virtual environment ($managedPyDir); standalone CPython is required."
    }
    Write-Host "Using standalone CPython: $managedPyDir"

    # 2. Export exact locked production dependencies from uv.lock
    $reqPath = Join-Path $workRoot 'requirements.locked.txt'
    Write-Host '==> Export locked dependencies from uv.lock'
    $exportOut = & uv export --frozen --no-dev --no-emit-project
    if ($LASTEXITCODE -ne 0) {
        throw "uv export failed with exit code $LASTEXITCODE"
    }
    [System.IO.File]::WriteAllText($reqPath, ($exportOut -join [Environment]::NewLine) + [Environment]::NewLine, [System.Text.UTF8Encoding]::new($false))

    # 3. Copy standalone CPython runtime into stage\python\ (pruning tests/tcl/Tools)
    $stagePythonDir = Join-Path $stageRoot 'python'
    Write-Host '==> Stage standalone CPython 3.11 runtime'
    Copy-CleanTree -Source $managedPyDir -Destination $stagePythonDir `
        -ExcludeDirs @('__pycache__', 'test', 'tests', 'idlelib', 'tkinter', 'turtledemo', 'tcl', 'Tools', 'include') `
        -ExcludeFiles @('*.pyc', '*.pyo', '*.pdb', 'EXTERNALLY-MANAGED', 'tcl86t.dll', 'tk86t.dll', '_tkinter.pyd')

    $stagePythonExe = Join-Path $stagePythonDir 'python.exe'
    $stagePythonwExe = Join-Path $stagePythonDir 'pythonw.exe'
    if (-not (Test-Path $stagePythonExe) -or -not (Test-Path $stagePythonwExe)) {
        throw "Bundled python.exe / pythonw.exe missing under $stagePythonDir"
    }

    # 4. Install locked wheels directly into the bundled standalone CPython site-packages
    $sitePackages = Join-Path $stagePythonDir 'Lib\site-packages'
    New-Item -ItemType Directory -Force -Path $sitePackages | Out-Null
    Invoke-Checked -FilePath 'uv' -Arguments @(
        'pip', 'install',
        '--python', $stagePythonExe,
        '--target', $sitePackages,
        '--no-deps',
        '--require-hashes',
        '--requirements', $reqPath
    ) -Label 'Install locked wheels into bundled Python'

    # 5. Add relative .pth so both `import elite_access` and `import native` work from any folder
    $pthPath = Join-Path $sitePackages 'elite_access_portable.pth'
    [System.IO.File]::WriteAllText($pthPath, "..\..\..`r`n..\..\..\src`r`n", [System.Text.UTF8Encoding]::new($false))

    # 6. Build both C++ helpers into isolated staging directories with /MT static CRT
    $nativeBuildDir = Join-Path $workRoot 'native-build'
    $runnerBuildDir = Join-Path $workRoot 'runner-build'
    $nativeArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $repoRoot 'native\build.ps1'), '-BuildDirectory', $nativeBuildDir, '-Python', $stagePythonExe)
    if (-not $SkipNativeTests) {
        $nativeArgs += '-Test'
    }
    Invoke-Checked -FilePath 'powershell' -Arguments $nativeArgs -Label 'Build native/collector.cpp (/MT)'
    Invoke-Checked -FilePath 'powershell' -Arguments @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass',
        '-File', (Join-Path $repoRoot 'runner\build.ps1'),
        '-BuildDirectory', $runnerBuildDir
    ) -Label 'Build runner/desktop.cpp (/MT)'

    # 7. Stage application code, compiled helpers, and player guides
    Write-Host '==> Stage runtime files'
    Copy-CleanTree -Source (Join-Path $repoRoot 'src\elite_access') -Destination (Join-Path $stageRoot 'src\elite_access')

    $stageNativeDir = Join-Path $stageRoot 'native'
    New-Item -ItemType Directory -Force -Path $stageNativeDir | Out-Null
    Get-ChildItem -Path (Join-Path $repoRoot 'native') -File -Filter '*.py' |
        Where-Object { $_.Name -notlike 'test_*' -and $_.Name -notlike 're_*' } |
        ForEach-Object { Copy-Item -Path $_.FullName -Destination (Join-Path $stageNativeDir $_.Name) -Force }

    foreach ($subDir in @('research-contracts', 'scaleform', 'ui_root', 'ship_state', 'data_flow', 'profiles', 'universe')) {
        $srcSub = Join-Path $repoRoot "native\$subDir"
        if (Test-Path $srcSub) {
            Copy-CleanTree -Source $srcSub -Destination (Join-Path $stageNativeDir $subDir)
        }
    }

    if (Test-Path (Join-Path $repoRoot 'config')) {
        Copy-CleanTree -Source (Join-Path $repoRoot 'config') -Destination (Join-Path $stageRoot 'config')
    }

    if (Test-Path (Join-Path $repoRoot 'docs')) {
        Copy-CleanTree -Source (Join-Path $repoRoot 'docs') -Destination (Join-Path $stageRoot 'docs') `
            -ExcludeDirs @('__pycache__', '.pytest_cache', '_local')
    }

    $vendorNvda = Join-Path $repoRoot 'vendor\nvda-controller'
    if (Test-Path $vendorNvda) {
        Copy-CleanTree -Source $vendorNvda -Destination (Join-Path $stageRoot 'vendor\nvda-controller') `
            -ExcludeFiles @('*.pyc', '*.pyo', '*.dll', '*.gz', '*.zip')
    }

    $stageCollectorDir = Join-Path $stageRoot 'native\build'
    New-Item -ItemType Directory -Force -Path $stageCollectorDir | Out-Null
    Copy-Item -Path (Join-Path $nativeBuildDir 'elite-native-collector.exe') -Destination (Join-Path $stageCollectorDir 'elite-native-collector.exe') -Force

    $stageRunnerDir = Join-Path $stageRoot 'build\runner'
    New-Item -ItemType Directory -Force -Path $stageRunnerDir | Out-Null
    Copy-Item -Path (Join-Path $runnerBuildDir 'desktop-helper.exe') -Destination (Join-Path $stageRunnerDir 'desktop-helper.exe') -Force

    foreach ($topFile in @(
        'access.py',
        'access_gui.py',
        'EliteDangerousAccess.bat',
        'pyproject.toml',
        'README.md',
        'README-kr.md',
        'tutorial.md',
        'tutorial-kr.md',
        'CHANGELOG.md',
        'CHANGELOG-kr.md',
        'LICENSE',
        'THIRD-PARTY-NOTICES.md',
        'THIRD-PARTY-NOTICES-kr.md'
    )) {
        $srcFile = Join-Path $repoRoot $topFile
        if (Test-Path $srcFile) {
            Copy-Item -Path $srcFile -Destination (Join-Path $stageRoot $topFile) -Force
        }
    }

    # Prune any __pycache__ created during pip install / native tests
    Get-ChildItem -Path $stageRoot -Directory -Recurse -Filter '__pycache__' -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force

    # Record build provenance metadata
    $gitSha = ''
    if (Get-Command git -ErrorAction SilentlyContinue) {
        $shaOut = @(& git rev-parse HEAD 2>$null)
        if ($LASTEXITCODE -eq 0 -and $shaOut.Count -gt 0 -and $shaOut[0]) {
            $gitSha = ([string]$shaOut[0]).Trim()
        }
    }
    $pyVersionRaw = @(& $stagePythonExe -c "import sys; print(sys.version.split()[0])")
    if ($LASTEXITCODE -ne 0 -or $pyVersionRaw.Count -eq 0 -or -not $pyVersionRaw[0]) {
        throw 'Failed to query bundled Python version.'
    }
    $pyVersion = ([string]$pyVersionRaw[0]).Trim()
    $collectorSha = (Get-FileHash -Path (Join-Path $stageCollectorDir 'elite-native-collector.exe') -Algorithm SHA256).Hash.ToLowerInvariant()
    $desktopSha = (Get-FileHash -Path (Join-Path $stageRunnerDir 'desktop-helper.exe') -Algorithm SHA256).Hash.ToLowerInvariant()

    # Compute content hash via the updater's own helper so build and runtime share one implementation.
    $prevHashPyPath = $env:PYTHONPATH
    $prevHashVenv = $env:VIRTUAL_ENV
    $prevHashNoUser = $env:PYTHONNOUSERSITE
    $contentSha = ''
    try {
        $env:PYTHONPATH = ''
        $env:VIRTUAL_ENV = ''
        $env:PYTHONNOUSERSITE = '1'
        $env:EDA_STAGE_ROOT = $stageRoot
        $contentShaRaw = @(& $stagePythonExe -B -c "import os, sys; from pathlib import Path; r = Path(os.environ['EDA_STAGE_ROOT']); sys.path.insert(0, str(r / 'src')); from elite_access.updater_apply import compute_content_sha256; print(compute_content_sha256(r))")
        if ($LASTEXITCODE -ne 0 -or $contentShaRaw.Count -eq 0 -or -not $contentShaRaw[0]) {
            throw "Failed to compute staged content SHA-256 (exit code $LASTEXITCODE)."
        }
        $contentSha = ([string]$contentShaRaw[0]).Trim()
    } finally {
        Remove-Item Env:EDA_STAGE_ROOT -ErrorAction SilentlyContinue
        $env:PYTHONPATH = $prevHashPyPath
        $env:VIRTUAL_ENV = $prevHashVenv
        $env:PYTHONNOUSERSITE = $prevHashNoUser
    }
    if (-not ($contentSha -cmatch '^[0-9a-f]{64}$')) {
        throw "Invalid staged content SHA-256: $contentSha"
    }

    $managedSet = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
    foreach ($entry in @(Get-ChildItem -Path $stageRoot -Force)) {
        if ($entry.Name -eq 'runtime' -or $entry.Name -eq '.git') {
            continue
        }
        [void]$managedSet.Add($entry.Name)
    }
    [void]$managedSet.Add('PORTABLE-BUILD-INFO.json')
    $managedList = [System.Collections.Generic.List[string]]::new($managedSet)
    $managedList.Sort([System.StringComparer]::Ordinal)
    $managedEntries = $managedList.ToArray()

    $builtAtUtc = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $buildInfo = [ordered]@{
        name = 'EliteDangerousAccess'
        version = $resolvedVersion
        git_commit = $gitSha
        python_version = $pyVersion
        arch = 'win-x64'
        built_at_utc = $builtAtUtc
        content_sha256 = $contentSha
        collector_sha256 = $collectorSha
        desktop_helper_sha256 = $desktopSha
        managed_entries = @($managedEntries)
    }
    [System.IO.File]::WriteAllText(
        (Join-Path $stageRoot 'PORTABLE-BUILD-INFO.json'),
        ($buildInfo | ConvertTo-Json -Depth 4) + [Environment]::NewLine,
        [System.Text.UTF8Encoding]::new($false)
    )

    # 8. Package portable ZIP, SHA256SUMS.txt, and RELEASE-MANIFEST.json
    Write-Host "==> Create portable archive: $zipPath"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $stageRoot,
        $zipPath,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $true
    )

    $zipHash = (Get-FileHash -Path $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $zipFileName = [System.IO.Path]::GetFileName($zipPath)
    $shaLine = "$zipHash *$zipFileName`n"
    [System.IO.File]::WriteAllText($shaPath, $shaLine, [System.Text.UTF8Encoding]::new($false))
    $zipSize = (Get-Item $zipPath).Length
    $releaseManifest = [ordered]@{
        schema = 1
        name = 'EliteDangerousAccess'
        tag = "v$resolvedVersion"
        version = $resolvedVersion
        git_commit = $gitSha
        built_at_utc = $builtAtUtc
        arch = 'win-x64'
        python_version = $pyVersion
        zip_name = $zipFileName
        zip_size = [int64]$zipSize
        zip_sha256 = $zipHash
        content_sha256 = $contentSha
        collector_sha256 = $collectorSha
        desktop_helper_sha256 = $desktopSha
    }
    [System.IO.File]::WriteAllText(
        $manifestPath,
        ($releaseManifest | ConvertTo-Json -Depth 4) + [Environment]::NewLine,
        [System.Text.UTF8Encoding]::new($false)
    )
    $zipSizeMb = [Math]::Round($zipSize / 1MB, 2)
    Write-Host "Built $zipFileName ($zipSizeMb MB) SHA256=$zipHash"

    # 9. Clean-environment smoke test (extract ZIP to isolated temp dir with no repo/venv env)
    if (-not $SkipSmokeTest) {
        Write-Host '==> Smoke-testing portable ZIP in isolated temp directory'
        $smokeDir = Join-Path ([System.IO.Path]::GetTempPath()) ("eda-portable-smoke-" + [Guid]::NewGuid().ToString('N').Substring(0, 10))
        try {
            [System.IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $smokeDir)
            $extractedRoot = Join-Path $smokeDir $bundleName
            $smokePy = Join-Path $extractedRoot 'python\python.exe'
            $prevPyPath = $env:PYTHONPATH
            $prevVenv = $env:VIRTUAL_ENV
            $prevNoUser = $env:PYTHONNOUSERSITE
            try {
                $env:PYTHONPATH = ''
                $env:VIRTUAL_ENV = ''
                $env:PYTHONNOUSERSITE = '1'

                Push-Location $extractedRoot
                try {
                    & $smokePy (Join-Path $extractedRoot 'access.py') --help | Out-Null
                    if ($LASTEXITCODE -ne 0) { throw "Portable access.py --help failed ($LASTEXITCODE)" }

                    $smokeScript = @'
import json
from pathlib import Path
import sys
import elite_access
import elite_access._product_worker
import elite_access.updater
from elite_access.updater_apply import compute_content_sha256
import wx
import synthizer
import prism
import native.scaleform
assert callable(native.scaleform.read_active_ui_focus)
assert callable(native.scaleform.format_hud_telemetry)
assert native.scaleform.PacketAnchorChanged is not None
import native.ui_root
assert native.ui_root.UIRootHub is not None
import native.ship_state
assert native.ship_state.ShipStateHub is not None
import native.data_flow
assert native.data_flow.DataFlowHub is not None
assert callable(native.data_flow.is_native_data_flow_build_supported)
import native.universe
assert native.universe.UniverseHub is not None
import native.radar_bridge
import native.docking_bridge
import native.collision_bridge
root = Path(sys.argv[1]).resolve()
from native.build_profiles import load_build_profile
_profile_files = sorted((root / "native" / "profiles").glob("*.json"))
assert len(_profile_files) > 0, "no bundled build profiles staged"
for _pf in _profile_files:
    _bp = load_build_profile(_pf.stem)
    assert _bp is not None and _bp.build_id == _pf.stem, f"bundled build profile invalid: {_pf.name} -> {_bp!r}"
from elite_access.ui import _resolve_collector_binary
pkg = Path(elite_access.__file__).resolve()
assert pkg.is_relative_to(root), f"elite_access leaked outside portable root: {pkg}"
collector, sha = _resolve_collector_binary(root)
assert collector.is_relative_to(root) and collector.is_file(), f"collector invalid: {collector}"
desktop = root / "build" / "runner" / "desktop-helper.exe"
assert desktop.is_file(), f"desktop-helper missing: {desktop}"
prism_dll = Path(prism.__file__).resolve().parent / "_native" / "prism.dll"
assert prism_dll.is_relative_to(root) and prism_dll.is_file(), f"prism.dll missing: {prism_dll}"
_ctx = prism.Context()
build_info = json.loads((root / "PORTABLE-BUILD-INFO.json").read_text(encoding="utf-8"))
managed = build_info.get("managed_entries")
assert isinstance(managed, list) and len(managed) > 0, f"managed_entries invalid: {managed!r}"
expected_sha = build_info.get("content_sha256")
actual_sha = compute_content_sha256(root)
assert isinstance(expected_sha, str) and len(expected_sha) == 64 and actual_sha == expected_sha, (
    f"content_sha256 mismatch: {actual_sha!r} != {expected_sha!r}"
)
for notice_name in ("LICENSE", "THIRD-PARTY-NOTICES.md", "THIRD-PARTY-NOTICES-kr.md"):
    assert (root / notice_name).is_file(), f"Missing required notice file: {notice_name}"
for forbidden_tk in ("tcl86t.dll", "tk86t.dll", "_tkinter.pyd"):
    assert not (root / "python" / "DLLs" / forbidden_tk).exists(), (
        f"Unused Tcl/Tk binary leaked into bundle: {forbidden_tk}"
    )
nvda_dir = root / "vendor" / "nvda-controller"
if nvda_dir.is_dir():
    leaked_nvda = [p.name for p in nvda_dir.rglob("*") if p.suffix.lower() in {".dll", ".gz", ".zip"}]
    assert not leaked_nvda, f"Unexpected binary/archive leaked into vendor/nvda-controller: {leaked_nvda}"
print("SMOKE_OK", pkg, collector.name, sha[:12], prism_dll.name)
'@
                    $smokeScriptPath = Join-Path $smokeDir '_smoke_check.py'
                    [System.IO.File]::WriteAllText($smokeScriptPath, $smokeScript, [System.Text.UTF8Encoding]::new($false))
                    & $smokePy $smokeScriptPath $extractedRoot
                    if ($LASTEXITCODE -ne 0) { throw "Portable import/path smoke test failed ($LASTEXITCODE)" }
                } finally {
                    Pop-Location
                }
            } finally {
                $env:PYTHONPATH = $prevPyPath
                $env:VIRTUAL_ENV = $prevVenv
                $env:PYTHONNOUSERSITE = $prevNoUser
            }
        } finally {
            if (Test-Path $smokeDir) {
                Remove-Item -Recurse -Force $smokeDir
            }
        }
    }
} finally {
    Pop-Location
}

Write-Host 'Portable release build completed successfully.'
