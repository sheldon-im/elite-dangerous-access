from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from elite_access.official_data import JournalTailer, StatusReader


class OfficialDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.now = datetime(2026, 11, 3, 10, 0, 0, tzinfo=timezone.utc)

    def event(self, name="Docked", *, at=None, **fields):
        return {"timestamp": (at or self.now).isoformat().replace("+00:00", "Z"), "event": name, **fields}

    def line(self, name="Docked", **fields):
        return (json.dumps(self.event(name, **fields), ensure_ascii=False) + "\n").encode("utf-8")

    def tailer(self, **kwargs):
        return JournalTailer(self.directory, clock=lambda: self.now, **kwargs)

    def status(self, **kwargs):
        return StatusReader(self.directory / "Status.json", clock=lambda: self.now, **kwargs)

    def write_status(self, **fields):
        value = self.event("Status", **fields)
        (self.directory / "Status.json").write_text(json.dumps(value), encoding="utf-8")
        return value

    def test_existing_journal_is_not_replayed_but_appended_event_is_read(self):
        path = self.directory / "Journal.2026-11-03T100000.01.log"
        path.write_bytes(self.line("LoadGame"))
        tailer = self.tailer()
        self.assertEqual(tailer.poll(), [])
        with path.open("ab") as stream:
            stream.write(self.line("Undocked"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["Undocked"])
        self.assertEqual(tailer.poll(), [])

    def test_new_file_after_constructor_is_read_from_start(self):
        tailer = self.tailer()
        path = self.directory / "Journal.2026-11-03T100000.01.log"
        path.write_bytes(self.line("Fileheader") + self.line("LoadGame"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["Fileheader", "LoadGame"])

    def test_idle_checkpoints_end_when_a_journal_sample_is_waiting(self):
        tailer = self.tailer()
        (self.directory / "Journal.01.log").write_bytes(b"")
        (self.directory / "Journal.02.log").write_bytes(self.line("Fileheader"))
        (self.directory / "Journal.03.log").write_bytes(self.line("LoadGame"))
        checkpoints = []
        samples = tailer.poll_samples(idle_checkpoint=lambda: checkpoints.append(True))
        self.assertEqual(checkpoints, [True, True])
        self.assertEqual([sample.payload["event"] for sample in samples], ["Fileheader", "LoadGame"])
        self.assertEqual(tailer.poll_samples(), [])

    def test_partial_unicode_write_waits_for_complete_newline(self):
        tailer = self.tailer()
        path = self.directory / "Journal.new.log"
        encoded = self.line("Docked", StationName="서울")
        split = encoded.index("서울".encode("utf-8")) + 1
        path.write_bytes(encoded[:split])
        self.assertEqual(tailer.poll(), [])
        with path.open("ab") as stream:
            stream.write(encoded[split:])
        events = tailer.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["StationName"], "서울")

    def test_existing_partial_line_is_discarded_even_when_completed_later(self):
        path = self.directory / "Journal.old.log"
        old = self.line("LoadGame")
        path.write_bytes(old[:20])
        tailer = self.tailer()
        with path.open("ab") as stream:
            stream.write(old[20:] + self.line("Undocked"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["Undocked"])

    def test_rotation_and_late_append_to_previous_file_are_both_preserved(self):
        path = self.directory / "Journal.01.log"
        path.write_bytes(self.line("Fileheader"))
        tailer = self.tailer()
        (self.directory / "Journal.02.log").write_bytes(self.line("LoadGame"))
        with path.open("ab") as stream:
            stream.write(self.line("Shutdown"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["Shutdown", "LoadGame"])

    def test_truncation_and_atomic_same_name_replacement_restart_reading(self):
        path = self.directory / "Journal.01.log"
        path.write_bytes(self.line("Fileheader", filler="a" * 200))
        tailer = self.tailer()
        path.write_bytes(self.line("LoadGame"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["LoadGame"])
        replacement = self.directory / "replacement.tmp"
        replacement.write_bytes(self.line("Undocked"))
        os.replace(replacement, path)
        self.assertEqual([v["event"] for v in tailer.poll()], ["Undocked"])

    def test_rewrite_larger_than_prior_size_is_detected_by_anchor(self):
        path = self.directory / "Journal.01.log"
        path.write_bytes(self.line("Fileheader"))
        tailer = self.tailer()
        path.write_bytes(self.line("LoadGame", detail="new" * 100))
        self.assertEqual([v["event"] for v in tailer.poll()], ["LoadGame"])
        self.assertIn("journal_rewritten", [d["code"] for d in tailer.drain_diagnostics()])

    def test_bad_json_and_timestamps_do_not_hide_following_valid_record(self):
        tailer = self.tailer()
        path = self.directory / "Journal.new.log"
        path.write_bytes(b"garbage\n" + b'{"event":"NoTimestamp"}\n' + self.line("Docked"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["Docked"])
        self.assertEqual(tailer.drain_diagnostics()[0]["code"], "invalid_journal_record")

    def test_new_file_old_and_future_events_are_not_live(self):
        tailer = self.tailer()
        (self.directory / "Journal.new.log").write_bytes(
            self.line("Docked", at=self.now - timedelta(days=1)) +
            self.line("Died", at=self.now + timedelta(days=1)) + self.line("Undocked"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["Undocked"])
        self.assertEqual({d["code"] for d in tailer.drain_diagnostics()}, {"stale_journal_record", "future_journal_record"})

    def test_non_utc_source_timestamp_is_a_diagnostic_not_a_worker_error(self):
        tailer = self.tailer()
        (self.directory / "Journal.new.log").write_bytes(
            b'{"event":"Docked","timestamp":"2026-11-03T19:00:00+09:00"}\n' + self.line("Undocked"))
        self.assertEqual([value["event"] for value in tailer.poll()], ["Undocked"])
        self.assertEqual(tailer.drain_diagnostics()[0]["code"], "invalid_journal_record")

    def test_bounded_reads_and_overlong_line_recover_at_next_newline(self):
        tailer = self.tailer(max_read_bytes=40, max_line_bytes=100)
        path = self.directory / "Journal.new.log"
        path.write_bytes(b"x" * 250 + b"\n" + self.line("Docked"))
        events = []
        for _ in range(12):
            events.extend(tailer.poll())
        self.assertEqual([v["event"] for v in events], ["Docked"])
        self.assertIn("journal_line_too_large", [d["code"] for d in tailer.drain_diagnostics()])

    def test_status_skips_baseline_and_accepts_same_second_changes(self):
        self.write_status(Flags=1)
        reader = self.status()
        self.assertEqual(reader.poll(), [])
        expected = self.write_status(Flags=2)
        self.assertEqual(reader.poll(), [expected])
        self.assertEqual(reader.poll(), [])
        (self.directory / "Status.json").write_text(json.dumps(expected, indent=4), encoding="utf-8")
        self.assertEqual(reader.poll(), [])

    def test_status_partial_write_is_retried_and_atomic_replacement_read(self):
        reader = self.status()
        path = self.directory / "Status.json"
        path.write_text('{"event":', encoding="utf-8")
        self.assertEqual(reader.poll(), [])
        value = self.write_status(Flags=4)
        self.assertEqual(reader.poll(), [value])
        replacement = self.directory / "status.tmp"
        updated = self.event("Status", Flags=8)
        replacement.write_text(json.dumps(updated), encoding="utf-8")
        os.replace(replacement, path)
        self.assertEqual(reader.poll(), [updated])

    def test_status_rejects_stale_future_and_regressing_time(self):
        reader = self.status(skip_existing=False)
        self.write_status(at=self.now - timedelta(minutes=1), Flags=1)
        self.assertEqual(reader.poll(), [])
        self.write_status(at=self.now + timedelta(minutes=1), Flags=2)
        self.assertEqual(reader.poll(), [])
        valid = self.write_status(Flags=4)
        self.assertEqual(reader.poll(), [valid])
        self.write_status(at=self.now - timedelta(seconds=1), Flags=8)
        self.assertEqual(reader.poll(), [])
        self.assertEqual({d["code"] for d in reader.drain_diagnostics()},
                         {"stale_status", "future_status", "status_timestamp_regressed"})

    def test_future_baseline_does_not_poison_new_current_status(self):
        self.write_status(at=self.now + timedelta(days=1), Flags=1)
        reader = self.status()
        value = self.write_status(Flags=2)
        self.assertEqual(reader.poll(), [value])

    def test_status_invalid_shape_or_nan_never_becomes_observation(self):
        reader = self.status(skip_existing=False)
        path = self.directory / "Status.json"
        for data in ("[]", '{"timestamp":"2026-11-03T10:00:00Z","event":"Other"}',
                     '{"timestamp":"2026-11-03T10:00:00Z","event":"Status","x":NaN}'):
            path.write_text(data, encoding="utf-8")
            self.assertEqual(reader.poll(), [])

    def test_polling_never_changes_game_files(self):
        journal = self.directory / "Journal.01.log"
        journal.write_bytes(self.line("Docked"))
        status = self.directory / "Status.json"
        self.write_status(Flags=1)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (journal, status)}
        self.tailer(skip_existing=False).poll()
        self.status(skip_existing=False).poll()
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (journal, status)})

    def test_stat_fastpath_skips_open_for_unchanged_older_files_and_detects_updates(self):
        import time
        from unittest.mock import patch
        from elite_access.official_data import CompanionJsonReader

        old_ts = time.time() - 60.0
        old_journal = self.directory / "Journal.2026-10-01T000000.01.log"
        old_journal.write_bytes(self.line("LoadGame"))
        os.utime(old_journal, (old_ts, old_ts))

        status_path = self.directory / "Status.json"
        self.write_status(Flags=1)
        os.utime(status_path, (old_ts, old_ts))

        cargo_path = self.directory / "Cargo.json"
        cargo_path.write_text(json.dumps(self.event("Cargo", Count=2)), encoding="utf-8")
        os.utime(cargo_path, (old_ts, old_ts))

        tailer = self.tailer()
        status_reader = self.status()
        cargo_reader = CompanionJsonReader(cargo_path, expected_event="Cargo", clock=lambda: self.now)
        self.assertIsNotNone(cargo_reader.poll_snapshot())

        opened = []
        real_open = Path.open

        def tracking_open(path, *args, **kwargs):
            opened.append(path)
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", tracking_open):
            self.assertEqual(tailer.poll(), [])
            self.assertEqual(status_reader.poll(), [])
            self.assertIsNone(cargo_reader.poll_snapshot())
        self.assertEqual(opened, [])

        # Appending or updating triggers normal read immediately.
        with old_journal.open("ab") as stream:
            stream.write(self.line("Undocked"))
        self.assertEqual([v["event"] for v in tailer.poll()], ["Undocked"])
        expected_status = self.write_status(Flags=2)
        self.assertEqual(status_reader.poll(), [expected_status])
        cargo_path.write_text(json.dumps(self.event("Cargo", Count=5)), encoding="utf-8")
        updated_cargo = cargo_reader.poll_snapshot()
        self.assertIsNotNone(updated_cargo)
        self.assertEqual(updated_cargo.payload["Count"], 5)

    def test_status_retries_extended_empty_write_window_without_diagnostic(self):
        from unittest.mock import patch
        from elite_access import official_data as od

        status_path = self.directory / "Status.json"
        status_path.write_bytes(b"")
        reader = self.status(skip_existing=False)
        valid = self.event("Status", Flags=1 << 24, GuiFocus=2)
        valid_bytes = json.dumps(valid).encode("utf-8")
        sleeps: list[float] = []

        def fake_sleep(dt: float):
            sleeps.append(dt)
            if len(sleeps) == 3:
                status_path.write_bytes(valid_bytes)

        with patch.object(od.time, "sleep", side_effect=fake_sleep):
            polled = reader.poll()

        self.assertEqual(polled, [valid])
        self.assertEqual(len(sleeps), 3)
        self.assertEqual(reader.drain_diagnostics(), [])

    def test_clock_sync_calibrates_drifted_pc_clock_and_rejects_stale_or_unbounded(self):
        import time
        from unittest.mock import patch
        from elite_access.official_data import JournalTailer, OfficialClockSync, StatusReader

        sync = OfficialClockSync()
        now_wall = datetime.now(timezone.utc)
        now_ns = int(now_wall.timestamp() * 1_000_000_000)

        # PC clock 3.5s behind Frontier UTC: fresh Status.json write calibrates cleanly.
        status_path = self.directory / "Status.json"
        skewed_status = {
            "timestamp": (now_wall + timedelta(seconds=3.5)).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "event": "Status",
            "Flags": 1 << 24,
            "GuiFocus": 2,
        }
        status_path.write_text(json.dumps(skewed_status), encoding="utf-8")
        reader = StatusReader(
            status_path, skip_existing=False, clock=lambda: now_wall, clock_sync=sync,
        )
        with patch("elite_access.official_data.time.time_ns", return_value=now_ns):
            polled = reader.poll()
        self.assertEqual(len(polled), 1)
        self.assertEqual(polled[0]["GuiFocus"], 2)
        self.assertTrue(sync.calibrated)
        self.assertGreater(sync.offset_seconds(), 2.0)

        # Journal LoadGame with the same +3.5s skew passes, while Fileheader does not poison sync.
        journal_path = self.directory / "Journal.2026-12-04T000000.01.log"
        load_ev = {
            "timestamp": (now_wall + timedelta(seconds=3.5)).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "event": "LoadGame",
            "Ship": "SideWinder",
        }
        journal_path.write_bytes((json.dumps(load_ev) + "\n").encode("utf-8"))
        tailer = JournalTailer(
            self.directory, skip_existing=False, clock=lambda: now_wall, clock_sync=sync,
        )
        with patch("elite_access.official_data.time.time_ns", return_value=now_ns):
            events = tailer.poll()
        self.assertEqual([e["event"] for e in events], ["LoadGame"])

        # Stale mtime (>2s old) or huge (+1 day) timestamps must never recalibrate.
        prev_offset = sync.offset_seconds()
        sync.observe_live_write(now_wall + timedelta(seconds=20), now_wall, mtime_lag_seconds=5.0)
        sync.observe_live_write(now_wall + timedelta(days=1), now_wall, mtime_lag_seconds=0.01)
        self.assertEqual(sync.offset_seconds(), prev_offset)

        # Mid-session NTP resync (2 consecutive fresh writes at 0s skew) re-locks back to 0.0.
        sync.observe_live_write(now_wall, now_wall, mtime_lag_seconds=0.01)
        self.assertEqual(sync.offset_seconds(), prev_offset)
        sync.observe_live_write(now_wall, now_wall, mtime_lag_seconds=0.01)
        self.assertEqual(sync.offset_seconds(), 0.0)

    def test_multi_line_journal_batch_calibrates_only_from_final_tail_record(self):
        from unittest.mock import patch
        from elite_access.official_data import JournalTailer, OfficialClockSync

        sync = OfficialClockSync()
        now_wall = datetime.now(timezone.utc)
        now_ns = int(now_wall.timestamp() * 1_000_000_000)

        def _stamp(delta_s: float) -> str:
            return (now_wall + timedelta(seconds=delta_s)).replace(microsecond=0).isoformat().replace("+00:00", "Z")

        # PC clock 3.5s behind Frontier UTC. One read returns an older record (26.5s earlier,
        # still inside max_offset_seconds) followed by the record just written at st_mtime.
        journal_path = self.directory / "Journal.2026-12-04T000000.01.log"
        older = {"timestamp": _stamp(3.5 - 30.0), "event": "Music", "MusicTrack": "Exploration"}
        fresh = {"timestamp": _stamp(3.5), "event": "StartJump", "JumpType": "Supercruise"}
        journal_path.write_bytes(
            (json.dumps(older) + "\n" + json.dumps(fresh) + "\n").encode("utf-8"),
        )
        tailer = JournalTailer(
            self.directory, skip_existing=False, clock=lambda: now_wall, clock_sync=sync,
        )
        with patch("elite_access.official_data.time.time_ns", return_value=now_ns):
            events = tailer.poll()

        # The fresh tail record calibrates (+3.5s) and is delivered; the older line never
        # locks a stale negative offset that would push live records into the future.
        self.assertIn("StartJump", [e["event"] for e in events])
        self.assertTrue(sync.calibrated)
        self.assertAlmostEqual(sync.offset_seconds(), 3.0, delta=1.0)

        # A partial (unterminated) trailing line must not calibrate at all.
        sync2 = OfficialClockSync()
        partial_dir = self.directory / "partial"
        partial_dir.mkdir()
        (partial_dir / "Journal.2026-12-04T000000.01.log").write_bytes(
            (json.dumps(older) + "\n" + json.dumps(fresh)).encode("utf-8"),
        )
        tailer2 = JournalTailer(partial_dir, skip_existing=False, clock=lambda: now_wall, clock_sync=sync2)
        with patch("elite_access.official_data.time.time_ns", return_value=now_ns):
            tailer2.poll()
        self.assertFalse(sync2.calibrated)

    def test_native_status_merges_body_name_and_suit_fields_for_state_catalog_ko_en(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.i18n import use_language
        from elite_access.official_data import OfficialClockSync, StatusReader
        from elite_access.protocol import Observation

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.now = datetime(2026, 11, 3, 10, 0, 5, tzinfo=timezone.utc)
                sync = OfficialClockSync()
                # Disk Status.json carries BodyName and fallback suit values.
                self.write_status(
                    Flags=0,
                    Flags2=1,
                    BodyName='Dromi 3 a',
                    Oxygen=0.77,
                    Health=0.88,
                    Destination={'System': 1234, 'Body': 3, 'Name': 'Mawson Dock'},
                )
                reader = StatusReader(
                    self.directory / 'Status.json',
                    skip_existing=False,
                    clock=lambda: self.now,
                    clock_sync=sync,
                )
                # 1. Native provider supplies RAM Oxygen/Health (no BodyName in RAM)
                native_payload = {
                    'event': 'Status',
                    'Flags': 0,
                    'Flags2': 1,
                    'Pips': [4, 4, 4],
                    'FireGroup': 0,
                    'GuiFocus': 0,
                    'Fuel': {'FuelMain': 2.0, 'FuelReservoir': 0.25},
                    'Cargo': 0.0,
                    'Balance': 50000,
                    'Oxygen': 0.91,
                    'Health': 0.84,
                }
                reader.set_native_status_provider(lambda: (dict(native_payload), 1_000_000))
                samples = reader.poll_samples()
                self.assertEqual(len(samples), 1)
                merged = samples[0].payload
                self.assertEqual(merged['BodyName'], 'Dromi 3 a')
                self.assertAlmostEqual(merged['Oxygen'], 0.91, places=4)
                self.assertAlmostEqual(merged['Health'], 0.84, places=4)
                self.assertEqual(merged['Destination']['Name'], 'Mawson Dock')

                # Feed into AccessibilityEngine -> StateCatalog retains Oxygen, Health, BodyName!
                from elite_access.assistive_controls import AssistiveController
                engine = AccessibilityEngine(
                    live=True, expected_build_id='build-test', expected_session_id='session-test',
                    now=lambda: self.now,
                )
                engine.bind_official_reader('status', reader.reader_run_id)
                controller = AssistiveController(engine, mode='product')
                obs = Observation(
                    source='status',
                    kind='Status',
                    payload=merged,
                    observed_at=samples[0].origin.read_completed_at,
                    build_id='build-test',
                    session_id='session-test',
                    seq=1,
                )
                controller.consume_official(obs, samples[0])
                self.assertAlmostEqual(engine.read_state('suit.oxygen').value, 91.0, places=2)
                self.assertAlmostEqual(engine.read_state('suit.health').value, 84.0, places=2)
                self.assertEqual(engine.read_state('location.body').value, 'Dromi 3 a')

                # 2. If RAM omits Oxygen/Health while on-foot, disk fallback populates them;
                #    changing BodyName on disk also invalidates semantic key and emits.
                native_no_suit = {k: v for k, v in native_payload.items() if k not in ('Oxygen', 'Health')}
                reader.set_native_status_provider(lambda: (dict(native_no_suit), 2_000_000))
                self.now = self.now + timedelta(seconds=1)
                self.write_status(
                    Flags=0,
                    Flags2=1,
                    BodyName='Dromi 3 b',
                    Oxygen=0.65,
                    Health=0.72,
                )
                samples2 = reader.poll_samples()
                self.assertEqual(len(samples2), 1)
                merged2 = samples2[0].payload
                self.assertEqual(merged2['BodyName'], 'Dromi 3 b')
                self.assertAlmostEqual(merged2['Oxygen'], 0.65, places=4)
                self.assertAlmostEqual(merged2['Health'], 0.72, places=4)

    def test_native_status_recovers_after_same_second_journal_context_transition_ko_en(self):
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.i18n import use_language
        from elite_access.official_data import JournalTailer, OfficialClockSync, StatusReader
        from elite_access.protocol import Observation

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                base_t = datetime(2026, 11, 3, 10, 0, 5, tzinfo=timezone.utc)
                now_box = [base_t]
                sync = OfficialClockSync()
                sub = self.directory / f'floor_{lang}'
                sub.mkdir()
                jpath = sub / 'Journal.2026-11-03T100000.01.log'
                jpath.write_bytes(b'')
                spath = sub / 'Status.json'

                tailer = JournalTailer(sub, skip_existing=False, clock=lambda: now_box[0], clock_sync=sync)
                reader = StatusReader(spath, skip_existing=False, clock=lambda: now_box[0], clock_sync=sync)
                native_state = {
                    'event': 'Status',
                    'Flags': 1 << 24,
                    'Flags2': 0,
                    'Pips': [4, 4, 4],
                    'FireGroup': 0,
                    'GuiFocus': 0,
                    'Fuel': {'FuelMain': 8.0, 'FuelReservoir': 0.5},
                    'Cargo': 0.0,
                    'Balance': 100000,
                }
                seq_ns = [1_000_000]

                def _provider():
                    seq_ns[0] += 1000
                    return dict(native_state), seq_ns[0]

                reader.set_native_status_provider(_provider)
                from elite_access.assistive_controls import AssistiveController
                engine = AccessibilityEngine(
                    live=True, expected_build_id='build-test', expected_session_id='session-test',
                    now=lambda: now_box[0],
                )
                engine.bind_official_reader('status', reader.reader_run_id)
                engine.bind_official_reader('journal', tailer.reader_run_id)
                controller = AssistiveController(engine, mode='product')
                seq = [0]

                def _obs(source: str, sample):
                    seq[0] += 1
                    obs = Observation(
                        source=source,
                        kind=sample.payload['event'],
                        payload=sample.payload,
                        observed_at=sample.origin.read_completed_at,
                        build_id='build-test',
                        session_id='session-test',
                        seq=seq[0],
                    )
                    controller.consume_official(obs, sample)

                # Case A: Status emitted at T BEFORE same-second FSDJump at T invalidates it.
                s0 = reader.poll_samples()
                self.assertEqual(len(s0), 1)
                _obs('status', s0[0])
                self.assertIsNotNone(engine.status_snapshot())

                fsd_line = (json.dumps({
                    'timestamp': base_t.isoformat().replace('+00:00', 'Z'),
                    'event': 'FSDJump',
                    'StarSystem': 'Matet',
                }) + '\n').encode('utf-8')
                with jpath.open('ab') as f:
                    f.write(fsd_line)
                j_samples = tailer.poll_samples()
                self.assertEqual([s.payload['event'] for s in j_samples], ['FSDJump'])
                _obs('journal', j_samples[0])
                # Engine invalidated Status at boundary T
                self.assertIsNone(engine.status_snapshot())

                # Same second T+0.3s: StatusReader does not emit doomed <= floor sample
                now_box[0] = base_t + timedelta(milliseconds=300)
                self.assertEqual(reader.poll_samples(), [])

                # Next second T+1s: even with IDENTICAL native_state, StatusReader MUST emit
                # and AccessibilityEngine MUST accept, ending the stall!
                now_box[0] = base_t + timedelta(seconds=1)
                s1 = reader.poll_samples()
                self.assertEqual(len(s1), 1)
                _obs('status', s1[0])
                self.assertIsNotNone(engine.status_snapshot())
                self.assertEqual(engine.status_snapshot()['Flags'], 1 << 24)
                # Subsequent poll at same state does not spam
                self.assertEqual(reader.poll_samples(), [])

                # Case B: Without shared clock_sync, disk Status.json advancing a second also re-emits.
                now_box[0] = base_t + timedelta(seconds=2)
                reader_nosync = StatusReader(spath, skip_existing=False, clock=lambda: now_box[0])
                reader_nosync.set_native_status_provider(_provider)
                spath.write_text(json.dumps({
                    'timestamp': now_box[0].isoformat().replace('+00:00', 'Z'),
                    'event': 'Status',
                    'Flags': 1 << 24,
                }), encoding='utf-8')
                self.assertEqual(len(reader_nosync.poll_samples()), 1)
                self.assertEqual(reader_nosync.poll_samples(), [])
                now_box[0] = base_t + timedelta(seconds=3)
                spath.write_text(json.dumps({
                    'timestamp': now_box[0].isoformat().replace('+00:00', 'Z'),
                    'event': 'Status',
                    'Flags': 1 << 24,
                }), encoding='utf-8')
                self.assertEqual(len(reader_nosync.poll_samples()), 1)

    def test_standalone_observe_status_floor_invalidate_native_cache_and_bool_flags2_guard(self):
        from elite_access.official_data import StatusReader

        base_t = datetime(2026, 11, 3, 10, 5, 0, tzinfo=timezone.utc)
        now_box = [base_t]
        spath = self.directory / 'Status.json'
        spath.write_text(json.dumps({
            'timestamp': base_t.isoformat().replace('+00:00', 'Z'),
            'event': 'Status',
            'Flags': 0,
            'Flags2': 1,
            'Oxygen': 0.55,
            'Health': 0.66,
            'BodyName': 'Matet 1',
        }), encoding='utf-8')

        reader = StatusReader(spath, skip_existing=False, clock=lambda: now_box[0])
        payload = {
            'event': 'Status',
            'Flags': 1 << 24,
            'Flags2': True,  # bool must NOT be treated as int on-foot bitmask
            'Pips': [4, 4, 4],
            'FireGroup': 0,
            'GuiFocus': 0,
            'Fuel': {'FuelMain': 4.0, 'FuelReservoir': 0.5},
            'Cargo': 0.0,
            'Balance': 10000,
        }
        seq_ns = [5_000_000]

        def _provider():
            seq_ns[0] += 1000
            return dict(payload), seq_ns[0]

        reader.set_native_status_provider(_provider)
        first = reader.poll_samples()
        self.assertEqual(len(first), 1)
        self.assertNotIn('Oxygen', first[0].payload)
        self.assertNotIn('Health', first[0].payload)
        self.assertEqual(first[0].payload['BodyName'], 'Matet 1')

        # Deduplicates unchanged payload
        self.assertEqual(reader.poll_samples(), [])

        # Standalone invalidate_native_cache forces immediate re-emission of unchanged payload
        reader.invalidate_native_cache()
        reemitted = reader.poll_samples()
        self.assertEqual(len(reemitted), 1)
        self.assertEqual(reader.poll_samples(), [])

        # Standalone observe_status_floor suppresses same-second emission and re-emits on T+1s
        reader.observe_status_floor(base_t)
        self.assertEqual(reader.poll_samples(), [])
        now_box[0] = base_t + timedelta(seconds=1)
        after_floor = reader.poll_samples()
        self.assertEqual(len(after_floor), 1)
        self.assertEqual(after_floor[0].payload['timestamp'], (base_t + timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ'))
        self.assertEqual(reader.poll_samples(), [])

    def test_scan_journal_entries_and_retryable_sharing_error(self):
        from unittest.mock import patch
        from elite_access.official_data_support import _is_retryable_sharing_error, scan_journal_entries

        (self.directory / "Journal.02.log").write_bytes(b"")
        (self.directory / "Journal.01.log").write_bytes(b"")
        (self.directory / "Status.json").write_bytes(b"")
        found = scan_journal_entries(self.directory)
        self.assertEqual([p.name for p in found], ["Journal.01.log", "Journal.02.log"])

        with patch("elite_access.official_data_support.os.scandir", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                scan_journal_entries(self.directory)

        self.assertTrue(_is_retryable_sharing_error(PermissionError("locked")))
        for code in (5, 32, 33):
            err = OSError("win sharing")
            err.winerror = code
            self.assertTrue(_is_retryable_sharing_error(err))
        other = OSError("other")
        other.winerror = 2
        self.assertFalse(_is_retryable_sharing_error(other))
        self.assertFalse(_is_retryable_sharing_error(ValueError("nope")))

    def test_status_retries_sharing_error_and_caps_total_delay(self):
        from unittest.mock import patch
        from elite_access import official_data as od

        self.assertLessEqual(sum(od._EMPTY_STATUS_RETRY_DELAYS), 0.045)
        status_path = self.directory / "Status.json"
        valid = self.write_status(Flags=1 << 24)
        reader = self.status(skip_existing=False)
        real_open = Path.open
        attempts = [0]

        def flaky_open(path, *args, **kwargs):
            if path == status_path and attempts[0] < 2:
                attempts[0] += 1
                err = OSError("sharing violation")
                err.winerror = 32
                raise err
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", flaky_open), patch.object(od.time, "sleep"):
            polled = reader.poll()
        self.assertEqual(polled, [valid])
        self.assertEqual(attempts[0], 2)
        self.assertEqual(reader.drain_diagnostics(), [])

    def test_diagnostics_buffer_is_capped_at_256(self):
        from elite_access.official_data_support import _Diagnostics, _MAX_DIAGNOSTICS

        diag = _Diagnostics()
        diag._revision = 0
        for i in range(_MAX_DIAGNOSTICS + 50):
            diag._report("code", Path(f"/tmp/file_{i}"), f"detail-{i}")
        drained = diag.drain_diagnostics()
        self.assertEqual(len(drained), _MAX_DIAGNOSTICS)
        self.assertEqual(drained[0]["detail"], "detail-50")
        self.assertEqual(drained[-1]["detail"], f"detail-{_MAX_DIAGNOSTICS + 49}")
        self.assertEqual(len(diag._reported), 0)

    def test_journal_tailer_evicts_unaliased_missing_entries_but_keeps_on_dir_error(self):
        from unittest.mock import patch
        from elite_access.official_data_support import _MAX_MISSING_TAILS

        old = self.directory / "Journal.000.log"
        old.write_bytes(self.line("Docked"))
        tailer = self.tailer()
        self.assertIn(old, tailer._tails)

        # Transient directory read failure must NOT evict tracked tails.
        with patch("elite_access.official_data_support.os.scandir", side_effect=PermissionError("dir busy")):
            self.assertEqual(tailer.poll(), [])
        self.assertIn(old, tailer._tails)

        # Single temporarily absent file stays tracked so no-replay contract is preserved.
        old.unlink()
        self.assertEqual(tailer.poll(), [])
        self.assertIn(old, tailer._tails)

        # Deleting more than _MAX_MISSING_TAILS files evicts the oldest unaliased missing entries.
        for i in range(1, _MAX_MISSING_TAILS + 6):
            p = self.directory / f"Journal.{i:03d}.log"
            p.write_bytes(self.line("Docked"))
            tailer.poll()
            p.unlink()
            tailer.poll()
        missing_count = sum(1 for t in tailer._tails.values() if t.missing)
        self.assertEqual(missing_count, _MAX_MISSING_TAILS)
        self.assertNotIn(old, tailer._tails)


if __name__ == "__main__":
    unittest.main()
