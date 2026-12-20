import asyncio
import ipaddress
import math
import mimetypes
import re
import statistics
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path

from django import forms
from django.contrib import messages
from django.db.models import Count, F, Max, Window
from django.db.models.functions import Lag
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.utils.formats import date_format
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, ListView, UpdateView

from p3decoder.discover import find_decoders

from .models import (
    BRAND_LOGO_TYPES, Competitor, DecoderConfig, DecoderState, Event, Passing, Race, Simulation, Track,
    TrainingSession,
    COUNTRIES, FLAGS_DIR, RECENTLY_ON_TRACK_MINUTES, brand_logo_file, brand_payload, country_payload, default_drivers,
    recent_crossings, recent_drivers,
)
from .planning import (
    assign_finals, aware, bump, carry_forward, ceil5, delay_remaining, final_groups, final_letters, finalists,
    finished_day,
    lunch_window, monitor_target, RESULT_HOLD,
    plan_event, planned_end,
)
from .timing import (
    Entrant, RankedDriver, Result, Rules, Standing, low_point_ranking, qualifying_places, race_places, score, training,
)

SOUNDS_DIR = Path(__file__).resolve().parent / "sounds"
FONTS_DIR = Path(__file__).resolve().parent / "fonts"
RECENT_UNKNOWN_WINDOW = timedelta(minutes=30)
RACE_DAY_HOURS = timedelta(hours=8)  # default length of a new race day
MAX_LAP_US = 30 * 60 * 1_000_000  # longer gaps between passings are breaks, not laps
# This many times the track's minimum lap without crossing the line: in training a break (that gap is no lap); in a
# race the driver's row is dimmed with "stopped?" until he crosses again (a hint only).
BREAK_LAPS = 5


def sound_file(request, name):
    """Start horn and countdown clips made by `manage.py make_sounds`."""
    path = SOUNDS_DIR / f"{name}.wav"
    if not path.is_file():
        raise Http404(name)
    response = FileResponse(path.open("rb"), content_type="audio/wav")
    response["Cache-Control"] = "max-age=3600"
    return response


def font_file(request, name):
    """The monitor's typeface from race/fonts/ (Saira, under the Open Font License next to it)."""
    path = FONTS_DIR / f"{name}.woff2"
    if not path.is_file():
        raise Http404(name)
    response = FileResponse(path.open("rb"), content_type="font/woff2")
    response["Cache-Control"] = "max-age=86400"
    return response


def brand_logo(request, slug):
    """A brand's logo file from race/brands/ (shown instead of its badge)."""
    path = brand_logo_file(slug)
    if path is None:
        raise Http404(slug)
    response = FileResponse(path.open("rb"), content_type=BRAND_LOGO_TYPES[path.suffix])
    response["Cache-Control"] = "max-age=3600"
    return response


def country_flag(request, code):
    """A country's flag from race/flags/."""
    if code not in COUNTRIES:
        raise Http404(code)
    response = FileResponse((FLAGS_DIR / f"{code}.svg").open("rb"), content_type="image/svg+xml")
    response["Cache-Control"] = "max-age=86400"
    return response


NO_MARKS = {"brand": None, "country": None}


def marks_of(ids) -> dict[int, dict]:
    """Brand and country payloads ({"brand", "country"}) of each competitor, by competitor id."""
    return {pk: {"brand": brand_payload(brand), "country": country_payload(country)}
            for pk, brand, country in Competitor.objects.filter(pk__in=ids).values_list("pk", "brand", "country")}


class CompetitorForm(forms.ModelForm):
    class Meta:
        model = Competitor
        fields = ["name", "number", "transponder", "country", "brand"]
        # Both picked by clicking a flag or a logo (see competitor_form.html), no long dropdowns.
        widgets = {"brand": forms.RadioSelect, "country": forms.RadioSelect}


class QuickDriverForm(forms.ModelForm):
    """A new driver added straight from the race-day page."""

    class Meta:
        model = Competitor
        fields = ["name", "number", "transponder"]


class RaceForm(forms.ModelForm):
    class Meta:
        model = Race
        fields = [
            "name", "mode", "target_laps", "duration_minutes", "quali_laps", "quali_consecutive", "competitors",
            "qualifying",
        ]
        widgets = {"competitors": forms.CheckboxSelectMultiple, "mode": forms.RadioSelect, "qualifying": forms.HiddenInput}


def ms(us: int | None) -> int | None:
    return None if us is None else us // 1000


def lap_text(us: float | None) -> str:
    """Lap or race time as shown on the pages: 14.032, 1:02.517."""
    if us is None:
        return "–"
    minutes, seconds = divmod(us / 1_000_000, 60)
    return f"{int(minutes)}:{seconds:06.3f}" if minutes else f"{seconds:.3f}"


CLOCK_RE = re.compile(r"\s*(\d{1,2})[:.]?(\d{2})(?:[:.](\d{2}))?\s*")
# Text fields for times (24-hour, whatever language the browser uses; a browser time field shows AM/PM in English).
TIME24_PATTERN = r"\s*([01]?[0-9]|2[0-3])[:.]?[0-5][0-9]([:.][0-5][0-9])?\s*"
TIME24_ATTRS = {"inputmode": "numeric", "placeholder": "HH:MM", "pattern": TIME24_PATTERN, "maxlength": "8",
                "autocomplete": "off", "class": "time24", "title": "24-hour time, e.g. 18:30"}


def parse_clock(text: str) -> dt_time | None:
    """A typed 24-hour time: 18:30, 18.30, 1830, 7:05, 18:30:15; None if it is not one."""
    match = CLOCK_RE.fullmatch(text or "")
    if not match:
        return None
    hour, minute, second = int(match[1]), int(match[2]), int(match[3] or 0)
    return dt_time(hour, minute, second) if hour < 24 and minute < 60 and second < 60 else None


def decoder_payload(decoder: DecoderState) -> dict:
    return {
        "online": decoder.online,
        "connected": decoder.connected,
        "host": decoder.host,
        "description": decoder.description,
        "message": decoder.message,
        "status": decoder.status,
        "clock_ready": decoder.clock_ready,
        "last_message_at": decoder.last_message_at.isoformat() if decoder.last_message_at else None,
    }


def wall_time(time_us: int, decoder: DecoderState, fallback: datetime | None = None) -> str:
    """Decoder timestamp shown as PC local time of day."""
    if decoder.clock_offset_us is not None:
        when = datetime.fromtimestamp((time_us - decoder.clock_offset_us) / 1e6, tz=timezone.get_current_timezone())
    elif fallback is not None:
        when = timezone.localtime(fallback)
    else:
        return ""
    return when.strftime("%H:%M:%S.%f")[:-3]


# ---- dashboard -----------------------------------------------------------------------------------

class SimulationForm(forms.ModelForm):
    class Meta:
        model = Simulation
        fields = ["drivers", "lap_seconds", "min_lap_seconds", "deviation", "with_real"]

    def clean(self):
        data = super().clean()
        if (avg := data.get("lap_seconds")) and (low := data.get("min_lap_seconds")) and low > avg:
            self.add_error("min_lap_seconds", "Must not be above the average lap.")
        return data


def dashboard(request):
    sim = Simulation.current()
    names = dict(Competitor.objects.values_list("transponder", "name"))
    real = set(sim.real_transponders())
    bots = [{"transponder": t, "name": names.get(t, f"TX {t}"), "stopped": t in sim.stopped, "real": t in real}
            for t in sim.transponders()] if sim.running else []
    return render(request, "race/dashboard.html", {
        "running": Race.objects.filter(start_us__isnull=False, end_us__isnull=True),
        "simulation_form": SimulationForm(instance=sim),
        "decoder_config": DecoderConfig.current(),
        "bots": bots,
    })


@require_POST
def simulation_bot(request):
    """Stop a simulated driver where it is on the track (no more crossings), or let it drive on."""
    sim = Simulation.current()
    transponder = request.POST.get("transponder", "")
    if transponder in sim.transponders():
        stopped = set(sim.stopped)
        if request.POST.get("action") == "stop":
            stopped.add(transponder)
        else:
            stopped.discard(transponder)
        sim.stopped = sorted(stopped)
        sim.save(update_fields=["stopped"])
    return redirect(reverse("dashboard") + "#bots")


