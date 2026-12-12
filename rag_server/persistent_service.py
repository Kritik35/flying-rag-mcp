from __future__ import annotations
"""Production Persistent Multiclient Loopback MCP Service (F38-F46)."""

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Pre-parse bootstrap flags before third-party/config imports so detached
# OS process launches (e.g. Win32_Process.Create / Task Scheduler) work cleanly.
for _idx, _arg in enumerate(sys.argv[1:], start=1):
    if _arg == "--extra-pythonpath" and _idx + 1 < len(sys.argv) and sys.argv[_idx + 1]:
        for _xp in reversed(sys.argv[_idx + 1].split(os.pathsep)):
            if _xp and _xp not in sys.path:
                sys.path.insert(0, _xp)
    elif _arg == "--config" and _idx + 1 < len(sys.argv) and sys.argv[_idx + 1]:
        os.environ["FLYING_RAG_CONFIG"] = sys.argv[_idx + 1]
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("no_proxy", "*")
os.environ.setdefault("PYTHONUTF8", "1")

from jsonschema.validators import validator_for
import mcp.types as mt
from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Route
import uvicorn

from rag_server.admission import AdmissionController, LifecycleTracer
from rag_server.security import BearerAndPolicyASGI, load_or_create_canonical_tokens


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _default_state_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return base / "FlyingRAG" / "persistent_mcp"


def acquire_singleton_lock(lock_path: Path, port: int):
    """Acquire non-blocking Windows file lock and record owner metadata separately."""
    import msvcrt

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path = lock_path.with_suffix(".meta.json")
    f = lock_path.open("a+b")
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        holder = meta_path.read_text(encoding="utf-8", errors="replace").strip() if meta_path.exists() else "locked"
        f.close()
        raise SystemExit(f"Singleton lock active on {lock_path}: {holder}")
    # Only overwrite metadata after exclusive file lock is acquired (clears any stale crash metadata safely)
    meta_path.write_text(
        json.dumps({"pid": os.getpid(), "port": port, "started": time.time()}),
        encoding="utf-8",
    )
    return f


async def serve_with_listener_watch(make_server, *, listener_alive, stop_requested,
                                    probe_seconds: float = 15.0, misses_to_restart: int = 2,
                                    on_lost=None, on_ready=None) -> int:
    """Serve until a stop is requested; rebuild the server if its socket dies.

    On Windows the Proactor loop closes a listening socket for good when an
    accept fails (WinError 64, a client that left before it was accepted).
    On 2026-12-06 P2 ran on for a day with its watcher and indexer while every
    client got "connection refused". `listener_alive` probes the port; after
    `misses_to_restart` failed probes the server is told to exit and a new one
    is built. Returns the number of restarts.
    """
    restarts = 0
    while True:
        server = make_server()
        lost = {"lost": False}

        async def _probe():
            while not getattr(server, "started", False):
                if server.should_exit:
                    return
                await asyncio.sleep(0.05)
            misses = 0
            while not server.should_exit:
                await asyncio.sleep(probe_seconds)
                if server.should_exit or stop_requested():
                    return
                if await listener_alive():
                    misses = 0
                    continue
                misses += 1
                if misses >= misses_to_restart:
                    lost["lost"] = True
                    if on_lost is not None:
                        on_lost()
                    server.should_exit = True
                    return

        if on_ready is not None:
            on_ready(server, restarts)
        probe = asyncio.create_task(_probe())
        try:
            await server.serve()
        finally:
            probe.cancel()
        if not lost["lost"] or stop_requested():
            return restarts
        restarts += 1
        await asyncio.sleep(min(1.0, probe_seconds))


