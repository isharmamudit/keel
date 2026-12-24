"""Keys, records, the log and the pager."""

import os
import random
import struct
import tempfile
import unittest

from keel.btree import BTree
from keel.device import SimulatedDevice
from keel.keys import decode_key, encode_key, encode_key_part, split_key_part
from keel.pager import Pager
from keel.record import decode_row, encode_row
from keel.wal import HEADER_SIZE, FRAME_HEADER_SIZE, Wal


class TestKeys(unittest.TestCase):
    def test_integers_sort_as_bytes(self):
        values = [-(2 ** 63), -5000, -1, 0, 1, 5000, 2 ** 63 - 1]
        encoded = [encode_key(v) for v in values]
        self.assertEqual(encoded, sorted(encoded))

    def test_reals_sort_as_bytes(self):
        values = [-1e308, -1.5, -1e-9, 0.0, 1e-9, 1.5, 1e308]
        encoded = [encode_key(v) for v in values]
        self.assertEqual(encoded, sorted(encoded))

    def test_text_sorts_as_bytes(self):
        values = ["", "a", "ab", "b", "ba", "z"]
        encoded = [encode_key(v) for v in values]
        self.assertEqual(encoded, sorted(encoded))

    def test_round_trip(self):
        for value in [None, 0, -17, 2 ** 40, 1.25, "hello", b"\x00\xff"]:
            self.assertEqual(decode_key(encode_key(value)), value)

    def test_composite_parts_are_self_delimiting(self):
        """The bug this exists for: "c3" must not be a prefix of "c30"."""
        self.assertFalse(encode_key_part("c30").startswith(encode_key_part("c3")))
        self.assertFalse(encode_key_part("ab").startswith(encode_key_part("a")))

    def test_composite_parts_keep_their_order(self):
        values = ["", "a", "a\x00", "a\x00b", "ab", "c3", "c30", "c4"]
        ordered = [v for v, _ in sorted(((v, encode_key_part(v)) for v in values),
                                        key=lambda pair: pair[1])]
        self.assertEqual(ordered, sorted(values))

    def test_composite_parts_split_off_a_tail(self):
        for value in [None, 0, -9, 2 ** 40, 1.5, "text", "with\x00null", b"\x00\xff"]:
            head, tail = split_key_part(encode_key_part(value) + b"TAIL")
            self.assertEqual(head, value)
            self.assertEqual(tail, b"TAIL")

    def test_out_of_range_integer_is_refused(self):
        with self.assertRaises(ValueError):
            encode_key(2 ** 63)


class TestRecords(unittest.TestCase):
    def test_round_trip(self):
        row = [1, "two", 3.5, None, b"four"]
        self.assertEqual(decode_row(encode_row(row)), row)

    def test_empty_row(self):
        self.assertEqual(decode_row(encode_row([])), [])

    def test_unicode_survives(self):
        row = ["नमस्ते", "日本語", "emoji \U0001f600"]
        self.assertEqual(decode_row(encode_row(row)), row)


