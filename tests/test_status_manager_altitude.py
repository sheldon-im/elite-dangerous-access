"""Offline KO/EN regression tests for build-resolved StatusManager altitude offsets (Issue #45)."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.accessibility import AccessibilityEngine
from elite_access.i18n import use_language
from elite_access.planetary_monitor import PlanetaryFlightMonitor
from elite_access.protocol import Observation
from native.build_profiles import (
    clear_build_profile_cache,
    compute_content_sha256,
    load_build_profile,
    validate_profile_dict,
)
from native.status_bridge import (
    KNOWN_STATUS_PROFILES_BY_BUILD,
    NativeStatusBridge,
    _WARNED_UNVERIFIED_ALTITUDE_BUILDS,
    resolve_status_manager_offsets,
)

BUILD_ED5A = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
BUILD_ACF = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
BUILD_AB6 = 'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e'
BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
UNKNOWN_BUILD = '0' * 64

MOD_BASE = 0x140000000
SLAB_BASE = 0x20EB1000000
HEADING_SEQUENCE = (232, 191, 157, 153, 7, 3, 1, 359)


class _StatusMemorySession:
    def __init__(self, build_id: str, *, slab_size: int = 0x1000) -> None:
        prof = KNOWN_STATUS_PROFILES_BY_BUILD[build_id]
        self.build_id = build_id
        self.module_base = MOD_BASE
        self.game = {'pid': 4242, 'creation': '134409790599029478', 'build_id': build_id}
        self._slab_rva = prof.pool_slab_rva
        self.status_mgr_addr = SLAB_BASE + prof.slab_instance_offset
        self._slab = bytearray(slab_size)
        struct.pack_into('<Q', self._slab, 0x48, slab_size)
        struct.pack_into('<Q', self._slab, prof.slab_instance_offset, MOD_BASE + prof.vtable_rva)

    def module_batch(self, reqs: list[tuple[int, int]]) -> list[bytes]:
        out: list[bytes] = []
        for rva, sz in reqs:
            if rva == self._slab_rva and sz == 8:
                out.append(struct.pack('<Q', SLAB_BASE))
            else:
                out.append(b'\x00' * sz)
        return out

    def read(self, addr: int, size: int, *_args) -> bytes:
        if SLAB_BASE <= addr and addr + size <= SLAB_BASE + len(self._slab):
            rel = addr - SLAB_BASE
            return bytes(self._slab[rel:rel + size])
        return b''

    def write_at(self, inst_off: int, data: bytes) -> None:
        rel = (self.status_mgr_addr - SLAB_BASE) + inst_off
        self._slab[rel:rel + len(data)] = data


def _write_flags(sess: _StatusMemorySession, *, flags: int, flags2: int = 0, flags_base: int = 0x98) -> None:
    fb = bytes(
        [(flags >> i) & 1 for i in range(32)]
        + [(flags2 >> i) & 1 for i in range(24)]
    )
    sess.write_at(flags_base, fb)


def _populate_core(
    sess: _StatusMemorySession,
    *,
    flags: int,
    flags2: int = 0,
    lat: float = 12.345,
    lon: float = -67.89,
    alt_f32: float | None = 85000.0,
    planet_radius: float = 1250000.0,
    prev_heading: int = 232,
    heading: int = 191,
    alt_off: int = 0x110,
    heading_off: int = 0x138,
) -> None:
    sess.write_at(0x88, struct.pack('<fB', 0.25, 1))
    _write_flags(sess, flags=flags, flags2=flags2)
    sess.write_at(0xD0, struct.pack('<4i', 0, 2, 4, 2))
    sess.write_at(0xE0, struct.pack('<i', 0))
    sess.write_at(0x100, struct.pack('<q', 123456))
    sess.write_at(0x108, struct.pack('<2f', lat, lon))
    if alt_f32 is not None:
        sess.write_at(alt_off, struct.pack('<f', alt_f32))
    sess.write_at(0x114, struct.pack('<4f', planet_radius, 8.0, 0.5, 0.0))
    sess.write_at(0x128, struct.pack('<2f', 1.0, 1.0))
    # Poison legacy +0x134 prev_heading debounce slot.
    sess.write_at(0x134, struct.pack('<i', prev_heading))
    sess.write_at(heading_off, struct.pack('<i', heading))
    sess.write_at(0x13C, struct.pack('<i', 0))


def _orb(*, pitch: float = 0.0, gravity_g: float = 0.4):
    return SimpleNamespace(
        active=True,
        pitch_deg=pitch,
        roll_deg=0.0,
        gravity_g=gravity_g,
        landing_guide_shown=False,
        landing_guide_state=0,
        suitable_terrain=False,
        landing_locked=False,
        landing_feedback=None,
    )


def _hud(*, speed: str | None = None, cruise_dist: str | None = None):
    return SimpleNamespace(
        target_distance=None,
        cruise_distance=cruise_dist,
        speed_text=speed,
    )


class StatusManagerAltitudeTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_build_profile_cache()
        _WARNED_UNVERIFIED_ALTITUDE_BUILDS.clear()
        self.addCleanup(clear_build_profile_cache)
        self.addCleanup(_WARNED_UNVERIFIED_ALTITUDE_BUILDS.clear)

    def _run_stream_through_planetary(
        self,
        build_id: str,
        sess: _StatusMemorySession,
        *,
        lang: str,
        supercruise: bool,
        pitch: float,
        alt_sequence: list[float],
        speed: str | None = None,
        glide_mode: bool = False,
    ) -> list[tuple[str, int, str]]:
        flags = (1 << 21) | (1 << 24)
        if supercruise:
            flags |= (1 << 4)
        flags2 = (1 << 12) if glide_mode else 0
        now = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)
        seq = 0
        bridge = NativeStatusBridge()
        all_alerts: list[tuple[str, int, str]] = []
        with use_language(lang):
            engine = AccessibilityEngine(now=lambda: now)
            mon = PlanetaryFlightMonitor()
            prev_hdg = HEADING_SEQUENCE[0]
            for idx, (hdg, alt_v) in enumerate(zip(HEADING_SEQUENCE, alt_sequence)):
                _populate_core(
                    sess,
                    flags=flags,
                    flags2=flags2,
                    alt_f32=alt_v,
                    prev_heading=prev_hdg,
                    heading=hdg,
                )
                prev_hdg = hdg
                snap = bridge.read_snapshot(sess, sess.game)
                self.assertIsNotNone(snap)
                assert snap is not None
                payload = snap.to_status_dict()
                payload['timestamp'] = (now + timedelta(seconds=idx)).strftime('%Y-%m-%dT%H:%M:%SZ')
                seq += 1
                obs = Observation(
                    build_id=build_id,
                    session_id='test-run',
                    seq=seq,
                    observed_at=(now + timedelta(seconds=idx)).isoformat(),
                    source='status',
                    kind='Status',
                    payload=payload,
                )
                engine.consume(obs)
                alt_entry = engine.read_state('position.altitude')
                alt_m = float(alt_entry.value) if isinstance(alt_entry.value, (int, float)) else None
                res = mon.update(
                    _orb(pitch=pitch),
                    body_name='Sharur A 2',
                    altitude_m=alt_m,
                    supercruise=supercruise,
                    glide_mode=glide_mode,
                    hud_snap=_hud(speed=speed),
                    now_mono=float(idx * 15),
                )
                all_alerts.extend(res.alerts)
        return all_alerts

    def test_4502_reads_f32_altitude_and_rounds_half_to_even_ignoring_poisoned_prev_heading(self) -> None:
        sess = _StatusMemorySession(BUILD_4502)
        bridge = NativeStatusBridge()
        flags = (1 << 21) | (1 << 24)
        for alt_raw, expected in ((85420.6, 85421), (100.5, 100), (101.5, 102), (0.0, 0)):
            with self.subTest(alt_raw=alt_raw):
                _populate_core(sess, flags=flags, alt_f32=alt_raw, prev_heading=306, heading=191)
                snap = bridge.read_snapshot(sess, sess.game)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertEqual(snap.altitude, expected)
                self.assertEqual(snap.heading, 191)
                st_dict = snap.to_status_dict()
                self.assertEqual(st_dict['Altitude'], expected)
                self.assertEqual(st_dict['Heading'], 191)

    def test_4502_heading_rotation_produces_no_false_cues_and_real_descent_warns_ko_en(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                sess = _StatusMemorySession(BUILD_4502)
                # Orbital cruise at constant 85km with heading cycling 232..359 in +0x134
                oc_alerts = self._run_stream_through_planetary(
                    BUILD_4502, sess, lang=lang, supercruise=True, pitch=0.0,
                    alt_sequence=[85000.0] * len(HEADING_SEQUENCE),
                )
                self.assertFalse(any(k == 'planet:climb_hold' for _, _, k in oc_alerts), oc_alerts)

                # Normal flight at constant 2.5km with nose down -20 deg and 120 m/s
                nf_alerts = self._run_stream_through_planetary(
                    BUILD_4502, sess, lang=lang, supercruise=False, pitch=-20.0,
                    alt_sequence=[2500.0] * len(HEADING_SEQUENCE), speed='120 m/s',
                )
                self.assertFalse(any(k in ('planet:pull_up', 'planet:gpws') for _, _, k in nf_alerts), nf_alerts)

                # Genuine descent to 220m fires real pull-up warning containing 220
                low_alerts = self._run_stream_through_planetary(
                    BUILD_4502, sess, lang=lang, supercruise=False, pitch=-20.0,
                    alt_sequence=[600.0, 220.0, 220.0, 220.0, 220.0, 220.0, 220.0, 220.0],
                    speed='120 m/s',
                )
                pull_ups = [txt for txt, _, k in low_alerts if k == 'planet:pull_up']
                self.assertTrue(pull_ups, low_alerts)
                self.assertIn('220', pull_ups[0])

    def test_4502_omits_altitude_on_foot_and_fails_closed_on_invalid_floats(self) -> None:
        sess = _StatusMemorySession(BUILD_4502)
        bridge = NativeStatusBridge()

        # On-foot (Flags2 bit 0 == 1) with HasLatLong set emits Lat/Lon/Heading/PlanetRadius, omits Altitude.
        _populate_core(sess, flags=(1 << 21), flags2=1, alt_f32=120.0, prev_heading=306, heading=191)
        snap_foot = bridge.read_snapshot(sess, sess.game)
        self.assertIsNotNone(snap_foot)
        assert snap_foot is not None
        foot_dict = snap_foot.to_status_dict()
        for key in ('Latitude', 'Longitude', 'Heading', 'PlanetRadius'):
            self.assertIn(key, foot_dict)
        self.assertNotIn('Altitude', foot_dict)

        # Invalid/out-of-range float32 altitudes fail closed (withheld as None and omitted from dict).
        for bad_alt in (float('nan'), float('inf'), float('-inf'), -1e9):
            with self.subTest(bad_alt=bad_alt):
                _populate_core(sess, flags=(1 << 21) | (1 << 24), alt_f32=bad_alt, prev_heading=306, heading=191)
                snap_bad = bridge.read_snapshot(sess, sess.game)
                self.assertIsNotNone(snap_bad)
                assert snap_bad is not None
                self.assertIsNone(snap_bad.altitude)
                self.assertNotIn('Altitude', snap_bad.to_status_dict())

    def test_unverified_historical_builds_withhold_altitude_log_once_and_silence_cues_ko_en(self) -> None:
        altitude_cue_keys = {
            'planet:climb_hold',
            'planet:pull_up',
            'planet:gpws',
            'planet:climb_alt',
            'planet:glide_alt',
        }
        for bid in (BUILD_ED5A, BUILD_ACF, BUILD_AB6):
            with self.subTest(build=bid[:8]):
                _WARNED_UNVERIFIED_ALTITUDE_BUILDS.clear()
                sess = _StatusMemorySession(bid)
                _populate_core(sess, flags=(1 << 21) | (1 << 24), alt_f32=85000.0, prev_heading=306, heading=191)
                bridge = NativeStatusBridge()
                with self.assertLogs('native.status_bridge', level='WARNING') as cm:
                    snap1 = bridge.read_snapshot(sess, sess.game)
                    bridge.invalidate()
                    snap2 = bridge.read_snapshot(sess, sess.game)
                self.assertEqual(len(cm.output), 1)
                for snap in (snap1, snap2):
                    self.assertIsNotNone(snap)
                    assert snap is not None
                    self.assertEqual(snap.heading, 191)
                    self.assertIsNone(snap.altitude)
                    self.assertNotIn('Altitude', snap.to_status_dict())

                for lang in ('ko', 'en'):
                    with self.subTest(build=bid[:8], lang=lang):
                        for sc, pitch, speed, glide in (
                            (True, 0.0, None, False),
                            (False, -20.0, '120 m/s', False),
                            (False, -20.0, '120 m/s', True),
                        ):
                            alerts = self._run_stream_through_planetary(
                                bid, sess, lang=lang, supercruise=sc, pitch=pitch,
                                alt_sequence=[85000.0] * len(HEADING_SEQUENCE),
                                speed=speed, glide_mode=glide,
                            )
                            self.assertFalse(
                                any(k in altitude_cue_keys for _, _, k in alerts),
                                (bid[:8], lang, sc, glide, alerts),
                            )

    def test_unknown_build_and_custom_or_malformed_profile_overrides(self) -> None:
        self.assertIsNone(resolve_status_manager_offsets(UNKNOWN_BUILD))
        sess_unk = _StatusMemorySession(BUILD_4502)
        sess_unk.build_id = UNKNOWN_BUILD
        sess_unk.game['build_id'] = UNKNOWN_BUILD
        self.assertIsNone(NativeStatusBridge().read_snapshot(sess_unk, sess_unk.game))

        base = load_build_profile(BUILD_4502)
        assert base is not None

        # Custom shifted offsets dynamically expand read_size and read correctly.
        shifted_raw = copy.deepcopy(base.to_dict())
        shifted_raw['struct_offsets']['status_manager']['altitude_f32'] = '0x150'
        shifted_raw['struct_offsets']['status_manager']['heading_i32'] = '0x158'
        shifted_raw['content_sha256'] = compute_content_sha256(shifted_raw)
        shifted_prof = validate_profile_dict(shifted_raw)
        shifted_offs = resolve_status_manager_offsets(BUILD_4502, profile=shifted_prof)
        assert shifted_offs is not None
        self.assertEqual(shifted_offs.altitude_f32, 0x150)
        self.assertEqual(shifted_offs.heading_i32, 0x158)
        self.assertGreaterEqual(shifted_offs.read_size, 0x160)

        sess_shifted = _StatusMemorySession(BUILD_4502)
        _populate_core(
            sess_shifted,
            flags=(1 << 21) | (1 << 24),
            alt_f32=4321.4,
            prev_heading=306,
            heading=277,
            alt_off=0x150,
            heading_off=0x158,
        )
        with patch('native.status_bridge.get_cached_build_profile', return_value=shifted_prof):
            snap_shifted = NativeStatusBridge().read_snapshot(sess_shifted, sess_shifted.game)
        self.assertIsNotNone(snap_shifted)
        assert snap_shifted is not None
        self.assertEqual(snap_shifted.altitude, 4321)
        self.assertEqual(snap_shifted.heading, 277)

        # Missing struct_offsets.status_manager fails closed.
        missing_sm = copy.deepcopy(base.to_dict())
        del missing_sm['struct_offsets']['status_manager']
        missing_sm['content_sha256'] = compute_content_sha256(missing_sm)
        self.assertIsNone(resolve_status_manager_offsets(BUILD_4502, profile=validate_profile_dict(missing_sm)))

        # Omitting only altitude_f32 keeps core fields and withholds Altitude.
        no_alt = copy.deepcopy(base.to_dict())
        del no_alt['struct_offsets']['status_manager']['altitude_f32']
        no_alt['content_sha256'] = compute_content_sha256(no_alt)
        no_alt_offs = resolve_status_manager_offsets(BUILD_4502, profile=validate_profile_dict(no_alt))
        assert no_alt_offs is not None
        self.assertIsNone(no_alt_offs.altitude_f32)

        # altitude_f32 colliding with heading_i32 fails closed.
        same_hdg = copy.deepcopy(base.to_dict())
        same_hdg['struct_offsets']['status_manager']['altitude_f32'] = (
            same_hdg['struct_offsets']['status_manager']['heading_i32']
        )
        same_hdg['content_sha256'] = compute_content_sha256(same_hdg)
        self.assertIsNone(resolve_status_manager_offsets(BUILD_4502, profile=validate_profile_dict(same_hdg)))

        # altitude_f32 overlapping vtable (+0x04) fails closed.
        vtable_overlap = copy.deepcopy(base.to_dict())
        vtable_overlap['struct_offsets']['status_manager']['altitude_f32'] = '0x4'
        vtable_overlap['content_sha256'] = compute_content_sha256(vtable_overlap)
        self.assertIsNone(resolve_status_manager_offsets(BUILD_4502, profile=validate_profile_dict(vtable_overlap)))


if __name__ == '__main__':
    unittest.main()
