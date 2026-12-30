"""Bounded windowed engine spawns for the live suites.

Every windowed Godot launch goes through run_windowed: its per-spawn bound
stays far under the operator's 300-second engine-command cap, and one stalled
launch fails named and marks the process so every later windowed launch in
the same run fails in milliseconds instead of stalling again. A runner whose
display or GPU cannot serve windowed renders therefore ends as a named
failure inside the cap, never as a bare harness kill with no artifacts.

Headless launches do not go through this helper: they work without a display
and must not be aborted by a windowed stall.
"""

import math
import numbers
import os
import subprocess

STALL_FLAG = "NM_WINDOWED_STALLED"
STALL_MESSAGE = (
    "a windowed engine launch stalled past its bound; later windowed "
    "launches fail immediately because the environment cannot run them"
)

# Signatures of a runner that has no display server at all. The engine prints
# these and exits non-zero before it can create a window, so a live render
# assertion would report a false regression against code that never ran.
NO_DISPLAY_MARKERS = (
    "all display drivers failed",
    "Unable to create DisplayServer",
    "Can't create the Wayland display server",
    "Could not initialize the Wayland thread",
    "Unable to open X display",
    "libXcursor.so.1: cannot open shared object file",
)


def no_display_reason(output):
    """Return the display-driver signature in `output`, or None.

    Only the named driver-initialisation failures count: a render failure
    after a display exists must keep failing its assertions.
    """
    for marker in NO_DISPLAY_MARKERS:
        if marker in output:
            return marker
    return None

# The operator's per-engine-command cap. A bound above it can never fire
# before the harness kills the whole step, so it is rejected as malformed.
ENGINE_CAP_SECONDS = 300


def _reject_malformed(args, timeout):
    """Refuse malformed spawn options before anything is launched.

    A malformed call is a programming error, never evidence that the
    environment cannot run windowed launches: it must raise its own named
    error and must not set the stall flag, which would fail every later
    windowed launch in the run.

    Returns the validated command words so the caller spawns exactly what
    was checked: consuming a one-shot iterable twice would otherwise hand
    the exhausted iterator to subprocess.run and fail inside the spawn.
    """
    if isinstance(args, (str, bytes)):
        raise TypeError(
            "run_windowed args must be a sequence of command words, not "
            f"{type(args).__name__}: pass ['godot', ...] so the argv is "
            "explicit and no shell parses it"
        )
    try:
        words = list(args)
    except TypeError:
        raise TypeError(
            "run_windowed args must be a sequence of command words, not "
            f"{type(args).__name__}"
        ) from None
    if not words:
        raise ValueError("run_windowed args must name a command, got an empty sequence")
    for word in words:
        if isinstance(word, bytes) or not isinstance(word, (str, os.PathLike)):
            raise TypeError(
                "run_windowed args entries must be str or path-like, got "
                f"{type(word).__name__}: {word!r}"
            )
    if isinstance(timeout, bool) or not isinstance(timeout, numbers.Real):
        raise TypeError(
            "run_windowed timeout must be a real number of seconds, not "
            f"{type(timeout).__name__}: {timeout!r}"
        )
    if timeout <= 0:
        raise ValueError(
            f"run_windowed timeout must be positive, got {timeout!r}: a "
            "non-positive bound cannot bound a launch"
        )
    # NaN compares False against every bound, so it would slip through both
    # the positivity check and the cap and reach the spawn unbounded.
    if not math.isfinite(timeout):
        raise ValueError(
            f"run_windowed timeout must be a finite number of seconds, got "
            f"{timeout!r}: no bound can fire for a non-finite timeout"
        )
    if timeout > ENGINE_CAP_SECONDS:
        raise ValueError(
            f"run_windowed timeout must stay within the {ENGINE_CAP_SECONDS}-second "
            f"engine-command cap, got {timeout!r}"
        )
    return words


def run_windowed(args, *, timeout, **kwargs):
    """Run a windowed engine launch under its named bound.

    Malformed options raise TypeError or ValueError before any spawn, and
    leave the stall flag untouched. A valid launch raises RuntimeError
    immediately when an earlier launch in this process stalled, and
    subprocess.TimeoutExpired (after setting the stall flag) when this
    launch stalls, so the failure always names its cause.
    """
    words = _reject_malformed(args, timeout)
    if os.environ.get(STALL_FLAG):
        raise RuntimeError(STALL_MESSAGE)
    try:
        return subprocess.run(words, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        os.environ[STALL_FLAG] = "1"
        raise
