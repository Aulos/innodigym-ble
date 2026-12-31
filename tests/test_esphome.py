"""Unit tests for ESPHome proxy adapter, proxy-mode GymBridge, and HA Ingress CSRF rules."""
import asyncio
import types
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble import protocol as p
from innodigym_ble.client import InnodigymClient
from innodigym_ble.esphome_proxy import ESPHomeProxyLink, clean_proxy_host
from innodigym_ble.web import GymBridge, create_app

try:
    from tests.test_client import FakeBleakClient
except ImportError:  # pragma: no cover
    from test_client import FakeBleakClient


class CleanHostTests(unittest.TestCase):
    def test_clean_proxy_host_variants(self):
        self.assertEqual(clean_proxy_host("192.168.2.50"), "192.168.2.50")
        self.assertEqual(clean_proxy_host("http://192.168.2.50:6053/"), "192.168.2.50")
        self.assertEqual(clean_proxy_host("proxy-abc.local:6053"), "proxy-abc.local")
        self.assertEqual(clean_proxy_host("  proxy.local  "), "proxy.local")


class FakeInnerBleak:
    last_instance = None

    def __init__(self, ble_dev, timeout=30.0, backend=None):
        FakeInnerBleak.last_instance = self
        self.ble_dev = ble_dev
        self.backend = backend
        self.is_connected = False
        self._services = FakeBleakClient(None).services
        self.services = self._services

    async def connect(self):
        assert self.backend.__name__ == "ESPHomeClient"
        assert self.backend is not None
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def start_notify(self, char, cb):
        self.notify_cb = cb

    async def stop_notify(self, char):
        self.notify_cb = None

    async def write_gatt_char(self, char, data, response=False):
        pass

    async def read_gatt_char(self, char):
        return b"FW"


def make_fake_scanner():
    dev = types.SimpleNamespace(name="P1 Plus", address="AA:BB:CC:DD:EE:FF", rssi=-60)
    adv = types.SimpleNamespace(
        local_name="P1 Plus",
        rssi=-60,
        manufacturer_data={0x912F: bytes.fromhex("00 1F 00 A8 5D CB")},
    )
    def backend_cls(*args, **kwargs):
        return object()
    backend_cls.__name__ = "ESPHomeClient"
    scanner = types.SimpleNamespace(
        discovered_devices_and_advertisement_data={"AA:BB:CC:DD:EE:FF": (dev, adv)},
        connector=types.SimpleNamespace(client=backend_cls),
    )
    return scanner


class ProxyLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_and_client_factory(self):
        link = ESPHomeProxyLink("http://192.168.1.50:6053")
        link._cm = object()  # pretend started
        link._scanner = make_fake_scanner()
        with patch.object(link, "ensure_started", side_effect=lambda: asyncio.sleep(0)):
            rows = await link.scan(scan_seconds=0.01)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["address"], "AA:BB:CC:DD:EE:FF")
            self.assertEqual(rows[0]["family"], "p1")

            with patch("innodigym_ble.esphome_proxy.BleakClient", FakeInnerBleak):
                c = link.make_client("AA:BB:CC:DD:EE:FF")
                self.assertFalse(c.is_connected)
                await c.connect()
                self.assertTrue(c.is_connected)
                self.assertIsNotNone(FakeInnerBleak.last_instance)
                await c.disconnect()
                self.assertFalse(c.is_connected)


class FakeLink:
    instances = []

    def __init__(self, host, noise_psk=""):
        self.host = host
        self.noise_psk = noise_psk
        self.started = False
        FakeLink.instances.append(self)

    async def ensure_started(self):
        self.started = True

    async def scan(self, scan_seconds=6.0, include_all=False):
        return [{"address": "AA:BB:CC:DD:EE:FF", "name": "P1 Plus", "rssi": -55, "family": "p1", "model_hint": "P1 Plus", "manufacturer_ids": ["0x912f"]}]

    def make_client(self, address):
        fake = FakeBleakClient(None)
        fake.address = address
        return fake

    async def stop(self):
        self.started = False


class ProxyBridgeHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLink.instances.clear()
        self.patcher = patch("innodigym_ble.esphome_proxy.ESPHomeProxyLink", FakeLink)
        self.patcher.start()
        self.bridge = GymBridge(
            esphome_proxy="192.168.1.50",
            esphome_noise_psk="psk-secret",
            default_address="AA:BB:CC:DD:EE:FF",
            poll_interval=0.05,
        )
        self.server = TestServer(create_app(self.bridge))
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        self.patcher.stop()
        await self.client.close()
        await self.server.close()
        await self.bridge.close()

    async def test_proxy_mode_scan_and_snapshot_hides_psk(self):
        resp = await self.client.post("/api/scan", json={})
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertEqual(data["results"][0]["name"], "P1 Plus")
        st = data["state"]
        self.assertEqual(st["esphome_proxy"], "192.168.1.50")
        self.assertNotIn("psk-secret", str(st))

    async def test_ingress_csrf_rules(self):
        # Mismatched Origin vs Host without ingress markers -> blocked:
        r = await self.client.post(
            "/api/scan",
            json={},
            headers={"Origin": "https://hass.local.example", "Host": "172.30.0.5:8099"},
        )
        self.assertEqual(r.status, 403)

        # Same request with Sec-Fetch-Site: same-origin (browser guarantee) -> allowed:
        r = await self.client.post(
            "/api/scan",
            json={},
            headers={"Origin": "https://hass.local.example", "Host": "172.30.0.5:8099", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(r.status, 200)

        # Or with HA Ingress header -> allowed:
        r = await self.client.post(
            "/api/scan",
            json={},
            headers={"Origin": "https://hass.local.example", "Host": "172.30.0.5:8099", "X-Ingress-Path": "/api/hassio_ingress/abc"},
        )
        self.assertEqual(r.status, 200)

        # Cross-site always forbidden even with ingress header:
        r = await self.client.post(
            "/api/scan",
            json={},
            headers={"Sec-Fetch-Site": "cross-site", "X-Ingress-Path": "/api/hassio_ingress/abc"},
        )
        self.assertEqual(r.status, 403)

    async def test_index_html_uses_relative_api_base(self):
        r = await self.client.get("/")
        html = await r.text()
        self.assertIn("API_BASE", html)
        self.assertIn("new EventSource(API_BASE + 'api/events')", html)
        self.assertNotIn("new EventSource('/api/events')", html)


if __name__ == "__main__":
    unittest.main()
