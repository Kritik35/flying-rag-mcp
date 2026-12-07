"""P2 rebuilds its HTTP listener when the socket dies under it.

On 2026-12-06 a failed accept (WinError 64) made the Proactor loop close the
listening socket of P2 for good. The process, its watcher and its indexer ran
on for a day while every MCP client got "connection refused", and the
controller took the dead port for a stopped service.
"""
from __future__ import annotations

import asyncio
import socket
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _alive(port: int) -> bool:
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 2)
        w.close()
        return True
    except Exception:
        return False


class ListenerRecoveryTests(unittest.TestCase):
    def test_a_closed_listening_socket_is_rebuilt(self):
        import uvicorn
        from rag_server.persistent_service import serve_with_listener_watch

        port = _free_port()
        stop = {"now": False}
        servers = []
        seen = {"lost": 0, "alive_after_restart": False}

        def make_server():
            server = uvicorn.Server(uvicorn.Config(_app, host="127.0.0.1", port=port,
                                                   log_level="error", lifespan="on"))
            servers.append(server)
            return server

        async def scenario():
            async def driver():
                while not (servers and servers[0].started):
                    await asyncio.sleep(0.05)
                self.assertTrue(await _alive(port))
                # What the Proactor loop does after a failed accept: the
                # listening socket is closed, the server object lives on.
                for srv in servers[0].servers:
                    srv.close()
                self.assertFalse(await _alive(port))
                while len(servers) < 2 or not servers[1].started:
                    await asyncio.sleep(0.05)
                seen["alive_after_restart"] = await _alive(port)
                stop["now"] = True
                servers[1].should_exit = True

            task = asyncio.create_task(driver())
            restarts = await asyncio.wait_for(serve_with_listener_watch(
                make_server, listener_alive=lambda: _alive(port),
                stop_requested=lambda: stop["now"], probe_seconds=0.2,
                on_lost=lambda: seen.__setitem__("lost", seen["lost"] + 1)), timeout=60)
            await task
            return restarts

        restarts = asyncio.run(scenario())
        self.assertEqual(restarts, 1)
        self.assertEqual(seen["lost"], 1)
        self.assertTrue(seen["alive_after_restart"])

    def test_a_requested_stop_is_not_restarted(self):
        import uvicorn
        from rag_server.persistent_service import serve_with_listener_watch

        port = _free_port()
        made = []

        def make_server():
            server = uvicorn.Server(uvicorn.Config(_app, host="127.0.0.1", port=port,
                                                   log_level="error", lifespan="on"))
            made.append(server)
            return server

        async def scenario():
            async def stopper():
                while not (made and made[0].started):
                    await asyncio.sleep(0.05)
                made[0].should_exit = True
            task = asyncio.create_task(stopper())
            restarts = await asyncio.wait_for(serve_with_listener_watch(
                make_server, listener_alive=lambda: _alive(port),
                stop_requested=lambda: False, probe_seconds=0.2), timeout=30)
            await task
            return restarts

        self.assertEqual(asyncio.run(scenario()), 0)
        self.assertEqual(len(made), 1)


if __name__ == "__main__":
    unittest.main()
