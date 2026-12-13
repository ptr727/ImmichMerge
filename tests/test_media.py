import io
import os
from pathlib import Path
from typing import cast

import pytest
from PIL import Image, ImageChops, ImageOps, ImageStat
from stub_immich import StubImmich
from support import library_stub, make_app
from synthetic import Corpus

from immich_people_merge import media
from immich_people_merge.face_store import AssetEdit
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
# The transpose that undoes each EXIF orientation, so a sensor image shows upright once its tag is applied.
UNDO_ORIENTATION = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_90,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_270,
}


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
    data = crop_face(encode(preview), MARKER, preview.size, 160, turn=plan.turn)
    assert shows(data, UPRIGHT)


def test_an_orientation_tag_left_on_a_preview_is_never_applied_again() -> None:
    data = crop_face(encode(upright_photo(), orientation=6), MARKER, PHOTO, 160)
    assert shows(data, UPRIGHT)


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_a_box_from_before_a_rotate_edit_is_cut_unedited_then_turned_as_the_edited_photo(angle: int) -> None:
    unedited = upright_photo()
    edited = unedited.rotate(-angle, expand=True)
    plan = plan_crop(PHOTO, AssetEdit(angle, *edited.size))
    assert plan == CropPlan(edited=False, angle=angle)
    assert plan.turn == angle
    data = crop_face(encode(unedited), MARKER, PHOTO, 160, turn=plan.turn)
    assert shows(data, TURNED[angle])
    assert shows(crop_face(encode(edited), edited_box(MARKER, angle), edited.size, 160), TURNED[angle])


@pytest.mark.parametrize("angle", [90, 270])
def test_a_box_detected_after_a_rotate_edit_is_cut_from_the_edited_preview_as_it_is(angle: int) -> None:
    edited = upright_photo().rotate(-angle, expand=True)
    plan = plan_crop(edited.size, AssetEdit(angle, *edited.size))
    assert plan == CropPlan(edited=True, angle=angle)
    assert plan.turn == 0
    data = crop_face(encode(edited), edited_box(MARKER, angle), edited.size, 160, turn=plan.turn)
    assert shows(data, TURNED[angle])


def test_a_half_turn_box_is_always_taken_as_unedited_since_no_stored_field_tells() -> None:
    assert plan_crop(PHOTO, AssetEdit(180, *PHOTO)) == CropPlan(edited=False, angle=180)


@pytest.mark.parametrize(
    ("image_size", "edit"),
    [
        ((200, 200), AssetEdit(90, 200, 200)),
        ((300, 200), AssetEdit(90, 300, 300)),
        ((300, 200), AssetEdit(270, 0, 0)),
    ],
)
def test_a_square_photo_or_an_unknown_asset_size_is_taken_as_unedited(
    image_size: tuple[int, int], edit: AssetEdit
) -> None:
    assert plan_crop(image_size, edit) == CropPlan(edited=False, angle=edit.angle)


@pytest.mark.parametrize("angle", [90, 180, 270])
@pytest.mark.parametrize("asset_size", [PHOTO, (PHOTO[1], PHOTO[0]), (200, 200), (0, 0)])
def test_a_space_the_journal_decided_wins_over_the_size_test(angle: int, asset_size: tuple[int, int]) -> None:
    edit = AssetEdit(angle, *asset_size)
    assert plan_crop(PHOTO, edit, "unedited") == CropPlan(edited=False, angle=angle)
    assert plan_crop(PHOTO, edit, "edited") == CropPlan(edited=True, angle=angle)


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_a_journal_decided_box_crops_upright_from_the_preview_its_space_names(angle: int) -> None:
    unedited = upright_photo()
    edited = unedited.rotate(-angle, expand=True)
    before = plan_crop(PHOTO, AssetEdit(angle, *edited.size), "unedited")
    assert shows(crop_face(encode(unedited), MARKER, PHOTO, 160, turn=before.turn), TURNED[angle])
    after = plan_crop(PHOTO, AssetEdit(angle, *edited.size), "edited")
    assert after.turn == 0
    assert shows(crop_face(encode(edited), edited_box(MARKER, angle), edited.size, 160, turn=after.turn), TURNED[angle])


@pytest.mark.parametrize("space", [None, "unedited", "edited"])
@pytest.mark.parametrize("edit", [None, AssetEdit(0, 200, 300)])
def test_no_edit_or_a_zero_angle_crops_as_unedited(edit: AssetEdit | None, space: Space | None) -> None:
    plan = plan_crop(PHOTO, edit, space)
    assert plan == CropPlan(edited=False, angle=0)
    assert plan.key == f"r{media.CROP_RULES_VERSION}-u0"


def test_every_plan_has_its_own_cache_key(tmp_path: Path) -> None:
    plans = [CropPlan(False, angle) for angle in (0, 90, 180, 270)] + [CropPlan(True, angle) for angle in (90, 270)]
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
    assert response.headers["etag"] == '"r1-u0"'
    assert preview_calls(stub) == [{"size": "preview", "edited": "false"}]
    again = client.get(url, headers={"If-None-Match": '"x", "r1-u0"'})
    assert again.status_code == 304
    assert again.headers["etag"] == '"r1-u0"'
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
    stub.library.asset_edits[asset] = AssetEdit(90, height, width)
    workbench.refresh()
    after = client.get(url, headers={"If-None-Match": before.headers["etag"]})
    assert after.status_code == 200
    assert after.headers["etag"] == '"r1-u90"'
    assert preview_calls(stub)[-1] == {"size": "preview", "edited": "false"}
    old, new = decode(before.content), decode(after.content)
    assert mean_difference(new, old.transpose(Image.Transpose.ROTATE_270)) < 4
    assert mean_difference(new, old) > 4 * mean_difference(new, old.transpose(Image.Transpose.ROTATE_270))
    # A box detected after the edit carries a size whose orientation matches the asset's, so the edited preview is cut.
    stub.library.asset_edits[asset] = AssetEdit(90, width, height)
    workbench.refresh()
    edited = client.get(url)
    assert edited.headers["etag"] == '"r1-e90"'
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
