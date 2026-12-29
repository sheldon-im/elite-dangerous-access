"""Verified build-bound Scaleform AS3 & UI scheduler profiles and constants.

Single runtime source for Scaleform/AS3 and UI scheduler constants across
supported Elite Dangerous builds. Unknown builds fail closed via
``resolve_scaleform_profile`` and ``is_scaleform_build_supported``.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from native.core.build_profiles import get_cached_build_profile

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


def _scaleform_profile_from_mapping(build_id: str, raw: Mapping[str, Any]) -> ScaleformBuildProfile:
    return ScaleformBuildProfile(
        build_id=build_id,
        image_size=int(raw['image_size']),
        vt=MappingProxyType(dict(raw['vt'])),
        focus_domain_vt=MappingProxyType(dict(raw['focus_domain_vt'])),
        vt_class=int(raw['vt_class']),
        vt_global=int(raw['vt_global']),
        vt_global_traits=int(raw['vt_global_traits']),
        vt_class_traits=int(raw['vt_class_traits']),
        resource_vtable_rva=int(raw['resource_vtable_rva']),
        manager_vtable_rva=int(raw['manager_vtable_rva']),
        component_vtable_rvas=tuple((int(off), int(vt)) for off, vt in raw['component_vtable_rvas']),
        button_group_vtable_rva=int(raw['button_group_vtable_rva']),
        text_instance_vtable=int(raw['text_instance_vtable']),
        text_bridge_vtable=int(raw['text_bridge_vtable']),
        vector_object_vtable=int(raw['vector_object_vtable']),
        vector_storage_vtable=int(raw['vector_storage_vtable']),
        input_callback_interface_vtable=int(raw['input_callback_interface_vtable']),
        input_callback_registry_vtable=int(raw['input_callback_registry_vtable']),
        as3_traits_vtable=int(raw['as3_traits_vtable']),
        display_as3_vtables=tuple(int(x) for x in raw['display_as3_vtables']),
        registry_rva=int(raw['registry_rva']),
        descriptor_rva=int(raw['descriptor_rva']),
        descriptor_vtable_rva=int(raw['descriptor_vtable_rva']),
        callback_rva=int(raw['callback_rva']),
    )


KNOWN_SCALEFORM_PROFILES_BY_BUILD: dict[str, ScaleformBuildProfile] = {}


def resolve_scaleform_profile(build_id: str | None) -> ScaleformBuildProfile | None:
    """Return the verified ``ScaleformBuildProfile`` for ``build_id``, failing closed."""
    if not isinstance(build_id, str) or not build_id:
        return None
    override = KNOWN_SCALEFORM_PROFILES_BY_BUILD.get(build_id)
    if override is not None:
        return override
    profile = get_cached_build_profile(build_id)
    if profile is None:
        return None
    sf_raw = getattr(profile, 'scaleform_profile', None)
    if not isinstance(sf_raw, Mapping):
        return None
    try:
        return _scaleform_profile_from_mapping(profile.build_id, sf_raw)
    except (KeyError, TypeError, ValueError):
        return None


def is_scaleform_build_supported(build_id: str | None) -> bool:
    """Return True iff ``build_id`` has a verified Scaleform/UI scheduler profile."""
    return resolve_scaleform_profile(build_id) is not None


__all__ = [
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
    'resolve_scaleform_profile',
]
