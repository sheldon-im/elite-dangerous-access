from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest import mock

from elite_access.dashboard import dashboard_help_text
from elite_access.dashboard_input import DashboardKeyGate, FLIGHT_HOTKEY_MAP
from elite_access.i18n import use_language
from elite_access.launcher_controller import shortcut_help_text
from elite_access.ship_computer_monitor import (
    ShipComputerMonitor,
    clean_objective_text,
    is_benign_contact_chatter,
    translate_ship_computer_message,
)
from native.scaleform.hud import ship_computer as sf
from native.scaleform.models import ShipComputerSnapshot


class ShipComputerMonitorTests(unittest.TestCase):
    def setUp(self):
        ctx = use_language('ko')
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_contact_noise_filtered_in_normal_but_included_in_verbose(self):
        self.assertTrue(is_benign_contact_chatter('>1 new contact'))
        self.assertTrue(is_benign_contact_chatter('>2 contacts lost'))
        self.assertIsNone(translate_ship_computer_message('>1 new contact', verbosity='normal'))
        verb = translate_ship_computer_message('>1 new contact', verbosity='verbose')
        self.assertIsNotNone(verb)
        self.assertEqual(verb[0], '1 new contact')

    def test_initial_seed_does_not_replay_old_log_entries_and_records_history(self):
        mon = ShipComputerMonitor()
        snap0 = ShipComputerSnapshot(
            log_last_index=25,
            new_log_entries=('>1 contact lost', 'Frame Shift Drive Supercharged'),
            validated=True,
        )
        self.assertEqual(mon.update(snap0, now_mono=10.0), [])
        self.assertEqual(mon.last_log_index, 25)
        self.assertEqual(mon.recent_messages(), ('Frame Shift Drive Supercharged',))

    def test_every_failed_scanner_zoom_is_spoken(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang), use_language(lang):
                mon = ShipComputerMonitor()
                mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=0.0, scanner_open=True)
                spoken = []
                for index, now in enumerate((1.0, 1.5, 6.0), 1):  # two quick tries, then another one later
                    alerts = mon.update(
                        ShipComputerSnapshot(
                            log_last_index=index,
                            new_log_entries=('>Adaptive zoom failed', '>Discovered new signal source'),
                            right_notification='ADAPTIVE ZOOM FAILED',
                            validated=True,
                        ),
                        now_mono=now, scanner_open=True,
                    )
                    spoken.append([text for text, _prio, _key in alerts])
                self.assertEqual(spoken, [['Adaptive zoom failed'], [], ['Adaptive zoom failed']])

    def test_a_failed_scanner_zoom_is_not_repeated_when_it_reaches_the_log(self):
        failed, line = 'ADAPTIVE ZOOM FAILED', ('>Adaptive zoom failed',)
        # (time, right side message, new log lines, spoken): times as in a recorded session, then a quick second try
        steps = ((1.0, failed, (), 1), (4.3, None, line, 0), (9.0, failed, (), 1), (12.8, None, line, 0),
                 (20.0, failed, (), 1), (23.3, failed, line, 0), (24.5, None, line, 1), (40.0, None, line, 1))
        for lang in ('ko', 'en'):
            with self.subTest(lang), use_language(lang):
                mon = ShipComputerMonitor()
                mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=0.0, scanner_open=True)
                spoken = [
                    len(mon.update(
                        ShipComputerSnapshot(
                            log_last_index=index, new_log_entries=lines, right_notification=right, validated=True),
                        now_mono=now, scanner_open=True))
                    for index, (now, right, lines, _expected) in enumerate(steps, 1)
                ]
                self.assertEqual(spoken, [expected for *_rest, expected in steps])

    def test_a_find_on_the_screen_is_not_repeated_from_the_log(self):
        """As recorded: the log named the body again 3.9 s after the message in the middle of the screen."""
        shown = 'System Fully Scanned. Astronomical Bodies Discovered: 5 Discovered AY Indi AB 1'
        for lang in ('ko', 'en'):
            with self.subTest(lang), use_language(lang):
                mon = ShipComputerMonitor()
                mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=0.0, scanner_open=True)
                spoken = [
                    [text for text, _prio, _key in mon.update(
                        ShipComputerSnapshot(log_last_index=index, new_log_entries=lines, middle_notification=middle,
                                             validated=True), now_mono=now, scanner_open=True)]
                    for index, (now, middle, lines) in enumerate((
                        (1.0, shown, ()), (4.9, None, ('>Discovered AY Indi AB 1',)), (5.0, None, ('>Discovered AY Indi A',)),
                        (20.0, None, ('>Discovered AY Indi AB 1',))), 1)
                ]
                self.assertEqual(spoken, [[shown], [], ['Discovered AY Indi A'], ['Discovered AY Indi AB 1']])

    def test_fss_activated_right_banner_before_gui_focus_suppresses_log_echo(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang), use_language(lang):
                mon = ShipComputerMonitor()
                mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=0.0, scanner_open=False)
                first = mon.update(
                    ShipComputerSnapshot(
                        log_last_index=0, right_notification='FSS scanner activated', validated=True,
                    ),
                    now_mono=1.0, scanner_open=False,
                )
                self.assertEqual([t for t, _p, _k in first], ['FSS scanner activated'])
                echo = mon.update(
                    ShipComputerSnapshot(
                        log_last_index=1, new_log_entries=('>FSS scanner activated',), validated=True,
                    ),
                    now_mono=4.2, scanner_open=True,
                )
                self.assertEqual(echo, [])
                mon.reset()
                self.assertFalse(mon._scanner_echoes.is_echo('FSS scanner activated', 4.3))

    def test_scanner_messages_are_read_with_the_fss_open_but_not_in_other_screens(self):
        from elite_access.ui.monitor_polling import MonitorPollingMixin
        for gui_focus, expected in ((9, 1), (2, 0)):
            with self.subTest(gui_focus):
                provider = MonitorPollingMixin()
                provider.__dict__.update(
                    has_active_ui_context=lambda: False, _cockpit_ui_absent_confirmed=False, _last_native_status=None,
                    _last_ship_state_snapshot=None, _input_gate=None, _context=None, _lock=mock.MagicMock())
                reader = mock.Mock(_ship_hub=None)
                reader.read_ship_computer.return_value = (ShipComputerSnapshot(log_last_index=3, validated=True), 1)
                heard = []
                cfg = mock.MagicMock()
                values = {'gui_focus': gui_focus, 'sc_monitor': True, 'sc_monitor_cb': heard.append, 'sc_monitor_iv': 0.4}
                cfg.__getitem__.side_effect = lambda key: values.get(key)
                provider._poll_cockpit_monitors(reader, SimpleNamespace(last_sc_monitor_poll=0.0), cfg, True)
                self.assertEqual(len(heard), expected)

    def test_module_malfunction_inoperable_online_and_repair_lifecycle(self):
        mon = ShipComputerMonitor()
        mon.update(ShipComputerSnapshot(log_last_index=10, validated=True), now_mono=1.0)

        # Malfunction + inoperable speak verbatim HUD text and populate runtime_module_faults with original names
        alerts = mon.update(
            ShipComputerSnapshot(
                log_last_index=12,
                new_log_entries=(
                    'Module Malfunction: Frame Shift Drive',
                    'Supercruise Assist Inoperable',
                ),
                validated=True,
            ),
            now_mono=2.0,
        )
        texts = [t for t, _, _ in alerts]
        self.assertEqual(texts, ['Module Malfunction: Frame Shift Drive', 'Supercruise Assist Inoperable'])
        faults_ko = mon.runtime_module_faults()
        self.assertIn('Frame Shift Drive 오작동', faults_ko)
        self.assertIn('Supercruise Assist 비활성', faults_ko)
        self.assertIn('실시간 모듈 이상:', mon.format_recent_summary())

        # Switching language dynamically renders the same tracked faults & summary in English
        with use_language('en'):
            faults_en = mon.runtime_module_faults()
            self.assertIn('Frame Shift Drive malfunction', faults_en)
            self.assertIn('Supercruise Assist inoperable', faults_en)
            summary_en = mon.format_recent_summary()
            self.assertIn('Live module faults:', summary_en)
            self.assertIn('Recent ship messages:', summary_en)

        # Module coming back online clears that module's runtime fault
        alerts_on = mon.update(
            ShipComputerSnapshot(
                log_last_index=13,
                new_log_entries=('Supercruise Assist Online',),
                validated=True,
            ),
            now_mono=5.0,
        )
        self.assertEqual([t for t, _, _ in alerts_on], ['Supercruise Assist Online'])
        self.assertNotIn('Supercruise Assist 비활성', mon.runtime_module_faults())
        self.assertIn('Frame Shift Drive 오작동', mon.runtime_module_faults())

        # Repair sequence middle notification clears all remaining runtime faults
        alerts_rep = mon.update(
            ShipComputerSnapshot(
                log_last_index=13,
                middle_notification='Repair Sequence Success: 2 Modules Repaired',
                validated=True,
            ),
            now_mono=10.0,
        )
        self.assertEqual([t for t, _, _ in alerts_rep], ['Repair Sequence Success: 2 Modules Repaired'])
        self.assertEqual(mon.runtime_module_faults(), ())

    def test_notifications_alarms_flight_alarm_suppression_and_generic_safe_disengage(self):
        mon = ShipComputerMonitor()
        mon.update(ShipComputerSnapshot(log_last_index=5, validated=True), now_mono=1.0)

        # flightAlarmField 'Assist off' is suppressed (Status.json already announces),
        # while rightNotification 'Atmosphere restored' speaks verbatim and integer missile alarm fires in KO.
        alerts = mon.update(
            ShipComputerSnapshot(
                log_last_index=5,
                right_notification='Atmosphere restored',
                flight_alarm_text='Assist off',
                missile_alarm_state=1,
                generic_message='PRESS [J] TO DISENGAGE',
                validated=True,
            ),
            suppress_safe_disengage=True,
            now_mono=2.0,
        )
        self.assertEqual(
            [t for t, _, _ in alerts],
            ['Atmosphere restored', '미사일 접근 경고'],
        )

        # Repeating same snapshot while banner stays on screen must NOT double-fire
        self.assertEqual(
            mon.update(
                ShipComputerSnapshot(
                    log_last_index=5,
                    right_notification='Atmosphere restored',
                    flight_alarm_text='Assist off',
                    missile_alarm_state=1,
                    generic_message='PRESS [J] TO DISENGAGE',
                    validated=True,
                ),
                suppress_safe_disengage=True,
                now_mono=3.0,
            ),
            [],
        )

    def test_life_support_countdown_fallback_and_verbatim_label(self):
        # 1. Without life_support_label -> KO fallback cadence without per-second spam
        mon = ShipComputerMonitor()
        mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=1.0)

        a1 = mon.update(
            ShipComputerSnapshot(log_last_index=0, life_support_visible=True, life_support_time='2:15', validated=True),
            now_mono=2.0,
        )
        self.assertEqual([t for t, _, _ in a1], ['비상 산소 작동 중, 잔여 시간 2:15'])
        # 2:10 stays in the 2-minute bucket -> no spam
        self.assertEqual(
            mon.update(
                ShipComputerSnapshot(log_last_index=0, life_support_visible=True, life_support_time='2:10', validated=True),
                now_mono=7.0,
            ),
            [],
        )
        # Crossing into 1-minute bucket (1:55), 0:59 (bucket 0), 0:29 (bucket -1), 0:14 (bucket -2)
        a2 = mon.update(
            ShipComputerSnapshot(log_last_index=0, life_support_visible=True, life_support_time='1:55', validated=True),
            now_mono=22.0,
        )
        self.assertEqual([t for t, _, _ in a2], ['비상 산소 잔여 1:55'])
        a2b = mon.update(
            ShipComputerSnapshot(log_last_index=0, life_support_visible=True, life_support_time='0:59', validated=True),
            now_mono=78.0,
        )
        self.assertEqual([t for t, _, _ in a2b], ['비상 산소 잔여 0:59'])
        a3 = mon.update(
            ShipComputerSnapshot(log_last_index=0, life_support_visible=True, life_support_time='0:29', validated=True),
            now_mono=108.0,
        )
        self.assertEqual([t for t, _, _ in a3], ['비상 산소 잔여 0:29'])
        a4 = mon.update(
            ShipComputerSnapshot(log_last_index=0, life_support_visible=True, life_support_time='0:14', validated=True),
            now_mono=123.0,
        )
        self.assertEqual([t for t, _, _ in a4], ['비상 산소 잔여 0:14'])
        # While docked, even a lingering life_support_visible flag never spams alerts.
        self.assertEqual(
            mon.update(
                ShipComputerSnapshot(log_last_index=0, life_support_visible=True, life_support_time='0:12', validated=True),
                docked=True,
                now_mono=125.0,
            ),
            [],
        )

        # 2. When game supplies life_support_label -> speaks verbatim '{label}, {time}' with same cadence
        mon_lbl = ShipComputerMonitor()
        mon_lbl.update(SimpleNamespace(log_last_index=0, new_log_entries=()), now_mono=1.0)
        b1 = mon_lbl.update(
            SimpleNamespace(
                log_last_index=0, new_log_entries=(),
                life_support_visible=True, life_support_label='OXYGEN DEPLETED IN', life_support_time='2:15',
            ),
            now_mono=2.0,
        )
        self.assertEqual([t for t, _, _ in b1], ['OXYGEN DEPLETED IN, 2:15'])
        b2 = mon_lbl.update(
            SimpleNamespace(
                log_last_index=0, new_log_entries=(),
                life_support_visible=True, life_support_label='OXYGEN DEPLETED IN', life_support_time='1:59',
            ),
            now_mono=18.0,
        )
        self.assertEqual([t for t, _, _ in b2], ['OXYGEN DEPLETED IN, 1:59'])

    def test_qa_regressions_non_module_subjects_routine_toggles_scan_order_and_null_seed(self):
        # Routine toggles are suppressed, while FSD-cancelled reason still classifies & speaks verbatim.
        self.assertIsNone(translate_ship_computer_message('>Landing Gear Deployed', source='log'))
        self.assertIsNone(translate_ship_computer_message('>Hardpoints Deployed', source='log'))
        self.assertIsNone(translate_ship_computer_message('Mass Locked', source='log'))
        fsd_blk = translate_ship_computer_message('Frame Shift Cancelled: Hardpoints Deployed', source='middle')
        self.assertIsNotNone(fsd_blk)
        self.assertEqual(fsd_blk[0], 'Frame Shift Cancelled: Hardpoints Deployed')
        self.assertEqual(fsd_blk[2], 'sc:hardpoints_block')

        # Cargo scan is NOT shadowed by generic scan detected.
        cscan = translate_ship_computer_message('Cargo Scan Detected', source='log')
        self.assertIsNotNone(cscan)
        self.assertEqual(cscan[0], 'Cargo Scan Detected')
        self.assertEqual(cscan[1], 70)
        self.assertEqual(cscan[2], 'sc:cargo_scan')

        # Non-module subjects ('Shields Offline', 'Target Destroyed', 'Collector Limpet Destroyed')
        # MUST NOT create bogus runtime module faults.
        mon = ShipComputerMonitor()
        # First snapshot without valid log_last_index must NOT finalize log seeding prematurely.
        self.assertEqual(mon.update(ShipComputerSnapshot(log_last_index=None, validated=True), now_mono=1.0), [])
        # First valid cursor still seeds silently without replaying old entries.
        self.assertEqual(
            mon.update(
                ShipComputerSnapshot(log_last_index=5, new_log_entries=('Frame Shift Drive Supercharged',), validated=True),
                now_mono=2.0,
            ),
            [],
        )
        mon.update(
            ShipComputerSnapshot(
                log_last_index=8,
                new_log_entries=('Shields Offline', 'Target Destroyed', 'Collector Limpet Destroyed'),
                validated=True,
            ),
            now_mono=3.0,
        )
        self.assertEqual(mon.runtime_module_faults(), ())

    def test_live_flight_regressions_cross_source_dedup_prox_chatter_and_fsd_operational(self):
        # FSD cooldown completion, Auto launch, Glide, Preparing to jump, and signal chatter are suppressed in normal mode.
        self.assertIsNone(translate_ship_computer_message('Frame shift operational', source='log'))
        self.assertIsNone(translate_ship_computer_message('Auto launch complete', source='right'))
        self.assertIsNone(translate_ship_computer_message('Hyperspace dethrottle engaged', source='right'))
        self.assertIsNone(translate_ship_computer_message('Glide Engaged', source='right'))
        self.assertIsNone(translate_ship_computer_message('Glide Complete', source='log'))
        self.assertIsNone(translate_ship_computer_message('Preparing to jump to Dromi | Star Class: G', source='log'))
        self.assertIsNone(translate_ship_computer_message('Discovered new signal source', source='log', verbosity='normal'))
        self.assertIsNotNone(translate_ship_computer_message('Discovered new signal source', source='log', verbosity='verbose'))

        # 'Prox', Supercruise assist, & Orbital Cruise speak verbatim with preserved priority & keys.
        prox = translate_ship_computer_message('Prox', source='alarm')
        self.assertEqual(prox[:3], ('Prox', 80, 'sc:proximity'))
        sca = translate_ship_computer_message('Supercruise assist active', source='middle')
        self.assertEqual(sca[:3], ('Supercruise assist active', 55, 'sc:sc_assist'))
        drop = translate_ship_computer_message('Dropping from Orbital Cruise', source='right')
        self.assertEqual(drop[:3], ('Dropping from Orbital Cruise', 60, 'sc:orbital_drop'))

        # Cross-source dedup: banner on middleNotification echoed to logPanel 4s later must NOT double-speak or duplicate history.
        mon = ShipComputerMonitor()
        mon.update(ShipComputerSnapshot(log_last_index=10, validated=True), now_mono=1.0)
        a1 = mon.update(
            ShipComputerSnapshot(log_last_index=10, middle_notification='Supercruise assist active', validated=True),
            now_mono=2.0,
        )
        self.assertEqual([t for t, _, _ in a1], ['Supercruise assist active'])
        a2 = mon.update(
            ShipComputerSnapshot(log_last_index=11, new_log_entries=('Supercruise assist active',), validated=True),
            now_mono=6.0,
        )
        self.assertEqual(a2, [])
        self.assertEqual(mon.recent_messages(), ('Supercruise assist active',))

    def test_fsd_cancel_reasons_pad_blocking_glide_fail_sgenbleed_and_online_suppression(self):
        # 1. Exact FSD cancellation reason is spoken verbatim with proper priority
        obs = translate_ship_computer_message(
            'Frame shift cancelled: Destination target obscured', source='right',
        )
        self.assertIsNotNone(obs)
        self.assertEqual(obs[0], 'Frame shift cancelled: Destination target obscured')
        self.assertGreaterEqual(obs[1], 75)
        self.assertEqual(obs[2], 'sc:target_obscured')

        fuel = translate_ship_computer_message(
            'Frame shift cancelled: Jump exceeds drive fuel use limit', source='right',
        )
        self.assertIsNotNone(fuel)
        self.assertEqual(fuel[0], 'Frame shift cancelled: Jump exceeds drive fuel use limit')
        self.assertEqual(fuel[2], 'sc:jump_fuel_limit')

        custom = translate_ship_computer_message(
            'Frame shift cancelled: Custom test block', source='right',
        )
        self.assertIsNotNone(custom)
        self.assertEqual(custom[0], 'Frame shift cancelled: Custom test block')

        # 2. False-positive cooldown/duplicate lines suppressed
        self.assertIsNone(translate_ship_computer_message('Frame shift online', source='log'))
        self.assertIsNone(translate_ship_computer_message('Frame shift drive online', source='log'))
        self.assertIsNone(translate_ship_computer_message('Shields offline', source='log'))

        # 3. Glide failures, landing pad blocking fine/bounty, and [SGenBleed] bracket stripping
        g_shallow = translate_ship_computer_message('Glide Failed, Too Shallow', source='right')
        self.assertEqual(g_shallow[:3], ('Glide Failed, Too Shallow', 75, 'sc:glide_failed'))
        g_steep = translate_ship_computer_message('Glide Failed, Too Steep', source='right')
        self.assertEqual(g_steep[:3], ('Glide Failed, Too Steep', 75, 'sc:glide_failed'))
        g_abort = translate_ship_computer_message('Glide Aborting', source='right')
        self.assertEqual(g_abort[:3], ('Glide Aborting', 75, 'sc:glide_aborted'))

        pad_fine = translate_ship_computer_message('Fine gained: blocking landing pad', source='log')
        self.assertEqual(pad_fine[:3], ('Fine gained: blocking landing pad', 85, 'sc:pad_fine'))
        pad_bounty = translate_ship_computer_message('Bounty gained: blocking landing pad', source='log')
        self.assertEqual(pad_bounty[:3], ('Bounty gained: blocking landing pad', 90, 'sc:pad_bounty'))

        sgen = translate_ship_computer_message('[SGenBleed] Shield Generator Attack', source='right')
        self.assertIsNotNone(sgen)
        self.assertEqual(sgen[:3], ('Shield Generator Attack', 85, 'sc:sgen_attack'))

    def test_sco_and_supercruise_assist_hud_verbatim_and_classification(self):
        sco_on = translate_ship_computer_message('Supercruise Overcharge Active', source='right')
        self.assertEqual(sco_on[:3], ('Supercruise Overcharge Active', 75, 'sc:sco_active'))

        sco_off = translate_ship_computer_message('Supercruise Overcharge Disengaged', source='log')
        self.assertEqual(sco_off[:3], ('Supercruise Overcharge Disengaged', 60, 'sc:sco_off'))

        sca_thr = translate_ship_computer_message('Supercruise Assist: Throttle to Blue Zone', source='middle')
        self.assertEqual(sca_thr[:3], ('Supercruise Assist: Throttle to Blue Zone', 65, 'sc:sc_assist_throttle'))

        sca_orb = translate_ship_computer_message('Orbit Established', source='right')
        self.assertEqual(sca_orb[:3], ('Orbit Established', 65, 'sc:orbit_established'))

        sca_off = translate_ship_computer_message('Supercruise Assist Deactivated', source='log')
        self.assertEqual(sca_off[:3], ('Supercruise Assist Deactivated', 60, 'sc:sc_assist_off'))

    def test_english_parity_fallback_alarms_life_support_and_summary_chrome(self):
        with use_language('en'):
            mon = ShipComputerMonitor()
            self.assertEqual(
                mon.format_recent_summary(),
                'No recent ship computer messages or live module faults',
            )
            mon.update(ShipComputerSnapshot(log_last_index=1, validated=True), now_mono=1.0)

            # Integer fallback alarms when alarm_text is empty
            a_alarms = mon.update(
                ShipComputerSnapshot(
                    log_last_index=1,
                    missile_alarm_state=1,
                    proximity_alarm_state=1,
                    navigation_alarm_state=1,
                    validated=True,
                ),
                now_mono=2.0,
            )
            self.assertEqual(
                [t for t, _, _ in a_alarms],
                ['Incoming missile warning', 'Proximity warning', 'Navigation warning'],
            )

            # Emergency oxygen fallback wrapper in English when life_support_label is blank
            a_o2 = mon.update(
                ShipComputerSnapshot(
                    log_last_index=1,
                    life_support_visible=True,
                    life_support_time='2:15',
                    validated=True,
                ),
                now_mono=3.0,
            )
            self.assertEqual([t for t, _, _ in a_o2], ['Emergency oxygen active, 2:15 remaining'])
            a_o2_rem = mon.update(
                ShipComputerSnapshot(
                    log_last_index=1,
                    life_support_visible=True,
                    life_support_time='1:58',
                    validated=True,
                ),
                now_mono=20.0,
            )
            self.assertEqual([t for t, _, _ in a_o2_rem], ['Emergency oxygen 1:58 remaining'])

            # Power capacity exceeded fault renders in English
            mon.update(
                ShipComputerSnapshot(
                    log_last_index=2,
                    new_log_entries=('Power capacity exceeded',),
                    validated=True,
                ),
                now_mono=25.0,
            )
            self.assertIn('Modules disabled (power capacity exceeded)', mon.runtime_module_faults())
            self.assertIn('Live module faults:', mon.format_recent_summary())

    def test_clean_objective_text_preserves_keybinding_brackets_and_rejects_placeholders(self):
        self.assertEqual(clean_objective_text('  [I] to pitch\r\n'), '[I] to pitch')
        self.assertEqual(clean_objective_text('[A] to yaw'), '[A] to yaw')
        self.assertEqual(clean_objective_text('[.] to roll'), '[.] to roll')
        self.assertEqual(clean_objective_text('[SPACE] to boost'), '[SPACE] to boost')
        self.assertIsNone(clean_objective_text('$Tutorial_Step_01;'))
        self.assertIsNone(clean_objective_text('&placeholder'))
        self.assertIsNone(clean_objective_text('bad\0text'))
        self.assertIsNone(clean_objective_text('   '))

    def test_tutorial_objectives_lifecycle_and_repeat_summary_ko_and_en(self):
        base_objs = (
            {'label': 'Controlling your ship: Orientation', 'is_child': False, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
            {'label': '[I] to pitch', 'is_child': True, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
            {'label': '[A] to yaw', 'is_child': True, 'progress': '0/2',
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
            {'label': '[.] to roll', 'is_child': True, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
        )
        for lang, prefix, done_word, fail_word, next_word, empty_msg in (
            ('ko', '목표:', '완료', '실패', '다음 단계:', '현재 진행 중인 목표나 튜토리얼 안내가 없습니다'),
            ('en', 'Objectives:', 'completed', 'failed', 'Next step:', 'No active objectives or tutorial prompts'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = ShipComputerMonitor()
                self.assertEqual(mon.format_objectives_summary(), empty_msg)

                # Initial appearance announces parent + steps with [I]/[A]/[.] brackets intact.
                a1 = mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=base_objs, validated=True),
                    now_mono=1.0,
                )
                self.assertEqual(len(a1), 1)
                self.assertTrue(a1[0][0].startswith(prefix))
                self.assertIn('Controlling your ship: Orientation', a1[0][0])
                self.assertIn('[I] to pitch', a1[0][0])
                self.assertIn('[A] to yaw (0/2)', a1[0][0])
                self.assertIn('[.] to roll', a1[0][0])

                # Repeat snapshot produces zero duplicates.
                self.assertEqual(
                    mon.update(
                        ShipComputerSnapshot(log_last_index=0, objectives=base_objs, validated=True),
                        now_mono=2.0,
                    ),
                    [],
                )

                # Progress delta + step completion + failure + newly added sub-step.
                updated_objs = (
                    dict(base_objs[0]),
                    {**base_objs[1], 'succeeded': True},
                    {**base_objs[2], 'progress': '1/2'},
                    {**base_objs[3], 'failed': True},
                    {'label': '[X] to zero throttle', 'is_child': True, 'progress': None,
                     'time_remaining': '0:45', 'outcome': None, 'succeeded': False, 'failed': False},
                )
                a2 = mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=updated_objs, validated=True),
                    now_mono=3.0,
                )
                texts2 = [t for t, _, _ in a2]
                self.assertIn(f'[I] to pitch, {done_word}', texts2)
                self.assertIn('[A] to yaw, 1/2', texts2)
                self.assertIn(f'[.] to roll, {fail_word}', texts2)
                self.assertIn(f'{next_word} [X] to zero throttle', texts2)

                # On-demand summary includes status annotations and remaining time.
                summary = mon.format_objectives_summary()
                self.assertIn(f'[I] to pitch, {done_word}', summary)
                self.assertIn('0:45', summary)
                self.assertIn('[X] to zero throttle', summary)

                # Sub-step vanishing while parent remains (live Elite tutorial behavior) announces completion + remaining.
                after_vanish = (
                    dict(base_objs[0]),
                    {**base_objs[1], 'succeeded': True},
                    {**base_objs[2], 'progress': '1/2'},
                    {**base_objs[3], 'failed': True},
                )
                a_vanish = mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=after_vanish, validated=True),
                    now_mono=3.5,
                )
                self.assertEqual(len(a_vanish), 1)
                self.assertIn(f'[X] to zero throttle, {done_word}', a_vanish[0][0])
                self.assertIn('[A] to yaw (1/2)', a_vanish[0][0])

                # Transition to a brand-new parent objective announces the new stage cleanly.
                next_stage = (
                    {'label': 'Travel: Supercruise', 'is_child': False, 'progress': None,
                     'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
                    {'label': '[J] to engage Frame Shift Drive', 'is_child': True, 'progress': None,
                     'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
                )
                a3 = mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=next_stage, validated=True),
                    now_mono=4.0,
                )
                self.assertEqual(len(a3), 1)
                self.assertIn('Travel: Supercruise', a3[0][0])
                self.assertIn('[J] to engage Frame Shift Drive', a3[0][0])

                # Clearing objectives resets active summary.
                self.assertEqual(
                    mon.update(ShipComputerSnapshot(log_last_index=0, objectives=(), validated=True), now_mono=5.0),
                    [],
                )
                self.assertEqual(mon.format_objectives_summary(), empty_msg)
                mon.reset()
                self.assertEqual(mon.active_objectives(), ())

    def test_headlocked_text_and_tutorial_app_deduplication(self):
        mon = ShipComputerMonitor()
        # Simultaneous matching objective + headlocked prompt must NOT double-speak the same phrase.
        objs = (
            {'label': 'UNDOCKING', 'is_child': False, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
            {'label': 'SELECT AUTO LAUNCH TO BEGIN', 'is_child': True, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
        )
        a1 = mon.update(
            ShipComputerSnapshot(
                log_last_index=0,
                objectives=objs,
                headlocked_text='Select AUTO LAUNCH to begin',
                validated=True,
            ),
            now_mono=1.0,
        )
        self.assertEqual(len(a1), 1)
        self.assertIn('UNDOCKING', a1[0][0])
        self.assertIn('SELECT AUTO LAUNCH TO BEGIN', a1[0][0])
        # Summary also omits duplicate headlocked text matching an objective label.
        self.assertEqual(mon.format_objectives_summary().lower().count('select auto launch to begin'), 1)

        # Distinct headlocked prompt speaks on its own.
        a2 = mon.update(
            ShipComputerSnapshot(
                log_last_index=0,
                objectives=(),
                headlocked_text='Press [SPACE] to continue',
                validated=True,
            ),
            now_mono=2.0,
        )
        self.assertEqual([t for t, _, _ in a2], ['Press [SPACE] to continue'])
        # Repeat while still visible stays quiet.
        self.assertEqual(
            mon.update(
                ShipComputerSnapshot(
                    log_last_index=0,
                    headlocked_text='Press [SPACE] to continue',
                    validated=True,
                ),
                now_mono=3.0,
            ),
            [],
        )
        # Training Simulation TutorialApp checklist & control info.
        a3 = mon.update(
            ShipComputerSnapshot(
                log_last_index=0,
                tutorial_checklist=('Basic Flight', 'Pitch: [I]/[K]', 'Yaw: [A]/[D]'),
                tutorial_control_info='Pitch Up, [I]',
                validated=True,
            ),
            now_mono=4.0,
        )
        texts3 = [t for t, _, _ in a3]
        self.assertTrue(any('훈련 안내:' in t and 'Pitch: [I]/[K]' in t for t in texts3))
        self.assertIn('Pitch Up, [I]', texts3)

    def test_objectives_hotkey_mapping_gate_and_help_texts(self):
        self.assertEqual(FLIGHT_HOTKEY_MAP.get('o'), 'objectives')
        gate = DashboardKeyGate()
        # Hold Left Alt (0xA4) and press 'O' (0x4F)
        gate.handle_key(0xA4, True)
        self.assertTrue(gate.handle_key(0x4F, True))
        self.assertEqual(gate.commands.get_nowait(), 'hud:objectives')
        gate.handle_key(0x4F, False)
        gate.handle_key(0xA4, False)

        with use_language('ko'):
            self.assertIn('왼쪽 Alt+O', dashboard_help_text())
            self.assertIn('왼쪽 Alt + O', shortcut_help_text())
        with use_language('en'):
            self.assertIn('Left Alt+O', dashboard_help_text())
            self.assertIn('Left Alt + O', shortcut_help_text())

        snap = ShipComputerSnapshot(
            objectives=({'label': '[I] to pitch', 'is_child': True, 'progress': None,
                         'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},),
            headlocked_text='Select AUTO LAUNCH to begin',
            tutorial_checklist=('Pitch: [I]',),
            tutorial_control_info='Pitch Up',
            validated=True,
        )
        rec = snap.to_record()
        self.assertEqual(rec['objectives'][0]['label'], '[I] to pitch')
        self.assertEqual(rec['headlocked_text'], 'Select AUTO LAUNCH to begin')
        self.assertEqual(rec['tutorial_checklist'], ['Pitch: [I]'])
        self.assertEqual(rec['tutorial_control_info'], 'Pitch Up')

    def test_scaleform_readers_for_objectives_headlocked_and_tutorial_app(self):
        # Verify _read_headlocked_text_app strictly gates hidden displayBox (no stale text leak).
        graph = SimpleNamespace(
            nodes={0x100: {'own_visible': True}},
            from_display=lambda addr, slot: {'as3': addr, 'display': addr, 'owner_slot': slot},
            menu=SimpleNamespace(children=lambda node: node.get('_children', [])),
        )
        content_ref = {'id': 'content', 'own_visible': True}
        hidden_db = {'id': 'db_hidden', 'own_visible': False}
        visible_db = {'id': 'db_visible', 'own_visible': True}
        intr_ref = {'id': 'intr', 'own_visible': True}

        def fake_ref_hidden(_g, parent, field, _c, **_kw):
            if field == 'content':
                return content_ref
            if field == 'displayBox':
                return hidden_db
            if field == 'interior':
                return intr_ref
            return None

        with mock.patch.object(sf, '_read_reference_fast', side_effect=fake_ref_hidden), \
             mock.patch.object(sf, '_read_text_ref', return_value='[MOUSE 3] to exit head look mode'):
            self.assertIsNone(sf._read_headlocked_text_app(graph, {'id': 'root'}, 0x100, None))

        def fake_ref_visible(_g, parent, field, _c, **_kw):
            if field == 'content':
                return content_ref
            if field == 'displayBox':
                return visible_db
            if field == 'interior':
                return intr_ref
            return None

        with mock.patch.object(sf, '_read_reference_fast', side_effect=fake_ref_visible), \
             mock.patch.object(sf, '_read_text_ref', return_value='Select AUTO LAUNCH to begin'):
            self.assertEqual(
                sf._read_headlocked_text_app(graph, {'id': 'root'}, 0x100, None),
                'Select AUTO LAUNCH to begin',
            )

        # Verify _read_objectives_panel skips ScrollPaneSkin and native Sprites, reads ObjectiveItemRenderers.
        item1_node = {'address': 0x201, 'owner_slot': 1, 'kind': 'container', 'own_visible': True}
        item2_node = {'address': 0x202, 'owner_slot': 2, 'kind': 'container', 'own_visible': True}
        sprite_node = {'address': 0x203, 'owner_slot': 3, 'kind': 'container', 'own_visible': True}
        scroll_node = {'address': 0x204, 'owner_slot': 4, 'kind': 'container', 'own_visible': True, '_children': [item2_node]}
        box_node = {'address': 0x200, 'owner_slot': 0, 'kind': 'container', 'own_visible': True,
                    '_children': [scroll_node, sprite_node, item1_node, item2_node]}

        def fake_obj_ref(_g, parent, field, _c, **_kw):
            pid = parent.get('as3') if isinstance(parent, dict) else None
            if field == 'notificationPanelStack':
                return {'as3': 1, 'own_visible': True}
            if field == 'objectivesPanel':
                return {'as3': 2, 'own_visible': True}
            if field == '_dataPane':
                return {'as3': 3, 'own_visible': True, 'display': 0x200}
            if field == 'childIcon':
                return {'own_visible': (pid == 0x202)}
            if field == 'successIcon':
                return {'own_visible': (pid == 0x202)}
            if field == 'failureIcon':
                return {'own_visible': False}
            if field == 'progressCounter':
                return {'own_visible': False}
            return None

        def fake_cls(_g, obj, _c):
            addr = obj['as3']
            if addr == 0x200:
                return 'core.components::VDataPane'
            if addr == 0x204:
                return 'elite.skins::ScrollPaneSkin'
            if addr == 0x203:
                raise ValueError('classname_traits_type_unverified')
            if addr in (0x201, 0x202):
                return 'components.notificationPanels::ObjectiveItemRenderer'
            return None

        def fake_text(_g, obj, field, _c):
            if field == 'labelField':
                return 'Controlling your ship: Orientation' if obj['as3'] == 0x201 else '[I] to pitch'
            return None

        with mock.patch.object(sf, '_read_reference_fast', side_effect=fake_obj_ref), \
             mock.patch.object(sf, '_display_node_for_ref', return_value=box_node), \
             mock.patch.object(sf, '_cached_class_name', side_effect=fake_cls), \
             mock.patch.object(sf, '_read_text_ref', side_effect=fake_text):
            items = sf._read_objectives_panel(graph, {'as3': 0}, None)
            self.assertEqual(len(items), 2)
            self.assertEqual(items[0]['label'], 'Controlling your ship: Orientation')
            self.assertFalse(items[0]['is_child'])
            self.assertEqual(items[1]['label'], '[I] to pitch')
            self.assertTrue(items[1]['is_child'])
            self.assertTrue(items[1]['succeeded'])

    def test_prox_clear_impact_tracking_and_merged_objective_transition_ko_en(self):
        for lang, clear_txt, merged_done, merged_next in (
            ('ko', '근접 경고 해제', '완료', '다음 단계:'),
            ('en', 'Proximity clear', 'completed', 'Next step:'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = ShipComputerMonitor()
                mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=0.0)
                self.assertFalse(mon.proximity_active())
                self.assertFalse(mon.recent_impact(now_mono=0.0))

                # Brief (<2s) proximity flash must NOT announce Proximity clear.
                mon.update(ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=1, validated=True), now_mono=1.0)
                self.assertTrue(mon.proximity_active())
                self.assertEqual(
                    mon.update(ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=0, validated=True), now_mono=1.8),
                    [],
                )
                self.assertEqual(
                    mon.update(ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=0, validated=True), now_mono=2.4),
                    [],
                )

                # Sustained (>=2s) proximity followed by 2 consecutive clear polls announces Proximity clear once.
                mon.update(ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=2, validated=True), now_mono=10.0)
                mon.update(ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=2, validated=True), now_mono=12.5)
                self.assertEqual(
                    mon.update(ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=0, validated=True), now_mono=13.0),
                    [],
                )
                a_clr = mon.update(
                    ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=0, validated=True),
                    now_mono=13.9,
                )
                self.assertEqual([t for t, _, _ in a_clr], [clear_txt])
                self.assertFalse(mon.proximity_active())

                # Impact updates recent_impact() window.
                mon.update(
                    ShipComputerSnapshot(log_last_index=1, new_log_entries=('Impact',), validated=True),
                    now_mono=20.0,
                )
                self.assertTrue(mon.recent_impact(now_mono=22.0, within_s=4.0))
                self.assertFalse(mon.recent_impact(now_mono=25.0, within_s=4.0))

                # Simultaneous vanished step + new step with trailing colon merges into ONE clean utterance.
                s1 = (
                    {'label': 'Navigate through the course', 'is_child': False, 'progress': None,
                     'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
                    {'label': 'Fly through the first checkpoint', 'is_child': True, 'progress': None,
                     'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
                )
                s2 = (
                    dict(s1[0]),
                    {'label': 'Checkpoint:', 'is_child': True, 'progress': '1 /21',
                     'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
                )
                s3 = (
                    dict(s1[0]),
                    {'label': 'Checkpoint:', 'is_child': True, 'progress': '2 /21',
                     'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
                )
                mon.update(ShipComputerSnapshot(log_last_index=1, objectives=s1, validated=True), now_mono=30.0)
                a_merge = mon.update(ShipComputerSnapshot(log_last_index=1, objectives=s2, validated=True), now_mono=31.0)
                self.assertEqual(len(a_merge), 1)
                self.assertIn(f'Fly through the first checkpoint, {merged_done}', a_merge[0][0])
                self.assertIn(f'{merged_next} Checkpoint: 1 /21', a_merge[0][0])
                # Progress delta on trailing-colon label formats cleanly without 'Checkpoint:, 2 /21'.
                a_prog = mon.update(ShipComputerSnapshot(log_last_index=1, objectives=s3, validated=True), now_mono=32.0)
                self.assertEqual([t for t, _, _ in a_prog], ['Checkpoint: 2 /21'])

    def test_transient_banner_objective_cache_and_ttl_ko_en(self):
        objs = (
            {'label': 'Docking Tutorial', 'is_child': False, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
            {'label': 'Approach Pad 16', 'is_child': True, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
        )
        for lang, empty_msg, prefix in (
            ('ko', '현재 진행 중인 목표나 튜토리얼 안내가 없습니다', '목표:'),
            ('en', 'No active objectives or tutorial prompts', 'Objectives:'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = ShipComputerMonitor(objectives_cache_ttl_s=180.0)
                # Brand-new monitor with never-seen objectives still reports empty.
                self.assertEqual(mon.format_objectives_summary(), empty_msg)

                # Seed active objectives.
                a1 = mon.update(ShipComputerSnapshot(log_last_index=0, objectives=objs, validated=True), now_mono=10.0)
                self.assertEqual(len(a1), 1)
                self.assertIn('Approach Pad 16', a1[0][0])

                # Transient PERIMETER / PROX / IMPACT / WARNING banner temporarily hides ObjectivesPanel.
                for idx, snap_banner in enumerate((
                    ShipComputerSnapshot(log_last_index=0, objectives=(), middle_notification='PERIMETER', validated=True),
                    ShipComputerSnapshot(log_last_index=0, objectives=(), alarm_text='PROX', proximity_alarm_state=1, validated=True),
                    ShipComputerSnapshot(log_last_index=0, objectives=(), flight_alarm_text='IMPACT', validated=True),
                    ShipComputerSnapshot(log_last_index=0, objectives=(), right_notification='WARNING', validated=True),
                ), start=1):
                    mon.update(snap_banner, now_mono=10.0 + idx * 2.0)
                    summary = mon.format_objectives_summary()
                    self.assertTrue(summary.startswith(prefix), summary)
                    self.assertIn('Approach Pad 16', summary)

                # Explicit snapshot objectives override cached objectives.
                explicit_snap = ShipComputerSnapshot(
                    objectives=({'label': 'New Explicit Objective', 'is_child': False, 'progress': None,
                                 'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},),
                    validated=True,
                )
                self.assertIn('New Explicit Objective', mon.format_objectives_summary(snapshot=explicit_snap))

                # Objectives reappearing unchanged after banner must NOT re-announce duplicates.
                self.assertEqual(
                    mon.update(ShipComputerSnapshot(log_last_index=0, objectives=objs, validated=True), now_mono=22.0),
                    [],
                )

                # Staleness TTL (> 180s) expires cache.
                mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=(), middle_notification='WARNING', validated=True),
                    now_mono=25.0,
                )
                self.assertIn('Approach Pad 16', mon.format_objectives_summary(now_mono=150.0))
                self.assertEqual(mon.format_objectives_summary(now_mono=210.0), empty_msg)

                # Docked with absent objectives clears cache immediately.
                mon.update(ShipComputerSnapshot(log_last_index=0, objectives=objs, validated=True), now_mono=220.0)
                mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=(), middle_notification='PROX', validated=True),
                    now_mono=222.0,
                )
                self.assertIn('Approach Pad 16', mon.format_objectives_summary())
                mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=(), validated=True),
                    docked=True,
                    now_mono=225.0,
                )
                self.assertEqual(mon.format_objectives_summary(), empty_msg)

                # reset() clears cached objectives immediately.
                mon.update(ShipComputerSnapshot(log_last_index=0, objectives=objs, validated=True), now_mono=230.0)
                mon.update(
                    ShipComputerSnapshot(log_last_index=0, objectives=(), middle_notification='PERIMETER', validated=True),
                    now_mono=232.0,
                )
                self.assertIn('Approach Pad 16', mon.format_objectives_summary())
                mon.reset()
                self.assertEqual(mon.format_objectives_summary(), empty_msg)

    def test_headlocked_bracket_normalization_and_duplicate_bracket_dedup(self):
        # Repeated adjacent bracket tokens collapse cleanly while distinct brackets remain intact.
        self.assertEqual(clean_objective_text('Press [I] [I] to pitch'), 'Press [I] to pitch')
        self.assertEqual(clean_objective_text('Press [SPACE]  [space] to boost'), 'Press [SPACE] to boost')
        self.assertEqual(clean_objective_text('Use [I] and [K] to pitch'), 'Use [I] and [K] to pitch')

        mon = ShipComputerMonitor()
        objs = (
            {'label': 'Orientation', 'is_child': False, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
            {'label': 'Use [I] and [K] to pitch', 'is_child': True, 'progress': None,
             'time_remaining': None, 'outcome': None, 'succeeded': False, 'failed': False},
        )
        # Headlocked 'Use I and K to pitch' matches active objective 'Use [I] and [K] to pitch' -> suppressed!
        a1 = mon.update(
            ShipComputerSnapshot(
                log_last_index=0,
                objectives=objs,
                headlocked_text='Use I and K to pitch',
                validated=True,
            ),
            now_mono=1.0,
        )
        self.assertEqual(len(a1), 1)
        self.assertIn('Use [I] and [K] to pitch', a1[0][0])
        summary = mon.format_objectives_summary()
        self.assertEqual(summary.lower().count('to pitch'), 1)

        # Substring headlocked prompt 'Use I and K' matching active objective is also suppressed.
        a2 = mon.update(
            ShipComputerSnapshot(
                log_last_index=0,
                objectives=objs,
                headlocked_text='Use I and K',
                validated=True,
            ),
            now_mono=2.0,
        )
        self.assertEqual(a2, [])

        # Standalone headlocked prompt transitioning between '[I] and [K]' and 'I and K' does not double-speak.
        mon.update(ShipComputerSnapshot(log_last_index=0, objectives=(), validated=True), now_mono=3.0)
        a3 = mon.update(
            ShipComputerSnapshot(
                log_last_index=0,
                objectives=(),
                headlocked_text='Use [I] [I] and [K]',
                validated=True,
            ),
            now_mono=4.0,
        )
        self.assertEqual([t for t, _, _ in a3], ['Use [I] and [K]'])
        a4 = mon.update(
            ShipComputerSnapshot(
                log_last_index=0,
                objectives=(),
                headlocked_text='Use I and K',
                validated=True,
            ),
            now_mono=5.0,
        )
        self.assertEqual(a4, [])

    def test_tutorial_app_check_item_renderer_fail_closed_completed_and_bracket_dedup(self):
        tick_visible = {'address': 0x311, 'owner_slot': 0x311, 'kind': 'container', 'name': 'tick', 'own_visible': True, '_children': []}
        tick_hidden = {'address': 0x312, 'owner_slot': 0x312, 'kind': 'container', 'name': 'tick', 'own_visible': False, '_children': []}
        checkbox_box = {'address': 0x313, 'owner_slot': 0x313, 'kind': 'container', 'name': 'checkbox', 'own_visible': True, '_children': []}

        item_done_child = {'address': 0x301, 'owner_slot': 0x301, 'kind': 'container', 'own_visible': True, '_children': [tick_visible]}
        item_unchecked = {'address': 0x302, 'owner_slot': 0x302, 'kind': 'container', 'own_visible': True, '_children': [tick_hidden, checkbox_box]}
        item_done_bool = {'address': 0x303, 'owner_slot': 0x303, 'kind': 'container', 'own_visible': True, '_children': []}
        item_dup_bracket = {'address': 0x304, 'owner_slot': 0x304, 'kind': 'container', 'own_visible': True, '_children': []}
        cp_node = {
            'address': 0x300, 'owner_slot': 0x300, 'kind': 'container', 'own_visible': True,
            '_children': [item_done_child, item_unchecked, item_done_bool, item_dup_bracket],
        }
        graph = SimpleNamespace(
            nodes={0x100: {'own_visible': True}},
            from_display=lambda addr, slot: {'as3': addr, 'display': addr, 'owner_slot': slot},
            menu=SimpleNamespace(children=lambda node: node.get('_children', [])),
        )
        content_ref = {'as3': 1, 'own_visible': True}
        cp_ref = {'as3': 2, 'own_visible': True, 'display': 0x300}

        def fake_ref(_g, parent, field, _c, **_kw):
            if field == '_content':
                return content_ref
            if field == 'checklistPanel':
                return cp_ref
            return None

        def fake_cls(_g, obj, _c):
            if obj['as3'] in (0x301, 0x302, 0x303, 0x304):
                return 'components::CheckItemRenderer'
            return 'flash.display::MovieClip'

        def fake_text(_g, obj, field, _c):
            aid = obj['as3']
            if aid == 2 and field == 'titleField':
                return 'Pre-Flight Check'
            if aid == 0x301:
                return 'Pitch Up' if field == 'labelField' else '[I]'
            if aid == 0x302:
                return 'Yaw Left' if field == 'labelField' else '[A]'
            if aid == 0x303:
                return 'Roll Right' if field == 'labelField' else '[.]'
            if aid == 0x304:
                return 'Boost [SPACE] [SPACE]' if field == 'labelField' else '[SPACE]'
            return None

        def fake_field(_g, obj, fld, kind, _c):
            if obj['as3'] == 0x303 and fld == '_checked' and kind == 'boolean':
                return True
            return None

        with mock.patch.object(sf, '_read_reference_fast', side_effect=fake_ref), \
             mock.patch.object(sf, '_display_node_for_ref', return_value=cp_node), \
             mock.patch.object(sf, '_cached_class_name', side_effect=fake_cls), \
             mock.patch.object(sf, '_read_text_ref', side_effect=fake_text), \
             mock.patch.object(sf, '_read_field_fast', side_effect=fake_field):
            with use_language('ko'):
                chk_ko, _ = sf._read_tutorial_app(graph, {'as3': 0}, 0x100, None)
            with use_language('en'):
                chk_en, _ = sf._read_tutorial_app(graph, {'as3': 0}, 0x100, None)

        self.assertEqual(
            chk_ko,
            ('Pre-Flight Check', 'Pitch Up: [I], 완료', 'Yaw Left: [A]', 'Roll Right: [.], 완료', 'Boost [SPACE]'),
        )
        self.assertEqual(
            chk_en,
            ('Pre-Flight Check', 'Pitch Up: [I], completed', 'Yaw Left: [A]', 'Roll Right: [.], completed', 'Boost [SPACE]'),
        )

    def test_prox_and_impact_speech_fatigue_relief_with_proximity_audio_active_ko_en(self):
        for lang, warn_txt, danger_txt, clear_txt in (
            ('ko', '근접 충돌 경고', '근접 충돌 위험', '근접 경고 해제'),
            ('en', 'Proximity warning', 'Proximity danger', 'Proximity clear'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = ShipComputerMonitor(repeat_cooldown_s=6.0)
                mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=0.0)

                # Initial Level 1 entry speaks once
                a1 = mon.update(
                    ShipComputerSnapshot(log_last_index=0, proximity_alarm_state=1, validated=True),
                    proximity_audio_active=True,
                    now_mono=1.0,
                )
                self.assertEqual([t for t, _, _ in a1], [warn_txt])

                # Flashing mid-proximity PROX banners/logs at Level 1 are suppressed while Synthizer tick is active
                self.assertEqual(
                    mon.update(
                        ShipComputerSnapshot(log_last_index=0, alarm_text='PROX', proximity_alarm_state=1, validated=True),
                        proximity_audio_active=True,
                        now_mono=2.0,
                    ),
                    [],
                )
                mon.update(
                    ShipComputerSnapshot(log_last_index=0, alarm_text=None, proximity_alarm_state=1, validated=True),
                    proximity_audio_active=True,
                    now_mono=5.0,
                )
                self.assertEqual(
                    mon.update(
                        ShipComputerSnapshot(log_last_index=1, new_log_entries=('Prox',), alarm_text='PROX', proximity_alarm_state=1, validated=True),
                        proximity_audio_active=True,
                        now_mono=10.0,
                    ),
                    [],
                )

                # Escalation Level 1 -> Level 2 speaks danger cue immediately
                a_esc = mon.update(
                    ShipComputerSnapshot(log_last_index=1, alarm_text='PROX', proximity_alarm_state=2, validated=True),
                    proximity_audio_active=True,
                    now_mono=11.0,
                )
                self.assertEqual([t for t, _, _ in a_esc], [danger_txt])

                # Further Level 2 PROX flashes stay silent
                mon.update(
                    ShipComputerSnapshot(log_last_index=1, alarm_text=None, proximity_alarm_state=2, validated=True),
                    proximity_audio_active=True,
                    now_mono=12.0,
                )
                self.assertEqual(
                    mon.update(
                        ShipComputerSnapshot(log_last_index=1, alarm_text='PROX', proximity_alarm_state=2, validated=True),
                        proximity_audio_active=True,
                        now_mono=20.0,
                    ),
                    [],
                )

                # Initial IMPACT speaks once; repeated mid-proximity IMPACT flashes are suppressed while recent_impact updates
                a_imp1 = mon.update(
                    ShipComputerSnapshot(log_last_index=1, flight_alarm_text='IMPACT', proximity_alarm_state=2, validated=True),
                    proximity_audio_active=True,
                    now_mono=21.0,
                )
                self.assertEqual([t for t, _, _ in a_imp1], ['IMPACT'])
                mon.update(
                    ShipComputerSnapshot(log_last_index=1, flight_alarm_text=None, proximity_alarm_state=2, validated=True),
                    proximity_audio_active=True,
                    now_mono=22.0,
                )
                self.assertEqual(
                    mon.update(
                        ShipComputerSnapshot(log_last_index=2, new_log_entries=('Impact',), flight_alarm_text='IMPACT', proximity_alarm_state=2, validated=True),
                        proximity_audio_active=True,
                        now_mono=30.0,
                    ),
                    [],
                )
                self.assertTrue(mon.recent_impact(now_mono=31.0, within_s=4.0))

                # Sustained PROX release alert still fires cleanly on 2 consecutive clear polls and re-arms next episode
                self.assertEqual(
                    mon.update(
                        ShipComputerSnapshot(log_last_index=2, proximity_alarm_state=0, validated=True),
                        proximity_audio_active=True,
                        now_mono=31.0,
                    ),
                    [],
                )
                a_clr = mon.update(
                    ShipComputerSnapshot(log_last_index=2, proximity_alarm_state=0, validated=True),
                    proximity_audio_active=True,
                    now_mono=31.6,
                )
                self.assertEqual([t for t, _, _ in a_clr], [clear_txt])

                # Fresh episode after clear announces Level 1 entry again
                a_new = mon.update(
                    ShipComputerSnapshot(log_last_index=2, proximity_alarm_state=1, validated=True),
                    proximity_audio_active=True,
                    now_mono=35.0,
                )
                self.assertEqual([t for t, _, _ in a_new], [warn_txt])

    def test_prox_speech_severity_aware_cooldown_when_proximity_audio_disabled_ko_en(self):
        for lang, danger_txt in (
            ('ko', '근접 충돌 위험'),
            ('en', 'Proximity danger'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                # Even with a short repeat_cooldown_s=2.0, Level 1 caution enforces >= 5.0s cooldown.
                mon = ShipComputerMonitor(repeat_cooldown_s=2.0)
                mon.update(ShipComputerSnapshot(log_last_index=0, validated=True), now_mono=0.0)

                a1 = mon.update(
                    ShipComputerSnapshot(log_last_index=0, alarm_text='PROX', proximity_alarm_state=1, validated=True),
                    proximity_audio_active=False,
                    now_mono=1.0,
                )
                self.assertEqual([t for t, _, _ in a1], ['PROX'])

                # Flash off then back on at +3.0s (< 5.0s) -> suppressed!
                mon.update(
                    ShipComputerSnapshot(log_last_index=0, alarm_text=None, proximity_alarm_state=1, validated=True),
                    proximity_audio_active=False,
                    now_mono=2.5,
                )
                self.assertEqual(
                    mon.update(
                        ShipComputerSnapshot(log_last_index=0, alarm_text='PROX', proximity_alarm_state=1, validated=True),
                        proximity_audio_active=False,
                        now_mono=4.0,
                    ),
                    [],
                )

                # Flash off then back on at +5.5s (>= 5.0s) -> allowed!
                mon.update(
                    ShipComputerSnapshot(log_last_index=0, alarm_text=None, proximity_alarm_state=1, validated=True),
                    proximity_audio_active=False,
                    now_mono=5.5,
                )
                a_rep = mon.update(
                    ShipComputerSnapshot(log_last_index=0, alarm_text='PROX', proximity_alarm_state=1, validated=True),
                    proximity_audio_active=False,
                    now_mono=6.5,
                )
                self.assertEqual([t for t, _, _ in a_rep], ['PROX'])

                # Immediate escalation Level 1 -> Level 2 at +0.5s bypasses cooldown!
                a_esc = mon.update(
                    ShipComputerSnapshot(log_last_index=0, alarm_text='PROX', proximity_alarm_state=2, validated=True),
                    proximity_audio_active=False,
                    now_mono=7.0,
                )
                self.assertEqual([t for t, _, _ in a_esc], [danger_txt])

                # Immediate IMPACT transition at +0.5s bypasses cooldown!
                a_imp = mon.update(
                    ShipComputerSnapshot(log_last_index=0, flight_alarm_text='IMPACT', proximity_alarm_state=2, validated=True),
                    proximity_audio_active=False,
                    now_mono=7.5,
                )
                self.assertEqual([t for t, _, _ in a_imp], ['IMPACT'])

    def test_fsd_mass_inhibited_factor_high_priority_survival_callout_ko_en(self):
        # Neutral mass disruption when no nearby ship is confirmed (e.g. near planet/station)
        # vs confirmed nearby ship mass disruption, for both 'by factor of N' and 'by a factor of N'.
        with use_language('ko'):
            sev_ko = translate_ship_computer_message(
                'Frame shift inhibited by factor of 23: disruptive mass',
                source='right',
            )
            self.assertIsNotNone(sev_ko)
            self.assertIn('23배', sev_ko[0])
            self.assertIn('FSD', sev_ko[0])
            self.assertNotIn('대형 함선', sev_ko[0])
            self.assertEqual(sev_ko[1], 92)
            self.assertEqual(sev_ko[2], 'sc:mass_inhibited')

            sev_a_ko = translate_ship_computer_message(
                'FRAME SHIFT CHARGE INHIBITED BY A FACTOR OF 23',
                source='right',
                nearby_ship_confirmed=False,
            )
            self.assertIsNotNone(sev_a_ko)
            self.assertIn('질량 방해 23배', sev_a_ko[0])
            self.assertNotIn('대형 함선', sev_a_ko[0])

            sev_ship_ko = translate_ship_computer_message(
                'Frame shift inhibited by a factor of 23: disruptive mass',
                source='right',
                nearby_ship_confirmed=True,
            )
            self.assertIsNotNone(sev_ship_ko)
            self.assertIn('주변 함선 질량 방해 23배', sev_ship_ko[0])
            self.assertNotIn('대형 함선', sev_ship_ko[0])
            self.assertEqual(sev_ship_ko[1], 92)

            mild_ko = translate_ship_computer_message(
                'Frame shift inhibited by factor of 4: disruptive mass',
                source='right',
            )
            self.assertIsNotNone(mild_ko)
            self.assertIn('4배', mild_ko[0])
            self.assertNotIn('주변 함선', mild_ko[0])
            self.assertEqual(mild_ko[1], 78)
            self.assertEqual(mild_ko[2], 'sc:mass_inhibited')

        with use_language('en'):
            sev_en = translate_ship_computer_message(
                'Frame shift inhibited by factor of 23: disruptive mass',
                source='right',
            )
            self.assertIsNotNone(sev_en)
            self.assertIn('factor of 23', sev_en[0])
            self.assertNotIn('ship', sev_en[0].lower())
            self.assertEqual(sev_en[1], 92)
            self.assertEqual(sev_en[2], 'sc:mass_inhibited')

            sev_ship_en = translate_ship_computer_message(
                'Frame shift inhibited by a factor of 23: disruptive mass',
                source='right',
                nearby_ship_confirmed=True,
            )
            self.assertIsNotNone(sev_ship_en)
            self.assertIn('Nearby ship mass disruption factor of 23', sev_ship_en[0])
            self.assertEqual(sev_ship_en[1], 92)

            mild_en = translate_ship_computer_message(
                'Frame shift inhibited by factor of 4: disruptive mass',
                source='right',
            )
            self.assertIsNotNone(mild_en)
            self.assertIn('factor of 4', mild_en[0])
            self.assertNotIn('ship', mild_en[0].lower())
            self.assertEqual(mild_en[1], 78)
            self.assertEqual(mild_en[2], 'sc:mass_inhibited')

    def test_spurious_impact_and_proximity_suppressed_while_docked_or_loading_but_active_undocked_ko_en(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                mon = ShipComputerMonitor()

                # Before cockpit load settles (suppress_flight_alarms=True), transient "Impact"
                # and proximity/nav/missile alarms never speak, set recent_impact, or pollute history.
                loading_snap = ShipComputerSnapshot(
                    log_last_index=0,
                    new_log_entries=('Impact',),
                    alarm_text='Impact',
                    flight_alarm_text='IMPACT',
                    proximity_alarm_state=2,
                    navigation_alarm_state=1,
                    missile_alarm_state=1,
                    danger_visible=True,
                    validated=True,
                )
                self.assertEqual(
                    mon.update(loading_snap, docked=False, suppress_flight_alarms=True, now_mono=1.0),
                    [],
                )
                self.assertFalse(mon.recent_impact(now_mono=1.5))
                self.assertFalse(mon.proximity_active())
                self.assertEqual(mon.recent_messages(), ())

                # While docked (docked=True), text-based Impact/Proximity across any HUD field
                # stays silent while non-flight objectives still surface normally.
                docked_snap = ShipComputerSnapshot(
                    log_last_index=1,
                    new_log_entries=('Impact', 'Proximity'),
                    middle_notification='Impact',
                    alarm_text='Impact',
                    flight_alarm_text='Proximity',
                    proximity_alarm_state=1,
                    danger_visible=True,
                    headlocked_text='Select AUTO LAUNCH to begin',
                    validated=True,
                )
                docked_alerts = mon.update(docked_snap, docked=True, now_mono=2.0)
                self.assertEqual([k for _, _, k in docked_alerts], ['sc:headlocked'])
                self.assertFalse(mon.recent_impact(now_mono=2.5))
                self.assertFalse(mon.proximity_active())
                self.assertNotIn('Impact', mon.recent_messages())

                # Clear transient loading/docked fields, then enter active undocked flight.
                self.assertEqual(
                    mon.update(ShipComputerSnapshot(log_last_index=1, validated=True), docked=False, now_mono=3.0),
                    [],
                )
                flight_impact = mon.update(
                    ShipComputerSnapshot(
                        log_last_index=1,
                        alarm_text='IMPACT',
                        danger_visible=True,
                        validated=True,
                    ),
                    docked=False,
                    suppress_flight_alarms=False,
                    now_mono=4.0,
                )
                self.assertEqual(flight_impact, [('IMPACT', 85, 'sc:impact')])
                self.assertTrue(mon.recent_impact(now_mono=4.5, within_s=4.0))


if __name__ == '__main__':
    unittest.main()
