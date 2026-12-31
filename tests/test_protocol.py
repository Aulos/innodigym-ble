"""Tests for p1_protocol against real hardware captures and native app-code outputs."""
import unittest

from innodigym_ble import protocol as p


JOE_CAPTURED_WIRES = [
    "F5 0A 00 05 06 00 32 1B 12 FA",
    "F5 0A 00 05 06 00 3C 1D 8F FA",
    "F5 0A 00 05 06 00 5A 84 24 FA",
    "F5 0B 00 05 06 00 64 75 F0 0C FA",
    "F5 09 00 0C 0B F0 04 01 FA",
    "F5 08 00 05 04 99 C2 FA",
    "F5 08 00 05 02 EE E2 FA",
    "F5 0A 00 05 08 00 64 05 B4 FA",
    "F5 0A 00 05 0A 00 96 99 65 FA",
    "F5 0A 00 05 0D 00 C8 BE 12 FA",
    "F5 0C 00 03 01 01 00 00 01 8D 53 FA",
    "F5 0C 00 03 01 01 00 00 00 79 3D FA",
    "F5 1F 00 01 00 1F 00 A8 5D CB 00 02 EE 00 14 0A 15 00 00 64 00 64 00 64 00 01 00 32 D7 33 FA",
    "F5 0F 00 09 02 00 00 00 01 00 00 00 41 95 FA",
    "F5 09 00 0C 0B 0A 87 10 FA",
    "F5 09 00 0E 00 F0 0C 9A FA",
    "F5 0A 00 D0 05 06 00 0A 05 FA",
    "F5 09 00 0C 09 03 67 56 FA",
    "F5 09 00 0C 09 02 93 38 FA",
    "F5 0A 00 D0 05 04 00 6F 90 FA",
    "F5 0A 00 D0 05 02 00 8F 69 FA",
    "F5 0A 00 D0 05 08 00 E0 25 FA",
    "F5 0A 00 D0 05 0A 00 85 B0 FA",
    "F5 0B 00 D0 05 0D 00 F0 00 A0 FA",
    "F5 0A 00 D0 03 01 00 4F 3D FA",
    "F5 0A 00 05 06 01 18 4D E2 FA",
    "F5 0A 00 05 06 01 2C 25 5A FA",
    "F5 0A 00 05 06 01 5E 8E 30 FA",
    "F5 0A 00 05 06 01 CC EC 72 FA",
    "F5 0B 00 05 06 01 F0 04 6A 8A FA",
]


