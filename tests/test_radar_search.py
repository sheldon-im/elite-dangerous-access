"""The radar is found however far into the game's memory it lies, in short slices."""
from __future__ import annotations

import unittest

from elite_access.native_client import NativeReadError
from native.radar_bridge import RADAR_INST_READ_SIZE, RADAR_VISIBLE_OFFSET, RadarBridgeCache, read_radar_snapshot
from test_radar_scan_stall_regressions import _TwoViewBatchFaultSession

GAME = {'pid': 91, 'creation': 't0'}
STEP = 0x100000


class _SlicedSession(_TwoViewBatchFaultSession):
    """The search gets one STEP further per slice, through a memory of ``slices`` steps."""

    supports_vtable_scan_resume = True

    def __init__(self, *, radar_in_slice: int | None, slices: int = 40) -> None:
        super().__init__(batch_exc=NativeReadError('unused'), game=GAME)
        self.radar_in_slice, self.slices = radar_in_slice, slices
        self.starts: list[int] = []
        self.longest_ms = 0

    def scan_vtable(self, *_args, **_kwargs):
        raise AssertionError('a search from the start must not be used when the collector can go on')

    def scan_vtable_slice(self, _rva, *, start, max_hits, max_ms):
        self.starts.append(start)
        self.longest_ms = max(self.longest_ms, max_ms)
        number = start // STEP
        hits = (self.sys_addr,) if number == self.radar_in_slice else ()
        return hits, (0 if number + 1 >= self.slices else (number + 1) * STEP)

    def show(self, visible: bool) -> None:
        raw = bytearray(self.mem[self.rinst0])
        raw[RADAR_VISIBLE_OFFSET] = int(visible)
        self.mem[self.rinst0] = bytes(raw)
        assert len(raw) == RADAR_INST_READ_SIZE


def _poll(session, cache, *, start=10.0, step=0.2, limit=200):
    """Read until the radar is there. Gives the snapshot, the reads it took and the time."""
    now = start
    for count in range(1, limit + 1):
        snap = read_radar_snapshot(session, game=GAME, cache=cache, now_mono=now)
        if snap is not None:
            return snap, count, now
        now += step
    return None, limit, now


class RadarSearchTests(unittest.TestCase):
    def test_radar_beyond_the_first_slice_is_found(self):
        session, cache = _SlicedSession(radar_in_slice=36), RadarBridgeCache()
        snap, count, _now = _poll(session, cache)
        self.assertIsNotNone(snap)
        self.assertTrue(snap.visible)
        self.assertEqual(count, 37)
        self.assertEqual(session.starts, [n * STEP for n in range(37)])
        self.assertLessEqual(session.longest_ms, 250)
        self.assertEqual(cache.radar_sys_addr, session.sys_addr)
        self.assertEqual(cache.search_from, 0)  # the rest of the memory is not searched

    def test_slices_leave_a_pause_and_a_finished_search_waits_for_the_cooldown(self):
        session, cache = _SlicedSession(radar_in_slice=None, slices=2), RadarBridgeCache()
        for now, searches in ((10.0, 1), (10.05, 1), (10.11, 2), (10.3, 2), (13.0, 2), (13.2, 3)):
            self.assertIsNone(read_radar_snapshot(session, game=GAME, cache=cache, now_mono=now))
            self.assertEqual(len(session.starts), searches, now)
        self.assertEqual(session.starts, [0, STEP, 0])

    def test_hidden_radar_is_kept_while_the_search_for_a_visible_one_goes_on(self):
        session = _SlicedSession(radar_in_slice=1, slices=4)
        session.show(False)
        cache = RadarBridgeCache(invisible_rescan_cooldown_s=8.0)
        snap, count, now = _poll(session, cache)
        self.assertEqual((snap.visible, count), (False, 2))
        for _ in range(2):
            now += 0.2
            self.assertFalse(read_radar_snapshot(session, game=GAME, cache=cache, now_mono=now).visible)
        self.assertEqual(session.starts, [0, STEP, 2 * STEP, 3 * STEP])
        read_radar_snapshot(session, game=GAME, cache=cache, now_mono=now + 7.0)
        self.assertEqual(len(session.starts), 4)
        read_radar_snapshot(session, game=GAME, cache=cache, now_mono=now + 8.1)
        self.assertEqual(session.starts[4:], [0])
        session.show(True)
        self.assertTrue(read_radar_snapshot(session, game=GAME, cache=cache, now_mono=now + 8.2).visible)

    def test_failed_slice_and_restarted_game_begin_again(self):
        session, cache = _SlicedSession(radar_in_slice=None), RadarBridgeCache()
        read_radar_snapshot(session, game=GAME, cache=cache, now_mono=10.0)
        self.assertEqual(cache.search_from, STEP)
        good = session.scan_vtable_slice

        def fail(*_args, **_kwargs):
            raise NativeReadError('boom')

        session.scan_vtable_slice = fail
        self.assertIsNone(read_radar_snapshot(session, game=GAME, cache=cache, now_mono=10.2))
        self.assertEqual(cache.search_from, 0)
        session.scan_vtable_slice = good
        read_radar_snapshot(session, game=GAME, cache=cache, now_mono=20.0)
        self.assertEqual(cache.search_from, STEP)
        session.game = restarted = {'pid': 92, 'creation': 't1'}
        read_radar_snapshot(session, game=restarted, cache=cache, now_mono=20.01)
        self.assertEqual(session.starts, [0, 0, 0])


if __name__ == '__main__':
    unittest.main()
