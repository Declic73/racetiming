# Race timing for the MYLAPS RC4 decoder

Lap timing and race management for RC car racing. A collector reads passings from a MYLAPS RC4 decoder over
the network, stores them in SQLite, and a Django web app turns them into training lap times, races,
qualifying, and complete race days with RC points and finals. Pages refresh live every second and can speak
results through the browser.

Stack: Python 3.14, Django 6, SQLite, no other dependencies (espeak-ng and ffmpeg only to regenerate sounds).

## Architecture

```mermaid
flowchart LR
  D[RC4 decoder<br/>P3 over TCP 5403] -->|passings, status, time| C
  S[Simulator<br/>in-process] -.->|while switched on| C
  C[manage.py collect<br/>DecoderClient] -->|Passing, DecoderState| DB[(SQLite<br/>race.sqlite3)]
  W[Django web app<br/>runserver :8000] <--> DB
  W -->|Simulation row| DB
  B[Browsers: operator,<br/>monitor, training screens] -->|poll JSON every 1 s| W
```

Two processes started together by `./start.sh [decoder-ip]`: it runs migrations, then the collector in the
background, then the web server on `0.0.0.0:8000`. They share nothing but the database. The collector is the
only writer of passings and decoder state; the web app writes everything else. All race logic is computed
from stored passings on each request, so restarting either process loses nothing. `./stop.sh` (or Ctrl+C in the
`start.sh` terminal) stops both: it ends `start.sh`, the web server and the collector running from this folder only.

### Time base

Passing times are decoder-clock microseconds (`Passing.time_us`). The decoder clock does not match the PC
clock (at the track it runs about 1 h ahead), so the collector sends `GET_TIME` every 5 s and stores
`DecoderState.clock_offset_us` (decoder minus PC, from the request midpoint) and the round trip. A race
start converts "now" or a scheduled wall time to decoder time (`Race.start_us`) and all scoring compares
decoder times. Races refuse to start without a clock sync less than 60 s old.

## Packages

### `p3decoder/`: P3 protocol, usable without Django

| Module | Role |
|---|---|
| `protocol.py` | Frame format `SOR 0x8E … EOR 0x8F`, little-endian header (version, length, CRC, flags, TOR), TLV fields. Escaping of 0x8A–0x8F as `0x8D, byte+0x20`. CRC16 poly 0x1021, init 0xFFFF (decoder variant). `FrameReader` splits a byte stream; `decode_frame` yields a `Record` (passing, status, version, get-time, error…); request builders `version_request`, `get_time_request`, `resend_request`. |
| `client.py` | `DecoderClient.events()`: async generator of `Connected`, `Disconnected`, `Received`, `FrameError`, `ResendRequested`, `ClockSync`. Reconnects automatically (3 s), sets TCP keepalive, requests the version on connect, syncs the clock, and asks for **resend** of gaps in passing numbers. `resume_after()` makes it fetch passings missed while the program was stopped. Only reads: it never changes decoder settings. |
| `laps.py` | `PassingSequencer` (duplicate and gap detection per decoder; handles renumbering after a decoder restart), `LapTracker` for the CLI. |
| `discover.py` | Finds decoders on wired interfaces: broadcast ping, ARP neighbours, TCP probe of port 5403. `identify()` asks a found device for its VERSION (description, decoder id); `find_decoders()` does both. |
| `simulator.py` | A fake P3 decoder: N drivers on transponders 1001111, 1002222, … (`simulated_transponders`), lap times normal around the average (`deviation` = standard deviation) and drawn again below the minimum, status every 5 s, answers version/time/resend. `line_up()` makes drivers cross the line in grid order after a start. `start()`/`stop()` for in-process use, `serve()` for the CLI. |
| `cli.py` | `python -m p3decoder listen [ip] [--csv F] [--json] [--status] [--raw F]`, `discover`, `replay F`, `simulate --drivers N --lap S --min-lap S --deviation D [--speed X] [--drop-every N]`. |

### `race/`: the Django app (`racetiming/` is the project)

