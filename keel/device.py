"""A simulated block device that can lose power.

A real file on a real filesystem will not drop writes just because the
process died: the kernel still holds the dirty pages and flushes them later.
So killing a process tests that a half-finished *transaction* is not visible,
which is atomicity, but it never tests what happens when writes the engine
was told to make simply never reach the platter.  That is the failure the
log exists for, and this device is how it gets tested.

The model is deliberately harsher than most real hardware:

* A write goes to a pending list, not to durable storage.
* ``fsync`` is the only thing that moves pending writes to durable storage.
* On power loss each pending write is independently kept, dropped, or **torn**
  — truncated at a sector boundary so only its first part landed.

Dropping writes independently rather than as a suffix also models reordering:
a later write can survive while an earlier one is lost.  An engine that
quietly depends on writes reaching the disk in the order it issued them will
fail here, and should.
"""

from __future__ import annotations

import random

SECTOR = 512


class PowerFailure(Exception):
    """Raised inside a write to stop the workload at an arbitrary instant."""


class DeviceFile:
    def __init__(self, device: "SimulatedDevice", path: str, mode: str):
        self.device = device
        self.path = path
        self.position = 0
        self.closed = False
        if "w" in mode:
            device.live[path] = bytearray()
            device.durable.setdefault(path, bytearray())
            device.pending[path] = [("truncate", 0)]
        else:
            device.live.setdefault(path, bytearray())
            device.durable.setdefault(path, bytearray())
            device.pending.setdefault(path, [])

    # -- file protocol -------------------------------------------------

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.position = offset
        elif whence == 1:
            self.position += offset
        else:
            self.position = len(self.device.live[self.path]) + offset
        return self.position

    def tell(self) -> int:
        return self.position

    def read(self, size: int = -1) -> bytes:
        data = self.device.live[self.path]
        end = len(data) if size < 0 else min(len(data), self.position + size)
        out = bytes(data[self.position:end])
        self.position = end
        return out

    def write(self, data: bytes) -> int:
        self.device.note_write()
        live = self.device.live[self.path]
        end = self.position + len(data)
        if len(live) < end:
            live.extend(bytes(end - len(live)))
        live[self.position:end] = data
        self.device.pending[self.path].append(("write", self.position, bytes(data)))
        self.position = end
        return len(data)

    def truncate(self, size: int | None = None) -> int:
        if size is None:
            size = self.position
        live = self.device.live[self.path]
        if len(live) < size:
            live.extend(bytes(size - len(live)))
        else:
            del live[size:]
        self.device.pending[self.path].append(("truncate", size))
        return size

    def flush(self) -> None:
        """A flush moves bytes out of the process, not onto the platter."""

    def sync(self) -> None:
        self.device.sync(self.path)

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class SimulatedDevice:
    def __init__(self, fail_after_writes: int | None = None):
        self.durable: dict[str, bytearray] = {}
        self.pending: dict[str, list] = {}
        self.live: dict[str, bytearray] = {}
        self.writes = 0
        self.syncs = 0
        self.events = 0
        self.fail_after_writes = fail_after_writes

    # The pager and wal call ``opener(path, mode)`` and ``opener.size_of(path)``.
    def __call__(self, path: str, mode: str) -> DeviceFile:
        return DeviceFile(self, path, mode)

    open = __call__

    def size_of(self, path: str):
        data = self.live.get(path)
        return None if data is None else len(data)

    def note_write(self) -> None:
        self.writes += 1
        self._tick("write")

    def _tick(self, what: str) -> None:
        """Count a point at which the power could go out.

        Syncs count as well as writes.  Without that, the instant *between*
        two syncs is unreachable, and that instant is exactly where an engine
        that syncs things in the wrong order goes wrong - it performs no write
        there, so a write-only crash point can never land in it.
        """
        self.events += 1
        if self.fail_after_writes is not None and self.events > self.fail_after_writes:
            raise PowerFailure(f"power lost at event {self.events} (a {what})")

    def sync(self, path: str) -> None:
        self.syncs += 1
        self._apply(path, self.pending.get(path, []))
        self.pending[path] = []
        # Counted after the data lands: this models losing power once this
        # sync has completed but before whatever was meant to follow it.
        self._tick("sync")

    def _apply(self, path: str, operations) -> None:
        data = self.durable.setdefault(path, bytearray())
        for operation in operations:
            if operation[0] == "truncate":
                size = operation[1]
                if len(data) < size:
                    data.extend(bytes(size - len(data)))
                else:
                    del data[size:]
            else:
                _kind, offset, payload = operation
                end = offset + len(payload)
                if len(data) < end:
                    data.extend(bytes(end - len(data)))
                data[offset:end] = payload

    # -- the interesting part -------------------------------------------

    def power_fail(self, rng: random.Random) -> dict:
        """Drop the machine's power.

        Returns a tally of what happened to the pending writes, which the
        harness reports: a run where nothing was ever lost or torn would pass
        while testing nothing.
        """
        tally = {"kept": 0, "dropped": 0, "torn": 0}
        for path, operations in self.pending.items():
            surviving = []
            for operation in operations:
                roll = rng.random()
                if operation[0] == "truncate":
                    # A truncate either happened or it did not.
                    if roll < 0.5:
                        surviving.append(operation)
                        tally["kept"] += 1
                    else:
                        tally["dropped"] += 1
                    continue
                _kind, offset, payload = operation
                if roll < 0.45:
                    surviving.append(operation)
                    tally["kept"] += 1
                elif roll < 0.75:
                    tally["dropped"] += 1
                else:
                    sectors = max(1, len(payload) // SECTOR)
                    landed = rng.randrange(0, sectors) * SECTOR
                    if landed == 0:
                        tally["dropped"] += 1
                    else:
                        surviving.append(("write", offset, payload[:landed]))
                        tally["torn"] += 1
            self._apply(path, surviving)
        self.pending = {path: [] for path in self.pending}
        self.live = {path: bytearray(data) for path, data in self.durable.items()}
        return tally

    def reboot(self) -> "SimulatedDevice":
        """A fresh device holding only what survived."""
        machine = SimulatedDevice()
        machine.durable = {path: bytearray(data) for path, data in self.durable.items()}
        machine.live = {path: bytearray(data) for path, data in self.durable.items()}
        machine.pending = {path: [] for path in self.durable}
        return machine
