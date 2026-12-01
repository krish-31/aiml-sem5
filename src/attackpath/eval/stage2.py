"""Stage 2: retrain the GNN per seed, learned baselines and ablations, on synthetic data only.

    python -m attackpath.eval.stage2 prepare      # synthetic_shift data + 15 min / 6 h graph files
    python -m attackpath.eval.stage2 train        # every (variant, seed); resumable, parallel
    python -m attackpath.eval.stage2 evaluate     # every variant on its datasets, plus heuristics
    python -m attackpath.eval.stage2 all          # the three above, then RESULTS.md
    python -m attackpath.eval.stage2 status

Training uses only the `synthetic` training networks (split_graphs seed 0); validation networks
pick the best epoch and fit the temperatures. Every learned model gets the same budget: hidden 64,
lr 1e-3, at most 12 epochs with patience 3, no hyperparameter search. CPU only (MPS measured
slower for these small graphs), one thread per job, up to 4 jobs at once. abl_snap15m uses seeds 0-2
(about 4x the cost per run); everything else seeds 0-4.

Checkpoints:  checkpoints/stage2/<variant>/seed<k>.pt   (+ .partial while training, for resume)
Train logs:   checkpoints/stage2/logs/<variant>_seed<k>.log
Results:      results/runs/<dataset>/<variant>.json (one file aggregates the 5 retrained seeds)
"""

from __future__ import annotations

import argparse
import gc
import json
import resource
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from attackpath.eval.protocol import DATASETS, ROOT

CKPT = ROOT / "checkpoints" / "stage2"
DATA = ROOT / "data"
RESULTS = ROOT / "results"
SEEDS = [0, 1, 2, 3, 4]
BUDGET = {"epochs": 12, "patience": 3, "lr": 1e-3, "hop_weight": 2.0}
HOUR = 3600
SHIFT_CONFIG = dict(
    n_graphs=100, seed=1042,
    min_workstations=60, max_workstations=110, min_servers=8, max_servers=16,  # bigger networks
    attack_min_steps=5, attack_max_steps=8,  # longer attacks
    user_events_per_day=22.4, admin_events_per_day=48.0,  # ~1.6x background traffic
    roam_frac=0.10, benign_novel_frac=0.02,  # noisier benign behaviour
)


@dataclass
class Variant:
    name: str
    arch: str = "tgnn"
    kwargs: dict = field(default_factory=dict)
    window: int = HOUR
    datasets: tuple[str, ...] = ("synthetic", "synthetic_shift")
    train: bool = True  # False: evaluated from another variant's checkpoints
    from_variant: str | None = None
    calibrated: bool = True
    group: str = "ablation"
    seeds: tuple[int, ...] = tuple(SEEDS)

    @property
    def context(self) -> int:
        return 24 * HOUR // self.window  # always 24 hours of history

    @property
    def cost(self) -> int:  # parallel slots (15-min jobs measured ~0.65 GB to load: one slot is enough)
        return 1


MAIN = ("synthetic", "synthetic_shift", "synthetic_india")
VARIANTS = {
    v.name: v
    for v in [
        Variant("tgnn_retrained", datasets=MAIN, group="main"),
        Variant("static_gat", arch="static_gat", datasets=MAIN, group="main"),
        Variant("graphmixer", arch="graphmixer", datasets=MAIN, group="main"),
        Variant("abl_no_gru", kwargs={"use_gru": False}),
        Variant("abl_homogeneous", kwargs={"homogeneous": True}),
        Variant("abl_no_edge_feat", kwargs={"edge_features": False}),
        # 4x the windows, ~4x the cost per run: 3 seeds to keep Stage 2 near 3 hours (agreed trade-off)
        Variant("abl_snap15m", window=900, seeds=(0, 1, 2)),
        Variant("abl_snap6h", window=6 * HOUR),
        Variant("abl_no_temp", train=False, from_variant="tgnn_retrained", calibrated=False),
    ]
}


def suffix(window: int) -> str:
    return "" if window == HOUR else f"_{window // 60}m" if window < HOUR else f"_{window // HOUR}h"


def graph_file(dataset: str, window: int) -> Path:
    return DATA / "processed" / f"{dataset}{suffix(window)}.pt"


def ckpt_path(variant: str, seed: int) -> Path:
    return CKPT / variant / f"seed{seed}.pt"


def peak_rss_mb() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1 << 20) if sys.platform == "darwin" else r / (1 << 10), 1)


# ------------------------------------------------------------------------------ prepare


