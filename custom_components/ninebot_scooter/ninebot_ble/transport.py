from __future__ import annotations

import asyncio
import enum
import logging
import secrets
import time
from binascii import hexlify
from struct import pack
from typing import Any

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak_retry_connector import establish_connection, retry_bluetooth_connection_error
from ._miauth.nbcrypto import NbCrypto

from .register import BmsIdx, CtrlIdx, get_register_desc
from .util import link_mtu

_LOGGER = logging.getLogger(__name__)

NORDIC_UART_RX_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NORDIC_UART_TX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

# Newer Segway-Ninebot models (Max G3, E-series ...) expose their own service -
# the tail is ASCII for "ninebot" - and speak a different, encrypted protocol on
# it. They often still advertise the classic Nordic UART service above, but never
# answer on it, so its presence alone means nothing.
NINEBOT_V2_SERVICE_UUID = "6e400001-0000-0000-006e-696e65626f74"


class Command(enum.Enum):
    READ = 0x01
    """Read control table data."""
    WRITE = 0x02
    """Write control table data, with reply."""
    WRITE_ACK_NO_REPLY = 0x03
    """Write control table data, without reply."""
    READ_ACK = 0x04
    """Response packet to instruction reading."""
    WRITE_ACK = 0x05
    """Response packet to instruction writing."""
    INIT = 0x5B
    PING = 0x5C
    PAIR = 0x5D


class DeviceId(enum.Enum):
    ES_CONTROL = 0x20
    """Master control of electric scooter (ES)"""
    ES_BLE = 0x21
    """Bluetooth instrument of ES"""
    ES_BATT = 0x22
    """Built-in battery of ES"""
    PC = 0x3D
    """PC upper computer connected through serial port/CAN debugger/IoT equipment"""
    PHONE = 0x3E
    """Mobile phone linked through Bluetooth serial port (BLE)"""


# Commands whose payload is key material: PING sends the app key, and the reply
# to INIT returns the vehicle's BLE key. Never log their payloads.
_KEY_BEARING = (Command.INIT, Command.PING)


def _redacted_hex(frame: bytes) -> str:
    """Hex of a decrypted frame, with the payload hidden if it carries a key."""
    if len(frame) > 7 and frame[5] in {c.value for c in _KEY_BEARING}:
        return f"{hexlify(frame[:7]).upper().decode()}<{len(frame) - 7} bytes redacted>"
    return hexlify(frame).upper().decode()


class Packet:
    MAGIC = [0x5A, 0xA5]
    """All packets sent to scooter must start with this preamble."""

    def __init__(
        self,
        source: DeviceId,
        target: DeviceId,
        command: Command,
        data_index: int,
        data: list[int] | bytes | None = None,
    ) -> None:
        self.source = source
        self.target = target
        self.command = command
        self.data_index = data_index
        self.data_segment = list(data) if data else []

    def pack(self) -> bytearray:
        payload = pack(
            "BBBBB", len(self.data_segment), self.source.value, self.target.value, self.command.value, self.data_index
        ) + bytes(self.data_segment)
        return bytearray(bytes(self.MAGIC) + payload)

    @staticmethod
    def unpack(data: bytearray) -> Packet | None:
        if len(data) < 7 or list(data[:2]) != Packet.MAGIC:
            return None
        segment_len = data[2]
        if len(data) < 7 + segment_len:
            return None
        try:
            source, target, command = DeviceId(data[3]), DeviceId(data[4]), Command(data[5])
        except ValueError:
            # Scooters push packets of their own - a Max G2 sends 0x6E and 0x21
            # unprompted - and raising here meant raising inside the Bluetooth
            # notify callback. Nothing we sent is waiting on these; drop them.
            return None
        return Packet(source, target, command, data[6], list(data[7:]))

    def __str__(self) -> str:
        ds = ""
        if len(self.data_segment) > 0:
            if self.command in _KEY_BEARING:
                # PING carries the app key, the INIT reply the vehicle's BLE key.
                # Debug logs get posted in public issues; these must not be in them.
                ds = f", data=<{len(self.data_segment)} bytes redacted>"
            else:
                ds = ", data=" + hexlify(bytes(self.data_segment)).upper().decode()
        return (
            f"Packet[{self.source.name} -> {self.target.name},"
            f" cmd={self.command.name}, idx={self.data_index:02X}{ds}]"
        )