@require_POST
def decoder_search(request):
    """Search the wired network for decoders (a few seconds); JSON list for the Decoder page."""
    config = DecoderConfig.current()
    log: list[str] = []
    found = asyncio.run(find_decoders(config.port, log=log.append))
    current = DecoderState.current().host
    return JsonResponse({
        "found": [{
            "host": d["host"],
            "name": " ".join(filter(None, [d["description"], d["version"]])) or "device on the timing port",
            "decoder_id": f"{d['decoder_id']:08X}" if d["decoder_id"] is not None else "",
            "current": d["host"] == current,
        } for d in found],
        "log": log,
    })


@require_POST
def decoder_connect(request):
    """Use this decoder address from now on (the collector switches within a second); empty: back to the default."""
    host = request.POST.get("host", "").strip()
    config = DecoderConfig.current()
    if host:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,98}[A-Za-z0-9])?", host):
                messages.error(request, f"“{host}” is not an IP address or host name.")
                return redirect("dashboard")
    config.host = host
    config.changed_at = timezone.now()
    config.changed_by = DecoderConfig.SEARCH if request.POST.get("source") == DecoderConfig.SEARCH else DecoderConfig.MANUAL
    config.save()
    if not host:
        messages.info(request, "Back to the default decoder address (the one given to start.sh).")
    elif Simulation.objects.filter(pk=1, running=True).exists():
        messages.info(request, f"Decoder address set to {host}. It is used once the simulator is stopped.")
    else:
        messages.success(request, f"Connecting to the decoder at {host}…")
    return redirect("dashboard")


@require_POST
def simulation_control(request):
    """Start (with the posted settings) or stop the simulator; the collector switches source within a second."""
    sim = Simulation.current()
    if request.POST.get("action") == "stop":
        sim.running, sim.started_at, sim.stopped = False, None, []
        sim.save()
        messages.info(request, "Simulator stopped: back to the real decoder.")
        return redirect("dashboard")
    form = SimulationForm(request.POST, instance=sim)
    if not form.is_valid():
        messages.error(request, "Simulator not started: " + "; ".join(
            f"{form.fields[f].label}: {' '.join(e)}" for f, e in form.errors.items()))
        return redirect("dashboard")
    sim = form.save(commit=False)
    sim.running, sim.started_at = True, timezone.now()
    sim.save()
    added = sim.create_competitors()
    messages.success(request, f"Simulator on: {sim.drivers} drivers, laps {sim.lap_range}."
                     + (f" Added {added} simulated competitor{'s' if added != 1 else ''} (named after top off-road drivers) for races."
                        if added else ""))
    return redirect("dashboard")


@require_POST
def simulation_cleanup(request):
    passings, _ = Passing.objects.filter(simulated=True).delete()
    drivers = Competitor.objects.filter(simulated=True).count()
    Competitor.objects.filter(simulated=True).delete()
    messages.success(request, f"Deleted {passings} simulated passing{'s' if passings != 1 else ''} "
                              f"and {drivers} simulated driver{'s' if drivers != 1 else ''}.")
    return redirect("dashboard")


def dashboard_live(request):
    decoder = DecoderState.current()
    names = dict(Competitor.objects.values_list("transponder", "name"))
    recent = [
        {
            "time": wall_time(p.time_us, decoder, p.received_at),
            "passing_number": p.passing_number,
            "transponder": p.transponder,
            "name": names.get(p.transponder),
            "strength": p.strength,
            "hits": p.hits,
            "lap_ms": ms(p.time_us - p.prev_us) if p.prev_us and p.time_us - p.prev_us <= MAX_LAP_US else None,
            "simulated": p.simulated,
        }
        for p in Passing.objects.annotate(
            prev_us=Window(Lag("time_us"), partition_by=[F("decoder_id"), F("transponder")], order_by=F("time_us").asc())
        ).order_by("-received_at", "-time_us")[:20]
    ]
    sim, config = Simulation.current(), DecoderConfig.current()
    unknown = (
        Passing.objects.filter(received_at__gte=timezone.now() - RECENT_UNKNOWN_WINDOW)
        .exclude(transponder__in=names.keys())
        .values("transponder")
        .annotate(count=Count("id"), last=Max("received_at"))
        .order_by("-last")
    )
    return JsonResponse(
        {
            "decoder": decoder_payload(decoder),
            "address": {
                "host": config.host,
                "how": f"{config.get_changed_by_display()} at {timezone.localtime(config.changed_at):%H:%M}"
                if config.host and config.changed_at else "",
            },
            "simulation": {"running": sim.running, "passings": Passing.objects.filter(simulated=True).count()},
            "recent": recent,
            "unknown": [
                {
                    "transponder": u["transponder"],
                    "count": u["count"],
                    "last": timezone.localtime(u["last"]).strftime("%H:%M:%S"),
                    "assign_url": reverse("competitor_new") + f"?transponder={u['transponder']}",
                }
                for u in unknown
            ],
        }
    )


# ---- competitors ---------------------------------------------------------------------------------

class CompetitorList(ListView):
    """Real competitors, then the simulator's drivers in their own (folded) list; searched by name or transponder."""

    model = Competitor

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        real = [c for c in context["object_list"] if not c.simulated]
        context["real_count"] = len(real)
        context["groups"] = [
            {"title": "Real competitors", "simulated": False, "rows": real},
            {"title": "Simulated drivers", "simulated": True, "rows": [c for c in context["object_list"] if c.simulated]},
        ]
        return context


class BrandPicker:
    """Car brand and country are picked from the logos and flags, as they look on the monitor: each radio button with
    its brand or country."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["brand_choices"] = [(radio, brand_payload(radio.data["value"])) for radio in context["form"]["brand"]]
        context["country_choices"] = [(radio, country_payload(radio.data["value"])) for radio in context["form"]["country"]]
        return context


class CompetitorCreate(BrandPicker, CreateView):
    model = Competitor
    form_class = CompetitorForm
    success_url = reverse_lazy("competitor_list")

    def get_initial(self):
        return {"transponder": self.request.GET.get("transponder", "")}


class CompetitorUpdate(BrandPicker, UpdateView):
    model = Competitor
    form_class = CompetitorForm
    success_url = reverse_lazy("competitor_list")


class TrackForm(forms.ModelForm):
    class Meta:
        model = Track
        fields = ["name", "min_lap_seconds", "logo"]
        widgets = {"logo": forms.ClearableFileInput(attrs={"accept": "image/svg+xml,image/png,image/jpeg,image/webp"})}


def track_logo(request, pk):
    """A track's logo (uploaded on the Track tab)."""
    track = get_object_or_404(Track, pk=pk)
    if not track.logo:
        raise Http404("No logo")
    content_type = mimetypes.guess_type(track.logo.name)[0] or "application/octet-stream"
    response = FileResponse(track.logo.open("rb"), content_type=content_type)
    response["Cache-Control"] = "max-age=86400"  # the URL changes with the file
    return response


class TrackList(ListView):
    model = Track

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {"current": Track.get_current()}


class TrackCreate(CreateView):
    model = Track
    form_class = TrackForm
    success_url = reverse_lazy("track_list")


class TrackUpdate(UpdateView):
    model = Track
    form_class = TrackForm
    success_url = reverse_lazy("track_list")


class TrackDelete(DeleteView):
    model = Track
    success_url = reverse_lazy("track_list")


@require_POST
def track_use(request, pk):
    track = get_object_or_404(Track, pk=pk)
    track.make_current()
    messages.success(request, f"{track.name} is the current track: minimum lap {track.min_lap_seconds:g} s.")
    return redirect("track_list")


class CompetitorDelete(DeleteView):
    model = Competitor
    success_url = reverse_lazy("competitor_list")


# ---- races ---------------------------------------------------------------------------------------

class RaceList(ListView):
    model = Race


class RaceCreate(CreateView):
    model = Race
    form_class = RaceForm

    def get_initial(self):
        initial = {"competitors": default_drivers(), "name": f"Race {Race.objects.count() + 1}"}
        if self.request.GET.get("mode") == Race.QUALI:
            qualis = Race.objects.filter(mode=Race.QUALI).count()
            initial |= {"mode": Race.QUALI, "name": f"Qualifying {qualis + 1}", "duration_minutes": 10}
        if source := self.request.GET.get("from"):
            # Race after a qualifying: same field, its result is the starting grid.
            quali = get_object_or_404(Race, pk=source, mode=Race.QUALI)
            initial |= {
                "name": f"Race after {quali.name}", "mode": Race.LAPS, "competitors": quali.participants(),
                "qualifying": quali.pk,
            }
        return initial

    def get_success_url(self):
        return reverse("race_detail", args=[self.object.pk])


