"""Build the race sounds: the start horn and the finish bell (from your files) and the countdown numbers, trimmed so
they start at once."""

import array
import ctypes
import ctypes.util
import subprocess
import wave
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

SOUNDS = Path(__file__).resolve().parents[2] / "sounds"
NUMBERS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
THRESHOLD = 0.01  # of the peak: below this counts as silence


def trim(samples: array.array, channels: int, threshold: float = THRESHOLD) -> tuple[array.array, int]:
    """Drop the silence before the first and after the last audible frame (16-bit interleaved samples).
    Returns the trimmed samples and the number of frames cut at the start."""
    peak = max((abs(s) for s in samples), default=0)
    if not peak:
        return samples, 0
    loud = [i for i, s in enumerate(samples) if abs(s) > threshold * peak]
    first = loud[0] - loud[0] % channels
    last = loud[-1] - loud[-1] % channels + channels
    return samples[first:last], first // channels


def write_wav(path: Path, samples: array.array, rate: int, channels: int) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())


def decode(path: Path, rate: int = 48000, channels: int = 2) -> array.array:
    """Any audio file to 16-bit PCM with ffmpeg."""
    try:
        pcm = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-ac", str(channels), "-ar", str(rate), "-f", "s16le", "-"],
            capture_output=True, check=True,
        ).stdout
    except FileNotFoundError as exc:
        raise CommandError("ffmpeg is needed to read the horn file") from exc
    except subprocess.CalledProcessError as exc:
        raise CommandError(f"cannot read {path}: {exc.stderr.decode().strip()}") from exc
    return array.array("h", pcm)


class Espeak:
    """Minimal binding to libespeak-ng: text to 16-bit mono PCM."""

    CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_short), ctypes.c_int, ctypes.c_void_p)

    def __init__(self, voice: str = "en-us", words_per_minute: int = 175) -> None:
        name = ctypes.util.find_library("espeak-ng")
        if not name:
            raise CommandError("libespeak-ng is not installed (sudo apt install libespeak-ng1)")
        self.lib = ctypes.CDLL(name)
        self.rate = self.lib.espeak_Initialize(2, 0, None, 0)  # AUDIO_OUTPUT_SYNCHRONOUS
        if self.rate <= 0:
            raise CommandError("espeak-ng failed to start")
        self.lib.espeak_SetVoiceByName(voice.encode())
        self.lib.espeak_SetParameter(1, words_per_minute, 0)  # espeakRATE
        self._samples = array.array("h")

        def collect(wav, count, _events):
            if count > 0:
                self._samples.extend(wav[:count])
            return 0

        self._callback = self.CALLBACK(collect)  # keep a reference
        self.lib.espeak_SetSynthCallback(self._callback)

    def say(self, text: str) -> array.array:
        self._samples = array.array("h")
        data = text.encode()
        self.lib.espeak_Synth(data, len(data) + 1, 0, 1, 0, 0, None, None)  # POS_CHARACTER, espeakCHARS_AUTO
        self.lib.espeak_Synchronize()
        return self._samples


class Command(BaseCommand):
    help = ("Make race/sounds/start-horn.wav (with the spoken countdown numbers) and/or finish-bell.wav from sound "
            "files, silence trimmed.")

    def add_arguments(self, parser):
        parser.add_argument("horn", nargs="?", help="sound file played at the start (mp3, wav, ogg…)")
        parser.add_argument("--bell", help="sound file played when a race is finished")

    def handle(self, *args, horn, bell, **options):
        if not horn and not bell:
            raise CommandError("Give a start horn file and/or --bell FILE.")
        SOUNDS.mkdir(exist_ok=True)
        if bell:
            self.clip(Path(bell), "finish-bell.wav")
        if not horn:
            return
        self.clip(Path(horn), "start-horn.wav")
        espeak = Espeak()
        for n, word in enumerate(NUMBERS, 1):
            samples, _ = trim(espeak.say(word), 1)
            write_wav(SOUNDS / f"count-{n}.wav", samples, espeak.rate, 1)
        self.stdout.write(f"count-1.wav … count-10.wav: spoken numbers, {espeak.rate} Hz")

    def clip(self, source: Path, name: str) -> None:
        """race/sounds/<name> from any sound file, silence at both ends trimmed."""
        if not source.is_file():
            raise CommandError(f"{source} not found")
        raw = decode(source)
        trimmed, lead = trim(raw, 2)
        write_wav(SOUNDS / name, trimmed, 48000, 2)
        tail = (len(raw) - len(trimmed)) // 2 - lead
        self.stdout.write(f"{name}: {len(trimmed) / 2 / 48000:.2f} s, silence removed: "
                          f"{lead / 48:.0f} ms at the start, {tail / 48:.0f} ms at the end")
