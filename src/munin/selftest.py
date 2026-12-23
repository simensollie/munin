"""Prove the capture path carries audio, not just that its tools exist.

Why this exists: on 2026-12-16 a system update changed what the recorder
writes to a pipe, and every recording for a week was byte-swapped noise (see
:mod:`munin.audiocheck`). ``munin doctor`` was green throughout, because it
checked that the recorder and the encoder were installed and never that the
two still understood each other.

The test is the recording path with a known input:

1. Open a private sink. Nothing is routed to the speakers, so it is silent,
   and the default sink is not touched.
2. Start the same recorder and encoder pair the daemon starts, built by the
   same two functions, bound to that sink the way an app track is.
3. Play a 1 kHz tone into the sink.
4. Stop, and listen to the file: nearly all of its energy must sit at 1 kHz.
   Byte-swapped audio is flat noise and fails; a dead binding is silence and
   fails.

The daemon runs it at start whenever the audio toolchain is not the version
that last passed, and notifies on failure: a broken capture is
then known minutes after the update, not a week of meetings later.

What it does not cover, and must not be read as covering: finding and binding
a real meeting application's streams, the microphone, and Bluetooth. Those
depend on a live call. This proves the pipe format and the encoder.

The record of the last run lives under ``${XDG_CACHE_HOME:-~/.cache}/munin``:
it describes this machine's installed packages, not the user's data.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping

from munin import audiocheck, notify
from munin.capture import get_selftest

__all__ = [
    "SelfTestResult",
    "evaluate",
    "load_record",
    "needed",
    "record_path",
    "run",
    "run_and_record",
    "save_record",
    "start_background_check",
    "toolchain_versions",
]

log = logging.getLogger("munin.selftest")

TONE_HZ = 1000
TONE_SECONDS = 3.0
RATE = 48000
#: The tone is written at about -21 dB RMS. Half of the file is lead-in and
#: tail, so the measured mean sits lower; below this nothing arrived at all.
MIN_TONE_DB = -45.0
#: A clean tone keeps its energy in the band (measured: 0.0 dB apart). Noise
#: spread over 24 kHz loses about 20 dB through a 200 Hz window.
MAX_SPREAD_DB = 6.0

_BAND = f"bandpass=f={TONE_HZ}:width_type=h:w=200"
#: Background check: the audio server may not be up yet when a user unit starts at login.
ATTEMPTS = 3
RETRY_SECONDS = 20.0


@dataclass(frozen=True)
class SelfTestResult:
    ok: bool
    detail: str
    versions: dict[str, str] = field(default_factory=dict)
    at: str = ""


def evaluate(levels: audiocheck.TrackLevels | None) -> tuple[bool, str]:
    """Judge the recorded file. ``high_db`` here is the level in the tone's band."""
    if levels is None:
        return False, "the test recording could not be read"
    full, band = levels.mean_db, levels.high_db
    if full < MIN_TONE_DB:
        return False, f"the test tone was not recorded ({full:.0f} dB): the capture is silent"
    if band < MIN_TONE_DB or full - band > MAX_SPREAD_DB:
        return False, (
            f"recorded noise instead of the test tone ({full:.0f} dB overall, "
            f"{band:.0f} dB at {TONE_HZ} Hz): the capture pipe is mis-framed"
        )
    return True, f"{TONE_HZ} Hz tone recorded cleanly at {band:.0f} dB"


def toolchain_versions() -> dict[str, str]:
    """Versions of the audio toolchain, or ``{}`` where there is no self-test."""
    backend = get_selftest()
    return backend.toolchain_versions() if backend else {}


def record_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    cache = env.get("XDG_CACHE_HOME") or str(Path(env.get("HOME", "~")).expanduser() / ".cache")
    return Path(cache) / "munin" / "selftest.json"


def load_record(path: Path | None = None) -> SelfTestResult | None:
    try:
        raw = json.loads((path or record_path()).read_text(encoding="utf-8"))
        return SelfTestResult(
            ok=bool(raw["ok"]),
            detail=str(raw.get("detail", "")),
            versions={str(k): str(v) for k, v in dict(raw.get("versions", {})).items()},
            at=str(raw.get("at", "")),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_record(result: SelfTestResult, path: Path | None = None) -> None:
    target = path or record_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".json.partial")
    partial.write_text(json.dumps(asdict(result), indent=2) + "\n", encoding="utf-8")
    partial.replace(target)


