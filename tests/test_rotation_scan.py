"""The rotation model's scan on stub photos, with a stub model in place of the model file."""

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from stub_immich import StubAsset, StubImmich
from support import assert_timed, asset_id, user_state

from immich_merge import rotation_model, rotation_scan, state
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImageBytes, ImmichClient, ImmichError
from immich_merge.media import ImageDecodeError
from immich_merge.orientation import Orientation, SuspectError
from immich_merge.rotation_model import Judgment, RotationModelError
from immich_merge.rotation_scan import RotationEnvironment, RotationScan, position
from immich_merge.state import NewChange, Proposal

UPRIGHT = Judgment(0, None)
SIDEWAYS = Judgment(90, 0.9)
UNSURE = Judgment(180, 0.2)
ROTATE: list[dict[str, Any]] = [{"action": "rotate", "parameters": {"angle": 90}}]


class FakeImages:
    """The thumbnail route: each asset's bytes are its id, with a failure to set per asset."""

    def __init__(self) -> None:
        self.failures: dict[str, Exception] = {}
        self.fetched: list[str] = []
        self.closed = 0

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        assert (size, edited) == ("thumbnail", False)
        self.fetched.append(asset_id)
        if asset_id in self.failures:
            raise self.failures[asset_id]
        return ImageBytes(asset_id.encode(), "image/jpeg")

    def close(self) -> None:
        self.closed += 1


class FakeModel:
    """The model: each asset's judgment, upright where none is set, with `hook` run as a photo is judged."""

    def __init__(self) -> None:
        self.answers: dict[str, Judgment | Exception] = {}
        self.hook: Callable[[str], None] = lambda _asset: None

    def judge(self, image_bytes: bytes) -> Judgment:
        asset = image_bytes.decode()
        self.hook(asset)
        answer = self.answers.get(asset, UPRIGHT)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Library:
    """A stub library of photos, with the scan over it. `order` is the ids by rising position."""

    def __init__(self, tmp_path: Path, count: int = 8) -> None:
        self.config_dir = tmp_path
        self.ids = [asset_id(n) for n in range(1, count + 1)]
        self.order = sorted(self.ids, key=position)
        self.stub = StubImmich(assets={identifier: StubAsset() for identifier in self.ids})
        self.images = FakeImages()
        self.model = FakeModel()
        self.model_file = tmp_path / "model.onnx"
        self.model_file.write_bytes(b"stub")
        self.queue = Orientation(user_state(tmp_path), self.stub.suspect_reads(), self.stub_client)
        self.scan = self.build()

    def stub_client(self) -> ImmichClient:
        return ImmichClient("http://immich.example.invalid", "key", transport=self.stub.transport())

    def build(self, model_path: Path | None = None, load: Callable[[Path], FakeModel] | None = None) -> RotationScan:
        environment = RotationEnvironment(
            model_path or self.model_file, lambda: self.images, load or (lambda _path: self.model)
        )
        return RotationScan(user_state(self.config_dir), self.queue, environment, "not configured")

    def run(self) -> dict[str, Any]:
        self.scan.start()
        self.scan.join(30)
        assert not self.scan.running
        return self.scan.document()

    def queue_photos(self, *asset_ids: str) -> None:
        """Put each on the queue with no proposed turn, as a smart search does."""
        proposals = [Proposal(identifier, "search") for identifier in asset_ids]
        state.add_suspects(user_state(self.config_dir), proposals, set(), state.ChangeMark(0, frozenset()))

    def rows(self) -> dict[str, tuple[str, int | None, float | None]]:
        return {
            row.asset_id: (row.source, row.proposed_turn, row.confidence)
            for row in state.suspects(user_state(self.config_dir))
        }

    def opinions(self) -> dict[str, state.Opinion]:
        found = state.turn_opinions(user_state(self.config_dir), self.ids)
        return {asset: held[0] for asset, held in found.items()}

    def mark(self) -> float | None:
        mark = state.rotation_mark(user_state(self.config_dir))
        return None if mark is None else mark.position

    def journal(self, identifier: str, after: list[dict[str, Any]], outcome: str = "verified") -> None:
        """Journal an apply of the photo, as a run does."""
        user = user_state(self.config_dir)
        run, _ = state.start_merge(user, identifier, {}, "live", {})
        state.journal_change(
            user, NewChange(run, identifier, "live", ROTATE, after, "sha", [], outcome), clear_proposal=True
        )