class FramingTests(unittest.TestCase):
    def test_all_30_captured_wire_frames_decode_and_reencode(self):
        self.assertEqual(len(JOE_CAPTURED_WIRES), 30)
        for hx in JOE_CAPTURED_WIRES:
            wire = bytes.fromhex(hx)
            payload = p.decode(wire)  # verifies CRC on all 30 real frames
            self.assertEqual(p.encode(payload, need_split=True), wire, f"round-trip failed for {hx}")

    def test_known_request_vectors_from_hardware_mrepetto94(self):
        # Verified on physical P1 Max (Phoenix issue #610) and identical in native INNODIGYM 0.1.2
        self.assertEqual(p.cmd_equipment_info().hex(" "), "f5 07 00 01 26 d8 fa")
        self.assertEqual(p.cmd_status().hex(" "), "f5 08 00 09 02 61 57 fa")
        self.assertEqual(p.cmd_telemetry().hex(" "), "f5 08 00 09 04 16 77 fa")

    def test_weight_wire_vectors(self):
        self.assertEqual(p.cmd_standard(5.0).hex(" "), "f5 0a 00 05 06 00 32 1b 12 fa")
        self.assertEqual(p.cmd_standard(30.0).hex(" "), "f5 0a 00 05 06 01 2c 25 5a fa")
        # 50 kg = 500 = 0x01F4; byte F4 escaped to F0 04; on-wire length becomes 11 (0x0B)
        self.assertEqual(p.cmd_standard(50.0).hex(" "), "f5 0b 00 05 06 01 f0 04 6a 8a fa")
        self.assertEqual(p.cmd_eccentric(10.0).hex(" "), "f5 0a 00 05 08 00 64 05 b4 fa")
        self.assertEqual(p.cmd_chain(15.0).hex(" "), "f5 0a 00 05 0a 00 96 99 65 fa")
        self.assertEqual(p.cmd_speed(20.0).hex(" "), "f5 0a 00 05 0d 00 c8 be 12 fa")

    def test_unload_and_safe_load_guard(self):
        self.assertEqual(p.cmd_unload().hex(" "), "f5 08 00 05 02 ee e2 fa")
        with self.assertRaises(PermissionError):
            p.cmd_outage(load=True)
        # Explicitly confirmed output matches VT Fit's load frame observed on wire:
        self.assertEqual(p.cmd_outage(load=True, confirm_load=True).hex(" "), "f5 08 00 05 04 99 c2 fa")

    def test_volume_query_crc_escaping(self):
        # 0C 0B -> CRC is 0x04F4; F4 escaped to F0 04, on-wire length 9
        self.assertEqual(p.cmd_volume_query().hex(" "), "f5 09 00 0c 0b f0 04 01 fa")

    def test_escape_boundary_ef_not_escaped_f0_escaped(self):
        # Native ARM encryptCmd result: payload f5 fa f0 ef 9c -> wire:
        # f5 0e 00 f0 05 f0 0a f0 00 ef 9c e0 74 fa
        out = p.encode(bytes([0xF5, 0xFA, 0xF0, 0xEF, 0x9C]), need_split=True)
        self.assertEqual(out.hex(" "), "f5 0e 00 f0 05 f0 0a f0 00 ef 9c e0 74 fa")
        self.assertEqual(p.decode(out), bytes([0xF5, 0xFA, 0xF0, 0xEF, 0x9C]))

    def test_need_split_false_matches_native_output(self):
        out = p.encode(bytes([0x05, 0x06, 0x01, 0xF4]), need_split=False)
        self.assertEqual(out.hex(" "), "f5 0a 00 05 06 01 f4 6a 8a fa")
        self.assertEqual(p.decode(out), bytes([0x05, 0x06, 0x01, 0xF4]))

    def test_decoder_handles_both_wire_len_conventions_from_firmware(self):
        # Machine ACK frames observed with pre-escape length byte (0x0A) inside 11-byte escaped wire frame:
        self.assertEqual(
            p.unescape_frame(bytes.fromhex("F5 0B 00 D0 05 0D 00 F0 00 A0 FA")).hex(" "),
            "f5 0a 00 d0 05 0d 00 f0 a0 fa",
        )
        self.assertEqual(
            p.unescape_frame(bytes.fromhex("F5 0A 00 D0 05 0D 00 F0 00 A0 FA")).hex(" "),
            "f5 0a 00 d0 05 0d 00 f0 a0 fa",
        )

    def test_rejects_corrupted_crc_and_bad_tail(self):
        with self.assertRaises(ValueError):
            p.decode(bytes.fromhex("F5 0A 00 05 06 00 33 1B 12 FA"))
        bad_tail = bytearray(bytes.fromhex("F5 08 00 09 04 16 77 FA"))
        bad_tail[-1] = 0xFB
        with self.assertRaises(ValueError):
            p.decode(bytes(bad_tail))


class CommandVariantTests(unittest.TestCase):
    def test_0_1_2_hardcoded_variants(self):
        self.assertEqual(p.cmd_gear(version="0.1.2").hex(" "), "f5 0a 00 05 0c 00 02 bc 2f fa")
        self.assertEqual(p.cmd_gear(5, version="vtfit").hex(" "), "f5 0a 00 05 0c 00 05 3f 61 fa")
        # verify vtfit gear formula & round-trip:
        self.assertEqual(p.decode(p.cmd_gear(5, version="vtfit")), bytes([0x05, 0x0C, 0x00, 0x05]))
        self.assertEqual(p.cmd_volume_set(version="0.1.2").hex(" "), "f5 09 00 0c 0d 02 16 54 fa")
        self.assertEqual(p.decode(p.cmd_volume_set(7)), bytes([0x0C, 0x0D, 7]))

    def test_unit_setting_captured_vectors(self):
        self.assertEqual(p.cmd_unit(pounds=True).hex(" "), "f5 0c 00 03 01 01 00 00 01 8d 53 fa")
        self.assertEqual(p.cmd_unit(pounds=False).hex(" "), "f5 0c 00 03 01 01 00 00 00 79 3d fa")


class EquipmentInfoTests(unittest.TestCase):
    def test_joe_p1_max_info_frame(self):
        wire = bytes.fromhex(JOE_CAPTURED_WIRES[12])
        info = p.parse_equipment_info(p.decode(wire))
        self.assertEqual(info.device_type, 0x001F)
        self.assertEqual(info.brand_code, 0x00A8)
        self.assertEqual(info.device_code, 0x5DCB)
        self.assertEqual(info.max_weight_tenths, 0x02EE)
        self.assertAlmostEqual(info.max_weight_kg, 75.0)
        self.assertEqual(info.min_weight_tenths, 0x0014)
        self.assertAlmostEqual(info.min_weight_kg, 2.0)
        self.assertEqual(info.byte_p12, 0x0A)
        self.assertEqual(info.protocol_version, 0x15)  # 21 > 5 -> V6 telemetry
        self.assertTrue(info.uses_v6_telemetry)


