# EliteDangerousAccess

> **언어 / Language:** [English (README.md)](README.md) | 한국어 (README-kr.md)

**EliteDangerousAccess**는 Windows 환경에서 **NVDA**(음성·점자)와 **3D 공간 오디오**, 그리고 키보드만으로 **Elite Dangerous**(Live)를 직접 플레이할 수 있게 만들어 주는 접근성 모드입니다.

게임 옆에서 순수 읽기 전용으로만 동작해 메뉴, 함선 계기, 항법, 전투를 접근 가능하게 전달합니다. 함선은 언제나 플레이어가 직접 조종하며, 모드를 켜거나 닫아도 Elite Dangerous 게임 자체는 종료되지 않습니다.

---

## 지금 플레이할 수 있는 것들

현재 Live 함선 플레이(**Elite Dangerous: Horizons** 및 **Odyssey**의 함선 탑승 구간)에서 아래 활동을 직접 즐길 수 있습니다.

1. **전체 메뉴·조종석 패널·정거장 서비스:**
   - 메인 메뉴, 옵션(키 설정 포함), 새 사령관 생성, 조종석 4개 패널(외부·내부·통신·역할), 함선 파괴 후 보험·재배치 화면을 모두 읽고 조작할 수 있습니다.
   - 정거장 서비스인 **미션 보드(Mission Board)**, **상품 시장(Commodities Market)**, **장비 장착(Outfitting, 슬롯 호환성·가격·보관 모듈 포함)**, **조선소(Shipyard)**, **교신(Contacts)**, **외형(Livery)**, **코덱스(Codex)**를 이용할 수 있습니다.
   - **은하 지도**와 **성계 지도**에서 성계를 검색하고 항로를 설정하며, 지도 필터와 성계 정보 카드를 탐색할 수 있습니다.
2. **비행·성계 도약·슈퍼크루즈:**
   - 3D 방향 오디오 비콘과 시계 방향·각도 음성 안내로 목적지에 정확히 기수를 맞출 수 있습니다.
   - 슈퍼크루즈 감속 시점(7초 룰)과 `SAFE DISENGAGE READY` 알림, 항로·연료 점검, 성계 도약 직후 항성 안전 대처(도착 즉시 스로틀 0% 정지 후 3D 방향 비콘 자동 활성화) 안내를 받을 수 있습니다.
3. **무역·미션·탐사·화물 인양:**
   - 데이터 택배, 물품 조달·운송, 화물 인양 미션을 처음부터 완료까지 수행하고 크레딧을 벌어 새 함선을 구매·업그레이드할 수 있습니다.
   - 전체 스펙트럼 스캐너(FSS)에서 방향 음성, 비콘 틱 소리, 주파수 신호음으로 성계의 천체와 신호를 찾을 수 있습니다(게임 빌드 4.5.0.2).
   - 우주에 떠 있는 화물 캐니스터를 360° 3D 오디오 비콘과 거리 안내로 추적해 직접 화물 스쿠프로 회수할 수 있습니다.
4. **정거장 도킹 및 행성 지상 정착지 착륙:**
   - 정거장 7.5 km 도킹 요청 거리 안내와 **고급 도킹 컴퓨터**를 함께 쓰거나, 도킹 허가 후 정거장 내부·외부 패드(전초기지·지상 정착지 포함)에서 수동 착륙 패드 정렬 안내(`왼쪽 Alt + L`)를 들으며 착륙할 수 있습니다.
   - 행성 **궤도 크루즈(Orbital Cruise)**와 **글라이드(Glide)** 구간에서 고도, 중력, 기수 기울기, 수평 유도음을 들으며 행성 지상 정착지에 착륙할 수 있습니다.
5. **수동 우주 전투 및 비상 대응:**
   - 스테레오 오디오 조준선, 사격 범위 연속 락온 톤, 주변 함선과 장애물의 3D 위치 소리를 들으며 수동으로 조준하고 교전할 수 있습니다.
   - 보호막·선체·열·모듈 손상·인터딕션 경고를 현재 설정된 방어 단축키와 함께 안내받고, 정거장·장애물 근처에서의 실수 `Tab` 부스트를 방지할 수 있습니다.
