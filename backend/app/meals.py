"""The meal rules Power Tracker and Pantry Portal use, in Python for P³:
which recipes you can make from the pantry (built-in ones and the ones
saved in the pantry sheet's Recipes tab), what's missing and where it's
cheapest, which foods you don't eat, and cleaning up a recipe the AI read.

The recipes, word lists, food rules and AI prompt come from meals_core.json,
made from Power Tracker's JS by portal-hub/scripts/export-meals.mjs. The
code is a line-for-line port of portal-hub/src/features/meals/*.js and
food/diet.js; backend/meals_test.py runs the same meals_cases.json as
Power Tracker's tests, so the two can't drift apart."""
import json
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path

CORE = json.loads((Path(__file__).with_name("meals_core.json")).read_text(encoding="utf-8"))
RECIPES = CORE["recipes"]
W = CORE["words"]
PROMPTS = CORE["prompts"]
RECIPES_TAB = CORE["recipes_tab"]

BASIC, WATER, UNSAID, MEASURE = set(W["BASIC_WORDS"]), set(W["WATER_WORDS"]), set(W["NOT_SAID"]), set(W["MEASURES"])
PREPS, MADE, MEAT = set(W["PREP"]), set(W["MADE_WITH"]), set(W["MEATS"])
FRUIT_VEG = set(W["PRODUCE"])
LOOSE, LOOSER = set(W["LOOSE"]), set(W["LOOSER"])
_BRAND_RE = re.compile(r"\b(?:%s)'?s?\b" % "|".join(re.escape(b) for b in sorted(W["BRANDS"], key=len, reverse=True)))
_PACKED_RE = re.compile(r"\s(?:in|with|w|packed in|made with)\s")
# A name's choices: "Lemons or Limes", "Beets, Sliced Carrots or Mixed Vegetables".
_CHOICE_RE = re.compile(r",|\s(?:or|and)\s|/")


def _join_cuts(s: str) -> str:
    """"Bone-In" and "Skin-On" are one describing word each, so "Bone In
    Chicken Thighs" isn't read as something packed "in" chicken thighs."""
    return re.sub(r"\bskin on\b", "skinon", re.sub(r"\bbone in\b", "bonein", s))


def words(s) -> list[str]:
    return re.findall(r"[a-z0-9]+", str("" if s is None else s).lower().replace("&", " and "))


def stem(w: str) -> str:
    """berries -> berry, tomatoes -> tomato, peaches -> peach, eggs -> egg."""
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("oes", "ches", "shes", "sses", "xes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def _strip_amounts(s) -> str:
    s = re.sub(r"\([^)]*\)", " ", str("" if s is None else s).lower())
    return re.sub(r"\d+(?:[./]\d+)?", " ", s)


def key(ingredient) -> str:
    """"2 lb boneless skinless chicken thighs (about 6)" -> "chicken thigh"."""
    return " ".join(stem(w) for w in _join_cuts(" ".join(words(_strip_amounts(ingredient)))).split(" ")
                    if w and w not in PREPS)


def choices(ingredient) -> list[str]:
    """"butter or margarine" -> ["butter", "margarine"]; one choice otherwise."""
    keys = [k for k in (key(p) for p in re.split(r"\s+or\s+|/", str(ingredient or ""), flags=re.I)) if k]
    return keys or [key(ingredient)]


def is_basic(ingredient) -> bool:
    """Salt, pepper or water, however it's written."""
    ws = {w for w in words(_strip_amounts(ingredient)) if w not in UNSAID and w not in MEASURE}
    if not ws:
        return False
    if ws <= BASIC and ws & {"salt", "pepper"}:
        return True
    return ws <= WATER and bool(ws & {"water", "ice"})


def names_it(product_name, ingredient_key: str) -> bool:
    """True when a product is the ingredient (already a key()), not just made with it."""
    want = [w for w in str(ingredient_key or "").split(" ") if w]
    if not want:
        return False
    plain = _BRAND_RE.sub(" ", _join_cuts(" ".join(words(product_name))))
    core = _PACKED_RE.split(" " + plain + " ")[0].strip() or plain
    have = [stem(w) for w in words(core)]
    if not all(w in have for w in want):
        return False
    if any(w in MADE and w not in want for w in have):
        return False
    # Another fruit or vegetable in the same choice: something else, or two
    # circular items run together ("Hass Russet Potatoes Avocados").
    if any(w in FRUIT_VEG for w in want):
        options = [[stem(w) for w in _BRAND_RE.sub(" ", _join_cuts(" ".join(words(c)))).split(" ") if w]
                   for c in _CHOICE_RE.split(str("" if product_name is None else product_name).lower().replace("&", " and "))]
        choice = next((c for c in options if all(w in c for w in want)), have)
        if any(w in FRUIT_VEG and w not in want for w in choice):
            return False
    if any(w in MEAT for w in want):
        return True
    return not any(w in MEAT for w in have)


def is_the_food(product_name, keyword) -> bool:
    return names_it(product_name, key(keyword))


def _looser(k: str, drop: set) -> str:
    """A meat keeps its words: "ground turkey" isn't the deli turkey."""
    if any(w in MEAT for w in k.split(" ")):
        return k
    return " ".join(w for w in k.split(" ") if w not in drop)


def price_each(price):
    """"$2.99", "2/$5", "$1.99/lb", "99¢" -> the price of one, or None."""
    p = str("" if price is None else price).lower().strip()
    if not p or p in ("1", "0"):
        return None
    m = re.search(r"(\d+)\s*/\s*\$?\s*(\d+(?:\.\d+)?)", p)
    if m:
        return float(m.group(2)) / float(m.group(1))
    m = re.search(r"\$\s*(\d+(?:\.\d+)?)", p)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+)\s*¢", p)
    if m:
        return float(m.group(1)) / 100
    m = re.fullmatch(r"(\d+(?:\.\d+)?)", p)
    return float(m.group(1)) if m else None


