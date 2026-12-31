"""Lazy non-blocking vtable slice scanner isolating multi-100ms scans off UIProvider._thread."""
from __future__ import annotations

import os
from pathlib import Path
import threading
import uuid

from ..product_provider import ProductContext
from .collector_loader import _accepts_kwarg


class AsyncVtableScanner:
    """Lazy non-blocking vtable slice scanner isolating multi-100ms scans off UIProvider._thread."""

    def __init__(
        self,
        project: Path,
        context: ProductContext,
        *,
        collector_path: Path,
        session_factory=None,
    ) -> None:
        self._project = Path(project)
        self._context = context
        self._collector_path = Path(collector_path)
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self._job_event = threading.Event()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._session = None
        self._pending_job: tuple[int, int, int, int] | None = None
        self._completed: dict[tuple[int, int], tuple[tuple[int, ...], int]] = {}
        self._closed = False

    def is_ready(self, vtable_rva: int, start: int = 0) -> bool:
        with self._lock:
            return (int(vtable_rva), int(start)) in self._completed

    def has_pending(self, vtable_rva: int) -> bool:
        with self._lock:
            return self._pending_job is not None and self._pending_job[0] == int(vtable_rva)

    def poll_or_submit(
        self,
        vtable_rva: int,
        start: int = 0,
        *,
        max_hits: int = 4,
        max_ms: int = 250,
    ) -> tuple[tuple[int, ...], int, bool]:
        key = (int(vtable_rva), int(start))
        with self._lock:
            if self._closed or self._stop_event.is_set():
                return (), int(start), False
            done = self._completed.pop(key, None)
            if done is not None:
                return done[0], done[1], False
            if self._pending_job is not None:
                return (), int(start), True
            self._pending_job = (int(vtable_rva), int(start), max(1, int(max_hits)), max(1, int(max_ms)))
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._run,
                    daemon=True,
                    name=f'eda-vtable-scanner-{self._context.generation}',
                )
                self._worker.start()
            self._job_event.set()
            return (), int(start), True

    def _open_session(self):
        from native.collector.packet_session import BatchWatchSession

        out_log = None
        if os.environ.get('ELITE_ACCESS_RAW_COLLECTOR_LOG') == '1':
            out_dir = self._project / 'runtime' / 'ui-handler' / self._context.session_id
            out_dir.mkdir(parents=True, exist_ok=True)
            out_log = out_dir / f'gen-{self._context.generation}-{uuid.uuid4().hex[:8]}-scan.raw.jsonl'
        game = {
            'pid': self._context.pid,
            'creation': self._context.creation,
            'path': self._context.executable,
        }
        factory = self._session_factory or BatchWatchSession
        kwargs = {'output': out_log, 'timeout': 5.0}
        if _accepts_kwarg(factory, 'metrics'):
            kwargs['metrics'] = False
        sess = factory(self._collector_path, game, self._context.build_id, **kwargs)
        sess.__enter__()
        return sess

    def _ensure_worker_session(self):
        sess = self._session
        if sess is not None and (
            getattr(sess, 'closed', False)
            or getattr(sess, 'connection_failed', False)
            or (getattr(sess, 'child', None) is not None and sess.child.poll() is not None)
        ):
            try:
                sess.__exit__(None, None, None)
            except Exception:
                pass
            with self._lock:
                if self._session is sess:
                    self._session = None
            sess = None
        if sess is None:
            sess = self._open_session()
            with self._lock:
                if self._stop_event.is_set():
                    try:
                        sess.__exit__(None, None, None)
                    except Exception:
                        pass
                    return None
                self._session = sess
        return sess

    def _run(self) -> None:
        try:
            while not self._stop_event.is_set():
                self._job_event.wait(timeout=0.5)
                if self._stop_event.is_set():
                    break
                with self._lock:
                    job = self._pending_job
                    if job is None:
                        self._job_event.clear()
                        continue
                vtable_rva, start, max_hits, max_ms = job
                hits: tuple[int, ...] = ()
                next_addr = 0
                try:
                    sess = self._ensure_worker_session()
                    if sess is not None and not self._stop_event.is_set():
                        if getattr(sess, 'supports_vtable_scan_resume', False) is True:
                            hits, next_addr = sess.scan_vtable_slice(
                                vtable_rva, start=start, max_hits=max_hits, max_ms=max_ms,
                            )
                        else:
                            hits = sess.scan_vtable(vtable_rva, max_hits=max_hits, max_ms=3000)
                            next_addr = 0
                except Exception:
                    hits, next_addr = (), 0
                    with self._lock:
                        bad_sess = self._session
                        self._session = None
                    if bad_sess is not None:
                        try:
                            bad_sess.__exit__(None, None, None)
                        except Exception:
                            pass
                finally:
                    with self._lock:
                        if not self._stop_event.is_set():
                            if len(self._completed) >= 8:
                                self._completed.pop(next(iter(self._completed)), None)
                            self._completed[(vtable_rva, start)] = (tuple(hits), int(next_addr))
                        self._pending_job = None
                        self._job_event.clear()
        finally:
            with self._lock:
                sess = self._session
                self._session = None
                self._pending_job = None
            if sess is not None:
                try:
                    sess.__exit__(None, None, None)
                except Exception:
                    pass

    def close(self, timeout: float = 2.0) -> bool:
        with self._lock:
            self._closed = True
            self._stop_event.set()
            self._completed.clear()
            self._pending_job = None
            worker = self._worker
            sess = self._session
        self._job_event.set()
        if worker is not None and worker.is_alive():
            worker.join(timeout=min(0.4, max(0.05, float(timeout))))
        if worker is not None and worker.is_alive():
            with self._lock:
                sess = self._session
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
            worker.join(timeout=max(0.05, float(timeout)))
        worker_alive = worker is not None and worker.is_alive()
        with self._lock:
            sess_rem = self._session
            if not worker_alive:
                self._worker = None
        if sess_rem is not None and not worker_alive:
            try:
                sess_rem.__exit__(None, None, None)
            except Exception:
                return False
            with self._lock:
                if self._session is sess_rem:
                    self._session = None
                sess_rem = self._session
        if worker_alive or sess_rem is not None:
            return False
        return True
