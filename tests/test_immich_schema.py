import re
from typing import Any, cast

import psycopg
import pytest
from support import answering

from immich_merge import immich_schema
from immich_merge.immich_schema import OPTIONAL, REQUIRED, check_database, find_missing


def full_listing() -> list[tuple[str, str]]:
    return [(table, column) for table, columns in REQUIRED.items() for column in columns]


def test_all_present() -> None:
    assert find_missing(full_listing()) == []


def test_missing_column_and_table_named() -> None:
    listing = [pair for pair in full_listing() if pair != ("asset_face", "personGroupId") and pair[0] != "asset"]
    assert find_missing(listing) == ["asset_face.personGroupId", "asset"]


def test_no_database_url() -> None:
    status = check_database(None)
    assert not status.reachable
    assert status.error


def test_unreachable_database() -> None:
    status = check_database("postgresql://nobody@127.0.0.1:1/none?connect_timeout=1")
    assert not status.reachable
    assert status.error is not None
    assert "OperationalError" in status.error


def test_person_has_no_id_column() -> None:
    assert "id" not in REQUIRED["person"]
    assert "personGroupId" in REQUIRED["person"]


@pytest.mark.parametrize("table", list(REQUIRED))
def test_each_table_checked(table: str) -> None:
    assert find_missing(pair for pair in full_listing() if pair[0] != table) == [table]


def test_counts_from_a_complete_schema_over_a_read_only_session(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeCursor:
        def __init__(self) -> None:
            self.last = ""

        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, _params: object = None) -> None:
            self.last = sql

        def fetchall(self) -> list[tuple[str, str]]:
            return full_listing()

        def fetchone(self) -> tuple[int]:
            return (7,)

    class FakeConnection:
        def __init__(self) -> None:
            self.read_only = False
            self.isolation_level: psycopg.IsolationLevel | None = None
            self.executed: list[str] = []

        def __enter__(self) -> FakeConnection:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str) -> None:
            self.executed.append(sql)

        def cursor(self) -> FakeCursor:
            return FakeCursor()

    conn = FakeConnection()
    monkeypatch.setattr(psycopg, "connect", answering(conn))
    status = check_database("postgresql://example.invalid/db")
    assert conn.read_only
    assert conn.isolation_level == psycopg.IsolationLevel.REPEATABLE_READ
    assert conn.executed == ["SET TIME ZONE 'UTC'"]
    assert status.reachable
    assert status.schema_ok
    assert status.counts == {"faces": 7, "people": 7, "named_people": 7, "loose_faces": 7}
    assert status.smart_search == "granted"


def queries() -> dict[str, str]:
    """Every query the tool runs on Immich's tables, by name, the column listing of the check itself aside."""
    found = {
        name: value
        for name, value in vars(immich_schema).items()
        if name.endswith("_SQL") and name != "COLUMNS_SQL" and isinstance(value, str)
    }
    found.update({f"COUNTS_SQL[{name}]": sql for name, sql in immich_schema.COUNTS_SQL.items()})
    return found


SQL_WORDS = frozenset(
    [
        "SELECT",
        "FROM",
        "JOIN",
        "LEFT",
        "ON",
        "WHERE",
        "AND",
        "IS",
        "NULL",
        "TRUE",
        "ANY",
        "ORDER",
        "BY",
        "COPY",
        "TO",
        "STDOUT",
        "FORMAT",
        "BINARY",
        "NOT",
        "LIKE",
        "lower",
        "max",
        "count",
        "coalesce",
        "integer",
        "real",
        "text",
        "timestamp",
        "uuid",
        "bytea",
        "EXISTS",
        "LIMIT",
        "md5",
        "to_regclass",
        "has_table_privilege",
        "CASE",
        "WHEN",
        "THEN",
        "END",
        "encode",
    ]
)


