"""ROM catalog endpoints.

GET  /api/v1/roms              — List all ROMs in catalog (with optional filters:
                                  system, search, has_save, has_ra, limit/offset)
GET  /api/v1/roms/{title_id}   — Download a ROM file (with HTTP Range support)
                                  ?extract=cue  — CHD → CUE/BIN ZIP (PS1, Saturn, etc.)
                                  ?extract=psio — PS1 CHD/CUE → PSIO BIN/CU2 ZIP
                                  ?extract=gdi  — CHD → GDI ZIP (Dreamcast)
                                  ?extract=iso  — CHD → ISO (PSP)
                                  ?extract=cso  — CHD → CSO compressed image (PSP)
                                  ?extract=rvz  — RVZ → ISO (GameCube / Wii via DolphinTool)
                                  ?extract=cia  — 3DS cart image → decrypted CIA
                                                 (installable on CFW 3DS AND usable in emulators)
                                  ?extract=decrypted_cci
                                                 3DS cart image → decrypted CCI for emulators
                                  ?extract=nds  — DS ROM zipped as a single .nds → the raw
                                                 .nds, inflated on the fly (DS homebrew
                                                 client; a loose .nds streams as-is)
                                  PS3 .iso files: streamed raw (RPCS3 mounts ISO directly).
                                  PS3 bundle (subfolder containing .pkg files): streamed as
                                  ZIP_STORED archive of every file in the subfolder.  Loose
                                  .pkg at <rom_dir>/ps3/ root are skipped — operators must
                                  drop PSN content into a per-game subfolder so the catalog
                                  can derive the game name + group .pkg + .rap files.
                                  Xbox .iso files: streamed raw or converted to CCI ZIP.
                                  Xbox bundles (.cci or default.xbe+.iso subfolders):
                                  ZIP by default, or ?extract=iso streams the disc image.
GET  /api/v1/roms/{rom_id}/manifest
                              — Bundle file list (returns single-element list for non-bundle)
GET  /api/v1/roms/{rom_id}/file/{rel_path}
                              — Stream a single file out of a bundle (Range support;
                                members of a zipped MSU pack stream without Range).
                                Used by the PS3 client to route .pkg → /dev_hdd0/packages
                                and .rap → /dev_hdd0/exdata.
POST /api/v1/roms/scan         — Trigger rescan of ROM directory
GET  /api/v1/roms/systems      — List systems with ROMs and counts
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import threading
import unicodedata
import zipfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from app.config import settings


def _conversion_tmp_dir() -> str | None:
    """Resolve where ``tempfile.mkdtemp`` should put conversion workdirs.

    Returns the configured ``settings.tmp_dir`` (creating it if needed) when
    set, otherwise ``None`` so ``mkdtemp`` falls back to its system default.

    Centralised here because (a) every conversion path needs the same
    treatment and (b) we can't rely on the ``TMPDIR`` environment variable —
    uv's bundled python-build-standalone interpreter strips ``TMPDIR`` on
    startup while leaving every other env var alone.
    """
    if settings.tmp_dir is None:
        return None
    try:
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        # If the configured dir can't be created (permissions, missing mount,
        # etc.), fall back to the system default rather than failing the
        # whole request — the server log already records the OSError.
        return None
    return str(settings.tmp_dir)


# ── Conversion output cache ─────────────────────────────────────────────────
#
# 3DS / GameCube / PSP / CHD conversions are slow (multi-minute CPU-bound
# decryption + decompression).  The same source ROM converted to the same
# format always produces the same output, so caching the result by
# (source_path, mtime, size, format) is a free 100% speedup on every
# repeat download.  On a Pi serving a developer who's testing the same
# game over and over, this is the difference between "instant" and
# "seven minutes per attempt."
#
# Cache layout:
#   <settings.tmp_dir>/_conversion_cache/<sha-prefix>_<stem><output_ext>
#
# The cache lives under ``settings.tmp_dir`` (auto-disabled when that's
# unset, mirroring tmpfs-fallback behaviour).  We never evict anything
# automatically — on a sane host with the tmp_dir on a multi-TB volume
# this is fine for years; if disk pressure ever becomes a concern, a
# cron/systemd-timer can prune oldest-mtime entries.

_CACHE_DIR_NAME = "_conversion_cache"


def _conversion_cache_dir() -> Path | None:
    """Persistent cache directory under ``settings.tmp_dir``.  Returns
    ``None`` when no tmp_dir is configured (caching disabled — every
    request goes through the full pipeline)."""
    tmp = _conversion_tmp_dir()
    if tmp is None:
        return None
    cache = Path(tmp) / _CACHE_DIR_NAME
    try:
        cache.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return cache


def _conversion_cache_key(source_path: Path, fmt: str) -> str:
    """Stable 16-char SHA-256 prefix of (absolute path, mtime_ns, size,
    format).  Including mtime + size means the cache invalidates
    automatically when the source ROM is replaced (e.g. user re-downloads
    a fresher dump), without any explicit cache-bust step."""
    st = source_path.stat()
    payload = f"{source_path.absolute()}|{st.st_mtime_ns}|{st.st_size}|{fmt}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _cached_output_path(source_path: Path, fmt: str, output_ext: str) -> Path | None:
    """Predicted cache path for this (source, fmt) — does NOT check
    existence.  Returns ``None`` when caching is disabled."""
    cache = _conversion_cache_dir()
    if cache is None:
        return None
    key = _conversion_cache_key(source_path, fmt)
    return cache / f"{source_path.stem}_{key}{output_ext}"


def _lookup_cached_output(source_path: Path, fmt: str, output_ext: str) -> Path | None:
    """Return path to a pre-computed conversion output if one exists,
    else ``None``.  Callers that get a hit can skip the entire
    converter pipeline and stream straight from the cached file."""
    candidate = _cached_output_path(source_path, fmt, output_ext)
    if candidate is None:
        return None
    return candidate if candidate.is_file() else None


def _save_to_cache(temp_output: Path, source_path: Path, fmt: str, output_ext: str) -> Path:
    """Move a fresh conversion output into the cache and return the new
    path.  When caching is disabled, returns the original path
    unchanged so callers always get a usable Path back.

    Move (not copy) avoids paying for a duplicate write on the slow
    (Pi + USB HDD) tier — ``shutil.move`` is a rename when source +
    destination are on the same filesystem, which is the common case
    when ``settings.tmp_dir`` is set.
    """
    cached_path = _cached_output_path(source_path, fmt, output_ext)
    if cached_path is None:
        return temp_output
    try:
        shutil.move(str(temp_output), str(cached_path))
        return cached_path
    except OSError:
        # If the move fails (cross-fs without permission, dest exists and
        # is busy, etc.), keep using the temp output — the response still
        # works, we just don't get the cache benefit on this request.
        return temp_output


def _conversion_cache_key_multi(source_paths: list[Path], fmt: str) -> str:
    """Cache key over an ordered set of source files (multi-disc PS1).

    Hashes each path's (absolute, mtime_ns, size) so the cache invalidates
    when any disc is replaced.  Discs are hashed in the order supplied
    because order matters for pop-fe (Disc 1 must be argv[0]) — passing
    the same set in a different order would legitimately produce a
    different PBP and so should miss the cache.
    """
    parts: list[str] = []
    for p in source_paths:
        st = p.stat()
        parts.append(f"{p.absolute()}|{st.st_mtime_ns}|{st.st_size}")
    payload = '\n'.join(parts) + f"|{fmt}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _cached_output_by_key(label: str, key: str, output_ext: str) -> Path | None:
    cache = _conversion_cache_dir()
    if cache is None:
        return None
    return cache / f"{label}_{key}{output_ext}"


def _lookup_cached_by_key(label: str, key: str, output_ext: str) -> Path | None:
    candidate = _cached_output_by_key(label, key, output_ext)
    if candidate is None:
        return None
    return candidate if candidate.is_file() else None


def _save_to_cache_by_key(temp_output: Path, label: str, key: str, output_ext: str) -> Path:
    cached = _cached_output_by_key(label, key, output_ext)
    if cached is None:
        return temp_output
    try:
        shutil.move(str(temp_output), str(cached))
        return cached
    except OSError:
        return temp_output


# ── Directory-shaped conversion cache ───────────────────────────────────────
#
# Most conversions produce one file, but the Wii WBFS split produces a set of
# them (Foo.wbfs + Foo.wbf1 + ...) plus a manifest.  Those live together in a
# cache *directory* keyed exactly like the single-file variants.

def _cached_output_dir(source_path: Path, fmt: str) -> Path | None:
    cache = _conversion_cache_dir()
    if cache is None:
        return None
    key = _conversion_cache_key(source_path, fmt)
    return cache / f"{source_path.stem}_{key}_{fmt}"


def _lookup_cached_dir(source_path: Path, fmt: str) -> Path | None:
    """Return a completed cache directory, or ``None``.

    A directory only counts as a hit once its manifest.json exists — that is
    written last, so a half-finished conversion (crash, power cut) is never
    mistaken for a usable result.
    """
    candidate = _cached_output_dir(source_path, fmt)
    if candidate is None:
        return None
    return candidate if (candidate / "manifest.json").is_file() else None


def _save_dir_to_cache(temp_dir: Path, source_path: Path, fmt: str) -> Path:
    cached = _cached_output_dir(source_path, fmt)
    if cached is None:
        return temp_dir
    try:
        if cached.exists():
            shutil.rmtree(cached, ignore_errors=True)
        shutil.move(str(temp_dir), str(cached))
        return cached
    except OSError:
        return temp_dir


# Chunk size for streamed Range responses. 1 MiB is a good balance between
# syscall overhead and keeping memory bounded — a single in-flight request
# never holds more than this much in RAM at a time, so 4GB ROMs over slow
# WAN links cost ~1MB of process memory regardless of file size.
_STREAM_CHUNK = 1 << 20
from app.services import ctr_rom, game_names, ra_index, rom_scanner, stored_zip
from shared import wiiu_meta

router = APIRouter()
logger = logging.getLogger(__name__)

# ── System classification ────────────────────────────────────────────────────

# CD-ROM systems extracted to CUE/BIN zip
_CUE_SYSTEMS = frozenset({
    'PSX', 'PS1',
    'SAT',
    # Sega CD: ``SEGACD`` is canonical (shared.systems); ``SCD``/``MEGACD``
    # are aliases that older catalog entries and external clients still use.
    'SEGACD', 'SCD', 'MEGACD',
    'PCECD', 'PCENGINECD', 'TG16CD',
    '3DO',
    'PCFX',
    # Neo Geo CD: scanner emits ``NEOCD`` (canonical), some older
    # configs / external clients use ``NGCD`` or ``NEOGEOCD`` — list
    # all three so the extract path matches regardless of which alias
    # arrived.  Same pattern for Atari Jaguar CD below.
    'NEOCD', 'NGCD', 'NEOGEOCD',
    'AMIGACD32',
    'JAGCD', 'JAGUARCD',
    # PS2 is dual-media — DVDs go through the ISO extract path, CDs
    # through this CUE/BIN path.  Listing PS2 here gates the CD extract
    # handler; the actual disc-vs-DVD decision per game is made in
    # ``_extract_formats_for_entry`` using the DAT.
    'PS2',
})

# Dreamcast uses GDI format
_GDI_SYSTEMS = frozenset({'DC', 'DREAMCAST'})

# PSP uses its own ISO/CSO pipeline
_PSP_SYSTEMS = frozenset({'PSP'})

# PS2 uses chdman's ``extractdvd`` subcommand for DVD CHDs (single ISO output).
# PS2 CDs continue to flow through ``_extract_cd`` like other CD-ROM systems.
_PS2_SYSTEMS = frozenset({'PS2'})

# GameCube / Wii use RVZ (Dolphin compressed) — convert with DolphinTool
_GC_SYSTEMS = frozenset({'GC', 'WII'})

# Xbox / Xbox 360 disc images.  The server exposes CCI, ISO, and extracted
# folder ZIP variants.  CCI source folders are served as ZIPs because the .cci
# image can travel with attach launchers; ISO source files are streamed raw
# unless the user requests CCI/folder conversion.
_XBOX_SYSTEMS = frozenset({'XBOX', 'X360', 'XBOX360'})
_XBOX_DISC_EXTENSIONS = frozenset({'.cci', '.iso'})

# 3DS cartridge images can be converted to CIA variants
_3DS_SYSTEMS = frozenset({'3DS'})
_3DS_CART_EXTENSIONS = frozenset({'.3ds', '.cci'})

# Nintendo DS: libraries keep carts zipped (No-Intro style, one .nds per zip).
# The DS itself has no room or CPU to spare for unzipping a 100+ MB ROM, so
# ``?extract=nds`` inflates the single ROM member while streaming it.
_NDS_SYSTEMS = frozenset({'NDS', 'DSI'})
_NDS_ROM_EXTENSIONS = frozenset({'.nds', '.dsi', '.srl'})
# Output filenames preserve the original ROM stem — only the extension changes.
# Two formats only: a decrypted CIA (which is also installable on CFW 3DS
# hardware, so one button covers both use-cases) and a decrypted CCI for
# emulators that prefer that format.
_3DS_EXTRACT_SPECS = {
    'cia': {
        'setting': 'rom_3ds_cia_command',
        'env': 'SYNC_ROM_3DS_CIA_COMMAND',
        'label': 'CIA',
        'output_ext': '.cia',
    },
    'decrypted_cci': {
        'setting': 'rom_3ds_decrypted_cci_command',
        'env': 'SYNC_ROM_3DS_DECRYPTED_CCI_COMMAND',
        'label': 'decrypted CCI',
        'output_ext': '.cci',
    },
}
_3DS_EXTRACT_FORMATS = list(_3DS_EXTRACT_SPECS.keys())

# Xbox conversion specs — same shape as the 3DS table so the shared
# ``_expand_command_template`` / cache machinery handles them without
# special-casing.  XGDTool's CLI can create ``--xiso`` and ``--cci`` outputs
# from the opposite source format; the server wraps CCI outputs in a ZIP for
# consistent WebUI downloads.
_XBOX_EXTRACT_SPECS = {
    'cci': {
        'setting': 'rom_xbox_cci_command',
        'env': 'SYNC_ROM_XBOX_CCI_COMMAND',
        'label': 'CCI ZIP',
        'output_ext': '.zip',
        'tool_output_ext': '.cci',
        'mime': 'application/zip',
    },
    'iso': {
        'setting': 'rom_xbox_iso_command',
        'env': 'SYNC_ROM_XBOX_ISO_COMMAND',
        'label': 'ISO',
        'output_ext': '.iso',
        'tool_output_ext': '.iso',
        'mime': 'application/x-iso9660-image',
    },
    'folder': {
        'setting': 'rom_xbox_folder_command',
        'env': 'SYNC_ROM_XBOX_FOLDER_COMMAND',
        'label': 'extracted folder ZIP',
        'output_ext': '.zip',
        'tool_output_ext': '',
        'mime': 'application/zip',
    },
}
_XBOX_EXTRACT_FORMATS = list(_XBOX_EXTRACT_SPECS.keys())

# Wii U.  Unlike the 3DS and Xbox specs above, these are genuinely optional:
# a WUP/NUS dump ships its own ticket, so real hardware AND Cemu 2.x both
# decrypt it themselves and the raw bundle download works untouched.  These
# formats exist only for users who want a decrypted code/content/meta tree or
# a .wua on disk, and are advertised to clients ONLY when the matching command
# is configured (see ``_wiiu_available_formats``) — otherwise a client would
# request a format this server cannot produce and get a 503 instead of a
# perfectly good download.
_WIIU_SYSTEMS = frozenset({'WIIU'})
_WIIU_LOADIINE_DIRS = ('code', 'content', 'meta')
_WIIU_EXTRACT_SPECS = {
    'loadiine': {
        'setting': 'rom_wiiu_loadiine_command',
        'env': 'SYNC_ROM_WIIU_LOADIINE_COMMAND',
        'label': 'decrypted folder ZIP',
        'output_ext': '.zip',
        'mime': 'application/zip',
    },
    'wua': {
        'setting': 'rom_wiiu_wua_command',
        'env': 'SYNC_ROM_WIIU_WUA_COMMAND',
        'label': 'Cemu .wua archive',
        'output_ext': '.wua',
        'mime': 'application/octet-stream',
    },
}
_WIIU_EXTRACT_FORMATS = list(_WIIU_EXTRACT_SPECS.keys())

# PS1 → PSP EBOOT.PBP conversion (popstation-style).  Used by the PSP
# client's ROM Catalog so PS1 games convert into a PBP installable
# under ms0:/PSP/GAME/<id>/.  Spec mirrors the 3DS/Xbox layout so the
# templated command runner + cache code paths handle it without special
# casing.  Output is a single .pbp file served raw (Content-Type
# application/octet-stream) — no zip, no archive, the client writes it
# directly as EBOOT.PBP at the target path.
_PS1_EBOOT_SYSTEMS = frozenset({'PS1', 'PSX'})
_PS1_EBOOT_SPEC = {
    'setting': 'rom_ps1_eboot_command',
    'env': 'SYNC_ROM_PS1_EBOOT_COMMAND',
    'label': 'PSP EBOOT.PBP',
    'output_ext': '.pbp',
    'mime': 'application/octet-stream',
}

# PS1 → POPStarter .VCD conversion (for OPL / Open PS2 Loader on PS2).
# Mirrors the EBOOT spec so it shares the templated-command + cache code
# path.  Output is a single raw .VCD served straight to the client, which
# renames it to the OPL disc-serial convention (``SLUS_012.34.VCD``) and
# drops it into the POPS folder.  Unlike EBOOT there is no multi-disc
# merge — POPStarter keeps one .VCD per disc.
_PS1_VCD_SPEC = {
    'setting': 'rom_ps1_vcd_command',
    'env': 'SYNC_ROM_PS1_VCD_COMMAND',
    'label': 'POPStarter VCD',
    'output_ext': '.vcd',
    'mime': 'application/octet-stream',
}

# All systems that support any CHD extraction
_CD_SYSTEMS   = _CUE_SYSTEMS | _GDI_SYSTEMS
_ALL_EXTRACT  = _CD_SYSTEMS | _PSP_SYSTEMS


# ── List endpoint ────────────────────────────────────────────────────────────

def _system_match_set(system: str) -> set[str]:
    """Every spelling of a system code a catalog entry might carry.

    Clients send the canonical code from ``shared.systems`` (``SEGACD``),
    but entries indexed before an alias was normalised can still hold the
    alias (``SCD``).  Matching the whole alias group keeps a client working
    against a catalog that has not been rescanned yet.
    """
    from shared.systems import SYSTEM_ALIASES

    requested = (system or "").strip().upper()
    if not requested:
        return set()
    canonical = SYSTEM_ALIASES.get(requested, requested)
    group = {requested, canonical}
    group.update(
        alias for alias, target in SYSTEM_ALIASES.items() if target == canonical
    )
    return group


@router.get("/roms")
async def list_roms(
    system: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    has_save: Optional[bool] = Query(None),
    has_ra: Optional[bool] = Query(
        None,
        description=(
            "true: only ROMs with a RetroAchievements set (at least one "
            "achievement, hash or title match); false: only the others"
        ),
    ),
    limit: Optional[int] = Query(None, ge=1, le=20000),
    offset: int = Query(0, ge=0),
):
    catalog = rom_scanner.get()
    if not catalog:
        return {"roms": [], "total": 0, "offset": 0, "limit": limit,
                "has_more": False, "has_ra": has_ra}

    entries = catalog.list_all()

    if system:
        entries = [e for e in entries if e.system in _system_match_set(system)]

    if search:
        term = search.lower()
        entries = [e for e in entries if term in e.name.lower() or term in e.filename.lower()]

    if has_save is not None:
        from app.services import storage
        if has_save:
            entries = [e for e in entries if storage.title_exists(e.title_id)]
        else:
            entries = [e for e in entries if not storage.title_exists(e.title_id)]

    if has_ra is not None:
        # Filtered here rather than by the client so a small device can page
        # through only the games it asked for.
        with_set = _paths_with_achievements(entries)
        entries = [e for e in entries if (e.path in with_set) == has_ra]

    # `total` is always the full filtered count — essential for the client to
    # know whether to page further or show a "showing X of Y" hint.
    total = len(entries)

    # Multi-disc PS1 grouping must be computed over the full filtered set
    # before pagination — otherwise a multi-disc game split across page
    # boundaries would report wrong disc_total values.  Maps rom_id →
    # (disc_index, disc_total, primary_rom_id).  Single-disc games get
    # the trivial (1, 1, rom_id) tuple.
    ps1_disc_meta = _ps1_compute_disc_groups(entries)
    wiiu_group_meta = _wiiu_compute_content_groups(entries)

    if limit is not None:
        page = entries[offset : offset + limit]
        has_more = (offset + len(page)) < total
    else:
        page = entries[offset:] if offset else entries
        has_more = False

    result = []
    for e in page:
        d = e.to_dict()
        extract_format, extract_formats = _extract_formats_for_entry(e)
        if extract_format:
            d['extract_format'] = extract_format
        if extract_formats:
            d['extract_formats'] = extract_formats
        meta = ps1_disc_meta.get(e.rom_id)
        if meta is not None:
            d['disc_index'], d['disc_total'], d['primary_rom_id'] = meta
        wiiu = wiiu_group_meta.get(e.rom_id)
        if wiiu is not None:
            d['content_type'], d['base_title_id'], d['related_rom_ids'] = wiiu
        result.append(d)

    # RetroAchievements badges, in one batched lookup for the whole page.
    ra_index.annotate(page, result)

    return {
        "roms": result,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        # Echoed so a client can tell the filter was applied (older servers
        # ignore the parameter and omit this key).
        "has_ra": has_ra,
    }


def _paths_with_achievements(entries) -> set[str]:
    """Catalog paths whose RetroAchievements set has at least one achievement.

    Same rule as the clients' RA badge: a registered hash with no set (0)
    or an unreadable count (-1) earns nothing.  Title-only matches count,
    like the MiSTer's RA-only view, since that is all disc systems get.
    """
    try:
        found = ra_index.lookup([e.path for e in entries if e.path])
    except Exception:  # noqa: BLE001 - a broken index must not break /roms
        logger.exception("[roms] RA lookup for has_ra failed")
        return set()
    return {
        path for path, data in found.items()
        if (data.get("ra_achievements") or 0) > 0
    }


def _wiiu_compute_content_groups(entries) -> dict[str, tuple[str, str, list[str]]]:
    """Link Wii U base games to their updates and DLC.

    A Wii U title id encodes the content kind in its high word and shares the
    low word across every piece of a game, so ``0005000E10145C00`` is the
    update for ``0005000010145C00`` with no database needed.

    Returns a map keyed on ``rom_id`` giving
    ``(content_type, base_title_id, related_rom_ids)``.  ``related_rom_ids``
    is the *other* pieces of the same game, ordered game → update → DLC →
    demo, which is both the install order hardware needs and the order a
    client should queue downloads in.  Entries with no siblings still get a
    row (with an empty list) so a client can read ``content_type`` without an
    extra lookup.
    """
    # Install/queue order.  A DLC installed before its base game is rejected
    # by MCP, so this ordering is load-bearing, not cosmetic.
    order = {'game': 0, 'update': 1, 'dlc': 2, 'demo': 3}

    wiiu = [
        e for e in entries
        if (e.system or '').upper() in _WIIU_SYSTEMS
        and wiiu_meta.content_type(e.title_id or '')
    ]
    if not wiiu:
        return {}

    by_base: dict[str, list] = {}
    for e in wiiu:
        by_base.setdefault(wiiu_meta.base_title_id(e.title_id), []).append(e)

    result: dict[str, tuple[str, str, list[str]]] = {}
    for base_id, group in by_base.items():
        group.sort(key=lambda e: (
            order.get(wiiu_meta.content_type(e.title_id), 9), e.rom_id
        ))
        for e in group:
            related = [o.rom_id for o in group if o.rom_id != e.rom_id]
            result[e.rom_id] = (
                wiiu_meta.content_type(e.title_id), base_id, related,
            )
    return result


def _ps1_compute_disc_groups(entries) -> dict[str, tuple[int, int, str]]:
    """Group PS1 entries by ``title_id`` to surface multi-disc info to
    clients.  Returns a map keyed on ``rom_id``; PS1 entries get
    ``(disc_index, disc_total, primary_rom_id)``, non-PS1 entries are
    omitted (clients only branch on PS1).

    Single-disc PS1 games still get an entry with ``(1, 1, rom_id)`` so
    the PSP client can use the field's presence as a "this is a PS1
    game" flag without an extra system check.
    """
    ps1 = [
        e for e in entries
        if (e.system or '').upper() in _PS1_EBOOT_SYSTEMS and e.title_id
    ]

    # Only files carrying an explicit (Disc N) tag can form a multi-disc set,
    # and the set must span at least two distinct disc numbers.  Keying by
    # (title_id, variant_key) keeps same-serial editions (e.g. vanilla vs
    # [Restored] or [T-En ...]) in separate multi-disc sets, and keeps
    # same-serial single-disc revisions (Alundra + Alundra (Rev 1)) separate.
    tagged: dict[tuple[str, str], list] = {}
    for e in ps1:
        if _ps1_has_disc_tag(e.filename):
            key = (e.title_id, _ps1_disc_variant_key(e.filename))
            tagged.setdefault(key, []).append(e)

    multi: dict[str, tuple[int, int, str]] = {}
    for group in tagged.values():
        if len(group) < 2 or len({_ps1_disc_number(e.filename) for e in group}) < 2:
            continue
        group.sort(key=lambda e: (_ps1_disc_number(e.filename), e.filename))
        total = len(group)
        primary_rom_id = group[0].rom_id
        for idx, e in enumerate(group, 1):
            multi[e.rom_id] = (idx, total, primary_rom_id)

    # Single-disc PS1 games still report (1, 1, rom_id) so clients can use
    # the field's presence as a "this is a PS1 game" flag.
    return {e.rom_id: multi.get(e.rom_id, (1, 1, e.rom_id)) for e in ps1}


# ── Misc endpoints ───────────────────────────────────────────────────────────

@router.get("/roms/systems")
async def list_systems():
    catalog = rom_scanner.get()
    if not catalog:
        return {"systems": [], "stats": {}}
    return {"systems": catalog.systems(), "stats": catalog.stats()}


@router.get("/roms/fingerprints")
async def list_fingerprints():
    """Per-system catalogue fingerprints, for clients that cache the list.

    A client keeps the catalogue on disk with each system's fingerprint and,
    on the next start, asks only for the systems whose fingerprint moved. The
    whole response is a few hundred bytes against a multi-megabyte catalogue,
    which is what makes opening the client instant on a device that would
    otherwise re-download 20,000 rows every time.
    """
    catalog = rom_scanner.get()
    if not catalog:
        return {"systems": {}}
    return {"systems": catalog.fingerprints()}


@router.get("/roms/share-link")
async def create_share_link(
    path: str = Query(..., description="Path to share, e.g. /api/v1/roms/SLUS00922"),
    ttl_days: int = Query(7, ge=1, le=30),
):
    """Mint an HMAC-signed share URL for a download path.

    The returned URL embeds a short-lived token (default 7 days) and
    can be pasted into a browser by anyone — no API key needed.  The
    token is bound to the exact path, so it can't be replayed against
    another ROM / save.  Rotating ``settings.api_key`` invalidates
    every previously-issued share link.

    Allow-listed prefixes only (``/api/v1/roms/<id>``,
    ``/api/v1/saves/<id>``); admin-shaped sub-routes (scan / systems)
    are rejected so a leaked token can't escalate.
    """
    from app.services import share_token

    # Strip any pre-existing query string the caller might have left on
    # the path (the WebUI sometimes builds these from a download URL
    # that already had ``?api_key=...``).  We sign the bare path only.
    bare_path = path.split("?", 1)[0]

    if not share_token.is_shareable_path(bare_path):
        return JSONResponse(
            status_code=400,
            content={
                "detail": (
                    "Path is not shareable.  Only individual ROM and save "
                    "download paths can be shared."
                )
            },
        )

    token, expires = share_token.make(bare_path, ttl_seconds=ttl_days * 86400)
    return {
        "path": bare_path,
        "token": token,
        "expires_at": expires,
        "url": f"{bare_path}?token={token}",
    }


@router.get("/roms/scan")
async def trigger_scan(request: Request, use_crc32: bool = Query(False)):
    # Only admin users may trigger a rescan
    from app.config import settings as _settings
    remote_user = request.headers.get("X-Remote-User", "")
    is_admin = (not remote_user) or (remote_user in _settings.admin_users_set)
    if not is_admin:
        return JSONResponse(status_code=403, content={"detail": "Admin access required"})

    catalog = rom_scanner.rescan(use_crc32=use_crc32)
    if not catalog:
        return {"status": "no_rom_dir", "count": 0}
    # Same housekeeping as the periodic scan (zstd CHDs, RA index), in the
    # background so the response doesn't wait for it.
    import asyncio

    from app.main import library_maintenance
    asyncio.create_task(library_maintenance(catalog))
    return {"status": "ok", "count": len(catalog.entries)}


# ── ROM bundle helpers ───────────────────────────────────────────────────────
#
# A bundle entry corresponds to ``<rom_dir>/<system>/<subfolder>/`` containing
# multiple files that must travel together (PS3 .pkg + .rap, Xbox .cci +
# launchers, PS1 cue/bin folders, etc.).  The catalog row's ``path`` field
# stores the relative subfolder so the routes below can find the on-disk
# source without a second DB lookup.


def _bundle_dir_for(entry, rom_dir: Path) -> Path | None:
    if not getattr(entry, 'is_bundle', False):
        return None
    bundle_dir = (rom_dir / entry.path).resolve()
    rom_dir_resolved = rom_dir.resolve()
    # Guard against a malicious or stale catalog row pointing outside the
    # rom_dir tree (e.g. an absolute path or "../").  rom_dir_resolved must
    # be a strict prefix of bundle_dir.
    try:
        bundle_dir.relative_to(rom_dir_resolved)
    except ValueError:
        return None
    if not bundle_dir.is_dir():
        return None
    return bundle_dir


def _bundle_zip_for(entry, rom_dir: Path) -> Path | None:
    """The archive behind a *file*-backed bundle — a zipped MSU pack.

    Same containment guard as :func:`_bundle_dir_for`; returns None for
    directory bundles and for anything that is not a plain file.
    """
    if not getattr(entry, 'is_bundle', False):
        return None
    zip_path = (rom_dir / entry.path).resolve()
    try:
        zip_path.relative_to(rom_dir.resolve())
    except ValueError:
        return None
    if not zip_path.is_file():
        return None
    return zip_path


# Zip compression methods a member can be served from: stored (0), deflate
# (8, Python's zipfile) and zstd (93, the zstandard package - zipfile has no
# zstd before Python 3.14, and Wii RVZ sets are often zipped with it).
_ZIP_STORED, _ZIP_DEFLATED, _ZIP_ZSTD = 0, 8, 93


def _zip_member_data_offset(zip_path: Path, info: zipfile.ZipInfo) -> int:
    """Where a member's (compressed) bytes start: past its local header."""
    with open(zip_path, 'rb') as f:
        f.seek(info.header_offset)
        header = f.read(30)
    if len(header) != 30 or header[:4] != b'PK\x03\x04':
        raise zipfile.BadZipFile("bad local header")
    name_len = int.from_bytes(header[26:28], 'little')
    extra_len = int.from_bytes(header[28:30], 'little')
    return info.header_offset + 30 + name_len + extra_len


