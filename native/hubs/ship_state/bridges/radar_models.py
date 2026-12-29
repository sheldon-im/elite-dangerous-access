"""Data models, geometry helpers, and raw bucket diagnostics for the 3D radar bridge.

Extracted from ``native/radar_bridge.py`` to keep each native bridge module focused.
Zero writes, zero injection, zero OCR; fail-closed on non-finite or implausible inputs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import struct
from typing import Any

RADAR_VIEWS_OFFSET = 0x80
VIEW_PAIRS_OFFSET = 0x48
RADAR_INST_READ_SIZE = 0x300
RADAR_VISIBLE_OFFSET = 0x2D0
RADAR_VISIBLE_OFFSET_BY_BUILD: dict[str, int] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': 0x2D0,
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x2F0,
}
_RADAR_VISIBLE_BASELINE: dict[str, int] = dict(RADAR_VISIBLE_OFFSET_BY_BUILD)


def radar_visible_offset(build_id: str | None) -> int | None:
    """Return the verified ``RadarRenderInstance`` visibility byte offset for ``build_id``."""
    from native.core.profile_resolvers import resolve_scalar  # noqa: PLC0415

    off = resolve_scalar(
        build_id,
        'radar_visible_offset',
        legacy_map=RADAR_VISIBLE_OFFSET_BY_BUILD,
        baseline_map=_RADAR_VISIBLE_BASELINE,
    )
    if not isinstance(off, int) or off < 0 or off >= RADAR_INST_READ_SIZE:
        return None
    return off

# Blip buckets: (offset, stride, shape, hollow, hardpoints, targeted)
BLIP_BUCKETS: tuple[tuple[int, int, str, bool, bool, bool], ...] = (
    (0x30, 28, 'cube', False, False, False),
    (0x48, 28, 'cube', True, False, False),
    (0x60, 28, 'pyramid', False, True, False),
    (0x78, 28, 'pyramid', True, True, False),
    (0x90, 28, 'cube', False, False, True),
    (0xA8, 28, 'pyramid', False, True, True),
)

# Sphere buckets: (offset, stride, kind, is_hazard)
SPHERE_BUCKETS: tuple[tuple[int, int, str, bool], ...] = (
    (0x1F8, 32, 'hazard_body', True),
    (0x1E0, 32, 'body', False),
    (0xC0, 32, 'small_sphere', False),
)

# Live-verified selection bracket bucket on radar_inst (stride 32: [r, g, b, a, x, y, z, scale]).
# Populated for ANY currently targeted object on radar (ships, cargo canisters, materials, wakes).
RADAR_TARGET_BRACKET_OFFSET = 0x168
RADAR_TARGET_BRACKET_STRIDE = 32

_USER_ADDR_MIN = 0x10000
_USER_ADDR_MAX = 1 << 47
_MAX_VIEWS = 32
_MAX_PAIRS = 32
_MAX_RADAR_INST_READS = 224
_PACKET_MAX_COMMANDS = 320  # >= 1(obj) + 1(views) + 2*32(vhdr/pairs) + 224(rinst) + 10(buckets) = 300
_MAX_BLIPS_PER_BUCKET = 96
_MAX_SPHERES_PER_BUCKET = 32
_MAX_COORD_ABS = 4.0
_MAX_SPHERE_COORD_ABS = 120.0
_MAX_SPHERE_RADIUS = 50.0
_ESCAPE_AXIS_THRESHOLD = 0.28
_STAR_BEHIND_SAFE_Z = -0.65
_STAR_CLEAR_OF_NOSE_Z = 0.10
_STAR_DEAD_AHEAD_Z = 0.45
_STAR_DEAD_AHEAD_LATERAL = 0.28


def _is_plausible_user_ptr(addr: int) -> bool:
    return type(addr) is int and _USER_ADDR_MIN <= addr < _USER_ADDR_MAX and (addr & 7) == 0


def _finite_coords(x: float, y: float, z: float, *, max_abs: float = _MAX_COORD_ABS) -> bool:
    return (
        math.isfinite(x) and math.isfinite(y) and math.isfinite(z)
        and abs(x) <= max_abs and abs(y) <= max_abs and abs(z) <= max_abs
    )


def _finite_rgba(r: float, g: float, b: float, a: float) -> bool:
    return (
        math.isfinite(r) and math.isfinite(g) and math.isfinite(b) and math.isfinite(a)
        and -0.05 <= r <= 2.5 and -0.05 <= g <= 2.5 and -0.05 <= b <= 2.5 and 0.0 <= a <= 2.5
    )


def classify_danger_rgba(rgba: tuple[float, float, float, float] | None) -> bool:
    """Return True when a radar sphere RGBA matches live crimson exclusion danger."""
    if not isinstance(rgba, (tuple, list)) or len(rgba) != 4:
        return False
    vals: list[float] = []
    for comp in rgba:
        if isinstance(comp, bool) or not isinstance(comp, (int, float)):
            return False
        f = float(comp)
        if not math.isfinite(f):
            return False
        vals.append(f)
    r, g, b, a = vals
    if not _finite_rgba(r, g, b, a):
        return False
    return r >= 0.20 and g <= 0.05


def compute_star_escape_vector(
    x: float,
    y: float,
    z: float,
) -> tuple[tuple[float, float, float], str, bool]:
    """Compute safe ship-local escape vector ``(er, eu, ef)`` away from a celestial body.

    The star/body sits at ship-local ``(x=Right, y=Up, z=Forward)``.
    Steer toward ``(er, eu)`` to swing the star directly behind the ship (``z <= -0.65``).

    Returns ``(escape_local_ruf, escape_direction_code, behind_safe)``:
    - When the star is already behind the ship (``uz <= -0.65``), returns
      ``((0.0, 0.0, 1.0), 'forward_clear', True)``.
    - When the star is nearly dead ahead (``uz >= 0.45`` and lateral offset ``< 0.28``),
      biases cleanly UP (``(0.0, 1.0, 0.0), 'up', False``) so pitch-up avoids stall.
    - Otherwise returns unit escape direction away from ``(x, y)`` in ship frame.
    """
    if not _finite_coords(x, y, z, max_abs=_MAX_SPHERE_COORD_ABS):
        return ((0.0, 1.0, 0.0), 'up', False)
    dist = math.sqrt(x * x + y * y + z * z)
    if dist < 1e-5:
        return ((0.0, 1.0, 0.0), 'up', False)
    ux = x / dist
    uy = y / dist
    uz = z / dist

    if uz <= _STAR_BEHIND_SAFE_Z:
        return ((0.0, 0.0, 1.0), 'forward_clear', True)

    lat = math.hypot(ux, uy)
    if uz >= _STAR_DEAD_AHEAD_Z and lat < _STAR_DEAD_AHEAD_LATERAL:
        return ((0.0, 1.0, 0.0), 'up', False)

    er = -ux
    eu = -uy
    ef = max(0.0, -uz)
    if lat > 1e-5:
        scale = 1.0 / lat
        er_n = er * scale
        eu_n = eu * scale
    else:
        er_n = 0.0
        eu_n = 1.0

    horiz = 'right' if er_n >= _ESCAPE_AXIS_THRESHOLD else ('left' if er_n <= -_ESCAPE_AXIS_THRESHOLD else None)
    vert = 'up' if eu_n >= _ESCAPE_AXIS_THRESHOLD else ('down' if eu_n <= -_ESCAPE_AXIS_THRESHOLD else None)
    if vert and horiz:
        code = f'{vert}_{horiz}'
    elif vert:
        code = vert
    elif horiz:
        code = horiz
    else:
        code = 'up'
        er_n, eu_n = 0.0, 1.0

    vec_len = math.sqrt(er_n * er_n + eu_n * eu_n + ef * ef)
    if vec_len > 1e-5:
        escape_vec = (er_n / vec_len, eu_n / vec_len, ef / vec_len)
    else:
        escape_vec = (0.0, 1.0, 0.0)
    return (escape_vec, code, False)


def radar_local_to_compass_vector(
    x: float,
    y: float,
    z: float,
    *,
    align_deg: float = 5.0,
) -> tuple[tuple[float, float, float], float, float, float, bool, bool]:
    """Convert ship-local radar ``(x=Right, y=Up, z=Forward)`` to compass ``(vx=Right, vy=Forward, vz=Up)``.

    Returns ``((vx, vy, vz), azimuth_deg, elevation_deg, off_axis_deg, in_front, aligned)``.
    """
    if not _finite_coords(x, y, z, max_abs=_MAX_SPHERE_COORD_ABS):
        return (0.0, 1.0, 0.0), 0.0, 0.0, 0.0, True, False
    mag = math.sqrt(x * x + y * y + z * z)
    if mag < 1e-6:
        return (0.0, 1.0, 0.0), 0.0, 0.0, 0.0, True, True
    vx = x / mag
    vy = z / mag
    vz = y / mag
    in_front = vy >= 0.0
    azimuth_deg = round(math.degrees(math.atan2(vx, vy)), 2)
    elevation_deg = round(math.degrees(math.asin(max(-1.0, min(1.0, vz)))), 2)
    off_axis_deg = round(math.degrees(math.acos(max(-1.0, min(1.0, vy)))), 2)
    aligned = bool(in_front and off_axis_deg <= align_deg)
    return (round(vx, 4), round(vy, 4), round(vz, 4)), azimuth_deg, elevation_deg, off_axis_deg, in_front, aligned


@dataclass(frozen=True)
class RadarSphere:
    """A 3D spherical body on the ship radar (star, planet, or exclusion sphere)."""

    kind: str
    is_hazard: bool
    x: float
    y: float
    z: float
    radius: float
    rgba: tuple[float, float, float, float]
    distance_norm: float
    clock: int
    elevation: str
    escape_local_ruf: tuple[float, float, float]
    escape_direction_code: str
    behind_safe: bool
    body_class: str = 'unknown'
    is_danger_rgba: bool = False

    @property
    def clear_of_nose(self) -> bool:
        """True once the celestial sphere is at or behind the ship's beam (~84+ deg from nose)."""
        if self.behind_safe:
            return True
        if self.distance_norm <= 1e-5:
            return False
        return (self.z / self.distance_norm) <= _STAR_CLEAR_OF_NOSE_Z

    def to_record(self) -> dict[str, Any]:
        return {
            'kind': self.kind,
            'is_hazard': self.is_hazard,
            'body_class': self.body_class,
            'is_danger_rgba': self.is_danger_rgba,
            'xyz': [round(self.x, 3), round(self.y, 3), round(self.z, 3)],
            'radius': round(self.radius, 3),
            'distance_norm': round(self.distance_norm, 3),
            'clock': self.clock,
            'elevation': self.elevation,
            'escape_direction_code': self.escape_direction_code,
            'behind_safe': self.behind_safe,
            'clear_of_nose': self.clear_of_nose,
        }


