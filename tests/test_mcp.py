"""Tests for the MCP server (mcp_server.py) — pure summaries + in-memory MCP protocol round-trips.

Run with `.venv` (`.[mcp]` extra installed). Skipped cleanly when `mcp` extra is not installed.
"""
import asyncio
import json
import unittest

try:
    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from mcp.shared.memory import create_connected_server_and_client_session

    from innodigym_ble.mcp_server import build_mcp, compact_state, summarize_samples

    MCP_AVAILABLE = True
except ImportError:  # pragma: no cover
    MCP_AVAILABLE = False


@unittest.skipUnless(MCP_AVAILABLE, "mcp and aiohttp extras not installed")
class SummaryTests(unittest.TestCase):
    def test_summarize_samples_and_compact_state(self):
        snaps = [
            {"connected": True, "loaded": False, "telemetry": {"force_kg_l": 0, "force_kg_r": 1, "reps_l": 2, "reps_r": 1, "pos_l": 10, "pos_r": 12, "mode": "standard", "set_kg_l": 10}},
            {"connected": True, "loaded": False, "telemetry": {"force_kg_l": 20, "force_kg_r": 18, "reps_l": 3, "reps_r": 2, "pos_l": 50, "pos_r": 48, "mode": "standard", "set_kg_l": 10}},
            {"connected": True, "loaded": False, "telemetry": {"force_kg_l": 10, "force_kg_r": 11, "reps_l": 4, "reps_r": 3, "pos_l": 20, "pos_r": 15, "mode": "standard", "set_kg_l": 10}},
        ]
        s = summarize_samples(snaps, 3.0)
        self.assertEqual(s["samples"], 3)
        self.assertEqual(s["max_force_kg_l"], 20.0)
        self.assertAlmostEqual(s["mean_force_kg_l"], 10.0, places=1)
        self.assertEqual(s["reps_delta_l"], 2)
        self.assertEqual(s["position_range_l"], 40)
        self.assertEqual(s["loaded_final"], False)

        empty = summarize_samples([{"connected": False}], 2.0)
        self.assertEqual(empty["samples"], 0)
        self.assertFalse(empty["connected"])

        c = compact_state({"connected": True, "model": "P1 Plus", "loaded": False, "info": {"min_kg": 3.0, "max_kg": 45.0}, "telemetry": {"mode": "standard", "set_kg_l": 10}})
        self.assertEqual(c["limits_kg_per_cable"], [3.0, 45.0])
        self.assertEqual(c["telemetry"]["set_kg_l"], 10)