def _qty(p: dict) -> float:
    v = p.get("quantity", p.get("qty", 0))
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


_FOOD = set(W["FOOD_SECTIONS"])


def is_pantry_food(category) -> bool:
    """Is this pantry section food? ("Produce" yes, "Cleaning" and "Other" no.)"""
    return str(category if category is not None else "").strip().lower() in _FOOD


def live_deals(deals: list[dict], today: str) -> list[dict]:
    """Deals still running today (or with no end date): until, validTo or valid_to."""
    out = []
    for d in deals or []:
        until = str(d.get("until") or d.get("validTo") or d.get("valid_to") or "")[:10]
        if not until or until >= today:
            out.append(d)
    return out


def _keys(ingredient: dict) -> list[str]:
    return [k for k in (key(x) for x in (ingredient.get("keywords") or [ingredient.get("label")])) if k]


def find_in_pantry(ingredient: dict, inventory: list[dict]) -> list[dict]:
    keys = _keys(ingredient)
    in_stock = [p for p in inventory or [] if _qty(p) > 0]
    hits = [p for p in in_stock if any(names_it(p.get("name"), k) for k in keys)]
    if not hits:
        loose = [lk for lk, k in ((_looser(k, LOOSER), k) for k in keys) if lk and lk != k]
        hits = [p for p in in_stock if any(names_it(p.get("name"), k) for k in loose)]
    return sorted(hits, key=lambda p: -_qty(p))


def lists_several(name) -> bool:
    """A circular line that lists several products: two commas, or a comma
    and "or" ("Small Whole Beets, Cut Beets, Sliced Carrots, Sliced Beets or
    Libby's Mixed Vegetables")."""
    n = str("" if name is None else name)
    return n.count(",") >= 2 or ("," in n and bool(re.search(r"\bor\b", n, re.I)))


def _store_of(d: dict) -> str:
    return str(d.get("store") or "").strip().lower()


def deal_hits(ingredient: dict, deals: list[dict]) -> list[dict]:
    """The priced deals that are the ingredient, cheapest first. A line
    listing several products counts only at a store with no deal on the
    item by itself: C-Town's canned "...Sliced Carrots or Libby's Mixed
    Vegetables" isn't its fresh carrots."""
    keys = _keys(ingredient)
    priced = [dict(d, each=price_each(d.get("price"))) for d in deals or []]
    priced = [d for d in priced if d["each"] is not None]
    hits = [d for d in priced if any(names_it(d.get("name"), k) for k in keys)]
    if not hits:
        loose = [lk for lk, k in ((_looser(k, LOOSE), k) for k in keys) if lk and lk != k]
        hits = [d for d in priced if any(names_it(d.get("name"), k) for k in loose)]
    alone = {_store_of(d) for d in hits if not lists_several(d.get("name"))}
    hits = [d for d in hits if not lists_several(d.get("name")) or _store_of(d) not in alone]
    hits.sort(key=lambda d: (d["each"], len(words(d.get("name")))))
    return hits


