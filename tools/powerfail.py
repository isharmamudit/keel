#!/usr/bin/env python3
"""Power-failure testing against a simulated device.

Each trial runs a transactional workload until a chosen write, at which point
the machine loses power: pending writes are independently kept, dropped, or
torn at a sector boundary.  The database is then reopened from whatever
survived and checked.

The workload keeps two invariants that together pin down atomicity and
durability:

* Accounts hold a fixed total.  Every transfer moves money between two of
  them, so the total can only change if a transaction was applied in part.
* An audit table records every transfer, numbered from one, with the two
  accounts and the amount.  Replaying the audit log from the starting
  balances has to reproduce the account rows **exactly**.

The second invariant is the one with teeth, and the first version of this
harness did not have it.  Checking only the total missed a whole class of
failure: both sides of a transfer live on the same page when the table is
small, so a half-applied transaction still balanced, and an audit row that
survived without its matching money movement looked like a transaction that
committed just before the crash.  Cross-checking the two tables against each
other closes that gap, and account rows are padded so that they span many
pages rather than sharing one.

After recovery, the number of audit rows must be either exactly the number of
commits the workload saw return, or one more.  One more is not a bug and is
the interesting case: the crash landed after the log was fsynced but before
``commit`` returned, so the transaction really was durable and the caller
simply never found out.  Fewer is a lost commit, and that is a hard failure.
"""

from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from keel.device import PowerFailure, SimulatedDevice
from keel.engine import Database

ACCOUNTS = 60
START = 1000
TOTAL = ACCOUNTS * START
PAD = "x" * 180          # pushes the accounts table across many pages
CHECKPOINT_EVERY = 3
PATH = "sim.db"


def build(db: Database) -> None:
    db.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, balance INTEGER NOT NULL, pad TEXT)")
    db.execute("CREATE TABLE audit (seq INTEGER PRIMARY KEY, src INTEGER, dst INTEGER, amount INTEGER)")
    values = ",".join(f"({i},{START},'{PAD}')" for i in range(1, ACCOUNTS + 1))
    db.execute(f"INSERT INTO accounts (id,balance,pad) VALUES {values}")


def transfer(db: Database, rng: random.Random, seq: int) -> None:
    source = rng.randint(1, ACCOUNTS)
    target = rng.randint(1, ACCOUNTS)
    while target == source:
        target = rng.randint(1, ACCOUNTS)
    amount = rng.randint(1, 100)
    db.execute("BEGIN")
    db.execute(f"UPDATE accounts SET balance = balance - {amount} WHERE id = {source}")
    db.execute(f"UPDATE accounts SET balance = balance + {amount} WHERE id = {target}")
    db.execute(f"INSERT INTO audit (seq, src, dst, amount) VALUES ({seq},{source},{target},{amount})")
    db.execute("COMMIT")


def check(db: Database, commits: int) -> tuple[bool, str]:
    structural = db.integrity_check()
    if structural:
        return False, f"integrity: {structural[0]}"
    accounts = db.execute("SELECT id, balance FROM accounts ORDER BY id").rows
    if len(accounts) != ACCOUNTS:
        return False, f"{len(accounts)} account rows, expected {ACCOUNTS}"
    total = sum(balance for _id, balance in accounts)
    if total != TOTAL:
        return False, f"accounts total {total}, expected {TOTAL}"

    audit = db.execute("SELECT seq, src, dst, amount FROM audit ORDER BY seq").rows
    seqs = [row[0] for row in audit]
    if seqs != list(range(1, len(seqs) + 1)):
        missing = sorted(set(range(1, (max(seqs) if seqs else 0) + 1)) - set(seqs))
        return False, f"audit rows are not contiguous; missing {missing[:8]}"
    if len(seqs) < commits:
        return False, f"lost a committed transaction: {len(seqs)} rows but {commits} commits returned"
    if len(seqs) > commits + 1:
        return False, f"{len(seqs)} rows from {commits} commits: a transaction appeared from nowhere"

    # Replay the audit log over the starting balances.  Any transaction that
    # landed in one table but not the other shows up right here.
    expected = {index: START for index in range(1, ACCOUNTS + 1)}
    for _seq, src, dst, amount in audit:
        expected[src] -= amount
        expected[dst] += amount
    for account_id, balance in accounts:
        if balance != expected[account_id]:
            return False, (f"account {account_id} holds {balance} but the audit log "
                           f"says {expected[account_id]}")
    return True, "extra" if len(seqs) == commits + 1 else "exact"


def trial(seed: int) -> dict:
    rng = random.Random(seed)
    device = SimulatedDevice()
    db = Database(PATH, opener=device)
    build(db)
    db.pager.checkpoint()

    # Choose the crash point from the writes the workload itself performs, so
    # it lands inside real transaction machinery rather than during setup.
    baseline = device.events
    device.fail_after_writes = baseline + rng.randint(1, 400)

    commits = 0
    try:
        for seq in range(1, 10_000):
            transfer(db, rng, seq)
            commits = seq
            # Checkpointing inside the crash window means the crash can land
            # during one, which is its own ordering hazard.
            if seq % CHECKPOINT_EVERY == 0:
                db.pager.checkpoint()
    except PowerFailure:
        pass

    reached = device.events - baseline
    tally = device.power_fail(rng)
    rebooted = device.reboot()

    # A database that will not open, or that returns garbage, is a failure of
    # exactly the kind being tested, so it is reported rather than raised.
    try:
        recovered = Database(PATH, opener=rebooted)
        ok, note = check(recovered, commits)
        pages_recovered = recovered.pager.recovered_pages
    except Exception as exc:  # noqa: BLE001 - any failure to reopen counts
        return {
            "seed": seed, "ok": False,
            "note": f"{type(exc).__name__} on reopen: {exc}",
            "commits": commits, "writes": reached, "pages_recovered": 0, **tally,
        }
    return {
        "seed": seed,
        "ok": ok,
        "note": note,
        "commits": commits,
        "writes": reached,
        "pages_recovered": pages_recovered,
        **tally,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-n", "--trials", type=int, default=200)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    failures = []
    totals = {"commits": 0, "kept": 0, "dropped": 0, "torn": 0, "pages_recovered": 0}
    extra = 0
    recovering = 0
    for index in range(args.trials):
        result = trial(args.seed + index)
        for key in totals:
            totals[key] += result[key]
        if result["note"] == "extra":
            extra += 1
        if result["pages_recovered"]:
            recovering += 1
        if not result["ok"]:
            failures.append(result)
            print(f"FAIL seed={result['seed']}: {result['note']}", file=sys.stderr)
        elif args.verbose:
            print(f"ok   seed={result['seed']} commits={result['commits']} "
                  f"recovered={result['pages_recovered']} {result['note']}")

    print()
    print(f"trials                      {args.trials}")
    print(f"passed                      {args.trials - len(failures)}")
    print(f"failed                      {len(failures)}")
    print(f"transactions committed      {totals['commits']}")
    print(f"writes kept on power loss   {totals['kept']}")
    print(f"writes dropped              {totals['dropped']}")
    print(f"writes torn mid-sector      {totals['torn']}")
    print(f"trials that replayed the log {recovering}")
    print(f"pages replayed              {totals['pages_recovered']}")
    print(f"crashes after fsync, before commit returned  {extra}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
