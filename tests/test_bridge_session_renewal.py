"""The stdio bridge survives a P2 restart.

The bridge kept the MCP session id of the server it first talked to. After P2
restarted, every call from all seven registered clients came back with
"Session not found" until each application was restarted by hand.
"""
from __future__ import annotations

import asyncio
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Server:
    """A real MCP streamable-HTTP app on its own thread, restartable."""

    def __init__(self, port: int):
        self.port = port
        self._thread = None
        self._server = None

    def start(self):
        import mcp.types as mt
        import uvicorn
        from mcp.server import Server
        from mcp.server.transport_security import TransportSecuritySettings

        async def on_list_tools(ctx, params):
            return mt.ListToolsResult(tools=[mt.Tool(name="probe", description="p",
                                                     inputSchema={"type": "object"})])

        app = Server("probe", on_list_tools=on_list_tools)
        authority = f"127.0.0.1:{self.port}"
        sec = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                        allowed_hosts=[authority],
                                        allowed_origins=[f"http://{authority}"])
        asgi = app.streamable_http_app(host="127.0.0.1", json_response=True, transport_security=sec)
        self._server = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=self.port,
                                                     log_level="error"))
        self._thread = threading.Thread(target=lambda: asyncio.run(self._server.serve()), daemon=True)
        self._thread.start()
        deadline = time.time() + 20
        while not self._server.started:
            if time.time() > deadline:
                raise RuntimeError("test server did not start")
            time.sleep(0.05)

    def stop(self):
        self._server.should_exit = True
        self._thread.join(timeout=20)


class BridgeSessionRenewalTests(unittest.TestCase):
    def test_calls_after_a_server_restart_renew_the_session(self):
        from rag_server.stdio_bridge import BoundedLoopbackBridge

        port = _free_port()
        server = _Server(port)
        server.start()
        out = []
        bridge = BoundedLoopbackBridge(f"http://127.0.0.1:{port}/mcp", token="")
        bridge._emit_stdout = out.append
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "t", "version": "1"}}}
        try:
            bridge._init_msg = dict(init)
            bridge._process_request(init, 1, False, False)
            bridge._process_request({"jsonrpc": "2.0", "method": "notifications/initialized"},
                                    None, True, False)
            bridge._process_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, 2, False, False)
            self.assertEqual(out[-1]["result"]["tools"][0]["name"], "probe")
            first_session = bridge.session_id

            server.stop()          # P2 restarted: its sessions are gone
            server = _Server(port)
            server.start()

            bridge._process_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, 3, False, False)
            self.assertEqual(out[-1].get("id"), 3)
            self.assertIn("result", out[-1], out[-1])
            self.assertNotEqual(bridge.session_id, first_session)
        finally:
            server.stop()

    def test_without_a_remembered_initialize_the_error_is_passed_on(self):
        from rag_server.stdio_bridge import BoundedLoopbackBridge
        bridge = BoundedLoopbackBridge("http://127.0.0.1:9/mcp", token="")
        self.assertFalse(bridge._reinitialize("gone"))


if __name__ == "__main__":
    unittest.main()
