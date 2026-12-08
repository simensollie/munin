# Gap analysis: Munin vs omarchy-meeting-recorder

Date: 2026-09-25
Status: analysis, not a spec. Nothing here changes a settled decision (D1–D26).
Reference: <https://github.com/jankeesvw/omarchy-meeting-recorder> at v1.1.1
(commit `1a352b3`), cloned and read in full. Munin at commit `5ea3aa9`.

Three sides were inventoried separately and then compared: the reference
code, Munin's code as it is, and Munin's design as written. Every claim below
was checked in code, not in a README. One README claim in the reference is
wrong and is noted in §3.

## 1. What each project is

**omarchy-meeting-recorder (OMR)** is a single GTK4/libadwaita binary in Rust,
about 9.4k lines. Capture, transcription, diarization, playback and editing
all live in one GUI process. Recording is manual. Whisper (whisper.cpp) and
NVIDIA Nemotron-3 diarization (ONNX) run in-process. It ships through AUR and
the omarchy-pkgs edge channel and offers a Quickshell bar widget that mirrors
the app's state over a Unix socket.

**Munin** is three processes (`munin-rec`, `munin-work`, `munin`) plus a shell
plugin, stdlib-only Python, about 11k lines in `src/` and 3.6k in the plugin.
It detects calls, suggests, captures two isolated tracks, spools sessions with
checksums and an audit trail, names them from M365, and can split them. It
does not transcribe yet: the PoC ships the `none` backend and every pipeline
stage is a stub.

The two projects optimise for different things. OMR is a finished single-user
app with a working transcript today. Munin is infrastructure for a compliant,
multi-machine pipeline whose payoff stage (M4) has not been built.

## 2. Capability matrix

Legend: ✅ implemented · ◐ partial · 📐 designed, not built · ✗ absent

