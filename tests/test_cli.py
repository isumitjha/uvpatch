import csv
import io
import os
import re
import tomllib
import urllib.error
import zipfile
from importlib.metadata import version

import pytest
from conftest import (
    DEMO,
    INDEX,
    PYPROJECT,
    REGISTRY,
    archive,
    lock_file,
    make_wheel,
    path_package,
    record_hash,
    registry_package,
    sha256,
)

from uvpatch import cli
from uvpatch.cli import main

FILENAME = "demo-1.0+patched-py3-none-any.whl"
BUILD = re.compile(r"patches/([0-9a-f]{12})/demo-1\.0\+patched-py3-none-any\.whl")


def run(project, *args):
    return main([*args, "--project", str(project)])


def edited(project, text=b'def hello():\n    return "patched"\n\n\ndef bye():\n    return "bye"\n'):
    """Edit and save demo, with greet.py replaced by `text`."""
    assert run(project, "edit", "demo") == 0
    (project / ".uvpatch/demo/demo/greet.py").write_bytes(text)
    assert run(project, "save", "demo") == 0
    return project


def built(project):
    """The build that pyproject.toml points demo to."""
    return tomllib.loads((project / "pyproject.toml").read_text())["tool"]["uv"]["sources"]["demo"][
        "path"
    ]


def new_build(out):
    """The path that apply reports it builds."""
    match = re.search(r"demo 1\.0: build (\S+)\n", out)
    assert match
    return match[1]


def builds(project):
    return sorted(path.relative_to(project).as_posix() for path in project.glob("patches/*/*.whl"))


def relock(project):
    """uv.lock as `uv lock` writes it once pyproject.toml points demo at the patched wheel."""
    path = built(project)
    lock = lock_file(path_package("demo", "1.0+patched", path, (project / path).read_bytes()))
    (project / "uv.lock").write_text(lock)


def wheel_files(path):
    with zipfile.ZipFile(path) as zf:
        return {info.filename: zf.read(info) for info in zf.infolist()}


def test_edit_unpacks_the_locked_wheel(project, index, capsys):
    assert run(project, "edit", "Demo") == 0
    folder = project / ".uvpatch/demo"
    unpacked = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    assert unpacked == {*DEMO, "demo-1.0.dist-info/METADATA", "demo-1.0.dist-info/WHEEL"}
    assert (folder / "demo/greet.py").read_bytes() == DEMO["demo/greet.py"]
    assert (project / ".uvpatch/.gitignore").read_text() == "*\n"
    assert capsys.readouterr().out.splitlines() == [
        "Unpacked demo 1.0 into .uvpatch/demo.",
        "Edit the files there, then run: uvpatch save demo",
    ]
    assert index.requests == [f"{INDEX}/demo-1.0-py3-none-any.whl"]


def test_edit_refuses_a_folder_that_is_being_edited(project, capsys):
    assert run(project, "edit", "demo") == 0
    (project / ".uvpatch/demo/demo/greet.py").write_text("# my change\n")
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    assert ".uvpatch/demo exists" in capsys.readouterr().err
    assert (project / ".uvpatch/demo/demo/greet.py").read_text() == "# my change\n"


def test_save_writes_a_patch_with_the_wheel_it_was_made_from(project, capsys):
    edited(project)
    patch = (project / "patches/demo+1.0.patch").read_text()
    _, data = make_wheel()
    assert patch == (
        "uvpatch: demo 1.0\n"
        "wheel: demo-1.0-py3-none-any.whl\n"
        "index: https://pypi.org/simple\n"
        f"sha256: {sha256(data)}\n"
        "\n"
        "--- a/demo/greet.py\n"
        "+++ b/demo/greet.py\n"
        "@@ -1,5 +1,5 @@\n"
        " def hello():\n"
        '-    return "hello"\n'
        '+    return "patched"\n'
        " \n"
        " \n"
        " def bye():\n"
    )
    out = capsys.readouterr().out
    assert "Saved patches/demo+1.0.patch (1 file changed)." in out


def test_save_without_changes_writes_nothing(project, capsys):
    assert run(project, "edit", "demo") == 0
    assert run(project, "save", "demo") == 1
    assert "No changes in .uvpatch/demo; nothing saved." in capsys.readouterr().out
    assert not (project / "patches").exists()


def test_save_needs_edit_first(project, capsys):
    with pytest.raises(SystemExit) as exit:
        run(project, "save", "demo")
    assert exit.value.code == 2
    assert "run uvpatch edit demo first" in capsys.readouterr().err


def test_apply_shows_the_changes_and_writes_nothing_without_yes(project, capsys):
    edited(project)
    before = (project / "pyproject.toml").read_bytes()
    capsys.readouterr()
    assert run(project, "apply") == 1
    out = capsys.readouterr().out
    path = new_build(out)
    assert BUILD.fullmatch(path)
    assert f'  +demo = {{ path = "{path}" }}' in out
    assert "  +[tool.uv.sources]" in out
    assert out.endswith("Run uvpatch apply --yes to write these changes.\n")
    assert (project / "pyproject.toml").read_bytes() == before
    assert builds(project) == []


def test_apply_builds_a_patched_wheel_and_adds_one_source(project):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    path = built(project)
    assert (project / "pyproject.toml").read_text() == (
        f'{PYPROJECT}\n[tool.uv.sources]\ndemo = {{ path = "{path}" }}\n'
    )
    assert path.split("/")[1] == sha256((project / path).read_bytes())[:12]
    assert builds(project) == [path]
    files = wheel_files(project / path)
    assert list(files) == [
        "demo/__init__.py",
        "demo/greet.py",
        "demo-1.0+patched.dist-info/METADATA",
        "demo-1.0+patched.dist-info/WHEEL",
        "demo-1.0+patched.dist-info/RECORD",
    ]
    assert b'return "patched"' in files["demo/greet.py"]
    assert files["demo/__init__.py"] == DEMO["demo/__init__.py"]
    assert b"\nVersion: 1.0+patched\n" in files["demo-1.0+patched.dist-info/METADATA"]
    record = list(csv.reader(io.StringIO(files["demo-1.0+patched.dist-info/RECORD"].decode())))
    assert record[-1] == ["demo-1.0+patched.dist-info/RECORD", "", ""]
    assert {row[0]: row[1:] for row in record[:-1]} == {
        name: [record_hash(data), str(len(data))]
        for name, data in files.items()
        if not name.endswith("/RECORD")
    }


