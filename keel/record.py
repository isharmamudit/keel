"""Row encoding.

A row is a list of SQL values stored as one opaque value in a B+tree.  The
encoding is self-describing: each field carries its own type tag, so a table
can be read back without consulting the schema.  That redundancy is cheap and
it means a row decoded during recovery never depends on a catalog read that
might itself be mid-recovery.
"""

from __future__ import annotations

import struct

NULL = 0
INT = 1
TEXT = 2
BLOB = 3
REAL = 4


def encode_row(values) -> bytes:
    out = bytearray(struct.pack(">H", len(values)))
    for value in values:
        if value is None:
            out.append(NULL)
        elif isinstance(value, bool):
            out.append(INT)
            out += struct.pack(">q", int(value))
        elif isinstance(value, int):
            out.append(INT)
            out += struct.pack(">q", value)
        elif isinstance(value, float):
            out.append(REAL)
            out += struct.pack(">d", value)
        elif isinstance(value, str):
            raw = value.encode("utf-8")
            out.append(TEXT)
            out += struct.pack(">I", len(raw)) + raw
        elif isinstance(value, (bytes, bytearray)):
            out.append(BLOB)
            out += struct.pack(">I", len(value)) + bytes(value)
        else:
            raise TypeError(f"cannot store {type(value).__name__}")
    return bytes(out)


def decode_row(raw: bytes) -> list:
    count = struct.unpack(">H", raw[:2])[0]
    pos = 2
    values = []
    for _ in range(count):
        tag = raw[pos]
        pos += 1
        if tag == NULL:
            values.append(None)
        elif tag == INT:
            values.append(struct.unpack(">q", raw[pos:pos + 8])[0])
            pos += 8
        elif tag == REAL:
            values.append(struct.unpack(">d", raw[pos:pos + 8])[0])
            pos += 8
        elif tag in (TEXT, BLOB):
            length = struct.unpack(">I", raw[pos:pos + 4])[0]
            pos += 4
            body = raw[pos:pos + length]
            pos += length
            values.append(body.decode("utf-8") if tag == TEXT else body)
        else:
            raise ValueError(f"unknown field tag {tag}")
    return values
