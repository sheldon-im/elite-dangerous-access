# EliteDangerousAccess — 에이전트 및 기여 지침

> **언어 / Language:** [English (AGENTS.md)](AGENTS.md) | 한국어 (AGENTS-kr.md)  
> **관련 문서:** [README](README-kr.md) | [개발자 가이드](developer-guide-kr.md) | [플레이어 튜토리얼](tutorial-kr.md) | [로드맵](docs/ROADMAP-kr.md) | [알려진 이슈](docs/KNOWN-ISSUES-kr.md) | [코드 QA 기준](CODE-QA-kr.md)

이 문서는 공개 저장소 **`elite-dangerous-access`**에서 작업하는 기여자와 AI 코딩 에이전트가 공통으로 지켜야 할 설계, 안전, 검증, 협업 기준을 정의합니다.

---

## 1. 프로젝트 목표와 타협 불가 원칙

EliteDangerousAccess는 **Elite Dangerous** (Windows x64 Live 4.x)에서 NVDA 스크린 리더(Prism)와 3D 공간 HRTF 오디오(Synthizer)만으로 메뉴 탐색, 비행, 도킹, 거래, 미션, 전투, 비상 대응을 표준 키보드 조작으로 직접 수행할 수 있도록 지원합니다.

모든 기여는 아래 네 가지 원칙을 반드시 지켜야 합니다.

1. **초저지연 응답:** 메뉴 이동, `Status.json` 이산 토글, `/` 대시보드 제어, 비행 경보를 최대한 즉각적으로 전달합니다. 전체 트리 순회나 과도한 폴링 대신 O(1) Scaleform `FocusManager` 조회, 1-hop RAM 허브(`ShipStateHub`, `DataFlowHub`, `UIRootHub`), 배치 메모리 패킷, 제한된 읽기 예산을 우선합니다.
2. **원본 UI 충실성 (OCR·시각 분류기 금지):** 모든 발화는 검증된 게임 데이터—공식 `Journal.*.log`, `Status.json`, `Cargo.json`, `NavRoute.json`, `ModulesInfo.json` 파일 또는 검증된 읽기 전용 프로세스 메모리(Scaleform AS3 및 네이티브 3D 텔레메트리)에만 근거합니다. 게임 원본 문구와 Frontier 현지화 토큰을 그대로 보존하며, OCR 엔진·화면 스크래퍼·이미지 분류기를 도입하거나 `unknown` 상태를 추정으로 채우지 않습니다.
3. **순수 읽기 전용 프로세스 검사:** C++ 수집기(`native/collector.cpp`)는 오직 `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE` 권한으로만 연결합니다. DLL 인젝션, 함수 후킹, 게임 바이너리 패치, 게임 메모리 쓰기, 게임 설치 파일 수정, 네트워크 패킷 변조를 절대 수행하지 않습니다.
4. **한/영 이중 언어 동등성 (EN / KO):**
   - **모드 자체 문구 (`src/elite_access/i18n.py`):** 실행기 UI, `/` 대시보드 크롬, 비행·전투 코칭, 오디오 설명, 상태 안내는 영어와 한국어 양쪽을 동일하게 유지하며 게임 원본 라벨은 덮어쓰지 않습니다.
   - **모든 프로젝트 문서 (`*.md` 및 `*-kr.md`):** 프로젝트 문서는 영어 기본 문서와 한국어 문서(`-kr.md`) 한 쌍으로 유지합니다. 외부 기여자는 영어 문서·문자열만 제출해도 되며 한국어 동기화는 병합 후 메인테이너가 맡습니다(CI 위생 검사의 `*-kr.md` 누락 알림은 비차단 경고).

---

## 2. 공개 저장소 범위와 안전 경계

