"""Offline unit tests for native.hubs.scaleform.hud.saa (SaaHUDApp reader and helpers)."""
from __future__ import annotations

import math
import os
import struct
import unittest
from unittest.mock import patch

from native.hubs.scaleform.constants import BUILD_ID
from native.hubs.scaleform.hud import saa as saa_mod
from native.hubs.scaleform.hud.saa import (
    SaaHudSnapshot,
    classify_saa_angle_text,
    classify_saa_status_text,
    interpolate_angle_to_px,
    interpolate_incidence_deg,
    read_saa_hud,
)

# Live-verified 4.5.0.2 tick pixel distances from SaaHUDApp.targetLine
LIVE_TICKS: tuple[tuple[float, float], ...] = (
    (30.0, 817.4),
    (60.0, 1215.65),
    (90.0, 1575.6),
    (120.0, 1928.15),
    (150.0, 2286.55),
    (180.0, 2658.9),
)


class _FakeSession:
    def __init__(self, *, build_id: str = BUILD_ID, packet_id=None, validated: bool = True, mem: dict[int, bytes] | None = None):
        self.build_id = build_id
        self.module_base = 0x7FF670EA0000
        self.game = {'pid': 1, 'creation': 't0', 'path': 'EliteDangerous64.exe'}
        self.packet_id = packet_id
        self.connection_failed = False
        self.supports_fast_packet = True
        self._validated = validated
        self._mem = mem or {}

    def begin(self, *args, **kwargs):
        self.packet_id = 1

    def discard(self):
        self.packet_id = None

    def end_retry(self):
        self.packet_id = None
        return {'validated': self._validated, 'identity_and_file_verified_at_end': self._validated, 'elapsed_ms': 4}

    def end(self):
        return self.end_retry()

    def read(self, addr, size, *_args):
        data = self._mem.get(addr)
        if data is None or len(data) < size:
            raise ValueError(f'unmapped {hex(addr)} len={size}')
        return data[:size]

    def module_read(self, rva, size):
        return self.read(self.module_base + rva, size)


class SaaHudHelpersTests(unittest.TestCase):
    def test_classify_saa_status_text(self) -> None:
        self.assertEqual(classify_saa_status_text(None), '')
        self.assertEqual(classify_saa_status_text(''), '')
        self.assertEqual(classify_saa_status_text('$WEAPON_STATUS_too_fast;'), 'too_fast')
        self.assertEqual(classify_saa_status_text('$WEAPON_STATUS_too_close;'), 'too_close')
        self.assertEqual(classify_saa_status_text('$WEAPON_STATUS_outofrange;'), 'out_of_range')
        self.assertEqual(classify_saa_status_text('$WEAPON_STATUS_out_of_ammo;'), 'out_of_ammo')
        self.assertEqual(classify_saa_status_text('$WEAPON_STATUS_reloading;'), 'reloading')
        self.assertEqual(classify_saa_status_text('Too Fast'), 'too_fast')
        self.assertEqual(classify_saa_status_text('속도가 너무 빠릅니다'), 'too_fast')
        self.assertEqual(classify_saa_status_text('Something unexpected'), 'unknown')

    def test_classify_saa_angle_text(self) -> None:
        self.assertEqual(classify_saa_angle_text(None), ('none', None))
        self.assertEqual(classify_saa_angle_text('$SAA_Ring;'), ('ring', None))
        self.assertEqual(classify_saa_angle_text('$SAA_Miss;'), ('miss', None))
        self.assertEqual(classify_saa_angle_text('42.5$DEGREES_SYMBOL;'), ('angle', 42.5))
        self.assertEqual(classify_saa_angle_text('18.2°'), ('angle', 18.2))
        self.assertEqual(classify_saa_angle_text('999.0°'), ('none', None))

    def test_tick_interpolation_round_trip(self) -> None:
        self.assertEqual(interpolate_incidence_deg(0.0, LIVE_TICKS), 0.0)
        self.assertAlmostEqual(interpolate_incidence_deg(817.4, LIVE_TICKS), 30.0, places=2)
        self.assertAlmostEqual(interpolate_incidence_deg(1575.6, LIVE_TICKS), 90.0, places=2)
        self.assertAlmostEqual(interpolate_incidence_deg(512.8, LIVE_TICKS), 512.8 / 817.4 * 30.0, places=1)
        self.assertEqual(interpolate_incidence_deg(5000.0, LIVE_TICKS), 180.0)
        self.assertIsNone(interpolate_incidence_deg(500.0, ()))
        self.assertIsNone(interpolate_incidence_deg(math.nan, LIVE_TICKS))

        for deg, px in LIVE_TICKS:
            self.assertAlmostEqual(interpolate_angle_to_px(deg, LIVE_TICKS), px, places=2)
        self.assertEqual(interpolate_angle_to_px(0.0, LIVE_TICKS), 0.0)
        self.assertEqual(interpolate_angle_to_px(210.0, LIVE_TICKS), 2658.9)
        self.assertIsNone(interpolate_angle_to_px(45.0, ()))

    def test_snapshot_to_record_is_json_safe(self) -> None:
        snap = SaaHudSnapshot(
            active=True,
            target_name='WISE J004945 4',
            coverage_pct=50,
            total_probes=3,
            remaining_probes=2,
            efficiency_target=7,
            tick_distances_px=LIVE_TICKS,
            validated=True,
        )
        rec = snap.to_record()
        self.assertEqual(rec['target_name'], 'WISE J004945 4')
        self.assertEqual(rec['tick_distances_px']['30'], 817.4)
        self.assertTrue(rec['validated'])


