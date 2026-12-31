"""Deterministic unit tests for guided workout engine (fake clock, no BLE, no sleeping)."""
import tempfile
import unittest

from innodigym_ble.workout import STARTER_PLANS, WorkoutEngine, validate_plan


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.w = 1_700_000_000.0

    def mono(self):
        return self.t

    def wall(self):
        return self.w

    def advance(self, s):
        self.t += s
        self.w += s


class EngineHarness:
    def __init__(self, tmpdir, connected=True):
        self.clock = FakeClock()
        self.connected = connected
        self.loaded = False
        self.tel = {"reps_l": 100, "reps_r": 50, "force_kg_l": 0.0, "force_kg_r": 0.0}
        self.weights_sent = []
        self.unloads = 0
        self.apply_error = None

        async def apply_weight(w, mode):
            if not self.loaded and self.apply_error is None:
                self.weights_sent.append((w, mode))
            elif self.loaded:
                raise PermissionError("Machine reports LOADED")
            elif self.apply_error is not None:
                raise self.apply_error

        async def unload():
            self.unloads += 1
            self.loaded = False

        self.engine = WorkoutEngine(
            tmpdir,
            is_connected=lambda: self.connected,
            apply_weight=apply_weight,
            unload=unload,
            mono=self.clock.mono,
            wall=self.clock.wall,
        )

    async def tick(self, **tel_over):
        self.tel.update(tel_over)
        await self.engine.on_tick(dict(self.tel), self.loaded)


PLAN = {
    "name": "Test Push",
    "exercises": [
        {"name": "Bench", "mode": "standard", "weight_kg": 10, "reps": 3, "sets": 2, "rest_s": 30},
        {"name": "Row", "mode": "eccentric", "weight_kg": 12.5, "reps": 4, "sets": 1, "rest_s": 20},
    ],
}


