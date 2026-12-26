"""Persistent user settings for the Elite Dangerous accessibility launcher."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from . import runtime_common as common


VALID_VERBOSITIES: tuple[str, ...] = ('quiet', 'normal', 'verbose')
VALID_LANGUAGES: tuple[str, ...] = ('auto', 'ko', 'en')
DEFAULT_AUDIO_VOLUME_PERCENT: int = 100
VALID_AUDIO_VOLUMES: tuple[int, ...] = (5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100)
SETTINGS_RELATIVE = Path('runtime') / 'launcher-settings.json'


@dataclass(frozen=True)
class LauncherSettings:
    verbosity: str = 'normal'
    horizon_beacon_enabled: bool = True
    post_jump_avoidance_enabled: bool = True
    auto_attach: bool = True
    install_root: str | None = None
    language: str = 'auto'
    proximity_audio_enabled: bool = True
    seamless_post_jump_beacon: bool = True
    eddn_enabled: bool = False
    auto_check_updates: bool = True
    mining_sonar_enabled: bool = False
    audio_volume_percent: int = DEFAULT_AUDIO_VOLUME_PERCENT

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> LauncherSettings:
        if not isinstance(raw, Mapping):
            return cls()
        raw_verb = raw.get('verbosity')
        verbosity = raw_verb if isinstance(raw_verb, str) and raw_verb in VALID_VERBOSITIES else 'normal'
        horizon = raw.get('horizon_beacon_enabled')
        post_jump = raw.get('post_jump_avoidance_enabled')
        auto_attach = raw.get('auto_attach')
        raw_root = raw.get('install_root')
        install_root = raw_root.strip() if isinstance(raw_root, str) and raw_root.strip() else None
        raw_lang = raw.get('language')
        language = raw_lang if isinstance(raw_lang, str) and raw_lang in VALID_LANGUAGES else 'auto'
        proximity_audio = raw.get('proximity_audio_enabled')
        seamless_jump = raw.get('seamless_post_jump_beacon')
        eddn = raw.get('eddn_enabled')
        auto_check = raw.get('auto_check_updates')
        mining_sonar = raw.get('mining_sonar_enabled')
        raw_vol = raw.get('audio_volume_percent')
        audio_volume = (
            raw_vol
            if type(raw_vol) is int and raw_vol in VALID_AUDIO_VOLUMES
            else DEFAULT_AUDIO_VOLUME_PERCENT
        )
        return cls(
            verbosity=verbosity,
            horizon_beacon_enabled=horizon if isinstance(horizon, bool) else True,
            post_jump_avoidance_enabled=post_jump if isinstance(post_jump, bool) else True,
            auto_attach=auto_attach if isinstance(auto_attach, bool) else True,
            install_root=install_root,
            language=language,
            proximity_audio_enabled=proximity_audio if isinstance(proximity_audio, bool) else True,
            seamless_post_jump_beacon=seamless_jump if isinstance(seamless_jump, bool) else True,
            eddn_enabled=eddn if isinstance(eddn, bool) else False,
            auto_check_updates=auto_check if isinstance(auto_check, bool) else True,
            mining_sonar_enabled=mining_sonar if isinstance(mining_sonar, bool) else False,
            audio_volume_percent=audio_volume,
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
