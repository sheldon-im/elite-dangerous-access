"""Unified Native UI Root Hub combining Direct-Memory State + Scaleform Root Managers.

Architecture (strictly read-only, zero OCR, zero visual-tree scraping):
- ``DataStoreBridge``: unified C++ UI & ship-systems data model (31 Scaleform apps).
- ``NativeLocalisationBridge``: in-RAM Frontier ``txt`` OVL table.
- ``NativeStatusBridge``: live ``StatusManager`` bypassing the 1.0s disk throttle.
- ``CobraPoolRegistry``: universal 1-hop ``.data`` component pool resolver.
- Scaleform Root Gate (``InvalidationManager`` + ``FocusManager``).
"""
from __future__ import annotations

from typing import Any

from native.core.datastore import DataStoreBridge
from native.core.localisation import NativeLocalisationBridge
from native.core.status import NativeStatusBridge
from native.hubs.ui_root.views import KNOWN_UI_COMPONENT_POOLS_BY_BUILD
from .builders import UIRootViewBuildersMixin
from .humanoid_builder import HumanoidViewBuilderMixin
from .outfitting_builder import OutfittingViewBuilderMixin
from native.core.pools import CobraPoolRegistry
from .views import ScaleformRootGate, UIRootSnapshot, _clean_ui_text, _safe_int


def _collect_token_strings(roots: list[Any], *, max_depth: int = 16) -> list[str]:
    """Recursively gather distinct string values containing ``'$'`` with cycle and depth guards."""
    collected: list[str] = []
    seen_ids: set[int] = set()
    seen_strs: set[str] = set()

    def walk(obj: Any, depth: int) -> None:
        if obj is None or depth > max_depth:
            return
        if isinstance(obj, str):
            if '$' in obj and obj not in seen_strs:
                seen_strs.add(obj)
                collected.append(obj)
            return
        if isinstance(obj, dict):
            oid = id(obj)
            if oid in seen_ids:
                return
            seen_ids.add(oid)
            for v in obj.values():
                walk(v, depth + 1)
        elif isinstance(obj, (list, tuple)):
            oid = id(obj)
            if oid in seen_ids:
                return
            seen_ids.add(oid)
            for elem in obj:
                walk(elem, depth + 1)

    for root in roots:
        walk(root, 0)
    return collected