class NinebotClient:
    def __init__(
        self,
        app_key: bytes | None = None,
        *,
        bound_to_app: bool = False,
        whole_frames: bool = False,
    ) -> None:
        # The app key is registered on the scooter during pairing. Reuse a
        # persisted key across sessions so pairing (a power-button press) is only
        # needed once; fall back to a random key if none is supplied.
        self.app_key = app_key if app_key is not None else secrets.token_bytes(16)
        # A vehicle already bound to the Segway app holds the app's key, so with
        # that key we can talk exactly as the app does: as the phone, no PING,
        # and the session key derived straight after INIT. Taken from an iOS
        # Bluetooth capture of the app connecting to a Max G2 (#13).
        self.bound_to_app = bound_to_app
        self.source = DeviceId.PHONE if bound_to_app else DeviceId.PC
        self.crypto = NbCrypto()
        self.receive_queue: asyncio.Queue[Packet] = asyncio.Queue(100)
        self.receive_buffer = bytearray()
        self.client: BleakClient | None = None
        # Populated on connect: {service_uuid: [characteristic_uuid, ...]}. Useful
        # for diagnosing models we don't support yet, which use different UUIDs.
        self.gatt_services: dict[str, list[str]] = {}
        # True when the vehicle never acknowledged PAIR yet read fine anyway.
        self.paired_without_confirmation = False
        # Send each frame in one write, for boards that drop a frame in pieces.
        self.whole_frames = whole_frames
        # ATT MTU of the link, when the stack knows it; set on connect.
        self.mtu: int | None = None

    async def connect(
        self,
        device: BLEDevice,
        pair_timeout: float = 45.0,
        skip_pairing: bool = False,
    ) -> None:
        """Connect and handshake the scooter.

        This function must be called before any other. ``pair_timeout`` bounds how
        long the initial pairing waits for the user to press the power button.
        ``skip_pairing`` goes straight to the encrypted session, for vehicles
        already known never to acknowledge PAIR - waiting for them costs twenty
        seconds of every poll and can only ever time out.
        """
        self.crypto.set_name(device.name.encode() if device.name else b"Unnamed")

        _LOGGER.info("Connecting to %s (%s): ...", device.name, device.address)
        self.client = await establish_connection(BleakClient, device, device.address)
        self.mtu = link_mtu(self.client)
        _LOGGER.debug(
            "Link MTU %s",
            self.mtu if self.mtu is not None else "unknown (stack reports a placeholder)",
        )

        # Record the GATT layout before touching any characteristic, so that an
        # unsupported model still reports what it offers instead of only failing.
        self.gatt_services = {
            str(service.uuid): [str(char.uuid) for char in service.characteristics]
            for service in self.client.services
        }
        if NORDIC_UART_TX_UUID not in [
            uuid for uuids in self.gatt_services.values() for uuid in uuids
        ]:
            raise TimeoutError(
                "Scooter does not expose the expected Nordic UART service - this "
                f"model is probably not supported yet. Services seen: {self.gatt_services}"
            )

        await self.client.start_notify(NORDIC_UART_TX_UUID, self._read_callback)

        _LOGGER.debug("Authenticating ...")

        # Init
        try:
            resp = await self.request(Packet(self.source, DeviceId.ES_BLE, Command.INIT, 0))
        except TimeoutError:
            # Silence on the very first packet, on a model that also offers the
            # newer Ninebot service, means we are talking the wrong protocol
            # entirely rather than having a connection problem.
            if any(
                uuid.lower() == NINEBOT_V2_SERVICE_UUID for uuid in self.gatt_services
            ):
                raise TimeoutError(
                    "This scooter uses Segway-Ninebot's newer BLE protocol "
                    f"(service {NINEBOT_V2_SERVICE_UUID}), which this integration "
                    "does not support yet. Models such as the Max G3 are affected: "
                    "they still advertise the classic service but never answer on it"
                ) from None
            raise
        received_key = resp.data_segment[:16]
        received_serial = resp.data_segment[16:]

        _LOGGER.debug("> BLE key received (%d bytes)", len(received_key))
        _LOGGER.debug("> Serial: %s", bytes(received_serial).decode())
        self.crypto.set_ble_data(received_key)

        if self.bound_to_app:
            await self._pair_as_app(received_serial)
            return

        # Ping
        resp = await self.request(Packet(self.source, DeviceId.ES_BLE, Command.PING, 0, self.app_key))
        if resp.data_index == 0:
            # Zero (0) indicates we are not paired yet. Loop for a bounded time
            # waiting for the user to confirm pairing with the power button.
            paired = False
            deadline = time.time() + (0.0 if skip_pairing else pair_timeout)
            while time.time() < deadline:
                await asyncio.sleep(1.0)
                # Sending pair request here seem to pair the device. Unclear why.
                await self.send(Packet(self.source, DeviceId.ES_BLE, Command.PAIR, 0, received_serial))
                try:
                    resp = await self.receive()
                except TimeoutError:
                    pass
                if resp.command == Command.PING and resp.data_index == 1:
                    self.crypto.set_app_data(self.app_key)
                    paired = True
                    break
                if resp.command == Command.PAIR and resp.data_index == 1:
                    paired = True
                    break
                # If we get here, the button on the scooter need to be pressed.
                _LOGGER.info("Please press power button on scooter!")
            if not paired:
                # Some models never acknowledge PAIR and have no way to confirm
                # it either - on an F65I a short power press only toggles the
                # headlight. But INIT already established an encrypted session
                # and returned the vehicle's key and serial, so the session may
                # be usable regardless. Find out by reading, rather than
                # insisting on a confirmation the vehicle may not implement.
                if not skip_pairing:
                    _LOGGER.debug("PAIR never acknowledged; trying the session anyway")
                if not await self._any_session_key_works(received_key):
                    raise TimeoutError(
                        "Pairing not confirmed, and the scooter did not answer an "
                        "encrypted read either. On models that pair this way, press "
                        "the power button once while setup is waiting; if a short "
                        "press only toggles the headlight, this model does not use "
                        "button pairing and is not supported over this protocol"
                    )
                self.paired_without_confirmation = True
                _LOGGER.log(
                    logging.DEBUG if skip_pairing else logging.INFO,
                    "Scooter never acknowledged pairing but answers encrypted "
                    "reads; continuing without it",
                )
                return

        # Final PAIR handshake. Best-effort: some firmwares don't acknowledge a
        # redundant PAIR when the scooter is already registered from a previous
        # session, so a missing response here must not fail the connection - the
        # encrypted session is already established for reads.
        try:
            await self.request(
                Packet(self.source, DeviceId.ES_BLE, Command.PAIR, 0, received_serial),
                timeout=3,
            )
        except TimeoutError:
            _LOGGER.debug("Final PAIR not acknowledged; continuing (likely already paired)")

        # Settle on the session key. Which derivation the scooter expects depends
        # on its pairing state, and picking wrong fails *silently*: the scooter
        # simply cannot decrypt our requests and never answers, so every register
        # read times out. Probe with a cheap read and fall back to the other
        # derivation rather than guessing.
        if not await self._any_session_key_works(received_key):
            raise TimeoutError(
                "Scooter never answered an encrypted read. Either it needs "
                "re-pairing (remove and re-add the integration, then press "
                "the power button), or this model uses a newer protocol "
                "that is not supported yet"
            )

        _LOGGER.debug("Connected and authenticated successfully!")

    async def _pair_as_app(self, received_serial: list[int]) -> None:
        """Authenticate the way the Segway app does, with the app's own key.

        The app never sends PING: the vehicle has held its key since the app
        bound it, so the key never goes over the air. The session key becomes
        SHA1(app key, BLE key) straight after INIT, and PAIR(serial) is the first
        frame under it, sent with the counter at 2 as the app's is. Replaying
        this against the capture gives the app's INIT and PAIR frames byte for
        byte. The vehicle answers PAIR with index 1; anything else means it does
        not hold this key.
        """
        self.crypto.set_app_data(self.app_key)
        # encrypt() steps the counter before use; from 1 the PAIR goes out as 2.
        self.crypto.it = max(self.crypto.it, 1)
        rejected = (
            "The scooter did not accept the pairing password as the Segway app's "
            "key. Check it is the <SERIAL>_decrypt value for this scooter's serial"
        )
        try:
            resp = await self.request(
                Packet(self.source, DeviceId.ES_BLE, Command.PAIR, 0, received_serial)
            )
        except TimeoutError:
            # A wrong key fails silently: the vehicle cannot authenticate the
            # frame, so it never answers.
            raise TimeoutError(rejected) from None
        if resp.data_index != 1:
            raise TimeoutError(f"{rejected} (PAIR answered {resp.data_index})")
        _LOGGER.debug("Authenticated with the Segway app's key")

    async def _any_session_key_works(self, received_key: bytes) -> bool:
        """Try each key derivation in turn, returning True on the first that reads.

        Which derivation the scooter expects depends on its pairing state, and
        picking wrong fails *silently*: it simply cannot decrypt our requests and
        never answers, so every register read times out. Probe rather than guess.
        """
        if await self._session_works():
            return True
        _LOGGER.debug("Session key rejected; retrying with the app-data key")
        self.crypto.set_app_data(self.app_key)
        if await self._session_works():
            return True
        _LOGGER.debug("App-data key rejected too; retrying with the BLE-data key")
        self.crypto.set_ble_data(received_key)
        return await self._session_works()

    async def controller_answers(self) -> bool:
        """Whether the controller answers a short read.

        A vehicle that is switched off keeps only its Bluetooth board awake, so
        the handshake can succeed while the controller and battery stay silent.
        """
        return await self._session_works()

    async def _session_works(self) -> bool:
        """Cheap probe read to verify the encrypted session is understood."""
        try:
            await self.request(
                Packet(self.source, DeviceId.ES_CONTROL, Command.READ, 0x1A, [2]),
                timeout=3,
            )
        except TimeoutError:
            return False
        return True

    async def disconnect(self) -> None:
        if self.client and self.client.is_connected:
            await self.client.stop_notify(NORDIC_UART_TX_UUID)
            await self.client.disconnect()
            self.client = None

    @retry_bluetooth_connection_error()
    async def send(self, packet: Packet) -> None:
        """Send a BLE-UART packet to scooter."""
        assert self.client is not None, "Must be connected first."
        _LOGGER.debug("Sending %s", packet)
        msg = self.crypto.encrypt(packet.pack())
        # The encrypted PING still carries the app key.
        secret = packet.command in _KEY_BEARING
        if not self.whole_frames:
            size = 20
            kwargs: dict[str, Any] = {}
        else:
            # Classic boards put a frame back together from 20-byte writes. An
            # E2's does not: it takes each write as a whole frame and drops the
            # pieces, so INIT (13 bytes) was answered and the app-key PAIR (27)
            # never was - what #4 found on the newer protocol. Write the frame
            # in one go, without response as the app does, unless the link has
            # said it is too small for that.
            size = max(self.mtu - 3, 20) if self.mtu else len(msg)
            kwargs = {"response": False}
        for start in range(0, len(msg), size):
            buf = msg[start : start + size]
            _LOGGER.debug(
                "Sending chunk %d/%d: %s",
                start + len(buf),
                len(msg),
                "<redacted>" if secret else hexlify(buf).upper().decode(),
            )
            await self.client.write_gatt_char(NORDIC_UART_RX_UUID, buf, **kwargs)

    @property
    def is_connected(self) -> bool:
        """Returns True if scooter is connected, otherwise False."""
        return self.client is not None and self.client.is_connected

    async def receive(self, timeout: float = 1) -> Packet:
        """Receive one BLE-UART packet from scooter."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.receive_queue.empty():
                await asyncio.sleep(0.1)
                continue
            return await self.receive_queue.get()
        raise TimeoutError("Timeout receiving packet")

    async def request(self, request: Packet, timeout: float = 5) -> Packet:
        """Sends request and returns matching response.

        Helper that combines send() and receive(). This function only works for some types of
        messages (e.g. register and symmetric send/receive packets).
        """
        command_replies = {Command.READ: Command.READ_ACK}
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                await self.send(request)

                while time.time() < deadline:
                    recv_packet = await self.receive()
                    if (
                        recv_packet.source == request.target
                        and recv_packet.target == request.source
                        and recv_packet.command == command_replies.get(request.command, request.command)
                        and (request.command.value > 0x5 or recv_packet.data_index == request.data_index)
                    ):
                        return recv_packet
                raise TimeoutError(f"Timeout waiting for response for: {request}")
            except TimeoutError:
                _LOGGER.debug("Retrying request ...")
        raise TimeoutError(f"Did not get a response on {request}")

    async def read_reg_bytes(self, index: CtrlIdx | BmsIdx) -> list[int]:
        """Read a register's raw bytes, before any unpacking or scaling.

        Needed to modify single bits of a packed status word without disturbing
        the other flags in it.
        """
        target = DeviceId.ES_CONTROL if isinstance(index, CtrlIdx) else DeviceId.ES_BATT
        reg = get_register_desc(index)

        data: list[int] = []
        for i in range(reg.index_len):
            resp = await self.request(
                Packet(self.source, target, Command.READ, reg.index_start + i, [reg.read_len])
            )
            data.extend(resp.data_segment)
        return data

    async def read_raw(self, board: int, index: int, length: int) -> list[int]:
        """Read one register by its raw address, with no table lookup.

        The register tables only describe what is already known. Finding what a
        model keeps where needs a way to ask for an address nobody has named yet.
        """
        try:
            target = DeviceId(board)
        except ValueError:
            known = ", ".join(f"0x{d.value:02X} ({d.name})" for d in DeviceId)
            raise ValueError(
                f"0x{board:02X} is not a board this protocol addresses. Known: {known}"
            ) from None
        resp = await self.request(
            Packet(self.source, target, Command.READ, index, [length])
        )
        return list(resp.data_segment[:length])

    async def write_raw(self, board: int, index: int, value: int) -> None:
        """Write a 16-bit value to a register by its raw address (0x03, no reply).

        Read the register back to confirm, as the official app does.
        """
        target = DeviceId(board)
        payload = [value & 0xFF, (value >> 8) & 0xFF]
        _LOGGER.debug("Writing 0x%02X on board 0x%02X = %d", index, board, value)
        await self.send(
            Packet(self.source, target, Command.WRITE_ACK_NO_REPLY, index, payload)
        )

    async def read_reg(self, index: CtrlIdx | BmsIdx) -> Any:
        """Read scooter memory register.

        Just tell which one and this function will do the rest.
        """
        reg = get_register_desc(index)
        data = await self.read_reg_bytes(index)

        unpacked = reg.unpacker(data)
        if reg.scaler:
            unpacked = reg.scaler(unpacked)
        return unpacked

    async def write_reg(self, index: CtrlIdx | BmsIdx, value: int) -> None:
        """Write a 16-bit little-endian raw value to a control-table register.

        ``value`` is the raw register value (i.e. already scaled to the device's
        integer representation, NOT the human-facing unit). Uses the
        "write, no reply" command (0x03); confirm the effect by re-reading the
        register afterwards.

        NOTE: the write path is community-derived and not verified across all
        models/firmwares. Callers should treat writes as best-effort and read
        back to confirm.
        """
        if isinstance(index, CtrlIdx):
            target = DeviceId.ES_CONTROL
        else:
            target = DeviceId.ES_BATT

        reg = get_register_desc(index)
        payload = [value & 0xFF, (value >> 8) & 0xFF]
        _LOGGER.debug("Writing register %s (0x%02X) = %d", index, reg.index_start, value)
        await self.send(Packet(self.source, target, Command.WRITE_ACK_NO_REPLY, reg.index_start, payload))

    async def _read_callback(self, _: BleakGATTCharacteristic, data: bytearray) -> None:
        if list(data[:2]) == Packet.MAGIC:
            self.receive_buffer = data
        else:
            self.receive_buffer += data

        decrypted = self.crypto.decrypt(self.receive_buffer)
        total_len = self.receive_buffer[2] + 7
        _LOGGER.debug("Decrypted %d/%d: %s", len(decrypted), total_len, _redacted_hex(bytes(decrypted)))
        if len(decrypted) == total_len:
            packet = Packet.unpack(decrypted)
            if packet is None:
                _LOGGER.debug(
                    "Ignoring packet with unknown board or command (cmd 0x%02X)",
                    decrypted[5] if len(decrypted) > 5 else -1,
                )
            else:
                await self.receive_queue.put(packet)
        elif len(decrypted) >= total_len:
            self.receive_buffer = bytearray()
            _LOGGER.warning(
                "Malformed packet received, expected packet size %d bytes, received %d bytes",
                total_len,
                len(decrypted),
            )
