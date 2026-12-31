from __future__ import annotations

import json
import logging
import os
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import yaml

from src.models import BatchScoreResponse, JobItem, ScoredJob

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Non-configurable endpoints/defaults (secrets & env-routed models stay in
# env vars — see .github/workflows/radar.yml).
# ---------------------------------------------------------------------------
DEFAULT_API_URL = (
    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
)
DEFAULT_PRIMARY_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODEL = "gemini-3.8-flash"

# ---------------------------------------------------------------------------
# Fallback defaults for tuning knobs — canonical values live in
# config/profile.yaml (`llm:` block) per AGENTS.md §4.3.
# ---------------------------------------------------------------------------
DEFAULT_RETRY_AFTER_SECONDS = 30.0
DEFAULT_OUTER_BACKOFF_SECONDS = 8.0
DEFAULT_INTER_BATCH_DELAY_SECONDS = 3.0
DEFAULT_HEALTH_CHECK_MAX_TOKENS = 10
DEFAULT_DESCRIPTION_TRUNCATE_CHARS = 2500


def _coerce_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@lru_cache(maxsize=1)
def _load_llm_tuning() -> dict:
    """Load `llm:` block from config/profile.yaml once per process."""
    try:
        root = Path(__file__).resolve().parent.parent
        path = root / "config" / "profile.yaml"
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cfg = data.get("llm") or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception as exc:
        logger.warning("Failed to load llm config, using defaults: %s", exc)
        return {}


_LLM_CFG = _load_llm_tuning()
RETRY_AFTER_DEFAULT_SECONDS = _coerce_float(
    _LLM_CFG.get("retry_after_default_seconds"), DEFAULT_RETRY_AFTER_SECONDS
)
OUTER_BACKOFF_SECONDS = _coerce_float(
    _LLM_CFG.get("outer_backoff_seconds"), DEFAULT_OUTER_BACKOFF_SECONDS
)
INTER_BATCH_DELAY_SECONDS = _coerce_float(
    _LLM_CFG.get("inter_batch_delay_seconds"), DEFAULT_INTER_BATCH_DELAY_SECONDS
)
HEALTH_CHECK_MAX_TOKENS = _coerce_int(
    _LLM_CFG.get("health_check_max_tokens"), DEFAULT_HEALTH_CHECK_MAX_TOKENS
)
DESCRIPTION_TRUNCATE_CHARS = _coerce_int(
    _LLM_CFG.get("description_truncate_chars"), DEFAULT_DESCRIPTION_TRUNCATE_CHARS
)


def _get_llm_config() -> tuple[str, str, str, str]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Environment variable GEMINI_API_KEY is missing.")
    api_url = os.getenv("GEMINI_API_URL", DEFAULT_API_URL).strip()
    primary_model = os.getenv("GEMINI_MODEL", DEFAULT_PRIMARY_MODEL).strip()
    fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL).strip()
    return api_key, api_url, primary_model, fallback_model


