"""The night GPU embedder takes the iGPU only when nobody else uses it.

The LES 35B model shares the Radeon 890M; together with another GPU process
it failed with ErrorOutOfDeviceMemory. Vectors from the GPU server must match
the CPU ones the index was built with.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from watcher import night_gpu  # noqa: E402

CPU_EMBEDDER = {"model_name": "Qwen3-Embedding-0.6B-GGUF", "type": "embedding", "device": "cpu",
                "recipe_options": {"llamacpp_backend": "cpu"},
                "launch_command": ["llama-server.exe", "-m", "C:/models/q.gguf"]}
LES_35B = {"model_name": "Qwen3.6-35B", "type": "llm", "device": "gpu",
           "recipe_options": {"llamacpp_backend": "vulkan"}}


class FakeProc:
    def __init__(self, *a, **kw):
        self.args = a[0] if a else []
        self.pid = 4242
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.returncode = -9


class NightGpuTests(unittest.TestCase):
    def _embedder(self, loaded, processes=()):
        started = []

        def popen(args, **kw):
            proc = FakeProc(args)
            started.append(proc)
            return proc

        emb = night_gpu.NightGpuEmbedder({"embedder": {"night_gpu": {"server": __file__}}},
                                          popen=popen, process_iter=lambda: list(processes))
        emb._lemonade_health = lambda: {"all_models_loaded": loaded}
        return emb, started

    def test_a_model_on_the_gpu_keeps_the_gpu_for_les(self):
        emb, started = self._embedder([CPU_EMBEDDER, LES_35B])
        self.assertIsNone(emb.ensure())
        self.assertIn("vulkan", emb.last_reason)
        self.assertEqual(started, [])

    def test_npu_and_cpu_models_leave_the_gpu_free(self):
        flm = {"model_name": "qwen3.5-9b-FLM", "type": "llm", "device": "npu",
               "recipe": "flm", "recipe_options": {}}
        emb, _ = self._embedder([CPU_EMBEDDER, flm])
        self.assertEqual(emb.gpu_busy_reason(), "")

    def test_a_foreign_gpu_llama_server_keeps_the_gpu(self):
        other = {"pid": 77, "name": "llama-server.exe",
                 "exe": r"C:\les\llamacpp\vulkan\llama-server.exe"}
        emb, _ = self._embedder([CPU_EMBEDDER], processes=[other])
        self.assertIn("pid 77", emb.gpu_busy_reason())

    def test_free_gpu_and_matching_vectors_give_a_gpu_url(self):
        emb, started = self._embedder([CPU_EMBEDDER])
        with patch.object(night_gpu, "_get_json", return_value={"status": "ok"}), \
             patch.object(night_gpu, "_post_embeddings", return_value=[[1.0, 0.0]] * 3):
            url = emb.ensure()
        self.assertEqual(url, "http://127.0.0.1:18097/v1/embeddings")
        args = started[0].args
        self.assertIn("C:/models/q.gguf", args)            # the model Lemonade serves
        self.assertEqual(args[args.index("--ubatch-size") + 1], "2048")
        env = emb.env()
        self.assertEqual(env[night_gpu.ENV_URL], url)

    def test_divergent_vectors_stay_on_cpu(self):
        emb, started = self._embedder([CPU_EMBEDDER])
        replies = iter([[[1.0, 0.0]] * 3, [[0.0, 1.0]] * 3])
        with patch.object(night_gpu, "_get_json", return_value={"status": "ok"}), \
             patch.object(night_gpu, "_post_embeddings", side_effect=lambda *a, **k: next(replies)):
            self.assertIsNone(emb.ensure())
        self.assertIn("parity", emb.last_reason)
        self.assertTrue(started[0].terminated)
        # No new server for every file of the night after a failed check.
        self.assertNotIn(night_gpu.ENV_URL, emb.env())
        self.assertEqual(len(started), 1)

    def test_the_gpu_is_released_when_les_loads_its_model(self):
        emb, started = self._embedder([CPU_EMBEDDER])
        with patch.object(night_gpu, "_get_json", return_value={"status": "ok"}), \
             patch.object(night_gpu, "_post_embeddings", return_value=[[1.0, 0.0]] * 3):
            self.assertIsNotNone(emb.ensure())
        emb._lemonade_health = lambda: {"all_models_loaded": [CPU_EMBEDDER, LES_35B]}
        self.assertIsNone(emb.ensure())
        self.assertTrue(started[0].terminated)

    def test_a_shared_server_outlives_the_window_while_a_worker_uses_it(self):
        emb, started = self._embedder([CPU_EMBEDDER])
        with patch.object(night_gpu, "_get_json", return_value={"status": "ok"}),              patch.object(night_gpu, "_post_embeddings", return_value=[[1.0, 0.0]] * 3):
            env_a = emb.acquire()
            env_b = emb.acquire()
        self.assertEqual(env_a[night_gpu.ENV_URL], env_b[night_gpu.ENV_URL])
        self.assertEqual(len(started), 1)          # one server for both workers
        emb.release()
        emb.release_if_idle()                       # the other is still embedding
        self.assertFalse(started[0].terminated)
        emb.release()
        emb.release_if_idle()
        self.assertTrue(started[0].terminated)

    def test_disabled_in_config(self):
        emb = night_gpu.NightGpuEmbedder({"embedder": {"night_gpu": {"enabled": False}}})
        self.assertIsNone(emb.ensure())


if __name__ == "__main__":
    unittest.main()
