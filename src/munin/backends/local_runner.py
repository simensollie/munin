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
     "models": {"no": {"name": "...", "path": "/abs",
                       "decode": "chunked" | "sequential"}, "en": {...}},
     "language": "auto" | "no" | "en",
     "hotwords": {"en": "A punctuated sentence.", "no": "..."},   # optional
     "repair": true,                                               # optional
     "device": "auto" | "cuda" | "cpu", "compute_type": "auto" | ...,
     "cpu_threads": 8, "beam_size": 5, "nice": 10}

Result::

    {"language": "no" | "en" | "sv" | ..., "language_probability": 0.97,
     "model": "<name>",
     "device": "cpu", "compute_type": "int8",
     "tracks": {"mic": [utterance, ...], "app": [...]},
     "repairs": [{"track": "app", "start": 137.2, "end": 162.0, "words": 41}],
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

The "English" model is the multilingual large-v3, and a meeting in a third
language is transcribed by it *in that language* (``route``). Forcing ``en``
onto Swedish audio does not fail: Whisper translates, and the transcript reads
as fluent English nobody said.

``decode`` is per model because the two behave differently, measured on real
meetings (2026-12-10). ``sequential`` is Whisper's own loop: the VAD's speech
is joined into one stream and read in 30 s windows. nb-whisper often stops
writing before a window is over and the rest of that window is never read:
16 % of the far end's speech in a 73 min Norwegian meeting had no word near it,
in 26 holes of up to 28 s. ``chunked`` decodes each stretch of speech on its
own (faster-whisper's batched pipeline), which left 6 % and 2 holes. large-v3
is the other way round: sequential leaves 0-1 % uncovered, chunked 6-7 %.

Neither mode stops the model from giving up on a stretch of speech; they only
move where it happens. So ``repair`` looks at the result: speech the VAD found
that has no word anywhere near it for ``HOLE_SECONDS`` is decoded once more, on
its own, and what comes back is put into the track where it was spoken
(``find_holes``, ``repair_holes``). Every repair is listed in the result.

``hotwords`` is how a prompt reaches every 30 s window. ``initial_prompt``
would not: with ``condition_on_previous_text=False`` faster-whisper drops it
after the first window. It is not free: see ``STYLE_PROMPTS`` in
``munin.backends.local`` for what a prompt there cost on real audio.
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback

SAMPLE_RATE = 16000
WINDOW_SECONDS = 30
# Chunks decoded side by side in ``chunked`` mode. On a CPU the threads are
# already shared, so this buys little speed; it is kept low for the memory.
CHUNK_BATCH = 4
# A hole is speech with no word within HOLE_PAD seconds of it, HOLE_SECONDS
# long. The pad is what makes a hole safe to fill: the audio from one pad
# before it to one pad after it holds no word we already have, so nothing that
# comes back from decoding it again can be a duplicate.
HOLE_SECONDS = 5.0
HOLE_PAD = 1.5
EXIT_UNAVAILABLE = 2
NORWEGIAN = "no"
ENGLISH = "en"
NYNORSK = "nn"
# Below this a third-language vote is treated as noise (a silent or musical
# window votes for anything) and the session is transcribed as English.
MIN_FOREIGN_PROBABILITY = 0.5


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
    code, spoken = route(language, probability)
    if spoken != language:
        log(f"language {language} ({probability:.2f}) transcribed as {spoken}")
    if code not in models:
        raise Unavailable(f"no model configured for language {code!r}")
    hotwords = (job.get("hotwords") or {}).get(spoken) or None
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
                transcribe_track(model, audio, language=spoken, beam_size=beam_size,
                                 offset=d["offset"], hotwords=hotwords,
                                 chunked=models[code].get("decode") == "chunked")
            )
    timings["asr_seconds"] = time.monotonic() - started

    repairs: list[dict] = []
    if job.get("repair"):
        started = time.monotonic()
        for d in decoded:
            for track in ("mic", "app"):
                audio = d[track]
                if len(audio) == 0:
                    continue
                lo, hi = d["offset"], d["offset"] + len(audio) / SAMPLE_RATE
                mine = [u for u in tracks[track] if lo <= u["start"] < hi]
                added, report = repair_holes(
                    model, audio, mine, detect_speech(audio),
                    language=spoken, beam_size=beam_size, offset=d["offset"],
                )
                tracks[track].extend(added)
                repairs.extend({"track": track, **r} for r in report)
        for track in tracks:
            tracks[track].sort(key=lambda u: (u["start"], u["end"]))
        timings["repair_seconds"] = time.monotonic() - started
        log(f"repair: {len(repairs)} holes, {sum(r['words'] for r in repairs)} words")

    return {
        "language": spoken,
        "language_probability": probability,
        "model": models[code]["name"],
        "device": device,
        "compute_type": compute_type,
        "decode": models[code].get("decode") or "sequential",
        "tracks": tracks,
        "repairs": repairs,
        "timings": timings,
    }


def route(language: str, probability: float) -> tuple[str, str]:
    """``(model key, language to transcribe in)`` for a detected language.

    Norwegian, bokmål or nynorsk, goes to the Norwegian model. Everything else
    goes to the multilingual model in its own language, unless the vote was too
    weak to believe.
    """
    if language in (NORWEGIAN, NYNORSK):
        return NORWEGIAN, NORWEGIAN
    if language != ENGLISH and probability < MIN_FOREIGN_PROBABILITY:
        return ENGLISH, ENGLISH
    return ENGLISH, language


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


def transcribe_track(model, audio, *, language: str, beam_size: int, offset: float,
                     hotwords: str | None = None, chunked: bool = False) -> list[dict]:
    if chunked:
        from faster_whisper import BatchedInferencePipeline

        # without_timestamps=False keeps the model's own rows inside a chunk.
        # The pipeline's default is one row per chunk, and on the same audio
        # that covered less speech as well as reading worse.
        segments, _info = BatchedInferencePipeline(model).transcribe(
            audio,
            language=language,
            beam_size=beam_size,
            word_timestamps=True,
            without_timestamps=False,
            batch_size=CHUNK_BATCH,
            hotwords=hotwords,
        )
    else:
        segments, _info = model.transcribe(
            audio,
            language=language,
            beam_size=beam_size,
            word_timestamps=True,
            vad_filter=True,
            condition_on_previous_text=False,
            hotwords=hotwords,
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


def detect_speech(audio) -> list[tuple[float, float]]:
    """Where the VAD hears speech, in seconds from the start of ``audio``."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    return [
        (s["start"] / SAMPLE_RATE, s["end"] / SAMPLE_RATE)
        for s in get_speech_timestamps(audio, VadOptions())
    ]


def find_holes(
    speech: list[tuple[float, float]],
    words: list[tuple[float, float]],
    *,
    min_seconds: float = HOLE_SECONDS,
    pad: float = HOLE_PAD,
) -> list[tuple[float, float]]:
    """The parts of ``speech`` at least ``min_seconds`` long with no word within ``pad``.

    Plain interval arithmetic: each word covers itself and ``pad`` either side,
    and a hole is what is left of a speech interval once that is taken away.
    """
    covered: list[list[float]] = []
    for start, end in sorted((s - pad, e + pad) for s, e in words):
        if covered and start <= covered[-1][1]:
            covered[-1][1] = max(covered[-1][1], end)
        else:
            covered.append([start, end])
    holes: list[tuple[float, float]] = []
    for lo, hi in sorted(speech):
        at = lo
        for start, end in covered:
            if end <= at:
                continue
            if start >= hi:
                break
            if start - at >= min_seconds:
                holes.append((at, start))
            at = max(at, end)
        if hi - at >= min_seconds:
            holes.append((at, hi))
    return holes


def repair_holes(model, audio, utterances: list[dict], speech: list[tuple[float, float]], *,
                 language: str, beam_size: int, offset: float) -> tuple[list[dict], list[dict]]:
    """Decode each hole in one track once more. Returns ``(new utterances, report)``.

    ``utterances`` are on the session timeline (already offset); ``speech`` is
    relative to ``audio``. A hole is decoded with its pad on either side, as
    Whisper's plain loop and without the VAD, which has already said this is
    speech. Only words that start inside the padded hole are kept, and an
    utterance that comes back with no timed word is dropped: text with no time
    cannot be placed, and a row that cannot be placed is how a duplicate gets in.
    """
    words = [
        (float(w["start"]) - offset, float(w["end"]) - offset)
        for u in utterances for w in u["words"]
    ]
    added: list[dict] = []
    report: list[dict] = []
    total = len(audio) / SAMPLE_RATE
    for start, end in find_holes(speech, words):
        lo, hi = max(0.0, start - HOLE_PAD), min(total, end + HOLE_PAD)
        piece = audio[int(lo * SAMPLE_RATE):int(hi * SAMPLE_RATE)]
        segments, _info = model.transcribe(
            piece,
            language=language,
            beam_size=beam_size,
            word_timestamps=True,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        count = 0
        for segment in segments:
            kept = [
                w for w in (segment.words or [])
                if 0.0 <= float(w.start) < hi - lo
            ]
            if not kept:
                continue
            row_words = [
                {
                    "start": round(offset + lo + float(w.start), 3),
                    "end": round(offset + min(hi, lo + float(w.end)), 3),
                    "word": w.word,
                    "probability": round(float(w.probability), 3),
                }
                for w in kept
            ]
            added.append(
                {
                    "start": row_words[0]["start"],
                    "end": max(row_words[-1]["end"], row_words[0]["start"]),
                    "text": "".join(w["word"] for w in row_words).strip(),
                    "words": row_words,
                    "repaired": True,
                }
            )
            count += len(row_words)
        report.append({"start": round(offset + start, 3), "end": round(offset + end, 3), "words": count})
    return added, report


if __name__ == "__main__":
    sys.exit(main())
