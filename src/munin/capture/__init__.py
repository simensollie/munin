"""Platform factory for the capture layer.

The only module in the package that consults ``sys.platform``. Platform modules
are imported lazily so that importing ``munin.capture`` on a machine missing a
platform's tooling still works (spec 16.5).

FROZEN: see docs/superpowers/specs/2026-09-14-poc-contracts.md, section 5.
"""

from __future__ import annotations

import importlib
import sys

from munin.capture.base import (
    CaptureError,
    CaptureResult,
    CaptureTarget,
    Capturer,
    SessionRef,
    segment_filenames,
)

__all__ = [
    "CaptureError",
    "CaptureResult",
    "CaptureTarget",
    "Capturer",
    "SessionRef",
    "get_capturer",
    "get_selftest",
    "recover_capture",
    "segment_filenames",
]

_MODULES: dict[str, tuple[str, str]] = {
    "linux": ("munin.capture.linux", "PipewireCapturer"),
    "darwin": ("munin.capture.macos", "ScreenCaptureKitCapturer"),
    "win32": ("munin.capture.windows", "WasapiCapturer"),
}


def recover_capture(platform: str | None = None) -> list[str]:
    """Undo whatever a crashed capture left behind on the audio server.

    The Linux capturer gives each recording a private sink and moves the
    meeting application's streams onto it; a daemon that was SIGKILLed
    mid-meeting never puts them back. This is the platform-free seam the daemon
    calls at startup so that it never has to know that. A platform module
    without a ``recover`` has nothing to undo, which is not an error.

    Returns one human-readable line per action taken, for the log.
    """
    key = platform or sys.platform
    entry = _MODULES.get(key)
    if entry is None:
        return []
    try:
        module = importlib.import_module(entry[0])
    except (ImportError, NotImplementedError):
        return []
    recover = getattr(module, "recover", None)
    if recover is None:
        return []
    return list(recover() or [])


def get_capturer(platform: str | None = None) -> type[Capturer]:
    """Return the :class:`Capturer` subclass for ``platform`` (default: this one).

    Raises ``NotImplementedError`` for a platform Munin does not capture on yet.
    """
    key = platform or sys.platform
    try:
        module_name, class_name = _MODULES[key]
    except KeyError:
        raise NotImplementedError(f"no capture backend for platform {key!r}") from None
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError:
        raise NotImplementedError(
            f"capture backend {module_name} is not implemented yet"
        ) from None
    return getattr(module, class_name)


def get_selftest(platform: str | None = None):
    """The capture self-test module for ``platform``, or ``None`` where there is none.

    A module with ``toolchain_versions()`` and ``record_tone(tone, out, rate=)``;
    :mod:`munin.selftest` owns everything platform-free around them.
    """
    key = platform or sys.platform
    if not key.startswith("linux"):
        return None
    return importlib.import_module("munin.capture.selftest_linux")
