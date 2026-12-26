"""Scaleform TextInput / TextField focus detection and live-editing context reader."""
from __future__ import annotations

from elite_access.native_client import NativeReadError
from native.menu_discovery import DiscoveryPacket
from native.menu_watch_probe import PacketAnchorChanged
from native.scaleform._i18n import _pick, _t
from native.scaleform.dom import (
    _find_ancestor,
    _read_node_first_text,
    _read_ref_or_child_node,
    _read_ref_or_child_text,
    _read_text_ref,
    _safe_from_display,
)
from native.scaleform.focus_format import _clean_text_token
from native.scaleform.labels import _short_class_name
from native.scaleform.memory import (
    _cached_class_name,
    _read_field_fast,
    _read_fields_fast,
    _read_reference_fast,
    _read_string_field_fast,
)
from native.scaleform.models import UIReadAborted, UISessionCache
from native.scaleform.screens._batch import (
    _read_refs_or_child_texts_batch,
    _read_string_fields_fast,
)


_TEXT_INPUT_NODE_NAMES = frozenset({
    'searchfield',
    'shipnameinput',
    'shipidinput',
    'commandernameinput',
    'nameinput',
    'textinput',
    'inputfield',
    'idinput',
    'textentry',
})


def _is_text_input_control(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    cls: str | None,
    cache: UISessionCache | None,
) -> bool:
    """Return True iff the focused Scaleform control is an editable text-input widget."""
    short_cls = _short_class_name(cls)
    low_cls = short_cls.lower()
    if 'inputfield' in low_cls or 'textentry' in low_cls or 'textinput' in low_cls:
        return True
    low_name = (node.get('name') or '').strip().lower()
    if low_name in _TEXT_INPUT_NODE_NAMES:
        return True
    if obj is not None:
        if short_cls == 'TextArea':
            tv = _read_fields_fast(graph, obj, (('_editable', 'boolean'), ('_editing', 'boolean')), cache)
            if tv.get('_editable') is True or tv.get('_editing') is True:
                return True
            return False
        if _read_field_fast(graph, obj, '_editing', 'boolean', cache) is True:
            return True
    return False


# Pure layout pieces skipped when looking back for a field's label.
_LABEL_SCAN_SKIP_CLASSES = frozenset({'Spacer', 'HRule', 'VRule', 'Rule', 'Image', 'Asset'})
_LABEL_SCAN_TEXT_CLASSES = frozenset({'Label', 'TextArea'})
_WARNING_NAME_TOKENS = ('error', 'warning', 'invalid', 'fail', 'alert')
_LIMIT_NAME_TOKENS = ('remain', 'charlimit', 'maxchar')


def _preceding_sibling_label(
    graph: DiscoveryPacket,
    node: dict,
    parent: dict,
    cache: UISessionCache | None,
    *,
    excluded_texts: frozenset[str] = frozenset(),
) -> str | None:
    """Name an unlabelled input from the nearest static text before it in the same container.

    Walks earlier siblings in display order (nearest first), skipping spacers, pure layout,
    and warning/error/limit siblings, and takes the first Label / TextArea (or bare text) with
    text not already collected as a warning or limit. Stops at any other control, so a field
    never borrows the label of the control before it.
    """
    if parent['address'] == node['address']:
        return None

    def _kids(cur: dict) -> list[dict]:
        if cur.get('kind') != 'container':
            return []
        try:
            return list(graph.menu.children(cur)[:32])
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return []

    def _index_of(kids: list[dict]) -> int | None:
        return next((i for i, s in enumerate(kids) if s['address'] == node['address']), None)

    # The walk can jump via _mostRecentlyFocusedChild past an unnamed holder clip, so the last
    # ancestor may be the field's grandparent: look one level down for the direct parent.
    sibs = _kids(parent)
    idx = _index_of(sibs)
    if idx is None:
        for holder in sibs:
            if holder.get('own_visible') is False or holder['address'] == node['address']:
                continue
            h_kids = _kids(holder)
            idx = _index_of(h_kids)
            if idx is not None:
                sibs = h_kids
                break
    if idx is None:
        return None
    for sib in reversed(sibs[:idx]):
        if sib.get('own_visible') is False:
            continue
        sib_low = (sib.get('name') or '').strip().lower()
        if any(k in sib_low for k in _WARNING_NAME_TOKENS) or any(k in sib_low for k in _LIMIT_NAME_TOKENS):
            continue
        if sib.get('kind') == 'text':
            try:
                tok = _clean_text_token(graph.menu.text(sib))
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                tok = None
            if tok and tok not in excluded_texts:
                return tok
            continue
        sib_obj = _safe_from_display(graph, sib)
        if sib_obj is None:
            continue  # plain display clip with no AS3 component: layout only
        try:
            sib_cls = _short_class_name(_cached_class_name(graph, sib_obj, cache))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except Exception:
            return None
        if sib_cls in _LABEL_SCAN_SKIP_CLASSES:
            continue
        if sib_cls in _LABEL_SCAN_TEXT_CLASSES:
            if sib_cls == 'TextArea' and _read_field_fast(graph, sib_obj, '_editable', 'boolean', cache) is True:
                return None  # an editable text area is another input
            tok = _read_node_first_text(graph, sib, max_nodes=12)
            if tok and tok not in excluded_texts:
                return tok
            continue
        return None  # any other control ends the search
    return None


