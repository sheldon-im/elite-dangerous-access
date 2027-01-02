# EliteDangerousAccess — 개발자 가이드

> **언어 / Language:** [English (developer-guide.md)](developer-guide.md) | 한국어 (developer-guide-kr.md)  
> **관련 문서:** [README](README-kr.md) | [에이전트 및 기여 지침](AGENTS-kr.md) | [플레이어 튜토리얼](tutorial-kr.md) | [로드맵](docs/ROADMAP-kr.md) | [알려진 이슈](docs/KNOWN-ISSUES-kr.md)

이 가이드는 공개 런타임 저장소 `elite-dangerous-access`의 구조, Windows x64 빌드 및 오프라인 테스트 실행 방법, 그리고 외부 리버스엔지니어링 덤프 없이 UI·텔레메트리·비행·전투 기능을 확장하는 절차를 설명합니다.

---

## 1. 저장소 구성

모드를 빌드·테스트·확장하는 데 필요한 모든 정보는 Git에 추적된 소스 파일 안에 들어 있습니다.

- `src/elite_access/` — 제품 런타임(`runtime/`), UI 폴링·제공자(`ui/`), 공식 Journal·Status·Cargo·NavRoute·ModulesInfo 리더, 자율 참여 익명 EDDN 업로더(`eddn_contributor.py`, `eddn_schemas.py`), `/` 모달 대시보드(`dashboard.py`, `dashboard_input.py`), 비행·행성·자세·도킹·함선 컴퓨터 모니터, 순수 오디오 전투 모듈(`combat_audio.py`, `combat_sfx.py`, `combat_arbiter.py`, `combat_tactical_monitor.py`, `combat_survival_monitor.py`), 향상된 3D HRTF 비콘(`enhanced_beacon/`, `spatial_beacon.py`, `horizon_beacon.py`), Prism/NVDA 음성 서비스, 창 전용 `wxPython` 실행기 GUI 및 통합 Frontier 런처 탭(`launcher_window.py`, `launcher_tabs.py`, `launcher_tab_views.py`, `launcher_uia_proxy.py`), `EliteAccessKeyboard` v2 프리셋 생성기, 한/영 다국어(`i18n.py`).
- `native/` — 4개 추적 계층으로 구성된 순수 읽기 전용 런타임 패키지: `native/collector/`(`collector.cpp`, `packet_session.py`, `module_watch.py`), `native/core/`(선언형 체크섬 검증 빌드 프로필 `build_profiles.py`·`profiles/*.json`, `singleton_recipes.py`, `memory.py`, `profile_resolvers.py`, `pools.py`, `datastore.py`, `status.py`, `localisation.py`, `frontier_tokens.py`), `native/hubs/`(기능별 지원 레지스트리 `build_support.py`, `constants.py`·`as3_catalog.py`·`scheduler_*`·`watch_reads.py`를 포함한 `scaleform/`, `UIRootHub`의 `ui_root/`, `ShipStateHub`의 `ship_state/` 및 `bridges/`, `DataFlowHub`의 `data_flow/`, `UniverseHub`의 `universe/` 및 `fss_reader.py`), `native/tests/`(합성 오프라인 단위 테스트 및 `test_architecture_invariants.py`).
- `runner/` — 창·런처 UIA 검사와 안전한 입력 관찰을 위한 읽기 전용 C++ 데스크톱 헬퍼(`desktop.cpp`).
- `scripts/` — 재현 가능한 포터블 릴리스 빌더(`build_portable.ps1`), 오프라인 PR 위생 검사(`check_pr_hygiene.py`), 기여자용 읽기 전용 라이브 진단 스크립트(`diagnose_live.py`).
- `tests/` — 모니터, 음성, 대시보드, 다국어, 단축키, 포터블 패키징, 진단, 런타임 동작을 검증하는 오프라인 단위 테스트.
- `docs/` — 한/영 프로젝트 로드맵([docs/ROADMAP-kr.md](docs/ROADMAP-kr.md))과 알려진 이슈([docs/KNOWN-ISSUES-kr.md](docs/KNOWN-ISSUES-kr.md)).

빌드 산출물(`build/`, `native/build/`), 가상환경(`.venv/`), 실행 중 생성 데이터(`runtime/`)는 `.gitignore`로 제외됩니다.

