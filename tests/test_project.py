import pytest
from conftest import INDEX, PYPROJECT, REGISTRY, lock_file, make_wheel, registry_package, sha256

from uvpatch.project import (
    Project,
    ProjectError,
    locked,
    with_constraint,
    with_source,
    without_constraint,
    without_source,
)

SHA = "a" * 64


WHEEL = "demo-1.0-py3-none-any.whl"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("demo", "1.0", WHEEL, "http://example.test/simple", SHA), "only uses https"),
        (("demo", "1.0", WHEEL, "https://u:p@example.test/simple", SHA), "without credentials"),
        (("demo", "1.0", WHEEL, "https://:p@example.test/simple", SHA), "without credentials"),
        (("demo", "1.0", WHEEL, REGISTRY, SHA, f"http://example.test/{WHEEL}"), "only uses https"),
        (("demo", "1.0", WHEEL, REGISTRY, SHA, f"{INDEX}/other.whl"), "only uses https"),
        (("demo", "1.0", WHEEL, REGISTRY, "abc"), "no sha256 hash"),
        (("demo", "1.0", "other-1.0-py3-none-any.whl", REGISTRY, SHA), "unexpected wheel"),
        (("demo", "1.0", "demo-1.1-py3-none-any.whl", REGISTRY, SHA), "unexpected wheel"),
        (("demo", "1.0", "demo-1.0.tar.gz", REGISTRY, SHA), "unexpected wheel"),
        (("demo", "1.0", "../demo-1.0-py3-none-any.whl", REGISTRY, SHA), "unexpected wheel"),
        (("Demo", "1.0", WHEEL, REGISTRY, SHA), "unexpected package name"),
        (("demo", "../1", WHEEL, REGISTRY, SHA), "unexpected package name"),
    ],
)
def test_locked_refuses_what_it_cannot_use(args, message):
    with pytest.raises(ProjectError, match=message):
        locked(*args)


def test_locked_names_the_patched_build():
    filename = "demo-1.0+cpu-1-py3-none-any.whl"
    wheel = locked(
        "demo",
        "1.0+cpu",
        filename,
        REGISTRY + "/",
        SHA,
        f"{INDEX}/demo-1.0%2Bcpu-1-py3-none-any.whl",
    )
    assert wheel.index == REGISTRY
    assert wheel.patched_filename == "demo-1.0+cpu.patched-1-py3-none-any.whl"


INDEXES = """\
[project]
name = "app"

[[tool.uv.index]]
name = "internal"
url = "https://internal.example.test/simple/"
"""


@pytest.mark.parametrize(
    ("pyproject", "expected"),
    [
        (PYPROJECT, {REGISTRY}),
        (INDEXES, {REGISTRY, "https://internal.example.test/simple"}),
        (INDEXES + "default = true\n", {"https://internal.example.test/simple"}),
    ],
)
def test_indexes(tmp_path, pyproject, expected):
    assert project_with(tmp_path, pyproject=pyproject).indexes() == expected
    other = registry_package("other", "1.0", [make_wheel(name="other")])
    lock = other.replace(REGISTRY, "https://mirror.example.test/simple")  # only in uv.lock
    assert project_with(tmp_path, lock, pyproject=pyproject).indexes() == expected


def project_with(tmp_path, *packages, pyproject=PYPROJECT):
    (tmp_path / "pyproject.toml").write_text(pyproject)
    (tmp_path / "uv.lock").write_text(lock_file(*packages))
    return Project(tmp_path)


def test_the_python_3_wheel_is_chosen(tmp_path):
    py2, py3 = make_wheel(tag="py2-none-any"), make_wheel(tag="py3-none-any")
    project = project_with(tmp_path, registry_package("demo", "1.0", [py2, py3]))
    assert project.index_wheel(project.entry("demo")).sha256 == sha256(py3[1])


def test_two_python_3_wheels_are_refused(tmp_path):
    wheels = [make_wheel(tag="py3-none-any"), make_wheel(tag="py2.py3-none-any")]
    project = project_with(tmp_path, registry_package("demo", "1.0", wheels))
    with pytest.raises(ProjectError, match="no single wheel for Python 3"):
        project.index_wheel(project.entry("demo"))


def test_other_hash_algorithms_are_refused(tmp_path):
    lock = registry_package("demo", "1.0", [make_wheel()]).replace("sha256:", "sha512:")
    project = project_with(tmp_path, lock)
    with pytest.raises(ProjectError, match="no sha256 hash"):
        project.index_wheel(project.entry("demo"))