def serve_persistent(
    *,
    host: str = "127.0.0.1",
    port: int = 18091,
    sdk_mode: str = "P2",
    fmt: str = "S1",
    max_active: int = 1,
    max_queue: int = 2,
    allow_mutations: bool = False,
    drain_timeout: float = 15.0,
    graceful_shutdown_timeout: float = 3.0,
    state_dir: Path | None = None,
    lock_file: Path | None = None,
    token_file: Path | None = None,
    stop_file: Path | None = None,
    trace_file: Path | None = None,
    log_file: Path | None = None,
    readonly_lancedb: bool = False,
    watch_folders: bool = False,
    listener_probe_seconds: float = 15.0,
) -> None:
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError(f"Refusing non-loopback bind host: {host}")
    if fmt not in ("S1", "compact", "S2"):
        raise ValueError(f"Unsupported response format: {fmt}")

    sdir = state_dir or _default_state_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_file or (sdir / f"flyingrag_mcp_{port}.lock")
    tok_path = token_file or (sdir / f"flyingrag_mcp_{port}.token.json")
    stop_path = stop_file or (sdir / f"flyingrag_mcp_{port}.stop")

    lock_handle = acquire_singleton_lock(lock_path, port)
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        if log_file.exists() and log_file.stat().st_size >= 5 * 1024 * 1024:
            for generation in (3, 2, 1):
                previous = Path(f"{log_file}.{generation - 1}") if generation > 1 else log_file
                if previous.exists():
                    previous.replace(Path(f"{log_file}.{generation}"))
        stream = log_file.open("a", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = stream
        sys.stderr = stream
    read_token, admin_token, tok_source = load_or_create_canonical_tokens(
        tok_path,
        port=port,
        explicit_token=os.environ.get("FLYING_RAG_MCP_TOKEN") or None,
        explicit_admin=os.environ.get("FLYING_RAG_MCP_ADMIN_TOKEN") or None,
    )

    tracer = LifecycleTracer(trace_file)
    admission = AdmissionController(max_active=max_active, max_queue=max_queue, tracer=tracer)

    import config_loader
    cfg = config_loader.require_config()

    from embedder.client import _DEFAULT_PROVIDER
    from storage.fts_index import require_fts_index
    import main as lifecycle
    import rag_server.server as rag_srv

    lance_dir = config_loader.resolve(cfg["storage"]["lancedb_path"])
    require_fts_index(lance_dir, _DEFAULT_PROVIDER.get_dimension(), allow_unindexed=watch_folders)
    if not readonly_lancedb:
        lifecycle.init_storage(cfg)
    lifecycle.warmup(cfg)

    definitions = rag_srv.get_tool_definitions()
    input_schemas = {d["name"]: d["inputSchema"] for d in definitions}
    validators = {n: validator_for(s)(s) for n, s in input_schemas.items()}
    out_schema = {
        "type": "object",
        "properties": {"result": {"type": ["object", "array"]}},
        "required": ["result"],
        "additionalProperties": False,
    }
    out_validator = validator_for(out_schema)(out_schema)

    def _safe_call(name: str, args: dict):
        if name in ("search_documents", "search_drawings", "search_rules"):
            q = args.get("query", "")
            if isinstance(q, str) and len(q) > 8192:
                return {"status": "error", "message": "Query exceeds maximum allowed length (8192)."}
        if "top_k" in args and isinstance(args["top_k"], (int, float)):
            if args["top_k"] < 1 or args["top_k"] > 50:
                return {"status": "error", "message": "top_k must be between 1 and 50."}
        return rag_srv._safe_result(rag_srv._dispatch(name, args))

    def _validate_args(name: str, arguments: dict) -> str | None:
        v = validators.get(name)
        if v is None:
            return None
        err = next(v.iter_errors(arguments), None)
        if err is None:
            return None
        cat = {
            "required": "missing required argument",
            "type": "incorrect argument type",
            "enum": "unsupported value",
        }.get(err.validator, "invalid arguments")
        return f"Input validation error: {cat}"

    def _pack_result(out):
        is_error = rag_srv._is_error_result(out)
        if fmt == "S2":
            wrapped = {"result": out}
            out_validator.validate(wrapped)
            return mt.CallToolResult.model_validate(
                {"content": [], "structuredContent": wrapped, "isError": is_error})
        text_out = json.dumps(
            out,
            ensure_ascii=False,
            separators=(",", ":") if fmt == "compact" else None,
            indent=None if fmt == "compact" else 2,
        )
        return mt.CallToolResult(content=[mt.TextContent(type="text", text=text_out)], is_error=is_error)

    def _make_tools_list():
        out = []
        listed = {d["name"] for d in rag_srv.enabled_tool_definitions()}
        for d in definitions:
            if d["name"] not in listed:
                continue
            desc = d["description"]
            if d["name"] == "reindex_path" and not allow_mutations:
                desc = f"{desc} [Disabled in persistent read-only retrieval mode]"
            item = {"name": d["name"], "description": desc, "inputSchema": d["inputSchema"]}
            if fmt == "S2":
                item["outputSchema"] = out_schema
            out.append(mt.Tool.model_validate(item))
        return out

    async def _run_tool(name: str, arguments: dict, req_tag: str):
        err = _validate_args(name, arguments)
        if err:
            return mt.CallToolResult(content=[mt.TextContent(type="text", text=err)], is_error=True)
        try:
            out = await admission.execute(_safe_call, req_tag, "http", name, arguments)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger("flying_rag.persistent").exception("Tool failure: %s", name)
            out = rag_srv._safe_result(rag_srv._exception_result(exc))
        if isinstance(out, dict) and out.get("_busy"):
            return mt.CallToolResult(
                content=[
                    mt.TextContent(
                        type="text",
                        text=json.dumps({"status": out.get("status", "busy"), "message": out["message"]}, ensure_ascii=False),
                    )
                ],
                is_error=True,
            )
        return _pack_result(out)

    req_counter = 0

    def _next_req_tag() -> str:
        nonlocal req_counter
        req_counter += 1
        return f"r{req_counter}"

    authority = f"{host}:{port}"
    origin = f"http://{authority}"
    sec_policy = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[authority],
        allowed_origins=[origin],
    )

    def _make_base_asgi():
        """A fresh MCP app: a session manager runs once per instance, so a
        restarted listener needs a new one."""
        if sdk_mode == "P2":
            async def on_list_tools(ctx, params):
                return mt.ListToolsResult(tools=_make_tools_list())

            async def on_call_tool(ctx, params):
                return await _run_tool(params.name, params.arguments or {}, _next_req_tag())

            app = Server(
                "flying-rag",
                on_list_tools=on_list_tools,
                on_call_tool=on_call_tool,
                get_tool_input_schema=input_schemas.get,
            )
            # Stateless: no MCP session to lose. A stateful session ended with
            # every P2 restart and after 30 idle minutes (MCP 2.3
            # session_idle_timeout), and the clients' bridges then got
            # "Session not found" until each application was restarted.
            # The tools keep no per-session state; roles come per request.
            return app.streamable_http_app(host=host, json_response=True, stateless_http=True,
                                           transport_security=sec_policy)
        else:
            app = Server("flying-rag")

            @app.list_tools()
            async def _p1_list():
                return _make_tools_list()

            @app.call_tool()
            async def _p1_call(name: str, arguments: dict):
                res = await _run_tool(name, arguments or {}, _next_req_tag())
                if res.isError:
                    raise RuntimeError(res.content[0].text)
                return res.content

            from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
            manager = StreamableHTTPSessionManager(app=app, json_response=True, security_settings=sec_policy)

            class _Endpoint:
                async def __call__(self, scope, receive, send):
                    await manager.handle_request(scope, receive, send)

            @asynccontextmanager
            async def _lifespan(_app):
                async with manager.run():
                    yield

            return Starlette(routes=[Route("/mcp", _Endpoint(), methods=["GET", "POST", "DELETE"])], lifespan=_lifespan)


    import platform
    import sqlite3
    from importlib.metadata import version

    runtime = {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "mcp": version("mcp"),
        "lancedb": version("lancedb"),
    }

    watcher_runtime = None
    listener_state = {"restarts": 0, "server": None}

    def _health_state():
        return {
            "status": "stopping" if admission.shutting_down else "ok",
            "mode": sdk_mode,
            "sessions": "stateless" if sdk_mode == "P2" else "stateful",
            "runtime": runtime,
            "max_active": max_active,
            "max_queue": max_queue,
            "format": fmt,
            "pid": os.getpid(),
            "token_source": tok_source,
            "mutations_allowed": allow_mutations,
            "watcher_active": watcher_runtime is not None and watcher_runtime[3].is_alive(),
            "shutting_down": admission.shutting_down,
            "active_workers": admission.active_workers,
            "admitted": admission.admitted,
            "rejected_busy": admission.rejected_busy,
            "rejected_shutdown": admission.rejected_shutdown,
            "completed_workers": admission.completed_workers,
            "cancelled_queued": admission.cancelled_queued,
            "cancelled_active": admission.cancelled_active,
            "listener_restarts": listener_state["restarts"],
        }

    def _protected_asgi():
        return BearerAndPolicyASGI(
            _make_base_asgi(),
            read_token=read_token,
            admin_token=admin_token,
            state_fn=_health_state,
            allow_mutations=allow_mutations,
        )

    drain_result_holder: dict = {}

    async def _listener_alive() -> bool:
        try:
            _r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=3)
            w.close()
            try:
                await w.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            return False

    async def _serve():
        nonlocal watcher_runtime

        async def _watch_stop():
            while not stop_path.exists():
                await asyncio.sleep(0.1)
            admission.begin_shutdown()
            tracer.emit("graceful_shutdown_requested")
            # Brief drain-announcement window so /health reports 503 stopping
            # and queued/new HTTP calls receive explicit shutting_down before socket close.
            await asyncio.sleep(0.4)
            current = listener_state["server"]
            if current is not None:
                current.should_exit = True

        watcher_task = asyncio.create_task(_watch_stop())
        folder_lock = None
        try:
            if watch_folders:
                from storage.write_lock import try_hold

                folder_lock = try_hold(lance_dir, owner=f"P2 watcher pid {os.getpid()}")
                if folder_lock is None:
                    raise RuntimeError("The corpus already has a watcher")
                watcher_runtime = lifecycle.start_watcher(cfg)
                if watcher_runtime is None:
                    raise RuntimeError("Could not start the configured folder watcher")
            def _make_server():
                return uvicorn.Server(uvicorn.Config(
                    _protected_asgi(),
                    host=host,
                    port=port,
                    log_level="warning",
                    access_log=False,
                    timeout_graceful_shutdown=graceful_shutdown_timeout,
                ))

            def _ready(server, restarts):
                listener_state["server"] = server
                listener_state["restarts"] = restarts
                tracer.emit("server_ready", port=port, mode=sdk_mode, restarts=restarts)

            def _lost():
                tracer.emit("listener_lost", port=port)
                logging.getLogger("flying_rag.persistent").error(
                    "listener on %s:%s is gone; restarting it", host, port)
                print(f"[p2] listener on {host}:{port} is gone; restarting it",
                      file=sys.stderr, flush=True)

            await serve_with_listener_watch(
                _make_server,
                listener_alive=_listener_alive,
                stop_requested=lambda: admission.shutting_down or stop_path.exists(),
                probe_seconds=listener_probe_seconds,
                on_lost=_lost,
                on_ready=_ready,
            )
            drain_res = await admission.drain(timeout=drain_timeout)
            drain_result_holder.update(drain_res)
            tracer.emit("server_stopped", **drain_res)
        finally:
            watcher_task.cancel()
            try:
                await asyncio.to_thread(lifecycle._shutdown_watcher_runtime, watcher_runtime)
            finally:
                watcher_runtime = None
                if folder_lock is not None:
                    folder_lock.release()

    try:
        asyncio.run(_serve())
    finally:
        try:
            lock_handle.close()
        except Exception:
            pass
        for p in (lock_path, lock_path.with_suffix(".meta.json")):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
    if drain_result_holder.get("forced_timeout"):
        raise SystemExit(2)


