"""Catalog, query planning and execution.

Each table is one B+tree keyed by rowid.  If a column is declared
``INTEGER PRIMARY KEY`` then that column *is* the rowid rather than a copy of
it, so looking a row up by its primary key is a single descent of the tree
and costs no extra page reads.  Any other primary key, and any explicit
``CREATE INDEX``, gets its own B+tree mapping the indexed value to a rowid.

The planner is deliberately small and says what it chose.  ``EXPLAIN SELECT``
prints the chosen access path, because an index that silently fails to be
used is indistinguishable from an index that does not exist, and that is a
mistake worth being able to see.
"""

from __future__ import annotations

import json
import struct

from .btree import BTree
from .keys import decode_key, encode_key, encode_key_part, split_key_part
from .pager import Pager
from .record import encode_row, decode_row
from .sql import (
    Aggregate, BinaryOp, Compare, CreateIndex, CreateTable, Delete, DropTable,
    Insert, IsNull, Literal, Logical, Negate, Not, Ref, Select, SqlError,
    Transaction, Update, parse,
)

TABLE_PREFIX = "table:"
INDEX_PREFIX = "index:"


class DatabaseError(Exception):
    pass


class Result:
    def __init__(self, columns=None, rows=None, message="", rowcount=0, plan=""):
        self.columns = columns or []
        self.rows = rows or []
        self.message = message
        self.rowcount = rowcount
        self.plan = plan

    def __repr__(self) -> str:
        return f"Result(columns={self.columns}, rows={len(self.rows)}, message={self.message!r})"


