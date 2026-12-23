"""Which copy of a duplicate group to keep, and why (ARCHITECTURE.md section 15).

This is pure code with no I/O, over a plain record of facts per copy.
A rule is an ordered list of criteria, and each one breaks only the ties the one before it left.
There are no weights, so the first criterion that tells two copies apart decides between them.
Each preset is a `KeeperRule`, and a new one is a list of criteria with tests.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any

RAW_FORMATS = frozenset(
    (
        "3fr",
        "ari",
        "arw",
        "cap",
        "cin",
        "cr2",
        "cr3",
        "crw",
        "dcr",
        "dng",
        "erf",
        "fff",
        "iiq",
        "k25",
        "kdc",
        "mrw",
        "nef",
        "nrw",
        "orf",
        "ori",
        "pef",
        "raf",
        "raw",
        "rw2",
        "rwl",
        "sr2",
        "srf",
        "srw",
        "x3f",
    )
)
"""The raw formats Immich 4.0.0 reads, without `psd`, which it lists among them and no camera writes."""
HEIF_FORMATS = frozenset(("heic", "heif", "hif"))
JPEG_FORMATS = frozenset(("jpg", "jpeg", "jpe", "jfif", "mpo", "insp"))
TIFF_FORMATS = frozenset(("tif", "tiff"))
LOSSLESS_FORMATS = TIFF_FORMATS | {"png", "bmp"}

CAMERA_RANKS = (RAW_FORMATS, HEIF_FORMATS, JPEG_FORMATS | TIFF_FORMATS)
"""The formats of a camera's photo, likeliest original first. Any other format ranks after them.

A TIFF ties with a JPEG, since either can be the one the other was made from.
"""
OTHER_RANKS = (RAW_FORMATS, LOSSLESS_FORMATS, HEIF_FORMATS)
"""The same for a group that names no camera, such as a screenshot, whose original is the lossless copy."""

FULL_SIZE_FLOOR = 0.95
"""The share of the most pixels still competing a full-size copy has. An original is not smaller than its copy."""
EDIT_FLOOR = 0.5
"""The share an edit needs to count, which is lower because an edit is often exported smaller."""


@dataclass(frozen=True)
class CopyFacts:
    """What the rules may know of one copy. `None` is a value Immich does not hold."""

    asset_id: str
    path: str
    width: int | None = None
    height: int | None = None
    size: int | None = None
    """The file's bytes."""
    camera: bool = False
    """Whether the EXIF names a camera's make or model."""
    edited: bool = False
    """Whether this is an edited or graded version of the photo, whichever tool made it."""
    exif_fields: int = 0
    """How many EXIF fields hold a value."""
    capture_date: datetime | None = None
    """The local time where the photo was taken, so a copy that lost its UTC offset still ties with its original."""
    favorite: bool = False
    rating: int | None = None
    albums: int = 0
    tags: int = 0
    faces: int = 0

    @property
    def format(self) -> str:
        """The file's extension in lower case, with no dot."""
        return PurePosixPath(self.path).suffix[1:].lower()

    @property
    def pixels(self) -> int | None:
        return None if self.width is None or self.height is None else self.width * self.height


@dataclass(frozen=True)
class GroupFacts:
    """What a criterion may know of the whole group, since some rules compare a copy with the best of the others."""

    max_pixels: int | None
    """The most pixels of any copy still competing."""
    camera: bool
    """Whether any copy names a camera, which makes the group a photo and not a screenshot or a drawing."""


@dataclass(frozen=True)
class Criterion:
    """One line of a rule. The copy with the lowest key wins, and a key of `None` loses to any other.

    `value` is how the breakdown shows the copy, and `reason` completes "Kept for" where this criterion decided.
    """

    name: str
    key: Callable[[CopyFacts, GroupFacts], Any]
    value: Callable[[CopyFacts, GroupFacts], str]
    reason: str


@dataclass(frozen=True)
class KeeperRule:
    """A named list of criteria. `choose_keeper` adds the tie-breakers, so a rule need not decide every group."""

    name: str
    criteria: tuple[Criterion, ...]


@dataclass(frozen=True)
class Decision:
    """What one criterion did: the value of each copy still competing, and the ids it left."""

    criterion: str
    values: Mapping[str, str]
    left: tuple[str, ...]

    @property
    def decided(self) -> bool:
        """Whether the criterion ruled any copy out."""
        return len(self.left) < len(self.values)


@dataclass(frozen=True)
class KeeperChoice:
    """The copy to keep, the reason in one line, and every criterion consulted, in order."""

    keeper_id: str
    rule: str
    reason: str
    decisions: tuple[Decision, ...]


def _holds(copy: CopyFacts, group: GroupFacts, floor: float) -> bool:
    """Whether the copy has at least that share of the most pixels still competing.

    An unknown size is not held against a copy. Nor is a raw file's, which can be that of its embedded preview.
    """
    if copy.format in RAW_FORMATS or copy.pixels is None or group.max_pixels is None:
        return True
    return copy.pixels >= floor * group.max_pixels


def _format_rank(copy: CopyFacts, group: GroupFacts) -> int:
    """How likely the format says the file is the original."""
    ranks = CAMERA_RANKS if group.camera else OTHER_RANKS
    return next((rank for rank, formats in enumerate(ranks) if copy.format in formats), len(ranks))


def _edited_value(copy: CopyFacts, group: GroupFacts) -> str:
    return "yes, too small" if copy.edited and not _holds(copy, group, EDIT_FLOOR) else _yes(copy.edited)


