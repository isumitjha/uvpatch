"""Read uv.lock and pyproject.toml, and add a path source to pyproject.toml with a minimal edit."""

import copy
import re
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PATCHES = "patches"  # patch files and the wheels built from them; both are committed
PYPI = "https://pypi.org/simple"
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
VERSION = re.compile(r"[0-9][A-Za-z0-9.!+]*")
SHA256 = re.compile(r"[0-9a-f]{64}")
WHEEL_NAME = re.compile(
    r"(?P<dist>[A-Za-z0-9_.]+)-(?P<version>[A-Za-z0-9_.!+]+)(?:-[0-9][A-Za-z0-9_.]*)?"
    r"-(?P<python>[A-Za-z0-9_.]+)-(?P<abi>[A-Za-z0-9_.]+)-(?P<platform>[A-Za-z0-9_.]+)\.whl"
)
# A patched build: in a folder named after the start of the wheel's sha256, so that its path,
# and with it uv.lock, changes whenever its contents do. uv does not hash a path wheel again.
BUILD = re.compile(r"patches/[0-9a-f]{12}/([A-Za-z0-9_.!+-]+\.whl)")
SOURCES_TABLE = re.compile(r"\s*\[\s*tool\s*\.\s*uv\s*\.\s*sources\s*\]\s*(?:#.*)?")
UV_TABLE = re.compile(r"\s*\[\s*tool\s*\.\s*uv\s*\]\s*(?:#.*)?")
CONSTRAINTS = re.compile(r"(\s*constraint-dependencies\s*=\s*\[)(.*)(\]\s*(?:#.*)?)")
CONSTRAINTS_KEY = re.compile(r"\s*constraint-dependencies\s*=\s*\[")
TABLE = re.compile(r"\s*\[")
KEY = re.compile(r'\s*"?([A-Za-z0-9._-]+)"?\s*=')


class ProjectError(Exception):
    pass


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def patched_version(version: str) -> str:
    """The version of the patched build: `+patched`, or `.patched` after an existing label."""
    return f"{version}.patched" if "+" in version else f"{version}+patched"


@dataclass(frozen=True)
class Locked:
    """A pure-Python wheel on a package index that uv.lock pins. Each patch records the one it
    was made from, without the URL: a patch can be edited, so it never says where to download."""

    name: str  # normalized
    version: str
    filename: str
    index: str  # the index it comes from, as uv.lock names it
    sha256: str
    url: str = ""  # where to download it, from uv.lock or from the index's own listing

    @property
    def patched_filename(self) -> str:
        dist, _, rest = self.filename.partition("-")
        return f"{dist}-{patched_version(self.version)}-{rest.partition('-')[2]}"

    def same(self, other: "Locked") -> bool:
        """Whether both are the same file on the same index, wherever it is downloaded from."""
        return (self.filename, self.index, self.sha256) == (
            other.filename,
            other.index,
            other.sha256,
        )


def secure(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" and not parts.username and not parts.password


def locked(
    name: str, version: str, filename: str, index: str, sha256: str, url: str = ""
) -> Locked:
    """A Locked wheel, if every field is one that uvpatch can safely use in file names."""
    match = WHEEL_NAME.fullmatch(filename)
    if not (NAME.fullmatch(name) and name == normalize(name) and VERSION.fullmatch(version)):
        raise ProjectError(f"unexpected package name or version: {name} {version}")
    if not match or normalize(match["dist"]) != name or match["version"] != version:
        raise ProjectError(f"{name} {version}: unexpected wheel {filename}")
    if (match["abi"], match["platform"]) != ("none", "any"):
        raise ProjectError(
            f"{name} {version} has platform-specific wheels, such as {filename}; "
            "uvpatch patches pure-Python packages only"
        )
    named = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rpartition("/")[2])
    if not secure(index) or url and (not secure(url) or named != filename):
        raise ProjectError(f"{filename}: uvpatch only uses https URLs without credentials")
    if not SHA256.fullmatch(sha256):
        raise ProjectError(f"{filename}: no sha256 hash")
    return Locked(name, version, filename, index.rstrip("/"), sha256, url)


def read(path: Path) -> tuple[str, dict[str, Any]]:
    try:
        text = path.read_bytes().decode("utf-8")  # bytes, so that CRLF line ends are kept
        return text, tomllib.loads(text)
    except FileNotFoundError:
        raise ProjectError(f"no {path.name} in {path.parent}") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProjectError(f"cannot read {path.name}: {exc}") from exc