def _serve_zip_member(
    zip_path: Path, rel_path: str, range_header: Optional[str] = None
) -> Response:
    """Stream one member out of a zip: a zipped pack's file, or the game in a
    zipped ROM.

    Members are addressed the way the manifest lists them - without the
    single wrapping folder the pack may have been zipped with - so both
    spellings are tried.  A stored member is a plain slice of the zip, so it
    honours Range (resumable, segmented downloads); a deflated or zstd one
    streams through its decompressor, without Range, since a compressed
    offset can't be seeked to.
    """
    try:
        zf = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile):
        return Response(status_code=404, content="Bundle archive unreadable")
    from shared import msu
    root, _names = msu.strip_common_root(
        i.filename for i in zf.infolist() if not i.is_dir()
    )
    candidates = [rel_path] + ([f"{root}/{rel_path}"] if root else [])
    info = None
    for name in candidates:
        try:
            info = zf.getinfo(name)
            break
        except KeyError:
            continue
    zf.close()
    if info is None or info.is_dir():
        return Response(status_code=404,
                        content=f"Bundle file not found: {rel_path}")
    name = Path(info.filename).name
    media_type = _content_type(info.filename)
    disposition = {'Content-Disposition': f'attachment; filename="{name}"'}
    try:
        offset = _zip_member_data_offset(zip_path, info)
    except (OSError, zipfile.BadZipFile) as exc:
        return Response(status_code=422, content=f"Can't read {info.filename}: {exc}")

    if info.compress_type == _ZIP_STORED:
        size = info.file_size
        start, end = 0, size - 1
        status = 200
        headers = dict(disposition, **{'Accept-Ranges': 'bytes'})
        if range_header:
            start, end = _parse_range(range_header, size)
            if start is None:
                return Response(status_code=416, headers={'Content-Range': f'bytes */{size}'})
            status = 206
            headers['Content-Range'] = f'bytes {start}-{end}/{size}'
        length = end - start + 1 if size else 0
        headers['Content-Length'] = str(length)

        def _slice():
            with open(zip_path, 'rb') as f:
                f.seek(offset + start)
                remaining = length
                while remaining > 0:
                    buf = f.read(min(_STREAM_CHUNK, remaining))
                    if not buf:
                        break
                    remaining -= len(buf)
                    yield buf

        return StreamingResponse(_slice(), status_code=status, media_type=media_type,
                                 headers=headers)

    if info.compress_type == _ZIP_DEFLATED:
        def _inflate():
            with zipfile.ZipFile(zip_path) as z, z.open(info) as fh:
                while True:
                    buf = fh.read(_STREAM_CHUNK)
                    if not buf:
                        break
                    yield buf
        body = _inflate()
    elif info.compress_type == _ZIP_ZSTD:
        import zstandard

        def _unzstd():
            with open(zip_path, 'rb') as f:
                f.seek(offset)
                reader = zstandard.ZstdDecompressor().stream_reader(
                    f, read_across_frames=True, closefd=False)
                remaining = info.file_size
                while remaining > 0:
                    buf = reader.read(min(_STREAM_CHUNK, remaining))
                    if not buf:
                        break
                    remaining -= len(buf)
                    yield buf
        body = _unzstd()
    else:
        return Response(status_code=422,
                        content=f"Can't extract {info.filename}: "
                                f"unsupported zip compression {info.compress_type}")
    return StreamingResponse(body, media_type=media_type,
                             headers=dict(disposition, **{'Content-Length': str(info.file_size)}))


def _bundle_manifest_files(entry) -> list[dict]:
    """Return the [{name, size}] list stored in the catalog row.

    Falls through to a live filesystem walk when the row didn't carry the
    list (older catalog rows or a manual rescan glitch).  Filtering matches
    the scanner's keep-list so we never advertise a file the bundle ZIP
    wouldn't ship.
    """
    files = getattr(entry, 'bundle_files', None) or []
    if files:
        return list(files)

    rom_dir = settings.rom_dir
    if rom_dir is None:
        return []
    bundle_dir = _bundle_dir_for(entry, rom_dir)
    if bundle_dir is None:
        return []

    sys_up = (getattr(entry, 'system', '') or '').upper()
    out: list[dict] = []
    for f in sorted(bundle_dir.rglob('*')):
        if not f.is_file():
            continue
        if f.name.lower() in {'metadata.txt', 'systeminfo.txt'}:
            continue
        if sys_up in _XBOX_SYSTEMS:
            keep = True
        else:
            ext = f.suffix.lower()
            keep = (
                ext == '.pkg'
                or ext in {'.rap', '.edat'}
                or ext in {'.iso', '.pbp', '.cci', '.xbe'}
            )
            if not keep:
                continue
        out.append({
            'name': f.relative_to(bundle_dir).as_posix(),
            'size': f.stat().st_size,
        })
    return out


def _safe_archive_stem(value: str, fallback: str = "bundle") -> str:
    return re.sub(r'[^A-Za-z0-9_.\- ]+', '_', value).strip('_ ') or fallback


def _xbox_bundle_cci_path(entry, bundle_dir: Path) -> Path | None:
    files = _bundle_manifest_files(entry)
    cci_files = [
        bundle_dir / f['name']
        for f in files
        if Path(str(f.get('name', ''))).suffix.lower() == '.cci'
    ]
    cci_files = [p for p in cci_files if p.is_file()]
    if not cci_files:
        # Stale manifest fallback: scan the directory directly.
        cci_files = sorted(p for p in bundle_dir.rglob('*.cci') if p.is_file())
    if not cci_files:
        return None
    # Libraries should have one CCI per game folder. If an operator drops
    # multiple parts in there, choosing the largest is the least surprising
    # deterministic fallback for the ISO conversion path.
    return max(cci_files, key=lambda p: p.stat().st_size)


