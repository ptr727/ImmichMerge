"""Face crops cut from Immich previews, and the disk cache that holds them."""

import io
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image

from immich_people_merge.face_store import AssetEdit
from immich_people_merge.immich_client import ImmichError

CACHE_MAX_BYTES = 2 * 1024**3
# Crop side as a multiple of the longer box edge, which leaves about 40 percent of padding.
CROP_PADDING = 1.4
NEUTRAL_GRAY = (128, 128, 128)
JPEG_QUALITY = 85
EVICT_TO_FRACTION = 0.9
# Raised whenever the crop rules change, so no cached crop or browser revalidation outlives the rules that made it.
CROP_RULES_VERSION = 1
# The transpose that turns an image clockwise by each quarter turn, as Immich turns a rotate edit.
# Pillow's transposes turn counterclockwise, so a clockwise quarter turn is its 270 degree one.
# The crop rules and the Orientation tab's duplicate scan both turn by it.
CLOCKWISE = {
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}

Space = Literal["unedited", "edited"]


@dataclass(frozen=True)
class CropPlan:
    """Which preview a face is cut from, and how far the cut square is turned clockwise to match the edited photo.

    `angle` is the asset's rotate edit, 0 for none. `edited` picks Immich's edited preview over the unedited one.
    """

    edited: bool
    angle: int

    @property
    def turn(self) -> int:
        """Degrees to turn the crop clockwise. A crop from the edited preview already shows the edit."""
        return 0 if self.edited else self.angle

    @property
    def key(self) -> str:
        """A cache key part that changes whenever the crop would: after an edit made later in Immich, or new rules."""
        return f"r{CROP_RULES_VERSION}-{'e' if self.edited else 'u'}{self.angle}"


def edit_angle(edit: AssetEdit | None) -> int:
    """The asset's clockwise rotate edit in degrees, 0 for no edit or for an angle that is not a quarter turn."""
    return edit.angle if edit is not None and edit.angle in CLOCKWISE else 0


def plan_crop(image_size: tuple[int, int], edit: AssetEdit | None, space: Space | None = None) -> CropPlan:
    """Decide which space a stored box is in from its stored image size and the asset's rotate edit.

    On Immich 3.4.2 a face detected before a rotate edit keeps a box in the unedited preview. One detected after the
    edit has a box in the edited preview. A 90 or 270 degree edit swaps the preview's width and height. So on a
    photo that is not square, an edited-space box has the orientation of the asset's size after the edit. No
    stored field tells the two spaces apart for a 180 degree edit, so such a box is taken as unedited, as Immich
    itself assumes.

    A `space` the Orientation tab's journal decided wins over that size test for any angle and any size.
    """
    angle = edit_angle(edit)
    if edit is None or angle == 0:
        return CropPlan(edited=False, angle=0)
    if space is not None:
        return CropPlan(edited=space == "edited", angle=angle)
    width, height = image_size
    if (
        angle in (90, 270)
        and width != height
        and edit.width != edit.height
        and (width > height) == (edit.width > edit.height)
    ):
        return CropPlan(edited=True, angle=angle)
    return CropPlan(edited=False, angle=angle)


def decode_rgb(image_bytes: bytes) -> Image.Image:
    """Decode an image as RGB pixels, leaving its EXIF orientation unapplied."""
    with Image.open(io.BytesIO(image_bytes)) as opened:
        return opened.convert("RGB")


def check_image_size(face_id: str, width: int, height: int) -> None:
    """Refuse a stored image size that cannot scale a box; a zero size would divide by zero."""
    if width <= 0 or height <= 0:
        raise ImmichError(f"Face {face_id} has a stored image size of {width}x{height}, which cannot be scaled")