@dataclass(frozen=True)
class RadarCelestialEntry:
    """One native ``radar_obj + 0x90`` celestial entry (stride ``0xD0``)."""

    entry_kind: int
    icon_type: int
    body_class: str
    scale: float
    x: float
    y: float
    z: float
    has_sphere: bool
    radius: float
    rgba: tuple[float, float, float, float]
    is_danger_rgba: bool
    style: int


@dataclass(frozen=True)
class RadarBlip:
    """A 3D ship/wake/canister contact on the ship radar."""

    shape: str
    hollow: bool
    hardpoints: bool
    targeted: bool
    affiliation: str
    x: float
    y: float
    z: float
    rgba: tuple[float, float, float, float]
    distance_norm: float
    clock: int
    elevation: str
    distance_m: float | None = None
    speed_mps: float | None = None
    closing_speed_mps: float | None = None
    local_xyz_m: tuple[float, float, float] | None = None
    sensor_enriched: bool = False

    def to_record(self) -> dict[str, Any]:
        rec: dict[str, Any] = {
            'shape': self.shape,
            'hollow': self.hollow,
            'hardpoints': self.hardpoints,
            'targeted': self.targeted,
            'affiliation': self.affiliation,
            'xyz': [round(self.x, 3), round(self.y, 3), round(self.z, 3)],
            'distance_norm': round(self.distance_norm, 3),
            'clock': self.clock,
            'elevation': self.elevation,
        }
        if self.distance_m is not None:
            rec['distance_m'] = round(self.distance_m, 1)
        if self.speed_mps is not None:
            rec['speed_mps'] = round(self.speed_mps, 1)
        if self.closing_speed_mps is not None:
            rec['closing_speed_mps'] = round(self.closing_speed_mps, 1)
        if self.sensor_enriched:
            rec['sensor_enriched'] = True
        return rec


