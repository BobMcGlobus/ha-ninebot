"""DataUpdateCoordinator owning the BLE lifecycle for a Ninebot scooter.

Polling is passive/advertisement-driven: Home Assistant listens for the scooter's
Bluetooth advertisement and only opens a connection when the scooter is actually
seen (awake and in range), throttled to the configured interval. A parked
scooter's advertisement stops changing, and Home Assistant stops reporting it,
so it is read once and then left alone. Owners who want it read anyway can set
a parked interval, in minutes: a timer then reads it on that schedule, and only
while it is still being heard. Being heard is not being awake - an F3
advertises while asleep and wakes, chiming, for the read - which is why that
timer is off unless asked for.
"""
from __future__ import annotations

import asyncio
import enum
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, TypeVar

from homeassistant.components import bluetooth, persistent_notification
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.match import BluetoothCallbackMatcher
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_PARKED_POLL_INTERVAL,
    CONF_POLL_INTERVAL,
    CONF_POLL_MIN_RSSI,
    CONF_POLL_SOURCES,
    CONF_POLL_TIMEOUT,
    CONF_PROTOCOL,
    CONF_NO_BUTTON_PAIRING,
    CONF_V2_BMS_BOARD,
    CONF_V2_BOARD,
    CONF_MODEL_FAMILY,
    CONF_V2_BLE_BOARD,
    CONF_V2_GENERATION,
    CONF_V2_PASSWORD,
    DEFAULT_PARKED_POLL_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_POLL_TIMEOUT,
    MIN_POLL_INTERVAL,
    PROTOCOL_LEGACY,
    PROTOCOL_V2,
)
from .ninebot_ble import BmsIdx, CtrlIdx, NinebotClient, iter_register
from .ninebot_ble.e2 import (
    E2_PREFIXES,
    E2_RIDE_MODE_INDEX,
    E2_RIDE_MODE_KEY,
    E2_RIDE_MODES,
    E2_SELECT_CONTROLS,
    e2_data_key,
)
from .ninebot_ble.protocol_v2 import (
    BOARD_DIS,
    BOARD_KIND_BMS,
    BOARD_VCU,
    SERVICE_UUID as V2_SERVICE_UUID,
    V2_BMS_BOARDS,
    V2_BMS_REGISTERS,
    V2_NUMBER_CONTROLS,
    V2_SELECT_CONTROLS,
    NinebotV2Client,
    V2Register,
    control_data_key,
    registers_for_board,
)
from .ninebot_ble.serial_parser import SerialParser
from .ninebot_ble.transport import DeviceId

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

# Treat a signal this much stronger than at the last attempt as "it has arrived
# and parked", and poll even inside the throttle window.
_ARRIVAL_RSSI_GAIN = 12

# How long an in-flight poll must have been running before a much better
# signal is allowed to cancel it. Short enough to catch the scooter before it
# is switched off, long enough that a healthy poll finishes undisturbed.
_STALLED_POLL_SECONDS = 8.0

# How long after the last advertisement the scooter still counts as in range.
# Home Assistant's own unavailable callback is driven by the learned advertising
# interval, and a scooter that beacons only when it is handled teaches it a very
# long one - "In range" was observed staying on 9.5 hours after the last packet.
# Anything asking "is it here right now" needs a bound that does not depend on
# how chatty the device happens to be.
_PRESENCE_TIMEOUT = timedelta(minutes=5)

# How often the parked timer looks in, when the owner has set a parked interval.
# Each tick is only a dictionary lookup; whether a read is due is decided against
# the parked interval, so this only has to be fine enough not to stretch it.
# Ticking at the interval itself would add up to a whole interval to every gap.
_PARKED_CHECK = timedelta(seconds=MIN_POLL_INTERVAL)

# With poll sources chosen, how often to look whether one of them hears the
# scooter. Home Assistant reports a packet from the adapter it prefers, and it
# keeps the one from the road until another is much stronger or that one goes
# quiet, so the chosen proxy at the parking spot may never be the one reported.
# Each look is a lookup in records the manager keeps anyway.
_SOURCE_CHECK = timedelta(seconds=5)
# A chosen proxy's record of the scooter counts for this long. The manager
# keeps records for minutes, and an old one says nothing about where it is.
_SOURCE_FRESH_SECONDS = 20.0

# Presence is kept current separately from any reading, because it needs no
# connection: the manager already records every packet, changed or not, and the
# callback above only hears about the changed ones. Looking that record up wakes
# nothing and makes nothing chime, so it runs for every scooter regardless of
# the parked interval. Publishing is rarer than looking: a flip of In range goes
# out at once, otherwise Last seen and the signal are refreshed every few
# minutes, which keeps a parked scooter's history from filling up.
_PRESENCE_REFRESH = timedelta(seconds=60)
_PRESENCE_PUBLISH_EVERY = 300.0  # seconds

# Budget held back from the poll timeout so that, when the classic handshake
# fails, there is still time to try the newer protocol within the same poll.
_V2_FALLBACK_RESERVE = 25.0
# Serial prefixes of models that only ever work with the Segway app's key. On a
# Max G2 a button pairing authorises one connection and replaces the app's own
# pairing, so the app has to pair again (#16). Since v0.19.1 the newer
# protocol's handshake answers on a G2 as well and would pair it that way
# instead, and switch the entry over for good. Neither is worth breaking the
# app for, so without the key nothing connects. An E2 Plus keeps one key too,
# and answers the classic handshake only from the phone's address (#17).
# Lock and unlock as the app writes them, and where the lock state is read.
_LOCK_INDEX = 0x70
_UNLOCK_INDEX = 0x71
_LOCK_BIT = 1  # of the status word 0x1D, as NB_INF_BOOL_LOCK reads it
# Current speed, signed; read before locking, which holds the motor.
_SPEED_INDEX = 0xB5


class ScooterMoving(Exception):
    """The scooter reported a speed, so it was not locked."""

    def __init__(self, speed: int | None) -> None:
        super().__init__(f"speed reads {speed}")
        self.speed = speed


_APP_KEY_ONLY_SERIES = ("02G", *E2_PREFIXES)