class Project:
    """The pyproject.toml and uv.lock in one folder."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.text, self.data = read(root / "pyproject.toml")
        _, lock = read(root / "uv.lock")
        if lock.get("version") != 1:
            raise ProjectError("uv.lock has a format version uvpatch does not know")
        packages = lock.get("package", [])
        self.packages = [p for p in packages if isinstance(p, dict)]

    def entry(self, name: str) -> dict[str, Any]:
        found = [p for p in self.packages if normalize(str(p.get("name", ""))) == name]
        if not found:
            raise ProjectError(f"{name} is not in uv.lock")
        if len(found) > 1:
            raise ProjectError(f"uv.lock has {len(found)} versions of {name}; uvpatch handles one")
        return found[0]

    def index_wheel(self, entry: dict[str, Any]) -> Locked:
        """The pure-Python wheel that uv.lock pins for a package from a package index."""
        name, version = normalize(str(entry.get("name"))), str(entry.get("version"))
        source = entry.get("source", {})
        if "registry" not in source:
            kind = next(iter(source), "unknown")
            raise ProjectError(f"{name} {version} comes from a {kind} source, not a package index")
        wheels = [wheel for wheel in entry.get("wheels", []) if isinstance(wheel, dict)]
        if not wheels:
            raise ProjectError(
                f"{name} {version} has no wheel in uv.lock, only a source distribution; "
                "uvpatch patches pure-Python wheels only"
            )
        found = []
        for wheel in wheels:
            if "url" not in wheel:
                raise ProjectError(
                    f"uv.lock has no URL and hash for the wheels of {name} {version}, "
                    "as for a local index; uvpatch only uses wheels it can verify"
                )
            algorithm, _, digest = str(wheel.get("hash", "")).partition(":")
            url = str(wheel["url"])
            filename = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rpartition("/")[2])
            digest = digest if algorithm == "sha256" else ""
            candidate = locked(name, version, filename, str(source["registry"]), digest, url)
            tags = WHEEL_NAME.fullmatch(candidate.filename)
            if tags and any(tag.startswith("py3") for tag in tags["python"].split(".")):
                found.append(candidate)
        if len(found) != 1:
            raise ProjectError(f"{name} {version}: uv.lock has no single wheel for Python 3")
        return found[0]

    def installed_build(self, entry: dict[str, Any], wheel: Locked) -> str | None:
        """The path of the patched build of `wheel` that uv.lock installs, if it installs one."""
        path = entry.get("source", {}).get("path")
        match = BUILD.fullmatch(path) if isinstance(path, str) else None
        if match and match[1] == wheel.patched_filename:
            return path if entry.get("version") == patched_version(wheel.version) else None
        return None

    def indexes(self) -> set[str]:
        """The package indexes this project configures: those in [[tool.uv.index]], and PyPI
        unless one of those replaces it as the default. Not every index that uv.lock names: a
        package from another index can be added to uv.lock and still pass `uv lock --check`."""
        configured = self.data.get("tool", {}).get("uv", {}).get("index", [])
        configured = [index for index in configured if isinstance(index, dict)]
        urls = [index.get("url") for index in configured]
        if not any(index.get("default") is True for index in configured):
            urls.append(PYPI)
        return {url.rstrip("/") for url in urls if isinstance(url, str)}

    def direct(self, name: str) -> bool:
        """Whether `name` is a direct dependency: uv ignores [tool.uv.sources] for the others."""
        project = self.data.get("project", {})
        groups = [
            project.get("dependencies", []),
            *project.get("optional-dependencies", {}).values(),
            *self.data.get("dependency-groups", {}).values(),
            self.data.get("tool", {}).get("uv", {}).get("dev-dependencies", []),
        ]
        for group in groups:
            for requirement in group if isinstance(group, list) else []:
                match = NAME.match(requirement.strip()) if isinstance(requirement, str) else None
                if match and normalize(match[0]) == name:
                    return True
        return False

    def constraints(self) -> list[Any]:
        return self.data.get("tool", {}).get("uv", {}).get("constraint-dependencies", [])

    def source(self, name: str) -> Any:
        """The [tool.uv.sources] entry for `name`, if there is one."""
        sources = self.data.get("tool", {}).get("uv", {}).get("sources", {})
        return next((value for key, value in sources.items() if normalize(key) == name), None)


def ours(source: Any) -> str | None:
    """The path of the build that a [tool.uv.sources] entry points to, if uvpatch wrote it."""
    path = source.get("path") if isinstance(source, dict) and len(source) == 1 else None
    return path if isinstance(path, str) and BUILD.fullmatch(path) else None


def with_source(text: str, name: str, path: str) -> str:
    """`text` with `name = { path = "..." }` in [tool.uv.sources]: replacing the line for `name`
    in that table, else added after its last entry, else in a new table at the end of the file.
    Raises ProjectError unless the result parses to the same data plus that one source."""
    newline = "\r\n" if "\r\n" in text else "\n"
    entry = f'{name} = {{ path = "{path}" }}'
    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, line in enumerate(lines) if SOURCES_TABLE.fullmatch(line.rstrip("\r\n"))), None
    )
    if start is None:
        ending = "" if not text or text.endswith("\n") else newline
        new = f"{text}{ending}{newline}[tool.uv.sources]{newline}{entry}{newline}"
    else:
        end = next((i for i in range(start + 1, len(lines)) if TABLE.match(lines[i])), len(lines))
        table = range(start + 1, end)
        same = [i for i in table if (key := KEY.match(lines[i])) and normalize(key[1]) == name]
        if same:  # replaced, but a comment after it is kept
            comment = lines[same[0]].rstrip("\r\n").partition("}")[2]
            lines[same[0]] = entry + (comment if comment.lstrip().startswith("#") else "") + newline
        else:
            content = [
                i for i in table if lines[i].strip() and not lines[i].lstrip().startswith("#")
            ]
            last = content[-1] if content else start
            if not lines[last].endswith("\n"):
                lines[last] += newline
            lines.insert(last + 1, entry + newline)
        new = "".join(lines)
    expected = copy.deepcopy(tomllib.loads(text))
    sources = expected.setdefault("tool", {}).setdefault("uv", {}).setdefault("sources", {})
    for key in [key for key in sources if normalize(key) == name]:
        del sources[key]
    sources[name] = {"path": path}
    try:
        same_data = tomllib.loads(new) == expected
    except tomllib.TOMLDecodeError:
        same_data = False
    if not same_data:
        raise ProjectError(
            "cannot add the source to pyproject.toml without changing anything else; "
            f"add this line to its [tool.uv.sources] table yourself:\n  {entry}"
        )
    return new


def bare(data: dict[str, Any]) -> dict[str, Any]:
    """`data` without an empty [tool.uv.sources], [tool.uv] or [tool]: the same to uv."""
    data = copy.deepcopy(data)
    tool = data.get("tool", {})
    uv = tool.get("uv", {})
    if uv.get("sources") == {}:
        del uv["sources"]
    if uv.get("constraint-dependencies") == []:
        del uv["constraint-dependencies"]
    if tool.get("uv") == {}:
        del tool["uv"]
    if data.get("tool") == {}:
        del data["tool"]
    return data


def without_source(text: str, name: str) -> str:
    """`text` without the line for `name` in [tool.uv.sources], and without the table if that
    was its only entry. Raises ProjectError unless the result parses to the same data without
    that source."""
    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, line in enumerate(lines) if SOURCES_TABLE.fullmatch(line.rstrip("\r\n"))), None
    )
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if TABLE.match(lines[i])), len(lines))
        table = range(start + 1, end)
        same = [i for i in table if (key := KEY.match(lines[i])) and normalize(key[1]) == name]
        if len(same) == 1:
            del lines[same[0]]
            end -= 1
            if not any(lines[i].strip() for i in range(start + 1, end)):
                # The table held nothing else: remove it, with the blank line before it at the end.
                at_end = end == len(lines) and start > 0 and not lines[start - 1].strip()
                del lines[start - at_end : end]
    new = "".join(lines)
    expected = tomllib.loads(text)
    sources = expected.get("tool", {}).get("uv", {}).get("sources", {})
    for key in [key for key in sources if normalize(key) == name]:
        del sources[key]
    try:
        same_data = bare(tomllib.loads(new)) == bare(expected)
    except tomllib.TOMLDecodeError:
        same_data = False
    if new == text or not same_data:
        raise ProjectError(
            f"cannot remove the source of {name} from pyproject.toml without changing anything "
            "else; delete its line in [tool.uv.sources] yourself"
        )
    return new


def constraint(name: str, version: str) -> str:
    """What apply adds to constraint-dependencies for a package that is not a direct dependency:
    uv applies [tool.uv.sources] to the packages listed there too."""
    return f"{name}=={version}"


def checked(text: str, new: str, expected: dict[str, Any], failure: str) -> str:
    """`new`, if it parses to `expected`, with lists of constraints in any order."""

    def comparable(data: dict[str, Any]) -> dict[str, Any]:
        data = bare(data)
        uv = data.get("tool", {}).get("uv", {})
        if isinstance(uv.get("constraint-dependencies"), list):
            uv["constraint-dependencies"] = sorted(map(str, uv["constraint-dependencies"]))
        return data

    try:
        if new != text and comparable(tomllib.loads(new)) == comparable(expected):
            return new
    except tomllib.TOMLDecodeError:
        pass
    raise ProjectError(failure)


def with_constraint(text: str, entry: str) -> str:
    """`text` with `entry` added to constraint-dependencies in [tool.uv]: to the list if there is
    one, else as a new line in [tool.uv], else in a new [tool.uv] table at the end of the file."""
    newline = "\r\n" if "\r\n" in text else "\n"
    quoted = f'"{entry}"'
    lines = text.splitlines(keepends=True)
    key = next((i for i, line in enumerate(lines) if CONSTRAINTS_KEY.match(line)), None)
    table = next(
        (i for i, line in enumerate(lines) if UV_TABLE.fullmatch(line.rstrip("\r\n"))), None
    )
    if key is not None and (match := CONSTRAINTS.fullmatch(lines[key].rstrip("\r\n"))):
        items = match[2].rstrip()
        comma = "" if not items.strip() else " " if items.endswith(",") else ", "
        lines[key] = f"{match[1]}{items}{comma}{quoted}{match[3]}{newline}"
    elif key is not None:  # a list over several lines: the new item goes first
        lines.insert(key + 1, f"    {quoted},{newline}")
    elif table is not None:
        lines.insert(table + 1, f"constraint-dependencies = [{quoted}]{newline}")
    else:
        ending = "" if not text or text.endswith("\n") else newline
        lines.append(
            f"{ending}{newline}[tool.uv]{newline}constraint-dependencies = [{quoted}]{newline}"
        )
    expected = copy.deepcopy(tomllib.loads(text))
    uv = expected.setdefault("tool", {}).setdefault("uv", {})
    uv["constraint-dependencies"] = [*uv.get("constraint-dependencies", []), entry]
    failure = (
        "cannot add the constraint to pyproject.toml without changing anything else; add "
        f"{quoted} to constraint-dependencies in its [tool.uv] table yourself"
    )
    return checked(text, "".join(lines), expected, failure)


def without_constraint(text: str, entry: str) -> str:
    """`text` without `entry` in constraint-dependencies, and without the list and the [tool.uv]
    table if nothing else is left in them."""
    quoted = f'"{entry}"'
    lines = text.splitlines(keepends=True)
    found = [i for i, line in enumerate(lines) if quoted in line]
    if len(found) == 1:
        line = lines[found[0]]
        match = CONSTRAINTS.fullmatch(line.rstrip("\r\n"))
        if (match[2] if match else line).strip().rstrip(",").strip() == quoted:
            del lines[found[0]]  # the whole list, or the item's own line in a longer one
        elif f"{quoted}, " in line:
            lines[found[0]] = line.replace(f"{quoted}, ", "", 1)
        else:
            lines[found[0]] = line.replace(f", {quoted}", "", 1)
        table = next(
            (i for i, line in enumerate(lines) if UV_TABLE.fullmatch(line.rstrip("\r\n"))), None
        )
        if table is not None:
            end = next(
                (i for i in range(table + 1, len(lines)) if TABLE.match(lines[i])), len(lines)
            )
            if not any(lines[i].strip() for i in range(table + 1, end)):
                at_end = end == len(lines) and table > 0 and not lines[table - 1].strip()
                del lines[table - at_end : end]
    expected = copy.deepcopy(tomllib.loads(text))
    uv = expected.get("tool", {}).get("uv", {})
    uv["constraint-dependencies"] = [c for c in uv.get("constraint-dependencies", []) if c != entry]
    failure = (
        "cannot remove the constraint from pyproject.toml without changing anything else; "
        f"remove {quoted} from constraint-dependencies in [tool.uv] yourself"
    )
    return checked(text, "".join(lines), expected, failure)
