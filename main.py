"""Flying RAG MCP v0.1 — точка входа. Запуск: python main.py"""
from __future__ import annotations
import asyncio
from collections import deque
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

import yaml


class CoalescingIndexQueue:
    """Bounded queue that keeps at most one task per canonical path."""

    def __init__(self, maxsize: int = 1024, enqueue_timeout: float = 0.25,
                 overflow_maxsize: int | None = None) -> None:
        self._maxsize = maxsize
        self._overflow_maxsize = maxsize if overflow_maxsize is None else overflow_maxsize
        self._enqueue_timeout = enqueue_timeout
        self._tasks = deque()
        self._pending = {}
        self._active = set()
        self._dirty = {}
        self._overflow = {}
        self._pressure = False
        self._ready = threading.Condition()

    @staticmethod
    def _key(path: Path) -> str:
        return str(Path(path).resolve(strict=False)).casefold()

    def push(self, task, timeout: float | None = None) -> None:
        key = self._key(task.path)
        with self._ready:
            if key in self._active:
                existing = self._dirty.get(key)
                if existing is not None:
                    task.priority = min(existing.priority, task.priority)
                self._dirty[key] = task
                return
            existing = self._pending.get(key)
            if existing is not None:
                existing.action = task.action
                existing.priority = min(existing.priority, task.priority)
                return
            existing = self._overflow.get(key)
            if existing is not None:
                existing.action = task.action
                existing.priority = min(existing.priority, task.priority)
                return
            effective_timeout = self._enqueue_timeout if timeout is None else timeout
            deadline = time.monotonic() + effective_timeout
            while len(self._tasks) + len(self._active) >= self._maxsize:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    while len(self._overflow) >= self._overflow_maxsize:
                        self._pressure = True
                        self._ready.notify_all()
                        self._ready.wait()
                    self._overflow[key] = task
                    _log(f"[watcher] queue full; retained {task.path.name}")
                    return
                self._ready.wait(remaining)
            self._tasks.append(task)
            self._pending[key] = task
            self._ready.notify()

    def _promote_overflow(self) -> None:
        while self._overflow and len(self._tasks) + len(self._active) < self._maxsize:
            key = next(iter(self._overflow))
            task = self._overflow.pop(key)
            self._tasks.append(task)
            self._pending[key] = task

    def pop_immediate(self, timeout: float = 0.1, allow_pressure: bool = True):
        from watcher.queue import Priority
        with self._ready:
            for task in self._tasks:
                if task.priority == Priority.IMMEDIATE:
                    self._tasks.remove(task)
                    key = self._key(task.path)
                    self._pending.pop(key, None)
                    self._active.add(key)
                    return task
            for key, task in list(self._overflow.items()):
                if task.priority == Priority.IMMEDIATE:
                    self._overflow.pop(key)
                    self._active.add(key)
                    self._ready.notify_all()
                    return task
            if self._pressure and allow_pressure:
                # Under sustained saturation, process the oldest deferred task
                # early so the bounded producer cannot deadlock watchdog.
                if self._tasks:
                    task = self._tasks.popleft()
                    key = self._key(task.path)
                    self._pending.pop(key, None)
                    self._active.add(key)
                    return task
                if self._overflow:
                    key = next(iter(self._overflow))
                    task = self._overflow.pop(key)
                    self._active.add(key)
                    self._ready.notify_all()
                    return task
            self._ready.wait(timeout)
            return None

    def task_done(self, task) -> None:
        with self._ready:
            key = self._key(task.path)
            self._active.discard(key)
            dirty = self._dirty.pop(key, None)
            if dirty is not None:
                self._tasks.append(dirty)
                self._pending[key] = dirty
                self._ready.notify()
            self._promote_overflow()
            if len(self._overflow) < self._overflow_maxsize:
                self._pressure = False
            self._ready.notify_all()

    def pop_all_deferred(self) -> list:
        from watcher.queue import Priority
        with self._ready:
            result = [task for task in self._tasks if task.priority == Priority.DEFERRED]
            for task in result:
                self._tasks.remove(task)
                key = self._key(task.path)
                self._pending.pop(key, None)
            overflow_deferred = [
                (key, task) for key, task in self._overflow.items()
                if task.priority == Priority.DEFERRED
            ]
            for key, task in overflow_deferred:
                self._overflow.pop(key, None)
                result.append(task)
            self._promote_overflow()
            self._ready.notify_all()
            return result

    def pop_any(self, timeout: float = 0.1):
        """Pop any queued task during shutdown so no deferred event is lost."""
        with self._ready:
            if not self._tasks and not self._overflow:
                self._ready.wait(timeout)
            if self._tasks:
                task = self._tasks.popleft()
                key = self._key(task.path)
                self._pending.pop(key, None)
            elif self._overflow:
                key = next(iter(self._overflow))
                task = self._overflow.pop(key)
            else:
                return None
            self._active.add(key)
            self._ready.notify_all()
            return task

    def wake(self) -> None:
        with self._ready:
            self._ready.notify_all()

    def has_immediate(self) -> bool:
        from watcher.queue import Priority
        with self._ready:
            return (
                any(task.priority == Priority.IMMEDIATE for task in self._tasks)
                or any(task.priority == Priority.IMMEDIATE for task in self._overflow.values())
            )

    def size(self) -> int:
        with self._ready:
            return len(self._tasks) + len(self._overflow)


