"""What is installed on a device, and the edits the ROM Manager tab makes to it.

The ROM Installer puts games onto a card; this module reads them back off it
and changes them in place: delete, rename, normalize names, and check that the
card is laid out the way its loader needs.  Every device keeps games in its own
shape, so scanning, renaming and deleting go through one layout per family:

* **GDEMU / openMenu** — numbered folders at the card root, ``01`` the menu
  disc.  The menu reads its game list from inside the folder-01 disc image, so
  any change to the card has to regenerate that list
  (``gdemu_menu.update_card_menu``) or the menu goes stale; deleting a game
  also closes the gap it leaves in the numbering.  Renaming writes
  ``name.txt`` — the folder number is the identity, the label is cosmetic.
* **OPL** — ``DVD/`` / ``CD/`` ISOs and ``POPS/`` VCDs named
  ``SERIAL.Name.ext``; a PS1 VCD drags its ``APPS/<stem>/`` POPStarter
  launcher along on delete and rename.
* **PSIO** — one folder per game holding a ``.bin``/``.cu2`` pair (or several
  plus ``MULTIDISC.LST``); names must be ASCII and at most 60 characters.
* **Everything else** (Everdrive, MiSTer, Pocket, SAROO, Super SD System 3,
  EmuDeck, …) — the system folder holds loose ROM files, CUE/GDI/M3U sets that
  claim their tracks, and per-game folders.

A MiSTer profile that installs over SSH has no local folder to read, so it is
refused with an explanation rather than scanned.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from rom_installer import (
    GDEMU_DEVICE_TYPES,
    GDEMU_MENU_FOLDER,
    GDEMU_SORT_TMP_PREFIX,
    PSIO_MAX_NAME,
    _install_popstarter_app,
    _opl_display_from_vcd,
    _OPL_SERIAL_PREFIX_RE,
    clean_opl_name,
    mister_remote_target,
    psio_safe_name,
    renumber_gdemu_folders,
    resolve_profile_rom_folder,
    safe_folder_name,
    sort_gdemu_folders,
)
from systems import ROM_EXTENSIONS, SAVE_EXTENSIONS

# Disc-image and loader formats the shared ROM list doesn't carry.
GAME_EXTENSIONS = frozenset(
    ROM_EXTENSIONS
    | {".gdi", ".cdi", ".m3u", ".cu2", ".vcd", ".wbfs", ".nsp", ".xci", ".xiso"}
)
SHEET_EXTENSIONS = (".m3u", ".cue", ".gdi", ".ccd")
# Folders a card carries that are never games.
_SKIP_DIRS = {
    "system volume information",
    "$recycle.bin",
    "saves",
    "save",
    "savestates",
    "states",
    "edfc",
    "ed64",
    "mega",
    "apps",
    "pops",
}

LAYOUT_GDEMU = "gdemu"
LAYOUT_OPL = "opl"
LAYOUT_PSIO = "psio"
LAYOUT_GENERIC = "generic"

_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class InstalledGame:
    """One game on the device, with every path that belongs to it."""

    name: str
    system: str
    path: Path                      # the file or folder that *is* the game
    paths: list[Path] = field(default_factory=list)  # everything delete removes
    size: int = 0
    detail: str = ""                # folder number, serial, format, ...
    issues: list[str] = field(default_factory=list)
    is_menu: bool = False           # GDEMU folder 01 — listed, never edited

    @property
    def key(self) -> str:
        return str(self.path)


@dataclass
class DeviceScan:
    layout: str
    root: Path
    games: list[InstalledGame]
    warnings: list[str] = field(default_factory=list)  # card-level problems
    free_bytes: int | None = None
    total_bytes: int | None = None


# ── helpers ────────────────────────────────────────────────────────────────


def device_layout(profile: dict) -> str:
    device = str(profile.get("device_type", "")).strip()
    if device in GDEMU_DEVICE_TYPES:
        return LAYOUT_GDEMU
    if device == "OPL":
        return LAYOUT_OPL
    if device == "PSIO":
        return LAYOUT_PSIO
    return LAYOUT_GENERIC


def device_root(profile: dict, system: str) -> Path:
    """Local folder holding this profile's games for ``system``."""
    if mister_remote_target(profile):
        raise ValueError(
            "This MiSTer profile installs over the network.  The ROM Manager "
            "works on a local folder — mount the MiSTer's SD card or USB drive "
            "and point a profile at it."
        )
    if not str(profile.get("path") or "").strip():
        raise ValueError("This profile has no device folder set.")
    return Path(resolve_profile_rom_folder(profile, system))


