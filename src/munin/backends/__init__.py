"""Backend registry.

FROZEN: see docs/superpowers/specs/2026-09-14-poc-contracts.md, section 10.
"""

from __future__ import annotations

from munin.backends.base import (
    Backend,
    BackendUnavailable,
    Transcript,
    TranscriptSegment,
)

__all__ = [
    "Backend",
    "BackendUnavailable",
    "Transcript",
    "TranscriptSegment",
    "get_backend",
]


def get_backend(name: str, config=None) -> Backend:
    """Return the named backend.

    ``config`` is additive to the frozen one-argument form: ``local`` needs
    its ``[transcribe.local]`` table and the data root, and loads the config
    itself when the caller did not pass one.
    """
    if name == "none":
        from munin.backends.none import NoneBackend

        return NoneBackend()
    if name == "local":
        from munin.backends.local import LocalBackend
        from munin.config import load as load_config

        return LocalBackend(config if config is not None else load_config())
    raise NotImplementedError(f"backend {name!r} is not implemented in this build")
