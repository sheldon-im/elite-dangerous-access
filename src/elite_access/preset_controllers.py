"""Carry stick, throttle and gamepad inputs over when the keyboard preset is rebuilt.

The game stores two slots for a button action (Primary and Secondary) and one
Binding for an axis. The preset writes keyboard keys only, so everything set to
another device is collected first and put back next to the preset's keys.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Collection
import xml.etree.ElementTree as ET


_SLOTS = ('Primary', 'Secondary')
_NOT_CONTROLLERS = frozenset({'', '{NoDevice}', 'Keyboard', 'Mouse'})

# Settings that decide what a throttle lever or a stick axis does.
AXIS_SETTING_TAGS: tuple[str, ...] = (
    'ThrottleRange',
    'BuggyThrottleRange',
    'YawToRollMode',
    'YawToRollSensitivity',
    'YawToRollMode_Landing',
    'YawToRollMode_FAOff',
)


@dataclass
class ControllerInputs:
    actions: dict[str, ET.Element] = field(default_factory=dict)
    settings: dict[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.actions)


def _is_bound(slot: ET.Element | None) -> bool:
    return slot is not None and bool(slot.get('Key')) and slot.get('Device', '') not in ('', '{NoDevice}')


def _is_controller(slot: ET.Element | None) -> bool:
    """True when the input, or a button held with it, is on a stick, throttle or gamepad."""
    return _is_bound(slot) and any(part.get('Device', '') not in _NOT_CONTROLLERS for part in slot.iter())


def collect_controller_inputs(root: ET.Element) -> ControllerInputs:
    found = ControllerInputs()
    for action in root:
        if any(_is_controller(action.find(tag)) for tag in (*_SLOTS, 'Binding')):
            found.actions[action.tag] = deepcopy(action)
    if found.actions:
        for tag in AXIS_SETTING_TAGS:
            element = root.find(tag)
            if element is not None:
                found.settings[tag] = element.get('Value', '')
    return found


def _fill_slot(action: ET.Element, tag: str, source: ET.Element | None) -> None:
    slot = action.find(tag)
    if slot is None:
        slot = ET.SubElement(action, tag)
    slot.clear()
    if source is None:
        slot.set('Device', '{NoDevice}')
        slot.set('Key', '')
        return
    slot.attrib.update(source.attrib)
    slot.extend(deepcopy(list(source)))


def restore_controller_inputs(
    root: ET.Element,
    inputs: ControllerInputs,
    *,
    preset_actions: Collection[str],
    already_in_root: bool,
) -> list[str]:
    """Put the collected inputs back into ``root`` and return the actions that lost a button.

    ``preset_actions`` are the actions whose key the preset sets. They keep that key, so of two
    controller buttons only the first fits. ``already_in_root`` says that ``root`` was built from
    the file the inputs came from, so only the preset's own actions can have changed.
    """
    lost: list[str] = []
    for tag, source in inputs.actions.items():
        if already_in_root and tag not in preset_actions:
            continue
        action = root.find(tag)
        if action is None:
            root.append(deepcopy(source))
            continue
        if _is_controller(source.find('Binding')):
            root[list(root).index(action)] = deepcopy(source)
            continue
        buttons = [deepcopy(slot) for slot in map(source.find, _SLOTS) if _is_controller(slot)]
        keys = [
            deepcopy(slot) for slot in map(action.find, _SLOTS)
            if _is_bound(slot) and not _is_controller(slot)
        ]
        if len(buttons) > 1 and keys and tag in preset_actions:
            buttons = buttons[:1]
            lost.append(tag)
        chosen: list[ET.Element | None] = [*keys[:2 - len(buttons)], *buttons, None]
        for slot_tag, slot in zip(_SLOTS, chosen):
            _fill_slot(action, slot_tag, slot)
        toggle = source.find('ToggleOn')
        if toggle is not None:
            target = action.find('ToggleOn')
            if target is None:
                target = ET.SubElement(action, 'ToggleOn')
            target.attrib.update(toggle.attrib)
    if not already_in_root:
        for tag, value in inputs.settings.items():
            element = root.find(tag)
            if element is None:
                element = ET.SubElement(root, tag)
            element.set('Value', value)
    return lost
