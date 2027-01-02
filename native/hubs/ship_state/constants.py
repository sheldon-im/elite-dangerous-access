"""Verified Cobra Ship Entity build pool tables, struct offsets, and low-level decoders."""
from __future__ import annotations

import math
import re
import struct

from elite_access.native_client import NativeReadError
from native.core.build_profiles import (
    resolve_body_physics_offsets,
    resolve_cargo_bay_offsets,
    resolve_cockpit_hud_offsets,
    resolve_location_targeting_offsets,
)
from native.core.location_types import (
    LOCATION_TARGET_TYPE_NAMES,
    LT_TYPE_BELT_CLUSTER,
    LT_TYPE_COMET,
    LT_TYPE_CONFLICT_ZONE,
    LT_TYPE_CONSTRUCTION_SITE,
    LT_TYPE_CORIOLIS_STARPORT,
    LT_TYPE_FLEET_CARRIER,
    LT_TYPE_INSTALLATION_OR_OUTPOST,
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_MEGASHIP,
    LT_TYPE_NAV_BEACON,
    LT_TYPE_NEARBY_SYSTEM,
    LT_TYPE_ORBIS_OCELLUS_STARPORT,
    LT_TYPE_OUTPOST,
    LT_TYPE_PLANET,
    LT_TYPE_RES_SITE,
    LT_TYPE_RING_OR_BELT,
    LT_TYPE_STAR,
    LT_TYPE_STARPORT_GENERIC,
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
    LT_TYPE_USS_SIGNAL,
    is_orbital_station_target_type,
    is_planetary_body_target_type,
    is_ring_or_res_target_type,
    is_star_or_jump_target_type,
    is_surface_settlement_or_port,
    is_surface_target_type,
    split_body_address,
)
from native.core.memory import (
    _COMP_ENTITY_OFFSET,
    _MAX_SLAB_SCAN_BYTES,
    _MIN_SLAB_SCAN_BYTES,
    _RE_SYSTEM_NAME_TOKEN,
    _SLAB_SIZE_HDR_OFFSET,
    _SUB_OFF,
    _decode_cobra_ref_string_raw,
    _is_plausible_user_ptr,
    _packet_invalidated,
    _parse_system_name_token,
    _read_batch_chunked,
    _read_cobra_ref_string,
    _read_cobra_ref_strings_batch,
    _rethrow_if_packet_dead,
    decode_cobra_xor_bool,
    decode_cobra_xor_float,
)
from native.core.pools import CobraComponentPoolSpec
from native.core.profile_resolvers import (
    _CDC_MODULE_MGR_OFF,
    _MM_IF_VT_BASELINE,
    _MM_IF_VT_BY_BUILD,
    resolve_mm_if_vt,
    resolve_pool_specs,
    resolve_scalar,
    snapshot_baseline,
)
from native.collector.packet_session import PacketAnchorChanged


