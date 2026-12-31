"""Device-family detection and per-family command helpers (P1 series and Omni/LMJ)."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional

from . import protocol as p


class DeviceFamily(str, Enum):
    P1 = "p1"            # P1 Max / P1 Plus / P1 Lite (`powerBoard` / PowerModel)
    OMNI = "omni"        # Omni / X1 LMJ (`powerAdvanced` / PowerAdvancedModel, tagName "OMNI")
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ModelHint:
    family: DeviceFamily
    label: str
    device_type_word: Optional[int] = None


POWER_BOARD_TYPE_WORDS = {0x001E, 0x001F}                  # 30, 31 -> powerBoard
POWER_MODEL_FILTER_TYPES = {0x001E, 0x001F, 0x0020, 0x0021}  # PowerModel accepted {30,31,32,33}
OMNI_TYPE_WORDS = {0x0023}                                 # 35 -> powerAdvanced / OMNI


def normalize_p1_label(name: str) -> Optional[str]:
    n = name.strip()
    for canonical, variants in [
        ("P1 Max", ("P1 MAX", "P1 Max")),
        ("P1 Plus", ("P1 Plus", "P1 PLUS")),
        ("P1 Lite", ("P1 Lite", "P1 LITE")),
    ]:
        if any(v in n for v in variants):
            return canonical
    if n.upper().startswith("P1"):
        return "P1"
    return None


def family_for_device_type(device_type: int, name: str = "") -> ModelHint:
    if device_type in OMNI_TYPE_WORDS:
        return ModelHint(DeviceFamily.OMNI, "Omni / X1", device_type)
    if device_type in POWER_MODEL_FILTER_TYPES:
        lbl = normalize_p1_label(name) if name else None
        return ModelHint(DeviceFamily.P1, lbl or "P1", device_type)
    lbl = normalize_p1_label(name) if name else None
    if lbl:
        return ModelHint(DeviceFamily.P1, lbl, device_type)
    return ModelHint(DeviceFamily.UNKNOWN, f"Unknown Innodigym (type {device_type:#x})", device_type)


def classify_ble_advertisement(name: str, manufacturer_data: Dict[int, bytes]) -> ModelHint:
    """Scan-time family/model guess. Never trusts name alone when unknown mfr company present."""
    payload = None
    for cid, pdata in (manufacturer_data or {}).items():
        if cid in p.COMPANY_IDS and pdata:
            payload = list(pdata)
            break

    p1_name = normalize_p1_label(name) if name else None
    if payload is not None and len(payload) >= 2:
        tw = (payload[0] << 8) | payload[1]
        if tw in OMNI_TYPE_WORDS:
            return ModelHint(DeviceFamily.OMNI, "Omni / X1", tw)
        if tw in POWER_BOARD_TYPE_WORDS:
            if p1_name == "P1 Plus" or name == p.P1_PLUS_ADVERTISED_NAME:
                return ModelHint(DeviceFamily.P1, "P1 Plus", tw)
            return ModelHint(DeviceFamily.P1, p1_name or "P1", tw)
        return ModelHint(DeviceFamily.UNKNOWN, f"Innodigym OEM (type {tw:#x})", tw)

    if manufacturer_data:
        return ModelHint(DeviceFamily.UNKNOWN, f"Unknown mfr company ({name})" if name else "Unknown mfr")
    if p1_name:
        return ModelHint(DeviceFamily.P1, p1_name, None)
    if name and "OMNI" in name.upper():
        return ModelHint(DeviceFamily.OMNI, "Omni (name guess)", None)
    return ModelHint(DeviceFamily.UNKNOWN, name or "Unknown", None)


# Omni / LMJ PowerAdvCommands — verified read-only wire frames:
def omni_query_device_status() -> bytes:
    return p.encode(bytes([0x09, 0x10]))


def omni_query_accessory_loading() -> bytes:
    return p.encode(bytes([0x09, 0x12]))


def omni_query_motor_data() -> bytes:
    return p.encode(bytes([0x09, 0x14, 0x00]))


def omni_query_activate_status() -> bytes:
    return p.encode(bytes([0x09, 0x08]))


def omni_query_cur_motor() -> bytes:
    return p.encode(bytes([0x09, 0x16]))


def omni_query_sn_code() -> bytes:
    return p.encode(bytes([0x1D]))


def omni_mode_envelope(mode_code: int, params6: bytes) -> bytes:
    """Experimental `05 00 00 <mode_code> <6 params>` envelope (parameter meanings not hardware-verified)."""
    if len(params6) != 6:
        raise ValueError("params6 must be exactly 6 bytes")
    return p.encode(bytes([0x05, 0x00, 0x00, mode_code & 0xFF]) + bytes(params6))


def omni_default_poll_frames() -> List[bytes]:
    return [
        omni_query_motor_data(),
        omni_query_device_status(),
        omni_query_accessory_loading(),
        omni_query_cur_motor(),
    ]