def unedited(*asset_ids: str) -> list[tuple[str, str]]:
    """A dismissal's items for photos with no edit."""
    return [(each, edits_fingerprint([])) for each in asset_ids]


@pytest.fixture
def library(tmp_path: Path) -> Library:
    return Library(tmp_path)


def test_the_position_is_fixed_by_the_id_alone() -> None:
    assert position(asset_id(1)) == pytest.approx(0.0699093911, abs=1e-9)
    assert all(0 <= position(asset_id(n)) <= 1 for n in range(100))


def test_a_scan_proposes_above_the_threshold_and_keeps_an_opinion_of_every_photo(library: Library) -> None:
    sideways, unsure, upright = library.ids[:3]
    library.model.answers = {sideways: SIDEWAYS, unsure: UNSURE}
    document = library.run()
    assert (document["state"], document["error"]) == ("finished", None)
    assert (document["done"], document["total"], document["added"], document["unscored"]) == (8, 8, 1, 0)
    assert (document["started_by"], document["unavailable"]) == ("person", None)
    assert library.rows() == {sideways: ("rotation", 90, 0.9)}
    (row,) = state.suspects(user_state(library.config_dir))
    assert row.proposal_fingerprint == edits_fingerprint([])
    assert row.detector_json is not None
    opinions = library.opinions()
    assert set(opinions) == set(library.ids)
    assert (opinions[sideways].turn, opinions[sideways].confidence) == (90, 0.9)
    assert (opinions[unsure].turn, opinions[unsure].confidence) == (180, 0.2)
    assert (opinions[upright].turn, opinions[upright].confidence) == (0, None)
    assert [opinions[each].detail["above_threshold"] for each in (sideways, unsure)] == [True, False]
    assert opinions[unsure].detail == {
        **rotation_model.detector(),
        "position": position(unsure),
        "above_threshold": False,
    }
    assert library.images.closed == 1


def test_an_opinion_below_the_threshold_is_no_other_turn_and_the_record_keeps_it(library: Library) -> None:
    unsure, sure = library.ids[:2]
    proposals = [Proposal(each, "duplicates", None, 270, 0.5) for each in (unsure, sure)]
    state.add_suspects(user_state(library.config_dir), proposals, set(), state.ChangeMark(0, frozenset()))
    library.model.answers = {unsure: UNSURE, sure: SIDEWAYS}
    document = library.run()
    assert document["kept"] == 1
    assert library.rows()[sure] == ("duplicates", 270, 0.5)
    listed = {
        entry["asset_id"]: entry["opinions"] for entry in library.queue.page(None, None, "any", 10, 0)["suspects"]
    }
    assert listed[unsure] == []
    assert listed[sure] == [{"detector": "rotation", "turn": 90, "confidence": 0.9}]
    library.queue.dismiss(unedited(unsure))
    (record,), _ = state.list_decisions(user_state(library.config_dir), 0, 10)
    (kept,) = record["detail"]["opinions"]
    assert (kept["turn"], kept["confidence"], kept["detector"]["above_threshold"]) == (180, 0.2, False)


def test_queued_photos_come_first_and_the_rest_by_rising_position(library: Library) -> None:
    queued = [library.order[6], library.order[3]]
    library.queue_photos(*queued)
    library.run()
    assert library.images.fetched == [
        *sorted(queued, key=position),
        *(each for each in library.order if each not in queued),
    ]
    assert library.mark() == position(library.order[7])


def test_an_edited_fixed_or_dismissed_photo_gets_an_opinion_and_no_proposal(library: Library) -> None:
    """A turn that brings the angle back to 0 leaves a fixed photo with no edit, so it is told apart by its fix."""
    edited, trashed, dismissed, fixed, shared = library.ids[:5]
    library.stub.assets[edited].edits = ROTATE
    library.stub.assets[trashed].trashed = True
    library.stub.assets[shared].owned = False
    library.queue_photos(dismissed)
    library.queue.dismiss(unedited(dismissed))
    library.journal(fixed, [])
    library.model.answers = {each: SIDEWAYS for each in library.ids}
    document = library.run()
    judged = set(library.ids) - {trashed, shared}
    assert sorted(library.images.fetched) == sorted(judged)
    opinions = library.opinions()
    assert set(opinions) == judged
    assert {each.edits_fingerprint for each in opinions.values()} == {edits_fingerprint([])}
    assert set(library.rows()) == judged - {edited, fixed}
    assert library.rows()[dismissed] == ("search", None, None)
    assert document["added"] == len(judged) - 3


