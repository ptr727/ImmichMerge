"""The only module that contains SQL: the required Immich schema and the status counts."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import LiteralString

import psycopg

# Verified against Immich 3.4.2.
# Person has no id column, since it is keyed by personGroupId and ownerId.
REQUIRED: dict[str, list[str]] = {
    "face_search": ["faceId", "embedding"],
    "asset_face": [
        "id",
        "assetId",
        "personGroupId",
        "imageWidth",
        "imageHeight",
        "boundingBoxX1",
        "boundingBoxY1",
        "boundingBoxX2",
        "boundingBoxY2",
        "deletedAt",
        "isVisible",
        "ownerId",
    ],
    "person": ["ownerId", "personGroupId", "name", "faceAssetId", "isHidden"],
    "asset": [
        "id",
        "ownerId",
        "localDateTime",
        "deletedAt",
        "visibility",
        "width",
        "height",
        "type",
        "livePhotoVideoId",
        "originalFileName",
        "duplicateId",
    ],
    "asset_edit": ["assetId", "action", "parameters", "sequence"],
}

COLUMNS_SQL = (
    "SELECT table_name, column_name FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = ANY(%s)"
)

# The filter Immich applies to its own person face counts, so the tool's counts match Immich's pages.
_FACE_JOIN: LiteralString = 'FROM asset_face JOIN asset ON asset.id = asset_face."assetId"'
_VISIBLE_WHERE: LiteralString = (
    'WHERE asset_face."deletedAt" IS NULL AND asset_face."isVisible" IS TRUE '
    "AND asset.visibility = 'timeline' AND asset.\"deletedAt\" IS NULL"
)
VISIBLE_FACES: LiteralString = _FACE_JOIN + " " + _VISIBLE_WHERE

# The faces the store holds: the visible faces of one owner that have an embedding.
# A face with no `face_search` row, such as one read from EXIF, is not in the store.
# The owner is the only parameter.
STORE_FACES: LiteralString = (
    _FACE_JOIN
    + ' JOIN face_search ON face_search."faceId" = asset_face.id '
    + _VISIBLE_WHERE
    + ' AND asset_face."ownerId" = %s'
)

_FACE_COLUMNS: LiteralString = (
    'asset_face.id::text, asset_face."assetId"::text, '
    'asset_face."boundingBoxX1"::integer, asset_face."boundingBoxY1"::integer, '
    'asset_face."boundingBoxX2"::integer, asset_face."boundingBoxY2"::integer, '
    'asset_face."imageWidth"::integer, asset_face."imageHeight"::integer, '
    'asset."localDateTime"::timestamp, face_search.embedding::real[]'
)

# One binary COPY row per face, in the field order `parse_face_row` reads.
# The session time zone is UTC, so the `timestamp` cast of Immich's local date time keeps the wall clock Immich stores.
FACES_COPY_SQL: LiteralString = "COPY (SELECT " + _FACE_COLUMNS + " " + STORE_FACES + ") TO STDOUT (FORMAT BINARY)"
FACES_BY_ID_COPY_SQL: LiteralString = (
    "COPY (SELECT " + _FACE_COLUMNS + " " + STORE_FACES + " AND asset_face.id = ANY(%s::uuid[])) "
    "TO STDOUT (FORMAT BINARY)"
)
FACES_COUNT_SQL: LiteralString = "SELECT count(*) " + STORE_FACES

# Every store-eligible face with its person's group id, or null for a loose face.
# The person row is matched on both the group id and the owner.
# So another owner's person sharing a group id never answers.
ASSIGNMENTS_SQL: LiteralString = (
    'SELECT asset_face.id::text, person."personGroupId"::text '
    + _FACE_JOIN
    + ' JOIN face_search ON face_search."faceId" = asset_face.id'
    ' LEFT JOIN person ON person."personGroupId" = asset_face."personGroupId"'
    ' AND person."ownerId" = asset_face."ownerId" ' + _VISIBLE_WHERE + ' AND asset_face."ownerId" = %s'
)
PERSON_FACES_SQL: LiteralString = (
    'SELECT "personGroupId"::text, id::text FROM asset_face '
    'WHERE "deletedAt" IS NULL AND "ownerId" = %s AND "personGroupId" = ANY(%s::uuid[]) '
    'ORDER BY "personGroupId", id'
)
PEOPLE_SQL: LiteralString = (
    'SELECT "personGroupId"::text, name, "isHidden", "faceAssetId"::text FROM person WHERE "ownerId" = %s'
)

# Every rotate edit on one owner's assets, with the asset's size after orientation and edits, 0 where Immich has none.
# Immich allows one rotate edit per asset and validates its angle as 0, 90, 180, or 270.
ROTATE_EDITS_SQL: LiteralString = (
    "SELECT asset.id::text, (asset_edit.parameters->>'angle')::integer, "
    "coalesce(asset.width, 0)::integer, coalesce(asset.height, 0)::integer "
    'FROM asset_edit JOIN asset ON asset.id = asset_edit."assetId" '
    'WHERE asset_edit.action = \'rotate\' AND asset."deletedAt" IS NULL AND asset."ownerId" = %s'
)

# The owner's images the Orientation tab may queue, the owner being the first parameter.
# Each is on the timeline, not trashed, and has recorded dimensions.
# None is a live photo or has a GIF or SVG file name, since Immich refuses an edit to either.
# The doubled percent sign is a literal one, since every query here runs with parameters.
_ORIENTATION_IMAGES: LiteralString = (
    "FROM asset WHERE asset.\"ownerId\" = %s AND asset.type = 'IMAGE' AND asset.visibility = 'timeline' "
    'AND asset."deletedAt" IS NULL AND asset."livePhotoVideoId" IS NULL AND asset.width > 0 AND asset.height > 0 '
    "AND lower(asset.\"originalFileName\") NOT LIKE '%%.gif' AND lower(asset.\"originalFileName\") NOT LIKE '%%.svg'"
)
_ORIENTATION_COLUMNS: LiteralString = "asset.id::text, asset.width::integer, asset.height::integer"

# The images among the given ids that the Orientation tab may queue, with each one's size after orientation and edits.
# The parameters are the owner and the asset ids.
ORIENTATION_ASSETS_SQL: LiteralString = (
    "SELECT " + _ORIENTATION_COLUMNS + " " + _ORIENTATION_IMAGES + " AND asset.id = ANY(%s::uuid[])"
)

# Every image the Orientation tab may queue that sits in an Immich duplicate group, with its group, by group.
# The owner is the only parameter.
DUPLICATE_IMAGES_SQL: LiteralString = (
    "SELECT "
    + _ORIENTATION_COLUMNS
    + ', asset."duplicateId"::text '
    + _ORIENTATION_IMAGES
    + ' AND asset."duplicateId" IS NOT NULL ORDER BY asset."duplicateId", asset.id'
)

# The edit list of each of the owner's given assets, in Immich's sequence order, which is the order it applies them.
# The parameters are the owner and the asset ids.
ASSET_EDITS_SQL: LiteralString = (
    'SELECT asset_edit."assetId"::text, asset_edit.action::text, asset_edit.parameters '
    'FROM asset_edit JOIN asset ON asset.id = asset_edit."assetId" '
    'WHERE asset."ownerId" = %s AND asset_edit."assetId" = ANY(%s::uuid[]) '
    'ORDER BY asset_edit."assetId", asset_edit.sequence'
)

# How many faces that are not deleted each of the owner's given assets holds, 0 included.
# The parameters are the owner and the asset ids.
ASSET_FACE_COUNTS_SQL: LiteralString = (
    "SELECT asset.id::text, (SELECT count(*) FROM asset_face "
    'WHERE asset_face."assetId" = asset.id AND asset_face."deletedAt" IS NULL)::integer '
    'FROM asset WHERE asset."ownerId" = %s AND asset.id = ANY(%s::uuid[])'
)

# Each face that is not deleted on the owner's given assets, with the size of the image its box was detected on.
# The parameters are the owner and the asset ids.
ASSET_FACES_SQL: LiteralString = (
    'SELECT asset_face."assetId"::text, asset_face.id::text, asset_face."imageWidth", asset_face."imageHeight", '
    "coalesce(person.name, '') <> '' "
    'FROM asset_face JOIN asset ON asset.id = asset_face."assetId" '
    'LEFT JOIN person ON person."personGroupId" = asset_face."personGroupId" '
    'AND person."ownerId" = asset_face."ownerId" '
    'WHERE asset."ownerId" = %s AND asset_face."assetId" = ANY(%s::uuid[]) AND asset_face."deletedAt" IS NULL '
    'ORDER BY asset_face."assetId", asset_face.id'
)

COUNTS_SQL: dict[str, LiteralString] = {
    "faces": "SELECT count(*) " + VISIBLE_FACES,
    "people": "SELECT count(*) FROM person",
    "named_people": "SELECT count(*) FROM person WHERE coalesce(name, '') <> ''",
    "loose_faces": "SELECT count(*) " + VISIBLE_FACES + ' AND asset_face."personGroupId" IS NULL',
}


@dataclass
class DatabaseStatus:
    """Outcome of one database status check."""

    reachable: bool = False
    schema_ok: bool = False
    missing: list[str] = field(default_factory=lambda: [])
    counts: dict[str, int] = field(default_factory=lambda: {})
    error: str | None = None


def find_missing(listing: Iterable[tuple[str, str]]) -> list[str]:
    """Return every required table or column absent from a (table, column) listing, by name."""
    present: dict[str, set[str]] = {}
    for table, column in listing:
        present.setdefault(table, set()).add(column)
    missing: list[str] = []
    for table, columns in REQUIRED.items():
        if table not in present:
            missing.append(table)
            continue
        missing.extend(f"{table}.{column}" for column in columns if column not in present[table])
    return missing


def connect_read_only(url: str) -> psycopg.Connection:
    """Open a session that no write can run in, with one snapshot for every statement, in UTC."""
    conn = psycopg.connect(url, connect_timeout=5)
    conn.read_only = True
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    conn.execute("SET TIME ZONE 'UTC'")
    return conn


def check_database(url: str | None) -> DatabaseStatus:
    """Connect read-only, verify the schema, and count rows when the schema is complete."""
    status = DatabaseStatus()
    if not url:
        status.error = "No database URL is configured"
        return status
    try:
        with connect_read_only(url) as conn:
            status.reachable = True
            with conn.cursor() as cur:
                cur.execute(COLUMNS_SQL, (list(REQUIRED),))
                status.missing = find_missing((str(row[0]), str(row[1])) for row in cur.fetchall())
                status.schema_ok = not status.missing
                if status.schema_ok:
                    for name, sql in COUNTS_SQL.items():
                        cur.execute(sql)
                        row = cur.fetchone()
                        status.counts[name] = int(row[0]) if row else 0
    except psycopg.Error as error:
        status.error = f"Database check failed: {type(error).__name__}"
    return status


CheckFn = Callable[[str | None], DatabaseStatus]
