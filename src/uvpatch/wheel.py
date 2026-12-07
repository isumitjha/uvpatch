"""Get a locked wheel, check it against uv.lock and its own RECORD, and build a patched copy."""

import base64
import contextlib
import csv
import hashlib
import html.parser
import http.client
import io
import json
import os
import stat
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from uvpatch.project import Locked, normalize, patched_version

TIMEOUT = 60  # seconds to wait for any data
DEADLINE = 600  # seconds for a whole download
MAX_DOWNLOAD = 256 * 1024 * 1024
MAX_UNPACKED = 1024 * 1024 * 1024  # in total, so that a zip bomb stops early
RECORD_FILES = ("RECORD", "RECORD.jws", "RECORD.p7s")  # a patched build gets a new RECORD only
TIMESTAMP = (1980, 1, 1, 0, 0, 0)  # the same for every file, so that builds repeat
SIMPLE_JSON = "application/vnd.pypi.simple.v1+json"  # an index page as JSON (PEP 691)


class WheelError(Exception):
    pass


def check_path(name: str) -> str:
    """`name` if it is a plain relative path that stays inside the folder it is unpacked into."""
    parts = name.split("/")
    if (
        not name
        or name.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
        or any(char in name for char in "\\:")
        or not name.isprintable()
    ):
        raise WheelError(f"unsafe file name in the wheel: {name!r}")
    return name


def check_names(names: Iterable[str]) -> None:
    """Refuse names that one file system could store as one file, or as a file and a folder:
    the same, or the same but for case or Unicode normalization."""
    files: dict[str, str] = {}
    folders: set[str] = set()
    for name in names:
        folded = unicodedata.normalize("NFC", name).casefold()
        if folded in files:
            raise WheelError(f"{name} is in the wheel twice")
        files[folded] = name
        parts = folded.split("/")
        folders.update("/".join(parts[:end]) for end in range(1, len(parts)))
    if both := sorted(files.keys() & folders):
        raise WheelError(f"{files[both[0]]} is in the wheel both as a file and as a folder")


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Follows redirects to https URLs only."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.URLError("redirected to a URL that is not https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(HttpsOnly)


def digest(data: bytes, algorithm: str = "sha256") -> str:
    """A hash as RECORD writes it: urlsafe base64 without padding."""
    raw = hashlib.new(algorithm, data).digest()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def cache_folder() -> Path:
    base = os.environ.get("XDG_CACHE_HOME", "")
    return (Path(base) if os.path.isabs(base) else Path.home() / ".cache") / "uvpatch" / "wheels"


def get(url: str, label: str, accept: str = "*/*") -> tuple[bytes, str]:
    """The body and content type of an https URL."""
    host = urllib.parse.urlsplit(url).hostname
    request = urllib.request.Request(url, headers={"User-Agent": "uvpatch", "Accept": accept})
    started, chunks, size = time.monotonic(), [], 0
    try:
        with OPENER.open(request, timeout=TIMEOUT) as response:
            length = response.headers.get("Content-Length", "")
            kind = response.headers.get("Content-Type", "")
            while chunk := response.read1(1 << 20):
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_DOWNLOAD:
                    raise WheelError(f"{label} is larger than {MAX_DOWNLOAD // 2**20} MiB")
                if time.monotonic() - started > DEADLINE:
                    raise WheelError(f"downloading {label} took longer than {DEADLINE} seconds")
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise WheelError(f"cannot download {label} from {host}: {reason}") from exc
    data = b"".join(chunks)
    # A connection that closes early just ends the body, without an error.
    if length.isascii() and length.isdigit() and int(length) != len(data):
        raise WheelError(
            f"the download of {label} from {host} stopped after {len(data)} of "
            f"{length} bytes; try again"
        )
    return data, kind


