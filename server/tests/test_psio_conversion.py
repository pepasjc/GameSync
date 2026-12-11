"""PSIO output: discs convert side by side, the result is cached as a folder
(no ZIP copy of the BINs) and every later request streams it with a
Content-Length, without running chdman again."""

import io
import threading
import time
import zipfile

from app.config import settings
from app.routes import roms as roms_mod

SECTORS = 300


class _Entry:
    def __init__(self, rom_id, n, ext):
        stem = f"Some Game (USA) (Disc {n}) [Restored]"
        self.rom_id = rom_id
        self.title_id = "SLUS00001"
        self.system = "PS1"
        self.name = stem
        self.filename = f"{stem}.{ext}"
        self.path = f"psx/{stem}.{ext}"
        self.is_bundle = False


def _catalog(monkeypatch, entries):
    class _Catalog:
        def get(self, rid):
            return next((e for e in entries if e.rom_id == rid), None)

        def list_all(self):
            return entries

    monkeypatch.setattr(roms_mod.rom_scanner, "get", lambda: _Catalog())


def _fake_chdman(monkeypatch):
    """chdman extractcd stand-in: writes a CUE + BIN, tracks overlap."""
    state = {"calls": 0, "running": 0, "peak": 0}
    lock = threading.Lock()
    real_run = roms_mod.subprocess.run

    def run(cmd, *args, **kwargs):
        if not cmd or cmd[0] != "chdman":
            return real_run(cmd, *args, **kwargs)
        with lock:
            state["calls"] += 1
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
        try:
            time.sleep(0.3)
            cue = roms_mod.Path(cmd[cmd.index("-o") + 1])
            bin_path = cue.with_suffix(".bin")
            bin_path.write_bytes(b"\x01" * 2352 * SECTORS)
            cue.write_text(
                f'FILE "{bin_path.name}" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
                encoding="utf-8",
            )
            return roms_mod.subprocess.CompletedProcess(cmd, 0, "", "")
        finally:
            with lock:
                state["running"] -= 1

    monkeypatch.setattr(roms_mod.subprocess, "run", run)
    monkeypatch.setattr(roms_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    return state


def _setup(tmp_path, monkeypatch, ext):
    roms = tmp_path / "roms"
    (roms / "psx").mkdir(parents=True)
    monkeypatch.setattr(settings, "rom_dir", roms)
    monkeypatch.setattr(settings, "tmp_dir", tmp_path / "conv")
    entries = [_Entry("SLUS00001", 1, ext), _Entry("SLUS00001__d2", 2, ext)]
    _catalog(monkeypatch, entries)
    return roms


def _names(content):
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        assert zf.testzip() is None
        return sorted(zf.namelist())


def test_chd_set_converts_in_parallel_once_and_streams_from_cache(
    tmp_path, client, auth_headers, monkeypatch
):
    roms = _setup(tmp_path, monkeypatch, "chd")
    for n in (1, 2):
        (roms / "psx" / f"Some Game (USA) (Disc {n}) [Restored].chd").write_bytes(b"chd")
    state = _fake_chdman(monkeypatch)

    first = client.get("/api/v1/roms/SLUS00001?extract=psio", headers=auth_headers)
    assert first.status_code == 200, first.content
    assert int(first.headers["content-length"]) == len(first.content)
    assert _names(first.content) == [
        "MULTIDISC.LST",
        "Some Game (USA) (Disc 1).bin",
        "Some Game (USA) (Disc 1).cu2",
        "Some Game (USA) (Disc 2).bin",
        "Some Game (USA) (Disc 2).cu2",
    ]
    assert state["calls"] == 2
    assert state["peak"] == 2  # both discs at once

    second = client.get("/api/v1/roms/SLUS00001?extract=psio", headers=auth_headers)
    assert second.content == first.content
    assert state["calls"] == 2  # served from cache

    cache = tmp_path / "conv" / roms_mod._CACHE_DIR_NAME
    assert not list(cache.glob("*.zip"))  # no ZIP copy of the BINs
    [folder] = list(cache.glob("ps1_psio_*"))
    assert sorted(p.name for p in folder.iterdir()) == [
        "MULTIDISC.LST",
        "Some Game (USA) (Disc 1).cu2",
        "Some Game (USA) (Disc 2).cu2",
        "disc_01.bin",
        "disc_02.bin",
        "manifest.json",
    ]


def test_concurrent_requests_share_one_conversion(
    tmp_path, client, auth_headers, monkeypatch
):
    roms = _setup(tmp_path, monkeypatch, "chd")
    for n in (1, 2):
        (roms / "psx" / f"Some Game (USA) (Disc {n}) [Restored].chd").write_bytes(b"chd")
    state = _fake_chdman(monkeypatch)

    results = []

    def fetch():
        results.append(client.get("/api/v1/roms/SLUS00001?extract=psio", headers=auth_headers))

    threads = [threading.Thread(target=fetch) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert [r.status_code for r in results] == [200, 200]
    assert results[0].content == results[1].content
    assert state["calls"] == 2  # one chdman run per disc, not per request


def test_cue_bin_source_bin_is_streamed_not_copied(
    tmp_path, client, auth_headers, monkeypatch
):
    roms = _setup(tmp_path, monkeypatch, "cue")
    for n in (1, 2):
        stem = f"Some Game (USA) (Disc {n}) [Restored]"
        (roms / "psx" / f"{stem}.bin").write_bytes(bytes([n]) * 2352 * SECTORS)
        (roms / "psx" / f"{stem}.cue").write_text(
            f'FILE "{stem}.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:02:00\n',
            encoding="utf-8",
        )

    resp = client.get("/api/v1/roms/SLUS00001?extract=psio", headers=auth_headers)
    assert resp.status_code == 200, resp.content
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.read("Some Game (USA) (Disc 2).bin") == b"\x02" * 2352 * SECTORS

    [folder] = list((tmp_path / "conv" / roms_mod._CACHE_DIR_NAME).glob("ps1_psio_*"))
    assert not list(folder.glob("*.bin"))
