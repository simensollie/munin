"""``backends.local``: the subprocess protocol, readiness, and the job it builds.

The real runner needs faster-whisper and six gigabytes of weights, so these
tests substitute a script that speaks the same stdin/stdout/exit-code protocol.
``test_real_runner_transcribes_a_clip`` runs the genuine stack when
``MUNIN_REAL_MODELS=1`` and the models have been pulled.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from munin.backends import get_backend
from munin.backends.base import BackendUnavailable
from munin.backends.local import LocalBackend
from munin.config import Config, LocalConfig, TranscribeConfig
from munin.models import Manifest, ManifestEntry, write_manifest
from munin import paths
from munin.spool import Segment, Session

RESULT = {
    "language": "no",
    "language_probability": 0.98,
    "model": "NbAiLab/nb-whisper-large",
    "device": "cpu",
    "compute_type": "int8",
    "tracks": {
        "mic": [{"start": 0.0, "end": 2.0, "text": "Hei, hører dere meg?",
                 "words": [{"start": 0.0, "end": 0.4, "word": " Hei,", "probability": 0.9}]}],
        "app": [{"start": 2.5, "end": 4.0, "text": "Ja, vi hører deg.", "words": []}],
    },
    "timings": {"load_seconds": 1.0, "asr_seconds": 2.0},
}


def _config(home: Path, **local) -> Config:
    return Config(home=home, transcribe=TranscribeConfig(backend="local", local=LocalConfig(**local)))


def _pulled(home: Path, *names: str) -> None:
    models_dir = paths.models_dir(home)
    manifest = Manifest()
    for name in names:
        path = models_dir / name.replace("/", "--")
        path.mkdir(parents=True, exist_ok=True)
        manifest.models[name] = ManifestEntry(name=name, path=str(path), pulled_at="2026-10-27T09:00:00+00:00", bytes=1)
    write_manifest(models_dir, manifest)


def _runner(tmp_path: Path, body: str) -> list[str]:
    script = tmp_path / "fake_runner.py"
    script.write_text("import json, sys\n" + body, encoding="utf-8")
    return [sys.executable, str(script)]


def _session(tmp_path: Path, *segments: tuple[int, float | None]) -> Session:
    directory = tmp_path / "2026-10-27T0900-weekly"
    directory.mkdir(parents=True, exist_ok=True)
    started = datetime(2026, 10, 27, 9, 0, tzinfo=timezone.utc)
    segs = []
    for index, duration in segments or ((1, 120.0),):
        mic, app = ("mic.opus", "app.opus") if index == 1 else (f"mic.{index:03d}.opus", f"app.{index:03d}.opus")
        (directory / mic).write_bytes(b"")
        (directory / app).write_bytes(b"")
        segs.append(Segment(index=index, mic=mic, app=app, started_at=started, duration_seconds=duration))
    return Session(id=directory.name, directory=directory, state="pending", title="Weekly",
                   slug="weekly", source="adhoc", platform="linux", segments=segs)


# -- readiness ---------------------------------------------------------------


def test_not_available_until_venv_and_models_exist(tmp_path):
    backend = LocalBackend(_config(tmp_path))
    assert backend.available() is False
    reasons = backend.missing()
    assert any("venv" in r for r in reasons)
    assert any("nb-whisper-large" in r for r in reasons)
    assert any("faster-whisper-large-v3" in r for r in reasons)


def test_a_fixed_language_needs_only_its_model(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large")
    backend = LocalBackend(_config(tmp_path, language="no"), runner=["true"])
    assert backend.needed_languages() == ("no",)
    assert backend.available() is True
    both = LocalBackend(_config(tmp_path), runner=["true"])
    assert both.available() is False


def test_available_never_raises_on_a_broken_manifest(tmp_path):
    models_dir = paths.models_dir(tmp_path)
    models_dir.mkdir(parents=True)
    (models_dir / "manifest.json").write_text("{not json", encoding="utf-8")
    assert LocalBackend(_config(tmp_path)).available() is False


# -- the job -----------------------------------------------------------------


def test_job_offsets_segments_by_the_audio_before_them(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    backend = LocalBackend(_config(tmp_path, cpu_threads=4), runner=["true"])
    session = _session(tmp_path, (1, 600.0), (2, None), (3, 30.0))
    job = backend.build_job(session)
    assert [s["offset"] for s in job["segments"]] == [0.0, 600.0, 600.0]
    assert job["segments"][1]["duration"] is None
    assert job["segments"][2]["mic"].endswith("mic.003.opus")
    assert job["models"]["no"]["name"] == "NbAiLab/nb-whisper-large"
    assert job["models"]["en"]["path"].endswith("Systran--faster-whisper-large-v3")
    assert job["cpu_threads"] == 4 and job["beam_size"] == 5 and job["nice"] == 10


# -- the protocol ------------------------------------------------------------


def test_a_result_becomes_a_merged_transcript(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    runner = _runner(tmp_path, f"""
job = json.load(sys.stdin)
assert job["segments"][0]["mic"].endswith("mic.opus")
sys.stderr.write("local-runner: loading\\n")
json.dump({json.dumps(RESULT)}, sys.stdout)
""")
    backend = LocalBackend(_config(tmp_path), runner=runner)
    transcript = backend.transcribe(_session(tmp_path))
    assert transcript.backend == "local"
    assert transcript.language == "no"
    assert transcript.model == "NbAiLab/nb-whisper-large"
    assert [(s.speaker, s.text) for s in transcript.segments] == [
        ("You", "Hei, hører dere meg?"), ("Meeting", "Ja, vi hører deg."),
    ]
    assert transcript.words == [{"start": 0.0, "end": 0.4, "word": " Hei,", "probability": 0.9, "speaker": "You"}]


def test_the_runner_sees_an_offline_hf_home_under_the_data_root(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    runner = _runner(tmp_path, """
import os
assert os.environ["HF_HUB_OFFLINE"] == "1", os.environ.get("HF_HUB_OFFLINE")
assert os.environ["HF_HOME"].endswith("/models"), os.environ["HF_HOME"]
json.dump({"language": "en", "model": "m", "tracks": {"mic": [], "app": []}}, sys.stdout)
""")
    transcript = LocalBackend(_config(tmp_path), runner=runner).transcribe(_session(tmp_path))
    assert transcript.segments == []


def test_exit_code_2_keeps_the_session_pending(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    runner = _runner(tmp_path, """
sys.stderr.write("local-runner: unavailable: model for 'no' is not on disk\\n")
sys.exit(2)
""")
    with pytest.raises(BackendUnavailable) as excinfo:
        LocalBackend(_config(tmp_path), runner=runner).transcribe(_session(tmp_path))
    assert "not on disk" in excinfo.value.reason


def test_any_other_exit_code_is_a_failure(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    runner = _runner(tmp_path, 'sys.stderr.write("Traceback: boom\\n"); sys.exit(1)')
    with pytest.raises(RuntimeError, match="exited 1: Traceback: boom"):
        LocalBackend(_config(tmp_path), runner=runner).transcribe(_session(tmp_path))


def test_an_unstartable_runner_is_unavailable_not_failed(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    backend = LocalBackend(_config(tmp_path), runner=[str(tmp_path / "no-such-python")])
    with pytest.raises(BackendUnavailable):
        backend.transcribe(_session(tmp_path))


def test_registry_hands_the_backend_its_config(tmp_path):
    backend = get_backend("local", _config(tmp_path, language="en"))
    assert isinstance(backend, LocalBackend)
    assert backend.needed_languages() == ("en",)
    # The frozen one-argument form still exists.
    assert get_backend("none").name == "none"


# -- language, style prompt, gaps --------------------------------------------


def test_a_third_language_is_transcribed_in_that_language():
    """Forcing ``en`` onto Swedish audio makes Whisper translate it."""
    from munin.backends import local_runner

    assert local_runner.route("sv", 0.93) == ("en", "sv")
    assert local_runner.route("en", 0.99) == ("en", "en")
    assert local_runner.route("no", 0.97) == ("no", "no")
    # Whisper tells bokmål and nynorsk apart; the Norwegian model takes both.
    assert local_runner.route("nn", 0.80) == ("no", "no")


def test_a_weak_third_language_vote_falls_back_to_english():
    from munin.backends import local_runner

    assert local_runner.route("cy", 0.21) == ("en", "en")
    assert local_runner.route("no", 0.21) == ("no", "no")


def test_the_job_carries_a_style_prompt_per_language_only_when_asked(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    session = _session(tmp_path, (1, 10.0))

    # Off by default: it costs words on real audio (see STYLE_PROMPTS).
    assert LocalBackend(_config(tmp_path), runner=["true"]).build_job(session)["hotwords"] == {}

    job = LocalBackend(_config(tmp_path, style_prompt=True), runner=["true"]).build_job(session)
    assert set(job["hotwords"]) == {"no", "en"}
    # The point of the prompt is its casing and punctuation.
    assert all(p[0].isupper() and p.endswith(".") and "," in p for p in job["hotwords"].values())


def test_each_model_is_told_how_to_decode(tmp_path):
    """nb-whisper loses speech in Whisper's sequential loop; large-v3 loses it chunked."""
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    session = _session(tmp_path, (1, 10.0))

    models = LocalBackend(_config(tmp_path), runner=["true"]).build_job(session)["models"]
    assert (models["no"]["decode"], models["en"]["decode"]) == ("chunked", "sequential")

    swapped = _config(tmp_path, decode_no="sequential", decode_en="chunked")
    models = LocalBackend(swapped, runner=["true"]).build_job(session)["models"]
    assert (models["no"]["decode"], models["en"]["decode"]) == ("sequential", "chunked")


