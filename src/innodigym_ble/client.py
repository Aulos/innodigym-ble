"""Async Bleak client library + CLI for Innodigym smart gyms (P1 Max/Plus/Lite, Omni/X1).

Usage (after `pip install bleak`):
  python innodigym_client.py scan
  python innodigym_client.py info -n "P1 Plus"
  python innodigym_client.py monitor -a AA:BB:CC:DD:EE:FF --count 40
  python innodigym_client.py set-weight 8 -m standard -n "P1 Plus" --watch 10
  python innodigym_client.py unload -n "P1 Plus"

Safety defaults:
  * Never sends Load (`05 04`) unless client constructed with `allow_load=True` AND CLI `--allow-load`.
  * Refuses weight changes when machine reports loaded (or state unknown/stale — polls first).
  * Refuses weights outside `[min_weight_kg, max_weight_kg]` from the machine's own `01` reply
    (unless explicitly overridden with `--force-limits`, still capped by `--hard-max-kg`, default 75).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

try:
    from bleak import BleakClient, BleakScanner  # type: ignore
    BLEAK_AVAILABLE = True
except ImportError:  # allow protocol unit tests without bleak installed
    BleakClient = None  # type: ignore
    BleakScanner = None  # type: ignore
    BLEAK_AVAILABLE = False

from . import models as core
from . import protocol as p

MODEL_MAP = {
    "standard": p.MODE_STANDARD,
    "eccentric": p.MODE_ECCENTRIC,
    "chain": p.MODE_CHAIN,
    "spring": p.MODE_CHAIN,
    "speed": p.MODE_SPEED,
    "gear": p.MODE_GEAR,
}

Callback = Callable[..., Any]


def _require_bleak():
    if not BLEAK_AVAILABLE:
        raise RuntimeError("bleak is required for BLE I/O: pip install bleak")


class InnodigymClient:
    """Async high-level client wrapping bleak.BleakClient with framing, retries, and safety guards."""

    def __init__(
        self,
        address_or_device: Any,
        *,
        name_hint: str = "",
        allow_load: bool = False,
        hard_max_kg: float = 75.0,
        write_min_interval_s: float = 0.05,
        client_obj: Any = None,          # test injection seam (fake BleakClient)
        ble_client_factory: Optional[Callable[..., Any]] = None,
    ):
        self.address_or_device = address_or_device
        self.device_name = name_hint or (getattr(address_or_device, "name", "") or "")
        self.allow_load = allow_load
        self.hard_max_kg = hard_max_kg
        self.write_min_interval_s = write_min_interval_s
        self._injected_client = client_obj
        self._factory = ble_client_factory
        self._client: Any = client_obj
        self._notify_started = False
        self._write_lock: Optional[asyncio.Lock] = None
        self._last_write_ts = 0.0
        self._rx_buf = bytearray()

        self.equipment_info: Optional[p.EquipmentInfo] = None
        self.family: core.DeviceFamily = core.DeviceFamily.P1  # default to P1 until 01 info says otherwise
        self.model_label: str = name_hint or "Unknown Innodigym"

        self.last_telemetry: Optional[p.Telemetry] = None
        self.last_telemetry_ts: float = 0.0
        self.last_status: Optional[bytes] = None
        self.last_ack: Optional[bytes] = None
        self.button_loaded: Optional[bool] = None
        self._btn_hint_val: Optional[bool] = None
        self._btn_hint_ts: float = 0.0
        self.received_frames: int = 0
        self.bad_frames: int = 0

        # callbacks (sync or async)
        self.on_telemetry: Optional[Callback] = None
        self.on_equipment_info: Optional[Callback] = None
        self.on_button_event: Optional[Callback] = None
        self.on_ack: Optional[Callback] = None
        self.on_unknown_frame: Optional[Callback] = None

        self._pending: List[Tuple[Callable[[bytes], bool], asyncio.Future]] = []

    # ---------------- context manager / lifecycle ----------------
    async def __aenter__(self) -> "InnodigymClient":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.disconnect()

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if self._factory is not None:
            self._client = self._factory(self.address_or_device)
            return self._client
        _require_bleak()
        self._client = BleakClient(self.address_or_device)
        return self._client

    async def connect(self) -> None:
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        client = self._get_client()
        if not getattr(client, "is_connected", False):
            await client.connect()
        # Start notifications on FFF1
        notify_char = self._resolve_char(p.NOTIFY_UUID, p.GATT_NOTIFY_SHORT)
        if notify_char is None:
            raise RuntimeError(f"FFF1 notify characteristic not found on {self.address_or_device!r}")
        if not self._notify_started:
            await client.start_notify(notify_char, self._on_notify)
            self._notify_started = True

    async def disconnect(self) -> None:
        client = self._client
        if client is not None:
            try:
                if self._notify_started and getattr(client, "is_connected", False):
                    await client.stop_notify(self._resolve_char(p.NOTIFY_UUID, p.GATT_NOTIFY_SHORT))
            except Exception:
                pass
            self._notify_started = False
            try:
                if getattr(client, "is_connected", False):
                    await client.disconnect()
            except Exception:
                pass

    def _resolve_char(self, uuid128: str, short_hex: str) -> Any:
        client = self._client
        services = getattr(client, "services", None)
        if services is not None:
            for svc in services:
                su = str(getattr(svc, "uuid", "")).lower()
                if su not in (uuid128.lower(), uuid128[-12:].lower()) and not su.endswith(short_hex.lower().zfill(4)):
                    continue
                for ch in getattr(svc, "characteristics", []):
                    cu = str(getattr(ch, "uuid", "")).lower()
                    target = uuid128.lower()
                    if cu == target or cu.replace("0000", "", 1).startswith(short_hex.lower()):
                        return ch
            # Fallback scan all characteristics by short 16-bit UUID:
            target_short = short_hex.lower()
            for svc in services:
                for ch in getattr(svc, "characteristics", []):
                    cu = str(getattr(ch, "uuid", "")).lower()
                    if cu == target_short or (cu.startswith("0000") and cu[4:8] == target_short):
                        return ch
        return uuid128  # Bleak accepts a UUID string directly if services not exposed

    # ---------------- BLE notify & write pipeline ----------------
    def _on_notify(self, _sender: Any, data: Union[bytes, bytearray]) -> None:
        self._rx_buf.extend(bytes(data))
        # Bound buffer against runaway partial garbage
        if len(self._rx_buf) > 4096:
            del self._rx_buf[: len(self._rx_buf) - 4096]
        for wire in p.extract_frames_from_notify(self._rx_buf):
            self.received_frames += 1
            try:
                F = p.unescape_frame(wire)
            except ValueError:
                self.bad_frames += 1
                if self.on_unknown_frame:
                    self._emit(self.on_unknown_frame, ("bad_crc", wire.hex(" ")))
                continue
            self._handle_unescaped(F)

    def _emit(self, cb: Callback, *args) -> None:
        res = cb(*args)
        if asyncio.iscoroutine(res):
            asyncio.ensure_future(res)

    def _handle_unescaped(self, F: bytes) -> None:
        if len(F) < 7:
            return
        P = F[3:-3]
        if len(P) == 0:
            return

        key1 = P[0]
        key2 = P[1] if len(P) > 1 else None

        # Wake pending requests matching this payload
        for entry in list(self._pending):
            match_fn, fut = entry
            if not fut.done() and match_fn(P):
                fut.set_result(bytes(P))
                if entry in self._pending:
                    self._pending.remove(entry)

        if key1 == 0x01 and len(P) >= 14:
            try:
                info = p.parse_equipment_info(P)
            except ValueError:
                return
            self.equipment_info = info
            hint = core.family_for_device_type(info.device_type, self.device_name)
            self.family = hint.family if hint.family != core.DeviceFamily.UNKNOWN else self.family
            self.model_label = hint.label
            if self.on_equipment_info:
                self._emit(self.on_equipment_info, info)
        elif key1 == 0x09 and key2 == 0x04 and len(P) >= 34:
            pv = self.equipment_info.protocol_version if self.equipment_info else 6
            try:
                tel = p.parse_telemetry(P, protocol_version=pv)
            except ValueError:
                tel = None
            self.last_telemetry = tel
            self.last_telemetry_ts = time.monotonic()
            if tel is not None and tel.left_state_raw in (0x02, 0x04):
                now_m = time.monotonic()
                wire_loaded = bool(tel.loaded_any)
                # A very recent handle-button push event may refer to a state transition that a poll
                # already in flight has not reflected yet — give it a short grace window (1.5 s).
                if (
                    self._btn_hint_val is not None
                    and (now_m - self._btn_hint_ts) < 1.5
                    and wire_loaded != self._btn_hint_val
                ):
                    self.button_loaded = self._btn_hint_val
                else:
                    self._btn_hint_val = None
                    self.button_loaded = wire_loaded
            if self.on_telemetry:
                self._emit(self.on_telemetry, tel, P)
        elif key1 == 0x09 and key2 == 0x02:
            self.last_status = bytes(P)
        elif key1 == 0x0C and key2 == 0x09 and len(P) >= 3:
            # Handle button load/unload event observed on hardware: 03 loaded, 02 unloaded
            if P[2] == 0x03:
                self.button_loaded = True
                self._btn_hint_val = True
                self._btn_hint_ts = time.monotonic()
            elif P[2] == 0x02:
                self.button_loaded = False
                self._btn_hint_val = False
                self._btn_hint_ts = time.monotonic()
            if self.on_button_event:
                self._emit(self.on_button_event, bytes(P))
        elif key1 == 0xD0:
            self.last_ack = bytes(P)
            if self.on_ack:
                self._emit(self.on_ack, bytes(P))
        else:
            if self.on_unknown_frame:
                self._emit(self.on_unknown_frame, ("frame", P.hex(" ")))

    @property
    def is_loaded(self) -> Optional[bool]:
        if self.button_loaded is not None:
            return self.button_loaded
        if self.last_telemetry is not None:
            return self.last_telemetry.loaded_any
        return None

    async def _write(self, wire: bytes) -> None:
        assert self._write_lock is not None, "call connect() first"
        client = self._client
        wchar = self._resolve_char(p.WRITE_UUID, p.GATT_WRITE_SHORT)
        async with self._write_lock:
            now = time.monotonic()
            delta = now - self._last_write_ts
            if delta < self.write_min_interval_s:
                await asyncio.sleep(self.write_min_interval_s - delta)
            await client.write_gatt_char(wchar, wire, response=False)
            self._last_write_ts = time.monotonic()

    async def request(
        self,
        wire: bytes,
        *,
        resp_key: Optional[Tuple[int, Optional[int]]] = None,
        timeout: float = 2.0,
        retries: int = 3,
    ) -> bytes:
        """Send a framed command and await a matching payload reply (returns payload P)."""
        req_p = p.decode(wire)
        if resp_key is None:
            resp_key = (req_p[0], req_p[1] if len(req_p) > 1 else None)

        def matches(P: bytes) -> bool:
            rk0, rk1 = resp_key
            if P[0] != rk0:
                return False
            # If key2 specified, match byte 1 when present (1-byte queries accept any length >= 1)
            if rk1 is not None and (len(P) < 2 or P[1] != rk1):
                return False
            return True

        loop = asyncio.get_running_loop()
        last_err: Optional[Exception] = None
        for _attempt in range(retries + 1):
            fut: asyncio.Future = loop.create_future()
            entry = (matches, fut)
            self._pending.append(entry)
            try:
                await self._write(wire)
                return await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError as e:
                last_err = e
                continue
            finally:
                if entry in self._pending:
                    self._pending.remove(entry)
                if not fut.done():
                    fut.cancel()
        raise TimeoutError(f"request {wire.hex(' ')} unanswered after {retries + 1} attempts") from last_err

    # ---------------- High-level API ----------------
    async def get_equipment_info(self) -> p.EquipmentInfo:
        if self.equipment_info is not None:
            return self.equipment_info
        payload = await self.request(p.cmd_equipment_info(), resp_key=(0x01, None), timeout=2.0, retries=3)
        info = p.parse_equipment_info(payload)
        self.equipment_info = info
        hint = core.family_for_device_type(info.device_type, self.device_name)
        self.family = hint.family
        self.model_label = hint.label
        return info

    async def get_status(self) -> bytes:
        return await self.request(p.cmd_status(), resp_key=(0x09, 0x02), timeout=2.0, retries=3)

    async def poll_telemetry(self, timeout: float = 1.2, retries: int = 3) -> Any:
        """Poll telemetry appropriate to the detected family.

        P1 family: returns parsed `p.Telemetry` (`09 04`).
        Omni / LMJ family: sends one round-robin verified `PowerAdv` query and returns raw reply payload
        (or dict of raw replies with `round_robin` parameter at caller level).
        """
        if self.family == core.DeviceFamily.OMNI:
            # Cycle Omni read-only queries deterministically
            idx = getattr(self, "_omni_poll_idx", 0)
            frames = core.omni_default_poll_frames()
            wire = frames[idx % len(frames)]
            self._omni_poll_idx = idx + 1
            req_p = p.decode(wire)
            key = (req_p[0], req_p[1] if len(req_p) > 1 else None)
            return await self.request(wire, resp_key=key, timeout=timeout, retries=retries)
        payload = await self.request(p.cmd_telemetry(), resp_key=(0x09, 0x04), timeout=timeout, retries=retries)
        return p.parse_telemetry(payload, protocol_version=self.equipment_info.protocol_version if self.equipment_info else 6)

    async def set_weight(
        self,
        weight_kg: float,
        mode: int = p.MODE_STANDARD,
        *,
        clamp: bool = False,
        force_limits: bool = False,
    ) -> bytes:
        """Set P1 resistance mode and weight (per cable) with strict safety checks.

        Never turns resistance on. Refuses when loaded, when info unknown, or outside limits.
        Returns the raw wire frame sent so callers can log it.
        """
        if self.family != core.DeviceFamily.P1:
            raise PermissionError(f"set_weight is only for P1 protocol family, detected {self.family} ({self.model_label})")

        info = await self.get_equipment_info()
        # Refresh telemetry if we have no recent load-state knowledge (< 2.5 s old)
        if (self.last_telemetry is None or (time.monotonic() - self.last_telemetry_ts) > 2.5):
            try:
                await self.poll_telemetry(timeout=1.5, retries=2)
            except TimeoutError:
                pass

        if self.is_loaded:
            raise PermissionError("Machine reports LOADED. Stop/unload via handle button before changing weight or mode.")
        if self.is_loaded is None and not force_limits:
            raise PermissionError("Load state unknown (no fresh telemetry yet). Poll telemetry or unload first.")

        min_kg, max_kg = info.min_weight_kg, info.max_weight_kg
        max_allowed = min(max_kg, self.hard_max_kg) if not force_limits else self.hard_max_kg
        if weight_kg < min_kg and not force_limits:
            raise ValueError(f"weight {weight_kg} kg below machine min_weight {min_kg} kg")
        if weight_kg > max_allowed:
            if clamp:
                weight_kg = max_allowed
            else:
                raise ValueError(f"weight {weight_kg} kg above allowed {max_allowed} kg (device max {max_kg}, hard_max {self.hard_max_kg})")

        wire = p.cmd_weight_mode(mode, weight_kg)
        await self._write(wire)
        return wire

    async def unload(self) -> bytes:
        wire = p.cmd_unload()
        await self._write(wire)
        return wire

    async def load_explicitly_confirmed(self) -> bytes:
        """Explicit opt-in remote Load (`05 04`); requires client `allow_load=True`. Verified on P1 Plus."""
        if not self.allow_load:
            raise PermissionError("Load disabled (construct InnodigymClient(..., allow_load=True) to override).")
        wire = p.cmd_outage(load=True, confirm_load=True)
        await self._write(wire)
        return wire


# ---------------- formatting helpers for CLI ----------------
def telemetry_to_dict(tel: Optional[p.Telemetry]) -> Dict[str, Any]:
    if tel is None:
        return {}
    return {
        "loaded": bool(tel.loaded_any),
        "state_raw": tel.left_state_raw,
        "state_raw_r": tel.right_state_raw,
        "mode": tel.mode_name,
        "mode_byte": tel.mode_byte_left,
        "set_kg_l": round(tel.wire_set_kg_l, 2),
        "set_kg_r": round(tel.wire_set_kg_r, 2),
        "force_kg_l": round(tel.wire_force_kg_l, 2),
        "force_kg_r": round(tel.wire_force_kg_r, 2),
        "reps_l": tel.wire_reps_l,
        "reps_r": tel.wire_reps_r,
        "pos_l": tel.wire_pos_l,
        "pos_r": tel.wire_pos_r,
        "vel_signed": tel.velocity_15f,
        "raw_hex": tel.raw_payload.hex(" "),
    }


async def scan_innodigym(scan_seconds: float = 6.0, include_all: bool = False) -> List[Dict[str, Any]]:
    _require_bleak()
    found: Dict[str, Dict[str, Any]] = {}

    def on_detect(device: Any, adv: Any) -> None:
        name = adv.local_name or device.name or ""
        mfr = {int(k): bytes(v) for k, v in (adv.manufacturer_data or {}).items()}
        hint = core.classify_ble_advertisement(name, mfr)
        is_interesting = include_all or hint.family != core.DeviceFamily.UNKNOWN or bool(mfr)
        if not is_interesting:
            return
        addr = device.address
        found[addr] = {
            "address": addr,
            "name": name or (device.name or ""),
            "rssi": getattr(adv, "rssi", None) if getattr(adv, "rssi", None) is not None else getattr(device, "rssi", None),
            "family": hint.family.value,
            "model_hint": hint.label,
            "manufacturer_ids": [hex(k) for k in mfr.keys()],
        }

    scanner = BleakScanner(detection_callback=on_detect)
    await scanner.start()
    try:
        await asyncio.sleep(scan_seconds)
    finally:
        await scanner.stop()
    rows = sorted(found.values(), key=lambda r: (r["rssi"] is None, -(r["rssi"] or -100)))
    return rows


async def _select_target_address(args: argparse.Namespace) -> Tuple[str, str]:
    if args.address:
        return args.address, (args.name_hint or "")
    # No address: scan for candidates, auto-pick if unique, else print list for user
    rows = await scan_innodigym(scan_seconds=args.scan_time)
    if args.name_hint:
        want = args.name_hint.lower()
        rows = [r for r in rows if want in r["name"].lower()]
    if not rows:
        raise SystemExit("No matching Innodigym devices found. Run `scan --all` to list nearby BLE devices.")
    if len(rows) == 1:
        return rows[0]["address"], rows[0]["name"]
    lines = ["Multiple devices matched — pass -a <address>:"]
    for r in rows:
        lines.append(f"  {r['address']}  {r['name']!r}  ({r['model_hint']}, RSSI {r['rssi']})")
    raise SystemExit("\n".join(lines))


async def run_cli(args: argparse.Namespace) -> None:
    if args.cmd == "scan":
        rows = await scan_innodigym(scan_seconds=args.scan_time, include_all=args.all)
        if args.json:
            print(json.dumps(rows, indent=2))
            return
        if not rows:
            print("No matching devices found.")
            return
        for r in rows:
            print(f"{r['address']}  RSSI={str(r['rssi']):>4}  family={r['family']:<7} model={r['model_hint']:<12} name={r['name']!r} mfr={','.join(r['manufacturer_ids'])}")
        return

    addr, name_hint = await _select_target_address(args)
    mode_kw = {}
    if args.cmd in ("info", "monitor", "set-weight") or True:
        mode_kw["allow_load"] = getattr(args, "allow_load", False)
        mode_kw["hard_max_kg"] = getattr(args, "hard_max_kg", 75.0)

    async with InnodigymClient(addr, name_hint=name_hint, **mode_kw) as client:
        client.on_ack = lambda pld: (print(f"[ACK] {pld.hex(' ')}") if getattr(args, "verbose", False) else None)
        client.on_button_event = lambda pld: print(f"[BUTTON] {pld.hex(' ')}")

        if args.cmd == "info":
            info = await client.get_equipment_info()
            radio_fw = None
            try:
                char3 = client._resolve_char(p.RADIO_FW_UUID, p.GATT_RADIO_FW_SHORT)
                raw_fw = await client._client.read_gatt_char(char3)
                radio_fw = bytes(raw_fw).rstrip(b"\x00").decode("ascii", errors="replace")
            except Exception as e:
                radio_fw = f"<unavailable: {e}>"
            print(f"Model label:      {client.model_label}")
            print(f"Protocol family:  {client.family.value}")
            print(f"Radio firmware:   {radio_fw}")
            print(f"device_type:      {info.device_type} (0x{info.device_type:04X})")
            print(f"brand_code:       0x{info.brand_code:04X} ({info.brand_code})")
            print(f"device_code:      0x{info.device_code:04X} ({info.device_code})")
            print(f"min_weight (cable): {info.min_weight_kg:.1f} kg ({info.min_weight_tenths} tenths)")
            print(f"max_weight (cable): {info.max_weight_kg:.1f} kg ({info.max_weight_tenths} tenths)")
            print(f"protocol_version: {info.protocol_version} ({'V6' if info.uses_v6_telemetry else 'legacy'})")
            print(f"raw info payload: {info.raw_payload.hex(' ')}")
            return

        # For monitor / set-weight, obtain equipment info first so family & limits are right:
        try:
            info = await client.get_equipment_info()
            print(f"Connected to {client.model_label} (family={client.family.value}, min={info.min_weight_kg}kg, max={info.max_weight_kg}kg per cable, protocol={info.protocol_version})",
                  file=sys.stderr)
        except Exception as e:
            info = None
            print(f"Warning: could not read equipment info yet ({e}). Proceeding cautiously.", file=sys.stderr)

        if args.cmd == "unload":
            await client.unload()
            print("Sent unload (05 02).")
            return

        if args.cmd == "set-weight":
            mode = MODEL_MAP.get(args.mode.lower()) if isinstance(args.mode, str) else None
            if mode is None:
                mode = int(args.mode, 0)
            wire = await client.set_weight(args.weight, mode=mode, clamp=args.clamp, force_limits=args.force_limits)
            print(f"Sent set-weight {args.weight} kg ({mode_name(mode)}) -> {wire.hex(' ')}")
            if not args.watch:
                return
            args._watch_active = True

        # monitor (or set-weight --watch)
        count = 0
        errors = 0
        interval = getattr(args, "interval", 0.3)
        count_limit = getattr(args, "count", 0) or 0
        as_json = getattr(args, "json", False)
        show_raw = getattr(args, "raw", False)

        def on_unknown(kind: str, payload_hex: str) -> None:
            if show_raw:
                print(f"[{kind}] {payload_hex}", flush=True)

        client.on_unknown_frame = on_unknown
        start_watch = time.monotonic()

        try:
            while True:
                t0 = time.monotonic()
                try:
                    res = await client.poll_telemetry(timeout=args.poll_timeout, retries=args.retries)
                    if isinstance(res, p.Telemetry):
                        d = telemetry_to_dict(res)
                    else:
                        d = {"raw_reply_hex": bytes(res).hex(" ") if res else None}
                    if as_json:
                        print(json.dumps(d), flush=True)
                    elif isinstance(res, p.Telemetry):
                        print(
                            f"{time.strftime('%H:%M:%S')} state={'LOADED' if d['loaded'] else 'idle'} mode={d['mode']:<9} "
                            f"set={d['set_kg_l']:.1f}/{d['set_kg_r']:.1f}kg force={d['force_kg_l']:.1f}/{d['force_kg_r']:.1f}kg "
                            f"reps={d['reps_l']}/{d['reps_r']} pos={d['pos_l']}/{d['pos_r']} vel={d['vel_signed']}",
                            flush=True,
                        )
                    else:
                        print(f"{time.strftime('%H:%M:%S')} OMNI reply: {d['raw_reply_hex']}", flush=True)
                    errors = 0
                except TimeoutError:
                    errors += 1
                    if not as_json:
                        print(f"{time.strftime('%H:%M:%S')} (poll timeout #{errors})", flush=True)
                    if errors >= args.max_errors:
                        print("Too many consecutive timeouts; stopping monitor.", file=sys.stderr)
                        break
                count += 1
                if count_limit and count >= count_limit:
                    break
                if args.watch and (time.monotonic() - start_watch) >= args.watch:
                    break
                dt = time.monotonic() - t0
                if dt < interval:
                    await asyncio.sleep(interval - dt)
        except asyncio.CancelledError:
            pass
        finally:
            if getattr(args, "unload_on_exit", False):
                try:
                    await client.unload()
                    print("Sent unload on exit (--unload-on-exit).", file=sys.stderr)
                except Exception:
                    pass


def mode_name(mode: int) -> str:
    return p.MODE_NAMES.get(mode, f"0x{mode:x}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Innodigym BLE client (Bleak) for P1 Lite/Plus/Max and Omni/X1")
    ap.add_argument("--verbose", action="store_true", help="Print ACKs and extra debug")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scan", help="Scan for nearby Innodigym BLE devices")
    sp.add_argument("--scan-time", type=float, default=6.0)
    sp.add_argument("--all", action="store_true", help="List all BLE devices advertising manufacturer data")
    sp.add_argument("--json", action="store_true")

    def common_conn(s: argparse.ArgumentParser) -> None:
        s.add_argument("-a", "--address", help="BLE MAC address or CoreBluetooth UUID")
        s.add_argument("-n", "--name-hint", default="", help="Advertised name substring (e.g. 'P1 Plus') to auto-select")
        s.add_argument("--scan-time", type=float, default=6.0)
        s.add_argument("--allow-load", action="store_true", help="Unlock load-capable APIs (library still never auto-loads)")
        s.add_argument("--hard-max-kg", type=float, default=75.0, help="Hard ceiling on weight per cable (default 75)")
        s.add_argument("--unload-on-exit", action="store_true", help="Send unload (05 02) when monitor exits cleanly")

    si = sub.add_parser("info", help="Connect and print equipment info and radio firmware")
    common_conn(si)

    sm = sub.add_parser("monitor", help="Continuously poll and print live telemetry")
    common_conn(sm)
    sm.add_argument("--interval", type=float, default=0.3, help="Target seconds between polls (default 0.3)")
    sm.add_argument("--count", type=int, default=0, help="Stop after N polls (0 = run until Ctrl+C)")
    sm.add_argument("--poll-timeout", type=float, default=1.2, help="Per-request timeout seconds")
    sm.add_argument("--retries", type=int, default=2, help="Retries per telemetry request")
    sm.add_argument("--max-errors", type=int, default=25, help="Stop after this many consecutive timeouts")
    sm.add_argument("--raw", action="store_true", help="Also print raw hex of unknown/unparsed frames")
    sm.add_argument("--json", action="store_true", help="Print newline-delimited JSON telemetry")
    sm.add_argument("--watch", type=float, default=0.0, help=argparse.SUPPRESS)

    sw = sub.add_parser("set-weight", help="Set mode and weight while UNLOADED (never turns load on)")
    common_conn(sw)
    sw.add_argument("weight", type=float, help="Target weight in kg per cable")
    sw.add_argument("-m", "--mode", default="standard", help="standard|eccentric|chain|speed or integer mode byte")
    sw.add_argument("--clamp", action="store_true", help="Clamp weight into allowed max instead of refusing")
    sw.add_argument("--force-limits", action="store_true", help="Override min-weight / unknown-state guards (still capped by --hard-max-kg)")
    sw.add_argument("--watch", type=float, default=5.0, help="Seconds to watch telemetry after setting (0 to exit immediately)")
    sw.add_argument("--interval", type=float, default=0.3)
    sw.add_argument("--poll-timeout", type=float, default=1.2)
    sw.add_argument("--retries", type=int, default=2)
    sw.add_argument("--max-errors", type=int, default=10)
    sw.add_argument("--raw", action="store_true")
    sw.add_argument("--json", action="store_true")
    sw.add_argument("--count", type=int, default=0)

    su = sub.add_parser("unload", help="Send unload (05 02) to stop resistance")
    common_conn(su)

    return ap


def main(argv: Optional[List[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd != "scan":
        start_watch = time.monotonic()
        globals()["start_watch"] = start_watch
    try:
        asyncio.run(run_cli(args))
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
    except PermissionError as e:
        raise SystemExit(f"Refused by safety guard: {e}")
    except Exception as e:
        raise SystemExit(f"Error: {e}")


if __name__ == "__main__":
    main()
