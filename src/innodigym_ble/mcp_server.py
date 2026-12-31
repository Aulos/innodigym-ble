"""MCP server (Model Context Protocol) for Innodigym gyms via the local innodigym-web bridge.

Talks HTTP + SSE to `innodigym-web` (never directly to Bluetooth), so it can run alongside
Home Assistant and the web UI without competing for the gym's single BLE connection.

Install & run (stdio default for MCP clients):
    pip install -e ".[mcp]"
    innodigym-mcp --bridge-url http://127.0.0.1:8080

Or streamable HTTP (LAN MCP clients):
    innodigym-mcp --transport streamable-http --host 0.0.0.0 --port 8766 --bridge-url http://127.0.0.1:8080

Remote Load (`05 04`) tool is ONLY registered when `--allow-load` (or INNODIGYM_MCP_ALLOW_LOAD=1)
is passed AND the bridge itself runs with `--allow-load`, and every call still requires `confirm=True`.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
import time
from typing import Any, Dict, List, Optional

import aiohttp
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

DEFAULT_BRIDGE_URL = os.environ.get("INNODIGYM_BRIDGE_URL", "http://127.0.0.1:8080")
VALID_MODES = ("standard", "eccentric", "chain", "speed")


def summarize_samples(snapshots: List[Dict[str, Any]], duration_s: float) -> Dict[str, Any]:
    """Pure summary of live telemetry snapshots collected over a time window."""
    tels = [s.get("telemetry") or {} for s in snapshots if s.get("connected") and s.get("telemetry")]
    if not tels:
        connected = snapshots[-1].get("connected") if snapshots else False
        return {
            "samples": 0,
            "connected": bool(connected),
            "note": "No live telemetry received in window (gym may be disconnected or not streaming).",
        }

    fl = [float(t.get("force_kg_l") or 0.0) for t in tels]
    fr = [float(t.get("force_kg_r") or 0.0) for t in tels]
    pl = [t["pos_l"] for t in tels if isinstance(t.get("pos_l"), int)]
    pr = [t["pos_r"] for t in tels if isinstance(t.get("pos_r"), int)]
    last = tels[-1]
    first = tels[0]
    loaded_flags = [bool(s.get("loaded")) for s in snapshots if s.get("connected")]

    def reps_delta(key: str) -> Optional[int]:
        if isinstance(first.get(key), int) and isinstance(last.get(key), int):
            return int(last[key] - first[key])
        return None

    return {
        "samples": len(tels),
        "duration_s": round(duration_s, 2),
        "connected": True,
        "loaded_initial": loaded_flags[0] if loaded_flags else None,
        "loaded_final": loaded_flags[-1] if loaded_flags else None,
        "mode": last.get("mode"),
        "target_kg_l": last.get("set_kg_l"),
        "target_kg_r": last.get("set_kg_r"),
        "max_force_kg_l": round(max(fl), 2),
        "max_force_kg_r": round(max(fr), 2),
        "mean_force_kg_l": round(sum(fl) / len(fl), 2),
        "mean_force_kg_r": round(sum(fr) / len(fr), 2),
        "reps_delta_l": reps_delta("reps_l"),
        "reps_delta_r": reps_delta("reps_r"),
        "reps_now_l": last.get("reps_l"),
        "reps_now_r": last.get("reps_r"),
        "position_range_l": (max(pl) - min(pl)) if pl else None,
        "position_range_r": (max(pr) - min(pr)) if pr else None,
    }


def compact_state(state: Dict[str, Any]) -> Dict[str, Any]:
    t = state.get("telemetry") or {}
    info = state.get("info") or {}
    out: Dict[str, Any] = {
        "connected": bool(state.get("connected")),
        "model": state.get("model"),
        "address": state.get("address"),
        "loaded": bool(state.get("loaded")) if state.get("connected") else None,
        "allow_load_on_bridge": bool(state.get("allow_load")),
        "volume": state.get("volume"),
        "limits_kg_per_cable": [info["min_kg"], info["max_kg"]] if "min_kg" in info and "max_kg" in info else None,
        "status": state.get("status"),
    }
    if state.get("connected") and t:
        out["telemetry"] = {
            "mode": t.get("mode"),
            "set_kg_l": t.get("set_kg_l"),
            "set_kg_r": t.get("set_kg_r"),
            "force_kg_l": t.get("force_kg_l"),
            "force_kg_r": t.get("force_kg_r"),
            "reps_l": t.get("reps_l"),
            "reps_r": t.get("reps_r"),
            "pos_l": t.get("pos_l"),
            "pos_r": t.get("pos_r"),
            "velocity": t.get("vel_signed"),
        }
    return out


class _BridgeClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._session: Optional[aiohttp.ClientSession] = None

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def get_state(self) -> Dict[str, Any]:
        s = await self.session()
        try:
            async with s.get(f"{self.base_url}/api/state", timeout=aiohttp.ClientTimeout(total=12)) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400 or not isinstance(data, dict) or "telemetry" not in data:
                    raise ToolError(f"Bridge /api/state returned HTTP {resp.status} (not an innodigym-web state).")
                return data
        except ToolError:
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ToolError(f"Cannot reach innodigym-web bridge at {self.base_url}: {err}") from err

    async def get_json(self, path: str, timeout: float = 15.0) -> Dict[str, Any]:
        s = await self.session()
        try:
            async with s.get(f"{self.base_url}{path}", timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ToolError(f"Cannot reach innodigym-web bridge at {self.base_url}: {err}") from err
        if not isinstance(data, dict) or resp.status >= 400 or data.get("ok") is False:
            msg = data.get("error") if isinstance(data, dict) else None
            raise ToolError(str(msg or f"Bridge {path} failed with HTTP {resp.status}."))
        return data

    async def post(self, path: str, payload: Optional[dict] = None, timeout: float = 25.0) -> Dict[str, Any]:
        s = await self.session()
        try:
            async with s.post(
                f"{self.base_url}{path}",
                json=payload if payload is not None else {},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ToolError(f"Cannot reach innodigym-web bridge at {self.base_url}: {err}") from err
        if not isinstance(data, dict) or resp.status >= 400 or data.get("ok") is False:
            msg = data.get("error") if isinstance(data, dict) else None
            raise ToolError(str(msg or f"Bridge {path} failed with HTTP {resp.status}."))
        return data


def build_mcp(bridge_url: str = DEFAULT_BRIDGE_URL, allow_load: bool = False) -> FastMCP:
    bridge = _BridgeClient(bridge_url)

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            await bridge.close()

    mcp = FastMCP(
        "innodigym",
        lifespan=lifespan,
        instructions=(
            "Control and monitor an Innodigym cable gym via its local innodigym-web BLE bridge. "
            "Weights are per cable (machine limits typically 3-45 kg per cable on P1 Plus). "
            "Setting weight/mode NEVER engages motor tension and only works while unloaded. "
            "Unload removes resistance immediately (05 02). Loading engages motor tension (05 04) "
            "and is only available when explicitly enabled."
        ),
    )
    mcp.settings.log_level = "WARNING"

    @mcp.tool()
    async def get_gym_status() -> dict[str, Any]:
        """Get current gym connection state, resistance load state (loaded vs idle), mode, target weight per cable, and live force/reps telemetry."""
        return compact_state(await bridge.get_state())

    @mcp.tool()
    async def measure_workout(duration_s: float = 5.0) -> dict[str, Any]:
        """Watch live gym telemetry for duration_s seconds (1-30) and summarize peak/mean force (L/R), rep count change, position movement range, and load state. Use to check whether someone is actively pulling cables and how hard."""
        dur = max(1.0, min(30.0, float(duration_s)))
        snapshots: List[Dict[str, Any]] = []
        try:
            snapshots.append(await bridge.get_state())
        except ToolError:
            pass
        s = await bridge.session()
        deadline = time.monotonic() + dur
        buf = b""
        try:
            async with s.get(
                f"{bridge.base_url}/api/events",
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=10),
            ) as resp:
                if resp.status != 200:
                    raise ToolError(f"Bridge SSE stream returned HTTP {resp.status}")
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        chunk = await asyncio.wait_for(resp.content.read(4096), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line_b, buf = buf.split(b"\n", 1)
                        line = line_b.decode("utf-8", errors="replace").rstrip("\r")
                        if line.startswith("data:"):
                            raw = line[5:].strip()
                            try:
                                obj = json.loads(raw)
                            except ValueError:
                                continue
                            if isinstance(obj, dict):
                                snapshots.append(obj)
        except ToolError:
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ToolError(f"Error streaming bridge telemetry: {err}") from err
        return summarize_samples(snapshots, dur)

    @mcp.tool()
    async def scan_gyms() -> list[dict]:
        """Scan nearby BLE devices for ~5 seconds and return discovered Innodigym machines (address, name, model hint, RSSI)."""
        data = await bridge.post("/api/scan", {"all": False}, timeout=25.0)
        rows = data.get("results") or []
        return [
            {"address": r.get("address"), "name": r.get("name"), "model_hint": r.get("model_hint"), "rssi": r.get("rssi"), "family": r.get("family")}
            for r in rows
            if isinstance(r, dict)
        ]

    @mcp.tool()
    async def connect_gym(address: str = "", name_hint: str = "") -> dict[str, Any]:
        """Connect the bridge to the gym over Bluetooth. Pass address (BLE MAC) or leave blank to auto-find a unique nearby Innodigym machine. Optional name_hint like 'P1 Plus'."""
        data = await bridge.post("/api/connect", {"address": address, "name_hint": name_hint}, timeout=60.0)
        return compact_state(data.get("state") or {})

    @mcp.tool()
    async def disconnect_gym() -> dict[str, Any]:
        """Disconnect the bridge from the gym (sends Unload 05 02 first to remove any resistance, then closes BLE)."""
        data = await bridge.post("/api/disconnect", {}, timeout=30.0)
        return compact_state(data.get("state") or {})

    @mcp.tool()
    async def set_weight(weight_kg: float, mode: str = "standard") -> dict[str, Any]:
        """Set target resistance weight per cable in kg (e.g. 10 = 10 kg per cable) and mode (standard, eccentric, chain, speed) WHILE UNLOADED. Does NOT turn motor tension on — user loads via physical handle button (or load tool if enabled). Refused by bridge while loaded or outside machine limits."""
        m = (mode or "standard").lower().strip()
        if m not in VALID_MODES:
            raise ToolError(f"Invalid mode {mode!r}; choose one of {', '.join(VALID_MODES)}.")
        data = await bridge.post("/api/weight", {"weight_kg": float(weight_kg), "mode": m}, timeout=25.0)
        st = compact_state(data.get("state") or {})
        st["command_sent"] = f"Target weight set to {float(weight_kg):g} kg per cable, mode={m} (resistance still off until loaded)."
        return st

    @mcp.tool()
    async def unload() -> dict[str, Any]:
        """Immediately stop/remove motor resistance (sends Unload 05 02). Safe to call whenever connected — use this whenever the user asks to stop, release, or unload the gym."""
        data = await bridge.post("/api/unload", {}, timeout=20.0)
        st = compact_state(data.get("state") or {})
        st["command_sent"] = "Unload sent (05 02) — motor resistance turned off."
        return st

    @mcp.tool()
    async def set_volume(volume: int) -> dict[str, Any]:
        """Set machine buzzer volume level from 0 (mute, silent) to 10 (loudest)."""
        v = int(volume)
        if v < 0 or v > 10:
            raise ToolError("Volume must be between 0 and 10 (0 = mute).")
        data = await bridge.post("/api/volume", {"volume": v}, timeout=20.0)
        st = data.get("state") or {}
        return {"volume": st.get("volume"), "requested_volume": v, "status": st.get("status")}

    def _wo_brief(data: Dict[str, Any]) -> Dict[str, Any]:
        st = data.get("state") or {}
        return {"workout": st.get("workout") or {}, "connected": st.get("connected")}

    @mcp.tool()
    async def list_workouts() -> dict[str, Any]:
        """List guided workout plans (starter presets and saved plans with IDs and structure), recent sessions, and current workout state on the bridge."""
        data = await bridge.get_json("/api/workouts", timeout=15.0)
        wo = data.get("workouts") or {}

        def brief(p):
            return {
                "id": p.get("id"),
                "name": p.get("name"),
                "builtin": bool(p.get("builtin")),
                "exercises": [
                    {"name": e.get("name"), "mode": e.get("mode"), "sets": len(e.get("sets") or []), "reps_first": (e.get("sets") or [{}])[0].get("reps"), "weight_kg_first": (e.get("sets") or [{}])[0].get("weight_kg")}
                    for e in (p.get("exercises") or [])
                ],
            }

        return {
            "presets": [brief(p) for p in wo.get("presets") or []],
            "saved": [brief(p) for p in wo.get("saved") or []],
            "history_count": len(wo.get("history") or []),
        }

    @mcp.tool()
    async def start_workout(plan_id: str = "", plan: Optional[dict[str, Any]] = None, auto_set_weight: bool = True, auto_unload_on_target: bool = False) -> dict[str, Any]:
        """Start a guided workout session on the bridge. Pass plan_id from list_workouts OR inline custom plan JSON {name, exercises:[{name, mode, weight_kg (per cable), reps, sets (int count or list), rest_s}]}. Engine sets weights between sets while unloaded, counts live reps, manages rest. Never auto-loads tension."""
        target: Any = plan if isinstance(plan, dict) and plan else plan_id
        if not target:
            raise ToolError("Provide plan_id or inline plan object.")
        payload: Dict[str, Any] = {"plan_id": target} if isinstance(target, str) else {"plan": target}
        payload["auto_set_weight"] = bool(auto_set_weight)
        payload["auto_unload_on_target"] = bool(auto_unload_on_target)
        data = await bridge.post("/api/workout/start", payload, timeout=25.0)
        return _wo_brief(data)

    @mcp.tool()
    async def control_workout(action: str) -> dict[str, Any]:
        """Control a running guided workout: skip_rest, finish_set (unload and log set), begin_set (start counting without load), pause, resume, skip_set, skip_exercise, stop (unload and save partial session), dismiss."""
        a = (action or "").strip().lower()
        allowed = ("skip_rest", "next", "finish_set", "begin_set", "pause", "resume", "skip_set", "skip_exercise", "stop", "dismiss")
        if a not in allowed:
            raise ToolError(f"Unknown action {action!r}; allowed: {', '.join(allowed)}")
        data = await bridge.post("/api/workout/action", {"action": a}, timeout=25.0)
        return _wo_brief(data)

    if allow_load:
        @mcp.tool()
        async def load(confirm: bool = False) -> dict[str, Any]:
            """Engage motor resistance remotely (05 04). SAFETY-CRITICAL: motor tension turns ON immediately. Call with confirm=True ONLY after the user explicitly asked to load now and is holding the handle or standing clear of cables. Requires MCP server --allow-load and bridge --allow-load."""
            if confirm is not True:
                raise ToolError(
                    "Refused without confirm=true. Ask the user to confirm they want motor resistance applied now and that they are holding the handle (or clear of cables)."
                )
            data = await bridge.post("/api/load", {"confirm": True}, timeout=20.0)
            st = compact_state(data.get("state") or {})
            st["command_sent"] = "Load sent (05 04). Use unload tool to stop resistance immediately."
            return st

    return mcp


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="MCP server for Innodigym gyms (bridges to local innodigym-web over HTTP/SSE).")
    ap.add_argument("--bridge-url", default=DEFAULT_BRIDGE_URL, help="URL of innodigym-web (default env INNODIGYM_BRIDGE_URL or http://127.0.0.1:8080)")
    ap.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio", help="MCP transport (default stdio)")
    ap.add_argument("--host", default="127.0.0.1", help="Bind host for streamable-http transport (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8766, help="Bind port for streamable-http transport (default 8766)")
    ap.add_argument(
        "--allow-load",
        action="store_true",
        default=os.environ.get("INNODIGYM_MCP_ALLOW_LOAD") == "1",
        help="Expose the Load (05 04) tool (off by default; bridge also needs --allow-load and each call needs confirm=true).",
    )
    args = ap.parse_args(argv)

    mcp = build_mcp(args.bridge_url, allow_load=args.allow_load)
    if args.transport == "streamable-http":
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        mcp.settings.streamable_http_path = "/mcp"
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
