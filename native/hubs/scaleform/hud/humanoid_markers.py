"""Read-only Scaleform HumanoidMarkersApp proximity prompt and vendor nameplate reader."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import Limits, identity_key, number
from native.core.humanoid_models import OnFootInteractionPrompt
from native.hubs.scaleform.constants import BUILD_ID, is_scaleform_build_supported
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.watch_reads import ModuleWatchReads
from native.hubs.scaleform.dom import (
    _clean_hud_text,
    _collect_named_texts,
    _display_node_for_ref,
    _safe_from_display,
)
from native.hubs.scaleform.memory import (
    _cached_class_name,
    _read_field_fast,
    _read_reference_fast,
    _safe_short_class_name,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.resources import (
    _finish_packet,
    _read_registered_resources_fast,
    _read_resource_chain_fast,
    _resolve_game_arg,
    _sort_resources_for_classes,
)
from native.hubs.scaleform.scheduler_discovery import read_ui_scheduler_components

_HUMANOID_MARKERS_APP_CLASSES = frozenset({'HumanoidMarkersApp'})
_OUT_OF_RANGE_MARKERS = (
    'too far', 'out of range', 'blocked', 'unavailable', 'please wait', 'in use', 'busy',
)


@dataclass(frozen=True)
class OnFootInteractionMarkerPrompt(OnFootInteractionPrompt):
    """Multi-candidate ``OnFootInteractionPrompt`` preserving backward-compatible primary fields."""

    candidates: tuple[OnFootInteractionPrompt, ...] = ()


def _extract_interaction_marker(
    graph: DiscoveryPacket,
    marker_node: dict,
    marker_obj: dict | None,
    short_cls: str,
    cache: UISessionCache | None,
) -> tuple[str, str, str, bool]:
    """Extract ``(object_name, action_text, binding_text, in_interact_range)`` from one marker."""
    named = _collect_named_texts(graph, marker_node, max_nodes=36)
    object_name = ''
    action_text = ''
    binding_text = ''
    for fname, raw in named:
        cleaned = _clean_hud_text(raw)
        if not cleaned:
            continue
        low_f = (fname or '').lower()
        if low_f == 'objectname' and not object_name:
            object_name = cleaned
        elif low_f == 'objectstate' and not action_text:
            action_text = cleaned
        elif cleaned.startswith('[') and cleaned.endswith(']') and len(cleaned) <= 16 and not binding_text:
            binding_text = cleaned
        elif low_f in ('text', 'action', 'actiontext', 'label') and not action_text:
            action_text = cleaned
        elif not object_name:
            object_name = cleaned
        elif not action_text:
            action_text = cleaned

    act_low = action_text.strip().lower()
    explicitly_out_of_range = bool(act_low and any(tok in act_low for tok in _OUT_OF_RANGE_MARKERS))
    in_range = bool(binding_text or (object_name and action_text and not explicitly_out_of_range))
    if marker_obj is not None and short_cls == 'InteractionMarker':
        raw_in_range = _read_field_fast(graph, marker_obj, '_wasInInteractRange', 'boolean', cache)
        if isinstance(raw_in_range, bool):
            in_range = (raw_in_range or bool(binding_text)) and not (explicitly_out_of_range and not binding_text)

    return object_name, action_text, binding_text, in_range


def _extract_character_marker(
    graph: DiscoveryPacket,
    marker_node: dict,
) -> tuple[str, str, str]:
    """Extract ``(name, role_or_action, binding_text)`` from ``CharacterInfoVendor`` / ``CharacterInfo``."""
    named = _collect_named_texts(graph, marker_node, max_nodes=36)
    vname = ''
    vclass = ''
    binding_text = ''
    for fname, raw in named:
        cleaned = _clean_hud_text(raw)
        if not cleaned:
            continue
        low_f = (fname or '').lower()
        if low_f == 'namefield' and not vname:
            vname = cleaned
        elif low_f == 'classfield' and not vclass:
            vclass = cleaned
        elif cleaned.startswith('[') and cleaned.endswith(']') and 2 <= len(cleaned) <= 16 and not binding_text:
            binding_text = cleaned
    return vname, vclass, binding_text


def _extract_vendor_marker(
    graph: DiscoveryPacket,
    marker_node: dict,
) -> tuple[str, str]:
    """Extract ``(vendor_name, vendor_class)`` from a ``CharacterInfoVendor`` node."""
    vname, vclass, _bind = _extract_character_marker(graph, marker_node)
    return vname, vclass


def extract_humanoid_markers_from_root(
    graph: DiscoveryPacket,
    root: dict,
    cache: UISessionCache | None = None,
) -> OnFootInteractionPrompt | None:
    """Extract active interaction prompts and visible vendor cards from ``HumanoidMarkersApp``."""
    if root.get('own_visible') is False:
        return None

    object_name = ''
    action_text = ''
    binding_text = ''
    in_range = False
    vendor_name = ''
    vendor_class = ''
    from_character_marker = False
    candidates: list[OnFootInteractionPrompt] = []

    # 1. _largeIndicators -> InteractionMarker / ToolInteractionMarker / CharacterInfo
    large_ref = _read_reference_fast(graph, root, '_largeIndicators', cache)
    large_node = _display_node_for_ref(graph, large_ref) if (large_ref is not None and large_ref.get('own_visible') is not False) else None
    if large_node is not None:
        try:
            children = graph.menu.children(large_node)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            children = ()
        for ch in children[:24]:
            if ch.get('own_visible') is False:
                continue
            cobj = _safe_from_display(graph, ch)
            ccls = _safe_short_class_name(graph, cobj, cache) if cobj is not None else ''
            if ccls in ('InteractionMarker', 'ToolInteractionMarker') or not ccls:
                obj_nm, act_txt, bind_txt, rng = _extract_interaction_marker(graph, ch, cobj, ccls, cache)
                if obj_nm or act_txt or bind_txt:
                    if rng:
                        candidates.append(OnFootInteractionPrompt(
                            object_name=obj_nm,
                            action_text=act_txt,
                            binding_text=bind_txt,
                            in_interact_range=True,
                            from_character_marker=False,
                        ))
                    if rng or not in_range:
                        if not (in_range and (obj_nm or '').strip().lower() == 'seat'):
                            object_name, action_text, binding_text, in_range = obj_nm, act_txt, bind_txt, rng
                            from_character_marker = False
            elif ccls == 'CharacterInfo':
                cname, cact, cbind = _extract_character_marker(graph, ch)
                act_low = cact.strip().lower()
                if cbind and not (act_low and any(tok in act_low for tok in _OUT_OF_RANGE_MARKERS)):
                    cand = OnFootInteractionPrompt(
                        object_name=cname,
                        action_text=cact,
                        binding_text=cbind,
                        in_interact_range=True,
                        from_character_marker=True,
                    )
                    candidates.append(cand)
                    if not in_range:
                        object_name, action_text, binding_text, in_range = cname, cact, cbind, True
                        from_character_marker = True

    # 2. _mediumIndicators -> CharacterInfoVendor / CharacterInfoSmall
    # Collect ALL visible active [E] candidates without early break so a stale earlier
    # RTT-atlas vendor tile never hides an active facing vendor.
    med_ref = _read_reference_fast(graph, root, '_mediumIndicators', cache)
    med_node = _display_node_for_ref(graph, med_ref) if (med_ref is not None and med_ref.get('own_visible') is not False) else None
    if med_node is not None:
        try:
            mchildren = graph.menu.children(med_node)
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            mchildren = ()
        obj_low = object_name.strip().lower()
        for ch in mchildren[:24]:
            if ch.get('own_visible') is False:
                continue
            cobj = _safe_from_display(graph, ch)
            ccls = _safe_short_class_name(graph, cobj, cache) if cobj is not None else ''
            if ccls in ('CharacterInfoVendor', 'CharacterInfoSmall'):
                vnm, vcls, bind_txt = _extract_character_marker(graph, ch)
                act_low = vcls.strip().lower()
                if bind_txt and not (act_low and any(tok in act_low for tok in _OUT_OF_RANGE_MARKERS)):
                    cand_vname = vnm if ccls == 'CharacterInfoVendor' else ''
                    candidates.append(OnFootInteractionPrompt(
                        object_name=vnm,
                        action_text=vcls,
                        binding_text=bind_txt,
                        in_interact_range=True,
                        vendor_name=cand_vname,
                        vendor_class='',
                        from_character_marker=True,
                    ))
                    if not in_range:
                        object_name, action_text, binding_text, in_range = vnm, vcls, bind_txt, True
                        from_character_marker = True
                        if ccls == 'CharacterInfoVendor':
                            vendor_name = vnm
                            vendor_class = ''
                    continue
                if ccls != 'CharacterInfoVendor' or not (vnm or vcls):
                    continue
                if obj_low:
                    vnm_low = vnm.strip().lower()
                    if vnm_low and (vnm_low == obj_low or vnm_low in obj_low or obj_low in vnm_low):
                        vendor_name, vendor_class = vnm, vcls
                elif not vendor_name and not vendor_class:
                    vendor_name, vendor_class = vnm, vcls

    if candidates:
        # Prefer non-'seat' active candidate for primary fields while preserving all candidates
        non_seat = [c for c in candidates if (c.object_name or '').strip().lower() != 'seat']
        primary = non_seat[0] if non_seat else candidates[0]
        p_vname = primary.vendor_name or (vendor_name if not primary.from_character_marker else '')
        p_vcls = primary.vendor_class or (vendor_class if not primary.from_character_marker else '')
        return OnFootInteractionMarkerPrompt(
            object_name=primary.object_name,
            action_text=primary.action_text,
            binding_text=primary.binding_text,
            in_interact_range=primary.in_interact_range,
            vendor_name=p_vname,
            vendor_class=p_vcls,
            from_character_marker=primary.from_character_marker,
            candidates=tuple(candidates),
        )

    prompt = OnFootInteractionPrompt(
        object_name=object_name,
        action_text=action_text,
        binding_text=binding_text,
        in_interact_range=in_range,
        vendor_name=vendor_name,
        vendor_class=vendor_class,
        from_character_marker=from_character_marker,
    )
    return prompt if (not prompt.is_empty or vendor_name or vendor_class) else OnFootInteractionPrompt()


def read_humanoid_markers_hud(
    session: Any,
    game: dict[str, Any] | None = None,
    *,
    limits: Limits | None = None,
    cache: UISessionCache | None = None,
) -> OnFootInteractionPrompt | None:
    """Read live proximity interaction markers from ``HumanoidMarkersApp`` in one fast packet."""
    game = _resolve_game_arg(session, game)
    build_id = getattr(session, 'build_id', None)
    if not is_scaleform_build_supported(build_id) or getattr(session, 'closed', False):
        return None
    if getattr(session, 'packet_id', None) is not None:
        return None
    if identity_key(session.game) != identity_key(game):
        return None
    if limits is None:
        limits = Limits(max_requests=2200, max_seconds=1.5, max_nodes=256, max_depth=16, max_children=256)

    if cache is not None and cache.module_base != session.module_base:
        cache.clear(session.module_base)

    io = ModuleWatchReads(session, limits, emit=None)
    io.pending_late_texts = []
    io.pending_text_validators = []
    if getattr(session, 'supports_fast_packet', False):
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000), fast=True)
    else:
        session.begin(limits.max_requests, math.ceil(limits.max_seconds * 1000))

    result: OnFootInteractionPrompt | None = None
    found = False
    packet_end = None
    failed = False

    try:
        registry = read_ui_scheduler_components(
            io.read, io.module_read, build_id=build_id, module_base=session.module_base,
            recheck=False,
        )
        seen: set[int] = set()
        for comp in registry['components']:
            if found:
                break
            group = _read_registered_resources_fast(io, session.module_base, comp)
            if not group['settled']:
                continue
            mgr = number(group['manager'])
            for row in _sort_resources_for_classes(group['resources'], cache, _HUMANOID_MARKERS_APP_CLASSES):
                res = number(row['resource'])
                if res in seen:
                    continue
                seen.add(res)
                graph = DiscoveryPacket(io, session.module_base)
                try:
                    chain = _read_resource_chain_fast(io, session.module_base, res, number(row['node']) + 16, mgr)
                    root_addr = number(chain['root'])
                    holder_addr = number(chain['holder']) if 'holder' in chain else None
                    if cache is not None:
                        prev_root = cache.resource_roots.get(res)
                        prev_holder = cache.resource_holders.get(res)
                        if ((prev_root is not None and prev_root != root_addr)
                                or (prev_holder is not None and holder_addr is not None and prev_holder != holder_addr)):
                            cache.invalidate_resource(res, clear_traits=True)
                        cached_cls = cache.get_resource_class(res, root_addr, holder_addr=holder_addr)
                        if cached_cls is not None and cached_cls not in _HUMANOID_MARKERS_APP_CLASSES:
                            continue
                    root = graph.from_display(root_addr, number(chain['root_owner_slot']))
                    cls = _cached_class_name(graph, root, cache)
                    if cache is not None:
                        cache.set_resource_class(res, cls, root_addr, holder_addr=holder_addr)
                except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                    raise
                except Exception:
                    continue
                if cls == 'HumanoidMarkersApp':
                    found = True
                    result = extract_humanoid_markers_from_root(graph, root, cache)
                    break
    except BaseException:
        failed = True
        raise
    finally:
        packet_end = _finish_packet(session, discard_only=failed)

    if (not isinstance(packet_end, dict)
            or packet_end.get('validated') is not True
            or packet_end.get('identity_and_file_verified_at_end') is not True
            or not found):
        return None
    return result
