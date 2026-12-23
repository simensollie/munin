"""The Linux half of the capture self-test: PipeWire in, Opus out.

See :mod:`munin.selftest` for why the test exists and what it proves. This
module holds only what is PipeWire-specific, behind the capture factory:

- :func:`toolchain_versions`: the packages whose update can break the pipe.
- :func:`record_tone`: play a file into a null sink of its own and record that
  sink through the daemon's own ``pw-record | ffmpeg`` pair.

The sink has no loopback, so the test is silent, and the default sink is not
touched (checked on this machine: unchanged before and after).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from munin.capture.linux import encode_command, record_command

__all__ = ["SINK_PREFIX", "record_tone", "toolchain_versions"]

log = logging.getLogger("munin.capture.selftest")

#: Not the capture prefix (``munin-app-``): the daemon's crash recovery owns
#: that one and would unload a test in progress.
SINK_PREFIX = "munin-selftest-"

_VERSION = re.compile(r"(\d+(?:\.\d+)+)")


def _first_version(argv: list[str], *, prefer: str | None = None) -> str:
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "missing"
    lines = (out.stdout + out.stderr).splitlines()
    if prefer:
        lines = [line for line in lines if prefer in line] or lines
    for line in lines:
        match = _VERSION.search(line)
        if match:
            return match.group(1)
    return "unknown"


def toolchain_versions() -> dict[str, str]:
    """The versions whose change means the capture path must be proven again."""
    return {
        "pipewire": _first_version(["pw-record", "--version"], prefer="Linked"),
        "wireplumber": _first_version(["wireplumber", "--version"], prefer="Linked"),
        "ffmpeg": _first_version(["ffmpeg", "-version"]),
    }


def _pactl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=10)


def _unload_stale() -> None:
    """Remove sinks a killed self-test left behind."""
    try:
        listing = _pactl("list", "short", "modules").stdout
    except (OSError, subprocess.SubprocessError):
        return
    for line in listing.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and f"sink_name={SINK_PREFIX}" in parts[2]:
            _pactl("unload-module", parts[0])


def record_tone(tone: Path, out: Path, *, rate: int, bitrate_kbps: int = 24) -> str | None:
    """Play ``tone`` into a private sink and record it to ``out``.

    Returns ``None`` on success or one line saying what could not be done.
    Whether ``out`` holds the tone is the caller's question, not this one's.
    """
    for tool in ("pactl", "pw-record", "pw-play", "ffmpeg"):
        if shutil.which(tool) is None:
            return f"{tool} is not installed"

    sink = f"{SINK_PREFIX}{os.getpid()}"
    module: str | None = None
    recorder: subprocess.Popen | None = None
    encoder: subprocess.Popen | None = None
    try:
        _unload_stale()
        loaded = _pactl(
            "load-module", "module-null-sink", f"sink_name={sink}",
            "sink_properties=device.description=munin-selftest",
        )
        if loaded.returncode != 0 or not loaded.stdout.strip():
            return f"could not create a test sink: {loaded.stderr.strip() or 'no audio server?'}"
        module = loaded.stdout.strip()

        # The daemon's own argv, from the daemon's own functions: a test of a
        # copy of the command would have passed on 2026-12-16.
        recorder = subprocess.Popen(
            record_command(sink, rate=rate, channels=1, capture_sink=True, dont_reconnect=True),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        encoder = subprocess.Popen(
            encode_command(out, rate=rate, channels=1, bitrate_kbps=bitrate_kbps),
            stdin=recorder.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        assert recorder.stdout is not None
        recorder.stdout.close()
        time.sleep(1.0)
        played = subprocess.run(
            ["pw-play", "--target", sink, str(tone)],
            capture_output=True, text=True, timeout=30,
        )
        time.sleep(0.5)
        recorder.send_signal(signal.SIGINT)
        recorder.wait(timeout=10)
        encoder.wait(timeout=20)
        if played.returncode != 0:
            return f"could not play the test tone: {played.stderr.strip()}"
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the self-test could not run: {exc}"
    finally:
        for proc in (recorder, encoder):
            if proc is not None and proc.poll() is None:
                proc.kill()
        if module is not None:
            try:
                _pactl("unload-module", module)
            except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
                log.warning("could not unload test sink module %s: %s", module, exc)
