"""Runtime synchronization, 20 Hz pose reprojection, arbiter bridge, and Left Alt+N hotkey for Mining Sonar."""
from __future__ import annotations

from dataclasses import replace
import math
import time
from typing import Any

from native.universe.models import ReferenceFrame

from ..combat_arbiter import BeaconModeDecision, evaluate_beacon_mode
from ..i18n import pick, t
from ..launcher_settings import load_launcher_settings, save_launcher_settings
from ..mining_sonar import MiningSonarEngine
from ..ui import UIProvider
from ..universe_briefing import format_distance_m


def build_mining_ref_frame_from_collision(col_snap: Any) -> ReferenceFrame | None:
    """Convert a live ``CollisionSpatialSnapshot`` into a validated ``ReferenceFrame``."""
    if col_snap is None:
        return None
    origin = getattr(col_snap, 'ship_position', None)
    right = getattr(col_snap, 'ship_right', None)
    up = getattr(col_snap, 'ship_up', None)
    forward = getattr(col_snap, 'ship_forward', None)
    for vec in (origin, right, up, forward):
        if not (isinstance(vec, (tuple, list)) and len(vec) == 3):
            return None
        if not all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v)) for v in vec):
            return None
    rf = ReferenceFrame(
        origin=(float(origin[0]), float(origin[1]), float(origin[2])),
        right=(float(right[0]), float(right[1]), float(right[2])),
        up=(float(up[0]), float(up[1]), float(up[2])),
        forward=(float(forward[0]), float(forward[1]), float(forward[2])),
    )
    return rf if rf.is_valid() else None


