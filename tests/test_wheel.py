import io
import stat
import unicodedata
import urllib.error
import urllib.request
import zipfile
from email.message import Message

import pytest
from conftest import (
    DEMO,
    INDEX,
    REGISTRY,
    Response,
    archive,
    make_wheel,
    record_hash,
    sha256,
)

from uvpatch import wheel as wheels
from uvpatch.project import Locked
from uvpatch.wheel import (
    HttpsOnly,
    WheelError,
    build,
    fetch,
    listing,
    open_wheel,
    set_version,
    unpack,
)


def locked(data, filename="demo-1.0-py3-none-any.whl", name="demo"):
    return Locked(name, "1.0", filename, REGISTRY, sha256(data), f"{INDEX}/{filename}")


def with_record(entries, dist_info="demo-1.0.dist-info"):
    """`entries` plus a RECORD that lists every one of them correctly."""
    lines = [f"{getattr(n, 'filename', n)},{record_hash(d)},{len(d)}" for n, d in entries]
    record = ("\n".join([*lines, f"{dist_info}/RECORD,,"]) + "\n").encode()
    return archive([*entries, (f"{dist_info}/RECORD", record)])


GOLDEN = "42398ea4802b2cf5f47726da83b4d45bc25dfb6d5d6930d9dcf91255a26382d9"  # the build of make_wheel(), with any Python
METADATA = ("demo-1.0.dist-info/METADATA", b"Name: demo\nVersion: 1.0\n")
WHEEL = ("demo-1.0.dist-info/WHEEL", b"Root-Is-Purelib: true\n")


@pytest.mark.parametrize(
    "name", ["demo/./x.py", "demo//x.py", "demo/\x1b[2Jx.py", "demo/x.py\n", "./x.py", "demo/../"]
)
def test_unsafe_names_are_refused(name):
    with pytest.raises(WheelError, match="unsafe file name"):
        unpack(archive([(name, b"")]))


def test_a_file_and_a_folder_one_file_system_stores_as_one_are_refused():
    with pytest.raises(
        WheelError, match="demo/data is in the wheel both as a file and as a folder"
    ):
        unpack(archive([("demo/data", b""), ("demo/DATA/y.py", b"")]))


def test_names_one_file_system_stores_as_one_are_refused():
    composed = unicodedata.normalize("NFC", "demo/café.py")
    decomposed = unicodedata.normalize("NFD", composed)
    with pytest.raises(WheelError, match="is in the wheel twice"):
        unpack(archive([(composed, b""), (decomposed, b"")]))


def test_size_limits(monkeypatch, index):
    monkeypatch.setattr(wheels, "MAX_UNPACKED", 10)
    with pytest.raises(WheelError, match="unpacks to more than"):
        unpack(archive([("a", b"12345"), ("b", b"123456")]))
    filename, data = make_wheel()
    index.add(filename, data)
    monkeypatch.setattr(wheels, "MAX_DOWNLOAD", len(data) - 1)
    with pytest.raises(WheelError, match="is larger than"):
        fetch(locked(data))


def test_record_must_use_a_strong_hash():
    weak = b"demo/x.py,md5=abc,1\n"
    data = archive([("demo/x.py", b"x"), METADATA, WHEEL, ("demo-1.0.dist-info/RECORD", weak)])
    with pytest.raises(WheelError, match="demo/x.py has no sha256 hash"):
        open_wheel(data, locked(data))


def test_signatures_are_dropped_and_data_folders_renamed():
    script = zipfile.ZipInfo("demo-1.0.data/scripts/demo")
    script.external_attr = (stat.S_IFREG | 0o755) << 16
    entries = [
        ("demo/x.py", b"x = 1\n"),
        (script, b"#!python\n"),
        METADATA,
        WHEEL,
        ("demo-1.0.dist-info/RECORD.jws", b"{}"),
    ]
    data = with_record(entries)
    original = open_wheel(data, locked(data))
    assert "demo-1.0.dist-info/RECORD.jws" not in original.files
    with zipfile.ZipFile(io.BytesIO(build(original, original.files))) as zf:
        assert zf.namelist() == [
            "demo/x.py",
            "demo-1.0+patched.data/scripts/demo",
            "demo-1.0+patched.dist-info/METADATA",
            "demo-1.0+patched.dist-info/WHEEL",
            "demo-1.0+patched.dist-info/RECORD",
        ]
        modes = {info.filename: stat.S_IMODE(info.external_attr >> 16) for info in zf.infolist()}
    assert modes["demo-1.0+patched.data/scripts/demo"] == 0o755
    assert modes["demo/x.py"] == 0o644


def test_builds_are_the_same_bytes_with_every_python():
    _, data = make_wheel()
    original = open_wheel(data, locked(data))
    built = build(original, original.files)
    with zipfile.ZipFile(io.BytesIO(built)) as zf:
        assert {info.compress_type for info in zf.infolist()} == {zipfile.ZIP_STORED}
    assert sha256(built) == GOLDEN


