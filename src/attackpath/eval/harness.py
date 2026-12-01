"""Run one model on one dataset under the protocol and compute every metric.

For each test network the model replays its windows in order. In window t (test period):
  1. detection: every machine-to-machine edge of window t is scored with -link_scores,
     computed from windows < t only; label = the edge carries an attack event
  2. the model observes window t
  3. forecasting: for each attack hop u->v that happens in window t+1, the model's
     next-hop distribution from u (earlier footholds excluded) is ranked
  4. lead time: v's rank from u is also checked in the windows before (up to 24, and not
     before u was compromised); lead = consecutive snapshots v stayed in the top 5 up to
     the prediction

Metrics (eval/metrics.py)
  detection    AP (primary), AUC, FPR@TPR 0.9 / 0.99, precision@10/100/n_attack
  forecasting  Hits@1/5/10, MRR over all candidates (filtered: earlier footholds removed),
               MRR vs 20 historical negatives (u's past destinations, topped up at random),
               MRR vs 20 random negatives (TGB style), lead time in snapshots
  calibration  of the next-hop distributions: ECE (15 equal-mass bins, top-1 confidence),
               multiclass Brier, NLL of the true next machine

Seeds: random baselines and the negative sampling change with the seed. Deterministic models
are replayed once and only the sampling is redone per seed. CIs: bootstrap over attack
events (detection: attack edges resampled, benign kept; forecasting: hops resampled) on the
first seed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from attackpath.eval import metrics as M
from attackpath.eval.baselines.base import HarnessModel, candidates
from attackpath.eval.protocol import Split
from attackpath.graph.builder import TemporalGraph

LEAD_TOP_K = 5
LEAD_MAX = 24
N_NEG = 20
DETECTION_KS = (10, 100)
DETECTION_KEYS = ["ap", "auc", "fpr@tpr0.9", "fpr@tpr0.99", "p@10", "p@100", "p@n_attack"]
FORECAST_KEYS = ["hits@1", "hits@5", "hits@10", "mrr", "mrr_hist", "mrr_rand", "lead_mean", "lead_ge1"]
CALIBRATION_KEYS = ["ece", "brier", "nll"]
# calibration on the later period: hops predicted in the last third of the test window
LATER_FRACTION = 1 / 3
LATER_KEYS = ["later_ece", "later_brier", "later_nll"]
ALL_KEYS = DETECTION_KEYS + FORECAST_KEYS + CALIBRATION_KEYS + LATER_KEYS


@dataclass
class HopOutput:
    graph_id: int
    step: int
    u: int
    v: int
    earlier: list[int]
    probs: np.ndarray
    past_dst: np.ndarray  # bool [Nc]: machines u connected to in windows <= prediction window
    lead: int
    window: int = 0  # prediction window


@dataclass
class GraphOutput:
    det_scores: np.ndarray
    det_labels: np.ndarray
    hops: list[HopOutput] = field(default_factory=list)


def first_window(model: HarnessModel, split: Split) -> int:
    return 0 if model.context is None else max(0, split.test_windows.start - model.context)


def replay(model: HarnessModel, g: TemporalGraph, split: Split, seed: int) -> GraphOutput:
    start, end = split.test_windows.start, split.test_windows.stop
    first = first_window(model, split)
    scorer = model.start(g, seed, first)
    n = g.num_computers

    hops = []  # (step, u, v, prediction window, earlier footholds, lead windows)
    path, wins = g.attack_path or [], g.attack_hop_windows or []
    for k in range(1, len(path)):
        pred = wins[k - 1] - 1
        if not start <= pred + 1 < end:
            continue
        lo = max(first, pred - LEAD_MAX + 1, wins[k - 2] if k >= 2 else 0)
        hops.append((k, path[k - 1], path[k], pred, path[: k - 1], range(min(lo, pred), pred + 1)))
    queries: dict[int, list[int]] = {}
    for i, h in enumerate(hops):
        for t in h[5]:
            queries.setdefault(t, []).append(i)

    past = np.zeros((n, n), dtype=bool)
    m = (g.c2c.t < first).numpy()
    past[g.c2c.src.numpy()[m], g.c2c.dst.numpy()[m]] = True

    scores, labels = [], []
    in_top: dict[int, dict[int, bool]] = {i: {} for i in range(len(hops))}
    out = GraphOutput(np.empty(0), np.empty(0, bool))
    for t in range(first, end):
        ei, _, atk = g.c2c.at(t)
        if t >= start and ei.shape[1]:
            scores.append(-np.asarray(scorer.link_scores(ei), float))
            labels.append(atk.numpy())
        scorer.observe(t)
        past[ei[0].numpy(), ei[1].numpy()] = True
        for i in queries.get(t, []):
            k, u, v, pred, earlier, _ = hops[i]
            p = np.asarray(scorer.hop_probs(u, earlier), float)
            cand = np.flatnonzero(candidates(n, u, earlier))
            greater, equal = M.rank_position(p, v, cand)
            in_top[i][t] = M.expected_hits(greater, equal, LEAD_TOP_K) >= 0.5
            if t == pred:
                out.hops.append(HopOutput(g.graph_id, k, u, v, list(earlier), p, past[u].copy(), 0, pred))
    for i, h in enumerate(hops):
        lead = 0
        for t in reversed(h[5]):
            if not in_top[i].get(t, False):
                break
            lead += 1
        for ho in out.hops:
            if ho.graph_id == g.graph_id and ho.step == h[0]:
                ho.lead = lead
    out.det_scores = np.concatenate(scores) if scores else np.empty(0)
    out.det_labels = np.concatenate(labels) if labels else np.empty(0, bool)
    return out


def hop_records(hops: list[HopOutput], seed: int) -> dict[str, np.ndarray]:
    """Per-hop metric columns. Only the negative sampling depends on the seed."""
    rng = np.random.default_rng([seed, 7])
    cols = {k: [] for k in ["hits@1", "hits@5", "hits@10", "mrr", "mrr_hist", "mrr_rand",
                            "lead_mean", "lead_ge1", "brier", "nll", "conf", "correct"]}

    def rr_vs(p, v, neg):
        return M.expected_rr(int((p[neg] > p[v]).sum()), 1 + int((p[neg] == p[v]).sum()))

    for h in hops:
        p, v = h.probs, h.v
        cand = np.flatnonzero(candidates(len(p), h.u, h.earlier))
        greater, equal = M.rank_position(p, v, cand)
        others = cand[cand != v]
        hist = others[h.past_dst[others]]
        neg_h = rng.choice(hist, min(N_NEG, len(hist)), replace=False) if len(hist) else hist
        if len(neg_h) < N_NEG:
            rest = np.setdiff1d(others, neg_h)
            neg_h = np.r_[neg_h, rng.choice(rest, min(N_NEG - len(neg_h), len(rest)), replace=False)].astype(int)
        neg_r = rng.choice(others, min(N_NEG, len(others)), replace=False)
        h1 = M.expected_hits(greater, equal, 1)
        cols["hits@1"].append(h1)
        cols["hits@5"].append(M.expected_hits(greater, equal, 5))
        cols["hits@10"].append(M.expected_hits(greater, equal, 10))
        cols["mrr"].append(M.expected_rr(greater, equal))
        cols["mrr_hist"].append(rr_vs(p, v, neg_h))
        cols["mrr_rand"].append(rr_vs(p, v, neg_r))
        cols["lead_mean"].append(float(h.lead))
        cols["lead_ge1"].append(float(h.lead >= 1))
        cols["brier"].append(M.multiclass_brier(p, v))
        cols["nll"].append(float(-np.log(max(p[v], 1e-12))))
        cols["conf"].append(float(p[cand].max()))
        cols["correct"].append(h1)
        cols.setdefault("window", []).append(h.window)
    cols.setdefault("window", [])
    return {k: np.asarray(x, float) for k, x in cols.items()}


def later_start(split: Split) -> int:
    w = split.test_windows
    return w.start + int(round((1 - LATER_FRACTION) * len(w)))


def summarize(outputs: list[GraphOutput], seed: int, n_boot: int = 1000, with_ci: bool = True,
              later_from: int | None = None) -> dict:
    scores = np.concatenate([o.det_scores for o in outputs])
    labels = np.concatenate([o.det_labels for o in outputs]).astype(bool)
    hops = [h for o in outputs for h in o.hops]
    rec = hop_records(hops, seed)

    values = M.detection_metrics(scores, labels, DETECTION_KS)
    for k in FORECAST_KEYS + ["brier", "nll"]:
        values[k] = float(rec[k].mean()) if len(rec[k]) else float("nan")
    values["ece"] = M.ece_equal_mass(rec["conf"], rec["correct"])
    late = rec["window"] >= later_from if later_from is not None else np.zeros(len(hops), bool)
    nan = float("nan")
    values["later_ece"] = M.ece_equal_mass(rec["conf"][late], rec["correct"][late]) if late.any() else nan
    values["later_brier"] = float(rec["brier"][late].mean()) if late.any() else nan
    values["later_nll"] = float(rec["nll"][late].mean()) if late.any() else nan

    res = {
        "values": values,
        "counts": {"detection_items": int(len(scores)), "attack_items": int(labels.sum()), "hops": len(hops),
                   "later_hops": int(late.sum()), "later_from_window": later_from},
        "per_hop": {"keys": [[h.graph_id, h.step] for h in hops], "rr": rec["mrr"].tolist(),
                    "hits1": rec["hits@1"].tolist()},
    }
    if with_ci:
        ci = M.bootstrap_detection(scores, labels, n_boot, seed)
        means = {k: rec[k] for k in FORECAST_KEYS + ["brier", "nll"]}
        ci.update(M.bootstrap_means(means, n_boot, seed,
                                    extra={"ece": lambda d: M.ece_equal_mass(rec["conf"][d], rec["correct"][d])}))
        if late.sum() > 1:
            li = np.flatnonzero(late)
            ci.update({f"later_{k}": v for k, v in M.bootstrap_means(
                {"brier": rec["brier"][li], "nll": rec["nll"][li]}, n_boot, seed,
                extra={"ece": lambda d: M.ece_equal_mass(rec["conf"][li][d], rec["correct"][li][d])}).items()})
        res["ci95"] = ci
        res["reliability"] = M.reliability_bins(rec["conf"], rec["correct"])
    return res


def evaluate(model: HarnessModel, graphs: list[TemporalGraph], split: Split, seeds: list[int],
             n_boot: int = 1000, verbose: bool = False, model_for_seed=None) -> dict:
    """Run `model` on the split's test networks for every seed and aggregate.

    model_for_seed(seed) -> HarnessModel gives a different (retrained) model per seed; the
    seed spread then reflects retraining, not only sampling."""
    say = print if verbose else (lambda *a, **k: None)
    test_ids = set(split.test_graphs)
    test = [g for g in graphs if g.graph_id in test_ids]
    per_seed, outputs = [], None
    for i, seed in enumerate(seeds):
        m = model_for_seed(seed) if model_for_seed else model
        if outputs is None or not m.deterministic or model_for_seed:
            m.prepare()
            outputs = [replay(m, g, split, seed) for g in test]
            say(f"  {m.name}: replayed {len(test)} test networks (seed {seed})")
        per_seed.append(summarize(outputs, seed, n_boot, with_ci=i == 0, later_from=later_start(split)))
    agg = {}
    for k in ALL_KEYS:
        xs = np.array([s["values"][k] for s in per_seed], float)
        agg[k] = {"mean": float(np.nanmean(xs)), "std": float(np.nanstd(xs)) if len(xs) > 1 else 0.0,
                  "ci95": per_seed[0].get("ci95", {}).get(k)}
    keys = per_seed[0]["per_hop"]["keys"]
    return {
        "metrics": agg,
        "per_seed": [{"seed": s, **r["values"]} for s, r in zip(seeds, per_seed)],
        "counts": per_seed[0]["counts"],
        "reliability": per_seed[0].get("reliability", []),
        # per attack hop, averaged over seeds: for paired comparisons between models
        "per_hop": {"keys": keys,
                    "rr": np.mean([r["per_hop"]["rr"] for r in per_seed], axis=0).tolist(),
                    "hits1": np.mean([r["per_hop"]["hits1"] for r in per_seed], axis=0).tolist()},
    }
