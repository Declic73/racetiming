import time
from datetime import datetime, timedelta
from datetime import time as time_of_day
from pathlib import Path

from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from p3decoder.simulator import lap_range, simulated_transponders

CLOCK_SYNC_MAX_AGE_S = 60
DECODER_SILENT_AFTER_S = 15  # the decoder sends STATUS every 5 s


BRANDS_DIR = Path(__file__).resolve().parent / "brands"
BRAND_LOGO_TYPES = {".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp"}
# Car brands: slug -> (name, badge text, badge colour, text colour). The badge is a wordmark in the brand's colours,
# made to read at a glance on the monitor (same height as the text, high contrast, any theme). A logo file
# race/brands/<slug>.svg|png|webp, when present, is shown instead.
BRANDS = {
    "associated": ("Team Associated", "ASSOCIATED", "#0b4ea2", "#ffffff"),
    "xray": ("XRAY", "XRAY", "#111111", "#ffffff"),
    "mugen": ("Mugen Seiki", "MUGEN", "#d6001c", "#ffffff"),
    "sworkz": ("Sworkz", "SWORKZ", "#ff6a00", "#111111"),
    "tekno": ("Tekno RC", "TEKNO", "#1d1d1b", "#ffd400"),
    "mayako": ("Mayako", "MAYAKO", "#e30613", "#ffffff"),
    "serpent": ("Serpent", "SERPENT", "#003a8c", "#ffffff"),
    "tlr": ("TLR (Team Losi Racing)", "TLR", "#c8102e", "#ffffff"),
    "losi": ("Losi", "LOSI", "#000000", "#ffffff"),
    "kyosho": ("Kyosho", "KYOSHO", "#e60012", "#ffffff"),
    "yokomo": ("Yokomo", "YOKOMO", "#0057b8", "#ffffff"),
    "hb": ("HB Racing", "HB RACING", "#111111", "#ff3b30"),
    "schumacher": ("Schumacher", "SCHUMACHER", "#1b3f8b", "#ffffff"),
    "agama": ("Agama Racing", "AGAMA", "#ffcc00", "#111111"),
    "corally": ("Team Corally", "CORALLY", "#000000", "#f39200"),
    "tamiya": ("Tamiya", "TAMIYA", "#ffffff", "#c8102e"),
    "traxxas": ("Traxxas", "TRAXXAS", "#00529b", "#ffffff"),
    "infinity": ("Infinity", "INFINITY", "#000000", "#ffffff"),
}
BRAND_CHOICES = [(slug, BRANDS[slug][0]) for slug in sorted(BRANDS, key=lambda s: BRANDS[s][1])]  # by badge text

FLAGS_DIR = Path(__file__).resolve().parent / "flags"
# A driver's country: ISO 3166 code -> English name. Flags: race/flags/<code>.svg (from flag-icons, MIT licence).
COUNTRIES = {
    "ar": "Argentina", "au": "Australia", "at": "Austria", "be": "Belgium", "br": "Brazil", "ca": "Canada", "cn": "China",
    "cz": "Czechia", "dk": "Denmark", "fi": "Finland", "fr": "France", "de": "Germany", "hk": "Hong Kong", "hu": "Hungary",
    "ie": "Ireland", "it": "Italy", "jp": "Japan", "my": "Malaysia", "mx": "Mexico", "nl": "Netherlands",
    "nz": "New Zealand", "no": "Norway", "ph": "Philippines", "pl": "Poland", "pt": "Portugal", "sg": "Singapore",
    "sk": "Slovakia", "si": "Slovenia", "za": "South Africa", "kr": "South Korea", "es": "Spain", "se": "Sweden",
    "ch": "Switzerland", "tw": "Taiwan", "th": "Thailand", "gb": "United Kingdom", "us": "United States",
}
COUNTRY_CHOICES = sorted(COUNTRIES.items(), key=lambda c: c[1])


def country_payload(code: str) -> dict | None:
    """What a board needs to draw a country: its code, name and flag URL."""
    if code not in COUNTRIES:
        return None
    from django.urls import reverse

    return {"code": code, "name": COUNTRIES[code], "flag": reverse("country_flag", args=[code])}