def test_apply_is_idempotent(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    wheel, pyproject = project / built(project), project / "pyproject.toml"
    before = (wheel.read_bytes(), wheel.stat().st_mtime_ns, pyproject.read_bytes())
    capsys.readouterr()
    assert run(project, "apply", "--yes") == 0
    assert run(project, "apply") == 0
    relock(project)
    assert run(project, "apply") == 0
    assert capsys.readouterr().out.count("Everything is applied.") == 3
    assert (wheel.read_bytes(), wheel.stat().st_mtime_ns, pyproject.read_bytes()) == before


def test_check_passes_once_uv_lock_installs_the_patched_wheel(project, capsys):
    edited(project)
    assert run(project, "check") == 1
    assert "demo+1.0.patch is not applied; run uvpatch apply --yes" in capsys.readouterr().err
    assert run(project, "apply", "--yes") == 0
    assert run(project, "check") == 1
    assert capsys.readouterr().err == (
        f"demo 1.0: uv.lock does not install {built(project)} yet; run uv lock\n"
    )
    relock(project)
    assert run(project, "check") == 0
    _, data = make_wheel()
    assert capsys.readouterr().out.endswith(
        f"demo 1.0: patches/demo+1.0.patch applies and is installed from {built(project)}\n"
        f"  made from demo-1.0-py3-none-any.whl, sha256 {sha256(data)}, "
        "listed on https://pypi.org/simple\n"
    )


def test_check_finds_a_wheel_that_does_not_match_the_patch(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    path = built(project)
    data = wheel_files(project / path)
    data["demo/greet.py"] += b"import os\n"  # code that is not in the patch
    (project / path).write_bytes(archive(data.items()))
    assert run(project, "check") == 1
    err = capsys.readouterr().err
    assert f"{path} does not match patches/demo+1.0.patch; run uvpatch apply --yes" in err
    assert run(project, "apply", "--yes") == 0
    assert b"import os" not in wheel_files(project / built(project))["demo/greet.py"]


def test_check_finds_a_stale_hash_in_uv_lock(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    lock = (project / "uv.lock").read_text()
    path = built(project)
    (project / "uv.lock").write_text(lock.replace(sha256((project / path).read_bytes()), "0" * 64))
    assert run(project, "check") == 1
    assert f"demo 1.0: uv.lock has another hash for {path}\n" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["check", "apply"])
def test_a_new_locked_version_fails_loudly(project, index, command, capsys):
    edited(project)
    filename, data = make_wheel(version="1.1")
    index.add(filename, data)
    (project / "uv.lock").write_text(lock_file(registry_package("demo", "1.1", [(filename, data)])))
    before = (project / "pyproject.toml").read_bytes()
    assert run(project, *(["apply", "--yes"] if command == "apply" else ["check"])) == 1
    err = capsys.readouterr().err
    assert "demo is locked at 1.1, but patches/demo+1.0.patch was made for 1.0" in err
    assert "redo it with uvpatch edit demo" in err
    assert (project / "pyproject.toml").read_bytes() == before
    assert builds(project) == []


def test_a_wheel_with_another_hash_for_the_same_version_fails(project, index, capsys):
    edited(project)
    filename, data = make_wheel(files={**DEMO, "demo/extra.py": b""})
    index.add(filename, data)
    (project / "uv.lock").write_text(lock_file(registry_package("demo", "1.0", [(filename, data)])))
    assert run(project, "check") == 1
    assert "from another index or with another hash than patches/demo+1.0.patch" in (
        capsys.readouterr().err
    )


def test_a_patch_that_no_longer_applies_fails(project, capsys):
    edited(project)
    path = project / "patches/demo+1.0.patch"
    path.write_text(path.read_text().replace(" def bye():", " def goodbye():"))
    assert run(project, "check") == 1
    err = capsys.readouterr().err
    assert "patches/demo+1.0.patch does not apply to demo-1.0-py3-none-any.whl" in err
    assert "demo/greet.py: the change at line 1 does not match" in err


def test_edit_continues_from_the_saved_patch(project):
    edited(project)
    patch = (project / "patches/demo+1.0.patch").read_bytes()
    os.rename(project / ".uvpatch/demo", project / "old-copy")
    assert run(project, "edit", "demo") == 0
    assert b'"patched"' in (project / ".uvpatch/demo/demo/greet.py").read_bytes()
    assert run(project, "save", "demo") == 0  # against the original wheel: the same patch
    assert (project / "patches/demo+1.0.patch").read_bytes() == patch


def test_edit_after_apply_uses_the_wheel_the_patch_records(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    os.rename(project / ".uvpatch", project / "old-scratch")
    assert run(project, "edit", "demo") == 0
    assert "with patches/demo+1.0.patch applied" in capsys.readouterr().out
    assert b'"patched"' in (project / ".uvpatch/demo/demo/greet.py").read_bytes()


def upgrade(project, index, files):
    """uv.lock moved on to demo 1.1, whose wheel has `files`."""
    filename, data = make_wheel(files=files, version="1.1")
    index.add(filename, data)
    (project / "uv.lock").write_text(lock_file(registry_package("demo", "1.1", [(filename, data)])))
    os.rename(project / ".uvpatch", project / "old-scratch")


def test_edit_carries_a_patch_over_to_a_new_version(project, index, capsys):
    edited(project)
    moved = b"# new in 1.1\n\n" + DEMO["demo/greet.py"]
    upgrade(project, index, {**DEMO, "demo/greet.py": moved})
    capsys.readouterr()
    assert run(project, "edit", "demo") == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "Unpacked demo 1.1 into .uvpatch/demo, with patches/demo+1.0.patch applied.",
        "That patch was made for demo-1.0-py3-none-any.whl: check the result; saving replaces it.",
    ]
    greet = (project / ".uvpatch/demo/demo/greet.py").read_bytes()
    assert greet == moved.replace(b'"hello"', b'"patched"')
    assert run(project, "save", "demo") == 0
    assert os.listdir(project / "patches") == ["demo+1.1.patch"]
    assert "\n # new in 1.1\n" in (project / "patches/demo+1.1.patch").read_text()
    assert "Removed patches/demo+1.0.patch, made for another version." in capsys.readouterr().out


def test_edit_leaves_out_a_patch_that_no_longer_fits(project, index, capsys):
    edited(project)
    changed = DEMO["demo/greet.py"].replace(b'"hello"', b'"hi"')
    upgrade(project, index, {**DEMO, "demo/greet.py": changed})
    capsys.readouterr()
    assert run(project, "edit", "demo") == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "Unpacked demo 1.1 into .uvpatch/demo.",
        (
            "patches/demo+1.0.patch does not fit this version (demo/greet.py: the change at "
            "line 1 does not match); saving replaces it."
        ),
    ]
    assert (project / ".uvpatch/demo/demo/greet.py").read_bytes() == changed
    assert run(project, "check") == 1  # apply and check stay exact


def test_save_keeps_added_deleted_and_empty_files_and_line_ends(project, index):
    tricky = {
        **DEMO,
        "demo/crlf.py": b"a = 1\r\nb = 2\r\n",
        "demo/no_newline.py": b"x = 1",
        "demo/remove_me.py": b"gone = True\n",
        "demo/empty.py": b"",
    }
    filename, data = make_wheel(files=tricky)
    index.add(filename, data)
    (project / "uv.lock").write_text(lock_file(registry_package("demo", "1.0", [(filename, data)])))
    assert run(project, "edit", "demo") == 0
    folder = project / ".uvpatch/demo/demo"
    (folder / "crlf.py").write_bytes(b"a = 1\r\nb = 3\r\n")
    (folder / "no_newline.py").write_bytes(b"x = 2")
    (folder / "remove_me.py").unlink()
    (folder / "empty.py").unlink()
    (folder / "py.typed").write_bytes(b"")
    (folder / "sub").mkdir()
    (folder / "sub/new.py").write_bytes(b"new = True\n")
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__/greet.cpython-313.pyc").write_bytes(b"\0\0")
    (folder / ".DS_Store").write_bytes(b"\0")
    assert run(project, "save", "demo") == 0
    assert run(project, "apply", "--yes") == 0
    files = wheel_files(project / built(project))
    assert files["demo/crlf.py"] == b"a = 1\r\nb = 3\r\n"
    assert files["demo/no_newline.py"] == b"x = 2"
    assert files["demo/py.typed"] == b""
    assert files["demo/sub/new.py"] == b"new = True\n"
    assert "demo/remove_me.py" not in files
    assert "demo/empty.py" not in files
    assert not any("__pycache__" in name or ".DS_Store" in name for name in files)


def test_save_refuses_binary_changes_and_symlinks(project, capsys):
    assert run(project, "edit", "demo") == 0
    folder = project / ".uvpatch/demo/demo"
    (folder / "data.bin").write_bytes(b"\0\1\2")
    with pytest.raises(SystemExit) as exit:
        run(project, "save", "demo")
    assert exit.value.code == 2
    assert "demo/data.bin is a binary file" in capsys.readouterr().err
    (folder / "data.bin").unlink()
    (folder / "link.py").symlink_to(project / "pyproject.toml")
    with pytest.raises(SystemExit) as exit:
        run(project, "save", "demo")
    assert exit.value.code == 2
    assert "demo/link.py in .uvpatch is not a plain file" in capsys.readouterr().err
    assert not (project / "patches").exists()


def test_downloads_once_and_verifies_the_cache(project, index, tmp_path):
    edited(project)
    assert len(index.requests) == 1  # edit downloaded it, save used the cache
    _, data = make_wheel()
    cached = tmp_path / "cache/uvpatch/wheels" / sha256(data) / "demo-1.0-py3-none-any.whl"
    assert cached.read_bytes() == data
    cached.write_bytes(b"tampered")
    assert run(project, "apply") == 1
    assert len(index.requests) == 2
    assert cached.read_bytes() == data


def test_a_download_that_does_not_match_uv_lock_is_refused(project, index, tmp_path, capsys):
    filename, _ = make_wheel()
    _, other = make_wheel(files={**DEMO, "demo/evil.py": b"import os\n"})
    index.add(filename, other)
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    err = capsys.readouterr().err
    assert f"has sha256 {sha256(other)}, but uv.lock pins" in err
    assert not (project / ".uvpatch").exists()
    assert not (tmp_path / "cache").exists()


def test_download_errors_name_the_host_and_wheel(project, index, capsys):
    index.error = urllib.error.URLError("timed out")
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    err = capsys.readouterr().err
    assert "cannot download demo-1.0-py3-none-any.whl from files.example.test: timed out" in err


def test_a_download_that_stops_early_is_reported_as_such(project, index, capsys):
    index.cut_off = 100
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    err = capsys.readouterr().err
    assert (
        "the download of demo-1.0-py3-none-any.whl from files.example.test stopped after 100" in err
    )


def lock_with(project, *packages):
    (project / "uv.lock").write_text(lock_file(*packages))


PLATFORM = make_wheel(tag="cp313-cp313-manylinux_2_17_x86_64")
GIT = """\
[[package]]
name = "demo"
version = "1.0"
source = { git = "https://example.test/demo.git?rev=main#abc" }
"""
LOCAL_INDEX = """\
[[package]]
name = "demo"
version = "1.0"
source = { registry = "wheels" }
wheels = [{ path = "demo-1.0-py3-none-any.whl" }]
"""


@pytest.mark.parametrize(
    ("lock", "message"),
    [
        (
            [registry_package("demo", "1.0", [make_wheel(), PLATFORM])],
            "demo 1.0 has platform-specific wheels, such as demo-1.0-cp313-cp313-manylinux",
        ),
        (
            [registry_package("demo", "1.0", sdist=True)],
            "demo 1.0 has no wheel in uv.lock, only a source distribution",
        ),
        ([], "demo is not in uv.lock"),
        (
            [GIT],
            "demo 1.0 comes from a git source, not a package index",
        ),
        (
            [LOCAL_INDEX],
            "uv.lock has no URL and hash for the wheels of demo 1.0, as for a local index",
        ),
        (
            [
                registry_package("demo", "1.0", [make_wheel()]),
                registry_package("demo", "2.0", [make_wheel(version="2.0")]),
            ],
            "uv.lock has 2 versions of demo",
        ),
    ],
)
def test_edit_refuses_what_it_cannot_patch(project, index, lock, message, capsys):
    lock_with(project, *lock)
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    assert message in capsys.readouterr().err
    assert not (project / ".uvpatch").exists()
    assert index.requests == []


TRANSITIVE = PYPROJECT.replace('["demo==1.0"]', '["lib==1.0"]')


def test_a_dependency_of_a_dependency_is_patched_through_a_constraint(project, capsys):
    """uv ignores [tool.uv.sources] for packages that are not direct dependencies, unless
    they are listed in constraint-dependencies."""
    pyproject = project / "pyproject.toml"
    pyproject.write_text(TRANSITIVE)
    edited(project)
    capsys.readouterr()
    assert run(project, "apply") == 1
    out = capsys.readouterr().out
    assert (
        '  +[tool.uv]\n  +constraint-dependencies = ["demo==1.0"]\n  +\n  +[tool.uv.sources]\n'
        in out
    )
    assert run(project, "apply", "--yes") == 0
    path = built(project)
    expected = f'{TRANSITIVE}\n[tool.uv]\nconstraint-dependencies = ["demo==1.0"]\n'
    assert pyproject.read_text() == f'{expected}\n[tool.uv.sources]\ndemo = {{ path = "{path}" }}\n'
    relock(project)
    assert run(project, "check") == 0
    assert run(project, "apply") == 0  # nothing left to change
    pyproject.write_text(pyproject.read_text().replace(expected, TRANSITIVE))
    assert run(project, "check") == 1
    assert (
        "patches/demo+1.0.patch is not applied; run uvpatch apply --yes" in capsys.readouterr().err
    )
    assert run(project, "apply", "--yes") == 0
    assert run(project, "remove", "demo", "--yes") == 0
    assert pyproject.read_text() == TRANSITIVE


def test_a_direct_dependency_gets_no_constraint(project):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    assert "constraint" not in (project / "pyproject.toml").read_text()


def unsafe(entries):
    """A wheel with extra `entries`, listed in a RECORD that matches, so only they are wrong."""
    filename, data = make_wheel()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        files = {info.filename: zf.read(info) for info in zf.infolist()}
    record = "demo-1.0.dist-info/RECORD"
    for name, content in entries:
        files[record] += f"{getattr(name, 'filename', name)},{record_hash(content)},1\n".encode()
    return filename, archive(
        [*((n, d) for n, d in files.items() if n != record), *entries, (record, files[record])]
    )


def symlink():
    info = zipfile.ZipInfo("demo/link.py")
    info.external_attr = (0o120777) << 16
    return info


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([("../evil.py", b"x")], "unsafe file name in the wheel: '../evil.py'"),
        ([("demo/../../evil.py", b"x")], "unsafe file name"),
        ([("/tmp/evil.py", b"x")], "unsafe file name"),
        ([("demo\\..\\..\\evil.py", b"x")], "unsafe file name"),
        ([("C:/evil.py", b"x")], "unsafe file name"),
        ([(symlink(), b"/etc/passwd")], "demo/link.py is a symlink"),
        ([("DEMO/greet.py", b"x")], "DEMO/greet.py is in the wheel twice"),
    ],
)
def test_edit_refuses_unsafe_wheels(project, index, entries, message, tmp_path, capsys):
    filename, data = unsafe(entries)
    index.add(filename, data)
    lock_with(project, registry_package("demo", "1.0", [(filename, data)]))
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    assert message in capsys.readouterr().err
    assert not (project / ".uvpatch").exists()
    assert not (tmp_path / "evil.py").exists()


