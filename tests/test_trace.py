from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from elite_access.trace import TraceStore, TraceBusyError, TraceError, TraceIntegrityError, replay


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_roundtrip_preserves_provenance_and_frozen_payload(self):
        payload = {"label": "바디", "nested": {"value": 1}}
        with TraceStore(self.root, "build-1", "run-1") as store:
            returned = store.append("fixture", "semantic_state", payload)
            payload["nested"]["value"] = 9
            self.assertEqual(returned["payload"]["nested"]["value"], 1)
            store.append("input", "key_requested", {"key": "Down"})
            self.assertEqual(store.query(source="fixture"), [returned])
            path = store.path
        result = replay(path)
        self.assertTrue(result.complete)
        self.assertEqual(result.delivery_mode, "replay")
        self.assertEqual([r["source"] for r in result], ["fixture", "input"])
        self.assertEqual(result.build_id, "build-1")

    def test_single_writer_and_reopen_after_close(self):
        with TraceStore(self.root, "build", "session") as first:
            first.append("system", "started", {})
            with self.assertRaises(TraceBusyError):
                TraceStore(self.root, "build", "session")
        with TraceStore(self.root, "build", "session") as second:
            self.assertEqual(second.append("system", "continued", {})["seq"], 2)

    def test_corrupt_tail_is_reported_without_repair(self):
        with TraceStore(self.root, "build", "session") as store:
            store.append("journal", "event", {"event": "Docked"})
            path = store.path
        with path.open("ab") as stream:
            stream.write(b'{"schema":1')
        before = path.read_bytes()
        recovered = replay(path)
        self.assertFalse(recovered.complete)
        self.assertEqual(len(recovered.records), 1)
        self.assertEqual(recovered.diagnostics[0]["code"], "incomplete_tail")
        with self.assertRaises(TraceIntegrityError):
            TraceStore(self.root, "build", "session")
        self.assertEqual(path.read_bytes(), before)

    def test_rebuilds_index_after_log_commit_without_index_commit(self):
        with TraceStore(self.root, "build", "session") as store:
            first = store.append("status", "status", {"Flags": 1})
            path, db_path = store.path, store.db_path
        lost_index_record = {**first, "seq": 2, "payload": {"Flags": 2}}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(lost_index_record) + "\n")
        with closing(sqlite3.connect(db_path)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM observations").fetchone()[0], 1)
        with TraceStore(self.root, "build", "session") as reopened:
            self.assertEqual(len(reopened.query()), 2)
            self.assertEqual(reopened.append("system", "recovered", {})["seq"], 3)

    def test_rejects_mixed_build_or_sequence(self):
        with TraceStore(self.root, "build", "session") as store:
            first = store.append("native", "identity", {})
            path = store.path
        with self.assertRaises(TraceIntegrityError):
            TraceStore(self.root, "another-build", "session")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({**first, "seq": 3}) + "\n")
        self.assertFalse(replay(path).complete)

    def test_mutated_log_is_detected_by_query_and_append(self):
        with TraceStore(self.root, "build", "session") as store:
            store.append("native", "identity", {"value": "abc"})
            raw = store.path.read_bytes().replace(b'"abc"', b'"xyz"')
            store.path.write_bytes(raw)
            with self.assertRaises(TraceIntegrityError):
                store.query()
            with store.path.open("ab") as stream:
                stream.write(b"\n")
            with self.assertRaises(TraceIntegrityError):
                store.append("system", "no", {})

    def test_invalid_input_does_not_corrupt_session(self):
        with TraceStore(self.root, "build", "session") as store:
            with self.assertRaises(ValueError):
                store.append("unknown", "bad", {})
            with self.assertRaises(ValueError):
                store.append("status", "bad", {"x": float("nan")})
            with self.assertRaises(ValueError):
                store.append("status", "bad", {}, observed_at="2026-01-01T00:00:00")
            self.assertEqual(store.append("system", "valid", {})["seq"], 1)
        with self.assertRaises(ValueError):
            TraceStore(self.root, "build", "../escape")

    def test_threads_share_contiguous_sequence(self):
        with TraceStore(self.root, "build", "session", durable=False) as store:
            failures = []
            def produce(worker):
                try:
                    for i in range(20):
                        store.append("fixture", "worker", {"worker": worker, "i": i})
                except Exception as exc:
                    failures.append(exc)
            workers = [threading.Thread(target=produce, args=(i,)) for i in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
            self.assertEqual(failures, [])
            self.assertEqual(len(store.query(limit=100)), 80)
            path = store.path
        self.assertEqual([r["seq"] for r in replay(path)], list(range(1, 81)))

    def test_durable_false_uses_normal_sync_and_flush_preserves_records(self):
        with TraceStore(self.root, "build", "sync-full", durable=True) as full_store:
            sync_full = full_store._db.execute("PRAGMA synchronous").fetchone()[0]
            self.assertEqual(sync_full, 2)  # FULL
        with TraceStore(self.root, "build", "sync-normal", durable=False) as fast_store:
            sync_normal = fast_store._db.execute("PRAGMA synchronous").fetchone()[0]
            self.assertEqual(sync_normal, 1)  # NORMAL
            fast_store.append("system", "fast_event", {"ok": True})
            fast_store.flush()
            path = fast_store.path
        result = replay(path, strict=True)
        self.assertTrue(result.complete)
        self.assertEqual([r["kind"] for r in result], ["fast_event"])

    def test_close_releases_stream_and_lease_when_db_commit_raises_sqlite_error(self):
        store = TraceStore(self.root, "build", "sqlite-close-err", durable=False)
        store.append("system", "ok", {})

        class _FailingDb:
            def __init__(self, real_db):
                self._real = real_db
                self.closed = False

            def commit(self):
                raise sqlite3.OperationalError("simulated disk full during commit")

            def close(self):
                self.closed = True
                self._real.close()

        real_db = store._db
        failing_db = _FailingDb(real_db)
        store._db = failing_db
        store.close()
        self.assertTrue(failing_db.closed)
        self.assertTrue(store._stream.closed)
        # Writer lock must be released so a new TraceStore can immediately reopen the session.
        with TraceStore(self.root, "build", "sqlite-close-err", durable=False) as reopened:
            self.assertEqual(reopened.append("system", "after_reopen", {})["seq"], 2)

    @staticmethod
    def _wrap_counting_db(store):
        class _CountingDb:
            def __init__(self, real_db):
                self._real = real_db
                self.commits = 0

            def execute(self, *args, **kwargs):
                return self._real.execute(*args, **kwargs)

            def commit(self):
                self.commits += 1
                return self._real.commit()

            def close(self):
                return self._real.close()

        wrapped = _CountingDb(store._db)
        store._db = wrapped
        return wrapped

    @staticmethod
    def _external_row_count(db_path):
        with closing(sqlite3.connect(db_path)) as conn:
            return conn.execute("SELECT count(*) FROM observations").fetchone()[0]

    def test_durable_false_batches_commits_and_flushes_on_query_flush_close(self):
        with mock.patch("elite_access.trace.time.monotonic", return_value=10.0):
            store = TraceStore(self.root, "build", "batch-count", durable=False)
            wrapped = self._wrap_counting_db(store)
            for i in range(31):
                store.append("fixture", "ev", {"i": i})
            self.assertEqual(wrapped.commits, 0)
            self.assertEqual(self._external_row_count(store.db_path), 0)
            self.assertEqual(len(replay(store.path, strict=True).records), 31)

            store.append("fixture", "ev", {"i": 31})
            self.assertEqual(wrapped.commits, 1)
            self.assertEqual(self._external_row_count(store.db_path), 32)

            store.append("fixture", "ev", {"i": 32})
            self.assertEqual(wrapped.commits, 1)
            self.assertEqual(len(store.query(limit=50)), 33)
            self.assertEqual(wrapped.commits, 2)
            self.assertEqual(self._external_row_count(store.db_path), 33)

            store.append("fixture", "ev", {"i": 33})
            self.assertEqual(wrapped.commits, 2)
            store.flush()
            self.assertEqual(wrapped.commits, 3)
            self.assertEqual(self._external_row_count(store.db_path), 34)

            store.append("fixture", "ev", {"i": 34})
            self.assertEqual(wrapped.commits, 3)
            store.close()
            self.assertEqual(wrapped.commits, 4)
            self.assertEqual(self._external_row_count(store.db_path), 35)

    def test_durable_false_commits_when_batch_interval_elapses(self):
        now = 0.0
        with mock.patch("elite_access.trace.time.monotonic", side_effect=lambda: now):
            with TraceStore(self.root, "build", "batch-time", durable=False) as store:
                wrapped = self._wrap_counting_db(store)
                store.append("fixture", "ev", {"i": 0})
                now = 0.24
                store.append("fixture", "ev", {"i": 1})
                self.assertEqual(wrapped.commits, 0)
                now = 0.25
                store.append("fixture", "ev", {"i": 2})
                self.assertEqual(wrapped.commits, 1)
                self.assertEqual(self._external_row_count(store.db_path), 3)

    def test_durable_true_commits_every_append_and_preserves_digest_and_payload_json(self):
        payload = {"label": "성계", "nested": {"vals": [1, 2.5, True, None]}}
        expected_payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with TraceStore(self.root, "build", "durable-parity", durable=True) as store:
            wrapped = self._wrap_counting_db(store)
            returned = store.append("fixture", "ev", payload)
            payload["nested"]["vals"].append(99)
            self.assertEqual(returned["payload"]["nested"]["vals"], [1, 2.5, True, None])
            store.append("fixture", "ev", {"n": 2})
            store.append("fixture", "ev", {"n": 3})
            self.assertEqual(wrapped.commits, 3)
            with self.assertRaises(ValueError):
                store.append("fixture", "bad_tuple", {"t": (1, 2)})
            with self.assertRaises(ValueError):
                store.append("fixture", "bad_key", {1: "a"})
            with self.assertRaises(ValueError):
                store.append("fixture", "bad_type", ["not-a-dict"])
            raw_lines = store.path.read_bytes().splitlines(keepends=True)
            self.assertEqual(len(raw_lines), 3)
            with closing(sqlite3.connect(store.db_path)) as conn:
                offset, length, digest, stored_payload_json = conn.execute(
                    "SELECT file_offset, byte_length, sha256, payload_json FROM observations WHERE seq=1"
                ).fetchone()
            self.assertEqual(offset, 0)
            self.assertEqual(length, len(raw_lines[0]))
            self.assertEqual(digest, hashlib.sha256(raw_lines[0]).hexdigest())
            self.assertEqual(stored_payload_json, expected_payload_json)

    def test_enable_index_false_skips_sqlite_and_query_raises_trace_error(self):
        with TraceStore(self.root, "build", "no-index", durable=False, enable_index=False) as store:
            self.assertIsNone(store._db)
            self.assertFalse(store.db_path.exists())
            first = store.append("fixture", "ev", {"n": 1})
            second = store.append("system", "ev2", {"n": 2})
            self.assertEqual((first["seq"], second["seq"]), (1, 2))
            self.assertFalse(store.db_path.exists())
            with self.assertRaises(TraceError):
                store.query()
            path = store.path
        self.assertFalse((self.root / "no-index" / "index.sqlite3").exists())
        self.assertFalse((self.root / "no-index" / "index.sqlite3-wal").exists())
        replayed = replay(path, strict=True)
        self.assertTrue(replayed.complete)
        self.assertEqual([r["seq"] for r in replayed], [1, 2])

    def test_max_bytes_caps_without_marking_broken_and_validates_limit(self):
        with self.assertRaises(ValueError):
            TraceStore(self.root, "build", "bad-limit", max_bytes=0)
        with self.assertRaises(ValueError):
            TraceStore(self.root, "build", "bad-bool", max_bytes=True)
        with TraceStore(self.root, "build", "capped", durable=False, max_bytes=260) as store:
            first = store.append("fixture", "ev", {"msg": "x" * 10})
            self.assertEqual(first["seq"], 1)
            with self.assertRaises(TraceError):
                store.append("fixture", "ev", {"msg": "y" * 200})
            self.assertFalse(store._broken)
            self.assertTrue(store._capped)
            # Subsequent appends stay capped and indexed query still succeeds.
            with self.assertRaises(TraceError):
                store.append("fixture", "ev", {"msg": "z"})
            self.assertEqual(len(store.query()), 1)
            self.assertLessEqual(store.path.stat().st_size, 260)

    def test_close_runs_wal_checkpoint_truncate_when_index_enabled_and_not_broken(self):
        store = TraceStore(self.root, "build", "wal-ckpt", durable=False)
        store.append("system", "ev", {"ok": True})
        executed = []
        real_db = store._db

        class _SpyDb:
            def execute(self, sql, *args, **kwargs):
                executed.append(sql)
                return real_db.execute(sql, *args, **kwargs)

            def commit(self):
                return real_db.commit()

            def close(self):
                return real_db.close()

        store._db = _SpyDb()
        store.close()
        self.assertIn("PRAGMA wal_checkpoint(TRUNCATE)", executed)

        # Broken store skips checkpoint during close.
        broken_store = TraceStore(self.root, "build", "wal-ckpt-broken", durable=False)
        broken_executed = []
        real_broken_db = broken_store._db

        class _BrokenSpyDb:
            def execute(self, sql, *args, **kwargs):
                broken_executed.append(sql)
                return real_broken_db.execute(sql, *args, **kwargs)

            def commit(self):
                return real_broken_db.commit()

            def close(self):
                return real_broken_db.close()

        broken_store._db = _BrokenSpyDb()
        broken_store._broken = True
        broken_store.close()
        self.assertNotIn("PRAGMA wal_checkpoint(TRUNCATE)", broken_executed)


if __name__ == "__main__":
    unittest.main()
