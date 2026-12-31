"""Serve the stub Immich and the app wired to it over real HTTP, for browser tests and manual review.

    uv run python tests/stub_server.py --corpus small --stub-port 2283 --app-port 8080

The stub holds a synthetic library, and the app reads its faces from that library.
A merge made through the stub therefore shows in the next search.
It also holds a few synthetic photos for the Orientation tab, some already queued and some for its sources to find.
For the Duplicates page it holds pairs of synthetic photos with chosen CLIP embeddings.
Stop it with SIGINT or SIGTERM. Both shut the servers down, then end the process by that signal.
"""

import argparse
import json
import re
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import synthetic
import uvicorn
from numpy.typing import NDArray
from PIL import Image, ImageEnhance
from stub_immich import KeyRecord, Library, StubAccount, StubAsset, StubImmich, queue_row
from support import user_state
from synthetic_images import render_scene, textured_scene

from immich_merge import state
from immich_merge.api import Dependencies, create_app
from immich_merge.config import Environment, Settings, SettingsStore
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.interrupt import run_interruptible
from immich_merge.pipeline import PIPELINE_QUEUES
from immich_merge.workbench import Workbench

MAIN_KEY = "stub-main-key"
ADMIN_KEY = "stub-admin-key"
OWNER_EMAIL = "owner@example.invalid"
OWNER_PASSWORD = "constructed-owner-password"
MAIN_PERMISSIONS = [
    "user.read",
    "person.read",
    "person.merge",
    "face.read",
    "face.update",
    "person.create",
    "person.update",
    "person.delete",
    "asset.read",
    "asset.view",
    "asset.download",
    "asset.edit.get",
    "asset.edit.create",
    "asset.edit.delete",
    "userPreference.read",
    "userPreference.update",
]
ADMIN_PERMISSIONS = ["adminConfig.read", "adminConfig.update", "queue.read"]
HOP_BY_HOP = {"transfer-encoding", "connection", "content-length", "keep-alive"}
EDITS_PATH = re.compile(r"/api/assets/[^/?]+/edits")
HOST = "127.0.0.1"
# Seconds the app gets to bind its port before the run is abandoned.
START_TIMEOUT = 10.0
# The distance cap of the app out of the box, which the seeded candidate list is computed at.
DEFAULT_CAP = Settings().default_distance_cap


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stub_server.py", description="Serve the stub Immich and the app wired to it over real HTTP."
    )
    parser.add_argument("--host", default=HOST, help="address both servers bind (default 127.0.0.1)")
    parser.add_argument("--stub-port", type=int, default=2283, help="port of the stub Immich (default 2283)")
    parser.add_argument("--app-port", type=int, default=8080, help="port of the app (default 8080)")
    parser.add_argument("--corpus", choices=("small", "large"), default="small", help="synthetic corpus size")
    parser.add_argument("--seed", type=int, default=0, help="corpus seed (default 0)")
    parser.add_argument(
        "--merge-delay",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help=(
            "seconds each stub merge call, edit write, and person create takes, so a merge, apply, or undo run "
            "shows progress for a while (default 0)"
        ),
    )
    parser.add_argument(
        "--merge-fail-positions",
        type=_positions,
        default=[],
        metavar="N,N",
        help=(
            "comma-separated 1-based positions in the candidate list whose people the stub fails to merge. "
            "The list is the one /api/candidates answers at the default cap for the anchor that is first in "
            "/api/people, people only (faces skipped), in the order the engine returns them. "
            "The ids are printed at startup."
        ),
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="start with dry_run false in the app's settings, so a merge reaches the stub (default: dry run)",
    )
    parser.add_argument("--static-dir", type=Path, default=Path("frontend/dist"), help="built frontend to serve")
    return parser


def _positions(text: str) -> list[int]:
    """Parse a comma-separated list of positive integers."""
    try:
        positions = [int(part) for part in text.split(",")]
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"{text!r} is not a comma-separated list of integers") from error
    if not positions or any(position < 1 for position in positions):
        raise argparse.ArgumentTypeError("positions start at 1")
    return positions


def seed_merge_failures(
    stub: StubImmich, workbench: Workbench, positions: Sequence[int], cap: float
) -> tuple[str, list[str]]:
    """Fail the merge of the people at 1-based positions of the first listed person's candidates.

    The workbench must be loaded. Returns the anchor id and the ids that were seeded.
    """
    first = workbench.people(limit=1).people
    if not first:
        raise ValueError("the library has no people")
    anchor = first[0].id
    people = [
        candidate.id for candidate in workbench.search(anchor, cap).result.candidates if candidate.kind == "person"
    ]
    if max(positions) > len(people):
        raise ValueError(
            f"the first anchor has {len(people)} candidate people, so position {max(positions)} is out of range"
        )
    seeded = [people[position - 1] for position in positions]
    stub.merge_fail_ids.update(seeded)
    return anchor, seeded


