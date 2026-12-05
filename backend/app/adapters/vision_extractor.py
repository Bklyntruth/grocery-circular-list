"""Gemini Flash vision-based grocery deal extractor.

Uses Gemini 1.5 Flash (free tier, no credit card) to extract structured
deal data from circular page images.

Get a free key at https://aistudio.google.com — no credit card needed.
Free tier: 1,500 requests/day, 15 requests/minute.

Set the key before starting the server:
    $env:GEMINI_API_KEY = "AIza..."
    python -m uvicorn backend.app.main:app ...

Architecture note — WHY per-page, not batched
-----------------------------------------------
Sending multiple pages in one Gemini request causes two failure modes:
  1. Gemini summarises instead of itemising when overwhelmed with images.
  2. Long responses get truncated mid-JSON, silently dropping items.
Each page is processed independently so every item on every page is
captured at full accuracy.  A semaphore caps concurrent requests at 5,
staying safely under the free-tier 15 req/min limit.
DO NOT revert to a batched/all-at-once approach.
"""

import asyncio
import base64
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv

_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"

log = logging.getLogger(__name__)

# Tried in order. New Google AI Studio projects get 404 "no longer available to
# new users" for 2.5 Flash, so a key from a newer project used to read no
# ShopRite prices at all; the others are what Power Tracker and Pantry
# Portal's server fall back to (keep the three lists in the same order).
_MODELS = ["gemini-2.5-flash", "gemini-3.1-flash-lite", "gemini-flash-lite-latest"]
_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

# One page at a time — focused, precise, no truncation risk.
_PROMPT = (
    "You are reading ONE page of a grocery store weekly circular.\n"
    "Extract EVERY sale deal on this page that has a visible price.\n"
    "Return a JSON array where each element has exactly these fields:\n"
    '  "name"  : product name only — a real grocery product (string, keep concise, 2-6 words)\n'
    '  "price" : sale price exactly as shown, e.g. "$2.99", "2/$5", "BOGO" (string or null)\n'
    '  "unit"  : size/quantity only, e.g. "12 oz", "per lb" — omit fine print (string or null)\n'
    "Rules:\n"
    "- name must be an actual food or household product, never a date, store name, or slogan\n"
    "- SKIP: date ranges (e.g. 'Valid thru', 'Thru Saturday', any line containing a month/year)\n"
    "- SKIP: store brand banners, circular headers, legal fine print, page numbers\n"
    "- SKIP: anything whose 'name' would be a unit, size, or quantity alone (e.g. '12 oz', 'per lb')\n"
    "- List every individual product separately — do NOT group or summarise\n"
    "Return ONLY the JSON array. No markdown, no explanation, no extra text."
)

# Max concurrent Gemini requests. Free tier is 15 req/min; 5 concurrent
# balances speed and rate-limit headroom for a 13-page circular.
_SEMAPHORE = asyncio.Semaphore(5)

# model -> time it may be tried again. Set when Gemini reports that model's
# DAILY free limit is used up (waiting won't help until it resets, so skip it
# for an hour instead of stalling every remaining page for ~2 minutes), or that
# this key can't use the model at all (404, skipped for 6 hours). Free limits
# are per model, so the next model in _MODELS still gets its turn.
_model_blocked_until: dict[str, float] = {}


def _usable_models() -> list[str]:
    now = time.time()
    return [m for m in _MODELS if _model_blocked_until.get(m, 0.0) <= now]

_cache: dict[str, list[dict]] = {}
_cache_ts: dict[str, float] = {}   # NID → unix timestamp of last fill
_CACHE_TTL = 6 * 3600              # 6 hours — re-extract after circular updates

# Patterns that indicate a garbled / non-product entry
import re as _re
_DATE_RE = _re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b"
    r"|\bthru\b|\bvalid\b|\beffective\b|\bsaturday\b|\bsunday\b"
    r"|\bmonday\b|\btuesday\b|\bwednesday\b|\bthursday\b|\bfriday\b"
    r"|\b202[0-9]\b",
    _re.I,
)
_UNIT_ONLY_RE = _re.compile(
    r"^[\d\s./\-]*(oz|fl oz|lb|lbs|pk|ct|ml|g|kg|btl|can|pkg|qt|gal|pint|doz|count)\.?\s*$",
    _re.I,
)


