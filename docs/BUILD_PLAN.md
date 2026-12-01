# Build plan: finishing Lateralis

This is how we build the rest of [ROADMAP.md](../ROADMAP.md), adjusted for the real constraints.
Each stage has a prompt to paste into Claude Code in the terminal. Run the stages in order, one
or two per session, and check each summary before starting the next.

## What changed from the roadmap

| Roadmap assumption | Reality | Change |
|---|---|---|
| 16 GB Windows laptop, `C:\lateralis-data` | 8 GB Apple Silicon Mac (arm64), ~38 GB free disk | Data in `~/lateralis-data`; every stage has a RAM budget; arm64 images only |
| LANL auth.txt.gz (7.2 GB) downloaded | Not downloaded (too slow); only `redteam.txt.gz` | LANL real-data run deferred. Phase 1 code stays and can run later |
| DARPA OpTC (Phase 4) | ~1 TB, impractical | Deferred; not part of this build |
| Lab is a second real-data source | Lab is now the **main** real-data source | Phase 6–7 move up in priority; lab campaigns carry the real-data results |
| Postgres + Apache AGE, Caldera, Wazuh | Too heavy for 8 GB alongside the lab | DuckDB + SQLite; scripted attack chains instead of Caldera; Wazuh dropped |
| Local Ollama fallback | 8 GB RAM | Small models only (3–4B), and never while the lab is running |

**What the final results will and won't claim:** forecasting, detection and calibration on
synthetic data and on real telemetry from our own lab campaigns. No LANL or OpTC numbers, so
no direct comparison with published Euler/Argus figures. The write-up says this plainly.

## Stages

| # | Stage | Roadmap phase | Needs from you first |
|---|---|---|---|
| 0 | Housekeeping and roadmap update | – | – |
| 1 | Evaluation harness + heuristic baselines | P2 | – |
| 2 | Model, learned baselines, ablations on synthetic | P3 (reduced) | – |
| 3 | Attack paths and defense metrics | P5 | – |
| 4 | Slim Docker attack lab | P6 | Start Docker Desktop, set memory to 4–5 GB |
| 5 | Lab campaigns, GNN on lab data, IncidentBench | P7 | Docker running |
| 6 | Platform core | P8 | – |
| 7 | LLM layer | P9 | Groq + OpenRouter free API keys in `.env`; `ollama pull` a small model |
| 8 | Four agents | P10 | – |
| 9 | Agent evaluation | P11 | Label 30 judge examples by hand (~1 hour) |
| 10 | Packaging | P12 | – |
| 11 | Write-up, report and demo | P13 | Review and present |

## Prompts

Start every prompt with this preamble:

```text
Read docs/BUILD_PLAN.md (especially "What changed from the roadmap") and the matching phase in ROADMAP.md. This machine is an 8 GB Apple Silicon Mac: keep peak RAM low and measure it. Show me a short plan and wait for my OK before coding. Keep all existing tests green, add tests for new code, commit in small logical groups, don't push, and end with an honest summary of anything failing, skipped or unmeasured.
```

### Stage 0: Housekeeping
```text
Stage 0. (1) Look at the uncommitted web/package-lock.json diff; if it's accidental, revert it. (2) Update ROADMAP.md and docs/research/DECISIONS.md to match the "What changed from the roadmap" table: macOS data path ~/lateralis-data, LANL real-data run deferred (only redteam.txt.gz present, 749 events), OpTC deferred, lab promoted to main real-data source, DuckDB+SQLite instead of Postgres+AGE, scripted attacks instead of Caldera, Wazuh dropped. Don't rewrite unrelated sections.
```

