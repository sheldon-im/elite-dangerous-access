"""Bilingual KO/EN catch-all formatter for unowned ship/vehicle Journal events.

Preserves authentic ``*_Localised`` and verified named fields, strips/rejects any
unresolved ``$...;`` Frontier tokens without guessing ``unknown``, suppresses
bulk/ambient noise events, and never duplicates events owned downstream by
``AccessibilityEngine``, ``ShipOperationFeedback``, ``ExplorationSpeech``, or
``MiningMonitor``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import math
import re
from typing import Any

from .i18n import format_credits, format_tons, pick, plural_en, t

INFO_PRIORITY = 10  # Keep fallback cues below FOCUS (50) so quiet mode filters them out.
TOKEN_RE = re.compile(r'\$+[_A-Za-z#$][^;\r\n]*;?')
_ORPHAN_COMMA_RE = re.compile(r'\s*,\s*(?:,\s*)+')
_EMPTY_PARENS_RE = re.compile(r'\(\s*\)')

# Every event already owned by AccessibilityEngine, ShipOperationFeedback,
# ExplorationSpeech, or MiningMonitor, plus intentional bulk/ambient dumps.
OWNED_OR_SUPPRESSED_JOURNAL_EVENTS: frozenset[str] = frozenset({
    # AccessibilityEngine._consume_journal
    'Docked',
    'Undocked',
    'DockingGranted',
    'DockingDenied',
    'FSDJump',
    'SupercruiseEntry',
    'SupercruiseExit',
    'MissionCompleted',
    'MissionFailed',
    'Died',
    'Shutdown',
    # ShipOperationFeedback._on_journal
    'LoadGame',
    'Resurrect',
    'Loadout',
    'Location',
    'DockingRequested',
    'DockingCancelled',
    'DockingTimeout',
    'Music',
    'RefuelAll',
    'RefuelPartial',
    'RepairAll',
    'Repair',
    'RebootRepair',
    'AfmuRepairs',
    'RepairDrone',
    'BuyAmmo',
    'FSDTarget',
    'ShipTargeted',
    'HullDamage',
    'HeatWarning',
    'HeatDamage',
    'CockpitBreached',
    'UnderAttack',
    'Scanned',
    'EscapeInterdiction',
    'Interdicted',
    'MissionRedirected',
    'StartJump',
    'USSDrop',
    'SupercruiseDestinationDrop',
    'NavRoute',
    'NavRouteClear',
    'ApproachBody',
    'LeaveBody',
    'ApproachSettlement',
    'Touchdown',
    'Liftoff',
    'MissionAccepted',
    'MissionAbandoned',
    'MarketBuy',
    'MarketSell',
    'CollectCargo',
    'MaterialCollected',
    'FuelScoop',
    'CommitCrime',
    'PayFines',
    'PayBounties',
    'RedeemVoucher',
    'Synthesis',
    'SellExplorationData',
    'MultiSellExplorationData',
    'BuyDrones',
    'SellDrones',
    'ModuleBuy',
    'ModuleSell',
    'ModuleStore',
    'ModuleRetrieve',
    'ModuleSwap',
    'ShipyardBuy',
    'ShipyardSwap',
    'ShipyardTransfer',
    'CargoDepot',
    'ReceiveText',
    'PowerplayJoin',
    'PowerplayLeave',
    'PowerplayDefect',
    'PowerplayVote',
    'PowerplayMerits',
    'PowerplayRank',
    'PowerplaySalary',
    'PowerplayVoucher',
    'PowerplayFastTrack',
    # ExplorationSpeech.on_journal
    'FSSDiscoveryScan',
    'FSSAllBodiesFound',
    'FSSBodySignals',
    'FSSSignalDiscovered',
    'SAAScanComplete',
    'SAASignalsFound',
    'Scan',
    'CarrierJump',
    # MiningMonitor / poll_loop
    'ProspectedAsteroid',
    # Bulk / ambient / companion / internal noise
    'Fileheader',
    'Materials',
    'Missions',
    'StoredShips',
    'StoredModules',
    'Statistics',
    'Commander',
    'Rank',
    'Progress',
    'Reputation',
    'SquadronStartup',
    'Powerplay',
    'Status',
    'Cargo',
    'ModuleInfo',
    'Market',
    'Outfitting',
    'Shipyard',
    'Backpack',
    'ShipLocker',
    'ReservoirReplenished',
    'Friends',
    'Continued',
})


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = ''.join(ch for ch in value if ord(ch) >= 32 or ch == ' ')
    cleaned = TOKEN_RE.sub('', cleaned)
    cleaned = _EMPTY_PARENS_RE.sub('', cleaned)
    cleaned = _ORPHAN_COMMA_RE.sub(', ', cleaned)
    cleaned = ' '.join(cleaned.split()).strip(' ,;:/')
    if not cleaned or len(cleaned) > 256:
        return None
    if '$' in cleaned and TOKEN_RE.search(cleaned):
        return None
    return cleaned


def _pick_str(payload: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        cleaned = _clean_str(payload.get(key))
        if cleaned is not None:
            return cleaned
    return None


def _pos_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and math.isfinite(value):
        rounded = int(round(value))
        return rounded if rounded > 0 else None
    return None


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value):
        rounded = int(round(value))
        return rounded if rounded >= 0 else None
    return None


def _pos_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) and val > 0.0 else None


def _fmt_item_count(name: str | None, count: int | None) -> str | None:
    if name and count is not None:
        return t('{name} {n}개', '{n} {name}', name=name, n=count)
    if name:
        return name
    if count is not None:
        return t('{n}개', '{n}', n=count)
    return None


def _join_details(base: str, *extras: str | None) -> str:
    parts = [base]
    for extra in extras:
        if extra:
            parts.append(extra)
    return ', '.join(parts)


def _fmt_codex_entry(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name_Localised', 'Name', 'SubCategory_Localised', 'Category_Localised')
    voucher = _pos_int(p.get('VoucherAmount'))
    is_new = p.get('IsNewEntry') is True
    base = pick('신규 코덱스 발견', 'New Codex entry') if is_new else pick('코덱스 기록', 'Codex entry')
    return _join_details(base, name, format_credits(voucher) if voucher else None)


def _fmt_colonisation_claim(p: Mapping[str, Any]) -> str:
    sys_name = _pick_str(p, 'StarSystem', 'System')
    if sys_name:
        return t('성계 식민지화 소유권 주장, {sys}', 'Colonisation claim registered, {sys}', sys=sys_name)
    return pick('성계 식민지화 소유권 주장', 'Colonisation claim registered')


def _fmt_colonisation_release(p: Mapping[str, Any]) -> str:
    sys_name = _pick_str(p, 'StarSystem', 'System')
    if sys_name:
        return t('성계 식민지화 소유권 해제, {sys}', 'Colonisation claim released, {sys}', sys=sys_name)
    return pick('성계 식민지화 소유권 해제', 'Colonisation claim released')


def _fmt_colonisation_contribution(p: Mapping[str, Any]) -> str:
    contribs = p.get('Contributions')
    first_item: str | None = None
    if isinstance(contribs, list) and contribs and isinstance(contribs[0], Mapping):
        first_item = _fmt_item_count(
            _pick_str(contribs[0], 'Name_Localised', 'Name'),
            _pos_int(contribs[0].get('Amount')),
        )
    return _join_details(
        pick('식민지화 물자 기여 완료', 'Colonisation contribution delivered'),
        first_item,
    )


def _fmt_colonisation_depot(p: Mapping[str, Any]) -> str:
    if p.get('ConstructionComplete') is True:
        return pick('식민지 건설 완료', 'Colonisation construction complete')
    if p.get('ConstructionFailed') is True:
        return pick('식민지 건설 실패', 'Colonisation construction failed')
    prog = _pos_float(p.get('ConstructionProgress'))
    if prog is not None and prog <= 1.0:
        return t('식민지 건설 진행률 {pct}%', 'Colonisation construction {pct}% complete', pct=round(prog * 100))
    return pick('식민지 건설 기지 갱신', 'Colonisation construction depot updated')


def _fmt_engineer_craft(p: Mapping[str, Any]) -> str:
    blueprint = _pick_str(p, 'BlueprintName_Localised', 'BlueprintName', 'Blueprint')
    engineer = _pick_str(p, 'Engineer')
    level = _pos_int(p.get('Level'))
    lvl_s = t('{n}등급', 'grade {n}', n=level) if level is not None else None
    return _join_details(
        pick('엔지니어 개조 완료', 'Engineer modification complete'),
        blueprint,
        lvl_s,
        engineer,
    )


def _fmt_engineer_contribution(p: Mapping[str, Any]) -> str:
    engineer = _pick_str(p, 'Engineer')
    item = _pick_str(p, 'Commodity_Localised', 'Material_Localised', 'Commodity', 'Material')
    qty = _pos_int(p.get('Quantity'))
    return _join_details(
        pick('엔지니어 기여 완료', 'Engineer contribution delivered'),
        engineer,
        _fmt_item_count(item, qty),
    )


def _fmt_discovery_scan(p: Mapping[str, Any]) -> str:
    bodies = _nonneg_int(p.get('Bodies'))
    if bodies is not None:
        return t(
            '탐사 스캔, 천체 {n}개 감지',
            'Discovery scan, {bodies} detected',
            n=bodies,
            bodies=plural_en(bodies, 'body', 'bodies'),
        )
    return pick('탐사 스캔 완료', 'Discovery scan complete')


def _fmt_buy_exploration_data(p: Mapping[str, Any]) -> str:
    sys_name = _pick_str(p, 'System', 'StarSystem')
    cost = _pos_int(p.get('Cost'))
    return _join_details(
        pick('탐사 데이터 구매 완료', 'Bought exploration data'),
        sys_name,
        format_credits(cost) if cost else None,
    )


def _fmt_datalink_voucher(p: Mapping[str, Any]) -> str:
    reward = _pos_int(p.get('Reward'))
    payee = _pick_str(p, 'PayeeFaction')
    return _join_details(
        pick('데이터 링크 바우처 수령', 'Data link voucher received'),
        payee,
        format_credits(reward) if reward else None,
    )


def _fmt_search_and_rescue(p: Mapping[str, Any]) -> str:
    item = _pick_str(p, 'Name_Localised', 'Name')
    cnt = _pos_int(p.get('Count'))
    reward = _pos_int(p.get('Reward'))
    return _join_details(
        pick('수색 구조 인도 완료', 'Search and rescue delivered'),
        _fmt_item_count(item, cnt),
        format_credits(reward) if reward else None,
    )


def _fmt_fc_materials(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'CarrierName', 'Callsign')
    return _join_details(
        pick('캐리어 소재 목록 갱신', 'Fleet Carrier materials updated'),
        name,
    )


def _fmt_powerplay_item(base_ko: str, base_en: str, p: Mapping[str, Any]) -> str:
    power = _pick_str(p, 'Power')
    item = _pick_str(p, 'Type_Localised', 'Type')
    cnt = _pos_int(p.get('Count'))
    base = pick(base_ko, base_en)
    return _join_details(base, power, _fmt_item_count(item, cnt))


def _fmt_scientific_research(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name_Localised', 'Name', 'Category')
    cnt = _pos_int(p.get('Count'))
    return _join_details(
        pick('과학 연구 데이터 제출', 'Scientific research contributed'),
        _fmt_item_count(name, cnt),
    )


def _fmt_technology_broker(p: Mapping[str, Any]) -> str:
    broker = _pick_str(p, 'BrokerType')
    unlocked = p.get('ItemsUnlocked')
    items: list[str] = []
    if isinstance(unlocked, list):
        for row in unlocked[:3]:
            if isinstance(row, Mapping):
                nm = _pick_str(row, 'Name_Localised', 'Name')
                if nm:
                    items.append(nm)
    return _join_details(
        pick('기술 중개인 해금 완료', 'Technology broker unlock complete'),
        broker,
        ', '.join(items) if items else None,
    )


def _fmt_carrier_deposit_fuel(p: Mapping[str, Any]) -> str:
    amt = _pos_int(p.get('Amount'))
    total = _nonneg_int(p.get('Total'))
    amt_s = format_tons(amt) if amt is not None else None
    tot_s = t('총 {tons}', 'total {tons}', tons=format_tons(total)) if total is not None else None
    return _join_details(
        pick('캐리어 연료 보충 완료', 'Carrier fuel deposited'),
        amt_s,
        tot_s,
    )


def _fmt_carrier_buy(p: Mapping[str, Any]) -> str:
    callsign = _pick_str(p, 'Callsign')
    loc = _pick_str(p, 'Location')
    price = _pos_int(p.get('Price'))
    return _join_details(
        pick('플릿 캐리어 구매 완료', 'Fleet Carrier purchased'),
        callsign,
        loc,
        format_credits(price) if price else None,
    )


def _fmt_carrier_jump_request(p: Mapping[str, Any]) -> str:
    sys_name = _pick_str(p, 'SystemName', 'StarSystem')
    body = _pick_str(p, 'Body')
    return _join_details(
        pick('캐리어 도약 예약 완료', 'Carrier jump scheduled'),
        sys_name,
        body if body != sys_name else None,
    )


def _fmt_carrier_name_change(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name', 'Callsign')
    return _join_details(pick('캐리어 이름 변경', 'Carrier renamed'), name)


def _fmt_carrier_stats(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name', 'CarrierName', 'Callsign')
    return _join_details(pick('캐리어 상태 갱신', 'Carrier status updated'), name)


def _fmt_carrier_trade_order(p: Mapping[str, Any]) -> str:
    item = _pick_str(p, 'Commodity_Localised', 'Commodity')
    price = _pos_int(p.get('Price'))
    if p.get('CancelTrade') is True:
        base = pick('캐리어 거래 주문 취소', 'Carrier trade order cancelled')
    elif _pos_int(p.get('PurchaseOrder')) is not None:
        base = pick('캐리어 매입 주문 설정', 'Carrier buy order set')
    elif _pos_int(p.get('SaleOrder')) is not None:
        base = pick('캐리어 판매 주문 설정', 'Carrier sell order set')
    else:
        base = pick('캐리어 거래 주문 갱신', 'Carrier trade order updated')
    return _join_details(base, item, format_credits(price) if price else None)


def _fmt_material_trade(p: Mapping[str, Any]) -> str:
    paid = p.get('Paid') if isinstance(p.get('Paid'), Mapping) else {}
    rec = p.get('Received') if isinstance(p.get('Received'), Mapping) else {}
    paid_s = _fmt_item_count(_pick_str(paid, 'Material_Localised', 'Material'), _pos_int(paid.get('Quantity')))
    rec_s = _fmt_item_count(_pick_str(rec, 'Material_Localised', 'Material'), _pos_int(rec.get('Quantity')))
    if paid_s and rec_s:
        return t('소재 교환 완료, {paid}에서 {rec}', 'Material trade complete, {paid} for {rec}', paid=paid_s, rec=rec_s)
    return _join_details(pick('소재 교환 완료', 'Material trade complete'), rec_s or paid_s)


def _fmt_collect_items(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name_Localised', 'Name')
    cnt = _pos_int(p.get('Count'))
    stolen = pick('불법 물품', 'stolen') if p.get('Stolen') is True else None
    return _join_details(pick('아이템 수거 완료', 'Item collected'), _fmt_item_count(name, cnt), stolen)


def _fmt_join_crew(p: Mapping[str, Any]) -> str:
    captain = _pick_str(p, 'Captain')
    return _join_details(pick('멀티크루 합류', 'Joined crew'), captain)


def _fmt_crew_member(base_ko: str, base_en: str, p: Mapping[str, Any]) -> str:
    crew = _pick_str(p, 'Crew')
    role = _pick_str(p, 'Role')
    return _join_details(pick(base_ko, base_en), crew, role)


def _fmt_npc_crew_wage(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'NpcCrewName')
    amt = _pos_int(p.get('Amount'))
    return _join_details(
        pick('NPC 승무원 급여 지급', 'NPC crew wage paid'),
        name,
        format_credits(amt) if amt else None,
    )


def _fmt_npc_crew_rank(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'NpcCrewName')
    rank = _nonneg_int(p.get('RankCombat'))
    rank_s = t('전투 등급 {n}', 'combat rank {n}', n=rank) if rank is not None else None
    return _join_details(pick('NPC 승무원 등급 상승', 'NPC crew rank increased'), name, rank_s)


def _fmt_crew_hire(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name')
    cost = _pos_int(p.get('Cost'))
    return _join_details(
        pick('NPC 승무원 고용', 'Hired NPC crew'),
        name,
        format_credits(cost) if cost else None,
    )


def _fmt_combat_award(base_ko: str, base_en: str, p: Mapping[str, Any]) -> str:
    reward = _pos_int(p.get('TotalReward')) or _pos_int(p.get('Reward'))
    target = _pick_str(p, 'Target_Localised', 'Target', 'VictimFaction')
    faction = _pick_str(p, 'AwardingFaction', 'Faction')
    return _join_details(
        pick(base_ko, base_en),
        target or faction,
        format_credits(reward) if reward else None,
    )


def _fmt_community_goal(p: Mapping[str, Any]) -> str:
    goals = p.get('CurrentGoals')
    title: str | None = None
    if isinstance(goals, list) and goals and isinstance(goals[0], Mapping):
        title = _pick_str(goals[0], 'Title')
    cnt_s = t('{n}건', '{n} active', n=len(goals)) if isinstance(goals, list) and goals else None
    return _join_details(pick('커뮤니티 목표 갱신', 'Community goals updated'), title or cnt_s)


def _fmt_community_goal_action(base_ko: str, base_en: str, p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name', 'Title')
    sys_name = _pick_str(p, 'System', 'SystemName')
    reward = _pos_int(p.get('Reward'))
    return _join_details(
        pick(base_ko, base_en),
        name,
        sys_name,
        format_credits(reward) if reward else None,
    )


def _fmt_wing(base_ko: str, base_en: str, p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name')
    return _join_details(pick(base_ko, base_en), name)


def _fmt_launch_fighter(p: Mapping[str, Any]) -> str:
    loadout = _pick_str(p, 'Loadout')
    return _join_details(pick('함재기 발진', 'Fighter launched'), loadout)


def _fmt_cargo_transfer(p: Mapping[str, Any]) -> str:
    transfers = p.get('Transfers')
    summary: str | None = None
    if isinstance(transfers, list) and transfers and isinstance(transfers[0], Mapping):
        first = transfers[0]
        item = _pick_str(first, 'Type_Localised', 'Type')
        cnt = _pos_int(first.get('Count'))
        if item and cnt is not None:
            summary = t('{item} {tons}', '{tons} of {item}', item=item, tons=format_tons(cnt))
        else:
            summary = item
    return _join_details(pick('화물 이동 완료', 'Cargo transfer complete'), summary)


def _fmt_jet_cone_damage(p: Mapping[str, Any]) -> str:
    mod = _pick_str(p, 'Module_Localised', 'Module')
    return _join_details(pick('제트 콘 모듈 손상', 'Jet cone module damage'), mod)


def _fmt_jet_cone_boost(p: Mapping[str, Any]) -> str:
    boost = _pos_float(p.get('BoostValue'))
    if boost is not None:
        return t('제트 콘 FSD 과충전 {val:.2g}배', 'FSD supercharged {val:.2g}x', val=boost)
    return pick('제트 콘 FSD 과충전', 'FSD supercharged')


def _fmt_trader_sell(p: Mapping[str, Any]) -> str:
    item = _pick_str(p, 'Type_Localised', 'Type')
    cnt = _pos_int(p.get('Count'))
    sale = _pos_int(p.get('TotalSale'))
    qty_s = t('{item} {tons}', '{tons} of {item}', item=item, tons=format_tons(cnt)) if item and cnt else item
    return _join_details(
        pick('화물 판매 완료', 'Cargo sold'),
        qty_s,
        format_credits(sale) if sale else None,
    )


def _fmt_send_text(p: Mapping[str, Any]) -> str:
    to_who = _pick_str(p, 'To_Localised', 'To')
    return _join_details(pick('메시지 전송', 'Message sent'), to_who)


def _fmt_set_user_ship_name(p: Mapping[str, Any]) -> str:
    ship_name = _pick_str(p, 'UserShipName')
    ship_id = _pick_str(p, 'UserShipId')
    return _join_details(pick('함선 이름 변경', 'Ship renamed'), ship_name, ship_id)


def _fmt_new_commander(p: Mapping[str, Any]) -> str:
    name = _pick_str(p, 'Name')
    return _join_details(pick('새 사령관 생성', 'New commander created'), name)


_EVENT_FORMATTERS: dict[str, Callable[[Mapping[str, Any]], str]] = {
    'CodexEntry': _fmt_codex_entry,
    'ColonisationSystemClaim': _fmt_colonisation_claim,
    'ColonisationSystemClaimRelease': _fmt_colonisation_release,
    'ColonisationBeaconDeployed': lambda _p: pick('식민지화 비컨 배치 완료', 'Colonisation beacon deployed'),
    'ColonisationContribution': _fmt_colonisation_contribution,
    'ColonisationConstructionDepot': _fmt_colonisation_depot,
    'EngineerCraft': _fmt_engineer_craft,
    'EngineerLegacyConvert': lambda _p: pick('기존 엔지니어 개조 변환 완료', 'Legacy engineer modification converted'),
    'EngineerContribution': _fmt_engineer_contribution,
    'DiscoveryScan': _fmt_discovery_scan,
    'BuyExplorationData': _fmt_buy_exploration_data,
    'DatalinkVoucher': _fmt_datalink_voucher,
    'SearchAndRescue': _fmt_search_and_rescue,
    'FCMaterials': _fmt_fc_materials,
    'PowerplayVoucherRedeem': lambda p: _fmt_powerplay_item('파워플레이 바우처 정산', 'Powerplay voucher redeemed', p),
    'PowerplayCollect': lambda p: _fmt_powerplay_item('파워플레이 물자 수령', 'Powerplay commodities collected', p),
    'PowerplayDeliver': lambda p: _fmt_powerplay_item('파워플레이 물자 인도', 'Powerplay commodities delivered', p),
    'ScientificResearch': _fmt_scientific_research,
    'TechnologyBroker': _fmt_technology_broker,
    'CarrierDepositFuel': _fmt_carrier_deposit_fuel,
    'CarrierBuy': _fmt_carrier_buy,
    'CarrierJumpRequest': _fmt_carrier_jump_request,
    'CarrierJumpCancelled': lambda _p: pick('캐리어 도약 취소됨', 'Carrier jump cancelled'),
    'CarrierNameChange': _fmt_carrier_name_change,
    'CarrierStats': _fmt_carrier_stats,
    'CarrierDecommission': lambda _p: pick('캐리어 해체 예약됨', 'Carrier decommission scheduled'),
    'CarrierCancelDecommission': lambda _p: pick('캐리어 해체 취소됨', 'Carrier decommission cancelled'),
    'CarrierBankTransfer': lambda _p: pick('캐리어 자금 이체 완료', 'Carrier bank transfer complete'),
    'CarrierCrewServices': lambda _p: pick('캐리어 승무원 서비스 변경', 'Carrier crew services updated'),
    'CarrierFinance': lambda _p: pick('캐리어 재정 설정 변경', 'Carrier finance updated'),
    'CarrierDockingPermission': lambda _p: pick('캐리어 도킹 권한 변경', 'Carrier docking permissions updated'),
    'CarrierTradeOrder': _fmt_carrier_trade_order,
    'MaterialTrade': _fmt_material_trade,
    'CollectItems': _fmt_collect_items,
    'JoinACrew': _fmt_join_crew,
    'QuitACrew': lambda _p: pick('멀티크루 탈퇴', 'Left crew'),
    'CrewMemberJoins': lambda p: _fmt_crew_member('승무원 합류', 'Crew member joined', p),
    'CrewMemberQuits': lambda p: _fmt_crew_member('승무원 퇴장', 'Crew member left', p),
    'ChangeCrewRole': lambda p: _fmt_crew_member('승무원 역할 변경', 'Crew role changed', p),
    'CrewMemberRoleChange': lambda p: _fmt_crew_member('승무원 역할 변경', 'Crew role changed', p),
    'KickCrewMember': lambda p: _fmt_crew_member('승무원 추방', 'Crew member removed', p),
    'NpcCrewPaidWage': _fmt_npc_crew_wage,
    'NpcCrewRank': _fmt_npc_crew_rank,
    'CrewHire': _fmt_crew_hire,
    'CrewFire': lambda p: _join_details(pick('NPC 승무원 해고', 'Dismissed NPC crew'), _pick_str(p, 'Name')),
    'CrewAssign': lambda p: _join_details(pick('NPC 승무원 배치', 'Assigned NPC crew'), _pick_str(p, 'Name'), _pick_str(p, 'Role')),
    'FactionKillBond': lambda p: _fmt_combat_award('전투 채권 획득', 'Combat bond awarded', p),
    'CapShipBond': lambda p: _fmt_combat_award('주력함 전투 채권 획득', 'Capital ship bond awarded', p),
    'Bounty': lambda p: _fmt_combat_award('현상금 획득', 'Bounty awarded', p),
    'CommunityGoal': _fmt_community_goal,
    'CommunityGoalJoin': lambda p: _fmt_community_goal_action('커뮤니티 목표 참여', 'Joined community goal', p),
    'CommunityGoalDiscard': lambda p: _fmt_community_goal_action('커뮤니티 목표 포기', 'Abandoned community goal', p),
    'CommunityGoalReward': lambda p: _fmt_community_goal_action('커뮤니티 목표 보상 수령', 'Community goal reward claimed', p),
    'WingJoin': lambda p: _fmt_wing('윙 합류', 'Joined wing', p),
    'WingAdd': lambda p: _fmt_wing('윙 멤버 추가', 'Wing member added', p),
    'WingLeave': lambda _p: pick('윙 탈퇴', 'Left wing'),
    'WingInvite': lambda p: _fmt_wing('윙 초대 수신', 'Wing invite received', p),
    'LaunchFighter': _fmt_launch_fighter,
    'DockFighter': lambda _p: pick('함재기 도킹 완료', 'Fighter docked'),
    'FighterRebuilt': lambda _p: pick('함재기 재건조 완료', 'Fighter rebuilt'),
    'LaunchSRV': lambda _p: pick('SRV 전개 완료', 'SRV deployed'),
    'DockSRV': lambda _p: pick('SRV 탑승 완료', 'SRV boarded'),
    'LaunchVessel': lambda _p: pick('함선 발진', 'Vessel launched'),
    'RestockVehicle': lambda _p: pick('차량 보충 완료', 'Vehicle restocked'),
    'CargoTransfer': _fmt_cargo_transfer,
    'JetConeDamage': _fmt_jet_cone_damage,
    'JetConeBoost': _fmt_jet_cone_boost,
    'TraderSell': _fmt_trader_sell,
    'SendText': _fmt_send_text,
    'SetUserShipName': _fmt_set_user_ship_name,
    'NewCommander': _fmt_new_commander,
    'ShipyardSell': lambda p: _join_details(pick('함선 판매 완료', 'Sold ship'), _pick_str(p, 'ShipType_Localised', 'ShipType')),
    'ShipyardNew': lambda p: _join_details(pick('새 함선 수령', 'New ship acquired'), _pick_str(p, 'ShipType_Localised', 'ShipType')),
    'EjectCargo': lambda p: _join_details(pick('화물 투하', 'Cargo ejected'), _fmt_item_count(_pick_str(p, 'Type_Localised', 'Type'), _pos_int(p.get('Count')))),
    'MaterialDiscarded': lambda p: _join_details(pick('소재 폐기', 'Material discarded'), _fmt_item_count(_pick_str(p, 'Name_Localised', 'Name'), _pos_int(p.get('Count')))),
    'MaterialDiscovered': lambda p: _join_details(pick('신규 소재 발견', 'New material discovered'), _pick_str(p, 'Name_Localised', 'Name')),
    'Promotion': lambda _p: pick('사령관 등급 승급', 'Commander rank promoted'),
    'ClearImpound': lambda _p: pick('함선 압류 해제 완료', 'Ship impound cleared'),
    'PayLegacyFines': lambda p: _join_details(pick('미납 벌금 납부 완료', 'Legacy fines paid'), format_credits(_pos_int(p.get('Amount'))) if _pos_int(p.get('Amount')) else None),
}


def format_journal_fallback(event: str, payload: Mapping[str, Any]) -> tuple[str, int] | None:
    """Return ``(spoken_text, INFO_PRIORITY)`` for unowned Journal events, or ``None``.

    Explicitly suppresses bulk/ambient noise and defers every event owned by
    ``AccessibilityEngine``, ``ShipOperationFeedback``, ``ExplorationSpeech``,
    and ``MiningMonitor``.
    """
    if not isinstance(event, str) or not event or event in OWNED_OR_SUPPRESSED_JOURNAL_EVENTS:
        return None
    if not isinstance(payload, Mapping):
        return None
    formatter = _EVENT_FORMATTERS.get(event)
    if formatter is None:
        return None
    text = formatter(payload)
    cleaned = _clean_str(text)
    if not cleaned:
        return None
    return (cleaned, INFO_PRIORITY)


__all__ = [
    'INFO_PRIORITY',
    'OWNED_OR_SUPPRESSED_JOURNAL_EVENTS',
    'TOKEN_RE',
    'format_journal_fallback',
]
