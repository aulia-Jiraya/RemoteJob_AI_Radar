from __future__ import annotations
import hashlib
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta, timezone
import httpx
from src.models import JobItem
from src.state import normalize_url

logger = logging.getLogger(__name__)

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS  # type: ignore

# ---------------------------------------------------------------------------
# SearXNG reliability detection (2-layer) — added after empirical evidence
# that SearXNG's Google engine returns redirect URLs like
# "http://url/?opi=89978449&q=CAES...", which are non-usable garbage.
# ---------------------------------------------------------------------------
SEARXNG_PRIMARY_ENGINES = frozenset({
    "bing", "duckduckgo", "brave", "qwant", "google",
})

SEARXNG_UNRESPONSIVE_LOG_CAP = 500

# ---------------------------------------------------------------------------
# Search freshness window (changed 2026-12-31: day → week).
# Rationale: cron runs every 3h, but Google/Bing indexing lag for freshly
# published job pages can be 1-2 days. With a 24h window, a job posted on
# Friday and indexed on Monday would fall out of the window forever.
# A 7-day window closes that coverage gap.
#
# NOTE: widening the window means the result pool per query is ~7x larger.
# Because search engines rank by relevance (not freshness), the top-N
# results may be *stable* across cycles — previously-seen jobs would keep
# occupying the top slots and starve new listings. Mitigation: raise
# `search_dorking.max_results_per_query` in config/profile.yaml (see
# follow-up recommendation after this patch).
# ---------------------------------------------------------------------------
SEARXNG_TIME_RANGE = "week"   # was "day"
DDGS_TIMELIMIT = "w"          # was "d" — keep both paths aligned


def _make_id(url: str) -> str:
    return f"search_{hashlib.sha1(url.encode('utf-8')).hexdigest()[:10]}"


def _parse_unresponsive_engines(raw) -> list[tuple[str, str]]:
    """
    Parse SearXNG JSON field 'unresponsive_engines' into (name, reason) pairs.

    Standard SearXNG delivers list-of-lists: [["google", "CAPTCHA"], ...].
    Some versions / forks deliver list-of-dicts. We tolerate both. Missing
    or malformed field yields [] (no failure info available).
    """
    if not raw:
        return []
    out: list[tuple[str, str]] = []
    for entry in raw:
        try:
            if isinstance(entry, dict):
                name = str(entry.get("name") or entry.get("engine") or "").strip()
                reason = str(entry.get("error") or entry.get("reason") or "").strip()
            elif isinstance(entry, (list, tuple)):
                name = str(entry[0]).strip() if len(entry) >= 1 else ""
                reason = str(entry[1]).strip() if len(entry) >= 2 else ""
            else:
                continue
            if name:
                out.append((name.lower(), reason[:200]))
        except Exception:
            continue
    return out


def _query_searxng(
    client: httpx.Client,
    base_url: str,
    query: str,
    max_results: int,
) -> list[JobItem]:
    """
    Query SearXNG JSON API with 2-layer reliability detection:

    LAYER 1 (unresponsive_engines):
      If SearXNG reports that every primary engine (google/bing/duckduckgo/
      brave/qwant) is unresponsive (CAPTCHA / access denied / too many
      requests), return [] regardless of what's in results[].

    LAYER 2 (normalize_url filter):
      SearXNG's Google engine can return redirect URLs such as
      "http://url/?opi=89978449&q=CAES...". Those normalize to "" and are
      filtered out. If nothing valid survives AND there were raw results,
      return [] so the DDGS fallback in fetch_all_search_sources triggers.

    Also applies a 7-day freshness window (SEARXNG_TIME_RANGE) so jobs with
    slow indexing lag are not permanently missed.
    """
    jobs: list[JobItem] = []
    endpoint = f"{base_url.rstrip('/')}/search"
    params = {
        "q": query,
        "format": "json",
        "time_range": SEARXNG_TIME_RANGE,
        "language": "en",
    }
    resp = client.get(endpoint, params=params, timeout=20.0)
    resp.raise_for_status()
    payload = resp.json()

    # ---------- LAYER 1: unresponsive_engines ----------
    unresponsive = _parse_unresponsive_engines(payload.get("unresponsive_engines"))
    if unresponsive:
        logger.info(
            "SearXNG unresponsive_engines: %s",
            str(unresponsive)[:SEARXNG_UNRESPONSIVE_LOG_CAP],
        )

    failed_names = {name for name, _ in unresponsive}
    if SEARXNG_PRIMARY_ENGINES.issubset(failed_names):
        logger.warning(
            "SearXNG: ALL primary engines unresponsive (%s). "
            "Treating result as empty → DDGS fallback will trigger.",
            sorted(failed_names),
        )
        return []

    # ---------- LAYER 2: normalize_url filter ----------
    raw_results = payload.get("results") or []
    garbage_count = 0
    for item in raw_results[:max_results]:
        url = item.get("url", "")
        title = item.get("title", "")
        if not url or not title:
            continue

        normalized = normalize_url(url)
        if not normalized:
            garbage_count += 1
            continue

        jobs.append(
            JobItem(
                job_id=_make_id(normalized),
                title=title,
                company="Via Search",
                url=normalized,
                source="SearXNG Dork",
                location="Check JD",
                description=item.get("content", title),
                needs_smart_fetch=True,
            )
        )

    if garbage_count:
        logger.warning(
            "SearXNG: filtered out %d garbage URL(s) that failed "
            "normalize_url (e.g. Google redirect /url?q=...).",
            garbage_count,
        )

    if not jobs and raw_results:
        logger.warning(
            "SearXNG returned %d raw result(s) but 0 usable after "
            "normalization → treating as empty → DDGS fallback will trigger.",
            len(raw_results),
        )

    return jobs


