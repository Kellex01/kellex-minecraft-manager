"""
Bedrock Edition NBT codec (little-endian).

Focused on level.dat — uncompressed, little-endian NBT with an 8-byte header.
Java Edition uses big-endian compressed NBT; this module is NOT a generic NBT
library and should not be used for Java files.

File layout:
  bytes  0..3   little-endian int32 — file format version (currently 10)
  bytes  4..7   little-endian int32 — payload length in bytes (excludes header)
  bytes  8..    raw uncompressed NBT data, single root TAG_Compound

NBT tag IDs:
  0  TAG_End
  1  TAG_Byte         signed 8-bit
  2  TAG_Short        signed 16-bit LE
  3  TAG_Int          signed 32-bit LE
  4  TAG_Long         signed 64-bit LE
  5  TAG_Float        IEEE-754 32-bit LE
  6  TAG_Double       IEEE-754 64-bit LE
  7  TAG_Byte_Array   int32 LE length, then N bytes
  8  TAG_String       uint16 LE length, then N UTF-8 bytes
  9  TAG_List         tag_id byte, int32 LE length, then N tag payloads (unnamed)
  10 TAG_Compound     sequence of (tag_id, name, payload) until TAG_End
  11 TAG_Int_Array    int32 LE length, then N * int32 LE values
  12 TAG_Long_Array   int32 LE length, then N * int64 LE values

The on-disk representation:
  - Root tag is a TAG_Compound (id=10) with empty or "" name
  - Each compound entry is: tag_id (1 byte), name_length (2 bytes LE), name (UTF-8), payload
  - List entries are unnamed
  - TAG_End is a single 0x00 byte terminating compounds

This module preserves the original structure on read so write produces a
byte-identical file for unmodified data (round-trip parity). To guarantee
parity we preserve key insertion order and the exact tag types.
"""

import struct
import os
import tempfile


# Tag IDs
TAG_END        = 0
TAG_BYTE       = 1
TAG_SHORT      = 2
TAG_INT        = 3
TAG_LONG       = 4
TAG_FLOAT      = 5
TAG_DOUBLE     = 6
TAG_BYTE_ARRAY = 7
TAG_STRING     = 8
TAG_LIST       = 9
TAG_COMPOUND   = 10
TAG_INT_ARRAY  = 11
TAG_LONG_ARRAY = 12


class NBTError(Exception):
    """Raised on malformed NBT data."""


class NBTValue:
    """A tagged NBT value. We carry the tag id with the value so writes
    can reproduce the original types. For compounds, value is a list of
    (name, NBTValue) preserving insertion order. For lists, value is
    (item_tag_id, [NBTValue, ...]).
    """
    __slots__ = ("tag", "value")

    def __init__(self, tag, value):
        self.tag = tag
        self.value = value

    def __repr__(self):
        return f"NBTValue(tag={self.tag}, value={self.value!r})"


# ─── reader ──────────────────────────────────────────────────────────────────

