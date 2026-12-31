"""The scanner reader against fake memory, the spoken lines and the on/off wiring."""
from __future__ import annotations

from dataclasses import replace
import math
import queue
import struct
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from elite_access.accessibility import FOCUS
from elite_access.exploration_speech import ExplorationSpeech
from elite_access.fss_guide import FssGuide, View, describe_direction, describe_found, sound_direction
from elite_access.fss_types import describe_left, describe_types, same_type
from elite_access.fss_tone import pitch_bend
from elite_access.i18n import use_language
from elite_access.protocol import Observation
from elite_access.runtime import fss_sync
from elite_access.spatial_beacon import ALIGN_ENTER_DEG
from elite_access.ui.fss_polling import FssPollingMixin
from native.hubs.universe import fss_reader as fss_bridge
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD

BUILD = next(iter(fss_bridge.KNOWN_FSS_RECIPES_BY_BUILD))
RECIPE = fss_bridge.KNOWN_FSS_RECIPES_BY_BUILD[BUILD]


def view(yaw=0.0, pitch=0.0):
    """Looking along +z with x right and y up, then turned right by yaw and up by pitch, in degrees."""
    a, b = math.radians(yaw), math.radians(pitch)
    forward = (math.sin(a) * math.cos(b), math.sin(b), math.cos(a) * math.cos(b))
    up = (-math.sin(a) * math.sin(b), math.cos(b), -math.cos(a) * math.sin(b))
    return View((math.cos(a), 0.0, -math.sin(a)), up, forward)


def journal_speech(**state):
    speech = ExplorationSpeech(None)
    vars(speech).update(state)
    return speech


def zoomed(where, zoom):
    return View(where.right, where.up, where.forward, zoom)


def snap(where, unfound=None, tuner=0.5, tunings=None):
    """``unfound`` maps an id to its true direction."""
    tunings = {i: (tunings or {}).get(i, 0.47) for i in unfound or ()}
    return fss_bridge.FssSnapshot(tuner, where.right, where.up, where.forward, where.zoom,
                                  unfound if unfound is None else tuple(unfound.items()), tunings)


