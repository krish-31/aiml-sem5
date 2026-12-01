# Decisions log

Product and research decisions for growing Lateralis into a self-hosted security platform.
Background and evidence for each item: [the platform research report](reports/Lateralis%20platform%20research.md).

## Confirmed (2026-11-21)

| # | Topic | Decision |
|---|---|---|
| 1 | Product core | Grow Lateralis. The temporal-GNN attack-path engine stays the core; the platform is built around it. |
| 2 | Agents | All four: analyst/triage, response (human approval before any action), red-team (Docker lab only), chat copilot. |
| 3 | LLM backend | Free-tier hosted LLM APIs only. No paid usage. |
| 4 | LLM privacy | Pseudonymize hostnames, usernames, IPs and similar identifiers with reversible tokens before any data leaves the machine. |
| 5 | Delivery | Self-hosted: Docker Compose bundle plus a local API. Demo section runs locally. No hosted SaaS. |
| 6 | Attack lab | Pure Docker lab (Linux containers, Samba AD domain controller), no Windows VMs. |
| 7 | Data and evaluation | Real datasets and rigorous evaluation are required. No deadline pressure. |
| 8 | "Real data" scope | LANL 2015 and DARPA OpTC, **plus** emulated-attack telemetry from the Docker lab, all count as real data for training and evaluation. → *revised, see #24–#26* |
| 9 | Headline results | Report **both** next-hop forecasting (Hits@k, MRR) and detection (event-level AP, AUC) as headline results. |
| 10 | Disk budget | Enough for LANL and an OpTC subset (88 GB free on C:). LMDG (253 GB+) is **dropped**. → *revised, see #23* |
| 11 | Lateralis licence | Apache-2.0 (no preference stated; chosen for adoption and simplicity). |
| 12 | Research write-up | Markdown in the repo under `docs/research/`. |
| 13 | Data location | `C:\lateralis-data`, outside OneDrive, read from the `LATERALIS_DATA` environment variable. → *revised, see #27* |
| 14 | LANL files | Use all five: auth, redteam, flows, proc and dns (~12 GB compressed). → *revised, see #24* |
| 15 | Graph type on LANL | Heterogeneous user + computer graph, with a computer-only ablation. |
| 16 | Agent framework | LangGraph (`interrupt()` for approvals). |
| 17 | Gemini free tier | Only for lab, synthetic and docs data, never customer logs. |
| 18 | Observability | Arize Phoenix locally (Elastic License 2.0). |
| 19 | SOAR in the bundle | Built-in action executor, with Shuffle as an optional profile. |
| 20 | Local LLM role | Ollama as tool-less log summariser and offline copilot fallback. → *revised, see #31* |
| 21 | Market framing | Generic, with an India section (DPDP Act, CERT-In). |
| 22 | Defense recommender scope | Recommend, then execute through the response agent after human approval. |

Decisions 13–22 confirmed on 2026-11-21 (15–22 were proposed defaults A–H, accepted as-is).
The build plan that follows from them is in [ROADMAP.md](../../ROADMAP.md).

## Revised (2026-12-01)

The build moved to an 8 GB Apple Silicon Mac and the large downloads proved impractical. These
decisions follow the "What changed from the roadmap" table in [BUILD_PLAN.md](../BUILD_PLAN.md)
and replace the earlier ones where marked.

| # | Topic | Decision |
|---|---|---|
| 23 | Hardware budget | 8 GB RAM Apple Silicon Mac (arm64), ~38 GB free disk. Every stage measures peak RAM; arm64 images only. Replaces the 16 GB Windows assumption in #10. |
| 24 | LANL | Real-data run **deferred**: only `redteam.txt.gz` is downloaded (749 events, days 1–29); `auth.txt.gz` (7.2 GB) was too slow. The Phase 1 pipeline stays and can run later. Revises #8 and #14. |
| 25 | DARPA OpTC | **Deferred**, not part of this build (~1 TB). Revises #8. |
| 26 | Main real-data source | The Docker lab. Lab campaigns carry the real-data results; no LANL or OpTC numbers, so no direct comparison with published Euler/Argus figures. Revises #8. |
| 27 | Data location | `~/lateralis-data` on macOS (`C:\lateralis-data` remains the Windows alternative), still read from `LATERALIS_DATA`. Revises #13. |
| 28 | Storage | DuckDB + Parquet event store and a SQLite app database, instead of Postgres + Apache AGE. |
| 29 | Lab attacks | Scripted attack chains that also write ground truth, instead of Caldera. |
| 30 | Wazuh | Dropped (too heavy alongside the lab). |
| 31 | Local LLM | Ollama with small models only (3–4B), never while the lab is running. Revises #20. |
