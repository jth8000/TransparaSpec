"""The model files the real backends load: pinned, hashed, fetched once.

`models.json` gives each model a Hugging Face repo, a full commit and the
exact files to fetch, each with its size and sha256. `fetch` downloads only
those files, at that commit, into `models/`, and refuses any file whose hash
differs. The service then loads them from local disk, with the Hub client
offline (`backends/real.py`), so nothing is fetched or replaced at runtime.

    python -m tspec_ml.models fetch [NAME ...]     download and verify
    python -m tspec_ml.models verify               re-hash what's there
    python -m tspec_ml.models pin NAME REPO REVISION FORMAT FILE ...

Weights are safetensors, never pickles (`.bin`, `.pt`, `.pth`, `.pkl`), which
can run code when loaded. The one `.bin` allowed is CTranslate2's
`model.bin` (faster-whisper): CTranslate2's own format, not a pickle.

Fetching needs only the base dependencies, so it works before torch is
installed.
"""

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "models.json"
HUB = "https://huggingface.co"

# What each format may contain. Anything else, a pickle above all, is refused
# when the manifest loads, so it can't be fetched or loaded.
ALLOWED = {
    "safetensors": re.compile(r"[\w.-]+\.(safetensors|json|model|txt)"),
    "ctranslate2": re.compile(r"model\.bin|[\w.-]+\.(json|txt)"),
}
REPO = re.compile(r"[\w.-]+/[\w.-]+")
REVISION = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")


class ManifestInvalid(Exception):
    pass


class ModelFileMismatch(Exception):
    """A file's size or sha256 isn't what the manifest pins."""


class ModelsMissing(Exception):
    pass


@dataclass(frozen=True)
class FileSpec:
    size: int
    sha256: str


@dataclass(frozen=True)
class Model:
    name: str
    repo: str
    revision: str
    format: str
    license: str
    files: dict[str, FileSpec]

    def directory(self, root: Path) -> Path:
        # Per revision, so a new pin never mixes files with the old one.
        return root / f"{self.name}-{self.revision[:12]}"

    def url(self, filename: str) -> str:
        return f"{HUB}/{self.repo}/resolve/{self.revision}/{filename}"


def load_manifest(path: Path = MANIFEST) -> dict[str, Model]:
    data = json.loads(path.read_text())
    return {name: _model(name, entry) for name, entry in data["models"].items()}


def _model(name: str, entry: dict) -> Model:
    def bad(why: str) -> ManifestInvalid:
        return ManifestInvalid(f"models.json {name}: {why}")

    fmt = entry.get("format")
    if fmt not in ALLOWED:
        raise bad(f"unknown format {fmt!r}")
    if not REPO.fullmatch(entry.get("repo", "")):
        raise bad("repo must be owner/name")
    if not REVISION.fullmatch(entry.get("revision", "")):
        raise bad("revision must be a full 40-character commit")
    files = {}
    for filename, spec in entry.get("files", {}).items():
        if not ALLOWED[fmt].fullmatch(filename):
            raise bad(f"{filename} isn't a file a {fmt} model may load")
        if not SHA256.fullmatch(spec.get("sha256", "")) or not spec.get("size", 0) > 0:
            raise bad(f"{filename} needs a sha256 and a size")
        files[filename] = FileSpec(size=int(spec["size"]), sha256=spec["sha256"])
    if not files:
        raise bad("no files")
    return Model(name, entry["repo"], entry["revision"], fmt, entry.get("license", ""), files)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _matches(path: Path, spec: FileSpec) -> bool:
    return path.stat().st_size == spec.size and sha256_of(path) == spec.sha256


Download = Callable[[str, Path], None]