def read_columns(query: str) -> set[tuple[str, str]]:
    """The (table, column) pairs one query reads.

    A qualified reference names its table. Every other identifier that is neither SQL nor a table is a column.
    Such a column must sit in a query on one table, so the table it belongs to is never a guess.
    """
    tables = set(re.findall(r"\b(?:FROM|JOIN) (\w+)", query))
    qualified: list[tuple[str, str]] = re.findall(r'\b(\w+)\."?(\w+)"?', query)
    pairs = {(table, column) for table, column in qualified if table in tables}
    rest = re.sub(r"'[^']*'|%s|\b\w+\.\"?\w+\"?", " ", query)
    bare = set(re.findall(r"\b([A-Za-z_]\w*)\b", rest)) - SQL_WORDS - tables
    if bare:
        assert len(tables) == 1, f"unqualified {sorted(bare)} in a query on {sorted(tables)}"
        (table,) = tables
        pairs |= {(table, column) for column in bare}
    return pairs


def test_a_column_the_queries_read_is_found_whether_quoted_qualified_or_bare() -> None:
    query = "SELECT person.color, \"shade\", tone::text FROM person WHERE x = %s AND kind = 'hue'"
    assert read_columns(query) == {
        ("person", "color"),
        ("person", "shade"),
        ("person", "tone"),
        ("person", "x"),
        ("person", "kind"),
    }
    assert read_columns('SELECT a.id FROM a JOIN b ON b."aId" = a.id') == {("a", "id"), ("b", "aId")}
    with pytest.raises(AssertionError, match="unqualified"):
        read_columns("SELECT hue FROM a JOIN b ON b.id = a.id")


def test_the_queries_are_collected() -> None:
    assert {
        "EDIT_LISTS_SQL",
        "PEOPLE_SQL",
        "FACES_COPY_SQL",
        "COUNTS_SQL[faces]",
        "ORIENTATION_ASSETS_SQL",
        "DUPLICATE_IMAGES_SQL",
        "ASSET_EDITS_SQL",
        "ASSET_FACE_COUNTS_SQL",
        "ASSET_FACES_SQL",
        "PREVIEW_VERSIONS_SQL",
    } <= set(queries())


def test_the_orientation_tabs_columns_are_required_and_named_when_missing() -> None:
    orientation = [
        ("asset", "type"),
        ("asset", "livePhotoVideoId"),
        ("asset", "originalFileName"),
        ("asset", "duplicateId"),
        ("asset_edit", "sequence"),
    ]
    assert find_missing(pair for pair in full_listing() if pair not in orientation) == [
        "asset.type",
        "asset.livePhotoVideoId",
        "asset.originalFileName",
        "asset.duplicateId",
        "asset_edit.sequence",
    ]


@pytest.mark.parametrize(
    "name",
    [
        "ORIENTATION_ASSETS_SQL",
        "ORIENTATION_NEWEST_SQL",
        "ORIENTATION_IDS_SQL",
        "DUPLICATE_IMAGES_SQL",
        "ASSET_EDITS_SQL",
        "ASSET_FACE_COUNTS_SQL",
        "ASSET_FACES_SQL",
        "PHOTOS_SQL",
        "PHOTOS_BY_SHA1_SQL",
        "PREVIEW_VERSIONS_SQL",
        "SMART_SEARCH_COUNT_SQL",
        "SMART_SEARCH_SAMPLE_SQL",
        "SMART_SEARCH_COPY_SQL",
        "SMART_SEARCH_BY_ID_COPY_SQL",
    ],
)
def test_each_orientation_query_is_scoped_to_one_owner(name: str) -> None:
    query: str = getattr(immich_schema, name)
    assert query.count('asset."ownerId" = %s') == 1
    assert query.index("%s") == query.index('asset."ownerId" = %s') + len('asset."ownerId" = ')


@pytest.mark.parametrize(
    "name",
    [
        "ORIENTATION_ASSETS_SQL",
        "ORIENTATION_NEWEST_SQL",
        "ORIENTATION_IDS_SQL",
        "DUPLICATE_IMAGES_SQL",
        "SMART_SEARCH_COUNT_SQL",
        "SMART_SEARCH_SAMPLE_SQL",
        "SMART_SEARCH_COPY_SQL",
        "SMART_SEARCH_BY_ID_COPY_SQL",
    ],
)
def test_an_orientation_image_query_admits_only_an_editable_image_on_the_timeline(name: str) -> None:
    query: str = getattr(immich_schema, name)
    for condition in (
        "asset.type = 'IMAGE'",
        "asset.visibility = 'timeline'",
        'asset."deletedAt" IS NULL',
        'asset."livePhotoVideoId" IS NULL',
        "asset.width > 0 AND asset.height > 0",
        """lower(asset."originalFileName") NOT LIKE '%%.gif'""",
        """lower(asset."originalFileName") NOT LIKE '%%.svg'""",
    ):
        assert condition in query