class TestWal(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "x.wal")
        self.opened = []

    def tearDown(self):
        for wal in self.opened:
            wal.close()

    def wal(self) -> Wal:
        handle = Wal(self.path, 4096)
        handle.open()
        self.opened.append(handle)
        return handle

    def test_committed_frames_are_replayed(self):
        wal = self.wal()
        wal.append(1, b"A" * 4096)
        wal.append(2, b"B" * 4096, db_pages=3)
        wal.flush()
        wal.close()

        reopened = self.wal()
        pages, db_pages = reopened.committed_frames()
        self.assertEqual(sorted(pages), [1, 2])
        self.assertEqual(db_pages, 3)

    def test_frames_after_the_last_commit_are_discarded(self):
        wal = self.wal()
        wal.append(1, b"A" * 4096, db_pages=2)
        wal.flush()
        wal.append(7, b"C" * 4096)     # an unfinished transaction
        wal.flush()
        wal.close()

        reopened = self.wal()
        pages, _ = reopened.committed_frames()
        self.assertEqual(sorted(pages), [1], "an uncommitted frame was replayed")

    def test_a_torn_tail_stops_recovery_cleanly(self):
        wal = self.wal()
        wal.append(1, b"A" * 4096, db_pages=2)
        wal.flush()
        wal.append(9, b"Z" * 4096, db_pages=3)
        wal.flush()
        wal.close()
        with open(self.path, "r+b") as handle:
            handle.truncate(os.path.getsize(self.path) - 90)

        reopened = self.wal()
        pages, db_pages = reopened.committed_frames()
        self.assertEqual(sorted(pages), [1])
        self.assertEqual(db_pages, 2)

    def test_a_corrupted_frame_is_refused(self):
        """The checksum chain, tested head on.

        The power-failure harness cannot reach this: once a frame has been
        fsynced the simulated device never damages it, and a frame that was
        never fsynced is already discarded for lacking a commit marker.  So
        the chain is checked here by damaging a committed frame directly.
        """
        wal = self.wal()
        wal.append(1, b"A" * 4096)
        wal.append(2, b"B" * 4096, db_pages=3)
        wal.flush()
        wal.close()

        with open(self.path, "r+b") as handle:
            handle.seek(HEADER_SIZE + FRAME_HEADER_SIZE + 100)
            handle.write(b"!")

        reopened = self.wal()
        pages, db_pages = reopened.committed_frames()
        self.assertEqual(pages, {}, "a damaged frame was replayed")
        self.assertEqual(db_pages, 0)

    def test_reset_invalidates_old_frames(self):
        wal = self.wal()
        wal.append(1, b"A" * 4096, db_pages=2)
        wal.flush()
        wal.reset()
        pages, _ = wal.committed_frames()
        self.assertEqual(pages, {}, "frames survived a reset")

    def test_header_mismatch_is_rejected(self):
        wal = self.wal()
        wal.append(1, b"A" * 4096, db_pages=2)
        wal.flush()
        wal.close()
        with open(self.path, "r+b") as handle:
            handle.seek(0)
            handle.write(b"notkeel!")

        reopened = self.wal()
        self.assertEqual(reopened.committed_frames()[0], {})


class TestPager(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "t.db")

    def open_pager(self):
        pager = Pager(self.path)
        pager.open()
        self.addCleanup(pager.close)
        return pager

    def test_commit_then_reopen(self):
        pager = self.open_pager()
        pager.begin()
        page = pager.allocate()
        pager.set(page, b"K" * 4096)
        pager.commit()
        pager.close()

        again = self.open_pager()
        self.assertEqual(again.get(page), b"K" * 4096)

    def test_rollback_restores_the_page_count(self):
        pager = self.open_pager()
        before = pager.page_count
        pager.begin()
        pager.allocate()
        pager.allocate()
        pager.rollback()
        self.assertEqual(pager.page_count, before)

    def test_freed_pages_are_reused(self):
        pager = self.open_pager()
        pager.begin()
        first = pager.allocate()
        second = pager.allocate()
        pager.commit()
        pager.begin()
        pager.free(second)
        pager.commit()
        pager.begin()
        self.assertEqual(pager.allocate(), second)
        pager.rollback()
        self.assertNotEqual(first, second)

    def test_writing_outside_a_transaction_is_refused(self):
        pager = self.open_pager()
        with self.assertRaises(RuntimeError):
            pager.set(0, bytes(4096))

    def test_recovery_replays_a_log_left_behind(self):
        """Simulate a process that committed and then died before checkpointing."""
        pager = self.open_pager()
        pager.begin()
        page = pager.allocate()
        pager.set(page, b"R" * 4096)
        pager.commit()
        # Undo the database-file copy that commit performed, leaving only the
        # log: exactly the state a crash between fsync and copy produces.
        with open(self.path, "r+b") as handle:
            handle.seek(page * 4096)
            handle.write(b"\x00" * 4096)
        pager._file.close()
        pager.wal.close()

        recovered = self.open_pager()
        self.assertEqual(recovered.recovered_pages, 2)
        self.assertEqual(recovered.get(page), b"R" * 4096)