class MiningSonarSyncMixin:
    """Mixin coordinating MiningSonarEngine, 20 Hz CollisionSpatial pose updates, and Left Alt+N."""

    def _mining_sonar_excluded_ids(self) -> frozenset[tuple[int, int]]:
        """Read prospected and depleted asteroid persist_ids without cross-hub imports."""
        get_ship = getattr(self, '_latest_ship_state_snapshot', None)
        ship_snap = get_ship() if callable(get_ship) else None
        mining = getattr(ship_snap, 'mining', None) if ship_snap is not None else None
        raw = getattr(mining, 'prospected_ids', None) if mining is not None else None
        out: set[tuple[int, int]] = set()
        if raw:
            for pid in raw:
                if isinstance(pid, tuple) and len(pid) == 2 and type(pid[0]) is int and type(pid[1]) is int:
                    out.add(pid)
        get_dep = getattr(self, '_mining_depleted_ids', None)
        if callable(get_dep):
            dep = get_dep()
            if dep:
                out.update(dep)
        return frozenset(out)

    def _mining_in_planetary_ring(self, *, refresh_from_provider: bool = False) -> bool:
        """Return whether the ship is currently inside a live planetary ring."""
        if not refresh_from_provider:
            return bool(getattr(self, '_mining_sonar_in_ring', False))
        get_uni = getattr(self, '_latest_universe_snapshot', None)
        uni_snap = get_uni() if callable(get_uni) else None
        local = getattr(uni_snap, 'local', None) if uni_snap is not None else None
        return bool(local is not None and getattr(local, 'in_planetary_ring', False))

    def _is_mining_sonar_ring_suppressing_scoop(
        self,
        *,
        in_game: bool,
        vehicle_ctx: str | None,
        docked: bool,
        supercruise: bool,
    ) -> bool:
        """True when Mining Sonar is enabled in a live planetary ring so collector scoop skips auto-compass."""
        if not (bool(getattr(self, '_mining_sonar_enabled', False)) and in_game and vehicle_ctx == 'ship' and not docked and not supercruise):
            return False
        get_uni = getattr(self, '_latest_universe_snapshot', None)
        uni_snap = get_uni() if callable(get_uni) else None
        if uni_snap is not None:
            local = getattr(uni_snap, 'local', None)
            return bool(local is not None and getattr(local, 'in_planetary_ring', False))
        return bool(getattr(self, '_mining_sonar_in_ring', False))

    def _evaluate_mining_arbiter_decision(
        self,
        *,
        docked_now: bool,
        landed_now: bool,
        supercruise_now: bool,
        fsd_jump_now: bool,
        glide_now: bool,
        interdicted_now: bool,
        docking_comp_now: bool,
        cargo_scoop_now: bool,
        hardpoints_now: bool,
        analysis_mode_now: bool,
        in_danger_now: bool,
        in_ring_now: bool,
    ) -> BeaconModeDecision:
        has_hostile, has_armed, target_is_ship, target_is_hostile = self._radar_combat_flags()
        raw_cmp = getattr(self, '_latest_raw_compass_snap', None)
        raw_cmp_mono = float(getattr(self, '_latest_raw_compass_snap_mono', 0.0) or 0.0)
        if raw_cmp is not None and raw_cmp_mono > 0.0 and (time.monotonic() - raw_cmp_mono) > 2.5:
            raw_cmp = None
        cmp_src = getattr(raw_cmp, 'source', None) if raw_cmp is not None else None
        cmp_active = bool(raw_cmp is not None and getattr(raw_cmp, 'active', False))
        cmp_in_front = bool(raw_cmp is not None and getattr(raw_cmp, 'in_front', False))
        flags = getattr(self, '_cached_flight_flags', None)
        in_range = bool(isinstance(flags, dict) and flags.get('combat_in_range', False))
        return evaluate_beacon_mode(
            supercruise=supercruise_now,
            fsd_jump=fsd_jump_now,
            glide_mode=glide_now,
            docked=docked_now,
            landed=landed_now,
            interdicted=interdicted_now,
            docking_computer=docking_comp_now,
            cargo_scoop=cargo_scoop_now,
            hardpoints=hardpoints_now,
            hud_analysis_mode=analysis_mode_now,
            in_danger=in_danger_now,
            compass_source=cmp_src,
            compass_active=cmp_active,
            compass_in_front=cmp_in_front,
            target_is_hostile=target_is_hostile,
            radar_has_hostile=has_hostile,
            radar_has_armed=has_armed,
            radar_target_is_ship=target_is_ship,
            in_range=in_range,
            mining_sonar_enabled=bool(getattr(self, '_mining_sonar_enabled', False)),
            in_planetary_ring=in_ring_now,
        )

    def _sync_mining_sonar_context(
        self,
        *,
        in_game_now: bool,
        vehicle_ctx: str | None,
        docked_now: bool,
        landed_now: bool,
        supercruise_now: bool,
        fsd_jump_now: bool,
        glide_now: bool,
        interdicted_now: bool,
        docking_comp_now: bool,
        cargo_scoop_now: bool,
        hardpoints_now: bool,
        analysis_mode_now: bool,
        in_danger_now: bool,
        gui_focus: int | None,
        dash_open: bool,
        beacons_fg: bool,
    ) -> bool:
        """Synchronize MiningSonarEngine context, arbiter state, errors, and return 20 Hz need."""
        sonar = getattr(self, 'mining_sonar', None)
        sonar_status = sonar.status() if sonar is not None else None
        sonar_err = sonar_status.get('backend_error') if isinstance(sonar_status, dict) else None
        if sonar_err:
            self._mining_sonar_enabled = False
            if not bool(getattr(self, '_mining_sonar_error_announced', False)):
                self._mining_sonar_error_announced = True
                err_text = pick(
                    '채굴 소나 오디오를 시작할 수 없습니다.',
                    'Could not start mining sonar audio.',
                )
                if self.engine is not None:
                    self.deliver([self.engine.make_message(
                        err_text, 55, f'hud:mining_sonar_error:{time.monotonic_ns()}', scope='dashboard',
                    )])
                self.record('system', 'mining_sonar_error', {
                    'backend_error': sonar_err,
                    'text': err_text,
                })

        flight_ring_allowed = bool(
            in_game_now
            and vehicle_ctx == 'ship'
            and not docked_now
            and not landed_now
            and not supercruise_now
            and not fsd_jump_now
            and not glide_now
        )
        in_ring_now = (
            self._mining_in_planetary_ring(refresh_from_provider=True)
            if flight_ring_allowed
            else False
        )
        if not in_ring_now:
            self._last_mining_sonar_uni_gen = -1
            self._last_mining_sonar_excluded = frozenset()
            self._last_mining_sonar_active_hold = None
        self._mining_sonar_in_ring = in_ring_now

        decision = self._evaluate_mining_arbiter_decision(
            docked_now=docked_now,
            landed_now=landed_now,
            supercruise_now=supercruise_now,
            fsd_jump_now=fsd_jump_now,
            glide_now=glide_now,
            interdicted_now=interdicted_now,
            docking_comp_now=docking_comp_now,
            cargo_scoop_now=cargo_scoop_now,
            hardpoints_now=hardpoints_now,
            analysis_mode_now=analysis_mode_now,
            in_danger_now=in_danger_now,
            in_ring_now=in_ring_now,
        )
        prev_dec = getattr(self, '_last_beacon_mode_decision', None)
        if (
            bool(getattr(self, '_mining_sonar_enabled', False))
            or decision.is_mining
            or (prev_dec is not None and getattr(prev_dec, 'is_mining', False))
        ):
            self._last_beacon_mode_decision = decision

        want_sonar_engine = bool(
            flight_ring_allowed
            and in_ring_now
            and bool(getattr(self, '_mining_sonar_enabled', False))
            and not sonar_err
        )
        if want_sonar_engine:
            if sonar is None:
                sonar = MiningSonarEngine()
                self.mining_sonar = sonar
                self._mining_sonar_error_announced = False
            if not sonar.enabled:
                sonar.set_enabled(True)
        elif sonar is not None and not bool(getattr(self, '_mining_sonar_enabled', False)) and sonar.enabled:
            sonar.set_enabled(False)

        if sonar is not None:
            sonar.update_context(
                in_ring=in_ring_now,
                arbiter_allows=decision.allow_mining_sonar,
                docked=docked_now,
                landed=landed_now,
                supercruise=supercruise_now,
                glide_mode=glide_now,
                interdicted=interdicted_now,
                docking_computer=docking_comp_now,
                gui_focus=gui_focus,
                dashboard_open=dash_open,
                foreground=beacons_fg,
            )
            self.state['mining_sonar'] = sonar.status()

        if decision.is_mining:
            sb = getattr(self, 'spatial_beacon', None)
            if sb is not None and getattr(sb, 'enabled', False):
                sb.update_compass(None)
            ca = getattr(self, 'compass_align', None)
            if ca is not None and not bool(getattr(self, '_escape_align_active', False)):
                ca.update_compass(None)

        return bool(
            want_sonar_engine
            and decision.allow_mining_sonar
            and not interdicted_now
            and not docking_comp_now
            and gui_focus in (None, 0)
            and not dash_open
        )

    def _is_mining_ring_flight_allowed(self) -> bool:
        """Symmetrical normal-space main-ship gate shared by _poll_mining_sonar and Alt+G."""
        if getattr(self, 'engine', None) is None:
            return False
        in_game_fn = getattr(self, '_is_in_game_cockpit', None)
        if callable(in_game_fn) and not bool(in_game_fn()):
            return False
        read_val = getattr(self, '_read_valid_state', None)
        if not callable(read_val):
            return False
        vehicle_val = read_val('context.vehicle')
        effective_vehicle = vehicle_val if isinstance(vehicle_val, str) else None
        if effective_vehicle is None:
            lk_fn = getattr(self, '_last_known_vehicle_context', None)
            if callable(lk_fn):
                effective_vehicle = lk_fn()
        if effective_vehicle != 'ship':
            return False
        for sid in (
            'vehicle.docked',
            'vehicle.landed',
            'flight.supercruise',
            'flight.fsd_jump',
            'flight.glide_mode',
        ):
            if read_val(sid) is True:
                return False
        return True

    def _refresh_mining_arbiter_from_callback(self) -> None:
        """Re-evaluate mining arbiter on radar callbacks even when Left Alt+C beacon is off."""
        sonar = getattr(self, 'mining_sonar', None)
        if sonar is None or not getattr(sonar, 'enabled', False):
            return
        flags = getattr(self, '_cached_flight_flags', None)
        if not isinstance(flags, dict):
            flags = {}
        decision = self._evaluate_mining_arbiter_decision(
            docked_now=bool(flags.get('docked', False)),
            landed_now=bool(flags.get('landed', False)),
            supercruise_now=bool(flags.get('supercruise', False)),
            fsd_jump_now=bool(flags.get('fsd_jump', False)),
            glide_now=bool(flags.get('glide_mode', False)),
            interdicted_now=bool(flags.get('interdicted', False)),
            docking_comp_now=bool(getattr(self, '_docking_computer_active', False)),
            cargo_scoop_now=bool(flags.get('cargo_scoop', False)),
            hardpoints_now=bool(flags.get('hardpoints', False)),
            analysis_mode_now=bool(flags.get('hud_analysis_mode', False)),
            in_danger_now=bool(flags.get('in_danger', False)),
            in_ring_now=bool(getattr(self, '_mining_sonar_in_ring', False)),
        )
        sonar.update_context(arbiter_allows=decision.allow_mining_sonar)

    def _poll_mining_sonar(self) -> None:
        """Ingest fresh UniverseHub ring asteroids and handle symmetrical ring entry/exit."""
        flight_allowed = self._is_mining_ring_flight_allowed()
        get_uni = getattr(self, '_latest_universe_snapshot', None)
        uni_snap = get_uni() if (flight_allowed and callable(get_uni)) else None
        local = getattr(uni_snap, 'local', None) if uni_snap is not None else None
        in_ring_now = bool(flight_allowed and local is not None and getattr(local, 'in_planetary_ring', False))
        prev_in_ring = bool(getattr(self, '_mining_sonar_in_ring', False))

        if not in_ring_now:
            if prev_in_ring:
                self._mining_sonar_in_ring = False
                self._last_mining_sonar_uni_gen = -1
                self._last_mining_sonar_excluded = frozenset()
                self._last_mining_sonar_active_hold = None
                sonar = getattr(self, 'mining_sonar', None)
                if sonar is not None:
                    sonar.update_asteroids((), in_ring=False, active_mining_persist_id=None)
                    self.state['mining_sonar'] = sonar.status()
                self._last_dashboard_sync_key = None
            return

        if not prev_in_ring:
            self._mining_sonar_in_ring = True
            self._last_dashboard_sync_key = None

        sonar = getattr(self, 'mining_sonar', None)
        if sonar is None:
            if not bool(getattr(self, '_mining_sonar_enabled', False)):
                return
            if bool(getattr(self, '_mining_sonar_error_announced', False)):
                return
            sonar = MiningSonarEngine()
            self.mining_sonar = sonar
            sonar.set_enabled(True)

        uni_gen = getattr(uni_snap, 'generation', None)
        if uni_gen is None:
            uni_gen = id(uni_snap)
        excluded = self._mining_sonar_excluded_ids()
        get_hold = getattr(self, '_active_mining_hold_id', None)
        active_hold = get_hold() if callable(get_hold) else None
        prev_gen = getattr(self, '_last_mining_sonar_uni_gen', -1)
        prev_excl = getattr(self, '_last_mining_sonar_excluded', frozenset())
        prev_hold = getattr(self, '_last_mining_sonar_active_hold', None)
        if uni_gen == prev_gen and excluded == prev_excl and active_hold == prev_hold:
            return

        self._last_mining_sonar_uni_gen = uni_gen
        self._last_mining_sonar_excluded = excluded
        self._last_mining_sonar_active_hold = active_hold

        ref_frame = None
        col_snap = getattr(self, '_latest_collision_snap', None)
        col_mono = float(getattr(self, '_latest_collision_snap_mono', 0.0) or 0.0)
        if col_snap is not None and col_mono > 0.0 and (time.monotonic() - col_mono) <= 2.5:
            ref_frame = build_mining_ref_frame_from_collision(col_snap)

        asteroids = tuple(getattr(local, 'asteroids', ()) or ())
        sonar.update_asteroids(
            asteroids,
            in_ring=True,
            ref_frame=ref_frame,
            excluded_persist_ids=excluded,
            active_mining_persist_id=active_hold,
        )
        self.state['mining_sonar'] = sonar.status()

    def _feed_mining_sonar_pose(self, col_snap: Any, *, from_callback: bool = False) -> None:
        """Reproject cached asteroids on every 20 Hz CollisionSpatialSnapshot pose tick."""
        sonar = getattr(self, 'mining_sonar', None)
        if sonar is None or not sonar.enabled:
            return
        if not bool(getattr(self, '_mining_sonar_in_ring', False)):
            return
        ref_frame = build_mining_ref_frame_from_collision(col_snap)
        if ref_frame is None:
            return
        if from_callback:
            sonar.update_pose(ref_frame)
            return
        excluded = self._mining_sonar_excluded_ids()
        get_hold = getattr(self, '_active_mining_hold_id', None)
        active_hold = get_hold() if callable(get_hold) else None
        sonar.update_pose(
            ref_frame,
            excluded_persist_ids=excluded,
            active_mining_persist_id=active_hold,
        )
        self.state['mining_sonar'] = sonar.status()

    def _persist_mining_sonar_setting(self, enabled: bool) -> None:
        project = getattr(self, 'project', None)
        if project is None:
            return
        try:
            cur = load_launcher_settings(project)
            if cur.mining_sonar_enabled != bool(enabled):
                save_launcher_settings(project, replace(cur, mining_sonar_enabled=bool(enabled)))
        except Exception:
            pass

    def _handle_mining_sonar_hotkey(self) -> None:
        """Toggle 3D Mining Asteroid Sonar via Left Alt+N with persistence and KO/EN speech."""
        if self._hotkey_out_of_game_blocked():
            return
        if self.engine is None:
            return

        want = not bool(getattr(self, '_mining_sonar_enabled', False))
        self._mining_sonar_enabled = want
        if want:
            if getattr(self, 'mining_sonar', None) is None:
                self.mining_sonar = MiningSonarEngine()
                self._mining_sonar_error_announced = False
            enabled = self.mining_sonar.set_enabled(True)
            if not enabled:
                self._mining_sonar_enabled = False
            elif isinstance(self.provider, UIProvider) and self._latest_universe_snapshot() is None:
                self.provider.request_universe_snapshot(timeout=0.35)
                if not self._refresh_owner_after_blocking_call():
                    return
        else:
            enabled = False
            if getattr(self, 'mining_sonar', None) is not None:
                self.mining_sonar.set_enabled(False)

        self._last_dashboard_sync_key = None
        self._poll_mining_sonar()
        self._sync_dashboard_context()

        sonar = getattr(self, 'mining_sonar', None)
        st = sonar.status() if sonar is not None else None
        backend_err = st.get('backend_error') if isinstance(st, dict) else None
        if enabled:
            in_ring = bool(st.get('in_ring', False)) if isinstance(st, dict) else False
            elig = int(st.get('eligible_count', 0) or 0) if isinstance(st, dict) else 0
            nearest_m = st.get('primary_surface_m') if isinstance(st, dict) else None
            dist_s = format_distance_m(nearest_m) if nearest_m is not None else ''
            if in_ring:
                holding_active = bool(st.get('active_mining_hold', False)) if isinstance(st, dict) else False
                if holding_active:
                    base_text = pick(
                        '채굴 소나 켜짐, 채굴 중인 소행성 조준 유지 중',
                        'Mining sonar on, holding aim on mining asteroid',
                    )
                    text = (
                        t('{base}, {dist}', '{base}, {dist}', base=base_text, dist=dist_s)
                        if dist_s
                        else base_text
                    )
                elif elig > 0:
                    base_text = (
                        pick(
                            '채굴 소나 켜짐, 미탐사 소행성 1개',
                            'Mining sonar on, 1 unprospected asteroid',
                        )
                        if elig == 1
                        else t(
                            '채굴 소나 켜짐, 미탐사 소행성 {count}개',
                            'Mining sonar on, {count} unprospected asteroids',
                            count=elig,
                        )
                    )
                    text = (
                        t('{base}, 최근접 {dist}', '{base}, nearest {dist}', base=base_text, dist=dist_s)
                        if dist_s
                        else base_text
                    )
                else:
                    text = pick(
                        '채굴 소나 켜짐, 주변에 미탐사 소행성 없음',
                        'Mining sonar on, no unprospected asteroids nearby',
                    )
            else:
                text = pick(
                    '채굴 소나 켜짐, 행성 고리 진입 시 작동합니다',
                    'Mining sonar on, active when inside a planetary ring',
                )
        elif backend_err:
            self._mining_sonar_error_announced = True
            text = pick(
                '채굴 소나 오디오를 시작할 수 없습니다.',
                'Could not start mining sonar audio.',
            )
        else:
            text = pick('채굴 소나 꺼짐', 'Mining sonar off')

        if st is not None:
            self.state['mining_sonar'] = st
        # L1 Speech-Before-Record: deliver player confirmation before disk persistence/recording.
        msg = self.engine.make_message(text, 55, f'hud:mining_sonar:{time.monotonic_ns()}', scope='hud_query')
        self.deliver([msg])
        if not backend_err:
            self._persist_mining_sonar_setting(enabled)
        self.record('system', 'mining_sonar_toggle', {
            'enabled': enabled,
            'text': text,
            'status': st,
        })

    def _try_mining_sonar_angle_readout(self) -> bool:
        """Handle Left Alt+G with live asteroid 3D bearing & distance while Mining Sonar is active."""
        sonar = getattr(self, 'mining_sonar', None)
        if sonar is None or not getattr(sonar, 'enabled', False):
            return False
        if self.engine is None or not self._is_mining_ring_flight_allowed():
            return False
        if (
            self._read_valid_state('warning.interdicted') is True
            or bool(getattr(self, '_escape_align_active', False))
        ):
            return False
        sync_rad = getattr(self, '_sync_latest_radar_from_provider', None)
        if callable(sync_rad):
            sync_rad(max_age_s=2.5)
        in_ring_now = self._mining_in_planetary_ring(refresh_from_provider=True)
        decision = self._evaluate_mining_arbiter_decision(
            docked_now=(self._read_valid_state('vehicle.docked') is True),
            landed_now=(self._read_valid_state('vehicle.landed') is True),
            supercruise_now=(self._read_valid_state('flight.supercruise') is True),
            fsd_jump_now=(self._read_valid_state('flight.fsd_jump') is True),
            glide_now=(self._read_valid_state('flight.glide_mode') is True),
            interdicted_now=(self._read_valid_state('warning.interdicted') is True),
            docking_comp_now=bool(getattr(self, '_docking_computer_active', False)),
            cargo_scoop_now=(self._read_valid_state('controls.cargo_scoop') is True),
            hardpoints_now=(self._read_valid_state('controls.hardpoints') is True),
            analysis_mode_now=(self._read_valid_state('controls.hud_analysis_mode') is True),
            in_danger_now=(self._read_valid_state('warning.danger') is True),
            in_ring_now=in_ring_now,
        )
        sonar.update_context(in_ring=in_ring_now, arbiter_allows=decision.allow_mining_sonar)
        prev_dec = getattr(self, '_last_beacon_mode_decision', None)
        if decision.is_mining or (prev_dec is not None and getattr(prev_dec, 'is_mining', False)):
            self._last_beacon_mode_decision = decision
        if not decision.is_mining:
            return False

        col_snap = getattr(self, '_latest_collision_snap', None)
        col_mono = float(getattr(self, '_latest_collision_snap_mono', 0.0) or 0.0)
        if col_snap is not None and col_mono > 0.0 and (time.monotonic() - col_mono) <= 2.5:
            self._feed_mining_sonar_pose(col_snap)
        primary, is_aimed, in_opt_range = sonar.primary_target()
        if primary is None:
            return False

        from native.scaleform.models import CompassSnapshot
        from ..enhanced_beacon import format_turn_directive

        cmp_snap = CompassSnapshot(
            active=True,
            in_front=primary.in_front,
            prev_dir=(1 if primary.in_front else 3),
            raw_x=int(round(primary.right_m)),
            raw_y=int(round(primary.up_m)),
            vector=primary.unit_vec,
            azimuth_deg=primary.azimuth_deg,
            elevation_deg=primary.elevation_deg,
            off_axis_deg=primary.off_axis_deg,
            aligned=is_aimed,
            validated=True,
            source='compass',
        )
        dist_s = format_distance_m(primary.surface_m)
        if getattr(primary, 'is_active_mining', False):
            label = (
                t('채굴 중인 소행성 {d}', 'Mining asteroid {d}', d=dist_s)
                if dist_s
                else pick('채굴 중인 소행성', 'Mining asteroid')
            )
        else:
            label = (
                t('미탐사 소행성 {d}', 'Unprospected asteroid {d}', d=dist_s)
                if dist_s
                else pick('미탐사 소행성', 'Unprospected asteroid')
            )
        text = format_turn_directive(cmp_snap, destination_name=label)
        if in_opt_range:
            text = f"{text}, {pick('적정 채굴 거리', 'optimal mining range')}"
        msg = self.engine.make_message(text, 55, f'hud:compass_angle:{time.monotonic_ns()}', scope='hud_query')
        self.deliver([msg])
        self.record('system', 'mining_sonar_angle_read', {
            'text': text,
            'surface_m': round(primary.surface_m, 1),
            'azimuth_deg': round(primary.azimuth_deg, 1),
            'elevation_deg': round(primary.elevation_deg, 1),
            'off_axis_deg': round(primary.off_axis_deg, 1),
            'in_front': primary.in_front,
            'is_aimed': is_aimed,
            'in_optimal_range': in_opt_range,
        })
        return True

    def _reset_mining_sonar_state(self, *, disable: bool = False) -> None:
        self._mining_sonar_in_ring = False
        self._last_mining_sonar_uni_gen = -1
        self._last_mining_sonar_excluded = frozenset()
        self._last_mining_sonar_active_hold = None
        if getattr(getattr(self, '_last_beacon_mode_decision', None), 'is_mining', False):
            self._last_beacon_mode_decision = None
        if disable:
            self._mining_sonar_enabled = False
        sonar = getattr(self, 'mining_sonar', None)
        if sonar is not None:
            sonar.reset()
            if disable:
                sonar.set_enabled(False)
            self.state['mining_sonar'] = sonar.status()

    def _close_mining_sonar(self) -> None:
        self._mining_sonar_in_ring = False
        self._last_mining_sonar_uni_gen = -1
        self._last_mining_sonar_excluded = frozenset()
        self._last_mining_sonar_active_hold = None
        self._mining_sonar_error_announced = False
        sonar = getattr(self, 'mining_sonar', None)
        if sonar is not None:
            try:
                sonar.close()
            except Exception:
                pass
            self.mining_sonar = None
