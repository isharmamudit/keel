"""Order-preserving key encoding.

The B+tree compares keys as raw bytes with ``<``.  That only gives correct
results if the encoding preserves the ordering of the values it came from,
so every type gets an encoding whose lexicographic byte order matches its
natural order.

Integers are the interesting case.  Two's complement does not sort as bytes:
-1 is ``0xFFFFFFFFFFFFFFFF`` and would sort above 1.  Flipping the sign bit
maps the signed range onto the unsigned range monotonically, which is the
standard trick, and it is what ``encode_int`` does.
"""

import struct

NULL = 0x00
INT = 0x01
TEXT = 0x02
BLOB = 0x03
REAL = 0x04

_SIGN = 1 << 63


def encode_int(value: int) -> bytes:
    if not -(1 << 63) <= value < (1 << 63):
        raise ValueError(f"integer out of range for an 8-byte key: {value}")
    return struct.pack(">Q", (value + _SIGN) & 0xFFFFFFFFFFFFFFFF)


def decode_int(raw: bytes) -> int:
    return struct.unpack(">Q", raw)[0] - _SIGN


def encode_real(value: float) -> bytes:
    """IEEE-754 doubles sort correctly as big-endian bytes once the sign is
    handled: positives need the top bit set, negatives need every bit flipped.
    """
    bits = struct.unpack(">Q", struct.pack(">d", value))[0]
    if bits & _SIGN:
        bits = ~bits & 0xFFFFFFFFFFFFFFFF
    else:
        bits |= _SIGN
    return struct.pack(">Q", bits)


def decode_real(raw: bytes) -> float:
    bits = struct.unpack(">Q", raw)[0]
    if bits & _SIGN:
        bits &= ~_SIGN
    else:
        bits = ~bits & 0xFFFFFFFFFFFFFFFF
    return struct.unpack(">d", struct.pack(">Q", bits))[0]


def encode_key(value) -> bytes:
    """Encode a single SQL value as a sortable key.

    The one-byte type tag goes first so that values of different types sort
    into stable groups rather than interleaving unpredictably.
    """
    if value is None:
        return bytes([NULL])
    if isinstance(value, bool):
        return bytes([INT]) + encode_int(int(value))
    if isinstance(value, int):
        return bytes([INT]) + encode_int(value)
    if isinstance(value, float):
        return bytes([REAL]) + encode_real(value)
    if isinstance(value, str):
        return bytes([TEXT]) + value.encode("utf-8")
    if isinstance(value, (bytes, bytearray)):
        return bytes([BLOB]) + bytes(value)
    raise TypeError(f"cannot use {type(value).__name__} as a key")


def decode_key(raw: bytes):
    tag = raw[0]
    body = raw[1:]
    if tag == NULL:
        return None
    if tag == INT:
        return decode_int(body)
    if tag == REAL:
        return decode_real(body)
    if tag == TEXT:
        return body.decode("utf-8")
    if tag == BLOB:
        return body
    raise ValueError(f"unknown key tag {tag}")


# -- composite keys ---------------------------------------------------------
#
# An index entry is the indexed value followed by a rowid, so that duplicate
# values can coexist and an equality lookup is a prefix scan.  That only works
# if the value part is self-delimiting, and plain ``encode_key`` is not:
# ``encode_key("c3")`` is a prefix of ``encode_key("c30")``, so a lookup for
# "c3" would also sweep up every "c3..." and then read part of the text where
# it expected a rowid.
#
# Text and blobs therefore get a terminator.  Any 0x00 in the body is written
# as 0x00 0xFF and the whole thing ends with 0x00 0x00.  Because 0x00 0x00
# sorts below 0x00 0xFF and below every other byte, a value still sorts before
# anything that extends it, so the ordering survives the escaping.

TERMINATOR = b"\x00\x00"


def _escape(raw: bytes) -> bytes:
    return raw.replace(b"\x00", b"\x00\xff") + TERMINATOR


def _unescape(raw: bytes) -> tuple[bytes, int]:
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i] == 0x00:
            if i + 1 >= len(raw):
                raise ValueError("key ends in a dangling escape byte")
            if raw[i + 1] == 0x00:
                return bytes(out), i + 2
            if raw[i + 1] == 0xFF:
                out.append(0x00)
                i += 2
                continue
            raise ValueError(f"bad escape sequence 00 {raw[i + 1]:02x} in key")
        out.append(raw[i])
        i += 1
    raise ValueError("key is missing its terminator")


def encode_key_part(value) -> bytes:
    """Encode a value so that it can be followed by more key material."""
    if value is None:
        return bytes([NULL])
    if isinstance(value, bool):
        return bytes([INT]) + encode_int(int(value))
    if isinstance(value, int):
        return bytes([INT]) + encode_int(value)
    if isinstance(value, float):
        return bytes([REAL]) + encode_real(value)
    if isinstance(value, str):
        return bytes([TEXT]) + _escape(value.encode("utf-8"))
    if isinstance(value, (bytes, bytearray)):
        return bytes([BLOB]) + _escape(bytes(value))
    raise TypeError(f"cannot use {type(value).__name__} in a composite key")


def split_key_part(raw: bytes) -> tuple[object, bytes]:
    """Split one encoded value off the front, returning it and the remainder."""
    tag = raw[0]
    body = raw[1:]
    if tag == NULL:
        return None, body
    if tag == INT:
        return decode_int(body[:8]), body[8:]
    if tag == REAL:
        return decode_real(body[:8]), body[8:]
    if tag in (TEXT, BLOB):
        payload, used = _unescape(body)
        return (payload.decode("utf-8") if tag == TEXT else payload), body[used:]
    raise ValueError(f"unknown key tag {tag}")
