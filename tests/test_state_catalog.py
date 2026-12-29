import hashlib
import unittest
from datetime import datetime, timedelta, timezone

from elite_access.accessibility import AccessibilityEngine, NativeSourceContract
from elite_access.assistive_controls import AssistiveController
from elite_access.i18n import use_language
from elite_access.protocol import Observation, ProtocolError, SpeechLease, SpeechMessage


class StateCatalogTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(use_language('ko'))
        self.now = datetime(2026, 11, 4, 1, tzinfo=timezone.utc)
        self.seq = 0
        self.contract = NativeSourceContract('build', 'test-producer', 'a'*64, 'b'*64, frozenset({'menu'}))
        self.engine = AccessibilityEngine(now=lambda: self.now, trusted_native_sources=[self.contract])
        self.controller = AssistiveController(self.engine)

    def observation(self, source, kind, payload, *, received=None, **changes):
        self.seq += 1
        args = dict(build_id='build', session_id='run', seq=self.seq,
                    observed_at=(received or self.now).isoformat(), source=source, kind=kind, payload=payload)
        args.update(changes)
        return Observation(**args)

    def status(self, *, timestamp=None, **values):
        return self.observation('status', 'Status', {'event':'Status',
            'timestamp':(timestamp or self.now).isoformat(), **values})

    def journal(self, event, **values):
        return self.observation('journal', event, {'event':event,'timestamp':self.now.isoformat(),**values})

    def native(self, generation=1, **changes):
        state = dict(screen_id='main', control_id='play', role='button', label='시작',
                     focused=True, visible=True, enabled=True, generation=generation,
                     source='native', observed_at=self.now.isoformat())
        state.update(changes)
        proof = dict(producer_id='test-producer', producer_sha256='a'*64,
                     binding_contract_sha256='b'*64, binding_id='menu', build_id='build',
                     session_id='run', source_kind='runtime-binding', control_id=state['control_id'],
                     control_owner='control', label_owner='label', generation=generation,
                     label_sha256=hashlib.sha256(state['label'].encode()).hexdigest())
        return self.observation('native','semantic_state',{'state':state,'provenance':proof})

    def test_separate_event_and_receive_time_and_detached_query_copy(self):
        event = self.status(timestamp=self.now-timedelta(seconds=3), Flags=1<<24, Fuel={'FuelMain':4.25})
        self.engine.consume(event)
        row = self.engine.read_state('fuel.main')
        self.assertEqual((row.status,row.value,row.unit,row.context),('current',4.25,'톤','ship'))
        self.assertEqual(row.source_timestamp,event.payload['timestamp'])
        self.assertEqual(row.received_timestamp,event.observed_at)
        self.assertEqual(row.evidence[0].seq,event.seq)
        exported = row.to_dict()
        exported['evidence'][0]['value'] = 999
        self.assertEqual(self.engine.read_state('fuel.main').value,4.25)

    def test_repeated_unchanged_status_does_not_renew_evidence_or_expiry(self):
        event = self.status(Flags=1<<24,Fuel={'FuelMain':2})
        self.engine.consume(event)
        before = self.engine.read_state('fuel.main')
        self.now += timedelta(seconds=2)
        duplicate = self.observation('status','Status',event.payload)
        self.engine.consume(duplicate)
        after = self.engine.read_state('fuel.main')
        self.assertEqual(before,after)
        self.now += timedelta(seconds=4)
        self.assertEqual(self.engine.read_state('fuel.main').status,'last_known')
        self.assertEqual(self.engine.read_state('fuel.main').received_timestamp,event.observed_at)
        self.engine.consume(self.status(Flags=1<<24,Fuel={'FuelMain':2}))
        self.assertEqual(self.engine.read_state('fuel.main').status,'current')

    def test_missing_scalar_is_unknown_and_zero_is_a_real_value(self):
        self.engine.consume(self.status(Flags=1<<24,Fuel={'FuelMain':2}))
        self.engine.consume(self.status(Flags=1<<24))
        self.assertEqual(self.engine.read_state('fuel.main').status,'unknown')
        self.assertIsNone(self.engine.read_state('fuel.main').value)
        self.engine.consume(self.status(Flags=0,Flags2=1,Health=0,Oxygen=0))
        self.assertEqual(self.engine.read_state('suit.health').value,0)
        self.assertEqual(self.engine.read_state('suit.oxygen').status,'current')

    def test_unconnected_hud_values_remain_listed_unknown_even_with_warning_flags(self):
        self.engine.consume(self.status(Flags=(1 << 24) | (1 << 20) | (1 << 3)))
        listed = {row.id: row for row in self.engine.list_states('ship')}
        for name in ('flight.speed', 'controls.throttle', 'vehicle.heat', 'vehicle.shield', 'vehicle.hull'):
            row = listed[name]
            self.assertEqual(row.status, 'unknown')
            self.assertIsNone(row.value)
            self.assertIsNone(row.unit)
            self.assertIsNone(row.source)

    def test_vehicle_context_change_drops_vehicle_controls_on_foot(self):
        self.controller.consume(self.status(Flags=1<<24,Pips=[2,8,2],FireGroup=1,Fuel={'FuelMain':8}))
        self.controller.consume(self.status(Flags=0,Flags2=1,Pips=[2,8,2],FireGroup=1,Fuel={'FuelMain':8}))
        for name in ['controls.pips','controls.fire_group','fuel.main']:
            self.assertEqual(self.engine.read_state(name).status,'not_applicable')
        self.controller.verbosity='verbose'
        spoken=' '.join(m.text for m in self.controller.handle_command('repeat'))
        self.assertNotIn('전력 배분',spoken)
        self.assertNotIn('사격 그룹',spoken)
        self.assertNotIn('주 연료',spoken)

    def test_unknown_filter_cannot_invent_actual_vehicle_context(self):
        self.engine.consume(self.status(Flags=0,Fuel={'FuelMain':8}))
        rows={x.id:x for x in self.engine.list_states('ship')}
        self.assertNotIn('suit.health',rows)
        self.assertEqual(rows['fuel.main'].status,'unknown')
        with self.assertRaises(ValueError):self.engine.list_states('guessed-ship')
        with self.assertRaises(KeyError):self.engine.read_state('unregistered.state')

    def test_conflicting_vehicle_bits_do_not_create_foot_warnings(self):
        messages=self.engine.consume(self.status(Flags=1<<24,Flags2=1|(1<<6),Oxygen=.1))
        self.assertNotIn('status:low_oxygen',[m.key for m in messages])
        self.assertEqual(self.engine.read_state('context.vehicle').status,'conflict')
        self.assertEqual(self.engine.read_state('suit.oxygen').status,'conflict')
        self.assertIsNone(self.engine.read_state('suit.oxygen').value)

    def test_position_requires_valid_coordinates_flag(self):
        self.engine.consume(self.status(Flags=1<<24,Latitude=30,Longitude=120,Altitude=100,Heading=90,PlanetRadius=1314723.0))
        self.assertEqual(self.engine.read_state('position.latitude').status,'not_applicable')
        self.assertEqual(self.engine.read_state('position.planet_radius').status,'not_applicable')
        self.engine.consume(self.status(Flags=(1<<24)|(1<<21),Latitude=30,Longitude=120,Altitude=100,Heading=90,PlanetRadius=1314723.0))
        self.assertEqual(self.engine.read_state('position.latitude').value,30)
        self.assertEqual(self.engine.read_state('position.heading').value,90)
        self.assertEqual(self.engine.read_state('position.planet_radius').value,1314723.0)

    def test_journal_explicit_transitions_are_only_briefly_current_without_world_continuity(self):
        self.engine.consume(self.journal('Music',StarSystem='not-a-location'))
        self.assertEqual(self.engine.read_state('location.system').status,'unknown')
        self.engine.consume(self.journal('Location',StarSystem='Sol',Docked=True,StationName='Galileo'))
        self.assertEqual(self.engine.read_state('location.system').value,'Sol')
        self.assertEqual(self.engine.read_state('location.station').value,'Galileo')
        self.now += timedelta(seconds=120)
        row=self.engine.read_state('location.system')
        self.assertEqual(row.status,'last_known')
        self.assertEqual(row.evidence[0].policy,'journal_transition_ttl')
        self.assertIsNotNone(row.expires_at)
        self.engine.consume(self.journal('Undocked'))
        self.assertEqual(self.engine.read_state('vehicle.docked').value,False)
        self.assertEqual(self.engine.read_state('location.station').status,'not_applicable')
        self.engine.consume(self.journal('StartJump',JumpType='Hyperspace'))
        self.assertEqual(self.engine.read_state('location.system').status,'unknown')
        self.engine.consume(self.journal('FSDJump',StarSystem='Achenar'))
        self.assertEqual(self.engine.read_state('location.system').value,'Achenar')

    def test_other_events_and_fresh_status_cannot_renew_journal_world_facts(self):
        self.engine.consume(self.journal('Location',StarSystem='Sol',Docked=True,StationName='Galileo'))
        original=self.engine.read_state('location.station')
        self.now+=timedelta(seconds=2)
        self.engine.consume(self.status(Flags=1<<24))
        self.assertEqual(self.engine.read_state('vehicle.docked').status,'conflict')
        self.assertEqual(self.engine.read_state('location.station').status,'conflict')
        self.now+=timedelta(seconds=4)
        self.engine.consume(self.journal('Music'))
        self.engine.consume(self.status(Flags=1<<24))
        station=self.engine.read_state('location.station')
        self.assertEqual((station.status, station.value, station.reason), ('not_applicable', None, 'undocked'))
        self.assertEqual(station.evidence[0].value, original.value)
        self.assertEqual(station.source_timestamp,original.source_timestamp)
        self.assertEqual(station.received_timestamp,original.received_timestamp)
        self.assertEqual(station.expires_at,original.expires_at)
        docked=self.engine.read_state('vehicle.docked')
        self.assertEqual((docked.status,docked.value),('current',False))
        self.assertEqual({item.source:item.value for item in docked.evidence},{'journal':True,'status':False})
        self.now+=timedelta(seconds=6)
        text=' '.join(message.text for message in self.controller.handle_command('repeat'))
        self.assertIn('전환 기록의 연속성을 확인할 수 없습니다',text)

    def test_journal_continuity_loss_becomes_history_until_next_explicit_transition(self):
        self.engine.consume(self.journal('Docked',StarSystem='Sol',StationName='Galileo'))
        original=self.engine.read_state('location.station')
        self.engine.invalidate_official_source('journal','invalid_journal_record')
        self.assertEqual(self.engine.read_state('location.station').status,'last_known')
        self.engine.consume(self.journal('Music'))
        self.assertEqual(self.engine.read_state('location.station').status,'last_known')
        self.now+=timedelta(seconds=1)
        self.engine.consume(self.journal('Docked',StationName='Another'))
        self.assertEqual(self.engine.read_state('location.station').status,'current')
        self.assertNotEqual(self.engine.read_state('location.station').value,original.value)
        self.assertEqual(self.engine.read_state('location.system').status,'unknown')

    def test_status_journal_conflict_retains_both_sources_and_resolves(self):
        self.engine.consume(self.journal('Docked',StationName='Galileo'))
        self.engine.consume(self.status(Flags=1<<24))
        row=self.engine.read_state('vehicle.docked')
        self.assertEqual(row.status,'conflict')
        self.assertIsNone(row.value)
        self.assertEqual({e.source:e.value for e in row.evidence},{'journal':True,'status':False})
        self.assertIn('서로 달라',' '.join(m.text for m in self.controller.handle_command('repeat')))
        self.engine.consume(self.status(Flags=(1<<24)|1))
        self.assertEqual(self.engine.read_state('vehicle.docked').value,True)

    def test_status_repeat_with_conflicting_docking_does_not_read_current_station(self):
        self.engine.consume(self.journal('Docked', StationName='Galileo'))
        self.now += timedelta(milliseconds=500)
        self.engine.consume(self.status(Flags=1 << 24))
        station = self.controller.read_state('location.station')
        self.assertEqual((station.status, station.value, station.reason), ('conflict', None, 'docking_sources_disagree'))
        self.assertEqual(station.evidence[0].value, 'Galileo')
        messages = self.controller.handle_command('repeat')
        self.assertNotIn('Galileo', ' '.join(message.text for message in messages))
        self.assertIn('정거장', next(message.text for message in messages if message.key == 'repeat:state_conflict'))
        self.engine.consume(self.status(Flags=(1 << 24) | 1))
        self.assertEqual(self.controller.read_state('location.station').value, 'Galileo')

    def test_death_and_loadgame_invalidate_journal_locations(self):
        for event in ['Died','LoadGame']:
            self.now+=timedelta(seconds=1)
            self.engine.consume(self.journal('Location',StarSystem='Sol',Docked=True,StationName='Galileo'))
            self.engine.consume(self.journal(event))
            self.assertEqual(self.engine.read_state('location.system').status,'unknown')
        self.engine.end_session()
        self.assertTrue(all(row.status=='unknown' for row in self.engine.list_states()))

    def test_context_transition_invalidates_older_status_but_not_newer_snapshot(self):
        previous=self.status(Flags=1<<24,Fuel={'FuelMain':2})
        self.engine.consume(previous)
        self.now+=timedelta(seconds=1)
        self.engine.consume(self.journal('Disembark'))
        self.assertIsNone(self.engine.status_snapshot())
        self.assertEqual(self.engine.read_state('fuel.main').status,'last_known')
        repeated=' '.join(m.text for m in self.controller.handle_command('repeat'))
        self.assertIn('문맥 또는 수집 연속성',repeated)
        self.assertNotIn('게임 상태 정보가 오래되어',repeated)
        self.engine.consume(self.observation('status','Status',previous.payload))
        self.assertEqual(self.engine.last_rejection,'status_precedes_context_transition')
        self.now += timedelta(seconds=1)
        self.engine.consume(self.status(Flags=0,Flags2=1,Health=.75))
        self.assertEqual(self.engine.read_state('suit.health').value,75)
        self.assertEqual(self.engine.read_state('fuel.main').status,'not_applicable')
        self.now+=timedelta(seconds=1)
        self.engine.consume(self.status(Flags=0,Flags2=1,Health=.5))
        late=self.journal('Disembark')
        late.payload['timestamp']=(self.now-timedelta(seconds=1)).isoformat()
        self.engine.consume(late)
        self.assertIsNotNone(self.engine.status_snapshot())

    def test_context_transition_blocks_a_different_status_from_the_same_second(self):
        boundary = self.now
        self.engine.consume(self.status(Flags=1 << 24, Fuel={'FuelMain': 10}))
        self.now += timedelta(milliseconds=200)
        self.engine.consume(self.journal('Disembark', timestamp=boundary.isoformat()))
        self.now += timedelta(milliseconds=200)
        self.assertEqual(self.engine.consume(self.status(
            timestamp=boundary, Flags=(1 << 24) | (1 << 20), Fuel={'FuelMain': 9})), [])
        self.assertEqual(self.engine.last_rejection, 'status_precedes_context_transition')
        self.assertIsNone(self.engine.status_snapshot())
        fuel = self.engine.read_state('fuel.main')
        self.assertEqual((fuel.status, fuel.value), ('last_known', 10))

        self.now = boundary + timedelta(seconds=1)
        self.engine.consume(self.status(Flags=0, Flags2=1, Health=.75))
        self.assertEqual(self.engine.read_state('context.vehicle').value, 'on_foot')
        self.assertEqual(self.engine.read_state('suit.health').value, 75)
        self.assertEqual(self.engine.read_state('fuel.main').status, 'not_applicable')

    def test_changed_status_from_the_same_second_without_context_transition_is_current(self):
        stamp = self.now
        self.engine.consume(self.status(Flags=1 << 24, Fuel={'FuelMain': 10}))
        self.now += timedelta(milliseconds=200)
        self.engine.consume(self.status(timestamp=stamp, Flags=1 << 24, Fuel={'FuelMain': 9}))
        fuel = self.engine.read_state('fuel.main')
        self.assertEqual((fuel.status, fuel.value), ('current', 9))

    def test_requested_context_filters_but_does_not_assert_current_context(self):
        self.engine.consume(self.status(Flags=1<<24,Fuel={'FuelMain':2}))
        self.assertEqual(self.engine.read_state('fuel.main','on_foot').status,'not_applicable')
        self.assertEqual(self.engine.read_state('fuel.main').value,2)

    def test_unresolved_localization_name_is_not_a_display_value(self):
        self.engine.consume(self.status(Flags=1<<24,BodyName='  $unresolved;',Destination={'Name':' $unknown;'}))
        self.assertEqual(self.engine.read_state('location.body').status,'unknown')
        self.assertEqual(self.engine.read_state('navigation.destination').status,'unknown')

    def test_unknown_new_native_lifetime_discards_old_label_and_output(self):
        speech=self.engine.consume(self.native())[0]
        self.assertTrue(self.engine.message_is_current(speech))
        self.engine.consume(self.native(generation=2,screen_id='other',enabled=None))
        self.assertIsNone(self.engine.semantic_state)
        self.assertIsNone(self.engine.read_state('menu.focus').value)
        self.assertFalse(self.engine.message_is_current(speech))
        self.assertEqual(self.engine.consume(self.native(generation=1)),[])
        self.assertTrue(self.engine.consume(self.native(generation=2,screen_id='other')))

    def test_trusted_new_lifetime_is_retired_before_invalid_control_parsing(self):
        speech=self.engine.consume(self.native())[0]
        replacement=self.native(generation=2,screen_id='other')
        replacement.payload['state']['role']=[]
        self.assertEqual(self.engine.consume(replacement),[])
        self.assertIn('invalid_payload',self.engine.last_rejection)
        self.assertIsNone(self.engine.semantic_state)
        self.assertEqual(self.engine.read_state('menu.focus').status,'unknown')
        self.assertFalse(self.engine.message_is_current(speech))
        self.assertEqual(self.engine.consume(self.native(generation=1)),[])
        self.assertTrue(self.engine.consume(self.native(generation=2,screen_id='other')))

    def test_mismatched_journal_shutdown_cannot_end_session(self):
        self.engine.consume(self.status(Flags=1<<24))
        malformed=self.observation('journal','Music',{'event':'Shutdown','timestamp':self.now.isoformat()})
        self.assertEqual(self.engine.consume(malformed),[])
        self.assertEqual(self.engine.last_rejection,'journal_event_envelope_mismatch')
        self.assertTrue(self.engine.session_active)
        self.engine.consume(self.journal('Shutdown'))
        self.assertFalse(self.engine.session_active)

    def test_trusted_focus_loss_invalidates_without_closing_the_generation(self):
        self.engine.consume(self.native())
        queued=self.controller.handle_command('repeat')
        self.engine.consume(self.native(focused=False))
        self.assertIsNone(self.engine.semantic_state)
        self.assertFalse(any(self.engine.message_is_current(m) for m in queued if m.key=='repeat:menu'))
        self.assertTrue(self.engine.consume(self.native()))

    def test_host_gap_retires_menu_and_queued_speech_without_fabricating_exit(self):
        speech = self.engine.consume(self.native())[0]
        delayed = self.native()
        generation, closed = self.engine._native_generation, self.engine._closed_generation
        self.now += timedelta(seconds=1)
        self.engine.invalidate_menu_observation_gap('reader_failed')
        self.assertIsNone(self.engine.semantic_state)
        self.assertEqual(self.engine.read_state('menu.focus').status, 'unknown')
        self.assertFalse(self.engine.message_is_current(speech))
        self.assertEqual((self.engine._native_generation, self.engine._closed_generation), (generation, closed))
        self.assertEqual(self.engine.consume(delayed), [])
        self.assertEqual(self.engine.last_rejection, 'native_observation_precedes_host_gap')
        self.assertEqual(self.engine.consume(self.native()), [])
        self.now += timedelta(microseconds=1)
        self.assertTrue(self.engine.consume(self.native()))

    def test_gap_does_not_refresh_official_state_and_session_reset_clears_floor(self):
        self.engine.consume(self.status(Flags=1 << 24, Fuel={'FuelMain': 2}))
        before = self.engine.read_state('fuel.main')
        self.engine.invalidate_menu_observation_gap('unsupported_menu')
        after = self.engine.read_state('fuel.main')
        self.assertEqual(after.evidence, before.evidence)
        self.assertEqual((after.value, after.status, after.source_timestamp, after.received_timestamp),
                         (before.value, before.status, before.source_timestamp, before.received_timestamp))
        self.engine.reset_session('build', 'run')
        self.assertIsNone(self.engine._native_gap_at)
        self.assertIsNone(self.engine.last_native_gap_reason)

    def test_unenrolled_raw_cannot_change_catalog_or_current_menu(self):
        speech=self.engine.consume(self.native())[0]
        before=self.engine.read_state('menu.focus')
        raw=self.native(generation=999,screen_id='raw')
        raw.payload['provenance']['producer_id']='not-enrolled'
        self.assertEqual(self.engine.consume(raw),[])
        self.assertEqual(self.engine.read_state('menu.focus'),before)
        self.assertTrue(self.engine.message_is_current(speech))
        self.engine.consume(self.observation('visual','semantic_state',{'label':'screen guess'}))
        self.assertEqual(self.engine.read_state('menu.focus'),before)

    def test_owner_reuse_requires_new_generation(self):
        self.engine.consume(self.native())
        replaced=self.native()
        replaced.payload['provenance']['control_owner']='reused-address-different-owner'
        self.engine.consume(replaced)
        self.assertEqual(self.engine.last_rejection,'native_owner_changed_without_generation')
        self.assertIsNone(self.engine.semantic_state)
        self.assertEqual(self.engine.consume(self.native()),[])
        self.assertTrue(self.engine.consume(self.native(generation=2)))

    def test_expired_native_label_is_not_available_as_last_known_focus(self):
        self.engine.consume(self.native())
        self.now+=timedelta(seconds=6)
        row=self.engine.read_state('menu.focus')
        self.assertEqual((row.status,row.value,row.reason),('unknown',None,'native_expired'))

    def test_leases_expire_and_reset_even_when_identifiers_are_reused(self):
        message=self.engine.consume(self.status(Flags=1<<20))[0]
        self.assertTrue(self.controller.message_is_current(message))
        self.now+=timedelta(seconds=6)
        self.assertFalse(self.controller.message_is_current(message))
        message=self.engine.consume(self.native())[0]
        self.engine.reset_session('build','run')
        self.assertFalse(self.controller.message_is_current(message))
        self.engine.consume(self.native())
        self.assertFalse(self.controller.message_is_current(message))

    def test_recreated_engine_cannot_accept_previous_instance_lease(self):
        observation=self.status(Flags=1<<20)
        old_message=self.engine.consume(observation)[0]
        self.engine.end_session()
        recreated=AccessibilityEngine(now=lambda:self.now,expected_build_id='build',expected_session_id='run')
        current_message=recreated.consume(observation)[0]
        self.assertNotEqual(old_message.lease.epoch,current_message.lease.epoch)
        self.assertFalse(recreated.message_is_current(old_message))
        self.assertTrue(recreated.message_is_current(current_message))

    def test_complete_native_batch_allows_only_latest_focus_and_discards_unknown_end(self):
        queued=[]
        for name in ['A','B','C']:
            queued.extend(self.engine.consume(self.native(control_id=name,label=name)))
        accepted=[message.text for message in queued if self.engine.message_is_current(message)]
        self.assertEqual(accepted,['C, 버튼'])
        self.engine.consume(self.native(generation=2,screen_id='loading',focused=None))
        self.assertFalse(any(self.engine.message_is_current(message) for message in queued))
        self.assertIsNone(self.engine.read_state('menu.focus').value)

    def test_changed_status_rejects_queued_warning_and_historical_repeat_stays_explicit(self):
        message=self.engine.consume(self.status(Flags=1<<20))[0]
        self.engine.consume(self.status(Flags=0))
        self.assertFalse(self.engine.message_is_current(message))
        self.engine.consume(self.status(Flags=(1<<24)|(1<<20),Fuel={'FuelMain':2}))
        self.now+=timedelta(seconds=10)
        messages=self.controller.handle_command('repeat')
        previous=next(m for m in messages if m.key=='repeat:status_last_known')
        self.assertTrue(self.engine.message_is_current(previous))
        self.assertIn('당시 과열',previous.text)
        self.assertLess(previous.priority,80)
        self.engine.consume(self.status(Flags=1<<24,Fuel={'FuelMain':3}))
        self.assertFalse(self.engine.message_is_current(previous))

    def test_invalid_fresh_status_downgrades_previous_values(self):
        self.engine.consume(self.status(Flags=1<<24,Fuel={'FuelMain':2}))
        self.engine.consume(self.status(Flags='invalid'))
        self.assertIsNone(self.engine.status_snapshot())
        self.assertEqual(self.engine.read_state('fuel.main').status,'last_known')

    def test_future_observation_does_not_poison_subsequent_timestamps(self):
        future=self.observation('status','Status',{'event':'Status','timestamp':self.now.isoformat()},received=self.now+timedelta(seconds=60))
        self.engine.consume(future)
        self.engine.consume(self.status(Flags=1<<24,Fuel={'FuelMain':2}))
        self.assertIsNone(self.engine.last_rejection)
        self.assertEqual(self.engine.read_state('fuel.main').status,'current')

    def test_clock_rollback_does_not_describe_future_evidence_as_current(self):
        self.engine.consume(self.status(Flags=1<<24,Fuel={'FuelMain':2}))
        self.now-=timedelta(seconds=20)
        self.assertIsNone(self.engine.status_snapshot())
        self.assertEqual(self.engine.read_state('fuel.main').status,'unknown')

    def test_replay_uses_observation_time_but_never_allows_transport(self):
        replay=AccessibilityEngine(live=False,now=lambda:self.now+timedelta(days=1))
        messages=replay.consume(self.status(Flags=(1<<24)|(1<<20),Fuel={'FuelMain':2}))
        self.assertEqual(replay.read_state('fuel.main').status,'current')
        self.now+=timedelta(seconds=20)
        replay.consume(self.journal('Music'))
        self.assertIsNone(replay.status_snapshot())
        self.assertEqual(replay.read_state('fuel.main').status,'last_known')
        self.assertFalse(any(replay.message_is_current(m) for m in messages))

    def test_product_help_describes_accessibility_stop_without_game_stop(self):
        product=AssistiveController(self.engine,mode='product')
        text=' '.join(m.text for m in product.handle_command('help'))
        self.assertIn('접근성 안내 중지',text)
        self.assertIn('게임은 유지됩니다',text)
        self.assertNotIn('연구 중지',text)

    def test_catalog_revision_monotonic_on_mutations_and_stable_on_noops(self):
        self.assertEqual(self.engine._catalog.revision, 0)
        self.assertEqual(self.engine.catalog_revision, 0)

        first = self.status(Flags=1 << 24, Fuel={'FuelMain': 2.0})
        self.engine.consume(first)
        self.assertEqual(self.engine.catalog_revision, 1)

        # Identical status payload -> no catalog mutation, revision unchanged.
        self.engine.consume(self.observation('status', 'Status', first.payload))
        self.assertEqual(self.engine.catalog_revision, 1)

        # Unrelated journal event -> no catalog mutation, revision unchanged.
        self.engine.consume(self.journal('Music', MusicTrack='NoTrack'))
        self.assertEqual(self.engine.catalog_revision, 1)

        # Journal transition -> increments by 1.
        self.engine.consume(self.journal('Docked', StarSystem='Sol', StationName='Galileo'))
        self.assertEqual(self.engine.catalog_revision, 2)

        # Native focus accept and invalidation monotonically increment revision.
        rev_before_native = self.engine.catalog_revision
        self.engine.consume(self.native())
        rev_after_native = self.engine.catalog_revision
        self.assertGreater(rev_after_native, rev_before_native)
        self.engine.invalidate_menu_observation_gap('lost')
        self.assertEqual(self.engine.catalog_revision, rev_after_native + 1)

        # Source invalidation increments by 1; repeating same reason is a no-op.
        rev_before_inv = self.engine.catalog_revision
        self.engine.invalidate_official_source('journal', 'stream_lost')
        self.assertEqual(self.engine.catalog_revision, rev_before_inv + 1)
        self.engine.invalidate_official_source('journal', 'stream_lost')
        self.assertEqual(self.engine.catalog_revision, rev_before_inv + 1)

    def test_immutable_reads_avoid_deepcopy_while_mutable_menu_stays_detached(self):
        import copy
        from unittest.mock import patch

        self.engine.consume(self.status(Flags=1 << 24, Pips=[4, 4, 4], Fuel={'FuelMain': 5.0}))
        with patch.object(copy, 'deepcopy', side_effect=AssertionError('immutable read_state must not deepcopy')):
            fuel = self.engine.read_state('fuel.main')
            pips = self.engine.read_state('controls.pips')
            self.assertEqual(fuel.value, 5.0)
            self.assertEqual(pips.value, (2.0, 2.0, 2.0))

        # Mutable dict values (menu.focus) still return detached copies.
        self.engine.consume(self.native())
        menu = self.engine.read_state('menu.focus')
        menu.value['label'] = 'mutated'
        menu.evidence[0].value['label'] = 'mutated-ev'
        self.assertEqual(self.engine.read_state('menu.focus').value['label'], '시작')

    def test_state_definitions_and_entries_resolve_ko_and_en_dynamically(self):
        from elite_access.state_catalog import DEFINITIONS

        self.engine.consume(self.status(
            Flags=(1 << 24) | (1 << 21),
            Fuel={'FuelMain': 4.25},
            Balance=12000,
            Heading=90,
            Altitude=165,
        ))
        self.engine.consume(self.journal('DockingGranted', LandingPad=16))

        with use_language('ko'):
            fuel_ko = self.engine.read_state('fuel.main')
            self.assertEqual((fuel_ko.label, fuel_ko.unit), ('주 연료', '톤'))
            self.assertEqual(fuel_ko.to_dict()['label'], '주 연료')
            self.assertEqual(fuel_ko.to_dict()['unit'], '톤')
            self.assertEqual((DEFINITIONS['docking.pad'].label, DEFINITIONS['docking.pad'].unit), ('배정 착륙 패드', '번'))

        with use_language('en'):
            fuel_en = self.engine.read_state('fuel.main')
            self.assertEqual((fuel_en.label, fuel_en.unit), ('Main fuel', 'tons'))
            self.assertEqual(fuel_en.to_dict()['label'], 'Main fuel')
            self.assertEqual(fuel_en.to_dict()['unit'], 'tons')
            self.assertEqual((self.engine.read_state('commander.balance').label, self.engine.read_state('commander.balance').unit), ('Balance', 'credits'))
            self.assertEqual((self.engine.read_state('position.heading').label, self.engine.read_state('position.heading').unit), ('Heading', 'degrees'))
            self.assertEqual((self.engine.read_state('position.altitude').label, self.engine.read_state('position.altitude').unit), ('Altitude', 'm'))
            self.assertEqual((DEFINITIONS['suit.oxygen'].label, DEFINITIONS['suit.oxygen'].unit), ('Oxygen', '%'))
            self.assertEqual((DEFINITIONS['navigation.remaining_jumps'].label, DEFINITIONS['navigation.remaining_jumps'].unit), ('Remaining jumps', 'jumps'))
            self.assertEqual((DEFINITIONS['docking.pad'].label, DEFINITIONS['docking.pad'].unit), ('Landing pad', None))
            self.assertIsNone(self.engine.read_state('flight.speed').unit)

    def test_historical_prefers_non_invalidated_evidence_over_invalidated_peer(self):
        self.engine.consume(self.journal('Docked', StarSystem='Sol', StationName='Galileo'))
        self.now += timedelta(seconds=2)
        self.engine.consume(self.status(Flags=1 << 24))
        self.assertEqual(self.engine.read_state('vehicle.docked').status, 'conflict')
        # Invalidate status only, then let journal TTL expire so neither source is current.
        self.engine.invalidate_official_source('status', 'invalid_status_snapshot')
        self.now += timedelta(seconds=10)
        docked = self.engine.read_state('vehicle.docked')
        self.assertEqual((docked.status, docked.value, docked.source), ('last_known', True, 'journal'))

    def test_srv_status_bits_and_vehicle_contexts_ko_and_en(self):
        # InSRV (bit 26) | InWing (bit 7) | CargoScoopDeployed (bit 9)
        # | SrvHandbrake (bit 12) | SrvUsingTurretView (bit 13)
        # | SrvTurretRetracted (bit 14) | SrvDriveAssist (bit 15) | SrvHighBeam (bit 31)
        srv_flags = (
            (1 << 26) | (1 << 7) | (1 << 9)
            | (1 << 12) | (1 << 13) | (1 << 14) | (1 << 15) | (1 << 31)
        )
        self.engine.consume(self.status(
            Flags=srv_flags,
            Fuel={'FuelMain': 0.45, 'FuelReservoir': 0.12},
        ))
        self.assertEqual(self.engine.read_state('context.vehicle').value, 'srv')
        for state_id, expected in (
            ('vehicle.in_wing', True),
            ('controls.cargo_scoop', True),
            ('controls.srv_handbrake', True),
            ('controls.srv_turret', True),
            ('controls.srv_turret_retracted', True),
            ('controls.srv_drive_assist', True),
            ('controls.srv_high_beam', True),
            ('fuel.main', 0.45),
            ('fuel.reservoir', 0.12),
        ):
            row = self.engine.read_state(state_id)
            self.assertEqual((row.status, row.value), ('current', expected), state_id)

        # Ship-only states remain not_applicable in SRV.
        self.assertEqual(self.engine.read_state('controls.landing_gear').status, 'not_applicable')
        self.assertEqual(self.engine.read_state('controls.hardpoints').status, 'not_applicable')

        with use_language('ko'):
            self.assertEqual(self.engine.read_state('vehicle.in_wing').label, '윙 편대 합류')
            self.assertEqual(self.engine.read_state('controls.srv_turret_retracted').label, 'SRV 포탑 수납')
            self.assertEqual(self.engine.read_state('controls.srv_high_beam').label, 'SRV 상향등')
            self.assertEqual(self.engine.read_state('fuel.main').unit, '톤')
        with use_language('en'):
            self.assertEqual(self.engine.read_state('vehicle.in_wing').label, 'In wing')
            self.assertEqual(self.engine.read_state('controls.srv_turret_retracted').label, 'SRV turret retracted')
            self.assertEqual(self.engine.read_state('controls.srv_high_beam').label, 'SRV high beam')
            self.assertEqual(self.engine.read_state('fuel.main').unit, 'tons')

        # Switching back to ship clears SRV-only states to not_applicable while preserving InWing/CargoScoop.
        self.now += timedelta(seconds=1)
        self.engine.consume(self.status(Flags=(1 << 24)))
        self.assertEqual((self.engine.read_state('vehicle.in_wing').status, self.engine.read_state('vehicle.in_wing').value), ('current', False))
        self.assertEqual((self.engine.read_state('controls.cargo_scoop').status, self.engine.read_state('controls.cargo_scoop').value), ('current', False))
        self.assertEqual(self.engine.read_state('controls.srv_turret_retracted').status, 'not_applicable')
        self.assertEqual(self.engine.read_state('controls.srv_high_beam').status, 'not_applicable')

    def test_vehicle_transition_chain_conflicts_and_bit31_alert_silence(self):
        # Ship -> SRV (with bit 31 SrvHighBeam) -> Fighter -> On Foot -> SRV (bit 31 + bit 19 low_fuel)
        msgs_ship = self.engine.consume(self.status(Flags=(1 << 24) | (1 << 7), Flags2=0))
        self.assertEqual(msgs_ship, [])
        self.assertEqual(self.engine.read_state('context.vehicle').value, 'ship')
        self.assertEqual(self.engine.read_state('vehicle.in_wing').value, True)

        self.now += timedelta(seconds=1)
        msgs_srv = self.engine.consume(self.status(Flags=(1 << 26) | (1 << 14) | (1 << 31), Flags2=0))
        self.assertEqual(msgs_srv, [])
        self.assertEqual(self.engine.read_state('context.vehicle').value, 'srv')
        self.assertEqual(self.engine.read_state('vehicle.in_wing').value, False)
        self.assertEqual(self.engine.read_state('controls.srv_turret_retracted').value, True)
        self.assertEqual(self.engine.read_state('controls.srv_high_beam').value, True)

        self.now += timedelta(seconds=1)
        msgs_ftr = self.engine.consume(self.status(Flags=(1 << 25) | (1 << 9) | (1 << 7), Flags2=0))
        self.assertEqual(msgs_ftr, [])
        self.assertEqual(self.engine.read_state('context.vehicle').value, 'fighter')
        self.assertEqual(self.engine.read_state('controls.cargo_scoop').value, True)
        self.assertEqual(self.engine.read_state('controls.srv_turret_retracted').status, 'not_applicable')
        self.assertEqual(self.engine.read_state('controls.srv_high_beam').status, 'not_applicable')

        self.now += timedelta(seconds=1)
        msgs_foot = self.engine.consume(self.status(Flags=0, Flags2=1))
        self.assertEqual(msgs_foot, [])
        self.assertEqual(self.engine.read_state('context.vehicle').value, 'on_foot')
        self.assertEqual(self.engine.read_state('controls.cargo_scoop').status, 'not_applicable')
        self.assertEqual(self.engine.read_state('fuel.main').status, 'not_applicable')
        self.assertEqual(self.engine.read_state('vehicle.in_wing').status, 'not_applicable')

        self.now += timedelta(seconds=1)
        msgs_srv_warn = self.engine.consume(self.status(Flags=(1 << 26) | (1 << 31) | (1 << 19), Flags2=0))
        self.assertEqual([m.key for m in msgs_srv_warn], ['status:low_fuel'])

        # Simultaneous vehicle flags produce conflict status across vehicle-scoped states.
        self.now += timedelta(seconds=1)
        self.engine.consume(self.status(Flags=(1 << 24) | (1 << 26) | (1 << 31), Flags2=0))
        self.assertEqual(self.engine.read_state('context.vehicle').status, 'conflict')
        self.assertEqual(self.engine.read_state('controls.srv_high_beam').status, 'conflict')

        self.now += timedelta(seconds=1)
        self.engine.consume(self.status(Flags=(1 << 26) | (1 << 31), Flags2=1))
        self.assertEqual(self.engine.read_state('context.vehicle').status, 'conflict')


class SpeechLeaseTests(unittest.TestCase):
    def test_round_trip_keeps_exact_lease_and_rejects_bad_shapes(self):
        fields=dict(build_id='build',session_id='run',epoch=1,scope='native',revision=2,
                    issued_at='2026-11-04T01:00:00Z',expires_at='2026-11-04T01:00:05Z')
        message=SpeechMessage('label',50,'menu',lease=SpeechLease(**fields))
        self.assertEqual(SpeechMessage(**message.to_dict()),message)
        for update in [{'epoch':True},{'revision':-1},{'scope':[]},
                       {'expires_at':'2026-11-04T00:00:00Z'}, {'issued_at':'not a timestamp'}]:
            with self.subTest(update=update),self.assertRaises(ProtocolError):
                SpeechLease(**{**fields,**update})
        with self.assertRaises(ProtocolError):SpeechMessage('text',1,'key',lease={'verified':True})


if __name__=='__main__':unittest.main()
