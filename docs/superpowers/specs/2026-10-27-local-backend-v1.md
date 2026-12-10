# The `local` transcription backend, version 1

Status: implementing. Supersedes nothing; fills in spec §7.1, §7.2 and §8 for
the `local` backend and records where this build deviates from the design
text and why. Decisions D1–D28 are untouched.

## Problem

Fifty-one sessions sit `pending` on the reference laptop because the PoC ships
the `none` backend. The machine that was to run `local` (the RTX 3070 desktop
of the model-setup playbook) is not the machine that records. Version 1 has to
transcribe on the recording machine itself: Intel Core Ultra, 16 cores, Arc
iGPU, no CUDA.

## Outcome

`backend = "local"` in `config.toml` makes `munin-work` drain the spool through
faster-whisper, Norwegian through `NbAiLab/nb-whisper-large`, English through
`openai/whisper-large-v3`, and write `transcript.txt` plus `transcript.json`
into the session directory (D24). `munin models pull` prepares the machine.
`munin doctor` says whether it is ready.

## What version 1 does

| Stage | Spec | v1 |
|---|---|---|
| Language routing | §7.1 | Majority of three 30 s samples of track 2 (segment 1), per file. `language = "no"` or `"en"` in config skips detection. Norwegian (`no`, `nn`) goes to the Norwegian model; any other language is transcribed by large-v3 in that language, never forced to `en` (which makes Whisper translate). A third-language vote under 0.5 is read as English. The probability is in the sidecar as `language_probability` |
| ASR | §7.2 | faster-whisper (CTranslate2), word timestamps on, VAD filter on, beam 5. `style_prompt = true` prompts every window through `hotwords` with one cased, punctuated sentence in `no` or `en` (`initial_prompt` only reaches the first window). **Off by default:** on two real sessions it raised capitalised far-end rows from 6 % to 50 % and lost 11-25 % of the words on both tracks |
| Decoding | | Per model: `decode_no = "chunked"` decodes each stretch of speech on its own (faster-whisper's batched pipeline, `without_timestamps=False`); `decode_en = "sequential"` is Whisper's 30 s loop over the joined speech. Measured 2026-12-10 on one 73 min Norwegian and one 30 min English meeting, far-end track, as speech the VAD found with no word within 1.5 s: nb-whisper sequential 16 % (26 holes of 5 s or more), chunked 6 % (2 holes); large-v3 sequential 1 %, chunked 6 % |
| Repair | | `repair_holes = true`: after decoding, speech the VAD found with no word within 1.5 s for 5 s or more is decoded once more on its own (sequential, VAD off) and put into its track. Neither decode mode prevents such holes; chunked on a second Norwegian meeting left four the sequential run did not have. The runner's result lists every repair (`repairs`) and the worker logs them |
| Utterances | | An utterance with more than 2 s between two words is cut there (`merge.split_on_gaps`): the VAD removed that silence and the row must not span it |
| Speaker attribution | §7.4 | Tier 1 only, from the two-track capture: track 1 is `You`, track 2 is `Meeting` |
| Timeline | contracts §10 | Segment k offset by the summed durations of segments 1…k−1 |
| Output | §7.5 | Unchanged: the worker renders and writes both files |
| Model setup | §15 | `munin models pull` creates `~/munin/.venv`, installs the pinned stack, downloads the two models into `~/munin/models`, writes `manifest.json` |
| Readiness | §9.2 | `available()` is true when the venv and both manifest entries exist; the bar then shows the spinner and queue depth |

Out of scope for v1, each a follow-on: pyannote diarization and tiers 2–4,
glossary biasing (§7.3), GPU courtesy enforcement (D22), the `ssh` and `api`
backends, retention.

## Design

### Process boundary (D23)

`munin.backends.local.LocalBackend` never imports the model stack. It writes a
job as JSON to the stdin of `~/munin/.venv/bin/python <munin>/backends/local_runner.py`
and reads one JSON result from stdout. The runner is a single file with no
`munin` import, so the backend venv needs nothing of Munin installed.

Exit codes from the runner: `0` result on stdout; `2` the stack cannot run here
(missing venv, missing model, out of memory) → `BackendUnavailable`, session
back to `pending`; anything else → `failed`, audio kept (spec §11).

The runner lowers its own priority (`os.nice(10)`) and uses `cpu_threads`
threads, default half the cores. Transcription runs on the machine the user is
working on; a backlog must not make it unusable.

### Job and result

Job: the list of segments with absolute paths to `mic`/`app`, their timeline
offset, the resolved model directories, `language`, `device`, `compute_type`,
`cpu_threads`, `beam_size`. Result: `language`, `model`, and per track a list of
segments `{start, end, text, words[{start, end, word, probability}]}` already
offset onto the session timeline.

### Routing and models

- Detection uses the English model (`model_en`), which is loaded first.
  A Norwegian vote unloads it and loads `model_no`. The extra load is the price
  of `keep_warm = false`; `language = "no"` in config avoids it entirely, which
  is the right setting for a Norwegian-first user.
- Whisper's code for Norwegian is `no`. `nb`/`nn` never come out of the model.
- `NbAiLab/nb-whisper-large` ships CTranslate2 weights at the repo root
  (`model.bin`, fp32, 6.2 GB) with a 128-mel preprocessor: it is a large-v3
  fine-tune. `munin models pull` fetches only the CT2 files, not the ~30 GB of
  other formats in the repo. The playbook's "v2 generation, 80-mel" note was
  wrong and is corrected.
- English resolves to `Systran/faster-whisper-large-v3` (fp16, 3.1 GB), which
  is what faster-whisper means by `large-v3`.

### Two tracks, one transcript

Each track is transcribed on its own with the routed model, then merged by
start time in `pipeline/merge.py` (pure, tested). The renderer keeps the `.txt`
strictly monotonic (`adjust_segments` clamps a start up to the previous end and
drops what ends before that), so the merge's job is to hand it rows that
survive. It is a priority queue by start time. When the row last written
contains the utterance just taken from the queue, that row comes back out and
is split before its first word that starts at or after the utterance; the head
ends where its last word does, and head, utterance and tail all go back into
the queue. The head is then checked against the row before it, which matters:
a head cut from a long, sparse utterance can be one word spoken inside the
other track's previous turn, and that turn has to be split as well. When the
tail would end inside the utterance (true cross-talk, both talking for
seconds) the earlier turn keeps its whole text and ends where the later one
starts; the sidecar's words keep the real times. Nothing is dropped by the
merge; what the renderer still clamps is reported in the sidecar.

Three drafts got here, each measured on a real session. Cutting at the word
boundary *nearest* the interjection dropped 24 of 113 rows on a 12 min call:
the model had spread ten words over 26 s of silence and the nearest boundary
lay past the other side's turn. Cutting before the first later word brought
that to 1 but still dropped 15 of 106 on the next day's call, where one mic
segment spanned 112 s with 100 s of silence in it and its one-word head landed
inside the far end's turn. The queue above drops none of either. A fuzz over
20 000 random layouts (`test_merge.py`) loses no word and drops a row in 0.2 %
of them, always true simultaneous speech with coinciding boundaries; on the
four real sessions it is 1 row in 1 037. That residual stays in the sidecar's
`adjustments` rather than behind more rules.

**Assumption, stated:** the microphone track holds only the user. With
loudspeakers instead of a headset the far end bleeds into track 1 and is
transcribed twice, once as `You`. The spec's tier-1 energy comparison is the
fix and is deferred until the two-track energies are measured on real audio.

## Deviations from the design text

1. **`compute_type`.** §7.2 says "no quantization". CTranslate2 on CPU has no
   fp16; the choice is int8 or fp32, and fp32 doubles the time for no measured
   accuracy gain. Default `compute_type = "auto"`: fp16 on CUDA, int8 on CPU.
   Set `"float32"` to honour §7.2 literally on CPU.
2. **`device = "vulkan"`** is listed in §8 but CTranslate2 has no Vulkan
   backend; that row belonged to whisper.cpp. v1 accepts `cuda`, `cpu` and
   `auto`, and rejects `vulkan` with a config error that says so.
3. **`get_backend(name, config=None)`.** The registry gains an optional
   keyword so the worker can hand the backend its config. Additive; the
   frozen one-argument call still works.
4. **D23's premise moved.** Python 3.14 wheels now exist for ctranslate2 and
   torch. The subprocess boundary stays because it is still the right shape
   (no model stack in `munin-work`, no shared crash), not because of a version
   pin. The backend venv is still created at 3.12, the version the pins were
   verified on.
5. **`keep_warm`, `defer_when_busy`, `busy_vram_free_mb`** are parsed and
   recorded but not enforced. A fresh process per job means nothing is warm.
   `munin doctor` says "not enforced in this build" when they are set.

### Switching on with a backlog

Flipping `backend = "local"` drains every `pending` session, oldest first. On
the reference laptop 54 of them had been transcribed in another tool already.
`munin skip --before <day> --reason "..."` moves those to the terminal
`skipped` state first (contracts §18); the worker, the queue depth and
`mix --all` then ignore them, and the audio stays for retention to decide on.

## Risks

- **Throughput on CPU.** Estimated 40–80 min per meeting hour with
  nb-whisper-large int8 on 16 threads. The 51-session backlog is roughly a day
  of background CPU. The worker is sequential and spooled, so nothing is lost,
  but the spec's "speed is not the binding constraint" was written for a GPU.
  If measured throughput is worse than 1× real time, the counter-move is
  `nb-whisper-large-distil-turbo-beta` (within ~1 % WER, 6× faster), which
  §7.2 currently rules out. Measure first.
- **Word timestamps on a fine-tune.** The alignment heads in nb-whisper's
  config are copied from large-v3. Whether they still align after fine-tuning
  is unverified; the `.txt` uses segment times, so only the sidecar's word
  timings are at stake.
- **Echo on loudspeakers** (above).

## Config

```toml
[transcribe]
backend = "local"

[transcribe.local]
device = "auto"            # auto | cuda | cpu
compute_type = "auto"      # auto | float16 | int8 | float32
model_no = "NbAiLab/nb-whisper-large"
model_en = "Systran/faster-whisper-large-v3"
language = "auto"          # auto | no | en
cpu_threads = 0            # 0 = half the cores
beam_size = 5
keep_warm = false
defer_when_busy = true
busy_vram_free_mb = 7000
```

Paths: venv `~/munin/.venv`, models `~/munin/models` (`HF_HOME`), manifest
`~/munin/models/manifest.json`. All under the data root (D18).

## Compliance

Audio and transcripts stay in the session directory; the model stack runs
offline after the pull (`HF_HUB_OFFLINE=1`). The only network traffic is the
one-time download from Hugging Face. `history[]` records the `transcribing`
and `done` transitions as before.

## Verification

- Unit: config parsing, merge (overlap, containment, split at word boundary,
  multi-segment offsets), backend protocol against a fake runner script, exit
  code mapping, manifest and doctor checks.
- Integration (opt-in, `MUNIN_REAL_MODELS=1`): the real runner on a short clip,
  asserts a non-empty transcript and the detected language.
- Measured on this machine before the backlog is drained: minutes per meeting
  hour for both models, recorded in this file.

### Measured 2026-10-27, reference laptop (Core Ultra 9 285H, 16 cores, CPU int8, 8 threads)

90 s two-track clip cut from a real session; the microphone track was silent
in that window (VAD skipped it), so these are single-track numbers.

| Model | Load | ASR | Wall, 90 s clip | Projected per meeting hour |
|---|---|---|---|---|
| `Systran/faster-whisper-large-v3` (detect + transcribe) | included | included | 31 s | ~21 min |
| `NbAiLab/nb-whisper-large` (language fixed) | 3 s | 40 s | 43 s | ~27 min |

Better than the 40–80 min estimate: both models run at roughly 0.4× real
time on half the cores.

Full session, same machine, through `Worker.process` with `language = "auto"`:

| Session | Audio | Wall | Ratio | Language | Segments |
|---|---|---|---|---|---|
| 12 min Teams call, both sides talking | 730 s | 185 s | 0.25× | `no` (detected) | 109 kept of 110 |
| 64 min Teams webinar, microphone silent | 3821 s | 954 s | 0.25× | `en` (detected, p=0.97) | 457 kept of 457 |

Both detections were right. The webinar's microphone track averaged −62 dB and
yielded no utterances, so the far end is the whole transcript; D28's
dead-microphone notice did not fire because the daemon saw a live device, and
nothing distinguishes "listening" from "muted" in the capture.

Two defects found and fixed on that run: the merge dropped interjections (see
"Two tracks, one transcript") and a retried session kept its old
`pending_reason` into `done`, against contracts §3 ("non-null only in
`pending`"); `process()` now clears it on the way to `transcribing`. The 51-session backlog (median ~30 min) is on the
order of 8–10 hours of background CPU, not a day. `pull` installed Python
3.12.14, faster-whisper 1.2.1, ctranslate2 4.8.4, and PyAV pinned below 16
(PyAV 19 removed a keyword faster-whisper 1.2.1 passes to `av.open`; found
on the first decode and pinned in `models.STACK_PINS`). Models on disk:
8.7 GB; venv: 430 MB.
