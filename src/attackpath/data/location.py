"""Where datasets live on disk.

Large data never goes in the repo. Every real-data loader reads its root from the
LATERALIS_DATA environment variable (e.g. C:\\lateralis-data or ~/lateralis-data):

    $LATERALIS_DATA/
      raw/<dataset>/         files as downloaded (auth.txt.gz, redteam.txt.gz, ...)
      processed/<dataset>/   day-partitioned Parquet in the common event schema
      snapshots/<dataset>/   aggregated graph snapshots
"""

from __future__ import annotations

import os
from pathlib import Path

ENV = "LATERALIS_DATA"


class DataRootError(RuntimeError):
    pass


def data_root() -> Path:
    """The dataset root from $LATERALIS_DATA. Raises DataRootError if unset or missing."""
    value = os.environ.get(ENV, "").strip()
    if not value:
        raise DataRootError(
            f"{ENV} is not set. Point it at the folder that holds raw/, processed/ and snapshots/, "
            f"e.g.  export {ENV}=~/lateralis-data   (Windows: setx {ENV} C:\\lateralis-data)"
        )
    root = Path(value).expanduser()
    if not root.is_dir():
        raise DataRootError(f"{ENV}={value} does not exist or is not a directory")
    return root


def raw_dir(dataset: str) -> Path:
    return data_root() / "raw" / dataset


def processed_dir(dataset: str) -> Path:
    return data_root() / "processed" / dataset


def snapshots_dir(dataset: str) -> Path:
    return data_root() / "snapshots" / dataset
