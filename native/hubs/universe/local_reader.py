"""High-frequency pure read-only reader for local planetary-ring asteroids.

Walks Frontier's ``RingCell`` fixed-block slab pool (verified on build 337337,
pool RVA ``0x5F638A0``), projects nearby rocks into the caller's transient
``ReferenceFrame``, batches physics radius reads for the nearest candidates,
and strictly enforces the Fair-Play Gate so unprospected asteroids NEVER expose
mineral composition, content tier, or motherlode identity.
"""
from __future__ import annotations

import math
import struct
from typing import Collection

from elite_access.native_client import NativeReadError
from native.core.memory import _is_plausible_user_ptr, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from native.core.memory import _rethrow_if_packet_dead

from .constants import (
    RING_ASTEROID_CONTENT_F32_OFF,
    RING_ASTEROID_MINERAL_IDS_OFF,
    RING_ASTEROID_MINERAL_PROPS_OFF,
    RING_ASTEROID_MOTHERLODE_ID_OFF,
    RING_ASTEROID_NEXT_OFF,
    RING_ASTEROID_NODE_SIZE,
    RING_ASTEROID_PERSIST_ID_OFF,
    RING_ASTEROID_PHYS_PTR_OFF,
    RING_ASTEROID_PHYS_RADIUS_OFF,
    RING_ASTEROID_PHYS_READ_SIZE,
    RING_ASTEROID_POS_F32_OFF,
    RING_ASTEROID_SCALE_F32_OFF,
    RING_ASTEROID_SUB_VT_OFF,
    RING_CELL_ASTEROID_LIST_HEAD_OFF,
    RING_CELL_EXPECTED_ELEM_SIZE,
    RING_CELL_MAX_SLAB_BYTES,
    RING_CELL_RING_PTR_OFF,
    RING_POOL_ELEM_SIZE_OFF,
    RING_POOL_HDR_SIZE,
    RING_POOL_SLAB_BYTES_OFF,
    RING_POOL_SLAB_COUNT_OFF,
    RING_POOL_SLAB_HEAD_OFF,
    RING_SLAB_DATA_START_OFF,
    RING_SLAB_NEXT_OFF,
    UniverseBuildRecipe,
    classify_asteroid_content,
)
from .models import (
    AsteroidMaterialView,
    LocalEnvironmentView,
    ReferenceFrame,
    RingAsteroidView,
)
from .resource_table import ResourceStringTableReader


_DEFAULT_MAX_SLABS = 8
_DEFAULT_MAX_NODES_PER_CELL = 600
_DEFAULT_MAX_TOTAL_NODES = 4096
_DEFAULT_MAX_ASTEROIDS = 32
_DEFAULT_CELL_CULL_RADIUS_M = 6000.0
_DEFAULT_SMALL_RING_CELL_THRESHOLD = 16
_DEFAULT_FORWARD_CONE_HALF_ANGLE_DEG = 35.0
_DEFAULT_FALLBACK_RADIUS_PER_SCALE_M = 60.0


