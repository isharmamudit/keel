"""A B+tree over pager pages.

Keys are opaque byte strings compared with ``<``; :mod:`keel.keys` is what
makes that ordering mean something.  Values are arbitrary byte strings, and
ones too large to sit inside a node spill onto a chain of overflow pages.

Node layout (12-byte header, then a sorted run of cells):

    0   u8   kind: 1 = leaf, 2 = interior
    2   u16  cell count
    4   u32  leaf: next leaf to the right; interior: rightmost child
    8    -    reserved

An interior cell is ``(key, child)`` and means *every key below ``key`` lives
under ``child``*.  Keys at or above the last cell's key live under the
rightmost child in the header.  Leaves are chained left to right so a range
scan can walk siblings instead of re-descending the tree for each step.

Nodes are decoded into a list of cells, edited, and re-encoded as a whole
page.  In a database that wrote single cells to disk that would be wasteful,
but every page here already travels through the log as a full page image, so
re-encoding costs no additional I/O and removes the entire class of bugs that
comes with in-place slot and free-space juggling.
"""

from __future__ import annotations

import struct

LEAF = 1
INTERIOR = 2
NODE_HEADER = 12
POINTER_SIZE = 2
LEAF_CELL_OVERHEAD = 12   # key_len, total_len, local_len, overflow
INTERIOR_CELL_OVERHEAD = 6  # key_len, child
MAX_KEY = 512


class NodeFull(Exception):
    pass


def max_cell_bytes(page_size: int) -> int:
    """Cap a cell so that at least four fit in a page.

    Without a cap, a handful of large values would leave nodes holding one or
    two cells each, and the tree would degenerate towards a linked list with
    a page read per element.
    """
    return (page_size - NODE_HEADER) // 4 - POINTER_SIZE


def max_local_value(page_size: int, key_len: int) -> int:
    return max_cell_bytes(page_size) - LEAF_CELL_OVERHEAD - key_len


class Node:
    __slots__ = ("kind", "cells", "right", "page_size")

    def __init__(self, kind: int, page_size: int, cells=None, right: int = 0):
        self.kind = kind
        self.page_size = page_size
        self.cells = cells if cells is not None else []
        self.right = right

    # -- serialisation ------------------------------------------------

    @classmethod
    def decode(cls, data: bytes) -> "Node":
        kind, _, count, right, _, _ = struct.unpack(">BBHIHH", data[:NODE_HEADER])
        if kind not in (LEAF, INTERIOR):
            raise ValueError(f"page is not a btree node (kind={kind})")
        node = cls(kind, len(data), [], right)
        offsets = struct.unpack(f">{count}H", data[NODE_HEADER:NODE_HEADER + count * 2])
        for off in offsets:
            if kind == LEAF:
                key_len, total_len, local_len, overflow = struct.unpack(">HIHI", data[off:off + 12])
                key = data[off + 12:off + 12 + key_len]
                local = data[off + 12 + key_len:off + 12 + key_len + local_len]
                node.cells.append((key, total_len, local, overflow))
            else:
                key_len, child = struct.unpack(">HI", data[off:off + 6])
                key = data[off + 6:off + 6 + key_len]
                node.cells.append((key, child))
        return node

    def encode(self) -> bytes:
        page = bytearray(self.page_size)
        count = len(self.cells)
        content = self.page_size
        offsets = []
        for cell in self.cells:
            raw = self._encode_cell(cell)
            content -= len(raw)
            if content < NODE_HEADER + count * POINTER_SIZE:
                raise NodeFull()
            page[content:content + len(raw)] = raw
            offsets.append(content)
        struct.pack_into(">BBHIHH", page, 0, self.kind, 0, count, self.right, content, 0)
        struct.pack_into(f">{count}H", page, NODE_HEADER, *offsets)
        return bytes(page)

    def _encode_cell(self, cell) -> bytes:
        if self.kind == LEAF:
            key, total_len, local, overflow = cell
            return struct.pack(">HIHI", len(key), total_len, len(local), overflow) + key + local
        key, child = cell
        return struct.pack(">HI", len(key), child) + key

    # -- lookup --------------------------------------------------------

    def find(self, key: bytes) -> int:
        """Index of the first cell whose key is >= ``key`` (binary search)."""
        lo, hi = 0, len(self.cells)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.cells[mid][0] < key:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def child_for(self, key: bytes) -> int:
        index = self.find(key)
        # find() returns the first cell with cell.key >= key.  An interior
        # cell owns keys strictly below its own key, so an exact match has to
        # descend one step to the right of it.
        if index < len(self.cells) and self.cells[index][0] == key:
            index += 1
        if index < len(self.cells):
            return self.cells[index][1]
        return self.right


