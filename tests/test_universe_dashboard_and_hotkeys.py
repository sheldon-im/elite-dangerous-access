"""Offline bilingual tests for UniverseHub UIProvider wiring, Left Alt + U, and '/' dashboard."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard import ShipDashboard
from elite_access.dashboard_input import FLIGHT_HOTKEY_MAP, DashboardKeyGate
from elite_access.i18n import use_language
from elite_access.menu_acquisition import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.protocol import Observation
from elite_access.runtime.hotkeys import HotkeysMixin
from elite_access.state_catalog import state_entry_value
from elite_access.ui import UIProvider
from elite_access.ui.reader import _DefaultScaleformReader
from native.collision_bridge import CollisionSpatialSnapshot
from native.data_flow.models import (
    CargoItemView,
    DataFlowSnapshot,
    InventoryModulesView,
    RefineryBinView,
    RefineryView,
    ResourceIgnoreListView,
)
from native.ship_state.views import (
    LimpetControllerView,
    ShipMiningView,
    ShipPhysicsView,
    ShipStateSnapshot,
)
from native.universe.constants import BUILD_337337
from native.universe.models import (
    AsteroidMaterialView,
    CelestialBodyView,
    LocalEnvironmentView,
    MacroSystemView,
    RingAsteroidView,
    RingBeltView,
    SignalSourceView,
    SpaceLocationView,
    UniverseEvent,
    UniverseSnapshot,
)


def _sample_universe_snapshot(*, in_ring: bool = True) -> UniverseSnapshot:
    macro = MacroSystemView(
        star_system='WISE J004945',
        system_address=123456789,
        population=450000,
        allegiance='Independent',
        government='Corporate',
        economy='Extraction',
        space_zone='planetary_ring' if in_ring else 'supercruise',
        bodies=(
            CelestialBodyView(target_id=1, body_id=0, system_address=123456789, name='WISE J004945', body_kind='star', type_code=1),
            CelestialBodyView(target_id=2, body_id=6, system_address=123456789, name='WISE J004945 6', body_kind='planet', type_code=2),
            CelestialBodyView(target_id=3, body_id=7, system_address=123456789, name='WISE J004945 6 a', body_kind='landable_planet', type_code=3),
        ),
        rings_and_belts=(
            RingBeltView(target_id=10, body_id=8, system_address=123456789, name='WISE J004945 6 A Ring', kind='planetary_ring', type_code=4),
            RingBeltView(target_id=11, body_id=9, system_address=123456789, name='WISE J004945 6 B Ring', kind='planetary_ring', type_code=4),
        ),
        stations_and_ports=(
            SpaceLocationView(target_id=20, body_id=10, system_address=123456789, name='Gaiman Dock', location_kind='starport', type_code=8),
        ),
        signals_and_sites=(
            SignalSourceView(target_id=30, parent_body_id=8, system_address=123456789, name='Resource Extraction Site [High]', signal_kind='res_site', type_code=26),
            SignalSourceView(target_id=31, parent_body_id=0, system_address=123456789, name='Nav Beacon', signal_kind='nav_beacon', type_code=25),
        ),
    )
    if in_ring:
        local = LocalEnvironmentView(
            in_planetary_ring=True,
            active_ring_cell_count=2,
            nearest_surface_m=185.0,
            asteroids=(
                RingAsteroidView(
                    persist_id=(101, 1),
                    world_pos=(10.0, 20.0, 215.0),
                    scale=1.0,
                    radius_m=30.0,
                    distance_m=215.0,
                    surface_m=185.0,
                    is_prospected=True,
                    content_level='high',
                    materials=(AsteroidMaterialView(resource_id=1, name='platinum', proportion_pct=42.5),),
                ),
                RingAsteroidView(
                    persist_id=(202, 1),
                    world_pos=(10.0, 20.0, 450.0),
                    scale=1.0,
                    radius_m=30.0,
                    distance_m=450.0,
                    surface_m=420.0,
                    is_prospected=False,
                    materials=(),  # Fair-Play Gate: unprospected rock has no mineral payload
                ),
            ),
        )
    else:
        local = LocalEnvironmentView(in_planetary_ring=False)
    return UniverseSnapshot(
        captured_mono=10.0,
        macro_captured_mono=10.0,
        local_captured_mono=10.0,
        generation=1,
        macro=macro,
        local=local,
    )


def _sample_ship_snapshot(*, multi_limpet: bool = False) -> ShipStateSnapshot:
    if multi_limpet:
        ctrls = (
            LimpetControllerView(modes=('collector', 'prospector'), active_count=2, max_active=4),
        )
    else:
        ctrls = (
            LimpetControllerView(modes=('collector',), active_count=1, max_active=2),
            LimpetControllerView(modes=('prospector',), active_count=1, max_active=2),
        )
    return ShipStateSnapshot(
        ship_entity_addr=0x1FAA0EE28F0,
        physics=ShipPhysicsView(
            ship_pos=(10.0, 20.0, 30.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, 0.0),
            angular_velocity=(0.0, 0.0, 0.0),
            speed_m_s=0.0,
        ),
        mining=ShipMiningView(controllers=ctrls, prospected_ids=((101, 1),)),
    )


def _sample_data_flow_snapshot(*, jammed: bool = True) -> DataFlowSnapshot:
    if jammed:
        ref = RefineryView(
            installed=True,
            capacity=2,
            bins=(
                RefineryBinView(name='platinum', fill_pct=85),
                RefineryBinView(name='osmium', fill_pct=40),
            ),
            unallocated=(RefineryBinView(name='lowtemperaturediamond', fill_pct=20),),
        )
    else:
        ref = RefineryView(
            installed=True,
            capacity=4,
            bins=(
                RefineryBinView(name='platinum', fill_pct=60),
                RefineryBinView(),
                RefineryBinView(),
                RefineryBinView(),
            ),
        )
    return DataFlowSnapshot(
        inventory_modules=InventoryModulesView(
            cargo_items=(CargoItemView(name='drones', localised_name='Limpet', count=32),),
            cargo_used=32,
            cargo_capacity=64,
        ),
        refinery=ref,
        ignore_list=ResourceIgnoreListView(ignored_resources=('bertrandite', 'gallite')),
    )


class _DummyHotkeyHost(HotkeysMixin):
    def __init__(self, *, out_of_game: bool = False, uni_snap=None, ship_snap=None, df_snap=None) -> None:
        self.engine = AccessibilityEngine()
        self.provider = None
        self._out = out_of_game
        self._uni = uni_snap
        self._ship = ship_snap
        self._df = df_snap
        self.delivered: list = []
        self.records: list = []

    def _has_explicit_out_of_game_evidence(self) -> bool:
        return self._out

    def _latest_universe_snapshot(self):
        return self._uni

    def _latest_ship_state_snapshot(self):
        return self._ship

    def _latest_data_flow_snapshot(self):
        return self._df

    def _read_valid_state(self, state_id: str):
        return state_entry_value(self.engine.read_state(state_id))

    def deliver(self, msgs) -> None:
        self.delivered.extend(msgs)

    def record(self, category: str, kind: str, payload: dict) -> None:
        self.records.append((category, kind, payload))


class UniverseDashboardAndHotkeyTests(unittest.TestCase):
    def test_left_alt_u_hotkey_gate_and_right_alt_safety(self) -> None:
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('u'), 'universe_status')
        wake = threading.Event()
        gate = DashboardKeyGate(wake_event=wake)

        # Left Alt + U emits hud:universe_status once and swallows auto-repeat
        self.assertFalse(gate.handle_key(0xA4, True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('U'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('U'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.handle_key(ord('U'), False, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(0xA4, False, live_modifiers=(False, False, False), alt_sides=(False, False)))
        self.assertTrue(wake.is_set())
        self.assertEqual(gate.commands.get_nowait(), 'hud:universe_status')
        self.assertTrue(gate.commands.empty())

        # Right Alt + U, Ctrl + Left Alt + U, Shift + Left Alt + U, bare U pass through
        self.assertFalse(gate.handle_key(ord('U'), True, live_modifiers=(True, False, False), alt_sides=(False, True)))
        self.assertFalse(gate.handle_key(ord('U'), True, live_modifiers=(True, True, False), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('U'), True, live_modifiers=(True, False, True), alt_sides=(True, False)))
        self.assertFalse(gate.handle_key(ord('U'), True, live_modifiers=(False, False, False), alt_sides=(False, False)))

        # Text input guard suppresses Left Alt + U
        gate.configure(text_input_blocked=True)
        self.assertFalse(gate.handle_key(ord('U'), True, live_modifiers=(True, False, False), alt_sides=(True, False)))
        self.assertTrue(gate.commands.empty())

    def test_left_alt_u_handler_out_of_game_gate_and_bilingual_briefing(self) -> None:
        # Out-of-game gating produces zero speech
        blocked = _DummyHotkeyHost(out_of_game=True, uni_snap=_sample_universe_snapshot())
        blocked._handle_hud_hotkey('universe_status')
        self.assertEqual(blocked.delivered, [])

        # In-ring briefing in KO & EN
        for lang, expect_zone, expect_jam, expect_plat in (
            ('ko', '행성 고리 내부', '정제기 막힘 주의', 'Platinum 42.5%'),
            ('en', 'inside planetary ring', 'refinery jammed', 'Platinum 42.5%'),
        ):
            with self.subTest(lang=lang, mode='in_ring'), use_language(lang):
                host = _DummyHotkeyHost(
                    uni_snap=_sample_universe_snapshot(in_ring=True),
                    ship_snap=_sample_ship_snapshot(),
                    df_snap=_sample_data_flow_snapshot(jammed=True),
                )
                host._handle_hud_hotkey('universe_status')
                self.assertEqual(len(host.delivered), 1)
                txt = host.delivered[0].text
                self.assertIn('WISE J004945', txt)
                self.assertIn(expect_zone, txt)
                self.assertIn(expect_plat, txt)
                self.assertIn(expect_jam, txt)
                self.assertIn('185', txt)

        # Supercruise briefing highlights ring names & RES sites
        for lang, expect_sc, expect_res in (
            ('ko', '슈퍼크루즈', '자원 채취 구역 1개'),
            ('en', 'Supercruise', '1 RES'),
        ):
            with self.subTest(lang=lang, mode='supercruise'), use_language(lang):
                host = _DummyHotkeyHost(
                    uni_snap=_sample_universe_snapshot(in_ring=False),
                    ship_snap=_sample_ship_snapshot(),
                    df_snap=_sample_data_flow_snapshot(jammed=False),
                )
                host._handle_hud_hotkey('universe_status')
                txt = host.delivered[0].text
                self.assertIn(expect_sc, txt)
                self.assertIn(expect_res, txt)
                self.assertIn('WISE J004945 6 A Ring', txt)

        # Unavailable snapshot speaks honest fallback
        for lang, expect_unavail in (
            ('ko', '아직 읽지 못했습니다'),
            ('en', 'not available yet'),
        ):
            with self.subTest(lang=lang, mode='unavailable'), use_language(lang):
                host = _DummyHotkeyHost(uni_snap=None)
                host._handle_hud_hotkey('universe_status')
                self.assertIn(expect_unavail, host.delivered[0].text)

    def test_dashboard_universe_mining_category_and_quick_read_ko_and_en(self) -> None:
        now = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now)
        engine.consume(Observation(
            'b', 's', 1, now.isoformat(), 'status', 'Status',
            {'event': 'Status', 'timestamp': now.isoformat(), 'Flags': (1 << 24)},
        ))

        for lang, cat_label, jam_tok, multi_tok, limpet_tok in (
            ('ko', '우주와 채굴', '정제기 막힘', '수집/탐사 2/4', '화물칸 림펫 32기'),
            ('en', 'Universe and Mining', 'Refinery jammed', 'Collector/Prospector 2/4', '32 limpets in cargo'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                dash_lang = ShipDashboard(
                    engine,
                    ship_state_snapshot_getter=lambda: _sample_ship_snapshot(multi_limpet=True),
                    universe_snapshot_getter=lambda: _sample_universe_snapshot(in_ring=True),
                    data_flow_snapshot_getter=lambda: _sample_data_flow_snapshot(jammed=True),
                )
                dash_lang.open()
                # Left once wraps from index 0 ('summary') to last category ('universe_mining')
                cat_res = dash_lang.handle_command('left')
                self.assertIn(cat_label, cat_res.messages[0].text)
                items = {it.id: it for it in dash_lang._build_category_items('universe_mining')}
                self.assertEqual(len(items), 7)
                self.assertIn('WISE J004945', items['um.zone'].value_text)
                self.assertIn('Independent', items['um.zone'].detail_text or '')
                self.assertIn('WISE J004945 6 a', items['um.bodies'].detail_text or '')
                self.assertIn('WISE J004945 6 A Ring', items['um.rings'].value_text)
                self.assertIn('Gaiman Dock', items['um.locations'].detail_text or '')
                self.assertIn(jam_tok, items['um.refinery'].value_text)
                self.assertIn('Platinum 85%', items['um.refinery'].detail_text or '')
                self.assertIn('Low Temperature Diamonds 20%', items['um.refinery'].detail_text or '')
                self.assertIn(multi_tok, items['um.limpets'].value_text)
                self.assertIn(limpet_tok, items['um.limpets'].value_text)
                self.assertIn('Bertrandite', items['um.ignore_list'].value_text)
                self.assertIn('Gallite', items['um.ignore_list'].detail_text or '')

                # Quick-read 'U' inside dashboard works in both languages
                q_res = dash_lang.handle_command('quick:universe')
                self.assertIn('WISE J004945', q_res.messages[0].text)
                dash_lang.close()

        # Unavailable / not installed states remain honest (never guess)
        dash_empty = ShipDashboard(
            engine,
            data_flow_snapshot_getter=lambda: DataFlowSnapshot(
                refinery=RefineryView(installed=False),
                ignore_list=ResourceIgnoreListView(ignored_resources=()),
            ),
        )
        for lang, unavail, not_inst, empty_ign in (
            ('ko', '확인 불가', '장착되지 않음', '비어 있음'),
            ('en', 'Unavailable', 'Not installed', 'Empty'),
        ):
            with self.subTest(lang=lang, mode='empty'), use_language(lang):
                items = {it.id: it for it in dash_empty._build_category_items('universe_mining')}
                self.assertEqual(items['um.zone'].value_text, unavail)
                self.assertEqual(items['um.refinery'].value_text, not_inst)
                self.assertEqual(items['um.ignore_list'].value_text, empty_ign)

    def test_ui_provider_universe_polling_request_events_and_ring_exit_symmetry(self) -> None:
        calls: list[dict] = []
        status_box = {'flags': (1 << 24)}  # Normal space in ship

        class _FakeReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                del gui_focus, should_abort
                return None

            def read_live_status(self, _ctx):
                st = SimpleNamespace(
                    flags=status_box['flags'],
                    gui_focus=0,
                    is_transient_zero_frame=False,
                )
                return st, time.monotonic_ns()

            def read_universe_snapshot(
                self,
                _ctx,
                *,
                ship_snapshot=None,
                status_snapshot=None,
                include_macro=True,
                include_local=True,
                force_macro=False,
                macro_interval_s=2.5,
            ):
                del ship_snapshot, status_snapshot, macro_interval_s
                calls.append({
                    'include_macro': include_macro,
                    'include_local': include_local,
                    'force_macro': force_macro,
                })
                in_ring = not bool(status_box['flags'] & (1 << 4))
                ev = UniverseEvent(
                    kind='entered_ring' if in_ring else 'left_ring',
                    domain='local',
                    payload={},
                    observed_mono=time.monotonic(),
                )
                return _sample_universe_snapshot(in_ring=in_ring), [ev], time.monotonic_ns()

            def close(self) -> ProviderStopProof:
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ok')

        ctx = ProductContext(
            BUILD_337337, 's1', 1, 1234, 100, 'C:/synthetic/EliteDangerous64.exe',
        )
        stop_ev = threading.Event()
        provider = UIProvider(
            Path('.'),
            host_check=lambda c, _h: HostContextProof(c, 'tok', True, True),
            _reader_factory=lambda _proj: _FakeReader(),
        )
        provider.start(ctx, owned_handle=object(), stop=stop_ev)
        try:
            snap = provider.request_universe_snapshot(force_macro=True, timeout=1.0)
            self.assertIsNotNone(snap)
            self.assertTrue(snap.local.in_planetary_ring)
            self.assertTrue(any(c['force_macro'] for c in calls))
            events = provider.drain_universe_events()
            self.assertTrue(any(e.kind == 'entered_ring' for e in events))
            self.assertIsNotNone(provider.query_universe('macro'))
            self.assertTrue(provider.status()['universe_live'])

            # Transition to Supercruise: symmetrical exit must still run include_local=True once
            # to clear in_planetary_ring, and request_universe_snapshot reflects left_ring.
            status_box['flags'] = (1 << 24) | (1 << 4)
            snap_sc = provider.request_universe_snapshot(force_macro=False, timeout=1.0)
            self.assertIsNotNone(snap_sc)
            self.assertFalse(snap_sc.local.in_planetary_ring)
            events2 = provider.drain_universe_events()
            self.assertTrue(any(e.kind == 'left_ring' for e in events2))
        finally:
            provider.stop()

    def test_reader_passes_ref_frame_and_prospected_ids_and_invalidates_on_close(self) -> None:
        reader = _DefaultScaleformReader(Path('.'))
        captured: dict = {}

        class _StubHub:
            def __init__(self) -> None:
                self.invalidated = 0

            def invalidate(self) -> None:
                self.invalidated += 1

            def read_snapshot(self, _sess, _game, **kwargs):
                captured.update(kwargs)
                return _sample_universe_snapshot(in_ring=True)

            def drain_events(self):
                return []

        stub = _StubHub()
        reader._universe_hub = stub
        reader._session = SimpleNamespace(
            packet_id=None,
            connection_failed=False,
            closed=False,
            __exit__=lambda *_a: None,
        )
        reader._cache = object()
        ctx = ProductContext(
            BUILD_337337, 's1', 1, 1234, 100, 'C:/synthetic/EliteDangerous64.exe',
        )
        # 1. ShipPhysicsView alone (different parent coordinate frame) MUST NOT supply a ring ReferenceFrame
        res_phys_only = reader.read_universe_snapshot(ctx, ship_snapshot=_sample_ship_snapshot())
        self.assertIsNotNone(res_phys_only)
        self.assertIsNone(captured['ref_frame'])
        self.assertEqual(captured['prospected_ids'], ((101, 1),))
        self.assertEqual(captured['ship_entity_addr'], 0x1FAA0EE28F0)

        # 2. CollisionSpatialSnapshot supplies instance-local ship_position -> exact ReferenceFrame
        col_snap = CollisionSpatialSnapshot(
            ship_position=(86.8, -45.0, 509.4),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            impact_state=0,
            proximity_state=0,
        )
        captured.clear()
        res_col = reader.read_universe_snapshot(
            ctx,
            ship_snapshot=_sample_ship_snapshot(),
            collision_snapshot=col_snap,
        )
        self.assertIsNotNone(res_col)
        self.assertIsNotNone(captured['ref_frame'])
        self.assertEqual(captured['ref_frame'].origin, (86.8, -45.0, 509.4))

        reader.close()
        self.assertEqual(stub.invalidated, 1)
        self.assertIsNone(reader._universe_hub)

    def test_dashboard_universe_never_leaks_raw_frontier_tokens_in_metadata_or_signals(self) -> None:
        now = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now)
        uni_raw = UniverseSnapshot(
            captured_mono=10.0,
            macro_captured_mono=10.0,
            local_captured_mono=10.0,
            generation=1,
            macro=MacroSystemView(
                star_system='WISE J004945',
                allegiance='$faction_Federation;',
                government='democracy',
                economy='$UNRESOLVED_ECON_TOKEN;',
                space_zone='planetary_ring',
                signals_and_sites=(
                    SignalSourceView(
                        target_id=1, parent_body_id=0, system_address=1,
                        name='$MULTIPLAYER_SCENARIO42_TITLE;', signal_kind='nav_beacon', type_code=25,
                    ),
                    SignalSourceView(
                        target_id=2, parent_body_id=6, system_address=1,
                        name='$MULTIPLAYER_SCENARIO78_TITLE;', signal_kind='res_site', type_code=26,
                    ),
                    SignalSourceView(
                        target_id=3, parent_body_id=6, system_address=1,
                        name='$UNKNOWN_SIGNAL_TOKEN;', signal_kind='uss', type_code=25,
                    ),
                ),
            ),
            local=LocalEnvironmentView(in_planetary_ring=True),
        )
        dash = ShipDashboard(engine, universe_snapshot_getter=lambda: uni_raw)
        for lang, fallback_uss in (('ko', '미확인 신호원'), ('en', 'Signal Source')):
            with self.subTest(lang=lang), use_language(lang):
                items = {it.id: it for it in dash._build_category_items('universe_mining')}
                zone_det = items['um.zone'].detail_text or ''
                loc_det = items['um.locations'].detail_text or ''
                self.assertIn('Federation', zone_det)
                self.assertIn('Democracy', zone_det)
                self.assertNotIn('$', zone_det)
                self.assertNotIn('UNRESOLVED_ECON_TOKEN', zone_det)
                self.assertIn('Nav Beacon', loc_det)
                self.assertIn('Resource Extraction Site [High]', loc_det)
                self.assertIn(fallback_uss, loc_det)
                self.assertNotIn('$', loc_det)
                self.assertNotIn('MULTIPLAYER_SCENARIO', loc_det)

    def test_provider_refreshes_stale_collision_and_fails_closed_on_unsupported_build(self) -> None:
        col_calls = []
        uni_cols = []
        ship_calls = []
        allow_fresh_col = [True]

        class _StaleColReader:
            def read_focus(self, _ctx, *, gui_focus=None, should_abort=None):
                return None

            def read_live_status(self, _ctx):
                st = SimpleNamespace(flags=(1 << 24), flags2=0, gui_focus=0, fire_group=0, pips=(4, 4, 4), cargo=0.0, balance=0, legal_state='Clean')
                return st, time.monotonic_ns()

            def read_ship_state_snapshot(self, _ctx, **_kw):
                ship_calls.append(1)
                return _sample_ship_snapshot(), time.monotonic_ns()

            def read_collision_spatial(self, _ctx):
                col_calls.append(1)
                if allow_fresh_col[0]:
                    return CollisionSpatialSnapshot(
                        ship_position=(10.0, 20.0, 30.0),
                        ship_right=(1.0, 0.0, 0.0),
                        ship_up=(0.0, 1.0, 0.0),
                        ship_forward=(0.0, 0.0, 1.0),
                        impact_state=0,
                        proximity_state=0,
                    ), time.monotonic_ns()
                return None

            def read_universe_snapshot(self, _ctx, *, collision_snapshot=None, **_kw):
                uni_cols.append(collision_snapshot)
                return _sample_universe_snapshot(in_ring=True), [], time.monotonic_ns()

            def close(self) -> ProviderStopProof:
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ok')

        # 1. Supported build refreshes stale collision (> 1s) and drops expired (> 5s) when refresh returns None
        ctx = ProductContext(BUILD_337337, 's2', 1, 1234, 100, 'C:/synthetic/EliteDangerous64.exe')
        stop_ev = threading.Event()
        provider = UIProvider(
            Path('.'),
            host_check=lambda c, _h: HostContextProof(c, 'tok', True, True),
            _reader_factory=lambda _proj: _StaleColReader(),
        )
        # Seed stale pose BEFORE starting the worker thread so no startup race can consume the refresh.
        provider._last_collision_snapshot = CollisionSpatialSnapshot(
            ship_position=(999.0, 999.0, 999.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            impact_state=0,
            proximity_state=0,
        )
        provider._last_collision_ns = time.monotonic_ns() - 2_000_000_000
        provider.start(ctx, owned_handle=object(), stop=stop_ev)
        try:
            snap = provider.request_universe_snapshot(force_macro=True, timeout=1.0)
            self.assertIsNotNone(snap)
            self.assertGreaterEqual(len(col_calls), 1)
            self.assertIsNotNone(uni_cols[-1])
            self.assertEqual(uni_cols[-1].ship_position, (10.0, 20.0, 30.0))

            # Expired > 5s and refresh returns None -> fails closed (collision_snapshot=None)
            allow_fresh_col[0] = False
            with provider._lock:
                provider._last_collision_ns = time.monotonic_ns() - 10_000_000_000
            snap2 = provider.request_universe_snapshot(force_macro=False, timeout=1.0)
            self.assertIsNotNone(snap2)
            self.assertIsNone(uni_cols[-1])
        finally:
            provider.stop()

        # 2. Unsupported build fails closed without extra Universe/collision IPC
        allow_fresh_col[0] = True
        col_calls.clear()
        uni_cols.clear()
        bad_ctx = ProductContext('0' * 64, 's3', 1, 1234, 100, 'C:/synthetic/EliteDangerous64.exe')
        stop_ev2 = threading.Event()
        provider2 = UIProvider(
            Path('.'),
            host_check=lambda c, _h: HostContextProof(c, 'tok', True, True),
            _reader_factory=lambda _proj: _StaleColReader(),
        )
        provider2.start(bad_ctx, owned_handle=object(), stop=stop_ev2)
        try:
            self.assertIsNone(provider2.request_universe_snapshot(force_macro=True, timeout=1.0))
            self.assertEqual(uni_cols, [])
            self.assertEqual(col_calls, [])
        finally:
            provider2.stop()

    def test_explicit_none_collision_snapshot_fails_closed_without_reviving_cached_pose(self) -> None:
        reader = _DefaultScaleformReader(Path('.'))
        captured: dict = {}

        class _StubUniverseHub:
            def read_snapshot(self, _sess, _game, **kw):
                captured.update(kw)
                return _sample_universe_snapshot(in_ring=True)

            def drain_events(self):
                return []

            def invalidate(self):
                pass

        cached_col = CollisionSpatialSnapshot(
            ship_position=(123.0, 456.0, 789.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            impact_state=0,
            proximity_state=0,
        )
        ship_with_col = ShipStateSnapshot(
            captured_mono=10.0,
            ship_entity_addr=0x1FAA0EE28F0,
            collision=cached_col,
        )

        class _StubShipHub:
            def latest_snapshot(self):
                return ship_with_col

        reader._session = SimpleNamespace(game_pid=1234)
        reader._cache = object()
        reader._ensure_session = lambda _ctx: (reader._session, reader._cache)
        reader._universe_hub = _StubUniverseHub()
        reader._ship_hub = _StubShipHub()
        ctx = ProductContext(BUILD_337337, 's-fc', 1, 1234, 100, 'C:/synthetic/EliteDangerous64.exe')

        # Explicit collision_snapshot=None MUST fail closed even when BOTH ship_snapshot.collision
        # and reader._ship_hub.latest_snapshot().collision contain a prior CollisionSpatialSnapshot.
        captured.clear()
        res_explicit_none = reader.read_universe_snapshot(
            ctx,
            ship_snapshot=ship_with_col,
            collision_snapshot=None,
        )
        self.assertIsNotNone(res_explicit_none)
        self.assertIsNone(captured['ref_frame'])

        # Omitting collision_snapshot still uses the available collision snapshot fallback.
        captured.clear()
        res_omitted = reader.read_universe_snapshot(ctx, ship_snapshot=ship_with_col)
        self.assertIsNotNone(res_omitted)
        self.assertIsNotNone(captured['ref_frame'])
        self.assertEqual(captured['ref_frame'].origin, (123.0, 456.0, 789.0))

    def test_dashboard_unobserved_mining_reports_unavailable_and_category_scope_is_exact(self) -> None:
        from elite_access.runtime.dashboard_helpers import DashboardHelpersMixin

        now = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now)
        # 1. Default/unobserved DataFlowSnapshot() must speak Unavailable (not Not installed / Empty)
        unobserved_df = DataFlowSnapshot()
        self.assertIsNone(unobserved_df.refinery)
        self.assertIsNone(unobserved_df.ignore_list)
        dash_unobs = ShipDashboard(
            engine,
            universe_snapshot_getter=lambda: _sample_universe_snapshot(in_ring=False),
            ship_state_snapshot_getter=lambda: ShipStateSnapshot(
                captured_mono=10.0,
                mining=ShipMiningView(controllers=(), prospected_ids=()),
            ),
            data_flow_snapshot_getter=lambda: unobserved_df,
        )
        # 2. Observed empty refinery/ignore_list must speak Not installed / Empty
        observed_empty_df = DataFlowSnapshot(
            refinery=RefineryView(installed=False),
            ignore_list=ResourceIgnoreListView(ignored_resources=()),
        )
        dash_obs = ShipDashboard(
            engine,
            universe_snapshot_getter=lambda: _sample_universe_snapshot(in_ring=False),
            data_flow_snapshot_getter=lambda: observed_empty_df,
        )
        for lang, unavail, not_inst, empty_lbl, no_ctrl in (
            ('ko', '확인 불가', '장착되지 않음', '비어 있음', '장착된 컨트롤러 없음'),
            ('en', 'Unavailable', 'Not installed', 'Empty', 'No controllers installed'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                u_items = {it.id: it for it in dash_unobs._build_category_items('universe_mining')}
                self.assertEqual(u_items['um.refinery'].value_text, unavail)
                self.assertEqual(u_items['um.ignore_list'].value_text, unavail)
                self.assertEqual(u_items['um.limpets'].value_text, no_ctrl)
                self.assertNotIn('0', u_items['um.limpets'].value_text)

                o_items = {it.id: it for it in dash_obs._build_category_items('universe_mining')}
                self.assertEqual(o_items['um.refinery'].value_text, not_inst)
                self.assertEqual(o_items['um.ignore_list'].value_text, empty_lbl)
                self.assertEqual(o_items['um.limpets'].value_text, unavail)

        # 2b. Unobserved/partial cargo must fall back to cargo_inventory or Unavailable; observed empty -> 0
        from elite_access.dashboard_universe import _count_cargo_limpets
        from elite_access.universe_briefing import format_limpet_controllers_brief

        self.assertIsNone(_count_cargo_limpets(DataFlowSnapshot(), None))
        self.assertEqual(
            _count_cargo_limpets(DataFlowSnapshot(), [{'Name': 'drones', 'Count': 12}]),
            12,
        )
        partial_df = DataFlowSnapshot(
            inventory_modules=InventoryModulesView(cargo_items=(), cargo_used=12, cargo_capacity=96),
        )
        self.assertIsNone(_count_cargo_limpets(partial_df, None))
        self.assertEqual(
            _count_cargo_limpets(partial_df, [{'Name': 'drones', 'Count': 12}]),
            12,
        )
        observed_zero_df = DataFlowSnapshot(
            inventory_modules=InventoryModulesView(cargo_items=(), cargo_used=0, cargo_capacity=96),
        )
        self.assertEqual(_count_cargo_limpets(observed_zero_df, None), 0)

        # Unobserved controllers (has_smc=True, scanned_dcm=False) must NOT fabricate No controllers installed
        unobs_ctrl_snap = ShipStateSnapshot(
            captured_mono=10.0,
            mining=ShipMiningView(controllers=(), prospected_ids=((1, 2),), controllers_observed=False),
        )
        self.assertEqual(format_limpet_controllers_brief(unobs_ctrl_snap.mining), '')
        dash_unobs_ctrl = ShipDashboard(
            engine,
            ship_state_snapshot_getter=lambda: unobs_ctrl_snap,
            data_flow_snapshot_getter=lambda: DataFlowSnapshot(),
        )
        dash_zero_cargo = ShipDashboard(
            engine,
            ship_state_snapshot_getter=lambda: unobs_ctrl_snap,
            data_flow_snapshot_getter=lambda: observed_zero_df,
        )
        for lang, unavail, zero_tok in (
            ('ko', '확인 불가', '화물칸 림펫 0기'),
            ('en', 'Unavailable', '0 limpets in cargo'),
        ):
            with self.subTest(lang=lang, mode='unobs_ctrl'), use_language(lang):
                it1 = {it.id: it for it in dash_unobs_ctrl._build_category_items('universe_mining')}
                self.assertEqual(it1['um.limpets'].value_text, unavail)
                it2 = {it.id: it for it in dash_zero_cargo._build_category_items('universe_mining')}
                self.assertEqual(it2['um.limpets'].value_text, zero_tok)

        # 2c. Companion 'Cargo' populated by DataFlowSnapshot.to_cargo_dict() MUST NOT bypass cargo_observed=False
        engine_unobs_comp = AccessibilityEngine(now=lambda: now)
        engine_unobs_comp.update_companion_snapshot('Cargo', DataFlowSnapshot().to_cargo_dict())
        dash_unobs_comp = ShipDashboard(
            engine_unobs_comp,
            data_flow_snapshot_getter=lambda: DataFlowSnapshot(),
        )
        engine_partial_comp = AccessibilityEngine(now=lambda: now)
        engine_partial_comp.update_companion_snapshot('Cargo', partial_df.to_cargo_dict())
        dash_partial_comp = ShipDashboard(
            engine_partial_comp,
            data_flow_snapshot_getter=lambda: partial_df,
        )
        engine_partial_disk = AccessibilityEngine(now=lambda: now)
        engine_partial_disk.update_companion_snapshot('Cargo', {'Count': 12, 'Inventory': []})
        dash_partial_disk = ShipDashboard(engine_partial_disk)
        engine_zero_disk = AccessibilityEngine(now=lambda: now)
        engine_zero_disk.update_companion_snapshot('Cargo', {'Count': 0, 'Inventory': []})
        dash_zero_disk = ShipDashboard(engine_zero_disk)
        for lang, unavail, zero_tok in (
            ('ko', '확인 불가', '화물칸 림펫 0기'),
            ('en', 'Unavailable', '0 limpets in cargo'),
        ):
            with self.subTest(lang=lang, mode='companion_cargo_bypass'), use_language(lang):
                self.assertEqual(
                    {it.id: it for it in dash_unobs_comp._build_category_items('universe_mining')}['um.limpets'].value_text,
                    unavail,
                )
                self.assertEqual(
                    {it.id: it for it in dash_partial_comp._build_category_items('universe_mining')}['um.limpets'].value_text,
                    unavail,
                )
                self.assertEqual(
                    {it.id: it for it in dash_partial_disk._build_category_items('universe_mining')}['um.limpets'].value_text,
                    unavail,
                )
                self.assertEqual(
                    {it.id: it for it in dash_zero_disk._build_category_items('universe_mining')}['um.limpets'].value_text,
                    zero_tok,
                )

        # 3. Category-switch targeting only requests Universe when landing on universe_mining
        dash_nav = ShipDashboard(engine)
        dash_nav._cat_index = 0  # 'summary'
        self.assertFalse(DashboardHelpersMixin._command_targets_universe_tab(dash_nav, 'toggle', True))
        self.assertFalse(DashboardHelpersMixin._command_targets_universe_tab(dash_nav, 'right', False))
        # Wrap-around left from index 0 lands on last tab ('universe_mining')
        self.assertTrue(DashboardHelpersMixin._command_targets_universe_tab(dash_nav, 'left', False))
        self.assertTrue(DashboardHelpersMixin._command_targets_universe_tab(dash_nav, 'quick:universe', False))
        # From 'cargo_missions' (index -2), right lands on 'universe_mining' while left does not
        dash_nav._cat_index = len(dash_nav._CATEGORY_SPECS) - 2
        self.assertTrue(DashboardHelpersMixin._command_targets_universe_tab(dash_nav, 'right', False))
        self.assertFalse(DashboardHelpersMixin._command_targets_universe_tab(dash_nav, 'left', False))
        # Opening while already on 'universe_mining' targets it
        dash_nav._cat_index = len(dash_nav._CATEGORY_SPECS) - 1
        self.assertTrue(DashboardHelpersMixin._command_targets_universe_tab(dash_nav, 'toggle', True))

    def test_refinery_detail_includes_hopper_and_humanize_resource_fails_closed_on_raw_tokens(self) -> None:
        from elite_access.universe_briefing import humanize_resource_name

        self.assertEqual(humanize_resource_name('$UNKNOWN_ORE_TOKEN;'), '')
        self.assertEqual(humanize_resource_name('platinum'), 'Platinum')
        self.assertEqual(humanize_resource_name('lowtemperaturediamond'), 'Low Temperature Diamonds')

        now = datetime(2026, 12, 15, 5, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now)
        hopper_only_df = DataFlowSnapshot(
            refinery=RefineryView(
                installed=True,
                capacity=6,
                bins=(RefineryBinView(name='', fill_pct=0),),
                hopper=(RefineryBinView(name='platinum', fill_pct=35),),
                unallocated=(),
            ),
        )
        dash = ShipDashboard(engine, data_flow_snapshot_getter=lambda: hopper_only_df)
        for lang, expected_hopper, empty_fallback in (
            ('ko', '호퍼 Platinum 35%', '모든 정제 칸 비어 있음'),
            ('en', 'Hopper Platinum 35%', 'All refinery bins empty'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                item = {it.id: it for it in dash._build_category_items('universe_mining')}['um.refinery']
                self.assertIn(expected_hopper, item.detail_text or '')
                self.assertNotIn(empty_fallback, item.detail_text or '')

        # Ignore list with only un-humanizable raw tokens fails closed cleanly (no empty commas)
        raw_ign_df = DataFlowSnapshot(
            ignore_list=ResourceIgnoreListView(ignored_resources=('$Unknown_One;', '$Unknown_Two;')),
        )
        dash_ign = ShipDashboard(engine, data_flow_snapshot_getter=lambda: raw_ign_df)
        for lang, expected_unavail in (('ko', '확인 불가'), ('en', 'Unavailable')):
            with self.subTest(lang=lang, check='raw_ignore'), use_language(lang):
                ign_item = {it.id: it for it in dash_ign._build_category_items('universe_mining')}['um.ignore_list']
                self.assertEqual(ign_item.value_text, expected_unavail)


if __name__ == '__main__':
    unittest.main()
