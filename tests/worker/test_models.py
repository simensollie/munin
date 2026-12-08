"""``munin models``: the manifest and the pull sequence, with the network faked."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from munin import models, paths
from munin.config import Config, LocalConfig, TranscribeConfig


def test_manifest_round_trips_and_junk_reads_as_empty(tmp_path):
    models_dir = tmp_path / "models"
    assert models.read_manifest(models_dir).models == {}
    manifest = models.Manifest(venv={"python": "/x"})
    manifest.models["a/b"] = models.ManifestEntry(name="a/b", path="/p", pulled_at="t", bytes=3)
    models.write_manifest(models_dir, manifest)
    again = models.read_manifest(models_dir)
    assert again.venv == {"python": "/x"}
    assert again.models["a/b"].path == "/p" and again.models["a/b"].bytes == 3
    (models_dir / "manifest.json").write_text("[]", encoding="utf-8")
    assert models.read_manifest(models_dir).models == {}


def test_model_dir_is_one_plain_directory_per_repo(tmp_path):
    assert models.model_dir(tmp_path, "NbAiLab/nb-whisper-large") == tmp_path / "NbAiLab--nb-whisper-large"


def test_pull_builds_the_venv_then_fetches_only_ct2_files(tmp_path, monkeypatch):
    config = Config(home=tmp_path, transcribe=TranscribeConfig(backend="local", local=LocalConfig()))
    calls: list[list[str]] = []

    def fake_run(argv, *, env=None):
        calls.append(list(argv))
        if argv[1:2] == ["venv"]:
            Path(argv[-1], "bin").mkdir(parents=True)
            Path(argv[-1], "bin", "python").write_text("", encoding="utf-8")
        if argv[1:3] == ["-c", models._DOWNLOAD]:
            assert env["HF_HOME"] == str(paths.models_dir(tmp_path))
            target = Path(argv[4])
            target.mkdir(parents=True, exist_ok=True)
            for name in argv[5:]:
                (target / name).write_bytes(b"x" * 10)

    monkeypatch.setattr(models, "_run", fake_run)
    monkeypatch.setattr(models.shutil, "which", lambda name: "/usr/bin/uv")

    assert models.pull(config, out=open("/dev/null", "w")) == 0

    assert calls[0][:3] == ["/usr/bin/uv", "venv", "--python"]
    assert calls[1][:4] == ["/usr/bin/uv", "pip", "install", "--python"]
    assert tuple(calls[1][-len(models.STACK_PINS):]) == models.STACK_PINS
    assert any(pin.startswith("av<") for pin in models.STACK_PINS)
    downloads = [c for c in calls if c[1:3] == ["-c", models._DOWNLOAD]]
    assert [c[3] for c in downloads] == ["NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3"]
    assert tuple(downloads[0][5:]) == models.CT2_FILES

    manifest = models.read_manifest(paths.models_dir(tmp_path))
    assert set(manifest.models) == {"NbAiLab/nb-whisper-large", "Systran/faster-whisper-large-v3"}
    assert manifest.models["NbAiLab/nb-whisper-large"].bytes == 50
    assert manifest.venv["faster_whisper"] == "1.2.1"

    report = models.status(config)
    assert all(row["pulled"] for row in report["models"])
    assert report["venv"]["present"] is True


def test_pull_only_one_language_and_a_missing_file_is_an_error(tmp_path, monkeypatch, capsys):
    config = Config(home=tmp_path, transcribe=TranscribeConfig(backend="local", local=LocalConfig()))

    def fake_run(argv, *, env=None):
        if argv[1:2] == ["venv"]:
            Path(argv[-1], "bin").mkdir(parents=True)
            Path(argv[-1], "bin", "python").write_text("", encoding="utf-8")
        if argv[1:3] == ["-c", models._DOWNLOAD]:
            Path(argv[4]).mkdir(parents=True, exist_ok=True)  # nothing downloaded

    monkeypatch.setattr(models, "_run", fake_run)
    monkeypatch.setattr(models.shutil, "which", lambda name: "/usr/bin/uv")
    assert models.pull(config, only="no", out=open("/dev/null", "w")) == 1
    assert "without model.bin" in capsys.readouterr().err
    assert models.read_manifest(paths.models_dir(tmp_path)).models == {}


def test_pull_without_uv_says_so(tmp_path, monkeypatch, capsys):
    config = Config(home=tmp_path)
    monkeypatch.setattr(models.shutil, "which", lambda name: None)
    assert models.pull(config, out=open("/dev/null", "w")) == 1
    assert "uv is required" in capsys.readouterr().err