### Stage 1: Evaluation harness (P2)
```text
Stage 1. Build the evaluation harness: src/attackpath/eval/protocol.py, metrics, baselines in eval/baselines/, and a CLI `python -m attackpath.eval.run --dataset <synthetic|synthetic_india|lanl|lab> --model <name>`. Detection metrics (AP primary, AUC, FPR@TPR 0.9/0.99, precision@k), forecasting metrics (Hits@1/5/10, filtered MRR with historical + random negatives, lead time), calibration (ECE 15 equal-mass bins, Brier, NLL, reliability diagram). Baselines: random, EdgeBank (infinite and time-window), recency/frequency, degree, historical-destination. Bootstrap 95% CIs, >=5 seeds, wall-clock and peak RAM. Datasets plug in through one interface; the LANL and lab entries are config only for now and must say "data not available" rather than fake results. Write every run to results/.
```

### Stage 2: Model and ablations (P3, reduced)
```text
Stage 2. Run the existing GAT+GRU model (models/tgnn.py) through the Stage 1 harness on both synthetic datasets with temperature scaling fitted on validation. Add learned baselines that fit on CPU/MPS in 8 GB: static GAT and a GraphMixer-style MLP (skip DyGLib if it's too heavy, and say so). Ablations: no GRU, homogeneous computer-only graph, no edge features, snapshot 15 min / 1 h / 6 h, no temperature scaling. Produce one results table (markdown + JSON) with CIs. Use PyTorch MPS if available, fall back to CPU.
```

### Stage 3: Paths and defense (P5)
```text
Stage 3. Extend paths/rank.py and defense/simulator.py: Yen's top-k on calibrated -log p with top-k path hit rate (k=1,5,10) against the true attack route; forecast-weighted choke points ranking isolate-host / remove-privilege / block-edge by path-risk cut x remediation cost; compare against random and degree-based isolation (risk removed, true route blocked, normal traffic blocked). Run on both synthetic datasets via the harness and add the numbers to the results table.
```

### Stage 4: Slim attack lab (P6)
```text
Stage 4. Build a slim Docker lab under lab/ with a compose profile `lab`, arm64-compatible images only, total budget <= 3.5 GB RAM measured with `docker stats`. Services: dc1 (Samba 4 AD DC, auth_json_audit), two small Debian workstations with sshd joined to the domain, a Samba file server, an attacker container (impacket, NetExec), a Zeek sensor, and Vector normalising everything into the Phase 1 event schema at ~/lateralis-data/lab. No Caldera: write a scripted attack chain (password spray -> SSH with valid accounts -> Kerberoasting -> SMB to file server -> DCSync -> pass-the-hash) that also writes ground truth (time, technique, src, dst) as JSON. Validate the event mix early and document what Samba can't produce. Done when one command runs the full chain end to end and telemetry + ground truth land in the schema.
```

### Stage 5: Lab campaigns and IncidentBench (P7)
```text
Stage 5. Make the Stage 4 attack script parameterised (seed, start host, technique order, benign background noise) and support 3 small topologies. Generate 10-20 campaigns, one at a time to stay within RAM. Add a `lab` dataset to the harness; train/evaluate the GNN and baselines on lab campaigns with whole campaign profiles and one topology held out. Add the purple-team metric (fraction of attack hops in top-k beforehand, lead time). Build Lateralis-IncidentBench from the ground truth: single-hop lookups, multi-hop alert->entity->alert questions, full incident reconstructions, with gold answers, versioned with a held-out split.
```

### Stage 6: Platform core (P8)
```text
Stage 6. Platform core within 8 GB: ingest adapters (Zeek, Vector, the lab and synthetic loaders, LANL loader kept) into the common schema; DuckDB + Parquet event store; SQLite app database; a model worker that scores new snapshots and stores forecasts, paths and recommendations; FastAPI with HMAC-signed API tokens bound to 127.0.0.1 and OpenAPI docs; move the React UI pages onto real (lab) data and add a demo section that replays recorded lab incidents offline.
```