def brand_logo_file(slug: str) -> Path | None:
    """The logo file put in race/brands/ for this brand, if any."""
    return next((p for ext in BRAND_LOGO_TYPES if (p := BRANDS_DIR / f"{slug}{ext}").is_file()), None)


def brand_payload(slug: str) -> dict | None:
    """What a board needs to draw a brand: its name, badge text and colours, and the logo file's URL if there is one."""
    if slug not in BRANDS:
        return None
    from django.urls import reverse

    name, short, bg, fg = BRANDS[slug]
    return {"slug": slug, "name": name, "short": short, "bg": bg, "fg": fg,
            "logo": reverse("brand_logo", args=[slug]) if brand_logo_file(slug) else None}


class Track(models.Model):
    """A track. The current one's minimum lap applies to training, qualifying and races alike."""

    name = models.CharField(max_length=100)
    min_lap_seconds = models.FloatField(
        "minimum lap (s)", default=5.0, validators=[MinValueValidator(1)],
        help_text="Any lap faster than this is discarded (a double read of the loop), in training, qualifying and "
        "races. Also: a first crossing sooner than this after a race start is the drive over the line from the grid, "
        "so it opens lap 1 wherever the grid is.",
    )
    logo = models.FileField(
        upload_to="tracks/", blank=True,
        validators=[FileExtensionValidator(["svg", "png", "jpg", "jpeg", "webp"])],
        help_text="Shown small in the corner of the monitor while this is the current track (SVG, PNG, JPEG or WebP).",
    )
    current = models.BooleanField(default=False, editable=False)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def logo_url(self) -> str | None:
        """The logo's address; the file name in the query makes browsers fetch a replaced logo again."""
        if not self.logo:
            return None
        from django.urls import reverse

        return f"{reverse('track_logo', args=[self.pk])}?v={Path(self.logo.name).name}"

    @classmethod
    def get_current(cls) -> "Track":
        """The track in use (the first one if none was chosen; a default one if there is none)."""
        return cls.objects.filter(current=True).first() or cls.objects.first() or cls.objects.create(name="Track", current=True)

    def make_current(self) -> None:
        Track.objects.exclude(pk=self.pk).update(current=False)
        Track.objects.filter(pk=self.pk).update(current=True)
        self.current = True


class Competitor(models.Model):
    name = models.CharField(max_length=100)
    number = models.CharField("race number", max_length=10, blank=True)
    transponder = models.CharField(max_length=32, unique=True)
    brand = models.CharField("car brand", max_length=20, blank=True, choices=BRAND_CHOICES,
                             help_text="Its logo is shown next to the name on the monitor and the race boards.")
    country = models.CharField(max_length=2, blank=True, choices=COUNTRY_CHOICES,
                               help_text="Its flag is shown next to the name on the monitor and the race boards.")
    simulated = models.BooleanField(default=False, help_text="A simulator driver, deleted with the simulated data.")

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.transponder})"

    @property
    def brand_info(self) -> dict | None:
        return brand_payload(self.brand)

    @property
    def country_info(self) -> dict | None:
        return country_payload(self.country)


class Passing(models.Model):
    """Every passing read from the decoder; races select theirs by decoder time."""

    decoder_id = models.BigIntegerField(null=True)
    passing_number = models.BigIntegerField(null=True)
    transponder = models.CharField(max_length=32, db_index=True)
    time_us = models.BigIntegerField(db_index=True, help_text="decoder clock, microseconds")
    strength = models.IntegerField(null=True)
    hits = models.IntegerField(null=True)
    received_at = models.DateTimeField(default=timezone.now)
    simulated = models.BooleanField(default=False, db_index=True, help_text="Made by the simulator, not a real decoder.")

    class Meta:
        ordering = ["time_us"]
        constraints = [
            models.UniqueConstraint(fields=["decoder_id", "passing_number", "time_us"], name="unique_passing"),
        ]


