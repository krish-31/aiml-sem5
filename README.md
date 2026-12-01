# Temporal Graph Learning for Cyber Attack-Path Forecasting and Adaptive Defense

**Lateralis** (from *lateral movement*): forecasts an attacker's next hop through a network and recommends how to cut it off.

AI & ML course project (IS353IA, Lab Part B), 2026–27, by Krrish Agarwal.

The system treats a company network as a graph that changes over time (users and machines are
nodes, logins and connections are edges). A temporal graph neural network learns from past
activity to predict an attacker's next hop. The system then ranks the most likely attack paths
to critical assets and recommends a defensive action, such as isolating a machine or removing a
privilege.

See [ROADMAP.md](ROADMAP.md) for the full build plan, and [docs/research/](docs/research/README.md)
for the research on turning Lateralis into a self-hosted platform with LLM agents, evaluated on
real data (datasets, baselines, open-source stack, agents, evaluation, competitors).

## Setup
```bash
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e ".[dev,ml,app]"
```

## Run the whole pipeline
```bash
.venv/bin/python -m attackpath.data.synthetic --n-graphs 300   # 1. fake networks with labeled attacks
.venv/bin/python -m attackpath.graph.builder                   # 2. hourly graph snapshots
.venv/bin/python -m attackpath.models.train                    # 3. train + calibrate the temporal GNN
.venv/bin/python -m attackpath.eval.evaluate                   # 4. test-set metrics vs baselines
.venv/bin/python -m attackpath.api.server                     # 5. web app at http://127.0.0.1:8000
.venv/bin/python -m pytest -q                                  # tests
```
**Website and simulation (no install):** open [demo/index.html](demo/index.html) for the product page
with download and setup steps, and [demo/simulation.html](demo/simulation.html) for the attack
simulation. The presenter script and controls are in [demo/PRESENTATION.md](demo/PRESENTATION.md).

## Real data: LANL
Large data never goes in the repo. Set `LATERALIS_DATA` to a folder outside it (the loaders stop with an error if it is unset),
then download `auth.txt.gz` and `redteam.txt.gz` from https://csr.lanl.gov/data/cyber1/ into `$LATERALIS_DATA/raw/lanl/`:
```bash
export LATERALIS_DATA=~/lateralis-data                     # Windows: setx LATERALIS_DATA C:\lateralis-data
.venv/bin/python -m attackpath.data.lanl --chains-only     # seconds: how many multi-hop red-team paths exist
.venv/bin/python -m attackpath.data.lanl --dev-subset      # days 0-30: day Parquet + 60/30/15-min snapshots + stats
.venv/bin/python -m attackpath.data.lanl                   # same, all 58 days
.venv/bin/python -m attackpath.data.lanl --model-slice     # small extract for the current GNN
.venv/bin/python -m attackpath.graph.builder --in $LATERALIS_DATA/processed/lanl_model_slice --out data/processed/lanl.pt
```
The default filter is the Larroche fair protocol (remote LogOn events, machine accounts and failures kept); `--policy legacy`
restores the Phase 0 filter (successful logons by human accounts). Red-team counts after every filter step, node counts,
time span and peak RAM go to `results/data_stats_lanl.json`. Outputs: `$LATERALIS_DATA/processed/lanl/auth/day=NNN.parquet`
(common event schema, `src/attackpath/data/schema.py`) and `$LATERALIS_DATA/snapshots/lanl/auth_{60,30,15}min.parquet`.

See [DEMO.md](DEMO.md) for a walkthrough script and **[docs/Lateralis_Manual.pdf](docs/Lateralis_Manual.pdf)** for the full user manual, tech stack, dataset and next steps. The exported dataset is in [dataset/](dataset/).

## Code map
| Stage | File |
|---|---|
| Synthetic networks + attacks | `src/attackpath/data/synthetic.py` |
| Common event schema (OCSF 3002/4001) | `src/attackpath/data/schema.py` |
| LANL loader (real logs) | `src/attackpath/data/lanl.py` |
| Snapshot aggregation (60/30/15 min) | `src/attackpath/data/aggregate.py` |
| Hourly heterogeneous graphs | `src/attackpath/graph/builder.py` |
| Temporal GNN (GAT + GRU) | `src/attackpath/models/tgnn.py` |
| Training + calibration | `src/attackpath/models/train.py` |
| Top-k attack paths (Yen) | `src/attackpath/paths/rank.py` |
| Defense simulator | `src/attackpath/defense/simulator.py` |
| End-to-end forecast | `src/attackpath/inference.py` |
| Event log with path-aware flags | `src/attackpath/eventlog.py` |
| PDF incident reports | `src/attackpath/report.py` |
| Evaluation + baselines | `src/attackpath/eval/evaluate.py` |
| API (FastAPI) | `src/attackpath/api/server.py` |
| Web app (overview, console, event log, reports, results, method) | `web/` |
| Older Streamlit dashboard (backup) | `app/dashboard.py` |

## Datasets
- [LANL 2015 Comprehensive, Multi-Source Cyber-Security Events](https://csr.lanl.gov/data/cyber1/) (primary, real enterprise data, CC0)
- [DARPA OpTC](https://github.com/FiveDirections/OpTC-data) (secondary, cross-environment check)
- Telemetry from the project's Docker attack lab (emulated multi-hop attacks, planned)
- Synthetic attack graphs generated by this repo (smoke tests)

Why these and not CICIDS2017 or UNSW-NB15: see [the research report](docs/research/reports/Lateralis%20platform%20research.md).
Data files are not committed. The synthetic data currently goes in `data/` (git-ignored); real
datasets live in `~/lateralis-data` (Windows: `C:\lateralis-data`), outside the repo (see [ROADMAP.md](ROADMAP.md), Phase 1).
