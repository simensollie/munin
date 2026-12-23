"""Is this track audio, or the noise a mis-framed capture leaves behind?

Why this exists: on 2026-12-16 a PipeWire update changed what ``pw-record -``
writes to a pipe (an AU file, big-endian, where it used to be headerless
little-endian s16). The encoder kept reading little-endian, so every sample
was byte-swapped and every track became full-scale noise. Nothing failed: the
recorder recorded, Whisper found no words in the noise, and five sessions went
to ``done`` with an empty transcript. The audio was not recoverable.

The capture command is fixed, but the lesson is that "captured" and "done"
were both asserted without anyone listening. This module listens, cheaply:
one ``ffmpeg`` pass per track measuring the overall level and the level above
8 kHz. Speech has almost nothing up there (measured on 21 good sessions: at
least 22 dB below the overall level); byte-swapped audio is close to white
(3 to 6 dB below). A silent track is neither and is left alone.

A track that cannot be measured (no ffmpeg, unreadable file) is reported as
unknown and never as corrupt: this check must not fail a good recording.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "AUDIBLE_DB",
    "TrackLevels",
    "audible",
    "corrupt_tracks",
    "measure",
    "measure_session",
    "parse_levels",
]

log = logging.getLogger("munin.audiocheck")

#: Above 8 kHz, at or over this level, a track is loud where speech never is.
NOISE_HF_FLOOR_DB = -35.0
#: ... and this close to the overall level, the spectrum is flat: noise.
NOISE_HF_MARGIN_DB = 10.0
#: A track whose mean level is above this has something on it.
AUDIBLE_DB = -50.0
#: Enough audio to judge by; a mis-framed capture is noise from its first second.
SAMPLE_SECONDS = 600

#: The second measurement: what is left above 8 kHz.
HIGH_BAND = "highpass=f=8000,highpass=f=8000"
_MEAN = re.compile(r"Parsed_volumedetect_(\d+) .*mean_volume:\s*(-?[\d.]+|-?inf) dB")


@dataclass(frozen=True)
class TrackLevels:
    """Mean level of a track, overall and above 8 kHz, in dBFS."""

    mean_db: float
    high_db: float

    @property
    def is_noise(self) -> bool:
        return (
            self.high_db >= NOISE_HF_FLOOR_DB
            and self.mean_db - self.high_db < NOISE_HF_MARGIN_DB
        )


def parse_levels(stderr: str) -> TrackLevels | None:
    """Read both ``mean_volume`` lines out of ffmpeg's log.

    The two detectors report in whichever order they flush, so they are told
    apart by filter index: the lower one is the unfiltered branch.
    """
    found = {int(index): float(value) for index, value in _MEAN.findall(stderr)}
    if len(found) != 2:
        return None
    full, high = (found[index] for index in sorted(found))
    return TrackLevels(mean_db=full, high_db=high)


def measure(
    path: Path, *, ffmpeg: str = "ffmpeg", branch: str = HIGH_BAND
) -> TrackLevels | None:
    """Levels for one track, or ``None`` when they cannot be measured.

    ``branch`` is the filter the second measurement is taken through. The
    default is the band above 8 kHz; the capture self-test passes a narrow
    band around its tone instead, and reads ``high_db`` as "in that band".
    """
    if not Path(path).is_file() or shutil.which(ffmpeg) is None:
        return None
    argv = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info",
        "-t", str(SAMPLE_SECONDS), "-i", str(path),
        "-filter_complex",
        f"asplit[full][part];[full]volumedetect[a];[part]{branch},volumedetect[b]",
        "-map", "[a]", "-f", "null", "-",
        "-map", "[b]", "-f", "null", "-",
    ]
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("could not measure %s: %s", path, exc)
        return None
    return parse_levels(completed.stderr)


def measure_session(session, *, ffmpeg: str = "ffmpeg") -> dict[str, TrackLevels]:
    """Levels for every track of the session that could be measured, by file name."""
    directory = Path(session.directory)
    levels: dict[str, TrackLevels] = {}
    for segment in sorted(session.segments, key=lambda segment: segment.index):
        for name in (segment.mic, segment.app):
            measured = measure(directory / name, ffmpeg=ffmpeg) if name else None
            if measured is not None:
                levels[name] = measured
    return levels


def corrupt_tracks(levels: dict[str, TrackLevels]) -> list[str]:
    """The tracks that are noise rather than audio."""
    return [name for name, track in levels.items() if track.is_noise]


def audible(levels: dict[str, TrackLevels]) -> bool:
    """Whether any measured track has something on it."""
    return any(track.mean_db > AUDIBLE_DB for track in levels.values())