def crop_face(
    preview: bytes,
    box: tuple[int, int, int, int],
    image_size: tuple[int, int],
    size: int,
    face_id: str = "unknown",
    turn: int = 0,
) -> bytes:
    """Cut a square around a stored face box out of a preview image and return it as a JPEG of size x size.

    The box is in the pixels of the preview face detection read, and image_size is that preview's size. So the box
    is scaled by the ratio of the fetched image to image_size. Immich bakes the EXIF orientation into a preview's
    pixels, so the preview is used as it is, with no EXIF transpose. Part of the square outside the image is
    neutral gray and the square is never shifted, so the face stays centered. The square is then turned clockwise
    by `turn`, which is 0, 90, 180, or 270. That is how a box from before a rotate edit is shown as the edited photo.
    """
    check_image_size(face_id, image_size[0], image_size[1])
    image = decode_rgb(preview)
    fetched_width, fetched_height = image.size
    scale_x, scale_y = fetched_width / image_size[0], fetched_height / image_size[1]
    box_width, box_height = (box[2] - box[0]) * scale_x, (box[3] - box[1]) * scale_y
    center_x, center_y = (box[0] + box[2]) / 2 * scale_x, (box[1] + box[3]) / 2 * scale_y
    side = max(1, round(CROP_PADDING * max(box_width, box_height)))
    left, top = round(center_x - side / 2), round(center_y - side / 2)
    canvas = Image.new("RGB", (side, side), NEUTRAL_GRAY)
    inside = (max(left, 0), max(top, 0), min(left + side, fetched_width), min(top + side, fetched_height))
    if inside[0] < inside[2] and inside[1] < inside[3]:
        canvas.paste(image.crop(inside), (inside[0] - left, inside[1] - top))
    if turn:
        canvas = canvas.transpose(CLOCKWISE[turn])
    out = io.BytesIO()
    canvas.resize((size, size), Image.Resampling.LANCZOS).save(out, "JPEG", quality=JPEG_QUALITY)
    return out.getvalue()


class ImageCache:
    """A size-bounded cache of small files. Entries are replaced atomically and the oldest are evicted first."""

    def __init__(self, directory: Path, max_bytes: int) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be at least 1")
        self._directory = directory
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        directory.mkdir(parents=True, exist_ok=True)
        self._total = 0
        for entry in os.scandir(directory):
            if not entry.is_file():
                continue
            if entry.name.endswith(".tmp"):
                # A temp file survives only when a write was interrupted.
                Path(entry.path).unlink()
            else:
                self._total += entry.stat().st_size

    @property
    def total_bytes(self) -> int:
        """The bytes held, as tracked by the cache."""
        with self._lock:
            return self._total

    def get(self, key: str) -> bytes | None:
        """Return the entry and mark it recently used, or None when absent."""
        path = self._directory / key
        try:
            data = path.read_bytes()
            os.utime(path)
        except FileNotFoundError:
            return None
        return data

    def put(self, key: str, data: bytes) -> None:
        """Store an entry, then evict the oldest entries when the cache is over its bound."""
        path = self._directory / key
        fd, temp_name = tempfile.mkstemp(dir=self._directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            with self._lock:
                try:
                    previous = path.stat().st_size
                except FileNotFoundError:
                    previous = 0
                os.replace(temp_name, path)
                self._total += len(data) - previous
                if self._total > self._max_bytes:
                    self._evict()
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def _evict(self) -> None:
        """Delete entries by oldest mtime until the total is at most 90 percent of the bound. Caller holds the lock."""
        entries: list[tuple[int, str, int]] = []
        for entry in os.scandir(self._directory):
            if entry.is_file() and not entry.name.endswith(".tmp"):
                stat = entry.stat()
                entries.append((stat.st_mtime_ns, entry.name, stat.st_size))
        entries.sort()
        total = sum(size for _, _, size in entries)
        target = int(self._max_bytes * EVICT_TO_FRACTION)
        for _, name, size in entries:
            if total <= target:
                break
            (self._directory / name).unlink(missing_ok=True)
            total -= size
        self._total = total
