"""Asking an AI for JSON, the way Pantry Portal and Power Tracker do: Gemini
first (the family's key and the same model list the circular reader uses),
then Groq through byerway's gateway when Gemini is out of free requests,
busy, or has no key. Used for reading recipes for P³.

The gateway key lives in data/gateway.json ({"url", "key"}), copied from
~/infra/gateway/.env when the server is deployed; without it there's no
backup, only Gemini."""
import base64
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import httpx

from .adapters import vision_extractor as vx

log = logging.getLogger(__name__)

GATEWAY_FILE = Path(os.environ.get("DATA_DIR", "/app/data")) / "gateway.json"
GEMINI_TIMEOUT = 45
# Stop trying more Gemini models after this long, so Groq still answers in time.
GEMINI_BUDGET_S = 40
GROQ_TIMEOUT = 60
# Groq models behind the gateway: "reasoning" reads pictures, "big" is text.
GROQ_VISION, GROQ_TEXT = "reasoning", "big"


class AIError(Exception):
    """Neither Gemini nor Groq gave an answer; the message says why, in words."""


def json_from(text: str):
    """The JSON object or array in a model's answer (code fences and chatter allowed)."""
    t = str(text or "").strip()
    if "```" in t:
        parts = t.split("```")
        t = parts[1] if len(parts) > 1 else parts[0]
        t = re.sub(r"^json\s*", "", t.strip(), flags=re.I)
    try:
        return json.loads(t)
    except ValueError:
        pass
    m = re.search(r"[\[{].*[\]}]", t, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except ValueError:
            return None
    return None


def _gateway() -> tuple[str, str]:
    try:
        g = json.loads(GATEWAY_FILE.read_text(encoding="utf-8"))
        return str(g.get("url") or "http://127.0.0.1:4000").rstrip("/"), str(g.get("key") or "")
    except (OSError, ValueError):
        return "", ""


async def _gemini(client: httpx.AsyncClient, prompt: str, image: Optional[bytes], mime: str) -> tuple[object, str, str]:
    """(answer, model, why-not). Each model once: a model that's out for the
    day or not offered is skipped (and remembered, like the circular reader);
    a refused key stops trying Gemini."""
    key = await vx._resolve_gemini_key()
    if not key:
        return None, "", "no Gemini key"
    parts = [{"text": prompt}]
    if image:
        parts.insert(0, {"inline_data": {"mime_type": mime, "data": base64.standard_b64encode(image).decode()}})
    body = {"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.2, "maxOutputTokens": 8192}}
    why = "Gemini models are out for today"
    start = time.time()
    for model in vx._usable_models():
        if time.time() - start > GEMINI_BUDGET_S:
            why = "Gemini is slow right now"
            break
        try:
            r = await client.post(f"{vx._API_BASE}/{model}:generateContent", params={"key": key}, json=body,
                                  timeout=GEMINI_TIMEOUT)
        except httpx.HTTPError as e:
            why = "Gemini didn't answer (%s)" % type(e).__name__
            continue
        if r.status_code == 200:
            try:
                text = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
            except (KeyError, IndexError, ValueError):
                why = "Gemini gave an empty answer"
                continue
            got = json_from(text)
            if got is not None:
                return got, model, ""
            why = "Gemini's answer wasn't readable"
            continue
        if r.status_code == 429:
            if "PerDay" in r.text:
                vx._model_blocked_until[model] = time.time() + 3600
            why = "Gemini is out of free requests"
            continue
        if r.status_code == 404:
            vx._model_blocked_until[model] = time.time() + 6 * 3600
            continue
        if r.status_code in (400, 401, 403):
            return None, "", "Google refused the Gemini key"
        why = "Gemini is busy (HTTP %d)" % r.status_code
    return None, "", why


async def _groq(client: httpx.AsyncClient, prompt: str, image: Optional[bytes], mime: str) -> tuple[object, str, str]:
    url, key = _gateway()
    if not url or not key:
        return None, "", "no Groq backup set up"
    content: object = prompt
    if image:
        content = [{"type": "text", "text": prompt},
                   {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (mime, base64.standard_b64encode(image).decode())}}]
    model = GROQ_VISION if image else GROQ_TEXT
    try:
        r = await client.post(url + "/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                              json={"model": model, "messages": [{"role": "user", "content": content}],
                                    "temperature": 0.2, "max_tokens": 4096}, timeout=GROQ_TIMEOUT)
    except httpx.HTTPError as e:
        return None, "", "Groq didn't answer (%s)" % type(e).__name__
    if r.status_code != 200:
        return None, "", "Groq said no (HTTP %d)" % r.status_code
    try:
        text = r.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, ValueError):
        return None, "", "Groq gave an empty answer"
    got = json_from(text)
    return (got, "groq/" + model, "") if got is not None else (None, "", "Groq's answer wasn't readable")


async def ask_json(prompt: str, image: Optional[bytes] = None, mime: str = "image/jpeg",
                   client: Optional[httpx.AsyncClient] = None) -> tuple[object, str]:
    """(parsed JSON, which model answered). Gemini, then Groq. Raises AIError."""
    own = client is None
    client = client or httpx.AsyncClient(follow_redirects=True)
    try:
        got, model, why_g = await _gemini(client, prompt, image, mime)
        if got is not None:
            return got, model
        log.info("ai: Gemini couldn't (%s); asking Groq", why_g)
        got, model, why_q = await _groq(client, prompt, image, mime)
        if got is not None:
            return got, model
        raise AIError("%s, and %s." % (why_g, why_q))
    finally:
        if own:
            await client.aclose()