class TelemetryTests(unittest.TestCase):
    PAYLOAD = bytes.fromhex(
        "09 04 04 04 06 06 00 00 00 32 00 32 00 32 00 32 00 0d 00 15 16 12 01 89 00 02 00 13 00 00 00 35 00 00"
    )

    def test_v6_real_frame_fields_match_hardware_and_native_code(self):
        wire = p.encode(self.PAYLOAD)
        F = p.unescape_frame(wire)
        self.assertEqual(len(self.PAYLOAD), 34)
        # Full unescaped frame length is 40 (mrepetto94 reported 40 bytes after unescaping)
        self.assertEqual(len(F), 40)
        t = p.parse_telemetry(p.decode(wire), protocol_version=0x15)
        self.assertEqual(t.left_state_raw, 0x04)
        self.assertTrue(t.loaded_left)
        self.assertEqual(t.mode, 0x06)
        self.assertEqual(t.mode_name, "standard")
        # Cross-checked wire fields (josephcoz hardware-verified):
        self.assertEqual(t.wire_set_kg_l, 5.0)
        self.assertEqual(t.wire_set_kg_r, 5.0)
        self.assertEqual(t.wire_force_kg_l, 5.0)
        self.assertEqual(t.wire_force_kg_r, 5.0)
        self.assertEqual(t.wire_reps_l, 13)
        self.assertEqual(t.wire_reps_r, 21)
        self.assertEqual(t.wire_pos_l, 0x0189)
        self.assertEqual(t.wire_pos_r, 2)
        # App PowerAdvancedData fields verified via native ARM execution:
        self.assertEqual(t.left_count, 13)          # leftCount slot 0x137
        self.assertEqual(t.right_count, 21)         # rightCount slot 0x13b
        self.assertEqual(t.left_frequency, 22)       # leftFrequency slot 0x13f (P[20] = 0x16)
        self.assertEqual(t.right_frequency, 18)      # rightFrequency slot 0x143 (P[21] = 0x12)
        self.assertEqual(t.left_length, 0x0189)      # leftLength slot 0x147
        self.assertEqual(t.right_length, 2)          # rightLength slot 0x14b
        self.assertEqual(t.field_14f, 0x0013)        # 0x14f = 19 (BE16 P[26..27])
        self.assertEqual(t.left_force_15b, 50)       # 0x15b = 50 tenths (BE16 P[12..13])
        self.assertEqual(t.velocity_15f, 53)         # 0x15f = 53 (BE16 P[30..31] = 0x0035)
        self.assertEqual(t.set_weight_l_tenths_153, 50)  # 0x153 gets P[8..9] in standard mode

    def test_vendor_signed_velocity_quirk(self):
        self.assertEqual(p.llz_signed16_vendor(0x0035), 53)
        self.assertEqual(p.llz_signed16_vendor(0x7FFF), 32767)
        self.assertEqual(p.llz_signed16_vendor(0x8000), -32767)
        self.assertEqual(p.llz_signed16_vendor(0xFFFF), 0)
        self.assertEqual(p.llz_signed16_vendor(0xFF9C), -99)

    def test_mode_mapping_table(self):
        self.assertEqual(p.llz_mode_from_byte(0x06), p.MODE_STANDARD)
        self.assertEqual(p.llz_mode_from_byte(0x08), p.MODE_ECCENTRIC)
        self.assertEqual(p.llz_mode_from_byte(0x0A), p.MODE_CHAIN)
        self.assertEqual(p.llz_mode_from_byte(0x0C), p.MODE_GEAR)
        self.assertEqual(p.llz_mode_from_byte(0x0D), p.MODE_SPEED)
        self.assertEqual(p.llz_mode_from_byte(0x99), p.MODE_STANDARD)


class ScanClassificationTests(unittest.TestCase):
    def test_p1_max_manufacturer_matching(self):
        # josephcoz P1 Max: company 0x912F, payload 00 1F 00 A8 5D CB
        m = p.classify_advertisement("P1 MAX", {0x912F: bytes.fromhex("00 1F 00 A8 5D CB")})
        self.assertTrue(m.matched, m.reason)
        self.assertEqual(m.device_type, 0x001F)
        self.assertEqual(m.rh_device_type, "powerBoard")
        self.assertEqual(m.brand, 0x00A8)

    def test_p1_plus_name_override(self):
        # Name exactly "P1 Plus" forces type=31, brand=168 (0xA8), serial/code=24025 (0x5DD9)
        m = p.classify_advertisement("P1 Plus", {0x912F: bytes.fromhex("00 21 00 A8 5D CB")})
        self.assertTrue(m.matched)
        self.assertEqual(m.device_type, 31)
        self.assertEqual(m.brand, 168)
        self.assertEqual(m.serial_or_code, 24025)
        self.assertEqual(m.rh_device_type, "powerBoard")

    def test_rejects_wrong_company_id(self):
        m = p.classify_advertisement("P1 MAX", {0x1234: bytes.fromhex("00 1F 00 A8 5D CB")})
        self.assertFalse(m.matched)


if __name__ == "__main__":
    unittest.main()
