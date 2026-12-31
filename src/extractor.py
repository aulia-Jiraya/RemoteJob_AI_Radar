from __future__ import annotations
import html
import logging
import re
from functools import lru_cache
from pathlib import Path

import httpx
import trafilatura
import yaml

from src.models import JobItem

logger = logging.getLogger(__name__)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,id;q=0.8",
}

# ---------------------------------------------------------------------------
# Operational defaults — fallback when config/profile.yaml has no extractor
# block (or the file is missing). Canonical values now live in profile.yaml
# so tuning no longer requires a code change (AGENTS.md §4.3).
# ---------------------------------------------------------------------------
DEFAULT_MAX_CHARS = 3500
DEFAULT_FETCH_TIMEOUT_SECONDS = 12.0
DEFAULT_MIN_EXTRACTED_LENGTH = 60
DEFAULT_MIN_DESCRIPTION_LENGTH = 350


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
def _load_extractor_cfg() -> dict:
    """
    Load the `extractor:` block from config/profile.yaml once per process.

    Self-contained (resolves profile.yaml relative to repo root) so main.py
    does not need a signature change to pass config down. If the file is
    missing or malformed, an empty dict is returned and the module-level
    DEFAULT_* values take over.
    """
    try:
        root = Path(__file__).resolve().parent.parent
        path = root / "config" / "profile.yaml"
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cfg = data.get("extractor") or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception as exc:
        logger.warning("Failed to load extractor config, using defaults: %s", exc)
        return {}


_CFG = _load_extractor_cfg()
MAX_CHARS = _coerce_int(_CFG.get("max_chars"), DEFAULT_MAX_CHARS)
FETCH_TIMEOUT_SECONDS = _coerce_float(
    _CFG.get("fetch_timeout_seconds"), DEFAULT_FETCH_TIMEOUT_SECONDS
)
MIN_EXTRACTED_LENGTH = _coerce_int(
    _CFG.get("min_extracted_length"), DEFAULT_MIN_EXTRACTED_LENGTH
)
MIN_DESCRIPTION_LENGTH = _coerce_int(
    _CFG.get("min_description_length"), DEFAULT_MIN_DESCRIPTION_LENGTH
)


def clean_html_to_text(raw_html: str, max_chars: int | None = None) -> str:
    if max_chars is None:
        max_chars = MAX_CHARS

    if not raw_html:
        return ""
    wrapped = raw_html if "<html" in raw_html.lower() else f"<html><body>{raw_html}</body></html>"
    extracted = trafilatura.extract(
        wrapped,
        output_format="markdown",
        include_comments=False,
        include_tables=True,
        favor_precision=False,
    )
    if extracted and len(extracted.strip()) > MIN_EXTRACTED_LENGTH:
        return extracted.strip()[:max_chars]

    # Fallback ringan untuk fragmen HTML pendek dari API
    no_tags = re.sub(r"<[^>]+>", " ", raw_html)
    unescaped = html.unescape(no_tags)
    collapsed = re.sub(r"\s+", " ", unescaped).strip()
    return collapsed[:max_chars]


def enrich_job_description(
    job: JobItem, client: httpx.Client, max_chars: int | None = None
) -> JobItem:
    if max_chars is None:
        max_chars = MAX_CHARS

    if not job.needs_smart_fetch and len(job.description) >= MIN_DESCRIPTION_LENGTH:
        job.description = clean_html_to_text(job.description, max_chars=max_chars)
        return job

    try:
        resp = client.get(
            job.url,
            headers=BROWSER_HEADERS,
            timeout=FETCH_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        if resp.status_code == 200 and resp.text:
            md = trafilatura.extract(
                resp.text,
                output_format="markdown",
                include_comments=False,
                include_tables=True,
            )
            if md and len(md.strip()) > len(job.description):
                job.description = md.strip()[:max_chars]
                return job
        else:
            logger.info(
                "Smart fetch skipped/blocked (%s) for %s; using snippet.",
                resp.status_code, job.url,
            )
    except Exception as exc:
        logger.info("Smart fetch error for %s (%s); using snippet.", job.url, exc)

    job.description = clean_html_to_text(job.description, max_chars=max_chars)
    return job