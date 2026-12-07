"""Наблюдатель ждал индексатор вечно — и один зависший файл останавливал всё.

`main.py:_run_indexer` запускал индексатор и звал `process.wait()` без
таймаута, вывод отправлял в DEVNULL, а stdin оставлял унаследованным от
MCP-канала. Индексатор на небольшом .xml завис 26.09 и простоял больше суток:
стек пустой, ноль секунд процессора — он встал ещё до первой строки Python.
Рабочий поток наблюдателя последовательный, так что за неделю проиндексировано
пять файлов; кто-то убивал зомби вручную скриптом с жёстко вписанными PID.

Сторож отличает зависание от медленной работы по расходу процессора. Большой
PDF индексируется десятки минут — но всё это время тратит процессор. Зависший
процесс не тратит ничего. Поэтому убивает не часы, а отсутствие прогресса:
если за `stall_seconds` дерево процесса не потратило процессора, оно убивается
целиком (на Windows у venv-лаунчера есть дочерний интерпретатор). Жёсткий
предел тоже есть, но большой — на случай бесконечного цикла.
"""
from __future__ import annotations

import subprocess
import unittest

from watcher.indexer_run import IndexerStalled, IndexerTimedOut, watch


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeProcess:
    def __init__(self, exits_at=None, returncode=0):
        self.exits_at = exits_at
        self.returncode = None
        self._rc = returncode
        self.clock = None
        self.killed = False

    def poll(self):
        if self.exits_at is not None and self.clock.now() >= self.exits_at:
            self.returncode = self._rc
        return self.returncode


def run(proc, cpu_fn, **kw):
    clock = FakeClock()
    proc.clock = clock
    killed = []
    return watch(proc, cpu_seconds=cpu_fn, kill_tree=lambda p: killed.append(p),
                 now=clock.now, sleep=clock.sleep, poll_seconds=5, **kw), killed


class WatchdogTests(unittest.TestCase):
    def test_a_normal_run_returns_its_exit_code(self):
        proc = FakeProcess(exits_at=30, returncode=0)
        rc, killed = run(proc, cpu_fn=lambda p: proc.clock.now(),
                         stall_seconds=60, hard_timeout=3600)

        self.assertEqual(rc, 0)
        self.assertEqual(killed, [])

    def test_a_process_that_spends_no_cpu_is_killed_as_stalled(self):
        """Ровно наблюдённое зависание: ноль процессора, выхода нет."""
        proc = FakeProcess(exits_at=None)
        with self.assertRaises(IndexerStalled):
            run(proc, cpu_fn=lambda p: 0.0, stall_seconds=60, hard_timeout=3600)

    def test_the_stalled_tree_is_killed(self):
        proc = FakeProcess(exits_at=None)
        killed = []
        clock = FakeClock()
        proc.clock = clock
        with self.assertRaises(IndexerStalled):
            watch(proc, cpu_seconds=lambda p: 0.0, kill_tree=killed.append,
                  now=clock.now, sleep=clock.sleep, poll_seconds=5,
                  stall_seconds=60, hard_timeout=3600)
        self.assertEqual(killed, [proc])

    def test_a_slow_but_working_process_is_left_alone(self):
        """Большой PDF: 40 минут, но процессор тратится всё время."""
        proc = FakeProcess(exits_at=2400, returncode=0)
        rc, killed = run(proc, cpu_fn=lambda p: proc.clock.now() * 0.5,
                         stall_seconds=60, hard_timeout=7200)

        self.assertEqual(rc, 0)
        self.assertEqual(killed, [])

    def test_the_hard_limit_still_applies_to_an_endless_loop(self):
        proc = FakeProcess(exits_at=None)
        with self.assertRaises(IndexerTimedOut):
            run(proc, cpu_fn=lambda p: proc.clock.now(), stall_seconds=60,
                hard_timeout=600)

    def test_cpu_measurement_failure_is_not_a_stall(self):
        """Если процессор измерить нельзя, решает только жёсткий предел."""
        proc = FakeProcess(exits_at=120, returncode=0)
        rc, _ = run(proc, cpu_fn=lambda p: None, stall_seconds=60, hard_timeout=3600)

        self.assertEqual(rc, 0)


