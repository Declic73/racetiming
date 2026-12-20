"""Fake P3 decoder for developing without hardware.

Drivers lap around a virtual track: lap times vary around the average (normal, `deviation` seconds) and never go
below the minimum lap time.
Emits passings and status like a real decoder and answers VERSION/RESEND/GET_TIME.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import struct
import time

from .protocol import TOR, FrameReader, ProtocolError, decode_frame, encode_record, u32


def u16(value: int) -> bytes:
    return struct.pack("<H", value)


def u64(value: int) -> bytes:
    return struct.pack("<Q", value)


def simulated_transponders(drivers: int) -> list[int]:
    """Transponder numbers of the simulated drivers: 1001111, 1002222, …"""
    return [1000000 + 1111 * i for i in range(1, drivers + 1)]


def lap_range(lap_seconds: float, min_lap_seconds: float, deviation: float) -> str:
    """The lap times simulated drivers do, e.g. "15 s ± 0.8 s, min 14 s"."""
    return f"{lap_seconds:g} s ± {deviation:g} s, min {min_lap_seconds:g} s"


class Simulator:
    def __init__(
        self,
        drivers: int = 5,
        lap_seconds: float = 30.0,
        min_lap_seconds: float = 28.0,
        deviation: float = 1.0,
        speed: float = 1.0,
        drop_every: int = 0,
        decoder_id: int = 0x000405FC,
        seed: int | None = None,
        transponders: list[int] | None = None,  # the drivers' transponders (default: simulated ones, `drivers` of them)
    ) -> None:
        self.transponders = transponders if transponders is not None else simulated_transponders(drivers)
        self.lap_seconds = lap_seconds
        self.min_lap_seconds = min(min_lap_seconds, lap_seconds)
        self.deviation = deviation
        self.speed = speed
        self.drop_every = drop_every
        self.decoder_id = decoder_id
        self.rng = random.Random(seed)
        self.history: dict[int, bytes] = {}
        self.clients: set[asyncio.StreamWriter] = set()
        self.stopped: set[int] = set()  # drivers standing still on the track: no crossings until removed from here
        self._number = 0
        self._t0 = time.monotonic()
        # Decoder clock in local wall time, like timing software usually sets it.
        self._rtc0 = int((time.time() + time.localtime().tm_gmtoff) * 1_000_000)

    def rtc_us(self) -> int:
        return self._rtc0 + int((time.monotonic() - self._t0) * self.speed * 1_000_000)

    def _general(self) -> list[tuple[int, bytes]]:
        return [(0x81, u32(self.decoder_id))]

    def _broadcast(self, frame: bytes) -> None:
        for writer in list(self.clients):
            writer.write(frame)

    def emit_passing(self, transponder: int) -> None:
        self._number += 1
        frame = encode_record(
            TOR.PASSING,
            [
                (0x01, u32(self._number)),
                (0x03, u32(transponder)),
                (0x04, u64(self.rtc_us())),
                (0x05, u16(self.rng.randint(90, 160))),
                (0x06, u16(self.rng.randint(20, 60))),
                (0x08, u16(0)),
                *self._general(),
            ],
        )
        self.history[self._number] = frame
        if self.drop_every and self._number % self.drop_every == 0:
            return  # simulate a lost passing; still available through RESEND
        self._broadcast(frame)

    def status_frame(self) -> bytes:
        return encode_record(
            TOR.STATUS,
            [(0x01, u16(self.rng.randint(15, 30))), (0x07, u16(31)), (0x0B, bytes([0])), (0x0C, bytes([124])), *self._general()],
        )

    def lap_time(self) -> float:
        """Seconds for one lap: normal around the average, drawn again when below the minimum (so laps do not pile up
        exactly at the minimum). The minimum is never above the average, so a draw is kept at least half the time."""
        for _ in range(50):
            if (lap := self.rng.gauss(self.lap_seconds, self.deviation)) >= self.min_lap_seconds:
                return lap
        return self.min_lap_seconds

    async def _transponder(self, transponder: int, first_at_us: int | None = None) -> None:
        if first_at_us is None:  # drivers spread around the track
            await asyncio.sleep(self.rng.uniform(0, self.lap_seconds) / self.speed)
        else:  # lined up: first crossing at this decoder time
            await asyncio.sleep(max(0.0, (first_at_us - self.rtc_us()) / 1_000_000 / self.speed))
        while True:
            if transponder not in self.stopped:  # a stopped car keeps its place: it crosses again on a later lap
                self.emit_passing(transponder)
            await asyncio.sleep(self.lap_time() / self.speed)

    def line_up(self, transponders: list[int], start_us: int, gap: float = 0.5) -> None:
        """Restart these drivers so they cross the line in this order, like a race grid behind the line: the first `gap`
        seconds after `start_us` (decoder clock; or after now if that has passed), then one every `gap`. Later laps as
        usual. Call from the simulator's event loop."""
        base_us = max(start_us, self.rtc_us())
        for i, transponder in enumerate(transponders):
            if (task := self._drivers.get(transponder)) is None:
                continue
            task.cancel()
            at_us = base_us + int((i + 1) * gap * 1_000_000)
            self._drivers[transponder] = asyncio.create_task(self._transponder(transponder, at_us))

    async def _status(self) -> None:
        while True:
            await asyncio.sleep(5)
            self._broadcast(self.status_frame())

    def _reply(self, writer: asyncio.StreamWriter, frame: bytes) -> None:
        try:
            request = decode_frame(frame)
        except ProtocolError:
            writer.write(encode_record(TOR.ERROR, [(0x01, u16(1)), *self._general()]))
            return
        if request.tor == TOR.VERSION:
            writer.write(
                encode_record(
                    TOR.VERSION,
                    [(0x01, bytes([0x10])), (0x02, b"P3 simulator"), (0x03, b"1.0"), *self._general()],
                )
            )
        elif request.tor == TOR.RESEND:
            first, last = request.fields.get("from", 1), request.fields.get("until", self._number)
            for number in range(first, last + 1):
                if number in self.history:
                    writer.write(self.history[number])
        elif request.tor == TOR.GET_TIME:
            writer.write(encode_record(TOR.GET_TIME, [(0x01, u64(self.rtc_us())), *self._general()]))

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.clients.add(writer)
        frames = FrameReader()
        try:
            while data := await reader.read(4096):
                for frame in frames.feed(data):
                    self._reply(writer, frame)
                await writer.drain()
        except OSError:
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    async def start(self, host: str = "127.0.0.1", port: int = 5403) -> int:
        """Listen and let the drivers lap; returns the TCP port (pass 0 for any free port)."""
        self._server = await asyncio.start_server(self._handle, host, port)
        self._drivers = {t: asyncio.create_task(self._transponder(t)) for t in self.transponders}
        self._status_task = asyncio.create_task(self._status())
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        tasks = [*self._drivers.values(), self._status_task]
        for task in tasks:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*tasks)
        self._server.close()
        for writer in list(self.clients):
            writer.close()
        await self._server.wait_closed()

    async def serve(self, host: str = "127.0.0.1", port: int = 5403) -> None:
        port = await self.start(host, port)
        print(f"P3 simulator listening on {host}:{port}: {len(self.transponders)} drivers, "
              f"laps {lap_range(self.lap_seconds, self.min_lap_seconds, self.deviation)}"
              + (f", speed x{self.speed:g}" if self.speed != 1 else ""))
        print("Transponders:", ", ".join(map(str, self.transponders)))
        try:
            await self._server.serve_forever()
        finally:
            await self.stop()