DEFAULT_NIGHT_WINDOW = (1, 7)
# Set by _shutdown_watcher_runtime: a running indexer is killed, not awaited.
_INDEXER_ABORT = threading.Event()
WATCHER_QUEUE_SIZE = 16384


def night_window(cfg: dict | None = None) -> tuple[int, int]:
    """Local hours [start, end) when deferred documents are indexed.

    `indexing.night_window: "01:00-07:00"` in config. It used to be the single
    hour 02:00, which a sleeping laptop missed entirely.
    """
    try:
        raw = str(((cfg or {}).get("indexing") or {}).get("night_window", "")).strip()
        if raw:
            start, end = (int(part.split(":")[0]) for part in raw.split("-", 1))
            if 0 <= start <= 23 and 0 <= end <= 24 and start != end:
                return start, end
    except (ValueError, TypeError):
        pass
    return DEFAULT_NIGHT_WINDOW


def in_window(hour: int, window: tuple[int, int]) -> bool:
    start, end = window
    return start <= hour < end if start < end else (hour >= start or hour < end)


class SequentialWatcherWorker:
    """Processes watcher tasks one at a time and releases their coalescing key."""

    def __init__(self, index_queue, run_indexer=None, delete_path=None, *,
                 window: tuple[int, int] | None = None, night=None, now=None) -> None:
        self._queue = index_queue
        self._run_indexer = run_indexer or _run_indexer
        self._delete_path = delete_path
        self._window = window or DEFAULT_NIGHT_WINDOW
        self._night = night
        self._now = now or datetime.now

    def run_once(self, timeout: float = 1.0, *, drain_deferred: bool = False,
                 stopping: bool = False) -> bool:
        if drain_deferred:
            task = self._queue.pop_any(timeout=timeout)
        elif stopping:
            task = self._queue.pop_immediate(timeout=timeout, allow_pressure=False)
        else:
            task = self._queue.pop_immediate(timeout=timeout)
        if task is None:
            return False
        try:
            if task.action == "delete":
                if self._delete_path is not None:
                    self._delete_path(task.path)
            else:
                env = None
                acquired = False
                if drain_deferred and self._night is not None:
                    try:
                        env = self._night.acquire()
                        acquired = True
                    except Exception as exc:
                        _log(f"[worker] GPU embedder unavailable: {exc}")
                gpu = bool(env and env.get("FLYING_RAG_EMBED_URL"))
                _log(f"[worker] indexing {task.path.name}" + (" [GPU]" if gpu else ""))
                try:
                    if env is not None:
                        self._run_indexer(task.path, env=env)
                    else:
                        self._run_indexer(task.path)
                finally:
                    if acquired:
                        self._night.release()
            return True
        except Exception as exc:
            _log(
                f"[worker] failed {task.path.name}: {type(exc).__name__}; "
                "will retry only after a new filesystem event"
            )
            return False
        finally:
            self._queue.task_done(task)

    def run(self, stop_event: threading.Event) -> None:
        """Immediate tasks at once; deferred ones in the night window.

        On stop only immediate tasks (small files, deletions) are finished.
        Draining the deferred queue on shutdown meant hours: a stop waited for
        every large PDF, at up to four hours each. What is left is found again
        by the reconcile scan at the next start (watcher.reconcile).
        """
        awake = False
        try:
            while True:
                stopping = stop_event.is_set()
                night = (not stopping) and in_window(self._now().hour, self._window)
                if not night and self._night is not None:
                    self._night.release_if_idle()
                busy = night and self._queue.size() > 0
                if busy != awake:
                    _keep_awake(busy)
                    awake = busy
                processed = self.run_once(timeout=0.5, drain_deferred=night,
                                          stopping=stopping)
                if stopping and not processed and not self._queue.has_immediate():
                    return
                if not processed and not stopping:
                    stop_event.wait(0.2)
        finally:
            if awake:
                _keep_awake(False)
            if self._night is not None:
                self._night.stop()