class Database:
    def __init__(self, path: str, opener=None):
        self.pager = Pager(path) if opener is None else Pager(path, opener=opener)
        self.tree = BTree(self.pager)
        self._explicit_transaction = False
        self.pager.open()
        if self.pager.catalog_root == 0:
            self.pager.begin()
            self.pager.catalog_root = self.tree.create()
            self.pager.commit()

    # -- plumbing ---------------------------------------------------------

    def close(self) -> None:
        self.pager.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _catalog_put(self, key: str, value: dict) -> None:
        self.pager.catalog_root = self.tree.insert(
            self.pager.catalog_root, encode_key(key), json.dumps(value).encode("utf-8")
        )

    def _catalog_get(self, key: str):
        raw = self.tree.search(self.pager.catalog_root, encode_key(key))
        return json.loads(raw.decode("utf-8")) if raw else None

    def _catalog_delete(self, key: str) -> None:
        self.tree.delete(self.pager.catalog_root, encode_key(key))

    def _catalog_items(self, prefix: str):
        for key, raw in self.tree.scan(self.pager.catalog_root):
            name = decode_key(key)
            if isinstance(name, str) and name.startswith(prefix):
                yield name[len(prefix):], json.loads(raw.decode("utf-8"))

    def tables(self) -> list[str]:
        return sorted(name for name, _ in self._catalog_items(TABLE_PREFIX))

    def _table(self, name: str) -> dict:
        meta = self._catalog_get(TABLE_PREFIX + name)
        if meta is None:
            raise DatabaseError(f"no such table: {name}")
        return meta

    def _indexes_of(self, table: str) -> list[dict]:
        return [meta for _name, meta in self._catalog_items(INDEX_PREFIX) if meta["table"] == table]

    # -- integrity -------------------------------------------------------------

    def integrity_check(self) -> list[str]:
        """Check the whole file and return a list of problems, empty if sound.

        Every page below the end of the file has to be accounted for exactly
        once: reachable from the catalog, sitting on the freelist, or page 0.
        A page that is both reachable and free will eventually be handed out
        while still in use, which is the kind of fault that shows up much
        later as unrelated nonsense, so it is worth finding here instead.
        """
        problems: list[str] = []
        reachable: set[int] = set()

        def walk(root: int, label: str) -> None:
            try:
                self.tree.verify(root, problems, label, reachable)
            except Exception as exc:  # noqa: BLE001 - the point is to report, not raise
                problems.append(f"{label}: walk failed ({type(exc).__name__}: {exc})")

        walk(self.pager.catalog_root, "catalog")
        try:
            tables = list(self._catalog_items(TABLE_PREFIX))
            indexes = list(self._catalog_items(INDEX_PREFIX))
        except Exception as exc:  # noqa: BLE001
            problems.append(f"catalog is unreadable ({type(exc).__name__}: {exc})")
            return problems
        for name, meta in tables:
            walk(meta["root"], f"table {name}")
        for name, meta in indexes:
            walk(meta["root"], f"index {name}")

        # Cross-check every index against the table it indexes.  An index that
        # disagrees with its table makes the same query return different rows
        # depending only on whether the planner used the index, which is the
        # worst kind of wrong: it looks like a flaky query rather than a
        # broken file.
        for name, meta in indexes:
            table = self._catalog_get(TABLE_PREFIX + meta["table"])
            if table is None:
                problems.append(f"index {name} refers to missing table {meta['table']}")
                continue
            position = meta["position"]
            try:
                expected = set()
                for rowid_key, raw in self.tree.scan(table["root"]):
                    values = decode_row(raw)
                    expected.add(self._index_key(values[position], decode_key(rowid_key)))
                actual = {key for key, _ in self.tree.scan(meta["root"])}
            except Exception as exc:  # noqa: BLE001
                problems.append(f"index {name}: cannot be compared with its table ({exc})")
                continue
            if actual != expected:
                only_index = len(actual - expected)
                only_table = len(expected - actual)
                problems.append(
                    f"index {name} disagrees with {meta['table']}: "
                    f"{only_index} entry(ies) with no row, {only_table} row(s) with no entry"
                )

        free: set[int] = set()
        page_no = self.pager.freelist_head
        guard = 0
        while page_no:
            if page_no >= self.pager.page_count:
                problems.append(f"freelist points past the end of the file at {page_no}")
                break
            if page_no in free:
                problems.append(f"freelist loops at page {page_no}")
                break
            free.add(page_no)
            page_no = struct.unpack(">I", self.pager.get(page_no)[:4])[0]
            guard += 1
            if guard > 1_000_000:
                problems.append("freelist did not terminate")
                break

        both = sorted(reachable & free)
        if both:
            problems.append(f"pages are both in use and on the freelist: {both[:8]}")

        accounted = reachable | free | {0}
        everything = set(range(self.pager.page_count))
        missing = sorted(everything - accounted)
        if missing:
            problems.append(
                f"{len(missing)} page(s) are neither reachable nor free: {missing[:8]}"
            )
        beyond = sorted(accounted - everything)
        if beyond:
            problems.append(
                f"page(s) referenced past the end of the file: {beyond[:8]}"
            )
        return problems

    # -- transactions ---------------------------------------------------------

    def _begin_implicit(self) -> bool:
        if self.pager.in_transaction():
            return False
        self.pager.begin()
        return True

    def execute(self, sql: str) -> Result:
        statement = parse(sql)
        if isinstance(statement, Transaction):
            return self._transaction(statement)

        owns = self._begin_implicit()
        try:
            result = self._dispatch(statement)
        except Exception:
            if owns:
                self.pager.rollback()
            raise
        if owns:
            self.pager.commit()
        return result

    def executescript(self, script: str) -> list[Result]:
        results = []
        for piece in split_statements(script):
            results.append(self.execute(piece))
        return results

    def _transaction(self, statement: Transaction) -> Result:
        if statement.action == "begin":
            if self._explicit_transaction:
                raise DatabaseError("a transaction is already open")
            self.pager.begin()
            self._explicit_transaction = True
            return Result(message="BEGIN")
        if not self._explicit_transaction:
            raise DatabaseError(f"no transaction is open to {statement.action.upper()}")
        if statement.action == "commit":
            self.pager.commit()
        else:
            self.pager.rollback()
        self._explicit_transaction = False
        return Result(message=statement.action.upper())

    def _dispatch(self, statement) -> Result:
        if isinstance(statement, CreateTable):
            return self._create_table(statement)
        if isinstance(statement, DropTable):
            return self._drop_table(statement)
        if isinstance(statement, CreateIndex):
            return self._create_index(statement)
        if isinstance(statement, Insert):
            return self._insert(statement)
        if isinstance(statement, Select):
            return self._select(statement)
        if isinstance(statement, Update):
            return self._update(statement)
        if isinstance(statement, Delete):
            return self._delete(statement)
        raise DatabaseError(f"cannot execute {type(statement).__name__}")

    # -- DDL -------------------------------------------------------------------

    def _create_table(self, statement: CreateTable) -> Result:
        if self._catalog_get(TABLE_PREFIX + statement.name) is not None:
            if statement.if_not_exists:
                return Result(message=f"table {statement.name} already exists")
            raise DatabaseError(f"table {statement.name} already exists")
        root = self.tree.create()
        pk = next((c for c in statement.columns if c.primary_key), None)
        rowid_is_pk = bool(pk and pk.type == "INTEGER")
        meta = {
            "name": statement.name,
            "columns": [
                {"name": c.name, "type": c.type, "primary_key": c.primary_key,
                 "unique": c.unique, "not_null": c.not_null}
                for c in statement.columns
            ],
            "root": root,
            "rowid_is_pk": rowid_is_pk,
            "pk": pk.name if pk else None,
        }
        self._catalog_put(TABLE_PREFIX + statement.name, meta)
        # A non-integer primary key cannot be the rowid, so it needs a real
        # index to make its uniqueness checkable without a full scan.
        for column in statement.columns:
            if (column.primary_key and not rowid_is_pk) or column.unique:
                self._create_index(
                    CreateIndex(f"{statement.name}_{column.name}_key", statement.name, column.name, True)
                )
        return Result(message=f"created table {statement.name}")

    def _drop_table(self, statement: DropTable) -> Result:
        if self._catalog_get(TABLE_PREFIX + statement.name) is None:
            if statement.if_exists:
                return Result(message=f"no table {statement.name}")
            raise DatabaseError(f"no such table: {statement.name}")
        for name, meta in list(self._catalog_items(INDEX_PREFIX)):
            if meta["table"] == statement.name:
                self._catalog_delete(INDEX_PREFIX + name)
        self._catalog_delete(TABLE_PREFIX + statement.name)
        # The tree's pages are not returned to the freelist here; see the note
        # on rebalancing in btree.delete.  Dropping a table releases its
        # catalog entry, not its pages.
        return Result(message=f"dropped table {statement.name}")

    def _create_index(self, statement: CreateIndex) -> Result:
        table = self._table(statement.table)
        names = [c["name"] for c in table["columns"]]
        if statement.column not in names:
            raise DatabaseError(f"no such column: {statement.column}")
        if self._catalog_get(INDEX_PREFIX + statement.name) is not None:
            raise DatabaseError(f"index {statement.name} already exists")
        root = self.tree.create()
        meta = {
            "name": statement.name,
            "table": statement.table,
            "column": statement.column,
            "root": root,
            "unique": statement.unique,
            "position": names.index(statement.column),
        }
        # Build it over whatever is already in the table.
        position = meta["position"]
        for rowid_key, raw in self.tree.scan(table["root"]):
            values = decode_row(raw)
            root = self.tree.insert(root, self._index_key(values[position], decode_key(rowid_key)), b"")
        meta["root"] = root
        self._catalog_put(INDEX_PREFIX + statement.name, meta)
        return Result(message=f"created index {statement.name}")

    @staticmethod
    def _index_key(value, rowid: int) -> bytes:
        """Indexed value first, rowid second.

        Appending the rowid lets duplicate values coexist in one tree while
        keeping every entry distinct, and it keeps all entries for one value
        adjacent, so an equality lookup is a prefix scan.  The value is encoded
        with ``encode_key_part`` rather than ``encode_key`` so that it is
        self-delimiting; see the note in :mod:`keel.keys` for what goes wrong
        otherwise.
        """
        return encode_key_part(value) + encode_key(rowid)

    # -- DML ---------------------------------------------------------------------

    def _coerce(self, value, column: dict):
        if value is None:
            if column["not_null"]:
                raise DatabaseError(f"column {column['name']} is NOT NULL")
            return None
        kind = column["type"]
        if kind == "INTEGER":
            if isinstance(value, bool) or isinstance(value, int):
                return int(value)
            if isinstance(value, float) and value.is_integer():
                return int(value)
            raise DatabaseError(f"column {column['name']} is INTEGER, got {value!r}")
        if kind == "REAL":
            if isinstance(value, (int, float)):
                return float(value)
            raise DatabaseError(f"column {column['name']} is REAL, got {value!r}")
        if kind == "TEXT":
            if isinstance(value, str):
                return value
            raise DatabaseError(f"column {column['name']} is TEXT, got {value!r}")
        if kind == "BLOB":
            if isinstance(value, (bytes, bytearray)):
                return bytes(value)
            if isinstance(value, str):
                return value.encode("utf-8")
            raise DatabaseError(f"column {column['name']} is BLOB, got {value!r}")
        raise DatabaseError(f"unknown column type {kind}")

    def _next_rowid(self, table: dict) -> int:
        """One key past the largest in the tree.

        Read from the tree rather than cached in the catalog so that it
        survives a crash without the catalog having to be written on every
        single insert.
        """
        last = None
        for key, _value in self.tree.scan(table["root"]):
            last = key
        return 1 if last is None else decode_key(last) + 1

    def _insert(self, statement: Insert) -> Result:
        table = self._table(statement.table)
        columns = table["columns"]
        names = [c["name"] for c in columns]
        target = statement.columns or names
        for name in target:
            if name not in names:
                raise DatabaseError(f"no such column: {name}")
        indexes = self._indexes_of(statement.table)
        next_rowid = self._next_rowid(table)
        inserted = 0
        for raw_row in statement.rows:
            if len(raw_row) != len(target):
                raise DatabaseError(
                    f"table {statement.table} expects {len(target)} values, got {len(raw_row)}"
                )
            supplied = {name: evaluate(expr, {}, []) for name, expr in zip(target, raw_row)}
            values = []
            for column in columns:
                values.append(self._coerce(supplied.get(column["name"]), column))
            if table["rowid_is_pk"]:
                position = names.index(table["pk"])
                if values[position] is None:
                    values[position] = next_rowid
                    next_rowid += 1
                rowid = values[position]
                if self.tree.search(table["root"], encode_key(rowid)) is not None:
                    raise DatabaseError(f"duplicate primary key {rowid} in {statement.table}")
            else:
                rowid = next_rowid
                next_rowid += 1
            for index in indexes:
                self._index_insert(index, values[index["position"]], rowid, check=True)
            table["root"] = self.tree.insert(table["root"], encode_key(rowid), encode_row(values))
            inserted += 1
        self._catalog_put(TABLE_PREFIX + statement.table, table)
        return Result(message=f"inserted {inserted}", rowcount=inserted)

    def _index_insert(self, index: dict, value, rowid: int, check: bool) -> None:
        if check and index["unique"] and value is not None:
            prefix = encode_key_part(value)
            for key, _ in self.tree.scan(index["root"], prefix):
                if not key.startswith(prefix):
                    break
                if decode_key(key[len(prefix):]) != rowid:
                    raise DatabaseError(
                        f"duplicate value {value!r} violates unique index {index['name']}"
                    )
        index["root"] = self.tree.insert(index["root"], self._index_key(value, rowid), b"")
        self._catalog_put(INDEX_PREFIX + index["name"], index)

    def _index_delete(self, index: dict, value, rowid: int) -> None:
        self.tree.delete(index["root"], self._index_key(value, rowid))

    # -- planning -------------------------------------------------------------------

    def _conjuncts(self, expr) -> list:
        if isinstance(expr, Logical) and expr.op == "and":
            return self._conjuncts(expr.left) + self._conjuncts(expr.right)
        return [expr]

    def _plan(self, table: dict, where):
        """Choose an access path and describe it.

        Returns ``(kind, detail, rowid_iterable_or_None, description)``.
        """
        names = [c["name"] for c in table["columns"]]
        if where is None:
            return "scan", None, f"full scan of {table['name']}"
        terms = self._conjuncts(where)
        equalities = []
        for term in terms:
            if isinstance(term, Compare) and term.op == "=":
                if isinstance(term.left, Ref) and isinstance(term.right, Literal):
                    equalities.append((term.left.name, term.right.value))
                elif isinstance(term.right, Ref) and isinstance(term.left, Literal):
                    equalities.append((term.right.name, term.left.value))

        if table["rowid_is_pk"]:
            for name, value in equalities:
                if name == table["pk"]:
                    return "rowid", value, f"primary key lookup on {table['name']}.{name}"

        for index in self._indexes_of(table["name"]):
            for name, value in equalities:
                if name == index["column"]:
                    return "index", (index, value), \
                        f"index lookup on {index['name']} ({table['name']}.{name})"

        # A range on the rowid still beats a full scan: the tree is ordered by
        # it, so the scan can start and stop early instead of reading
        # everything and filtering.
        if table["rowid_is_pk"]:
            low = high = None
            for term in terms:
                if not (isinstance(term, Compare) and isinstance(term.left, Ref)
                        and isinstance(term.right, Literal) and term.left.name == table["pk"]):
                    continue
                value = term.right.value
                if term.op in (">", ">="):
                    low = value if term.op == ">=" else value + 1
                elif term.op in ("<", "<="):
                    high = value if term.op == "<" else value + 1
            if low is not None or high is not None:
                bounds = f"{low if low is not None else '-inf'}..{high if high is not None else '+inf'}"
                return "range", (low, high), \
                    f"primary key range scan on {table['name']} [{bounds})"

        return "scan", None, f"full scan of {table['name']}"

    def _rows_for(self, table: dict, where):
        kind, detail, description = self._plan(table, where)
        if kind == "rowid":
            raw = self.tree.search(table["root"], encode_key(detail))
            rows = [(detail, decode_row(raw))] if raw is not None else []
            return rows, description
        if kind == "index":
            index, value = detail
            prefix = encode_key_part(value)
            rows = []
            for key, _ in self.tree.scan(index["root"], prefix):
                if not key.startswith(prefix):
                    break
                rowid = decode_key(key[len(prefix):])
                raw = self.tree.search(table["root"], encode_key(rowid))
                if raw is not None:
                    rows.append((rowid, decode_row(raw)))
            return rows, description
        if kind == "range":
            low, high = detail
            start = encode_key(low) if low is not None else None
            end = encode_key(high) if high is not None else None
            rows = ((decode_key(k), decode_row(v))
                    for k, v in self.tree.scan(table["root"], start, end))
            return rows, description
        rows = ((decode_key(k), decode_row(v)) for k, v in self.tree.scan(table["root"]))
        return rows, description

    # -- queries ---------------------------------------------------------------------

    def _select(self, statement: Select) -> Result:
        table = self._table(statement.table)
        names = [c["name"] for c in table["columns"]]
        rows, description = self._rows_for(table, statement.where)

        matched = []
        for rowid, values in rows:
            if statement.where is not None and not truthy(evaluate(statement.where, dict(zip(names, values)), values)):
                continue
            matched.append((rowid, values))

        aggregates = [expr for expr, _alias in statement.columns
                      if isinstance(expr, Aggregate)]
        if aggregates:
            if any(not isinstance(expr, Aggregate) for expr, _ in statement.columns):
                raise DatabaseError("cannot mix aggregates with plain columns (no GROUP BY)")
            out_names = []
            out_values = []
            for expr, alias in statement.columns:
                out_names.append(alias or aggregate_label(expr))
                out_values.append(compute_aggregate(expr, matched, names))
            plan = f"{description} -> aggregate"
            if statement.explain:
                return Result(columns=["plan"], rows=[[plan]], message="explain", plan=plan)
            return Result(columns=out_names, rows=[out_values], rowcount=1, plan=plan)

        sorted_note = ""
        if statement.order_by:
            column, descending = statement.order_by
            if column not in names:
                raise DatabaseError(f"no such column: {column}")
            position = names.index(column)
            already = (table["rowid_is_pk"] and column == table["pk"] and not descending)
            if already:
                sorted_note = f" (already ordered by {column})"
            else:
                matched.sort(key=lambda item: sort_key(item[1][position]), reverse=descending)
                sorted_note = f" -> sort by {column}{' desc' if descending else ''}"

        if statement.offset:
            matched = matched[statement.offset:]
        if statement.limit is not None:
            matched = matched[:statement.limit]

        if statement.columns == [("*", None)]:
            out_names = list(names)
            out_rows = [list(values) for _rowid, values in matched]
        else:
            out_names = []
            selectors = []
            for expr, alias in statement.columns:
                if expr == "*":
                    raise DatabaseError("* cannot be combined with other columns")
                out_names.append(alias or (expr.name if isinstance(expr, Ref) else "expr"))
                selectors.append(expr)
            out_rows = [[evaluate(sel, dict(zip(names, values)), values) for sel in selectors]
                        for _rowid, values in matched]

        plan = description + sorted_note
        if statement.explain:
            return Result(columns=["plan"], rows=[[plan]], message="explain", plan=plan)
        return Result(columns=out_names, rows=out_rows, rowcount=len(out_rows), plan=plan)

    def _update(self, statement: Update) -> Result:
        table = self._table(statement.table)
        names = [c["name"] for c in table["columns"]]
        columns = table["columns"]
        indexes = self._indexes_of(statement.table)
        rows, _description = self._rows_for(table, statement.where)
        targets = []
        for rowid, values in rows:
            if statement.where is not None and not truthy(evaluate(statement.where, dict(zip(names, values)), values)):
                continue
            targets.append((rowid, values))

        changed = 0
        for rowid, values in targets:
            updated = list(values)
            environment = dict(zip(names, values))
            for column_name, expr in statement.assignments:
                if column_name not in names:
                    raise DatabaseError(f"no such column: {column_name}")
                position = names.index(column_name)
                updated[position] = self._coerce(evaluate(expr, environment, values), columns[position])
            if table["rowid_is_pk"] and updated[names.index(table["pk"])] != rowid:
                raise DatabaseError("cannot change a primary key that is the rowid")
            for index in indexes:
                position = index["position"]
                if values[position] != updated[position]:
                    self._index_delete(index, values[position], rowid)
                    self._index_insert(index, updated[position], rowid, check=True)
            table["root"] = self.tree.insert(table["root"], encode_key(rowid), encode_row(updated))
            changed += 1
        self._catalog_put(TABLE_PREFIX + statement.table, table)
        return Result(message=f"updated {changed}", rowcount=changed)

    def _delete(self, statement: Delete) -> Result:
        table = self._table(statement.table)
        names = [c["name"] for c in table["columns"]]
        indexes = self._indexes_of(statement.table)
        rows, _description = self._rows_for(table, statement.where)
        targets = []
        for rowid, values in rows:
            if statement.where is not None and not truthy(evaluate(statement.where, dict(zip(names, values)), values)):
                continue
            targets.append((rowid, values))

        for rowid, values in targets:
            for index in indexes:
                self._index_delete(index, values[index["position"]], rowid)
            self.tree.delete(table["root"], encode_key(rowid))
        self._catalog_put(TABLE_PREFIX + statement.table, table)
        return Result(message=f"deleted {len(targets)}", rowcount=len(targets))