def cheapest_deal(ingredient: dict, deals: list[dict]):
    hits = deal_hits(ingredient, deals)
    return hits[0] if hits else None


def store_deals(ingredient: dict, deals: list[dict], most: int = 6) -> list[dict]:
    """The cheapest deal on the ingredient at each store, cheapest first, so
    P³ can compare one item across stores. The first is cheapest_deal()."""
    best: dict = {}
    for d in deal_hits(ingredient, deals):
        best.setdefault(str(d.get("store") or "").strip().lower(), d)
    return list(best.values())[:most]


def rank_recipes(recipes: list[dict], inventory: list[dict], deals: list[dict]) -> list[dict]:
    out = []
    for r in recipes:
        parts = []
        for i in r["ingredients"]:
            have = find_in_pantry(i, inventory)
            by_store = [] if have else store_deals(i, deals)
            parts.append(dict(i, have=have, deal=by_store[0] if by_store else None, deals=by_store))
        essentials = [p for p in parts if p.get("essential")]
        have_n = sum(1 for p in essentials if p["have"])
        out.append(dict(r, parts=parts, have_essential=have_n, need_essential=len(essentials),
                        ready=have_n == len(essentials),
                        missing=[p for p in parts if p.get("essential") and not p["have"]]))
    # Python's sort is stable like JS's: same order for ties.
    out.sort(key=lambda x: (-(x["have_essential"] / (x["need_essential"] or 1)),
                            -(1 if x.get("saved") else 0), -(x.get("protein") or 0)))
    return out


def missing_to_buy(ranked: dict, everything: bool = False) -> list[dict]:
    out = []
    for p in ranked["parts"]:
        if p["have"] or not (everything or p.get("essential")):
            continue
        it = {"name": p["label"], "qty": 1}
        if p.get("amount"):
            it["notes"] = p["amount"]
        if p.get("deal"):
            it["store"], it["price"] = p["deal"].get("store"), p["deal"].get("price")
        out.append(it)
    return out


# ── Foods you don't eat (Power Tracker's food/diet.js) ─────────────────────
AVOID = {k: {"label": r["label"], "words": re.compile(r["words"], re.I),
             "except": [re.compile(e, re.I) for e in r["except"]]} for k, r in CORE["avoid"].items()}
LEVELS = CORE["levels"]


def avoid_list(settings: dict) -> list[str]:
    """A Hub's Settings -> the rules to follow: the diet level plus your own ticks."""
    level = settings.get("dietLevel") if settings.get("dietLevel") in LEVELS else ""
    own = [k for k in (settings.get("avoid") or []) if k in AVOID] if isinstance(settings.get("avoid"), list) else []
    return list(dict.fromkeys(LEVELS[level] + own))


def conflicts(text, avoid: list[str]) -> list[str]:
    if not avoid or not text:
        return []
    out = []
    for k in avoid:
        r = AVOID.get(k)
        if not r:
            continue
        cleaned = str(text)
        for e in r["except"]:
            cleaned = e.sub(" ", cleaned)
        if r["words"].search(cleaned):
            out.append(k)
    return out


def recipe_fit(recipe: dict, avoid: list[str]) -> dict:
    parts = recipe.get("ingredients") or recipe.get("parts") or []

    def text_of(p):
        return " · ".join([p.get("label", "")] + list(p.get("keywords") or []))
    main = dict.fromkeys(conflicts(recipe.get("name"), avoid) +
                         [c for p in parts if p.get("essential") is not False for c in conflicts(text_of(p), avoid)])
    leave_out = [p["label"] for p in parts if p.get("essential") is False and conflicts(text_of(p), avoid)]
    return {"ok": not main, "conflicts": list(main), "leave_out": leave_out}


def allowed_recipes(recipes: list[dict], avoid: list[str]) -> list[dict]:
    return [r for r in recipes if recipe_fit(r, avoid)["ok"]] if avoid else list(recipes)


def avoid_labels(avoid: list[str]) -> list[str]:
    return [AVOID[k]["label"] for k in avoid if k in AVOID]


# ── Recipes read by the AI, and the pantry's Recipes tab (readRecipe.js) ───
def read_prompt() -> str:
    return PROMPTS["read"]


def dish_prompt(dish: str) -> str:
    return PROMPTS["dish_head"] + str(dish or "")[:120] + "\n" + PROMPTS["shape"]


