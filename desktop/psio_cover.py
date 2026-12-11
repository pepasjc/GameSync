"""PSIO menu covers: ``cover.bmp`` in each game folder.

Covers come from PSIO-Library by Nicolas Cirocco
(https://github.com/ncirocco/PSIO-Library, GPL-3.0): 80x84 24-bit BMPs named
by disc serial (``slus_012.79.bmp``), served from its GitHub Pages site.
They are fetched at install time, never bundled.  The serial is read the
same way PSIO-Library's ``automatic.js`` reads it, a scan of the BIN for a
``SLUS_012.79``-style id, with the catalog's title id as a fallback.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

import requests

COVER_URL = "https://ncirocco.github.io/PSIO-Library/images/covers_by_id/{cover_id}.bmp"
COVER_NAME = "cover.bmp"

# automatic.js reads 8 KB at 0xC000 (SYSTEM.CNF sits there on most discs).
_SCAN_START = 0xC000
_SCAN_SIZE = 8192
# Fallback window when the disc keeps SYSTEM.CNF further in.
_SCAN_FALLBACK = 4 * 1024 * 1024

_PREFIXES = "SLPS|SLES|SLUS|SCPS|SCUS|SCES|SIPS|SLPM|SLEH|SLED|SCED|ESPM|PBPX"
_BIN_ID_RE = re.compile(rb"(" + _PREFIXES.encode() + rb")_(\d{3})\.(\d{2})")
_SERIAL_RE = re.compile(r"^(" + _PREFIXES + r")[-_ ]?(\d{3})\.?(\d{2})$", re.I)


def cover_id(serial: str | None) -> str:
    """``SLUS01279`` / ``SLUS-01279`` / ``SLUS_012.79`` -> ``slus_012.79``.

    ``""`` when the value is not a PS1 disc serial."""
    match = _SERIAL_RE.match(str(serial or "").strip())
    if not match:
        return ""
    prefix, a, b = match.groups()
    return f"{prefix.lower()}_{a}.{b}"


def serial_from_bin(path: Path) -> str:
    """Disc serial (``slus_012.79``) found in a BIN, or ``""``."""
    try:
        with open(path, "rb") as fh:
            fh.seek(_SCAN_START)
            match = _BIN_ID_RE.search(fh.read(_SCAN_SIZE))
            if not match:
                fh.seek(0)
                match = _BIN_ID_RE.search(fh.read(_SCAN_FALLBACK))
    except OSError:
        return ""
    if not match:
        return ""
    prefix, a, b = (g.decode("ascii") for g in match.groups())
    return f"{prefix.lower()}_{a}.{b}"


def fetch_cover(cid: str, timeout: float = 15) -> bytes | None:
    """The cover BMP for ``cid``, or None when PSIO-Library has none."""
    if not cid:
        return None
    try:
        resp = requests.get(COVER_URL.format(cover_id=cid), timeout=timeout)
    except requests.RequestException:
        return None
    if resp.status_code != 200 or not resp.content.startswith(b"BM"):
        return None
    return resp.content


def _first_bin(folder: Path) -> Path | None:
    bins = sorted(
        (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".bin"),
        key=lambda p: p.name.lower(),
    )
    return bins[0] if bins else None


def candidate_ids(folder: Path, serials: Iterable[str] = ()) -> list[str]:
    """Cover ids to try for a game folder: disc 1's BIN first, then
    ``serials`` (the catalog's title id), duplicates dropped."""
    ids: list[str] = []
    first = _first_bin(folder)
    if first is not None:
        ids.append(serial_from_bin(first))
    ids.extend(cover_id(s) for s in serials)
    seen: set[str] = set()
    return [i for i in ids if i and not (i in seen or seen.add(i))]


def install_cover(folder: Path, serials: Iterable[str] = (), overwrite: bool = False) -> Path | None:
    """Write ``folder/cover.bmp``.  Returns its path, or None when the folder
    already has one (and ``overwrite`` is off) or no cover was found.
    Never raises: a missing cover must not fail an install."""
    target = folder / COVER_NAME
    try:
        if target.exists() and not overwrite:
            return None
        for cid in candidate_ids(folder, serials):
            data = fetch_cover(cid)
            if data:
                target.write_bytes(data)
                return target
    except OSError:
        return None
    return None