def test_the_runner_decodes_the_way_the_job_says():
    from munin.backends import local_runner

    class Word:
        start, end, word, probability = 1.0, 1.5, " hei", 0.9

    class Row:
        start, end, text, words = 1.0, 1.5, " hei", [Word()]

    class Model:
        def transcribe(self, audio, **kwargs):
            self.kwargs = kwargs
            return [Row()], None

    model = Model()
    rows = local_runner.transcribe_track(model, [0.0], language="en", beam_size=5, offset=60.0)
    assert model.kwargs["vad_filter"] is True and model.kwargs["condition_on_previous_text"] is False
    assert rows == [{"start": 61.0, "end": 61.5, "text": "hei",
                     "words": [{"start": 61.0, "end": 61.5, "word": " hei", "probability": 0.9}]}]


# -- holes and their repair --------------------------------------------------


def test_a_hole_is_speech_with_no_word_near_it():
    from munin.backends.local_runner import find_holes

    speech = [(0.0, 60.0)]
    # Words up to 10 s and from 40 s: the hole is what is left once each word
    # has covered 1.5 s either side of itself.
    words = [(0.0, 10.0), (40.0, 60.0)]
    assert find_holes(speech, words) == [(11.5, 38.5)]
    # A pause the words nearly span is not a hole.
    assert find_holes(speech, [(0.0, 28.0), (35.0, 60.0)]) == []
    # Silence between two speech intervals is never a hole, however long.
    assert find_holes([(0.0, 5.0), (100.0, 104.0)], [(0.0, 5.0), (100.0, 104.0)]) == []
    # Speech nobody transcribed at all is one.
    assert find_holes([(20.0, 30.0)], []) == [(20.0, 30.0)]
    assert find_holes([(20.0, 24.0)], []) == []