def _num(v, lo: int, hi: int):
    digits = re.sub(r"[^0-9.]", "", str("" if v is None else v))
    try:
        n = float(digits) if digits else 0.0
    except ValueError:
        return None
    # JS Math.round: halves go up.
    n = int(n + 0.5) if n >= 0 else -int(-n + 0.5)
    return n if lo <= n <= hi else None


def _text(v, most: int) -> str:
    return re.sub(r"\s+", " ", str("" if v is None else v)).strip()[:most]


def _cap(s: str) -> str:
    return s[0].upper() + s[1:] if s else s


def clean_recipe(raw):
    """The AI's answer -> {name, servings, minutes, ingredients: [{label,
    amount, essential, keywords}], steps}, or None when there's nothing to cook."""
    if not isinstance(raw, dict):
        return None
    seen, ingredients = set(), []
    items = raw.get("ingredients") if isinstance(raw.get("ingredients"), list) else []
    for it in items[:40]:
        obj = it if isinstance(it, dict) else None
        item = _text(((obj.get("item") if obj.get("item") is not None else obj.get("name")) if obj is not None else it), 80)
        if not item or is_basic(item):
            continue
        kws = choices(item)
        if not kws[0] or kws[0] in seen:
            continue
        seen.add(kws[0])
        ingredients.append({"label": _cap(item), "amount": _text(obj.get("amount") if obj is not None else "", 40),
                            "essential": not (obj is not None and obj.get("staple") is True), "keywords": kws})
    if not ingredients:
        return None
    steps = [s for s in (_text(x, 300) for x in (raw.get("steps") if isinstance(raw.get("steps"), list) else [])) if s][:15]
    return {"name": _cap(_text(raw.get("name"), 80)) or "Your recipe", "servings": _num(raw.get("servings"), 1, 50),
            "minutes": _num(raw.get("minutes"), 1, 600), "ingredients": ingredients, "steps": steps}


def recipe_row(recipe: dict, workspace_id: str = "", source: str = "P³", added_by: str = "", rid: str = "") -> dict:
    return {
        "recipe_id": rid or "r%s%s" % (format(int(time.time() * 1000), "x"), format(random.randrange(10 ** 6), "x")),
        "workspace_id": str(workspace_id), "name": str(recipe.get("name") or ""),
        "servings": "" if recipe.get("servings") is None else recipe["servings"],
        "minutes": "" if recipe.get("minutes") is None else recipe["minutes"],
        "ingredients_json": json.dumps([{k: i.get(k) for k in ("label", "amount", "essential", "keywords")}
                                        for i in recipe.get("ingredients") or [] if isinstance(i, dict)],
                                       ensure_ascii=False, separators=(",", ":")),
        "steps_json": json.dumps(recipe.get("steps") or [], ensure_ascii=False, separators=(",", ":")),
        "source": str(source), "added_by": str(added_by),
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _parse(s, fallback):
    try:
        v = json.loads(s)
        return fallback if v is None else v
    except (TypeError, ValueError):
        return fallback


def saved_recipe(row: dict):
    if not row or not row.get("recipe_id") or not row.get("name"):
        return None
    raw = _parse(row.get("ingredients_json"), [])
    ingredients = []
    for i in raw if isinstance(raw, list) else []:
        if not isinstance(i, dict) or not i.get("label"):
            continue
        kws = i.get("keywords")
        ingredients.append({"label": str(i["label"]), "amount": str(i.get("amount") or ""),
                            "essential": i.get("essential") is not False,
                            "keywords": [str(k) for k in kws] if isinstance(kws, list) and kws else choices(i["label"])})
    if not ingredients:
        return None
    steps = _parse(row.get("steps_json"), [])
    return {"id": "saved_" + str(row["recipe_id"]), "recipeId": str(row["recipe_id"]), "name": str(row["name"]),
            "servings": _num(row.get("servings"), 1, 50), "minutes": _num(row.get("minutes"), 1, 600),
            "protein": None, "calories": None, "ingredients": ingredients,
            "steps": [str(s) for s in steps] if isinstance(steps, list) else [], "saved": True,
            "source": str(row.get("source") or ""), "addedBy": str(row.get("added_by") or "")}


def saved_recipes(rows: list[dict], workspace_id: str = "") -> list[dict]:
    """Recipes tab rows -> recipes, newest first, one per name."""
    out, names = [], set()
    for row in reversed(list(rows or [])):
        if workspace_id and row.get("workspace_id") and str(row["workspace_id"]) != str(workspace_id):
            continue
        r = saved_recipe(row)
        k = r and key(r["name"])
        if not r or k in names:
            continue
        names.add(k)
        out.append(r)
    return out
