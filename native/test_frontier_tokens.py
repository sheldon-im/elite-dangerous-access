"""Offline regression tests for native/frontier_tokens.py and #137 render-vs-state boundary."""
from __future__ import annotations

import os
from types import SimpleNamespace
import unittest
from unittest import mock

from native.data_flow.datastore_views import parse_clean_text
from native.data_flow.mission_reader import _clean_param_token
from native.frontier_tokens import (
    clean_frontier_text,
    parse_frontier_token_at,
    resolve_frontier_text,
)
from native.localisation_bridge import NativeLocalisationBridge
from native.scaleform.focus_format import _sanitize_scaleform_text
from native.ui_root import (
    ScaleformRootGate,
    UIRootHub,
    UIRootSnapshot,
    enrich_focus_text_from_ui_root,
    format_mission_detail_summary,
)


class _EmptyOvlLocalisation(NativeLocalisationBridge):
    """Real NativeLocalisationBridge.resolve_text with all OVL lookups returning None."""

    def lookup_key(self, _session, _game, _key: str) -> str | None:
        return None


class _NoopBridge:
    def invalidate(self) -> None:
        return None


class FrontierTokensAndBoundaryTests(unittest.TestCase):
    def test_recursive_parser_handles_nested_and_space_bearing_mission_tokens(self) -> None:
        raw = (
            '$Mission_DeliverGoods:#CommodityName=$ConsumerTechnology_name;'
            ':#CommodityQuantity=54:#destinationStationName=Boodt Platform'
            ':#destinationStationSystemName=Massiana:#commanderName=SHELDON IM;'
        )
        tok = parse_frontier_token_at(raw, 0)
        self.assertIsNotNone(tok)
        assert tok is not None
        self.assertTrue(tok.closed)
        self.assertEqual(tok.key, 'Mission_DeliverGoods')
        self.assertEqual(tok.end, len(raw))
        params = dict(tok.params_raw)
        self.assertEqual(params['CommodityName'], '$ConsumerTechnology_name;')
        self.assertEqual(params['destinationStationName'], 'Boodt Platform')
        self.assertEqual(params['commanderName'], 'SHELDON IM')

    def test_unresolved_tokens_never_strip_prefix_into_bare_internal_keys(self) -> None:
        loc = _EmptyOvlLocalisation()
        samples = (
            '$MissionUtil_RewardUnits:#name=Palladium:#quantity=4;',
            '$MissionUtil_RewardUnits:#name=$microresource_name;:#quantity=3;',
            '$Mission_DeliverGoods:#CommodityName=Consumer Technology:#destinationStationName=Boodt Platform:#commanderName=SHELDON IM;',
            '$$UnknownWrapper:#value=10;:#commanderName=SHELDON IM;',
        )
        for sample in samples:
            # Diagnostic mode preserves intact token rather than stripping $ into bare key
            diag = loc.resolve_text(None, {}, sample, drop_unresolved=False)
            self.assertEqual(diag, sample)
            # Fail-closed mode drops the unresolved token completely
            safe = loc.resolve_text(None, {}, sample, drop_unresolved=True)
            self.assertEqual(safe, '')

    def test_moneyify_and_double_wrapped_price_resolve_cleanly(self) -> None:
        loc = _EmptyOvlLocalisation()
        self.assertEqual(loc.resolve_text(None, {}, '$MISSIONUTIL_MONEYIFY:#value=265744;'), '265,744 CR')
        self.assertEqual(
            loc.resolve_text(None, {}, '$$PRICE:#value=28720:#unused=1;:#commanderName=SHELDON IM;'),
            '28,720 CR',
        )

    def test_cleaners_unified_across_ui_root_datastore_scaleform_and_mission_reader(self) -> None:
        tricky_cases = (
            (
                '$Mission_DeliverGoods:#CommodityName=Consumer Technology:#destinationStationName=Boodt Platform:#commanderName=SHELDON IM;',
                '',
            ),
            (
                '$MissionUtil_RewardUnits:#name=$microresource_name;:#quantity=3;',
                '',
            ),
            (
                'Label $MissionUtil_RewardUnits:#name=$microresource_name;:#quantity=3;',
                'Label',
            ),
            (
                '$MissionUtil_RewardUnits:#name=',
                '',
            ),
            (
                'MISSIONUTIL_MONEYIFY, MissionUtil_RewardUnits:#name=Palladium',
                '',
            ),
            (
                '&Posse of Niflheimri',
                'Posse of Niflheimri',
            ),
            (
                'Courier & Delivery',
                'Courier & Delivery',
            ),
            (
                'Reward $500 CR',
                'Reward $500 CR',
            ),
            (
                '&113020',
                '113020',
            ),
            (
                'Population: &113020',
                'Population: 113020',
            ),
            (
                '(&1,234,567)',
                '(1,234,567)',
            ),
            (
                '1 & 2',
                '1 & 2',
            ),
            (
                'AT&T',
                'AT&T',
            ),
        )
        for raw, expected in tricky_cases:
            self.assertEqual(clean_frontier_text(raw), expected, f'clean_frontier_text({raw!r})')
            self.assertEqual(parse_clean_text(raw), expected, f'parse_clean_text({raw!r})')
            sf = _sanitize_scaleform_text(raw, drop_symbols=True)
            self.assertEqual(sf or '', expected, f'_sanitize_scaleform_text({raw!r})')

        # HTML numeric character references remain untouched by DataStore literal-& stripping.
        self.assertEqual(clean_frontier_text('&#123;'), '&#123;')
        self.assertEqual(parse_clean_text('&#123;'), '&#123;')

        # mission_reader._clean_param_token must fail closed on MissionUtil_* keys
        self.assertEqual(_clean_param_token('$MissionUtil_RewardUnits;'), '')
        self.assertEqual(_clean_param_token('$ConsumerTechnology_Name;'), 'Consumer Technology')
        self.assertEqual(_clean_param_token('$MissionUtil_FactionTag_Pirate;'), 'Pirate')

    def test_mission_board_render_vs_state_boundary_ko_and_en(self) -> None:
        hub = UIRootHub(
            datastore=_NoopBridge(),
            localisation=_EmptyOvlLocalisation(),
            status=_NoopBridge(),
            pools=_NoopBridge(),
        )
        raw_mb = {
            'PlayerInfo': {
                'commanderName': 'SHELDON IM',
                'credits': '2,289,958 CR',
                'missions': '1/20',
                'secondValue': '0/40 T',
                'thirdValue': '16.5 LY',
            },
            'CompleteMissions': {'currentAvailable': 1},
            'MissionDepot': {'currentAvailable': 0},
            'MissionInformation': {
                'Objectives': {
                    'missionTitle': 'Deliver 54 units of Consumer Technology',
                    'objectives': [
                        '$Mission_DeliverGoods:#CommodityName=$ConsumerTechnology_name;:#CommodityQuantity=54:#destinationStationName=Boodt Platform:#commanderName=SHELDON IM;',
                        '$Mission_UniqueCargo:#CommodityName=Consumer Technology:#destinationStationName=Boodt Platform;',
                    ],
                },
                'Rewards': {
                    '0': {'id': 0, 'rewardLabel': '$MISSIONUTIL_MONEYIFY:#value=265744;', 'rewardAmount': '265744'},
                    '1': {'id': 1, 'rewardLabel': '$MissionUtil_RewardUnits:#name=Palladium:#quantity=4;', 'rewardAmount': '4'},
                    '2': {'id': 2, 'rewardLabel': '$MissionUtil_RewardUnits:#name=$microresource_name;:#quantity=3;', 'rewardAmount': '3'},
                },
                'Requirements': [
                    'Cargo',
                    '$MissionUtil_Contract_CargoMissionCriticalWrapper:#commodity=$ConsumerTechnology_name; (54)',
                    '&Posse of Niflheimri',
                ],
            },
            'CompleteMission': {
                'title': 'Deliver 54 units of Consumer Technology',
                'selectable': True,
                'completed': True,
                'rewardSummary': [
                    '$MISSIONUTIL_MONEYIFY:#value=265744;',
                    '$MissionUtil_RewardUnits:#name=Palladium:#quantity=4;',
                ],
            },
        }
        mb_view = hub.build_mission_board_view(None, {}, raw_mb)
        snap = UIRootSnapshot(
            status=None,
            active_contexts=('MissionBoard',),
            game_state={},
            gate=ScaleformRootGate(),
            mission_board=mb_view,
        )

        for lang in ('ko', 'en'):
            with mock.patch.dict(os.environ, {'ELITE_ACCESS_LANG': lang}):
                # Direct detail formatter never leaks raw tokens or stripped keys
                assert mb_view.selected_detail is not None
                detail_out = format_mission_detail_summary(mb_view.selected_detail, lang=lang)
                self.assertNotIn('$', detail_out)
                self.assertNotIn('MISSIONUTIL', detail_out)
                self.assertNotIn('MissionUtil', detail_out)
                self.assertNotIn('Mission_DeliverGoods', detail_out)
                self.assertNotIn('&Posse', detail_out)
                self.assertIn('265,744 CR', detail_out)

                # Scaleform focus enrichment on missionDetails & missionRewardPanel never overlays DataStore detail templates
                det_focus = SimpleNamespace(
                    root_class='MissionBoardApp',
                    control_class='core.components::Box',
                    section_name='missionDetails',
                    control_name='missionDetails',
                    texts=('Deliver 54 units of Consumer Technology',),
                )
                rew_focus = SimpleNamespace(
                    root_class='MissionBoardApp',
                    control_class='components.NewMissionBoard.components::MissionRewardButton',
                    section_name='missionRewardPanel',
                    control_name='rewardOption0',
                    texts=('265,744 Cr',),
                )
                det_out = enrich_focus_text_from_ui_root(det_focus, snap, 'Deliver 54 units of Consumer Technology', prev_obs=det_focus, lang=lang)
                rew_out = enrich_focus_text_from_ui_root(rew_focus, snap, '265,744 Cr, 1st', prev_obs=rew_focus, lang=lang)
                self.assertEqual(det_out, 'Deliver 54 units of Consumer Technology')
                self.assertEqual(rew_out, '265,744 Cr, 1st')

    def test_resolve_frontier_text_nested_ovl_resolution(self) -> None:
        table = {
            'Title_Admin': 'Administrator',
            'Mission_Courier_Test': 'Deliver data to $#destinationStationName; in $#destinationStationSystemName; for $#contactTitle;.',
            'Commodity_Polymers': 'Polymers',
        }
        raw = (
            '$Mission_Courier_Test:#destinationStationName=Coelho Station'
            ':#destinationStationSystemName=Matet'
            ':#contactTitle=$Title_Admin;:#commanderName=SHELDON IM;'
        )
        resolved = resolve_frontier_text(raw, table.get, drop_unresolved=True)
        self.assertEqual(resolved, 'Deliver data to Coelho Station in Matet for Administrator.')


if __name__ == '__main__':
    unittest.main()
