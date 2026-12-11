import zipfile

import pytest

import psio_cover
import rom_installer
from psio_cover import fetch_cover as real_fetch_cover

BMP = b"BM" + b"\x00" * 100


def _disc(serial_text: bytes, offset: int = 0xC000 + 200, size: int = 0x30000) -> bytes:
    data = bytearray(size)
    data[offset : offset + len(serial_text)] = serial_text
    return bytes(data)


class _Resp:
    def __init__(self, status: int, content: bytes = b""):
        self.status_code = status
        self.content = content


@pytest.fixture
def covers(monkeypatch):
    """Fake PSIO-Library: ``covers`` maps cover id -> bytes; ``urls`` logs requests."""
    store: dict[str, bytes] = {}
    urls: list[str] = []

    def fake_get(url, timeout=None):
        urls.append(url)
        cid = url.rsplit("/", 1)[1][: -len(".bmp")]
        return _Resp(200, store[cid]) if cid in store else _Resp(404, b"<html>")

    monkeypatch.setattr(psio_cover, "fetch_cover", real_fetch_cover)
    monkeypatch.setattr(psio_cover.requests, "get", fake_get)
    return store, urls


def test_cover_id_forms():
    assert psio_cover.cover_id("SLUS01279") == "slus_012.79"
    assert psio_cover.cover_id("SLUS-01279") == "slus_012.79"
    assert psio_cover.cover_id("SLUS_012.79") == "slus_012.79"
    assert psio_cover.cover_id("GBA_some_game") == ""
    assert psio_cover.cover_id("") == ""


def test_serial_from_bin_reads_system_cnf_window_and_falls_back(tmp_path):
    near = tmp_path / "a.bin"
    near.write_bytes(_disc(b"BOOT = cdrom:\\SCUS_941.63;1"))
    assert psio_cover.serial_from_bin(near) == "scus_941.63"

    far = tmp_path / "b.bin"
    far.write_bytes(_disc(b"BOOT=cdrom:\\SLES_123.45;1", offset=0x20000))
    assert psio_cover.serial_from_bin(far) == "sles_123.45"

    none = tmp_path / "c.bin"
    none.write_bytes(bytes(0x20000))
    assert psio_cover.serial_from_bin(none) == ""


def test_cover_url_matches_psio_library():
    assert psio_cover.COVER_URL.format(cover_id="scus_941.63") == (
        "https://ncirocco.github.io/PSIO-Library/images/covers_by_id/scus_941.63.bmp"
    )


def test_install_cover_tries_bin_serial_then_catalog_id(tmp_path, covers):
    store, urls = covers
    game = tmp_path / "Grandia (USA)"
    game.mkdir()
    (game / "Grandia (USA) (Disc 1).bin").write_bytes(_disc(b"SLUS_010.92;1"))
    (game / "Grandia (USA) (Disc 2).bin").write_bytes(_disc(b"SLUS_011.58;1"))
    store["slus_011.69"] = BMP

    written = psio_cover.install_cover(game, ["SLUS01169"])

    assert written == game / "cover.bmp"
    assert written.read_bytes() == BMP
    # Disc 1's serial first, then the catalog's title id.
    assert [u.rsplit("/", 1)[1] for u in urls] == ["slus_010.92.bmp", "slus_011.69.bmp"]


def test_install_cover_keeps_existing_and_ignores_non_bmp(tmp_path, covers):
    store, urls = covers
    game = tmp_path / "Game"
    game.mkdir()
    (game / "cover.bmp").write_bytes(b"mine")
    assert psio_cover.install_cover(game, ["SLUS00001"]) is None
    assert (game / "cover.bmp").read_bytes() == b"mine"
    assert urls == []

    other = tmp_path / "Other"
    other.mkdir()
    store["slus_000.02"] = b"<html>not a bmp"
    assert psio_cover.install_cover(other, ["SLUS00002"]) is None
    assert not (other / "cover.bmp").exists()