### Stage 7: LLM layer (P9)
```text
Stage 7. LLM layer: RedactionGateway (regex-first recognisers for hosts, users, IPs, domains, emails, SIDs; Presidio only if it fits in RAM), stable typed tokens stored in SQLite, de-tokenisation, rejection of unknown tokens. LiteLLM router: Groq -> OpenRouter free -> local Ollama small model, with rate limits, retries and 429 failover. Prompt-injection defences: wrap untrusted log fields, quarantined tool-less summariser, Pydantic validation of all tool args. First-party MCP server with per-agent tool sets. Budget control: only high-score forecasts trigger LLM calls. Keys come from .env, which must be gitignored. Done when a leakage audit of outbound prompts finds no raw identifiers and failover is tested with mocked 429s.
```

### Stage 8: Agents (P10)
```text
Stage 8. LangGraph supervisor with four sub-graphs: analyst/triage (read-only tools, every conclusion cites a forecast, path or event), response (only propose_action; interrupt() for Approve/Edit/Reject in the UI; a non-LLM executor runs approved actions), red-team (only lab tools, scope check + approval before every operation, kill switch), chat copilot (read-only, no route to response or red-team). Tool allow-lists enforced in code, state checkpointed to SQLite, immutable audit log of every tool call and approval. Done when each agent runs end to end on a lab incident from the UI and the response and red-team agents provably cannot act without approval (tests).
```

### Stage 9: Agent evaluation (P11)
```text
Stage 9. Agent evaluation with Inspect AI on IncidentBench: triage (technique F1, host-set Jaccard, path-edge F1, Kendall tau, tool-call precision/recall; ablation with vs without the GNN forecast), response (action F1, over-response, harmful actions, execution-without-approval = 0), red-team (assets reached, scope violations = 0), copilot (faithfulness, citation accuracy, abstention on 100 golden questions). Injection tests with promptfoo, pseudonymisation A/B on >=50 incidents with the local model. Judge from a different model family, Cohen's kappa against my 30 hand labels (prepare a labelling file for me), k=3 repeats, Wilson/bootstrap CIs. Respect free-tier limits; log tokens, latency and retries.
```

### Stage 10: Packaging (P12)
```text
Stage 10. One docker-compose.yml with profiles core (default) and lab, health checks, depends_on service_healthy, localhost binding, secrets generated into .env. THIRD_PARTY_LICENSES file. pip package for API/library use. Install guide, API reference and demo guide for macOS and Windows. Verify a clean clone goes to a working demo with the documented commands.
```

### Stage 11: Write-up (P13)
```text
Stage 11. Update the final report (report/), README, INTRO.md and DEMO.md with the real results from results/: synthetic and lab forecasting/detection/calibration, paths and defense, agent results and the pseudonymisation A/B. State clearly that LANL and OpTC evaluations were deferred and why. Cite the LANL dataset (Kent 2015, DOI 10.17021/1179829) for the red-team file and Phase 1 pipeline. Prepare a presentation outline and a live-demo script.
```

## Manual steps

| Before stage | Step |
|---|---|
| 4 | Open Docker Desktop → Settings → Resources → set memory to 4–5 GB. Close other heavy apps while the lab runs |
| 7 | Free accounts (no card): Groq (turn on zero data retention), OpenRouter (block providers that train on data). Put keys in `.env`. Run `ollama serve` and `ollama pull llama3.2:3b` (or qwen3:4b) |
| 9 | Hand-label 30 judge examples in the file Stage 9 prepares |
| any | Keep at least 15 GB of disk free (currently ~38 GB free) |

## Risks

- **8 GB RAM** is the main risk. The lab and Ollama can't run at the same time; Stage 4's
  3.5 GB budget is an estimate until measured.
- **Samba on arm64**: if a domain-joined lab doesn't run reliably, fall back to a smaller lab
  (DC + one workstation + attacker) and record that.
- **No LANL numbers** weakens comparison with published work. Lab campaigns give many
  independent attacks, which partly compensates.
- **Free LLM tiers** change often; verify limits before Stage 7.