class LaunchTests(unittest.TestCase):
    def test_stdin_is_not_inherited_and_output_is_kept(self):
        """stdin MCP-сервера — это канал JSON-RPC; дочернему он не нужен.
        Вывод пишется в журнал, а не в DEVNULL: иначе причину не узнать."""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from watcher import indexer_run

        log = Path(tempfile.mkdtemp()) / "indexer.log"
        with patch("subprocess.Popen") as popen, \
                patch.object(indexer_run, "watch", return_value=0):
            indexer_run.run_indexer(Path("файл.xml"), log_path=log)

        kwargs = popen.call_args.kwargs
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIsNot(kwargs["stdout"], subprocess.DEVNULL)
        self.assertTrue(log.exists())


if __name__ == "__main__":
    unittest.main()


class EmbeddingElsewhereTests(unittest.TestCase):
    """The embedding runs in Lemonade or the GPU server, not in the indexer.

    Through 115 batches the indexer itself spent almost no CPU and was killed
    as stalled on 2026-12-06 while it worked. New log output is progress.
    """

    def test_growing_output_keeps_a_cpu_idle_indexer_alive(self):
        proc = FakeProcess(exits_at=3000, returncode=0)
        clock = FakeClock()
        proc.clock = clock
        killed = []
        rc = watch(proc, cpu_seconds=lambda p: 1.0, kill_tree=killed.append,
                   now=clock.now, sleep=clock.sleep, poll_seconds=5,
                   stall_seconds=600, hard_timeout=10_000,
                   output_size=lambda: int(clock.now()))   # a line per second
        self.assertEqual(rc, 0)
        self.assertEqual(killed, [])

    def test_no_cpu_and_no_output_is_still_a_stall(self):
        proc = FakeProcess(exits_at=None)
        clock = FakeClock()
        proc.clock = clock
        with self.assertRaises(IndexerStalled):
            watch(proc, cpu_seconds=lambda p: 1.0, kill_tree=lambda p: None,
                  now=clock.now, sleep=clock.sleep, poll_seconds=5,
                  stall_seconds=600, hard_timeout=10_000, output_size=lambda: 42)

    def test_abort_kills_at_once(self):
        import threading
        from watcher.indexer_run import IndexerAborted
        proc = FakeProcess(exits_at=None)
        clock = FakeClock()
        proc.clock = clock
        abort = threading.Event()
        abort.set()
        killed = []
        with self.assertRaises(IndexerAborted):
            watch(proc, cpu_seconds=lambda p: 1.0, kill_tree=killed.append,
                  now=clock.now, sleep=clock.sleep, poll_seconds=5,
                  stall_seconds=600, hard_timeout=10_000, abort=abort)
        self.assertEqual(killed, [proc])


class NightProfileTests(unittest.TestCase):
    def test_night_profile_relaxes_pauses_and_batch_size_follows_env(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from embedder.thermal import ThermalController

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text("indexing:\n  batch_cooldown_sec: 1.0\n  thermal_control:\n"
                           "    enabled: true\n    target_temp_low: 60\n    target_temp_high: 75\n"
                           "    cooldown_min: 0.8\n    cooldown_max: 6.0\n"
                           "lemonade:\n  batch_size: 6\n", encoding="utf-8")
            day = ThermalController(cfg)
            self.assertEqual((day.target_temp_high, day.cooldown_max, day.emergency_temp),
                             (75.0, 6.0, 80.0))
            with patch.dict(os.environ, {"FLYING_RAG_THERMAL_PROFILE": "night",
                                         "FLYING_RAG_EMBED_BATCH": "8",
                                         "FLYING_RAG_CONFIG": str(cfg)}):
                night = ThermalController(cfg)
                from embedder.batcher import get_batch_settings
                self.assertEqual(get_batch_settings().batch_size, 8)
            self.assertEqual((night.target_temp_low, night.cooldown_max, night.emergency_temp,
                              night.default_cooldown), (78.0, 2.0, 92.0, 0.0))
