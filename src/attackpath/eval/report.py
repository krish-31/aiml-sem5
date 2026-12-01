"""Build results/RESULTS.md from every results/runs/<dataset>/<model>.json."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

from attackpath.eval.baselines import MODELS
from attackpath.eval.protocol import DATASETS

TABLES = [
    ("Detection (higher score = more suspicious; AP is the primary metric)",
     [("ap", "AP"), ("auc", "AUC"), ("fpr@tpr0.9", "FPR@TPR.9 ↓"), ("fpr@tpr0.99", "FPR@TPR.99 ↓"),
      ("p@10", "P@10"), ("p@100", "P@100"), ("p@n_attack", "P@n_attack")]),
    ("Next-hop forecasting",
     [("hits@1", "Hits@1"), ("hits@5", "Hits@5"), ("hits@10", "Hits@10"), ("mrr", "MRR (all)"),
      ("mrr_hist", "MRR (hist neg)"), ("mrr_rand", "MRR (rand neg)"), ("lead_mean", "Lead (snapshots)"),
      ("lead_ge1", "Lead ≥ 1")]),
    ("Calibration of next-hop forecasts (lower is better)",
     [("ece", "ECE (15 equal-mass)"), ("brier", "Brier"), ("nll", "NLL")]),
]


def _fmt(m: dict | None) -> str:
    if not m or m.get("mean") is None or (isinstance(m["mean"], float) and math.isnan(m["mean"])):
        return "–"
    s = f"{m['mean']:.3f}"
    if m.get("std", 0) >= 0.0005:
        s += f" ± {m['std']:.3f}"
    ci = m.get("ci95")
    if ci and not any(math.isnan(x) for x in ci):
        s += f" [{ci[0]:.3f}, {ci[1]:.3f}]"
    return s


STAGE2_MAIN = ["tgnn_retrained", "static_gat", "graphmixer"]
STAGE2_ABLATIONS = ["abl_no_gru", "abl_homogeneous", "abl_no_edge_feat", "abl_snap15m", "abl_snap6h", "abl_no_temp"]
ORDER = MODELS + STAGE2_MAIN + STAGE2_ABLATIONS
HEURISTIC_NAMES = [m for m in MODELS if not m.startswith("tgnn")]
MAIN_DATASETS = ["synthetic", "synthetic_shift", "synthetic_india"]
ABLATION_LABELS = {
    "tgnn_retrained": "full model (reference)",
    "abl_no_gru": "no GRU (no memory across snapshots)",
    "abl_homogeneous": "computer-only graph (user layer dropped)",
    "abl_no_edge_feat": "no edge features (weights = 1.0)",
    "abl_snap15m": "15-min snapshots",
    "abl_snap6h": "6-h snapshots",
    "abl_no_temp": "no temperature scaling (T = 1)",
}


def _order(name: str) -> tuple[int, str]:
    return (ORDER.index(name) if name in ORDER else len(ORDER), name)


def _ms(m: dict | None) -> str:
    """mean ± std only (compact cells for the summary tables)."""
    if not m or m.get("mean") is None or math.isnan(m["mean"]):
        return "–"
    return f"{m['mean']:.3f} ± {m['std']:.3f}" if m.get("std", 0) >= 0.0005 else f"{m['mean']:.3f}"


def _load_runs(runs: Path) -> dict[str, dict[str, dict]]:
    out: dict[str, dict[str, dict]] = {}
    for f in runs.glob("*/*.json") if runs.exists() else []:
        if f.name.startswith("_"):
            continue
        r = json.loads(f.read_text())
        out.setdefault(f.parent.name, {})[r["model"]["name"]] = r
    return out


def _ds_label(ds: str) -> str:
    return f"{ds} †" if ds == "synthetic_india" else ds


def _best_heuristic(rows: dict[str, dict]) -> str | None:
    cand = [n for n in HEURISTIC_NAMES if n in rows and n != "random"]
    return max(cand, key=lambda n: rows[n]["metrics"]["mrr"]["mean"]) if cand else None


def _stage2_sections(all_runs: dict[str, dict[str, dict]], out_dir: Path) -> list[str]:
    from attackpath.eval.metrics import paired_bootstrap

    if not any(n in rows for rows in all_runs.values() for n in STAGE2_MAIN):
        return []
    L = ["## Stage 2 summary: retrained models, learned baselines and ablations", ""]
    analysis = out_dir / "analysis.md"
    if analysis.exists():
        L += ["### What this shows", "", analysis.read_text().strip(), ""]
    L += [
        "Retrained rows (tgnn_retrained, static_gat, graphmixer, abl_*) are 5 models trained with seeds 0-4; ± is",
        "the spread across those retrained models. `tgnn` is the original single checkpoint (± only from sampling).",
        "Heuristics are deterministic. † synthetic_india is a relabelled copy of synthetic (same networks,",
        "renamed), so it is not independent evidence. synthetic_shift was never trained on: other generator",
        "seed, larger networks (~100 vs ~58 computers), longer attacks (6.3 vs 4.5 hops), ~1.6x background traffic.",
        "",
    ]
    datasets = [d for d in MAIN_DATASETS if d in all_runs]
    main_models = [m for m in HEURISTIC_NAMES + ["tgnn"] + STAGE2_MAIN if any(m in all_runs[d] for d in datasets)]
    for key, title in (("mrr", "MRR (all candidates)"), ("hits@1", "Hits@1"), ("hits@5", "Hits@5"),
                       ("ap", "Detection AP"), ("nll", "Next-hop NLL (lower is better)")):
        L += [f"### Main table: {title}", "", "| Model | " + " | ".join(_ds_label(d) for d in datasets) + " |",
              "|---|" + "---|" * len(datasets)]
        for m in main_models:
            L.append(f"| {m} | " + " | ".join(_ms(all_runs[d].get(m, {}).get("metrics", {}).get(key)) for d in datasets) + " |")
        L.append("")

    # paired tests vs the best heuristic
    L += ["### Paired comparison against the best heuristic (per-hop, paired bootstrap, 10,000 resamples)", "",
          "Δ = model − best heuristic (best by MRR on that dataset, random excluded); per-hop values averaged over",
          "seeds first. p is two-sided (centred bootstrap).", "",
          "| Dataset | Best heuristic | Model | Δ MRR [95% CI] | p | Δ Hits@1 [95% CI] | p | hops |",
          "|---|---|---|---|---|---|---|---|"]
    for d in datasets:
        rows = all_runs[d]
        best = _best_heuristic(rows)
        if not best or "per_hop" not in rows[best]:
            continue
        for m in ["tgnn"] + STAGE2_MAIN:
            if m not in rows or "per_hop" not in rows[m]:
                continue
            a, b = rows[m]["per_hop"], rows[best]["per_hop"]
            if a["keys"] != b["keys"]:
                L.append(f"| {_ds_label(d)} | {best} | {m} | hop sets differ; skipped | | | | |")
                continue
            r1 = paired_bootstrap(a["rr"], b["rr"])
            r2 = paired_bootstrap(a["hits1"], b["hits1"])
            f = lambda r: f"{r['diff']:+.3f} [{r['ci95'][0]:+.3f}, {r['ci95'][1]:+.3f}]"
            p = lambda r: "<0.001" if r["p"] < 0.001 else f"{r['p']:.3f}"
            L.append(f"| {_ds_label(d)} | {best} | {m} | {f(r1)} | {p(r1)} | {f(r2)} | {p(r2)} | {r1['n']} |")
    L.append("")

    # ablations
    abl = ["tgnn_retrained"] + STAGE2_ABLATIONS
    cols = [("synthetic", "mrr", "MRR"), ("synthetic", "hits@1", "Hits@1"), ("synthetic", "ap", "AP"),
            ("synthetic", "nll", "NLL"), ("synthetic", "ece", "ECE"),
            ("synthetic_shift", "mrr", "shift MRR"), ("synthetic_shift", "hits@1", "shift Hits@1"),
            ("synthetic_shift", "nll", "shift NLL")]
    L += ["### Ablations (each retrained per seed; 15-min snapshots on 3 seeds to fit the time budget)", "",
          "AP is not comparable across snapshot sizes: detection items are (edge, window) pairs, so a different",
          "window changes what is scored. Forecasting metrics are comparable (same attack hops).", "",
          "| Variant | seeds | " + " | ".join(h for _, _, h in cols) + " |", "|---|---|" + "---|" * len(cols)]
    for v in abl:
        if not any(v in all_runs.get(d, {}) for d in ("synthetic", "synthetic_shift")):
            continue
        cells = [_ms(all_runs.get(d, {}).get(v, {}).get("metrics", {}).get(k)) for d, k, _ in cols]
        r = all_runs.get("synthetic", {}).get(v) or all_runs.get("synthetic_shift", {}).get(v)
        L.append(f"| {ABLATION_LABELS.get(v, v)} | {len(r['seeds'])} | " + " | ".join(cells) + " |")
    L.append("")

    # later-period calibration
    L += ["### Calibration on the later period (hops predicted in the last third of the test window)", "",
          "Before (T = 1, `abl_no_temp`) and after (validation-fitted T, `tgnn_retrained`) temperature scaling.",
          "Few hops fall in this period, so treat differences cautiously.", "",
          "| Dataset | Model | later hops | ECE | Brier | NLL | (full test ECE) |", "|---|---|---|---|---|---|---|"]
    for d in datasets:
        for m in ["abl_no_temp", "tgnn_retrained", "static_gat", "graphmixer"]:
            r = all_runs[d].get(m)
            if not r:
                continue
            mt = r["metrics"]
            L.append(f"| {_ds_label(d)} | {m} | {r['counts'].get('later_hops', '–')} | {_ms(mt.get('later_ece'))} | "
                     f"{_ms(mt.get('later_brier'))} | {_ms(mt.get('later_nll'))} | {_ms(mt.get('ece'))} |")
    L.append("")

    # training cost
    L += ["### Training cost (per run, CPU, 1 thread, up to 4 runs in parallel)", "",
          "| Variant | runs | mean minutes | epochs run (mean) | peak RAM MB (max) | hop temperature (mean) |",
          "|---|---|---|---|---|---|"]
    seen = set()
    for d in datasets:
        for v in STAGE2_MAIN + STAGE2_ABLATIONS:
            r = all_runs[d].get(v)
            if not r or v in seen or not r.get("training") or v == "abl_no_temp":
                continue
            seen.add(v)
            t = r["training"]
            L.append(f"| {v} | {len(t)} | {sum(x['seconds'] for x in t) / len(t) / 60:.1f} | "
                     f"{sum(x['epochs_run'] for x in t) / len(t):.1f} | {max(x['peak_rss_mb'] for x in t):.0f} | "
                     f"{sum(x['temperatures']['hop'] for x in t) / len(t):.3f} |")
    L += ["", "TGN and DyGLib baselines were not run: DyGLib is not installed and needs its own data pipeline, and",
          "a TGN port would have pushed this stage well past its time budget. No numbers are reported for them.", ""]
    return L


def write_results_md(out_dir: str | Path) -> Path:
    out_dir = Path(out_dir)
    runs = out_dir / "runs"
    L = [
        "# Results",
        "",
        "Generated by `python -m attackpath.eval.run` and `python -m attackpath.eval.stage2`. Do not edit by",
        "hand (except `results/analysis.md`, included below); rebuild with `python -m attackpath.eval.run --table`.",
        "",
        "Cells: mean ± std over seeds, then the bootstrap 95% CI over attack events (first seed). No ± means",
        "the seeds agree to 3 decimals: deterministic models only vary in the sampled negatives.",
        "Protocol: `src/attackpath/eval/protocol.py`; metric definitions: `src/attackpath/eval/harness.py`.",
        "`tgnn`/`tgnn_uncalibrated` are the original checkpoint; Stage 2 rows are retrained per seed.",
        "ECE is biased upward on small samples (about 13 forecasts per bin here), and resampling adds to",
        "that, so its bootstrap CI can sit above the point estimate. Treat ECE gaps under ~0.1 as noise;",
        "Brier and NLL are the steadier calibration metrics at this size.",
        "",
    ]
    L += _stage2_sections(_load_runs(runs), out_dir)
    L += ["## Per-dataset detail", ""]
    names = list(DATASETS) + sorted(p.name for p in runs.glob("*") if p.is_dir() and p.name not in DATASETS) \
        if runs.exists() else list(DATASETS)
    for ds in names:
        d = runs / ds
        L.append(f"### {_ds_label(ds)}")
        L.append("")
        if ds in DATASETS and getattr(DATASETS[ds], "note", ""):
            L += [f"_{DATASETS[ds].note}_", ""]
        status = d / "_status.json"
        files = sorted((f for f in d.glob("*.json") if not f.name.startswith("_")), key=lambda f: _order(f.stem)) \
            if d.exists() else []
        if not files:
            if status.exists():
                s = json.loads(status.read_text())
                L += [f"**Data not available.** {s.get('reason', '')}", ""]
                if s.get("config"):
                    L += [f"Configured protocol: `{json.dumps(s['config'])}`", ""]
            else:
                ok, reason = DATASETS[ds].available() if ds in DATASETS else (False, "")
                L += [f"_No runs yet._ {'' if ok else reason}".rstrip(), ""]
            continue
        rows = [json.loads(f.read_text()) for f in files]
        r0 = rows[0]
        c = r0["counts"]
        L += [
            f"Test networks: {r0['protocol']['test_graphs']} · detection items: {c['detection_items']:,} "
            f"(attack: {c['attack_items']}) · attack hops forecast: {c['hops']} · seeds: {len(r0['seeds'])} · "
            f"bootstrap: {r0['bootstrap']}",
            "",
            f"Split: {r0['protocol']['description']}",
            "",
        ]
        for title, cols in TABLES:
            L += [f"#### {title}", "", "| Model | " + " | ".join(h for _, h in cols) + " |",
                  "|---|" + "---|" * len(cols)]
            for r in rows:
                L.append(f"| {r['model']['name']} | " + " | ".join(_fmt(r['metrics'].get(k)) for k, _ in cols) + " |")
            L.append("")
        L += ["#### Cost", "", "| Model | Wall-clock (s) | Peak RAM (MB) | Reliability diagram |", "|---|---|---|---|"]
        for r in rows:
            n = r["model"]["name"]
            L.append(f"| {n} | {r['seconds']} | {r['peak_rss_mb']} | [png](runs/{ds}/{n}_reliability.png) |")
        L.append("")
    L.append(f"_Last rebuilt {time.strftime('%Y-%m-%d %H:%M')}._")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "RESULTS.md"
    path.write_text("\n".join(L) + "\n")
    return path