def orientation_asset(n: int) -> str:
    """The id of the nth synthetic Orientation tab photo."""
    return f"0e1e0000-0000-4000-8000-{n:012d}"


@dataclass(frozen=True)
class OrientationPhoto:
    """One synthetic photo, stored turned counterclockwise by `stored_ccw` so that a clockwise turn of it fixes it."""

    n: int
    stored_ccw: int
    faces: int = 0
    edits: tuple[dict[str, Any], ...] = ()
    duplicate_id: str | None = None
    kind: str = "IMAGE"
    # The row the queue holds at startup, as its source, proposed turn, confidence, and pair.
    # None is not queued.
    queued: tuple[str, int | None, float | None, int | None] | None = None
    dismissed: bool = False
    # A landed fix of `edits`, journaled as an apply would journal it.
    fixed: bool = False
    # Faces Immich detected after the fix, which the fix's journal does not hold.
    edited_faces: int = 0


ORIENTATION_PHOTOS = (
    OrientationPhoto(1, 90, faces=2, queued=("rotation", 90, 0.93, None)),
    OrientationPhoto(2, 180, queued=("rotation", 180, 0.71, None)),
    OrientationPhoto(
        3,
        270,
        faces=1,
        edits=({"action": "crop", "parameters": {"x": 10, "y": 10, "width": 280, "height": 380}},),
        queued=("import", 270, None, None),
    ),
    OrientationPhoto(4, 90, queued=("search", None, None, None)),
    OrientationPhoto(5, 0, faces=3, queued=("search", None, None, None)),
    OrientationPhoto(
        6,
        270,
        faces=1,
        edits=({"action": "mirror", "parameters": {"axis": "horizontal"}},),
        queued=("flag", None, None, None),
    ),
    OrientationPhoto(7, 90, queued=("import", 90, 0.52, None), dismissed=True),
    OrientationPhoto(
        8,
        90,
        faces=1,
        edits=({"action": "rotate", "parameters": {"angle": 90}},),
        queued=("duplicates", None, None, 9),
        fixed=True,
    ),
    OrientationPhoto(9, 0, faces=1, queued=("duplicates", None, None, 8)),
    # A fix with a face Immich detected after it.
    OrientationPhoto(
        16,
        90,
        edits=({"action": "rotate", "parameters": {"angle": 90}},),
        queued=("flag", None, None, None),
        fixed=True,
        edited_faces=1,
    ),
    # A duplicate pair with swapped sizes for the scan, the second copy stored sideways.
    OrientationPhoto(10, 0, duplicate_id="dup-a"),
    OrientationPhoto(11, 90, duplicate_id="dup-a"),
    # Photos only the smart search or an import finds, and a video the search ranks but the tab cannot turn.
    OrientationPhoto(12, 270),
    OrientationPhoto(13, 180, faces=1),
    OrientationPhoto(14, 90),
    OrientationPhoto(15, 0, kind="VIDEO"),
)
# The ids the stub's smart search ranks, best first.
# One of them is already queued.
ORIENTATION_SMART_RESULTS = (12, 13, 15, 4)


def orientation_edit(n: int, index: int) -> str:
    """The id of an edit seeded on the nth synthetic Orientation tab photo."""
    return f"0d1e0000-0000-4000-8000-{n:06d}{index:06d}"


def orientation_face(n: int, index: int) -> str:
    """The id of a face detected on the nth synthetic Orientation tab photo."""
    return f"0f1e0000-0000-4000-8000-{n:06d}{index:06d}"


