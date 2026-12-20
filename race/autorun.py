"""A race day that runs by itself (`Event.auto_start`), driven by the collector every second.

Today's race day runs from its first race on:

- while no race is on, the earliest planned race not run yet gets its start: its planned time, set at most
  ARM_EARLY before it, and always at least ANNOUNCE ahead so the start can be announced (later than planned if
  need be);
- a race or qualifying heat ends by itself when the flag is out (time up, or the winner in) and every driver with a
  lap has finished, or FINISH_GRACE after the flag for drivers who left with a technical problem or stopped on track
  (bump up / down is applied as with the End button).

A single race (outside any race day) ends by itself the same way.

Manual control: a cancelled start holds the day at that race (`Race.auto_held`) until it is started by hand or the
remaining races are delayed; Pause stops it all. Finals wait until they are assigned from the qualifying ranking:
only drivers with a lap in qualifying go on, a final left without drivers is cancelled and the races after it move
up.
"""

from datetime import datetime, timedelta

from django.utils import timezone

from .models import Competitor, DecoderState, Event, Race
from .planning import assign_finals, finalists, next_race
from .views import end_race, event_ranking, race_entrants, score_race, set_start

ARM_EARLY = timedelta(minutes=10)
ANNOUNCE = timedelta(minutes=5)
FINISH_GRACE_US = 60 * 1_000_000
LINE_UP_AHEAD = timedelta(seconds=3)  # simulated drivers are lined up for a start this close
LINE_UP_LATE = timedelta(seconds=2)  # or just after it (START NOW between two collector rounds)


def tick() -> list[str]:
    """One pass over today's automatic race days. Returns what was done, for the collector's log."""
    decoder = DecoderState.current()
    if not decoder.clock_ready:
        return []
    now = timezone.now()
    done = []
    for event in Event.objects.filter(auto_start=True, closed_at=None, date=timezone.localdate(now)):
        races = list(event.races.order_by("scheduled_at", "sequence"))
        for race in races:
            if race.start_us is not None and race.end_us is None and race.started_at <= now and finished_on_track(race, decoder):
                moves = end_race(race, decoder)
                done.append(f"{event.name}: {race.name} ended" + (f" ({'; '.join(moves)})" if moves else ""))
        # Qualifying done: fill the finals from its ranking, as the Assign finals button does (once a driver has a
        # lap: with none, the decoder most likely missed qualifying and the finals wait for the operator).
        if finals_due(races) and (ranking := finalists(event_ranking(event, decoder))):
            assigned, cancelled = assign_finals(event, ranking)
            done.append(f"{event.name}: finals assigned from the qualifying ranking ("
                        + ", ".join(f"{letter}: {len(ids)}" for letter, ids in assigned.items()) + ")"
                        + (f"; cancelled for lack of drivers: {', '.join(cancelled)}" if cancelled else ""))
            races = list(event.races.order_by("scheduled_at", "sequence"))  # cancelled finals gone, new times
        if (race := next_to_start(races)) and (start := start_time(race, now)):
            set_start(race, decoder, start)
            done.append(f"{event.name}: {race.name} starts at {timezone.localtime(start):%H:%M}")
    for race in Race.objects.filter(event=None, end_us=None, started_at__lte=now).exclude(start_us=None):
        if finished_on_track(race, decoder):
            end_race(race, decoder)
            done.append(f"{race.name} ended")
    return done


def simulated_grids() -> list[tuple[int, str, int, list[str]]]:
    """Races starting now with simulated drivers, for the simulator to line them up: (race id, name, start in decoder
    time, their transponders in grid order)."""
    now = timezone.now()
    simulated = set(Competitor.objects.filter(simulated=True).values_list("transponder", flat=True))
    if not simulated:
        return []
    decoder = DecoderState.current()
    grids = []
    for race in Race.objects.filter(end_us=None, started_at__gte=now - LINE_UP_LATE, started_at__lte=now + LINE_UP_AHEAD):
        order = sorted(race_entrants(race, decoder), key=lambda e: (e.grid or float("inf"), e.name.lower()))
        if transponders := [e.transponder for e in order if e.transponder in simulated]:
            grids.append((race.pk, race.name, race.start_us, transponders))
    return grids


def finals_due(races: list[Race]) -> bool:
    """Every qualifying heat has ended and the finals are still empty (not assigned, none started)."""
    quali = [r for r in races if r.stage == Race.QUALI_STAGE]
    finals = [r for r in races if r.stage == Race.FINAL_STAGE]
    return (bool(quali) and bool(finals) and all(r.end_us is not None for r in quali)
            and not any(r.grid_order or r.start_us is not None for r in finals))


def finished_on_track(race: Race, decoder: DecoderState) -> bool:
    """The flag is out and everyone who went out (crossed the line) has finished, or had FINISH_GRACE to do so: a
    driver who left with a technical problem holds the end up for that long, one who never went out not at all."""
    result, now_us = score_race(race, decoder)
    if result.flag_us is None or now_us is None or now_us < result.flag_us:
        return False
    went_out = {c.transponder for c in result.crossings if c.kind in ("start", "lap")}
    still_out = any(s.entrant.transponder in went_out and not s.finished for s in result.standings)
    return not still_out or now_us >= result.flag_us + FINISH_GRACE_US


def next_to_start(races: list[Race]) -> Race | None:
    """The earliest planned race not started yet (races may have been run out of their planned order), while no race
    is on; None while a race is on (or its start is set), or when that race is held (start cancelled) or is a final
    without drivers yet."""
    if any(r.start_us is not None and r.end_us is None for r in races):
        return None
    race = next_race(races)
    return race if race and race.scheduled_at and not race.auto_held and race.competitors.exists() else None


def start_time(race: Race, now: datetime) -> datetime | None:
    """When `race` starts if its start is set now; None while more than ARM_EARLY before its planned time."""
    if now < race.scheduled_at - ARM_EARLY:
        return None
    soonest = now + ANNOUNCE
    if soonest.second or soonest.microsecond:  # on a whole minute, for a clean "starts at 14:37"
        soonest = soonest.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return max(race.scheduled_at, soonest)
