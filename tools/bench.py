#!/usr/bin/env python3
"""Measurements for the README, and a CI guard on the ones that matter.

Every number printed here was produced by running the thing, not estimated.
``--ci`` re-checks the handful of properties that would quietly stop being
true if the planner or the tree regressed, and fails if they do.
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from keel.btree import BTree
from keel.engine import Database
from keel.keys import encode_key
from keel.pager import Pager


def timed(function):
    start = time.perf_counter()
    value = function()
    return value, time.perf_counter() - start


def fresh(directory: str, name: str) -> Database:
    path = os.path.join(directory, name)
    for suffix in ("", "-wal"):
        if os.path.exists(path + suffix):
            os.unlink(path + suffix)
    return Database(path)


def bench_inserts(directory: str, rows: int) -> dict:
    """One transaction per row against one transaction for all of them.

    The gap is the cost of durability: each commit is an fsync, and an fsync
    is the slowest thing the engine does by a wide margin.
    """
    db = fresh(directory, "a.db")
    rng = random.Random(1)
    _, alone = timed(lambda: [
        db.execute(f"INSERT INTO t (id,v) VALUES ({i},'{rng.randrange(10**6)}')")
        for i in range(1, rows + 1)
    ] if db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)") else None)
    db.close()

    db = fresh(directory, "b.db")
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    rng = random.Random(1)
    values = ",".join(f"({i},'{rng.randrange(10 ** 6)}')" for i in range(1, rows + 1))

    def batched():
        db.execute("BEGIN")
        db.execute(f"INSERT INTO t (id,v) VALUES {values}")
        db.execute("COMMIT")

    _, together = timed(batched)
    commits = db.pager.stats["commits"]
    db.close()
    return {"rows": rows, "alone": alone, "together": together,
            "ratio": alone / together if together else 0, "batched_commits": commits}


def bench_lookup(directory: str, rows: int) -> dict:
    db = fresh(directory, "c.db")
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, city TEXT, tag TEXT, n INTEGER)")
    rng = random.Random(2)
    db.execute("BEGIN")
    for start in range(1, rows + 1, 500):
        chunk = ",".join(f"({i},'c{rng.randrange(200)}','t{i}',{rng.randrange(1000)})"
                         for i in range(start, min(start + 500, rows + 1)))
        db.execute(f"INSERT INTO t (id,city,tag,n) VALUES {chunk}")
    db.execute("COMMIT")

    targets = [rng.randrange(1, rows + 1) for _ in range(200)]

    before = db.pager.stats["pages_read"]
    _, by_key = timed(lambda: [db.execute(f"SELECT * FROM t WHERE id = {t}") for t in targets])
    key_pages = db.pager.stats["pages_read"] - before

    before = db.pager.stats["pages_read"]
    _, by_scan = timed(lambda: [db.execute(f"SELECT * FROM t WHERE n = {t % 1000}")
                                for t in targets[:20]])
    scan_pages = db.pager.stats["pages_read"] - before

    db.execute("CREATE INDEX t_city ON t (city)")
    db.execute("CREATE INDEX t_tag ON t (tag)")

    # Roughly 1/200 of the table shares a city, so each lookup still has to
    # fetch about a hundred rows, and every one of those is its own descent.
    before = db.pager.stats["pages_read"]
    _, by_index = timed(lambda: [db.execute(f"SELECT * FROM t WHERE city = 'c{t % 200}'")
                                 for t in targets[:20]])
    index_pages = db.pager.stats["pages_read"] - before

    # One row per tag: this is the case an index is actually for.
    before = db.pager.stats["pages_read"]
    _, by_tag = timed(lambda: [db.execute(f"SELECT * FROM t WHERE tag = 't{t}'")
                               for t in targets])
    tag_pages = db.pager.stats["pages_read"] - before

    matches = len(db.execute("SELECT id FROM t WHERE city = 'c7'").rows)
    db.close()
    return {
        "rows": rows,
        "key_us": by_key / len(targets) * 1e6,
        "key_pages": key_pages / len(targets),
        "scan_ms": by_scan / 20 * 1e3,
        "scan_pages": scan_pages / 20,
        "index_ms": by_index / 20 * 1e3,
        "index_pages": index_pages / 20,
        "index_matches": matches,
        "tag_us": by_tag / len(targets) * 1e6,
        "tag_pages": tag_pages / len(targets),
    }


def bench_tree(directory: str) -> list[dict]:
    out = []
    for count in (1_000, 10_000, 100_000):
        path = os.path.join(directory, f"t{count}.db")
        pager = Pager(path)
        pager.open()
        pager.begin()
        tree = BTree(pager)
        root = tree.create()
        keys = list(range(count))
        random.Random(3).shuffle(keys)
        start = time.perf_counter()
        for key in keys:
            root = tree.insert(root, encode_key(key), b"payload-of-some-length")
        build = time.perf_counter() - start
        pager.commit()
        stats = tree.stats(root)
        start = time.perf_counter()
        total = sum(1 for _ in tree.scan(root))
        scan = time.perf_counter() - start
        pager.close()
        out.append({"count": count, "depth": stats["depth"], "leaves": stats["leaves"],
                    "pages": pager.page_count, "build_s": build, "scan_s": scan,
                    "scanned": total,
                    "bytes_per_row": pager.page_count * 4096 / count})
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ci", action="store_true", help="assert the properties instead of printing")
    parser.add_argument("--rows", type=int, default=20_000)
    args = parser.parse_args(argv)

    directory = tempfile.mkdtemp(prefix="keel-bench-")
    try:
        inserts = bench_inserts(directory, 2_000)
        lookup = bench_lookup(directory, args.rows)
        trees = bench_tree(directory)

        if args.ci:
            problems = []
            if lookup["key_pages"] > lookup["scan_pages"] / 10:
                problems.append(
                    f"a primary key lookup read {lookup['key_pages']:.1f} pages against "
                    f"{lookup['scan_pages']:.1f} for a scan; the index is not paying for itself")
            if lookup["index_pages"] >= lookup["scan_pages"]:
                problems.append(
                    f"an index lookup read {lookup['index_pages']:.1f} pages, no better than "
                    f"the {lookup['scan_pages']:.1f} a full scan reads")
            if lookup["tag_pages"] > lookup["scan_pages"] / 20:
                problems.append(
                    f"a selective index lookup read {lookup['tag_pages']:.1f} pages against "
                    f"{lookup['scan_pages']:.1f} for a scan")
            for row in trees:
                expected = 4 if row["count"] > 50_000 else 3
                if row["depth"] > expected:
                    problems.append(
                        f"{row['count']} keys produced a tree {row['depth']} levels deep")
                if row["scanned"] != row["count"]:
                    problems.append(
                        f"scanning {row['count']} keys returned {row['scanned']}")
            if inserts["batched_commits"] > 3:
                problems.append(
                    f"one batched insert took {inserts['batched_commits']} commits")
            for problem in problems:
                print(f"FAIL {problem}", file=sys.stderr)
            if problems:
                return 1
            print("bench guards passed")
            return 0

        print("committing one row at a time against committing them together")
        print(f"  rows                       {inserts['rows']}")
        print(f"  one transaction each       {inserts['alone']:.2f}s")
        print(f"  all in one transaction     {inserts['together']:.2f}s")
        print(f"  ratio                      {inserts['ratio']:.0f}x")
        print()
        print(f"lookups over {lookup['rows']} rows")
        print(f"  primary key                {lookup['key_us']:.0f} us, "
              f"{lookup['key_pages']:.1f} pages read")
        print(f"  selective index (1 row)    {lookup['tag_us']:.0f} us, "
              f"{lookup['tag_pages']:.1f} pages read")
        print(f"  weak index (~{lookup['index_matches']} rows)    {lookup['index_ms']:.2f} ms, "
              f"{lookup['index_pages']:.1f} pages read")
        print(f"  unindexed column (scan)    {lookup['scan_ms']:.2f} ms, "
              f"{lookup['scan_pages']:.1f} pages read")
        print()
        print("tree shape")
        print("  keys      depth  leaves  pages   build    scan    bytes/row")
        for row in trees:
            print(f"  {row['count']:>8}  {row['depth']:>5}  {row['leaves']:>6}  "
                  f"{row['pages']:>5}  {row['build_s']:>6.2f}s  {row['scan_s']:>6.3f}s  "
                  f"{row['bytes_per_row']:>9.0f}")
        return 0
    finally:
        shutil.rmtree(directory, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