class RaceUpdate(UpdateView):
    model = Race
    form_class = RaceForm

    def form_valid(self, form):
        before = set(self.object.competitors.values_list("pk", flat=True))
        response = super().form_valid(form)
        added = [c.pk for c in form.cleaned_data["competitors"] if c.pk not in before]
        if self.object.event_id and added:
            joined, left = carry_forward(self.object, added)
            if joined:
                messages.info(self.request, f"Added to the following race{'s' if len(joined) > 1 else ''} too: "
                                            + ", ".join(r.name for r in joined) + ".")
            if left:
                messages.info(self.request, "Taken out of " + ", ".join(r.name for r in left)
                                            + " (one heat or final per round).")
        return response

    def get_success_url(self):
        return reverse("race_detail", args=[self.object.pk])


class RaceDelete(DeleteView):
    model = Race
    success_url = reverse_lazy("race_list")


def race_detail(request, pk):
    race = get_object_or_404(Race, pk=pk)
    now = timezone.localtime()
    if race.scheduled_at and race.scheduled_at > now:
        suggested = timezone.localtime(race.scheduled_at)  # race-day plan
    else:  # the next whole 5 minutes, at least 2 minutes from now
        soon = now + timedelta(minutes=2)
        suggested = (soon + timedelta(minutes=(5 - soon.minute % 5) % 5)).replace(second=0, microsecond=0)
    following = None
    if race.event:  # next in the (possibly edited) time order of the race day
        day = list(race.event.races.order_by("scheduled_at", "sequence"))
        following = next(iter(day[day.index(race) + 1:]), None)
    return render(request, "race/race_detail.html", {
        "race": race, "suggested_start": suggested, "track": Track.get_current(),
        "next_race": race.races.order_by("-created_at").first() if race.mode == Race.QUALI else None,
        "following": following,
    })


def monitor(request):
    """The one monitor page, left open all day: the race of the moment, else training (it asks `monitor_now`)."""
    return render(request, "race/monitor.html")


# The version of the pages this server runs (templates are read once per start): an open monitor reloads itself
# when it changes after a restart, so a restart without changed pages does not cost the monitor its sound.
PAGE_VERSION = str(max(p.stat().st_mtime_ns for p in (Path(__file__).resolve().parent / "templates").rglob("*.html")))


def monitor_now(request):
    """What the monitor shows now: a race (`planning.monitor_target`); else a race day that just finished (its
    ranking and podium, `planning.finished_day`); else training (both null). A screen forced from the race-day page
    (`Event.monitor_screen`: podium, standings) shows as that day, unless a race is on track or counting down."""
    now = timezone.now()
    race = monitor_target(now)
    # A screen forced from the race-day page (podium, standings) goes before anything but a race on track or counting down.
    forced = None if race and race.start_us is not None and race.end_us is None else Event.objects.filter(
        date=timezone.localdate(now), closed_at=None).exclude(monitor_screen="").order_by("-created_at").first()
    if forced:
        race, day = None, forced
    else:
        day = None if race else finished_day(now)
    track = Track.get_current()
    return JsonResponse({
        "page": PAGE_VERSION,
        "track": {"name": track.name, "logo": track.logo_url},
        "theme": monitor_theme(race, day, now),
        "race": race and {
            "id": race.pk, "name": race.name, "rule": race_rule(race), "scope": f"race-{race.pk}",
            # A new page version may reload the monitor (the voice then needs a click): not during a countdown, a race
            # or fresh results, but while a race is only planned or its results are held between race-day races.
            "reload_ok": race.start_us is None or (race.ended_at is not None and now - race.ended_at > RESULT_HOLD),
            "live_url": reverse("race_live", args=[race.pk]), "detail_url": reverse("race_detail", args=[race.pk]),
            # A race-day final that has ended, with several finals on the day: shown in turn with the finals standings.
            "standings_url": reverse("event_standings", args=[race.event_id]) if race.stage == Race.FINAL_STAGE
            and race.end_us is not None and race.event.races.filter(stage=Race.FINAL_STAGE).count() > 1 else None,
        },
        "day": day and {"id": day.pk, "name": day.name, "date": date_format(day.date, "j F Y"),
                        "url": reverse("event_standings", args=[day.pk]), "detail_url": reverse("event_detail", args=[day.pk]),
                        "screen": day.monitor_screen},
    })


def monitor_theme(race: Race | None, day: Event | None, now) -> str:
    """The race day's monitor theme (Event.theme): of the race shown, else of the finished day shown, else, for
    training, of today's race day still open (before, between and after its races). A race outside a race day has none."""
    if race:
        event = race.event
    else:
        event = day or Event.objects.filter(date=timezone.localdate(now), closed_at=None).order_by("-created_at").first()
    return event.theme if event else ""


def event_standings(request, pk):
    """The race day's overall ranking, for the monitor's ranking and podium screens."""
    event = get_object_or_404(Event, pk=pk)
    return JsonResponse({"name": event.name, **day_ranking(event, DecoderState.current())})


def day_ranking(event: Event, decoder: DecoderState) -> dict:
    """Everyone of the day in one order: the combined finals table with bump up / down, else Final A's ranking then
    B's …; the qualifying ranking when no final has been run. With a column per round run (R1 … for the finals, Q1 …
    for qualifying): each driver's points and place in it, the rounds left out of the total marked `dropped`."""
    finals_run = event.races.filter(stage=Race.FINAL_STAGE).exclude(start_us=None).exists()
    rows: list[tuple[str, RankedDriver]] = []
    if finals_run and event.bump_drivers and len(final_letters(event)) > 1:
        rows = combined_final_results(event, decoder)[0]
    elif finals_run:
        rows = [(name.removeprefix("Final").strip(), row) for name, ranked in final_results(event, decoder) for row in ranked]
    else:
        rows = [("", row) for row in event_ranking(event, decoder)]
    marks = marks_of([row.entrant.id for _, row in rows])
    numbers = sorted({n for _, row in rows for n in row.rounds})
    counted = event.final_counted_rounds if finals_run else event.counted_rounds

    def cells(row: RankedDriver) -> list[dict | None]:
        best = sorted(row.rounds, key=lambda n: (row.rounds[n].points, n))  # the best rounds count, the earlier on a tie
        kept = set(best[:counted] if counted else best)
        return [{"points": p.points, "place": p.rank, "note": p.note, "dropped": n not in kept}
                if (p := row.rounds.get(n)) else None for n in numbers]

    return {
        "columns": [f"{'R' if finals_run else 'Q'}{n}" for n in numbers],
        "rows": [{"position": i, "name": row.entrant.name, "number": row.entrant.number, "transponder": row.entrant.transponder,
                  **marks.get(row.entrant.id, NO_MARKS), "final": letter, "points": row.total if row.rounds else None,
                  "rounds": cells(row)}
                 for i, (letter, row) in enumerate(rows, 1)],
    }


def race_rule(race: Race) -> str:
    """The format under the race name on the monitor."""
    if race.mode == Race.QUALI:
        return (f"Qualifying · best {race.quali_laps} {'consecutive ' if race.quali_consecutive else ''}"
                f"lap{pluralize(race.quali_laps)}")
    if race.mode == Race.LAPS:
        return f"{race.target_laps} laps"
    return f"{race.duration_minutes} minute{pluralize(race.duration_minutes)} + finish lap"


def spoken_name(race: Race) -> str:
    """The race as the voice says it: "Final B2", "Qualifying round 1, heat 2", else its name."""
    if race.stage == Race.FINAL_STAGE:
        return race.name if race.name.startswith("Final") else f"Final {race.name}"
    if race.stage == Race.QUALI_STAGE:
        return f"Qualifying round {race.round_number}, heat {race.group}"
    return race.name


def standing_row(s: Standing, start_us: int | None, now_us: int | None, running: bool, marks: dict[int, dict],
                 stall_us: int | None = None) -> dict:
    """A board row. `stall_us`: in a race, how long without crossing the line before the row says "stopped?"."""
    in_lap = running and now_us is not None and s.lap_started_us is not None
    stalled = in_lap and stall_us is not None and now_us - s.lap_started_us > stall_us
    return {
        "position": s.position if s.laps else None,
        "name": s.entrant.name,
        **marks.get(s.entrant.id, NO_MARKS),
        "number": s.entrant.number,
        "transponder": s.entrant.transponder,
        "laps": len(s.laps),
        "total_ms": ms(s.last_completion - start_us) if s.laps else None,
        "last_ms": ms(s.laps[-1]) if s.laps else None,
        "best_ms": ms(min(s.laps)) if s.laps else None,
        "gap": s.gap,
        "finished": s.finished,
        "quali_ms": ms(s.quali_us),
        "quali_laps_used": s.quali_laps_used,
        "current_lap_ms": ms(now_us - s.lap_started_us) if in_lap else None,
        "stalled": stalled,
        "status": s.status,
        "grid": s.entrant.grid,
    }


