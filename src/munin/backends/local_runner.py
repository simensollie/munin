"""The model side of the ``local`` backend. Runs in ``~/munin/.venv``, never in
``munin-work`` (D23).

Standalone on purpose: this file imports nothing from ``munin`` so the backend
venv needs only the model stack. ``munin.backends.local`` starts it as
``<venv>/bin/python local_runner.py``, writes one JSON job to stdin and reads
one JSON result from stdout. Progress goes to stderr, where the worker's log
picks it up.

Job::

    {"segments": [{"index": 1, "mic": "/abs/mic.opus", "app": "/abs/app.opus",
                   "offset": 0.0, "duration": 1800.0 | null}, ...],
     "models": {"no": {"name": "...", "path": "/abs"}, "en": {...}},
     "language": "auto" | "no" | "en",
     "device": "auto" | "cuda" | "cpu", "compute_type": "auto" | ...,
     "cpu_threads": 8, "beam_size": 5, "nice": 10}

Result::

    {"language": "no", "language_probability": 0.97, "model": "<name>",
     "device": "cpu", "compute_type": "int8",
     "tracks": {"mic": [utterance, ...], "app": [...]},
     "timings": {"load_seconds": .., "detect_seconds": .., "asr_seconds": ..}}

    utterance = {"start", "end", "text", "words": [{"start", "end", "word",
                 "probability"}]}   # already offset onto the session timeline

Exit codes: 0 result written; 2 the stack cannot run here (missing package,
missing model, out of memory) and the session should stay pending; 1 anything
else, which the worker records as a failure.

Language routing is spec 7.1: three 30 s windows of track 2 (start, middle,
end), majority vote. Detection runs on the English model because it is loaded
first; a Norwegian vote swaps models. ``language`` fixed in config skips all of
that.
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback

SAMPLE_RATE = 16000
WINDOW_SECONDS = 30
EXIT_UNAVAILABLE = 2
NORWEGIAN = "no"
ENGLISH = "en"


def log(message: str) -> None:
    sys.stderr.write(f"local-runner: {message}\n")
    sys.stderr.flush()


class Unavailable(Exception):
    """The stack cannot run on this machine right now."""


def main() -> int:
    try:
        job = json.load(sys.stdin)
    except ValueError as exc:
        log(f"bad job: {exc}")
        return 1
    try:
        result = run(job)
    except Unavailable as exc:
        log(f"unavailable: {exc}")
        return EXIT_UNAVAILABLE
    except MemoryError:
        log("unavailable: out of memory")
        return EXIT_UNAVAILABLE
    except Exception as exc:  # noqa: BLE001 - the exit code is the contract
        if _looks_like_oom(exc):
            log(f"unavailable: {exc}")
            return EXIT_UNAVAILABLE
        traceback.print_exc()
        return 1
    json.dump(result, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


def _looks_like_oom(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "out of memory" in text or ("cuda" in text and "alloc" in text)


def run(job: dict) -> dict:
    nice = int(job.get("nice", 0) or 0)
    if nice and hasattr(os, "nice"):
        try:
            os.nice(nice)
        except OSError:
            pass

    try:
        from faster_whisper import WhisperModel, decode_audio
    except ImportError as exc:
        raise Unavailable(f"faster-whisper is not installed in this venv: {exc}") from exc

    device, compute_type = _resolve_device(job.get("device", "auto"), job.get("compute_type", "auto"))
    threads = int(job.get("cpu_threads") or 0) or max(1, (os.cpu_count() or 2) // 2)
    beam_size = int(job.get("beam_size") or 5)
    models = job["models"]
    for code, spec in models.items():
        if not spec.get("path") or not os.path.isdir(spec["path"]):
            raise Unavailable(f"model for {code!r} is not on disk: {spec.get('path')!r}")

    segments = sorted(job["segments"], key=lambda s: int(s["index"]))
    if not segments:
        raise ValueError("job has no segments")

    timings: dict[str, float] = {}

    def load(code: str) -> object:
        started = time.monotonic()
        log(f"loading {models[code]['name']} on {device}/{compute_type}, {threads} threads")
        model = WhisperModel(
            models[code]["path"],
            device=device,
            compute_type=compute_type,
            cpu_threads=threads,
            local_files_only=True,
        )
        timings["load_seconds"] = timings.get("load_seconds", 0.0) + (time.monotonic() - started)
        return model

    # Decode every track once; offsets need the durations the job did not know.
    decoded: list[dict] = []
    for segment in segments:
        mic = decode_audio(segment["mic"], sampling_rate=SAMPLE_RATE)
        app = decode_audio(segment["app"], sampling_rate=SAMPLE_RATE)
        duration = segment.get("duration")
        if not duration:
            duration = max(len(mic), len(app)) / SAMPLE_RATE
        decoded.append({"index": segment["index"], "mic": mic, "app": app,
                        "offset": float(segment.get("offset") or 0.0),
                        "duration": float(duration)})
    # A job with no offsets gets them from the measured durations (contracts 10).
    if all(d["offset"] == 0.0 for d in decoded):
        running = 0.0
        for d in decoded:
            d["offset"] = running
            running += d["duration"]

    language = job.get("language", "auto")
    probability = 1.0
    model = None
    if language == "auto":
        if ENGLISH not in models:
            raise Unavailable("language detection needs the English model")
        model = load(ENGLISH)
        started = time.monotonic()
        language, probability = detect_language(model, decoded[0]["app"])
        timings["detect_seconds"] = time.monotonic() - started
        log(f"language {language} ({probability:.2f})")
    code = NORWEGIAN if language == NORWEGIAN else ENGLISH
    if code not in models:
        raise Unavailable(f"no model configured for language {code!r}")
    if model is None or code != ENGLISH:
        model = None  # drop the detector before loading the other one (D22)
        model = load(code)

    started = time.monotonic()
    tracks: dict[str, list[dict]] = {"mic": [], "app": []}
    for d in decoded:
        for track in ("mic", "app"):
            audio = d[track]
            if len(audio) == 0:
                continue
            log(f"segment {d['index']} {track}: {len(audio) / SAMPLE_RATE:.0f} s")
            tracks[track].extend(
                transcribe_track(model, audio, language=code, beam_size=beam_size, offset=d["offset"])
            )
    timings["asr_seconds"] = time.monotonic() - started

    return {
        "language": code,
        "language_probability": probability,
        "model": models[code]["name"],
        "device": device,
        "compute_type": compute_type,
        "tracks": tracks,
        "timings": timings,
    }


def _resolve_device(device: str, compute_type: str) -> tuple[str, str]:
    if device == "auto":
        device = "cpu"
        try:
            import ctranslate2

            if ctranslate2.get_cuda_device_count() > 0:
                device = "cuda"
        except Exception:  # noqa: BLE001 - no CUDA is the common case
            device = "cpu"
    if compute_type == "auto":
        compute_type = "float16" if device == "cuda" else "int8"
    return device, compute_type


def detect_language(model: object, audio) -> tuple[str, float]:
    """Majority of three 30 s windows: start, middle, end (spec 7.1)."""
    total = len(audio)
    window = WINDOW_SECONDS * SAMPLE_RATE
    if total <= window:
        starts = [0]
    else:
        starts = [0, max(0, total // 2 - window // 2), max(0, total - window)]
    votes: dict[str, list[float]] = {}
    for start in starts:
        chunk = audio[start:start + window]
        if len(chunk) < SAMPLE_RATE:
            continue
        code, prob = _detect_one(model, chunk)
        votes.setdefault(code, []).append(prob)
    if not votes:
        return ENGLISH, 0.0
    best = max(votes.items(), key=lambda item: (len(item[1]), sum(item[1])))
    return best[0], sum(best[1]) / len(best[1])


def _detect_one(model, chunk) -> tuple[str, float]:
    detect = getattr(model, "detect_language", None)
    if detect is not None:
        out = detect(audio=chunk)
        return str(out[0]), float(out[1])
    _, info = model.transcribe(chunk, beam_size=1)
    return str(info.language), float(info.language_probability)


def transcribe_track(model, audio, *, language: str, beam_size: int, offset: float) -> list[dict]:
    segments, _info = model.transcribe(
        audio,
        language=language,
        beam_size=beam_size,
        word_timestamps=True,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    out: list[dict] = []
    for segment in segments:
        text = (segment.text or "").strip()
        if not text:
            continue
        words = [
            {
                "start": round(offset + float(w.start), 3),
                "end": round(offset + float(w.end), 3),
                "word": w.word,
                "probability": round(float(w.probability), 3),
            }
            for w in (segment.words or [])
        ]
        out.append(
            {
                "start": round(offset + float(segment.start), 3),
                "end": round(offset + float(segment.end), 3),
                "text": text,
                "words": words,
            }
        )
    return out


if __name__ == "__main__":
    sys.exit(main())