class FakeSession:
    """One slab for the scanner and one for the camera."""

    build_id, module_base, connection_failed = BUILD, 0x140000000, False
    CTRL, CAMERA = 0x200000000, 0x200010000

    def __init__(self):
        self.packet_id = None
        self.memory = {}
        self.slabs = {RECIPE.ctrl_pool_rva + 0x30: self.CTRL, RECIPE.camera_pool_rva + 0x30: self.CAMERA}
        self.ctrl_vt = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD]['FSSCtrl']
        ctrl, camera = bytearray(0x300), bytearray(0x388)
        struct.pack_into('<Q', ctrl, 0, self.module_base + self.ctrl_vt)
        struct.pack_into('<f', ctrl, 0x17C, 0.85)
        struct.pack_into('<f', ctrl, 0x18C, 0.25)
        struct.pack_into('<Q', camera, 0, self.module_base + RECIPE.camera_vtable_rva)
        for i, row in enumerate(((1, 0, 0), (0, 1, 0), (0, 0, 1))):
            struct.pack_into('<3f', camera, 0x1A0 + 16 * i, *row)
        struct.pack_into('<d', camera, 0x380, 1.0 / 50)
        self.memory = {self.CTRL + 0x80: ctrl, self.CAMERA + 0x80: camera}

    def begin(self, *_args, **_kwargs):
        self.packet_id = 1

    def module_batch(self, requests):
        return [struct.pack('<Q', self.slabs[rva]) for rva, _size in requests]

    def read(self, address, size, *_owner):
        return bytes(self.memory[address][:size])

    def object_fields(self, address, vtable, fields):
        assert vtable == self.ctrl_vt
        return {(o, n): bytes(self.memory[address][o:o + n]) for o, n in fields}

    def discard(self):
        self.packet_id = None

    def end_retry(self):
        self.packet_id = None
        return {'validated': True}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        patcher = mock.patch.object(
            fss_bridge,
            '_finish_packet',
            lambda s, discard_only: s.discard() if discard_only else s.end_retry(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reads_tuner_view_and_zoom(self):
        got = fss_bridge.read_fss_state(self.session)
        self.assertAlmostEqual(got.tuner, 0.25)
        self.assertEqual(got.forward, (0.0, 0.0, 1.0))
        self.assertAlmostEqual(got.zoom, 50.0)
        self.assertIsNone(got.unfound)
        self.assertIsNone(self.session.packet_id)

    def test_before_the_discovery_scan_no_signal_is_read(self):
        struct.pack_into('<f', self.session.memory[self.session.CTRL + 0x80], 0x18C, -1.0)
        got = fss_bridge.read_fss_state(self.session, fss_bridge.FssSignals())
        self.assertEqual((got.calibrated, got.unfound), (False, None))
        self.assertIsNone(self.session.packet_id)

    def test_anything_unexpected_reads_as_nothing(self):
        def closed(s): s.slabs[RECIPE.ctrl_pool_rva + 0x30] = 0
        def other_object(s): struct.pack_into('<Q', s.memory[s.CTRL + 0x80], 0, 1)
        def other_camera(s): struct.pack_into('<Q', s.memory[s.CAMERA + 0x80], 0, 1)
        def bad_view(s): struct.pack_into('<f', s.memory[s.CAMERA + 0x80], 0x1A0, 0.5)
        def bad_tuner(s): struct.pack_into('<f', s.memory[s.CTRL + 0x80], 0x18C, 7.0)
        def no_zoom(s): struct.pack_into('<d', s.memory[s.CAMERA + 0x80], 0x380, 0.0)
        def mad_zoom(s): struct.pack_into('<d', s.memory[s.CAMERA + 0x80], 0x380, math.nan)
        def unknown_build(s): s.build_id = 'f' * 64
        for change in (closed, other_object, other_camera, bad_view, bad_tuner, no_zoom, mad_zoom, unknown_build):
            with self.subTest(change.__name__):
                session = FakeSession()
                change(session)
                self.assertIsNone(fss_bridge.read_fss_state(session))
                self.assertIsNone(session.packet_id)

    def test_unvalidated_packet_returns_none_without_mutating_signals(self):
        for failure in (
            lambda: {'validated': False},
            lambda: (_ for _ in ()).throw(fss_bridge.PacketAnchorChanged(1, 'packet_anchor_changed_at_end')),
        ):
            with self.subTest(failure=failure):
                session = FakeSession()
                signals = fss_bridge.FssSignals()
                session.end_retry = lambda f=failure: (setattr(session, 'packet_id', None), f())[1]
                with mock.patch.object(signals, 'update') as update_mock:
                    self.assertIsNone(fss_bridge.read_fss_state(session, signals))
                update_mock.assert_not_called()
                self.assertIsNone(session.packet_id)
                self.assertIsNone(signals.unfound)
                self.assertEqual(signals.tunings, {})
                self.assertEqual(signals.bodies, set())
                self.assertEqual(signals.unreadable, ())
                self.assertEqual((signals._last, signals._tried), (0.0, 0.0))


class SystemListTests(unittest.TestCase):
    SYSTEM, ARRAY, OBJECTS = 0x200040000, 0x200050000, 0x200060000

    def setUp(self):
        patcher = mock.patch.object(
            fss_bridge,
            '_finish_packet',
            lambda s, discard_only: s.discard() if discard_only else s.end_retry(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.session = session = FakeSession()
        head, self.batches, self.gone = bytearray(0x2A0), 0, set()
        struct.pack_into('<Q', head, 0, session.module_base + RECIPE.system_vtable_rva)
        pointers = [self.OBJECTS + i * 0x1000 for i in range(20)]
        struct.pack_into('<QQ', head, 0x290, len(pointers), self.ARRAY)
        session.memory[self.SYSTEM] = head
        session.memory[self.ARRAY] = bytearray(struct.pack('<21Q', *pointers, pointers[0]))
        for i, pointer in enumerate(pointers):
            raw = bytearray(0xB8)
            struct.pack_into('<I', raw, 0x10, {3: 74, 18: 95}.get(i, 1000 + i))
            struct.pack_into('<4f', raw, 0xA8, 0.47, 0.1, 0.456, 0.488)
            struct.pack_into('<Q', raw, 0, session.module_base + RECIPE.body_vtable_rva)
            session.memory[pointer] = raw
        struct.pack_into('<Q', session.memory[session.CTRL + 0x80], 0x138, self.SYSTEM)

        def read_batch(requests):
            self.batches += 1
            if self.gone & {request[0] for request in requests}:
                raise fss_bridge.PacketAnchorChanged('gone')
            return tuple(session.read(*request) for request in requests)

        session.read_batch = read_batch

    def test_directions_of_what_is_still_to_be_found(self):
        for i, (state, position) in enumerate((((1, 0, 1), (0.0, 0.0, 5e11)), ((1, 0, 0), (3e10, 0.0, -4e10)),
                                               ((1, 1, 1), (5e9, 0.0, 0.0)), ((0, 0, 0), (5e9, 0.0, 0.0)),
                                               ((1, 0, 0), (math.nan, 0.0, 0.0)), ((1, 0, 0), (0.0, 0.0, 0.0)))):
            struct.pack_into('<3B', self.session.memory[self.OBJECTS + i * 0x1000], 0x1C, *state)
            struct.pack_into('<3d', self.session.memory[self.OBJECTS + i * 0x1000], 0x20, *position)
        known = fss_bridge.FssSignals()
        got = fss_bridge.read_fss_state(self.session, known)
        self.assertEqual(dict(got.unfound), {1000: (0.0, 0.0, 1.0), 1001: (0.6, 0.0, -0.8)})
        self.assertEqual({i: round(place, 2) for i, place in got.tunings.items()}, {1000: 0.47, 1001: 0.47})
        batches = self.batches
        fss_bridge.read_fss_state(self.session, known)
        self.assertEqual(self.batches, batches)  # not again right away
        self.gone = {self.OBJECTS + 5 * 0x1000}  # an incomplete reading must not look like a find
        known._tried = 0.0
        self.assertEqual(fss_bridge.read_fss_state(self.session, known).unfound, got.unfound)
        self.assertGreater(self.batches, batches)
        self.assertIsNone(self.session.packet_id)

    def test_nothing_is_kept_from_the_last_opening(self):
        clock = [100.0]
        with mock.patch.object(fss_bridge.time, 'monotonic', lambda: clock[0]):
            known = fss_bridge.FssSignals()
            fss_bridge.read_fss_state(self.session, known)
            self.assertIsNotNone(known.unfound)
            struct.pack_into('<Q', self.session.memory[self.SYSTEM], 0, 1)
            clock[0] += 1.0
            self.assertIsNotNone(fss_bridge.read_fss_state(self.session, known).unfound)
            clock[0] += 30.0
            self.assertIsNone(fss_bridge.read_fss_state(self.session, known).unfound)

    def test_another_object_or_a_mad_count_is_not_used(self):
        for offset, value in ((0, 1), (0x290, 1 << 40), (0x290, 0), (0x298, 3)):
            with self.subTest(offset=offset, value=value):
                self.setUp()
                struct.pack_into('<Q', self.session.memory[self.SYSTEM], offset, value)
                got = fss_bridge.read_fss_state(self.session, fss_bridge.FssSignals())
                self.assertEqual((got.unfound, got.tunings, self.batches), (None, {}, 0))
                self.assertIsNone(self.session.packet_id)

    def test_a_signal_that_cannot_be_used_is_reported(self):
        for i, change in enumerate((lambda raw: struct.pack_into('<Q', raw, 0, 1),
                                    lambda raw: struct.pack_into('<f', raw, 0xA8, math.nan))):
            raw = self.session.memory[self.OBJECTS + i * 0x1000]
            raw[0x1C] = 1
            struct.pack_into('<3d', raw, 0x20, 0.0, 0.0, 5e11)
            change(raw)
        got = fss_bridge.read_fss_state(self.session, fss_bridge.FssSignals())
        self.assertEqual((got.unfound, len(got.unreadable)), ((), 2))
        self.assertIn('1000: unknown type', got.unreadable)

    def test_unvalidated_signal_packets_return_empty_and_preserve_prior_signals(self):
        raw = self.session.memory[self.OBJECTS]
        struct.pack_into('<3B', raw, 0x1C, 1, 0, 1)
        struct.pack_into('<3d', raw, 0x20, 0.0, 0.0, 5e11)
        signals = fss_bridge.FssSignals()
        warm = fss_bridge.read_fss_state(self.session, signals)
        self.assertEqual(dict(warm.unfound), {1000: (0.0, 0.0, 1.0)})

        # _system_slots returns {} when commit validation fails
        orig_end_retry = self.session.end_retry
        try:
            self.session.end_retry = lambda: (setattr(self.session, 'packet_id', None), {'validated': False})[1]
            self.assertEqual(
                fss_bridge.FssSignals._system_slots(
                    self.session, self.SYSTEM, self.session.CTRL + 0x80 + 0x138,
                    self.session.module_base + RECIPE.system_vtable_rva,
                ),
                {},
            )
            self.session.end_retry = lambda: (
                setattr(self.session, 'packet_id', None),
                (_ for _ in ()).throw(fss_bridge.PacketAnchorChanged(1, 'packet_anchor_changed_at_end')),
            )[1]
            self.assertEqual(
                fss_bridge.FssSignals._system_slots(
                    self.session, self.SYSTEM, self.session.CTRL + 0x80 + 0x138,
                    self.session.module_base + RECIPE.system_vtable_rva,
                ),
                {},
            )

            # _read returns None and FssSignals preserves warm state when batch packet fails validation
            calls = [0]

            def fail_second_packet():
                calls[0] += 1
                self.session.packet_id = None
                if calls[0] >= 3:
                    return {'validated': False}
                return {'validated': True}

            self.session.end_retry = fail_second_packet
            signals._tried = 0.0
            got = fss_bridge.read_fss_state(self.session, signals)
            self.assertIsNotNone(got)
            self.assertEqual(dict(got.unfound), {1000: (0.0, 0.0, 1.0)})
            self.assertIsNone(self.session.packet_id)
        finally:
            self.session.end_retry = orig_end_retry


class DirectionTests(unittest.TestCase):
    def test_sound_side_and_height(self):
        right_and_up = sound_direction(view(), view(10, 6).forward)
        self.assertGreater(right_and_up.vector[0], 0)
        self.assertGreater(right_and_up.elevation_deg, 0)
        left_and_down = sound_direction(view(), view(-10, -6).forward)
        self.assertLess(left_and_down.vector[0], 0)
        self.assertLess(left_and_down.elevation_deg, 0)

    def test_a_real_view_is_not_upside_down(self):
        # Two camera readings from the game. The screen of the first showed what the second centres at the lower right.
        first = View(*(
            (0.27397, -0.96075, -0.04364),
            (-0.79078, -0.19921, -0.57878),
            (0.54737, 0.19308, -0.81432)))
        centre_of_second = (0.76716, -0.34793, -0.5389)
        sound = sound_direction(first, centre_of_second)
        self.assertGreater(sound.vector[0], 0)
        self.assertLess(sound.vector[2], 0)
        self.assertLess(sound.elevation_deg, 0)

    def test_the_beacon_chimes_only_where_a_zoom_works(self):
        for off, chimes in ((0.3, True), (0.4, True), (0.9, False), (1.2, False)):  # as measured in the game
            for at in (view(off, 0), view(0, -off)):
                with self.subTest(off=off):
                    self.assertEqual(sound_direction(view(), at.forward).off_axis_deg <= ALIGN_ENTER_DEG, chimes)
        heard = [sound_direction(view(), view(yaw / 10, 0).forward).off_axis_deg for yaw in range(400)]
        self.assertEqual(heard, sorted(heard))

    def test_describes_a_direction_in_degrees(self):
        for lang, away, near in (('ko', '왼쪽 10도, 위 6도', '거의 중앙'), ('en', '10 left, 6 up', 'almost centred')):
            with self.subTest(lang), use_language(lang):
                self.assertEqual(describe_direction(view(), view(-10, 6).forward), away)
                self.assertEqual(describe_direction(view(), view().forward), near)
                self.assertEqual(describe_direction(view(), view(0.94, -0.5).forward),
                                 '0.9 right, 0.5 down' if lang == 'en' else '오른쪽 0.9도, 아래 0.5도')


class ReopenedScreenTests(unittest.TestCase):
    def test_nothing_remembered_from_the_last_opening_is_used(self):
        screen = fss_bridge.FssScreen()
        session = mock.Mock(build_id=BUILD, packet_id=None, module_base=0)
        used, clock = [], [100.0]

        def read(_io, _session, cache, resource, _slot, _manager):
            used.append((resource, cache))
            return fss_bridge.FssText('Icy bodies')

        with mock.patch.object(fss_bridge.time, 'monotonic', lambda: clock[0]), \
                mock.patch.object(fss_bridge, 'ModuleWatchReads'), \
                mock.patch.object(fss_bridge, '_finish_packet', return_value={'validated': True}), \
                mock.patch.object(fss_bridge, '_discard'), \
                mock.patch.object(screen, '_resources', side_effect=[[(1, 0, 0)], [(2, 0, 0)]]), \
                mock.patch.object(screen, '_read', side_effect=read):
            for wait in (0.0, 0.2, 60.0):  # a minute away from the scanner, then opened again
                clock[0] += wait
                self.assertEqual(screen.read_text(session).tuned_type, 'Icy bodies')
        self.assertEqual([resource for resource, _cache in used], [1, 1, 2])
        self.assertIs(used[0][1], used[1][1])
        self.assertIsNot(used[1][1], used[2][1])


class GuideTests(unittest.TestCase):
    ICY = view(20, -10).forward

    def setUp(self):
        self.now = 100.0
        self.beacon, self.tone = mock.Mock(), mock.Mock()
        self.guide = FssGuide(beacon=self.beacon, tone=self.tone, clock=lambda: self.now)

    def _look(self, where, signals, seconds=1.0, tuner=0.475, tunings=None, tuned=None):
        """Hold the view for a while. Returns what was said, without the summary of the first reading."""
        said = []
        for _ in range(round(seconds * 10)):
            self.now += 0.1
            said += self.guide.update(snap(where, signals, tuner, tunings), tuned)
        return [text for key, text in said if key != 'fss:list']

    def test_leads_to_what_the_tuner_is_on_and_says_when_it_is_centred(self):
        for lang, ahead, nearer, centred, again in (
                ('en', 'Signal 1, icy body, 20 right, 10 down', '5 right, 2 down', 'Centred, matches', '8 left'),
                ('ko', '신호 1, 얼음 천체, 오른쪽 20도, 아래 10도', '오른쪽 5도, 아래 2도', '중앙, 주파수 일치', '왼쪽 8도')):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                both = {60: self.ICY, 1: view(2, 0).forward}  # another type is much closer
                places = {60: 0.47, 1: 0.01}
                self.assertEqual(self._look(view(), both, 2.0, tunings=places), [ahead])
                self.assertEqual(self._look(view(15, -8), both, 2.0, tunings=places), [nearer])
                self.assertGreater(self.beacon.update_compass.call_args.args[0].vector[0], 0)
                self.assertEqual(self._look(view(20, -10), both, 2.0, tunings=places), [centred])
                self.assertLess(self.beacon.update_compass.call_args.args[0].off_axis_deg, 6.5)
                self.assertEqual(self._look(view(28, -10), both, 2.0, tunings=places), [again])  # turned past it
                self.assertEqual(self._look(view(20, -10), {1: both[1]}, 0.2, tunings=places), [])  # found
                self.assertIsNone(self.guide.target)

    def test_passing_over_a_signal_is_not_centred(self):
        said = [text for yaw in range(10, 30) for text in self._look(view(yaw, -10), {60: self.ICY}, 0.1)]
        self.assertFalse([text for text in said if 'entred' in text or '중앙' in text], said)

    def test_centred_means_close_enough_for_the_zoom(self):
        """2026-12-25: said at 1.1 and 0.9 degrees, where the zoom failed. It worked at 0.3."""
        for lang, near, centred in (('en', '1.1 down', 'Centred, matches'), ('ko', '아래 1.1도', '중앙, 주파수 일치')):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                self._look(view(5, 0), {56: view().forward})
                self.assertEqual(self._look(view(0, 1.1), {56: view().forward}, 2.0), [near])
                self.assertFalse(self.guide.state()['centred'])
                self.assertEqual(self._look(view(0, 0.3), {56: view().forward}, 2.0), [centred])

    def test_stays_on_the_signal_while_zoomed_in(self):
        """2026-12-25: zoomed in 9440 times with the icy body just outside the view, the mod said nothing."""
        crowd = {60: view().forward, 1: view(0.001, 0).forward, 2: view(0, 0.002).forward}
        places = {60: 0.47, 1: 0.48, 2: 0.01}
        aside = view(-0.0068, 0.0011)
        for lang, came_in, where, centred, wide in (
                ('en', 'Zoomed in', '48 right, 7 down', 'Centred, matches', 'Wide view'),
                ('ko', '확대됨', '오른쪽 48도, 아래 7도', '중앙, 주파수 일치', '전체 시야')):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                self._look(aside, crowd, tunings=places)
                self.assertEqual(self.guide.target, 60)
                for zoom in (10, 500):
                    self.assertEqual(self._look(zoomed(aside, zoom), crowd, 0.1, tunings=places), [])
                self.assertEqual(self._look(zoomed(aside, 9440), crowd, 2.0, tunings=places), [came_in, where])
                self.assertEqual(self.guide.target, 60)
                self.assertGreater(self.beacon.update_compass.call_args.args[0].vector[0], 0.5)
                self.assertEqual(self._look(zoomed(view(), 9440), crowd, 2.0, tunings=places), [centred])
                self.assertEqual(self._look(zoomed(view(0.002, 0), 9440), crowd, 2.0, tunings=places)[-1][:2],
                                 '18' if lang == 'en' else '왼쪽')
                self.assertEqual(self.guide.target, 60)  # still, although the other one is nearer now
                self.assertEqual(self._look(view(), crowd, 2.0, tunings=places)[0], wide)

    def test_a_drifting_signal_is_not_said_over_and_over(self):
        """At a zoom of 41506 the direction went from 1 to 2 degrees and back 20 times in 5 seconds."""
        for lang in ('en', 'ko'):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                self._look(zoomed(view(), 41506), {60: view(4 / 41506).forward}, 2.0)
                said = []
                for step in range(50):
                    side = 1.45 if step % 2 else 1.75
                    said += self._look(zoomed(view(), 41506), {60: view(side / 41506, 1 / 41506).forward}, 0.1)
                self.assertLessEqual(len(said), 1, said)

    def test_can_be_turned_on_while_zoomed_in(self):
        said = self._look(zoomed(view(-0.0068, 0.0011), 9440), {60: view().forward}, 2.0)
        self.assertEqual((self.guide.target, len(said)), (60, 1))

    def test_says_which_way_to_tune_for_the_centred_signal(self):
        for lang, spoken in (('en', ['Signal 1, asteroid cluster, centred, matches', 'Tune lower', 'Tune much lower',
                                     'Matches', 'Tune higher']),
                             ('ko', ['신호 1, 소행성 군집, 중앙, 주파수 일치', '주파수를 낮추세요', '주파수를 많이 낮추세요',
                                     '주파수 일치', '주파수를 높이세요'])):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                said = []
                for tuner in (0.33, 0.35, 0.5, 0.33, 0.30):  # nothing else is there, so the target stays
                    said += self._look(view(), {4: view().forward}, 1.0, tuner, {4: 0.323})
                self.assertEqual(said, spoken)

    def test_tuning_to_another_type_leads_to_that_type(self):
        both, places = {1: view().forward, 60: view(90, 0).forward}, {1: 0.01, 60: 0.47}
        for lang, line in (('en', 'Signal 2, icy body, 90 right'), ('ko', '신호 2, 얼음 천체, 오른쪽 90도')):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                self._look(view(), both, 1.0, 0.01, places)
                self.assertEqual(self.guide.target, 1)
                self.assertEqual(self._look(view(), both, 0.2, 0.47, places), [])  # only once the tuner rests
                self.assertEqual(self._look(view(), both, 2.0, 0.47, places), [line])

    def test_no_target_while_the_tuner_is_on_nothing(self):
        self.assertEqual(self._look(view(), {1: view(5, 0).forward}, 2.0, 0.7, {1: 0.01}), [])
        self.assertIsNone(self.guide.target)

    def test_overlapping_signals_count_as_one_in_the_wide_view(self):
        crowd = {i: view(i / 4, 0).forward for i in range(4)}
        crowd[9] = view(-40, 0).forward
        for lang, line in (('en', 'Signal 1, icy body, centred, matches, 3 more here'),
                           ('ko', '신호 1, 얼음 천체, 중앙, 주파수 일치, 겹친 신호 3개 더')):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                self.assertEqual(self._look(view(), crowd, 2.0), [line])
                self._look(view(-15, 0), crowd)
                self.assertEqual(self.guide.target, 9)  # turned away: the next one that had no turn yet
                self._look(view(-40, 0), crowd)
                self._look(view(-20, 0), crowd)
                self.assertIn(self.guide.target, range(4))  # all had their turn, so it starts over

    def test_the_target_stays_while_nearing_it(self):
        two = {1: view(12, 0).forward, 2: view(4, 14).forward}
        self._look(view(), two)
        self.assertEqual(self.guide.target, 1)
        self._look(view(5, 7), two)  # the other one is nearer now
        self.assertEqual(self.guide.target, 1)
        self._look(view(4, 12), two)  # turned away for good
        self.assertEqual(self.guide.target, 2)

    def test_says_once_what_is_left_to_find(self):
        places = {1: 0.01, 2: 0.02, 3: 0.47, 4: 0.33, 5: 0.99}
        crowd = {i: view(i * 9, 0).forward for i in places}
        for lang, line, none in (
                ('en', 'Left to find: 1 icy body, 1 asteroid cluster, 2 transient signal sources, 1 unknown', 'Nothing left to find'),
                ('ko', '남은 신호: 얼음 천체 1개, 소행성 군집 1개, 일시적 신호원 2개, 알 수 없는 신호 1개', '남은 신호 없음')):
            with self.subTest(lang), use_language(lang):
                for signals, text in ((crowd, line), ({}, none)):
                    self.guide.reset()
                    said = [row for _ in range(5) for row in self.guide.update(snap(view(), signals, 0.7, places))]
                    self.assertEqual(said, [('fss:list', text)])

    def test_says_so_once_when_the_list_cannot_be_read(self):
        for lang in ('en', 'ko'):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                said = []
                for _ in range(100):
                    self.now += 0.1
                    said += self.guide.update(snap(view()))
                self.assertEqual([key for key, _text in said], ['fss:list'])

    def test_tuned_type_with_how_many_are_left(self):
        crowd, places = {1: view(5, 0).forward, 2: view(9, 0).forward}, {1: 0.47, 2: 0.48}
        for lang, line, none in (
                ('en', 'Icy bodies, 2 left', 'none left'), ('ko', 'Icy bodies, 2개 남음', '남은 신호 없음')):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                self.assertEqual(self._look(view(), crowd, 0.2, 0.46, places, 'Icy bodies'), [line])
                self.assertEqual(self._look(view(), crowd, 0.1, 0.44, places, 'Rocky bodies'), [f'Rocky bodies, {none}'])

    def test_the_number_comes_at_the_place_where_the_game_starts_to_name_the_type(self):
        # Heard on 25 December 2026: tuning down slowly, the name came at 0.0946 and without the number.
        signals = {1: view(5, 0).forward, 2: view(9, 0).forward}
        with use_language('en'):
            said = self._look(view(), signals, 0.2, 0.0946, {1: 0.0082, 2: 0.0115}, 'Transient signal sources')
            self.assertEqual(said, ['Transient signal sources, 2 left'])

    def test_none_left_is_said_only_when_it_is_certain(self):
        signals, places = {1: view(5, 0).forward}, {1: 0.9}
        def tuned(tuner, body_count=None, **changes):
            guide = FssGuide(clock=lambda: 100.0)
            guide.body_count = body_count
            shot = replace(snap(view(), signals, tuner, places), **changes)
            return [text for key, text in guide.update(shot, 'Type') if key == 'fss:tuned']
        with use_language('en'):
            self.assertEqual(tuned(0.47), ['Type, none left'])
            self.assertEqual(tuned(0.9), ['Type, 1 left'])
            self.assertEqual(tuned(0.65), ['Type'])  # another kind of gas giant is left
            self.assertEqual(tuned(0.355), ['Type'])  # between two types
            self.assertEqual(tuned(0.47, unfound=None), ['Type'])
            self.assertEqual(tuned(0.47, unreadable=('5: x',)), ['Type'])
            self.assertEqual(tuned(0.47, body_count=3, bodies=2), ['Type'])
            self.assertEqual(tuned(0.33, body_count=3, bodies=2), ['Type, none left'])  # a cluster is no body
            self.assertEqual(tuned(0.9, zoom=50.0), ['Type'])

    def test_types_follow_the_table_of_the_game(self):
        with use_language('en'):
            for tuning, name in ((0.0199, 'transient signal source'), (0.2114, 'concentrated signal source'),
                                 (0.3231, 'asteroid cluster'), (0.392, 'high metal content world'),
                                 (0.475, 'icy body'), (0.355, ''), (0.99, '')):
                self.assertEqual(describe_types([tuning]), name)
            self.assertEqual(describe_types([0.47, 0.48]), 'icy bodies')
            self.assertEqual(describe_left([0.01, 0.47, 0.01]), '1 icy body, 2 transient signal sources')
            self.assertTrue(same_type(0.46, 0.48))
            self.assertFalse(same_type(0.45, 0.46))
            self.assertFalse(same_type(0.355, 0.355))
            self.assertFalse(same_type(0.65, 0.9))  # two of the kinds of gas giant
            self.assertEqual(describe_types([0.47, 0.355]), '')

    def test_says_what_to_press_before_the_discovery_scan(self):
        """The words of the game, in its own language. The tuner has no place on the bar yet."""
        before = replace(snap(view(), tuner=-1.0), calibrated=False)
        for lang, prompt in (('en', 'Energy pulse required to calibrate fss sensors. Press and hold [SPACE]'),
                             ('ko', '게임이 쓰는 문장 [SPACE]')):
            with self.subTest(lang), use_language(lang):
                self.setUp()
                said = []
                for text in ('', None, prompt, None, '', prompt):
                    said += self.guide.update(before, '', (), text)
                self.assertEqual(said, [('fss:calibrate', prompt)])
                self.assertEqual(self.guide.update(snap(view(), {}), '', (), '')[1:], [])
                self.tone.play.assert_not_called()
                self.guide.reset()
                self.assertEqual(self.guide.update(before, '', (), prompt), [('fss:calibrate', prompt)])

    def test_the_session_log_takes_the_state(self):
        """The log refuses tuples, and that stopped the whole mod as soon as there were signals."""
        for signals in ({}, {1: view(5, 0).forward, 60: view(-100, 0).forward}):
            self._look(view(), signals)
            state = self.guide.state()
            self.assertEqual(state['left'], len(signals))
            Observation(BUILD, 'test', 1, '2026-12-25T18:42:06Z', 'system', 'fss_state', state)

    def test_says_what_a_zoom_found_every_time_it_is_shown(self):
        found = ('Power Convoy Distress Signal', 'Threat level', '5 (Medium)', '1236')
        for lang, unit in (('en', '1236 light seconds'), ('ko', '1236광초')):
            with self.subTest(lang), use_language(lang):
                guide, said = FssGuide(clock=lambda: 0.0), []
                half = ('Power Convoy', '', '', '0')
                for shown in ((), half, found, None, found, found, (), (), found, found):
                    said += guide.update(snap(view(), {}), None, shown)[-1:]
                line = f'Power Convoy Distress Signal, Threat level 5 (Medium), {unit}'
                self.assertEqual([row for row in said if row[0] == 'fss:found'], [('fss:found', line)] * 2)
        self.assertEqual(describe_found(('A 2', 'Class', '', '0')), 'A 2')

    def test_pips_only_while_the_tuner_moves(self):
        for tuner in (0.5, 0.5, 0.52, 0.52, 0.55):
            self._look(view(), {}, 0.1, tuner)
        self.assertEqual([c.args[0] for c in self.tone.play.call_args_list], [0.52, 0.55])
        self.assertEqual([pitch_bend(t) for t in (0.0, 0.5, 1.0, 3.0)], [0.5, 1.0, 2.0, 2.0])


class WiringTests(unittest.TestCase):
    def test_reader_runs_only_on_the_scanner_screen(self):
        got = []
        provider = FssPollingMixin()
        provider._lock, provider._wake, provider._input_gate = threading.RLock(), threading.Event(), None
        provider._context = None
        state = SimpleNamespace(last_fss_poll=0.0, last_fss_text_poll=0.0, last_fss_menu_poll=0.0)
        reader = SimpleNamespace(read_fss=mock.Mock(return_value=('state', 'Gas giants')))
        provider.set_fss_monitoring(True, callback=lambda *args: got.append(args))
        self.assertFalse(provider._poll_fss(reader, state, 0, True))
        self.assertFalse(provider._poll_fss(reader, state, 9, False))
        reader.read_fss.assert_not_called()
        self.assertFalse(provider._poll_fss(reader, state, 9, True))  # the menu reader still gets its turn
        self.assertTrue(provider._poll_fss(reader, state, 9, True))
        self.assertEqual(got, [('state', 'Gas giants')] * 2)
        reader.read_fss.return_value = (None, None)
        self.assertFalse(provider._poll_fss(reader, state, 9, True))
        provider.set_fss_monitoring(False)
        self.assertFalse(provider._poll_fss(reader, state, 9, True))

    def test_guidance_follows_the_screen_and_speaks_the_newest_type(self):
        class Provider:
            set_fss_monitoring = mock.Mock()

        class Worker(fss_sync.FssSyncMixin):
            def __init__(self):
                self.provider, self._fss_guide, self._fss_active = Provider(), None, False
                self._fss_speech, self.record = queue.SimpleQueue(), mock.Mock()
                self.engine = SimpleNamespace(make_message=lambda *a, **k: a)
                self.said = []
                self.deliver = self.said.extend

            def _drain_queue(self, q):
                while not q.empty():
                    q.get_nowait()

        with mock.patch.object(fss_sync, 'UIProvider', Provider), \
                mock.patch.object(fss_sync, 'SpatialCompassBeacon'), mock.patch.object(fss_sync, 'TunerTone'):
            worker = Worker()
            worker._sync_fss(gui_focus=0, in_game=True, dash_open=False, foreground=True)
            self.assertIsNone(worker._fss_guide)
            worker._sync_fss(gui_focus=9, in_game=True, dash_open=False, foreground=True)
            worker._fss_guide.beacon.set_enabled.assert_called_with(True)
            for tuned in ('Gas giants', 'Rocky ice worlds'):
                worker._on_fss_sample(snap(view(), {}), fss_bridge.FssText(tuned))
            worker._poll_fss_speech()
            from elite_access.i18n import pick
            self.assertIn((pick('Rocky ice worlds, 남은 신호 없음', 'Rocky ice worlds, none left'), FOCUS, 'fss:tuned'), worker.said)
            self.assertNotIn('Gas giants', [row[0] for row in worker.said])
            beacon = worker._fss_guide.beacon
            worker._sync_fss(gui_focus=0, in_game=True, dash_open=False, foreground=True)
            beacon.set_enabled.assert_called_with(False)
            Provider.set_fss_monitoring.assert_called_with(False, callback=None)
            worker._close_fss()
            beacon.close.assert_called_once()

    def test_a_found_body_is_said_once(self):
        """The screen, the journal and the ship computer all named it."""
        class Worker(fss_sync.FssSyncMixin):
            def __init__(self):
                self.exploration = journal_speech()
                self.controller = SimpleNamespace(_ship_feedback=SimpleNamespace(exploration=self.exploration))
                self._fss_guide = SimpleNamespace(state=dict)
                self._fss_active, self._fss_speech, self.record = True, queue.SimpleQueue(), mock.Mock()
                self.engine = SimpleNamespace(make_message=lambda text, *a, **k: text)
                self.said = []
                self.deliver = self.said.extend

        for journal_at, expected in ((None, ['shown']), (100.2, []), (99.8, []), (60.0, ['shown'])):
            with self.subTest(journal_at=journal_at), mock.patch.object(fss_sync.time, 'monotonic') as clock:
                worker = Worker()
                clock.return_value = 100.0
                worker._fss_speech.put(('fss:found', 'shown', 'AY Indi A 2'))
                worker._poll_fss_speech()
                self.assertEqual(worker.said, [])
                worker.exploration.last_body = journal_at and ('AY Indi A 2', journal_at)
                for later in (100.5, 101.0, 102.0):
                    clock.return_value = later
                    worker._poll_fss_speech()
                self.assertEqual(worker.said, expected)
                self.assertTrue(worker._only_names_found_signal('Discovered AY Indi A 2'))
                self.assertFalse(worker._only_names_found_signal('System Fully Scanned. Bodies: 5 Discovered AY Indi A 2'))
                self.assertFalse(worker._only_names_found_signal('Discovered AY Indi A 21'))
                clock.return_value = 130.0
                self.assertFalse(worker._only_names_found_signal('Discovered AY Indi A 2'))

    def test_all_bodies_found_is_said_unless_the_screen_says_it(self):
        class Worker(fss_sync.FssSyncMixin):
            def __init__(self):
                self.exploration = journal_speech(held_all_found=('all', 5, 100.0), body_count=5)
                self.controller = SimpleNamespace(_ship_feedback=SimpleNamespace(exploration=self.exploration))
                self.engine = SimpleNamespace(make_message=lambda text, *_a, **_k: text)
                self.said = []
                self.deliver = self.said.extend

        full = 'System Fully Scanned. Astronomical Bodies Discovered: 5 Discovered AY Indi AB 1'
        for screen, at, expected in ((full, 101.2, []), ('', 0.0, ['all']), (full, 60.0, ['all']),
                                     ('Discovered AY Indi AB 5', 101.2, ['all']), (full.replace('5', '15'), 101.2, ['all'])):
            with self.subTest(screen=screen, at=at), mock.patch.object(fss_sync.time, 'monotonic') as clock:
                worker = Worker()
                clock.return_value = 100.5
                worker._poll_fss_speech()
                self.assertEqual(worker.said, [])
                worker._fss_screen_said = screen, at
                worker._fss_found_last = ('AY Indi AB 5' if 'AB 5' in screen else 'AY Indi AB 1', 100.0)
                for later in (101.5, 103.5, 110.0):
                    clock.return_value = later
                    worker._poll_fss_speech()
                self.assertEqual(worker.said, expected)

    def test_the_number_of_bodies_is_not_repeated_after_the_discovery_scan(self):
        class Worker(fss_sync.FssSyncMixin):
            pass

        worker, exploration = Worker(), journal_speech(last_count=(14, 100.0))
        worker.controller = SimpleNamespace(_ship_feedback=SimpleNamespace(exploration=exploration))
        with mock.patch.object(fss_sync.time, 'monotonic', return_value=100.8) as clock:
            self.assertTrue(worker._only_repeats_count('Orbital Plane Established. Bodies: 14'))
            self.assertFalse(worker._only_repeats_count('Orbital Plane Established. Bodies: 15'))
            self.assertFalse(worker._only_repeats_count('Adaptive zoom failed'))
            clock.return_value = 120.0
            self.assertFalse(worker._only_repeats_count('Orbital Plane Established. Bodies: 14'))
            exploration.last_count = None
            self.assertFalse(worker._only_repeats_count('Orbital Plane Established. Bodies: 14'))

    def test_says_so_when_the_scanner_cannot_be_read(self):
        class Worker(fss_sync.FssSyncMixin):
            def __init__(self):
                self._fss_guide, self.record = mock.Mock(update=lambda *_a: [], state=dict), mock.Mock()
                self._fss_active = self._fss_watched = True
                self._fss_read_at, self._fss_speech = 100.0, queue.SimpleQueue()
                self.engine = SimpleNamespace(make_message=lambda text, *_a, **_k: text)
                self.said = []
                self.deliver = self.said.extend

        for lang, text in (('en', 'The scanner cannot be read, so there is no guidance.'),
                           ('ko', '스캐너를 읽을 수 없어 안내가 없습니다.')):
            with self.subTest(lang), use_language(lang), mock.patch.object(fss_sync.time, 'monotonic') as clock:
                worker = Worker()

                def until(second):
                    while clock.return_value < second:
                        clock.return_value += 0.5
                        worker._poll_fss_speech()

                clock.return_value = 100.0
                until(104.0)
                worker._on_fss_sample(None, None)
                until(108.0)
                self.assertEqual(worker.said, [])
                until(120.0)
                self.assertEqual(worker.said, [text])
                worker._on_fss_sample(None, None)  # it came back, and is lost once more
                worker._fss_watched = False        # the game is not in front, so nothing is read
                until(140.0)
                self.assertEqual(worker.said, [text])
                worker._fss_watched = True
                until(150.0)
                self.assertEqual(worker.said, [text, text])


def signal(body=True, state=(1, 0, 1), tuning=(0.47, 0.2, 0.456, 0.488), position=(0.0, 0.0, 2.3e12), ident=47):
    raw = bytearray(0xB8)
    struct.pack_into('<Q', raw, 0, 0xB0D1 if body else 0x07E2)
    struct.pack_into('<I', raw, 0x10, ident)
    struct.pack_into('<3B', raw, 0x1C, *state)
    struct.pack_into('<3d', raw, 0x20, *position)
    struct.pack_into('<4f', raw, 0xA8, *tuning)
    return fss_bridge.parse_signal(bytes(raw), 0xB0D1, 0x07E2)


class SignalTests(unittest.TestCase):
    def test_no_signal_is_refused_for_an_unusual_size(self):
        """As recorded in Arima, where a limit for the width hid every body with 0.5 and more."""
        for tuning in ((0.4792, 0.5, 0.478, 0.48), (0.7361, 0.7, 0.735, 0.75), (0.4726, 0.2, 0.472, 0.474),
                       (0.9, 3.0, 0.85, 0.89)):
            with self.subTest(tuning):
                got = signal(tuning=tuning)
                self.assertEqual((got.ident, got.is_body, got.found, round(got.tuning, 4), got.direction),
                                 (47, True, False, tuning[0], (0.0, 0.0, 1.0)))
        self.assertEqual(signal(position=(0.0, 0.0, 40.0)).direction, (0.0, 0.0, 1.0))
        self.assertFalse(signal(body=False).is_body)
        self.assertFalse(signal(tuning=(0.344, 0.15, 0.32, 0.35)).is_body)  # a cluster, which the game does not count

    def test_unused_and_unusable_ones(self):
        self.assertIsNone(signal(ident=0xFFFFFFFF))
        self.assertIsNone(signal(state=(0, 0, 0)))
        star = signal(state=(1, 1, 1), tuning=(0.0,) * 4)  # has no place on the bar, and arriving finds it
        self.assertTrue(star.is_body and star.found)
        for damage in ({'tuning': (math.nan, 0.1, 0.0, 0.1)}, {'position': (math.nan, 0.0, 0.0)},
                       {'position': (0.0, 0.0, 0.0)}, {'tuning': (0.0,) * 4}):
            with self.subTest(damage):
                self.assertIsInstance(signal(**damage), str)


class IncompleteListTests(unittest.TestCase):
    def test_says_when_bodies_are_missing_or_signals_cannot_be_read(self):
        for lang, missing, unread in (
            ('en', "5 more bodies not in the scanner's list yet", '1 signal could not be read'),
            ('ko', '스캐너 목록에 아직 없는 천체 5개', '읽을 수 없는 신호 1개'),
        ):
            with self.subTest(lang), use_language(lang):
                now = [0.0]
                guide = FssGuide(clock=lambda: now[0])
                guide.body_count = 14

                def run(seconds, unfound, tunings=None, **changes):
                    said = []
                    for _ in range(round(seconds / 0.1)):
                        now[0] += 0.1
                        shot = replace(snap(view(), unfound, 0.9, tunings), **changes)
                        said += [text for key, text in guide.update(shot) if key == 'fss:incomplete']
                    return said

                body = {1: view(20).forward}
                self.assertEqual(run(2.0, body, bodies=9), [])
                self.assertEqual(run(8.0, body, bodies=9), [missing])
                self.assertEqual(run(8.0, {}, bodies=9), [missing])  # nothing left in the list, but there is more
                self.assertEqual(run(8.0, {}, bodies=14), [])
                self.assertEqual(run(1.0, {}, bodies=14, unreadable=('5: x',)), [])  # caught while it was written
                self.assertEqual(run(1.0, {}, bodies=14), [])
                self.assertEqual(run(8.0, {}, bodies=14, unreadable=('5: x',)), [unread])
                self.assertEqual(guide.state()['unreadable'], ['5: x'])


class OutOfViewTests(unittest.TestCase):
    def test_far_zoomed_in_a_signal_outside_the_view_asks_to_zoom_out(self):
        """As recorded: "90 right" at a zoom of 156081 for 40 s, while turning changed nothing."""
        for lang, outside, wide in (('en', 'Signal 1, icy body, outside the view, zoom out', '30 right'),
                                    ('ko', '신호 1, 얼음 천체, 시야 밖, 축소하세요', '오른쪽 30도')):
            with self.subTest(lang), use_language(lang):
                now = [0.0]
                guide = FssGuide(clock=lambda: now[0])
                look = View((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
                there = {1: (math.sin(math.radians(30)), 0.0, math.cos(math.radians(30)))}

                def run(zoom, seconds):
                    said = []
                    for _ in range(round(seconds / 0.1)):
                        now[0] += 0.1
                        said += [text for key, text in guide.update(snap(zoomed(look, zoom), there, 0.47))
                                 if key == 'fss:aim']
                    return said

                self.assertEqual(run(156081.0, 5.0), [outside])
                self.assertEqual(run(1.0, 3.0), [wide])


class FssThreadSafetyTests(unittest.TestCase):
    """Issue #263: thread-safe TunerTone close guard and FssSyncMixin callback/reset serialization."""

    def test_tuner_tone_play_after_close_never_reacquires_synthizer(self):
        from elite_access import fss_tone

        acquires = [0]
        releases = [0]

        class _FakeProp:
            def __init__(self):
                self.value = None

        class _FakeObj:
            def __init__(self):
                self.gain = _FakeProp()
                self.buffer = _FakeProp()
                self.pitch_bend = _FakeProp()
                self.refs = 1

            def add_generator(self, _g):
                pass

            def remove_generator(self, _g):
                pass

            def dec_ref(self):
                self.refs -= 1

        fake_sy = SimpleNamespace(
            Buffer=SimpleNamespace(from_encoded_data=lambda _b: _FakeObj()),
            ScalarPannedSource=lambda _ctx, panning_scalar=0.0: _FakeObj(),
            BufferGenerator=lambda _ctx: _FakeObj(),
        )

        def _acq():
            acquires[0] += 1
            return fake_sy, object()

        def _rel():
            releases[0] += 1

        with mock.patch.object(fss_tone, 'acquire_synthizer_context', _acq), \
                mock.patch.object(fss_tone, 'release_synthizer_context', _rel):
            tone = fss_tone.TunerTone()
            tone.play(0.5)
            self.assertEqual(acquires[0], 1)
            tone.close()
            self.assertEqual(releases[0], 1)
            # Playing again after close must be a strict no-op and never re-acquire Synthizer
            tone.play(0.8)
            self.assertEqual(acquires[0], 1)
            self.assertEqual(releases[0], 1)

            # Closing before ever playing must also block subsequent play()
            tone2 = fss_tone.TunerTone()
            tone2.close()
            tone2.play(0.3)
            self.assertEqual(acquires[0], 1)

    def test_concurrent_on_fss_sample_with_sync_exit_and_close_raises_no_race_errors(self):
        from elite_access.ui import UIProvider

        class _FakeBeacon:
            def set_enabled(self, _v):
                pass

            def update_context(self, **_kw):
                pass

            def update_compass(self, _c):
                pass

            def close(self):
                pass

        class _FakeTone:
            def play(self, _v):
                pass

            def close(self):
                pass

        class _StubProvider(UIProvider):
            def __init__(self):
                self.calls: list[tuple[bool, object]] = []

            def set_fss_monitoring(self, enabled: bool, *, callback=None) -> None:
                self.calls.append((enabled, callback))

        class _Host(fss_sync.FssSyncMixin):
            def __init__(self):
                self.provider = _StubProvider()
                self._fss_speech = queue.SimpleQueue()
                self._fss_lock = threading.RLock()
                self.engine = None
                self.controller = None

            def _drain_queue(self, q):
                while q is not None and not q.empty():
                    try:
                        q.get_nowait()
                    except Exception:
                        break

            def record(self, *_a):
                pass

        host = _Host()
        host._fss_guide = FssGuide(beacon=_FakeBeacon(), tone=_FakeTone())
        host._fss_active = True
        errors: list[Exception] = []
        stop_ev = threading.Event()
        sample = snap(view(10.0, 0.0), {1: view(20.0, 0.0).forward}, 0.47)

        def _reader_loop():
            for _ in range(120):
                if stop_ev.is_set():
                    break
                try:
                    host._on_fss_sample(sample, None)
                except Exception as exc:
                    errors.append(exc)

        t = threading.Thread(target=_reader_loop)
        t.start()
        for idx in range(60):
            gf = 0 if (idx % 2 == 0) else 9
            try:
                host._sync_fss(gui_focus=gf, in_game=True, dash_open=False, foreground=True)
            except Exception as exc:
                errors.append(exc)
        host._close_fss()
        stop_ev.set()
        t.join(timeout=2.0)

        self.assertEqual(errors, [])
        self.assertIsNone(host._fss_guide)
        self.assertFalse(host._fss_active)
        self.assertTrue(any(en is False and cb is None for en, cb in host.provider.calls))


if __name__ == '__main__':
    unittest.main()
