"""The capture self-test: when it runs, what it accepts, and what it reports.

The audio itself is not exercised here (that needs a live PipeWire); these
pin the judgement and the "has the toolchain changed" logic around it. Set
``MUNIN_LIVE_AUDIO=1`` to also run the real thing.
"""

from __future__ import annotations

import os

import pytest

from munin import selftest
from munin.audiocheck import TrackLevels
from munin.selftest import SelfTestResult

V1 = {"pipewire": "1.6.9", "wireplumber": "0.5.18", "ffmpeg": "9.0.2"}
V2 = {"pipewire": "1.6.12", "wireplumber": "0.5.19", "ffmpeg": "9.1"}


def _result(ok: bool, versions=V2) -> SelfTestResult:
    return SelfTestResult(ok=ok, detail="detail", versions=dict(versions), at="2026-12-23T10:00:00+01:00")


# -- the judgement ---------------------------------------------------------------


def test_a_clean_tone_passes():
    ok, detail = selftest.evaluate(TrackLevels(mean_db=-23.0, high_db=-23.0))
    assert ok
    assert "1000 Hz" in detail


def test_byte_swapped_noise_fails_and_says_mis_framed():
    # What 2026-12-16 produced: loud overall, almost nothing in the tone's band.
    ok, detail = selftest.evaluate(TrackLevels(mean_db=-12.0, high_db=-47.0))
    assert not ok
    assert "mis-framed" in detail


def test_silence_fails_and_says_silent():
    ok, detail = selftest.evaluate(TrackLevels(mean_db=-91.0, high_db=-91.0))
    assert not ok
    assert "silent" in detail


def test_the_level_measured_with_the_old_command_fails():
    # Measured 2026-12-23 by running the test without --raw.
    ok, detail = selftest.evaluate(TrackLevels(mean_db=-11.0, high_db=-31.0))
    assert not ok
    assert "mis-framed" in detail


def test_an_unreadable_recording_fails():
    assert selftest.evaluate(None)[0] is False


# -- when it is needed -----------------------------------------------------------


def test_needed_when_never_run_when_failed_and_when_a_version_moved():
    assert selftest.needed(V2, None)
    assert selftest.needed(V2, _result(False))
    assert selftest.needed(V2, _result(True, V1))
    assert not selftest.needed(V2, _result(True, V2))


def test_the_record_round_trips_and_a_broken_one_reads_as_never_run(tmp_path):
    path = tmp_path / "munin" / "selftest.json"
    selftest.save_record(_result(True), path)
    assert selftest.load_record(path) == _result(True)
    path.write_text("{not json", encoding="utf-8")
    assert selftest.load_record(path) is None
    assert selftest.load_record(tmp_path / "absent.json") is None


def test_the_record_lives_in_the_cache_directory():
    assert selftest.record_path({"XDG_CACHE_HOME": "/c"}).as_posix() == "/c/munin/selftest.json"
    assert selftest.record_path({"HOME": "/h"}).as_posix() == "/h/.cache/munin/selftest.json"


# -- the check the daemon runs at start --------------------------------------------


def _check(tmp_path, runner, *, versions=V2, busy=lambda: False):
    sent, slept = [], []
    result = selftest.check_if_changed(
        notifier=lambda n: sent.append(n) or True,
        busy=busy,
        runner=runner,
        versions=lambda: dict(versions),
        path=tmp_path / "selftest.json",
        sleep=slept.append,
    )
    return result, sent, slept


def test_an_unchanged_toolchain_is_not_tested_again(tmp_path):
    selftest.save_record(_result(True), tmp_path / "selftest.json")
    calls = []
    result, sent, _ = _check(tmp_path, lambda: calls.append(1) or _result(True))
    assert result is None and calls == [] and sent == []


def test_an_update_runs_the_test_and_a_pass_is_recorded_quietly(tmp_path):
    selftest.save_record(_result(True, V1), tmp_path / "selftest.json")
    result, sent, _ = _check(tmp_path, lambda: _result(True))
    assert result.ok and sent == []
    assert selftest.load_record(tmp_path / "selftest.json").versions == V2


def test_a_failure_after_an_update_notifies_once_after_retrying(tmp_path):
    calls = []
    result, sent, slept = _check(tmp_path, lambda: calls.append(1) or _result(False))
    assert not result.ok
    assert len(calls) == selftest.ATTEMPTS
    assert len(slept) == selftest.ATTEMPTS - 1
    assert len(sent) == 1
    assert sent[0].urgency == "critical" and "munin selftest" in sent[0].body
    # Recorded as failed, so doctor shows it and the next start tests again.
    assert selftest.load_record(tmp_path / "selftest.json").ok is False


def test_a_slow_audio_server_at_login_is_not_reported_as_broken(tmp_path):
    outcomes = iter([_result(False), _result(True)])
    result, sent, _ = _check(tmp_path, lambda: next(outcomes))
    assert result.ok and sent == []


def test_it_waits_for_a_recording_in_progress(tmp_path):
    state = iter([True, True, False])
    result, _, slept = _check(tmp_path, lambda: _result(True), busy=lambda: next(state))
    assert result.ok and len(slept) == 2


# -- the real thing, on request -----------------------------------------------------


@pytest.mark.skipif(os.environ.get("MUNIN_LIVE_AUDIO") != "1", reason="set MUNIN_LIVE_AUDIO=1")
def test_live_capture_path_carries_a_tone():
    result = selftest.run()
    assert result.ok, result.detail


# -- what doctor says about it ------------------------------------------------------


class _Env:
    """The two things the doctor check reads: the environment and the versions."""

    def __init__(self, cache, versions):
        self.env = {"XDG_CACHE_HOME": str(cache)}
        self._versions = versions

    def toolchain_versions(self):
        return dict(self._versions)


def _doctor(tmp_path, record, versions=V2):
    from munin.doctor import check_capture_selftest

    if record is not None:
        selftest.save_record(record, selftest.record_path({"XDG_CACHE_HOME": str(tmp_path)}))
    return check_capture_selftest(_Env(tmp_path, versions))


def test_doctor_warns_when_the_test_never_ran(tmp_path):
    assert _doctor(tmp_path, None).status == "warn"


def test_doctor_is_ok_for_the_versions_that_passed(tmp_path):
    result = _doctor(tmp_path, _result(True))
    assert result.status == "ok" and "pipewire 1.6.12" in result.detail


def test_doctor_warns_when_the_toolchain_moved_since_the_pass(tmp_path):
    # The state doctor was blind to on 2026-12-16: green tools, unproven pipe.
    result = _doctor(tmp_path, _result(True, V1))
    assert result.status == "warn" and "munin selftest" in result.detail


def test_doctor_fails_on_a_recorded_failure(tmp_path):
    assert _doctor(tmp_path, _result(False)).status == "fail"