# -- expression evaluation ------------------------------------------------------------

def evaluate(expr, environment: dict, values: list):
    if isinstance(expr, Literal):
        return expr.value
    if isinstance(expr, Ref):
        if expr.name not in environment:
            raise DatabaseError(f"no such column: {expr.name}")
        return environment[expr.name]
    if isinstance(expr, Compare):
        left = evaluate(expr.left, environment, values)
        right = evaluate(expr.right, environment, values)
        return compare(expr.op, left, right)
    if isinstance(expr, BinaryOp):
        left = evaluate(expr.left, environment, values)
        right = evaluate(expr.right, environment, values)
        return arithmetic(expr.op, left, right)
    if isinstance(expr, Negate):
        value = evaluate(expr.operand, environment, values)
        if value is None:
            return None
        if isinstance(value, str):
            raise DatabaseError(f"cannot negate {value!r}")
        return -value
    if isinstance(expr, Logical):
        left = evaluate(expr.left, environment, values)
        right = evaluate(expr.right, environment, values)
        if expr.op == "and":
            # Three-valued logic: NULL AND FALSE is FALSE, NULL AND TRUE is
            # NULL.  Collapsing NULL to FALSE here would make
            # `NOT (x = 1)` wrongly include rows where x IS NULL.
            if left is False or right is False:
                return False
            if left is None or right is None:
                return None
            return True
        if left is True or right is True:
            return True
        if left is None or right is None:
            return None
        return False
    if isinstance(expr, Not):
        value = evaluate(expr.operand, environment, values)
        return None if value is None else not value
    if isinstance(expr, IsNull):
        value = evaluate(expr.operand, environment, values)
        return (value is not None) if expr.negated else (value is None)
    if isinstance(expr, Aggregate):
        raise DatabaseError("an aggregate cannot be used here")
    raise DatabaseError(f"cannot evaluate {type(expr).__name__}")


