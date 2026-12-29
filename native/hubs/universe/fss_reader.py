"""Read-only bridge to the Full Spectrum Scanner: tuner, view, zoom, every signal left to find, and the screen texts.

``FSSCtrl`` and the scanner camera each live in a one-object component pool. The pool stands at a fixed
address and its slab pointer at +0x30 leads straight to the object, so no heap scan is needed. The game
frees ``FSSCtrl`` when the scanner closes. An unknown build, a closed scanner or a value that makes no
sense gives ``None``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import Limits, number
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.watch_reads import ModuleWatchReads
from native.hubs.scaleform.dom import _clean_hud_text, _find_visible_child
from native.hubs.scaleform.memory import _cached_class_name, _display_node_with_name, _read_field_fast
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.resources import (
    _finish_packet, _read_registered_resources_fast, _read_resource_chain_fast,
)
from native.core.profile_resolvers import resolve_singleton_vtables
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.hubs.scaleform.scheduler_discovery import read_ui_scheduler_components


@dataclass(frozen=True)
class FssRecipe:
    ctrl_pool_rva: int
    camera_pool_rva: int
    camera_vtable_rva: int
    system_vtable_rva: int
    body_vtable_rva: int   # in the list: stars, planets, moons and a few asteroid clusters
    other_vtable_rva: int  # and everything else


KNOWN_FSS_RECIPES_BY_BUILD: dict[str, FssRecipe] = {
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': FssRecipe(0x6026570, 0x6025AF0, 0x5264F88, 0x52660B8, 0x52683C8, 0x52688D0),
}

_SLAB = 0x30          # slab pointer inside a pool
_FIRST = 0x80         # first object inside a slab
_PROGRESS = (0x17C, 4)
_TUNER = (0x18C, 4)
_NOT_CALIBRATED = -1.0  # the tuner until the discovery scan was done in this system
# In a signal object: id, state (first byte 1 while it exists, second byte 1 once found), position in metres from the
# camera, place on the tuning bar, half width, lower and upper end of its type's band.
_NO_ID = 0xFFFFFFFF
_CLUSTER_BAND = (0.32, 0.35)  # asteroid clusters. The game does not count them as bodies.
_OBJECT_STATE, _OBJECT_POSITION = 0x1C, 0x20
_OBJECT_ID, _OBJECT_TUNING, _OBJECT_SIZE = 0x10, 0xA8, 0xB8
# The scanner points to an object that lists every signal of the system, in view or not, found or not: number of
# signals, then a pointer to an array of pointers to their objects.
_SYSTEM, _SYSTEM_COUNT, _SYSTEM_LIST, _SYSTEM_SIZE, _SYSTEM_ROOM = (0x138, 8), 0x290, 0x298, 0x2A0, 1024
# The ship moves on, and zoomed in thousands of times that shows, so the positions are read often.
_OBJECTS_PER_PACKET, _REFRESH_SECONDS = 16, 0.3
_MATRIX = 0x1A0       # in the camera object: rows right, up, forward, each 3 floats padded to 16 bytes
# In the camera object, a double: how much of the world the view covers. It is 1.0 in the wide view and shrinks as the
# scanner zooms in. Compared with how far signals are drawn from the middle, from there up to a zoom of 41500.
_COVERS = 0x380
_ROOT_CLASS = 'FssHUDApp'
_REOPENED_SECONDS = 3.0  # without a reading for this long, the screen may have been closed in between
# In a crowded system the game takes signals out of the list and puts them back as the view moves, with the same
# ids. One that is not found is kept for this long after it was last in the list, so the guide keeps its target.
_KEPT_SECONDS = 30.0

Vec3 = tuple[float, float, float]


@dataclass(frozen=True)
class FssSnapshot:
    tuner: float
    right: Vec3
    up: Vec3
    forward: Vec3
    zoom: float = 1.0  # 1.0 in the wide view
    # Id and direction of every signal of the system that is not found yet, in view or not. None: could not be read.
    unfound: tuple[tuple[int, Vec3], ...] | None = None
    # Place on the tuning bar, 0.0 to 1.0, by id, for the same signals.
    tunings: dict[int, float] = field(default_factory=dict)
    bodies: int = 0  # stars, planets and moons seen in the list since the scanner was opened, found or not
    unreadable: tuple[str, ...] = ()  # signals still to be found that cannot be used, and why
    calibrated: bool = True  # False until the discovery scan. Then only the view is known, and no signal is read.


@dataclass(frozen=True)
class FssText:
    """What the scanner screen writes, in the game's language. '' and () mean that it shows nothing there."""

    tuned_type: str
    found: tuple[str, str, str, str] | tuple[()] = ()  # name, title of the detail, detail, distance in light seconds
    prompt: str = ''  # what to do first: hold the key of the discovery scan