class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos  = 0

    def _need(self, n):
        if self.pos + n > len(self.data):
            raise NBTError(f"Unexpected EOF at offset {self.pos}, need {n} bytes")

    def read_bytes(self, n):
        self._need(n)
        b = self.data[self.pos:self.pos + n]
        self.pos += n
        return b

    def read_u8(self):
        self._need(1)
        v = self.data[self.pos]
        self.pos += 1
        return v

    def read_i8(self):
        v = self.read_u8()
        return v - 256 if v >= 128 else v

    def read_u16(self):
        return struct.unpack_from("<H", self.data, self._advance(2))[0]

    def read_i16(self):
        return struct.unpack_from("<h", self.data, self._advance(2))[0]

    def read_i32(self):
        return struct.unpack_from("<i", self.data, self._advance(4))[0]

    def read_i64(self):
        return struct.unpack_from("<q", self.data, self._advance(8))[0]

    def read_f32(self):
        return struct.unpack_from("<f", self.data, self._advance(4))[0]

    def read_f64(self):
        return struct.unpack_from("<d", self.data, self._advance(8))[0]

    def _advance(self, n):
        self._need(n)
        p = self.pos
        self.pos += n
        return p

    def read_name(self):
        length = self.read_u16()
        b = self.read_bytes(length)
        try:
            return b.decode("utf-8")
        except UnicodeDecodeError:
            # Tolerate occasional non-UTF-8 bytes in the wild (rare)
            return b.decode("utf-8", errors="replace")

    def read_payload(self, tag):
        if tag == TAG_BYTE:
            return self.read_i8()
        if tag == TAG_SHORT:
            return self.read_i16()
        if tag == TAG_INT:
            return self.read_i32()
        if tag == TAG_LONG:
            return self.read_i64()
        if tag == TAG_FLOAT:
            return self.read_f32()
        if tag == TAG_DOUBLE:
            return self.read_f64()
        if tag == TAG_BYTE_ARRAY:
            n = self.read_i32()
            return list(self.read_bytes(n))
        if tag == TAG_STRING:
            return self.read_name()  # same format as name
        if tag == TAG_LIST:
            item_tag = self.read_u8()
            n = self.read_i32()
            if n <= 0:
                # Empty list — item_tag may be TAG_END(0) per the spec
                return (item_tag, [])
            items = []
            for _ in range(n):
                items.append(NBTValue(item_tag, self.read_payload(item_tag)))
            return (item_tag, items)
        if tag == TAG_COMPOUND:
            entries = []
            while True:
                t = self.read_u8()
                if t == TAG_END:
                    break
                name = self.read_name()
                pl   = self.read_payload(t)
                entries.append((name, NBTValue(t, pl)))
            return entries
        if tag == TAG_INT_ARRAY:
            n = self.read_i32()
            return [self.read_i32() for _ in range(n)]
        if tag == TAG_LONG_ARRAY:
            n = self.read_i32()
            return [self.read_i64() for _ in range(n)]
        raise NBTError(f"Unknown tag id {tag} at offset {self.pos - 1}")


# ─── writer ──────────────────────────────────────────────────────────────────

class _Writer:
    def __init__(self):
        self.buf = bytearray()

    def write(self, b):
        self.buf.extend(b)

    def write_u8(self, v):
        self.buf.append(v & 0xFF)

    def write_i8(self, v):
        self.buf.append(v & 0xFF)

    def write_u16(self, v):
        self.buf.extend(struct.pack("<H", v))

    def write_i16(self, v):
        self.buf.extend(struct.pack("<h", v))

    def write_i32(self, v):
        self.buf.extend(struct.pack("<i", v))

    def write_i64(self, v):
        self.buf.extend(struct.pack("<q", v))

    def write_f32(self, v):
        self.buf.extend(struct.pack("<f", v))

    def write_f64(self, v):
        self.buf.extend(struct.pack("<d", v))

    def write_name(self, name):
        b = name.encode("utf-8")
        self.write_u16(len(b))
        self.buf.extend(b)

    def write_payload(self, tag, value):
        if tag == TAG_BYTE:
            self.write_i8(value)
        elif tag == TAG_SHORT:
            self.write_i16(value)
        elif tag == TAG_INT:
            self.write_i32(value)
        elif tag == TAG_LONG:
            self.write_i64(value)
        elif tag == TAG_FLOAT:
            self.write_f32(value)
        elif tag == TAG_DOUBLE:
            self.write_f64(value)
        elif tag == TAG_BYTE_ARRAY:
            self.write_i32(len(value))
            self.buf.extend(bytes(value))
        elif tag == TAG_STRING:
            self.write_name(value)
        elif tag == TAG_LIST:
            item_tag, items = value
            self.write_u8(item_tag)
            self.write_i32(len(items))
            for it in items:
                self.write_payload(item_tag, it.value)
        elif tag == TAG_COMPOUND:
            for name, nbt_val in value:
                self.write_u8(nbt_val.tag)
                self.write_name(name)
                self.write_payload(nbt_val.tag, nbt_val.value)
            self.write_u8(TAG_END)
        elif tag == TAG_INT_ARRAY:
            self.write_i32(len(value))
            for v in value:
                self.write_i32(v)
        elif tag == TAG_LONG_ARRAY:
            self.write_i32(len(value))
            for v in value:
                self.write_i64(v)
        else:
            raise NBTError(f"Cannot write unknown tag id {tag}")