| Module | Role |
|---|---|
| `models.py` | `Track` (name, minimum lap; one is current), `Competitor` (name, number, unique transponder, car `brand` from `BRANDS`, `simulated`), `Passing` (decoder id, passing number, transponder, `time_us`, strength, hits, `received_at`, `simulated`; unique on decoder id, number and time), `DecoderState` (single row: connection, status, clock offset), `DecoderConfig` (single row: decoder address picked on the Decoder page), `Simulation` (single row: on/off, drivers, average lap, minimum lap, deviation), `TrainingSession`, `Race`, `Event` (race day). |
| `timing.py` | Pure scoring, no database: `score()` for a race or qualifying, `training()` for practice, `low_point_ranking()` with `rc_points`, `qualifying_places`, `race_places` for race days. |
| `planning.py` | Pure race-day planning: heats (`split`), schedule on a 5-minute grid fitted to an end time with lunch (`fit_schedule`, `lay_out`), finals assignment, delays, what the monitor shows (`monitor_target`). |
| `autorun.py` | A race day running by itself: `tick()` (called by the collector every second) ends races that are finished on track and sets the next start; `simulated_grids()` gives the races starting now with simulated drivers, in grid order. |
| `views.py` | Pages, JSON endpoints polled by the pages, simulator control, sound files. |
| `management/commands/collect.py` | The collector: runs `DecoderClient` against the decoder, or against an in-process `Simulator` while `Simulation.running`, and stores events. Every second it checks the switch, runs `autorun.tick()` and, while simulating, lines the simulated drivers up for a race start (`Simulator.line_up`); a failure there is logged and never stops the collecting. |
| `management/commands/make_sounds.py` | Builds `race/sounds/`: the start horn from any audio file (ffmpeg decode, leading and trailing silence trimmed, WAV) and the spoken countdown "ten" … "one" (espeak-ng via ctypes). |
| `context_processors.py` | Puts the running simulation on every page (warning banner). |
| `templates/race/` | `base.html` (layout, themes, `poll()`), `_live.html` (live race board, countdown, announcements), `_sound.html` (Web Audio and speech), plus one template per page. |

## Features

### Decoder page (`/`)
- **Live status:** connection, decoder version, clock sync, loop noise, temperature, input voltage.
- **Find the decoder:**
  - **🔍 Search the network** finds decoders on the cable network (address, model, decoder id) in a few seconds, with a **Connect** button for each;
  - an IP address can also be typed in;
  - the chosen address overrides the one given to `start.sh`, and the collector switches within a second;
  - **automatic:** when the decoder stops answering (3 failed connections), the collector searches by itself (at most once a minute) and switches if exactly one decoder answers elsewhere.
- **Unknown transponders:** those seen in the last 30 min, with an "Assign name" link.
- **Latest 20 passings:** with lap time; simulated ones are tagged SIM.
- **Simulator panel:** see *Simulator* below.

### Competitors (`/competitors/`)
Name, race number, transponder, country, car brand. Two lists: real competitors, then the simulator's drivers (folded, with Delete all simulated drivers); a search field filters both as you type, on name or transponder (`?q=`).

### Training (`/training/`)
- **Live board** for the current session: every driver with current lap (running timer), best, last and lap count. Laps count between the track's minimum lap and 5 times it (`TRAINING_BREAK_LAPS`); a longer gap is a break, not a lap.
- **Drivers on a break** (over 5 minimum laps since their last crossing) stay listed, dimmed, "on break" instead of the running lap.
- **New session** restarts best laps.
- **Sound options:** beep on each crossing, spoken lap times, spoken new fastest lap.
- **Full screen** for a monitor.

### Races (`/races/`)
- **Modes:**
  - laps race (first to N laps);
  - time race (most laps in N minutes);
  - qualifying (lowest sum of the best N laps, optionally consecutive, within N minutes).