def test_the_photo_analysis_reads_every_timeline_image_live_photos_and_gifs_included() -> None:
    query = immich_schema.PREVIEW_VERSIONS_SQL
    assert query.split(" WHERE ")[1].split(" AND ") == [
        'asset."ownerId" = %s',
        "asset.type = 'IMAGE'",
        "asset.visibility = 'timeline'",
        'asset."deletedAt" IS NULL',
        "asset.width > 0",
        "asset.height > 0",
    ]


def test_required_is_exactly_what_the_queries_read() -> None:
    read = set[tuple[str, str]]().union(*(read_columns(query) for query in queries().values()))
    required = {(table, column) for table, columns in REQUIRED.items() for column in columns}
    optional = {(table, column) for table, columns in OPTIONAL.items() for column in columns}
    assert sorted(read - required - optional) == []
    assert sorted(required - read) == []
    assert sorted(optional - read) == []


def test_the_asset_faces_query_names_a_face_by_its_owners_person_alone() -> None:
    query = immich_schema.ASSET_FACES_SQL
    assert "coalesce(person.name, '') <> ''" in query
    assert (
        'LEFT JOIN person ON person."personGroupId" = asset_face."personGroupId" '
        'AND person."ownerId" = asset_face."ownerId"'
    ) in query


class SmartSearchCursor:
    """Answers the two smart_search reads from fixed values and records which ran."""

    def __init__(self, present: bool, granted: bool) -> None:
        self.present = present
        self.granted = granted
        self.ran: list[str] = []
        self.last = ""

    def execute(self, sql: str) -> None:
        self.ran.append(sql)
        self.last = sql

    def fetchone(self) -> tuple[bool]:
        return (self.present if self.last == immich_schema.SMART_SEARCH_PRESENT_SQL else self.granted,)


def as_cursor(fake: SmartSearchCursor) -> psycopg.Cursor[Any]:
    return cast("psycopg.Cursor[Any]", fake)


@pytest.mark.parametrize(
    ("present", "granted", "expected"),
    [(True, True, "granted"), (False, False, "missing"), (True, False, "not_granted")],
)
def test_the_optional_smart_search_entry_has_three_states(present: bool, granted: bool, expected: str) -> None:
    cursor = SmartSearchCursor(present, granted)
    assert immich_schema.check_smart_search(as_cursor(cursor)) == expected
    assert immich_schema.smart_search_state(present, granted) == expected


def test_the_grant_is_read_only_for_a_table_that_is_present() -> None:
    absent = SmartSearchCursor(False, True)
    immich_schema.check_smart_search(as_cursor(absent))
    assert absent.ran == [immich_schema.SMART_SEARCH_PRESENT_SQL]
    there = SmartSearchCursor(True, True)
    immich_schema.check_smart_search(as_cursor(there))
    assert there.ran == [immich_schema.SMART_SEARCH_PRESENT_SQL, immich_schema.SMART_SEARCH_GRANT_SQL]


def test_a_missing_smart_search_does_not_fail_the_required_schema() -> None:
    assert "smart_search" not in REQUIRED
    assert find_missing(full_listing()) == []


def test_the_smart_search_queries_admit_what_the_orientation_queue_admits_and_no_edited_asset() -> None:
    for query in (
        immich_schema.SMART_SEARCH_COUNT_SQL,
        immich_schema.SMART_SEARCH_SAMPLE_SQL,
        immich_schema.SMART_SEARCH_COPY_SQL,
        immich_schema.SMART_SEARCH_BY_ID_COPY_SQL,
    ):
        assert immich_schema.ORIENTATION_CONDITIONS in query
        assert 'NOT EXISTS (SELECT 1 FROM asset_edit WHERE asset_edit."assetId" = asset.id)' in query
