"""The CLIP scan on synthetic previews, with a stub machine-learning client and a stub database read."""

import hashlib
import io
import json
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest
from fake_reads import FakeReads
from numpy.typing import NDArray
from PIL import Image
from stub_immich import StubAsset, StubImmich
from support import assert_timed, user_state

from immich_merge import clip_scan, orientation, postgres_source, state
from immich_merge.clip_detector import turned_pngs
from immich_merge.clip_scan import STAGE1_THRESHOLD, ClipEnvironment, ClipScan, ScanHandle
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import (
    ImageBytes,
    ImmichClient,
    ImmichError,
    MachineLearningAssetError,
    MachineLearningServiceError,
)
from immich_merge.immich_schema import SMART_SEARCH_MISSING, SMART_SEARCH_NOT_GRANTED
from immich_merge.media import CLOCKWISE
from immich_merge.orientation import Orientation, SuspectError
from immich_merge.orientation_schedule import TickContext, clip_step
from immich_merge.postgres_source import EmbeddingChunk, OwnerLookupError
from immich_merge.state import Proposal

DIMENSION = 64
SEED = 7
COUNT = 120
CONFIG: dict[str, Any] = {
    "machineLearning": {
        "enabled": True,
        "urls": ["http://ml.example.invalid:3003"],
        "clip": {"enabled": True, "modelName": "ViT-Test__synthetic"},
    }
}


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def photo(seed: int) -> Image.Image:
    """An upright picture, bright at the top and dark at the bottom with noise, so a turn is plain to a linear model."""
    rng = np.random.default_rng(seed)
    grid = np.linspace(1.0, 0.0, 8)[:, None] + rng.normal(scale=0.12, size=(8, 8))
    pixels = (np.clip(grid, 0.0, 1.0) * 255).astype(np.uint8)
    return Image.fromarray(pixels, mode="L").convert("RGB").resize((32, 32), Image.Resampling.NEAREST)


def png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def embedding_of(image_bytes: bytes) -> NDArray[np.float32]:
    """A stand-in for the service: the picture reduced to 8 by 8 gray values, centered, so a turn moves it."""
    gray = Image.open(io.BytesIO(image_bytes)).convert("L").resize((8, 8), Image.Resampling.BOX)
    return (np.asarray(gray, dtype=np.float32).reshape(-1) / 255.0 - 0.5).astype(np.float32)


class FakeImages:
    """The Immich image route: each asset's preview bytes, with a failure or a hold to set per asset."""

    def __init__(self, previews: dict[str, bytes]) -> None:
        self.previews = previews
        self.failures: dict[str, Exception] = {}
        self.fetched: list[str] = []
        self.closed = 0
        self.on_fetch: Callable[[str], None] = lambda _asset: None

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        assert (size, edited) == ("preview", True)
        self.fetched.append(asset_id)
        self.on_fetch(asset_id)
        if asset_id in self.failures:
            raise self.failures[asset_id]
        return ImageBytes(self.previews[asset_id], "image/png")

    def close(self) -> None:
        self.closed += 1


class FakeMachineLearning:
    """The service: `embed` turns the image into an embedding, and `hook` runs before each call."""

    def __init__(self, embed: Callable[[bytes], NDArray[np.float32]] = embedding_of) -> None:
        self.embed: Callable[[bytes], NDArray[np.float32]] = embed
        self.calls = 0
        self.hook: Callable[[int], None] = lambda _call: None
        self.refused: set[bytes] = set()

    def encode(self, image_bytes: bytes, model_name: str) -> NDArray[np.float32]:
        assert model_name == "ViT-Test__synthetic"
        self.calls += 1
        self.hook(self.calls)
        if image_bytes in self.refused:
            raise MachineLearningAssetError("refused")
        return self.embed(image_bytes)

    def close(self) -> None:
        return None


class Library:
    """A synthetic library: upright photos, and some whose preview was turned, with every part of a scan stubbed."""

    def __init__(self, tmp_path: Path, turned: dict[int, int] | None = None, count: int = COUNT) -> None:
        self.config_dir = tmp_path
        self.turned = turned or {}
        self.ids = [asset_id(n) for n in range(1, count + 1)]
        previews: dict[str, bytes] = {}
        for n, identifier in enumerate(self.ids, start=1):
            image = photo(n)
            degrees = self.turned.get(n, 0)
            if degrees:
                image = image.transpose(CLOCKWISE[degrees])
            previews[identifier] = png(image)
        self.images = FakeImages(previews)
        self.ml = FakeMachineLearning()
        self.reads = FakeReads({identifier: embedding_of(previews[identifier]) for identifier in self.ids})
        self.scoring_began_at: list[int] = []
        self.reads.on_stream = lambda: self.scoring_began_at.append(len(self.images.fetched))
        self.stub = StubImmich(assets={identifier: StubAsset() for identifier in self.ids})
        self.config: dict[str, Any] | None = CONFIG
        self.config_error: ImmichError | None = None
        self.version_error: ImmichError | None = None
        self.opened = 0
        self.connected: list[Sequence[str]] = []
        self.queue = Orientation(user_state(tmp_path), self.stub.suspect_reads(), self.stub_client)
        self.scan = ClipScan(user_state(tmp_path), self.queue, self.environment(), "not configured", lambda: SEED)

    def stub_client(self) -> ImmichClient:
        return ImmichClient("http://immich.example.invalid", "key", transport=self.stub.transport())

    def environment(self) -> ClipEnvironment:
        def admin_config() -> dict[str, Any] | None:
            if self.config_error is not None:
                raise self.config_error
            return self.config

        def version() -> str:
            if self.version_error is not None:
                raise self.version_error
            return "4.0.0"

        def client() -> FakeImages:
            self.opened += 1
            return self.images

        def connect(urls: Sequence[str]) -> FakeMachineLearning:
            self.connected.append(urls)
            return self.ml

        return ClipEnvironment(self.reads, admin_config, connect, client, version)

    def rebuild(self) -> None:
        self.scan = ClipScan(user_state(self.config_dir), self.queue, self.environment(), "", lambda: SEED)

    def run(self) -> dict[str, Any]:
        self.scan.start()
        self.scan.join(60)
        assert not self.scan.running
        return self.scan.document()

    def trained_on(self) -> list[str]:
        """The assets fetched after the model check and before scoring began, which are training's."""
        return self.images.fetched[clip_scan.MODEL_CHECK_SAMPLE : self.scoring_began_at[0]]

    def confirmed(self) -> list[str]:
        """The assets fetched once scoring had begun, which are stage 2's."""
        return self.images.fetched[self.scoring_began_at[0] :]

    def rows(self) -> dict[str, tuple[str, int | None, float | None]]:
        return {
            row.asset_id: (row.source, row.proposed_turn, row.confidence)
            for row in state.suspects(user_state(self.config_dir))
        }

    def checks(self) -> dict[str, tuple[int, float | None]]:
        with closing(state.open_state(self.config_dir)) as conn:
            found = conn.execute("SELECT asset_id, best_turn, confidence FROM clip_checks").fetchall()
        return {str(row[0]): (int(row[1]), row[2]) for row in found}

    def opinions(self) -> dict[str, state.Opinion]:
        found = state.turn_opinions(user_state(self.config_dir), self.ids)
        return {asset: held[0] for asset, held in found.items()}

    def turn_of(self) -> dict[str, tuple[int, int, str]]:
        """Each opinion's turn, stage, and edit fingerprint."""
        return {
            asset: (each.turn, each.detail["stage"], each.edits_fingerprint) for asset, each in self.opinions().items()
        }