# Verified 1-hop Cobra `.data` component pools hanging off the Player Ship Entity,
# Player Cockpit Entity, and active Location Entity (Odyssey 4.4.2.1 build ed5a8f8c...).
KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD: dict[str, tuple[CobraComponentPoolSpec, ...]] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': (
        # Player Ship core physics, collision & docking
        CobraComponentPoolSpec('ShipPhysicsComponent', 0x5FAAE10, vtable_rva=0x5317808),
        CobraComponentPoolSpec('CollisionWarning', 0x5FA6FD0, vtable_rva=0x5337868),
        CobraComponentPoolSpec('ShipDockingComponent', 0x5FAA2A0, vtable_rva=0x5315BF8),
        CobraComponentPoolSpec('ShipControl', 0x5FA5F90, vtable_rva=0x53142C8),
        CobraComponentPoolSpec('EngineSystem', 0x5FA7FC0, vtable_rva=0x533AA10),
        CobraComponentPoolSpec('ShipMassComponent', 0x5FAA960, vtable_rva=0x5317188),
        CobraComponentPoolSpec('ShipStateComponent', 0x5FAB400, vtable_rva=0x5318B90),
        CobraComponentPoolSpec('SpaceShip', 0x5FAB5E0, vtable_rva=0x532A0A0),
        # Fuel, heat, cargo, defence & survival
        CobraComponentPoolSpec('FuelManager', 0x5FD01E0, vtable_rva=0x550E778),
        CobraComponentPoolSpec('VesselHeatComponent', 0x5FAA860, vtable_rva=0x532DA08),
        CobraComponentPoolSpec('CargoBuckets', 0x5FA49D0, vtable_rva=0x530B728),
        CobraComponentPoolSpec('DefenceSystem', 0x5FA7A20, vtable_rva=0x53387D8),
        CobraComponentPoolSpec('ShipPersonalisationComponent', 0x5FAAF30, vtable_rva=0x5317D78),
        CobraComponentPoolSpec('ScanWarning', 0x5FA9CD0, vtable_rva=0x5329758),
        CobraComponentPoolSpec('CausticDamageManager', 0x5FCF8C0, vtable_rva=0x550CB20),
        CobraComponentPoolSpec('ShipNightVision', 0x5FAAA50, vtable_rva=0x5317480),
        CobraComponentPoolSpec('FuelScoopModuleComponent', 0x5FA80B0, vtable_rva=0x533B3C0),
        # FSD, targeting, assists & planetary landing
        CobraComponentPoolSpec('ShipHyperdriveComponent', 0x5F2F040, vtable_rva=0x5316CC8),
        CobraComponentPoolSpec('DockingComputer', 0x5F47EF0, vtable_rva=0x5165118),
        CobraComponentPoolSpec('AutoCruise', 0x5F47C20, vtable_rva=0x51646D0),
        CobraComponentPoolSpec('TargettingSystem', 0x5FABD60, vtable_rva=0x532B5F0),
        CobraComponentPoolSpec('LocationTargetingSystem', 0x5FA8B00, vtable_rva=0x533FEC8),
        CobraComponentPoolSpec('VesselAltitudeComponent', 0x5FAB120, vtable_rva=0x532D3F8),
        CobraComponentPoolSpec('TerrainLandingEvaluationComponent', 0x5FC3800, vtable_rva=0x537E1D8),
        CobraComponentPoolSpec('ShipDockingOffencesComponent', 0x5FAA3B0, vtable_rva=0x53161B0),
        # Player Cockpit entity components
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x5FACE40, vtable_rva=0x533AEF0),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x5FB8990, vtable_rva=0x5352858),
        CobraComponentPoolSpec('CockpitInterdictionComponent', 0x5FB85D0, vtable_rva=0x5351D40),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x5FB8120, vtable_rva=0x5351798),
        CobraComponentPoolSpec('CockpitDataComponent', 0x5FA6E30, vtable_rva=0x5336728),
    ),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': (
        # Player Ship core physics, collision & docking
        CobraComponentPoolSpec('ShipPhysicsComponent', 0x60710A0, vtable_rva=0x53CA100),
        CobraComponentPoolSpec('CollisionWarning', 0x606D260, vtable_rva=0x53EA7D0),
        CobraComponentPoolSpec('ShipDockingComponent', 0x6070620, vtable_rva=0x53C84F8),
        CobraComponentPoolSpec('ShipControl', 0x606C220, vtable_rva=0x53C6BD8),
        CobraComponentPoolSpec('EngineSystem', 0x606E250, vtable_rva=0x53ED990),
        CobraComponentPoolSpec('ShipMassComponent', 0x6070CE0, vtable_rva=0x53C9A98),
        CobraComponentPoolSpec('ShipStateComponent', 0x6071690, vtable_rva=0x53CB4B0),
        CobraComponentPoolSpec('SpaceShip', 0x6071870, vtable_rva=0x53DCE58),
        # Fuel, heat, cargo, defence & survival
        CobraComponentPoolSpec('FuelManager', 0x6096DF0, vtable_rva=0x55C5AC0),
        CobraComponentPoolSpec('VesselHeatComponent', 0x6070BE0, vtable_rva=0x53E0B30),
        CobraComponentPoolSpec('CargoBuckets', 0x606AC40, vtable_rva=0x53BDF30),
        CobraComponentPoolSpec('DefenceSystem', 0x606DCB0, vtable_rva=0x53EB748),
        CobraComponentPoolSpec('ShipPersonalisationComponent', 0x60711C0, vtable_rva=0x53CA6A0),
        CobraComponentPoolSpec('ScanWarning', 0x6070050, vtable_rva=0x53DC4F8),
        CobraComponentPoolSpec('CausticDamageManager', 0x60965C0, vtable_rva=0x55C40E0),
        CobraComponentPoolSpec('ShipNightVision', 0x6070DD0, vtable_rva=0x53C9D90),
        CobraComponentPoolSpec('FuelScoopModuleComponent', 0x606E340, vtable_rva=0x53EE350),
        # FSD, targeting, assists & planetary landing
        CobraComponentPoolSpec('ShipHyperdriveComponent', 0x5FF4700, vtable_rva=0x53C95D8),
        CobraComponentPoolSpec('DockingComputer', 0x600DA80, vtable_rva=0x5215070),
        CobraComponentPoolSpec('AutoCruise', 0x600D7B0, vtable_rva=0x5214608),
        CobraComponentPoolSpec('TargettingSystem', 0x6071FF0, vtable_rva=0x53DE3A8),
        CobraComponentPoolSpec('LocationTargetingSystem', 0x606ED90, vtable_rva=0x53F2E68),
        CobraComponentPoolSpec('VesselAltitudeComponent', 0x60713B0, vtable_rva=0x53E0270),
        CobraComponentPoolSpec('TerrainLandingEvaluationComponent', 0x608A400, vtable_rva=0x5432C60),
        CobraComponentPoolSpec('ShipDockingOffencesComponent', 0x6070730, vtable_rva=0x53C8AB0),
        # Player Cockpit entity components
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x60730D0, vtable_rva=0x53EDE80),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x607F1C0, vtable_rva=0x5405EE8),
        CobraComponentPoolSpec('CockpitInterdictionComponent', 0x607EE00, vtable_rva=0x54053D0),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x607E950, vtable_rva=0x5404E28),
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0C0, vtable_rva=0x53E9660),
        # Mining & limpet controller components (verified live on build 337337)
        CobraComponentPoolSpec('ShipMiningComponent', 0x604F540, vtable_rva=0x530DC00),
        CobraComponentPoolSpec('DroneControlModuleComponent', 0x606E070, vtable_rva=0x53EC860),
    ),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': (
        # Player Ship core physics, collision & docking
        CobraComponentPoolSpec('ShipPhysicsComponent', 0x60710A0, vtable_rva=0x53CA268),
        CobraComponentPoolSpec('CollisionWarning', 0x606D260, vtable_rva=0x53EAA18),
        CobraComponentPoolSpec('ShipDockingComponent', 0x6070620, vtable_rva=0x53C8660),
        CobraComponentPoolSpec('ShipControl', 0x606C220, vtable_rva=0x53C6D40),
        CobraComponentPoolSpec('EngineSystem', 0x606E250, vtable_rva=0x53EDBD0),
        CobraComponentPoolSpec('ShipMassComponent', 0x6070CE0, vtable_rva=0x53C9C00),
        CobraComponentPoolSpec('ShipStateComponent', 0x6071690, vtable_rva=0x53CB618),
        CobraComponentPoolSpec('SpaceShip', 0x6071870, vtable_rva=0x53DD0A0),
        # Fuel, heat, cargo, defence & survival
        CobraComponentPoolSpec('FuelManager', 0x6096DF0, vtable_rva=0x55C5D10),
        CobraComponentPoolSpec('VesselHeatComponent', 0x6070BE0, vtable_rva=0x53E0D70),
        CobraComponentPoolSpec('CargoBuckets', 0x606AC40, vtable_rva=0x53BE0A0),
        CobraComponentPoolSpec('DefenceSystem', 0x606DCB0, vtable_rva=0x53EB988),
        CobraComponentPoolSpec('ShipPersonalisationComponent', 0x60711C0, vtable_rva=0x53CA808),
        CobraComponentPoolSpec('ScanWarning', 0x6070050, vtable_rva=0x53DC738),
        CobraComponentPoolSpec('CausticDamageManager', 0x60965C0, vtable_rva=0x55C4330),
        CobraComponentPoolSpec('ShipNightVision', 0x6070DD0, vtable_rva=0x53C9EF8),
        CobraComponentPoolSpec('FuelScoopModuleComponent', 0x606E430, vtable_rva=0x53EE918),
        # FSD, targeting, assists & planetary landing
        CobraComponentPoolSpec('ShipHyperdriveComponent', 0x5FF4700, vtable_rva=0x53C9740),
        CobraComponentPoolSpec('DockingComputer', 0x600DA80, vtable_rva=0x5215120),
        CobraComponentPoolSpec('AutoCruise', 0x600D7B0, vtable_rva=0x52146B8),
        CobraComponentPoolSpec('TargettingSystem', 0x6071FF0, vtable_rva=0x53DE5F0),
        CobraComponentPoolSpec('LocationTargetingSystem', 0x606ED90, vtable_rva=0x53F30A8),
        CobraComponentPoolSpec('VesselAltitudeComponent', 0x60713B0, vtable_rva=0x53E04B0),
        CobraComponentPoolSpec('TerrainLandingEvaluationComponent', 0x608A400, vtable_rva=0x5432EB0),
        CobraComponentPoolSpec('ShipDockingOffencesComponent', 0x6070730, vtable_rva=0x53C8C18),
        # Player Cockpit entity components
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x60730D0, vtable_rva=0x53EE0C0),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x607F1C0, vtable_rva=0x5406138),
        CobraComponentPoolSpec('CockpitInterdictionComponent', 0x607EE00, vtable_rva=0x5405620),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x607E950, vtable_rva=0x5405078),
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0C0, vtable_rva=0x53E98A8),
    ),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': (
        # Player Ship core physics, collision & docking
        CobraComponentPoolSpec('ShipPhysicsComponent', 0x60710B0, vtable_rva=0x53CA318),
        CobraComponentPoolSpec('CollisionWarning', 0x606D270, vtable_rva=0x53EAAC8),
        CobraComponentPoolSpec('ShipDockingComponent', 0x6070630, vtable_rva=0x53C8710),
        CobraComponentPoolSpec('ShipControl', 0x606C230, vtable_rva=0x53C6DF0),
        CobraComponentPoolSpec('EngineSystem', 0x606E260, vtable_rva=0x53EDC80),
        CobraComponentPoolSpec('ShipMassComponent', 0x6070CF0, vtable_rva=0x53C9CB0),
        CobraComponentPoolSpec('ShipStateComponent', 0x60716A0, vtable_rva=0x53CB6C8),
        CobraComponentPoolSpec('SpaceShip', 0x6071880, vtable_rva=0x53DD150),
        # Fuel, heat, cargo, defence & survival
        CobraComponentPoolSpec('FuelManager', 0x6096E00, vtable_rva=0x55C5D70),
        CobraComponentPoolSpec('VesselHeatComponent', 0x6070BF0, vtable_rva=0x53E0E20),
        CobraComponentPoolSpec('CargoBuckets', 0x606AC50, vtable_rva=0x53BE150),
        CobraComponentPoolSpec('DefenceSystem', 0x606DCC0, vtable_rva=0x53EBA38),
        CobraComponentPoolSpec('ShipPersonalisationComponent', 0x60711D0, vtable_rva=0x53CA8B8),
        CobraComponentPoolSpec('ScanWarning', 0x6070060, vtable_rva=0x53DC7E8),
        CobraComponentPoolSpec('CausticDamageManager', 0x60965D0, vtable_rva=0x55C4390),
        CobraComponentPoolSpec('ShipNightVision', 0x6070DE0, vtable_rva=0x53C9FA8),
        CobraComponentPoolSpec('FuelScoopModuleComponent', 0x606E440, vtable_rva=0x53EE9C8),
        # FSD, targeting, assists & planetary landing
        CobraComponentPoolSpec('ShipHyperdriveComponent', 0x5FF4700, vtable_rva=0x53C97F0),
        CobraComponentPoolSpec('DockingComputer', 0x600DA80, vtable_rva=0x52151A0),
        CobraComponentPoolSpec('AutoCruise', 0x600D7B0, vtable_rva=0x5214738),
        CobraComponentPoolSpec('TargettingSystem', 0x6072000, vtable_rva=0x53DE6A0),
        CobraComponentPoolSpec('LocationTargetingSystem', 0x606EDA0, vtable_rva=0x53F3158),
        CobraComponentPoolSpec('VesselAltitudeComponent', 0x60713C0, vtable_rva=0x53E0560),
        CobraComponentPoolSpec('TerrainLandingEvaluationComponent', 0x608A410, vtable_rva=0x5432F50),
        CobraComponentPoolSpec('ShipDockingOffencesComponent', 0x6070740, vtable_rva=0x53C8CC8),
        CobraComponentPoolSpec('CruiseModeComponent', 0x606D630, vtable_rva=0x53F0D40),
        CobraComponentPoolSpec('SpaceLocationComponent', 0x60A7000, vtable_rva=0x55F5900),
        # Player Cockpit entity components
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x60730E0, vtable_rva=0x53EE170),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x607F1D0, vtable_rva=0x54061D8),
        CobraComponentPoolSpec('CockpitInterdictionComponent', 0x607EE10, vtable_rva=0x54056C0),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x607E960, vtable_rva=0x5405118),
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0D0, vtable_rva=0x53E9958),
        # Mining & limpet controller components (PE64-verified on patch 4.5.0.2)
        CobraComponentPoolSpec('ShipMiningComponent', 0x604F550, vtable_rva=0x530DD80),
        CobraComponentPoolSpec('DroneControlModuleComponent', 0x606E080, vtable_rva=0x53ECB50),
    ),
}
_SHIP_POOLS_BASELINE = snapshot_baseline(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD)

