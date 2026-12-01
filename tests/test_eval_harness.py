"""Protocol splits, leakage, baselines on a tiny graph, the GNN wrapper and the CLI end to end."""

import json

import numpy as np
import pandas as pd
import pytest
import torch

from attackpath.data.synthetic import SyntheticConfig, generate
from attackpath.eval.baselines import MODELS, get_model
from attackpath.eval.baselines.base import HarnessModel, Scorer
from attackpath.eval.baselines.heuristics import Heuristic
from attackpath.eval.harness import evaluate, replay
from attackpath.eval.protocol import (
    LeakageError, Split, SyntheticDataset, check_no_attacks, mask_edges, time_windows,
)
from attackpath.eval.run import main
from attackpath.graph.builder import build_from_tables, build_one, save_graphs
from attackpath.models.tgnn import TemporalGNN, save_model

H = 3600
COMP = ["C0", "C1", "C2", "C3", "C4"]


def tiny_graph(attack=True, attack_window=3):
    """C0->C1 x3 and C0->C2 in window 0; C2->C3 x5 in window 1; C0->C3 in window 2;
    window 3: C0->C1 (benign) and C0->C4 (attack hop 2 of path C2 -> C0 -> C4)."""
    rows = [(0, "U0", "C0", "C1")] * 3 + [(10, "U0", "C0", "C2")] + [(H + 5, "U1", "C2", "C3")] * 5
    rows += [(2 * H, "U0", "C0", "C3"), (attack_window * H, "U0", "C0", "C1")]
    ev = pd.DataFrame(rows, columns=["time", "user", "src", "dst"]).assign(is_attack=False, attack_step=0)
    path = None
    if attack:
        ev.loc[len(ev)] = [2 * H + 60, "U1", "C2", "C0", True, 1]
        ev.loc[len(ev)] = [attack_window * H + 60, "U1", "C0", "C4", True, 2]
        path = ["C2", "C0", "C4"]
    ev = ev.sort_values("time").reset_index(drop=True)
    return build_one(ev, COMP, ["U0", "U1"], {"C4"}, graph_id=0, window=H, t0=0, num_windows=5, attack_path=path)


def tiny_split(test_start=3, T=5):
    tr, va, te = time_windows(T, test_start, 0.05)
    return Split([], [], [0], tr, va, te)


# ------------------------------------------------------------------------------ protocol


def test_time_windows_and_mask():
    tr, va, te = time_windows(168, 48)
    assert (tr, va, te) == (range(0, 45), range(45, 48), range(48, 168))
    g = tiny_graph()
    m = mask_edges(g, range(0, 3), frac=0.5, seed=0)
    assert m.sum() == round(0.5 * int((g.c2c.t < 3).sum()))
    assert bool((g.c2c.t[m] < 3).all())  # masked edges only from the training window


def test_attack_in_training_window_is_rejected():
    check_no_attacks(tiny_graph(attack=False), end=5)
    with pytest.raises(LeakageError):
        check_no_attacks(tiny_graph(), end=3)  # hop 1 happens in window 2


@pytest.fixture(scope="module")
def small_synth(tmp_path_factory):
    cfg = SyntheticConfig(n_graphs=14, days=4, min_workstations=8, max_workstations=10, seed=3)
    ev, nd, at = generate(cfg, verbose=False)
    graphs = build_from_tables(ev, nd, at, verbose=False)
    d = tmp_path_factory.mktemp("synth")
    save_graphs(graphs, d / "small.pt")
    ckpt = d / "tiny.pt"
    torch.manual_seed(0)
    save_model(TemporalGNN(hidden=16, heads=2), ckpt, temperatures={"link": 1.0, "hop": 1.5}, context=24)
    return d / "small.pt", ckpt