def _xbox_bundle_iso_path(entry, bundle_dir: Path) -> Path | None:
    """Find the .iso file inside an Xbox bundle directory.

    Some Xbox game bundles contain a ``default.xbe`` launcher alongside a
    raw ``.iso`` instead of a ``.cci``.  These should be treated the same
    as CCI bundles — when the client requests ``?extract=iso``, we stream
    the ISO directly (no conversion needed).
    """
    files = _bundle_manifest_files(entry)
    iso_files = [
        bundle_dir / f['name']
        for f in files
        if Path(str(f.get('name', ''))).suffix.lower() == '.iso'
    ]
    iso_files = [p for p in iso_files if p.is_file()]
    if not iso_files:
        iso_files = sorted(p for p in bundle_dir.rglob('*.iso') if p.is_file())
    if not iso_files:
        return None
    return max(iso_files, key=lambda p: p.stat().st_size)


async def _serve_single_file_zip(
    source_path: Path,
    zip_stem: str,
    arcname: str | None = None,
    cache_source: Path | None = None,
    cache_fmt: str | None = None,
) -> Response:
    """Wrap a single file in a ZIP_STORED archive and stream it."""
    output_ext = '.zip'
    if cache_source is not None and cache_fmt:
        cached = _lookup_cached_output(cache_source, cache_fmt, output_ext)
        if cached is not None:
            return _stream_file_response(cached, 'application/zip')

    tmpdir = tempfile.mkdtemp(prefix='single_file_zip_', dir=_conversion_tmp_dir())
    safe_stem = _safe_archive_stem(zip_stem)
    zip_path = Path(tmpdir) / f'{safe_stem}.zip'
    member_name = arcname or source_path.name

    def _build_zip() -> Path:
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
            zf.write(source_path, arcname=member_name)
        return zip_path

    try:
        out_path = await asyncio.get_event_loop().run_in_executor(None, _build_zip)
    except Exception as exc:  # pragma: no cover — disk error path
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"ZIP failed: {exc}")

    if cache_source is not None and cache_fmt:
        out_path = _save_to_cache(out_path, cache_source, cache_fmt, output_ext)
    return _stream_file_response(out_path, 'application/zip', cleanup_dir=tmpdir)


async def _serve_bundle_zip(entry, bundle_dir: Path) -> Response:
    """Return a ZIP_STORED archive of every file in the bundle.

    PSN packages are already incompressible (encrypted blobs), so deflate
    just wastes CPU.  ZIP_STORED also lets us advertise an exact
    Content-Length without re-archiving every request: the ZIP overhead is
    fixed (30 byte local header + 46 byte central directory entry per
    member, plus 22 byte EOCD).  We materialise the ZIP to a tempfile so
    Starlette can stream it with proper Range support.
    """
    files = _bundle_manifest_files(entry)
    if not files:
        return Response(status_code=404, content="Bundle is empty on disk")

    tmpdir = tempfile.mkdtemp(prefix='rom_bundle_', dir=_conversion_tmp_dir())
    safe_stem = _safe_archive_stem(entry.name)
    zip_path = Path(tmpdir) / f'{safe_stem}.zip'

    def _build_zip() -> Path:
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
            for f in files:
                src = bundle_dir / f['name']
                if not src.is_file():
                    continue
                zf.write(src, arcname=f['name'])
        return zip_path

    try:
        out_path = await asyncio.get_event_loop().run_in_executor(None, _build_zip)
    except Exception as exc:  # pragma: no cover — disk error path
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Bundle ZIP failed: {exc}")

    return _stream_file_response(out_path, 'application/zip', cleanup_dir=tmpdir)


# ── Bundle-specific endpoints ───────────────────────────────────────────────
#
# Both routes are mounted BEFORE the catch-all download route below so the
# FastAPI matcher resolves them first.  ``rom_key`` here is always a single
# segment because ``download_rom`` already URL-escapes it on the way out;
# bundle ids never contain slashes.


@router.get("/roms/{rom_key}/manifest")
async def rom_manifest(rom_key: str):
    """Return the file list for a bundle entry.

    Single-file ROMs return a 1-element manifest with the on-disk name +
    size, so the desktop / steamdeck / PS3 client can use one code path
    regardless of bundle-ness.
    """
    catalog = rom_scanner.get()
    if not catalog:
        return JSONResponse(status_code=404, content={"detail": "no catalog"})

    entry = catalog.get(rom_key)
    if not entry:
        for e in catalog.list_all():
            if e.title_id == rom_key:
                entry = e
                break
    if not entry:
        return JSONResponse(status_code=404,
                            content={"detail": f"ROM not found: {rom_key}"})

    rom_dir = settings.rom_dir
    if rom_dir is None:
        return JSONResponse(status_code=404,
                            content={"detail": "ROM directory not configured"})

    if getattr(entry, 'is_bundle', False):
        files = _bundle_manifest_files(entry)
        return {
            "rom_id": entry.rom_id,
            "is_bundle": True,
            "name": entry.name,
            "system": entry.system,
            "total_size": entry.size,
            "files": files,
        }

    file_path = rom_dir / entry.path
    if not file_path.is_file():
        return JSONResponse(status_code=404,
                            content={"detail": "ROM file missing on disk"})
    manifest = {
        "rom_id": entry.rom_id,
        "is_bundle": False,
        "name": entry.name,
        "system": entry.system,
        "total_size": file_path.stat().st_size,
        "files": [{"name": entry.filename, "size": file_path.stat().st_size}],
    }
    if file_path.suffix.lower() == '.zip':
        # what is inside, for a client that wants one member via /file/<name>
        try:
            with zipfile.ZipFile(file_path) as zf:
                manifest["members"] = [
                    {"name": i.filename, "size": i.file_size,
                     "compression": i.compress_type}
                    for i in zf.infolist() if not i.is_dir()
                ]
        except (OSError, zipfile.BadZipFile):
            pass
    return manifest


@router.api_route("/roms/{rom_key}/file/{rel_path:path}",
                  methods=["GET", "HEAD"])
async def download_bundle_file(
    rom_key: str,
    rel_path: str,
    range_header: Optional[str] = Header(None, alias="Range"),
):
    """Serve a single file out of a PS3 bundle.

    Used by the PS3 client so it can route .pkg files to /dev_hdd0/packages
    and .rap files to /dev_hdd0/exdata without downloading a ZIP first.
    Each file uses Range so very large packages can resume across sessions
    on the slow PS3 connection.
    """
    catalog = rom_scanner.get()
    if not catalog:
        return Response(status_code=404, content="No ROM catalog available")

    entry = catalog.get(rom_key)
    if not entry:
        for e in catalog.list_all():
            if e.title_id == rom_key:
                entry = e
                break
    if not entry:
        return Response(status_code=404, content=f"ROM not found: {rom_key}")
    rom_dir = settings.rom_dir
    if rom_dir is None:
        return Response(status_code=404, content="ROM directory not configured")
    if not getattr(entry, 'is_bundle', False):
        # a zipped single-file ROM: its members, e.g. the .rvz in a Wii zip
        zip_path = rom_dir / entry.path
        if zip_path.suffix.lower() != '.zip' or not zip_path.is_file():
            return Response(status_code=400,
                            content="ROM is not a bundle; use /roms/<rom_id>")
        if rel_path.startswith("/") or ".." in Path(rel_path).parts:
            return Response(status_code=400, content="Bad bundle file path")
        return _serve_zip_member(zip_path, rel_path, range_header)

    bundle_dir = _bundle_dir_for(entry, rom_dir)
    if bundle_dir is None:
        zip_path = _bundle_zip_for(entry, rom_dir)
        if zip_path is not None:
            if rel_path.startswith("/") or ".." in Path(rel_path).parts:
                return Response(status_code=400, content="Bad bundle file path")
            return _serve_zip_member(zip_path, rel_path, range_header)
        return Response(status_code=404,
                        content="Bundle directory missing on disk")

    # Path traversal guard: refuse anything that escapes the bundle dir
    # after resolution (PSL1GHT / curl / our own clients all send normal
    # POSIX paths so we don't need URL-decode magic here).
    requested = (bundle_dir / rel_path).resolve()
    try:
        requested.relative_to(bundle_dir.resolve())
    except ValueError:
        return Response(status_code=400, content="Bad bundle file path")

    if not requested.is_file():
        return Response(status_code=404,
                        content=f"Bundle file not found: {rel_path}")

    file_size = requested.stat().st_size
    content_type = _content_type(requested.name)

    if range_header:
        return _serve_range(requested, file_size, content_type, range_header)
    return _serve_full(requested, file_size, content_type)


# ── Wii split-WBFS endpoints ─────────────────────────────────────────────────
#
# MUST stay above the /roms/{rom_key:path} catch-all below, otherwise the
# catch-all swallows "<id>/wbfs-manifest" as a rom key.

def _resolve_rom_source(rom_key: str) -> tuple[object | None, Path | None, Response | None]:
    """Look up a catalog entry + its on-disk file, or an error Response."""
    catalog = rom_scanner.get()
    if not catalog:
        return None, None, Response(status_code=404, content="No ROM catalog available")

    entry = catalog.get(rom_key)
    if not entry:
        for e in catalog.list_all():
            if e.title_id == rom_key:
                entry = e
                break
    if not entry:
        return None, None, Response(status_code=404, content=f"ROM not found: {rom_key}")
    if getattr(entry, 'is_bundle', False):
        return entry, None, Response(status_code=400,
                                     content="Bundle entries have no WBFS conversion")

    rom_dir = settings.rom_dir
    if not rom_dir:
        return entry, None, Response(status_code=404, content="ROM directory not configured")

    file_path = rom_dir / entry.path
    if not file_path.is_file():
        return entry, None, Response(status_code=404, content="ROM file not found on disk")
    return entry, file_path, None


async def _wbfs_cache_for(rom_key: str) -> tuple[Path | None, Response | None]:
    entry, file_path, err = _resolve_rom_source(rom_key)
    if err is not None:
        return None, err

    def _run() -> tuple[Path | None, str | None]:
        return _build_wbfs_dir(file_path, entry.name)

    try:
        cache_dir, error = await asyncio.get_event_loop().run_in_executor(None, _run)
    except subprocess.TimeoutExpired:
        return None, Response(status_code=504,
                              content="WBFS conversion timed out (>30 min)")
    if error:
        # Missing converter is an environment problem, not a bad request.
        status = 503 if 'not found' in error else 500
        return None, Response(status_code=status, content=error)
    return cache_dir, None


@router.get("/roms/{rom_key}/wbfs-manifest")
async def rom_wbfs_manifest(rom_key: str):
    """Convert a Wii ROM to split WBFS and return the part list.

    The first call for a given ROM runs RVZ → ISO → split WBFS, which takes
    minutes on a dual-layer disc; clients should use a long timeout.  Later
    calls are served from the conversion cache.
    """
    cache_dir, err = await _wbfs_cache_for(rom_key)
    if err is not None:
        return JSONResponse(status_code=err.status_code,
                            content={"detail": bytes(err.body).decode(errors="replace")})

    manifest = json.loads((cache_dir / "manifest.json").read_text(encoding="utf-8"))
    return manifest


@router.api_route("/roms/{rom_key}/wbfs/{filename}", methods=["GET", "HEAD"])
async def download_wbfs_part(
    rom_key: str,
    filename: str,
    range_header: Optional[str] = Header(None, alias="Range"),
):
    """Stream one split WBFS part, with Range support so a part resumes."""
    if not _WBFS_PART_RE.match(filename):
        return Response(status_code=400, content="Bad WBFS part name")

    cache_dir, err = await _wbfs_cache_for(rom_key)
    if err is not None:
        return err

    part = cache_dir / filename
    if not part.is_file():
        return Response(status_code=404, content=f"WBFS part not found: {filename}")

    file_size = part.stat().st_size
    if range_header:
        return _serve_range(part, file_size, 'application/octet-stream', range_header)
    return _serve_full(part, file_size, 'application/octet-stream')


# ── Download endpoint ────────────────────────────────────────────────────────

@router.api_route("/roms/{rom_key:path}", methods=["GET", "HEAD"])
async def download_rom(
    rom_key: str,
    request: Request,
    extract: Optional[str] = Query(
        None,
        description=(
            "Extract format: 'cue' (CUE/BIN zip), 'gdi' (GDI zip), "
            "'psio' (PS1 BIN/CU2 zip), "
            "'iso' (PSP ISO), 'cso' (PSP compressed ISO), "
            "'cia' (3DS decrypted CIA, also installable on CFW hardware), "
            "'decrypted_cci' (3DS decrypted CCI for emulators), "
            "'cci' (Xbox CCI ZIP), 'iso' (Xbox ISO)"
        ),
    ),
    range_header: Optional[str] = Header(None, alias="Range"),
):
    catalog = rom_scanner.get()
    if not catalog:
        return Response(status_code=404, content="No ROM catalog available")

    # The catalog is keyed by `rom_id` (always unique). For most ROMs
    # rom_id == title_id, so plain title_id lookups still resolve. But
    # multi-variant titles (e.g. Saturn ROM hacks sharing a Saturn product
    # code, or multi-disc games whose disc index is stripped from the
    # serial) collide on title_id and only the rom_id is unique. Older
    # clients / deep links may still send the title_id; fall back to the
    # first entry whose title_id matches so they keep working, while new
    # clients should send rom_id directly.
    entry = catalog.get(rom_key)
    if not entry:
        for e in catalog.list_all():
            if e.title_id == rom_key:
                entry = e
                break
    if not entry:
        return Response(status_code=404, content=f"ROM not found: {rom_key}")

    rom_dir = settings.rom_dir
    if not rom_dir:
        return Response(status_code=404, content="ROM directory not configured")

    sys_up = (entry.system or '').upper()

    # Bundle entry → /<system>/<subfolder> on disk holds many files.  Serve
    # the whole subfolder as a ZIP by default.  Xbox bundles additionally
    # support ``?extract=iso`` by converting the source .cci inside the
    # bundle, while ``?extract=cci`` remains the bundle ZIP.
    if getattr(entry, 'is_bundle', False):
        bundle_dir = _bundle_dir_for(entry, rom_dir)
        if bundle_dir is None:
            # A zipped MSU pack is already the archive a client wants:
            # stream it as-is, Range included, rather than re-zipping
            # hundreds of MB of PCM through a tempfile.
            zip_path = _bundle_zip_for(entry, rom_dir)
            if zip_path is not None:
                file_size = zip_path.stat().st_size
                if range_header:
                    return _serve_range(zip_path, file_size,
                                        'application/zip', range_header)
                return _serve_full(zip_path, file_size, 'application/zip')
            return Response(status_code=404,
                            content="Bundle directory not found on disk")
        if extract:
            fmt = extract.lower()
            if sys_up in _XBOX_SYSTEMS and fmt in _XBOX_EXTRACT_SPECS:
                if fmt == 'cci':
                    return await _serve_bundle_zip(entry, bundle_dir)
                # Try CCI first (needs conversion to ISO or folder extraction).
                cci_path = _xbox_bundle_cci_path(entry, bundle_dir)
                if cci_path is not None:
                    return await _extract_xbox(
                        cci_path, sys_up, fmt, display_stem=entry.name
                    )
                # No CCI found — bundle contains raw files (default.xbe + .iso).
                if fmt == 'iso':
                    # Emulator clients (xemu) just need the disc image.
                    iso_path = _xbox_bundle_iso_path(entry, bundle_dir)
                    if iso_path is not None:
                        return _stream_file_response(iso_path, 'application/octet-stream')
                if fmt == 'folder':
                    # Xbox hardware client wants extracted game files.
                    # The bundle already IS an extracted folder (default.xbe
                    # + .iso), so serve as ZIP directly — no conversion.
                    return await _serve_bundle_zip(entry, bundle_dir)
                return Response(
                    status_code=404,
                    content="Xbox bundle has no .cci or .iso disc image",
                )
            if sys_up in _PS1_EBOOT_SYSTEMS and fmt == 'psio':
                return await _extract_ps1_psio(sys_up, entry)
            if sys_up in _WIIU_SYSTEMS and fmt in _WIIU_EXTRACT_SPECS:
                # Emulator clients ask for a decrypted shape; the default
                # (no ?extract) stays the raw WUP ZIP that real hardware
                # installs.
                return await _extract_wiiu(entry, bundle_dir, fmt)
        return await _serve_bundle_zip(entry, bundle_dir)

    file_path = rom_dir / entry.path
    if not file_path.is_file():
        return Response(status_code=404, content="ROM file not found on disk")

    if extract:
        fmt = extract.lower()
        if fmt == 'nds' and sys_up in _NDS_SYSTEMS:
            return _serve_nds_rom(file_path, range_header,
                                  head_only=request.method == 'HEAD')
        if sys_up in _XBOX_SYSTEMS and fmt in _XBOX_EXTRACT_SPECS:
            # Xbox CCI/ISO conversions go through the templated command
            # runner or a no-op direct stream when the source already
            # matches the requested target.
            return await _extract_xbox(file_path, sys_up, fmt)
        elif fmt in _3DS_EXTRACT_SPECS:
            return await _extract_3ds(file_path, sys_up, fmt)
        elif fmt == 'eboot' and sys_up in _PS1_EBOOT_SYSTEMS:
            # PS1 → PSP EBOOT.PBP via pop-fe; check before the generic
            # CUE/BIN ``_extract_cd`` branch so PS1 doesn't silently
            # fall through to the wrong handler.  ``entry`` is required
            # so the handler can look up sibling discs (multi-disc
            # games) by shared ``title_id``.
            return await _extract_ps1_eboot(file_path, sys_up, entry)
        elif fmt == 'vcd' and sys_up in _PS1_EBOOT_SYSTEMS:
            # PS1 → POPStarter .VCD for OPL on PS2.  Single-disc only
            # (one VCD per disc); checked before the generic CUE/BIN
            # branch for the same reason as EBOOT.
            return await _extract_ps1_vcd(file_path, sys_up, entry)
        elif fmt == 'psio' and sys_up in _PS1_EBOOT_SYSTEMS:
            return await _extract_ps1_psio(sys_up, entry)
        elif fmt == 'rvz' or (fmt == 'iso' and file_path.suffix.lower() == '.rvz'):
            return await _extract_rvz(file_path, file_path.stem)
        elif fmt == 'iso' and sys_up in _PS2_SYSTEMS:
            # PS2 DVD path — chdman ``extractdvd`` produces a raw ISO.
            return await _extract_ps2_iso(file_path, file_path.stem)
        elif fmt in ('iso', 'cso'):
            return await _extract_psp(file_path, sys_up, file_path.stem, fmt)
        else:
            # 'cue', 'gdi', or legacy 'true'
            return await _extract_cd(file_path, sys_up)

    file_size = file_path.stat().st_size
    content_type = _content_type(file_path.name)

    if range_header:
        return _serve_range(file_path, file_size, content_type, range_header)
    return _serve_full(file_path, file_size, content_type)