# The scooter is often only awake for a minute or two, and reading every register
# takes ~45 round trips - if the session ends early, whatever is read last is
# lost. Read the registers people actually care about first; the battery lives at
# the very end of the register tables and was consistently the casualty.
_PRIORITY_REGISTERS: tuple[CtrlIdx | BmsIdx, ...] = (
    BmsIdx.BAT_REMAINING_CAP_PERCENT,
    CtrlIdx.NB_INF_RID_MIL,
    CtrlIdx.NB_INF_ACTUAL_MIL,
    BmsIdx.BAT_REMAINING_CAP,
    BmsIdx.BAT_VOLTAGE_CUR,
    BmsIdx.BAT_CURRENT_CUR,
    BmsIdx.BAT_TEMP_CUR1,
    BmsIdx.BAT_HEALTHY,
    CtrlIdx.NB_CTL_WORKMODE,
    CtrlIdx.NB_CTL_KERS,
    CtrlIdx.NB_INF_PRD_RID_MIL,
    CtrlIdx.NB_INF_RUN_TIM,
    CtrlIdx.NB_INF_RID_TIM,
)


def _ordered_registers() -> list[CtrlIdx | BmsIdx]:
    """All registers, most important first."""
    rest = [idx for idx in iter_register(CtrlIdx, BmsIdx) if idx not in _PRIORITY_REGISTERS]
    return [*_PRIORITY_REGISTERS, *rest]


class NinebotCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Advertisement-triggered, connect-per-poll coordinator for one scooter.

    The whole BLE session (connect -> auth -> action -> disconnect) is wrapped in
    :meth:`_with_client`, serialised by a single lock, so both the poll and one-off
    writes go through one place. Disconnecting after every session lets the scooter
    keep advertising so it can always be found again.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, app_key: bytes) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=None,  # advertisement-driven, no periodic timer
        )
        self.address: str = entry.unique_id  # type: ignore[assignment]
        self._app_key = app_key
        self.protocol: str = entry.data.get(CONF_PROTOCOL, PROTOCOL_LEGACY)
        # A discovered board is proof the vehicle answered the newer protocol,
        # so never spend a poll re-trying the classic handshake first. The two
        # are persisted by different writes and the protocol one can be lost if
        # a poll is cut short; the board alone is enough to know.
        if entry.data.get(CONF_V2_BOARD) is not None:
            self.protocol = PROTOCOL_V2
        self._v2_generation: str | None = entry.data.get(CONF_V2_GENERATION)
        self._v2_ble_board: int | None = entry.data.get(CONF_V2_BLE_BOARD)
        self._model_family: str | None = entry.data.get(CONF_MODEL_FAMILY)
        # Set once the vehicle advertises an E2 name, before its serial is read.
        self._advertises_e2 = False
        stored_password = entry.data.get(CONF_V2_PASSWORD)
        self._v2_password: bytes | None = (
            bytes.fromhex(stored_password) if stored_password else None
        )
        self._min_interval: float = float(
            entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        )
        self._poll_timeout: float = float(
            entry.options.get(CONF_POLL_TIMEOUT, DEFAULT_POLL_TIMEOUT)
        )
        # Stored in minutes, kept in seconds; 0 leaves a parked scooter alone.
        self._parked_interval: float = 60 * float(
            entry.options.get(CONF_PARKED_POLL_INTERVAL, DEFAULT_PARKED_POLL_INTERVAL)
        )
        # Where a poll may start from; see CONF_POLL_SOURCES. Both empty means
        # any sighting, as before.
        self._poll_sources: frozenset[str] = frozenset(
            entry.options.get(CONF_POLL_SOURCES) or ()
        )
        min_rssi = entry.options.get(CONF_POLL_MIN_RSSI)
        self._poll_min_rssi: int | None = int(min_rssi) if min_rssi is not None else None
        self._heard_by_source = False  # a chosen source heard it at the last look
        # What the entry's options looked like when this coordinator was built.
        # The listener compares against it to tell a real options change from
        # the coordinator's own data writes, which must not trigger a reload.
        self.loaded_options: dict[str, Any] = dict(entry.options)
        self._lock = asyncio.Lock()
        self._last_success = 0.0  # monotonic time of last SUCCESSFUL poll
        self._failures = 0  # consecutive failures, used to back off
        self._last_attempt = 0.0  # monotonic time of the last poll ATTEMPT
        self._legacy_worked = False  # the classic protocol has answered here
        self._switched_off = False  # last classic poll found only the BLE board awake
        self.link_mtu: int | None = None  # ATT MTU of the last newer-protocol link
        self._preempted = False  # a poll was already cut short for a closer one
        self._presence_shown: bool | None = None  # In range as last published
        self._presence_published = 0.0  # monotonic time of that publish
        self._last_attempt_rssi: int | None = None  # signal at the last poll
        self._v2_board: int | None = entry.data.get(CONF_V2_BOARD)
        self._v2_bms_board: int | None = entry.data.get(CONF_V2_BMS_BOARD)
        # Set once the candidates have all been tried and none answered,
        # so the probe runs at most once per coordinator instance.
        self._v2_bms_absent = False
        # A board discovered mid-poll changes which entities should exist,
        # but the entity list is only built at setup. Reload once the poll
        # is finished - never during it, which is what used to cost people
        # their pairing password.
        self._entities_stale = False
        self._no_button_pairing: bool = bool(
            entry.data.get(CONF_NO_BUTTON_PAIRING, False)
        )
        self._button_notification_id = f"ninebot_pair_{entry.entry_id}"
        self._poll_task: asyncio.Task | None = None

        # Wall-clock time of the last successful poll (for the "last updated" sensor).
        self.last_update_time: datetime | None = None

        # Presence, straight from the advertisement. This works on every model,
        # including ones whose protocol we cannot speak yet.
        self._in_range = False
        self.rssi: int | None = None
        self.last_seen: datetime | None = None

        # GATT layout seen on the last connection attempt (for diagnostics).
        self.gatt_services: dict[str, list[str]] = {}
        # Why the last attempt failed, kept for diagnostics.
        self.last_error: str | None = None

        # Cached device metadata (read once, on the first successful poll).
        self.serial: str | None = None
        self.model: str | None = None
        self.hw_version: str | None = None
        self.sw_version: str | None = None

    # -- Bluetooth presence wiring ------------------------------------------------

    @callback
    def async_start_bluetooth(self) -> CALLBACK_TYPE:
        """Start listening for the scooter's advertisement. Returns an unsub."""
        # Seed presence from what Home Assistant has already heard, so the state
        # is right immediately instead of after the next advertisement.
        self._in_range = bluetooth.async_address_present(
            self.hass, self.address, connectable=False
        )
        if service_info := bluetooth.async_last_service_info(
            self.hass, self.address, connectable=False
        ):
            self.rssi = service_info.rssi

        unsubs = [
            bluetooth.async_register_callback(
                self.hass,
                self._async_on_advertisement,
                BluetoothCallbackMatcher(address=self.address, connectable=False),
                BluetoothScanningMode.PASSIVE,
            ),
            bluetooth.async_track_unavailable(
                self.hass, self._async_on_unavailable, self.address, connectable=False
            ),
        ]
        # Only when asked for: a read can wake a sleeping scooter, and some
        # chime when it does.
        unsubs.append(
            async_track_time_interval(
                self.hass, self._async_refresh_presence, _PRESENCE_REFRESH
            )
        )
        if self._parked_interval:
            unsubs.append(
                async_track_time_interval(
                    self.hass, self._async_check_parked, _PARKED_CHECK
                )
            )
        if self.poll_filtered:
            unsubs.append(
                async_track_time_interval(
                    self.hass, self._async_check_sources, _SOURCE_CHECK
                )
            )

        @callback
        def _unsub() -> None:
            for unsub in unsubs:
                unsub()

        return _unsub

    @callback
    def _async_on_advertisement(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        """Scooter is advertising: poll it, unless one is running or too recent."""
        self._in_range = True
        self.rssi = service_info.rssi
        self.last_seen = dt_util.utcnow()
        self.async_update_listeners()

        # With poll sources chosen, only a sighting by one of them counts, and
        # with its own signal.
        rssi: int | None = service_info.rssi
        if self.poll_filtered:
            rssi = self.allowed_rssi()
            self._heard_by_source = rssi is not None
            if rssi is None:
                return
        # A big jump in signal means the scooter has come closer and stopped -
        # riding past a proxy and then parking next to one looks exactly like
        # this, and it is the best moment to read it. So it beats both the
        # throttle and an attempt still limping along from further away.
        arrived = (
            self._last_attempt_rssi is not None
            and rssi - self._last_attempt_rssi >= _ARRIVAL_RSSI_GAIN
        )
        self._async_maybe_poll(rssi, arrived=arrived)

    @property
    def poll_filtered(self) -> bool:
        """Whether the owner limited where a poll may start."""
        return bool(self._poll_sources) or self._poll_min_rssi is not None

    @callback
    def allowed_rssi(self) -> int | None:
        """Best fresh signal from a source allowed to start a poll, or None.

        Looks at every adapter's record of the scooter, not only the one Home
        Assistant reports: that is the one it prefers, which can still be a
        proxy on the road while one at the parking spot hears it well.
        """
        best: int | None = None
        now = time.monotonic()
        for device in bluetooth.async_scanner_devices_by_address(
            self.hass, self.address, connectable=False
        ):
            scanner = device.scanner
            if self._poll_sources and scanner.source not in self._poll_sources:
                continue
            rssi = device.advertisement.rssi
            if self._poll_min_rssi is not None and rssi < self._poll_min_rssi:
                continue
            try:
                seen = scanner.discovered_device_timestamps.get(self.address)
            except Exception:  # noqa: BLE001 - an older scanner without the record
                seen = None
            if seen is not None and now - seen > _SOURCE_FRESH_SECONDS:
                continue
            if best is None or rssi > best:
                best = rssi
        return best

    @callback
    def _async_check_sources(self, _now: datetime | None = None) -> None:
        """Poll when a chosen source starts hearing the scooter.

        Only on that change, not on every look: a scooter parked next to the
        proxy is read when it arrives, and after that only as the parked
        interval says, as without a filter.
        """
        rssi = self.allowed_rssi()
        was_heard = self._heard_by_source
        self._heard_by_source = rssi is not None
        if rssi is not None and not was_heard and self._async_maybe_poll(rssi):
            _LOGGER.debug(
                "Polling %s: a chosen source hears it at %d dBm", self.address, rssi
            )

    @callback
    def _async_refresh_presence(self, _now: datetime | None = None) -> None:
        """Keep In range, Last seen and the signal current without connecting.

        A parked scooter keeps advertising the same bytes, Home Assistant stops
        passing them on, and the three presence entities froze at the moment it
        arrived - "last seen 9 hours ago" for a scooter standing next to the
        adapter. Nothing here opens a connection.
        """
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=False
        )
        if service_info is not None:
            age = time.monotonic() - service_info.time
            if age <= _PRESENCE_TIMEOUT.total_seconds():
                heard = dt_util.utcnow() - timedelta(seconds=age)
                if self.last_seen is None or heard > self.last_seen:
                    self.last_seen = heard
                self._in_range = True
                self.rssi = service_info.rssi

        in_range = self.in_range
        if not in_range:
            # A signal reading next to "not in range" is a contradiction.
            self.rssi = None
        due = time.monotonic() - self._presence_published >= _PRESENCE_PUBLISH_EVERY
        if in_range != self._presence_shown or (in_range and due):
            self._presence_shown = in_range
            self._presence_published = time.monotonic()
            self.async_update_listeners()

    @callback
    def _async_check_parked(self, _now: datetime | None = None) -> None:
        """Read a scooter that is still advertising but has stopped changing.

        Called by the parked timer, which only runs when the owner has set a
        parked interval. It works from the manager's record of the scooter, not
        from any one packet.
        """
        service_info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=False
        )
        if service_info is None:
            return
        # The manager can keep a device for hours after its last packet - the
        # reason in_range has a bound of its own - so hold to that bound rather
        # than dial a scooter that is no longer being heard.
        age = time.monotonic() - service_info.time
        if age > _PRESENCE_TIMEOUT.total_seconds():
            return
        # Catch presence up from the packet itself, or a scooter read every few
        # minutes would still show as out of range. The poll publishes it;
        # publishing here would rewrite "Last seen" on every tick.
        self._in_range = True
        self.rssi = service_info.rssi
        self.last_seen = dt_util.utcnow() - timedelta(seconds=age)
        # Every connection may wake the scooter, whether or not the read then
        # succeeds, so count from the last attempt as well as the last success:
        # a failed read is not retried any sooner than a good one is repeated.
        # Never more often than the normal interval either, and the gate's own
        # back-off after failures can stretch it further.
        since = time.monotonic() - max(self._last_success, self._last_attempt)
        if since < max(self._parked_interval, self._min_interval):
            return
        # Never an arrival. The record switches between adapters as their
        # signal comes and goes, and a switch is not the scooter moving; only a
        # changed advertisement may cut a running poll short, as before.
        rssi: int | None = service_info.rssi
        if self.poll_filtered and (rssi := self.allowed_rssi()) is None:
            return
        if self._async_maybe_poll(rssi):
            _LOGGER.debug(
                "Polling %s: still advertising, but nothing in it has changed",
                self.address,
            )

    @callback
    def _async_maybe_poll(self, rssi: int, *, arrived: bool = False) -> bool:
        """Start a poll unless one is running or the last was too recent."""
        running = self._poll_task is not None and not self._poll_task.done()
        if running:
            stalled = time.monotonic() - self._last_attempt >= _STALLED_POLL_SECONDS
            # Only ever preempt once before a poll is allowed to finish. On a
            # link whose signal swings around - a proxy at the edge of range -
            # every reading looks like an arrival, and preempting each time
            # starves the poll: it is restarted forever and never completes, so
            # the coordinator reports neither data nor an error.
            if not (arrived and stalled) or self._preempted:
                return False
            # Started while the scooter was out of reach and still has not
            # finished; the signal we have now is far better than the one it is
            # struggling with. Drop it and read from where we actually are.
            _LOGGER.debug(
                "Cancelling stalled poll of %s: signal improved %d -> %d dBm",
                self.address,
                self._last_attempt_rssi,
                rssi,
            )
            self._preempted = True
            self._poll_task.cancel()

        # Throttle by time since the last SUCCESS, so a good poll is not repeated
        # needlessly. After failures back off from the last ATTEMPT instead:
        # measuring the backoff from a success that may be hours old left the
        # gate permanently open and hammered the adapter.
        if self._failures:
            interval = min(self._min_interval * 2**self._failures, self._min_interval * 20)
            since = time.monotonic() - self._last_attempt
        else:
            interval = self._min_interval
            since = time.monotonic() - self._last_success
        if since < interval and not arrived:
            return False

        self._last_attempt = time.monotonic()
        self._last_attempt_rssi = rssi
        self._poll_task = self.hass.async_create_task(
            self._run_poll(), "ninebot_scooter poll", eager_start=False
        )
        return True

    async def _run_poll(self) -> None:
        """Refresh, but never hold the poll slot indefinitely."""
        try:
            async with asyncio.timeout(self._poll_timeout):
                await self.async_refresh()
        except asyncio.CancelledError:
            # Superseded by a closer sighting, not a fault of the vehicle.
            raise
        except TimeoutError:
            self._failures += 1
            self.last_error = (
                f"Poll gave up after {self._poll_timeout:.0f}s - either the "
                "scooter went out of range, or it needs longer than this to "
                "answer and the timeout should be raised under Configure"
            )
            # Mark the coordinator failed explicitly. A refresh cancelled from
            # outside never runs the coordinator's own error handling, so
            # last_update_success would stay at its initial True: the diagnostics
            # then report a clean success with no data and no error, which is
            # exactly what an E110SE reported.
            self.async_set_update_error(UpdateFailed(self.last_error))
            _LOGGER.warning(
                "Poll of %s timed out after %.0fs. If this repeats while the "
                "scooter is parked and in range, raise the poll timeout.",
                self.address,
                self._poll_timeout,
            )

    @callback
    def _async_on_unavailable(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Scooter is no longer heard; keep last values, just note it."""
        _LOGGER.debug("Scooter %s no longer seen over Bluetooth", self.address)
        self._in_range = False
        self.rssi = None
        # Failures while it was riding out of range say nothing about the next
        # time it turns up. Clear the backoff so arriving home polls at once.
        self._failures = 0
        self._last_attempt_rssi = None
        self._preempted = False
        self.async_update_listeners()

    # -- BLE session --------------------------------------------------------------

    async def _with_client(self, action: Callable[[NinebotClient], Awaitable[_T]]) -> _T:
        """Run ``action`` inside a fresh, authenticated legacy BLE session."""
        async with self._lock:
            ble_device = self._ble_device()
            self._refuse_button_pairing(ble_device)
            app_key = self._segway_app_key()
            if getattr(ble_device, "name", None) and ble_device.name.startswith(E2_PREFIXES):
                self._advertises_e2 = True
            client = NinebotClient(
                app_key=app_key or self._app_key,
                bound_to_app=app_key is not None,
                whole_frames=self.is_e2 or self._advertises_e2,
            )
            try:
                await client.connect(
                    ble_device,
                    pair_timeout=self._pair_timeout,
                    skip_pairing=self._no_button_pairing,
                )
                result = await action(client)
                # Waiting for a confirmation this vehicle never sends costs
                # twenty seconds of every poll, which on a slow link is the
                # difference between finishing and hitting the poll timeout.
                if client.paired_without_confirmation and not self._no_button_pairing:
                    _LOGGER.info(
                        "%s reads without acknowledging pairing; skipping the "
                        "pairing wait from now on", self.address
                    )
                    self._no_button_pairing = True
                    self._persist({CONF_NO_BUTTON_PAIRING: True})
                return result
            finally:
                # Keep the GATT layout even when the connection failed - it is the
                # most useful clue when someone reports an unsupported model.
                if client.gatt_services:
                    self.gatt_services = client.gatt_services
                await client.disconnect()

    def _segway_app_key(self) -> bytes | None:
        """The Segway app's key for a classic vehicle, if the owner gave one.

        It is the same ``<SERIAL>_decrypt`` value the newer protocol uses as its
        pairing password, so it lives in the same field. On the classic protocol
        it is the app key the vehicle was bound with, and having it means
        authenticating as the app does instead of pairing by button. Without it,
        nothing changes.

        Read from the entry on every connection rather than once at setup:
        changing only the password does not reload the entry.
        """
        return self._stored_pairing_password()

    def _stored_pairing_password(self) -> bytes | None:
        """The Pairing password field as 16 bytes, or None if unset or invalid."""
        stored = self.config_entry.data.get(CONF_V2_PASSWORD) if self.config_entry else None
        if not stored:
            return None
        try:
            key = bytes.fromhex(stored)
        except ValueError:
            return None
        return key if len(key) == 16 else None

    def _refuse_button_pairing(self, ble_device: Any) -> None:
        """Stop before connecting to a model that pairs only by breaking the app."""
        serial = self.serial or getattr(ble_device, "name", None) or self.name or ""
        if serial.startswith(_APP_KEY_ONLY_SERIES) and self._stored_pairing_password() is None:
            raise UpdateFailed(
                "This model only works with the Segway app's key, and none is set. "
                "Pairing it by button lasts one connection and replaces the app's "
                "own pairing, so the app would have to pair again. Set the app's "
                "key as the Pairing password under Configure - see 'Getting in "
                "anyway' in the README"
            )

    def _ble_device(self):
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            # A firmware update can change the Bluetooth address, and some
            # firmwares rotate it for privacy. The advertised name is the serial
            # number, so fall back to that rather than going blind.
            for info in bluetooth.async_discovered_service_info(self.hass, True):
                if info.name and info.name == self.name:
                    _LOGGER.info(
                        "%s now advertises from %s; using that address",
                        self.name,
                        info.address,
                    )
                    return info.device
        if ble_device is None:
            raise UpdateFailed(f"{self.address} is not in Bluetooth range")
        return ble_device

    async def _with_v2_client(
        self, action: Callable[[NinebotV2Client], Awaitable[_T]]
    ) -> _T:
        """Run ``action`` inside a fresh Encryption2 session (newer vehicles)."""
        async with self._lock:
            ble_device = self._ble_device()
            self._refuse_button_pairing(ble_device)
            # Read it on every connection, as the classic path does: changing
            # only the password under Configure does not reload the entry, and
            # the one loaded at setup stayed in use until a reload (#16).
            self._v2_password = self._stored_pairing_password()
            client = NinebotV2Client(
                password=self._v2_password,
                generation=self._v2_generation,
                ble_board=self._v2_ble_board,
            )
            try:
                await client.connect(
                    ble_device, on_wait_for_button=self._async_ask_for_button
                )
                self._dismiss_button_prompt()
                # Save the password before reading anything. A pairing we just
                # confirmed exists on the vehicle from this moment on; if the
                # first read then fails and we never stored it, the scooter is
                # holding a random key nobody has a copy of and is locked to us
                # for good. Storing it early costs one write.
                self._remember_session(client)
                result = await action(client)
            finally:
                if client.gatt_services:
                    self.gatt_services = client.gatt_services
                    # Only once connected: before that there is no link to measure.
                    self.link_mtu = client.mtu
                await client.disconnect()

            self._remember_session(client)
            if client.serial and not self.serial:
                self.serial = client.serial
            return result

    def _remember_session(self, client: NinebotV2Client) -> None:
        """Persist whatever the handshake established, as soon as it is known."""
        updates: dict[str, Any] = {}
        if client.password and client.password != self._v2_password:
            if self._v2_password:
                # Replacing a password the owner configured, with one we
                # generated. That is legitimate - the vehicle now holds ours and
                # theirs would no longer work - but it happens silently, and
                # someone who set a password from the app's own data has no way
                # to know the field no longer holds what they put there.
                _LOGGER.warning(
                    "%s was re-paired, so the pairing password has been replaced "
                    "with a new one. The value under Configure is no longer the "
                    "one you entered - use the new one for anything outside Home "
                    "Assistant, such as decoding a capture",
                    self.name,
                )
            self._v2_password = client.password
            updates[CONF_V2_PASSWORD] = client.password.hex()
        # Remember the generation so later connections skip the sweep - it is
        # slow, and holding the adapter that long exhausts proxy slots.
        if client.generation and client.generation != self._v2_generation:
            self._v2_generation = client.generation
            updates[CONF_V2_GENERATION] = client.generation
        if client.ble_board and client.ble_board != self._v2_ble_board:
            self._v2_ble_board = client.ble_board
            updates[CONF_V2_BLE_BOARD] = client.ble_board
        if updates:
            self._persist(updates)

    @callback
    def _async_ask_for_button(self) -> None:
        """Ask the user to confirm pairing, visibly rather than only in the log.

        The vehicle will not register us until its power button is pressed, and
        the window is short - a log line nobody is watching is no use.
        """
        _LOGGER.warning("Waiting for the power button to be pressed on %s", self.name)
        persistent_notification.async_create(
            self.hass,
            (
                f"**{self.name}** is waiting to be paired.\n\n"
                "Press the **power button on the scooter once, now** to confirm. "
                "Home Assistant will keep asking for about a minute.\n\n"
                "This is only needed once."
            ),
            title="Ninebot: confirm pairing on the scooter",
            notification_id=self._button_notification_id,
        )

    @callback
    def _dismiss_button_prompt(self) -> None:
        persistent_notification.async_dismiss(self.hass, self._button_notification_id)

    @callback
    def _persist(self, updates: dict[str, Any]) -> None:
        """Store values in the config entry so they survive a restart."""
        entry = self.config_entry
        if entry is None:
            return
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, **updates}
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Poll the vehicle, using whichever protocol it speaks."""
        self._switched_off = False
        try:
            if self.protocol == PROTOCOL_V2:
                data = await self._with_v2_client(self._read_all_v2)
            else:
                data = await self._legacy_poll()
        except UpdateFailed as err:
            self.last_error = str(err)
            self._failures += 1
            raise
        except Exception as err:  # noqa: BLE001
            self.last_error = str(err)
            self._failures += 1
            raise UpdateFailed(f"Error communicating with scooter: {err}") from err

        if self._entities_stale:
            # A board turned up that the entity list does not know about yet.
            # Scheduling defers this until the poll has returned.
            self._entities_stale = False
            if self.config_entry is not None:
                self.hass.config_entries.async_schedule_reload(
                    self.config_entry.entry_id
                )
        self._failures = 0
        self._preempted = False
        self.last_error = None
        if not self._switched_off:
            # Nothing was read from a switched-off scooter; what is shown is as
            # old as it was before this poll.
            self.last_update_time = dt_util.utcnow()
        self._last_success = time.monotonic()
        return data

    async def _legacy_poll(self) -> dict[str, Any]:
        """Poll over the legacy protocol, switching if the vehicle is a newer one."""
        try:
            data = await self._with_client(self._read_all_legacy)
        except Exception:
            if self.protocol == PROTOCOL_V2 or not self._should_try_v2():
                raise
            # Try the newer protocol before committing to it: a legacy scooter
            # having a bad day must not be switched over permanently on the
            # strength of one failed connection.
            _LOGGER.info(
                "%s did not complete the classic handshake; trying the newer "
                "protocol", self.address
            )
            result = await self._with_v2_client(self._read_all_v2)
            _LOGGER.info("%s speaks the newer Ninebot protocol; switching", self.address)
            self.protocol = PROTOCOL_V2
            self._persist({CONF_PROTOCOL: PROTOCOL_V2})
            return result
        self._legacy_worked = True
        return data

    # -- register probing ---------------------------------------------------
    # Exposed as services so that someone with an unmapped model can find where
    # their scooter keeps a value, without writing code or capturing Bluetooth.

    async def async_read_raw(self, board: int, index: int, length: int) -> bytes:
        """Read one register by raw address, whichever protocol this vehicle speaks."""
        if self.protocol == PROTOCOL_V2:
            return await self._with_v2_client(
                lambda client: client.read_register(board, index, length)
            )
        return bytes(
            await self._with_client(
                lambda client: client.read_raw(board, index, length)
            )
        )

    def v2_board_for(self, board_kind: str) -> int | None:
        """The actual board index for a control's VCU/BMS kind on this vehicle.

        The VCU controls were mapped on a Max G3, whose data board is the VCU. A
        vehicle that keeps its data elsewhere - an E110SE answers on the
        dashboard - has other registers at those indexes, and handing it the
        data board made the controls read them and would have written them
        (#7). So a VCU control gets a board only when the data board is the VCU.
        """
        if board_kind == BOARD_KIND_BMS:
            return self._v2_bms_board
        return self._v2_board if self._v2_board == BOARD_VCU else None

    @property
    def is_e2(self) -> bool:
        """Whether this is a classic E2-family scooter, with its own settings."""
        if self.protocol == PROTOCOL_V2:
            return False
        return self._model_family == "e2" or (self.serial or self.name or "").startswith(
            E2_PREFIXES
        )

    def v2_control_applies(self, control: Any) -> bool:
        """Whether a control can exist on this vehicle, before or after its board is known."""
        return control.board == BOARD_KIND_BMS or self._v2_board in (None, BOARD_VCU)

    async def async_write_v2(
        self, board: int, index: int, value: int, *, length: int = 2, acked: bool = True
    ) -> bool:
        """Write a register on a newer-protocol vehicle, confirming the change."""
        return await self._with_v2_client(
            lambda client: client.write_register(
                board, index, value, length=length, acked=acked
            )
        )

    async def async_scan(
        self, board: int, start: int, count: int, length: int
    ) -> dict[int, bytes]:
        """Read a run of registers in one session.

        One session for the whole sweep: reconnecting per register would take
        far longer than the scooter stays awake, and a sweep is only useful if
        every value in it was read at the same moment.
        """

        async def _sweep(client: Any) -> dict[int, bytes]:
            found: dict[int, bytes] = {}
            for offset in range(count):
                index = start + offset
                try:
                    if self.protocol == PROTOCOL_V2:
                        raw = await client.read_register(board, index, length)
                    else:
                        raw = bytes(await client.read_raw(board, index, length))
                except Exception as err:  # noqa: BLE001 - a silent register is a result
                    _LOGGER.debug("Scan: 0x%02X did not answer: %s", index, err)
                    continue
                if raw:
                    found[index] = bytes(raw)
            return found

        if self.protocol == PROTOCOL_V2:
            return await self._with_v2_client(_sweep)
        return await self._with_client(_sweep)

    @property
    def _pair_timeout(self) -> float:
        """How long the classic handshake may wait for a button press.

        This has to fit inside the poll budget with room left over, or the poll
        is cancelled before the attempt can fail - and an attempt that never
        fails never reaches the fallback to the newer protocol. That is exactly
        what happened on an F65I: the pairing wait outlived the poll by three
        seconds, so the newer protocol was never tried at all.
        """
        return max(10.0, self._poll_timeout - _V2_FALLBACK_RESERVE)

    def _should_try_v2(self) -> bool:
        """Whether a failed legacy attempt is worth retrying as a newer vehicle.

        Segway's own service is a giveaway when the vehicle exposes it, but Gen2
        vehicles speak the newer protocol over plain Nordic UART and expose
        nothing else - so its absence proves nothing. What does distinguish the
        two is where the failure happened: if service discovery completed and the
        handshake still failed, the vehicle is there and talking, just not in the
        classic dialect. A scooter that has ever answered the classic protocol is
        never second-guessed.
        """
        if self._legacy_worked:
            return False
        # An E2 answers the classic handshake and keeps its data at the classic
        # addresses. Falling back cost the rest of the poll and hid why the
        # classic attempt failed, such as a key the scooter did not accept.
        if self.is_e2 or self._advertises_e2:
            return False
        if any(uuid.lower() == V2_SERVICE_UUID for uuid in self.gatt_services):
            return True
        return bool(self.gatt_services)

    @property
    def in_range(self) -> bool:
        """Whether the scooter is being heard right now.

        Expires on its own: the unavailable callback can lag by hours on a device
        that advertises rarely, and a presence flag nobody can trust is worse
        than one that errs towards "gone".
        """
        if not self._in_range:
            return False
        if self.last_seen is None:
            return False
        return dt_util.utcnow() - self.last_seen <= _PRESENCE_TIMEOUT

    @property
    def v2_board(self) -> int | None:
        """The board this vehicle answers register reads on, once discovered."""
        return self._v2_board

    @property
    def v2_bms_board(self) -> int | None:
        """The board the battery pack answers on, or None until one has."""
        return self._v2_bms_board

    async def _find_v2_board(self, client: NinebotV2Client) -> int:
        """Work out which board answers register reads on this vehicle.

        Kick scooters keep vehicle data on the VCU, the E-series mopeds on the
        dashboard, and the module layout differs per model - so ask rather than
        assume.
        """
        if self._v2_board is not None:
            return self._v2_board
        # Probe each board with a register from its own table. Probing both with
        # one index proves nothing: a VCU answers a dashboard index quite happily,
        # it just returns something else entirely.
        for board in (BOARD_VCU, BOARD_DIS):
            probe = registers_for_board(board)[0]
            try:
                raw = await client.read_register(board, probe.index, probe.length)
            except Exception:  # noqa: BLE001 - probing, failure is expected
                continue
            if len(raw) < probe.length or not any(raw):
                # An all-zero read means the index is not populated on this board.
                continue
            _LOGGER.info("Vehicle answers register reads on board 0x%02X", board)
            self._v2_board = board
            self._persist({CONF_V2_BOARD: board})
            self._entities_stale = True
            return board
        # Nothing answered; keep the documented default so the poll still reports
        # a useful failure rather than silently doing nothing.
        return BOARD_VCU

    async def _find_v2_bms_board(self, client: NinebotV2Client) -> int | None:
        """Work out which board the battery pack answers on, if this model has one.

        Pack voltage has been the longest-standing gap on the newer protocol,
        and the pack sits on its own board whose index differs per model - an F3
        answers on 0x07, a Max G3 on none of the candidates. So probe a short
        list once and remember the answer, rather than assume a number.
        """
        if self._v2_bms_board is not None:
            return self._v2_bms_board
        if self._v2_bms_absent:
            return None
        # Pack voltage: the one register a battery board has to serve, so a
        # board that answers it with something non-zero is the battery board.
        probe = V2_BMS_REGISTERS[0]
        for board in V2_BMS_BOARDS:
            try:
                raw = await client.read_register(board, probe.index, probe.length)
            except Exception:  # noqa: BLE001 - probing, failure is expected
                continue
            if len(raw) < probe.length or not any(raw):
                # An all-zero read means the index is not populated on this board.
                continue
            _LOGGER.info("Battery pack answers register reads on board 0x%02X", board)
            self._v2_bms_board = board
            self._persist({CONF_V2_BMS_BOARD: board})
            self._entities_stale = True
            return board
        # Nothing answered. Remember that in memory only: re-probing three
        # boards every poll would waste a vehicle's poll budget forever, but
        # writing the absence down would hide a pack that a later firmware
        # exposes, and removing and re-adding the entry is a poor way back.
        _LOGGER.debug("No battery board answered; not reading pack registers")
        self._v2_bms_absent = True
        return None

    async def _read_board(
        self,
        client: NinebotV2Client,
        board: int,
        registers: tuple[V2Register, ...],
    ) -> tuple[dict[str, Any], list[str]]:
        """Read one board's table, returning its values and the keys that failed."""
        data: dict[str, Any] = {}
        failed: list[str] = []
        for reg in registers:
            try:
                raw = await client.read_register(board, reg.index, reg.length)
            except Exception as err:  # noqa: BLE001 - one bad read must not fail the poll
                _LOGGER.debug("Failed reading %s on board 0x%02X: %s", reg.key, board, err)
                failed.append(reg.key)
                continue
            if len(raw) < reg.length:
                failed.append(reg.key)
                continue
            value = reg.unpack(raw)
            # An unpacker may return None for "this register has no value
            # right now" - a saturated counter, a pack with no sensor fitted.
            if value is None:
                data[reg.key] = None
            else:
                data[reg.key] = (
                    round(value * reg.scale, 3) if reg.scale != 1.0 else value
                )
        return data, failed

    async def _read_all_v2(self, client: NinebotV2Client) -> dict[str, Any]:
        """Read the documented registers of a newer vehicle."""
        if client.serial:
            self.serial = client.serial
            self.model = self.model or "Ninebot (newer protocol)"

        board = await self._find_v2_board(client)
        data, failed = await self._read_board(client, board, registers_for_board(board))

        # The battery pack is a second board, read in the same session. A silent
        # one costs only its own registers, never the poll.
        bms_board = await self._find_v2_bms_board(client)
        if bms_board is not None:
            bms_data, bms_failed = await self._read_board(
                client, bms_board, V2_BMS_REGISTERS
            )
            data.update(bms_data)
            failed.extend(bms_failed)

        # The current value of each control, so its entity shows where the
        # setting stands. A control on the battery board is skipped when that
        # board did not answer. These must not fail the poll - a model may not
        # have every one - so a silent control is simply left unset.
        for control in (*V2_NUMBER_CONTROLS, *V2_SELECT_CONTROLS):
            ctrl_board = (
                bms_board
                if control.board == BOARD_KIND_BMS
                else board if board == BOARD_VCU else None
            )
            if ctrl_board is None:
                continue
            try:
                raw = await client.read_register(ctrl_board, control.index, 2)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Control %s did not read: %s", control.key, err)
                continue
            if len(raw) >= 2:
                data[control_data_key(control)] = int.from_bytes(raw[:2], "little")

        if not data:
            raise UpdateFailed(
                f"Connected but no register could be read ({len(failed)} attempted)"
            )
        if failed:
            _LOGGER.warning(
                "Read %d/%d registers; %d failed: %s",
                len(data),
                len(data) + len(failed),
                len(failed),
                ", ".join(failed),
            )
        return data

    async def _read_all_legacy(self, client: NinebotClient) -> dict[str, Any]:
            # Switched off, a scooter can still complete the handshake on its
            # Bluetooth board while the controller and battery stay silent. Every
            # read would then wait out its timeout, ~45 of them overrun the poll,
            # and the poll is counted as failed. One short controller read first
            # tells the two apart on any model: if it goes unanswered, keep the
            # last values and stop here.
            self._switched_off = not await client.controller_answers()
            if self._switched_off:
                _LOGGER.debug(
                    "%s: controller did not answer, so the scooter is switched "
                    "off; keeping the last values", self.address
                )
                return dict(self.data or {})

            # Device metadata: read once and cache.
            if self.serial is None:
                try:
                    raw_serial = await client.read_reg(CtrlIdx.NB_INF_SN)
                    # Keep the serial even when its series is one the parser does
                    # not know (a Max G2 starts "02G"). Storing it only after a
                    # successful parse meant re-reading it on every poll, forever.
                    self.serial = raw_serial
                    # The entities depend on it, and a renamed entry no longer
                    # carries the advertised name, so remember it.
                    if raw_serial.startswith(E2_PREFIXES) and self._model_family != "e2":
                        self._model_family = "e2"
                        self._persist({CONF_MODEL_FAMILY: "e2"})
                        self._entities_stale = True
                    parsed = SerialParser(raw_serial)
                    self.model = str(parsed)
                    self.hw_version = (
                        f"Rev {parsed.product_revision}, "
                        f"{parsed.production_date.year}/{parsed.production_date.month}"
                    )
                except Exception as err:  # noqa: BLE001 - metadata is best-effort
                    _LOGGER.debug("Could not read/parse serial number: %s", err)
                try:
                    self.sw_version = await client.read_reg(CtrlIdx.NB_FW_VER)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Could not read firmware version: %s", err)

            data: dict[str, Any] = {}
            failed: list[str] = []
            for idx in _ordered_registers():
                try:
                    val = await client.read_reg(idx)
                except Exception as err:  # noqa: BLE001 - one bad read must not fail the poll
                    _LOGGER.debug("Failed reading register %s: %s", idx, err)
                    failed.append(str(idx))
                    continue
                if isinstance(val, enum.Enum):
                    val = val.name
                data[str(idx)] = val

                # The BMS reports a placeholder 100% for a moment after the scooter
                # wakes, before it has measured the real charge - and we poll exactly
                # at wake-up. Re-read straight away (the session is healthiest here)
                # and prefer a non-placeholder value.
                if idx is BmsIdx.BAT_REMAINING_CAP_PERCENT and val == 100:
                    for _ in range(3):
                        await asyncio.sleep(2)
                        try:
                            retry = await client.read_reg(BmsIdx.BAT_REMAINING_CAP_PERCENT)
                        except Exception as err:  # noqa: BLE001
                            _LOGGER.debug("Battery re-read failed: %s", err)
                            break
                        if retry != 100:
                            _LOGGER.debug(
                                "Battery placeholder 100%% replaced by %s%%", retry
                            )
                            data[str(idx)] = retry
                            break

            if self.is_e2:
                for index in (*(c.index for c in E2_SELECT_CONTROLS), E2_RIDE_MODE_INDEX):
                    try:
                        raw = await client.read_raw(DeviceId.ES_CONTROL.value, index, 2)
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("E2 setting 0x%02X did not read: %s", index, err)
                        continue
                    if len(raw) >= 2:
                        data[e2_data_key(index)] = raw[0] | raw[1] << 8
                mode = data.get(e2_data_key(E2_RIDE_MODE_INDEX))
                data[E2_RIDE_MODE_KEY] = E2_RIDE_MODES.get(mode) if mode is not None else None

            if not data:
                # Nothing came back at all: the session is not usable. Fail the
                # poll instead of reporting success with an empty result, which
                # would advance "Last updated" and make stale values look fresh.
                raise UpdateFailed(
                    f"Connected but no register could be read ({len(failed)} attempted)"
                )

            if failed:
                # Surface partial polls: a silently skipped register otherwise looks
                # identical to an unchanged value, because entities fall back to the
                # last known reading.
                _LOGGER.warning(
                    "Read %d/%d registers; %d failed: %s",
                    len(data),
                    len(data) + len(failed),
                    len(failed),
                    ", ".join(failed),
                )

            return data

    async def async_capture_gatt(self) -> str | None:
        """Connect once purely to record the GATT layout, for diagnostics.

        Returns the error message if the attempt failed, else None. Used when a
        model has never connected successfully - the failure reason and the
        services it does expose are exactly what's needed to judge new hardware.
        """

        async def _noop(client: Any) -> None:
            return None

        try:
            if self.protocol == PROTOCOL_V2:
                await self._with_v2_client(_noop)
            else:
                await self._with_client(_noop)
        except Exception as err:  # noqa: BLE001 - diagnostics must never raise
            return str(err)
        return None

    async def async_write_and_verify(
        self, index: CtrlIdx | BmsIdx, raw_value: int
    ) -> Any:
        """Write a register and read it straight back.

        Returns the value read back (scaled, as read_reg returns it) so the caller
        can confirm the scooter actually accepted the change. Only the touched
        register is re-read - a full refresh would be ~45 round trips.
        """

        async def _write_read(client: NinebotClient) -> Any:
            await client.write_reg(index, raw_value)
            await asyncio.sleep(0.5)
            return await client.read_reg(index)

        result = await self._with_client(_write_read)

        if self.data is not None:
            updated = dict(self.data)
            updated[str(index)] = (
                result.name if isinstance(result, enum.Enum) else result
            )
            self.async_set_updated_data(updated)
        return result

    async def async_write_e2(self, index: int, value: int) -> int | None:
        """Write an E2 controller setting and read it back, as the app does."""

        async def _write_read(client: NinebotClient) -> int | None:
            await client.write_raw(DeviceId.ES_CONTROL.value, index, value)
            await asyncio.sleep(0.5)
            raw = await client.read_raw(DeviceId.ES_CONTROL.value, index, 2)
            return raw[0] | raw[1] << 8 if len(raw) >= 2 else None

        result = await self._with_client(_write_read)
        if self.data is not None and result is not None:
            self.async_set_updated_data({**self.data, e2_data_key(index): result})
        return result

    async def async_set_lock(self, locked: bool) -> bool:
        """Lock or unlock the scooter as the Segway app does.

        The app writes 1 to 0x70 to lock and 1 to 0x71 to unlock (seen in the E2
        Plus capture; the same pair locks a Xiaomi 1S). The lock state is bit 1 of
        the status word 0x1D, which only reports it: writing that bit, as this
        did before, changed nothing on a G30D.

        A locked scooter holds its motor, so locking is refused unless the
        scooter reports standing still. Returns whether the status bit follows.
        """

        async def _lock(client: NinebotClient) -> bool:
            if locked:
                raw = await client.read_raw(DeviceId.ES_CONTROL.value, _SPEED_INDEX, 2)
                speed = (
                    int.from_bytes(bytes(raw[:2]), "little", signed=True)
                    if len(raw) >= 2
                    else None
                )
                if speed != 0:
                    raise ScooterMoving(speed)
            await client.write_raw(
                DeviceId.ES_CONTROL.value, _LOCK_INDEX if locked else _UNLOCK_INDEX, 1
            )
            await asyncio.sleep(0.5)
            check = await client.read_reg_bytes(CtrlIdx.NB_INF_BOOL_LOCK)
            word = check[0] | check[1] << 8
            _LOGGER.debug("Status word after %s: 0x%04X", "lock" if locked else "unlock", word)
            return bool(word & 1 << _LOCK_BIT) is locked

        ok = await self._with_client(_lock)
        await self.async_request_refresh()
        return ok

    async def async_write_register(self, index: CtrlIdx | BmsIdx, raw_value: int) -> None:
        """Write a raw register value, then refresh so state reflects the device."""

        async def _write(client: NinebotClient) -> None:
            await client.write_reg(index, raw_value)

        await self._with_client(_write)
        await self.async_request_refresh()