class DecoderConfig(models.Model):
    """Single row: the decoder address picked on the Decoder page (search, typed, or found automatically when
    the decoder moved). Empty host: the address given to start.sh / settings."""

    SEARCH, MANUAL, AUTO = "search", "manual", "auto"
    host = models.CharField(max_length=100, blank=True)
    port = models.PositiveIntegerField(default=5403)
    changed_at = models.DateTimeField(null=True)
    changed_by = models.CharField(max_length=10, blank=True,
                                  choices=[(SEARCH, "network search"), (MANUAL, "typed in"), (AUTO, "found automatically")])

    @classmethod
    def current(cls) -> "DecoderConfig":
        return cls.objects.get_or_create(pk=1)[0]


class Simulation(models.Model):
    """Single row set from the web UI: while `running`, the collector reads simulated drivers instead of the decoder."""

    running = models.BooleanField(default=False)
    drivers = models.PositiveIntegerField(default=5, validators=[MinValueValidator(1), MaxValueValidator(50)])
    lap_seconds = models.FloatField("average lap (s)", default=30, validators=[MinValueValidator(2)])
    min_lap_seconds = models.FloatField(
        "minimum lap (s)", default=28, validators=[MinValueValidator(2)], help_text="No lap is faster; at most the average."
    )
    deviation = models.FloatField(
        "deviation (s)", default=1, validators=[MinValueValidator(0)],
        help_text="How much laps vary around the average (standard deviation).",
    )
    started_at = models.DateTimeField(null=True)
    with_real = models.BooleanField(
        "include real drivers", default=False,
        help_text="The real competitors drive in the simulation too, picked first: with 8 drivers and 3 real "
        "competitors, those 3 and 5 simulated ones.",
    )
    # Transponders of drivers stopped on the Decoder page: they stand still on the track (no crossings) until driven
    # on, for testing a car that breaks down.
    stopped = models.JSONField(default=list, blank=True)

    @property
    def lap_range(self) -> str:
        return lap_range(self.lap_seconds, self.min_lap_seconds, self.deviation)

    @classmethod
    def current(cls) -> "Simulation":
        return cls.objects.get_or_create(pk=1)[0]

    def real_transponders(self) -> list[str]:
        """The real competitors driving in the simulation (with `with_real`), by name, at most `drivers` of them.
        Only numeric transponders: the simulated decoder sends numbers."""
        if not self.with_real:
            return []
        real = Competitor.objects.filter(simulated=False).order_by("name").values_list("transponder", flat=True)
        return [t for t in real if t.isdigit()][: self.drivers]

    @property
    def drivers_text(self) -> str:
        """For the banner: "8 simulated drivers", or with real drivers in "8 drivers (3 real, 5 simulated)"."""
        real = len(self.real_transponders())
        return f"{self.drivers} drivers ({real} real, {self.drivers - real} simulated)" if real else f"{self.drivers} simulated drivers"

    def transponders(self) -> list[str]:
        """Every transponder the simulator drives: the real competitors first (with `with_real`), then simulated ones."""
        real = self.real_transponders()
        return real + [str(t) for t in simulated_transponders(self.drivers - len(real))]

    def create_competitors(self) -> int:
        """A competitor per simulated transponder, so simulated drivers can be put in races; returns how many are new."""
        taken = set(Competitor.objects.values_list("transponder", flat=True))
        new = [
            Competitor(name=simulated_name(n), number=f"S{n}", transponder=str(t), brand=simulated_brand(n),
                       country=simulated_country(n), simulated=True)
            for n, t in enumerate(simulated_transponders(self.drivers - len(self.real_transponders())), 1)
            if str(t) not in taken
        ]
        Competitor.objects.bulk_create(new)
        return len(new)


