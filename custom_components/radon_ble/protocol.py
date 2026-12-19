"""Bluetooth protocol for RadonEye (FTLAB) and EcoQube Flex (Ecosense) radon monitors.

READ-ONLY BY DESIGN. Each device family has a fixed allow-list of read commands
and `_frame()` refuses to build anything else. Nothing here changes settings,
sets the clock, clears logs or starts a firmware update on the device.

RadonEye part is derived from jdeath/rd200v2 (MIT, Copyright (c) 2023 jdeath).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import struct
import time
from typing import Any

from bleak import BleakClient, BleakError
from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

_LOGGER = logging.getLogger(__name__)

# GATT channels
UUID_READ = "00001525-0000-1000-8000-00805f9b34fb"
UUID_WRITE = "00001524-0000-1000-8000-00805f9b34fb"
UUID_READ_NORDIC = "00001525-1212-efde-1523-785feabcd123"
UUID_WRITE_NORDIC = "00001524-1212-efde-1523-785feabcd123"

# RadonEye read commands: 0x50 measurement, 0x51 uptime/peak (old models), 0x40 peak + versions.
RADONEYE_ALLOWED = frozenset({0x50, 0x51, 0x40})

# EcoQube Flex read commands: 0x40 measurement, 0x43 whole hourly log, 0x44 last N log entries
# (N = 0 returns just the last log key). Nothing else is ever sent to a Flex.
FLEX_CMD_MEASUREMENT = 0x40
FLEX_CMD_LOG_ALL = 0x43
FLEX_CMD_LOG_LAST = 0x44
FLEX_RSP_LOG_END = 0x45
FLEX_ALLOWED = frozenset({FLEX_CMD_MEASUREMENT, FLEX_CMD_LOG_ALL, FLEX_CMD_LOG_LAST})
FLEX_LOG_DEPTH = 720  # ring buffer in the device: 30 days of hourly values
FLEX_MEASUREMENT_LEN = 156
FLEX_MEASUREMENT_LEN_FULL = 160

RADONEYE_TIMEOUT = 60
FLEX_TIMEOUT = 180


class RadonError(Exception):
    """Reading the device failed."""


@dataclasses.dataclass
class RadonData:
    """One reading of a device."""

    serial: str = ""
    hardware: str = ""
    firmware: str = ""
    sensors: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class FlexLog:
    """Hourly log entries downloaded from an EcoQube Flex."""

    device_last_key: int | None = None
    # list of {"key": int, "ts": unix seconds (UTC) | None, "bq": int}, ordered by key
    entries: list[dict[str, Any]] = dataclasses.field(default_factory=list)


# --------------------------------------------------------------------------- names


def is_flex(name: str | None) -> bool:
    """EcoQube Flex: 'FR:' + serial with 'EF' at positions 7-8, e.g. FR:KA12EF000123:0035000081."""
    return bool(name) and name.startswith("FR:") and len(name) >= 9 and name[7:9] == "EF"


def is_supported(name: str | None) -> bool:
    """RadonEye or EcoQube Flex advertisement name."""
    return bool(name) and name.startswith("FR:") and len(name) >= 5


def stable_name(name: str) -> str:
    """Name without the hourly changing suffix of the Flex: FR:KA12EF000123."""
    if is_flex(name):
        parts = name.split(":")
        return f"FR:{parts[1]}" if len(parts) >= 2 else name
    return name


def model_name(name: str) -> str:
    if is_flex(name):
        return "EcoQube Flex"
    if name.startswith("FR:PE"):
        return "RadonEye Plus2"
    if name.startswith("FR:H"):
        return "RadonEye HG"
    return "RadonEye RD200"


def flex_from_advertisement(name: str) -> tuple[int | None, int | None]:
    """Current radon (Bq/m³) and last log key from the Flex name suffix, no connection needed."""
    parts = name.split(":")
    suffix = parts[2] if len(parts) >= 3 else ""
    if len(suffix) >= 10 and suffix[:10].isdigit():
        return int(suffix[0:4]), int(suffix[4:9])
    return None, None


# --------------------------------------------------------------------------- frames


def _flex_checksum(data: bytes) -> int:
    return (0xFF - (sum(data) & 0xFF)) & 0xFF


def _flex_checksum_ok(frame: bytes) -> bool:
    return len(frame) >= 2 and frame[-1] == _flex_checksum(frame[:-1])


def _flex_frame(cmd: int, data: bytes = b"") -> bytes:
    """[cmd, data..., checksum]. Refuses anything that is not a read command."""
    if cmd not in FLEX_ALLOWED:
        raise ValueError(f"EcoQube Flex: command 0x{cmd:02X} is not a read command")
    body = bytes([cmd]) + data
    return body + bytes([_flex_checksum(body)])


def _radoneye_frame(cmd: int) -> bytes:
    if cmd not in RADONEYE_ALLOWED:
        raise ValueError(f"RadonEye: command 0x{cmd:02X} is not a read command")
    return bytes([cmd])


# --------------------------------------------------------------------------- transport


async def _start_notify(client: BleakClient, uuid: str, handler: Any, attempts: int = 3) -> None:
    """RadonEye with a weak signal often rejects the first start_notify after connecting."""
    for attempt in range(1, attempts + 1):
        try:
            await client.start_notify(uuid, handler)
            return
        except BleakError:
            if attempt == attempts:
                raise
            try:
                await client.stop_notify(uuid)
            except Exception:  # noqa: BLE001 - notifications may not be enabled at all
                pass
            await asyncio.sleep(attempt)


async def _request(
    client: BleakClient,
    uuid_read: str,
    uuid_write: str,
    payload: bytes,
    min_len: int,
    timeout: float,
    response: bool | None = None,
) -> list[bytes]:
    """Send one read command and collect notifications until min_len bytes arrived (or timeout)."""
    frames: list[bytes] = []
    received = asyncio.Event()

    def handler(_: Any, data: bytearray) -> None:
        frames.append(bytes(data))
        received.set()

    await _start_notify(client, uuid_read, handler)
    try:
        if response is None:
            await client.write_gatt_char(uuid_write, payload)
        else:
            await client.write_gatt_char(uuid_write, payload, response=response)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            received.clear()
            try:
                await asyncio.wait_for(received.wait(), max(0.05, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                break
            if sum(len(f) for f in frames) >= min_len:
                # the device may keep sending padding; wait until it goes quiet
                while True:
                    count = len(frames)
                    await asyncio.sleep(0.4)
                    if len(frames) == count:
                        break
                break
    finally:
        try:
            await client.stop_notify(uuid_read)
        except Exception:  # noqa: BLE001 - device may already be gone
            pass
    return frames


async def _connect(ble_device: BLEDevice) -> BleakClientWithServiceCache:
    return await establish_connection(BleakClientWithServiceCache, ble_device, ble_device.address)


# --------------------------------------------------------------------------- RadonEye


async def read_radoneye(ble_device: BLEDevice) -> RadonData:
    """Read a RadonEye (RD200 V1/V2, HG, Plus2). Only 0x50, 0x51 and 0x40 are sent."""
    name = ble_device.name or ""
    data = RadonData()
    client = await _connect(ble_device)
    try:
        async with asyncio.timeout(RADONEYE_TIMEOUT):
            if name.startswith("FR:R2"):
                await _radoneye_v1(client, data)
            else:
                await _radoneye_v2(client, data, plus2=name.startswith("FR:PE"))
    except BleakError as err:
        if "not found" in str(err):
            await client.clear_cache()
        raise RadonError(str(err)) from err
    except TimeoutError as err:
        raise RadonError("timeout") from err
    finally:
        await client.disconnect()
    if data.sensors.get("radon") is None:
        raise RadonError("no measurement received")
    return data


def _first(frames: list[bytes], cmd: int) -> bytes | None:
    for frame in frames:
        if frame and frame[0] == cmd:
            return frame
    return frames[0] if frames else None


async def _radoneye_v2(client: BleakClient, data: RadonData, plus2: bool) -> None:
    uuid_read, uuid_write = (UUID_READ_NORDIC, UUID_WRITE_NORDIC) if plus2 else (UUID_READ, UUID_WRITE)
    s = data.sensors

    raw = _first(await _request(client, uuid_read, uuid_write, _radoneye_frame(0x50), 8, 15), 0x50)
    _LOGGER.debug("RadonEye 0x50: %s", raw.hex() if raw else None)
    if plus2 and raw is not None and len(raw) >= 18:
        # now, 1 day, 2 days, 7 days, month, peak, pulses, pulses 10 min (u16 LE)
        v = struct.unpack("<8H", raw[2:18])
        s["radon"], s["radon_1day_level"] = float(v[0]), float(v[1])
        s["radon_1month_level"] = float(v[4]) if v[4] else None  # 0 until a full month is measured
        s["radon_peak"] = float(v[5])
        s["radon_C_now"], s["radon_C_last"] = int(v[6]), int(v[7])
    elif raw is not None and len(raw) >= 8:
        s["radon"], s["radon_1day_level"], s["radon_1month_level"] = (
            float(x) for x in struct.unpack("<3H", raw[2:8])
        )
        if len(raw) >= 12:
            s["radon_C_now"], s["radon_C_last"] = struct.unpack("<2H", raw[8:12])

    if not plus2:  # Plus2 does not answer 0x40; its peak is in 0x50
        raw = _first(await _request(client, uuid_read, uuid_write, _radoneye_frame(0x40), 53, 5), 0x40)
        _LOGGER.debug("RadonEye 0x40: %s", raw.hex() if raw else None)
        if raw is not None and len(raw) >= 53:
            s["radon_peak"] = float(struct.unpack("<H", raw[51:53])[0])
            data.firmware = raw[22:30].decode("ascii", "ignore").strip("\x00 ")
            data.hardware = raw[16:21].decode("ascii", "ignore").strip("\x00 ")

    raw = _first(await _request(client, uuid_read, uuid_write, _radoneye_frame(0x51), 8, 5), 0x51)
    _LOGGER.debug("RadonEye 0x51: %s", raw.hex() if raw else None)
    if raw is not None and len(raw) >= 8:
        _set_uptime(s, struct.unpack("<I", raw[4:8])[0] * 60)


async def _radoneye_v1(client: BleakClient, data: RadonData) -> None:
    """Old RD200 (FR:R2): values are float pCi/L on the Nordic channel."""
    s = data.sensors
    raw = _first(await _request(client, UUID_READ_NORDIC, UUID_WRITE_NORDIC, _radoneye_frame(0x50), 13, 5), 0x50)
    if raw is not None and len(raw) >= 14:
        pci = struct.unpack("<3f", raw[2:14])
        s["radon"], s["radon_1day_level"], s["radon_1month_level"] = (round(v * 37, 1) for v in pci)
    raw = _first(await _request(client, UUID_READ_NORDIC, UUID_WRITE_NORDIC, _radoneye_frame(0x51), 16, 5), 0x51)
    if raw is not None and len(raw) >= 16:
        s["radon_peak"] = round(struct.unpack("<f", raw[12:16])[0] * 37, 1)
        _set_uptime(s, struct.unpack("<I", raw[4:8])[0] * 60)


def _set_uptime(s: dict[str, Any], seconds: int) -> None:
    s["radon_uptime"] = seconds
    d, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    m, sec = divmod(rest, 60)
    s["radon_uptime_string"] = f"{d}d {h:02d}:{m:02d}:{sec:02d}"


# --------------------------------------------------------------------------- EcoQube Flex


async def read_flex(ble_device: BLEDevice, last_key: int | None) -> tuple[RadonData, FlexLog]:
    """Read an EcoQube Flex: 0x40 measurement, then the hourly log entries newer than last_key."""
    data = RadonData()
    log = FlexLog()
    client = await _connect(ble_device)
    try:
        async with asyncio.timeout(FLEX_TIMEOUT):
            clock, elapsed = await _flex_measurement(client, data)
            try:
                await _flex_log(client, log, last_key, clock, elapsed)
            except (BleakError, TimeoutError) as err:  # the log must not break the measurement
                _LOGGER.warning("EcoQube Flex log download failed: %r", err)
    except BleakError as err:
        if "not found" in str(err):
            await client.clear_cache()
        raise RadonError(str(err)) from err
    except TimeoutError as err:
        raise RadonError("timeout") from err
    finally:
        await client.disconnect()
    if data.sensors.get("radon") is None:
        raise RadonError("no measurement received")
    return data, log


async def _flex_measurement(client: BleakClient, data: RadonData) -> tuple[int | None, int | None]:
    """0x40 -> 160-byte frame: serial, firmware, settings, device clock, averages (Bq and pCi)."""
    frames = await _request(
        client, UUID_READ, UUID_WRITE, _flex_frame(FLEX_CMD_MEASUREMENT), FLEX_MEASUREMENT_LEN, 15, response=False
    )
    raw = b"".join(frames)
    _LOGGER.debug("EcoQube Flex 0x40 (%d B): %s", len(raw), raw.hex())
    if len(raw) < FLEX_MEASUREMENT_LEN or raw[0] not in (FLEX_CMD_MEASUREMENT, 0x14):
        _LOGGER.warning("EcoQube Flex 0x40: short or invalid answer")
        return None, None
    r = raw[:FLEX_MEASUREMENT_LEN]
    # the frame is 160 B (checksum at byte 159), followed by padding up to ~237 B
    if not (_flex_checksum_ok(raw[:FLEX_MEASUREMENT_LEN_FULL]) or _flex_checksum_ok(r) or _flex_checksum_ok(raw)):
        _LOGGER.warning("EcoQube Flex 0x40: checksum mismatch, values may be wrong: %s", raw.hex())
    data.serial = r[1:13].decode("ascii", "ignore").strip("\x00 ")
    data.firmware = r[13:19].decode("ascii", "ignore").strip("\x00 ")
    clock = struct.unpack_from("<I", r, 28)[0]
    d, h, m, sec = r[32], r[33], r[34], r[35]
    elapsed = ((d * 24 + h) * 60 + m) * 60 + sec
    s = data.sensors
    _set_uptime(s, elapsed)

    def block(offset: int) -> tuple[int, int, int]:  # average, max, min (Bq/m³)
        return struct.unpack_from("<HHH", r, offset)

    now, day1, day30, long_term = block(38), block(57), block(114), block(133)
    s["radon"] = float(now[0])
    s["radon_1day_level"] = float(day1[0]) if day1[0] > 0 else None  # 0 until a full day is measured
    s["radon_1month_level"] = float(day30[0]) if day30[0] > 0 else None
    peak = max(now[1], day1[1], day30[1], long_term[1])
    s["radon_peak"] = float(peak) if peak > 0 else None
    return clock, elapsed


async def _flex_log(
    client: BleakClient, log: FlexLog, last_key: int | None, clock: int | None, elapsed: int | None
) -> None:
    """Download hourly entries newer than last_key (0x44 N), or the whole log (0x43) when unknown."""
    frames = await _request(
        client, UUID_READ, UUID_WRITE, _flex_frame(FLEX_CMD_LOG_LAST, b"\x00\x00"), 4, 5, response=False
    )
    raw = _first(frames, FLEX_RSP_LOG_END)
    if raw is None or len(raw) < 4 or raw[0] != FLEX_RSP_LOG_END:
        _LOGGER.warning("EcoQube Flex: last log key not received")
        return
    device_key = struct.unpack_from("<H", raw, 1)[0]
    log.device_last_key = device_key
    if last_key is None:
        command = _flex_frame(FLEX_CMD_LOG_ALL, b"\x01")
    else:
        delta = (device_key - last_key) & 0xFFFF
        if delta == 0:
            return
        if delta >= FLEX_LOG_DEPTH:
            command = _flex_frame(FLEX_CMD_LOG_ALL, b"\x01")
        else:
            command = _flex_frame(FLEX_CMD_LOG_LAST, struct.pack("<H", delta))

    # every notification is one frame; the end is marked by a 0x45 frame
    chunks: list[bytes] = []
    done = asyncio.Event()

    def handler(_: Any, data: bytearray) -> None:
        frame = bytes(data)
        if frame and frame[0] == FLEX_RSP_LOG_END:
            done.set()
        elif frame and frame[0] in (FLEX_CMD_LOG_ALL, FLEX_CMD_LOG_LAST):
            chunks.append(frame)

    await _start_notify(client, UUID_READ, handler)
    try:
        await client.write_gatt_char(UUID_WRITE, command, response=False)
        try:
            await asyncio.wait_for(done.wait(), 40)
        except asyncio.TimeoutError:
            _LOGGER.warning("EcoQube Flex: log timeout after %d frames", len(chunks))
    finally:
        try:
            await client.stop_notify(UUID_READ)
        except Exception:  # noqa: BLE001
            pass

    start = clock - elapsed if clock is not None and elapsed is not None else None
    entries: dict[int, dict[str, Any]] = {}
    for b in chunks:
        # [cmd, u16 frame key, count, mode, ...]; mode 0: u32 base time + u16 base key,
        # otherwise: 2 bytes ?, u8 base hour, u16 base key; then count x u16 Bq/m³, checksum
        if len(b) < 6:
            continue
        count, mode = b[3], b[4]
        length = (12 if mode == 0 else 11) + 2 * count
        if len(b) < length:
            continue
        if not _flex_checksum_ok(b[:length]):
            _LOGGER.warning("EcoQube Flex: log frame with bad checksum, parsed anyway: %s", b[:length].hex())
        if mode == 0:
            base_ts = struct.unpack_from("<I", b, 5)[0]
            base_key = struct.unpack_from("<H", b, 9)[0]
            first = 11
            ts_of = lambda i, t=base_ts: t + i * 3600  # noqa: E731
        else:
            base_hour = b[7]
            base_key = struct.unpack_from("<H", b, 8)[0]
            first = 10
            ts_of = (lambda i, h=base_hour: start + (h + i) * 3600) if start is not None else (lambda i: None)  # noqa: E731
        for i in range(count):
            key = (base_key + i) & 0xFFFF
            entries[key] = {"key": key, "ts": ts_of(i), "bq": struct.unpack_from("<H", b, first + 2 * i)[0]}
    log.entries = sorted(entries.values(), key=lambda e: e["key"])
    _LOGGER.debug("EcoQube Flex: %d log entries from %d frames (device key %d)", len(log.entries), len(chunks), device_key)
