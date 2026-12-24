"""SQL execution, planning and integrity."""

import os
import random
import tempfile
import unittest

from keel.engine import Database, DatabaseError


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "t.db")
        self.db = Database(self.path)
        self.addCleanup(self.db.close)

    def rows(self, sql):
        return self.db.execute(sql).rows

    def one(self, sql):
        return self.db.execute(sql).rows[0][0]


class TestBasics(EngineCase):
    def setUp(self):
        super().setUp()
        self.db.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                        "city TEXT, score REAL)")
        self.db.execute("INSERT INTO people (id,name,city,score) VALUES "
                        "(1,'ada','london',9.5),(2,'alan','cambridge',8.0),"
                        "(3,'grace','new york',9.9),(4,'edsger','austin',NULL)")

    def test_select_all(self):
        self.assertEqual(len(self.rows("SELECT * FROM people")), 4)

    def test_projection_and_alias(self):
        result = self.db.execute("SELECT name AS who FROM people WHERE id = 1")
        self.assertEqual(result.columns, ["who"])
        self.assertEqual(result.rows, [["ada"]])

    def test_where_comparisons(self):
        self.assertEqual(len(self.rows("SELECT * FROM people WHERE score >= 9.5")), 2)
        self.assertEqual(len(self.rows("SELECT * FROM people WHERE name != 'ada'")), 3)

    def test_order_by(self):
        names = [r[0] for r in self.rows("SELECT name FROM people ORDER BY name")]
        self.assertEqual(names, ["ada", "alan", "edsger", "grace"])
        names = [r[0] for r in self.rows("SELECT name FROM people ORDER BY name DESC")]
        self.assertEqual(names, ["grace", "edsger", "alan", "ada"])

    def test_limit_and_offset(self):
        self.assertEqual(self.rows("SELECT id FROM people ORDER BY id LIMIT 2 OFFSET 1"),
                         [[2], [3]])

    def test_aggregates(self):
        self.assertEqual(self.one("SELECT COUNT(*) FROM people"), 4)
        self.assertEqual(self.one("SELECT COUNT(score) FROM people"), 3, "NULL was counted")
        self.assertAlmostEqual(self.one("SELECT SUM(score) FROM people"), 27.4)
        self.assertEqual(self.one("SELECT MAX(name) FROM people"), "grace")
        self.assertEqual(self.one("SELECT MIN(score) FROM people"), 8.0)

    def test_aggregate_over_nothing(self):
        self.assertEqual(self.one("SELECT COUNT(*) FROM people WHERE id = 999"), 0)
        self.assertIsNone(self.one("SELECT MAX(score) FROM people WHERE id = 999"))

    def test_mixing_aggregate_and_column_is_refused(self):
        with self.assertRaises(DatabaseError):
            self.db.execute("SELECT name, COUNT(*) FROM people")

    def test_update(self):
        self.db.execute("UPDATE people SET city = 'oxford' WHERE id = 2")
        self.assertEqual(self.one("SELECT city FROM people WHERE id = 2"), "oxford")

    def test_update_with_arithmetic(self):
        self.db.execute("UPDATE people SET score = score + 0.5 WHERE id = 1")
        self.assertAlmostEqual(self.one("SELECT score FROM people WHERE id = 1"), 10.0)

    def test_delete(self):
        self.db.execute("DELETE FROM people WHERE id = 4")
        self.assertEqual(self.one("SELECT COUNT(*) FROM people"), 3)

    def test_delete_everything(self):
        self.db.execute("DELETE FROM people")
        self.assertEqual(self.one("SELECT COUNT(*) FROM people"), 0)

    def test_rowid_is_assigned_when_omitted(self):
        self.db.execute("INSERT INTO people (name) VALUES ('new')")
        self.assertEqual(self.one("SELECT id FROM people WHERE name = 'new'"), 5)

    def test_duplicate_primary_key_is_refused(self):
        with self.assertRaises(DatabaseError):
            self.db.execute("INSERT INTO people (id,name) VALUES (1,'clash')")

    def test_not_null_is_enforced(self):
        with self.assertRaises(DatabaseError):
            self.db.execute("INSERT INTO people (id,name) VALUES (9,NULL)")

    def test_type_mismatch_is_refused(self):
        with self.assertRaises(DatabaseError):
            self.db.execute("INSERT INTO people (id,name,score) VALUES (9,'x','not a number')")

    def test_unknown_table_and_column(self):
        with self.assertRaises(DatabaseError):
            self.db.execute("SELECT * FROM nope")
        with self.assertRaises(DatabaseError):
            self.db.execute("SELECT nope FROM people")