- **순수 런타임 저장소:** 이 공개 저장소는 제품 런타임(`access.py`, `access_gui.py`, `EliteDangerousAccess.bat`, `src/elite_access/`), 읽기 전용 네이티브 C++ 헬퍼(`native/collector.cpp`, `runner/desktop.cpp`), 검증된 빌드 SHA-256 기반 오프셋 테이블(`native/singleton_recipes.py`, `native/sensor_recipes.py`, `native/datastore_bridge.py`, `native/ship_state/constants.py`, `native/ui_root/views.py`, `native/as3_catalog.py`), 오프라인 합성 테스트(`tests/`, `native/test_*.py`)로 구성됩니다.
- **외부 리서치·QA 도구 분리:** 오프라인 PE64 역공학 스캐너와 실게임 자동 QA 하네스는 이 공개 저장소 밖에 별도로 보관합니다. 기여자는 원시 덤프나 게임 바이너리 없이도 빌드·수정·테스트·리뷰를 모두 수행할 수 있습니다.
- **명시적 제외 범위:**
  - 현금 결제·ARX 상점 조작, 사령관 삭제·계정 초기화, 오토파일럿·자동화 봇, 타인 대상 자동 행위, 외부 게시·메시지 전송, 인증·DRM·변조 방지 우회.
- **Git 추가 금지 항목:**
  - 게임 바이너리(`*.exe`, `*.dll`), 게임 자산, 원시 메모리 덤프, 추출된 RE 산출물(`runtime/re-atlas/`), 스크린샷, 세션 로그(`runtime/sessions/`), 개인 세이브 데이터, 로컬 사용자 절대 경로(`C:\Users\<이름>`), 자격 증명·토큰, 빌드 산출물(`build/`, `native/build/`, `.venv/`).
- **실게임 시험 시 안전 습관:**
  - Steam 설치본은 평상시처럼 실행하며 로그인·2단계 인증·계정 연결을 자동화하지 않습니다.
  - 게임 내 키 지정 대기창을 열어 둔 채 창 전환(`Alt+Tab`)을 하지 않습니다(`Alt`가 임시 바인딩으로 잡힐 수 있습니다).
  - `access-gui` 창 안의 워커 재시작 버튼만으로는 수정된 `.py` 파일이 다시 로드되지 않으므로, 게임은 그대로 두고 실행기 창만 `Alt+F4`로 닫았다가 `EliteDangerousAccess.bat`를 다시 실행합니다.

---

## 3. 오프라인 개발 및 빌드 오프셋 안전 규칙

- **외부 덤프 불필요:** 검증된 Scaleform 구조, 네이티브 3D 구조체 오프셋, 빌드별 테이블, 합성 픽스처가 모두 코드에 포함되어 있습니다.
- **빌드 검증 기반 안전 차단(Fail-Closed):** 메모리 브리지는 정확한 `EliteDangerous64.exe` SHA-256 빌드 ID에 엄격하게 묶여 있습니다. 검증되지 않은 새 게임 빌드에 이전 오프셋을 추정 적용하지 않으며, 미검증 빌드에서는 안전하게 비활성화되어 공식 Journal/Status 안내만 계속 동작해야 합니다.
- **모듈 크기와 허브 경계 유지(권고):** 새 프로덕션 Python 모듈은 가능하면 간결하게 유지하고(권장 600~800줄 이하), 단일 읽기 전용 허브 경계(`UIRootHub`, `ShipStateHub`, `DataFlowHub`)를 존중합니다. CI의 모듈 크기 검사는 병합을 막지 않는 비차단 권고 경고로 운영합니다.

---

## 4. PR 제출 전 필수 검증 게이트

- **빌드 스택:** Windows 10/11 x64, Python 3.11(`uv`), Visual Studio 2022 C++ x64 Build Tools(`native/build.ps1`, `runner/build.ps1`).
- **필수 오프라인 검증 (`.github/workflows/offline-ci.yml`과 동일):**
  1. 문법 검사:
     ```powershell
     uv run python -m compileall -q native src tests scripts access.py access_gui.py
     ```
  2. `ELITE_ACCESS_LANG=ko`와 `ELITE_ACCESS_LANG=en` **양쪽**에서 전체 `tests/`와 활성 런타임 네이티브 22종 테스트 통과:
     ```powershell
     uv run python -m unittest discover -s tests -q
     uv run python -m unittest native/test_scaleform_ui_handler.py native/test_radar_bridge.py native/test_stage2_scaleform_ui.py native/test_docking_bridge.py native/test_collision_bridge.py native/test_native_root_hub.py native/test_ship_state_hub.py native/test_frontier_tokens.py native/test_as3_catalog.py native/test_current_menu_probe.py native/test_current_menu_reader.py native/test_focus_manager_domain.py native/test_focus_manager_static.py native/test_menu_discovery.py native/test_menu_watch_probe.py native/test_module_watch.py native/test_registered_ui_acquisition.py native/test_ui_button_ownership.py native/test_ui_scheduler_discovery.py native/test_ui_scheduler_registry.py native/test_galaxy_map_reader.py native/test_map_focus_zones.py -q
     ```
  3. C++ 헬퍼 빌드 및 배치 프로토콜 검사(CI에서 모든 PR마다 실행되며, `native/collector.cpp` 또는 `runner/desktop.cpp` 수정 시 로컬에서도 필수):
     ```powershell
     ./native/build.ps1 -Test
     ./runner/build.ps1
     uv run python -m unittest native/test_collector_batch.py -q
     ```
  4. 버그 수정 시 `ko`/`en` 양쪽에서 결함을 재현·검증하는 오프라인 회귀 테스트 추가.
