import random

import pytest

from uvpatch.patch import PatchError, apply, diff, parse, split_lines

HEADER = b"uvpatch: demo 1.0\nwheel: w\nindex: i\nsha256: s\n\n"
LINES = [b"a\n", b"b\n", b"\n", b"c\r\n", b"  d\n", b"e", b"f\x0bg\n", b"-x\n", b"+y\n", b"@@\n"]


def round_trip(old, new):
    header, changes = parse(HEADER + diff(old, new))
    assert header == {"uvpatch": "demo 1.0", "wheel": "w", "index": "i", "sha256": "s"}
    return apply(old, changes)


def random_file(rng):
    return b"".join(rng.choice(LINES) for _ in range(rng.randrange(0, 30)))


def edit(rng, data):
    lines = split_lines(data)
    for _ in range(rng.randrange(1, 5)):
        at = rng.randrange(0, len(lines) + 1)
        action = rng.choice(("insert", "delete", "replace"))
        if action == "insert" or not lines:
            lines.insert(at, rng.choice(LINES))
        elif action == "delete":
            del lines[min(at, len(lines) - 1)]
        else:
            lines[min(at, len(lines) - 1)] = rng.choice(LINES)
    return b"".join(lines)


def test_split_lines_keeps_every_byte():
    assert split_lines(b"") == []
    assert split_lines(b"a") == [b"a"]
    assert split_lines(b"a\n") == [b"a\n"]
    assert split_lines(b"a\r\nb\x0c\n\nc") == [b"a\r\n", b"b\x0c\n", b"\n", b"c"]


def test_random_edits_round_trip():
    rng = random.Random(7)
    for _ in range(500):
        old = {f"f{i}.py": random_file(rng) for i in range(3)}
        new = {path: edit(rng, data) for path, data in old.items() if rng.random() < 0.8}
        if rng.random() < 0.5:
            new["added.py"] = random_file(rng)
        assert round_trip(old, new) == new


def test_new_and_deleted_empty_files():
    assert round_trip({"a": b""}, {"b": b""}) == {"b": b""}


CHANGE = HEADER + b"--- a/f\n+++ b/f\n@@ -2,3 +2,3 @@\n b\n-c\n+C\n d\n"
FILES = {"f": b"a\nb\nc\nd\ne\n"}


def test_a_change_applies_only_at_its_line():
    assert apply(FILES, parse(CHANGE)[1]) == {"f": b"a\nb\nC\nd\ne\n"}
    moved = {"f": b"x\n" + FILES["f"]}  # the same lines, one further down
    with pytest.raises(PatchError, match="the change at line 2 does not match"):
        apply(moved, parse(CHANGE)[1])


def test_a_missing_line_end_must_be_at_the_end_of_the_file():
    """A marker that is not at the end would join the next line to the added one, unseen."""
    files = {"f": b"def hello():\n    return 1\n"}
    glued = b"--- a/f\n+++ b/f\n@@ -1 +1,2 @@\n def hello():\n+    # note \n\\ No newline at end of file\n"
    with pytest.raises(PatchError, match="a line without a line end is not the file's last"):
        apply(files, parse(HEADER + glued)[1])


def test_an_insertion_without_context_goes_after_its_line():
    change = HEADER + b"--- a/f\n+++ b/f\n@@ -2,0 +3 @@\n+x\n"
    assert apply({"f": b"a\nb\nc\n"}, parse(change)[1]) == {"f": b"a\nb\nx\nc\n"}


def test_a_patch_for_another_version_may_have_moved():
    changes = parse(CHANGE + b"@@ -5 +5 @@\n-e\n+E\n")[1]
    moved = {"f": b"0\n1\n" + FILES["f"]}
    with pytest.raises(PatchError, match="does not match"):
        apply(moved, changes)
    assert apply(moved, changes, moved=True) == {"f": b"0\n1\na\nb\nC\nd\nE\n"}


