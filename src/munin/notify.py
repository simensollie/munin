"""Desktop notifications, through ``omarchy-notification-send``.

The wrapper supports exactly one action, ``--exec <program> [args...]``. The
underlying daemon models more, but the PoC does not bypass the wrapper, so each
of the three notifications of spec 6.3 carries one primary action and the
secondary actions live in the panel and on the keybind -- which is what
"offered alongside rather than instead" already promised.

D14: auto-stop always notifies. A recording that stops silently is
indistinguishable from a crash.

Owner: daemon workstream. Contract: PoC contracts section 8.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import zlib
from dataclasses import dataclass
from typing import Callable, Sequence

__all__ = [
    "GLYPH",
    "SENDER",
    "Notification",
    "detected",
    "new_meeting",
    "ending_soon",
    "auto_stopped",
    "track_failed",
    "capture_widened",
    "mic_degraded",
    "replace_id_for",
    "format_clock",
    "build_argv",
    "send",
]

log = logging.getLogger("munin.notify")

#: U+F0EC2, the glyph ``bar/indicators/ScreenRecording.qml`` uses.
GLYPH = "\U000f0ec2"

#: The wrapper. Never ``notify-send`` directly: the wrapper is what carries the
#: Omarchy theming and the single ``--exec`` action the shell understands.
SENDER = "omarchy-notification-send"

#: Type of the injected runner, so tests can capture argv without a desktop.
Runner = Callable[[Sequence[str]], int]


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    action: tuple[str, ...] | None = None  # argv for --exec
    urgency: str = "normal"
    timeout_ms: int = 30000
    replaces_id: str | None = None


def format_clock(seconds: int) -> str:
    """``M:SS`` for a duration under an hour, ``H:MM:SS`` above it."""
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def replace_id_for(session_id: str | None) -> str | None:
    """A stable numeric id per session, for ``-r``.

    The wrapper passes ``-r`` through to the notification daemon, whose replace
    id is an unsigned 32-bit integer, so the session id is hashed rather than
    sent as text. Stable for the life of a session, which is what makes the three
    notifications replace each other instead of stacking.
    """
    if not session_id:
        return None
    return str(zlib.crc32(session_id.encode("utf-8")) & 0x7FFFFFFF)


def detected(
    app_label: str,
    when: str,
    *,
    session_id: str | None = None,
    subject: str | None = None,
) -> Notification:
    """Call detected. Primary action: ``munin start --from-detection``.

    ``subject`` is the overlapping calendar event's (spec 6.3, 7.6), so the
    prompt says which meeting it would record. Only the calendar supplies it.
    """
    body = f"{app_label} call, {when}. Click to record."
    if subject:
        body = f"{subject}\n{body}"
    return Notification(
        title="Meeting detected",
        body=body,
        action=("munin", "start", "--from-detection"),
        urgency="normal",
        timeout_ms=30000,
        replaces_id=replace_id_for(session_id),
    )


def new_meeting(
    app_label: str, when: str, *, session_id: str | None = None
) -> Notification:
    """A *different* call went live while a recording was running (D26).

    A start-shaped decision, so it follows D4: the daemon keeps recording and
    asks. Doing nothing means "same meeting", which is the safe reading -- a
    split that should not have happened costs two records to merge by hand,
    while an unsplit pair costs one transcript that mixes two meetings' speakers
    and two customers' talk (spec 12).

    The wrapper carries one action and it is the *yes*. There is no *Same
    meeting* button, here or in the panel: declining is dismissing the
    notification, or leaving it to time out, and a button that does what
    ignoring the prompt does is one more thing to explain. The timeout matches
    :func:`ending_soon`: the user is walking between meetings and needs longer
    than a glance to answer.

    The same *yes* is on the panel as *Split here* while recording, and on
    ``SUPER + CTRL + SHIFT + R`` -- a notification can be missed, a keybind
    cannot.
    """
    return Notification(
        title="New meeting detected",
        body=f"{app_label} call, {when}, while recording. Click to split here.",
        action=("munin", "split", "--now"),
        urgency="normal",
        timeout_ms=60000,
        replaces_id=replace_id_for(session_id),
    )


def ending_soon(seconds_left: int, *, session_id: str | None = None) -> Notification:
    """Streams gone for ``warn_seconds``. Primary action: ``munin stop``."""
    return Notification(
        title="Meeting seems over",
        body=f"Recording stops in {format_clock(seconds_left)}. Click to stop now.",
        action=("munin", "stop"),
        urgency="normal",
        timeout_ms=60000,
        replaces_id=replace_id_for(session_id),
    )


def auto_stopped(
    minutes: int, *, failed: bool = False, session_id: str | None = None
) -> Notification:
    """Auto-stopped (D14). Primary action: ``munin start --resume``."""
    if failed:
        body = f"{minutes} min saved, but finishing failed. The audio is kept."
    else:
        body = f"{minutes} min saved. Click to resume."
    return Notification(
        title="Recording stopped",
        body=body,
        action=("munin", "start", "--resume"),
        urgency="critical" if failed else "normal",
        timeout_ms=30000,
        replaces_id=replace_id_for(session_id),
    )


def track_failed(
    kind: str, detail: str, *, session_id: str | None = None
) -> Notification:
    """A capture track died mid-meeting. Primary action: ``munin stop``.

    Only reachable for the app track: a dead microphone ends the session, and
    :func:`auto_stopped` says so. Sent once per track per session, because the
    condition does not clear -- a dead process stays dead until the next segment.
    """
    who = {"mic": "Your microphone", "app": "The meeting audio"}.get(kind, f"The {kind} track")
    return Notification(
        title="Recording problem",
        body=f"{who} stopped recording. The rest continues. Click to stop.",
        action=("munin", "stop"),
        urgency="critical",
        timeout_ms=30000,
        replaces_id=replace_id_for(session_id),
    )


def transcription_failed(title: str, reason: str) -> Notification:
    """A captured session could not be turned into a transcript.

    Sent by the worker, once, when a session goes to ``failed``. A failure the
    user is not told about is found a week later, when the meetings are gone.
    """
    return Notification(
        title="Transcription failed",
        body=f"{title}: {reason}",
        urgency="critical",
        timeout_ms=0,
    )


def capture_selftest_failed(detail: str) -> Notification:
    """The capture path does not carry audio after a system update.

    Sent by the daemon at start, when the audio toolchain changed
    and the self-test then failed. Critical and sticky: the next recording
    would be lost, and the user has to know before the meeting, not after.
    """
    return Notification(
        title="Munin cannot record",
        body=f"Capture self-test failed: {detail}. Run `munin selftest`.",
        urgency="critical",
        timeout_ms=0,
    )


def capture_widened(app_label: str, *, session_id: str | None = None) -> Notification:
    """The app's own stream could not be bound, so the desktop mix is being taken.

    Compliance-relevant, not cosmetic (spec 12): a sink-monitor track holds
    every other application's audio too -- people who were never in the meeting
    and saw no prompt. ``session.json`` records it as ``app_source`` after the
    fact; the user has to be told while it is happening, so they can stop.
    """
    return Notification(
        title="Recording all desktop audio",
        body=(
            f"Could not record only {app_label}. All sound from this computer "
            "is included. Click to stop."
        ),
        action=("munin", "stop"),
        urgency="critical",
        timeout_ms=30000,
        replaces_id=replace_id_for(session_id),
    )


def recording_system_output(*, session_id: str | None = None) -> Notification:
    """An ad-hoc start found no call to bind, so the whole output mix is taken.

    Deliberate rather than a failure (``[capture] adhoc_app_source``), but the
    same compliance point as :func:`capture_widened` applies: whatever else this
    machine plays is on the meeting track, so the user is told while they can
    still stop.
    """
    return Notification(
        title="No meeting found, recording desktop audio",
        body="All sound from this computer is included. Click to stop.",
        action=("munin", "stop"),
        urgency="normal",
        timeout_ms=15000,
        replaces_id=replace_id_for(session_id),
    )


def mic_degraded(
    label: str,
    reason_text: str,
    repair: Sequence[str],
    *,
    session_id: str | None = None,
) -> Notification:
    """The microphone cannot deliver audio, at call detection or capture start (D28).

    Sent *in addition to* "Meeting detected", never instead: D4 says the user
    decides whether to record, and a degraded microphone is a warning on the
    record, not a veto. The one action is the repair, ``[capture]
    audio_repair`` (``munin-audiofix`` by default); the caller does not send
    this at all when that key is empty.

    Its replace id is the session's plus a suffix, so it replaces itself (once
    per session) without replacing the session's other notifications -- a
    "Recording all desktop audio" warning must not be wiped by this one.
    """
    key = f"{session_id or 'detected'}:microphone"
    return Notification(
        title="Microphone not working",
        body=(
            f"{label} is {reason_text}. Recording will have no mic audio. "
            "Click to fix audio."
        ),
        action=tuple(repair) or None,
        urgency="critical",
        timeout_ms=30000,
        replaces_id=replace_id_for(key),
    )


def build_argv(notification: Notification, *, glyph: str = GLYPH) -> list[str]:
    """The exact command line, in the order the wrapper accepts.

    ``--exec`` swallows everything after it, so it is always last.
    """
    argv: list[str] = [
        SENDER,
        "-g",
        glyph,
        "-u",
        notification.urgency,
        "-t",
        str(notification.timeout_ms),
    ]
    if notification.replaces_id:
        argv += ["-r", notification.replaces_id]
    argv += [notification.title, notification.body]
    if notification.action:
        argv += ["--exec", *notification.action]
    return argv


def _run(argv: Sequence[str]) -> int:
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return completed.returncode


def send(
    notification: Notification,
    *,
    enabled: bool = True,
    glyph: str = GLYPH,
    runner: Runner | None = None,
) -> bool:
    """Send it. Returns False and logs rather than raising if the wrapper fails.

    A notification that cannot be shown must never take a recording down with it,
    so every failure path here is a log line and a ``False``.
    """
    if not enabled:
        log.debug("notifications disabled title=%s", notification.title)
        return False
    if runner is None and shutil.which(SENDER) is None:
        log.warning(
            "%s is not on PATH; notification not shown title=%s body=%s",
            SENDER,
            notification.title,
            notification.body,
        )
        return False
    argv = build_argv(notification, glyph=glyph)
    try:
        code = (runner or _run)(argv)
    except Exception as exc:  # noqa: BLE001 - never take the recording down
        log.warning("notification failed title=%s error=%s", notification.title, exc)
        return False
    if code != 0:
        log.warning("notification exited %d title=%s", code, notification.title)
        return False
    log.info("notification sent title=%s", notification.title)
    return True