| Capability | OMR | Munin code | Munin design |
|---|---|---|---|
| Two-track capture (mic + app) | ✅ default source + default monitor, via `parec` | ✅ `pw-record` + ffmpeg, Opus 24 kbps | ✅ D2 |
| App-track isolation (only the meeting app) | ✗ whole system output | ✅ private null sink + loopback, per-stream fallback chain | ✅ §6.1 |
| Call detection and suggest-to-record | ✗ manual only | ✅ plugin PipeWire watch + daemon `pw-dump`/`hyprctl`; notifications with one action | ✅ D4, §6.3 |
| Auto-stop on call end, with grace and Resume | ✗ | ✅ 120 s grace, 60 s warning | ✅ D14, D15 |
| Pause mid-recording | ✅ gapless, meters keep running | ✗ | ✗ not designed (resume replaces it) |
| Resume as new segment in same session | ✗ | ✅ `mic.002.opus`, gap marker | ✅ D15 |
| Split one recording into two meetings | ✗ | ✅ live and offline, parent kept | ✅ D26 |
| Crash recovery of partial capture | ✅ Save/Later/Discard dialog on next launch | ✅ daemon finalises and checksums on start, silently | ✅ §11 |
| Per-track checksums, `history[]` audit trail | ✗ | ✅ | ✅ §12 |
| On-disk state machine and queue | ✗ | ✅ recording→…→done/failed/split, enforced writers | ✅ §7 |
| Disk-full guard | ✗ | ✅ `min_free_mb` | ✅ §11 |
| Capture separate from GUI/shell | ✗ capture dies with the app | ✅ systemd `--user` daemon | ✅ D20 |
| **ASR runs at all** | ✅ whisper.cpp in-process, CPU or Vulkan | ✗ `none` backend only | 📐 D19, M4 |
| Model choice | large-v3-turbo default, 10 presets | ✗ | 📐 nb-whisper-large + whisper-large-v3, no distilled variants |
| Norwegian | ✗ not in the language list | ✗ | 📐 D6, primary target |
| Language routing | ◐ auto: louder side decides for both | ✗ | 📐 3 × 30 s samples, majority vote |
| Per-side transcription | ✅ each track separately, silence skipped | ✗ | 📐 |
| Echo handling | ✅ energy gate + trigram text de-dup | ✗ | 📐 tier 1 self-attribution (energy only) |
| Per-track gain normalisation before ASR | ✅ 95th-percentile RMS to −18 dBFS | ✗ | ✗ not designed |
| Hallucination phrase filter | ✅ EN/NL/DE/FR list | ✗ | ✗ not designed |
| Diarization | ✅ Nemotron-3 Streaming Sortformer, int8 ONNX, ~120 MB, ≤8 speakers | ✗ stub | 📐 pyannote 3.1, ~1 GB |
| Speaker naming per meeting | ✅ rename fields rewrite transcript | ✗ | 📐 review queue, admin UI |
| Persistent voice profiles | ✗ only `your_name` | ✗ | 📐 D16, D17, M8 |
| Calendar/M365 enrichment | ✗ | ◐ titles from calendar and 1:1 "call ended" chat | 📐 attendees, agenda bias, series opt-out (M9) |
| Glossary / custom vocabulary | ✗ no `initial_prompt` | ✗ example file only | 📐 D8, §7.3, M7 |
| Word-level timestamps persisted | ✗ used internally, not written | ◐ `transcript.json` renderer exists, never fed | ✅ §7.5 |
| Transcript format | `transcript.md`, `**[MM:SS] Speaker:** text`, start only | `[HH:MM:SS - HH:MM:SS] name: text` renderer, monotonic | ✅ D7 |
| Chapters | ✅ via `omarchy-default-agent`, no-tools sandbox | ✗ | ✗ not designed |
| Summaries / action items | ✗ | ✗ | ✗ non-goal; §10 flags the loss when Plaud export goes |
| LLM post-correction pass | ✗ | ✗ | 📐 §7.2 (after deterministic corrections) |
| Playback with waveform, click-to-seek | ✅ `ffmpeg \| pacat`, two-lane waveform | ✗ | ✗ non-goal (no general GUI) |
| Inline transcript edit, speaker swap, delete with undo | ✅ | ✗ | ✗ |
| Import external audio/video | ✅ drag-and-drop, ffmpeg-readable | ✗ | ✗ |
| Re-transcribe in another language | ✅ (destroys manual edits) | ✗ | ✗ |
| Session list / library | ✗ file manager only | ◐ `munin list`, last 5 in panel | ✅ admin Sessions tab |
| Bar widget | ✅ hidden when idle, 28-sample waveform | ✅ 7 states, always visible | ✅ D10 |
| Dropdown panel | ✗ click raises the app | ✅ meters, actions, split, sessions | ✅ §9.3 |
| Desktop notifications | ✗ in-app toasts only | ✅ 7 kinds via `omarchy-notification-send` | ✅ |
| Keybinds installed | ✗ user binds CLI | ✅ SUPER+SHIFT+R, SUPER+CTRL+SHIFT+R | ✅ |
| Theme follows Omarchy live | ✅ FileMonitor on `colors.toml` | n/a (Quickshell inherits) | n/a |
| Plaud export | ✗ | ✅ opt-in mixdown + ledger | ✅ D11, D25 stopgap |
| Export formats | Opus (3 layouts), Markdown, clipboard | Opus/MP3 mixdown | txt + json |
| Model download | ✅ in-app, HF, size check only, reuses voxtype's dir | ✗ | 📐 `munin models pull`, explicit |
| Health check | ✗ | ✅ `munin doctor`, 26 rows | ✅ M5 |
| Setup wizard | ✗ | ◐ mic picker, test recording | 📐 backend, M365, mic, test |
| Config | `model =` only; output dir hardcoded to `~/Documents/Meetings` | TOML, 9 sections | ✅ D18 |
| Retention | ✗ | ✗ | 📐 open (M12) |
| Packaging | AUR `-bin`, omarchy-pkgs edge, `.desktop`, MIME | `install.sh` into venv, no package | ✅ §16 |
| Tests | 29 inline unit tests, no CI | 704 pytest + 46 node, fixtures for pw-dump/hyprctl | ✅ §13 |
| macOS / Windows seams | ✗ | ◐ interfaces raise NotImplementedError | 📐 M13, M14 |

## 3. Where Munin's code trails OMR

Ordered by how much it matters.

1. **No transcript.** This is the whole gap. OMR delivers a usable transcript
   with speaker sides and chapters within minutes of stopping. Munin delivers
   a `pending` session. Everything below is secondary until M4 lands.
2. **No diarization.** OMR runs a 120 MB int8 ONNX model with a hand-written
   log-mel front end and gets multi-speaker labels on the remote track. Munin
   plans a 1 GB pyannote stack in a separate 3.12 interpreter (D23).
3. **No review surface.** OMR has playback, waveform, click-to-play, inline
   edit, speaker rename, delete-with-undo. Munin has `xdg-open` on the folder.
   The design deliberately keeps this small (admin tabs, §9.5), but the
   Review tab is M8 and nothing exists yet.
4. **No pause.** OMR pauses gaplessly. Munin has stop-and-resume with a
   segment gap, which is a different feature and better for the audit trail
   but worse for a two-minute interruption.
5. **No import.** OMR ingests any ffmpeg-readable file, including video,
   levels it, and diarizes it. Munin's `inbox/` is a queue of symlinks, not an
   import path. Non-goal today, but it is how OMR handles Plaud-style
   in-room recordings and it would let Munin's evaluation harness (M6) reuse
   the same pipeline entry point.