@dataclass(frozen=True)
class RadarSnapshot:
    """Immutable pure-RPM snapshot of the ship 3D holographic radar."""

    visible: bool
    spheres: tuple[RadarSphere, ...] = ()
    small_spheres: tuple[RadarSphere, ...] = ()
    blips: tuple[RadarBlip, ...] = ()
    targeted_position: tuple[float, float, float] | None = None
    radar_sys_addr: int = 0
    radar_inst_addr: int = 0
    radar_obj_addr: int = 0
    sensor_enriched: bool = False
    own_speed_mps: float | None = None
    targeted_distance_m: float | None = None
    targeted_closing_speed_mps: float | None = None
    lead_position: tuple[float, float, float] | None = None
    lead_offset_deg: float | None = None
    gimbal_tracking: bool = False
    view_count: int = 0
    pair_count: int = 0
    raw_visible_byte: int | None = None
    raw_blip_count: int = 0
    raw_sphere_count: int = 0
    raw_bracket_count: int = 0
    celestial_entries: tuple[RadarCelestialEntry, ...] = ()

    @property
    def aim_position(self) -> tuple[float, float, float] | None:
        """Best 3D combat aim vector: live predictive lead when finite and in front, else locked target."""
        lp = self.lead_position
        if (
            isinstance(lp, (tuple, list))
            and len(lp) == 3
            and all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) for v in lp)
            and float(lp[2]) > 0.0
        ):
            return (float(lp[0]), float(lp[1]), float(lp[2]))
        return self.targeted_position

    @property
    def primary_body(self) -> RadarSphere | None:
        """Return the most threatening celestial body (hazard sphere first, else closest/largest)."""
        if not self.spheres:
            return None
        return min(
            self.spheres,
            key=lambda s: (0 if s.is_hazard else 1, s.distance_norm - min(0.5, s.radius * 0.5), -s.radius),
        )

    @property
    def targeted_blip(self) -> RadarBlip | None:
        for b in self.blips:
            if b.targeted:
                return b
        return None

    def to_record(self) -> dict[str, Any]:
        pb = self.primary_body
        tp = self.targeted_position
        rec: dict[str, Any] = {
            'visible': self.visible,
            'sphere_count': len(self.spheres),
            'small_sphere_count': len(self.small_spheres),
            'blip_count': len(self.blips),
            'primary_body': pb.to_record() if pb is not None else None,
            'targeted_xyz': [round(tp[0], 3), round(tp[1], 3), round(tp[2], 3)] if tp is not None else None,
            'hostile_count': sum(1 for b in self.blips if b.affiliation == 'hostile_red'),
            'armed_count': sum(1 for b in self.blips if b.hardpoints),
            'radar_sys_addr': hex(self.radar_sys_addr) if self.radar_sys_addr else '0x0',
        }
        if self.sensor_enriched:
            rec['sensor_enriched'] = True
        if self.targeted_distance_m is not None:
            rec['targeted_distance_m'] = round(self.targeted_distance_m, 1)
        if self.targeted_closing_speed_mps is not None:
            rec['targeted_closing_speed_mps'] = round(self.targeted_closing_speed_mps, 1)
        if self.own_speed_mps is not None:
            rec['own_speed_mps'] = round(self.own_speed_mps, 1)
        if self.lead_offset_deg is not None:
            rec['lead_offset_deg'] = round(self.lead_offset_deg, 2)
        if self.gimbal_tracking:
            rec['gimbal_tracking'] = True
        if not self.visible:
            rec['radar_inst_addr'] = hex(self.radar_inst_addr) if self.radar_inst_addr else '0x0'
            rec['radar_obj_addr'] = hex(self.radar_obj_addr) if self.radar_obj_addr else '0x0'
            rec['view_count'] = int(self.view_count)
            rec['pair_count'] = int(self.pair_count)
            rec['raw_visible_byte'] = self.raw_visible_byte
            rec['raw_blip_count'] = int(self.raw_blip_count)
            rec['raw_sphere_count'] = int(self.raw_sphere_count)
            rec['raw_bracket_count'] = int(self.raw_bracket_count)
        return rec


