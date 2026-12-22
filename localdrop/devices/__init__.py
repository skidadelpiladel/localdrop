"""Device tracking: identity, lifecycle and staleness."""

from __future__ import annotations

from localdrop.devices.manager import DeviceManager, SweepReport
from localdrop.devices.models import Device, DeviceStatus
from localdrop.devices.validation import default_display_name, normalize_display_name

__all__ = [
    "Device",
    "DeviceManager",
    "DeviceStatus",
    "SweepReport",
    "default_display_name",
    "normalize_display_name",
]
