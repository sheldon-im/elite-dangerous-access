"""Notices when the pilot steers with a stick or a controller, so that the mod does not steer against them.

The game's key bindings name the axes for pitch, yaw and roll, and the game's own list of devices says which
hardware a name stands for. Only those axes are read, so a throttle lever that rests anywhere counts for nothing.
Sticks are read through Windows' joystick functions and Xbox controllers through XInput. Both only read.
Tried with a VKB stick (2026-12-24). Every other device rests on the documentation alone.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable
import xml.etree.ElementTree as ET

STEERING_AXES = tuple(
    f'{turn}{kind}' for turn in ('YawAxis', 'PitchAxis', 'RollAxis') for kind in ('Raw', '_Landing', 'Alternate'))
STICK_REST = 0.08  # our own choice, as part of the way from the middle to the end
PAD_REST = 0.27  # just above what Microsoft names for the looser right thumb stick
SEARCH_AGAIN_S = 10.0
# Windows calls the axes X, Y, Z, R, U and V. R is the twist. U and V for the fifth and sixth axis are not tried.
_WINDOWS_AXIS = {'Joy_XAxis': 0, 'Joy_YAxis': 1, 'Joy_ZAxis': 2, 'Joy_RZAxis': 3, 'Joy_RXAxis': 4, 'Joy_RYAxis': 5}
_PAD_AXIS = {'LStickX': 0, 'LStickY': 1, 'RStickX': 2, 'RStickY': 3}
_PAD_NAMES = ('GamePad', 'XB360 Pad')


@dataclass(frozen=True)
class Axis:
    device: str  # the name in the bindings, such as "231D0201" or "T16000M"
    key: str
    rest: float = 0.0  # the dead zone that the player set in the game


def steering_axes(binds: bytes) -> tuple[Axis, ...]:
    """The axes that turn the ship, from the game's bindings file."""
    found = []
    root = ET.fromstring(binds)
    for name in STEERING_AXES:
        for entry in root.findall(name):
            bound = entry.find('Binding')
            device, key = (bound.get('Device'), bound.get('Key')) if bound is not None else (None, None)
            if not device or device in ('{NoDevice}', 'Keyboard', 'Mouse') or not key:
                continue
            zone = entry.find('Deadzone')
            try:
                rest = min(0.9, max(0.0, float(zone.get('Value')))) if zone is not None else 0.0
            except (TypeError, ValueError):
                rest = 0.0
            axis = Axis(device, key, rest)
            if axis not in found:
                found.append(axis)
    return tuple(found)


def device_ids(name: str, mappings: bytes | None) -> frozenset[tuple[int, int]]:
    """Maker and product numbers behind a device name. An unlisted device is named by the numbers themselves."""
    if len(name) == 8:
        try:
            return frozenset({(int(name[:4], 16), int(name[4:], 16))})
        except ValueError:
            pass
    found = set()
    if mappings:
        for entry in (child for child in ET.fromstring(mappings) if child.tag == name):
            for place in (entry, *entry.findall('Alternative')):
                try:
                    found.add((int(place.findtext('VID') or '', 16), int(place.findtext('PID') or '', 16)))
                except ValueError:
                    continue
    return frozenset(found)


class _JoyCaps(ctypes.Structure):
    _fields_ = [('maker', wintypes.WORD), ('product', wintypes.WORD), ('name', wintypes.WCHAR * 32)] + [
        (name, wintypes.UINT) for name in (
            'x0', 'x1', 'y0', 'y1', 'z0', 'z1', 'buttons', 'period0', 'period1', 'r0', 'r1', 'u0', 'u1', 'v0', 'v1',
            'caps', 'max_axes', 'axes', 'max_buttons')
    ] + [('registry', wintypes.WCHAR * 32), ('driver', wintypes.WCHAR * 260)]


class _JoyInfo(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        'size', 'flags', 'x', 'y', 'z', 'r', 'u', 'v', 'buttons', 'button', 'pov', 'reserved1', 'reserved2')]


class _PadState(ctypes.Structure):
    _fields_ = [('packet', wintypes.DWORD), ('buttons', wintypes.WORD), ('left', ctypes.c_ubyte),
                ('right', ctypes.c_ubyte)] + [(name, ctypes.c_short) for name in ('lx', 'ly', 'rx', 'ry')]


