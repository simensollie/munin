"""The ``local`` backend: faster-whisper on this machine, in its own process.

See docs/superpowers/specs/2026-10-27-local-backend-v1.md. This module is
stdlib-only like the rest of Munin (D23): it writes a job to
:mod:`munin.backends.local_runner` running under the backend venv's
interpreter, reads the result, and merges the two tracks into one transcript
(:mod:`munin.pipeline.merge`).

``available()`` is the cheap, honest check the worker needs (contracts 16.2):
the venv's interpreter exists and the models the job would use are in the
manifest ``munin models pull`` writes. No subprocess is started to answer it.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

from munin import models as model_store
from munin import paths
from munin.backends.base import BackendUnavailable, Transcript
from munin.capture.base import SessionRef
from munin.config import Config
from munin.pipeline.merge import TrackUtterance, merge_tracks, split_on_gaps

__all__ = ["LocalBackend", "RUNNER_NICE", "STYLE_PROMPTS"]

log = logging.getLogger("munin.backends.local")

RUNNER_NICE = 10
EXIT_UNAVAILABLE = 2
NORWEGIAN = "no"
ENGLISH = "en"

# What the runner hands Whisper as ``hotwords`` for every window when
# ``style_prompt`` is on: one cased, punctuated sentence per language, so the
# far-end track is written the same way. Only for the languages we have a
# sentence in; an English prompt in front of Swedish audio is an invitation to
# translate.
#
# Off by default, and measured, not guessed: on two real sessions (2026-12-09)
# it took capitalised far-end rows from 6 % to 50 %, and it cost 11-25 % of the
# words on *both* tracks, with whole minutes thinned out and the sentence
# itself written into the transcript two or three times. A run without it
# reproduced the old word counts to within two. Anything else that goes through
# ``hotwords`` (the glossary's decode-time terms, spec 7.3) has to be measured
# for the same loss before it ships.
STYLE_PROMPTS = {
    ENGLISH: "Okay, let's get started. Thanks, everyone, for joining today.",
    NORWEGIAN: "Ok, da setter vi i gang. Takk for at dere kunne komme i dag.",
}


class LocalBackend:
    name = "local"

    def __init__(self, config: Config, *, runner: list[str] | None = None) -> None:
        self.config = config
        self.local = config.transcribe.local
        self.home = config.home
        # Tests substitute a script that speaks the same protocol.
        self._runner = runner

    # -- readiness ---------------------------------------------------------

    def needed_languages(self) -> tuple[str, ...]:
        """Which models a job would load: both unless the language is fixed."""
        if self.local.language == NORWEGIAN:
            return (NORWEGIAN,)
        if self.local.language == ENGLISH:
            return (ENGLISH,)
        return (ENGLISH, NORWEGIAN)

    def model_names(self) -> dict[str, str]:
        return {NORWEGIAN: self.local.model_no, ENGLISH: self.local.model_en}

    def missing(self) -> list[str]:
        """Human-readable reasons this backend cannot run yet. Empty when ready."""
        reasons: list[str] = []
        if self._runner is None and not self.python().exists():
            reasons.append(f"backend venv missing: {self.python()} (run `munin models pull`)")
        manifest = model_store.read_manifest(paths.models_dir(self.home))
        names = self.model_names()
        for code in self.needed_languages():
            entry = manifest.models.get(names[code])
            if entry is None or not Path(entry.path).is_dir():
                reasons.append(f"model {names[code]!r} not pulled (run `munin models pull`)")
        return reasons

    def available(self) -> bool:
        try:
            return not self.missing()
        except Exception:  # noqa: BLE001 - "never raises" is the contract
            return False

    def python(self) -> Path:
        return paths.backend_venv(self.home) / "bin" / "python"

    def command(self) -> list[str]:
        if self._runner is not None:
            return list(self._runner)
        runner = Path(__file__).with_name("local_runner.py")
        return [str(self.python()), str(runner)]

    # -- the job -----------------------------------------------------------

    def build_job(self, session: SessionRef) -> dict:
        manifest = model_store.read_manifest(paths.models_dir(self.home))
        names = self.model_names()
        decodes = {NORWEGIAN: self.local.decode_no, ENGLISH: self.local.decode_en}
        models = {}
        for code in self.needed_languages():
            entry = manifest.models.get(names[code])
            if entry is None:
                raise BackendUnavailable(f"model {names[code]!r} not pulled")
            models[code] = {"name": names[code], "path": entry.path, "decode": decodes[code]}
        segments = []
        offset = 0.0
        directory = Path(session.directory)
        for segment in sorted(getattr(session, "segments", []), key=lambda s: s.index):
            duration = segment.duration_seconds
            segments.append(
                {
                    "index": segment.index,
                    "mic": str(directory / segment.mic),
                    "app": str(directory / segment.app),
                    "offset": offset,
                    "duration": duration,
                }
            )
            # contracts 10: segment k starts where the audio of 1..k-1 ends.
            offset += float(duration or 0.0)
        if not segments:
            raise RuntimeError(f"session {session.id} has no segments to transcribe")
        return {
            "segments": segments,
            "models": models,
            "language": self.local.language,
            "hotwords": dict(STYLE_PROMPTS) if self.local.style_prompt else {},
            "repair": self.local.repair_holes,
            "device": self.local.device,
            "compute_type": self.local.compute_type,
            "cpu_threads": self.local.cpu_threads,
            "beam_size": self.local.beam_size,
            "nice": RUNNER_NICE,
        }

    def transcribe(self, session: SessionRef) -> Transcript:
        reasons = self.missing()
        if reasons:
            raise BackendUnavailable("; ".join(reasons))
        job = self.build_job(session)
        env = {
            **os.environ,
            "HF_HOME": str(paths.models_dir(self.home)),
            "HF_HUB_OFFLINE": "1",
            "PYTHONUNBUFFERED": "1",
        }
        command = self.command()
        log.info("transcribing %s with %s", session.id, " ".join(command))
        try:
            proc = subprocess.run(
                command,
                input=json.dumps(job),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
        except OSError as exc:
            raise BackendUnavailable(f"could not start the backend runner: {exc}") from exc
        for line in proc.stderr.splitlines():
            log.info("%s", line)
        if proc.returncode == EXIT_UNAVAILABLE:
            raise BackendUnavailable(_last_line(proc.stderr) or "backend runner unavailable")
        if proc.returncode != 0:
            raise RuntimeError(
                f"backend runner exited {proc.returncode}: {_last_line(proc.stderr)}"
            )
        try:
            result = json.loads(proc.stdout)
        except ValueError as exc:
            raise RuntimeError(f"backend runner wrote no result: {exc}") from exc
        return self.to_transcript(result)

    def to_transcript(self, result: dict) -> Transcript:
        tracks = result.get("tracks") or {}
        mic = split_on_gaps(_utterance(u) for u in tracks.get("mic", []))
        app = split_on_gaps(_utterance(u) for u in tracks.get("app", []))
        segments, words = merge_tracks(mic, app)
        repairs = result.get("repairs") or []
        if repairs:
            log.info(
                "repaired %d holes (%d words): %s", len(repairs),
                sum(int(r.get("words") or 0) for r in repairs),
                ", ".join(f"{r.get('track')} {float(r.get('start') or 0):.0f}-{float(r.get('end') or 0):.0f} s" for r in repairs),
            )
        probability = result.get("language_probability")
        return Transcript(
            segments=segments,
            language=result.get("language"),
            language_probability=float(probability) if probability is not None else None,
            backend=self.name,
            model=result.get("model"),
            words=words,
        )


def _utterance(raw: dict) -> TrackUtterance:
    return TrackUtterance(
        start=float(raw["start"]),
        end=float(raw["end"]),
        text=str(raw.get("text", "")).strip(),
        words=tuple(raw.get("words") or ()),
    )


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1].removeprefix("local-runner: ") if lines else ""
