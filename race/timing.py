"""Race scoring from raw passings. Pure functions: no database access.

Rules
- The race clock starts when the operator presses Start (decoder time `start_us`).
- Each crossing of a competitor completes a lap, unless it comes less than `min_lap_us` after their
  previous crossing (double read). Only full laps count, wherever the grid is: in a race, a first
  crossing sooner than `min_lap_us` after the start is the drive over the line from a grid behind it and
  only opens lap 1; from a grid in front of the line, the first crossing completes lap 1 (from the start).
  In qualifying the first crossing always only starts lap 1 (out lap from the pits).
- Qualifying: each driver's laps run between their own crossings, so a driver may go out at any time
  during the session; the first crossing only starts their timing.
- Finish flag: laps race, when the first competitor completes `target_laps`; time race and qualifying,
  when the time limit expires. After the flag, each competitor's next lap completion is their last
  counted lap; later crossings are ignored. A competitor whose first crossing comes after the flag gets
  no lap: a lap must start before the flag.
- A crossing sooner than `min_lap_us` after a driver's previous one (a double read, or a crash near the
  line that the loop picks up) is ignored: it changes nothing, not even the lap in progress.
- Race ranking: most laps, then earliest last lap completion.
- Qualifying ranking: lowest sum of the best `quali_laps` laps (consecutive laps when
  `quali_consecutive`). Competitors without enough laps rank after, by laps then best lap.
- Once the race is over (`end_us` set), each competitor gets a status. Races: DNS (did not start) when
  they never crossed the line, DNF (did not finish) when they crossed it but did not take the flag (no
  crossing after it; only when the flag fell before the end). Qualifying: DNS without a lap. The status
  is a label only: the ranking stays laps then time (EFRA: cars that do not pass the line after the race
  time are classified by their laps); DNS competitors come last, by race number (IFMAR: drivers who do
  not run a final get the remaining places in the order of their car numbers).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Rules:
    start_us: int
    end_us: int | None
    mode: str  # "laps" | "time" | "quali"
    target_laps: int
    duration_us: int
    min_lap_us: int
    quali_laps: int = 2
    quali_consecutive: bool = False


@dataclass(frozen=True, slots=True)
class Entrant:
    id: int
    name: str
    number: str
    transponder: str
    grid: int | None = None  # starting position (from qualifying); orders competitors without laps


@dataclass(slots=True)
class Standing:
    entrant: Entrant
    completions: list[int] = field(default_factory=list)  # decoder time of each completed lap
    laps: list[int] = field(default_factory=list)  # lap durations
    finished: bool = False
    position: int = 0
    gap: str = ""
    quali_us: int | None = None  # qualifying time: sum of the counted laps
    quali_laps_used: list[int] = field(default_factory=list)  # 1-based lap numbers
    lap_started_us: int | None = None  # start of the lap in progress; None before the first crossing / after finish
    crossed: bool = False  # crossed the line since the start (ignored crossings do not count)
    status: str = ""  # once the race is over: "DNS", "DNF" or ""

    @property
    def last_completion(self) -> int | None:
        return self.completions[-1] if self.completions else None


@dataclass(frozen=True, slots=True)
class Crossing:
    time_us: int
    transponder: str
    entrant: Entrant | None
    kind: str  # "lap" | "start" | "double" | "after_finish" | "unknown"
    lap_us: int | None = None
    lap_number: int | None = None


@dataclass(frozen=True, slots=True)
class Result:
    standings: list[Standing]
    crossings: list[Crossing]  # chronological
    flag_us: int | None  # decoder time of the finish flag, may be in the future for time races


def fmt_gap_us(us: int) -> str:
    return f"+{us / 1_000_000:.3f}"


def best_laps(laps: list[int], n: int, consecutive: bool) -> tuple[int, list[int]] | None:
    """(sum, 1-based lap numbers) of the fastest n laps, or None with fewer than n laps."""
    if n < 1 or len(laps) < n:
        return None
    if consecutive:
        window = best = sum(laps[:n])
        first = 0
        for i in range(n, len(laps)):
            window += laps[i] - laps[i - n]
            if window < best:
                best, first = window, i - n + 1
        return best, list(range(first + 1, first + n + 1))
    fastest = sorted(range(len(laps)), key=laps.__getitem__)[:n]
    return sum(laps[i] for i in fastest), sorted(i + 1 for i in fastest)


def _number_key(number: str) -> tuple[int, int, str]:
    """Race numbers in their natural order: 2 before 10, numbers before other labels."""
    return (0, int(number), "") if number.isdigit() else (1, 0, number.lower())


def _rank_race(standings: list[Standing], ended: bool) -> list[Standing]:
    no_grid = float("inf")

    def key(s: Standing) -> tuple:
        if ended and not s.crossed:  # did not start: last, by race number
            return (1, 0, 0.0, 0.0, _number_key(s.entrant.number))
        return (0, -len(s.laps), s.last_completion if s.completions else float("inf"), s.entrant.grid or no_grid,
                (2, 0, s.entrant.name.lower()))

    ranked = sorted(standings, key=key)
    leader = ranked[0] if ranked else None
    for s in ranked[1:]:
        if not s.laps:
            continue
        down = len(leader.laps) - len(s.laps)
        s.gap = (
            fmt_gap_us(s.last_completion - leader.last_completion)
            if down == 0
            else f"+{down} lap{'s' if down > 1 else ''}"
        )
    return ranked


def _rank_quali(standings: list[Standing], rules: Rules) -> list[Standing]:
    for s in standings:
        if best := best_laps(s.laps, rules.quali_laps, rules.quali_consecutive):
            s.quali_us, s.quali_laps_used = best
    ended = rules.end_us is not None
    ranked = sorted(
        standings,
        key=lambda s: (
            s.quali_us is None,
            s.quali_us or 0,
            -len(s.laps),
            min(s.laps) if s.laps else float("inf"),
            _number_key(s.entrant.number) if ended and not s.laps else (2, 0, s.entrant.name.lower()),
        ),
    )
    pole = ranked[0] if ranked else None
    for s in ranked[1:]:
        if s.quali_us is not None:
            s.gap = fmt_gap_us(s.quali_us - pole.quali_us)
    return ranked


def score(rules: Rules, entrants: Iterable[Entrant], passings: Iterable[tuple[str, int]]) -> Result:
    by_transponder = {e.transponder: e for e in entrants}
    standings = {t: Standing(e) for t, e in by_transponder.items()}
    in_window = sorted(
        (t, tr) for tr, t in passings if t >= rules.start_us and (rules.end_us is None or t <= rules.end_us)
    )

    # Pass 1: lap completions per entrant, ignoring the finish flag.
    first_crossing_starts = rules.mode == "quali"
    last_ref: dict[str, int | None] = {
        tr: None if first_crossing_starts else rules.start_us for tr in by_transponder
    }
    if not first_crossing_starts:
        for s in standings.values():
            s.lap_started_us = rules.start_us
    crossed: set[str] = set()  # race: drivers seen on the line since the start
    provisional: list[tuple[int, str, str, int | None]] = []  # (time, transponder, kind, lap_us)
    for t, tr in in_window:
        if tr not in by_transponder:
            provisional.append((t, tr, "unknown", None))
            continue
        ref = last_ref[tr]
        first, _ = tr not in crossed, crossed.add(tr)
        if ref is None or (first and t - ref < rules.min_lap_us):  # out lap, or over the line from the grid
            last_ref[tr] = t
            provisional.append((t, tr, "start", None))
        elif t - ref < rules.min_lap_us:  # ignored: changes nothing
            provisional.append((t, tr, "double", None))
            continue
        else:
            last_ref[tr] = t
            provisional.append((t, tr, "lap", t - ref))
        standings[tr].crossed = True

    # Finish flag.
    if rules.mode == "laps":
        counts: dict[str, int] = {}
        flag_us = None
        for t, tr, kind, _ in provisional:
            if kind == "lap":
                counts[tr] = counts.get(tr, 0) + 1
                if counts[tr] >= rules.target_laps:
                    flag_us = t
                    break
    else:
        flag_us = rules.start_us + rules.duration_us

    # Pass 2: apply the flag.
    crossings = []
    closed: set[str] = set()
    for t, tr, kind, lap_us in provisional:
        entrant = by_transponder.get(tr)
        lap_number = None
        s = standings.get(tr)
        if kind == "start" and flag_us is not None and t >= flag_us:
            closed.add(tr)  # out lap after the flag: no lap can start any more
            kind = "after_finish"
        elif tr in closed and kind == "lap":
            kind, lap_us = "after_finish", None
        elif kind == "start":
            s.lap_started_us = t
        elif kind == "lap":
            if s.finished:
                kind, lap_us = "after_finish", None
            else:
                s.completions.append(t)
                s.laps.append(lap_us)
                s.lap_started_us = t
                lap_number = len(s.laps)
                if flag_us is not None and t >= flag_us:
                    s.finished = True
                    s.lap_started_us = None
        crossings.append(Crossing(t, tr, entrant, kind, lap_us, lap_number))

    ended = rules.end_us is not None
    if rules.mode == "quali":
        ranked = _rank_quali(list(standings.values()), rules)
    else:
        ranked = _rank_race(list(standings.values()), ended)
    flag_fell = flag_us is not None and ended and flag_us <= rules.end_us
    for i, s in enumerate(ranked, 1):
        s.position = i
        if not ended:
            continue
        if rules.mode == "quali":
            s.status = "" if s.laps else "DNS"
        elif not s.crossed:
            s.status = "DNS"
        elif flag_fell and not s.finished:
            s.status = "DNF"
    return Result(ranked, crossings, flag_us)


@dataclass(slots=True)
class TrainingDriver:
    transponder: str
    last_passing_us: int
    laps: list[tuple[int, int]] = field(default_factory=list)  # (completion time, lap duration)
    best: tuple[int, int] | None = None  # (completion time, lap duration)


@dataclass(frozen=True, slots=True)
class TrainingPassing:
    transponder: str
    time_us: int
    kind: str  # "out" (first passing or back from a pit stop) | "lap"
    lap_us: int | None = None


@dataclass(frozen=True, slots=True)
class Training:
    drivers: dict[str, TrainingDriver]
    passings: list[TrainingPassing]  # chronological; double reads left out


def training(passings: Iterable[tuple[str, int]], min_lap_us: int, max_lap_us: int) -> Training:
    """Free practice: every passing completes a lap of the time since that transponder's previous one.

    Gaps under `min_lap_us` are double reads (ignored); gaps over `max_lap_us` are pit stops (no lap).
    """
    drivers: dict[str, TrainingDriver] = {}
    counted: list[TrainingPassing] = []
    for tr, t in sorted(passings, key=lambda p: p[1]):
        d = drivers.get(tr)
        if d is None:
            drivers[tr] = TrainingDriver(tr, t)
            counted.append(TrainingPassing(tr, t, "out"))
            continue
        lap_us = t - d.last_passing_us
        if lap_us < min_lap_us:
            continue
        if lap_us <= max_lap_us:
            d.laps.append((t, lap_us))
            if d.best is None or lap_us < d.best[1]:
                d.best = (t, lap_us)
            counted.append(TrainingPassing(tr, t, "lap", lap_us))
        else:
            counted.append(TrainingPassing(tr, t, "out"))
        d.last_passing_us = t
    return Training(drivers, counted)


@dataclass(frozen=True, slots=True)
class RoundPlace:
    rank: int | None  # place in the round (all heats of a qualifying round together); None: did not start
    points: int
    note: str = ""  # "DNF" (qualifying: laps but no qualifying time) or "DNS" (no lap)
    quali_us: int | None = None  # qualifying result of the round: sum of the best laps as configured


@dataclass(slots=True)
class RankedDriver:
    entrant: Entrant
    rounds: dict[int, RoundPlace] = field(default_factory=dict)
    total: int = 0
    counted: int = 0  # rounds in the total
    avg_lap_us: float | None = None  # all laps of the counted kind of round; breaks ties
    position: int = 0
    best_quali_us: int | None = None  # best qualifying result over the rounds


def rc_points(place: int) -> int:
    """RC low-point system: 1st 0, 2nd 2, 3rd 3, 4th 4…"""
    return 0 if place == 1 else place


def _avg_lap(s: Standing) -> float:
    return sum(s.laps) / len(s.laps)


def qualifying_places(standings: list[Standing]) -> list[tuple[Standing, str]]:
    """Finishing order of a qualifying round: qualifying time, then DNF (most laps, then average lap)."""
    timed = sorted((s for s in standings if s.quali_us is not None), key=lambda s: (s.quali_us, -len(s.laps)))
    unfinished = sorted((s for s in standings if s.quali_us is None and s.laps), key=lambda s: (-len(s.laps), _avg_lap(s)))
    return [(s, "") for s in timed] + [(s, "DNF") for s in unfinished]


def race_places(standings: list[Standing]) -> list[tuple[Standing, str]]:
    """Finishing order of a race: its standings (laps, then time), drivers without a lap left out."""
    return [(s, "") for s in standings if s.laps]


def low_point_ranking(
    drivers: Iterable[Entrant], rounds: dict[int, list[Standing]], counted_rounds: int = 0, places=qualifying_places
) -> list[RankedDriver]:
    """Ranking over several rounds with RC low points: 1st 0, 2nd 2, 3rd 3 …

    `places` gives each round's finishing order (`qualifying_places` or `race_places`) as (standing, note) pairs, or
    (standing, note, place) triples when places are not simply 1, 2, 3 … (finals ladder). Drivers of the round
    without a lap (did not start) all score the worst value, the field size. Qualifying with 14 drivers,
    2 DNF and 2 DNS: the 10 finishers score 0, 2, 3 … 10, the DNFs 11 and 12, both DNSs 14.

    The total is the sum of each driver's best (lowest) `counted_rounds` rounds (0: all); lowest total wins,
    ties go to the lower average lap time over all laps driven in these rounds. While a round is under way, drivers with
    more rounds in their total rank first, so the provisional order never favours a driver who has not run yet.
    """
    rows = {e.id: RankedDriver(e) for e in drivers}
    field_size = len(rows)
    laps: dict[int, list[int]] = {}
    for number, standings in rounds.items():
        standings = [s for s in standings if s.entrant.id in rows]
        for i, (s, note, *place) in enumerate(places(standings), 1):
            rank = place[0] if place else i
            rows[s.entrant.id].rounds[number] = RoundPlace(rank, rc_points(rank), note, s.quali_us)
        for s in standings:
            rows[s.entrant.id].rounds.setdefault(number, RoundPlace(None, field_size, "DNS"))
            laps.setdefault(s.entrant.id, []).extend(s.laps)
    for row in rows.values():
        kept = sorted(p.points for p in row.rounds.values())
        kept = kept[:counted_rounds] if counted_rounds else kept
        row.total, row.counted = sum(kept), len(kept)
        driven = laps.get(row.entrant.id)
        row.avg_lap_us = sum(driven) / len(driven) if driven else None
        row.best_quali_us = min((p.quali_us for p in row.rounds.values() if p.quali_us is not None), default=None)
    ranked = sorted(
        rows.values(),
        key=lambda r: (
            -r.counted,
            r.total,
            r.avg_lap_us if r.avg_lap_us is not None else float("inf"),
            r.entrant.name.lower(),
        ),
    )
    for position, row in enumerate(ranked, 1):
        row.position = position
    return ranked
