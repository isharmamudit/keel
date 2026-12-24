# keel

A small SQL database, written from scratch in Python with no dependencies,
built around a single claim:

> **Kill it at any moment and it comes back consistent.**
> 1,000 simulated power failures and 150 process kills, 45,353 transactions,
> 3,357 writes destroyed. Zero lost commits, zero corrupt files.

<p align="center">
  <img src="docs/session.svg" alt="A keel session: creating a table, inserting rows, querying and updating them" width="760">
</p>

`keel` is a real storage engine: a page-based file, a B+tree, a write-ahead
log, a SQL parser and a query planner that tells you what it chose. It is
about 2,900 lines, every one of them readable, and it exists so that the
sentence "the database survives a crash" can be *demonstrated* rather than
asserted.

```bash
git clone https://github.com/isharmamudit/keel
cd keel
python3 -m keel library.db
```

```sql
keel> CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, year INTEGER);
keel> INSERT INTO books (title, year) VALUES ('Dune', 1965), ('Solaris', 1961);
keel> SELECT title FROM books WHERE year < 1964;
title
-------
Solaris
(1 row)
```

No installation, no dependencies, Python 3.10 or newer. `.help` lists the
dot-commands; everything else is SQL.

---

## The part that matters

Every database says it is crash-safe. The interesting question is how you
would know, and the honest answer is that **killing a process does not test
it**. When a process dies, the kernel still holds its dirty pages and writes
them out afterwards. Nothing is lost. So a test that kills processes proves
that a half-finished transaction is invisible — real, worth having — while
saying nothing at all about the failure the write-ahead log actually exists
for, which is the machine losing power with writes still in flight.

So `keel` is tested two ways.

### 1. The machine loses power

[`keel/device.py`](keel/device.py) is a simulated block device, and it is
deliberately crueller than real hardware:

- a write goes to a pending list, not to storage;
- `fsync` is the **only** thing that makes pending writes durable;
- on power loss every pending write is independently **kept**, **dropped**, or
  **torn** — truncated at a sector boundary, so only its first part landed.

Dropping writes independently rather than as a trailing run also models
reordering: a later write can survive while an earlier one is lost. Any
engine that quietly assumes writes reach the disk in the order it issued them
fails here, and deserves to.

[`tools/powerfail.py`](tools/powerfail.py) runs a transactional workload,
cuts the power at a randomly chosen instant, reboots, and checks what
survived:

```
$ python3 tools/powerfail.py -n 1000

trials                      1000
passed                      1000
failed                      0
transactions committed      16564
writes kept on power loss   2629
writes dropped              2034
writes torn mid-sector      1323
trials that replayed the log 828
pages replayed              4878
crashes after fsync, before commit returned  515
```

### 2. The process is killed

[`tools/crashfuzz.py`](tools/crashfuzz.py) does the other half against a real
filesystem with real `fsync`, using `SIGKILL`, which runs no handler, closes
nothing and flushes nothing:

```
$ python3 tools/crashfuzz.py -n 150

trials                     150
passed                     150
failed                     0
transactions committed     28789
pages replayed on reopen   537
killed between fsync and the return of commit  13
elapsed                    49.4s
```

### What "consistent" is checked against

Two invariants, and the second is the one with teeth:

1. Accounts hold a fixed total, and every transfer moves money between two of
   them. The total can only change if a transaction was applied in part.
2. An audit table records every transfer with both accounts and the amount.
   **Replaying the audit log from the starting balances has to reproduce
   every account row exactly.**

Plus a full structural check of the file: every page accounted for, every
tree ordered and within its parents' bounds, every index agreeing with its
table.

The first version of this harness had only invariant 1, and it was far too
weak. With a small table both sides of a transfer live on the same page, so a
half-applied transaction still balanced, and an audit row that survived
without its matching money movement was indistinguishable from a transaction
that committed just before the crash. Three of the six mutations below
sailed straight through it. Cross-checking the two tables against each other
is what closed the gap.