def compare(op: str, left, right):
    if left is None or right is None:
        return None
    if isinstance(left, str) != isinstance(right, str):
        raise DatabaseError(f"cannot compare {left!r} with {right!r}")
    if op == "=":
        return left == right
    if op == "!=":
        return left != right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    raise DatabaseError(f"unknown operator {op}")


def arithmetic(op: str, left, right):
    """NULL propagates, and so does division by zero.

    Returning NULL for x/0 rather than raising matches SQL's handling and
    keeps a single bad row from aborting a whole query.
    """
    if left is None or right is None:
        return None
    if isinstance(left, str) or isinstance(right, str):
        if op == "+":
            raise DatabaseError("cannot add text; keel has no concatenation operator")
        raise DatabaseError(f"cannot apply {op} to text")
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op in ("/", "%"):
        if right == 0:
            return None
        if op == "/":
            if isinstance(left, int) and isinstance(right, int):
                return left // right
            return left / right
        return left % right
    raise DatabaseError(f"unknown operator {op}")


def truthy(value) -> bool:
    return value is True or (value is not None and value is not False and bool(value))


def sort_key(value):
    """NULLs sort first, then numbers, then text, then blobs."""
    if value is None:
        return (0, 0)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (1, value)
    if isinstance(value, str):
        return (2, value)
    return (3, value)


