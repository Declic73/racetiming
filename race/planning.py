"""Race-day planning: qualifying heats, finals A/B/C… and the schedule."""

from __future__ import annotations

import math
import string
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import Competitor, Event, Race


def split_into(items: list, groups: int) -> list[list]:
    """`groups` consecutive groups with sizes as even as possible, the larger ones first."""
    base, extra = divmod(len(items), groups)
    out, start = [], 0
    for g in range(groups):
        size = base + (1 if g < extra else 0)
        out.append(items[start : start + size])
        start += size
    return out


def split(items: list, max_size: int) -> list[list]:
    """Fewest groups of at most `max_size`, as even as possible (23 drivers, max 10 → 8, 8, 7)."""
    return split_into(items, math.ceil(len(items) / max_size)) if items else []


STEP = timedelta(minutes=5)


def aware(day: date, clock: time) -> datetime:
    return timezone.make_aware(datetime.combine(day, clock))


def ceil_to(t: datetime, step: timedelta) -> datetime:
    """Next mark of the clock every `step` minutes (t itself if already on one)."""
    minutes = int(step.total_seconds() // 60)
    floor = t.replace(minute=t.minute - t.minute % minutes, second=0, microsecond=0)
    return floor if floor == t else floor + step


def ceil5(t: datetime) -> datetime:
    """Next 5-minute mark of the clock (t itself if already on one)."""
    return ceil_to(t, STEP)


def lunch_window(event: Event) -> tuple[datetime, datetime] | None:
    if not event.lunch or not event.lunch_minutes:
        return None
    start = aware(event.date, event.lunch_at)
    return start, start + timedelta(minutes=event.lunch_minutes)


def lay_out(durations: list[timedelta], start: datetime, changeover: timedelta,
            lunch: tuple[datetime, datetime] | None, spare: timedelta,
            step: timedelta = STEP) -> tuple[list[datetime], datetime]:
    """Starts on `step` marks (5 minutes), at least `changeover` + `spare` after the previous race, never during lunch."""
    starts, t = [], start
    for d in durations:
        t = ceil_to(t, step)
        if lunch and t < lunch[1] and t + d > lunch[0]:
            t = ceil_to(lunch[1], step)
        starts.append(t)
        t += d + changeover + spare
    return starts, starts[-1] + durations[-1]


def fit_schedule(durations: list[timedelta], start: datetime, end: datetime, changeover: timedelta,
                 lunch: tuple[datetime, datetime] | None) -> tuple[list[datetime], datetime]:
    """Spread the races evenly so the last ends by `end`; if they do not fit, plan them as tight as possible."""
    starts, finish = lay_out(durations, start, changeover, lunch, timedelta())
    if finish > end or len(durations) < 2:
        return starts, finish
    lo, hi = 0.0, (end - start).total_seconds() / (len(durations) - 1)  # spare seconds per gap
    for _ in range(30):
        mid = (lo + hi) / 2
        candidate = lay_out(durations, start, changeover, lunch, timedelta(seconds=mid))
        if candidate[1] <= end:
            lo, (starts, finish) = mid, candidate
        else:
            hi = mid
    return starts, finish


def race_minutes(race: Race, est_lap_seconds: float) -> int:
    """Expected track time in whole minutes, including the lap finished after the time is up."""
    if race.mode == Race.LAPS:
        seconds = race.target_laps * est_lap_seconds
    else:
        seconds = race.duration_minutes * 60 + est_lap_seconds
    return math.ceil(seconds / 60)


def driver_order(event: Event) -> list[Competitor]:
    """Heats are made in race-number order (then name)."""
    def key(c: Competitor):
        return (int(c.number) if c.number.isdigit() else math.inf, c.number, c.name.lower())

    return sorted(event.competitors.all(), key=key)


@dataclass(frozen=True, slots=True)
class Plan:
    races: int
    first: datetime | None = None
    end: datetime | None = None  # when the last race should finish


@transaction.atomic
def plan_event(event: Event) -> Plan:
    """(Re)create every race of the day with its planned start."""
    event.races.all().delete()
    drivers = driver_order(event)
    heats = split(drivers, event.max_per_race)  # also the number of finals
    quali_heats = [drivers] if event.quali_open and drivers else heats  # open to all: one heat per round
    planned: list[tuple[Race, list[Competitor]]] = []

    def add(race: Race, drivers: list[Competitor]) -> None:
        planned.append((race, drivers))

    for number in range(1, event.quali_rounds + 1):
        for heat, drivers in enumerate(quali_heats, 1):
            add(Race(
                name=f"Q{number} · Heat {heat}" if len(quali_heats) > 1 else f"Qualifying {number}",
                stage=Race.QUALI_STAGE, round_number=number, group=str(heat), mode=Race.QUALI,
                duration_minutes=event.quali_minutes, quali_laps=event.quali_laps,
                quali_consecutive=event.quali_consecutive,
            ), drivers)
    letters = string.ascii_uppercase[: len(heats)]
    for leg in range(1, event.final_rounds + 1):
        for letter in reversed(letters):  # in each round of finals, the A final runs last
            add(Race(
                name=final_race_name(letter, leg, len(letters) > 1, event.final_rounds > 1),
                stage=Race.FINAL_STAGE, round_number=leg, group=letter, mode=event.final_mode,
                target_laps=event.final_laps, duration_minutes=event.final_minutes,
            ), [])
    if not planned:
        return Plan(0)
    durations = [timedelta(minutes=race_minutes(race, event.est_lap_seconds)) for race, _ in planned]
    first, changeover = aware(event.date, event.start_time), timedelta(minutes=event.changeover_minutes)
    if event.compact:  # as tight as possible, on whole minutes; the finish time does not matter
        starts, end = lay_out(durations, first, changeover, lunch_window(event), timedelta(), step=timedelta(minutes=1))
    else:
        starts, end = fit_schedule(durations, first, aware(event.date, event.end_time), changeover, lunch_window(event))
    for sequence, ((race, drivers), at) in enumerate(zip(planned, starts)):
        race.event, race.sequence, race.scheduled_at = event, sequence, at
        race.save()
        race.competitors.set(drivers)
    return Plan(len(planned), starts[0], end)


def final_race_name(letter: str, leg: int, several_finals: bool, several_rounds: bool) -> str:
    """A1, B1, C1, A2 … with several finals; Final 1, Final 2 … with one; "Final" for a single race."""
    if several_finals:
        return f"{letter}{leg}"
    return f"Final {leg}" if several_rounds else "Final"


RESULT_HOLD = timedelta(seconds=60)  # the monitor shows a race's results this long after it ends (race-day races: longer)
NEXT_RACE_SHOWN = timedelta(minutes=30)  # a race-day race is shown (its grid) from this long before its planned start
NEXT_RACE_FIRST = timedelta(minutes=10)  # a race starting this soon replaces the last race's results
STALE_RACE = timedelta(hours=3)  # a race left open longer than this (End forgotten) is no longer shown


def monitor_target(now: datetime) -> Race | None:
    """The race the monitor shows, any race (race day or not): the one on track; else the next one starting within
    NEXT_RACE_FIRST (its countdown, or its grid: start set, or planned on a race day); else the one that just ended
    (its results, for RESULT_HOLD; on a race day with races still to run, its last race stays until then, so the
    monitor never drops to training between races); else the next one whose start is set (its countdown); else the
    next race of today's race days planned within NEXT_RACE_SHOWN (its grid). None: the monitor shows training."""
    started = list(Race.objects.exclude(start_us=None).filter(
        Q(end_us=None, started_at__gte=now - STALE_RACE) | Q(ended_at__gte=now - RESULT_HOLD)))
    if on_track := [r for r in started if r.end_us is None and r.started_at <= now]:
        return min(on_track, key=lambda r: r.started_at)
    armed = sorted((r for r in started if r.end_us is None), key=lambda r: r.started_at)
    coming, held = [], []
    for event in Event.objects.filter(date=timezone.localdate(now), closed_at=None):
        races = list(event.races.order_by("scheduled_at", "sequence"))
        race = next_race(races)
        if race and race.scheduled_at and race.scheduled_at - now <= NEXT_RACE_SHOWN and race.competitors.exists():
            coming.append(race)
        # Once the day is done its ranking takes over (`finished_day`).
        if not day_done(races) and (ended := [r for r in races if r.end_us is not None]):
            held.append(max(ended, key=lambda r: r.ended_at))
    coming.sort(key=lambda r: r.scheduled_at)
    if armed and armed[0].started_at - now <= NEXT_RACE_FIRST:
        return armed[0]
    if coming and coming[0].scheduled_at - now <= NEXT_RACE_FIRST:
        return coming[0]
    if ended := [r for r in started if r.end_us is not None] + held:
        return max(ended, key=lambda r: r.ended_at)
    return armed[0] if armed else coming[0] if coming else None


DAY_RESULTS_SHOWN = timedelta(hours=2)  # the monitor shows a finished race day's results this long after its last race


def day_done(races: list[Race]) -> bool:
    """Every final has ended (every race, on a day without finals)."""
    decisive = [r for r in races if r.stage == Race.FINAL_STAGE] or races
    return bool(decisive) and all(r.end_us is not None for r in decisive)


def finished_day(now: datetime) -> Event | None:
    """Today's race day that has just finished (every final ended, or every race without finals), for the monitor's
    ranking and podium screens during DAY_RESULTS_SHOWN after its last race, until it is ended officially."""
    for event in Event.objects.filter(date=timezone.localdate(now), closed_at=None).order_by("-created_at"):
        races = list(event.races.all())
        if day_done(races):
            decisive = [r for r in races if r.stage == Race.FINAL_STAGE] or races
            last = max(r.ended_at or r.started_at for r in decisive)
            if now - last <= DAY_RESULTS_SHOWN:
                return event
    return None


def next_race(races: list[Race]) -> Race | None:
    """The earliest planned race not started yet (`races` in planned order)."""
    return next((r for r in races if r.start_us is None), None)


def planned_end(event: Event, races: list[Race]) -> datetime | None:
    """When the last planned race should finish, from the current (possibly edited) times."""
    ends = [r.scheduled_at + timedelta(minutes=race_minutes(r, event.est_lap_seconds)) for r in races if r.scheduled_at]
    return max(ends, default=None)


def final_letters(event: Event) -> list[str]:
    """Letters of the finals still on the day (a final cancelled for lack of drivers is gone)."""
    return sorted(set(event.races.filter(stage=Race.FINAL_STAGE).values_list("group", flat=True)))


def finalists(ranking) -> list[int]:
    """Drivers allowed into the finals, in qualifying-ranking order: those with a lap in qualifying. A driver who did
    not show up (no lap in any round) does not race the finals."""
    return [row.entrant.id for row in ranking if any(p.rank is not None for p in row.rounds.values())]


def final_groups(event: Event, ranked_ids: list[int], letters: list[str]) -> dict[str, list[int]]:
    """The drivers of each final: as few finals as `max_per_race` allows (at most the planned ones), the best drivers
    in A, the next in B…, sizes as even as possible. A planned final left out gets no drivers."""
    needed = min(len(letters), math.ceil(len(ranked_ids) / event.max_per_race))
    return dict(zip(letters, split_into(ranked_ids, needed))) if needed else {}


@transaction.atomic
def assign_finals(event: Event, ranked_ids: list[int]) -> tuple[dict[str, list[int]], list[str]]:
    """Fill the finals from the qualifying ranking (`final_groups`), every round of a final with the same drivers;
    grid in ranking order. A final left without drivers is cancelled (deleted) and the races after it move up into
    its slot (`close_gaps`). Returns the drivers of each final letter and the names of the cancelled races."""
    finals = list(event.races.filter(stage=Race.FINAL_STAGE).order_by("scheduled_at", "sequence"))
    drivers = final_groups(event, ranked_ids, sorted({r.group for r in finals}))
    cancelled = [r for r in finals if r.group not in drivers and r.start_us is None]
    for race in finals:
        if race.group in drivers:
            race.competitors.set(drivers[race.group])
            race.grid_order = drivers[race.group]
            race.save(update_fields=["grid_order"])
    if cancelled:
        first = min((r.scheduled_at for r in event.races.filter(start_us=None) if r.scheduled_at), default=None)
        Race.objects.filter(pk__in=[r.pk for r in cancelled]).delete()
        if first:
            close_gaps(event, first)
    return drivers, [r.name for r in cancelled]


@transaction.atomic
def carry_forward(race: Race, added: list[int]) -> tuple[list[Race], list[Race]]:
    """Drivers the race manager added by hand to a race-day race: they join the race day, and the same group (heat
    number, final letter) in the later rounds not started yet, leaving any other group of this round and the later
    ones not started yet (a driver races one heat or final per round). On a grid they start at the back. Returns the
    later races they joined and the races they left."""
    race.event.competitors.add(*added)
    joined, left = [], []
    for other in race.event.races.filter(stage=race.stage, round_number__gte=race.round_number, start_us=None):
        if other.pk == race.pk:
            continue
        if other.group == race.group:
            if other.round_number == race.round_number:
                continue
            other.competitors.add(*added)
            if other.grid_order:
                other.grid_order = other.grid_order + [d for d in added if d not in other.grid_order]
            joined.append(other)
        elif other.competitors.filter(pk__in=added).exists():
            other.competitors.remove(*added)
            other.grid_order = [d for d in other.grid_order if d not in added]
            left.append(other)
        else:
            continue
        other.save(update_fields=["grid_order"])
    if race.grid_order:
        race.grid_order = race.grid_order + [d for d in added if d not in race.grid_order]
        race.save(update_fields=["grid_order"])
    order = lambda r: (r.round_number, r.sequence)  # noqa: E731
    return sorted(joined, key=order), sorted(left, key=order)


def close_gaps(event: Event, first: datetime) -> None:
    """Re-plan the races not started yet from `first`, each the minimum changeover after the previous one's expected
    end (on whole minutes for a compact day, else on 5-minute marks), never during the lunch break."""
    races = list(event.races.filter(start_us=None).exclude(scheduled_at=None).order_by("scheduled_at", "sequence"))
    if not races:
        return
    durations = [timedelta(minutes=race_minutes(r, event.est_lap_seconds)) for r in races]
    step = timedelta(minutes=1) if event.compact else STEP
    starts, _ = lay_out(durations, first, timedelta(minutes=event.changeover_minutes), lunch_window(event), timedelta(),
                        step=step)
    for race, at in zip(races, starts):
        race.scheduled_at = at
    Race.objects.bulk_update(races, ["scheduled_at"])


def bump(order: dict[str, list[int]], n: int) -> dict[str, list[int]]:
    """Grid of each final for the next round, from this round's results, with bump up / bump down between
    neighbouring finals.

    `order`: each final's finishing order this round (letter -> ids). The first `n` of each final move up one final
    and the last `n` of the final above move down (fewer when a final is too small, the same number both ways so the
    fields keep their size). Drivers coming down start at the front, then the drivers staying in their finishing
    order, then the drivers coming up at the back."""
    letters = sorted(order)
    up = {letter: [] for letter in letters}  # leaving this final upwards
    down = {letter: [] for letter in letters}  # leaving this final downwards
    for upper, lower in zip(letters, letters[1:]):
        can_drop = [d for d in order[upper] if d not in up[upper]]  # a middle final's winners already go up
        k = min(n, len(can_drop), len(order[lower]))
        if k:
            down[upper], up[lower] = can_drop[-k:], order[lower][:k]
    result = {}
    for i, letter in enumerate(letters):
        moving = set(up[letter]) | set(down[letter])
        from_above = down[letters[i - 1]] if i else []
        from_below = up[letters[i + 1]] if i + 1 < len(letters) else []
        result[letter] = from_above + [d for d in order[letter] if d not in moving] + from_below
    return result


def delay_remaining(event: Event, minutes: int) -> int:
    """Move the planned start of every race that has not started yet, including one whose start is set but not
    reached (its start is cleared: an automatic day sets it again for the new time). Releases cancelled starts."""
    now = timezone.now()
    remaining = event.races.filter(Q(start_us=None) | Q(end_us=None, started_at__gt=now), scheduled_at__isnull=False)
    return remaining.update(scheduled_at=F("scheduled_at") + timedelta(minutes=minutes), start_us=None, started_at=None,
                            auto_held=False)
