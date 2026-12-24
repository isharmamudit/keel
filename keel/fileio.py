"""The one place the engine touches durability primitives.

Everything that writes goes through ``fsync`` here rather than calling
``os.fsync`` directly, and files are opened through an injectable ``opener``.
That exists for a single reason: it lets the power-failure simulator
substitute a fake device that can genuinely lose un-fsynced writes.  Killing
a process cannot test that, because the operating system still owns the dirty
pages and writes them out afterwards, so without this hook the hardest
failure the engine claims to survive would be untestable.
"""

from __future__ import annotations

import os


def default_opener(path: str, mode: str):
    return open(path, mode)


def fsync(handle) -> None:
    sync = getattr(handle, "sync", None)
    if sync is not None:
        sync()
    else:
        handle.flush()
        os.fsync(handle.fileno())