### 공개 범위와 비공개 범위
이 공개 저장소에는 런타임 빌드, 실행 중인 게임에 대한 읽기 전용 진단, 합성 오프라인 테스트 작성, PR 기여에 필요한 모든 파일이 포함되어 있으며 외부 게임 덤프는 필요하지 않습니다. 원시 `.ovx`/`.abc` 게임 에셋 추출기, 전체 게임 역공학 인덱스, 자동 입력을 보내는 라이브 QA 하네스는 추출된 게임 데이터 없이 저장소 경계를 깔끔하게 유지하기 위해 의도적으로 공개 범위 밖에 둡니다.

---

## 2. 필수 환경 및 초기 설정

### 요구 사항
1. **OS:** Windows 10/11 x64.
2. **Python:** 3.11 (`pyproject.toml`에서 `>=3.11,<3.12` 고정), `uv` 관리.
3. **C++ 컴파일러:** Visual Studio 2022 Build Tools (**C++를 사용한 데스크톱 개발**, x64 MSVC).
4. **스크린 리더(실게임용):** NVDA (Prism이 자동 연동되며, 오프라인 단위 테스트는 NVDA 없이 실행됩니다).

### 초기 설정 명령
저장소 루트에서 PowerShell로 실행합니다.

```powershell
# 1. Python 3.11 가상환경 생성·동기화
uv sync --python 3.11

# 2. 순수 읽기 전용 C++ 메모리 수집기 빌드 및 자체 테스트
./native/build.ps1 -Test

# 3. 데스크톱 헬퍼 빌드
./runner/build.ps1

# 4. 문법 검사 및 한/영 오프라인 테스트 (6절 참고)
uv run python -m compileall -q native src tests scripts access.py access_gui.py
```

---

## 3. 시스템 아키텍처

런타임은 순수 읽기 전용 프로세스 텔레메트리와 공식 게임 파일, 초저지연 NVDA 음성, 3D 공간 오디오를 결합합니다.

1. **네이티브 읽기 전용 메모리 수집기 (`native/collector/collector.cpp`):**
   - `OwnedProcessHandle.attach_readonly`(`src/elite_access/process_control.py`)로 오직 `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE` 권한만 사용해 `EliteDangerous64.exe`에 연결합니다.
   - 배치 패킷(`begin_fast`), 포인터 앵커 검증(`PacketAnchorChanged` 안전 재시도), 선언형 체크섬 검증 `BuildProfile` JSON(`native/core/build_profiles.py`가 `native/core/profiles/*.json`을 로드하며 현재 `b1e9c86c...` Odyssey 4.5.0.2 및 명시적 레거시 `ed5a8f8c...` 4.4.2.1 폴백 테이블 지원), 기능별 지원 게이팅(`native/hubs/build_support.py`: `menus`, `radar`, `contacts`, `docking`, `collision`, `ship_readouts`, `live_data`)을 통해 미검증 패치에 오프셋이 잘못 적용되는 일을 원천 차단합니다.
2. **Scaleform AS3 UI, 토큰 현지화 및 `UIRootHub` (`native/hubs/scaleform/`, `native/hubs/ui_root/`, `native/core/localisation.py`, `native/core/frontier_tokens.py`, `src/elite_access/ui/`):**
   - `GuiFocus`와 모달 우선순위(`DialogBoxApp` > `MainMenuApp` > 정거장 하위 앱·옵션·재배치 > `StationMenu2App`·콕핏 패널 > 도킹 서비스)로 활성 Scaleform 루트를 선택합니다.
   - O(1) `FocusManager.instance._currentFocus` 고속 경로를 우선 사용하고, 필요 시 가지치기된 디스플레이 트리 탐색으로 폴백합니다.
   - 다중 OVL 문자열 테이블에서 Frontier 현지화 토큰을 재귀적으로 해석하며, 미검증 포인터는 안전 차단하고 게임 원본 문구를 그대로 유지합니다.
