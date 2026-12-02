import asyncio
import logging
import time
import warnings

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from .const import NINEBOT_MANUFACTURER_ID

_LOGGER = logging.getLogger(__name__)


async def async_scooter_scan() -> tuple[BLEDevice, AdvertisementData]:
    """Scans the Bluetooth network for a ninebot scooter."""
    scan_queue: asyncio.Queue[tuple[BLEDevice, AdvertisementData]] = asyncio.Queue(100)

    async def _on_scan_found(dev: BLEDevice, adv: AdvertisementData) -> None:
        _LOGGER.debug("scan found: %s | %s", dev, adv)
        await scan_queue.put((dev, adv))

    async def scan() -> tuple[BLEDevice, AdvertisementData] | None:
        async with BleakScanner(scanning_mode="active", detection_callback=_on_scan_found):
            deadline = time.time() + 30
            while time.time() < deadline:
                try:
                    dev, adv = scan_queue.get_nowait()
                    if NINEBOT_MANUFACTURER_ID in adv.manufacturer_data:
                        return dev, adv
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.1)
        return None

    result = await scan()
    if result is None:
        raise RuntimeError("Unable to find scooter")
    return result


def link_mtu(client: BleakClient) -> int | None:
    """The ATT MTU the link negotiated, or None if the stack does not know it.

    AUTH and SET_PWD are 27 and 29 bytes, as are the classic PAIR and PING. A
    link left at the minimum MTU of 23 carries 20 bytes per write, so those go
    out in pieces - the first thing to know when they go unanswered while the
    13-byte first frame works.

    A Bluetooth proxy reports the value it negotiated. BlueZ reports 23 as a
    placeholder until the MTU is acquired, and warns while doing it; that
    warning is how a placeholder is told apart from a real 23, without reaching
    into any backend's private state.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            mtu = int(client.mtu_size)
        except Exception:  # noqa: BLE001 - diagnostic only
            return None
    return None if caught else mtu