class TestNullSemantics(EngineCase):
    def setUp(self):
        super().setUp()
        self.db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
        self.db.execute("INSERT INTO t (id,v) VALUES (1,10),(2,NULL),(3,30)")

    def test_comparison_with_null_matches_nothing(self):
        self.assertEqual(self.rows("SELECT id FROM t WHERE v = NULL"), [])
        self.assertEqual(self.rows("SELECT id FROM t WHERE v != NULL"), [])

    def test_is_null(self):
        self.assertEqual(self.rows("SELECT id FROM t WHERE v IS NULL"), [[2]])
        self.assertEqual([r[0] for r in self.rows("SELECT id FROM t WHERE v IS NOT NULL")], [1, 3])

    def test_not_of_null_is_not_true(self):
        """The row with a NULL must not reappear through NOT."""
        self.assertEqual([r[0] for r in self.rows("SELECT id FROM t WHERE NOT (v = 10)")], [3])

    def test_null_propagates_through_arithmetic(self):
        self.assertIsNone(self.rows("SELECT v + 1 FROM t WHERE id = 2")[0][0])

    def test_division_by_zero_is_null(self):
        self.assertIsNone(self.rows("SELECT v / 0 FROM t WHERE id = 1")[0][0])


class TestPlanner(EngineCase):
    def setUp(self):
        super().setUp()
        self.db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, city TEXT, n INTEGER)")
        rng = random.Random(5)
        values = ",".join(f"({i},'c{rng.randrange(20)}',{rng.randrange(100)})"
                          for i in range(1, 400))
        self.db.execute(f"INSERT INTO t (id,city,n) VALUES {values}")

    def plan(self, sql):
        return self.db.execute("EXPLAIN " + sql).rows[0][0]

    def test_primary_key_lookup(self):
        self.assertIn("primary key lookup", self.plan("SELECT * FROM t WHERE id = 7"))

    def test_range_on_primary_key(self):
        self.assertIn("range scan", self.plan("SELECT * FROM t WHERE id >= 7 AND id < 20"))

    def test_full_scan_without_an_index(self):
        self.assertIn("full scan", self.plan("SELECT * FROM t WHERE city = 'c3'"))

    def test_index_is_used_once_it_exists(self):
        self.db.execute("CREATE INDEX t_city ON t (city)")
        self.assertIn("index lookup", self.plan("SELECT * FROM t WHERE city = 'c3'"))

    def test_the_index_returns_the_same_rows_as_a_scan(self):
        before = sorted(r[0] for r in self.rows("SELECT id FROM t WHERE city = 'c3'"))
        self.db.execute("CREATE INDEX t_city ON t (city)")
        after = sorted(r[0] for r in self.rows("SELECT id FROM t WHERE city = 'c3'"))
        self.assertEqual(before, after)
        self.assertTrue(before, "the fixture produced no matching rows")

    def test_index_lookup_does_not_match_longer_values(self):
        """A text index must distinguish 'c3' from 'c30'."""
        self.db.execute("CREATE TABLE p (id INTEGER PRIMARY KEY, code TEXT)")
        self.db.execute("INSERT INTO p (id,code) VALUES "
                        "(1,'c3'),(2,'c30'),(3,'c3'),(4,'c300'),(5,'c4')")
        self.db.execute("CREATE INDEX p_code ON p (code)")
        for code, expected in [("c3", [1, 3]), ("c30", [2]), ("c300", [4]), ("c4", [5])]:
            found = sorted(r[0] for r in
                           self.rows(f"SELECT id FROM p WHERE code = '{code}'"))
            self.assertEqual(found, expected, f"lookup of {code!r} returned {found}")
        self.assertEqual(self.db.integrity_check(), [])

    def test_unique_index_distinguishes_prefixes(self):
        self.db.execute("CREATE TABLE q (id INTEGER PRIMARY KEY, code TEXT UNIQUE)")
        self.db.execute("INSERT INTO q (id,code) VALUES (1,'c3')")
        self.db.execute("INSERT INTO q (id,code) VALUES (2,'c30')")
        with self.assertRaises(DatabaseError):
            self.db.execute("INSERT INTO q (id,code) VALUES (3,'c3')")
        self.assertEqual(self.one("SELECT COUNT(*) FROM q"), 2)

    def test_index_tracks_updates_and_deletes(self):
        self.db.execute("CREATE INDEX t_city ON t (city)")
        self.db.execute("UPDATE t SET city = 'moved' WHERE id = 3")
        self.assertEqual([r[0] for r in self.rows("SELECT id FROM t WHERE city = 'moved'")], [3])
        self.db.execute("DELETE FROM t WHERE id = 3")
        self.assertEqual(self.rows("SELECT id FROM t WHERE city = 'moved'"), [])
        self.assertEqual(self.db.integrity_check(), [])

    def test_range_scan_reads_fewer_pages_than_a_full_scan(self):
        before = self.db.pager.stats["pages_read"]
        self.rows("SELECT * FROM t")
        full = self.db.pager.stats["pages_read"] - before
        before = self.db.pager.stats["pages_read"]
        self.rows("SELECT * FROM t WHERE id >= 5 AND id < 15")
        ranged = self.db.pager.stats["pages_read"] - before
        self.assertLess(ranged, full, "the range scan read as much as a full scan")


