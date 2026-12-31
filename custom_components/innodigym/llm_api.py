"""Native Home Assistant LLM API ("Tool Provider") for Innodigym (HA 2024.11+ / verified on 2026.12).

Registers an API named "Innodigym" via llm.async_register_api(), which makes it appear in
conversation agents' Tool Providers selector (next to "Device control") and automatically
exposes its tools over Home Assistant's MCP Server integration at /api/mcp/<API ID>.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict

import probatio
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from .api import InnodigymBridgeError
from .const import DOMAIN, MODES
from .coordinator import InnodigymCoordinator

API_PROMPT = (
    "You are controlling an Innodigym smart cable gym via the local bridge. "
    "Important rules:\n"
    "- All weights are PER CABLE (combined weight is roughly 2x the per-cable weight). "
    "Respect the machine's reported min/max kg limits.\n"
    "- Setting weight or mode (innodigym__set_weight) NEVER turns motor tension on; it is only "
    "accepted while the machine is unloaded (idle). If loaded, the call fails with an error — "
    "tell the user to unload first.\n"
    "- innodigym__unload immediately removes motor tension and is always safe to call.\n"
    "- innodigym__load turns motor resistance ON remotely. Only call it when the user explicitly "
    "asks to load/apply resistance right now and is holding the handle or clear of cables, and "
    "pass confirm=true. If the bridge has load disabled, report that honestly.\n"
    "- Raw rep numbers in status are cumulative machine counters that do not reset between sets. "
    "To count reps during an exercise window, use innodigym__measure_workout which returns rep deltas.\n"
    "- Guided workouts: use innodigym__list_workouts to see starter/saved plans, innodigym__start_workout to start a plan "
    "(or build a custom plan JSON from user request), and innodigym__control_workout for skip_rest, finish_set, pause, stop. "
    "Workouts NEVER auto-load tension — user presses handle button unless they explicitly ask to load."
)


def _workout_summary(state: Dict[str, Any]) -> Dict[str, Any]:
    w = (state or {}).get("workout") or {}
    return {
        "phase": w.get("phase"),
        "paused": w.get("paused"),
        "plan_name": w.get("plan_name"),
        "exercise_name": w.get("exercise_name"),
        "set_in_exercise": w.get("set_in_exercise"),
        "exercise_set_count": w.get("exercise_set_count"),
        "target_weight_kg": w.get("target_weight_kg"),
        "target_reps": w.get("target_reps"),
        "reps_done": w.get("reps_done"),
        "rest_remaining_s": w.get("rest_remaining_s"),
        "target_reached": w.get("target_reached"),
        "sets_done_count": w.get("sets_done_count"),
        "message": w.get("message"),
    }


class _BaseGymTool(llm.Tool):
    """Shared coordinator access and consistent error handling for Innodigym LLM tools."""

    integration = DOMAIN

    def __init__(self, coordinator: InnodigymCoordinator) -> None:
        self._coord = coordinator

    async def _call_bridge(self, coro) -> llm.ToolResult:
        try:
            state = await coro
        except InnodigymBridgeError as err:
            if err.state is not None and isinstance(err.state, dict):
                self._coord.apply_bridge_state_sync(err.state)
            # Model-readable failure (HA relays error=True results cleanly to the model):
            return llm.ToolResult(data={"error": str(err), "success": False}, error=True)
        except Exception as err:  # noqa: BLE001 - network/client errors become model-readable tool results
            return llm.ToolResult(data={"error": f"{type(err).__name__}: {err}", "success": False}, error=True)
        if isinstance(state, dict) and "telemetry" in state:
            self._coord.apply_bridge_state_sync(state)
            return llm.ToolResult(data={**_status_summary(state), "success": True})
        return llm.ToolResult(data={"success": True})


def _status_summary(state: Dict[str, Any]) -> Dict[str, Any]:
    t = state.get("telemetry") or {}
    info = state.get("info") or {}
    out: Dict[str, Any] = {
        "connected": bool(state.get("connected")),
        "model": state.get("model"),
        "loaded": bool(state.get("loaded")) if state.get("connected") else None,
        "volume": state.get("volume"),
        "load_button_available": bool(state.get("allow_load")),
    }
    out["workout"] = _workout_summary(state)
    if "min_kg" in info and "max_kg" in info:
        out["min_weight_kg_per_cable"] = info["min_kg"]
        out["max_weight_kg_per_cable"] = info["max_kg"]
    if state.get("connected") and t:
        out.update({
            "mode": t.get("mode"),
            "target_weight_kg_l": t.get("set_kg_l"),
            "target_weight_kg_r": t.get("set_kg_r"),
            "force_kg_l": t.get("force_kg_l"),
            "force_kg_r": t.get("force_kg_r"),
            "reps_counter_l": t.get("reps_l"),
            "reps_counter_r": t.get("reps_r"),
        })
    return out


class GetStatusTool(_BaseGymTool):
    name = "innodigym__get_status"
    title = "Get gym status"
    description = "Read current Innodigym gym status: BLE connection, loaded (resistance on/off), mode, target weight per cable, live force, cumulative rep counters, volume, and allowed min/max weight per cable."
    annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=True)
    parameters = probatio.Schema({})

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        try:
            state = await self._coord.client.get_state()
        except InnodigymBridgeError as err:
            return llm.ToolResult(data={"error": str(err), "success": False}, error=True)
        self._coord.apply_bridge_state_sync(state)
        return llm.ToolResult(data=_status_summary(state))


class MeasureWorkoutTool(_BaseGymTool):
    name = "innodigym__measure_workout"
    title = "Measure workout activity"
    description = "Observe live gym telemetry for duration_s seconds (1-15, default 5) and report peak force per cable and how many reps were performed during that window. Use to answer whether someone is exercising right now and how many reps they did."
    annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=False, open_world=True)
    parameters = probatio.Schema({probatio.Optional("duration_s", default=5.0): probatio.Coerce(float)})

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        try:
            dur = max(1.0, min(15.0, float(tool_input.tool_args.get("duration_s", 5.0))))
        except (TypeError, ValueError):
            dur = 5.0
        samples: list[dict[str, Any]] = []
        loaded_flags: list[bool] = []
        start = time.monotonic()
        while True:
            try:
                st = await self._coord.client.get_state()
            except InnodigymBridgeError as err:
                return llm.ToolResult(data={"error": str(err), "success": False}, error=True)
            if st.get("connected") and st.get("telemetry"):
                samples.append(st["telemetry"])
                loaded_flags.append(bool(st.get("loaded")))
            now = time.monotonic()
            if now - start >= dur:
                break
            await asyncio.sleep(min(0.25, max(0.05, dur - (now - start))))

        if not samples:
            return llm.ToolResult(data={"samples": 0, "error": "No live gym telemetry received; machine may be disconnected.", "success": False}, error=True)

        fl = [float(t.get("force_kg_l") or 0.0) for t in samples]
        fr = [float(t.get("force_kg_r") or 0.0) for t in samples]
        first, last = samples[0], samples[-1]

        def delta(key: str):
            if isinstance(first.get(key), int) and isinstance(last.get(key), int):
                return int(last[key] - first[key])
            return None

        data = {
            "success": True,
            "duration_s": round(time.monotonic() - start, 2),
            "samples": len(samples),
            "loaded": loaded_flags[-1],
            "mode": last.get("mode"),
            "target_weight_kg_per_cable": last.get("set_kg_l"),
            "max_force_kg_l": round(max(fl), 2),
            "max_force_kg_r": round(max(fr), 2),
            "reps_done_l": delta("reps_l"),
            "reps_done_r": delta("reps_r"),
        }
        return llm.ToolResult(data=data)


class SetWeightTool(_BaseGymTool):
    name = "innodigym__set_weight"
    title = "Set gym weight and mode"
    description = (
        "Set target resistance weight PER CABLE in kg (not combined weight) and mode "
        "(standard, eccentric, chain, speed) on an UNLOADED Innodigym gym. Does not engage motor tension; "
        "refused while resistance is loaded or outside machine limits."
    )
    annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=True, open_world=True)
    parameters = probatio.Schema({
        probatio.Required("weight_kg"): probatio.Coerce(float),
        probatio.Optional("mode", default="standard"): str,
    })

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        w = tool_input.tool_args.get("weight_kg")
        mode = str(tool_input.tool_args.get("mode") or "standard").lower()
        if mode not in MODES:
            return llm.ToolResult(data={"error": f"Unknown mode {mode!r}; use one of {', '.join(MODES)}.", "success": False}, error=True)
        if w is None or float(w) <= 0:
            return llm.ToolResult(data={"error": "weight_kg must be a positive number (per cable).", "success": False}, error=True)
        return await self._call_bridge(self._coord.client.set_weight(float(w), mode))


class UnloadTool(_BaseGymTool):
    name = "innodigym__unload"
    title = "Unload gym (stop resistance)"
    description = "Immediately remove motor resistance (Unload 05 02) on the Innodigym gym. Safe stop command — use whenever user asks to stop, release tension, or unload."
    annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=True, open_world=True)
    parameters = probatio.Schema({})

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        return await self._call_bridge(self._coord.client.unload())


class LoadTool(_BaseGymTool):
    name = "innodigym__load"
    title = "Load gym (apply resistance)"
    description = (
        "Turn motor resistance ON remotely (05 04). SAFETY: tension applies immediately. "
        "Call ONLY when the user explicitly asked to load/apply resistance now and is holding the handle "
        "or clear of cables, with confirm=true. Requires bridge started with --allow-load. Use innodigym__unload to stop."
    )
    annotations = llm.ToolAnnotations(read_only=False, destructive=True, idempotent=False, open_world=True)
    parameters = probatio.Schema({probatio.Required("confirm"): bool})

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        if tool_input.tool_args.get("confirm") is not True:
            return llm.ToolResult(data={"error": "Refused without confirm=true. Confirm with the user before applying motor resistance.", "success": False}, error=True)
        return await self._call_bridge(self._coord.client.load(confirm=True))


class SetVolumeTool(_BaseGymTool):
    name = "innodigym__set_volume"
    title = "Set gym buzzer volume"
    description = "Set Innodigym buzzer volume level (integer 0 to 10, 0 = mute). Returns machine read-back volume."
    annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=True, open_world=True)
    parameters = probatio.Schema({probatio.Required("volume"): probatio.Coerce(int)})

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        v = int(tool_input.tool_args.get("volume"))
        if not (0 <= v <= 10):
            return llm.ToolResult(data={"error": "Volume must be between 0 and 10 (0 = mute).", "success": False}, error=True)
        try:
            state = await self._coord.client.set_volume(v)
        except InnodigymBridgeError as err:
            return llm.ToolResult(data={"error": str(err), "success": False}, error=True)
        if isinstance(state, dict) and "telemetry" in state:
            self._coord.apply_bridge_state_sync(state)
        vol = (state or {}).get("volume") if isinstance(state, dict) else None
        return llm.ToolResult(data={"success": True, "volume": vol, "requested_volume": v})


class ListWorkoutsTool(_BaseGymTool):
    name = "innodigym__list_workouts"
    title = "List workout plans and current workout"
    description = "List available Innodigym workout plans (starter presets and saved plans with their IDs and exercise structure) plus recent workout sessions and current workout state. Call before innodigym__start_workout if user asks to use an existing plan."
    annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=True)
    parameters = probatio.Schema({})

    @staticmethod
    def _plan_brief(p: dict) -> dict:
        exs = []
        for ex in p.get("exercises") or []:
            sets = ex.get("sets") or []
            ws = sorted({s.get("weight_kg") for s in sets if isinstance(s, dict) and "weight_kg" in s})
            exs.append({
                "name": ex.get("name"),
                "mode": ex.get("mode"),
                "sets": len(sets),
                "reps_per_set_first": sets[0].get("reps") if sets else None,
                "weight_kg_options": ws,
                "rest_s_first": sets[0].get("rest_s") if sets else ex.get("rest_s"),
            })
        return {"id": p.get("id"), "name": p.get("name"), "builtin": bool(p.get("builtin")), "exercises": exs}

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        try:
            body = await self._coord.client.get_workouts()
        except InnodigymBridgeError as err:
            return llm.ToolResult(data={"error": str(err), "success": False}, error=True)
        st = body.get("state") if isinstance(body, dict) else None
        if isinstance(st, dict) and "telemetry" in st:
            self._coord.apply_bridge_state_sync(st)
        wo = (body.get("workouts") if isinstance(body, dict) else None) or {}
        hist = [
            {"plan_name": h.get("plan_name"), "sets_completed": h.get("sets_completed"), "total_reps": h.get("total_reps"), "status": h.get("status"), "ended_wall": h.get("ended_wall")}
            for h in (wo.get("history") or [])[:5]
            if isinstance(h, dict)
        ]
        state_now = self._coord.data or {}
        return llm.ToolResult(data={
            "success": True,
            "gym_connected": bool(state_now.get("connected")),
            "presets": [self._plan_brief(p) for p in wo.get("presets") or []],
            "saved": [self._plan_brief(p) for p in wo.get("saved") or []],
            "recent_history": hist,
            "current_workout": _workout_summary(state_now),
        })


class StartWorkoutTool(_BaseGymTool):
    name = "innodigym__start_workout"
    title = "Start guided workout"
    description = (
        "Start a guided Innodigym workout (engine sets target weights between sets while unloaded, counts live reps per set, manages rest timers). "
        "Pass EITHER plan_id (a preset or saved ID from innodigym__list_workouts) OR a custom plan JSON object built from the user's request: "
        "{\"name\": \"Workout name\", \"exercises\": [{\"name\": \"Chest Press\", \"mode\": \"standard\", \"weight_kg\": 8, \"reps\": 10, \"sets\": 3, \"rest_s\": 60}]} "
        "where mode is standard/eccentric/chain/speed, weight_kg is PER CABLE, sets can be an integer count OR list of {\"weight_kg\": w, \"reps\": r} for per-set weights, rest_s seconds. "
        "Workout never auto-loads resistance: user presses handle button (or load tool only on explicit request). Set auto_unload_on_target=false unless user explicitly wants automatic unloading on target reps."
    )
    annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=True)
    parameters = probatio.Schema({
        probatio.Optional("plan_id"): str,
        probatio.Optional("plan"): dict,
        probatio.Optional("auto_set_weight", default=True): bool,
        probatio.Optional("auto_unload_on_target", default=False): bool,
    })

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        args = tool_input.tool_args
        plan_id = args.get("plan_id")
        plan = args.get("plan")
        target: Any = plan if isinstance(plan, dict) and plan else plan_id
        if not target:
            return llm.ToolResult(data={"error": "Provide plan_id from innodigym__list_workouts or a custom plan object.", "success": False}, error=True)
        cfg = {
            "auto_set_weight": args.get("auto_set_weight", True),
            "auto_unload_on_target": args.get("auto_unload_on_target", False),
        }
        return await self._call_bridge(self._coord.client.start_workout(target, cfg))


class ControlWorkoutTool(_BaseGymTool):
    name = "innodigym__control_workout"
    title = "Control active workout"
    description = (
        "Control a running guided Innodigym workout with an action: "
        "skip_rest (skip remaining rest timer), finish_set (end current set early, unload and log), pause, resume, "
        "skip_set (skip upcoming set without logging), skip_exercise (skip to next exercise), "
        "stop (stop workout, unload resistance and save partial session), dismiss (close completed summary)."
    )
    annotations = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=False, open_world=True)
    parameters = probatio.Schema({probatio.Required("action"): str})

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        action = str(tool_input.tool_args.get("action") or "").strip().lower()
        allowed = ("skip_rest", "next", "finish_set", "pause", "resume", "skip_set", "skip_exercise", "stop", "dismiss", "begin_set")
        if action not in allowed:
            return llm.ToolResult(data={"error": f"Unknown action {action!r}; choose one of {', '.join(allowed)}.", "success": False}, error=True)
        return await self._call_bridge(self._coord.client.workout_action(action))


class InnodigymLLMAPI(llm.API):
    """Innodigym LLM API registered as a selectable Tool Provider for conversation agents."""

    def __init__(self, hass: HomeAssistant, entry, coordinator: InnodigymCoordinator) -> None:
        super().__init__(hass=hass, id=f"{DOMAIN}-{entry.entry_id}", name="Innodigym", requires_admin=False)
        self._coordinator = coordinator

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        c = self._coordinator
        tools: list[llm.Tool] = [
            GetStatusTool(c),
            MeasureWorkoutTool(c),
            SetWeightTool(c),
            UnloadTool(c),
            LoadTool(c),
            SetVolumeTool(c),
            ListWorkoutsTool(c),
            StartWorkoutTool(c),
            ControlWorkoutTool(c),
        ]
        return llm.APIInstance(api=self, api_prompt=API_PROMPT, llm_context=llm_context, tools=tools)
