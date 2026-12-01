"""Heuristic baselines. None of them learn; their few settings are fixed in advance and never
tuned on attack events.

    random                  random link scores; uniform next hop
    edgebank_inf            EdgeBank (Poursafaei et al., 2022): a pair is expected iff it was ever seen
    edgebank_tw             EdgeBank, time window: seen within the last `window` snapshots (default 24)
    recency                 1 / (1 + snapshots since the pair was last seen); 0 if never
    frequency               log(1 + times the pair was seen)
    degree                  preferential attachment: log(1 + out-events of u) + log(1 + in-events of v);
                            next hop proportional to v's in-events
    historical_destination  next hop: how often v was a destination of ANY foothold (u and earlier ones);
                            for link/detection scoring it reduces to `frequency`
    rule                    the existing hand-written rule from eval/evaluate.py: shared users
                            (stealable credentials) x2 + past contact

Turning scores into next-hop probabilities: see base.scores_to_probs.
"""

from __future__ import annotations

import numpy as np
import torch

from attackpath.eval.baselines.base import HarnessModel, Scorer, candidates, scores_to_probs
from attackpath.eval.evaluate import heuristic_matrix
from attackpath.graph.builder import TemporalGraph
from attackpath.models.tgnn import History


class CountScorer(Scorer):
    """Keeps per-pair counts and last-seen windows of machine-to-machine traffic."""

    def __init__(self, g: TemporalGraph, first_window: int, kind: str, rng: np.random.Generator, window: int = 24):
        n = g.num_computers
        self.g, self.kind, self.rng, self.window = g, kind, rng, window
        self.count = np.zeros((n, n))
        self.last = np.full((n, n), -np.inf)
        self.now = -1  # last observed window
        for t in range(first_window):
            self.observe(t)

    def observe(self, t: int) -> None:
        ei, cnt, _ = self.g.c2c.at(t)
        s, d = ei[0].numpy(), ei[1].numpy()
        np.add.at(self.count, (s, d), cnt.numpy())
        self.last[s, d] = t
        self.now = t

    def _matrix_rows(self, u: np.ndarray, v: np.ndarray) -> np.ndarray:
        k = self.kind
        if k == "random":
            return self.rng.random(len(u))
        if k == "edgebank_inf":
            return (self.count[u, v] > 0).astype(float)
        if k == "edgebank_tw":
            return (self.now - self.last[u, v] < self.window).astype(float)
        if k == "recency":
            age = self.now - self.last[u, v]
            return np.where(np.isfinite(age), 1.0 / (1.0 + age), 0.0)
        if k in ("frequency", "historical_destination"):
            return np.log1p(self.count[u, v])
        if k == "degree":
            return np.log1p(self.count.sum(1)[u]) + np.log1p(self.count.sum(0)[v])
        raise KeyError(k)

    def link_scores(self, pairs: torch.Tensor) -> np.ndarray:
        return self._matrix_rows(pairs[0].numpy(), pairs[1].numpy())

    def hop_probs(self, u: int, exclude: list[int]) -> np.ndarray:
        n = self.count.shape[0]
        cand = candidates(n, u, exclude)
        if self.kind == "random":
            return scores_to_probs(np.zeros(n), cand)
        if self.kind == "degree":
            s = self.count.sum(0)
        elif self.kind == "historical_destination":
            s = self.count[[u, *exclude]].sum(0)
        else:
            s = self._matrix_rows(np.full(n, u), np.arange(n))
        return scores_to_probs(s, cand)


class RuleScorer(Scorer):
    """Wraps eval/evaluate.py's heuristic_matrix (shared users + past contact)."""

    def __init__(self, g: TemporalGraph, first_window: int):
        self.g = g
        self.hist = History(g, upto=first_window)
        self._pf = None

    def observe(self, t: int) -> None:
        self.hist.add(t)
        self._pf = None

    @property
    def pf(self) -> torch.Tensor:
        if self._pf is None:
            self._pf = self.hist.pair_features()
        return self._pf

    def link_scores(self, pairs: torch.Tensor) -> np.ndarray:
        pf = self.pf[pairs[0], pairs[1]]
        return (2.0 * pf[:, 2] + pf[:, 0]).numpy()

    def hop_probs(self, u: int, exclude: list[int]) -> np.ndarray:
        P = heuristic_matrix(self.pf, [*exclude, u])
        return P[u].double().numpy()


class Heuristic(HarnessModel):
    KINDS = ("random", "edgebank_inf", "edgebank_tw", "recency", "frequency", "degree", "historical_destination", "rule")

    def __init__(self, kind: str, window: int = 24):
        if kind not in self.KINDS:
            raise KeyError(kind)
        self.name, self.kind, self.window = kind, kind, window
        self.deterministic = kind != "random"

    def start(self, g: TemporalGraph, seed: int, first_window: int) -> Scorer:
        if self.kind == "rule":
            return RuleScorer(g, first_window)
        rng = np.random.default_rng([seed, g.graph_id])
        return CountScorer(g, first_window, self.kind, rng, self.window)

    def describe(self) -> dict:
        d = {"name": self.name, "type": "heuristic"}
        if self.kind == "edgebank_tw":
            d["window"] = self.window
        return d
