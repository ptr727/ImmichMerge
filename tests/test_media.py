import io
import math
import os
from pathlib import Path
from typing import cast

import pytest
from PIL import Image, ImageChops, ImageOps, ImageStat
from stub_immich import StubImmich
from support import library_stub, make_app
from synthetic import Corpus
from synthetic_images import UNDO_ORIENTATION

from immich_people_merge import media
from immich_people_merge.face_store import AssetEdit, CropRect, EditStep
from immich_people_merge.immich_client import ImmichError
from immich_people_merge.media import CACHE_MAX_BYTES, CropPlan, ImageCache, Space, crop_face, plan_crop


def solid(width: int, height: int, color: tuple[int, int, int]) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "PNG")
    return out.getvalue()


def near(actual: tuple[int, ...], expected: tuple[int, int, int], tolerance: int = 12) -> bool:
    return all(abs(a - e) <= tolerance for a, e in zip(actual[:3], expected, strict=True))


def test_crop_is_square_jpeg_of_the_requested_size() -> None:
    data = crop_face(solid(200, 100, (200, 30, 30)), (80, 20, 120, 60), (200, 100), 160)
    image = Image.open(io.BytesIO(data))
    assert image.format == "JPEG"
    assert image.size == (160, 160)
    assert near(image.convert("RGB").getpixel((80, 80)), (200, 30, 30), 8)  # type: ignore[arg-type]


def test_crop_scales_the_box_to_the_fetched_image() -> None:
    source = Image.new("RGB", (100, 50), (0, 0, 255))
    source.paste((255, 0, 0), (40, 20, 60, 30))
    out = io.BytesIO()
    source.save(out, "PNG")
    # The stored box is for a 200x100 original, so it covers the red block of the 100x50 fetch.
    data = crop_face(out.getvalue(), (80, 40, 120, 60), (200, 100), 160)
    pixel = Image.open(io.BytesIO(data)).convert("RGB").getpixel((80, 80))
    assert near(pixel, (255, 0, 0), 20)  # type: ignore[arg-type]


def test_crop_outside_the_image_is_gray_and_is_not_shifted() -> None:
    data = crop_face(solid(100, 100, (255, 0, 0)), (0, 0, 20, 20), (100, 100), 160)
    image = Image.open(io.BytesIO(data)).convert("RGB")
    # The square is 28 wide around (10, 10), so its first 4 pixels are outside the image.
    assert near(image.getpixel((2, 2)), (128, 128, 128))  # type: ignore[arg-type]
    assert near(image.getpixel((150, 150)), (255, 0, 0), 20)  # type: ignore[arg-type]
    assert near(image.getpixel((80, 80)), (255, 0, 0), 20)  # type: ignore[arg-type]


def test_crop_entirely_outside_is_all_gray() -> None:
    data = crop_face(solid(10, 10, (255, 0, 0)), (5000, 5000, 5010, 5010), (100, 100), 160)
    assert near(Image.open(io.BytesIO(data)).convert("RGB").getpixel((80, 80)), (128, 128, 128))  # type: ignore[arg-type]


def test_crop_of_a_degenerate_box_still_returns_an_image() -> None:
    data = crop_face(solid(10, 10, (255, 0, 0)), (5, 5, 5, 5), (10, 10), 160)
    assert Image.open(io.BytesIO(data)).size == (160, 160)


def test_crop_of_a_non_image_raises() -> None:
    with pytest.raises(OSError, match="cannot identify"):
        crop_face(b"not an image", (0, 0, 5, 5), (10, 10), 160)


def test_cache_round_trip_and_miss(tmp_path: Path) -> None:
    cache = ImageCache(tmp_path / "faces", 10_000)
    assert cache.get("a.jpg") is None
    cache.put("a.jpg", b"123")
    assert cache.get("a.jpg") == b"123"
    assert cache.total_bytes == 3
    cache.put("a.jpg", b"12345")
    assert cache.total_bytes == 5
    assert [entry.name for entry in (tmp_path / "faces").iterdir()] == ["a.jpg"]


