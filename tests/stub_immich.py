"""A stub Immich answering the routes the tool calls, with Immich 4.0 behavior.

The shapes follow Immich's source at v4.0.0-rc.0. Admin config routes need an admin key with
adminConfig.read or adminConfig.update, and PUT takes the full object. /admin/config/fields lists each field's
sources, and a change to a locked field is refused.
The asset edit, asset job, and smart search routes follow v4.0.0-rc.1.
`StubImmich.suspect_reads` answers the Orientation tab's owner-scoped database reads over the same assets.
"""

import copy
import io
import json
import operator
import re
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import numpy as np
from fake_reads import FakeReads
from numpy.typing import NDArray
from PIL import Image
from synthetic import Corpus
from synthetic_images import render_asset

from immich_merge.face_store import (
    AssetEdit,
    AssignmentSnapshot,
    FaceSnapshot,
    FaceSource,
    FixtureSource,
    PersonRecord,
    faces_by_person,
)
from immich_merge.media import orientation_transpose, original_size
from immich_merge.orientation import AssetFace, DuplicateImage, ReadFailedError, SuspectSession, photo_identity
from immich_merge.state import Photo

# The key owner's id, a UUID as Immich's are.
STUB_USER_ID = "0c0c0c0c-0c0c-4c0c-8c0c-0c0c0c0c0c0c"

# Long edge in pixels per thumbnail size; fullsize is the original size and is served through a redirect.
THUMBNAIL_EDGES = {"thumbnail": 250, "preview": 1440}
IMAGE_TYPE = "image/jpeg"
_ASSET_ROUTE = re.compile(r"/api/assets/([^/]+)/(thumbnail|original)")
_FACE_ROUTE = re.compile(r"/api/faces/([^/]+)")
_PERSON_ROUTE = re.compile(r"/api/people/([^/]+)")
_EDITS_ROUTE = re.compile(r"/api/assets/([^/]+)/edits")
_SEARCH_FILTER_KEYS = frozenset(
    [
        "albumIds",
        "checksum",
        "city",
        "country",
        "createdAt",
        "description",
        "encodedVideoPath",
        "fileSizeInBytes",
        "hasAlbums",
        "hasPeople",
        "hasTags",
        "id",
        "isEncoded",
        "isFavorite",
        "isMotion",
        "isOffline",
        "lensModel",
        "libraryId",
        "make",
        "model",
        "ocr",
        "or",
        "originalFileName",
        "originalPath",
        "personIds",
        "rating",
        "state",
        "tagIds",
        "takenAt",
        "trashedAt",
        "type",
        "updatedAt",
        "visibility",
    ]
)
_DATE_OPERATORS: dict[str, Callable[[datetime, datetime], bool]] = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
}
_EDIT_PARAMETERS: dict[str, dict[str, Callable[[object], bool]]] = {
    "crop": {
        "x": lambda value: _is_int(value) and cast("int", value) >= 0,
        "y": lambda value: _is_int(value) and cast("int", value) >= 0,
        "width": lambda value: _is_int(value) and cast("int", value) >= 1,
        "height": lambda value: _is_int(value) and cast("int", value) >= 1,
    },
    "rotate": {"angle": lambda value: _is_int(value) and value in (0, 90, 180, 270)},
    "mirror": {"axis": lambda value: value in ("horizontal", "vertical")},
}
ASSET_JOB_NAMES = ("refresh-faces", "refresh-metadata", "regenerate-thumbnail", "transcode-video")

DEFAULT_CONFIG: dict[str, Any] = {
    "machineLearning": {
        "enabled": True,
        "urls": ["http://immich-machine-learning:3003"],
        "clip": {"enabled": True, "modelName": "ViT-B-32__openai"},
        "facialRecognition": {
            "enabled": True,
            "modelName": "buffalo_l",
            "minScore": 0.7,
            "maxDistance": 0.5,
            "minFaces": 3,
        },
    },
    "job": {"faceDetection": {"concurrency": 2}},
}

DEFAULT_PREFERENCES: dict[str, Any] = {
    "people": {"enabled": True, "sidebarWeb": False, "minimumFaces": 3},
    "tags": {"enabled": False},
}


@dataclass
class KeyRecord:
    """One API key: its permissions, whether its owner is an admin, and its owner's preferences.

    `owner` is the id of the user it belongs to, who alone lists it and changes its permissions.
    """

    permissions: list[str]
    admin: bool = True
    preferences: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_PREFERENCES))
    owner: str = STUB_USER_ID
    id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class StubAsset:
    """One asset behind the edit and asset job routes.

    `size` is its recorded width and height, or None where Immich has not recorded them.
    `refusal` is the reason Immich refuses an edit write to it, as for a video, a live photo, a panorama, a GIF, or
    an SVG.
    An asset that is not `owned` belongs to another user.
    It is `shared` where a partner or a shared album lets the key's owner read it, which the edits GET admits.
    These edits are what Immich's edit routes answer.
    `Library.asset_edits` is the database's edit list and sizes, which the face crops and the drawn images read.
    In Immich a write changes the rotate at once, and the size and the drawn images once its thumbnail job runs.
    The stub models the drawn images alone.
    While `StubImmich.hold_redraw` is set, a write leaves `drawn` holding the edits the images were last drawn with.
    `StubImmich.redraw` then runs the job.
    The fields after those are the database's view, which `StubImmich.suspect_reads` answers.
    `face_ids` holds each face that is not deleted.
    Where it holds any face, it also gives the face count in place of `faces`.
    `named_faces` holds those of its faces that sit on a person with a name.
    `created_at` is when Immich recorded it, which the newest-asset read and a smart search's `createdAt` filter use.
    `updated_at` is the row's `updatedAt`, which versions its preview.
    An asset with a `picture` has its thumbnail route served from it, its edits applied where the request asks.
    `sha1`, `exif_orientation`, and `original_size` identify its original file, the last being `size` where None.
    """

    edits: list[dict[str, Any]] = field(default_factory=lambda: [])
    size: tuple[int, int] | None = (4000, 3000)
    refusal: str | None = None
    owned: bool = True
    shared: bool = False
    kind: str = "IMAGE"
    visibility: str = "timeline"
    trashed: bool = False
    live_photo: bool = False
    file_name: str = "photo.jpg"
    duplicate_id: str | None = None
    faces: int = 0
    face_ids: set[str] = field(default_factory=lambda: set())
    named_faces: set[str] = field(default_factory=set[str])
    picture: Image.Image | None = None
    drawn: list[dict[str, Any]] | None = None
    created_at: datetime = datetime(2024, 1, 1, tzinfo=UTC)
    updated_at: str = "2024-01-01 00:00:00+00"
    sha1: str | None = None
    exif_orientation: str | None = None
    original_size: tuple[int, int] | None = None

    @property
    def admitted(self) -> bool:
        """Whether the Orientation tab's owner-scoped read admits the asset, as `ORIENTATION_ASSETS_SQL` does."""
        return (
            self.owned
            and self.kind == "IMAGE"
            and self.visibility == "timeline"
            and not self.trashed
            and not self.live_photo
            and self.size is not None
            and self.size[0] > 0
            and self.size[1] > 0
            and not self.file_name.lower().endswith((".gif", ".svg"))
        )


