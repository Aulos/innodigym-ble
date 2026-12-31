"""Local web UI for Innodigym gyms (aiohttp + Server-Sent Events, stdlib HTML/JS frontend).

Install & run:
    pip install -e ".[web]"
    innodigym-web --address AA:BB:CC:DD:EE:FF            # or no --address and scan in UI
    # open http://127.0.0.1:8080

Safety model (same guards as the CLI, enforced server-side on every request):
  * Set weight/mode goes through InnodigymClient.set_weight(): refuses while LOADED, unknown load
    state (stale telemetry), or outside machine [min_weight, max_weight] unless --force-limits.
  * Unload (`05 02`) cuts resistance and is always available while connected; sent best-effort on
    disconnect and server shutdown.
  * Remote Load (`05 04`) is NEVER available unless the server was started with `--allow-load`, and
    then only with `{"confirm": true}` in the request body. Loading via the physical handle button
    is the normal, recommended workflow.
  * Binds 127.0.0.1 (localhost only) by default and rejects cross-site POSTs (CSRF guard).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections import deque
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import urlsplit

from aiohttp import web

from . import __version__, protocol as p
from .client import InnodigymClient, scan_innodigym, telemetry_to_dict
from .workout import IMAGE_EXTS, IMAGE_NAME_RE, WorkoutEngine, _read_json, _write_json_atomic

logger = logging.getLogger("innodigym_ble.web")

MODES = [
    {"id": "standard", "label": "Standard", "byte": p.MODE_STANDARD},
    {"id": "eccentric", "label": "Eccentric", "byte": p.MODE_ECCENTRIC},
    {"id": "chain", "label": "Chain / Spring", "byte": p.MODE_CHAIN},
    {"id": "speed", "label": "Speed (isokinetic)", "byte": p.MODE_SPEED},
]
MODE_BYTES = {m["id"]: m["byte"] for m in MODES}
VOLUME_MIN, VOLUME_MAX = 0, 10


class GymBridge:
    """Owns one InnodigymClient on the aiohttp asyncio loop, plus broadcast + poll task."""

    def __init__(
        self,
        *,
        default_address: str = "",
        default_name: str = "",
        esphome_proxy: str = "",
        esphome_noise_psk: str = "",
        allow_load: bool = False,
        force_limits: bool = False,
        hard_max_kg: float = 75.0,
        poll_interval: float = 0.3,
        client_factory: Optional[Callable[..., InnodigymClient]] = None,
        scanner: Optional[Callable[..., Any]] = None,
        workout_data_dir: Optional[str] = None,
        reconnect_interval: Optional[float] = None,
        auto_connect: Optional[bool] = None,
    ):
        self.default_address = default_address
        self.default_name = default_name
        self.esphome_proxy = (esphome_proxy or "").strip()
        self.esphome_noise_psk = (esphome_noise_psk or "").strip()
        self._proxy_link = None
        self.allow_load = allow_load
        self.force_limits = force_limits
        self.hard_max_kg = hard_max_kg
        self.poll_interval = poll_interval
        self._client_factory = client_factory
        self._scanner = scanner or scan_innodigym

        self.client: Optional[InnodigymClient] = None
        self.address = ""
        self.connecting = False
        self.scanning = False
        self.session_id = 0
        self.info_dict: Dict[str, Any] = {}
        self.radio_fw: Optional[str] = None
        self.volume: Optional[int] = None
        self.model_label = ""
        self.family_value: Optional[str] = None
        self._tel_dict: Dict[str, Any] = {}
        self.poll_errors = 0
        self.last_error: Optional[str] = None
        self.status_message = "Idle — connect to a machine to see live telemetry."
        self.events: deque = deque(maxlen=30)
        self.scan_results: List[Dict[str, Any]] = []

        self._subscribers: Set[asyncio.Queue] = set()
        self._poll_task: Optional[asyncio.Task] = None
        self._conn_lock = asyncio.Lock()

        wdir = workout_data_dir or os.environ.get("INNODIGYM_DATA_DIR") or str(Path.home() / ".local" / "share" / "innodigym-ble")
        self.workouts = WorkoutEngine(
            wdir,
            is_connected=self.is_connected,
            apply_weight=self.set_weight,
            unload=self.unload,
            on_change=self._broadcast,
        )

        # Persistent auto-connect target + auto-reconnect loop settings (survive restarts in <data-dir>)
        self._state_file = self.workouts.data_dir / "bridge_state.json"
        saved_state = _read_json(self._state_file, {})
        if not isinstance(saved_state, dict):
            saved_state = {}
        self.auto_connect_enabled = bool(saved_state.get("enabled", True)) if auto_connect is None else bool(auto_connect)
        self.auto_connect_address = str(saved_state.get("address") or "").strip()
        self.auto_connect_name_hint = str(saved_state.get("name_hint") or "").strip() or self.default_name
        raw_iv = reconnect_interval if reconnect_interval is not None else saved_state.get("reconnect_interval")
        try:
            iv_f = float(600.0 if raw_iv is None else raw_iv)
        except (TypeError, ValueError):
            iv_f = 600.0
        self.reconnect_interval = max(0.0, min(86400.0, iv_f))
        self._closing = False
        self._autoconnect_task: Optional[asyncio.Task] = None
        self._autoconnect_kick: Optional[asyncio.Task] = None

    # ---------------- auto-connect / auto-reconnect ----------------
    def _auto_target(self) -> tuple[str, str]:
        if self.default_address:
            return self.default_address, (self.default_name or self.auto_connect_name_hint)
        if self.auto_connect_address:
            return self.auto_connect_address, (self.auto_connect_name_hint or self.default_name)
        return "", (self.default_name or self.auto_connect_name_hint)

    def auto_connect_snapshot(self) -> Dict[str, Any]:
        addr, hint = self._auto_target()
        enabled = bool(self.auto_connect_enabled)
        return {
            "enabled": enabled,
            "address": addr,
            "name_hint": hint,
            "interval_s": self.reconnect_interval,
            "active": bool(enabled and addr),
        }

    def _save_autoconnect_state(self) -> None:
        with suppress(Exception):
            _write_json_atomic(self._state_file, {
                "enabled": bool(self.auto_connect_enabled),
                "address": self.auto_connect_address,
                "name_hint": self.auto_connect_name_hint,
                "reconnect_interval": self.reconnect_interval,
            })

    def start_autoconnect(self) -> None:
        self._closing = False
        if self._autoconnect_task is None or self._autoconnect_task.done():
            self._autoconnect_task = asyncio.create_task(self._autoconnect_loop())

    def configure_autoconnect(
        self,
        *,
        enabled: Optional[bool] = None,
        address: Optional[str] = None,
        name_hint: Optional[str] = None,
        interval_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        # Validate all inputs first so bad requests never partially mutate state
        new_addr: Optional[str] = None
        if address is not None:
            a = str(address).strip()
            if a and not re.match(r"^[A-Za-z0-9:-]{4,64}$", a):
                raise ValueError("Invalid BLE address format for auto-connect.")
            new_addr = a or None
        new_hint: Optional[str] = None
        if name_hint is not None:
            nh = str(name_hint).strip()
            if len(nh) > 40:
                raise ValueError("name_hint must be at most 40 characters.")
            new_hint = nh
        new_iv: Optional[float] = None
        if interval_s is not None:
            try:
                iv = float(interval_s)
            except (TypeError, ValueError):
                raise ValueError("interval_s must be a number between 0 and 86400.") from None
            if iv != iv or not (0.0 <= iv <= 86400.0):
                raise ValueError("interval_s must be between 0 and 86400 (0 disables periodic reconnects).")
            new_iv = iv
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")

        if new_addr:
            self.auto_connect_address = new_addr
        if new_hint is not None:
            self.auto_connect_name_hint = new_hint or self.default_name
        if new_iv is not None:
            self.reconnect_interval = new_iv
        if enabled is not None:
            self.auto_connect_enabled = enabled
        elif new_addr:
            self.auto_connect_enabled = True

        self._save_autoconnect_state()
        self.start_autoconnect()
        self._broadcast()
        return self.auto_connect_snapshot()

    async def _auto_attempt_connect(self, reason: str) -> bool:
        if self._closing or self.connecting or self.is_connected() or self.scanning:
            return False
        if not self.auto_connect_enabled:
            return False
        addr, hint = self._auto_target()
        if not addr:
            return False
        self._record(f"Auto-connect ({reason}): trying {addr}…")
        self.status_message = f"Auto-connect ({reason}) to {addr}…"
        self._broadcast()
        try:
            await self.connect(addr, hint)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.info("Auto-connect (%s) failed: %s", reason, e)
            self._record(f"Auto-connect failed ({type(e).__name__}: {e}) — retry scheduled.")
            return False

    async def _autoconnect_loop(self) -> None:
        try:
            await asyncio.sleep(0.4)  # let HTTP server and BLE stack settle on startup
            if self.auto_connect_enabled and not self._closing and self._auto_target()[0]:
                await self._auto_attempt_connect("startup")
            last_iv = max(0.0, self.reconnect_interval)
            deadline = time.monotonic() + last_iv
            while not self._closing:
                iv = max(0.0, self.reconnect_interval)
                now = time.monotonic()
                if iv != last_iv:
                    last_iv = iv
                    deadline = now + iv
                if iv <= 0:
                    await asyncio.sleep(0.5)
                    continue
                if now >= deadline:
                    if self.auto_connect_enabled and self._auto_target()[0] and not self.is_connected() and not self.connecting:
                        await self._auto_attempt_connect(f"every {int(round(iv))}s")
                    deadline = time.monotonic() + max(0.05, self.reconnect_interval)
                    continue
                await asyncio.sleep(min(0.5, max(0.05, deadline - now)))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error in auto-reconnect loop")

    # ---------------- helpers ----------------
    def is_connected(self) -> bool:
        c = self.client
        if c is None or c._client is None:
            return False
        return bool(getattr(c._client, "is_connected", True))

    def _record(self, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.events.append({"ts": stamp, "text": text})

    async def _ensure_proxy_link(self):
        if self._proxy_link is None:
            from .esphome_proxy import ESPHomeProxyLink

            self._proxy_link = ESPHomeProxyLink(self.esphome_proxy, self.esphome_noise_psk)
        await self._proxy_link.ensure_started()
        return self._proxy_link

    async def _scan_rows(self, seconds: float, include_all: bool) -> List[Dict[str, Any]]:
        if self.esphome_proxy:
            link = await self._ensure_proxy_link()
            return await link.scan(scan_seconds=seconds, include_all=include_all)
        return await self._scanner(scan_seconds=seconds, include_all=include_all)

    def _proxy_client_factory(self, address: str):
        if self._proxy_link is None:
            raise RuntimeError("Proxy link not initialized yet")
        return self._proxy_link.make_client(address)

    def _make_client(self, address: str, name_hint: str) -> InnodigymClient:
        if self._client_factory is not None:
            return self._client_factory(address, name_hint)
        if self.esphome_proxy:
            return InnodigymClient(
                address,
                name_hint=name_hint,
                allow_load=self.allow_load,
                hard_max_kg=self.hard_max_kg,
                ble_client_factory=self._proxy_client_factory,
            )
        return InnodigymClient(
            address,
            name_hint=name_hint,
            allow_load=self.allow_load,
            hard_max_kg=self.hard_max_kg,
        )

    def _wire_callbacks(self, client: InnodigymClient) -> None:
        def on_tel(tel: p.Telemetry, *_):
            d = telemetry_to_dict(tel)
            d["freq_l"] = tel.left_frequency
            d["freq_r"] = tel.right_frequency
            self._tel_dict = d
            self._broadcast()

        def on_button(pld: bytes):
            code0 = pld[2] if len(pld) > 2 else None
            if code0 in (0x02, 0x03):
                try:
                    asyncio.get_running_loop().create_task(self._workout_tick_bg())
                except RuntimeError:
                    pass
            code = pld[2] if len(pld) > 2 else None
            if code in (0x02, 0x03):
                label = "Handle button → UNLOAD" if code == 0x02 else "Handle button → LOAD"
                self._record(label)
                self.status_message = label
            else:
                # 0C 09 is also emitted for non-button notices (e.g. 0C 09 31 after weight set).
                self._record(f"0C 09 notice ({pld.hex(' ')})")
            self._broadcast()

        def on_ack(pld: bytes):
            self._record(f"ACK {pld.hex(' ')}")
            self._broadcast()

        def on_info(info: p.EquipmentInfo):
            self._update_info_cache(info)
            self._broadcast()

        client.on_telemetry = on_tel
        client.on_button_event = on_button
        client.on_ack = on_ack
        client.on_equipment_info = on_info

    def _update_info_cache(self, info: p.EquipmentInfo) -> None:
        self.info_dict = {
            "device_type": info.device_type,
            "device_type_hex": f"0x{info.device_type:04X}",
            "protocol_version": info.protocol_version,
            "min_kg": info.min_weight_kg,
            "max_kg": info.max_weight_kg,
        }

    def snapshot(self) -> Dict[str, Any]:
        c = self.client
        loaded = bool(c.is_loaded) if (c is not None and c.is_loaded is not None) else bool(self._tel_dict.get("loaded", False))
        age = None
        if c is not None and c.last_telemetry_ts:
            age = max(0.0, round(time.monotonic() - c.last_telemetry_ts, 2))
        return {
            "version": __version__,
            "connected": self.is_connected(),
            "connecting": self.connecting,
            "address": self.address or (c.address_or_device if c else "") or "",
            "default_address": self.default_address,
            "auto_connect": self.auto_connect_snapshot(),
            "esphome_proxy": self.esphome_proxy or None,
            "session_id": self.session_id,
            "model": (c.model_label if c else "") or self.model_label or "Innodigym",
            "family": (c.family.value if c else "") or self.family_value or "",
            "info": self.info_dict or None,
            "radio_fw": self.radio_fw,
            "volume": self.volume,
            "volume_range": [VOLUME_MIN, VOLUME_MAX],
            "loaded": loaded,
            "button_loaded": c.button_loaded if c else None,
            "telemetry": self._tel_dict,
            "telemetry_age_s": age,
            "poll_errors": self.poll_errors,
            "allow_load": self.allow_load,
            "force_limits": self.force_limits,
            "hard_max_kg": self.hard_max_kg,
            "status": self.status_message,
            "last_error": self.last_error,
            "events": list(self.events)[-15:],
            "scanning": self.scanning,
            "scan_results": self.scan_results,
            "modes": [{"id": m["id"], "label": m["label"]} for m in MODES],
            "workout": self.workouts.snapshot(),
        }

    async def _workout_tick_bg(self) -> None:
        try:
            await asyncio.sleep(0)  # let notification state settle first
            await self.workouts.on_tick(self._tel_dict, bool(self.client.is_loaded) if self.client else False)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("Workout tick error: %s", e)

    def _broadcast(self) -> None:
        if not self._subscribers:
            return
        snap = self.snapshot()
        for q in list(self._subscribers):
            if q.full():
                with suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with suppress(asyncio.QueueFull):
                q.put_nowait(snap)

    def _require_client(self) -> InnodigymClient:
        if self.client is None or not self.is_connected():
            raise RuntimeError("Not connected to a machine.")
        return self.client

    # ---------------- actions ----------------
    async def connect(self, address: str = "", name_hint: str = "") -> Dict[str, Any]:
        if self.connecting:
            raise RuntimeError("Connection already in progress — wait for the current attempt to finish.")
        async with self._conn_lock:
            if self.connecting:
                raise RuntimeError("Connection already in progress — wait for the current attempt to finish.")
            if self.connecting:
                raise RuntimeError("Connection already in progress.")
            if self.is_connected() and self.client is not None:
                if not address or str(self.client.address_or_device).upper() == address.upper():
                    return self.snapshot()
                await self._disconnect_locked()

            self.connecting = True
            self.last_error = None
            self.status_message = "Connecting…"
            self._broadcast()
            try:
                address = (address or "").strip()
                if not name_hint:
                    name_hint = self.default_name
                if not address:
                    self.status_message = "Scanning for a nearby Innodigym machine…"
                    self._broadcast()
                    rows = await self._scan_rows(5.0, False)
                    candidates = [
                        r for r in rows
                        if r.get("family") in ("p1", "omni")
                        or (r.get("name") or "").upper().startswith(("P1", "OMNI"))
                    ]
                    if name_hint:
                        candidates = [r for r in candidates if name_hint.lower() in (r.get("name") or "").lower()]
                    if not candidates:
                        raise RuntimeError("No Innodigym machine found advertising nearby. Use Scan and connect by address.")
                    if len(candidates) > 1:
                        addrs = ", ".join(f"{r['address']} ({r.get('model_hint') or r.get('name')})" for r in candidates)
                        raise RuntimeError(f"Multiple machines found — pick one explicitly: {addrs}")
                    address = candidates[0]["address"]
                    name_hint = name_hint or candidates[0].get("name") or ""

                if self.esphome_proxy:
                    try:
                        await self._ensure_proxy_link()
                    except Exception as e:
                        raise RuntimeError(f"Could not connect to ESPHome proxy {self.esphome_proxy}: {e}") from e
                client = self._make_client(address, name_hint)
                self._wire_callbacks(client)
                await client.connect()
                self.client = client
                self.address = address
                self.session_id += 1
                self.poll_errors = 0
                self._tel_dict = {}

                try:
                    info = await client.get_equipment_info()
                    self._update_info_cache(info)
                except Exception as e:
                    self._record(f"Equipment info unavailable: {e}")
                self.model_label = client.model_label
                self.family_value = client.family.value

                self.radio_fw = await self._read_radio_fw(client)

                self.status_message = f"Connected to {self.model_label} at {address}"
                self._record(f"Connected to {self.model_label} ({address})")
                # Best-effort initial telemetry so connect() snapshot already has live data:
                with suppress(Exception):
                    res = await client.poll_telemetry(timeout=1.5, retries=1)
                    if isinstance(res, p.Telemetry):
                        d = telemetry_to_dict(res)
                        d["freq_l"] = res.left_frequency
                        d["freq_r"] = res.right_frequency
                        self._tel_dict = d
                self._poll_task = asyncio.create_task(self._poll_loop(client))
                try:
                    await self.get_volume()
                except Exception:
                    pass
                self.auto_connect_address = self.address or address
                if name_hint:
                    self.auto_connect_name_hint = name_hint
                self.auto_connect_enabled = True
                self._save_autoconnect_state()
                self._broadcast()
                return self.snapshot()
            except Exception as e:
                self.last_error = str(e) or type(e).__name__
                self.status_message = f"Connection failed: {self.last_error}"
                self._record(self.status_message)
                if self.client is not None:
                    with suppress(Exception):
                        await self.client.disconnect()
                self.client = None
                self._broadcast()
                raise
            finally:
                self.connecting = False
                self._broadcast()

    async def _read_radio_fw(self, client: InnodigymClient) -> Optional[str]:
        try:
            char3 = client._resolve_char(p.RADIO_FW_UUID, p.GATT_RADIO_FW_SHORT)
            raw = await asyncio.wait_for(client._client.read_gatt_char(char3), timeout=2.0)
            return bytes(raw).rstrip(b"\x00").decode("ascii", errors="replace") or None
        except Exception:
            return None

    async def _poll_once(self, client: InnodigymClient) -> Any:
        # Single attempt with short timeout; on_tel updates self._tel_dict on every notification anyway.
        return await client.poll_telemetry(timeout=0.6, retries=0)

    async def _poll_loop(self, client: InnodigymClient) -> None:
        poll_task: Optional[asyncio.Task] = None
        try:
            while self.client is client and getattr(client._client, "is_connected", True):
                t0 = time.monotonic()
                # Collect finished background telemetry request results without ever blocking workout ticks.
                if poll_task is not None and poll_task.done():
                    try:
                        poll_task.result()
                        self.poll_errors = 0
                    except asyncio.CancelledError:
                        pass
                    except TimeoutError:
                        self.poll_errors += 1
                    except Exception as e:
                        self.poll_errors += 1
                        if self.poll_errors % 10 == 1 and getattr(client._client, "is_connected", True):
                            self._record(f"Poll error ({type(e).__name__}): {e}")
                    poll_task = None

                if poll_task is None and getattr(client._client, "is_connected", True):
                    poll_task = asyncio.create_task(self._poll_once(client))

                if not getattr(client._client, "is_connected", True):
                    break
                try:
                    await self.workouts.on_tick(self._tel_dict, bool(client.is_loaded))
                except Exception as we:
                    logger.debug("Workout tick error: %s", we)
                self._broadcast()
                dt = time.monotonic() - t0
                await asyncio.sleep(max(0.05, self.poll_interval - dt))
        except asyncio.CancelledError:
            raise
        finally:
            if poll_task is not None and not poll_task.done():
                poll_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await poll_task
            if self.client is client and not getattr(client._client, "is_connected", True):
                self.status_message = "BLE connection lost. Use Reconnect or Connect to re-establish."
                self._record("BLE connection lost")
                if self.workouts.running:
                    with suppress(Exception):
                        await self.workouts.action("stop")
                self._broadcast()

    async def disconnect(self, *, disable_autoconnect: bool = True) -> Dict[str, Any]:
        async with self._conn_lock:
            await self._disconnect_locked()
            self.status_message = "Disconnected."
            self._record("Disconnected")
            if disable_autoconnect and self.auto_connect_enabled:
                self.auto_connect_enabled = False
                self._save_autoconnect_state()
                self._record("Auto-reconnect paused (press Connect to reconnect and re-enable auto-connect).")
            self._broadcast()
            return self.snapshot()

    async def _disconnect_locked(self) -> None:
        if self.workouts.running:
            with suppress(Exception):
                await self.workouts.action("stop")
        task, self._poll_task = self._poll_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        client, self.client = self.client, None
        if client is not None:
            # Unload resistance before dropping the link (safe direction: 05 02 removes load).
            with suppress(Exception):
                await asyncio.wait_for(client.unload(), timeout=2.0)
            with suppress(Exception):
                await client.disconnect()

    async def close(self) -> None:
        # Clean shutdown must NOT disable auto-connect or mark it paused in bridge_state.json.
        self._closing = True
        for t in (self._autoconnect_kick, self._autoconnect_task):
            if t is not None and not t.done():
                t.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await t
        self._autoconnect_kick = None
        self._autoconnect_task = None
        async with self._conn_lock:
            await self._disconnect_locked()
        self.status_message = "Disconnected."
        self._broadcast()
        link, self._proxy_link = self._proxy_link, None
        if link is not None:
            with suppress(Exception):
                await asyncio.wait_for(link.stop(), timeout=5.0)

    async def scan(self, include_all: bool = False, seconds: float = 5.0) -> List[Dict[str, Any]]:
        self.scanning = True
        self._broadcast()
        try:
            rows = await self._scan_rows(seconds, include_all)
            if not include_all:
                rows = [
                    r for r in rows
                    if r.get("family") != "unknown"
                    or (r.get("name") or "").upper().startswith(("P1", "OMNI"))
                ]
            self.scan_results = rows
            self._record(f"Scan found {len(rows)} device(s)")
            return rows
        finally:
            self.scanning = False
            self._broadcast()

    async def set_weight(self, weight_kg: float, mode: str) -> bytes:
        client = self._require_client()
        mode_byte = MODE_BYTES.get(str(mode).lower())
        if mode_byte is None:
            raise ValueError(f"Unknown mode {mode!r}. Choose one of: {', '.join(MODE_BYTES)}.")
        try:
            w = float(weight_kg)
        except (TypeError, ValueError):
            raise ValueError("weight_kg must be a number") from None
        wire = await client.set_weight(w, mode=mode_byte, force_limits=self.force_limits)
        self._record(f"Set {mode} weight {w:.1f} kg/cable")
        self.status_message = f"Set {mode} {w:.1f} kg per cable (takes effect when loaded via handle button)."
        self._broadcast()
        return wire

    async def unload(self) -> bytes:
        client = self._require_client()
        wire = await client.unload()
        self._record("Sent Unload (05 02)")
        self.status_message = "Unload sent (05 02)."
        self._broadcast()
        return wire

    async def load(self, confirm: bool) -> bytes:
        if not self.allow_load:
            raise PermissionError("Remote load is disabled. Restart server with --allow-load to enable (or use handle button).")
        if confirm is not True:
            raise ValueError("Explicit confirmation required (confirm=true) to apply motor resistance.")
        client = self._require_client()
        if client.is_loaded:
            raise PermissionError("Machine already reports LOADED. Press Unload or release handle before loading again.")
        if client.last_telemetry is None or (time.monotonic() - client.last_telemetry_ts) > 5.0:
            raise RuntimeError("Refusing Load: no fresh telemetry (<5 s old). Check BLE link and retry.")
        wire = await client.load_explicitly_confirmed()
        self._record("Sent LOAD (05 04) [--allow-load]")
        self.status_message = "Remote Load (05 04) sent. Use Unload or handle button to stop resistance."
        self._broadcast()
        return wire

    async def get_volume(self) -> Optional[int]:
        client = self._require_client()
        P = await client.request(p.cmd_volume_query(), resp_key=(0x0C, 0x0B), timeout=1.5, retries=2)
        if len(P) >= 3:
            self.volume = int(P[2])
        self._broadcast()
        return self.volume

    async def set_volume(self, volume: int) -> Optional[int]:
        client = self._require_client()
        try:
            v = int(volume)
        except (TypeError, ValueError):
            raise ValueError(f"Volume must be an integer {VOLUME_MIN}–{VOLUME_MAX}.") from None
        if not (VOLUME_MIN <= v <= VOLUME_MAX) or (isinstance(volume, float) and not volume.is_integer()):
            raise ValueError(f"Volume must be between {VOLUME_MIN} and {VOLUME_MAX} (0 = mute, 10 = max observed).")
        await client._write(p.cmd_volume_set(v, version="vtfit"))
        self._record(f"Set buzzer volume {v}")
        await asyncio.sleep(0.12)
        try:
            await self.get_volume()
        except Exception:
            self.volume = v
            self._broadcast()
        self.status_message = f"Volume set to {self.volume if self.volume is not None else v}."
        return self.volume


# ---------------- HTTP layer ----------------
BRIDGE_KEY = web.AppKey("bridge", GymBridge)

@web.middleware
async def security_middleware(request: web.Request, handler):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sfs = request.headers.get("Sec-Fetch-Site", "")
        if sfs == "cross-site":
            return web.json_response({"ok": False, "error": "Cross-site requests are forbidden."}, status=403)
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.headers.get("Host", ""):
            # HA Ingress reverse-proxy may present an internal Host while browser Origin is HA's URL.
            # Sec-Fetch-Site and X-Ingress-Path are not forgeable by cross-site browser forms.
            if sfs != "same-origin" and "X-Ingress-Path" not in request.headers:
                return web.json_response({"ok": False, "error": "Request Origin does not match Host."}, status=403)
    return await handler(request)


@web.middleware
async def api_error_middleware(request: web.Request, handler):
    bridge: GymBridge = request.app[BRIDGE_KEY]
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except ValueError as e:
        status, msg = 400, str(e)
    except PermissionError as e:
        status, msg = 403, str(e)
    except TimeoutError:
        status, msg = 504, "Machine did not respond in time (BLE timeout). Check distance/signal and retry."
    except RuntimeError as e:
        status, msg = 409, str(e)
    except Exception as e:
        logger.exception("Unhandled error on %s %s", request.method, request.path)
        status, msg = 500, f"{type(e).__name__}: {e}"
    bridge.last_error = msg if status >= 500 else bridge.last_error
    bridge._record(f"Rejected/error: {msg}")
    bridge._broadcast()
    return web.json_response({"ok": False, "error": msg, "state": bridge.snapshot()}, status=status)


INDEX_HTML = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")


async def handle_index(request: web.Request) -> web.Response:
    return web.Response(text=INDEX_HTML, content_type="text/html", headers={"Cache-Control": "no-store"})


async def handle_state(request: web.Request) -> web.Response:
    return web.json_response(request.app[BRIDGE_KEY].snapshot())


async def handle_events(request: web.Request) -> web.StreamResponse:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    q: asyncio.Queue = asyncio.Queue(maxsize=20)
    bridge._subscribers.add(q)
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    try:
        await resp.prepare(request)
        q.put_nowait(bridge.snapshot())
        while True:
            try:
                data = await asyncio.wait_for(q.get(), timeout=15.0)
                payload = f"data: {json.dumps(data)}\n\n".encode("utf-8")
            except asyncio.TimeoutError:
                payload = b": keepalive\n\n"
            await resp.write(payload)
    except (ConnectionResetError, ConnectionAbortedError):
        pass
    finally:
        bridge._subscribers.discard(q)
    return resp


async def _json_body(request: web.Request) -> Dict[str, Any]:
    if request.content_length in (None, 0):
        return {}
    try:
        data = await request.json()
    except Exception:
        raise ValueError("Request body must be valid JSON.")
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object.")
    return data


def _ok(bridge: GymBridge, **extra) -> web.Response:
    return web.json_response({"ok": True, "state": bridge.snapshot(), **extra})


async def handle_connect(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    await bridge.connect(str(body.get("address") or ""), str(body.get("name_hint") or ""))
    return _ok(bridge)


async def handle_disconnect(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    await bridge.disconnect()
    return _ok(bridge)


async def handle_autoconnect(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    snap = bridge.configure_autoconnect(
        enabled=body.get("enabled"),
        address=body.get("address"),
        name_hint=body.get("name_hint"),
        interval_s=body.get("interval_s", body.get("reconnect_interval")),
    )
    bridge._record(f"Auto-connect settings: enabled={snap['enabled']}, target={snap['address'] or 'none'}, interval={snap['interval_s']}s")
    bridge._broadcast()
    if body.get("connect_now") is True and not bridge.is_connected():
        if bridge._autoconnect_kick is not None and not bridge._autoconnect_kick.done():
            bridge._autoconnect_kick.cancel()
        bridge._autoconnect_kick = asyncio.create_task(bridge._auto_attempt_connect("manual API request"))
    return _ok(bridge, auto_connect=snap)


async def handle_scan(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    rows = await bridge.scan(include_all=bool(body.get("all", False)))
    return _ok(bridge, results=rows)


async def handle_weight(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    if "weight_kg" not in body:
        raise ValueError("Missing weight_kg.")
    await bridge.set_weight(body["weight_kg"], str(body.get("mode") or "standard"))
    return _ok(bridge)


async def handle_unload(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    await bridge.unload()
    return _ok(bridge)


async def handle_load(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    await bridge.load(body.get("confirm") is True)
    return _ok(bridge)


async def handle_workouts_overview(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    return _ok(bridge, workouts=bridge.workouts.overview(history_limit=15), images=list_available_images(bridge))


async def handle_workouts_save(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    plan_data = body.get("plan") if isinstance(body.get("plan"), dict) else body
    plan = bridge.workouts.save_plan(plan_data)
    bridge._record(f"Saved workout plan '{plan['name']}'")
    bridge._broadcast()
    return _ok(bridge, plan=plan)


async def handle_workouts_delete(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    pid = str(body.get("id") or "")
    if not pid:
        raise ValueError("Missing plan id.")
    deleted = bridge.workouts.delete_plan(pid)
    if deleted:
        bridge._broadcast()
    return _ok(bridge, deleted=deleted)


async def handle_workout_start(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    plan_input = body.get("plan") if body.get("plan") is not None else body.get("plan_id")
    if not plan_input:
        raise ValueError("Provide plan_id or inline plan object.")
    cfg = {
        k: body[k] for k in ("auto_set_weight", "auto_unload_on_target") if k in body
    }
    await bridge.workouts.start(plan_input, cfg)
    bridge._record(f"Started workout '{(bridge.workouts.plan or {}).get('name', '')}'")
    bridge._broadcast()
    return _ok(bridge)


async def handle_workout_action(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    cmd = str(body.get("action") or "")
    await bridge.workouts.action(cmd, body)
    bridge._broadcast()
    return _ok(bridge)


async def handle_workouts_export(request: web.Request) -> web.Response:
    if request.query.get("format", "").lower() == "zip":
        return await handle_workouts_export_zip(request)
    bridge: GymBridge = request.app[BRIDGE_KEY]
    pid = request.query.get("id") or None
    include_presets = request.query.get("presets", "").lower() in ("1", "true", "yes")
    data = bridge.workouts.export_plans(plan_id=pid, include_presets=include_presets)
    if pid:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", pid)[:40]
        fname = f"innodigym-workout-{safe}.json"
    else:
        fname = "innodigym-workouts-export.json"
    return web.json_response(
        data,
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
    )


async def handle_workouts_export_zip(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    pid = request.query.get("id") or None
    include_presets = request.query.get("presets", "").lower() in ("1", "true", "yes")
    data = bridge.workouts.export_plans(plan_id=pid, include_presets=include_presets)
    blob, n_imgs, missing = _build_export_zip(bridge, data)
    if pid:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", pid)[:40]
        fname = f"innodigym-workout-{safe}.zip"
    else:
        fname = "innodigym-workouts-export.zip"
    return web.Response(
        body=blob,
        content_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-store",
            "X-Exported-Plans": str(len(data["plans"])),
            "X-Exported-Images": str(n_imgs),
            "X-Exported-Missing-Images": str(len(missing)),
        },
    )


async def handle_workouts_import(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    if request.content_length is not None and request.content_length > MAX_ARCHIVE_BYTES:
        raise ValueError("Import payload too large (maximum 64 MB archive).")
    raw_bytes = await request.read()
    if not raw_bytes:
        raise ValueError("Import body is empty — send a workout .zip archive or .json file.")

    on_conflict = request.query.get("on_conflict") or "rename"

    if raw_bytes[:2] == b"PK":
        result = _import_export_zip(bridge, raw_bytes, on_conflict)
        total_changed = result["imported"] + result["renamed"] + result["overwritten"]
        if total_changed or result["images_imported"]:
            bridge._record(
                f"Imported workout archive ({total_changed} plans saved, "
                f"{result['images_imported']} new images, {result['skipped']} plans skipped)"
            )
            bridge._broadcast()
        return _ok(bridge, **result)

    if len(raw_bytes) > 8 * 1024 * 1024:
        raise ValueError("JSON import payload too large (maximum 8 MB).")
    try:
        body = json.loads(raw_bytes.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("Import body must be valid JSON (or upload a .zip archive).") from None

    if isinstance(body, dict) and "on_conflict" in body:
        on_conflict = str(body["on_conflict"])
    result = bridge.workouts.import_plans(body, on_conflict=on_conflict)
    result.update({"images_imported": 0, "images_reused": 0, "missing_images": []})
    total_changed = result["imported"] + result["renamed"] + result["overwritten"]
    if total_changed:
        bridge._record(f"Imported workout plans ({total_changed} saved, {result['skipped']} skipped)")
        bridge._broadcast()
    return _ok(bridge, **result)


async def handle_volume(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    body = await _json_body(request)
    if body.get("action") == "query":
        await bridge.get_volume()
    elif "volume" in body:
        await bridge.set_volume(body["volume"])
    else:
        raise ValueError("Provide volume (0–10) or action='query'.")
    return _ok(bridge)


_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

_SVG_NS = "http://www.w3.org/2000/svg"
_SVG_ALLOWED_TAGS = {
    "svg", "g", "defs", "style", "title", "desc",
    "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "animate", "animateTransform", "animateMotion", "animateColor",
    "linearGradient", "radialGradient", "stop", "clipPath",
}
_SVG_ANIM_ATTRS = {
    "x", "y", "x1", "x2", "y1", "y2", "cx", "cy", "r", "rx", "ry",
    "width", "height", "d", "points", "opacity", "fill", "stroke", "stroke-width",
    "stroke-dashoffset", "stroke-dasharray", "fill-opacity", "stroke-opacity",
    "transform", "visibility",
}
_SVG_TRANSFORM_TYPES = {"translate", "scale", "rotate", "skewx", "skewy"}


def _svg_clean_attr_value(val: str) -> Optional[str]:
    low = val.lower()
    if "javascript:" in low or "vbscript:" in low or "expression(" in low or "data:" in low:
        return None
    for m in re.finditer(r"url\s*\(\s*([^)]*?)\s*\)", val, flags=re.IGNORECASE):
        if not m.group(1).strip("'\" ").startswith("#"):
            return None
    return val


def _svg_clean_style_text(txt: str) -> Optional[str]:
    low = txt.lower()
    for bad in ("@import", "expression(", "javascript:", "vbscript:", "behavior:", "-moz-binding", "url(", "<"):
        if bad in low:
            return None
    return txt


def sanitize_svg(raw: bytes) -> bytes:
    """Sanitize animated SVG (SMIL/CSS) to a safe vector+animation allowlist.

    Blocks DTD/XXE, scripts, event handlers, external hrefs, foreignObject, and
    animated href injection. Output is well-formed XML in the SVG namespace.
    """
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("SVG file too large (maximum 2 MB).")
    up = raw.upper()
    if b"<!DOCTYPE" in up or b"<!ENTITY" in up:
        raise ValueError("SVG with DOCTYPE/ENTITY declarations is not allowed.")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise ValueError(f"Invalid SVG XML: {e}") from None

    def lname(tag: str) -> str:
        return tag.split("}", 1)[1] if tag.startswith("{") else tag

    if lname(root.tag).lower() != "svg":
        raise ValueError("Root element must be <svg>.")

    ET.register_namespace("", _SVG_NS)
    count = [0]

    def clean_el(el: ET.Element, depth: int) -> Optional[ET.Element]:
        count[0] += 1
        if depth > 32 or count[0] > 15000:
            raise ValueError("SVG is too complex (too many nested elements or nodes).")
        tag = lname(el.tag)
        if tag not in _SVG_ALLOWED_TAGS:
            return None

        attrs: Dict[str, str] = {}
        for k, v in el.attrib.items():
            kl = lname(k).lower()
            if k.startswith("{") or kl.startswith("on") or kl in ("href", "src", "srcset", "style", "xmlns"):
                continue
            cv = _svg_clean_attr_value(v)
            if cv is not None:
                attrs[k] = cv

        ci = {ak.lower(): ak for ak in attrs}
        if tag in ("animate", "animateColor"):
            akey = ci.get("attributename")
            aname = str(attrs.get(akey, "")).lower() if akey else ""
            allowed = _SVG_ANIM_ATTRS if tag == "animate" else {"fill", "stroke", "stop-color"}
            if aname not in allowed:
                return None
            attrs[akey] = aname
        elif tag == "animateTransform":
            attrs["attributeName"] = "transform"
            if "attributename" in ci and ci["attributename"] != "attributeName":
                attrs.pop(ci["attributename"], None)
            tkey = ci.get("type")
            tval = str(attrs.get(tkey, "translate")).lower() if tkey else "translate"
            if tval not in _SVG_TRANSFORM_TYPES:
                return None
            if tkey:
                attrs[tkey] = tval
            else:
                attrs["type"] = "translate"
        elif tag == "animateMotion":
            # Position-only motion along path attribute (no mpath/href)
            pass

        out = ET.Element(f"{{{_SVG_NS}}}{tag}", attrs)
        if tag == "style":
            cleaned = _svg_clean_style_text((el.text or "")[:50000])
            if cleaned is None:
                return None
            out.text = cleaned
        elif tag in ("title", "desc") and el.text:
            out.text = el.text[:1000]

        for child in list(el):
            if not isinstance(child.tag, str):
                continue
            cc = clean_el(child, depth + 1)
            if cc is not None:
                out.append(cc)
        return out

    clean_root = clean_el(root, 0)
    if clean_root is None:
        raise ValueError("SVG root could not be sanitized.")
    return ET.tostring(clean_root, encoding="utf-8", xml_declaration=False)


MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED = 160 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 1000
BUNDLED_IMAGES_DIR = Path(__file__).parent / "static" / "exercise_images"


def _sniff_image(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    raise ValueError("Unsupported image content — only real PNG, JPEG, GIF, or WebP files are accepted.")


def _safe_image_path(base: Path, name: str) -> Optional[Path]:
    if not IMAGE_NAME_RE.match(name) or ".." in name or name.startswith("."):
        return None
    if Path(name).suffix.lower() not in _IMAGE_MIMES:
        return None
    cand = (base / name).resolve()
    if cand.parent != base.resolve():
        return None
    return cand if cand.is_file() else None


def find_image_file(bridge: "GymBridge", name: str) -> Optional[Path]:
    user_dir = Path(bridge.workouts.data_dir) / "images"
    return _safe_image_path(user_dir, name) or _safe_image_path(BUNDLED_IMAGES_DIR, name)


def list_available_images(bridge: "GymBridge") -> List[Dict[str, str]]:
    """List uploaded and bundled exercise images with friendly picker labels (uploaded first)."""
    user_dir = Path(bridge.workouts.data_dir) / "images"

    used_by: Dict[str, List[str]] = {}
    ov = bridge.workouts.overview(history_limit=1)
    for plan in list(ov.get("saved", [])) + list(ov.get("presets", [])):
        for ex in plan.get("exercises", []):
            ref = ex.get("image")
            if isinstance(ref, str) and IMAGE_NAME_RE.match(ref):
                names = used_by.setdefault(ref, [])
                if ex["name"] not in names:
                    names.append(ex["name"])

    out: List[Dict[str, str]] = []
    for origin, folder in (("uploaded", user_dir), ("bundled", BUNDLED_IMAGES_DIR)):
        if not folder.is_dir():
            continue
        for p in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_file() or p.suffix.lower() not in _IMAGE_MIMES:
                continue
            if not IMAGE_NAME_RE.match(p.name) or p.name.startswith(".") or ".." in p.name:
                continue
            ext_label = p.suffix.lower().lstrip(".")
            if origin == "bundled":
                label = f"{p.stem.replace('wcs_', '').replace('_', ' ').title()} ({ext_label})"
            else:
                who = used_by.get(p.name) or []
                if who:
                    extra = f" +{len(who) - 1}" if len(who) > 1 else ""
                    label = f"{who[0]}{extra} ({ext_label})"
                else:
                    label = f"Uploaded {p.name[:8]}… ({ext_label})"
            out.append({"name": p.name, "origin": origin, "label": label, "url": f"api/images/{p.name}"})
    return out


async def handle_image_get(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    name = request.match_info["name"]
    path = find_image_file(bridge, name)
    if path is None:
        raise web.HTTPNotFound()
    mime = _IMAGE_MIMES[Path(name).suffix.lower()]
    headers = {
        "Content-Type": mime,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=3600",
    }
    if mime == "image/svg+xml":
        # Defense-in-depth: even if opened directly, no scripts or network loads can run.
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return web.FileResponse(path, headers=headers)


async def handle_image_upload(request: web.Request) -> web.Response:
    bridge: GymBridge = request.app[BRIDGE_KEY]
    if request.content_length is not None and request.content_length > MAX_IMAGE_BYTES * 2:
        raise ValueError("Image too large (maximum 4 MB).")
    ctype = (request.content_type or "").lower()
    if ctype.startswith("image/") or ctype == "application/octet-stream":
        raw = await request.read()
    else:
        body = await _json_body(request)
        b64 = body.get("data_base64")
        if not isinstance(b64, str) or not b64.strip():
            raise ValueError('Provide image bytes with an image/* Content-Type or JSON {"data_base64": "..."}.')
        s = b64.strip()
        if s.startswith("data:") and "," in s:
            s = s.split(",", 1)[1]
        try:
            raw = base64.b64decode(s, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("data_base64 is not valid base64.") from None
    if not (1 <= len(raw) <= MAX_IMAGE_BYTES):
        raise ValueError("Image must be between 1 byte and 4 MB.")
    is_svg = ctype == "image/svg+xml" or raw.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<")
    if is_svg:
        raw = sanitize_svg(raw)
        ext, mime = ".svg", "image/svg+xml"
    else:
        ext, mime = _sniff_image(raw)
    out_dir = Path(bridge.workouts.data_dir) / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{uuid.uuid4().hex}{ext}"
    # Store exact bytes unmodified so multi-frame GIF animation/loop metadata is preserved.
    (out_dir / fname).write_bytes(raw)
    return _ok(bridge, name=fname, mime=mime, url=f"api/images/{fname}")


def _is_local_image_name(ref: Any) -> bool:
    return (
        isinstance(ref, str)
        and bool(IMAGE_NAME_RE.match(ref))
        and ".." not in ref
        and not ref.startswith(".")
        and Path(ref).suffix.lower() in IMAGE_EXTS
    )


def _build_export_zip(bridge: "GymBridge", data: Dict[str, Any]) -> tuple[bytes, int, List[str]]:
    """Build a portable .zip with workouts.json plus all referenced local image/animation files."""
    local_refs: List[str] = []
    for p in data["plans"]:
        for ex in p["exercises"]:
            ref = ex.get("image")
            if _is_local_image_name(ref) and ref not in local_refs:
                local_refs.append(ref)

    found: List[tuple[str, Path]] = []
    missing: List[str] = []
    total_size = 0
    for name in local_refs:
        p = find_image_file(bridge, name)
        if p is None:
            missing.append(name)
            continue
        sz = p.stat().st_size
        total_size += sz
        if total_size > MAX_ARCHIVE_UNCOMPRESSED:
            raise ValueError("Workout export archive exceeds maximum uncompressed size.")
        found.append((name, p))

    meta = dict(data)
    meta["images"] = [n for n, _ in found]
    meta["missing_images"] = missing

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("workouts.json", json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8"))
        for name, p in found:
            zf.writestr(f"images/{name}", p.read_bytes())
    return buf.getvalue(), len(found), missing


def _zip_member_safe(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name:
        return False
    pp = PurePosixPath(name)
    return ".." not in pp.parts and not pp.is_absolute()


def _read_zip_member(zf: zipfile.ZipFile, zi: zipfile.ZipInfo, cap: int) -> bytes:
    with zf.open(zi, "r") as f:
        data = f.read(cap + 1)
    if len(data) > cap:
        raise ValueError(f"Archive member '{zi.filename}' exceeds allowed size limit.")
    return data


def _verify_archive_image_bytes(name: str, b: bytes) -> bytes:
    """Apply the exact same validation as single-file upload (magic-byte sniff for raster, sanitizer for SVG)."""
    ext = Path(name).suffix.lower()
    if ext == ".svg":
        return sanitize_svg(b)
    sniff_ext, _ = _sniff_image(b)
    if _IMAGE_MIMES[sniff_ext] != _IMAGE_MIMES[ext]:
        raise ValueError(f"Archived image '{name}' content does not match its file extension.")
    return b  # unmodified raster bytes preserve GIF/WebP animation frames exactly


def _import_export_zip(bridge: "GymBridge", raw_bytes: bytes, on_conflict: str) -> Dict[str, Any]:
    if len(raw_bytes) > MAX_ARCHIVE_BYTES:
        raise ValueError("ZIP archive too large (maximum 64 MB compressed).")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile:
        raise ValueError("Invalid or corrupted ZIP archive.") from None

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES:
            raise ValueError(f"Archive contains too many entries (maximum {MAX_ARCHIVE_ENTRIES}).")
        declared_total = sum(max(0, zi.file_size) for zi in infos)
        if declared_total > MAX_ARCHIVE_UNCOMPRESSED:
            raise ValueError("Archive uncompressed contents exceed size limit.")

        json_cands = [
            zi for zi in infos
            if not zi.is_dir() and _zip_member_safe(zi.filename)
            and (zi.filename == "workouts.json" or zi.filename.endswith("/workouts.json"))
        ]
        if not json_cands:
            raise ValueError("Archive must contain a workouts.json file.")
        jzi = min(json_cands, key=lambda z: (0 if z.filename == "workouts.json" else 1, len(z.filename)))
        base_prefix = jzi.filename[: -len("workouts.json")]
        raw_json = _read_zip_member(zf, jzi, 8 * 1024 * 1024)
        try:
            parsed_json = json.loads(raw_json.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("workouts.json inside the archive is not valid JSON.") from None

        # Validate ALL plans before touching disk (atomicity across plans + images)
        validated = bridge.workouts.validate_import_plans(parsed_json)

        img_prefix = f"{base_prefix}images/"
        img_map: Dict[str, zipfile.ZipInfo] = {}
        for zi in infos:
            if zi.is_dir() or zi.filename.endswith("/") or not _zip_member_safe(zi.filename):
                continue  # silently ignore zip-slip / __MACOSX / absolute entries
            if not zi.filename.startswith(img_prefix):
                continue
            rel = zi.filename[len(img_prefix):]
            if "/" in rel or not _is_local_image_name(rel):
                continue
            if rel not in img_map:
                img_map[rel] = zi

        # Verify & sanitize ALL image bytes in memory BEFORE writing any files
        verified_images: List[tuple[str, bytes]] = []
        for rel, zi in img_map.items():
            b = _read_zip_member(zf, zi, MAX_IMAGE_BYTES)
            clean_b = _verify_archive_image_bytes(rel, b)
            verified_images.append((rel, clean_b))

    # Resolve filename collisions in user images dir (dedupe identical bytes, rename differing bytes)
    user_dir = Path(bridge.workouts.data_dir) / "images"
    ref_map: Dict[str, str] = {}
    pending_writes: List[tuple[Path, bytes]] = []
    images_written = 0
    images_reused = 0

    for name, b in verified_images:
        target = user_dir / name
        if target.is_file() and target.read_bytes() == b:
            ref_map[name] = name
            images_reused += 1
        elif not target.exists():
            bp = _safe_image_path(BUNDLED_IMAGES_DIR, name)
            if bp is not None and bp.read_bytes() == b:
                ref_map[name] = name
                images_reused += 1
            else:
                ref_map[name] = name
                pending_writes.append((target, b))
                images_written += 1
        else:
            stem = Path(name).stem[:40]
            suf = Path(name).suffix.lower()
            nn = f"{stem}_{uuid.uuid4().hex[:8]}{suf}"
            while (user_dir / nn).exists():
                nn = f"{stem}_{uuid.uuid4().hex[:8]}{suf}"
            ref_map[name] = nn
            pending_writes.append((user_dir / nn, b))
            images_written += 1

    if pending_writes:
        user_dir.mkdir(parents=True, exist_ok=True)
        for target, b in pending_writes:
            tmp_p = target.with_name(target.name + f".tmp{uuid.uuid4().hex[:6]}")
            try:
                tmp_p.write_bytes(b)
                os.replace(tmp_p, target)
            except OSError:
                with suppress(OSError):
                    tmp_p.unlink()
                raise

    mapped_plans: List[Dict[str, Any]] = []
    for p in validated:
        np = dict(p)
        mapped_ex = []
        for ex in p["exercises"]:
            e2 = dict(ex)
            if ex.get("image") in ref_map:
                e2["image"] = ref_map[ex["image"]]
            mapped_ex.append(e2)
        np["exercises"] = mapped_ex
        mapped_plans.append(np)

    res = bridge.workouts.import_plans({"plans": mapped_plans}, on_conflict=on_conflict)

    missing: Set[str] = set()
    for pid in res["plan_ids"]:
        try:
            sp = bridge.workouts.find_plan(pid)
        except ValueError:
            continue
        for ex in sp["exercises"]:
            im = ex.get("image")
            if _is_local_image_name(im) and find_image_file(bridge, im) is None:
                missing.add(im)

    return {
        **res,
        "images_imported": images_written,
        "images_reused": images_reused,
        "missing_images": sorted(missing),
    }


async def _on_startup(app: web.Application) -> None:
    app[BRIDGE_KEY].start_autoconnect()


async def _on_cleanup(app: web.Application) -> None:
    await app[BRIDGE_KEY].close()


def create_app(bridge: Optional[GymBridge] = None) -> web.Application:
    app = web.Application(middlewares=[security_middleware, api_error_middleware], client_max_size=64 * 1024 * 1024)
    app[BRIDGE_KEY] = bridge or GymBridge()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/state", handle_state)
    app.router.add_get("/api/events", handle_events)
    app.router.add_post("/api/connect", handle_connect)
    app.router.add_post("/api/disconnect", handle_disconnect)
    app.router.add_post("/api/autoconnect", handle_autoconnect)
    app.router.add_post("/api/scan", handle_scan)
    app.router.add_post("/api/weight", handle_weight)
    app.router.add_post("/api/unload", handle_unload)
    app.router.add_post("/api/load", handle_load)
    app.router.add_post("/api/volume", handle_volume)
    app.router.add_get("/api/workouts", handle_workouts_overview)
    app.router.add_get("/api/workouts/export", handle_workouts_export)
    app.router.add_get("/api/workouts/export.zip", handle_workouts_export_zip)
    app.router.add_post("/api/workouts/import", handle_workouts_import)
    app.router.add_post("/api/workouts/save", handle_workouts_save)
    app.router.add_post("/api/workouts/delete", handle_workouts_delete)
    app.router.add_post("/api/workout/start", handle_workout_start)
    app.router.add_post("/api/workout/action", handle_workout_action)
    app.router.add_get("/api/images/{name}", handle_image_get)
    app.router.add_post("/api/images/upload", handle_image_upload)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="innodigym-web",
        description="Local web UI for live Innodigym telemetry and safe controls (aiohttp + SSE).",
    )
    ap.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1 = localhost only)")
    ap.add_argument("--port", type=int, default=8080, help="TCP port (default 8080)")
    ap.add_argument("-a", "--address", default="", help="BLE MAC / CoreBluetooth UUID to auto-connect on startup")
    ap.add_argument("-n", "--name-hint", default="", help="Advertised name hint for auto-connect (e.g. 'P1 Plus')")
    ap.add_argument(
        "--esphome-proxy",
        default=os.environ.get("INNODIGYM_ESPHOME_PROXY", ""),
        help="IP/hostname of an ESPHome Bluetooth proxy (TCP 6053) instead of local Bluetooth adapter",
    )
    ap.add_argument(
        "--esphome-noise-psk",
        default=os.environ.get("INNODIGYM_ESPHOME_NOISE_PSK", ""),
        help="ESPHome Noise encryption key (api.encryption.key) for the proxy, if encryption is enabled",
    )
    ap.add_argument("--allow-load", action="store_true", help="Enable guarded remote Load (05 04) button (off by default)")
    ap.add_argument("--force-limits", action="store_true", help="Allow weights below machine min_weight (still capped by --hard-max-kg)")
    ap.add_argument("--hard-max-kg", type=float, default=75.0, help="Absolute ceiling per cable (default 75.0)")
    ap.add_argument("--interval", type=float, default=0.3, help="Telemetry poll interval seconds (default 0.3)")
    ap.add_argument("--data-dir", default=os.environ.get("INNODIGYM_DATA_DIR", ""), help="Directory for saved workout plans and history (default ~/.local/share/innodigym-ble or INNODIGYM_DATA_DIR)")
    ac_group = ap.add_mutually_exclusive_group()
    ac_group.add_argument(
        "--auto-connect", dest="auto_connect", action="store_true", default=None,
        help="Enable auto-connect on startup and periodic auto-reconnect (overrides saved session pause; default behavior).",
    )
    ac_group.add_argument(
        "--no-auto-connect", dest="auto_connect", action="store_false",
        help="Disable auto-connect on startup and periodic auto-reconnect.",
    )
    ap.add_argument(
        "--reconnect-interval",
        type=float,
        default=None,
        help="Seconds between auto-reconnect attempts while disconnected (default 600 = 10 min; 0 disables periodic reconnects). Last connected address is remembered across restarts in <data-dir>/bridge_state.json.",
    )
    return ap


def main(argv: Optional[list] = None) -> None:
    args = build_parser().parse_args(argv)
    bridge = GymBridge(
        default_address=args.address,
        default_name=args.name_hint,
        esphome_proxy=args.esphome_proxy,
        esphome_noise_psk=args.esphome_noise_psk,
        allow_load=args.allow_load,
        force_limits=args.force_limits,
        hard_max_kg=args.hard_max_kg,
        poll_interval=max(0.05, args.interval),
        workout_data_dir=args.data_dir or None,
        reconnect_interval=args.reconnect_interval,
        auto_connect=args.auto_connect,
    )
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(bridge)
    print(f"Innodigym web UI listening on http://{args.host}:{args.port}  (allow_load={args.allow_load})")
    # Bound graceful shutdown so open SSE streams from browsers don't stall exit (and BLE release).
    web.run_app(app, host=args.host, port=args.port, print=None, shutdown_timeout=2.0)


if __name__ == "__main__":
    main()
