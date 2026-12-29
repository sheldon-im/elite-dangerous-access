"""Helpers for launcher disk-settings sync, external-runner status, and labels."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable
import uuid

from . import i18n
from .launcher_help import _SHORTCUT_HELP_EN, _SHORTCUT_HELP_KO
from .launcher_settings import (
    LauncherSettings,
    VALID_BEACON_DETOUR_POLICIES,
    VALID_CELESTIAL_AUDIO_MODES,
    VALID_CELESTIAL_GUARD_MODES,
    VALID_POST_JUMP_BEHAVIORS,
    settings_path,
)
from .runtime import PRODUCT_ACTIVE, PRODUCT_OWNER_EXIT_PENDING, PRODUCT_RECOVERY, PRODUCT_STOPPED


_PHASE_LABELS: dict[str, tuple[str, str]] = {
    'idle': ('대기 중', 'Idle'),
    'waiting_for_game': ('게임 실행 대기 중', 'Waiting for game'),
    'launching_game': ('Steam으로 런처 여는 중', 'Opening launcher via Steam'),
    'connecting': ('실행 중인 게임에 연결 중', 'Connecting to running game'),
    'connected': ('연결됨 (접근성 안내 활성)', 'Connected (accessibility active)'),
    'paused': ('일시정지 (게임 유지)', 'Paused (game kept running)'),
    'stopping': ('정리 중', 'Stopping'),
    'error': ('오류 발생', 'Error'),
}

_VERBOSITY_LABELS: dict[str, tuple[str, str]] = {
    'quiet': ('조용함 (quiet)', 'Quiet'),
    'normal': ('보통 (normal)', 'Normal'),
    'verbose': ('자세함 (verbose)', 'Verbose'),
}

_LANGUAGE_LABELS: dict[str, tuple[str, str]] = {
    'auto': ('자동 (Windows)', 'Auto (Windows)'),
    'ko': ('한국어', 'Korean'),
    'en': ('English', 'English'),
}

_CELESTIAL_GUARD_MODE_LABELS: dict[str, tuple[str, str]] = {
    'off': ('끄기 (off)', 'Off'),
    'alert_only': ('경고만 (alert_only)', 'Alerts Only'),
    'balanced': ('균형 (balanced, 기본값)', 'Balanced (Default)'),
    'assisted': ('적극 보조 (assisted)', 'Assisted'),
}

_POST_JUMP_BEHAVIOR_LABELS: dict[str, tuple[str, str]] = {
    'off': ('끄기 (off)', 'Off'),
    'dethrottle_only': ('자동 감속만 (dethrottle_only, 기본값)', 'Dethrottle Only (Default)'),
    'dethrottle_and_turn': ('감속 및 회피 선회 (dethrottle_and_turn)', 'Dethrottle & Turn'),
}

_BEACON_DETOUR_POLICY_LABELS: dict[str, tuple[str, str]] = {
    'never': ('우회 안 함 (never)', 'Never Detour'),
    'emergency_only': ('비상 시만 (emergency_only)', 'Emergency Only'),
    'auto': ('자동 (auto, 기본값)', 'Auto (Default)'),
}

_CELESTIAL_AUDIO_MODE_LABELS: dict[str, tuple[str, str]] = {
    'off': ('끄기 (off)', 'Off'),
    'emergency_only': ('비상 시만 (emergency_only)', 'Emergency Only'),
    'auto': ('자동 (auto, 기본값)', 'Auto (Default)'),
}

# Explicit Korean lookup aliases retained for backward compatibility.
PHASE_LABELS_KR: dict[str, str] = {key: pair[0] for key, pair in _PHASE_LABELS.items()}
VERBOSITY_LABELS_KR: dict[str, str] = {key: pair[0] for key, pair in _VERBOSITY_LABELS.items()}


def phase_label(phase: str, *, lang: str | None = None) -> str:
    pair = _PHASE_LABELS.get(phase)
    return i18n.pick(pair[0], pair[1], lang=lang) if pair is not None else phase


def verbosity_label(verbosity: str, *, lang: str | None = None) -> str:
    pair = _VERBOSITY_LABELS.get(verbosity)
    return i18n.pick(pair[0], pair[1], lang=lang) if pair is not None else verbosity


def language_label(code: str, *, lang: str | None = None) -> str:
    pair = _LANGUAGE_LABELS.get(code)
    return i18n.pick(pair[0], pair[1], lang=lang) if pair is not None else code


def celestial_guard_mode_label(mode: str, *, lang: str | None = None) -> str:
    pair = _CELESTIAL_GUARD_MODE_LABELS.get(mode)
    return i18n.pick(pair[0], pair[1], lang=lang) if pair is not None else mode


def post_jump_behavior_label(behavior: str, *, lang: str | None = None) -> str:
    pair = _POST_JUMP_BEHAVIOR_LABELS.get(behavior)
    return i18n.pick(pair[0], pair[1], lang=lang) if pair is not None else behavior


def beacon_detour_policy_label(policy: str, *, lang: str | None = None) -> str:
    pair = _BEACON_DETOUR_POLICY_LABELS.get(policy)
    return i18n.pick(pair[0], pair[1], lang=lang) if pair is not None else policy


def celestial_audio_mode_label(mode: str, *, lang: str | None = None) -> str:
    pair = _CELESTIAL_AUDIO_MODE_LABELS.get(mode)
    return i18n.pick(pair[0], pair[1], lang=lang) if pair is not None else mode


def audio_volume_label(percent: int, *, lang: str | None = None) -> str:
    val = int(percent)
    if val == 100:
        return i18n.pick('100% (기본값)', '100% (Default)', lang=lang)
    return f'{val}%'


def shortcut_help_text(*, lang: str | None = None) -> str:
    return i18n.pick(_SHORTCUT_HELP_KO, _SHORTCUT_HELP_EN, lang=lang)


def read_settings_file_sha256(project: Path) -> str | None:
    path = settings_path(project)
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()


def load_settings_if_changed(
    project: Path,
    previous_sha256: str | None,
    *,
    cli_install_root: str | None = None,
) -> tuple[bool, str | None, LauncherSettings | None]:
    path = settings_path(project)
    try:
        raw_bytes = path.read_bytes()
        digest: str | None = hashlib.sha256(raw_bytes).hexdigest()
    except FileNotFoundError:
        raw_bytes = None
        digest = None
    except OSError:
        return False, previous_sha256, None

    if digest == previous_sha256:
        return False, digest, None

    if raw_bytes is not None:
        try:
            parsed = json.loads(raw_bytes.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            return False, previous_sha256, None
        loaded = LauncherSettings.from_mapping(parsed if isinstance(parsed, Mapping) else None)
    else:
        loaded = LauncherSettings()

    if cli_install_root and loaded.install_root != cli_install_root:
        loaded = replace(loaded, install_root=cli_install_root)
    return True, digest, loaded


def read_external_product_runner_state(
    project: Path,
    *,
    read_state_fn: Callable[[Path], dict[str, Any]],
    current_pid: int | None = None,
) -> dict[str, Any] | None:
    try:
        state = read_state_fn(project)
    except Exception:
        return None
    if not isinstance(state, dict):
        return None
    if state.get('mode') != 'product' or state.get('running') is not True:
        return None
    if state.get('phase') in {'closed', 'failed', 'interrupted'}:
        return None
    runner = state.get('runner')
    if not isinstance(runner, dict):
        return None
    pid = runner.get('pid')
    owner_pid = os.getpid() if current_pid is None else current_pid
    if not isinstance(pid, int) or pid == owner_pid:
        return None
    return state


def map_external_runner_phase(ext_phase: Any) -> str:
    if ext_phase == PRODUCT_ACTIVE:
        return 'connected'
    if ext_phase == 'waiting_for_game':
        return 'waiting_for_game'
    if ext_phase == 'launching':
        return 'launching_game'
    if ext_phase == PRODUCT_STOPPED:
        return 'paused'
    if ext_phase in {PRODUCT_RECOVERY, PRODUCT_OWNER_EXIT_PENDING}:
        return 'stopping'
    return 'connecting'


def build_product_worker_config(project: Path, settings: LauncherSettings) -> dict[str, Any]:
    session_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8]
    return {
        'mode': 'product',
        'session_id': session_id,
        'project': str(project),
        'install_root': settings.install_root,
        'observe_existing': False,
        'attach_existing': True,
        'auto_launch': False,
        'exit_on_stop': True,
        'launch_token': uuid.uuid4().hex,
        'background': False,
        'settings': settings.to_dict(),
    }


@dataclass(frozen=True)
class WorkerExitOutcome:
    phase: str
    desired_active: bool
    clear_game: bool = False
    clear_attach_mode: bool = False
    error_text: str | None = None
    external_stopped: bool = False
    log_kind: str | None = None


def classify_worker_exit(
    wstate: Mapping[str, Any],
    *,
    closing: bool,
    desired_active: bool,
    reconnect_requested: bool,
) -> WorkerExitOutcome:
    last_err = wstate.get('last_error')
    stop_reason = wstate.get('stop_reason')
    if closing:
        return WorkerExitOutcome(phase='idle', desired_active=desired_active)
    if reconnect_requested:
        return WorkerExitOutcome(phase='connecting', desired_active=desired_active)
    if not desired_active:
        return WorkerExitOutcome(
            phase='paused',
            desired_active=False,
            clear_attach_mode=True,
            log_kind='paused',
        )
    if stop_reason == 'game_exited':
        return WorkerExitOutcome(
            phase='waiting_for_game',
            desired_active=True,
            clear_game=True,
            clear_attach_mode=True,
            log_kind='game_exited',
        )
    if last_err:
        return WorkerExitOutcome(
            phase='error',
            desired_active=False,
            clear_attach_mode=True,
            error_text=str(last_err),
            log_kind='error',
        )
    return WorkerExitOutcome(
        phase='paused',
        desired_active=False,
        clear_attach_mode=True,
        external_stopped=True,
        log_kind='external_stop',
    )


def format_last_error(code: str | None, detail: str | None) -> str | None:
    if code is None:
        return None
    if code == 'launcher_login_required':
        return i18n.pick(
            '런처 로그인이 필요합니다. 런처에서 로그인한 뒤 실행해 주세요.',
            'Launcher login is required. Please sign in through the launcher and try again.',
        )
    if code == 'launcher_not_ready':
        return i18n.t(
            '런처가 게임 실행 준비 상태가 아닙니다 (현재 버튼: {button}).',
            'Launcher is not ready to start the game (current button: {button}).',
            button=detail or i18n.pick('미확인', 'unknown'),
        )
    if code == 'multiple_game_processes':
        return i18n.pick(
            '게임 프로세스가 여러 개 실행 중이어서 연결할 수 없습니다.',
            'Cannot attach because multiple game processes are running.',
        )
    return detail


def format_nvda_status(state: str, detail: str | None) -> str:
    if state == 'available':
        return i18n.t('정상 ({backend})', 'OK ({backend})', backend=detail or 'prism')
    if state == 'unavailable':
        return i18n.pick('연결되지 않음', 'Not connected')
    if state == 'delivery_failed':
        return i18n.pick('전달 오류', 'Delivery error')
    if state == 'error':
        return i18n.t('오류 ({err})', 'Error ({err})', err=detail or 'Error')
    return i18n.pick('미확인', 'Not checked')


def render_launcher_status_text(
    *,
    phase: str,
    label: str,
    game_detected: bool,
    game_pid: int | None,
    attach_mode: str | None,
    preset_active: bool,
    preset_ship_name: str | None,
    nvda_status: str,
    settings: LauncherSettings,
    build_id: str | None,
    last_error: str | None,
) -> str:
    if game_detected and game_pid is not None:
        game_txt = i18n.t('실행 중 (PID {pid})', 'Running (PID {pid})', pid=game_pid)
    elif game_detected:
        game_txt = i18n.pick('실행 중', 'Running')
    else:
        game_txt = i18n.pick('실행되지 않음', 'Not running')
    if attach_mode == 'attached_readonly' and phase == 'connected':
        game_txt += i18n.pick(' — 읽기 전용 무중단 연결', ' — read-only live attach')
    elif attach_mode == 'external_runner' and phase == 'connected':
        game_txt += i18n.pick(' — 외부 접근성 실행기 연결됨', ' — external accessibility runner active')
    if preset_active:
        preset_txt = i18n.pick('EliteAccessKeyboard 적용됨', 'EliteAccessKeyboard active')
    elif preset_ship_name:
        preset_txt = i18n.t(
            '미적용 (현재: {name})',
            'Not applied (current: {name})',
            name=preset_ship_name,
        )
    else:
        preset_txt = i18n.pick('미적용', 'Not applied')
    lines = [
        i18n.t('모드 상태: {label}', 'Mod status: {label}', label=label),
        i18n.t('게임 상태: {game}', 'Game status: {game}', game=game_txt),
        i18n.t('음성 출력(NVDA/Prism): {nvda}', 'Speech output (NVDA/Prism): {nvda}', nvda=nvda_status),
        i18n.t('키보드 프리셋: {preset}', 'Keyboard preset: {preset}', preset=preset_txt),
        i18n.t(
            '안내량: {verb}',
            'Verbosity: {verb}',
            verb=verbosity_label(settings.verbosity),
        ),
        i18n.t(
            '언어: {language}',
            'Language: {language}',
            language=language_label(settings.language),
        ),
        i18n.t(
            '오디오 비콘 음량: {volume}',
            'Audio beacon volume: {volume}',
            volume=audio_volume_label(settings.audio_volume_percent),
        ),
        i18n.t(
            '천체 안전: 가드={guard}, 도약 후={pja}, 우회={detour}, 오디오={audio}',
            'Celestial safety: guard={guard}, post-jump={pja}, detour={detour}, audio={audio}',
            guard=celestial_guard_mode_label(settings.celestial_guard_mode),
            pja=post_jump_behavior_label(settings.post_jump_behavior),
            detour=beacon_detour_policy_label(settings.beacon_detour_policy),
            audio=celestial_audio_mode_label(settings.celestial_audio_mode),
        ),
        i18n.t(
            'EDDN 커뮤니티 기여: {eddn}',
            'EDDN community sharing: {eddn}',
            eddn=(
                i18n.pick('켜짐 (익명 시장·성계 데이터 공유)', 'On (sharing anonymized market & system data)')
                if settings.eddn_enabled
                else i18n.pick('꺼짐 (자율 참여)', 'Off (opt-in)')
            ),
        ),
    ]
    if build_id:
        lines.append(i18n.t('게임 빌드: {bid}...', 'Game build: {bid}...', bid=build_id[:16]))
    if last_error:
        lines.append(i18n.t('최근 오류: {err}', 'Last error: {err}', err=last_error))
    return '\r\n'.join(lines)


def merge_launcher_settings(current: LauncherSettings, **updates: Any) -> LauncherSettings:
    merged = current.to_dict()
    post_jump_keys = {'post_jump_behavior', 'post_jump_avoidance_enabled', 'seamless_post_jump_beacon'}
    audio_keys = {'celestial_audio_mode', 'proximity_audio_enabled'}
    for key, val in updates.items():
        if val is None or key in post_jump_keys or key in audio_keys:
            continue
        merged[key] = val

    raw_pjb = updates.get('post_jump_behavior')
    if isinstance(raw_pjb, str) and raw_pjb in VALID_POST_JUMP_BEHAVIORS:
        merged['post_jump_behavior'] = raw_pjb
        merged['post_jump_avoidance_enabled'] = raw_pjb != 'off'
        merged['seamless_post_jump_beacon'] = raw_pjb == 'dethrottle_only'
    elif 'post_jump_avoidance_enabled' in updates or 'seamless_post_jump_beacon' in updates:
        raw_pja = updates.get('post_jump_avoidance_enabled')
        raw_seam = updates.get('seamless_post_jump_beacon')
        pja = raw_pja if isinstance(raw_pja, bool) else current.post_jump_avoidance_enabled
        seam = raw_seam if isinstance(raw_seam, bool) else None
        if not pja:
            merged['post_jump_behavior'] = 'off'
            merged['post_jump_avoidance_enabled'] = False
            merged['seamless_post_jump_beacon'] = False
        elif seam is not None:
            pjb = 'dethrottle_only' if seam else 'dethrottle_and_turn'
            merged['post_jump_behavior'] = pjb
            merged['post_jump_avoidance_enabled'] = True
            merged['seamless_post_jump_beacon'] = seam
        elif current.post_jump_behavior == 'off':
            merged['post_jump_behavior'] = 'dethrottle_only'
            merged['post_jump_avoidance_enabled'] = True
            merged['seamless_post_jump_beacon'] = True
        else:
            merged['post_jump_behavior'] = current.post_jump_behavior
            merged['post_jump_avoidance_enabled'] = True
            merged['seamless_post_jump_beacon'] = current.post_jump_behavior == 'dethrottle_only'

    raw_cam = updates.get('celestial_audio_mode')
    if isinstance(raw_cam, str) and raw_cam in VALID_CELESTIAL_AUDIO_MODES:
        merged['celestial_audio_mode'] = raw_cam
        merged['proximity_audio_enabled'] = raw_cam != 'off'
    elif isinstance(updates.get('proximity_audio_enabled'), bool):
        prox = updates['proximity_audio_enabled']
        if not prox:
            merged['celestial_audio_mode'] = 'off'
            merged['proximity_audio_enabled'] = False
        elif current.celestial_audio_mode == 'off':
            merged['celestial_audio_mode'] = 'auto'
            merged['proximity_audio_enabled'] = True
        else:
            merged['celestial_audio_mode'] = current.celestial_audio_mode
            merged['proximity_audio_enabled'] = True

    if 'celestial_guard_mode' in updates and updates['celestial_guard_mode'] is not None:
        cgm = updates['celestial_guard_mode']
        if isinstance(cgm, str) and cgm in VALID_CELESTIAL_GUARD_MODES:
            merged['celestial_guard_mode'] = cgm
    if 'beacon_detour_policy' in updates and updates['beacon_detour_policy'] is not None:
        bdp = updates['beacon_detour_policy']
        if isinstance(bdp, str) and bdp in VALID_BEACON_DETOUR_POLICIES:
            merged['beacon_detour_policy'] = bdp

    return LauncherSettings.from_mapping(merged)


def format_worker_attach_log(pid: int, *, reconnecting: bool) -> str:
    if reconnecting:
        return i18n.t(
            '실행 중인 게임(PID {pid})에 다시 연결합니다.',
            'Reconnecting to running game (PID {pid}).',
            pid=pid,
        )
    return i18n.t(
        '실행 중인 게임(PID {pid})을 감지해 연결합니다.',
        'Detected running game (PID {pid}); attaching.',
        pid=pid,
    )


def format_settings_saved_log(settings: LauncherSettings) -> str:
    horizon_txt = i18n.pick('켜짐', 'on') if settings.horizon_beacon_enabled else i18n.pick('꺼짐', 'off')
    mining_txt = i18n.pick('켜짐', 'on') if settings.mining_sonar_enabled else i18n.pick('꺼짐', 'off')
    eddn_txt = i18n.pick('켜짐', 'on') if settings.eddn_enabled else i18n.pick('꺼짐', 'off')
    update_txt = i18n.pick('켜짐', 'on') if settings.auto_check_updates else i18n.pick('꺼짐', 'off')
    return i18n.t(
        '설정을 저장했습니다 (안내량={verbosity}, 언어={language}, 오디오 음량={volume}%, 수평 유도음={horizon}, 천체 가드={guard}, 도약 후={post_jump}, 비콘 우회={detour}, 천체 오디오={audio}, 채굴 소나={mining_sonar}, EDDN 기여={eddn}, 자동 업데이트 확인={auto_update}).',
        'Settings saved (verbosity={verbosity}, language={language}, audio volume={volume}%, horizon beacon={horizon}, celestial guard={guard}, post-jump={post_jump}, detour policy={detour}, celestial audio={audio}, mining sonar={mining_sonar}, EDDN={eddn}, auto-update check={auto_update}).',
        verbosity=settings.verbosity,
        language=language_label(settings.language),
        volume=settings.audio_volume_percent,
        horizon=horizon_txt,
        guard=settings.celestial_guard_mode,
        post_jump=settings.post_jump_behavior,
        detour=settings.beacon_detour_policy,
        audio=settings.celestial_audio_mode,
        mining_sonar=mining_txt,
        eddn=eddn_txt,
        auto_update=update_txt,
    )


def apply_runner_telemetry_locked(ctrl: Any, state: Mapping[str, Any]) -> None:
    game = state.get('game')
    if isinstance(game, dict) and isinstance(game.get('pid'), int):
        ctrl._game_detected = True
        ctrl._game_pid = game['pid']
    if state.get('build_id'):
        ctrl._build_id = str(state['build_id'])
    nvda = state.get('nvda')
    if nvda == 'available':
        ctrl._nvda_state = 'available'
        ctrl._nvda_detail = str(state.get('speech_backend') or 'prism')
    elif nvda == 'unavailable':
        ctrl._nvda_state = 'unavailable'
        ctrl._nvda_detail = None
    elif nvda == 'delivery_failed':
        ctrl._nvda_state = 'delivery_failed'
        ctrl._nvda_detail = None


def cleanup_aborted_worker(worker: Any) -> None:
    if worker is None:
        return
    if hasattr(worker, 'request_stop'):
        try:
            worker.request_stop()
        except Exception:
            pass
    if hasattr(worker, 'close'):
        try:
            worker.close()
        except Exception:
            pass


def format_worker_exit_log(outcome: WorkerExitOutcome) -> str | None:
    if outcome.log_kind == 'game_exited':
        return i18n.pick(
            '게임이 종료되었습니다. 다음 실행을 자동으로 대기합니다.',
            'Game exited. Waiting automatically for the next launch.',
        )
    if outcome.log_kind == 'error' and outcome.error_text:
        return i18n.t(
            '연결이 중단되었습니다: {err}',
            'Connection interrupted: {err}',
            err=outcome.error_text,
        )
    if outcome.log_kind == 'external_stop':
        return i18n.pick(
            '외부 중지 요청으로 접근성 안내를 일시정지했습니다.',
            'Paused accessibility guidance by external stop request.',
        )
    if outcome.log_kind == 'paused':
        return i18n.pick(
            '접근성 안내를 일시정지했습니다 (게임은 계속 실행됩니다).',
            'Paused accessibility guidance (game keeps running).',
        )
    return None
