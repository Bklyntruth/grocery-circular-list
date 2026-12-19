import asyncio
import imaplib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import locator, grocery_list, pantry_view, pantry_list, food, meals, ai, keys
from .adapters import email_imap
from . import cache, rescan, push
from .adapters import registry as adapter_registry
from .adapters import foodway, vision_extractor
from .adapters.foodway import _img_store
from .categorizer import categorize
from .models import Circular, CircularItem, Store


class ImapSource(BaseModel):
    domain: str
    label: str = ""
    startKeyword: str = ""
    endKeyword: str = ""


class ImapParseRequest(BaseModel):
    email_address: str
    password: str
    host: Optional[str] = None
    port: int = 993
    sources: list[ImapSource]
    days_back: int = 8

_ZIP_RE = re.compile(r"\b(\d{5})\b")


def _extract_zip(location: str) -> Optional[str]:
    m = _ZIP_RE.search(location)
    return m.group(1) if m else None


# ?refresh=1 drops the 6-hour Foodway / vision-OCR memory caches and skips the
# 24-hour SQLite cache (cache.py) so the next fetch re-reads the circulars. Throttled because vision re-extraction spends
# Gemini quota; a refresh inside the window just serves the cached results.
_REFRESH_MIN_INTERVAL = 10 * 60
_last_refresh = 0.0


def _maybe_clear_result_caches(refresh: bool) -> bool:
    """Clear cached circular results if asked and not throttled. Returns True if cleared."""
    global _last_refresh
    if not refresh or time.time() - _last_refresh < _REFRESH_MIN_INTERVAL:
        return False
    _last_refresh = time.time()
    foodway._result_cache.clear()
    foodway._cache_ts.clear()
    vision_extractor._cache.clear()
    vision_extractor._cache_ts.clear()
    return True


async def _fetch_items(adapter, store: Store, zip_code: str) -> list[CircularItem]:
    """Fetch circular items for a store.

    Primary path: adapter.fetch().
    Fallback: if fetch() returns nothing and the adapter implements
    page_image_urls(), run per-page vision extraction automatically.
    This means any new adapter only needs page_image_urls() to get full
    deal extraction — no separate vision wiring required.
    """
    try:
        items = await adapter.fetch(store, postal_code=zip_code)
    except Exception:
        items = []

    if not items:
        try:
            page_urls = await adapter.page_image_urls(store, postal_code=zip_code)
        except Exception:
            page_urls = []

        if page_urls:
            cache_key = f"{adapter.name}:{store.id}"
            deals = await vision_extractor.extract_deals(page_urls, cache_key=cache_key)
            items = [
                CircularItem(
                    name=d["name"],
                    price=d.get("price"),
                    unit=d.get("unit"),
                    category=categorize(d["name"]),
                )
                for d in deals
                if d.get("name")
            ]

    return items


