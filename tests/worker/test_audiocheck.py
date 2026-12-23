"""The audio check tells speech-shaped audio, noise and silence apart.

The noise here is made the way the real damage was made: a clean track's
samples byte-swapped, then encoded at the capture settings.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from munin import audiocheck
from munin.audiocheck import TrackLevels

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")

# Voice-band tones with a little hiss: loud in the middle of the spectrum and
# nearly empty above 8 kHz, as speech is.
_VOICE = (
    "sine=frequency=220:sample_rate=48000,volume=0.25[a];"
    "sine=frequency=1300:sample_rate=48000,volume=0.1[b];"
    "anoisesrc=sample_rate=48000:amplitude=0.0005[n];"
    "[a][b][n]amix=inputs=3:normalize=0"
)


def _encode(source_args: list[str], out: Path) -> Path:
    subprocess.run(
        [FFMPEG, "-nostdin", "-loglevel", "error", "-y", *source_args,
         "-t", "5", "-ac", "1", "-c:a", "libopus", "-b:a", "24k", str(out)],
        check=True,
    )
    return out


def _voice(tmp_path: Path, name: str = "voice.opus") -> Path:
    return _encode(["-f", "lavfi", "-i", _VOICE], tmp_path / name)


def _byte_swapped(tmp_path: Path, name: str = "swapped.opus") -> Path:
    raw = tmp_path / "voice.raw"
    subprocess.run(
        [FFMPEG, "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", _VOICE,
         "-t", "5", "-ac", "1", "-f", "s16be", str(raw)],
        check=True,
    )
    # Big-endian bytes read as little-endian: exactly what the capture did.
    return _encode(["-f", "s16le", "-ar", "48000", "-ac", "1", "-i", str(raw)], tmp_path / name)


def _silence(tmp_path: Path, name: str = "silence.opus") -> Path:
    return _encode(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"], tmp_path / name)


@needs_ffmpeg
def test_voice_band_audio_is_not_noise(tmp_path):
    levels = audiocheck.measure(_voice(tmp_path))
    assert levels is not None
    assert not levels.is_noise
    assert levels.mean_db > audiocheck.AUDIBLE_DB


@needs_ffmpeg
def test_byte_swapped_audio_is_noise(tmp_path):
    levels = audiocheck.measure(_byte_swapped(tmp_path))
    assert levels is not None
    assert levels.is_noise


@needs_ffmpeg
def test_silence_is_neither_noise_nor_audible(tmp_path):
    levels = audiocheck.measure(_silence(tmp_path))
    assert levels is not None
    assert not levels.is_noise
    assert not audiocheck.audible({"mic.opus": levels})


@needs_ffmpeg
def test_measure_session_names_the_corrupt_track(tmp_path):
    _voice(tmp_path, "mic.opus")
    _byte_swapped(tmp_path, "app.opus")
    session = SimpleNamespace(
        directory=tmp_path,
        segments=[SimpleNamespace(index=1, mic="mic.opus", app="app.opus")],
    )
    levels = audiocheck.measure_session(session)
    assert set(levels) == {"mic.opus", "app.opus"}
    assert audiocheck.corrupt_tracks(levels) == ["app.opus"]


def test_a_track_that_cannot_be_measured_is_unknown_not_corrupt(tmp_path):
    assert audiocheck.measure(tmp_path / "missing.opus") is None
    session = SimpleNamespace(
        directory=tmp_path,
        segments=[SimpleNamespace(index=1, mic="mic.opus", app="app.opus")],
    )
    assert audiocheck.measure_session(session) == {}
    assert audiocheck.corrupt_tracks({}) == []
    assert not audiocheck.audible({})


def test_parse_levels_orders_by_filter_index_not_by_line_order():
    # The high-pass branch flushes first in practice; the index says which is which.
    stderr = (
        "[Parsed_volumedetect_4 @ 0x1] mean_volume: -79.2 dB\n"
        "[Parsed_volumedetect_1 @ 0x2] mean_volume: -35.4 dB\n"
    )
    assert audiocheck.parse_levels(stderr) == TrackLevels(mean_db=-35.4, high_db=-79.2)
    assert audiocheck.parse_levels("no levels here") is None


@pytest.mark.parametrize(
    ("mean_db", "high_db", "noise"),
    [
        (-35.4, -79.2, False),  # a real microphone track, 2026-12-15
        (-16.7, -41.7, False),  # the loudest good meeting track measured
        (-66.0, -72.7, False),  # a near-silent microphone: flat, but far too quiet
        (-11.6, -16.4, True),   # a byte-swapped microphone track, 2026-12-16
        (-23.1, -29.0, True),   # the quietest byte-swapped track measured
    ],
)
def test_thresholds_match_the_tracks_they_were_chosen_from(mean_db, high_db, noise):
    assert TrackLevels(mean_db=mean_db, high_db=high_db).is_noise is noise