# Verified component domain-interface offset (+0x58 on Cobra ship components)
# (_COMP_ENTITY_OFFSET and _SUB_OFF imported from native.core.memory)

# Verified build-bound sub-interface vtable RVAs & field offsets (ed5a8f8c...)
_FUEL_MAIN_CAP_OFF = _SUB_OFF + 0x110
_FUEL_MAIN_CUR_OFF = _SUB_OFF + 0x130
_FUEL_RES_CAP_OFF = _SUB_OFF + 0x150
_FUEL_RES_CUR_OFF = _SUB_OFF + 0x170
_FUEL_BURN_F64_OFF = _SUB_OFF + 0x1E8

_HEAT_RATIO_OFF = 0x188
# CockpitHUD::UpdateHeat passes (raw / 3.5, 1.5 / 3.5, 2.5 / 3.5) to Scaleform SetHeat;
# Scaleform renders (arg1 / arg2) * 100%, so raw capacity ratio 1.5 == 100% HUD heat.
_HEAT_HUD_CAPACITY_SCALE = 1.5
_HEAT_MGR_PTR_OFF = 0xC8
_HEAT_MGR_CUR_OFF = 0x138
_HEAT_MGR_MAX_OFF = 0x158
_HEAT_MGR_VT_BY_BUILD = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': 0x550F3E8,
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': 0x55C6730,
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': 0x55C6980,
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x55C69E0,
}
_HEAT_MGR_VT_BASELINE = snapshot_baseline(_HEAT_MGR_VT_BY_BUILD)