class _Word:
    def __init__(self, start, end, word):
        self.start, self.end, self.word, self.probability = start, end, word, 0.8


class _Row:
    def __init__(self, *words):
        self.words = list(words)
        self.text = "".join(w.word for w in words)


class _Model:
    """Returns the same rows for whatever slice it is handed, and remembers the slice."""

    def __init__(self, *rows):
        self.rows, self.calls = rows, []

    def transcribe(self, audio, **kwargs):
        self.calls.append((len(audio), kwargs))
        return list(self.rows), None


def test_a_hole_is_decoded_again_and_lands_where_it_was_spoken():
    from munin.backends import local_runner

    rate = local_runner.SAMPLE_RATE
    audio = [0.0] * (60 * rate)
    have = [{"start": 100.0, "end": 110.0, "text": "før",
             "words": [{"start": 100.0, "end": 110.0, "word": " før", "probability": 0.9}]}]
    model = _Model(_Row(_Word(2.0, 2.5, " nå"), _Word(2.5, 3.0, " igjen")))

    added, report = local_runner.repair_holes(
        model, audio, have, [(0.0, 30.0)], language="no", beam_size=5, offset=100.0
    )

    # The hole is 11.5..30 s of this segment; it is decoded from one pad before it.
    (length, kwargs), = model.calls
    assert length == int((30.0 + 1.5 - 10.0) * rate)
    assert kwargs["vad_filter"] is False and kwargs["language"] == "no"
    assert [(u["start"], u["end"], u["text"], u["repaired"]) for u in added] == [(112.0, 113.0, "nå igjen", True)]
    assert report == [{"start": 111.5, "end": 130.0, "words": 2}]


