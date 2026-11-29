"""Diagnostics support for the Ninebot Scooter integration.

The download from the device page is the quickest way for someone with a model we
don't support yet to send everything needed to judge whether it can work: what the
scooter advertises, which GATT services it exposes, and which registers could be
read.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_APP_KEY, DOMAIN
from .coordinator import NinebotCoordinator
from .ninebot_ble import BmsIdx, CtrlIdx

# Register values that identify the vehicle or pair with it. The device section
# carries the serial's prefix, which is all support needs. "Bluetooth pairing
# code" is no longer read; it stays here for data from older versions.
_REDACTED_REGISTERS = {
    str(CtrlIdx.NB_INF_SN),
    str(BmsIdx.BAT_SN),
    "Bluetooth pairing code",
}



def _prefix(name: str | None) -> str | None:
    """The first four characters of a name that is usually the serial.

    Enough to tell the series apart, which is what support needs. Both the
    entry title and the advertised name default to the full serial.
    """
    if not name:
        return name
    return f"{name[:4]}... ({len(name)} characters)"

async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: NinebotCoordinator = hass.data[DOMAIN][entry.entry_id]
    address: str = entry.unique_id  # type: ignore[assignment]

    diag: dict[str, Any] = {
        "entry": {
            "title": _prefix(entry.title),
            "version": entry.version,
            # The pairing key is a secret and the MAC identifies the device.
            "data_keys": sorted(k for k in entry.data if k != CONF_APP_KEY),
            # Left out of data_keys, which made a stored key look missing (#16).
            "pairing_key_stored": bool(entry.data.get(CONF_APP_KEY)),
            "options": dict(entry.options),
        },
        "device": {
            # Only the serial prefix: it identifies the series/model, which is
            # what matters for support, without exposing the full serial.
            "serial_prefix": (coordinator.serial or "")[:4] or None,
            "model": coordinator.model,
            "hw_version": coordinator.hw_version,
            "sw_version": coordinator.sw_version,
        },
        "poll": {
            "last_update_success": coordinator.last_update_success,
            "last_update_time": (
                coordinator.last_update_time.isoformat()
                if coordinator.last_update_time
                else None
            ),
            "register_count": len(coordinator.data or {}),
            "registers": async_redact_data(coordinator.data or {}, _REDACTED_REGISTERS),
        },
        # The GATT layout distinguishes the protocol generation: the classic
        # Nordic UART UUIDs (6e400001-b5a3-...) mean this integration's protocol
        # may apply, other variants mean a newer, unsupported scheme.
        "gatt_services": coordinator.gatt_services,
        # AUTH and SET_PWD are 27 and 29 bytes, so a link stuck at the minimum
        # MTU of 23 has to send them in pieces.
        # None means the stack only had a placeholder to report.
        "link": {"mtu": coordinator.link_mtu},
    }

    diag["poll"]["last_error"] = coordinator.last_error

    # What the scooter advertises - the key question for an unsupported model.
    # Fall back to a non-connectable sighting: a passive-only adapter or proxy may
    # still hear it, which already tells us the advertised name and ids.
    service_info = bluetooth.async_last_service_info(hass, address, connectable=True)
    connectable_seen = service_info is not None
    if service_info is None:
        service_info = bluetooth.async_last_service_info(hass, address, connectable=False)

    if service_info is None:
        diag["bluetooth"] = {
            "seen": False,
            "hint": (
                "The scooter was not seen by Home Assistant when these diagnostics "
                "were downloaded, so nothing could be captured. Wake the scooter, "
                "keep it within Bluetooth range, wait a minute and download again."
            ),
        }
    else:
        diag["bluetooth"] = {
            "seen": True,
            "seen_connectable": connectable_seen,
            "name": _prefix(service_info.name),
            "rssi": service_info.rssi,
            "connectable": service_info.connectable,
            "source": service_info.source,
            "manufacturer_ids": sorted(service_info.manufacturer_data),
            "manufacturer_data": {
                str(key): value.hex()
                for key, value in service_info.manufacturer_data.items()
            },
            "service_uuids": list(service_info.service_uuids),
            "service_data_uuids": sorted(service_info.service_data),
        }

    # If we have never got as far as reading the GATT layout, try once now while
    # the user is watching. For an unsupported model this is the decisive data:
    # either the services it exposes, or the exact reason connecting fails.
    if not coordinator.gatt_services and connectable_seen:
        error = await coordinator.async_capture_gatt()
        diag["gatt_services"] = coordinator.gatt_services
        diag["gatt_probe_error"] = error

    return diag
