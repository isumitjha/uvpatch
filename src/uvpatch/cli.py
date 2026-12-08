"""Patch dependencies of a uv project: edit a locked wheel, save the change as a patch, and build
a patched wheel that pyproject.toml points to, so that a plain `uv sync` installs it."""

import argparse
import contextlib
import difflib
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import astuple, dataclass
from importlib.metadata import version
from pathlib import Path

from uvpatch.patch import FilePatch, PatchError, apply, diff, parse
from uvpatch.project import (
    NAME,
    PATCHES,
    WHEEL_NAME,
    Locked,
    Project,
    ProjectError,
    constraint,
    locked,
    normalize,
    ours,
    with_constraint,
    with_source,
    without_constraint,
    without_source,
)
from uvpatch.wheel import RECORD_FILES, WheelError, build, fetch, listing, open_wheel, write

SCRATCH = ".uvpatch"  # unpacked wheels being edited; ignored by git through its own .gitignore


def printable(text: str) -> str:
    """Drop non-printable characters except newlines, so names from uv.lock or a patch cannot
    send escape sequences to the terminal."""
    return "".join(char for char in text if char.isprintable() or char == "\n")


def say(text: str = "", error: bool = False) -> None:
    print(printable(text), file=sys.stderr if error else sys.stdout, flush=True)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


class Mismatch(Exception):
    """A patch that does not fit what uv.lock pins (exit status 1, unlike other errors)."""


def inside(root: Path, relative: str) -> Path:
    """root/relative, unless part of it is a symlink: a cloned repository can hold symlinks to
    anywhere, and uvpatch never writes or removes anything through one."""
    path = root
    for part in relative.split("/"):
        path /= part
        if path.is_symlink():
            raise ProjectError(f"{relative} goes through a symlink; uvpatch does not follow it")
    return path


@dataclass(frozen=True)
class Patch:
    path: str  # relative to the project
    wheel: Locked
    changes: list[FilePatch]


def header(wheel: Locked) -> bytes:
    lines = [f"uvpatch: {wheel.name} {wheel.version}", f"wheel: {wheel.filename}"]
    lines += [f"index: {wheel.index}", f"sha256: {wheel.sha256}"]
    return "".join(f"{line}\n" for line in lines).encode() + b"\n"


def read_patch(root: Path, name: str) -> Patch:
    path = f"{PATCHES}/{name}"
    if not stat.S_ISREG(os.lstat(root / path).st_mode):
        raise PatchError(f"{path} is not a plain file")
    try:
        fields, changes = parse((root / path).read_bytes())
        package, _, number = fields["uvpatch"].partition(" ")
        wheel = locked(package, number, fields["wheel"], fields["index"], fields["sha256"])
    except (PatchError, ProjectError) as exc:
        raise PatchError(f"{path}: {exc}") from exc
    if name != f"{wheel.name}+{wheel.version}.patch":
        raise PatchError(f"{path} does not match its header (uvpatch: {fields['uvpatch']})")
    if not changes:
        raise PatchError(f"{path} changes nothing")
    return Patch(path, wheel, changes)


def patches(root: Path) -> dict[str, Patch]:
    """Every patch in the project, by package name."""
    folder = root / PATCHES
    found: dict[str, Patch] = {}
    for name in sorted(os.listdir(folder)) if folder.is_dir() else []:
        if name.endswith(".patch"):
            patch = read_patch(root, name)
            if patch.wheel.name in found:
                raise PatchError(f"two patches for {patch.wheel.name} in {PATCHES}/; keep one")
            found[patch.wheel.name] = patch
    return found


def current_wheel(project: Project, name: str, existing: Patch | None) -> Locked:
    """The wheel of `name` that uv.lock pins: the one from the index, or, once uv.lock installs
    the patched build, the one that the saved patch was made from."""
    entry = project.entry(name)
    if existing and project.installed_build(entry, existing.wheel):
        try:
            return origin(project, existing)
        except Mismatch as exc:
            raise ProjectError(str(exc)) from None
    return project.index_wheel(entry)


