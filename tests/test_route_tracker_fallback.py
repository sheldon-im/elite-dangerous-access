"""Regression tests for GalaxyMap.RouteTracker dict fallback handling (Refs #40)."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.dashboard import SCOOPABLE_STAR_CLASSES
from elite_access.flight_monitor import format_route_readiness
from elite_access.i18n import use_language
from native.data_flow.datastore_views import parse_location_route_view
from native.data_flow.models import DataFlowSnapshot

# Live GalaxyMap.RouteTracker summary captured on Elite Dangerous 4.5.0.2 with a
# four-jump route plotted from Matet to Sharur via Dromi, Wolfsegen, Tarnkappe.
LIVE_ROUTE_TRACKER: dict[str, object] = {
    'showWantedWarning': False,
    'currentRouteSetting': '$GALAXY_MAP_CONNECTIONS_ECONOMICAL;',
    'destinationJumps': 4,
    'destinationSystem': 'Sharur',
    'nextJumpSystem': 'Dromi',
    'currentTarget': 'Dromi',
    'clearRouteSelectable': True,
    'routePlotPercent': 0.0,
    'errorMessage': None,
    'currentSystem': 'Matet',
    'sortField': 0,
}


def _readiness_text(*, system_name: str, nav_route: dict[str, object], destination: str | None = 'Sharur') -> str:
    return format_route_readiness(
        system_name=system_name,
        destination=destination,
        fuel_main=16.0,
        fuel_capacity=16.0,
        supercruise=False,
        docked=False,
        mass_locked=True,
        fsd_cooldown=False,
        fsd_charging=False,
        nav_route=nav_route,
        scoopable_classes=SCOOPABLE_STAR_CLASSES,
    )


class RouteTrackerFallbackTests(unittest.TestCase):
    def test_live_route_tracker_summary_dict_produces_no_invented_hops_ko_en(self) -> None:
        cases = (
            ('ko', '경로 최종 성계 도착', '설정된 경로 없음'),
            ('en', 'Arrived at final route system', 'No route plotted'),
        )
        for lang, arrived_phrase, no_route_phrase in cases:
            with self.subTest(lang=lang), use_language(lang):
                loc = parse_location_route_view(
                    {'RouteTracker': dict(LIVE_ROUTE_TRACKER)},
                    None,
                    native_route_hops=None,
                )
                self.assertEqual(loc.route_hops, ())
                self.assertEqual(loc.route_remaining_jumps, 0)

                # Closing the Galaxy Map afterwards must not resurrect any bogus hops.
                loc_closed = parse_location_route_view(
                    {},
                    None,
                    native_route_hops=None,
                    prev=loc,
                )
                self.assertEqual(loc_closed.route_hops, ())
                self.assertEqual(loc_closed.route_remaining_jumps, 0)

                nav_route = DataFlowSnapshot(location_route=loc_closed).to_nav_route_dict()
                self.assertEqual(nav_route['Route'], [])
                text = _readiness_text(system_name='Matet', nav_route=nav_route, destination=None)
                self.assertNotIn(arrived_phrase, text)
                self.assertIn(no_route_phrase, text)

    def test_nested_dict_under_route_or_hops_key_does_not_fabricate_hops(self) -> None:
        for key in ('hops', 'route', 'systems'):
            with self.subTest(key=key):
                loc = parse_location_route_view(
                    {'RouteTracker': {key: {'destinationSystem': 'Sharur', 'currentSystem': 'Matet'}}},
                    None,
                    native_route_hops=None,
                )
                self.assertEqual(loc.route_hops, ())
                self.assertEqual(loc.route_remaining_jumps, 0)

    def test_explicit_list_shaped_hops_still_parse_and_final_system_still_reports_arrived(self) -> None:
        cases = (
            ('ko', '다음 도약 Sharur', '경로 최종 성계 도착'),
            ('en', 'Next jump Sharur', 'Arrived at final route system'),
        )
        for lang, next_jump_phrase, arrived_phrase in cases:
            with self.subTest(lang=lang), use_language(lang):
                loc = parse_location_route_view(
                    {
                        'RouteTracker': {
                            'hops': [
                                {'StarSystem': 'Matet', 'StarClass': 'K'},
                                {'StarSystem': 'Sharur', 'StarClass': 'K'},
                            ],
                        },
                    },
                    None,
                    native_route_hops=None,
                )
                self.assertEqual([h.star_system for h in loc.route_hops], ['Matet', 'Sharur'])
                self.assertEqual(loc.route_remaining_jumps, 1)

                nav_route = DataFlowSnapshot(location_route=loc).to_nav_route_dict()
                start_text = _readiness_text(system_name='Matet', nav_route=nav_route)
                self.assertIn(next_jump_phrase, start_text)
                self.assertNotIn(arrived_phrase, start_text)

                final_text = _readiness_text(system_name='Sharur', nav_route=nav_route)
                self.assertIn(arrived_phrase, final_text)


if __name__ == '__main__':
    unittest.main()