class Links(html.parser.HTMLParser):
    """The links on an index page in HTML (PEP 503)."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.hrefs += [value for key, value in attrs if key == "href" and value]


def listing(index: str, name: str) -> dict[tuple[str, str], str]:
    """The files that a package index lists for `name`, with a sha256: their URL, by file name
    and sha256."""
    page = f"{index}/{name}/"
    label = f"the page of {name} on the index"
    data, kind = get(page, label, f"{SIMPLE_JSON}, text/html;q=0.1")
    found: dict[tuple[str, str], str] = {}
    try:
        if kind.partition(";")[0].strip() == SIMPLE_JSON:
            for item in json.loads(data)["files"]:
                found[item["filename"], item["hashes"].get("sha256", "")] = item["url"]
        else:
            links = Links()
            links.feed(data.decode("utf-8", "replace"))
            for href in links.hrefs:
                parts = urllib.parse.urlsplit(href)
                filename = urllib.parse.unquote(parts.path.rpartition("/")[2])
                algorithm, _, hash = parts.fragment.partition("=")
                found[filename, hash if algorithm == "sha256" else ""] = href
    except (ValueError, LookupError, TypeError, AttributeError) as exc:
        raise WheelError(f"cannot read {label} at {page}") from exc
    return {key: urllib.parse.urljoin(page, url.partition("#")[0]) for key, url in found.items()}


def download(wheel: Locked) -> bytes:
    return get(wheel.url, wheel.filename)[0]


def fetch(wheel: Locked) -> bytes:
    """The wheel's bytes, from the cache or downloaded, once they match the sha256 in uv.lock."""
    cached = cache_folder() / wheel.sha256 / wheel.filename
    try:
        data = cached.read_bytes()
        if hashlib.sha256(data).hexdigest() == wheel.sha256:
            return data
    except OSError:
        pass
    data = download(wheel)
    actual = hashlib.sha256(data).hexdigest()
    if actual != wheel.sha256:
        raise WheelError(
            f"{wheel.filename} has sha256 {actual}, but uv.lock pins {wheel.sha256}; not using it"
        )
    with contextlib.suppress(OSError):  # without a cache, the next run downloads it again
        write(cached, data)
    return data


def write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write `path` through a temporary file and a rename, so it is never left half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def unpack(data: bytes) -> tuple[dict[str, bytes], dict[str, int]]:
    """Every file in the archive and whether it is executable (0o755 or 0o644). Refuses names
    that would leave the folder or that check_names refuses, symlinks, and more than
    MAX_UNPACKED bytes."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise WheelError(f"not a zip archive: {exc}") from exc
    files: dict[str, bytes] = {}
    modes: dict[str, int] = {}
    total = 0
    with archive:
        check_names(info.filename for info in archive.infolist() if not info.is_dir())
        for info in archive.infolist():
            name = check_path(info.filename.removesuffix("/") if info.is_dir() else info.filename)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise WheelError(f"{name} is a symlink")
            if info.is_dir():
                continue
            total += info.file_size
            if total > MAX_UNPACKED:
                raise WheelError(f"the wheel unpacks to more than {MAX_UNPACKED // 2**20} MiB")
            try:
                files[name] = archive.read(info)
            except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as exc:
                raise WheelError(f"cannot read {name} from the wheel: {exc}") from exc
            modes[name] = 0o755 if mode & 0o111 else 0o644  # only this bit matters to installers
    return files, modes


@dataclass(frozen=True)
class Original:
    """A verified wheel's files, without RECORD and its signatures."""

    wheel: Locked
    files: dict[str, bytes]
    modes: dict[str, int]
    dist_info: str  # "demo-1.0.dist-info"


def check_record(files: dict[str, bytes], record: bytes, dist_info: str) -> None:
    """Every file must be listed in RECORD with a matching hash, and RECORD nothing else."""
    try:
        rows = [row for row in csv.reader(io.StringIO(record.decode("utf-8"))) if row]
    except (UnicodeDecodeError, csv.Error) as exc:
        raise WheelError(f"cannot read {dist_info}/RECORD: {exc}") from exc
    listed = {row[0]: row[1] if len(row) > 1 else "" for row in rows}
    for name in RECORD_FILES:
        listed.pop(f"{dist_info}/{name}", None)
    for name, data in files.items():
        if name not in listed:
            raise WheelError(f"{name} is not listed in {dist_info}/RECORD")
        algorithm, _, expected = listed.pop(name).partition("=")
        if algorithm not in ("sha256", "sha384", "sha512"):
            raise WheelError(f"{name} has no sha256 hash in {dist_info}/RECORD")
        if digest(data, algorithm) != expected:
            raise WheelError(f"{name} does not match its hash in {dist_info}/RECORD")
    if listed:
        raise WheelError(f"{dist_info}/RECORD lists files the wheel lacks: {', '.join(listed)}")