class _FakeGraph:
    def __init__(self, tree: dict[int, dict], texts: dict[tuple[int, str], str], fields: dict[tuple[int, str], object]):
        self.nodes = tree
        self._texts = texts
        self._fields = fields


class SaaHudReadTests(unittest.TestCase):
    def test_fail_closed_unsupported_build_and_open_packet(self) -> None:
        bad_build = _FakeSession(build_id='0' * 64)
        self.assertIsNone(read_saa_hud(bad_build))
        open_pkt = _FakeSession(packet_id=9)
        self.assertIsNone(read_saa_hud(open_pkt))

    def test_identity_mismatch_raises(self) -> None:
        sess = _FakeSession()
        with self.assertRaises(ValueError):
            read_saa_hud(sess, game={'pid': 99, 'creation': 'other', 'path': 'EliteDangerous64.exe'})

    def test_read_saa_content_extracts_all_verified_fields_and_suppresses_tokens(self) -> None:
        mem: dict[int, bytes] = {}

        def _make_node(addr: int, name: str, *, vis: bool = True, x_px: float = 0.0, y_px: float = 0.0, rot: float = 0.0) -> dict:
            disp = addr + 0x1000
            as3 = addr + 0x2000
            geom = addr + 0x3000
            mem[disp + saa_mod._DISPLAY_GEOM_PTR_OFFSET] = struct.pack('<Q', geom)
            mem[geom] = struct.pack('<ii16sd', int(round(x_px * 20)), int(round(y_px * 20)), b'\x00' * 16, float(rot))
            return {'address': addr, 'name': name, 'display': disp, 'as3': as3, 'own_visible': vis}

        root = _make_node(0x100000, 'SaaHUDApp')
        content = _make_node(0x110000, '_content')
        ret = _make_node(0x120000, 'reticle')
        ss = _make_node(0x130000, 'scanSummary')
        pct = _make_node(0x131000, 'percentage')
        ps = _make_node(0x140000, 'probeStatus')
        cnt = _make_node(0x141000, 'count', vis=False)
        st_tf = _make_node(0x142000, 'status', vis=True)
        ni_norm = _make_node(0x143000, 'numImpacts', vis=False)
        ni_red = _make_node(0x144000, 'numImpactsRed', vis=True)
        direction = _make_node(0x121000, 'direction', rot=128.197)
        target_dot = _make_node(0x122000, 'targetDot', vis=True, x_px=-317.15, y_px=403.0)
        tline = _make_node(0x123000, 'targetLine')
        tick_nodes = {
            f'tick{int(deg)}': _make_node(0x124000 + i * 0x100, f'tick{int(deg)}', x_px=-dist)
            for i, (deg, dist) in enumerate(LIVE_TICKS)
        }
        side = _make_node(0x150000, 'planetSide')
        front_icon = _make_node(0x151000, 'frontViewIcon', vis=False)
        back_icon = _make_node(0x152000, 'backViewIcon', vis=True)
        gg = _make_node(0x160000, 'gravityGauge')
        dm = _make_node(0x170000, 'discoveredAndMappedBy')
        disc = _make_node(0x171000, 'discoveredBy', vis=True)
        mapped = _make_node(0x172000, 'mappedBy', vis=False)
        flt = _make_node(0x180000, 'dssFilters', vis=True)

        refs = {
            (root['address'], '_content'): content,
            (content['address'], 'reticle'): ret,
            (content['address'], 'scanSummary'): ss,
            (content['address'], 'probeStatus'): ps,
            (content['address'], 'planetSide'): side,
            (content['address'], 'gravityGauge'): gg,
            (content['address'], 'discoveredAndMappedBy'): dm,
            (content['address'], 'dssFilters'): flt,
            (ss['address'], 'percentage'): pct,
            (ps['address'], 'count'): cnt,
            (ps['address'], 'status'): st_tf,
            (ps['address'], 'numImpacts'): ni_norm,
            (ps['address'], 'numImpactsRed'): ni_red,
            (ret['address'], 'direction'): direction,
            (ret['address'], 'targetDot'): target_dot,
            (ret['address'], 'targetLine'): tline,
            (side['address'], 'frontViewIcon'): front_icon,
            (side['address'], 'backViewIcon'): back_icon,
            (dm['address'], 'discoveredBy'): disc,
            (dm['address'], 'mappedBy'): mapped,
            **{(tline['address'], k): v for k, v in tick_nodes.items()},
        }
        fields = {
            (root['address'], 'isOpen'): True,
            (pct['address'], '_valueSet'): True,
            (pct['address'], '_value'): 75,
            (ps['address'], '_totalNumProbes'): 3,
            (ps['address'], '_numProbesRemaining'): 1,
            (ps['address'], '_efficiencyTarget'): 7,
        }
        texts = {
            (ss['address'], 'targetName'): 'WISE J004945 4',
            (ps['address'], 'status'): '$WEAPON_STATUS_too_fast;',
            (ps['address'], 'numImpactsRed'): '8 impacted',
            (ret['address'], 'angleReadout'): '42.5$DEGREES_SYMBOL;',
            (side['address'], 'sideLabel'): 'Back view',
            (gg['address'], 'massText'): '0.7',
            (disc['address'], 'cmdrName'): 'CMDR TESTER',
            (flt['address'], 'filterName'): 'Stratum',
        }

        sess = _FakeSession(mem=mem)
        graph = _FakeGraph({root['address']: root}, texts, fields)

        ref_calls: list[tuple[str, bool]] = []

        def fake_ref(_g, item, fname, _cache, *, text: bool = False):
            ref_calls.append((fname, text))
            return refs.get((item['address'], fname))

        def fake_field(_g, item, fname, _kind, _cache):
            return fields.get((item['address'], fname))

        def fake_text(_g, item, fname, _cache):
            return texts.get((item['address'], fname))

        with (
            patch.object(saa_mod, 'validate_hud_roots_fast', return_value={'targets': [{'graph': graph, 'root': root, 'root_addr': root['address']}]}),
            patch.object(saa_mod, '_read_reference_fast', side_effect=fake_ref),
            patch.object(saa_mod, '_read_field_fast', side_effect=fake_field),
            patch.object(saa_mod, '_read_text_ref', side_effect=fake_text),
        ):
            snap = read_saa_hud(sess)

        self.assertIsNotNone(snap)
        self.assertTrue(snap.active)
        self.assertEqual(snap.target_name, 'WISE J004945 4')
        self.assertEqual(snap.coverage_pct, 75)
        self.assertEqual(snap.total_probes, 3)
        self.assertEqual(snap.remaining_probes, 1)
        self.assertEqual(snap.efficiency_target, 7)
        self.assertEqual(snap.probe_state, 'blocked')
        self.assertEqual(snap.status_kind, 'too_fast')
        # Raw Frontier token must never leak to status_text
        self.assertIsNone(snap.status_text)
        self.assertEqual(snap.num_impacts, 8)
        self.assertTrue(snap.impacts_over_efficiency)
        self.assertEqual(snap.planet_side, 'back')
        self.assertEqual(snap.mass_text, '0.7')
        self.assertEqual(snap.discovered_by, 'CMDR TESTER')
        self.assertIsNone(snap.mapped_by)
        self.assertEqual(snap.active_filter, 'Stratum')
        self.assertEqual(snap.angle_kind, 'angle')
        self.assertEqual(snap.angle_deg, 42.5)
        self.assertAlmostEqual(snap.screen_angle_deg, 218.2, places=1)
        self.assertAlmostEqual(snap.target_dot_x_px, -317.15, places=2)
        self.assertAlmostEqual(snap.target_dot_y_px, 403.0, places=2)
        self.assertEqual(snap.tick_distances_px, LIVE_TICKS)
        self.assertIn(('count', False), ref_calls)
        self.assertIn(('status', True), ref_calls)
        self.assertIn(('numImpacts', True), ref_calls)
        self.assertIn(('numImpactsRed', True), ref_calls)


if __name__ == '__main__':
    unittest.main()