def test_the_card_of_an_edited_photo_shows_no_opinion_of_the_unedited_picture(library: Library) -> None:
    edited = library.ids[0]
    library.queue_photos(edited)
    library.stub.assets[edited].edits = ROTATE
    library.model.answers = {edited: SIDEWAYS}
    library.run()
    assert library.opinions()[edited].turn == 90
    assert library.rows()[edited] == ("search", None, None)
    listed = library.queue.page(None, None, "any", 10, 0)["suspects"]
    assert [(entry["asset_id"], entry["opinions"]) for entry in listed] == [(edited, [])]


def test_a_photo_answered_above_the_mark_still_gets_its_opinion(library: Library) -> None:
    first, answered = library.order[0], library.order[5]
    library.model.answers = {each: SIDEWAYS for each in library.ids}
    library.images.failures = {library.order[1]: ImmichError("refused", None)}
    library.run()
    assert library.mark() == position(first)
    library.images.failures = {}
    library.queue_photos(answered)
    library.queue.dismiss(unedited(answered, first))
    library.run()
    assert library.mark() == position(library.order[7])
    assert answered in library.opinions()
    assert library.rows()[answered] == ("search", None, None)


def test_a_fixed_photo_with_a_pending_row_is_judged_in_the_order_of_the_rest(library: Library) -> None:
    fixed = library.order[5]
    library.queue_photos(fixed)
    library.journal(fixed, ROTATE)
    library.stub.assets[fixed].edits = ROTATE
    library.run()
    assert library.images.fetched == library.order


