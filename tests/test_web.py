"""HTTP + SSE + safety-guard tests for innodigym_ble.web (fake BLE, no hardware required)."""
import asyncio
import json
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble import protocol as p
from innodigym_ble.client import InnodigymClient
from innodigym_ble.web import GymBridge, create_app

try:
    from tests.test_client import FakeBleakClient
except ImportError:  # pragma: no cover
    from test_client import FakeBleakClient


class WebFakeBleakClient(FakeBleakClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.volume = 0
        self.force_l_tenths = 0

    def _make_telemetry_payload(self) -> bytes:
        b = bytearray(super()._make_telemetry_payload())
        b[12:14] = self.force_l_tenths.to_bytes(2, "big")
        return bytes(b)

    async def write_gatt_char(self, char, data: bytes, response: bool = False):
        await super().write_gatt_char(char, data, response=response)
        pl = p.decode(bytes(data))
        if pl[:2] == b"\x0C\x0D":
            self.volume = pl[2]
        elif pl[:2] == b"\x0C\x0B":
            self.push_notification(bytes([0x0C, 0x0B, self.volume]))


FAKE_SCAN_ROWS = [
    {"address": "P1:ADDR", "name": "P1 Plus", "rssi": -60, "family": "p1", "model_hint": "P1 Plus", "manufacturer_ids": ["0x912f"]},
    {"address": "TV:ADDR", "name": '50" TV', "rssi": -80, "family": "unknown", "model_hint": "Unknown", "manufacturer_ids": ["0x75"]},
]


async def fake_scanner(scan_seconds=5.0, include_all=False):
    return list(FAKE_SCAN_ROWS)


class WebTestBase(unittest.IsolatedAsyncioTestCase):
    allow_load = False
    default_address = ""

    async def asyncSetUp(self):
        self._tmp_data = tempfile.TemporaryDirectory()
        self.fakes = []

        def factory(address, name_hint):
            fake = WebFakeBleakClient(None, device_type=0x001F, max_tenths=500, min_tenths=20)
            self.fakes.append(fake)
            return InnodigymClient(
                address,
                name_hint=name_hint,
                allow_load=self.allow_load,
                client_obj=fake,
                write_min_interval_s=0.0,
            )

        self.bridge = GymBridge(
            default_address=self.default_address,
            allow_load=self.allow_load,
            poll_interval=0.03,
            client_factory=factory,
            scanner=fake_scanner,
            workout_data_dir=self._tmp_data.name,
        )
        self.app = create_app(self.bridge)
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self._sse_resps = []

    async def asyncTearDown(self):
        for r in self._sse_resps:
            r.close()
        await self.client.close()
        await self.server.close()
        await self.bridge.close()
        self._tmp_data.cleanup()

    async def _post(self, path, body=None, headers=None):
        resp = await self.client.post(path, json=body if body is not None else {}, headers=headers)
        data = await resp.json()
        return resp.status, data

    async def _connect_ok(self, address="FAKE:1"):
        status, data = await self._post("/api/connect", {"address": address, "name_hint": "P1 Plus"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["state"]["connected"])
        return data["state"], self.fakes[-1]

    async def check_index_initial_state_and_csrf_guard(self, expected_allow_load=False):
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        self.assertIn("text/html", resp.headers["Content-Type"])
        html = await resp.text()
        for marker in ('id="weight-form"', 'id="unload-btn"', 'id="volume-form"', "EventSource(API_BASE + 'api/events')", 'aria-live="polite"'):
            self.assertIn(marker, html)
        self.assertIn('id="load-section" hidden', html)

        r = await self.client.get("/api/state")
        st = await r.json()
        self.assertFalse(st["connected"])
        self.assertEqual(st["allow_load"], expected_allow_load)
        self.assertFalse(st["loaded"])

        # Cross-site POST is refused even for benign payloads:
        status, _ = await self._post("/api/unload", {}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        status, _ = await self._post("/api/weight", {"weight_kg": 10, "mode": "standard"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        # Unrelated actions not connected -> 409 (no crash)
        status, data = await self._post("/api/weight", {"weight_kg": 10, "mode": "standard"})
        self.assertEqual(status, 409)

    async def check_full_workflow_telemetry_controls_and_safety_guards(self):
        state, fake = await self._connect_ok()
        self.assertEqual(state["model"], "P1 Plus")
        self.assertEqual(state["info"]["min_kg"], 2.0)
        self.assertEqual(state["info"]["max_kg"], 50.0)
        self.assertEqual(state["radio_fw"], "WLT3266_TEST")
        self.assertEqual(state["volume"], 0)
        self.assertEqual(len(state["modes"]), 4)

        # Background poll loop produces telemetry without further HTTP calls:
        for _ in range(40):
            r = await self.client.get("/api/state")
            st = await r.json()
            if st["telemetry"]:
                break
            await asyncio.sleep(0.03)
        self.assertTrue(st["telemetry"], "poll loop did not populate telemetry")

        # SSE stream pushes live snapshots:
        sse_resp = await self.client.get("/api/events")
        self._sse_resps.append(sse_resp)
        self.assertEqual(sse_resp.status, 200)
        self.assertEqual(sse_resp.headers["Content-Type"], "text/event-stream")
        chunk = await asyncio.wait_for(sse_resp.content.read(8192), timeout=2.0)
        self.assertIn(b"data:", chunk)
        self.assertIn(b'"telemetry"', chunk)
        sse_resp.close()

        # Push telemetry callback path updates state:
        fake.force_l_tenths = 123  # 12.3 kg
        fake.push_notification(fake._make_telemetry_payload())
        r = await self.client.get("/api/state")
        st = await r.json()
        self.assertAlmostEqual(st["telemetry"]["force_kg_l"], 12.3, places=1)

        # Set weight unloaded (standard mode):
        status, data = await self._post("/api/weight", {"weight_kg": 10, "mode": "standard"})
        self.assertEqual(status, 200, data)
        self.assertEqual(fake.decoded_written[-1], bytes([0x05, 0x06, 0x00, 0x64]))
        self.assertFalse(any(pl.startswith(b"\x05\x04") for pl in fake.decoded_written))

        # Invalid mode and out-of-range weights rejected server-side:
        status, data = await self._post("/api/weight", {"weight_kg": 10, "mode": "turbo"})
        self.assertEqual(status, 400)
        before_writes = list(fake.decoded_written)
        status, _ = await self._post("/api/weight", {"weight_kg": 1.0, "mode": "standard"})  # below 2.0 min
        self.assertEqual(status, 400)
        status, _ = await self._post("/api/weight", {"weight_kg": 90, "mode": "standard"})   # above 50 max
        self.assertEqual(status, 400)
        self.assertEqual(fake.decoded_written, before_writes)

        # Load machine (simulated physical handle button) -> weight change refused:
        fake.loaded = True
        self.bridge.client.button_loaded = True
        fake.push_notification(bytes.fromhex("0C 09 03"))
        r = await self.client.get("/api/state")
        st = await r.json()
        self.assertTrue(st["loaded"])
        before_writes = list(fake.decoded_written)
        status, data = await self._post("/api/weight", {"weight_kg": 12, "mode": "standard"})
        self.assertEqual(status, 403)
        self.assertIn("LOADED", data["error"])
        self.assertEqual(fake.decoded_written, before_writes)

        # Remote Load never allowed without server --allow-load:
        status, data = await self._post("/api/load", {"confirm": True})
        self.assertEqual(status, 403)
        self.assertFalse(any(pl.startswith(b"\x05\x04") for pl in fake.decoded_written))

        # Volume set + readback + validation:
        status, data = await self._post("/api/volume", {"volume": 4})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["state"]["volume"], 4)
        self.assertEqual(fake.volume, 4)
        status, _ = await self._post("/api/volume", {"volume": 11})
        self.assertEqual(status, 400)
        status, _ = await self._post("/api/volume", {"volume": -1})
        self.assertEqual(status, 400)

        # Unload via UI:
        before_w = len(fake.written)
        status, _ = await self._post("/api/unload")
        self.assertEqual(status, 200)
        self.assertIn(p.cmd_unload(), fake.written[before_w:])
        self.assertFalse(fake.loaded)
        for _ in range(30):
            await asyncio.sleep(0.03)
            r = await self.client.get("/api/state")
            if not (await r.json())["loaded"]:
                break
        r = await self.client.get("/api/state")
        self.assertFalse((await r.json())["loaded"])

        # Disconnect sends unload (05 02) before disconnecting:
        fake.loaded = True
        self.bridge.client.button_loaded = True
        status, data = await self._post("/api/disconnect")
        self.assertEqual(status, 200)
        self.assertFalse(data["state"]["connected"])
        self.assertFalse(fake.is_connected)
        self.assertIn(p.cmd_unload(), fake.written)


class WebSafetyTests(WebTestBase):
    allow_load = False

    async def test_index_initial_state_and_csrf_guard(self):
        await self.check_index_initial_state_and_csrf_guard()

    async def test_full_workflow_telemetry_controls_and_safety_guards(self):
        await self.check_full_workflow_telemetry_controls_and_safety_guards()


class WebAllowLoadTests(WebTestBase):
    allow_load = True

    async def test_loaded_guard_and_controls_also_hold_with_allow_load(self):
        await self.check_index_initial_state_and_csrf_guard(expected_allow_load=True)
        state, fake = await self._connect_ok()
        self.assertTrue(state["allow_load"])
        # Loaded refusal and invalid inputs still hold when allow_load=True:
        fake.loaded = True
        self.bridge.client.button_loaded = True
        before = list(fake.decoded_written)
        status, _ = await self._post("/api/weight", {"weight_kg": 12, "mode": "standard"})
        self.assertEqual(status, 403)
        self.assertEqual(fake.decoded_written, before)

    async def test_remote_load_requires_both_server_flag_and_confirmation(self):
        _, fake = await self._connect_ok()
        status, _ = await self._post("/api/load", {})
        self.assertEqual(status, 400)
        status, _ = await self._post("/api/load", {"confirm": False})
        self.assertEqual(status, 400)
        self.assertFalse(any(pl.startswith(b"\x05\x04") for pl in fake.decoded_written))

        # Already-loaded guard refuses a second Load and writes nothing:
        fake.loaded = True
        self.bridge.client.button_loaded = True
        self.bridge.client.last_telemetry_ts = 0.0  # stale
        status, data = await self._post("/api/load", {"confirm": True})
        self.assertEqual(status, 403, data)
        # Fresh-telemetry guard refuses Load when telemetry is stale:
        fake.loaded = False
        self.bridge.client.button_loaded = False
        self.bridge.client.last_telemetry_ts = time.monotonic() - 60.0
        self.bridge._poll_task.cancel()
        status, data = await self._post("/api/load", {"confirm": True})
        self.assertEqual(status, 409, data)
        self.assertFalse(any(pl.startswith(b"\x05\x04") for pl in fake.decoded_written))

        # Healthy unloaded + fresh telemetry -> Load goes out:
        await self.bridge.client.poll_telemetry()
        status, data = await self._post("/api/load", {"confirm": True})
        self.assertEqual(status, 200, data)
        self.assertIn(b"\x05\x04", fake.decoded_written)


class WebAutoConnectScanTests(WebTestBase):
    default_address = "FAKE:AUTO"

    async def test_auto_connect_and_scan_filtering(self):
        for _ in range(80):
            r = await self.client.get("/api/state")
            st = await r.json()
            if st["connected"]:
                break
            await asyncio.sleep(0.03)
        self.assertTrue(st["connected"])
        self.assertEqual(st["address"], "FAKE:AUTO")

        status, data = await self._post("/api/scan", {})
        self.assertEqual(status, 200)
        self.assertEqual([r["address"] for r in data["results"]], ["P1:ADDR"])
        status, data = await self._post("/api/scan", {"all": True})
        self.assertEqual(status, 200)
        self.assertEqual(len(data["results"]), 2)


if __name__ == "__main__":
    unittest.main()
