import base64
import hashlib
import io
import json
import urllib.error
import zipfile
from email.message import Message

import pytest

from uvpatch import wheel as wheels

INDEX = "https://files.example.test/packages"  # where the index keeps its files
REGISTRY = "https://pypi.org/simple"  # the index, as uv.lock names it
DEMO = {
    "demo/__init__.py": b"from demo.greet import hello\n",
    "demo/greet.py": b'def hello():\n    return "hello"\n\n\ndef bye():\n    return "bye"\n',
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record_hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def archive(entries) -> bytes:
    """A zip of (name or ZipInfo, bytes) pairs, kept exactly as given; the same every time."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as zf:
        for name, data in entries:
            info = name if isinstance(name, zipfile.ZipInfo) else zipfile.ZipInfo(name)
            zf.writestr(info, data, zipfile.ZIP_DEFLATED)
    return output.getvalue()


def make_wheel(
    files=DEMO, name="demo", version="1.0", tag="py3-none-any", purelib=True, requires=()
):
    """(filename, bytes) of a wheel with `files`, METADATA, WHEEL and a matching RECORD."""
    dist_info = f"{name}-{version}.dist-info"
    entries = dict(files)
    needs = "".join(f"Requires-Dist: {requirement}\n" for requirement in requires)
    entries[f"{dist_info}/METADATA"] = (
        f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n{needs}\nA package for tests.\n"
    ).encode()
    root = "true" if purelib else "false"
    entries[f"{dist_info}/WHEEL"] = (
        f"Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: {root}\nTag: {tag}\n"
    ).encode()
    lines = [f"{path},{record_hash(data)},{len(data)}" for path, data in entries.items()]
    entries[f"{dist_info}/RECORD"] = ("\n".join([*lines, f"{dist_info}/RECORD,,"]) + "\n").encode()
    return f"{name}-{version}-{tag}.whl", archive(entries.items())


def registry_package(name, version, wheels=(), sdist=False):
    lines = [
        "[[package]]",
        f'name = "{name}"',
        f'version = "{version}"',
        f'source = {{ registry = "{REGISTRY}" }}',
    ]
    if sdist:
        lines.append(
            f'sdist = {{ url = "{INDEX}/{name}-{version}.tar.gz", hash = "sha256:{"0" * 64}" }}'
        )
    if wheels:
        lines.append("wheels = [")
        for filename, data in wheels:
            lines.append(f'    {{ url = "{INDEX}/{filename}", hash = "sha256:{sha256(data)}" }},')
        lines.append("]")
    return "\n".join(lines) + "\n"


def path_package(name, version, path, data):
    filename = path.rpartition("/")[2]
    return (
        f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {{ path = "{path}" }}\n'
        f'wheels = [\n    {{ filename = "{filename}", hash = "sha256:{sha256(data)}" }},\n]\n'
    )


def lock_file(*packages):
    root = '[[package]]\nname = "app"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
    return 'version = 1\nrevision = 3\nrequires-python = ">=3.13"\n\n' + "\n".join(
        [root, *packages]
    )


PYPROJECT = """\
[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = ["demo==1.0"]
"""


class Response(io.BytesIO):
    """A response that may stop early, as when the connection drops."""

    def __init__(self, data, cut_off=None, kind="application/octet-stream", length=None):
        super().__init__(data[:cut_off])
        self.headers = {"Content-Length": length or str(len(data)), "Content-Type": kind}


class Index:
    """Stands in for the package index: serves wheels by URL, a page per package that lists
    them with their sha256 (as JSON, or as HTML when `html` is set), and records each request."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.requests: list[str] = []
        self.error: Exception | None = None
        self.cut_off: int | None = None  # bytes sent before the connection drops
        self.length: str | None = None  # a Content-Length header to send instead of the real one
        self.html = False

    def add(self, filename, data):
        self.files[f"{INDEX}/{filename}"] = data

    def page(self, name):
        files = [
            (url.rpartition("/")[2], url, sha256(data))
            for url, data in self.files.items()
            if url.rpartition("/")[2].partition("-")[0] == name
        ]
        if self.html:
            links = "".join(f'<a href="{url}#sha256={sha}">{name}</a>' for name, url, sha in files)
            return Response(f"<html><body>{links}</body></html>".encode(), kind="text/html")
        listed = [{"filename": f, "url": u, "hashes": {"sha256": h}} for f, u, h in files]
        data = json.dumps({"meta": {"api-version": "1.0"}, "files": listed}).encode()
        return Response(data, kind="application/vnd.pypi.simple.v1+json")

    def open(self, request, timeout):
        assert timeout
        url = request.full_url
        self.requests.append(url)
        if self.error:
            raise self.error
        if url.startswith(f"{REGISTRY}/") and url.endswith("/"):
            return self.page(url.removeprefix(f"{REGISTRY}/").removesuffix("/"))
        if url not in self.files:
            raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)
        return Response(self.files[url], self.cut_off, length=self.length)


@pytest.fixture(autouse=True)
def index(monkeypatch, tmp_path):
    """Every test runs without network, against an index of its own and an empty cache."""
    fake = Index()
    monkeypatch.setattr(wheels, "OPENER", fake)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return fake


@pytest.fixture
def project(tmp_path, index):
    """A project that depends on demo 1.0, locked to a pure-Python wheel on the index."""
    filename, data = make_wheel()
    index.add(filename, data)
    root = tmp_path / "app"
    root.mkdir()
    (root / "pyproject.toml").write_text(PYPROJECT)
    (root / "uv.lock").write_text(lock_file(registry_package("demo", "1.0", [(filename, data)])))
    return root
