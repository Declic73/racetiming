"""Asyncio TCP client for a P3 decoder: reconnects, resends missed passings, tracks the decoder clock."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import BinaryIO

from .laps import PassingSequencer
from .protocol import (
    DEFAULT_PORT, TOR, FrameReader, ProtocolError, Record, decode_frame, get_time_request, resend_request,
    version_request,
)

MAX_CLOCK_RTT = 0.5  # seconds; slower GET_TIME round trips give a poor clock estimate


@dataclass(frozen=True, slots=True)
class Connected:
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class Disconnected:
    reason: str


@dataclass(frozen=True, slots=True)
class Received:
    record: Record


@dataclass(frozen=True, slots=True)
class FrameError:
    error: str
    frame: bytes


@dataclass(frozen=True, slots=True)
class ResendRequested:
    first: int
    last: int


@dataclass(frozen=True, slots=True)
class ClockSync:
    """Decoder RTC minus PC clock (time.time()), in microseconds, from a GET_TIME round trip."""

    offset_us: int
    rtt_us: int


Event = Connected | Disconnected | Received | FrameError | ResendRequested | ClockSync


def _enable_keepalive(sock: socket.socket | None) -> None:
    """Detect a pulled cable / dead decoder within ~11 s even when no data flows."""
    if sock is None:
        return
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (("TCP_KEEPIDLE", 5), ("TCP_KEEPINTVL", 2), ("TCP_KEEPCNT", 3)):
        if hasattr(socket, name):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


class DecoderClient:
    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        reconnect_delay: float = 3.0,
        connect_timeout: float = 5.0,
        resend_missing: bool = True,
        query_version: bool = True,
        clock_sync_interval: float | None = None,
        raw_log: BinaryIO | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.reconnect_delay = reconnect_delay
        self.connect_timeout = connect_timeout
        self.resend_missing = resend_missing
        self.query_version = query_version
        self.clock_sync_interval = clock_sync_interval
        self.raw_log = raw_log
        self._sequencer = PassingSequencer()
        self._time_sent: float | None = None

    def resume_after(self, decoder_id: int | None, passing_number: int, transponder_key: str, time_us: int) -> None:
        """Last passing already stored: passings missed since then are requested with RESEND."""
        self._sequencer.remember(decoder_id, passing_number, transponder_key, time_us)

    async def _request_time(self, writer: asyncio.StreamWriter) -> None:
        while True:
            self._time_sent = time.time()
            writer.write(get_time_request())
            await asyncio.sleep(self.clock_sync_interval)

    def _clock_sync(self, record: Record) -> ClockSync | None:
        sent, self._time_sent = self._time_sent, None
        if sent is None or "rtc_time" not in record.fields:
            return None
        now = time.time()
        if now - sent > MAX_CLOCK_RTT:
            return None
        return ClockSync(record.fields["rtc_time"] - int((sent + now) / 2 * 1_000_000), int((now - sent) * 1_000_000))

    async def events(self) -> AsyncIterator[Event]:
        """Yield events forever, reconnecting whenever the link drops."""
        while True:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port), self.connect_timeout
                )
            except (OSError, TimeoutError) as exc:
                yield Disconnected(f"connect to {self.host}:{self.port} failed: {exc or type(exc).__name__}")
                await asyncio.sleep(self.reconnect_delay)
                continue

            _enable_keepalive(writer.get_extra_info("socket"))
            yield Connected(self.host, self.port)
            reason = "connection closed by decoder"
            clock_task = None
            try:
                if self.query_version:
                    writer.write(version_request())
                if self.clock_sync_interval:
                    clock_task = asyncio.create_task(self._request_time(writer))
                frames = FrameReader()
                while data := await reader.read(65536):
                    if self.raw_log is not None:
                        self.raw_log.write(data)
                        self.raw_log.flush()
                    for frame in frames.feed(data):
                        try:
                            record = decode_frame(frame)
                        except ProtocolError as exc:
                            yield FrameError(str(exc), frame)
                            continue
                        if record.tor == TOR.GET_TIME:
                            if sync := self._clock_sync(record):
                                yield sync
                            continue
                        if record.is_passing:
                            fresh, gap = self._sequencer.accept(record)
                            if gap and self.resend_missing:
                                writer.write(resend_request(*gap))
                                yield ResendRequested(*gap)
                            if not fresh:
                                continue
                        yield Received(record)
                    await writer.drain()
            except OSError as exc:
                reason = f"connection lost: {exc}"
            finally:
                if clock_task is not None:
                    clock_task.cancel()
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
            yield Disconnected(reason)
            await asyncio.sleep(self.reconnect_delay)