def race_entrants(race: Race, decoder: DecoderState) -> list[Entrant]:
    """Participants with their grid position: a race-day final's assigned order, else the linked qualifying's
    order (drivers with a lap)."""
    grid: dict[int, int] = {}
    if race.grid_order:
        grid = {cid: i for i, cid in enumerate(race.grid_order, 1)}
    elif race.qualifying is not None:
        quali, _ = score_race(race.qualifying, decoder)
        grid = {s.entrant.id: i for i, s in enumerate((s for s in quali.standings if s.laps), 1)}
    return [Entrant(c.pk, c.name, c.number, c.transponder, grid.get(c.pk)) for c in race.participants()]


def score_race(race: Race, decoder: DecoderState) -> tuple[Result, int | None]:
    """Result of `race` and the decoder time it was evaluated at (end of race, or now while running)."""
    entrants = race_entrants(race, decoder)
    if race.start_us is None:
        grid_order = sorted(entrants, key=lambda e: (e.grid or float("inf"), e.name.lower()))
        return Result([Standing(e) for e in grid_order], [], None), None
    now_us = race.end_us
    if now_us is None and decoder.clock_offset_us is not None:
        now_us = decoder.decoder_now_us()
    passings = Passing.objects.filter(time_us__gte=race.start_us)
    if race.end_us is not None:
        passings = passings.filter(time_us__lte=race.end_us)
    rules = Rules(
        start_us=race.start_us,
        end_us=race.end_us,
        mode=race.mode,
        target_laps=race.target_laps,
        duration_us=race.duration_minutes * 60_000_000,
        min_lap_us=int(race.min_lap_seconds * 1_000_000),
        quali_laps=race.quali_laps,
        quali_consecutive=race.quali_consecutive,
    )
    return score(rules, entrants, passings.values_list("transponder", "time_us")), now_us


def race_live(request, pk):
    race = get_object_or_404(Race, pk=pk)
    decoder = DecoderState.current()
    result, now_us = score_race(race, decoder)
    payload = {
        "id": race.pk,
        "name": race.name,
        "spoken_name": spoken_name(race),
        "state": race.state,
        "mode": race.mode,
        "target_laps": race.target_laps,
        "duration_ms": race.duration_minutes * 60_000,
        "quali_laps": race.quali_laps,
        "quali_consecutive": race.quali_consecutive,
        "grid_source": "the qualifying ranking" if race.grid_order else race.qualifying.name if race.qualifying else None,
        "decoder": decoder_payload(decoder),
        "elapsed_ms": None,  # negative before a scheduled start
        "start_time": timezone.localtime(race.started_at).strftime("%H:%M:%S") if race.started_at else None,
        "planned": timezone.localtime(race.scheduled_at).strftime("%H:%M") if race.scheduled_at else None,
        "flag": False,
    }
    marks = marks_of([s.entrant.id for s in result.standings])
    if race.start_us is None:
        payload["standings"] = [standing_row(s, None, None, False, marks) for s in result.standings]
        payload["crossings"] = []
        return JsonResponse(payload)

    if now_us is not None:
        payload["elapsed_ms"] = ms(now_us - race.start_us)
    payload["flag"] = result.flag_us is not None and now_us is not None and result.flag_us <= now_us
    running = race.state == "running"
    stall_us = None if race.mode == Race.QUALI else BREAK_LAPS * int(race.min_lap_seconds * 1_000_000)
    payload["standings"] = [standing_row(s, race.start_us, now_us, running, marks, stall_us) for s in result.standings]
    payload["crossings"] = [
        {
            "time": wall_time(c.time_us, decoder),
            "name": c.entrant.name if c.entrant else None,
            "transponder": c.transponder,
            "kind": c.kind,
            "lap_ms": ms(c.lap_us),
            "lap_number": c.lap_number,
            "assign_url": None if c.entrant else reverse("competitor_new") + f"?transponder={c.transponder}",
        }
        for c in reversed(result.crossings[-15:])
    ]
    return JsonResponse(payload)


def race_results(request, pk):
    """Printable result sheet: standings and every lap of every driver."""
    race = get_object_or_404(Race, pk=pk)
    decoder = DecoderState.current()
    result, now_us = score_race(race, decoder)
    standings = [s for s in result.standings]
    laps = [s.laps for s in standings]
    fastest = min((lap for row in laps for lap in row), default=None)
    rows = []
    for s in standings:
        best = min(s.laps) if s.laps else None
        rows.append({
            "s": s,
            "position": s.position if s.laps else s.status or "–",
            "total": lap_text(s.last_completion - race.start_us) if s.laps and race.start_us else "–",
            "best": lap_text(best), "best_is_fastest": best is not None and best == fastest,
            "average": lap_text(statistics.fmean(s.laps)) if s.laps else "–",
            "quali": lap_text(s.quali_us) if s.quali_us is not None else "–",
            "used": " + ".join(f"L{n}" for n in s.quali_laps_used),
        })
    lap_table = [
        (n, [(lap_text(row[n - 1]), row[n - 1] == min(row), n in s.quali_laps_used) if n <= len(row) else ("", False, False)
             for s, row in zip(standings, laps)])
        for n in range(1, max(map(len, laps), default=0) + 1)
    ]
    return render(request, "race/race_results.html", {
        "race": race, "rows": rows, "standings": standings, "lap_table": lap_table, "fastest": lap_text(fastest),
        "fastest_by": next((s.entrant.name for s in standings if fastest is not None and fastest in s.laps), ""),
        "provisional": race.state != "finished", "auto_print": request.GET.get("print") == "1",
        "position_chart": position_chart(standings) if race.mode != Race.QUALI else None,
        "simulation": None,  # a result sheet, not the live screen
    })


def lap_chart(laps_us: list[int], counted: list[int], width: int = 760, height: int = 260) -> dict | None:
    """SVG coordinates for a driver's lap-time curve. Very slow laps (pit stop) are drawn at the top edge so
    they do not flatten the curve."""
    if not laps_us:
        return None
    left, right, top, bottom = 58, 16, 14, 30
    values = [us / 1_000_000 for us in laps_us]
    median, best = statistics.median(values), min(values)
    low, high = best, min(max(values), median * 1.6)
    pad = max((high - low) * 0.12, 0.25)
    low, high = low - pad, high + pad
    n = len(values)
    x = lambda i: left + (width - left - right) * (i / (n - 1) if n > 1 else 0.5)  # noqa: E731
    y = lambda v: top + (height - top - bottom) * (1 - (min(v, high) - low) / (high - low))  # noqa: E731
    dots = [{"x": round(x(i), 1), "y": round(y(v), 1), "lap": i + 1, "text": lap_text(laps_us[i]),
             "best": laps_us[i] == min(laps_us), "counted": i + 1 in counted, "clipped": v > high}
            for i, v in enumerate(values)]
    step = max(1, math.ceil(n / 12))
    average = statistics.fmean(values)
    return {
        "width": width, "height": height, "left": left, "right": width - right, "top": top, "bottom": height - bottom,
        "points": " ".join(f"{d['x']},{d['y']}" for d in dots), "dots": dots,
        "y_ticks": [{"y": round(y(low + (high - low) * k / 4), 1), "text": f"{low + (high - low) * k / 4:.2f}"} for k in range(5)],
        "x_ticks": [{"x": d["x"], "text": d["lap"]} for d in dots if (d["lap"] - 1) % step == 0 or d["lap"] == n],
        "average_y": round(y(average), 1), "average": f"{average:.3f}",
    }


def driver_hue(key: str) -> int:
    """A driver's colour (hue), the same as their cartoon buggy on the screens (FNV-1a, as in _live.html)."""
    h = 2166136261
    for c in key:
        h = ((h ^ ord(c)) * 16777619) & 0xFFFFFFFF
    return h % 360


