"""Models the harness can evaluate: heuristic baselines plus the wrapped Lateralis GNN."""

from __future__ import annotations

from attackpath.eval.baselines.base import HarnessModel
from attackpath.eval.baselines.heuristics import Heuristic
from attackpath.eval.baselines.tgnn import DEFAULT_CHECKPOINT, TGNNModel

HEURISTICS = list(Heuristic.KINDS)
LEARNED = ["tgnn", "tgnn_uncalibrated"]
MODELS = HEURISTICS + LEARNED


def get_model(name: str, checkpoint=DEFAULT_CHECKPOINT) -> HarnessModel:
    if name in HEURISTICS:
        return Heuristic(name)
    if name in LEARNED:
        return TGNNModel(checkpoint, calibrated=name == "tgnn")
    raise KeyError(f"unknown model {name!r}; choose from {MODELS}")
