"""Evaluation protocol: datasets, splits and the rules every model and baseline follows.

Datasets plug in through one interface (`Dataset`):

    synthetic        data/processed/synthetic.pt         300 networks, 7 days, hourly snapshots
    synthetic_india  data/processed/synthetic_india.pt   the same networks renamed (data/india.py)
    synthetic_shift  data/processed/synthetic_shift.pt   independent held-out networks, shifted settings
    lanl             $LATERALIS_DATA/processed/lanl.pt   config only: auth data not downloaded
    lab              $LATERALIS_DATA/processed/lab.pt    config only: produced in Stages 4-5

Splits (`Split`):

  * Time. Windows [0, train_end) form the training window; its last 5% of windows plus
    5% of its machine-to-machine edges (masked) are the validation set; windows
    [train_end, T) are the test period. The training window must be free of attack
    events, so nothing is ever tuned on them (checked, raises LeakageError).
  * Networks (synthetic only). Synthetic data has many independent networks. The test
    period is scored only on held-out networks (`split_graphs(seed=0)`, the same 45 the
    existing checkpoint never trained on). A time-only split would score the model on
    networks whose test period it trained on.

  synthetic: train_end = 48 h (the generator's 2-day attack-free warm-up).
  lanl:      train_end = 41 h, single network, test = the rest of the 58 days (config only).

Streaming rule (enforced by eval/harness.py): a score for anything in window t uses only
windows < t.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

import torch

from attackpath.graph.builder import TemporalGraph, load_graphs, split_graphs

ROOT = Path(__file__).resolve().parents[3]
HOUR = 3_600


class LeakageError(ValueError):
    """An attack event falls inside the training or validation window."""


@dataclass
class Split:
    train_graphs: list[int]  # graph ids
    val_graphs: list[int]
    test_graphs: list[int]
    train_windows: range
    val_windows: range
    test_windows: range
    val_masked: dict[int, torch.Tensor] = field(default_factory=dict)  # graph id -> bool mask over g.c2c edges
    description: str = ""

    @property
    def train_end(self) -> int:
        return self.val_windows.stop

    def summary(self) -> dict:
        r = lambda x: [x.start, x.stop]
        return {
            "train_graphs": len(self.train_graphs),
            "val_graphs": len(self.val_graphs),
            "test_graphs": len(self.test_graphs),
            "train_windows": r(self.train_windows),
            "val_windows": r(self.val_windows),
            "test_windows": r(self.test_windows),
            "val_masked_edges": int(sum(int(m.sum()) for m in self.val_masked.values())),
            "description": self.description,
        }


def time_windows(num_windows: int, train_end: int, val_frac: float = 0.05) -> tuple[range, range, range]:
    """train / val / test window ranges. Val is the last `val_frac` of [0, train_end) (at least 1)."""
    if not 0 < train_end < num_windows:
        raise ValueError(f"train_end {train_end} must be inside (0, {num_windows})")
    n_val = max(1, math.ceil(val_frac * train_end))
    return range(0, train_end - n_val), range(train_end - n_val, train_end), range(train_end, num_windows)


def mask_edges(g: TemporalGraph, windows: range, frac: float = 0.05, seed: int = 0) -> torch.Tensor:
    """Bool mask over g.c2c edges: a random `frac` of the edges whose window is in `windows`."""
    inside = torch.nonzero((g.c2c.t >= windows.start) & (g.c2c.t < windows.stop)).flatten()
    n = round(frac * len(inside))
    gen = torch.Generator().manual_seed(seed * 1_000_003 + g.graph_id)
    pick = inside[torch.randperm(len(inside), generator=gen)[:n]]
    mask = torch.zeros(len(g.c2c.t), dtype=torch.bool)
    mask[pick] = True
    return mask


def check_no_attacks(g: TemporalGraph, end: int) -> None:
    """Raise LeakageError if any attack edge or hop happens before window `end`."""
    for name, stream in (("c2c", g.c2c), ("u2c", g.u2c)):
        if bool((stream.attack & (stream.t < end)).any()):
            raise LeakageError(f"graph {g.graph_id}: attack {name} edge before window {end} (train/val window)")
    if g.attack_hop_windows and min(g.attack_hop_windows) < end:
        raise LeakageError(f"graph {g.graph_id}: attack hop in window {min(g.attack_hop_windows)} < {end}")


# ------------------------------------------------------------------------------ datasets


class Dataset:
    name: str = ""
    description: str = ""

    def available(self) -> tuple[bool, str]:
        raise NotImplementedError

    def load(self) -> list[TemporalGraph]:
        raise NotImplementedError

    def split(self, graphs: list[TemporalGraph], seed: int = 0) -> Split:
        raise NotImplementedError

    def info(self) -> dict:
        ok, reason = self.available()
        return {"name": self.name, "description": self.description, "available": ok, "reason": reason}


class SyntheticDataset(Dataset):
    """Many small networks: network split for the learned model + time split inside each network."""

    def __init__(self, name: str, path: str | Path, description: str, train_hours: float = 48.0,
                 val_frac: float = 0.05, mask_frac: float = 0.05, test_all: bool = False, note: str = ""):
        self.name, self.path, self.description = name, Path(path), description
        self.train_hours, self.val_frac, self.mask_frac = train_hours, val_frac, mask_frac
        self.test_all = test_all  # every network is a test network (never trained on)
        self.note = note

    def with_path(self, path: str | Path) -> "SyntheticDataset":
        """Same dataset and protocol, different graph file (e.g. another snapshot size)."""
        return SyntheticDataset(self.name, path, self.description, self.train_hours, self.val_frac,
                                self.mask_frac, self.test_all, self.note)

    def available(self) -> tuple[bool, str]:
        if self.path.exists():
            return True, ""
        return False, f"{self.path} not found (python -m attackpath.graph.builder ...)"

    def load(self) -> list[TemporalGraph]:
        return load_graphs(self.path)

    def split(self, graphs: list[TemporalGraph], seed: int = 0) -> Split:
        if self.test_all:
            tr, va, te = [], [], list(graphs)
        else:
            tr, va, te = split_graphs(graphs, seed=0)  # fixed: the checkpoints were trained on this split
        g0 = graphs[0]
        train_end = int(self.train_hours * HOUR) // g0.window
        if any(g.num_windows != g0.num_windows or g.window != g0.window for g in graphs):
            raise ValueError("synthetic networks must share window size and length")
        trw, vaw, tew = time_windows(g0.num_windows, train_end, self.val_frac)
        for g in graphs:
            check_no_attacks(g, train_end)
        return Split(
            train_graphs=[g.graph_id for g in tr],
            val_graphs=[g.graph_id for g in va],
            test_graphs=[g.graph_id for g in te],
            train_windows=trw,
            val_windows=vaw,
            test_windows=tew,
            val_masked={g.graph_id: mask_edges(g, trw, self.mask_frac, seed) for g in graphs},
            description=(
                ("all networks are test networks (never trained on)" if self.test_all
                 else "networks 70/15/15 (split_graphs seed 0)") + "; per network: train windows {trw.start}-{trw.stop - 1}, "
                f"val windows {vaw.start}-{vaw.stop - 1} + {self.mask_frac:.0%} masked train edges, "
                f"test windows {tew.start}-{tew.stop - 1}; scored on test networks only"
            ),
        )


class UnavailableDataset(Dataset):
    """A dataset whose protocol is configured but whose data is not on this machine."""

    def __init__(self, name: str, filename: str, description: str, reason: str, config: dict):
        self.name, self.filename, self.description, self.reason, self.config = name, filename, description, reason, config

    def path(self) -> Path | None:
        root = os.environ.get("LATERALIS_DATA", "").strip()
        return Path(root).expanduser() / "processed" / self.filename if root else None

    def available(self) -> tuple[bool, str]:
        p = self.path()
        if p is not None and p.exists():
            # the loader and protocol exist on paper only; refuse rather than produce unchecked numbers
            return False, f"{p} exists, but the {self.name} protocol is not implemented yet: {self.reason}"
        return False, f"data not available: {self.reason}"

    def info(self) -> dict:
        return {**super().info(), "config": self.config}


DATASETS: dict[str, Dataset] = {
    "synthetic": SyntheticDataset(
        "synthetic", ROOT / "data" / "processed" / "synthetic.pt",
        "Synthetic company networks, one injected 3-6 hop attack each (data/synthetic.py)",
    ),
    "synthetic_india": SyntheticDataset(
        "synthetic_india", ROOT / "data" / "processed" / "synthetic_india.pt",
        "The synthetic networks renamed as an Indian enterprise (data/india.py); same structure and split",
        note="relabelled copy of synthetic: identical structure, so not independent evidence",
    ),
    "synthetic_shift": SyntheticDataset(
        "synthetic_shift", ROOT / "data" / "processed" / "synthetic_shift.pt",
        "Independent held-out networks: other generator seed and shifted settings (eval/stage2.py SHIFT_CONFIG)",
        test_all=True,
        note="independent: never trained on; larger networks, longer attacks, more background traffic",
    ),
    "lanl": UnavailableDataset(
        "lanl", "lanl.pt", "LANL 2015 authentication events (Phase 1 pipeline)",
        "only redteam.txt.gz is downloaded (749 events, days 1-29); auth.txt.gz is needed (see docs/BUILD_PLAN.md)",
        {"split": "time", "train_hours": 41, "test": "rest of the 58 days, including benign days 31-58",
         "val": "last 5% of training snapshots + 5% masked edges", "policy": "larroche"},
    ),
    "lab": UnavailableDataset(
        "lab", "lab.pt", "Docker attack-lab campaigns",
        "lab telemetry is produced in Stages 4-5 (docs/BUILD_PLAN.md)",
        {"split": "whole campaign profiles and one topology held out (Stage 5)"},
    ),
}


def get_dataset(name: str) -> Dataset:
    if name not in DATASETS:
        raise KeyError(f"unknown dataset {name!r}; choose from {sorted(DATASETS)}")
    return DATASETS[name]
