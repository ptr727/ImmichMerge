"""What both steps of the two-library replay proof read of an Immich database."""

from dataclasses import dataclass

import psycopg

from immich_merge.replay import MIN_OVERLAP, overlap

FACES = (
    'SELECT face.id::text, face."assetId"::text, face."personGroupId"::text, face."boundingBoxX1", '
    'face."boundingBoxY1", face."boundingBoxX2", face."boundingBoxY2", face."imageWidth", face."imageHeight" '
    'FROM asset_face face JOIN asset ON asset.id = face."assetId" '
    'JOIN face_search ON face_search."faceId" = face.id '
    'WHERE face."deletedAt" IS NULL AND face."isVisible" IS TRUE '
    'AND asset.visibility = \'timeline\' AND asset."deletedAt" IS NULL AND face."ownerId" = %s'
)
"""The faces the tool holds: those Immich counts on its own pages that have an embedding."""


@dataclass(frozen=True)
class Face:
    asset_id: str
    person_id: str | None
    box: tuple[float, float, float, float]
    """Scaled to 0..1 of the unedited picture."""


def scaled(box: list[int], width: int, height: int) -> tuple[float, float, float, float]:
    return box[0] / width, box[1] / height, box[2] / width, box[3] / height


def faces(db: psycopg.Connection, owner_id: str) -> dict[str, Face]:
    return {
        str(face_id): Face(str(asset_id), None if person is None else str(person), scaled(box, width, height))
        for face_id, asset_id, person, *box, width, height in db.execute(FACES, (owner_id,)).fetchall()
    }


def counterpart(box: tuple[float, float, float, float], asset_id: str, here: dict[str, Face]) -> str | None:
    """The face of one photo that lies where the box does."""
    scored = [(overlap(box, face.box), face_id) for face_id, face in here.items() if face.asset_id == asset_id]
    shared, face_id = max(scored, default=(0.0, None))
    return face_id if shared >= MIN_OVERLAP else None


def edited(db: psycopg.Connection) -> set[str]:
    """Every asset that holds an edit."""
    return {str(row[0]) for row in db.execute('SELECT DISTINCT "assetId"::text FROM asset_edit').fetchall()}