def seed_orientation(stub: StubImmich, config_dir: Path) -> None:
    """Add the Orientation tab's synthetic photos to the stub, and queue the ones that start queued in `state.db`."""
    for photo in ORIENTATION_PHOTOS:
        upright = render_scene(photo.n, 400, 300)
        picture = upright.rotate(photo.stored_ccw, expand=True, resample=Image.Resampling.NEAREST)
        stub.assets[orientation_asset(photo.n)] = StubAsset(
            # Immich stores each edit with an id, which its edits route answers.
            edits=[{"id": orientation_edit(photo.n, index), **edit} for index, edit in enumerate(photo.edits)],
            size=picture.size,
            kind=photo.kind,
            duplicate_id=photo.duplicate_id,
            faces=photo.faces,
            face_ids={orientation_face(photo.n, index) for index in range(photo.edited_faces)},
            picture=picture,
        )
    stub.smart_results = [orientation_asset(n) for n in ORIENTATION_SMART_RESULTS]
    proposals: list[state.Proposal] = []
    for photo in ORIENTATION_PHOTOS:
        if photo.queued is not None:
            source, turn, confidence, pair = photo.queued
            partner = None if pair is None else orientation_asset(pair)
            against = edits_fingerprint(photo.edits) if source == "rotation" else None
            proposals.append(state.Proposal(orientation_asset(photo.n), source, partner, turn, confidence, against))
    state.add_suspects(user_state(config_dir), proposals, set(), state.change_mark(user_state(config_dir)))
    dismissed = [orientation_asset(photo.n) for photo in ORIENTATION_PHOTOS if photo.dismissed]
    state.set_suspect_status(
        user_state(config_dir), dismissed, "dismissed", set(), {}, state.change_mark(user_state(config_dir))
    )
    with closing(state.open_state(config_dir)) as conn:
        for photo in ORIENTATION_PHOTOS:
            if photo.fixed:
                conn.execute(
                    "INSERT INTO asset_edit_changes (created_at, asset_id, mode, before_json, after_json, outcome) "
                    "VALUES (?, ?, 'live', '[]', ?, 'verified')",
                    (state.now(), orientation_asset(photo.n), json.dumps(list(photo.edits))),
                )
        conn.commit()


def duplicate_asset(n: int) -> str:
    """The id of the nth synthetic Duplicates page photo."""
    return f"0dd00000-0000-4000-8000-{n:012d}"


DUPLICATE_COSINES = (0.99, 0.97, 0.94, 0.88)
"""Each pair's CLIP cosine, one in each band of the search, so the search proposes all of them."""


def duplicate_pictures() -> list[tuple[Image.Image, Image.Image]]:
    """The pairs, in the order of `DUPLICATE_COSINES`.

    They are a smaller copy, a crop, which only the alignment engine calls a copy, two different photos, and a
    regraded copy.
    """
    copied, cropped, graded = (textured_scene(seed, 640, 480) for seed in (101, 102, 105))
    return [
        (copied, copied.resize((320, 240), Image.Resampling.LANCZOS)),
        (cropped, cropped.crop((64, 48, 576, 432))),
        (textured_scene(103, 640, 480), textured_scene(104, 640, 480)),
        (graded, ImageEnhance.Color(ImageEnhance.Brightness(graded).enhance(1.15)).enhance(0.5)),
    ]


def seed_duplicates(stub: StubImmich) -> None:
    """Add the Duplicates page's photos, none in a duplicate group of Immich's, with an embedding each.

    Only the duplicate search reads the embeddings, so the Orientation tab's scans are as they were.
    Each pair's two vectors sit in their own two dimensions, so no other pair is a neighbor of them.
    """
    dimension = 2 * len(DUPLICATE_COSINES)
    for index, (cosine, pictures) in enumerate(zip(DUPLICATE_COSINES, duplicate_pictures(), strict=True)):
        first: NDArray[np.float32] = np.zeros(dimension, dtype=np.float32)
        first[2 * index] = 1.0
        second = first * cosine
        second[2 * index + 1] = np.sqrt(1 - cosine**2)
        for n, picture, vector in zip((2 * index + 1, 2 * index + 2), pictures, (first, second), strict=True):
            stub.assets[duplicate_asset(n)] = StubAsset(size=picture.size, picture=picture)
            stub.embeddings[duplicate_asset(n)] = vector


