"""Build-bound Cobra on-foot component pool recipes, flags, and vendor enums.

Every offset is strictly keyed by verified ``EliteDangerous64.exe`` SHA-256 build ID.
Unknown builds fail closed (readers return ``None`` and never extrapolate offsets).
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from native.core.profile_resolvers import resolve_humanoid_recipes

# Status.json / StatusManager Flags2 bits for Odyssey on-foot states
FLAGS2_ON_FOOT = 1 << 0
FLAGS2_IN_TAXI = 1 << 1
FLAGS2_IN_MULTICREW = 1 << 2
FLAGS2_ON_FOOT_IN_STATION = 1 << 3
FLAGS2_ON_FOOT_ON_PLANET = 1 << 4
FLAGS2_AIM_DOWN_SIGHT = 1 << 5
FLAGS2_LOW_OXYGEN = 1 << 6
FLAGS2_LOW_HEALTH = 1 << 7
FLAGS2_COLD = 1 << 8
FLAGS2_HOT = 1 << 9
FLAGS2_VERY_COLD = 1 << 10
FLAGS2_VERY_HOT = 1 << 11
FLAGS2_GLIDE_MODE = 1 << 12
FLAGS2_ON_FOOT_IN_HANGAR = 1 << 13
FLAGS2_ON_FOOT_SOCIAL_SPACE = 1 << 14
FLAGS2_ON_FOOT_EXTERIOR = 1 << 15
FLAGS2_BREATHABLE_ATMOSPHERE = 1 << 16

# Floor separation threshold in local player-up meters (handles tilted Coriolis stations)
FLOOR_DELTA_THRESHOLD_M = 2.2

# Exact AS3 enums::VendorType verified live on HumanoidInteractableConversationComponent +0x134
VENDOR_TYPE_NONE = 0
VENDOR_TYPE_MISSION_GIVER = 1
VENDOR_TYPE_CONFLICT_ZONE = 2
VENDOR_TYPE_TAXI = 3
VENDOR_TYPE_SHIP = 4
VENDOR_TYPE_BIO_DATA = 5
VENDOR_TYPE_BLACK_MARKET = 6
VENDOR_TYPE_ARMOURY = 7
VENDOR_TYPE_ENGINEER = 8

VENDOR_ROLE_KEYS: dict[int, str] = {
    VENDOR_TYPE_CONFLICT_ZONE: 'frontline_solutions',
    VENDOR_TYPE_TAXI: 'apex_interstellar',
    VENDOR_TYPE_SHIP: 'inter_astra',
    VENDOR_TYPE_BIO_DATA: 'vista_genomics',
    VENDOR_TYPE_BLACK_MARKET: 'bartender',
    VENDOR_TYPE_ARMOURY: 'pioneer_supplies',
    VENDOR_TYPE_ENGINEER: 'engineer',
}

# Native English in-game service / shop names (faithful to Frontier's Concourse signage)
VENDOR_NATIVE_NAMES: dict[int, str] = {
    VENDOR_TYPE_CONFLICT_ZONE: 'Frontline Solutions',
    VENDOR_TYPE_TAXI: 'Apex Interstellar',
    VENDOR_TYPE_SHIP: 'Inter Astra',
    VENDOR_TYPE_BIO_DATA: 'Vista Genomics',
    VENDOR_TYPE_BLACK_MARKET: 'Bartender',
    VENDOR_TYPE_ARMOURY: 'Pioneer Supplies',
    VENDOR_TYPE_ENGINEER: 'Engineer',
}

# Cobra pool header & slab chain offsets (verified across multi-slab pools)
POOL_TAIL_SLAB_OFF = 0x30
POOL_HEAD_SLAB_OFF = 0x40
POOL_SLAB_COUNT_OFF = 0x48
POOL_TOTAL_COUNT_OFF = 0x58
POOL_STRIDE_OFF = 0x68
SLAB_PREV_OFF = 0x20
SLAB_SIZE_OFF = 0x48
SLAB_FIRST_INST_OFF = 0x80
COMP_ENTITY_IFACE_OFF = 0x38

MAX_SLABS_PER_POOL = 12
MAX_SLAB_BYTES = 0x80000
MAX_SCAN_DISTANCE_M = 260.0

_RE_NPC_NAME_DECORATE = re.compile(r'^\$npc_name_decorate:#name=([^;]+);?$', re.IGNORECASE)
_RE_TURBOLIFT_INDEX = re.compile(r'^(Interior|Hangar)LiftDoors__(\d+)$', re.IGNORECASE)


@dataclass(frozen=True)
class TurboliftButtonLayout:
    pool_rva: int
    vtable_rva: int


@dataclass(frozen=True)
class XformDynLayout:
    mat_off_primary: int
    mat_off_alt: int
    mat_flag_off: int


@dataclass(frozen=True)
class NavMeshLayout:
    dt_mesh_tile_size: int
    dt_mesh_header_size: int
    dt_poly_size: int
    dt_link_size: int
    dt_poly_vc_off: int
    dt_poly_type_off: int
    locator_owner_off: int
    hash_entry_count_off: int
    hash_table_ptr_off: int
    wrap_array_off: int
    dt_navmesh_ptr_off: int


@dataclass(frozen=True)
class PhysicsLayout:
    physics_world_pool_rva: int
    physics_world_vtable_rva: int
    physics_scene_offset: int
    physics_scene_vtable_rva: int
    physics_scene_body_list_offset: int
    physics_scene_body_sentinel_offset: int
    physics_body_vtables: tuple[int, ...]
    physics_compound_shape_vtable_rva: int
    physics_trimesh_shape_vtable_rva: int
    prop_npc_obstacle_pool_rva: int
    prop_npc_obstacle_vtable_rva: int
    prop_npc_obstacle_radius_offset: int


@dataclass(frozen=True)
class HumanoidBuildRecipe:
    """Verified build-bound RVAs and offsets for Odyssey on-foot 3D world pools."""

    humanoid_pool_rva: int
    humanoid_vtable_rva: int
    humanoid_local_flag_offset: int
    visor_pool_rva: int
    visor_vtable_rva: int
    eye_pool_rva: int
    eye_vtable_rva: int
    eye_matrix_offset: int
    identity_pool_rva: int
    identity_vtable_rva: int
    identity_name_offset: int
    conversation_pool_rva: int
    conversation_vtable_rva: int
    conversation_vendor_type_offset: int
    event_interactable_pool_rva: int
    event_interactable_vtable_rva: int
    event_primary_tag_offset: int
    event_started_tag_offset: int
    turbolift_pool_rva: int
    turbolift_vtable_rva: int
    turbolift_name_offset: int
    turbolift_button_pool_rva: int
    turbolift_button_vtable_rva: int
    boardable_vessel_pool_rva: int
    boardable_vessel_vtable_rva: int
    boardable_vessel_owned_offset: int
    boardable_vessel_trigger_holder_offset: int
    boardable_vessel_trigger_volume_offset: int
    boardable_vessel_trigger_entity_offset: int
    ai_navmesh_pool_rva: int
    ai_navmesh_vtable_rva: int
    navmesh_locator_pool_rva: int
    navmesh_locator_vtable_rva: int
    navmesh_owner_vtable_rva: int
    entity_vtable_rva: int
    entity_interface_to_base_offset: int
    xform_type_id_rva: int
    xform_dynamic_vtable_rva: int
    xform_static_vtable_rva: int
    xform_static_pos_offset: int
    xform_dyn_vel_offset: int
    physics_world_pool_rva: int = 0
    physics_world_vtable_rva: int = 0
    physics_scene_offset: int = 0
    physics_scene_vtable_rva: int = 0
    physics_scene_body_list_offset: int = 0
    physics_scene_body_sentinel_offset: int = 0
    physics_body_vtables: tuple[int, ...] = ()
    physics_compound_shape_vtable_rva: int = 0
    physics_trimesh_shape_vtable_rva: int = 0
    prop_npc_obstacle_pool_rva: int = 0
    prop_npc_obstacle_vtable_rva: int = 0
    prop_npc_obstacle_radius_offset: int = 0
    eye_ecs_type_id_rva: int = 0
    turbolift_button_layout: TurboliftButtonLayout | None = None
    xform_dyn_layout: XformDynLayout | None = None
    navmesh_layout: NavMeshLayout | None = None
    physics_layout: PhysicsLayout | None = None


_ACF_TURBOLIFT_BUTTON_LAYOUT = TurboliftButtonLayout(
    pool_rva=0x603ED90,
    vtable_rva=0x52C9278,
)
_ACF_XFORM_DYN_LAYOUT = XformDynLayout(
    mat_off_primary=0x188,
    mat_off_alt=0x278,
    mat_flag_off=0x410,
)
_ACF_NAVMESH_LAYOUT = NavMeshLayout(
    dt_mesh_tile_size=0x68,
    dt_mesh_header_size=0x64,
    dt_poly_size=0x30,
    dt_link_size=0x10,
    dt_poly_vc_off=0x1C,
    dt_poly_type_off=0x1D,
    locator_owner_off=0x40,
    hash_entry_count_off=0xE8,
    hash_table_ptr_off=0xF8,
    wrap_array_off=0x1E8,
    dt_navmesh_ptr_off=0x110,
)
_ACF_PHYSICS_LAYOUT = PhysicsLayout(
    physics_world_pool_rva=0x6054EA0,
    physics_world_vtable_rva=0x532D218,
    physics_scene_offset=0x250,
    physics_scene_vtable_rva=0x5180A80,
    physics_scene_body_list_offset=0x70,
    physics_scene_body_sentinel_offset=0x60,
    physics_body_vtables=(0x5180B20, 0x5180B28),
    physics_compound_shape_vtable_rva=0x5180D40,
    physics_trimesh_shape_vtable_rva=0x5180CD8,
    prop_npc_obstacle_pool_rva=0x6012BF0,
    prop_npc_obstacle_vtable_rva=0x521DE08,
    prop_npc_obstacle_radius_offset=0xEC,
)


KNOWN_HUMANOID_RECIPES_BY_BUILD: dict[str, HumanoidBuildRecipe] = {
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': HumanoidBuildRecipe(
        humanoid_pool_rva=0x6033AB0,
        humanoid_vtable_rva=0x52AD638,
        humanoid_local_flag_offset=0x78,
        visor_pool_rva=0x6037E70,
        visor_vtable_rva=0x52C05D0,
        eye_pool_rva=0x60349B0,
        eye_vtable_rva=0x52B0F70,
        eye_matrix_offset=0x200,
        identity_pool_rva=0x6035600,
        identity_vtable_rva=0x52B4118,
        identity_name_offset=0x250,
        conversation_pool_rva=0x60358D0,
        conversation_vtable_rva=0x52B4BD8,
        conversation_vendor_type_offset=0x134,
        event_interactable_pool_rva=0x602A3A0,
        event_interactable_vtable_rva=0x5278930,
        event_primary_tag_offset=0x140,
        event_started_tag_offset=0x150,
        turbolift_pool_rva=0x603EE80,
        turbolift_vtable_rva=0x52C9610,
        turbolift_name_offset=0x1A8,
        turbolift_button_pool_rva=0x603ED90,
        turbolift_button_vtable_rva=0x52C9278,
        boardable_vessel_pool_rva=0x606CA30,
        boardable_vessel_vtable_rva=0x53E7448,
        boardable_vessel_owned_offset=0x2F8,
        boardable_vessel_trigger_holder_offset=0x310,
        boardable_vessel_trigger_volume_offset=0x00,
        boardable_vessel_trigger_entity_offset=0xC8,
        ai_navmesh_pool_rva=0x6001F80,
        ai_navmesh_vtable_rva=0x51F4970,
        navmesh_locator_pool_rva=0x6002250,
        navmesh_locator_vtable_rva=0x51F5358,
        navmesh_owner_vtable_rva=0x51F6AB0,
        entity_vtable_rva=0x51D9620,
        entity_interface_to_base_offset=0x30,
        xform_type_id_rva=0x5FCB3B0,
        xform_dynamic_vtable_rva=0x55F56F0,
        xform_static_vtable_rva=0x55F5B80,
        xform_static_pos_offset=0x178,
        xform_dyn_vel_offset=0x2B8,
        physics_world_pool_rva=0x6054EA0,
        physics_world_vtable_rva=0x532D218,
        physics_scene_offset=0x250,
        physics_scene_vtable_rva=0x5180A80,
        physics_scene_body_list_offset=0x70,
        physics_scene_body_sentinel_offset=0x60,
        physics_body_vtables=(0x5180B20, 0x5180B28),
        physics_compound_shape_vtable_rva=0x5180D40,
        physics_trimesh_shape_vtable_rva=0x5180CD8,
        prop_npc_obstacle_pool_rva=0x6012BF0,
        prop_npc_obstacle_vtable_rva=0x521DE08,
        prop_npc_obstacle_radius_offset=0xEC,
        turbolift_button_layout=_ACF_TURBOLIFT_BUTTON_LAYOUT,
        xform_dyn_layout=_ACF_XFORM_DYN_LAYOUT,
        navmesh_layout=_ACF_NAVMESH_LAYOUT,
        physics_layout=_ACF_PHYSICS_LAYOUT,
    ),
}


def resolve_humanoid_recipe(build_id: str | None) -> HumanoidBuildRecipe | None:
    """Resolve ``HumanoidBuildRecipe`` for ``build_id`` (``BuildProfile`` first, then legacy table).

    Optional sub-layouts (``turbolift_button_layout``, ``xform_dyn_layout``,
    ``navmesh_layout``, ``physics_layout``) remain ``None`` when omitted from a
    ``BuildProfile`` so unverified subsystems fail closed independently.
    """
    if not isinstance(build_id, str) or not build_id:
        return None
    raw = resolve_humanoid_recipes(build_id)
    if raw is not None:
        core = raw['core']
        tb_raw = raw.get('turbolift_button_layout')
        tb_layout = (
            TurboliftButtonLayout(pool_rva=tb_raw['pool_rva'], vtable_rva=tb_raw['vtable_rva'])
            if tb_raw is not None
            else None
        )
        xf_raw = raw.get('xform_dyn_layout')
        xf_layout = (
            XformDynLayout(
                mat_off_primary=xf_raw['mat_off_primary'],
                mat_off_alt=xf_raw['mat_off_alt'],
                mat_flag_off=xf_raw['mat_flag_off'],
            )
            if xf_raw is not None
            else None
        )
        nm_raw = raw.get('navmesh_layout')
        nm_layout = (
            NavMeshLayout(
                dt_mesh_tile_size=nm_raw['dt_mesh_tile_size'],
                dt_mesh_header_size=nm_raw['dt_mesh_header_size'],
                dt_poly_size=nm_raw['dt_poly_size'],
                dt_link_size=nm_raw['dt_link_size'],
                dt_poly_vc_off=nm_raw['dt_poly_vc_off'],
                dt_poly_type_off=nm_raw['dt_poly_type_off'],
                locator_owner_off=nm_raw['locator_owner_off'],
                hash_entry_count_off=nm_raw['hash_entry_count_off'],
                hash_table_ptr_off=nm_raw['hash_table_ptr_off'],
                wrap_array_off=nm_raw['wrap_array_off'],
                dt_navmesh_ptr_off=nm_raw['dt_navmesh_ptr_off'],
            )
            if nm_raw is not None
            else None
        )
        ph_raw = raw.get('physics_layout')
        ph_layout = (
            PhysicsLayout(
                physics_world_pool_rva=ph_raw['physics_world_pool_rva'],
                physics_world_vtable_rva=ph_raw['physics_world_vtable_rva'],
                physics_scene_offset=ph_raw['physics_scene_offset'],
                physics_scene_vtable_rva=ph_raw['physics_scene_vtable_rva'],
                physics_scene_body_list_offset=ph_raw['physics_scene_body_list_offset'],
                physics_scene_body_sentinel_offset=ph_raw['physics_scene_body_sentinel_offset'],
                physics_body_vtables=tuple(ph_raw['physics_body_vtables']),
                physics_compound_shape_vtable_rva=ph_raw['physics_compound_shape_vtable_rva'],
                physics_trimesh_shape_vtable_rva=ph_raw['physics_trimesh_shape_vtable_rva'],
                prop_npc_obstacle_pool_rva=ph_raw['prop_npc_obstacle_pool_rva'],
                prop_npc_obstacle_vtable_rva=ph_raw['prop_npc_obstacle_vtable_rva'],
                prop_npc_obstacle_radius_offset=ph_raw['prop_npc_obstacle_radius_offset'],
            )
            if ph_raw is not None
            else None
        )
        return HumanoidBuildRecipe(
            humanoid_pool_rva=core['humanoid_pool_rva'],
            humanoid_vtable_rva=core['humanoid_vtable_rva'],
            humanoid_local_flag_offset=core['humanoid_local_flag_offset'],
            visor_pool_rva=core['visor_pool_rva'],
            visor_vtable_rva=core['visor_vtable_rva'],
            eye_pool_rva=core['eye_pool_rva'],
            eye_vtable_rva=core['eye_vtable_rva'],
            eye_matrix_offset=core['eye_matrix_offset'],
            identity_pool_rva=core['identity_pool_rva'],
            identity_vtable_rva=core['identity_vtable_rva'],
            identity_name_offset=core['identity_name_offset'],
            conversation_pool_rva=core['conversation_pool_rva'],
            conversation_vtable_rva=core['conversation_vtable_rva'],
            conversation_vendor_type_offset=core['conversation_vendor_type_offset'],
            event_interactable_pool_rva=core['event_interactable_pool_rva'],
            event_interactable_vtable_rva=core['event_interactable_vtable_rva'],
            event_primary_tag_offset=core['event_primary_tag_offset'],
            event_started_tag_offset=core['event_started_tag_offset'],
            turbolift_pool_rva=core['turbolift_pool_rva'],
            turbolift_vtable_rva=core['turbolift_vtable_rva'],
            turbolift_name_offset=core['turbolift_name_offset'],
            turbolift_button_pool_rva=(tb_layout.pool_rva if tb_layout is not None else 0),
            turbolift_button_vtable_rva=(tb_layout.vtable_rva if tb_layout is not None else 0),
            boardable_vessel_pool_rva=core['boardable_vessel_pool_rva'],
            boardable_vessel_vtable_rva=core['boardable_vessel_vtable_rva'],
            boardable_vessel_owned_offset=core['boardable_vessel_owned_offset'],
            boardable_vessel_trigger_holder_offset=core['boardable_vessel_trigger_holder_offset'],
            boardable_vessel_trigger_volume_offset=core['boardable_vessel_trigger_volume_offset'],
            boardable_vessel_trigger_entity_offset=core['boardable_vessel_trigger_entity_offset'],
            ai_navmesh_pool_rva=core['ai_navmesh_pool_rva'],
            ai_navmesh_vtable_rva=core['ai_navmesh_vtable_rva'],
            navmesh_locator_pool_rva=core['navmesh_locator_pool_rva'],
            navmesh_locator_vtable_rva=core['navmesh_locator_vtable_rva'],
            navmesh_owner_vtable_rva=core['navmesh_owner_vtable_rva'],
            entity_vtable_rva=core['entity_vtable_rva'],
            entity_interface_to_base_offset=core['entity_interface_to_base_offset'],
            xform_type_id_rva=core['xform_type_id_rva'],
            xform_dynamic_vtable_rva=core['xform_dynamic_vtable_rva'],
            xform_static_vtable_rva=core['xform_static_vtable_rva'],
            xform_static_pos_offset=core['xform_static_pos_offset'],
            xform_dyn_vel_offset=core['xform_dyn_vel_offset'],
            physics_world_pool_rva=(ph_layout.physics_world_pool_rva if ph_layout is not None else 0),
            physics_world_vtable_rva=(ph_layout.physics_world_vtable_rva if ph_layout is not None else 0),
            physics_scene_offset=(ph_layout.physics_scene_offset if ph_layout is not None else 0),
            physics_scene_vtable_rva=(ph_layout.physics_scene_vtable_rva if ph_layout is not None else 0),
            physics_scene_body_list_offset=(ph_layout.physics_scene_body_list_offset if ph_layout is not None else 0),
            physics_scene_body_sentinel_offset=(ph_layout.physics_scene_body_sentinel_offset if ph_layout is not None else 0),
            physics_body_vtables=(ph_layout.physics_body_vtables if ph_layout is not None else ()),
            physics_compound_shape_vtable_rva=(ph_layout.physics_compound_shape_vtable_rva if ph_layout is not None else 0),
            physics_trimesh_shape_vtable_rva=(ph_layout.physics_trimesh_shape_vtable_rva if ph_layout is not None else 0),
            prop_npc_obstacle_pool_rva=(ph_layout.prop_npc_obstacle_pool_rva if ph_layout is not None else 0),
            prop_npc_obstacle_vtable_rva=(ph_layout.prop_npc_obstacle_vtable_rva if ph_layout is not None else 0),
            prop_npc_obstacle_radius_offset=(ph_layout.prop_npc_obstacle_radius_offset if ph_layout is not None else 0),
            eye_ecs_type_id_rva=core['eye_ecs_type_id_rva'],
            turbolift_button_layout=tb_layout,
            xform_dyn_layout=xf_layout,
            navmesh_layout=nm_layout,
            physics_layout=ph_layout,
        )
    return KNOWN_HUMANOID_RECIPES_BY_BUILD.get(build_id)


def clean_npc_name(raw: str) -> str:
    """Strip Frontier ``$npc_name_decorate:#name=...;`` wrapper and normalize whitespace."""
    if not isinstance(raw, str):
        return ''
    text = raw.strip()
    if not text:
        return ''
    match = _RE_NPC_NAME_DECORATE.match(text)
    if match:
        text = match.group(1).strip()
    return ' '.join(text.split())


