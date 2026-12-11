from pathlib import Path

import pytest

import rom_manager as rm


def _profile(root: Path, device_type: str, system: str = "") -> dict:
    return {"name": device_type, "device_type": device_type, "path": str(root), "system": system}


def _write(path: Path, data: str | bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def _by_name(scan: rm.DeviceScan) -> dict[str, rm.InstalledGame]:
    return {g.name: g for g in scan.games}


# ── generic layout ──────────────────────────────────────────────────────


def test_generic_scan_groups_sheets_companions_and_folders(tmp_path):
    _write(tmp_path / "Game A (USA).cue", 'FILE "Game A (USA) (Track 1).bin" BINARY\n'
                                          'FILE "Game A (USA) (Track 2).bin" BINARY\n')
    _write(tmp_path / "Game A (USA) (Track 1).bin")
    _write(tmp_path / "Game A (USA) (Track 2).bin")
    _write(tmp_path / "Zelda.sfc")
    _write(tmp_path / "Zelda.msu")
    _write(tmp_path / "Zelda-1.pcm")
    _write(tmp_path / "Zelda.srm")
    _write(tmp_path / "Pack" / "game.md")
    _write(tmp_path / "SAVE" / "Zelda.sav")
    _write(tmp_path / "notes.txt")

    games = _by_name(rm.scan_device(_profile(tmp_path, "Everdrive", "SNES"), "SNES"))

    assert set(games) == {"Game A (USA)", "Zelda", "Pack"}
    assert len(games["Game A (USA)"].paths) == 3
    zelda = {p.name for p in games["Zelda"].paths}
    assert zelda == {"Zelda.sfc", "Zelda.msu", "Zelda-1.pcm"}  # never the save


def test_rename_file_game_moves_tracks_rewrites_sheet_and_keeps_save(tmp_path):
    _write(tmp_path / "Old.cue", 'FILE "Old.bin" BINARY\n')
    _write(tmp_path / "Old.bin")
    _write(tmp_path / "Old.srm")
    scan = rm.scan_device(_profile(tmp_path, "Generic"), "PS1")

    rm.rename_game(scan, _by_name(scan)["Old"], "New Name")

    assert (tmp_path / "New Name.cue").read_text() == 'FILE "New Name.bin" BINARY\n'
    assert (tmp_path / "New Name.bin").exists()
    assert (tmp_path / "New Name.srm").exists()
    assert not (tmp_path / "Old.bin").exists()


def test_sheet_rewrite_matches_whole_file_names_only(tmp_path):
    sheet = _write(tmp_path / "x.cue", 'FILE "BA.bin" BINARY\nFILE "A.bin" BINARY\n')
    rm._rewrite_sheet(sheet, {"A.bin": "C.bin"})
    assert sheet.read_text() == 'FILE "BA.bin" BINARY\nFILE "C.bin" BINARY\n'


def test_rename_refuses_to_overwrite(tmp_path):
    _write(tmp_path / "A.gba")
    _write(tmp_path / "B.gba")
    scan = rm.scan_device(_profile(tmp_path, "Generic"), "GBA")
    with pytest.raises(ValueError):
        rm.rename_game(scan, _by_name(scan)["A"], "B")
    assert (tmp_path / "A.gba").exists()


def test_delete_removes_every_member(tmp_path):
    _write(tmp_path / "G.cue", 'FILE "G.bin" BINARY\n')
    _write(tmp_path / "G.bin")
    _write(tmp_path / "Folder Game" / "disc.iso")
    scan = rm.scan_device(_profile(tmp_path, "Generic"), "PS1")
    rm.delete_games(scan, scan.games)
    assert list(tmp_path.iterdir()) == []


def test_mister_network_profile_is_refused(tmp_path):
    profile = _profile(tmp_path, "MiSTer", "SNES")
    profile["mister_target"] = "sd"
    with pytest.raises(ValueError, match="network"):
        rm.scan_device(profile, "SNES")


# ── PSIO ────────────────────────────────────────────────────────────────


def test_psio_scan_flags_what_the_menu_rejects(tmp_path):
    long_name = "L" * 70
    _write(tmp_path / long_name / "game.bin")
    _write(tmp_path / long_name / "game.cu2")
    _write(tmp_path / "No Cu2" / "game.bin")
    _write(tmp_path / "Two Discs" / "d1.bin")
    _write(tmp_path / "Two Discs" / "d1.cu2")
    _write(tmp_path / "Two Discs" / "d2.bin")
    _write(tmp_path / "Two Discs" / "d2.cu2")
    _write(tmp_path / "Fine" / "Fine.bin")
    _write(tmp_path / "Fine" / "Fine.cu2")

    scan = rm.scan_device(_profile(tmp_path, "PSIO", "PS1"), "PS1")
    games = _by_name(scan)

    assert any("over 60" in i for i in games[long_name].issues)
    assert any("no .cu2" in i for i in games["No Cu2"].issues)
    assert any("MULTIDISC" in i for i in games["Two Discs"].issues)
    assert games["Fine"].issues == []
    assert scan.warnings


def test_psio_rename_renames_folder_and_single_pair(tmp_path):
    _write(tmp_path / "Old" / "Old.bin")
    _write(tmp_path / "Old" / "Old.cu2")
    scan = rm.scan_device(_profile(tmp_path, "PSIO", "PS1"), "PS1")
    rm.rename_game(scan, _by_name(scan)["Old"], "Café Game")
    assert (tmp_path / "Cafe Game" / "Cafe Game.bin").exists()
    assert (tmp_path / "Cafe Game" / "Cafe Game.cu2").exists()


# ── OPL ─────────────────────────────────────────────────────────────────


def test_opl_vcd_carries_its_launcher_and_rename_keeps_serial(tmp_path):
    _write(tmp_path / "POPS" / "POPSTARTER.ELF", b"elf")
    vcd = _write(tmp_path / "POPS" / "SLUS_012.34.Old Name.VCD")
    _write(tmp_path / "APPS" / vcd.stem / f"XX.{vcd.stem}.ELF")
    _write(tmp_path / "DVD" / "Bare Game.iso")
    profile = _profile(tmp_path, "OPL")

    ps1 = rm.scan_device(profile, "PS1")
    game = _by_name(ps1)["Old Name"]
    assert len(game.paths) == 2 and game.issues == []
    assert any("serial" in i for i in _by_name(rm.scan_device(profile, "PS2"))["Bare Game"].issues)

    rm.rename_game(ps1, game, "New Name")
    assert (tmp_path / "POPS" / "SLUS_012.34.New Name.VCD").exists()
    assert (tmp_path / "APPS" / "SLUS_012.34.New Name" / "title.cfg").exists()
    assert not (tmp_path / "APPS" / vcd.stem).exists()


def test_opl_delete_removes_the_launcher_too(tmp_path):
    vcd = _write(tmp_path / "POPS" / "SLUS_012.34.Game.VCD")
    _write(tmp_path / "APPS" / vcd.stem / "title.cfg")
    scan = rm.scan_device(_profile(tmp_path, "OPL"), "PS1")
    rm.delete_games(scan, scan.games)
    assert not vcd.exists()
    assert not (tmp_path / "APPS" / vcd.stem).exists()


# ── GDEMU ───────────────────────────────────────────────────────────────


def _gdemu_game(root: Path, number: str, name: str, image: str = "disc.gdi") -> Path:
    folder = root / number
    _write(folder / image, "1\n1 0 4 2352 track01.bin 0\n")
    _write(folder / "track01.bin")
    _write(folder / "name.txt", name)
    return folder


def test_gdemu_scan_reports_card_and_game_problems(tmp_path):
    _gdemu_game(tmp_path, "02", "Zeta")
    _gdemu_game(tmp_path, "03", "Alpha", image="game.chd")
    _gdemu_game(tmp_path, "05", "Beta")

    scan = rm.scan_device(_profile(tmp_path, "GDEMU", "DC"), "DC")
    text = " ".join(scan.warnings)

    assert "folder 01" in text
    assert "gaps" in text
    assert "A–Z" in text
    assert any("CHD" in i for i in _by_name(scan)["Alpha"].issues)


def test_gdemu_delete_closes_the_gap_and_keeps_order(tmp_path):
    _write(tmp_path / "01" / "menu.gdi")
    _gdemu_game(tmp_path, "02", "Zeta")
    _gdemu_game(tmp_path, "03", "Alpha")
    _gdemu_game(tmp_path, "04", "Beta")
    scan = rm.scan_device(_profile(tmp_path, "GDEMU", "DC"), "DC")

    rm.delete_games(scan, [_by_name(scan)["Alpha"]])

    names = {p.name: (p / "name.txt").read_text() for p in tmp_path.iterdir() if p.name != "01" and p.is_dir()}
    assert names == {"02": "Zeta", "03": "Beta"}
    assert (tmp_path / "01").is_dir()


def test_gdemu_menu_disc_is_never_deleted(tmp_path):
    _write(tmp_path / "01" / "menu.gdi")
    scan = rm.scan_device(_profile(tmp_path, "GDEMU", "DC"), "DC")
    menu = [g for g in scan.games if g.is_menu]
    assert menu
    rm.delete_games(scan, menu)
    assert (tmp_path / "01" / "menu.gdi").exists()


def test_gdemu_rename_writes_name_txt(tmp_path):
    folder = _gdemu_game(tmp_path, "02", "Old")
    scan = rm.scan_device(_profile(tmp_path, "GDEMU", "DC"), "DC")
    rm.rename_game(scan, _by_name(scan)["Old"], "New Title")
    assert (folder / "name.txt").read_text() == "New Title"