def make_handler(stub: StubImmich) -> type[BaseHTTPRequestHandler]:
    """A request handler that adapts each HTTP request to an httpx request for the stub."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            # An edit write takes the merge delay too, so an Orientation tab run is still running when a test looks.
            if self.command in ("PUT", "DELETE") and EDITS_PATH.fullmatch(self.path.split("?")[0]):
                time.sleep(stub.merge_delay)
            if (self.command, self.path) == ("POST", "/api/people"):
                time.sleep(stub.merge_delay)
            request = httpx.Request(
                self.command,
                f"http://{self.headers.get('Host') or HOST}{self.path}",
                headers=list(self.headers.items()),
                content=body,
            )
            try:
                response = stub.handle(request)
            except httpx.HTTPError:
                # An unreachable stub answers by dropping the connection, as a dead server would.
                self.close_connection = True
                return
            self.send_response(response.status_code)
            for name, value in response.headers.items():
                if name.lower() not in HOP_BY_HOP:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler


def build_stub(corpus_name: str, seed: int) -> StubImmich:
    corpus = synthetic.large(seed) if corpus_name == "large" else synthetic.small(seed)
    stub = StubImmich(version=(4, 0, 0), library=Library.from_corpus(corpus))
    stub.keys[MAIN_KEY] = KeyRecord(MAIN_PERMISSIONS, admin=False)
    stub.keys[ADMIN_KEY] = KeyRecord(ADMIN_PERMISSIONS)
    stub.accounts[OWNER_EMAIL] = StubAccount(OWNER_PASSWORD, "Constructed Owner")
    stub.queues = [queue_row(name) for name in PIPELINE_QUEUES]
    return stub


def main(argv: Sequence[str] | None = None) -> int:
    """Run both servers until a signal arrives; interrupt.run_interruptible makes it raise KeyboardInterrupt."""
    args = build_parser().parse_args(argv)
    stub = build_stub(args.corpus, args.seed)
    assert stub.library is not None
    stub.merge_delay = args.merge_delay
    faces = stub.library.corpus.faces
    workbench = Workbench(stub.face_source())
    if args.merge_fail_positions:
        workbench.load()
        try:
            anchor, seeded = seed_merge_failures(stub, workbench, args.merge_fail_positions, DEFAULT_CAP)
        except ValueError as error:
            print(f"stub_server: --merge-fail-positions: {error}", file=sys.stderr)
            return 1
        print(f"merge failures seeded for anchor {anchor}: {', '.join(seeded)}", flush=True)
    try:
        stub_http = ThreadingHTTPServer((args.host, args.stub_port), make_handler(stub))
    except OSError as error:
        print(f"stub_server: cannot bind the stub Immich to {args.host}:{args.stub_port}: {error}", file=sys.stderr)
        return 1
    stub_http.daemon_threads = True
    # The app reaches the stub on a loopback address even when both servers listen on every interface.
    stub_url = f"http://{HOST}:{stub_http.server_address[1]}"
    with tempfile.TemporaryDirectory(prefix="stub-server-") as scratch:
        env = Environment(
            immich_url=stub_url,
            immich_external_url=stub_url,
            api_key=MAIN_KEY,
            admin_api_key=ADMIN_KEY,
            database_url=None,
            config_dir=Path(scratch) / "config",
            cache_dir=Path(scratch) / "cache",
            port=args.app_port,
            static_dir=args.static_dir,
            scan_interval_hours=0,
        )
        seed_orientation(stub, env.config_dir)
        seed_duplicates(stub)
        counts = {"faces": len(faces.face_ids), "people": len(stub.library.people)}
        settings = SettingsStore(env.config_dir)
        if args.live:
            settings.update({"dry_run": False})
        deps = Dependencies(
            env=env,
            settings=settings,
            database_check=lambda _url: DatabaseStatus(
                reachable=True, schema_ok=True, counts=counts, smart_search="granted"
            ),
            workbench=workbench,
            orientation_reads=stub.suspect_reads(),
            duplicate_reads=stub.clip_reads(),
        )
        server = uvicorn.Server(
            uvicorn.Config(create_app(deps), host=args.host, port=args.app_port, log_level="warning")
        )
        threads = [
            threading.Thread(target=stub_http.serve_forever, name="stub-http", daemon=True),
            threading.Thread(target=server.run, name="app", daemon=True),
        ]
        started: list[threading.Thread] = []
        try:
            workbench.start()
            for thread in threads:
                thread.start()
                started.append(thread)
            deadline = time.monotonic() + START_TIMEOUT
            while not server.started and threads[1].is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not server.started:
                print(
                    f"stub_server: the app did not start on {args.host}:{args.app_port}, is the port in use?",
                    file=sys.stderr,
                )
                return 1
            print(f"stub Immich: http://{args.host}:{stub_http.server_address[1]}", flush=True)
            print(f"app: http://{args.host}:{args.app_port}", flush=True)
            while True:
                time.sleep(1)
        finally:
            server.should_exit = True
            if threads[0] in started:
                stub_http.shutdown()
            for thread in started:
                thread.join(timeout=10)
            stub_http.server_close()


if __name__ == "__main__":
    sys.exit(run_interruptible(main, "stub_server"))