def http_download(url: str, dest: Path) -> None:
    # The Hub redirects to its CDN. The hash check after the download is what
    # makes the bytes trustworthy, wherever they came from.
    with httpx.stream("GET", url, follow_redirects=True, timeout=60.0) as r:
        r.raise_for_status()
        with dest.open("wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)


def fetch(model: Model, root: Path, download: Download = http_download) -> list[str]:
    """Download the model's files that are missing or wrong. Returns what was fetched."""
    directory = model.directory(root)
    directory.mkdir(parents=True, exist_ok=True)
    fetched = []
    for filename, spec in model.files.items():
        path = directory / filename
        if path.exists() and _matches(path, spec):
            continue
        part = directory / f".{filename}.part"
        try:
            download(model.url(filename), part)
            if not _matches(part, spec):
                raise ModelFileMismatch(
                    f"{model.name}/{filename}: got {part.stat().st_size} bytes, "
                    f"sha256 {sha256_of(part)}; models.json pins {spec.size}, {spec.sha256}"
                )
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
        fetched.append(filename)
    return fetched


def verify(model: Model, root: Path) -> list[str]:
    """Files that are missing or don't match their hash."""
    directory = model.directory(root)
    return [
        f
        for f, spec in model.files.items()
        if not (directory / f).exists() or not _matches(directory / f, spec)
    ]


def require(model: Model, root: Path) -> Path:
    """The model's directory, if every file is there at its pinned size.

    Sizes only: hashing every start would take seconds here and much longer
    on a small machine. `fetch` hashed the files when it wrote them.
    """
    directory = model.directory(root)
    missing = [
        f
        for f, spec in model.files.items()
        if not (directory / f).is_file() or (directory / f).stat().st_size != spec.size
    ]
    if missing:
        raise ModelsMissing(
            f"{model.name}: {', '.join(missing)} missing or incomplete in {directory}; "
            "run `make ml-models`"
        )
    return directory


def pin(name: str, repo: str, revision: str, fmt: str, filenames: list[str]) -> dict:
    """A manifest entry from the Hub's metadata, for a reviewed edit of models.json."""
    info = httpx.get(
        f"{HUB}/api/models/{repo}/revision/{revision}", params={"blobs": "true"}, timeout=30.0
    )
    info.raise_for_status()
    data = info.json()
    if data["sha"] != revision:
        raise ManifestInvalid(f"{repo}@{revision} resolves to {data['sha']}: pin the full commit")
    siblings = {s["rfilename"]: s for s in data["siblings"]}
    files = {}
    for filename in filenames:
        sibling = siblings[filename]
        if sibling.get("lfs"):
            files[filename] = {"size": sibling["lfs"]["size"], "sha256": sibling["lfs"]["sha256"]}
        else:
            # Small files aren't in LFS, so the Hub has no sha256 for them.
            body = httpx.get(
                f"{HUB}/{repo}/resolve/{revision}/{filename}", follow_redirects=True, timeout=60.0
            )
            body.raise_for_status()
            files[filename] = {
                "size": len(body.content),
                "sha256": hashlib.sha256(body.content).hexdigest(),
            }
    entry = {
        "repo": repo,
        "revision": revision,
        "format": fmt,
        "license": (data.get("cardData") or {}).get("license", ""),
        "files": files,
    }
    _model(name, entry)  # refuses a pickle or a malformed entry before it's written
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tspec_ml.models")
    parser.add_argument("--dir", type=Path, default=ROOT / "models")
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("names", nargs="*")
    sub.add_parser("verify")
    p = sub.add_parser("pin")
    p.add_argument("name")
    p.add_argument("repo")
    p.add_argument("revision")
    p.add_argument("format", choices=sorted(ALLOWED))
    p.add_argument("files", nargs="+")
    args = parser.parse_args(argv)

    if args.command == "pin":
        data = json.loads(MANIFEST.read_text())
        entry = pin(args.name, args.repo, args.revision, args.format, args.files)
        data["models"][args.name] = entry
        MANIFEST.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        print(f"pinned {args.name}: {args.repo}@{args.revision}")
        return 0

    manifest = load_manifest()
    if args.command == "verify":
        bad = {name: verify(m, args.dir) for name, m in manifest.items()}
        for name, files in bad.items():
            print(f"{name}: {'ok' if not files else 'BAD ' + ', '.join(files)}")
        return 1 if any(bad.values()) else 0

    for name in args.names or list(manifest):
        model = manifest[name]
        fetched = fetch(model, args.dir)
        print(f"{name}: {model.repo}@{model.revision[:12]}, fetched {len(fetched)} file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
