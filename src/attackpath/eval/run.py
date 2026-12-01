"""Evaluation harness CLI.

    python -m attackpath.eval.run --dataset synthetic --model all
    python -m attackpath.eval.run --dataset synthetic_india --model edgebank_inf,tgnn --seeds 5
    python -m attackpath.eval.run --dataset lanl --model edgebank_inf      # reports "data not available"
    python -m attackpath.eval.run --table                                  # rebuild results/RESULTS.md only

Each (dataset, model) runs in its own subprocess so its wall-clock time and peak RAM are
its own. Outputs:

    results/runs/<dataset>/<model>.json               metrics (mean, std over seeds, 95% CI), counts,
                                                      per-seed values, protocol, time, peak RAM
    results/runs/<dataset>/<model>_reliability.png    reliability diagram of next-hop forecasts
    results/runs/<dataset>/_status.json               only for datasets that are not available
    results/RESULTS.md                                combined tables, rebuilt from every JSON

The older single-model evaluation (eval/evaluate.py -> results/eval_synthetic.json, used by
the API and web app) is unchanged.
"""

from __future__ import annotations

import argparse
import json
import resource
import subprocess
import sys
import time
from pathlib import Path

from attackpath.eval.baselines import DEFAULT_CHECKPOINT, MODELS, get_model
from attackpath.eval.protocol import DATASETS, ROOT, SyntheticDataset, get_dataset

RESULTS = ROOT / "results"


def peak_rss_mb() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1 << 20) if sys.platform == "darwin" else r / (1 << 10), 1)


def git_commit() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, timeout=5).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def plot_reliability(bins: list[dict], title: str, path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(4.2, 4.2), dpi=120)
    ax.plot([0, 1], [0, 1], ls="--", lw=1, color="#888", label="perfect calibration")
    if bins:
        ax.plot([b["conf"] for b in bins], [b["acc"] for b in bins], marker="o", lw=1.5, color="#2563eb",
                label="next-hop top-1 (15 equal-mass bins)")
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.set_xlabel("confidence of top-1 next machine")
    ax.set_ylabel("observed accuracy")
    ax.set_title(title, fontsize=9)
    ax.legend(fontsize=7, loc="upper left")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def dataset_for(name: str, graphs: str | None):
    ds = get_dataset(name)
    if graphs:
        if not isinstance(ds, SyntheticDataset):
            raise SystemExit(f"--graphs only applies to synthetic-style datasets, not {name}")
        ds = SyntheticDataset(ds.name, graphs, ds.description, ds.train_hours, ds.val_frac, ds.mask_frac)
    return ds


def run_single(dataset: str, model_name: str, seeds: list[int], n_boot: int, out_dir: Path,
               graphs: str | None = None, checkpoint: str | None = None, verbose: bool = True) -> dict:
    """Evaluate one model on one dataset in this process and write its JSON + PNG."""
    from attackpath.eval.harness import evaluate

    tic = time.time()
    ds = dataset_for(dataset, graphs)
    ok, reason = ds.available()
    if not ok:
        raise SystemExit(f"{dataset}: {reason}")
    g = ds.load()
    split = ds.split(g)
    keep = set(split.test_graphs)
    g = [x for x in g if x.graph_id in keep]  # free the train/val networks: no model here trains
    model = get_model(model_name, checkpoint or DEFAULT_CHECKPOINT)
    res = evaluate(model, g, split, seeds, n_boot, verbose=verbose)
    return write_run(dataset, model_name, model.describe(), res, split, seeds, n_boot, out_dir, tic)


