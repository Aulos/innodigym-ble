"""Innodigym BLE Python library (P1 Max / Plus / Lite and Omni read-only support)."""
from . import protocol, models
from .protocol import MODE_STANDARD, MODE_ECCENTRIC, MODE_CHAIN, MODE_GEAR, MODE_SPEED, crc16, encode, decode, unescape_frame
from .models import DeviceFamily, ModelHint, classify_ble_advertisement, family_for_device_type
from .client import InnodigymClient

__version__ = "0.2.0"
__all__ = [
    "InnodigymClient", "DeviceFamily", "ModelHint",
    "classify_ble_advertisement", "family_for_device_type",
    "protocol", "models", "crc16", "encode", "decode", "unescape_frame",
    "MODE_STANDARD", "MODE_ECCENTRIC", "MODE_CHAIN", "MODE_GEAR", "MODE_SPEED",
    "__version__",
]
