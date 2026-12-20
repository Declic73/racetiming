import asyncio
import time
import unittest

from p3decoder.client import ClockSync, DecoderClient, Received, ResendRequested
from p3decoder.discover import identify
from p3decoder.laps import LapTracker, PassingSequencer
from p3decoder.protocol import (
    EOR, SOR, TOR, FrameReader, ProtocolError, Record, decode_frame, encode_record, resend_request, u32,
)
from p3decoder.simulator import Simulator

# Frames with the values of passings recorded by our own RC4 decoder (ID 272417), with the firmware CRC that the
# collector checks on every frame from it. The status frame's CRC (0x8C7E) holds a reserved byte, sent escaped.
PASSING = bytes.fromhex(
    "8e023300a545000001000104f22b0500030402d175000408206052fd116306000502a2000602c80208020000"
    "8104212804008f"
)
PASSING_2 = bytes.fromhex(
    "8e0233005388000001000104f02b0500030402d175000408404616fc116306000502a700060213020802000081"
    "04212804008f"
)
ESCAPED_STATUS = bytes.fromhex("8e021c007e8dac0000020001021e00070214000c01788104212804008f")


class ProtocolTests(unittest.TestCase):
    def test_passing(self):
        r = decode_frame(PASSING)
        self.assertEqual(r.tor, TOR.PASSING)
        self.assertEqual(r.fields["passing_number"], 338930)
        self.assertEqual(r.fields["transponder"], 7721218)
        self.assertEqual(r.fields["rtc_time"], 1797778775892000)
        self.assertEqual(r.fields["strength"], 162)
        self.assertEqual(r.fields["hits"], 712)
        self.assertEqual(r.fields["decoder_id"], 272417)

    def test_second_passing(self):
        r = decode_frame(PASSING_2)
        self.assertEqual(r.fields["passing_number"], 338928)
        self.assertEqual(r.fields["decoder_id"], 0x00042821)
        self.assertEqual(r.fields["rtc_time"], 0x00066311FC164640)

    def test_escaped_crc_status(self):
        r = decode_frame(ESCAPED_STATUS)
        self.assertEqual(r.tor, TOR.STATUS)
        self.assertEqual(r.fields["temperature"], 20)
        self.assertEqual(r.fields["noise"], 30)
        self.assertEqual(r.fields["input_voltage"], 12.0)

    def test_corrupted_frame_rejected(self):
        bad = bytearray(PASSING)
        bad[20] ^= 0x01
        with self.assertRaisesRegex(ProtocolError, "CRC"):
            decode_frame(bytes(bad))

    def test_roundtrip_with_reserved_bytes(self):
        values = [0x8D8E8F8A, 0x8F, 0x8E8D]
        frame = encode_record(TOR.PASSING, [(0x01, u32(values[0])), (0x03, u32(values[1])), (0x05, values[2].to_bytes(2, "little"))])
        self.assertNotIn(SOR, frame[1:-1])
        self.assertNotIn(EOR, frame[1:-1])
        r = decode_frame(frame)
        self.assertEqual((r.fields["passing_number"], r.fields["transponder"], r.fields["strength"]), tuple(values))

    def test_resend_request_fields(self):
        r = decode_frame(resend_request(5, 0x8F))
        self.assertEqual((r.tor, r.fields["from"], r.fields["until"]), (TOR.RESEND, 5, 0x8F))

    def test_frame_reader_garbage_split_and_truncation(self):
        stream = b"ZX1" + PASSING + PASSING[:15] + PASSING_2 + b"\x00" + ESCAPED_STATUS
        reader = FrameReader()
        frames = []
        for i in range(0, len(stream), 7):
            frames += reader.feed(stream[i : i + 7])
        self.assertEqual(frames, [PASSING, PASSING_2, ESCAPED_STATUS])


def passing(number, transponder=7, time_us=None, decoder=1):
    fields = {"passing_number": number, "transponder": transponder, "rtc_time": time_us or number * 1000, "decoder_id": decoder}
    return Record(TOR.PASSING, fields)