def resolve_heat_mgr_vt(build_id: str | None) -> int | None:
    return resolve_scalar(build_id, 'heat_mgr_vt', legacy_map=_HEAT_MGR_VT_BY_BUILD, baseline_map=_HEAT_MGR_VT_BASELINE)

_CARGO_CAP_OFF = _SUB_OFF + 0x288
_CARGO_USED_OFF = _SUB_OFF + 0x28C
_CARGO_MASS_OFF = _SUB_OFF + 0x298

_PHYS_BODY_PTR_OFF = _SUB_OFF + 0x408
_PHYS_BODY_MAT_OFF = 0x90
_PHYS_BODY_MASS_OFF = 0x164
_PHYS_BODY_VEL_OFF = 0x1E0
_PHYS_BODY_ANG_OFF = 0x1F0

_FSD_STATE_OFF = _SUB_OFF + 0x700
_FSD_CHARGE_ELAPSED_OFF = _SUB_OFF + 0x748
_FSD_CHARGE_DURATION_OFF = _SUB_OFF + 0x758
_FSD_COOLDOWN_ELAPSED_OFF = _SUB_OFF + 0x75C
_FSD_COOLDOWN_DURATION_OFF = _SUB_OFF + 0x764

_DC_ACTIVE_ID_OFF = _SUB_OFF + 0x360
_DC_PHASE_OFF = _SUB_OFF + 0x364
_DC_AUTO_DOCK_OFF = _SUB_OFF + 0x373
_DC_AUTO_LAUNCH_OFF = _SUB_OFF + 0x377

_AUTOCRUISE_STATE_OFF = _SUB_OFF + 0x1E0
_SCAN_LIST_HEAD_OFF = _SUB_OFF + 0x2F0

_TARGET_HAS_OFF = _SUB_OFF + 0x310
_TARGET_RESOLVED_OFF = _SUB_OFF + 0x311
_TARGET_ACTIVE_OFF = _SUB_OFF + 0x3C8
_TARGET_SUB_PTR_OFF = _SUB_OFF + 0x3D8

_ALT_VALUE_OFF = _SUB_OFF + 0x3C8
_ALT_VALID_OFF = _SUB_OFF + 0x3D8

_NIGHT_VISION_OFF = _SUB_OFF + 0x149

_ENG_SPEED_RATIO_OFF = _SUB_OFF + 0x638
_ENG_THROTTLE_RATIO_OFF = _SUB_OFF + 0x644
_ENG_SPEED_MS_OFF = _SUB_OFF + 0x648
_SPEED_OF_LIGHT_M_S = 299_792_458.0