def position_chart(standings: list[Standing], width: int = 960) -> dict | None:
    """Lap chart: each driver's position after every lap (the order in which that lap was completed), starting from
    the grid when every driver has a grid place. SVG coordinates and labels; None with fewer than two drivers."""
    drivers = [s for s in standings if s.completions]
    if len(drivers) < 2:
        return None
    laps = max(len(s.completions) for s in drivers)
    from_grid = all(s.entrant.grid for s in drivers)
    left, right, top, bottom, row = 170, 190, 18, 36, 30
    height = top + bottom + row * (len(drivers) - 1)
    first = 0 if from_grid else 1
    x = lambda lap: round(left + (width - left - right) * (lap - first) / max(1, laps - first), 1)  # noqa: E731
    y = lambda pos: top + row * (pos - 1)  # noqa: E731
    positions: dict[int, list[tuple[int, int]]] = {s.entrant.id: [] for s in drivers}
    if from_grid:
        for i, s in enumerate(sorted(drivers, key=lambda s: s.entrant.grid), 1):
            positions[s.entrant.id].append((0, i))
    for lap in range(1, laps + 1):
        done = sorted((s for s in drivers if len(s.completions) >= lap), key=lambda s: s.completions[lap - 1])
        for i, s in enumerate(done, 1):
            positions[s.entrant.id].append((lap, i))
    lines = []
    for s in drivers:
        points = positions[s.entrant.id]
        (_, start), (end_lap, end) = points[0], points[-1]
        lines.append({
            "name": s.entrant.name, "colour": f"hsl({driver_hue(s.entrant.transponder)} 75% 45%)", "positions": points,
            "points": " ".join(f"{x(lap)},{y(pos)}" for lap, pos in points),
            "dots": [{"x": x(lap), "y": y(pos)} for lap, pos in points],
            "start_y": y(start), "start": start, "end_x": x(end_lap), "end_y": y(end), "end": end,
        })
    step = max(1, math.ceil((laps - first + 1) / 20))
    return {
        "width": width, "height": height, "left": left, "right": width - right, "top": top, "bottom": height - bottom,
        "lines": lines, "rows": [y(p) for p in range(1, len(drivers) + 1)],
        "x_ticks": [{"x": x(lap), "text": "Grid" if lap == 0 else lap} for lap in range(first, laps + 1)
                    if lap in (first, laps) or (lap - first) % step == 0],
    }


@xframe_options_sameorigin  # shown in a dialog on the race page
def race_driver(request, pk, transponder):
    """One driver in one race: every lap, with the lap-time curve."""
    race = get_object_or_404(Race, pk=pk)
    result, _ = score_race(race, DecoderState.current())
    standing = next((s for s in result.standings if s.entrant.transponder == transponder), None)
    if standing is None:
        raise Http404("Driver not in this race")
    laps = standing.laps
    best = min(laps) if laps else None
    rows = [{"lap": i, "time": lap_text(lap), "delta": "" if lap == best else f"+{(lap - best) / 1_000_000:.3f}",
             "best": lap == best, "counted": i in standing.quali_laps_used}
            for i, lap in enumerate(laps, 1)]
    embed = request.GET.get("embed") == "1"
    return render(request, "race/race_driver.html", {
        "race": race, "s": standing, "rows": rows, "chart": lap_chart(laps, standing.quali_laps_used),
        "best": lap_text(best), "best_lap": laps.index(best) + 1 if laps else None,
        "average": lap_text(statistics.fmean(laps)) if laps else "–",
        "spread": f"{statistics.pstdev(laps) / 1_000_000:.3f}" if len(laps) > 1 else "–",
        "quali": lap_text(standing.quali_us) if standing.quali_us is not None else None,
        "live": race.state == "running", "embed": embed,
        **({"simulation": None} if embed else {}),
    })


def requested_start(request) -> datetime | None:
    """When the operator wants the race to start: now, in N minutes, or at a time of day."""
    now = timezone.now()
    if minutes := request.POST.get("in_minutes"):
        return now + timedelta(minutes=float(minutes))
    if request.POST.get("when") == "at":
        clock = parse_clock(request.POST.get("start_at", ""))
        if clock is None:
            return None
        today = datetime.combine(timezone.localdate(), clock, tzinfo=timezone.get_current_timezone())
        # "00:05" typed at 23:58 means tomorrow; "23:59" typed at 00:01 means a minute ago.
        return min((today + timedelta(days=d) for d in (-1, 0, 1)), key=lambda t: abs(t - now))
    return now


@require_POST
def race_start(request, pk):
    """Start now or schedule. The race page posts in the background (Accept: application/json) so it
    does not reload, which would silence the countdown voice until the next click."""
    race = get_object_or_404(Race, pk=pk)
    decoder = DecoderState.current()
    start = requested_start(request)
    error = None
    if race.start_us is not None:
        error = "Race already started. Reset it to run it again."
    elif not decoder.clock_ready:
        error = "Decoder clock unknown: is the decoder connected and `manage.py collect` running?"
    elif start is None:
        error = "Start time not understood: use hours:minutes, e.g. 14:30."
    elif start < timezone.now() - timedelta(seconds=5):
        error = f"{timezone.localtime(start):%H:%M:%S} has already passed."
    else:
        set_start(race, decoder, start)
    if request.headers.get("Accept") == "application/json":
        return JsonResponse({"error": error}, status=400 if error else 200)
    if error:
        messages.error(request, error)
    return redirect("race_detail", pk=pk)


def set_start(race: Race, decoder: DecoderState, start: datetime) -> None:
    """Start `race` at `start` (now or later). The decoder clock runs at an offset from the PC clock; passings
    are compared in decoder time. The race takes the current track's minimum lap. A cancelled start (`auto_held`) is
    released: an automatic day carries on from here."""
    race.start_us = decoder.decoder_now_us() + int((start - timezone.now()).total_seconds() * 1_000_000)
    race.started_at = start
    race.auto_held = False
    race.min_lap_seconds = Track.get_current().min_lap_seconds
    race.save(update_fields=["start_us", "started_at", "auto_held", "min_lap_seconds"])


def end_race(race: Race, decoder: DecoderState) -> list[str]:
    """Close a running race now (without a decoder clock: at its last stored passing), then apply bump up / down
    when it completes a round of finals. Returns who moved ("Ann up to Final A")."""
    if decoder.clock_offset_us is not None:
        race.end_us = decoder.decoder_now_us()
    else:
        last = Passing.objects.filter(time_us__gte=race.start_us).aggregate(t=Max("time_us"))["t"]
        race.end_us = last or race.start_us
    race.ended_at = timezone.now()
    race.save(update_fields=["end_us", "ended_at"])
    if race.event_id and race.stage == Race.FINAL_STAGE:
        return apply_bumps(race.event, race.round_number, decoder)
    return []


@require_POST
def race_end(request, pk):
    race = get_object_or_404(Race, pk=pk)
    if race.start_us is not None and race.end_us is None and (moves := end_race(race, DecoderState.current())):
        messages.info(request, f"Bump up / down for final round {race.round_number + 1}: " + "; ".join(moves) + ".")
    return redirect("race_detail", pk=pk)


def apply_bumps(event: Event, leg: int, decoder: DecoderState) -> list[str]:
    """Once every final of round `leg` has finished, set the later rounds' grids from its results: with bump up /
    bump down between the finals (`planning.bump`), else each final in its finishing order.
    Returns who moved ("Ann up to Final A"); empty when nobody did."""
    finals = event.races.filter(stage=Race.FINAL_STAGE)
    this = {r.group: r for r in finals.filter(round_number=leg)}
    later = list(finals.filter(round_number__gt=leg))
    if (not later or any(r.end_us is None for r in this.values())
            or any(r.start_us is not None for r in later)):  # a later round under way is left alone
        return []
    order = {letter: [s.entrant.id for s in score_race(race, decoder)[0].standings] for letter, race in this.items()}
    following = bump(order, event.bump_drivers if len(this) > 1 else 0)
    for race in later:
        race.competitors.set(following[race.group])
        race.grid_order = following[race.group]
    Race.objects.bulk_update(later, ["grid_order"])
    names = dict(Competitor.objects.filter(pk__in=[d for ids in following.values() for d in ids]).values_list("pk", "name"))
    was = {d: letter for letter, ids in order.items() for d in ids}
    return [f"{names[d]} {'up' if letter < was[d] else 'down'} to Final {letter}"
            for letter, ids in sorted(following.items()) for d in ids if was[d] != letter]


