"""Guided workout engine, plan validation, and JSON persistence for Innodigym P1 gyms.

Designed around P1 safety constraints:
- Target weight/mode is only applied while UNLOADED (set between sets / during rest, never under tension).
- Machine rep counters are cumulative; per-set reps are deltas from set start to set end.
- Engine NEVER auto-loads motor resistance. Loading happens via handle button or explicit user action.
  Only Unload (`05 02`, safe direction) is automated when finishing a set or stopping.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

WORKOUT_MODES = ("standard", "eccentric", "chain", "speed")
REP_SOURCES = ("max", "min", "left", "right")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")
DATA_IMAGE_RE = re.compile(r"^data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
MAX_HISTORY = 200
IMPORT_EXPORT_FORMAT = "innodigym-workouts"
IMPORT_EXPORT_VERSION = 1
MAX_IMPORT_PLANS = 200
IMPORT_CONFLICT_MODES = ("rename", "skip", "overwrite")
# Handle release must stay continuously unloaded for this long before auto-ending a set:
RELEASE_DEBOUNCE_S = 1.3
# Unloads with 0 counted reps faster than this are treated as accidental touches/re-grips (no set consumed):
MIN_SET_DURATION_S = 5.0

STARTER_PLANS: List[Dict[str, Any]] = [
    {
        "id": "starter_push",
        "name": "Starter Push (5 kg, conservative)",
        "builtin": True,
        "exercises": [
            {
                "name": "Chest Press",
                "mode": "standard",
                "rep_source": "max",
                "rest_s": 60,
                "sets": [{"weight_kg": 5.0, "reps": 8, "rest_s": 60} for _ in range(3)],
            },
            {
                "name": "Shoulder Press",
                "mode": "standard",
                "rep_source": "max",
                "rest_s": 60,
                "sets": [{"weight_kg": 5.0, "reps": 8, "rest_s": 60} for _ in range(3)],
            },
            {
                "name": "Tricep Pushdown",
                "mode": "standard",
                "rep_source": "max",
                "rest_s": 45,
                "sets": [{"weight_kg": 5.0, "reps": 10, "rest_s": 45} for _ in range(3)],
            },
        ],
    },
    {
        "id": "starter_pull_legs",
        "name": "Starter Pull & Legs (5 kg)",
        "builtin": True,
        "exercises": [
            {
                "name": "Seated Row",
                "mode": "standard",
                "rep_source": "max",
                "rest_s": 60,
                "sets": [{"weight_kg": 5.0, "reps": 10, "rest_s": 60} for _ in range(3)],
            },
            {
                "name": "Bicep Curl",
                "mode": "standard",
                "rep_source": "max",
                "rest_s": 45,
                "sets": [{"weight_kg": 5.0, "reps": 10, "rest_s": 45} for _ in range(3)],
            },
            {
                "name": "Squat / Split Squat",
                "mode": "standard",
                "rep_source": "max",
                "rest_s": 75,
                "sets": [{"weight_kg": 5.0, "reps": 10, "rest_s": 75} for _ in range(3)],
            },
        ],
    },
]


BUILTIN_ID_SET = frozenset(p["id"] for p in STARTER_PLANS)


def _clean_name(val: Any, field: str, max_len: int) -> str:
    s = str(val or "").strip()
    if not s or len(s) > max_len:
        raise ValueError(f"{field} must be 1–{max_len} characters")
    return s


def clean_image_ref(val: Any, field: str = "image") -> str:
    """Validate an exercise image reference (local uploaded/bundled filename, URL, or image data URI)."""
    s = str(val or "").strip()
    if not s:
        return ""
    if IMAGE_NAME_RE.match(s) and ".." not in s and not s.startswith(".") and s.lower().endswith(IMAGE_EXTS):
        return s
    if s.startswith(("https://", "http://")) and len(s) <= 2048 and "\n" not in s and "\r" not in s:
        return s
    if len(s) <= 512_000 and DATA_IMAGE_RE.match(s):
        return s
    raise ValueError(f"{field} must be an image filename (.png/.jpg/.jpeg/.webp/.gif/.svg), http(s) URL, or base64 image data URL")


def _num(val: Any, field: str, lo: float, hi: float) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number") from None
    if not (lo <= f <= hi) or f != f:  # NaN guard
        raise ValueError(f"{field} must be between {lo} and {hi}")
    return f


def validate_plan(data: Any) -> Dict[str, Any]:
    """Validate and normalize a workout plan to canonical explicit per-set form."""
    if not isinstance(data, dict):
        raise ValueError("Workout plan must be a JSON object")
    name = _clean_name(data.get("name"), "plan name", 80)

    raw_id = str(data.get("id") or "").strip()
    pid = raw_id if ID_RE.match(raw_id) else uuid.uuid4().hex[:10]

    raw_ex = data.get("exercises")
    if not isinstance(raw_ex, list) or not (1 <= len(raw_ex) <= 30):
        raise ValueError("exercises must be a list of 1–30 exercises")

    exercises: List[Dict[str, Any]] = []
    for i, ex in enumerate(raw_ex):
        if not isinstance(ex, dict):
            raise ValueError(f"exercises[{i}] must be an object")
        ex_name = _clean_name(ex.get("name"), f"exercises[{i}].name", 60)
        mode = str(ex.get("mode") or "standard").lower()
        if mode not in WORKOUT_MODES:
            raise ValueError(f"exercises[{i}].mode must be one of {', '.join(WORKOUT_MODES)}")
        rep_source = str(ex.get("rep_source") or "max").lower()
        if rep_source not in REP_SOURCES:
            raise ValueError(f"exercises[{i}].rep_source must be one of {', '.join(REP_SOURCES)}")
        rest_s = int(_num(ex.get("rest_s", 60), f"exercises[{i}].rest_s", 0, 600))

        raw_sets = ex.get("sets")
        norm_sets: List[Dict[str, Any]] = []
        if isinstance(raw_sets, int) and not isinstance(raw_sets, bool):
            if not (1 <= raw_sets <= 30):
                raise ValueError(f"exercises[{i}].sets count must be 1–30")
            if "weight_kg" not in ex or "reps" not in ex:
                raise ValueError(f"exercises[{i}] with integer sets needs weight_kg and reps")
            for _ in range(raw_sets):
                w = _num(ex["weight_kg"], f"exercises[{i}].weight_kg", 0.5, 100.0)
                r = int(_num(ex["reps"], f"exercises[{i}].reps", 1, 100))
                norm_sets.append({"weight_kg": round(w, 2), "reps": r, "rest_s": rest_s})
        elif isinstance(raw_sets, list) and 1 <= len(raw_sets) <= 30:
            for j, s in enumerate(raw_sets):
                if not isinstance(s, dict):
                    raise ValueError(f"exercises[{i}].sets[{j}] must be an object")
                w = _num(s.get("weight_kg"), f"exercises[{i}].sets[{j}].weight_kg", 0.5, 100.0)
                r = int(_num(s.get("reps"), f"exercises[{i}].sets[{j}].reps", 1, 100))
                rs = int(_num(s.get("rest_s", rest_s), f"exercises[{i}].sets[{j}].rest_s", 0, 600))
                norm_sets.append({"weight_kg": round(w, 2), "reps": r, "rest_s": rs})
        else:
            raise ValueError(f"exercises[{i}].sets must be a list (1–30 sets) or integer count (1–30)")

        ex_out: Dict[str, Any] = {
            "name": ex_name,
            "mode": mode,
            "rep_source": rep_source,
            "rest_s": rest_s,
            "sets": norm_sets,
        }
        image_ref = clean_image_ref(ex.get("image"), f"exercises[{i}].image")
        if image_ref:
            ex_out["image"] = image_ref
        mirror_val = ex.get("image_mirror", False)
        if not isinstance(mirror_val, bool):
            raise ValueError(f"exercises[{i}].image_mirror must be a boolean")
        if mirror_val:
            ex_out["image_mirror"] = True
        exercises.append(ex_out)

    out: Dict[str, Any] = {"id": pid, "name": name, "exercises": exercises}
    if data.get("builtin"):
        out["builtin"] = True
    return out


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class WorkoutEngine:
    """Single-workout session state machine (phases: idle, ready, active, rest, completed)."""

    def __init__(
        self,
        data_dir: str | os.PathLike,
        *,
        is_connected: Callable[[], bool],
        apply_weight: Callable[[float, str], Awaitable[Any]],
        unload: Callable[[], Awaitable[Any]],
        on_change: Optional[Callable[[], None]] = None,
        mono: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ):
        self.data_dir = Path(data_dir)
        self._is_connected = is_connected
        self._apply_weight_cb = apply_weight
        self._unload_cb = unload
        self._on_change = on_change or (lambda: None)
        self._mono = mono
        self._wall = wall

        self._plans_file = self.data_dir / "workout_plans.json"
        self._history_file = self.data_dir / "workout_history.json"
        self._saved: Dict[str, Dict[str, Any]] = {}
        raw_saved = _read_json(self._plans_file, [])
        if isinstance(raw_saved, list):
            for item in raw_saved:
                with suppress(Exception):
                    p = validate_plan(item)
                    p.pop("builtin", None)
                    self._saved[p["id"]] = p

        self._tick_lock = asyncio.Lock()
        self.phase = "idle"
        self.paused = False
        self.plan: Optional[Dict[str, Any]] = None
        self.config: Dict[str, bool] = {"auto_set_weight": True, "auto_unload_on_target": False}
        self.ex_idx = 0
        self.set_idx = 0
        self.results: List[Dict[str, Any]] = []
        self.message = ""

        self._last_tel: Dict[str, Any] = {}
        self._last_loaded: bool = False
        self._start_reps_l: Optional[int] = None
        self._start_reps_r: Optional[int] = None
        self._carry_baseline_l: Optional[int] = None
        self._carry_baseline_r: Optional[int] = None
        self._unload_since: Optional[float] = None
        self._active_started_mono = 0.0
        self._target_reached = False
        self._target_hit_mono = 0.0
        self._auto_unload_sent = False
        self._peak_l = 0.0
        self._peak_r = 0.0
        self._rest_deadline = 0.0
        self._rest_total_s = 0
        self._pause_rest_remaining = 0.0
        self._weight_applied = False
        self._last_weight_attempt = 0.0
        self._session_start_wall = 0.0
        self._session_start_mono = 0.0
        self._session_end_mono: Optional[float] = None
        self._session_id: str = ""

    @property
    def running(self) -> bool:
        return self.phase in ("ready", "active", "rest")

    # ---------------- plans & history storage ----------------
    def overview(self, history_limit: int = 10) -> Dict[str, Any]:
        return {
            "presets": STARTER_PLANS,
            "saved": list(self._saved.values()),
            "history": self.history(history_limit),
        }

    def history(self, limit: int = 10) -> List[Dict[str, Any]]:
        raw = _read_json(self._history_file, [])
        if not isinstance(raw, list):
            return []
        return raw[-max(1, min(MAX_HISTORY, limit)):][::-1]

    def find_plan(self, plan_id: str) -> Dict[str, Any]:
        for p in STARTER_PLANS:
            if p["id"] == plan_id:
                return validate_plan(p)
        if plan_id in self._saved:
            return dict(self._saved[plan_id])
        raise ValueError(f"Unknown workout plan id {plan_id!r}")

    def save_plan(self, data: Any) -> Dict[str, Any]:
        p = validate_plan(data)
        p.pop("builtin", None)
        self._saved[p["id"]] = p
        _write_json_atomic(self._plans_file, list(self._saved.values()))
        return p

    def delete_plan(self, plan_id: str) -> bool:
        if plan_id not in self._saved:
            return False
        del self._saved[plan_id]
        _write_json_atomic(self._plans_file, list(self._saved.values()))
        return True

    # ---------------- import / export ----------------
    def export_plans(self, plan_id: Optional[str] = None, include_presets: bool = False) -> Dict[str, Any]:
        """Return canonical portable JSON envelope of plans (always editable non-builtin copies)."""
        plans: List[Dict[str, Any]] = []
        if plan_id is not None:
            pid = str(plan_id).strip()
            if not pid:
                raise ValueError("Empty plan id.")
            plans.append(validate_plan(self.find_plan(pid)))
        else:
            if include_presets:
                for bp in STARTER_PLANS:
                    plans.append(validate_plan(bp))
            for p in self._saved.values():
                plans.append(validate_plan(p))
        for p in plans:
            p.pop("builtin", None)
        return {"format": IMPORT_EXPORT_FORMAT, "version": IMPORT_EXPORT_VERSION, "plans": plans}

    def validate_import_plans(self, raw_data: Any) -> List[Dict[str, Any]]:
        """Validate and normalize an import payload without mutating any state or writing files."""
        payload = raw_data
        for _ in range(3):
            if isinstance(payload, dict) and "plans" not in payload and "exercises" not in payload:
                inner = None
                for k in ("data", "plan"):
                    if isinstance(payload.get(k), (dict, list)):
                        inner = payload[k]
                        break
                if inner is None:
                    break
                payload = inner
            else:
                break

        if isinstance(payload, dict):
            if "plans" in payload:
                fmt = payload.get("format")
                if fmt is not None and fmt != IMPORT_EXPORT_FORMAT:
                    raise ValueError(f"Unsupported import format {fmt!r} (expected {IMPORT_EXPORT_FORMAT!r}).")
                ver = payload.get("version", IMPORT_EXPORT_VERSION)
                if ver != IMPORT_EXPORT_VERSION:
                    raise ValueError(f"Unsupported import version {ver!r} (expected {IMPORT_EXPORT_VERSION}).")
                raw_list = payload["plans"]
            elif "exercises" in payload:
                raw_list = [payload]
            else:
                raise ValueError('Import JSON must contain "plans", be a list of plans, or be a single plan with "exercises".')
        elif isinstance(payload, list):
            raw_list = payload
        else:
            raise ValueError("Import payload must be a JSON object or array.")

        if not isinstance(raw_list, list) or len(raw_list) > MAX_IMPORT_PLANS:
            raise ValueError(f"Import plans must be a list of 0–{MAX_IMPORT_PLANS} items.")

        # Validate ALL plans before touching any state (atomic all-or-nothing on validation error)
        validated: List[Dict[str, Any]] = []
        for i, item in enumerate(raw_list):
            if not isinstance(item, dict):
                raise ValueError(f"plans[{i}] must be an object.")
            try:
                p = validate_plan(item)
            except ValueError as e:
                raise ValueError(f"plans[{i}]: {e}") from None
            p.pop("builtin", None)
            validated.append(p)
        return validated

    def import_plans(self, raw_data: Any, on_conflict: str = "rename") -> Dict[str, Any]:
        """Validate and import workout plans atomically.

        Accepts an export envelope ({"format": "innodigym-workouts", "plans": [...]}), a bare list of
        plans, a single plan object ({"name": ..., "exercises": [...]}), or a wrapper ({"data": ...}).
        on_conflict: 'rename' (default, never overwrites), 'skip', or 'overwrite' (by plan id).
        """
        on_conflict = str(on_conflict or "rename").lower()
        if on_conflict not in IMPORT_CONFLICT_MODES:
            raise ValueError(f"on_conflict must be one of {', '.join(IMPORT_CONFLICT_MODES)}")

        validated = self.validate_import_plans(raw_data)

        assigned = set(self._saved.keys()) | {bp["id"] for bp in STARTER_PLANS}
        items_out: List[Dict[str, str]] = []
        plan_ids: List[str] = []
        imported = renamed = overwritten = skipped = 0

        for p in validated:
            pid = p["id"]
            taken = pid in assigned
            if taken and on_conflict == "skip" and pid not in BUILTIN_ID_SET:
                skipped += 1
                items_out.append({"id": pid, "name": p["name"], "status": "skipped"})
                continue
            if taken and (on_conflict == "rename" or pid in BUILTIN_ID_SET):
                new_id = uuid.uuid4().hex[:10]
                while new_id in assigned:
                    new_id = uuid.uuid4().hex[:10]
                p["id"] = new_id
                self._saved[new_id] = p
                assigned.add(new_id)
                renamed += 1
                plan_ids.append(new_id)
                items_out.append({"id": new_id, "name": p["name"], "status": "renamed"})
            elif taken:  # on_conflict == 'overwrite' on a saved id
                self._saved[pid] = p
                overwritten += 1
                plan_ids.append(pid)
                items_out.append({"id": pid, "name": p["name"], "status": "overwritten"})
            else:
                self._saved[pid] = p
                assigned.add(pid)
                imported += 1
                plan_ids.append(pid)
                items_out.append({"id": pid, "name": p["name"], "status": "imported"})

        if imported + renamed + overwritten > 0:
            _write_json_atomic(self._plans_file, list(self._saved.values()))
            self._notify()

        return {
            "imported": imported,
            "renamed": renamed,
            "overwritten": overwritten,
            "skipped": skipped,
            "plan_ids": plan_ids,
            "items": items_out,
        }

    # ---------------- helpers ----------------
    def _current_ex_set(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if not self.plan or self.ex_idx >= len(self.plan["exercises"]):
            return None, None
        ex = self.plan["exercises"][self.ex_idx]
        if self.set_idx >= len(ex["sets"]):
            return None, None
        return ex, ex["sets"][self.set_idx]

    def _flat_set_number(self) -> int:
        if not self.plan:
            return 0
        prior = sum(len(ex["sets"]) for ex in self.plan["exercises"][: self.ex_idx])
        return prior + self.set_idx + 1

    def _total_planned_sets(self) -> int:
        return sum(len(ex["sets"]) for ex in self.plan["exercises"]) if self.plan else 0

    def _reps_deltas(self) -> Tuple[int, int]:
        rl = int(self._last_tel.get("reps_l") or 0)
        rr = int(self._last_tel.get("reps_r") or 0)
        dl = max(0, rl - (self._start_reps_l if self._start_reps_l is not None else rl))
        dr = max(0, rr - (self._start_reps_r if self._start_reps_r is not None else rr))
        return dl, dr

    def _reps_done(self) -> int:
        ex, _ = self._current_ex_set()
        source = (ex or {}).get("rep_source", "max")
        dl, dr = self._reps_deltas()
        if source == "left":
            return dl
        if source == "right":
            return dr
        if source == "min":
            return min(dl, dr)
        return max(dl, dr)

    def _notify(self) -> None:
        with suppress(Exception):
            self._on_change()

    # ---------------- lifecycle / transitions ----------------
    async def start(self, plan_input: Any, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self.phase in ("ready", "active", "rest"):
            raise RuntimeError("A workout is already running — stop it before starting another.")
        if not self._is_connected():
            raise RuntimeError("Connect to the gym before starting a workout.")

        if isinstance(plan_input, str):
            plan = self.find_plan(plan_input)
        else:
            plan = validate_plan(plan_input)

        cfg = {"auto_set_weight": True, "auto_unload_on_target": False}
        if config:
            for k in cfg:
                if k in config:
                    if not isinstance(config[k], bool):
                        raise ValueError(f"{k} must be a boolean")
                    cfg[k] = config[k]

        self.plan = plan
        self.config = cfg
        self.phase = "ready"
        self.paused = False
        self.ex_idx = 0
        self.set_idx = 0
        self.results = []
        self._start_reps_l = None
        self._start_reps_r = None
        self._carry_baseline_l = None
        self._carry_baseline_r = None
        self._unload_since = None
        self._target_reached = False
        self._target_hit_mono = 0.0
        self._auto_unload_sent = False
        self._peak_l = self._peak_r = 0.0
        self._weight_applied = False
        self._last_weight_attempt = 0.0
        self._session_start_wall = self._wall()
        self._session_start_mono = self._mono()
        self._session_end_mono = None
        self._session_id = uuid.uuid4().hex[:12]

        ex, s = self._current_ex_set()
        self.message = f"Ready: {ex['name']} Set 1 — {s['weight_kg']:g} kg/cable, {s['reps']} reps. Press handle to start."
        await self._apply_target(force=True)
        self._notify()
        return self.snapshot()

    def _reset_idle(self, msg: str = "") -> None:
        self.phase = "idle"
        self.paused = False
        self.plan = None
        self.results = []
        self.ex_idx = self.set_idx = 0
        self.message = msg
        self._weight_applied = False
        self._target_reached = False
        self._session_start_mono = 0.0
        self._session_end_mono = None
        self._unload_since = None
        self._carry_baseline_l = None
        self._carry_baseline_r = None

    async def _enter_active(self, now: float) -> None:
        ex, s = self._current_ex_set()
        if ex is None or s is None:
            self._finish_session("completed")
            return
        self.phase = "active"
        self._active_started_mono = now
        # Baseline carries over from end of previous set (or session start) so reps pulled during
        # rest / ready are counted toward this set instead of being silently erased.
        if self._carry_baseline_l is not None and self._carry_baseline_r is not None:
            self._start_reps_l = self._carry_baseline_l
            self._start_reps_r = self._carry_baseline_r
        else:
            self._start_reps_l = int(self._last_tel.get("reps_l") or 0)
            self._start_reps_r = int(self._last_tel.get("reps_r") or 0)
        self._unload_since = None
        self._target_reached = False
        self._target_hit_mono = 0.0
        self._auto_unload_sent = False
        self._peak_l = float(self._last_tel.get("force_kg_l") or 0.0)
        self._peak_r = float(self._last_tel.get("force_kg_r") or 0.0)
        self.message = f"Set {self._flat_set_number()}: {ex['name']} — {s['weight_kg']:g} kg × {s['reps']} reps. Go!"
        self._notify()

    async def _apply_target(self, force: bool = False) -> None:
        if not self.config.get("auto_set_weight"):
            return
        if self._last_loaded:
            # Never try to change weight while resistance is loaded.
            return
        if not self._is_connected():
            return
        now = self._mono()
        if not force and (now - self._last_weight_attempt) < 1.2:
            return
        self._last_weight_attempt = now
        ex, s = self._current_ex_set()
        if ex is None or s is None:
            return
        try:
            await self._apply_weight_cb(float(s["weight_kg"]), ex["mode"])
            self._weight_applied = True
        except Exception as err:  # bridge returns ValueError/PermissionError/RuntimeError — show on workout card
            self._weight_applied = False
            self.message = f"Weight set pending ({ex['name']} {s['weight_kg']:g} kg {ex['mode']}): {err}"

    def _advance_pointer(self) -> bool:
        """Advance to next set; returns True if another set exists, False if workout complete."""
        if not self.plan:
            return False
        self.set_idx += 1
        while self.ex_idx < len(self.plan["exercises"]) and self.set_idx >= len(self.plan["exercises"][self.ex_idx]["sets"]):
            self.ex_idx += 1
            self.set_idx = 0
        return self.ex_idx < len(self.plan["exercises"])

    def _save_history(self, status: str) -> None:
        ended_wall = self._wall()
        total_reps = sum(int(r.get("reps_done") or 0) for r in self.results)
        per_ex: Dict[str, Dict[str, Any]] = {}
        for r in self.results:
            d = per_ex.setdefault(r["exercise"], {"sets": 0, "reps": 0, "weight_kg": r["weight_kg"]})
            d["sets"] += 1
            d["reps"] += int(r.get("reps_done") or 0)
        entry = {
            "id": self._session_id or uuid.uuid4().hex[:12],
            "plan_id": (self.plan or {}).get("id"),
            "plan_name": (self.plan or {}).get("name") or "Workout",
            "status": status,
            "started_wall": self._session_start_wall,
            "ended_wall": ended_wall,
            "duration_s": round(max(0.0, self._mono() - self._session_start_mono), 1),
            "sets_completed": len(self.results),
            "total_reps": total_reps,
            "per_exercise": per_ex,
            "sets": self.results,
        }
        hist = _read_json(self._history_file, [])
        if not isinstance(hist, list):
            hist = []
        # Avoid duplicate saves if called twice for same session id:
        hist = [h for h in hist if h.get("id") != entry["id"]]
        hist.append(entry)
        hist = hist[-MAX_HISTORY:]
        _write_json_atomic(self._history_file, hist)

    def _finish_session(self, status: str) -> None:
        if self.results or status == "completed":
            self._save_history(status)
        self.phase = "completed" if status == "completed" else "idle"
        self.paused = False
        self._session_end_mono = self._mono()
        self.message = f"Workout complete! {len(self.results)} sets logged."
        if status != "completed":
            self.plan = None
            self.results = []

    async def _complete_set(self, reason: str) -> None:
        ex, s = self._current_ex_set()
        if ex is None or s is None:
            return
        now = self._mono()
        dl, dr = self._reps_deltas()
        reps_done = self._reps_done()
        self.results.append({
            "exercise": ex["name"],
            "set_number": self.set_idx + 1,
            "mode": ex["mode"],
            "weight_kg": s["weight_kg"],
            "target_reps": s["reps"],
            "reps_done": reps_done,
            "reps_l": dl,
            "reps_r": dr,
            "target_met": reps_done >= int(s["reps"]),
            "peak_force_kg_l": round(self._peak_l, 1),
            "peak_force_kg_r": round(self._peak_r, 1),
            "duration_s": round(max(0.0, now - self._active_started_mono), 1),
            "reason": reason,
            # Diagnostics to distinguish app filtering vs machine counter misses:
            "start_counter_l": self._start_reps_l,
            "start_counter_r": self._start_reps_r,
            "end_counter_l": int(self._last_tel.get("reps_l") or 0),
            "end_counter_r": int(self._last_tel.get("reps_r") or 0),
            "unload_held_s": round(max(0.0, now - self._unload_since), 2) if self._unload_since is not None else 0.0,
            "ended_wall": round(self._wall(), 2),
        })
        # Next set's baseline starts where this set ended — nothing pulled between sets is lost.
        self._carry_baseline_l = int(self._last_tel.get("reps_l") or 0)
        self._carry_baseline_r = int(self._last_tel.get("reps_r") or 0)
        self._unload_since = None
        self._weight_applied = False
        self._target_reached = False

        if not self._advance_pointer():
            self._finish_session("completed")
            self._notify()
            return

        rest_s = int(s.get("rest_s") or ex.get("rest_s") or 0)
        self.phase = "rest"
        self._rest_total_s = rest_s
        self._rest_deadline = now + rest_s
        nex, ns = self._current_ex_set()
        self.message = f"Set logged ({reps_done} reps). Rest {rest_s}s → next: {nex['name']} {ns['weight_kg']:g} kg × {ns['reps']}."
        # Machine just unloaded — apply next target weight now (retries on ticks if state lags):
        await self._apply_target(force=True)
        self._notify()

    # ---------------- tick (called from bridge poll loop & button events) ----------------
    async def on_tick(self, tel: Dict[str, Any], loaded: bool) -> None:
        async with self._tick_lock:
            tel = tel or {}
            now = self._mono()
            self._last_tel = tel
            self._last_loaded = bool(loaded)

            if self.phase in ("idle", "completed") or self.paused:
                return

            # Capture session baseline on first tick of set 1 before any load edge:
            if (
                self.phase == "ready"
                and self._carry_baseline_l is None
                and self._carry_baseline_r is None
                and not self.results
            ):
                self._carry_baseline_l = int(self._last_tel.get("reps_l") or 0)
                self._carry_baseline_r = int(self._last_tel.get("reps_r") or 0)

            if self.phase == "active":
                fl = self._last_tel.get("force_kg_l")
                fr = self._last_tel.get("force_kg_r")
                if isinstance(fl, (int, float)):
                    self._peak_l = max(self._peak_l, float(fl))
                if isinstance(fr, (int, float)):
                    self._peak_r = max(self._peak_r, float(fr))

                _, s = self._current_ex_set()
                if s is not None and self._reps_done() >= int(s["reps"]) and not self._target_reached:
                    self._target_reached = True
                    self._target_hit_mono = now
                    self.message = f"Target reps reached ({self._reps_done()}/{s['reps']})! Release handle or press Finish Set."

                if (
                    self.config.get("auto_unload_on_target")
                    and self._target_reached
                    and not self._auto_unload_sent
                    and now - self._target_hit_mono >= 1.5
                ):
                    self._auto_unload_sent = True
                    with suppress(Exception):
                        await self._unload_cb()
                    if self.phase == "active":
                        await self._complete_set("auto_unload")
                    return

                # Handle released / machine unloaded: require continuous unload debounce so momentary
                # slack between reps never ends a set, and never consume sets with 0 reps (<5s touches):
                if self._last_loaded:
                    self._unload_since = None
                else:
                    if self._unload_since is None:
                        self._unload_since = now
                    if (now - self._unload_since) >= RELEASE_DEBOUNCE_S:
                        dur = max(0.0, now - self._active_started_mono)
                        if self._reps_done() == 0 and dur < MIN_SET_DURATION_S:
                            self.phase = "ready"
                            self._unload_since = None
                            self.message = "Released before reps — same set is still ready. Press handle to begin."
                            self._notify()
                            return
                        await self._complete_set("released")
                        return

            elif self.phase == "ready":
                if not self._weight_applied:
                    await self._apply_target()
                if self._last_loaded:
                    await self._enter_active(now)

            elif self.phase == "rest":
                if not self._weight_applied:
                    await self._apply_target()
                if self._last_loaded:
                    # Handle loaded during rest = starting next set early: end rest now and count
                    # every rep since the previous set ended (carry-over baseline).
                    await self._enter_active(now)
                    return
                if now >= self._rest_deadline:
                    self.phase = "ready"
                    nex, ns = self._current_ex_set()
                    if nex and ns:
                        self.message = f"Rest over — ready for {nex['name']} ({ns['weight_kg']:g} kg × {ns['reps']}). Press handle to start."
                    self._notify()

    # ---------------- user actions ----------------
    async def action(self, cmd: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        cmd = str(cmd or "").strip().lower()
        now = self._mono()

        if cmd == "pause":
            if self.phase in ("ready", "active", "rest") and not self.paused:
                self.paused = True
                if self.phase == "rest":
                    self._pause_rest_remaining = max(0.0, self._rest_deadline - now)
                self.message = "Workout paused."
        elif cmd == "resume":
            if self.paused:
                self.paused = False
                self._unload_since = None
                if self.phase == "rest":
                    self._rest_deadline = now + self._pause_rest_remaining
                self.message = "Workout resumed."
        elif cmd in ("skip_rest", "next"):
            if self.phase == "rest" and not self.paused:
                self.phase = "ready"
                nex, ns = self._current_ex_set()
                self.message = f"Skipped rest — ready for {nex['name']} {ns['weight_kg']:g} kg × {ns['reps']}." if nex and ns else "Ready."
                await self._apply_target(force=True)
        elif cmd == "begin_set":
            if self.phase in ("ready", "rest") and not self.paused:
                await self._enter_active(now)
        elif cmd == "finish_set":
            # Safe direction only: finishing while paused still unloads tension and ends the set.
            if self.phase == "active":
                with suppress(Exception):
                    await self._unload_cb()
                self._last_loaded = False
                self.paused = False
                await self._complete_set("finish_set")
        elif cmd == "skip_set":
            if self.phase in ("ready", "rest") and not self.paused:
                self._carry_baseline_l = int(self._last_tel.get("reps_l") or 0)
                self._carry_baseline_r = int(self._last_tel.get("reps_r") or 0)
                self._unload_since = None
                if not self._advance_pointer():
                    self._finish_session("completed")
                else:
                    self.phase = "ready"
                    self._weight_applied = False
                    self.message = "Skipped set — ready for next target."
                    await self._apply_target(force=True)
        elif cmd == "skip_exercise":
            if self.phase in ("ready", "active", "rest"):
                self._carry_baseline_l = int(self._last_tel.get("reps_l") or 0)
                self._carry_baseline_r = int(self._last_tel.get("reps_r") or 0)
                self._unload_since = None
                if self._last_loaded:
                    with suppress(Exception):
                        await self._unload_cb()
                    self._last_loaded = False
                if self.plan:
                    self.ex_idx += 1
                    self.set_idx = 0
                    if self.ex_idx >= len(self.plan["exercises"]):
                        self._finish_session("completed")
                    else:
                        self.phase = "ready"
                        self._weight_applied = False
                        self.message = "Skipped exercise — ready for next exercise."
                        await self._apply_target(force=True)
        elif cmd == "stop":
            if self.phase != "idle":
                if self._last_loaded:
                    with suppress(Exception):
                        await self._unload_cb()
                    self._last_loaded = False
                if self.results:
                    self._save_history("stopped")
                self.phase = "idle"
                self.paused = False
                self.plan = None
                self.results = []
                self.message = "Workout stopped (Unload sent if loaded; partial sets saved)."
        elif cmd == "dismiss":
            if self.phase == "completed":
                self._reset_idle("")
        else:
            raise ValueError(
                f"Unknown workout action {cmd!r}. Allowed: pause, resume, skip_rest, begin_set, finish_set, skip_set, skip_exercise, stop, dismiss."
            )

        self._notify()
        return self.snapshot()

    # ---------------- snapshot for API/SSE/UI ----------------
    def snapshot(self) -> Dict[str, Any]:
        now = self._mono()
        ex, s = self._current_ex_set()
        ex_count = len(ex["sets"]) if ex else 0
        rest_remaining = max(0.0, self._rest_deadline - now) if self.phase == "rest" and not self.paused else (
            self._pause_rest_remaining if self.phase == "rest" and self.paused else 0.0
        )
        rest_total = self._rest_total_s or 0
        total_sets = self._total_planned_sets()
        done_sets_count = len(self.results)
        return {
            "running": self.phase in ("ready", "active", "rest"),
            "phase": self.phase,
            "paused": self.paused,
            "plan_id": (self.plan or {}).get("id"),
            "plan_name": (self.plan or {}).get("name") or "",
            "exercise_index": self.ex_idx,
            "exercise_name": ex["name"] if ex else "",
            "image": ex.get("image") if ex else None,
            "image_mirror": bool(ex.get("image_mirror", False)) if ex else False,
            "mode": ex["mode"] if ex else None,
            "set_in_exercise": (self.set_idx + 1) if ex else 0,
            "exercise_set_count": ex_count,
            "flat_set_number": self._flat_set_number() if ex else 0,
            "total_sets": total_sets,
            "sets_done_count": done_sets_count,
            "target_weight_kg": s["weight_kg"] if s else None,
            "target_reps": s["reps"] if s else None,
            "rep_source": ex.get("rep_source", "max") if ex else "max",
            "reps_done": self._reps_done() if self.phase == "active" and ex else 0,
            "reps_l": self._reps_deltas()[0] if self.phase == "active" and ex else 0,
            "reps_r": self._reps_deltas()[1] if self.phase == "active" and ex else 0,
            "target_reached": self._target_reached if self.phase == "active" else False,
            "peak_force_l": round(self._peak_l, 1) if self.phase == "active" else 0.0,
            "peak_force_r": round(self._peak_r, 1) if self.phase == "active" else 0.0,
            "rest_remaining_s": round(rest_remaining, 1),
            "rest_total_s": rest_total,
            "auto_set_weight": self.config.get("auto_set_weight", True),
            "auto_unload_on_target": self.config.get("auto_unload_on_target", False),
            "message": self.message,
            "results": self.results,
            "plan": self.plan,
            "elapsed_s": round(max(0.0, (self._session_end_mono if self._session_end_mono is not None else now) - self._session_start_mono), 0) if self._session_start_mono else 0,
        }