def test_a_repair_that_finds_nothing_adds_nothing_and_still_reports_the_hole():
    from munin.backends import local_runner

    audio = [0.0] * (20 * local_runner.SAMPLE_RATE)
    added, report = local_runner.repair_holes(
        _Model(_Row()), audio, [], [(0.0, 20.0)], language="no", beam_size=5, offset=0.0
    )
    assert added == [] and report == [{"start": 0.0, "end": 20.0, "words": 0}]


def test_no_holes_means_the_model_is_not_asked_again():
    from munin.backends import local_runner

    model = _Model()
    have = [{"start": 0.0, "end": 10.0, "text": "x",
             "words": [{"start": 0.0, "end": 10.0, "word": " x", "probability": 0.9}]}]
    assert local_runner.repair_holes(
        model, [0.0] * 160000, have, [(0.0, 10.0)], language="en", beam_size=5, offset=0.0
    ) == ([], [])
    assert model.calls == []


def test_the_job_asks_for_repair_unless_turned_off(tmp_path):
    _pulled(tmp_path, "NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3")
    session = _session(tmp_path, (1, 10.0))
    assert LocalBackend(_config(tmp_path), runner=["true"]).build_job(session)["repair"] is True
    off = LocalBackend(_config(tmp_path, repair_holes=False), runner=["true"])
    assert off.build_job(session)["repair"] is False


def test_the_detected_language_and_its_probability_reach_the_transcript(tmp_path):
    backend = LocalBackend(_config(tmp_path), runner=["true"])
    transcript = backend.to_transcript({**RESULT, "language": "sv", "language_probability": 0.93})
    assert (transcript.language, transcript.language_probability) == ("sv", 0.93)
    assert backend.to_transcript({"tracks": {}}).language_probability is None


def test_an_utterance_spanning_a_silence_becomes_two_rows(tmp_path):
    word = lambda at, text: {"start": at, "end": at + 0.4, "word": " " + text, "probability": 0.9}  # noqa: E731
    result = {**RESULT, "tracks": {"mic": [], "app": [{
        "start": 10.0, "end": 191.0, "text": "before after",
        "words": [word(10.0, "before"), word(190.0, "after")],
    }]}}
    transcript = LocalBackend(_config(tmp_path), runner=["true"]).to_transcript(result)
    assert [(s.start, s.end, s.text) for s in transcript.segments] == [
        (10.0, 10.4, "before"), (190.0, 191.0, "after"),
    ]


# -- the real thing, opt-in --------------------------------------------------


@pytest.mark.skipif(os.environ.get("MUNIN_REAL_MODELS") != "1", reason="set MUNIN_REAL_MODELS=1")
def test_real_runner_transcribes_a_clip(tmp_path, two_track):
    """Needs `munin models pull` done on this machine and a clip at
    $MUNIN_REAL_CLIP (mono, any format ffmpeg reads). Sine tones say nothing."""
    from munin.config import load

    config = load()
    backend = LocalBackend(config)
    assert backend.available(), backend.missing()
    clip = os.environ.get("MUNIN_REAL_CLIP")
    if not clip:
        pytest.skip("set MUNIN_REAL_CLIP to a speech clip")
    session = _session(tmp_path)
    (session.directory / "mic.opus").write_bytes(Path(clip).read_bytes())
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "anullsrc=r=48000:cl=mono", "-t", "2", "-c:a", "libopus",
                    str(session.directory / "app.opus")], check=True)
    transcript = backend.transcribe(session)
    assert transcript.segments, "no text came back"
    assert transcript.language