class SequencerTests(unittest.TestCase):
    def test_duplicates_gaps_resends(self):
        s = PassingSequencer()
        self.assertEqual(s.accept(passing(10)), (True, None))
        self.assertEqual(s.accept(passing(10)), (False, None))
        self.assertEqual(s.accept(passing(14)), (True, (11, 13)))
        self.assertEqual(s.accept(passing(12)), (True, None))  # resent passing
        self.assertEqual(s.accept(passing(12)), (False, None))
        self.assertEqual(s.accept(passing(1, decoder=2)), (True, None))  # other decoder, own numbering

    def test_decoder_renumbering(self):
        s = PassingSequencer()
        for n in range(1, 30):
            s.accept(passing(n))
        # Decoder rebooted while we were disconnected: number 4 reappears with other content.
        self.assertEqual(s.accept(passing(4, transponder=99, time_us=10**12)), (True, (1, 3)))
        self.assertEqual(s.accept(passing(2, transponder=98, time_us=10**12 - 5)), (True, None))
        self.assertEqual(s.accept(passing(2, transponder=98, time_us=10**12 - 5)), (False, None))
        self.assertEqual(s.accept(passing(7, transponder=99, time_us=10**12 + 5)), (True, (5, 6)))

    def test_unseen_lower_number_is_renumbering(self):
        s = PassingSequencer()
        s.accept(passing(500))
        self.assertEqual(s.accept(passing(3, time_us=1)), (True, (1, 2)))
        self.assertEqual(s.accept(passing(4, time_us=2)), (True, None))

    def test_resume_after_stored_passing(self):
        s = PassingSequencer()
        s.remember(1, 10, "7", 10_000)  # last passing stored before the restart
        self.assertEqual(s.accept(passing(10)), (False, None))  # resent copy of it
        self.assertEqual(s.accept(passing(14)), (True, (11, 13)))

    def test_laps_out_of_order(self):
        t = LapTracker()
        self.assertIsNone(t.add("A", 0).lap_time_us)
        self.assertEqual(t.add("A", 40_000_000).lap_time_us, 40_000_000)
        late = t.add("A", 15_000_000)  # resent passing between the two
        self.assertEqual((late.lap, late.lap_time_us, late.best_us), (1, 15_000_000, 15_000_000))


class SimulatorTests(unittest.TestCase):
    def test_lap_times_around_the_average_never_below_the_minimum(self):
        sim = Simulator(drivers=3, lap_seconds=30, min_lap_seconds=20, deviation=1.5, seed=7)
        laps = [sim.lap_time() for _ in range(5000)]
        mean = sum(laps) / len(laps)
        std = (sum((x - mean) ** 2 for x in laps) / len(laps)) ** 0.5
        self.assertAlmostEqual(mean, 30, delta=0.1)  # minimum far below: a plain normal spread
        self.assertAlmostEqual(std, 1.5, delta=0.1)
        self.assertEqual(sim.transponders, [1001111, 1002222, 1003333])
        close = Simulator(lap_seconds=15, min_lap_seconds=14.5, deviation=1, seed=2)
        laps = [close.lap_time() for _ in range(5000)]
        self.assertGreaterEqual(min(laps), 14.5)
        # No pile-up at the minimum: the normal curve puts ~130 of 5000 laps in its first 0.05 s; cutting the laps
        # off at the minimum instead would put ~1500 there.
        self.assertLess(sum(lap < 14.55 for lap in laps), 300)
        self.assertEqual([Simulator(lap_seconds=20, min_lap_seconds=20, deviation=0).lap_time() for _ in range(3)], [20, 20, 20])


class SimulatorLineUpTests(unittest.IsolatedAsyncioTestCase):
    async def test_lined_up_drivers_cross_in_grid_order_after_the_start(self):
        sim = Simulator(drivers=3, lap_seconds=5, min_lap_seconds=4, deviation=0.5, seed=4)
        crossings = []
        sim.emit_passing = lambda t: crossings.append((t, sim.rtc_us()))
        await sim.start("127.0.0.1", 0)
        try:
            a, b, c = sim.transponders
            start_us = sim.rtc_us() + 100_000
            sim.line_up([c, a, b], start_us, gap=0.1)
            await asyncio.sleep(0.55)
        finally:
            await sim.stop()
        after = [(t, at) for t, at in crossings if at >= start_us]
        self.assertEqual([t for t, _ in after], [c, a, b])  # grid order, then the next laps only after 5 s
        for i, (_, at) in enumerate(after, 1):
            self.assertAlmostEqual(at - start_us, i * 100_000, delta=40_000)


