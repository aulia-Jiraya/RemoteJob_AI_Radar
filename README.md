# 📄 README.md — Full Rewrite (Professional)

<div align="center">

# 🛰️ RemoteJob AI Radar

### Autonomous, Zero-Cost Career Intelligence for Remote AI Roles

*Scouts global remote job boards, extracts clean content, evaluates every listing against your profile with LLMs — and delivers only the high-signal matches to Telegram.*

[![Pipeline](https://img.shields.io/github/actions/workflow/status/aulia-Jiraya/RemoteJob_AI_Radar/radar.yml?branch=main&label=pipeline&logo=githubactions&logoColor=white)](https://github.com/aulia-Jiraya/RemoteJob_AI_Radar/actions)
[![Version](https://img.shields.io/badge/version-1.4.0-blue)](https://github.com/aulia-Jiraya/RemoteJob_AI_Radar/releases)
[![Python](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Cost](https://img.shields.io/badge/runtime%20cost-%240-informational)](https://github.com/aulia-Jiraya/RemoteJob_AI_Radar)

</div>

---

## 🎯 What It Does

RemoteJob AI Radar is a fully autonomous job-hunting pipeline that runs on **GitHub Actions** every 3 hours — no servers, no databases, no paid infrastructure. It:

1. **Collects** remote job listings from 7 direct sources + multi-engine search dorking
2. **Deduplicates** against a persistent 30-day state with URL normalization and redirect unwrapping
3. **Pre-filters** locally with regex to conserve LLM tokens
4. **Enriches** each listing with clean Markdown extracted from the job page (Trafilatura)
5. **Scores** each listing 1–100 against your candidate profile via LLM (Gemini)
6. **Notifies** you via Telegram with rich HTML cards, tailored pitch hooks, and execution summary
7. **Persists** state back into the repository for the next cycle

---

## ✨ Core Features

| | Feature | Description |
|---|---------|-------------|
| 🎯 | **Precision AI Matchmaking** | Scores every role against your headline, skills, timezone & remote-work eligibility — filtered to only what matters. |
| ✍️ | **Ready-to-Send Pitch Hooks** | Every qualified opportunity ships with a tailored English opening pitch you can copy-paste into applications. |
| 🩺 | **Pre-Flight LLM Health Check** | Verifies endpoint connectivity before each scan; sends a Telegram alert and halts cleanly if the LLM is unreachable. |
| 🛡️ | **Dual-Model Cascade** | `gemini-3.5-flash-lite` primary → `gemini-3.8-flash` automatic fallback for uninterrupted scoring. |
| ⚡ | **Bounded HTTP 429 Handling** | Rate limits respect `Retry-After`, capped and bounded — final attempt cascades to the fallback model. Runners never hang. |
| 🧠 | **Smart State Memory** | Tracks evaluated listings in `data/seen_jobs.json` with 30-day retention — no duplicate alerts. |
| 🧹 | **Local Regex Pre-Filter** | Early title/description filtering before LLM invocation to conserve tokens. |
| 📄 | **Smart HTML → Markdown Extraction** | Trafilatura content extraction per job, individually isolated — one failure never halts the batch. |
| 🔄 | **Multi-Source Fetching** | 7 direct APIs/ATS (Remotive, ArbeitNow, RemoteOK, WeWorkRemotely, HackerNews, Greenhouse, Lever) + Search Dorking (SearXNG → DDGS fallback + FreeSerp). |
| 🧪 | **Config-Driven Tuning** | Every operational constant lives in `config/profile.yaml` — no code change to tune. |
| 💸 | **Zero Infrastructure Overhead** | Fully hosted on GitHub Actions at **$0** (free for public repositories). Scheduled every 3 hours. |

---

## 🏗️ Architecture

The pipeline in `src/main.py` executes nine sequential stages:

```
[Cron: 0 */3 * * *  |  Manual: workflow_dispatch]
                     │
                     ▼
  0. Pre-flight LLM Health Check  ──fail──►  Telegram alert + halt (no silent data loss)
                     │ ok
                     ▼
  1. Job Ingestion (Direct APIs / ATS / RSS)
     + Search Dorking (SearXNG → DDGS fallback → FreeSerp)
                     │
                     ▼
  2. Deduplication & Normalization  (src/state.py)
     URL normalize · redirect unwrap · 30-day retention
                     │
                     ▼
  3. Local Regex Pre-Filter  (src/prefilter.py)
                     │
                     ▼
  4. Smart Content Enrichment  (src/extractor.py)
     Trafilatura HTML → Markdown, isolated per job
                     │
                     ▼
  5. Batch AI Scoring  (src/ai_scorer.py)
     Dynamic batches · model cascade · bounded retries
                     │
                     ▼
  6. State Persist  (data/seen_jobs.json)   ◄── committed BEFORE notifications
                     │
                     ▼
  7. Telegram Notification  (src/notifier.py)
     Status summary · HTML job cards
                     │
                     ▼
  8. Auto-Commit workflow push  (git push, 3× retry + rebase)
```

---

## 🛡️ Reliability Hardening (v1.4.0)

The **1.4.0** release is a hardening pass. Every item below has been exercised in production:

| # | Safeguard | What it prevents |
|---|-----------|------------------|
| 1 | **SearXNG 2-layer detection** — `unresponsive_engines` check + `normalize_url` result filter | Garbage redirect URLs (e.g. `http://url/?opi=...`) no longer starve the DDGS fallback |
| 2 | **DDGS timeout that actually times out** — `executor.shutdown(wait=False)` | `ThreadPoolExecutor` context-manager never blocks the pipeline on a hung query |
| 3 | **State persisted *before* Telegram dispatch** | No duplicate notifications if `save()`/`push()` fails after a card is sent |
| 4 | **Repair-on-load URL normalization** | Malformed persisted URLs (`http:///...`) are recovered or dropped at boot — self-healing state |
| 5 | **Partial batch result handling** — only job_ids actually returned by the LLM are marked processed | Silent 30-day job loss when LLM drops a job from a batch |
| 6 | **Health-check config error wrapping** | Missing API key now still triggers Telegram alert instead of masking the failure |
| 7 | **Telegram resilience** — bounded 429 retry + `retry_after` cap · UTF-16-aware safe truncation · HTML → plain fallback preserving links · card pacing 1.0 s | Lost messages on rate limits · 400 "can't parse entities" · mid-tag truncation |
| 8 | **Workflow `concurrency` guard** | Cron tick and manual `workflow_dispatch` race on `seen_jobs.json` |
| 9 | **`timeout-minutes: 45`** | Bounded runner cost; realistic worst-case retry profile fits |
| 10 | **`git push` retry + rebase (3×)** | Non-fast-forward rejection leaves remote state stale |
| 11 | **SearXNG `outgoing.request_timeout: 10s`** | Empty result pages caused by engines answering after the default 2–4 s window |
| 12 | **Freshness window `day` → `week`** (SearXNG + DDGS) | Jobs lost to 1–2-day indexing lag |
| 13 | **`max_results_per_query: 15`** | Top-N starvation after widening the freshness window |
| 14 | **Docker image pinned to dated tag** | Silent breakage by mutable `:latest` pulls |
| 15 | **All operational constants → `profile.yaml`** | Config edits require zero code changes (and survive bad YAML via layered fallbacks) |

---

## 🔍 Search Dorking: Fallback Chain

Search dorking is the widest net in the pipeline. Each query walks a three-tier chain:

```
  ┌─────────────── SearXNG (ephemeral container, pinned image) ───────────────┐
  │  Layer 1 · unresponsive_engines — if ALL primary engines are dead: skip   │
  │  Layer 2 · normalize_url — filter unusable/redirect results               │
  └───────────────────────────────┬───────────────────────────────────────────┘
                                  │ 0 usable results?
                                  ▼
  ┌─────────────── DDGS fallback (thread + hard timeout) ────────────────────┐
  └───────────────────────────────┬───────────────────────────────────────────┘
                                  │
                                  ▼
  ┌─────────────── FreeSerp — global web dorking + startup discovery ────────┐
  └───────────────────────────────────────────────────────────────────────────┘
```

**Real-world engine behaviour (observed from GitHub Actions IPs):** `google`, `duckduckgo` and `brave` are frequently blocked (access denied / CAPTCHA / rate limited) — `bing` and `qwant` carry most queries, and DDGS catches whatever falls through. The pipeline is designed to keep producing results as long as *any* tier responds.

---

## ⚙️ Configuration Reference

All tuning lives in `config/profile.yaml`:

| Block | Key knobs | Default |
|-------|-----------|---------|
| `candidate` | headline, work preference, timezone, core skills | — |
| `scoring` | `min_score`, `max_cards_per_run`, `max_candidates_per_run`, `batch_size`, `state_retention_days` | 72 · 12 · 100 · 6 · 30 |
| `prefilter` | `title_include_patterns`, `include_patterns`, `exclude_patterns` (regex) | — |
| `direct_sources` | enable flags, RSS URLs, ATS boards (`greenhouse_boards`, `lever_boards`) | — |
| `search_dorking` | `max_results_per_query`, `delay_seconds`, 15 dorking queries, FreeSerp block | 15 · 2.0 |
| `extractor` | `max_chars`, `fetch_timeout_seconds`, `min_extracted_length`, `min_description_length` | 3500 · 12.0 · 60 · 350 |
| `llm` | `timeout_seconds`, `max_retries`, `retry_after_default_seconds`, `outer_backoff_seconds`, `inter_batch_delay_seconds`, `health_check_max_tokens`, `description_truncate_chars` | 75.0 · 3 · 30 · 8 · 3.0 · 10 · 2500 |
| `notifier` | `safe_message_length`, `request_timeout_seconds`, `card_pacing_seconds`, `max_429_retries`, `default_retry_after_seconds`, `max_retry_after_seconds` | 4000 · 15.0 · 1.0 · 3 · 30.0 · 90.0 |
| `scraping` | `batch_size` | 6 |

**Example — tune the LLM layer without touching code:**

```yaml
llm:
  timeout_seconds: 75.0
  max_retries: 3
  retry_after_default_seconds: 30
  outer_backoff_seconds: 8
  inter_batch_delay_seconds: 3.0
  health_check_max_tokens: 10
  description_truncate_chars: 2500
```

Config loaders are **self-contained per module** (`@lru_cache` + layered fallbacks) — a malformed YAML can never break the pipeline; values fall back to safe defaults.

---

## 🔑 Prerequisites (Bring Your Own Keys)

This project runs on a **BYOK** model. You provide three credentials:

| Secret | How to obtain |
|--------|---------------|
| `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com/) → API keys |
| `TELEGRAM_BOT_TOKEN` | [@BotFather](https://t.me/BotFather) → `/newbot` |
| `TELEGRAM_CHAT_ID` | [@userinfobot](https://t.me/userinfobot) — *send `/start` to your new bot first* |

**Models (env-routed in `radar.yml`):**
`GEMINI_MODEL="gemini-3.5-flash-lite"` → fallback `GEMINI_FALLBACK_MODEL="gemini-3.8-flash"`, via Google's OpenAI-compatible endpoint
`https://generativelanguage.googleapis.com/v1beta/openai/chat/completions`.

---

## 🚀 Quick Start

### 1 · Add repository secrets
**Settings → Secrets and variables → Actions** → add the three secrets above.

### 2 · Set workflow permissions
**Settings → Actions → General → Workflow permissions** → select **Read and write**.

### 3 · Trigger your first scan
The workflow runs every 3 hours automatically (`cron: "0 */3 * * *"`).
To run it now: **Actions → RemoteJob AI Radar → Run workflow → branch `main`**.

### 4 · Tune your profile
Edit `config/profile.yaml` — skills, minimum score, queries, thresholds. No redeploy needed.

### 5 · (Optional) Update the pinned SearXNG image
The image is pinned to a dated tag (`searxng/searxng:2026.12.19-d32e8c0b9`).
To bump: pick the newest dated tag from [Docker Hub tags](https://hub.docker.com/r/searxng/searxng/tags),
replace the tag in `.github/workflows/radar.yml`, commit.

---

## 📈 Observability — What to Grep in a Run

Every run logs a structured trail. Key markers in the **"Run RemoteJob_AI_Radar pipeline"** step:

| Log marker | Meaning |
|------------|---------|
| `State repair on load: recovered=X dropped=Y kept=Z` | One-time state self-heal (only when changes occur) |
| `SearXNG unresponsive_engines: [...]` | Which searchengines failed this cycle + reason |
| `SearXNG: filtered out N garbage URL(s)` | Layer-2 redirect filter activity |
| `SearXNG query #N returned X results` | Per-query coverage |
| `DDGS fallback query #N returned Y results` | Fallback tier activity |
| `Batch #N processed via gemini-…: X/Y jobs scored` | LLM batch outcome (a `LLM skipped` warning = jobs deferred to next cycle, by design) |
| `State persisted before Telegram notification` | Save-before-notify ordering confirmed |
| `Telegram delivery incomplete: …` | ⚠️ Should not appear — indicates lost cards (state already persisted) |
| `Qualified jobs (score ≥ 72): N` | Final shortlist count |

---

## 🗂️ File Responsibility Map

| File | Responsibility |
|------|----------------|
| `src/main.py` | Pipeline orchestrator (9 stages, error handling, save-before-notify ordering) |
| `src/models.py` | Pydantic validation schemas (`JobItem`, `ScoredJob`, `BatchScoreResponse`) |
| `src/state.py` | Persistent state store: URL normalization, redirect unwrapping, repair-on-load, 30-day pruning |
| `src/ai_scorer.py` | LLM communication: health check, batch scoring, model cascade, bounded retries, JSON validation |
| `src/extractor.py` | Trafilatura HTML→Markdown extraction, per-job isolation, config-driven limits |
| `src/prefilter.py` | Regex rule engine (title/include/exclude) aligned with candidate profile |
| `src/notifier.py` | Telegram message generator + sender (429 retry, safe truncation, HTML fallback) |
| `src/fetchers/direct_apis.py` | Remotive, ArbeitNow, RemoteOK, WeWorkRemotely RSS, HackerNews (parallel), Greenhouse, Lever |
| `src/fetchers/search_dorker.py` | SearXNG (2-layer detection) → DDGS fallback → FreeSerp dorking |
| `config/profile.yaml` | Central configuration — all tuning knobs live here |
| `config/searxng_settings.yml` | SearXNG runtime config (JSON API, 10 s outgoing timeout, 5 engines) |
| `data/seen_jobs.json` | Persistent job state (managed by GitHub Actions runner) |
| `.github/workflows/radar.yml` | CI runner: cron schedule, concurrency guard, pinned SearXNG image, commit/push with retry |
| `AGENTS.md` | Developer & AI-agent manual — architecture, rules, safety guardrails |

---

## 📜 Changelog

### `v1.4.0` — 2026-12-31 · Reliability Hardening & Config-Driven Tuning

**Resilience**
- SearXNG **2-layer detection** (`unresponsive_engines` + `normalize_url` filter) — garbage no longer starves DDGS fallback
- **DDGS timeout guard fixed** — `ThreadPoolExecutor.shutdown(wait=False)` makes the 15 s hard timeout real
- **State persisted before Telegram dispatch** — eliminates duplicate-notification class of bugs
- **State repair on load** — persisted malformed URLs recovered (redirect unwrap) or dropped; observed: `dropped=53, kept=5191`
- **Partial LLM batch results** — only actually-scored job_ids marked processed; skipped jobs retry next cycle
- **Health-check config error wrapping** — missing key still reaches Telegram alert path
- **Telegram 429 retry** (bounded, `retry_after` capped 90 s) · **UTF-16-aware safe truncation** with boundary preference · **HTML→plain fallback** preserving links · **card pacing 1.0 s**
- **Workflow `concurrency` guard** (`cancel-in-progress: false`) — no overlapping state races
- **`timeout-minutes: 25 → 45`** — fits one full retry cascade
- **`git push` retry ×3 with fetch + rebase** — non-fast-forward rejections self-recover

**Search coverage**
- **SearXNG `outgoing.request_timeout: 10.0`** — fixes empty-result pages (root cause: engine latency > default timeout)
- **Freshness window `day → week`** (SearXNG `time_range` + DDGS `timelimit`) — closes 1–2-day indexing lag gap
- **`max_results_per_query: 8 → 15`** — mitigates top-N starvation
- **6 new AITraining.jobs dorking queries** + prefilter terms (`annotator`, `annotation`, `domain expert`)
- **Docker image pinned** to `searxng/searxng:2026.12.19-d32e8c0b9` (dated tag, reproducible)

**Configuration**
- `extractor:` block — `max_chars`, `fetch_timeout_seconds`, `min_extracted_length`, `min_description_length`
- `llm:` tuning — `retry_after_default_seconds`, `outer_backoff_seconds`, `inter_batch_delay_seconds`, `health_check_max_tokens`, `description_truncate_chars`
- `notifier:` block — 6 Telegram tuning knobs
- All module loaders: `@lru_cache` + layered fallback → bad YAML never crashes the pipeline

### `v1.3.0` — 2026-11-27
Bounded HTTP 429 handling · parallel HackerNews fetch (`ThreadPoolExecutor`) · DDGS timeout guard · initial constant externalization · comprehensive `AGENTS.md`

### `v1.2.0` — 2026-11-23
Title-level pre-filtering · per-cycle candidate cap + micro-batching · expanded AI skill taxonomy

### `v1.1.0` — 2026-11-23
OpenAI-compatible endpoint migration · model failover cascade · pre-flight health check + Telegram diagnostics

### `v1.0.0` — 2026-11-23
Initial MVP — multi-source aggregation, URL normalization, 30-day dedup state, Markdown extraction, HTML Telegram cards

---

## 🗺️ Roadmap / Known Limitations

- **Search engine availability** is outside our control — engines may block shared GitHub Actions IPs. Multi-tier fallback (SearXNG → DDGS → FreeSerp) is the mitigation.
- **`data/seen_jobs.json` growth** — state is committed every cycle; repo history grows slowly. Mitigation options under evaluation (shorter retention / state branch / gist).
- **Indexing lag** — dorking discovers jobs hours-to-days after publication; direct APIs cover the fresh window.
- **No automated test suite yet** — verification is `py_compile` + import checks + a manual workflow run.

---

## 📄 License

Distributed under the **MIT License** — feel free to fork, customize, and deploy your own personal career radar.