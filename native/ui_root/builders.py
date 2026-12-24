"""Typed DataStore view builders for non-outfitting UI root screens."""
from __future__ import annotations

import math
from typing import Any

from .views import (
    AftermathView,
    AudioPlayerRootView,
    CodexRootView,
    CommunityGoalView,
    CompleteMissionView,
    ExternalPanelRootView,
    FACTION_STATE_TOKENS_BY_ENUM,
    GameStateRootView,
    MainMenuRootView,
    MapPowerplayInfoView,
    MapUIRootView,
    MissionBoardRootView,
    MissionCategoryCountView,
    MissionDetailView,
    MissionListEntryView,
    MissionRewardView,
    POWERPLAY_SYSTEM_STATE_TOKENS_BY_ENUM,
    PlayerDataRootView,
    PowerplayRootView,
    RolePanelRootView,
    StationMenuRootView,
    _clean_ui_text,
    _safe_int,
)


class UIRootViewBuildersMixin:
    @staticmethod
    def build_game_state_view(raw_gs: dict[str, Any]) -> GameStateRootView:
        return GameStateRootView(
            is_online=bool(raw_gs.get('isOnline', False)),
            is_supercruise=bool(raw_gs.get('isSupercruise', False)),
            is_hyperspace=bool(raw_gs.get('isHyperspace', False)),
            is_charging_fsd=bool(raw_gs.get('isChargingFSD', False)),
            is_srv=bool(raw_gs.get('isSRV', False)),
            is_fighter=bool(raw_gs.get('isFighter', False)),
            is_multicrew=bool(raw_gs.get('isMulticrew', False)),
            is_fss=bool(raw_gs.get('isFSS', False)),
            is_shuttle=bool(raw_gs.get('isShuttle', False)),
            is_training=bool(raw_gs.get('isTraining', False)),
            is_cqc=bool(raw_gs.get('isCQC', False)),
            platform=_clean_ui_text(str(raw_gs.get('platform') or '')),
            has_carrier_access=bool(raw_gs.get('hasCarrierAccess', False)),
            is_carrier_owner=bool(raw_gs.get('isCarrierOwner', False)),
            has_squadron_carrier_access=bool(raw_gs.get('hasSquadronCarrierAccess', False)),
            is_tutorial_flow=bool(raw_gs.get('isTutorialFlow', False)),
            is_operation_disabled=bool(raw_gs.get('isOperationDisabled', False)),
            has_operations_access=bool(raw_gs.get('hasOperationsAccess', False)),
            toggled_binding=bool(raw_gs.get('toggledBinding', False)),
        )

    def build_player_data_view(
        self,
        session,
        game: dict[str, Any],
        raw_pd: dict[str, Any],
    ) -> PlayerDataRootView:
        tr = lambda v: self.translate(session, game, v)
        return PlayerDataRootView(
            commander_name=tr(raw_pd.get('commanderName')),
            balance_text=tr(raw_pd.get('balanceStr')),
            arx_value=_safe_int(raw_pd.get('arxValue')),
            total_merits_text=tr(raw_pd.get('totalMerits')),
        )

    def build_mission_board_view(
        self,
        session,
        game: dict[str, Any],
        raw_mb: dict[str, Any],
    ) -> MissionBoardRootView:
        tr = lambda v: self.translate(session, game, v)
        pinfo = raw_mb.get('PlayerInfo') if isinstance(raw_mb.get('PlayerInfo'), dict) else {}
        depot = raw_mb.get('MissionDepot') if isinstance(raw_mb.get('MissionDepot'), dict) else {}
        complete = raw_mb.get('CompleteMissions') if isinstance(raw_mb.get('CompleteMissions'), dict) else {}

        cats_out: list[MissionCategoryCountView] = []
        raw_cats = raw_mb.get('Missions')
        if isinstance(raw_cats, dict):
            for key, c in raw_cats.items():
                if not isinstance(c, dict):
                    continue
                cats_out.append(MissionCategoryCountView(
                    category_id=_safe_int(c.get('id'), _safe_int(key)),
                    sort_field=_safe_int(c.get('sortField'), _safe_int(key)),
                    title=tr(c.get('title')),
                    current_available=_safe_int(c.get('currentAvailable')),
                    max_available=_safe_int(c.get('maxAvailable')),
                    selectable=bool(c.get('selectable', False)),
                ))
        cats_out.sort(key=lambda c: (c.sort_field, c.category_id))

        # Depth 2-3: MissionList
        mlist_out: list[MissionListEntryView] = []
        raw_mlist = raw_mb.get('MissionList')
        if isinstance(raw_mlist, dict):
            for key, m in raw_mlist.items():
                if not isinstance(m, dict):
                    continue
                title = tr(m.get('missionTitle') or m.get('title') or m.get('name'))
                if not title:
                    continue
                mlist_out.append(MissionListEntryView(
                    mission_id=_safe_int(m.get('id'), _safe_int(key)),
                    title=title,
                    destination=tr(m.get('destinationString') or m.get('destination')),
                    faction=tr(m.get('factionName') or m.get('faction')),
                    reward_text=tr(m.get('rewardLabel') or m.get('reward')),
                    selectable=bool(m.get('selectable', True)),
                    completed=bool(m.get('completed', False)),
                    is_illegal=bool(m.get('showIllegal', False) or m.get('isIllegal', False)),
                ))

        # Depth 3-5: MissionInformation (Objectives + vt_list, Rewards, Location, Requirements, Passenger)
        detail_view: MissionDetailView | None = None
        raw_info = raw_mb.get('MissionInformation')
        if isinstance(raw_info, dict) and raw_info:
            obj_blk = raw_info.get('Objectives') if isinstance(raw_info.get('Objectives'), dict) else {}
            d_title = tr(obj_blk.get('missionTitle') or raw_info.get('missionTitle') or raw_info.get('title'))
            d_type = tr(obj_blk.get('missionType') or raw_info.get('missionType'))
            objectives_list = self._flatten_translated_values(session, game, obj_blk.get('objectives'), max_items=6)
            rewards_out: list[MissionRewardView] = []
            raw_rews = raw_info.get('Rewards')
            if isinstance(raw_rews, dict):
                for rkey, rw in raw_rews.items():
                    if not isinstance(rw, dict):
                        continue
                    rlabel = tr(rw.get('rewardLabel') or rw.get('title') or rw.get('label'))
                    ramt = tr(rw.get('rewardAmount'))
                    if rlabel or ramt:
                        rewards_out.append(MissionRewardView(
                            reward_id=_safe_int(rw.get('id'), _safe_int(rkey)),
                            label=rlabel,
                            amount_text=ramt,
                            reward_type=_safe_int(rw.get('rewardType')),
                            reputation=_safe_int(rw.get('reputation')),
                            selectable=bool(rw.get('selectable', True)),
                        ))
                rewards_out.sort(key=lambda r: r.reward_id)
            loc_txt = ', '.join(self._flatten_translated_values(session, game, raw_info.get('Location'), max_items=4))
            req_txt = ', '.join(self._flatten_translated_values(session, game, raw_info.get('Requirements'), max_items=4))
            pax_txt = ', '.join(self._flatten_translated_values(session, game, raw_info.get('Passenger'), max_items=4))
            if d_title or objectives_list or rewards_out or loc_txt or req_txt:
                detail_view = MissionDetailView(
                    title=d_title,
                    mission_type=d_type,
                    objectives=tuple(objectives_list),
                    rewards=tuple(rewards_out),
                    location_text=loc_txt,
                    requirements_text=req_txt,
                    passenger_text=pax_txt,
                )

        # Depth 2-4: CompleteMission (including decoded vt_reactive rewardSummary)
        comp_view: CompleteMissionView | None = None
        raw_comp = raw_mb.get('CompleteMission')
        if isinstance(raw_comp, dict) and raw_comp:
            c_title = tr(raw_comp.get('missionTitle') or raw_comp.get('title'))
            c_rewards = self._flatten_translated_values(session, game, raw_comp.get('rewardSummary'), max_items=6)
            if c_title or c_rewards:
                comp_view = CompleteMissionView(
                    title=c_title,
                    selectable=bool(raw_comp.get('selectable', False)),
                    completed=bool(raw_comp.get('completed', False)),
                    reward_summary=tuple(c_rewards),
                )

        # Depth 2-4: Aftermath (including decoded vt_reactive contactData)
        after_view: AftermathView | None = None
        raw_after = raw_mb.get('Aftermath')
        if isinstance(raw_after, dict) and raw_after:
            c_sum = ', '.join(self._flatten_translated_values(session, game, raw_after.get('contactData'), max_items=4))
            rel = _safe_int(raw_after.get('factionRelationship'))
            if c_sum or rel:
                after_view = AftermathView(faction_relationship=rel, contact_summary=c_sum)

        # Depth 2-4: CommunityGoalInformation
        cgs_out: list[CommunityGoalView] = []
        raw_cg = raw_mb.get('CommunityGoalInformation')
        if isinstance(raw_cg, dict) and raw_cg:
            cg_title = tr(raw_cg.get('title') or raw_cg.get('missionTitle'))
            cg_loc = ', '.join(self._flatten_translated_values(session, game, raw_cg.get('Location'), max_items=3))
            cg_prog = ', '.join(self._flatten_translated_values(session, game, raw_cg.get('Progress'), max_items=3))
            cg_objs = tuple(self._flatten_translated_values(session, game, raw_cg.get('Objectives'), max_items=4))
            if cg_title or cg_prog or cg_objs:
                cgs_out.append(CommunityGoalView(title=cg_title, location=cg_loc, progress=cg_prog, objectives=cg_objs))

        return MissionBoardRootView(
            commander_name=tr(pinfo.get('commanderName')),
            credits_text=tr(pinfo.get('credits')),
            missions_progress=tr(pinfo.get('missions')),
            cargo_capacity=tr(pinfo.get('secondValue')),
            jump_range_text=tr(pinfo.get('thirdValue')),
            status=tr(raw_mb.get('Status')),
            depot_available=_safe_int(depot.get('currentAvailable')),
            complete_available=_safe_int(complete.get('currentAvailable')),
            categories=tuple(cats_out),
            mission_list=tuple(mlist_out),
            selected_detail=detail_view,
            complete_mission=comp_view,
            aftermath=after_view,
            community_goals=tuple(cgs_out),
        )

    def build_role_panel_view(
        self,
        session,
        game: dict[str, Any],
        raw_rp: dict[str, Any],
    ) -> RolePanelRootView:
        tr = lambda v: self.translate(session, game, v)
        mother = raw_rp.get('MothershipData') if isinstance(raw_rp.get('MothershipData'), dict) else {}
        mstats = mother.get('Stats') if isinstance(mother.get('Stats'), dict) else {}
        cmdr = raw_rp.get('CommanderData') if isinstance(raw_rp.get('CommanderData'), dict) else {}
        gunner = raw_rp.get('GunnerData') if isinstance(raw_rp.get('GunnerData'), dict) else {}
        crew = raw_rp.get('CrewListData') if isinstance(raw_rp.get('CrewListData'), dict) else {}
        fighters = raw_rp.get('FighterListData') if isinstance(raw_rp.get('FighterListData'), dict) else {}
        srvs = raw_rp.get('SRVListData') if isinstance(raw_rp.get('SRVListData'), dict) else {}

        raw_hull = mstats.get('hull')
        hull_pct = (
            max(0, min(100, int(round(float(raw_hull) * 100.0))))
            if isinstance(raw_hull, (int, float)) and not isinstance(raw_hull, bool)
            else None
        )
        raw_shield = mstats.get('shieldValue')
        shield_pct = (
            max(0, min(100, int(round(float(raw_shield) * 100.0))))
            if isinstance(raw_shield, (int, float)) and not isinstance(raw_shield, bool)
            else None
        )

        def _extract_names(d: dict[str, Any]) -> tuple[str, ...]:
            out: list[str] = []
            for v in d.values():
                if isinstance(v, dict):
                    nm = tr(v.get('name') or v.get('shipName') or v.get('shipModel') or v.get('title'))
                    if nm and nm not in out:
                        out.append(nm)
            return tuple(out)

        loadout_info = ', '.join(self._flatten_translated_values(
            session, game, raw_rp.get('CommanderLoadoutInfoData') or cmdr.get('LoadoutInfo'), max_items=4,
        ))

        return RolePanelRootView(
            ship_model=tr(mother.get('shipModel')),
            ship_manufacturer=tr(mother.get('shipManufacturer')),
            ship_name=tr(mother.get('shipName')),
            hull_pct=hull_pct,
            shield_pct=shield_pct,
            shield_status=_safe_int(mstats.get('shieldStatus')),
            commander_name=tr(cmdr.get('commanderName')),
            suit_name=tr(cmdr.get('suitName')),
            loadout_name=tr(cmdr.get('loadoutName')),
            crew_count=sum(1 for v in crew.values() if isinstance(v, dict)),
            has_fighter=any(isinstance(v, dict) for v in fighters.values()),
            has_srv=any(isinstance(v, dict) for v in srvs.values()),
            gunner_status=tr(gunner.get('status')),
            multicrew=bool(gunner.get('multicrew', False)),
            srv_names=_extract_names(srvs),
            fighter_names=_extract_names(fighters),
            crew_names=_extract_names(crew),
            loadout_info=loadout_info,
        )

    def build_audio_player_view(
        self,
        session,
        game: dict[str, Any],
        raw_ap: dict[str, Any],
    ) -> AudioPlayerRootView:
        tr = lambda v: self.translate(session, game, v)
        pos = raw_ap.get('position')
        dur = raw_ap.get('duration')
        playlist = raw_ap.get('playlist')
        pl_titles: list[str] = []
        pl_count = 0
        if isinstance(playlist, dict):
            for v in playlist.values():
                if isinstance(v, dict):
                    pl_count += 1
                    if len(pl_titles) < 6:
                        t_str = tr(v.get('title') or v.get('name'))
                        if t_str:
                            pl_titles.append(t_str)
        elif isinstance(playlist, list):
            pl_count = len(playlist)
            pl_titles = self._flatten_translated_values(session, game, playlist, max_items=6)
        return AudioPlayerRootView(
            title=tr(raw_ap.get('currentlyPlayingTitle')),
            state=_safe_int(raw_ap.get('state')),
            position=float(pos) if isinstance(pos, (int, float)) and not isinstance(pos, bool) else 0.0,
            duration=float(dur) if isinstance(dur, (int, float)) and not isinstance(dur, bool) else 0.0,
            playlist_count=pl_count,
            playlist_titles=tuple(pl_titles),
        )

    def build_station_menu_view(
        self,
        session,
        game: dict[str, Any],
        raw_sm: dict[str, Any],
    ) -> StationMenuRootView:
        tr = lambda v: self.translate(session, game, v)
        hdr = raw_sm.get('Header') or raw_sm.get('header') or {}
        if not isinstance(hdr, dict):
            hdr = {}
        st_blk = raw_sm.get('Status') or raw_sm.get('status') or {}
        if not isinstance(st_blk, dict):
            st_blk = {}
        station_name = tr(hdr.get('stationName') or hdr.get('title') or raw_sm.get('stationName'))
        faction_name = tr(hdr.get('factionName') or hdr.get('controllingFaction') or st_blk.get('factionName'))
        allegiance = tr(hdr.get('allegiance') or st_blk.get('allegiance'))
        status_text = ', '.join(self._flatten_translated_values(session, game, st_blk, max_items=4))

        avail: list[str] = []
        unavail: list[str] = []
        nav = raw_sm.get('Navigation') or raw_sm.get('navigation') or {}
        if isinstance(nav, dict):
            def _collect_nav(d: Any, depth: int = 0) -> None:
                if depth > 3 or not isinstance(d, dict):
                    return
                if 'enabled' in d or 'selectable' in d or 'available' in d:
                    lbl = tr(d.get('label') or d.get('title') or d.get('name'))
                    if lbl:
                        raw_en = d.get('enabled')
                        if raw_en is None:
                            raw_en = d.get('selectable')
                        if raw_en is None:
                            raw_en = d.get('available')
                        en = True if raw_en is None else bool(raw_en)
                        target = avail if en else unavail
                        if lbl not in target and len(target) < 16:
                            target.append(lbl)
                        return
                for v in d.values():
                    if isinstance(v, dict):
                        _collect_nav(v, depth + 1)
            _collect_nav(nav)

        news = self._flatten_translated_values(session, game, raw_sm.get('News') or raw_sm.get('news'), max_items=4)
        mt = raw_sm.get('MaterialTransfer') or raw_sm.get('materialTransfer') or {}
        mt_mats = mt.get('Materials') if isinstance(mt, dict) else None
        mt_count = len(mt_mats) if isinstance(mt_mats, (dict, list)) else 0

        return StationMenuRootView(
            station_name=station_name,
            faction_name=faction_name,
            allegiance=allegiance,
            status_text=status_text,
            services_available=tuple(avail),
            services_unavailable=tuple(unavail),
            news_headlines=tuple(news),
            material_transfer_count=mt_count,
        )

    def build_external_panel_view(
        self,
        session,
        game: dict[str, Any],
        raw_ep: dict[str, Any],
    ) -> ExternalPanelRootView:
        tr = lambda v: self.translate(session, game, v)
        tx = raw_ep.get('Transactions') if isinstance(raw_ep.get('Transactions'), dict) else raw_ep
        missions_blk = tx.get('Missions') if isinstance(tx.get('Missions'), dict) else {}
        m_titles: list[str] = []
        for mv in missions_blk.values():
            if len(m_titles) >= 12:
                break
            if isinstance(mv, dict):
                mt = tr(mv.get('missionTitle') or mv.get('title') or mv.get('name'))
                if mt and mt not in m_titles:
                    m_titles.append(mt)

        mdet = tx.get('MissionDetails') or raw_ep.get('MissionDetails') or {}
        if not isinstance(mdet, dict):
            mdet = {}
        sel_title = tr(mdet.get('missionTitle') or mdet.get('title'))
        sel_objs = tuple(self._flatten_translated_values(
            session, game, mdet.get('Objective') or mdet.get('Objectives') or mdet.get('Details'), max_items=4,
        ))
        sel_rews = tuple(self._flatten_translated_values(session, game, mdet.get('Rewards'), max_items=4))
        sel_depot = ', '.join(self._flatten_translated_values(session, game, mdet.get('DepotData'), max_items=3))
        voucher_txt = ', '.join(self._flatten_translated_values(
            session, game, tx.get('VoucherDetails') or raw_ep.get('VoucherDetails'), max_items=4,
        ))
        conflict_txt = ', '.join(self._flatten_translated_values(
            session, game, tx.get('ConflictDetails') or raw_ep.get('ConflictDetails'), max_items=4,
        ))
        raw_det = raw_ep.get('MotherlodeDetonationTime')
        det_s = float(raw_det) if isinstance(raw_det, (int, float)) and not isinstance(raw_det, bool) else None

        return ExternalPanelRootView(
            active_mission_count=len(m_titles),
            mission_titles=tuple(m_titles),
            selected_mission_title=sel_title,
            selected_objectives=sel_objs,
            selected_rewards=sel_rews,
            selected_depot_text=sel_depot,
            voucher_summary=voucher_txt,
            conflict_summary=conflict_txt,
            motherlode_detonation_s=det_s,
        )

    def _resolve_faction_state_text(self, session, game: dict[str, Any], entry: dict[str, Any]) -> str:
        raw_items: list[Any] = []
        states_val = entry.get('states')
        if isinstance(states_val, (list, tuple)):
            raw_items.extend(states_val)
        fstate_val = entry.get('factionState')
        if fstate_val is not None:
            raw_items.append(fstate_val)
        labels: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            txt = ''
            if type(item) is int:
                if 0 <= item < len(FACTION_STATE_TOKENS_BY_ENUM):
                    txt = self.translate(session, game, FACTION_STATE_TOKENS_BY_ENUM[item])
            elif isinstance(item, str):
                txt = self.translate(session, game, item)
            if txt and txt.casefold() not in seen:
                seen.add(txt.casefold())
                labels.append(txt)
        return ', '.join(labels)

    def _build_map_powerplay_info(
        self,
        session,
        game: dict[str, Any],
        raw_pp: Any,
        *,
        fallback_last_update: Any = None,
    ) -> MapPowerplayInfoView | None:
        if not isinstance(raw_pp, dict):
            return None
        info = raw_pp.get('PowerplayInfo') if isinstance(raw_pp.get('PowerplayInfo'), dict) else raw_pp
        if not isinstance(info, dict):
            return None
        tr = lambda v: self.translate(session, game, v)

        def _opt_int(v: Any) -> int | None:
            if isinstance(v, bool) or v is None:
                return None
            if isinstance(v, int):
                return int(v)
            if isinstance(v, float):
                return int(v) if math.isfinite(v) else None
            return None

        power_name = tr(info.get('powerName') or info.get('powerTitle'))
        opposing_power_name = tr(info.get('opposingPowerName'))
        raw_state = info.get('state')
        if type(raw_state) is int:
            tok = POWERPLAY_SYSTEM_STATE_TOKENS_BY_ENUM.get(raw_state)
            state_name = tr(tok) if tok else ''
        elif isinstance(raw_state, str):
            state_name = tr(raw_state)
        else:
            state_name = ''
        state_description = tr(info.get('stateDescription'))
        control_points = _opt_int(info.get('controlPoints'))
        opposing_control_points = _opt_int(info.get('opposingControlPoints'))
        occ = info.get('Occupancy') if isinstance(info.get('Occupancy'), dict) else {}
        fortification_value = _opt_int(occ.get('fortificationValue'))
        undermining_value = _opt_int(occ.get('underminingValue'))
        territory_defence = tr(occ.get('territoryDefence'))
        frontline_defence = tr(occ.get('frontlineDefence'))
        last_update_label = tr(info.get('lastUpdateLabel') or fallback_last_update)
        has_any_text = any((
            power_name,
            opposing_power_name,
            state_name,
            state_description,
            territory_defence,
            frontline_defence,
            last_update_label,
        ))
        has_points = (control_points is not None and control_points > 0) or (
            opposing_control_points is not None and opposing_control_points > 0
        )
        if not has_any_text and not has_points:
            return None
        return MapPowerplayInfoView(
            power_name=power_name,
            opposing_power_name=opposing_power_name,
            state_name=state_name,
            state_description=state_description,
            control_points=control_points,
            opposing_control_points=opposing_control_points,
            fortification_value=fortification_value,
            undermining_value=undermining_value,
            territory_defence=territory_defence,
            frontline_defence=frontline_defence,
            last_update_label=last_update_label,
        )

    def _extract_map_detail_rows(
        self,
        session,
        game: dict[str, Any],
        raw_section: Any,
        *,
        max_rows: int = 16,
    ) -> tuple[str, ...]:
        tr = lambda v: self.translate(session, game, v)

        def _translate_multiline(raw_val: Any) -> str:
            if isinstance(raw_val, str) and '\n' in raw_val:
                parts: list[str] = []
                seen_p: set[str] = set()
                for seg in raw_val.splitlines():
                    cleaned = tr(seg)
                    if cleaned and cleaned.casefold() not in seen_p:
                        seen_p.add(cleaned.casefold())
                        parts.append(cleaned)
                return ', '.join(parts)
            return tr(raw_val)

        if isinstance(raw_section, dict):
            structured_items = [
                (key, entry)
                for key, entry in raw_section.items()
                if isinstance(entry, dict)
                and any(fld in entry for fld in ('label', 'detail', 'heading', 'description'))
            ]
            if structured_items:
                structured_items.sort(key=lambda kv: (_safe_int(kv[1].get('sortField'), 10**9), str(kv[0])))
                rows: list[str] = []
                seen: set[str] = set()
                for _key, entry in structured_items:
                    lbl = tr(entry.get('label') or entry.get('heading'))
                    det = _translate_multiline(entry.get('detail') or entry.get('description'))
                    fstate = self._resolve_faction_state_text(session, game, entry)
                    if not det and fstate:
                        det = fstate
                        fstate = ''
                    if lbl and not det and ('factionState' in entry or 'states' in entry):
                        continue
                    if lbl and det:
                        row_txt = f"{lbl.rstrip(':').strip()}: {det}"
                    else:
                        row_txt = det or lbl
                    if not row_txt:
                        continue
                    if fstate and fstate.casefold() not in row_txt.casefold():
                        row_txt = f'{row_txt} ({fstate})'
                    rk = row_txt.casefold()
                    if rk not in seen:
                        seen.add(rk)
                        rows.append(row_txt)
                    if len(rows) >= max_rows:
                        break
                return tuple(rows)
            pp_keys = ('powerTitle', 'state', 'stateDescription', 'lastUpdateLabel')
            if any(k in raw_section for k in pp_keys):
                rows = []
                seen = set()
                for k in pp_keys:
                    txt = tr(raw_section.get(k))
                    if txt and txt.casefold() not in seen:
                        seen.add(txt.casefold())
                        rows.append(txt)
                    if len(rows) >= max_rows:
                        break
                return tuple(rows)
        return tuple(self._flatten_translated_values(session, game, raw_section, max_items=max_rows))

    def build_map_ui_view(
        self,
        session,
        game: dict[str, Any],
        raw_map: dict[str, Any],
        *,
        is_system_map: bool = False,
    ) -> MapUIRootView:
        tr = lambda v: self.translate(session, game, v)
        sel = raw_map.get('SelectedSystemDetails') or raw_map.get('SelectedSystem') or raw_map.get('SelectedBody') or {}
        if not isinstance(sel, dict):
            sel = {}
        sel_body = raw_map.get('SelectedBody') if isinstance(raw_map.get('SelectedBody'), dict) else {}
        route = raw_map.get('RouteTracker') or raw_map.get('Route') or {}
        if not isinstance(route, dict):
            route = {}

        sys_name = tr(
            sel.get('systemName')
            or sel.get('selectedName')
            or sel.get('name')
            or raw_map.get('selectedSystemName')
        )
        body_name = tr(
            sel.get('bodyName')
            or sel_body.get('bodyName')
            or sel_body.get('name')
            or raw_map.get('selectedBodyName')
        )
        distance_label = tr(sel.get('distanceLabel') or raw_map.get('distanceLabel'))
        description = tr(sel.get('description'))
        raw_jumps = route.get('remainingJumps') if 'remainingJumps' in route else route.get('jumps')
        route_jumps = _safe_int(raw_jumps) if isinstance(raw_jumps, (int, float)) and not isinstance(raw_jumps, bool) else None
        route_dest = tr(route.get('destinationName') or route.get('destination') or route.get('finalSystem'))
        pol_rows = self._extract_map_detail_rows(
            session, game, sel.get('PoliticalDetails') or raw_map.get('PoliticalDetails'), max_rows=16,
        )
        astro_rows = self._extract_map_detail_rows(
            session, game, sel.get('AstronomicalDetails') or raw_map.get('AstronomicalDetails'), max_rows=16,
        )
        pp_src = (
            sel.get('PowerplayDetails')
            or sel.get('PowerplayInfo')
            or sel.get('Powerplay')
            or raw_map.get('PowerplayDetails')
        )
        pp_info = self._build_map_powerplay_info(
            session, game, pp_src, fallback_last_update=sel.get('lastUpdateLabel'),
        )
        if pp_info is not None:
            pp_rows = tuple(x for x in (pp_info.power_name, pp_info.state_name, pp_info.last_update_label) if x)
        elif (
            isinstance(pp_src, dict)
            and 'PowerplayInfo' not in pp_src
            and 'Occupancy' not in pp_src
            and all(not isinstance(v, (dict, list)) for v in pp_src.values())
        ):
            pp_rows = self._extract_map_detail_rows(session, game, pp_src, max_rows=8)
        else:
            pp_rows = ()

        def _count_dict(d: Any) -> int:
            if isinstance(d, dict):
                return sum(1 for v in d.values() if isinstance(v, dict))
            if isinstance(d, list):
                return len(d)
            return 0

        return MapUIRootView(
            is_system_map=is_system_map,
            selected_system_name=sys_name,
            selected_body_name=body_name,
            route_jumps=route_jumps,
            route_destination=route_dest,
            political_summary=', '.join(pol_rows[:4]),
            astronomical_summary=', '.join(astro_rows[:4]),
            market_count=_count_dict(sel.get('MarketList') or raw_map.get('MarketList')),
            stored_ships_count=_count_dict(sel.get('StoredShips') or raw_map.get('StoredShips')),
            missions_count=_count_dict(sel.get('Missions') or raw_map.get('Missions')),
            powerplay_summary=', '.join(pp_rows[:3]),
            distance_label=distance_label,
            description=description,
            political_details=pol_rows,
            astronomical_details=astro_rows,
            powerplay_details=pp_rows,
            powerplay_info=pp_info,
        )

    def build_codex_view(
        self,
        session,
        game: dict[str, Any],
        raw_codex: dict[str, Any],
    ) -> CodexRootView:
        tr = lambda v: self.translate(session, game, v)
        kb = raw_codex.get('KnowledgeBase') if isinstance(raw_codex.get('KnowledgeBase'), dict) else {}
        art = kb.get('Article') if isinstance(kb.get('Article'), dict) else (
            raw_codex.get('Article') if isinstance(raw_codex.get('Article'), dict) else {}
        )
        cmdr = raw_codex.get('Commander') if isinstance(raw_codex.get('Commander'), dict) else {}
        regions = raw_codex.get('GalacticRegions')
        reg_cnt = len(regions) if isinstance(regions, (dict, list)) else 0
        return CodexRootView(
            active_section=tr(raw_codex.get('activeSection') or raw_codex.get('sectionTitle')),
            article_title=tr(art.get('title') or art.get('name')),
            article_summary=', '.join(self._flatten_translated_values(session, game, art.get('body') or art.get('summary'), max_items=2)),
            stats_summary=', '.join(self._flatten_translated_values(session, game, cmdr.get('Stats'), max_items=4)),
            regions_count=reg_cnt,
        )

    def build_main_menu_view(
        self,
        session,
        game: dict[str, Any],
        raw_mm: dict[str, Any],
    ) -> MainMenuRootView:
        tr = lambda v: self.translate(session, game, v)
        broadcast = tr(raw_mm.get('ServerBroadcast') or raw_mm.get('serverBroadcast'))
        cont = raw_mm.get('Continue') if isinstance(raw_mm.get('Continue'), dict) else {}
        modes = tuple(
            m for m in (tr(v.get('title') or k) if isinstance(v, dict) else tr(k) for k, v in cont.items())
            if m
        )[:6]
        priv = cont.get('PrivateList') if isinstance(cont.get('PrivateList'), (dict, list)) else ()
        train = cont.get('TrainingChallengesList') if isinstance(cont.get('TrainingChallengesList'), (dict, list)) else ()
        return MainMenuRootView(
            server_broadcast=broadcast,
            continue_modes=modes,
            private_groups_count=len(priv),
            training_count=len(train),
        )

    def build_powerplay_view(
        self,
        session,
        game: dict[str, Any],
        raw_pp: dict[str, Any],
    ) -> PowerplayRootView:
        tr = lambda v: self.translate(session, game, v)
        pdata = raw_pp.get('PlayerData') if isinstance(raw_pp.get('PlayerData'), dict) else {}
        plist = raw_pp.get('PowerList') if isinstance(raw_pp.get('PowerList'), dict) else {}
        assigns = raw_pp.get('Assignments') if isinstance(raw_pp.get('Assignments'), (dict, list)) else ()
        power_names = tuple(sorted(_clean_ui_text(str(k)) for k in plist.keys() if k))[:16]
        return PowerplayRootView(
            player_power=tr(pdata.get('pledgedPower') or pdata.get('powerName')),
            player_rank=tr(pdata.get('rank') or pdata.get('rankName')),
            player_merits=tr(pdata.get('merits') or pdata.get('totalMerits')),
            power_count=len(plist),
            power_names=power_names,
            assignments_count=len(assigns),
        )
