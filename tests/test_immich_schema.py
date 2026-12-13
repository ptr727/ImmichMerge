import re

import psycopg
import pytest

from immich_people_merge import immich_schema
from immich_people_merge.immich_schema import REQUIRED, check_database, find_missing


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
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: conn)  # pyright: ignore[reportUnknownLambdaType]
    status = check_database("postgresql://example.invalid/db")
    assert conn.read_only
    assert conn.isolation_level == psycopg.IsolationLevel.REPEATABLE_READ
    assert conn.executed == ["SET TIME ZONE 'UTC'"]
    assert status.reachable
    assert status.schema_ok
    assert status.counts == {"faces": 7, "people": 7, "named_people": 7, "loose_faces": 7}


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
        "count",
        "coalesce",
        "integer",
        "real",
        "text",
        "timestamp",
        "uuid",
    ]
)


def read_columns(query: str) -> set[tuple[str, str]]:
    """The (table, column) pairs one query reads.

    A qualified reference names its table. Every other identifier that is neither SQL nor a table is a column.
    Such a column must sit in a query on one table, so the table it belongs to is never a guess.
    """
    tables = set(re.findall(r"\b(?:FROM|JOIN) (\w+)", query))
    pairs = {(table, column) for table, column in re.findall(r'\b(\w+)\."?(\w+)"?', query) if table in tables}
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
        "ROTATE_EDITS_SQL",
        "PEOPLE_SQL",
        "FACES_COPY_SQL",
        "COUNTS_SQL[faces]",
        "ORIENTATION_ASSETS_SQL",
        "DUPLICATE_IMAGES_SQL",
        "ASSET_EDITS_SQL",
        "ASSET_FACE_COUNTS_SQL",
        "ASSET_FACES_SQL",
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
    ["ORIENTATION_ASSETS_SQL", "DUPLICATE_IMAGES_SQL", "ASSET_EDITS_SQL", "ASSET_FACE_COUNTS_SQL", "ASSET_FACES_SQL"],
)
def test_each_orientation_query_is_scoped_to_one_owner(name: str) -> None:
    query: str = getattr(immich_schema, name)
    assert query.count('asset."ownerId" = %s') == 1
    assert query.index("%s") == query.index('asset."ownerId" = %s') + len('asset."ownerId" = ')


@pytest.mark.parametrize("name", ["ORIENTATION_ASSETS_SQL", "DUPLICATE_IMAGES_SQL"])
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


def test_required_is_exactly_what_the_queries_read() -> None:
    read = set().union(*(read_columns(query) for query in queries().values()))
    required = {(table, column) for table, columns in REQUIRED.items() for column in columns}
    assert sorted(read - required) == []
    assert sorted(required - read) == []


def test_the_asset_faces_query_names_a_face_by_its_owners_person_alone() -> None:
    query = immich_schema.ASSET_FACES_SQL
    assert "coalesce(person.name, '') <> ''" in query
    assert (
        'LEFT JOIN person ON person."personGroupId" = asset_face."personGroupId" '
        'AND person."ownerId" = asset_face."ownerId"'
    ) in query