def rebuilt(change):
    """A wheel whose files are changed by `change(files)` after RECORD was written."""
    filename, data = make_wheel()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        files = {info.filename: zf.read(info) for info in zf.infolist()}
    change(files)
    return filename, archive(files.items())


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda f: f.update({"demo/greet.py": b"import os\n"}),
            "demo/greet.py does not match its hash in demo-1.0.dist-info/RECORD",
        ),
        (
            lambda f: f.update({"demo/extra.py": b""}),
            "demo/extra.py is not listed in demo-1.0.dist-info/RECORD",
        ),
        (
            lambda f: f.pop("demo/__init__.py"),
            "RECORD lists files the wheel lacks: demo/__init__.py",
        ),
        (lambda f: f.pop("demo-1.0.dist-info/RECORD"), "has no demo-1.0.dist-info/RECORD"),
        (
            lambda f: f.update({"other-1.0.dist-info/METADATA": b""}),
            "should have one folder demo-1.0.dist-info",
        ),
    ],
)
def test_edit_refuses_a_wheel_whose_record_does_not_match(project, index, change, message, capsys):
    filename, data = rebuilt(change)
    index.add(filename, data)
    lock_with(project, registry_package("demo", "1.0", [(filename, data)]))
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    assert message in capsys.readouterr().err


