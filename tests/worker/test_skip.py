"""``munin skip``: sessions the user does not want transcribed here.

Added 2026-10-28 with the ``local`` backend: 54 sessions sat ``pending`` after
being transcribed in another tool, and flipping ``backend = "local"`` would
have spent a working day of CPU on them. ``skipped`` is terminal, keeps the
audio and the record, and takes the session out of the worker's sweep.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

import pytest

from munin import cli
from munin import config as config_module
from munin.mixdown import SKIP_STATES
from munin.spool import TERMINAL, Session, Spool, StateError, read_session
from munin.worker import Worker

OSLO = ZoneInfo("Europe/Oslo")
WHEN = datetime(2026, 9, 14, 13, 25, 7, tzinfo=OSLO)


class _Usage(NamedTuple):
    total: int
    used: int
    free: int


@pytest.fixture()
def spool(munin_home: Path, monkeypatch: pytest.MonkeyPatch) -> Spool:
    gib = 1024**3
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: _Usage(500 * gib, 100 * gib, 400 * gib))
    return Spool(config_module.load())


def _session(spool: Spool, *, title: str, when: datetime, state: str = "pending") -> Session:
    session = spool.create(title=title, source="adhoc", now=when)
    spool.add_segment(session, 1, started_at=when)
    stopped = when + timedelta(minutes=20)
    spool.complete_segment(session, 1, stopped_at=stopped, duration_seconds=1200.0)
    session.transition("ending", by="munin-rec")
    session.transition("captured", by="munin-rec", stopped_at=stopped)
    spool.link_inbox(session)
    if state == "pending":
        session.transition("pending", by="munin-work", pending_reason="no transcription backend configured")
    elif state == "failed":
        session.transition("pending", by="munin-work")
        session.transition("failed", by="munin-work", error={"code": "internal", "message": "x", "at": "now"})
    return session


def test_skipped_is_terminal_and_outside_every_sweep() -> None:
    assert "skipped" in TERMINAL
    assert "skipped" in SKIP_STATES


def test_skip_by_id_is_a_dry_run_without_yes(spool: Spool, capsys) -> None:
    session = _session(spool, title="Weekly quality sync", when=WHEN)

    assert cli.main(["skip", session.id, "--reason", "transcribed elsewhere"]) == cli.EXIT_OK

    out = capsys.readouterr().out
    assert session.id in out and "would be skipped; add --yes" in out
    assert read_session(session.directory).state == "pending"
    assert spool.queue_depth() == 1


def test_skip_by_id_moves_it_out_of_the_queue_and_keeps_audio(spool: Spool, capsys) -> None:
    session = _session(spool, title="Weekly quality sync", when=WHEN)
    (session.directory / "mic.opus").write_bytes(b"x")

    code = cli.main(["skip", session.id, "--reason", "transcribed in another tool", "--yes"])

    assert code == cli.EXIT_OK
    on_disk = read_session(session.directory)
    assert on_disk.state == "skipped"
    assert on_disk.history[-1]["by"] == "munin"
    assert on_disk.history[-1]["note"] == "skipped: transcribed in another tool"
    assert (session.directory / "mic.opus").exists()
    assert spool.queue_depth() == 0
    assert "skipped: 1 session(s), audio kept" in capsys.readouterr().out
    # Terminal: the worker's sweep and a second skip both leave it alone.
    assert Worker(config_module.load()).drain() == 0
    with pytest.raises(StateError):
        on_disk.transition("skipped", by="munin")


def test_skip_before_a_day_takes_older_pending_but_not_newer_or_failed(spool: Spool, capsys) -> None:
    old = _session(spool, title="Old pending", when=WHEN)
    # ``failed`` is terminal already and outside the sweep: not the CLI's to move.
    old_failed = _session(spool, title="Old failed", when=WHEN + timedelta(days=1), state="failed")
    new = _session(spool, title="New pending", when=datetime(2026, 10, 28, 10, 15, tzinfo=OSLO))

    code = cli.main(["skip", "--before", "2026-10-28", "--reason", "transcribed elsewhere", "--yes"])

    assert code == cli.EXIT_OK
    assert read_session(old.directory).state == "skipped"
    assert read_session(old_failed.directory).state == "failed"
    assert read_session(new.directory).state == "pending"
    out = capsys.readouterr().out
    assert "Old pending" in out and "Old failed" not in out and "New pending" not in out


def test_skip_refuses_a_done_session_and_a_bad_date(spool: Spool, capsys) -> None:
    session = _session(spool, title="Weekly quality sync", when=WHEN)
    session.transition("transcribing", by="munin-work")
    session.transition("done", by="munin-work")

    assert cli.main(["skip", session.id, "--reason", "x", "--yes"]) == cli.EXIT_PRECONDITION
    assert "is done" in capsys.readouterr().err
    assert cli.main(["skip", "--before", "yesterday", "--reason", "x"]) == cli.EXIT_USAGE
    assert cli.main(["skip", "--reason", "x"]) == cli.EXIT_USAGE
    assert read_session(session.directory).state == "done"
