"""Procedurally drawn photos for the synthetic corpus.

Every identity gets a look (skin tone, hair, eyes, face shape) from a generator seeded by the identity number.
Every face varies slightly around it.
A grid of crops of one identity therefore reads as one person at a glance, and a grid of mixed identities does not.
"""

from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw
from synthetic import Corpus

Color = tuple[int, int, int]

UNDO_ORIENTATION = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_90,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_270,
}
"""The transpose that undoes each EXIF orientation, so a sensor image shows upright once its tag is applied."""

SKIN_TONES: tuple[Color, ...] = (
    (255, 224, 196),
    (241, 194, 150),
    (224, 172, 125),
    (198, 134, 92),
    (166, 105, 70),
    (141, 85, 54),
    (110, 66, 40),
    (84, 52, 34),
)
HAIR_COLORS: tuple[Color, ...] = (
    (20, 16, 14),
    (58, 36, 22),
    (102, 62, 30),
    (168, 112, 52),
    (214, 176, 98),
    (150, 150, 150),
    (150, 40, 30),
    (40, 60, 120),
)
EYE_COLORS: tuple[Color, ...] = (
    (52, 34, 22),
    (96, 62, 30),
    (60, 110, 160),
    (70, 130, 80),
    (110, 110, 110),
)
LOOK_SALT = 0x1D3
ASSET_SALT = 0xA55


@dataclass(frozen=True)
class Look:
    """What makes one identity recognizable."""

    skin: Color
    hair: Color
    eyes: Color
    # Face width as a fraction of the box width.
    aspect: float


def identity_look(identity: int) -> Look:
    """The look of an identity; the same number always gives the same look."""
    rng = np.random.default_rng([identity, LOOK_SALT])
    return Look(
        skin=SKIN_TONES[int(rng.integers(len(SKIN_TONES)))],
        hair=HAIR_COLORS[int(rng.integers(len(HAIR_COLORS)))],
        eyes=EYE_COLORS[int(rng.integers(len(EYE_COLORS)))],
        aspect=float(rng.uniform(0.72, 0.95)),
    )


def _shade(color: Color, delta: int) -> Color:
    return (
        min(255, max(0, color[0] + delta)),
        min(255, max(0, color[1] + delta)),
        min(255, max(0, color[2] + delta)),
    )


def _background(rng: np.random.Generator, width: int, height: int) -> Image.Image:
    """A gradient between four muted corner colors, scaled up from a 2x2 image."""
    corners = rng.integers(70, 200, size=(4, 3))
    seed = Image.new("RGB", (2, 2))
    seed.putdata([(int(c[0]), int(c[1]), int(c[2])) for c in corners])
    return seed.resize((width, height), Image.Resampling.BILINEAR)


def _draw_face(draw: ImageDraw.ImageDraw, box: tuple[float, float, float, float], look: Look, vary: int) -> None:
    x1, y1, x2, y2 = box
    box_width, box_height = x2 - x1, y2 - y1
    center_x = (x1 + x2) / 2
    face_width = box_width * look.aspect
    left, right = center_x - face_width / 2, center_x + face_width / 2
    skin = _shade(look.skin, vary)
    # Hair sits behind the face, so the face is drawn over its lower part.
    draw.ellipse((left - face_width * 0.04, y1, right + face_width * 0.04, y1 + box_height * 0.7), fill=look.hair)
    draw.ellipse((left, y1 + box_height * 0.12, right, y2), fill=skin)
    eye_y = y1 + box_height * 0.42
    eye_radius = max(1.0, face_width * 0.07)
    for eye_x in (center_x - face_width * 0.2, center_x + face_width * 0.2):
        draw.ellipse(
            (eye_x - eye_radius * 1.4, eye_y - eye_radius, eye_x + eye_radius * 1.4, eye_y + eye_radius),
            fill=(245, 245, 245),
        )
        draw.ellipse((eye_x - eye_radius, eye_y - eye_radius, eye_x + eye_radius, eye_y + eye_radius), fill=look.eyes)
    mouth_y = y1 + box_height * 0.75
    draw.line(
        (center_x - face_width * 0.15, mouth_y, center_x + face_width * 0.15, mouth_y),
        fill=_shade(skin, -60),
        width=max(1, round(face_width * 0.03)),
    )


def render_asset(corpus: Corpus, asset_row: int, width: int, height: int) -> Image.Image:
    """Draw every face of one asset at its box scaled to (width, height), over a per-asset gradient."""
    faces = corpus.faces
    rng = np.random.default_rng([asset_row, ASSET_SALT])
    image = _background(rng, width, height)
    draw = ImageDraw.Draw(image)
    for row in np.flatnonzero(faces.face_asset == asset_row):
        x1, y1, x2, y2 = (int(value) for value in faces.boxes[row])
        image_width, image_height = (int(value) for value in faces.image_sizes[row])
        scale_x, scale_y = width / image_width, height / image_height
        face_rng = np.random.default_rng([int(row), ASSET_SALT])
        look = identity_look(int(corpus.identity_of_face[row]))
        _draw_face(draw, (x1 * scale_x, y1 * scale_y, x2 * scale_x, y2 * scale_y), look, int(face_rng.integers(-8, 9)))
    return image


SCENE_SALT = 0x5CE


def render_scene(seed: int, width: int, height: int) -> Image.Image:
    """A photo with no faces whose every quarter turn looks different, for the Orientation tab's duplicate scan.

    It is a gradient with a light band along its top edge and a few shapes at fixed places.
    So no turn maps it onto itself.
    """
    rng = np.random.default_rng([seed, SCENE_SALT])
    image = _background(rng, width, height)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, height // 6), fill=(235, 235, 225))
    for _ in range(5):
        x, y = float(rng.uniform(0.1, 0.7)) * width, float(rng.uniform(0.3, 0.8)) * height
        side = float(rng.uniform(0.08, 0.2)) * min(width, height)
        shade = int(rng.integers(0, 60))
        draw.ellipse((x, y, x + side, y + side * 0.6), fill=(shade, shade, shade + 30))
    return image


def textured_scene(seed: int, width: int, height: int) -> Image.Image:
    """A scene with detail all over it, which matching needs and a flat drawing lacks."""
    rng = np.random.default_rng(seed)
    coarse = rng.uniform(38, 218, (height // 12, width // 12, 3)).astype(np.uint8)
    noise = np.asarray(Image.fromarray(coarse).resize((width, height), Image.Resampling.BICUBIC), np.float32)
    scene = np.asarray(render_scene(seed, width, height), np.float32)
    return Image.fromarray((scene + noise - 128).clip(0, 255).astype(np.uint8))