def _keep_awake(on: bool) -> None:
    """Hold off idle sleep while night indexing has work (Windows only).

    A sleeping laptop stops the indexer mid-file. This does not wake a machine
    that is already asleep; it keeps an awake one from dozing off.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
        _log(f"[watcher] {'holding off' if on else 'allowing'} idle sleep")
    except Exception:
        pass


def _log(msg: str) -> None:
    """Все служебные сообщения — только в stderr. stdout зарезервирован для MCP JSON-RPC."""
    print(msg, file=sys.stderr, flush=True)


def _cfg() -> dict:
    from config_loader import require_config
    return require_config()


def init_storage(cfg: dict) -> None:
    from storage.metadata_db import init_db
    meta = ROOT / cfg["storage"]["metadata_db"]
    lance = ROOT / cfg["storage"]["lancedb_path"]
    meta.parent.mkdir(parents=True, exist_ok=True)
    lance.mkdir(parents=True, exist_ok=True)
    init_db(meta)
    _log(f"[storage] metadata={meta.name}  lancedb={lance.name}")


def warmup(cfg: dict) -> None:
    """Прогрев: импортируем тяжёлые модули и делаем тестовый запрос к lemonade."""
    _log("[warmup] importing heavy modules...")
    from rag_server import startup
    try:
        # Everything a tool call would import, in one thread, while tool calls
        # wait at the gate: two threads importing this stack at once deadlock.
        import lancedb  # noqa: F401
        from storage.vector_store import search  # noqa: F401
        import embedder.client  # noqa: F401
        import rag_server.tools  # noqa: F401
        _log("[warmup] lancedb OK")
    except Exception as e:
        _log(f"[warmup] lancedb WARN: {e}")
    finally:
        startup.end_imports()
    try:
        from embedder.client import _DEFAULT_PROVIDER, check_connection
        from embedder.contract import EmbeddingContractError

        url = cfg["lemonade"]["base_url"]
        if check_connection():
            # Verify the embedding contract at startup rather than leaving the
            # operator to discover a swapped model as "search got worse".
            try:
                state = _DEFAULT_PROVIDER.verify_contract()
                _log(f"[warmup] lemonade OK  {url}  model={state['actual_model'] or '?'} "
                     f"contract={state['status']}")
            except EmbeddingContractError as ce:
                _log(f"[warmup] EMBEDDING CONTRACT {ce.code}: {ce.detail}")
                _log("[warmup] search will be blocked until the configured model is loaded")
        else:
            _log("[warmup] lemonade OFFLINE — search будет недоступен")
    except Exception as e:
        _log(f"[warmup] lemonade WARN: {e}")

    try:
        from embedder.client import _DEFAULT_PROVIDER
        from storage.index_manifest import load_manifest, verify_manifest

        lance = ROOT / cfg["storage"]["lancedb_path"]
        manifest = load_manifest(lance)
        if manifest is None:
            _log("[warmup] index manifest absent (store not built by a contracted run yet)")
        else:
            status, code, detail = verify_manifest(
                manifest,
                model=_DEFAULT_PROVIDER.get_model_name(),
                dimension=int(manifest.get("dimension") or 0),
            )
            if code:
                _log(f"[warmup] INDEX CONTRACT {code}: {detail}")
            else:
                _log(f"[warmup] index contract OK: {manifest.get('model')} "
                     f"dim={manifest.get('dimension')} chunker={manifest.get('chunker')}")
    except Exception as e:
        _log(f"[warmup] index manifest WARN: {e}")
    _log("[warmup] done — MCP ready")


def _run_indexer(path: Path, env: dict | None = None) -> None:
    """Запускает indexer.py для одного файла/папки под сторожем.

    Раньше здесь был `process.wait()` без таймаута, вывод в DEVNULL и
    унаследованный stdin MCP-канала. Индексатор на .xml завис больше чем на
    сутки с нулём процессора, и последовательный рабочий поток стоял вместе с
    ним. Сторож в watcher.indexer_run убивает дерево процесса, если оно не
    тратит процессор дольше порога, и пишет вывод в data/watcher_indexer.log.
    Зависание записывается в reindex_jobs, чтобы его было видно через
    MCP-инструмент reindex_status, а не только в логе сервера.
    """
    from watcher.indexer_run import IndexerStalled, IndexerTimedOut, run_indexer

    try:
        run_indexer(path, env=env, abort=_INDEXER_ABORT)
    except (IndexerStalled, IndexerTimedOut) as exc:
        _record_watcher_failure(path, exc)
        raise


def _record_watcher_failure(path: Path, exc: Exception) -> None:
    try:
        import uuid
        from config_loader import load_config
        from storage.metadata_db import create_reindex_job, update_reindex_job

        cfg = load_config() or {}
        from config_loader import data_dir, resolve
        meta = resolve(cfg.get("storage", {}).get("metadata_db", "data/metadata.db"))
        job_id = f"watcher-{uuid.uuid4().hex[:8]}"
        create_reindex_job(meta, job_id, str(path), None, False, True,
                           str(data_dir() / "watcher_indexer.log"))
        update_reindex_job(meta, job_id, "failed",
                           error=f"{type(exc).__name__}: {exc}")
    except Exception as rec_exc:
        _log(f"[worker] could not record failure for {path.name}: {rec_exc}")


def start_watcher(cfg: dict) -> tuple | None:
    """Запускает FolderWatcher и воркер очереди IMMEDIATE."""
    try:
        from watcher.monitor import FolderWatcher
        folders = cfg.get("watched_folders", [])
        if not any(Path(folder).is_dir() for folder in folders):
            _log("[watcher] нет watched_folders в config.yaml, пропускаем")
            return None

        # Room for a whole corpus: the reconcile scan can queue thousands of
        # documents, and a full queue switches to pressure mode, which indexes
        # large PDFs in the daytime on the CPU the user is working on.
        _INDEXER_ABORT.clear()
        q = CoalescingIndexQueue(maxsize=WATCHER_QUEUE_SIZE)
        watcher = FolderWatcher(folders, q)
        watcher.start()

        def _delete_path(path: Path) -> None:
            try:
                cfg_now = _cfg()
                from storage.metadata_db import delete_file
                from storage.vector_store import delete_source

                from config_loader import resolve
                from storage.write_lock import writer_lock
                lance = resolve(cfg_now["storage"]["lancedb_path"])
                with writer_lock(lance, owner=f"watcher delete {path.name}"):
                    delete_source(lance, str(path))
                    delete_file(resolve(cfg_now["storage"]["metadata_db"]), str(path))
                _log(f"[worker] deleted {path.name}")
            except Exception as de:
                _log(f"[worker] delete WARN {path.name}: {de}")

        night = None
        try:
            from watcher.night_gpu import NightGpuEmbedder
            night = NightGpuEmbedder(cfg)
        except Exception as ne:
            _log(f"[watcher] night GPU embedder disabled: {ne}")
        window = night_window(cfg)
        worker = SequentialWatcherWorker(q, delete_path=_delete_path, window=window, night=night)

        stop_event = threading.Event()
        t = threading.Thread(target=worker.run, args=(stop_event,), daemon=True)
        t.start()
        # One worker on purpose. Measured 2026-12-07 on 8 project PDFs: three
        # files at once against the one-slot GPU server timed out and failed
        # 7 of 8 documents; LES's best case for parallel parsing was +11 %.
        threading.Thread(target=_reconcile_loop, args=(cfg, q, stop_event, window),
                         name="watcher-reconcile", daemon=True).start()
        _log(f"[watcher] monitoring {len(folders)} folder(s); night window "
             f"{window[0]:02d}:00-{window[1]:02d}:00")
        return watcher, q, stop_event, t

    except Exception as e:
        _log(f"[watcher] WARN: {e}")
        return None


def _reconcile_once(cfg: dict, index_queue) -> None:
    from config_loader import data_dir, resolve
    from watcher import reconcile

    priority = ((cfg.get("indexing") or {}).get("reconcile_priority") or [])
    plan = reconcile.plan(cfg.get("watched_folders", []),
                          resolve(cfg["storage"]["metadata_db"]), data_dir=data_dir(),
                          priority=[str(p) for p in priority])
    _log(f"[watcher] reconcile: {plan.summary()}")
    reconcile.enqueue(plan, index_queue)


def _reconcile_loop(cfg: dict, index_queue, stop_event: threading.Event,
                    window: tuple[int, int]) -> None:
    """Reconcile at start, then once a night when the window opens."""
    last_night = None
    first = True
    while not stop_event.is_set():
        now = datetime.now()
        due = first or (in_window(now.hour, window) and last_night != now.date())
        if due:
            try:
                _reconcile_once(cfg, index_queue)
            except Exception as exc:
                _log(f"[watcher] reconcile failed: {type(exc).__name__}: {exc}")
            if in_window(now.hour, window):
                last_night = now.date()
            first = False
        stop_event.wait(60)


WATCHER_RETRY_SECONDS = 60.0


def start_single_watcher(cfg: dict, stop: threading.Event,
                         retry_seconds: float = WATCHER_RETRY_SECONDS) -> tuple | None:
    """Start the watcher only in the one process holding the store's watcher lock.

    Every client session starts a server, and each server started a watcher:
    on 2026-10-08 eleven watched the same folders and two indexers parsed one
    file at once. The others wait here, trying again every `retry_seconds`,
    and take over when the holder exits or dies (the OS frees its lock).
    Returns (runtime, lock), or None once `stop` is set or the start failed.
    """
    import os

    from config_loader import resolve
    from storage.write_lock import holder, try_hold

    store = resolve(cfg["storage"]["lancedb_path"])
    waiting_logged = False
    while not stop.is_set():
        lock = try_hold(store, owner=f"watcher pid {os.getpid()}")
        if lock is not None:
            runtime = start_watcher(cfg)
            if runtime is None:
                lock.release()
                return None
            return runtime, lock
        if not waiting_logged:
            who = holder(store, kind="watcher")
            _log(f"[watcher] already running in pid {who.get('pid', '?')}; "
                 f"this server will take over if it stops")
            waiting_logged = True
        stop.wait(retry_seconds)
    return None


def _shutdown_watcher_runtime(runtime: tuple | None) -> None:
    """Stop new events, abort a running indexer, finish immediate tasks.

    The indexer is killed rather than awaited: a large PDF takes hours, and a
    stop that waits for it cannot be told from a hang. Its document is
    committed whole or not at all and is picked up again by the reconcile
    scan at the next start.
    """
    if runtime is None:
        return
    watcher, index_queue, stop_event, worker_thread = runtime
    watcher.stop()
    _INDEXER_ABORT.set()
    stop_event.set()
    index_queue.wake()
    worker_thread.join()


def _run_daemon_loop(runtime: tuple, sleep=None) -> None:
    if sleep is None:
        import time as time_module
        sleep = time_module.sleep
    try:
        while True:
            sleep(1.0)
    except KeyboardInterrupt:
        print("Daemon stopped by user")
    finally:
        _shutdown_watcher_runtime(runtime)


async def _run_mcp(cfg: dict):
    from rag_server.server import run

    watcher_stop = threading.Event()
    
    async def run_background_tasks():
        _log("[mcp] running background warmup & watcher startup...")
        try:
            await asyncio.to_thread(warmup, cfg)
        except Exception as e:
            _log(f"[mcp] warmup error in background: {e}")
        finally:
            startup.end_imports()  # whatever happened, never leave calls waiting
        try:
            return await asyncio.to_thread(start_single_watcher, cfg, watcher_stop)
        except Exception as e:
            _log(f"[mcp] watcher startup error in background: {e}")
            return None

    # Closed before the server reads its first request; warmup opens it once
    # the heavy imports are done.
    from rag_server import startup
    startup.begin_imports()
    background_task = asyncio.create_task(run_background_tasks())
    try:
        await run()
    finally:
        watcher_stop.set()
        claimed = await background_task
        if claimed is not None:
            runtime, lock = claimed
            try:
                await asyncio.to_thread(_shutdown_watcher_runtime, runtime)
            finally:
                lock.release()


def main():
    import sys
    cfg = _cfg()

    # Finish the read-only index check before accepting a request or starting a watcher.
    from embedder.client import _DEFAULT_PROVIDER
    from storage.fts_index import FTSIndexError, require_fts_index
    try:
        require_fts_index(ROOT / cfg["storage"]["lancedb_path"], _DEFAULT_PROVIDER.get_dimension())
    except FTSIndexError as exc:
        raise SystemExit(f"[startup] {exc}") from exc
    _log("[startup] FTS_READY")

    if "--daemon" in sys.argv:
        import logging
        from logging.handlers import TimedRotatingFileHandler

        log_dir = ROOT / "storage"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "flying_rag.log"

        handler = TimedRotatingFileHandler(
            log_file,
            when="midnight",
            interval=1,
            backupCount=5,
            encoding="utf-8"
        )
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        handler.setFormatter(formatter)

        logger = logging.getLogger("flying_rag")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        class StreamToLogger:
            def __init__(self, logger, log_level):
                self.logger = logger
                self.log_level = log_level
            def write(self, buf):
                for line in buf.rstrip().splitlines():
                    if line.strip():
                        self.logger.log(self.log_level, line.rstrip())
            def flush(self):
                pass

        sys.stdout = StreamToLogger(logger, logging.INFO)
        sys.stderr = StreamToLogger(logger, logging.ERROR)

        print("Flying RAG MCP Daemon started")
        init_storage(cfg)
        warmup(cfg)
        from config_loader import resolve
        from storage.write_lock import holder, try_hold
        store = resolve(cfg["storage"]["lancedb_path"])
        lock = try_hold(store, owner=f"daemon watcher pid {os.getpid()}")
        if lock is None:
            who = holder(store, kind="watcher")
            print(f"Error: the corpus already has a watcher (pid {who.get('pid', '?')})")
            sys.exit(1)
        runtime = start_watcher(cfg)
        if runtime is None:
            lock.release()
            print("Error: Watcher failed to start in daemon mode")
            sys.exit(1)
        claimed = (runtime, lock)

        print("Daemon running. Press Ctrl+C to stop.")
        watcher_data, lock = claimed
        try:
            _run_daemon_loop(watcher_data)
        finally:
            lock.release()
    else:
        # Before anything reads stdin: the JSON-RPC channel is read through a
        # private handle, so a DLL loaded later cannot stall on the pipe.
        from rag_server import startup
        startup.detach_stdin()
        _log("Flying RAG MCP v0.1")
        init_storage(cfg)
        _log("[mcp] Starting stdio server...")
        asyncio.run(_run_mcp(cfg))


if __name__ == "__main__":
    main()