def classify_event_interactable(primary_tag: str, started_tag: str) -> tuple[str, str, str] | None:
    """Classify an ``EventHumanoidInteractable`` tag into ``(category, kind_key, native_label)``."""
    combined = f'{primary_tag} {started_tag}'.strip()
    low = combined.lower()
    if not low:
        return None
    if 'terminalinteraction' in low:
        return ('terminal', 'concourse_terminal', 'Terminal')
    if 'holotable_interastra' in low:
        return ('interactable', 'inter_astra_holotable', 'Inter Astra Holotable')
    if 'holotable' in low:
        return ('interactable', 'holotable', 'Holotable')
    if 'boarding' in low:
        return ('ship', 'ship_boarding', 'Ship Boarding')
    return None


def classify_turbolift_name(raw_name: str) -> tuple[str, str]:
    """Convert raw ``TurboLiftTerminal`` identifier into ``(kind_key, display_suffix)``."""
    cleaned = raw_name.strip()
    match = _RE_TURBOLIFT_INDEX.match(cleaned)
    if match:
        area = match.group(1).lower()
        idx = match.group(2)
        if area == 'hangar':
            return ('hangar_turbolift', idx)
        return ('concourse_turbolift', idx)
    return ('turbolift', cleaned)


def detect_on_foot_zone(flags2: int) -> str:
    """Classify the current on-foot zone from ``StatusManager`` ``Flags2``."""
    if not (flags2 & FLAGS2_ON_FOOT):
        return 'not_on_foot'
    if flags2 & FLAGS2_ON_FOOT_IN_HANGAR:
        return 'hangar'
    if flags2 & FLAGS2_ON_FOOT_SOCIAL_SPACE:
        return 'concourse'
    if flags2 & FLAGS2_ON_FOOT_IN_STATION:
        return 'station_interior'
    if flags2 & FLAGS2_ON_FOOT_ON_PLANET:
        return 'planet_exterior' if (flags2 & FLAGS2_ON_FOOT_EXTERIOR) else 'planet_interior'
    return 'on_foot'