# Verified DefenceSystem (0x5FA7A20) & ShipPersonalisationComponent (0x5FAAF30) offsets
_DEFENCE_SHIELD_RATIO_OFF = 0x638
_DEFENCE_SHIELD_MAX_MJ_OFF = 0x658
_DEFENCE_ARCHETYPE_PTR_OFF = 0x680
_DEFENCE_HULL_MAX_F32_OFF = 0x688
_DEFENCE_HULL_RATIO_OFF = 0x698
_DEFENCE_READ_SIZE = 0x6B0
_ARCHETYPE_SHIP_ID_OFF = 0x08
_ARCHETYPE_SHIP_TOKEN_OFF = 0x98
_PERSONALISATION_SHIP_NAME_OFF = 0x480
_PERSONALISATION_SHIP_IDENT_OFF = 0x498
_PERSONALISATION_READ_SIZE = 0x4B0

# Verified LocationTargetingSystem (+0x58) & CockpitHUD (CockpitDataComponent sub-object) offsets
_LTS_MAP_COUNT_OFF = _SUB_OFF + 0x2C0
_LTS_MAP_CAP_OFF = _SUB_OFF + 0x2C8
_LTS_MAP_BUF_OFF = _SUB_OFF + 0x2D0
_LTS_LOCKED_ID_OFF = _SUB_OFF + 0x38C
_LT_BODY_ADDR_OFF = 0x20
_LT_RADIUS_F64_OFF = 0xD0
_LT_ID_OFF = 0x17C
_LT_TYPE_OFF = 0x184

# (_CDC_MODULE_MGR_OFF, _MM_IF_VT_BY_BUILD, _MM_IF_VT_BASELINE, resolve_mm_if_vt
#  imported from native.core.profile_resolvers)

# Verified from DroneControlModuleComponent mode jump table (0x2ea4154 on build 337337)
DRONE_MODE_NAMES: dict[int, str] = {
    0: 'hatch_breaker',
    1: 'fuel_transfer',
    2: 'collector',
    3: 'prospector',
    4: 'repair',
    5: 'research',
    6: 'decontamination',
    7: 'recon',
}

_COCKPIT_HUD_VT_BY_BUILD = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': 0x531FE28,
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': 0x53D2B08,
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': 0x53D2C78,
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x53D2D28,
}
_COCKPIT_INFO_CTRL_VT_BY_BUILD = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': 0x5320DB0,
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': 0x53D3E50,
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': 0x53D4080,
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x53D4130,
}
_INFO_BRIDGE_VT_BY_BUILD = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': 0x55E8790,
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': 0x56A13F0,
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': 0x56A1650,
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x56A1730,
}
_COCKPIT_HUD_VT_BASELINE = snapshot_baseline(_COCKPIT_HUD_VT_BY_BUILD)
_COCKPIT_INFO_CTRL_VT_BASELINE = snapshot_baseline(_COCKPIT_INFO_CTRL_VT_BY_BUILD)
_INFO_BRIDGE_VT_BASELINE = snapshot_baseline(_INFO_BRIDGE_VT_BY_BUILD)


def resolve_cockpit_hud_vt(build_id: str | None) -> int | None:
    return resolve_scalar(build_id, 'cockpit_hud_vt', legacy_map=_COCKPIT_HUD_VT_BY_BUILD, baseline_map=_COCKPIT_HUD_VT_BASELINE)


def resolve_cockpit_info_ctrl_vt(build_id: str | None) -> int | None:
    return resolve_scalar(build_id, 'cockpit_info_ctrl_vt', legacy_map=_COCKPIT_INFO_CTRL_VT_BY_BUILD, baseline_map=_COCKPIT_INFO_CTRL_VT_BASELINE)


def resolve_info_bridge_vt(build_id: str | None) -> int | None:
    return resolve_scalar(build_id, 'info_bridge_vt', legacy_map=_INFO_BRIDGE_VT_BY_BUILD, baseline_map=_INFO_BRIDGE_VT_BASELINE)
_INFO_CTRL_READ_SIZE = 0x1F0
# The active cockpit's info controller lies within 0x3000 of its HUD on 4.5.0.2;
# older inactive cockpits retain stale warning flags. Other builds keep first match.
_INFO_NEAR_HUD_BY_BUILD = {
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x3000,
}
_INFO_BRIDGE_PTR_OFF = 0x158
_INFO_BRIDGE_RES_PTR_OFF = 0x08
_INFO_NAV_ALERT_OFF = 0x160
_INFO_PROX_ALERT_OFF = 0x164
_INFO_MISSILE_ALERT_OFF = 0x168
_INFO_TORPEDO_ALERT_OFF = 0x16C
_INFO_LIMPET_ALERT_OFF = 0x170
_INFO_HEAT_ALERT_OFF = 0x174
_INFO_FLIGHT_ALERT_OFF = 0x17C
_INFO_LIFE_SUPPORT_ALARM_OFF = 0x184
_INFO_LIFE_SUPPORT_FAILURE_S_OFF = 0x188
_INFO_LEAVING_SCENARIO_OFF = 0x198
_INFO_DANGER_VISIBLE_OFF = 0x19C
_INFO_MSG_LIST_HEAD_OFF = 0x1C8
_INFO_MSG_MAX_PENDING = 8
_SHIP_COMPUTER_HISTORY_MAX = 30
_RE_SC_LEADING_PROMPT = re.compile(r'^[>\s]+')
_RE_SC_SPACES = re.compile(r'\s+')
_NATIVE_SC_ALERT_TTL_S = 3.0
_HUD_LTS_PTR_OFF = 0x270
_HUD_TARGET_NAME_OFF = 0xC68
_HUD_TARGET_SYSTEM_OFF = 0xC70
_HUD_TARGET_DIST_STR_OFF = 0xC90
_HUD_TARGET_TYPE_TOKEN_OFF = 0xCA0
_HUD_COMPASS_MODE_OFF = 0x1084
_HUD_CRUISE_DIST_MIN_OFF = 0x10E8
_HUD_CRUISE_DIST_MAX_OFF = 0x1108
_HUD_CRUISE_SPEED_MAX_OFF = 0x1128
_HUD_CRUISE_DIST_OFF = 0x1168
_HUD_CRUISE_SPEED_OFF = 0x1188
_HUD_SAFE_DISENGAGE_OFF = 0x1208
_HUD_CRUISE_APPROACH_OFF = 0x1228
_HUD_READ_SIZE = 0x1240

