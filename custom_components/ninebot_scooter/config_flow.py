"""Config and options flow for the Ninebot Scooter integration."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_PARKED_POLL_INTERVAL,
    CONF_POLL_INTERVAL,
    CONF_POLL_MIN_RSSI,
    CONF_POLL_SOURCES,
    CONF_POLL_TIMEOUT,
    CONF_V2_PASSWORD,
    DEFAULT_PARKED_POLL_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_POLL_TIMEOUT,
    DOMAIN,
    MAX_PARKED_POLL_INTERVAL,
    MAX_POLL_INTERVAL,
    MAX_POLL_MIN_RSSI,
    MAX_POLL_TIMEOUT,
    MIN_POLL_INTERVAL,
    MIN_POLL_MIN_RSSI,
    MIN_POLL_TIMEOUT,
)

# Older Ninebot scooters (E/MAX/F series) advertise with this manufacturer id.
_NINEBOT_MANUFACTURER_ID = 16974

# Newer models (G2/G3/F2/E3 ...) may advertise differently, so also recognise the
# usual advertised name prefixes. Anything not matched can still be picked
# manually - see async_step_user.
_NAME_PREFIXES = ("nbscooter", "ninebot", "segway", "nb-", "nbs")


def _source_options(
    hass: HomeAssistant, address: str | None, chosen: list[str]
) -> list[SelectOptionDict]:
    """Bluetooth adapters and proxies to choose from, those hearing it first.

    Each that hears the scooter right now shows its signal, which is what to
    go by when picking the ones at the parking spot. Chosen ones that are
    offline stay listed, so saving the form does not drop them.
    """
    heard: dict[str, int] = {}
    names: dict[str, str] = {}
    if address:
        for device in bluetooth.async_scanner_devices_by_address(
            hass, address, connectable=False
        ):
            heard[device.scanner.source] = device.advertisement.rssi
            names[device.scanner.source] = device.scanner.name
    # Added to Home Assistant in 2025; older versions list only those above.
    if current := getattr(bluetooth, "async_current_scanners", None):
        for scanner in current(hass):
            names.setdefault(scanner.source, scanner.name)
    for source in chosen:
        names.setdefault(source, source)

    def order(source: str) -> tuple[bool, int, str]:
        return (source not in heard, -heard.get(source, -999), names[source].lower())

    return [
        SelectOptionDict(
            value=source,
            label=f"{names[source]} · {heard[source]} dBm" if source in heard else names[source],
        )
        for source in sorted(names, key=order)
    ]


def _is_ninebot(discovery_info: BluetoothServiceInfoBleak) -> bool:
    """Known-good match: the manufacturer id used by supported models."""
    return _NINEBOT_MANUFACTURER_ID in discovery_info.manufacturer_data


def _looks_like_ninebot(discovery_info: BluetoothServiceInfoBleak) -> bool:
    """Looser match, including models we don't formally support yet."""
    if _is_ninebot(discovery_info):
        return True
    name = (discovery_info.name or "").lower()
    if name.startswith(_NAME_PREFIXES):
        return True
    # Newer models (e.g. Max G3) advertise their serial number as the BLE name,
    # such as "1CGBC2510C1691": 14 alphanumeric characters, no separators.
    raw = discovery_info.name or ""
    return len(raw) == 14 and raw.isalnum() and raw.isupper() and any(c.isdigit() for c in raw)


class NinebotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Ninebot scooters."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, str] = {}

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle the bluetooth discovery step."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        if not _looks_like_ninebot(discovery_info):
            return self.async_abort(reason="not_supported")
        self._discovery_info = discovery_info
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm discovery."""
        assert self._discovery_info is not None
        title = self._discovery_info.name or self._discovery_info.address
        if user_input is not None:
            return self.async_create_entry(title=title, data={})

        self._set_confirm_only()
        self.context["title_placeholders"] = {"name": title}
        return self.async_show_form(
            step_id="bluetooth_confirm", description_placeholders={"name": title}
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the user step to pick a discovered device."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=self._discovered_devices[address], data={}
            )

        current_addresses = self._async_current_ids()
        candidates = [
            info
            for info in async_discovered_service_info(self.hass, False)
            if info.address not in current_addresses
        ]

        # Prefer devices we recognise; if none look like a scooter, offer every
        # nearby device rather than dead-ending. Models we don't formally support
        # yet (e.g. newer G-series) can then at least be attempted, and the
        # resulting logs/diagnostics tell us what they speak.
        recognised = [info for info in candidates if _looks_like_ninebot(info)]
        showing_all = not recognised
        for info in recognised or candidates:
            self._discovered_devices[info.address] = info.name or info.address

        if not self._discovered_devices:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): vol.In(self._discovered_devices)}
            ),
            description_placeholders={
                "note": (
                    "No known Ninebot scooter was found nearby, so all Bluetooth "
                    "devices are listed. Picking an unsupported model may not work "
                    "- please share the diagnostics if it fails."
                )
                if showing_all
                else ""
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> NinebotOptionsFlow:
        """Get the options flow for this handler."""
        return NinebotOptionsFlow()


class NinebotOptionsFlow(OptionsFlow):
    """Handle options (poll interval)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # A pairing password belongs with the device rather than the options,
            # and the protocol layer needs it as 16 raw bytes - so reject anything
            # that isn't, instead of breaking setup later.
            # Absent and empty mean different things. An empty field is the owner
            # clearing it; a missing one is a caller that did not send it - an
            # API call setting the poll interval, say - and must not delete a key
            # that may have taken a capture to recover.
            submitted = CONF_V2_PASSWORD in user_input
            password = str(user_input.pop(CONF_V2_PASSWORD, "") or "").replace(" ", "")
            if not submitted:
                password = self.config_entry.data.get(CONF_V2_PASSWORD, "")
            if password:
                try:
                    if len(bytes.fromhex(password)) != 16:
                        raise ValueError
                except ValueError:
                    errors[CONF_V2_PASSWORD] = "invalid_password"
            # Nothing chosen and no limit are the same as never set.
            if not user_input.get(CONF_POLL_SOURCES):
                user_input.pop(CONF_POLL_SOURCES, None)
            if user_input.get(CONF_POLL_MIN_RSSI) is not None:
                user_input[CONF_POLL_MIN_RSSI] = int(user_input[CONF_POLL_MIN_RSSI])
            else:
                user_input.pop(CONF_POLL_MIN_RSSI, None)
            if not errors:
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data={**self.config_entry.data, CONF_V2_PASSWORD: password}
                    if password
                    else {
                        k: v
                        for k, v in self.config_entry.data.items()
                        if k != CONF_V2_PASSWORD
                    },
                )
                return self.async_create_entry(title="", data=user_input)

        current = self.config_entry.options.get(
            CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL
        )
        current_timeout = self.config_entry.options.get(
            CONF_POLL_TIMEOUT, DEFAULT_POLL_TIMEOUT
        )
        current_parked = self.config_entry.options.get(
            CONF_PARKED_POLL_INTERVAL, DEFAULT_PARKED_POLL_INTERVAL
        )
        current_sources = list(self.config_entry.options.get(CONF_POLL_SOURCES) or [])
        current_min_rssi = self.config_entry.options.get(CONF_POLL_MIN_RSSI)
        schema = vol.Schema(
            {
                vol.Required(CONF_POLL_INTERVAL, default=current): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_POLL_INTERVAL,
                        max=MAX_POLL_INTERVAL,
                        step=5,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                # Reads a vehicle that is parked but still heard, in minutes; 0
                # is off. A read can wake a sleeping vehicle, and some chime.
                vol.Required(
                    CONF_PARKED_POLL_INTERVAL, default=current_parked
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=MAX_PARKED_POLL_INTERVAL,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                # Bounds how long one poll may run. Too low cuts off a reading
                # that would have completed; too high lets an attempt started
                # out of range block the sightings that follow it.
                vol.Required(
                    CONF_POLL_TIMEOUT, default=current_timeout
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_POLL_TIMEOUT,
                        max=MAX_POLL_TIMEOUT,
                        step=5,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                # Where a poll may start: which adapters must hear the scooter,
                # and how strongly. Home Assistant still picks the one that
                # connects.
                vol.Optional(
                    CONF_POLL_SOURCES, default=current_sources
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=_source_options(
                            self.hass, self.config_entry.unique_id, current_sources
                        ),
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(
                    CONF_POLL_MIN_RSSI,
                    description={"suggested_value": current_min_rssi},
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_POLL_MIN_RSSI,
                        max=MAX_POLL_MIN_RSSI,
                        step=1,
                        unit_of_measurement="dBm",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                # Newer vehicles that are already linked to the official app will
                # not accept a new pairing. If you can recover the password the
                # app uses, this is where it goes.
                vol.Optional(
                    CONF_V2_PASSWORD,
                    default=self.config_entry.data.get(CONF_V2_PASSWORD, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            }
        )
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )
