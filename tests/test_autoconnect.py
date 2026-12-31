"""Tests for persistent auto-connect target and periodic auto-reconnect loop."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble.client import InnodigymClient
from innodigym_ble.web import GymBridge, create_app

try:
    from tests.test_web import WebFakeBleakClient
except ImportError:  # pragma: no cover
    from test_web import WebFakeBleakClient

MAC = "57:4C:54:32:69:C2"


def make_bridge_factory(fakes_list, addresses_seen=None):
    def factory(address, name_hint):
        fake = WebFakeBleakClient(None, device_type=0x001F, max_tenths=500, min_tenths=20)
        fakes_list.append(fake)
        if addresses_seen is not None:
            addresses_seen.append(address)
        return InnodigymClient(
            address, name_hint=name_hint, client_obj=fake, write_min_interval_s=0.0,
        )
    return factory


async def wait_until(pred, timeout=3.0, interval=0.05):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(interval)
    return bool(pred())


class AutoConnectEngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _state_file(self):
        return Path(self.tmp.name) / "bridge_state.json"

    async def test_successful_connect_persists_target_and_survives_close(self):
        fakes = []
        b1 = GymBridge(
            workout_data_dir=self.tmp.name,
            client_factory=make_bridge_factory(fakes),
            reconnect_interval=0.3,
        )
        b1.start_autoconnect()
        await b1.connect(MAC, "P1 Plus")
        self.assertTrue(b1.is_connected())
        st = json.loads(self._state_file().read_text())
        self.assertEqual(st["address"], MAC)
        self.assertIs(st["enabled"], True)

        await b1.close()
        # Clean shutdown must NOT clear saved auto-connect target or enabled flag
        st2 = json.loads(self._state_file().read_text())
        self.assertEqual(st2["address"], MAC)
        self.assertIs(st2["enabled"], True)

        # A brand-new bridge instance reads saved target automatically
        b2 = GymBridge(workout_data_dir=self.tmp.name, reconnect_interval=0.3)
        snap = b2.auto_connect_snapshot()
        self.assertEqual(snap["address"], MAC)
        self.assertIs(snap["enabled"], True)
        self.assertEqual(snap["interval_s"], 0.3)  # interval persisted too
        await b2.close()

    async def test_startup_autoconnects_to_saved_address_via_aiohttp_app(self):
        # Seed saved state via first bridge manual connect
        fakes1 = []
        b1 = GymBridge(workout_data_dir=self.tmp.name, client_factory=make_bridge_factory(fakes1))
        await b1.connect(MAC, "P1 Plus")
        await b1.close()

        # Simulate App restart: fresh bridge + create_app -> startup task connects to saved MAC
        fakes2 = []
        b2 = GymBridge(workout_data_dir=self.tmp.name, client_factory=make_bridge_factory(fakes2), reconnect_interval=10)
        self.assertEqual(b2.default_address, "")  # App address option can stay blank!
        srv = TestServer(create_app(b2))
        cli = TestClient(srv)
        await cli.start_server()
        try:
            ok = await wait_until(b2.is_connected, timeout=4.0)
            self.assertTrue(ok, f"Expected auto-connect on startup, status={b2.status_message}")
            self.assertEqual(b2.address, MAC)
        finally:
            await cli.close()
            await srv.close()
            await b2.close()

    async def test_periodic_reconnect_after_unexpected_drop(self):
        fakes = []
        addrs = []
        b = GymBridge(
            workout_data_dir=self.tmp.name,
            client_factory=make_bridge_factory(fakes, addrs),
            reconnect_interval=0.25,  # fast test cadence; production default is 600s
        )
        await b.connect(MAC, "P1 Plus")
        b.start_autoconnect()
        try:
            self.assertTrue(b.is_connected())
            n_before = len(addrs)
            # Simulate unexpected BLE link drop (not explicit user disconnect -> auto_connect stays enabled!)
            fakes[-1].is_connected = False
            ok = await wait_until(lambda: len(addrs) > n_before and b.is_connected(), timeout=4.0)
            self.assertTrue(ok, "Expected periodic auto-reconnect after BLE drop")
            self.assertEqual(addrs[-1], MAC)
        finally:
            await b.close()

    async def test_explicit_disconnect_pauses_autoconnect_and_app_option_overrides_on_restart(self):
        fakes = []
        b1 = GymBridge(workout_data_dir=self.tmp.name, client_factory=make_bridge_factory(fakes))
        await b1.connect(MAC, "P1 Plus")
        b1.start_autoconnect()
        await b1.disconnect()  # explicit user disconnect -> disables auto-reconnect until next manual connect
        st = json.loads(self._state_file().read_text())
        self.assertIs(st["enabled"], False)

        # Standalone restart (auto_connect=None) honors saved pause: no auto-connect even with target present
        b2 = GymBridge(workout_data_dir=self.tmp.name, client_factory=make_bridge_factory(fakes), reconnect_interval=0.2)
        b2.start_autoconnect()
        await asyncio.sleep(0.9)
        self.assertFalse(b2.is_connected(), "Should stay disconnected when auto-reconnect was explicitly disabled")
        await b2.close()

        # App option auto_connect=True explicitly passed -> App setting wins on startup, reconnects again
        b3 = GymBridge(
            workout_data_dir=self.tmp.name, client_factory=make_bridge_factory(fakes),
            reconnect_interval=0.2, auto_connect=True,
        )
        b3.start_autoconnect()
        try:
            self.assertTrue(await wait_until(b3.is_connected, timeout=3.0), "App option auto_connect=True should enable startup connect")
        finally:
            await b3.close()

        # App option auto_connect=False explicitly passed -> App setting disables auto-connect on startup
        b4 = GymBridge(
            workout_data_dir=self.tmp.name, client_factory=make_bridge_factory(fakes),
            reconnect_interval=0.1, auto_connect=False,
        )
        b4.start_autoconnect()
        await asyncio.sleep(0.9)
        self.assertFalse(b4.is_connected(), "App option auto_connect=False must disable auto-connect")
        await b4.close()

    async def test_explicit_default_address_takes_precedence_over_saved_address(self):
        fakes = []
        addrs = []
        b = GymBridge(
            default_address="AA:AA:AA:AA:AA:AA",
            workout_data_dir=self.tmp.name,
            client_factory=make_bridge_factory(fakes, addrs),
        )
        b.auto_connect_address = MAC  # saved from a previous machine
        self.assertEqual(b.auto_connect_snapshot()["address"], "AA:AA:AA:AA:AA:AA")
        b.start_autoconnect()
        try:
            self.assertTrue(await wait_until(b.is_connected, timeout=3.0))
            self.assertEqual(b.address, "AA:AA:AA:AA:AA:AA")
        finally:
            await b.close()


class AutoConnectHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fakes = []
        self.bridge = GymBridge(
            workout_data_dir=self.tmp.name,
            client_factory=make_bridge_factory(self.fakes),
            reconnect_interval=0.2,
            auto_connect=False,  # start with auto-connect disabled to test enabling via HTTP
        )
        self.server = TestServer(create_app(self.bridge))
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()
        await self.bridge.close()
        self.tmp.cleanup()

    async def test_autoconnect_endpoint_sets_target_interval_and_connects_now(self):
        # Initially auto-connect disabled despite saved address none
        st0 = await (await self.client.get("/api/state")).json()
        self.assertIn("auto_connect", st0)
        self.assertIs(st0["auto_connect"]["enabled"], False)

        r = await self.client.post(
            "/api/autoconnect",
            json={"address": MAC, "name_hint": "P1 Plus", "interval_s": 600, "connect_now": True},
        )
        self.assertEqual(r.status, 200)
        d = await r.json()
        self.assertTrue(d["ok"])
        ac = d["auto_connect"]
        self.assertEqual(ac["address"], MAC)
        self.assertEqual(ac["interval_s"], 600)
        self.assertIs(ac["enabled"], True)

        # connect_now kicks immediate background connect
        self.assertTrue(await wait_until(self.bridge.is_connected, timeout=3.0))
        self.assertTrue(self.bridge.auto_connect_enabled)
        self.assertEqual(self.bridge.auto_connect_address, MAC)

        # Settings persisted to bridge_state.json in data dir
        saved = json.loads((Path(self.tmp.name) / "bridge_state.json").read_text())
        self.assertEqual(saved["address"], MAC)
        self.assertEqual(saved["reconnect_interval"], 600)

        # Disable via HTTP -> future loop stays paused
        r2 = await self.client.post("/api/autoconnect", json={"enabled": False})
        d2 = await r2.json()
        self.assertIs(d2["auto_connect"]["enabled"], False)

    async def test_autoconnect_endpoint_validation(self):
        for bad in (
            {"address": "../../etc/passwd"},
            {"interval_s": -1},
            {"interval_s": "abc"},
            {"enabled": "yes"},
            {"name_hint": "x" * 50},
        ):
            r = await self.client.post("/api/autoconnect", json=bad)
            self.assertEqual(r.status, 400, bad)


if __name__ == "__main__":
    unittest.main()