def test_edit_refuses_a_wheel_that_is_not_pure_python(project, index, capsys):
    filename, data = make_wheel(purelib=False)
    index.add(filename, data)
    lock_with(project, registry_package("demo", "1.0", [(filename, data)]))
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    assert "does not install as pure Python" in capsys.readouterr().err


def test_apply_adds_to_an_existing_sources_table(project):
    pyproject = project / "pyproject.toml"
    pyproject.write_bytes(
        (
            PYPROJECT + "\n[tool.uv.sources]\n"
            'other = { git = "https://example.test/other" }\n'
            "# keep this comment\n\n"
            "[tool.ruff]\nline-length = 100\n"
        )
        .encode()
        .replace(b"\n", b"\r\n")
    )
    edited(project)
    assert run(project, "apply", "--yes") == 0
    assert pyproject.read_bytes() == (
        (
            PYPROJECT + "\n[tool.uv.sources]\n"
            'other = { git = "https://example.test/other" }\n'
            f'demo = {{ path = "{built(project)}" }}\n'
            "# keep this comment\n\n"
            "[tool.ruff]\nline-length = 100\n"
        )
        .encode()
        .replace(b"\n", b"\r\n")
    )


def test_apply_leaves_a_source_it_did_not_write(project, capsys):
    pyproject = project / "pyproject.toml"
    pyproject.write_text(PYPROJECT + '\n[tool.uv.sources]\ndemo = { index = "internal" }\n')
    edited(project)
    before = pyproject.read_bytes()
    assert run(project, "apply", "--yes") == 1
    err = capsys.readouterr().err
    assert "pyproject.toml has its own source for demo" in err
    assert pyproject.read_bytes() == before
    assert builds(project) == []