class TestUniqueness(EngineCase):
    def test_unique_column(self):
        self.db.execute("CREATE TABLE u (id INTEGER PRIMARY KEY, email TEXT UNIQUE)")
        self.db.execute("INSERT INTO u (id,email) VALUES (1,'a@x'),(2,'b@x')")
        with self.assertRaises(DatabaseError):
            self.db.execute("INSERT INTO u (id,email) VALUES (3,'a@x')")
        self.assertEqual(self.one("SELECT COUNT(*) FROM u"), 2,
                         "the failed insert left a row behind")

    def test_text_primary_key_gets_an_index(self):
        self.db.execute("CREATE TABLE k (code TEXT PRIMARY KEY, n INTEGER)")
        self.db.execute("INSERT INTO k (code,n) VALUES ('aa',1)")
        with self.assertRaises(DatabaseError):
            self.db.execute("INSERT INTO k (code,n) VALUES ('aa',2)")
        self.assertIn("index lookup", self.db.execute(
            "EXPLAIN SELECT * FROM k WHERE code = 'aa'").rows[0][0])


class TestTransactions(EngineCase):
    def setUp(self):
        super().setUp()
        self.db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")

    def test_rollback_undoes_everything(self):
        self.db.execute("INSERT INTO t (id,v) VALUES (1,1)")
        self.db.execute("BEGIN")
        self.db.execute("INSERT INTO t (id,v) VALUES (2,2)")
        self.db.execute("UPDATE t SET v = 99 WHERE id = 1")
        self.db.execute("ROLLBACK")
        self.assertEqual(self.rows("SELECT id,v FROM t"), [[1, 1]])

    def test_commit_keeps_everything(self):
        self.db.execute("BEGIN")
        self.db.execute("INSERT INTO t (id,v) VALUES (1,1),(2,2)")
        self.db.execute("COMMIT")
        self.assertEqual(self.one("SELECT COUNT(*) FROM t"), 2)

    def test_a_failed_statement_leaves_no_partial_row(self):
        self.db.execute("INSERT INTO t (id,v) VALUES (1,1)")
        with self.assertRaises(DatabaseError):
            self.db.execute("INSERT INTO t (id,v) VALUES (2,2),(1,3)")
        self.assertEqual(self.one("SELECT COUNT(*) FROM t"), 1,
                         "the first row of a failed multi-row insert survived")

    def test_commit_without_begin_is_refused(self):
        with self.assertRaises(DatabaseError):
            self.db.execute("COMMIT")


class TestDurabilityAcrossReopen(EngineCase):
    def test_data_survives_a_clean_close(self):
        self.db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        self.db.execute("INSERT INTO t (id,v) VALUES (1,'one'),(2,'two')")
        self.db.close()
        again = Database(self.path)
        self.addCleanup(again.close)
        self.assertEqual(again.execute("SELECT v FROM t ORDER BY id").rows,
                         [["one"], ["two"]])
        self.assertEqual(again.integrity_check(), [])


class TestIntegrity(EngineCase):
    def populate(self):
        self.db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, w TEXT)")
        self.db.execute("CREATE INDEX t_w ON t (w)")
        rng = random.Random(3)
        for _ in range(15):
            values = ",".join(f"({rng.randrange(1, 10 ** 9)},'w{rng.randrange(300)}')"
                              for _ in range(50))
            self.db.execute(f"INSERT INTO t (id,w) VALUES {values}")

    def test_healthy_database_is_clean(self):
        self.populate()
        self.assertEqual(self.db.integrity_check(), [])

    def test_corrupted_page_is_reported_not_raised(self):
        self.populate()
        pages = self.db.pager.page_count
        self.db.close()
        with open(self.path, "r+b") as handle:
            handle.seek(2 * 4096)
            page = bytearray(handle.read(4096))
            for i in range(3600, 4000):
                page[i] ^= 0xFF
            handle.seek(2 * 4096)
            handle.write(bytes(page))
        again = Database(self.path)
        self.addCleanup(again.close)
        problems = again.integrity_check()
        self.assertTrue(problems, "corruption went unnoticed")
        self.assertGreater(pages, 2)

    def test_freelist_pointing_at_a_live_page_is_caught(self):
        self.populate()
        self.db.pager.begin()
        self.db.pager.freelist_head = 2
        self.db.pager.commit()
        problems = self.db.integrity_check()
        self.assertTrue(any("freelist" in p or "both in use" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