### Proving the tests can fail

A crash harness that always passes is indistinguishable from one that tests
nothing, so the durability logic was deliberately broken, six ways, to check
the harness notices:

| Mutation | Result |
| --- | --- |
| Don't `fsync` the log before `commit` returns | **caught** — 145/250 trials |
| Checkpoint retires the log before the file is durable | **caught** — 4/250 trials |
| Replay frames written past the last commit marker | **caught** — 10/250 trials |
| Leave the header page out of the commit batch | **caught** — 250/250 trials |
| Write pages to the file but never to the log | **caught** — 167/250 trials |
| Accept frames without verifying the checksum chain | *survives* — see below |

The last one is the interesting result, and it is not a hole in the engine.
The checksum chain guards against a frame that is damaged on disk, and the
power-loss harness cannot produce one: a frame that has been `fsync`ed is
never touched again by the device, and a frame that has *not* been `fsync`ed
is already discarded for lacking a commit marker. There is also a second
reason it cannot bite. The commit marker always rides on page 0, whose entire
meaningful content is 28 bytes — inside the first sector — so even a torn
commit frame still reads back correctly.

Rather than contrive a scenario, the chain is tested head-on in
[`tests/test_storage.py`](tests/test_storage.py), by damaging a committed
frame directly and asserting that recovery refuses to replay it. Saying which
test covers what, and why one harness cannot reach it, seemed better than
quietly reporting six out of six.

---

## How it works

### Commit

```
1. Append every modified page to the log, page 0 last, carrying the commit marker.
2. fsync the log.                 <-- the transaction is durable at this instant
3. Copy those pages into the database file, unsynced.
```

Step 3 is pure optimisation. It means ordinary reads can come from the
database file alone, with no log index to consult. If the process dies
between 2 and 3, the next open replays the log and redoes it; replay is
idempotent, so redoing work that already landed is harmless.

A **checkpoint** fsyncs the database file and only *then* resets the log.
That order cannot be swapped — reversing it leaves a window where the file is
not yet durable and the log that could repair it is already gone. That is
mutation 2 in the table above, and it is why checkpointing is tested with
crash points at `fsync` boundaries and not only during writes.

Two details earn their keep:

**Whole pages, not deltas.** A page that was half-written when the power went
out fails its checksum and is not replayed, and the database file still holds
the old, intact copy. Nothing is ever overwritten in place until the new
version is safely in the log.

**Page 0 goes last.** It holds the page count and the freelist head, so it is
the page whose arrival makes every other page in the batch reachable. Putting
it last also means a log tail from an unfinished transaction can never end on
a commit frame, whatever the device did with the writes.

### Storage

- **Pages** are 4 KiB. Freed pages go on a freelist and get reused.
- **B+tree** keyed by opaque bytes. Keys are encoded so that lexicographic
  byte order matches natural order — integers get their sign bit flipped,
  because two's complement puts `-1` above `1` otherwise.
- **Overflow pages** hold values too large for a node, so a 30 KB value is
  fine. Cells are capped so at least four fit per page; without that, a few
  large values would degenerate the tree towards a linked list.
- **Nodes are decoded, edited and re-encoded whole.** In an engine that wrote
  single cells to disk that would be wasteful, but every page here already
  travels through the log as a full image, so it costs no extra I/O and
  removes the entire class of bugs that comes with in-place slot and
  free-space juggling.

One bug worth recording, because it is the kind that hides. An index entry is
the indexed value followed by a rowid, so duplicates can coexist and an
equality lookup is a prefix scan. That only works if the value part is
self-delimiting, and the first version was not: `encode("c3")` is a prefix of
`encode("c30")`, so looking up `'c3'` also swept in every `'c3…'` and then
read part of the text where it expected a rowid. Text and blobs now carry a
terminator, with `0x00` escaped as `0x00 0xFF` and `0x00 0x00` ending the
value — and because `0x00 0x00` sorts below everything, ordering survives the
escaping. [`tests/test_engine.py`](tests/test_engine.py) pins it down.