def prepare(verbose: bool = True) -> None:
    import pandas as pd

    from attackpath.data.synthetic import SyntheticConfig, generate
    from attackpath.graph.builder import build_from_tables, save_graphs

    say = print if verbose else (lambda *a, **k: None)
    shift_dir = DATA / "synthetic_shift"
    if not (shift_dir / "events.parquet").exists():
        say(f"generating synthetic_shift: {SHIFT_CONFIG}")
        generate(SyntheticConfig(**SHIFT_CONFIG), shift_dir, verbose=verbose)
    sources = {"synthetic": DATA / "synthetic", "synthetic_shift": shift_dir}
    for ds, src in sources.items():
        for window in sorted({v.window for v in VARIANTS.values()}):
            out = graph_file(ds, window)
            if out.exists():
                continue
            tic = time.time()
            ev, nd = pd.read_parquet(src / "events.parquet"), pd.read_parquet(src / "nodes.parquet")
            at = pd.read_parquet(src / "attacks.parquet")
            graphs = build_from_tables(ev, nd, at, window=window, verbose=False)
            save_graphs(graphs, out)
            del graphs, ev
            gc.collect()
            say(f"built {out.name}: {out.stat().st_size / 1e6:.0f} MB in {time.time() - tic:.0f}s")


# ------------------------------------------------------------------------------ train


def train_one(variant: str, seed: int) -> dict:
    import torch

    from attackpath.graph.builder import load_graphs, split_graphs
    from attackpath.models.train import train

    torch.set_num_threads(1)
    v = VARIANTS[variant]
    out = ckpt_path(variant, seed)
    tic = time.time()
    graphs = load_graphs(graph_file("synthetic", v.window))
    tr, va, _ = split_graphs(graphs, seed=0)
    del graphs, _
    gc.collect()
    res = train(None, str(out), epochs=BUDGET["epochs"], patience=BUDGET["patience"], lr=BUDGET["lr"],
                context=v.context, hop_weight=BUDGET["hop_weight"], seed=seed, model_kwargs=v.kwargs,
                arch=v.arch, train_val=(tr, va), resume=True,
                extra={"variant": variant, "window": v.window})
    info = {"variant": variant, "seed": seed, "seconds": round(time.time() - tic, 1), "peak_rss_mb": peak_rss_mb(),
            "epochs_run": len(res["history"]), "temperatures": res["temperatures"]}
    out.with_suffix(".json").write_text(json.dumps(info, indent=2))
    return info


def run_jobs(jobs: list[tuple[list[str], int, Path]], slots: int) -> list[str]:
    """jobs: (command, cost in slots, log file). Runs them with at most `slots` in use."""
    running: list[tuple[subprocess.Popen, int, str]] = []
    failed: list[str] = []
    queue = list(jobs)
    while queue or running:
        used = sum(c for _, c, _ in running)
        while queue and used + queue[0][1] <= slots:
            cmd, cost, log = queue.pop(0)
            log.parent.mkdir(parents=True, exist_ok=True)
            f = open(log, "a")
            running.append((subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT), cost, log.stem))
            print(f"  start {log.stem}", flush=True)
            used += cost
        time.sleep(2)
        for item in list(running):
            p, _, name = item
            if p.poll() is not None:
                running.remove(item)
                print(f"  {'done ' if p.returncode == 0 else 'FAILED'} {name}", flush=True)
                if p.returncode:
                    failed.append(name)
    return failed


def train_all(only: list[str] | None, seeds: list[int], slots: int) -> list[str]:
    jobs = []
    for v in VARIANTS.values():
        if not v.train or (only and v.name not in only):
            continue
        for s in [x for x in seeds if x in v.seeds]:
            if ckpt_path(v.name, s).exists():
                continue
            cmd = [sys.executable, "-u", "-W", "ignore", "-m", "attackpath.eval.stage2", "train-one", v.name, str(s)]
            jobs.append((cmd, v.cost, CKPT / "logs" / f"{v.name}_seed{s}.log"))
    jobs.sort(key=lambda j: "abl_snap15m" not in j[2].stem)  # longest (15-min) jobs first so they overlap the rest
    print(f"training: {len(jobs)} jobs to run", flush=True)
    return run_jobs(jobs, slots)


# ------------------------------------------------------------------------------ evaluate