def test_cache_sums_existing_files_and_drops_temp_leftovers(tmp_path: Path) -> None:
    folder = tmp_path / "faces"
    folder.mkdir()
    (folder / "x.jpg").write_bytes(b"1234")
    (folder / "y.jpg").write_bytes(b"123456")
    (folder / "partial.tmp").write_bytes(b"zzz")
    (folder / "sub").mkdir()
    cache = ImageCache(folder, 1000)
    assert cache.total_bytes == 10
    assert not (folder / "partial.tmp").exists()


def test_cache_evicts_oldest_first_down_to_ninety_percent(tmp_path: Path) -> None:
    folder = tmp_path / "faces"
    cache = ImageCache(folder, 100)
    for number in range(10):
        cache.put(f"k{number}.jpg", b"x" * 10)
        os.utime(folder / f"k{number}.jpg", (1000 + number, 1000 + number))
    assert cache.total_bytes == 100
    cache.put("new.jpg", b"y" * 10)
    names = sorted(entry.name for entry in folder.iterdir())
    assert cache.total_bytes == sum((folder / name).stat().st_size for name in names)
    assert cache.total_bytes <= 90
    assert "new.jpg" in names
    assert "k0.jpg" not in names
    assert "k9.jpg" in names


def test_cache_keeps_the_total_under_the_cap_over_many_writes(tmp_path: Path) -> None:
    folder = tmp_path / "faces"
    cache = ImageCache(folder, 1000)
    for number in range(200):
        cache.put(f"face-{number}.jpg", b"z" * 37)
        assert cache.total_bytes <= 1000
    on_disk = sum(entry.stat().st_size for entry in folder.iterdir())
    assert on_disk == cache.total_bytes <= 1000


def test_a_hit_marks_the_entry_recently_used(tmp_path: Path) -> None:
    folder = tmp_path / "faces"
    cache = ImageCache(folder, 40)
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        cache.put(name, b"x" * 10)
        os.utime(folder / name, (1000, 1000))
    assert cache.get("a.jpg") is not None
    assert (folder / "a.jpg").stat().st_mtime > 2000
    cache.put("d.jpg", b"x" * 10)
    cache.put("e.jpg", b"x" * 10)
    assert (folder / "a.jpg").exists()
    assert not (folder / "b.jpg").exists()


