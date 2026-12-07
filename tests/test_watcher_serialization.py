from __future__ import annotations

import asyncio
import threading
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main
from watcher.monitor import _RagHandler


class WatcherSerializationTests(unittest.TestCase):
    def _task(self, path: str, action: str = "index"):
        return SimpleNamespace(path=Path(path), action=action, priority=1)

    def test_worker_waits_for_indexer_before_starting_next_task(self):
        queue = main.CoalescingIndexQueue()
        queue.push(self._task("first.txt"))
        queue.push(self._task("second.txt"))
        first_started = threading.Event()
        release_first = threading.Event()
        calls: list[Path] = []

        def run_indexer(path: Path):
            calls.append(path)
            if path.name == "first.txt":
                first_started.set()
                release_first.wait(timeout=2)

        worker = main.SequentialWatcherWorker(queue, run_indexer=run_indexer)
        thread = threading.Thread(target=lambda: (worker.run_once(), worker.run_once()))
        thread.start()
        self.assertTrue(first_started.wait(timeout=1))
        self.assertEqual([Path("first.txt")], calls)
        release_first.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual([Path("first.txt"), Path("second.txt")], calls)

    def test_queue_coalesces_repeated_events_for_same_canonical_path(self):
        queue = main.CoalescingIndexQueue()
        queue.push(self._task("folder/../document.txt", "index"))
        queue.push(self._task("document.txt", "reindex"))

        self.assertEqual(1, queue.size())
        task = queue.pop_immediate(timeout=0)
        self.assertIsNotNone(task)
        self.assertEqual("reindex", task.action)

    def test_event_arriving_while_path_is_active_is_requeued(self):
        queue = main.CoalescingIndexQueue()
        queue.push(self._task("document.txt", "index"))
        active = queue.pop_immediate(timeout=0)

        queue.push(self._task("document.txt", "reindex"))
        queue.task_done(active)

        latest = queue.pop_immediate(timeout=0)
        self.assertIsNotNone(latest)
        self.assertEqual("reindex", latest.action)

    def test_full_queue_retains_update_until_capacity_frees(self):
        queue = main.CoalescingIndexQueue(maxsize=1)
        queue.push(self._task("first.txt"))
        queue.push(self._task("second.txt", "reindex"), timeout=0)

        first = queue.pop_immediate(timeout=0)
        queue.task_done(first)
        retained = queue.pop_immediate(timeout=0)
        self.assertEqual(Path("second.txt"), retained.path)
        self.assertEqual("reindex", retained.action)

    def test_saturated_watcher_handler_survives_and_observes_next_event(self):
        queue = main.CoalescingIndexQueue(maxsize=1, enqueue_timeout=0)
        queue.push(self._task("first.txt"))
        handler = _RagHandler(queue)

        handler.on_modified(SimpleNamespace(is_directory=False, src_path="second.txt"))

        first = queue.pop_immediate(timeout=0)
        queue.task_done(first)

        observed = queue.pop_immediate(timeout=0)
        self.assertIsNotNone(observed)
        self.assertEqual(Path("second.txt"), observed.path)

    def test_saturated_watcher_retains_delete_as_immediate(self):
        queue = main.CoalescingIndexQueue(maxsize=1, enqueue_timeout=0)
        queue.push(self._task("first.txt"))
        handler = _RagHandler(queue)

        handler.on_deleted(SimpleNamespace(is_directory=False, src_path="removed.pdf"))
        first = queue.pop_immediate(timeout=0)
        queue.task_done(first)

        retained = queue.pop_immediate(timeout=0)
        self.assertEqual("delete", retained.action)
        self.assertEqual(1, retained.priority.value)

    def test_overflow_coalesces_same_path_to_latest_event(self):
        queue = main.CoalescingIndexQueue(maxsize=1, enqueue_timeout=0)
        queue.push(self._task("first.txt"))
        handler = _RagHandler(queue)

        handler.on_deleted(SimpleNamespace(is_directory=False, src_path="document.pdf"))
        handler.on_created(SimpleNamespace(is_directory=False, src_path="document.pdf"))
        first = queue.pop_immediate(timeout=0)
        queue.task_done(first)

        retained = queue.pop_immediate(timeout=0)
        self.assertEqual("index", retained.action)

    def test_immediate_overflow_is_visible_while_primary_is_deferred(self):
        from watcher.queue import IndexTask, Priority
        queue = main.CoalescingIndexQueue(maxsize=1, enqueue_timeout=0)
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("large.pdf"), action="index"))
        queue.push(IndexTask(priority=Priority.IMMEDIATE, path=Path("urgent.txt"), action="index"))

        self.assertTrue(queue.has_immediate())
        urgent = queue.pop_immediate(timeout=0)
        self.assertEqual(Path("urgent.txt"), urgent.path)
        queue.task_done(urgent)

    def test_distinct_overflow_is_bounded_and_unblocks_after_capacity_frees(self):
        queue = main.CoalescingIndexQueue(maxsize=1, overflow_maxsize=1, enqueue_timeout=0)
        queue.push(self._task("first.txt"))
        queue.push(self._task("second.txt"))
        finished = threading.Event()

        def push_third():
            queue.push(self._task("third.txt"))
            finished.set()

        thread = threading.Thread(target=push_third)
        thread.start()
        self.assertFalse(finished.wait(0.05))
        first = queue.pop_immediate(timeout=0)
        queue.task_done(first)
        self.assertTrue(finished.wait(1.0))
        thread.join(1.0)
        self.assertLessEqual(queue.size(), 2)

    def test_all_deferred_saturation_triggers_pressure_drain(self):
        from watcher.queue import IndexTask, Priority
        queue = main.CoalescingIndexQueue(maxsize=1, overflow_maxsize=1, enqueue_timeout=0)
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("first.pdf"), action="index"))
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("second.pdf"), action="index"))
        finished = threading.Event()

        thread = threading.Thread(target=lambda: (
            queue.push(IndexTask(priority=Priority.IMMEDIATE, path=Path("delete.txt"), action="delete")),
            finished.set(),
        ))
        thread.start()
        self.assertFalse(finished.wait(0.05))

        drained = queue.pop_immediate(timeout=0)
        self.assertIsNotNone(drained)
        queue.task_done(drained)
        self.assertTrue(finished.wait(1.0))
        thread.join(1.0)
        self.assertTrue(queue.has_immediate())

    def test_worker_logs_task_failure_and_continues(self):
        queue = main.CoalescingIndexQueue()
        queue.push(self._task("first.txt"))
        queue.push(self._task("second.txt"))
        calls = []

        def run_indexer(path):
            calls.append(path.name)
            if path.name == "first.txt":
                raise subprocess.CalledProcessError(1, "indexer")

        worker = main.SequentialWatcherWorker(queue, run_indexer=run_indexer)
        with patch.object(main, "_log") as log:
            self.assertFalse(worker.run_once(timeout=0))
            self.assertTrue(worker.run_once(timeout=0))

        self.assertEqual(["first.txt", "second.txt"], calls)
        self.assertTrue(any("failed" in call.args[0] for call in log.call_args_list))

    def test_deferred_batch_does_not_leave_paths_active(self):
        queue = main.CoalescingIndexQueue()
        deferred = self._task("drawing.pdf")
        deferred.priority = 2
        queue.push(deferred)

        self.assertEqual([deferred], queue.pop_all_deferred())
        queue.push(self._task("drawing.pdf"))
        self.assertEqual(1, queue.size())

    def test_worker_run_stops_cleanly_when_stop_event_is_set(self):
        queue = main.CoalescingIndexQueue()
        stop_event = threading.Event()
        worker = main.SequentialWatcherWorker(queue, run_indexer=Mock())
        thread = threading.Thread(target=worker.run, args=(stop_event,))
        thread.start()

        stop_event.set()
        queue.wake()
        thread.join(timeout=1)

        self.assertFalse(thread.is_alive())

    def test_shutdown_leaves_deferred_work_to_the_reconcile_scan(self):
        # Draining every deferred PDF on stop took hours (up to 4 h a file);
        # the reconcile scan at the next start finds what was left.
        from watcher.queue import IndexTask, Priority
        queue = main.CoalescingIndexQueue(maxsize=2, enqueue_timeout=0)
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("first.pdf"), action="index"))
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("second.pdf"), action="index"))
        # Overflow under pressure must not hand deferred work to a stopping worker.
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("third.pdf"), action="index"))
        queue._pressure = True
        queue.push(IndexTask(priority=Priority.IMMEDIATE, path=Path("gone.pdf"), action="delete"))
        seen, deleted = [], []
        worker = main.SequentialWatcherWorker(
            queue, run_indexer=lambda path: seen.append(path.name),
            delete_path=lambda path: deleted.append(path.name))
        stop = threading.Event()
        stop.set()

        worker.run(stop)

        self.assertEqual([], seen)
        self.assertEqual(["gone.pdf"], deleted)

    def test_deferred_work_runs_in_the_night_window_only(self):
        from datetime import datetime
        from watcher.queue import IndexTask, Priority
        queue = main.CoalescingIndexQueue()
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("big.pdf"), action="index"))
        seen = []
        day = main.SequentialWatcherWorker(queue, run_indexer=lambda p: seen.append(p.name),
                                           window=(1, 7), now=lambda: datetime(2026, 12, 7, 14))
        self.assertFalse(day.run_once(timeout=0, drain_deferred=False))
        night = main.SequentialWatcherWorker(queue, run_indexer=lambda p: seen.append(p.name),
                                             window=(1, 7), now=lambda: datetime(2026, 12, 8, 3))
        self.assertTrue(night.run_once(timeout=0, drain_deferred=True))
        self.assertEqual(["big.pdf"], seen)

    def test_night_runs_get_the_gpu_environment(self):
        from watcher.queue import IndexTask, Priority
        queue = main.CoalescingIndexQueue()
        queue.push(IndexTask(priority=Priority.DEFERRED, path=Path("big.pdf"), action="index"))
        calls = []
        night = Mock()
        night.acquire.return_value = {"FLYING_RAG_EMBED_URL": "http://127.0.0.1:18097/v1/embeddings"}
        worker = main.SequentialWatcherWorker(
            queue, run_indexer=lambda path, env=None: calls.append((path.name, env)), night=night)
        worker.run_once(timeout=0, drain_deferred=True)
        self.assertEqual("http://127.0.0.1:18097/v1/embeddings",
                         calls[0][1]["FLYING_RAG_EMBED_URL"])
        night.release.assert_called_once_with()

    def test_night_window_parsing(self):
        self.assertEqual((1, 7), main.night_window({}))
        self.assertEqual((22, 6), main.night_window({"indexing": {"night_window": "22:00-06:00"}}))
        self.assertTrue(main.in_window(23, (22, 6)))
        self.assertTrue(main.in_window(3, (22, 6)))
        self.assertFalse(main.in_window(12, (22, 6)))
        self.assertEqual((1, 7), main.night_window({"indexing": {"night_window": "nonsense"}}))

    def test_shutdown_waits_for_active_indexer_before_returning(self):
        queue = main.CoalescingIndexQueue()
        queue.push(self._task("document.txt"))
        started = threading.Event()
        release = threading.Event()
        watcher = Mock()
        worker = main.SequentialWatcherWorker(
            queue,
            run_indexer=lambda path: (started.set(), release.wait(timeout=2)),
        )
        stop_event = threading.Event()
        worker_thread = threading.Thread(target=worker.run, args=(stop_event,))
        worker_thread.start()
        self.assertTrue(started.wait(timeout=1))
        runtime = (watcher, queue, stop_event, worker_thread)

        shutdown_thread = threading.Thread(target=main._shutdown_watcher_runtime, args=(runtime,))
        shutdown_thread.start()
        self.assertTrue(shutdown_thread.is_alive())
        release.set()
        shutdown_thread.join(timeout=2)

        self.assertFalse(shutdown_thread.is_alive())
        watcher.stop.assert_called_once_with()

    def test_mcp_mode_cleans_up_watcher_runtime(self):
        runtime = (Mock(), Mock(), Mock(), Mock())

        async def server_run():
            await asyncio.sleep(0)

        with patch.object(main, "warmup"), patch.object(main, "start_single_watcher", return_value=(runtime, Mock())), \
             patch.object(main, "_shutdown_watcher_runtime") as shutdown, \
             patch.dict(sys.modules, {"rag_server.server": SimpleNamespace(run=server_run)}):
            asyncio.run(main._run_mcp({}))

        shutdown.assert_called_once_with(runtime)

    def test_daemon_cleanup_uses_safe_runtime_shutdown(self):
        runtime = (Mock(), Mock(), Mock(), Mock())
        with patch.object(main, "_shutdown_watcher_runtime") as shutdown:
            main._run_daemon_loop(runtime, sleep=lambda _: (_ for _ in ()).throw(KeyboardInterrupt))

        shutdown.assert_called_once_with(runtime)

    def test_default_enqueue_timeout_is_finite_and_logged(self):
        queue = main.CoalescingIndexQueue(maxsize=1, enqueue_timeout=0)
        queue.push(self._task("first.txt"))

        with patch.object(main, "_log") as log:
            queue.push(self._task("second.txt"))

        self.assertTrue(any("queue full" in call.args[0] for call in log.call_args_list))

    def test_indexer_failure_propagates_to_the_worker(self):
        with patch("watcher.indexer_run.run_indexer",
                   side_effect=subprocess.CalledProcessError(7, ["indexer.py"])):
            with self.assertRaises(subprocess.CalledProcessError):
                main._run_indexer(Path("document.txt"))


if __name__ == "__main__":
    unittest.main()
