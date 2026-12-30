"""UIProvider telemetry monitoring controls and snapshot request/cache APIs."""
from __future__ import annotations

import time


class SnapshotsMixin:
    def current_focus_snapshot(self):
        """Return the latest read-only ``(UIFocusSnapshot | None, completed_ns | None)`` pair."""
        with self._lock:
            return self._current_snapshot, self._current_completed_ns

    def request_focus_refresh(self, *, timeout: float = 0.28):
        """Wake the idle UIProvider worker for one immediate focus read and return ``(snapshot, ts_ns)``."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return self._current_snapshot, self._current_completed_ns
            start_seq = getattr(self, '_focus_poll_seq', 0)
            done_ev = getattr(self, '_focus_refresh_done', None)
            if done_ev is not None:
                done_ev.clear()
            self._focus_refresh_requested = True
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if done_ev is not None:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                done_ev.wait(min(remaining, 0.05))
                with self._lock:
                    if (getattr(self, '_focus_poll_seq', 0) > start_seq
                            or self._cancel.is_set()
                            or (self._host_stop is not None and self._host_stop.is_set())):
                        break
                    done_ev.clear()
        return self.current_focus_snapshot()

    def request_hud_snapshot(self, *, topic: str = 'all', timeout: float = 0.8):
        """Request a fresh on-demand HUD telemetry snapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            self._hud_req_topic = topic
            self._hud_done_event.clear()
            self._hud_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._hud_done_event.wait(timeout):
            return self.latest_hud_snapshot(max_age_s=2.0, topic=topic)
        return self.latest_hud_snapshot(max_age_s=2.0, topic=topic)

    def latest_hud_snapshot(self, *, max_age_s: float = 2.0, topic: str | None = None):
        now_ns = time.monotonic_ns()
        max_age_ns = int(max_age_s * 1_000_000_000)
        with self._lock:
            if topic is None:
                snap = self._last_hud_snapshot
                ts = self._last_hud_ns
            else:
                entry = self._hud_cache.get(topic)
                valid_entry = entry if (entry is not None and 0 <= now_ns - entry[1] <= max_age_ns) else None
                if topic == 'all':
                    return valid_entry[0] if valid_entry is not None else None
                all_entry = self._hud_cache.get('all')
                valid_all = all_entry if (all_entry is not None and 0 <= now_ns - all_entry[1] <= max_age_ns) else None
                if valid_entry is not None and valid_all is not None:
                    return valid_all[0] if valid_all[1] > valid_entry[1] else valid_entry[0]
                if valid_entry is not None:
                    return valid_entry[0]
                if valid_all is not None:
                    return valid_all[0]
                return None
        if snap is None or ts is None:
            return None
        if 0 <= now_ns - ts <= max_age_ns:
            return snap
        return None

    def set_compass_streaming(self, enabled: bool, *, callback=None) -> None:
        """Enable or disable ~15 Hz compass polling on the single collector worker."""
        with self._lock:
            self._compass_streaming = bool(enabled)
            if callback is not None or not enabled:
                self._compass_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def set_hud_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 1.25,
        topic: str = 'distance',
    ) -> None:
        """Enable lightweight periodic HUD telemetry polling while flying."""
        clean_topic = topic if isinstance(topic, str) and topic.strip() else 'distance'
        with self._lock:
            self._hud_monitor_enabled = bool(enabled)
            self._hud_monitor_interval_s = max(0.35, float(interval_s))
            self._hud_monitor_topic = clean_topic
            if callback is not None or not enabled:
                self._hud_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def set_ship_computer_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 1.0,
    ) -> None:
        """Enable lightweight periodic CockpitInfoPanelApp ship computer monitoring."""
        with self._lock:
            self._sc_monitor_enabled = bool(enabled)
            self._sc_monitor_interval_s = max(0.4, float(interval_s))
            if callback is not None or not enabled:
                self._sc_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def reset_ship_computer_state(self) -> None:
        """Reset cached ship-computer log cursor across LoadGame / Died / Resurrect."""
        with self._lock:
            self._sc_last_log_index = None
            self._sc_reset_pending = True
            self._last_sc_snapshot = None
            self._last_sc_ns = None
            self._wake.set()

    def request_ship_computer_snapshot(self, *, timeout: float = 0.6):
        """Request one fresh ShipComputerSnapshot on the single collector worker.

        Returns the newly read snapshot only if a fresh read completed; returns ``None``
        on timeout or read failure so callers never replay a stale cached snapshot.
        """
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._sc_read_seq
            self._sc_done_event.clear()
            self._sc_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._sc_done_event.wait(timeout):
            return None
        with self._lock:
            if self._sc_read_seq <= start_seq:
                return None
            return self._last_sc_snapshot

    def latest_ship_computer_snapshot(self, *, max_age_s: float = 2.0):
        with self._lock:
            snap = self._last_sc_snapshot
            ts = self._last_sc_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def request_compass_snapshot(self, *, timeout: float = 0.5):
        """Request one immediate CompassSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            self._compass_done_event.clear()
            self._compass_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        self._compass_done_event.wait(timeout)
        return self.latest_compass_snapshot(max_age_s=1.5)

    def latest_compass_snapshot(self, *, max_age_s: float = 1.5):
        with self._lock:
            snap = self._last_compass_snapshot
            ts = self._last_compass_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def set_orbital_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 0.14,
    ) -> None:
        """Enable lightweight periodic OrbitalHudApp attitude/altitude polling near planets."""
        with self._lock:
            self._orbital_monitor_enabled = bool(enabled)
            self._orbital_monitor_interval_s = max(0.08, float(interval_s))
            if callback is not None or not enabled:
                self._orbital_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def request_orbital_snapshot(self, *, timeout: float = 0.6):
        """Request one fresh full OrbitalHudSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._orbital_read_seq
            self._orbital_done_event.clear()
            self._orbital_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._orbital_done_event.wait(timeout):
            return None
        with self._lock:
            if self._orbital_read_seq <= start_seq:
                return None
            return self._last_orbital_snapshot

    def latest_orbital_snapshot(self, *, max_age_s: float = 2.0, full_only: bool = False):
        with self._lock:
            snap = self._last_full_orbital_snapshot if full_only else self._last_orbital_snapshot
            ts = self._last_full_orbital_ns if full_only else self._last_orbital_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def set_docking_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 0.25,
    ) -> None:
        """Enable lightweight periodic pure-RPM DockingHudCtrl/ShipDockingComponent polling."""
        with self._lock:
            self._docking_monitor_enabled = bool(enabled)
            self._docking_monitor_interval_s = max(0.08, float(interval_s))
            if callback is not None or not enabled:
                self._docking_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def request_docking_snapshot(self, *, timeout: float = 0.6):
        """Request one fresh DockingPadSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._docking_read_seq
            self._docking_done_event.clear()
            self._docking_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._docking_done_event.wait(timeout):
            return None
        with self._lock:
            if self._docking_read_seq <= start_seq:
                return None
            return self._last_docking_snapshot

    def latest_docking_snapshot(self, *, max_age_s: float = 2.0):
        with self._lock:
            snap = self._last_docking_snapshot
            ts = self._last_docking_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def set_collision_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 0.28,
    ) -> None:
        """Enable lightweight periodic pure-RPM CollisionWarning + 3D transform polling."""
        with self._lock:
            self._collision_monitor_enabled = bool(enabled)
            self._collision_monitor_interval_s = max(0.05, float(interval_s))
            if callback is not None or not enabled:
                self._collision_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def latest_collision_snapshot(self, *, max_age_s: float = 2.0):
        with self._lock:
            snap = self._last_collision_snapshot
            ts = self._last_collision_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def set_radar_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 0.35,
    ) -> None:
        """Enable lightweight periodic pure-RPM RadarRenderSystem 3D radar polling."""
        with self._lock:
            self._radar_monitor_enabled = bool(enabled)
            self._radar_monitor_interval_s = max(0.05, float(interval_s))
            if callback is not None or not enabled:
                self._radar_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def latest_radar_snapshot_with_timestamp(self, *, max_age_s: float = 2.0):
        with self._lock:
            snap = self._last_radar_snapshot
            ts = self._last_radar_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap, ts
        return None

    def latest_radar_snapshot(self, *, max_age_s: float = 2.0):
        pair = self.latest_radar_snapshot_with_timestamp(max_age_s=max_age_s)
        return pair[0] if pair is not None else None

    def set_onfoot_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 0.24,
        fast_pose_interval_s: float | None = None,
        discovery_interval_s: float = 0.20,
        markers_interval_s: float = 0.06,
    ) -> None:
        """Enable 3-tier Odyssey on-foot polling (50 Hz fast pose, 5 Hz world discovery, 10-20 Hz markers)."""
        with self._lock:
            self._onfoot_monitor_enabled = bool(enabled)
            req_iv = float(interval_s)
            if fast_pose_interval_s is not None:
                self._onfoot_monitor_interval_s = max(0.020, float(fast_pose_interval_s))
            elif req_iv <= 0.025:
                self._onfoot_monitor_interval_s = max(0.020, req_iv)
            else:
                self._onfoot_monitor_interval_s = max(0.035, req_iv)
            self._onfoot_discovery_interval_s = max(0.10, float(discovery_interval_s))
            self._onfoot_markers_interval_s = max(0.05, min(0.10, float(markers_interval_s)))
            if callback is not None or not enabled:
                self._onfoot_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def set_onfoot_tracked_target(self, entity_addr: int | None) -> None:
        """Set the single active tracked target entity address for 50 Hz fast pose tracking."""
        val = int(entity_addr) if isinstance(entity_addr, int) and entity_addr > 0 else 0
        with self._lock:
            self._onfoot_tracked_entity_addr = val

    def set_onfoot_turning_fast(self, active: bool) -> None:
        """Isolate 1 ms 50 Hz fast pose reads from heavy discovery/markers during active turns (<= 0.45 s)."""
        want = bool(active)
        changed = False
        with self._lock:
            prev = bool(getattr(self, '_onfoot_turning_fast', False))
            if want != prev:
                self._onfoot_turning_fast = want
                self._onfoot_turning_fast_since = time.monotonic() if want else 0.0
                changed = True
            elif not want:
                self._onfoot_turning_fast_since = 0.0
        if changed:
            self._wake.set()

    def set_onfoot_elevator_active(self, active: bool) -> None:
        """Defer heavy Hangar PhysicsNavGrid rebuilds while elevator entry/exit guidance is active."""
        want = bool(active)
        released = False
        with self._lock:
            prev = bool(getattr(self, '_onfoot_elevator_active', False))
            if want != prev:
                self._onfoot_elevator_active = want
                released = bool(prev and not want)
        if released:
            self._wake.set()

    def request_humanoid_snapshot(self, *, timeout: float = 0.45):
        """Request one fresh HumanoidStateSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._onfoot_read_seq
            self._onfoot_done_event.clear()
            self._onfoot_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._onfoot_done_event.wait(timeout):
            return None
        with self._lock:
            if self._onfoot_read_seq <= start_seq:
                return None
            return self._last_humanoid_snapshot

    def latest_humanoid_snapshot(self, *, max_age_s: float = 2.5):
        with self._lock:
            snap = self._last_humanoid_snapshot
            ts = self._last_humanoid_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def latest_humanoid_navmesh(self):
        """Return the latest cached Detour v7 NavMeshGraph for the active on-foot zone (or None)."""
        with self._lock:
            return self._last_humanoid_navmesh

    def latest_humanoid_physics_grid(self):
        """Return the latest cached fPhysics 2.5D PhysicsNavGrid for non-NavMesh on-foot zones (or None)."""
        with self._lock:
            return self._last_humanoid_physics_grid

    def set_galaxy_map_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 0.16,
    ) -> None:
        """Enable lightweight periodic Galaxy Map camera and star polling while GuiFocus == 6."""
        with self._lock:
            self._galmap_monitor_enabled = bool(enabled)
            self._galmap_monitor_interval_s = max(0.15, float(interval_s))
            if callback is not None or not enabled:
                self._galmap_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def request_galaxy_map_snapshot(self, *, timeout: float = 1.2):
        """Request one fresh GalaxyMapSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._galmap_read_seq
            self._galmap_done_event.clear()
            self._galmap_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._galmap_done_event.wait(timeout):
            return self.latest_galaxy_map_snapshot(max_age_s=60.0)
        with self._lock:
            if self._galmap_read_seq <= start_seq:
                return None
            return self._last_galmap_snapshot

    def latest_galaxy_map_snapshot(self, *, max_age_s: float = 60.0):
        """Return latest cached GalaxyMapSnapshot if younger than ``max_age_s``."""
        with self._lock:
            snap = self._last_galmap_snapshot
            ts = self._last_galmap_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def request_galaxy_map_camera(self, *, timeout: float = 0.30):
        """Request one fast camera-only GalaxyMapCameraView (no star-buffer scan)."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            req_ev = getattr(self, '_galmap_cam_req_event', None)
            done_ev = getattr(self, '_galmap_cam_done_event', None)
            if req_ev is None or done_ev is None:
                return None
            start_seq = getattr(self, '_galmap_cam_read_seq', 0)
            done_ev.clear()
            req_ev.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not done_ev.wait(timeout):
            return None
        with self._lock:
            if getattr(self, '_galmap_cam_read_seq', 0) <= start_seq:
                return None
            return getattr(self, '_last_galmap_cam', None)

    def set_combat_survival_monitoring(
        self,
        enabled: bool,
        *,
        callback=None,
        interval_s: float = 0.9,
        read_combat: bool = True,
    ) -> None:
        """Enable lightweight periodic CombatHudSnapshot & SurvivalHudSnapshot polling."""
        with self._lock:
            self._cs_monitor_enabled = bool(enabled)
            self._cs_monitor_interval_s = max(0.25, float(interval_s))
            self._cs_monitor_read_combat = bool(read_combat)
            if callback is not None or not enabled:
                self._cs_monitor_callback = callback if enabled else None
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()

    def request_combat_snapshot(self, *, timeout: float = 0.6):
        """Request one fresh CombatHudSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._combat_read_seq
            self._combat_done_event.clear()
            self._combat_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._combat_done_event.wait(timeout):
            return None
        with self._lock:
            if self._combat_read_seq <= start_seq:
                return None
            return self._last_combat_snapshot

    def latest_combat_snapshot(self, *, max_age_s: float = 2.5):
        with self._lock:
            snap = self._last_combat_snapshot
            ts = self._last_combat_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def request_survival_snapshot(self, *, timeout: float = 0.6):
        """Request one fresh SurvivalHudSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._survival_read_seq
            self._survival_done_event.clear()
            self._survival_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._survival_done_event.wait(timeout):
            return None
        with self._lock:
            if self._survival_read_seq <= start_seq:
                return None
            return self._last_survival_snapshot

    def latest_survival_snapshot(self, *, max_age_s: float = 2.5):
        with self._lock:
            snap = self._last_survival_snapshot
            ts = self._last_survival_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def latest_data_flow_snapshot(self, *, max_age_s: float = 15.0):
        """Return latest read-only DataFlowSnapshot from DataFlowHub (or None if stale)."""
        with self._lock:
            snap = self._last_data_flow_snapshot
            ts = self._last_data_flow_ns
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def query_data_flow(self, domain: str, *, max_age_s: float = 15.0):
        """Query a single domain view from the latest DataFlowSnapshot."""
        snap = self.latest_data_flow_snapshot(max_age_s=max_age_s)
        if snap is None:
            return None
        return snap.query(domain)

    def drain_data_flow_events(self) -> list:
        """Drain all pending native state-delta events produced by DataFlowHub."""
        with self._lock:
            out = list(self._data_flow_events)
            self._data_flow_events.clear()
            return out

    def request_universe_snapshot(self, *, force_macro: bool = False, timeout: float = 0.8):
        """Request one fresh 2-tier UniverseSnapshot on the single collector worker."""
        with self._lock:
            thread = self._thread
            if (thread is None or not thread.is_alive() or self._cancel.is_set()
                    or (self._host_stop is not None and self._host_stop.is_set())):
                return None
            start_seq = self._universe_read_seq
            self._universe_req_force_macro = bool(force_macro)
            self._universe_done_event.clear()
            self._universe_req_event.set()
            self._wake.set()
        if self._input_gate is not None:
            self._input_gate.wake_waiters()
        if not self._universe_done_event.wait(timeout):
            return self.latest_universe_snapshot(max_age_s=15.0)
        with self._lock:
            if self._universe_read_seq <= start_seq:
                return self.latest_universe_snapshot(max_age_s=15.0)
            return self._last_universe_snapshot

    def latest_universe_snapshot(self, *, max_age_s: float = 15.0):
        """Return latest read-only UniverseSnapshot from UniverseHub (or None if stale)."""
        lock = getattr(self, '_lock', None)
        if lock is None:
            return None
        with lock:
            snap = getattr(self, '_last_universe_snapshot', None)
            ts = getattr(self, '_last_universe_ns', None)
        if snap is None or ts is None:
            return None
        if 0 <= time.monotonic_ns() - ts <= int(max_age_s * 1_000_000_000):
            return snap
        return None

    def query_universe(self, domain: str, *, max_age_s: float = 15.0):
        """Query a single domain view from the latest UniverseSnapshot."""
        snap = self.latest_universe_snapshot(max_age_s=max_age_s)
        if snap is None:
            return None
        return snap.query(domain)

    def drain_universe_events(self) -> list:
        """Drain all pending spatial-transition events produced by UniverseHub."""
        with self._lock:
            out = list(self._universe_events)
            self._universe_events.clear()
            return out
