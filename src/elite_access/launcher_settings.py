"""Persistent user settings for the Elite Dangerous accessibility launcher."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from . import runtime_common as common


VALID_VERBOSITIES: tuple[str, ...] = ('quiet', 'normal', 'verbose')
VALID_LANGUAGES: tuple[str, ...] = ('auto', 'ko', 'en')
VALID_CELESTIAL_GUARD_MODES: tuple[str, ...] = ('off', 'alert_only', 'balanced', 'assisted')
VALID_POST_JUMP_BEHAVIORS: tuple[str, ...] = ('off', 'dethrottle_only', 'dethrottle_and_turn')
VALID_BEACON_DETOUR_POLICIES: tuple[str, ...] = ('never', 'emergency_only', 'auto')
VALID_CELESTIAL_AUDIO_MODES: tuple[str, ...] = ('off', 'emergency_only', 'auto')
DEFAULT_AUDIO_VOLUME_PERCENT: int = 100
VALID_AUDIO_VOLUMES: tuple[int, ...] = (5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100)
SETTINGS_RELATIVE = Path('runtime') / 'launcher-settings.json'
_UNSET: Any = object()


@dataclass(frozen=True)
class LauncherSettings:
    verbosity: str = 'normal'
    horizon_beacon_enabled: bool = True
    post_jump_avoidance_enabled: bool = _UNSET
    auto_attach: bool = True
    install_root: str | None = None
    language: str = 'auto'
    proximity_audio_enabled: bool = _UNSET
    seamless_post_jump_beacon: bool = _UNSET
    eddn_enabled: bool = False
    auto_check_updates: bool = True
    mining_sonar_enabled: bool = False
    audio_volume_percent: int = DEFAULT_AUDIO_VOLUME_PERCENT
    celestial_guard_mode: str = 'balanced'
    post_jump_behavior: str = _UNSET
    beacon_detour_policy: str = 'auto'
    celestial_audio_mode: str = _UNSET

    def __post_init__(self) -> None:
        raw_pjb = self.post_jump_behavior
        if raw_pjb is not _UNSET:
            pjb = raw_pjb if isinstance(raw_pjb, str) and raw_pjb in VALID_POST_JUMP_BEHAVIORS else 'dethrottle_only'
        else:
            pja = self.post_jump_avoidance_enabled if isinstance(self.post_jump_avoidance_enabled, bool) else True
            seam = self.seamless_post_jump_beacon if isinstance(self.seamless_post_jump_beacon, bool) else True
            if not pja:
                pjb = 'off'
            elif not seam:
                pjb = 'dethrottle_and_turn'
            else:
                pjb = 'dethrottle_only'
        object.__setattr__(self, 'post_jump_behavior', pjb)
        object.__setattr__(self, 'post_jump_avoidance_enabled', pjb != 'off')
        object.__setattr__(self, 'seamless_post_jump_beacon', pjb == 'dethrottle_only')

        raw_cam = self.celestial_audio_mode
        if raw_cam is not _UNSET:
            cam = raw_cam if isinstance(raw_cam, str) and raw_cam in VALID_CELESTIAL_AUDIO_MODES else 'auto'
        else:
            prox = self.proximity_audio_enabled if isinstance(self.proximity_audio_enabled, bool) else True
            cam = 'auto' if prox else 'off'
        object.__setattr__(self, 'celestial_audio_mode', cam)
        object.__setattr__(self, 'proximity_audio_enabled', cam != 'off')

        cgm = (
            self.celestial_guard_mode
            if isinstance(self.celestial_guard_mode, str) and self.celestial_guard_mode in VALID_CELESTIAL_GUARD_MODES
            else 'balanced'
        )
        bdp = (
            self.beacon_detour_policy
            if isinstance(self.beacon_detour_policy, str) and self.beacon_detour_policy in VALID_BEACON_DETOUR_POLICIES
            else 'auto'
        )
        object.__setattr__(self, 'celestial_guard_mode', cgm)
        object.__setattr__(self, 'beacon_detour_policy', bdp)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> LauncherSettings:
        if not isinstance(raw, Mapping):
            return cls()
        raw_verb = raw.get('verbosity')
        verbosity = raw_verb if isinstance(raw_verb, str) and raw_verb in VALID_VERBOSITIES else 'normal'
        horizon = raw.get('horizon_beacon_enabled')
        auto_attach = raw.get('auto_attach')
        raw_root = raw.get('install_root')
        install_root = raw_root.strip() if isinstance(raw_root, str) and raw_root.strip() else None
        raw_lang = raw.get('language')
        language = raw_lang if isinstance(raw_lang, str) and raw_lang in VALID_LANGUAGES else 'auto'
        eddn = raw.get('eddn_enabled')
        auto_check = raw.get('auto_check_updates')
        mining_sonar = raw.get('mining_sonar_enabled')
        raw_vol = raw.get('audio_volume_percent')
        audio_volume = (
            raw_vol
            if type(raw_vol) is int and raw_vol in VALID_AUDIO_VOLUMES
            else DEFAULT_AUDIO_VOLUME_PERCENT
        )
        raw_cgm = raw.get('celestial_guard_mode')
        celestial_guard_mode = (
            raw_cgm
            if isinstance(raw_cgm, str) and raw_cgm in VALID_CELESTIAL_GUARD_MODES
            else 'balanced'
        )
        raw_bdp = raw.get('beacon_detour_policy')
        beacon_detour_policy = (
            raw_bdp
            if isinstance(raw_bdp, str) and raw_bdp in VALID_BEACON_DETOUR_POLICIES
            else 'auto'
        )

        raw_pjb = raw.get('post_jump_behavior')
        if isinstance(raw_pjb, str) and raw_pjb in VALID_POST_JUMP_BEHAVIORS:
            post_jump_behavior = raw_pjb
        else:
            raw_pja = raw.get('post_jump_avoidance_enabled')
            pja = raw_pja if isinstance(raw_pja, bool) else True
            raw_seam = raw.get('seamless_post_jump_beacon')
            seam = raw_seam if isinstance(raw_seam, bool) else True
            if not pja:
                post_jump_behavior = 'off'
            elif not seam:
                post_jump_behavior = 'dethrottle_and_turn'
            else:
                post_jump_behavior = 'dethrottle_only'

        raw_cam = raw.get('celestial_audio_mode')
        if isinstance(raw_cam, str) and raw_cam in VALID_CELESTIAL_AUDIO_MODES:
            celestial_audio_mode = raw_cam
        else:
            raw_prox = raw.get('proximity_audio_enabled')
            prox = raw_prox if isinstance(raw_prox, bool) else True
            celestial_audio_mode = 'auto' if prox else 'off'

        return cls(
            verbosity=verbosity,
            horizon_beacon_enabled=horizon if isinstance(horizon, bool) else True,
            post_jump_avoidance_enabled=(post_jump_behavior != 'off'),
            auto_attach=auto_attach if isinstance(auto_attach, bool) else True,
            install_root=install_root,
            language=language,
            proximity_audio_enabled=(celestial_audio_mode != 'off'),
            seamless_post_jump_beacon=(post_jump_behavior == 'dethrottle_only'),
            eddn_enabled=eddn if isinstance(eddn, bool) else False,
            auto_check_updates=auto_check if isinstance(auto_check, bool) else True,
            mining_sonar_enabled=mining_sonar if isinstance(mining_sonar, bool) else False,
            audio_volume_percent=audio_volume,
            celestial_guard_mode=celestial_guard_mode,
            post_jump_behavior=post_jump_behavior,
            beacon_detour_policy=beacon_detour_policy,
            celestial_audio_mode=celestial_audio_mode,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def settings_path(project: Path) -> Path:
    return Path(project).resolve() / SETTINGS_RELATIVE


def load_launcher_settings(project: Path) -> LauncherSettings:
    path = settings_path(project)
    try:
        raw = common.read_json(path, encoding='utf-8-sig')
    except (FileNotFoundError, OSError, ValueError):
        return LauncherSettings()
    return LauncherSettings.from_mapping(raw if isinstance(raw, Mapping) else None)


def save_launcher_settings(project: Path, settings: LauncherSettings | Mapping[str, Any]) -> LauncherSettings:
    normalized = (
        LauncherSettings.from_mapping(settings.to_dict())
        if isinstance(settings, LauncherSettings)
        else LauncherSettings.from_mapping(settings)
    )
    path = settings_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    common.atomic_json(path, normalized.to_dict())
    return normalized
