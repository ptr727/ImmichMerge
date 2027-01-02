"""The Tier 2 photo corpus listed in tests/tier2/corpus.json, and the scripts' verified downloads.

The photos are in tests/tier2/photos, one file per manifest key, so a run downloads none.
"""

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "tests" / "tier2" / "corpus.json"
PHOTOS = ROOT / "tests" / "tier2" / "photos"
USER_AGENT = "immich-merge-tier2/1.0 (test file fetch)"
MAX_ATTEMPTS = 6
REQUEST_TIMEOUT = 60.0


@dataclass(frozen=True)
class CorpusImage:
    """One manifest entry; identities lists every labelled person visible in the photo."""

    key: str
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
    def filename(self) -> str:
        return f"{self.key}.jpg"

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


def cache_dir(folder: str) -> Path:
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


def fetch_verified(url: str, sha256: str, target: Path, what: str) -> Path:
    """Return a file pinned by its SHA-256, downloading it when absent or when the copy at `target` is wrong."""
    if target.is_file():
        if sha256_of(target) == sha256:
            return target
        target.unlink()
    content = _download(url)
    found = hashlib.sha256(content).hexdigest()
    if found != sha256:
        raise ValueError(f"{what}: downloaded SHA-256 {found} differs from the pinned {sha256}")
    replace_file(target, lambda path: path.write_bytes(content))
    return target


def photo_files(corpus: Corpus) -> dict[str, Path]:
    """Each manifest key's committed photo, refusing one that is missing or is not the file the manifest pins."""
    files = {image.key: PHOTOS / image.filename for image in corpus.images}
    wrong = [
        image.key
        for image in corpus.images
        if not files[image.key].is_file() or sha256_of(files[image.key]) != image.sha256
    ]
    if wrong:
        raise ValueError(f"missing from {PHOTOS}, or not the pinned file: {wrong}")
    return files
