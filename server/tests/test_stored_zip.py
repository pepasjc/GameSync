"""stored_zip streams a STORED ZIP that zipfile reads back byte for byte."""

import io
import zipfile

from app.services import stored_zip


def _build(tmp_path, sizes):
    members = []
    for i, size in enumerate(sizes):
        path = tmp_path / f"f{i}.bin"
        path.write_bytes(bytes((i + j) % 251 for j in range(size)))
        members.append(stored_zip.file_member(f"Game (Disc {i + 1}).bin", path))
    members.append(stored_zip.bytes_member("MULTIDISC.LST", b"a.bin\r\nb.bin\r\n"))
    return members


def test_stream_is_a_valid_zip_of_the_advertised_length(tmp_path):
    members = _build(tmp_path, [0, 1, 3_000_000])
    data = b"".join(stored_zip.stream(members))

    assert len(data) == stored_zip.total_size(members)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert zf.testzip() is None  # every CRC checks out
        assert zf.namelist() == [m.name for m in members]
        for m in members:
            info = zf.getinfo(m.name)
            assert info.compress_type == zipfile.ZIP_STORED
            expected = m.data if m.data is not None else m.path.read_bytes()
            assert zf.read(m.name) == expected


def test_fits_rejects_sets_past_4gib_and_non_ascii_names():
    big = stored_zip.Member("a.bin", 0xFFFFFFF0, 0, data=b"")
    assert not stored_zip.fits([big])
    assert not stored_zip.fits([stored_zip.bytes_member("Pokémon.bin", b"x")])
    assert stored_zip.fits([stored_zip.bytes_member("ok.bin", b"x")])
