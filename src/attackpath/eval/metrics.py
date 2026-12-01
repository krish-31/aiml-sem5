"""Metrics and temperature scaling shared by training and evaluation."""

from __future__ import annotations

import numpy as np
import torch
import torch.nn.functional as F
from sklearn.metrics import average_precision_score, roc_auc_score


def binary_ece(probs: np.ndarray, labels: np.ndarray, bins: int = 15) -> float:
    """Expected calibration error for yes/no predictions: |predicted rate − actual rate|, averaged over bins."""
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(probs, edges) - 1, 0, bins - 1)
    ece = 0.0
    for b in range(bins):
        m = idx == b
        if m.any():
            ece += m.mean() * abs(probs[m].mean() - labels[m].mean())
    return float(ece)


def top1_ece(probs: torch.Tensor, targets: torch.Tensor, bins: int = 15) -> float:
    """Multiclass ECE: confidence of the top choice vs how often the top choice is right."""
    conf, pred = probs.max(dim=1)
    return binary_ece(conf.numpy(), (pred == targets).float().numpy(), bins)


def link_metrics(logits: torch.Tensor, labels: torch.Tensor, temperature: float = 1.0) -> dict:
    p = torch.sigmoid(logits / temperature).numpy()
    y = labels.numpy()
    return {
        "auc": float(roc_auc_score(y, p)),
        "ap": float(average_precision_score(y, p)),
        "ece": binary_ece(p, y),
        "brier": float(np.mean((p - y) ** 2)),
    }


def hop_metrics(logits: list[torch.Tensor], targets: list[int], temperature: float = 1.0) -> dict:
    """Next-hop ranking quality. Graphs have different sizes, so each example is handled on its own."""
    hit = {1: [], 3: [], 5: []}
    rr, nll, conf, correct = [], [], [], []
    for lg, t in zip(logits, targets):
        p = torch.softmax(lg / temperature, dim=0)
        # ties are broken at random: expected hit rate, not a lucky "rank 1"
        greater = int((p > p[t]).sum())
        equal = int((p == p[t]).sum())
        for k in hit:
            hit[k].append(min(1.0, max(0.0, (k - greater) / equal)))
        rr.append(float(np.mean([1 / (greater + i) for i in range(1, equal + 1)])))
        nll.append(float(-torch.log(p[t].clamp_min(1e-12))))
        conf.append(float(p.max()))
        correct.append(hit[1][-1])
    return {
        "top1": float(np.mean(hit[1])),
        "top3": float(np.mean(hit[3])),
        "top5": float(np.mean(hit[5])),
        "mrr": float(np.mean(rr)),
        "nll": float(np.mean(nll)),
        "ece": binary_ece(np.array(conf), np.array(correct)),
        "n": len(rr),
    }


def fit_temperature(loss_fn, init: float = 1.0) -> float:
    """Find T > 0 minimizing loss_fn(T) on the validation set (Guo et al., 2017)."""
    log_t = torch.tensor([float(np.log(init))], requires_grad=True)
    opt = torch.optim.LBFGS([log_t], lr=0.1, max_iter=100)

    def closure():
        opt.zero_grad()
        loss = loss_fn(log_t.exp())
        loss.backward()
        return loss

    opt.step(closure)
    return float(log_t.exp())


def fit_link_temperature(logits: torch.Tensor, labels: torch.Tensor) -> float:
    return fit_temperature(lambda T: F.binary_cross_entropy_with_logits(logits / T, labels))


def fit_hop_temperature(logits: list[torch.Tensor], targets: list[int]) -> float:
    # excluded machines are -inf; a large finite value keeps their probability at 0 without NaN gradients
    logits = [lg.masked_fill(~torch.isfinite(lg), -1e4) for lg in logits]
    return fit_temperature(
        lambda T: torch.stack([F.cross_entropy((lg / T).unsqueeze(0), torch.tensor([t])) for lg, t in zip(logits, targets)]).mean()
    )


# ============================================================================ harness metrics (Stage 1)
# Everything below is used by the evaluation harness (eval/harness.py). The functions above are kept
# unchanged for training and eval/evaluate.py.


def _sorted_groups(scores: np.ndarray):
    """Descending order and the last index of each group of tied scores."""
    order = np.argsort(-scores, kind="stable")
    s = scores[order]
    ends = np.flatnonzero(np.r_[s[1:] != s[:-1], True])
    return order, ends