@dataclass
class StubPerson:
    """One mutable person of the stub's library."""

    name: str | None
    is_hidden: bool
    feature_face_id: str | None
    birth_date: str | None = None
    is_favorite: bool = False
    color: str | None = None
    created_at: datetime | None = None


@dataclass
class Library:
    """The people, faces, and photos a stub serves, mutable through merge and face reassignment.

    `outside_store` maps each face the store never loads, such as a hidden one, to its person.
    A merge moves those faces with the person, as Immich moves every face.
    """

    corpus: Corpus
    people: dict[str, StubPerson]
    face_person: dict[str, str | None]
    asset_rows: dict[str, int]
    asset_sizes: dict[str, tuple[int, int]]
    # The edited image is the unedited one turned clockwise by the edit's angle, as Immich turns it.
    asset_edits: dict[str, AssetEdit] = field(default_factory=lambda: {})
    outside_store: dict[str, str] = field(default_factory=lambda: {})
    face_asset_ids: dict[str, str] = field(default_factory=lambda: {})

    @classmethod
    def from_corpus(cls, corpus: Corpus) -> Library:
        faces = corpus.faces
        people: dict[str, StubPerson] = {}
        feature: dict[str, str] = {}
        for face_id in faces.face_ids:
            person_id = corpus.assignments.face_person.get(face_id)
            if person_id is not None:
                feature.setdefault(person_id, face_id)
        for person in corpus.assignments.people:
            people[person.id] = StubPerson(
                person.name,
                person.is_hidden,
                feature.get(person.id),
                person.birth_date,
                person.is_favorite,
                person.color,
                person.created_at,
            )
        asset_rows = {asset.id: row for row, asset in enumerate(faces.assets)}
        _, first = np.unique(faces.face_asset, return_index=True)
        asset_sizes = {
            faces.assets[int(faces.face_asset[row])].id: (
                int(faces.image_sizes[row][0]),
                int(faces.image_sizes[row][1]),
            )
            for row in first
        }
        library = cls(corpus, people, dict(corpus.assignments.face_person), asset_rows, asset_sizes)
        library.face_asset_ids = {
            face_id: faces.assets[int(asset)].id
            for face_id, asset in zip(faces.face_ids, faces.face_asset, strict=True)
        }
        return library

    def asset_of_face(self, face_id: str | None) -> str | None:
        """The asset a store face sits on, or None for no face or a face the store never loads."""
        return None if face_id is None else self.face_asset_ids.get(face_id)


class _LibrarySource:
    """A `FaceSource` whose assignments are the stub's current state, as Postgres would show Immich's."""

    def __init__(self, stub: StubImmich, library: Library) -> None:
        self._stub = stub
        self._library = library
        # The stub's face set never changes, so a fixture over the corpus supplies the embeddings, as copies.
        self._faces = FixtureSource(library.corpus.faces, library.corpus.assignments)

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        return self._faces.load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self._faces.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> dict[str, list[str]]:
        with self._stub.lock:
            return faces_by_person(person_ids, [self._library.face_person, self._library.outside_store])

    def load_assignments(self) -> AssignmentSnapshot:
        with self._stub.lock:
            people = [
                PersonRecord(
                    person_id,
                    person.name,
                    person.is_hidden,
                    person.feature_face_id,
                    person.birth_date,
                    person.is_favorite,
                    person.color,
                    self._library.asset_of_face(person.feature_face_id),
                    person.created_at,
                )
                for person_id, person in self._library.people.items()
            ]
            return AssignmentSnapshot(
                people=people, face_person=dict(self._library.face_person), asset_edits=dict(self._library.asset_edits)
            )