3. **통합 네이티브 텔레메트리 허브 및 3D 브리지 (`native/hubs/ship_state/`, `native/hubs/data_flow/`, `native/hubs/universe/`):**
   - `ShipStateHub` 및 `DataFlowHub`: 함선 물리, 연료, 열, 보호막, 선체, 화물, 방어, FSD, 미션, 항로, 정거장 데이터를 1-hop Cobra `.data` 풀에서 상시 읽습니다.
   - `ship_state/bridges/radar.py` 및 `sensor.py`: `RadarRenderSystem` 함선 기준 3D 블립과 `SensorSystem` 일반 우주 실거리(m) 접촉·변환 행렬을 읽습니다.
   - `ship_state/bridges/collision.py`: `CollisionWarning` 전방 충돌·근접 상태, 충돌 거리·법선, 함선 4x4 월드 변환을 읽습니다.
   - `ship_state/bridges/docking.py`: `DockingHudCtrl` -> `ShipDockingComponent`로 수동 도킹 패드 정렬(`pad_x/y/z`, 요 오차, 도킹 단계)을 읽습니다.
   - `universe/fss_reader.py`(`UniverseHub.read_fss()` 경유): 전체 스펙트럼 스캐너의 `FSSCtrl`, 스캐너 카메라, 성계에서 아직 찾지 못한 모든 신호, `FssHUDApp` 텍스트를 읽습니다.
   - `core/datastore.py` 및 `core/status.py`: 네이티브 C++ `DataStore`와 `StatusManager` 풀을 읽습니다.
4. **공식 파일 텔레메트리 (`src/elite_access/state_catalog.py`, `official_data.py`, `ship_feedback.py`, `accessibility.py`):**
   - `Journal.*.log`와 `Status.json`, `Cargo.json`, `NavRoute.json`, `ModulesInfo.json`을 UTC 시계 오차 보정(`OfficialClockSync`) 및 0바이트 재시도와 함께 안전하게 읽습니다.
   - `Status.json`의 이산 `Flags` / `Flags2` 토글은 최소 지연으로 즉시 발화합니다.
5. **런타임 코디네이터, 모니터, 공간 오디오 및 UI (`src/elite_access/`):**
   - `src/elite_access/runtime/`: 폴링, 단축키(`DashboardKeyGate` 및 비행축 OS 키 반복 억제), 음성 전달, 게임 무중단 연결·해제를 조율하는 모듈형 `ProductWorker`.
   - 비행·전술 모니터: `flight_monitor.py`, `planetary_monitor.py`, `planetary_geometry.py`, `attitude_monitor.py`, `docking_monitor.py`, `ship_computer_monitor.py`, `celestial_safety/`(4계층 비강압 안전 아비터), `post_jump_avoidance.py`, `obstacle_avoidance.py`, `combat_arbiter.py`, `combat_tactical_monitor.py`, `combat_survival_monitor.py`.
   - 탐사: `fss_guide.py`(음성 내용과 비콘 방향), `fss_types.py`(주파수 막대 위치로 신호 종류 판별), `fss_tone.py`, `runtime/fss_sync.py`(화면에 맞춘 켜기·끄기, 발견마다 한 번만 안내), `exploration_speech.py`(게임 빌드와 무관한 저널 스캔 음성).
   - 오디오·음성: `speech_service.py`(`prismatoid` -> NVDA)와 단일 공유 `synthizer` HRTF 컨텍스트(`_beacon_math.py`, `native/core/compass_geometry.py`, `enhanced_beacon/`, `spatial_beacon.py`, `horizon_beacon.py`, `combat_audio.py`, `combat_sfx.py`).
   - 사용자 제어 및 커뮤니티 기여: `dashboard.py`(`/` 모달 대시보드 + 26개 함선·안전 제어: 게임 바인딩 22개 + 4축 천체 안전 설정), `keyboard_preset.py`(`EliteAccessKeyboard` v2), `launcher_window.py`, `launcher_safety_controls.py`·`launcher_tabs.py`(통합 엘리트 런처 탭 포함 `wxPython` GUI), `eddn_contributor.py`·`eddn_schemas.py`(기본 꺼짐 Live 4.x EDDN 업로더), `i18n.py`(한/영).

---

## 4. 오프라인으로 기능 추가·수정하기