def _heap(ptr: int) -> bool:
    return not ptr & 7 and 0x10000 <= ptr < 0x7FF000000000


def _rows(raw: bytes) -> tuple[Vec3, Vec3, Vec3] | None:
    """Three unit vectors at right angles, or None for anything else."""
    rows = tuple(struct.unpack_from('<3f', raw, off) for off in (0, 16, 32))
    for i, a in enumerate(rows):
        for j, b in enumerate(rows[i:], i):
            dot = sum(x * y for x, y in zip(a, b))
            if not math.isfinite(dot) or abs(dot - (i == j)) > 0.01:
                return None
    return rows


@dataclass(frozen=True)
class FssSignal:
    ident: int
    is_body: bool  # a star, planet or moon, and not a belt cluster or a signal source
    found: bool
    tuning: float
    direction: Vec3


def parse_signal(raw: bytes, body_vtable: int, other_vtable: int) -> FssSignal | str | None:
    """One object of the list. None for an unused one, and for one that cannot be used the reason why.

    What an object is, is decided by its type and not by how likely its values look: a limit for the width once hid
    every gas giant. Only what the guide cannot work with is refused, and the caller reports it.
    """
    vtable, ident = struct.unpack_from('<Q', raw)[0], struct.unpack_from('<I', raw, _OBJECT_ID)[0]
    if ident == _NO_ID or raw[_OBJECT_STATE] == 0:
        return None
    if vtable not in (body_vtable, other_vtable):
        return f'{ident}: unknown type'
    found = raw[_OBJECT_STATE + 1] != 0
    tuning, _width, _low, high = struct.unpack_from('<4f', raw, _OBJECT_TUNING)
    position = struct.unpack_from('<3d', raw, _OBJECT_POSITION)
    size = math.hypot(*position)
    usable = 0.0 < size < math.inf and 0.0 <= tuning <= 1.0 and high > 0.0  # a star has no place on the bar
    if not usable and not found:
        return f'{ident}: tuning {tuning:.4g} of {high:.4g}, distance {size:.4g}'
    is_body = vtable == body_vtable and not _CLUSTER_BAND[0] <= tuning <= _CLUSTER_BAND[1]
    return FssSignal(ident, is_body, found, tuning,
                     tuple(part / size for part in position) if usable else (0.0, 0.0, 0.0))


