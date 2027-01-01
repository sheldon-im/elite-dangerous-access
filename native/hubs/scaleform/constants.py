"""Verified build-bound Scaleform AS3 & UI scheduler profiles and constants.

Single runtime source for Scaleform/AS3 and UI scheduler constants across
supported Elite Dangerous builds. Unknown builds fail closed via
``resolve_scaleform_profile`` and ``is_scaleform_build_supported``.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

BUILD_ID = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
IMAGE_SIZE = 105_758_720

VT = {
    'activity': 0x05615010,
    'activity_80': 0x056150d0,
    'activity_a8': 0x05615118,
    'wrapper': 0x05694360,
    'handle': 0x055e7848,
    'resource': 0x05694e38,
    'holder': 0x051c30f0,
    'movie': 0x04e9a810,
    'script_root': 0x04ea2020,
    'container': 0x04e9d4c8,
    'text': 0x058bbe50,
    'movieclip_bridge': 0x04ea15c0,
}

HEAD_FIELDS = ((0x70, 8), (0x79, 1), (0x80, 8), (0xa8, 8), (0x190, 8))

FIELD_TYPES = {
    '_enabled': 'boolean',
    '_focusable': 'boolean',
    '_isFocused': 'boolean',
    '_selectable': 'boolean',
    '_toggled': 'boolean',
    '_disabledState': 'int32',
}

HINT_NAMES = (
    'viewContainer',
    'navigation',
    'labelFieldContainer',
    'labelField',
    'subLabelFieldContainer',
    'popupContainer',
)

FOCUS_DOMAIN_VT = {
    'file': 0x04ea0118,
    'abc': 0x04ea1ff8,
    'namespace': 0x04ea78c0,
    'domain': 0x04ea01e0,
    'class_descriptor': 0x04eaa608,
    'instance_traits': 0x04eaa590,
    'class': 0x04eaa310,
    'class_object_traits': 0x04eaa518,
}

VT_FILE = FOCUS_DOMAIN_VT['file']
VT_ABC = FOCUS_DOMAIN_VT['abc']

VT_CLASS = 0x04eaa668
VT_GLOBAL = 0x04eaa310
VT_GLOBAL_TRAITS = 0x04eaa518
VT_CLASS_TRAITS = 0x04eaa608

RESOURCE_VTABLE_RVA = 0x5694E38
MANAGER_VTABLE_RVA = 0x5695230
COMPONENT_VTABLE_RVAS = ((0, 0x56C1DD0), (8, 0x56C1E00), (0x58, 0x56C1F00))
BUTTON_GROUP_VTABLE_RVA = 0x5694788
MAX_NODES = 32

TEXT_INSTANCE_VTABLE = 0x04eca5e0
TEXT_BRIDGE_VTABLE = 0x04ea30c8
VECTOR_OBJECT_VTABLE = 0x04eb0f40
VECTOR_STORAGE_VTABLE = 0x04eb0638

INPUT_CALLBACK_INTERFACE_VTABLE = 0x05694cc0
INPUT_CALLBACK_REGISTRY_VTABLE = 0x056947c8

AS3_TRAITS_VTABLE = 0x04eaa590
DISPLAY_AS3_VTABLES = (0x04ec3fe0, 0x04ec3e78)
STAGE_VTABLE_RVA = 0x04EA1958
AS3_DYNAMIC_OBJECT_VTABLE_RVA = 0x04ea6df0
AS3_EMPTY_DYNAMIC_TABLE_RVA = 0x05f2cfb0
AS3_ARRAY_VTABLE_RVA = 0x04ea7c80

REGISTRY_RVA = 0x05FC60B0
REGISTRY_LOCKS_REQUEST = (REGISTRY_RVA + 0x60, 8)
DESCRIPTOR_RVA = 0x0610D070
DESCRIPTOR_VTABLE_RVA = 0x056BD1C0
CALLBACK_RVA = 0x047A5850
COMPONENT_VTABLES = {0: 0x056C1DD0, 8: 0x056C1E00, 0x58: 0x056C1F00}


@dataclass(frozen=True, slots=True)
class ScaleformBuildProfile:
    """Immutable per-build Scaleform, AS3, and UI scheduler offset table."""

    build_id: str
    image_size: int
    vt: Mapping[str, int]
    focus_domain_vt: Mapping[str, int]
    vt_class: int
    vt_global: int
    vt_global_traits: int
    vt_class_traits: int
    resource_vtable_rva: int
    manager_vtable_rva: int
    component_vtable_rvas: tuple[tuple[int, int], ...]
    button_group_vtable_rva: int
    text_instance_vtable: int
    text_bridge_vtable: int
    vector_object_vtable: int
    vector_storage_vtable: int
    input_callback_interface_vtable: int
    input_callback_registry_vtable: int
    as3_traits_vtable: int
    display_as3_vtables: tuple[int, ...]
    stage_vtable_rva: int
    as3_dynamic_object_vtable_rva: int
    as3_empty_dynamic_table_rva: int
    as3_array_vtable_rva: int
    registry_rva: int
    descriptor_rva: int
    descriptor_vtable_rva: int
    callback_rva: int

    @property
    def registry_locks_request(self) -> tuple[int, int]:
        return (self.registry_rva + 0x60, 8)

    @property
    def component_vtables(self) -> dict[int, int]:
        return dict(self.component_vtable_rvas)


_PROFILE_4502 = ScaleformBuildProfile(
    build_id=BUILD_ID,
    image_size=IMAGE_SIZE,
    vt=MappingProxyType(dict(VT)),
    focus_domain_vt=MappingProxyType(dict(FOCUS_DOMAIN_VT)),
    vt_class=VT_CLASS,
    vt_global=VT_GLOBAL,
    vt_global_traits=VT_GLOBAL_TRAITS,
    vt_class_traits=VT_CLASS_TRAITS,
    resource_vtable_rva=RESOURCE_VTABLE_RVA,
    manager_vtable_rva=MANAGER_VTABLE_RVA,
    component_vtable_rvas=COMPONENT_VTABLE_RVAS,
    button_group_vtable_rva=BUTTON_GROUP_VTABLE_RVA,
    text_instance_vtable=TEXT_INSTANCE_VTABLE,
    text_bridge_vtable=TEXT_BRIDGE_VTABLE,
    vector_object_vtable=VECTOR_OBJECT_VTABLE,
    vector_storage_vtable=VECTOR_STORAGE_VTABLE,
    input_callback_interface_vtable=INPUT_CALLBACK_INTERFACE_VTABLE,
    input_callback_registry_vtable=INPUT_CALLBACK_REGISTRY_VTABLE,
    as3_traits_vtable=AS3_TRAITS_VTABLE,
    display_as3_vtables=DISPLAY_AS3_VTABLES,
    stage_vtable_rva=STAGE_VTABLE_RVA,
    as3_dynamic_object_vtable_rva=AS3_DYNAMIC_OBJECT_VTABLE_RVA,
    as3_empty_dynamic_table_rva=AS3_EMPTY_DYNAMIC_TABLE_RVA,
    as3_array_vtable_rva=AS3_ARRAY_VTABLE_RVA,
    registry_rva=REGISTRY_RVA,
    descriptor_rva=DESCRIPTOR_RVA,
    descriptor_vtable_rva=DESCRIPTOR_VTABLE_RVA,
    callback_rva=CALLBACK_RVA,
)

KNOWN_SCALEFORM_PROFILES_BY_BUILD: dict[str, ScaleformBuildProfile] = {
    BUILD_ID: _PROFILE_4502,
}


def resolve_scaleform_profile(build_id: str | None) -> ScaleformBuildProfile | None:
    """Return the verified ``ScaleformBuildProfile`` for ``build_id``, failing closed."""
    if not isinstance(build_id, str) or not build_id:
        return None
    return KNOWN_SCALEFORM_PROFILES_BY_BUILD.get(build_id)


def is_scaleform_build_supported(build_id: str | None) -> bool:
    """Return True iff ``build_id`` has a verified Scaleform/UI scheduler profile."""
    return resolve_scaleform_profile(build_id) is not None


def scaleform_profile_for(io) -> ScaleformBuildProfile | None:
    """Return the profile for the build of ``io.session``, or None when unknown."""
    return resolve_scaleform_profile(getattr(getattr(io, 'session', None), 'build_id', None))


def require_scaleform_profile(io) -> ScaleformBuildProfile:
    """Return the profile for the build of ``io.session``; unknown builds fail closed."""
    profile = scaleform_profile_for(io)
    if profile is None:
        raise ValueError('unsupported_build')
    return profile


__all__ = [
    'AS3_ARRAY_VTABLE_RVA',
    'AS3_DYNAMIC_OBJECT_VTABLE_RVA',
    'AS3_EMPTY_DYNAMIC_TABLE_RVA',
    'AS3_TRAITS_VTABLE',
    'BUILD_ID',
    'BUTTON_GROUP_VTABLE_RVA',
    'CALLBACK_RVA',
    'COMPONENT_VTABLES',
    'COMPONENT_VTABLE_RVAS',
    'DESCRIPTOR_RVA',
    'DESCRIPTOR_VTABLE_RVA',
    'DISPLAY_AS3_VTABLES',
    'FIELD_TYPES',
    'FOCUS_DOMAIN_VT',
    'HEAD_FIELDS',
    'HINT_NAMES',
    'IMAGE_SIZE',
    'INPUT_CALLBACK_INTERFACE_VTABLE',
    'INPUT_CALLBACK_REGISTRY_VTABLE',
    'KNOWN_SCALEFORM_PROFILES_BY_BUILD',
    'MANAGER_VTABLE_RVA',
    'MAX_NODES',
    'REGISTRY_LOCKS_REQUEST',
    'REGISTRY_RVA',
    'RESOURCE_VTABLE_RVA',
    'STAGE_VTABLE_RVA',
    'ScaleformBuildProfile',
    'TEXT_BRIDGE_VTABLE',
    'TEXT_INSTANCE_VTABLE',
    'VECTOR_OBJECT_VTABLE',
    'VECTOR_STORAGE_VTABLE',
    'VT',
    'VT_ABC',
    'VT_CLASS',
    'VT_CLASS_TRAITS',
    'VT_FILE',
    'VT_GLOBAL',
    'VT_GLOBAL_TRAITS',
    'is_scaleform_build_supported',
    'require_scaleform_profile',
    'resolve_scaleform_profile',
    'scaleform_profile_for',
]