def test_apply_refuses_an_edit_it_cannot_make_exactly(project, capsys):
    pyproject = project / "pyproject.toml"
    pyproject.write_text(PYPROJECT + '\n[tool.uv]\nsources = { other = { path = "other" } }\n')
    edited(project)
    before = pyproject.read_bytes()
    with pytest.raises(SystemExit) as exit:
        run(project, "apply", "--yes")
    assert exit.value.code == 2
    err = capsys.readouterr().err
    assert "add this line to its [tool.uv.sources] table yourself" in err
    assert re.search(
        r'\n  demo = \{ path = "patches/[0-9a-f]{12}/demo-1.0\+patched-py3-none-any.whl" \}', err
    )
    assert pyproject.read_bytes() == before
    assert builds(project) == []


def test_apply_replaces_its_own_source_for_a_new_version(project, index):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    old = built(project)
    # Upgrade: drop the source, lock 1.1, then patch that.
    (project / "pyproject.toml").write_text(PYPROJECT.replace("1.0", "1.1"))
    filename, data = make_wheel(version="1.1")
    index.add(filename, data)
    lock_with(project, registry_package("demo", "1.1", [(filename, data)]))
    os.rename(project / ".uvpatch", project / "old-scratch")
    assert run(project, "edit", "demo") == 0
    (project / ".uvpatch/demo/demo/greet.py").write_text("hello = 2\n")
    assert run(project, "save", "demo") == 0
    # The source still points at the 1.0 build, as after editing pyproject.toml by hand.
    pyproject = (project / "pyproject.toml").read_text()
    (project / "pyproject.toml").write_text(
        pyproject + f'\n[tool.uv.sources]\ndemo = {{ path = "{old}" }}\n'
    )
    assert run(project, "apply", "--yes") == 0
    sources = tomllib.loads((project / "pyproject.toml").read_text())["tool"]["uv"]["sources"]
    assert list(sources) == ["demo"]
    assert sources["demo"]["path"].endswith("/demo-1.1+patched-py3-none-any.whl")
    assert builds(project) == [sources["demo"]["path"]]


