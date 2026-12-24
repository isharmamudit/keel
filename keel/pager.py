"""Paged storage with transactions on top of the write-ahead log.

Everything above this layer thinks in terms of numbered, fixed-size pages that
either all change or none do.  The pager provides that by buffering a
transaction's modified pages in memory and handing them to the log in one
batch on commit.

The commit sequence is the whole design, so it is worth stating plainly:

1. Append every modified page to the log, the last frame carrying the new
   database size, which marks it as a commit.
2. fsync the log.  **The transaction is durable at this instant** and at no
   earlier one.
3. Copy those same pages into the database file, without syncing.

Step 3 is pure optimisation: it means ordinary reads can come from the
database file alone, with no log index to consult.  If the process dies
between 2 and 3, or part way through 3, the next open replays the log and
redoes it.  Replay is idempotent, so redoing work that already landed is
harmless.

A checkpoint fsyncs the database file and only then resets the log.  That
order matters and cannot be swapped: resetting first would leave a window
where the file is not yet durable and the log that could repair it is gone.
"""

from __future__ import annotations

import os
import struct

from .fileio import default_opener, fsync
from .wal import Wal

PAGE_SIZE = 4096
MAGIC = b"keelfmt1"
HEADER_FORMAT = ">8sIIIII"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)


class CorruptDatabase(Exception):
    pass


