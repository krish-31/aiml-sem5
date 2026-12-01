"""The interface every model and baseline implements for the harness.

    model = SomeModel(...)
    scorer = model.start(g, seed, first_window)   # history before first_window already loaded
    for t in windows:
        scorer.link_scores(pairs)   # how expected is each pair in window t (uses windows < t only)
        scorer.observe(t)           # now take in window t
        scorer.hop_probs(u, exclude)  # attacker on u after window t: P(next machine)

Detection uses -link_scores as the anomaly score. Forecasting ranks hop_probs.
"""

from __future__ import annotations

import numpy as np
import torch

from attackpath.graph.builder import TemporalGraph


class Scorer:
    def observe(self, t: int) -> None:
        raise NotImplementedError

    def link_scores(self, pairs: torch.Tensor) -> np.ndarray:
        """[2, E] computer pairs -> [E] scores, higher = more expected in the next window."""
        raise NotImplementedError

    def hop_probs(self, u: int, exclude: list[int]) -> np.ndarray:
        """[Nc] probabilities of the attacker's next machine from u; 0 on u and `exclude`."""
        raise NotImplementedError


class HarnessModel:
    name: str = ""
    # windows of history the model replays before the test period (None = all of it)
    context: int | None = None
    # same outputs for every seed (only the harness's own sampling changes)
    deterministic: bool = True

    def prepare(self) -> None:
        """Load weights etc. once, before the first start(); may set `context`."""

    def start(self, g: TemporalGraph, seed: int, first_window: int) -> Scorer:
        raise NotImplementedError

    def describe(self) -> dict:
        return {"name": self.name}


def candidates(n: int, u: int, exclude: list[int]) -> np.ndarray:
    """Bool mask of machines the attacker can move to next."""
    m = np.ones(n, dtype=bool)
    m[u] = False
    if exclude:
        m[list(exclude)] = False
    return m


def scores_to_probs(scores: np.ndarray, cand: np.ndarray, smoothing: float = 1e-3) -> np.ndarray:
    """Non-negative scores -> probabilities over candidates. Scores are scaled to [0, 1] and a small
    `smoothing` mass is added so unseen candidates keep a non-zero probability (finite NLL).
    All-zero scores give a uniform distribution."""
    p = np.zeros(len(scores))
    s = np.clip(np.asarray(scores, float)[cand], 0, None)
    top = s.max() if len(s) else 0.0
    s = (s / top if top > 0 else s) + smoothing
    p[cand] = s / s.sum()
    return p
