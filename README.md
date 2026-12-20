# Race timing

<img src="gfx/skanderborg.jpeg" alt="Skanderborg RC logo" width="160" align="right">

Made at **Skanderborg RC** (Denmark), where it times our training sessions, club races and race days.

Lap timing and race management for RC car racing with a MYLAPS / AMB decoder speaking the P3 protocol (built
for the RC4): training lap times, races, qualifying and race days with RC points and finals, a live monitor
for a TV, and spoken announcements in the browser. Django and SQLite, no other dependencies.

`p3decoder/` is a standalone P3 client (protocol, decoder discovery, simulator) usable without Django:
`python -m p3decoder --help`.

## Start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
./start.sh [decoder-ip]     # then open http://localhost:8000; ./stop.sh stops it
```

No decoder at hand? Switch on the simulator on the Decoder page. How it all works: [ARCHITECTURE.md](ARCHITECTURE.md).

## Not included

- Car brand logos: the boards show a text badge per brand; drop your own files in `race/brands/<slug>.svg|png|webp`.
- Track logo: upload your own on the Track page.
- The start horn and finish bell are synthesized; `manage.py make_sounds` replaces them with your own files.

## License

Free to use, copy and modify for noncommercial purposes: [PolyForm Noncommercial 1.0.0](LICENSE.md), with an
additional permission for non-profit clubs and associations running their own events, also with entry fees.
Commercial use needs a separate license from the author. Fonts and flags keep their own licenses
(`race/fonts/`, `race/flags/`). The Skanderborg RC logo (`gfx/skanderborg.jpeg`, designed by Gaël Rosset) is
not covered by the license: all rights reserved.

This is an independent project, not affiliated with or endorsed by MYLAPS. MYLAPS and AMB are trademarks of
their owner.
