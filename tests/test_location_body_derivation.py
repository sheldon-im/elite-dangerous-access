"""Offline tests for durable location.body derivation and _native_status_enrichment."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.accessibility import AccessibilityEngine
from elite_access.i18n import use_language
from elite_access.protocol import Observation
from elite_access.runtime.session_bootstrap import SessionBootstrapMixin
from native.core.location_types import (
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_PLANET,
    LT_TYPE_STARPORT_GENERIC,
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
)


class _EnrichmentHarness(SessionBootstrapMixin):
    def __init__(self, *, ship_snap=None, df_snap=None, engine=None) -> None:
        self._ship_snap = ship_snap
        self._df_snap = df_snap
        self.engine = engine
        # Intentionally poisoned to verify _native_status_enrichment never reads it.
        self._last_orbital_body_name = 'POISONED_ORBITAL_BODY'

    def _latest_ship_state_snapshot(self):
        return self._ship_snap

    def _latest_data_flow_snapshot(self):
        return self._df_snap

    def _read_valid_state(self, state_id: str):
        if self.engine is None:
            return None
        row = self.engine.read_state(state_id)
        if row is not None and row.status in {'current', 'last_known'}:
            return row.value
        return None


class StateCatalogLocationBodyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.seq = 0
        self.engine = AccessibilityEngine(now=lambda: self.now)

    def _obs(self, source: str, kind: str, payload: dict) -> Observation:
        self.seq += 1
        return Observation(
            build_id='build-4502',
            session_id='sess-1',
            seq=self.seq,
            observed_at=self.now.isoformat(),
            source=source,
            kind=kind,
            payload=payload,
        )

    def _status(self, *, ts: datetime | None = None, **fields) -> Observation:
        return self._obs(
            'status',
            'Status',
            {'event': 'Status', 'timestamp': (ts or self.now).isoformat(), **fields},
        )

    def _journal(self, event: str, *, ts: datetime | None = None, **fields) -> Observation:
        return self._obs(
            'journal',
            event,
            {'event': event, 'timestamp': (ts or self.now).isoformat(), **fields},
        )

    def test_approach_body_is_durable_and_coexists_with_status_without_conflict(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
                self.now = now
                eng = AccessibilityEngine(now=lambda: self.now)
                eng.consume(self._journal('ApproachBody', StarSystem='WISE J004945', Body='WISE J004945 2'))
                row = eng.read_state('location.body')
                self.assertEqual(row.status, 'current')
                self.assertEqual(row.value, 'WISE J004945 2')
                self.assertIsNone(row.expires_at)

                # Remains current well beyond 5s journal_transition_ttl.
                self.now = now + timedelta(seconds=300)
                row_later = eng.read_state('location.body')
                self.assertEqual(row_later.status, 'current')
                self.assertEqual(row_later.value, 'WISE J004945 2')

                # Empty Status.BodyName must NOT erase valid ApproachBody.
                eng.consume(self._status(Flags=(1 << 24) | (1 << 4), BodyName=''))
                row_empty = eng.read_state('location.body')
                self.assertEqual(row_empty.status, 'current')
                self.assertEqual(row_empty.value, 'WISE J004945 2')

                # Non-empty Status.BodyName supersedes journal cleanly without sources_disagree.
                self.now += timedelta(seconds=1)
                eng.consume(self._status(Flags=(1 << 24) | (1 << 21), BodyName='WISE J004945 2 a', Altitude=1200.0))
                row_status = eng.read_state('location.body')
                self.assertEqual(row_status.status, 'current')
                self.assertEqual(row_status.value, 'WISE J004945 2 a')
                self.assertNotEqual(row_status.reason, 'sources_disagree')

    def test_leave_body_with_has_lat_long_guard_and_jump_location_events(self) -> None:
        # LeaveBody clears prior ApproachBody + Status without HasLatLong.
        self.engine.consume(self._journal('ApproachBody', Body='WISE J004945 2'))
        self.now += timedelta(seconds=1)
        self.engine.consume(self._status(Flags=(1 << 24) | (1 << 4), BodyName='WISE J004945 2'))
        self.now += timedelta(seconds=1)
        self.engine.consume(self._journal('LeaveBody', Body='WISE J004945 2'))
        left = self.engine.read_state('location.body')
        self.assertIsNone(left.value)
        self.assertNotEqual(left.status, 'conflict')

        # Newer Status with HasLatLong (1<<21) + BodyName is protected against an older LeaveBody.
        t_leave = self.now + timedelta(seconds=1)
        t_surface = self.now + timedelta(seconds=5)
        self.now = t_surface
        self.engine.consume(self._status(
            ts=t_surface,
            Flags=(1 << 24) | (1 << 21),
            BodyName='WISE J004945 3',
            Altitude=500.0,
        ))
        self.engine.consume(self._journal('LeaveBody', ts=t_leave, Body='WISE J004945 2'))
        guarded = self.engine.read_state('location.body')
        self.assertEqual(guarded.status, 'current')
        self.assertEqual(guarded.value, 'WISE J004945 3')

        # StartJump(Hyperspace) clears location.body.
        self.now += timedelta(seconds=1)
        self.engine.consume(self._journal('StartJump', JumpType='Hyperspace', StarSystem='Sol', StarClass='G'))
        self.assertIsNone(self.engine.read_state('location.body').value)

        # FSDJump clears location.body unless docked on a planet surface.
        self.now += timedelta(seconds=1)
        self.engine.consume(self._journal('ApproachBody', Body='Sol 3'))
        self.now += timedelta(seconds=1)
        self.engine.consume(self._journal('FSDJump', StarSystem='Achenar', Body='Achenar A', BodyType='Star'))
        self.assertIsNone(self.engine.read_state('location.body').value)

        # Location with BodyType=LandablePlanet sets durable location.body; Station clears it.
        self.now += timedelta(seconds=1)
        self.engine.consume(self._journal('Location', StarSystem='Achenar', Body='Achenar 3', BodyType='LandablePlanet'))
        loc_planet = self.engine.read_state('location.body')
        self.assertEqual(loc_planet.status, 'current')
        self.assertEqual(loc_planet.value, 'Achenar 3')
        self.assertIsNone(loc_planet.expires_at)

        self.now += timedelta(seconds=1)
        self.engine.consume(self._journal('Location', StarSystem='Achenar', Body='Dawes Hub', BodyType='Station'))
        self.assertIsNone(self.engine.read_state('location.body').value)

    def test_out_of_order_status_after_approach_and_leave_body(self) -> None:
        t_journal = self.now + timedelta(seconds=10)
        t_older_status = t_journal - timedelta(seconds=2)

        # Out-of-order Status(BodyName='Body A', ts=T-2s) after ApproachBody(Body='Body B', ts=T)
        self.now = t_journal
        eng1 = AccessibilityEngine(now=lambda: self.now)
        eng1.consume(self._journal('ApproachBody', ts=t_journal, StarSystem='WISE J004945', Body='Body B'))
        eng1.consume(self._status(ts=t_older_status, Flags=(1 << 24) | (1 << 4), BodyName='Body A'))
        row1 = eng1.read_state('location.body')
        self.assertEqual(row1.status, 'current')
        self.assertEqual(row1.value, 'Body B')
        self.assertNotEqual(row1.status, 'conflict')

        # Out-of-order Status(BodyName='Body A', ts=T-2s) after LeaveBody(Body='Body A', ts=T)
        eng2 = AccessibilityEngine(now=lambda: self.now)
        eng2.consume(self._journal('ApproachBody', ts=t_older_status - timedelta(seconds=5), Body='Body A'))
        eng2.consume(self._journal('LeaveBody', ts=t_journal, Body='Body A'))
        eng2.consume(self._status(ts=t_older_status, Flags=(1 << 24) | (1 << 21), BodyName='Body A', Altitude=500.0))
        row2 = eng2.read_state('location.body')
        self.assertIsNone(row2.value)
        self.assertNotEqual(row2.status, 'conflict')

    def test_leave_body_clears_newer_non_surface_status_and_stays_cleared(self) -> None:
        t_leave = self.now + timedelta(seconds=10)
        t_newer_non_surface = t_leave + timedelta(seconds=1)
        t_next_tick = t_leave + timedelta(seconds=2)

        self.now = t_next_tick
        eng = AccessibilityEngine(now=lambda: self.now)
        eng.consume(self._status(
            ts=t_newer_non_surface,
            Flags=(1 << 24) | (1 << 4),
            BodyName='Body A',
        ))
        self.assertEqual(eng.read_state('location.body').value, 'Body A')

        # Non-surface newer Status (no HasLatLong) is cleared by LeaveBody(ts=T).
        eng.consume(self._journal('LeaveBody', ts=t_leave, Body='Body A'))
        row_left = eng.read_state('location.body')
        self.assertIsNone(row_left.value)
        self.assertNotEqual(row_left.status, 'conflict')

        # Next Status tick (empty BodyName) must NOT resurrect 'Body A'.
        eng.consume(self._status(ts=t_next_tick, Flags=(1 << 24) | (1 << 4), BodyName=''))
        row_next = eng.read_state('location.body')
        self.assertIsNone(row_next.value)


class NativeStatusEnrichmentTests(unittest.TestCase):
    def test_derives_body_from_nav_target_when_has_lat_long_and_filters_tokens(self) -> None:
        has_lat_long_flags = (1 << 24) | (1 << 4) | (1 << 21)
        body9_addr = (9 << 55) | 0x14E25FFE4B78

        cases = [
            ('surface_port_33', LT_TYPE_SURFACE_PORT, 'Toro Extraction Exchange', 'WISE J004945 2', 'WISE J004945 2'),
            ('surface_settlement_36', LT_TYPE_SURFACE_SETTLEMENT, 'Barbosa Command Site', 'WISE J004945 2 a', 'WISE J004945 2 a'),
            ('landable_planet_2', LT_TYPE_LANDABLE_PLANET, 'WISE J004945 4', '', 'WISE J004945 4'),
            ('planet_3', LT_TYPE_PLANET, 'WISE J004945 5', '', 'WISE J004945 5'),
            ('station_6_ignored', LT_TYPE_STARPORT_GENERIC, 'Merbold Ring', 'WISE J004945 2', None),
            ('dollar_token_filtered', LT_TYPE_SURFACE_PORT, 'Site', '$Body_Token;', None),
            ('amp_token_filtered', LT_TYPE_LANDABLE_PLANET, '&Planet_Name;', '', None),
        ]
        for label, lt_code, tgt_name, tok, expected_body in cases:
            with self.subTest(case=label):
                ship_snap = SimpleNamespace(
                    status=SimpleNamespace(flags=has_lat_long_flags),
                    nav_target=SimpleNamespace(
                        has_locked_target=True,
                        target_type_code=lt_code,
                        target_name=tgt_name,
                        target_type_token=tok,
                        body_address=body9_addr,
                    ),
                )
                harness = _EnrichmentHarness(ship_snap=ship_snap, df_snap=None, engine=None)
                extra = harness._native_status_enrichment() or {}
                self.assertEqual(extra.get('BodyName'), expected_body)
                self.assertNotEqual(extra.get('BodyName'), 'POISONED_ORBITAL_BODY')

        # Without HAS_LAT_LONG (deep supercruise), NavTarget must NOT populate BodyName.
        ship_sc = SimpleNamespace(
            status=SimpleNamespace(flags=(1 << 24) | (1 << 4)),
            nav_target=SimpleNamespace(
                has_locked_target=True,
                target_type_code=LT_TYPE_SURFACE_PORT,
                target_name='Toro Extraction Exchange',
                target_type_token='WISE J004945 2',
                body_address=body9_addr,
            ),
        )
        extra_sc = _EnrichmentHarness(ship_snap=ship_sc)._native_status_enrichment() or {}
        self.assertNotIn('BodyName', extra_sc)
        self.assertEqual(extra_sc['Destination']['Name'], 'Toro Extraction Exchange')
        self.assertEqual(extra_sc['Destination']['Body'], 9)

    def test_ignores_stale_location_route_after_leave_body_or_system_mismatch(self) -> None:
        now = datetime(2026, 12, 28, 12, 10, tzinfo=timezone.utc)
        eng = AccessibilityEngine(now=lambda: now)
        eng.consume(Observation(
            build_id='b1', session_id='s1', seq=1, observed_at=now.isoformat(),
            source='journal', kind='Location',
            payload={'event': 'Location', 'timestamp': now.isoformat(), 'StarSystem': 'WISE J004945'},
        ))
        eng.consume(Observation(
            build_id='b1', session_id='s1', seq=2, observed_at=now.isoformat(),
            source='journal', kind='ApproachBody',
            payload={'event': 'ApproachBody', 'timestamp': now.isoformat(), 'Body': 'WISE J004945 2'},
        ))

        df_snap = SimpleNamespace(
            location_route=SimpleNamespace(
                star_system='WISE J004945',
                body_name='WISE J004945 2',
                destination_name='',
                destination_body_id=None,
            )
        )
        ship_sc = SimpleNamespace(status=SimpleNamespace(flags=(1 << 24) | (1 << 4)), nav_target=None)
        harness = _EnrichmentHarness(ship_snap=ship_sc, df_snap=df_snap, engine=eng)
        self.assertEqual((harness._native_status_enrichment() or {}).get('BodyName'), 'WISE J004945 2')

        # After LeaveBody, journal clears location.body -> stale location_route.body_name MUST be ignored.
        t2 = now + timedelta(seconds=2)
        eng.consume(Observation(
            build_id='b1', session_id='s1', seq=3, observed_at=t2.isoformat(),
            source='journal', kind='LeaveBody',
            payload={'event': 'LeaveBody', 'timestamp': t2.isoformat(), 'Body': 'WISE J004945 2'},
        ))
        self.assertIsNone(harness._native_status_enrichment())

        # Next-tick empty Status(BodyName='') after LeaveBody while location_route still holds stale body_name
        t3 = now + timedelta(seconds=3)
        eng.consume(Observation(
            build_id='b1', session_id='s1', seq=4, observed_at=t3.isoformat(),
            source='status', kind='Status',
            payload={'event': 'Status', 'timestamp': t3.isoformat(), 'Flags': (1 << 24) | (1 << 4), 'BodyName': ''},
        ))
        body_after_empty_status = eng.read_state('location.body')
        self.assertIsNone(body_after_empty_status.value)
        self.assertIsNone(harness._native_status_enrichment())

        # System mismatch on location_route also rejects stale body_name.
        df_wrong_sys = SimpleNamespace(
            location_route=SimpleNamespace(
                star_system='Sol',
                body_name='Earth',
                destination_name='',
                destination_body_id=None,
            )
        )
        eng_clean = AccessibilityEngine(now=lambda: now)
        eng_clean.consume(Observation(
            build_id='b1', session_id='s1', seq=1, observed_at=now.isoformat(),
            source='journal', kind='Location',
            payload={'event': 'Location', 'timestamp': now.isoformat(), 'StarSystem': 'WISE J004945'},
        ))
        harness_mismatch = _EnrichmentHarness(ship_snap=ship_sc, df_snap=df_wrong_sys, engine=eng_clean)
        self.assertIsNone(harness_mismatch._native_status_enrichment())

    def test_nav_target_does_not_overwrite_active_cur_body(self) -> None:
        now = datetime(2026, 12, 28, 12, 20, tzinfo=timezone.utc)
        eng = AccessibilityEngine(now=lambda: now)
        eng.consume(Observation(
            build_id='b1', session_id='s1', seq=1, observed_at=now.isoformat(),
            source='journal', kind='ApproachBody',
            payload={'event': 'ApproachBody', 'timestamp': now.isoformat(), 'Body': 'Planet A'},
        ))
        has_lat_long_flags = (1 << 24) | (1 << 4) | (1 << 21)
        body_b_addr = (7 << 55) | 0x14E25FFE4B78

        for lt_code, tgt_name, tok in (
            (LT_TYPE_LANDABLE_PLANET, 'Planet B', ''),
            (LT_TYPE_PLANET, 'Planet B', ''),
            (LT_TYPE_SURFACE_PORT, 'B Surface Port', 'Planet B'),
            (LT_TYPE_SURFACE_SETTLEMENT, 'B Settlement', 'Planet B'),
        ):
            with self.subTest(lt_type=lt_code):
                ship_snap = SimpleNamespace(
                    status=SimpleNamespace(flags=has_lat_long_flags),
                    nav_target=SimpleNamespace(
                        has_locked_target=True,
                        target_type_code=lt_code,
                        target_name=tgt_name,
                        target_type_token=tok,
                        body_address=body_b_addr,
                    ),
                )
                extra = _EnrichmentHarness(ship_snap=ship_snap, df_snap=None, engine=eng)._native_status_enrichment() or {}
                self.assertNotIn('BodyName', extra)
                self.assertEqual(extra['Destination']['Name'], tgt_name)

        # Matching active cur_body ('Planet A') is still permitted when NavTarget agrees.
        ship_same = SimpleNamespace(
            status=SimpleNamespace(flags=has_lat_long_flags),
            nav_target=SimpleNamespace(
                has_locked_target=True,
                target_type_code=LT_TYPE_SURFACE_PORT,
                target_name='A Surface Port',
                target_type_token='Planet A',
                body_address=(2 << 55) | 0x14E25FFE4B78,
            ),
        )
        extra_same = _EnrichmentHarness(ship_snap=ship_same, df_snap=None, engine=eng)._native_status_enrichment() or {}
        self.assertEqual(extra_same.get('BodyName'), 'Planet A')


if __name__ == '__main__':
    unittest.main()
