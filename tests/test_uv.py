"""The whole workflow against the real uv, offline: a plain `uv sync` must install the patch."""

import os
import shutil
import subprocess

from conftest import PYPROJECT, lock_file, make_wheel, registry_package

from uvpatch.cli import main


def uv(project, *args):
    executable = shutil.which("uv")
    assert executable, "these tests need uv on PATH"
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env.update(
        UV_OFFLINE="1",
        UV_PYTHON_DOWNLOADS="never",
        UV_CACHE_DIR=str(project.parent / "uv-cache"),
    )
    result = subprocess.run(
        [executable, *args],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def hello(project):
    python = project / ".venv/bin/python"
    code = "import demo; print(demo.hello())"
    return subprocess.run(
        [python, "-c", code], capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()


def patch(project, text):
    folder = project / ".uvpatch/demo"
    if not folder.exists():
        assert main(["edit", "demo", "--project", str(project)]) == 0
    (folder / "demo/greet.py").write_text(text)
    assert main(["save", "demo", "--project", str(project)]) == 0
    assert main(["apply", "--yes", "--project", str(project)]) == 0


def test_uv_sync_installs_the_patched_wheel(tmp_path, index):
    filename, data = make_wheel()
    index.add(filename, data)
    project = tmp_path / "app"
    project.mkdir()
    (project / "pyproject.toml").write_text(PYPROJECT)
    (project / "uv.lock").write_text(lock_file(registry_package("demo", "1.0", [(filename, data)])))

    patch(project, 'def hello():\n    return "first fix"\n')
    uv(project, "sync")
    assert hello(project) == "first fix"
    assert main(["check", "--project", str(project)]) == 0
    assert main(["apply", "--project", str(project)]) == 0
    uv(project, "lock", "--check")

    # A second change to the same version: uv must see a new wheel, not a stale hash.
    patch(project, 'def hello():\n    return "second fix"\n')
    uv(project, "sync")
    assert hello(project) == "second fix"
    assert main(["check", "--project", str(project)]) == 0


def test_uv_sync_installs_a_patched_dependency_of_a_dependency(tmp_path, index):
    filename, data = make_wheel()
    index.add(filename, data)
    wheels = tmp_path / "wheels"  # lib, which needs demo, comes from a local index
    wheels.mkdir()
    lib_name, lib = make_wheel(
        files={"lib.py": b"import demo\n"}, name="lib", requires=["demo==1.0"]
    )
    (wheels / lib_name).write_bytes(lib)
    project = tmp_path / "app"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        PYPROJECT.replace('["demo==1.0"]', '["lib==1.0"]')
        + f'\n[[tool.uv.index]]\nname = "local"\nurl = "{wheels.as_uri()}"\nformat = "flat"\n'
    )
    (project / "uv.lock").write_text(lock_file(registry_package("demo", "1.0", [(filename, data)])))

    patch(project, 'def hello():\n    return "fixed below"\n')
    uv(project, "sync")
    assert hello(project) == "fixed below"
    assert main(["check", "--project", str(project)]) == 0
