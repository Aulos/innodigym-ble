"""Unit tests for universal innodigym.py + Bleak client (using a fake BleakClient, no hardware)."""
import asyncio
import unittest

from innodigym_ble import models as core
from innodigym_ble import client as ic
from innodigym_ble import protocol as p


class FakeChar:
    def __init__(self, uuid):
        self.uuid = uuid


class FakeService:
    def __init__(self, uuid, chars):
        self.uuid = uuid
        self.characteristics = chars


class FakeBleakClient:
    """Simulates a BLE peripheral speaking the Innodigym wire protocol."""

    def __init__(self, device, device_type=0x001F, max_tenths=500, min_tenths=20, name="P1 Plus", drop_first_n_telemetry=0):
        self.address = getattr(device, "address", "FAKE:ADDR")
        self.name = name
        self.device_type = device_type
        self.max_tenths = max_tenths
        self.min_tenths = min_tenths
        self.is_connected = False
        self.notify_cb = None
        self.written = []          # list of raw wire bytes written by client
        self.decoded_written = []  # decoded payloads
        self.loaded = False
        self.drop_first_n_telemetry = drop_first_n_telemetry
        self._telemetry_count = 0
        svc = FakeService(p.SERVICE_UUID, [FakeChar(p.NOTIFY_UUID), FakeChar(p.WRITE_UUID), FakeChar(p.RADIO_FW_UUID)])
        self.services = [svc]

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def start_notify(self, char, cb):
        self.notify_cb = cb

    async def stop_notify(self, char):
        self.notify_cb = None

    async def read_gatt_char(self, char):
        return b"WLT3266_TEST\0"

    def push_notification(self, payload: bytes):
        if self.notify_cb:
            self.notify_cb(None, p.encode(payload))

    def _make_info_payload(self) -> bytes:
        # Build 25-byte payload modeled on real layout:
        b = bytearray(25)
        b[0] = 0x01
        b[1:3] = self.device_type.to_bytes(2, "big")
        b[3:5] = (0x00A8).to_bytes(2, "big")
        b[5:7] = (0x5DCB).to_bytes(2, "big")
        b[7] = 0
        b[8:10] = self.max_tenths.to_bytes(2, "big")
        b[10:12] = self.min_tenths.to_bytes(2, "big")
        b[12] = 0x0A
        b[13] = 0x15  # protocol_version 21 -> V6
        b[14:] = bytes.fromhex("0000640064006400010032")[:11]
        return bytes(b)

    def _make_telemetry_payload(self) -> bytes:
        b = bytearray(34)
        b[0], b[1] = 0x09, 0x04
        st = 0x04 if self.loaded else 0x02
        b[2] = st
        b[3] = st
        b[4] = b[5] = 0x06
        b[8:10] = (int(5 * 10)).to_bytes(2, "big")
        b[10:12] = (int(5 * 10)).to_bytes(2, "big")
        b[12:14] = (int(5 * 10)).to_bytes(2, "big")
        b[14:16] = (int(5 * 10)).to_bytes(2, "big")
        return bytes(b)

    async def write_gatt_char(self, char, data: bytes, response: bool = False):
        assert response is False, "client must write without response"
        wire = bytes(data)
        self.written.append(wire)
        pl = p.decode(wire)
        self.decoded_written.append(pl)

        if pl == b"\x01":
            self.push_notification(self._make_info_payload())
        elif pl[:2] == b"\x09\x02":
            self.push_notification(bytes.fromhex("09 02 00 00 00 01 00 00 00"))
        elif pl[:2] == b"\x09\x04":
            self._telemetry_count += 1
            if self._telemetry_count <= self.drop_first_n_telemetry:
                return  # drop reply to simulate lost request
            self.push_notification(self._make_telemetry_payload())
        elif pl[:2] == b"\x05\x06" or pl[:2] == b"\x05\x08" or pl[:2] == b"\x05\x0A" or pl[:2] == b"\x05\x0D":
            # ACK D0 cc ss 00
            self.push_notification(bytes([0xD0, pl[0], pl[1], 0x00]))
        elif pl[:2] == b"\x05\x02":
            self.loaded = False
            self.push_notification(bytes([0xD0, 0x05, 0x02, 0x00]))
        elif pl[:2] in (b"\x09\x14", b"\x09\x10", b"\x09\x12", b"\x09\x16"):
            # Omni mock reply (for family routing tests)
            self.push_notification(bytes([pl[0], pl[1], 0x11, 0x22, 0x33, 0x44]))