class WindowsDevices:
    """Reads the devices. A position runs from -1 to 1 with 0 in the middle."""

    def __init__(self) -> None:
        self._joy = ctypes.WinDLL('winmm')
        self._pad = None
        for name in ('xinput1_4', 'xinput9_1_0'):
            try:
                self._pad = ctypes.WinDLL(name)
                break
            except OSError:
                continue
        self._ranges: dict[int, tuple[tuple[int, int], ...]] = {}

    def sticks(self) -> dict[int, tuple[int, int]]:
        """Maker and product of every connected stick, by its Windows number."""
        found = {}
        for slot in range(min(16, self._joy.joyGetNumDevs())):
            caps = _JoyCaps()
            if self._joy.joyGetDevCapsW(slot, ctypes.byref(caps), ctypes.sizeof(caps)):
                continue
            self._ranges[slot] = tuple((getattr(caps, a + '0'), getattr(caps, a + '1')) for a in 'xyzruv')
            if self.stick(slot) is not None:
                found[slot] = (caps.maker, caps.product)
        return found

    def stick(self, slot: int) -> tuple[float, ...] | None:
        info = _JoyInfo(size=ctypes.sizeof(_JoyInfo), flags=0xFF)
        if self._joy.joyGetPosEx(slot, ctypes.byref(info)):
            return None
        return tuple(
            (2.0 * (getattr(info, a) - low) / (high - low) - 1.0) if high > low else 0.0
            for a, (low, high) in zip('xyzruv', self._ranges[slot]))

    def pads(self) -> list[int]:
        return [slot for slot in range(4) if self.pad(slot) is not None] if self._pad is not None else []

    def pad(self, slot: int) -> tuple[float, ...] | None:
        state = _PadState()
        if self._pad is None or self._pad.XInputGetState(slot, ctypes.byref(state)):
            return None
        return tuple(value / 32768.0 for value in (state.lx, state.ly, state.rx, state.ry))


class SteeringSticks:
    """Answers whether the pilot steers with a stick right now, and when that was last seen."""

    def __init__(
        self, axes: Iterable[Axis] = (), mappings: bytes | None = None, *, devices: Any = None,
        open_devices: Callable[[], Any] = WindowsDevices, clock_ns: Callable[[], int] = time.perf_counter_ns,
    ) -> None:
        self._axes = tuple(axes)
        self._ids = {axis.device: device_ids(axis.device, mappings) for axis in self._axes}
        self._devices, self._open, self._clock_ns = devices, open_devices, clock_ns
        self._lock = threading.Lock()
        self._searched_ns: int | None = None
        self._watched: list[tuple[str, int, int, float]] = []
        self._complete = False
        self._last_ns = 0

    @classmethod
    def from_bindings(cls, bindings: Any, game_folder: Path | None, **kwargs: Any) -> SteeringSticks:
        """Read the bindings that the game uses in the ship. Whatever cannot be read leaves only the keyboard."""
        axes: tuple[Axis, ...] = ()
        mappings = None
        try:
            presets = bindings.get('presets') or []
            preset = presets[1] if len(presets) == 4 else presets[0]
            path = next(entry['path'] for entry in bindings['files'] if entry['preset'] == preset)
            axes = steering_axes(Path(path).read_bytes())
        except (AttributeError, KeyError, IndexError, StopIteration, TypeError, OSError, ET.ParseError):
            pass
        if axes and game_folder is not None:
            try:
                mappings = (Path(game_folder) / 'ControlSchemes' / 'DeviceMappings.xml').read_bytes()
                ET.fromstring(mappings)
            except (OSError, ET.ParseError):
                mappings = None
        return cls(axes, mappings, **kwargs)

    def _search(self) -> None:
        if self._devices is None:
            self._devices = self._open()
        sticks, pads = self._devices.sticks(), self._devices.pads()
        self._watched, found = [], 0
        for axis in self._axes:
            part = axis.key.rsplit('_', 1)[-1]
            if part in _PAD_AXIS and axis.device in _PAD_NAMES:
                places = [('pad', slot, _PAD_AXIS[part], max(PAD_REST, axis.rest)) for slot in pads]
            elif axis.key in _WINDOWS_AXIS:
                places = [('stick', slot, _WINDOWS_AXIS[axis.key], max(STICK_REST, axis.rest))
                          for slot, ids in sticks.items() if ids in self._ids[axis.device]]
            else:
                places = []
            found += bool(places)
            self._watched += places
        self._complete = found == len(self._axes)

    def state(self) -> tuple[bool, int]:
        if not self._axes:
            return False, 0
        with self._lock:
            now = self._clock_ns()
            try:
                if self._searched_ns is None or (
                        not self._complete and now - self._searched_ns > SEARCH_AGAIN_S * 1_000_000_000):
                    self._searched_ns = now
                    self._search()
                read = {place: getattr(self._devices, place[0])(place[1]) for place in {w[:2] for w in self._watched}}
            except (OSError, AttributeError, ValueError, KeyError):
                self._watched, self._complete = [], False
                return False, self._last_ns
            if any(position is None for position in read.values()):
                self._complete = False  # unplugged, so look for it again
            steering = any(
                read[kind, slot] is not None and abs(read[kind, slot][axis]) > rest
                for kind, slot, axis, rest in self._watched)
            if steering:
                self._last_ns = now
            return steering, self._last_ns
