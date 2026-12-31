"""Face crops cut from Immich previews, and the disk cache that holds them."""

import io
import math
import os
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from immich_merge.face_store import AssetEdit, EditStep
from immich_merge.immich_client import ImmichError

CACHE_MAX_BYTES = 2 * 1024**3
# Crop side as a multiple of the longer box edge, which leaves about 40 percent of padding.
CROP_PADDING = 1.4
NEUTRAL_GRAY = (128, 128, 128)
JPEG_QUALITY = 85
EVICT_TO_FRACTION = 0.9
# Raised whenever the crop rules change, so no cached crop or browser revalidation outlives the rules that made it.
CROP_RULES_VERSION = 2
# The transpose that turns an image clockwise by each quarter turn, as Immich turns a rotate edit.
# Pillow's transposes turn counterclockwise, so a clockwise quarter turn is its 270 degree one.
CLOCKWISE = {
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}
"""`ORIENTATIONS` builds on it, and the Orientation tab's duplicate scan turns by it directly."""

Box = tuple[int, int, int, int]


class ImageDecodeError(ValueError):
    """The bytes are not an image Pillow can decode."""


ORIENTATIONS: dict[tuple[int, bool], Image.Transpose | None] = {
    (0, False): None,
    (1, False): CLOCKWISE[90],
    (2, False): CLOCKWISE[180],
    (3, False): CLOCKWISE[270],
    (0, True): Image.Transpose.FLIP_LEFT_RIGHT,
    (1, True): Image.Transpose.TRANSVERSE,
    (2, True): Image.Transpose.FLIP_TOP_BOTTOM,
    (3, True): Image.Transpose.TRANSPOSE,
}
"""The Pillow transpose for each (clockwise quarter turns, mirrored) pair, where a mirror comes before the turns."""
AMBIGUOUS_ASPECT = 0.005
"""Below this gap in the log of two aspect ratios, a stored box cannot be placed in either space."""


@dataclass(frozen=True)
class CropPlan:
    """Which preview a face is cut from, and how the cut square is turned to match the edited photo.

    `edited` picks Immich's edited preview over the unedited one.
    `transpose` is applied to the cut square.
    It is the asset's whole rotate and mirror orientation for a box in the unedited space.
    It is None for a box in the edited space, which already shows the edit.
    `edits_key` is the fingerprint of the asset's edit list.
    """

    edited: bool
    transpose: Image.Transpose | None = None
    edits_key: str = ""

    @property
    def key(self) -> str:
        """A cache key part that changes whenever the crop would: after an edit made later in Immich, or new rules."""
        space = "e" if self.edited else "u"
        return f"r{CROP_RULES_VERSION}-{space}-{self.edits_key}" if self.edits_key else f"r{CROP_RULES_VERSION}-{space}"


def compose_orientation(steps: Sequence[EditStep]) -> tuple[int, bool]:
    """Fold rotate and mirror steps, in order, into an optional left to right mirror, then clockwise quarter turns.

    A mirror applied after a turn reverses it, and a top to bottom mirror is a left to right one plus a half turn.
    """
    turns, mirrored = 0, False
    for step in steps:
        if step.action == "rotate":
            turns = (turns + step.angle // 90) % 4
        else:
            turns = (-turns + (2 if step.axis == "vertical" else 0)) % 4
            mirrored = not mirrored
    return turns, mirrored


def orientation_transpose(edit: AssetEdit) -> Image.Transpose | None:
    """The single Pillow transpose that applies the edit's rotate and mirror steps, or None for the identity."""
    return ORIENTATIONS[compose_orientation(edit.steps)]


def original_size(edit: AssetEdit) -> tuple[int, int]:
    """The size of the original image after its EXIF orientation, or 0 by 0 where it cannot be told.

    Without a recorded size and without a crop, it is the edited size with a quarter turn undone.
    """
    if edit.original_width > 0 and edit.original_height > 0:
        return edit.original_width, edit.original_height
    if edit.crop is None and edit.width > 0 and edit.height > 0:
        if compose_orientation(edit.steps)[0] % 2:
            return edit.height, edit.width
        return edit.width, edit.height
    return 0, 0


def edited_box(box: Box, image_size: tuple[int, int], edit: AssetEdit) -> tuple[Box, tuple[int, int]] | None:
    """Map a box in the unedited space into the edited space, as Immich's `transformFaceBoundingBox` does.

    The box is scaled from its stored image size to the original size, and the crop offset is taken off.
    Then each rotate and mirror is applied around the current center.
    Returns the box, truncated, and the edited image size.
    Returns None where the original size is unknown or the stored size is empty.
    """
    original_width, original_height = original_size(edit)
    if original_width <= 0 or original_height <= 0 or image_size[0] <= 0 or image_size[1] <= 0:
        return None
    scale_x, scale_y = original_width / image_size[0], original_height / image_size[1]
    xs, ys = [box[0] * scale_x, box[2] * scale_x], [box[1] * scale_y, box[3] * scale_y]
    width, height = float(original_width), float(original_height)
    if edit.crop is not None:
        xs, ys = [x - edit.crop.x for x in xs], [y - edit.crop.y for y in ys]
        width, height = float(edit.crop.width), float(edit.crop.height)
    for step in edit.steps:
        if step.action == "mirror":
            if step.axis == "horizontal":
                xs = [width - x for x in xs]
            else:
                ys = [height - y for y in ys]
        elif step.angle == 90:
            xs, ys, width, height = [height - y for y in ys], list(xs), height, width
        elif step.angle == 180:
            xs, ys = [width - x for x in xs], [height - y for y in ys]
        elif step.angle == 270:
            xs, ys, width, height = list(ys), [width - x for x in xs], height, width
    mapped = (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))
    return mapped, (int(width), int(height))