class ClassificationTests(unittest.TestCase):
    def test_p1_variants_and_omni(self):
        mfr_p1 = {0x912F: bytes.fromhex("00 1F 00 A8 5D CB")}
        self.assertEqual(core.classify_ble_advertisement("P1 Plus", mfr_p1).label, "P1 Plus")
        self.assertEqual(core.classify_ble_advertisement("P1 MAX", mfr_p1).label, "P1 Max")
        self.assertEqual(core.classify_ble_advertisement("P1 Lite", mfr_p1).label, "P1 Lite")
        self.assertEqual(core.classify_ble_advertisement("P1 Plus", mfr_p1).family, core.DeviceFamily.P1)

        mfr_omni = {0x912F: bytes.fromhex("00 23 00 A8 5D CB")}
        ho = core.classify_ble_advertisement("OMNI", mfr_omni)
        self.assertEqual(ho.family, core.DeviceFamily.OMNI)

    def test_wrong_company_rejected_to_unknown(self):
        h = core.classify_ble_advertisement("P1 Plus", {0x1234: bytes.fromhex("00 1F 00 A8 5D CB")})
        self.assertEqual(h.family, core.DeviceFamily.UNKNOWN)


class OmniCommandTests(unittest.TestCase):
    def test_verified_native_omni_wire_vectors(self):
        self.assertEqual(core.omni_query_device_status().hex(" "), "f5 08 00 09 10 24 b6 fa")
        self.assertEqual(core.omni_query_accessory_loading().hex(" "), "f5 08 00 09 12 cc 6b fa")
        self.assertEqual(core.omni_query_motor_data().hex(" "), "f5 09 00 09 14 00 12 71 fa")
        self.assertEqual(core.omni_query_activate_status().hex(" "), "f5 09 00 09 08 f0 08 37 fa")
        self.assertEqual(core.omni_query_cur_motor().hex(" "), "f5 08 00 09 16 53 96 fa")
        self.assertEqual(core.omni_query_sn_code().hex(" "), "f5 07 00 1d 65 a4 fa")


class ClientBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_identifies_p1_plus_and_info_limits(self):
        fake = FakeBleakClient(None, device_type=0x001F, max_tenths=500, min_tenths=20, name="P1 Plus")
        async with ic.InnodigymClient("FAKE", name_hint="P1 Plus", client_obj=fake) as c:
            info = await c.get_equipment_info()
            self.assertEqual(c.family, core.DeviceFamily.P1)
            self.assertEqual(c.model_label, "P1 Plus")
            self.assertEqual(info.max_weight_kg, 50.0)
            self.assertEqual(info.min_weight_kg, 2.0)
            self.assertTrue(c.is_connected if hasattr(c, "is_connected") else fake.is_connected)

    async def test_set_weight_succeeds_unloaded_and_blocks_loaded_and_over_max(self):
        fake = FakeBleakClient(None, max_tenths=500, min_tenths=20)
        async with ic.InnodigymClient("FAKE", name_hint="P1 Plus", client_obj=fake) as c:
            await c.get_equipment_info()
            # Poll once unloaded:
            tel = await c.poll_telemetry()
            self.assertFalse(c.is_loaded)

            # 60 kg exceeds 50 kg max -> ValueError
            with self.assertRaises(ValueError):
                await c.set_weight(60.0)
            # Below min (1 kg < 2 kg) -> ValueError
            with self.assertRaises(ValueError):
                await c.set_weight(1.0)

            # Valid 8 kg -> writes exact P1 standard frame
            before = len(fake.written)
            wire = await c.set_weight(8.0, mode=p.MODE_STANDARD)
            self.assertEqual(wire, p.cmd_standard(8.0))
            self.assertEqual(fake.written[-1], wire)

            # Simulate machine now loaded -> refuse weight change
            fake.loaded = True
            c.button_loaded = True
            with self.assertRaises(PermissionError):
                await c.set_weight(9.0)
            self.assertEqual(fake.written[-1], wire)  # nothing new sent

            # Clamp 60 kg into 50 kg when unloaded again:
            fake.loaded = False
            c.button_loaded = False
            await c.set_weight(60.0, clamp=True)
            self.assertEqual(p.decode(fake.written[-1]), bytes([0x05, 0x06, 0x01, 0xF4]))  # 500 tenths = 50 kg

    async def test_load_is_disabled_by_default(self):
        fake = FakeBleakClient(None)
        async with ic.InnodigymClient("FAKE", client_obj=fake) as c:
            with self.assertRaises(PermissionError):
                await c.load_explicitly_confirmed()
            # Ensure no 05 04 frame was ever written:
            self.assertFalse(any(pl.startswith(b"\x05\x04") for pl in fake.decoded_written))

    async def test_retries_on_dropped_telemetry_requests(self):
        fake = FakeBleakClient(None, drop_first_n_telemetry=2)
        async with ic.InnodigymClient("FAKE", client_obj=fake, write_min_interval_s=0.0) as c:
            await c.get_equipment_info()
            tel = await c.poll_telemetry(retries=3, timeout=0.2)
            self.assertIsInstance(tel, p.Telemetry)
            tele_count = sum(1 for pl in fake.decoded_written if pl[:2] == b"\x09\x04")
            self.assertEqual(tele_count, 3)

    async def test_omni_auto_detect_and_readonly_poll(self):
        fake = FakeBleakClient(None, device_type=0x0023, name="OMNI")
        async with ic.InnodigymClient("FAKE", name_hint="OMNI", client_obj=fake, write_min_interval_s=0.0) as c:
            info = await c.get_equipment_info()
            self.assertEqual(c.family, core.DeviceFamily.OMNI)
            reply = await c.poll_telemetry()
            self.assertIsInstance(reply, (bytes, bytearray))
            self.assertEqual(fake.decoded_written[-1][:2], b"\x09\x14")  # first Omni poll = getMotorData 09 14 00
            # set_weight refused on Omni
            with self.assertRaises(PermissionError):
                await c.set_weight(5.0)

    async def test_button_notifications_update_load_state(self):
        fake = FakeBleakClient(None)
        async with ic.InnodigymClient("FAKE", client_obj=fake) as c:
            fake.push_notification(bytes([0x0C, 0x09, 0x03]))
            self.assertTrue(c.is_loaded)
            fake.push_notification(bytes([0x0C, 0x09, 0x02]))
            self.assertFalse(c.is_loaded)

    async def test_right_state_byte_and_button_hint_grace(self):
        fake = FakeBleakClient(None)
        async with ic.InnodigymClient("FAKE", client_obj=fake, write_min_interval_s=0.0) as c:
            await c.get_equipment_info()
            c.equipment_info.protocol_version = 21  # V6

            # Right motor loaded (P[3]=0x04) while left is unloaded (P[2]=0x02):
            pl = bytearray(fake._make_telemetry_payload())
            pl[2] = 0x02
            pl[3] = 0x04
            fake.push_notification(bytes(pl))
            self.assertIsNotNone(c.last_telemetry)
            self.assertEqual(c.last_telemetry.right_state_raw, 0x04)
            self.assertTrue(c.is_loaded)
            self.assertTrue(ic.telemetry_to_dict(c.last_telemetry)["loaded"])

            # Handle button LOAD push then a slightly stale telemetry frame (both 0x02) -> hint holds:
            fake.push_notification(bytes([0x0C, 0x09, 0x03]))
            self.assertTrue(c.is_loaded)
            stale = bytearray(fake._make_telemetry_payload())
            stale[2] = stale[3] = 0x02
            fake.push_notification(bytes(stale))
            self.assertTrue(c.is_loaded)  # not clobbered by in-flight stale poll within grace window

            # Once fresh telemetry confirms loaded, hint clears; then wire unload is honored:
            pl2 = bytearray(fake._make_telemetry_payload())
            pl2[3] = 0x04
            fake.push_notification(bytes(pl2))
            self.assertTrue(c.is_loaded)
            fake.push_notification(bytes(stale))
            self.assertFalse(c.is_loaded)

    async def test_unload_sends_05_02(self):
        fake = FakeBleakClient(None)
        async with ic.InnodigymClient("FAKE", client_obj=fake) as c:
            await c.unload()
            self.assertEqual(fake.written[-1], p.cmd_unload())


class CliParserTests(unittest.TestCase):
    def test_parser_subcommands(self):
        ap = ic.build_parser()
        a = ap.parse_args(["set-weight", "10", "-n", "P1 Plus", "-m", "eccentric", "--watch", "2"])
        self.assertEqual(a.cmd, "set-weight")
        self.assertEqual(a.weight, 10)
        self.assertEqual(a.mode, "eccentric")
        s = ap.parse_args(["scan", "--all"])
        self.assertEqual(s.cmd, "scan")


if __name__ == "__main__":
    unittest.main()