def test_synthetic_split_has_no_leakage(small_synth):
    ds = SyntheticDataset("synthetic", small_synth[0], "test")
    g = ds.load()
    sp = ds.split(g)
    assert set(sp.test_graphs).isdisjoint(sp.train_graphs + sp.val_graphs)
    assert len(sp.test_graphs) == 2
    assert sp.train_windows.stop == sp.val_windows.start and sp.val_windows.stop == sp.test_windows.start == 48
    by_id = {x.graph_id: x for x in g}
    for gid, m in sp.val_masked.items():
        t = by_id[gid].c2c.t[m]
        assert bool((t < sp.train_windows.stop).all())  # never from val or test windows
        assert not bool(by_id[gid].c2c.attack[m].any())
    for x in g:  # no attack hop before the test period
        assert min(x.attack_hop_windows) >= sp.test_windows.start


# ------------------------------------------------------------------------------ baselines


class Spy(HarnessModel):
    """Checks the streaming rule: link_scores for window t only after windows < t were observed."""

    name, context = "spy", None

    def __init__(self):
        self.calls = []

    def start(self, g, seed, first_window):
        spy = self

        class S(Scorer):
            seen = list(range(first_window))

            def observe(self, t):
                self.seen.append(t)

            def link_scores(self, pairs):
                spy.calls.append(("link", max(self.seen, default=-1)))
                return np.zeros(pairs.shape[1])

            def hop_probs(self, u, exclude):
                spy.calls.append(("hop", max(self.seen)))
                p = np.ones(g.num_computers)
                p[[u, *exclude]] = 0
                return p / p.sum()

        return S()


def test_streaming_never_sees_the_scored_window():
    g, sp, spy = tiny_graph(), tiny_split(), Spy()
    out = replay(spy, g, sp, seed=0)
    links = [last for kind, last in spy.calls if kind == "link"]
    assert links == [2]  # window 3 scored after observing 0..2 (window 4 is empty)
    assert out.det_labels.tolist() == [False, True]  # C0->C1 benign, C0->C4 attack
    assert [(h.u, h.v, h.earlier) for h in out.hops] == [(0, 4, [2])]


def test_baselines_on_tiny_graph():
    g = tiny_graph()
    pairs = torch.tensor([[0, 0, 0], [1, 3, 4]])  # C0->C1, C0->C3, C0->C4 after windows 0..2
    s = {m: get_model(m).start(g, 0, 3) for m in MODELS if not m.startswith("tgnn")}
    assert s["edgebank_inf"].link_scores(pairs).tolist() == [1, 1, 0]
    assert Heuristic("edgebank_tw", window=1).start(g, 0, 3).link_scores(pairs).tolist() == [0, 1, 0]  # C0->C1 last seen 2 windows ago
    assert s["recency"].link_scores(pairs) == pytest.approx([1 / 3, 1.0, 0.0])
    assert s["frequency"].link_scores(pairs) == pytest.approx(np.log1p([3, 1, 0]))
    assert s["degree"].link_scores(pairs) == pytest.approx(np.log1p(5) + np.log1p([3, 6, 0]))
    assert s["historical_destination"].link_scores(pairs) == pytest.approx(s["frequency"].link_scores(pairs))
    assert len(s["rule"].link_scores(pairs)) == 3
    assert len(set(s["random"].link_scores(pairs))) == 3

    for name, sc in s.items():  # attacker on C0, came from C2
        p = sc.hop_probs(0, [2])
        assert p.sum() == pytest.approx(1) and p[0] == 0 and p[2] == 0, name
        assert (p[[1, 3, 4]] > 0).all(), name  # smoothing keeps every candidate possible
    argmax = {m: int(np.argmax(s[m].hop_probs(0, [2]))) for m in s}
    assert argmax["frequency"] == 1  # C0's own most frequent destination
    assert argmax["historical_destination"] == 3  # C2 (earlier foothold) went to C3 five times
    assert argmax["degree"] == 3  # C3 has the most incoming events
    assert s["random"].hop_probs(0, [2])[[1, 3, 4]] == pytest.approx([1 / 3] * 3)


