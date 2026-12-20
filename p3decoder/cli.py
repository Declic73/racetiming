"""Command line: real-time passings and lap times from a MYLAPS/AMB P3 decoder."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from datetime import datetime
from typing import TextIO

from .client import Connected, DecoderClient, Disconnected, Event, FrameError, Received, ResendRequested
from .discover import discover, main_discover
from .laps import LapTracker, PassingSequencer
from .protocol import DEFAULT_PORT, TOR, FrameReader, ProtocolError, Record, decode_frame, us_to_datetime, us_to_utc

CSV_COLUMNS = [
    "received_at", "decoder_id", "passing_number", "transponder", "time", "time_us",
    "lap", "lap_time_s", "best_lap_s", "strength", "hits", "flags",
]


def fmt_duration(us: int | None) -> str:
    if us is None:
        return "-"
    seconds = us / 1_000_000
    minutes, seconds = divmod(seconds, 60)
    return f"{int(minutes)}:{seconds:06.3f}" if minutes else f"{seconds:.3f}"


def passing_time(record: Record) -> datetime | None:
    if "utc_time" in record.fields:  # GPS time: show in the PC's local zone
        return us_to_utc(record.fields["utc_time"]).astimezone()
    if "rtc_time" in record.fields:
        return us_to_datetime(record.fields["rtc_time"])
    return None


class Output:
    def __init__(self, *, as_json: bool, show_status: bool, verbose: bool, csv_file: TextIO | None) -> None:
        self.as_json = as_json
        self.show_status = show_status
        self.verbose = verbose
        self.laps = LapTracker()
        self.csv = None
        if csv_file is not None:
            self.csv = csv.DictWriter(csv_file, CSV_COLUMNS, extrasaction="ignore")
            if csv_file.tell() == 0:
                self.csv.writeheader()
            self._csv_file = csv_file

    @staticmethod
    def info(message: str) -> None:
        print(f"[{datetime.now():%H:%M:%S}] {message}", file=sys.stderr, flush=True)

    def event(self, event: Event) -> None:
        match event:
            case Connected(host, port):
                self.info(f"connected to decoder {host}:{port}")
            case Disconnected(reason):
                self.info(f"{reason}; reconnecting...")
            case FrameError(error, frame):
                self.info(f"bad frame dropped ({error}): {frame.hex()}" if self.verbose else f"bad frame dropped ({error})")
            case ResendRequested(first, last):
                self.info(f"missed passings {first}..{last}: asked decoder to resend")
            case Received(record):
                self.record(record)

    def record(self, record: Record) -> None:
        received_at = datetime.now().astimezone()
        data = record.to_dict()
        data["received_at"] = received_at.isoformat()

        if record.is_passing:
            key, t = record.transponder_key, record.time_us
            lap = self.laps.add(key, t) if key is not None and t is not None else None
            if lap is not None:
                data["lap"] = lap.lap
                data["lap_time_s"] = lap.lap_time_us / 1e6 if lap.lap_time_us is not None else None
                data["best_lap_s"] = lap.best_us / 1e6 if lap.best_us is not None else None
            if self.csv is not None:
                when = passing_time(record)
                self.csv.writerow(
                    data | {"transponder": key, "time": when.isoformat() if when else "", "time_us": t}
                )
                self._csv_file.flush()
            if self.as_json:
                print(json.dumps(data), flush=True)
            else:
                self._print_passing(record, lap)
            return

        if self.as_json:
            if record.tor != TOR.STATUS or self.show_status:
                print(json.dumps(data), flush=True)
            return
        f = record.fields
        if record.tor == TOR.STATUS:
            if self.show_status:
                parts = [f"{k}={f[k]}" for k in ("noise", "loop_triggers", "temperature", "input_voltage", "gps", "sat_in_use") if k in f]
                self.info("status " + " ".join(parts))
        elif record.tor == TOR.VERSION:
            desc = " ".join(str(f[k]) for k in ("description", "version") if f.get(k))
            self.info(f"decoder id {f.get('decoder_id', 0):08X} online" + (f": {desc}" if desc else ""))
        elif record.tor == TOR.ERROR:
            self.info(f"decoder error {f.get('code')}: {f.get('description')}")
        elif self.verbose:
            self.info(json.dumps(data))

    def _print_passing(self, record: Record, lap) -> None:
        f = record.fields
        when = passing_time(record)
        stamp = when.strftime("%H:%M:%S.%f")[:-3] if when else "--:--:--.---"
        key = record.transponder_key or "?"
        if lap is None:
            lap_txt = ""
        elif lap.lap_time_us is None:
            lap_txt = "first passing"
        else:
            star = "*" if lap.is_best else " "
            lap_txt = f"lap {lap.lap:4}  {fmt_duration(lap.lap_time_us):>9}{star} best {fmt_duration(lap.best_us):>9}"
        extra = "".join(f"  {k} {f[k]}" for k in ("strength", "hits") if k in f)
        if f.get("flags"):
            extra += f"  flags 0x{f['flags']:04X}"
        print(f"{stamp}  #{f.get('passing_number', '?'):<6} TX {key:<10} {lap_txt}{extra}", flush=True)


async def run_listen(args: argparse.Namespace, out: Output) -> int:
    host = args.host
    if host is None:
        found = await discover(args.iface, args.port, log=out.info)
        if not found:
            out.info("no decoder found; pass its IP: python -m p3decoder listen <IP>")
            return 1
        host = found[0]
        if len(found) > 1:
            out.info(f"several decoders found {found}; using {host}")
    raw = open(args.raw, "ab") if args.raw else None
    try:
        client = DecoderClient(host, args.port, resend_missing=not args.no_resend, raw_log=raw)
        async for event in client.events():
            out.event(event)
    finally:
        if raw:
            raw.close()
    return 0


def run_replay(path: str, out: Output) -> int:
    reader, sequencer = FrameReader(), PassingSequencer()
    with open(path, "rb") as fh:
        while chunk := fh.read(65536):
            for frame in reader.feed(chunk):
                try:
                    record = decode_frame(frame)
                except ProtocolError as exc:
                    out.event(FrameError(str(exc), frame))
                    continue
                if record.is_passing and not sequencer.accept(record)[0]:
                    continue
                out.record(record)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m p3decoder", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def output_opts(p: argparse.ArgumentParser) -> None:
        p.add_argument("--json", action="store_true", help="one JSON object per line on stdout")
        p.add_argument("--csv", metavar="FILE", help="append passings to a CSV file")
        p.add_argument("--status", action="store_true", help="also show decoder STATUS records (noise, loop triggers...)")
        p.add_argument("-v", "--verbose", action="store_true")

    p = sub.add_parser("listen", help="connect to a decoder and print passings in real time")
    p.add_argument("host", nargs="?", help="decoder IP (default: auto-discover on the wired LAN)")
    p.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--iface", help="wired interface used for discovery (default: all wired interfaces)")
    p.add_argument("--raw", metavar="FILE", help="append the raw decoder byte stream to FILE (replayable)")
    p.add_argument("--no-resend", action="store_true", help="do not ask the decoder to resend missed passings")
    output_opts(p)

    p = sub.add_parser("discover", help="find decoders on the wired LAN")
    p.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--iface")

    p = sub.add_parser("replay", help="decode a raw capture written with listen --raw")
    p.add_argument("file")
    output_opts(p)

    p = sub.add_parser("simulate", help="run a fake decoder with simulated drivers")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("-p", "--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--drivers", type=int, default=5, help="number of drivers")
    p.add_argument("--lap", type=float, default=30.0, help="average lap time in seconds")
    p.add_argument("--min-lap", type=float, default=28.0, help="minimum lap time in seconds (no lap is faster)")
    p.add_argument("--deviation", type=float, default=1.0, help="standard deviation of the lap time in seconds")
    p.add_argument("--speed", type=float, default=1.0, help="time acceleration factor")
    p.add_argument("--drop-every", type=int, default=0, help="do not send every Nth passing (tests resend)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "discover":
            return main_discover(args.iface, args.port)
        if args.command == "simulate":
            from .simulator import Simulator

            sim = Simulator(args.drivers, args.lap, args.min_lap, args.deviation, args.speed, args.drop_every)
            asyncio.run(sim.serve(args.host, args.port))
            return 0
        csv_file = open(args.csv, "a", newline="") if args.csv else None
        try:
            out = Output(as_json=args.json, show_status=args.status, verbose=args.verbose, csv_file=csv_file)
            if args.command == "replay":
                return run_replay(args.file, out)
            return asyncio.run(run_listen(args, out))
        finally:
            if csv_file:
                csv_file.close()
    except KeyboardInterrupt:
        return 0
