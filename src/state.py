from __future__ import annotations
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

logger = logging.getLogger(__name__)

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "source",
    "gh_src",
    "lever-source",
    "lever-origin",
    "fbclid",
    "gclid",
}

# Known hosts that serve search-engine redirect URLs (e.g. /url?q=<target>).
# If a URL's netloc is in this set, we attempt to unwrap the redirect param.
SEARCH_ENGINE_REDIRECT_HOSTS = frozenset({
    "google.com", "www.google.com",
    "google.co.id", "www.google.co.id",
    "bing.com", "www.bing.com",
    "duckduckgo.com", "www.duckduckgo.com",
    "search.yahoo.com",
    "yandex.com", "www.yandex.com",
})

# Query param keys that carry a redirect target URL.
REDIRECT_PARAM_KEYS = ("q", "url")

# Max nested-redirect unwrap depth (defensive against infinite loop / abuse).
MAX_REDIRECT_UNWRAP_DEPTH = 3


def _unwrap_redirect_param(raw_url: str) -> str:
    """
    Repeatedly check whether the URL is a search-engine redirect
    (Google's /url?q=<target>, Bing's /ck?u=<target>, generic
    ?url=<target>, or a broken URL with empty netloc + valid ?q=<target>).

    Returns the deepest target URL found, or the original URL if none.
    Only unwraps when the netloc is in SEARCH_ENGINE_REDIRECT_HOSTS OR the
    netloc is empty (broken URL — try to salvage). This prevents falsely
    unwrapping legitimate ?url= params on non-search-engine websites.
    """
    for _ in range(MAX_REDIRECT_UNWRAP_DEPTH):
        try:
            parsed = urlparse(raw_url)
        except Exception:
            return raw_url
        if not parsed.query:
            return raw_url

        netloc = parsed.netloc.lower()
        is_broken = not netloc
        is_search_engine = netloc in SEARCH_ENGINE_REDIRECT_HOSTS
        if not (is_broken or is_search_engine):
            return raw_url

        params = dict(parse_qsl(parsed.query, keep_blank_values=False))
        unwrapped = None
        for key in REDIRECT_PARAM_KEYS:
            candidate = params.get(key, "")
            if candidate.lower().startswith(("http://", "https://")):
                unwrapped = candidate
                break
        if not unwrapped:
            return raw_url
        raw_url = unwrapped

    return raw_url


def normalize_url(raw_url: str) -> str:
    """
    Normalize a job URL for dedup comparison.

    Returns empty string if the URL cannot be salvaged into a usable form
    (missing netloc, non-http scheme, or non-string input). Callers should
    treat empty string as "skip this job" — there is nothing fetchable.

    Salvage pipeline (in order):
      1. strip whitespace
      2. protocol-relative (//host/path) -> https://host/path
      3. unwrap search-engine redirect params (up to 3 levels)
      4. bare domain (example.com/path) -> https://example.com/path
      5. reject if scheme is not http/https OR netloc is empty
      6. drop tracking params, sort remaining query params, drop fragment
    """
    if not raw_url or not isinstance(raw_url, str):
        return ""
    raw = raw_url.strip()
    if not raw:
        return ""

    # Protocol-relative URL (rare, but appears in scraped HTML)
    if raw.startswith("//"):
        raw = "https:" + raw

    # Unwrap search-engine redirects (including broken-netloc variants)
    raw = _unwrap_redirect_param(raw)

    # Bare domain like "example.com/path" — prepend https:// if it looks
    # like a domain (contains a dot in the first path segment, no spaces)
    parsed = urlparse(raw)
    if not parsed.scheme and not parsed.netloc:
        first_segment = parsed.path.split("/", 1)[0]
        if "." in first_segment and " " not in first_segment:
            raw = "https://" + raw
            parsed = urlparse(raw)

    scheme = (parsed.scheme or "https").lower()
    if scheme not in ("http", "https"):
        return ""
    netloc = parsed.netloc.lower()
    if not netloc:
        return ""

    path = parsed.path.rstrip("/") or "/"
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    clean_query.sort()
    return urlunparse((scheme, netloc, path, "", urlencode(clean_query), ""))


class JobStateStore:
    def __init__(self, path: str | Path, retention_days: int = 30) -> None:
        self.path = Path(path)
        self.retention_days = retention_days
        self.seen: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        """
        Load state from disk and repair it in-place:
          * Re-normalize every stored key (recover unwrapped redirects)
          * Drop entries whose URL can no longer be salvaged (empty netloc)
          * Collapse duplicate keys after normalization (keep newer timestamp)

        This one-time repair cleans up malformed entries that were persisted
        by earlier code (e.g. Google redirect URLs with empty netloc).
        """
        if not self.path.exists():
            self.seen = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            raw_seen = data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            logger.warning("Corrupt state file %s; starting fresh.", self.path)
            raw_seen = {}

        repaired: dict[str, str] = {}
        recovered = 0
        dropped = 0
        for old_key, ts_str in raw_seen.items():
            new_key = normalize_url(old_key)
            if not new_key:
                dropped += 1
                continue
            if new_key != old_key:
                recovered += 1
            existing = repaired.get(new_key)
            if existing is None or ts_str > existing:
                repaired[new_key] = ts_str

        self.seen = repaired
        if recovered or dropped:
            logger.info(
                "State repair on load: recovered=%d dropped=%d kept=%d",
                recovered,
                dropped,
                len(repaired),
            )
        self.prune()

    def prune(self) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        kept: dict[str, str] = {}
        removed = 0
        for url, ts_str in self.seen.items():
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff:
                    kept[url] = ts.isoformat()
                else:
                    removed += 1
            except ValueError:
                removed += 1
        self.seen = kept
        return removed

    def is_seen(self, url: str) -> bool:
        """
        Returns True if this URL was previously processed, OR if the URL is
        invalid (empty after normalize).

        Invalid URLs are treated as "seen" so callers naturally skip them
        without needing special-case logic — there is nothing fetchable, so
        they should never enter the pipeline. This prevents broken URLs from
        consuming LLM tokens or Telegram message quota.
        """
        norm = normalize_url(url)
        if not norm:
            return True
        return norm in self.seen

    def mark_seen(self, url: str) -> None:
        norm = normalize_url(url)
        if not norm:
            logger.warning("mark_seen skipped — invalid URL: %r", url)
            return
        self.seen[norm] = datetime.now(timezone.utc).isoformat()

    def save(self) -> None:
        self.prune()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self.seen, indent=2, sort_keys=True),
            encoding="utf-8",
        )