def test_evaluate_tiny_graph_end_to_end():
    r = evaluate(get_model("frequency"), [tiny_graph()], tiny_split(), seeds=[0, 1], n_boot=50)
    c = r["counts"]
    assert (c["detection_items"], c["attack_items"], c["hops"]) == (2, 1, 1)
    assert (c["later_from_window"], c["later_hops"]) == (4, 0)  # test windows 3-4: last third starts at 4
    assert r["per_hop"]["keys"] == [[0, 2]] and r["per_hop"]["rr"] == [pytest.approx(1 / 3)]
    m = r["metrics"]
    assert m["ap"]["mean"] == pytest.approx(1.0)  # unseen C0->C4 is more suspicious than C0->C1
    assert m["hits@1"]["mean"] == 0 and m["hits@5"]["mean"] == 1  # C4 never contacted: ranked last of 3
    assert m["mrr"]["mean"] == pytest.approx(1 / 3)
    assert len(r["per_seed"]) == 2


def test_tgnn_wrapper_calibration_and_context(small_synth):
    ds = SyntheticDataset("synthetic", small_synth[0], "test")
    g = ds.load()
    sp = ds.split(g)
    cal, raw = get_model("tgnn", small_synth[1]), get_model("tgnn_uncalibrated", small_synth[1])
    cal.prepare(), raw.prepare()
    assert (cal.temperature, raw.temperature, cal.context) == (1.5, 1.0, 24)
    test = [x for x in g if x.graph_id in sp.test_graphs]
    a, b = replay(cal, test[0], sp, 0), replay(raw, test[0], sp, 0)
    assert np.allclose(a.det_scores, b.det_scores)  # link scores do not use the hop temperature
    pa, pb = a.hops[0].probs, b.hops[0].probs
    assert np.argsort(pa).tolist() == np.argsort(pb).tolist() and pa.max() < pb.max()  # T>1 flattens


# ------------------------------------------------------------------------------ CLI


def test_cli_end_to_end(small_synth, tmp_path):
    graphs, ckpt = small_synth
    rc = main(["--dataset", "synthetic", "--model", "edgebank_inf,tgnn", "--seeds", "2", "--bootstrap", "50",
               "--graphs", str(graphs), "--checkpoint", str(ckpt), "--out", str(tmp_path), "--in-process"])
    assert rc == 0
    for m in ("edgebank_inf", "tgnn"):
        r = json.loads((tmp_path / "runs" / "synthetic" / f"{m}.json").read_text())
        assert r["status"] == "ok" and r["seeds"] == [0, 1] and r["peak_rss_mb"] > 0
        for k in ("ap", "auc", "hits@1", "mrr_hist", "ece", "brier", "nll"):
            assert r["metrics"][k]["ci95"] is not None, k
        assert (tmp_path / "runs" / "synthetic" / f"{m}_reliability.png").stat().st_size > 1000
    md = (tmp_path / "RESULTS.md").read_text()
    assert "| edgebank_inf |" in md and "| tgnn |" in md and "Data not available" not in md.split("## synthetic\n")[1].split("##")[0]


def test_cli_subprocess_mode(small_synth, tmp_path):
    rc = main(["--dataset", "synthetic", "--model", "random,degree", "--seeds", "2", "--bootstrap", "20",
               "--graphs", str(small_synth[0]), "--out", str(tmp_path)])
    assert rc == 0
    rs = [json.loads((tmp_path / "runs" / "synthetic" / f"{m}.json").read_text()) for m in ("random", "degree")]
    assert all(r["status"] == "ok" for r in rs)


def test_cli_lanl_and_lab_report_data_not_available(tmp_path, monkeypatch):
    monkeypatch.delenv("LATERALIS_DATA", raising=False)
    for ds in ("lanl", "lab"):
        assert main(["--dataset", ds, "--model", "edgebank_inf", "--out", str(tmp_path)]) == 0
        s = json.loads((tmp_path / "runs" / ds / "_status.json").read_text())
        assert s["status"] == "data not available"
        assert not list((tmp_path / "runs" / ds).glob("edgebank_inf*"))  # no fake results
    md = (tmp_path / "RESULTS.md").read_text()
    assert md.count("**Data not available.**") == 2 and "train_hours" in md
