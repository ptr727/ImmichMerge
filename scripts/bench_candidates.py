"""Time the candidate engine on the large synthetic corpus.

Run it as `uv run python scripts/bench_candidates.py`. It is a measurement script, not a test, so pytest does not
collect it. It runs on Linux and macOS. On Windows the `resource` module is absent, so the "rss MB" column shows
"n/a". The targets are under 5 s for the 2,000-face anchor and under 20 s for the 36,000-face anchor.
"""

import argparse
import sys
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

from immich_merge import interrupt
from immich_merge.candidates import DEFAULT_BUDGET, DEFAULT_MAX_EXEMPLARS, CandidateEngine
from immich_merge.face_store import FaceStore, FixtureSource

# The corpus generator is test code, kept under tests/ so the package and the image never ship it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
import synthetic

if sys.platform != "win32":
    import resource
else:
    resource = None

TARGETS = {0: 20.0, 1: 5.0}


def peak_rss_mb() -> float | None:
    """Return peak RSS in MiB, or None without `resource`. ru_maxrss counts bytes on macOS and KiB elsewhere."""
    if resource is None:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cap", type=float, default=0.6)
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET)
    parser.add_argument("--max-exemplars", type=int, default=DEFAULT_MAX_EXEMPLARS)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--name-everyone", action="store_true", help="name every person, the most the warning compares")
    args = parser.parse_args()

    started = time.perf_counter()
    corpus = synthetic.large(args.seed)
    print(f"generate corpus: {time.perf_counter() - started:.1f} s")
    assignments = corpus.assignments
    if args.name_everyone:
        people = [replace(person, name=person.name or person.id) for person in assignments.people]
        assignments = replace(assignments, people=people)
    source = FixtureSource(corpus.faces, assignments)
    started = time.perf_counter()
    store = FaceStore.from_source(source)
    load_seconds = time.perf_counter() - started
    print(
        f"store load: {load_seconds:.2f} s, {len(store.face_ids)} faces, {len(store.people)} people, "
        f"{int((store.face_person < 0).sum())} loose, dimension {store.dimension}, "
        f"{sum(person.name is not None for person in store.people)} people named"
    )
    engine = CandidateEngine(store, budget=args.budget, max_exemplars=args.max_exemplars)
    columns = ("anchor faces", "method", "survivors", "candidates", "seconds", "target", "rss MB")
    print(" ".join(f"{name:>12}" for name in columns))
    for identity in (1, 0):
        # The identity's person with the most faces is the anchor, as in the browser's anchor picker.
        person_row = store.person_index[corpus.largest_person[identity]]
        result = engine.search(corpus.largest_person[identity], args.cap)
        rss = peak_rss_mb()
        rss_text = "n/a" if rss is None else f"{rss:.0f}"
        print(
            f"{int(store.person_face_counts[person_row]):>12} {result.method:>12} {result.survivors:>12} "
            f"{len(result.candidates):>12} {result.seconds:>12.2f} {TARGETS[identity]:>12.0f} {rss_text:>12}"
        )
    print(f"numpy {np.__version__}, cap {args.cap}, budget {args.budget:g}, max exemplars {args.max_exemplars}")
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "bench_candidates"))