def aggregate_label(expr: Aggregate) -> str:
    inner = "*" if expr.argument is None else getattr(expr.argument, "name", "expr")
    return f"{expr.func.upper()}({inner})"


def compute_aggregate(expr: Aggregate, matched, names):
    if expr.func == "count" and expr.argument is None:
        return len(matched)
    collected = []
    for _rowid, values in matched:
        value = evaluate(expr.argument, dict(zip(names, values)), values)
        if value is not None:
            collected.append(value)
    if expr.func == "count":
        return len(collected)
    if not collected:
        return None
    if expr.func == "min":
        return min(collected, key=sort_key)
    if expr.func == "max":
        return max(collected, key=sort_key)
    if expr.func == "sum":
        return sum(collected)
    if expr.func == "avg":
        return sum(collected) / len(collected)
    raise DatabaseError(f"unknown aggregate {expr.func}")


def split_statements(script: str) -> list[str]:
    """Split on semicolons that are not inside a string literal."""
    out = []
    buf = []
    in_string = False
    i = 0
    while i < len(script):
        ch = script[i]
        if in_string:
            buf.append(ch)
            if ch == "'":
                if i + 1 < len(script) and script[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_string = False
            i += 1
            continue
        if ch == "'":
            in_string = True
            buf.append(ch)
        elif ch == ";":
            piece = "".join(buf).strip()
            if piece:
                out.append(piece)
            buf = []
        else:
            buf.append(ch)
        i += 1
    piece = "".join(buf).strip()
    if piece:
        out.append(piece)
    return out