def needed(versions: Mapping[str, str], record: SelfTestResult | None) -> bool:
    """Whether the capture path is unproven for what is installed now."""
    return record is None or not record.ok or dict(record.versions) != dict(versions)


def run() -> SelfTestResult:
    """Run the test now. Never raises; a test that cannot run is a failed test."""
    backend = get_selftest()
    versions = backend.toolchain_versions() if backend else {}
    at = datetime.now().astimezone().isoformat(timespec="seconds")

    def result(ok: bool, detail: str) -> SelfTestResult:
        return SelfTestResult(ok=ok, detail=detail, versions=versions, at=at)

    if backend is None:
        return result(False, "no capture self-test on this platform")
    if shutil.which("ffmpeg") is None:
        return result(False, "ffmpeg is not installed")
    try:
        with tempfile.TemporaryDirectory(prefix="munin-selftest-") as scratch:
            tone = Path(scratch) / "tone.wav"
            out = Path(scratch) / "capture.opus"
            made = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", f"sine=frequency={TONE_HZ}:sample_rate={RATE}",
                    "-t", str(TONE_SECONDS), "-ac", "1", str(tone),
                ],
                capture_output=True, text=True, timeout=30,
            )
            if made.returncode != 0:
                return result(False, f"could not write the test tone: {made.stderr.strip()}")
            problem = backend.record_tone(tone, out, rate=RATE)
            if problem:
                return result(False, problem)
            return result(*evaluate(audiocheck.measure(out, branch=_BAND)))
    except (OSError, subprocess.SubprocessError) as exc:
        return result(False, f"the self-test could not run: {exc}")


def run_and_record(path: Path | None = None) -> SelfTestResult:
    result = run()
    try:
        save_record(result, path)
    except OSError as exc:
        log.warning("could not save the self-test result: %s", exc)
    return result


def check_if_changed(
    *,
    notifier: Callable[[notify.Notification], bool],
    busy: Callable[[], bool] = lambda: False,
    runner: Callable[[], SelfTestResult] = run,
    versions: Callable[[], dict[str, str]] = toolchain_versions,
    path: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SelfTestResult | None:
    """Run the test if the toolchain is unproven. Returns ``None`` when it is not needed.

    Retried, because at login this can run before the audio server answers, and a
    notification that the capture is broken has to be true.
    """
    current = versions()
    if not needed(current, load_record(path)):
        log.info("capture self-test not needed; toolchain unchanged %s", current)
        return None
    result: SelfTestResult | None = None
    for attempt in range(1, ATTEMPTS + 1):
        while busy():
            sleep(RETRY_SECONDS)
        result = runner()
        if result.ok:
            break
        log.warning("capture self-test attempt %d/%d failed: %s", attempt, ATTEMPTS, result.detail)
        if attempt < ATTEMPTS:
            sleep(RETRY_SECONDS)
    assert result is not None
    try:
        save_record(result, path)
    except OSError as exc:
        log.warning("could not save the self-test result: %s", exc)
    if result.ok:
        log.info("capture self-test passed %s: %s", result.versions, result.detail)
    else:
        log.error("capture self-test FAILED %s: %s", result.versions, result.detail)
        notifier(notify.capture_selftest_failed(result.detail))
    return result


def start_background_check(
    *, notifier: Callable[[notify.Notification], bool], busy: Callable[[], bool]
) -> threading.Thread:
    """Run :func:`check_if_changed` off the daemon's loop. Never raises into it."""

    def _guarded() -> None:
        try:
            check_if_changed(notifier=notifier, busy=busy)
        except Exception:  # noqa: BLE001 - a self-test must never take the daemon down
            log.exception("capture self-test crashed")

    thread = threading.Thread(target=_guarded, name="munin-selftest", daemon=True)
    thread.start()
    return thread
