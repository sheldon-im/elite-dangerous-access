"""Spoken notices about game-build support and blocked menu reading."""
from __future__ import annotations

from native.build_support import FEATURES, supported_features

from .i18n import is_korean, pick

# (Korean, English) spoken name for each feature in native.build_support.FEATURES.
FEATURE_NAMES: dict[str, tuple[str, str]] = {
    'menus': ('메뉴', 'menus'),
    'radar': ('레이더', 'radar'),
    'contacts': ('주변 대상 거리', 'nearby contact distances'),
    'docking': ('도킹 패드 안내', 'docking pad guidance'),
    'collision': ('충돌 경고', 'collision warnings'),
    'ship_readouts': ('실시간 함선 상태', 'live ship readouts'),
}


def _names(features: list[str]) -> list[str]:
    return [pick(*FEATURE_NAMES[name]) for name in features]


def _join_en(items: list[str]) -> str:
    if len(items) <= 2:
        return ' and '.join(items)
    return ', '.join(items[:-1]) + ', and ' + items[-1]


def build_support_notice(build_id: str | None) -> str | None:
    """Say which features are off on this build, or None when every feature is supported."""
    supported = supported_features(build_id)
    # 'live_data' falls back to the Journal and Status files, so it is never "not available".
    spoken = [name for name in FEATURES if name in FEATURE_NAMES]
    missing = [name for name in spoken if name not in supported]
    if not missing:
        return None
    working = [name for name in spoken if name in supported]
    if not working:
        return pick(
            '이 게임 빌드의 메모리 읽기를 아직 지원하지 않습니다. 저널과 상태 안내만 동작합니다.',
            'This game build is not supported yet for memory reading. '
            'Only Journal and status announcements work.',
        )
    if is_korean():
        return (
            '이 게임 빌드는 아직 완전히 지원되지 않습니다. '
            f'사용할 수 없음: {", ".join(_names(missing))}. '
            f'계속 동작: {", ".join(_names(working))}, 저널과 상태 안내.'
        )
    return (
        'This game build is not fully supported yet. '
        f'Not available: {_join_en(_names(missing))}. '
        f'Still working: {", ".join(_names(working))}, and Journal and status announcements.'
    )


def menu_block_notice(reason: str) -> str:
    """Spoken reason when menu reading is blocked ('ui_build_unsupported' or 'ui_access_denied')."""
    if reason == 'ui_build_unsupported':
        return pick(
            '현재 게임 빌드의 메뉴 메모리 읽기를 아직 지원하지 않습니다. 공식 저널과 상태 안내만 계속 동작합니다.',
            'This game build is not yet supported for direct menu reading. '
            'Official Journal and status announcements will continue.',
        )
    return pick(
        '게임 프로세스 읽기 권한이 부족해 메뉴를 읽을 수 없습니다. 게임을 관리자 권한으로 실행 중이라면 접근성 런처도 같은 권한으로 실행하세요.',
        'Cannot read in-game menus due to process access denied. If Elite Dangerous is running as '
        'administrator, launch the accessibility runner at the same privilege level.',
    )