app = FastAPI(
    title="Grocery Circular List",
    description=(
        "Finds grocery stores near a location and returns weekly circular data. "
        "No API keys required — store lookup uses OpenStreetMap. "
        "Interactive docs: /docs"
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


# ── Read-only pantry summaries, for /usr/local/bin/pantry and byerhub ─
# Plain text so a terminal, a byerhub tool, or P³ can show it straight.
# Reads the same pantry sheet the Grocery Server already writes to.
async def _pantry_rows(sheet: str) -> list[dict]:
    import httpx
    cfg = rescan.load_config()
    url = cfg.get("sheets_url") or ""
    ws = cfg.get("workspace_id") or ""
    if not url:
        raise HTTPException(503, "pantry sheet is not configured yet")
    # CircularDeals has thousands of rows after a rescan; Apps Script was
    # finishing the read in ~80 s, blowing a 60 s cap. 120 s matches rescan.
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as c:
        r = await c.get(url, params={"action": "read", "sheet": sheet})
        r.raise_for_status()
        rows = r.json()
    if not isinstance(rows, list) or len(rows) < 1:
        return []
    hdr = [str(h) for h in rows[0]]
    out = []
    for raw in rows[1:]:
        row = dict(zip(hdr, raw))
        if ws and str(row.get("workspace_id") or "") not in ("", ws):
            continue
        out.append(row)
    return out


@app.get("/api/pantry/low", response_class=Response)
async def pantry_low() -> Response:
    """Items at or below their restock level — the same list Pantry Portal
    highlights on Home. Plain text so terminals and P³ can show it as-is."""
    text = pantry_view.low_text(await _pantry_rows("Products"), await _pantry_rows("Inventory"))
    return Response(content=text + "\n", media_type="text/plain")


@app.get("/api/pantry/find", response_class=Response)
async def pantry_find(q: str = Query("", max_length=120)) -> Response:
    """Live circular deals matching a search term, cheapest first. Used by
    'pantry-find tuna' and the byerhub pantry-find button. With no q, lists
    the cheapest live deals overall so a tapped-without-typing button is
    still useful."""
    text = pantry_view.find_text(await _pantry_rows("CircularDeals"),
                                 datetime.now().date().isoformat(), q)
    return Response(content=text + "\n", media_type="text/plain")


@app.get("/api/pantry/deals", response_class=Response)
async def pantry_deals() -> Response:
    """This week's circular deals, grouped by store. Reads CircularDeals,
    which the scheduled rescan fills."""
    text = pantry_view.deals_text(await _pantry_rows("CircularDeals"),
                                  datetime.now().date().isoformat())
    return Response(content=text + "\n", media_type="text/plain")


@app.get("/api/pantry/summary", response_class=Response)
async def pantry_summary() -> Response:
    """Low-stock + live deal count, in one short reply (two lines)."""
    today = datetime.now().date().isoformat()
    low = pantry_view.low_text(await _pantry_rows("Products"), await _pantry_rows("Inventory"))
    deals = pantry_view.deals_text(await _pantry_rows("CircularDeals"), today)
    return Response(content=low.split("\n", 1)[0] + "\n" + deals.split("\n", 1)[0] + "\n",
                    media_type="text/plain")


@app.get("/api/pantry/categories", response_class=Response)
async def pantry_categories() -> Response:
    """The pantry by category: items in each and which are low."""
    text = pantry_view.categories_text(await _pantry_rows("Products"), await _pantry_rows("Inventory"))
    return Response(content=text + "\n", media_type="text/plain")


@app.get("/api/pantry/store", response_class=Response)
async def pantry_store(q: str = Query("", max_length=200)) -> Response:
    """One store's live deals by section ("key food deals"), one section
    ("key food meat"), or a section across stores ("meat deals")."""
    text = pantry_view.store_text(await _pantry_rows("CircularDeals"),
                                  datetime.now().date().isoformat(), q)
    return Response(content=text + "\n", media_type="text/plain")


@app.get("/api/pantry/week", response_class=Response)
async def pantry_week() -> Response:
    """The weekly update: this week's circulars and what's low, by category.
    The same thing the Sunday lock-screen notification sums up."""
    week = pantry_view.week_summary(await _pantry_rows("Products"), await _pantry_rows("Inventory"),
                                    await _pantry_rows("CircularDeals"), datetime.now().date().isoformat())
    return Response(content=week["text"] + "\n", media_type="text/plain")


# ── The grocery list, for P³ ──────────────────────────────────────────
# Reads and changes the Pantry Portal grocery lists: the GroceryLists rows
# in the pantry sheet, which every phone pulls when it syncs. Only byerway
# itself may use these (P³ and byerhub run there): port 8000 is also open
# to the home network and the tailnet, and nobody else should be reading
# or editing the family's list through it.
_list_lock = asyncio.Lock()
_deals_cache: dict = {}


class ListSaid(BaseModel):
    said: str = ""


def _text(s: str) -> Response:
    return Response(content=s.rstrip() + "\n", media_type="text/plain")


def _local_only(request: Request) -> None:
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(403, "the grocery list only changes from byerway itself")


async def _sheet_post(body: dict) -> dict:
    """One Apps Script call on the pantry sheet, the way the app makes it.
    Apps Script answers a POST with a redirect to the result."""
    import httpx
    url = rescan.load_config().get("sheets_url") or ""
    if not url:
        raise HTTPException(503, "pantry sheet is not configured yet")
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        r = await c.post(url, content=json.dumps(body), headers={"Content-Type": "application/json"})
        r.raise_for_status()
    try:
        out = r.json()
    except ValueError:
        out = {}
    if isinstance(out, dict) and out.get("ok") is False:
        raise HTTPException(502, "the pantry sheet said: %s" % str(out.get("error") or "no")[:160])
    return out if isinstance(out, dict) else {}


async def _lists() -> tuple[list[dict], str, str]:
    """(the lists, the workspace, the default list's name)."""
    cfg = rescan.load_config()
    lists = pantry_list.rows_to_lists(await _pantry_rows("GroceryLists"))
    return lists, cfg.get("workspace_id") or "", cfg.get("grocery_list") or pantry_list.DEFAULT_NAME


async def _save_list(lst: dict, ws: str) -> None:
    await _sheet_post({"action": "upsert_grocery_list", "list": pantry_list.list_to_row(lst, ws)})


async def _live_deals() -> list[dict]:
    """CircularDeals, kept 10 minutes: the sheet takes up to 80 s to read it."""
    hit = _deals_cache.get("rows")
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    rows = await _pantry_rows("CircularDeals")
    _deals_cache["rows"] = (time.time(), rows)
    return rows


async def _change_list(said: str, change, create: bool = True) -> str:
    """Read the lists fresh, pick the one meant, change it, save it, and say
    what happened. `change(lst)` returns (reply, changed). Done under one
    lock so two requests at once don't undo each other."""
    async with _list_lock:
        lists, ws, default = await _lists()
        lst, problem = pantry_list.choose(lists, said, default, create=create, workspace_id=ws)
        if problem:
            return problem
        before = json.dumps(lst, sort_keys=True)
        reply, _ = change(lst)
        if json.dumps(lst, sort_keys=True) != before:
            await _save_list(lst, ws)
        return reply


@app.get("/api/pantry/list", response_class=Response)
async def pantry_list_show(request: Request, q: str = Query("", max_length=300)) -> Response:
    """A grocery list in a few lines ("what's on the costco list"), or
    every list when asked for "lists"."""
    _local_only(request)
    lists, _, default = await _lists()
    return _text(pantry_list.show_text(lists, q, default))


@app.get("/api/pantry/list/items")
async def pantry_list_items(request: Request, q: str = Query("", max_length=300)) -> dict:
    """One list as data, for P³'s watch app: each item with its id, its
    section and whether it's checked off."""
    _local_only(request)
    lists, _, default = await _lists()
    return pantry_list.items_view(lists, q, default)


class ListCheck(BaseModel):
    list_id: str
    checked: dict[str, bool] = {}


@app.post("/api/pantry/list/check")
async def pantry_list_check(body: ListCheck, request: Request) -> dict:
    """Checks items off, or back on, by the ids /items gave them (taps on
    the watch). Read fresh and saved under the same lock as every change."""
    _local_only(request)
    async with _list_lock:
        lists, ws, _ = await _lists()
        lst = next((l for l in lists if l["id"] == body.list_id), None)
        if lst is None:
            return {"ok": False, "say": "That list isn't there any more."}
        changed = pantry_list.set_checked(lst, dict(list(body.checked.items())[:200]))
        if changed:
            await _save_list(lst, ws)
    out = pantry_list.list_view(lst)
    out["changed"] = changed
    return out


@app.post("/api/pantry/list/add", response_class=Response)
async def pantry_list_add(body: ListSaid, request: Request) -> Response:
    """"add milk, eggs and 2 loaves of bread to the list"."""
    _local_only(request)
    what, _, store = pantry_list.add_request(body.said)
    known: tuple = ()
    if re.search(r"\s(?:and|&)\s", what):
        try:
            known = tuple(str(p.get("name") or "") for p in await _pantry_rows("Products"))
        except Exception:
            known = ()
    items, skipped = pantry_list.parse_items(what, known)
    if not items:
        return _text("Say what to add, like \"add milk and eggs to the list\".")

    def change(lst):
        done = pantry_list.add_items(lst, items, store=store)
        return pantry_list.added_text(lst, done, skipped), True
    return _text(await _change_list(body.said, change))


@app.post("/api/pantry/list/change", response_class=Response)
async def pantry_list_change(body: ListSaid, request: Request) -> Response:
    """"take milk off the list", "I got the eggs", "clear the checked ones"."""
    _local_only(request)
    kind, what, _ = pantry_list.change_request(body.said)
    if not kind:
        return _text("Say what to take off or check off, like \"take milk off the list\" or \"I got the eggs\".")

    def change(lst):
        res = pantry_list.remove_or_check(lst, kind, what)
        return pantry_list.changed_text(lst, kind, res), True
    return _text(await _change_list(body.said, change, create=False))


@app.post("/api/pantry/list/add-low", response_class=Response)
async def pantry_list_add_low(body: ListSaid, request: Request) -> Response:
    """Everything running low (Pantry Portal's rule), or one section's."""
    _local_only(request)
    items, section = pantry_list.low_items(await _pantry_rows("Products"),
                                           await _pantry_rows("Inventory"), body.said)
    if not items:
        return _text("Nothing%s is running low." % ((" in " + section) if section else ""))

    def change(lst):
        done = pantry_list.add_items(lst, items)
        return pantry_list.added_text(lst, done), True
    return _text(await _change_list(body.said, change))


@app.post("/api/pantry/list/add-deal", response_class=Response)
async def pantry_list_add_deal(body: ListSaid, request: Request) -> Response:
    """"add the c-town chicken deal": the cheapest live deal that matches."""
    _local_only(request)
    deal, others, stores = pantry_list.best_deal(await _live_deals(), datetime.now().date().isoformat(), body.said)
    if deal is None:
        return _text(pantry_list.no_deal_text(body.said, stores))

    def change(lst):
        done = pantry_list.add_items(lst, [pantry_list.deal_item(deal)])
        return pantry_list.deal_added_text(lst, done, deal, others), True
    return _text(await _change_list(body.said, change))


@app.post("/api/pantry/list/email", response_class=Response)
async def pantry_list_email(body: ListSaid, request: Request) -> Response:
    """Emails a list, from the pantry sheet's own Gmail (Apps Script's
    send_invite_email), to people with access to the pantry: "me" (its
    owner), anyone by the name on their address, or "everyone"."""
    _local_only(request)
    cfg = rescan.load_config()
    workspaces = await _pantry_rows("Workspaces")
    people = pantry_list.pantry_people(await _pantry_rows("Permissions"), workspaces,
                                       cfg.get("workspace_id") or "", cfg.get("list_contacts") or {})
    pantry = next((str(w.get("display_name") or "") for w in workspaces if w.get("display_name")), "")
    if not people:
        return _text("I can't email the list: nobody has access to this pantry's sheet yet.")
    who = pantry_list.recipients(body.said, people)
    if not who:
        return _text("Who should get it? I can email %s." % pantry_list.people_text(people, pantry))
    lists, ws, default = await _lists()
    lst, problem = pantry_list.choose(lists, body.said, default, create=False, workspace_id=ws)
    if problem:
        return _text(problem)
    left = [i for i in lst["items"] if not i.get("checked")]
    if not left:
        return _text("Nothing to send: %s has nothing left to get." % lst["name"])
    await _sheet_post({"action": "send_invite_email",
                       "to": ",".join(r["email"] for r in who),
                       "subject": "Grocery list: %s" % lst["name"],
                       "plainText": pantry_list.list_text(lst) + "\n\nSent by P³ from Pantry Portal.",
                       "htmlBody": pantry_list.list_html(lst)})
    return _text("Emailed %s (%d to get) to %s." % (lst["name"], len(left),
                                                   pantry_list._names([r["label"] for r in who])))


# ── Cooking from the pantry, for P³ ───────────────────────────────────
# The same meal rules as Power Tracker and Pantry Portal (meals.py, made
# from their JS): built-in and saved recipes ranked by what's in the
# pantry, the cheapest live deal for what's missing, the foods people
# don't eat (from Power Tracker), and recipes read from a photo, a text or
# a dish's name (Gemini first, Groq as backup). Only byerway itself may
# use these, like the list endpoints.
class FoodItems(BaseModel):
    items: list = []
    list: str = ""


class FoodRead(BaseModel):
    image_b64: str = ""
    mime: str = "image/jpeg"
    text: str = ""
    dish: str = ""


class FoodSave(BaseModel):
    recipe: dict = {}
    source: str = "P³"
    added_by: str = ""


log = logging.getLogger(__name__)
FOOD_RULES_KEEP_S = 600
FOOD_IMAGE_MOST = 8 * 1024 * 1024
_food_rules_cache: dict = {"at": 0.0, "avoid": []}


async def _food_rules() -> list[str]:
    """Foods people don't eat, from each Power Tracker Hub that gets reminders
    here (its Settings: dietLevel and avoid). Everyone's together: an idea
    for the house leaves out what anyone avoids. Kept 10 minutes."""
    import httpx
    if time.time() - _food_rules_cache["at"] < FOOD_RULES_KEEP_S:
        return _food_rules_cache["avoid"]
    avoid: list[str] = []
    hubs = sorted({s["hub_url"] for s in push._subs("power") if s.get("hub_url")})
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
        for hub in hubs:
            try:
                avoid += meals.avoid_list(push._settings(push._rows(await push._read(c, hub, "Settings"))))
            except Exception as e:  # one Hub being down shouldn't stop the ideas
                log.warning("food: reading a Hub's food rules failed: %r", e)
    _food_rules_cache.update(at=time.time(), avoid=list(dict.fromkeys(avoid)))
    return _food_rules_cache["avoid"]


async def _food_data() -> tuple[list, list, list, list]:
    """(food in stock, live priced food deals, saved recipes, food rules)."""
    products, inventory, deal_rows = await asyncio.gather(
        _pantry_rows("Products"), _pantry_rows("Inventory"), _live_deals())
    try:
        recipe_rows = await _pantry_rows(meals.RECIPES_TAB)
    except Exception:  # no Recipes tab yet (the pantry script update adds it)
        recipe_rows = []
    stock = food.stock(products, inventory)
    deals = []
    for d in food.live_food_deals(deal_rows, datetime.now().date().isoformat()):
        it = food._deal(d)
        if it["price"]:
            deals.append(it)
    return stock, deals, meals.saved_recipes(recipe_rows), await _food_rules()


def _food_deal(d: dict) -> dict:
    return {k: d[k] for k in ("store", "name", "price", "per", "size") if d.get(k)}


def _food_meal(r: dict, avoid: list[str]) -> dict:
    """A ranked recipe, as P³ reads it."""
    fit = meals.recipe_fit(r, avoid)
    return {
        "id": r["id"], "name": r["name"], "minutes": r.get("minutes"), "protein": r.get("protein"),
        "calories": r.get("calories"), "servings": r.get("servings"), "saved": bool(r.get("saved")),
        "ready": r["ready"], "have": r["have_essential"], "need": r["need_essential"],
        "parts": [{"label": p["label"], "amount": p.get("amount") or "", "essential": bool(p.get("essential")),
                   "have": [h["name"] for h in p["have"][:2]],
                   "deal": _food_deal(p["deal"]) if p["deal"] else None,
                   "deals": [_food_deal(d) for d in p.get("deals") or []],
                   "leave_out": p["label"] in fit["leave_out"]}
                  for p in r["parts"]],
        "steps": list(r.get("steps") or []),
    }


@app.get("/api/food/ideas")
async def food_ideas(request: Request, n: int = Query(3, ge=1, le=10)) -> dict:
    """What to cook: built-in and saved recipes, ranked by the pantry, that
    follow everyone's food rules. The same list Power Tracker and Pantry
    Portal show."""
    _local_only(request)
    stock, deals, saved, avoid = await _food_data()
    ranked = meals.rank_recipes(meals.allowed_recipes(meals.RECIPES + saved, avoid), stock, deals)
    return {"ideas": [_food_meal(r, avoid) for r in ranked[:n]], "count": len(ranked),
            "rules": meals.avoid_labels(avoid), "in_stock": len(stock), "saved": len(saved)}


@app.post("/api/food/read")
async def food_read(body: FoodRead, request: Request) -> dict:
    """A recipe from a photo (image_b64), a pasted text, or a dish's name,
    and what you have and need for it."""
    import base64
    _local_only(request)
    image = None
    if body.image_b64:
        try:
            image = base64.b64decode(body.image_b64, validate=False)
        except ValueError:
            raise HTTPException(400, "That picture couldn't be read.")
        if len(image) > FOOD_IMAGE_MOST:
            raise HTTPException(413, "That picture is too big (8 MB at most).")
        prompt = meals.read_prompt()
    elif body.text.strip():
        prompt = meals.read_prompt() + "\n\nThe recipe:\n" + body.text.strip()[:12000]
    elif body.dish.strip():
        prompt = meals.dish_prompt(body.dish.strip())
    else:
        raise HTTPException(400, "Send a picture, a recipe's text, or a dish's name.")
    mime = body.mime if re.fullmatch(r"image/(?:jpeg|png|webp|gif|heic|heif)", body.mime or "") else "image/jpeg"
    try:
        raw, model = await ai.ask_json(prompt, image, mime)
    except ai.AIError as e:
        raise HTTPException(502, "Couldn't read the recipe: %s" % e)
    recipe = meals.clean_recipe(raw)
    if not recipe:
        return {"recipe": None, "model": model}
    stock, deals, _saved, avoid = await _food_data()
    ranked = meals.rank_recipes([dict(recipe, id="read")], stock, deals)[0]
    fit = meals.recipe_fit(recipe, avoid)
    return {"recipe": recipe, "model": model, "plan": _food_meal(ranked, avoid),
            "conflicts": meals.avoid_labels(fit["conflicts"])}


@app.post("/api/food/save", response_class=Response)
async def food_save(body: FoodSave, request: Request) -> Response:
    """Saves a recipe (as /read gives it) to the pantry's Recipes tab, so it
    shows up in the ideas in every app."""
    _local_only(request)
    r = meals.saved_recipe(meals.recipe_row(body.recipe, rid="check")) if body.recipe.get("name") else None
    if not r:
        return _text("There's no recipe to save.")
    recipe = {"name": r["name"], "servings": r["servings"], "minutes": r["minutes"],
              "ingredients": r["ingredients"], "steps": r["steps"]}
    row = meals.recipe_row(recipe, rescan.load_config().get("workspace_id") or "", body.source[:20] or "P³",
                           body.added_by[:40])
    got = await _sheet_post({"action": "upsert_recipe", "recipe": row})
    if not (isinstance(got, dict) and got.get("recipe_id")):
        return _text("Your pantry script needs its update before recipes can be saved (paste the new one).")
    return _text("Saved “%s” to your recipes. It'll show up in meal ideas in P³, Pantry Portal and Power Tracker." % r["name"])


@app.post("/api/food/add", response_class=Response)
async def food_add(body: FoodItems, request: Request) -> Response:
    """Puts list items ({name, qty, notes, store, price}) on a grocery list:
    the one named, or the usual one."""
    _local_only(request)
    items = []
    for it in body.items[:food.MOST_ITEMS]:
        if not isinstance(it, dict) or not str(it.get("name") or "").strip():
            continue
        clean = {"name": str(it["name"]).strip()[:80], "qty": max(1, min(99, pantry_list._int(it.get("qty")) or 1))}
        for f in ("notes", "store", "price"):
            if str(it.get(f) or "").strip():
                clean[f] = str(it[f]).strip()[:60]
        items.append(clean)
    if not items:
        return _text("Nothing to add.")
    name = re.sub(r"\s+list$", "", body.list.strip()[:60], flags=re.I)
    said = "add to the %s list" % name if name else "add to the list"

    def change(lst):
        done = pantry_list.add_items(lst, items)
        return pantry_list.added_text(lst, done), True
    return _text(await _change_list(said, change))


# ── Keys: does each one work right now? (P³'s "Test my keys" button) ──
@app.get("/api/keys")
async def keys_list(request: Request) -> dict:
    """The keys this server uses: names and whether each is set, never the keys."""
    _local_only(request)
    return {"keys": await keys.listing()}


@app.get("/api/keys/test")
async def keys_test(request: Request, id: str = Query("", max_length=20)) -> dict:
    """Test one key (?id=gemini|ocr|groq) or all of them. Byerway only."""
    _local_only(request)
    try:
        return {"results": await keys.run(id or None)}
    except KeyError:
        raise HTTPException(400, "No such key. Try gemini, ocr or groq.")


@app.get("/api/img/{key}")
def get_image(key: str) -> Response:
    entry = _img_store.get(key)
    if not entry:
        raise HTTPException(404, "Image not found or server was restarted — reload the circular")
    data, mime = entry
    return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=604800"})



@app.get("/api/geocode")
async def geocode_location(
    location: str = Query(..., description="Zip code, address, or place name"),
) -> dict:
    coords = await locator.geocode(location)
    if not coords:
        raise HTTPException(404, f"Could not geocode '{location}'")
    lat, lon = coords
    return {"lat": lat, "lon": lon}


@app.get("/api/stores", response_model=list[Store])
async def list_stores(
    location: str = Query(..., description="Zip code, address, or place name"),
    radius_m: int = Query(4800, ge=200, le=20000, description="Search radius in meters (default ≈ 3 mi)"),
) -> list[Store]:
    coords = await locator.geocode(location)
    if not coords:
        raise HTTPException(404, f"Could not geocode '{location}'")
    lat, lon = coords
    stores = await locator.find_stores_near(lat, lon, radius_m)
    for s in stores:
        adapter = adapter_registry.find_for(s)
        if adapter:
            s.adapter = adapter.name
    return stores


@app.get("/api/circulars/{store_id}", response_model=Circular)
async def get_circular(
    store_id: str,
    location: str = Query(..., description="Zip code or address; used to derive postal_code if not given"),
    postal_code: Optional[str] = Query(None, description="5-digit zip; inferred from `location` if omitted"),
    name: Optional[str] = Query(None, description="Store name from /api/stores; skips slow re-lookup when provided"),
    brand: Optional[str] = Query(None, description="Store brand from /api/stores"),
    lat: Optional[float] = Query(None),
    lon: Optional[float] = Query(None),
    ref: Optional[str] = Query(None, description="Adapter-specific store code (e.g. Red Pepper store ID)"),
    refresh: bool = Query(False, description="Re-read the circular instead of serving cached results (throttled)"),
) -> Circular:
    fresh = _maybe_clear_result_caches(refresh)
    if name and lat is not None and lon is not None:
        store = Store(id=store_id, name=name, brand=brand, lat=lat, lon=lon, ref=ref)
    else:
        coords = await locator.geocode(location)
        if not coords:
            raise HTTPException(404, f"Could not geocode '{location}'")
        clat, clon = coords
        stores = await locator.find_stores_near(clat, clon, radius_m=20000)
        match = next((s for s in stores if s.id == store_id), None)
        if not match:
            raise HTTPException(404, f"Store '{store_id}' not found near '{location}'")
        store = match

    zip_code = postal_code or _extract_zip(location) or (store.address and _extract_zip(store.address)) or ""

    adapter = adapter_registry.find_for(store)
    items = await _fetch_items_cached(adapter, store, zip_code, fresh=fresh) if adapter else []
    return Circular(
        store_id=store.id,
        store_name=store.name,
        fetched_at=datetime.now(timezone.utc).isoformat(),
        items=items,
    )


@app.get("/api/circulars", response_model=list[Circular], summary="Fetch all circulars near a location")
async def get_all_circulars(
    location: str = Query(..., description="Zip code, address, or place name"),
    radius_m: int = Query(4800, ge=200, le=20000),
    postal_code: Optional[str] = Query(None),
    refresh: bool = Query(False, description="Re-read every circular instead of serving cached results (throttled)"),
) -> list[Circular]:
    """
    Convenience endpoint for Pantry Portal and other integrations.
    Returns circulars for every store with a supported adapter near the given location.
    Stores without a parser return an empty items list (still included in response).
    """
    fresh = _maybe_clear_result_caches(refresh)
    coords = await locator.geocode(location)
    if not coords:
        raise HTTPException(404, f"Could not geocode '{location}'")
    lat, lon = coords
    stores = await locator.find_stores_near(lat, lon, radius_m)
    zip_code = postal_code or _extract_zip(location) or ""

    now = datetime.now(timezone.utc).isoformat()
    results: list[Circular] = []
    seen_adapters: set[str] = set()

    # The hand-added stores (extra_stores.py) are the ones the family shops
    # at, so they speak for their chain; then the nearest of every other chain.
    for store in sorted(stores, key=lambda s: (not s.id.startswith("manual:"), s.distance_m or 0)):
        adapter = adapter_registry.find_for(store)
        if not adapter:
            continue
        # Deduplicate so each chain's flyer is fetched once per ZIP
        cache_key = f"{_source_key(adapter, store)}:{zip_code}"
        if cache_key in seen_adapters:
            continue
        seen_adapters.add(cache_key)
        items = await _fetch_items_cached(adapter, store, zip_code, fresh=fresh)
        if items:
            results.append(Circular(
                store_id=store.id,
                store_name=store.name,
                fetched_at=now,
                items=items,
            ))

    return results


@app.post("/api/emails/detect-imap")
def detect_imap_settings(body: dict) -> dict:
    """Return the auto-detected IMAP host/port for a given email address."""
    addr = body.get("email_address", "")
    host, port = email_imap.detect_imap(addr)
    return {"host": host, "port": port}


@app.post("/api/emails/parse-imap")
def parse_imap_emails(req: ImapParseRequest) -> dict:
    """
    Connect directly to an IMAP server (NetZero, Gmail, Yahoo, etc.),
    find emails from each configured sender, and return parsed deals.
    Credentials never leave the local machine.
    """
    host = req.host or email_imap.detect_imap(req.email_address)[0]
    sources = [s.model_dump() for s in req.sources]
    try:
        results = email_imap.fetch_and_parse(
            host=host,
            port=req.port,
            username=req.email_address,
            password=req.password,
            sources=sources,
            days_back=req.days_back,
        )
        return {"ok": True, "results": results}
    except imaplib.IMAP4.error as exc:
        raise HTTPException(status_code=401, detail=f"Login failed — check your email and password: {exc}")
    except ConnectionRefusedError:
        raise HTTPException(status_code=502, detail=f"Could not reach IMAP server at {host}:{req.port}")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------- grocery lists ----------

class ListIn(BaseModel):
    name: str
    id: Optional[str] = None          # client may supply its own ID for sync


class ListItemIn(BaseModel):
    model_config = {"extra": "allow"} # accept qty, boughtQty, product_id, etc.
    store_id: Optional[str] = None
    store_name: Optional[str] = None
    name: str
    price: Optional[str] = None
    unit: Optional[str] = None
    category: Optional[str] = None
    image_url: Optional[str] = None


@app.get("/api/lists")
def get_all_lists() -> list:
    return grocery_list.get_lists()


@app.get("/api/lists/full")
def get_all_lists_full() -> list:
    """All lists with their items — used for full sync between apps."""
    return grocery_list.get_lists_full()


@app.post("/api/lists")
def create_list(body: ListIn) -> dict:
    return grocery_list.create_list(body.name.strip() or "My List", list_id=body.id)


@app.patch("/api/lists/{list_id}")
def rename_list(list_id: str, body: ListIn) -> dict:
    result = grocery_list.rename_list(list_id, body.name.strip() or "My List")
    if not result:
        raise HTTPException(404, "List not found")
    return result


@app.delete("/api/lists/{list_id}")
def delete_list(list_id: str) -> dict:
    if not grocery_list.delete_list(list_id):
        raise HTTPException(404, "List not found")
    return {"ok": True}


@app.get("/api/lists/{list_id}/items")
def get_list_items(list_id: str) -> list:
    items = grocery_list.get_items(list_id)
    if items is None:
        raise HTTPException(404, "List not found")
    return items


@app.post("/api/lists/{list_id}/items")
def add_list_item(list_id: str, item: ListItemIn) -> dict:
    result = grocery_list.add_item(list_id, item.model_dump())
    if not result:
        raise HTTPException(404, "List not found")
    return result


@app.patch("/api/lists/{list_id}/items/{item_id}")
def toggle_list_item(list_id: str, item_id: str, body: dict) -> dict:
    updated = grocery_list.toggle_item(list_id, item_id, bool(body.get("checked")))
    if not updated:
        raise HTTPException(404, "Item not found")
    return updated


@app.delete("/api/lists/{list_id}/items/{item_id}")
def delete_list_item(list_id: str, item_id: str) -> dict:
    if not grocery_list.remove_item(list_id, item_id):
        raise HTTPException(404, "Item not found")
    return {"ok": True}


@app.put("/api/lists/{list_id}/items")
def replace_list_items(list_id: str, items: list) -> list:
    """Bulk-replace all items in a list — used for full sync from Pantry Portal."""
    result = grocery_list.replace_items(list_id, items)
    if result is None:
        raise HTTPException(404, "List not found")
    return result


@app.delete("/api/lists/{list_id}/items")
def clear_list(list_id: str) -> dict:
    grocery_list.clear_items(list_id)
    return {"ok": True}


# ---------- settings ----------

_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


@app.get("/api/settings")
def get_settings() -> dict:
    key = os.environ.get("GEMINI_API_KEY", "")
    return {"gemini_key_set": bool(key), "gemini_key_hint": (key[:8] + "..." + key[-4:]) if len(key) > 12 else ""}


@app.post("/api/settings")
def save_settings(body: dict) -> dict:
    new_key = (body.get("gemini_key") or "").strip()
    if not new_key:
        raise HTTPException(400, "gemini_key is required")
    lines = _ENV_FILE.read_text(encoding="utf-8").splitlines() if _ENV_FILE.exists() else []
    new_lines = [l for l in lines if not l.startswith("GEMINI_API_KEY=")]
    new_lines.append(f"GEMINI_API_KEY={new_key}")
    _ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.environ["GEMINI_API_KEY"] = new_key
    return {"ok": True}



def _source_key(adapter, store) -> str:
    """Identity of a circular source. Most adapters serve one chain, but the
    Flipp adapter serves many brands (C-Town, Aldi, Bravo, …) and fetches the
    flyer for the store's own brand — so key it per brand, or every Flipp store
    after the first is skipped and shares the first one's cached deals."""
    if adapter.name == "ideal":
        # Each Ideal store has its own ad.
        return "ideal-" + (store.ref or re.sub(r"[^a-z0-9]", "", (store.address or store.name or "").lower())[:40])
    if adapter.name == "keyfood":
        # Each Key Food sets its own sale.
        from .adapters.keyfood import store_number
        return f"keyfood-{store_number(store) or 'unknown'}"
    if adapter.name != "flipp":
        return adapter.name
    # One key per chain, so "Fine Fare" and "Fine Fare Supermarkets", or
    # "C-Town" and "CTown Super Market & Deli", share one flyer.
    from .adapters.flipp import FLIPP_BRANDS
    label = " ".join(filter(None, [store.brand, store.name])).lower()
    m = FLIPP_BRANDS.search(label)
    brand = re.sub(r"[^a-z0-9]", "", m.group(0)) if m else (store.brand or store.name or "").lower().strip()
    return f"flipp-{brand}"


async def _fetch_items_cached(adapter, store, zip_code, fresh=False):
    """Cache wrapper around _fetch_items. Falls back to stale data on failure.

    fresh=True skips the cache read (a forced refresh) but still writes the
    new result back and still falls back to stale data if the fetch fails.
    """
    key = _source_key(adapter, store)
    if not fresh:
        hit = cache.get(key, zip_code)
        if hit is not None:
            return hit
    try:
        items = await _fetch_items(adapter, store, zip_code)
    except Exception:
        return cache.stale(key, zip_code) or []
    # Only cache results that carry prices. When vision is unavailable (no key,
    # Gemini quota used up) ShopRite comes back as names only — serve the last
    # priced copy instead of caching the priceless one over it for 24h.
    if any(getattr(i, "price", None) for i in items):
        cache.put(key, zip_code, items)
        return items
    return cache.stale(key, zip_code) or items


# Rescan doorbell (see rescan.py). Exposed publicly through a Tailscale Funnel
# path so iPads without Tailscale can trigger it; every call needs the key
# from data/rescan.json, passed as ?key= or an X-Rescan-Key header.
def _require_rescan_key(key: Optional[str], header_key: Optional[str]) -> None:
    if not rescan.key_ok(key or header_key):
        raise HTTPException(403, "Invalid or missing rescan key")


async def _rescan_fetch_all(saved: list[dict], z: str) -> list[Circular]:
    """The circular of every saved store (rescan.saved_stores), each named as
    it's saved so the rescan writes it back to that row. No map search."""
    fresh = _maybe_clear_result_caches(True)
    now = datetime.now(timezone.utc).isoformat()
    results: list[Circular] = []
    same_source: dict[str, list[CircularItem]] = {}
    for row in saved:
        store = await locator.saved_store(row["store_name"], row.get("address"), z)
        adapter = adapter_registry.find_for(store) if store else None
        if not adapter:
            continue
        # Two saved stores reading the same flyer (three Food Towns) read it once.
        source = f"{_source_key(adapter, store)}|{_extract_zip(store.address or '') or z}"
        if source not in same_source:
            same_source[source] = await _fetch_items_cached(adapter, store, z, fresh=fresh)
        items = same_source[source]
        if items:
            results.append(Circular(store_id=store.id, store_name=row["store_name"], fetched_at=now, items=items))
    return results


@app.on_event("startup")
async def _start_rescan_schedule() -> None:
    import asyncio
    # When a scheduled rescan fails, Pantry phones get a lock-screen alert.
    rescan.set_on_finish(push.handle_rescan_result)
    asyncio.get_running_loop().create_task(rescan.schedule_loop(_rescan_fetch_all))


@app.post("/api/rescan", summary="Re-read every circular and write the deals to the pantry sheet")
async def start_rescan(
    key: Optional[str] = Query(None),
    zip: Optional[str] = Query(None, description="Defaults to the ZIP in rescan.json"),
    x_rescan_key: Optional[str] = Header(None),
) -> dict:
    _require_rescan_key(key, x_rescan_key)
    started = rescan.start(_rescan_fetch_all, zip)
    return {"ok": True, "started": started, **rescan.status()}


@app.get("/api/rescan/status", summary="Progress of the last rescan")
def rescan_status(key: Optional[str] = Query(None), x_rescan_key: Optional[str] = Header(None)) -> dict:
    _require_rescan_key(key, x_rescan_key)
    return {"ok": True, **rescan.status()}


# Lock-screen notifications (see push.py). Exposed publicly through the
# Tailscale Funnel path /push so phones without Tailscale can subscribe.
class PushSubscribe(BaseModel):
    app: str
    subscription: dict
    hub_url: Optional[str] = None
    label: str = ""


class PushEndpoint(BaseModel):
    endpoint: str


class PushPrefs(BaseModel):
    endpoint: str
    prefs: dict


class PushVersion(BaseModel):
    endpoint: str
    version: str = ""
    updates: bool = True


@app.on_event("startup")
async def _start_push_loop() -> None:
    import asyncio
    asyncio.get_running_loop().create_task(push.loop())


@app.get("/api/push/key", summary="Public key the apps subscribe with")
def push_key() -> dict:
    return {"ok": True, "publicKey": push.public_key()}


@app.post("/api/push/subscribe", summary="Register a phone for notifications")
def push_subscribe(body: PushSubscribe) -> dict:
    try:
        return push.subscribe(body.app, body.subscription, body.hub_url, body.label)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/push/unsubscribe", summary="Stop notifications for a phone")
def push_unsubscribe(body: PushEndpoint) -> dict:
    return push.unsubscribe(body.endpoint)


@app.post("/api/push/status", summary="Is this phone registered?")
def push_status(body: PushEndpoint) -> dict:
    return {"ok": True, "subscribed": push.is_subscribed(body.endpoint)}


@app.post("/api/push/prefs", summary="A Pantry Portal phone's alert switches, watchlist and expiry dates")
def push_prefs(body: PushPrefs) -> dict:
    try:
        return push.set_prefs(body.endpoint, body.prefs)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/push/version", summary="The app version a Pantry Portal phone runs")
def push_version(body: PushVersion) -> dict:
    try:
        return push.set_version(body.endpoint, body.version, body.updates)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/push/test", summary="Send a test notification to one phone")
def push_test(body: PushEndpoint) -> dict:
    if not push.is_subscribed(body.endpoint):
        raise HTTPException(404, "This phone isn't registered")
    return {"ok": push.test_send(body.endpoint)}


@app.get("/api/cache/health", summary="Per-adapter cache status")
def cache_health():
    return cache.health()


if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