def test_a_moved_change_goes_to_the_nearest_match():
    changes = parse(HEADER + b"--- a/f\n+++ b/f\n@@ -3 +3 @@\n-x\n+X\n")[1]
    assert apply({"f": b"x\n.\n.\n.\nx\n"}, changes, moved=True) == {"f": b"X\n.\n.\n.\nx\n"}
    assert apply({"f": b"x\n.\n.\nx\n"}, changes, moved=True) == {"f": b"x\n.\n.\nX\n"}
    with pytest.raises(PatchError, match="does not match"):
        apply({"f": b"y\n"}, changes, moved=True)


def test_an_empty_context_line_without_its_space_still_applies():
    files = {"f": b"a\n\nb\n"}
    change = HEADER + b"--- a/f\n+++ b/f\n@@ -1,3 +1,3 @@\n a\n\n-b\n+B\n"
    assert apply(files, parse(change)[1]) == {"f": b"a\n\nB\n"}


@pytest.mark.parametrize(
    ("files", "change", "message"),
    [
        (FILES, b"--- a/f\n+++ b/f\n@@ -2,3 +2,3 @@\n b\n-x\n+C\n d\n", "does not match"),
        ({}, b"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n+b\n", "f is not in the wheel"),
        (FILES, b"--- /dev/null\n+++ b/f\n@@ -0,0 +1 @@\n+a\n", "should be new"),
        (FILES, b"--- a/f\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n", "has other contents"),
        (FILES, b"--- a/f\n+++ b/f\n@@ -9,0 +10 @@\n+z\n", "line 9 does not match"),
        (
            FILES,
            b"--- a/f\n+++ b/f\n@@ -3 +3 @@\n-c\n+C\n@@ -2 +2 @@\n-b\n+B\n",
            "line 2 does not match",
        ),
    ],
)
def test_changes_that_do_not_fit_are_refused(files, change, message):
    with pytest.raises(PatchError, match=message):
        apply(files, parse(HEADER + change)[1])


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        (b"uvpatch: demo 1.0\n\n", "the header needs"),
        (HEADER.replace(b"index: i", b"link: i"), "unexpected header line"),
        (HEADER.replace(b"sha256: s\n", b"sha256: s\nsha256: t\n"), "unexpected header line"),
        (HEADER + b"diff --git a/f b/f\n", "expected a line starting with '--- '"),
        (HEADER + b"--- a/f\n", "expected a line starting with '\\+\\+\\+ '"),
        (HEADER + b"--- f\n+++ b/f\n", "expected a/PATH"),
        (HEADER + b"--- a/f\n+++ b/g\n@@ -1 +1 @@\n-a\n+b\n", "renames are not supported"),
        (HEADER + b"--- /dev/null\n+++ /dev/null\n", "changed twice"),
        (HEADER + b"--- a/f\n+++ b/f\n", "f has no changes"),
        (HEADER + b"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n+b\n" * 2, "f is changed twice"),
        (HEADER + b"--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n-a\n+b\n", "shorter than its header"),
        (HEADER + b"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n-b\n+c\n", "longer than its header"),
        (HEADER + b"--- a/f\n+++ b/f\n@@ -1 +1 @@\n*a\n", "shorter than its header"),
        (HEADER + b"--- a/f\n+++ b/f\n@@ -x +1 @@\n", "malformed hunk header"),
        (HEADER + b"--- a/f\n+++ b/f\n@@ -" + b"9" * 5000 + b" +1 @@\n", "malformed hunk header"),
        (HEADER + b"--- a/../f\n+++ b/../f\n", "unsafe file name"),
        (HEADER + b"--- a//etc/f\n+++ b//etc/f\n", "unsafe file name"),
        (HEADER + b"--- a/\xff\n+++ b/\xff\n", "not UTF-8"),
    ],
)
def test_malformed_patches_are_refused(patch, message):
    with pytest.raises(PatchError, match=message):
        parse(patch)


def test_binary_and_unsafe_files_are_not_diffed():
    with pytest.raises(PatchError, match="f is a binary file"):
        diff({"f": b"a"}, {"f": b"a\0"})
    with pytest.raises(PatchError, match="unsafe file name"):
        diff({}, {"../f": b"a"})