# ── Nintendo DS: the .nds out of a single-ROM zip ───────────────────────────

def _attachment_header(name: str) -> str:
    """Content-Disposition for ``name``; header values must be latin-1."""
    ascii_name = name.encode('ascii', 'replace').decode('ascii').replace('"', "'")
    if ascii_name == name:
        return f'attachment; filename="{name}"'
    from urllib.parse import quote
    return (f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(name)}")


def _serve_nds_rom(file_path: Path, range_header: Optional[str],
                   head_only: bool = False) -> Response:
    """Serve a playable .nds for ``?extract=nds``.

    A loose .nds/.dsi goes out as-is (Range included).  A zip must hold
    exactly one DS ROM, which is inflated while it streams, so the server
    never writes a temp copy and the client gets the exact ROM size up
    front.  No Range on that path: a deflated offset can't be seeked to.
    """
    suffix = file_path.suffix.lower()
    if suffix in _NDS_ROM_EXTENSIONS:
        file_size = file_path.stat().st_size
        if range_header:
            return _serve_range(file_path, file_size,
                                'application/octet-stream', range_header)
        return _serve_full(file_path, file_size, 'application/octet-stream')
    if suffix != '.zip':
        return Response(
            status_code=415,
            content=f"Can't extract a DS ROM from a {suffix or 'extensionless'} "
                    "file; only .zip is supported",
        )

    try:
        zf = zipfile.ZipFile(file_path)
    except (OSError, zipfile.BadZipFile):
        return Response(status_code=422, content="ZIP archive unreadable")
    members = [
        info for info in zf.infolist()
        if not info.is_dir()
        and Path(info.filename).suffix.lower() in _NDS_ROM_EXTENSIONS
        and not Path(info.filename).name.startswith('._')
    ]
    if len(members) != 1:
        zf.close()
        return Response(
            status_code=422,
            content=f"ZIP archive must contain exactly one .nds ROM "
                    f"(found {len(members)})",
        )
    info = members[0]
    headers = {
        'Content-Length': str(info.file_size),
        'Content-Disposition': _attachment_header(Path(info.filename).name),
    }
    if head_only:
        zf.close()
        return Response(status_code=200, headers=headers,
                        media_type='application/octet-stream')
    try:
        # Opened here so an encrypted member or an unsupported compression
        # method is a clean error instead of a truncated 200.
        fh = zf.open(info)
    except (NotImplementedError, RuntimeError, zipfile.BadZipFile) as exc:
        zf.close()
        return Response(status_code=422,
                        content=f"Can't extract {info.filename}: {exc}")

    def _iter():
        try:
            while True:
                buf = fh.read(_STREAM_CHUNK)
                if not buf:
                    break
                yield buf
        finally:
            fh.close()
            zf.close()

    return StreamingResponse(_iter(), media_type='application/octet-stream',
                             headers=headers)


# ── Extract helpers — common cleanup + streaming ────────────────────────────
#
# All extract endpoints used to call `output.read_bytes()` and return the
# whole result as `Response(content=bytes)`. For a 4GB Wii ISO that means
# 4GB of Python heap allocation on a Raspberry Pi — guaranteed OOM.
#
# The new pattern:
#   1. Create a tempdir *manually* (not a context manager) so it survives
#      past the request handler.
#   2. Run the conversion blocking in an executor as before.
#   3. Return FileResponse(path=...) so Starlette streams from disk.
#   4. Attach a BackgroundTask that wipes the tempdir after the response
#      body has been fully sent.
#
# This keeps RAM bounded to ~1 MB per request regardless of output size,
# and lets nginx pass bytes through as fast as the client can consume them.

def _cleanup_dir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _stream_file_response(
    file_path: Path,
    media_type: str,
    cleanup_dir: str | None = None,
    download_name: str | None = None,
) -> FileResponse:
    """Return a streaming FileResponse, with optional tempdir cleanup.

    ``download_name`` overrides the filename advertised via Content-Disposition.
    Cached conversion outputs live on disk as ``<stem>_<sha-prefix>.<ext>`` so
    multiple variants can coexist, but that cache-key suffix should never leak
    to clients — pass the human-readable filename here when serving a cached
    artifact.
    """
    name = download_name or file_path.name
    background = BackgroundTask(_cleanup_dir, cleanup_dir) if cleanup_dir else None
    return FileResponse(
        path=file_path,
        media_type=media_type,
        filename=name,
        headers={'Content-Disposition': f'attachment; filename="{name}"'},
        background=background,
    )


# ── GameCube / Wii RVZ → ISO ─────────────────────────────────────────────────

async def _extract_rvz(rvz_path: Path, stem: str) -> Response:
    """Convert a Dolphin RVZ compressed disc image to a plain ISO."""
    if rvz_path.suffix.lower() != '.rvz':
        return Response(status_code=400, content="Only RVZ files can be converted with this endpoint")

    dolphin_tool = (
        shutil.which('DolphinTool')
        or shutil.which('dolphin-tool')
        or (Path('/usr/games/dolphin-tool').is_file() and '/usr/games/dolphin-tool')
    )
    if not dolphin_tool:
        return Response(
            status_code=503,
            content=(
                "DolphinTool not found. Install Dolphin emulator and ensure DolphinTool "
                "is on PATH (Linux: dolphin-tool, Windows: DolphinTool.exe)."
            ),
        )

    # Cache fast-path
    cached = _lookup_cached_output(rvz_path, 'rvz', '.iso')
    if cached is not None:
        return _stream_file_response(cached, 'application/x-iso9660-image')

    tmpdir = tempfile.mkdtemp(prefix='rvz_extract_', dir=_conversion_tmp_dir())
    iso_path = Path(tmpdir) / (stem + '.iso')

    def _run() -> None:
        r = subprocess.run(
            [dolphin_tool, 'convert', '-f', 'iso', '-i', str(rvz_path), '-o', str(iso_path)],
            capture_output=True, text=True, timeout=600,
        )
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or r.stdout.strip() or 'DolphinTool failed')

    try:
        await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>10 min)")

    if not iso_path.is_file():
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content="Conversion completed but produced no ISO")

    cached_path = _save_to_cache(iso_path, rvz_path, 'rvz', '.iso')
    return _stream_file_response(cached_path, 'application/x-iso9660-image', cleanup_dir=tmpdir)


# ── Wii RVZ/ISO → split WBFS (FAT32-friendly USB-loader layout) ─────────────
#
# Wii discs are up to 8.5 GB, so a single file cannot live on FAT32.  USB
# Loader GX / WiiFlow read wit's split WBFS layout instead:
#
#   <wbfs>/<Name> [ID6]/<ID6>.wbfs      first 4 GiB-32 KiB chunk
#   <wbfs>/<Name> [ID6]/<ID6>.wbf1      next chunk, and so on
#
# The parts are cached as a directory and served individually with Range
# support, so an interrupted 8 GB transfer resumes at the byte — which a
# streaming ZIP could never do.

_WBFS_PART_RE = re.compile(r'^[A-Z0-9]{6}\.wbf[s0-9]$')
_WBFS_CONVERT_TIMEOUT = 1800   # RVZ→ISO→split for a dual-layer Wii disc


def _wit_binary() -> str | None:
    return shutil.which('wit') or shutil.which('wit.exe')


def _ensure_iso_for_wbfs(source_path: Path) -> tuple[Path | None, str | None, str | None]:
    """Return (iso_path, tmpdir_to_cleanup, error).

    An .iso source is used in place.  An .rvz source is decompressed with
    DolphinTool, reusing (and populating) the same 'rvz'→'.iso' cache entry
    the plain ``?extract=rvz`` download uses, so asking for WBFS after an ISO
    download — or the other way round — costs one conversion, not two.
    """
    suffix = source_path.suffix.lower()
    if suffix == '.iso':
        return source_path, None, None
    if suffix != '.rvz':
        return None, None, f"Cannot build WBFS from {suffix or 'this file'}; need .rvz or .iso"

    cached = _lookup_cached_output(source_path, 'rvz', '.iso')
    if cached is not None:
        return cached, None, None

    dolphin_tool = (
        shutil.which('DolphinTool')
        or shutil.which('dolphin-tool')
        or (Path('/usr/games/dolphin-tool').is_file() and '/usr/games/dolphin-tool')
    )
    if not dolphin_tool:
        return None, None, (
            "DolphinTool not found. Install Dolphin emulator and ensure DolphinTool "
            "is on PATH (Linux: dolphin-tool, Windows: DolphinTool.exe)."
        )

    tmpdir = tempfile.mkdtemp(prefix='wbfs_iso_', dir=_conversion_tmp_dir())
    iso_path = Path(tmpdir) / (source_path.stem + '.iso')
    r = subprocess.run(
        [dolphin_tool, 'convert', '-f', 'iso', '-i', str(source_path), '-o', str(iso_path)],
        capture_output=True, text=True, timeout=_WBFS_CONVERT_TIMEOUT,
    )
    if r.returncode != 0 or not iso_path.is_file():
        _cleanup_dir(tmpdir)
        return None, None, (r.stderr.strip() or r.stdout.strip() or 'DolphinTool failed')

    # Park it in the shared rvz→iso cache; on success the returned path is
    # the cached one and the tmpdir is no longer needed.
    cached_path = _save_to_cache(iso_path, source_path, 'rvz', '.iso')
    if cached_path != iso_path:
        _cleanup_dir(tmpdir)
        return cached_path, None, None
    return iso_path, tmpdir, None


def _wit_id6(wit: str, iso_path: Path) -> str | None:
    try:
        r = subprocess.run([wit, 'id6', str(iso_path)],
                           capture_output=True, text=True, timeout=120)
    except subprocess.SubprocessError:
        return None
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        candidate = line.strip().upper()
        if len(candidate) == 6 and candidate.isalnum():
            return candidate
    return None


def _build_wbfs_dir(source_path: Path, display_name: str) -> tuple[Path | None, str | None]:
    """Convert ``source_path`` into a cached directory of split WBFS parts.

    Returns (cache_dir, error).  Blocking — call from an executor.
    """
    existing = _lookup_cached_dir(source_path, 'wbfs')
    if existing is not None:
        return existing, None

    wit = _wit_binary()
    if not wit:
        return None, (
            "wit (Wiimms ISO Tools) not found. Install it and ensure 'wit' is on "
            "PATH (Debian/Ubuntu: the wit package or wiimms-iso-tools release)."
        )

    iso_path, iso_tmpdir, err = _ensure_iso_for_wbfs(source_path)
    if err:
        return None, err

    tmpdir = tempfile.mkdtemp(prefix='wbfs_split_', dir=_conversion_tmp_dir())
    try:
        game_id = _wit_id6(wit, iso_path) or 'RXXX01'
        out_path = Path(tmpdir) / f"{game_id}.wbfs"
        r = subprocess.run(
            [wit, 'copy', '--wbfs', '--split', '--split-size=4g-32k',
             str(iso_path), str(out_path)],
            capture_output=True, text=True, timeout=_WBFS_CONVERT_TIMEOUT,
        )
        if r.returncode != 0:
            return None, (r.stderr.strip() or r.stdout.strip() or 'wit copy failed')

        parts = sorted(p for p in Path(tmpdir).iterdir()
                       if _WBFS_PART_RE.match(p.name))
        if not parts:
            return None, "wit produced no .wbfs output"

        manifest = {
            "game_id": game_id,
            "name": display_name,
            "files": [{"name": p.name, "size": p.stat().st_size} for p in parts],
        }
        (Path(tmpdir) / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8")

        cached = _save_dir_to_cache(Path(tmpdir), source_path, 'wbfs')
        if cached != Path(tmpdir):
            tmpdir = None   # ownership moved into the cache
        return cached, None
    finally:
        if tmpdir:
            # Only reached when caching is disabled or the move failed; in
            # both cases the caller keeps using the temp directory, so leave
            # it in place and let the OS temp sweep handle it.
            pass
        if iso_tmpdir:
            _cleanup_dir(iso_tmpdir)


# ── Nintendo 3DS cart image → CIA / CCI variants ────────────────────────────

async def _extract_3ds(source_path: Path, system: str, fmt: str) -> Response:
    """Convert a 3DS cart image (optionally wrapped in ZIP) to another format."""
    if system not in _3DS_SYSTEMS:
        return Response(
            status_code=400,
            content=f"{fmt} extraction is only supported for Nintendo 3DS ROMs (got {system})",
        )

    spec = _3DS_EXTRACT_SPECS.get(fmt)
    if spec is None:
        return Response(status_code=400, content=f"Unsupported 3DS extract format: {fmt}")

    # Cache fast-path: an identical conversion completed before for this
    # exact source ROM (matched on path + mtime + size + format) — stream
    # the cached output directly without re-running the slow converter.
    # Zip wrappers (Foo.3ds.zip) leave a trailing cart suffix on
    # ``source_path.stem``; strip it so the advertised filename matches what
    # the user uploaded rather than the intermediate cart extension.
    base_stem = source_path.stem
    inner_suffix = Path(base_stem).suffix.lower()
    if inner_suffix in _3DS_CART_EXTENSIONS:
        base_stem = Path(base_stem).stem
    download_name = f"{base_stem}{spec['output_ext']}"
    cached = _lookup_cached_output(source_path, fmt, spec['output_ext'])
    if cached is not None:
        return _stream_file_response(
            cached, 'application/x-3ds-rom', download_name=download_name
        )

    # Already-decrypted source + decrypted-CCI request = nothing to convert.
    # A raw .3ds whose NCCH headers already say NoCrypto IS a decrypted .cci,
    # so stream it straight through under the .cci name instead of paying for
    # a ninfs mount and a multi-GB copy.  (ZIP sources still need extracting,
    # so they take the ``_run`` path below.)
    source_info = None
    if source_path.suffix.lower() in _3DS_CART_EXTENSIONS:
        source_info = ctr_rom.probe(source_path)
        if fmt == 'decrypted_cci' and source_info.decrypted and source_info.flags_marked:
            return _stream_file_response(
                source_path, 'application/x-3ds-rom', download_name=download_name
            )

    # A decrypted source only needs a flag fix-up for CCI output, which is a
    # plain copy — don't demand a configured converter for it.
    converter_optional = (
        fmt == 'decrypted_cci' and source_info is not None and source_info.decrypted
    )

    command_template = getattr(settings, spec['setting'])
    if not command_template and not converter_optional:
        return Response(
            status_code=503,
            content=(
                f"3DS {spec['label']} conversion is not configured on the server.\n"
                f"\n"
                f"To enable this conversion, set {spec['env']} to a command template that "
                f"reads {{input}} (a .3ds / .cci cart image) and writes the output to {{output}} "
                f"(a {spec['output_ext']} file).\n"
                f"\n"
                f"On Raspberry Pi / Linux, run the bundled installer from the repo root to set up "
                f"the full 3DS conversion toolchain (CIA, decrypted CCI):\n"
                f"    ./install-3ds-rom-tools-rpi.sh\n"
                f"It prints the exact SYNC_ROM_3DS_* lines to paste into your server/.env file."
            ),
        )

    tmpdir = tempfile.mkdtemp(prefix='3ds_extract_', dir=_conversion_tmp_dir())

    def _run() -> Path:
        tmp = Path(tmpdir)
        input_path, stem = _materialize_3ds_source(source_path, tmp)
        # Preserve the original ROM stem verbatim — only the extension changes.
        output_name = f"{stem}{spec['output_ext']}"
        output_path = tmp / output_name

        # Every 3DS tool decides whether to decrypt from the NCCH crypto flags.
        # Dumps that were decrypted without patching those flags make ninfs and
        # 3dsconv "decrypt" plaintext into garbage — pyctr raises BadOffsetError,
        # 3dsconv silently emits no CIA.  Detect that up front.
        info = source_info if input_path == source_path else ctr_rom.probe(input_path)
        converter_input = input_path

        if info.decrypted:
            if fmt == 'decrypted_cci':
                # Nothing to decrypt: copy through, correcting the flags so
                # emulators don't try to decrypt plaintext either.
                ctr_rom.write_decrypted_copy(input_path, output_path, info)
                return output_path
            if info.needs_flag_patch:
                # Hand the converter a flag-corrected copy so it skips its
                # (destructive) decryption pass.
                converter_input = tmp / f"{stem}.dec{input_path.suffix or '.3ds'}"
                ctr_rom.write_decrypted_copy(input_path, converter_input, info)

        cmd = _expand_command_template(
            command_template,
            input=str(converter_input),
            output=str(output_path),
            output_dir=str(tmp),
            stem=stem,
        )
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=1800,
        )
        if result.returncode != 0:
            raise RuntimeError(
                (result.stderr.strip() or result.stdout.strip() or '3DS conversion failed')
                + f" [source: {info.describe()}]"
            )

        final_path = output_path if output_path.is_file() else _find_single_output(tmp, spec['output_ext'])
        if final_path is None or not final_path.is_file():
            raise RuntimeError(
                f"converter completed but did not produce a {spec['output_ext']} file; "
                f"source: {info.describe()}"
                f"{_format_converter_log(result)}"
            )
        return final_path

    try:
        final_path = await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>30 min)")
    except zipfile.BadZipFile:
        _cleanup_dir(tmpdir)
        return Response(status_code=400, content="Invalid ZIP archive")
    except ValueError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=400, content=str(exc))

    # Promote the converted output into the persistent cache so the next
    # request for this exact source+format gets the instant fast-path.
    # On the same filesystem, ``shutil.move`` is just a rename — zero
    # extra I/O cost on top of the conversion we already did.
    cached_path = _save_to_cache(final_path, source_path, fmt, spec['output_ext'])
    return _stream_file_response(
        cached_path,
        'application/x-3ds-rom',
        cleanup_dir=tmpdir,
        download_name=download_name,
    )


# ── Xbox CCI / ISO conversion ────────────────────────────────────────────────

