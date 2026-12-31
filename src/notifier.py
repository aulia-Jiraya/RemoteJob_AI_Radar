from __future__ import annotations
import html
import logging
import os
import re
import time
from functools import lru_cache
from pathlib import Path

import httpx
import yaml

from src.models import JobItem, ScoredJob

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Fallback defaults — canonical values now live in config/profile.yaml
# under the `notifier:` block (AGENTS.md §4.3). These apply only if the YAML
# is missing/malformed so the pipeline cannot be broken by a bad config edit.
# ---------------------------------------------------------------------------
TELEGRAM_API_BASE = "https://api.telegram.org"
_TELEGRAM_MAX_MESSAGE_LENGTH = 4096   # official Telegram limit (not configurable)
DEFAULT_SAFE_MESSAGE_LENGTH = 4000
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15.0
DEFAULT_CARD_PACING_SECONDS = 1.0
DEFAULT_MAX_429_RETRIES = 3
DEFAULT_RETRY_AFTER_SECONDS = 30.0
DEFAULT_MAX_RETRY_AFTER_SECONDS = 90.0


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
def _load_notifier_cfg() -> dict:
    """Load `notifier:` block from config/profile.yaml once per process."""
    try:
        root = Path(__file__).resolve().parent.parent
        path = root / "config" / "profile.yaml"
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cfg = data.get("notifier") or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception as exc:
        logger.warning("Failed to load notifier config, using defaults: %s", exc)
        return {}


_CFG = _load_notifier_cfg()
TELEGRAM_SAFE_MESSAGE_LENGTH = _coerce_int(
    _CFG.get("safe_message_length"), DEFAULT_SAFE_MESSAGE_LENGTH
)
TELEGRAM_REQUEST_TIMEOUT_SECONDS = _coerce_float(
    _CFG.get("request_timeout_seconds"), DEFAULT_REQUEST_TIMEOUT_SECONDS
)
TELEGRAM_CARD_PACING_SECONDS = _coerce_float(
    _CFG.get("card_pacing_seconds"), DEFAULT_CARD_PACING_SECONDS
)
TELEGRAM_MAX_429_RETRIES = _coerce_int(
    _CFG.get("max_429_retries"), DEFAULT_MAX_429_RETRIES
)
TELEGRAM_DEFAULT_RETRY_AFTER_SECONDS = _coerce_float(
    _CFG.get("default_retry_after_seconds"), DEFAULT_RETRY_AFTER_SECONDS
)
TELEGRAM_MAX_RETRY_AFTER_SECONDS = _coerce_float(
    _CFG.get("max_retry_after_seconds"), DEFAULT_MAX_RETRY_AFTER_SECONDS
)


def _get_telegram_config() -> tuple[str, str]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing.")
    return token, chat_id


def _telegram_length(text: str) -> int:
    """Length as Telegram counts it — UTF-16 code units (emoji = 2 units)."""
    return len(text.encode("utf-16-le")) // 2


def _safe_truncate(text: str, max_len: int | None = None) -> str:
    """
    Truncate text to fit Telegram's message limit, preferring clean boundaries.

    Uses UTF-16 code-unit length (Telegram's unit). Prefers paragraph, then
    line, then sentence boundaries before a hard cut — reduces chance of
    slicing an HTML tag in half (which would cause 400 "can't parse entities").
    """
    if max_len is None:
        max_len = TELEGRAM_SAFE_MESSAGE_LENGTH
    if _telegram_length(text) <= max_len:
        return text

    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _telegram_length(text[:mid]) <= max_len:
            lo = mid
        else:
            hi = mid - 1

    segment = text[:lo]
    for sep in ("\n\n", "\n", ". "):
        idx = segment.rfind(sep)
        if idx > lo // 2:
            return segment[:idx].rstrip()
    return segment.rstrip()


