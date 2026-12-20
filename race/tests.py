import io
import time
from datetime import datetime, timedelta
from datetime import time as dt_time

from django.db.models import F
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .models import Competitor, DecoderConfig, DecoderState, Event, Passing, Race, Simulation, Track, TrainingSession
from .planning import assign_finals, bump, ceil5, fit_schedule, plan_event, race_minutes, split
from . import autorun
from .autorun import tick
from .views import final_results
from .timing import (
    Entrant, RoundPlace, Rules, Standing, best_laps, low_point_ranking, qualifying_places, race_places, score, training,
)

S = 1_000_000
START = 1_000_000 * S
A, B, C = Entrant(1, "Alice", "1", "100"), Entrant(2, "Bob", "2", "200"), Entrant(3, "Carl", "3", "300")


def rules(**kw):
    base = dict(start_us=START, end_us=None, mode="laps", target_laps=3, duration_us=60 * S, min_lap_us=5 * S)
    return Rules(**(base | kw))


def at(transponder, seconds):
    return (transponder, START + int(seconds * S))


class GridTests(TestCase):
    def test_grid_orders_competitors_without_laps(self):
        alice, bob = Entrant(1, "Alice", "1", "100", grid=2), Entrant(2, "Bob", "2", "200", grid=1)
        carl = Entrant(3, "Carl", "3", "300")  # did not qualify
        self.assertEqual([s.entrant.name for s in score(rules(), [alice, bob, carl], []).standings], ["Bob", "Alice", "Carl"])
        # A completed lap counts before grid position.
        self.assertEqual([s.entrant.name for s in score(rules(), [alice, bob, carl], [at("300", 30)]).standings],
                         ["Carl", "Bob", "Alice"])