def reference_ids(library: Library) -> list[str]:
    """The reference assets of the classifier stored for the test model."""
    row = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert row is not None
    return [reference["asset_id"] for reference in json.loads(row.reference_json)["assets"]]


@pytest.fixture
def library(tmp_path: Path) -> Library:
    return Library(tmp_path, {5: 90, 6: 180, 7: 270})


def test_a_scan_proposes_the_turn_and_writes_each_check_with_its_proposal(library: Library) -> None:
    document = library.run()
    assert document["state"] == "finished"
    assert document["error"] is None
    assert document["classifier"]["model"] == "ViT-Test__synthetic"
    assert document["classifier"]["holdout_accuracy"] > 0.9
    assert document["model_check"]["answers"] == 20
    assert document["model_check"]["median_cosine"] == pytest.approx(1.0)
    assert document["model_check"]["below_floor_share"] == 0.0
    rows = library.rows()
    expected = {asset_id(5): 270, asset_id(6): 180, asset_id(7): 90}
    assert {asset: row[1] for asset, row in rows.items() if row[1]} == expected
    assert all(row[0] == "clip" and row[2] is not None and 0 < row[2] <= 1 for row in rows.values())
    listed = library.queue.page("clip", "pending", "any", 10, 0)["suspects"]
    assert [entry["proposal_current"] for entry in listed] == [True, True, True]
    library.queue.dismiss([asset_id(5)])
    (record,), _ = state.list_decisions(user_state(library.config_dir), 0, 10)
    detector = record["detail"]["proposed"]["detector"]
    assert detector.pop("classifier_id") > 0
    assert detector == {
        "name": "clip",
        "model": "ViT-Test__synthetic",
        "version": document["classifier"]["version"],
        "holdout_accuracy": document["classifier"]["holdout_accuracy"],
        "threshold": STAGE1_THRESHOLD,
    }
    checks = library.checks()
    assert set(rows) <= set(checks)
    assert all(checks[asset] == (row[1], row[2]) for asset, row in rows.items())
    assert document["added"] == len(rows) == 3
    assert document["done"] == document["total"]
    assert document["unscored"] == 0


def test_an_edit_made_while_a_photo_is_judged_leaves_its_proposal_not_current(library: Library) -> None:
    def edit(asset: str) -> None:
        if asset == asset_id(5) and library.scoring_began_at:
            library.stub.assets[asset].edits = [{"action": "rotate", "parameters": {"angle": 90}}]

    library.images.on_fetch = edit
    assert library.run()["added"] == 3
    listed = library.queue.page("clip", "pending", "any", 10, 0)["suspects"]
    current = {entry["asset_id"]: entry["proposal_current"] for entry in listed}
    assert current == {asset_id(5): False, asset_id(6): True, asset_id(7): True}


def test_each_scan_gets_a_run_mark_of_its_own_and_a_refused_start_keeps_the_last(library: Library) -> None:
    first = library.run()["run"]
    second = library.run()["run"]
    assert first is not None and second is not None and first != second
    library.config = None
    with pytest.raises(SuspectError):
        library.scan.start()
    assert library.scan.document()["run"] == second


def test_a_confirmed_candidate_that_is_upright_gets_a_check_and_no_proposal(library: Library) -> None:
    turned = png(photo(8).transpose(CLOCKWISE[90]))
    library.reads.stored[asset_id(8)] = embedding_of(turned)
    document = library.run()
    assert document["state"] == "finished"
    stored = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert stored is not None
    scorer = clip_scan.unpack_weights(stored.weights, stored.dimension)
    assert scorer.upright_probability(library.reads.stored[asset_id(8)][None])[0] < clip_scan.STAGE1_THRESHOLD
    assert asset_id(8) in library.confirmed()
    assert library.checks()[asset_id(8)][0] == 0
    assert asset_id(8) not in library.rows()
    assert document["added"] == 3