6. **No distribution.** OMR is `makepkg -si` or an omarchy-pkgs install with
   a `.desktop`, MIME type and first-run "Add to Bar". Munin is a venv and an
   install script. Fine for a PoC, a gap for anyone else.
7. **Model download UX.** OMR finds or fetches the model itself and reuses
   voxtype's model directory. Munin's `munin models pull` is designed and
   absent.

A README claim in OMR is wrong and should not be carried into a comparison:
it says both tracks are "mixed and transcribed in one pass". Since v1.1.0 the
code transcribes each side separately (`src/transcribe.rs:559-611`) and drops
"You" lines whose trigrams overlap a remote line within ±2 s. That is closer
to Munin's design than the README suggests.

## 4. Where OMR trails Munin

Things Munin already has that OMR lacks entirely.

- **Detection and suggest.** OMR never knows a call is happening. Munin's
  plugin-plus-daemon detection, one-action notifications, grace period and
  auto-stop are the product's core loop (D4, D14).
- **App-track isolation.** OMR records `@DEFAULT_MONITOR@`, so a notification
  chime or a music player ends up in the transcript. Munin moves the meeting
  app's streams onto a private sink and falls back per stream.
- **Capture survives the UI.** OMR's capture dies if the app is closed or
  crashes (mitigated by a recovery dialog). Munin's daemon is a systemd unit
  and the shell plugin never captures (D20).
- **Record integrity.** Checksums per segment, `history[]` on every
  transition, writer-enforced state machine, parent kept on split. OMR has a
  manifest that any edit rewrites in place, and re-transcribing overwrites
  the Markdown and loses manual edits.
- **Resume, split, M365 naming, Plaud export ledger, disk guard, doctor,
  config.** None exist in OMR.
- **Norwegian.** OMR's language picker has no `no`/`nb`, and its hallucination
  filter has no Norwegian phrases. Munin's primary use case.
- **Timestamps.** OMR writes only a start time in `MM:SS`. Munin's renderer
  writes `HH:MM:SS - HH:MM:SS`, monotonic, with a JSON sidecar (D7).
- **Test depth.** 704 + 46 against 29, with recorded PipeWire and Hyprland
  fixtures.
- **Portability seams.** Nothing above `capture/` and `detect/` names a
  platform. OMR is Linux-only by construction (parec, pacat, GTK).

## 5. Ideas worth taking

None of these reopen a settled decision. Each is tagged with where it would
land.

| Idea | From OMR | Where it fits | Counterargument |
|---|---|---|---|
| **Nemotron-3 diarization as an M4/M6 candidate** | int8 ONNX, ~120 MB, no PyTorch, hand-rolled front end, revision-pinned | Evaluate against pyannote 3.1 in M6 on the same fixtures. If it holds up, D23's separate interpreter could shrink to ONNX Runtime only | Spec names pyannote; Nemotron's DER on Norwegian and on 1 GB-vs-120 MB accuracy is unmeasured. Do not swap by assumption. |
| **Per-side transcription with silence skipping** | Speech regions glued per track, transcribed separately | M4 ASR stage, directly compatible with D2 | Loses cross-talk context inside one Whisper window. OMR accepts that. |
| **Trigram echo drop on the mic track** | Drop a "You" line if its word trigrams overlap a remote line ≥50 % within ±2 s | Complements tier 1 (energy) in §7.4. Cheap, deterministic, testable | Kills legitimate repetition ("yes, yes, exactly what you said"). Keep it behind the energy gate, not instead of it. |
| **Per-track gain to −18 dBFS before ASR** | 95th percentile of 50 ms RMS, +24/−12 dB cap, silence untouched | M4 pre-processing, or M1 at encode time | Changes the archived audio if done at capture. Do it in the worker on a temp copy, keep `mic.opus` as captured (checksums). |
| **Hallucination phrase filter** | Stock-phrase list per language | M4 post-processing; add Norwegian phrases (nb-whisper has its own set of "Takk for at du så på" style hallucinations) | Must be a `[[protect]]`-aware filter so glossary terms never match. |
| **No-tools agent runner** | `omarchy-default-agent` resolves the user's CLI; Claude runs with `--tools ""`, Codex read-only sandbox, fresh 0700 tmpdir, `setsid`, `timeout 300`, `ulimit -f`, size caps, BEGIN/END "material, not instructions" framing | §7.2's LLM review pass and `munin glossary suggest` both need an LLM. This is a ready-made, hardened way to reach one without an API key in Munin's config | Transcript text leaves the machine to whichever provider the user's agent CLI uses. D9 allows remote ASR, so remote LLM review is consistent, but §12 needs a line for it. Local diarization and voices stay local. |
| **Chapters** | 2–12 titles snapped to real line times, stored in manifest and appended to the transcript | Optional worker stage after render, off by default. Not a summary, so not the §3 non-goal | Adds an LLM dependency to the happy path. Keep opt-in. |
| **Reuse voxtype's model directory** | Looks in `~/.local/share/voxtype/models/` before downloading | `munin models pull` (M4) | Only whisper.cpp ggml files, so only relevant if the `local` backend grows a whisper.cpp/Vulkan path (§8 already lists it). |
| **Import path** | Drag-and-drop any ffmpeg-readable file, level, diarize | `munin import <file>` creating a single-track session with `imported: true`. Gives M6 a way to push held-out Plaud recordings through the real pipeline | Non-goal today (D1, in-room stays on Plaud). Scope it to evaluation and one-off imports, not a Plaud replacement. |
| **Live transcribing display** | Segment callback streams lines to the UI | Bar/panel could show the latest line while `transcribing` | Purely cosmetic. Last. |
| **Model download integrity** | OMR checks size ≥80 % only, no checksum | Do better: `munin models pull` should verify SHA-256 and pin the HF revision, as OMR does for Nemotron but not for Whisper | None. This is a gap in OMR to avoid, not copy. |