class ScoringTests(TestCase):
    def test_laps_race_flag_and_ranking(self):
        passings = [
            at("100", 20), at("200", 22), at("100", 40), at("200", 45), at("100", 60),  # Alice wins at 60 s
            at("200", 66),  # Bob's finish crossing (lap 3)
            at("100", 80),  # after Alice's finish: ignored
            at("999", 30),  # unknown transponder
        ]
        r = score(rules(), [A, B, C], passings)
        self.assertEqual(r.flag_us, START + 60 * S)
        alice, bob, carl = r.standings
        self.assertEqual((alice.entrant.name, len(alice.laps), alice.finished), ("Alice", 3, True))
        self.assertEqual((bob.entrant.name, len(bob.laps), bob.finished, bob.gap), ("Bob", 3, True, "+6.000"))
        self.assertEqual((carl.entrant.name, len(carl.laps), carl.finished), ("Carl", 0, False))
        kinds = [(c.transponder, c.kind) for c in r.crossings]
        self.assertIn(("100", "after_finish"), kinds)
        self.assertIn(("999", "unknown"), kinds)

    def test_dns_and_dnf_once_the_race_is_over(self):
        dan, eve = Entrant(4, "Dan", "10", "400"), Entrant(5, "Eve", "2", "500")  # never on the line
        timed = dict(mode="time", duration_us=60 * S)
        passings = [at("100", 20), at("200", 21), at("300", 22), at("300", 24),  # 24 s: Carl near the line, ignored
                    at("100", 40), at("200", 41), at("100", 61)]  # Alice takes the flag; Bob and Carl stopped
        running = score(rules(**timed), [A, B, C, dan, eve], passings).standings
        self.assertEqual([(s.entrant.name, s.status) for s in running][-2:], [("Dan", ""), ("Eve", "")])  # no label yet
        carl = next(s for s in running if s.entrant.name == "Carl")
        self.assertEqual((carl.laps, carl.lap_started_us), ([22 * S], START + 22 * S))  # the ignored crossing changed nothing
        over = score(rules(**timed, end_us=START + 125 * S), [A, B, C, dan, eve], passings).standings
        self.assertEqual([(s.entrant.name, len(s.laps), s.status) for s in over],
                         [("Alice", 3, ""), ("Bob", 2, "DNF"), ("Carl", 1, "DNF"), ("Eve", 0, "DNS"), ("Dan", 0, "DNS")])
        # Ended before the flag (End pressed early): nobody could take it, so nobody is DNF.
        early = score(rules(**timed, end_us=START + 45 * S), [A, B, C, dan, eve], passings).standings
        self.assertEqual([s.status for s in early], ["", "", "", "DNS", "DNS"])
        # Laps race: over the line from the grid then stopped is a start (DNF), not DNS.
        over = score(rules(end_us=START + 100 * S), [A, B], [at("100", 20), at("200", 2), at("100", 40), at("100", 60)]).standings
        self.assertEqual([(s.entrant.name, s.status) for s in over], [("Alice", ""), ("Bob", "DNF")])
        # Qualifying: DNS without a lap.
        quali = score(rules(mode="quali", quali_laps=1, end_us=START + 100 * S), [A, B], [at("100", 5), at("100", 30)]).standings
        self.assertEqual([(s.entrant.name, s.status) for s in quali], [("Alice", ""), ("Bob", "DNS")])

    def test_lapped_competitor_finishes_on_next_crossing(self):
        passings = [at("100", 20), at("200", 30), at("100", 40), at("100", 60), at("200", 62), at("200", 90)]
        alice, bob, _ = score(rules(), [A, B, C], passings).standings
        self.assertEqual((len(bob.laps), bob.finished, bob.gap), (2, True, "+1 lap"))
        self.assertEqual(bob.completions[-1], START + 62 * S)  # 90 s crossing is after his finish

    def test_double_reads_and_only_full_laps_wherever_the_grid_is(self):
        # Grid behind the line: over the line 2 s after the start (sooner than the minimum lap), which opens lap 1.
        passings = [at("100", 2), at("100", 3), at("100", 25), at("100", 26), at("100", 47)]
        alice = score(rules(), [A], passings).standings[0]
        self.assertEqual(alice.laps, [23 * S, 22 * S])  # 3 s and 26 s are double reads
        # Grid in front of the line: the first crossing comes after a full lap and completes lap 1, from the start.
        alice = score(rules(), [A], [at("100", 21), at("100", 43)]).standings[0]
        self.assertEqual(alice.laps, [21 * S, 22 * S])

    def test_time_race(self):
        passings = [at("100", 25), at("200", 28), at("100", 50), at("200", 56), at("100", 75), at("200", 84)]
        r = score(rules(mode="time", duration_us=60 * S), [A, B], passings)
        self.assertEqual(r.flag_us, START + 60 * S)
        alice, bob = r.standings
        self.assertEqual((len(alice.laps), alice.finished, len(bob.laps), bob.finished), (3, True, 3, True))
        self.assertEqual(bob.gap, "+9.000")

    def test_passings_outside_race_window_ignored(self):
        passings = [at("100", -10), at("100", 20), at("100", 40)]
        alice = score(rules(end_us=START + 30 * S), [A], passings).standings[0]
        self.assertEqual(alice.laps, [20 * S])

    def test_best_laps(self):
        laps = [30, 25, 40, 26, 24]
        self.assertEqual(best_laps(laps, 2, consecutive=False), (49, [2, 5]))
        self.assertEqual(best_laps(laps, 2, consecutive=True), (50, [4, 5]))
        self.assertEqual(best_laps(laps, 3, consecutive=True), (90, [3, 4, 5]))
        self.assertIsNone(best_laps(laps[:1], 2, consecutive=False))

    def test_qualifying_ranking(self):
        q = dict(mode="quali", duration_us=60 * S, quali_laps=2)
        passings = [
            at("100", 5), at("100", 30), at("100", 45), at("100", 75),  # out lap, 25, 15, finishing lap 30
            at("100", 90),  # after time + finishing lap: ignored
            at("200", 8), at("200", 28), at("200", 48),  # 20, 20
            at("300", 10), at("300", 22),  # only one lap: unranked behind the others
        ]
        alice, bob, carl = score(rules(**q), [A, B, C], passings).standings
        self.assertEqual((alice.entrant.name, alice.quali_us, alice.quali_laps_used, alice.finished), ("Alice", 40 * S, [1, 2], True))
        self.assertEqual((bob.entrant.name, bob.quali_us, bob.gap), ("Bob", 40 * S, "+0.000"))  # tie: more laps first
        self.assertEqual((carl.entrant.name, carl.quali_us, carl.position), ("Carl", None, 3))
        # Consecutive rule: Alice's 15 s lap is followed by a 30 s lap -> best pair is laps 1-2 (25 + 15).
        alice_c = score(rules(**q, quali_consecutive=True), [A], passings).standings[0]
        self.assertEqual((alice_c.quali_us, alice_c.quali_laps_used), (40 * S, [1, 2]))

    def test_qualifying_consecutive_changes_order(self):
        q = dict(mode="quali", duration_us=600 * S, quali_laps=2)
        passings = [
            at("100", 0.5), at("100", 20.5), at("100", 50.5), at("100", 70.5),  # 20, 30, 20: best pair 40, consecutive 50
            at("200", 1), at("200", 23), at("200", 45),  # 22, 22: 44 either way
        ]
        free = score(rules(**q), [A, B], passings).standings
        consec = score(rules(**q, quali_consecutive=True), [A, B], passings).standings
        self.assertEqual([s.entrant.name for s in free], ["Alice", "Bob"])
        self.assertEqual([s.entrant.name for s in consec], ["Bob", "Alice"])
        self.assertEqual(consec[1].gap, "+6.000")

    def test_qualifying_late_start(self):
        q = dict(mode="quali", duration_us=300 * S, quali_laps=2)
        passings = [
            at("100", 3), at("100", 23), at("100", 44), at("100", 66),  # out at once: 20, 21, 22
            at("200", 150), at("200", 169), at("200", 188),  # goes out 2.5 min late: 19, 19
            at("300", 301), at("300", 320),  # first crossing after time's up: no lap
        ]
        bob, alice, carl = score(rules(**q), [A, B, C], passings).standings  # the late starter is fastest
        self.assertEqual((bob.entrant.name, bob.laps, bob.quali_us, bob.position), ("Bob", [19 * S, 19 * S], 38 * S, 1))
        self.assertEqual((alice.entrant.name, alice.laps, alice.quali_us), ("Alice", [20 * S, 21 * S, 22 * S], 41 * S))
        self.assertEqual((carl.entrant.name, carl.laps, carl.lap_started_us), ("Carl", [], None))
        kinds = [(c.transponder, c.kind) for c in score(rules(**q), [A, B, C], passings).crossings]
        self.assertEqual([k for tr, k in kinds if tr == "200"], ["start", "lap", "lap"])
        self.assertEqual([k for tr, k in kinds if tr == "300"], ["after_finish", "after_finish"])

    def test_lap_in_progress(self):
        r = score(rules(mode="quali", duration_us=60 * S), [A, B], [at("100", 5), at("100", 30)])
        alice, bob = r.standings
        self.assertEqual(alice.lap_started_us, START + 30 * S)
        self.assertIsNone(bob.lap_started_us)  # not on track yet

    def test_training_laps(self):
        passings = [("100", 0), ("100", 2 * S), ("100", 20 * S), ("100", 1000 * S), ("100", 1018 * S), ("200", 5 * S)]
        t = training(passings, min_lap_us=5 * S, max_lap_us=600 * S)
        d = t.drivers
        # 2 s: double read; 20 s lap; 980 s pit stop: no lap; then an 18 s lap.
        self.assertEqual(d["100"].laps, [(20 * S, 20 * S), (1018 * S, 18 * S)])
        self.assertEqual(d["100"].best, (1018 * S, 18 * S))
        self.assertEqual((d["200"].laps, d["200"].best), ([], None))
        # Passings that beep: double reads left out, pit exit is not a lap.
        self.assertEqual([(p.transponder, p.time_us // S, p.kind, p.lap_us) for p in t.passings], [
            ("100", 0, "out", None), ("200", 5, "out", None), ("100", 20, "lap", 20 * S),
            ("100", 1000, "out", None), ("100", 1018, "lap", 18 * S),
        ])


class RaceFlowTests(TestCase):
    def setUp(self):
        self.alice = Competitor.objects.create(name="Alice", number="7", transponder="4100002")
        DecoderState.objects.create(
            pk=1, connected=True, last_message_at=timezone.now(), clock_offset_us=3_600 * S,
            clock_synced_at=timezone.now(),
        )

    def test_start_score_end(self):
        race = Race.objects.create(name="Heat", target_laps=2, min_lap_seconds=1)
        self.client.post(reverse("race_start", args=[race.pk]))
        race.refresh_from_db()
        expected = time.time_ns() // 1000 + 3_600 * S
        self.assertLess(abs(race.start_us - expected), S)

        for i, seconds in enumerate([10, 35, 61], 1):
            Passing.objects.create(passing_number=i, transponder="4100002", time_us=race.start_us + seconds * S)
        Passing.objects.create(passing_number=9, transponder="111", time_us=race.start_us + 12 * S)

        data = self.client.get(reverse("race_live", args=[race.pk])).json()
        self.assertTrue(data["flag"] is False)  # the flag time (35 s) is still in the future
        top = data["standings"][0]
        self.assertEqual((top["name"], top["laps"], top["total_ms"], top["best_ms"], top["finished"]),
                         ("Alice", 2, 35_000, 10_000, True))
        unknown = [c for c in data["crossings"] if c["kind"] == "unknown"]
        self.assertEqual(unknown[0]["assign_url"], reverse("competitor_new") + "?transponder=111")

        self.client.post(reverse("race_end", args=[race.pk]))
        self.assertEqual(self.client.get(reverse("race_live", args=[race.pk])).json()["state"], "finished")

    def test_stopped_hint_dns_and_dnf_on_the_board(self):
        Competitor.objects.create(name="Bob", number="3", transponder="8000001")
        Competitor.objects.create(name="Carl", number="4", transponder="8000002")  # never comes out
        race = Race.objects.create(name="Heat", mode="time", duration_minutes=1, min_lap_seconds=10)
        self.client.post(reverse("race_start", args=[race.pk]))
        Race.objects.filter(pk=race.pk).update(start_us=F("start_us") - 120 * S)  # started 2 minutes ago
        race.refresh_from_db()
        crossings = [("4100002", s) for s in (12, 24, 36, 48, 60, 72)] + [("8000001", 12), ("8000001", 15)]
        for i, (transponder, seconds) in enumerate(crossings, 1):  # Bob: one lap, a crash near the line, then stopped
            Passing.objects.create(passing_number=i, transponder=transponder, time_us=race.start_us + seconds * S)
        rows = {r["name"]: r for r in self.client.get(reverse("race_live", args=[race.pk])).json()["standings"]}
        # Over 5 minimum laps (50 s) since his last crossing: "stopped?"; the ignored crossing does not count.
        self.assertEqual({n: (r["stalled"], r["status"]) for n, r in rows.items()},
                         {"Alice": (False, ""), "Bob": (True, ""), "Carl": (True, "")})
        self.client.post(reverse("race_end", args=[race.pk]))
        rows = {r["name"]: r for r in self.client.get(reverse("race_live", args=[race.pk])).json()["standings"]}
        self.assertEqual({n: (r["stalled"], r["status"]) for n, r in rows.items()},
                         {"Alice": (False, ""), "Bob": (False, "DNF"), "Carl": (False, "DNS")})
        sheet = self.client.get(reverse("race_results", args=[race.pk]))
        self.assertContains(sheet, '<span class="pill">DNF</span>')
        self.assertContains(sheet, '<td class="pos">DNS</td>')

    def test_start_refused_without_clock(self):
        DecoderState.objects.filter(pk=1).update(clock_synced_at=None)
        race = Race.objects.create(name="Heat")
        self.client.post(reverse("race_start", args=[race.pk]))
        race.refresh_from_db()
        self.assertIsNone(race.start_us)

    def test_scheduled_start_counts_down_and_ignores_warm_up(self):
        race = Race.objects.create(name="Final", target_laps=5, min_lap_seconds=1)
        self.client.post(reverse("race_start", args=[race.pk]), {"in_minutes": "5"})
        race.refresh_from_db()
        self.assertEqual(race.state, "scheduled")
        expected = time.time_ns() // 1000 + 3_600 * S + 300 * S  # decoder clock in 5 minutes
        self.assertLess(abs(race.start_us - expected), S)

        Passing.objects.create(passing_number=1, transponder="4100002", time_us=race.start_us - 20 * S)  # warm-up lap
        Passing.objects.create(passing_number=2, transponder="4100002", time_us=race.start_us + 30 * S)
        data = self.client.get(reverse("race_live", args=[race.pk])).json()
        self.assertEqual(data["state"], "scheduled")
        self.assertAlmostEqual(data["elapsed_ms"], -300_000, delta=1_000)  # the page counts down from this
        self.assertEqual(data["start_time"], timezone.localtime(race.started_at).strftime("%H:%M:%S"))
        self.assertEqual(data["standings"][0]["laps"], 1)  # only the crossing after the start

    def test_schedule_at_time_of_day(self):
        race = Race.objects.create(name="Final")
        at = (timezone.localtime() + timedelta(minutes=2)).replace(microsecond=0)
        self.client.post(reverse("race_start", args=[race.pk]), {"when": "at", "start_at": at.strftime("%H:%M:%S")})
        race.refresh_from_db()
        self.assertEqual(timezone.localtime(race.started_at), at)
        self.assertEqual(race.state, "scheduled")

    def test_schedule_rejects_past_or_unreadable_time(self):
        race = Race.objects.create(name="Final")
        past = (timezone.localtime() - timedelta(minutes=1)).strftime("%H:%M:%S")
        for start_at in (past, "half past two"):
            response = self.client.post(reverse("race_start", args=[race.pk]), {"when": "at", "start_at": start_at}, follow=True)
            race.refresh_from_db()
            self.assertIsNone(race.start_us)
            self.assertTrue(any(m.level_tag == "error" for m in response.context["messages"]))

    def test_background_schedule_answers_json(self):
        race = Race.objects.create(name="Final")
        url = reverse("race_start", args=[race.pk])
        past = (timezone.localtime() - timedelta(minutes=1)).strftime("%H:%M:%S")
        bad = self.client.post(url, {"when": "at", "start_at": past}, HTTP_ACCEPT="application/json")
        self.assertEqual((bad.status_code, bad.json()["error"]), (400, f"{past} has already passed."))
        ok = self.client.post(url, {"in_minutes": "5"}, HTTP_ACCEPT="application/json")
        self.assertEqual((ok.status_code, ok.json()), (200, {"error": None}))
        race.refresh_from_db()
        self.assertEqual(race.state, "scheduled")

    def test_race_from_qualifying_starts_in_qualifying_order(self):
        Competitor.objects.create(name="Gael", number="3", transponder="555")
        Competitor.objects.create(name="Tom", number="4", transponder="666")  # no lap in qualifying
        quali = Race.objects.create(name="Qualifying 1", mode=Race.QUALI, quali_laps=1, min_lap_seconds=2,
                                    start_us=START, end_us=START + 600 * S, started_at=timezone.now() - timedelta(minutes=20))
        for n, (tr, sec) in enumerate([("4100002", 5), ("555", 6), ("555", 24), ("4100002", 25)], 1):  # Gael 18 s, Alice 20 s
            Passing.objects.create(passing_number=n, transponder=tr, time_us=START + sec * S)

        initial = self.client.get(reverse("race_new") + f"?from={quali.pk}").context["form"].initial
        self.assertEqual((initial["qualifying"], initial["mode"]), (quali.pk, Race.LAPS))
        ids = list(Competitor.objects.values_list("pk", flat=True))
        self.client.post(reverse("race_new"), {
            "name": initial["name"], "mode": "laps", "target_laps": 5, "duration_minutes": 5, "quali_laps": 2,
            "competitors": ids, "qualifying": quali.pk,
        })
        race = Race.objects.get(qualifying=quali)

        live = self.client.get(reverse("race_live", args=[race.pk])).json()
        self.assertEqual(live["grid_source"], "Qualifying 1")
        self.assertEqual([(s["name"], s["grid"]) for s in live["standings"]], [("Gael", 1), ("Alice", 2), ("Tom", None)])
        # The qualifying page now links to that race instead of creating another one.
        self.assertContains(self.client.get(reverse("race_detail", args=[quali.pk])), reverse("race_detail", args=[race.pk]))

    def test_unassigned_transponder_listed_then_assigned(self):
        Passing.objects.create(passing_number=1, transponder="555", time_us=1)
        live = self.client.get(reverse("dashboard_live")).json()
        self.assertEqual([u["transponder"] for u in live["unknown"]], ["555"])
        self.client.post(reverse("competitor_new"), {"name": "Eve", "number": "", "transponder": "555"})
        live = self.client.get(reverse("dashboard_live")).json()
        self.assertEqual(live["unknown"], [])
        self.assertEqual(live["recent"][0]["name"], "Eve")

    def test_recent_passings_show_lap_time(self):
        for n, seconds in enumerate([0, 31.5, 60], 1):
            Passing.objects.create(passing_number=n, transponder="4100002", time_us=START + int(seconds * S))
        Passing.objects.create(passing_number=9, transponder="555", time_us=START + 40 * S)
        recent = self.client.get(reverse("dashboard_live")).json()["recent"]
        # Latest received first; each lap time is the gap to the same transponder's previous passing.
        self.assertEqual([(p["transponder"], p["lap_ms"]) for p in recent],
                         [("555", None), ("4100002", 28_500), ("4100002", 31_500), ("4100002", None)])


class TrainingTests(TestCase):
    def setUp(self):
        DecoderState.objects.create(pk=1, connected=True, last_message_at=timezone.now(), clock_offset_us=3_600 * S,
                                    clock_synced_at=timezone.now())
        Competitor.objects.create(name="Henrik", number="9", transponder="4100001")
        TrainingSession.objects.create()
        self.now = time.time_ns() // 1000 + 3_600 * S
        self.n = 0

    def passing(self, transponder, seconds_ago):
        self.n += 1
        Passing.objects.create(passing_number=self.n, transponder=transponder, time_us=self.now - int(seconds_ago * S))

    def live(self):
        return self.client.get(reverse("training_live")).json()

    def test_session_drivers_best_laps_breaks_and_fastest(self):
        for ago in (60, 40, 21):
            self.passing("4100001", ago)  # laps 20 s, 19 s
        for ago in (50, 32):
            self.passing("555", ago)  # lap 18 s: fastest
        for ago in (640, 620):
            self.passing("777", ago)  # 20 s lap, then on a break for 10 minutes

        data = self.live()
        self.assertEqual([d["name"] for d in data["drivers"]], ["TX 555", "Henrik", "TX 777"])
        unknown, henrik, resting = data["drivers"]
        self.assertTrue(unknown["is_fastest"])
        self.assertEqual((henrik["best_ms"], henrik["last_ms"], henrik["last_is_best"], henrik["laps"]), (19_000, 19_000, True, 2))
        self.assertTrue(henrik["on_track"])
        self.assertAlmostEqual(henrik["current_lap_ms"], 21_000, delta=1_000)
        self.assertEqual((resting["on_track"], resting["current_lap_ms"], resting["best_ms"]), (False, None, 20_000))
        first_fastest = data["fastest"]
        self.assertEqual((first_fastest["name"], first_fastest["lap_ms"]), ("TX 555", 18_000))
        self.assertEqual(data["passings"][-1],
                         {"id": f"4100001:{self.now - 21 * S}", "name": "Henrik", "kind": "lap", "lap_ms": 19_000})

        self.passing("4100001", 4)  # 17 s lap: new fastest lap -> new id, which the page announces
        data = self.live()
        self.assertEqual((data["fastest"]["name"], data["fastest"]["lap_ms"]), ("Henrik", 17_000))
        self.assertNotEqual(data["fastest"]["id"], first_fastest["id"])
        self.assertEqual([d["name"] for d in data["drivers"]], ["Henrik", "TX 555", "TX 777"])
        # Same id as the passing: the page announces a fastest lap once, not also as a normal lap.
        self.assertEqual(data["fastest"]["id"], data["passings"][-1]["id"])

    def test_break_after_five_minimum_laps(self):
        Track.objects.create(name="Club track", min_lap_seconds=10, current=True)  # a break: over 50 s without crossing
        for ago in (130, 118, 64):
            self.passing("4100001", ago)  # a 12 s lap, then 54 s: a break, not a lap
        self.passing("555", 45)
        henrik, other = sorted(self.live()["drivers"], key=lambda d: d["name"])
        self.assertEqual((henrik["laps"], henrik["best_ms"], henrik["on_track"], henrik["current_lap_ms"]), (1, 12_000, False, None))
        self.assertTrue(other["on_track"])  # 45 s since its crossing
        self.assertAlmostEqual(other["current_lap_ms"], 45_000, delta=1_000)
        self.passing("4100001", 2)  # back on track: 62 s since the last crossing, no lap either
        henrik = next(d for d in self.live()["drivers"] if d["name"] == "Henrik")
        self.assertEqual((henrik["laps"], henrik["on_track"]), (1, True))

    def test_new_session_resets_best_laps(self):
        for ago in (40, 20):
            self.passing("4100001", ago)
        self.client.post(reverse("training_new"))
        data = self.live()
        self.assertEqual((data["drivers"], data["fastest"]), ([], None))


class ClockAndResultsTests(TestCase):
    def test_copenhagen_time_and_24_hour_formats(self):

        from django.conf import settings
        from django.utils import formats

        from .views import parse_clock

        self.assertEqual(settings.TIME_ZONE, "Europe/Copenhagen")
        self.assertEqual(formats.time_format(dt_time(18, 30)), "18:30")
        self.assertEqual(formats.date_format(datetime(2026, 12, 13, 18, 30), "DATETIME_FORMAT"), "13 December 2026 18:30")
        for text, expected in [("18:30", dt_time(18, 30)), ("18.30", dt_time(18, 30)), ("1830", dt_time(18, 30)),
                               ("7:05", dt_time(7, 5)), (" 18:30:15 ", dt_time(18, 30, 15)), ("24:00", None), ("6pm", None)]:
            self.assertEqual(parse_clock(text), expected, text)
        # Typed like that on the race-day form too.
        drivers = [Competitor.objects.create(name=f"D{i}", transponder=str(i)) for i in range(2)]
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.client.post(reverse("event_new"), {
            "name": "Day", "date": tomorrow, "start_time": "9.30", "end_time": "1730", "changeover_minutes": 5, "lunch": "",
            "lunch_at": "12:00", "lunch_minutes": 45, "competitors": [d.pk for d in drivers], "max_per_race": 5,
            "quali_rounds": 1, "quali_minutes": 5, "quali_laps": 2, "counted_rounds": 0, "min_lap_seconds": 5,
            "final_rounds": 1, "final_counted_rounds": 0, "bump_drivers": 1, "final_mode": "laps", "final_laps": 5,
            "final_minutes": 5, "est_lap_seconds": 30})
        event = Event.objects.get()
        self.assertEqual((event.start_time, event.end_time), (dt_time(9, 30), dt_time(17, 30)))
        page = self.client.get(reverse("event_detail", args=[event.pk])).content.decode()
        self.assertNotRegex(page, r"\b[ap]\.?m\.?\b|\bAM\b|\bPM\b")
        self.assertNotIn('type="time"', page)

    def race_with_laps(self):
        DecoderState.objects.create(pk=1, connected=True, last_message_at=timezone.now(), clock_offset_us=0,
                                    clock_synced_at=timezone.now())
        ann = Competitor.objects.create(name="Ann", number="7", transponder="100")
        ben = Competitor.objects.create(name="Ben", number="9", transponder="200")
        race = Race.objects.create(name="Final", mode="quali", duration_minutes=5, quali_laps=2, min_lap_seconds=5,
                                   start_us=START, end_us=START + 400 * S, started_at=timezone.now(), ended_at=timezone.now())
        race.competitors.set([ann, ben])
        for n, (tr, sec) in enumerate([("100", 2), ("100", 32), ("100", 61), ("100", 92), ("100", 180),  # 30, 29, 31, 88 (pit)
                                       ("200", 3), ("200", 34), ("200", 66)], 1):  # 31, 32
            Passing.objects.create(passing_number=n, transponder=tr, time_us=START + sec * S)
        return race

    def test_result_sheet(self):
        race = self.race_with_laps()
        page = self.client.get(reverse("race_results", args=[race.pk]))
        self.assertEqual(page.status_code, 200)
        rows = page.context["rows"]
        self.assertEqual([(r["s"].entrant.name, r["quali"], r["used"], r["best"]) for r in rows],
                         [("Ann", "59.000", "L1 + L2", "29.000"), ("Ben", "1:03.000", "L1 + L2", "31.000")])
        self.assertEqual([n for n, _ in page.context["lap_table"]], [1, 2, 3, 4])
        self.assertEqual(page.context["lap_table"][1][1], [("29.000", True, True), ("32.000", False, True)])
        self.assertContains(page, "Fastest lap: <strong>29.000</strong> by Ann")
        self.assertTrue(self.client.get(reverse("race_results", args=[race.pk]) + "?print=1").context["auto_print"])
        self.assertIsNone(page.context["position_chart"])  # qualifying: no running order to chart
        Race.objects.filter(pk=race.pk).update(mode="laps", target_laps=4)
        page = self.client.get(reverse("race_results", args=[race.pk]))
        self.assertContains(page, "Positions lap by lap")
        self.assertEqual([line["positions"] for line in page.context["position_chart"]["lines"]],
                         [[(1, 1), (2, 1), (3, 1), (4, 1)], [(1, 2), (2, 2)]])  # no grid: from lap 1; Ben stopped after 2

    def test_position_chart_follows_overtakes_from_the_grid(self):
        from .views import position_chart
        ann, ben, cid = (Standing(Entrant(i, n, str(i), str(100 * i), grid)) for i, n, grid in
                         ((1, "Ann", 2), (2, "Ben", 1), (3, "Cid", 3)))
        ann.completions, ben.completions, cid.completions = [10, 30, 50], [11, 29, 49], [12, 33]  # Ben passes Ann on lap 2
        chart = position_chart([ann, ben, cid])
        self.assertEqual({line["name"]: line["positions"] for line in chart["lines"]}, {
            "Ann": [(0, 2), (1, 1), (2, 2), (3, 2)], "Ben": [(0, 1), (1, 2), (2, 1), (3, 1)], "Cid": [(0, 3), (1, 3), (2, 3)]})
        self.assertEqual([t["text"] for t in chart["x_ticks"]], ["Grid", 1, 2, 3])
        self.assertIsNone(position_chart([ann]))  # one driver: nothing to compare

    def test_driver_laps_and_curve(self):
        race = self.race_with_laps()
        page = self.client.get(reverse("race_driver", args=[race.pk, "100"]) + "?embed=1")
        self.assertEqual([(r["lap"], r["time"], r["delta"], r["best"], r["counted"]) for r in page.context["rows"]],
                         [(1, "30.000", "+1.000", False, True), (2, "29.000", "", True, True),
                          (3, "31.000", "+2.000", False, False), (4, "1:28.000", "+59.000", False, False)])
        chart = page.context["chart"]
        self.assertEqual(len(chart["points"].split()), 4)
        dots = chart["dots"]
        self.assertTrue(dots[3]["clipped"])  # the pit-stop lap does not flatten the curve
        self.assertEqual(dots[3]["y"], min(d["y"] for d in dots))  # drawn at the top edge
        self.assertGreater(dots[1]["y"], dots[2]["y"])  # the faster lap is drawn lower
        self.assertNotContains(page, "<nav")  # embedded in the race page dialog
        self.assertEqual(page["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(self.client.get(reverse("race_driver", args=[race.pk, "999"])).status_code, 404)
        self.assertContains(self.client.get(reverse("race_detail", args=[race.pk])), "Print results")


class SimulatorUiTests(TestCase):
    def test_start_stop_and_banner(self):
        self.client.post(reverse("simulation_control"),
                         {"action": "start", "drivers": 8, "lap_seconds": 15, "min_lap_seconds": 14, "deviation": 0.8})
        sim = Simulation.current()
        self.assertEqual((sim.running, sim.drivers, sim.lap_seconds, sim.min_lap_seconds, sim.deviation), (True, 8, 15, 14, 0.8))
        self.assertContains(self.client.get(reverse("training")),
                            "SIMULATION · 8 simulated drivers (laps 15 s ± 0.8 s, min 14 s)")
        self.client.post(reverse("simulation_control"), {"action": "stop"})
        self.assertFalse(Simulation.current().running)
        self.assertNotContains(self.client.get(reverse("training")), "SIMULATION ·")

    def test_simulated_drivers_become_competitors_for_races(self):
        Competitor.objects.create(name="Henrik", transponder="4100002")
        Competitor.objects.create(name="Already named", transponder="1002222")  # a sim transponder named by hand
        start = {"action": "start", "drivers": 3, "lap_seconds": 30, "min_lap_seconds": 28, "deviation": 1}
        self.client.post(reverse("simulation_control"), start)
        self.client.post(reverse("simulation_control"), start)  # starting again adds nobody twice
        sims = Competitor.objects.filter(simulated=True).order_by("transponder")
        self.assertEqual([(c.name, c.number, c.transponder) for c in sims],
                         [("Mads Kjærgaard", "S1", "1001111"), ("Tobias Bech", "S3", "1003333")])
        from .models import simulated_name
        self.assertEqual(simulated_name(21), "Sim driver 21")  # beyond the list of names
        self.assertEqual([(c.brand, c.country) for c in sims], [("associated", "dk"), ("associated", "dk")])
        # While simulating, a new race ticks the drivers of the simulation; afterwards the real ones.
        ticked = self.client.get(reverse("race_new")).context["form"].initial["competitors"]
        self.assertEqual(sorted(c.name for c in ticked), ["Already named", "Mads Kjærgaard", "Tobias Bech"])
        self.client.post(reverse("simulation_control"), {"action": "stop"})
        ticked = self.client.get(reverse("race_new")).context["form"].initial["competitors"]
        self.assertEqual(sorted(c.name for c in ticked), ["Already named", "Henrik"])

    def test_stop_a_driver_and_real_drivers_in_the_simulation(self):
        Competitor.objects.create(name="Henrik", transponder="4100002")
        Competitor.objects.create(name="Anna", transponder="7040001")
        Competitor.objects.create(name="No number", transponder="ABC")  # the simulated decoder sends numbers only
        start = {"action": "start", "drivers": 3, "lap_seconds": 30, "min_lap_seconds": 28, "deviation": 1, "with_real": "on"}
        self.client.post(reverse("simulation_control"), start)
        sim = Simulation.current()
        self.assertEqual(sim.transponders(), ["7040001", "4100002", "1001111"])  # real ones first, by name
        self.assertContains(self.client.get(reverse("training")), "SIMULATION · 3 drivers (2 real, 1 simulated)")
        ticked = self.client.get(reverse("race_new")).context["form"].initial["competitors"]
        self.assertEqual(sorted(c.name for c in ticked), ["Anna", "Henrik", "Mads Kjærgaard"])
        bots = self.client.get(reverse("dashboard")).context["bots"]
        self.assertEqual([(b["name"], b["real"]) for b in bots], [("Anna", True), ("Henrik", True), ("Mads Kjærgaard", False)])
        self.client.post(reverse("simulation_bot"), {"transponder": "4100002", "action": "stop"})
        self.client.post(reverse("simulation_bot"), {"transponder": "9999999", "action": "stop"})  # not in the simulation
        self.assertEqual(Simulation.current().stopped, ["4100002"])
        self.assertContains(self.client.get(reverse("dashboard")), "▶ Drive on")
        self.client.post(reverse("simulation_bot"), {"transponder": "4100002", "action": "resume"})
        self.assertEqual(Simulation.current().stopped, [])

    def test_stopped_simulated_driver_does_not_cross(self):
        import asyncio

        from p3decoder.simulator import Simulator

        async def scenario():
            sim = Simulator(drivers=2, lap_seconds=0.2, min_lap_seconds=0.15, deviation=0.01, seed=1)
            seen = []
            sim.emit_passing = seen.append
            sim.stopped = {sim.transponders[0]}
            await sim.start("127.0.0.1", 0)
            await asyncio.sleep(0.9)
            stopped_phase = list(seen)
            sim.stopped = set()  # drives on
            await asyncio.sleep(0.6)
            await sim.stop()
            return sim.transponders, stopped_phase, seen

        (first, second), stopped_phase, seen = asyncio.run(scenario())
        self.assertNotIn(first, stopped_phase)
        self.assertGreaterEqual(stopped_phase.count(second), 2)
        self.assertIn(first, seen[len(stopped_phase):])

    def test_invalid_settings_do_not_start(self):
        response = self.client.post(reverse("simulation_control"), {
            "action": "start", "drivers": 0, "lap_seconds": 30, "min_lap_seconds": 28, "deviation": 1}, follow=True)
        self.assertFalse(Simulation.current().running)
        self.assertEqual([m.level_tag for m in response.context["messages"]], ["error"])
        response = self.client.post(reverse("simulation_control"), {
            "action": "start", "drivers": 5, "lap_seconds": 15, "min_lap_seconds": 16, "deviation": 1}, follow=True)
        self.assertFalse(Simulation.current().running)
        self.assertIn("Minimum lap (s): Must not be above the average lap.", str(list(response.context["messages"])[0]))

    def test_cleanup_deletes_only_simulated_data(self):
        henrik = Competitor.objects.create(name="Henrik", transponder="4100002")
        sim = Competitor.objects.create(name="Mads Kjærgaard", transponder="1001111", simulated=True)
        race = Race.objects.create(name="Test race")
        race.competitors.set([henrik, sim])
        Passing.objects.create(passing_number=1, transponder="4100002", time_us=1)
        for n in range(2, 5):
            Passing.objects.create(passing_number=n, transponder="1001111", time_us=n, simulated=True)
        live = self.client.get(reverse("dashboard_live")).json()
        self.assertEqual(live["simulation"]["passings"], 3)
        self.assertEqual(sum(p["simulated"] for p in live["recent"]), 3)
        self.client.post(reverse("simulation_cleanup"))
        self.assertEqual(list(Passing.objects.values_list("transponder", "simulated")), [("4100002", False)])
        self.assertEqual(list(race.competitors.all()), [henrik])
        self.assertEqual(list(Competitor.objects.all()), [henrik])


class CollectorSimulationTests(TransactionTestCase):
    def test_collector_switches_to_simulator_and_back(self):
        import asyncio

        from asgiref.sync import sync_to_async

        from .management.commands.collect import Command

        Passing.objects.create(decoder_id=272417, passing_number=40, transponder="4100002", time_us=1)
        Simulation.objects.create(pk=1, running=True, drivers=3, lap_seconds=0.5, min_lap_seconds=0.4, deviation=0.05)
        command = Command()
        command.stdout = io.StringIO()
        states = {}

        async def scenario():
            collector = asyncio.create_task(command.collect("127.0.0.1", 9))  # nothing listens on port 9
            await asyncio.sleep(2.5)
            states["simulating"] = await sync_to_async(lambda: DecoderState.current().host)()
            await sync_to_async(Simulation.objects.filter(pk=1).update)(running=False)
            await asyncio.sleep(1.5)
            states["after"] = await sync_to_async(lambda: DecoderState.current().host)()
            collector.cancel()

        asyncio.run(scenario())
        self.assertEqual((states["simulating"], states["after"]), ("simulator", "127.0.0.1"))
        simulated = Passing.objects.filter(simulated=True)
        self.assertGreater(simulated.count(), 5)
        self.assertEqual(set(simulated.values_list("transponder", flat=True)), {"1001111", "1002222", "1003333"})
        self.assertEqual(Passing.objects.filter(simulated=False).count(), 1)  # the real one, untouched
        # Back on the real decoder it resumes from the last real passing, not a simulated one.
        self.assertEqual([p.passing_number for p in Command.last_stored_passings()], [40])
        self.assertIn("resuming after stored passing #40", command.stdout.getvalue())


class DecoderFinderTests(TestCase):
    def test_search_lists_decoders(self):
        from unittest import mock

        DecoderState.objects.create(pk=1, host="192.168.1.100")
        found = [{"host": "192.168.1.100", "description": "RC4 Decoder", "version": "4.5", "decoder_id": 0x42821},
                 {"host": "192.168.1.57", "description": "", "version": "", "decoder_id": None}]

        async def fake_find(port, log):
            log("Interface enp3s0: 192.168.1.101/24")
            return found

        with mock.patch("race.views.find_decoders", fake_find):
            result = self.client.post(reverse("decoder_search")).json()
        self.assertEqual(result["found"], [
            {"host": "192.168.1.100", "name": "RC4 Decoder 4.5", "decoder_id": "00042821", "current": True},
            {"host": "192.168.1.57", "name": "device on the timing port", "decoder_id": "", "current": False},
        ])
        self.assertEqual(result["log"], ["Interface enp3s0: 192.168.1.101/24"])

    def test_connect_sets_and_clears_the_address(self):
        self.client.post(reverse("decoder_connect"), {"host": "192.168.1.57", "source": "search"}, follow=True)
        config = DecoderConfig.current()
        self.assertEqual((config.host, config.changed_by), ("192.168.1.57", DecoderConfig.SEARCH))
        self.assertIn("network search at", self.client.get(reverse("dashboard_live")).json()["address"]["how"])
        response = self.client.post(reverse("decoder_connect"), {"host": "not an address!"}, follow=True)
        self.assertEqual([m.level_tag for m in response.context["messages"]], ["error"])
        self.assertEqual(DecoderConfig.current().host, "192.168.1.57")
        self.client.post(reverse("decoder_connect"), {"host": ""})
        self.assertEqual(DecoderConfig.current().host, "")


class CollectorFindsMovedDecoderTests(TransactionTestCase):
    def test_switches_to_the_only_decoder_found(self):
        import asyncio
        from unittest import mock

        from asgiref.sync import sync_to_async

        from p3decoder.discover import identify
        from p3decoder.simulator import Simulator

        from .management.commands import collect

        command = collect.Command()
        command.stdout = io.StringIO()
        seen = {}

        async def fake_find(port, log=None):  # the network search finds the decoder at its new address
            return [await identify("127.0.0.1", port)]

        async def scenario():
            sim = Simulator(drivers=2, lap_seconds=1, min_lap_seconds=0.8, deviation=0.1)
            port = await sim.start("127.0.0.1", 0)
            collector = asyncio.create_task(command.collect("127.0.0.2", port))  # old address: nobody answers there
            await asyncio.sleep(2.5)
            seen["state"] = await sync_to_async(lambda: (DecoderState.current().host, DecoderState.current().connected))()
            seen["config"] = await sync_to_async(lambda: (DecoderConfig.current().host, DecoderConfig.current().changed_by))()
            collector.cancel()
            await sim.stop()

        with mock.patch.object(collect, "find_decoders", fake_find), mock.patch.object(collect, "AUTO_SEARCH_AFTER_FAILURES", 1):
            asyncio.run(scenario())
        self.assertEqual(seen["config"], ("127.0.0.1", DecoderConfig.AUTO))
        self.assertEqual(seen["state"], ("127.0.0.1", True))
        self.assertIn("found one at 127.0.0.1, switching to it", command.stdout.getvalue())


class SoundTests(TestCase):
    def test_clips_are_served_without_leading_silence(self):
        import array
        import io
        import wave

        for name in ["start-horn", "finish-bell", *(f"count-{n}" for n in range(1, 11))]:
            response = self.client.get(reverse("sound_file", args=[name]))
            self.assertEqual((response.status_code, response["Content-Type"]), (200, "audio/wav"), name)
            with wave.open(io.BytesIO(b"".join(response.streaming_content))) as clip:
                samples = array.array("h", clip.readframes(clip.getnframes()))
            peak = max(abs(s) for s in samples)
            self.assertGreater(abs(samples[0]) + abs(samples[1]), 0.005 * peak, name)  # sound from the first frame
        self.assertEqual(self.client.get(reverse("sound_file", args=["nope"])).status_code, 404)

    def test_trim_cuts_silence_on_both_ends(self):
        import array

        from .management.commands.make_sounds import trim

        stereo = array.array("h", [0, 0, 1, -1, 0, 0, 900, -800, 1000, 50, 0, 0, 2, 0, 0, 0])
        trimmed, lead = trim(stereo, 2)
        self.assertEqual((list(trimmed), lead), ([900, -800, 1000, 50], 3))


class RaceDayTests(TestCase):
    def setUp(self):
        DecoderState.objects.create(pk=1, connected=True, last_message_at=timezone.now(), clock_offset_us=0,
                                    clock_synced_at=timezone.now())

    tomorrow = timezone.localdate() + timedelta(days=1)

    def drivers(self, n):
        return [Competitor.objects.create(name=f"Driver {i}", number=str(i), transponder=str(1000 + i)) for i in range(1, n + 1)]

    def test_new_race_day_defaults_and_start_after_now(self):
        initial = self.client.get(reverse("event_new")).context["form"].initial
        start = timezone.make_aware(datetime.combine(initial["date"], initial["start_time"]))
        end = timezone.make_aware(datetime.combine(initial["date"], initial["end_time"]))
        self.assertGreater(start, timezone.now())
        self.assertLessEqual(start - timezone.now(), timedelta(minutes=5))
        self.assertEqual((start.minute % 5, start.second), (0, 0))
        self.assertEqual(end - start, min(timedelta(hours=8), start.replace(hour=23, minute=55) - start))
        self.assertTrue(initial["start_time"] < initial["lunch_at"] < initial["end_time"])
        defaults = Event()
        self.assertEqual((defaults.quali_rounds, defaults.counted_rounds, defaults.final_rounds, defaults.final_counted_rounds),
                         (3, 2, 5, 3))
        # A first race in the past is refused when the day gets planned.
        earlier = timezone.localtime() - timedelta(minutes=10)
        response = self.plan_form(self.drivers(4), date=earlier.date().isoformat(), start_time=earlier.strftime("%H:%M"),
                                  end_time="23:59", lunch="")
        self.assertIn("Must be after the current time", str(response.context["form"].errors["start_time"]))
        self.assertFalse(Event.objects.exists())

    def test_split_is_balanced(self):
        self.assertEqual([len(g) for g in split(list(range(23)), 10)], [8, 8, 7])
        self.assertEqual([len(g) for g in split(list(range(10)), 10)], [10])
        self.assertEqual(split([], 10), [])

    def test_fit_schedule_five_minute_marks_lunch_and_end(self):
        at = lambda h, m: timezone.make_aware(datetime(2026, 12, 13, h, m))  # noqa: E731
        minutes = lambda *ms: [timedelta(minutes=m) for m in ms]  # noqa: E731
        hm = lambda result: ([timezone.localtime(s).strftime("%H:%M") for s in result[0]],  # noqa: E731
                             timezone.localtime(result[1]).strftime("%H:%M"))
        five = timedelta(minutes=5)
        # Spare time spread evenly up to the desired end.
        self.assertEqual(hm(fit_schedule(minutes(6, 6, 6, 5), at(10, 0), at(11, 30), five, None)),
                         (["10:00", "10:25", "10:50", "11:15"], "11:20"))
        # No race during lunch (12:00-12:45).
        self.assertEqual(hm(fit_schedule(minutes(20, 20, 20), at(11, 30), at(13, 30), five, (at(12, 0), at(12, 45)))),
                         (["11:30", "12:45", "13:10"], "13:30"))
        # Does not fit: as tight as possible, from the next 5-minute mark.
        self.assertEqual(hm(fit_schedule(minutes(20, 20, 20, 20), at(10, 3), at(11, 0), five, None)),
                         (["10:05", "10:30", "10:55", "11:20"], "11:40"))

    def plan_form(self, drivers, **overrides):
        data = {
            "name": "Club day", "date": self.tomorrow.isoformat(), "start_time": "10:00", "end_time": "14:00",
            "changeover_minutes": 5,
            "lunch": "on", "lunch_at": "12:00", "lunch_minutes": 45,
            "competitors": [d.pk for d in drivers], "max_per_race": 5, "quali_rounds": 2, "quali_minutes": 5,
            "quali_laps": 2, "counted_rounds": 0, "min_lap_seconds": 5, "final_rounds": 2, "final_counted_rounds": 1,
            "bump_drivers": 1,
            "final_mode": "laps", "final_laps": 10, "final_minutes": 5, "est_lap_seconds": 30,
        }
        return self.client.post(reverse("event_new"), data | overrides, follow=True)

    def test_plan_from_form_heats_finals_and_schedule(self):
        response = self.plan_form(self.drivers(12))
        event = Event.objects.get()
        races = list(event.races.order_by("sequence"))
        self.assertEqual([r.name for r in races], [
            "Q1 · Heat 1", "Q1 · Heat 2", "Q1 · Heat 3", "Q2 · Heat 1", "Q2 · Heat 2", "Q2 · Heat 3",
            "C1", "B1", "A1", "C2", "B2", "A2",
        ])
        self.assertEqual([r.competitors.count() for r in races[:3]], [4, 4, 4])
        self.assertEqual(races[-1].participants().count(), 0)  # finals are filled from the ranking later
        lunch = (timezone.make_aware(datetime.combine(self.tomorrow, datetime.min.time().replace(hour=12))),
                 timezone.make_aware(datetime.combine(self.tomorrow, datetime.min.time().replace(hour=12, minute=45))))
        ends = []
        for race in races:
            start, end = race.scheduled_at, race.scheduled_at + timedelta(minutes=race_minutes(race, 30))
            self.assertEqual((timezone.localtime(start).minute % 5, start.second), (0, 0))
            self.assertFalse(start < lunch[1] and end > lunch[0], race.name)
            if ends:
                self.assertGreaterEqual(start, ends[-1] + timedelta(minutes=5))
            ends.append(end)
        last_end = timezone.localtime(ends[-1])
        # Packed tight the day would end 13:20; spread on the 5-minute grid it ends 13:35, within 14:00.
        self.assertEqual(last_end.strftime("%H:%M"), "13:35")
        self.assertEqual([m.level_tag for m in response.context["messages"]], ["success"])

    def test_qualifying_open_to_all(self):
        self.plan_form(self.drivers(12), quali_open="on")
        event = Event.objects.get()
        races = list(event.races.order_by("sequence"))
        self.assertEqual([r.name for r in races], ["Qualifying 1", "Qualifying 2", "C1", "B1", "A1", "C2", "B2", "A2"])
        self.assertEqual([r.competitors.count() for r in races[:2]], [12, 12])  # every driver, max 5 per race or not
        self.assertContains(self.client.get(reverse("event_detail", args=[event.pk])), "qualifying rounds open to all")

    def test_compact_day(self):
        response = self.plan_form(self.drivers(12), compact="on", end_time="10:30")  # the finish time is ignored
        races = list(Event.objects.get().races.order_by("sequence"))
        # Heats of 6 min (5 + a finish lap), finals of 5 min (10 laps of 30 s), 5 min apart, on whole minutes;
        # the last final before lunch would run into it (11:56-12:01): it waits for the end of lunch.
        self.assertEqual([timezone.localtime(r.scheduled_at).strftime("%H:%M") for r in races],
                         ["10:00", "10:11", "10:22", "10:33", "10:44", "10:55", "11:06", "11:16", "11:26", "11:36", "11:46",
                          "12:45"])
        self.assertEqual([m.level_tag for m in response.context["messages"]], ["success"])
        self.assertContains(self.client.get(reverse("event_detail", args=[races[0].event_id])), "compact day")

    def test_plan_that_does_not_fit_warns(self):
        response = self.plan_form(self.drivers(12), end_time="10:30", lunch="")
        message = [str(m) for m in response.context["messages"]][0]
        self.assertIn("min after 10:30", message)

    def test_rc_points_dnf_and_dns(self):
        # The 14-driver example: 10 finishers, 2 DNF (one did more laps), 2 DNS.
        drivers = [Entrant(i, f"D{i:02}", str(i), str(i)) for i in range(1, 15)]
        standings = [Standing(e, laps=[30, 30], quali_us=60 + i) for i, e in enumerate(drivers[:10])]
        standings += [Standing(drivers[10], laps=[40]), Standing(drivers[11], laps=[35, 35])]  # DNFs
        standings += [Standing(drivers[12]), Standing(drivers[13])]  # DNS
        ranking = low_point_ranking(drivers, {1: standings}, places=qualifying_places)
        points = {r.entrant.name: (r.rounds[1].points, r.rounds[1].note) for r in ranking}
        self.assertEqual([points[f"D{i:02}"][0] for i in range(1, 11)], [0, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        self.assertEqual((points["D12"], points["D11"]), ((11, "DNF"), (12, "DNF")))  # more laps first
        self.assertEqual((points["D13"], points["D14"]), ((14, "DNS"), (14, "DNS")))
        # DNFs on the same number of laps: lower average lap time first.
        same = [Standing(drivers[0], laps=[41]), Standing(drivers[1], laps=[39])]
        self.assertEqual([r.entrant.name for r in low_point_ranking(drivers[:2], {1: same})], ["D02", "D01"])

    def test_best_rounds_and_average_lap_tie_break(self):
        a, b, c = (Entrant(i, n, str(i), str(i)) for i, n in enumerate(["Ann", "Ben", "Cid"], 1))

        def heat(*rows):
            return [Standing(e, laps=list(laps), quali_us=sum(laps)) for e, laps in rows]

        rounds = {
            1: heat((a, [30, 30]), (b, [31, 31]), (c, [32, 32])),  # Ann 0, Ben 2, Cid 3
            2: heat((c, [29, 29]), (b, [30, 31]), (a, [33, 33])),  # Cid 0, Ben 2, Ann 3
            3: heat((b, [29, 30]), (a, [31, 31]), (c, [33, 33])),  # Ben 0, Ann 2, Cid 3
        }
        all_rounds = low_point_ranking([a, b, c], rounds, places=qualifying_places)
        self.assertEqual([(r.entrant.name, r.total) for r in all_rounds], [("Ben", 4), ("Ann", 5), ("Cid", 6)])
        # Best 2 of 3: Ann 0+2, Ben 0+2, Cid 0+3; Ben's average lap (30.33) beats Ann's (31.33).
        best2 = low_point_ranking([a, b, c], rounds, counted_rounds=2, places=qualifying_places)
        self.assertEqual([(r.entrant.name, r.total) for r in best2], [("Ben", 2), ("Ann", 2), ("Cid", 3)])

    def test_final_rounds_with_dns(self):
        a, b, c = (Entrant(i, n, str(i), str(i)) for i, n in enumerate(["Ann", "Ben", "Cid"], 1))
        leg1 = [Standing(b, laps=[30] * 10), Standing(a, laps=[31] * 10), Standing(c, laps=[32] * 9)]
        leg2 = [Standing(a, laps=[30] * 10), Standing(c, laps=[31] * 10), Standing(b)]  # Ben did not start
        ranked = low_point_ranking([a, b, c], {1: leg1, 2: leg2}, counted_rounds=1, places=race_places)
        # Best round: Ben 0 (leg 1), Ann 0 (leg 2), Cid 2; Ben's average lap 30.0 beats Ann's 30.5.
        self.assertEqual([(r.entrant.name, r.total) for r in ranked], [("Ben", 0), ("Ann", 0), ("Cid", 2)])
        self.assertEqual(ranked[0].rounds[2], RoundPlace(None, 3, "DNS"))  # worst value: drivers in the final

    def test_finals_from_ranking_and_delay(self):
        drivers = self.drivers(4)
        event = Event.objects.create(name="Day", max_per_race=2, quali_rounds=1, final_rounds=2, final_laps=5, lunch=False,
                                     counted_rounds=1, final_counted_rounds=2)
        event.competitors.set(drivers)
        plan_event(event)
        heat1, heat2, final_b, final_a, final_b2, final_a2 = event.races.order_by("sequence")
        # Heat 1: drivers 1, 2; heat 2: drivers 3, 4. Qualifying times (2 laps): 4 < 1 < 3 < 2.
        times = {"1001": 9, "1002": 12, "1003": 10, "1004": 8}
        n = 0
        for heat in (heat1, heat2):
            heat.start_us, heat.end_us, heat.started_at = START, START + 300 * S, timezone.now() - timedelta(minutes=10)
            heat.save()
            for c in heat.competitors.all():
                for lap in range(3):  # out lap start, then 2 laps
                    n += 1
                    Passing.objects.create(passing_number=n, transponder=c.transponder, time_us=START + S + lap * times[c.transponder] * S)

        # The ranking shows each round's qualifying result (sum of the best 2 laps) and each driver's best one.
        ranking = {row[0].entrant.number: row for row in self.client.get(reverse("event_detail", args=[event.pk])).context["ranking"]}
        self.assertEqual([(ranking[n][1][0][1], ranking[n][4]) for n in "4132"],
                         [("16.000", "16.000"), ("18.000", "18.000"), ("20.000", "20.000"), ("24.000", "24.000")])

        # Changing the qualifying rule afterwards re-scores the heats already run: best lap only now.
        from django.forms.models import model_to_dict

        data = {k: v for k, v in model_to_dict(event).items() if v is not None} | {"quali_laps": 1, "lunch": ""}
        data["competitors"] = [c.pk for c in data["competitors"]]
        self.client.post(reverse("event_edit", args=[event.pk]), data)
        self.assertEqual(set(event.races.filter(stage=Race.QUALI_STAGE).values_list("quali_laps", flat=True)), {1})
        page = self.client.get(reverse("event_detail", args=[event.pk]))
        ranking = {row[0].entrant.number: row for row in page.context["ranking"]}
        self.assertEqual([(ranking[n][1][0][1], ranking[n][4]) for n in "4132"],
                         [("8.000", "8.000"), ("9.000", "9.000"), ("10.000", "10.000"), ("12.000", "12.000")])
        self.assertContains(page, "Best 1 lap<")
        self.client.post(reverse("event_edit", args=[event.pk]), data | {"quali_laps": 2})

        self.client.post(reverse("event_finals", args=[event.pk]))
        final_a.refresh_from_db()
        final_b.refresh_from_db()
        self.assertEqual([Competitor.objects.get(pk=i).number for i in final_a.grid_order], ["4", "1"])
        self.assertEqual([Competitor.objects.get(pk=i).number for i in final_b.grid_order], ["3", "2"])
        final_a2.refresh_from_db()
        self.assertEqual(final_a2.grid_order, final_a.grid_order)  # same drivers in every round of a final
        live = self.client.get(reverse("race_live", args=[final_a.pk])).json()
        self.assertEqual(live["grid_source"], "the qualifying ranking")
        self.assertEqual([(s["number"], s["grid"]) for s in live["standings"]], [("4", 1), ("1", 2)])

        planned_heat, planned_b = heat1.scheduled_at, final_b.scheduled_at
        self.client.post(reverse("event_delay", args=[event.pk]), {"minutes": ["10", ""]})
        heat1.refresh_from_db()
        final_b.refresh_from_db()
        self.assertEqual(final_b.scheduled_at - planned_b, timedelta(minutes=10))
        self.assertEqual(heat1.scheduled_at, planned_heat)  # already run: unchanged

    def test_no_shows_left_out_and_empty_final_cancelled(self):
        # 6 drivers, at most 3 per race: 2 heats, finals B and A over 2 rounds (B1, A1, B2, A2). Only 3 show up.
        drivers = self.drivers(6)
        event = Event.objects.create(name="Day", max_per_race=3, quali_rounds=1, final_rounds=2, final_laps=5, lunch=False,
                                     est_lap_seconds=30, changeover_minutes=5)
        event.competitors.set(drivers)
        plan_event(event)
        heat1, heat2, final_b, final_a, final_b2, final_a2 = event.races.order_by("sequence")
        slot_b1 = final_b.scheduled_at
        times = {"1001": 9, "1004": 8, "1005": 10}  # drivers 2, 3 and 6 never cross the line
        n = 0
        for heat in (heat1, heat2):
            heat.start_us, heat.end_us, heat.started_at = START, START + 300 * S, timezone.now() - timedelta(minutes=10)
            heat.save()
            for c in heat.competitors.filter(transponder__in=times):
                for lap in range(3):
                    n += 1
                    Passing.objects.create(passing_number=n, transponder=c.transponder, time_us=START + S + lap * times[c.transponder] * S)
        page = self.client.get(reverse("event_detail", args=[event.pk]))
        self.assertEqual({row[0].entrant.number: row[2] for row in page.context["ranking"]},
                         {"4": "Final A", "1": "Final A", "5": "Final A", "2": "no lap", "3": "no lap", "6": "no lap"})

        response = self.client.post(reverse("event_finals", args=[event.pk]), follow=True)
        self.assertIn("Finals assigned: A: 3 drivers. Cancelled for lack of drivers: B1, B2; the races after them moved up.",
                      [str(m) for m in response.context["messages"]])
        self.assertFalse(Race.objects.filter(pk__in=[final_b.pk, final_b2.pk]).exists())
        final_a.refresh_from_db()
        final_a2.refresh_from_db()
        self.assertEqual([Competitor.objects.get(pk=i).number for i in final_a.grid_order], ["4", "1", "5"])
        self.assertEqual(final_a2.grid_order, final_a.grid_order)
        # A1 takes B1's slot; A2 follows after A1's 3 minutes (5 laps of 30 s) and the 5-minute changeover.
        self.assertEqual((final_a.scheduled_at, final_a2.scheduled_at), (slot_b1, slot_b1 + timedelta(minutes=10)))

        # Nobody with a lap: nothing is assigned.
        Passing.objects.all().delete()
        response = self.client.post(reverse("event_finals", args=[event.pk]), follow=True)
        self.assertIn("No driver has a lap in qualifying yet: the finals were not assigned.",
                      [str(m) for m in response.context["messages"]])

    def test_driver_added_by_hand_joins_the_following_rounds(self):
        drivers = self.drivers(7)
        event = Event.objects.create(name="Day", max_per_race=3, quali_rounds=1, final_rounds=2, final_laps=5, lunch=False)
        event.competitors.set(drivers[:6])
        plan_event(event)
        finals = {r.name: r for r in event.races.filter(stage=Race.FINAL_STAGE)}
        one, two, three, four, five, six, seven = (d.pk for d in drivers)
        assign_finals(event, [one, two, three, four, five, six])  # A: 1, 2, 3   B: 4, 5, 6
        # Before A1: driver 4 moves up from B, and driver 7 (not on the day, or without a lap) is let in.
        from django.forms.models import model_to_dict

        a1 = finals["A1"]
        data = {k: v for k, v in model_to_dict(a1).items() if v is not None and k != "competitors"}
        response = self.client.post(reverse("race_edit", args=[a1.pk]), data | {"competitors": [one, two, three, four, seven]},
                                    follow=True)
        self.assertEqual([str(m) for m in response.context["messages"]],
                         ["Added to the following race too: A2.", "Taken out of B1, B2 (one heat or final per round)."])
        for name in finals:
            finals[name].refresh_from_db()
        self.assertEqual(finals["A1"].grid_order, [one, two, three, four, seven])
        self.assertEqual(finals["A2"].grid_order, [one, two, three, four, seven])  # at the back of the grid
        self.assertEqual(set(finals["A2"].competitors.values_list("pk", flat=True)), {one, two, three, four, seven})
        self.assertEqual((finals["B1"].grid_order, set(finals["B2"].competitors.values_list("pk", flat=True))),
                         ([five, six], {five, six}))
        self.assertTrue(event.competitors.filter(pk=seven).exists())  # in the race day's results

    def test_new_race_day_ticks_drivers_seen_in_the_past_hour(self):
        seen, earlier, never = self.drivers(3)
        Passing.objects.create(transponder=seen.transponder, time_us=START, received_at=timezone.now() - timedelta(minutes=50))
        Passing.objects.create(transponder=earlier.transponder, time_us=START, received_at=timezone.now() - timedelta(minutes=70))
        form = self.client.get(reverse("event_new")).context["form"]
        self.assertEqual(list(form.initial["competitors"]), [seen])

    def test_drivers_added_before_the_first_race(self):
        one, two, three, four = self.drivers(4)
        start = timezone.localtime() + timedelta(hours=1)
        event = Event.objects.create(name="Day", date=start.date(), start_time=start.replace(second=0, microsecond=0).time(),
                                     end_time=dt_time(23, 55), max_per_race=2, quali_rounds=1, final_rounds=1, lunch=False)
        event.competitors.set([one, two])
        plan_event(event)
        Passing.objects.create(transponder="9999", time_us=START)  # unknown, seen lately: offered for a new driver
        page = self.client.get(reverse("event_detail", args=[event.pk]))
        self.assertEqual(page.context["unknown_seen"], ["9999"])
        response = self.client.post(reverse("event_add_drivers", args=[event.pk]),
                                    {"drivers": [three.pk], "new-name": "Newbie", "new-number": "9", "new-transponder": "9999"},
                                    follow=True)
        self.assertIn("Added: Driver 3, Newbie.", [str(m) for m in response.context["messages"]])
        self.assertEqual(event.competitors.count(), 4)
        heats = event.races.filter(stage=Race.QUALI_STAGE)
        self.assertEqual((heats.count(), sum(h.competitors.count() for h in heats)), (2, 4))  # re-planned: 2 heats of 2
        # A transponder already taken: nothing at all is added.
        response = self.client.post(reverse("event_add_drivers", args=[event.pk]),
                                    {"drivers": [four.pk], "new-name": "Copy", "new-transponder": "9999"}, follow=True)
        self.assertEqual(event.competitors.count(), 4)
        self.assertTrue(any("Nothing added" in str(m) for m in response.context["messages"]))
        # Once a race has started: drivers go in per race instead.
        heats.filter(sequence=0).update(start_us=START, started_at=timezone.now())
        response = self.client.post(reverse("event_add_drivers", args=[event.pk]), {"drivers": [four.pk]}, follow=True)
        self.assertEqual(event.competitors.count(), 4)
        self.assertFalse(response.context["can_add"])

    def test_bump_function(self):
        # The next grid comes from the results: A's last starts B at the front, the others of A in their finishing
        # order, B's winner at the back of A.
        self.assertEqual(bump({"A": [2, 1, 3], "B": [6, 4, 5]}, 1), {"A": [2, 1, 6], "B": [3, 4, 5]})
        # Two each way, in finishing order.
        self.assertEqual(bump({"A": [3, 2, 1], "B": [5, 6, 4]}, 2), {"A": [3, 5, 6], "B": [2, 1, 4]})
        # Three finals: the middle final sends its winner up and its last down, and receives from both sides.
        self.assertEqual(bump({"A": [1, 2], "B": [4, 3], "C": [6, 5]}, 1), {"A": [1, 4], "B": [2, 6], "C": [3, 5]})
        # Too small to move 2 each way: as many as possible, the fields keep their size; 0: finishing order only.
        self.assertEqual(bump({"A": [1, 2, 3], "B": [4]}, 2), {"A": [1, 2, 4], "B": [3]})
        self.assertEqual(bump({"A": [2, 1, 3], "B": [6, 4, 5]}, 0), {"A": [2, 1, 3], "B": [6, 4, 5]})

    def test_next_final_round_grid_is_the_previous_result(self):
        # One final over 2 rounds (no bump up / down): round 2 starts in round 1's finishing order, not qualifying's.
        drivers = self.drivers(3)
        event = Event.objects.create(name="Day", max_per_race=4, quali_rounds=1, final_rounds=2, final_laps=2, lunch=False)
        event.competitors.set(drivers)
        plan_event(event)
        first, second = event.races.filter(stage=Race.FINAL_STAGE).order_by("round_number")
        one, two, three = drivers
        assign_finals(event, [one.pk, two.pk, three.pk])
        first.refresh_from_db()
        first.start_us, first.started_at = START, timezone.now()
        first.save()
        DecoderState.objects.filter(pk=1).update(clock_offset_us=START + 100 * S - time.time_ns() // 1000)
        for lap in (1, 2):
            for i, d in enumerate([three, one, two]):
                Passing.objects.create(transponder=d.transponder, time_us=START + lap * 30 * S + i * S)
        self.client.post(reverse("race_end", args=[first.pk]))
        second.refresh_from_db()
        self.assertEqual(second.grid_order, [three.pk, one.pk, two.pk])

    def test_bump_after_each_final_round(self):
        drivers = self.drivers(4)
        event = Event.objects.create(name="Day", max_per_race=2, quali_rounds=1, final_rounds=3, final_laps=2, lunch=False)
        event.competitors.set(drivers)
        plan_event(event)
        finals = {(r.round_number, r.group): r for r in event.races.filter(stage=Race.FINAL_STAGE)}
        one, two, three, four = drivers
        ids = lambda *ds: [d.pk for d in ds]  # noqa: E731
        assign_finals(event, ids(one, two, three, four))  # A: 1, 2   B: 3, 4
        n = 0

        def run(race, order):  # finishing order; the first crosses first on every lap
            nonlocal n
            race.refresh_from_db()
            race.start_us, race.started_at = START + race.round_number * 1000 * S, timezone.now()
            race.save()
            # Decoder clock 100 s after this start, so End closes the race there and each race keeps its own passings.
            DecoderState.objects.filter(pk=1).update(clock_offset_us=race.start_us + 100 * S - time.time_ns() // 1000)
            for lap in range(1, 3):
                for i, d in enumerate(order):
                    n += 1
                    Passing.objects.create(passing_number=n, transponder=d.transponder,
                                           time_us=race.start_us + lap * 30 * S + i * S)
            return self.client.post(reverse("race_end", args=[race.pk]), follow=True)

        run(finals[1, "B"], [four, three])
        self.assertEqual(finals[2, "A"].competitors.count(), 2)  # A of round 1 not run yet: nothing moves
        self.assertEqual(set(finals[2, "A"].competitors.all()), {one, two})
        response = run(finals[1, "A"], [one, two])
        self.assertIn("Bump up / down for final round 2: Driver 4 up to Final A; Driver 2 down to Final B.",
                      [str(m) for m in response.context["messages"]])
        for key, grid in {(2, "A"): ids(one, four), (2, "B"): ids(two, three), (3, "A"): ids(one, four)}.items():
            finals[key].refresh_from_db()
            self.assertEqual(finals[key].grid_order, grid, key)
            self.assertEqual(set(finals[key].competitors.values_list("pk", flat=True)), set(grid), key)
        page = self.client.get(reverse("event_detail", args=[event.pk]))
        self.assertContains(page, '<strong class="bump" title="bumped up after the previous round">↑</strong>#4 Driver 4')

        # Round 2: Driver 2 wins B and goes back up, Driver 4 is last in A and goes back down.
        run(finals[2, "B"], [two, three])
        run(finals[2, "A"], [one, four])
        finals[3, "A"].refresh_from_db()
        self.assertEqual(finals[3, "A"].grid_order, ids(one, two))
        run(finals[3, "B"], [four, three])
        response = run(finals[3, "A"], [two, one])  # last round: nothing left to fill
        self.assertFalse([m for m in response.context["messages"] if "Bump" in str(m)])
        # Classified in the final of the last round. Each round is a ladder (A, then B), so Driver 4's round in A
        # beats Driver 3's in B: Driver 4 0+0+0, Driver 3 2+2+2. In A: Driver 1 0+0+2, Driver 2 2+2+0.
        results = dict(final_results(event, DecoderState.current()))
        self.assertEqual([(r.entrant.name, r.total) for r in results["Final A"]], [("Driver 1", 2), ("Driver 2", 4)])
        self.assertEqual([(r.entrant.name, r.total) for r in results["Final B"]], [("Driver 4", 0), ("Driver 3", 6)])
        # With bump up / down the race-day page shows one table: a round is a ladder over both finals, so with
        # 2 drivers in Final A the winner of Final B is 3rd and scores 3 points.
        # Driver 1: 0+0+2, Driver 2: 2+3+0, Driver 4: 3+2+3, Driver 3: 4+4+4; grouped by the final of the last round.
        page = self.client.get(reverse("event_detail", args=[event.pk]))
        combined = page.context["combined_finals"]
        self.assertEqual([(letter, row.position, row.entrant.name, row.total) for letter, row, _, _ in combined],
                         [("A", 1, "Driver 1", 2), ("A", 2, "Driver 2", 5), ("B", 3, "Driver 4", 8), ("B", 4, "Driver 3", 12)])
        self.assertEqual(combined[2][1].rounds[1].rank, 3)  # Final B winner in round 1: 3rd of the ladder
        # Each round says which race it was driven in: Driver 4 went B1, A2 (bumped up), B3 (bumped down again).
        self.assertEqual([drove.name for _, drove in combined[2][2]], ["B1", "A2", "B3"])
        self.assertEqual(page.context["final_results"], [])
        self.assertContains(page, 'class="final-band final-B group-start"')

    def test_counted_rounds_at_most_the_rounds(self):
        drivers = self.drivers(2)
        form = {"name": "Day", "date": self.tomorrow, "start_time": "10:00", "end_time": "17:00", "lunch_at": "12:00",
                "lunch_minutes": 45, "competitors": [d.pk for d in drivers], "max_per_race": 10, "changeover_minutes": 5,
                "quali_rounds": 2, "quali_minutes": 5, "quali_laps": 2, "counted_rounds": 3, "final_rounds": 3,
                "final_counted_rounds": 4, "bump_drivers": 1, "final_mode": "laps", "final_laps": 10, "final_minutes": 5,
                "est_lap_seconds": 30}
        response = self.client.post(reverse("event_new"), form)
        self.assertEqual(set(response.context["form"].errors), {"counted_rounds", "final_counted_rounds"})
        self.assertFalse(Event.objects.exists())
        self.assertContains(self.client.get(reverse("event_new")), 'id_final_counted_rounds')  # the live check is on the form
        self.client.post(reverse("event_new"), form | {"counted_rounds": 2, "final_counted_rounds": 0})
        self.assertEqual(Event.objects.get().counted_rounds, 2)

    def test_edit_schedule_times(self):
        drivers = self.drivers(2)
        event = Event.objects.create(name="Day", date=datetime(2026, 12, 13).date(), quali_rounds=2, final_rounds=1)
        event.competitors.set(drivers)
        plan_event(event)
        q1, q2, final = event.races.order_by("sequence")
        q1.start_us, q1.started_at = START, timezone.now()
        q1.save()
        planned_q1 = q1.scheduled_at
        url = reverse("event_schedule", args=[event.pk])
        self.client.post(url, {f"time_{q1.pk}": "09:00", f"time_{q2.pk}": "14:35", f"time_{final.pk}": "15:10",
                               "lunch_at": "12:30"}, follow=True)
        for race in (q1, q2, final):
            race.refresh_from_db()
        event.refresh_from_db()
        self.assertEqual(q1.scheduled_at, planned_q1)  # started: not editable
        self.assertEqual([timezone.localtime(r.scheduled_at).strftime("%H:%M") for r in (q2, final)], ["14:35", "15:10"])
        self.assertEqual(event.lunch_at.strftime("%H:%M"), "12:30")
        response = self.client.post(url, {f"time_{q2.pk}": "half past"}, follow=True)
        q2.refresh_from_db()
        self.assertEqual(timezone.localtime(q2.scheduled_at).strftime("%H:%M"), "14:35")
        self.assertEqual([m.level_tag for m in response.context["messages"]], ["error"])


class RaceDayAutoRunTests(TestCase):
    """A race day running by itself (race.autorun) and the monitor following it."""

    def setUp(self):
        DecoderState.objects.create(pk=1, connected=True, last_message_at=timezone.now(), clock_offset_us=0,
                                    clock_synced_at=timezone.now())  # decoder time = PC time in µs
        self.drivers = [Competitor.objects.create(name=f"Driver {i}", number=str(i), transponder=str(2000 + i))
                        for i in (1, 2)]
        self.event = Event.objects.create(name="Club day", lunch=False)

    def race(self, n, planned_in_min, stage=Race.QUALI_STAGE, drivers=True, **kw):
        race = Race.objects.create(**{
            "name": f"Q1 · Heat {n}", "event": self.event, "stage": stage, "round_number": 1, "group": str(n),
            "sequence": n, "mode": "time", "duration_minutes": 1, "min_lap_seconds": 1,
            "scheduled_at": timezone.now() + timedelta(minutes=planned_in_min), **kw})
        if drivers:
            race.competitors.set(self.drivers)
        return race

    @staticmethod
    def now_us():
        return time.time_ns() // 1000

    def started(self, race, seconds_ago, ended_seconds_ago=None):
        race.start_us = self.now_us() - seconds_ago * S
        race.started_at = timezone.now() - timedelta(seconds=seconds_ago)
        if ended_seconds_ago is not None:
            race.end_us = self.now_us() - ended_seconds_ago * S
            race.ended_at = timezone.now() - timedelta(seconds=ended_seconds_ago)
        race.save()
        return race

    def laps(self, race, transponder, *seconds):
        for t in seconds:
            Passing.objects.create(transponder=transponder, time_us=race.start_us + t * S)

    def test_next_start_set_10_to_5_minutes_ahead(self):
        self.started(self.race(1, -20), 300, ended_seconds_ago=200)
        second = self.race(2, 11)
        self.assertEqual(tick(), [])  # 11 minutes before its planned time: not yet
        second.scheduled_at = timezone.now() + timedelta(minutes=9)
        second.save()
        self.assertEqual(tick(), [f"Club day: Q1 · Heat 2 starts at {timezone.localtime(second.scheduled_at):%H:%M}"])
        second.refresh_from_db()
        self.assertEqual((second.state, second.started_at), ("scheduled", second.scheduled_at))
        self.assertAlmostEqual(second.start_us, self.now_us() + 9 * 60 * S, delta=2 * S)
        self.assertEqual(tick(), [])  # set once

    def test_races_run_out_of_planned_order(self):
        # Heat 3 (planned later) was run early: the next start is still the earliest planned race not run, heat 2.
        self.started(self.race(1, -30), 900, ended_seconds_ago=800)
        second = self.race(2, 4)
        third = self.started(self.race(3, 30), 300, ended_seconds_ago=100)
        done = tick()
        second.refresh_from_db()
        self.assertEqual(done, [f"Club day: Q1 · Heat 2 starts at {timezone.localtime(second.started_at):%H:%M}"])
        self.assertEqual(second.state, "scheduled")
        # The monitor, after the results of heat 3, shows heat 2's countdown.
        third.ended_at = timezone.now() - timedelta(minutes=2)
        third.save()
        self.assertEqual(self.monitor()["id"], second.pk)

    def test_previous_race_finished_late_start_still_announced_5_minutes_ahead(self):
        self.started(self.race(1, -20), 300, ended_seconds_ago=5)
        second = self.race(2, -1)  # planned a minute ago
        tick()
        second.refresh_from_db()
        lead = second.started_at - timezone.now()
        self.assertTrue(timedelta(minutes=5) - timedelta(seconds=2) <= lead <= timedelta(minutes=6), lead)
        self.assertEqual((second.started_at.second, second.started_at.microsecond), (0, 0))

    def test_first_race_of_the_day_starts_by_itself(self):
        first = self.race(1, 12)
        self.race(2, 30)
        self.assertEqual(tick(), [])  # more than 10 minutes before its planned time
        first.scheduled_at = timezone.now() + timedelta(minutes=8)
        first.save()
        self.assertEqual(tick(), [f"Club day: Q1 · Heat 1 starts at {timezone.localtime(first.scheduled_at):%H:%M}"])

    def test_cancelled_start_holds_the_day_until_started_by_hand_or_delayed(self):
        first, second = self.race(1, 7), self.race(2, 30)
        tick()
        first.refresh_from_db()
        self.assertEqual(first.state, "scheduled")
        page = self.client.post(reverse("race_reset", args=[first.pk]), follow=True)
        self.assertIn("Start cancelled. The race day waits for this race", str(list(page.context["messages"])[0]))
        self.assertContains(page, "Automatic start cancelled")
        self.assertEqual(tick(), [])  # held: neither this race nor a later one starts
        planned = Race.objects.get(pk=first.pk).scheduled_at
        self.client.post(reverse("event_delay", args=[self.event.pk]), {"minutes": "2"})
        first.refresh_from_db()
        self.assertEqual((first.auto_held, first.scheduled_at), (False, planned + timedelta(minutes=2)))
        self.assertEqual(tick(), [f"Club day: Q1 · Heat 1 starts at {timezone.localtime(first.scheduled_at):%H:%M}"])
        # Delaying again moves the start already set (not reached yet) with the rest of the day.
        self.client.post(reverse("event_delay", args=[self.event.pk]), {"minutes": "5"})
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.state, first.scheduled_at), ("ready", planned + timedelta(minutes=7)))
        self.assertEqual(timezone.localtime(second.scheduled_at).strftime("%H:%M"),
                         timezone.localtime(timezone.now() + timedelta(minutes=37)).strftime("%H:%M"))
        # Cancel again, then start by hand: released.
        tick()
        self.client.post(reverse("race_reset", args=[first.pk]))
        self.client.post(reverse("race_start", args=[first.pk]))
        first.refresh_from_db()
        self.assertEqual((first.auto_held, first.state), (False, "running"))

    def test_waits_while_a_race_is_on_or_the_day_is_paused(self):
        first, second = self.race(1, -1), self.race(2, 3)
        self.started(first, 10)  # on track, the flag (1 minute) not out
        self.assertEqual(tick(), [])
        second.refresh_from_db()
        self.assertIsNone(second.start_us)
        first.end_us, first.ended_at = self.now_us(), timezone.now()
        first.save()
        Event.objects.filter(pk=self.event.pk).update(auto_start=False)
        self.assertEqual(tick(), [])  # paused
        Event.objects.filter(pk=self.event.pk).update(auto_start=True, date=timezone.localdate() - timedelta(days=1))
        self.assertEqual(tick(), [])  # not today's race day
        Event.objects.filter(pk=self.event.pk).update(date=timezone.localdate())
        DecoderState.objects.filter(pk=1).update(clock_synced_at=None)
        self.assertEqual(tick(), [])  # no decoder clock: no start can be set
        DecoderState.objects.filter(pk=1).update(clock_synced_at=timezone.now())
        self.assertEqual(len(tick()), 1)

    def test_finals_assigned_by_themselves_after_qualifying(self):
        self.event.competitors.set(self.drivers)
        one, two = self.drivers
        heat = self.started(self.race(1, -20, duration_minutes=10), 300)  # still on track
        self.laps(heat, two.transponder, 20, 40)
        self.laps(heat, one.transponder, 22, 50)
        final = self.race(2, 7, stage=Race.FINAL_STAGE, drivers=False, group="A")
        self.assertEqual(tick(), [])  # qualifying not over: the final waits
        Race.objects.filter(pk=heat.pk).update(end_us=heat.start_us + 100 * S, ended_at=timezone.now())
        self.assertEqual(tick(), ["Club day: finals assigned from the qualifying ranking (A: 2)",
                                  f"Club day: Q1 · Heat 2 starts at {timezone.localtime(final.scheduled_at):%H:%M}"])
        final.refresh_from_db()
        self.assertEqual((final.grid_order, final.state), ([two.pk, one.pk], "scheduled"))  # grid in qualifying order
        self.assertEqual(tick(), [])  # assigned once

    def test_no_show_left_out_and_empty_final_cancelled_by_itself(self):
        Event.objects.filter(pk=self.event.pk).update(max_per_race=1)
        self.event.refresh_from_db()
        self.event.competitors.set(self.drivers)
        one, two = self.drivers
        heat = self.started(self.race(1, -20), 300, ended_seconds_ago=100)
        self.laps(heat, two.transponder, 20, 40)  # driver 1 never went out
        final_b = self.race(2, -1, stage=Race.FINAL_STAGE, drivers=False, group="B", name="B1")
        final_a = self.race(3, 40, stage=Race.FINAL_STAGE, drivers=False, group="A", name="A1")
        done = tick()
        final_a.refresh_from_db()
        self.assertFalse(Race.objects.filter(pk=final_b.pk).exists())
        self.assertEqual(final_a.grid_order, [two.pk])
        self.assertEqual(final_a.scheduled_at, ceil5(final_b.scheduled_at))  # moved up into B1's slot
        self.assertEqual(done, ["Club day: finals assigned from the qualifying ranking (A: 1); cancelled for lack of "
                                "drivers: B1", f"Club day: A1 starts at {timezone.localtime(final_a.started_at):%H:%M}"])

    def test_final_without_drivers_waits(self):
        self.started(self.race(1, -20), 300, ended_seconds_ago=200)
        final = self.race(2, 5, stage=Race.FINAL_STAGE, drivers=False)
        self.assertEqual(tick(), [])
        final.competitors.set(self.drivers)
        tick()
        final.refresh_from_db()
        self.assertEqual(final.state, "scheduled")

    def test_race_ends_when_everyone_has_finished_and_next_start_is_set(self):
        one, two = (d.transponder for d in self.drivers)
        first = self.started(self.race(1, -2), 90)  # 1-minute race: flag out 30 s ago
        second = self.race(2, 7)
        self.laps(first, one, 20, 40, 65)  # finished after the flag
        self.laps(first, two, 25, 50)  # still out on their last lap
        self.assertEqual(tick(), [])
        self.laps(first, two, 70)
        self.assertEqual(tick(), ["Club day: Q1 · Heat 1 ended",
                                  f"Club day: Q1 · Heat 2 starts at {timezone.localtime(second.scheduled_at):%H:%M}"])
        first.refresh_from_db()
        self.assertEqual(first.state, "finished")

    def test_driver_who_stopped_gets_one_minute_after_the_flag(self):
        one, two = (d.transponder for d in self.drivers)
        for n, mode in enumerate(["time", "quali"], 1):  # a race and a qualifying heat alike
            heat = self.started(self.race(n, -4, mode=mode, quali_laps=1), 110)  # 1 minute: flag out 50 s ago
            self.laps(heat, one, 20, 40, 65)
            self.laps(heat, two, 25)  # left with a technical problem
            self.assertEqual(tick(), [], mode)
            self.started(heat, 125)  # flag out 65 s ago
            self.assertEqual(tick(), [f"Club day: Q1 · Heat {n} ended"], mode)
        # A driver who never went out holds nothing up.
        heat = self.started(self.race(3, -4), 70)  # flag out 10 s ago
        self.laps(heat, one, 20, 40, 65)
        self.assertEqual(tick(), ["Club day: Q1 · Heat 3 ended"])

    def test_single_race_ends_by_itself(self):
        one, two = (d.transponder for d in self.drivers)
        single = Race.objects.create(name="Club race", mode="time", duration_minutes=1, min_lap_seconds=1)
        single.competitors.set(self.drivers)
        self.started(single, 110)  # flag out 50 s ago
        self.laps(single, one, 20, 40, 65)
        self.laps(single, two, 25)  # left with a technical problem
        self.assertEqual(tick(), [])
        self.started(single, 125)  # flag out 65 s ago
        self.assertEqual(tick(), ["Club race ended"])
        single.refresh_from_db()
        self.assertEqual(single.state, "finished")
        self.assertEqual(tick(), [])

    def monitor(self):
        """What the one monitor page shows: a race, or None for training."""
        return self.client.get(reverse("monitor_now")).json()["race"]

    def test_monitor_shows_the_race_of_the_moment(self):
        first = self.started(self.race(1, -10), 60)  # on track
        second = self.race(2, 5)
        self.assertEqual(self.monitor()["id"], first.pk)
        self.started(first, 300, ended_seconds_ago=20)
        second.started_at, second.start_us = timezone.now() + timedelta(minutes=15), self.now_us() + 900 * S
        second.save()
        self.assertEqual(self.monitor()["id"], first.pk)  # results of the race that just ended stay up for a minute
        self.started(first, 300, ended_seconds_ago=70)
        self.assertEqual(self.monitor()["id"], first.pk)  # on a race day: until the next race is 10 minutes away
        self.assertTrue(self.client.get(reverse("monitor_now")).json()["race"]["reload_ok"])  # held: a reload may come
        Event.objects.filter(pk=self.event.pk).update(closed_at=timezone.now())
        self.assertEqual(self.monitor()["id"], second.pk)  # outside an open race day: the next start's countdown
        self.assertFalse(self.client.get(reverse("monitor_now")).json()["race"]["reload_ok"])
        Event.objects.filter(pk=self.event.pk).update(closed_at=None)
        # A race starting within 10 minutes goes before the results: start set, or planned on the race day.
        self.started(first, 300, ended_seconds_ago=20)
        second.started_at, second.start_us = timezone.now() + timedelta(minutes=8), self.now_us() + 480 * S
        second.save()
        self.assertEqual(self.monitor()["id"], second.pk)
        Race.objects.filter(pk=second.pk).update(start_us=None, started_at=None, scheduled_at=timezone.now() + timedelta(minutes=9))
        self.assertEqual(self.monitor()["id"], second.pk)
        Race.objects.filter(pk=second.pk).update(scheduled_at=timezone.now() + timedelta(minutes=12))
        self.assertEqual(self.monitor()["id"], first.pk)
        second.refresh_from_db()
        second.started_at, second.start_us = timezone.now() + timedelta(minutes=5), self.now_us() + 300 * S
        second.save()
        shown = self.monitor()
        self.assertEqual((shown["id"], shown["name"], shown["rule"], shown["live_url"], shown["scope"]),
                         (second.pk, "Q1 · Heat 2", "1 minute + finish lap", reverse("race_live", args=[second.pk]),
                          f"race-{second.pk}"))
        self.assertEqual(self.client.get(shown["live_url"]).json()["spoken_name"], "Qualifying round 1, heat 2")
        page = self.client.get(reverse("monitor"))
        self.assertContains(page, reverse("monitor_now"))
        self.assertNotContains(page, 'data-opt="countdown"')  # the start countdown is always on

    def test_monitor_keeps_the_last_race_between_race_day_races(self):
        first = self.started(self.race(1, -60), 3000, ended_seconds_ago=2700)  # ended 45 minutes ago
        second = self.race(2, 50)  # after lunch
        self.assertEqual(self.monitor()["id"], first.pk)  # not training, not the grid 30 minutes ahead
        Race.objects.filter(pk=second.pk).update(scheduled_at=timezone.now() + timedelta(minutes=20))
        self.assertEqual(self.monitor()["id"], first.pk)
        Race.objects.filter(pk=second.pk).update(scheduled_at=timezone.now() + timedelta(minutes=9))
        self.assertEqual(self.monitor()["id"], second.pk)  # its grid from 10 minutes before
        # The last race of the day: the day's ranking, as before.
        self.started(second, 200, ended_seconds_ago=90)
        now = self.client.get(reverse("monitor_now")).json()
        self.assertEqual((now["race"], now["day"]["id"]), (None, self.event.pk))

    def test_monitor_offers_the_finals_standings_after_a_final(self):
        one, two = self.drivers
        first = self.started(self.race(1, -10, stage=Race.FINAL_STAGE, group="A", name="Final 1"), 300)
        second = self.race(2, 30, stage=Race.FINAL_STAGE, group="A", round_number=2, name="Final 2")
        self.laps(first, one.transponder, 20, 40)
        self.laps(first, two.transponder, 25)
        self.assertIsNone(self.monitor()["standings_url"])  # on track: the race only
        Race.objects.filter(pk=first.pk).update(end_us=first.start_us + 100 * S, ended_at=timezone.now() - timedelta(minutes=5))
        shown = self.monitor()
        self.assertEqual((shown["id"], shown["standings_url"]), (first.pk, reverse("event_standings", args=[self.event.pk])))
        standings = self.client.get(shown["standings_url"]).json()
        self.assertEqual(standings["columns"], ["R1"])  # a column per final round run
        self.assertEqual([(r["position"], r["name"], r["points"], r["rounds"]) for r in standings["rows"]],
                         [(1, "Driver 1", 0, [{"points": 0, "place": 1, "note": "", "dropped": False}]),
                          (2, "Driver 2", 2, [{"points": 2, "place": 2, "note": "", "dropped": False}])])
        second.delete()  # a single final: its results only (then the day's ranking and podium)
        Race.objects.filter(pk=first.pk).update(ended_at=timezone.now() - timedelta(seconds=20))
        self.assertIsNone(self.monitor()["standings_url"])

    def test_monitor_shows_training_when_no_race_is_coming(self):
        self.assertIsNone(self.monitor())  # nothing at all
        final = self.race(1, 120, stage=Race.FINAL_STAGE, drivers=False)  # race day later today
        self.assertIsNone(self.monitor())
        final.scheduled_at = timezone.now() + timedelta(minutes=20)
        final.save()
        self.assertIsNone(self.monitor())  # no drivers assigned yet
        final.competitors.set(self.drivers)
        self.assertEqual(self.monitor()["id"], final.pk)  # its grid, 20 minutes before its planned start
        self.assertEqual(self.client.get(reverse("race_live", args=[final.pk])).json()["planned"],
                         timezone.localtime(final.scheduled_at).strftime("%H:%M"))
        # A race outside any race day shows once it is started; one left open for hours (End forgotten) no longer.
        Race.objects.filter(pk=final.pk).update(scheduled_at=timezone.now() + timedelta(hours=2))
        loose = Race.objects.create(name="Club race", mode="laps", target_laps=5)
        self.started(loose, 30)
        self.assertEqual(self.monitor()["id"], loose.pk)
        self.started(loose, 4 * 3600)
        self.assertIsNone(self.monitor())

    def test_monitor_shows_the_finished_day(self):
        one, two = self.drivers
        final = self.started(self.race(1, -10, stage=Race.FINAL_STAGE, group="A"), 300)
        self.laps(final, one.transponder, 20, 40)
        self.laps(final, two.transponder, 25)
        now = self.client.get(reverse("monitor_now")).json()
        self.assertEqual((now["race"]["id"], now["day"]), (final.pk, None))  # on track: the race
        Race.objects.filter(pk=final.pk).update(end_us=final.start_us + 100 * S, ended_at=timezone.now() - timedelta(seconds=90))
        day = self.client.get(reverse("monitor_now")).json()["day"]
        self.assertEqual((day["id"], day["name"], day["url"]), (self.event.pk, "Club day", reverse("event_standings", args=[self.event.pk])))
        rows = self.client.get(day["url"]).json()["rows"]
        self.assertEqual([(r["position"], r["name"], r["final"]) for r in rows], [(1, "Driver 1", ""), (2, "Driver 2", "")])
        self.assertEqual(day["screen"], "")  # automatic: ranking and podium in turn
        Race.objects.filter(pk=final.pk).update(ended_at=timezone.now() - timedelta(hours=3))
        self.assertIsNone(self.client.get(reverse("monitor_now")).json()["day"])  # later: training again

    def test_monitor_screen_forced_from_the_race_day_page(self):
        now = lambda: self.client.get(reverse("monitor_now")).json()  # noqa: E731
        url = reverse("event_monitor", args=[self.event.pk])
        self.started(self.race(1, -30), 300, ended_seconds_ago=20)  # its results, and a race to come
        coming = self.race(2, 40)
        self.assertContains(self.client.get(reverse("event_detail", args=[self.event.pk])), "🏆 Show podium")
        page = self.client.post(url, {"screen": "podium"}, follow=True)
        self.assertContains(page, "↺ Monitor automatic")
        self.assertEqual((now()["race"], now()["day"]["id"], now()["day"]["screen"]), (None, self.event.pk, "podium"))
        self.client.post(url, {"screen": "standings"})
        self.assertEqual(now()["day"]["screen"], "standings")
        self.started(coming, -120)  # counting down: the race goes first
        self.assertEqual((now()["race"]["id"], now()["day"]), (coming.pk, None))
        self.started(coming, 60)  # on track
        self.assertEqual(now()["race"]["id"], coming.pk)
        self.started(coming, 300, ended_seconds_ago=10)  # ended: the forced screen again
        self.assertEqual(now()["day"]["screen"], "standings")
        self.client.post(url, {"screen": ""})
        self.assertEqual((now()["race"]["id"], now()["day"]), (coming.pk, None))  # automatic: the race just ended
        self.client.post(url, {"screen": "nonsense"})
        self.assertEqual(Event.objects.get(pk=self.event.pk).monitor_screen, "")

    def test_monitor_theme_follows_the_race_day(self):
        theme = lambda: self.client.get(reverse("monitor_now")).json()["theme"]  # noqa: E731
        self.assertEqual(theme(), "")  # the day has no theme
        self.assertContains(self.client.get(reverse("event_edit", args=[self.event.pk])), 'value="winter"')
        Event.objects.filter(pk=self.event.pk).update(theme="winter")
        self.assertEqual(theme(), "winter")  # training on the race day, before its races
        final = self.started(self.race(1, -10, stage=Race.FINAL_STAGE, group="A"), 300)
        self.assertEqual((self.monitor()["id"], theme()), (final.pk, "winter"))  # its race
        Race.objects.filter(pk=final.pk).update(end_us=final.start_us + 100 * S, ended_at=timezone.now() - timedelta(hours=3))
        loose = self.started(Race.objects.create(name="Club race", mode="laps", target_laps=5), 30)
        self.assertEqual((self.monitor()["id"], theme()), (loose.pk, ""))  # a race outside the race day
        self.started(loose, 4 * 3600)  # left open for hours: training again, on the race day
        self.assertEqual(theme(), "winter")
        Event.objects.filter(pk=self.event.pk).update(closed_at=timezone.now())
        self.assertEqual(theme(), "")  # the day ended officially

    def test_ending_the_race_day_officially(self):
        now = lambda: self.client.get(reverse("monitor_now")).json()  # noqa: E731
        final = self.started(self.race(1, -20, stage=Race.FINAL_STAGE, group="A"), 300, ended_seconds_ago=120)
        self.assertEqual(now()["day"]["id"], self.event.pk)  # finished: ranking and podium
        heat = self.race(2, 7)  # a race left: the monitor shows it coming
        self.assertEqual(now()["race"]["id"], heat.pk)
        url = reverse("event_close", args=[self.event.pk])
        page = self.client.post(url, {"action": "end"}, follow=True)
        self.assertContains(page, "↺ Reopen")
        self.assertEqual((now()["race"], now()["day"]), (None, None))  # training
        self.assertEqual(tick(), [])  # no more automatic starts
        heat.refresh_from_db()
        self.assertIsNone(heat.start_us)
        page = self.client.post(url, {"action": "reopen"}, follow=True)
        self.assertContains(page, "🏁 End race day")
        self.assertEqual(len(tick()), 1)  # reopened: the day carries on
        Race.objects.filter(pk=heat.pk).update(start_us=None, started_at=None, scheduled_at=timezone.now() + timedelta(hours=2))
        self.assertEqual(now()["day"]["id"], final.event_id)

    def test_simulated_drivers_lined_up_in_grid_order_at_the_start(self):
        sim = [Competitor.objects.create(name=f"Sim {i}", number=f"S{i}", transponder=str(1000000 + 1111 * i), simulated=True)
               for i in (1, 2, 3)]
        final = self.race(1, 1, stage=Race.FINAL_STAGE, drivers=False)
        final.competitors.set([*sim, *self.drivers])
        final.grid_order = [sim[2].pk, self.drivers[0].pk, sim[0].pk, sim[1].pk]
        final.save()
        self.assertEqual(autorun.simulated_grids(), [])  # start not set
        final.start_us, final.started_at = self.now_us() + 2 * S, timezone.now() + timedelta(seconds=2)
        final.save()
        self.assertEqual(autorun.simulated_grids(),
                         [(final.pk, "Q1 · Heat 1", final.start_us, ["1003333", "1001111", "1002222"])])
        Race.objects.filter(pk=final.pk).update(started_at=timezone.now() + timedelta(seconds=20))
        self.assertEqual(autorun.simulated_grids(), [])  # not yet

    def test_countdown_names_finals_like_final_b2(self):
        final = self.race(1, 5, stage=Race.FINAL_STAGE, group="B")
        final.name, final.round_number = "B2", 2
        final.save()
        self.assertEqual(self.client.get(reverse("race_live", args=[final.pk])).json()["spoken_name"], "Final B2")

    def test_pause_and_resume(self):
        url = reverse("event_auto", args=[self.event.pk])
        self.client.post(url, {"on": "0"})
        self.event.refresh_from_db()
        self.assertFalse(self.event.auto_start)
        self.client.post(url, {"on": "1"})
        self.event.refresh_from_db()
        self.assertTrue(self.event.auto_start)


class BrandTests(TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        folder = tempfile.TemporaryDirectory()  # no logo files: the badges
        self.addCleanup(folder.cleanup)
        patcher = mock.patch("race.models.BRANDS_DIR", Path(folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_country_flag_on_competitor_and_boards(self):
        self.client.post(reverse("competitor_new"), {"name": "Ann", "transponder": "100", "country": "dk", "brand": ""})
        ann = Competitor.objects.get(name="Ann")
        self.assertEqual(ann.country, "dk")
        self.assertContains(self.client.get(reverse("competitor_new")), "United Kingdom")  # every country offered
        race = Race.objects.create(name="Heat", mode="laps", target_laps=3)
        race.competitors.set([ann, Competitor.objects.create(name="Ben", transponder="200")])
        rows = {r["name"]: r["country"] for r in self.client.get(reverse("race_live", args=[race.pk])).json()["standings"]}
        self.assertEqual((rows["Ann"]["name"], rows["Ben"]), ("Denmark", None))
        flag = self.client.get(rows["Ann"]["flag"])
        self.assertEqual((flag.status_code, flag["Content-Type"]), (200, "image/svg+xml"))
        self.assertEqual(self.client.get("/flags/xx.svg").status_code, 404)
        self.client.post(reverse("competitor_new"), {"name": "Cid", "transponder": "300", "country": "xx"})
        self.assertFalse(Competitor.objects.filter(name="Cid").exists())  # only the known countries

    def test_brand_on_competitor_and_boards(self):
        DecoderState.objects.create(pk=1, connected=True, last_message_at=timezone.now(), clock_offset_us=0,
                                    clock_synced_at=timezone.now())
        self.client.post(reverse("competitor_new"), {"name": "Ann", "number": "7", "transponder": "100", "brand": "xray"})
        ann = Competitor.objects.get(name="Ann")
        self.assertEqual(ann.brand, "xray")
        page = self.client.get(reverse("competitor_list"))
        self.assertContains(page, 'title="XRAY">XRAY</span>')
        self.assertContains(self.client.get(reverse("competitor_new")), "MUGEN")  # every brand offered as its logo
        race = Race.objects.create(name="Heat", mode="laps", target_laps=3)
        race.competitors.set([ann, Competitor.objects.create(name="Ben", transponder="200")])
        rows = {r["name"]: r["brand"] for r in self.client.get(reverse("race_live", args=[race.pk])).json()["standings"]}
        self.assertEqual((rows["Ann"]["short"], rows["Ann"]["logo"], rows["Ben"]), ("XRAY", None, None))
        response = self.client.post(reverse("competitor_new"), {"name": "Cid", "transponder": "300", "brand": "nonsense"})
        self.assertFalse(Competitor.objects.filter(name="Cid").exists())  # only the known brands
        self.assertEqual(response.status_code, 200)

    def test_logo_file_replaces_the_badge(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        with tempfile.TemporaryDirectory() as folder, mock.patch("race.models.BRANDS_DIR", Path(folder)):
            self.assertIsNone(Competitor(brand="tlr").brand_info["logo"])
            (Path(folder) / "tlr.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
            logo = Competitor(brand="tlr").brand_info["logo"]
            self.assertEqual(logo, reverse("brand_logo", args=["tlr"]))
            response = self.client.get(logo)
            self.assertEqual((response.status_code, response["Content-Type"]), (200, "image/svg+xml"))
        self.assertEqual(self.client.get(reverse("brand_logo", args=["xray"])).status_code, 404)


class TrackTests(TestCase):
    def setUp(self):
        DecoderState.objects.create(pk=1, connected=True, last_message_at=timezone.now(), clock_offset_us=0,
                                    clock_synced_at=timezone.now())

    def test_tracks_tab_and_current_track(self):
        default = Track.get_current()  # made by the migration
        self.assertEqual((default.name, default.min_lap_seconds), ("Track", 5))
        self.client.post(reverse("track_new"), {"name": "Indoor", "min_lap_seconds": "8"})
        indoor = Track.objects.get(name="Indoor")
        self.assertEqual(Track.get_current(), default)  # a new track is not used until chosen
        page = self.client.post(reverse("track_use", args=[indoor.pk]), follow=True)
        self.assertEqual(Track.get_current(), indoor)
        self.assertContains(page, "Indoor is the current track: minimum lap 8 s.")
        self.assertContains(page, "Current track")
        self.assertEqual(self.client.post(reverse("track_new"), {"name": "Bad", "min_lap_seconds": "0.5"}).status_code, 200)
        self.assertFalse(Track.objects.filter(name="Bad").exists())

    def test_monitor_typeface_is_served(self):
        import re

        fonts = set(re.findall(r"/fonts/[\w-]+\.woff2", self.client.get(reverse("monitor")).content.decode()))
        self.assertEqual(len(fonts), 4)  # upright and italic, latin and latin-ext
        for url in fonts:
            response = self.client.get(url)
            self.assertEqual((response.status_code, response["Content-Type"]), (200, "font/woff2"))
            response.close()
        self.assertEqual(self.client.get("/fonts/nope.woff2").status_code, 404)

    def test_track_logo_on_the_monitor(self):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        png = bytes.fromhex("89504e470d0a1a0a")  # enough for the file type
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            track = Track.get_current()
            self.assertIsNone(self.client.get(reverse("monitor_now")).json()["track"]["logo"])
            self.client.post(reverse("track_edit", args=[track.pk]), {
                "name": "Skanderborg", "min_lap_seconds": "27", "logo": SimpleUploadedFile("skanderborg.png", png, "image/png")})
            track.refresh_from_db()
            shown = self.client.get(reverse("monitor_now")).json()["track"]
            self.assertEqual((shown["name"], shown["logo"]), ("Skanderborg", track.logo_url))
            response = self.client.get(shown["logo"])
            self.assertEqual((response.status_code, response["Content-Type"], b"".join(response.streaming_content)),
                             (200, "image/png", png))
            self.assertContains(self.client.get(reverse("track_list")), track.logo_url)
            response = self.client.post(reverse("track_new"), {
                "name": "Bad", "min_lap_seconds": "10", "logo": SimpleUploadedFile("logo.exe", b"x")})
            self.assertFalse(Track.objects.filter(name="Bad").exists())  # images only

    def test_track_minimum_lap_applies_to_races_at_start_and_to_training(self):
        track = Track.get_current()
        track.min_lap_seconds = 15
        track.save()
        ann = Competitor.objects.create(name="Ann", transponder="100")
        race = Race.objects.create(name="Heat", mode="laps", target_laps=5)
        race.competitors.set([ann])
        self.assertContains(self.client.get(reverse("race_detail", args=[race.pk])), "min lap 15.0 s")
        self.client.post(reverse("race_start", args=[race.pk]))
        race.refresh_from_db()
        self.assertEqual(race.min_lap_seconds, 15)
        track.min_lap_seconds = 30
        track.save()  # a race already started keeps its minimum lap
        race.refresh_from_db()
        self.assertEqual(race.min_lap_seconds, 15)
        # Training: a 20 s gap is under the 30 s minimum, so a double read, not a lap.
        TrainingSession.objects.create(started_at=timezone.now() - timedelta(minutes=1))
        now = time.time_ns() // 1000
        for n, ago in enumerate([50, 30, 10]):
            Passing.objects.create(passing_number=100 + n, transponder="100", time_us=now - ago * S)
        rows = self.client.get(reverse("training_live")).json()["drivers"]
        self.assertEqual(rows[0]["laps"], 1)  # 50 s -> 10 s is one 40 s lap; 30 s was a double read
