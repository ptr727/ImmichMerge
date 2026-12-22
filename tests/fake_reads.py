"""The stored embedding reads, faked for the tests and the stub."""

import hashlib
from collections.abc import Callable, Generator, Sequence

import numpy as np
from numpy.typing import NDArray

from immich_merge.immich_schema import SMART_SEARCH_GRANTED
from immich_merge.postgres_source import EmbeddingChunk


class FakeReads:
    """The database read: stored embeddings by asset, answered as the Postgres reads answer them.

    `seeds` holds the seed of each sample, and `on_stream` is called as a stream begins.
    """

    def __init__(self, stored: dict[str, NDArray[np.float32]], table: str = SMART_SEARCH_GRANTED) -> None:
        self.stored = stored
        self.table = table
        self.edited_ids: set[str] = set()
        self.seeds: list[int | str] = []
        self.on_stream: Callable[[], None] = lambda: None

    def smart_search_state(self) -> str:
        return self.table

    def count(self) -> int:
        return len(self.stored)

    def edited(self, asset_ids: Sequence[str]) -> set[str]:
        return self.edited_ids & set(asset_ids)

    def sample(self, size: int, seed: int | str = 0) -> list[str]:
        self.seeds.append(seed)
        ordered = sorted(self.stored, key=lambda asset: hashlib.md5(f"{asset}{seed}".encode()).hexdigest())
        return ordered[:size]

    def read(self, asset_ids: Sequence[str]) -> EmbeddingChunk:
        ids = [asset for asset in asset_ids if asset in self.stored]
        if not ids:
            return EmbeddingChunk([], np.zeros((0, 0), dtype=np.float32))
        return EmbeddingChunk(ids, np.stack([self.stored[asset] for asset in ids]))

    def stream(self, rows: int) -> Generator[EmbeddingChunk]:
        self.on_stream()
        ids = sorted(self.stored)
        for start in range(0, len(ids), rows):
            chunk = ids[start : start + rows]
            yield EmbeddingChunk(chunk, np.stack([self.stored[asset] for asset in chunk]))