def average_precision(scores: np.ndarray, labels: np.ndarray, weights: np.ndarray | None = None) -> float:
    """AP as in sklearn (step-wise, tied scores form one threshold), with optional per-item weights."""
    scores, labels = np.asarray(scores, float), np.asarray(labels, bool)
    w = np.ones(len(scores)) if weights is None else np.asarray(weights, float)
    order, ends = _sorted_groups(scores)
    y, w = labels[order], w[order]
    tp = np.cumsum(w * y)[ends]
    fp = np.cumsum(w * ~y)[ends]
    if tp[-1] <= 0:
        return float("nan")
    precision = tp / np.maximum(tp + fp, 1e-300)
    recall = tp / tp[-1]
    return float(np.sum(np.diff(np.r_[0.0, recall]) * precision))


def auc_per_positive(scores: np.ndarray, labels: np.ndarray) -> np.ndarray:
    """For each positive: share of negatives scored below it (ties count half). AUC is their mean."""
    scores, labels = np.asarray(scores, float), np.asarray(labels, bool)
    neg = np.sort(scores[~labels])
    pos = scores[labels]
    below = np.searchsorted(neg, pos, side="left")
    tied = np.searchsorted(neg, pos, side="right") - below
    return (below + 0.5 * tied) / max(len(neg), 1)


def fpr_at_tpr(scores: np.ndarray, labels: np.ndarray, tpr: float, weights: np.ndarray | None = None) -> float:
    """False-positive rate at the highest threshold that flags at least `tpr` of the positives.
    Items tied with the threshold are flagged (conservative)."""
    scores, labels = np.asarray(scores, float), np.asarray(labels, bool)
    pos = scores[labels]
    w = np.ones(len(pos)) if weights is None else np.asarray(weights, float)[labels]
    order = np.argsort(-pos, kind="stable")
    cum = np.cumsum(w[order])
    i = int(np.searchsorted(cum, tpr * cum[-1] - 1e-12, side="left"))
    thr = pos[order][min(i, len(pos) - 1)]
    neg = scores[~labels]
    return float((neg >= thr).mean()) if len(neg) else 0.0


def precision_at_k(scores: np.ndarray, labels: np.ndarray, k: int) -> float:
    """Expected precision of the top k items, ties at the cut broken at random."""
    scores, labels = np.asarray(scores, float), np.asarray(labels, bool)
    k = min(k, len(scores))
    if k <= 0:
        return float("nan")
    thr = np.sort(scores)[::-1][k - 1]
    above = scores > thr
    tie = scores == thr
    n_above = int(above.sum())
    return float((labels[above].sum() + (k - n_above) * labels[tie].mean()) / k)


def detection_metrics(scores: np.ndarray, labels: np.ndarray, ks: tuple[int, ...] = (10, 100)) -> dict:
    """Detection: higher score = more suspicious. AP is the primary metric."""
    labels = np.asarray(labels, bool)
    n_pos = int(labels.sum())
    out = {
        "ap": average_precision(scores, labels),
        "auc": float(auc_per_positive(scores, labels).mean()) if n_pos else float("nan"),
        "fpr@tpr0.9": fpr_at_tpr(scores, labels, 0.9) if n_pos else float("nan"),
        "fpr@tpr0.99": fpr_at_tpr(scores, labels, 0.99) if n_pos else float("nan"),
    }
    for k in ks:
        out[f"p@{k}"] = precision_at_k(scores, labels, k)
    out["p@n_attack"] = precision_at_k(scores, labels, n_pos) if n_pos else float("nan")
    return out


def bootstrap_detection(scores, labels, n_boot: int = 1000, seed: int = 0, alpha: float = 0.05) -> dict:
    """95% CIs for AP, AUC and FPR@TPR, resampling the attack items with replacement and
    keeping the benign items fixed."""
    scores, labels = np.asarray(scores, float), np.asarray(labels, bool)
    pos_idx = np.flatnonzero(labels)
    if len(pos_idx) == 0:
        return {}
    rng = np.random.default_rng(seed)
    a_pos = auc_per_positive(scores, labels)
    stats = {"ap": [], "auc": [], "fpr@tpr0.9": [], "fpr@tpr0.99": []}
    for _ in range(n_boot):
        mult = np.bincount(rng.integers(0, len(pos_idx), len(pos_idx)), minlength=len(pos_idx))
        w = np.ones(len(scores))
        w[pos_idx] = mult
        stats["ap"].append(average_precision(scores, labels, w))
        stats["auc"].append(float(np.dot(a_pos, mult) / mult.sum()))
        stats["fpr@tpr0.9"].append(fpr_at_tpr(scores, labels, 0.9, w))
        stats["fpr@tpr0.99"].append(fpr_at_tpr(scores, labels, 0.99, w))
    q = [100 * alpha / 2, 100 * (1 - alpha / 2)]
    return {k: [float(x) for x in np.nanpercentile(v, q)] for k, v in stats.items()}


