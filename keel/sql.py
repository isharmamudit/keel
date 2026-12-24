"""Tokeniser and parser for keel's SQL subset.

The parser is recursive descent and produces plain dataclasses.  Errors carry
the offset they were found at so the CLI can point at the offending token
instead of saying "syntax error" and leaving the user to guess.
"""

from __future__ import annotations

from dataclasses import dataclass, field

KEYWORDS = {
    "select", "from", "where", "insert", "into", "values", "update", "set",
    "delete", "create", "table", "drop", "index", "on", "and", "or", "not",
    "null", "is", "order", "by", "asc", "desc", "limit", "offset", "primary",
    "key", "integer", "text", "real", "blob", "begin", "commit", "rollback",
    "unique", "explain", "count", "sum", "min", "max", "avg", "as", "distinct",
    "if", "exists",
}

OPERATORS = ["<=", ">=", "!=", "<>", "=", "<", ">", "(", ")", ",", "*", "/", "%",
             "+", "-", ".", ";"]


class SqlError(Exception):
    def __init__(self, message: str, position: int = -1, source: str = ""):
        self.message = message
        self.position = position
        self.source = source
        super().__init__(message)

    def pretty(self) -> str:
        if self.position < 0 or not self.source:
            return self.message
        return f"{self.source}\n{' ' * self.position}^\n{self.message}"


@dataclass
class Token:
    kind: str   # keyword | name | number | string | op | eof
    text: str
    position: int
    value: object = None


