"""The CLIP detector's core on synthetic embeddings and a tiny constructed image."""

import io
import struct

import numpy as np
import pytest
from numpy.typing import NDArray
from PIL import Image

from immich_merge import clip_detector as cd

DIMENSION = 24


def orthogonal(seed: int) -> NDArray[np.float64]:
    q, _ = np.linalg.qr(np.random.default_rng(seed).normal(size=(DIMENSION, DIMENSION)))
    return q


Q = orthogonal(1)
POWERS = [np.linalg.matrix_power(Q, k) for k in range(4)]


def encode(base: NDArray[np.float64], turned_quarters: int, rng: np.random.Generator, noise: float = 0.02) -> object:
    return POWERS[turned_quarters] @ base + rng.normal(scale=noise, size=base.shape)


COMMON = np.random.default_rng(99).normal(size=DIMENSION)


def make_photos(count: int, seed: int) -> NDArray[np.float64]:
    bases = COMMON + 0.6 * np.random.default_rng(seed).normal(size=(count, DIMENSION))
    return bases / np.linalg.norm(bases, axis=1, keepdims=True)


def encodes(bases: NDArray[np.float64], seed: int) -> NDArray[np.float32]:
    """Shape (photos, 4, dimension): row r is the photo turned clockwise by r quarter turns."""
    rng = np.random.default_rng(seed)
    out = np.zeros((len(bases), 4, DIMENSION), dtype=np.float32)
    for i, base in enumerate(bases):
        for r in range(4):
            out[i, r] = np.asarray(encode(base, r, rng))
    return out


def dataset(bases: NDArray[np.float64], seed: int) -> tuple[NDArray[np.float32], NDArray[np.int64]]:
    turned = encodes(bases, seed)
    labels = np.array([[cd.turn_label(90 * r) for r in range(4)] for _ in bases], dtype=np.int64)
    return turned.reshape(-1, DIMENSION), labels.reshape(-1)


def test_the_label_is_the_turn_that_undoes_the_one_applied() -> None:
    assert [cd.turn_label(t) for t in (0, 90, 180, 270)] == [0, 3, 2, 1]
    with pytest.raises(ValueError, match="multiple of 90"):
        cd.turn_label(45)


def test_normalize_gives_unit_rows_and_keeps_a_zero_row() -> None:
    out = cd.normalize_rows(np.array([[3.0, 4.0], [0.0, 0.0]]))
    assert out[0].tolist() == pytest.approx([0.6, 0.8])
    assert out[1].tolist() == [0.0, 0.0]


def test_cosines_are_row_wise_with_a_median_helper() -> None:
    left = np.array([[1.0, 0.0], [1.0, 1.0], [0.0, 2.0]])
    right = np.array([[2.0, 0.0], [-1.0, -1.0], [0.0, 0.0]])
    assert cd.cosine_rows(left, right).tolist() == pytest.approx([1.0, -1.0, 0.0])
    assert cd.median_cosine(left, right) == pytest.approx(0.0)
    with pytest.raises(ValueError, match="shape"):
        cd.cosine_rows(left, right[:2])


def test_a_linear_classifier_learns_the_turn_and_is_deterministic() -> None:
    x, y = dataset(make_photos(120, 2), 3)
    held_x, held_y = dataset(make_photos(40, 4), 5)
    model = cd.train(x, y)
    assert model.accuracy(held_x, held_y) > 0.95
    again = cd.train(x, y)
    assert np.array_equal(model.weights, again.weights)
    proba = model.predict_proba(held_x)
    assert proba.shape == (len(held_x), 4)
    assert proba.sum(axis=1) == pytest.approx(1.0)
    assert np.array_equal(model.upright_probability(held_x), proba[:, 0])
    assert model.dimension == DIMENSION
    assert not model.weights.flags.writeable


def test_train_and_predict_refuse_a_bad_shape_or_label() -> None:
    x = np.ones((4, DIMENSION), dtype=np.float32)
    with pytest.raises(ValueError, match="label"):
        cd.train(x, np.array([0, 1, 2, 4]))
    with pytest.raises(ValueError, match="one label per row"):
        cd.train(x, np.array([0, 1]))
    model = cd.train(x, np.array([0, 1, 2, 3]), iterations=3)
    with pytest.raises(ValueError, match="dimensions"):
        model.predict_proba(np.ones((2, DIMENSION + 1)))
    with pytest.raises(ValueError, match="weights"):
        cd.TurnClassifier(np.zeros((3, 3)), np.zeros(4))


def test_the_split_is_by_asset_deterministic_and_order_free() -> None:
    ids = [f"asset-{i}" for i in range(50)]
    train_ids, held = cd.split_assets(ids, 7)
    assert len(held) == 10
    assert set(train_ids) | set(held) == set(ids)
    assert not set(train_ids) & set(held)
    assert cd.split_assets(list(reversed(ids)), 7) == (train_ids, held)
    assert cd.split_assets(ids, 8)[1] != held
    assert cd.split_assets([i for i in ids for _ in range(4)], 7) == (train_ids, held)


def test_the_split_of_tiny_sets_keeps_both_sides_where_it_can() -> None:
    assert cd.split_assets([], 0) == ([], [])
    assert cd.split_assets(["a"], 0) == (["a"], [])
    one, two = cd.split_assets(["a", "b"], 0)
    assert len(one) == len(two) == 1


