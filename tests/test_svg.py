"""Tests for safe animated SVG upload/serving and XSS stripping."""
import tempfile
import unittest
import xml.etree.ElementTree as ET

from aiohttp.test_utils import TestClient, TestServer

from innodigym_ble.web import GymBridge, create_app
from innodigym_ble.workout import validate_plan

SMIL_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
  <rect x="5" y="90" width="90" height="6" fill="#222"/>
  <g>
    <circle cx="50" cy="40" r="12" fill="#F9E33A" stroke="#111" stroke-width="3"/>
    <animateTransform attributeName="transform" type="rotate" from="0 50 50" to="360 50 50" dur="2s" repeatCount="indefinite"/>
  </g>
</svg>"""


def _lname(t):
    return t.split("}", 1)[1] if t.startswith("{") else t


class SvgValidationTests(unittest.TestCase):
    def test_plan_accepts_svg_filename_and_url(self):
        for ref in ("my_anim.svg", "https://example.com/exercise.svg"):
            p = validate_plan({"name": "S", "exercises": [{"name": "E", "image": ref, "sets": [{"weight_kg": 5, "reps": 8}]}]})
            self.assertEqual(p["exercises"][0]["image"], ref)

    def test_plan_still_rejects_svg_data_uri_and_svg_like_paths(self):
        for bad in ("data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", "evil.svg.js", "dir/evil.svg", "../evil.svg"):
            with self.assertRaises(ValueError, msg=bad):
                validate_plan({"name": "S", "exercises": [{"name": "E", "image": bad, "sets": [{"weight_kg": 5, "reps": 8}]}]})


class SvgHttpTests(unittest.IsolatedAsyncioTestCase):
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

    async def _upload_svg(self, raw: bytes, ctype="image/svg+xml"):
        r = await self.client.post("/api/images/upload", data=raw, headers={"Content-Type": ctype})
        self.assertEqual(r.status, 200, await r.text())
        d = await r.json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["mime"], "image/svg+xml")
        self.assertTrue(d["name"].endswith(".svg"))
        g = await self.client.get("/api/images/" + d["name"])
        self.assertEqual(g.status, 200)
        self.assertEqual(g.headers.get("Content-Type"), "image/svg+xml")
        self.assertEqual(g.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'none'", g.headers.get("Content-Security-Policy", ""))
        body = await g.read()
        return body

    async def test_smil_animation_preserved_and_headers_safe(self):
        body = await self._upload_svg(SMIL_SVG)
        root = ET.fromstring(body)  # well-formed XML
        tags = [_lname(e.tag) for e in root.iter()]
        self.assertIn("animateTransform", tags)
        anim = [e for e in root.iter() if _lname(e.tag) == "animateTransform"][0]
        self.assertEqual(anim.attrib.get("repeatCount"), "indefinite")
        self.assertEqual(anim.attrib.get("attributeName"), "transform")

    async def test_css_keyframes_style_preserved(self):
        raw = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40">
          <style>@keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } } .a { animation: spin 2s linear infinite; }</style>
          <rect class="a" x="10" y="10" width="20" height="20" fill="#EC3D86"/>
        </svg>"""
        body = await self._upload_svg(raw)
        root = ET.fromstring(body)
        styles = [e for e in root.iter() if _lname(e.tag) == "style"]
        self.assertEqual(len(styles), 1)
        self.assertIn("@keyframes spin", styles[0].text or "")

    async def test_xss_payloads_stripped(self):
        evil = b"""<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)" viewBox="0 0 10 10">
          <script>alert(1)</script>
          <a href="javascript:alert(2)"><circle cx="3" cy="3" r="2"/></a>
          <rect x="1" y="1" width="5" height="5" onclick="alert(3)"/>
          <foreignObject><body xmlns="http://www.w3.org/1999/xhtml">x</body></foreignObject>
          <image href="https://evil.example/track.png"/>
          <use href="https://evil.example/x.svg#a"/>
          <animate attributeName="href" values="javascript:alert(4)"/>
          <animate attributeName="onload" values="alert(5)"/>
          <animateTransform attributeName="xlink:href" type="rotate" values="0;90"/>
          <style>@import url('https://evil.example/a.css');</style>
          <g style="background:url(https://evil.example/bg.png)"/>
        </svg>"""
        body = await self._upload_svg(evil)
        text = body.decode("utf-8")
        low = text.lower()
        for bad in ("<script", "onload", "onclick", "javascript:", "foreignobject", "<image", "<use", "<a ", "href", "@import", "url(", "evil.example", "<style"):
            self.assertNotIn(bad, low, bad)
        root = ET.fromstring(body)
        tags = [_lname(e.tag) for e in root.iter()]
        self.assertIn("rect", tags)  # safe geometry survived
        self.assertIn("animateTransform", tags)  # forced to transform attribute
        at = [e for e in root.iter() if _lname(e.tag) == "animateTransform"][0]
        self.assertEqual(at.attrib.get("attributeName"), "transform")

    async def test_doctype_entity_and_non_svg_rejected(self):
        xxe = b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg><title>&xxe;</title></svg>'
        r = await self.client.post("/api/images/upload", data=xxe, headers={"Content-Type": "image/svg+xml"})
        self.assertEqual(r.status, 400)
        r2 = await self.client.post("/api/images/upload", data=b"<html><body>hi</body></html>", headers={"Content-Type": "image/svg+xml"})
        self.assertEqual(r2.status, 400)
        r3 = await self.client.post("/api/images/upload", data=b"<svg><unclosed></svg>", headers={"Content-Type": "image/svg+xml"})
        self.assertEqual(r3.status, 400)


if __name__ == "__main__":
    unittest.main()