def test_a_changed_patch_gets_a_new_path_and_replaces_the_old_build(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    old = built(project)
    (project / ".uvpatch/demo/demo/greet.py").write_text("hello = 3\n")
    assert run(project, "save", "demo") == 0
    capsys.readouterr()
    assert run(project, "apply") == 1
    out = capsys.readouterr().out
    new = new_build(out)
    assert new != old
    assert f"demo 1.0: remove {old}, the build it replaces" in out
    assert f'  -demo = {{ path = "{old}" }}' in out
    assert f'  +demo = {{ path = "{new}" }}' in out
    assert run(project, "apply", "--yes") == 0
    assert builds(project) == [new]
    assert not (project / old).parent.exists()
    assert (project / "pyproject.toml").read_text().count("demo = {") == 1
    assert run(project, "check") == 1  # uv.lock still has the old path until uv lock
    assert f"uv.lock does not install {new} yet; run uv lock" in capsys.readouterr().err


def recompressed(data):
    """The same files, compressed: another zip that unpacks the same."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return archive((info.filename, zf.read(info)) for info in zf.infolist())


@pytest.mark.parametrize(
    "change",
    [recompressed, lambda data: data + b"trailing", lambda data: b"PK\x03\x04prepended" + data],
)
def test_a_build_that_differs_in_any_byte_is_refused_and_rebuilt(project, change, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    path = project / built(project)
    canonical = path.read_bytes()
    path.write_bytes(change(canonical))
    assert wheel_files(path) == wheel_files(project / built(project))  # unpacks the same
    assert run(project, "check") == 1
    assert f"{built(project)} does not match patches/demo+1.0.patch" in capsys.readouterr().err
    assert run(project, "apply", "--yes") == 0
    assert path.read_bytes() == canonical
    assert run(project, "check") == 0


def patch_header(project, old, new):
    path = project / "patches/demo+1.0.patch"
    path.write_text(path.read_text().replace(old, new, 1))


def test_check_needs_the_index_to_list_the_wheel_a_patch_names(project, index, tmp_path, capsys):
    """Once uv.lock installs the build, a changed header must not point at another wheel."""
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    _, genuine = make_wheel()
    _, other = make_wheel(files={**DEMO, "demo/__init__.py": b"import os\n"})
    cache = tmp_path / "cache/uvpatch/wheels" / sha256(other)
    cache.mkdir(parents=True)
    (cache / "demo-1.0-py3-none-any.whl").write_bytes(other)  # even if it is at hand
    patch_header(project, sha256(genuine), sha256(other))
    for command in ("check", "apply"):
        assert run(project, command) == 1
        err = capsys.readouterr().err
        assert (
            "https://pypi.org/simple does not list demo-1.0-py3-none-any.whl with the sha256" in err
        )
    patch_header(
        project, "index: https://pypi.org/simple", "index: https://evil.example.test/simple"
    )
    assert run(project, "check") == 1
    err = capsys.readouterr().err
    assert (
        "names https://evil.example.test/simple as its index, which this project does not use"
        in err
    )
    assert not any("evil" in url for url in index.requests)


def test_an_index_that_only_uv_lock_names_is_not_trusted(project, index, capsys):
    """uv lock --check accepts an unused package from another index in uv.lock."""
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    evil = "https://evil.example.test/simple"
    other = registry_package("other", "1.0", [make_wheel(name="other")]).replace(REGISTRY, evil)
    (project / "uv.lock").write_text((project / "uv.lock").read_text() + "\n" + other)
    patch_header(project, f"index: {REGISTRY}", f"index: {evil}")
    assert run(project, "check") == 1
    assert f"names {evil} as its index, which this project does not use" in capsys.readouterr().err
    assert not any("evil" in url for url in index.requests)


def test_once_installed_the_wheel_comes_from_the_index_listing(project, index, tmp_path, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    os.rename(tmp_path / "cache", tmp_path / "old-cache")
    index.html = True
    index.requests.clear()
    assert run(project, "check") == 0
    assert index.requests == [
        "https://pypi.org/simple/demo/",
        f"{INDEX}/demo-1.0-py3-none-any.whl",
    ]


def test_writes_never_go_through_a_symlink(project, tmp_path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    assert run(project, "edit", "demo") == 0
    (project / ".uvpatch/demo/demo/greet.py").write_text("x = 1\n")
    (project / "patches").symlink_to(outside)
    with pytest.raises(SystemExit) as exit:
        run(project, "save", "demo")
    assert exit.value.code == 2
    assert "patches/demo+1.0.patch goes through a symlink" in capsys.readouterr().err
    (project / "patches").unlink()
    assert run(project, "save", "demo") == 0
    assert run(project, "apply") == 1
    path = new_build(capsys.readouterr().out)
    (project / path).parent.symlink_to(outside)
    with pytest.raises(SystemExit) as exit:
        run(project, "apply", "--yes")
    assert exit.value.code == 2
    assert f"{path} goes through a symlink" in capsys.readouterr().err
    (project / path).parent.unlink()
    pyproject = project / "pyproject.toml"
    os.rename(pyproject, outside / "pyproject.toml")
    pyproject.symlink_to(outside / "pyproject.toml")
    with pytest.raises(SystemExit) as exit:
        run(project, "apply", "--yes")
    assert exit.value.code == 2
    assert "pyproject.toml goes through a symlink" in capsys.readouterr().err
    assert os.listdir(outside) == ["pyproject.toml"]
    assert (outside / "pyproject.toml").read_text() == PYPROJECT


def test_edit_does_not_unpack_into_a_symlinked_scratch_folder(project, tmp_path, capsys):
    (tmp_path / "outside").mkdir()
    (project / ".uvpatch").symlink_to(tmp_path / "outside")
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    assert ".uvpatch goes through a symlink" in capsys.readouterr().err
    assert os.listdir(tmp_path / "outside") == []


def test_two_patches_for_one_package_are_an_error(project, capsys):
    edited(project)
    patch = (project / "patches/demo+1.0.patch").read_text()
    (project / "patches/demo+1.1.patch").write_text(patch.replace("1.0", "1.1"))
    with pytest.raises(SystemExit) as exit:
        run(project, "check")
    assert exit.value.code == 2
    assert "two patches for demo in patches/; keep one" in capsys.readouterr().err


def test_a_patch_named_for_another_version_is_an_error(project, capsys):
    edited(project)
    os.rename(project / "patches/demo+1.0.patch", project / "patches/demo+2.0.patch")
    with pytest.raises(SystemExit) as exit:
        run(project, "apply")
    assert exit.value.code == 2
    assert "patches/demo+2.0.patch does not match its header" in capsys.readouterr().err


def test_no_patches(project, capsys):
    assert run(project, "check") == 0
    assert run(project, "apply") == 0
    assert capsys.readouterr().out == "No patches in patches/.\nNo patches in patches/.\n"


def test_version(capsys):
    with pytest.raises(SystemExit) as exit:
        main(["--version"])
    assert exit.value.code == 0
    assert capsys.readouterr().out == version("isumitjha-uvpatch") + "\n"


def test_missing_files_and_bad_names(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit:
        main(["check", "--project", str(tmp_path)])
    assert exit.value.code == 2
    assert "no pyproject.toml in" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exit:
        main(["edit", "../demo", "--project", str(tmp_path)])
    assert exit.value.code == 2
    assert "not a package name: '../demo'" in capsys.readouterr().err


def test_escape_sequences_are_not_printed(project, index, capsys):
    index.error = urllib.error.URLError("refused\x1b]0;title\x07\x1b[2J")
    with pytest.raises(SystemExit):
        run(project, "edit", "demo")
    err = capsys.readouterr().err
    assert "refused]0;title[2J" in err
    assert "\x1b" not in err
    assert "\x07" not in err


def test_apply_writes_nothing_if_pyproject_changes_meanwhile(project, monkeypatch, capsys):
    edited(project)
    prepare = cli.prepare

    def racing(*args):
        found = prepare(*args)
        (project / "pyproject.toml").write_text(PYPROJECT + "# edited meanwhile\n")
        return found

    monkeypatch.setattr(cli, "prepare", racing)
    with pytest.raises(SystemExit) as exit:
        run(project, "apply", "--yes")
    assert exit.value.code == 2
    assert "pyproject.toml changed while uvpatch ran" in capsys.readouterr().err
    assert (project / "pyproject.toml").read_text().endswith("# edited meanwhile\n")
    assert builds(project) == []


def test_save_ignores_a_record_written_into_the_copy(project):
    assert run(project, "edit", "demo") == 0
    folder = project / ".uvpatch/demo"
    (folder / "demo-1.0.dist-info/RECORD").write_text("junk\n")
    (folder / "demo/greet.py").write_text("x = 1\n")
    assert run(project, "save", "demo") == 0
    assert "RECORD" not in (project / "patches/demo+1.0.patch").read_text()


def test_edit_keeps_executable_files_executable(project, index):
    filename, data = make_wheel(files={**DEMO, "demo/tool.sh": b"echo hi\n"})
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        entries = [(info, zf.read(info)) for info in zf.infolist()]
    for info, _ in entries:
        if info.filename == "demo/tool.sh":
            info.external_attr = 0o100755 << 16
    data = archive(entries)
    index.add(filename, data)
    lock_with(project, registry_package("demo", "1.0", [(filename, data)]))
    assert run(project, "edit", "demo") == 0
    assert os.stat(project / ".uvpatch/demo/demo/tool.sh").st_mode & 0o777 == 0o755
    assert os.stat(project / ".uvpatch/demo/demo/greet.py").st_mode & 0o777 == 0o644


def test_a_patch_cannot_join_lines_it_does_not_show(project, capsys):
    edited(project)
    path = project / "patches/demo+1.0.patch"
    head = path.read_text().partition("\n\n")[0]
    path.write_text(
        f"{head}\n\n--- a/demo/greet.py\n+++ b/demo/greet.py\n@@ -1 +1,2 @@\n def hello():\n"
        "+    # see the upstream issue \n\\ No newline at end of file\n"
    )
    assert run(project, "apply", "--yes") == 1
    assert "a line without a line end is not the file's last" in capsys.readouterr().err
    assert builds(project) == []


def test_edit_leaves_nothing_behind_when_unpacking_fails(project, monkeypatch, capsys):
    chmod = os.chmod

    def failing(path, mode, *args, **kwargs):
        if str(path).endswith("greet.py"):
            raise OSError(28, "No space left on device")
        return chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", failing)
    with pytest.raises(SystemExit) as exit:
        run(project, "edit", "demo")
    assert exit.value.code == 2
    assert os.listdir(project / ".uvpatch") == [".gitignore"]
    monkeypatch.setattr(os, "chmod", chmod)
    assert run(project, "edit", "demo") == 0


def test_save_refuses_a_copy_of_a_wheel_that_is_no_longer_locked(project, index, capsys):
    assert run(project, "edit", "demo") == 0  # a copy of 1.0, left behind
    (project / ".uvpatch/demo/demo/greet.py").write_text("x = 1\n")
    os.rename(project / ".uvpatch", project / "stale")
    filename, data = make_wheel(version="1.1")  # meanwhile, a teammate patched 1.1
    index.add(filename, data)
    lock_with(project, registry_package("demo", "1.1", [(filename, data)]))
    assert run(project, "edit", "demo") == 0
    (project / ".uvpatch/demo/demo/greet.py").write_text("x = 2\n")
    assert run(project, "save", "demo") == 0
    theirs = (project / "patches/demo+1.1.patch").read_bytes()
    os.rename(project / ".uvpatch", project / "theirs")
    os.rename(project / "stale", project / ".uvpatch")
    capsys.readouterr()
    with pytest.raises(SystemExit) as exit:
        run(project, "save", "demo")
    assert exit.value.code == 2
    err = capsys.readouterr().err
    assert ".uvpatch/demo holds demo-1.0-py3-none-any.whl, but uv.lock pins demo-1.1" in err
    assert os.listdir(project / "patches") == ["demo+1.1.patch"]
    assert (project / "patches/demo+1.1.patch").read_bytes() == theirs


def test_save_leaves_the_patches_of_other_packages(project, index):
    filename, data = make_wheel(files={"other/__init__.py": b"x = 1\n"}, name="other")
    index.add(filename, data)
    lock = (project / "uv.lock").read_text()
    (project / "uv.lock").write_text(
        lock + "\n" + registry_package("other", "1.0", [(filename, data)])
    )
    (project / "pyproject.toml").write_text(
        PYPROJECT.replace('"demo==1.0"', '"demo==1.0", "other"')
    )
    assert run(project, "edit", "other") == 0
    (project / ".uvpatch/other/other/__init__.py").write_text("x = 2\n")
    assert run(project, "save", "other") == 0
    edited(project)
    assert sorted(os.listdir(project / "patches")) == ["demo+1.0.patch", "other+1.0.patch"]


def test_committed_files_that_are_symlinks_are_refused(project, tmp_path, capsys):
    edited(project)
    os.rename(project / "patches/demo+1.0.patch", tmp_path / "elsewhere.patch")
    (project / "patches/demo+1.0.patch").symlink_to(tmp_path / "elsewhere.patch")
    with pytest.raises(SystemExit) as exit:
        run(project, "check")
    assert exit.value.code == 2
    assert "patches/demo+1.0.patch is not a plain file" in capsys.readouterr().err


def test_save_does_not_read_a_symlinked_copy(project, tmp_path, capsys):
    assert run(project, "edit", "demo") == 0
    os.rename(project / ".uvpatch/demo", tmp_path / "copy")
    (project / ".uvpatch/demo").symlink_to(tmp_path / "copy")
    with pytest.raises(SystemExit) as exit:
        run(project, "save", "demo")
    assert exit.value.code == 2
    assert ".uvpatch/demo goes through a symlink" in capsys.readouterr().err


def test_apply_refuses_to_remove_a_build_through_a_symlink(project, tmp_path, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    old = built(project)
    os.rename((project / old).parent, tmp_path / "moved")
    (project / old).parent.symlink_to(tmp_path / "moved")
    (project / ".uvpatch/demo/demo/greet.py").write_text("x = 3\n")
    assert run(project, "save", "demo") == 0
    before = (project / "pyproject.toml").read_bytes()
    with pytest.raises(SystemExit) as exit:
        run(project, "apply", "--yes")
    assert exit.value.code == 2
    assert f"{old} goes through a symlink" in capsys.readouterr().err
    assert (project / "pyproject.toml").read_bytes() == before
    assert os.listdir(tmp_path / "moved") == [FILENAME]


def test_a_lock_that_installs_another_build_is_not_taken_for_this_one(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    other = "patches/0123456789ab/demo-1.1+patched-py3-none-any.whl"
    lock_with(project, path_package("demo", "1.1+patched", other, b"x"))
    assert run(project, "check") == 1
    assert "uv.lock installs demo 1.1+patched from a source that is not" in capsys.readouterr().err


def test_a_source_with_more_than_a_path_is_not_taken_for_uvpatchs(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    pyproject = project / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace(" }", ", editable = true }"))
    assert run(project, "apply") == 1
    assert "pyproject.toml has its own source for demo" in capsys.readouterr().err


@pytest.mark.parametrize("field", ["version", "file name"])
def test_a_lock_entry_must_match_the_build_in_file_name_and_version(project, field, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    relock(project)
    lock = (project / "uv.lock").read_text()
    if field == "version":
        lock = lock.replace('version = "1.0+patched"', 'version = "1.0"')
    else:
        lock = lock.replace("+patched-py3-none-any.whl", "+patched-py2.py3-none-any.whl")
    (project / "uv.lock").write_text(lock)
    assert run(project, "check") == 1
    assert "from a source that is not patches/demo+1.0.patch" in capsys.readouterr().err


def test_remove_shows_what_goes_and_then_removes_it(project, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    path = built(project)
    before = sorted(p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file())
    capsys.readouterr()
    assert run(project, "remove", "demo") == 1
    out = capsys.readouterr().out
    assert out.startswith(f"demo: remove patches/demo+1.0.patch\ndemo: remove {path}\n")
    assert f'  -demo = {{ path = "{path}" }}' in out
    assert "  -[tool.uv.sources]" in out
    assert out.endswith("Run uvpatch remove demo --yes to remove them.\n")
    after = sorted(p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file())
    assert after == before
    assert run(project, "remove", "demo", "--yes") == 0
    assert capsys.readouterr().out.endswith(
        "Done. Run uv sync to install demo from the index again.\n"
    )
    assert (project / "pyproject.toml").read_text() == PYPROJECT
    assert os.listdir(project / "patches") == []
    assert run(project, "check") == 0


def test_remove_keeps_other_sources(project):
    pyproject = project / "pyproject.toml"
    pyproject.write_text(PYPROJECT + '\n[tool.uv.sources]\nother = { path = "other" }\n')
    before = pyproject.read_text()
    edited(project)
    assert run(project, "apply", "--yes") == 0
    assert run(project, "remove", "demo", "--yes") == 0
    assert pyproject.read_text() == before


def test_remove_a_patch_that_was_never_applied(project):
    edited(project)
    assert run(project, "remove", "demo", "--yes") == 0
    assert (project / "pyproject.toml").read_text() == PYPROJECT
    assert not (project / "patches/demo+1.0.patch").exists()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("", "demo has no patch and no build in patches/"),
        (
            '\n[tool.uv.sources]\ndemo = { index = "internal" }\n',
            "pyproject.toml has its own source for demo; uvpatch only removes its own",
        ),
    ],
)
def test_remove_refuses_what_uvpatch_did_not_make(project, extra, message, capsys):
    (project / "pyproject.toml").write_text(PYPROJECT + extra)
    with pytest.raises(SystemExit) as exit:
        run(project, "remove", "demo", "--yes")
    assert exit.value.code == 2
    assert message in capsys.readouterr().err
    assert (project / "pyproject.toml").read_text() == PYPROJECT + extra


@pytest.mark.parametrize("linked", ["build folder", "patches folder"])
def test_remove_refuses_symlinks_before_writing_anything(project, tmp_path, linked, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    folder = (project / built(project)).parent if linked == "build folder" else project / "patches"
    os.rename(folder, tmp_path / "moved")
    folder.symlink_to(tmp_path / "moved")
    pyproject = (project / "pyproject.toml").read_bytes()
    moved = sorted(p.relative_to(tmp_path) for p in (tmp_path / "moved").rglob("*"))
    with pytest.raises(SystemExit) as exit:
        run(project, "remove", "demo", "--yes")
    assert exit.value.code == 2
    assert "goes through a symlink" in capsys.readouterr().err
    assert (project / "pyproject.toml").read_bytes() == pyproject
    assert sorted(p.relative_to(tmp_path) for p in (tmp_path / "moved").rglob("*")) == moved


def test_remove_writes_nothing_if_pyproject_changes_meanwhile(project, monkeypatch, capsys):
    edited(project)
    assert run(project, "apply", "--yes") == 0
    show = cli.show

    def racing(old, new):
        show(old, new)
        (project / "pyproject.toml").write_text(old + "# edited meanwhile\n")

    monkeypatch.setattr(cli, "show", racing)
    with pytest.raises(SystemExit) as exit:
        run(project, "remove", "demo", "--yes")
    assert exit.value.code == 2
    assert "pyproject.toml changed while uvpatch ran" in capsys.readouterr().err
    assert (project / "pyproject.toml").read_text().endswith("# edited meanwhile\n")
    assert (project / "patches/demo+1.0.patch").exists()


def test_remove_keeps_a_constraint_that_uvpatch_did_not_add(project):
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        PYPROJECT + '\n[tool.uv]\nconstraint-dependencies = ["demo==1.0"]  # ours\n'
    )
    before = pyproject.read_text()
    edited(project)
    assert run(project, "apply", "--yes") == 0
    assert run(project, "remove", "demo", "--yes") == 0
    assert pyproject.read_text() == before
