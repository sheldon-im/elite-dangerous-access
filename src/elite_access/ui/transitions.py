"""UIProvider submenu transition filters, message publishing, and wait helpers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import time
from types import SimpleNamespace

from native.hubs.ui_root import is_mission_board_wait_snapshot

from ..protocol import SpeechLease, SpeechMessage
from .collector_loader import _root_hub_mod


_NAV_DISTANCE_TOKEN_RE = re.compile(
    r'(?:<\s*)?\d[\d,]*(?:\.\d+)?\s*(?:m|km|Mm|Ls|kLs|Ly)\b',
    re.IGNORECASE,
)


class TransitionsMixin:
    @staticmethod
    def _needs_submenu_transition_confirm(prev_obs, snapshot) -> bool:
        """True when MainMenuApp HMenuGlowButton jumps to disjoint text at the same focused_index.

        During Options <-> Controls submenu teardown, Scaleform removes HMenu renderers from
        index 0 onward, briefly leaving the last button (e.g. 'Clear save' or 'SRV controls')
        focused at index 0 before the destination submenu mounts. Normal Left/Right arrowing
        always changes focused_index and therefore incurs zero confirmation delay.
        """
        if prev_obs is None or snapshot is None:
            return False
        if (getattr(prev_obs, 'root_class', None) != 'MainMenuApp'
                or getattr(snapshot, 'root_class', None) != 'MainMenuApp'):
            return False
        if (getattr(snapshot, 'control_name', None) is None
                and getattr(snapshot, 'control_class', None) == 'MainMenuApp'
                and getattr(prev_obs, 'control_class', None) != 'MainMenuApp'):
            return True
        prev_cls = (getattr(prev_obs, 'control_class', None) or '').rsplit('::', 1)[-1]
        cur_cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1]
        if prev_cls != 'HMenuGlowButton' or cur_cls != 'HMenuGlowButton':
            return False
        prev_idx = getattr(prev_obs, 'focused_index', None)
        cur_idx = getattr(snapshot, 'focused_index', None)
        if type(prev_idx) is not int or prev_idx < 0 or prev_idx != cur_idx:
            return False
        prev_texts = {
            t.strip().casefold()
            for t in (getattr(prev_obs, 'texts', ()) or ())
            if isinstance(t, str) and t.strip()
        }
        cur_texts = {
            t.strip().casefold()
            for t in (getattr(snapshot, 'texts', ()) or ())
            if isinstance(t, str) and t.strip()
        }
        if not prev_texts or not cur_texts:
            return False
        return prev_texts.isdisjoint(cur_texts)

    @staticmethod
    def _is_transient_index_drop(prev_obs, snapshot) -> bool:
        """True when snapshot is identical to prev_obs except focused_index briefly dropped to None."""
        if prev_obs is None or snapshot is None:
            return False
        if (getattr(snapshot, 'focused_index', None) is not None
                or getattr(prev_obs, 'focused_index', None) is None):
            return False
        for attr in (
            'screen_kind', 'root_class', 'section_name', 'popup_label',
            'control_name', 'control_class', 'texts', 'description',
            'slot_id', 'enabled', 'toggled', 'expanded',
            'is_text_input', 'input_value', 'is_editing', 'is_wait_state',
            'companion_texts', 'focus_locked',
        ):
            if getattr(prev_obs, attr, None) != getattr(snapshot, attr, None):
                return False
        return True

    @staticmethod
    def _is_description_only_refresh(prev_obs, snapshot) -> bool:
        """True when only ``description`` changed on the exact same focused control/slot."""
        if prev_obs is None or snapshot is None:
            return False
        if getattr(prev_obs, 'description', None) == getattr(snapshot, 'description', None):
            return False
        for attr in (
            'screen_kind', 'root_class', 'screen_label', 'section_name', 'section_label',
            'popup_label', 'control_name', 'control_class', 'texts', 'focused_index',
            'slot_id', 'enabled', 'toggled', 'expanded',
            'is_text_input', 'input_value', 'is_editing', 'is_wait_state',
            'companion_texts', 'focus_locked',
        ):
            if getattr(prev_obs, attr, None) != getattr(snapshot, attr, None):
                return False
        return True

    @staticmethod
    def _is_wait_state_only_refresh(prev_obs, snapshot) -> bool:
        """True when only ``is_wait_state`` toggled on the exact same focused snapshot."""
        if prev_obs is None or snapshot is None:
            return False
        if bool(getattr(prev_obs, 'is_wait_state', False)) == bool(getattr(snapshot, 'is_wait_state', False)):
            return False
        for attr in (
            'screen_kind', 'root_class', 'screen_label', 'section_name', 'section_label',
            'popup_label', 'control_name', 'control_class', 'texts', 'description',
            'focused_index', 'slot_id', 'enabled', 'toggled', 'expanded',
            'is_text_input', 'input_value', 'is_editing', 'companion_texts', 'focus_locked',
        ):
            if getattr(prev_obs, attr, None) != getattr(snapshot, attr, None):
                return False
        return True

    @staticmethod
    def _is_nav_distance_only_refresh(prev_obs, snapshot) -> bool:
        """True when only live distance tokens changed on the same cockpit Navigation row."""
        if prev_obs is None or snapshot is None:
            return False
        if getattr(snapshot, 'root_class', None) not in ('CockpitExternalPanelApp', 'CockpitLeftPanelApp'):
            return False
        if getattr(snapshot, 'popup_label', None) is not None:
            return False
        sec_name = getattr(snapshot, 'section_name', None)
        sec_label = getattr(snapshot, 'section_label', None)
        ctl_cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1]
        is_explicit_nav_section = sec_name in ('LocationPanelNew', 'locationPanel')
        is_dynamic_nav_row = (
            (sec_name is None or (isinstance(sec_name, str) and sec_name.startswith('instance')))
            and (sec_label in ('Navigation', '내비게이션') or ctl_cls == 'LocationRow')
        )
        if not (is_explicit_nav_section or is_dynamic_nav_row):
            return False
        for attr in (
            'screen_kind', 'root_class', 'screen_label', 'section_name', 'section_label',
            'popup_label', 'control_name', 'control_class', 'focused_index',
            'slot_id', 'enabled', 'toggled', 'expanded',
            'is_text_input', 'input_value', 'is_editing', 'description',
        ):
            if getattr(prev_obs, attr, None) != getattr(snapshot, attr, None):
                return False
        prev_texts = getattr(prev_obs, 'texts', None)
        cur_texts = getattr(snapshot, 'texts', None)
        if not prev_texts or not cur_texts or len(prev_texts) != len(cur_texts):
            return False
        if prev_texts == cur_texts:
            return False
        if not all(isinstance(t, str) for t in prev_texts) or not all(isinstance(t, str) for t in cur_texts):
            return False
        norm_prev = tuple(
            re.sub(r'\s+', ' ', _NAV_DISTANCE_TOKEN_RE.sub('', t)).strip()
            for t in prev_texts
        )
        norm_cur = tuple(
            re.sub(r'\s+', ' ', _NAV_DISTANCE_TOKEN_RE.sub('', t)).strip()
            for t in cur_texts
        )
        return bool(any(norm_prev) and norm_prev == norm_cur)

    @staticmethod
    def _list_row_key(snapshot) -> tuple | None:
        """A list row without its number and live distance, or None for a control without a number."""
        if snapshot is None or type(getattr(snapshot, 'focused_index', None)) is not int:
            return None
        texts = tuple(
            _NAV_DISTANCE_TOKEN_RE.sub('', t).strip()
            for t in (getattr(snapshot, 'texts', ()) or ()) if isinstance(t, str)
        )
        if not any(texts):
            return None
        return tuple(getattr(snapshot, attr, None) for attr in (
            'root_class', 'section_name', 'popup_label', 'control_class')) + (texts,)

    @classmethod
    def _needs_list_row_settle(cls, last_row, snapshot) -> bool:
        """True when the number of a list row moved on but its text is still that of the row before.

        The game updates the number first and the focused row a moment later. Rows that really share a
        name look the same, so this only asks for another look, not for silence.
        """
        key = cls._list_row_key(snapshot)
        return (key is not None and key == cls._list_row_key(last_row)
                and last_row.focused_index != snapshot.focused_index)

    @staticmethod
    def _needs_mission_category_settle(snapshot) -> bool:
        """True when Transactions MissionCategoryItem is mid-transition (title-only or mixed stale/new)."""
        if snapshot is None:
            return False
        cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1]
        if cls != 'MissionCategoryItem':
            return False
        texts = [
            t.strip() for t in (getattr(snapshot, 'texts', ()) or ())
            if isinstance(t, str) and t.strip()
        ]
        if len(texts) <= 1:
            return True
        has_count = any(t.isdigit() for t in texts[1:])
        has_empty_msg = any('no outstanding' in t.casefold() for t in texts[1:])
        return has_count and has_empty_msg

    @staticmethod
    def _needs_mission_board_entry_hydrate(prev_obs, snapshot) -> bool:
        """True when MissionBoardApp opens on the initial '0 /0' placeholder before server digest hydrates."""
        if snapshot is None:
            return False
        if getattr(snapshot, 'root_class', None) != 'MissionBoardApp':
            return False
        if prev_obs is not None and getattr(prev_obs, 'root_class', None) == 'MissionBoardApp':
            return False
        cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1]
        if cls != 'MissionCategoryButton':
            return False
        texts = [
            t.strip() for t in (getattr(snapshot, 'texts', ()) or ())
            if isinstance(t, str) and t.strip()
        ]
        return len(texts) >= 3 and '0' in texts[1:] and '/0' in texts[1:]

    @staticmethod
    def _is_map_bookmark_empty_transition(prev_obs, snapshot) -> bool:
        """True when transitioning onto a MapUIApp bookmark panel that may still show stale emptyState."""
        if prev_obs is None or snapshot is None:
            return False
        if getattr(snapshot, 'root_class', None) != 'MapUIApp' or getattr(snapshot, 'is_wait_state', False):
            return False
        if getattr(prev_obs, 'root_class', None) != 'MapUIApp':
            return False
        ctl_cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1]
        ctl_name = getattr(snapshot, 'control_name', None) or ''
        if ctl_cls not in ('BookmarkListPanelComponent', 'ViewStack') and ctl_name != 'panelsViewStack':
            return False
        if (
            getattr(prev_obs, 'control_name', None) == getattr(snapshot, 'control_name', None)
            and getattr(prev_obs, 'control_class', None) == getattr(snapshot, 'control_class', None)
            and getattr(prev_obs, 'section_label', None) == getattr(snapshot, 'section_label', None)
        ):
            return False
        meta = getattr(snapshot, 'map_focus_meta', None)
        if isinstance(meta, dict) and meta.get('subzone') != 'left_subpanel':
            return False
        texts = getattr(snapshot, 'texts', ()) or ()
        if not texts or not isinstance(texts[0], str):
            return False
        first = texts[0]
        if (
            first.startswith('북마크 ')
            or 'bookmark, press Down' in first
            or 'bookmarks, press Down' in first
        ):
            return False
        return True

    @classmethod
    def _needs_async_hydration_settle(cls, prev_obs, snapshot) -> float | None:
        """Return the largest bounded settle duration across invalidation, wait-state, and entry container gates."""
        if snapshot is None:
            return None
        wait_s: float | None = None
        root_cls = getattr(snapshot, 'root_class', None)
        ctl_cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1]
        if (root_cls in (
            'ShipShop2App',
            'StationContactApp',
            'Outfitting3App',
            'MissionBoardApp',
            'Squadrons2App',
        ) or getattr(snapshot, 'screen_kind', None) == 'generic_ui'):
            entered_root = prev_obs is None or getattr(prev_obs, 'root_class', None) != root_cls
            if entered_root:
                ctl_name = getattr(snapshot, 'control_name', None)
                is_unnamed = (
                    ctl_name is None
                    or (
                        isinstance(ctl_name, str)
                        and (
                            not ctl_name.strip()
                            or (
                                ctl_name.startswith('instance')
                                and len(ctl_name) > 8
                                and ctl_name[8:].isascii()
                                and ctl_name[8:].isdigit()
                            )
                        )
                    )
                )
                if is_unnamed and ctl_cls in ('VBox', 'HBox', 'Box', 'Canvas'):
                    wait_s = 0.35
        if (
            bool(getattr(snapshot, 'is_wait_state', False))
            and getattr(snapshot, 'screen_kind', None) != 'map_ui'
        ):
            has_texts = bool(getattr(snapshot, 'texts', ()) or ())
            if not has_texts or (
                root_cls != 'MissionBoardApp'
                and ctl_cls in ('VBox', 'HBox', 'Box', 'Canvas')
            ):
                wait_s = max(wait_s or 0.0, 0.35)
        if getattr(snapshot, 'root_settled', None) is False:
            wait_s = max(wait_s or 0.0, 0.12)
        if cls._is_map_bookmark_empty_transition(prev_obs, snapshot):
            wait_s = max(wait_s or 0.0, 0.25)
        return wait_s

    @staticmethod
    def _needs_outfitting_group_settle(prev_obs, snapshot) -> bool:
        """True when Outfitting3App ItemSlotGroupButton changed index before sibling tooltip caught up."""
        if prev_obs is None or snapshot is None:
            return False
        if (getattr(prev_obs, 'root_class', None) != 'Outfitting3App'
                or getattr(snapshot, 'root_class', None) != 'Outfitting3App'):
            return False
        prev_cls = (getattr(prev_obs, 'control_class', None) or '').rsplit('::', 1)[-1]
        cur_cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1]
        if prev_cls != 'ItemSlotGroupButton' or cur_cls != 'ItemSlotGroupButton':
            return False
        prev_idx = getattr(prev_obs, 'focused_index', None)
        cur_idx = getattr(snapshot, 'focused_index', None)
        if type(prev_idx) is not int or type(cur_idx) is not int or prev_idx == cur_idx:
            return False
        prev_texts = tuple(
            t.strip().casefold() for t in (getattr(prev_obs, 'texts', ()) or ())
            if isinstance(t, str) and t.strip()
        )
        cur_texts = tuple(
            t.strip().casefold() for t in (getattr(snapshot, 'texts', ()) or ())
            if isinstance(t, str) and t.strip()
        )
        return bool(prev_texts and prev_texts == cur_texts)

    @staticmethod
    def _needs_intra_screen_ui_root_refresh(
        snap_root_cls: str,
        snapshot,
        prev_obs,
        last_ui_root,
        *,
        elapsed_since_poll: float,
    ) -> bool:
        """True only when the focused control consumes dynamic per-focus UIRootHub fields."""
        ctl_cls = (getattr(snapshot, 'control_class', None) or '').rsplit('::', 1)[-1].casefold()
        ctl_nm = getattr(snapshot, 'control_name', None) or ''
        prev_pop = getattr(prev_obs, 'popup_label', None) if prev_obs is not None else None
        cur_pop = getattr(snapshot, 'popup_label', None)
        focus_changed = (
            prev_obs is None
            or getattr(prev_obs, 'signature', None) != getattr(snapshot, 'signature', None)
        )

        if snap_root_cls == 'Outfitting3App':
            outf_v = getattr(last_ui_root, 'outfitting', None)
            if outf_v is None or (not outf_v.ship_name and outf_v.credits_balance <= 0):
                return elapsed_since_poll >= 0.45
            if prev_pop is not None and cur_pop is None:
                return True
            if ctl_cls == 'itemslot':
                txts = getattr(snapshot, 'texts', ()) or ()
                if any(t in ('점유됨', 'Occupied') for t in txts) and elapsed_since_poll >= 2.0:
                    return True
                return False
            if ctl_cls == 'shopitem':
                return focus_changed and elapsed_since_poll >= 0.20
            return False

        if snap_root_cls == 'MissionBoardApp':
            cur_txts = [
                t.strip() for t in (getattr(snapshot, 'texts', ()) or ())
                if isinstance(t, str) and t.strip()
            ]
            cur_is_zero_placeholder = ('0' in cur_txts[1:] and '/0' in cur_txts[1:])
            cur_is_wait = is_mission_board_wait_snapshot(snapshot)
            if 'missioncategorybutton' in ctl_cls and not cur_is_zero_placeholder and not cur_is_wait:
                if (prev_obs is not None
                        and getattr(prev_obs, 'root_class', None) == 'MissionBoardApp'):
                    prev_txts = [
                        t.strip() for t in (getattr(prev_obs, 'texts', ()) or ())
                        if isinstance(t, str) and t.strip()
                    ]
                    prev_is_wait = is_mission_board_wait_snapshot(prev_obs)
                    if prev_is_wait or ('0' in prev_txts[1:] and '/0' in prev_txts[1:]):
                        return True
                mb_cached = getattr(last_ui_root, 'mission_board', None)
                mb_cats = getattr(mb_cached, 'categories', ()) or ()
                mb_unhydrated = (
                    mb_cached is None
                    or not mb_cats
                    or all(
                        (getattr(c, 'max_available', 0) == 0 and getattr(c, 'current_available', 0) == 0)
                        for c in mb_cats
                    )
                )
                if mb_unhydrated and elapsed_since_poll >= 0.25:
                    return True
            return False

        if snap_root_cls == 'MapUIApp':
            meta = getattr(snapshot, 'map_focus_meta', None)
            is_right_subpanel = (
                isinstance(meta, dict)
                and meta.get('zone') == 'right_panel'
                and meta.get('subzone') == 'right_subpanel'
            )
            if ctl_nm == 'map_selection' or is_right_subpanel:
                return focus_changed and elapsed_since_poll >= 0.60
            return False

        return False

    def _update_focus_flags_locked(self, snapshot) -> None:
        now_ti = bool(getattr(snapshot, 'is_text_input', False))
        now_mc = bool(
            not now_ti
            and getattr(snapshot, 'screen_kind', None) == 'map_ui'
            and getattr(snapshot, 'control_name', None) == 'map_selection'
        )
        prev_mc = bool(getattr(self, '_on_map_canvas', False))
        ti_changed = (now_ti != self._in_text_input) or (now_mc != prev_mc)
        self._in_text_input = now_ti
        self._on_map_canvas = now_mc
        if ti_changed:
            self.publication_ready.set()

    def _publish(self, snapshot, completed_ns: int, stamp, *, gui_focus_epoch: int | None = None) -> bool:
        from native.hubs.scaleform import format_ui_focus
        with self._lock:
            self._sync_input_locked()
            if (self._cancel.is_set() or (self._host_stop is not None and self._host_stop.is_set())
                    or self._paused_for_dashboard or not self._input_allows_locked(stamp)):
                return False
            if gui_focus_epoch is not None and gui_focus_epoch != self._gui_focus_epoch:
                return False
            if self._gui_focus is None and getattr(snapshot, 'screen_kind', None) == 'cockpit_panel':
                return False
            if getattr(self, '_focus_speech_suppressed', False):
                self._transition_candidate_sig = None
                self._transition_candidate_since_ns = None
                self._transition_confirm_pending = False
                if self._announced_sig is not None and snapshot.signature != self._announced_sig:
                    self._announced_sig = None
                self._current_snapshot = snapshot
                self._current_completed_ns = completed_ns
                self._current_stamp = stamp
                self._update_focus_flags_locked(snapshot)
                self._reason, self._error_type = f'ui_focus:{snapshot.screen_kind}', None
                self._last_observed_reason = self._reason
                return False
            same_announced_sig = (snapshot.signature == self._announced_sig)
            if same_announced_sig or self._is_transient_index_drop(self._prev_announced, snapshot):
                self._transition_candidate_sig = None
                self._transition_candidate_since_ns = None
                self._transition_confirm_pending = False
                self._current_snapshot = self._last_row_snapshot = snapshot
                self._current_completed_ns = completed_ns
                self._current_stamp = stamp
                if same_announced_sig:
                    self._prev_announced = snapshot
                self._update_focus_flags_locked(snapshot)
                self._reason, self._error_type = f'ui_focus:{snapshot.screen_kind}', None
                self._last_observed_reason = self._reason
                return False
            if self._is_nav_distance_only_refresh(self._prev_announced, snapshot):
                self._transition_candidate_sig = None
                self._transition_candidate_since_ns = None
                self._transition_confirm_pending = False
                self._current_snapshot = self._last_row_snapshot = snapshot
                self._current_completed_ns = completed_ns
                self._current_stamp = stamp
                self._announced_sig = snapshot.signature
                self._prev_announced = snapshot
                self._update_focus_flags_locked(snapshot)
                self._reason, self._error_type = f'ui_focus:{snapshot.screen_kind}', None
                self._last_observed_reason = self._reason
                return False
            baseline = self._prev_announced if self._prev_announced is not None else self._current_snapshot
            mb_hydrating = self._needs_mission_board_entry_hydrate(baseline, snapshot)
            hydration_wait_s = self._needs_async_hydration_settle(baseline, snapshot)
            submenu_confirm = (
                self._needs_submenu_transition_confirm(baseline, snapshot)
                or self._needs_mission_category_settle(snapshot)
                or self._needs_outfitting_group_settle(baseline, snapshot)
            )
            row_settling = (
                not (mb_hydrating or submenu_confirm or hydration_wait_s is not None)
                and self._needs_list_row_settle(self._last_row_snapshot, snapshot)
            )
            needs_confirm = submenu_confirm or mb_hydrating or hydration_wait_s is not None or row_settling
            if needs_confirm:
                confirm_gates: list[float] = []
                if mb_hydrating:
                    confirm_gates.append(0.45)
                if hydration_wait_s is not None:
                    confirm_gates.append(hydration_wait_s)
                if submenu_confirm:
                    confirm_gates.append(self.SUBMENU_TRANSITION_CONFIRM_S)
                if row_settling:
                    confirm_gates.append(self.LIST_ROW_CONFIRM_S)
                confirm_s = max(confirm_gates)
                confirm_ns = int(confirm_s * 1_000_000_000)
                # A distance that ticks while flying must not start the wait again.
                candidate = (
                    (self._list_row_key(snapshot), snapshot.focused_index)
                    if row_settling
                    else snapshot.signature
                )
                if self._transition_candidate_sig != candidate:
                    self._transition_candidate_sig = candidate
                    self._transition_candidate_since_ns = completed_ns
                    self._transition_confirm_pending = True
                    return False
                elapsed_ns = (
                    completed_ns - self._transition_candidate_since_ns
                    if self._transition_candidate_since_ns is not None
                    else 0
                )
                if elapsed_ns < confirm_ns:
                    self._transition_confirm_pending = True
                    return False
            self._transition_confirm_pending = False
            if not needs_confirm:
                self._transition_candidate_sig = None
                self._transition_candidate_since_ns = None
            self._current_snapshot = self._last_row_snapshot = snapshot
            self._current_completed_ns = completed_ns
            self._current_stamp = stamp
            self._update_focus_flags_locked(snapshot)
            self._reason, self._error_type = f'ui_focus:{snapshot.screen_kind}', None
            self._last_observed_reason = self._reason
            is_outf = getattr(snapshot, 'root_class', None) == 'Outfitting3App'
            intra_outf_return = bool(is_outf and self._prev_announced is None and self._outfitting_header_announced)
            prev_for_format = (
                SimpleNamespace(
                    root_class='Outfitting3App',
                    screen_label=snapshot.screen_label,
                    section_name=None,
                    popup_label=None,
                    description=None,
                    is_text_input=False,
                    control_name=None,
                    control_class=None,
                    texts=(),
                    enabled=True,
                    focused_index=None,
                    toggled=None,
                    expanded=None,
                    companion_texts=(),
                    focus_locked=False,
                )
                if intra_outf_return
                else self._prev_announced
            )
            base_text = format_ui_focus(snapshot, prev_obs=prev_for_format, verbosity=self._verbosity)
            if not base_text:
                return False
            self._transition_candidate_sig = None
            self._transition_candidate_since_ns = None
            text = base_text
            used_ui_root = None
            if self._ui_root_usable_locked(getattr(snapshot, 'root_class', None), completed_ns):
                try:
                    cur_outf_hdr: str | None = None
                    prev_for_enrich = self._prev_announced
                    if is_outf and getattr(self._last_ui_root_snapshot, 'outfitting', None) is not None:
                        cur_outf_hdr = _root_hub_mod().format_outfitting_header(self._last_ui_root_snapshot.outfitting)
                        if intra_outf_return and cur_outf_hdr and cur_outf_hdr == self._last_outfitting_header_text:
                            prev_for_enrich = prev_for_format
                    enriched = _root_hub_mod().enrich_focus_text_from_ui_root(
                        snapshot,
                        self._last_ui_root_snapshot,
                        text,
                        prev_obs=prev_for_enrich,
                    )
                    if is_outf and cur_outf_hdr and cur_outf_hdr in enriched:
                        self._outfitting_header_announced = True
                        self._last_outfitting_header_text = cur_outf_hdr
                    text = enriched
                    used_ui_root = self._last_ui_root_snapshot
                except Exception:
                    pass
            # If only ``description`` refreshed 1 frame later on the same control (e.g. Outfitting
            # ItemSlot stats catching up while omitted in normal verbosity) and the final spoken
            # text (including UIRootHub enrichment) is unchanged, absorb the updated snapshot
            # silently so repeat(full=True) gets fresh specs without double-speaking the slot.
            if (
                self._is_description_only_refresh(self._prev_announced, snapshot)
                or self._is_wait_state_only_refresh(self._prev_announced, snapshot)
            ):
                prev_same_ctx = format_ui_focus(
                    self._prev_announced, prev_obs=self._prev_announced, verbosity=self._verbosity,
                )
                prev_same_ctx_text = prev_same_ctx
                if prev_same_ctx and self._prev_announced_ui_root is not None:
                    try:
                        prev_same_ctx_text = _root_hub_mod().enrich_focus_text_from_ui_root(
                            self._prev_announced,
                            self._prev_announced_ui_root,
                            prev_same_ctx,
                            prev_obs=self._prev_announced,
                        )
                    except Exception:
                        pass
                if prev_same_ctx == base_text and prev_same_ctx_text == text:
                    self._announced_sig = snapshot.signature
                    self._prev_announced = snapshot
                    self._prev_announced_ui_root = used_ui_root
                    self._current_ui_root = used_ui_root
                    return False
            self._current_ui_root = used_ui_root
            self._seq += 1
            now = datetime.now(timezone.utc)
            lease = SpeechLease(
                self._context.build_id,
                self._context.session_id,
                self._context.generation,
                'current_menu',
                self._seq,
                now.isoformat(),
                (now + timedelta(seconds=5)).isoformat(),
            )
            message = SpeechMessage(text, 50, f'ui_focus:{self._run_id}:{self._seq}', lease=lease)
            self._current_message = message
            self._pending = message
            self._record('ui_focus_verified', snapshot=snapshot.to_record(), text=text)
            if getattr(snapshot, 'unlabelled', False):
                # Never-silent fallback fired: log where the textless control sits so gaps are findable.
                self._record(
                    'ui_focus_unlabelled',
                    root_class=snapshot.root_class,
                    control_name=snapshot.control_name,
                    control_class=snapshot.control_class,
                    class_path=list(getattr(snapshot, 'class_path', ()) or ()),
                    text=text,
                )
            self.publication_ready.set()
            return True

    def _publish_async_ui_root_header(self, snapshot, completed_ns: int, stamp, header_text: str, *, gui_focus_epoch: int | None = None) -> bool:
        """Speak one deferred UIRootHub header (e.g. Outfitting ship/balance/rebuy) when async server data finishes mounting."""
        if not header_text:
            return False
        with self._lock:
            self._sync_input_locked()
            if (self._cancel.is_set() or (self._host_stop is not None and self._host_stop.is_set())
                    or self._paused_for_dashboard or not self._input_allows_locked(stamp)):
                return False
            if gui_focus_epoch is not None and gui_focus_epoch != self._gui_focus_epoch:
                return False
            if self._pending is not None or self._current_message is not None:
                return False
            self._current_snapshot = snapshot
            self._current_completed_ns = completed_ns
            self._current_stamp = stamp
            self._seq += 1
            now = datetime.now(timezone.utc)
            lease = SpeechLease(
                self._context.build_id,
                self._context.session_id,
                self._context.generation,
                'current_menu',
                self._seq,
                now.isoformat(),
                (now + timedelta(seconds=5)).isoformat(),
            )
            message = SpeechMessage(header_text, 45, f'ui_root_header:{self._run_id}:{self._seq}', lease=lease)
            self._current_message = message
            self._pending = message
            self._record('ui_root_header_verified', snapshot=snapshot.to_record(), text=header_text)
            self.publication_ready.set()
            return True

    def _wait_slice(self, input_epoch: int | None, delay: float, *, ui_press_epoch: tuple[int, int] | None = None) -> None:
        deadline = time.monotonic() + delay
        while not self._cancel.is_set() and (self._host_stop is None or not self._host_stop.is_set()):
            if self._wake.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            step = min(remaining, 0.04)
            gate = self._input_gate
            if gate is None:
                self._cancel.wait(step)
            elif ui_press_epoch is not None and hasattr(gate, 'wait_for_ui_change'):
                gate.wait_for_ui_change(ui_press_epoch, step, cancelled=self._cancel, wake=self._wake)
                if gate.ui_press_epoch() != ui_press_epoch:
                    return
            else:
                gate.wait_for_epoch_change(input_epoch, step, cancelled=self._cancel, wake=self._wake)
                if self._wake.is_set() or gate.status()['epoch'] != input_epoch:
                    return

    def _wait_unobservable(self, delay: float) -> None:
        """Wait while keys are held or game is unfocused without waking on 30Hz key repeats."""
        deadline = time.monotonic() + delay
        while not self._cancel.is_set() and (self._host_stop is None or not self._host_stop.is_set()):
            if self._wake.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            step = min(remaining, 0.05)
            gate = self._input_gate
            if gate is None:
                self._cancel.wait(step)
            else:
                gate.wait_until_observable(step, cancelled=self._cancel, wake=self._wake)
                state = gate.status()
                if state['ready'] or state['stopped'] or state['error'] is not None or self._wake.is_set():
                    return

    def _wait_foreground(self, delay: float) -> None:
        """Wait for game foreground activation (ignoring held flight keys) or terminal gate state."""
        deadline = time.monotonic() + delay
        while not self._cancel.is_set() and (self._host_stop is None or not self._host_stop.is_set()):
            if self._wake.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            step = min(remaining, 0.05)
            gate = self._input_gate
            if gate is None:
                self._cancel.wait(step)
            else:
                gate.wait_until_foreground(step, cancelled=self._cancel, wake=self._wake)
                state = gate.status()
                if (gate.is_foreground_active() or state['stopped']
                        or state['error'] is not None or self._wake.is_set()):
                    return

    def _backoff_if_gate_terminal(self, delay: float = 0.05) -> None:
        """Back off briefly when InputEpochGate is in a terminal stopped/error state."""
        gate = self._input_gate
        if gate is None:
            return
        gstate = gate.status()
        if (gstate['stopped'] or gstate['error'] is not None) and not (
                self._cancel.is_set()
                or (self._host_stop is not None and self._host_stop.is_set())):
            self._wake.wait(delay)

    def _wait_paused(self, delay: float) -> None:
        deadline = time.monotonic() + delay
        while not self._cancel.is_set() and (self._host_stop is None or not self._host_stop.is_set()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._wake.wait(min(remaining, 0.05)):
                return

    def _wait_backoff(self, delay: float) -> None:
        """Wait out a hard backoff (unsupported build / access denied), ignoring keypress wakes."""
        deadline = time.monotonic() + delay
        while not self._cancel.is_set() and (self._host_stop is None or not self._host_stop.is_set()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._cancel.wait(min(remaining, 0.05))

    @staticmethod
    def _is_full_orbital_snapshot(snap) -> bool:
        return bool(
            getattr(snap, 'altitude_text', None) is not None
            or getattr(snap, 'gravity_g', None) is not None
            or getattr(snap, 'landing_guide_shown', False)
            or getattr(snap, 'rate_of_descent_shown', False)
            or not getattr(snap, 'active', False)
        )