def edit(project: Project, name: str) -> int:
    existing = patches(project.root).get(name)
    wheel = current_wheel(project, name, existing)
    scratch, folder = inside(project.root, SCRATCH), inside(project.root, f"{SCRATCH}/{name}")
    if os.path.lexists(folder):
        raise ProjectError(
            f"{SCRATCH}/{name} exists: edit it and run uvpatch save {name}, "
            "or delete it to start over"
        )
    original = open_wheel(fetch(wheel), wheel)
    files, problem = original.files, ""
    if existing and existing.wheel.same(wheel):
        files = apply(files, existing.changes)
    elif existing:  # made for another version: it may still fit, a few lines away
        try:
            files = apply(files, existing.changes, moved=True)
        except PatchError as exc:
            problem = str(exc)
    if not os.path.lexists(scratch):
        scratch.mkdir()
        (scratch / ".gitignore").write_text("*\n", encoding="utf-8")
    if not scratch.is_dir():
        raise ProjectError(f"{SCRATCH} is not a folder")
    # Unpack into a new folder and rename it once complete, so a failure leaves nothing behind.
    unpacked = Path(tempfile.mkdtemp(prefix=f".{name}.", dir=scratch))
    try:
        for path, data in files.items():
            target = unpacked / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as file:  # x: never through a symlink or over a file
                file.write(data)
            os.chmod(target, original.modes.get(path, 0o644))
        os.chmod(unpacked, 0o755)
        os.rename(unpacked, folder)
    except BaseException:
        shutil.rmtree(unpacked, ignore_errors=True)
        raise
    marker = {"name": wheel.name, "version": wheel.version, "wheel": wheel.filename}
    marker |= {"index": wheel.index, "sha256": wheel.sha256, "url": wheel.url}
    write(scratch / f"{name}.json", json.dumps(marker, indent=2).encode() + b"\n")
    label = f"{name} {wheel.version}"
    if existing and existing.wheel.same(wheel):
        say(f"Unpacked {label} into {SCRATCH}/{name}, with {existing.path} applied.")
    elif existing and not problem:
        say(f"Unpacked {label} into {SCRATCH}/{name}, with {existing.path} applied.")
        say(
            f"That patch was made for {existing.wheel.filename}: check the result; saving replaces it."
        )
    else:
        say(f"Unpacked {label} into {SCRATCH}/{name}.")
        if existing:
            say(f"{existing.path} does not fit this version ({problem}); saving replaces it.")
    say(f"Edit the files there, then run: uvpatch save {name}")
    return 0


def read_tree(folder: Path, dist_info: str, original: dict[str, bytes]) -> dict[str, bytes]:
    """The files in an edited copy. Ignores RECORD, and caches and .DS_Store files that the
    wheel does not have; refuses symlinks and anything else that is not a plain file."""
    files: dict[str, bytes] = {}
    for root, folders, names in os.walk(folder):
        for name in sorted([*folders, *names]):
            path = Path(root, name)
            relative = path.relative_to(folder).as_posix()
            mode = os.lstat(path).st_mode
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise ProjectError(f"{relative} in {SCRATCH} is not a plain file (a symlink?)")
            parts = relative.split("/")
            skipped = len(parts) == 2 and parts[0] == dist_info and parts[1] in RECORD_FILES
            junk = name == ".DS_Store" or "__pycache__" in parts
            if not skipped and (relative in original or not junk):
                files[relative] = path.read_bytes()
    return files


