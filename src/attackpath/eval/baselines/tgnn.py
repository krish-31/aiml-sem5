"""The existing GAT + GRU model (models/tgnn.py) behind the harness interface. No retraining:
it loads a checkpoint trained by models/train.py on the synthetic training networks.

    tgnn               hop probabilities with the checkpoint's validation-fitted temperature
    tgnn_uncalibrated  the same with temperature 1 (before calibration)

The replay starts `context` windows (the checkpoint's training context, 24) before the test
period, as in training; pair features still include all earlier history.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import torch

from attackpath.eval.baselines.base import HarnessModel, Scorer, candidates
from attackpath.graph.builder import TemporalGraph
from attackpath.models.tgnn import History, TemporalGNN, load_model

DEFAULT_CHECKPOINT = Path(__file__).resolve().parents[4] / "checkpoints" / "tgnn.pt"


class GNNScorer(Scorer):
    def __init__(self, model: TemporalGNN, g: TemporalGraph, first_window: int, temperature: float):
        self.model, self.g, self.T = model, g, temperature
        self.hist = History(g, upto=first_window)
        self.state = model.init_state(g)
        self._pf = None

    @torch.no_grad()
    def observe(self, t: int) -> None:
        self.state = self.model.step(self.g.snapshot(t), self.state)
        self.hist.add(t)
        self._pf = None

    @property
    def pf(self) -> torch.Tensor:
        if self._pf is None:
            self._pf = self.hist.pair_features()
        return self._pf

    @torch.no_grad()
    def link_scores(self, pairs: torch.Tensor) -> np.ndarray:
        return self.model.link_logits(self.state["computer"], pairs, self.pf).double().numpy()

    @torch.no_grad()
    def hop_probs(self, u: int, exclude: list[int]) -> np.ndarray:
        logits = self.model.hop_logits(self.state["computer"], u, self.pf, exclude=list(exclude))
        p = torch.softmax(logits.double() / self.T, dim=0).numpy()
        p[~candidates(len(p), u, exclude)] = 0.0
        return p


class TGNNModel(HarnessModel):
    deterministic = True

    def __init__(self, checkpoint: str | Path = DEFAULT_CHECKPOINT, calibrated: bool = True, name: str | None = None):
        self.checkpoint = Path(checkpoint)
        self.calibrated = calibrated
        self.name = name or ("tgnn" if calibrated else "tgnn_uncalibrated")
        self.model: TemporalGNN | None = None

    def prepare(self) -> None:
        self._load()

    def _load(self) -> None:
        if self.model is None:
            if not self.checkpoint.exists():
                raise FileNotFoundError(f"checkpoint {self.checkpoint} not found (python -m attackpath.models.train)")
            self.model, ckpt = load_model(self.checkpoint)
            self.context = int(ckpt.get("context", 24))
            self.temperature = float(ckpt.get("temperatures", {}).get("hop", 1.0)) if self.calibrated else 1.0

    def start(self, g: TemporalGraph, seed: int, first_window: int) -> Scorer:
        self._load()
        return GNNScorer(self.model, g, first_window, self.temperature)

    def describe(self) -> dict:
        self._load()
        return {"name": self.name, "type": getattr(self.model, "ARCH", "tgnn"), "config": self.model.config,
                "checkpoint": str(self.checkpoint),
                "hop_temperature": self.temperature, "context": self.context, "retrained": False}