def _tree_size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
    except OSError:
        return 0
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.stat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def _files(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.iterdir() if p.is_file())
    except OSError:
        return []


def _is_game_file(path: Path) -> bool:
    return path.suffix.lower() in GAME_EXTENSIONS and not path.name.startswith(".")


def _sheet_refs(sheet: Path) -> list[str]:
    """File names a CUE / GDI / CCD / M3U sheet points at."""
    try:
        text = sheet.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    ext = sheet.suffix.lower()
    refs: list[str] = []
    if ext == ".m3u":
        refs = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.startswith("#")
        ]
    elif ext == ".cue":
        for line in text.splitlines():
            m = re.match(r'\s*FILE\s+"?(.+?)"?\s+\S+\s*$', line, re.IGNORECASE)
            if m:
                refs.append(m.group(1))
    elif ext == ".gdi":
        for line in text.splitlines()[1:]:
            m = re.match(r'\s*\d+\s+\d+\s+\d+\s+\d+\s+("[^"]+"|\S+)', line)
            if m:
                refs.append(m.group(1).strip('"'))
    elif ext == ".ccd":
        stem = sheet.stem
        refs = [f"{stem}.img", f"{stem}.sub"]
    return [Path(r.replace("\\", "/")).name for r in refs]


def _contains_game(folder: Path, depth: int = 2) -> bool:
    try:
        for entry in folder.iterdir():
            if entry.is_file() and _is_game_file(entry):
                return True
            if depth > 0 and entry.is_dir() and _contains_game(entry, depth - 1):
                return True
    except OSError:
        pass
    return False


def _name_problems(name: str) -> list[str]:
    issues = []
    if not name.isascii():
        issues.append("non-ASCII name")
    return issues


def _disk_usage(root: Path) -> tuple[int | None, int | None]:
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return None, None
    return usage.free, usage.total


# ── scanning ───────────────────────────────────────────────────────────────


def scan_device(profile: dict, system: str) -> DeviceScan:
    """Everything installed for ``system`` on this profile's device."""
    layout = device_layout(profile)
    root = device_root(profile, system or ("DC" if layout == LAYOUT_GDEMU else ""))
    free, total = _disk_usage(root)
    if not root.is_dir():
        scan = DeviceScan(layout, root, [], [f"Folder not found: {root}"])
    elif layout == LAYOUT_GDEMU:
        scan = _scan_gdemu(root)
    elif layout == LAYOUT_OPL:
        scan = _scan_opl(root, system)
    elif layout == LAYOUT_PSIO:
        scan = _scan_generic(root, system, LAYOUT_PSIO)
    else:
        scan = _scan_generic(root, system, LAYOUT_GENERIC)
    scan.free_bytes, scan.total_bytes = free, total
    return scan


def _scan_generic(root: Path, system: str, layout: str) -> DeviceScan:
    games: list[InstalledGame] = []
    files = [p for p in _files(root) if not p.name.startswith(".")]
    claimed: set[Path] = set()

    # Sheets claim what they reference; an M3U first so its CUEs (and theirs
    # tracks) fold into one game.
    for ext in SHEET_EXTENSIONS:
        for sheet in (p for p in files if p.suffix.lower() == ext):
            if sheet in claimed:
                continue
            members = [sheet]
            queue = [sheet]
            while queue:
                current = queue.pop()
                for ref in _sheet_refs(current):
                    target = root / ref
                    if target.is_file() and target not in members:
                        members.append(target)
                        if target.suffix.lower() in SHEET_EXTENSIONS:
                            queue.append(target)
            claimed.update(members)
            games.append(_file_game(root, sheet, members, system, layout))

    for path in files:
        if path in claimed or not _is_game_file(path):
            continue
        members = [path] + _companions(path)
        claimed.update(members)
        games.append(_file_game(root, path, members, system, layout))

    try:
        dirs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        dirs = []
    for folder in dirs:
        if folder.name.startswith(".") or folder.name.lower() in _SKIP_DIRS:
            continue
        if not _contains_game(folder):
            continue
        games.append(_folder_game(folder, system, layout))

    warnings: list[str] = []
    if layout == LAYOUT_PSIO and any(g.issues for g in games):
        warnings.append(
            "Some games break PSIO's naming rules — use Repair to rename them."
        )
    return DeviceScan(layout, root, games, warnings)