def unedited_box(
    box: Box, image_size: tuple[int, int], edit: AssetEdit
) -> tuple[tuple[float, float, float, float], tuple[int, int]] | None:
    """The inverse of `edited_box`: a box in the edited space mapped back into the original image.

    The box is scaled from its stored image size to the edited size.
    Each rotate and mirror is undone in reverse, and the crop offset is added back.
    Returns the box, not truncated, and the original size.
    Returns None where the original size is unknown or the stored size is empty.
    """
    original_width, original_height = original_size(edit)
    if original_width <= 0 or original_height <= 0 or image_size[0] <= 0 or image_size[1] <= 0:
        return None
    crop = edit.crop
    width, height = (original_width, original_height) if crop is None else (crop.width, crop.height)
    if compose_orientation(edit.steps)[0] % 2:
        width, height = height, width
    scale_x, scale_y = width / image_size[0], height / image_size[1]
    xs, ys = [box[0] * scale_x, box[2] * scale_x], [box[1] * scale_y, box[3] * scale_y]
    for step in reversed(edit.steps):
        if step.action == "mirror":
            if step.axis == "horizontal":
                xs = [width - x for x in xs]
            else:
                ys = [height - y for y in ys]
        elif step.angle == 90:
            xs, ys, width, height = list(ys), [width - x for x in xs], height, width
        elif step.angle == 180:
            xs, ys = [width - x for x in xs], [height - y for y in ys]
        elif step.angle == 270:
            xs, ys, width, height = [height - y for y in ys], list(xs), height, width
    if crop is not None:
        xs, ys = [x + crop.x for x in xs], [y + crop.y for y in ys]
    return (min(xs), min(ys), max(xs), max(ys)), (original_width, original_height)


def view_box(
    box: Box, image_size: tuple[int, int], edit: AssetEdit | None, box_edited: bool
) -> tuple[Box | None, tuple[int, int]]:
    """The box on the preview the verify views show, clipped to it, with that preview's size.

    A box in the edited space, or on an asset with no edit, is already on the shown preview. Any other box is
    mapped into the edited space. The box is None where nothing is left of it after clipping, or where it cannot be
    mapped.
    """
    if edit is None or box_edited:
        mapped, size = box, image_size
    else:
        placed = edited_box(box, image_size, edit)
        if placed is None:
            return None, (0, 0)
        mapped, size = placed
    left, top, right, bottom = max(mapped[0], 0), max(mapped[1], 0), min(mapped[2], size[0]), min(mapped[3], size[1])
    return ((left, top, right, bottom) if left < right and top < bottom else None), size


def _aspect_gap(first: tuple[int, int], second: tuple[int, int]) -> float:
    """The natural log of the first size's aspect over the second's."""
    return math.log(first[0] / first[1]) - math.log(second[0] / second[1])


def _box_in_edited_space(image_size: tuple[int, int], edit: AssetEdit) -> bool:
    """Whether a stored box's image size is nearer the edited aspect than the unedited one."""
    unedited, edited = original_size(edit), (edit.width, edit.height)
    if min(*unedited, *edited, *image_size) <= 0:
        return False
    if abs(_aspect_gap(unedited, edited)) < AMBIGUOUS_ASPECT:
        return False
    return abs(_aspect_gap(image_size, edited)) < abs(_aspect_gap(image_size, unedited))


def plan_crop(image_size: tuple[int, int], edit: AssetEdit | None) -> CropPlan:
    """Decide which space a stored box is in from its stored image size and the asset's edit list.

    Immich 4.0 stores a face in the unedited preview.
    A library upgraded from 3.x can hold a face detected after an edit, with a box in the edited preview.
    Each space has an aspect ratio, the original image's and the edited asset's.
    The box is in the space whose aspect its stored image size is nearer to, in the natural log.
    The two aspects can be about equal, as after a half turn or a crop of the same shape.
    Then no stored field tells the spaces apart.
    Such a box is taken as unedited, as Immich itself assumes, and so is a box where any size is unknown.
    """
    if edit is None:
        return CropPlan(edited=False)
    transpose = orientation_transpose(edit)
    if edit.crop is None and transpose is None:
        return CropPlan(edited=False)
    edited = _box_in_edited_space(image_size, edit)
    return CropPlan(edited=edited, transpose=None if edited else transpose, edits_key=edit.key)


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
    transpose: Image.Transpose | None = None,
) -> bytes:
    """Cut a square around a stored face box out of a preview image and return it as a JPEG of size x size.

    The box is in the pixels of the preview face detection read, and image_size is that preview's size. So the box
    is scaled by the ratio of the fetched image to image_size. Immich bakes the EXIF orientation into a preview's
    pixels, so the preview is used as it is, with no EXIF transpose. Part of the square outside the image is
    neutral gray and the square is never shifted, so the face stays centered. The square is then transposed
    by `transpose`. That is how a box from before a rotate or mirror edit is shown as the edited photo.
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
    if transpose is not None:
        canvas = canvas.transpose(transpose)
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