async def _extract_xbox(
    source_path: Path,
    system: str,
    fmt: str,
    display_stem: str | None = None,
) -> Response:
    """Return an Xbox disc image in the requested CCI or ISO form.

    ``fmt`` is one of:
      * ``'iso'`` — direct stream for .iso input, or CCI → ISO conversion.
      * ``'cci'`` — direct ZIP for .cci input, or ISO → CCI conversion
                    followed by a ZIP wrapper.
      * ``'folder'`` — CCI/ISO → extracted game folder ZIP.

    Conversions shell out to configurable command templates.  XGDTool is the
    intended backend, but the route only depends on the template producing the
    requested output file somewhere under ``{output_dir}``.
    """
    if system not in _XBOX_SYSTEMS:
        return Response(
            status_code=400,
            content=f"{fmt} extraction is only supported for Xbox / Xbox 360 ROMs (got {system})",
        )

    spec = _XBOX_EXTRACT_SPECS.get(fmt)
    if spec is None:
        return Response(status_code=400, content=f"Unsupported Xbox extract format: {fmt}")

    if source_path.suffix.lower() not in _XBOX_DISC_EXTENSIONS:
        return Response(
            status_code=400,
            content=(
                f"Xbox extract expects a {sorted(_XBOX_DISC_EXTENSIONS)} input; "
                f"got {source_path.suffix}"
            ),
        )

    source_ext = source_path.suffix.lower()
    stem = display_stem or source_path.stem

    if fmt == 'iso' and source_ext == '.iso':
        return _stream_file_response(source_path, spec['mime'])

    if fmt == 'cci' and source_ext == '.cci':
        return await _serve_single_file_zip(
            source_path,
            zip_stem=stem,
            arcname=f"{stem}.cci",
            cache_source=source_path,
            cache_fmt='xbox_cci_direct',
        )

    if fmt == 'iso' and source_ext != '.cci':
        return Response(status_code=400, content="Xbox ISO output expects a .cci or .iso source")
    if fmt == 'cci' and source_ext != '.iso':
        return Response(status_code=400, content="Xbox CCI output expects a .iso or .cci source")

    download_name = f"{stem}{spec['output_ext']}"
    cached = _lookup_cached_output(source_path, f'xbox_{fmt}', spec['output_ext'])
    if cached is not None:
        return _stream_file_response(cached, spec['mime'], download_name=download_name)

    command_template = getattr(settings, spec['setting'])
    if not command_template:
        return Response(
            status_code=503,
            content=(
                f"Xbox {spec['label']} conversion is not configured on the server.\n"
                f"\n"
                f"To enable this conversion, set {spec['env']} to a command template that "
                f"reads {{input}}. For CCI/ISO outputs it should write the requested "
                f"file under {{output_dir}}; for folder output it should extract files "
                f"into {{output_dir}}. ``{{stem}}`` is the input filename without "
                f"extension.\n"
                f"\n"
                f"XGDTool CLI supports --xiso, --cci, and --extract; point this "
                f"template at your XGDTool executable with --offline."
            ),
        )

    tmpdir = tempfile.mkdtemp(prefix='xbox_extract_', dir=_conversion_tmp_dir())

    def _run() -> Path:
        tmp = Path(tmpdir)
        tool_output_ext = spec['tool_output_ext']
        output_dir = tmp
        if fmt == 'folder':
            output_dir = tmp / 'extract'
            output_dir.mkdir()
            output_path = tmp / f"{stem}.zip"
        else:
            output_name = f"{stem}{tool_output_ext}"
            output_path = tmp / output_name

        cmd = _expand_command_template(
            command_template,
            input=str(source_path),
            output=str(output_path),
            output_dir=str(output_dir),
            stem=stem,
        )
        # Xbox 360 disc images can hit ~7 GB; leave generous room for
        # compression/decompression on a slow Pi or USB drive.
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600,
        )
        if result.returncode != 0:
            raise RuntimeError(
                result.stderr.strip() or result.stdout.strip() or 'Xbox conversion failed'
            )

        if fmt == 'folder':
            zip_root = _zip_root_for_extracted_folder(output_dir)
            if zip_root is None:
                raise RuntimeError(
                    f"converter completed but extracted no files; "
                    f"{_describe_converter_outputs(output_dir)}{_format_converter_log(result)}"
                )
            with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
                for out in sorted(p for p in zip_root.rglob('*') if p.is_file()):
                    zf.write(out, arcname=out.relative_to(zip_root).as_posix())
            return output_path

        if fmt == 'cci':
            if output_path.is_file():
                cci_outputs = [output_path]
            else:
                cci_outputs = _find_outputs(tmp, {tool_output_ext})
            if not cci_outputs:
                raise RuntimeError(
                    f"converter completed but did not produce a {tool_output_ext} file; "
                    f"{_describe_converter_outputs(tmp)}{_format_converter_log(result)}"
                )
            zip_path = tmp / f"{stem}.zip"
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
                for out in cci_outputs:
                    arcname = f"{stem}.cci" if len(cci_outputs) == 1 else out.name
                    zf.write(out, arcname=arcname)
            return zip_path

        final_path = (
            output_path
            if output_path.is_file()
            else _find_single_output_any(tmp, {tool_output_ext, '.xiso'})
        )
        if final_path is None or not final_path.is_file():
            raise RuntimeError(
                f"converter completed but did not produce a {tool_output_ext} file; "
                f"{_describe_converter_outputs(tmp)}{_format_converter_log(result)}"
            )
        if final_path.suffix.lower() == '.xiso':
            renamed = tmp / f"{stem}.iso"
            try:
                shutil.move(str(final_path), str(renamed))
                final_path = renamed
            except OSError:
                pass
        return final_path

    try:
        final_path = await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>60 min)")

    cached_path = _save_to_cache(final_path, source_path, f'xbox_{fmt}', spec['output_ext'])
    return _stream_file_response(
        cached_path, spec['mime'], cleanup_dir=tmpdir, download_name=download_name
    )


# ── PS1 → PSP EBOOT.PBP ──────────────────────────────────────────────────────

_PS1_SERIAL_RE = re.compile(
    r'(?:^|[^A-Za-z0-9])'
    r'((?:SLUS|SCUS|SLES|SCES|SLPS|SLPM|SCPS|SCPM|SLPN|'
    r'SCAJ|SLAJ|PAPX|PBPX|SLED|SCED)[-_ ]?\d{3}[._\- ]?\d{2})'
    r'(?=$|[^0-9A-Za-z])',
    re.IGNORECASE,
)


def _extract_ps1_serial_from_filename(name: str) -> str | None:
    """Pull a Sony PS1 disc serial out of a filename like
    ``Crash Bandicoot [SCUS-94900].chd`` → ``SCUS-94900``.

    Mirrors the desktop client's ``extract_ps_serial`` regex but limited
    to the PS1-only prefixes — the goal is to feed popstation_md a
    ``main_gamecode`` argument it accepts.
    """
    stem = Path(name).stem
    m = _PS1_SERIAL_RE.search(stem)
    if not m:
        return None
    raw = m.group(1).upper().replace('_', '-').replace(' ', '-').replace('.', '-')
    # Normalise to PREFIX-12345 (5 contiguous digits, dash separator).
    parts = re.findall(r'[A-Z]+|\d+', raw)
    letters = ''.join(p for p in parts if p.isalpha())
    digits = ''.join(p for p in parts if p.isdigit())
    if len(letters) >= 4 and len(digits) >= 5:
        return f"{letters[:4]}-{digits[:5]}"
    return None


def _ps1_clean_title(name: str) -> str:
    """Strip parentheticals + bracketed serials so the EBOOT title field
    reads naturally on the PSP XMB.
    """
    stem = Path(name).stem
    cleaned = re.sub(r'\s*[\[\(][^\]\)]*[\]\)]', '', stem)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned or stem


# ``Foo (Disc 2) [ENG].chd`` → 2.  Falls back to 1 for files without a
# disc tag (single-disc games or non-standard naming).
_PS1_DISC_NUM_RE = re.compile(
    r'\s*[\(\[]\s*Dis[ck]\s*(\d+)\s*(?:of\s+\d+)?\s*[\)\]]',
    re.IGNORECASE,
)

_PS1_ROM_EXTS = frozenset({
    '.chd', '.cue', '.bin', '.iso', '.img', '.mdf', '.ccd', '.sub',
    '.zip', '.7z', '.rar', '.pbp', '.vcd', '.cu2',
})


def _ps1_disc_number(filename: str) -> int:
    m = _PS1_DISC_NUM_RE.search(filename or '')
    return int(m.group(1)) if m else 1


def _ps1_has_disc_tag(filename: str) -> bool:
    """True only when the filename carries an explicit ``(Disc N)`` tag.

    Same-serial single-disc revisions (e.g. ``Alundra (USA)`` and
    ``Alundra (USA) (Rev 1)``) must NOT be treated as a multi-disc set —
    only files that actually name a disc number do.
    """
    return bool(_PS1_DISC_NUM_RE.search(filename or ''))


def _ps1_disc_variant_key(filename: str) -> str:
    """Release-variant key for grouping sibling discs of one PS1 edition.

    Drops the recognised ROM extension and ``(Disc N)`` tag while keeping
    region, revision, hack and translation tags (e.g. ``[Restored]``,
    ``(Rev 1)``, ``[T-En ...]``) so two multi-disc editions that share a PS1
    serial stay separate sets instead of merging into one oversized group.
    """
    text = str(filename or '').strip()
    suffix = Path(text).suffix
    if suffix.lower() in _PS1_ROM_EXTS:
        stem, ext = text[: -len(suffix)], suffix.lower()
    else:
        stem, ext = text, ''
    cleaned = _PS1_DISC_NUM_RE.sub('', stem)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return f'{cleaned.casefold()}|{ext}'


def _ps1_normalize_gamecode(value: str | None) -> str:
    """Strip non-alphanumerics and uppercase.  pop-fe + popstation expect
    the canonical PS1 product code form (``SCUS94503``, 9 chars, no dash);
    the catalog's ``title_id`` is already in that form, but a fallback
    via ``_extract_ps1_serial_from_filename`` returns the dashed form."""
    if not value:
        return ''
    return re.sub(r'[^A-Za-z0-9]', '', value).upper()


_PS1_GAMECODE_RE = re.compile(r'^[A-Z]{4}\d{5}$')
# Stand-in for ``{gamecode}`` when the disc has no known product code;
# ``_ps1_drop_unknown_gamecode`` removes it from the argv again.
_PS1_GAMECODE_UNKNOWN = '\x00gamecode\x00'


def _ps1_drop_unknown_gamecode(cmd: list[str]) -> list[str]:
    """Remove the game-id option from an expanded converter argv.

    Handles both ``--game_id {gamecode}`` and ``--game_id={gamecode}``.
    A positional ``{gamecode}`` with no option in front of it can't be
    dropped, so it gets the generic ``SLUS00000`` placeholder instead.
    """
    out: list[str] = []
    for part in cmd:
        if part == _PS1_GAMECODE_UNKNOWN:
            if out and out[-1].startswith('-'):
                out.pop()
            else:
                out.append('SLUS00000')
            continue
        if _PS1_GAMECODE_UNKNOWN in part:
            if part.startswith('-'):
                continue
            part = part.replace(_PS1_GAMECODE_UNKNOWN, 'SLUS00000')
        out.append(part)
    return out


def _ps1_disc_siblings(entry) -> list:
    """Return all PS1 catalog entries sharing ``entry.title_id`` (i.e. the
    full multi-disc set), sorted by disc number derived from filename.

    Multi-disc PS1 games end up as N RomEntry rows with the same
    ``title_id`` (the disc serial — same for every disc) but distinct
    ``rom_id`` (disambiguated by stem suffix).  pop-fe needs all discs
    in disc-1-first order to produce a single multi-disc EBOOT.PBP that
    the PSP firmware (POPS) can disc-swap between via the home menu.

    Returns ``[entry]`` for single-disc games or when the catalog isn't
    populated yet (e.g. a request mid-rescan).
    """
    if (entry.system or '').upper() not in _PS1_EBOOT_SYSTEMS:
        return [entry]
    title_id = entry.title_id
    if not title_id:
        return [entry]
    # A multi-disc set requires this entry to carry an explicit (Disc N) tag;
    # otherwise same-serial single-disc revisions would be wrongly merged.
    if not _ps1_has_disc_tag(entry.filename):
        return [entry]
    catalog = rom_scanner.get()
    if catalog is None:
        return [entry]
    variant_key = _ps1_disc_variant_key(entry.filename)
    siblings = [
        e for e in catalog.list_all()
        if (e.system or '').upper() in _PS1_EBOOT_SYSTEMS
        and e.title_id == title_id
        and _ps1_has_disc_tag(e.filename)
        and _ps1_disc_variant_key(e.filename) == variant_key
    ]
    if len(siblings) <= 1 or len({_ps1_disc_number(e.filename) for e in siblings}) < 2:
        return [entry]
    siblings.sort(key=lambda e: (_ps1_disc_number(e.filename), e.filename))
    return siblings


async def _extract_ps1_eboot(source_path: Path, system: str, entry) -> Response:
    """Convert a PS1 disc image (or multi-disc set) to a PSP EBOOT.PBP.

    Used by the PSP client's ROM Catalog so PS1 games convert into a PBP
    installable under ``ms0:/PSP/GAME/<id>/`` and play on real PSP
    hardware.  Output is the raw .pbp — no zip wrapper — so the client
    can stream it straight to the target path without an extra extraction
    step.

    Multi-disc games (Final Fantasy VII, Ace Combat 3, etc.) are
    detected via shared ``title_id`` across catalog entries.  The full
    set of disc files is passed to the converter in disc-1-first order
    in a single invocation, producing one multi-disc PBP that POPS can
    swap discs in.  The cache key is over the entire disc set, so a
    request for any disc hits the same cached PBP.

    Until the operator wires up ``SYNC_ROM_PS1_EBOOT_COMMAND``, the
    route returns 503 with a pop-fe install hint.
    """
    if system not in _PS1_EBOOT_SYSTEMS:
        return Response(
            status_code=400,
            content=(
                "EBOOT extraction is only supported for PS1 ROMs "
                f"(got {system})"
            ),
        )

    spec = _PS1_EBOOT_SPEC

    # Resolve the full multi-disc set (or [entry] for single-disc).
    siblings = _ps1_disc_siblings(entry)
    rom_dir = settings.rom_dir
    if rom_dir is None:
        return Response(status_code=503, content="ROM directory not configured")
    disc_paths = [rom_dir / s.path for s in siblings]
    disc_paths = [p for p in disc_paths if p.is_file()]
    if not disc_paths:
        return Response(status_code=404, content="No disc files found on disk")

    # Cache key spans every disc — disc 1 and disc 2 of the same game
    # map to the same cached PBP.
    cache_key = _conversion_cache_key_multi(disc_paths, 'eboot')
    cached = _lookup_cached_by_key('ps1_eboot', cache_key, spec['output_ext'])
    if cached is not None:
        return _stream_file_response(cached, spec['mime'])

    command_template = getattr(settings, spec['setting'])
    if not command_template:
        return Response(
            status_code=503,
            content=(
                f"PS1 → {spec['label']} conversion is not configured on the server.\n"
                f"\n"
                f"Recommended setup with pop-fe (https://github.com/sahlberg/pop-fe):\n"
                f"  1. git clone https://github.com/sahlberg/pop-fe.git /home/pi/pop-fe\n"
                f"  2. cd /home/pi/pop-fe && git submodule update --init\n"
                f"  3. (cd atracdenc/src && cmake . && make)\n"
                f"  4. pip3 install --user --break-system-packages \\\n"
                f"       pycdlib ecdsa PyPDF2 pycryptodome rarfile opencv-contrib-python\n"
                f"  5. Add to server/.env:\n"
                f"     SYNC_ROM_PS1_EBOOT_CWD=/home/pi/pop-fe\n"
                f"     SYNC_ROM_PS1_EBOOT_COMMAND=[\"python3\",\"/home/pi/pop-fe/pop-fe.py\","
                f"\"--psp-dir\",\"{{output_dir}}\",\"--title\",\"{{title}}\","
                f"\"--game_id\",\"{{gamecode}}\",\"--no-libcrypt\",\"{{inputs}}\"]\n"
                f"\n"
                f"Available placeholders:\n"
                f"  {{inputs}}      — list-valued; expands to N argv entries, one per disc\n"
                f"                    (multi-disc games pass all discs in disc-1-first order)\n"
                f"  {{input}}       — primary disc path only\n"
                f"  {{title}}       — game name (catalog ``name``, falls back to filename)\n"
                f"  {{gamecode}}    — PS1 product code (catalog ``title_id``, e.g. SCUS94503)\n"
                f"  {{output_dir}}  — fresh scratch dir; converter must put EBOOT.PBP under it\n"
                f"  {{stem}}        — primary disc filename without extension\n"
                f"  {{compression}} — fixed at 9 (kept for popstation-flavoured templates)\n"
            ),
        )

    cwd = settings.rom_ps1_eboot_cwd or None
    tmpdir = tempfile.mkdtemp(prefix='ps1_eboot_', dir=_conversion_tmp_dir())

    title = entry.name or _ps1_clean_title(disc_paths[0].name)
    # A hand-tagged serial (``Game [SLUS-00748]``) is identity, not title.
    title = game_names.strip_tagged_psx_serial(title) or title
    # Only a real product code may reach the converter.  A hack or fan
    # edition with no DAT match is catalogued under a slug title_id
    # (``PS1_resident_evil_2_ultimate_edition``); pop-fe indexes its
    # gamelist with whatever --game_id says and dies with a KeyError on
    # anything it doesn't know.  Without --game_id it reads the serial off
    # the disc itself, so an unknown code drops the option entirely.
    gamecode = next(
        (
            code for code in (
                _ps1_normalize_gamecode(entry.title_id),
                _ps1_normalize_gamecode(_extract_ps1_serial_from_filename(disc_paths[0].name)),
            )
            if _PS1_GAMECODE_RE.match(code)
        ),
        '',
    )
    primary = disc_paths[0]

    def _run() -> Path:
        tmp = Path(tmpdir)
        stage = tmp / 'stage'
        stage.mkdir()

        cmd = _expand_command_template(
            command_template,
            inputs=[str(p) for p in disc_paths],
            input=str(primary),
            output=str(stage / 'EBOOT.PBP'),
            output_dir=str(stage),
            stem=primary.stem,
            title=title,
            gamecode=gamecode or _PS1_GAMECODE_UNKNOWN,
            compression='9',
        )
        if not gamecode:
            cmd = _ps1_drop_unknown_gamecode(cmd)
        # pop-fe + ATRAC3 encoding + asset fetching can take 5-15 min
        # per disc on a Pi — give multi-disc runs a full hour.  Run with
        # ``cwd`` set to the configured pop-fe source tree so its
        # relative-path lookups for binmerge / cue2cu2.py / atracdenc
        # resolve correctly; falls back to the per-request scratch dir
        # for self-contained converters that don't care.
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600,
            cwd=cwd or str(tmp),
        )
        if result.returncode != 0:
            raise RuntimeError(
                result.stderr.strip()
                or result.stdout.strip()
                or 'PS1 → EBOOT conversion failed'
            )

        # pop-fe writes ``<psp-dir>/<gameid>/EBOOT.PBP`` (or
        # ``<psp-dir>/PSP/GAME/<gameid>/EBOOT.PBP`` if that subtree
        # already existed in the staging dir).  Other converters may
        # emit it directly into ``output_dir``.  Recover by globbing,
        # picking the largest match (filters out empty stub PBPs).
        candidates = list(stage.rglob('EBOOT.PBP'))
        if not candidates:
            raise RuntimeError(
                "converter completed but did not produce an EBOOT.PBP\n"
                + (result.stdout[-2000:] if result.stdout else '')
            )
        candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
        return candidates[0]

    try:
        final_path = await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>1 hour)")

    cached_path = _save_to_cache_by_key(final_path, 'ps1_eboot', cache_key, spec['output_ext'])
    return _stream_file_response(cached_path, spec['mime'], cleanup_dir=tmpdir)