def tokenize(sql: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            continue
        start = i
        if ch == "'":
            i += 1
            buf = []
            while True:
                if i >= n:
                    raise SqlError("unterminated string literal", start, sql)
                if sql[i] == "'":
                    # Two quotes in a row are an escaped quote, as in standard
                    # SQL; a lone one ends the string.
                    if i + 1 < n and sql[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(sql[i])
                i += 1
            tokens.append(Token("string", "".join(buf), start, "".join(buf)))
            continue
        if ch == '"':
            i += 1
            buf = []
            while i < n and sql[i] != '"':
                buf.append(sql[i])
                i += 1
            if i >= n:
                raise SqlError("unterminated quoted name", start, sql)
            i += 1
            tokens.append(Token("name", "".join(buf), start))
            continue
        if ch.isdigit() or (ch == "." and i + 1 < n and sql[i + 1].isdigit()):
            while i < n and (sql[i].isdigit() or sql[i] in ".eE" or (sql[i] in "+-" and sql[i - 1] in "eE")):
                i += 1
            text = sql[start:i]
            try:
                value = int(text)
            except ValueError:
                try:
                    value = float(text)
                except ValueError:
                    raise SqlError(f"bad number {text!r}", start, sql) from None
            tokens.append(Token("number", text, start, value))
            continue
        if ch.isalpha() or ch == "_":
            while i < n and (sql[i].isalnum() or sql[i] == "_"):
                i += 1
            text = sql[start:i]
            lower = text.lower()
            tokens.append(Token("keyword" if lower in KEYWORDS else "name", lower if lower in KEYWORDS else text, start))
            continue
        for op in OPERATORS:
            if sql.startswith(op, i):
                i += len(op)
                tokens.append(Token("op", "!=" if op == "<>" else op, start))
                break
        else:
            raise SqlError(f"unexpected character {ch!r}", start, sql)
    tokens.append(Token("eof", "", n))
    return tokens


# -- AST ----------------------------------------------------------------

@dataclass
class Column:
    name: str
    type: str
    primary_key: bool = False
    unique: bool = False
    not_null: bool = False


@dataclass
class CreateTable:
    name: str
    columns: list
    if_not_exists: bool = False


@dataclass
class DropTable:
    name: str
    if_exists: bool = False


@dataclass
class CreateIndex:
    name: str
    table: str
    column: str
    unique: bool = False


@dataclass
class Insert:
    table: str
    columns: list
    rows: list


@dataclass
class Select:
    table: str
    columns: list          # list of (expr, alias); [("*", None)] for all
    where: object = None
    order_by: tuple | None = None
    limit: int | None = None
    offset: int = 0
    explain: bool = False


@dataclass
class Update:
    table: str
    assignments: list
    where: object = None


@dataclass
class Delete:
    table: str
    where: object = None


@dataclass
class Transaction:
    action: str


@dataclass
class Literal:
    value: object


@dataclass
class Ref:
    name: str


@dataclass
class Compare:
    op: str
    left: object
    right: object


@dataclass
class Logical:
    op: str
    left: object
    right: object


@dataclass
class BinaryOp:
    op: str
    left: object
    right: object


@dataclass
class Negate:
    operand: object


@dataclass
class Not:
    operand: object


@dataclass
class IsNull:
    operand: object
    negated: bool = False


@dataclass
class Aggregate:
    func: str
    argument: object | None


class Parser:
    def __init__(self, sql: str):
        self.sql = sql
        self.tokens = tokenize(sql)
        self.pos = 0

    # -- token helpers ---------------------------------------------------

    @property
    def current(self) -> Token:
        return self.tokens[self.pos]

    def at(self, kind: str, text: str | None = None) -> bool:
        tok = self.current
        return tok.kind == kind and (text is None or tok.text == text)

    def accept(self, kind: str, text: str | None = None):
        if self.at(kind, text):
            tok = self.current
            self.pos += 1
            return tok
        return None

    def expect(self, kind: str, text: str | None = None) -> Token:
        tok = self.accept(kind, text)
        if tok is None:
            want = text or kind
            got = self.current.text or self.current.kind
            raise SqlError(f"expected {want}, found {got!r}", self.current.position, self.sql)
        return tok

    def name(self) -> str:
        tok = self.current
        if tok.kind == "name":
            self.pos += 1
            return tok.text
        raise SqlError(f"expected a name, found {tok.text or tok.kind!r}", tok.position, self.sql)

    # -- entry point -------------------------------------------------------

    def parse(self):
        statement = self.statement()
        self.accept("op", ";")
        if not self.at("eof"):
            raise SqlError(f"unexpected {self.current.text!r} after the statement",
                           self.current.position, self.sql)
        return statement

    def statement(self):
        if self.accept("keyword", "explain"):
            inner = self.statement()
            if not isinstance(inner, Select):
                raise SqlError("only SELECT can be explained", 0, self.sql)
            inner.explain = True
            return inner
        for word in ("begin", "commit", "rollback"):
            if self.accept("keyword", word):
                return Transaction(word)
        if self.at("keyword", "select"):
            return self.select()
        if self.at("keyword", "insert"):
            return self.insert()
        if self.at("keyword", "update"):
            return self.update()
        if self.at("keyword", "delete"):
            return self.delete()
        if self.at("keyword", "create"):
            return self.create()
        if self.at("keyword", "drop"):
            return self.drop()
        raise SqlError(f"unsupported statement {self.current.text!r}",
                       self.current.position, self.sql)

    # -- statements -----------------------------------------------------------

    def create(self):
        self.expect("keyword", "create")
        unique = bool(self.accept("keyword", "unique"))
        if self.accept("keyword", "index"):
            name = self.name()
            self.expect("keyword", "on")
            table = self.name()
            self.expect("op", "(")
            column = self.name()
            self.expect("op", ")")
            return CreateIndex(name, table, column, unique)
        self.expect("keyword", "table")
        if_not_exists = False
        if self.accept("keyword", "if"):
            self.expect("keyword", "not")
            self.expect("keyword", "exists")
            if_not_exists = True
        name = self.name()
        self.expect("op", "(")
        columns = []
        while True:
            col_name = self.name()
            type_tok = self.current
            if type_tok.kind != "keyword" or type_tok.text not in ("integer", "text", "real", "blob"):
                raise SqlError("expected a column type (INTEGER, TEXT, REAL, BLOB)",
                               type_tok.position, self.sql)
            self.pos += 1
            col = Column(col_name, type_tok.text.upper())
            while True:
                if self.accept("keyword", "primary"):
                    self.expect("keyword", "key")
                    col.primary_key = True
                elif self.accept("keyword", "unique"):
                    col.unique = True
                elif self.accept("keyword", "not"):
                    self.expect("keyword", "null")
                    col.not_null = True
                else:
                    break
            columns.append(col)
            if not self.accept("op", ","):
                break
        self.expect("op", ")")
        if sum(1 for c in columns if c.primary_key) > 1:
            raise SqlError("a table may declare at most one PRIMARY KEY", 0, self.sql)
        return CreateTable(name, columns, if_not_exists)

    def drop(self):
        self.expect("keyword", "drop")
        self.expect("keyword", "table")
        if_exists = False
        if self.accept("keyword", "if"):
            self.expect("keyword", "exists")
            if_exists = True
        return DropTable(self.name(), if_exists)

    def insert(self):
        self.expect("keyword", "insert")
        self.expect("keyword", "into")
        table = self.name()
        columns = []
        if self.accept("op", "("):
            while True:
                columns.append(self.name())
                if not self.accept("op", ","):
                    break
            self.expect("op", ")")
        self.expect("keyword", "values")
        rows = []
        while True:
            self.expect("op", "(")
            values = []
            while True:
                values.append(self.expression())
                if not self.accept("op", ","):
                    break
            self.expect("op", ")")
            rows.append(values)
            if not self.accept("op", ","):
                break
        return Insert(table, columns, rows)

    def select(self):
        self.expect("keyword", "select")
        self.accept("keyword", "distinct")
        columns = []
        while True:
            if self.accept("op", "*"):
                columns.append(("*", None))
            else:
                expr = self.expression()
                alias = None
                if self.accept("keyword", "as"):
                    alias = self.name()
                columns.append((expr, alias))
            if not self.accept("op", ","):
                break
        self.expect("keyword", "from")
        table = self.name()
        where = None
        if self.accept("keyword", "where"):
            where = self.expression()
        order_by = None
        if self.accept("keyword", "order"):
            self.expect("keyword", "by")
            column = self.name()
            descending = False
            if self.accept("keyword", "desc"):
                descending = True
            else:
                self.accept("keyword", "asc")
            order_by = (column, descending)
        limit = None
        offset = 0
        if self.accept("keyword", "limit"):
            limit = self.expect("number").value
        if self.accept("keyword", "offset"):
            offset = self.expect("number").value
        return Select(table, columns, where, order_by, limit, offset)

    def update(self):
        self.expect("keyword", "update")
        table = self.name()
        self.expect("keyword", "set")
        assignments = []
        while True:
            column = self.name()
            self.expect("op", "=")
            assignments.append((column, self.expression()))
            if not self.accept("op", ","):
                break
        where = None
        if self.accept("keyword", "where"):
            where = self.expression()
        return Update(table, assignments, where)

    def delete(self):
        self.expect("keyword", "delete")
        self.expect("keyword", "from")
        table = self.name()
        where = None
        if self.accept("keyword", "where"):
            where = self.expression()
        return Delete(table, where)

    # -- expressions --------------------------------------------------------------

    def expression(self):
        return self.or_expr()

    def or_expr(self):
        left = self.and_expr()
        while self.accept("keyword", "or"):
            left = Logical("or", left, self.and_expr())
        return left

    def and_expr(self):
        left = self.not_expr()
        while self.accept("keyword", "and"):
            left = Logical("and", left, self.not_expr())
        return left

    def not_expr(self):
        if self.accept("keyword", "not"):
            return Not(self.not_expr())
        return self.comparison()

    def comparison(self):
        left = self.additive()
        if self.accept("keyword", "is"):
            negated = bool(self.accept("keyword", "not"))
            self.expect("keyword", "null")
            return IsNull(left, negated)
        tok = self.current
        if tok.kind == "op" and tok.text in ("=", "!=", "<", "<=", ">", ">="):
            self.pos += 1
            return Compare(tok.text, left, self.additive())
        return left

    def additive(self):
        left = self.multiplicative()
        while self.current.kind == "op" and self.current.text in ("+", "-"):
            op = self.current.text
            self.pos += 1
            left = BinaryOp(op, left, self.multiplicative())
        return left

    def multiplicative(self):
        left = self.unary()
        while self.current.kind == "op" and self.current.text in ("*", "/", "%"):
            op = self.current.text
            self.pos += 1
            left = BinaryOp(op, left, self.unary())
        return left

    def unary(self):
        if self.accept("op", "-"):
            return Negate(self.unary())
        self.accept("op", "+")
        return self.atom()

    def atom(self):
        if self.accept("op", "("):
            inner = self.expression()
            self.expect("op", ")")
            return inner
        tok = self.current
        if tok.kind == "number":
            self.pos += 1
            return Literal(tok.value)
        if tok.kind == "string":
            self.pos += 1
            return Literal(tok.value)
        if self.accept("keyword", "null"):
            return Literal(None)
        if tok.kind == "keyword" and tok.text in ("count", "sum", "min", "max", "avg"):
            self.pos += 1
            self.expect("op", "(")
            if self.accept("op", "*"):
                argument = None
            else:
                argument = self.expression()
            self.expect("op", ")")
            if tok.text != "count" and argument is None:
                raise SqlError(f"{tok.text.upper()} needs a column", tok.position, self.sql)
            return Aggregate(tok.text, argument)
        if tok.kind == "name":
            self.pos += 1
            # Accept table-qualified names but ignore the qualifier: there is
            # exactly one table in scope, so there is nothing to disambiguate.
            if self.accept("op", "."):
                return Ref(self.name())
            return Ref(tok.text)
        raise SqlError(f"expected a value, found {tok.text or tok.kind!r}", tok.position, self.sql)


def parse(sql: str):
    return Parser(sql).parse()
