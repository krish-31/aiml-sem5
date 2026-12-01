"""Stage 2: model flags, learned baselines, resumable training, shift dataset, paired bootstrap."""

import numpy as np
import pytest
import torch

from attackpath.data.synthetic import SyntheticConfig, generate
from attackpath.eval import metrics as M
from attackpath.eval.harness import ALL_KEYS
from attackpath.eval.protocol import SyntheticDataset
from attackpath.graph.builder import build_from_tables, save_graphs, split_graphs
from attackpath.models import train as T
from attackpath.models.baselines import GraphMixer, StaticGAT
from attackpath.models.tgnn import TemporalGNN, load_model, save_model


@pytest.fixture(scope="module")
def graphs():
    cfg = SyntheticConfig(n_graphs=10, days=4, min_workstations=8, max_workstations=10, seed=5)
    ev, nd, at = generate(cfg, verbose=False)
    return build_from_tables(ev, nd, at, verbose=False)


def snap_of(g):
    return g.snapshot(g.attack_hop_windows[0])


def test_no_edge_features_still_passes_messages(graphs):
    """edge_features=False sets edge weights to 1.0: messages still flow, only counts are ignored."""
    torch.manual_seed(0)
    m = TemporalGNN(edge_features=False).eval()
    snap = snap_of(graphs[0])
    assert snap["computer", "connects", "computer"].edge_index.shape[1] > 0
    with torch.no_grad():
        base = m.encode(snap)["computer"]
        empty = snap.clone()
        for et in empty.edge_types:
            empty[et].edge_index = empty[et].edge_index[:, :0]
            empty[et].edge_attr = empty[et].edge_attr[:0]
        no_edges = m.encode(empty)["computer"]
        scaled = snap.clone()
        for et in scaled.edge_types:
            scaled[et].edge_attr = scaled[et].edge_attr * 7 + 3
        rescaled = m.encode(scaled)["computer"]
    assert not torch.allclose(base, no_edges, atol=1e-5)  # the graph still changes the output
    assert torch.allclose(base, rescaled, atol=1e-6)  # edge weights themselves are ignored
    with torch.no_grad():  # with edge features on, the weights matter
        on = TemporalGNN().eval()
        on.load_state_dict(m.state_dict())
        assert not torch.allclose(on.encode(snap)["computer"], on.encode(scaled)["computer"], atol=1e-5)


def test_homogeneous_drops_user_layer(graphs):
    m = TemporalGNN(homogeneous=True).eval()
    assert all(len(c.convs) == 2 for c in m.convs)
    g = graphs[0]
    with torch.no_grad():
        z = m.encode(g.snapshot(0))
    assert set(z) == {"computer"}
    st = m.step(g.snapshot(0), m.init_state(g))
    assert st["computer"].shape == (g.num_computers, 64)


@pytest.mark.parametrize("cls", [TemporalGNN, StaticGAT, GraphMixer])
def test_models_train_step_and_round_trip(graphs, cls, tmp_path):
    torch.manual_seed(0)
    m = cls()
    g = graphs[0]
    ll, ly, hl, ht = T.run_graph(m, g, 4, torch.Generator().manual_seed(0))
    assert hl and all(x.shape == (g.num_computers,) for x in hl)
    loss = torch.nn.functional.binary_cross_entropy_with_logits(torch.cat(ll), torch.cat(ly)) + \
        torch.stack([torch.nn.functional.cross_entropy(x.unsqueeze(0), torch.tensor([t])) for x, t in zip(hl, ht)]).mean()
    loss.backward()
    grads = [p.grad for p in m.parameters() if p.grad is not None]
    assert grads and any(float(x.abs().sum()) > 0 for x in grads)
    save_model(m.eval(), tmp_path / "m.pt", temperatures={"link": 1.0, "hop": 1.0}, context=4)
    m2, ck = load_model(tmp_path / "m.pt")
    assert type(m2) is cls and ck["arch"] == getattr(cls, "ARCH", "tgnn")
    with torch.no_grad():
        a = T.run_graph(m.eval(), g, 4, torch.Generator().manual_seed(1))[2][0]
        b = T.run_graph(m2, g, 4, torch.Generator().manual_seed(1))[2][0]
    assert torch.allclose(a, b)


def test_static_gat_accumulates_history(graphs):
    m = StaticGAT().eval()
    g = graphs[0]
    st = m.init_state(g)
    with torch.no_grad():
        for t in range(3):
            st = m.step(g.snapshot(t), st)
    total = float(sum(g.c2c.count[g.c2c.t < 3]))
    assert float(st["c2c"].sum()) == pytest.approx(total, rel=1e-4)