def test_a_photo_judged_at_this_revision_is_not_judged_again(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    library.run()
    assert library.run()["total"] == 0
    assert len(library.images.fetched) == 8
    monkeypatch.setattr(rotation_model, "REVISION", "another")
    library.model.answers = {each: RotationModelError("broken") for each in library.order[1:]}
    library.images.fetched.clear()
    assert library.run()["state"] == "failed"
    assert library.images.fetched == library.order[:2]
    mark = state.rotation_mark(user_state(library.config_dir))
    assert mark == state.RotationMark("another", position(library.order[0]))


def test_a_skipped_photo_is_tried_again_and_the_mark_passes_it(library: Library) -> None:
    refused, failing, undecodable = library.order[1], library.order[2], library.order[7]
    library.images.failures = {refused: ImmichError("gone", 404), failing: ImmichError("broken", 500)}
    library.model.answers = {undecodable: ImageDecodeError("no picture")}
    document = library.run()
    assert (document["state"], document["unscored"], document["done"]) == ("finished", 3, 8)
    assert set(library.opinions()) == set(library.ids) - {refused, failing, undecodable}
    assert library.mark() == position(undecodable)
    library.images.failures, library.model.answers = {}, {}
    library.images.fetched.clear()
    library.run()
    assert library.images.fetched == [refused, failing, undecodable]
    assert set(library.opinions()) == set(library.ids)


def test_a_scan_with_nothing_left_makes_good_the_mark_a_killed_one_left_behind(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill between a photo's opinion and its mark leaves the photo judged and the mark short of it."""
    advance = state.advance_rotation_mark

    def killed_before_the_last(user: state.UserState, revision: str, place: float) -> None:
        if place < position(library.order[7]):
            advance(user, revision, place)

    monkeypatch.setattr(state, "advance_rotation_mark", killed_before_the_last)
    library.run()
    assert len(library.opinions()) == 8
    assert library.mark() == position(library.order[6])
    monkeypatch.setattr(state, "advance_rotation_mark", advance)
    assert library.run()["total"] == 0
    assert library.mark() == position(library.order[7])


def test_a_scan_of_queued_photos_alone_moves_the_mark_to_the_last(library: Library) -> None:
    library.queue_photos(*library.ids)
    library.run()
    assert library.mark() == position(library.order[7])


def test_a_scan_of_an_empty_library_stores_no_mark(tmp_path: Path) -> None:
    library = Library(tmp_path, 0)
    assert library.run()["state"] == "finished"
    assert library.mark() is None


def test_ten_skips_in_a_row_end_the_scan_with_the_mark_past_them(tmp_path: Path) -> None:
    library = Library(tmp_path, 14)
    library.images.failures = {each: ImmichError("broken", 500) for each in library.order[2:]}
    document = library.run()
    assert document["state"] == "failed"
    assert "10 photos in a row" in document["error"]
    assert document["unscored"] == 10
    assert len(library.images.fetched) == 12
    assert library.mark() == position(library.order[11])


def test_the_scan_after_ten_skips_goes_past_them_and_tries_them_again(tmp_path: Path) -> None:
    library = Library(tmp_path, 14)
    broken = library.order[2:12]
    library.images.failures = {each: ImmichError("broken", 500) for each in broken}
    assert library.run()["state"] == "failed"
    library.images.fetched.clear()
    document = library.run()
    assert (document["state"], document["unscored"]) == ("finished", len(broken))
    assert library.images.fetched == library.order[2:]
    assert set(library.opinions()) == set(library.ids) - set(broken)
    library.images.failures = {}
    library.run()
    assert set(library.opinions()) == set(library.ids)


def test_the_retries_of_skips_the_mark_passed_do_not_end_a_scan(tmp_path: Path) -> None:
    library = Library(tmp_path, 30)
    broken = library.order[0:24:2]
    library.images.failures = {each: ImmichError("gone", 404) for each in broken}
    assert library.run()["state"] == "finished"
    library.images.fetched.clear()
    document = library.run()
    assert (document["state"], document["unscored"]) == ("finished", len(broken))
    assert library.images.fetched == broken


def test_a_photo_passed_over_behind_a_skip_does_not_move_the_mark_past_it(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rotation_scan, "BATCH", 1)
    judged, skipped, gone, failing = library.order[:4]
    library.images.failures = {skipped: ImmichError("gone", 404), failing: ImmichError("refused", None)}

    def trash(asset: str) -> None:
        if asset == judged:
            library.stub.assets[gone].trashed = True

    library.model.hook = trash
    assert library.run()["state"] == "failed"
    assert gone not in library.images.fetched
    assert library.mark() == position(judged)


def test_ten_skips_of_queued_photos_end_that_phase_and_the_rest_takes_those_left(tmp_path: Path) -> None:
    library = Library(tmp_path, 30)
    broken = library.order[1:24:2]
    left = library.order[25:28:2]
    library.queue_photos(*broken, *left)
    library.images.failures = {each: ImmichError("broken", 500) for each in broken}
    document = library.run()
    assert (document["state"], document["error"], document["done"]) == ("finished", None, 30)
    assert library.images.fetched == [*broken[:10], *(each for each in library.order if each not in broken[:10])]
    assert set(library.opinions()) == set(library.ids) - set(broken)
    assert library.mark() == position(library.order[29])
    library.images.fetched.clear()
    assert library.run()["state"] == "finished"
    assert sorted(library.images.fetched) == sorted(broken)


def test_an_immich_that_fails_every_photo_ends_the_scan_in_the_rest(tmp_path: Path) -> None:
    library = Library(tmp_path, 30)
    library.queue_photos(*library.order[:12])
    library.images.failures = {each: ImmichError("broken", 500) for each in library.ids}
    document = library.run()
    assert (document["state"], document["unscored"]) == ("failed", 20)
    assert library.mark() == position(library.images.fetched[-1])


def test_the_mark_never_moves_down_within_a_revision(tmp_path: Path) -> None:
    user = user_state(tmp_path)
    for revision, place, kept in (("one", 0.5, 0.5), ("one", 0.25, 0.5), ("two", 0.1, 0.1)):
        state.advance_rotation_mark(user, revision, place)
        assert state.rotation_mark(user) == state.RotationMark(revision, kept)


def test_an_immich_that_answers_nothing_ends_the_scan(library: Library) -> None:
    library.images.failures = {library.order[1]: ImmichError("refused", None)}
    document = library.run()
    assert document["state"] == "failed"
    assert document["error"] == "Immich failed: refused"
    assert_timed(document)
    assert library.mark() == position(library.order[0])


@pytest.mark.parametrize("judgment", [UPRIGHT, UNSURE, SIDEWAYS], ids=["upright", "unsure", "sideways"])
@pytest.mark.parametrize("answer", ["dismiss", "apply"])
def test_an_answer_that_lands_while_a_photo_is_judged_keeps_the_opinion_and_no_proposal(
    library: Library, judgment: Judgment, answer: str
) -> None:
    target = library.order[0]
    library.queue_photos(target)
    library.model.answers = {target: judgment}

    def land(asset: str) -> None:
        if asset != target:
            return
        if answer == "dismiss":
            library.queue.dismiss(unedited(target))
        else:
            library.journal(target, ROTATE, "sent")

    library.model.hook = land
    document = library.run()
    assert library.opinions()[target].turn == judgment.turn
    assert library.rows()[target] == ("search", None, None)
    assert document["added"] == document["updated"] == 0


def test_a_change_verified_while_a_batch_is_read_keeps_its_photo_from_a_proposal(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = library.order[0]
    library.model.answers = {target: SIDEWAYS}
    proposable = Orientation.proposable
    landed: list[str] = []

    def changed_meanwhile(queue: Orientation, asset_ids: list[str]) -> tuple[set[str], set[str], set[str]]:
        found = proposable(queue, asset_ids)
        if target in asset_ids and not landed:
            landed.append(target)
            library.journal(target, ROTATE, "verified")
        return found

    monkeypatch.setattr(Orientation, "proposable", changed_meanwhile)
    document = library.run()
    assert landed == [target]
    assert library.opinions()[target].turn == SIDEWAYS.turn
    assert target not in library.rows()
    assert document["added"] == 0


def test_edits_fixes_and_the_change_mark_are_read_again_for_each_batch(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rotation_scan, "BATCH", 2)
    first, edited, fixed, changed = library.order[0], library.order[2], library.order[3], library.order[4]
    library.model.answers = {each: SIDEWAYS for each in library.ids}

    def act(asset: str) -> None:
        if asset == first:
            library.stub.assets[edited].edits = ROTATE
            library.journal(fixed, [])
            library.journal(changed, ROTATE, "refused")

    library.model.hook = act
    library.run()
    assert {edited, fixed, changed} <= set(library.opinions())
    assert set(library.rows()) == set(library.ids) - {edited, fixed}


def test_a_stop_ends_the_scan_and_the_next_start_goes_on(library: Library) -> None:
    held, release = threading.Event(), threading.Event()

    def hold(asset: str) -> None:
        if asset == library.order[2]:
            held.set()
            release.wait(10)

    library.model.hook = hold
    handle = library.scan.begin()
    assert held.wait(10)
    with pytest.raises(SuspectError, match="already running") as refused:
        library.scan.start()
    assert refused.value.status == 409
    assert library.scan.stop()["run"] == library.scan.document()["run"]
    release.set()
    handle.join(10)
    assert not library.scan.running
    assert library.scan.document()["state"] == "stopped"
    assert_timed(library.scan.document())
    assert library.mark() == position(library.order[2])
    library.model.hook = lambda _asset: None
    document = library.run()
    assert (document["state"], document["total"]) == ("finished", 5)
    with pytest.raises(SuspectError, match="No rotation model scan is running"):
        library.scan.stop()


def test_a_shutdown_stops_the_scan_and_refuses_the_next(library: Library) -> None:
    held, release = threading.Event(), threading.Event()

    def hold(_asset: str) -> None:
        held.set()
        release.wait(10)

    library.model.hook = hold
    library.scan.start()
    assert held.wait(10)
    library.scan.begin_shutdown()
    release.set()
    library.scan.join(10)
    assert library.scan.document()["state"] == "stopped"
    with pytest.raises(SuspectError, match="shutting down"):
        library.scan.start()
    assert not library.scan.running


def test_a_crash_leaves_the_lock_free_and_says_so(library: Library) -> None:
    library.model.answers = {library.order[0]: RuntimeError("boom")}
    document = library.run()
    assert (document["state"], document["error"]) == ("failed", "The rotation model scan crashed: RuntimeError")
    library.model.answers = {}
    assert library.run()["state"] == "finished"


def test_a_missing_model_file_refuses_the_start_with_the_modules_message(library: Library, tmp_path: Path) -> None:
    path = tmp_path / "missing.onnx"
    scan = library.build(path, rotation_model.RotationModel)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    assert str(path) in scan.document()["unavailable"]
    with pytest.raises(SuspectError, match="IMMICHMERGE_ROTATION_MODEL") as refused:
        scan.start()
    assert refused.value.status == 503
    assert not scan.running
    assert scan.document()["state"] == "idle"


def test_an_unset_model_path_is_said_and_refuses_the_start(library: Library) -> None:
    environment = RotationEnvironment(None, lambda: library.images)
    scan = RotationScan(user_state(library.config_dir), library.queue, environment, "")
    assert scan.document()["unavailable"] == rotation_scan.UNSET
    with pytest.raises(SuspectError, match="is not set"):
        scan.start()


def test_a_model_file_that_cannot_be_loaded_refuses_the_start(library: Library) -> None:
    def load(_path: Path) -> FakeModel:
        raise RotationModelError("could not be loaded")

    with pytest.raises(SuspectError, match="could not be loaded") as refused:
        library.build(load=load).start()
    assert refused.value.status == 503


def test_a_status_read_asks_immichs_database_nothing(library: Library) -> None:
    library.model.answers = {library.ids[0]: SIDEWAYS}
    library.run()
    library.stub.reads_fail = "down"
    reads = len(library.stub.read_calls)
    assert library.scan.document()["state"] == "finished"
    assert len(library.stub.read_calls) == reads
    assert library.run()["error"] == "down"


def test_a_confidence_at_the_threshold_is_not_proposed(library: Library) -> None:
    library.model.answers = {library.ids[0]: Judgment(90, rotation_model.THRESHOLD)}
    library.run()
    assert library.rows() == {}
    assert library.opinions()[library.ids[0]].detail["above_threshold"] is False


def stored(library: Library, identifier: str, judgment: Judgment, revision: str = rotation_model.REVISION) -> None:
    """Store the model's opinion of a photo with no queue row, as a scan that proposed nothing left it."""
    detail = {**rotation_model.detector(), "revision": revision, "position": position(identifier)}
    opinion = state.Opinion(identifier, "rotation", judgment.turn, judgment.confidence, edits_fingerprint([]), detail)
    state.record_rotation_look(user_state(library.config_dir), opinion, None, set(), state.ChangeMark(0, frozenset()))


def test_stored_opinions_are_proposed_before_any_picture_is_read(library: Library) -> None:
    wanted, unsure, upright, other, edited, fixed, trashed, unjudged = library.ids
    for each in (wanted, edited, fixed, trashed):
        stored(library, each, SIDEWAYS)
    stored(library, unsure, UNSURE)
    stored(library, upright, UPRIGHT)
    stored(library, other, SIDEWAYS, "another")
    library.stub.assets[edited].edits = ROTATE
    library.stub.assets[trashed].trashed = True
    library.journal(fixed, [])
    seen: list[set[str]] = []
    library.model.hook = lambda _asset: seen.append(set(library.rows()))
    document = library.run()
    assert seen[0] == {wanted}
    assert sorted(library.images.fetched) == sorted([other, unjudged])
    assert library.rows() == {wanted: ("rotation", 90, 0.9)}
    assert (document["added"], document["done"], document["total"]) == (1, 2, 2)
    (row,) = state.suspects(user_state(library.config_dir))
    assert row.proposal_fingerprint == edits_fingerprint([])
    assert row.detector_json is not None
    assert library.run()["added"] == 0


def test_stored_opinions_propose_nothing_for_a_photo_with_a_row(library: Library) -> None:
    pending, dismissed = library.ids[:2]
    for each in (pending, dismissed):
        stored(library, each, SIDEWAYS)
    library.queue_photos(pending, dismissed)
    library.queue.dismiss(unedited(dismissed))
    document = library.run()
    assert (document["added"], document["updated"], document["kept"]) == (0, 0, 0)
    assert library.rows() == {pending: ("search", None, None), dismissed: ("search", None, None)}


@pytest.mark.parametrize("answer", ["dismiss", "accept", "apply", "applied"])
def test_an_answer_given_during_the_stored_opinions_phase_is_never_overwritten(
    library: Library, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    target = library.ids[0]
    stored(library, target, SIDEWAYS)
    proposable = Orientation.proposable
    landed: list[str] = []

    def answered_meanwhile(queue: Orientation, asset_ids: list[str]) -> tuple[set[str], set[str], set[str]]:
        found = proposable(queue, asset_ids)
        if not landed:
            landed.append(answer)
            library.queue_photos(target)
            if answer == "dismiss":
                library.queue.dismiss(unedited(target))
            elif answer == "accept":
                library.queue.accept(target, 270, edits_fingerprint([]))
            else:
                library.journal(target, ROTATE, "sent" if answer == "apply" else "verified")
        return found

    monkeypatch.setattr(Orientation, "proposable", answered_meanwhile)
    library.run()
    assert landed == [answer]
    (row,) = state.suspects(user_state(library.config_dir))
    assert row.status == ("dismissed" if answer == "dismiss" else "pending")
    assert row.proposed_turn == (90 if answer == "accept" else None)
    turns = [turn.turn for turn in state.accepted_turns(user_state(library.config_dir))]
    assert turns == ([270] if answer == "accept" else [])