def eval_one(variant: str, dataset: str, n_boot: int = 1000) -> None:
    from attackpath.eval.baselines.tgnn import TGNNModel
    from attackpath.eval.harness import evaluate
    from attackpath.eval.run import write_run

    tic = time.time()
    v = VARIANTS[variant]
    src = v.from_variant or v.name
    window = VARIANTS[src].window
    ds = DATASETS[dataset].with_path(graph_file(dataset, window)) if window != HOUR else DATASETS[dataset]
    g = ds.load()
    split = ds.split(g)
    keep = set(split.test_graphs)
    g = [x for x in g if x.graph_id in keep]
    gc.collect()
    seeds = list(VARIANTS[src].seeds)
    model_for_seed = lambda s: TGNNModel(ckpt_path(src, s), calibrated=v.calibrated, name=variant)
    res = evaluate(None, g, split, seeds, n_boot, model_for_seed=model_for_seed)
    train_info = [json.loads(ckpt_path(src, s).with_suffix(".json").read_text()) for s in seeds]
    describe = {**model_for_seed(seeds[0]).describe(), "checkpoint": str(CKPT / src / f"seed{{{seeds[0]}..{seeds[-1]}}}.pt"),
                "retrained_per_seed": True, "group": v.group, "window": window}
    write_run(dataset, variant, describe, res, split, seeds, n_boot, RESULTS, tic, extra={"training": train_info})


def evaluate_all(slots: int, force: bool = False) -> list[str]:
    jobs = []
    for v in VARIANTS.values():
        for ds in v.datasets:
            if not force and (RESULTS / "runs" / ds / f"{v.name}.json").exists():
                continue
            cmd = [sys.executable, "-u", "-W", "ignore", "-m", "attackpath.eval.stage2", "eval-one", v.name, ds]
            jobs.append((cmd, 1, CKPT / "logs" / f"eval_{v.name}_{ds}.log"))
    # heuristics + the original checkpoint, re-run so every JSON carries per-hop values
    for ds in MAIN:
        cmd = [sys.executable, "-u", "-W", "ignore", "-m", "attackpath.eval.run", "--dataset", ds, "--model", "all"]
        jobs.append((cmd, 1, CKPT / "logs" / f"eval_heuristics_{ds}.log"))
    print(f"evaluation: {len(jobs)} jobs", flush=True)
    return run_jobs(jobs, slots)


def status() -> None:
    for v in VARIANTS.values():
        if not v.train:
            continue
        done = [s for s in v.seeds if ckpt_path(v.name, s).exists()]
        part = [s for s in v.seeds if Path(str(ckpt_path(v.name, s)) + ".partial").exists()]
        secs = [json.loads(ckpt_path(v.name, s).with_suffix(".json").read_text())["seconds"] for s in done]
        avg = f", avg {sum(secs) / len(secs) / 60:.1f} min/run" if secs else ""
        print(f"{v.name:<18} done {done} in progress {part}{avg}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prepare")
    t = sub.add_parser("train")
    t.add_argument("--only", default="", help="comma-separated variants")
    t.add_argument("--seeds", default=",".join(map(str, SEEDS)))
    t.add_argument("--slots", type=int, default=4)
    e = sub.add_parser("evaluate")
    e.add_argument("--slots", type=int, default=4)
    e.add_argument("--force", action="store_true")
    a_ = sub.add_parser("all")
    a_.add_argument("--slots", type=int, default=4)
    sub.add_parser("status")
    o = sub.add_parser("train-one")
    o.add_argument("variant")
    o.add_argument("seed", type=int)
    v = sub.add_parser("eval-one")
    v.add_argument("variant")
    v.add_argument("dataset")
    a = p.parse_args(argv)

    from attackpath.eval.report import write_results_md

    if a.cmd == "prepare":
        prepare()
    elif a.cmd == "train":
        only = [x for x in a.only.split(",") if x]
        return 1 if train_all(only, [int(x) for x in a.seeds.split(",")], a.slots) else 0
    elif a.cmd == "evaluate":
        failed = evaluate_all(a.slots, a.force)
        print(f"wrote {write_results_md(RESULTS)}")
        return 1 if failed else 0
    elif a.cmd == "all":
        tic = time.time()
        prepare()
        failed = train_all(None, SEEDS, a.slots)
        if failed:
            print(f"training FAILED for {failed}; not evaluating")
            return 1
        failed = evaluate_all(a.slots)
        print(f"wrote {write_results_md(RESULTS)}")
        print(f"stage 2 finished in {(time.time() - tic) / 60:.0f} min")
        return 1 if failed else 0
    elif a.cmd == "status":
        status()
    elif a.cmd == "train-one":
        print(json.dumps(train_one(a.variant, a.seed)))
    elif a.cmd == "eval-one":
        eval_one(a.variant, a.dataset)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