async def _extract_ps1_vcd(source_path: Path, system: str, entry) -> Response:
    """Convert a single PS1 disc image to a POPStarter .VCD for OPL on PS2.

    OPL's POPStarter launcher plays PS1 games on PS2 hardware via the
    internal POPS emulator, reading one ``.VCD`` per disc from the USB
    ``POPS`` folder.  Unlike PSP EBOOTs there is no multi-disc merge —
    each disc produces its own VCD, so this handler converts just the
    requested ``source_path`` (the desktop client renames it to the OPL
    ``SLUS_012.34.VCD`` convention and routes it to ``POPS/``).

    Output is the raw .VCD — no zip wrapper — so the client can stream it
    straight to the target path.  Until the operator wires up
    ``SYNC_ROM_PS1_VCD_COMMAND`` the route returns 503 with a setup hint.
    """
    if system not in _PS1_EBOOT_SYSTEMS:
        return Response(
            status_code=400,
            content=(
                "VCD extraction is only supported for PS1 ROMs "
                f"(got {system})"
            ),
        )

    spec = _PS1_VCD_SPEC
    rom_dir = settings.rom_dir
    if rom_dir is None:
        return Response(status_code=503, content="ROM directory not configured")
    if not source_path.is_file():
        return Response(status_code=404, content="Disc file not found on disk")

    # Single-disc cache key (one VCD per disc).
    cache_key = _conversion_cache_key_multi([source_path], 'vcd')
    cached = _lookup_cached_by_key('ps1_vcd', cache_key, spec['output_ext'])
    if cached is not None:
        return _stream_file_response(cached, spec['mime'])

    command_template = getattr(settings, spec['setting'])
    if not command_template:
        return Response(
            status_code=503,
            content=(
                f"PS1 → {spec['label']} conversion is not configured on the server.\n"
                f"\n"
                f"OPL (Open PS2 Loader) plays PS1 games via POPStarter, which reads\n"
                f"one .VCD per disc from the USB POPS folder.  Set {spec['env']} to a\n"
                f"command template that reads {{input}} and writes a .VCD under\n"
                f"{{output_dir}}.\n"
                f"\n"
                f"Available placeholders:\n"
                f"  {{input}}      — this disc's image path (.chd / .cue / .bin / .iso)\n"
                f"  {{output}}     — suggested output path (the converter may ignore it)\n"
                f"  {{output_dir}} — fresh scratch dir; converter must put the .VCD under it\n"
                f"  {{stem}}       — disc filename without extension\n"
                f"  {{title}}      — game name (catalog ``name``, falls back to filename)\n"
                f"  {{gamecode}}   — PS1 product code (catalog ``title_id``, e.g. SCUS94503)\n"
                f"\n"
                f"Example (krHACKen popstation-based VCD tool):\n"
                f"  SYNC_ROM_PS1_VCD_COMMAND="
                f"[\"popstation\",\"-p\",\"-c\",\"{{output_dir}}\",\"{{input}}\"]\n"
            ),
        )

    cwd = settings.rom_ps1_vcd_cwd or None
    tmpdir = tempfile.mkdtemp(prefix='ps1_vcd_', dir=_conversion_tmp_dir())

    title = entry.name or _ps1_clean_title(source_path.name)
    gamecode = (
        _ps1_normalize_gamecode(entry.title_id)
        or _ps1_normalize_gamecode(_extract_ps1_serial_from_filename(source_path.name))
        or 'SLUS00000'
    )

    def _run() -> Path:
        tmp = Path(tmpdir)
        stage = tmp / 'stage'
        stage.mkdir()

        cmd = _expand_command_template(
            command_template,
            input=str(source_path),
            output=str(stage / 'game.vcd'),
            output_dir=str(stage),
            stem=source_path.stem,
            title=title,
            gamecode=gamecode,
            inputs=[str(source_path)],
        )
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600,
            cwd=cwd or str(tmp),
        )
        if result.returncode != 0:
            raise RuntimeError(
                result.stderr.strip()
                or result.stdout.strip()
                or 'PS1 → VCD conversion failed'
            )

        candidates = _find_outputs(stage, {spec['output_ext']})
        if not candidates:
            raise RuntimeError(
                "converter completed but did not produce a "
                f"{spec['output_ext']} file"
                + (('\n' + result.stdout[-2000:]) if result.stdout else '')
            )
        # Prefer a single output; otherwise take the largest match.
        candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
        return candidates[0]

    try:
        final_path = await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>1 hour)")

    cached_path = _save_to_cache_by_key(final_path, 'ps1_vcd', cache_key, spec['output_ext'])
    return _stream_file_response(cached_path, spec['mime'], cleanup_dir=tmpdir)


# ── Wii U WUP → decrypted loadiine folder / Cemu .wua ───────────────────────


def _wiiu_bundle_kind(entry) -> str:
    """Classify a Wii U bundle from its file list: ``wup``/``loadiine``/``""``.

    ``wup`` is an encrypted NUS dump (``title.tmd`` present) — installable on
    real hardware, unusable by Cemu until decrypted.  ``loadiine`` is an
    already-decrypted ``code``/``content``/``meta`` tree, which Cemu reads
    directly.
    """
    names = [
        str(f.get('name', '')).lower()
        for f in (getattr(entry, 'bundle_files', None) or [])
        if isinstance(f, dict)
    ]
    if any(name.rsplit('/', 1)[-1] == 'title.tmd' for name in names):
        return 'wup'
    tops = {name.split('/', 1)[0] for name in names if '/' in name}
    if all(d in tops for d in _WIIU_LOADIINE_DIRS):
        return 'loadiine'
    return ''


def _wiiu_available_formats(entry) -> list[str]:
    """Wii U extract formats this server can actually deliver right now.

    A WUP bundle only converts when the operator configured a decrypter, so
    an unconfigured server advertises nothing and clients fall back to the
    raw bundle — which is already what hardware and Cemu both accept.  An
    already-decrypted bundle can always answer ``loadiine`` because that path
    is a plain ZIP of the folder, no external tool involved.
    """
    kind = _wiiu_bundle_kind(entry)
    if not kind:
        return []

    formats: list[str] = []
    for fmt, spec in _WIIU_EXTRACT_SPECS.items():
        if fmt == 'loadiine' and kind == 'loadiine':
            formats.append(fmt)
            continue
        if getattr(settings, spec['setting'], ''):
            formats.append(fmt)
    return formats


def _wiiu_cache_key(bundle_dir: Path, fmt: str) -> str:
    """Cache key over every file in the WUP/loadiine folder.

    Bundles are directories, so the single-file ``_conversion_cache_key``
    (which stats one path) can't be used — replacing one ``.app`` inside the
    folder must invalidate the decrypted output.
    """
    parts: list[str] = []
    for p in sorted(bundle_dir.rglob('*')):
        if not p.is_file():
            continue
        st = p.stat()
        parts.append(f"{p.relative_to(bundle_dir).as_posix()}|{st.st_mtime_ns}|{st.st_size}")
    payload = f"{bundle_dir.absolute()}\n" + '\n'.join(parts) + f"|{fmt}"
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


async def _extract_wiiu(entry, bundle_dir: Path, fmt: str) -> Response:
    """Decrypt a Wii U WUP bundle into a Cemu-usable shape.

    ``loadiine`` yields a ZIP of the decrypted ``code``/``content``/``meta``
    tree; ``wua`` yields a single Cemu archive.  A bundle that is *already*
    decrypted short-circuits the ``loadiine`` request to a plain bundle ZIP —
    no converter needed, and no reason to require one to be configured.
    """
    spec = _WIIU_EXTRACT_SPECS[fmt]
    kind = _wiiu_bundle_kind(entry)

    if fmt == 'loadiine' and kind == 'loadiine':
        return await _serve_bundle_zip(entry, bundle_dir)

    download_name = f"{_safe_archive_stem(entry.name)}{spec['output_ext']}"

    cache_key = _wiiu_cache_key(bundle_dir, fmt)
    cached = _lookup_cached_by_key('wiiu', cache_key, spec['output_ext'])
    if cached is not None:
        return _stream_file_response(
            cached, spec['mime'], download_name=download_name
        )

    command_template = getattr(settings, spec['setting'])
    if not command_template:
        return Response(
            status_code=503,
            content=(
                f"Wii U → {spec['label']} conversion is not configured on the server.\n"
                f"\n"
                f"You probably do not need this.  A WUP/NUS dump ships its own\n"
                f"ticket, so real hardware and Cemu 2.x both decrypt it themselves\n"
                f"— downloading this ROM with no ?extract= gives a working title.\n"
                f"\n"
                f"Set {spec['env']} only if you specifically want a decrypted tree\n"
                f"on disk.  It must read {{input}} and write under {{output_dir}}.\n"
                f"\n"
                f"Available placeholders:\n"
                f"  {{input}}      — the WUP bundle DIRECTORY (not a file)\n"
                f"  {{output_dir}} — fresh scratch dir; put the result under it\n"
                f"  {{output}}     — suggested output path (.wua only)\n"
                f"  {{stem}}       — bundle folder name\n"
                f"  {{title}}      — game name\n"
                f"  {{title_id}}   — 16-hex Wii U title id\n"
                f"\n"
                f"CDecrypt is the intended tool (check your build's usage line\n"
                f"for argument order):\n"
                f"  SYNC_ROM_WIIU_LOADIINE_COMMAND="
                f"[\"cdecrypt\",\"{{input}}\",\"{{output_dir}}\"]\n"
                f"\n"
                f"Forks that read the Wii U common key from a keys.txt need\n"
                f"SYNC_ROM_WIIU_CWD pointed at the folder holding it.  GameSync\n"
                f"does not ship that key and cannot redistribute it.\n"
            ),
        )

    cwd = settings.rom_wiiu_cwd or None
    tmpdir = tempfile.mkdtemp(prefix='wiiu_', dir=_conversion_tmp_dir())

    def _run() -> Path:
        tmp = Path(tmpdir)
        stage = tmp / 'stage'
        stage.mkdir()

        cmd = _expand_command_template(
            command_template,
            input=str(bundle_dir),
            output=str(stage / f"{bundle_dir.name}{spec['output_ext']}"),
            output_dir=str(stage),
            stem=bundle_dir.name,
            title=entry.name or bundle_dir.name,
            title_id=entry.title_id or '',
        )
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=7200,
            cwd=cwd or str(tmp),
        )
        if result.returncode != 0:
            raise RuntimeError(
                result.stderr.strip()
                or result.stdout.strip()
                or 'Wii U decryption failed'
            )

        if fmt == 'wua':
            candidates = _find_outputs(stage, {'.wua'})
            if not candidates:
                raise RuntimeError(
                    "converter completed but did not produce a .wua file"
                    + (('\n' + result.stdout[-2000:]) if result.stdout else '')
                )
            candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
            return candidates[0]

        # loadiine — the converter drops code/content/meta somewhere under
        # the scratch dir.  Zip from whichever directory actually holds
        # them, so a tool that nests its output one level deep still works.
        root = _wiiu_find_loadiine_root(stage)
        if root is None:
            raise RuntimeError(
                "converter completed but produced no code/content/meta tree"
                + (('\n' + result.stdout[-2000:]) if result.stdout else '')
            )
        zip_path = tmp / f'{bundle_dir.name}.zip'
        # Decrypted Wii U content is mostly already-compressed asset
        # archives, so ZIP_STORED keeps CPU off the (often Pi-class) server.
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
            for p in sorted(root.rglob('*')):
                if p.is_file():
                    zf.write(p, arcname=p.relative_to(root).as_posix())
        return zip_path

    try:
        final_path = await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>2 hours)")

    cached_path = _save_to_cache_by_key(
        final_path, 'wiiu', cache_key, spec['output_ext']
    )
    return _stream_file_response(
        cached_path, spec['mime'],
        cleanup_dir=tmpdir, download_name=download_name,
    )


def _wiiu_find_loadiine_root(stage: Path) -> Path | None:
    """Find the directory holding ``code``/``content``/``meta`` under ``stage``.

    CDecrypt writes them straight into the output dir, but wrappers often add
    a per-title subfolder — search a couple of levels rather than insisting on
    one layout.
    """
    candidates = [stage] + [p for p in stage.rglob('*') if p.is_dir()]
    for candidate in candidates:
        children = {c.name.lower() for c in candidate.iterdir() if c.is_dir()}
        if all(d in children for d in _WIIU_LOADIINE_DIRS):
            return candidate
    return None


# ── PS1 CHD / CUE → PSIO BIN/CU2 ZIP ────────────────────────────────────────

_CUE_SECTOR_SIZE_BY_MODE = {
    'AUDIO': 2352,
    'CDG': 2448,
    'MODE1/2048': 2048,
    'MODE1/2352': 2352,
    'MODE2/2336': 2336,
    'MODE2/2352': 2352,
    'CDI/2336': 2336,
    'CDI/2352': 2352,
}


def _psio_cache_key(sources: list[Path]) -> str:
    """Cache PSIO output by all source files in all selected discs."""
    parts: list[str] = []
    for source in sources:
        if source.is_dir():
            files = sorted(p for p in source.rglob('*') if p.is_file())
        else:
            files = [source]
        for p in files:
            st = p.stat()
            parts.append(f"{p.absolute()}|{st.st_mtime_ns}|{st.st_size}")
    payload = '\n'.join(parts) + '|psio-cu2r2'   # cu2r2: Cue2cu2-format sheets (zips cached before had a broken .cu2)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def _cue_time_to_frames(value: str) -> int:
    parts = value.strip().split(':')
    if len(parts) != 3:
        raise ValueError(f"Invalid CUE timestamp: {value}")
    minutes, seconds, frames = (int(p) for p in parts)
    if seconds < 0 or seconds >= 60 or frames < 0 or frames >= 75:
        raise ValueError(f"Invalid CUE timestamp: {value}")
    return (minutes * 60 + seconds) * 75 + frames


def _frames_to_cu2_time(frames: int) -> str:
    frames = max(0, int(frames))
    minutes, rem = divmod(frames, 60 * 75)
    seconds, frame = divmod(rem, 75)
    return f"{minutes:02d}:{seconds:02d}:{frame:02d}"


def _cue_line_tokens(line: str) -> list[str]:
    try:
        return shlex.split(line, posix=True)
    except ValueError as exc:
        raise ValueError(f"Invalid CUE line: {line.strip()}") from exc


def _resolve_cue_file_ref(cue_path: Path, ref: str) -> Path:
    root = cue_path.parent.resolve()
    resolved = (cue_path.parent / ref).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"CUE file reference escapes disc folder: {ref}") from exc
    if not resolved.is_file():
        raise ValueError(f"CUE references missing file: {ref}")
    return resolved


def _parse_cue_for_psio(cue_path: Path) -> tuple[list[dict], list[Path]]:
    """Parse enough CUE metadata to emit PSIO CU2 lines.

    PSIO's CU2 format expects offsets into a monolithic disc image.  chdman
    ``extractcd`` produces that shape, and raw CUE/BIN folders often do too.
    Multi-file CUEs are rejected so we do not emit subtly wrong offsets.
    """
    files: list[str] = []
    tracks: list[dict] = []
    current_file: str | None = None
    current_track: dict | None = None

    for raw in cue_path.read_text(encoding='utf-8-sig', errors='replace').splitlines():
        line = raw.strip()
        if not line:
            continue
        tokens = _cue_line_tokens(line)
        if not tokens:
            continue
        command = tokens[0].upper()
        if command == 'FILE':
            if len(tokens) < 2:
                raise ValueError(f"Invalid FILE line in {cue_path.name}")
            current_file = tokens[1]
            if current_file not in files:
                files.append(current_file)
        elif command == 'TRACK':
            if len(tokens) < 3:
                raise ValueError(f"Invalid TRACK line in {cue_path.name}")
            try:
                track_no = int(tokens[1])
            except ValueError as exc:
                raise ValueError(f"Invalid TRACK number in {cue_path.name}") from exc
            current_track = {
                'number': track_no,
                'mode': tokens[2].upper(),
                'file': current_file,
                'indexes': [],
            }
            tracks.append(current_track)
        elif command == 'PREGAP':
            if current_track is None or len(tokens) < 2:
                raise ValueError(f"PREGAP appears before TRACK in {cue_path.name}")
            current_track['pregap'] = _cue_time_to_frames(tokens[1])
        elif command == 'INDEX':
            if current_track is None or len(tokens) < 3:
                raise ValueError(f"INDEX appears before TRACK in {cue_path.name}")
            try:
                index_no = int(tokens[1])
            except ValueError as exc:
                raise ValueError(f"Invalid INDEX number in {cue_path.name}") from exc
            current_track['indexes'].append(
                {'number': index_no, 'frame': _cue_time_to_frames(tokens[2])}
            )

    if not tracks:
        raise ValueError(f"No tracks found in {cue_path.name}")
    if not files:
        raise ValueError(f"No FILE entry found in {cue_path.name}")
    if len(files) != 1:
        raise ValueError(
            "PSIO CU2 conversion requires a monolithic CUE/BIN image; "
            f"{cue_path.name} references {len(files)} files"
        )

    resolved = [_resolve_cue_file_ref(cue_path, files[0])]
    return tracks, resolved


def _cu2_time_alt(frames: int) -> str:
    """Timecode in the notation PSIO's Systems Console writes for track positions:
    a position on a whole second is written as MM:SS-1:75 instead of MM:SS:00."""
    frames = max(0, int(frames))
    if frames == 0 or frames % 75:
        return _frames_to_cu2_time(frames)
    seconds = frames // 75 - 1
    return f"{seconds // 60:02d}:{seconds % 60:02d}:75"