- **증거 정직성:** 오프라인 단위 테스트, 실게임 로그·메모리 확인, 플레이어 직접 NVDA 청취 확인을 명확히 구분하고, 실행하지 않은 검증을 통과했다고 보고하지 않습니다.

---

## 5. Git 워크플로, 템플릿 및 협업 규칙

- **의도 단위 커밋:** 독립적으로 설명·검증·되돌리기가 가능한 하나의 의도 단위로 커밋하며 구현과 테스트를 함께 묶습니다. 무관한 변경을 섞거나 `git add -A` / `git add .`를 맹목적으로 쓰지 않습니다.
- **필수 이슈·PR 템플릿:** 모든 GitHub 이슈와 PR(수동·CLI·자동화 포함)은 저장소의 통합 5문항 영문 템플릿을 따릅니다.
  - 이슈: [.github/ISSUE_TEMPLATE/issue.yml](.github/ISSUE_TEMPLATE/issue.yml) (`[Area]` 접두어, `severity:*`·`area:*` 라벨, `## 1.`~`## 5.`, `## Evidence & Metadata`, `## Acceptance Criteria`)
  - PR: [.github/PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md) (`## 1.`~`## 5.`, `## Scope Summary`, `## Verification Evidence`)
  - **이슈 연결 기준 (`Fixes #` vs `Refs #`):**
    - **`Fixes #<이슈번호>` (병합 시 자동 종료):** 1개 PR로 이슈 **전체**를 완결하며 오프라인 회귀 테스트·확보된 덤프·순수 파서/문구/설정으로 해결이 명백하거나 병합 전 실게임 검증을 마친 경우 사용합니다. 외부 기여자 이슈를 닫을 때는 병합 전에 감사·크레딧 코멘트를 먼저 남깁니다.
    - **`Refs #<이슈번호>` (병합 후 유지):** 여러 PR로 나뉜 부분 해결, 병합 후 실게임 확인이 필요한 항목(런타임 타이밍·실시간 메모리·오디오 체감·덤프 미확보 화면·외부 하드웨어 의존), 또는 `eda-qa-bot[bot]`이 실게임 자동 재검증으로 관리하는 `qa-bug` 이슈에만 사용합니다.
  - 1~3항은 플레이어가 귀와 키보드로 체감하는 결과(`Before -> After`)를 쉬운 언어로 적고, 내부 파일·클래스 이름은 4~5항과 Scope/Evidence에 분리합니다. 해당 없는 항목은 억지로 채우지 않고 `N/A`로 적습니다.
- **독자 중심 문서 작성:** 플레이어와 기여자에게 직접 전달하는 간결하고 스크린 리더 친화적인 문체(짧은 문단, 번호 목록, 평문, 장식용 ASCII 다이어그램 금지)를 유지합니다.
- **승인 경계:** AI 에이전트는 메인테이너의 명시적 승인 없이 강제 푸시, PR 병합, 릴리스 게시, 브랜치 보호 변경, 외부 전송을 수행하지 않습니다. 차단 우선 QA 판정(차단급 결함·회귀 집중, 한국어 동기화·모듈 크기 비차단, 최소 재리뷰 라운드) 및 재검증 기반 종료 규칙은 [CODE-QA-kr.md](CODE-QA-kr.md)를 따릅니다.
