"""Layer 2-3: Unified single-hub runtime architecture for Elite Dangerous."""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import scaleform
    from .build_support import (
        DATA_FLOW_KINDS,
        FEATURES,
        HUB_BACKED_KINDS,
        is_native_data_flow_build_supported,
        native_data_flow_kinds,
        supported_features,
    )
    from .data_flow import DataFlowHub
    from .humanoid_state import HumanoidStateHub
    from .ship_state import ShipStateHub
    from .ui_root import UIRootHub
    from .universe import UniverseHub

_EXPORTS: dict[str, tuple[str, str | None]] = {
    'scaleform': ('.scaleform', None),
    'DATA_FLOW_KINDS': ('.build_support', 'DATA_FLOW_KINDS'),
    'FEATURES': ('.build_support', 'FEATURES'),
    'HUB_BACKED_KINDS': ('.build_support', 'HUB_BACKED_KINDS'),
    'is_native_data_flow_build_supported': ('.build_support', 'is_native_data_flow_build_supported'),
    'native_data_flow_kinds': ('.build_support', 'native_data_flow_kinds'),
    'supported_features': ('.build_support', 'supported_features'),
    'DataFlowHub': ('.data_flow', 'DataFlowHub'),
    'HumanoidStateHub': ('.humanoid_state', 'HumanoidStateHub'),
    'ShipStateHub': ('.ship_state', 'ShipStateHub'),
    'UIRootHub': ('.ui_root', 'UIRootHub'),
    'UniverseHub': ('.universe', 'UniverseHub'),
}

__all__ = [
    'DATA_FLOW_KINDS',
    'DataFlowHub',
    'FEATURES',
    'HUB_BACKED_KINDS',
    'HumanoidStateHub',
    'ShipStateHub',
    'UIRootHub',
    'UniverseHub',
    'is_native_data_flow_build_supported',
    'native_data_flow_kinds',
    'scaleform',
    'supported_features',
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name, __name__)
    value = mod if attr_name is None else getattr(mod, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
