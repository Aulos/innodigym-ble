"""Pure aiohttp client + SSE parser + push-coalescing logic for innodigym-web.

This module intentionally imports NOTHING from Home Assistant so it can be unit-tested
standalone and reused without HA's dependency tree.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import aiohttp

KEEPALIVE_FIELDS = ()


class InnodigymBridgeError(Exception):
    """Raised when the bridge returns an error or non-bridge response."""

    def __init__(self, message: str, state: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.state = state if isinstance(state, dict) else None


def normalize_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        raise ValueError("Bridge URL is required.")
    if not u.startswith(("http://", "https://")):
        u = "http://" + u
    return u


class SSEDecoder:
    """Incremental Server-Sent Events decoder tolerant of arbitrary TCP chunk splits."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._data_lines: List[str] = []

    def feed(self, chunk: bytes) -> List[Dict[str, Any]]:
        if chunk:
            self._buf.extend(chunk)
        out: List[Dict[str, Any]] = []
        while True:
            idx = self._buf.find(b"\n")
            if idx < 0:
                break
            raw_line = bytes(self._buf[:idx])
            del self._buf[: idx + 1]
            line = raw_line.rstrip(b"\r").decode("utf-8", errors="replace")
            if line == "":
                if self._data_lines:
                    data = "\n".join(self._data_lines)
                    self._data_lines.clear()
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        out.append(obj)
            elif line.startswith(":"):
                continue  # comment / keepalive
            elif line.startswith("data:"):
                val = line[5:]
                if val.startswith(" "):
                    val = val[1:]
                self._data_lines.append(val)
        if len(self._buf) > 2_000_000:
            # Runaway non-newline garbage from a misbehaving endpoint; drop to stay bounded.
            self._buf.clear()
            self._data_lines.clear()
        return out


_IMMEDIATE_TOP = ("connected", "loaded", "button_loaded", "session_id", "allow_load", "volume", "address")
_IMMEDIATE_TEL = ("mode", "reps_l", "reps_r", "set_kg_l", "set_kg_r")
_IMMEDIATE_WO = ("phase", "reps_done", "target_reached", "paused", "sets_done_count", "set_in_exercise")


def push_delay_s(
    prev: Optional[Dict[str, Any]],
    new: Dict[str, Any],
    elapsed_since_last_push_s: float,
    coalesce_s: float = 1.0,
) -> float:
    """Seconds to wait before pushing `new` to HA (0.0 = push immediately).

    Discrete state (connection, load state, reps, target weight, mode, volume) is immediate.
    Continuous force/position/age updates are coalesced to `coalesce_s` seconds.
    """
    if prev is None:
        return 0.0
    for k in _IMMEDIATE_TOP:
        if prev.get(k) != new.get(k):
            return 0.0
    pt = prev.get("telemetry") or {}
    nt = new.get("telemetry") or {}
    for k in _IMMEDIATE_TEL:
        if pt.get(k) != nt.get(k):
            return 0.0
    pw = prev.get("workout") or {}
    nw = new.get("workout") or {}
    for k in _IMMEDIATE_WO:
        if pw.get(k) != nw.get(k):
            return 0.0
    return max(0.0, coalesce_s - max(0.0, elapsed_since_last_push_s))


class InnodigymBridgeClient:
    """Async HTTP client for the local innodigym-web bridge."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str):
        self.session = session
        self.base_url = normalize_url(base_url)

    async def _request(self, method: str, path: str, payload: Optional[dict] = None, timeout: float = 20.0) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            async with self.session.request(
                method,
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=10.0),
            ) as resp:
                text = await resp.text()
                try:
                    body = json.loads(text) if text else {}
                except ValueError:
                    raise InnodigymBridgeError(
                        f"Bridge at {self.base_url} returned non-JSON response (HTTP {resp.status})."
                    ) from None
                if not isinstance(body, dict):
                    raise InnodigymBridgeError(f"Unexpected JSON payload from {url} (HTTP {resp.status}).")
                if resp.status >= 400 or body.get("ok") is False:
                    msg = str(body.get("error") or f"Bridge returned HTTP {resp.status}.")
                    raise InnodigymBridgeError(msg, body.get("state"))
                return body
        except (aiohttp.ClientError, TimeoutError) as err:
            raise InnodigymBridgeError(f"Cannot reach innodigym-web at {self.base_url}: {err or type(err).__name__}") from err

    async def get_state(self) -> Dict[str, Any]:
        body = await self._request("GET", "/api/state", timeout=12.0)
        if "telemetry" not in body or "connected" not in body:
            raise InnodigymBridgeError(
                f"URL {self.base_url} responded, but it does not look like an innodigym-web bridge."
            )
        return body

    def _state_or_raise(self, body: Dict[str, Any]) -> Dict[str, Any]:
        st = body.get("state")
        return st if isinstance(st, dict) else body

    async def set_weight(self, weight_kg: float, mode: str) -> Dict[str, Any]:
        body = await self._request("POST", "/api/weight", {"weight_kg": weight_kg, "mode": mode}, timeout=20.0)
        return self._state_or_raise(body)

    async def set_volume(self, volume: int) -> Dict[str, Any]:
        body = await self._request("POST", "/api/volume", {"volume": int(volume)}, timeout=20.0)
        return self._state_or_raise(body)

    async def unload(self) -> Dict[str, Any]:
        body = await self._request("POST", "/api/unload", {}, timeout=20.0)
        return self._state_or_raise(body)

    async def load(self, confirm: bool = True) -> Dict[str, Any]:
        body = await self._request("POST", "/api/load", {"confirm": bool(confirm)}, timeout=20.0)
        return self._state_or_raise(body)

    async def get_workouts(self) -> Dict[str, Any]:
        return await self._request("GET", "/api/workouts", timeout=15.0)

    async def start_workout(self, target: Any, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"plan_id": target} if isinstance(target, str) else {"plan": target}
        if config:
            payload.update(config)
        body = await self._request("POST", "/api/workout/start", payload, timeout=25.0)
        return self._state_or_raise(body)

    async def workout_action(self, action: str) -> Dict[str, Any]:
        body = await self._request("POST", "/api/workout/action", {"action": action}, timeout=25.0)
        return self._state_or_raise(body)

    async def connect_machine(self, address: str = "", name_hint: str = "") -> Dict[str, Any]:
        body = await self._request(
            "POST",
            "/api/connect",
            {"address": address, "name_hint": name_hint},
            timeout=60.0,
        )
        return self._state_or_raise(body)