@pytest.mark.parametrize(
    ("name", "added"),
    [
        ("Demo/greet.py", b"x = 1\n"),  # only the case differs
        ("demo-1.0+patched.dist-info/METADATA", b"Version: 2\n"),  # the renamed folder's file
        ("demo-1.0+patched.dist-info/RECORD", b""),
        (unicodedata.normalize("NFD", "demo/caf\u00e9.py"), b""),
    ],
)
def test_a_build_refuses_names_that_one_file_system_stores_as_one(name, added):
    _, data = make_wheel(files={**DEMO, unicodedata.normalize("NFC", "demo/caf\u00e9.py"): b""})
    original = open_wheel(data, locked(data))
    with pytest.raises(WheelError, match="is in the wheel twice"):
        build(original, {**original.files, name: added})


def test_listing_reads_html_pages_and_resolves_relative_links(index):
    page = (
        '<a href="../../files/demo-1.0-py3-none-any.whl#sha256=abc">demo</a>'
        '<a href="https://files.example.test/demo-1.0.tar.gz">no hash</a>'
    )
    index.page = lambda name: Response(page.encode(), kind="text/html; charset=utf-8")
    assert listing(REGISTRY, "demo") == {
        ("demo-1.0-py3-none-any.whl", "abc"): "https://pypi.org/files/demo-1.0-py3-none-any.whl",
        ("demo-1.0.tar.gz", ""): "https://files.example.test/demo-1.0.tar.gz",
    }


def test_listing_refuses_a_page_it_cannot_read(index):
    index.page = lambda name: Response(b"{}", kind="application/vnd.pypi.simple.v1+json")
    with pytest.raises(WheelError, match="cannot read the page of demo on the index"):
        listing(REGISTRY, "demo")


def test_a_record_that_a_patch_adds_is_left_out():
    _, data = make_wheel()
    original = open_wheel(data, locked(data))
    built = build(original, {**original.files, "demo-1.0.dist-info/RECORD": b"junk"})
    assert unpack(built)[0]["demo-1.0+patched.dist-info/RECORD"] != b"junk"


@pytest.mark.parametrize("folder", ["demo-2.0.dist-info", "other-1.0.dist-info"])
def test_the_dist_info_folder_must_be_for_this_package_and_version(folder):
    data = with_record(
        [("demo/x.py", b""), (f"{folder}/METADATA", b""), (f"{folder}/WHEEL", WHEEL[1])], folder
    )
    with pytest.raises(WheelError, match="should have one folder demo-1.0.dist-info"):
        open_wheel(data, locked(data))


def test_redirects_only_to_https():
    request = urllib.request.Request("https://files.example.test/x.whl")
    with pytest.raises(urllib.error.URLError, match="not https"):
        HttpsOnly().redirect_request(
            request, None, 302, "Found", Message(), "http://example.test/x.whl"
        )
    moved = HttpsOnly().redirect_request(
        request, None, 302, "Found", Message(), "https://example.test/x"
    )
    assert moved and moved.full_url == "https://example.test/x"


def test_a_download_has_a_deadline(monkeypatch, index):
    filename, data = make_wheel()
    index.add(filename, data)
    monkeypatch.setattr(wheels, "DEADLINE", -1)
    with pytest.raises(WheelError, match="took longer than -1 seconds"):
        fetch(locked(data))


def test_an_odd_content_length_is_ignored(index):
    filename, data = make_wheel()
    index.add(filename, data)
    index.length = "\u00b2"  # a digit to str.isdigit, but not a number
    assert fetch(locked(data)) == data


def test_dist_info_folder_may_differ_in_case_from_the_file_name():
    entries = [("Demo/x.py", b""), ("Demo-1.0.dist-info/METADATA", METADATA[1]), WHEEL]
    entries[2] = ("Demo-1.0.dist-info/WHEEL", WHEEL[1])
    data = with_record(entries, "Demo-1.0.dist-info")
    original = open_wheel(data, locked(data))
    with zipfile.ZipFile(io.BytesIO(build(original, original.files))) as zf:
        assert "Demo-1.0+patched.dist-info/RECORD" in zf.namelist()


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (
            b"Name: demo\nVersion: 1.0\n\nVersion: in the body\n",
            b"Name: demo\nVersion: 2\n\nVersion: in the body\n",
        ),
        (b"Name: demo\r\nversion: 1.0\r\n", b"Name: demo\r\nVersion: 2\r\n"),
        (
            b"Name: demo\r\nVersion: 1.0\r\n\r\nVersion: 0.9 fixed things\r\n",
            b"Name: demo\r\nVersion: 2\r\n\r\nVersion: 0.9 fixed things\r\n",
        ),
    ],
)
def test_set_version(metadata, expected):
    assert set_version(metadata, "2") == expected


@pytest.mark.parametrize("metadata", [b"Name: demo\n", b"Version: 1\nVersion: 2\n"])
def test_set_version_needs_one_version_header(metadata):
    with pytest.raises(WheelError, match="exactly one Version header"):
        set_version(metadata, "2")


def test_a_patch_that_removes_metadata_is_refused():
    _, data = make_wheel()
    original = open_wheel(data, locked(data))
    files = {k: v for k, v in original.files.items() if not k.endswith("/METADATA")}
    with pytest.raises(WheelError, match="removes demo-1.0.dist-info/METADATA"):
        build(original, files)


def test_unpack_keeps_the_files_of_a_wheel():
    _, data = make_wheel()
    files, modes = unpack(data)
    assert {k: v for k, v in files.items() if k in DEMO} == DEMO
    assert set(modes.values()) == {0o644}