def _companions(rom: Path) -> list[Path]:
    """Files that travel with a loose ROM: MSU-1 audio and other same-stem
    extras (but never saves — those are the player's, not the install's)."""
    out = []
    for sib in _files(rom.parent):
        if sib == rom or sib.suffix.lower() in SAVE_EXTENSIONS:
            continue
        name = sib.name
        if name.startswith(rom.stem) and name[len(rom.stem):][:1] in (".", "-"):
            if not _is_game_file(sib) or sib.suffix.lower() in {".msu", ".pcm"}:
                out.append(sib)
    return out


def _file_game(
    root: Path, main: Path, members: list[Path], system: str, layout: str
) -> InstalledGame:
    issues = _name_problems(main.name)
    if layout == LAYOUT_PSIO and len(main.name) > PSIO_MAX_NAME:
        issues.append(f"name over {PSIO_MAX_NAME} chars")
    missing = [
        ref for ref in _sheet_refs(main)
        if main.suffix.lower() in SHEET_EXTENSIONS and not (root / ref).is_file()
    ]
    if missing:
        issues.append(f"missing {', '.join(missing[:3])}")
    return InstalledGame(
        name=main.stem,
        system=system,
        path=main,
        paths=members,
        size=sum(_tree_size(m) for m in members),
        detail=main.suffix.lstrip(".").upper()
        + (f" + {len(members) - 1} file(s)" if len(members) > 1 else ""),
        issues=issues,
    )


def _folder_game(folder: Path, system: str, layout: str) -> InstalledGame:
    issues = _name_problems(folder.name)
    contents = _files(folder)
    exts = sorted({p.suffix.lstrip(".").upper() for p in contents if _is_game_file(p)})
    if layout == LAYOUT_PSIO:
        if len(folder.name) > PSIO_MAX_NAME:
            issues.append(f"folder name over {PSIO_MAX_NAME} chars")
        bins = [p for p in contents if p.suffix.lower() == ".bin"]
        long_files = [p for p in contents if len(p.name) > PSIO_MAX_NAME]
        if long_files:
            issues.append(f"file name over {PSIO_MAX_NAME} chars")
        if any(not p.name.isascii() for p in contents):
            issues.append("non-ASCII file name")
        for b in bins:
            if not b.with_suffix(".cu2").exists() and not b.with_suffix(".CU2").exists():
                issues.append(f"{b.name} has no .cu2")
                break
        if len(bins) > 1 and not any(p.name.upper() == "MULTIDISC.LST" for p in contents):
            issues.append("several discs but no MULTIDISC.LST")
        if not bins:
            issues.append("no .bin image")
    return InstalledGame(
        name=folder.name,
        system=system,
        path=folder,
        paths=[folder],
        size=_tree_size(folder),
        detail="folder" + (f" ({', '.join(exts)})" if exts else ""),
        issues=issues,
    )


def _scan_opl(root: Path, system: str) -> DeviceScan:
    games: list[InstalledGame] = []
    system_up = (system or "").upper()
    sources = []
    if system_up in ("", "PS2"):
        sources += [("DVD", ".iso", "PS2"), ("CD", ".iso", "PS2")]
    if system_up in ("", "PS1"):
        sources += [("POPS", ".vcd", "PS1")]
    pops_has_elf = False
    for folder_name, ext, sys_id in sources:
        folder = _child_dir(root, folder_name)
        for path in _files(folder):
            if path.name.lower() == "popstarter.elf":
                pops_has_elf = True
            if path.suffix.lower() != ext:
                continue
            serial_match = _OPL_SERIAL_PREFIX_RE.match(path.stem)
            name = path.stem[serial_match.end():] if serial_match else path.stem
            serial = path.stem[: serial_match.end() - 1] if serial_match else ""
            members = [path]
            issues = _name_problems(path.name)
            if not serial:
                issues.append("no serial prefix (OPL may not boot it)")
            if sys_id == "PS1":
                app_dir = _child_dir(root, "APPS") / path.stem
                if app_dir.is_dir():
                    members.append(app_dir)
                else:
                    issues.append("no POPStarter launcher in APPS/")
            games.append(
                InstalledGame(
                    name=name,
                    system=sys_id,
                    path=path,
                    paths=members,
                    size=sum(_tree_size(m) for m in members),
                    detail=f"{folder_name}/ {serial}".strip(),
                    issues=issues,
                )
            )
    warnings = []
    if any(g.system == "PS1" for g in games) and not pops_has_elf:
        warnings.append(
            "POPS/ has no POPSTARTER.ELF — PS1 games can't launch until it is added."
        )
    return DeviceScan(LAYOUT_OPL, root, games, warnings)


