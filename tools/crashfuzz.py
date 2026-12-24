#!/usr/bin/env python3
"""Kill the process mid-write, over and over, and check what survived.

This is the companion to ``powerfail.py`` and it tests a different thing.
Here the writes really do reach the operating system, so a ``SIGKILL`` cannot
make the kernel forget them: whatever the process had written is still on its
way to the file.  What this does test is that a transaction interrupted part
way through is invisible afterwards, against a real filesystem, with real
fsync, and with no cooperation from the dying process at all - ``SIGKILL``
runs no handler, closes nothing, and flushes nothing.

``powerfail.py`` is the harsher of the two and the one that tests durability.
Run both: between them they cover the process dying and the machine dying.
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import powerfail  # noqa: E402

from keel.engine import Database  # noqa: E402


def worker(path: str, seed: int) -> int:
    """Commit transfers forever, reporting each one, until killed."""
    rng = random.Random(seed)
    db = Database(path)
    powerfail.build(db)
    db.pager.checkpoint()
    sys.stdout.write("ready\n")
    sys.stdout.flush()
    for seq in range(1, 1_000_000):
        powerfail.transfer(db, rng, seq)
        # Printed only after commit returned, so the parent never credits a
        # transaction the engine had not promised was durable.
        sys.stdout.write(f"{seq}\n")
        sys.stdout.flush()
        if seq % powerfail.CHECKPOINT_EVERY == 0:
            db.pager.checkpoint()
    return 0


def trial(index: int, rng: random.Random, workdir: str) -> dict:
    path = os.path.join(workdir, f"t{index}.db")
    process = subprocess.Popen(
        [sys.executable, str(HERE / "crashfuzz.py"), "worker", path, str(index)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    # Wait for the worker to finish building before arming the timer.  A kill
    # that lands during setup tests nothing: there is no workload state yet,
    # and the trial would only measure how long Python takes to start.
    ready = process.stdout.readline()
    if ready.strip() != "ready":
        out, err = process.communicate()
        return {"ok": False, "note": f"worker never became ready: {err.strip()[:200]}",
                "commits": 0, "killed": False}

    time.sleep(rng.uniform(0.05, 0.45))
    if process.poll() is not None:
        out, err = process.communicate()
        return {"ok": False, "note": f"worker exited on its own: {err.strip()[:200]}",
                "commits": 0, "killed": False}
    process.send_signal(signal.SIGKILL)
    out, _err = process.communicate()

    reported = [int(line) for line in out.split() if line.isdigit()]
    commits = reported[-1] if reported else 0

    try:
        db = Database(path)
        replayed = db.pager.recovered_pages
        ok, note = powerfail.check(db, commits)
        db.close()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "note": f"{type(exc).__name__} on reopen: {exc}",
                "commits": commits, "killed": True, "replayed": 0}
    return {"ok": ok, "note": note, "commits": commits, "killed": True, "replayed": replayed}


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "worker":
        return worker(argv[1], int(argv[2]))

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-n", "--trials", type=int, default=40)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    rng = random.Random(args.seed)
    workdir = tempfile.mkdtemp(prefix="keel-crashfuzz-")
    failures = []
    commits = 0
    extra = 0
    replayed = 0
    started = time.time()
    try:
        for index in range(args.trials):
            result = trial(index, rng, workdir)
            commits += result["commits"]
            replayed += result.get("replayed", 0)
            if result["note"] == "extra":
                extra += 1
            if not result["ok"]:
                failures.append(result)
                print(f"FAIL trial {index}: {result['note']}", file=sys.stderr)
            elif args.verbose:
                print(f"ok   trial {index}: {result['commits']} commits, "
                      f"{result.get('replayed', 0)} pages replayed")
            # Each trial gets its own database; drop it so a long run does not
            # fill the disk with hundreds of them.
            for leftover in Path(workdir).glob(f"t{index}.db*"):
                leftover.unlink(missing_ok=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    elapsed = time.time() - started
    print()
    print(f"trials                     {args.trials}")
    print(f"passed                     {args.trials - len(failures)}")
    print(f"failed                     {len(failures)}")
    print(f"transactions committed     {commits}")
    print(f"pages replayed on reopen   {replayed}")
    print(f"killed between fsync and the return of commit  {extra}")
    print(f"elapsed                    {elapsed:.1f}s")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
