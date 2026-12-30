"""Read-only Odyssey on-foot 3D world, NavMesh, and PhysicsNavGrid reader mixin."""
from __future__ import annotations

import time

from ..product_provider import ProductContext


class HumanoidReaderMixin:
    """Mixin adding Odyssey on-foot HumanoidStateHub reads to ``_DefaultScaleformReader``."""

    def _ensure_humanoid_hub(self):
        if self._humanoid_hub is None:
            from native.hubs.humanoid_state import HumanoidStateHub

            self._humanoid_hub = HumanoidStateHub()
        return self._humanoid_hub

    def _invalidate_humanoid_hub(self, *, drop: bool = False) -> None:
        hub = getattr(self, '_humanoid_hub', None)
        if hub is not None:
            hub.invalidate()
            if drop:
                self._humanoid_hub = None

    def read_humanoid_state(
        self,
        context: ProductContext,
        *,
        status_hint=None,
        humanoid_hud=None,
        dialogue_subtitle: str = '',
        ship_world_pos=None,
        read_markers: bool = True,
        fast_pose_only: bool = False,
        tracked_entity_addr: int = 0,
    ):
        """Read Odyssey on-foot 3D world pose, targets, vitals, and optional HumanoidMarkersApp."""
        session, cache = self._ensure_session(context)
        hub = self._ensure_humanoid_hub()
        game = {
            'pid': context.pid,
            'creation': context.creation,
            'path': context.executable,
            'build_id': context.build_id,
        }
        prompt = None
        if read_markers:
            try:
                from native.hubs.scaleform.hud.humanoid_markers import read_humanoid_markers_hud

                prompt = read_humanoid_markers_hud(session, game=game, cache=cache)
            except Exception:
                prompt = None
        snap = None
        if fast_pose_only:
            snap = hub.read_fast_pose(
                session,
                game,
                status_hint=status_hint,
                humanoid_hud=humanoid_hud,
                dialogue_subtitle=dialogue_subtitle,
                interaction_prompt=prompt,
                tracked_entity_addr=tracked_entity_addr,
            )
        if snap is None:
            snap = hub.read_snapshot(
                session,
                game,
                status_hint=status_hint,
                humanoid_hud=humanoid_hud,
                dialogue_subtitle=dialogue_subtitle,
                interaction_prompt=prompt,
                ship_world_pos=ship_world_pos,
                tracked_entity_addr=tracked_entity_addr,
            )
        if snap is None:
            return None
        return snap, time.monotonic_ns()

    def read_humanoid_navmesh(
        self,
        context: ProductContext,
        *,
        player_pos: tuple[float, float, float] | None = None,
    ):
        """Read or reuse the cached live Detour v7 NavMesh graph on the collector thread."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_humanoid_hub()
        game = {
            'pid': context.pid,
            'creation': context.creation,
            'path': context.executable,
            'build_id': context.build_id,
        }
        graph = hub.read_navmesh(session, game, player_pos=player_pos)
        if graph is None:
            return None
        return graph, time.monotonic_ns()

    def read_humanoid_physics_grid(
        self,
        context: ProductContext,
        *,
        origin_world: tuple[float, float, float],
        right_world: tuple[float, float, float],
        up_world: tuple[float, float, float],
        forward_world: tuple[float, float, float],
        zone: str = '',
        anchor_points_world: tuple[tuple[float, float, float], ...] = (),
    ):
        """Read or reuse the cached live fPhysics 2.5D walkable heightfield on the collector thread."""
        session, _cache = self._ensure_session(context)
        hub = self._ensure_humanoid_hub()
        game = {
            'pid': context.pid,
            'creation': context.creation,
            'path': context.executable,
            'build_id': context.build_id,
        }
        grid = hub.read_physics_grid(
            session,
            game,
            origin_world=origin_world,
            right_world=right_world,
            up_world=up_world,
            forward_world=forward_world,
            zone=zone,
            anchor_points_world=anchor_points_world,
        )
        if grid is None:
            return None
        return grid, time.monotonic_ns()

    def invalidate_humanoid_physics_grid(self) -> None:
        if self._humanoid_hub is not None:
            self._humanoid_hub.invalidate_physics_grid()

    def has_pending_humanoid_physics_grid(self) -> bool:
        return bool(self._humanoid_hub is not None and self._humanoid_hub.has_pending_physics_grid())