def test_cache_needs_a_positive_bound_and_a_failed_write_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        ImageCache(tmp_path, 0)
    cache = ImageCache(tmp_path / "c", 100)

    def fail(_source: object, _target: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        cache.put("a.jpg", b"x")
    assert list((tmp_path / "c").iterdir()) == []
    assert cache.total_bytes == 0


def test_default_bound_is_two_gibibytes() -> None:
    assert CACHE_MAX_BYTES == 2 * 1024**3


@pytest.mark.parametrize("size", [(0, 100), (100, 0), (-5, 100)])
def test_a_non_positive_stored_size_names_the_face(size: tuple[int, int]) -> None:
    with pytest.raises(ImmichError, match="face-7"):
        crop_face(solid(10, 10, (1, 2, 3)), (0, 0, 5, 5), size, 160, "face-7")


# A synthetic upright photo holding one face-sized marker whose four quadrants differ, so any turn or flip shows.
RED, GREEN, BLUE, YELLOW = (220, 30, 30), (30, 200, 30), (30, 30, 220), (230, 220, 30)
PHOTO = (300, 200)
MARKER = (60, 40, 140, 120)
# Where the four quadrants of a box land in its 160 pixel crop, which leaves about 40 percent of padding.
SAMPLES = ((52, 52), (108, 52), (52, 108), (108, 108))
# Quadrants read top left, top right, bottom left, bottom right, then as each clockwise turn leaves them.
UPRIGHT = (RED, GREEN, BLUE, YELLOW)
TURNED = {90: (BLUE, RED, YELLOW, GREEN), 180: (YELLOW, BLUE, GREEN, RED), 270: (GREEN, YELLOW, RED, BLUE)}


def upright_photo() -> Image.Image:
    image = Image.new("RGB", PHOTO, (128, 128, 128))
    x1, y1, x2, y2 = MARKER
    mid_x, mid_y = (x1 + x2) // 2, (y1 + y2) // 2
    for color, box in zip(
        UPRIGHT,
        ((x1, y1, mid_x, mid_y), (mid_x, y1, x2, mid_y), (x1, mid_y, mid_x, y2), (mid_x, mid_y, x2, y2)),
        strict=True,
    ):
        image.paste(color, box)
    return image


def encode(image: Image.Image, orientation: int | None = None) -> bytes:
    out = io.BytesIO()
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    image.save(out, "PNG", exif=exif)
    return out.getvalue()


def quadrants(data: bytes) -> tuple[tuple[int, ...], ...]:
    image = Image.open(io.BytesIO(data)).convert("RGB")
    return tuple(cast("tuple[int, ...]", image.getpixel(point)) for point in SAMPLES)


def shows(data: bytes, expected: tuple[tuple[int, int, int], ...]) -> bool:
    return all(near(actual, color, 24) for actual, color in zip(quadrants(data), expected, strict=True))


def planned(edit: AssetEdit, *, edited: bool) -> CropPlan:
    """The plan for a rotate-only edit: the box's space, the transpose that space leaves, and the edit's key."""
    return CropPlan(edited, None if edited else media.orientation_transpose(edit), edit.key)


def edited_box(box: tuple[int, int, int, int], angle: int) -> tuple[int, int, int, int]:
    """Where a box on the upright photo lands once the photo is turned clockwise by `angle`."""
    width, height = PHOTO
    x1, y1, x2, y2 = box
    if angle == 90:
        return height - y2, x1, height - y1, x2
    if angle == 180:
        return width - x2, height - y2, width - x1, height - y1
    return y1, width - x2, y2, width - x1


@pytest.mark.parametrize("orientation", range(1, 9))
def test_a_box_on_a_preview_with_its_orientation_baked_in_crops_upright(orientation: int) -> None:
    # The sensor stores the photo turned or flipped, and its EXIF orientation says how to show it upright.
    upright = upright_photo()
    sensor = upright if orientation == 1 else upright.transpose(UNDO_ORIENTATION[orientation])
    with Image.open(io.BytesIO(encode(sensor, orientation))) as opened:
        # Immich bakes the orientation into the preview's pixels, and detection stores the box in those pixels.
        preview = ImageOps.exif_transpose(opened)
    assert preview.size == PHOTO
    plan = plan_crop(preview.size, None)
    data = crop_face(encode(preview), MARKER, preview.size, 160, transpose=plan.transpose)
    assert shows(data, UPRIGHT)


def test_an_orientation_tag_left_on_a_preview_is_never_applied_again() -> None:
    data = crop_face(encode(upright_photo(), orientation=6), MARKER, PHOTO, 160)
    assert shows(data, UPRIGHT)


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_a_box_from_before_a_rotate_edit_is_cut_unedited_then_turned_as_the_edited_photo(angle: int) -> None:
    unedited = upright_photo()
    edited = unedited.rotate(-angle, expand=True)
    edit = AssetEdit.rotated(angle, *edited.size)
    plan = plan_crop(PHOTO, edit)
    assert plan == planned(edit, edited=False)
    assert plan.transpose == media.CLOCKWISE[angle]
    data = crop_face(encode(unedited), MARKER, PHOTO, 160, transpose=plan.transpose)
    assert shows(data, TURNED[angle])
    assert shows(crop_face(encode(edited), edited_box(MARKER, angle), edited.size, 160), TURNED[angle])


@pytest.mark.parametrize("angle", [90, 270])
def test_a_box_detected_after_a_rotate_edit_is_cut_from_the_edited_preview_as_it_is(angle: int) -> None:
    edited = upright_photo().rotate(-angle, expand=True)
    edit = AssetEdit.rotated(angle, *edited.size)
    plan = plan_crop(edited.size, edit)
    assert plan == planned(edit, edited=True)
    assert plan.transpose is None
    data = crop_face(encode(edited), edited_box(MARKER, angle), edited.size, 160, transpose=plan.transpose)
    assert shows(data, TURNED[angle])


def test_a_half_turn_box_is_always_taken_as_unedited_since_no_stored_field_tells() -> None:
    edit = AssetEdit.rotated(180, *PHOTO)
    assert plan_crop(PHOTO, edit) == planned(edit, edited=False)


@pytest.mark.parametrize(
    ("image_size", "edit"),
    [
        ((200, 200), AssetEdit.rotated(90, 200, 200)),
        ((300, 200), AssetEdit.rotated(90, 300, 300)),
        ((300, 200), AssetEdit.rotated(270, 0, 0)),
    ],
)
def test_a_square_photo_or_an_unknown_asset_size_is_taken_as_unedited(
    image_size: tuple[int, int], edit: AssetEdit
) -> None:
    assert plan_crop(image_size, edit) == planned(edit, edited=False)


@pytest.mark.parametrize("angle", [90, 180, 270])
@pytest.mark.parametrize("asset_size", [PHOTO, (PHOTO[1], PHOTO[0]), (200, 200), (0, 0)])
def test_a_space_the_journal_decided_wins_over_the_size_test(angle: int, asset_size: tuple[int, int]) -> None:
    edit = AssetEdit.rotated(angle, *asset_size)
    assert plan_crop(PHOTO, edit, "unedited") == planned(edit, edited=False)
    assert plan_crop(PHOTO, edit, "edited") == planned(edit, edited=True)


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_a_journal_decided_box_crops_upright_from_the_preview_its_space_names(angle: int) -> None:
    unedited = upright_photo()
    edited = unedited.rotate(-angle, expand=True)
    before = plan_crop(PHOTO, AssetEdit.rotated(angle, *edited.size), "unedited")
    assert shows(crop_face(encode(unedited), MARKER, PHOTO, 160, transpose=before.transpose), TURNED[angle])
    after = plan_crop(PHOTO, AssetEdit.rotated(angle, *edited.size), "edited")
    assert after.transpose is None
    assert shows(
        crop_face(encode(edited), edited_box(MARKER, angle), edited.size, 160, transpose=after.transpose), TURNED[angle]
    )


@pytest.mark.parametrize("space", [None, "unedited", "edited"])
@pytest.mark.parametrize(
    "edit",
    [
        None,
        AssetEdit.rotated(0, 200, 300),
        AssetEdit(None, (EditStep("mirror"), EditStep("mirror")), 200, 300, 200, 300),
    ],
)
def test_no_edit_or_an_identity_orientation_crops_as_unedited(edit: AssetEdit | None, space: Space | None) -> None:
    plan = plan_crop(PHOTO, edit, space)
    assert plan == CropPlan(edited=False)
    assert plan.key == f"r{media.CROP_RULES_VERSION}-u"


def test_every_plan_has_its_own_cache_key(tmp_path: Path) -> None:
    plans = [
        CropPlan(False),
        *(CropPlan(False, media.CLOCKWISE[angle], f"k{angle}") for angle in (90, 180, 270)),
        *(CropPlan(True, None, f"k{angle}") for angle in (90, 270)),
    ]
    keys = [plan.key for plan in plans]
    assert len(set(keys)) == len(keys)
    cache = ImageCache(tmp_path, 1024)
    for key in keys:
        cache.put(f"face-{key}-160.jpg", key.encode())
    assert [cache.get(f"face-{key}-160.jpg") for key in keys] == [key.encode() for key in keys]


def decode(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGB")


def mean_difference(first: Image.Image, second: Image.Image) -> float:
    return sum(ImageStat.Stat(ImageChops.difference(first, second)).mean) / 3


def preview_calls(stub: StubImmich) -> list[dict[str, str]]:
    return [dict(request.url.params) for request in stub.requests if request.url.path.endswith("/thumbnail")]


def test_the_route_revalidates_by_etag_and_answers_a_match_without_immich(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    url = f"/img/face/{corpus.faces.face_ids[0]}"
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["etag"] == '"r2-u"'
    assert preview_calls(stub) == [{"size": "preview", "edited": "false"}]
    again = client.get(url, headers={"If-None-Match": '"x", "r2-u"'})
    assert again.status_code == 304
    assert again.headers["etag"] == '"r2-u"'
    assert len(preview_calls(stub)) == 1


def test_an_edit_made_later_in_immich_is_not_served_stale(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, workbench = make_app(tmp_path, stub)
    row = 0
    face = corpus.faces.face_ids[row]
    asset = corpus.faces.assets[int(corpus.faces.face_asset[row])].id
    width, height = (int(value) for value in corpus.faces.image_sizes[row])
    url = f"/img/face/{face}"
    before = client.get(url)
    assert stub.library is not None
    # A pre-edit box: the asset's size after a quarter turn swaps the size the box was stored with.
    stub.library.asset_edits[asset] = AssetEdit.rotated(90, height, width)
    workbench.refresh()
    after = client.get(url, headers={"If-None-Match": before.headers["etag"]})
    assert after.status_code == 200
    assert after.headers["etag"] == f'"r{media.CROP_RULES_VERSION}-u-{AssetEdit.rotated(90, height, width).key}"'
    assert preview_calls(stub)[-1] == {"size": "preview", "edited": "false"}
    old, new = decode(before.content), decode(after.content)
    assert mean_difference(new, old.transpose(Image.Transpose.ROTATE_270)) < 4
    assert mean_difference(new, old) > 4 * mean_difference(new, old.transpose(Image.Transpose.ROTATE_270))
    # A box detected after the edit carries a size whose orientation matches the asset's, so the edited preview is cut.
    stub.library.asset_edits[asset] = AssetEdit.rotated(90, width, height)
    workbench.refresh()
    edited = client.get(url)
    assert edited.headers["etag"] == f'"r{media.CROP_RULES_VERSION}-e-{AssetEdit.rotated(90, width, height).key}"'
    assert preview_calls(stub)[-1] == {"size": "preview", "edited": "true"}
    calls = len(preview_calls(stub))
    assert client.get(url).content == edited.content
    assert len(preview_calls(stub)) == calls


def test_raising_the_crop_rules_version_changes_the_etag_and_the_cache_key(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    url = f"/img/face/{corpus.faces.face_ids[0]}"
    before = client.get(url)
    monkeypatch.setattr(media, "CROP_RULES_VERSION", media.CROP_RULES_VERSION + 1)
    after = client.get(url, headers={"If-None-Match": before.headers["etag"]})
    assert after.status_code == 200
    assert after.headers["etag"] != before.headers["etag"]
    assert len(preview_calls(stub)) == 2
    assert len(list((tmp_path / "cache" / "faces").iterdir())) == 2


ASYMMETRIC = Image.new("L", (3, 2))
ASYMMETRIC.putdata([1, 2, 3, 4, 5, 6])
STEP_CHOICES = [
    EditStep("rotate", angle=90),
    EditStep("rotate", angle=180),
    EditStep("rotate", angle=270),
    EditStep("mirror", axis="horizontal"),
    EditStep("mirror", axis="vertical"),
]


def applied_in_order(image: Image.Image, steps: tuple[EditStep, ...]) -> Image.Image:
    """The image after each step on its own: a rotate is clockwise, horizontal flips left to right."""
    for step in steps:
        if step.action == "rotate":
            image = image.transpose(media.CLOCKWISE[step.angle])
        else:
            flip = Image.Transpose.FLIP_LEFT_RIGHT if step.axis == "horizontal" else Image.Transpose.FLIP_TOP_BOTTOM
            image = image.transpose(flip)
    return image


def step_lists() -> list[tuple[EditStep, ...]]:
    lists: list[tuple[EditStep, ...]] = [()]
    for _ in range(3):
        lists += [(*steps, step) for steps in lists if len(steps) < 3 for step in STEP_CHOICES]
    return list(dict.fromkeys(lists))


def test_composed_steps_equal_each_step_applied_in_order() -> None:
    for steps in step_lists():
        edit = AssetEdit(None, steps)
        transpose = media.orientation_transpose(edit)
        composed = ASYMMETRIC if transpose is None else ASYMMETRIC.transpose(transpose)
        expected = applied_in_order(ASYMMETRIC, steps)
        assert composed.size == expected.size, steps
        assert composed.tobytes() == expected.tobytes(), steps


def test_all_eight_orientations_are_reached() -> None:
    reached = {media.orientation_transpose(AssetEdit(None, steps)) for steps in step_lists()}
    assert len(reached) == 8


Matrix = tuple[float, float, float, float, float, float]


def matrix_product(*matrices: Matrix) -> Matrix:
    """Compose affine matrices as the `transformation-matrix` package does: the last one is applied first."""
    result: Matrix = (1, 0, 0, 1, 0, 0)
    for next_a, next_b, next_c, next_d, next_e, next_f in matrices:
        a, b, c, d, e, f = result
        result = (
            a * next_a + c * next_b,
            b * next_a + d * next_b,
            a * next_c + c * next_d,
            b * next_c + d * next_d,
            a * next_e + c * next_f + e,
            b * next_e + d * next_f + f,
        )
    return result


def translate(x: float, y: float) -> Matrix:
    return (1, 0, 0, 1, x, y)


def immich_transform_points(
    points: list[tuple[float, float]], edit: AssetEdit, size: tuple[int, int]
) -> tuple[list[tuple[float, float]], tuple[float, float]]:
    """A port of Immich's `transformPoints`: the crop offset first, then each step as a matrix around the center."""
    width, height = float(size[0]), float(size[1])
    if edit.crop is not None:
        points = [(x - edit.crop.x, y - edit.crop.y) for x, y in points]
        width, height = float(edit.crop.width), float(edit.crop.height)
    for step in edit.steps:
        if step.action == "rotate":
            radians = math.radians(step.angle)
            new_width, new_height = (height, width) if step.angle in (90, 270) else (width, height)
            rotation: Matrix = (math.cos(radians), math.sin(radians), -math.sin(radians), math.cos(radians), 0, 0)
            matrix = matrix_product(
                translate(new_width / 2, new_height / 2), rotation, translate(-width / 2, -height / 2)
            )
            width, height = new_width, new_height
        else:
            flip: Matrix = (-1, 0, 0, 1, 0, 0) if step.axis == "horizontal" else (1, 0, 0, -1, 0, 0)
            matrix = matrix_product(translate(width / 2, height / 2), flip, translate(-width / 2, -height / 2))
        a, b, c, d, e, f = matrix
        points = [(a * x + c * y + e, b * x + d * y + f) for x, y in points]
    return points, (width, height)


CROPS = [None, CropRect(100, 50, 200, 100), CropRect(30, 40, 90, 150)]


@pytest.mark.parametrize("crop", CROPS)
def test_a_box_maps_into_the_edited_space_as_immichs_transform_does(crop: CropRect | None) -> None:
    stored, original = (200, 150), (400, 300)
    box = (20, 30, 90, 110)
    for steps in step_lists():
        edit = AssetEdit(crop, steps, 0, 0, *original)
        placed = media.edited_box(box, stored, edit)
        assert placed is not None
        scale = original[0] / stored[0], original[1] / stored[1]
        points, size = immich_transform_points(
            [(box[0] * scale[0], box[1] * scale[1]), (box[2] * scale[0], box[3] * scale[1])], edit, original
        )
        expected = (
            min(points[0][0], points[1][0]),
            min(points[0][1], points[1][1]),
            max(points[0][0], points[1][0]),
            max(points[0][1], points[1][1]),
        )
        mapped, mapped_size = placed
        assert mapped_size == (int(size[0]), int(size[1])), steps
        assert all(abs(actual - wanted) <= 1 for actual, wanted in zip(mapped, expected, strict=True)), steps


def test_a_box_through_a_crop_a_quarter_turn_and_a_mirror_lands_where_worked_by_hand() -> None:
    edit = AssetEdit(
        CropRect(100, 50, 200, 100),
        (EditStep("rotate", angle=90), EditStep("mirror", axis="horizontal")),
        100,
        200,
        400,
        300,
    )
    assert media.edited_box((120, 60, 160, 90), (400, 300), edit) == ((10, 20, 40, 60), (100, 200))
    assert media.edited_box((60, 30, 80, 45), (200, 150), edit) == ((10, 20, 40, 60), (100, 200))


def test_a_box_cannot_be_mapped_without_an_original_size_or_a_stored_one() -> None:
    cropped_unknown = AssetEdit(CropRect(1, 1, 5, 5), (), 5, 5)
    assert media.edited_box((1, 1, 2, 2), (10, 10), cropped_unknown) is None
    assert media.edited_box((1, 1, 2, 2), (0, 10), AssetEdit.rotated(90, 10, 10)) is None
    assert media.view_box((1, 1, 2, 2), (10, 10), cropped_unknown, False) == (None, (0, 0))


def test_an_original_size_without_one_recorded_undoes_the_quarter_turn_of_the_edited_size() -> None:
    assert media.original_size(AssetEdit(None, (EditStep("rotate", angle=90),), 300, 400)) == (400, 300)
    assert media.original_size(AssetEdit(None, (EditStep("mirror"),), 300, 400)) == (300, 400)
    assert media.original_size(AssetEdit(None, (), 0, 0)) == (0, 0)


CROP_ROTATE_MIRROR = AssetEdit(
    CropRect(100, 50, 200, 100),
    (EditStep("rotate", angle=90), EditStep("mirror", axis="horizontal")),
    100,
    200,
    400,
    300,
)


def test_a_view_box_is_clipped_to_the_shown_preview() -> None:
    assert media.view_box((120, 60, 160, 90), (400, 300), CROP_ROTATE_MIRROR, False) == ((10, 20, 40, 60), (100, 200))
    assert media.view_box((90, 40, 160, 90), (400, 300), CROP_ROTATE_MIRROR, False) == ((0, 0, 40, 60), (100, 200))
    assert media.view_box((0, 0, 50, 40), (400, 300), CROP_ROTATE_MIRROR, False) == (None, (100, 200))
    assert media.view_box((10, 20, 40, 60), (100, 200), CROP_ROTATE_MIRROR, True) == ((10, 20, 40, 60), (100, 200))
    assert media.view_box((10, 20, 140, 260), (100, 200), CROP_ROTATE_MIRROR, True) == ((10, 20, 100, 200), (100, 200))
    assert media.view_box((10, 20, 40, 60), (400, 300), None, False) == ((10, 20, 40, 60), (400, 300))


@pytest.mark.parametrize(
    ("stored", "edited"),
    [((400, 300), False), ((200, 100), True), ((100, 200), False), ((200, 200), False)],
)
def test_a_crop_changes_the_aspect_so_the_size_test_places_the_box(stored: tuple[int, int], edited: bool) -> None:
    edit = AssetEdit(CropRect(100, 50, 200, 100), (), 200, 100, 400, 300)
    plan = plan_crop(stored, edit)
    assert plan == CropPlan(edited=edited, transpose=None, edits_key=edit.key)


def test_a_crop_of_the_original_shape_cannot_be_told_apart_so_the_box_is_unedited() -> None:
    edit = AssetEdit(CropRect(40, 30, 200, 150), (), 200, 150, 400, 300)
    assert plan_crop((200, 150), edit) == CropPlan(edited=False, transpose=None, edits_key=edit.key)


def test_a_mirror_alone_leaves_the_aspect_so_the_box_is_unedited_and_mirrored() -> None:
    edit = AssetEdit(None, (EditStep("mirror", axis="vertical"),), 400, 300, 400, 300)
    plan = plan_crop((400, 300), edit)
    assert plan == CropPlan(edited=False, transpose=Image.Transpose.FLIP_TOP_BOTTOM, edits_key=edit.key)
    assert plan_crop((400, 300), edit, "edited") == CropPlan(edited=True, transpose=None, edits_key=edit.key)


def test_a_crop_with_a_quarter_turn_and_a_mirror_plans_each_space_and_keys_it_by_its_edits() -> None:
    plan = plan_crop((400, 300), CROP_ROTATE_MIRROR)
    assert plan == CropPlan(False, Image.Transpose.TRANSPOSE, CROP_ROTATE_MIRROR.key)
    assert plan_crop((100, 200), CROP_ROTATE_MIRROR) == CropPlan(True, None, CROP_ROTATE_MIRROR.key)
    other = AssetEdit(CropRect(101, 50, 200, 100), CROP_ROTATE_MIRROR.steps, 100, 200, 400, 300)
    assert other.key != CROP_ROTATE_MIRROR.key
    assert plan.key == f"r{media.CROP_RULES_VERSION}-u-{CROP_ROTATE_MIRROR.key}"


def test_a_mirrored_box_crops_as_the_mirrored_photo() -> None:
    unedited = upright_photo()
    edit = AssetEdit(None, (EditStep("mirror", axis="horizontal"),), *PHOTO, *PHOTO)
    plan = plan_crop(PHOTO, edit)
    cut = crop_face(encode(unedited), MARKER, PHOTO, 160, transpose=plan.transpose)
    flipped = unedited.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    mirrored_marker = (PHOTO[0] - MARKER[2], MARKER[1], PHOTO[0] - MARKER[0], MARKER[3])
    assert mean_difference(decode(cut), decode(crop_face(encode(flipped), mirrored_marker, PHOTO, 160))) < 4