def _recover_partial_json(text: str) -> list[dict]:
    """Extract complete JSON objects from a truncated array string."""
    items = []
    depth = 0
    start = None
    for i, ch in enumerate(text):
        if ch == '{':
            if depth == 0:
                start = i
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    obj = json.loads(text[start:i + 1])
                    if isinstance(obj, dict) and obj.get("name"):
                        items.append(obj)
                except json.JSONDecodeError:
                    pass
                start = None
    return items


def _is_valid_deal(d: dict) -> bool:
    name = (d.get("name") or "").strip()
    if not name or len(name) < 3:
        return False
    if _DATE_RE.search(name):
        return False
    if _UNIT_ONLY_RE.match(name):
        return False
    # Price must look like money; skip entries that only have None/empty price
    price = (d.get("price") or "").strip()
    if not price:
        return False
    return True


async def extract_deals(
    image_urls: list[str],
    *,
    cache_key: Optional[str] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> list[dict]:
    """Download circular page images and extract deals via Gemini Flash vision.

    Each page is sent as its own Gemini request so every item is captured
    individually with its price and image context.

    Returns [] if GEMINI_API_KEY is not set or all pages fail.
    Results are cached in memory for the server session lifetime.
    """
    if cache_key and cache_key in _cache:
        import time
        age = time.time() - _cache_ts.get(cache_key, 0)
        if age < _CACHE_TTL:
            log.debug("vision cache hit %s (%d deals, age %.0fs)", cache_key, len(_cache[cache_key]), age)
            return _cache[cache_key]
        # Stale cache — re-extract
        log.info("vision cache expired for %s (age %.0fs) — re-extracting", cache_key, age)
        _cache.pop(cache_key, None)
        _cache_ts.pop(cache_key, None)

    api_key = await _resolve_gemini_key()
    if not api_key:
        log.warning("No Gemini key (GEMINI_API_KEY or pantry) — skipping vision price extraction")
        return []

    own_client = http_client is None
    http = http_client or httpx.AsyncClient(timeout=60, follow_redirects=True)
    try:
        deals = await _extract_all_pages(image_urls, http, api_key)
    finally:
        if own_client:
            await http.aclose()

    if cache_key and deals:
        import time
        _cache[cache_key] = deals
        _cache_ts[cache_key] = time.time()
    log.info("vision extracted %d deals from %d pages (key=%s)",
             len(deals), len(image_urls), cache_key)
    return deals


_pantry_key: Optional[str] = None
_pantry_key_ts = 0.0
_PANTRY_KEY_TTL = 3600


async def _resolve_gemini_key() -> Optional[str]:
    """GEMINI_API_KEY from the environment/.env, else the key the family saved
    in Pantry Portal (Settings → Gemini key), read from the pantry Apps Script
    named in data/rescan.json. Cached for an hour."""
    global _pantry_key, _pantry_key_ts
    load_dotenv(_ENV_FILE, override=True)
    env_key = os.environ.get("GEMINI_API_KEY")
    if env_key:
        return env_key
    import time
    if _pantry_key and time.time() - _pantry_key_ts < _PANTRY_KEY_TTL:
        return _pantry_key
    try:
        cfg_path = Path(os.environ.get("DATA_DIR", "/app/data")) / "rescan.json"
        sheets_url = json.loads(cfg_path.read_text(encoding="utf-8")).get("sheets_url")
    except (OSError, ValueError):
        return None
    if not sheets_url:
        return None
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
            r = await c.get(sheets_url, params={"action": "get_gemini_key"})
            key = (r.json() or {}).get("key") or None
            if key == "_server":     # older Pantry Portal builds saved this placeholder
                key = None
    except Exception as e:
        log.warning("could not read Gemini key from pantry: %s", e)
        return None
    _pantry_key, _pantry_key_ts = key, time.time()
    return key


def clear_cache(cache_key: Optional[str] = None) -> None:
    if cache_key:
        _cache.pop(cache_key, None)
        _cache_ts.pop(cache_key, None)
    else:
        _cache.clear()
        _cache_ts.clear()


async def _extract_all_pages(
    urls: list[str], http: httpx.AsyncClient, api_key: str
) -> list[dict]:
    """Process every page independently in parallel (max 5 concurrent)."""
    tasks = [_extract_one_page(url, http, api_key) for url in urls]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    deals: list[dict] = []
    seen: set[str] = set()
    for r in results:
        if isinstance(r, Exception):
            log.warning("page extraction error: %s", r)
            continue
        for d in r:
            if not _is_valid_deal(d):
                log.debug("vision filter dropped: %s", d.get("name"))
                continue
            key = (d.get("name", "") + "|" + (d.get("price") or "")).lower()
            if key not in seen:
                seen.add(key)
                deals.append(d)
    return deals


# OCR.space key — read from env, fall back to demo key for quick starts.
# Register free at https://ocr.space/OCRAPI (500 pages/month, no credit card).
# Set OCR_SPACE_KEY in .env for production.  The 'helloworld' demo key is rate-
# limited to ~10 requests/hour and should only be used for initial testing.
def _get_ocr_key() -> str:
    load_dotenv(_ENV_FILE, override=True)
    return os.environ.get("OCR_SPACE_KEY", "helloworld")

_OCR_KEY = None  # resolved lazily at call time

# Price patterns — ordered most-specific first.
# Handles OCR quirks: slash often dropped ("2$4" instead of "2/$4"),
# dollar sign sometimes missed on the total ("2 $4"), etc.
_PRICE_RE = re.compile(
    r'(?:'
    r'(?P<cents>\d{1,3})\s*[¢c]\b'                                       # 39¢ / 99c
    r'|(?P<multi>\d{1,2})\s*[/\\]?\s*\$\s*(?P<mprice>\d{1,3}(?:\.\d{2})?)'  # 2/$5 or 2$5
    r'|(?P<mfor>\d{1,2})\s+for\s+\$?\s*(?P<forprice>\d{1,3}(?:\.\d{2})?)'   # 2 for $5
    r'|\$\s*(?P<dollar>\d{1,3}(?:\.\d{2})?)'                               # $3.99
    r')',
    re.I
)

_JUNK_LINE = re.compile(
    r'^\s*(?:\d{1,2}|\*+|save\b|limit\b|valid\b|offer|wou?\s*buy|thru\b|sunday|monday|'
    r'tuesday|wednesday|thursday|friday|saturday|jan|feb|mar|apr|may|jun|jul|aug|sep|'
    r'oct|nov|dec|shop.?rite|celebrating|america|birthday|stock|buy\s*\d|\s*)[\s\W]*$',
    re.I
)

# Maximum believable prices
_MAX_SINGLE  = 80.0   # lobster, large meat cuts, etc.
_MAX_MULTI_U = 25.0   # per-unit in a "N for $X" deal


def _parse_price(match: re.Match, line: str) -> str | None:
    """Convert a regex match to a clean price string, or None if implausible.

    Rejects:
    - Prices > $80 for a single item
    - 3-digit integers without a decimal (e.g. 249 — misread OCR artefacts)
    - Lines where the ONLY content besides the price is a limit/coupon phrase
    """
    # Only reject if the ENTIRE line is a coupon/limit phrase with no product context.
    # Don't reject valid price lines that happen to mention "limit" among other text.
    stripped = line.strip()
    is_limit_only_line = bool(re.match(
        r'^\s*(?:limit|buy\s+\d|when\s+you|with\s+card|save\b|valid\b)[^\$\d]*$',
        stripped, re.I
    ))
    if is_limit_only_line:
        return None

    if match.group("cents"):
        val = int(match.group("cents"))
        if val > 99:
            return None
        return f"{val}¢"

    if match.group("multi") and match.group("mprice"):
        n = int(match.group("multi"))
        total = float(match.group("mprice"))
        if n < 2 or n > 10 or total <= 0 or total > _MAX_SINGLE or (total / n) > _MAX_MULTI_U:
            return None
        price = f"{n}/${total:.2f}"
        return price.rstrip("0").rstrip(".")

    if match.group("mfor") and match.group("forprice"):
        n = int(match.group("mfor"))
        total = float(match.group("forprice"))
        if n < 2 or n > 10 or total <= 0 or total > _MAX_SINGLE or (total / n) > _MAX_MULTI_U:
            return None
        price = f"{n}/${total:.2f}"
        return price.rstrip("0").rstrip(".")

    if match.group("dollar"):
        raw = match.group("dollar")
        val = float(raw)
        if val <= 0 or val > _MAX_SINGLE:
            return None
        # Reject raw integers >= 100 with no decimal — almost always OCR artefacts
        if "." not in raw and val >= 100:
            return None
        price = f"${val:.2f}"
        return price.rstrip("0").rstrip(".")

    return None


async def _extract_page_ocr(url: str, http: httpx.AsyncClient) -> list[dict]:
    """OCR.space — primary extractor. Free, 500 pages/month with a registered key."""
    try:
        img_r = await http.get(url, timeout=30)
        if img_r.status_code != 200:
            return []
        b64 = base64.standard_b64encode(img_r.content).decode()
        ct = img_r.headers.get("content-type", "image/jpeg").split(";")[0].strip()

        resp = await http.post(
            "https://api.ocr.space/parse/image",
            data={
                "apikey": _get_ocr_key(),
                "base64Image": f"data:{ct};base64,{b64}",
                "language": "eng",
                "isTable": "false",
                "scale": "true",
                "OCREngine": "2",
            },
            timeout=60,
        )
        if resp.status_code == 429:
            log.warning("OCR.space rate limit hit — key may need upgrading at ocr.space/OCRAPI")
            return []
        result = resp.json()
        if result.get("IsErroredOnProcessing") or result.get("OCRExitCode") == 6:
            log.warning("OCR.space error for %s: %s", url, result.get("ErrorMessage"))
            return []
        raw_text = result.get("ParsedResults", [{}])[0].get("ParsedText", "")
    except Exception as exc:
        log.warning("OCR.space error %s: %s", url, exc)
        return []

    # Parse deals from the OCR text
    lines = raw_text.splitlines()
    deals: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        price_match = _PRICE_RE.search(line)
        if price_match:
            price_str = _parse_price(price_match, line)
            if price_str:
                # Name comes from the preceding 1-2 non-junk, non-date lines
                name_parts = []
                for j in range(max(0, i - 3), i):
                    candidate = lines[j].strip()
                    if (candidate
                            and not _JUNK_LINE.match(candidate)
                            and not _PRICE_RE.search(candidate)
                            and not _DATE_RE.search(candidate)):
                        name_parts.append(candidate)
                name = " ".join(name_parts[-2:]).strip() if name_parts else ""
                if not name and i + 1 < len(lines):
                    name = lines[i + 1].strip()
                if name and len(name) > 3 and not _DATE_RE.search(name):
                    deals.append({"name": name, "price": price_str, "unit": None})
        i += 1

    return [d for d in deals if _is_valid_deal(d)]


async def _ask_gemini(http: httpx.AsyncClient, model: str, api_key: str,
                      payload: dict, url: str) -> tuple[Optional[httpx.Response], str]:
    """One model's go at one page: (response, "ok" | "next" | "stop").

    "next": this model can't answer (not offered to this key, its daily free
    limit is used up, or it stayed busy), so the caller tries the next model.
    "stop": the key itself was refused, or the per-minute limit didn't clear
    after backing off; another model won't do better, so keep the OCR result.
    """
    # Free tier is ~10-15 requests/min, so a big circular (ShopRite: two
    # overlapping weeks, ~50 pages) hits 429s. Back off and retry instead
    # of dropping the page — a dropped page loses every deal on it.
    rate_waits = [15, 30, 60]
    errors = 0
    while True:
        try:
            resp = await http.post(
                f"{_API_BASE}/{model}:generateContent",
                params={"key": api_key},
                json=payload,
                timeout=90,
            )
        except Exception as exc:
            errors += 1
            log.warning("Gemini %s error for %s (attempt %d): %s", model, url, errors, exc)
            if errors < 2:
                await asyncio.sleep(5)
                continue
            return None, "next"
        code = resp.status_code
        if code == 200:
            return resp, "ok"
        if code == 429:
            if "PerDay" in resp.text:
                _model_blocked_until[model] = time.time() + 3600
                log.warning("Gemini %s daily free-tier limit reached — skipping it for 1h", model)
                return None, "next"
            if rate_waits:
                wait = rate_waits.pop(0)
                log.info("Gemini rate limit — retrying in %ds for %s", wait, url)
                await asyncio.sleep(wait)
                continue
            log.warning("Gemini quota exhausted — using OCR result for %s", url)
            return None, "stop"
        if code == 404:
            _model_blocked_until[model] = time.time() + 6 * 3600
            log.warning("Gemini %s isn't available to this key — trying the next model", model)
            return None, "next"
        if code >= 500:
            errors += 1
            log.warning("Gemini %s busy (HTTP %d) for %s (attempt %d)", model, code, url, errors)
            if errors < 2:
                await asyncio.sleep(5)
                continue
            return None, "next"
        # 400 / 401 / 403: a bad or blocked key, or a page Gemini won't take.
        log.warning("Gemini refused %s (HTTP %d): %s", url, code, resp.text[:160])
        return None, "stop"


async def _extract_one_page(
    url: str, http: httpx.AsyncClient, api_key: str
) -> list[dict]:
    """Extract deals from one circular page.

    PRIMARY:  OCR.space (free, 500 pages/month, no daily quota)
    FALLBACK: Gemini Flash (richer structured output, used when OCR returns
              fewer than 5 items — e.g. dense image-heavy pages)

    OCR.space first means no daily Gemini quota jams in normal use.
    Gemini steps in silently when OCR misses items on complex pages.
    """
    # ── PRIMARY: OCR.space ───────────────────────────────────────────────
    ocr_deals = await _extract_page_ocr(url, http)
    if len(ocr_deals) >= 5:
        log.debug("OCR.space got %d deals from %s", len(ocr_deals), url)
        return ocr_deals

    # OCR returned too few — try Gemini for better structured extraction
    if not api_key:
        return ocr_deals  # no key configured, return what we have
    if not _usable_models():
        return ocr_deals  # every model's daily quota used up (or unavailable) earlier

    log.debug("OCR only got %d deals, trying Gemini for %s", len(ocr_deals), url)

    # ── Download image for Gemini ────────────────────────────────────────
    try:
        r = await http.get(url, timeout=30)
        if r.status_code != 200:
            return ocr_deals
        ct = r.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        if ct not in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
            ct = "image/jpeg"
        image_b64 = base64.standard_b64encode(r.content).decode()
    except Exception as exc:
        log.warning("image download for Gemini %s: %s", url, exc)
        return ocr_deals

    payload = {
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": ct, "data": image_b64}},
                {"text": _PROMPT},
            ]
        }],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 16384},
    }

    # ── FALLBACK: Gemini ─────────────────────────────────────────────────
    async with _SEMAPHORE:
        resp = None
        for model in _usable_models():
            resp, verdict = await _ask_gemini(http, model, api_key, payload, url)
            if verdict == "ok":
                break
            resp = None
            if verdict == "stop":         # the key was refused: another model won't help
                return ocr_deals
        if resp is None:
            return ocr_deals

    try:
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    except (KeyError, IndexError) as exc:
        log.warning("Gemini unexpected response for %s: %s", url, exc)
        return []

    # Strip markdown code fences if present
    if "```" in text:
        segments = text.split("```")
        text = segments[1] if len(segments) > 1 else segments[0]
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()

    try:
        result = json.loads(text)
        if isinstance(result, list):
            return [d for d in result if isinstance(d, dict) and d.get("name")]
        return []
    except json.JSONDecodeError:
        # Truncated response — recover complete objects before the cut-off point
        recovered = _recover_partial_json(text)
        if recovered:
            log.info("vision: recovered %d items from truncated JSON on %s", len(recovered), url)
            return recovered
        log.warning("vision: unrecoverable JSON from page %s: %s", url, text[:200])
        return []
