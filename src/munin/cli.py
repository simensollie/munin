"""``munin``: the command-line surface, and the only client of the IPC socket.

Every command exits with a code from the contract, because the keybind, the
plugin and the installer all branch on them:

==== ==========================================================
 0    success
 1    generic runtime failure
 2    usage error
 3    daemon unreachable (or already running, when starting one)
 4    precondition failed (already/not recording, disk below min_free_mb)
 5    doctor found a failing check
==== ==========================================================

Human output is one short, locale-neutral line per command; ``--json`` is the
machine-readable form the shell plugin and the installer read. Nothing here
formats a date for a human -- the plugin does that, in the user's locale.

Owner: daemon workstream. Contract: PoC contracts section 11.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from munin.desktop import prepare_session_environment
from munin.ipc import DaemonUnreachable, IpcError

__all__ = [
    "EXIT_OK",
    "EXIT_ERROR",
    "EXIT_USAGE",
    "EXIT_NO_DAEMON",
    "EXIT_PRECONDITION",
    "EXIT_CHECK_FAILED",
    "build_parser",
    "main",
]

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NO_DAEMON = 3
EXIT_PRECONDITION = 4
EXIT_CHECK_FAILED = 5

#: The daemon's error codes, mapped onto the exit codes the keybind branches on.
_EXIT_FOR_CODE: dict[str, int] = {
    "already_recording": EXIT_PRECONDITION,
    "not_recording": EXIT_PRECONDITION,
    "too_soon": EXIT_PRECONDITION,
    "no_space": EXIT_PRECONDITION,
    "capture_failed": EXIT_ERROR,
    "bad_request": EXIT_USAGE,
    "unknown_command": EXIT_USAGE,
    "internal": EXIT_ERROR,
    "no_daemon": EXIT_NO_DAEMON,
}

_START_HINT = (
    "munin-rec is not running. Start it with: "
    "systemctl --user start munin.service"
)


def build_parser() -> argparse.ArgumentParser:
    """start, stop, discard, toggle, status, list, mix, event, doctor, setup, daemon, worker."""
    parser = argparse.ArgumentParser(
        prog="munin",
        description="Munin: record a meeting as two tracks and queue it for transcription.",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    start = sub.add_parser("start", help="start (or resume) a recording")
    start.add_argument("title", nargs="?", default=None, help="what to call the meeting")
    start.add_argument(
        "--resume",
        action="store_true",
        help="continue the previous session if it is still inside the resume window",
    )
    start.add_argument(
        "--from-detection",
        action="store_true",
        help="started from a detection prompt; records the detected app on the session",
    )

    sub.add_parser("stop", help="stop and finish the current recording")

    sub.add_parser(
        "discard",
        help="stop the current recording and delete its audio; the record stays",
    )

    toggle = sub.add_parser("toggle", help="start if idle, stop if recording")
    toggle.add_argument("title", nargs="?", default=None)

    status = sub.add_parser("status", help="what the daemon is doing")
    status.add_argument("--json", action="store_true", help="the raw state view")

    listing = sub.add_parser("list", help="recent sessions")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--json", action="store_true")

    mix = sub.add_parser("mix", help="write mixed.mp3 for manual upload (spec 10)")
    mix.add_argument(
        "session", nargs="?", default=None, help="session id; default is the most recent"
    )
    mix.add_argument(
        "--all",
        action="store_true",
        help="every session the upload folder has not already carried",
    )
    mix.add_argument(
        "--format",
        dest="format",
        choices=("opus", "mp3"),
        default=None,
        help="upload format; opus is a third the size of mp3 at better quality (spec 10)",
    )
    mix.add_argument(
        "--force",
        action="store_true",
        help="re-encode, and re-copy a session already exported once",
    )
    mix.add_argument(
        "--to",
        default=None,
        metavar="DIR",
        help=(
            "also copy the mix there, named after the session title; "
            "defaults to [export] directory when that section is enabled"
        ),
    )

    split_cmd = sub.add_parser(
        "split", help="cut a recording that holds two meetings into two sessions"
    )
    split_cmd.add_argument(
        "session",
        nargs="?",
        default=None,
        help="session id; default is the most recent. A time here means the cut point",
    )
    split_cmd.add_argument(
        "at",
        nargs="?",
        default=None,
        help="cut point on the audio timeline: HH:MM:SS, MM:SS or seconds",
    )
    split_cmd.add_argument(
        "--now",
        action="store_true",
        help="split the running recording here: finish it and start the next one",
    )
    split_cmd.add_argument(
        "--clock",
        default=None,
        metavar="HH:MM",
        help="cut at this time of day instead of an offset into the audio",
    )
    split_cmd.add_argument(
        "--title",
        default=None,
        help="title for the second meeting (the new recording, with --now)",
    )
    split_cmd.add_argument(
        "--title-first",
        dest="title_first",
        default=None,
        metavar="TEXT",
        help="rename the first half; it keeps the original title otherwise",
    )

    skip_cmd = sub.add_parser(
        "skip", help="mark sessions as not to be transcribed here (terminal, audio kept)"
    )
    skip_cmd.add_argument(
        "sessions", nargs="*", default=[], help="session ids; or select with --before"
    )
    skip_cmd.add_argument(
        "--before",
        default=None,
        metavar="YYYY-MM-DD",
        help="every captured or pending session that started before this day",
    )
    skip_cmd.add_argument(
        "--reason",
        required=True,
        help='why, for history[] (for example "transcribed in another tool")',
    )
    skip_cmd.add_argument(
        "--yes", action="store_true", help="apply; without it, only list what would be skipped"
    )

    event = sub.add_parser(
        "event",
        help="feed detection evidence from the plugin, or report an audio repair",
    )
    # audio-repaired is munin-audiofix saying it rebuilt the audio graph (D28):
    # the daemon re-checks the microphone and, mid-recording, rolls the segment.
    event.add_argument("event", choices=("call-started", "call-ended", "audio-repaired"))
    event.add_argument("--pid", type=int, default=None)
    event.add_argument("--app", default=None, help="application label, e.g. a meeting client")
    event.add_argument("--app-id", default=None, help="matching rule id, e.g. teams-tab")
    event.add_argument("--title", default=None, help="window title")
    event.add_argument("--handle", default=None, help="opaque platform token for the app stream")

    doctor = sub.add_parser("doctor", help="check this machine")
    doctor.add_argument("--json", action="store_true")

    sub.add_parser(
        "selftest",
        help="record a test tone through the real capture path (silent, about 5 s)",
    )

    setup = sub.add_parser("setup", help="create the data root and a default config")
    setup.add_argument("--non-interactive", action="store_true")
    # install.sh step 7 calls this: create the root and write config.toml, then
    # stop -- no microphone question and no test recording during an install.
    setup.add_argument(
        "--write-default-config",
        action="store_true",
        help="create the data root and config.toml, then exit (used by install.sh)",
    )

    m365_cmd = sub.add_parser(
        "m365", help="Microsoft 365 sign-in for calendar and call names (spec 7.6)"
    )
    m365_cmd.add_argument(
        "action",
        choices=("login", "status", "logout", "refresh"),
        help="login: device-code sign-in; refresh: fetch the calendar now",
    )
    m365_cmd.add_argument("--json", action="store_true")

    models_cmd = sub.add_parser(
        "models", help="the local backend's venv and model files (spec 15)"
    )
    models_cmd.add_argument(
        "action",
        choices=("pull", "status"),
        help="pull: build ~/munin/.venv and download the configured models; status: what is there",
    )
    models_cmd.add_argument("--only", choices=("no", "en"), default=None)
    models_cmd.add_argument("--json", action="store_true")

    daemon = sub.add_parser("daemon", help="run munin-rec")
    daemon.add_argument("--foreground", action="store_true", default=True)
    daemon.add_argument("--verbose", action="store_true")

    worker = sub.add_parser("worker", help="run munin-work")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--interval", type=int, default=None)

    return parser


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _clock(seconds: float | None) -> str:
    """``HH:MM:SS``, hours unbounded. Locale-neutral on purpose."""
    total = int(seconds or 0)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _cmd_start(args: argparse.Namespace) -> int:
    from munin import ipc

    data = ipc.call(
        "start",
        title=args.title,
        resume=bool(args.resume),
        from_detection=bool(args.from_detection),
    )
    if args.resume and not data.get("resumed"):
        print("resume window has closed; started a new session")
    print(
        f"recording: {data.get('session_id')} segment {data.get('segment')}"
        + (" (resumed)" if data.get("resumed") else "")
    )
    return EXIT_OK


def _cmd_stop(args: argparse.Namespace) -> int:
    from munin import ipc

    data = ipc.call("stop")
    print(
        f"captured: {data.get('session_id')} "
        f"{_clock(data.get('duration_seconds'))} -> {data.get('session')}"
    )
    return EXIT_OK


def _cmd_discard(args: argparse.Namespace) -> int:
    from munin import ipc

    data = ipc.call("discard")
    remaining = [str(name) for name in (data.get("remaining") or [])]
    if remaining:
        # The record is discarded either way; the audio is not gone, and
        # saying it is would be the one lie a discard must not tell (D27).
        print(
            f"discarded: {data.get('session_id')} "
            f"{_clock(data.get('duration_seconds'))} (audio partly deleted, record kept)"
        )
        print(f"still on disk: {', '.join(remaining)} in {data.get('session')}")
        return EXIT_OK
    print(
        f"discarded: {data.get('session_id')} "
        f"{_clock(data.get('duration_seconds'))} (audio deleted, record kept)"
    )
    return EXIT_OK


def _cmd_toggle(args: argparse.Namespace) -> int:
    from munin import ipc

    data = ipc.call("toggle", title=args.title)
    if data.get("action") == "stopped":
        print(f"captured: {data.get('session_id')} {_clock(data.get('duration_seconds'))}")
    else:
        print(f"recording: {data.get('session_id')} segment {data.get('segment')}")
    return EXIT_OK


def _cmd_status(args: argparse.Namespace) -> int:
    from munin import ipc

    try:
        data = ipc.call("status")
    except DaemonUnreachable:
        if args.json:
            _emit({"schema_version": 1, "state": "unknown", "daemon_running": False})
        else:
            print("state: unknown (daemon not running)")
        return EXIT_NO_DAEMON
    if args.json:
        _emit(data)
        return EXIT_OK
    line = f"state: {data.get('state')}"
    if data.get("session_id"):
        line += f"  session: {data['session_id']}"
    if data.get("title"):
        line += f"  title: {data['title']}"
    if data.get("queue_depth"):
        line += f"  queue: {data['queue_depth']}"
    print(line)
    microphone = _microphone_line(data.get("mic_health"))
    if microphone:
        print(microphone)
    return EXIT_OK


def _microphone_line(mic_health: Any) -> str | None:
    """``microphone: degraded (<reason>)`` when the last check was not ok (D28).

    Silent while healthy or before the first check: a status line that always
    says "microphone: ok" is one more thing to read past.
    """
    if not isinstance(mic_health, dict):
        return None
    state = mic_health.get("state")
    if state in (None, "ok"):
        return None
    reason = mic_health.get("reason")
    if state == "degraded":
        from munin.capture.health import describe_reason

        label = mic_health.get("label") or "the microphone"
        return f"microphone: degraded ({reason}): {label} is {describe_reason(reason)}"
    return f"microphone: {state}"


def _cmd_list(args: argparse.Namespace) -> int:
    from munin import ipc

    if args.limit < 1:
        print("--limit must be at least 1", file=sys.stderr)
        return EXIT_USAGE
    data = ipc.call("list", limit=args.limit)
    sessions = data.get("sessions", [])
    if args.json:
        _emit(data)
        return EXIT_OK
    if not sessions:
        print("no sessions yet")
        return EXIT_OK
    for session in sessions:
        line = (
            f"{session.get('id')}  {session.get('state')}  "
            f"{_clock(session.get('duration_seconds'))}  {session.get('title')}"
        )
        if session.get("pending_reason"):
            line += f"  ({session['pending_reason']})"
        remaining = session.get("audio_remaining") or []
        if remaining:
            line += f"  (audio partly deleted: {', '.join(str(n) for n in remaining)})"
        print(line)
    return EXIT_OK


def _megabytes(path: Path) -> str:
    """Size in MB, one decimal, locale-neutral like every other line here."""
    return f"{path.stat().st_size / 1_000_000:.1f}"


def _cmd_mix(args: argparse.Namespace) -> int:
    """Sum the two tracks into ``mixed.mp3`` for a manual upload (spec 10).

    Reads the spool directly rather than going through the socket: a mix is a
    file operation on a finished session, so it must work while ``munin-rec``
    is down, and a 17-minute meeting holds the daemon's event loop for seconds
    if it does not.
    """
    import shutil as shutil_module

    from munin import mixdown as mixdown_module
    from munin.spool import Spool

    if args.all and args.session:
        print("give a session id or --all, not both", file=sys.stderr)
        return EXIT_USAGE

    config = _config()
    # Flag beats config beats built-in default. With [export] enabled, a bare
    # `munin mix` therefore refills the upload folder the same way the worker
    # does, which is what makes running it by hand and letting it happen
    # automatically produce the same files.
    fmt = args.format or config.export.format
    spool = Spool(config)
    if args.all:
        sessions = [
            session
            for session in spool.iter_sessions()
            # Busy, or a split parent whose halves are the meetings (D26) --
            # the same set the worker's sweep uses, so the two cannot drift.
            if session.state not in mixdown_module.SKIP_STATES
        ]
        if not sessions:
            print("no sessions to mix")
            return EXIT_OK
    elif args.session:
        found = spool.find(args.session)
        if found is None:
            print(f"no session {args.session}", file=sys.stderr)
            return EXIT_USAGE
        sessions = [found]
    else:
        latest = spool.latest()
        if latest is None:
            print("no sessions yet", file=sys.stderr)
            return EXIT_PRECONDITION
        sessions = [latest]

    if args.to:
        destination = Path(args.to).expanduser()
    elif config.export.enabled:
        destination = config.export_dir
    else:
        destination = None
    if destination is not None:
        destination.mkdir(parents=True, exist_ok=True)

    # `--all` follows the folder's ledger: a session it has already carried has
    # had its turn, and re-copying it would undo the point of the ledger by
    # refilling the folder with meetings that were uploaded and cleared weeks
    # ago. A session named on the command line is an explicit ask and is done
    # regardless -- that, and `--force`, are how an accidental deletion is put
    # back.
    skipped = 0
    if args.all and destination is not None and not args.force:
        already_exported = set(mixdown_module.exported_ids(destination))
        remaining = [s for s in sessions if s.id not in already_exported]
        skipped = len(sessions) - len(remaining)
        sessions = remaining

    failed = 0
    for session in sessions:
        already = (
            mixdown_module.mixed_path(session, fmt).exists() and not args.force
        )
        try:
            path = mixdown_module.mixdown(session, fmt=fmt, force=bool(args.force))
        except mixdown_module.MixdownError as exc:
            print(str(exc), file=sys.stderr)
            failed += 1
            continue
        line = f"{session.id}  {path}  {_megabytes(path)} MB"
        if already:
            line += "  (already mixed)"
        if destination is not None:
            copy = destination / mixdown_module.export_name(session, fmt)
            shutil_module.copy2(path, copy)
            mixdown_module.mark_exported(destination, session.id, filename=copy.name)
            line += f"  -> {copy}"
        print(line)
        if (session.duration_seconds or 0) > mixdown_module.PLAUD_MAX_SECONDS:
            print(
                f"{session.id}: longer than Plaud's 5-hour limit; split it before uploading",
                file=sys.stderr,
            )
    if skipped:
        print(
            f"{skipped} already exported to {destination}; name one or pass --force to redo"
        )
    return EXIT_ERROR if failed else EXIT_OK


def _cmd_split(args: argparse.Namespace) -> int:
    """Cut a session in two (D26), live or after the fact.

    ``--now`` is the daemon's job and goes through the socket; a cut of a
    captured session is a file operation and reads the spool directly, like
    ``mix`` -- so it works with ``munin-rec`` down, and a two-hour session does
    not hold the daemon's event loop while ffmpeg runs.
    """
    from munin import ipc
    from munin import split as split_module
    from munin.spool import NoSpaceError, Spool

    if args.now:
        for flag, name in (
            (args.session, "a session id"),
            (args.at, "a cut point"),
            (args.clock, "--clock"),
            (args.title_first, "--title-first"),
        ):
            if flag:
                print(f"--now splits the running recording; drop {name}", file=sys.stderr)
                return EXIT_USAGE
        data = ipc.call("split", title=args.title)
        print(
            f"captured: {data.get('closed_id')} "
            f"{_clock(data.get('closed_duration_seconds'))}"
        )
        print(f"recording: {data.get('session_id')} segment {data.get('segment')}")
        return EXIT_OK

    session_id, at = args.session, args.at
    if at is None and session_id is not None and args.clock is None:
        # One positional and no --clock: "munin split 27:32" is the common case,
        # and it means the most recent session, the way "munin mix" does.
        try:
            split_module.parse_offset(session_id)
        except split_module.SplitError:
            pass
        else:
            session_id, at = None, session_id
    if at is not None and args.clock is not None:
        print("give a cut point or --clock, not both", file=sys.stderr)
        return EXIT_USAGE
    if at is None and args.clock is None:
        print(
            "give a cut point: munin split [session] HH:MM:SS, or --clock HH:MM",
            file=sys.stderr,
        )
        return EXIT_USAGE

    spool = Spool(_config())
    if session_id:
        session = spool.find(session_id)
        if session is None:
            print(f"no session {session_id}", file=sys.stderr)
            return EXIT_USAGE
    else:
        session = spool.latest()
        if session is None:
            print("no sessions yet", file=sys.stderr)
            return EXIT_PRECONDITION

    try:
        if args.clock is not None:
            at_seconds = split_module.clock_to_offset(session, args.clock)
        else:
            at_seconds = split_module.parse_offset(at)
        first, second = split_module.split(
            session,
            spool=spool,
            at_seconds=at_seconds,
            titles=(args.title_first, args.title),
        )
    except split_module.SplitUsage as exc:
        # What was typed is not a time: a bad argument, and exit 2 like any
        # other. Checked first -- it is a SplitError too.
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    except split_module.SplitFailed as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    except NoSpaceError as exc:
        # A split writes a second copy of the audio, so it can run the disk
        # down. Section 11 gives disk-below-minimum its own exit code, and the
        # keybind branches on it.
        print(str(exc), file=sys.stderr)
        return EXIT_PRECONDITION
    except split_module.SplitError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_PRECONDITION

    # Numbered explicitly: part 1 keeps the parent's title and its minute, so
    # its id takes the collision suffix of contracts section 2 -- and a trailing
    # "-2" on the *first* half would otherwise read as a part number.
    for number, part in enumerate((first, second), start=1):
        print(
            f"part {number}  {part.id}  {part.state}  "
            f"{_clock(part.duration_seconds)}  {part.title}"
        )
    print(
        f"{session.id} is now split; its audio is untouched and it is out of the queue"
    )
    return EXIT_OK


SKIPPABLE_STATES = ("captured", "pending")


def _cmd_skip(args: argparse.Namespace) -> int:
    """Move sessions to the terminal ``skipped`` state so the worker leaves them.

    Reads the spool directly, like ``mix`` and ``split``: it works with the
    daemon down, and it never touches a session that is still recording. The
    audio and the record stay (nothing but retention deletes audio, spec 11);
    the reason lands in ``history[]`` so an auditor sees who decided what.
    Without ``--yes`` it is a dry run, because a date range can catch more than
    the user had in mind and the state is terminal.
    """
    from datetime import date

    from munin.spool import Spool, StateError

    if bool(args.sessions) == bool(args.before):
        print("give session ids or --before, not both and not neither", file=sys.stderr)
        return EXIT_USAGE
    if not args.reason.strip():
        print("--reason must say why", file=sys.stderr)
        return EXIT_USAGE

    spool = Spool(_config())
    chosen = []
    if args.before:
        try:
            cutoff = date.fromisoformat(args.before)
        except ValueError:
            print(f"--before must be YYYY-MM-DD, not {args.before!r}", file=sys.stderr)
            return EXIT_USAGE
        for session in spool.iter_sessions():
            if session.state not in SKIPPABLE_STATES or session.started_at is None:
                continue
            if session.started_at.date() < cutoff:
                chosen.append(session)
    else:
        for session_id in args.sessions:
            session = spool.find(session_id)
            if session is None:
                print(f"no session {session_id}", file=sys.stderr)
                return EXIT_PRECONDITION
            if session.state not in SKIPPABLE_STATES:
                print(
                    f"{session.id} is {session.state}, not one of "
                    f"{', '.join(SKIPPABLE_STATES)}; nothing skipped",
                    file=sys.stderr,
                )
                return EXIT_PRECONDITION
            chosen.append(session)

    chosen.sort(key=lambda s: s.id)
    if not chosen:
        print("nothing to skip")
        return EXIT_OK
    for session in chosen:
        print(
            f"{session.id}  {session.state}  "
            f"{_clock(session.audio_duration_seconds)}  {session.title}"
        )
    if not args.yes:
        print(f"{len(chosen)} session(s) would be skipped; add --yes to apply")
        return EXIT_OK

    skipped = 0
    for session in chosen:
        try:
            session.transition("skipped", by="munin", note=f"skipped: {args.reason.strip()}")
        except StateError as exc:
            # Resumed or claimed between the listing and now: say so, carry on.
            print(f"{session.id}: {exc}", file=sys.stderr)
            continue
        spool.unlink_inbox(session)
        skipped += 1
    print(f"skipped: {skipped} session(s), audio kept")
    return EXIT_OK if skipped == len(chosen) else EXIT_PRECONDITION


def _cmd_event(args: argparse.Namespace) -> int:
    from munin import ipc

    data = ipc.call(
        "event",
        event=args.event,
        pid=args.pid,
        app=args.app,
        app_id=args.app_id,
        title=args.title,
        handle=args.handle,
    )
    line = f"{args.event}: accepted={str(data.get('accepted')).lower()} state={data.get('state')}"
    if "rolled" in data:
        line += f" rolled={str(data.get('rolled')).lower()}"
        if data.get("rolled"):
            line += f" segment={data.get('segment')}"
    print(line)
    return EXIT_OK


def _cmd_doctor(args: argparse.Namespace) -> int:
    from munin import doctor

    return int(doctor.main(_config(), as_json=bool(args.json)))


def _cmd_selftest(args: argparse.Namespace) -> int:
    from munin import selftest

    result = selftest.run_and_record()
    versions = ", ".join(f"{name} {version}" for name, version in result.versions.items())
    print(f"capture self-test: {'ok' if result.ok else 'FAIL'}  {result.detail}")
    print(f"toolchain: {versions}")
    return 0 if result.ok else 5


def _cmd_m365(args: argparse.Namespace) -> int:
    """Sign in, sign out, or look. Talks to Microsoft directly, never to munin-rec.

    ``login`` is the OAuth device-code flow: it prints a code and a URL, and
    waits while you enter the code in any browser. The refresh token goes to the
    desktop keyring; nothing is written to a file.
    """
    from datetime import timedelta

    from munin import m365
    from munin.config import load
    from munin.enrich import Enricher

    config = load()
    settings = config.m365
    if not (settings.tenant_id and settings.client_id):
        print(
            "[m365] tenant_id and client_id are not set in config.toml", file=sys.stderr
        )
        return EXIT_PRECONDITION
    graph = m365.Graph.from_settings(settings)

    if args.action == "login":
        if not m365.Keyring.available():
            print("secret-tool not found; install libsecret first", file=sys.stderr)
            return EXIT_PRECONDITION
        flow = graph.start_device_login()
        print(flow.get("message") or f"Open {flow['verification_uri']} and enter {flow['user_code']}")
        sys.stdout.flush()
        graph.finish_device_login(flow)
        print("signed in")
        if not settings.enabled:
            print("note: [m365] enabled is false, so munin does not use it yet")
        return EXIT_OK

    if args.action == "logout":
        graph.sign_out()
        print("signed out; the keyring entry is removed")
        return EXIT_OK

    if args.action == "refresh":
        enricher = Enricher(config, graph=graph)
        if not settings.enabled:
            print("[m365] enabled is false", file=sys.stderr)
            return EXIT_PRECONDITION
        if not enricher.refresh_calendar(force=True):
            print("calendar refresh failed; see munin.log", file=sys.stderr)
            return EXIT_ERROR
        # fall through to status

    events = m365.read_calendar(config.home, max_age=timedelta(days=3650))
    payload = {
        "enabled": settings.enabled,
        "signed_in": graph.signed_in(),
        "calendar": str(m365.calendar_path(config.home)),
        "events": len(events),
    }
    if args.json:
        _emit(payload)
    else:
        print(
            f"enabled: {str(payload['enabled']).lower()}  "
            f"signed in: {str(payload['signed_in']).lower()}  "
            f"cached events: {payload['events']}"
        )
    return EXIT_OK


def _cmd_setup(args: argparse.Namespace) -> int:
    from munin import setup

    return int(
        setup.main(
            _config(),
            non_interactive=bool(args.non_interactive),
            write_config_only=bool(args.write_default_config),
        )
    )


def _cmd_models(args: argparse.Namespace) -> int:
    from munin import models

    if args.action == "pull":
        return models.pull(_config(), only=args.only)
    report = models.status(_config())
    if args.json:
        _emit(report)
        return 0
    venv = report["venv"]
    print(f"venv: {venv['python']} ({'present' if venv['present'] else 'missing'})")
    for row in report["models"]:
        state = f"{row['bytes'] / 1e9:.1f} GB" if row["pulled"] else "not pulled"
        print(f"{row['language']}: {row['model']}  {state}  {row['path']}")
    return 0


def _cmd_daemon(args: argparse.Namespace) -> int:
    from munin import daemon

    passthrough: list[str] = []
    if args.verbose:
        passthrough.append("--verbose")
    return int(daemon.main(passthrough))


def _cmd_worker(args: argparse.Namespace) -> int:
    from munin import worker

    passthrough: list[str] = []
    if args.once:
        passthrough.append("--once")
    if args.interval is not None:
        passthrough += ["--interval", str(args.interval)]
    return int(worker.main(passthrough))


def _config() -> Any:
    """The config for ``doctor`` and ``setup``, or defaults if it will not parse.

    These are the two commands a user reaches for *because* the config is
    broken, so neither may refuse to run over it. ``doctor.check_config``
    re-reads the file itself and reports the parse error as a failing check
    (exit 5, which the plugin and the installer branch on); ``setup
    --write-default-config`` can then replace it. Refusing here turned both into
    a bare "failed: ... is not valid TOML" and exit 1, with no check output at
    all -- the one diagnosis the user needed, withheld.
    """
    from munin.config import Config, ConfigError
    from munin.daemon import load_config
    from munin.paths import munin_home

    try:
        return load_config()
    except ConfigError as exc:
        print(f"config: {exc}", file=sys.stderr)
        print("continuing with defaults; the check below has the detail", file=sys.stderr)
        return Config(home=munin_home())


_DISPATCH = {
    "start": _cmd_start,
    "stop": _cmd_stop,
    "discard": _cmd_discard,
    "split": _cmd_split,
    "skip": _cmd_skip,
    "toggle": _cmd_toggle,
    "status": _cmd_status,
    "list": _cmd_list,
    "mix": _cmd_mix,
    "event": _cmd_event,
    "doctor": _cmd_doctor,
    "selftest": _cmd_selftest,
    "setup": _cmd_setup,
    "m365": _cmd_m365,
    "models": _cmd_models,
    "daemon": _cmd_daemon,
    "worker": _cmd_worker,
}


def main(argv: list[str] | None = None) -> int:
    # A terminal that did not inherit the graphical session has no runtime dir
    # and no compositor signature; derive them, or every check below "finds
    # nothing" for a reason that has nothing to do with the install.
    prepare_session_environment()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return EXIT_USAGE

    handler = _DISPATCH[args.command]
    try:
        return handler(args)
    except DaemonUnreachable as exc:
        if args.command in ("start", "stop", "discard", "split", "toggle", "list", "event"):
            print(_START_HINT, file=sys.stderr)
        else:
            print(str(exc), file=sys.stderr)
        return EXIT_NO_DAEMON
    except IpcError as exc:
        print(f"{exc.code}: {exc}", file=sys.stderr)
        return _EXIT_FOR_CODE.get(exc.code, EXIT_ERROR)
    except KeyboardInterrupt:  # pragma: no cover
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 - a traceback is not a user interface
        print(f"munin {args.command} failed: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
