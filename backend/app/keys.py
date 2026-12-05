"""Does each key the grocery server uses work right now? The same answers
Pantry Portal's and Power Tracker's Test buttons give:

    ok · out_of_requests · busy · not_allowed · rejected · error · not_set
    (and "demo" for OCR.space's shared demo key)

P³'s "Test my keys" button asks here (GET /api/keys/test, byerway only).
Each test is one tiny request to the key's own service; a key is never in
an answer."""
import base64
import os
from typing import Optional

import httpx

from . import ai
from .adapters import vision_extractor as vx

# id, name, what it's for
KEYS = [
    ("gemini", "Gemini key", "ShopRite prices and reading recipes (the key saved in the pantry)"),
    ("ocr", "OCR.space key", "Reading circular pages as text"),
    ("groq", "Groq backup", "Takes over when Gemini is out or busy (through byerway's gateway)"),
]

WORDS = {
    "ok": "Works",
    "out_of_requests": "Out of free requests",
    "busy": "Busy, try later",
    "not_allowed": "Can't use the model",
    "rejected": "Key rejected",
    "error": "Couldn't check",
    "not_set": "Not set",
    "demo": "Shared demo key",
}

GROQ_IN_GEMINI = "That is a Groq key (gsk_...), not a Gemini key."
# A 1-pixel picture: OCR.space checks the key before it looks at the image.
_DOT_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def _by_code(code: int) -> str:
    if code in (400, 401, 403):
        return "rejected"
    if code == 429:
        return "out_of_requests"
    if code == 404:
        return "not_allowed"
    if code >= 500:
        return "busy"
    return "error"


async def test_gemini(client: httpx.AsyncClient, key: Optional[str]) -> dict:
    """Each model in turn, like a real call. A wrong key stops at once; a model
    the key can't use (404), a busy one or a used-up one moves to the next."""
    key = (key or "").strip()
    if not key:
        return {"status": "not_set"}
    if key.startswith("gsk_"):
        return {"status": "rejected", "note": GROQ_IN_GEMINI}
    body = {"contents": [{"parts": [{"text": "Reply with OK"}]}], "generationConfig": {"maxOutputTokens": 16}}
    seen = set()
    for model in vx._MODELS:
        try:
            r = await client.post("%s/%s:generateContent" % (vx._API_BASE, model), params={"key": key},
                                  json=body, timeout=15)
        except httpx.HTTPError:
            seen.add("timeout")
            continue
        if r.status_code == 200:
            return {"status": "ok", "model": model}
        if r.status_code in (400, 401, 403):
            return {"status": "rejected"}
        seen.add(r.status_code)
    if 429 in seen:
        return {"status": "out_of_requests"}
    if "timeout" in seen or any(isinstance(s, int) and s >= 500 for s in seen):
        return {"status": "busy"}
    return {"status": "not_allowed" if 404 in seen else "error"}


async def test_ocr(client: httpx.AsyncClient, key: Optional[str]) -> dict:
    key = (key or "").strip()
    if not key:
        return {"status": "not_set"}
    if key == "helloworld":
        return {"status": "demo", "note": "No OCR_SPACE_KEY is set, so it uses OCR.space's shared demo key "
                                          "(about 10 pages an hour)."}
    try:
        r = await client.post("https://api.ocr.space/parse/image", timeout=25,
                              data={"apikey": key, "OCREngine": "2"},
                              files={"file": ("dot.png", _DOT_PNG, "image/png")})
    except httpx.HTTPError:
        return {"status": "busy"}
    return {"status": "ok"} if r.status_code == 200 else {"status": _by_code(r.status_code)}


async def test_groq(client: httpx.AsyncClient, gateway: tuple) -> dict:
    """Through byerway's gateway, the way ai.py asks. The gateway names the
    model that answered, so a fallback to the local model isn't a "Works"."""
    url, key = gateway
    if not url or not key:
        return {"status": "not_set", "note": "data/gateway.json is missing"}
    try:
        r = await client.post(url + "/v1/chat/completions", headers={"Authorization": "Bearer " + key}, timeout=30,
                              json={"model": ai.GROQ_TEXT, "messages": [{"role": "user", "content": "Reply with OK"}],
                                    "max_tokens": 64})
    except httpx.HTTPError:
        return {"status": "busy", "note": "the gateway didn't answer"}
    if r.status_code != 200:
        out = {"status": _by_code(r.status_code)}
        if out["status"] == "rejected":
            out["note"] = "the gateway refused the gateway key"
        return out
    answered = r.headers.get("x-litellm-model-name") or ""
    if answered and not answered.startswith("groq/"):
        return {"status": "busy", "note": "Groq didn't answer; the gateway used %s instead" % answered}
    return {"status": "ok", "model": answered or "groq/" + ai.GROQ_TEXT}


async def _one(kid: str, client: httpx.AsyncClient) -> dict:
    if kid == "gemini":
        return await test_gemini(client, await vx._resolve_gemini_key())
    if kid == "ocr":
        return await test_ocr(client, vx._get_ocr_key())
    return await test_groq(client, ai._gateway())


async def is_set(kid: str) -> bool:
    if kid == "gemini":
        return bool(await vx._resolve_gemini_key())
    if kid == "ocr":
        return vx._get_ocr_key() not in ("", "helloworld")
    return all(ai._gateway())


async def listing() -> list[dict]:
    return [{"id": k, "label": label, "use": use, "set": await is_set(k)} for k, label, use in KEYS]


async def run(kid: Optional[str] = None, client: Optional[httpx.AsyncClient] = None) -> list[dict]:
    """Test one key (by id) or all three. Raises KeyError for an unknown id."""
    ids = [k for k, _, _ in KEYS]
    if kid and kid not in ids:
        raise KeyError(kid)
    own = client is None
    client = client or httpx.AsyncClient(follow_redirects=True)
    try:
        out = []
        for k, label, use in KEYS:
            if kid and k != kid:
                continue
            got = await _one(k, client)
            out.append(dict({"id": k, "label": label, "use": use, "words": WORDS[got["status"]]}, **got))
        return out
    finally:
        if own:
            await client.aclose()