@dataclass
class RadarBridgeCache:
    """Per-process cache for RadarRenderSystem singleton address and scan cooldown."""

    module_base: int | None = None
    radar_vtable_rva: int | None = None
    radar_sys_addr: int | None = None
    last_view_idx: int | None = None
    last_pair_idx: int | None = None
    last_rinst_addr: int | None = None
    xform_type_id: int | None = None
    gunsight_addr: int | None = None
    gunsight_vt: int | None = None
    gunsight_vt_off: int = 0
    gunsight_tree_count: int = 0
    gunsight_cached_nodes: tuple[tuple[int, int], ...] = ()
    gunsight_last_walk_mono: float = -1e9
    gunsight_last_locked_handle: int = 0
    last_scan_mono: float = -1e9
    failing_since: float | None = None  # since when the known radar gives no reading
    failed_at: float = -1e9  # and the last time it gave none
    search_from: int = 0  # where the next slice of the search begins; 0 means no search is under way
    scan_cooldown_s: float = 3.0
    invisible_rescan_cooldown_s: float | None = None
    pid: int | None = None
    creation: str | None = None
    build_id: str | None = None
    red_since: dict[int, tuple[float, float]] = field(default_factory=dict)

    def carried_over(self) -> RadarBridgeCache:
        """What stays true when only the collector restarts, which is where the radar is and how far the search got.

        The next read checks that it is the same game process, and the object's type.
        """
        return RadarBridgeCache(
            module_base=self.module_base, radar_vtable_rva=self.radar_vtable_rva, radar_sys_addr=self.radar_sys_addr,
            last_scan_mono=self.last_scan_mono, search_from=self.search_from, scan_cooldown_s=self.scan_cooldown_s,
            invisible_rescan_cooldown_s=self.invisible_rescan_cooldown_s,
            pid=self.pid, creation=self.creation, build_id=self.build_id)

    def invalidate(self) -> None:
        self.red_since = {}
        self.failing_since = None
        self.search_from = 0
        self.radar_sys_addr = None
        self.last_view_idx = None
        self.last_pair_idx = None
        self.last_rinst_addr = None
        self.gunsight_addr = None
        self.gunsight_vt = None
        self.gunsight_vt_off = 0
        self.gunsight_tree_count = 0
        self.gunsight_cached_nodes = ()
        self.gunsight_last_walk_mono = -1e9
        self.gunsight_last_locked_handle = 0