# Simulated drivers carry made-up Danish names (in this order), each with a car brand, all from Denmark; beyond the
# list, "Sim driver N".
SIMULATED_DRIVERS = [
    ("Mads Kjærgaard", "associated", "dk"), ("Freja Holm", "tekno", "dk"), ("Tobias Bech", "associated", "dk"),
    ("Ida Mortensen", "xray", "dk"), ("Kasper Lund", "associated", "dk"), ("Sofie Dalgaard", "tekno", "dk"),
    ("Jonas Vestergaard", "sworkz", "dk"), ("Emma Thygesen", "mayako", "dk"), ("Mikkel Overgaard", "schumacher", "dk"),
    ("Laura Bisgaard", "sworkz", "dk"), ("Anders Kirkegaard", "infinity", "dk"), ("Mathilde Juhl", "associated", "dk"),
    ("Frederik Brix", "sworkz", "dk"), ("Clara Skov", "associated", "dk"), ("Nikolaj Hvid", "tamiya", "dk"),
    ("Signe Damgaard", "losi", "dk"), ("Christoffer Lykke", "tlr", "dk"), ("Maja Søndergaard", "kyosho", "dk"),
    ("Oliver Krogh", "", "dk"), ("Asta Bundgaard", "serpent", "dk"),
]


def simulated_name(n: int) -> str:
    """Name of simulated driver n (1-based)."""
    return SIMULATED_DRIVERS[n - 1][0] if n <= len(SIMULATED_DRIVERS) else f"Sim driver {n}"


def simulated_brand(n: int) -> str:
    """Car brand of simulated driver n (1-based); none beyond the list."""
    return SIMULATED_DRIVERS[n - 1][1] if n <= len(SIMULATED_DRIVERS) else ""


def simulated_country(n: int) -> str:
    """Country of simulated driver n (1-based); none beyond the list."""
    return SIMULATED_DRIVERS[n - 1][2] if n <= len(SIMULATED_DRIVERS) else ""


RECENTLY_ON_TRACK_MINUTES = 60


def recent_crossings(minutes: int = RECENTLY_ON_TRACK_MINUTES) -> dict[str, datetime]:
    """Transponders that crossed the line in the last `minutes`, with their latest crossing (PC time)."""
    since = timezone.now() - timedelta(minutes=minutes)
    return dict(Passing.objects.filter(received_at__gte=since).values("transponder")
                .annotate(last=models.Max("received_at")).values_list("transponder", "last"))


def recent_drivers(minutes: int = RECENTLY_ON_TRACK_MINUTES):
    """Drivers who crossed the line in the last `minutes`: ticked on a new race day."""
    return Competitor.objects.filter(transponder__in=recent_crossings(minutes))


def default_drivers():
    """Drivers ticked on a new race: those in the simulation while the simulator runs, else the real ones."""
    sim = Simulation.objects.filter(pk=1, running=True).first()
    return Competitor.objects.filter(transponder__in=sim.transponders()) if sim else Competitor.objects.filter(simulated=False)


class TrainingSession(models.Model):
    """Free practice: best laps count from the latest session start."""

    started_at = models.DateTimeField(default=timezone.now)

    @classmethod
    def current(cls) -> "TrainingSession":
        return cls.objects.order_by("-started_at").first() or cls.objects.create()


class DecoderState(models.Model):
    """Single row written by the `collect` command."""

    host = models.CharField(max_length=100, blank=True)
    connected = models.BooleanField(default=False)
    description = models.CharField(max_length=200, blank=True)
    message = models.CharField(max_length=300, blank=True)
    status = models.JSONField(default=dict)
    last_message_at = models.DateTimeField(null=True)
    clock_offset_us = models.BigIntegerField(null=True, help_text="decoder clock minus PC clock")
    clock_rtt_us = models.IntegerField(null=True)
    clock_synced_at = models.DateTimeField(null=True)

    @classmethod
    def current(cls) -> "DecoderState":
        return cls.objects.get_or_create(pk=1)[0]

    @property
    def online(self) -> bool:
        return (
            self.connected
            and self.last_message_at is not None
            and (timezone.now() - self.last_message_at).total_seconds() < DECODER_SILENT_AFTER_S
        )

    @property
    def clock_ready(self) -> bool:
        return (
            self.clock_offset_us is not None
            and self.clock_synced_at is not None
            and (timezone.now() - self.clock_synced_at).total_seconds() < CLOCK_SYNC_MAX_AGE_S
        )

    def decoder_now_us(self) -> int:
        return time.time_ns() // 1000 + self.clock_offset_us


