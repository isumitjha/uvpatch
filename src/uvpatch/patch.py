"""Unified diffs between a wheel's files and an edited copy, and applying them exactly.

A patch file starts with a header that names the wheel it was made from, then a blank line,
then a unified diff (`--- a/PATH`, `+++ b/PATH`, hunks), as `git apply` and `patch -p1` read
it. Applying is strict: every hunk must match at its line number, with no offset or fuzz.
"""

import difflib
import re
from dataclasses import dataclass, field

from uvpatch.wheel import WheelError, check_path

HUNK = re.compile(rb"@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@.*\n?")
NO_NEWLINE = b"\\ No newline at end of file\n"
HEADER = ("uvpatch", "wheel", "index", "sha256")


class PatchError(Exception):
    pass


def split_lines(data: bytes) -> list[bytes]:
    """Lines with their endings, split at \\n only, as diff and patch do."""
    lines = [line + b"\n" for line in data.split(b"\n")]
    lines[-1] = lines[-1][:-1]
    return lines if lines[-1] else lines[:-1]


@dataclass
class Hunk:
    start: int  # first old line, counted from 1 (0 when inserting into an empty file)
    old: list[bytes] = field(default_factory=list)  # context and removed lines
    new: list[bytes] = field(default_factory=list)  # context and added lines


@dataclass
class FilePatch:
    old: str | None  # None for a new file
    new: str | None  # None for a deleted file
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.old or self.new or ""


def diff_file(path: str, old: bytes | None, new: bytes | None) -> bytes:
    if b"\0" in (old or b"") or b"\0" in (new or b""):
        raise PatchError(f"{path} is a binary file; uvpatch only saves changes to text files")
    try:
        check_path(path)
    except WheelError as exc:
        raise PatchError(str(exc)) from exc
    before = b"a/" + path.encode() if old is not None else b"/dev/null"
    after = b"b/" + path.encode() if new is not None else b"/dev/null"
    lines = difflib.diff_bytes(
        difflib.unified_diff, split_lines(old or b""), split_lines(new or b""), before, after
    )
    output = b"".join(line if line.endswith(b"\n") else line + b"\n" + NO_NEWLINE for line in lines)
    # A new or deleted empty file has no lines to compare, but is still a change.
    return output or b"--- " + before + b"\n+++ " + after + b"\n"


def diff(old: dict[str, bytes], new: dict[str, bytes]) -> bytes:
    """The unified diff that turns the files in `old` into those in `new`."""
    return b"".join(
        diff_file(path, old.get(path), new.get(path))
        for path in sorted(old.keys() | new.keys())
        if old.get(path) != new.get(path)
    )


