"""Localized help text for the '/' modal dashboard."""
from __future__ import annotations

from .i18n import pick


def dashboard_help_text() -> str:
    """Return bilingual (KO/EN) help text summarizing dashboard and hotkey controls."""
    return pick(
        '대시보드 도움말. 좌우 화살표, 범주 이동. 위아래 화살표, 항목 이동. '
        '엔터 또는 스페이스, 상세 읽기 또는 함선 제어 항목 전환 실행. '
        '대시보드 밖 비행 중 즉시 읽기: 왼쪽 Alt+S 속도, 왼쪽 Alt+D 목적지 거리와 도달 시간 또는 다음 도약, '
        '왼쪽 Alt+H 보호막·선체·열, 왼쪽 Alt+V 한 줄 요약, 왼쪽 Alt+C 3D 나침반 비콘, '
        '왼쪽 Alt+G 목적지 각도, 왼쪽 Alt+R 다음 성계 도약 준비, 왼쪽 Alt+M 함선 컴퓨터 메시지, '
        '왼쪽 Alt+O 목표·튜토리얼 안내, 왼쪽 Alt+P 행성 자세·고도, 왼쪽 Alt+A 수평 유도음, '
        '왼쪽 Alt+L 수동 도킹 패드 정렬, 왼쪽 Alt+T 표적·무기 상태, 왼쪽 Alt+B 3D 레이더 주변 현황, '
        '왼쪽 Alt+F 가까운 항성·연료 보충 상태, 왼쪽 Alt+X 현재 천체·표적 1회성 안전 우회, 왼쪽 Alt+E 적대 표적 방향·거리, '
        '왼쪽 Alt+U 주변 우주·채굴 현황, 왼쪽 Alt+N 채굴 소행성 소나, 왼쪽 Alt+K 채굴·정제기·림펫 상태. '
        '내비게이션 상세 정보 창, 발사 그룹 요약, 임무 브리핑, 시장 상세 및 다른 게임 내 메뉴의 설명·여러 줄 정보에서는 왼쪽 Alt+아래/위 화살표로 다음/이전 줄을 읽습니다. '
        '은하 지도(검색창 외): J/K 이전·다음 성계, Space(지도 위) 성계 선택·열기, 왼쪽 Alt+I 상세, C 성계명 복사, F 필터, S 정렬, D 방향 기준, R 새로고침. '
        '바로 읽기: F 연료, S 보호막, H 선체와 열, P 전력 배분, G 함선 시스템 상태, '
        'T 표적, N 항법과 FSD, L 위치와 도킹, C 화물, M 임무, W 경고, R 최근 통신, A 좌표, U 우주와 채굴. '
        'ESC 또는 슬래시로 닫습니다.',
        'Dashboard help. Left and Right arrows switch categories. Up and Down arrows move between items. '
        'Enter or Space reads details or triggers a ship control item. '
        'In-flight quick-reads outside the dashboard: Left Alt+S speed, Left Alt+D destination distance and ETA or next jump, '
        'Left Alt+H shields, hull, and heat, Left Alt+V one-line summary, Left Alt+C 3D compass beacon, '
        'Left Alt+G destination angle, Left Alt+R next star system jump readiness, Left Alt+M ship computer messages, '
        'Left Alt+O objectives and tutorial prompts, Left Alt+P planetary attitude and altitude, Left Alt+A horizon audio beacon, '
        'Left Alt+L manual docking alignment, Left Alt+T target and weapons, Left Alt+B 3D radar summary, '
        'Left Alt+F nearest star and fuel-scoop status, Left Alt+X toggle 1-shot celestial safety bypass, Left Alt+E hostile contact bearing and distance, '
        'Left Alt+U surrounding universe and mining, Left Alt+N mining asteroid sonar, Left Alt+K mining, refinery, and limpet status. '
        'In the Navigation list Details pop-up, Fire Groups tab, mission briefings, market details, and other in-game menu descriptions or multi-line details, Left Alt+Down and Left Alt+Up read the next and previous line. '
        'Galaxy Map (outside search input): J/K prev/next star, Space (on map) select/open star, Left Alt+I details, C copy name, F filter, S sort, D direction, R refresh. '
        'Dashboard quick-read keys: F fuel, S shields, H hull and heat, P power distribution, G ship systems, '
        'T target, N navigation and FSD, L location and docking, C cargo, M missions, W warnings, '
        'R recent comms, A coordinates, U universe and mining. Press Escape or slash to close.',
    )