def _child_dir(root: Path, name: str) -> Path:
    try:
        for entry in root.iterdir():
            if entry.is_dir() and entry.name.lower() == name.lower():
                return entry
    except OSError:
        pass
    return root / name


def _scan_gdemu(root: Path) -> DeviceScan:
    from gdemu_menu import (
        folder_name_txt,
        folder_text_file,
        list_file_for,
        detect_menu_kind,
        numbered_folders,
        parse_list_ini,
    )

    games: list[InstalledGame] = []
    warnings: list[str] = []
    folders = numbered_folders(root)
    numbers = [int(n) for n, _f in folders]

    if int(GDEMU_MENU_FOLDER) not in numbers:
        warnings.append("No menu disc in folder 01 — GDEMU will boot straight into game 02.")
    game_numbers = [n for n in numbers if n != int(GDEMU_MENU_FOLDER)]
    expected = list(range(int(GDEMU_MENU_FOLDER) + 1, int(GDEMU_MENU_FOLDER) + 1 + len(game_numbers)))
    if game_numbers != expected:
        warnings.append("Folder numbers have gaps or don't start at 02 — Repair renumbers them.")
    width_bad = [n for n, f in folders if f.name != _gdemu_name(n)]
    if width_bad:
        warnings.append("Some folder names aren't zero-padded (02, not 2) — Repair renames them.")
    if any(p.is_dir() for p in root.glob(f"{GDEMU_SORT_TMP_PREFIX}*")):
        warnings.append("An interrupted sort left folders behind — Repair recovers them.")

    kind = detect_menu_kind(root)
    listed = parse_list_ini(root / list_file_for(kind))

    labels: list[str] = []
    for number, folder in folders:
        is_menu = int(number) == int(GDEMU_MENU_FOLDER)
        label = folder_name_txt(folder)
        files = _files(folder)
        lower = {p.name.lower() for p in files}
        images = [p for p in files if p.suffix.lower() in {".gdi", ".cdi", ".chd", ".iso", ".cue"}]
        issues: list[str] = []
        serial = folder_text_file(folder, "serial.txt")
        if not is_menu:
            if not label:
                issues.append("no name.txt")
            if not images:
                issues.append("no disc image")
            elif any(p.suffix.lower() == ".chd" for p in images):
                issues.append("CHD image — GDEMU can't read CHD")
            elif "disc.gdi" not in lower and "disc.cdi" not in lower:
                issues.append("image not named disc.gdi / disc.cdi")
            if len([p for p in images if p.suffix.lower() in {".gdi", ".cdi", ".chd"}]) > 1:
                issues.append("more than one disc image")
            if any(" " in p.name for p in files if p.suffix.lower() in {".bin", ".raw"}):
                issues.append("track names contain spaces")
            entry = listed.get(number)
            if label and (entry is None or entry.name != label):
                issues.append("menu list out of date")
            if label:
                labels.append(label)
        fmt = ", ".join(sorted({p.suffix.lstrip(".").upper() for p in images})) or "?"
        games.append(
            InstalledGame(
                name=label or ("Menu disc" if is_menu else f"(folder {number})"),
                system="DC",
                path=folder,
                paths=[folder],
                size=_tree_size(folder),
                detail=f"{number}  {fmt}" + (f"  {serial}" if serial else ""),
                issues=issues,
                is_menu=is_menu,
            )
        )
    if labels and labels != sorted(labels, key=lambda s: (s.casefold(), s)):
        warnings.append("Games aren't in A–Z order (folder order is menu order) — Sort A–Z fixes it.")
    if any("menu list out of date" in g.issues for g in games):
        warnings.append("The menu's game list doesn't match the card — Rebuild Menu fixes it.")
    return DeviceScan(LAYOUT_GDEMU, root, games, warnings)


def _gdemu_name(number: str) -> str:
    from rom_installer import gdemu_folder_name

    return gdemu_folder_name(int(number))


# ── editing ────────────────────────────────────────────────────────────────


def delete_games(scan: DeviceScan, games: list[InstalledGame]) -> list[str]:
    """Remove ``games`` from the device.  Returns a log of what happened.

    On a GDEMU card the remaining folders are renumbered to close the gaps and
    the menu list is rebuilt, so the card still boots into a correct menu.
    """
    log: list[str] = []
    for game in games:
        if game.is_menu:
            log.append(f"Skipped {game.name}: the menu disc is never deleted.")
            continue
        for path in game.paths:
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                elif path.exists():
                    path.unlink()
                log.append(f"Deleted {path}")
            except OSError as exc:
                log.append(f"FAILED to delete {path}: {exc}")
    if scan.layout == LAYOUT_GDEMU:
        log.extend(_gdemu_after_change(scan.root, renumber=True))
    return log