class Event(models.Model):
    """A race day: qualifying rounds split into heats, an RC low-point ranking, then finals A, B, C…"""

    name = models.CharField(max_length=100)
    date = models.DateField(default=timezone.localdate)
    start_time = models.TimeField("first race at", default=time_of_day(10, 0))
    end_time = models.TimeField(
        "races finish by", default=time_of_day(17, 0),
        help_text="The planner spreads the races so the last one ends by then (starts on 5-minute marks).",
    )
    compact = models.BooleanField(
        "compact day", default=False,
        help_text="Races as close together as possible: each starts the minimum changeover after the previous one's "
        "expected end (on a whole minute), around the lunch break. The finish time is then ignored.",
    )
    auto_start = models.BooleanField(
        "automatic starts", default=True,
        help_text="The day runs by itself: each race's start is set 10 to 5 minutes before its planned time (at least "
        "5 minutes ahead, so it can be announced) and each race ends when everyone has finished. Cancelling a start "
        "holds the day at that race; delaying the remaining races moves the starts.",
    )
    lunch = models.BooleanField("lunch break", default=True)
    lunch_at = models.TimeField("lunch at", default=time_of_day(12, 0))
    lunch_minutes = models.PositiveIntegerField("lunch duration (minutes)", default=45)
    competitors = models.ManyToManyField(Competitor, blank=True, verbose_name="drivers", related_name="events")
    max_per_race = models.PositiveIntegerField(
        "max drivers per race", default=10, validators=[MinValueValidator(1)],
        help_text="Qualifying rounds are split into heats (unless open to all) and the field into finals of at most "
        "this many drivers.",
    )
    changeover_minutes = models.PositiveIntegerField(
        "minimum changeover (minutes)", default=5, help_text="Shortest time between the end of a race and the next start."
    )
    quali_rounds = models.PositiveIntegerField("qualifying rounds", default=3, validators=[MinValueValidator(1)])
    quali_open = models.BooleanField(
        "open to all", default=False,
        help_text="No limit on drivers in qualifying: each round is one heat with every driver. The finals are still "
        "split by the max drivers per race.",
    )
    quali_minutes = models.PositiveIntegerField("qualifying duration (minutes)", default=5, validators=[MinValueValidator(1)])
    quali_laps = models.PositiveIntegerField(
        "qualifying laps", default=2, validators=[MinValueValidator(1)], help_text="Each heat is ranked on the best this many laps."
    )
    quali_consecutive = models.BooleanField("consecutive laps", default=False)
    counted_rounds = models.PositiveIntegerField(
        "qualifying rounds counted", default=2,
        help_text="Each driver's best (lowest-point) N rounds count, e.g. 2 of 3; 0 counts every round.",
    )
    final_rounds = models.PositiveIntegerField(
        "final rounds", default=5, validators=[MinValueValidator(1)],
        help_text="How many times each final (A, B, C…) is run; the drivers only change by bump up / down.",
    )
    bump_drivers = models.PositiveIntegerField(
        "bump up / down", default=1,
        help_text="With several finals and final rounds: after each round the first N of a final move up to the next "
        "final, and the last N of that final move down, for the following rounds. 0 turns it off.",
    )
    final_counted_rounds = models.PositiveIntegerField(
        "final rounds counted", default=3,
        help_text="Each driver's best (lowest-point) N final rounds count; 0 counts every round.",
    )
    final_mode = models.CharField(max_length=5, choices=[("laps", "Number of laps"), ("time", "Time limit")], default="laps")
    final_laps = models.PositiveIntegerField(default=10, validators=[MinValueValidator(1)])
    final_minutes = models.PositiveIntegerField("final duration (minutes)", default=5, validators=[MinValueValidator(1)])
    est_lap_seconds = models.FloatField(
        "expected lap time (s)", default=30, validators=[MinValueValidator(1)],
        help_text="Used to estimate how long a laps final takes in the schedule.",
    )
    THEMES = [("", "No theme"), ("christmas", "🎄 Christmas"), ("winter", "❄️ Winter"), ("spring", "🌸 Spring"),
              ("summer", "☀️ Summer"), ("fall", "🍂 Fall")]
    theme = models.CharField(
        "monitor theme", max_length=10, blank=True, default="", choices=THEMES,
        help_text="Seasonal animations on the monitor all day: snow, lights and Santa's sleigh; ice crystals, icicles "
        "and a sliding penguin; blossom and butterflies; bubbles, bunting and a beach ball; falling leaves and a hedgehog.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    SCREENS = [("", "Automatic"), ("podium", "Podium"), ("standings", "Overall standings")]
    monitor_screen = models.CharField(
        "monitor screen", max_length=10, blank=True, default="", choices=SCREENS,
        help_text="Forced on the monitor (prize giving) until set back to automatic; a race on track or counting down "
        "still goes first.",
    )
    closed_at = models.DateTimeField(
        "officially ended", null=True, blank=True,
        help_text="Set with End race day: no more automatic starts, and the monitor goes back to training.",
    )

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self) -> str:
        return self.name


