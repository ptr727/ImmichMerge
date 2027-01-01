"""Fetch and verify the Tier 2 photo corpus listed in tests/tier2/corpus.json.

Run it as `uv run python scripts/tier2_corpus.py fetch`. Images download into a cache outside the repository,
`${XDG_CACHE_HOME:-$HOME/.cache}/immich-people-merge/tier2-corpus`, one file per SHA-256. Every file is
verified against the manifest on download and again each time the cache is read. No image is committed.
"""

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from immich_merge import interrupt

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "tests" / "tier2" / "corpus.json"
# Wikimedia asks automated clients to name themselves, and a generic name is enough.
USER_AGENT = "immich-merge-tier2-corpus/1.0 (test corpus fetch)"
# Wikimedia answers a burst of requests with 429, so each download waits this long after the last.
PAUSE_SECONDS = 1.0
MAX_ATTEMPTS = 6
REQUEST_TIMEOUT = 60.0


@dataclass(frozen=True)
class CorpusImage:
    """One manifest entry; identities lists every labelled person visible in the photo."""

    key: str
    url: str
    sha256: str
    size: int
    license: str
    source_page: str
    kind: str
    identities: tuple[str, ...]
    year: int | None
    exif_orientation: int | None = None
    face_center: tuple[float, float] | None = None

    @property
    def extension(self) -> str:
        return Path(urllib.parse.urlparse(self.url).path).suffix.lower() or ".jpg"

    @property
    def is_portrait(self) -> bool:
        """A photo of exactly one person, the kind whose face names a cluster; a group may show unlabelled people."""
        return self.kind == "portrait"


@dataclass(frozen=True)
class Corpus:
    """The manifest: identity labels with display names, and the images."""

    identities: dict[str, str]
    images: tuple[CorpusImage, ...]


def load_manifest(path: Path = MANIFEST) -> Corpus:
    """Read the manifest and refuse one whose entries are incomplete or whose identity labels are unknown."""
    document = cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))
    identities = cast("dict[str, str]", document["identities"])
    images: list[CorpusImage] = []
    for item in cast("list[dict[str, Any]]", document["images"]):
        image = CorpusImage(
            key=str(item["key"]),
            url=str(item["url"]),
            sha256=str(item["sha256"]),
            size=int(item["size"]),
            license=str(item["license"]),
            source_page=str(item["source_page"]),
            kind=str(item["kind"]),
            identities=tuple(cast("list[str]", item["identities"])),
            year=int(item["year"]) if item.get("year") else None,
            exif_orientation=item.get("exif_orientation"),
            face_center=(item["face_center"][0], item["face_center"][1]) if "exif_orientation" in item else None,
        )
        unknown = [label for label in image.identities if label not in identities]
        if unknown or not image.license or not image.source_page or image.kind not in ("portrait", "group", "place"):
            raise ValueError(f"{image.key}: unknown identity {unknown}, kind, or missing license or source page")
        if image.kind == "portrait" and len(image.identities) != 1:
            raise ValueError(f"{image.key}: a portrait names exactly one identity")
        if image.kind == "place" and image.identities:
            raise ValueError(f"{image.key}: a place names no identity")
        images.append(image)
    if len({image.key for image in images}) != len(images):
        raise ValueError("an image key appears more than once")
    return Corpus(identities, tuple(images))


def cache_dir(folder: str = "tier2-corpus") -> Path:
    """A script's own folder under the user's cache directory."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "immich-people-merge" / folder


def replace_file(path: Path, write: Callable[[Path], object]) -> None:
    """Write a file beside its path, then rename it over, so an interrupt leaves the old content or the new."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        write(partial)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def cached_path(image: CorpusImage, directory: Path) -> Path:
    return directory / f"{image.sha256}{image.extension}"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _download(url: str) -> bytes:
    """Fetch one URL, waiting out a 429 for as long as the server says and giving up after a bounded number of tries."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                return cast("bytes", response.read())
        except urllib.error.HTTPError as error:
            if error.code not in (429, 503) or attempt == MAX_ATTEMPTS:
                raise
            retry_after = error.headers.get("Retry-After", "")
            time.sleep(min(900.0, float(retry_after) if retry_after.isdigit() else 10.0 * attempt))
        except urllib.error.URLError, TimeoutError:
            if attempt == MAX_ATTEMPTS:
                raise
            time.sleep(5.0 * attempt)
    raise RuntimeError("unreachable")


def fetch_image(image: CorpusImage, directory: Path) -> Path:
    """Return the verified cached file for one image, downloading it when absent or when the cache copy is wrong."""
    return fetch_verified(image.url, image.sha256, cached_path(image, directory), image.key)


def fetch_verified(url: str, sha256: str, target: Path, what: str) -> Path:
    """The same for any file pinned by its SHA-256."""
    if target.is_file():
        if sha256_of(target) == sha256:
            return target
        target.unlink()
    content = _download(url)
    found = hashlib.sha256(content).hexdigest()
    if found != sha256:
        raise ValueError(f"{what}: downloaded SHA-256 {found} differs from the pinned {sha256}")
    replace_file(target, lambda path: path.write_bytes(content))
    time.sleep(PAUSE_SECONDS)
    return target


def fetch_all(corpus: Corpus, directory: Path | None = None) -> dict[str, Path]:
    """Fetch and verify every image; returns each manifest key's cached path."""
    target = directory or cache_dir()
    return {image.key: fetch_image(image, target) for image in corpus.images}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["fetch", "list"], help="fetch downloads and verifies, list prints the manifest"
    )
    parser.add_argument("--cache-dir", type=Path, default=None, help="override the cache directory")
    args = parser.parse_args(argv)
    corpus = load_manifest()
    if args.command == "list":
        for image in corpus.images:
            print(f"{image.key}\t{','.join(image.identities)}\t{image.license}")
        return 0
    try:
        paths = fetch_all(corpus, args.cache_dir)
    except (ValueError, urllib.error.URLError, OSError) as error:
        print(f"tier2_corpus: {error}", file=sys.stderr)
        return 1
    print(f"verified {len(paths)} images in {args.cache_dir or cache_dir()}")
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "tier2_corpus"))