def save(project: Project, name: str) -> int:
    scratch = inside(project.root, SCRATCH)
    try:
        fields = json.loads((scratch / f"{name}.json").read_text(encoding="utf-8"))
        keys = ("name", "version", "wheel", "index", "sha256", "url")
        wheel = locked(*(fields[key] for key in keys))
    except FileNotFoundError:
        raise ProjectError(f"nothing to save: run uvpatch edit {name} first") from None
    except (ValueError, KeyError, TypeError, ProjectError) as exc:
        raise ProjectError(f"{SCRATCH}/{name}.json is damaged; delete {SCRATCH}/{name}*") from exc
    folder = inside(project.root, f"{SCRATCH}/{name}")
    if not folder.is_dir():
        raise ProjectError(f"{SCRATCH}/{name} is not a folder; run uvpatch edit {name}")
    current = current_wheel(project, name, patches(project.root).get(name))
    if not current.same(wheel):  # a copy left from before uv.lock moved on
        raise ProjectError(
            f"{SCRATCH}/{name} holds {wheel.filename}, but uv.lock pins {current.filename} now; "
            f"delete {SCRATCH}/{name} and {SCRATCH}/{name}.json, then run uvpatch edit {name}"
        )
    original = open_wheel(fetch(current), current)
    edited = read_tree(folder, original.dist_info, original.files)
    body = diff(original.files, edited)
    if not body:
        say(f"No changes in {SCRATCH}/{name}; nothing saved.")
        return 1
    changed = sum(
        original.files.get(path) != edited.get(path) for path in {*original.files, *edited}
    )
    target = f"{name}+{wheel.version}.patch"
    write(inside(project.root, f"{PATCHES}/{target}"), header(wheel) + body)
    for other in sorted(os.listdir(project.root / PATCHES)):
        if other != target and other.endswith(".patch") and other.partition("+")[0] == name:
            os.unlink(inside(project.root, f"{PATCHES}/{other}"))
            say(f"Removed {PATCHES}/{other}, made for another version.")
    say(f"Saved {PATCHES}/{target} ({count(changed, 'file')} changed).")
    say("Run uvpatch apply to build the patched wheel.")
    return 0


@dataclass(frozen=True)
class Build:
    patch: Patch
    wheel: Locked  # the wheel it was made from, with the URL it was downloaded from
    data: bytes  # the patched wheel
    path: str  # where it is, or goes, relative to the project
    current: bool  # whether that file has these contents already
    previous: str | None  # the build that pyproject.toml points to now, if this replaces it


def origin(project: Project, patch: Patch) -> Locked:
    """The wheel `patch` was made from, with the URL to download it from, or Mismatch. While
    uv.lock pins that wheel, the URL comes from there. Once uv.lock installs the patched build,
    only the patch names the wheel, so the patch's index must be one the project uses and list
    the wheel with that sha256, and the URL comes from that index."""
    wheel, path = patch.wheel, patch.path
    try:
        entry = project.entry(wheel.name)
    except ProjectError as exc:
        raise Mismatch(str(exc)) from None
    number = str(entry.get("version"))
    source = project.source(wheel.name)
    if source is not None and not ours(source):
        raise Mismatch(
            f"pyproject.toml has its own source for {wheel.name}; uvpatch only replaces its own"
        )
    if project.installed_build(entry, wheel):
        if wheel.index not in project.indexes():
            raise Mismatch(
                f"{path} names {wheel.index} as its index, which this project does not use"
            )
        url = listing(wheel.index, wheel.name).get((wheel.filename, wheel.sha256))
        if not url:
            raise Mismatch(
                f"{wheel.index} does not list {wheel.filename} with the sha256 in {path}"
            )
        return locked(*astuple(wheel)[:5], url=url)
    if "registry" not in entry.get("source", {}):
        raise Mismatch(f"uv.lock installs {wheel.name} {number} from a source that is not {path}")
    if number != wheel.version:
        raise Mismatch(
            f"{wheel.name} is locked at {number}, but {path} was made for {wheel.version}; "
            f"redo it with uvpatch edit {wheel.name}"
        )
    try:
        current = project.index_wheel(entry)
    except ProjectError as exc:
        raise Mismatch(str(exc)) from None
    if not current.same(wheel):
        raise Mismatch(
            f"uv.lock pins {current.filename} from another index or with another hash than {path} was made from"
        )
    return current