class BTree:
    def __init__(self, pager):
        self.pager = pager
        self.page_size = pager.page_size

    # -- creation --------------------------------------------------------

    def create(self) -> int:
        page_no = self.pager.allocate()
        self.pager.set(page_no, Node(LEAF, self.page_size).encode())
        return page_no

    def _load(self, page_no: int) -> Node:
        return Node.decode(self.pager.get(page_no))

    def _store(self, page_no: int, node: Node) -> None:
        self.pager.set(page_no, node.encode())

    # -- overflow chains ---------------------------------------------------

    def _write_overflow(self, payload: bytes) -> int:
        capacity = self.page_size - 4
        chunks = [payload[i:i + capacity] for i in range(0, len(payload), capacity)]
        next_page = 0
        for chunk in reversed(chunks):
            page_no = self.pager.allocate()
            page = bytearray(self.page_size)
            struct.pack_into(">I", page, 0, next_page)
            page[4:4 + len(chunk)] = chunk
            self.pager.set(page_no, bytes(page))
            next_page = page_no
        return next_page

    def _read_overflow(self, page_no: int, length: int) -> bytes:
        out = bytearray()
        capacity = self.page_size - 4
        while page_no and len(out) < length:
            page = self.pager.get(page_no)
            page_no = struct.unpack(">I", page[:4])[0]
            out += page[4:4 + min(capacity, length - len(out))]
        return bytes(out)

    def _free_overflow(self, page_no: int) -> None:
        while page_no:
            nxt = struct.unpack(">I", self.pager.get(page_no)[:4])[0]
            self.pager.free(page_no)
            page_no = nxt

    def _make_leaf_cell(self, key: bytes, value: bytes):
        local_cap = max_local_value(self.page_size, len(key))
        if len(value) <= local_cap:
            return (key, len(value), value, 0)
        local = value[:local_cap]
        overflow = self._write_overflow(value[local_cap:])
        return (key, len(value), local, overflow)

    def _cell_value(self, cell) -> bytes:
        _key, total_len, local, overflow = cell
        if overflow == 0:
            return local
        return local + self._read_overflow(overflow, total_len - len(local))

    # -- read ---------------------------------------------------------------

    def search(self, root: int, key: bytes):
        page_no = root
        while True:
            node = self._load(page_no)
            if node.kind == LEAF:
                index = node.find(key)
                if index < len(node.cells) and node.cells[index][0] == key:
                    return self._cell_value(node.cells[index])
                return None
            page_no = node.child_for(key)

    def _leftmost_leaf(self, root: int, key: bytes | None) -> int:
        page_no = root
        while True:
            node = self._load(page_no)
            if node.kind == LEAF:
                return page_no
            page_no = node.cells[0][1] if key is None else node.child_for(key)

    def scan(self, root: int, start: bytes | None = None, end: bytes | None = None):
        """Yield ``(key, value)`` in key order for ``start <= key < end``."""
        page_no = self._leftmost_leaf(root, start)
        while page_no:
            node = self._load(page_no)
            index = node.find(start) if start is not None else 0
            for cell in node.cells[index:]:
                if end is not None and cell[0] >= end:
                    return
                yield cell[0], self._cell_value(cell)
            page_no = node.right
            start = None

    def __iter__(self):
        raise TypeError("iterate a BTree with scan(root)")

    # -- write ----------------------------------------------------------------

    def insert(self, root: int, key: bytes, value: bytes) -> int:
        """Insert or replace ``key``; returns the (possibly new) root page."""
        if len(key) > MAX_KEY:
            raise ValueError(f"key is {len(key)} bytes, limit is {MAX_KEY}")
        split = self._insert(root, key, value)
        if split is None:
            return root
        sep, right_page = split
        # The root page number is referenced by the catalog, so it has to stay
        # put.  The old root's contents move to a fresh page and the root page
        # itself is rewritten as an interior node over the two halves.
        left_page = self.pager.allocate()
        self.pager.set(left_page, self.pager.get(root))
        self._store(root, Node(INTERIOR, self.page_size, [(sep, left_page)], right_page))
        return root

    def _insert(self, page_no: int, key: bytes, value: bytes):
        node = self._load(page_no)
        if node.kind == LEAF:
            cell = self._make_leaf_cell(key, value)
            index = node.find(key)
            if index < len(node.cells) and node.cells[index][0] == key:
                old = node.cells[index]
                if old[3]:
                    self._free_overflow(old[3])
                node.cells[index] = cell
            else:
                node.cells.insert(index, cell)
            return self._store_or_split(page_no, node)

        child = node.child_for(key)
        split = self._insert(child, key, value)
        if split is None:
            return None
        sep, new_page = split
        # The child that just split keeps its page number and now holds only
        # the keys below `sep`; the new page holds the rest.  So the entry
        # that used to point at the child is repointed, and a fresh entry for
        # the lower half goes in ahead of it.
        index = node.find(sep)
        while index < len(node.cells) and node.cells[index][1] != child:
            index += 1
        if index < len(node.cells):
            node.cells[index] = (node.cells[index][0], new_page)
            node.cells.insert(index, (sep, child))
        else:
            node.cells.append((sep, child))
            node.right = new_page
        return self._store_or_split(page_no, node)

    def _store_or_split(self, page_no: int, node: Node):
        try:
            self._store(page_no, node)
            return None
        except NodeFull:
            pass
        return self._split(page_no, node)

    def _split(self, page_no: int, node: Node):
        mid = len(node.cells) // 2
        if mid == 0:
            raise NodeFull("a single cell does not fit in a page")
        new_page = self.pager.allocate()
        if node.kind == LEAF:
            sep = node.cells[mid][0]
            right = Node(LEAF, self.page_size, node.cells[mid:], node.right)
            left = Node(LEAF, self.page_size, node.cells[:mid], new_page)
        else:
            sep = node.cells[mid][0]
            right = Node(INTERIOR, self.page_size, node.cells[mid + 1:], node.right)
            left = Node(INTERIOR, self.page_size, node.cells[:mid], node.cells[mid][1])
        self._store(new_page, right)
        self._store(page_no, left)
        return sep, new_page

    def delete(self, root: int, key: bytes) -> bool:
        """Remove ``key``.  Returns whether it was there.

        Nodes are not merged or rebalanced on delete.  A leaf that empties
        stays in the tree as an empty node: searches still descend to it and
        correctly find nothing, and scans walk past it, so the tree stays
        correct, but a table that is filled and then emptied holds onto its
        pages until it is dropped.  Rebalancing is the single largest piece
        of this engine that is deliberately missing, and it is named in the
        README rather than left for someone to discover.
        """
        page_no = root
        while True:
            node = self._load(page_no)
            if node.kind == LEAF:
                index = node.find(key)
                if index >= len(node.cells) or node.cells[index][0] != key:
                    return False
                cell = node.cells.pop(index)
                if cell[3]:
                    self._free_overflow(cell[3])
                self._store(page_no, node)
                return True
            page_no = node.child_for(key)

    # -- introspection ----------------------------------------------------------

    def stats(self, root: int) -> dict:
        """Walk the whole tree; used by the tests and the benchmark."""
        depth = 0
        nodes = 0
        leaves = 0
        entries = 0
        level = [root]
        while level:
            depth += 1
            nxt = []
            for page_no in level:
                node = self._load(page_no)
                nodes += 1
                if node.kind == LEAF:
                    leaves += 1
                    entries += len(node.cells)
                else:
                    nxt.extend(c[1] for c in node.cells)
                    nxt.append(node.right)
            level = nxt
        return {"depth": depth, "nodes": nodes, "leaves": leaves, "entries": entries}

    # -- integrity ------------------------------------------------------------

    def verify(self, root: int, problems: list, label: str, seen: set) -> None:
        """Walk the tree and record every structural violation found.

        Checks the invariants that ordinary reads quietly depend on: keys
        strictly ascending inside each node, every key in a subtree inside the
        bounds its parent promised, no page reachable twice, and a leaf chain
        that runs left to right in key order.  A search can return a wrong
        answer without any of these being visibly broken at the call site,
        which is why they are checked directly.
        """
        before = len(problems)
        self._verify_node(root, None, None, problems, label, seen, depth=0, leaves=[])
        if len(problems) > before:
            # The descent is already known to be broken; walking the leaf
            # chain through it would only produce noise about the same fault.
            return
        # The leaf chain is checked separately: it is the path a range scan
        # takes, and it can be wrong while the descent path is perfectly fine.
        chain = []
        try:
            page_no = self._leftmost_leaf(root, None)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{label}: cannot reach the first leaf ({exc})")
            return
        guard = 0
        while page_no:
            if page_no in chain:
                problems.append(f"{label}: leaf chain loops at page {page_no}")
                return
            chain.append(page_no)
            try:
                node = self._load(page_no)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{label}: leaf chain hit an unreadable page {page_no} ({exc})")
                return
            if node.kind != LEAF:
                problems.append(f"{label}: leaf chain reached interior page {page_no}")
                return
            page_no = node.right
            guard += 1
            if guard > 1_000_000:
                problems.append(f"{label}: leaf chain did not terminate")
                return
        previous = None
        for page_no in chain:
            try:
                cells = self._load(page_no).cells
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{label}: page {page_no} became unreadable ({exc})")
                return
            for key, _total, _local, _overflow in cells:
                if previous is not None and key <= previous:
                    problems.append(
                        f"{label}: leaf chain is out of order at page {page_no}"
                    )
                    return
                previous = key

    def _verify_node(self, page_no, low, high, problems, label, seen, depth, leaves):
        if depth > 64:
            problems.append(f"{label}: tree is deeper than 64 levels at page {page_no}")
            return
        if page_no in seen:
            problems.append(f"{label}: page {page_no} is reachable twice")
            return
        if page_no >= self.pager.page_count:
            problems.append(f"{label}: page {page_no} is past the end of the file")
            return
        seen.add(page_no)
        try:
            node = Node.decode(self.pager.get(page_no))
        except Exception as exc:  # noqa: BLE001 - any decode failure is a problem
            problems.append(f"{label}: page {page_no} does not decode ({exc})")
            return

        keys = [cell[0] for cell in node.cells]
        for index in range(1, len(keys)):
            if keys[index] <= keys[index - 1]:
                problems.append(f"{label}: keys out of order in page {page_no}")
                break
        for key in keys:
            if low is not None and key < low:
                problems.append(f"{label}: page {page_no} holds a key below its lower bound")
                break
            if high is not None and key >= high:
                problems.append(f"{label}: page {page_no} holds a key at or above its upper bound")
                break

        if node.kind == LEAF:
            for _key, total_len, local, overflow in node.cells:
                if overflow:
                    remaining = total_len - len(local)
                    chain = overflow
                    while chain and remaining > 0:
                        if chain in seen:
                            problems.append(f"{label}: overflow page {chain} is reachable twice")
                            break
                        if chain >= self.pager.page_count:
                            problems.append(
                                f"{label}: overflow chain leaves the file at page {chain}")
                            break
                        seen.add(chain)
                        page = self.pager.get(chain)
                        chain = struct.unpack(">I", page[:4])[0]
                        remaining -= self.page_size - 4
                    else:
                        if remaining > 0:
                            problems.append(
                                f"{label}: overflow chain ended {remaining} byte(s) early")
            return

        bound = low
        for key, child in node.cells:
            self._verify_node(child, bound, key, problems, label, seen, depth + 1, leaves)
            bound = key
        self._verify_node(node.right, bound, high, problems, label, seen, depth + 1, leaves)