@unittest.skipUnless(MCP_AVAILABLE, "mcp and aiohttp extras not installed")
class McpToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.refuse_next = False
        self._sse_tasks = set()

        state = {
            "connected": True,
            "model": "P1 Plus",
            "address": "FAKE:1",
            "loaded": False,
            "allow_load": True,
            "volume": 0,
            "status": "Connected",
            "info": {"min_kg": 3.0, "max_kg": 45.0},
            "telemetry": {"mode": "standard", "set_kg_l": 10.0, "set_kg_r": 10.0, "force_kg_l": 5.0, "force_kg_r": 5.0, "reps_l": 1, "reps_r": 1, "pos_l": 10, "pos_r": 10},
        }

        async def api_state(req):
            return web.json_response(state)

        async def api_post(req):
            body = json.loads(await req.text()) if req.can_read_body else {}
            self.calls.append((req.path, body))
            if self.refuse_next:
                return web.json_response({"ok": False, "error": "Machine reports LOADED. Unload first.", "state": state}, status=403)
            if req.path == "/api/load" and body.get("confirm") is not True:
                return web.json_response({"ok": False, "error": "confirm required", "state": state}, status=400)
            return web.json_response({"ok": True, "state": state})

        async def api_events(req):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(req)
            try:
                for i in range(20):
                    snap = dict(state)
                    snap["telemetry"] = {**state["telemetry"], "force_kg_l": float(i * 2), "reps_l": i}
                    await resp.write(f"data: {json.dumps(snap)}\n\n".encode())
                    await asyncio.sleep(0.08)
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            return resp

        app = web.Application()
        app.router.add_get("/api/state", api_state)
        app.router.add_get("/api/events", api_events)
        async def api_workouts_get(req):
            return web.json_response({"ok": True, "workouts": {"presets": [{"id": "starter_push", "name": "Starter Push", "builtin": True, "exercises": [{"name": "Bench", "mode": "standard", "sets": [{"weight_kg": 5, "reps": 8, "rest_s": 60}]}]}], "saved": [], "history": []}, "state": state})

        app.router.add_get("/api/workouts", api_workouts_get)
        app.router.add_post("/{tail:.*}", api_post)
        self.server = TestServer(app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.base_url = str(self.client.make_url("")).rstrip("/")
        self._mcp_instances = []

    def _make(self, allow_load: bool):
        m = build_mcp(self.base_url, allow_load=allow_load)
        self._mcp_instances.append(m)
        return m

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()

    async def test_tools_list_and_safety_gates(self):
        m_no = self._make(allow_load=False)
        async with create_connected_server_and_client_session(m_no._mcp_server) as s:
            tools = [t.name for t in (await s.list_tools()).tools]
            self.assertIn("get_gym_status", tools)
            self.assertIn("unload", tools)
            self.assertIn("set_weight", tools)
            self.assertNotIn("load", tools, "Load tool must NOT exist unless MCP --allow-load is set")
            for wt in ("list_workouts", "start_workout", "control_workout"):
                self.assertIn(wt, tools)
            rw = await s.call_tool("list_workouts", {})
            self.assertFalse(rw.isError)
            self.assertEqual(rw.structuredContent["presets"][0]["id"], "starter_push")
            rc = await s.call_tool("control_workout", {"action": "bad_action"})
            self.assertTrue(rc.isError)

            r = await s.call_tool("get_gym_status", {})
            self.assertFalse(r.isError)
            self.assertEqual(r.structuredContent["model"], "P1 Plus")

            # Invalid mode rejected locally with tool error:
            r = await s.call_tool("set_weight", {"weight_kg": 10, "mode": "bogus"})
            self.assertTrue(r.isError)
            self.assertFalse(any(c[0] == "/api/weight" for c in self.calls))

            # Valid set_weight sends exact payload:
            r = await s.call_tool("set_weight", {"weight_kg": 12.5, "mode": "chain"})
            self.assertFalse(r.isError, r.content)
            self.assertIn(("/api/weight", {"weight_kg": 12.5, "mode": "chain"}), self.calls)

        m_yes = self._make(allow_load=True)
        async with create_connected_server_and_client_session(m_yes._mcp_server) as s:
            tools = [t.name for t in (await s.list_tools()).tools]
            self.assertIn("load", tools)

            before_loads = [c for c in self.calls if c[0] == "/api/load"]
            r = await s.call_tool("load", {"confirm": False})
            self.assertTrue(r.isError)
            self.assertEqual([c for c in self.calls if c[0] == "/api/load"], before_loads, "confirm=False must not reach bridge /api/load")

            r = await s.call_tool("load", {"confirm": True})
            self.assertFalse(r.isError)
            self.assertIn(("/api/load", {"confirm": True}), self.calls)

            # Bridge 403 refusal propagates to MCP as tool error with readable message:
            self.refuse_next = True
            r = await s.call_tool("set_weight", {"weight_kg": 20, "mode": "standard"})
            self.assertTrue(r.isError)
            text = " ".join(getattr(c, "text", "") for c in (r.content or []))
            self.assertIn("LOADED", text)

    async def test_measure_workout_streams_and_summarizes(self):
        m = self._make(allow_load=False)
        async with create_connected_server_and_client_session(m._mcp_server) as s:
            r = await s.call_tool("measure_workout", {"duration_s": 1.2})
            self.assertFalse(r.isError, r.content)
            out = r.structuredContent
            self.assertGreater(out["samples"], 5)
            self.assertGreater(out["max_force_kg_l"], 20.0)


if __name__ == "__main__":
    unittest.main()
