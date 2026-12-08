"""``munin models``: the backend venv, the model files and the manifest.

Spec 15 named ``munin models pull``; the model-setup playbook was its manual
stand-in. This is the command. Everything it makes lives under the data root
(D18): the interpreter at ``~/munin/.venv`` and the weights under
``~/munin/models``, with ``manifest.json`` beside them saying what was pulled
and where. ``LocalBackend.available()`` reads the manifest and nothing else.

Only the CTranslate2 files of a repo are fetched. ``NbAiLab/nb-whisper-large``
also carries ~30 GB of PyTorch, Flax, ONNX and GGML weights that faster-whisper
never reads.

Network happens here and nowhere else in Munin: a one-time download from
Hugging Face. The worker runs with ``HF_HUB_OFFLINE=1``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from munin import paths
from munin.config import Config

__all__ = [
    "CT2_FILES",
    "FASTER_WHISPER_PIN",
    "STACK_PINS",
    "PYTHON_VERSION",
    "Manifest",
    "ManifestEntry",
    "MANIFEST_NAME",
    "ensure_venv",
    "pull",
    "read_manifest",
    "status",
    "write_manifest",
]

MANIFEST_NAME = "manifest.json"
# Verified against upstream 2026-09-15 (playbook) and re-checked 2026-10-27.
FASTER_WHISPER_PIN = "faster-whisper==1.2.1"
# PyAV 19 removed the ``metadata_errors`` keyword faster-whisper 1.2.1 passes
# to ``av.open``; an unpinned install fails on the first decode. Found live
# 2026-10-27, so the stack is a list of pins, not one.
STACK_PINS = (FASTER_WHISPER_PIN, "av<16")
PYTHON_VERSION = "3.12"
# What faster-whisper loads from a converted model directory, nothing more.
CT2_FILES = ("model.bin", "config.json", "vocabulary.json", "tokenizer.json", "preprocessor_config.json")


@dataclass(frozen=True)
class ManifestEntry:
    name: str
    path: str
    pulled_at: str
    bytes: int = 0


@dataclass
class Manifest:
    models: dict[str, ManifestEntry] = field(default_factory=dict)
    venv: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "venv": dict(self.venv),
            "models": {
                name: {"path": e.path, "pulled_at": e.pulled_at, "bytes": e.bytes}
                for name, e in self.models.items()
            },
        }


def manifest_path(models_dir: Path) -> Path:
    return models_dir / MANIFEST_NAME


def read_manifest(models_dir: Path) -> Manifest:
    """The manifest, or an empty one. Junk reads as empty: ``available()`` must
    never raise, and a half-written manifest means "not pulled"."""
    try:
        raw = json.loads(manifest_path(models_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Manifest()
    if not isinstance(raw, dict):
        return Manifest()
    manifest = Manifest(venv=dict(raw.get("venv") or {}))
    for name, entry in (raw.get("models") or {}).items():
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        manifest.models[name] = ManifestEntry(
            name=name,
            path=str(entry["path"]),
            pulled_at=str(entry.get("pulled_at", "")),
            bytes=int(entry.get("bytes") or 0),
        )
    return manifest


def write_manifest(models_dir: Path, manifest: Manifest) -> None:
    models_dir.mkdir(parents=True, exist_ok=True)
    target = manifest_path(models_dir)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def model_dir(models_dir: Path, repo_id: str) -> Path:
    """``~/munin/models/NbAiLab--nb-whisper-large``: one plain directory per
    repo, no Hugging Face cache symlinks to resolve."""
    return models_dir / repo_id.replace("/", "--")


# -- the venv ---------------------------------------------------------------


def ensure_venv(home: Path, *, out=sys.stdout) -> Path:
    """Create the backend venv and install the pinned stack. Idempotent."""
    venv = paths.backend_venv(home)
    python = venv / "bin" / "python"
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError(
            "uv is required to build the backend venv; install it from "
            "https://docs.astral.sh/uv/ and run `munin models pull` again"
        )
    if not python.exists():
        print(f"creating {venv} (Python {PYTHON_VERSION})", file=out)
        _run([uv, "venv", "--python", PYTHON_VERSION, str(venv)])
    print(f"installing {' '.join(STACK_PINS)} into {venv}", file=out)
    _run([uv, "pip", "install", "--python", str(python), *STACK_PINS])
    return python


# -- the models -------------------------------------------------------------

_DOWNLOAD = r"""
import sys
from huggingface_hub import snapshot_download
repo_id, local_dir = sys.argv[1], sys.argv[2]
patterns = sys.argv[3:]
path = snapshot_download(repo_id=repo_id, local_dir=local_dir, allow_patterns=patterns)
print(path)
"""


def pull_model(python: Path, models_dir: Path, repo_id: str, *, out=sys.stdout) -> ManifestEntry:
    target = model_dir(models_dir, repo_id)
    print(f"pulling {repo_id} -> {target}", file=out)
    env = {**os.environ, "HF_HOME": str(models_dir), "HF_HUB_ENABLE_HF_TRANSFER": "0"}
    _run([str(python), "-c", _DOWNLOAD, repo_id, str(target), *CT2_FILES], env=env)
    missing = [name for name in CT2_FILES if not (target / name).exists()]
    if missing:
        raise RuntimeError(f"{repo_id}: download finished without {', '.join(missing)}")
    size = sum((target / name).stat().st_size for name in CT2_FILES)
    return ManifestEntry(
        name=repo_id,
        path=str(target),
        pulled_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        bytes=size,
    )


def pull(config: Config, *, only: str | None = None, out=sys.stdout) -> int:
    """``munin models pull [--only no|en]``. Returns an exit code."""
    local = config.transcribe.local
    models_dir = paths.models_dir(config.home)
    wanted = {"no": local.model_no, "en": local.model_en}
    if only is not None:
        wanted = {only: wanted[only]}
    try:
        python = ensure_venv(config.home, out=out)
        manifest = read_manifest(models_dir)
        manifest.venv = {"python": str(python), "faster_whisper": FASTER_WHISPER_PIN.split("==")[1]}
        write_manifest(models_dir, manifest)
        for code, repo_id in wanted.items():
            entry = pull_model(python, models_dir, repo_id, out=out)
            manifest.models[repo_id] = entry
            # Written after every model so an interrupted pull keeps what landed.
            write_manifest(models_dir, manifest)
            print(f"{code}: {repo_id} ready ({entry.bytes / 1e9:.1f} GB)", file=out)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"munin models pull: {exc}", file=sys.stderr)
        return 1
    return 0


def status(config: Config) -> dict:
    """What ``munin models status`` prints, also as ``--json``."""
    local = config.transcribe.local
    models_dir = paths.models_dir(config.home)
    manifest = read_manifest(models_dir)
    python = paths.backend_venv(config.home) / "bin" / "python"
    rows = []
    for code, repo_id in (("no", local.model_no), ("en", local.model_en)):
        entry = manifest.models.get(repo_id)
        present = entry is not None and Path(entry.path).is_dir()
        rows.append(
            {
                "language": code,
                "model": repo_id,
                "pulled": present,
                "path": entry.path if entry else str(model_dir(models_dir, repo_id)),
                "bytes": entry.bytes if entry else 0,
                "pulled_at": entry.pulled_at if entry else None,
            }
        )
    return {
        "venv": {"python": str(python), "present": python.exists(), **manifest.venv},
        "models_dir": str(models_dir),
        "models": rows,
    }


def _run(argv: list[str], *, env: dict[str, str] | None = None) -> None:
    subprocess.run(argv, check=True, env=env)