- **Lap rules:** crossings closer than the minimum lap (the current track's, `Track`, taken by a race when it starts so results never change) are double reads. Only full laps count wherever the grid is: in a race, a first crossing sooner than the minimum lap after the start is the drive over the line from a grid behind it and only opens lap 1; a first crossing after that completes lap 1 from the start (grid in front of the line).
- **Track** (`/tracks/`, Track tab): name, minimum lap and logo, one current track (Use this track); its minimum lap applies to training, qualifying and races. The logo (uploaded to `MEDIA_ROOT/tracks/`, served by `/tracks/<id>/logo/`) shows small on a white tile before the title on the monitor, in every mode.
- **Countries** (Competitors): a country per driver from `COUNTRIES`, picked by clicking its flag on the competitor form; its flag (`race/flags/<code>.svg`, from flag-icons, MIT; served by `/flags/<code>.svg`) is drawn with the brand logo in a column after the name on the boards (`driverMarks` in `base.html`; an empty flag place keeps the logos lined up).
- **Car brands** (Competitors): a brand per driver from `BRANDS` (Team Associated, XRAY, Mugen Seiki, Sworkz, Tekno, Mayako, Serpent, TLR …), picked by clicking its logo on the competitor form, drawn after the name (with the flag, in one lined-up column) on the race boards, the monitor (race, training, ranking, podium) as a wordmark badge in the brand's colours (`brandBadge` in `base.html`, `_brand.html`); a logo file `race/brands/<slug>.svg|png|webp` replaces the badge (served by `/brands/<slug>/logo/`). No logo files are included: the logos belong to their brands, add your own.
- **Qualifying:** each driver's laps run between their own crossings. A driver may go out at any time: the first crossing only starts their timing, and a pit stop just makes one slow lap.
- **Finish:** after the flag, each driver's next crossing is their last counted lap. A lap must start before the flag, so a first crossing after it gives no lap.
- **Automatic end** (`autorun.finished_on_track`, every race: single races and race days alike): once the flag is out and every driver who went out has finished, or 1 minute after the flag when one left with a technical problem; End still closes a race at once.
- **Ignored crossings:** sooner than the minimum lap after a driver's previous one (double read, or a crash near the line picked up by the loop): shown as "ignored (too fast)", changes nothing (laps, lap in progress, DNS, "stopped?").
- **Ranking:**
  - races: most laps, then earliest finish, with gaps (time or "+N laps");
  - qualifying: best-laps total, then drivers with too few laps.
- **DNS / DNF** (`Standing.status`, set by `timing.score` once the race has ended): DNS never crossed the line (in qualifying: no lap); DNF crossed it but took no flag (no crossing after the flag; none when the race was ended before the flag). Labels only, after neither IFMAR nor EFRA defines a retirement: the order stays laps then time (EFRA 10.7); DNS come last by race number (IFMAR: non-runners take the remaining places in car-number order). Shown in the current-lap cell of the board and on the result sheet.
- **"stopped?"** (races, not qualifying): a driver with no crossing for `BREAK_LAPS` (5) minimum laps is dimmed with "stopped?" until he crosses again (`stalled` in `race_live`); a hint for the race director, no effect on the result.
- **Start:** now, at a set time, or in 2/5/10 min. A scheduled start shows a countdown on every screen; End and Reset are available.
- **Monitor** (`/monitor/`, one page for everything, left open all day on a TV; 🖥 Monitor in the menu and on race pages reuses the same tab): large board without navigation or race controls, only small sound toggles. Drivers by name only: no race numbers (a transponder without a competitor shows as "TX 1234"). After a restart with changed pages (`PAGE_VERSION`, the newest template time, in `/monitor/now/`) it reloads itself to pick up the new version, never during a countdown, a race or its first 60 s of results (`reload_ok`), so it can while a race is only planned ("up next"), a race day's last results are held, or none is shown; the voice then needs one click again. A restart without changed pages keeps it as it is. Every second it asks `/monitor/now/` (`planning.monitor_target`) what to show and switches in place, without reloading (the voice stays on):
  - the race on track (any race, race day or not; one left open over 3 hours is ignored);
  - the next race starting within 10 minutes (`NEXT_RACE_FIRST`; its start set, or planned on today's race day), even right after a race has ended;
  - after a race ends, its results for 60 s (`RESULT_HOLD`); on today's open race day with races still to run, its last race's results stay up until the next race is 10 minutes away, never training between races (lunch included);
  - a race-day final that has ended, on a day with several finals (rounds or letters): its results and the "Finals standings" (the day's ranking, `standings_url` in `/monitor/now/`, scrolling when it does not fit) in turn, 30 s each (`SWAP_MS`);
  - a race whose start is set: its countdown;
  - the next race of today's race day from 30 minutes before its planned time (`NEXT_RACE_SHOWN`): its grid and "Next: … · planned HH:MM";
  - a race day of today that has finished (all finals ended, or all races without finals), for 2 hours after its last race (`planning.finished_day`): its whole ranking (`/raceday/<id>/standings/`, `views.day_ranking`: the combined finals table, else Final A then B …, else the qualifying ranking; a column per round run, R1 … or Q1 …, with the points and place, the rounds left out of the total dimmed and struck through), scrolling when it does not fit, in turn with a virtual podium (the top three's cartoon buggies drive onto the steps, trophy, confetti);
  - **🏆 Show podium** / **📊 Show standings** on today's race-day page (`Event.monitor_screen`, `event_monitor`) force that screen (prize giving) before anything but a race on track or counting down, finished day or not, until **↺ Monitor automatic** (or End race day);
  - otherwise the training board (shared with the training page: `_training.html`), with the training sound buttons. With more than 8 drivers in the session (`CROWDED`), both training boards show the 8 who crossed the line last, the latest on top (places still by best lap).
  - In the last minute of a time race or qualifying, the remaining-time box turns red with a flashing border.
  - From 5 to 3 minutes before a start (the "Drivers and marshals to your positions" call until "Track is open"), a cartoon yellow safety vest marked MARSHAL walks across the screen again and again under a "Marshals · To your positions" sign (`Fx.marshals`, `el.marshals`).
  - **Look** (all in `monitor.html`; the race and training pages keep theirs): a broadcast timing screen.
    - Typeface Saira (Open Font License; `race/fonts/*.woff2`, variable weight and width, latin and latin-ext; served by `views.font_file` at `/fonts/<name>.woff2`). The rows are refitted once it has loaded.
    - Header bar (title and format follow an edit of the race shown, e.g. a final changed from 5 to 8 minutes): track logo, title, a chip with the phase (`setPhase`: Free practice, Up next, Starting, Live, Finish, Results, Final results), the format, racing slashes and the dark time box. The CSS variable `--phase` colours the bar by phase: training blue, a start coming amber, racing green, flag white, results gold. The phase of a race comes from its live data (`startLive`'s `onData`).
    - Progress line along the bottom of the header (`el.progress`, CSS `--p`): the time gone of a time race or qualifying, the leader's laps of a laps race.
    - Drivers as cards; before each name a bar in the driver's own colour (`driverHue` in `base.html`, the colour of their cartoon buggy; `colors` option of `startLive` and `startTraining`). On the training board the laps cell flashes on a new lap.
    - Backdrop: a chequered flag fading out of a corner and racing stripes. A new session slides in (title) and fades up (board).
    - The contrast themes stay plain: solid colours, no backdrop, sheen or glow.
    - The day screens (ranking, podium) fill the room down to the footer bar (`sizeDay`); light rays turn behind the podium.
- **Lap chart** (result sheet `/races/<id>/results/#positions`, 📈 Lap chart on the race page; not for qualifying): every driver's position after each lap (`views.position_chart`: the order in which the lap was completed), from the grid when every driver has one; lines in the driver's buggy colour (`driver_hue`, the same hash as `_live.html`).
- **Race-day themes** (`Event.theme`: none, Christmas, winter, spring, summer, fall; radio chips on the race-day form, changeable any time): `/monitor/now/` gives the theme of the race shown, else of the finished day shown, else of today's open race day (training before, between and after its races); a race outside a race day has none. `Season` in `_season.html` draws it: things drifting over the screen (snow; ice crystals; cherry petals; soap bubbles; leaves), a garland draped over the header (twinkling lights; snow edge with dripping icicles; flowers; bunting; leaves), and every 40–75 s something crossing (Santa's sleigh with sparkles; a penguin sliding on its belly; butterflies and a bee; a bouncing beach ball; a hedgehog in a gust of leaves); the podium confetti takes the theme's colours. Transforms and opacity only (Web Animations), rebuilt on resize; on the high-contrast schemes with solid edges (black on the white one); off with reduced motion.
- **Fun effects** (monitor and race page, `Fx` in `_live.html`): cartoon RC buggies (SVG, one colour per driver) cross the screen for a new fastest lap ("⚡ FASTEST LAP"), a new slowest lap ("🐢 SLOWEST LAP", wobbling and smoking; races only, first laps left out, once about every driver has a lap) and an overtake (two buggies, one passing the other; races only, from lap 2, not for the lead, which has NEW LEADER; at most one every 10 s). One effect at a time; none with reduced motion.
- **Qualifying → race:** a "Go to the race" button creates the race with the same drivers, its starting grid in qualifying order.

### Race day (`/raceday/`)
- **Setup:** drivers, max drivers per race, qualifying rounds and duration, finals (laps or time), changeover time, estimated lap time.
- **Defaults for a new day:**
  - first race on the next 5-minute mark after now, 8 hours for the day (ending 23:55 at the latest);
  - 3 qualifying rounds with 2 counting, 5 final rounds with 3 counting;
  - a first race in the past is refused whenever saving (re)plans the day;
  - drivers ticked: those whose transponder crossed the line in the past hour (`models.recent_drivers`, by `Passing.received_at`); none if nobody did.
- **Adding drivers before the first race** (race-day page, "Add drivers", while no race of the day has started; `event_add_drivers`): tick drivers not on the day (those seen in the past hour first, with the time of their last crossing) and/or type a new one (name, number, transponder; unknown transponders seen lately are offered in the field). The day is then re-planned (`plan_event`, times edited by hand are lost); a first race already due moves to the next 5-minute mark. Once a race has started, drivers are added per race (Edit, see Finals).
- **Planning:** creates heats for every qualifying round (with **Open to all** (`Event.quali_open`), one heat per round with every driver, whatever the max per race) and finals A/B/C… (always split by the max per race) with `final_rounds` legs each. Races are spread between the first start and the desired end time, with an optional lunch, all starts on 5-minute marks. If they don't fit, it plans tight and warns how late it ends. **Compact day** (`Event.compact`, off by default): the end time is ignored (hidden on the form) and every race starts the minimum changeover after the previous one's expected end, on a whole minute; a race that would run into lunch starts when lunch ends.
- **Editable schedule:**
  - change any start time, optionally moving all later races by the same amount;
  - move lunch;
  - "+5 / +10 min" delay buttons.
- **RC points ranking:**
  - points per round: 1st 0, 2nd 2, 3rd 3, … (lowest total wins);
  - best `counted_rounds` of the qualifying rounds count;
  - ties go to the lower average lap;
  - a driver without a lap (DNS) gets points equal to the field size;
  - laps without a qualifying result (DNF) rank after the finishers.
- **Finals:** "Assign finals" fills A, B, C… from the qualifying ranking, the same drivers in every round. Each final is ranked over its rounds the same way, with the best `final_counted_rounds` counting.
  - only drivers with a lap in qualifying go on (`planning.finalists`); a driver who did not show up is left out (the ranking's Final column says "no lap");
  - the finalists are spread over as few finals as `max_per_race` allows, at most the planned ones (`final_groups`): 6 finalists, max 10 → one final;
  - a planned final left without drivers is cancelled (its races deleted, the message and the collector log name them) and the races not started yet are re-planned from the earliest one's slot, each the minimum changeover after the previous one's expected end, around lunch (`close_gaps`; whole minutes on a compact day, else 5-minute marks);
  - with no driver having a lap, nothing is assigned (most likely the decoder missed qualifying);
  - **added by hand:** a driver the race manager ticks on a race-day race's Edit page (a no-show let in after all, a driver moved up) joins the race day and the same heat number / final letter in the later rounds not started yet, at the back of the grid, and leaves any other heat or final of this round and the later ones not started yet (`planning.carry_forward`, from `RaceUpdate`); Re-assign finals would undo it.
- **Bump up / bump down** (`bump_drivers`, default 1, 0 = off; several finals and final rounds):
  - when the last final of a round is ended, the first *N* of each final move up one final for the following rounds, and the last *N* of the final above move down;
  - with fewer drivers, fewer move, the same number both ways;
  - the next round's grid comes from the previous race: drivers coming down start at the front, then the drivers staying in their finishing order, then drivers coming up at the back (without bump-ups, or with one final, each final simply starts in its previous finishing order);
  - a round that has started is never changed; the race page says who moved, and the schedule marks them ↑/↓;
  - drivers are classified in the final of the last round. Each round counts as a ladder: A's places, then B's after all of A's drivers (8 drivers in A: the B winner is 9th and scores 9 points), so a round driven in a higher final beats any result in the lower one;
  - the race-day page then shows all finals in one "Finals result" table, grouped by final (A first) and coloured per final, each round labelled with the race it was driven in; without bump-ups each final has its own table.
- **Final race names** (`planning.final_race_name`): A1, B1, C1, A2 … (letter = final, number = round) with several finals; "Final 1", "Final 2" … with one; "Final" for a single race.
- **Automatic starts** (`Event.auto_start`, default on; Pause / Resume on the race-day page; `race/autorun.py`, today's race days only). A planned day unfolds by itself, from its first race:
  - while no race is on, the earliest planned race not run yet (races may have been run out of order) gets its start: its planned time, set at most 10 minutes before it (`ARM_EARLY`), and always at least 5 minutes ahead (`ANNOUNCE`, on a whole minute) so it can be announced; a late day starts later than planned;
  - a race or qualifying heat ends by itself when the flag is out (time up, or the winner in) and every driver who went out (crossed the line) has finished, or 1 minute after the flag (`FINISH_GRACE_US`) when one left with a technical problem or stopped; a driver who never went out holds nothing up; bump up / down applies as with End;
  - **cancel a launch:** Cancel start (or Reset) on a race page sets `Race.auto_held`: the day waits at that race until it is started by hand, its time is edited, or the remaining races are delayed;
  - **delay:** the +5/+10 min buttons move every race not started yet, including a start already set but not reached (cleared, then set again for the new time), and release holds;
  - **finals:** once every qualifying heat has ended, the finals are filled from the qualifying ranking (as the Assign finals button does; the button can still re-assign until a final has started); no start is set without a synced decoder clock.
- **End race day** (button on the race-day page; `Event.closed_at`, ↺ Reopen undoes it): no more automatic starts, no "next race" on the monitor, and the monitor leaves the ranking and podium screens for training.

### Sound (browser)
- **Enabling sound:** browsers allow sound only after a click, and the pages ask for one.
- **Announcements:** spoken with the browser's English voice. Race announcements are always on (no button), like the countdown; the training sounds have buttons.
  - training: lap times and the fastest lap;
  - qualifying: short calls only, "*name* best lap *time*", "*name* leads qualification" and "*name* finished";
  - races: "*name*, leads after the first lap" (the first driver to complete lap 1), fastest lap, lead changes ("*name*, takes the lead"), "*name* finished, position *N*" and "*name* finished, wins the race!";
  - time race and qualifying: 5 min, 2 min, 1 min remaining, "Time's up"; at half time ("Half time, 2 minutes 30 seconds remaining") and with 1 minute left the top three follow ("Leading Ann, then Bob, then Carl."); a half time within 20 s of another call takes its place;
  - laps race: 5 and 2 laps to go, "Last lap!", "Halfway" with the top three when the leader reaches half the laps, "About 1 minute to go, N laps" with the top three when the leader's laps to go at their average lap come to 30–60 s;
  - finish and top-three calls are never dropped; other announcements are skipped while more than 4 are waiting.
- **Timing calls first:** the start countdown and the time-remaining calls go ahead of queued announcements. An announcement being spoken is cut off and repeated after them.
- **One tab speaks:** only one tab per browser makes sound (for example race page plus monitor). A visible tab takes over from a background one, and closing it hands over at once.
- **Background tab:** a monitor tab without focus keeps speaking on time. The polls, voice and countdown run on worker timers (`bg` in `base.html`), which Chrome does not slow down in a hidden tab. The keep-awake tone (40 Hz, -60 dB) is loud enough for Chrome to count the tab as playing sound, so it is never put to sleep.
- **Countdown:** always on (no button; the page still needs one click before the browser allows sound). Voice calls at 5, 4, 2 and 1 min and at 30 s, short: the time only ("5 minutes", "1 minute", "30 seconds"). At 5 min it adds "Drivers and marshals to your positions."; at 3 min it says "Track is open." instead of the time (also when the start is set less than 3 min ahead, until 30 s before it). Both messages also show on the banner of the race page and the monitor from that moment. A message missed on time (the monitor still showing the last race's results, or sound allowed late) is said as soon as possible while it holds: the positions call until the track opens, the track opening until 30 s before the start. A start set (or first seen) more than 75 s ahead is announced with its time: "Final B2 starts at 14:40, in 7 minutes".
- **Last 10 s:** pre-rendered number clips from 10 down to 4 (no 3, 2, 1: silence until the horn) and the start horn, scheduled on the Web Audio clock against a shared start time. The clips are corrected for the speaker latency the browser reports, so they line up with the displayed timer (measured within one screen frame).
- **Finish bell:** rings when a race ends (End, or the automatic end), on the always-on countdown channel (one tab per race).
- **Changing the horn or the bell:** the included horn and bell are synthesized; `python manage.py make_sounds <horn file>` (also makes the spoken numbers) and `python manage.py make_sounds --bell <bell file>` replace them with any audio file.

### Simulator (develop without the decoder)
- **Start from the Decoder page:** set drivers, average lap, minimum lap and deviation, all in seconds: laps vary around the average (standard deviation) and never go below the minimum (the minimum may not be above the average).
- **Race starts:** at the start of a race, its simulated drivers cross the line in grid order, half a second apart, just after the start (a grid behind the line), then lap as usual. The collector switches its input from the decoder to an in-process simulator within a second, and back on Stop. On Stop it resumes from the last real passing, so passings the decoder recorded meanwhile are resent.
- **Simulated drivers:** starting it creates a competitor per simulated transponder, with a made-up Danish name (Mads Kjærgaard, Freja Holm, Tobias Bech …; "Sim driver N" beyond the list of 20), a car brand and the Danish flag (`SIMULATED_DRIVERS`; migration 0025 renamed the simulated drivers made with the earlier names of off-road stars), with numbers S1… and `simulated=True`, for races and race days. New races tick them while the simulator runs.
- **Real drivers in the simulation** (Include real drivers, `Simulation.with_real`, off by default): the real competitors with numeric transponders drive too and are picked first (`Simulation.transponders()`: real by name, then simulated ones up to the number of drivers); the simulator restarts when that list changes.
- **Stop a driver** (Simulated drivers on the Decoder page while it runs; `Simulation.stopped`, `Simulator.stopped`): the car stands still on the track, no crossings, until Drive on; it then crosses again on a later lap of its own rhythm. For testing "stopped?", DNF and DNS by hand.
- **Marking:** simulated passings carry `simulated=True`. A striped SIMULATION banner shows on every page while it runs ("8 simulated drivers", or "8 drivers (3 real, 5 simulated)").
- **Cleanup:** **Delete simulated data** removes simulated passings and simulated drivers only.
- **Separate database:** to keep test data out of the real database, use `RACETIMING_DB=dev.sqlite3 ./start.sh`.

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `start.sh` argument / `MYLAPS_DECODER_HOST` | `192.168.1.100` | Decoder IP; an address picked on the Decoder page overrides it |
| `MYLAPS_DECODER_PORT` | `5403` | P3 TCP port |
| `RACETIMING_DB` | `race.sqlite3` | Database file (relative to the project) |
| `DJANGO_SECRET_KEY` | contents of `.secret_key` | Cookie/CSRF signing key. The file is generated randomly on first start (mode 600); deleting it only forces a reload of open pages. |
| `DJANGO_DEBUG` | off | `1` for Django debug pages |

Time zone: taken from `/etc/localtime`. Network at the track: the cable interface (`Wired connection 1` in
NetworkManager) is plain DHCP: it takes the default route and DNS when its network offers them, and falls back to a
link-local address when no DHCP answers (a decoder cabled straight to the PC).

## Tests

```bash
.venv/bin/python manage.py test race             # web app: scoring, planning, views, simulator switching
.venv/bin/python -m unittest discover -s tests   # P3 protocol, client, resend, simulator end to end
```