### A. Scaleform UI 리더 수정
1. `native/hubs/scaleform/`에서 대상 화면·HUD 모듈(`labels.py`, `screens/`, `hud/`, `focus*.py`, `root_select.py`)을 찾습니다.
2. 게임 원본 라벨은 그대로 두고, 모드 자체 보조어(단위, 순번, 아이콘 전용 폴백 등)에만 `_pick(ko, en)` / `_t(ko, en, ...)`을 사용합니다.
3. `native/tests/test_scaleform_ui_handler.py` 또는 `native/tests/test_stage2_scaleform_ui.py`에 합성 테스트를 추가하고 `ELITE_ACCESS_LANG=ko`와 `en` 양쪽에서 확인합니다.

### B. Journal 또는 `Status.json` 기능 추가
1. `src/elite_access/state_catalog.py`와 `src/elite_access/ship_feedback.py`를 확인합니다.
2. 임의 번역보다 공식 `*_Localised` 필드를 우선 사용합니다.
3. `tests/test_ship_feedback.py`, `tests/test_accessibility.py`, `tests/test_re_flags2_and_rare_events.py`에 회귀 테스트를 추가합니다.

### C. 대시보드 항목 또는 `왼쪽 Alt` 비행 단축키 추가
1. `FLIGHT_HOTKEY_MAP`(`src/elite_access/dashboard_input.py`)에 등록합니다(오른쪽 Alt 한/영 키를 건드리지 않도록 반드시 왼쪽 Alt만 사용).
2. `HotkeysMixin._handle_hud_hotkey`(`src/elite_access/runtime/hotkeys.py`)에 핸들러를 연결합니다.
3. `dashboard_help_text()`(`src/elite_access/dashboard.py`, 한/영 모두)와 `README*.md`, `tutorial*.md`를 함께 갱신합니다.

### D. 네이티브 3D 브리지 또는 텔레메트리 허브 수정
1. 검증된 구조체 오프셋과 좌표축 규약은 각 브리지 모듈 상단 독스트링에 정리되어 있습니다.
2. 모든 리더는 순수 읽기 전용·안전 차단(빌드 SHA-256, 포인터 정렬, 경계, 유한 부동소수점 검증) 원칙을 유지합니다.
3. `native/tests/test_radar_bridge.py`, `native/tests/test_docking_bridge.py`, `native/tests/test_collision_bridge.py`, `native/tests/test_native_root_hub.py`, `native/tests/test_ship_state_hub.py`, `native/tests/test_universe_hub.py`에 합성 버퍼 테스트를 추가합니다.

### E. 비포커스 `왼쪽 Alt + 방향키` 리뷰 표면 추가하기
포커스가 닿지 않는 화면 영역은 `ReviewCursorRouter`(`src/elite_access/review_cursor.py`)가 단일 2축 규약으로 중계합니다. `왼쪽 Alt + 위/아래`는 세로(줄·행), `왼쪽 Alt + 좌/우`는 가로(열·객체) 이동을 담당하며, 사용하지 않는 축은 비활성으로 유지해 해당 방향키를 게임에 그대로 통과시킵니다.

`build_default_review_router()`는 PR #65의 `LineReader`(`src/elite_access/line_reader.py`)를 호환성을 위해 수정 없이 유지하면서 3계층 우선순위로 표면을 연결합니다.

1. **기본 표면(최우선):** `details_popup`, 은하 지도(`map_panel_text`, `galaxy_map_3d`), 그리고 `router.register(...)`로 등록하는 전용 어댑터(예: 아웃피팅·마켓 스펙용 1D/2D `GridReviewSurface`).
2. **구조화된 `reader_lines` 폴백(`fallback=True`):** 화면이 직접 제공한 `snap.reader_lines`(임무 게시판, 상품 시장, 발사 그룹, `generic_ui` 동반 패널)를 읽습니다.
3. **범용 `generic_text` 폴백(`fallback=True`):** `description`, `companion_texts` 또는 여러 줄 `texts`가 있는 모든 활성 스냅샷에서 `왼쪽 Alt + 위/아래` 한 줄 읽기를 자동으로 제공하며, 짧은 1줄 버튼과 텍스트 입력창에서는 비활성으로 남습니다.

