"""A small REPL over :class:`keel.engine.Database`."""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .engine import Database, DatabaseError, split_statements
from .sql import SqlError

HELP = """\
.tables              list tables
.schema [table]      show column definitions
.indexes             list indexes and the column each covers
.stats               page counts, log size and I/O counters
.help                this text
.exit                leave (also Ctrl-D)

Anything else is SQL.  Prefix a SELECT with EXPLAIN to see the access path
the planner chose.  Statements run in their own transaction unless you open
one yourself with BEGIN.
"""


def render(result) -> str:
    if not result.columns:
        return result.message
    widths = [len(c) for c in result.columns]
    text_rows = []
    for row in result.rows:
        cells = ["" if v is None else str(v) for v in row]
        text_rows.append(cells)
        for i, cell in enumerate(cells):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(c.ljust(widths[i]) for i, c in enumerate(result.columns)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(result.columns))))
    for cells in text_rows:
        lines.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(cells)).rstrip())
    lines.append(f"({len(result.rows)} row{'' if len(result.rows) == 1 else 's'})")
    return "\n".join(lines)


def dot_command(db: Database, line: str) -> str:
    parts = line.split()
    command = parts[0]
    if command == ".help":
        return HELP.rstrip()
    if command == ".tables":
        names = db.tables()
        return "\n".join(names) if names else "(no tables)"
    if command == ".schema":
        wanted = parts[1:] or db.tables()
        out = []
        for name in wanted:
            meta = db._table(name)
            cols = []
            for column in meta["columns"]:
                piece = f"{column['name']} {column['type']}"
                if column["primary_key"]:
                    piece += " PRIMARY KEY"
                if column["unique"]:
                    piece += " UNIQUE"
                if column["not_null"]:
                    piece += " NOT NULL"
                cols.append("    " + piece)
            out.append(f"CREATE TABLE {name} (\n" + ",\n".join(cols) + "\n);")
        return "\n".join(out) if out else "(no tables)"
    if command == ".indexes":
        rows = [f"{meta['name']}  on {meta['table']}({meta['column']})"
                + ("  unique" if meta["unique"] else "")
                for _n, meta in db._catalog_items("index:")]
        return "\n".join(sorted(rows)) if rows else "(no indexes)"
    if command == ".stats":
        pager = db.pager
        return "\n".join([
            f"page size      {pager.page_size}",
            f"pages          {pager.page_count}",
            f"freelist head  {pager.freelist_head}",
            f"log frames     {pager.wal.frame_count}",
            f"log bytes      {pager.wal.size_bytes}",
            f"commits        {pager.stats['commits']}",
            f"frames written {pager.stats['frames_written']}",
            f"pages read     {pager.stats['pages_read']}",
            f"checkpoints    {pager.stats['checkpoints']}",
        ])
    return f"unknown command {command!r}; try .help"


def run_line(db: Database, line: str) -> str:
    if line.startswith("."):
        return dot_command(db, line)
    out = []
    for piece in split_statements(line):
        out.append(render(db.execute(piece)))
    return "\n".join(out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="keel", description="a small SQL database")
    parser.add_argument("database", help="path to the database file")
    parser.add_argument("-c", "--command", help="run one statement and exit")
    parser.add_argument("--version", action="version", version=f"keel {__version__}")
    args = parser.parse_args(argv)

    db = Database(args.database)
    try:
        if args.command:
            print(run_line(db, args.command))
            return 0
        if not sys.stdin.isatty():
            for line in sys.stdin:
                line = line.strip()
                if line:
                    print(run_line(db, line))
            return 0
        print(f"keel {__version__}  -  .help for commands, .exit to leave")
        while True:
            try:
                line = input("keel> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line in (".exit", ".quit"):
                break
            try:
                print(run_line(db, line))
            except SqlError as exc:
                print(exc.pretty(), file=sys.stderr)
            except DatabaseError as exc:
                print(f"error: {exc}", file=sys.stderr)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