def test_resume_matches_uninterrupted_training(graphs, tmp_path, monkeypatch):
    tr, va, _ = split_graphs(graphs, seed=0)
    kw = dict(epochs=2, patience=5, context=4, seed=3, train_val=(tr[:3], va[:2]), verbose=False,
              model_kwargs={"hidden": 16, "heads": 2})
    full = T.train(None, str(tmp_path / "full.pt"), resume=False, **kw)

    out = tmp_path / "resumed.pt"
    real_fit = T.fit_link_temperature

    def boom(*a, **k):
        raise KeyboardInterrupt  # interrupted after epoch 1 finished
    monkeypatch.setattr(T, "fit_link_temperature", boom)
    with pytest.raises(KeyboardInterrupt):
        T.train(None, str(out), resume=True, **{**kw, "epochs": 1})
    assert (tmp_path / "resumed.pt.partial").exists()
    monkeypatch.setattr(T, "fit_link_temperature", real_fit)
    resumed = T.train(None, str(out), resume=True, **kw)
    assert not (tmp_path / "resumed.pt.partial").exists() and out.exists()
    assert [h["epoch"] for h in resumed["history"]] == [1, 2]
    for a, b in zip(full["history"], resumed["history"]):
        assert a["val_loss"] == pytest.approx(b["val_loss"], rel=1e-5)


def test_shift_dataset_is_all_test(graphs, tmp_path):
    save_graphs(graphs, tmp_path / "s.pt")
    ds = SyntheticDataset("synthetic_shift", tmp_path / "s.pt", "x", test_all=True)
    sp = ds.split(ds.load())
    assert sp.train_graphs == [] and sp.val_graphs == [] and len(sp.test_graphs) == len(graphs)
    assert "never trained on" in sp.description


def test_paired_bootstrap_by_hand():
    r = M.paired_bootstrap(np.full(50, 0.6), np.full(50, 0.4), n_boot=500)
    assert r["diff"] == pytest.approx(0.2) and r["ci95"] == pytest.approx([0.2, 0.2]) and r["p"] == 0.0
    rng = np.random.default_rng(0)
    a = rng.random(200)
    r = M.paired_bootstrap(a, a + rng.normal(0, 0.01, 200), n_boot=2000)  # no real difference
    assert r["ci95"][0] < 0 < r["ci95"][1] or r["p"] > 0.05
    r = M.paired_bootstrap(a + 0.05, a, n_boot=2000)
    assert r["p"] < 0.01


def _fake_run(name, mrr, rr, std=0.0, training=None, later=None):
    metrics = {k: {"mean": 0.5, "std": std, "ci95": [0.4, 0.6]} for k in ALL_KEYS}
    metrics["mrr"] = {"mean": mrr, "std": std, "ci95": [mrr - 0.1, mrr + 0.1]}
    r = {"status": "ok", "dataset": "synthetic", "model": {"name": name}, "seeds": [0, 1], "bootstrap": 10,
         "protocol": {"test_graphs": 2, "description": "fake"}, "metrics": metrics,
         "counts": {"detection_items": 10, "attack_items": 2, "hops": len(rr), "later_hops": later or 0},
         "per_hop": {"keys": [[0, i] for i in range(len(rr))], "rr": rr, "hits1": [float(x == 1) for x in rr]},
         "seconds": 1.0, "peak_rss_mb": 100.0}
    if training:
        r["training"] = training
    return r


def test_report_stage2_sections(tmp_path):
    import json as _json

    from attackpath.eval.report import write_results_md

    d = tmp_path / "runs" / "synthetic"
    d.mkdir(parents=True)
    tr = [{"seconds": 600, "epochs_run": 10, "peak_rss_mb": 650, "temperatures": {"hop": 1.1}}] * 2
    runs = {
        "frequency": _fake_run("frequency", 0.35, [1, 0.5, 0.2, 0.25] * 10),
        "rule": _fake_run("rule", 0.39, [1, 0.5, 0.5, 0.25] * 10),  # best heuristic by MRR
        "tgnn_retrained": _fake_run("tgnn_retrained", 0.45, [1, 1, 0.5, 0.25] * 10, std=0.01, training=tr, later=12),
        "abl_no_gru": _fake_run("abl_no_gru", 0.40, [1, 0.5, 0.5, 0.25] * 10, std=0.02, training=tr),
    }
    for n, r in runs.items():
        (d / f"{n}.json").write_text(_json.dumps(r))
    (tmp_path / "analysis.md").write_text("The model beats the heuristics here.")
    md = write_results_md(tmp_path).read_text()
    assert "### What this shows" in md and "The model beats the heuristics here." in md
    assert "### Main table: MRR (all candidates)" in md and "| tgnn_retrained | 0.450 ± 0.010 |" in md
    paired = [l for l in md.splitlines() if l.startswith("| synthetic | rule | tgnn_retrained |")]
    assert len(paired) == 1 and "+0.125" in paired[0]  # mean per-hop RR gain: (0.5 / 4)
    assert "| no GRU (no memory across snapshots) | 2 |" in md
    assert "| tgnn_retrained | 2 | 10.0 | 10.0 | 650 | 1.100 |" in md
    assert "TGN and DyGLib baselines were not run" in md