def _cue_to_cu2_text(cue_path: Path) -> tuple[str, list[Path]]:
    """CU2 sheet for PSIO, byte for byte what Cue2cu2 writes by default (format
    revision 2, compatibility mode = what PSIO's Systems Console produces):

        ntracks N
        size      <image length>
        data1     00:02:00
        pregapNN  <INDEX 00 + 2 s>         one pair per track 2..N
        trackNN   <INDEX 01 + 2 s>
        (blank line)
        trk end   <image length + 2 s>     no line break after it

    CRLF line endings; pregap/track/end positions use the MM:SS-1:75 notation.
    A track whose pregap is a PREGAP command (not stored in the image) gets a
    zero-length pregap, as Cue2cu2 does.
    """
    tracks, refs = _parse_cue_for_psio(cue_path)
    size_bytes = refs[0].stat().st_size
    if size_bytes % 2352:
        raise ValueError(
            f"{refs[0].name} is not a MODE2/2352 image ({size_bytes} bytes); PSIO needs raw 2352-byte sectors"
        )
    total = size_bytes // 2352

    lines = [
        f"ntracks {len(tracks)}",
        f"size      {_frames_to_cu2_time(total)}",
        "data1     00:02:00",
    ]
    for track in sorted(tracks, key=lambda t: int(t['number']))[1:]:
        track_no = int(track['number'])
        idx = {int(i['number']): int(i['frame']) for i in track['indexes']}
        if 1 not in idx:
            raise ValueError(f"Track {track_no} has no INDEX 01 in {cue_path.name}")
        start = idx[1] + 150
        if 0 in idx:
            pregap = idx[0] + 150
        elif 'pregap' in track:
            pregap = start
        else:
            raise ValueError(f"Track {track_no} has no pregap (INDEX 00) in {cue_path.name}")
        lines.append(f"pregap{track_no:02d}  {_cu2_time_alt(pregap)}")
        lines.append(f"track{track_no:02d}   {_cu2_time_alt(start)}")
    text = "\r\n".join(lines) + "\r\n\r\ntrk end   " + _cu2_time_alt(total + 150)
    return text, refs


def _psio_find_cue(source_dir: Path) -> Path:
    cues = sorted(p for p in source_dir.rglob('*') if p.is_file() and p.suffix.lower() == '.cue')
    if not cues:
        raise ValueError(f"No CUE file found in bundle: {source_dir.name}")
    if len(cues) > 1:
        raise ValueError(
            f"PSIO bundle conversion expects one CUE per disc; {source_dir.name} has {len(cues)}"
        )
    return cues[0]


_PS1_BRACKET_TAG_RE = re.compile(r'\s*\[[^\]]*\]')

# PSIO's menu refuses filenames longer than this and cannot render non-ASCII
# bytes, so every BIN/CU2 member name we emit must stay ASCII and <= 60 chars.
PSIO_MAX_FILENAME = 60


def _psio_ascii_only(value: str) -> str:
    """Best-effort ASCII: decompose accents, drop combining marks, drop the rest.

    PSIO cannot display non-ASCII bytes; NFKD decomposition salvages accented
    Latin names (e.g. ``Pokémon`` -> ``Pokemon``) while the remaining CJK /
    symbol bytes are dropped.
    """
    decomposed = unicodedata.normalize('NFKD', str(value or ''))
    stripped = ''.join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.encode('ascii', 'ignore').decode('ascii')


def _ps1_psio_base_name(name: str) -> str:
    """PSIO BIN/CU2 base name for one game.

    Drops the ``(Disc N)`` tag and any ``[..]`` tags (translation / dump
    flags) but keeps region parens like ``(USA)`` — matching the on-disk
    PSIO convention (e.g. ``Fear Effect (USA) (Disc 1).bin``).  Non-ASCII
    characters are stripped (PSIO can't render them); the per-disc suffix is
    re-appended by the caller, which also enforces the 60-char limit.
    """
    stem = Path(name).stem
    cleaned = _PS1_DISC_NUM_RE.sub('', stem)
    cleaned = _PS1_BRACKET_TAG_RE.sub('', cleaned)
    cleaned = _psio_ascii_only(cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' ._')
    return cleaned or 'game'


# chdman extractcd is CPU-bound (~12 MB/s on a Pi 4, about a minute per PS1
# disc), so the discs of one set convert side by side.  Two at a time: more
# would crowd the Pi that also serves everything else.
_PSIO_PARALLEL_DISCS = 2

# One conversion per output: a second request for the same game waits for the
# first instead of running chdman again.  Thread locks, taken in the executor,
# so they don't depend on which event loop the request runs on.
_psio_locks: dict[str, threading.Lock] = {}
_psio_locks_guard = threading.Lock()

_PSIO_MANIFEST = 'manifest.json'


def _psio_manifest_members(out_dir: Path) -> tuple[str, list] | None:
    """(zip name, members) of a finished PSIO output folder, or ``None``.

    The manifest is written last, so a folder without one (crash, power cut)
    is never served.  Members named by absolute path (BINs streamed from a
    CUE/BIN source) must still be the size recorded.
    """
    try:
        manifest = json.loads((out_dir / _PSIO_MANIFEST).read_text(encoding='utf-8'))
        members = []
        for m in manifest['members']:
            path = Path(m['path'])
            if not path.is_absolute():
                path = out_dir / path
            if path.stat().st_size != int(m['size']):
                return None
            members.append(stored_zip.Member(m['name'], int(m['size']), int(m['crc']), path=path))
        return str(manifest['zip_name']), members
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _psio_stream_response(zip_name: str, members: list, cleanup_dir: str | None = None) -> Response:
    return StreamingResponse(
        stored_zip.stream(members),
        media_type='application/zip',
        headers={
            'Content-Length': str(stored_zip.total_size(members)),
            'Content-Disposition': f'attachment; filename="{zip_name}"',
        },
        background=BackgroundTask(_cleanup_dir, cleanup_dir) if cleanup_dir else None,
    )


async def _extract_ps1_psio(system: str, entry) -> Response:
    """Convert PS1 source discs into PSIO-ready BIN/CU2 ZIP output.

    Loose multi-disc catalog rows are grouped by shared PS1 serial/title_id,
    matching the EBOOT path.  PS1 bundle rows are supported too: each bundle
    directory must contain exactly one CUE for the disc.

    The output is cached as a folder (CHD discs extracted to BIN, the CU2
    sheets, MULTIDISC.LST) plus a manifest, and sent as a STORED ZIP built on
    the fly (``stored_zip``), so no ZIP copy of the BINs is ever written.  A
    CUE/BIN source's BIN is streamed from the ROM folder as it is.
    """
    if system not in _PS1_EBOOT_SYSTEMS:
        return Response(status_code=400, content=f"PSIO extraction is only for PS1 (got {system})")
    rom_dir = settings.rom_dir
    if rom_dir is None:
        return Response(status_code=503, content="ROM directory not configured")

    siblings = _ps1_disc_siblings(entry)
    source_pairs = [(s, rom_dir / s.path) for s in siblings]
    source_pairs = [(s, p) for s, p in source_pairs if p.exists()]
    if not source_pairs:
        return Response(status_code=404, content="No disc files found on disk")
    sources = [p for _s, p in source_pairs]

    if any(p.is_file() and p.suffix.lower() == '.chd' for p in sources) and not shutil.which('chdman'):
        return Response(status_code=503, content="chdman not installed. Run: sudo apt install mame-tools")

    cache_key = _psio_cache_key(sources)
    with _psio_locks_guard:
        lock = _psio_locks.setdefault(cache_key, threading.Lock())
    await asyncio.get_event_loop().run_in_executor(None, lock.acquire)
    try:
        return await _extract_ps1_psio_locked(entry, source_pairs, cache_key)
    finally:
        lock.release()


async def _extract_ps1_psio_locked(entry, source_pairs, cache_key: str) -> Response:
    cache = _conversion_cache_dir()
    cached_dir = cache / f"ps1_psio_{cache_key}" if cache is not None else None
    if cached_dir is not None:
        found = _psio_manifest_members(cached_dir)
        if found is not None:
            return _psio_stream_response(*found)
    # ZIPs cached by earlier server versions are still good.
    cached = _lookup_cached_by_key('ps1_psio', cache_key, '.zip')
    if cached is not None:
        return _stream_file_response(cached, 'application/zip')

    tmpdir = tempfile.mkdtemp(prefix='psio_extract_', dir=_conversion_tmp_dir())
    out = Path(tmpdir)
    zip_name = f"{_safe_archive_stem(entry.name or entry.filename or 'psio')}.zip"

    multi = len(source_pairs) > 1
    base_name = _ps1_psio_base_name(entry.name or entry.filename or 'psio')

    def _disc_cue(index: int, source: Path) -> Path:
        if source.is_dir():
            return _psio_find_cue(source)
        if source.suffix.lower() == '.cue':
            return source
        if source.suffix.lower() != '.chd':
            raise ValueError(
                "PSIO extraction requires CHD or monolithic CUE/BIN sources "
                f"(got {source.name})"
            )
        cue_path = out / f"disc_{index:02d}.cue"
        result = subprocess.run(
            ['chdman', 'extractcd', '-i', str(source), '-o', str(cue_path)],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'chdman failed')
        return cue_path

    def _run() -> tuple[list, list[dict]]:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=_PSIO_PARALLEL_DISCS) as pool:
            cues = list(pool.map(
                lambda item: _disc_cue(item[0], item[1][1]),
                enumerate(source_pairs, start=1),
            ))

        members: list = []
        manifest: list[dict] = []
        bin_names: list[str] = []

        def _add_text(name: str, text: str) -> None:
            path = out / name
            path.write_bytes(text.encode('ascii'))
            m = stored_zip.file_member(name, path)
            members.append(m)
            manifest.append({'name': name, 'path': name, 'size': m.size, 'crc': m.crc})

        for (sibling, _source), cue_path in zip(source_pairs, cues):
            cu2_text, referenced_files = _cue_to_cu2_text(cue_path)
            # PSIO wants every disc flat in one game folder with matching
            # BIN/CU2 stems plus a MULTIDISC.LST — no per-disc subfolders.
            disc_suffix = f' (Disc {_ps1_disc_number(sibling.filename)})' if multi else ''
            # PSIO rejects filenames > 60 chars; leave room for the disc
            # suffix and the .bin/.cu2 extension (4 chars).
            limit = max(1, PSIO_MAX_FILENAME - len(disc_suffix) - 4)
            trimmed = base_name if len(base_name) <= limit else base_name[:limit].rstrip(' ._')
            out_base = f"{trimmed}{disc_suffix}"
            _add_text(f"{out_base}.cu2", cu2_text)
            # _parse_cue_for_psio enforces a single monolithic BIN.
            bin_path = referenced_files[0]
            m = stored_zip.file_member(f"{out_base}.bin", bin_path)
            members.append(m)
            # A BIN chdman wrote lives in the output folder; a CUE/BIN
            # source's BIN stays in the ROM folder and is named absolutely.
            inside = bin_path.parent == out
            manifest.append({
                'name': m.name,
                'path': bin_path.name if inside else str(bin_path.resolve()),
                'size': m.size,
                'crc': m.crc,
            })
            bin_names.append(m.name)
        if multi:
            _add_text('MULTIDISC.LST', '\r\n'.join(bin_names) + '\r\n')
        for cue in out.glob('disc_*.cue'):
            cue.unlink()
        return members, manifest

    try:
        members, manifest = await asyncio.get_event_loop().run_in_executor(None, _run)
    except ValueError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=400, content=str(exc))
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>10 min)")

    if not stored_zip.fits(members):
        # Past 4 GiB: build a ZIP64 file the old way.
        def _zip64() -> Path:
            zip_path = out / zip_name
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED, allowZip64=True) as zf:
                for m in members:
                    zf.write(m.path, m.name)
            return zip_path

        zip_path = await asyncio.get_event_loop().run_in_executor(None, _zip64)
        cached_path = _save_to_cache_by_key(zip_path, 'ps1_psio', cache_key, '.zip')
        return _stream_file_response(cached_path, 'application/zip', cleanup_dir=tmpdir)

    (out / _PSIO_MANIFEST).write_text(
        json.dumps({'zip_name': zip_name, 'members': manifest}), encoding='utf-8'
    )
    if cached_dir is not None:
        try:
            if cached_dir.exists():
                shutil.rmtree(cached_dir, ignore_errors=True)
            shutil.move(str(out), str(cached_dir))
            found = _psio_manifest_members(cached_dir)
            if found is not None:
                return _psio_stream_response(*found)
        except OSError:
            pass
    found = _psio_manifest_members(out)
    if found is None:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content="Conversion failed: output vanished")
    return _psio_stream_response(*found, cleanup_dir=tmpdir)


# ── PSP CHD → ISO / CSO ──────────────────────────────────────────────────────

async def _extract_psp(chd_path: Path, system: str, stem: str, fmt: str) -> Response:
    """Extract a PSP CHD to ISO or CSO."""
    if chd_path.suffix.lower() != '.chd':
        return Response(status_code=400, content="Only CHD files can be extracted")

    if system not in _PSP_SYSTEMS:
        return Response(status_code=400, content=f"ISO/CSO extraction is only for PSP (got {system})")

    if not shutil.which('chdman'):
        return Response(status_code=503,
                        content="chdman not installed. Run: sudo apt install mame-tools")

    cso_tool: Optional[str] = None
    if fmt == 'cso':
        cso_tool = shutil.which('maxcso') or shutil.which('ciso')
        if not cso_tool:
            return Response(
                status_code=503,
                content="No CSO tool found. Install one: sudo apt install ciso  OR  compile maxcso",
            )

    # Cache fast-path
    output_ext = '.iso' if fmt == 'iso' else '.cso'
    download_name = f"{chd_path.stem}{output_ext}"
    cached = _lookup_cached_output(chd_path, fmt, output_ext)
    if cached is not None:
        mime = 'application/x-iso9660-image' if fmt == 'iso' else 'application/x-cso'
        return _stream_file_response(cached, mime, download_name=download_name)

    tmpdir = tempfile.mkdtemp(prefix='psp_extract_', dir=_conversion_tmp_dir())
    tmp = Path(tmpdir)
    iso_path = tmp / (stem + '.iso')
    cso_path = tmp / (stem + '.cso')

    def _run() -> Path:
        # PSP CHDs are hard-disk images (createhd), not CD-ROM images (createcd).
        # Use extracthd which outputs a raw ISO directly.
        r = subprocess.run(
            ['chdman', 'extracthd', '-i', str(chd_path), '-o', str(iso_path)],
            capture_output=True, text=True, timeout=600,
        )
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or r.stdout.strip() or 'chdman failed')

        if fmt == 'iso':
            return iso_path

        # Step 2 — ISO → CSO
        if 'maxcso' in (cso_tool or ''):
            cmd = [cso_tool, str(iso_path), '--output', str(cso_path)]
        else:
            # ciso: ciso <level 1-9> <input> <output>
            cmd = [cso_tool, '9', str(iso_path), str(cso_path)]

        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or r.stdout.strip() or 'CSO conversion failed')

        # ISO is no longer needed; remove early so the tempdir doesn't double in size.
        try:
            iso_path.unlink()
        except OSError:
            pass
        return cso_path

    try:
        out_path = await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>10 min)")

    mime = 'application/x-iso9660-image' if fmt == 'iso' else 'application/x-cso'
    cached_path = _save_to_cache(out_path, chd_path, fmt, output_ext)
    return _stream_file_response(
        cached_path, mime, cleanup_dir=tmpdir, download_name=download_name
    )


# ── PS2 CHD → ISO (DVD images) ──────────────────────────────────────────────

async def _extract_ps2_iso(chd_path: Path, stem: str) -> Response:
    """Extract a PS2 DVD CHD to a single .iso via ``chdman extractdvd``.

    PS2 ships both DVDs and CDs.  CD images flow through ``_extract_cd``
    (CUE/BIN zip); only DVD images take this code path, and the caller is
    responsible for figuring out which it is via the DAT lookup in
    :func:`_extract_formats_for_entry`.

    Output is a raw ISO image — no further compression — because PS2
    emulators (PCSX2, AetherSX2) read .iso natively and the CHD already
    sat in a compressed form on the server, so re-compressing at this
    stage would just slow things down.
    """
    if chd_path.suffix.lower() != '.chd':
        return Response(status_code=400, content="Only CHD files can be extracted")

    if not shutil.which('chdman'):
        return Response(
            status_code=503,
            content="chdman not installed. Run: sudo apt install mame-tools",
        )

    # Cache fast-path — same convention as PSP / CD extracts.
    cached = _lookup_cached_output(chd_path, 'iso', '.iso')
    if cached is not None:
        return _stream_file_response(cached, 'application/x-iso9660-image')

    tmpdir = tempfile.mkdtemp(prefix='ps2_extract_', dir=_conversion_tmp_dir())
    tmp = Path(tmpdir)
    iso_path = tmp / (stem + '.iso')

    def _run() -> Path:
        # PS2 DVDs were created with ``chdman createdvd``; ``extractdvd``
        # is the matching reverse operation.  Some older chdman builds
        # (pre-0.227) only ship ``extractraw`` — fall back to that on a
        # "subcommand unknown" failure so older Pi images still work.
        r = subprocess.run(
            ['chdman', 'extractdvd', '-i', str(chd_path), '-o', str(iso_path)],
            capture_output=True, text=True, timeout=900,
        )
        if r.returncode != 0:
            stderr = (r.stderr or '').strip()
            if 'unknown command' in stderr.lower() or 'usage:' in stderr.lower():
                # Older chdman — try extractraw as a fallback.
                r2 = subprocess.run(
                    ['chdman', 'extractraw', '-i', str(chd_path), '-o', str(iso_path)],
                    capture_output=True, text=True, timeout=900,
                )
                if r2.returncode != 0:
                    raise RuntimeError(
                        (r2.stderr or r2.stdout or 'chdman extractraw failed').strip()
                    )
            else:
                raise RuntimeError(stderr or (r.stdout or '').strip() or 'chdman failed')
        return iso_path

    try:
        out_path = await asyncio.get_event_loop().run_in_executor(None, _run)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Conversion failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Conversion timed out (>15 min)")

    cached_path = _save_to_cache(out_path, chd_path, 'iso', '.iso')
    return _stream_file_response(
        cached_path, 'application/x-iso9660-image', cleanup_dir=tmpdir
    )


# ── CD-ROM CHD → CUE/BIN or GDI zip ─────────────────────────────────────────