def rename_game(scan: DeviceScan, game: InstalledGame, new_name: str) -> list[str]:
    """Give ``game`` a new display name, the way its device stores names."""
    new_name = re.sub(r"\s+", " ", str(new_name or "")).strip()
    if not new_name:
        raise ValueError("The new name is empty.")
    if game.is_menu:
        raise ValueError("The menu disc can't be renamed.")
    if scan.layout == LAYOUT_GDEMU:
        return _rename_gdemu(scan.root, game, new_name)
    if scan.layout == LAYOUT_OPL:
        return _rename_opl(scan.root, game, new_name)
    if scan.layout == LAYOUT_PSIO and game.path.is_dir():
        return _rename_psio_folder(game, new_name)
    if game.path.is_dir():
        target = game.path.with_name(safe_folder_name(new_name))
        _check_free(target, game.path)
        game.path.rename(target)
        return [f"Renamed {game.path.name} -> {target.name}"]
    return _rename_file_game(game, new_name)


def _check_free(target: Path, own: Path) -> None:
    if target.exists() and target.resolve() != own.resolve():
        raise ValueError(f"{target.name} already exists.")


def _clean_file_stem(name: str) -> str:
    text = _ILLEGAL_RE.sub("_", name).strip(" .")
    return text or "game"


def _rename_file_game(game: InstalledGame, new_name: str) -> list[str]:
    """Rename a loose ROM or a sheet set, keeping every member on the new stem
    and rewriting the sheets that point at renamed files."""
    old_stem = game.path.stem
    new_stem = _clean_file_stem(new_name)
    if new_stem == old_stem:
        return []
    moves: list[tuple[Path, Path]] = []
    for member in game.paths:
        name = member.name
        # Members on the old stem follow it ("Game (Track 2).bin" too); track
        # files named apart from the sheet ("Track 01.bin") keep their names.
        if name.startswith(old_stem):
            new_member = member.with_name(new_stem + name[len(old_stem):])
        else:
            new_member = member
        if new_member != member:
            _check_free(new_member, member)
            moves.append((member, new_member))
    # Saves beside the ROM keep following it.
    for sib in _files(game.path.parent):
        if sib.suffix.lower() in SAVE_EXTENSIONS and sib.stem == old_stem:
            target = sib.with_name(new_stem + sib.suffix)
            if not target.exists():
                moves.append((sib, target))
    renamed = {old.name: new.name for old, new in moves}
    log: list[str] = []
    for old, new in moves:
        old.rename(new)
        log.append(f"Renamed {old.name} -> {new.name}")
    # Rewrite sheet references to the new member names.
    for _old, new in moves:
        if new.suffix.lower() in SHEET_EXTENSIONS:
            _rewrite_sheet(new, renamed)
    for member in game.paths:
        if member.suffix.lower() in SHEET_EXTENSIONS and member.exists():
            _rewrite_sheet(member, renamed)
    return log


def _rewrite_sheet(sheet: Path, renamed: dict[str, str]) -> None:
    if not renamed or sheet.suffix.lower() == ".ccd":
        return
    try:
        raw = sheet.read_bytes()
    except OSError:
        return
    text = raw.decode("utf-8", errors="surrogateescape")
    for old, new in renamed.items():
        # Whole file names only: "A.bin" must not match inside "BA.bin".
        pattern = r'(?<![^\s"/\\])' + re.escape(old) + r'(?=["\s]|$)'
        text = re.sub(pattern, lambda _m, n=new: n, text, flags=re.MULTILINE)
    data = text.encode("utf-8", errors="surrogateescape")
    if data != raw:
        try:
            sheet.write_bytes(data)
        except OSError:
            pass


def _rename_psio_folder(game: InstalledGame, new_name: str) -> list[str]:
    """PSIO: rename the folder, and a single-disc pair inside it, within the
    60-char ASCII limit."""
    log: list[str] = []
    folder = game.path
    bins = [p for p in _files(folder) if p.suffix.lower() == ".bin"]
    if len(bins) == 1:
        stem = bins[0].stem
        new_stem = psio_safe_name(new_name, reserve=4)
        if new_stem != stem:
            for ext in (".bin", ".cu2", ".BIN", ".CU2"):
                src = folder / f"{stem}{ext}"
                if src.exists():
                    dst = folder / f"{new_stem}{ext.lower()}"
                    _check_free(dst, src)
                    src.rename(dst)
                    log.append(f"Renamed {src.name} -> {dst.name}")
    target = folder.with_name(psio_safe_name(new_name))
    if target != folder:
        _check_free(target, folder)
        folder.rename(target)
        log.append(f"Renamed {folder.name}/ -> {target.name}/")
    return log