def _most(count: int | None) -> int | None:
    return None if count is None else -count


def _pixels_key(copy: CopyFacts, _: GroupFacts) -> int | None:
    """No size at all for a raw file, so two of them are told apart by what follows."""
    return None if copy.format in RAW_FORMATS else _most(copy.pixels)


def _date_key(copy: CopyFacts, _: GroupFacts) -> datetime | None:
    """To the second, since a copy often keeps the capture time but loses its fraction."""
    return None if copy.capture_date is None else copy.capture_date.replace(microsecond=0)


def _dimensions(copy: CopyFacts, _: GroupFacts) -> str:
    return "unknown" if copy.pixels is None else f"{copy.width} x {copy.height}"


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


FULL_SIZE = Criterion(
    "full_size", lambda copy, group: not _holds(copy, group, FULL_SIZE_FLOOR), _dimensions, "its full size"
)
FORMAT = Criterion("format", _format_rank, lambda copy, _: copy.format.upper() or "unknown", "its format")
PIXELS = Criterion("pixels", _pixels_key, _dimensions, "the most pixels")
SIZE = Criterion(
    "size",
    lambda copy, _: _most(copy.size),
    lambda copy, _: "unknown" if copy.size is None else f"{copy.size:,} bytes",
    "the largest file",
)
EXIF = Criterion(
    "exif", lambda copy, _: -copy.exif_fields, lambda copy, _: str(copy.exif_fields), "the most EXIF fields"
)
EDITED = Criterion(
    "edited",
    lambda copy, group: not (copy.edited and _holds(copy, group, EDIT_FLOOR)),
    _edited_value,
    "its edit",
)
CAPTURE_DATE = Criterion(
    "capture_date",
    _date_key,
    lambda copy, _: (
        "unknown" if copy.capture_date is None else copy.capture_date.isoformat(sep=" ", timespec="seconds")
    ),
    "the earliest capture date",
)
FAVORITE = Criterion(
    "favorite", lambda copy, _: not copy.favorite, lambda copy, _: _yes(copy.favorite), "being a favorite"
)
RATING = Criterion(
    "rating",
    lambda copy, _: _most(copy.rating),
    lambda copy, _: "none" if copy.rating is None else str(copy.rating),
    "the highest rating",
)
ALBUMS = Criterion("albums", lambda copy, _: -copy.albums, lambda copy, _: str(copy.albums), "being in the most albums")
TAGS = Criterion("tags", lambda copy, _: -copy.tags, lambda copy, _: str(copy.tags), "the most tags")
FACES = Criterion("faces", lambda copy, _: -copy.faces, lambda copy, _: str(copy.faces), "the most faces")
PATH = Criterion("path", lambda copy, _: (len(copy.path), copy.path), lambda copy, _: copy.path, "the shortest path")
ASSET_ID = Criterion("asset_id", lambda copy, _: copy.asset_id, lambda copy, _: copy.asset_id, "the first asset id")

QUALITY = (FULL_SIZE, FORMAT, PIXELS, SIZE, EXIF)
TIE_BREAKERS = (FAVORITE, RATING, ALBUMS, TAGS, FACES, CAPTURE_DATE, PATH, ASSET_ID)
"""What every rule ends with. The asset id is last, so a group always has one keeper."""

BEST_QUALITY = KeeperRule("best_quality", QUALITY)
KEEP_EDITED = KeeperRule("keep_edited", (EDITED, *QUALITY))
KEEP_OLDEST = KeeperRule("keep_oldest", (CAPTURE_DATE, *QUALITY))

PRESETS: Mapping[str, KeeperRule] = MappingProxyType(
    {rule.name: rule for rule in (BEST_QUALITY, KEEP_EDITED, KEEP_OLDEST)}
)
DEFAULT_PRESET = BEST_QUALITY.name


def _best(criterion: Criterion, copies: Sequence[CopyFacts], group: GroupFacts) -> list[CopyFacts]:
    """The copies that share the criterion's lowest key, or all of them where none has one."""
    keyed = [(key, copy) for copy in copies if (key := criterion.key(copy, group)) is not None]
    if not keyed:
        return list(copies)
    lowest = min(key for key, _ in keyed)
    return [copy for key, copy in keyed if key == lowest]


def choose_keeper(copies: Sequence[CopyFacts], rule: KeeperRule = BEST_QUALITY) -> KeeperChoice:
    """The copy the rule keeps, whatever order the copies come in.

    A criterion after the one that left a single copy is not consulted, so it has no decision.
    """
    if len(copies) < 2 or len({copy.asset_id for copy in copies}) < len(copies):
        raise ValueError("A duplicate group needs two or more different assets")
    camera = any(copy.camera for copy in copies)
    competing = sorted(copies, key=lambda copy: copy.asset_id)
    decisions: list[Decision] = []
    reasons: list[str] = []
    for criterion in dict.fromkeys((*rule.criteria, *TIE_BREAKERS)):
        group = GroupFacts(max((copy.pixels for copy in competing if copy.pixels is not None), default=None), camera)
        left = _best(criterion, competing, group)
        decision = Decision(
            criterion.name,
            {copy.asset_id: criterion.value(copy, group) for copy in competing},
            tuple(copy.asset_id for copy in left),
        )
        decisions.append(decision)
        if decision.decided:
            reasons.append(criterion.reason)
        competing = left
        if len(competing) == 1:
            break
    return KeeperChoice(competing[0].asset_id, rule.name, f"Kept for {', then '.join(reasons)}", tuple(decisions))
