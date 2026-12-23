# EliteDangerousAccess — 코드 QA 기준

> **언어 / Language:** [English (CODE-QA.md)](CODE-QA.md) | 한국어 (CODE-QA-kr.md)  
> **관련 문서:** [README](README-kr.md) | [AGENTS-kr.md](AGENTS-kr.md) | [개발자 가이드](developer-guide-kr.md) | [알려진 이슈](docs/KNOWN-ISSUES-kr.md)

적용 범위: 제품 런타임(`src/elite_access/`), Scaleform 및 네이티브 브리지(`native/`), 데스크톱 헬퍼(`runner/`), 포터블 패키징(`scripts/build_portable.ps1`), 오프라인 테스트 스위트(`tests/`, `native/test_*.py`). 실게임 자동 QA 하네스와 봇 실행 환경은 이 저장소 밖에 별도로 분리합니다.

---

## 1. 핵심 품질 계약

모든 변경은 아래 다섯 가지 계약을 반드시 유지해야 합니다.

1. **비시각 조작 가능성과 주체성:** NVDA 음성과 3D 공간 오디오만으로 현재 화면 포커스, 함선 상태, 경보를 파악하고 키보드 조작으로 직접 작업을 완수할 수 있어야 합니다.
2. **초저지연 응답:** 메뉴 이동, `Status.json` 이산 토글, `/` 대시보드 제어, 비행·전투 경고가 무음 지연·발화 유실·과도한 폴링 없이 즉각 반응해야 합니다.
3. **원본 UI 충실성:** 모든 안내는 공식 게임 파일이나 검증된 읽기 전용 프로세스 메모리에만 근거합니다. 누락 상태를 추정 생성하거나 OCR·시각 분류기를 도입하지 않으며 게임 원본 문구를 덮어쓰지 않습니다.
4. **순수 읽기 전용 프로세스 검사:** `native/collector.cpp`는 오직 `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE` 권한으로만 연결합니다. 인젝션·후킹·패치·메모리 쓰기를 절대 수행하지 않습니다.
5. **한/영 이중 언어 동등성:** 모드 자체 크롬, 코칭 문구, 모든 저장소 문서가 영어와 한국어 양쪽에서 동일하게 유지되어야 하며 미번역 모드 크롬 문자열이 새지 않아야 합니다.

---

## 2. 검증 계층 구분

아래 세 가지 검증 계층을 명확히 구분하며, 한 계층의 통과를 다른 계층의 대체로 보고하지 않습니다.

1. **오프라인 자동 검증 (CI 및 로컬):** `ELITE_ACCESS_LANG=ko`와 `en` 양쪽에서 `compileall`(`scripts` 포함), C++ 헬퍼 빌드(`./native/build.ps1 -Test`, `./runner/build.ps1`) 및 `native/test_collector_batch.py`, `tests/`, 활성 런타임 `native/test_*.py` 20종 통과.
2. **실게임 제품 모드 검증:** 수정 없는 제품 모드(`access.py` / `access-gui`)를 실행 중인 게임에 연결해 발화 로그, `Status.json`·Journal·Scaleform 텔레메트리, 지연 시간을 교차 확인.
3. **플레이어 직접 NVDA 수용:** 실제 플레이 환경에서 음성 명료도, 3D 오디오 감각, 키보드 조작성을 직접 확인.

---

## 3. PR 통과 게이트 및 재검증 기반 종료

1. `native`, `src`, `tests`, `scripts`, `access.py`, `access_gui.py` 전체 `compileall` 통과.
2. 로컬 및 `.github/workflows/offline-ci.yml`에서 `ELITE_ACCESS_LANG=ko`와 `en` 양쪽 오프라인 테스트(`tests/` 전체 및 활성 런타임 `native/test_*.py` 20종) 통과.
3. 모든 버그 수정에는 보고된 결함을 재현하는 오프라인 회귀 단위 테스트 포함.
4. PR 본문은 `.github/PULL_REQUEST_TEMPLATE.md`를 따르며 2단계 기준으로 이슈를 연결합니다.
   - **`Fixes #<이슈번호>`:** 1개 PR로 이슈 전체를 완결하며 오프라인 검증(문구·번역·원시 토큰·파서/정규식·검증된 덤프/플래그·빌드 테이블/설정) 또는 병합 전 실게임 검증이 완료된 경우 사용합니다.
   - **`Refs #<이슈번호>`:** 여러 PR로 나뉜 부분 해결, 병합 후 실게임 확인이 필요한 경우(타이밍·실시간 메모리·오디오 체감·미덤프 화면·타사 하드웨어 의존), 또는 `eda-qa-bot[bot]`이 관리하는 `qa-bug` 이슈에만 사용합니다.
5. C++ 헬퍼 빌드(`./native/build.ps1 -Test`, `./runner/build.ps1`)와 `native/test_collector_batch.py`가 모든 PR의 CI에서 통과해야 하며(C++ 소스 변경 시 로컬 재빌드 포함), 한/영 문서 쌍을 같은 PR에서 동시 갱신.
6. 자동 QA 봇(`eda-code-qa-bot[bot]`, `eda-qa-bot[bot]`)은 정적 리뷰와 실게임 재검증 추적을 보조하며, 최종 병합과 릴리스 결정은 언제나 메인테이너가 수행합니다.