def rank_position(scores: np.ndarray, target: int, candidates: np.ndarray) -> tuple[int, int]:
    """(# candidates scored strictly above the target, # tied with it, target included)."""
    s = scores[candidates]
    t = scores[target]
    return int((s > t).sum()), int((s == t).sum())


def expected_hits(greater: int, equal: int, k: int) -> float:
    """P(target in top k) when ties are broken uniformly at random."""
    return float(min(1.0, max(0.0, (k - greater) / equal)))


def expected_rr(greater: int, equal: int) -> float:
    """Expected reciprocal rank under random tie-breaking."""
    return float(np.mean([1.0 / (greater + i) for i in range(1, equal + 1)]))


def multiclass_brier(probs: np.ndarray, target: int) -> float:
    """sum_c (p_c - y_c)^2 for one prediction."""
    return float(np.sum(probs**2) - 2 * probs[target] + 1)


def equal_mass_bins(conf: np.ndarray, bins: int = 15) -> list[np.ndarray]:
    """Indices split into up to `bins` groups of (almost) equal size by confidence. Equal
    confidences always share a bin (cutting a tie by array order would invent error), so
    heavily tied inputs give fewer, larger bins."""
    conf = np.asarray(conf, float)
    n = len(conf)
    if n == 0:
        return []
    s = np.sort(conf)
    cuts = np.unique(s[[i * n // bins for i in range(1, min(bins, n))]])
    ids = np.searchsorted(cuts, conf, side="right")
    return [b for b in (np.flatnonzero(ids == k) for k in range(len(cuts) + 1)) if len(b)]


def ece_equal_mass(conf: np.ndarray, correct: np.ndarray, bins: int = 15) -> float:
    """ECE with equal-mass bins: sum_b |b|/n * |mean conf_b - mean correct_b|."""
    conf, correct = np.asarray(conf, float), np.asarray(correct, float)
    n = len(conf)
    if n == 0:
        return float("nan")
    return float(sum(len(b) / n * abs(conf[b].mean() - correct[b].mean()) for b in equal_mass_bins(conf, bins)))


def reliability_bins(conf: np.ndarray, correct: np.ndarray, bins: int = 15) -> list[dict]:
    conf, correct = np.asarray(conf, float), np.asarray(correct, float)
    return [
        {"conf": float(conf[b].mean()), "acc": float(correct[b].mean()), "n": int(len(b)),
         "lo": float(conf[b].min()), "hi": float(conf[b].max())}
        for b in equal_mass_bins(conf, bins)
    ]


def bootstrap_means(columns: dict[str, np.ndarray], n_boot: int = 1000, seed: int = 0, alpha: float = 0.05,
                    extra: dict | None = None) -> dict:
    """95% CIs of per-event means, resampling events. `extra` maps name -> fn(indices) for
    statistics that are not plain means (e.g. ECE)."""
    n = len(next(iter(columns.values())))
    if n == 0:
        return {}
    rng = np.random.default_rng(seed)
    q = [100 * alpha / 2, 100 * (1 - alpha / 2)]
    draws = rng.integers(0, n, (n_boot, n))
    out = {k: [float(x) for x in np.percentile(np.asarray(v, float)[draws].mean(1), q)] for k, v in columns.items()}
    for name, fn in (extra or {}).items():
        out[name] = [float(x) for x in np.percentile([fn(d) for d in draws], q)]
    return out


def paired_bootstrap(a: np.ndarray, b: np.ndarray, n_boot: int = 10000, seed: int = 0, alpha: float = 0.05) -> dict:
    """Paired bootstrap of mean(a - b) over matched events (e.g. per-hop reciprocal ranks of two
    models on the same attack hops). Returns the mean difference, its percentile CI and a two-sided
    p-value from the centred bootstrap (H0: mean difference = 0)."""
    d = np.asarray(a, float) - np.asarray(b, float)
    n = len(d)
    if n == 0:
        return {"diff": float("nan"), "ci95": [float("nan")] * 2, "p": float("nan"), "n": 0}
    rng = np.random.default_rng(seed)
    means = d[rng.integers(0, n, (n_boot, n))].mean(1)
    obs = float(d.mean())
    centred = means - obs
    p = float((np.abs(centred) >= abs(obs) - 1e-15).mean()) if obs != 0 else 1.0
    q = [100 * alpha / 2, 100 * (1 - alpha / 2)]
    return {"diff": obs, "ci95": [float(x) for x in np.percentile(means, q)], "p": p, "n": n}
