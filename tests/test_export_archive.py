"""Tests for self-contained workout .zip archive export & import (including images/animations)."""
import base64
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble.web import GymBridge, create_app

GIF_2FRAME = base64.b64decode(
    "R0lGODlhBAAEAIEAAP8AAAAAAAAAAAAAACH/C05FVFNDQVBFMi4wAwEAAAAh+QQACgAAACwAAAAABAAEAAAICQABCBxIsCCAgAAh+QQBCgABACwAAAAABAAEAIEA/wAAAAAAAAAAAAAICQABCBxIsCCAgAA7"
)
PNG_A = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGO8oxHFwMDAxMDAwMDAAAARFAFi/jdlyQAAAABJRU5ErkJggg==")
PNG_B = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGOU67nDwMDAxMDAwMDAAAARtAGKKsk4dgAAAABJRU5ErkJggg==")
SMIL_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="5" height="5"><animate attributeName="width" values="5;9;5" dur="1s" repeatCount="indefinite"/></rect></svg>'


def make_zip_bytes(workouts_obj, images=None, extra_members=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if workouts_obj is not None:
            body = workouts_obj if isinstance(workouts_obj, (bytes, str)) else json.dumps(workouts_obj)
            zf.writestr("workouts.json", body if isinstance(body, bytes) else body.encode("utf-8"))
        for name, b in (images or {}).items():
            zf.writestr(name, b)
        for name, b in (extra_members or {}).items():
            zf.writestr(name, b)
    return buf.getvalue()


class ArchiveHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp1 = tempfile.TemporaryDirectory()
        self.tmp2 = tempfile.TemporaryDirectory()
        self.b1 = GymBridge(workout_data_dir=self.tmp1.name)
        self.s1 = TestServer(create_app(self.b1))
        self.c1 = TestClient(self.s1)
        await self.c1.start_server()

        self.b2 = GymBridge(workout_data_dir=self.tmp2.name)
        self.s2 = TestServer(create_app(self.b2))
        self.c2 = TestClient(self.s2)
        await self.c2.start_server()

    async def asyncTearDown(self):
        for c, s, b in ((self.c1, self.s1, self.b1), (self.c2, self.s2, self.b2)):
            await c.close()
            await s.close()
            await b.close()
        self.tmp1.cleanup()
        self.tmp2.cleanup()

    async def _upload(self, client, data, ctype):
        r = await client.post("/api/images/upload", data=data, headers={"Content-Type": ctype})
        assert r.status == 200, await r.text()
        return (await r.json())["name"]

    async def _build_source_plan(self):
        gif_name = await self._upload(self.c1, GIF_2FRAME, "image/gif")
        svg_name = await self._upload(self.c1, SMIL_SVG, "image/svg+xml")
        png_name = await self._upload(self.c1, PNG_A, "image/png")
        plan = {
            "id": "wcs_arch", "name": "Archive Plan",
            "exercises": [
                {"name": "L", "rep_source": "left", "image": gif_name, "sets": [{"weight_kg": 3, "reps": 8}]},
                {"name": "P1", "rep_source": "right", "image": svg_name, "image_mirror": True, "sets": [{"weight_kg": 3, "reps": 8}]},
                {"name": "P2", "rep_source": "right", "image": png_name, "sets": [{"weight_kg": 3, "reps": 10}]},
                # gif repeated in another exercise -> deduped in archive; URL & missing local excluded from files
                {"name": "L2", "image": gif_name, "sets": [{"weight_kg": 3, "reps": 8}]},
                {"name": "Web", "image": "https://example.com/x.gif", "sets": [{"weight_kg": 3, "reps": 8}]},
                {"name": "Missing", "image": "missing_file_123.png", "sets": [{"weight_kg": 3, "reps": 8}]},
            ],
        }
        r = await self.c1.post("/api/workouts/save", json={"plan": plan})
        assert r.status == 200
        return gif_name, svg_name, png_name

    async def test_zip_export_contents_and_cross_bridge_import_round_trip(self):
        gif_name, svg_name, png_name = await self._build_source_plan()

        r = await self.c1.get("/api/workouts/export.zip?id=wcs_arch")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers.get("Content-Type"), "application/zip")
        self.assertIn("innodigym-workout-wcs_arch.zip", r.headers.get("Content-Disposition", ""))
        self.assertEqual(r.headers.get("X-Exported-Plans"), "1")
        self.assertEqual(r.headers.get("X-Exported-Images"), "3")  # gif deduped; URL & missing not files

        blob = await r.read()
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            names = sorted(zf.namelist())
            self.assertEqual(names, sorted(["workouts.json", f"images/{gif_name}", f"images/{svg_name}", f"images/{png_name}"]))
            self.assertEqual(zf.read(f"images/{gif_name}"), GIF_2FRAME)  # byte-identical animation in zip
            meta = json.loads(zf.read("workouts.json"))
            self.assertEqual(meta["missing_images"], ["missing_file_123.png"])
            self.assertEqual(len(meta["plans"][0]["exercises"]), 6)

        # Import into completely separate bridge 2 (empty images dir!)
        r2 = await self.c2.post("/api/workouts/import", data=blob, headers={"Content-Type": "application/zip"})
        self.assertEqual(r2.status, 200, await r2.text())
        d = await r2.json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["imported"], 1)
        self.assertEqual(d["images_imported"], 3)
        self.assertEqual(d["images_reused"], 0)
        self.assertEqual(d["missing_images"], ["missing_file_123.png"])

        # Verify images actually serve on bridge 2 with identical bytes / SMIL
        g_gif = await self.c2.get("/api/images/" + gif_name)
        self.assertEqual(g_gif.status, 200)
        self.assertEqual(await g_gif.read(), GIF_2FRAME)
        g_png = await self.c2.get("/api/images/" + png_name)
        self.assertEqual(await g_png.read(), PNG_A)
        g_svg = await self.c2.get("/api/images/" + svg_name)
        self.assertEqual(g_svg.headers.get("Content-Type"), "image/svg+xml")
        self.assertIn(b"repeatCount=\"indefinite\"", await g_svg.read())

        # Saved plan on bridge 2 preserves rep_source and image_mirror
        ov = await (await self.c2.get("/api/workouts")).json()
        saved = ov["workouts"]["saved"][0]
        self.assertEqual(saved["id"], "wcs_arch")
        self.assertEqual(saved["exercises"][1]["rep_source"], "right")
        self.assertIs(saved["exercises"][1]["image_mirror"], True)

        # Re-import same archive with default rename -> images deduped/reused, plan renamed
        r3 = await self.c2.post("/api/workouts/import", data=blob)
        d3 = await r3.json()
        self.assertEqual(d3["renamed"], 1)
        self.assertEqual(d3["images_imported"], 0)
        self.assertEqual(d3["images_reused"], 3)
        # count of files in user images dir didn't grow
        user_imgs = list((Path(self.tmp2.name) / "images").iterdir())
        self.assertEqual(len(user_imgs), 3)

    async def test_filename_collision_different_bytes_renames_file_and_updates_plan_ref(self):
        gif_name, svg_name, png_name = await self._build_source_plan()
        blob = await (await self.c1.get("/api/workouts/export.zip?id=wcs_arch")).read()

        # Pre-place DIFFERENT PNG bytes under the same png filename on bridge 2
        udir = Path(self.tmp2.name) / "images"
        udir.mkdir(parents=True, exist_ok=True)
        (udir / png_name).write_bytes(PNG_B)

        r = await self.c2.post("/api/workouts/import", data=blob, headers={"Content-Type": "application/zip"})
        d = await r.json()
        self.assertEqual(r.status, 200, d)
        self.assertEqual(d["images_imported"], 3)

        # Existing conflicting file untouched!
        self.assertEqual((udir / png_name).read_bytes(), PNG_B)

        # Imported plan's P2 exercise now points to a NEW filename whose bytes == PNG_A
        ov = await (await self.c2.get("/api/workouts")).json()
        saved = ov["workouts"]["saved"][0]
        p2_img = saved["exercises"][2]["image"]
        self.assertNotEqual(p2_img, png_name)
        self.assertTrue(p2_img.endswith(".png"))
        r_img = await self.c2.get("/api/images/" + p2_img)
        self.assertEqual(await r_img.read(), PNG_A)

    async def test_security_zip_slip_bad_types_and_atomicity_on_errors(self):
        valid_plan = {"name": "Sec plan", "exercises": [{"name": "M", "image": "evil.svg", "sets": [{"weight_kg": 5, "reps": 8}]}]}

        # 1. Malicious SVG inside archive gets sanitized; zip-slip entries ignored
        bad_svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(1)</script><circle r="4"><animate attributeName="r" values="4;8" dur="1s" repeatCount="indefinite"/></circle></svg>'
        z1 = make_zip_bytes(
            {"plans": [dict(valid_plan, id="sec_ok")]},
            images={"images/evil.svg": bad_svg},
            extra_members={"../escape.svg": b"<svg/>", "images/../../escape2.svg": b"<svg/>"},
        )
        r1 = await self.c2.post("/api/workouts/import", data=z1)
        self.assertEqual(r1.status, 200, await r1.text())
        self.assertFalse((Path(self.tmp2.name).parent / "escape.svg").exists())
        self.assertFalse((Path(self.tmp2.name).parent / "escape2.svg").exists())
        ufiles = list((Path(self.tmp2.name) / "images").glob("*.svg"))
        self.assertEqual(len(ufiles), 1)
        txt = ufiles[0].read_text()
        self.assertNotIn("<script", txt)
        self.assertNotIn("onload", txt)
        self.assertIn("animate", txt)

        # 2. Invalid plan in archive -> 400 AND image from archive NOT written to disk (atomic)
        img_count_before = len(list((Path(self.tmp2.name) / "images").glob("*")))
        z_badplan = make_zip_bytes(
            {"plans": [{"name": "Broken", "exercises": [{"name": "M", "sets": [{"weight_kg": 5, "reps": 99999}]}]}]},
            images={"images/new_unique_p.png": PNG_A},
        )
        r2 = await self.c2.post("/api/workouts/import", data=z_badplan)
        self.assertEqual(r2.status, 400)
        self.assertFalse((Path(self.tmp2.name) / "images" / "new_unique_p.png").exists())
        self.assertEqual(len(list((Path(self.tmp2.name) / "images").glob("*"))), img_count_before)

        # 3. Fake PNG bytes inside archive -> 400 and plan not saved
        z_fakepng = make_zip_bytes(
            {"plans": [{"id": "fake_png_plan", "name": "Fake", "exercises": [{"name": "M", "image": "fake.png", "sets": [{"weight_kg": 5, "reps": 8}]}]}]},
            images={"images/fake.png": b"<script>alert(1)</script>"},
        )
        r3 = await self.c2.post("/api/workouts/import", data=z_fakepng)
        self.assertEqual(r3.status, 400)
        ov = await (await self.c2.get("/api/workouts")).json()
        self.assertNotIn("fake_png_plan", [p["id"] for p in ov["workouts"]["saved"]])

        # 4. Missing workouts.json or corrupt zip -> 400
        r4 = await self.c2.post("/api/workouts/import", data=make_zip_bytes(None, images={"images/a.png": PNG_A}))
        self.assertEqual(r4.status, 400)
        r5 = await self.c2.post("/api/workouts/import", data=b"PK\x03\x04brokenzipbytes")
        self.assertEqual(r5.status, 400)

    async def test_nested_folder_zip_and_format_zip_query_and_json_still_work(self):
        gif_name, _, _ = await self._build_source_plan()
        raw = await (await self.c1.get("/api/workouts/export", params={"id": "wcs_arch", "format": "zip"})).read()
        self.assertEqual(raw[:2], b"PK")

        # Re-pack into a subfolder to simulate someone zipping an unzipped folder
        with zipfile.ZipFile(io.BytesIO(raw)) as zin:
            files = {n: zin.read(n) for n in zin.namelist()}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for n, b in files.items():
                zout.writestr("my backup/" + n, b)

        r = await self.c2.post("/api/workouts/import", data=buf.getvalue())
        self.assertEqual(r.status, 200, await r.text())
        d = await r.json()
        self.assertEqual(d["imported"], 1)
        self.assertEqual(d["images_imported"], 3)
        self.assertEqual(d["missing_images"], ["missing_file_123.png"])

        # Plain JSON export & import endpoints still work unchanged
        jexp = await (await self.c1.get("/api/workouts/export?id=wcs_arch")).json()
        self.assertEqual(jexp["format"], "innodigym-workouts")
        rj = await self.c2.post("/api/workouts/import", json=jexp)
        self.assertEqual(rj.status, 200)
        dj = await rj.json()
        self.assertEqual(dj["renamed"], 1)  # same plan id already on bridge 2 -> renamed
        self.assertEqual(dj["images_imported"], 0)


if __name__ == "__main__":
    unittest.main()
