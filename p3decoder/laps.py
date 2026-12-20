"""Lap timing from passings and passing-number bookkeeping."""

from __future__ import annotations

import bisect
from dataclasses import dataclass

from .protocol import Record


@dataclass(frozen=True, slots=True)
class Lap:
    key: str
    lap: int  # 0 = first passing seen for this transponder
    lap_time_us: int | None
    best_us: int | None
    is_best: bool


class LapTracker:
    """Per-transponder lap times; tolerates passings arriving out of order (resends)."""

    def __init__(self) -> None:
        self._times: dict[str, list[int]] = {}
        self._best: dict[str, int] = {}

    def add(self, key: str, time_us: int) -> Lap:
        times = self._times.setdefault(key, [])
        i = bisect.bisect_left(times, time_us)
        times.insert(i, time_us)
        lap_time = time_us - times[i - 1] if i else None
        best = self._best.get(key)
        is_best = lap_time is not None and (best is None or lap_time < best)
        if is_best:
            best = self._best[key] = lap_time
        return Lap(key, i, lap_time, best, is_best)


class PassingSequencer:
    """Drops duplicate passings and reports gaps in the decoder's passing numbers.

    A passing is a duplicate when the same decoder already sent that passing number with the same
    transponder and time. The same number with different content means the decoder restarted its
    numbering (memory cleared / reboot).
    """

    MAX_PENDING = 256
    MAX_REMEMBERED = 200_000

    def __init__(self) -> None:
        self._seen: dict[int | None, dict[int, tuple]] = {}
        self._last: dict[int | None, int] = {}
        self._pending: dict[int | None, list[tuple[int, int]]] = {}

    def remember(self, decoder_id: int | None, passing_number: int, transponder_key: str, time_us: int) -> None:
        """Continue from a passing received earlier (e.g. before a restart), so later gaps get resent."""
        self._seen.setdefault(decoder_id, {})[passing_number] = (transponder_key, time_us)
        if passing_number > self._last.get(decoder_id, -1):
            self._last[decoder_id] = passing_number

    def accept(self, record: Record) -> tuple[bool, tuple[int, int] | None]:
        """Return (is_new, missing_range). missing_range is inclusive passing numbers to resend."""
        number = record.fields.get("passing_number")
        if number is None:
            return True, None
        decoder = record.fields.get("decoder_id")
        signature = (record.transponder_key, record.time_us)
        seen = self._seen.setdefault(decoder, {})
        previous = seen.get(number)
        if previous == signature:
            return False, None
        pending = self._pending.setdefault(decoder, [])
        last = self._last.get(decoder)
        gap = None
        if previous is not None or (
            last is not None and number < last and not any(lo <= number <= hi for lo, hi in pending)
        ):
            # Decoder renumbered from 1: forget the old session, fetch what we missed of the new one.
            seen.clear()
            pending.clear()
            self._last[decoder] = number
            if number > 1:
                gap = (1, number - 1)
        elif last is None or number > last:
            if last is not None and number > last + 1:
                gap = (last + 1, number - 1)
            self._last[decoder] = number
        if gap:
            pending.append(gap)
            del pending[: -self.MAX_PENDING]
        seen[number] = signature
        if len(seen) > self.MAX_REMEMBERED:
            del seen[next(iter(seen))]
        return True, gap