def contents(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def prepare(project: Project) -> tuple[list[Build], list[str]]:
    """The patched wheel of every patch that applies, and what is wrong with the others."""
    builds, problems = [], []
    for patch in patches(project.root).values():
        try:
            wheel = origin(project, patch)
        except Mismatch as exc:
            problems.append(str(exc))
            continue
        original = open_wheel(fetch(wheel), wheel)
        try:
            data = build(original, apply(original.files, patch.changes))
        except PatchError as exc:
            problems.append(f"{patch.path} does not apply to {wheel.filename}: {exc}")
            continue
        path = f"{PATCHES}/{hashlib.sha256(data).hexdigest()[:12]}/{wheel.patched_filename}"
        existing = ours(project.source(wheel.name))
        previous = existing if existing and existing != path else None
        if previous:
            inside(project.root, previous)  # refused now, before anything is written
        current = contents(inside(project.root, path)) == data
        builds.append(Build(patch, wheel, data, path, current, previous))
    return builds, problems


def remove(root: Path, path: str) -> None:
    """Remove a build that uvpatch made, and its folder once empty."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(inside(root, path))
    with contextlib.suppress(OSError):
        (root / path).parent.rmdir()


def missing_constraint(project: Project, wheel: Locked) -> str | None:
    """The constraint that a package which is not a direct dependency needs, so that uv applies
    its source, if pyproject.toml lacks it."""
    needed = constraint(wheel.name, wheel.version)
    missing = not project.direct(wheel.name) and needed not in project.constraints()
    return needed if missing else None


def show(old: str, new: str) -> None:
    """Print the change to pyproject.toml, if there is one."""
    if new != old:
        say("pyproject.toml:")
        lines = difflib.unified_diff(
            old.splitlines(), new.splitlines(), "a/pyproject.toml", "b/pyproject.toml"
        )
        for line in lines:
            say(f"  {line.rstrip()}")


def unchanged(project: Project) -> Path:
    """pyproject.toml, once it is clear that it did not change since uvpatch read it."""
    pyproject = inside(project.root, "pyproject.toml")
    if pyproject.read_bytes() != project.text.encode():
        raise ProjectError("pyproject.toml changed while uvpatch ran; run it again")
    return pyproject


def run_apply(project: Project, yes: bool) -> int:
    builds, problems = prepare(project)
    if problems:
        for reason in problems:
            say(reason, error=True)
        say("Nothing was changed.", error=True)
        return 1
    if not builds:
        say(f"No patches in {PATCHES}/.")
        return 0
    text = project.text
    for item in builds:  # constraints first, so that a new [tool.uv] comes before its sources
        if needed := missing_constraint(project, item.wheel):
            text = with_constraint(text, needed)
    for item in builds:
        wheel = item.wheel
        if project.source(wheel.name) != {"path": item.path}:
            text = with_source(text, wheel.name, item.path)
        say(
            f"{wheel.name} {wheel.version}: {'up to date' if item.current else 'build'} {item.path}"
        )
        if item.previous:
            say(f"{wheel.name} {wheel.version}: remove {item.previous}, the build it replaces")
    show(project.text, text)
    if all(item.current for item in builds) and text == project.text:
        say("Everything is applied.")
        return 0
    if not yes:
        say("Run uvpatch apply --yes to write these changes.")
        return 1
    pyproject = unchanged(project)
    for item in builds:
        if not item.current:
            write(inside(project.root, item.path), item.data)
    if text != project.text:
        write(pyproject, text.encode(), stat.S_IMODE(pyproject.stat().st_mode))
    for item in builds:
        if item.previous:
            remove(project.root, item.previous)
    say("Done. Run uv sync to install the patched packages.")
    return 0


def run_check(project: Project) -> int:
    builds, problems = prepare(project)
    for item in builds:
        wheel = item.wheel
        label = f"{wheel.name} {wheel.version}"
        entry = project.entry(wheel.name)
        source = ours(project.source(wheel.name))
        if (
            not source
            or missing_constraint(project, wheel)
            or not (project.root / source).is_file()
        ):
            problems.append(f"{label}: {item.patch.path} is not applied; run uvpatch apply --yes")
        elif source != item.path or not item.current:  # compared byte for byte
            problems.append(
                f"{label}: {source} does not match {item.patch.path}; run uvpatch apply --yes"
            )
        elif project.installed_build(entry, wheel) != item.path:
            problems.append(f"{label}: uv.lock does not install {item.path} yet; run uv lock")
        elif [w.get("hash") for w in entry.get("wheels", [])] != [
            f"sha256:{hashlib.sha256((project.root / item.path).read_bytes()).hexdigest()}"
        ]:
            problems.append(f"{label}: uv.lock has another hash for {item.path}")
        else:
            say(f"{label}: {item.patch.path} applies and is installed from {item.path}")
            say(f"  made from {wheel.filename}, sha256 {wheel.sha256}, listed on {wheel.index}")
    if not builds and not problems:
        say(f"No patches in {PATCHES}/.")
    for reason in problems:
        say(reason, error=True)
    return 1 if problems else 0


def version_of(build: str) -> str:
    """The version a build was made from: 1.0 for patches/KEY/demo-1.0+patched-py3-none-any.whl."""
    match = WHEEL_NAME.fullmatch(build.rpartition("/")[2])
    return match["version"].removesuffix("+patched").removesuffix(".patched") if match else ""


def run_remove(project: Project, name: str, yes: bool) -> int:
    patch = patches(project.root).get(name)
    source = project.source(name)
    build = ours(source)
    if source is not None and not build:
        raise ProjectError(
            f"pyproject.toml has its own source for {name}; uvpatch only removes its own"
        )
    if not patch and not build:
        raise ProjectError(f"{name} has no patch and no build in {PATCHES}/")
    text = without_source(project.text, name) if build else project.text
    version = patch.wheel.version if patch else version_of(build or "")
    # Only the constraint that apply adds, for a package that is not a direct dependency.
    if not project.direct(name) and constraint(name, version) in project.constraints():
        text = without_constraint(text, constraint(name, version))
    for path in [path for path in (patch.path if patch else None, build) if path]:
        inside(project.root, path)  # refused now, before anything is written
        if os.path.lexists(project.root / path):
            say(f"{name}: remove {path}")
    show(project.text, text)
    if not yes:
        say(f"Run uvpatch remove {name} --yes to remove them.")
        return 1
    pyproject = unchanged(project)
    if text != project.text:
        write(pyproject, text.encode(), stat.S_IMODE(pyproject.stat().st_mode))
    if patch:
        os.unlink(inside(project.root, patch.path))
    if build:
        remove(project.root, build)
    say(f"Done. Run uv sync to install {name} from the index again.")
    return 0


def package(value: str) -> str:
    if not NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(f"not a package name: {value!r}")
    return normalize(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="uvpatch",
        description="Patch dependencies of a uv project. edit unpacks a locked wheel, save "
        "writes your changes to patches/, apply builds patched wheels and points "
        "[tool.uv.sources] at them, check verifies all of that against uv.lock, and remove "
        "drops a patch again.",
        epilog="Exit status: 0 when nothing is left to do, 1 when something is (changes to "
        "apply or remove, a patch that no longer fits uv.lock, nothing to save), 2 on errors.",
    )
    parser.add_argument("--version", action="version", version=version("isumitjha-uvpatch"))
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--project",
        type=Path,
        default=Path(),
        metavar="DIR",
        help="the folder with pyproject.toml and uv.lock (default: the current folder)",
    )
    named = argparse.ArgumentParser(add_help=False)
    named.add_argument("package", type=package, help="the name of a locked package")
    commands.add_parser(
        "edit", parents=[common, named], help=f"unpack the locked wheel into {SCRATCH}/PACKAGE"
    )
    commands.add_parser(
        "save",
        parents=[common, named],
        help=f"save your changes as {PATCHES}/PACKAGE+VERSION.patch",
    )
    applier = commands.add_parser(
        "apply", parents=[common], help="build patched wheels and point pyproject.toml at them"
    )
    applier.add_argument(
        "--yes", action="store_true", help="write the changes; without it, show them"
    )
    commands.add_parser(
        "check", parents=[common], help="verify every patch against uv.lock and pyproject.toml"
    )
    remover = commands.add_parser(
        "remove", parents=[common, named], help="drop the patch of PACKAGE, its build and source"
    )
    remover.add_argument(
        "--yes", action="store_true", help="remove them; without it, show what would go"
    )
    args = parser.parse_args(argv)
    try:
        project = Project(args.project.resolve())
        if args.command == "edit":
            return edit(project, args.package)
        if args.command == "save":
            return save(project, args.package)
        if args.command == "apply":
            return run_apply(project, args.yes)
        if args.command == "remove":
            return run_remove(project, args.package, args.yes)
        return run_check(project)
    except (ProjectError, WheelError, PatchError, OSError) as exc:
        parser.exit(2, printable(f"uvpatch: {exc}\n"))
    except KeyboardInterrupt:
        parser.exit(130, "uvpatch: interrupted\n")


if __name__ == "__main__":
    raise SystemExit(main())
