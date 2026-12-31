"""Connect to an Innodigym gym over an ESPHome Bluetooth Proxy (via bleak-esphome).

Uses HA's `bleak-esphome` stack over TCP 6053 (`aioesphomeapi` + Noise PSK) — no local Bluetooth
adapter or BlueZ D-Bus needed on the machine running innodigym-web / the HA App.

Requires the `esphome` extra:
    pip install -e ".[esphome]"
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Callable, Dict, List, Optional

from bleak import BleakClient, BleakError

from .models import classify_ble_advertisement


def clean_proxy_host(value: str) -> str:
    h = (value or "").strip()
    for prefix in ("http://", "https://"):
        if h.lower().startswith(prefix):
            h = h[len(prefix):]
    h = h.rstrip("/")
    if h.startswith("["):  # bracketed IPv6, optional :port
        end = h.find("]")
        if end != -1:
            return h[1:end]
    if h.count(":") == 1:  # host:port -> APIClient port is 6053
        return h.split(":", 1)[0]
    return h


def _norm_addr(a: str) -> str:
    return (a or "").replace("-", ":").strip().upper()


def _make_proxy_manager_class():
    from habluetooth.manager import BluetoothManager

    class _ProxyBluetoothManager(BluetoothManager):
        """Minimal manager for remote ESPHome scanners (no HA Core integration discovery)."""

        def _discover_service_info(self, service_info: Any) -> None:
            return None

    return _ProxyBluetoothManager


class _ProxyManagerCache:
    cls = None


def _ProxyBluetoothManager():
    if _ProxyManagerCache.cls is None:
        _ProxyManagerCache.cls = _make_proxy_manager_class()
    return _ProxyManagerCache.cls()


class ESPHomeProxyLink:
    """Owns one APIConnectionManager (auto-reconnecting TCP link to one ESP32 proxy)."""

    def __init__(self, host: str, noise_psk: str = ""):
        self.host = clean_proxy_host(host)
        self.noise_psk = (noise_psk or "").strip()
        self._cm: Any = None
        self._scanner: Any = None
        self._lock = asyncio.Lock()
        self._cleanup_tasks: set[asyncio.Task] = set()

    async def ensure_started(self) -> None:
        async with self._lock:
            if self._cm is not None and self._scanner is not None:
                return
            try:
                from bleak_esphome.connection_manager import APIConnectionManager
                from habluetooth.central_manager import get_manager, set_manager
            except ImportError as err:
                raise RuntimeError(
                    "ESPHome proxy support requires the esphome extra: pip install innodigym-ble[esphome]"
                ) from err

            # bleak-esphome's connect_scanner subscribes to connection-slot changes on
            # habluetooth's global manager. In a standalone proxy-only process we initialize
            # a minimal manager (no local BlueZ adapter scan, no global Bleak patching).
            try:
                mgr = get_manager()
            except RuntimeError:
                mgr = _ProxyBluetoothManager()
                mgr._loop = asyncio.get_running_loop()
                set_manager(mgr)

            before = set(getattr(mgr, "_sources", {}).values())
            cm = APIConnectionManager({"address": self.host, "noise_psk": self.noise_psk or None})
            try:
                await asyncio.wait_for(cm.start(), timeout=18.0)
            except (TimeoutError, asyncio.TimeoutError) as err:
                # Don't await potentially slow reconnect teardown inline — clean up in background
                # so the HTTP caller gets a prompt, readable error response.
                cleanup = asyncio.create_task(cm.stop())
                with contextlib.suppress(Exception):
                    self._cleanup_tasks.add(cleanup)
                    cleanup.add_done_callback(self._cleanup_tasks.discard)
                raise RuntimeError(
                    f"Timed out connecting to ESPHome proxy {self.host}:6053 (18s). "
                    "Check proxy IP, that native API port 6053 is open, and Noise encryption key."
                ) from err
            except BaseException as err:
                cleanup = asyncio.create_task(cm.stop())
                self._cleanup_tasks.add(cleanup)
                cleanup.add_done_callback(self._cleanup_tasks.discard)
                if isinstance(err, asyncio.CancelledError):
                    # Never leak CancelledError into an HTTP request handler when timeout aborted start.
                    raise RuntimeError(
                        f"ESPHome proxy {self.host}:6053 connection start was aborted."
                    ) from err
                raise

            new_scanners = [s for s in getattr(mgr, "_sources", {}).values() if s not in before]
            if new_scanners:
                scanner = new_scanners[-1]
            else:
                # Fallback if reusing same source name on reconnect: find scanner from cm
                scanner = None
            self._cm = cm
            self._scanner = scanner
            if self._scanner is None:
                raise RuntimeError("ESPHome proxy scanner did not register")

    @property
    def scanner(self) -> Any:
        return self._scanner

    def backend_class(self) -> type:
        """Return a Bleak-compatible backend class/factory for ESPHomeClient bound to this proxy."""
        conn_factory = self._scanner.connector.client  # partial(ESPHomeClient, client_data=...)

        def backend(*args: Any, **kwargs: Any) -> Any:
            return conn_factory(*args, **kwargs)

        backend.__name__ = "ESPHomeClient"  # Bleak reads backend.__name__ for backend_id
        return backend  # type: ignore[return-value]

    async def find_ble_device(self, address: str, timeout_s: float = 12.0) -> Any:
        await self.ensure_started()
        addr = _norm_addr(address)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            found = self._scanner.discovered_devices_and_advertisement_data.get(addr)
            if found is not None:
                return found[0]
            if loop.time() >= deadline:
                raise BleakError(
                    f"Device {addr} was not seen advertising by ESPHome proxy {self.host} within {timeout_s:.0f}s. "
                    "Is the proxy within range of the gym, and is its Bluetooth proxy active?"
                )
            await asyncio.sleep(0.3)

    def make_client(self, address: str) -> "_ProxyBleakClient":
        return _ProxyBleakClient(address, self)

    async def scan(self, scan_seconds: float = 6.0, include_all: bool = False) -> List[Dict[str, Any]]:
        await self.ensure_started()
        await asyncio.sleep(max(0.5, scan_seconds))
        found: Dict[str, Dict[str, Any]] = {}
        data = self._scanner.discovered_devices_and_advertisement_data
        for addr, (dev, adv) in list(data.items()):
            name = adv.local_name or dev.name or ""
            mfr = {int(k): bytes(v) for k, v in (adv.manufacturer_data or {}).items()}
            hint = classify_ble_advertisement(name, mfr)
            rssi = getattr(adv, "rssi", None)
            if rssi is None:
                rssi = getattr(dev, "rssi", None)
            interesting = include_all or hint.family.value != "unknown" or bool(mfr)
            if not interesting:
                continue
            found[addr] = {
                "address": addr,
                "name": name or "",
                "rssi": rssi,
                "family": hint.family.value,
                "model_hint": hint.label,
                "manufacturer_ids": [hex(k) for k in mfr.keys()],
            }
        rows = sorted(found.values(), key=lambda r: (r["rssi"] is None, -(r["rssi"] or -100)))
        return rows

    async def stop(self) -> None:
        cm, self._cm = self._cm, None
        self._scanner = None
        if cm is not None:
            with contextlib.suppress(Exception):
                await cm.stop()


class _ProxyBleakClient:
    """Bleak-shaped wrapper used by InnodigymClient via ble_client_factory."""

    def __init__(self, address: str, link: ESPHomeProxyLink):
        self.address = address
        self.address_or_device = address
        self._link = link
        self._bleak: Optional[BleakClient] = None

    @property
    def is_connected(self) -> bool:
        return bool(self._bleak is not None and self._bleak.is_connected)

    @property
    def services(self):
        if self._bleak is None:
            return []
        try:
            return self._bleak.services
        except BleakError:
            return []

    def _require(self) -> BleakClient:
        if self._bleak is None:
            raise RuntimeError("Proxy BLE client is not connected")
        return self._bleak

    async def connect(self) -> None:
        await self._link.ensure_started()
        ble_dev = await self._link.find_ble_device(self.address)
        inner = BleakClient(ble_dev, timeout=30.0, backend=self._link.backend_class())
        try:
            await inner.connect()
        except BaseException:
            with contextlib.suppress(Exception):
                await inner.disconnect()
            raise
        self._bleak = inner

    async def disconnect(self) -> None:
        inner, self._bleak = self._bleak, None
        if inner is not None:
            with contextlib.suppress(Exception):
                await inner.disconnect()

    async def start_notify(self, char: Any, cb: Callable) -> None:
        await self._require().start_notify(char, cb)

    async def stop_notify(self, char: Any) -> None:
        await self._require().stop_notify(char)

    async def write_gatt_char(self, char: Any, data: bytes, response: bool = False) -> None:
        await self._require().write_gatt_char(char, data, response=response)

    async def read_gatt_char(self, char: Any) -> bytearray:
        return await self._require().read_gatt_char(char)
