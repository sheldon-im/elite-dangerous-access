"""Odyssey on-foot DataStore view builders mixed into ``UIRootHub``."""
from __future__ import annotations

import re
from typing import Any

from .views import (
    HumanoidDialogueOptionView,
    HumanoidDialogueRootView,
    HumanoidHudRootView,
    _safe_int,
)

_DIST_VALUE_RE = re.compile(r'#value=([0-9]+(?:\.[0-9]+)?)')


class HumanoidViewBuilderMixin:
    """Typed builders for ``/HumanoidHUDDataStore`` and ``/HumanoidDialogue``."""

    def build_humanoid_hud_view(
        self,
        session,
        game: dict[str, Any],
        raw_compass: dict[str, Any] | None,
        raw_tool: dict[str, Any] | None,
        raw_cmdr: dict[str, Any] | None,
    ) -> HumanoidHudRootView:
        tr = lambda v: self.translate(session, game, v)
        comp = raw_compass if isinstance(raw_compass, dict) else {}
        tool = raw_tool if isinstance(raw_tool, dict) else {}
        cmdr = raw_cmdr if isinstance(raw_cmdr, dict) else {}

        raw_h = comp.get('headingDegrees')
        heading_deg = float(raw_h) if isinstance(raw_h, (int, float)) and not isinstance(raw_h, bool) else None
        raw_temp = comp.get('temperature')
        temp_k = float(raw_temp) if isinstance(raw_temp, (int, float)) and not isinstance(raw_temp, bool) else None
        non_combat = comp.get('isNonCombatEnvironment')
        non_combat_b = bool(non_combat) if isinstance(non_combat, bool) else None

        ship_dist: float | None = None
        ship_hdg: float | None = None
        tlist = comp.get('TargetList')
        if isinstance(tlist, dict):
            for entry in tlist.values():
                if not isinstance(entry, dict):
                    continue
                if _safe_int(entry.get('targetType'), -1) == 5:
                    d_val = entry.get('distance')
                    h_val = entry.get('headingToReachTarget')
                    if isinstance(d_val, (int, float)) and not isinstance(d_val, bool):
                        ship_dist = float(d_val)
                    else:
                        sub_lbl = entry.get('subLabel')
                        if isinstance(sub_lbl, str):
                            m_dist = _DIST_VALUE_RE.search(sub_lbl)
                            if m_dist:
                                try:
                                    ship_dist = float(m_dist.group(1))
                                except ValueError:
                                    pass
                    if isinstance(h_val, (int, float)) and not isinstance(h_val, bool):
                        ship_hdg = float(h_val)
                    break

        tp_raw = tool.get('progress')
        tool_prog = float(tp_raw) if isinstance(tp_raw, (int, float)) and not isinstance(tp_raw, bool) else None
        tool_txt = tr(tool.get('progressText'))

        loadout = cmdr.get('Loadout') if isinstance(cmdr.get('Loadout'), dict) else {}
        sg_raw = loadout.get('suitGrade')
        suit_grade = _safe_int(sg_raw, -1) if sg_raw is not None else -1

        return HumanoidHudRootView(
            heading_deg=heading_deg,
            current_body_name=tr(comp.get('currentBodyName')),
            current_system_name=tr(comp.get('currentSystemName')),
            temperature_k=temp_k,
            is_non_combat_environment=non_combat_b,
            ship_distance_m=ship_dist,
            ship_heading_deg=ship_hdg,
            tool_progress=tool_prog,
            tool_progress_text=tool_txt,
            suit_name=tr(loadout.get('suitName')),
            suit_type=tr(loadout.get('suitType')),
            suit_grade=(suit_grade if suit_grade >= 0 else None),
            loadout_name=tr(loadout.get('loadoutName')),
        )

    def build_humanoid_dialogue_view(
        self,
        session,
        game: dict[str, Any],
        raw_dlg: dict[str, Any],
    ) -> HumanoidDialogueRootView:
        tr = lambda v: self.translate(session, game, v)
        subtitle = tr(raw_dlg.get('subtitle') or raw_dlg.get('Subtitle'))
        opts: list[HumanoidDialogueOptionView] = []
        for key, val in raw_dlg.items():
            if not isinstance(val, dict):
                continue
            try:
                idx = int(str(key))
            except ValueError:
                continue
            lbl = tr(val.get('label') or val.get('text') or val.get('title'))
            if not lbl:
                continue
            sel_raw = val.get('selectable')
            sel = True if sel_raw is None else bool(sel_raw)
            opts.append(HumanoidDialogueOptionView(
                index=idx,
                label=lbl,
                selectable=sel,
                mission=tr(val.get('mission')),
                reward=tr(val.get('reward')),
            ))
        opts.sort(key=lambda item: item.index)
        return HumanoidDialogueRootView(
            subtitle=subtitle,
            options=tuple(opts),
        )