async def _extract_cd(chd_path: Path, system: str) -> Response:
    """Run chdman extractcd and return a ZIP of all output files."""
    if chd_path.suffix.lower() != '.chd':
        return Response(status_code=400, content="Only CHD files can be extracted")

    sys_up = system.upper()
    if sys_up not in _CD_SYSTEMS:
        return Response(status_code=400,
                        content=f"System '{system}' does not support CD extraction")

    if not shutil.which('chdman'):
        return Response(status_code=503,
                        content="chdman not installed. Run: sudo apt install mame-tools")

    out_ext = '.gdi' if sys_up in _GDI_SYSTEMS else '.cue'
    stem    = chd_path.stem

    # Cache fast-path: the CD extraction is deterministic (chdman is
    # bit-exact for a given CHD), so caching the final ZIP is safe.
    # Format key is a fixed literal because there's only one CHD-CD output
    # variant per system; we use ``out_ext`` to pick a stable cache key.
    cd_fmt = f'cd_{out_ext.lstrip(".")}'  # e.g. "cd_cue" / "cd_gdi"
    cached = _lookup_cached_output(chd_path, cd_fmt, '.zip')
    if cached is not None:
        return _stream_file_response(cached, 'application/zip')

    # Two-phase tempdir layout:
    #   <tmpdir>/extract/   — chdman writes its raw output here
    #   <tmpdir>/<stem>.zip — final archive we stream to the client
    # We zip with ZIP_STORED (no compression) because BIN/RAW track data is
    # already incompressible and the client can extract instantly. This also
    # lets us avoid CPU spike on the Pi during the zip step.
    tmpdir = tempfile.mkdtemp(prefix='cd_extract_', dir=_conversion_tmp_dir())
    extract_dir = Path(tmpdir) / 'extract'
    extract_dir.mkdir()
    zip_path = Path(tmpdir) / f'{stem}.zip'

    def _run_extraction() -> Path:
        out_file = extract_dir / (stem + out_ext)
        r = subprocess.run(
            ['chdman', 'extractcd', '-i', str(chd_path), '-o', str(out_file)],
            capture_output=True, text=True, timeout=600,
        )
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or r.stdout.strip() or 'unknown error')

        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED) as zf:
            for f in sorted(extract_dir.iterdir()):
                zf.write(f, f.name)

        # Free the raw extracted files now that they're inside the zip — keeps
        # disk usage from doubling on the Pi.
        for f in extract_dir.iterdir():
            try: f.unlink()
            except OSError: pass
        try: extract_dir.rmdir()
        except OSError: pass

        return zip_path

    try:
        out_path = await asyncio.get_event_loop().run_in_executor(None, _run_extraction)
    except RuntimeError as exc:
        _cleanup_dir(tmpdir)
        return Response(status_code=500, content=f"Extraction failed: {exc}")
    except subprocess.TimeoutExpired:
        _cleanup_dir(tmpdir)
        return Response(status_code=504, content="Extraction timed out (>10 min)")

    cached_path = _save_to_cache(out_path, chd_path, cd_fmt, '.zip')
    return _stream_file_response(cached_path, 'application/zip', cleanup_dir=tmpdir)


# ── Regular file serving ─────────────────────────────────────────────────────
#
# Both helpers below stream from disk in chunks instead of loading the whole
# file into RAM. The previous implementation called `file_path.read_bytes()`
# which on a Pi with 2-4 GB RAM made multi-GB ROM downloads OOM-kill the
# process — and even when it didn't, the long blocking read held the event
# loop and tripped nginx's `proxy_read_timeout`, severing the connection.

def _serve_full(file_path: Path, file_size: int, content_type: str) -> Response:
    # FileResponse uses the platform's zero-copy sendfile() under the hood
    # when possible, otherwise falls back to chunked async reads. Either way
    # the request handler never holds the whole file in memory.
    return FileResponse(
        path=file_path,
        media_type=content_type,
        filename=file_path.name,
        headers={
            'Accept-Ranges': 'bytes',
            'Content-Length': str(file_size),
        },
    )


def _serve_range(
    file_path: Path, file_size: int, content_type: str, range_header: str
) -> Response:
    start, end = _parse_range(range_header, file_size)
    if start is None:
        return Response(status_code=416, headers={'Content-Range': f'bytes */{file_size}'})

    length = end - start + 1

    def _iter() -> bytes:
        # Open inside the generator so the file handle's lifetime is tied to
        # the response stream, not the request handler.
        with open(file_path, 'rb') as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                buf = f.read(min(_STREAM_CHUNK, remaining))
                if not buf:
                    break
                remaining -= len(buf)
                yield buf

    return StreamingResponse(
        _iter(),
        status_code=206,
        media_type=content_type,
        headers={
            'Content-Range': f'bytes {start}-{end}/{file_size}',
            'Content-Length': str(length),
            'Accept-Ranges': 'bytes',
            'Content-Disposition': f'attachment; filename="{file_path.name}"',
        },
    )


def _parse_range(range_header: str, file_size: int) -> tuple[int | None, int | None]:
    if not range_header.startswith('bytes='):
        return None, None
    try:
        parts = range_header[6:].split('-', 1)
        if parts[0] == '':
            suffix = int(parts[1])
            return max(0, file_size - suffix), file_size - 1
        elif parts[1] == '':
            start = int(parts[0])
            return (None, None) if start >= file_size else (start, file_size - 1)
        else:
            start, end = int(parts[0]), int(parts[1])
            if start > end or start >= file_size:
                return None, None
            return start, min(end, file_size - 1)
    except (ValueError, IndexError):
        return None, None


def _extract_formats_for_entry(entry) -> tuple[str | None, list[str]]:
    system = getattr(entry, 'system', '') or ''
    filename = getattr(entry, 'filename', '') or ''
    sys_up = system.upper()
    suffix = Path(filename).suffix.lower()

    if sys_up in _XBOX_SYSTEMS and getattr(entry, 'is_bundle', False):
        return 'xbox', list(_XBOX_EXTRACT_FORMATS)
    if sys_up in _WIIU_SYSTEMS and getattr(entry, 'is_bundle', False):
        # No preferred format on purpose.  The raw bundle ZIP is the WUP set,
        # which is what BOTH real hardware and Cemu want: hardware installs it
        # through MCP, and Cemu 2.x decrypts it itself from the bundled
        # ticket.  Neither needs a server-side decrypter.
        #
        # Decrypted output is therefore strictly optional, and advertising a
        # format the operator hasn't configured would make clients request a
        # guaranteed 503 instead of downloading the perfectly usable original.
        # So only offer what this server can actually produce.
        return None, _wiiu_available_formats(entry)
    if sys_up in _PS1_EBOOT_SYSTEMS and getattr(entry, 'is_bundle', False):
        names = [
            str(f.get('name', ''))
            for f in (getattr(entry, 'bundle_files', None) or [])
            if isinstance(f, dict)
        ]
        if any(Path(name).suffix.lower() in {'.cue', '.chd'} for name in names):
            return None, ['psio']

    if suffix == '.chd':
        if sys_up in _PSP_SYSTEMS:
            return 'psp', ['iso', 'cso']
        if sys_up in _PS2_SYSTEMS:
            # PS2 is split media: DVD CHDs extract to a single ISO,
            # CD CHDs extract to a CUE/BIN zip.  Ask the DAT what the
            # original disc was — the libretro PS2 DAT names the media in
            # every entry's rom line (``…(Japan).iso`` vs ``…(USA).bin``),
            # which covers ~11k titles by CRC, name slug or serial.
            normalizer = _dat_normalizer_get()
            disc_ext = (
                normalizer.lookup_disc_format(
                    'PS2',
                    filename,
                    crc32=getattr(entry, 'crc32', None) or None,
                    serial=getattr(entry, 'title_id', None) or None,
                )
                if normalizer else None
            )
            if disc_ext is None:
                # Renamed rip, hack, or a disc the DAT has never seen.
                # The CHD itself still knows: chdman createcd writes CD
                # track metadata, createdvd doesn't.
                disc_ext = _chd_disc_ext(entry)
            if disc_ext == 'iso':
                return 'iso', ['iso']
            if disc_ext in ('bin', 'cue'):
                return 'cue', ['cue']
            return None, []
        if sys_up in _GDI_SYSTEMS:
            return 'gdi', ['gdi']
        if sys_up in _PS1_EBOOT_SYSTEMS:
            # PS1 CHD: PS3 client wants CUE/BIN, PSP client wants
            # EBOOT.PBP, and PSIO wants BIN/CU2. Advertise all so each client picks its
            # native format from extract_formats[].  OPL (PS2) wants a
            # POPStarter VCD, so 'vcd' rides along here too.
            return 'cue', ['cue', 'eboot', 'psio', 'vcd']
        if sys_up in _CUE_SYSTEMS:
            return 'cue', ['cue']
    elif sys_up in _PS1_EBOOT_SYSTEMS and suffix in {'.cue', '.bin', '.iso', '.img'}:
        # PS1 native disc images (no CHD) — no extract needed for the
        # PS3 client (raw CUE/BIN is fine), but the PSP client needs
        # an EBOOT and OPL/POPStarter needs a VCD, so advertise both.
        formats = ['eboot', 'vcd']
        if suffix == '.cue':
            formats.append('psio')
        return None, formats
    elif suffix == '.rvz' and sys_up in _GC_SYSTEMS:
        return 'rvz', ['iso']
    elif sys_up in _3DS_SYSTEMS and suffix in _3DS_CART_EXTENSIONS.union({'.zip'}):
        return '3ds', list(_3DS_EXTRACT_FORMATS)
    elif sys_up in _XBOX_SYSTEMS and suffix in _XBOX_DISC_EXTENSIONS:
        return 'xbox', list(_XBOX_EXTRACT_FORMATS)
    elif sys_up in _NDS_SYSTEMS and suffix == '.zip':
        # Only listed, never preferred: every other client unzips DS ROMs
        # itself and must keep getting the zip by default.
        return None, ['nds']

    return None, []


# ── CHD media sniffing ──────────────────────────────────────────────────────
#
# Last-resort answer to "is this PS2 CHD a CD or a DVD" when no DAT entry
# matches.  A v5 CHD built by ``chdman createcd`` carries per-track metadata;
# ``createdvd`` output carries none and uses 2048-byte units, while CD CHDs
# use 2448-byte frames.  Reading the header is a couple of seeks, and the
# result is cached per (path, size, mtime) so a catalog listing doesn't
# re-open the same multi-GB file on every request.
_CHD_MAGIC = b'MComprHD'
# CDROM_TRACK_METADATA / _2, CDROM_OLD, GD-ROM track metadata (MAME chd.h).
_CHD_CD_METADATA_TAGS = frozenset({b'CHTR', b'CHT2', b'CHCD', b'CHGT', b'CHGD'})
_CD_FRAME_UNIT_BYTES = 2448
_chd_media_cache: dict[tuple[str, int, int], Optional[str]] = {}


def _chd_disc_ext(entry) -> Optional[str]:
    """'iso' (DVD) / 'cue' (CD) for a CHD catalog entry, else None."""
    rom_dir = settings.rom_dir
    rel = getattr(entry, 'path', None)
    if not rom_dir or not rel:
        return None
    path = Path(rom_dir) / rel
    kind = _chd_media_kind(path)
    if kind == 'dvd':
        return 'iso'
    if kind == 'cd':
        return 'cue'
    return None


def _chd_media_kind(path: Path) -> Optional[str]:
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_size, int(st.st_mtime))
    if key in _chd_media_cache:
        return _chd_media_cache[key]
    kind = _read_chd_media_kind(path)
    _chd_media_cache[key] = kind
    return kind


def _read_chd_media_kind(path: Path) -> Optional[str]:
    """Parse a v5 CHD header + metadata chain. Returns 'cd', 'dvd' or None."""
    try:
        with open(path, 'rb') as fh:
            head = fh.read(64)
            if len(head) < 64 or head[:8] != _CHD_MAGIC:
                return None
            version = struct.unpack('>I', head[12:16])[0]
            if version != 5:
                # v4 and older have a different header layout; the DAT is
                # the only answer for those.
                return None
            meta_offset = struct.unpack('>Q', head[48:56])[0]
            unit_bytes = struct.unpack('>I', head[60:64])[0]

            # Metadata entry header: tag[4], flags+length[4], next[8].
            # Bounded walk — a corrupt chain must not spin forever.
            seen = 0
            while meta_offset and seen < 256:
                fh.seek(meta_offset)
                header = fh.read(16)
                if len(header) < 16:
                    break
                if header[:4] in _CHD_CD_METADATA_TAGS:
                    return 'cd'
                meta_offset = struct.unpack('>Q', header[8:16])[0]
                seen += 1

            return 'cd' if unit_bytes == _CD_FRAME_UNIT_BYTES else 'dvd'
    except OSError:
        return None
    except struct.error:
        return None


def _dat_normalizer_get():
    """Lazy DatNormalizer accessor — avoids a hard import cycle at module load."""
    from app.services import dat_normalizer
    return dat_normalizer.get()


def _materialize_3ds_source(source_path: Path, tmp_dir: Path) -> tuple[Path, str]:
    suffix = source_path.suffix.lower()
    if suffix in _3DS_CART_EXTENSIONS:
        return source_path, source_path.stem

    if suffix != '.zip':
        raise ValueError(
            "3DS conversion currently supports raw .3ds/.cci files or .zip archives containing one .3ds/.cci file"
        )

    with zipfile.ZipFile(source_path) as zf:
        members = [
            info for info in zf.infolist()
            if not info.is_dir() and Path(info.filename).suffix.lower() in _3DS_CART_EXTENSIONS
        ]
        if not members:
            raise ValueError("ZIP archive does not contain a .3ds or .cci file")
        if len(members) > 1:
            raise ValueError("ZIP archive must contain exactly one .3ds or .cci file")

        member = members[0]
        member_name = Path(member.filename).name
        extracted = tmp_dir / member_name
        with zf.open(member) as src, open(extracted, 'wb') as dst:
            # Default copyfileobj buffer is 8 KiB.  For multi-GB ROMs that
            # means hundreds of thousands of read/write syscalls; bumping to
            # 8 MiB shaves syscall overhead and lets the kernel pipeline I/O
            # alongside zlib decompression more efficiently.  Decompression
            # itself stays single-threaded (Python's zipfile module limit),
            # but every megabyte of avoided syscall churn helps.
            shutil.copyfileobj(src, dst, length=8 * 1024 * 1024)
        return extracted, extracted.stem


def _expand_command_template(template: str, **values) -> list[str]:
    payload = template.strip()
    if not payload:
        raise RuntimeError("empty command template")

    if payload.startswith('['):
        parsed = json.loads(payload)
        if not isinstance(parsed, list) or not all(isinstance(part, str) for part in parsed):
            raise RuntimeError("command template JSON must be an array of strings")
        parts = parsed
    else:
        parts = shlex.split(payload, posix=os.name != 'nt')

    # A list-valued placeholder (e.g. ``{inputs}`` for multi-disc PS1)
    # expands to N argv entries when it appears as a token by itself.
    # Embedding it inside a larger token like ``--files={inputs}`` is a
    # template authoring mistake — flag it loudly rather than silently
    # str(list)-ing.
    list_values = {k: list(v) for k, v in values.items() if isinstance(v, (list, tuple))}
    scalar_values = {k: v for k, v in values.items() if not isinstance(v, (list, tuple))}

    expanded: list[str] = []
    for part in parts:
        list_token_match = next(
            (k for k in list_values if part == f'{{{k}}}'),
            None,
        )
        if list_token_match is not None:
            expanded.extend(list_values[list_token_match])
            continue
        for key in list_values:
            if f'{{{key}}}' in part:
                raise RuntimeError(
                    f"placeholder {{{key}}} is list-valued and must appear "
                    f"as a standalone token, not embedded in {part!r}"
                )
        updated = part
        for key, value in scalar_values.items():
            updated = updated.replace(f'{{{key}}}', value)
        expanded.append(updated)
    return expanded


def _find_outputs(tmp_dir: Path, extensions: set[str] | frozenset[str]) -> list[Path]:
    exts = {ext.lower() for ext in extensions}
    outputs = sorted(
        p for p in tmp_dir.rglob('*') if p.is_file() and p.suffix.lower() in exts
    )
    return outputs


def _find_single_output_any(tmp_dir: Path, extensions: set[str] | frozenset[str]) -> Path | None:
    outputs = _find_outputs(tmp_dir, extensions)
    if len(outputs) == 1:
        return outputs[0]
    return None


def _find_single_output(tmp_dir: Path, extension: str) -> Path | None:
    return _find_single_output_any(tmp_dir, {extension})


def _describe_converter_outputs(tmp_dir: Path, limit: int = 20) -> str:
    files = sorted(p for p in tmp_dir.rglob('*') if p.is_file())
    if not files:
        return "output directory is empty"

    pieces = []
    for path in files[:limit]:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        pieces.append(f"{path.relative_to(tmp_dir).as_posix()} ({size} bytes)")
    if len(files) > limit:
        pieces.append(f"... {len(files) - limit} more")
    return "output files: " + ", ".join(pieces)


def _format_converter_log(result: subprocess.CompletedProcess, max_chars: int = 2000) -> str:
    text = "\n".join(
        part.strip()
        for part in (result.stdout or "", result.stderr or "")
        if part and part.strip()
    )
    if not text:
        return ""
    if len(text) > max_chars:
        text = "..." + text[-max_chars:]
    return f"; converter log: {text}"


def _zip_root_for_extracted_folder(output_dir: Path) -> Path | None:
    files = [p for p in output_dir.rglob('*') if p.is_file()]
    if not files:
        return None

    root_files = [p for p in output_dir.iterdir() if p.is_file()]
    root_dirs = [p for p in output_dir.iterdir() if p.is_dir()]
    if not root_files and len(root_dirs) == 1:
        only = root_dirs[0]
        if any(p.is_file() for p in only.rglob('*')):
            return only
    return output_dir


_CONTENT_TYPES = {
    '.gba': 'application/x-gba-rom',
    '.gbc': 'application/x-gbc-rom',
    '.gb':  'application/x-gb-rom',
    '.nes': 'application/x-nes-rom',
    '.fds': 'application/x-nes-rom',
    '.sfc': 'application/x-snes-rom',
    '.smc': 'application/x-snes-rom',
    '.nds': 'application/x-nds-rom',
    '.3ds': 'application/x-3ds-rom',
    '.cci': 'application/x-3ds-rom',
    '.cia': 'application/x-3ds-rom',
    '.n64': 'application/x-n64-rom',
    '.z64': 'application/x-n64-rom',
    '.iso': 'application/x-iso9660-image',
    '.pkg': 'application/octet-stream',  # PS3 / PSP PSN package — no standard MIME
    '.chd': 'application/x-chd',
    '.cso': 'application/x-cso',
    '.rvz': 'application/x-rvz',
    '.zip': 'application/zip',
    '.7z':  'application/x-7z-compressed',
    '.rar': 'application/x-rar-compressed',
}


def _content_type(filename: str) -> str:
    return _CONTENT_TYPES.get(Path(filename).suffix.lower(), 'application/octet-stream')