1. 팝업이나 패널 설명 같은 1차원 텍스트는 PR #65의 `LineReader`를 수정 없이 감싸는 `TextLineReviewSurface`를 사용합니다.
2. 아웃피팅·마켓 스펙 같은 1차원 항목 목록이나 2차원 비교 표는 `GridTable` + `GridReviewSurface`를 사용합니다. 1열 표는 `왼쪽 Alt + 좌/우`를 자동으로 비워 두고, 끝 경계에서는 현재 셀을 간결하게 다시 읽으며, `preserve_position=True`(기본값)로 항목을 옮겨도 같은 행 제목과 열 위치를 유지해 비교하기 쉽게 합니다.
3. 커스텀 화면은 `ReviewSurface` 프로토콜(`name`, `sync(context) -> ReviewAxes`, `move(axis, step) -> str | None`, `reset()`)을 구현해 `ReviewCursorRouter`에 등록합니다(필요 시 축별 `vertical_repeat` / `horizontal_repeat` 허용). `DashboardKeyGate`나 `HotkeysMixin`을 직접 수정하지 않고 `UIProvider.current_review_snapshot()`으로 스냅샷을 읽으면 됩니다.

---

## 5. 새 게임 패치 대응

Frontier가 새 `EliteDangerous64.exe` 패치를 배포하면 실행 파일 SHA-256이 바뀌고, 메모리 브리지는 안전을 위해 새 빌드가 검증될 때까지 자동으로 비활성화(fail-closed)됩니다.

1. 공식 `Journal`, `Status.json`, `Cargo.json`, `NavRoute.json`, `ModulesInfo.json` 기반 안내는 메모리 오프셋 없이 계속 동작합니다.
2. `uv run python scripts/diagnose_live.py --no-live --exe "<path-to-EliteDangerous64.exe>"`(또는 게임 실행 중 `--no-live` 없이 실행)으로 새 실행 파일 SHA-256과 `native/hubs/build_support.py` 기능별 활성·비활성 상태를 확인합니다.
3. 체크섬이 검증된 `native/core/profiles/<build_id>.json` 프로필을 추가·갱신합니다(`native/core/build_profiles.py`가 로드 시 스키마와 `content_sha256`을 검증). 아직 `BuildProfile`로 통합되지 않은 빌드별 브리지 테이블도 함께 갱신합니다.
4. 포터블 릴리스 태그를 올리기 전에 한/영 오프라인 전체 테스트, `scripts/check_pr_hygiene.py`, `scripts/diagnose_live.py` 기반 읽기 전용 실게임 스모크 검증을 통과시킵니다.

---

## 6. 테스트, 로컬 실행 및 코드 즉시 반영

### 오프라인 검증 명령 (CI 동일)
```powershell
# 문법 검사
uv run python -m compileall -q native src tests scripts access.py access_gui.py

# C++ 헬퍼 빌드 및 배치 프로토콜 테스트
./native/build.ps1 -Test
./runner/build.ps1
uv run python -m unittest native/tests/test_collector_batch.py -q

# 전체 오프라인 테스트 (한국어)
$env:ELITE_ACCESS_LANG='ko'
uv run python -m unittest discover -s tests -q
uv run python -m unittest native/tests/test_scaleform_ui_handler.py native/tests/test_stage2_scaleform_ui.py native/tests/test_scaleform_core_invariants.py native/tests/test_scaleform_companion_input.py native/tests/test_scaleform_shipyard_model_first.py native/tests/test_galaxy_map_reader.py native/tests/test_map_focus_zones.py native/tests/test_radar_bridge.py native/tests/test_docking_bridge.py native/tests/test_collision_bridge.py native/tests/test_native_root_hub.py native/tests/test_ship_state_hub.py native/tests/test_universe_hub.py native/tests/test_frontier_tokens.py native/tests/test_as3_catalog.py native/tests/test_module_watch.py native/tests/test_ui_scheduler_discovery.py native/tests/test_ui_scheduler_registry.py native/tests/test_packet_session.py native/tests/test_scaleform_constants.py native/tests/test_architecture_invariants.py -q

# 전체 오프라인 테스트 (영어)
$env:ELITE_ACCESS_LANG='en'
uv run python -m unittest discover -s tests -q
uv run python -m unittest native/tests/test_scaleform_ui_handler.py native/tests/test_stage2_scaleform_ui.py native/tests/test_scaleform_core_invariants.py native/tests/test_scaleform_companion_input.py native/tests/test_scaleform_shipyard_model_first.py native/tests/test_galaxy_map_reader.py native/tests/test_map_focus_zones.py native/tests/test_radar_bridge.py native/tests/test_docking_bridge.py native/tests/test_collision_bridge.py native/tests/test_native_root_hub.py native/tests/test_ship_state_hub.py native/tests/test_universe_hub.py native/tests/test_frontier_tokens.py native/tests/test_as3_catalog.py native/tests/test_module_watch.py native/tests/test_ui_scheduler_discovery.py native/tests/test_ui_scheduler_registry.py native/tests/test_packet_session.py native/tests/test_scaleform_constants.py native/tests/test_architecture_invariants.py -q

# PR 위생 검사 (800줄 상한, 한/영 문서 동기화, 안전 스캔)
uv run python scripts/check_pr_hygiene.py --base origin/main --head HEAD
```