def _strip_json_fences(raw_text: str) -> str:
    """Remove leading/trailing markdown code fences from LLM output."""
    text = raw_text.strip()
    match = re.search(
        r"```(?:json)?\s*(.*?)\s*```",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if match:
        text = match.group(1).strip()
    return text


def _parse_batch_response(raw_content: str) -> BatchScoreResponse:
    """
    Parse and validate the LLM JSON response.

    Attempts strict parsing first. Only if that fails, retries with a naive
    trailing-comma strip (the fallback regex is not string-aware but by then
    strict parsing has already failed).
    """
    cleaned = _strip_json_fences(raw_content)
    try:
        return BatchScoreResponse.model_validate_json(cleaned)
    except Exception as first_exc:
        naive = re.sub(r",\s*([\]}])", r"\1", cleaned)
        if naive == cleaned:
            raise first_exc
        try:
            return BatchScoreResponse.model_validate_json(naive)
        except Exception:
            raise first_exc


def _call_openai_compat(
    client: httpx.Client,
    api_url: str,
    api_key: str,
    model: str,
    prompt: str,
    expect_json: bool = True,
    max_tokens: int | None = None,
    max_retries: int = 3,
    timeout_seconds: float = 75.0,
) -> str:
    """
    Call the OpenAI-compatible chat/completions endpoint with bounded retry.

    On HTTP 429, sleeps for Retry-After (or RETRY_AFTER_DEFAULT_SECONDS if
    missing) and retries up to ``max_retries``. On the final failed attempt,
    raise_for_status() is invoked so the caller can cascade to fallback model.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
    }
    if expect_json:
        payload["response_format"] = {"type": "json_object"}
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    resp: httpx.Response | None = None
    for attempt in range(max_retries):
        resp = client.post(
            api_url, headers=headers, json=payload, timeout=timeout_seconds
        )
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            try:
                wait_sec = (
                    int(retry_after)
                    if retry_after and retry_after.isdigit()
                    else int(RETRY_AFTER_DEFAULT_SECONDS)
                )
            except ValueError:
                wait_sec = int(RETRY_AFTER_DEFAULT_SECONDS)

            if attempt < max_retries - 1:
                logger.warning(
                    "Rate limit (HTTP 429) hit for model=%s (attempt %d/%d). "
                    "Sleeping %ds (Retry-After: %s).",
                    model,
                    attempt + 1,
                    max_retries,
                    wait_sec,
                    retry_after or "header missing",
                )
                time.sleep(wait_sec)
                continue
            # Last attempt — fall through to raise_for_status() so the
            # fallback model can take over.
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]

    if resp is not None:
        resp.raise_for_status()
    raise RuntimeError(
        f"LLM call to model={model} exhausted retries without a response."
    )


def check_llm_health(
    client: httpx.Client,
    timeout_seconds: float = 75.0,
    max_retries: int = 3,
) -> tuple[bool, str, str]:
    """Cek apakah koneksi ke endpoint LLM berjalan normal."""
    try:
        api_key, api_url, primary_model, fallback_model = _get_llm_config()
    except RuntimeError as exc:
        logger.error("LLM config error: %s", exc)
        return False, "", f"Config error: {exc}"

    models_to_try = [primary_model]
    if fallback_model and fallback_model != primary_model:
        models_to_try.append(fallback_model)

    errors: list[str] = []
    for idx, model in enumerate(models_to_try):
        try:
            reply = _call_openai_compat(
                client=client,
                api_url=api_url,
                api_key=api_key,
                model=model,
                prompt="Reply with exactly one word: OK",
                expect_json=False,
                max_tokens=HEALTH_CHECK_MAX_TOKENS,
                max_retries=max_retries,
                timeout_seconds=timeout_seconds,
            )
            label = "Primary" if idx == 0 else "Fallback"
            logger.info(
                "LLM Health Check OK (%s: %s) -> %s", label, model, reply.strip()
            )
            return True, model, f"OK ({label}: {model})"
        except Exception as exc:
            err_msg = f"{model}: {exc}"
            logger.warning("LLM Health Check failed for %s", err_msg)
            errors.append(err_msg)

    return False, "", "GAGAL (" + " | ".join(errors) + ")"


def _build_prompt(profile: dict, batch: list[JobItem]) -> str:
    candidate = profile.get("candidate", {})
    skills_text = "\n".join(
        f"- {s['name']}: {s['detail']}" for s in candidate.get("core_skills", [])
    )

    jobs_payload = [
        {
            "job_id": j.job_id,
            "title": j.title,
            "company": j.company,
            "source": j.source,
            "location": j.location,
            "salary_hint": j.salary,
            "url": j.url,
            "description": j.description[:DESCRIPTION_TRUNCATE_CHARS],
        }
        for j in batch
    ]

    return f"""You are a ruthless, precision AI career curator evaluating job postings for a specialist candidate.

CANDIDATE PROFILE:
- Headline: {candidate.get("title")}
- Target Work Preference: {candidate.get("work_preference")}
- Timezone Context: {candidate.get("timezone_note")}
- Core Skills:
{skills_text}

SCORING RUBRIC (1-100):
- 85-100: Direct match for AI Systems Engineering, RAG pipelines, LLM orchestration, or Context Engineering AND 100% Remote Global/Async friendly.
- 75-84: Strong AI/LLM Engineering or Architecture overlap with remote global/APAC eligibility.
- 50-74: General backend/ML role with partial AI overlap, or unclear remote/timezone constraints.
- 1-49: Mismatch (e.g., frontend-only, non-AI role, strictly US/EU-only residency/work authorization, or onsite-only).

STRICT RULES:
1. Evaluate EVERY job in the JSON list below and return one entry per job_id.
2. Penalize heavily (score <= 45) if the job requires US/EU/UK-only residency or work authorization.
3. For `match_reason` and `red_flags`, write concisely in Indonesian.
4. For `pitch_hook`, write 2-3 punchy English sentences tailored specifically to the job's pain points using the candidate's Local-First RAG, Context Engineering, and AI Systems Architecture strengths.
5. Never invent salary numbers; if absent, write "Tidak dicantumkan".
6. Return ONLY valid JSON matching this exact schema:
{{
  "results": [
    {{
      "job_id": "string",
      "score": 85,
      "salary_range": "string",
      "work_mode": "string",
      "tech_stack": ["Python", "RAG"],
      "match_reason": "string in Indonesian",
      "red_flags": ["string in Indonesian"],
      "pitch_hook": "string in English"
    }}
  ]
}}

JOBS TO EVALUATE (JSON):
{json.dumps(jobs_payload, ensure_ascii=False)}
"""


def score_jobs_in_batches(
    jobs: list[JobItem],
    profile: dict,
    client: httpx.Client,
    batch_size: int = 6,
    preferred_model: str | None = None,
    timeout_seconds: float = 75.0,
    max_retries: int = 3,
) -> tuple[dict[str, ScoredJob], set[str], str]:
    """
    Returns (scored_map, processed_job_ids, last_used_model).

    ``processed_job_ids`` only contains IDs the LLM actually returned a score
    for. If the LLM drops some jobs from a batch, those jobs are NOT marked as
    processed and will be retried in the next cycle.
    """
    api_key, api_url, primary_model, fallback_model = _get_llm_config()

    model_order: list[str] = []
    for m in [preferred_model, primary_model, fallback_model]:
        if m and m not in model_order:
            model_order.append(m)

    if not model_order:
        raise RuntimeError(
            "No LLM model configured (all model env vars resolved to empty)."
        )

    scored_map: dict[str, ScoredJob] = {}
    processed_ids: set[str] = set()
    last_used_model = model_order[0]

    for start in range(0, len(jobs), batch_size):
        batch = jobs[start : start + batch_size]
        batch_ids = {j.job_id for j in batch}
        prompt = _build_prompt(profile, batch)
        batch_num = (start // batch_size) + 1

        success = False
        for model in model_order:
            for attempt in range(1, 3):
                try:
                    raw_content = _call_openai_compat(
                        client=client,
                        api_url=api_url,
                        api_key=api_key,
                        model=model,
                        prompt=prompt,
                        expect_json=True,
                        max_retries=max_retries,
                        timeout_seconds=timeout_seconds,
                    )
                    parsed = _parse_batch_response(raw_content)

                    returned_ids = {item.job_id for item in parsed.results}
                    missing_ids = batch_ids - returned_ids
                    extra_ids = returned_ids - batch_ids

                    if missing_ids:
                        logger.warning(
                            "Batch #%d model=%s: LLM skipped %d job(s) — "
                            "will retry next cycle: %s",
                            batch_num,
                            model,
                            len(missing_ids),
                            sorted(missing_ids),
                        )
                    if extra_ids:
                        logger.warning(
                            "Batch #%d model=%s: LLM returned %d unexpected "
                            "job_id(s): %s",
                            batch_num,
                            model,
                            len(extra_ids),
                            sorted(extra_ids),
                        )

                    for item in parsed.results:
                        if item.job_id in batch_ids:
                            scored_map[item.job_id] = item

                    processed_ids.update(returned_ids & batch_ids)

                    last_used_model = model
                    logger.info(
                        "Batch #%d processed via %s: %d/%d jobs scored.",
                        batch_num,
                        model,
                        len(returned_ids & batch_ids),
                        len(batch),
                    )
                    success = True
                    break
                except Exception as exc:
                    wait_sec = int(OUTER_BACKOFF_SECONDS * attempt)
                    logger.warning(
                        "Batch #%d model=%s attempt=%d failed (%s). "
                        "Retrying in %ds...",
                        batch_num,
                        model,
                        attempt,
                        exc,
                        wait_sec,
                    )
                    time.sleep(wait_sec)
            if success:
                break
            logger.warning(
                "Switching to fallback model for batch #%d...", batch_num
            )

        if not success:
            logger.error(
                "Batch #%d failed on all models; jobs left unmarked for "
                "next cycle.",
                batch_num,
            )

        if start + batch_size < len(jobs):
            time.sleep(INTER_BATCH_DELAY_SECONDS)

    return scored_map, processed_ids, last_used_model