class FssSignals:
    """Every signal that is not found yet: its direction, and its place on the tuning bar."""

    def __init__(self) -> None:
        self._last = self._tried = 0.0
        self.unfound: tuple[tuple[int, Vec3], ...] | None = None
        self.tunings: dict[int, float] = {}
        self.bodies: set[int] = set()  # one can drop out of the list for a while, so they are collected
        self.unreadable: tuple[str, ...] = ()
        self._kept: dict[int, tuple[FssSignal, float]] = {}  # each one not found yet, and when it was last listed

    def update(self, session: Any, system: int, system_slot: int, recipe: FssRecipe) -> None:
        now = time.monotonic()
        if now - self._last > _REOPENED_SECONDS:  # ids can stand for other signals now
            self._tried, self.unfound, self.tunings, self.bodies, self.unreadable = 0.0, None, {}, set(), ()
            self._kept = {}
        self._last = now
        if now - self._tried < _REFRESH_SECONDS:
            return
        self._tried, base = now, session.module_base
        objects = self._read(session, self._system_slots(session, system, system_slot, base + recipe.system_vtable_rva))
        if objects is None:
            return  # keep the last ones: a gap must not look like a signal that was found
        rows = [parse_signal(raw, base + recipe.body_vtable_rva, base + recipe.other_vtable_rva) for raw in objects]
        signals = {row.ident: row for row in rows if isinstance(row, FssSignal)}
        self.unreadable = tuple(row for row in rows if isinstance(row, str))
        self.bodies |= {ident for ident, row in signals.items() if row.is_body}
        for ident, row in signals.items():
            if row.found:
                self._kept.pop(ident, None)  # found: gone at once, so that no target is left behind
            else:
                self._kept[ident] = (row, now)
        self._kept = {ident: kept for ident, kept in self._kept.items() if now - kept[1] <= _KEPT_SECONDS}
        self.unfound = tuple((ident, row.direction) for ident, (row, _seen) in self._kept.items())
        self.tunings = {ident: row.tuning for ident, (row, _seen) in self._kept.items()}

    @staticmethod
    def _system_slots(session: Any, system: int, slot: int, vtable: int) -> dict[int, int]:
        """Address of each signal object and where the pointer to it is. Empty for anything unexpected."""
        if not _heap(system):
            return {}
        try:
            session.begin(4, 200, fast=True)
            head = session.read(system, _SYSTEM_SIZE, slot, system, _SYSTEM_SIZE)
            count, array = struct.unpack_from('<Q', head, _SYSTEM_COUNT)[0], struct.unpack_from('<Q', head, _SYSTEM_LIST)[0]
            if struct.unpack_from('<Q', head)[0] != vtable or not 0 < count <= _SYSTEM_ROOM or not _heap(array):
                return {}
            pointers = struct.unpack(f'<{count}Q', session.read(array, count * 8, system + _SYSTEM_LIST, array, count * 8))
            _finish_packet(session, discard_only=True)
            return {pointer: array + i * 8 for i, pointer in enumerate(pointers) if _heap(pointer)}
        except PacketAnchorChanged:
            return {}
        finally:
            _discard(session)

    @staticmethod
    def _read(session: Any, slots: dict[int, int]) -> list[bytes] | None:
        """All the objects, or None when one is missing."""
        rows, done = list(slots.items()), []
        try:
            for start in range(0, len(rows), _OBJECTS_PER_PACKET):
                session.begin(4, 200, fast=True)
                done.extend(session.read_batch([(address, _OBJECT_SIZE, slot, address, _OBJECT_SIZE)
                                                for address, slot in rows[start:start + _OBJECTS_PER_PACKET]]))
                _finish_packet(session, discard_only=True)
        except PacketAnchorChanged:
            return None
        finally:
            _discard(session)
        return done or None


def _discard(session: Any) -> None:
    if getattr(session, 'packet_id', None) is not None and not getattr(session, 'connection_failed', False):
        try:
            session.discard()
        except NativeReadError:
            pass


def read_fss_state(session: Any, signals: FssSignals | None = None) -> FssSnapshot | None:
    recipe = KNOWN_FSS_RECIPES_BY_BUILD.get(session.build_id)
    _svt = resolve_singleton_vtables(session.build_id, legacy_map=KNOWN_SINGLETON_VTABLES_BY_BUILD)
    ctrl_vt = _svt.get('FSSCtrl') if _svt is not None else None
    if recipe is None or ctrl_vt is None or session.packet_id is not None:
        return None
    base = session.module_base
    pools = (recipe.ctrl_pool_rva + _SLAB, recipe.camera_pool_rva + _SLAB)
    try:
        session.begin(16, 600, fast=True)
        ctrl_slab, cam_slab = (struct.unpack('<Q', raw)[0] for raw in session.module_batch([(p, 8) for p in pools]))
        if not _heap(ctrl_slab) or not _heap(cam_slab):
            return None
        camera = session.read(cam_slab + _FIRST, _COVERS + 8, base + pools[1], cam_slab, _FIRST + _COVERS + 8)
        if struct.unpack_from('<Q', camera)[0] != base + recipe.camera_vtable_rva:
            return None
        rows, covers = _rows(camera[_MATRIX:]), struct.unpack_from('<d', camera, _COVERS)[0]
        if not 1e-9 < covers < 2.0:  # also True for a NaN
            return None
        # Check the type first: object_fields ends the whole session when it does not match.
        ctrl = ctrl_slab + _FIRST
        head = session.read(ctrl, 8, base + pools[0], ctrl_slab, _FIRST + 8)
        if rows is None or struct.unpack('<Q', head)[0] != base + ctrl_vt:
            return None
        fields = session.object_fields(ctrl, ctrl_vt, [_PROGRESS, _TUNER, _SYSTEM])
        progress, tuner = (struct.unpack('<f', fields[key])[0] for key in (_PROGRESS, _TUNER))
        if not -0.01 <= progress <= 1.01 or not (-0.01 <= tuner <= 1.01 or tuner == _NOT_CALIBRATED):
            return None
        _finish_packet(session, discard_only=True)
        zoom = 1.0 / covers
        if tuner == _NOT_CALIBRATED or signals is None:
            return FssSnapshot(tuner, *rows, zoom, calibrated=tuner != _NOT_CALIBRATED)
        signals.update(session, struct.unpack('<Q', fields[_SYSTEM])[0], ctrl + _SYSTEM[0], recipe)
        return FssSnapshot(tuner, *rows, zoom, signals.unfound, signals.tunings,
                           len(signals.bodies), signals.unreadable)
    except PacketAnchorChanged:
        return None  # something moved while it was read; the next poll tries again
    finally:
        _discard(session)