### 실행 중인 게임과 함께 라이브 테스트하기
- `EliteDangerousAccess.bat` 또는 `uv run python access_gui.py`로 실행기를 엽니다.
- CLI 실행 방식(`start`, `stop`, `restart`, `status`, `preset {status|apply|restore}`, `gui`):
  ```powershell
  uv run python access.py start
  uv run python access.py status
  uv run python access.py restart
  uv run python access.py stop
  uv run python access.py preset status
  ```
- `attach_readonly` 방식이므로 게임을 켜 둔 상태로 Python 코드를 수정해도 게임이 종료되지 않습니다.
- **중요:** GUI 창 안의 워커 재시작 버튼만 눌러서는 수정된 `.py` 파일이 다시 로드되지 않습니다. 게임은 그대로 두고 실행기 창만 `Alt+F4`로 닫은 뒤 `EliteDangerousAccess.bat`를 다시 실행하면 새 코드가 즉시 적용됩니다.
- 라이브 포커스·발화·저널 로그는 `runtime/sessions/<session_id>/.../observations.jsonl`에서 확인할 수 있습니다.
- 포커스된 컨트롤에 읽을 수 있는 텍스트가 없으면 모드는 역할(예: "버튼")을 읽고, `class_path`(루트부터 컨트롤까지)를 담은 `ui_focus_unlabelled` 이벤트를 로그에 기록합니다. 로그에서 이 이벤트를 검색하면 읽히지 않는 컨트롤을 찾을 수 있습니다.
- 기본 전투 효과음 WAV를 로컬에서 교체해 테스트하려면 `ELITE_ACCESS_COMBAT_SFX_DIR` 환경 변수에 사용자 폴더 경로를 지정하면 됩니다.

### 기여자용 읽기 전용 라이브 진단 (`scripts/diagnose_live.py`)
`scripts/diagnose_live.py`는 이미 공개된 읽기 전용 수집기, `BuildProfile`, `build_support`, 런타임 허브를 재사용해 1회성 진단 리포트와 `observations.jsonl` 최근 오류 요약을 출력합니다. 개인 Windows 사용자 경로는 자동으로 가려집니다.

```powershell
# 오프라인 빌드 지원 및 로그 요약 확인 (게임 실행 불필요)
uv run python scripts/diagnose_live.py --no-live --exe "<path-to-EliteDangerous64.exe>"

# 실행 중인 게임에 대한 1회성 읽기 전용 스냅샷 (평문 또는 JSON)
uv run python scripts/diagnose_live.py
uv run python scripts/diagnose_live.py --only build,focus,ship --json
```

권장 기여 절차:
1. `scripts/diagnose_live.py`(이슈 첨부 시 `--json`)로 현재 `build_id`, 기능 지원 상태, 포커스·허브 출력을 확인합니다.
2. 게임 파일이나 원시 덤프 없이 문제를 재현하는 합성 오프라인 회귀 테스트를 추가합니다.
3. 문법 검사, 한/영 오프라인 테스트, `scripts/check_pr_hygiene.py`를 모두 통과시킵니다.
4. 저장소의 5개 질문 PR 템플릿에 맞춰 PR을 올립니다.

### 로컬에서 포터블 ZIP 직접 빌드하기
GitHub Actions와 동일한 Windows x64 포터블 ZIP을 로컬에서 빌드하고 격리 스모크 테스트까지 실행하려면:

```powershell
./scripts/build_portable.ps1
```