def test_the_angle_choice_recovers_each_turn_and_leaves_an_upright_photo() -> None:
    model = cd.train(*dataset(make_photos(150, 2), 3))
    bases = make_photos(8, 9)
    rng = np.random.default_rng(11)
    for needed_quarters in range(4):
        for base in bases:
            carried = (4 - needed_quarters) % 4
            views = np.stack([np.asarray(encode(base, (carried + r) % 4, rng)) for r in range(4)])
            choice = cd.choose_turn(model.predict_proba(views))
            assert choice.turn == needed_quarters
            assert choice.probabilities.sum() == pytest.approx(1.0)
            if needed_quarters == 0:
                assert choice.confidence is None
            else:
                assert choice.confidence is not None
                assert 0.0 < choice.confidence <= 1.0


def test_the_choice_follows_the_formula_on_a_constructed_array() -> None:
    p = np.full((4, 4), 0.01)
    for r in range(4):
        p[r, (2 - r) % 4] = 0.97
    choice = cd.choose_turn(p)
    assert choice.turn == 2
    assert choice.confidence == pytest.approx(choice.probabilities[2] - choice.probabilities[0])


def test_zero_probabilities_do_not_break_the_choice_and_a_tie_is_not_queued() -> None:
    p = np.zeros((4, 4))
    p[:, 0] = 1.0
    choice = cd.choose_turn(p)
    assert np.isfinite(choice.probabilities).all()
    assert choice.turn in range(4)
    flat = cd.choose_turn(np.full((4, 4), 0.25))
    assert flat.turn == 0
    assert flat.confidence is None
    with pytest.raises(ValueError, match="shape"):
        cd.turn_probabilities(np.ones((2, 3, 4)))


def photo_bytes(fmt: str = "JPEG", exif_orientation: int | None = None) -> bytes:
    image = Image.new("RGB", (4, 2), (0, 0, 0))
    image.putpixel((0, 0), (255, 0, 0))
    buffer = io.BytesIO()
    if exif_orientation is None:
        image.save(buffer, format=fmt)
    else:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        image.save(buffer, format=fmt, exif=exif)
    return buffer.getvalue()


def corner_of(png: bytes) -> tuple[tuple[int, int], tuple[int, int]]:
    with Image.open(io.BytesIO(png)) as image:
        assert image.format == "PNG"
        rgb = image.convert("RGB")
        reds = [(x, y) for x in range(rgb.width) for y in range(rgb.height) if rgb.getpixel((x, y)) == (255, 0, 0)]
        return rgb.size, reds[0]


def test_the_turns_are_clockwise_png_and_the_red_corner_moves_with_them() -> None:
    sizes_and_corners = [corner_of(png) for png in cd.turned_pngs(photo_bytes("PNG"))]
    assert sizes_and_corners == [
        ((4, 2), (0, 0)),
        ((2, 4), (1, 0)),
        ((4, 2), (3, 1)),
        ((2, 4), (0, 3)),
    ]


def test_every_turn_is_png_even_for_a_jpeg_and_exif_orientation_is_ignored() -> None:
    pngs = cd.turned_pngs(photo_bytes("JPEG", exif_orientation=6))
    assert all(png.startswith(b"\x89PNG") for png in pngs)
    with Image.open(io.BytesIO(pngs[0])) as first:
        assert first.size == (4, 2)


@pytest.mark.parametrize(
    ("space", "size", "kept"),
    [
        (b"RGB ", 500, True),
        (b"RGB ", 2**20, True),
        (b"RGB ", 2**20 + 1, False),
        (b"GRAY", 500, False),
        (b"CMYK", 500, False),
    ],
)
def test_each_turn_keeps_the_pixels_and_the_profile_unless_the_service_would_fail_on_it(
    space: bytes, size: int, kept: bool
) -> None:
    profile = (bytes(16) + space).ljust(size, b"\0")
    buffer = io.BytesIO()
    noise = np.random.default_rng(13).integers(0, 256, size=(24, 40, 3), dtype=np.uint8)
    Image.fromarray(noise).save(buffer, format="JPEG", icc_profile=profile)
    with Image.open(buffer) as source:
        pixels = np.asarray(source.convert("RGB"))
    for quarters, png in enumerate(cd.turned_pngs(buffer.getvalue())):
        with Image.open(io.BytesIO(png)) as turned:
            assert turned.info.get("icc_profile") == (profile if kept else None)
            assert np.array_equal(np.asarray(turned), np.rot90(pixels, k=-quarters))


def zlib_level_flag(png: bytes) -> int:
    """FLEVEL of the zlib stream that starts in the first IDAT chunk."""
    offset = 8
    while offset < len(png):
        length, kind = struct.unpack_from(">I4s", png, offset)
        if kind == b"IDAT":
            return png[offset + 9] >> 6
        offset += 12 + length
    raise AssertionError("the PNG has no IDAT chunk")


def test_every_turn_is_compressed_at_a_fast_level() -> None:
    assert [zlib_level_flag(png) for png in cd.turned_pngs(photo_bytes())] == [0, 0, 0, 0]


def test_bytes_that_are_not_an_image_are_refused() -> None:
    with pytest.raises(cd.ImageDecodeError):
        cd.turned_pngs(b"not an image")