def _query_ddgs(query: str, max_results: int, timeout_sec: float = 15.0) -> list[JobItem]:
    """
    Run DDGS search in a thread with explicit timeout.

    IMPORTANT: we deliberately do NOT use ``with ThreadPoolExecutor() as ex``
    because the context manager's __exit__ calls shutdown(wait=True) which
    blocks until the worker thread finishes — defeating the timeout entirely.
    We call shutdown(wait=False) explicitly in a finally block.

    timelimit is DDGS_TIMELIMIT ("w"), aligned with SEARXNG_TIME_RANGE.
    """
    def _ddgs_search() -> list[JobItem]:
        jobs: list[JobItem] = []
        with DDGS() as ddgs:
            results = ddgs.text(
                query, timelimit=DDGS_TIMELIMIT, max_results=max_results
            ) or []
            for item in results:
                url = item.get("href") or item.get("url", "")
                title = item.get("title", "")
                if not url or not title:
                    continue
                jobs.append(
                    JobItem(
                        job_id=_make_id(url),
                        title=title,
                        company="Via DDGS",
                        url=url,
                        source="DDGS Fallback",
                        location="Check JD",
                        description=item.get("body", title),
                        needs_smart_fetch=True,
                    )
                )
        return jobs

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(_ddgs_search)
        return future.result(timeout=timeout_sec)
    except FuturesTimeoutError:
        logger.warning("DDGS search timeout after %.1fs for query: %s", timeout_sec, query)
        return []
    except Exception as exc:
        logger.warning("DDGS search failed for query '%s': %s", query, exc)
        return []
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _query_freeserp_web(
    client: httpx.Client,
    fs_cfg: dict,
    query: str,
) -> list[JobItem]:
    """
    Query FreeSerp Global (index=web) for full-web job dorking.
    Respects explicit timeout and handles engine_fallback safely.
    """
    base_url = str(fs_cfg.get("base_url", "https://freeserp.ai/api.php")).strip()
    timeout_sec = float(fs_cfg.get("timeout_seconds", 15.0))
    max_results = min(int(fs_cfg.get("max_results_per_query", 10)), 100)
    days_lookback = int(fs_cfg.get("days_lookback", 14))
    fresh = int(fs_cfg.get("fresh", 1))
    lang = str(fs_cfg.get("lang", "en")).strip()
    agent_name = str(fs_cfg.get("agent_name", "RemoteJobAIRadar/1.3")).strip()
    project_name = str(fs_cfg.get("project_name", "RemoteJob_AI_Radar")).strip()

    published_from = (
        datetime.now(timezone.utc) - timedelta(days=days_lookback)
    ).strftime("%Y-%m-%d")

    params = {
        "index": "web",
        "q": query,
        "lang": lang,
        "fresh": fresh,
        "published_from": published_from,
        "size": max_results,
        "agent": agent_name,
        "project": project_name,
    }

    resp = client.get(base_url, params=params, timeout=timeout_sec)
    resp.raise_for_status()
    payload = resp.json()

    if not payload.get("ok", False):
        logger.warning("FreeSerp web returned ok=false: %s", payload.get("error"))
        return []

    is_fallback = bool(payload.get("engine_fallback", False))
    if is_fallback:
        logger.info("FreeSerp Global triggered engine_fallback to sites index.")

    jobs: list[JobItem] = []
    for item in payload.get("results", [])[:max_results]:
        url = item.get("url", "")
        title = item.get("title", "")
        if not url or not title:
            continue

        domain = item.get("domain", "Via FreeSerp")
        site_meta = item.get("site") or {}
        snippet = item.get("snippet") or item.get("ai_summary") or title
        site_summary = site_meta.get("summary", "")
        description = f"{snippet}\n\nCompany Context: {site_summary}".strip() if site_summary else snippet

        jobs.append(
            JobItem(
                job_id=_make_id(url),
                title=title,
                company=domain,
                url=url,
                source="FreeSerp Sites Fallback" if is_fallback else "FreeSerp Web",
                location="Check JD",
                description=description,
                needs_smart_fetch=True,
            )
        )
    return jobs


