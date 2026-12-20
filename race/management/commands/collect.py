import asyncio
import contextlib

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from p3decoder import TOR, ClockSync, Connected, DecoderClient, Disconnected, FrameError, Received, ResendRequested
from p3decoder.discover import find_decoders
from p3decoder.simulator import Simulator, lap_range
from race import autorun
from race.models import DecoderConfig, DecoderState, Passing, Simulation

CLOCK_SYNC_INTERVAL_S = 5
SOURCE_CHECK_S = 1
# The decoder may get another address from the network: after this many failed connections in a row, search the
# wired network, at most once per interval, and switch when exactly one other decoder answers.
AUTO_SEARCH_AFTER_FAILURES = 3
AUTO_SEARCH_EVERY_S = 60


class Command(BaseCommand):
    help = ("Read passings from the MYLAPS decoder and store them for the web app (runs until Ctrl+C). "
            "The decoder address picked on the Decoder page overrides the one given here. While the simulator "
            "is switched on in the web app, simulated drivers are read instead.")

    def add_arguments(self, parser):
        parser.add_argument("host", nargs="?", default=settings.MYLAPS_DECODER_HOST)
        parser.add_argument("-p", "--port", type=int, default=settings.MYLAPS_DECODER_PORT)

    def handle(self, *args, host, port, **options):
        DecoderState.objects.update_or_create(pk=1, defaults={"host": host, "connected": False, "message": "connecting..."})
        try:
            asyncio.run(self.collect(host, port))
        except KeyboardInterrupt:
            pass
        finally:
            DecoderState.objects.filter(pk=1).update(connected=False, message="collector stopped")

    async def collect(self, host: str, port: int) -> None:
        """Read the real decoder (at the address picked on the Decoder page, else `host`), or the in-process
        simulator while it is switched on in the web app. Switches within a second when either changes."""
        source, task, simulator = None, None, None
        lined_up: set[tuple[int, int]] = set()  # (race, start) whose simulated drivers were lined up
        while True:
            wanted = await sync_to_async(self.wanted_source)(host, port)
            if wanted != source:
                if task:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if simulator:
                    await simulator.stop()
                    simulator = None
                kind, *params = wanted
                await sync_to_async(self.state)(
                    host=params[0] if kind == "decoder" else "simulator", connected=False, message="connecting...",
                    description="", status={}, clock_offset_us=None, clock_synced_at=None,
                )
                if kind == "decoder":
                    client = DecoderClient(*params, clock_sync_interval=CLOCK_SYNC_INTERVAL_S)
                    for p in await sync_to_async(self.last_stored_passings)():
                        client.resume_after(p.decoder_id, p.passing_number, p.transponder, p.time_us)
                        self.log(f"resuming after stored passing #{p.passing_number}: missed passings will be resent")
                else:
                    transponders, lap, min_lap, deviation = params
                    simulator = Simulator(len(transponders), lap, min_lap, deviation, transponders=list(map(int, transponders)))
                    sim_port = await simulator.start("127.0.0.1", 0)
                    self.log(f"simulation on: {len(transponders)} drivers, laps {lap_range(lap, min_lap, deviation)}")
                    client = DecoderClient("127.0.0.1", sim_port, clock_sync_interval=CLOCK_SYNC_INTERVAL_S,
                                           reconnect_delay=0.5)
                task = asyncio.create_task(self.pump(client, simulated=kind == "simulator"))
                source = wanted
            await asyncio.sleep(SOURCE_CHECK_S)
            await self.run_race_days()
            if simulator:
                simulator.stopped = await sync_to_async(self.stopped_bots)()
                await self.line_up_simulated(simulator, lined_up)

    async def line_up_simulated(self, simulator: Simulator, lined_up: set[tuple[int, int]]) -> None:
        """At a race start, simulated drivers cross the line in grid order, half a second apart."""
        try:
            for race_id, name, start_us, transponders in await sync_to_async(autorun.simulated_grids)():
                if (race_id, start_us) not in lined_up:
                    lined_up.add((race_id, start_us))
                    simulator.line_up([int(t) for t in transponders], start_us)
                    self.log(f"{name}: {len(transponders)} simulated drivers lined up in grid order")
        except Exception as e:  # noqa: BLE001 - passings must keep being stored whatever goes wrong here
            self.log(f"lining up simulated drivers failed: {e!r}")

    async def run_race_days(self) -> None:
        """Race days running by themselves: races ending, next starts set (race.autorun). A failure there is logged
        and never stops the collecting of passings."""
        try:
            for line in await sync_to_async(autorun.tick)():
                self.log(line)
        except Exception as e:  # noqa: BLE001 - passings must keep being stored whatever goes wrong here
            self.log(f"race-day automation failed: {e!r}")

    async def pump(self, client: DecoderClient, simulated: bool) -> None:
        store = sync_to_async(self.store)
        loop = asyncio.get_running_loop()
        failures, searched_at = 0, None
        async for event in client.events():
            await store(event, simulated)
            if simulated:
                continue
            if isinstance(event, Connected):
                failures = 0
            elif isinstance(event, Disconnected):
                failures += 1
                if failures >= AUTO_SEARCH_AFTER_FAILURES and (
                        searched_at is None or loop.time() - searched_at >= AUTO_SEARCH_EVERY_S):
                    searched_at = loop.time()
                    await self.search_moved_decoder(client.host, client.port)

    async def search_moved_decoder(self, host: str, port: int) -> None:
        """The decoder stopped answering at `host`: if exactly one other decoder answers on the wired network,
        use it (the main loop reconnects within a second)."""
        found = [d for d in await find_decoders(port) if d["decoder_id"] is not None]
        if any(d["host"] == host for d in found):
            return  # it is back where it was: the client reconnects by itself
        if len(found) == 1:
            new = found[0]["host"]
            self.log(f"decoder not answering at {host}: found one at {new}, switching to it")
            await sync_to_async(self.save_address)(new, port)
        elif found:
            self.log(f"decoder not answering at {host}; {len(found)} decoders found, pick one on the Decoder page")

    @staticmethod
    def save_address(host: str, port: int) -> None:
        DecoderConfig.objects.update_or_create(pk=1, defaults={
            "host": host, "port": port, "changed_at": timezone.now(), "changed_by": DecoderConfig.AUTO})

    @staticmethod
    def wanted_source(host: str, port: int) -> tuple:
        """("simulator", transponders, average lap, minimum lap, deviation) while simulating, else ("decoder", host,
        port). The simulator restarts when any of these changes (a real competitor added while real drivers are in)."""
        sim = Simulation.current()
        if sim.running:
            return ("simulator", tuple(sim.transponders()), sim.lap_seconds, sim.min_lap_seconds, sim.deviation)
        config = DecoderConfig.current()
        return ("decoder", config.host, config.port) if config.host else ("decoder", host, port)

    @staticmethod
    def stopped_bots() -> set[int]:
        """Drivers of the simulation stopped on the Decoder page."""
        return {int(t) for t in Simulation.current().stopped}

    @staticmethod
    def last_stored_passings() -> list[Passing]:
        """Latest stored real passing of each decoder."""
        real = Passing.objects.filter(simulated=False).exclude(passing_number=None)
        decoders = real.order_by().values_list("decoder_id", flat=True).distinct()
        return [real.filter(decoder_id=d).order_by("-received_at", "-passing_number").first() for d in decoders]

    def log(self, text: str) -> None:
        self.stdout.write(f"[{timezone.localtime():%H:%M:%S}] {text}")

    def state(self, **fields) -> None:
        DecoderState.objects.update_or_create(pk=1, defaults=fields)

    def store(self, event, simulated: bool = False) -> None:
        match event:
            case Connected(host, port):
                self.log("connected to the simulator" if simulated else f"connected to decoder {host}:{port}")
                self.state(host="simulator" if simulated else host, connected=True, message="",
                           last_message_at=timezone.now())
            case Disconnected(reason):
                self.log(reason)
                self.state(connected=False, message=reason)
            case ClockSync(offset_us, rtt_us):
                self.state(clock_offset_us=offset_us, clock_rtt_us=rtt_us, clock_synced_at=timezone.now())
            case FrameError(error, _):
                self.log(f"bad frame dropped: {error}")
            case ResendRequested(first, last):
                self.log(f"asked decoder to resend passings {first}..{last}")
            case Received(record):
                now = timezone.now()
                f = record.fields
                if record.is_passing and record.transponder_key and record.time_us is not None:
                    Passing.objects.bulk_create(
                        [
                            Passing(
                                decoder_id=f.get("decoder_id"),
                                passing_number=f.get("passing_number"),
                                transponder=record.transponder_key,
                                time_us=record.time_us,
                                strength=f.get("strength"),
                                hits=f.get("hits"),
                                received_at=now,
                                simulated=simulated,
                            )
                        ],
                        ignore_conflicts=True,
                    )
                    self.log(f"passing #{f.get('passing_number')} transponder {record.transponder_key}")
                    self.state(last_message_at=now)
                elif record.tor == TOR.STATUS:
                    self.state(status={k: v for k, v in f.items() if not k.endswith("_raw")}, last_message_at=now)
                elif record.tor == TOR.VERSION:
                    description = " ".join(str(f[k]) for k in ("description", "version") if f.get(k))
                    self.state(description=description, last_message_at=now)
                else:
                    self.state(last_message_at=now)