### The planner says what it chose

An index that silently fails to be used is indistinguishable from an index
that does not exist, so `EXPLAIN` prints the access path:

<p align="center">
  <img src="docs/plan.svg" alt="EXPLAIN showing a primary key lookup, a range scan, a full scan, and the same query switching to an index lookup once one exists" width="760">
</p>

---

## Measurements

All from [`tools/bench.py`](tools/bench.py) on 20,000 rows. `--ci` re-checks
the properties that would quietly stop being true if the planner or the tree
regressed.

| Lookup | Time | Pages read |
| --- | --- | --- |
| Primary key | 107 µs | 4.0 |
| Selective index (1 row matches) | 288 µs | 10.0 |
| Weak index (~103 rows match) | 7.11 ms | 296.8 |
| No index — full scan | 49.83 ms | 611.0 |

The third row is worth dwelling on: indexing a column where a hundred rows
share each value barely halves the work, because every match costs its own
descent back into the table. An index is not free and is not always a win,
and this is the number that shows it.

| Keys | Depth | Leaves | Pages | Build | Full scan | Bytes/row |
| --- | --- | --- | --- | --- | --- | --- |
| 1,000 | 2 | 16 | 18 | 0.06 s | 0.001 s | 74 |
| 10,000 | 2 | 159 | 161 | 0.75 s | 0.006 s | 66 |
| 100,000 | 3 | 1,593 | 1,603 | 10.04 s | 0.088 s | 66 |

Committing 2,000 rows one transaction at a time takes **2.52 s**; the same
rows in one transaction take **0.21 s**. The twelvefold gap is the cost of
durability — each commit is an `fsync`, and an `fsync` is by a wide margin
the slowest thing the engine does.

---

## What it does not do

Stated plainly, because a list of features is less useful than a list of
walls you will hit:

- **No joins and no `GROUP BY`.** One table per query. `COUNT`, `SUM`, `MIN`,
  `MAX` and `AVG` work, over the whole result.
- **Deletes do not rebalance.** A leaf that empties stays in the tree as an
  empty node. Searches and scans stay correct, but a table that is filled and
  emptied holds onto its pages until it is dropped. This is the largest
  single piece deliberately missing.
- **Dropping a table releases its catalog entry, not its pages.** There is no
  `VACUUM`.
- **One process at a time.** No file locking, no readers concurrent with a
  writer. Two processes opening the same database will corrupt it.
- **No `ALTER TABLE`**, no views, no triggers, no foreign keys, no subqueries.
- **Keys are capped at 512 bytes.** Values are not.
- **It is Python.** Roughly 10,000 inserts a second in one transaction. SQLite
  is several hundred times faster and you should use SQLite.

---

## Layout

```
keel/
  keys.py       order-preserving key encoding, and the composite-key terminator
  record.py     row encoding
  wal.py        the write-ahead log: frames, the checksum chain, recovery
  pager.py      pages, transactions, commit, checkpoint, the freelist
  btree.py      the B+tree, overflow pages, and the integrity walk
  sql.py        tokeniser and recursive-descent parser
  engine.py     catalog, planner, execution, integrity check
  device.py     the simulated block device that can lose power
  cli.py        the REPL
tools/
  powerfail.py  simulated power loss
  crashfuzz.py  SIGKILL against a real filesystem
  bench.py      measurements, and the CI guards
  termshot.py   renders the SVGs in this README from a real session
tests/          98 tests, standard library only
```

Run everything:

```bash
python3 -m unittest discover -s tests -t .
python3 tools/powerfail.py -n 300
python3 tools/crashfuzz.py -n 60
python3 tools/bench.py
```

---

Day 10 of a 365-day build streak. MIT licensed.
