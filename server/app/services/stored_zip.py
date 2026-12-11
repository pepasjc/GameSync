"""Serve files as an uncompressed (STORED) ZIP without writing the ZIP first.

A STORED ZIP is the members' bytes with fixed-size headers around them, so its
length is known up front from the names and sizes, and it can be streamed
straight from the member files.  The PSIO conversion used to copy every BIN
into a ZIP on the server's disk before sending a byte (about 19 s per PS1 disc
on a Raspberry Pi); this sends the BINs where they lie.

Each member's CRC-32 goes in its local header, so callers compute it once (at
conversion time) and keep it with the cached output.

Classic ZIP only: no member or offset may reach 4 GiB.  ``fits`` says whether
a set does; callers fall back to ``zipfile`` (ZIP64) when it does not.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

_LIMIT = 0xFFFFFFFF
_CHUNK = 1024 * 1024
# 1980-01-01 00:00, the earliest DOS timestamp; members carry no real date.
_DOS_TIME = 0
_DOS_DATE = (1 << 5) | 1


@dataclass(frozen=True)
class Member:
    name: str
    size: int
    crc: int
    path: Path | None = None   # streamed from this file...
    data: bytes | None = None  # ...or these bytes


def crc32_file(path: Path) -> int:
    crc = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                return crc & 0xFFFFFFFF
            crc = zlib.crc32(chunk, crc)


def file_member(name: str, path: Path, crc: int | None = None) -> Member:
    return Member(name, path.stat().st_size, crc32_file(path) if crc is None else crc, path=path)


def bytes_member(name: str, data: bytes) -> Member:
    return Member(name, len(data), zlib.crc32(data) & 0xFFFFFFFF, data=data)


def _local_header(m: Member, name: bytes) -> bytes:
    return struct.pack(
        "<IHHHHHIIIHH", 0x04034B50, 20, 0, 0, _DOS_TIME, _DOS_DATE,
        m.crc, m.size, m.size, len(name), 0,
    ) + name


def _central_header(m: Member, name: bytes, offset: int) -> bytes:
    return struct.pack(
        "<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0, 0, _DOS_TIME, _DOS_DATE,
        m.crc, m.size, m.size, len(name), 0, 0, 0, 0, 0, offset,
    ) + name


def _encoded(members: list[Member]) -> list[bytes]:
    return [m.name.encode("ascii") for m in members]


def total_size(members: list[Member]) -> int:
    names = _encoded(members)
    local = sum(30 + len(n) + m.size for m, n in zip(members, names))
    central = sum(46 + len(n) for n in names)
    return local + central + 22


def fits(members: list[Member]) -> bool:
    """True when a classic (non-ZIP64) ZIP can hold ``members``."""
    try:
        _encoded(members)
    except UnicodeEncodeError:
        return False
    return len(members) < 0xFFFF and total_size(members) < _LIMIT


def stream(members: list[Member]) -> Iterator[bytes]:
    """Yield the ZIP, ``total_size(members)`` bytes in all."""
    names = _encoded(members)
    offsets: list[int] = []
    pos = 0
    for m, name in zip(members, names):
        offsets.append(pos)
        header = _local_header(m, name)
        yield header
        pos += len(header)
        if m.data is not None:
            yield m.data
        else:
            sent = 0
            with open(m.path, "rb") as fh:
                while sent < m.size:
                    chunk = fh.read(min(_CHUNK, m.size - sent))
                    if not chunk:
                        raise IOError(f"{m.path} shrank while being sent")
                    sent += len(chunk)
                    yield chunk
        pos += m.size
    central = b"".join(
        _central_header(m, name, off) for m, name, off in zip(members, names, offsets)
    )
    yield central
    yield struct.pack(
        "<IHHHHIIH", 0x06054B50, 0, 0, len(members), len(members), len(central), pos, 0
    )