class _StubSuspectSession:
    """The owner-scoped reads over the stub's assets, as the queries in `immich_schema` answer them."""

    def __init__(self, stub: StubImmich) -> None:
        self._stub = stub

    def admitted(self, asset_ids: Sequence[str]) -> dict[str, tuple[int, int]]:
        self._stub.read_calls.append(("admitted", list(asset_ids)))
        with self._stub.lock:
            found: dict[str, tuple[int, int]] = {}
            for asset_id in asset_ids:
                asset = self._stub.assets.get(asset_id)
                if asset is not None and asset.admitted and asset.size is not None:
                    found[asset_id] = asset.size
            return found

    def newest_created_at(self) -> datetime | None:
        self._stub.read_calls.append(("newest_created_at", []))
        with self._stub.lock:
            return max((asset.created_at for asset in self._stub.assets.values() if asset.admitted), default=None)

    def image_ids(self) -> list[str]:
        self._stub.read_calls.append(("image_ids", []))
        with self._stub.lock:
            return sorted(
                asset_id for asset_id, asset in self._stub.assets.items() if asset.admitted and asset.size is not None
            )

    def preview_versions(self) -> dict[str, str]:
        self._stub.read_calls.append(("preview_versions", []))
        with self._stub.lock:
            return {
                asset_id: asset.updated_at
                for asset_id, asset in self._stub.assets.items()
                if asset.owned
                and asset.kind == "IMAGE"
                and asset.visibility == "timeline"
                and not asset.trashed
                and asset.size is not None
                and asset.size[0] > 0
                and asset.size[1] > 0
            }

    def duplicate_images(self) -> list[DuplicateImage]:
        self._stub.read_calls.append(("duplicate_images", []))
        with self._stub.lock:
            images = [
                DuplicateImage(asset_id, asset.size[0], asset.size[1], asset.duplicate_id)
                for asset_id, asset in self._stub.assets.items()
                if asset.admitted and asset.duplicate_id is not None and asset.size is not None
            ]
        return sorted(images, key=lambda image: (image.duplicate_id, image.asset_id))

    def edits(self, asset_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
        self._stub.read_calls.append(("edits", list(asset_ids)))
        with self._stub.lock:
            found: dict[str, list[dict[str, Any]]] = {}
            for asset_id in asset_ids:
                asset = self._stub.assets.get(asset_id)
                if asset is not None and asset.owned and asset.edits:
                    found[asset_id] = [
                        {"action": edit["action"], "parameters": copy.deepcopy(edit["parameters"])}
                        for edit in asset.edits
                    ]
            return found

    def photos(self, asset_ids: Sequence[str]) -> dict[str, Photo]:
        self._stub.read_calls.append(("photos", list(asset_ids)))
        with self._stub.lock:
            return {
                asset_id: photo_identity(
                    asset.sha1, asset.exif_orientation, *(asset.original_size or asset.size or (None, None))
                )
                for asset_id in asset_ids
                if (asset := self._stub.assets.get(asset_id)) is not None and asset.owned
            }

    def photos_by_sha1(self, sha1s: Sequence[str]) -> dict[str, Photo]:
        self._stub.read_calls.append(("photos_by_sha1", list(sha1s)))
        wanted = set(sha1s)
        with self._stub.lock:
            ids = [
                asset_id
                for asset_id, asset in self._stub.assets.items()
                if asset.sha1 in wanted and asset.owned and not asset.trashed
            ]
        return self.photos(ids)

    def face_counts(self, asset_ids: Sequence[str]) -> dict[str, int]:
        self._stub.read_calls.append(("face_counts", list(asset_ids)))
        with self._stub.lock:
            return {
                asset_id: len(asset.face_ids) or asset.faces
                for asset_id in asset_ids
                if (asset := self._stub.assets.get(asset_id)) is not None and asset.owned
            }

    def faces(self, asset_ids: Sequence[str]) -> dict[str, list[AssetFace]]:
        self._stub.read_calls.append(("faces", list(asset_ids)))
        with self._stub.lock:
            return {
                asset_id: [AssetFace(face_id, named=face_id in asset.named_faces) for face_id in sorted(asset.face_ids)]
                for asset_id in asset_ids
                if (asset := self._stub.assets.get(asset_id)) is not None and asset.owned and asset.face_ids
            }


class _StubSuspectReads:
    def __init__(self, stub: StubImmich) -> None:
        self._stub = stub

    @contextmanager
    def open(self) -> Generator[SuspectSession]:
        if self._stub.reads_fail is not None:
            raise ReadFailedError(self._stub.reads_fail)
        yield _StubSuspectSession(self._stub)


class HeldSource:
    """A `FaceSource` whose face load waits for `release`, for at most five seconds.

    It waits before the load starts, or with `after_count` once the inner source has reported its count, which is
    when it sets `counted`.
    """

    def __init__(self, inner: FaceSource, release: threading.Event, *, after_count: bool = False) -> None:
        self.inner, self.release, self.after_count = inner, release, after_count
        self.counted = threading.Event()

    @contextmanager
    def holding(self) -> Generator[None]:
        """Hold a load that starts within the block until the block ends, even where an assertion fails in it."""
        self.release.clear()
        try:
            yield
        finally:
            self.release.set()

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        if not self.after_count:
            self.release.wait(5)
            return self.inner.load_faces(checkpoint, expect)

        def report(count: int) -> None:
            if expect is not None:
                expect(count)
            self.counted.set()
            self.release.wait(5)

        return self.inner.load_faces(checkpoint, report)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def load_assignments(self) -> AssignmentSnapshot:
        return self.inner.load_assignments()


class StepSource(HeldSource):
    """Holds the face load until released, and records which loads ran."""

    def __init__(self, inner: FaceSource, release: threading.Event, *, after_count: bool = False) -> None:
        super().__init__(inner, release, after_count=after_count)
        self.calls: list[str] = []

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        self.calls.append("faces")
        return super().load_faces(checkpoint, expect)

    def load_assignments(self) -> AssignmentSnapshot:
        self.calls.append("assignments")
        return super().load_assignments()


@dataclass
class StubAccount:
    """A user who signs in with an email and a password."""

    password: str
    name: str
    admin: bool = True
    user_id: str = STUB_USER_ID


@dataclass
class StubImmich:
    """In-memory Immich state behind an httpx transport."""

    version: tuple[int, int, int] = (4, 0, 0)
    keys: dict[str, KeyRecord] = field(default_factory=dict[str, KeyRecord])
    config: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_CONFIG))
    locked: set[str] = field(default_factory=set[str])
    queues: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    unreachable: bool = False
    report_permissions: bool = True
    # A key whose next config PUT also changes this dotted path, to model a concurrent edit or a bad write.
    drift_on_put: tuple[str, object] | None = None
    # Answer every PUT with this error, as a server-side validation failure would.
    refuse_put: str | None = None
    # Paths answered with HTTP 500.
    fail_routes: set[str] = field(default_factory=set[str])
    fail_status: int = 500
    # Apply a PUT, then drop the connection before answering, as a read timeout would.
    drop_put_answer: bool = False
    # Apply a PUT, then answer it with this 5xx, as a proxy timeout would.
    fail_put_answer: int | None = None
    # Apply a PUT only when this is true; with either of the two above it models a write that never landed.
    apply_puts: bool = True
    # Become unreachable once a PUT has been answered, so the verifying re-read fails.
    unreachable_after_put: bool = False
    # Seconds each PUT takes, so two writes can overlap.
    put_delay: float = 0.0
    # The people, faces, and photos behind the people, faces, merge, and image routes.
    library: Library | None = None
    # Person ids that answer a merge with error "unknown" and stay unmerged.
    merge_fail_ids: set[str] = field(default_factory=set[str])
    # Seconds each merge takes, so two calls can overlap.
    merge_delay: float = 0.0
    # Answer every merge with success and move nothing, as a server that lost the write would.
    merge_noop: bool = False
    # "missing" drops the target's entry from a merge answer and "failed" reports it as failed, with the merge applied.
    merge_anchor_result: str | None = None
    before: Callable[[httpx.Request], httpx.Response | None] | None = None
    """Called with each request before it is handled; an answer it returns replaces the stub's own."""
    after: Callable[[httpx.Request, httpx.Response], None] | None = None
    """Called with each request and the stub's answer to it."""
    person_fail_methods: set[str] = field(default_factory=set[str])
    """Methods (POST, PATCH, DELETE) whose person writes answer HTTP 400."""
    delete_noop_ids: set[str] = field(default_factory=set[str])
    """Person ids whose delete answers success and leaves the person and its faces as they are."""
    # Answer every face reassignment with success and move nothing.
    reassign_noop: bool = False
    # Face ids whose reassignment answers HTTP 400 and stays unassigned.
    reassign_fail_ids: set[str] = field(default_factory=set[str])
    # Called as hook(call_number, phase) around each merge request, with phase "before" or "after" and no lock held.
    merge_hook: Callable[[int, str], None] | None = None
    # One (start, end, ids) per merge request, with times from time.monotonic.
    merge_calls: list[tuple[float, float, list[str]]] = field(default_factory=list[tuple[float, float, list[str]]])
    # Asset ids whose image routes answer HTTP 500.
    image_fail_ids: set[str] = field(default_factory=set[str])
    # The assets behind the edit and asset job routes, by id.
    assets: dict[str, StubAsset] = field(default_factory=dict[str, StubAsset])
    # Each asset job request answered, as its body.
    asset_jobs: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    # Whether smart search is on, and the asset ids a smart search ranks, best first.
    smart_search_enabled: bool = True
    smart_results: list[str] = field(default_factory=list[str])
    embeddings: dict[str, NDArray[np.float32]] = field(default_factory=dict[str, NDArray[np.float32]])
    # Each owner-scoped database read, as its name and the ids it was given.
    read_calls: list[tuple[str, list[str]]] = field(default_factory=list[tuple[str, list[str]]])
    # The reason every database read fails with, as an unreachable database's would.
    reads_fail: str | None = None
    # Hold each edit write's thumbnail job, so the edited images keep their old drawing until `redraw`.
    hold_redraw: bool = False
    accounts: dict[str, StubAccount] = field(default_factory=dict[str, StubAccount])
    """The users who can sign in, by email."""
    password_login: bool = True
    """Whether Immich accepts a password at all."""
    issued_tokens: list[str] = field(default_factory=list[str])
    """The token of each session a sign-in opened."""
    open_sessions: set[str] = field(default_factory=set[str])
    session_users: dict[str, str] = field(default_factory=dict[str, str])
    """The user id each session token signed in."""
    lock: threading.Lock = field(default_factory=threading.Lock)
    requests: list[httpx.Request] = field(default_factory=list[httpx.Request])

    def face_source(self) -> FaceSource:
        """A face source over the library; its assignments follow every merge the stub has applied."""
        if self.library is None:
            raise ValueError("the stub has no library")
        return _LibrarySource(self, self.library)

    def redraw(self, asset_id: str) -> None:
        """Run the held thumbnail job of an asset, so its edited images show its current edits."""
        with self.lock:
            self.assets[asset_id].drawn = None

    def _wrote(self, asset: StubAsset) -> None:
        """Note an edit write about to change the asset's edits; the caller holds the lock."""
        if self.hold_redraw and asset.drawn is None:
            asset.drawn = copy.deepcopy(asset.edits)

    def suspect_reads(self) -> _StubSuspectReads:
        """The Orientation tab's owner-scoped database reads over `assets`."""
        return _StubSuspectReads(self)

    def clip_reads(self) -> FakeReads:
        """The stored embedding reads over `embeddings`."""
        return FakeReads(self.embeddings)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer a request, after `before` may answer it instead and before `after` sees the answer."""
        if self.before is not None:
            override = self.before(request)
            if override is not None:
                self.requests.append(request)
                return override
        response = self._handle(request)
        if self.after is not None:
            self.after(request, response)
        return response

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable:
            raise httpx.ConnectError("stub is unreachable", request=request)
        if request.url.path.startswith("/api/auth/"):
            return self._auth_route(request)
        if request.url.path.startswith("/api/api-keys") and "authorization" in request.headers:
            return self._key_route(request)
        record = self.keys.get(request.headers.get("x-api-key", ""))
        if record is None:
            return _error(401, "Invalid API key")
        route = (request.method, request.url.path)
        handlers = {
            ("GET", "/api/server/version"): lambda: _ok(
                dict(zip(("major", "minor", "patch"), self.version, strict=True))
            ),
            ("GET", "/api/users/me"): lambda: _ok({"id": STUB_USER_ID, "isAdmin": record.admin}),
            ("GET", "/api/api-keys/me"): lambda: self._key_info(record),
            ("GET", "/api/admin/config"): lambda: self._admin(record, "adminConfig.read", lambda: _ok(self.config)),
            ("GET", "/api/admin/config/defaults"): lambda: self._admin(
                record, "adminConfig.read", lambda: _ok(DEFAULT_CONFIG)
            ),
            ("PUT", "/api/admin/config"): lambda: self._admin(record, "adminConfig.update", lambda: self._put(request)),
            ("GET", "/api/users/me/preferences"): lambda: self._perm(
                record, "userPreference.read", lambda: _ok(record.preferences)
            ),
            ("PUT", "/api/users/me/preferences"): lambda: self._perm(
                record, "userPreference.update", lambda: self._put_preferences(record, request)
            ),
            ("GET", "/api/queues"): lambda: self._admin(record, "queue.read", lambda: _ok(self.queues)),
            ("GET", "/api/admin/config/fields"): lambda: self._admin(
                record, "adminConfig.read", lambda: _ok(self._fields())
            ),
        }
        if request.url.path in self.fail_routes:
            return _error(self.fail_status, "Internal server error")
        asset_response = self._asset_route(request, record)
        if asset_response is not None:
            return asset_response
        library_response = self._library_route(request, record)
        if library_response is not None:
            return library_response
        handler = handlers.get(route)
        if handler is None:
            return _error(404, f"Cannot {request.method} {request.url.path}")
        if request.method != "PUT":
            with self.lock:
                return handler()
        if self.refuse_put is not None:
            return _error(400, self.refuse_put)
        time.sleep(self.put_delay)
        with self.lock:
            response = handler() if self.apply_puts else _ok({})
            if self.unreachable_after_put:
                self.unreachable = True
        if self.drop_put_answer:
            raise httpx.ReadTimeout("stub dropped the answer", request=request)
        if self.fail_put_answer is not None:
            return _error(self.fail_put_answer, "Internal server error")
        return response

    def _auth_route(self, request: httpx.Request) -> httpx.Response:
        """Signing in and out, which take no API key."""
        if request.url.path in self.fail_routes:
            return _error(self.fail_status, "Internal server error")
        route = (request.method, request.url.path)
        with self.lock:
            if route == ("POST", "/api/auth/login"):
                if not self.password_login:
                    return _error(401, "Password login has been disabled")
                body = json.loads(request.content)
                if "@" not in body["email"] or not body["password"]:
                    return _error(400, "Validation failed")
                account = self.accounts.get(body["email"])
                if account is None or account.password != body["password"]:
                    return _error(401, "Incorrect email or password")
                token = f"session-token-{len(self.issued_tokens)}"
                self.issued_tokens.append(token)
                self.open_sessions.add(token)
                self.session_users[token] = account.user_id
                answer = {
                    "accessToken": token,
                    "userId": account.user_id,
                    "name": account.name,
                    "isAdmin": account.admin,
                }
                return httpx.Response(201, json=answer)
            if route == ("POST", "/api/auth/logout"):
                token = request.headers.get("authorization", "").removeprefix("Bearer ")
                if token not in self.open_sessions:
                    return _error(401, "Invalid user token")
                self.open_sessions.remove(token)
                return _ok({"successful": True})
        return _error(404, f"Cannot {request.method} {request.url.path}")

    def _key_route(self, request: httpx.Request) -> httpx.Response:
        """A signed-in user's own keys, which they list and set any permission on."""
        if request.url.path in self.fail_routes:
            return _error(self.fail_status, "Internal server error")
        with self.lock:
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            if token not in self.open_sessions:
                return _error(401, "Invalid user token")
            owned = {each.id: each for each in self.keys.values() if each.owner == self.session_users[token]}
            if (request.method, request.url.path) == ("GET", "/api/api-keys"):
                return _ok(
                    [{"id": each.id, "name": "stub", "permissions": each.permissions} for each in owned.values()]
                )
            if request.method == "PATCH":
                record = owned.get(request.url.path.removeprefix("/api/api-keys/"))
                if record is None:
                    return _error(400, "API Key not found")
                permissions = json.loads(request.content).get("permissions")
                if not isinstance(permissions, list) or not permissions:
                    return _error(400, "Validation failed")
                record.permissions = cast("list[str]", permissions)
                return _ok({"id": record.id, "name": "stub", "permissions": record.permissions})
        return _error(404, f"Cannot {request.method} {request.url.path}")

    def _asset_route(self, request: httpx.Request, record: KeyRecord) -> httpx.Response | None:
        """The edit, asset job, and smart search routes, or None for a request that is not one of them."""
        path, method = request.url.path, request.method
        if (method, path) == ("POST", "/api/assets/jobs"):
            return self._perm(record, "job.create", lambda: self._asset_job(request))
        if (method, path) == ("POST", "/api/search/smart"):
            return self._perm(record, "asset.read", lambda: self._smart_search(request))
        image_route = _ASSET_ROUTE.fullmatch(path)
        if method == "GET" and image_route:
            asset_id, route = image_route[1], image_route[2]
            pictured = self.assets.get(asset_id)
            if pictured is not None and pictured.picture is not None:
                permission = "asset.view" if route == "thumbnail" else "asset.download"
                return self._perm(record, permission, lambda: self._picture(pictured, asset_id, route, request))
        edits_route = _EDITS_ROUTE.fullmatch(path)
        if edits_route is None:
            return None
        asset_id = edits_route[1]
        if method == "GET":
            return self._perm(record, "asset.edit.get", lambda: self._get_edits(asset_id))
        if method == "PUT":
            return self._perm(record, "asset.edit.create", lambda: self._put_edits(asset_id, request))
        if method == "DELETE":
            return self._perm(record, "asset.edit.delete", lambda: self._delete_edits(asset_id))
        return None

    def _picture(self, asset: StubAsset, asset_id: str, route: str, request: httpx.Request) -> httpx.Response:
        """An asset's own picture at one size, with its rotate and mirror edits applied where asked."""
        assert asset.picture is not None
        size = request.url.params.get("size", "thumbnail")
        if route == "thumbnail" and size not in (*THUMBNAIL_EDGES, "fullsize"):
            return _error(400, "Validation failed")
        with self.lock:
            image = asset.picture.copy()
            edits = copy.deepcopy(asset.edits if asset.drawn is None else asset.drawn)
        edited = route == "thumbnail" and request.url.params.get("edited") == "true"
        if route == "thumbnail" and size == "fullsize" and not (edited and edits):
            return _fullsize_redirect(asset_id, edited)
        if edited:
            for edit in edits:
                if edit["action"] == "rotate":
                    image = image.rotate(-edit["parameters"]["angle"], expand=True)
                elif edit["action"] == "mirror":
                    vertical = edit["parameters"]["axis"] == "vertical"
                    image = image.transpose(
                        Image.Transpose.FLIP_TOP_BOTTOM if vertical else Image.Transpose.FLIP_LEFT_RIGHT
                    )
        if route == "thumbnail" and size != "fullsize":
            scale = THUMBNAIL_EDGES[size] / max(image.size)
            image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))))
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=80)
        return httpx.Response(200, content=out.getvalue(), headers={"content-type": IMAGE_TYPE})

    def _owned_asset(self, asset_id: str) -> StubAsset | None:
        asset = self.assets.get(asset_id)
        return asset if asset is not None and asset.owned else None

    def _get_edits(self, asset_id: str) -> httpx.Response:
        with self.lock:
            asset = self.assets.get(asset_id)
            # Immich checks read access here, which a partner or a shared album grants, and owner access on writes.
            if asset is None or not (asset.owned or asset.shared):
                return _error(400, "Not found or no asset.read access")
            return _ok({"assetId": asset_id, "edits": asset.edits})

    def _put_edits(self, asset_id: str, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        raw = cast("dict[str, Any]", body).get("edits") if isinstance(body, dict) else None
        if not isinstance(raw, list) or not raw or not all(_valid_edit(item) for item in cast("list[object]", raw)):
            return _error(400, "Validation failed")
        edits = cast("list[dict[str, Any]]", raw)
        # Two mirrors are allowed only on different axes, and every other action only once.
        keys = [
            f"mirror-{edit['parameters']['axis']}" if edit["action"] == "mirror" else edit["action"] for edit in edits
        ]
        if len(set(keys)) != len(keys):
            return _error(400, "Duplicate edit actions are not allowed")
        with self.lock:
            asset = self._owned_asset(asset_id)
            if asset is None:
                return _error(400, "Not found or no asset.edit.create access")
            if asset.refusal is not None:
                return _error(400, asset.refusal)
            if asset.size is None:
                return _error(400, "Asset dimensions are not available for editing")
            crop = next((edit for edit in edits if edit["action"] == "crop"), None)
            if crop is not None:
                if edits[0]["action"] != "crop":
                    return _error(400, "Crop action must be the first edit action")
                box = crop["parameters"]
                if box["x"] + box["width"] > asset.size[0] or box["y"] + box["height"] > asset.size[1]:
                    return _error(400, "Crop parameters are out of bounds")
            # Immich replaces the whole list in one transaction, so every stored edit gets a new id.
            # Immich's validation drops a parameter its action does not take.
            self._wrote(asset)
            asset.edits = [
                {
                    "id": str(uuid.uuid4()),
                    "action": edit["action"],
                    "parameters": {key: edit["parameters"][key] for key in _EDIT_PARAMETERS[edit["action"]]},
                }
                for edit in edits
            ]
            return _ok({"assetId": asset_id, "edits": asset.edits})

    def _delete_edits(self, asset_id: str) -> httpx.Response:
        with self.lock:
            asset = self._owned_asset(asset_id)
            if asset is None:
                return _error(400, "Not found or no asset.edit.delete access")
            self._wrote(asset)
            asset.edits = []
            return httpx.Response(204)

    def _asset_job(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not isinstance(body, dict):
            return _error(400, "Validation failed")
        job = cast("dict[str, Any]", body)
        ids, name = job.get("assetIds"), job.get("name")
        if not isinstance(ids, list) or not all(_is_uuid(item) for item in cast("list[object]", ids)):
            return _error(400, "Validation failed")
        if name not in ASSET_JOB_NAMES:
            return _error(400, "Validation failed")
        with self.lock:
            # Immich queues a job only once the key's owner owns every asset, which asset.update access means.
            if any(self._owned_asset(asset_id) is None for asset_id in cast("list[str]", ids)):
                return _error(400, "Not found or no asset.update access")
            self.asset_jobs.append({"assetIds": list(cast("list[str]", ids)), "name": name})
        return httpx.Response(204)

    def _smart_search(self, request: httpx.Request) -> httpx.Response:
        """A search over `smart_results`, of whose filter keys only `createdAt` is applied.

        It refuses a `createdAt` operator that Immich would drop unread, so a misspelled one fails a test.
        """
        body = json.loads(request.content)
        if not isinstance(body, dict):
            return _error(400, "Validation failed")
        search = cast("dict[str, Any]", body)
        size = search.get("size", 100)
        if not _is_int(size) or not 1 <= cast("int", size) <= 1000:
            return _error(400, "Validation failed")
        bounds = _created_at_bounds(search.get("filter", {}))
        if bounds is None:
            return _error(400, "Validation failed")
        if not self.smart_search_enabled:
            return _error(400, "Smart search is not enabled")
        ranked = self.smart_results
        if bounds:
            ranked = [
                asset_id
                for asset_id in ranked
                if (asset := self.assets.get(asset_id)) is not None
                and all(_DATE_OPERATORS[name](asset.created_at, when) for name, when in bounds.items())
            ]
        items = [{"id": asset_id, "type": "IMAGE"} for asset_id in ranked[: cast("int", size)]]
        assets: dict[str, Any] = {
            "total": len(items),
            "count": len(items),
            "items": items,
            "facets": [],
            "nextPage": None,
            "nextCursor": None,
        }
        albums: dict[str, Any] = {"total": 0, "count": 0, "items": [], "facets": []}
        return _ok({"albums": albums, "assets": assets})

    def _library_route(self, request: httpx.Request, record: KeyRecord) -> httpx.Response | None:
        """The routes over the library, or None for a request that is not one of them."""
        if self.library is None:
            return None
        path, method = request.url.path, request.method
        if (method, path) == ("POST", "/api/people/merge"):
            return self._perm(record, "person.merge", lambda: self._merge(request))
        if (method, path) == ("POST", "/api/people"):
            return self._perm(record, "person.create", lambda: self._create_person(request))
        person_route = _PERSON_ROUTE.fullmatch(path)
        if method == "PATCH" and person_route:
            return self._perm(record, "person.update", lambda: self._update_person(person_route[1], request))
        if method == "DELETE" and person_route:
            return self._perm(record, "person.delete", lambda: self._delete_person(person_route[1]))
        face_route = _FACE_ROUTE.fullmatch(path)
        if method == "PUT" and face_route:
            return self._perm(record, "face.update", lambda: self._reassign(face_route[1], request))
        asset_route = _ASSET_ROUTE.fullmatch(path)
        if method == "GET" and asset_route:
            permission = "asset.view" if asset_route[2] == "thumbnail" else "asset.download"
            return self._perm(record, permission, lambda: self._image(asset_route[1], asset_route[2], request))
        return None

    def _merge(self, request: httpx.Request) -> httpx.Response:
        assert self.library is not None
        started = time.monotonic()
        call = len(self.merge_calls) + 1
        if self.merge_hook is not None:
            self.merge_hook(call, "before")
        time.sleep(self.merge_delay)
        body = json.loads(request.content)
        ids = cast("dict[str, Any]", body).get("ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in cast("list[object]", ids)):
            return _error(400, "Validation failed")
        wanted = cast("list[str]", ids)
        response = self._merge_ids(wanted)
        self.merge_calls.append((started, time.monotonic(), wanted))
        if self.merge_hook is not None:
            self.merge_hook(call, "after")
        return response

    def _merge_ids(self, wanted: list[str]) -> httpx.Response:
        assert self.library is not None
        if len(wanted) < 2:
            return _error(400, "At least two people are required for merging")
        if len(set(wanted)) != len(wanted):
            return _error(400, "Cannot merge a person into themselves")
        with self.lock:
            library = self.library
            # Immich's access check drops an id it cannot place and reports it as no_permission.
            # The first id that passes becomes the target.
            # A missing target therefore merges the remaining people into the first source.
            # Immich's not_found outcome arises only for an id that passes the access check and then vanishes.
            # The stub does not model that case.
            results: dict[str, dict[str, Any]] = {
                person_id: {
                    "id": person_id,
                    "success": False,
                    "error": "no_permission",
                }
                for person_id in wanted
            }
            ordered = [person_id for person_id in wanted if person_id in library.people]
            if ordered:
                target_id = ordered[0]
                target = library.people[target_id]
                results[target_id] = {"id": target_id, "success": True}
                for source_id in ordered[1:]:
                    if self.merge_noop:
                        results[source_id] = {"id": source_id, "success": True}
                        continue
                    if source_id in self.merge_fail_ids:
                        results[source_id] = {"id": source_id, "success": False, "error": "unknown"}
                        continue
                    source = library.people[source_id]
                    for owner_of in (library.face_person, library.outside_store):
                        for face_id, person_id in owner_of.items():
                            if person_id == source_id:
                                owner_of[face_id] = target_id
                    # The target keeps its own name, and its feature face is never touched.
                    if not target.name and source.name:
                        target.name = source.name
                    if not target.birth_date and source.birth_date:
                        target.birth_date = source.birth_date
                    del library.people[source_id]
                    results[source_id] = {"id": source_id, "success": True}
            if self.merge_anchor_result == "missing":
                results.pop(wanted[0], None)
            elif self.merge_anchor_result == "failed":
                results[wanted[0]] = {"id": wanted[0], "success": False, "error": "unknown"}
            return _ok(list(results.values()))

    def _create_person(self, request: httpx.Request) -> httpx.Response:
        assert self.library is not None
        if "POST" in self.person_fail_methods:
            return _error(400, "Validation failed")
        body = json.loads(request.content)
        if not isinstance(body, dict):
            return _error(400, "Validation failed")
        fields = cast("dict[str, Any]", body)
        person_id = str(uuid.uuid4())
        with self.lock:
            self.library.people[person_id] = StubPerson(
                fields.get("name") or None,
                bool(fields.get("isHidden", False)),
                None,
                fields.get("birthDate"),
                bool(fields.get("isFavorite", False)),
                fields.get("color"),
                datetime.now(UTC),
            )
        return httpx.Response(201, json={"id": person_id, "name": fields.get("name") or "", "isHidden": False})

    def _update_person(self, person_id: str, request: httpx.Request) -> httpx.Response:
        assert self.library is not None
        if "PATCH" in self.person_fail_methods:
            return _error(400, "Validation failed")
        body = json.loads(request.content)
        if not isinstance(body, dict) or not body:
            return _error(400, "At least one field is required")
        fields = cast("dict[str, Any]", body)
        with self.lock:
            library = self.library
            person = library.people.get(person_id)
            if person is None:
                return _error(400, "Not found or no person.update access")
            asset_id = fields.get("featureFaceAssetId")
            if asset_id is not None:
                face_id = next(
                    (
                        face
                        for face, owner in library.face_person.items()
                        if owner == person_id and library.asset_of_face(face) == asset_id
                    ),
                    None,
                )
                if face_id is None:
                    return _error(400, "Invalid assetId for feature face or asset is offline")
                person.feature_face_id = face_id
            if "name" in fields:
                person.name = fields["name"] or None
            if "birthDate" in fields:
                person.birth_date = fields["birthDate"]
            if "isHidden" in fields:
                person.is_hidden = bool(fields["isHidden"])
            if "isFavorite" in fields:
                person.is_favorite = bool(fields["isFavorite"])
            if "color" in fields:
                person.color = fields["color"]
            return _ok({"id": person_id, "name": person.name or "", "isHidden": person.is_hidden})

    def _delete_person(self, person_id: str) -> httpx.Response:
        assert self.library is not None
        if "DELETE" in self.person_fail_methods:
            return _error(400, "Not found or no person.delete access")
        with self.lock:
            library = self.library
            if person_id not in library.people:
                return _error(400, "Not found or no person.delete access")
            if person_id not in self.delete_noop_ids:
                del library.people[person_id]
                for face_id, owner in list(library.face_person.items()):
                    if owner == person_id:
                        library.face_person[face_id] = None
                for face_id, owner in list(library.outside_store.items()):
                    if owner == person_id:
                        del library.outside_store[face_id]
        return httpx.Response(204)

    def _reassign(self, person_id: str, request: httpx.Request) -> httpx.Response:
        assert self.library is not None
        body = json.loads(request.content)
        face_id = cast("dict[str, Any]", body).get("id") if isinstance(body, dict) else None
        if not isinstance(face_id, str):
            return _error(400, "Validation failed")
        if face_id in self.reassign_fail_ids:
            return _error(400, "Not found or no person.create access")
        if self.reassign_noop:
            return _ok({"id": person_id, "name": "", "isHidden": False, "thumbnailPath": ""})
        with self.lock:
            library = self.library
            person = library.people.get(person_id)
            if person is None:
                return _error(400, "Not found or no person.update access")
            if face_id not in library.face_person:
                return _error(400, "Not found or no person.create access")
            old_id = library.face_person[face_id]
            library.face_person[face_id] = person_id
            # Immich's reassignFacesById gives a person without a feature face the face that moved to it.
            # It gives the person that lost its feature face another of its own, or none.
            if person.feature_face_id is None:
                person.feature_face_id = face_id
            old = library.people.get(old_id) if old_id is not None else None
            if old is not None and old_id != person_id and old.feature_face_id == face_id:
                old.feature_face_id = next(
                    (other for other, owner in library.face_person.items() if owner == old_id), None
                )
            return _ok({"id": person_id, "name": person.name or "", "isHidden": person.is_hidden, "thumbnailPath": ""})

    def _image(self, asset_id: str, route: str, request: httpx.Request) -> httpx.Response:
        assert self.library is not None
        size = request.url.params.get("size", "thumbnail")
        if route == "thumbnail" and size not in (*THUMBNAIL_EDGES, "fullsize"):
            return _error(400, "Validation failed")
        with self.lock:
            dimensions = self.library.asset_sizes.get(asset_id)
            row = self.library.asset_rows.get(asset_id)
            edit = self.library.asset_edits.get(asset_id)
        if dimensions is None or row is None:
            return _error(400, "Not found or no asset.view access")
        if asset_id in self.image_fail_ids:
            return _error(500, "Internal server error")
        edited = request.url.params.get("edited") == "true"
        if route == "thumbnail" and size == "fullsize" and not (edited and edit is not None):
            return _fullsize_redirect(asset_id, edited)
        width, height = dimensions
        if route == "thumbnail" and size != "fullsize":
            scale = THUMBNAIL_EDGES[size] / max(width, height)
            width, height = max(1, round(width * scale)), max(1, round(height * scale))
        image = render_asset(self.library.corpus, row, width, height)
        if edit is not None and edited:
            image = edited_render(image, edit)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=80)
        return httpx.Response(200, content=out.getvalue(), headers={"content-type": IMAGE_TYPE})

    def _key_info(self, record: KeyRecord) -> httpx.Response:
        if not self.report_permissions:
            return _ok({"id": record.id, "name": "stub"})
        return _ok({"id": record.id, "name": "stub", "permissions": record.permissions})

    @staticmethod
    def _perm(record: KeyRecord, permission: str, then: Any) -> httpx.Response:
        if "all" not in record.permissions and permission not in record.permissions:
            return _error(403, f"Missing required permission: {permission}")
        return cast("httpx.Response", then())

    def _admin(self, record: KeyRecord, permission: str, then: Any) -> httpx.Response:
        if not record.admin:
            return _error(403, "Forbidden")
        return self._perm(record, permission, then)

    def _fields(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for key, value in _flatten(self.config).items():
            default = _flatten(DEFAULT_CONFIG).get(key)
            sources: list[dict[str, Any]] = [{"source": "default", "value": default}]
            if value != default:
                sources.append({"source": "database", "value": value})
            if key in self.locked:
                sources.append({"source": "file", "value": value})
            rows.append(
                {
                    "key": key,
                    "envName": "IMMICH_CONFIG_" + key.replace(".", "_").upper(),
                    "value": value,
                    "sources": sources,
                    "isEditable": key not in self.locked,
                }
            )
        return rows

    def _put(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not isinstance(body, dict) or set(_flatten(cast("dict[str, Any]", body))) != set(_flatten(self.config)):
            return _error(400, "Validation failed")
        incoming = _flatten(cast("dict[str, Any]", body))
        current = _flatten(self.config)
        changed_locked = sorted(key for key in self.locked if incoming.get(key) != current.get(key))
        if changed_locked:
            message = "Cannot update properties set by the config file or an environment variable: "
            return _error(400, message + ", ".join(changed_locked))
        self.config = cast("dict[str, Any]", body)
        if self.drift_on_put is not None:
            path, value = self.drift_on_put
            _set(self.config, path, value)
        return _ok(self.config)

    def _put_preferences(self, record: KeyRecord, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not isinstance(body, dict):
            return _error(400, "Validation failed")
        for key, value in _flatten(cast("dict[str, Any]", body)).items():
            _set(record.preferences, key, value)
        return _ok(record.preferences)


def _fullsize_redirect(asset_id: str, edited: bool) -> httpx.Response:
    """Where Immich sends a `fullsize` request it has no file for: with `edited`, never to the original."""
    target = "thumbnail?size=preview&edited=true" if edited else "original"
    return httpx.Response(302, headers={"location": f"/api/assets/{asset_id}/{target}"})


def edited_render(image: Image.Image, edit: AssetEdit) -> Image.Image:
    """The picture Immich's edited preview shows: the crop scaled to the image, then the rotate and mirror steps."""
    original_width, original_height = original_size(edit)
    if edit.crop is not None and original_width > 0 and original_height > 0:
        scale_x, scale_y = image.width / original_width, image.height / original_height
        crop = edit.crop
        image = image.crop(
            (
                round(crop.x * scale_x),
                round(crop.y * scale_y),
                round((crop.x + crop.width) * scale_x),
                round((crop.y + crop.height) * scale_y),
            )
        )
    transpose = orientation_transpose(edit)
    return image if transpose is None else image.transpose(transpose)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_uuid(value: object) -> bool:
    try:
        uuid.UUID(cast("str", value))
    except ValueError, AttributeError, TypeError:
        return False
    return True


def _created_at_bounds(search_filter: object) -> dict[str, datetime] | None:
    """The `createdAt` operators of a smart search filter, or None for a filter the stub refuses.

    The filter keys and operators are those of Immich 4.0's SearchFilter and DateFilter.
    """
    if not isinstance(search_filter, dict):
        return None
    fields = cast("dict[str, object]", search_filter)
    if not fields.keys() <= _SEARCH_FILTER_KEYS:
        return None
    if "createdAt" not in fields:
        return {}
    operators = fields["createdAt"]
    if not isinstance(operators, dict) or not operators:
        return None
    bounds: dict[str, datetime] = {}
    for name, value in cast("dict[str, object]", operators).items():
        if name not in _DATE_OPERATORS or not isinstance(value, str):
            return None
        try:
            when = datetime.fromisoformat(value)
        except ValueError:
            return None
        if when.tzinfo is None:
            return None
        bounds[name] = when
    return bounds


def _valid_edit(item: object) -> bool:
    """Whether one edit of a PUT body names a known action with exactly that action's valid parameters."""
    if not isinstance(item, dict):
        return False
    edit = cast("dict[str, Any]", item)
    action, parameters = edit.get("action"), edit.get("parameters")
    checks = _EDIT_PARAMETERS.get(action) if isinstance(action, str) else None
    if checks is None or not isinstance(parameters, dict):
        return False
    values = cast("dict[str, object]", parameters)
    return all(key in values and check(values[key]) for key, check in checks.items())


def _set(document: dict[str, Any], dotted: str, value: object) -> None:
    node = document
    parts = dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def _flatten(document: dict[str, Any], prefix: str = "") -> dict[str, object]:
    flat: dict[str, object] = {}
    for key, value in document.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value:
            flat.update(_flatten(cast("dict[str, Any]", value), dotted))
        else:
            flat[dotted] = value
    return flat


def _ok(body: object) -> httpx.Response:
    return httpx.Response(200, json=copy.deepcopy(body))


def _error(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"message": message, "statusCode": status})


def queue_row(name: str, active: int = 0, waiting: int = 0, held: int = 0, paused: bool = False) -> dict[str, Any]:
    """One queue row shaped as GET /api/queues returns it. `held` counts the jobs a pause holds."""
    stats = {"active": active, "completed": 0, "failed": 0, "delayed": 0, "waiting": waiting, "paused": held}
    return {"name": name, "isPaused": paused, "statistics": stats}


def face_queues(detection_active: int = 0, recognition_waiting: int = 0) -> list[dict[str, Any]]:
    """Queue rows shaped as GET /api/queues returns them."""
    return [
        queue_row("thumbnailGeneration"),
        queue_row("faceDetection", active=detection_active),
        queue_row("facialRecognition", waiting=recognition_waiting),
    ]