6. **빠른 함선 대시보드·통합 엘리트 런처·한/영 자동 지원:**
   - 언제든 `/` 키로 함선 상태를 훑어보거나 23개 함선 장치를 조작할 수 있으며, 비행 중에는 `왼쪽 Alt` 단축키로 핵심 정보만 바로 들을 수 있습니다.
   - 접근성 실행기 안의 **엘리트 런처** 탭에서 Steam으로 Frontier 런처를 열고, 원하는 게임 버전을 직접 선택한 뒤 실행·업데이트 확인·파일 검사·런처 설정·런처 뉴스 읽기까지 NVDA로 바로 조작할 수 있습니다.
   - NVDA 키 충돌과 화물 실수 투하를 막아 주는 키보드 전용 프리셋(`EliteAccessKeyboard` v2)이 포함되어 있습니다.
   - Windows 언어에 맞춰 **한국어**와 **영어**를 자동으로 적용하며, 실행기 창에서 언제든 전환할 수 있습니다.
   - 실행기 접근성 설정의 **오디오 비콘 음량**(`Alt+B`, `5%`~`100%`, 기본값 `100%`)으로 모든 3D 비콘과 모드 오디오 신호 음량을 실시간으로 조절할 수 있습니다.

---

## 아직 지원하지 않는 것들

아래 기능은 현재 개발 중이거나 향후 업데이트 예정입니다(자세한 내용과 우회 방법은 [알려진 이슈](docs/KNOWN-ISSUES-kr.md)와 [로드맵](docs/ROADMAP-kr.md)을 참고하세요).

1. **Odyssey 도보(On-Foot) 플레이:** 별도로 개발 중이며 이번 버전에는 아직 포함되어 있지 않습니다. 계정에 Odyssey가 있다면 접근성 실행기의 **엘리트 런처** 탭에서 **Elite Dangerous: Horizons**(Live) 버전을 직접 선택해 실행해 주세요.
2. **게임 내 트레이닝 / 파일럿 평가:** 게임 내 기본 튜토리얼에서는 정상적인 비행·미션 이벤트가 전달되지 않습니다. [플레이어 튜토리얼](tutorial-kr.md)을 따라 **솔로 플레이(Solo Play)** 초보자 성계(`Matet`, `Sharur`, `Dromi`)에서 바로 시작하는 것을 권장합니다.
3. **행성 표면 매핑(DSS), SRV 지상 주행, 소행성 채굴:** 로드맵 예정 항목이며 아직 지원하지 않습니다.
4. **정거장 바깥쪽 메일슬롯 수동 진입 및 행성 자연 지형(맨땅) 착륙:** 현재 수동 도킹 안내(`왼쪽 Alt + L`)는 도킹 허가 후 정거장 내부·외부 착륙 패드 정렬을 지원하며 정거장 바깥쪽 메일슬롯 수동 통과는 미구현이므로 밀폐 정거장 진입 시 도킹 컴퓨터 사용을 권장합니다. 행성 착륙은 지상 정착지 중심으로 조정되어 있습니다.
5. **게임 내 GalNet 뉴스 및 Powerplay 2.0 화면:** 향후 업데이트 예정입니다(런처 GalNet 뉴스 기사는 실행기의 **GalNet / 뉴스** 탭에서 이미 읽을 수 있습니다).
6. **지원 환경:** 현재 **Windows 10/11(64비트)**, **NVDA**, **Elite Dangerous Live** 환경 기준으로 지원합니다. Legacy 3.8, Linux/Proton, 기타 스크린 리더는 아직 공식 지원하지 않습니다.

---

## 빠른 시작

Python이나 개발 도구를 따로 설치할 필요가 없습니다.

