"""Dashboard binding, boost-guard, companion-file, and journal ship-bootstrap helpers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

from ..accessibility import AccessibilityEngine
from ..dashboard import resolve_dashboard_toggle_binding
from ..dashboard_input import VK_TAB
from ..i18n import pick, t
from ..state_catalog import state_entry_primary_invalidated, state_entry_value
from ..ui import UIProvider

_ORIG_ENGINE_READ_STATE = AccessibilityEngine.read_state


_FRONTEND_SCREEN_KINDS = frozenset({
    'main_menu',
    'options',
    'commander_creation',
    'avatar_editor',
    'menu',
    'insurance_menu',
})
_FRONTEND_ROOT_CLASSES = frozenset({
    'MainMenuApp',
    'OptionScreen2App',
    'LocalisationOptionsScreenApp',
    'InitialInteractiveScreenApp',
    'BasicMenuApp',
    'DeathInsuranceMenu2App',
})
_AVATAR_EDITOR_ROOT_CLASSES = frozenset({
    'AvatarEditorApp',
    'AvatarEditorScreenApp',
    'CommanderCreatorApp',
    'HumanoidEditorApp',
})
_COCKPIT_VEHICLES = ('ship', 'srv', 'fighter')
_IN_GAME_VEHICLES = ('ship', 'srv', 'fighter', 'on_foot')
_NON_BRIDGEABLE_STATUS_INVALIDATION_REASONS = frozenset({
    'journal_shutdown_record',
    'journal_context_transition:LoadGame',
    'journal_context_transition:Died',
    'journal_context_transition:Disembark',
    'journal_context_transition:Resurrect',
})
_SAMPLE_QUEUE_ATTRS = (
    '_flight_hud_samples', '_ship_computer_samples', '_orbital_samples',
    '_docking_samples', '_combat_survival_samples', '_collision_samples',
    '_radar_samples', '_galaxy_map_samples', '_onfoot_samples',
    '_post_jump_complete_queue', '_post_jump_abort_queue', '_escape_aligned_queue',
)


class DashboardHelpersMixin:
    """Mixin providing dashboard binding, boost-guard, and companion/dashboard polling helpers."""

    def _read_valid_state(self, state_id: str):
        engine = self.engine
        if engine is None:
            return None
        read_val = getattr(engine, 'read_valid_value', None)
        if callable(read_val):
            return read_val(state_id)
        if (
            isinstance(engine, AccessibilityEngine)
            and type(engine).read_state is _ORIG_ENGINE_READ_STATE
            and 'read_state' not in engine.__dict__
        ):
            catalog = getattr(engine, '_catalog', None)
            cat_read_val = getattr(catalog, 'read_valid_value', None) if catalog is not None else None
            if callable(cat_read_val):
                return cat_read_val(state_id)
        return state_entry_value(engine.read_state(state_id))

    def _provider_frontend_blocked(self) -> bool:
        provider = getattr(self, 'provider', None)
        if not isinstance(provider, UIProvider):
            return False
        lock = getattr(provider, '_lock', None)
        if lock is None:
            return False
        try:
            with lock:
                snap = getattr(provider, '_current_snapshot', None)
        except Exception:
            return False
        if snap is None:
            return False
        screen_kind = getattr(snap, 'screen_kind', None)
        root_class = getattr(snap, 'root_class', None)
        is_avatar_editor = (
            (type(screen_kind) is str and screen_kind == 'avatar_editor')
            or (type(root_class) is str and root_class in _AVATAR_EDITOR_ROOT_CLASSES)
        )
        if is_avatar_editor:
            engine = getattr(self, 'engine', None)
            if (
                engine is not None
                and not getattr(engine, '_official_stream_ended', False)
                and getattr(engine, 'session_active', True)
                and not getattr(self, '_awaiting_cockpit_location', False)
                and not getattr(self, '_ship_destroyed', False)
            ):
                read_state_fn = getattr(engine, 'read_state', None)
                if callable(read_state_fn):
                    ctx_entry = read_state_fn('context.vehicle')
                    if state_entry_value(ctx_entry) in _IN_GAME_VEHICLES:
                        return False
                    if self._is_transient_cockpit_invalidation(engine, ctx_entry):
                        return False
            return True
        if type(screen_kind) is str and screen_kind in _FRONTEND_SCREEN_KINDS:
            return True
        if type(root_class) is str and root_class in _FRONTEND_ROOT_CLASSES:
            return True
        return False

    def _last_known_vehicle_context(self) -> str | None:
        engine = getattr(self, 'engine', None)
        if engine is None:
            return None
        lk_fn = getattr(engine, 'last_known_status_snapshot', None)
        if not callable(lk_fn):
            return None
        snap = lk_fn()
        if snap is None:
            return None
        payload = getattr(snap, 'payload', None)
        if not isinstance(payload, dict):
            return None
        flags = payload.get('Flags')
        flags2 = payload.get('Flags2')
        if type(flags2) is int and (flags2 & 1):
            return 'on_foot'
        if type(flags) is not int:
            return None
        matched = []
        if flags & (1 << 24):
            matched.append('ship')
        if flags & (1 << 25):
            matched.append('fighter')
        if flags & (1 << 26):
            matched.append('srv')
        return matched[0] if len(matched) == 1 else None

    def _is_transient_cockpit_invalidation(self, engine, ctx_entry) -> bool:
        if ctx_entry is None or getattr(ctx_entry, 'status', None) != 'last_known':
            return False
        if not state_entry_primary_invalidated(ctx_entry):
            return False
        reason = getattr(ctx_entry, 'reason', None)
        if isinstance(reason, str) and reason in _NON_BRIDGEABLE_STATUS_INVALIDATION_REASONS:
            return False
        return self._last_known_vehicle_context() in _IN_GAME_VEHICLES

    def _has_explicit_out_of_game_evidence(self) -> bool:
        engine = getattr(self, 'engine', None)
        if (
            engine is None
            or getattr(engine, '_official_stream_ended', False)
            or not getattr(engine, 'session_active', True)
        ):
            return True
        if getattr(self, '_awaiting_cockpit_location', False) or getattr(self, '_ship_destroyed', False):
            return True
        if self._provider_frontend_blocked():
            return True
        read_state_fn = getattr(engine, 'read_state', None)
        if not callable(read_state_fn):
            return False
        ctx_entry = read_state_fn('context.vehicle')
        ctx_val = state_entry_value(ctx_entry)
        if ctx_val in _IN_GAME_VEHICLES:
            return False
        if self._is_transient_cockpit_invalidation(engine, ctx_entry):
            return False
        last_seq = getattr(engine, '_last_seq', 0)
        has_status = getattr(engine, '_status', None) is not None
        if (type(last_seq) is int and last_seq > 0) or has_status:
            return True
        return False

    def _is_in_game_cockpit(self) -> bool:
        engine = getattr(self, 'engine', None)
        if (
            engine is None
            or getattr(engine, '_official_stream_ended', False)
            or not getattr(engine, 'session_active', True)
        ):
            return False
        if getattr(self, '_awaiting_cockpit_location', False) or getattr(self, '_ship_destroyed', False):
            return False
        if self._provider_frontend_blocked():
            return False
        read_state_fn = getattr(engine, 'read_state', None)
        if not callable(read_state_fn):
            return False
        ctx_entry = read_state_fn('context.vehicle')
        ctx_val = state_entry_value(ctx_entry)
        if ctx_val in _IN_GAME_VEHICLES:
            return True
        return self._is_transient_cockpit_invalidation(engine, ctx_entry)

    def _in_game_sync_cache_sig(self, *, rev: int | None, frontend_blocked: bool) -> tuple | None:
        engine = getattr(self, 'engine', None)
        if engine is None or rev is None:
            return None
        return (
            id(engine),
            id(getattr(engine, '_catalog', None)),
            rev,
            getattr(engine, '_last_seq', 0),
            bool(getattr(engine, 'session_active', True)),
            bool(getattr(engine, '_official_stream_ended', False)),
            bool(getattr(self, '_awaiting_cockpit_location', False)),
            bool(getattr(self, '_ship_destroyed', False)),
            bool(frontend_blocked),
        )

    def _peek_cached_in_game_cockpit(self, *, rev: int | None, frontend_blocked: bool) -> bool:
        engine = getattr(self, 'engine', None)
        if (
            engine is None
            or getattr(engine, '_official_stream_ended', False)
            or not getattr(engine, 'session_active', True)
            or getattr(self, '_awaiting_cockpit_location', False)
            or getattr(self, '_ship_destroyed', False)
            or frontend_blocked
        ):
            return False
        cache_sig = self._in_game_sync_cache_sig(rev=rev, frontend_blocked=frontend_blocked)
        if cache_sig is not None:
            cached = getattr(self, '_in_game_sync_cache', None)
            if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == cache_sig:
                return bool(cached[1])
        return bool(getattr(self, '_was_in_game_cockpit', False))

    def _store_in_game_sync_cache(self, *, rev: int | None, frontend_blocked: bool, in_game: bool) -> None:
        cache_sig = self._in_game_sync_cache_sig(rev=rev, frontend_blocked=frontend_blocked)
        if cache_sig is not None:
            self._in_game_sync_cache = (cache_sig, bool(in_game))

    def _drain_in_game_sample_queues(self) -> None:
        drain_fn = getattr(self, '_drain_queue', None)
        for attr in _SAMPLE_QUEUE_ATTRS:
            q = getattr(self, attr, None)
            if q is None:
                continue
            if callable(drain_fn):
                drain_fn(q)
            else:
                while not q.empty():
                    try:
                        q.get_nowait()
                    except Exception:
                        break
        self._latest_radar_snap = None
        self._latest_radar_snap_mono = 0.0
        self._latest_radar_target_pos = None
        self._latest_radar_target_mono = 0.0
        self._latest_collision_snap = None
        self._latest_collision_snap_mono = 0.0

    def _engine_catalog_revision(self) -> int | None:
        engine = self.engine
        if engine is None:
            return None
        rev = getattr(engine, 'catalog_revision', None)
        if type(rev) is int:
            return rev
        catalog = getattr(engine, '_catalog', None) or getattr(engine, 'catalog', None)
        rev = getattr(catalog, 'revision', None)
        return rev if type(rev) is int else None

    def _bindings_fingerprint(self) -> tuple:
        bindings = self.bindings
        if not isinstance(bindings, dict):
            return (None,)
        files = bindings.get('files')
        file_sigs = (
            tuple(
                (entry.get('path'), entry.get('sha256'))
                for entry in files
                if isinstance(entry, dict)
            )
            if isinstance(files, list)
            else ()
        )
        return (
            id(bindings),
            bindings.get('confirmed'),
            bindings.get('preset_file'),
            bindings.get('preset_file_sha256'),
            file_sigs,
        )

    def _resolve_toggle_binding(self, vehicle_ctx: str | None) -> tuple[int, bool]:
        bindings = self.bindings
        ctx = vehicle_ctx if vehicle_ctx in {'general', 'ship', 'srv', 'on_foot'} else 'ship'
        preset_file = bindings.get('preset_file') if isinstance(bindings, dict) else None
        preset_mtime = None
        if isinstance(preset_file, str) and preset_file:
            try:
                preset_mtime = os.stat(preset_file).st_mtime_ns
            except OSError:
                preset_mtime = None
        cache_key = (
            self._bindings_fingerprint(),
            preset_mtime,
            ctx,
        )
        cached = self._toggle_binding_cache.get(cache_key)
        if cached is not None:
            return cached
        if len(self._toggle_binding_cache) > 16:
            self._toggle_binding_cache.clear()
        resolved = resolve_dashboard_toggle_binding(bindings, ctx)
        self._toggle_binding_cache[cache_key] = resolved
        return resolved

    def _resolve_boost_guard_target(self) -> tuple[int, bool]:
        """Return ``(vk, enabled)`` for unmodified keyboard UseBoostJuice binding (defaults to Tab)."""
        bindings = self.bindings
        if not isinstance(bindings, dict) or not bindings.get('confirmed'):
            return (VK_TAB, True)
        ship_actions = bindings.get('actions_by_context', {}).get('ship', {})
        entries = ship_actions.get('UseBoostJuice')
        if not entries:
            return (VK_TAB, False)
        for entry in entries:
            if not isinstance(entry, dict) or entry.get('modifiers'):
                continue
            key_name = entry.get('key', '')
            if key_name == 'Key_Tab':
                return (VK_TAB, True)
            if key_name == 'Key_Space':
                return (0x20, True)
            if len(key_name) == 5 and key_name.startswith('Key_') and key_name[4].isalnum():
                return (ord(key_name[4].upper()), True)
            if key_name.startswith('Key_F') and key_name[5:].isdigit():
                fnum = int(key_name[5:])
                if 1 <= fnum <= 12:
                    return (0x6F + fnum, True)
        # Bound only with modifiers (e.g., Shift+Tab): do not intercept unmodified Tab.
        return (VK_TAB, False)

    _FLIGHT_AXIS_ACTIONS = (
        'PitchUpButton', 'PitchDownButton',
        'YawLeftButton', 'YawRightButton',
        'RollLeftButton', 'RollRightButton',
        'LeftThrustButton', 'RightThrustButton',
        'UpThrustButton', 'DownThrustButton',
        'ForwardThrustButton', 'BackwardThrustButton',
    )
    _SPECIAL_ELITE_KEY_VKS = {
        'Key_Up': 0x26,
        'Key_UpArrow': 0x26,
        'Key_Down': 0x28,
        'Key_DownArrow': 0x28,
        'Key_Left': 0x25,
        'Key_LeftArrow': 0x25,
        'Key_Right': 0x27,
        'Key_RightArrow': 0x27,
        'Key_Comma': 0xBC,
        'Key_Period': 0xBE,
        'Key_SemiColon': 0xBA,
        'Key_Apostrophe': 0xDE,
        'Key_LeftBracket': 0xDB,
        'Key_RightBracket': 0xDD,
        'Key_Minus': 0xBD,
        'Key_Equals': 0xBB,
        'Key_BackSlash': 0xDC,
        'Key_Grave': 0xC0,
        'Key_Numpad_0': 0x60,
        'Key_Numpad_1': 0x61,
        'Key_Numpad_2': 0x62,
        'Key_Numpad_3': 0x63,
        'Key_Numpad_4': 0x64,
        'Key_Numpad_5': 0x65,
        'Key_Numpad_6': 0x66,
        'Key_Numpad_7': 0x67,
        'Key_Numpad_8': 0x68,
        'Key_Numpad_9': 0x69,
    }

    @classmethod
    def _elite_key_name_to_vk(cls, key_name: str) -> int | None:
        if not isinstance(key_name, str) or not key_name.startswith('Key_'):
            return None
        special = cls._SPECIAL_ELITE_KEY_VKS.get(key_name)
        if special is not None:
            return special
        if len(key_name) == 5 and key_name[4].isalnum():
            return ord(key_name[4].upper())
        return None

    def _resolve_flight_axis_vks(self) -> frozenset[int]:
        """Return unmodified keyboard VKs bound to continuous ship flight-axis controls."""
        bindings = self.bindings
        if not isinstance(bindings, dict) or not bindings.get('confirmed'):
            return frozenset()
        ship_actions = bindings.get('actions_by_context', {}).get('ship', {})
        if not isinstance(ship_actions, dict):
            return frozenset()
        vks: set[int] = set()
        for action in self._FLIGHT_AXIS_ACTIONS:
            entries = ship_actions.get(action)
            if not entries:
                continue
            for entry in entries:
                if not isinstance(entry, dict) or entry.get('modifiers'):
                    continue
                vk = self._elite_key_name_to_vk(entry.get('key', ''))
                if vk is not None:
                    vks.add(vk)
        return frozenset(vks)

    @staticmethod
    def _boost_guard_reason_text(reason: str | None) -> str:
        labels = {
            'docking_pad': ('착륙 패드 정렬 중', 'pad alignment active'),
            'docking': ('도킹 허가 진행 중', 'docking approach active'),
            'landing_gear': ('착륙장치 전개 중', 'landing gear deployed'),
            'proximity': ('근접 충돌 경고 중', 'proximity alert active'),
            'cargo_scoop': ('화물 스쿠프 전개 중', 'cargo scoop deployed'),
        }
        pair = labels.get(reason or '')
        if pair is not None:
            return pick(pair[0], pair[1])
        return pick('안전 보호 구간', 'safety guard zone')

    def _check_odyssey_on_foot_warning(self, vehicle_ctx: str) -> None:
        """Speak an immediate one-shot readiness notice when entering Odyssey on-foot mode."""
        if vehicle_ctx == 'on_foot':
            if not self._on_foot_warning_spoken:
                self._on_foot_warning_spoken = True
                self.record('system', 'odyssey_on_foot_detected', {'vehicle_context': vehicle_ctx})
                self.notice(pick(
                    'Odyssey 도보 내비게이션이 준비되었습니다. Ctrl+PageUp, PageDown으로 구역과 대상을 고르고 Home으로 위치 확인, End로 3D 비콘을 켤 수 있습니다.',
                    'Odyssey on-foot navigation is ready. Use Ctrl+PageUp or PageDown for categories, PageUp or PageDown for targets, Home to announce, and End to toggle the 3D beacon.',
                ))
        elif vehicle_ctx in ('ship', 'srv', 'fighter'):
            self._on_foot_warning_spoken = False

    def _build_dashboard_sync_key(
        self,
        *,
        rev: int | None,
        dash_open: bool,
        is_fg: bool,
        compass_streaming: bool,
        post_jump_active: bool,
        ui_text_input: bool,
        bindings_fp: tuple,
        in_game: bool = False,
        frontend_blocked: bool = False,
    ) -> tuple:
        sc_mon = getattr(self, 'ship_computer_monitor', None)
        prox_or_impact = bool(
            sc_mon is not None
            and (sc_mon.proximity_active() or sc_mon.recent_impact())
        )
        star_adv_ctx = getattr(self, 'star_avoidance', None)
        star_obscured_armed = bool(
            star_adv_ctx is not None
            and star_adv_ctx.is_obscured_armed()
        )
        provider = getattr(self, 'provider', None)
        ui_live_for_cancel = False
        on_map_canvas = False
        if provider is not None:
            live_fn = getattr(provider, 'has_live_ui_focus_for_cancel', None)
            if callable(live_fn):
                ui_live_for_cancel = bool(live_fn())
            elif callable(getattr(provider, 'has_active_ui_context', None)):
                ui_live_for_cancel = bool(provider.has_active_ui_context())
            mc_fn = getattr(provider, 'on_map_canvas', None)
            if callable(mc_fn):
                on_map_canvas = bool(mc_fn())
        gal_snap = getattr(self, 'galaxy_map_snap', None)
        gal_snap_active = bool(gal_snap is not None and getattr(gal_snap, 'active', False))
        gal_nav_k = getattr(self, 'galaxy_map_navigator', None)
        unsnapped_fn = getattr(gal_nav_k, 'has_unsnapped_target', None) if gal_nav_k is not None else None
        if callable(unsnapped_fn):
            has_map_star = bool(unsnapped_fn())
        else:
            has_map_star = bool(
                gal_nav_k is not None
                and callable(getattr(gal_nav_k, 'current_star', None))
                and gal_nav_k.current_star() is not None
            )
        last_mode_dec = getattr(self, '_last_beacon_mode_decision', None)
        beacon_combat = bool(last_mode_dec is not None and getattr(last_mode_dec, 'is_combat', False))
        rad_fn = getattr(self, '_radar_combat_flags', None)
        rad_combat_flags = rad_fn() if callable(rad_fn) else (False, False, False, False)
        return (
            rev,
            dash_open,
            is_fg,
            self._near_body_for_escape,
            bool(compass_streaming),
            beacon_combat,
            rad_combat_flags,
            bool(getattr(self, '_docking_computer_active', False)),
            bool(post_jump_active),
            self._prev_fsd_jump_flag,
            bool(getattr(self, '_star_blocks_forward_path', False)),
            bool(getattr(self, '_ship_destroyed', False)),
            prox_or_impact,
            star_obscured_armed,
            self._horizon_beacon_enabled,
            bool(getattr(self, '_mining_sonar_enabled', False)),
            bool(getattr(self, '_mining_sonar_in_ring', False)),
            self._orbital_monitor_active,
            self._orbital_hud_live,
            bool(getattr(self, '_docking_granted_active', False)),
            bool(getattr(self, '_docking_pad_live', False)),
            bool(getattr(self, '_docking_monitor_active', False)),
            bool(ui_text_input),
            ui_live_for_cancel,
            on_map_canvas,
            gal_snap_active,
            has_map_star,
            bool(in_game),
            bool(frontend_blocked),
            bindings_fp,
        )

    def _release_fsd_charge_gap_hold(self, ev_kind: str | None) -> None:
        """Release the transient escape-align gap hold on deterministic journal transitions.

        A completed/aborted FSD charge or a deliberate Status.json invalidation
        (StartJump, FSDJump, Died, LoadGame, Resurrect, Shutdown, ...) must never be
        bridged by the short Status.json gap hold in _sync_dashboard_context.
        """
        if ev_kind not in self._FSD_GAP_HOLD_RELEASE_EVENTS:
            return
        self._fsd_charge_last_true_mono = None
        if ev_kind != 'StartJump':
            self._fsd_charge_started_mono = None

    def _poll_companions(self, now_mono: float):
        if not self.companion_readers or self.engine is None:
            return
        if self._last_companion_poll > 0.0 and now_mono - self._last_companion_poll < self.COMPANION_POLL_INTERVAL_S:
            return
        self._last_companion_poll = now_mono
        for kind, reader in self.companion_readers:
            if self.stop.is_set():
                break
            snap = reader.poll_snapshot()
            drain = getattr(reader, 'drain_diagnostics', None)
            if callable(drain):
                drain()
            if snap is not None:
                self.engine.update_companion_snapshot(kind, snap.payload)
            elif reader.latest() is None:
                self.engine.update_companion_snapshot(kind, None)

    def _bootstrap_ship_from_latest_journal(self, jdir: Path) -> None:
        """Recover active ship name and fuel capacity when launcher restarts mid-game."""
        try:
            jpath = Path(jdir)
            if not jpath.is_dir():
                return
            logs = sorted(
                (p for p in jpath.glob('Journal.*.log') if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not logs:
                return
            ship_nm: str | None = None
            fuel_cap: float | None = None
            with logs[0].open('r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    if '"Loadout"' not in line and '"LoadGame"' not in line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    kind = ev.get('event')
                    if kind in ('Loadout', 'LoadGame'):
                        s = ev.get('Ship')
                        if isinstance(s, str) and s.strip():
                            ship_nm = s.strip()
                        fc = ev.get('FuelCapacity')
                        if isinstance(fc, dict):
                            main_fc = fc.get('Main')
                            if isinstance(main_fc, (int, float)) and main_fc > 0:
                                fuel_cap = float(main_fc)
                        elif isinstance(fc, (int, float)) and fc > 0:
                            fuel_cap = float(fc)
            if ship_nm:
                self._current_ship_name = ship_nm
                if self.post_jump_avoidance is not None:
                    self.post_jump_avoidance.set_ship_name(ship_nm)
            if fuel_cap is not None and self.controller is not None:
                fb = getattr(self.controller, '_ship_feedback', None)
                if fb is not None and getattr(fb, '_fuel_capacity', None) is None:
                    fb._fuel_capacity = fuel_cap
        except Exception:
            pass

    def _format_bound_action_key(self, action_name: str) -> str | None:
        """Return a human-readable bound keyboard shortcut (e.g. 'K' or 'Shift+J') for an action."""
        bindings = self.bindings
        if not isinstance(bindings, dict):
            return None
        by_ctx = bindings.get('actions_by_context')
        ship_actions = by_ctx.get('ship') if isinstance(by_ctx, dict) else None
        actions = ship_actions if isinstance(ship_actions, dict) else bindings.get('actions')
        if not isinstance(actions, dict):
            return None
        cands = actions.get(action_name)
        if not isinstance(cands, list):
            return None
        for cand in cands:
            if not isinstance(cand, dict):
                continue
            dev = cand.get('device')
            key = cand.get('key')
            if dev not in (None, 'Keyboard') or not isinstance(key, str) or not key.strip() or key == '{NoDevice}':
                continue
            clean_key = key.strip()
            if clean_key.startswith('Key_'):
                clean_key = clean_key[4:]
            mods_out: list[str] = []
            for m in (cand.get('modifiers') or ()):
                if isinstance(m, str) and m.strip():
                    cm = m.strip()
                    if cm.startswith('Key_'):
                        cm = cm[4:]
                    cm = cm.replace('Left', '').replace('Right', '').replace('Control', 'Ctrl')
                    mods_out.append(cm)
            return '+'.join([*mods_out, clean_key]) if mods_out else clean_key
        return None

    @staticmethod
    def _command_targets_universe_tab(dashboard, cmd: str, opening_dash: bool) -> bool:
        if cmd == 'quick:universe':
            return True
        specs = getattr(dashboard, '_CATEGORY_SPECS', None)
        idx = getattr(dashboard, '_cat_index', None)
        if isinstance(specs, (tuple, list)) and specs and isinstance(idx, int):
            n_cats = len(specs)
            if opening_dash:
                return specs[idx % n_cats][0] == 'universe_mining'
            if cmd == 'left':
                return specs[(idx - 1) % n_cats][0] == 'universe_mining'
            if cmd == 'right':
                return specs[(idx + 1) % n_cats][0] == 'universe_mining'
            return False
        return opening_dash and getattr(dashboard, 'current_category_id', None) == 'universe_mining'

    def _poll_dashboard(self):
        if self.dashboard is None or self.dashboard_gate is None or self.engine is None:
            return
        if self._is_in_game_cockpit():
            sync_rc = getattr(self, '_sync_review_cursor', None) or getattr(self, '_sync_line_reader', None)
            if callable(sync_rc):
                sync_rc()
        else:
            reset_rc = getattr(self, '_reset_review_cursor', None)
            if callable(reset_rc):
                reset_rc()
        self.state['dashboard_gate'] = self.dashboard_gate.status()
        while not self.stop.is_set() and not self.dashboard_gate.commands.empty():
            cmd = self.dashboard_gate.commands.get()
            self.engine.bump_dashboard_revision()
            if cmd == 'force_close':
                reset_rc = getattr(self, '_reset_review_cursor', None)
                if callable(reset_rc):
                    reset_rc()
                self.dashboard.close(silent=True)
                self.refresh_speech()
                continue
            if not self._is_in_game_cockpit():
                reset_rc = getattr(self, '_reset_review_cursor', None)
                if callable(reset_rc):
                    reset_rc()
                if getattr(self.dashboard, 'is_open', False):
                    self.dashboard.close(silent=True)
                    self.refresh_speech()
                self.dashboard_gate.close_from_worker()
                continue
            if cmd == 'boost_guard_blocked':
                reason = self.state.get('dashboard_gate', {}).get('boost_guard_reason')
                reason_txt = self._boost_guard_reason_text(reason)
                text = t(
                    '부스트 차단: {reason}. 강제 부스트하려면 1.5초 안에 다시 누르세요',
                    'Boost blocked: {reason}. Press again within 1.5 seconds to override',
                    reason=reason_txt,
                )
                msg = self.engine.make_message(text, 85, f'safety:boost_guard:{time.monotonic_ns()}', scope='status')
                self.deliver([msg])
                self.record('system', 'boost_guard_blocked', {'reason': reason, 'text': text})
                continue
            if cmd == 'boost_guard_override':
                reason = self.state.get('dashboard_gate', {}).get('boost_guard_reason')
                self.record('system', 'boost_guard_override', {'reason': reason})
                continue
            if cmd in ('map_zone_next', 'map_zone_prev', 'map_edge_up', 'map_edge_down', 'map_edge_right'):
                mf_fn = getattr(self, '_handle_map_focus_command', None)
                if callable(mf_fn):
                    mf_fn(cmd)
                continue
            if cmd.startswith('hud:'):
                self._handle_hud_hotkey(cmd.split(':', 1)[1])
                continue
            if cmd.startswith('onfoot:'):
                self._handle_onfoot_command(cmd.split(':', 1)[1])
                continue
            if isinstance(self.provider, UIProvider):
                opening_dash = (cmd == 'toggle' and not self.dashboard.is_open)
                if opening_dash or cmd in {'quick:shields', 'quick:hull_heat', 'quick:navigation'}:
                    hud_topic = 'distance' if cmd == 'quick:navigation' else 'all'
                    try:
                        hud_snap = self.provider.latest_hud_snapshot(max_age_s=2.0, topic=hud_topic)
                    except TypeError:
                        hud_snap = self.provider.latest_hud_snapshot(max_age_s=2.0)
                    if hud_snap is None and opening_dash:
                        try:
                            hud_snap = self.provider.latest_hud_snapshot(max_age_s=2.0, topic='summary')
                        except TypeError:
                            pass
                    if hud_snap is None:
                        hud_snap = self.provider.request_hud_snapshot(timeout=0.20)
                        if not self._refresh_owner_after_blocking_call():
                            break
                    self.dashboard.set_hud_snapshot(hud_snap)
                needs_ui_root = (
                    opening_dash
                    or cmd in {'quick:missions', 'quick:location', 'quick:navigation'}
                )
                if needs_ui_root:
                    try:
                        cached_ui_root = self.provider.latest_ui_root_snapshot(max_age_s=5.0, full_only=True)
                    except TypeError:
                        cached_ui_root = self.provider.latest_ui_root_snapshot(max_age_s=5.0)
                    skip_cold_ui_root = False
                    if cached_ui_root is None and opening_dash:
                        gui_val = self._read_valid_state('navigation.gui_focus')
                        ship_model = self._read_valid_state('ship.model')
                        if gui_val == 0 and isinstance(ship_model, str) and ship_model:
                            skip_cold_ui_root = True
                    if cached_ui_root is None and not skip_cold_ui_root:
                        self.provider.request_ui_root_snapshot(timeout=0.18)
                        if not self._refresh_owner_after_blocking_call():
                            break
                needs_ship_state = (
                    opening_dash
                    or cmd in {'up', 'down', 'left', 'right', 'activate'}
                    or (cmd.startswith('quick:') and cmd != 'quick:help')
                )
                if (
                    needs_ship_state
                    and self.provider.latest_ship_state_snapshot(max_age_s=2.5) is None
                    and time.monotonic() >= self._ship_state_req_fail_until
                ):
                    ss_snap = self.provider.request_ship_state_snapshot(timeout=0.18)
                    if not self._refresh_owner_after_blocking_call():
                        break
                    if ss_snap is None:
                        self._ship_state_req_fail_until = time.monotonic() + 3.0
                    else:
                        self._ship_state_req_fail_until = 0.0
                needs_universe = self._command_targets_universe_tab(self.dashboard, cmd, opening_dash)
                if (
                    needs_universe
                    and self.provider.latest_universe_snapshot(max_age_s=6.0) is None
                    and time.monotonic() >= float(getattr(self, '_universe_req_fail_until', 0.0))
                ):
                    uni_timeout = 0.45 if cmd == 'quick:universe' else 0.22
                    uni_snap = self.provider.request_universe_snapshot(timeout=uni_timeout)
                    if not self._refresh_owner_after_blocking_call():
                        break
                    if uni_snap is None:
                        self._universe_req_fail_until = time.monotonic() + 3.0
                    else:
                        self._universe_req_fail_until = 0.0
            res = self.dashboard.handle_command(cmd)
            if res.opened is False:
                self.dashboard_gate.close_from_worker()
            self.record('system', 'dashboard_command', {
                'command': cmd, 'opened': res.opened, 'message_count': len(res.messages),
                'action': None if res.action is None else res.action.action_name,
            })
            if res.messages:
                self.deliver(list(res.messages))
            if res.action is not None:
                self._dispatch_ship_action(res.action)