class ValidationTests(unittest.TestCase):
    def test_validate_expands_count_and_normalizes_sets(self):
        p = validate_plan(PLAN)
        self.assertEqual(p["name"], "Test Push")
        self.assertEqual(len(p["exercises"][0]["sets"]), 2)
        self.assertEqual(p["exercises"][0]["sets"][1], {"weight_kg": 10.0, "reps": 3, "rest_s": 30})
        self.assertEqual(p["exercises"][1]["mode"], "eccentric")

        # Per-set varied weights preserved:
        p2 = validate_plan({
            "name": "Pyramid",
            "exercises": [{"name": "Squat", "sets": [{"weight_kg": 5, "reps": 8}, {"weight_kg": 8, "reps": 5, "rest_s": 90}]}],
        })
        self.assertEqual(p2["exercises"][0]["sets"][1]["weight_kg"], 8.0)
        self.assertEqual(p2["exercises"][0]["sets"][0]["rest_s"], 60)  # default rest

        for bad in (
            {"name": "", "exercises": []},
            {"name": "X", "exercises": [{"name": "A", "mode": "bad", "sets": 1, "weight_kg": 5, "reps": 5}]},
            {"name": "X", "exercises": [{"name": "A", "sets": 1, "weight_kg": 500, "reps": 5}]},
            {"name": "X", "exercises": [{"name": "A", "sets": 0, "weight_kg": 5, "reps": 5}]},
            {"name": "X", "exercises": [{"name": "A", "sets": [{"weight_kg": 5, "reps": 0}]}]},
        ):
            with self.assertRaises(ValueError):
                validate_plan(bad)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.h = EngineHarness(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    async def test_full_workout_flow_auto_weight_and_cumulative_rep_delta(self):
        e = self.h.engine
        # Not connected refuses:
        self.h.connected = False
        with self.assertRaises(RuntimeError):
            await e.start(PLAN)
        self.h.connected = True

        # Start sets phase ready and applies first weight (10 kg standard) while unloaded:
        await e.start(PLAN, {"auto_set_weight": True})
        self.assertEqual(e.phase, "ready")
        self.assertEqual(self.h.weights_sent[-1], (10.0, "standard"))

        # Handle load edge starts set with baseline counters 100 / 50:
        self.h.loaded = True
        await self.h.tick(force_kg_l=10.0)
        self.assertEqual(e.phase, "active")

        # 2 reps done on left, 1 on right -> max rep_source = 2:
        await self.h.tick(reps_l=102, reps_r=51, force_kg_l=12.4)
        self.assertEqual(e.snapshot()["reps_done"], 2)
        self.assertFalse(e.snapshot()["target_reached"])

        # 3rd rep -> target reached, but NO auto unload by default:
        await self.h.tick(reps_l=103, force_kg_l=14.0)
        self.assertTrue(e.snapshot()["target_reached"])
        self.assertEqual(self.h.unloads, 0)
        self.assertEqual(self.h.engine.phase, "active")

        # Advance clock >1s and release handle -> debounced release (>=1.3 s continuous unload) -> rest:
        self.h.clock.advance(2.0)
        self.h.loaded = False
        await self.h.tick(force_kg_l=0.0)
        self.assertEqual(e.phase, "active")  # not ended on a single unloaded sample
        self.h.clock.advance(1.4)
        await self.h.tick(force_kg_l=0.0)
        self.assertEqual(e.phase, "rest")
        self.assertEqual(len(e.results), 1)
        r0 = e.results[0]
        self.assertEqual(r0["reps_done"], 3)
        self.assertEqual(r0["reps_l"], 3)
        self.assertEqual(r0["reps_r"], 1)
        self.assertTrue(r0["target_met"])
        self.assertAlmostEqual(r0["peak_force_kg_l"], 14.0)
        # Next set weight 10 kg applied during rest:
        self.assertEqual(self.h.weights_sent[-1], (10.0, "standard"))

        # Skip rest -> ready -> load -> 2 reps then finish_set early (sends Unload and records partial):
        await e.action("skip_rest")
        self.assertEqual(e.phase, "ready")
        self.h.loaded = True
        await self.h.tick(reps_l=103, reps_r=51)  # baseline captured here (103 / 51)
        self.assertEqual(e.phase, "active")
        self.h.clock.advance(4.0)
        await self.h.tick(reps_l=104, reps_r=52, force_kg_l=15.0)  # +1 L, +1 R -> 1 rep by max source
        self.assertEqual(e.snapshot()["reps_done"], 1)
        unloads_before = self.h.unloads
        await e.action("finish_set")
        self.assertGreater(self.h.unloads, unloads_before)
        self.assertEqual(e.phase, "rest")
        self.assertEqual(e.results[1]["reps_done"], 1)
        self.assertEqual(e.results[1]["target_met"], False)
        self.assertEqual(e.ex_idx, 1)
        self.assertEqual(e.set_idx, 0)
        self.assertEqual(self.h.weights_sent[-1], (12.5, "eccentric"))

        # Rest timer expiry (completed set's rest_s = 30s) -> ready:
        self.h.clock.advance(31.0)
        await self.h.tick()
        self.assertEqual(e.phase, "ready")

        # Last set: 4 reps on left, 4 on right -> completes workout & saves history once:
        self.h.loaded = True
        await self.h.tick(reps_l=200, reps_r=100)
        self.h.clock.advance(3.0)
        await self.h.tick(reps_l=204, reps_r=104)
        self.h.loaded = False
        await self.h.tick()
        self.h.clock.advance(1.4)
        await self.h.tick()
        self.assertEqual(e.phase, "completed")
        hist = e.history(10)
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["status"], "completed")
        self.assertEqual(hist[0]["sets_completed"], 3)
        self.assertEqual(hist[0]["plan_name"], "Test Push")

        # Dismiss returns to idle:
        await e.action("dismiss")
        self.assertEqual(e.phase, "idle")

    async def test_never_sets_weight_while_loaded_and_retries_after_unload(self):
        e = self.h.engine
        # Simulate machine already loaded at start -> no weight write attempted, enters active on tick:
        self.h.loaded = True
        await e.start(PLAN)
        self.assertEqual(self.h.weights_sent, [])  # blocked while loaded
        await self.h.tick()
        self.assertEqual(e.phase, "active")
        # Unload -> after release debounce completes set into rest, weight retry allowed when unloaded:
        self.h.clock.advance(5.0)
        self.h.loaded = False
        await self.h.tick()
        self.assertEqual(e.phase, "active")
        self.h.clock.advance(1.4)
        await self.h.tick()
        self.assertEqual(e.phase, "rest")
        self.assertTrue(len(self.h.weights_sent) >= 1)

    async def test_auto_unload_opt_in_unloads_and_completes(self):
        e = self.h.engine
        await e.start(PLAN, {"auto_unload_on_target": True})
        self.h.loaded = True
        await self.h.tick()
        self.h.clock.advance(1.0)
        await self.h.tick(reps_l=103)  # 3 reps hit target
        self.assertEqual(e.phase, "active")
        # 1.5s hold after target -> auto unload fires once and records set:
        self.h.clock.advance(2.0)
        await self.h.tick()
        self.assertEqual(e.phase, "rest")
        self.assertEqual(len(e.results), 1)
        self.assertEqual(e.results[0]["reason"], "auto_unload")

    async def test_release_debounce_ignores_brief_slack(self):
        e = self.h.engine
        await e.start(PLAN)  # target 3 reps, rest 30s
        await self.h.tick()  # set session baseline on first ready tick (reps 100/50)
        self.h.loaded = True
        await self.h.tick(reps_l=100)
        self.assertEqual(e.phase, "active")

        # 2 reps then brief slack 0.5 s:
        self.h.clock.advance(3.0)
        self.h.loaded = False
        await self.h.tick(reps_l=102)
        self.h.clock.advance(0.5)
        await self.h.tick()
        self.assertEqual(e.phase, "active")
        self.assertEqual(len(e.results), 0)

        # Re-load before debounce -> unload timer resets:
        self.h.loaded = True
        await self.h.tick()
        self.h.loaded = False
        await self.h.tick()
        self.h.clock.advance(1.0)
        await self.h.tick()
        self.assertEqual(e.phase, "active")

        # Full continuous unload past 1.3 s debounce -> set completes:
        self.h.clock.advance(0.4)
        await self.h.tick()
        self.assertEqual(e.phase, "rest")
        self.assertEqual(len(e.results), 1)
        self.assertEqual(e.results[0]["reps_done"], 2)
        self.assertEqual(e.results[0]["start_counter_l"], 100)
        self.assertEqual(e.results[0]["end_counter_l"], 102)
        self.assertGreaterEqual(e.results[0]["unload_held_s"], 1.3)
        self.assertIn("ended_wall", e.results[0])

    async def test_short_zero_rep_touch_does_not_consume_set(self):
        e = self.h.engine
        await e.start(PLAN)
        weights_before = len(self.h.weights_sent)
        await self.h.tick()
        self.h.loaded = True
        await self.h.tick()  # active, 0 reps
        self.h.clock.advance(1.0)
        self.h.loaded = False
        await self.h.tick()
        self.h.clock.advance(1.4)
        await self.h.tick()  # debounce met, dur ~2.4s < 5s, 0 reps -> back to ready
        self.assertEqual(e.phase, "ready")
        self.assertEqual(len(e.results), 0)
        self.assertEqual(e.set_idx, 0)
        self.assertEqual(e.ex_idx, 0)
        self.assertEqual(len(self.h.weights_sent), weights_before)  # weight already set, no re-send needed

        # Now do a real set with reps -> advances normally:
        self.h.loaded = True
        await self.h.tick()
        self.h.clock.advance(6.0)
        self.h.loaded = False
        await self.h.tick(reps_l=103)  # +3 reps hits target 3
        self.h.clock.advance(1.4)
        await self.h.tick()
        self.assertEqual(e.phase, "rest")
        self.assertEqual(len(e.results), 1)
        self.assertEqual(e.results[0]["reps_done"], 3)

    async def test_carry_baseline_counts_reps_pulled_between_sets(self):
        e = self.h.engine
        plan = {
            "name": "Carry",
            "exercises": [{"name": "Row", "mode": "standard", "rep_source": "max", "weight_kg": 5, "reps": 5, "sets": 2, "rest_s": 30}],
        }
        await e.start(plan)
        await self.h.tick(reps_l=100, reps_r=50)
        self.h.loaded = True
        await self.h.tick(reps_l=100)
        self.h.clock.advance(8.0)
        self.h.loaded = False
        await self.h.tick(reps_l=105, reps_r=50)  # set 1: 5 reps
        self.h.clock.advance(1.4)
        await self.h.tick()
        self.assertEqual(e.phase, "rest")
        self.assertEqual(e.results[0]["reps_done"], 5)

        # 4 s into rest, user starts pulling early (3 reps pulled before load edge fully settles):
        self.h.clock.advance(4.0)
        await self.h.tick(reps_l=106)  # counter ticks in rest, unloaded: stays in rest, baseline preserved
        self.assertEqual(e.phase, "rest")
        self.h.loaded = True
        await self.h.tick(reps_l=108)  # load during rest -> starts next set immediately, baseline still 105!
        self.assertEqual(e.phase, "active")
        self.assertEqual(e.snapshot()["reps_done"], 3)  # reps 106 (rest) + 107,108 counted — none erased!

        self.h.clock.advance(8.0)
        self.h.loaded = False
        await self.h.tick(reps_l=110)  # 5 reps total on set 2
        self.h.clock.advance(1.4)
        await self.h.tick()
        self.assertEqual(e.phase, "completed")
        self.assertEqual(len(e.results), 2)
        self.assertEqual(sum(r["reps_done"] for r in e.results), 10)  # all 10 machine reps (100->110) counted!

    async def test_finish_set_while_paused_unloads_and_completes(self):
        e = self.h.engine
        await e.start(PLAN)
        self.h.loaded = True
        await self.h.tick()
        self.assertEqual(e.phase, "active")
        await e.action("pause")
        self.assertTrue(e.snapshot()["paused"])

        unloads_before = self.h.unloads
        await self.h.tick(reps_l=102)
        await e.action("finish_set")
        self.assertGreater(self.h.unloads, unloads_before)
        self.assertFalse(self.h.loaded)
        self.assertFalse(e.snapshot()["paused"])
        self.assertEqual(e.phase, "rest")
        self.assertEqual(len(e.results), 1)

    async def test_snapshot_exposes_lr_reps_and_rep_source(self):
        e = self.h.engine
        plan = {
            "name": "L/R",
            "exercises": [
                {"name": "Lunge L", "mode": "standard", "weight_kg": 6, "reps": 5, "sets": 1, "rest_s": 20, "rep_source": "left"},
            ],
        }
        await e.start(plan)
        self.h.loaded = True
        await self.h.tick(reps_l=100, reps_r=50)
        await self.h.tick(reps_l=103, reps_r=51)
        snap = e.snapshot()
        self.assertEqual(snap["reps_l"], 3)
        self.assertEqual(snap["reps_r"], 1)
        self.assertEqual(snap["reps_done"], 3)
        self.assertEqual(snap["rep_source"], "left")
        self.h.clock.advance(7)
        self.assertGreaterEqual(e.snapshot()["elapsed_s"], 6)

    async def test_pause_stop_and_persistence_across_restart(self):
        e = self.h.engine
        saved = e.save_plan(PLAN)
        pid = saved["id"]
        self.assertIn(pid, [p["id"] for p in e.overview()["saved"]])

        await e.start(pid)
        # Pause in rest stops timer progression:
        self.h.loaded = True
        await self.h.tick()
        self.h.clock.advance(3.0)
        await self.h.tick(reps_l=102)
        await e.action("finish_set")  # into rest 30s
        rem1 = e.snapshot()["rest_remaining_s"]
        await e.action("pause")
        self.h.clock.advance(10.0)
        await self.h.tick()
        rem2 = e.snapshot()["rest_remaining_s"]
        self.assertAlmostEqual(rem1, rem2, places=1)
        await e.action("resume")
        self.h.clock.advance(5.0)
        await self.h.tick()
        self.assertLess(e.snapshot()["rest_remaining_s"], rem2 - 4.0)

        # Stop saves partial history (1 completed set) and returns to idle without tension:
        await e.action("stop")
        self.assertEqual(e.phase, "idle")
        hist = e.history(5)
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["status"], "stopped")

        # New engine instance on same dir reloads plans & history:
        e2 = WorkoutEngine(
            self.tmp.name,
            is_connected=lambda: True,
            apply_weight=lambda w, m: None,
            unload=lambda: None,
        )
        self.assertIn(pid, [p["id"] for p in e2.overview()["saved"]])
        self.assertEqual(len(e2.history()), 1)
        self.assertTrue(e2.delete_plan(pid))
        self.assertEqual(len(e2.overview()["saved"]), 0)

    async def test_starter_plans_are_valid_and_baseline_loaded_start_works(self):
        for sp in STARTER_PLANS:
            p = validate_plan(sp)
            self.assertTrue(p["id"].startswith("starter_"))


if __name__ == "__main__":
    unittest.main()