def _extract_text_input_context(
    graph: DiscoveryPacket,
    node: dict,
    obj: dict | None,
    cls: str | None,
    ancestors: tuple[tuple[dict, str | None], ...],
    cache: UISessionCache | None,
    *,
    root_class: str | None = None,
) -> tuple[tuple[str, ...], str | None, str, bool]:
    """Extract prompt, live typed value (or empty), password mask, warnings, and active editing state.

    Handles core.components::InputField (and subclasses PixelLimitInputfield / PixelLimitInputField /
    SquadronsInputField / SquadronDetailsInputField / SearchInputField), SettingsItemInputField,
    components::TextEntry, and editable core.components::TextArea.
    """
    short_cls = _short_class_name(cls)
    node_name = node.get('name') or ''

    # If focus rests on the SettingsItemInputField wrapper, resolve its nested inputField too.
    target_node = node
    target_obj = obj
    if short_cls == 'SettingsItemInputField':
        in_obj, in_node = _read_ref_or_child_node(graph, obj, node, 'inputField', cache, max_depth=2)
        if in_node is not None:
            target_node = in_node
            target_obj = in_obj

    # 1. Password mode, active editing mode (_editing / _skin._inSoftKeyboardMode), & placeholder/limit flags.
    is_password = False
    is_editing = False
    slot_default: str | None = None
    limit_reached = False
    if target_obj is not None:
        tfv = _read_fields_fast(
            graph, target_obj,
            (('_displayAsPassword', 'boolean'), ('_limitReached', 'boolean'), ('_editing', 'boolean')),
            cache,
        )
        if tfv.get('_displayAsPassword') is True:
            is_password = True
        if tfv.get('_limitReached') is True:
            limit_reached = True
        if tfv.get('_editing') is True:
            is_editing = True
        slot_default = _clean_text_token(_read_string_field_fast(graph, target_obj, '_defaultText', cache))
        if not is_editing:
            skin_obj = _read_reference_fast(graph, target_obj, '_skin', cache)
            if skin_obj is not None and _read_field_fast(graph, skin_obj, '_inSoftKeyboardMode', 'boolean', cache) is True:
                is_editing = True
    if not is_editing and obj is not None and obj is not target_obj:
        if _read_field_fast(graph, obj, '_editing', 'boolean', cache) is True:
            is_editing = True
    if not is_editing and root_class == 'MapUIApp':
        gns_anc = _find_ancestor(ancestors, classes=('GMNameSearchComponent',), names=('gmNameSearchComponent',))
        if gns_anc is not None:
            gns_obj = _safe_from_display(graph, gns_anc[0])
            if gns_obj is not None:
                gns_flags = _read_fields_fast(
                    graph, gns_obj, (('_inInput', 'boolean'), ('_inKeyboardMode', 'boolean')), cache,
                )
                if gns_flags.get('_inInput') is True or gns_flags.get('_inKeyboardMode') is True:
                    is_editing = True
        if not is_editing:
            bm_anc = _find_ancestor(
                ancestors,
                classes=('BookmarkAddPopup', 'BookmarkManagementPopup', 'ColonisationManagementPopup'),
                names=('addPopup', 'bookmarkMangementPopup', 'bookmarkManagementPopup', 'colonisationManagementPopup'),
            )
            if bm_anc is not None:
                bm_obj = _safe_from_display(graph, bm_anc[0])
                if bm_obj is not None and _read_field_fast(graph, bm_obj, '_inKeyboardMode', 'boolean', cache) is True:
                    is_editing = True

    settings_item = _find_ancestor(ancestors, classes=('SettingsItemInputField',))
    if settings_item is None and short_cls == 'SettingsItemInputField':
        settings_item = (node, cls)
    si_obj: dict | None = None
    if settings_item is not None:
        si_obj = _safe_from_display(graph, settings_item[0])
        if si_obj is not None:
            if _read_field_fast(graph, si_obj, '_displayAsPassword', 'boolean', cache) is True:
                is_password = True
            si_strs = _read_string_fields_fast(
                graph, si_obj, ('_defaultText', '_labelText', '_settingDescription'), cache,
            )
            if not slot_default:
                slot_default = _clean_text_token(si_strs['_defaultText'])
        else:
            si_strs = {}
    else:
        si_strs = {}

    # 2. Walk the text input's own display subtree, separating live textField from placeholder/warnings/limits.
    typed_direct: str | None = None
    typed_fallback: str | None = None
    placeholder_visible: str | None = None
    warning_texts: list[str] = []
    limit_texts: list[str] = []

    if target_obj is not None:
        t_txts = _read_refs_or_child_texts_batch(
            graph, target_obj, None,
            ('textField', '_inputField', 'warningMessage', 'maxCharTextField', 'charLimit'),
            cache,
        )
        typed_direct = t_txts['textField'] if t_txts['textField'] is not None else t_txts['_inputField']
        w_txt = t_txts['warningMessage']
        if w_txt and w_txt not in warning_texts:
            warning_texts.append(w_txt)
        for lfld in ('maxCharTextField', 'charLimit'):
            l_txt = t_txts[lfld]
            if l_txt and l_txt not in limit_texts:
                limit_texts.append(l_txt)

    queue = [target_node]
    visited: set[int] = set()
    while queue and len(visited) < 48:
        cur = queue.pop(0)
        caddr = cur['address']
        if caddr in visited or cur.get('own_visible') is False:
            continue
        visited.add(caddr)
        cname = cur.get('name') or ''
        low_cn = cname.lower()
        if cur.get('kind') == 'text':
            try:
                raw_txt = graph.menu.text(cur)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                raw_txt = None
            tok = _clean_text_token(raw_txt)
            if not tok:
                continue
            if low_cn in ('defaulttext', 'defaulttextfield', 'placeholder'):
                if placeholder_visible is None:
                    placeholder_visible = tok
            elif 'warning' in low_cn or 'error' in low_cn:
                if tok not in warning_texts:
                    warning_texts.append(tok)
            elif any(k in low_cn for k in ('maxchar', 'charlimit', 'remain')):
                if tok not in limit_texts:
                    limit_texts.append(tok)
            elif low_cn in ('textfield', '_inputfield', 'inputfield'):
                if typed_direct is None:
                    typed_direct = tok
            else:
                if typed_fallback is None:
                    typed_fallback = tok
        elif cur.get('kind') == 'container':
            if low_cn in ('background', 'hitbox', 'icon', 'iconasset', 'vscrollbar', 'hscrollbar'):
                continue
            try:
                for ch in graph.menu.children(cur)[:24]:
                    if ch['address'] not in visited:
                        queue.append(ch)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                pass

    raw_typed = typed_direct if typed_direct is not None else typed_fallback
    if raw_typed is None and target_obj is not None:
        raw_typed = _clean_text_token(_read_string_field_fast(graph, target_obj, '_text', cache))

    placeholder = placeholder_visible or slot_default
    # If the field only contains its visible placeholder text, treat actual user input as empty.
    if raw_typed and placeholder and raw_typed == placeholder and (
        typed_direct is None or placeholder_visible is not None
    ):
        raw_typed = ''

    typed_value = raw_typed or ''
    if is_password and typed_value:
        spoken_value = _t('비밀번호 {}자 입력됨', 'Password, {} characters', len(typed_value))
    else:
        spoken_value = typed_value

    if limit_reached and not warning_texts:
        warning_texts.append(_pick('최대 길이 도달', 'Character limit reached'))

    # 3. Enclosing prompt / label and sibling validation warnings or character-limit notices.
    prompt: str | None = None
    desc_parts: list[str] = []

    if settings_item is not None:
        si_node, _ = settings_item
        si_txts = _read_refs_or_child_texts_batch(
            graph, si_obj, si_node, ('label', 'remaingCharacters'), cache, max_depth=2,
        )
        prompt = si_txts['label']
        if not prompt and si_obj is not None:
            prompt = _clean_text_token(si_strs.get('_labelText'))
        rem = si_txts['remaingCharacters']
        if rem and rem not in limit_texts:
            limit_texts.append(rem)
        if si_obj is not None:
            sdesc = _clean_text_token(si_strs.get('_settingDescription'))
            if sdesc:
                desc_parts.append(sdesc)

    cn = _find_ancestor(ancestors, classes=('ChangeNamePopup',), names=('changeNamePopup',))
    if cn is not None:
        cn_node, _ = cn
        cn_obj = _safe_from_display(graph, cn_node)
        cn_flds: list[str] = ['header', 'description']
        if not prompt:
            if node_name == 'shipNameInput':
                cn_flds.append('nameLabel')
            elif node_name == 'shipIDInput':
                cn_flds.extend(('idLabel', 'carrierIDLabel'))
        cn_txts = _read_refs_or_child_texts_batch(graph, cn_obj, cn_node, cn_flds, cache, max_depth=2)
        if not prompt:
            if node_name == 'shipNameInput':
                prompt = cn_txts['nameLabel']
            elif node_name == 'shipIDInput':
                prompt = cn_txts['idLabel'] or cn_txts['carrierIDLabel']
        for cfld in ('header', 'description'):
            ct = cn_txts[cfld]
            if ct and ct not in desc_parts:
                desc_parts.append(ct)

    # Generic sibling scan on immediate parent (and one wrapper above) for prompt/error/limit labels.
    if ancestors:
        anc_addrs = {a[0]['address'] for a in ancestors} | {node['address'], target_node['address']}
        for anc_node, anc_cls in reversed(ancestors[-2:]):
            if anc_node.get('kind') != 'container':
                continue
            if _short_class_name(anc_cls) == 'ChangeNamePopup':
                continue
            try:
                sibs = graph.menu.children(anc_node)
            except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                raise
            except Exception:
                sibs = ()
            for sib in sibs[:24]:
                if sib['address'] in anc_addrs or sib.get('own_visible') is False:
                    continue
                sname = (sib.get('name') or '').strip()
                low_s = sname.lower()
                if any(k in low_s for k in _WARNING_NAME_TOKENS):
                    wt = _read_node_first_text(graph, sib, max_nodes=12)
                    if wt and wt not in warning_texts:
                        warning_texts.append(wt)
                    continue
                if any(k in low_s for k in _LIMIT_NAME_TOKENS):
                    lt = _read_node_first_text(graph, sib, max_nodes=8)
                    if lt and lt not in limit_texts:
                        limit_texts.append(lt)
                    continue
                if not prompt and any(k in low_s for k in ('label', 'title', 'heading', 'header', 'prompt')):
                    if any(k in low_s for k in ('back', 'cancel', 'confirm', 'next', 'button', 'btn', 'accept', 'ok')):
                        continue
                    sib_obj = _safe_from_display(graph, sib)
                    if sib_obj:
                        try:
                            sib_cls = _short_class_name(_cached_class_name(graph, sib_obj, cache))
                        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
                            raise
                        except Exception:
                            sib_cls = ''
                    else:
                        sib_cls = ''
                    if 'Button' in sib_cls or 'Btn' in sib_cls or 'InputField' in sib_cls:
                        continue
                    pt = _read_node_first_text(graph, sib, max_nodes=12)
                    if pt:
                        prompt = pt

    # Unnamed label just before the field in the same container (e.g. New Commander
    # 'Ship Name' / 'Ship ID-Plate' Labels have no instance name, so the scan above misses them).
    if not prompt and ancestors:
        parent_node = next(
            (a_node for a_node, _a_cls in reversed(ancestors) if a_node['address'] != node['address']),
            None,
        )
        if parent_node is not None:
            prompt = _preceding_sibling_label(
                graph,
                node,
                parent_node,
                cache,
                excluded_texts=frozenset(warning_texts) | frozenset(limit_texts),
            )

    if not prompt and placeholder:
        prompt = placeholder

    # 4. Build concise texts & description.
    texts_out: list[str] = []
    if root_class == 'MapUIApp' and node_name == 'searchField' and not spoken_value and not prompt:
        texts_out.append(_pick('검색창 비어 있음', 'Search field empty'))
    else:
        if prompt and prompt != spoken_value:
            texts_out.append(prompt)
        if spoken_value:
            texts_out.append(spoken_value)
        else:
            texts_out.append(_pick('비어 있음', 'Empty'))

    for wt in warning_texts:
        if wt and wt not in texts_out:
            texts_out.append(wt)

    extra_desc: list[str] = []
    for lt in limit_texts:
        if lt and lt not in texts_out and lt not in extra_desc:
            extra_desc.append(lt)
    for dp in desc_parts:
        if dp and dp not in texts_out and dp not in extra_desc:
            extra_desc.append(dp)
    description = ', '.join(extra_desc) if extra_desc else None
    return tuple(texts_out), description, spoken_value, is_editing