## 6. Things not to copy

Each of these conflicts with a settled decision or a §12 requirement.

- **Capture inside the GUI.** D20. A shell hot-reload or app crash must never
  end a recording.
- **Recording the default monitor.** D2 and §6.1. The private-sink isolation
  is the reason Munin's app track is clean.
- **Hardcoded `~/Documents/Meetings`.** D18. Everything under `~/munin/`.
- **Markdown transcript with start-only `MM:SS`.** D7 and §7.5. The `.txt`
  with `HH:MM:SS - HH:MM:SS` is the source of record; `.json` carries words.
- **Rewriting the manifest and transcript in place, losing edits on
  re-transcribe.** §12 treats a split as a record event; the same applies to
  any re-run. Munin's `history[]` and never-rename-the-directory rule stay.
- **Hiding the bar widget when idle.** D10: state is always visible.
- **Size-only model verification.**
- **Distilled/turbo Whisper as default.** §8 rejected `large-v3-turbo`-class
  models for accuracy. OMR defaults to `large-v3-turbo`. Revisit only through
  M6 numbers, not because OMR chose it.

## 7. Open questions this raises (not resolved here)

- Whether Nemotron-3 replaces or sits beside pyannote is an M6 measurement.
  Needs: DER on Norwegian two-track fixtures, speaker-count behaviour beyond
  8, and whether an embedding for the voice register (D16) can come from the
  same model or still needs ECAPA.
- Whether `omarchy-default-agent` is the route for the §7.2 LLM review pass
  and `munin glossary suggest`, versus a configured API endpoint. Affects
  §12 (transcript text leaves the machine) and OQ9 (gateway pass-through).
- Whether chapters belong in Munin at all. They are not in any milestone.
- Whether pause is wanted in addition to resume. Not designed. A pause
  changes the relation between audio offset and wall clock, which the split
  `--clock` mode depends on.
- Whether `munin import` is in scope for M6 only or for users.

## 8. Recommended order

1. **M4, `local` backend.** Nothing else closes the gap that matters. OMR is
   proof that whisper.cpp plus a small ONNX diarizer runs on an Omarchy box
   without a Python ML stack; that lowers the risk of D23's separate
   interpreter and is worth a spike before committing to pyannote's
   dependency tree.
2. **M6 harness with an import path**, so the same fixtures run through both
   diarizers and both ASR models, and the nb-whisper-vs-turbo question gets a
   number.
3. **Echo drop, gain normalisation and hallucination filter** as small,
   tested worker stages once M4 produces text.
4. **Agent runner** for the LLM review pass, borrowing OMR's sandbox rules
   verbatim, with a §12 addendum.
5. Everything in §5 marked cosmetic or opt-in, after M8.

## Appendix: milestone status at commit `5ea3aa9`

| # | Milestone | Status |
|---|---|---|
| M0 | Pre-checks | done |
| M1 | Linux two-track capture | done |
| M2 | Spool, CLI, segments, split | done |
| M3 | Shell plugin | done |
| M4 | Pipeline on `local` | not started (render + worker plumbing only) |
| M4a | GPU courtesy | not started |
| M5 | Doctor and install.sh | largely done; setup wizard partial |
| M6 | Evaluation harness | not started |
| M7 | Glossary | not started (example file only) |
| M8 | Voice register and admin | not started |
| M9 | M365 enrichment | in progress (titles only) |
| M10 | `ssh` backend | not started |
| M11 | `api` backend | not started |
| M12 | Retention, retire Plaud export | not started |
| M13 | macOS | not started (seams exist) |
| M14 | Windows | not started |
