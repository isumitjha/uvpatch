# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `remove NAME` drops a patch: its patch file, its build in `patches/` and its line in `[tool.uv.sources]` (with the table, if that was its only entry). It shows what would go and removes it only with `--yes`, and never removes a source that uvpatch did not write.
- `edit` applies a patch made for another version of the package when every change still fits, also where the lines have moved, and otherwise says which change does not fit. `apply` and `check` still need an exact match.
- Packages that the project only depends on through other packages can be patched. uv ignores `[tool.uv.sources]` for them unless they are in `constraint-dependencies`, so `apply` adds `"NAME==VERSION"` there too, `check` requires it and `remove` takes it out.

## [0.1.0]

### Added

- `edit NAME` unpacks the wheel that `uv.lock` pins for a package into `.uvpatch/NAME`, with its saved patch applied, after checking the wheel's sha256 against `uv.lock` and every file against the wheel's `RECORD`. `.uvpatch/` keeps itself out of git.
- `save NAME` writes the difference between the original wheel and the edited copy to `patches/NAME+VERSION.patch`: a unified diff after a header that records the wheel's file name, index and sha256. It refuses a copy of a wheel that `uv.lock` no longer pins.
- `apply` builds a wheel with version `VERSION+patched` from the original wheel and the patch, with a new `RECORD`, stored uncompressed so that every machine builds the same bytes, in a folder of `patches/` named after its sha256. It adds one line to `[tool.uv.sources]` so that a plain `uv sync` installs it. It shows the build and the exact `pyproject.toml` change and writes them only with `--yes`. Running it again changes nothing; a changed patch gets a new path and replaces the previous build.
- `check` exits 1 when a patch was made for another version or wheel than `uv.lock` pins, no longer applies, or is not built byte for byte, pointed at and locked. Once `uv.lock` installs the build, the wheel a patch names must be listed with its sha256 on PyPI or an index in `[[tool.uv.index]]`.
- Refuses packages with platform-specific wheels, packages with only a source distribution, other sources than a package index, and dependencies that are not direct. Wheels are refused unless they match `uv.lock`, and unsafe or colliding file names, symlinks and oversized archives are refused before anything is written. Nothing is written or removed through a symlink in the project. Patches apply exactly, and cannot join lines they do not show. Never runs the package's code or any other program; downloads use https only, also after redirects, with timeouts and a size limit.