class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_restarted_client_fetches_passings_missed_while_stopped(self):
        sim = Simulator(drivers=4, lap_seconds=1.0, min_lap_seconds=0.8, deviation=0.1, speed=20, seed=3)
        race = [asyncio.create_task(sim._transponder(t)) for t in sim.transponders]
        await asyncio.sleep(0.6)  # passings happen while no client is connected
        stored = decode_frame(sim.history[3])  # the collector had stored up to #3 before stopping
        missed = sim._number
        self.assertGreater(missed, 6)
        server = await asyncio.start_server(sim._handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = DecoderClient("127.0.0.1", port)
        client.resume_after(stored.fields["decoder_id"], 3, stored.transponder_key, stored.time_us)
        numbers = []

        async def consume():
            async for event in client.events():
                if isinstance(event, Received) and event.record.is_passing:
                    numbers.append(event.record.fields["passing_number"])
                    if set(range(4, missed + 2)) <= set(numbers):
                        return

        await asyncio.wait_for(consume(), 3)
        for task in race:
            task.cancel()
        server.close()
        self.assertNotIn(3, numbers)
        self.assertEqual(len(numbers), len(set(numbers)))

    async def test_identify_names_the_decoder(self):
        sim = Simulator(drivers=1)
        port = await sim.start("127.0.0.1", 0)
        try:
            info = await identify("127.0.0.1", port)
        finally:
            await sim.stop()
        self.assertEqual((info["host"], info["decoder_id"]), ("127.0.0.1", 0x000405FC))
        self.assertIn("simulator", info["description"].lower())
        self.assertIsNone(await identify("127.0.0.1", port, timeout=0.5))  # nothing listening any more

    async def test_identify_device_that_is_not_a_decoder(self):
        async def silent(reader, writer):
            await reader.read(100)
            writer.close()

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        info = await identify("127.0.0.1", port, timeout=0.5)
        server.close()
        self.assertEqual((info["description"], info["decoder_id"]), ("", None))

    async def test_clock_sync_measures_decoder_offset(self):
        sim = Simulator(drivers=1)
        server = await asyncio.start_server(sim._handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        syncs = []

        async def consume():
            async for event in DecoderClient("127.0.0.1", port, clock_sync_interval=0.05).events():
                if isinstance(event, ClockSync):
                    syncs.append(event)
                    if len(syncs) == 3:
                        return

        await asyncio.wait_for(consume(), 2)
        server.close()
        expected_us = time.localtime().tm_gmtoff * 1_000_000  # simulator clock runs on local wall time
        for sync in syncs:
            self.assertLess(abs(sync.offset_us - expected_us), 20_000)

    async def test_client_survives_decoder_restart(self):
        port = None
        numbers = []

        async def run_decoder(seconds):
            nonlocal port
            sim = Simulator(drivers=4, lap_seconds=1.0, min_lap_seconds=0.8, deviation=0.1, speed=20, seed=2)
            server = await asyncio.start_server(sim._handle, "127.0.0.1", port or 0)
            port = server.sockets[0].getsockname()[1]
            race = [asyncio.create_task(sim._transponder(t)) for t in sim.transponders]
            await asyncio.sleep(seconds)
            for task in race:
                task.cancel()
            server.close()
            for writer in list(sim.clients):
                writer.close()
            return sim._number

        first_run = asyncio.create_task(run_decoder(1.0))
        await asyncio.sleep(0.05)

        async def consume():
            async for event in DecoderClient("127.0.0.1", port, reconnect_delay=0.2).events():
                if isinstance(event, Received) and event.record.is_passing:
                    numbers.append(event.record.fields["passing_number"])

        consumer = asyncio.create_task(consume())
        await first_run
        before = len(numbers)
        await run_decoder(1.0)  # rebooted decoder numbers passings from 1 again
        consumer.cancel()
        self.assertGreater(before, 10)
        after = numbers[before:]
        self.assertGreater(len(after), 10)
        # Nothing dropped as a "duplicate" and passings sent before the reconnect were fetched via RESEND.
        self.assertEqual(sorted(after), list(range(1, max(after) + 1)))

    async def test_client_recovers_dropped_passings(self):
        sim = Simulator(drivers=4, lap_seconds=1.0, min_lap_seconds=0.8, deviation=0.1, speed=20, drop_every=3, seed=1)
        server = await asyncio.start_server(sim._handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        race = [asyncio.create_task(sim._transponder(t)) for t in sim.transponders]
        numbers, resends, version = [], 0, None

        async def consume():
            nonlocal resends, version
            async for event in DecoderClient("127.0.0.1", port).events():
                if isinstance(event, ResendRequested):
                    resends += 1
                elif isinstance(event, Received) and event.record.is_passing:
                    numbers.append(event.record.fields["passing_number"])
                elif isinstance(event, Received) and event.record.tor == TOR.VERSION:
                    version = event.record.fields["description"]

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(1.5)
        for task in race:
            task.cancel()
        await asyncio.sleep(0.2)
        consumer.cancel()
        server.close()

        self.assertEqual(version, "P3 simulator")
        self.assertGreater(resends, 0)
        first, last = min(numbers), max(numbers)
        self.assertGreater(last - first, 20)
        self.assertEqual(sorted(numbers), list(range(first, last + 1)))  # no gaps, no duplicates


if __name__ == "__main__":
    unittest.main()