# Compact verified sub-spans for steady-state read_batch (never merge unrelated gaps)
_FUEL_SUBSPANS: tuple[tuple[int, int], ...] = (
    (0x00, 0x40),
    (_FUEL_MAIN_CAP_OFF, 0x68),
    (_FUEL_BURN_F64_OFF, 8),
)
_HEAT_MGR_SUBSPANS: tuple[tuple[int, int], ...] = (
    (0x00, 8),
    (_HEAT_MGR_CUR_OFF, 0x28),
)
_PHYS_BODY_SUBSPANS: tuple[tuple[int, int], ...] = (
    (_PHYS_BODY_MAT_OFF, 0x40),
    (_PHYS_BODY_MASS_OFF, 4),
    (_PHYS_BODY_VEL_OFF, 0x1C),
)
_ARCHETYPE_SUBSPANS: tuple[tuple[int, int], ...] = (
    (_ARCHETYPE_SHIP_ID_OFF, 8),
    (_ARCHETYPE_SHIP_TOKEN_OFF, 8),
)
_HUD_SUBSPANS: tuple[tuple[int, int], ...] = (
    (0x00, 8),
    (_HUD_LTS_PTR_OFF, 8),
    (_HUD_TARGET_NAME_OFF, 0x40),
    (_HUD_COMPASS_MODE_OFF, 4),
    (_HUD_CRUISE_DIST_MIN_OFF, 0x48),
    (_HUD_CRUISE_DIST_OFF, 0x28),
    (_HUD_SAFE_DISENGAGE_OFF, 2),
    (_HUD_CRUISE_APPROACH_OFF, 2),
)
_INFO_CTRL_SUBSPANS: tuple[tuple[int, int], ...] = (
    (0x00, 8),
    (_INFO_BRIDGE_PTR_OFF, 0x78),
)
_COMPONENT_SUBSPANS: dict[str, tuple[int, tuple[tuple[int, int], ...]]] = {
    'VesselHeatComponent': (0x1A0, ((0x00, 0x40), (_HEAT_MGR_PTR_OFF, 8), (_HEAT_RATIO_OFF, 4))),
    'CargoBuckets': (0x300, ((0x00, 0x40), (_CARGO_CAP_OFF, 0x14))),
    'ShipPhysicsComponent': (0x480, ((0x00, 0x40), (_PHYS_BODY_PTR_OFF, 8))),
    'EngineSystem': (0x6C0, ((0x00, 0x40), (_ENG_SPEED_RATIO_OFF, 0x14))),
    'ShipHyperdriveComponent': (0x7D0, ((0x00, 0x40), (_FSD_STATE_OFF, 4), (_FSD_CHARGE_ELAPSED_OFF, 0x20))),
    'DockingComputer': (0x3E0, ((0x00, 0x40), (_DC_ACTIVE_ID_OFF, 0x18))),
    'AutoCruise': (0x260, ((0x00, 0x40), (_AUTOCRUISE_STATE_OFF, 4))),
    'ScanWarning': (0x360, ((0x00, 0x40), (_SCAN_LIST_HEAD_OFF, 8))),
    'TargettingSystem': (0x440, ((0x00, 0x40), (_TARGET_HAS_OFF, 2), (_TARGET_ACTIVE_OFF, 0x18))),
    'VesselAltitudeComponent': (0x440, ((0x00, 0x40), (_ALT_VALUE_OFF, 0x14))),
    'ShipNightVision': (0x1C0, ((0x00, 0x40), (_NIGHT_VISION_OFF, 1))),
    'DefenceSystem': (
        _DEFENCE_READ_SIZE,
        ((0x00, 0x40), (_DEFENCE_SHIELD_RATIO_OFF, 8), (_DEFENCE_SHIELD_MAX_MJ_OFF, 8), (_DEFENCE_ARCHETYPE_PTR_OFF, 0x20)),
    ),
    'ShipPersonalisationComponent': (_PERSONALISATION_READ_SIZE, ((0x00, 0x40), (_PERSONALISATION_SHIP_NAME_OFF, 0x20))),
    'CruiseModeComponent': (0x500, ((0x00, 0x40), (0x4E0, 0x18))),
    'SpaceLocationComponent': (0x1C8, ((0x00, 0x40), (0x140, 0x88))),
    'LocationTargetingSystem': (0x420, ((0x00, 0x40), (_LTS_MAP_COUNT_OFF, 0x18), (_LTS_LOCKED_ID_OFF, 4))),
}