def main() -> None:
    ap = argparse.ArgumentParser(description="FlyingRAG Persistent Loopback MCP Service")
    ap.add_argument("--port", type=int, default=_env_int("FLYING_RAG_MCP_PORT", 18091))
    ap.add_argument("--sdk-mode", choices=["P1", "P2"], default=os.environ.get("FLYING_RAG_MCP_SDK", "P2"))
    ap.add_argument("--format", choices=["S1", "compact", "S2"], default=os.environ.get("FLYING_RAG_MCP_FORMAT", "S1"))
    ap.add_argument("--max-active", type=int, default=_env_int("FLYING_RAG_MCP_MAX_ACTIVE", 1))
    ap.add_argument("--max-queue", type=int, default=_env_int("FLYING_RAG_MCP_MAX_QUEUE", 2))
    ap.add_argument("--allow-mutations", action="store_true", default=False)
    ap.add_argument("--drain-timeout", type=float, default=15.0)
    ap.add_argument("--graceful-shutdown-timeout", type=float, default=3.0)
    ap.add_argument("--state-dir", default=os.environ.get("FLYING_RAG_MCP_STATE_DIR", ""))
    ap.add_argument("--lock-file", default=os.environ.get("FLYING_RAG_MCP_LOCK_FILE", ""))
    ap.add_argument("--token-file", default=os.environ.get("FLYING_RAG_MCP_TOKEN_FILE", ""))
    ap.add_argument("--stop-file", default=os.environ.get("FLYING_RAG_MCP_STOP_FILE", ""))
    ap.add_argument("--trace-file", default=os.environ.get("FLYING_RAG_MCP_TRACE_FILE", ""))
    ap.add_argument("--log-file", default=os.environ.get("FLYING_RAG_MCP_LOG_FILE", ""))
    ap.add_argument("--config", default="")
    ap.add_argument("--extra-pythonpath", default="")
    ap.add_argument("--readonly-lancedb", action="store_true", default=False)
    ap.add_argument("--watch-folders", action="store_true")
    args = ap.parse_args()

    serve_persistent(
        port=args.port,
        sdk_mode=args.sdk_mode,
        fmt=args.format,
        max_active=args.max_active,
        max_queue=args.max_queue,
        allow_mutations=args.allow_mutations,
        drain_timeout=args.drain_timeout,
        graceful_shutdown_timeout=args.graceful_shutdown_timeout,
        state_dir=Path(args.state_dir) if args.state_dir else None,
        lock_file=Path(args.lock_file) if args.lock_file else None,
        token_file=Path(args.token_file) if args.token_file else None,
        stop_file=Path(args.stop_file) if args.stop_file else None,
        trace_file=Path(args.trace_file) if args.trace_file else None,
        log_file=Path(args.log_file) if args.log_file else None,
        readonly_lancedb=args.readonly_lancedb,
        watch_folders=args.watch_folders,
    )


if __name__ == "__main__":
    main()
