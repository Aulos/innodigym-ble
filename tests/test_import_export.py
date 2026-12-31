"""Tests for workout plan import/export engine methods and HTTP endpoints."""
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble.web import GymBridge, create_app
from innodigym_ble.workout import WorkoutEngine


def _plan(pid=None, name="My Plan", reps=8, weight=5.0):
    d = {
        "name": name,
        "exercises": [
            {
                "name": "Move L", "mode": "standard", "rep_source": "left",
                "image": "abc.svg", "rest_s": 30,
                "sets": [{"weight_kg": weight, "reps": reps, "rest_s": 30}],
            },
            {
                "name": "Move P", "mode": "standard", "rep_source": "right",
                "image": "abc.svg", "image_mirror": True, "rest_s": 30,
                "sets": [{"weight_kg": weight, "reps": reps, "rest_s": 30}],
            },
        ],
    }
    if pid is not None:
        d["id"] = pid
    return d


class EngineImportExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = WorkoutEngine(self.tmp.name, is_connected=lambda: False, apply_weight=None, unload=None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_export_envelope_preserves_fields_and_strips_builtin(self):
        self.eng.save_plan(_plan("p1", "P1"))
        ex = self.eng.export_plans()
        self.assertEqual(ex["format"], "innodigym-workouts")
        self.assertEqual(ex["version"], 1)
        self.assertEqual(len(ex["plans"]), 1)
        p = ex["plans"][0]
        self.assertNotIn("builtin", p)
        self.assertEqual(p["id"], "p1")
        self.assertEqual(p["exercises"][0]["rep_source"], "left")
        self.assertEqual(p["exercises"][0]["image"], "abc.svg")
        self.assertIs(p["exercises"][1]["image_mirror"], True)

        # export builtin starter by id -> non-builtin canonical copy
        ex_b = self.eng.export_plans(plan_id="starter_push")
        self.assertEqual(len(ex_b["plans"]), 1)
        self.assertNotIn("builtin", ex_b["plans"][0])

        with self.assertRaises(ValueError):
            self.eng.export_plans(plan_id="does_not_exist")

    def test_round_trip_after_delete_restores_identical_plan(self):
        self.eng.save_plan(_plan("wcs_copy", "WCS copy"))
        before = self.eng.find_plan("wcs_copy")
        exp = self.eng.export_plans(plan_id="wcs_copy")
        self.eng.delete_plan("wcs_copy")
        self.assertNotIn("wcs_copy", [p["id"] for p in self.eng.overview()["saved"]])
        res = self.eng.import_plans(exp)
        self.assertEqual(res["imported"], 1)
        self.assertEqual(self.eng.find_plan("wcs_copy"), before)

        # Reload engine from disk to verify persistence
        eng2 = WorkoutEngine(self.tmp.name, is_connected=lambda: False, apply_weight=None, unload=None)
        self.assertEqual(eng2.find_plan("wcs_copy"), before)

    def test_import_shapes_accepted(self):
        single = _plan("s_one", "Single")
        # single plan dict
        r1 = self.eng.import_plans(single)
        self.assertEqual(r1["imported"], 1)
        # bare list
        r2 = self.eng.import_plans([_plan("s_two", "Two")])
        self.assertEqual(r2["imported"], 1)
        # wrapper {"data": ...} and {"plan": ...}
        r3 = self.eng.import_plans({"data": [_plan("s_three", "Three")]})
        self.assertEqual(r3["imported"], 1)
        r4 = self.eng.import_plans({"plan": _plan("s_four", "Four")})
        self.assertEqual(r4["imported"], 1)
        # empty export list is a no-op success
        r5 = self.eng.import_plans({"format": "innodigym-workouts", "version": 1, "plans": []})
        self.assertEqual(r5["imported"], 0)

    def test_conflict_modes_rename_skip_overwrite_and_builtin_protection(self):
        self.eng.save_plan(_plan("dup", "Original", reps=5, weight=10.0))
        incoming = [_plan("dup", "Incoming", reps=12, weight=20.0), _plan("fresh", "Fresh")]

        # rename (default) -> both preserved
        r = self.eng.import_plans(incoming)
        self.assertEqual((r["imported"], r["renamed"], r["skipped"], r["overwritten"]), (1, 1, 0, 0))
        self.assertEqual(self.eng.find_plan("dup")["exercises"][0]["sets"][0]["reps"], 5)
        renamed_id = [i["id"] for i in r["items"] if i["status"] == "renamed"][0]
        self.assertNotEqual(renamed_id, "dup")
        self.assertEqual(self.eng.find_plan(renamed_id)["exercises"][0]["sets"][0]["reps"], 12)

        # skip -> existing untouched
        r2 = self.eng.import_plans([_plan("dup", "ShouldSkip", reps=99)], on_conflict="skip")
        self.assertEqual(r2["skipped"], 1)
        self.assertEqual(self.eng.find_plan("dup")["exercises"][0]["sets"][0]["reps"], 5)

        # overwrite -> existing replaced
        r3 = self.eng.import_plans([_plan("dup", "Overwritten", reps=15)], on_conflict="overwrite")
        self.assertEqual(r3["overwritten"], 1)
        self.assertEqual(self.eng.find_plan("dup")["name"], "Overwritten")

        # builtin id collision never shadows starter plan -> renamed
        r4 = self.eng.import_plans({"data": [_plan("starter_push", "Fake starter")], "on_conflict": "overwrite"})
        self.assertEqual(r4["renamed"], 1)
        self.assertEqual(self.eng.find_plan("starter_push")["name"], "Starter Push (5 kg, conservative)")
        with self.assertRaises(ValueError):
            self.eng.import_plans([], on_conflict="bogus")

    def test_atomic_validation_rejects_whole_batch_without_side_effects(self):
        self.eng.save_plan(_plan("keepme", "Keep"))
        disk_before = (Path(self.tmp.name) / "workout_plans.json").read_text()
        batch = {"plans": [_plan("newgood", "New good"), _plan("bad", "Bad", reps=9999)]}
        with self.assertRaises(ValueError) as ctx:
            self.eng.import_plans(batch)
        self.assertIn("plans[1]", str(ctx.exception))
        self.assertNotIn("newgood", self.eng._saved)
        self.assertEqual((Path(self.tmp.name) / "workout_plans.json").read_text(), disk_before)

        for bad in (
            {"format": "something-else", "plans": []},
            {"format": "innodigym-workouts", "version": 99, "plans": []},
            [{"not_a_plan": 1}],
            "just a string",
        ):
            with self.assertRaises(ValueError):
                self.eng.import_plans(bad)


class HttpImportExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bridge = GymBridge(workout_data_dir=self.tmp.name)
        self.server = TestServer(create_app(self.bridge))
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()
        await self.bridge.close()
        self.tmp.cleanup()

    async def test_http_export_download_headers_and_content(self):
        await self.client.post("/api/workouts/save", json=_plan("exp1", "Export me"))
        r = await self.client.get("/api/workouts/export")
        self.assertEqual(r.status, 200)
        self.assertIn("application/json", r.headers.get("Content-Type", ""))
        cd = r.headers.get("Content-Disposition", "")
        self.assertIn("attachment", cd)
        self.assertIn("innodigym-workouts-export.json", cd)
        d = await r.json()
        self.assertEqual(len(d["plans"]), 1)
        self.assertEqual(d["plans"][0]["id"], "exp1")
        self.assertIs(d["plans"][0]["exercises"][1]["image_mirror"], True)

        r2 = await self.client.get("/api/workouts/export", params={"id": "exp1"})
        self.assertIn("innodigym-workout-exp1.json", r2.headers.get("Content-Disposition", ""))

        r3 = await self.client.get("/api/workouts/export", params={"id": "nope"})
        self.assertEqual(r3.status, 400)

    async def test_http_import_bare_list_query_conflict_and_atomic_400(self):
        # Save original
        await self.client.post("/api/workouts/save", json=_plan("dup", "Orig", reps=5))
        # Bare JSON array body (not wrapped in dict) via raw data
        r = await self.client.post(
            "/api/workouts/import",
            data=json.dumps([_plan("dup", "Copy", reps=7), _plan("brandnew", "New")]).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(r.status, 200)
        d = await r.json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["renamed"], 1)
        self.assertEqual(d["imported"], 1)

        # query param on_conflict=skip
        r2 = await self.client.post(
            "/api/workouts/import?on_conflict=skip",
            json=[_plan("brandnew", "Should skip")],
        )
        self.assertEqual(r2.status, 200)
        d2 = await r2.json()
        self.assertEqual(d2["skipped"], 1)

        # invalid batch via HTTP -> 400 and nothing new saved
        ov_before = await (await self.client.get("/api/workouts")).json()
        ids_before = sorted(p["id"] for p in ov_before["workouts"]["saved"])
        bad = json.dumps({"plans": [_plan("never_added"), {"name": "broken"}]})
        r3 = await self.client.post("/api/workouts/import", data=bad, headers={"Content-Type": "application/json"})
        self.assertEqual(r3.status, 400)
        ov_after = await (await self.client.get("/api/workouts")).json()
        ids_after = sorted(p["id"] for p in ov_after["workouts"]["saved"])
        self.assertEqual(ids_before, ids_after)

        # invalid JSON syntax -> 400
        r4 = await self.client.post("/api/workouts/import", data=b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(r4.status, 400)

    async def test_full_http_export_then_import_to_second_bridge(self):
        self.bridge.workouts.save_plan(_plan("port_me", "Portable WCS", reps=9, weight=3.0))
        r = await self.client.get("/api/workouts/export")
        payload = await r.json()

        tmp2 = tempfile.TemporaryDirectory()
        b2 = GymBridge(workout_data_dir=tmp2.name)
        s2 = TestServer(create_app(b2))
        c2 = TestClient(s2)
        await c2.start_server()
        try:
            r2 = await c2.post("/api/workouts/import", json=payload)
            self.assertEqual(r2.status, 200)
            d2 = await r2.json()
            self.assertEqual(d2["imported"], 1)
            self.assertEqual(b2.workouts.find_plan("port_me"), self.bridge.workouts.find_plan("port_me"))
        finally:
            await c2.close()
            await s2.close()
            await b2.close()
            tmp2.cleanup()


if __name__ == "__main__":
    unittest.main()