def path_of(line: bytes, marker: bytes, prefix: bytes) -> str | None:
    if not line.startswith(marker) or not line.endswith(b"\n"):
        raise PatchError(f"expected a line starting with {marker.decode()!r}")
    name = line[len(marker) : -1]
    if name == b"/dev/null":
        return None
    if not name.startswith(prefix):
        raise PatchError(f"expected {prefix.decode()}PATH after {marker.decode().strip()}")
    try:
        return check_path(name[len(prefix) :].decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise PatchError("a file name in the patch is not UTF-8") from exc
    except WheelError as exc:
        raise PatchError(str(exc)) from exc


def parse(data: bytes) -> tuple[dict[str, str], list[FilePatch]]:
    """The header and the changes in a patch file."""
    lines = split_lines(data)
    header: dict[str, str] = {}
    i = 0
    while i < len(lines) and lines[i].strip():
        key, colon, value = lines[i].decode("utf-8", "replace").partition(":")
        if not colon or key not in HEADER or key in header:
            raise PatchError(f"line {i + 1}: unexpected header line")
        header[key] = value.strip()
        i += 1
    if set(header) != set(HEADER):
        raise PatchError(f"the header needs {', '.join(HEADER)}, then a blank line")
    i += 1
    files: list[FilePatch] = []
    while i < len(lines):
        try:
            change = FilePatch(path_of(lines[i], b"--- ", b"a/"), None)
            change.new = path_of(lines[i + 1] if i + 1 < len(lines) else b"", b"+++ ", b"b/")
        except PatchError as exc:
            raise PatchError(f"line {i + 1}: {exc}") from exc
        if change.old and change.new and change.old != change.new:
            raise PatchError(f"line {i + 1}: renames are not supported")
        if change.old is None and change.new is None or any(f.path == change.path for f in files):
            raise PatchError(f"line {i + 1}: {change.path or '/dev/null'} is changed twice")
        i += 2
        while i < len(lines) and lines[i].startswith(b"@@ "):
            i = read_hunk(lines, i, change)
        if not change.hunks and change.old and change.new:
            raise PatchError(f"line {i + 1}: {change.path} has no changes")
        files.append(change)
    return header, files


def read_hunk(lines: list[bytes], i: int, change: FilePatch) -> int:
    """Read the hunk that starts at `lines[i]` into `change`; returns the next line's index."""
    match = HUNK.fullmatch(lines[i])
    if not match:
        raise PatchError(f"line {i + 1}: malformed hunk header")
    old_count = 1 if match[2] is None else int(match[2])
    new_count = 1 if match[4] is None else int(match[4])
    hunk = Hunk(int(match[1]))
    change.hunks.append(hunk)
    i += 1
    while len(hunk.old) < old_count or len(hunk.new) < new_count:
        line = lines[i] if i < len(lines) else b""
        tag, text = line[:1], line[1:]
        if line == b"\n":  # an empty context line whose leading space an editor removed
            tag, text = b" ", b"\n"
        if tag not in (b" ", b"-", b"+") or not line.endswith(b"\n"):
            raise PatchError(f"line {i + 1}: the hunk is shorter than its header says")
        if lines[i + 1 : i + 2] == [NO_NEWLINE]:
            text = text[:-1]
            i += 1
        if tag in (b" ", b"-"):
            hunk.old.append(text)
        if tag in (b" ", b"+"):
            hunk.new.append(text)
        i += 1
    if len(hunk.old) != old_count or len(hunk.new) != new_count:
        raise PatchError(f"line {i}: the hunk is longer than its header says")
    return i


def nearest(source: list[bytes], old: list[bytes], start: int, low: int) -> int:
    """Where `old` is in `source`, not before `low` and as near to `start` as possible; `start`
    if it is nowhere."""
    found = [i for i in range(low, len(source) - len(old) + 1) if source[i : i + len(old)] == old]
    return min(found, key=lambda i: (abs(i - start), i), default=start)


def apply(
    files: dict[str, bytes], changes: list[FilePatch], moved: bool = False
) -> dict[str, bytes]:
    """`files` with the changes made. Raises PatchError if any hunk does not match exactly at
    its line number or, with `moved`, anywhere after the previous hunk, the nearest place first:
    for a patch made for another version of the files."""
    result = dict(files)
    for change in changes:
        if change.old is None and change.path in result:
            raise PatchError(f"{change.path} should be new, but the wheel already has it")
        if change.old is not None and change.old not in result:
            raise PatchError(f"{change.old} is not in the wheel")
        source = split_lines(result[change.old]) if change.old is not None else []
        output: list[bytes] = []
        position = shift = 0
        for hunk in change.hunks:
            start = (hunk.start - 1 if hunk.old else hunk.start) + shift
            if moved:
                start = nearest(source, hunk.old, start, position)
                shift = start - (hunk.start - 1 if hunk.old else hunk.start)
            matches = source[start : start + len(hunk.old)] == hunk.old
            if start < position or start > len(source) or not matches:
                raise PatchError(f"{change.path}: the change at line {hunk.start} does not match")
            output += source[position:start] + hunk.new
            position = start + len(hunk.old)
        output += source[position:]
        # A "\\ No newline at end of file" marker that is not at the end would join two lines.
        if any(not line.endswith(b"\n") for line in output[:-1]):
            raise PatchError(f"{change.path}: a line without a line end is not the file's last")
        if change.new is None:
            if output:
                raise PatchError(f"{change.path}: the file to delete has other contents")
            del result[change.path]
        else:
            result[change.new] = b"".join(output)
    return result
