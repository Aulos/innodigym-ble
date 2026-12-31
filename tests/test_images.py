"""Tests for exercise image references, upload/serve API, and bundled GIFs (no Pillow required)."""
import base64
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble import __version__
from innodigym_ble.web import GymBridge, create_app
from innodigym_ble.workout import WorkoutEngine, validate_plan

# Real 2-frame looping GIF (117 bytes): red frame -> green frame, loop=0, 100ms each.
GIF_2FRAME = base64.b64decode(
    "R0lGODlhBAAEAIEAAP8AAAAAAAAAAAAAACH/C05FVFNDQVBFMi4wAwEAAAAh+QQACgAAACwAAAAABAAEAAAICQABCBxIsCCAgAAh+QQBCgABACwAAAAABAAEAIEA/wAAAAAAAAAAAAAICQABCBxIsCCAgAA7"
)
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

BUNDLED = Path(__file__).resolve().parents[1] / "src" / "innodigym_ble" / "static" / "exercise_images"
WCS_GIFS = [
    "wcs_hip_hinge_cable.gif",
    "wcs_bulgarian_belt.gif",
    "wcs_one_arm_row.gif",
    "wcs_woodchopper.gif",
    "wcs_hip_abduction.gif",
]


def _plan_with_image(image):
    return {
        "name": "Img test",
        "exercises": [
            {"name": "Move", "sets": [{"weight_kg": 5, "reps": 8}], "image": image},
        ],
    }


class ImageValidationTests(unittest.IsolatedAsyncioTestCase):
    def test_valid_image_refs_preserved(self):
        for ref in (
            "wcs_hip_hinge_cable.gif",
            "uploaded_file_1.PNG",
            "https://example.com/anim.gif",
            "http://192.168.1.10/img.png",
            "data:image/gif;base64,R0lGODlhAQABAIAAAP///////ywAAAAAAQABAAACAkQBADs=",
        ):
            p = validate_plan(_plan_with_image(ref))
            self.assertEqual(p["exercises"][0]["image"], ref)

    def test_empty_or_missing_image_omitted(self):
        p1 = validate_plan(_plan_with_image(""))
        p2 = validate_plan(_plan_with_image(None))
        self.assertNotIn("image", p1["exercises"][0])
        self.assertNotIn("image", p2["exercises"][0])

    def test_unsafe_image_refs_rejected(self):
        for bad in (
            "../secrets.txt",
            "..\\windows\\x.gif",
            ".hidden.gif",
            "x.html",
            "javascript:alert(1)",
            "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
            "https://example.com/x.gif\nSet-Cookie: bad",
            "ftp://example.com/x.gif",
        ):
            with self.assertRaises(ValueError, msg=bad):
                validate_plan(_plan_with_image(bad))

    def test_image_mirror_validation_and_persistence(self):
        base_ex = {"name": "Move", "sets": [{"weight_kg": 5, "reps": 8}], "image": "x.svg"}
        p_default = validate_plan({"name": "M", "exercises": [base_ex]})
        self.assertNotIn("image_mirror", p_default["exercises"][0])

        ex_mir = dict(base_ex, image_mirror=True)
        ex_norm = dict(base_ex, name="Move R", image_mirror=False)
        p2 = validate_plan({"name": "M", "exercises": [ex_mir, ex_norm]})
        self.assertIs(p2["exercises"][0]["image_mirror"], True)
        self.assertNotIn("image_mirror", p2["exercises"][1])

        for bad in ("true", 1, 0, None):
            with self.assertRaises(ValueError):
                validate_plan({"name": "M", "exercises": [dict(base_ex, image_mirror=bad)]})

    async def test_mirror_round_trip_and_snapshot(self):
        async def noop(*args, **kwargs):
            return None

        with tempfile.TemporaryDirectory() as tmp:
            eng = WorkoutEngine(tmp, is_connected=lambda: True, apply_weight=noop, unload=noop)
            saved = eng.save_plan({
                "id": "mirplan1",
                "name": "Mir",
                "exercises": [
                    {"name": "L", "rep_source": "left", "image": "a.svg", "image_mirror": False, "sets": [{"weight_kg": 3, "reps": 8}]},
                    {"name": "R", "rep_source": "right", "image": "a.svg", "image_mirror": True, "sets": [{"weight_kg": 3, "reps": 8}]},
                ],
            })
            self.assertNotIn("image_mirror", saved["exercises"][0])
            self.assertIs(saved["exercises"][1]["image_mirror"], True)
            eng2 = WorkoutEngine(tmp, is_connected=lambda: True, apply_weight=noop, unload=noop)
            reloaded = eng2.find_plan("mirplan1")
            self.assertIs(reloaded["exercises"][1]["image_mirror"], True)
            await eng2.start("mirplan1")
            self.assertIs(eng2.snapshot()["image_mirror"], False)

    async def test_snapshot_exposes_current_and_next_rest_image(self):
        async def noop(*args, **kwargs):
            return None

        with tempfile.TemporaryDirectory() as tmp:
            eng = WorkoutEngine(
                tmp,
                is_connected=lambda: True,
                apply_weight=noop,
                unload=noop,
            )
            plan = {
                "name": "Two moves",
                "exercises": [
                    {"name": "A", "image": "a.gif", "rest_s": 0, "sets": [{"weight_kg": 5, "reps": 5}]},
                    {"name": "B", "image": "b.gif", "rest_s": 60, "sets": [{"weight_kg": 5, "reps": 5}]},
                ],
            }
            self.assertIsNone(eng.snapshot()["image"])
            await eng.start(plan)
            self.assertEqual(eng.snapshot()["image"], "a.gif")


class ImageHttpTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_upload_and_serve_gif_byte_identical(self):
        r = await self.client.post("/api/images/upload", data=GIF_2FRAME, headers={"Content-Type": "image/gif"})
        self.assertEqual(r.status, 200)
        d = await r.json()
        self.assertTrue(d["ok"])
        self.assertTrue(d["name"].endswith(".gif"))
        self.assertEqual(d["mime"], "image/gif")

        g = await self.client.get("/api/images/" + d["name"])
        self.assertEqual(g.status, 200)
        self.assertEqual(g.headers.get("Content-Type"), "image/gif")
        self.assertEqual(g.headers.get("X-Content-Type-Options"), "nosniff")
        body = await g.read()
        self.assertEqual(body, GIF_2FRAME)
        self.assertIn(b"NETSCAPE2.0", body)  # infinite loop extension preserved

        # stored on disk under user images dir
        stored = Path(self.tmp.name) / "images" / d["name"]
        self.assertEqual(stored.read_bytes(), GIF_2FRAME)

    async def test_workouts_overview_lists_bundled_and_uploaded_images(self):
        r = await self.client.get("/api/workouts")
        d = await r.json()
        self.assertEqual(r.status, 200)
        bundled = [x for x in d["images"] if x["origin"] == "bundled"]
        self.assertGreaterEqual(len(bundled), 5)
        self.assertTrue(all(x["name"] and x["label"] and x["url"].startswith("api/images/") for x in bundled))

        up = await self.client.post("/api/images/upload", data=GIF_2FRAME, headers={"Content-Type": "image/gif"})
        up_name = (await up.json())["name"]
        plan = {"name": "Img plan", "exercises": [{"name": "My Move", "image": up_name, "sets": [{"weight_kg": 5, "reps": 5}]}]}
        sr = await self.client.post("/api/workouts/save", json={"plan": plan})
        self.assertEqual(sr.status, 200)

        r2 = await self.client.get("/api/workouts")
        d2 = await r2.json()
        ups = [x for x in d2["images"] if x["origin"] == "uploaded" and x["name"] == up_name]
        self.assertEqual(len(ups), 1)
        self.assertIn("My Move", ups[0]["label"])

    async def test_upload_json_base64_and_mime_from_magic_bytes(self):
        # Claim image/gif but send PNG bytes -> sniffed and stored as .png
        r = await self.client.post(
            "/api/images/upload",
            json={"data_base64": base64.b64encode(PNG_1PX).decode()},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(r.status, 200)
        d = await r.json()
        self.assertTrue(d["name"].endswith(".png"))
        g = await self.client.get("/api/images/" + d["name"])
        self.assertEqual(g.status, 200)
        self.assertEqual(g.headers.get("Content-Type"), "image/png")
        self.assertEqual(await g.read(), PNG_1PX)

    async def test_rejects_non_image_bytes_and_oversize(self):
        for payload in (b"<svg onload=alert(1)></svg>", b"<html><script>alert(1)</script></html>", b""):
            r = await self.client.post("/api/images/upload", data=payload, headers={"Content-Type": "image/gif"})
            self.assertEqual(r.status, 400)
        r = await self.client.post(
            "/api/images/upload",
            data=b"GIF89a" + b"x" * (4 * 1024 * 1024 + 10),
            headers={"Content-Type": "image/gif"},
        )
        self.assertEqual(r.status, 400)

    async def test_traversal_and_unknown_rejected(self):
        for bad in ("..%2Fworkout_plans.json", "..%2F..%2Fpyproject.toml", "nonexistent.png", "notes.txt", ".hidden.gif"):
            r = await self.client.get("/api/images/" + bad)
            self.assertEqual(r.status, 404, bad)

    async def test_bundled_wcs_gifs_served_and_looping(self):
        for name in WCS_GIFS:
            r = await self.client.get("/api/images/" + name)
            self.assertEqual(r.status, 200, name)
            self.assertEqual(r.headers.get("Content-Type"), "image/gif")
            body = await r.read()
            self.assertTrue(body.startswith((b"GIF87a", b"GIF89a")))
            self.assertIn(b"NETSCAPE2.0", body, name)
            self.assertTrue((BUNDLED / name).is_file())

    async def test_http_plan_image_mirror_round_trip(self):
        plan = {
            "id": "wcs_mirror_test",
            "name": "WCS mirror",
            "exercises": [
                {"name": "Move L", "rep_source": "left", "image": "anim.svg", "sets": [{"weight_kg": 3, "reps": 8}]},
                {"name": "Move P", "rep_source": "right", "image": "anim.svg", "image_mirror": True, "sets": [{"weight_kg": 3, "reps": 8}]},
            ],
        }
        r = await self.client.post("/api/workouts/save", json={"plan": plan})
        self.assertEqual(r.status, 200)
        d = await r.json()
        self.assertTrue(d["ok"])
        saved = d["plan"]["exercises"]
        self.assertNotIn("image_mirror", saved[0])
        self.assertIs(saved[1]["image_mirror"], True)

        # Non-boolean image_mirror rejected via HTTP
        bad = dict(plan, exercises=[{"name": "Move", "image_mirror": "yes", "sets": [{"weight_kg": 3, "reps": 8}]}])
        r2 = await self.client.post("/api/workouts/save", json={"plan": bad})
        self.assertEqual(r2.status, 400)

    async def test_state_exposes_version(self):
        r = await self.client.get("/api/state")
        d = await r.json()
        self.assertEqual(d["version"], __version__)
        self.assertEqual(__version__, "0.4.2")


if __name__ == "__main__":
    unittest.main()