class Race(models.Model):
    LAPS, TIME, QUALI = "laps", "time", "quali"
    MODES = [(LAPS, "Race: number of laps"), (TIME, "Race: time limit"), (QUALI, "Qualifying: best laps in a time limit")]

    name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    mode = models.CharField(max_length=5, choices=MODES, default=LAPS)
    target_laps = models.PositiveIntegerField(default=10, validators=[MinValueValidator(1)], help_text="Laps race only.")
    duration_minutes = models.PositiveIntegerField(
        default=5, validators=[MinValueValidator(1)], help_text="Time-limit race and qualifying."
    )
    quali_laps = models.PositiveIntegerField(
        "qualifying laps", default=2, validators=[MinValueValidator(1)],
        help_text="Qualifying: ranked on the sum of this many best laps.",
    )
    quali_consecutive = models.BooleanField(
        "consecutive laps", default=False, help_text="Qualifying: the best laps must follow each other."
    )
    min_lap_seconds = models.FloatField(
        default=5.0, help_text="The track's minimum lap, taken when the race starts (results stay as they were run)."
    )
    competitors = models.ManyToManyField(
        Competitor, blank=True, help_text="Leave empty to include every competitor."
    )
    qualifying = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="races",
        help_text="Qualifying whose result is this race's starting grid.",
    )
    # Race day (Event) planning
    QUALI_STAGE, FINAL_STAGE = "quali", "final"
    event = models.ForeignKey(Event, null=True, blank=True, on_delete=models.CASCADE, related_name="races")
    stage = models.CharField(max_length=5, blank=True, choices=[(QUALI_STAGE, "Qualifying"), (FINAL_STAGE, "Final")])
    round_number = models.PositiveIntegerField(null=True, blank=True)
    group = models.CharField(max_length=5, blank=True, help_text="Heat number or final letter.")
    sequence = models.PositiveIntegerField(default=0)
    scheduled_at = models.DateTimeField("planned start", null=True, blank=True)
    grid_order = models.JSONField(default=list, blank=True, help_text="Competitor ids in starting order.")
    auto_held = models.BooleanField(
        default=False, help_text="Its start was cancelled: an automatic race day waits until it is started by hand or delayed."
    )
    start_us = models.BigIntegerField(null=True, help_text="decoder clock")
    end_us = models.BigIntegerField(null=True, help_text="decoder clock")
    started_at = models.DateTimeField(null=True)
    ended_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.name

    @property
    def state(self) -> str:
        if self.start_us is None:
            return "ready"
        if self.end_us is not None:
            return "finished"
        return "scheduled" if self.started_at > timezone.now() else "running"

    def participants(self):
        selected = self.competitors.all()
        # A race-day race lists only its own drivers (a final has none until it is assigned).
        return selected if self.event_id or selected.exists() else Competitor.objects.all()
