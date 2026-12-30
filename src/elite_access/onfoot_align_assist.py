"""Backward-compatible wrapper delegating on-foot steering helpers to ``onfoot_steering.py``."""
from __future__ import annotations

from elite_access.onfoot_steering import (
    DAMPER_GAP_S,
    DAMPER_HOLD_INIT_PITCH_S,
    DAMPER_HOLD_INIT_YAW_S,
    DAMPER_HOLD_MAX_GAP_S,
    DAMPER_HOLD_MAX_YAW_S,
    DAMPER_HOLD_MIN_GAP_S,
    DAMPER_HOLD_MIN_YAW_S,
    DAMPER_PULSE_PITCH_S,
    DAMPER_PULSE_YAW_S,
    DAMPER_TARGET_HIGH_DPS,
    DAMPER_TARGET_LOW_DPS,
    DAMPER_TARGET_YAW_DPS,
    DEFAULT_ONFOOT_TURN_KEYS,
    DEFAULT_ONFOOT_YAW_KEYS,
    ONFOOT_CAPTURE_CONE_DEG,
    ONFOOT_FRESH_TARGET_MAX_AGE_S,
    ONFOOT_HUMAN_IDLE_DELAY_S,
    ONFOOT_PULSE_MAX_S,
    ONFOOT_PULSE_MIN_S,
    ONFOOT_PULSE_SETTLE_S,
    ONFOOT_SETTLE_DEADZONE_DEG,
    ONFOOT_STALL_BACKOFF_S,
    ONFOOT_STALL_LIMIT,
    OnFootSteeringAssist,
    compute_damper_pulse_timing,
    compute_onfoot_align_pulse,
    compute_pose_yaw_deg,
    resolve_onfoot_move_vks,
    resolve_onfoot_repeat_vks,
    resolve_onfoot_turn_keys,
    resolve_onfoot_turn_vk_map,
    resolve_onfoot_walk_vks,
    resolve_onfoot_yaw_keys,
)


class OnFootAlignAssist(OnFootSteeringAssist):
    """Backward-compatible alias preserving legacy magnetic settle opt-in for existing callers/tests."""

    def __init__(self, *args, allow_legacy_settle: bool = True, **kwargs) -> None:
        super().__init__(*args, allow_legacy_settle=allow_legacy_settle, **kwargs)


__all__ = [
    'DAMPER_GAP_S',
    'DAMPER_HOLD_INIT_PITCH_S',
    'DAMPER_HOLD_INIT_YAW_S',
    'DAMPER_HOLD_MAX_GAP_S',
    'DAMPER_HOLD_MAX_YAW_S',
    'DAMPER_HOLD_MIN_GAP_S',
    'DAMPER_HOLD_MIN_YAW_S',
    'DAMPER_PULSE_PITCH_S',
    'DAMPER_PULSE_YAW_S',
    'DAMPER_TARGET_HIGH_DPS',
    'DAMPER_TARGET_LOW_DPS',
    'DAMPER_TARGET_YAW_DPS',
    'DEFAULT_ONFOOT_TURN_KEYS',
    'DEFAULT_ONFOOT_YAW_KEYS',
    'ONFOOT_CAPTURE_CONE_DEG',
    'ONFOOT_FRESH_TARGET_MAX_AGE_S',
    'ONFOOT_HUMAN_IDLE_DELAY_S',
    'ONFOOT_PULSE_MAX_S',
    'ONFOOT_PULSE_MIN_S',
    'ONFOOT_PULSE_SETTLE_S',
    'ONFOOT_SETTLE_DEADZONE_DEG',
    'ONFOOT_STALL_BACKOFF_S',
    'ONFOOT_STALL_LIMIT',
    'OnFootAlignAssist',
    'OnFootSteeringAssist',
    'compute_damper_pulse_timing',
    'compute_onfoot_align_pulse',
    'compute_pose_yaw_deg',
    'resolve_onfoot_move_vks',
    'resolve_onfoot_repeat_vks',
    'resolve_onfoot_turn_keys',
    'resolve_onfoot_turn_vk_map',
    'resolve_onfoot_walk_vks',
    'resolve_onfoot_yaw_keys',
]