def _raw_bucket_counts(raw: bytes) -> tuple[int, int, int]:
    """Unpack raw Cobra vector header counts from blip, sphere, and bracket buckets."""
    if len(raw) < RADAR_INST_READ_SIZE:
        return 0, 0, 0
    raw_blips = 0
    for off, _stride, _shape, _hollow, _hp, _tgt in BLIP_BUCKETS:
        _cap, cnt, dptr = struct.unpack_from('<QQQ', raw, off)
        if 0 < cnt <= _MAX_BLIPS_PER_BUCKET and _is_plausible_user_ptr(dptr):
            raw_blips += int(cnt)
    raw_spheres = 0
    for off, _stride, _kind, _is_haz in SPHERE_BUCKETS:
        _cap, cnt, dptr = struct.unpack_from('<QQQ', raw, off)
        if 0 < cnt <= _MAX_SPHERES_PER_BUCKET and _is_plausible_user_ptr(dptr):
            raw_spheres += int(cnt)
    _tcap, tcnt, tdptr = struct.unpack_from('<QQQ', raw, RADAR_TARGET_BRACKET_OFFSET)
    raw_brackets = int(tcnt) if (0 < tcnt <= 4 and _is_plausible_user_ptr(tdptr)) else 0
    return raw_blips, raw_spheres, raw_brackets
