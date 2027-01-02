"""Scaleform HUD readers and formatters (telemetry, compass, orbital, ship computer, combat, survival)."""
from __future__ import annotations

from native.hubs.scaleform.hud.combat import WEAPON_STATES, read_combat_hud
from native.hubs.scaleform.hud.compass import read_compass_state
from native.hubs.scaleform.hud.compass_math import (
    CARGO_SCOOP_ALIGN_ENTER_DEG,
    CARGO_SCOOP_CAPTURE_CONE_DEG,
    COMPASS_ALIGN_ENTER_DEG,
    COMPASS_RADIUS_TWIPS,
    cargo_scoop_exit_vector_from_twips,
    cargo_scoop_vector_from_twips,
    compass_vector_from_twips,
    format_compass_direction,
    location_pointer_vector_from_deg,
)
from native.hubs.scaleform.hud.orbital import (
    LANDING_GUIDE_STATES,
    format_heading_korean,
    format_orbital_hud,
    format_pitch_korean,
    format_roll_korean,
    normalize_angle_180,
    orbital_is_level,
    parse_gravity_g,
    read_orbital_hud,
)
from native.hubs.scaleform.hud.saa import (
    SaaHudSnapshot,
    classify_saa_angle_text,
    classify_saa_status_text,
    extrapolate_incidence_deg,
    interpolate_angle_to_px,
    interpolate_incidence_deg,
    read_saa_hud,
)
from native.hubs.scaleform.hud.ship_computer import read_ship_computer_hud
from native.hubs.scaleform.hud.survival import read_survival_hud
from native.hubs.scaleform.hud.telemetry import (
    HUD_TELEMETRY_ROOTS,
    read_hud_telemetry,
)
from native.hubs.scaleform.hud.telemetry_format import (
    format_distance_value,
    format_hud_telemetry,
    format_speed_value,
    format_throttle_value,
    hud_is_reversing,
)

__all__ = [
    'CARGO_SCOOP_ALIGN_ENTER_DEG',
    'CARGO_SCOOP_CAPTURE_CONE_DEG',
    'COMPASS_ALIGN_ENTER_DEG',
    'COMPASS_RADIUS_TWIPS',
    'HUD_TELEMETRY_ROOTS',
    'LANDING_GUIDE_STATES',
    'cargo_scoop_exit_vector_from_twips',
    'cargo_scoop_vector_from_twips',
    'compass_vector_from_twips',
    'format_compass_direction',
    'format_distance_value',
    'format_heading_korean',
    'format_hud_telemetry',
    'format_orbital_hud',
    'format_pitch_korean',
    'format_roll_korean',
    'format_speed_value',
    'format_throttle_value',
    'hud_is_reversing',
    'location_pointer_vector_from_deg',
    'normalize_angle_180',
    'orbital_is_level',
    'parse_gravity_g',
    'read_compass_state',
    'read_hud_telemetry',
    'WEAPON_STATES',
    'SaaHudSnapshot',
    'classify_saa_angle_text',
    'classify_saa_status_text',
    'extrapolate_incidence_deg',
    'interpolate_angle_to_px',
    'interpolate_incidence_deg',
    'read_combat_hud',
    'read_orbital_hud',
    'read_saa_hud',
    'read_ship_computer_hud',
    'read_survival_hud',
]