1. [GitHub Releases](https://github.com/sheldon-im/elite-dangerous-access/releases)에서 최신 `EliteDangerousAccess-v<버전>-win64-portable.zip`을 내려받습니다.
2. Windows 10/11(64비트)의 원하는 폴더에 압축을 풉니다.
3. **NVDA**를 켠 상태에서 폴더 안의 `EliteDangerousAccess.bat`를 실행합니다. **엘리트 런처** 탭에서 Steam으로 Frontier 런처를 열어 원하는 게임 버전(Odyssey 보유 시 **Elite Dangerous: Horizons** 권장)을 선택한 뒤 실행하거나, 이미 실행 중인 게임에 바로 연결할 수 있습니다. Steam 사용자는 `Shift+Tab`으로 키보드 포커스가 잠기지 않도록 Steam 게임 속성에서 **Steam 오버레이**를 먼저 꺼 주세요.

플레이를 마친 뒤 `Ctrl + Alt + F12`를 누르거나 실행기 창을 닫으면(`Alt + F4`) 접근성 모드만 안전하게 종료되며 게임은 그대로 유지됩니다.

### 업데이트

포터블 빌드는 [GitHub Releases](https://github.com/sheldon-im/elite-dangerous-access/releases)의 `Latest` 릴리스에서 업데이트를 직접 확인하고 설치할 수 있습니다.

1. **자동 및 수동 확인:** 실행기를 시작할 때 업데이트를 자동으로 확인합니다(설정에서 **시작 시 업데이트 자동 확인**으로 켜고 끌 수 있으며 기본값은 켜짐입니다). **모드** 탭의 **업데이트 확인** 버튼으로 언제든 수동 확인할 수도 있습니다.
2. **새 버전 및 동일 태그 핫픽스:** 콘텐츠·ZIP SHA-256 해시와 빌드 시각을 비교해 새 버전과 같은 태그의 최신 핫픽스를 모두 감지하며, 다운그레이드하지는 않습니다.
3. **검증된 제자리 교체:** 파일을 제자리에서 교체하기 전에 Windows TLS(OS 루트 CA, OCSP/CRL 해지 확인, 엄격한 GitHub 호스트 허용 목록)와 SHA-256으로 다운로드를 검증합니다. 설정과 로그가 저장된 `runtime/` 폴더는 보존되며, 교체에 실패하면 자동으로 롤백됩니다.
4. **확인 요청 및 게임 무중단:** 설치 전에는 먼저 확인을 요청하며, 플레이 중이거나 실행기가 백그라운드에 있을 때 포커스를 빼앗지 않습니다. 업데이트 후에는 실행기만 다시 시작되고 Elite Dangerous는 계속 실행됩니다.
5. **읽기 전용 폴더:** `Program Files` 같은 읽기 전용 폴더에 설치된 경우 파일을 교체할 때 Windows 관리자 권한(UAC) 승인을 요청하고, 완료 후에는 일반 사용자 권한으로 실행기를 다시 엽니다.
6. **소스 체크아웃 및 CLI 확인:** 소스/Git 체크아웃은 확인 전용이므로 `git pull`로 업데이트하세요. 읽기 전용 CLI 확인은 `python access.py --check-update`로 실행합니다(종료 코드: `0` 최신 상태, `10` 업데이트 있음, `1` 오류).

---

## 핵심 단축키 한눈에 보기

- **`/`:** 함선 대시보드 열기/닫기 (`F` 연료, `S` 보호막, `H` 선체·열, `P` 전력 배분, `G` 함선 시스템, `T` 표적, `N` 항법·FSD, `L` 위치·도킹, `C` 화물, `M` 미션, `W` 경고, `R` 통신, `A` 좌표, `I`/`K` 도움말).
- **`왼쪽 Alt` 비행 즉시 읽기:** `S` 속도·근접 경고, `D` 목적지 거리·슈퍼크루즈 도달 시간 또는 다음 도약, `H` 보호막·선체·열, `V` 한 줄 요약, `C` 3D 나침반·스쿠프 비콘, `G` 목적지 방향·각도, `R` 항로 다음 성계·연료·FSD 준비, `M` 함선 메시지·손상 모듈, `O` 목표, `P` 행성 자세·고도, `A` 수평 유도음, `L` 도킹 패드 정렬, `T` 표적·무기·하드포인트 상태, `B` 주변 항성·천체 및 3D 레이더 접촉, `F` 가까운 항성 방향·연료 보충 상태, `E` 적대 표적 방향·거리.
- **전역 제어:** `Ctrl + Alt + F9` 도움말, `Ctrl + Alt + F10` 마지막 안내 다시 듣기, `Ctrl + Alt + F11` 안내량 전환, `Ctrl + Alt + F12` 모드 중지(게임 유지).

전체 키 배치, 초보자 성계 첫 비행, 단계별 미션 진행법은 [플레이어 튜토리얼](tutorial-kr.md)에서 확인할 수 있습니다.

---

## Elite Dangerous 커뮤니티 기여 (자율 참여 EDDN)

실행기 창에 **자율 참여(Opt-in)** 방식의 **EDDN(Elite Dangerous Data Network)** 체크박스(`익명 시장·성계 데이터를 EDDN에 기여`, 단축키 `Alt + E`)가 포함되어 있습니다. **기본값은 꺼짐**이므로 직접 켜지 않는 한 어떤 데이터도 전송되지 않습니다.

Live 플레이 중 이 옵션을 켜 두시면 별도 업로더 프로그램을 설치하지 않아도 평소처럼 비행하고 스캔하고 도킹하는 것만으로 사령관 이름이나 개인 기록을 제외한 익명 성계·정거장·상품 시장·장비 장착·조선소 정보를 공유해 **Inara**, **Spansh**, **EDSM** 같은 커뮤니티 공용 사이트를 최신 상태로 유지하는 데 함께 보탬이 될 수 있습니다.

---

## 문서 안내

### 플레이어용 문서
1. **플레이어 튜토리얼:** [tutorial-kr.md (KR)](tutorial-kr.md) | [tutorial.md (EN)](tutorial.md) — 솔로 플레이 입문, 전체 키 배치, 첫 비행·미션 진행, 비상 대처법.
2. **로드맵 및 예정 기능:** [docs/ROADMAP-kr.md (KR)](docs/ROADMAP-kr.md) | [docs/ROADMAP.md (EN)](docs/ROADMAP.md) — 현재 플레이 가능한 범위, 개발 중인 기능, 향후 추가될 활동.
3. **알려진 이슈 및 제한 사항:** [docs/KNOWN-ISSUES-kr.md (KR)](docs/KNOWN-ISSUES-kr.md) | [docs/KNOWN-ISSUES.md (EN)](docs/KNOWN-ISSUES.md) — 현재 한계, 게임 업데이트 직후 동작, 실사용 팁.
4. **변경 이력:** [CHANGELOG-kr.md (KR)](CHANGELOG-kr.md) | [CHANGELOG.md (EN)](CHANGELOG.md) — 버전별 주요 변경 사항.

### 개발자 및 기여자용 문서
소스에서 직접 빌드하거나 내부 구조, 오프라인 테스트, PR 기여 규칙을 확인하려면 아래 개발 문서를 참고하세요.

1. **개발자 가이드:** [developer-guide-kr.md (KR)](developer-guide-kr.md) | [developer-guide.md (EN)](developer-guide.md)
2. **기여 및 에이전트 지침:** [AGENTS-kr.md (KR)](AGENTS-kr.md) | [AGENTS.md (EN)](AGENTS.md)
3. **코드 품질 기준:** [CODE-QA-kr.md (KR)](CODE-QA-kr.md) | [CODE-QA.md (EN)](CODE-QA.md)

---

## 라이선스

- **소스 코드 및 네이티브 도우미:** **GNU GPL v3.0 이상 (`GPL-3.0-or-later`)**이 적용됩니다([LICENSE](LICENSE) 참고). 컴파일된 C++ 도우미(`elite-native-collector.exe`, `desktop-helper.exe`)의 완전한 대응 소스 코드는 https://github.com/sheldon-im/elite-dangerous-access 에 공개되어 있습니다(GPLv3 §6(d)). 별도 CLA 없이 외부 기여를 환영합니다.
- **제3자 구성 요소 및 포터블 런타임:** 동봉된 Python 패키지(`prismatoid` MPL-2.0, `wxPython` LGPL-2.0-or-later with WxWindows-exception-3.1 및 `libcairo`/`WebView2Loader`, `synthizer` Unlicense, `numpy`/`OpenBLAS`/`LAPACK`, `cffi`, `pycparser`)와 독립형 CPython 3.11 런타임(`PSF-2.0`, OpenSSL, libffi, SQLite)의 상세 고지 사항은 [THIRD-PARTY-NOTICES-kr.md](THIRD-PARTY-NOTICES-kr.md) ([English](THIRD-PARTY-NOTICES.md))에서 확인할 수 있습니다.
- **동봉 사운드스케이프 오디오:** `src/elite_access/assets/soundscape/`의 `.wav` 파일은 별도의 비상업적 출처 표기 조건이 적용됩니다([ATTRIBUTION.md](src/elite_access/assets/soundscape/ATTRIBUTION.md) 참고). 원하시는 `.wav` 파일로 자유롭게 교체할 수 있습니다.
- **선택적 레거시 NVDA Controller Client:** `vendor/nvda-controller`(**LGPL 2.1**)는 선택적 레거시 폴백 경로입니다. 기본 음성 출력 백엔드는 Prism(`prismatoid`)이므로 NVDA DLL 및 소스 아카이브는 기본으로 동봉되지 않습니다([NOTICE.md](vendor/nvda-controller/NOTICE.md) 참고).

---

이 프로젝트는 Google Gemini 모델의 보조를 받아 개발되었습니다.