def _query_freeserp_startups(
    client: httpx.Client,
    fs_cfg: dict,
    category: str,
) -> list[JobItem]:
    """
    Query FreeSerp Main (index=sites) to discover newly live AI startups
    for hidden job market outreach / career page inspection.
    """
    startup_cfg = fs_cfg.get("startup_discovery", {})
    base_url = str(fs_cfg.get("base_url", "https://freeserp.ai/api.php")).strip()
    timeout_sec = float(fs_cfg.get("timeout_seconds", 15.0))
    max_results = min(int(startup_cfg.get("max_results", 10)), 100)
    min_dr = int(startup_cfg.get("min_dr", 10))
    agent_name = str(fs_cfg.get("agent_name", "RemoteJobAIRadar/1.3")).strip()
    project_name = str(fs_cfg.get("project_name", "RemoteJob_AI_Radar")).strip()

    params = {
        "index": "sites",
        "ai_startups": 1,
        "ai_categories": category,
        "dr_min": min_dr,
        "sort": "went_live",
        "order": "desc",
        "size": max_results,
        "agent": agent_name,
        "project": project_name,
    }

    resp = client.get(base_url, params=params, timeout=timeout_sec)
    resp.raise_for_status()
    payload = resp.json()

    if not payload.get("ok", False):
        return []

    jobs: list[JobItem] = []
    for item in payload.get("results", [])[:max_results]:
        url = item.get("url", "")
        domain = item.get("domain", "")
        if not url or not domain:
            continue

        ai_summary = item.get("ai_summary") or item.get("title") or ""
        went_live = item.get("went_live", "unknown")
        dr = item.get("dr", "N/A")
        title = f"[New AI Startup - {category}] {domain}"
        description = (
            f"Newly live AI startup ({went_live}, DR: {dr}). "
            f"Summary: {ai_summary}. Check /careers or /jobs on {url}."
        )

        jobs.append(
            JobItem(
                job_id=_make_id(url),
                title=title,
                company=domain,
                url=url,
                source="FreeSerp AI Startup",
                location="Remote / Startup Outreach",
                description=description,
                needs_smart_fetch=True,
            )
        )
    return jobs


def fetch_all_search_sources(client: httpx.Client, cfg: dict) -> list[JobItem]:
    if not cfg.get("enabled", True):
        return []

    searxng_url = os.getenv("SEARXNG_URL", "http://localhost:8080").strip()
    queries: list[str] = cfg.get("queries", [])
    max_results = int(cfg.get("max_results_per_query", 8))
    delay = float(cfg.get("delay_seconds", 2.0))

    collected: list[JobItem] = []

    # 1. Existing SearXNG + DDGS Dorking Pipeline
    for idx, query in enumerate(queries):
        items: list[JobItem] = []
        if searxng_url:
            try:
                items = _query_searxng(client, searxng_url, query, max_results)
                logger.info("SearXNG query #%d returned %d results.", idx + 1, len(items))
            except Exception as exc:
                logger.warning("SearXNG failed on query #%d (%s); falling back to ddgs.", idx + 1, exc)

        if not items:
            try:
                items = _query_ddgs(query, max_results, timeout_sec=15.0)
                logger.info("DDGS fallback query #%d returned %d results.", idx + 1, len(items))
            except Exception as exc:
                logger.warning("DDGS fallback also failed on query #%d: %s", idx + 1, exc)

        collected.extend(items)
        if idx < len(queries) - 1:
            time.sleep(delay)

    # 2. FreeSerp API Pipeline (Global Web Dorking & Startup Discovery)
    fs_cfg = cfg.get("freeserp", {})
    if fs_cfg.get("enabled", False):
        fs_queries: list[str] = fs_cfg.get("queries", [])
        fs_delay = float(fs_cfg.get("delay_seconds", 1.5))

        for idx, query in enumerate(fs_queries):
            try:
                fs_items = _query_freeserp_web(client, fs_cfg, query)
                logger.info("FreeSerp Web query #%d returned %d results.", idx + 1, len(fs_items))
                collected.extend(fs_items)
            except Exception as exc:
                logger.warning("FreeSerp Web failed on query #%d: %s", idx + 1, exc)

            if idx < len(fs_queries) - 1:
                time.sleep(fs_delay)

        startup_cfg = fs_cfg.get("startup_discovery", {})
        if startup_cfg.get("enabled", False):
            categories: list[str] = startup_cfg.get("categories", [])
            for idx, category in enumerate(categories):
                try:
                    startup_items = _query_freeserp_startups(client, fs_cfg, category)
                    logger.info(
                        "FreeSerp Startup Discovery (%s) returned %d results.",
                        category,
                        len(startup_items),
                    )
                    collected.extend(startup_items)
                except Exception as exc:
                    logger.warning("FreeSerp Startup Discovery failed for '%s': %s", category, exc)

                if idx < len(categories) - 1:
                    time.sleep(fs_delay)

    logger.info("Search/Dorking fetched %d total raw items.", len(collected))
    return collected