@require_POST
def race_reset(request, pk):
    race = get_object_or_404(Race, pk=pk)
    cancelled = race.state == "scheduled"
    race.start_us = race.end_us = race.started_at = race.ended_at = None
    # On a race day the day must not start it again by itself: it waits until it is started by hand or delayed.
    race.auto_held = race.event_id is not None and race.event.auto_start
    race.save(update_fields=["start_us", "end_us", "started_at", "ended_at", "auto_held"])
    text = "Start cancelled." if cancelled else "Race reset. Its passings are kept but no longer counted."
    if race.auto_held:
        text += " The race day waits for this race: start it by hand, or delay the remaining races to have it start automatically."
    messages.info(request, text)
    return redirect("race_detail", pk=pk)


# ---- free practice -------------------------------------------------------------------------------

TRAINING_RECENT_PASSINGS = 30


def training_page(request):
    return render(request, "race/training.html", {"session": TrainingSession.current()})


@require_POST
def training_new(request):
    TrainingSession.objects.create()
    return redirect("training")


def training_live(request):
    session = TrainingSession.current()
    decoder = DecoderState.current()
    passings = Passing.objects.filter(received_at__gte=session.started_at).values_list("transponder", "time_us")
    min_lap_us = int(Track.get_current().min_lap_seconds * 1_000_000)
    break_us = BREAK_LAPS * min_lap_us
    practice = training(passings, min_lap_us, break_us)
    drivers = practice.drivers
    fastest = min((d for d in drivers.values() if d.best), key=lambda d: (d.best[1], d.best[0]), default=None)
    competitors = {c.transponder: c for c in Competitor.objects.all()}
    now_us = decoder.decoder_now_us() if decoder.clock_offset_us is not None else None

    def label(transponder: str) -> str:
        c = competitors.get(transponder)
        return c.name if c else f"TX {transponder}"

    rows = []
    for d in drivers.values():
        best_us = d.best[1] if d.best else None
        on_track = now_us is not None and now_us - d.last_passing_us <= break_us
        c = competitors.get(d.transponder)
        rows.append(
            {
                "transponder": d.transponder,
                "last_crossing_us": d.last_passing_us,  # orders a crowded board (training page and monitor)
                "name": label(d.transponder),
                "brand": brand_payload(c.brand) if c else None,
                "country": country_payload(c.country) if c else None,
                "number": c.number if c else "",
                "assigned": c is not None,
                "laps": len(d.laps),
                "on_track": on_track,
                "current_lap_ms": ms(now_us - d.last_passing_us) if on_track else None,
                "last_ms": ms(d.laps[-1][1]) if d.laps else None,
                "best_ms": ms(best_us),
                "last_is_best": bool(d.laps) and d.laps[-1][0] == d.best[0],
                "is_fastest": d is fastest,
            }
        )
    rows.sort(key=lambda r: (r["best_ms"] is None, r["best_ms"] or 0, r["name"].lower()))
    return JsonResponse(
        {
            "session_started": timezone.localtime(session.started_at).strftime("%H:%M"),
            "decoder": decoder_payload(decoder),
            "drivers": rows,
            # Ids are "transponder:decoder time"; the page beeps / announces each id once.
            "passings": [
                {"id": f"{p.transponder}:{p.time_us}", "name": label(p.transponder), "kind": p.kind, "lap_ms": ms(p.lap_us)}
                for p in practice.passings[-TRAINING_RECENT_PASSINGS:]
            ],
            # The id changes only when a new fastest lap is set: the page announces it.
            "fastest": {"id": f"{fastest.transponder}:{fastest.best[0]}", "name": label(fastest.transponder),
                        "lap_ms": ms(fastest.best[1])} if fastest else None,
        }
    )


# ---- race day ------------------------------------------------------------------------------------

class EventForm(forms.ModelForm):
    class Meta:
        model = Event
        exclude = ["created_at", "closed_at"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "start_time": forms.TimeInput(attrs=TIME24_ATTRS, format="%H:%M"),
            "end_time": forms.TimeInput(attrs=TIME24_ATTRS, format="%H:%M"),
            "lunch_at": forms.TimeInput(attrs=TIME24_ATTRS, format="%H:%M"),
            "competitors": forms.CheckboxSelectMultiple,
            "final_mode": forms.RadioSelect,
            "theme": forms.RadioSelect,
        }

    # Set by the view when saving (re)plans the day: the first race must then start after the current time.
    start_after_now = False

    def clean(self):
        data = super().clean()
        start, end, lunch_at = data.get("start_time"), data.get("end_time"), data.get("lunch_at")
        now = timezone.localtime()
        if self.start_after_now and start and data.get("date") and aware(data["date"], start) <= now:
            self.add_error("start_time", f"Must be after the current time ({now:%H:%M}).")
        elif data.get("compact"):  # the finish time is ignored
            if data.get("lunch") and start and lunch_at and lunch_at <= start:
                self.add_error("lunch_at", "Must be after the first race.")
        elif start and end and end <= start:
            self.add_error("end_time", "Must be later than the first race.")
        elif data.get("lunch") and start and end and lunch_at and not start < lunch_at < end:
            self.add_error("lunch_at", "Must be between the first race and the end of the day.")
        for counted, rounds in COUNTED_ROUNDS.items():
            if data.get(counted) is not None and data.get(rounds) is not None and data[counted] > data[rounds]:
                self.add_error(counted, f"At most the number of rounds ({data[rounds]}); 0 counts every round.")
        return data


# Rounds counted -> the rounds they are taken from (also kept in step on the race-day form, event_form.html).
COUNTED_ROUNDS = {"counted_rounds": "quali_rounds", "final_counted_rounds": "final_rounds"}


