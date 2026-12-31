"""End-to-end HTTP workout flow tests using fake BLE peripheral (no hardware)."""
import asyncio
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble.client import InnodigymClient
from innodigym_ble.web import GymBridge, create_app

try:
    from tests.test_web import WebFakeBleakClient
except ImportError:  # pragma: no cover
    from test_web import WebFakeBleakClient


class WorkoutFakeBle(WebFakeBleakClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reps_l_count = 0
        self.reps_r_count = 0

    def _make_telemetry_payload(self) -> bytes:
        b = bytearray(super()._make_telemetry_payload())
        b[16:18] = self.reps_l_count.to_bytes(2, "big")
        b[18:20] = self.reps_r_count.to_bytes(2, "big")
        return bytes(b)


class WorkoutHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fakes = []

        def factory(address, name_hint):
            fake = WorkoutFakeBle(None, device_type=0x001F, max_tenths=500, min_tenths=20)
            fake.volume = 0
            self.fakes.append(fake)
            return InnodigymClient(address, name_hint=name_hint, client_obj=fake, write_min_interval_s=0.0)

        self.bridge = GymBridge(
            poll_interval=0.03,
            client_factory=factory,
            workout_data_dir=self.tmp.name,
        )
        self.server = TestServer(create_app(self.bridge))
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()
        await self.bridge.close()
        self.tmp.cleanup()

    async def _post(self, path, body):
        r = await self.client.post(path, json=body)
        return r.status, await r.json()

    async def _state(self):
        r = await self.client.get("/api/state")
        return await r.json()

    async def _wait_w(self, pred, timeout=4.0):
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            st = await self._state()
            if pred(st["workout"]):
                return st["workout"]
            await asyncio.sleep(0.03)
        raise AssertionError(f"Workout condition not met within {timeout}s (last phase={self.bridge.workouts.phase})")

    async def test_workout_end_to_end_http_and_persistence(self):
        # Overview has starter presets:
        r = await self.client.get("/api/workouts")
        ov = (await r.json())["workouts"]
        self.assertGreaterEqual(len(ov["presets"]), 2)

        # Bad plan rejected 400:
        code, _ = await self._post("/api/workouts/save", {"name": "Bad", "exercises": [{"name": "A", "sets": 1, "weight_kg": 999, "reps": 5}]})
        self.assertEqual(code, 400)

        # Save valid 2x3 plan:
        code, d = await self._post("/api/workouts/save", {
            "name": "Mini Bench",
            "exercises": [{"name": "Bench", "mode": "standard", "weight_kg": 8, "reps": 3, "sets": 2, "rest_s": 10}],
        })
        self.assertEqual(code, 200)
        pid = d["plan"]["id"]

        # Cannot start workout while BLE disconnected:
        code, body = await self._post("/api/workout/start", {"plan_id": pid})
        self.assertEqual(code, 409)
        self.assertIn("Connect to the gym", body["error"])

        # Connect and start:
        code, _ = await self._post("/api/connect", {"address": "FAKE:W", "name_hint": "P1 Plus"})
        self.assertEqual(code, 200)
        code, d = await self._post("/api/workout/start", {"plan_id": pid, "auto_set_weight": True})
        self.assertEqual(code, 200)
        self.assertEqual(d["state"]["workout"]["phase"], "ready")
        # 8 kg = 80 tenths = 0x0050 standard 0x06 frame sent to machine:
        self.assertIn(bytes.fromhex("05 06 00 50"), [p for p in self.fakes[0].decoded_written])

        # Handle load -> active:
        fake = self.fakes[0]
        fake.loaded = True
        fake.push_notification(bytes.fromhex("0C 09 03"))
        fake.push_notification(fake._make_telemetry_payload())
        w = await self._wait_w(lambda w: w["phase"] == "active")

        # 3 reps on left -> reps_done 3 & target_reached:
        fake.reps_l_count = 3
        fake.push_notification(fake._make_telemetry_payload())
        w = await self._wait_w(lambda w: w["phase"] == "active" and w.get("target_reached") is True and w.get("reps_done") == 3)
        self.assertEqual(w["target_reps"], 3)

        # Hold >0.5s then handle release -> completes set & enters rest with next weight applied:
        await asyncio.sleep(0.55)
        fake.loaded = False
        fake.push_notification(bytes.fromhex("0C 09 02"))
        fake.push_notification(fake._make_telemetry_payload())
        w = await self._wait_w(lambda w: w["phase"] == "rest" and len(w["results"]) == 1)
        self.assertEqual(w["results"][0]["reps_done"], 3)
        self.assertTrue(w["results"][0]["target_met"])
        self.assertGreater(w["rest_remaining_s"], 0)
        self.assertEqual(w["set_in_exercise"], 2)  # now pointing at set 2

        # Skip rest -> ready:
        code, d = await self._post("/api/workout/action", {"action": "skip_rest"})
        self.assertEqual(code, 200)
        self.assertEqual(d["state"]["workout"]["phase"], "ready")

        # Stop -> idle, partial session saved in history:
        code, d = await self._post("/api/workout/action", {"action": "stop"})
        self.assertEqual(d["state"]["workout"]["phase"], "idle")

        r = await self.client.get("/api/workouts")
        ov = (await r.json())["workouts"]
        self.assertEqual(len(ov["history"]), 1)
        h = ov["history"][0]
        self.assertEqual(h["status"], "stopped")
        self.assertEqual(h["sets_completed"], 1)
        self.assertEqual(h["total_reps"], 3)

        # Invalid action rejected 400:
        code, _ = await self._post("/api/workout/action", {"action": "fly_to_moon"})
        self.assertEqual(code, 400)




    async def test_ticks_not_blocked_by_slow_telemetry_polls_and_single_inflight(self):
        code, _ = await self._post("/api/connect", {"address": "FAKE:W", "name_hint": "P1 Plus"})
        self.assertEqual(code, 200)
        bridge = self.bridge
        client = bridge.client
        self.assertIsNotNone(client)

        orig_poll = client.poll_telemetry
        orig_tick = bridge.workouts.on_tick
        orig_iv = bridge.poll_interval
        active_polls = 0
        max_active = 0
        tick_calls = 0

        async def slow_poll(*args, **kwargs):
            nonlocal active_polls, max_active
            active_polls += 1
            max_active = max(max_active, active_polls)
            try:
                await asyncio.sleep(0.4)
                raise TimeoutError("simulated dropped telemetry")
            finally:
                active_polls -= 1

        async def counting_tick(*args, **kwargs):
            nonlocal tick_calls
            tick_calls += 1
            return await orig_tick(*args, **kwargs)

        try:
            bridge.poll_interval = 0.02
            client.poll_telemetry = slow_poll
            bridge.workouts.on_tick = counting_tick
            tick_calls = 0
            await asyncio.sleep(0.35)
        finally:
            client.poll_telemetry = orig_poll
            bridge.workouts.on_tick = orig_tick
            bridge.poll_interval = orig_iv

        # Old code blocked on the 0.4 s poll and would run 0 ticks in a 0.35 s window; new loop keeps ticking.
        self.assertGreaterEqual(tick_calls, 5, f"expected unblocked ticks, got {tick_calls}")
        self.assertEqual(max_active, 1, "must never pile up concurrent telemetry requests")


class UiMarkupRegressionTests(unittest.TestCase):
    def test_ux_css_hud_and_card_builder_invariants(self):
        from innodigym_ble.web import INDEX_HTML

        self.assertIn("[hidden] { display: none !important; }", INDEX_HTML)
        self.assertIn(".metric dd.wo-hero", INDEX_HTML)
        self.assertIn('id="hud-unload"', INDEX_HTML)
        self.assertIn('id="gym-view-btn"', INDEX_HTML)
        self.assertIn('id="reconnect-now-btn"', INDEX_HTML)
        self.assertNotIn('id="conn-primary-row"', INDEX_HTML)
        self.assertIn('<details id="sec-tel"', INDEX_HTML)
        self.assertIn('<details id="sec-vol"', INDEX_HTML)
        self.assertIn('<details id="sec-log"', INDEX_HTML)
        self.assertIn('<details id="sec-wo"', INDEX_HTML)
        self.assertIn('<details id="sec-w"', INDEX_HTML)
        self.assertNotIn('<section id="sec-', INDEX_HTML)
        self.assertNotIn('id="sec-setup-grid"', INDEX_HTML)
        self.assertIn('id="wo-skip-set"', INDEX_HTML)
        self.assertIn('id="wo-ex-cards"', INDEX_HTML)
        self.assertIn("rep_source", INDEX_HTML)
        self.assertIn("'data-ex-field': fieldName", INDEX_HTML)
        self.assertIn("['right', 'Right cable only']", INDEX_HTML)
        self.assertIn('data-wstep', INDEX_HTML)
        # Old fragile per-set row table and implicit merge heuristic are gone:
        self.assertNotIn("tr.wo-row", INDEX_HTML)
        self.assertNotIn("wo-rows-body", INDEX_HTML)


if __name__ == "__main__":
    unittest.main()