class TestBTree(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.pager = Pager(os.path.join(self.dir, "b.db"))
        self.pager.open()
        self.addCleanup(self.pager.close)
        self.pager.begin()
        self.tree = BTree(self.pager)
        self.root = self.tree.create()

    def test_insert_and_search(self):
        for i in range(500):
            self.root = self.tree.insert(self.root, encode_key(i), f"v{i}".encode())
        for i in (0, 1, 250, 499):
            self.assertEqual(self.tree.search(self.root, encode_key(i)), f"v{i}".encode())
        self.assertIsNone(self.tree.search(self.root, encode_key(500)))

    def test_scan_is_ordered_under_random_insertion(self):
        keys = list(range(3000))
        random.Random(1).shuffle(keys)
        for key in keys:
            self.root = self.tree.insert(self.root, encode_key(key), b"x")
        seen = [decode_key(k) for k, _ in self.tree.scan(self.root)]
        self.assertEqual(seen, list(range(3000)))

    def test_tree_actually_has_several_levels(self):
        for i in range(20000):
            self.root = self.tree.insert(self.root, encode_key(i), b"payload")
        stats = self.tree.stats(self.root)
        self.assertEqual(stats["entries"], 20000)
        self.assertGreaterEqual(stats["depth"], 3, "the test never exercised a deep tree")

    def test_range_scan_respects_bounds(self):
        for i in range(200):
            self.root = self.tree.insert(self.root, encode_key(i), b"x")
        found = [decode_key(k) for k, _ in
                 self.tree.scan(self.root, encode_key(40), encode_key(50))]
        self.assertEqual(found, list(range(40, 50)))

    def test_overwrite_replaces_the_value(self):
        self.root = self.tree.insert(self.root, encode_key(7), b"first")
        self.root = self.tree.insert(self.root, encode_key(7), b"second")
        self.assertEqual(self.tree.search(self.root, encode_key(7)), b"second")
        self.assertEqual(self.tree.stats(self.root)["entries"], 1)

    def test_large_values_use_overflow_pages(self):
        payload = bytes(random.Random(2).randrange(256) for _ in range(30000))
        self.root = self.tree.insert(self.root, encode_key("big"), payload)
        self.assertEqual(self.tree.search(self.root, encode_key("big")), payload)

    def test_overwriting_an_overflow_value_frees_the_chain(self):
        payload = b"Q" * 30000
        self.root = self.tree.insert(self.root, encode_key("k"), payload)
        before = self.pager.page_count
        self.root = self.tree.insert(self.root, encode_key("k"), b"tiny")
        self.root = self.tree.insert(self.root, encode_key("k2"), b"Z" * 30000)
        self.assertLessEqual(self.pager.page_count, before + 2,
                             "the old overflow chain was not reused")

    def test_delete(self):
        for i in range(400):
            self.root = self.tree.insert(self.root, encode_key(i), b"x")
        self.assertTrue(self.tree.delete(self.root, encode_key(100)))
        self.assertFalse(self.tree.delete(self.root, encode_key(100)))
        self.assertIsNone(self.tree.search(self.root, encode_key(100)))
        self.assertEqual(len(list(self.tree.scan(self.root))), 399)

    def test_text_keys(self):
        words = ["pear", "apple", "fig", "banana", "date"]
        for word in words:
            self.root = self.tree.insert(self.root, encode_key(word), word.encode())
        self.assertEqual([decode_key(k) for k, _ in self.tree.scan(self.root)], sorted(words))

    def test_oversized_key_is_refused(self):
        with self.assertRaises(ValueError):
            self.tree.insert(self.root, encode_key("x" * 600), b"v")


class TestDevice(unittest.TestCase):
    def test_unsynced_writes_are_lost(self):
        device = SimulatedDevice()
        handle = device("f", "w+b")
        handle.write(b"hello")
        device.power_fail(random.Random(0))
        self.assertEqual(bytes(device.durable["f"]), b"", "an unsynced write survived")

    def test_synced_writes_survive(self):
        device = SimulatedDevice()
        handle = device("f", "w+b")
        handle.write(b"hello")
        handle.sync()
        device.power_fail(random.Random(0))
        self.assertEqual(bytes(device.durable["f"]), b"hello")

    def test_power_fail_tears_some_writes(self):
        device = SimulatedDevice()
        handle = device("f", "w+b")
        handle.sync()
        for _ in range(200):
            handle.write(b"Z" * 4096)
        tally = device.power_fail(random.Random(4))
        self.assertGreater(tally["dropped"], 0, "nothing was ever dropped")
        self.assertGreater(tally["torn"], 0, "nothing was ever torn")


if __name__ == "__main__":
    unittest.main()
