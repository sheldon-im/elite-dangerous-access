"""Read the installed build and user bindings without changing them."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from .i18n import t

LIVE_PRODUCT_DIR = 'elite-dangerous-odyssey-64'
GAME_EXECUTABLE_NAME = 'EliteDangerous64.exe'
LAUNCHER_EXECUTABLE_NAME = 'EDLaunch.exe'
_EPIC_MANIFEST_LIMIT = 1024 * 1024


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def vdf_value(text: str, key: str) -> str | None:
    found = re.search(r'"' + re.escape(key) + r'"\s*"([^"\r\n]*)"', text)
    return found.group(1).replace('\\\\', '\\') if found else None


def steam_libraries() -> list[Path]:
    roots = [Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Steam']
    if os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam') as key:
                roots.insert(0, Path(winreg.QueryValueEx(key, 'SteamPath')[0]))
        except OSError:
            pass
    libraries: list[Path] = []
    for root in roots:
        if root not in libraries:
            libraries.append(root)
        metadata = root / 'steamapps' / 'libraryfolders.vdf'
        if metadata.is_file():
            for value in re.findall(r'"path"\s*"([^"\r\n]*)"', metadata.read_text(encoding='utf-8-sig')):
                path = Path(value.replace('\\\\', '\\'))
                if path not in libraries:
                    libraries.append(path)
    return libraries


def _running_processes(name: str) -> list[dict]:
    from .windows import processes
    try:
        return list(processes(name))
    except OSError:
        return []


def _unique_paths(paths: list[Path]) -> list[Path]:
    result: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        key = str(path).casefold()
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def epic_install_roots() -> list[Path]:
    """Return candidate Elite Dangerous install roots from Epic Games manifests."""
    if os.name != 'nt':
        return []
    program_data = Path(os.environ.get('ProgramData', r'C:\ProgramData'))
    manifest_dir = program_data / 'Epic' / 'EpicGamesLauncher' / 'Data' / 'Manifests'
    if not manifest_dir.is_dir():
        return []
    roots: list[Path] = []
    try:
        entries = sorted(manifest_dir.glob('*.item'))
    except OSError:
        return []
    for manifest in entries:
        try:
            with manifest.open('rb') as stream:
                raw = stream.read(_EPIC_MANIFEST_LIMIT + 1)
            if len(raw) > _EPIC_MANIFEST_LIMIT:
                continue
            data = json.loads(raw.decode('utf-8-sig'))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        launch_raw = str(data.get('LaunchExecutable') or '').strip()
        launch_name = Path(launch_raw).name.casefold() if launch_raw else ''
        display_name = str(data.get('DisplayName') or '').strip().casefold()
        if launch_name != LAUNCHER_EXECUTABLE_NAME.casefold() and 'elite dangerous' not in display_name:
            continue
        install_loc = str(data.get('InstallLocation') or '').strip()
        if not install_loc:
            continue
        base = Path(install_loc)
        roots.append(base)
        if launch_raw:
            launch_parent = Path(launch_raw).parent
            if str(launch_parent) not in ('', '.'):
                roots.append(base / launch_parent)
    return _unique_paths(roots)


def standard_non_steam_roots() -> list[Path]:
    """Return standard default Windows install locations for Epic and Standalone installs."""
    if os.name != 'nt':
        return []
    program_files = Path(os.environ.get('ProgramFiles', r'C:\Program Files'))
    program_files_x86 = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'))
    local_app_data = Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local')))
    return _unique_paths([
        program_files / 'Epic Games' / 'EliteDangerous',
        program_files / 'Epic Games' / 'Elite Dangerous',
        program_files_x86 / 'Epic Games' / 'EliteDangerous',
        program_files_x86 / 'Frontier' / 'EDLaunch',
        program_files / 'Frontier' / 'EDLaunch',
        local_app_data / 'Frontier_Developments',
    ])


def _running_launcher_paths() -> list[Path]:
    found: list[Path] = []
    for proc in _running_processes(LAUNCHER_EXECUTABLE_NAME):
        raw = proc.get('path') if isinstance(proc, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            path = Path(raw).resolve()
        except OSError:
            continue
        found.append(path)
    return _unique_paths(found)


def _live_root_from_executable(exe_path: Path) -> Path | None:
    try:
        resolved = exe_path.resolve()
    except OSError:
        return None
    if resolved.name.casefold() != GAME_EXECUTABLE_NAME.casefold() or not resolved.is_file():
        return None
    if (resolved.parent.name.casefold() != LIVE_PRODUCT_DIR.casefold()
            or resolved.parent.parent.name.casefold() != 'products'):
        return None
    return resolved.parent.parent.parent


def _resolve_explicit_candidates(raw_root: str) -> list[tuple[Path, str | None, Path | None]]:
    try:
        path = Path(raw_root).expanduser().resolve()
    except OSError:
        return []
    if path.is_file():
        name = path.name.casefold()
        if name == LAUNCHER_EXECUTABLE_NAME.casefold():
            return [(path.parent, None, path)]
        if name == GAME_EXECUTABLE_NAME.casefold():
            root = _live_root_from_executable(path)
            return [(root, None, None)] if root is not None else []
        return []
    if path.is_dir():
        name = path.name.casefold()
        if name == LIVE_PRODUCT_DIR.casefold() and path.parent.name.casefold() == 'products':
            return [(path.parent.parent, None, None)]
        if name == 'products':
            return [(path.parent, None, None)]
        return [(path, None, None)]
    return []


def _build_install_record(
    root: Path,
    steam_build: str | None = None,
    launcher_override: Path | None = None,
    fallback_launcher: Path | None = None,
) -> dict | None:
    try:
        resolved_root = root.resolve()
        product = resolved_root / 'Products' / LIVE_PRODUCT_DIR
        exe = product / GAME_EXECUTABLE_NAME
        if not exe.is_file():
            return None
        resolved_product = product.resolve()
        resolved_exe = exe.resolve()
        default_launcher = resolved_root / LAUNCHER_EXECUTABLE_NAME
        if launcher_override is not None:
            launcher = launcher_override.resolve()
        elif default_launcher.is_file():
            launcher = default_launcher.resolve()
        elif fallback_launcher is not None and fallback_launcher.is_file():
            launcher = fallback_launcher.resolve()
        else:
            launcher = default_launcher.resolve()
        return {
            'install_root': str(resolved_root),
            'product_root': str(resolved_product),
            'executable': str(resolved_exe),
            'launcher': str(launcher),
            'build_id': sha256(resolved_exe),
            'steam_build_id': steam_build,
            'executable_bytes': resolved_exe.stat().st_size,
            'present_additions': [
                p.name for p in (resolved_product / 'd3d11.dll', resolved_product / 'd3d11_system.dll') if p.exists()
            ],
            'owned_content': 'unknown; product folder does not establish entitlement',
        }
    except OSError:
        return None


def discover_install(explicit_root: str | None = None) -> dict:
    explicit = str(explicit_root).strip() if explicit_root is not None else ''
    running_launchers: list[Path] | None = None

    def _get_fallback_launcher() -> Path | None:
        nonlocal running_launchers
        if running_launchers is None:
            running_launchers = _running_launcher_paths()
        return running_launchers[0] if len(running_launchers) == 1 else None

    candidates: list[tuple[Path, str | None, Path | None]] = []
    if explicit:
        candidates.extend(_resolve_explicit_candidates(explicit))
        unique: dict[str, dict] = {}
        for root, steam_build, launcher_override in candidates:
            record = _build_install_record(root, steam_build, launcher_override, _get_fallback_launcher())
            if record is not None:
                unique.setdefault(record['executable'].casefold(), record)
        if len(unique) != 1:
            raise RuntimeError(t(
                '지정한 경로에서 Elite Dangerous Live 설치를 찾지 못했습니다(후보 수: {count}): {path}. '
                'EDLaunch.exe와 Products\\{product} 폴더가 있는 설치 폴더를 지정해 주세요.',
                'Could not find an Elite Dangerous Live installation at the specified path (candidates: {count}): {path}. '
                'Point to the install folder containing EDLaunch.exe and Products\\{product}.',
                count=len(unique),
                path=explicit,
                product=LIVE_PRODUCT_DIR,
            ))
        return next(iter(unique.values()))

    # 1. Prefer an already-running Live game process so dual-store installs (e.g. Steam + Epic)
    #    attach directly to the copy the player actually launched.
    live_running_roots: dict[str, Path] = {}
    non_live_running: list[Path] = []
    for proc in _running_processes(GAME_EXECUTABLE_NAME):
        raw = proc.get('path') if isinstance(proc, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            exe_path = Path(raw).resolve()
        except OSError:
            continue
        if exe_path.name.casefold() != GAME_EXECUTABLE_NAME.casefold() or not exe_path.is_file():
            continue
        live_root = _live_root_from_executable(exe_path)
        if live_root is not None:
            live_running_roots.setdefault(str(exe_path).casefold(), live_root)
        else:
            non_live_running.append(exe_path)

    if len(live_running_roots) == 1 and not non_live_running:
        record = _build_install_record(next(iter(live_running_roots.values())), fallback_launcher=_get_fallback_launcher())
        if record is not None:
            return record
    elif len(live_running_roots) + len({str(p).casefold() for p in non_live_running}) > 1:
        total = len(live_running_roots) + len({str(p).casefold() for p in non_live_running})
        raise RuntimeError(t(
            '실행 중인 게임이 여러 개여서 Live 설치를 하나로 식별할 수 없습니다(후보 수: {count}). '
            '사용할 게임 하나만 남기거나 --install-root 또는 runtime/launcher-settings.json의 install_root를 지정해 주세요.',
            'Multiple running game instances were found; cannot identify a single Live installation (candidates: {count}). '
            'Keep only one game running, or set --install-root or install_root in runtime/launcher-settings.json.',
            count=total,
        ))
    elif non_live_running and not live_running_roots:
        folder = non_live_running[0].parent.name or str(non_live_running[0].parent)
        raise RuntimeError(t(
            '실행 중인 게임이 Live 4.x 빌드가 아닙니다({folder}). '
            'Elite Dangerous Live(Horizons 또는 Odyssey)를 실행해 주세요.',
            'The running game is not a Live 4.x build ({folder}). '
            'Please launch Elite Dangerous Live (Horizons or Odyssey).',
            folder=folder,
        ))

    # 2. If a single EDLaunch.exe is currently open and sits beside a valid Live install,
    #    prefer it so dual-store users running one store's launcher stay pinned to that copy.
    running_launchers = _running_launcher_paths()
    if len(running_launchers) == 1:
        active_launcher = running_launchers[0]
        record = _build_install_record(active_launcher.parent, launcher_override=active_launcher)
        if record is not None:
            return record

    # 3. Offline discovery: Steam, Epic manifests, and standard Epic/Standalone paths.
    for library in steam_libraries():
        manifest = library / 'steamapps' / 'appmanifest_359320.acf'
        if not manifest.is_file():
            continue
        try:
            text = manifest.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeDecodeError):
            continue
        install_dir = vdf_value(text, 'installdir')
        if install_dir and Path(install_dir).name == install_dir:
            candidates.append((library / 'steamapps' / 'common' / install_dir, vdf_value(text, 'buildid'), None))

    for launcher_path in running_launchers:
        candidates.append((launcher_path.parent, None, launcher_path))
    for epic_root in epic_install_roots():
        candidates.append((epic_root, None, None))
    for default_root in standard_non_steam_roots():
        candidates.append((default_root, None, None))

    unique = {}
    fallback_launcher = running_launchers[0] if len(running_launchers) == 1 else None
    for root, steam_build, launcher_override in candidates:
        record = _build_install_record(root, steam_build, launcher_override, fallback_launcher)
        if record is not None:
            unique.setdefault(record['executable'].casefold(), record)
    if len(unique) == 0:
        raise RuntimeError(t(
            '현재 Live 설치를 하나로 식별해야 합니다(실행 중 게임·Steam·Epic·Standalone에서 찾지 못했습니다, 후보 수: {count}). '
            '게임을 먼저 실행한 뒤 다시 연결하거나, --install-root 또는 runtime/launcher-settings.json의 install_root에 설치 폴더를 지정해 주세요.',
            'Could not find an Elite Dangerous Live installation (checked running game, Steam, Epic, and Standalone; candidates: {count}). '
            'Start the game first and reconnect, or set your install folder with --install-root or install_root in runtime/launcher-settings.json.',
            count=0,
        ))
    if len(unique) > 1:
        raise RuntimeError(t(
            '현재 Live 설치를 하나로 식별해야 합니다(후보 수: {count}). '
            '사용할 게임을 먼저 실행하거나, --install-root 또는 runtime/launcher-settings.json의 install_root에 설치 폴더를 지정해 주세요.',
            'Multiple Elite Dangerous Live installations were found (candidates: {count}). '
            'Launch the copy you want to use first, or set install_root in runtime/launcher-settings.json (or pass --install-root).',
            count=len(unique),
        ))
    return next(iter(unique.values()))


def bindings_directory() -> Path:
    return Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'Frontier Developments' / 'Elite Dangerous' / 'Options' / 'Bindings'


def read_bindings(directory: Path | None = None, install_root: Path | None = None) -> dict:
    directory = directory or bindings_directory()
    # Live generation 4 has an explicit preset selector; do not prefer a stale
    # Legacy StartPreset.start merely because both files exist.
    selector = directory / 'StartPreset.4.start'
    preset_file = selector if selector.is_file() else directory / 'StartPreset.start'
    contexts = ('general', 'ship', 'srv', 'on_foot')
    empty = {context: {} for context in contexts}
    default_mouse_look = {
        'x_mode': '', 'y_mode': '', 'sensitivity': 3.0,
        'rotate_sensitivity': 1.0, 'pitch_sensitivity': 0.55,
    }
    if not preset_file.is_file():
        return {'confirmed': False, 'reason': 'StartPreset selector missing', 'presets': [],
                'actions': {}, 'actions_by_context': empty, 'files': [], 'unresolved_presets': [],
                'on_foot_mouse_look': dict(default_mouse_look)}
    selector_bytes = preset_file.read_bytes()
    # Interior empty lines have positional meaning; dropping them shifts the
    # following contexts onto the wrong controls.
    presets = [line.strip() for line in selector_bytes.decode('utf-8-sig').splitlines()]
    while presets and not presets[-1]:
        presets.pop()
    if len(presets) not in (1, 4) or any(not preset for preset in presets):
        return {'confirmed': False, 'reason': 'Expected one or four nonempty preset slots',
                'presets': presets, 'actions': {}, 'actions_by_context': empty, 'files': [],
                'unresolved_presets': presets, 'on_foot_mouse_look': dict(default_mouse_look)}
    selected = dict(zip(contexts, presets if len(presets) == 4 else presets * 4))
    actions_by_preset: dict[str, dict[str, list[dict]]] = {}
    mouse_look_by_preset: dict[str, dict] = {}
    files = []
    missing = []
    errors = {}
    for preset in dict.fromkeys(presets):
        if not re.fullmatch(r'[\w .-]+', preset) or preset in ('.', '..'):
            missing.append(preset)
            continue
        matches = sorted(directory.glob(preset + '.*.binds'))
        if preset_file.name == 'StartPreset.4.start':
            matches = [path for path in matches if re.fullmatch(re.escape(preset) + r'\.4\.\d+\.binds', path.name)]
        local_unversioned = directory / (preset + '.binds')
        if not matches and local_unversioned.is_file():
            matches = [local_unversioned]
        if not matches and install_root:
            default = install_root / 'Products' / 'elite-dangerous-odyssey-64' / 'ControlSchemes'
            candidate = default / (preset + '.binds')
            matches = [candidate] if candidate.is_file() else []
        # Never silently select one of several binding generations.
        if len(matches) != 1:
            missing.append(preset)
            continue
        file = matches[0]
        try:
            content = file.read_bytes()
            tree = ET.fromstring(content)
            if tree.get('PresetName') not in (None, preset):
                raise ValueError('XML PresetName differs from the selected preset')
            if preset_file.name == 'StartPreset.4.start' and tree.get('MajorVersion') not in (None, '4'):
                raise ValueError('Selected Live preset has a different major version')
        except (OSError, ET.ParseError, ValueError) as error:
            missing.append(preset)
            errors[preset] = str(error)
            continue
        files.append({'path': str(file.resolve()), 'sha256': hashlib.sha256(content).hexdigest(), 'preset': preset})
        actions: dict[str, list[dict]] = {}
        for action in tree:
            entries = []
            for tag in ('Primary', 'Secondary'):
                key = action.find(tag)
                if key is not None and key.get('Device') == 'Keyboard' and key.get('Key', '') not in ('', '{NoDevice}'):
                    modifiers = key.findall('Modifier')
                    if any(m.get('Device') != 'Keyboard' or not m.get('Key') for m in modifiers):
                        continue
                    entries.append({'key': key.get('Key'), 'modifiers': [m.get('Key') for m in modifiers],
                                    'preset': preset, 'binding_slot': tag.lower()})
            if entries:
                actions[action.tag] = entries
        actions_by_preset[preset] = actions
        mx_el = tree.find('MouseHumanoidXMode')
        my_el = tree.find('MouseHumanoidYMode')
        ms_el = tree.find('MouseHumanoidSensitivity')
        rs_el = tree.find('HumanoidRotateSensitivity')
        ps_el = tree.find('HumanoidPitchSensitivity')
        try:
            sens_val = float(ms_el.get('Value', '3.0')) if ms_el is not None else 3.0
        except (TypeError, ValueError):
            sens_val = 3.0
        try:
            rot_sens = float(rs_el.get('Value', '1.0')) if rs_el is not None else 1.0
        except (TypeError, ValueError):
            rot_sens = 1.0
        try:
            pitch_sens = float(ps_el.get('Value', '0.55')) if ps_el is not None else 0.55
        except (TypeError, ValueError):
            pitch_sens = 0.55
        mouse_look_by_preset[preset] = {
            'x_mode': (mx_el.get('Value', '') if mx_el is not None else '') or '',
            'y_mode': (my_el.get('Value', '') if my_el is not None else '') or '',
            'sensitivity': sens_val if 0.1 <= sens_val <= 20.0 else 3.0,
            'rotate_sensitivity': rot_sens if 0.25 <= rot_sens <= 4.0 else 1.0,
            'pitch_sensitivity': pitch_sens if 0.25 <= pitch_sens <= 4.0 else 0.55,
        }
    actions_by_context = {context: actions_by_preset.get(preset, {}) for context, preset in selected.items()}
    on_foot_mouse = mouse_look_by_preset.get(selected['on_foot'], dict(default_mouse_look))
    return {'confirmed': bool(files) and not missing, 'presets': presets, 'files': files,
            'preset_file': str(preset_file.resolve()), 'preset_file_sha256': hashlib.sha256(selector_bytes).hexdigest(),
            'preset_by_context': selected, 'unresolved_presets': missing, 'errors': errors,
            'actions': actions_by_context['general'], 'actions_by_context': actions_by_context,
            'on_foot_mouse_look': on_foot_mouse}


def bindings_unchanged(bindings: dict) -> bool:
    """Check the exact selector and files that supplied a keyboard action."""
    if not bindings.get('confirmed') or not bindings.get('preset_file'):
        return False
    try:
        if sha256(Path(bindings['preset_file'])) != bindings['preset_file_sha256']:
            return False
        return all(sha256(Path(file['path'])) == file['sha256'] for file in bindings['files'])
    except (OSError, KeyError, ValueError):
        return False


def journal_directory() -> Path:
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        class GUID(ctypes.Structure):
            _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD), ('Data4', ctypes.c_ubyte * 8)]
        guid = GUID(0x4C5C32FF, 0xBB9D, 0x43B0, (ctypes.c_ubyte * 8)(0xB5,0xB4,0x2D,0x72,0xE5,0x4E,0xAA,0xA4))
        path = ctypes.c_wchar_p()
        shell = ctypes.windll.shell32
        shell.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
        if shell.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(path)) == 0:
            try:
                root = Path(path.value)
            finally:
                ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(path, ctypes.c_void_p))
            return root / 'Frontier Developments' / 'Elite Dangerous'
    return Path.home() / 'Saved Games' / 'Frontier Developments' / 'Elite Dangerous'
