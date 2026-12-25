import asyncio
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from second_brain_mcp import http_server, server

HOST = "127.0.0.1:8089"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


class HttpServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = http_server.create_app([HOST])
        started, self.stop = asyncio.Event(), asyncio.Event()

        async def lifespan():
            inner = self.app.app
            async with inner.router.lifespan_context(inner):
                started.set()
                await self.stop.wait()

        self.task = asyncio.create_task(lifespan())
        await started.wait()

    async def asyncTearDown(self):
        self.stop.set()
        await self.task

    def client(self, **headers):
        return httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url=f"http://{HOST}", headers=headers)

    async def call(self, tool, args, **headers):
        async with self.client(**headers) as http, streamable_http_client(f"http://{HOST}/mcp", http_client=http) as s:
            async with ClientSession(s[0], s[1]) as session:
                await session.initialize()
                return await session.call_tool(tool, args)

    async def test_tools_match_stdio_server(self):
        async with self.client() as http, streamable_http_client(f"http://{HOST}/mcp", http_client=http) as s:
            async with ClientSession(s[0], s[1]) as session:
                await session.initialize()
                remote = (await session.list_tools()).tools
        dump = lambda tools: {t.name: t.model_dump() for t in tools}
        self.assertEqual(len(remote), 9)
        self.assertEqual(dump(remote), dump(await server.mcp.list_tools()))

    async def test_source_label_is_per_request(self):
        seen = []

        def request(method, path, *, payload=None, params=None):
            time.sleep(0.02)
            seen.append((payload["content"], payload["source"]))
            return {"ok": True, "id": "x"}

        with patch.object(server, "_request", request):
            results = await asyncio.gather(*[
                self.call("remember", {"content": name}, **({"X-Second-Brain-Source": name} if name != "none" else {}))
                for name in ["claude-code", "codex", "none"] * 5])
        self.assertFalse(any(r.isError for r in results))
        self.assertEqual(set(seen), {("claude-code", "claude-code"), ("codex", "codex"), ("none", server.SOURCE)})

    async def test_blocking_calls_run_in_bounded_threads(self):
        lock, active, peak = threading.Lock(), 0, 0

        def get(path, params):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return {"ok": True, "results": []}

        with patch.object(server, "_get", get):
            await asyncio.gather(*[self.call("recent", {"limit": 1}) for _ in range(30)])
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, http_server.MAX_CONCURRENT_CALLS)

    async def test_host_values_match_client_headers(self):
        for host, port in [("127.0.0.1", 8089), ("127.0.0.1", 80), ("::1", 8089), ("::1", 80)]:
            url = f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/"
            sent = httpx.Request("GET", url).headers["host"]
            with self.subTest(url=url):
                self.assertIn(sent, http_server._host_values(host, port))

    async def test_browser_and_foreign_host_requests_are_rejected(self):
        async with self.client(**ACCEPT) as http:
            self.assertEqual((await http.post("/mcp", json=INIT)).status_code, 200)
            for origin in ["http://evil.example", f"http://{HOST}", "null"]:
                self.assertEqual((await http.post("/mcp", json=INIT, headers={"Origin": origin})).status_code, 403)
            self.assertEqual((await http.post("/mcp", json=INIT, headers={"Host": "evil.example"})).status_code, 421)
            self.assertEqual((await http.get("/mcp")).status_code, 405)
            self.assertEqual((await http.get("/health")).json(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
