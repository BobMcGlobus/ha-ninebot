"""Constants for the Ninebot Scooter integration."""
from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "ninebot_scooter"

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.LOCK,
    Platform.BINARY_SENSOR,
]

# Speed override bounds, in km/h. The ceiling is what the Max hardware itself is
# built for (the unrestricted G30P variant tops out here); the floor keeps the
# scooter rideable.
MIN_SPEED_LIMIT = 6
MAX_SPEED_LIMIT = 30

# Entry data
CONF_APP_KEY = "app_key"  # hex-encoded 16-byte pairing key, persisted per entry
CONF_PROTOCOL = "protocol"
CONF_V2_PASSWORD = "v2_password"  # hex-encoded session password for newer models
CONF_V2_GENERATION = "v2_generation"  # which protocol generation the vehicle uses
CONF_V2_BLE_BOARD = "v2_ble_board"  # which board takes the handshake (0x04, or 0x21)
CONF_V2_BOARD = "v2_board"  # which board answers register reads on this vehicle
CONF_V2_BMS_BOARD = "v2_bms_board"  # which board the battery pack answers on
CONF_MODEL_FAMILY = "model_family"  # a classic family with its own settings, such as "e2"
# Set once a vehicle has proved it never acknowledges PAIR but reads fine anyway,
# so later polls skip a pairing wait that can only ever time out.
CONF_NO_BUTTON_PAIRING = "no_button_pairing"

# Which BLE dialect a vehicle speaks. Detected on the first connection and then
# remembered, because it decides which entities exist.
PROTOCOL_LEGACY = "legacy"  # E / MAX (G30) / F series - confirmed working
PROTOCOL_V2 = "v2"  # Max G3, G2, E-series mopeds - under active development

# Options
CONF_POLL_INTERVAL = "poll_interval"
DEFAULT_POLL_INTERVAL = 30  # seconds

CONF_POLL_TIMEOUT = "poll_timeout"
# How long a single poll may run before it is given up. It has to be bounded:
# an attempt started while the scooter is riding past a proxy would otherwise
# sit in the Bluetooth retries and block every later sighting. 45 s leaves room
# for a full 45-register read, which was measured at ~20 s over a proxy - and
# the scooter keeps advertising for ~18 minutes after being parked, so giving up
# early costs more than waiting does.
DEFAULT_POLL_TIMEOUT = 45  # seconds
MIN_POLL_TIMEOUT = 10
# A first pairing over a Bluetooth proxy can genuinely need minutes: the
# handshake waits for a button press that may take several tries.
MAX_POLL_TIMEOUT = 300
MIN_POLL_INTERVAL = 10
MAX_POLL_INTERVAL = 3600

CONF_PARKED_POLL_INTERVAL = "parked_poll_interval"
# Minutes between reads of a vehicle that is parked but still heard; 0 is off.
# Home Assistant only reports an advertisement that has changed, so without this
# a parked vehicle is read when it turns up and then not again until it is
# ridden, or leaves and comes back.
#
# Off by default: a sleeping F3 wakes and chimes on every read, and whether a
# read keeps the classic models (G30D and the like) from switching themselves
# off is unknown. If it does, a scooter left on at home drains its battery.
# 10 is the suggested value for owners who want a parked vehicle read. The
# default lives only here, so once a G30D confirms that auto-off still works,
# turning it on for everyone is this one line.
DEFAULT_PARKED_POLL_INTERVAL = 0  # minutes, 0 = off

# Which Bluetooth adapters and proxies may start a poll, by their source
# address; empty or absent lets any of them. Riding past a proxy on the way
# home started polls that broke off a few seconds later, and the failures
# backed off the poll that mattered, the one at the parking spot. Home
# Assistant still picks the proxy that connects; this only decides when.
CONF_POLL_SOURCES = "poll_sources"
# The weakest signal, in dBm, at which a poll may start; absent is no limit.
CONF_POLL_MIN_RSSI = "poll_min_rssi"
MIN_POLL_MIN_RSSI = -100
MAX_POLL_MIN_RSSI = -30
MAX_PARKED_POLL_INTERVAL = 1440  # one day