class LocalRingAsteroidReader:
    """Pure read-only reader for local planetary-ring cells and nearby asteroids."""

    def __init__(
        self,
        *,
        resource_table: ResourceStringTableReader | None = None,
        max_slabs: int = _DEFAULT_MAX_SLABS,
        max_nodes_per_cell: int = _DEFAULT_MAX_NODES_PER_CELL,
        max_total_nodes: int = _DEFAULT_MAX_TOTAL_NODES,
        cell_cull_radius_m: float = _DEFAULT_CELL_CULL_RADIUS_M,
        forward_cone_half_angle_deg: float = _DEFAULT_FORWARD_CONE_HALF_ANGLE_DEG,
    ) -> None:
        self.resource_table = resource_table or ResourceStringTableReader()
        self.max_slabs = max(1, int(max_slabs))
        self.max_nodes_per_cell = max(1, int(max_nodes_per_cell))
        self.max_total_nodes = max(1, int(max_total_nodes))
        self.cell_cull_radius_m = max(500.0, float(cell_cull_radius_m))
        self.forward_cone_half_angle_deg = max(1.0, min(90.0, float(forward_cone_half_angle_deg)))
        # cell_addr -> (ring_addr, head_node_addr, wx, wy, wz) for safe spatial culling
        self._cell_anchors: dict[int, tuple[int, int, float, float, float]] = {}
        self._last_ring_addr: int = 0
        # Pending anchor state staged during unvalidated read_snapshot() packets
        self._staged_anchors: tuple[int, dict[int, tuple[int, int, float, float, float]]] | None = None

    def invalidate(self) -> None:
        self.resource_table.invalidate()
        self._cell_anchors.clear()
        self._last_ring_addr = 0
        self._staged_anchors = None

    def commit_staged_anchors(self) -> None:
        """Promote staged cell anchors after the enclosing watch packet validates."""
        if self._staged_anchors is not None:
            ring_addr, anchors = self._staged_anchors
            self._last_ring_addr = ring_addr
            self._cell_anchors = anchors
            self._staged_anchors = None

    def discard_staged_anchors(self) -> None:
        """Drop uncommitted cell anchors when a watch packet fails validation or aborts."""
        self._staged_anchors = None

    def _apply_anchors(
        self,
        ring_addr: int,
        anchors: dict[int, tuple[int, int, float, float, float]],
        *,
        commit_anchors: bool,
    ) -> None:
        if commit_anchors:
            self._last_ring_addr = ring_addr
            self._cell_anchors = anchors
            self._staged_anchors = None
        else:
            self._staged_anchors = (ring_addr, anchors)

    def _read_slab_header(self, session, recipe: UniverseBuildRecipe) -> tuple[int, int, int, int] | None:
        try:
            hdr = session.module_batch([(recipe.ring_cell_pool_rva, RING_POOL_HDR_SIZE)])[0]
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None
        if len(hdr) < RING_POOL_HDR_SIZE:
            return None
        slab_head = struct.unpack_from('<Q', hdr, RING_POOL_SLAB_HEAD_OFF)[0]
        slab_count = struct.unpack_from('<Q', hdr, RING_POOL_SLAB_COUNT_OFF)[0]
        elem_sz = struct.unpack_from('<Q', hdr, RING_POOL_ELEM_SIZE_OFF)[0]
        slab_bytes = struct.unpack_from('<Q', hdr, RING_POOL_SLAB_BYTES_OFF)[0]
        return (int(slab_head), int(slab_count), int(elem_sz), int(slab_bytes))

    def read_in_packet(
        self,
        session,
        *,
        mb: int,
        recipe: UniverseBuildRecipe,
        ref_frame: ReferenceFrame | None = None,
        prospected_ids: Collection[tuple[int, int]] = (),
        depleted_ids: Collection[tuple[int, int]] = (),
        max_asteroids: int = _DEFAULT_MAX_ASTEROIDS,
        commit_anchors: bool = True,
    ) -> LocalEnvironmentView | None:
        """Read local planetary-ring asteroids inside an ALREADY-OPEN watch packet."""
        pool_hdr = self._read_slab_header(session, recipe)
        if pool_hdr is None:
            return None
        slab_head, slab_count, elem_sz, slab_bytes = pool_hdr
        valid_frame = ref_frame is not None and ref_frame.is_valid()

        # Empty pool (not in a planetary ring): clean non-ring snapshot
        if slab_head == 0 or slab_count == 0:
            self._apply_anchors(0, {}, commit_anchors=commit_anchors)
            return LocalEnvironmentView(
                in_planetary_ring=False,
                active_ring_cell_count=0,
                total_asteroids_scanned=0,
                asteroids=(),
                nearest_surface_m=None,
                has_reference_frame=valid_frame,
                ring_addr=0,
            )

        if not _is_plausible_user_ptr(slab_head):
            return None
        if elem_sz != RING_CELL_EXPECTED_ELEM_SIZE:
            return None
        if not (RING_SLAB_DATA_START_OFF + elem_sz <= slab_bytes <= RING_CELL_MAX_SLAB_BYTES):
            return None

        vt_rc = mb + recipe.ring_cell_vt_rva
        vt_ra_sub = mb + recipe.ring_asteroid_sub_vt_rva
        prospected_set = frozenset(prospected_ids) if prospected_ids else frozenset()
        depleted_set = frozenset(depleted_ids) if depleted_ids else frozenset()
        cap_asteroids = max(1, min(128, int(max_asteroids)))

        # Phase 1: Walk RingCell slabs to collect active cell sentinels and ring address
        active_cells: list[tuple[int, int, int]] = []  # (cell_addr, sentinel, head_node)
        seen_slabs: set[int] = set()
        slabs_read = 0
        ring_addr = 0
        cur_slab = slab_head
        cur_owner = mb + recipe.ring_cell_pool_rva + RING_POOL_SLAB_HEAD_OFF
        slab_limit = min(slab_count + 1, self.max_slabs)

        for _ in range(slab_limit):
            if not _is_plausible_user_ptr(cur_slab) or cur_slab in seen_slabs:
                break
            seen_slabs.add(cur_slab)
            try:
                slab_buf = _read_chunked(
                    session,
                    cur_slab,
                    slab_bytes,
                    cur_owner,
                    cur_slab,
                    slab_bytes + 0x100,
                )
            except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                _rethrow_if_packet_dead(session, exc)
                break
            if len(slab_buf) < RING_SLAB_DATA_START_OFF + elem_sz:
                break
            slabs_read += 1

            nxt_slab = struct.unpack_from('<Q', slab_buf, RING_SLAB_NEXT_OFF)[0]
            slots_n = (len(slab_buf) - RING_SLAB_DATA_START_OFF) // elem_sz
            for idx in range(slots_n):
                off = RING_SLAB_DATA_START_OFF + idx * elem_sz
                if struct.unpack_from('<Q', slab_buf, off)[0] != vt_rc:
                    continue
                cell_addr = cur_slab + off
                if ring_addr == 0:
                    cand_ring = struct.unpack_from('<Q', slab_buf, off + RING_CELL_RING_PTR_OFF)[0]
                    if _is_plausible_user_ptr(cand_ring):
                        ring_addr = int(cand_ring)
                sentinel = cell_addr + RING_CELL_ASTEROID_LIST_HEAD_OFF
                head = struct.unpack_from('<Q', slab_buf, off + RING_CELL_ASTEROID_LIST_HEAD_OFF)[0]
                if head != sentinel and _is_plausible_user_ptr(head):
                    active_cells.append((cell_addr, sentinel, int(head)))

            cur_owner = cur_slab
            cur_slab = int(nxt_slab)

        if slabs_read == 0:
            # Fail closed on transient slab read failure rather than claiming non-ring state
            return None

        if not active_cells:
            self._apply_anchors(ring_addr, {}, commit_anchors=commit_anchors)
            return LocalEnvironmentView(
                in_planetary_ring=ring_addr != 0,
                active_ring_cell_count=0,
                total_asteroids_scanned=0,
                asteroids=(),
                nearest_surface_m=None,
                has_reference_frame=valid_frame,
                ring_addr=ring_addr,
            )

        # Build an isolated working anchor table (never mutate self._cell_anchors mid-packet):
        # - Discard all anchors when ring_addr changed between rings.
        # - Retain a cached anchor ONLY if the slot is still active with the EXACT SAME
        #   (ring_addr, head) pair so recycled slab slots are immediately un-culled.
        working_anchors: dict[int, tuple[int, int, float, float, float]] = {}
        if ring_addr == self._last_ring_addr:
            for cell_addr, _sentinel, head in active_cells:
                prev_anchor = self._cell_anchors.get(cell_addr)
                if prev_anchor is not None and prev_anchor[0] == ring_addr and prev_anchor[1] == head:
                    working_anchors[cell_addr] = prev_anchor

        # Decide which cells to walk (spatial cull when ring has many cells and we have a ReferenceFrame)
        cull_r2 = self.cell_cull_radius_m * self.cell_cull_radius_m
        use_cull = valid_frame and len(active_cells) > _DEFAULT_SMALL_RING_CELL_THRESHOLD
        cells_to_walk: list[tuple[int, int, int]] = []
        if use_cull:
            assert ref_frame is not None
            ox, oy, oz = ref_frame.origin
            for cell_tuple in active_cells:
                anchor = working_anchors.get(cell_tuple[0])
                if anchor is None:
                    cells_to_walk.append(cell_tuple)
                    continue
                dx = anchor[2] - ox
                dy = anchor[3] - oy
                dz = anchor[4] - oz
                if dx * dx + dy * dy + dz * dz <= cull_r2:
                    cells_to_walk.append(cell_tuple)
        else:
            cells_to_walk = active_cells

        # Phase 2: Walk each selected RingCell's circular doubly-linked asteroid list
        raw_candidates: list[dict] = []
        seen_nodes: set[int] = set()
        total_scanned = 0
        use_walk_list = (
            getattr(session, 'supports_walk_list', False) is True
            and callable(getattr(session, 'walk_list', None))
        )
        extract_ranges = (
            (RING_ASTEROID_NEXT_OFF, 8),
            (RING_ASTEROID_SUB_VT_OFF, 8),
            (RING_ASTEROID_POS_F32_OFF, 12),
            (RING_ASTEROID_SCALE_F32_OFF, 4),
            (RING_ASTEROID_PHYS_PTR_OFF, 8),
            (RING_ASTEROID_PERSIST_ID_OFF, 12),
        )
        if prospected_set:
            extract_ranges = extract_ranges + (
                (RING_ASTEROID_MINERAL_IDS_OFF, 6),
                (RING_ASTEROID_MINERAL_PROPS_OFF, 12),
                (RING_ASTEROID_MOTHERLODE_ID_OFF, 2),
                (RING_ASTEROID_CONTENT_F32_OFF, 4),
            )
        walk_emitted_size = sum(sz for _off, sz in extract_ranges)
        walk_max_bytes_cap = 2097152 if getattr(session, '_binary_active', False) else 262144

        def _consume_node(
            node_addr: int,
            cell_addr: int,
            head: int,
            recorded_anchor: bool,
            *,
            sub_vt: int,
            wx: float,
            wy: float,
            wz: float,
            scale: float,
            phys_ptr: int,
            persist_id: tuple[int, int],
            raw_mats: tuple[tuple[int, float], ...] | None = None,
            raw_mlode: int = 0,
            raw_content: float = 0.0,
        ) -> tuple[bool, bool]:
            """Record candidate and return ``(recorded_anchor, should_stop_cell)``."""
            if sub_vt != vt_ra_sub:
                return recorded_anchor, False
            if not (math.isfinite(wx) and math.isfinite(wy) and math.isfinite(wz)):
                return recorded_anchor, False
            if not recorded_anchor:
                working_anchors[cell_addr] = (ring_addr, head, float(wx), float(wy), float(wz))
                recorded_anchor = True
                if use_cull and valid_frame:
                    assert ref_frame is not None
                    ox, oy, oz = ref_frame.origin
                    adx = float(wx) - ox
                    ady = float(wy) - oy
                    adz = float(wz) - oz
                    if adx * adx + ady * ady + adz * adz > cull_r2:
                        # Newly discovered distant cell: anchor recorded, skip remaining rocks in cell
                        return True, True
            if valid_frame:
                assert ref_frame is not None
                fwd_m, right_m, up_m = ref_frame.project_point(wx, wy, wz)
                dist_m = math.sqrt(fwd_m * fwd_m + right_m * right_m + up_m * up_m)
            else:
                fwd_m = right_m = up_m = dist_m = 0.0
            cand: dict = {
                'node': node_addr,
                'cell_addr': cell_addr,
                'persist_id': persist_id,
                'world_pos': (float(wx), float(wy), float(wz)),
                'scale': float(scale) if math.isfinite(scale) and scale > 0.0 else 1.0,
                'phys_ptr': int(phys_ptr),
                'phys_owner': node_addr + RING_ASTEROID_PHYS_PTR_OFF,
                'dist_m': dist_m,
                'fwd_m': fwd_m,
                'right_m': right_m,
                'up_m': up_m,
                'is_prospected': persist_id in prospected_set,
                'is_depleted': persist_id in depleted_set,
            }
            if cand['is_prospected'] and raw_mats is not None:
                cand['raw_mats'] = raw_mats
                cand['raw_mlode'] = int(raw_mlode)
                cand['raw_content'] = float(raw_content)
            raw_candidates.append(cand)
            return recorded_anchor, False

        for cell_addr, sentinel, head in cells_to_walk:
            if total_scanned >= self.max_total_nodes:
                break
            cur = head
            node_owner = sentinel
            cell_steps = 0
            recorded_anchor = cell_addr in working_anchors
            while (
                cur != sentinel
                and _is_plausible_user_ptr(cur)
                and cell_steps < self.max_nodes_per_cell
                and total_scanned < self.max_total_nodes
            ):
                if use_walk_list and (recorded_anchor or not use_cull):
                    if cur in seen_nodes:
                        break
                    walk_limit = min(
                        self.max_nodes_per_cell - cell_steps,
                        self.max_total_nodes - total_scanned,
                        2048,
                    )
                    if walk_limit <= 0:
                        break
                    max_total_bytes = min(
                        max(walk_emitted_size, walk_limit * walk_emitted_size),
                        walk_max_bytes_cap,
                    )
                    try:
                        wl_res = session.walk_list(
                            head_addr=cur,
                            owner_slot=node_owner,
                            expected_owner=cur,
                            span=0x300,
                            sentinel=sentinel,
                            next_off=RING_ASTEROID_NEXT_OFF,
                            node_read_size=RING_ASTEROID_NODE_SIZE,
                            node_span=0x300,
                            max_nodes=walk_limit,
                            max_total_bytes=max_total_bytes,
                            extract_ranges=extract_ranges,
                        )
                    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                        _rethrow_if_packet_dead(session, exc)
                        break
                    nodes_out = wl_res.get('nodes') or ()
                    stop_cell = False
                    last_addr = 0
                    last_next = 0
                    for entry in nodes_out:
                        node_addr = int(entry['addr'])
                        if node_addr in seen_nodes:
                            stop_cell = True
                            break
                        raw = entry.get('bytes', b'')
                        if len(raw) < walk_emitted_size:
                            stop_cell = True
                            break
                        seen_nodes.add(node_addr)
                        cell_steps += 1
                        total_scanned += 1
                        last_addr = node_addr
                        last_next = int(entry['next'])
                        _nxt, sub_vt = struct.unpack_from('<QQ', raw, 0)
                        wx, wy, wz, scale = struct.unpack_from('<4f', raw, 16)
                        phys_ptr, pid_lo, pid_hi = struct.unpack_from('<QQI', raw, 32)
                        raw_mats = None
                        raw_mlode = 0
                        raw_content = 0.0
                        if prospected_set:
                            m0, m1, m2 = struct.unpack_from('<3H', raw, 52)
                            p0, p1, p2 = struct.unpack_from('<3f', raw, 58)
                            raw_mlode, raw_content = struct.unpack_from('<Hf', raw, 70)
                            raw_mats = ((int(m0), float(p0)), (int(m1), float(p1)), (int(m2), float(p2)))
                        recorded_anchor, should_break = _consume_node(
                            node_addr,
                            cell_addr,
                            head,
                            recorded_anchor,
                            sub_vt=sub_vt,
                            wx=wx,
                            wy=wy,
                            wz=wz,
                            scale=scale,
                            phys_ptr=phys_ptr,
                            persist_id=(int(pid_lo), int(pid_hi)),
                            raw_mats=raw_mats,
                            raw_mlode=raw_mlode,
                            raw_content=raw_content,
                        )
                        if should_break:
                            stop_cell = True
                            break
                    if (
                        not stop_cell
                        and wl_res.get('stop_reason') == 'max_total_bytes'
                        and last_addr
                        and last_next != sentinel
                    ):
                        node_owner = last_addr + RING_ASTEROID_NEXT_OFF
                        cur = last_next
                        continue
                    break

                if cur in seen_nodes:
                    break
                seen_nodes.add(cur)
                cell_steps += 1
                total_scanned += 1
                try:
                    nb = session.read(cur, RING_ASTEROID_NODE_SIZE, node_owner, cur, 0x300)
                except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                    _rethrow_if_packet_dead(session, exc)
                    break
                if len(nb) < RING_ASTEROID_NODE_SIZE:
                    break
                nxt = struct.unpack_from('<Q', nb, RING_ASTEROID_NEXT_OFF)[0]
                sub_vt = struct.unpack_from('<Q', nb, RING_ASTEROID_SUB_VT_OFF)[0]
                wx, wy, wz = struct.unpack_from('<3f', nb, RING_ASTEROID_POS_F32_OFF)
                scale = struct.unpack_from('<f', nb, RING_ASTEROID_SCALE_F32_OFF)[0]
                phys_ptr = struct.unpack_from('<Q', nb, RING_ASTEROID_PHYS_PTR_OFF)[0]
                pid_lo, pid_hi = struct.unpack_from('<QI', nb, RING_ASTEROID_PERSIST_ID_OFF)
                raw_mats = None
                raw_mlode = 0
                raw_content = 0.0
                if (int(pid_lo), int(pid_hi)) in prospected_set:
                    m0, m1, m2 = struct.unpack_from('<3H', nb, RING_ASTEROID_MINERAL_IDS_OFF)
                    p0, p1, p2 = struct.unpack_from('<3f', nb, RING_ASTEROID_MINERAL_PROPS_OFF)
                    raw_mlode = struct.unpack_from('<H', nb, RING_ASTEROID_MOTHERLODE_ID_OFF)[0]
                    raw_content = struct.unpack_from('<f', nb, RING_ASTEROID_CONTENT_F32_OFF)[0]
                    raw_mats = ((int(m0), float(p0)), (int(m1), float(p1)), (int(m2), float(p2)))
                recorded_anchor, should_break = _consume_node(
                    cur,
                    cell_addr,
                    head,
                    recorded_anchor,
                    sub_vt=sub_vt,
                    wx=wx,
                    wy=wy,
                    wz=wz,
                    scale=scale,
                    phys_ptr=phys_ptr,
                    persist_id=(int(pid_lo), int(pid_hi)),
                    raw_mats=raw_mats,
                    raw_mlode=raw_mlode,
                    raw_content=raw_content,
                )
                if should_break:
                    break
                node_owner = cur
                cur = int(nxt)

        # Sort by center distance (when ReferenceFrame is present) and keep bounded top-K
        if valid_frame:
            raw_candidates.sort(key=lambda r: (r['dist_m'], r['persist_id']))
        selected = raw_candidates[:cap_asteroids]

        # Phase 3: Read physics bounding radius ONLY for the top-K nearest rocks
        for cand in selected:
            phys = cand['phys_ptr']
            radius_m = max(1.0, cand['scale'] * _DEFAULT_FALLBACK_RADIUS_PER_SCALE_M)
            if _is_plausible_user_ptr(phys):
                try:
                    pb = session.read(
                        phys,
                        RING_ASTEROID_PHYS_READ_SIZE,
                        cand['phys_owner'],
                        phys,
                        0x100,
                    )
                    if len(pb) >= RING_ASTEROID_PHYS_RADIUS_OFF + 4:
                        raw_rad = struct.unpack_from('<f', pb, RING_ASTEROID_PHYS_RADIUS_OFF)[0]
                        if math.isfinite(raw_rad) and 0.5 <= raw_rad <= 5000.0:
                            radius_m = float(raw_rad)
                except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                    _rethrow_if_packet_dead(session, exc)
            cand['radius_m'] = radius_m
            cand['surface_m'] = max(0.0, cand['dist_m'] - radius_m) if valid_frame else 0.0

        # Phase 4: Fair-play mineral string lookup ONLY for prospected rocks in selected
        needed_resource_ids: set[int] = set()
        for cand in selected:
            if not cand['is_prospected']:
                continue
            for mid, prop in cand.get('raw_mats', ()):
                if mid > 0 and math.isfinite(prop) and prop > 0.0:
                    needed_resource_ids.add(mid)
            mlode_id = cand.get('raw_mlode', 0)
            if mlode_id > 0:
                needed_resource_ids.add(mlode_id)

        decoded_names: dict[int, str] = {}
        if needed_resource_ids:
            decoded_names = self.resource_table.resolve_ids_in_packet(
                session,
                mb=mb,
                recipe=recipe,
                resource_ids=needed_resource_ids,
            )

        # Phase 5: Build immutable RingAsteroidView list sorted by surface_m
        views: list[RingAsteroidView] = []
        for cand in selected:
            dist_m = float(cand['dist_m'])
            fwd_m = float(cand['fwd_m'])
            right_m = float(cand['right_m'])
            up_m = float(cand['up_m'])
            if valid_frame and dist_m > 1e-6:
                az_deg = math.degrees(math.atan2(right_m, fwd_m))
                horiz = math.hypot(fwd_m, right_m)
                el_deg = math.degrees(math.atan2(up_m, horiz))
                cos_ang = max(-1.0, min(1.0, fwd_m / dist_m))
                cone_deg = math.degrees(math.acos(cos_ang))
                in_cone = fwd_m > 0.0 and cone_deg <= self.forward_cone_half_angle_deg
            else:
                az_deg = el_deg = 0.0
                in_cone = False

            materials: tuple[AsteroidMaterialView, ...] = ()
            content_level = ''
            motherlode = ''
            if cand['is_prospected']:
                mats: list[AsteroidMaterialView] = []
                for mid, prop in cand.get('raw_mats', ()):
                    if mid <= 0 or not math.isfinite(prop) or prop <= 0.0:
                        continue
                    pct = round(max(0.0, min(100.0, prop * 100.0)), 1)
                    name = decoded_names.get(mid, '')
                    if name:
                        mats.append(AsteroidMaterialView(resource_id=mid, name=name, proportion_pct=pct))
                mats.sort(key=lambda m: (-m.proportion_pct, m.name))
                materials = tuple(mats)
                content_level = classify_asteroid_content(float(cand.get('raw_content', 0.0)))
                mlode_id = int(cand.get('raw_mlode', 0))
                if mlode_id > 0:
                    motherlode = decoded_names.get(mlode_id, '')

            views.append(
                RingAsteroidView(
                    persist_id=cand['persist_id'],
                    world_pos=cand['world_pos'],
                    scale=round(cand['scale'], 3),
                    radius_m=round(float(cand['radius_m']), 1),
                    distance_m=round(dist_m, 1),
                    surface_m=round(float(cand['surface_m']), 1),
                    fwd_m=round(fwd_m, 1),
                    right_m=round(right_m, 1),
                    up_m=round(up_m, 1),
                    azimuth_deg=round(az_deg, 1),
                    elevation_deg=round(el_deg, 1),
                    in_forward_cone=in_cone,
                    is_prospected=bool(cand['is_prospected']),
                    is_depleted=bool(cand['is_depleted']),
                    content_level=content_level,
                    materials=materials,
                    motherlode=motherlode,
                    cell_addr=int(cand['cell_addr']),
                )
            )

        if valid_frame:
            views.sort(key=lambda v: (v.surface_m, v.distance_m, v.persist_id))
        nearest_surface = views[0].surface_m if (valid_frame and views) else None
        self._apply_anchors(ring_addr, working_anchors, commit_anchors=commit_anchors)

        return LocalEnvironmentView(
            in_planetary_ring=True,
            active_ring_cell_count=len(active_cells),
            total_asteroids_scanned=total_scanned,
            asteroids=tuple(views),
            nearest_surface_m=nearest_surface,
            has_reference_frame=valid_frame,
            ring_addr=ring_addr,
        )