class Pager:
    def __init__(self, path: str, page_size: int = PAGE_SIZE, opener=default_opener):
        self.path = path
        self.page_size = page_size
        self._opener = opener
        self.wal = Wal(path + "-wal", page_size, opener)
        self._file = None
        self._dirty: dict[int, bytes] = {}
        self._in_transaction = False
        self.page_count = 1
        self.freelist_head = 0
        self.catalog_root = 0
        self.schema_version = 0
        self._committed_page_count = 1
        self.recovered_pages = 0
        self.stats = {"commits": 0, "checkpoints": 0, "frames_written": 0, "pages_read": 0}

    # -- lifecycle ----------------------------------------------------

    def open(self) -> None:
        new = self._is_new()
        self._file = self._opener(self.path, "w+b" if new else "r+b")
        self.wal.open()
        if new:
            self._init_database()
        else:
            self.recovered_pages = self.recover()
            self._load_header()

    def _is_new(self) -> bool:
        probe = getattr(self._opener, "size_of", None)
        if probe is not None:
            return not probe(self.path)
        return not os.path.exists(self.path) or os.path.getsize(self.path) == 0

    def close(self) -> None:
        """Safe to call twice, and safe after the file has gone."""
        if self._in_transaction:
            self.rollback()
        if self._file is not None:
            if not getattr(self._file, "closed", False):
                self.checkpoint()
                self._file.close()
            self._file = None
        self.wal.close()

    def _init_database(self) -> None:
        self.page_count = 1
        self._committed_page_count = 1
        blank = bytearray(self.page_size)
        self._file.seek(0)
        self._file.write(blank)
        self._write_header_page()
        fsync(self._file)

    def _write_header_page(self) -> None:
        self._file.seek(0)
        page = bytearray(self._file.read(self.page_size) or bytes(self.page_size))
        if len(page) < self.page_size:
            page = bytearray(page) + bytearray(self.page_size - len(page))
        page[:HEADER_SIZE] = struct.pack(
            HEADER_FORMAT,
            MAGIC,
            self.page_size,
            self.page_count,
            self.freelist_head,
            self.catalog_root,
            self.schema_version,
        )
        self._file.seek(0)
        self._file.write(bytes(page))

    def _load_header(self) -> None:
        self._file.seek(0)
        raw = self._file.read(HEADER_SIZE)
        if len(raw) < HEADER_SIZE:
            raise CorruptDatabase("file is too short to hold a header")
        magic, page_size, page_count, freelist, catalog, version = struct.unpack(HEADER_FORMAT, raw)
        if magic != MAGIC:
            raise CorruptDatabase("not a keel database")
        if page_size != self.page_size:
            raise CorruptDatabase(f"page size is {page_size}, expected {self.page_size}")
        self.page_count = page_count
        self._committed_page_count = page_count
        self.freelist_head = freelist
        self.catalog_root = catalog
        self.schema_version = version

    def recover(self) -> int:
        """Replay committed log frames into the database file.

        Returns the number of pages replayed, which the crash tests assert on:
        a run that recovers zero pages every time would pass a correctness
        check while proving nothing about recovery.
        """
        pages, db_pages = self.wal.committed_frames()
        if not pages:
            self.wal.reset()
            return 0
        for page_no, data in sorted(pages.items()):
            self._file.seek(page_no * self.page_size)
            self._file.write(data)
        if db_pages:
            self._file.truncate(db_pages * self.page_size)
        fsync(self._file)
        self.wal.reset()
        return len(pages)

    # -- page access --------------------------------------------------

    def get(self, page_no: int) -> bytes:
        if page_no in self._dirty:
            return self._dirty[page_no]
        if page_no >= self.page_count:
            raise IndexError(f"page {page_no} is past the end of the database")
        self.stats["pages_read"] += 1
        self._file.seek(page_no * self.page_size)
        data = self._file.read(self.page_size)
        if len(data) < self.page_size:
            data = data + bytes(self.page_size - len(data))
        return data

    def set(self, page_no: int, data: bytes) -> None:
        if not self._in_transaction:
            raise RuntimeError("cannot modify a page outside a transaction")
        if len(data) != self.page_size:
            raise ValueError(f"page must be exactly {self.page_size} bytes, got {len(data)}")
        self._dirty[page_no] = bytes(data)

    # -- transactions -------------------------------------------------

    def begin(self) -> None:
        if self._in_transaction:
            raise RuntimeError("a transaction is already open")
        self._in_transaction = True
        self._dirty.clear()
        self._snapshot = (self.page_count, self.freelist_head, self.catalog_root, self.schema_version)

    def allocate(self) -> int:
        """Hand out a page, reusing a freed one when there is one."""
        if self.freelist_head:
            page_no = self.freelist_head
            nxt = struct.unpack(">I", self.get(page_no)[:4])[0]
            self.freelist_head = nxt
            self.set(page_no, bytes(self.page_size))
            return page_no
        page_no = self.page_count
        self.page_count += 1
        self.set(page_no, bytes(self.page_size))
        return page_no

    def free(self, page_no: int) -> None:
        page = bytearray(self.page_size)
        page[:4] = struct.pack(">I", self.freelist_head)
        self.set(page_no, bytes(page))
        self.freelist_head = page_no

    def commit(self) -> None:
        if not self._in_transaction:
            raise RuntimeError("no transaction to commit")
        if not self._dirty and self._snapshot == (
            self.page_count,
            self.freelist_head,
            self.catalog_root,
            self.schema_version,
        ):
            self._in_transaction = False
            return

        # The header lives in page 0 and records the page count and the
        # freelist, so any transaction that allocated or freed a page has to
        # ship a fresh page 0 in the same batch as the rest.
        self._stage_header()

        # Page 0 goes last and carries the commit marker.  It holds the page
        # count and the freelist head, so it is the page whose arrival makes
        # every other page in the batch legitimate; a transaction that is
        # missing it has changed nothing a reader can reach.  Ordering it last
        # also means a log tail from an unfinished transaction never ends on a
        # commit frame, whatever the device did with the writes.
        items = sorted(self._dirty.items(), key=lambda item: (item[0] == 0, item[0]))
        for index, (page_no, data) in enumerate(items):
            last = index == len(items) - 1
            self.wal.append(page_no, data, db_pages=self.page_count if last else 0)
        self.stats["frames_written"] += len(items)
        self.wal.flush()  # durable here

        for page_no, data in items:
            self._file.seek(page_no * self.page_size)
            self._file.write(data)
        self._file.flush()

        self._dirty.clear()
        self._in_transaction = False
        self._committed_page_count = self.page_count
        self.stats["commits"] += 1

    def _stage_header(self) -> None:
        page = bytearray(self.get(0))
        page[:HEADER_SIZE] = struct.pack(
            HEADER_FORMAT,
            MAGIC,
            self.page_size,
            self.page_count,
            self.freelist_head,
            self.catalog_root,
            self.schema_version,
        )
        self._dirty[0] = bytes(page)

    def rollback(self) -> None:
        self._dirty.clear()
        self._in_transaction = False
        self.page_count, self.freelist_head, self.catalog_root, self.schema_version = self._snapshot

    def checkpoint(self) -> None:
        """Make the database file durable, then retire the log."""
        if self._file is None or getattr(self._file, "closed", False):
            return
        fsync(self._file)
        if self.wal.frame_count:
            self.wal.reset()
            self.stats["checkpoints"] += 1

    # -- helpers ------------------------------------------------------

    def in_transaction(self) -> bool:
        return self._in_transaction