def test_install_cover_survives_network_error(tmp_path, monkeypatch):
    def boom(url, timeout=None):
        raise psio_cover.requests.ConnectionError("offline")

    monkeypatch.setattr(psio_cover, "fetch_cover", real_fetch_cover)
    monkeypatch.setattr(psio_cover.requests, "get", boom)
    game = tmp_path / "Game"
    game.mkdir()
    assert psio_cover.install_cover(game, ["SLUS00001"]) is None


def test_psio_plan_carries_catalog_serial(tmp_path):
    profile = {"device_type": "PSIO", "path": str(tmp_path), "system": "PS1", "rom_format": "auto"}
    rom = {
        "rom_id": "SLUS00821__street_fighter_alpha_3_usa",
        "title_id": "SLUS00821",
        "system": "PS1",
        "name": "Street Fighter Alpha 3 (USA)",
        "filename": "Street Fighter Alpha 3 (USA).chd",
        "extract_formats": ["cue", "eboot", "psio"],
    }
    plan = rom_installer.build_install_plan(profile, rom, "PS1")
    assert plan.extract_format == "psio"
    assert plan.cover_serial == "SLUS00821"


def test_psio_install_writes_cover(tmp_path, monkeypatch, covers):
    store, _urls = covers
    store["slus_008.21"] = BMP
    target = tmp_path / "Street Fighter Alpha 3 (USA)"
    plan = rom_installer.InstallPlan(
        rom_id="SLUS00821__street_fighter_alpha_3_usa",
        display_name="Street Fighter Alpha 3 (USA)",
        system="PS1",
        source_filename="Street Fighter Alpha 3 (USA).chd",
        target_path=target,
        extract_format="psio",
        extract_archive=True,
        target_is_directory=True,
        cover_serial="SLUS00821",
    )

    def fake_download(_plan, tmp_path_, progress_callback=None, status_callback=None):
        with zipfile.ZipFile(tmp_path_, "w") as zf:
            zf.writestr("Street Fighter Alpha 3 (USA).bin", _disc(b"SLUS_008.21;1"))
            zf.writestr("Street Fighter Alpha 3 (USA).cu2", b"cu2")

    monkeypatch.setattr(rom_installer, "_download_rom", fake_download)
    written = rom_installer.install_rom(plan)

    assert target / "cover.bmp" in written
    assert (target / "cover.bmp").read_bytes() == BMP


def test_non_psio_install_fetches_no_cover(tmp_path, monkeypatch, covers):
    _store, urls = covers
    target = tmp_path / "Game"
    plan = rom_installer.InstallPlan(
        rom_id="x",
        display_name="Game",
        system="PS1",
        source_filename="Game.chd",
        target_path=target,
        extract_format="cue",
        extract_archive=True,
        target_is_directory=True,
    )

    def fake_download(_plan, tmp_path_, progress_callback=None, status_callback=None):
        with zipfile.ZipFile(tmp_path_, "w") as zf:
            zf.writestr("Game.bin", _disc(b"SLUS_000.01;1"))
            zf.writestr("Game.cue", b"cue")

    monkeypatch.setattr(rom_installer, "_download_rom", fake_download)
    rom_installer.install_rom(plan)
    assert urls == []
    assert not (target / "cover.bmp").exists()


def test_repair_adds_missing_covers(tmp_path, covers):
    store, _urls = covers
    store["scus_941.63"] = BMP
    profile = {"device_type": "PSIO", "path": str(tmp_path), "system": "PS1"}
    ff7 = tmp_path / "Final Fantasy VII (USA)"
    ff7.mkdir()
    (ff7 / "Final Fantasy VII (USA) (Disc 1).bin").write_bytes(_disc(b"SCUS_941.63;1"))
    unknown = tmp_path / "Homebrew"
    unknown.mkdir()
    (unknown / "Homebrew.bin").write_bytes(bytes(0x20000))

    changes = rom_installer.repair_installed_files(profile, "PS1")

    assert (str(ff7), "cover.bmp added") in changes
    assert (ff7 / "cover.bmp").read_bytes() == BMP
    assert not (unknown / "cover.bmp").exists()