def report_plan(request, event: Event) -> None:
    plan = plan_event(event)
    if not plan.races:
        messages.warning(request, "No drivers selected: nothing to plan.")
        return
    lunch = lunch_window(event)
    text = (f"{plan.races} races planned from {timezone.localtime(plan.first):%H:%M}, last one ending "
            f"{timezone.localtime(plan.end):%H:%M}" + (f", lunch {timezone.localtime(lunch[0]):%H:%M}–"
                                                     f"{timezone.localtime(lunch[1]):%H:%M}" if lunch else ""))
    late = 0 if event.compact else int((plan.end - aware(event.date, event.end_time)).total_seconds() // 60)
    if late > 0:
        messages.warning(request, f"{text}: {late} min after {event.end_time:%H:%M}. Use fewer qualifying rounds, "
                                  "shorter races, a shorter lunch or more drivers per race.")
    else:
        messages.success(request, text + ".")


class EventSections:
    """Groups the race-day form fields under headings."""

    SECTIONS = [
        ("Race day", ["name", "date", "start_time", "compact", "end_time", "changeover_minutes", "auto_start", "theme"]),
        ("Lunch break", ["lunch", "lunch_at", "lunch_minutes"]),
        ("Drivers", ["competitors", "max_per_race"]),
        ("Qualifying", ["quali_rounds", "quali_open", "quali_minutes", "quali_laps", "quali_consecutive", "counted_rounds"]),
        ("Finals", ["final_rounds", "final_counted_rounds", "bump_drivers", "final_mode", "final_laps", "final_minutes",
                    "est_lap_seconds"]),
    ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["sections"] = [(title, [context["form"][n] for n in names]) for title, names in self.SECTIONS]
        return context


class EventList(ListView):
    model = Event


class EventCreate(EventSections, CreateView):
    model = Event
    form_class = EventForm

    def get_initial(self):
        """First race on the next 5-minute mark after now, 8 hours for the day (ending 23:55 at the latest),
        lunch at 12:00 when that falls inside the day, else in the middle."""
        start = ceil5(timezone.localtime() + timedelta(seconds=1))
        end = min(start + RACE_DAY_HOURS, start.replace(hour=23, minute=55))
        noon = start.replace(hour=12, minute=0)
        lunch = noon if start < noon < end - timedelta(hours=1) else ceil5(start + (end - start) / 2)
        return {"competitors": recent_drivers(), "name": f"Race day {start:%d %b %Y}", "date": start.date(),
                "start_time": start.time(), "end_time": end.time(), "lunch_at": lunch.time()}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["recent_minutes"] = RECENTLY_ON_TRACK_MINUTES  # drivers ticked: those who crossed the line lately
        return context

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.start_after_now = True
        return form

    def form_valid(self, form):
        response = super().form_valid(form)
        report_plan(self.request, self.object)
        return response

    def get_success_url(self):
        return reverse("event_detail", args=[self.object.pk])


class EventUpdate(EventSections, UpdateView):
    model = Event
    form_class = EventForm

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.start_after_now = not self.object.races.exclude(start_us=None).exists()  # saving replans the day
        return form

    def form_valid(self, form):
        response = super().form_valid(form)
        if self.object.races.exclude(start_us=None).exists():
            # Heats are kept, but the ranking must follow the qualifying rule as now set: every heat, run or not,
            # is scored on it.
            changed = self.object.races.filter(stage=Race.QUALI_STAGE).exclude(
                quali_laps=self.object.quali_laps, quali_consecutive=self.object.quali_consecutive,
            ).update(quali_laps=self.object.quali_laps, quali_consecutive=self.object.quali_consecutive)
            rule = (f"best {self.object.quali_laps}{' consecutive' if self.object.quali_consecutive else ''} "
                    f"lap{'s' if self.object.quali_laps != 1 else ''}")
            messages.info(self.request, "Races have already run, so heats and schedule were kept; counted rounds apply "
                                        "to the ranking" + (f", and every qualifying heat is now scored on the {rule}."
                                                            if changed else "."))
        else:
            report_plan(self.request, self.object)
        return response

    def get_success_url(self):
        return reverse("event_detail", args=[self.object.pk])


class EventDelete(DeleteView):
    model = Event
    success_url = reverse_lazy("event_list")


def entrants(competitors) -> list[Entrant]:
    return [Entrant(c.pk, c.name, c.number, c.transponder) for c in competitors]


def run_rounds(races, decoder: DecoderState) -> dict[int, list[Standing]]:
    """Standings of the races that have started, grouped by round (all heats of a round together)."""
    rounds: dict[int, list[Standing]] = {}
    for race in races.exclude(start_us=None):
        result, _ = score_race(race, decoder)
        rounds.setdefault(race.round_number, []).extend(result.standings)
    return rounds


def event_ranking(event: Event, decoder: DecoderState) -> list[RankedDriver]:
    rounds = run_rounds(event.races.filter(stage=Race.QUALI_STAGE), decoder)
    return low_point_ranking(entrants(event.competitors.all()), rounds, event.counted_rounds, qualifying_places)


def final_results(event: Event, decoder: DecoderState) -> list[tuple[str, list[RankedDriver]]]:
    """Result of each final (A first), over its rounds with the best `final_counted_rounds` counting.

    With bump up / down a driver is classified in the final of the last round. Each round is a ladder: the
    finishing order of A, then B, then C… so in a round spent in a higher final a driver places ahead of every
    driver of the lower one. Without bumps this is simply each final's own results."""
    finals = event.races.filter(stage=Race.FINAL_STAGE)
    rounds = run_rounds(finals.order_by("group"), decoder)  # each round: A's standings, then B's …
    results = []
    for letter in final_letters(event):
        last = finals.filter(group=letter).order_by("-round_number").first()
        ranked = low_point_ranking(entrants(last.competitors.all()), rounds, event.final_counted_rounds, race_places)
        results.append((f"Final {letter}" if len(final_letters(event)) > 1 else "Final", ranked))
    return results


def combined_final_results(event: Event, decoder: DecoderState) -> tuple[
        list[tuple[str, RankedDriver]], dict[str, int], dict[tuple[int, int], Race]]:
    """With bump up / down: every finalist in one ranking. Each round is a ladder over the finals: Final A's places,
    then Final B's after all of A's drivers, and so on (8 drivers in A: the B winner is 9th and scores 9 points).
    Drivers are grouped by the final they drove in the last round (A first), then ordered by their total.
    Returns the rows with their final letter, the size of each final in the last round, and the race each driver
    drove in each round ((round, driver id) -> race)."""
    finals = list(event.races.filter(stage=Race.FINAL_STAGE).order_by("round_number", "group").prefetch_related("competitors"))
    if not finals:
        return [], {}, {}
    last = finals[-1].round_number
    lineup = {r.pk: [c.pk for c in r.competitors.all()] for r in finals}
    letter_of = {cid: r.group for r in finals if r.round_number == last for cid in lineup[r.pk]}
    if not letter_of:
        return [], {}, {}
    drove = {(r.round_number, cid): r for r in finals for cid in lineup[r.pk]}
    rounds: dict[int, list[Standing]] = {}
    place_of: dict[int, int] = {}  # id(standing) -> place in its round's ladder
    offset: dict[int, int] = {}
    for race in finals:
        before = offset.get(race.round_number, 0)
        offset[race.round_number] = before + len(lineup[race.pk])
        if race.start_us is None:
            continue
        standings = score_race(race, decoder)[0].standings
        rounds.setdefault(race.round_number, []).extend(standings)
        for i, (s, _) in enumerate(race_places(standings), 1):
            place_of[id(s)] = before + i

    def ladder(standings):
        return sorted(((s, "", place_of[id(s)]) for s in standings if id(s) in place_of), key=lambda t: t[2])

    letters = final_letters(event)
    ranked = low_point_ranking(entrants(Competitor.objects.filter(pk__in=letter_of)), rounds, event.final_counted_rounds, ladder)
    ranked.sort(key=lambda row: letters.index(letter_of[row.entrant.id]))  # stable: points order kept within a final
    for position, row in enumerate(ranked, 1):
        row.position = position
    sizes = {r.group: len(lineup[r.pk]) for r in finals if r.round_number == last}
    return [(letter_of[row.entrant.id], row) for row in ranked], sizes, drove


def finals_context(event: Event, decoder: DecoderState, final_rounds, letters: list[str]) -> dict:
    """Finals results for the race-day page: one combined table with bump up / down between several finals,
    else a table per final."""
    if event.bump_drivers and len(letters) > 1:
        rows, sizes, drove = combined_final_results(event, decoder)
        if not any(row.rounds for _, row in rows):
            rows = []
        return {
            "final_results": [],
            # Each round: the place, and the race it was driven in (A1, B2 …) so a bumped driver's rounds are clear.
            "combined_finals": [(letter, row, [(row.rounds.get(n), drove.get((n, row.entrant.id))) for n in final_rounds],
                                 ms_text(row.avg_lap_us))
                                for letter, row in rows],
            "first_final_size": sizes.get(letters[0], 0), "finalists": len(rows),
        }
    return {
        "combined_finals": [],
        "final_results": [
            (name, [(row, [row.rounds.get(n) for n in final_rounds], ms_text(row.avg_lap_us)) for row in ranked])
            for name, ranked in final_results(event, decoder) if any(row.rounds for row in ranked)
        ],
    }


def schedule_rows(event: Event, races: list[Race]) -> list[dict]:
    """Races in time order with block headings ("Qualifying round 1", "Finals") and the lunch break."""
    items = [(r.scheduled_at, 1, r) for r in races if r.scheduled_at]
    if lunch := lunch_window(event):
        items.append((lunch[0], 0, None))
    rows, block = [], None
    for at, _, race in sorted(items, key=lambda i: (i[0], i[1], i[2].sequence if i[2] else 0)):
        if race is None:
            rows.append({"kind": "lunch", "start": lunch[0], "end": lunch[1]})
            block = None
            continue
        if race.stage == Race.QUALI_STAGE:
            label = f"Qualifying round {race.round_number}"
        else:
            label = f"Finals round {race.round_number}" if event.final_rounds > 1 else "Finals"
        if label != block:
            rows.append({"kind": "heading", "label": label})
            block = label
        rows.append({"kind": "race", "race": race})
    return rows


def ms_text(us: float | None) -> str:
    return f"{us / 1_000_000:.3f}" if us is not None else "–"


def event_detail(request, pk):
    event = get_object_or_404(Event, pk=pk)
    races = list(event.races.order_by("scheduled_at", "sequence").prefetch_related("competitors"))
    finals = [r for r in races if r.stage == Race.FINAL_STAGE]
    decoder = DecoderState.current()
    ranking = event_ranking(event, decoder)
    letters = final_letters(event)
    # Final each driver goes to (or would go to) from the current ranking; no lap in qualifying: none.
    final_of = {
        driver: f"Final {letter}" if len(letters) > 1 else "Final"
        for letter, ids in final_groups(event, finalists(ranking), letters).items() for driver in ids
    }
    rounds = range(1, event.quali_rounds + 1)
    final_rounds = range(1, event.final_rounds + 1)
    # Final of each driver per round, to mark who was bumped up (↑) or down (↓) since the previous round.
    final_in = {(r.round_number, c.pk): r.group for r in finals for c in r.competitors.all()}
    for race in races:  # schedule shows finalists in grid order, heats in race-number order
        grid = {cid: i for i, cid in enumerate(race.grid_order)}
        drivers = sorted(race.competitors.all(), key=lambda c: (
            grid.get(c.pk, len(grid)), int(c.number) if c.number.isdigit() else float("inf"), c.name.lower()))
        race.lineup = []
        for c in drivers:
            before = final_in.get((race.round_number - 1, c.pk)) if race.stage == Race.FINAL_STAGE else None
            mark = "" if before in (None, race.group) else "↑" if race.group < before else "↓"
            race.lineup.append((c, mark))
    end = planned_end(event, races)
    late = int((end - aware(event.date, event.end_time)).total_seconds() // 60) if end and not event.compact else 0
    # Before the first race: drivers can be added from the page (the day is re-planned). Those who crossed the line
    # lately come first, and unknown transponders seen lately are offered for a new driver.
    can_add = not event.closed_at and not any(r.start_us for r in races)
    seen = recent_crossings() if can_add else {}
    on_day = {c.pk for c in event.competitors.all()}
    addable = sorted(((c, seen.get(c.transponder)) for c in Competitor.objects.all() if c.pk not in on_day),
                     key=lambda item: (item[1] is None, item[0].name.lower())) if can_add else []
    known = set(Competitor.objects.values_list("transponder", flat=True)) if can_add else set()
    return render(request, "race/event_detail.html", {
        "event": event,
        "races": races,
        "rows": schedule_rows(event, races),
        "planned_end": end,
        "late_minutes": max(late, 0),
        "next_race": next((r for r in races if r.state != "finished"), None),
        "rounds": rounds,
        "ranking": [(row, [(row.rounds.get(n), ms_text(p.quali_us) if (p := row.rounds.get(n)) and p.quali_us else "")
                           for n in rounds],
                     final_of.get(row.entrant.id, "no lap" if row.rounds else None), ms_text(row.avg_lap_us),
                     ms_text(row.best_quali_us) if row.best_quali_us is not None else "–")
                    for row in ranking],
        "final_rounds": final_rounds,
        **finals_context(event, decoder, final_rounds, letters),
        "first_final": f"Final {letters[0]}" if len(letters) > 1 else "the final",
        "final_count": len(letters),
        "finals": finals,
        "finals_assigned": any(f.grid_order for f in finals),
        "finals_started": any(f.start_us for f in finals),
        "today": event.date == timezone.localdate(),
        "quali_left": sum(1 for r in races if r.stage == Race.QUALI_STAGE and r.state != "finished"),
        "can_add": can_add, "addable": addable, "recent_minutes": RECENTLY_ON_TRACK_MINUTES,
        "unknown_seen": sorted(t for t in seen if t not in known),
    })


@require_POST
def event_add_drivers(request, pk):
    """Add drivers to a race day that has not started (ticked ones, and/or a new driver typed in), then re-plan it.
    A first race time already past moves to the next 5-minute mark."""
    event = get_object_or_404(Event, pk=pk)
    if event.races.exclude(start_us=None).exists():
        messages.error(request, "A race of this day has started: add a driver to a race from its Edit page instead.")
        return redirect("event_detail", pk=pk)
    added = list(Competitor.objects.filter(pk__in=request.POST.getlist("drivers")).exclude(events=event))
    if any(request.POST.get(f"new-{name}", "").strip() for name in QuickDriverForm.Meta.fields):
        new = QuickDriverForm(request.POST, prefix="new")
        if not new.is_valid():
            problems = "; ".join(f"{new.fields[name].label}: {' '.join(errors)}" for name, errors in new.errors.items())
            messages.error(request, f"Nothing added, the new driver has a problem ({problems})")
            return redirect("event_detail", pk=pk)
        added.append(new.save())
    if not added:
        messages.warning(request, "No driver ticked or typed in: nothing added.")
        return redirect("event_detail", pk=pk)
    event.competitors.add(*added)
    now = timezone.localtime()
    if event.date == now.date() and aware(event.date, event.start_time) <= now:
        event.start_time = ceil5(now + timedelta(seconds=1)).time()
        event.save(update_fields=["start_time"])
        messages.info(request, f"The first race was due already: the day now starts at {event.start_time:%H:%M}.")
    messages.success(request, "Added: " + ", ".join(c.name for c in added) + ".")
    report_plan(request, event)
    return redirect("event_detail", pk=pk)


@require_POST
def event_close(request, pk):
    """End a race day officially (no more automatic starts; the monitor goes back to training), or reopen it."""
    event = get_object_or_404(Event, pk=pk)
    event.closed_at = timezone.now() if request.POST.get("action") == "end" else None
    event.save(update_fields=["closed_at"])
    messages.info(request, "Race day ended: no more automatic starts, and the monitor shows training again."
                  if event.closed_at else "Race day reopened.")
    return redirect("event_detail", pk=pk)


@require_POST
def event_monitor(request, pk):
    """Force the podium or the overall standings on the monitor (prize giving), or set it back to automatic."""
    event = get_object_or_404(Event, pk=pk)
    screen = request.POST.get("screen", "")
    event.monitor_screen = screen if screen in dict(Event.SCREENS) else ""
    event.save(update_fields=["monitor_screen"])
    messages.info(request, f"The monitor shows the {event.get_monitor_screen_display().lower()} until set back to automatic."
                  if event.monitor_screen else "The monitor is automatic again.")
    return redirect("event_detail", pk=pk)


@require_POST
def event_auto(request, pk):
    """Pause or resume the automatic ends and starts of a race day."""
    event = get_object_or_404(Event, pk=pk)
    event.auto_start = request.POST.get("on") == "1"
    event.save(update_fields=["auto_start"])
    messages.info(request, "Automatic starts on: each race's start is set 10 to 5 minutes before its planned time and "
                           "each race ends when everyone has finished." if event.auto_start else
                           "Automatic starts paused: start and end each race from its page.")
    return redirect("event_detail", pk=pk)


@require_POST
def event_delay(request, pk):
    event = get_object_or_404(Event, pk=pk)
    # "+5" / "+10" buttons and the free field share the name; use whichever carries a value.
    filled = [v for v in request.POST.getlist("minutes") if v.strip()]
    try:
        minutes = int(filled[-1])
    except (IndexError, ValueError):
        messages.error(request, "Delay must be a whole number of minutes.")
    else:
        moved = delay_remaining(event, minutes)
        messages.success(request, f"{moved} races moved by {minutes:+d} minutes.")
    return redirect("event_detail", pk=pk)


@require_POST
def event_schedule(request, pk):
    """Save the times edited on the race-day page (races not started yet, and the lunch break)."""
    event = get_object_or_404(Event, pk=pk)

    def clock(value: str):
        if (parsed := parse_clock(value)) is None:
            raise ValueError(value)
        return parsed

    try:
        changed = []
        for race in event.races.filter(start_us=None):
            if value := request.POST.get(f"time_{race.pk}", "").strip():
                at = aware(event.date, clock(value))
                if at != race.scheduled_at:
                    race.scheduled_at, race.auto_held = at, False  # a new time releases a cancelled start
                    changed.append(race)
        lunch_at = clock(v) if event.lunch and (v := request.POST.get("lunch_at", "").strip()) else None
    except ValueError as exc:
        messages.error(request, f"Time not understood: {exc}. Nothing was saved.")
        return redirect("event_detail", pk=pk)
    Race.objects.bulk_update(changed, ["scheduled_at", "auto_held"])
    if lunch_at and lunch_at != event.lunch_at:
        event.lunch_at = lunch_at
        event.save(update_fields=["lunch_at"])
    messages.success(request, f"Schedule saved ({len(changed)} race{'s' if len(changed) != 1 else ''} moved).")
    return redirect("event_detail", pk=pk)


@require_POST
def event_finals(request, pk):
    event = get_object_or_404(Event, pk=pk)
    finals = event.races.filter(stage=Race.FINAL_STAGE)
    if finals.exclude(start_us=None).exists():
        messages.error(request, "A final has already started: the finals can no longer be changed.")
    else:
        ranked = finalists(event_ranking(event, DecoderState.current()))
        if not ranked:
            messages.error(request, "No driver has a lap in qualifying yet: the finals were not assigned.")
            return redirect("event_detail", pk=pk)
        assigned, cancelled = assign_finals(event, ranked)
        messages.success(request, "Finals assigned: " + ", ".join(f"{letter}: {len(ids)} drivers" for letter, ids in assigned.items())
                         + (f". Cancelled for lack of drivers: {', '.join(cancelled)}; the races after them moved up."
                            if cancelled else "."))
    return redirect("event_detail", pk=pk)