class FssScreen:
    """The body type the scanner is tuned to, and the details of a signal it has zoomed in on."""

    def __init__(self) -> None:
        self.invalidate()

    def invalidate(self) -> None:
        self._where: tuple[int, int, int] | None = None
        self._cache: UISessionCache | None = None
        self._last_read = 0.0

    def read_text(self, session: Any) -> FssText | None:
        """What the screen shows, or None when it could not be read."""
        # The game builds this screen anew on every opening and may reuse addresses, so nothing learned about the
        # last one counts. That is also why the class names are kept here and not in the reader's shared cache.
        now = time.monotonic()
        if now - self._last_read > _REOPENED_SECONDS:
            self.invalidate()
        self._last_read = now
        if self._where is None or self._cache is None:
            self._where, self._cache = None, UISessionCache(session.module_base)
        cache = self._cache
        if session.build_id not in KNOWN_FSS_RECIPES_BY_BUILD or session.packet_id is not None:
            return None
        limits = Limits(max_requests=1500, max_seconds=1.0, max_nodes=128, max_depth=16, max_children=128)
        io = ModuleWatchReads(session, limits, emit=None)
        io.pending_late_texts, io.pending_text_validators = [], []
        try:
            session.begin(limits.max_requests, 1000, fast=True)
            text = None
            if self._where is not None:
                text = self._read(io, session, cache, *self._where)
                if text is None:
                    self._where = None
            else:
                for where in self._resources(io, session):
                    text = self._read(io, session, cache, *where)
                    if text is not None:
                        self._where = where
                        break
            end = _finish_packet(session, discard_only=False)
            return text if isinstance(end, dict) and end.get('validated') is True else None
        except (PacketAnchorChanged, UIReadAborted):
            return None
        except Exception:
            self._where = None
            raise
        finally:
            _discard(session)

    @staticmethod
    def _resources(io: Any, session: Any):
        io._button_group_meta = {}
        registry = read_ui_scheduler_components(
            io.read, io.module_read, build_id=session.build_id, module_base=session.module_base, recheck=False)
        for component in registry['components']:
            group = _read_registered_resources_fast(io, session.module_base, component)
            if group['settled']:
                for row in group['resources']:
                    yield number(row['resource']), number(row['node']) + 16, number(group['manager'])

    @staticmethod
    def _read(io: Any, session: Any, cache: UISessionCache | None, resource: int, slot: int, manager: int) -> FssText | None:
        graph = DiscoveryPacket(io, session.module_base)
        try:
            chain = _read_resource_chain_fast(io, session.module_base, resource, slot, manager)
            root = graph.from_display(number(chain['root']), number(chain['root_owner_slot']))
            if (_cached_class_name(graph, root, cache) != _ROOT_CLASS
                    or _read_field_fast(graph, root, 'isOpen', 'boolean', cache) is not True):
                return None
            top = _display_node_with_name(graph, number(chain['root']), path=[])

            def text(*names: str) -> str:
                node = top
                for name in names:
                    node = node and _find_visible_child(graph, node, (name,), max_depth=2)
                return (_clean_hud_text(graph.menu.text(node)) or '') if node else ''

            name = text('targetInfo', 'objectName')  # this panel is hidden until a signal is identified
            found = (name, text('targetInfo', 'bodyTypeTitle'), text('targetInfo', 'bodyType'),
                     text('zoomLevel', 'zoomDistance')) if name else ()
            return FssText(text('signalAnalysis', 'signalName'), found,
                           text('energyHistogram', 'honkRequiredAnim', 'labelField'))
        except (NativeReadError, UIReadAborted, PacketAnchorChanged):
            raise
        except (ValueError, KeyError, struct.error):
            return None  # some other screen that is loading or closing
