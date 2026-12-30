"""Shared Layer 1 stdlib-only dataclasses for Odyssey on-foot HUD/world boundaries.

Lives in ``native/core`` so ``native/hubs/scaleform`` and ``native/hubs/humanoid_state``
share the exact same ``OnFootInteractionPrompt`` contract with zero cross-hub imports
and without pulling ``native.hubs.scaleform`` into cold runtime imports.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class OnFootInteractionPrompt:
    """Live proximity interaction prompt extracted from ``HumanoidMarkersApp``."""

    object_name: str = ''
    action_text: str = ''
    binding_text: str = ''
    in_interact_range: bool = False
    vendor_name: str = ''
    vendor_class: str = ''
    from_character_marker: bool = False

    @property
    def signature(self) -> tuple[str, str, str, bool]:
        return (self.object_name, self.action_text, self.binding_text, self.in_interact_range)

    @property
    def is_empty(self) -> bool:
        return not (self.object_name or self.action_text or self.binding_text)
