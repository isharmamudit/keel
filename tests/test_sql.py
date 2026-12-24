"""Tokeniser and parser."""

import unittest

from keel.sql import (
    Aggregate, BinaryOp, Compare, CreateIndex, CreateTable, Delete, DropTable,
    Insert, IsNull, Literal, Logical, Ref, Select, SqlError, Transaction,
    Update, parse, tokenize,
)


class TestTokenizer(unittest.TestCase):
    def test_doubled_quote_is_an_escaped_quote(self):
        tokens = tokenize("'it''s'")
        self.assertEqual(tokens[0].value, "it's")

    def test_comments_are_skipped(self):
        tokens = tokenize("select -- everything\n 1")
        self.assertEqual([t.kind for t in tokens], ["keyword", "number", "eof"])

    def test_numbers(self):
        self.assertEqual(tokenize("42")[0].value, 42)
        self.assertEqual(tokenize("4.5")[0].value, 4.5)
        self.assertEqual(tokenize("1e3")[0].value, 1000.0)

    def test_unterminated_string(self):
        with self.assertRaises(SqlError):
            tokenize("'oops")

    def test_angle_brackets_normalise(self):
        self.assertEqual(tokenize("a <> b")[1].text, "!=")


class TestParser(unittest.TestCase):
    def test_create_table(self):
        statement = parse("CREATE TABLE t (id INTEGER PRIMARY KEY, n TEXT NOT NULL)")
        self.assertIsInstance(statement, CreateTable)
        self.assertTrue(statement.columns[0].primary_key)
        self.assertTrue(statement.columns[1].not_null)

    def test_two_primary_keys_are_refused(self):
        with self.assertRaises(SqlError):
            parse("CREATE TABLE t (a INTEGER PRIMARY KEY, b INTEGER PRIMARY KEY)")

    def test_insert_many_rows(self):
        statement = parse("INSERT INTO t VALUES (1,'a'),(2,'b')")
        self.assertIsInstance(statement, Insert)
        self.assertEqual(len(statement.rows), 2)

    def test_select_shape(self):
        statement = parse("SELECT a, b FROM t WHERE a = 1 ORDER BY b DESC LIMIT 5 OFFSET 2")
        self.assertIsInstance(statement, Select)
        self.assertEqual(statement.order_by, ("b", True))
        self.assertEqual(statement.limit, 5)
        self.assertEqual(statement.offset, 2)

    def test_and_binds_tighter_than_or(self):
        statement = parse("SELECT * FROM t WHERE a = 1 OR b = 2 AND c = 3")
        self.assertIsInstance(statement.where, Logical)
        self.assertEqual(statement.where.op, "or")
        self.assertEqual(statement.where.right.op, "and")

    def test_arithmetic_precedence(self):
        statement = parse("SELECT a + b * c FROM t")
        expr = statement.columns[0][0]
        self.assertIsInstance(expr, BinaryOp)
        self.assertEqual(expr.op, "+")
        self.assertEqual(expr.right.op, "*")

    def test_star_is_not_mistaken_for_multiplication(self):
        statement = parse("SELECT * FROM t")
        self.assertEqual(statement.columns, [("*", None)])

    def test_aggregates(self):
        statement = parse("SELECT COUNT(*), AVG(x) AS mean FROM t")
        self.assertIsInstance(statement.columns[0][0], Aggregate)
        self.assertEqual(statement.columns[1][1], "mean")

    def test_is_null(self):
        statement = parse("SELECT * FROM t WHERE a IS NOT NULL")
        self.assertIsInstance(statement.where, IsNull)
        self.assertTrue(statement.where.negated)

    def test_other_statements(self):
        self.assertIsInstance(parse("UPDATE t SET a = 1"), Update)
        self.assertIsInstance(parse("DELETE FROM t"), Delete)
        self.assertIsInstance(parse("DROP TABLE t"), DropTable)
        self.assertIsInstance(parse("CREATE INDEX i ON t (a)"), CreateIndex)
        self.assertIsInstance(parse("BEGIN"), Transaction)

    def test_explain_marks_the_select(self):
        self.assertTrue(parse("EXPLAIN SELECT * FROM t").explain)

    def test_error_points_at_the_offending_token(self):
        with self.assertRaises(SqlError) as caught:
            parse("SELECT * FORM t")
        self.assertEqual(caught.exception.position, 9)
        self.assertIn("^", caught.exception.pretty())

    def test_trailing_junk_is_refused(self):
        with self.assertRaises(SqlError):
            parse("SELECT * FROM t t t")


if __name__ == "__main__":
    unittest.main()
