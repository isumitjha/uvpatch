# uvpatch

[![CI](https://github.com/isumitjha/uvpatch/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/uvpatch/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

uv has nothing like npm's patch-package. When a dependency has a bug and the fix is not released yet, the choices are a fork, a vendored copy, or a script that patches the installed files after every `uv sync`, which is easy to forget and silently undone when someone does. The request for this in uv, [uv#7454](https://github.com/astral-sh/uv/issues/7454), has been open since 2024.

`uvpatch` saves your edits to a locked dependency as a patch file, builds a patched wheel from the exact wheel that `uv.lock` pins plus that patch, and points `[tool.uv.sources]` at it. You commit the patch and the wheel, so a plain `uv sync` installs the fix on every machine and in CI, with no extra step. `uvpatch check` fails as soon as the patch no longer matches what is locked.

It patches pure-Python packages, whether the project depends on them directly or only through other packages.

## Install

Requires Python 3.13+ and [uv](https://docs.astral.sh/uv/), on macOS or Linux.

```sh
uv tool install git+https://github.com/isumitjha/uvpatch
```

## Usage

Run it in the folder that holds `pyproject.toml` and `uv.lock`, or pass `--project DIR`. `edit` unpacks the locked wheel into `.uvpatch/NAME`:

```console
$ uvpatch edit tabulate
Unpacked tabulate 0.9.0 into .uvpatch/tabulate.
Edit the files there, then run: uvpatch save tabulate
```

Change the files there. `save` writes their difference to the original wheel as `patches/NAME+VERSION.patch`, and refuses a copy of a wheel that `uv.lock` no longer pins:

```console
$ uvpatch save tabulate
Saved patches/tabulate+0.9.0.patch (1 file changed).
Run uvpatch apply to build the patched wheel.
$ cat patches/tabulate+0.9.0.patch
uvpatch: tabulate 0.9.0
wheel: tabulate-0.9.0-py3-none-any.whl
index: https://pypi.org/simple
sha256: 024ca478df22e9340661486f85298cff5f6dcdba14f3813e8830015b9ed1948f

--- a/tabulate/__init__.py
+++ b/tabulate/__init__.py
@@ -29,7 +29,7 @@
 
 
 # minimum extra space in headers
-MIN_PADDING = 2
+MIN_PADDING = 1
 
 # Whether or not to preserve leading/trailing whitespace in data.
 PRESERVE_WHITESPACE = False
```

`apply` shows the wheel it would build and the exact change to `pyproject.toml`, and writes nothing:

```console
$ uvpatch apply
tabulate 0.9.0: build patches/10e87a6489d4/tabulate-0.9.0+patched-py3-none-any.whl
pyproject.toml:
  --- a/pyproject.toml
  +++ b/pyproject.toml
  @@ -3,3 +3,6 @@
   version = "0.1.0"
   requires-python = ">=3.13"
   dependencies = ["tabulate==0.9.0"]
  +
  +[tool.uv.sources]
  +tabulate = { path = "patches/10e87a6489d4/tabulate-0.9.0+patched-py3-none-any.whl" }
Run uvpatch apply --yes to write these changes.
```

`apply --yes` prints the same, writes it and ends with `Done. Run uv sync to install the patched packages.` Then:

```console
$ uv sync
Resolved 2 packages in 3ms
Installed 1 package in 1ms
 + tabulate==0.9.0+patched (from file:///home/me/app/patches/10e87a6489d4/tabulate-0.9.0+patched-py3-none-any.whl)
$ uvpatch check
tabulate 0.9.0: patches/tabulate+0.9.0.patch applies and is installed from patches/10e87a6489d4/tabulate-0.9.0+patched-py3-none-any.whl
  made from tabulate-0.9.0-py3-none-any.whl, sha256 024ca478df22e9340661486f85298cff5f6dcdba14f3813e8830015b9ed1948f, listed on https://pypi.org/simple
```

Commit `patches/`, `pyproject.toml` and `uv.lock`. `.uvpatch/` keeps itself out of git: it holds a `.gitignore` that lists everything in it.

`check` exits 1, with the reason, when the patch was made for another version than `uv.lock` pins now, when it no longer applies to the locked wheel, when the committed wheel differs in any byte from a fresh build of the patch, when `pyproject.toml` does not point at it, or when `uv.lock` does not install it yet. It asks the index about the original wheels and downloads them, so run it in CI next to `uv sync --locked`:

```yaml
- run: uv sync --locked
- run: uvx --from git+https://github.com/isumitjha/uvpatch@v0.1.0 uvpatch check
```

| Exit code | Meaning |
| --------- | ------- |
| 0 | Nothing left to do: unpacked (`edit`), saved (`save`), everything applied (`apply`), every patch applies and is installed (`check`), or removed (`remove --yes`) |
| 1 | Something is left: no changes to save (`save`), changes to write or a patch that does not fit `uv.lock` (`apply`), a problem found (`check`), or files to remove (`remove`) |
| 2 | Invalid options, a package that cannot be patched or has no patch to remove, a download that does not match `uv.lock`, an unsafe or damaged wheel or patch, or a `pyproject.toml` it cannot change exactly |
| 130 | Interrupted |

### Changing a patch

`uvpatch edit NAME` unpacks the locked wheel with the saved patch applied. Edit, `save`, `apply --yes` and `uv sync` as before; `save` writes the whole patch again from the original wheel.

Each build goes into a folder named after the start of its sha256, so the path in `pyproject.toml`, and with it `uv.lock`, changes whenever the build does. That matters: uv does not hash a wheel at a locked path again, so a new build at the old path would fail `uv sync` with a hash mismatch. `apply` removes the build it replaces.

### Upgrading a patched package

While the source is in `pyproject.toml`, uv installs the patched build whatever version the requirement asks for, and `uv lock --upgrade` leaves it alone. To move to a new version:

1. Delete the package's line from `[tool.uv.sources]`, and its `NAME==VERSION` from `constraint-dependencies` if `apply` added one. Update the requirement and run `uv lock`.
2. `uvpatch check` now reports that the patch was made for the old version.
3. `uvpatch edit NAME` unpacks the new version and applies the old patch if every change still fits, also where the lines have moved, and says so. If a change does not fit, it says which, and unpacks the new version without the patch. Check the result or make the change again, then `uvpatch save NAME`, which replaces the old patch.
4. `uvpatch apply --yes` and `uv sync`. Delete the old build's folder in `patches/`.

### Removing a patch

Once the fix is released, `uvpatch remove NAME` shows the patch, its build and the line in `pyproject.toml` that would go:

```console
$ uvpatch remove tabulate
tabulate: remove patches/tabulate+0.9.0.patch
tabulate: remove patches/10e87a6489d4/tabulate-0.9.0+patched-py3-none-any.whl
pyproject.toml:
  --- a/pyproject.toml
  +++ b/pyproject.toml
  @@ -3,6 +3,3 @@
   version = "0.1.0"
   requires-python = ">=3.13"
   dependencies = ["tabulate==0.9.0"]
  -
  -[tool.uv.sources]
  -tabulate = { path = "patches/10e87a6489d4/tabulate-0.9.0+patched-py3-none-any.whl" }
Run uvpatch remove tabulate --yes to remove them.
```

`uvpatch remove NAME --yes` removes them, and `uv sync` then installs the package from the index again. The table goes too if the line was its only entry; every other line stays as it is. A source that `uvpatch` did not write is never removed.

## How it works

- **The locked wheel.** `edit` reads the package's entry in `uv.lock`, picks its pure-Python wheel and downloads it from the URL there. It refuses the wheel unless its sha256 matches `uv.lock`, it has one `.dist-info` folder for that version, it installs as pure Python (`Root-Is-Purelib`), and every file matches its hash in the wheel's `RECORD`. Downloads are kept in `~/.cache/uvpatch` (or `$XDG_CACHE_HOME/uvpatch`) and checked against the hash again on every use.
- **The patch.** A unified diff of the original wheel's files against your copy, after a header that names the wheel, the index it comes from and its sha256, as `uv.lock` has them. `git apply` reads it too, except that it skips new or deleted empty files. Applying it is strict: every change must match at its line number, with no offset or fuzz, and a missing line end is only accepted on a file's last line, so a patch cannot change a line it does not show. Only `edit` looks further, for a patch made for another version, and only to give you a starting point to check.
- **The patched wheel.** The locked wheel's files with the patch applied, and the version changed to `VERSION+patched` in the file name, in the `.dist-info` and `.data` folder names and in `METADATA`. `RECORD` is written again for the new files, and signatures of the old one are dropped. Files are stored uncompressed, so the same patch gives the same bytes with every Python and zlib: `apply` changes nothing when nothing changed, and `check` compares the committed wheel with a fresh build byte for byte.
- **`pyproject.toml`.** `apply` adds one line to `[tool.uv.sources]`, or the table at the end of the file if there is none, and leaves every other line as it is, line endings included. Before writing, it checks that the result parses to the same data plus that one source, and otherwise refuses and prints the line to add yourself.
- **Dependencies of dependencies.** uv ignores `[tool.uv.sources]` for a package the project does not depend on directly, unless the package is also in `constraint-dependencies`. For such a package `apply` also adds `"NAME==VERSION"` there, in `[tool.uv]` (or a new `[tool.uv]` table), which keeps it at the version the patch was made for. It does not become a dependency of the project, `check` fails without the constraint, and `remove` takes it out again.

After `uv lock`, `uv.lock` pins the patched wheel and no longer mentions the original one, and a patch file can be edited like any other. So from then on `uvpatch` only accepts the wheel that a patch names if its index is one the project configures (in `[[tool.uv.index]]`, or PyPI unless one of those is the default) and that index lists the wheel with that sha256. An index that only `uv.lock` names does not count: a package from any index can be added to `uv.lock` without failing `uv lock --check`. It downloads the wheel from where the index says: a patch holds no URL. `check` prints the wheel, sha256 and index it verified.

## Safety

- **Nothing runs.** `uvpatch` never imports, builds or runs the package it patches, and starts no other program: unpacking, diffing, patching and building the wheel happen in Python.
- **Verified input.** A wheel is used only when its sha256 matches `uv.lock` or, once `uv.lock` installs the build, when the project's index lists it with the sha256 in the patch. Its `RECORD` must match every file. A download that stops early or comes back different is refused before anything is written.
- **Safe file names.** File names that are absolute or contain `..`, backslashes, colons or control characters, symlinks, names that a case-insensitive file system would store as one file, or as a file and a folder (in the wheel or in a patched build), and archives that unpack to more than 1 GiB are refused. `.uvpatch/NAME` is unpacked into a new temporary folder and renamed when complete, so a failure leaves nothing behind.
- **No symlinks.** Nothing is written or removed through a symlink in the project: a symlinked `patches/`, build folder, `.uvpatch/` or `pyproject.toml` is refused, since a cloned repository can contain symlinks to anywhere.
- **Dry run first.** `apply` and `remove` write nothing without `--yes`. With it, `apply` writes only the new wheels and the lines it showed in `pyproject.toml`, and removes the builds those lines replace; `remove` removes only what it listed. `pyproject.toml` is not written if it changed while `uvpatch` ran, and a source in `[tool.uv.sources]` that `uvpatch` did not write is never replaced or removed. Every file is written to a temporary file and renamed into place.
- **Network.** Only `https` URLs without credentials, and redirects only to `https`. A download stops after 60 seconds without data, 10 minutes in all, or 256 MiB. No token or credential is read or sent.
- **Output.** Control characters are dropped from everything printed.

## Limits

- **Pure Python only.** Packages with platform-specific wheels (compiled extensions), and packages that have only a source distribution in `uv.lock`, are refused with the reason.
- **Package indexes only.** The package must come from an index whose wheels `uv.lock` lists with a URL and sha256. Git, path and URL sources, local indexes (which uv locks without hashes), and indexes that need a login are not supported. Once `uv.lock` installs a build, the index must be PyPI or listed in `[[tool.uv.index]]`; one set only in `uv.toml` or the environment is not trusted.
- **One version per package.** A `uv.lock` that pins several versions of the package, one per platform or Python version, is refused.
- **Text files.** A patch holds changes to text files. Changing a binary file, renaming a file or changing its permissions is not supported.
- **Size.** Builds are stored uncompressed, so they are a few times the size of the original wheel (tabulate's 35 KB wheel gives a 130 KB build).
- **Index pages with hashes.** Once `uv.lock` installs a build, `check` needs the index to list sha256 hashes for its files, as PyPI and most indexes do (PEP 691 JSON or `#sha256=` links in PEP 503 HTML).
- **One project.** Run it in the folder with `uv.lock`; in a workspace that is the root, and only the root `pyproject.toml` is read and changed.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

Tests build their own wheels and serve them from a stand-in for the package index, so they need no network. One test runs the whole workflow against the real `uv`, offline, and checks that a plain `uv sync` installs the patched wheel. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
