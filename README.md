# Munin

Cross-platform digital meeting recorder and transcription pipeline.

Two-track capture (own microphone separate from application audio) on Linux and
macOS, feeding a self-hosted Whisper + pyannote pipeline. Records only on
explicit confirmation; the calendar enriches a session but never starts one.

Design spec: [`docs/superpowers/specs/2026-09-14-meeting-recorder-design.md`](docs/superpowers/specs/2026-09-14-meeting-recorder-design.md)
Implementation plan: [`docs/superpowers/plans/2026-09-14-implementation-plan.md`](docs/superpowers/plans/2026-09-14-implementation-plan.md)

Design sketches: [`docs/design/`](docs/design/) ([sketch sheet](docs/design/munin-plugin-sketches.html))

Status: a **Linux proof of concept** exists on branch `poc`. It installs on an
Omarchy machine, detects or is told that a call is live, asks before recording,
captures two independent Opus tracks, writes a conformant session directory and
shows state in the bar. **Transcription is deferred**: no model is downloaded
and none is run. The worker, the backend interface and the transcript renderer
exist so that adding a real backend later is one module, and captured sessions
are left in the spool as `pending` with the reason recorded in `session.json`.
Until a backend runs locally, `munin mix` writes the mixed-down copy of spec §10
(`mixed.opus`, or `--format mp3`) so a meeting can still be transcribed by hand
elsewhere. `munin split` cuts a recording that turned out to hold two meetings
into two sessions — live at the boundary, or afterwards in the file (D26).
`munin discard` stops a recording that should not have been made and deletes
its audio on the spot; the session record stays, marked `discarded` (D27).
`munin skip --before 2026-10-28 --reason "..."` marks older sessions as
not to be transcribed here, for a backlog already handled elsewhere; they move
to the terminal `skipped` state and keep their audio.
macOS and Windows are designed for but not built.

Frozen contracts for the PoC: [`docs/superpowers/specs/2026-09-14-poc-contracts.md`](docs/superpowers/specs/2026-09-14-poc-contracts.md)
(§16 records what the integration merge reconciled, and what is still open).
PoC status, what was verified live and how to install:
[`docs/superpowers/plans/2026-09-14-poc-status.md`](docs/superpowers/plans/2026-09-14-poc-status.md).

Transcription on this machine: `munin models pull` builds `~/munin/.venv`,
downloads the two Whisper models, and `backend = "local"` in `config.toml`
turns the worker on. Design, deviations and measured numbers:
[`docs/superpowers/specs/2026-10-27-local-backend-v1.md`](docs/superpowers/specs/2026-10-27-local-backend-v1.md).
The GPU-desktop playbook that preceded it, still the reference for pyannote
diarization (not yet wired in):
[`docs/playbooks/2026-09-15-model-setup.md`](docs/playbooks/2026-09-15-model-setup.md).

> This is a public copy of an internal design document. Customer names,
> colleague names and internal project references have been replaced with
> generic descriptors; all counts and measurements are unchanged.

## Development

Runtime code is stdlib-only; the external tools it drives (`pw-record`,
`pw-dump`, `ffmpeg`, `hyprctl`, `omarchy-notification-send`) are subprocesses,
never imports. The only dev dependency is pytest.

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

The test suite is deterministic and offline: no PipeWire, no audio hardware, no
network, nothing that touches the real `~/munin`. Detection runs against
committed JSON fixtures of real PipeWire and Hyprland object shapes, with every
identity replaced by a synthetic one.

Other checks:

```bash
omarchy plugin validate plugin/local.munin   # the Omarchy shell plugin
node tests/plugin/test_model.mjs             # the plugin's pure logic
bash -n install.sh                           # installer syntax
shellcheck install.sh                        # if installed
.venv/bin/python -m compileall -q src
```

Installing on an Omarchy machine (never runs `sudo`; prints what it cannot do):

```bash
./install.sh --dry-run    # print the plan, touch nothing
./install.sh              # venv, plugin, keybind, systemd unit, data root
munin doctor              # 31 checks; exit 5 if any fail
munin selftest            # record a silent test tone through the real capture path; run after system updates
```

Three processes, kept separate on purpose: `munin-rec` captures and never
transcribes, `munin-work` drains the spool, `munin` is the CLI. One script ships
beside them: `munin-audiofix` repairs a Bluetooth headset left as a ghost device
by WirePlumber (D28); `munin-audiofix -n` shows what it would do.

## License

MIT. See [LICENSE](LICENSE).