class UIRootHub(UIRootViewBuildersMixin, OutfittingViewBuilderMixin, HumanoidViewBuilderMixin):
    """Single read-only coordinator for native direct-memory UI roots and Scaleform root gates."""

    def __init__(
        self,
        *,
        datastore: DataStoreBridge | None = None,
        localisation: NativeLocalisationBridge | None = None,
        status: NativeStatusBridge | None = None,
        pools: CobraPoolRegistry | None = None,
    ) -> None:
        self.datastore = datastore or DataStoreBridge()
        self.localisation = localisation or NativeLocalisationBridge()
        self.status = status or NativeStatusBridge()
        self.pools = pools or CobraPoolRegistry(
            KNOWN_UI_COMPONENT_POOLS_BY_BUILD,
            pool_group='ui_component',
        )

    def invalidate(self) -> None:
        self.datastore.invalidate()
        self.localisation.invalidate()
        self.status.invalidate()
        self.pools.invalidate()

    def translate(self, session, game: dict[str, Any], raw_text: Any) -> str:
        if raw_text is None:
            return ''
        text = str(raw_text).strip()
        if not text:
            return ''
        if '$' in text:
            try:
                text = self.localisation.resolve_text(session, game, text, drop_unresolved=True).strip()
            except TypeError:
                text = self.localisation.resolve_text(session, game, text).strip()
        return _clean_ui_text(text)

    def _flatten_translated_values(self, session, game: dict[str, Any], obj: Any, *, max_items: int = 8) -> list[str]:
        out: list[str] = []
        def walk(v: Any, depth: int) -> None:
            if len(out) >= max_items or depth > 4 or v is None or isinstance(v, bool):
                return
            if isinstance(v, str):
                txt = self.translate(session, game, v)
                if txt and not txt.startswith('img://') and txt not in out:
                    out.append(txt)
            elif isinstance(v, (int, float)):
                s = str(v)
                if s not in out:
                    out.append(s)
            elif isinstance(v, list):
                for elem in v:
                    walk(elem, depth + 1)
            elif isinstance(v, dict):
                for k, elem in v.items():
                    k_low = str(k).lower()
                    if (
                        k_low in ('sortfield', 'id', 'visible', 'unselectable', 'portraitid')
                        or k_low.endswith(('icon', 'asset', 'image', 'colour', 'color'))
                    ):
                        continue
                    walk(elem, depth + 1)
        walk(obj, 0)
        return out

    def read_snapshot(
        self,
        session,
        game: dict[str, Any],
        *,
        gate: ScaleformRootGate | None = None,
        include_outfitting: bool = True,
        include_outfitting_items: bool = True,
        include_mission_board: bool = True,
        include_role_panel: bool = True,
        include_player_data: bool = True,
        include_audio_player: bool = True,
        include_station_menu: bool = True,
        include_external_panel: bool = True,
        include_map_ui: bool = True,
        include_codex: bool = True,
        include_main_menu: bool = True,
        include_powerplay: bool = False,
        include_humanoid: bool = True,
        include_extra_contexts: bool = True,
        include_components: bool = False,
        preferred_entity: int | None = None,
    ) -> UIRootSnapshot:
        """Read a bounded, unified direct-memory UI snapshot inside one packet (1-shot node read)."""
        live_status = self.status.read_snapshot(session, game)
        sub_specs: list[tuple[str, int, int]] = [('/gameState', 2, 64)]
        if include_player_data:
            sub_specs.append(('/PlayerData', 2, 64))
        if include_outfitting:
            if include_outfitting_items:
                sub_specs.append(('/outfitting', 4, 4096))
            else:
                # Lightweight Outfitting read: skip the 3,500-node shop catalog (/outfitting/items)
                # while keeping 100% of header, loadout slots, groups, categories, stats, and comparison stats.
                sub_specs.append(('/outfitting', 2, 128))
                sub_specs.append(('/outfitting/loadout', 2, 1024))
                sub_specs.append(('/outfitting/groups', 2, 256))
                sub_specs.append(('/outfitting/categories', 2, 256))
                sub_specs.append(('/outfitting/itemSlots', 2, 256))
                sub_specs.append(('/outfitting/loadoutStats', 2, 128))
                sub_specs.append(('/outfitting/loadout_stats', 2, 128))
                sub_specs.append(('/outfitting/itemComparisonStats', 2, 128))
                sub_specs.append(('/outfitting/comparisonStats', 2, 128))
        if include_mission_board:
            sub_specs.append(('/MissionBoard', 5, 1024))
        if include_role_panel:
            sub_specs.append(('/RolePanelDataStore', 4, 512))
        if include_audio_player:
            sub_specs.append(('/audioPlayer', 3, 128))
        if include_station_menu:
            sub_specs.append(('/StationMenu', 4, 512))
            sub_specs.append(('/stationMenu', 4, 512))
            sub_specs.append(('/StationServices', 4, 512))
        if include_external_panel:
            sub_specs.append(('/CockpitExternal', 5, 512))
        if include_map_ui:
            sub_specs.append(('/GalaxyMap', 2, 128))
            sub_specs.append(('/GalaxyMap/RouteTracker', 3, 128))
            sub_specs.append(('/GalaxyMap/SelectedSystemDetails', 4, 512))
            sub_specs.append(('/SystemMap', 4, 512))
            sub_specs.append(('/MapUI', 4, 512))
        if include_codex:
            sub_specs.append(('/Codex', 4, 256))
        if include_main_menu:
            sub_specs.append(('/MainMenu', 4, 256))
        if include_powerplay:
            sub_specs.append(('/Powerplay', 4, 512))
        on_foot_live = bool(live_status is not None and (int(getattr(live_status, 'flags2', 0) or 0) & 1))
        if include_humanoid and on_foot_live:
            # Depth 1 on Compass avoids fast-mutating TargetList subnode churn in Hangars
            # while still reading headingDegrees, body/system names, temperature, and combat state.
            sub_specs.append(('/HumanoidHUDDataStore/Compass', 1, 32))
            sub_specs.append(('/HumanoidHUDDataStore/ToolStatus', 2, 32))
            sub_specs.append(('/HumanoidHUDDataStore/CommanderData', 3, 64))
            sub_specs.append(('/HumanoidDialogue', 3, 64))

        # Always exclude HumanoidHUDDataStore root from generic extra-root walks because fast-mutating
        # per-frame HUD leaves can trigger owner_anchor_mismatch when read deeply in one shot.
        excluded_extra: set[str] = {'HumanoidHUDDataStore', 'HumanoidDialogue'}
        if not include_powerplay:
            excluded_extra.add('Powerplay')
        if not include_outfitting:
            excluded_extra.add('outfitting')
        if not include_mission_board:
            excluded_extra.add('MissionBoard')
        if not include_role_panel:
            excluded_extra.add('RolePanelDataStore')
        if not include_player_data:
            excluded_extra.add('PlayerData')
        if not include_audio_player:
            excluded_extra.add('audioPlayer')
        if not include_station_menu:
            excluded_extra.update(('StationMenu', 'stationMenu', 'StationServices'))
        if not include_external_panel:
            excluded_extra.add('CockpitExternal')
        if not include_map_ui:
            excluded_extra.update(('GalaxyMap', 'SystemMap', 'MapUI'))
        if not include_codex:
            excluded_extra.add('Codex')
        if not include_main_menu:
            excluded_extra.add('MainMenu')
        ds_capture = None
        if callable(getattr(self.datastore, 'read_subtrees_with_capture', None)):
            multi_cap = self.datastore.read_subtrees_with_capture(
                session,
                game,
                sub_specs,
                include_extra_roots=((3, 64) if include_extra_contexts else None),
                extra_root_exclude=excluded_extra,
            )
            roots = multi_cap[0] if multi_cap is not None else []
            trees = multi_cap[1] if multi_cap is not None else {}
            ds_capture = multi_cap[2] if multi_cap is not None else None
        else:
            multi = self.datastore.read_subtrees(
                session,
                game,
                sub_specs,
                include_extra_roots=((3, 64) if include_extra_contexts else None),
                extra_root_exclude=excluded_extra,
            )
            roots = multi[0] if multi is not None else []
            trees = multi[1] if multi is not None else {}

        known_paths = {p for p, _, _ in sub_specs}
        extra_contexts: dict[str, dict[str, Any]] | None = None
        if include_extra_contexts:
            extras = {
                k.lstrip('/'): v
                for k, v in trees.items()
                if k not in known_paths and isinstance(v, dict) and v
            }
            if extras:
                extra_contexts = extras

        game_state_raw = trees.get('/gameState') or {}
        game_state_view = self.build_game_state_view(game_state_raw) if game_state_raw else None

        raw_pd = trees.get('/PlayerData')
        pd_enabled = raw_pd if (include_player_data and isinstance(raw_pd, dict) and raw_pd) else None

        raw_outf = trees.get('/outfitting')
        outf_enabled: dict[str, Any] | None = None
        slot_items_lookup: dict[tuple[int, int], dict[str, Any]] | None = None
        if include_outfitting and isinstance(raw_outf, dict) and raw_outf:
            if not include_outfitting_items:
                raw_outf = dict(raw_outf)
                raw_outf.pop('items', None)
                for sub_key in (
                    'loadout', 'groups', 'categories', 'itemSlots',
                    'loadoutStats', 'loadout_stats', 'itemComparisonStats', 'comparisonStats',
                ):
                    sub_val = trees.get(f'/outfitting/{sub_key}')
                    if isinstance(sub_val, dict) and sub_val:
                        raw_outf[sub_key] = sub_val
                # Resolve only the few installed module leaves referenced by /outfitting/loadout
                # without loading the ~3,500-node shop catalog (/outfitting/items).
                loadout_map = raw_outf.get('loadout')
                if isinstance(loadout_map, dict):
                    needed_pairs: list[tuple[int, int]] = []
                    seen_pairs: set[tuple[int, int]] = set()
                    for sl in loadout_map.values():
                        if not isinstance(sl, dict) or sl.get('hasInstalled') is False:
                            continue
                        nested_item = sl.get('item')
                        if isinstance(nested_item, dict) and any(v is not None for v in nested_item.values()):
                            continue
                        cat_id = _safe_int(sl.get('itemCategoryId'), -1)
                        iid = _safe_int(sl.get('itemId'), -1)
                        if cat_id >= 0 and 0 <= iid < 0xFFFFFFFF and (cat_id, iid) not in seen_pairs:
                            seen_pairs.add((cat_id, iid))
                            needed_pairs.append((cat_id, iid))
                    if needed_pairs:
                        item_specs = [(f'/outfitting/items/{c}/{i}', 1, 64) for c, i in needed_pairs[:64]]
                        if ds_capture is not None and callable(getattr(self.datastore, 'decode_captured_subtrees', None)):
                            item_res = self.datastore.decode_captured_subtrees(session, ds_capture, item_specs)
                        else:
                            item_res = self.datastore.read_subtrees(session, game, item_specs)
                        if item_res is not None and isinstance(item_res[1], dict):
                            slot_items_lookup = {}
                            for c, i in needed_pairs[:64]:
                                leaf = item_res[1].get(f'/outfitting/items/{c}/{i}')
                                if isinstance(leaf, dict):
                                    slot_items_lookup[(c, i)] = leaf
            outf_enabled = raw_outf

        raw_mb = trees.get('/MissionBoard')
        mb_enabled = raw_mb if (include_mission_board and isinstance(raw_mb, dict) and raw_mb) else None

        raw_rp = trees.get('/RolePanelDataStore')
        rp_enabled = raw_rp if (include_role_panel and isinstance(raw_rp, dict) and raw_rp) else None

        raw_ap = trees.get('/audioPlayer')
        ap_enabled = raw_ap if (include_audio_player and isinstance(raw_ap, dict) and raw_ap) else None

        raw_sm = trees.get('/StationMenu') or trees.get('/stationMenu') or trees.get('/StationServices')
        sm_enabled = raw_sm if (include_station_menu and isinstance(raw_sm, dict) and raw_sm) else None

        raw_ep = trees.get('/CockpitExternal')
        ep_enabled = raw_ep if (include_external_panel and isinstance(raw_ep, dict) and raw_ep) else None

        raw_gmap = trees.get('/GalaxyMap')
        raw_gmap_route = trees.get('/GalaxyMap/RouteTracker')
        raw_gmap_sel = trees.get('/GalaxyMap/SelectedSystemDetails')
        if (
            (isinstance(raw_gmap_route, dict) and raw_gmap_route)
            or (isinstance(raw_gmap_sel, dict) and raw_gmap_sel)
        ):
            merged_gmap = dict(raw_gmap) if isinstance(raw_gmap, dict) else {}
            if isinstance(raw_gmap_route, dict) and raw_gmap_route:
                merged_gmap['RouteTracker'] = raw_gmap_route
            if isinstance(raw_gmap_sel, dict) and raw_gmap_sel:
                merged_gmap['SelectedSystemDetails'] = raw_gmap_sel
            raw_gmap = merged_gmap
        raw_smap = trees.get('/SystemMap')
        raw_mapui = trees.get('/MapUI')
        map_enabled: dict[str, Any] | None = None
        map_is_system = False
        if include_map_ui:
            live_gf = live_status.gui_focus if live_status is not None else None
            if live_gf == 6:
                if isinstance(raw_gmap, dict) and raw_gmap:
                    map_enabled = raw_gmap
                elif isinstance(raw_mapui, dict) and raw_mapui:
                    map_enabled = raw_mapui
            elif live_gf in (7, 8):
                if isinstance(raw_smap, dict) and raw_smap:
                    map_enabled = raw_smap
                    map_is_system = True
                elif isinstance(raw_mapui, dict) and raw_mapui:
                    map_enabled = raw_mapui
            elif live_gf is None:
                if isinstance(raw_smap, dict) and raw_smap:
                    map_enabled = raw_smap
                    map_is_system = True
                elif isinstance(raw_gmap, dict) and raw_gmap:
                    map_enabled = raw_gmap
                elif isinstance(raw_mapui, dict) and raw_mapui:
                    map_enabled = raw_mapui

        raw_codex = trees.get('/Codex')
        codex_enabled = raw_codex if (include_codex and isinstance(raw_codex, dict) and raw_codex) else None

        raw_mm = trees.get('/MainMenu')
        mm_enabled = raw_mm if (include_main_menu and isinstance(raw_mm, dict) and raw_mm) else None

        raw_pp = trees.get('/Powerplay')
        pp_enabled = raw_pp if (include_powerplay and isinstance(raw_pp, dict) and raw_pp) else None

        raw_hcomp = trees.get('/HumanoidHUDDataStore/Compass')
        raw_htool = trees.get('/HumanoidHUDDataStore/ToolStatus')
        raw_hcmdr = trees.get('/HumanoidHUDDataStore/CommanderData')
        raw_hdlg = trees.get('/HumanoidDialogue')

        prefetch = getattr(self.localisation, 'prefetch_texts', None) if self.localisation is not None else None
        if callable(prefetch):
            prefetch_roots = [
                r for r in (
                    pd_enabled, outf_enabled, slot_items_lookup, mb_enabled, rp_enabled,
                    ap_enabled, sm_enabled, ep_enabled, map_enabled, codex_enabled,
                    mm_enabled, pp_enabled,
                    raw_hcomp if (include_humanoid and on_foot_live) else None,
                    raw_htool if (include_humanoid and on_foot_live) else None,
                    raw_hcmdr if (include_humanoid and on_foot_live) else None,
                    raw_hdlg if (include_humanoid and on_foot_live) else None,
                )
                if r
            ]
            if prefetch_roots:
                collected = _collect_token_strings(prefetch_roots)
                if collected:
                    prefetch(session, game, collected)

        player_data_view = self.build_player_data_view(session, game, pd_enabled) if pd_enabled else None
        outf_view = (
            self.build_outfitting_view(session, game, outf_enabled, slot_items_lookup=slot_items_lookup)
            if outf_enabled is not None
            else None
        )
        mb_view = self.build_mission_board_view(session, game, mb_enabled) if mb_enabled else None
        rp_view = self.build_role_panel_view(session, game, rp_enabled) if rp_enabled else None
        ap_view = self.build_audio_player_view(session, game, ap_enabled) if ap_enabled else None
        sm_view = self.build_station_menu_view(session, game, sm_enabled) if sm_enabled else None
        ep_view = self.build_external_panel_view(session, game, ep_enabled) if ep_enabled else None
        map_view = (
            self.build_map_ui_view(session, game, map_enabled, is_system_map=map_is_system)
            if map_enabled
            else None
        )
        codex_view = self.build_codex_view(session, game, codex_enabled) if codex_enabled else None
        mm_view = self.build_main_menu_view(session, game, mm_enabled) if mm_enabled else None
        pp_view = self.build_powerplay_view(session, game, pp_enabled) if pp_enabled else None
        hhud_view = (
            self.build_humanoid_hud_view(session, game, raw_hcomp, raw_htool, raw_hcmdr)
            if (include_humanoid and on_foot_live and (raw_hcomp or raw_htool or raw_hcmdr))
            else None
        )
        hdlg_view = (
            self.build_humanoid_dialogue_view(session, game, raw_hdlg)
            if (include_humanoid and on_foot_live and isinstance(raw_hdlg, dict) and raw_hdlg)
            else None
        )

        active_components: tuple[str, ...] = ()
        if include_components:
            active_components = tuple(sorted(
                self.pools.resolve_active_components(
                    session, game, preferred_entity=preferred_entity,
                ).keys()
            ))

        return UIRootSnapshot(
            status=live_status,
            active_contexts=tuple(roots),
            game_state=game_state_raw,
            gate=gate or ScaleformRootGate(),
            outfitting=outf_view,
            game_state_view=game_state_view,
            player_data=player_data_view,
            mission_board=mb_view,
            role_panel=rp_view,
            audio_player=ap_view,
            active_components=active_components,
            station_menu=sm_view,
            external_panel=ep_view,
            map_ui=map_view,
            codex=codex_view,
            main_menu=mm_view,
            powerplay=pp_view,
            humanoid_hud=hhud_view,
            humanoid_dialogue=hdlg_view,
            extra_contexts=extra_contexts,
        )