def write_run(dataset: str, name: str, describe: dict, res: dict, split, seeds: list[int], n_boot: int,
              out_dir: Path, tic: float, extra: dict | None = None) -> dict:
    """Write results/runs/<dataset>/<name>.json and its reliability PNG."""
    result = {
        "status": "ok",
        "dataset": dataset,
        "model": describe,
        "seeds": seeds,
        "bootstrap": n_boot,
        "protocol": split.summary(),
        **res,
        **(extra or {}),
        "seconds": round(time.time() - tic, 1),
        "peak_rss_mb": peak_rss_mb(),
        "git_commit": git_commit(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    d = Path(out_dir) / "runs" / dataset
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps(result, indent=2))
    plot_reliability(res["reliability"], f"{name} on {dataset}", d / f"{name}_reliability.png")
    return result


def write_unavailable(dataset: str, models: list[str], out_dir: Path) -> dict:
    ds = get_dataset(dataset)
    ok, reason = ds.available()
    status = {"status": "data not available", "dataset": dataset, "reason": reason, "models_requested": models,
              **{k: v for k, v in ds.info().items() if k == "config"}, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    d = out_dir / "runs" / dataset
    d.mkdir(parents=True, exist_ok=True)
    (d / "_status.json").write_text(json.dumps(status, indent=2))
    return status


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dataset", choices=sorted(DATASETS))
    p.add_argument("--model", default="all", help=f"'all' or comma-separated: {', '.join(MODELS)}")
    p.add_argument("--seeds", type=int, default=5)
    p.add_argument("--bootstrap", type=int, default=1000)
    p.add_argument("--out", default=str(RESULTS), help="results directory")
    p.add_argument("--graphs", default=None, help="override the dataset's graph file (synthetic-style only)")
    p.add_argument("--checkpoint", default=None, help="override the GNN checkpoint")
    p.add_argument("--in-process", action="store_true", help="run models in this process (RAM is then shared)")
    p.add_argument("--table", action="store_true", help="only rebuild RESULTS.md")
    p.add_argument("--child", action="store_true", help=argparse.SUPPRESS)  # spawned by a parent run
    a = p.parse_args(argv)
    out = Path(a.out)

    from attackpath.eval.report import write_results_md

    if a.table:
        print(f"wrote {write_results_md(out)}")
        return 0
    if not a.dataset:
        p.error("--dataset is required")
    models = MODELS if a.model == "all" else [m.strip() for m in a.model.split(",") if m.strip()]
    unknown = [m for m in models if m not in MODELS]
    if unknown:
        p.error(f"unknown model(s) {unknown}; choose from {MODELS}")
    seeds = list(range(a.seeds))

    ok, reason = dataset_for(a.dataset, a.graphs).available()
    if not ok:
        write_unavailable(a.dataset, models, out)
        print(f"{a.dataset}: DATA NOT AVAILABLE. {reason}\nNo results produced. Status written to "
              f"{out / 'runs' / a.dataset / '_status.json'}")
        write_results_md(out)
        return 0

    failed = []
    for m in models:
        if a.child:  # the parent already printed the progress line and rebuilds RESULTS.md once
            run_single(a.dataset, m, seeds, a.bootstrap, out, a.graphs, a.checkpoint, verbose=False)
            return 0
        print(f"[{a.dataset}] {m} ...", flush=True)
        if a.in_process or len(models) == 1:
            r = run_single(a.dataset, m, seeds, a.bootstrap, out, a.graphs, a.checkpoint)
            print(f"  done in {r['seconds']}s, peak {r['peak_rss_mb']} MB")
            continue
        cmd = [sys.executable, "-m", "attackpath.eval.run", "--dataset", a.dataset, "--model", m, "--child",
               "--seeds", str(a.seeds), "--bootstrap", str(a.bootstrap), "--out", str(out)]
        if a.graphs:
            cmd += ["--graphs", a.graphs]
        if a.checkpoint:
            cmd += ["--checkpoint", a.checkpoint]
        t0 = time.time()
        rc = subprocess.run(cmd).returncode
        if rc != 0:
            failed.append(m)
        else:
            r = json.loads((out / "runs" / a.dataset / f"{m}.json").read_text())
            print(f"  done in {time.time() - t0:.1f}s (child process), peak {r['peak_rss_mb']} MB", flush=True)
    path = write_results_md(out)
    print(f"wrote {path}")
    if failed:
        print(f"FAILED: {failed}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