_RE_DISTANCE_TOKEN = re.compile(r'^\$DISTANCE:#value=([+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?);?$')

COMPASS_MODE_NAMES: dict[int, str] = {
    1: 'hidden',
    2: 'docked_exit',
    3: 'landing_pad',
    5: 'planetary',
    6: 'planetary_surface',
    7: 'sticky_target',
    8: 'nav_destination',
    9: 'targeted_ship',
}

# (LOCATION_TARGET_TYPE_NAMES & LT_TYPE_* imported from native.core.location_types)
_REEXPORTED_LOCATION_TYPES = (
    LOCATION_TARGET_TYPE_NAMES,
    LT_TYPE_BELT_CLUSTER,
    LT_TYPE_COMET,
    LT_TYPE_CONFLICT_ZONE,
    LT_TYPE_CONSTRUCTION_SITE,
    LT_TYPE_CORIOLIS_STARPORT,
    LT_TYPE_FLEET_CARRIER,
    LT_TYPE_INSTALLATION_OR_OUTPOST,
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_MEGASHIP,
    LT_TYPE_NAV_BEACON,
    LT_TYPE_NEARBY_SYSTEM,
    LT_TYPE_ORBIS_OCELLUS_STARPORT,
    LT_TYPE_OUTPOST,
    LT_TYPE_PLANET,
    LT_TYPE_RES_SITE,
    LT_TYPE_RING_OR_BELT,
    LT_TYPE_STAR,
    LT_TYPE_STARPORT_GENERIC,
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
    LT_TYPE_USS_SIGNAL,
    is_orbital_station_target_type,
    is_planetary_body_target_type,
    is_ring_or_res_target_type,
    is_star_or_jump_target_type,
    is_surface_settlement_or_port,
    is_surface_target_type,
    split_body_address,
)

# Live-verified FSD state codes across normal space -> charge -> hyperspace -> supercruise -> cooldown -> drop
FSD_STATE_NAMES: dict[int, str] = {
    0: 'supercruise',
    1: 'cooldown',
    2: 'normal_space',
    3: 'charging',
    4: 'hyperspace',
    5: 'dropping',
}


def _assemble_sparse_buffer(
    total_size: int,
    spans: tuple[tuple[int, int], ...],
    chunks: list[bytes],
) -> bytes | None:
    if len(chunks) != len(spans):
        return None
    buf = bytearray(total_size)
    for (off, sz), raw in zip(spans, chunks):
        if len(raw) < sz:
            return None
        buf[off:off + sz] = raw[:sz]
    return bytes(buf)


def _component_subspan_for_build(
    comp_name: str,
    build_id: str,
) -> tuple[int, tuple[tuple[int, int], ...]] | None:
    """Return build-resolved ``(read_size, subspans)`` for ``comp_name``, failing closed."""
    if comp_name == 'CargoBuckets':
        cb_off = resolve_cargo_bay_offsets(build_id)
        if cb_off is None:
            return None
        lo = min(cb_off.cap_off, cb_off.used_off, cb_off.mass_off)
        hi = max(cb_off.cap_off, cb_off.used_off, cb_off.mass_off) + 4
        if hi - lo <= 0x40:
            cargo_spans: tuple[tuple[int, int], ...] = ((0x00, 0x40), (lo, hi - lo))
        else:
            cargo_spans = ((0x00, 0x40), (cb_off.cap_off, 4), (cb_off.used_off, 4), (cb_off.mass_off, 4))
        return (cb_off.read_size, cargo_spans)
    if comp_name == 'LocationTargetingSystem':
        lts_off = resolve_location_targeting_offsets(build_id)
        if lts_off is None:
            return None
        return (
            lts_off.read_size,
            ((0x00, 0x40), (lts_off.map_count_off, 0x18), (lts_off.locked_id_off, 4)),
        )
    if comp_name == 'CruiseModeComponent':
        bp_off = resolve_body_physics_offsets(build_id)
        if bp_off is None:
            return None
        return (
            bp_off.cruise_read_size,
            ((0x00, 0x40), (bp_off.cruise_body_off, bp_off.cruise_body_distance_off - bp_off.cruise_body_off + 8)),
        )
    if comp_name == 'SpaceLocationComponent':
        bp_off = resolve_body_physics_offsets(build_id)
        if bp_off is None:
            return None
        return (
            bp_off.place_read_size,
            ((0x00, 0x40), (bp_off.place_body_id_off, bp_off.place_read_size - bp_off.place_body_id_off)),
        )
    return _COMPONENT_SUBSPANS.get(comp_name)


