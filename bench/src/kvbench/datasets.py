"""Download and read the pinned public trajectory dataset."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pyarrow.parquet as pq
from huggingface_hub import hf_hub_download

# name -> (repo id, pinned revision, file in the repo). CC-BY-4.0; see README.md.
DATASETS = {
    "nebius-openhands": (
        "nebius/SWE-rebench-openhands-trajectories",
        "35455389ab51bf5e2306bfd436ef72d0f98bf882",
        "trajectories.parquet",
    ),
}
BATCH_ROWS = 16


def load(name: str, split: str, limit: int, cache_dir: Path) -> Iterator[dict]:
    """Yield up to `limit` rows (dicts) in file order; downloads the pinned revision once."""
    if name not in DATASETS:
        raise ValueError(f"unknown dataset {name!r}; known: {sorted(DATASETS)}")
    if split != "train":
        raise ValueError("the dataset has one split, 'train'")
    if limit <= 0:
        return
    repo_id, revision, filename = DATASETS[name]
    path = hf_hub_download(
        repo_id=repo_id,
        repo_type="dataset",
        revision=revision,
        filename=filename,
        cache_dir=str(cache_dir),
    )
    left = limit
    for batch in pq.ParquetFile(path).iter_batches(batch_size=BATCH_ROWS):
        for row in batch.to_pylist():
            if left <= 0:
                return
            left -= 1
            yield row