def test_an_unknown_lock_format_is_refused(tmp_path):
    (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    (tmp_path / "uv.lock").write_text("version = 2\n")
    with pytest.raises(ProjectError, match="format version uvpatch does not know"):
        Project(tmp_path)


DEPENDENCIES = """\
[project]
name = "app"
dependencies = ["demo-direct>=1"]

[project.optional-dependencies]
extra = ["Demo_Extra[cli] ; python_version >= '3.13'"]

[dependency-groups]
dev = [{ include-group = "lint" }, "demo.group"]
lint = []

[tool.uv]
dev-dependencies = ["demo-dev"]
"""


@pytest.mark.parametrize(
    ("name", "direct"),
    [
        ("demo-direct", True),
        ("demo-extra", True),
        ("demo-group", True),
        ("demo-dev", True),
        ("demo", False),
        ("app", False),
    ],
)
def test_direct_dependencies(tmp_path, name, direct):
    assert project_with(tmp_path, pyproject=DEPENDENCIES).direct(name) is direct


PATH = "patches/0123456789ab/demo-1.0+patched-py3-none-any.whl"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", f'\n[tool.uv.sources]\ndemo = {{ path = "{PATH}" }}\n'),
        (
            '[project]\nname = "x"',
            f'[project]\nname = "x"\n\n[tool.uv.sources]\ndemo = {{ path = "{PATH}" }}\n',
        ),
        ("[tool.uv.sources]", f'[tool.uv.sources]\ndemo = {{ path = "{PATH}" }}\n'),
        (
            '[tool.uv.sources]  # pinned\nDemo = { path = "patches/old/x.whl" }\n[x]\n',
            f'[tool.uv.sources]  # pinned\ndemo = {{ path = "{PATH}" }}\n[x]\n',
        ),
        (
            '[tool.uv.sources]\ndemo = { path = "patches/old/x.whl" }  # until 1.1 ships\n',
            f'[tool.uv.sources]\ndemo = {{ path = "{PATH}" }}  # until 1.1 ships\n',
        ),
    ],
)
def test_with_source(text, expected):
    assert with_source(text, "demo", PATH) == expected


def test_with_source_refuses_a_multiline_string_that_looks_like_a_table():
    text = 'x = """\n[tool.uv.sources]\n"""\n'
    with pytest.raises(ProjectError, match="without changing anything else"):
        with_source(text, "demo", PATH)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f'[project]\nname = "x"\n\n[tool.uv.sources]\ndemo = {{ path = "{PATH}" }}\n',
            '[project]\nname = "x"\n',
        ),
        (
            f'[a]\n\n[tool.uv.sources]\nDemo = {{ path = "{PATH}" }}\n\n[b]\nx = 1\n',
            "[a]\n\n[b]\nx = 1\n",
        ),
        (
            f'[tool.uv.sources]\r\nother = "x"\r\ndemo = {{ path = "{PATH}" }}\r\n',
            '[tool.uv.sources]\r\nother = "x"\r\n',
        ),
    ],
)
def test_without_source(text, expected):
    assert without_source(text, "demo") == expected


@pytest.mark.parametrize(
    "text",
    [
        '[project]\nname = "x"\n',
        f'[tool.uv]\nsources = {{ demo = {{ path = "{PATH}" }} }}\n',
    ],
)
def test_without_source_refuses_what_it_cannot_remove_exactly(text):
    with pytest.raises(ProjectError, match="delete its line in \\[tool.uv.sources\\] yourself"):
        without_source(text, "demo")


ITEM = '"demo==1.0"'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", f"\n[tool.uv]\nconstraint-dependencies = [{ITEM}]\n"),
        (
            '[project]\nname = "x"',
            f'[project]\nname = "x"\n\n[tool.uv]\nconstraint-dependencies = [{ITEM}]\n',
        ),
        (
            "[tool.uv]\npackage = false\n",
            f"[tool.uv]\nconstraint-dependencies = [{ITEM}]\npackage = false\n",
        ),
        (
            '[tool.uv]\r\nconstraint-dependencies = ["a<2"]  # pins\r\n',
            f'[tool.uv]\r\nconstraint-dependencies = ["a<2", {ITEM}]  # pins\r\n',
        ),
        (
            '[tool.uv]\nconstraint-dependencies = [\n    "a<2",\n]\n',
            f'[tool.uv]\nconstraint-dependencies = [\n    {ITEM},\n    "a<2",\n]\n',
        ),
    ],
)
def test_constraints_are_added_and_removed_exactly(text, expected):
    assert with_constraint(text, "demo==1.0") == expected
    assert without_constraint(expected, "demo==1.0") == (
        text if text.endswith("\n") or not text else text + "\n"
    )


def test_an_empty_list_of_constraints_takes_the_new_one():
    text = "[tool.uv]\nconstraint-dependencies = []\n"
    assert with_constraint(text, "demo==1.0") == f"[tool.uv]\nconstraint-dependencies = [{ITEM}]\n"


@pytest.mark.parametrize(
    "text",
    [
        'x = """\nconstraint-dependencies = [\n"""\n',
        "[tool.other]\nconstraint-dependencies = []\n",  # another tool's setting
    ],
)
def test_with_constraint_refuses_what_it_cannot_add_exactly(text):
    with pytest.raises(
        ProjectError, match="constraint-dependencies in its \\[tool.uv\\] table yourself"
    ):
        with_constraint(text, "demo==1.0")
