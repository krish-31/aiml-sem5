"""Harness metrics against hand-computed values on tiny inputs."""

import numpy as np
import pytest
from sklearn.metrics import average_precision_score, roc_auc_score

from attackpath.eval import metrics as M

S = np.array([0.9, 0.8, 0.7, 0.6, 0.5])
Y = np.array([1, 0, 1, 0, 0], bool)


def test_detection_by_hand():
    d = M.detection_metrics(S, Y, ks=(1, 2, 3))
    assert d["ap"] == pytest.approx((1 / 1 + 2 / 3) / 2)  # positives at ranks 1 and 3
    assert d["auc"] == pytest.approx((1 + 2 / 3) / 2)  # 0.9 beats 3/3 negatives, 0.7 beats 2/3
    assert d["fpr@tpr0.9"] == pytest.approx(1 / 3)  # both positives needed -> threshold 0.7 -> 0.8 flagged
    assert d["fpr@tpr0.99"] == pytest.approx(1 / 3)
    assert (d["p@1"], d["p@2"], d["p@3"]) == pytest.approx((1, 0.5, 2 / 3))
    assert d["p@n_attack"] == pytest.approx(0.5)


def test_fpr_at_lower_tpr():
    s = np.array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4])
    y = np.array([1, 0, 1, 0, 1, 0], bool)
    assert M.fpr_at_tpr(s, y, 0.5) == pytest.approx(1 / 3)  # 2 of 3 positives: threshold 0.7
    assert M.fpr_at_tpr(s, y, 0.3) == pytest.approx(0.0)  # 1 positive: threshold 0.9


def test_ties():
    s, y = np.array([1.0, 1.0, 0.0]), np.array([1, 0, 0], bool)
    assert M.average_precision(s, y) == pytest.approx(0.5)  # one threshold holding 1 TP + 1 FP
    assert M.auc_per_positive(s, y).mean() == pytest.approx(0.75)  # tie counts half
    assert M.precision_at_k(s, y, 1) == pytest.approx(0.5)  # expected under random tie-breaking


def test_ap_auc_match_sklearn():
    rng = np.random.default_rng(0)
    s = np.round(rng.random(500), 2)  # rounding creates ties
    y = rng.random(500) < 0.1
    assert M.average_precision(s, y) == pytest.approx(average_precision_score(y, s))
    assert M.auc_per_positive(s, y).mean() == pytest.approx(roc_auc_score(y, s))
    w = rng.integers(1, 4, 500).astype(float)
    assert M.average_precision(s, y, w) == pytest.approx(average_precision_score(y, s, sample_weight=w))


def test_bootstrap_detection_brackets_point_estimate():
    rng = np.random.default_rng(1)
    y = rng.random(2000) < 0.05
    s = rng.random(2000) + y * 0.5
    ci = M.bootstrap_detection(s, y, n_boot=300, seed=0)
    for k in ("ap", "auc"):
        lo, hi = ci[k]
        point = M.detection_metrics(s, y)[k]
        assert lo <= point <= hi and hi - lo < 0.3


def test_ranking_by_hand():
    p = np.array([0.0, 0.5, 0.2, 0.2, 0.1])  # target 2 ties with 3, one above (1)
    cand = np.array([1, 2, 3, 4])
    g, e = M.rank_position(p, 2, cand)
    assert (g, e) == (1, 2)
    assert M.expected_hits(g, e, 1) == 0 and M.expected_hits(g, e, 2) == pytest.approx(0.5)
    assert M.expected_hits(g, e, 3) == 1
    assert M.expected_rr(g, e) == pytest.approx((1 / 2 + 1 / 3) / 2)


def test_calibration_by_hand():
    assert M.multiclass_brier(np.array([0.5, 0.25, 0.25]), 0) == pytest.approx(0.375)
    conf, correct = np.array([0.2, 0.4, 0.6, 0.8]), np.array([0, 1, 1, 1])
    # two equal-mass bins: (0.3 vs 0.5) and (0.7 vs 1.0)
    assert M.ece_equal_mass(conf, correct, bins=2) == pytest.approx(0.5 * 0.2 + 0.5 * 0.3)
    rb = M.reliability_bins(conf, correct, bins=2)
    assert [(b["conf"], b["acc"], b["n"]) for b in rb] == [(pytest.approx(0.3), 0.5, 2), (pytest.approx(0.7), 1.0, 2)]
    assert M.ece_equal_mass(np.full(30, 0.7), np.r_[np.ones(21), np.zeros(9)]) == pytest.approx(0.0)


def test_bootstrap_means():
    ci = M.bootstrap_means({"x": np.r_[np.zeros(50), np.ones(50)]}, n_boot=500, seed=0)
    lo, hi = ci["x"]
    assert 0.35 < lo < 0.5 < hi < 0.65