def _prefetch_ship_components(
    session,
    *,
    build_id: str,
    mb: int,
    resolved_slabs: dict,
    comp_slot_cache: dict[str, tuple[int, int]],
    ship_entity: int,
) -> dict[str, tuple[int, bytes]]:
    """Batch-read all steady-state ship components + cached HUD/InfoCtrl sub-spans in one wave."""
    w1_reqs: list[tuple[int, int, int, int, int]] = []
    w1_meta: list[tuple[str, int, int, int, tuple[tuple[int, int], ...], int | None, bool]] = []
    for comp_name in _COMPONENT_SUBSPANS:
        entry = resolved_slabs.get(comp_name)
        if entry is None:
            continue
        sub_entry = _component_subspan_for_build(comp_name, str(build_id))
        if sub_entry is None:
            continue
        tot_sz, spans = sub_entry
        sp, slab = entry
        cached = comp_slot_cache.get(comp_name)
        fast_off = cached[1] if (cached is not None and cached[0] == slab) else sp.instance_offset
        owner_slot = mb + sp.pool_rva + sp.slab_offset
        span_lim = fast_off + tot_sz + 0x200
        for off, sz in spans:
            w1_reqs.append((slab + fast_off + off, sz, owner_slot, slab, span_lim))
        exp_vt = (mb + sp.vtable_rva) if sp.vtable_rva is not None else None
        w1_meta.append((comp_name, slab, fast_off, tot_sz, spans, exp_vt, True))

    if 'CockpitDataComponent' in resolved_slabs:
        cd_sp, cd_slab = resolved_slabs['CockpitDataComponent']
        cd_owner = mb + cd_sp.pool_rva + cd_sp.slab_offset
        hud_vt = resolve_cockpit_hud_vt(str(build_id))
        hud_off = resolve_cockpit_hud_offsets(str(build_id))
        c_hud = comp_slot_cache.get('CockpitHUD')
        if hud_vt is not None and hud_off is not None and c_hud is not None and c_hud[0] == cd_slab:
            h_off = c_hud[1]
            for off, sz in hud_off.subspans:
                w1_reqs.append((cd_slab + h_off + off, sz, cd_owner, cd_slab, h_off + hud_off.read_size + 0x200))
            w1_meta.append(('CockpitHUD', cd_slab, h_off, hud_off.read_size, hud_off.subspans, mb + hud_vt, False))
        info_vt = resolve_cockpit_info_ctrl_vt(str(build_id))
        c_info = comp_slot_cache.get('CockpitInfoPanelController')
        if info_vt is not None and c_info is not None and c_info[0] == cd_slab:
            i_off = c_info[1]
            for off, sz in _INFO_CTRL_SUBSPANS:
                w1_reqs.append((cd_slab + i_off + off, sz, cd_owner, cd_slab, i_off + _INFO_CTRL_READ_SIZE + 0x200))
            w1_meta.append(('CockpitInfoPanelController', cd_slab, i_off, _INFO_CTRL_READ_SIZE, _INFO_CTRL_SUBSPANS, mb + info_vt, False))

    prefetched: dict[str, tuple[int, bytes]] = {}
    if not w1_reqs:
        return prefetched
    try:
        w1_blobs = _read_batch_chunked(session, w1_reqs)
        pos = 0
        for comp_name, slab, fast_off, tot_sz, spans, exp_vt, check_ent in w1_meta:
            cnt_sp = len(spans)
            buf = _assemble_sparse_buffer(tot_sz, spans, w1_blobs[pos:pos + cnt_sp])
            pos += cnt_sp
            if buf is None:
                continue
            if exp_vt is not None and struct.unpack_from('<Q', buf, 0)[0] != exp_vt:
                continue
            if check_ent and ship_entity and struct.unpack_from('<Q', buf, _COMP_ENTITY_OFFSET)[0] != ship_entity:
                continue
            comp_slot_cache[comp_name] = (slab, fast_off)
            prefetched[comp_name] = (slab + fast_off, buf)
    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
        _rethrow_if_packet_dead(session, exc)
    return prefetched


def _parse_distance_token_m(raw: str) -> float | None:
    if not raw:
        return None
    m = _RE_DISTANCE_TOKEN.match(raw.strip())
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    return _clean_float(val, min_v=0.0, max_v=1e18)


def format_nav_distance(distance_m: float | None, *, lang: str | None = None) -> str:
    """Format a navigation distance in meters into concise m / km / Mm / Ls."""
    if distance_m is None or not math.isfinite(distance_m) or distance_m < 0.0:
        return ''
    if distance_m >= 0.1 * _SPEED_OF_LIGHT_M_S:
        ls = distance_m / _SPEED_OF_LIGHT_M_S
        return f'{ls:,.0f} Ls' if ls >= 100.0 else f'{ls:.1f} Ls'
    if distance_m >= 1_000_000.0:
        mm = distance_m / 1_000_000.0
        return f'{mm:.1f} Mm' if mm < 100.0 else f'{mm:,.0f} Mm'
    if distance_m >= 1_000.0:
        km = distance_m / 1_000.0
        return f'{km:.1f} km' if km < 100.0 else f'{km:,.0f} km'
    return f'{int(round(distance_m))} m'


def _clean_float(val: float, *, min_v: float | None = None, max_v: float | None = None) -> float | None:
    if not math.isfinite(val):
        return None
    if min_v is not None and val < min_v:
        return None
    if max_v is not None and val > max_v:
        return None
    return float(val)


def _axes_to_euler_deg(
    right: tuple[float, float, float],
    up: tuple[float, float, float],
    fwd: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Derive local frame (pitch_deg, roll_deg, yaw_deg) from orthonormal basis axes."""
    fy = max(-1.0, min(1.0, float(fwd[1])))
    pitch = math.degrees(math.asin(fy))
    roll = math.degrees(math.atan2(float(right[1]), float(up[1])))
    yaw = math.degrees(math.atan2(float(fwd[0]), float(fwd[2]))) % 360.0
    return (round(pitch, 2), round(roll, 2), round(yaw, 2))


def _clean_opt_float(value: float | None, *, min_v: float = -1e15, max_v: float = 1e15) -> float | None:
    if value is None:
        return None
    return _clean_float(value, min_v=min_v, max_v=max_v)


def _spec_map_for_build(build_id: str | None) -> dict[str, CobraComponentPoolSpec]:
    specs = resolve_pool_specs(
        build_id,
        'ship_component',
        legacy_map=KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
        baseline_map=_SHIP_POOLS_BASELINE,
    ) or ()
    return {spec.name: spec for spec in specs}
