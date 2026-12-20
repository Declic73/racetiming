"""MYLAPS / AMB "P3" binary protocol (RC4, DR5, AMBrc, TranX3, ChipX/ProChip, BIB decoders).

Wire format (all integers little-endian)::

    SOR(0x8E) VERSION(1) LENGTH(2) CRC(2) FLAGS(2) TOR(2) {TOF(1) LEN(1) DATA(LEN)}* EOR(0x8F)

- LENGTH is the unescaped record length, SOR and EOR included.
- CRC is CRC16 (poly 0x1021, init 0xFFFF, decoder-specific update) over the unescaped
  record with the CRC bytes zeroed.
- Between SOR and EOR, bytes 0x8A..0x8F are sent as ESC(0x8D) followed by byte + 0x20.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from typing import Any

SOR = 0x8E
EOR = 0x8F
ESC = 0x8D
ESC_OFFSET = 0x20
DEFAULT_VERSION = 0x02
DEFAULT_PORT = 5403
HEADER = struct.Struct("<BBHHHH")  # SOR, version, length, crc, flags, tor
_ESCAPED = frozenset(range(0x8A, 0x90))


class TOR(IntEnum):
    """Type of record."""

    RESET = 0x00
    PASSING = 0x01
    STATUS = 0x02
    VERSION = 0x03
    RESEND = 0x04
    CLEAR_PASSING = 0x05
    SERVER_SETTINGS = 0x13
    SESSION = 0x15
    NETWORK_SETTINGS = 0x16
    WATCHDOG = 0x18
    PING = 0x20
    GET_TIME = 0x24
    GENERAL_SETTINGS = 0x28
    SIGNALS = 0x2D
    LOOP_TRIGGER = 0x2F
    GPS_INFO = 0x30
    FIRST_CONTACT = 0x45
    TIMELINE = 0x4A
    ERROR = 0xFFFF


# Field kinds: "u" unsigned little-endian int, "s" ASCII string, "t" microseconds since epoch.
_GENERAL_FIELDS: dict[int, tuple[str, str]] = {
    0x81: ("decoder_id", "u"),
    0x83: ("controller_id", "u"),
    0x85: ("request_id", "u"),
}

_FIELDS: dict[int, dict[int, tuple[str, str]]] = {
    TOR.PASSING: {
        0x01: ("passing_number", "u"),
        0x03: ("transponder", "u"),
        0x04: ("rtc_time", "t"),
        0x05: ("strength", "u"),
        0x06: ("hits", "u"),
        0x08: ("flags", "u"),
        0x0A: ("tran_code", "s"),
        0x0E: ("user_flag", "u"),
        0x0F: ("driver_id", "u"),
        0x10: ("utc_time", "t"),
        0x13: ("rtc_id", "u"),
        0x14: ("sport", "u"),
        0x30: ("voltage_raw", "u"),
        0x31: ("temperature_raw", "u"),
    },
    TOR.STATUS: {
        0x01: ("noise", "u"),
        0x06: ("gps", "u"),
        0x07: ("temperature", "u"),
        0x0A: ("sat_in_use", "u"),
        0x0B: ("loop_triggers", "u"),
        0x0C: ("input_voltage_raw", "u"),
    },
    TOR.VERSION: {
        0x01: ("decoder_type", "u"),
        0x02: ("description", "s"),
        0x03: ("version", "s"),
        0x04: ("release", "u"),
        0x08: ("registration", "u"),
        0x0A: ("build_number", "u"),
        0x0C: ("options", "u"),
    },
    TOR.RESEND: {0x01: ("from", "u"), 0x02: ("until", "u")},
    TOR.GET_TIME: {0x01: ("rtc_time", "t"), 0x04: ("flags", "u"), 0x05: ("utc_time", "t")},
    TOR.ERROR: {0x01: ("code", "u"), 0x02: ("description", "s")},
}

ERROR_CODES = {
    1: "CRC error",
    2: "SOR missing",
    3: "Header corrupt",
    4: "TOR unknown",
    5: "Parameters missing",
    6: "Record too long",
}


class ProtocolError(ValueError):
    pass


def _crc_table() -> tuple[int, ...]:
    table = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_CRC_TABLE = _crc_table()


def crc16(data: bytes | bytearray | memoryview) -> int:
    """CRC as implemented in the decoder firmware (not the textbook CRC-CCITT update)."""
    crc = 0xFFFF
    table = _CRC_TABLE
    for byte in data:
        crc = (table[crc >> 8] ^ (crc << 8) ^ byte) & 0xFFFF
    return crc


def escape(data: bytes | bytearray) -> bytes:
    out = bytearray()
    for byte in data:
        if byte in _ESCAPED:
            out.append(ESC)
            out.append(byte + ESC_OFFSET)
        else:
            out.append(byte)
    return bytes(out)


def unescape(data: bytes | bytearray) -> bytes:
    if ESC not in data:
        return bytes(data)
    out = bytearray()
    it = iter(data)
    for byte in it:
        if byte == ESC:
            nxt = next(it, None)
            if nxt is None:
                raise ProtocolError("dangling escape byte")
            out.append(nxt - ESC_OFFSET)
        else:
            out.append(byte)
    return bytes(out)


def us_to_datetime(us: int) -> datetime:
    """Decoder RTC as naive wall-clock time (the decoder clock is usually set to local time)."""
    return datetime(1970, 1, 1) + timedelta(microseconds=us)


def us_to_utc(us: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=us)


@dataclass(frozen=True, slots=True)
class Record:
    tor: int
    fields: dict[str, Any]
    unknown: dict[int, bytes] = field(default_factory=dict)
    version: int = DEFAULT_VERSION
    flags: int = 0

    @property
    def type_name(self) -> str:
        try:
            return TOR(self.tor).name
        except ValueError:
            return f"TOR_0x{self.tor:04X}"

    @property
    def is_passing(self) -> bool:
        return self.tor == TOR.PASSING

    @property
    def transponder_key(self) -> str | None:
        """Identity of the transponder: numeric id, else the TRAN_CODE string."""
        if "transponder" in self.fields:
            return str(self.fields["transponder"])
        return self.fields.get("tran_code")

    @property
    def time_us(self) -> int | None:
        """Passing time in microseconds: decoder RTC, else GPS UTC."""
        return self.fields.get("rtc_time", self.fields.get("utc_time"))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type_name.lower()}
        for name, value in self.fields.items():
            if name in ("rtc_time", "utc_time"):
                out[f"{name}_us"] = value
                out[name] = (us_to_utc(value) if name == "utc_time" else us_to_datetime(value)).isoformat()
            else:
                out[name] = value
        if self.unknown:
            out["unknown_fields"] = {f"0x{k:02X}": v.hex() for k, v in self.unknown.items()}
        return out


def _decode_value(kind: str, raw: bytes) -> Any:
    if kind == "s":
        return raw.rstrip(b"\x00").decode("ascii", errors="replace")
    return int.from_bytes(raw, "little")


def _derive(tor: int, fields: dict[str, Any]) -> None:
    if tor == TOR.PASSING:
        if "voltage_raw" in fields:
            fields["voltage"] = fields["voltage_raw"] / 10
        if "temperature_raw" in fields:
            fields["temperature"] = fields["temperature_raw"] - 100
    elif tor == TOR.STATUS:
        if "input_voltage_raw" in fields:
            fields["input_voltage"] = fields["input_voltage_raw"] / 10
    elif tor == TOR.ERROR:
        if "code" in fields and "description" not in fields:
            fields["description"] = ERROR_CODES.get(fields["code"], "unknown")


def decode_frame(frame: bytes | bytearray, *, verify_crc: bool = True) -> Record:
    """Decode one escaped frame, SOR..EOR inclusive."""
    if len(frame) < 2 or frame[0] != SOR or frame[-1] != EOR:
        raise ProtocolError("frame must start with SOR and end with EOR")
    rec = bytes([SOR]) + unescape(frame[1:-1]) + bytes([EOR])
    if len(rec) < HEADER.size + 1:
        raise ProtocolError(f"frame too short ({len(rec)} bytes)")
    _, version, length, crc, flags, tor = HEADER.unpack_from(rec)
    if length != len(rec):
        raise ProtocolError(f"length mismatch: header {length}, actual {len(rec)}")
    if verify_crc:
        calc = crc16(rec[:4] + b"\x00\x00" + rec[6:])
        if calc != crc:
            raise ProtocolError(f"CRC mismatch: header 0x{crc:04X}, computed 0x{calc:04X}")

    specs = _FIELDS.get(tor, {})
    fields: dict[str, Any] = {}
    unknown: dict[int, bytes] = {}
    pos, end = HEADER.size, len(rec) - 1
    while pos < end:
        if pos + 2 > end:
            raise ProtocolError("truncated field header")
        tof, size = rec[pos], rec[pos + 1]
        raw = rec[pos + 2 : pos + 2 + size]
        if len(raw) != size:
            raise ProtocolError(f"truncated field 0x{tof:02X}")
        spec = specs.get(tof) or _GENERAL_FIELDS.get(tof)
        if spec:
            fields[spec[0]] = _decode_value(spec[1], raw)
        else:
            unknown[tof] = raw
        pos += 2 + size
    _derive(tor, fields)
    return Record(tor=tor, fields=fields, unknown=unknown, version=version, flags=flags)


def encode_record(
    tor: int, fields: list[tuple[int, bytes]] = (), *, version: int = DEFAULT_VERSION, flags: int = 0
) -> bytes:
    """Build an escaped frame. `fields` are (TOF, raw little-endian bytes)."""
    body = b"".join(bytes((tof, len(raw))) + raw for tof, raw in fields)
    rec = bytearray(HEADER.pack(SOR, version, HEADER.size + len(body) + 1, 0, flags, tor))
    rec += body
    rec.append(EOR)
    struct.pack_into("<H", rec, 4, crc16(rec))
    return bytes([SOR]) + escape(rec[1:-1]) + bytes([EOR])


def u32(value: int) -> bytes:
    return struct.pack("<I", value)


def version_request() -> bytes:
    """The decoder only returns the fields named (with empty data) in a query."""
    return encode_record(TOR.VERSION, [(tof, b"") for tof in _FIELDS[TOR.VERSION]])


def get_time_request() -> bytes:
    return encode_record(TOR.GET_TIME, [(0x01, b"")])


def resend_request(first: int, last: int) -> bytes:
    """Ask the decoder to resend passings `first`..`last` (inclusive passing numbers)."""
    return encode_record(TOR.RESEND, [(0x01, u32(first)), (0x02, u32(last))])


class FrameReader:
    """Splits a TCP byte stream into SOR..EOR frames, skipping garbage between them."""

    def __init__(self, max_frame: int = 8192) -> None:
        self._buf = bytearray()
        self._max = max_frame
        self.skipped_bytes = 0

    def feed(self, data: bytes) -> list[bytes]:
        buf = self._buf
        buf += data
        frames: list[bytes] = []
        while True:
            start = buf.find(SOR)
            if start < 0:
                self.skipped_bytes += len(buf)
                buf.clear()
                break
            if start:
                self.skipped_bytes += start
                del buf[:start]
            end = buf.find(EOR, 1)
            nxt = buf.find(SOR, 1, end if end >= 0 else len(buf))
            if nxt > 0:  # truncated frame followed by a new one: resync
                self.skipped_bytes += nxt
                del buf[:nxt]
                continue
            if end < 0:
                if len(buf) > self._max:
                    self.skipped_bytes += 1
                    del buf[:1]
                    continue
                break
            frames.append(bytes(buf[: end + 1]))
            del buf[: end + 1]
        return frames
