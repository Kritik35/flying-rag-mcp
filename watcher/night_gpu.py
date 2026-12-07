"""Ночная индексация на iGPU, когда видеокарта свободна.

Замер 7 декабря 2026 на ASUS (Ryzen AI 9 HX 370, Radeon 890M, тот же
Qwen3-Embedding-0.6B-Q8_0.gguf, 128 реальных фрагментов, параллельно работал
боевой индексатор):

    CPU, Lemonade llama.cpp b12202              1,5 текста/с
    Vulkan b12359, --parallel 1, -ub 2048       6,5 текста/с   <- лучший
    Vulkan, --parallel 4..8                     6,2-6,3
    Vulkan, GGML_VK_DISABLE_COOPMAT=1           4,2

Без нагрузки: Vulkan 11,7 текста/с, выделенный CPU-сервер 1,0; оба канала
одновременно — 5,3 в сумме (общий кристалл и бюджет мощности), так что
второй эмбеддер рядом с GPU только мешает. Сквозная индексация 8 PDF ПД:
пакет 8 — 6,8 фрагмента/с, пакет 64 — 7,35.

Векторы Vulkan совпали с сохранёнными CPU-векторами: косинус не ниже 0,9988
на 256 фрагментах, так что индекс остаётся однородным. Исследование ЛЕС
(LES_LEMONADE_PERFORMANCE_2026-11-26) дало то же отношение: 48 длинных
текстов, CPU 74,4 с против Vulkan 13,7 с. NPU для этой модели — тупик
(1 текст/с, усечение после 512 токенов).

Видеокарту делит модель ЛЕС 35B на Vulkan; вместе с другим GPU-процессом
она падала с ErrorOutOfDeviceMemory. Поэтому GPU берётся только когда в
Lemonade нет модели на GPU-бэкенде и нет чужого GPU-сервера llama.cpp, и
отпускается перед следующим файлом, как только это меняется. Модели на CPU
и NPU (эмбеддер, FLM для правил и HyDE) видеокарту не занимают. Перед работой векторы GPU сверяются с
CPU на контрольных текстах; расхождение — работа идёт на CPU.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

ENV_URL = "FLYING_RAG_EMBED_URL"
DEFAULT_PORT = 18097
DEFAULT_ARGS = ["--parallel", "1", "--ctx-size", "8192", "--batch-size", "2048",
                "--ubatch-size", "2048", "-ngl", "99"]
DEFAULT_MIN_PARITY = 0.999
# End-to-end on 8 real project PDFs (10 746 chunks, 2026-12-07): batch 8 gave
# 6.8 chunks/s, batch 64 7.35 (fewer per-batch round trips and thermal checks);
# LES measured the same, 7.4 at 64. A bare embedding probe favoured 8, but the
# indexer pays per batch.
DEFAULT_BATCH = 64
# After a failed start or parity check, stay on CPU this long before trying
# again: otherwise every file of the night would start and probe a server.
RETRY_AFTER_SECONDS = 3600.0
PROBE_TEXTS = [
    "Расход наружного воздуха на одного человека в помещениях с естественным проветриванием.",
    "Таблица 5.1 — Нормируемые значения сопротивления теплопередаче ограждающих конструкций.",
    "Приточно-вытяжная установка П1/В1, расход 12 500 м3/ч, полное давление 650 Па.",
]
_GPU_BACKENDS = ("vulkan", "rocm", "metal", "cuda")


def _log(msg: str) -> None:
    print(f"[night-gpu] {msg}", file=sys.stderr, flush=True)


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get_json(url: str, timeout: float = 5.0) -> dict:
    with _opener().open(url, timeout=timeout) as resp:
        return json.load(resp)


def _post_embeddings(url: str, model: str, texts: list[str], timeout: float = 120.0) -> list[list[float]]:
    req = urllib.request.Request(url, data=json.dumps({"model": model, "input": texts}).encode(),
                                 headers={"Content-Type": "application/json"})
    with _opener().open(req, timeout=timeout) as resp:
        data = json.load(resp)
    return [item["embedding"] for item in sorted(data["data"], key=lambda x: x["index"])]


def _cos(a, b) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def settings(cfg: dict) -> dict:
    emb = (cfg.get("embedder") or {})
    lem = (cfg.get("lemonade") or {})
    night = dict(emb.get("night_gpu") or {})
    base = emb.get("base_url") or lem.get("base_url") or "http://127.0.0.1:13305/api/v1"
    night.setdefault("enabled", True)
    night.setdefault("port", DEFAULT_PORT)
    night.setdefault("args", DEFAULT_ARGS)
    night.setdefault("min_parity", DEFAULT_MIN_PARITY)
    night.setdefault("server", str(Path.home() / ".cache/lemonade/bin/llamacpp/vulkan/llama-server.exe"))
    night["lemonade_base"] = base.rstrip("/")
    night["model"] = emb.get("model") or lem.get("model") or "Qwen3-Embedding-0.6B-GGUF"
    return night


class NightGpuEmbedder:
    """A Vulkan llama-server for the indexer, only while the GPU is free."""

    def __init__(self, cfg: dict, *, popen=subprocess.Popen, clock=time.monotonic,
                 process_iter: Optional[Callable] = None) -> None:
        self.cfg = settings(cfg)
        self._popen = popen
        self._clock = clock
        self._process_iter = process_iter
        self._proc = None
        self.url: str | None = None
        self.last_reason = ""
        self._retry_at = 0.0
        # Several night workers share one server: start, stop and the GPU
        # check happen under one lock, and the server is stopped only when
        # no worker is in the middle of a document.
        import threading
        self._lock = threading.RLock()
        self._users = 0

    # ── GPU availability ────────────────────────────────────────────────
    def _lemonade_health(self) -> dict:
        return _get_json(self.cfg["lemonade_base"] + "/health")

    def gpu_busy_reason(self) -> str:
        """Why the GPU is not ours to use, or '' when it is free."""
        try:
            health = self._lemonade_health()
        except Exception as exc:
            return f"Lemonade health unavailable: {exc}"
        for model in health.get("all_models_loaded", []) or []:
            backend = str((model.get("recipe_options") or {}).get("llamacpp_backend", "")).lower()
            device = str(model.get("device", "")).lower()
            # CPU and NPU models (the CPU embedder, FLM rules/HyDE models on
            # the NPU) leave the iGPU free; anything on a GPU backend does not.
            if backend in _GPU_BACKENDS or device not in ("", "cpu", "npu"):
                return f"{model.get('model_name')} runs on {backend or device}"
        own = self._proc.pid if self._proc is not None else None
        try:
            import psutil
            procs = self._process_iter() if self._process_iter else psutil.process_iter(["pid", "name", "exe"])
            for p in procs:
                info = p.info if hasattr(p, "info") else p
                if info.get("pid") == own:
                    continue
                name = (info.get("name") or "").lower()
                exe = (info.get("exe") or "").lower()
                if name.startswith("llama-server") and any(b in exe for b in _GPU_BACKENDS):
                    return f"another GPU llama-server (pid {info.get('pid')})"
        except Exception:
            pass
        return ""

    # ── lifecycle ───────────────────────────────────────────────────────
    def _model_path(self) -> str | None:
        configured = self.cfg.get("model_path")
        if configured:
            return configured
        try:
            for model in self._lemonade_health().get("all_models_loaded", []) or []:
                if model.get("model_name") == self.cfg["model"]:
                    cmd = model.get("launch_command") or []
                    if "-m" in cmd:
                        return cmd[cmd.index("-m") + 1]
        except Exception:
            pass
        hub = Path.home() / ".cache/huggingface/hub"
        found = sorted(hub.glob("models--Qwen--Qwen3-Embedding-0.6B-GGUF/snapshots/*/Qwen3-Embedding-0.6B-Q8_0.gguf"))
        return str(found[-1]) if found else None

    def _parity(self, url: str) -> float:
        cpu_url = self.cfg["lemonade_base"] + "/embeddings"
        cpu = _post_embeddings(cpu_url, self.cfg["model"], PROBE_TEXTS)
        gpu = _post_embeddings(url, self.cfg["model"], PROBE_TEXTS)
        return min(_cos(a, b) for a, b in zip(cpu, gpu))

    def ensure(self) -> str | None:
        with self._lock:
            return self._ensure()

    def acquire(self) -> dict:
        """Environment for one indexer run; pair with release()."""
        with self._lock:
            env = self.env()
            self._users += 1
            return env

    def release(self) -> None:
        with self._lock:
            self._users = max(0, self._users - 1)

    def release_if_idle(self) -> None:
        """Stop the server outside the window once no run uses it."""
        with self._lock:
            if self._users == 0:
                self.stop()

    def _ensure(self) -> str | None:
        """URL of a verified GPU embedder, or None to stay on CPU."""
        if not self.cfg.get("enabled", True):
            self.last_reason = "disabled in config"
            return None
        busy = self.gpu_busy_reason()
        if busy:
            if self._proc is not None:
                _log(f"releasing GPU: {busy}")
                self.stop()
            self.last_reason = busy
            return None
        if self._proc is not None and self._proc.poll() is None and self.url:
            return self.url
        self.stop()
        if self._clock() < self._retry_at:
            return None
        url = self._start()
        if url is None:
            self._retry_at = self._clock() + float(self.cfg.get("retry_after_seconds",
                                                                RETRY_AFTER_SECONDS))
        return url

    def _start(self) -> str | None:
        server = Path(self.cfg["server"]).expanduser()
        model = self._model_path()
        if not server.exists() or not model:
            self.last_reason = f"no Vulkan server or model (server={server.exists()}, model={bool(model)})"
            return None
        port = int(self.cfg["port"])
        args = [str(server), "-m", model, "--embeddings", "--alias", self.cfg["model"],
                "--host", "127.0.0.1", "--port", str(port), *[str(a) for a in self.cfg["args"]]]
        try:
            self._proc = self._popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            self.last_reason = f"start failed: {exc}"
            return None
        base = f"http://127.0.0.1:{port}"
        deadline = self._clock() + 90
        while self._clock() < deadline:
            if self._proc.poll() is not None:
                self.last_reason = f"server exited with {self._proc.returncode}"
                self._proc = None
                return None
            try:
                if _get_json(base + "/health", timeout=2).get("status") == "ok":
                    break
            except Exception:
                time.sleep(1)
        else:
            self.last_reason = "server did not become healthy"
            self.stop()
            return None
        url = base + "/v1/embeddings"
        try:
            parity = self._parity(url)
        except Exception as exc:
            self.last_reason = f"parity check failed: {exc}"
            self.stop()
            return None
        if parity < float(self.cfg["min_parity"]):
            self.last_reason = f"parity {parity:.4f} below {self.cfg['min_parity']}"
            _log(self.last_reason + "; staying on CPU")
            self.stop()
            return None
        _log(f"GPU embedder ready on :{port}, parity {parity:.4f}")
        self.url = url
        self.last_reason = ""
        return url

    def stop(self) -> None:
        proc, self._proc, self.url = self._proc, None, None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        _log("GPU embedder stopped")

    def env(self) -> dict:
        """Environment for an indexer run: the GPU URL when one is ready."""
        url = self.ensure()
        env = dict(os.environ)
        for key in (ENV_URL, "FLYING_RAG_EMBED_BATCH", "FLYING_RAG_THERMAL_PROFILE"):
            env.pop(key, None)
        if url:
            env[ENV_URL] = url
            env["FLYING_RAG_EMBED_BATCH"] = str(int(self.cfg.get("batch_size", DEFAULT_BATCH)))
            env["FLYING_RAG_THERMAL_PROFILE"] = "night"
        return env
