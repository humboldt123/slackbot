"""Tiny read-only LevelDB reader, just enough for Chromium's Local Storage.

Slack desktop keeps localConfig_v2 (team list + xoxc tokens) in here. The .ldb
tables are snappy-compressed so grepping them misses most of it.
"""

from __future__ import annotations

import struct
from pathlib import Path

import cramjam


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def _block_entries(block: bytes):
    """Yield (key, value) from one decompressed table block."""
    if len(block) < 4:
        return
    num_restarts = struct.unpack_from("<I", block, len(block) - 4)[0]
    end = len(block) - 4 - 4 * num_restarts
    pos = 0
    key = b""
    while pos < end:
        shared, pos = _varint(block, pos)
        non_shared, pos = _varint(block, pos)
        vlen, pos = _varint(block, pos)
        key = key[:shared] + block[pos : pos + non_shared]
        pos += non_shared
        yield key, block[pos : pos + vlen]
        pos += vlen


def _read_block(data: bytes, offset: int, size: int) -> bytes:
    raw = data[offset : offset + size]
    kind = data[offset + size]
    if kind == 1:
        return bytes(cramjam.snappy.decompress_raw(raw))
    return raw


def _table(path: Path):
    """Yield (user_key, seq, type, value) from an .ldb table."""
    data = path.read_bytes()
    footer = data[-48:]
    pos = 0
    _, pos = _varint(footer, pos)  # metaindex offset
    _, pos = _varint(footer, pos)  # metaindex size
    idx_off, pos = _varint(footer, pos)
    idx_size, pos = _varint(footer, pos)
    index = _read_block(data, idx_off, idx_size)
    for _, handle in _block_entries(index):
        off, p = _varint(handle, 0)
        size, _ = _varint(handle, p)
        for ikey, value in _block_entries(_read_block(data, off, size)):
            trailer = struct.unpack("<Q", ikey[-8:])[0]
            yield ikey[:-8], trailer >> 8, trailer & 0xFF, value


def _log(path: Path):
    """Yield (user_key, seq, type, value) from a write-ahead .log file."""
    data = path.read_bytes()
    records: list[bytes] = []
    pending = b""
    pos = 0
    block = 32768
    while pos + 7 <= len(data):
        left = block - (pos % block)
        if left < 7:
            pos += left
            continue
        length, rtype = struct.unpack_from("<HB", data, pos + 4)
        payload = data[pos + 7 : pos + 7 + length]
        pos += 7 + length
        if rtype == 1:  # full
            records.append(payload)
        elif rtype == 2:  # first
            pending = payload
        elif rtype == 3:  # middle
            pending += payload
        elif rtype == 4:  # last
            records.append(pending + payload)
            pending = b""
        elif rtype == 0:
            break
    for rec in records:
        if len(rec) < 12:
            continue
        seq, count = struct.unpack_from("<QI", rec, 0)
        p = 12
        try:
            for i in range(count):
                kind = rec[p]
                p += 1
                klen, p = _varint(rec, p)
                key = rec[p : p + klen]
                p += klen
                value = b""
                if kind == 1:
                    vlen, p = _varint(rec, p)
                    value = rec[p : p + vlen]
                    p += vlen
                yield key, seq + i, kind, value
        except IndexError:
            continue


def latest(dirpath: Path) -> dict[bytes, bytes]:
    """Newest live value for every key in the database."""
    best: dict[bytes, tuple[int, int, bytes]] = {}
    for f in sorted(dirpath.iterdir()):
        if f.suffix == ".ldb":
            it = _table(f)
        elif f.suffix == ".log":
            it = _log(f)
        else:
            continue
        try:
            for key, seq, kind, value in it:
                if key not in best or seq > best[key][0]:
                    best[key] = (seq, kind, value)
        except Exception:
            # one damaged/half-written file shouldn't kill the whole read
            continue
    return {k: v for k, (_, kind, v) in best.items() if kind == 1}
