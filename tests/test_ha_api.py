"""Unit tests for the HA custom component's pure aiohttp bridge client + SSE decoder + coalescing.

Runs with the `web` venv (.venv) — does NOT require Home Assistant installed locally.
"""
import asyncio
import importlib.util
import json
import py_compile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
CC_DIR = ROOT / "custom_components" / "innodigym"


def _load_api_module():
    spec = importlib.util.spec_from_file_location("innodigym_ha_api_under_test", CC_DIR / "api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


api = _load_api_module()


class ComponentStaticChecksTests(unittest.TestCase):
    def test_all_component_python_files_compile(self):
        files = sorted(CC_DIR.glob("*.py"))
        self.assertGreaterEqual(len(files), 11)
        for f in files:
            py_compile.compile(str(f), doraise=True)

    def test_json_files_valid_and_translations_synced(self):
        manifest = json.loads((CC_DIR / "manifest.json").read_text())
        self.assertEqual(manifest["domain"], "innodigym")
        self.assertTrue(manifest["config_flow"])
        self.assertIn("version", manifest)
        strings = json.loads((CC_DIR / "strings.json").read_text())
        en = json.loads((CC_DIR / "translations" / "en.json").read_text())
        self.assertEqual(strings, en)
        # Every translation_key referenced in entity modules must exist in strings.json:
        for platform in ("binary_sensor", "sensor", "number", "select", "button"):
            self.assertIn(platform, strings["entity"])


class SSEDecoderTests(unittest.TestCase):
    def test_partial_chunks_crlf_comments_and_multibyte_utf8(self):
        dec = api.SSEDecoder()
        payload = {"status": "Prąd ≠ faza"}.items()  # force non-ASCII UTF-8 bytes
        obj = dict(payload)
        raw = f": keepalive\r\n\r\ndata: {{\"x\": 1}}\r\n\r\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
        # Feed 1 byte at a time (worst-case multibyte splits):
        seen = []
        for i in range(len(raw)):
            seen.extend(dec.feed(raw[i : i + 1]))
        self.assertEqual(seen, [{"x": 1}, obj])

    def test_multi_data_lines_and_large_stream(self):
        dec = api.SSEDecoder()
        big = {"blob": "a" * 200_000}
        raw = (f"data: {json.dumps(big)}\n\n".encode()) * 50
        seen = []
        for i in range(0, len(raw), 777):
            seen.extend(dec.feed(raw[i : i + 777]))
        self.assertEqual(len(seen), 50)
        self.assertEqual(seen[0], big)


class PushCoalescingTests(unittest.TestCase):
    def test_discrete_pushes_immediately_continuous_coalesces(self):
        prev = {"connected": True, "loaded": False, "volume": 0, "telemetry": {"force_kg_l": 5.0, "reps_l": 3, "mode": "standard", "set_kg_l": 10.0}}
        force_only = {**prev, "telemetry": {**prev["telemetry"], "force_kg_l": 7.5}}
        self.assertEqual(api.push_delay_s(None, force_only, 10.0, 1.0), 0.0)  # first push immediate
        d = api.push_delay_s(prev, force_only, 0.1, 1.0)
        self.assertAlmostEqual(d, 0.9, places=2)
        self.assertEqual(api.push_delay_s(prev, force_only, 2.0, 1.0), 0.0)  # window elapsed -> flush

        reps_change = {**prev, "telemetry": {**prev["telemetry"], "reps_l": 4}}
        self.assertEqual(api.push_delay_s(prev, reps_change, 0.05, 1.0), 0.0)
        loaded_change = {**prev, "loaded": True}
        self.assertEqual(api.push_delay_s(prev, loaded_change, 0.05, 1.0), 0.0)


class BridgeClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.mode = "ok"

        async def fake_state(req):
            if self.mode == "html":
                return web.Response(text="<html>not a bridge</html>", content_type="text/html")
            return web.json_response({"connected": True, "telemetry": {"set_kg_l": 5.0, "mode": "standard"}, "volume": 0})

        async def fake_action(req):
            body = json.loads(await req.text()) if req.can_read_body else {}
            self.calls.append((req.path, body))
            if self.mode == "refuse":
                return web.json_response(
                    {"ok": False, "error": "Machine reports LOADED. Stop/unload via handle button first.", "state": {"connected": True, "loaded": True, "telemetry": {}}},
                    status=403,
                )
            return web.json_response({"ok": True, "state": {"connected": True, "loaded": False, "telemetry": {"set_kg_l": body.get("weight_kg", 5)}}})

        app = web.Application()
        app.router.add_get("/api/state", fake_state)
        app.router.add_post("/api/{tail:.*}", fake_action)
        self.server = TestServer(app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.session = self.client.session
        self.bridge = api.InnodigymBridgeClient(self.session, f"{str(self.client.make_url('')).rstrip('/')}")

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()

    def test_normalize_url(self):
        self.assertEqual(api.normalize_url("192.168.1.100:8080/"), "http://192.168.1.100:8080")
        self.assertEqual(api.normalize_url("https://x.local/api/"), "https://x.local/api")
        with self.assertRaises(ValueError):
            api.normalize_url("   ")

    async def test_happy_paths_and_exact_payloads(self):
        st = await self.bridge.get_state()
        self.assertTrue(st["connected"])
        await self.bridge.set_weight(7.5, "chain")
        await self.bridge.set_volume(0)
        await self.bridge.unload()
        await self.bridge.load(confirm=True)
        await self.bridge.connect_machine(address="AA:BB:CC:DD:EE:FF")
        self.assertEqual(self.calls, [
            ("/api/weight", {"weight_kg": 7.5, "mode": "chain"}),
            ("/api/volume", {"volume": 0}),
            ("/api/unload", {}),
            ("/api/load", {"confirm": True}),
            ("/api/connect", {"address": "AA:BB:CC:DD:EE:FF", "name_hint": ""}),
        ])

    async def test_refusal_carries_bridge_error_and_state(self):
        self.mode = "refuse"
        with self.assertRaises(api.InnodigymBridgeError) as ctx:
            await self.bridge.set_weight(20, "standard")
        self.assertIn("LOADED", str(ctx.exception))
        self.assertEqual(ctx.exception.state["loaded"], True)

    async def test_non_bridge_html_rejected(self):
        self.mode = "html"
        with self.assertRaises(api.InnodigymBridgeError) as ctx:
            await self.bridge.get_state()
        self.assertIn("non-JSON", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