def open_wheel(data: bytes, wheel: Locked) -> Original:
    """Check an unpacked wheel: one .dist-info folder for this version, pure Python, and a RECORD
    that matches every file. `data` must already match the sha256 in uv.lock (see fetch)."""
    files, modes = unpack(data)
    folders = sorted({name.partition("/")[0] for name in files} - set(files))
    found = [folder for folder in folders if folder.endswith(".dist-info")]
    stem = found[0].removesuffix(".dist-info") if len(found) == 1 else ""
    dist, _, version = stem.rpartition("-")
    if normalize(dist) != wheel.name or version != wheel.version:
        raise WheelError(
            f"{wheel.filename} should have one folder {wheel.name}-{wheel.version}.dist-info"
        )
    dist_info = found[0]
    record = files.pop(f"{dist_info}/RECORD", None)
    if record is None:
        raise WheelError(f"{wheel.filename} has no {dist_info}/RECORD")
    for name in RECORD_FILES:
        files.pop(f"{dist_info}/{name}", None)
    check_record(files, record, dist_info)
    metadata = files.get(f"{dist_info}/WHEEL", b"").decode("utf-8", "replace").lower()
    if "root-is-purelib: true" not in metadata:
        raise WheelError(f"{wheel.filename} does not install as pure Python (Root-Is-Purelib)")
    return Original(wheel, files, {name: modes[name] for name in files}, dist_info)


def set_version(metadata: bytes, version: str) -> bytes:
    """METADATA with its Version header replaced. The headers end at the first empty line."""
    lines = metadata.split(b"\n")
    end = next((i for i, line in enumerate(lines) if line in (b"", b"\r")), len(lines))
    found = [i for i in range(end) if lines[i].lower().startswith(b"version:")]
    if len(found) != 1:
        raise WheelError("METADATA does not have exactly one Version header")
    ending = b"\r" if lines[found[0]].endswith(b"\r") else b""
    lines[found[0]] = b"Version: " + version.encode() + ending
    return b"\n".join(lines)


def build(original: Original, files: dict[str, bytes]) -> bytes:
    """The patched wheel: `files` with the version set to VERSION+patched in the folder names
    and METADATA, and a new RECORD. Files are stored uncompressed, so that the same input gives
    the same bytes with every Python and zlib, and a build can be checked byte for byte."""
    wheel = original.wheel
    old_stem = original.dist_info.removesuffix(".dist-info")
    new_stem = f"{old_stem.rpartition('-')[0]}-{patched_version(wheel.version)}"
    dist_info = f"{new_stem}.dist-info"
    entries = []
    for name, data in files.items():
        top, slash, rest = name.partition("/")
        if top == original.dist_info and rest in RECORD_FILES:
            continue
        if top in (f"{old_stem}.dist-info", f"{old_stem}.data") and slash:
            new = f"{new_stem}{top.removeprefix(old_stem)}/{rest}"
        else:
            new = name
        if new == f"{dist_info}/METADATA":
            data = set_version(data, patched_version(wheel.version))
        entries.append((new, data, original.modes.get(name, 0o644)))
    # A patch can add a name that is already there once the folders are renamed, or one that
    # differs only in case: installers would put both into one file.
    check_names([*(name for name, _, _ in entries), f"{dist_info}/RECORD"])
    if f"{dist_info}/METADATA" not in (name for name, _, _ in entries):
        raise WheelError(f"the patch removes {original.dist_info}/METADATA")
    # Package files first and .dist-info last, as wheel builders do; the order is otherwise kept.
    entries.sort(key=lambda entry: entry[0].startswith(f"{dist_info}/"))
    record = io.StringIO()
    writer = csv.writer(record, lineterminator="\n")
    for name, data, _ in entries:
        writer.writerow([name, f"sha256={digest(data)}", len(data)])
    writer.writerow([f"{dist_info}/RECORD", "", ""])
    entries.append((f"{dist_info}/RECORD", record.getvalue().encode(), 0o644))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name, TIMESTAMP)
            info.external_attr = (stat.S_IFREG | mode) << 16
            info.create_system = 3
            archive.writestr(info, data, zipfile.ZIP_STORED)
    return output.getvalue()
