"""The write-ahead log.

keel never writes a page straight into the database file.  A transaction
collects the pages it modified, and on commit those whole pages are appended
to this log, followed by an fsync.  Only then is the transaction durable.
Copying the log back into the database file is a separate step (a checkpoint)
that can happen later, or after a crash, or never.

Writing whole pages rather than logical deltas is the reason torn writes are
not a problem.  A page that was half-written when the power went out fails its
checksum and is simply not replayed; the database file still holds the old,
intact copy of that page.  Nothing is ever overwritten in place until the new
version is safely in the log.

Frame layout (24-byte header, then one page of data):

    0   u32  page number this frame replaces
    4   u32  database size in pages after this commit (0 = not a commit frame)
    8   u32  salt1, copied from the log header
    12  u32  salt2, copied from the log header
    16  u32  checksum word 0
    20  u32  checksum word 1

The two checksum words are a running chain: each frame's checksum is computed
over the previous frame's checksum, this frame's first 16 header bytes, and
the page data.  Chaining means a frame cannot be validated out of context, so
a log that was truncated mid-frame, or that still holds stale frames from an
earlier generation, stops verifying at exactly the right place.
"""

from __future__ import annotations

import os
import struct

from .fileio import default_opener, fsync

MAGIC = b"keelwal1"
HEADER_SIZE = 32
FRAME_HEADER_SIZE = 24


def _checksum(data: bytes, s0: int, s1: int) -> tuple[int, int]:
    """A Fletcher-style 32-bit pair over big-endian words.

    Chosen over CRC32 because the chain, not the strength of a single sum, is
    what detects the failure modes that matter here, and because the pair is
    order-sensitive: swapping two words changes the result, which a plain
    additive sum would not catch.
    """
    if len(data) % 4:
        raise ValueError("checksum input must be a multiple of 4 bytes")
    for (word,) in struct.iter_unpack(">I", data):
        s0 = (s0 + word) & 0xFFFFFFFF
        s1 = (s1 + s0) & 0xFFFFFFFF
    return s0, s1


class Wal:
    """Append-only log paired with one database file."""

    def __init__(self, path: str, page_size: int, opener=default_opener):
        self.path = path
        self.page_size = page_size
        self._opener = opener
        self.salt1 = 0
        self.salt2 = 0
        self._file = None
        self._chain = (0, 0)
        self.frame_count = 0

    # -- lifecycle ----------------------------------------------------

    def open(self) -> None:
        exists = self._exists()
        self._file = self._opener(self.path, "r+b" if exists else "w+b")
        if exists:
            header = self._file.read(HEADER_SIZE)
            if self._parse_header(header):
                self._seek_end()
                return
        self._write_header(os.urandom(4), os.urandom(4))

    def _exists(self) -> bool:
        probe = getattr(self._opener, "size_of", None)
        if probe is not None:
            size = probe(self.path)
            return size is not None and size >= HEADER_SIZE
        return os.path.exists(self.path) and os.path.getsize(self.path) >= HEADER_SIZE

    def close(self) -> None:
        if self._file is not None:
            if not getattr(self._file, "closed", False):
                self._file.close()
            self._file = None

    def _parse_header(self, header: bytes) -> bool:
        if len(header) < HEADER_SIZE or header[:8] != MAGIC:
            return False
        page_size, salt1, salt2, c0, c1 = struct.unpack(">IIIII", header[8:28])
        if page_size != self.page_size:
            return False
        if _checksum(header[:20], 0, 0) != (c0, c1):
            return False
        self.salt1, self.salt2 = salt1, salt2
        return True

    def _write_header(self, salt1: bytes, salt2: bytes) -> None:
        self.salt1 = struct.unpack(">I", salt1)[0]
        self.salt2 = struct.unpack(">I", salt2)[0]
        body = MAGIC + struct.pack(">III", self.page_size, self.salt1, self.salt2)
        c0, c1 = _checksum(body, 0, 0)
        header = body + struct.pack(">II", c0, c1)
        header += b"\0" * (HEADER_SIZE - len(header))
        assert len(header) == HEADER_SIZE
        self._file.seek(0)
        self._file.write(header)
        self._file.truncate(HEADER_SIZE)
        self._file.seek(HEADER_SIZE)
        fsync(self._file)
        self._chain = (0, 0)
        self.frame_count = 0

    def _seek_end(self) -> None:
        """Position for appending, after replaying the chain over valid frames.

        A log that is already present may end in a partial frame.  Appending
        after it would leave a hole that stops recovery early, so the write
        position is set to the end of the last *valid* frame, and a torn tail
        is overwritten by the next append.
        """
        frames = list(self._iter_frames())
        self.frame_count = len(frames)
        self._chain = frames[-1][3] if frames else (0, 0)
        self._file.seek(HEADER_SIZE + self.frame_count * (FRAME_HEADER_SIZE + self.page_size))

    # -- reading ------------------------------------------------------

    def _iter_frames(self):
        """Yield ``(page_no, db_pages, data, chain)`` for every frame whose
        checksum chain still verifies, then stop."""
        self._file.seek(HEADER_SIZE)
        chain = (0, 0)
        stride = FRAME_HEADER_SIZE + self.page_size
        while True:
            chunk = self._file.read(stride)
            if len(chunk) < stride:
                return
            head, data = chunk[:FRAME_HEADER_SIZE], chunk[FRAME_HEADER_SIZE:]
            page_no, db_pages, salt1, salt2, c0, c1 = struct.unpack(">IIIIII", head)
            if salt1 != self.salt1 or salt2 != self.salt2:
                return
            chain = _checksum(head[:16], *chain)
            chain = _checksum(data, *chain)
            if chain != (c0, c1):
                return
            yield page_no, db_pages, data, chain

    def committed_frames(self) -> tuple[dict[int, bytes], int]:
        """Pages to replay, and the database size they commit to.

        Frames written after the last commit frame belong to a transaction
        that never finished.  They verify fine — they were written before the
        crash — but they are deliberately discarded, which is what makes a
        half-finished transaction roll back rather than half-apply.
        """
        pages: dict[int, bytes] = {}
        pending: dict[int, bytes] = {}
        db_pages = 0
        for page_no, frame_db_pages, data, _chain in self._iter_frames():
            pending[page_no] = data
            if frame_db_pages:
                pages.update(pending)
                pending.clear()
                db_pages = frame_db_pages
        return pages, db_pages

    # -- writing ------------------------------------------------------

    def append(self, page_no: int, data: bytes, db_pages: int = 0) -> None:
        if len(data) != self.page_size:
            raise ValueError("frame data must be exactly one page")
        head = struct.pack(">IIII", page_no, db_pages, self.salt1, self.salt2)
        chain = _checksum(head, *self._chain)
        chain = _checksum(data, *chain)
        self._file.write(head + struct.pack(">II", *chain) + data)
        self._chain = chain
        self.frame_count += 1

    def flush(self) -> None:
        fsync(self._file)

    def reset(self) -> None:
        """Start a new generation after a checkpoint.

        New salts are the point: any frame left over from before this call
        now fails the salt check, so a stale log cannot be partially replayed
        over a database file that already contains those pages.
        """
        self._write_header(os.urandom(4), os.urandom(4))

    @property
    def size_bytes(self) -> int:
        return HEADER_SIZE + self.frame_count * (FRAME_HEADER_SIZE + self.page_size)