def _rename_opl(root: Path, game: InstalledGame, new_name: str) -> list[str]:
    path = game.path
    match = _OPL_SERIAL_PREFIX_RE.match(path.stem)
    prefix = path.stem[: match.end()] if match else ""
    target = path.with_name(f"{prefix}{clean_opl_name(new_name)}{path.suffix}")
    if target == path:
        return []
    _check_free(target, path)
    log: list[str] = []
    old_app = _child_dir(root, "APPS") / path.stem
    path.rename(target)
    log.append(f"Renamed {path.name} -> {target.name}")
    if target.suffix.lower() == ".vcd":
        # The launcher is matched to the VCD by name: rebuild it.
        if old_app.is_dir():
            shutil.rmtree(old_app, ignore_errors=True)
        made = _install_popstarter_app(target, new_name)
        if made:
            log.append(f"Rebuilt POPStarter launcher in APPS/{target.stem}/")
        else:
            log.append("No POPSTARTER.ELF in POPS/ — launcher not rebuilt.")
    return log


def _rename_gdemu(root: Path, game: InstalledGame, new_name: str) -> list[str]:
    """GDEMU names live in ``name.txt``; the menu list is rebuilt from it."""
    try:
        (game.path / "name.txt").write_text(new_name, encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Couldn't write name.txt: {exc}") from exc
    log = [f"{game.path.name}/name.txt = {new_name}"]
    log.extend(_gdemu_after_change(root, renumber=False))
    return log


def _gdemu_after_change(root: Path, renumber: bool) -> list[str]:
    from gdemu_menu import update_card_menu

    log: list[str] = []
    if renumber:
        for old, new in renumber_gdemu_folders(root):
            log.append(f"Renumbered {old} -> {new}")
    result = update_card_menu(root) or {}
    if result.get("patched"):
        log.append(f"Menu list rebuilt ({len(result.get('entries') or [])} games).")
    elif result.get("error"):
        log.append(f"Menu list NOT patched into the menu disc: {result['error']}")
    return log


def sort_gdemu(scan: DeviceScan) -> list[str]:
    log = [f"Moved {old} -> {new}" for old, new in sort_gdemu_folders(scan.root)]
    log.extend(_gdemu_after_change(scan.root, renumber=False))
    return log


def rebuild_gdemu_menu(scan: DeviceScan) -> list[str]:
    return _gdemu_after_change(scan.root, renumber=False)


def gdemu_normalized_names(scan: DeviceScan, games: list[InstalledGame]) -> dict[str, str]:
    """``{folder path: DAT name}`` for GDEMU games the Dreamcast DAT can name.

    The serial comes from the disc header (or the ``serial.txt`` cache); games
    whose serial isn't in the DAT, or that already carry the DAT name, are left
    out.
    """
    from dreamcast import game_name_for_serial
    from dreamcast_ipbin import read_folder_ip_bin
    from gdemu_menu import folder_text_file

    names: dict[str, str] = {}
    for game in games:
        if game.is_menu:
            continue
        serial = folder_text_file(game.path, "serial.txt")
        if not serial:
            ip = read_folder_ip_bin(game.path)
            serial = ip.product if ip is not None else ""
        canonical = game_name_for_serial(serial) if serial else ""
        if canonical and canonical != game.name:
            names[str(game.path)] = canonical
    return names


def apply_gdemu_names(scan: DeviceScan, names: dict[str, str]) -> list[str]:
    log: list[str] = []
    for folder, name in names.items():
        try:
            (Path(folder) / "name.txt").write_text(name, encoding="utf-8")
            log.append(f"{Path(folder).name}/name.txt = {name}")
        except OSError as exc:
            log.append(f"FAILED {folder}: {exc}")
    if names:
        log.extend(_gdemu_after_change(scan.root, renumber=False))
    return log


def suggested_rename(scan: DeviceScan, game: InstalledGame) -> str:
    """Starting text for the rename box."""
    if scan.layout == LAYOUT_OPL:
        return _opl_display_from_vcd(game.path)
    return game.name
