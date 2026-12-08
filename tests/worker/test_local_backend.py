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
    assert transcript.language in ("no", "en")
