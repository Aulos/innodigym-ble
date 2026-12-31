"""Innodigym P1 series (Lite / Plus / Max) Bluetooth LE protocol reference.

Derived by static reverse engineering of:
  * VT Fit Android 1.3.3 (build 26082002, package com.renhesports.rh_fitness_flutter), arm64-v8a
  * INNODIGYM Android 0.1.2 (versionCode 26111901, package com.innodigym.power), armeabi-v7a
  * INNODIGYM Android 0.0.10 (versionCode 26092702), arm64-v8a
Cross-checked against hardware captures from josephcoz/innodigym (P1 Max) and
9thLevelSoftware/Project-Phoenix-MP issue #610 (mrepetto94, P1 Max).

SAFETY:
  * The motor can pull up to 75 kg per cable on P1 Max. Sending load (`05 04`) turns
    resistance ON. This module NEVER builds load frames unless explicitly enabled
    via `cmd_outage(load=True, confirm_load=True)`.
  * OTA/bootloader commands (`0xD1`, `0xD3`, `0xD5`, `0xD7`) and device binding/recode
    (`02 00 1F ...`) / reboot (`0C 00`) are intentionally NOT provided as builders
    (documented in INNODIGYM_P1_BLE_PROTOCOL.md only).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

# ---------------------------------------------------------------------------
# BLE GATT / advertisement constants (observed on hardware + static app code)
# ---------------------------------------------------------------------------
GATT_SERVICE_SHORT = "FFF0"
GATT_NOTIFY_SHORT = "FFF1"          # notify: machine -> client
GATT_WRITE_SHORT = "FFF2"           # write-without-response: client -> machine
GATT_RADIO_FW_SHORT = "FFF3"        # read: ASCII radio firmware string, e.g. "WLT3266_R22_V227.02.21\0"
HEART_RATE_SERVICE_SHORT = "180D"   # advertised (HR peripheral / HRM related; not part of control stream)

def full_128_uuid(short_hex: str) -> str:
    s = short_hex.lower()
    if len(s) == 4:
        return f"0000{s}-0000-1000-8000-00805f9b34fb"
    return s

SERVICE_UUID = full_128_uuid(GATT_SERVICE_SHORT)
NOTIFY_UUID = full_128_uuid(GATT_NOTIFY_SHORT)
WRITE_UUID = full_128_uuid(GATT_WRITE_SHORT)
RADIO_FW_UUID = full_128_uuid(GATT_RADIO_FW_SHORT)

# Advertisement manufacturer company IDs accepted by VT Fit / INNODIGYM scan logic:
# first manufacturerData map entry is serialized as BE16(company_id) + payload bytes.
COMPANY_IDS = (0x912F, 0xCB90)
SCAN_SERVICE_FILTERS = ("FFF0", "1826")  # PowerModel.startScan withServices = [Guid("FFF0"), Guid("1826")]
P1_PLUS_ADVERTISED_NAME = "P1 Plus"      # exact platformName special case in ScanDeviceTools.checkRHDeviceInfo

# RHDeviceType enum int values (custom enum int field):
RH_TYPE_OLD_30 = 30        # old_30_type (0x001E)
RH_TYPE_POWER_BOARD = 31   # powerBoard  (0x001F) - P1 cable gym family
RH_TYPE_TRAIN_BENCH = 32   # trainBench  (0x0020)
RH_TYPE_SOFT_POWER = 33    # softPower   (0x0021)
RH_TYPE_POWER_ADVANCED = 35  # powerAdvanced (0x23) - LMJ / X1 Pro (different command set!)

# PowerModel (P1 cable gym model class) accepts scan results whose RHDeviceType is in:
POWER_MODEL_DEVICE_TYPES = frozenset({RH_TYPE_OLD_30, RH_TYPE_POWER_BOARD, RH_TYPE_TRAIN_BENCH, RH_TYPE_SOFT_POWER})

# Wire sport mode byte values (P[4] in V6 telemetry / LLZPowerMode.fromInt mapping, verified):
MODE_STANDARD = 0x06   # HengLi (constant force / standard)
MODE_ECCENTRIC = 0x08  # LiXin (eccentric)
MODE_CHAIN = 0x0A      # TanLi (chain / spring mode)
MODE_GEAR = 0x0C       # gear mode
MODE_SPEED = 0x0D      # Speed (isokinetic) mode

MODE_NAMES = {
    MODE_STANDARD: "standard",
    MODE_ECCENTRIC: "eccentric",
    MODE_CHAIN: "chain",
    MODE_GEAR: "gear",
    MODE_SPEED: "speed",
}


def llz_mode_from_byte(b: int) -> int:
    """LLZPowerMode.fromInt mapping (verified from disassembly).

    0x06, 0x08, 0x0A, 0x0C, 0x0D map to distinct modes; everything else falls back to 0x06 (standard).
    """
    return b if b in MODE_NAMES else MODE_STANDARD


# ---------------------------------------------------------------------------
# Framing: CRC-16, escaping, encoding and decoding
# ---------------------------------------------------------------------------
HEAD = 0xF5
TAIL = 0xFA
ESC = 0xF0
CRC_POLY_REFLECTED = 0xA327  # catalogue poly 0xE4C5, refin/refout=true, init=0xFFFF, xorout=0


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ CRC_POLY_REFLECTED if (crc & 1) else (crc >> 1)
    return crc & 0xFFFF


def encode(payload: bytes, need_split: bool = True) -> bytes:
    """Frame a payload (opcodes/params, without F5/len/CRC/FA) for writing to FFF2.

    Matches CrcTools.encryptCmd byte-for-byte (verified by executing the app's ARM code):
      * CRC computed over unescaped F5 + unescaped_total_len(LE) + payload.
      * need_split=True: interior bytes >= 0xF0 (high nibble 0xF) become F0, (b & 0x0F);
        byte 0 (F5) and last byte (FA) are never escaped. Index 1 of final on-wire frame
        is rewritten to ON-WIRE frame length; index 2 stays 0 (for frames < 256 B).
      * need_split=False: no byte escaping; byte 1 is frame length; used by vendor for
        fixed strings / device code frames (`0C 03`, `0C 06`, `02 00 1F ...`).
    """
    payload = bytes(payload)
    total_unescaped = len(payload) + 6
    L = bytearray([HEAD, total_unescaped & 0xFF, (total_unescaped >> 8) & 0xFF]) + bytearray(payload)
    crc = crc16(bytes(L))
    L += bytes([crc & 0xFF, (crc >> 8) & 0xFF, TAIL])

    if need_split:
        out = bytearray()
        for i, b in enumerate(L):
            if i == 0 or i == len(L) - 1 or (b >> 4) != 0xF:
                out.append(b)
            else:
                out.append(ESC)
                out.append(b & 0x0F)
    else:
        out = bytearray(L)
    if len(out) > 255:
        raise ValueError("frame length exceeds vendor single-byte length implementation")
    out[1] = len(out) & 0xFF
    return bytes(out)


def unescape_frame(wire: bytes) -> bytes:
    """Decode one on-wire frame into the unescaped full frame F (F5 .. FA) and verify CRC.

    Mirrors CrcTools.receiveDecodeCmd + CrcTools.checkCRC (executed natively in verification):
      * Unescapes from index 2 onward (preserving the unescaped length_hi at position 2).
      * Rewrites index 1 to the unescaped total frame length.
      * Verifies CRC-16 (LE) over F[:-3] (F5 + len_lo(unescaped) + len_hi + payload)
        against the two bytes before FA.
    """
    w = bytes(wire)
    if len(w) < 7 or w[0] != HEAD or w[-1] != TAIL:
        raise ValueError(f"not an F5..FA frame of >=7 bytes: {w.hex(' ')}")

    body = bytearray()
    i = 2
    while i < len(w) - 1:
        cur = w[i]
        if i + 1 < len(w) - 1:
            nxt = w[i + 1]
            if cur == ESC and nxt < 0xF0:
                body.append(cur | nxt)
                i += 2
                continue
        body.append(cur)
        i += 1
    body.append(w[-1])  # trailing FA

    # Insert F5 at index 0, then insert new length at index 1 (total unescaped length):
    body.insert(0, w[0])
    unescaped_total_len = len(body) + 1
    body.insert(1, unescaped_total_len & 0xFF)
    F = bytes(body)

    if len(F) < 7:
        raise ValueError("unescaped frame too short")
    expected_crc = int.from_bytes(F[-3:-1], "little")
    calc_crc = crc16(F[:-3])
    if calc_crc != expected_crc:
        raise ValueError(f"CRC mismatch: calc {calc_crc:04x} != frame {expected_crc:04x}")
    return F


def decode(wire: bytes) -> bytes:
    """Return just the payload (between len bytes and CRC bytes) after CRC verification."""
    F = unescape_frame(wire)
    return F[3:-3]


def extract_frames_from_notify(buf: bytearray) -> Iterator[bytes]:
    """Yield complete on-wire frames from a rolling notification bytearray (mutates buf).

    Vendor control frames do not escape F5 or the trailing FA, so boundaries are F5..FA.
    """
    while True:
        try:
            start = buf.index(HEAD)
        except ValueError:
            buf.clear()
            return
        if start > 0:
            del buf[:start]
        try:
            end = buf.index(TAIL, 1)
        except ValueError:
            return
        frame = bytes(buf[: end + 1])
        del buf[: end + 1]
        yield frame


# ---------------------------------------------------------------------------
# Client -> machine commands (payload builders + framed wire bytes)
# ---------------------------------------------------------------------------
def cmd_equipment_info() -> bytes:
    """Request equipment info (opcode 0x01). Verified wire: F5 07 00 01 26 D8 FA."""
    return encode(bytes([0x01]))


def cmd_status() -> bytes:
    """Request equipment status (09 02). Verified wire: F5 08 00 09 02 61 57 FA."""
    return encode(bytes([0x09, 0x02]))


def cmd_telemetry() -> bytes:
    """Request telemetry / sport data (09 04). Verified wire: F5 08 00 09 04 16 77 FA."""
    return encode(bytes([0x09, 0x04]))


def cmd_weight_mode(mode: int, weight_kg: float) -> bytes:
    """Set mode and weight (P1 LLZ PowerCommands).

    Modes:
      0x06 Standard (HengLi), 0x08 Eccentric (LiXin), 0x0A Chain/Spring (TanLi), 0x0D Speed (isokinetic).
      For Gear mode (0x0C) use cmd_gear().
    Weight is big-endian 16-bit count of 0.1 kg per cable: value = int(weight_kg * 10).
    Only set weight/mode when unloaded; allow range is reported by equipment info
    (P1 Max observed min 2.0 kg, max 75.0 kg per cable).
    """
    if mode not in (MODE_STANDARD, MODE_ECCENTRIC, MODE_CHAIN, MODE_SPEED):
        raise ValueError(f"use cmd_gear for gear mode or valid P1 mode; got {mode:#x}")
    tenths = int(weight_kg * 10)
    if not (0 <= tenths <= 0xFFFF):
        raise ValueError("weight out of 16-bit 0.1 kg range")
    return encode(bytes([0x05, mode, (tenths >> 8) & 0xFF, tenths & 0xFF]))


def cmd_standard(weight_kg: float) -> bytes:
    return cmd_weight_mode(MODE_STANDARD, weight_kg)


def cmd_eccentric(weight_kg: float) -> bytes:
    return cmd_weight_mode(MODE_ECCENTRIC, weight_kg)


def cmd_chain(weight_kg: float) -> bytes:
    return cmd_weight_mode(MODE_CHAIN, weight_kg)


def cmd_speed(weight_kg: float) -> bytes:
    return cmd_weight_mode(MODE_SPEED, weight_kg)


def cmd_gear(gear: int = 2, version: str = "0.1.2") -> bytes:
    """Gear mode command (`05 0C`).

    INNODIGYM 0.1.2's getGearCMD() is hardcoded to `[05 0C 00 02]` (parameter ignored).
    VT Fit 1.3.3's getGearCMD(gear) builds `[05 0C 00 gear]`.
    """
    if version == "0.1.2":
        return encode(bytes([0x05, 0x0C, 0x00, 0x02]))
    if not (0 <= gear <= 0xFF):
        raise ValueError("gear byte out of range")
    return encode(bytes([0x05, 0x0C, 0x00, gear]))


def cmd_outage(load: bool = False, confirm_load: bool = False) -> bytes:
    """Unload (`05 02`, default) or Load (`05 04`).

    SAFETY: `load=True` turns motor resistance ON. It is blocked unless BOTH `load=True`
    and `confirm_load=True` are passed explicitly. The vendor's own safety practice
    (and third-party clients) is to let the user load via the physical handle button.
    """
    if load:
        if not confirm_load:
            raise PermissionError(
                "Load (05 04) turns motor resistance on. Refusing to build load frame without confirm_load=True."
            )
        return encode(bytes([0x05, 0x04]))
    return encode(bytes([0x05, 0x02]))


def cmd_unload() -> bytes:
    """Unload / stop resistance (payload 05 02). Verified wire: F5 08 00 05 02 EE E2 FA."""
    return encode(bytes([0x05, 0x02]))


def cmd_volume_query() -> bytes:
    """Query buzzer volume (`0C 0B`). Verified wire: F5 09 00 0C 0B F0 04 01 FA."""
    return encode(bytes([0x0C, 0x0B]))


def cmd_volume_set(volume: int = 2, version: str = "vtfit") -> bytes:
    """Volume control (`0C 0D vv`). VT Fit parameterizes `vv`; INNODIGYM 0.1.2 hardcodes `02`."""
    if version == "0.1.2":
        return encode(bytes([0x0C, 0x0D, 0x02]))
    if not (0 <= volume <= 0xFF):
        raise ValueError("volume byte out of range")
    return encode(bytes([0x0C, 0x0D, volume]))


def cmd_unit(pounds: bool = False) -> bytes:
    """Unit setting captured on wire: `03 01 01 00 00 uu` (uu=0 kg, uu=1 lb).

    WARNING: settings command; vendor settings are never needed for read-only telemetry.
    Wire lb: F5 0C 00 03 01 01 00 00 01 8D 53 FA; kg: ... 00 79 3D FA (captured from VT Fit).
    """
    return encode(bytes([0x03, 0x01, 0x01, 0x00, 0x00, 1 if pounds else 0]))


def cmd_device_config_vtfit(a: int, b: int, c: int, flag: bool) -> bytes:
    """VT Fit 1.3.3 getDeviceConfig(a, b, c, flag) -> [03, 01, a, b, c, 0 if flag else 1].

    INNODIGYM 0.1.2 getDeviceConfig() instead emits fixed `[03, 01, 00, 00, 00, 00]`.
    Parameter meanings beyond the observed unit frame are not fully hardware-validated.
    """
    for v in (a, b, c):
        if not (0 <= v <= 0xFF):
            raise ValueError("config byte out of range")
    last = 0 if flag else 1
    return encode(bytes([0x03, 0x01, a, b, c, last]))


# ---------------------------------------------------------------------------
# Machine -> client decoders
# Use payload offsets P[k] (P[0] = opcode byte at full unescaped frame F[3]).
# Full unescaped frame indices F are given in comments: F[k] == P[k-3].
# ---------------------------------------------------------------------------
def be16(b: bytes | bytearray | list[int], i: int) -> int:
    return (int(b[i]) << 8) | int(b[i + 1])


def llz_signed16_vendor(u: int) -> int:
    """Signed conversion used by V6 speed/velocity field 0x15f (verified native ARM run).

    For u <= 0x7FFF returns u; for u > 0x7FFF the app inverts bits in a 16-char binary
    string, int.parse(radix:2), and negates -> -(0xFFFF - u) == u - 65535.
    (One's-complement negation: off by +1 from standard two's-complement int16!)
    """
    return u if u <= 0x7FFF else (u - 65535)


@dataclass
class EquipmentInfo:
    raw_payload: bytes
    device_type: int          # P[1..2] BE16: 0x001F = 31 on P1 Max (powerBoard); 30/32/33 also in P1 filter
    brand_code: int           # P[3..4] BE16: 0x00A8 (168) on P1 Max
    device_code: int          # P[5..6] BE16: e.g. 0x5DCB
    byte_p7: int              # P[7]: -> PowerAdvancedData field 0x173 (meaning unknown)
    max_weight_tenths: int    # P[8..9] BE16: 0.1 kg units (750 -> 75.0 kg on P1 Max)
    min_weight_tenths: int    # P[10..11] BE16: 0.1 kg units (20 -> 2.0 kg on P1 Max)
    byte_p12: int             # P[12]: -> PowerAdvancedData field 0x167 (0x0A = 10 on Joe's unit; candidate volume/config byte)
    protocol_version: int     # P[13]: -> PowerAdvancedData 64-bit field 0x3b; >5 selects V6 telemetry

    @property
    def max_weight_kg(self) -> float:
        return self.max_weight_tenths / 10.0

    @property
    def min_weight_kg(self) -> float:
        return self.min_weight_tenths / 10.0

    @property
    def uses_v6_telemetry(self) -> bool:
        return self.protocol_version > 5


def parse_equipment_info(frame_or_payload: bytes) -> EquipmentInfo:
    """Parse `01` equipment info reply (accepts payload bytes starting with 01 or full unescaped frame F5)."""
    b = bytes(frame_or_payload)
    if len(b) >= 4 and b[0] == HEAD:
        b = b[3:-3]  # full unescaped frame -> payload
    if len(b) < 14 or b[0] != 0x01:
        raise ValueError(f"expected equipment info payload (>=14 bytes, opcode 01), got {b.hex(' ')}")
    return EquipmentInfo(
        raw_payload=b,
        device_type=be16(b, 1),       # F[4..5]
        brand_code=be16(b, 3),        # F[6..7]
        device_code=be16(b, 5),       # F[8..9]
        byte_p7=b[7],                 # F[10]
        max_weight_tenths=be16(b, 8), # F[11..12]
        min_weight_tenths=be16(b, 10),# F[13..14]
        byte_p12=b[12],               # F[15]
        protocol_version=b[13],       # F[16]
    )


@dataclass
class Telemetry:
    raw_payload: bytes
    protocol_version: int  # caller-supplied version from EquipmentInfo (default 6 = V6 layout)

    # Decoded fields (names chosen from PowerAdvancedData keys / verified byte sources)
    left_state_raw: int = 0        # V6: P[2]; Legacy: P[2]
    right_state_raw: Optional[int] = None  # V6: P[3] right load state (0x02 unloaded / 0x04 loaded); None if unknown/legacy
    mode_byte_left: int = 0        # P[4] (mode enum source in V6; raw byte into 0x33 in Legacy)
    mode_byte_secondary: int = 0   # V6: P[7] (into 0x33); Legacy: P[5] (LLZPowerMode.fromInt source)
    mode: int = MODE_STANDARD      # normalized mode byte via llz_mode_from_byte
    mode_name: str = "standard"

    left_count: int = 0            # V6: BE16 P[16..17] into 0x137 (leftCount; 13 on test vector)
    right_count: int = 0           # V6: BE16 P[18..19] into 0x13b (rightCount; 21 on test vector)
    left_frequency: int = 0        # V6: byte P[20] into 0x13f (leftFrequency; 22 on test vector)
    right_frequency: int = 0       # V6: byte P[21] into 0x143 (rightFrequency; 18 on test vector)
    left_length: int = 0           # V6: BE16 P[22..23] into 0x147 (leftLength / position; 393 on test vector)
    right_length: int = 0          # V6: BE16 P[24..25] into 0x14b (rightLength / position; 2 on test vector)
    field_14f: int = 0             # V6: BE16 P[26..27] into 0x14f (19 on test vector; L speed/power word)
    left_force_15b: int = 0        # V6: BE16 P[12..13] into 0x15b (50 tenths = 5.0 kg on test vector)
    velocity_15f: int = 0          # V6 & Legacy: vendor signed BE16 P[30..31] into 0x15f (53 on test vector)

    set_weight_l_tenths_153: Optional[int] = None  # V6: P[8..9] stored into 0x153 for modes 0x06/0x08/0x0D

    # Legacy (protocol_version <= 5) specific mapped slots (0.1.2 _handleDeviceData verified):
    legacy_slots: Dict[str, int] = field(default_factory=dict)

    # Hardware-observed wire offsets from josephcoz P1 Max (V6 firmware) captures. Validated on V6
    # protocol (>5); on pre-V6 firmware verify against hardware before relying on these offsets.
    # Kept alongside app struct mapping
    # so callers can use cross-validated wire offsets directly):
    wire_set_kg_l: float = 0.0     # BE16 P[8..9] / 10
    wire_set_kg_r: float = 0.0     # BE16 P[10..11] / 10
    wire_force_kg_l: float = 0.0   # BE16 P[12..13] / 10
    wire_force_kg_r: float = 0.0   # BE16 P[14..15] / 10
    wire_reps_l: int = 0           # BE16 P[16..17] (13 on Joe's frame)
    wire_reps_r: int = 0           # BE16 P[18..19] (21 on Joe's frame)
    wire_pos_l: int = 0            # BE16 P[22..23] (0x0189 = 393 on Joe's frame)
    wire_pos_r: int = 0            # BE16 P[24..25] (2 on Joe's frame)
    wire_vel_raw_u16: int = 0      # BE16 P[30..31]

    @property
    def loaded_left(self) -> bool:
        return self.left_state_raw == 0x04

    @property
    def loaded_any(self) -> bool:
        """True when left/primary or right load state byte reports loaded (0x04)."""
        return self.left_state_raw == 0x04 or self.right_state_raw == 0x04


def parse_telemetry(frame_or_payload: bytes, protocol_version: Optional[int] = None) -> Telemetry:
    """Parse `09 04` telemetry (V6 if protocol_version > 5, else Legacy).

    Accepts either payload (starting with `09 04`) or full unescaped frame F5...
    Default protocol_version is 6 (all P1 Max units captured in the wild report > 5).
    Pass `protocol_version=info.protocol_version` from the most recent `01` equipment-info reply.
    """
    b = bytes(frame_or_payload)
    if len(b) >= 4 and b[0] == HEAD:
        # full unescaped frame: slice payload between len(2) and crc(2)+FA(1)
        b = b[3:-3]
    if len(b) < 2 or b[0] != 0x09 or b[1] != 0x04:
        raise ValueError(f"expected 09 04 telemetry, got {b[:8].hex(' ')}")

    ver = 6 if protocol_version is None else protocol_version
    # Full-frame view F with F[3] = P[0]; pad if shorter than typical 34-byte payload to read indices safely
    P = list(b)
    if len(P) < 34:
        raise ValueError(f"telemetry payload shorter than 34 bytes ({len(P)})")

    # Cross-validated wire fields (observed by josephcoz on P1 Max + mrepetto94 v6 offsets):
    t = Telemetry(
        raw_payload=bytes(P),
        protocol_version=ver,
        wire_set_kg_l=be16(P, 8) / 10.0,
        wire_set_kg_r=be16(P, 10) / 10.0,
        wire_force_kg_l=be16(P, 12) / 10.0,
        wire_force_kg_r=be16(P, 14) / 10.0,
        wire_reps_l=be16(P, 16),
        wire_reps_r=be16(P, 18),
        wire_pos_l=be16(P, 22),
        wire_pos_r=be16(P, 24),
        wire_vel_raw_u16=be16(P, 30),
    )

    # Exact app parser mapping (verified by executing 0.1.2 _handleDeviceData_V6 / _handleDeviceData):
    t.left_state_raw = P[2]  # F[5] -> slot 0x133
    if ver > 5 and len(P) > 3 and P[3] in (0x02, 0x04):
        t.right_state_raw = P[3]  # F[6] right load state (V6)
    if ver > 5:
        t.mode_byte_left = P[4]
        t.mode = llz_mode_from_byte(P[4])
        t.mode_name = MODE_NAMES[t.mode]
        t.mode_byte_secondary = P[7]  # F[10] -> slot 0x33
        t.left_count = be16(P, 16)   # F[19..20] -> 0x137 leftCount
        t.right_count = be16(P, 18)  # F[21..22] -> 0x13b rightCount
        t.left_frequency = P[20]     # F[23] -> 0x13f leftFrequency
        t.right_frequency = P[21]    # F[24] -> 0x143 rightFrequency
        t.left_length = be16(P, 22)  # F[25..26] -> 0x147 leftLength
        t.right_length = be16(P, 24) # F[27..28] -> 0x14b rightLength
        t.field_14f = be16(P, 26)    # F[29..30] -> 0x14f
        t.left_force_15b = be16(P, 12)  # F[15..16] -> 0x15b
        t.velocity_15f = llz_signed16_vendor(be16(P, 30))  # F[33..34] -> 0x15f
        if t.mode in (MODE_STANDARD, MODE_ECCENTRIC, MODE_SPEED):
            t.set_weight_l_tenths_153 = be16(P, 8)  # P[8..9] -> 0x153 (empirically verified)
    else:
        # Legacy _handleDeviceData verified mapping:
        t.mode_byte_left = P[4]      # F[7] -> slot 0x33 raw byte
        t.mode_byte_secondary = P[5]
        t.mode = llz_mode_from_byte(P[5])  # Legacy feeds P[5] (F[8]) to LLZPowerMode.fromInt
        t.mode_name = MODE_NAMES[t.mode]
        t.left_count = be16(P, 16)   # app stores into 0x14b in legacy (keep logical left_count also at wire pos)
        t.right_count = be16(P, 18)  # app stores into 0x14f in legacy
        t.left_length = be16(P, 14)  # app slot 0x147 gets P[14..15] in legacy
        t.right_length = be16(P, 16) # app slot 0x14b gets P[16..17] in legacy
        t.field_14f = be16(P, 18)    # app slot 0x14f gets P[18..19] in legacy
        t.left_force_15b = be16(P, 26)  # app slot 0x15b gets P[26..27] in legacy
        t.velocity_15f = llz_signed16_vendor(be16(P, 30))
        t.legacy_slots = {
            "slot_0x137_from_P8_9": be16(P, 8),
            "slot_0x13b_from_P10_11": be16(P, 10),
            "slot_0x13f_from_byte_P12": P[12],
            "slot_0x143_from_byte_P13": P[13],
            "slot_0x147_from_P14_15": be16(P, 14),
            "slot_0x14b_from_P16_17": be16(P, 16),
            "slot_0x14f_from_P18_19": be16(P, 18),
            "slot_0x15b_from_P26_27": be16(P, 26),
        }
    return t


# ---------------------------------------------------------------------------
# Advertisement / scan model recognition (ScanDeviceTools logic)
# ---------------------------------------------------------------------------
@dataclass
class ScanMatch:
    matched: bool
    reason: str = ""
    device_type: int = 0
    rh_device_type: Optional[str] = None
    brand: int = 0
    serial_or_code: int = 0


def classify_advertisement(platform_name: str, manufacturer_data: Dict[int, bytes], allowed_types=POWER_MODEL_DEVICE_TYPES) -> ScanMatch:
    """Emulate ScanDeviceTools.checkRHDeviceInfo's P1 classification logic.

    1. Takes the first manufacturerData entry `manufacturerData[first_key]`.
    2. Tools.parseManufacturerData builds B = BE16(company_id) + payload bytes (2-byte company padded).
    3. Requires len(B) > 7 and BE16(B[0..1]) in {0x912F, 0xCB90}.
    4. type_word = BE16(B[2..3]); RHDeviceType.fromInt(type_word) (30/31 -> powerBoard, 32 -> trainBench, 33 -> softPower).
       brand word = BE16(B[4..5]); code/serial word = BE16(B[6..7]).
    5. Special case: if platform_name == "P1 Plus" (exact string):
         type = 31, brand = 168 (0xA8), code/serial = 24025 (0x5DD9), and RHDeviceType = powerBoard (forced).
    """
    if not manufacturer_data:
        return ScanMatch(False, "no manufacturer data")
    first_key = next(iter(manufacturer_data))
    payload = list(manufacturer_data[first_key])
    cid = first_key & 0xFFFF
    B = [(cid >> 8) & 0xFF, cid & 0xFF] + payload
    if len(B) <= 7:
        return ScanMatch(False, f"manufacturer list too short ({len(B)} <= 7)")

    company = (B[0] << 8) | B[1]
    type_word = (B[2] << 8) | B[3]
    brand = (B[4] << 8) | B[5]
    serial = (B[6] << 8) | B[7]

    def rh_from_int(n: int) -> Tuple[str, int]:
        # Returns (enum_name, RHDeviceType.value). Verified from RHDeviceType.fromInt + objs.txt:
        # both 30 (0x1E) and 31 (0x1F) return the `powerBoard` enum instance (value 31).
        if n == 5:
            return ("vibration", 5)
        if n == 6:
            return ("walking", 6)
        if n == 7:
            return ("running", 7)
        if n in (30, 31):
            return ("powerBoard", 31)
        if n == 32:
            return ("trainBench", 32)
        if n == 33:
            return ("softPower", 33)
        if n == 35:
            return ("powerAdvanced", 35)
        return ("unknown", -1)

    rh_name, rh_enum_val = rh_from_int(type_word)

    if platform_name == P1_PLUS_ADVERTISED_NAME:
        type_word = 31
        brand = 168       # 0xA8
        serial = 24025    # 0x5DD9
        rh_name, rh_enum_val = "powerBoard", 31

    # PowerModel's ctor filter list contains enum instances: powerBoard, trainBench, softPower (+ old_30_type).
    # Note POWER_MODEL_DEVICE_TYPES holds the numeric values {30,31,32,33}.
    if allowed_types != POWER_MODEL_DEVICE_TYPES and rh_enum_val not in allowed_types:
        return ScanMatch(False, f"RHDeviceType {rh_name} ({rh_enum_val}) not in allowed filter")
    if allowed_types == POWER_MODEL_DEVICE_TYPES and rh_name not in ("powerBoard", "trainBench", "softPower"):
        return ScanMatch(False, f"RHDeviceType {rh_name} not accepted by PowerModel")

    if company not in COMPANY_IDS:
        return ScanMatch(False, f"company id {company:#06x} not in {COMPANY_IDS}")

    return ScanMatch(
        matched=True,
        reason="matched P1 family scan rules",
        device_type=type_word,
        rh_device_type=rh_name,
        brand=brand,
        serial_or_code=serial,
    )
