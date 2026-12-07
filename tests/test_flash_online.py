"""Official-release downloads: host allowlist, redirects, checksums, the catalog. Fake HTTP only."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from mtx.flash.catalog import Catalog, import_groups
from mtx.flash.fetch import Fetcher, FetchError, check_url
from mtx.flash.library import Library, LibraryError
from tests.fake_flash import (
    DL,
    TAG,
    VERSION,
    FakeTransport,
    meshtastic_esp32s3_zip,
    meshtastic_routes,
    sha256,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/meshtastic/firmware/releases",
        "https://evil.example.com/firmware.zip",
        "https://github.com.evil.example/x",
        "https://user:pw@github.com/x",
        "https://github.com:8443/x",
        "file:///etc/passwd",
    ],
)
def test_only_official_hosts_over_https(url: str) -> None:
    with pytest.raises(FetchError, match="refusing"):
        check_url(url)


async def test_every_redirect_hop_is_checked(tmp_path: Path) -> None:
    start = f"{DL}/x.zip"
    transport = FakeTransport({start: (302, b"", {"Location": "https://evil.example.com/x.zip"})})
    with pytest.raises(FetchError, match=r"evil\.example\.com is not an official release host"):
        await Fetcher(transport).download(start, tmp_path / "x.zip", expected_sha256=None)
    assert transport.requested == [start] and not (tmp_path / "x.zip").exists()


async def test_checksum_mismatch_removes_only_the_new_file(tmp_path: Path) -> None:
    url = f"{DL}/x.zip"
    transport = FakeTransport({url: (200, b"payload", {})})
    with pytest.raises(FetchError, match="sha256"):
        await Fetcher(transport).download(url, tmp_path / "x.zip", expected_sha256=sha256(b"other"))
    assert not (tmp_path / "x.zip").exists()
    keep = tmp_path / "keep.zip"
    keep.write_bytes(b"already here")
    with pytest.raises(FileExistsError):
        await Fetcher(transport).download(url, keep, expected_sha256=None)
    assert keep.read_bytes() == b"already here"


@pytest.fixture
def lib(tmp_path: Path) -> Library:
    library = Library(tmp_path / "firmware", "mtx")
    library.ensure()
    return library


async def test_catalog_downloads_verified_builds_with_offsets_from_the_partition_table(lib: Library) -> None:
    transport = FakeTransport(meshtastic_routes())
    cat = Catalog(lib, Fetcher(transport))
    releases = await cat.refresh()
    assert [r.tag for r in releases] == [TAG] and cat.latest_stable().tag == TAG
    boards = {b["board"] for b in await cat.boards(TAG)}
    assert boards == {"heltec-v3", "heltec-v4", "rak4631", "nrf52-factory-erase"}
    # Two boards from one archive share mt-esp32s3-ota.bin (a real download once collided on it).
    builds = await cat.download(TAG, ["heltec-v3", "heltec-v4", "rak4631", "nrf52-factory-erase"])
    by = {(b.board, b.variant): b for b in builds}
    heltec = by[("heltec-v3", "standard")]
    assert heltec.method == "esptool" and heltec.platform == "esp32s3"
    offsets = {f.role: f.offset for f in heltec.files}
    assert offsets == {"factory": 0, "update": 0x10000, "ota": 0x650000, "littlefs": 0x670000}
    assert heltec.source["kind"] == "official" and "sha256 matches" in heltec.source["verified"]
    assert all(f.md5 for f in heltec.files)
    assert by[("rak4631", "standard")].method == "uf2"
    assert by[("heltec-v4", "standard")].file("ota").sha256 == heltec.file("ota").sha256  # type: ignore[union-attr]
    erase = [b for b in builds if b.board == "nrf52-factory-erase"]
    assert len(erase) == 2 and all(b.variant.startswith("factory-erase-s140") for b in erase)
    for b in builds:
        assert lib.verify(b) == []
    assert not any(lib.tmp_dir.iterdir()), "scratch space must be cleaned up"
    assert all(u.startswith("https://") for u in transport.requested)


async def test_catalog_works_offline_from_its_cache(lib: Library) -> None:
    cat = Catalog(lib, Fetcher(FakeTransport(meshtastic_routes())))
    await cat.refresh()
    await cat.boards(TAG)
    offline = Catalog(lib, Fetcher(FakeTransport({})))
    assert offline.latest_stable().tag == TAG
    assert {b["board"] for b in await offline.boards(TAG)} >= {"heltec-v3"}


async def test_tampered_archive_is_refused_and_nothing_is_added(lib: Library) -> None:
    cat = Catalog(lib, Fetcher(FakeTransport(meshtastic_routes(tamper=True))))
    await cat.refresh()
    with pytest.raises(FetchError, match="sha256"):
        await cat.download(TAG, ["heltec-v3"])
    assert lib.builds() == [] and not any(lib.tmp_dir.iterdir())


async def test_unknown_board_or_release_is_refused(lib: Library) -> None:
    cat = Catalog(lib, Fetcher(FakeTransport(meshtastic_routes())))
    with pytest.raises(LibraryError, match="refresh"):
        await cat.download(TAG, ["heltec-v3"])
    await cat.refresh()
    with pytest.raises(LibraryError, match="not in"):
        await cat.download(TAG, ["not-a-board"])


def test_archive_members_with_paths_are_refused(lib: Library) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.bin", b"x")
    cat = Catalog(lib)
    with (
        lib.scratch("t") as work,
        zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf,
        pytest.raises(LibraryError),
    ):
        cat._extract(zf, "../evil.bin", work)


def test_import_groups_official_files_by_board_using_their_manifest(tmp_path: Path) -> None:
    data, files = meshtastic_esp32s3_zip()
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        meta_name = f"firmware-heltec-v3-{VERSION}.mt.json"
        (tmp_path / meta_name).write_bytes(zf.read(meta_name))
    groups = import_groups(sorted(tmp_path.iterdir()))
    (g,) = [g for g in groups if g.get("board") == "heltec-v3"]
    roles = {role: offset for _, role, offset, _ in g["files"]}
    assert roles == {"factory": 0, "update": 0x10000, "littlefs": 0x670000, "ota": 0x650000}
    assert g["manifest"] and json.dumps(g, default=str)
