"""Odyssey on-foot Scaleform screen context readers (Boarding Panel & NPC Dialogue)."""
from __future__ import annotations

from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.hubs.scaleform.dom import (
    _collect_named_texts,
    _find_ancestor,
    _merge_desc,
    _read_ref_or_child_text,
    _safe_from_display,
)
from native.hubs.scaleform.focus_format import _clean_text_token
from native.hubs.scaleform.memory import _read_string_field_fast
from native.hubs.scaleform.models import UISessionCache


def _peek_humanoid_boarding_context(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    section_label: str | None,
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
) -> tuple[str | None, tuple[str, ...], str | None]:
    """Enrich ``HumanoidBoardingPanelApp`` HangerButton / SeatButton with ship name, detail, and owner."""
    if short_cls == 'HangerButton':
        btn_lbl = _read_ref_or_child_text(graph, obj, node, 'buttonLabel', cache, max_depth=3)
        ship_nm = _read_ref_or_child_text(graph, obj, node, 'shipName', cache, max_depth=3)
        ship_det = _read_ref_or_child_text(graph, obj, node, 'shipDetail', cache, max_depth=3)
        cmdr_nm = _read_ref_or_child_text(graph, obj, node, 'commanderName', cache, max_depth=3)
        parts: list[str] = []
        seen_low: set[str] = set()
        for raw in (btn_lbl, ship_nm, ship_det, cmdr_nm, *texts):
            tok = _clean_text_token(raw)
            if tok and tok.lower() not in seen_low:
                seen_low.add(tok.lower())
                parts.append(tok)
        if parts:
            texts = tuple(parts)
    elif short_cls == 'SeatButton':
        owner_nm = _read_ref_or_child_text(graph, obj, node, 'ownerName', cache, max_depth=3)
        cmdr_lbl = _read_ref_or_child_text(graph, obj, node, 'cmdrLabel', cache, max_depth=3)
        empty_lbl = _read_ref_or_child_text(graph, obj, node, 'emptyLabel', cache, max_depth=3)
        parts = []
        seen_low = set()
        for raw in (owner_nm, cmdr_lbl, empty_lbl, *texts):
            tok = _clean_text_token(raw)
            if tok and tok.lower() not in seen_low:
                seen_low.add(tok.lower())
                parts.append(tok)
        if parts:
            texts = tuple(parts)

    # Check enclosing boarding panel header/title if section_label is empty
    if not section_label:
        bp_anc = _find_ancestor(ancestors, classes=('HumanoidBoardingPanelApp',))
        if bp_anc is not None:
            bp_node, _ = bp_anc
            bp_obj = _safe_from_display(graph, bp_node)
            hdr = (
                _read_ref_or_child_text(graph, bp_obj, bp_node, 'headerField', cache, max_depth=3)
                or _read_ref_or_child_text(graph, bp_obj, bp_node, 'titleField', cache, max_depth=3)
            )
            if hdr:
                section_label = hdr

    return section_label, texts, description


def _peek_humanoid_dialogue_context(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    short_cls: str,
    ancestors: tuple[tuple[dict, str | None], ...],
    section_label: str | None,
    texts: tuple[str, ...],
    description: str | None,
    cache: UISessionCache | None,
) -> tuple[str | None, tuple[str, ...], str | None]:
    """Enrich ``HumanoidDialogueApp`` DialogueOptionBtn with stepper/reward/mission context."""
    if short_cls == 'DialogueOptionBtn' and obj is not None:
        stepper_txt = _clean_text_token(_read_string_field_fast(graph, obj, '_stepperString', cache))
        if stepper_txt and all(stepper_txt.lower() != t.lower() for t in texts):
            texts = texts + (stepper_txt,)
        # Extract any visible text inside dialogueContainer / stepperLabel if primary texts empty
        if not texts:
            collected = _collect_named_texts(graph, node, max_nodes=32)
            cleaned_vals = []
            seen_low: set[str] = set()
            for _fn, raw in collected:
                tok = _clean_text_token(raw)
                if tok and tok.lower() not in seen_low:
                    seen_low.add(tok.lower())
                    cleaned_vals.append(tok)
            if cleaned_vals:
                texts = tuple(cleaned_vals)

    # Check for speaker/title header in HumanoidDialogueApp ancestors
    if not section_label:
        dlg_anc = _find_ancestor(ancestors, classes=('HumanoidDialogueApp',))
        if dlg_anc is not None:
            dlg_node, _ = dlg_anc
            dlg_obj = _safe_from_display(graph, dlg_node)
            speaker = (
                _read_ref_or_child_text(graph, dlg_obj, dlg_node, 'speakerField', cache, max_depth=3)
                or _read_ref_or_child_text(graph, dlg_obj, dlg_node, 'nameField', cache, max_depth=3)
            )
            if speaker:
                section_label = speaker
            subtitle = _read_ref_or_child_text(graph, dlg_obj, dlg_node, 'subtitleField', cache, max_depth=3)
            if subtitle and all(subtitle.lower() not in t.lower() for t in texts):
                description = _merge_desc(description, (subtitle,))

    return section_label, texts, description