# ─── high-level API ──────────────────────────────────────────────────────────

def parse_level_dat(data: bytes):
    """Parse the bytes of a level.dat file. Returns:
        {"version": int, "root": list-of-(name, NBTValue)}
    The 'root' value is the entries of the root compound, preserving order.
    """
    if len(data) < 8:
        raise NBTError(f"File too short: {len(data)} bytes")
    version = struct.unpack_from("<i", data, 0)[0]
    payload_len = struct.unpack_from("<i", data, 4)[0]
    if payload_len < 0 or payload_len > len(data) - 8:
        raise NBTError(f"Bad payload length {payload_len} for file size {len(data)}")
    body = data[8:8 + payload_len]
    r = _Reader(body)
    root_tag = r.read_u8()
    if root_tag != TAG_COMPOUND:
        raise NBTError(f"Expected root TAG_Compound, got tag id {root_tag}")
    _root_name = r.read_name()  # usually ""
    entries = r.read_payload(TAG_COMPOUND)
    return {"version": version, "root_name": _root_name, "root": entries}


def serialize_level_dat(version: int, root_name: str, root_entries: list) -> bytes:
    """Build the bytes for a level.dat file from a parsed representation.
    root_entries: list of (name, NBTValue) — the compound payload."""
    w = _Writer()
    w.write_u8(TAG_COMPOUND)
    w.write_name(root_name or "")
    w.write_payload(TAG_COMPOUND, root_entries)
    payload = bytes(w.buf)
    header = struct.pack("<ii", version, len(payload))
    return header + payload


def read_level_dat(path: str):
    with open(path, "rb") as f:
        data = f.read()
    return parse_level_dat(data)


def write_level_dat(path: str, version: int, root_name: str, root_entries: list):
    """Atomic write: writes to <path>.tmp then renames over the target."""
    out_bytes = serialize_level_dat(version, root_name, root_entries)
    dir_ = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".level_dat_", dir=dir_)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(out_bytes)
        os.replace(tmp, path)
    except Exception:
        try: os.remove(tmp)
        except OSError: pass
        raise


# ─── convenience helpers for editing compounds ───────────────────────────────

def compound_get(entries, name):
    """Return the NBTValue for a key in a compound entries list, or None."""
    for n, v in entries:
        if n == name:
            return v
    return None


def compound_set(entries, name, nbt_value):
    """Set or replace a key in a compound entries list, preserving order
    when the key already exists, appending at the end when new."""
    for i, (n, _) in enumerate(entries):
        if n == name:
            entries[i] = (name, nbt_value)
            return
    entries.append((name, nbt_value))


def compound_delete(entries, name):
    """Remove a key from a compound entries list if present."""
    for i, (n, _) in enumerate(entries):
        if n == name:
            del entries[i]
            return True
    return False


def compound_to_dict(entries):
    """For inspection only. Loses tag-type info. Don't use to write back."""
    out = {}
    for name, v in entries:
        if v.tag == TAG_COMPOUND:
            out[name] = compound_to_dict(v.value)
        elif v.tag == TAG_LIST:
            _item_tag, items = v.value
            out[name] = [_simplify(it) for it in items]
        else:
            out[name] = v.value
    return out


def _simplify(nbt_val):
    if nbt_val.tag == TAG_COMPOUND:
        return compound_to_dict(nbt_val.value)
    if nbt_val.tag == TAG_LIST:
        _item_tag, items = nbt_val.value
        return [_simplify(it) for it in items]
    return nbt_val.value