def _strip_html_preserve_links(text: str) -> str:
    """
    Convert HTML to plain text; keep URL from <a href="url">text</a> as
    "text (url)". Used as fallback when Telegram rejects HTML with 400.
    """
    text = re.sub(
        r'<a\s+href="([^"]+)"[^>]*>(.*?)</a>',
        lambda m: f"{m.group(2)} ({m.group(1)})",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def _extract_retry_after(resp: httpx.Response) -> float:
    """Extract retry_after from Telegram 429 response (JSON body, else header)."""
    try:
        data = resp.json()
        params = data.get("parameters") or {}
        retry_after = params.get("retry_after")
        if retry_after is not None:
            return float(retry_after)
    except Exception:
        pass
    header = resp.headers.get("Retry-After")
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    return TELEGRAM_DEFAULT_RETRY_AFTER_SECONDS


def _send_telegram_message(
    client: httpx.Client,
    endpoint: str,
    payload: dict,
    log_context: str,
) -> bool:
    """
    Send one Telegram message with bounded 429 retry + HTML -> plain fallback.
    Returns True iff HTTP 200. Never raises — best-effort notification.
    """
    current_payload = dict(payload)
    html_fallback_used = False
    rate_limit_attempts = 0

    while True:
        try:
            resp = client.post(
                endpoint,
                json=current_payload,
                timeout=TELEGRAM_REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.error("Telegram request failed (%s): %s", log_context, exc)
            return False

        if resp.status_code == 200:
            return True

        if resp.status_code == 429:
            rate_limit_attempts += 1
            if rate_limit_attempts >= TELEGRAM_MAX_429_RETRIES:
                logger.error(
                    "Telegram 429 (%s): retries exhausted (%d/%d). Body: %s",
                    log_context, rate_limit_attempts, TELEGRAM_MAX_429_RETRIES,
                    resp.text[:300],
                )
                return False
            wait_sec = _extract_retry_after(resp)
            if wait_sec > TELEGRAM_MAX_RETRY_AFTER_SECONDS:
                logger.warning(
                    "Telegram retry_after=%.1fs > cap %.1fs; capping (%s).",
                    wait_sec, TELEGRAM_MAX_RETRY_AFTER_SECONDS, log_context,
                )
                wait_sec = TELEGRAM_MAX_RETRY_AFTER_SECONDS
            logger.warning(
                "Telegram 429 (%s): sleeping %.1fs before retry %d/%d.",
                log_context, wait_sec,
                rate_limit_attempts, TELEGRAM_MAX_429_RETRIES,
            )
            time.sleep(wait_sec)
            continue

        if resp.status_code == 400 and not html_fallback_used:
            body_lower = resp.text.lower()
            if "parse" in body_lower or "entities" in body_lower:
                logger.warning(
                    "Telegram HTML parse error (%s); retrying as plain text. "
                    "Details: %s",
                    log_context, resp.text[:200],
                )
                current_payload = dict(current_payload)
                current_payload.pop("parse_mode", None)
                current_payload["text"] = _safe_truncate(
                    _strip_html_preserve_links(current_payload["text"])
                )
                html_fallback_used = True
                continue

        logger.error(
            "Telegram API error (%s, status=%s): %s",
            log_context, resp.status_code, resp.text[:300],
        )
        return False


def send_telegram_status(message_html: str, client: httpx.Client) -> bool:
    """
    Send a status / summary message. Best-effort — never raises.
    Returns True on success, False on any failure.
    """
    try:
        token, chat_id = _get_telegram_config()
    except RuntimeError as exc:
        logger.error("Telegram config error: %s", exc)
        return False

    endpoint = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": _safe_truncate(message_html),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    return _send_telegram_message(client, endpoint, payload, "status")


def _format_card(job: JobItem, scored: ScoredJob) -> str:
    title = html.escape(job.title)
    company = html.escape(job.company)
    source = html.escape(job.source)
    salary = html.escape(scored.salary_range)
    work_mode = html.escape(scored.work_mode)
    stack = html.escape(
        ", ".join(scored.tech_stack) if scored.tech_stack else "Tidak spesifik"
    )
    reason = html.escape(scored.match_reason)
    flags = (
        "\n".join(f"• {html.escape(f)}" for f in scored.red_flags)
        if scored.red_flags
        else "• Tidak ada red flag mencolok"
    )
    pitch = html.escape(scored.pitch_hook)
    safe_url = html.escape(job.url, quote=True)

    badge = "🔥" if scored.score >= 85 else "🎯"

    return (
        f"{badge} <b>Skor {scored.score}/100 — {title}</b>\n"
        f"🏢 <b>Perusahaan:</b> {company} <i>({source})</i>\n"
        f"🌍 <b>Mode/Lokasi:</b> {work_mode}\n"
        f"💰 <b>Gaji:</b> {salary}\n"
        f"🛠 <b>Tech Stack:</b> <code>{stack}</code>\n\n"
        f"✅ <b>Alasan Cocok:</b>\n{reason}\n\n"
        f"⚠️ <b>Red Flags:</b>\n{flags}\n\n"
        f"✍️ <b>Draf Hook / Pitch:</b>\n<blockquote>{pitch}</blockquote>\n\n"
        f"🔗 <a href=\"{safe_url}\">Lamar Sekarang →</a>"
    )


def send_telegram_cards(
    matched_pairs: list[tuple[JobItem, ScoredJob]],
    client: httpx.Client,
    max_cards: int = 8,
) -> int:
    """
    Send up to max_cards Telegram messages, one per job. Returns sent count.
    Pacing: sleeps TELEGRAM_CARD_PACING_SECONDS between messages (not after
    the last card) to respect Telegram's per-chat burst limit.
    """
    try:
        token, chat_id = _get_telegram_config()
    except RuntimeError as exc:
        logger.error("Telegram config error: %s", exc)
        return 0

    sorted_pairs = sorted(
        matched_pairs, key=lambda x: x[1].score, reverse=True
    )[:max_cards]
    endpoint = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    sent_count = 0
    total = len(sorted_pairs)

    for idx, (job, scored) in enumerate(sorted_pairs, start=1):
        card_html = _format_card(job, scored)
        payload = {
            "chat_id": chat_id,
            "text": _safe_truncate(card_html),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        ok = _send_telegram_message(
            client, endpoint, payload, f"card[{idx}/{total}] {job.url[:80]}"
        )
        if ok:
            sent_count += 1

        if idx < total:
            time.sleep(TELEGRAM_CARD_PACING_SECONDS)

    logger.info("Sent %d/%d Telegram cards.", sent_count, total)
    return sent_count