def test_a_later_scan_reuses_the_classifier_and_confirms_only_new_candidates(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None
    checked = library.checks()
    turned = png(photo(8).transpose(CLOCKWISE[90]))
    library.images.previews[asset_id(8)] = turned
    library.reads.stored[asset_id(8)] = embedding_of(turned)
    library.ml.calls = 0
    document = library.run()
    assert document["state"] == "finished"
    assert library.ml.calls == clip_scan.MODEL_CHECK_SAMPLE + clip_scan.REFERENCE_COUNT + 4
    assert state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0") == first
    assert set(library.checks()) - set(checked) == {asset_id(8)}
    assert {asset: value for asset, value in library.checks().items() if asset in checked} == checked
    assert library.rows()[asset_id(8)][1] == 270
    assert document["added"] == 1


def test_the_idle_document_shows_the_stored_classifier(library: Library) -> None:
    assert library.scan.document() == {
        "run": None,
        "state": "idle",
        "phase": None,
        "done": 0,
        "total": 0,
        "added": 0,
        "updated": 0,
        "kept": 0,
        "unscored": 0,
        "error": None,
        "note": None,
        "started_at": None,
        "ended_at": None,
        "started_by": None,
        "classifier": None,
        "model_check": None,
    }
    library.run()
    again = ClipScan(user_state(library.config_dir), library.queue, library.environment(), "")
    assert again.document()["state"] == "idle"
    assert again.document()["classifier"]["holdout_accuracy"] > 0.9


def test_a_candidate_the_queue_would_not_take_is_not_confirmed(library: Library, tmp_path: Path) -> None:
    mark = state.change_mark(user_state(tmp_path))
    state.add_suspects(
        user_state(tmp_path), [Proposal(asset_id(5), "search"), Proposal(asset_id(6), "search")], set(), mark
    )
    state.set_suspect_status(user_state(tmp_path), [asset_id(6)], "dismissed", set(), {}, mark)
    state.add_suspects(user_state(tmp_path), [Proposal(asset_id(7), "import", None, 90, 0.5)], set(), mark)
    document = library.run()
    assert document["state"] == "finished"
    rows = library.rows()
    assert rows[asset_id(5)][:2] == ("clip", 270)
    assert rows[asset_id(6)][1] is None
    assert rows[asset_id(7)][:2] == ("import", 90)
    assert asset_id(6) not in library.checks()
    assert asset_id(6) not in library.opinions()
    assert library.checks()[asset_id(7)][0] == 90
    assert library.opinions()[asset_id(7)].turn == 90
    assert sorted(library.confirmed()) == [asset_id(5), asset_id(7)]
    assert document["kept"] == 1


def queue_up(library: Library, *proposals: Proposal) -> None:
    user = user_state(library.config_dir)
    state.add_suspects(user, list(proposals), set(), state.change_mark(user))


def test_every_confirmed_photo_and_every_queued_upright_one_gets_an_opinion(library: Library) -> None:
    turned = png(photo(8).transpose(CLOCKWISE[90]))
    library.reads.stored[asset_id(8)] = embedding_of(turned)
    queue_up(library, Proposal(asset_id(1), "search"), Proposal(asset_id(2), "import", None, 180, 0.5))

    assert library.run()["state"] == "finished"

    unedited = edits_fingerprint([])
    assert library.turn_of() == {
        asset_id(1): (0, 1, unedited),
        asset_id(2): (0, 1, unedited),
        asset_id(5): (270, 2, unedited),
        asset_id(6): (180, 2, unedited),
        asset_id(7): (90, 2, unedited),
        asset_id(8): (0, 2, unedited),
    }
    opinions = library.opinions()
    assert opinions[asset_id(5)].confidence == library.checks()[asset_id(5)][1]
    assert opinions[asset_id(1)].confidence is None and opinions[asset_id(8)].confidence is None
    assert asset_id(1) not in library.checks()
    assert library.rows()[asset_id(2)] == ("import", 180, 0.5)
    for stage, asset in ((1, asset_id(1)), (2, asset_id(5))):
        detail = dict(opinions[asset].detail)
        assert detail.pop("classifier_id") > 0
        assert detail.pop("holdout_accuracy") > 0.9
        assert detail.pop("version") == "4.0.0"
        assert detail == {
            "name": "clip",
            "model": "ViT-Test__synthetic",
            "threshold": STAGE1_THRESHOLD,
            "stage": stage,
        }


def test_an_opinion_is_listed_only_while_the_photo_has_the_edits_it_was_judged_against(library: Library) -> None:
    queue_up(library, Proposal(asset_id(5), "import", None, 90, 0.5))
    library.run()

    def listed() -> list[dict[str, Any]]:
        page = library.queue.page("import", None, "any", 10, 0)
        opinions: list[dict[str, Any]] = next(
            entry["opinions"] for entry in page["suspects"] if entry["asset_id"] == asset_id(5)
        )
        return opinions

    assert listed() == [{"detector": "clip", "turn": 270, "confidence": library.checks()[asset_id(5)][1]}]
    library.queue.accept(asset_id(5), 90, edits_fingerprint([]))
    assert library.queue.turns()["turns"][0]["suspect"]["opinions"] == listed()
    library.stub.assets[asset_id(5)].edits = [{"action": "rotate", "parameters": {"angle": 90}}]
    assert listed() == []


@pytest.mark.parametrize("stage", [1, 2])
def test_an_apply_that_lands_during_a_scan_leaves_the_photo_no_opinion(library: Library, stage: int) -> None:
    changed = asset_id(1) if stage == 1 else asset_id(5)
    queue_up(library, Proposal(changed, "search"))

    def apply() -> None:
        rotate = [{"action": "rotate", "parameters": {"angle": 90}}]
        change = state.NewChange(None, changed, "live", [], rotate, "baseline", [], "verified", None)
        state.journal_change(user_state(library.config_dir), change, clear_proposal=False)

    if stage == 1:

        def began() -> None:
            library.scoring_began_at.append(len(library.images.fetched))
            apply()

        library.reads.on_stream = began
    else:
        library.images.on_fetch = lambda asset: apply() if asset == changed and library.scoring_began_at else None

    assert library.run()["state"] == "finished"

    assert changed not in library.opinions()
    assert changed not in library.checks()
    assert asset_id(6) in library.opinions()


def test_stage_one_leaves_the_opinion_of_a_photo_the_classifier_already_checked(library: Library) -> None:
    library.run()
    judged = library.opinions()[asset_id(7)]
    assert (judged.turn, judged.detail["stage"]) == (90, 2)
    library.reads.stored[asset_id(7)] = embedding_of(png(photo(7)))

    assert library.run()["state"] == "finished"

    assert library.opinions()[asset_id(7)] == judged


def test_an_upright_opinion_is_not_stored_for_a_photo_that_shows_fixed(library: Library) -> None:
    rotate = [{"action": "rotate", "parameters": {"angle": 90}}]
    queue_up(library, Proposal(asset_id(1), "search"), Proposal(asset_id(2), "search"))
    library.stub.assets[asset_id(1)].edits = rotate
    change = state.NewChange(None, asset_id(1), "live", [], rotate, "baseline", [], "verified", None)
    state.journal_change(user_state(library.config_dir), change, clear_proposal=False)

    library.run()

    assert asset_id(1) not in library.opinions()
    assert library.opinions()[asset_id(2)].turn == 0


def test_a_queued_candidate_is_confirmed_before_a_likelier_one_that_is_not(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    library.run()
    stored = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert stored is not None
    scorer = clip_scan.unpack_weights(stored.weights, stored.dimension)
    turned = [asset_id(n) for n in (5, 6, 7)]
    ranked = sorted(turned, key=lambda asset: float(scorer.upright_probability(library.reads.stored[asset][None])[0]))
    again = Library(library.config_dir / "again", library.turned)
    queue_up(again, Proposal(ranked[-1], "import", None, 90, 0.5))
    monkeypatch.setattr(clip_scan, "CONFIRM_CAP", 2)

    assert again.run()["total"] == 2

    assert again.confirmed() == [ranked[-1], ranked[0]]


def test_a_scan_confirms_at_most_the_cap_and_the_next_scan_takes_the_rest(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clip_scan, "CONFIRM_CAP", 2)
    document = library.run()
    assert document["state"] == "finished"
    assert document["total"] == 2
    assert len(library.checks()) == 2
    stored = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert stored is not None
    scorer = clip_scan.unpack_weights(stored.weights, stored.dimension)
    ranked = sorted(
        (float(scorer.upright_probability(library.reads.stored[asset][None])[0]), asset)
        for asset in library.ids
        if asset in library.checks() or asset in {asset_id(5), asset_id(6), asset_id(7)}
    )
    with closing(state.open_state(library.config_dir)) as conn:
        order = [str(row[0]) for row in conn.execute("SELECT asset_id FROM clip_checks ORDER BY rowid")]
    assert order == [asset for _, asset in ranked][:2]
    assert library.run()["total"] == 1
    assert len(library.checks()) == 3


def test_a_model_of_another_dimension_ends_the_scan_as_a_mismatch(library: Library) -> None:
    library.ml.embed = lambda image: embedding_of(image)[:32]
    document = library.run()
    assert document["state"] == "failed"
    assert "Model mismatch" in document["error"]
    assert "smart search again" in document["error"]
    assert document["note"] is None
    assert_timed(document)
    assert document["model_check"] == {"answers": 0, "median_cosine": None, "below_floor_share": None}
    assert library.rows() == {} and library.checks() == {}


def test_embeddings_that_differ_from_the_stored_ones_end_the_scan_as_a_mismatch(library: Library) -> None:
    library.ml.embed = lambda image: -embedding_of(image)
    document = library.run()
    assert document["state"] == "failed"
    assert "Model mismatch" in document["error"]
    assert document["model_check"]["answers"] == 20
    assert document["model_check"]["median_cosine"] == pytest.approx(-1.0)
    assert document["model_check"]["below_floor_share"] == 1.0
    assert state.latest_clip_classifier(user_state(library.config_dir)) is None


def test_one_stale_embedding_does_not_fail_the_check_but_is_reported(library: Library) -> None:
    for identifier in library.reads.sample(clip_scan.MODEL_CHECK_SAMPLE, SEED)[:3]:
        library.reads.stored[identifier] = -library.reads.stored[identifier]
    document = library.run()
    assert document["state"] == "finished"
    assert document["model_check"]["median_cosine"] == pytest.approx(1.0)
    assert document["model_check"]["below_floor_share"] == pytest.approx(0.15)


def test_a_classifier_below_the_floor_is_not_stored(tmp_path: Path) -> None:
    library = Library(tmp_path)

    def unrelated(image: bytes) -> NDArray[np.float32]:
        return (
            np.random.default_rng(int.from_bytes(hashlib.md5(image).digest()[:4], "big"))
            .normal(size=DIMENSION)
            .astype(np.float32)
        )

    library.ml.embed = unrelated
    library.reads.stored = {asset: unrelated(library.images.previews[asset]) for asset in library.ids}
    document = library.run()
    assert document["state"] == "failed"
    assert "below the floor of 40%" in document["error"]
    assert state.latest_clip_classifier(user_state(library.config_dir)) is None
    assert library.checks() == {}


def test_a_reference_answer_that_drifts_retires_the_classifier(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None
    library.ml.embed = lambda image: -embedding_of(image)
    library.reads.stored = {asset: -vector for asset, vector in library.reads.stored.items()}
    library.ml.calls = 0
    document = library.run()
    assert document["state"] == "finished"
    second = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert second is not None
    assert second.id != first.id
    assert library.ml.calls > 4 * clip_scan.TRAINING_MINIMUM


def delete_references(library: Library, count: int) -> None:
    """Delete the last of the stored classifier's references from the library, as a user's deletes do."""
    for identifier in reference_ids(library)[-count:]:
        library.images.failures[identifier] = ImmichError("gone", 404)
        del library.reads.stored[identifier]


def test_a_library_that_lost_every_reference_retires_the_classifier_and_does_not_fail(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None
    assert len(reference_ids(library)) == clip_scan.REFERENCE_COUNT
    delete_references(library, clip_scan.REFERENCE_COUNT)
    document = library.run()
    assert (document["state"], document["error"]) == ("finished", None)
    second = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert second is not None
    assert second.id != first.id
    assert document["unscored"] == clip_scan.REFERENCE_COUNT - clip_scan.REFERENCE_MINIMUM + 1


@pytest.mark.parametrize("sampled", [0, clip_scan.MODEL_CHECK_SAMPLE - 1])
def test_a_skip_beside_the_lost_references_does_not_end_the_scan(tmp_path: Path, sampled: int) -> None:
    """The last photo of the model check is fetched just before the references, and the first of training just after."""
    library = Library(tmp_path, count=150)
    library.run()
    delete_references(library, clip_scan.REFERENCE_COUNT)
    skipped = library.reads.sample(clip_scan.MODEL_CHECK_SAMPLE, SEED)[sampled]
    library.images.failures[skipped] = ImmichError("broken", 500)
    document = library.run()
    assert (document["state"], document["error"]) == ("finished", None)


def test_the_fewest_reference_answers_allowed_keep_the_classifier(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    delete_references(library, clip_scan.REFERENCE_COUNT - clip_scan.REFERENCE_MINIMUM)
    assert library.run()["state"] == "finished"
    assert state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0") == first


def test_candidates_that_fail_after_lost_references_do_not_end_the_scan(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    lost = clip_scan.REFERENCE_COUNT - clip_scan.REFERENCE_MINIMUM
    kept = [n for n in range(8, COUNT + 1) if asset_id(n) not in reference_ids(library)]
    for n in kept[: clip_scan.SKIP_RUN_LIMIT - lost]:
        library.reads.stored[asset_id(n)] = embedding_of(png(photo(n).transpose(CLOCKWISE[90])))
        library.images.failures[asset_id(n)] = ImmichError("broken", 500)
    delete_references(library, lost)
    document = library.run()
    assert (document["state"], document["error"]) == ("finished", None)
    assert document["unscored"] >= clip_scan.SKIP_RUN_LIMIT
    assert state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0") == first


def test_a_classifier_stored_with_five_references_is_replaced_without_checking_them(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None
    five = json.loads(first.reference_json)["assets"][:5]
    with closing(state.open_state(library.config_dir)) as conn, conn:
        conn.execute("UPDATE clip_classifiers SET reference_json = ?", (json.dumps({"assets": five}),))
    library.images.fetched.clear()
    library.scoring_began_at.clear()
    assert library.run()["state"] == "finished"
    second = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert second is not None
    assert second.id != first.id
    assert len(reference_ids(library)) == clip_scan.REFERENCE_COUNT
    assert len(library.trained_on()) == second.sample_count


def test_a_failed_retrain_leaves_the_old_classifier_in_place(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None
    delete_references(library, clip_scan.REFERENCE_COUNT)
    library.ml.hook = lambda call: (_ for _ in ()).throw(MachineLearningServiceError("down")) if call > 40 else None
    document = library.run()
    assert document["state"] == "failed"
    assert state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0") == first


def test_an_asset_that_fails_on_its_own_is_skipped_and_left_for_a_later_scan(library: Library) -> None:
    library.images.failures[asset_id(5)] = ImmichError("gone", 404)
    library.images.failures[asset_id(6)] = ImmichError("broken", 500)
    document = library.run()
    assert document["state"] == "finished"
    assert document["unscored"] >= 2
    assert {asset_id(5), asset_id(6)}.isdisjoint(library.checks())
    assert library.rows()[asset_id(7)][1] == 90
    library.images.failures.clear()
    library.scan.start()
    library.scan.join(60)
    assert library.rows()[asset_id(5)][1] == 270
    assert library.rows()[asset_id(6)][1] == 180


def test_a_service_refusal_for_one_image_skips_the_asset(library: Library) -> None:
    library.ml.refused = {turned_pngs(library.images.previews[asset_id(5)])[0]}
    document = library.run()
    assert document["state"] == "finished"
    assert document["unscored"] >= 1
    assert asset_id(5) not in library.checks()


def test_ten_skipped_assets_in_a_row_end_the_scan(library: Library) -> None:
    library.images.failures = {identifier: ImmichError("gone", 404) for identifier in library.ids}
    document = library.run()
    assert document["state"] == "failed"
    assert "10 assets in a row" in document["error"]
    assert document["unscored"] == clip_scan.SKIP_RUN_LIMIT
    assert document["model_check"] == {"answers": 0, "median_cosine": None, "below_floor_share": None}


@pytest.mark.parametrize(
    "failure", [ImmichError("Immich is unreachable: ConnectError"), MachineLearningServiceError("down")]
)
def test_a_failure_of_immich_or_the_service_ends_the_scan(library: Library, failure: Exception) -> None:
    if isinstance(failure, ImmichError):
        library.images.failures = {identifier: failure for identifier in library.ids}
    else:
        library.ml.hook = lambda _call: (_ for _ in ()).throw(failure)
    document = library.run()
    assert document["state"] == "failed"
    assert document["unscored"] == 0
    assert str(failure.args[0]) in document["error"]


def test_an_answer_that_is_not_an_embedding_is_a_service_failure_not_a_mismatch(library: Library) -> None:
    library.ml.hook = lambda _call: (_ for _ in ()).throw(MachineLearningServiceError("no parseable embedding"))
    document = library.run()
    assert document["state"] == "failed"
    assert "Model mismatch" not in document["error"]
    assert document["model_check"] == {"answers": 0, "median_cosine": None, "below_floor_share": None}


def test_a_dimension_change_after_the_check_is_a_service_failure(library: Library) -> None:
    def shrink(call: int) -> None:
        if call > clip_scan.MODEL_CHECK_SAMPLE:
            library.ml.embed = lambda image: embedding_of(image)[:32]

    library.ml.hook = shrink
    document = library.run()
    assert document["state"] == "failed"
    assert "dimensions, where the stored embeddings hold" in document["error"]
    assert "Model mismatch" not in document["error"]


def test_too_few_or_no_stored_embeddings_end_the_scan_before_the_model_check(library: Library) -> None:
    library.reads.stored = dict(list(library.reads.stored.items())[:4])
    document = library.run()
    assert document["state"] == "finished"
    assert document["model_check"] is None
    assert library.ml.calls == 0
    assert "too few to check the model" in document["note"]
    library.reads.stored = dict(list(library.reads.stored.items())[:0])
    assert "nothing to score" in library.run()["note"]


def test_too_few_assets_to_train_on_ends_the_scan_without_a_classifier(tmp_path: Path) -> None:
    library = Library(tmp_path, count=clip_scan.TRAINING_MINIMUM - 1)
    document = library.run()
    assert document["state"] == "finished"
    assert document["error"] is None
    assert "too few to train on" in document["note"]
    assert_timed(document)
    assert state.latest_clip_classifier(user_state(tmp_path)) is None


def test_a_model_check_that_reaches_fewer_than_five_answers_fails(library: Library) -> None:
    library.reads.stored = dict(list(library.reads.stored.items())[:5])
    library.images.failures[next(iter(library.reads.stored))] = ImmichError("gone", 404)
    document = library.run()
    assert document["state"] == "failed"
    assert "could not be checked" in document["error"]
    assert document["model_check"] == {"answers": 4, "median_cosine": None, "below_floor_share": None}


def test_the_user_can_stop_a_scan_after_its_current_request(library: Library) -> None:
    def stop_at_the_third(call: int) -> None:
        if call == 3:
            library.scan.stop()

    library.ml.hook = stop_at_the_third
    document = library.run()
    assert document["state"] == "stopped"
    assert document["error"] is None
    assert_timed(document)
    assert document["started_by"] == "person"
    assert library.ml.calls == 3
    assert document["model_check"] == {"answers": 3, "median_cosine": None, "below_floor_share": None}
    with pytest.raises(SuspectError) as error:
        library.scan.stop()
    assert error.value.status == 409


def test_a_thread_that_will_not_start_releases_the_lock_and_closes_the_clients(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    before = library.scan.document()
    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(RuntimeError):
        library.scan.begin()
    monkeypatch.undo()
    assert library.images.closed == 1
    assert library.scan.document() == before
    assert not library.scan.running
    library.scan.join(1)
    assert library.run()["state"] == "finished"


def test_join_waits_for_a_second_scan_begun_as_soon_as_the_first_ended(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = threading.Thread.start
    release = threading.Event()
    second: list[ScanHandle] = []
    overlapping = threading.Event()
    began = threading.Event()

    def hold(_call: int) -> None:
        release.wait(10)

    def overlap(first: threading.Thread) -> None:
        first.join(60)
        library.ml.hook = hold
        second.append(library.scan.begin())
        began.set()

    def start_then_overlap(self: threading.Thread) -> None:
        original(self)
        if self.name == "clip-scan" and not overlapping.is_set():
            overlapping.set()
            original(threading.Thread(target=overlap, args=(self,)))
            began.wait(2)

    monkeypatch.setattr(threading.Thread, "start", start_then_overlap)
    library.scan.begin()
    assert began.wait(60)
    monkeypatch.undo()
    joined = threading.Event()

    def join_then_set() -> None:
        library.scan.join(10)
        joined.set()

    waiter = threading.Thread(target=join_then_set)
    waiter.start()
    try:
        assert not joined.wait(0.5)
    finally:
        release.set()
    assert joined.wait(10)
    waiter.join(10)
    second[0].join(10)


def test_join_during_a_start_waits_for_the_thread_rather_than_failing(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = threading.Thread.start
    failures: list[BaseException] = []
    after_join: list[tuple[bool, bool]] = []
    joiners: list[threading.Thread] = []

    def join(scan: threading.Thread) -> None:
        try:
            library.scan.join(10)
        except BaseException as error:
            failures.append(error)
        else:
            after_join.append((scan.ident is not None, scan.is_alive()))

    def join_while_starting(self: threading.Thread) -> None:
        if self.name == "clip-scan":
            joiner = threading.Thread(target=join, args=(self,))
            joiners.append(joiner)
            original(joiner)
            joiner.join(0.2)
        original(self)

    monkeypatch.setattr(threading.Thread, "start", join_while_starting)
    library.scan.begin()
    monkeypatch.undo()
    library.scan.join(60)
    joiners[0].join(10)
    assert failures == []
    assert after_join == [(True, False)]
    assert library.scan.document()["state"] == "finished"


def test_a_second_start_is_refused_while_a_scan_runs(library: Library) -> None:
    release = threading.Event()
    reached = threading.Event()

    def hold(_call: int) -> None:
        reached.set()
        release.wait(10)

    library.ml.hook = hold
    library.scan.start()
    assert reached.wait(10)
    assert library.scan.document()["state"] == "running"
    with pytest.raises(SuspectError) as error:
        library.scan.start()
    assert error.value.status == 409
    release.set()
    library.scan.join(60)
    assert library.scan.document()["state"] == "finished"


def refused(library: Library, status: int, text: str) -> None:
    with pytest.raises(SuspectError) as error:
        library.scan.start()
    assert error.value.status == status
    assert text in error.value.detail
    assert not library.scan.running


def test_a_scan_that_cannot_start_names_what_is_missing(library: Library) -> None:
    library.config = None
    refused(library, 503, "admin API key is not set")
    library.config = {"machineLearning": {"enabled": False, "clip": {"enabled": True, "modelName": "m"}}}
    refused(library, 503, "machineLearning.enabled")
    library.config = {"machineLearning": {"enabled": True, "clip": {"enabled": False, "modelName": "m"}}}
    refused(library, 503, "machineLearning.clip.enabled")
    library.config = CONFIG
    library.reads.table = SMART_SEARCH_MISSING
    refused(library, 503, "missing")
    library.reads.table = SMART_SEARCH_NOT_GRANTED
    refused(library, 503, "no SELECT on smart_search")


@pytest.mark.parametrize(
    ("status", "expected", "text"), [(401, 503, "adminConfig.read"), (403, 503, "adminConfig.read")]
)
def test_a_config_read_the_key_may_not_make_answers_503(
    library: Library, status: int, expected: int, text: str
) -> None:
    library.config_error = ImmichError("denied", status)
    refused(library, expected, text)


def test_any_other_failed_config_read_answers_502(library: Library) -> None:
    library.config_error = ImmichError("Immich is down", 500)
    refused(library, 502, "Immich is down")


def test_an_unreachable_service_answers_503(library: Library) -> None:
    def down(_urls: Sequence[str]) -> clip_scan.MachineLearningApi:
        raise MachineLearningServiceError("No machine-learning service answered its ping")

    environment = library.environment()
    library.scan = ClipScan(
        user_state(library.config_dir),
        library.queue,
        ClipEnvironment(environment.reads, environment.admin_config, down, environment.client, environment.version),
        "",
    )
    refused(library, 503, "answered its ping")


def test_an_unconfigured_scan_answers_503_with_its_reason(tmp_path: Path) -> None:
    scan = ClipScan(user_state(tmp_path), None, None, "No database URL is configured")
    with pytest.raises(SuspectError) as error:
        scan.start()
    assert (error.value.status, error.value.detail) == (503, "No database URL is configured")


def test_the_weights_survive_the_store(library: Library) -> None:
    library.run()
    row = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert row is not None
    classifier = clip_scan.unpack_weights(row.weights, row.dimension)
    assert clip_scan.pack_weights(classifier) == row.weights
    with pytest.raises(ValueError, match="do not fit"):
        clip_scan.unpack_weights(row.weights, row.dimension + 1)


def test_the_clip_source_sorts_after_duplicates_and_before_the_rest(library: Library) -> None:
    mark = state.change_mark(user_state(library.config_dir))
    state.add_suspects(
        user_state(library.config_dir),
        [
            Proposal(asset_id(1), "search"),
            Proposal(asset_id(2), "clip", None, 90, 0.4),
            Proposal(asset_id(3), "duplicates", asset_id(4), 90, 0.1),
            Proposal(asset_id(4), "clip", None, 180, 0.9),
        ],
        set(),
        mark,
    )
    page = library.queue.page(None, None, "any", 10, 0)
    assert [entry["asset_id"] for entry in page["suspects"]] == [asset_id(3), asset_id(4), asset_id(2), asset_id(1)]
    assert page["counts"]["source"]["clip"] == 2
    only = library.queue.page("clip", None, "any", 10, 0)
    assert only["total"] == 2


def test_a_corrupt_preview_is_skipped_before_it_reaches_the_service() -> None:
    def never(_image: bytes) -> NDArray[np.float32]:
        raise AssertionError("the service was called")

    with pytest.raises(clip_scan.AssetSkippedError, match="undecodable preview"):
        clip_scan.encode_asset(lambda _asset: b"junk", never, "a", as_fetched=True, turns=0)


def test_a_reference_answer_of_another_dimension_after_the_check_is_a_service_failure(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None

    def shrink(call: int) -> None:
        if call > clip_scan.MODEL_CHECK_SAMPLE:
            library.ml.embed = lambda image: embedding_of(image)[:32]

    library.ml.calls = 0
    library.ml.hook = shrink
    document = library.run()
    assert document["state"] == "failed"
    assert "dimensions, where the stored embeddings hold" in document["error"]
    assert state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0") == first


def test_a_failed_version_read_ends_the_start_naming_the_error(library: Library) -> None:
    library.version_error = ImmichError("version unreadable", 500)
    refused(library, 502, "version unreadable")
    assert state.latest_clip_classifier(user_state(library.config_dir)) is None


def test_a_stop_that_lands_during_the_preparation_is_honored(library: Library) -> None:
    environment = library.environment()

    def connect(urls: Sequence[str]) -> clip_scan.MachineLearningApi:
        library.scan.stop()
        return environment.connect(urls)

    library.scan = ClipScan(
        user_state(library.config_dir),
        library.queue,
        ClipEnvironment(environment.reads, environment.admin_config, connect, environment.client, environment.version),
        "",
        lambda: SEED,
    )
    document = library.run()
    assert document["state"] == "stopped"
    assert library.ml.calls == 0


def test_no_scan_starts_after_shutdown(library: Library) -> None:
    library.scan.begin_shutdown()
    refused(library, 503, "shutting down")
    assert clip_step(TickContext(library.queue, None, None, library.scan)) == (
        "clip",
        {"skipped": "The app is shutting down, so no CLIP scan starts"},
    )


def test_a_scan_opens_one_immich_client_and_closes_it_at_its_end(library: Library) -> None:
    library.run()
    assert library.opened == 1
    assert library.images.closed == 1
    assert len(library.images.fetched) > clip_scan.MODEL_CHECK_SAMPLE


def test_a_candidate_whose_asset_shows_fixed_is_not_confirmed(library: Library) -> None:
    rotate = [{"action": "rotate", "parameters": {"angle": 90}}]
    library.stub.assets[asset_id(5)].edits = rotate
    state.journal_change(
        user_state(library.config_dir),
        state.NewChange(None, asset_id(5), "live", [], rotate, "baseline", [], "verified", None),
        clear_proposal=False,
    )
    document = library.run()
    assert document["state"] == "finished"
    rows = library.rows()
    assert asset_id(5) not in rows
    assert asset_id(5) not in library.checks()
    assert rows[asset_id(6)][1] == 180
    assert asset_id(5) not in library.confirmed()
    assert document["kept"] == 0


def test_training_leaves_out_the_assets_already_in_the_queue(tmp_path: Path) -> None:
    library = Library(tmp_path, count=150)
    queued = [Proposal(asset_id(n), "search") for n in range(1, 31)]
    state.add_suspects(user_state(tmp_path), queued, set(), state.change_mark(user_state(tmp_path)))
    document = library.run()
    assert document["state"] == "finished"
    row = state.clip_classifier(user_state(tmp_path), "ViT-Test__synthetic", "4.0.0")
    assert row is not None
    assert row.sample_count == 120
    trained = {reference["asset_id"] for reference in json.loads(row.reference_json)["assets"]}
    assert trained.isdisjoint(asset_id(n) for n in range(1, 31))
    queued_ids = {proposal.asset_id for proposal in queued}
    assert library.trained_on()
    assert queued_ids.isdisjoint(library.trained_on())


def test_the_scan_connects_with_the_urls_of_immichs_config(library: Library) -> None:
    library.run()
    assert library.connected == [["http://ml.example.invalid:3003"]]


def test_a_stop_during_training_lands_after_the_request_in_flight(library: Library) -> None:
    stopping = clip_scan.MODEL_CHECK_SAMPLE + 2

    def stop_in_training(call: int) -> None:
        if call == stopping:
            library.scan.stop()

    library.ml.hook = stop_in_training
    document = library.run()
    assert document["state"] == "stopped"
    assert document["phase"] == "training"
    assert library.ml.calls == stopping


def test_a_stop_during_confirming_lands_between_one_assets_four_encodes(library: Library) -> None:
    stopping = clip_scan.MODEL_CHECK_SAMPLE + 4 * COUNT + 2

    def stop_in_confirming(call: int) -> None:
        if call == stopping:
            library.scan.stop()

    library.ml.hook = stop_in_confirming
    document = library.run()
    assert document["state"] == "stopped"
    assert document["phase"] == "confirming"
    assert library.ml.calls == stopping
    assert library.checks() == {}


def test_a_second_start_cannot_be_joined_as_the_first_scans_answer(library: Library) -> None:
    handle = library.scan.begin()
    handle.join(60)
    release = threading.Event()
    reached = threading.Event()

    def hold(_call: int) -> None:
        reached.set()
        release.wait(10)

    library.ml.hook = hold
    library.scan.start()
    assert reached.wait(10)
    try:
        assert handle.final is not None
        assert handle.final["state"] == "finished"
        assert library.scan.document()["state"] == "running"
    finally:
        release.set()
        library.scan.join(60)


def test_a_shutdown_that_lands_during_the_start_is_honored_and_later_starts_are_refused(library: Library) -> None:
    original = library.config

    def config() -> dict[str, Any] | None:
        library.scan.begin_shutdown()
        return original

    environment = library.environment()
    library.scan = ClipScan(
        user_state(library.config_dir),
        library.queue,
        ClipEnvironment(environment.reads, config, environment.connect, environment.client, environment.version),
        "",
        lambda: SEED,
    )
    assert library.run()["state"] == "stopped"
    assert library.ml.calls == 0
    refused(library, 503, "shutting down")


def test_a_client_that_raises_on_close_does_not_leave_the_scan_running(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_close() -> None:
        raise RuntimeError("close failed")

    monkeypatch.setattr(library.images, "close", broken_close)
    monkeypatch.setattr(library.ml, "close", broken_close)
    document = library.run()
    assert document["state"] == "finished"
    assert not library.scan.running
    assert library.run()["state"] == "finished"


def test_a_reference_that_now_carries_an_edit_is_left_out_of_the_median(library: Library) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None
    references = reference_ids(library)
    spare = clip_scan.REFERENCE_COUNT - clip_scan.REFERENCE_MINIMUM
    library.reads.edited_ids = set(references[:spare])
    library.ml.calls = 0
    document = library.run()
    assert document["state"] == "finished"
    assert library.ml.calls == clip_scan.MODEL_CHECK_SAMPLE + clip_scan.REFERENCE_MINIMUM
    assert state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0") == first
    library.reads.edited_ids = set(references[: spare + 1])
    library.run()
    second = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert second is not None
    assert second.id != first.id


class BrokenStream(FakeReads):
    def __init__(self, inner: FakeReads, shrink: bool = False) -> None:
        super().__init__(inner.stored, inner.table)
        self.shrink = shrink

    def stream(self, rows: int) -> Generator[EmbeddingChunk]:
        if not self.shrink:
            raise orientation.ReadFailedError("The database could not be read: OperationalError")
        for chunk in super().stream(rows):
            yield EmbeddingChunk(chunk.ids, chunk.matrix[:, :32])


def test_a_database_failure_during_stage_one_ends_the_scan_as_failed(library: Library) -> None:
    library.reads = BrokenStream(library.reads)
    library.rebuild()
    document = library.run()
    assert document["state"] == "failed"
    assert "could not be read" in document["error"]
    assert document["phase"] == "scoring"


def test_stored_embeddings_that_change_dimension_during_stage_one_end_the_scan(library: Library) -> None:
    library.reads = BrokenStream(library.reads, shrink=True)
    library.rebuild()
    document = library.run()
    assert document["state"] == "failed"
    assert "changed dimension" in document["error"]


def test_an_answer_of_another_dimension_in_stage_two_is_a_service_failure(library: Library) -> None:
    def shrink(call: int) -> None:
        if call > clip_scan.MODEL_CHECK_SAMPLE + 4 * COUNT:
            library.ml.embed = lambda image: embedding_of(image)[:32]

    library.ml.hook = shrink
    document = library.run()
    assert document["state"] == "failed"
    assert document["phase"] == "confirming"
    assert "dimensions, where the stored embeddings hold" in document["error"]
    assert library.checks() == {}


def test_a_failed_smart_search_read_at_start_answers_502(library: Library) -> None:
    class Failing(FakeReads):
        def smart_search_state(self) -> str:
            raise orientation.ReadFailedError("The database could not be read: OperationalError")

    library.reads = Failing(library.reads.stored)
    library.rebuild()
    refused(library, 502, "could not be read")


URL = "postgresql://role@db.example.invalid/immich"


def failing_connect(_url: str) -> object:
    raise psycopg.OperationalError("down")


def test_the_postgres_reads_map_each_failure_to_a_read_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def owner_lookup() -> str:
        raise OwnerLookupError("the key cannot read its user", retryable=False)

    call: Callable[[], object]
    for resolver in (owner_lookup, lambda: "not-a-uuid"):
        reads = clip_scan.PostgresClipReads(URL, resolver)
        for call in (
            reads.count,
            lambda reads=reads: reads.sample(1),
            lambda reads=reads: reads.read([asset_id(1)]),
            lambda reads=reads: reads.edited([asset_id(1)]),
            lambda reads=reads: list(reads.stream(10)),
        ):
            with pytest.raises(orientation.ReadFailedError):
                call()
    monkeypatch.setattr(postgres_source, "connect_read_only", failing_connect)
    monkeypatch.setattr(orientation, "connect_read_only", failing_connect)
    monkeypatch.setattr(clip_scan, "connect_read_only", failing_connect)
    reads = clip_scan.PostgresClipReads(URL, lambda: asset_id(9))
    for call in (
        reads.count,
        lambda: reads.sample(1),
        lambda: reads.read([asset_id(1)]),
        lambda: reads.edited([asset_id(1)]),
        lambda: list(reads.stream(10)),
        reads.smart_search_state,
    ):
        with pytest.raises(orientation.ReadFailedError, match="OperationalError"):
            call()


def test_a_stop_meant_for_a_finished_scan_never_reaches_the_next_one(library: Library) -> None:
    library.run()
    with pytest.raises(SuspectError) as error:
        library.scan.stop()
    assert error.value.status == 409
    assert library.run()["state"] == "finished"


def test_a_stop_reaches_only_the_scan_it_was_sent_to(library: Library) -> None:
    first = library.scan.begin()
    first.join(60)
    stopping = threading.Event()

    def stop_second(call: int) -> None:
        if call == 2:
            stopping.set()
            library.scan.stop()

    library.ml.calls = 0
    library.ml.hook = stop_second
    second = library.scan.begin()
    second.join(60)
    assert stopping.is_set()
    assert first.stop.is_set() is False
    assert second.final is not None
    assert second.final["state"] == "stopped"


def test_a_skipped_asset_in_training_is_replaced_from_the_sample(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clip_scan, "TRAINING_SAMPLE", 110)
    first = library.reads.sample(2 * 110, SEED)[0]
    library.images.failures[first] = ImmichError("gone", 404)
    document = library.run()
    assert document["state"] == "finished"
    assert document["unscored"] >= 1
    row = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert row is not None
    assert row.sample_count == 110


@pytest.mark.parametrize(
    "failure", [ImmichError("Immich is unreachable: ConnectError"), MachineLearningServiceError("down")]
)
def test_a_connection_failure_in_the_reference_check_ends_the_scan_and_retires_nothing(
    library: Library, failure: Exception
) -> None:
    library.run()
    first = state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0")
    assert first is not None
    if isinstance(failure, ImmichError):
        for reference in json.loads(first.reference_json)["assets"]:
            library.images.failures[reference["asset_id"]] = failure
    else:
        library.ml.hook = lambda call: (_ for _ in ()).throw(failure) if call > clip_scan.MODEL_CHECK_SAMPLE else None
    library.ml.calls = 0
    document = library.run()
    assert document["state"] == "failed"
    assert state.clip_classifier(user_state(library.config_dir), "ViT-Test__synthetic", "4.0.0") == first
    latest = state.latest_clip_classifier(user_state(library.config_dir))
    assert latest is not None
    assert latest.id == first.id


def test_a_start_shows_a_running_document_while_it_checks_and_a_refusal_restores_the_old_one(library: Library) -> None:
    library.run()
    assert library.scan.document()["state"] == "finished"
    seen: list[dict[str, Any]] = []
    environment = library.environment()

    def connect(urls: Sequence[str]) -> clip_scan.MachineLearningApi:
        seen.append(library.scan.document())
        seen.append(library.scan.stop())
        return environment.connect(urls)

    library.scan = ClipScan(
        user_state(library.config_dir),
        library.queue,
        ClipEnvironment(environment.reads, environment.admin_config, connect, environment.client, environment.version),
        "",
        lambda: SEED,
    )
    library.run()
    assert [(item["state"], item["phase"]) for item in seen] == [("running", "checking")] * 2

    library.rebuild()
    library.run()
    done = library.scan.document()
    library.config = None
    refused(library, 503, "admin API key is not set")
    assert library.scan.document() == done


def test_a_malformed_service_url_is_an_ordinary_503(library: Library) -> None:
    def real_connect(urls: Sequence[str]) -> clip_scan.MachineLearningApi:
        return clip_scan.connect_machine_learning(None)(urls)

    environment = library.environment()
    library.config = {
        "machineLearning": {"enabled": True, "urls": ["http://ml:30o3"], "clip": {"enabled": True, "modelName": "m"}}
    }
    library.scan = ClipScan(
        user_state(library.config_dir),
        library.queue,
        ClipEnvironment(
            environment.reads, environment.admin_config, real_connect, environment.client, environment.version
        ),
        "",
    )
    refused(library, 503, "No machine-learning service answered at: http://ml:30o3 (not a valid URL)")
    step = clip_step(TickContext(library.queue, None, None, library.scan))
    assert step[0] == "clip"
    assert "http://ml:30o3" in step[1]["skipped"]
