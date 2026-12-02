"""Pure-data helpers that turn pantry sheet rows into readable lines.

Kept out of main.py so the tests don't drag in pdfplumber, fastapi and the
rest of the HTTP stack. The /api/pantry/* endpoints in main.py are thin
wrappers that read the rows from Google Sheets and hand them to these."""
import re
from collections import Counter
from datetime import date

from .categorizer import _RULES, categorize

# Names that say what a deal is before any food word in them does: a Gerber
# "apple banana pouch" is baby food, a Bounty "double roll" is paper towels.
NON_FOOD = [
    ("Baby", ["gerber", "pampers", "huggies", "luvs", "diaper", "diapers", "baby food", "infant formula", "similac", "enfamil"]),
    ("Household", ["paper towel", "paper towels", "bounty", "charmin", "toilet", "tissue", "tissues", "napkin", "napkins",
                   "wipes", "trash", "garbage", "drawstring", "foil", "plastic wrap", "detergent", "dish soap",
                   "dishwashing", "laundry", "bleach", "lysol", "clorox", "cleaner", "glad", "ziploc", "hefty",
                   "sponge", "swiffer", "fabric softener", "tide", "gain", "downy", "dawn", "palmolive", "cascade"]),
    ("Personal Care", ["deodorant", "deo", "antiperspirant", "shampoo", "conditioner", "toothpaste", "toothbrush",
                       "mouthwash", "body wash", "lotion", "razor", "razors", "old spice", "dove", "colgate", "crest",
                       "secret", "degree", "axe", "suave", "pantene", "head shoulders"]),
    # Drinks before pantry staples ("lemonade drink mix" is a drink), and
    # staples before fresh food ("avocado oil", "garlic couscous mix" and
    # "buffalo wings sauce" are pantry items, not produce or meat).
    # Bottled tea is a drink; tea bags and coffee are their own section.
    ("Beverages", ["iced tea", "sweet tea", "arizona", "snapple", "bottled tea", "ready to drink"]),
    ("Coffee & Tea", ["tea", "teas", "tea bags", "coffee", "k cup", "k cups", "kcup", "kcups", "espresso", "chai",
                      "decaf", "cappuccino", "latte", "matcha", "chamomile", "nescafe", "folgers", "maxwell house",
                      "dunkin", "starbucks", "tetley", "lipton", "bigelow", "twinings", "yogi"]),
    ("Beverages", ["juice", "nectar", "drink", "lemonade", "soda", "seltzer", "coconut water", "water",
                   "cider", "gatorade", "pepsi", "coke"]),
    ("Pantry", ["mac cheese", "macaroni", "salt", "pickles", "flour", "rice", "pasta", "spaghetti", "noodles",
                "oil", "sauce", "mix", "syrup", "couscous", "elbows", "millet", "agave", "pilaf", "taco",
                "crumbs", "cereal", "clusters", "cheerios", "granola", "fruit cocktail", "cream of coconut",
                "honey", "peanut butter", "seasoning", "powder", "spice", "vinegar", "oats", "oatmeal", "jelly",
                "jam", "ketchup", "mustard", "mayo", "mayonnaise", "broth", "soup", "beans", "lentils", "sugar"]),
    ("Snacks", ["peanuts", "nuts", "chips", "crackers", "cookies", "pretzels", "popcorn"]),
    ("Dairy & Eggs", ["butter", "milk", "cheese", "yogurt", "eggs"]),
    # Last, so "tea bags" stays a drink.
    ("Household", ["bag", "bags", "zipper", "storage", "cloths", "mop", "comet", "scrub"]),
]
# The sheet's categories that mean the same section as another.
SAME_AS = {"cleaning": "Household", "cleaners": "Household", "dish care": "Household",
           "laundry care": "Household", "paper goods": "Household"}
DEAL_CATEGORIES = list(dict.fromkeys([c for c, _ in _RULES] + [c for c, _ in NON_FOOD] + ["Other"]))
# Words people use for a section of a circular ("key food meat deals").
CATEGORY_WORDS = {
    "meat": "Meat", "meats": "Meat",
    "produce": "Produce", "fruit": "Produce", "fruits": "Produce",
    "vegetable": "Produce", "vegetables": "Produce", "veggies": "Produce",
    "dairy": "Dairy & Eggs", "eggs": "Dairy & Eggs",
    "seafood": "Seafood", "fish": "Seafood",
    "frozen": "Frozen", "bakery": "Bakery", "deli": "Deli",
    "drinks": "Beverages", "beverages": "Beverages", "beverage": "Beverages",
    "tea": "Coffee & Tea", "coffee": "Coffee & Tea",
    "snacks": "Snacks", "snack": "Snacks",
    "household": "Household", "cleaning": "Household",
    "toiletries": "Personal Care", "baby": "Baby",
}
# The sheet's own categories that are too broad to organise anything (most
# of what's kept is "Food"). Items filed under these are sorted by name.
BROAD = {"", "food", "other", "general", "groceries", "grocery"}


def _plain(name: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip() + " "


def name_category(name: str) -> str:
    """A section for a product from its name: brands and staples first, then
    the shared categorizer's word lists, matched as whole words (its own
    substring match files "butter" under meat for "butt", and "Hampton
    peanuts" under it for "ham")."""
    n = _plain(name)
    for cat, words in NON_FOOD:
        if any(f" {w} " in n for w in words):
            return cat
    for cat, words in _RULES:
        for w in words:
            if re.search(r" %s(?:s|es)? " % re.escape(_plain(w).strip()), n):
                return cat
    return "Other"


def pantry_category(product: dict) -> str:
    """The item's category from the sheet, tidied ("Beverages And
    Beverages" -> "Beverages"), or sorted by name when it's only "Food"."""
    raw = re.sub(r"\s+", " ", str(product.get("Category") or product.get("category") or "")).strip()
    m = re.fullmatch(r"(\w+) and \1\b.*", raw, re.I)        # "Beverages And Beverages Preparations"
    if m:
        raw = m.group(1)
    if raw.lower() in SAME_AS:
        return SAME_AS[raw.lower()]
    if raw.lower() in BROAD:
        guess = name_category(product.get("name"))
        if guess != "Other":
            return guess
        return raw.title() if raw else "Other"
    return raw


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def level(qty: float, minq: float) -> str:
    """Pantry Portal's one stock rule (src/lib/stockLevel.js), so P³ and the
    app agree. A restock level of 0, blank or negative means none was set
    (older imports wrote -1), and an item with none counts as low at 1.

      ok    above its restock level
      low   1 up to its restock level
      out   0, and it has a restock level
      none  0 with no restock level: a library item, not counted anywhere
    """
    par = minq if minq > 0 else 1
    if qty <= 0:
        return "out" if minq > 0 else "none"
    return "low" if qty <= par else "ok"


def _stock(products: list[dict], inventory: list[dict]) -> list[tuple]:
    """(name, category, on hand, restock level, level) for every product
    with an inventory row. Walking Inventory (not Products) is what the app
    does: there are hundreds of catalog entries with no stock row."""
    by_pid = {str(p.get("ProductID")): p for p in products}
    out = []
    for inv in inventory:
        p = by_pid.get(str(inv.get("ProductID")))
        if not p:
            continue
        qty, minq = _num(inv.get("Current Quantity")), _num(p.get("min_quantity"))
        out.append((str(p.get("name") or "Item").strip(), pantry_category(p), qty, minq, level(qty, minq)))
    return out


def _low(stock):
    return [s for s in stock if s[4] == "low"]


def _by_category(rows) -> list[tuple[str, list]]:
    """[(category, rows sorted by name)], the biggest group first."""
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(r[1], []).append(r)
    for items in groups.values():
        items.sort(key=lambda r: r[0].lower())
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0].lower()))


def low_text(products: list[dict], inventory: list[dict], limit: int = 40) -> str:
    """What's running low, the way Pantry Portal counts it on Home: items you
    still have, at or under their restock level. One line per category (the
    biggest first). Items that are out are counted at the end, not listed:
    most of them are catalog entries nobody keeps."""
    stock = _stock(products, inventory)
    low = _low(stock)
    out_n = sum(1 for s in stock if s[4] == "out")
    if not low:
        return "Nothing is running low right now." + (f" ({out_n} out of stock.)" if out_n else "")
    lines = [f"{len(low)} item{'s' if len(low) != 1 else ''} running low:"]
    shown = 0
    for cat, items in _by_category(low):
        room = limit - shown
        if room <= 0:
            break
        part = items[:room]
        shown += len(part)
        lines.append(f"{cat} ({len(items)}): "
                     + ", ".join(f"{n} ({q:g} left)" for n, _, q, *_ in part))
    if len(low) > shown:
        lines.append(f"... and {len(low) - shown} more")
    if out_n:
        lines.append(f"Also {out_n} out of stock.")
    return "\n".join(lines)


def categories_text(products: list[dict], inventory: list[dict], names: int = 6) -> str:
    """The pantry by category: what each holds and which are running low.
    Only categories with something in them get a line (the catalog has
    dozens of empty ones); categories with something low come first."""
    stock = _stock(products, inventory)
    kept = [s for s in stock if s[4] in ("ok", "low")]
    if not kept:
        return "The pantry has nothing in stock yet."
    low_all = _low(stock)
    lines = [f"Pantry by category: {len(kept)} items in stock, {len(low_all)} running low."]
    groups = _by_category(kept)
    groups.sort(key=lambda kv: (-len(_low(kv[1])), kv[0].lower()))
    for cat, rows in groups:
        low = _low(rows)
        held = f"{len(rows)} item{'s' if len(rows) != 1 else ''}"
        if low:
            listed = ", ".join(n for n, *_ in low[:names])
            more = f" +{len(low) - names} more" if len(low) > names else ""
            lines.append(f"{cat}: {held}, {len(low)} low: {listed}{more}")
        else:
            lines.append(f"{cat}: {held}, none low")
    out_n = sum(1 for s in stock if s[4] == "out")
    if out_n:
        lines.append(f"Also {out_n} out of stock.")
    return "\n".join(lines)


def _price_cents(price: str) -> int:
    """Parse "$2.99", "2/$5", "3 for $5" to cents per unit. Returns a very
    large number when a price can't be read, so bad entries sort last."""
    import re
    s = str(price or "").strip().lower()
    if not s:
        return 10 ** 9
    # "2/$5" or "3 for $5" — per unit price.
    m = re.search(r"(\d+)\s*(?:/|for)\s*\$?\s*(\d+(?:\.\d+)?)", s)
    if m:
        n, total = int(m.group(1)), float(m.group(2))
        return int(round(total * 100 / n)) if n else 10 ** 9
    m = re.search(r"\$?\s*(\d+(?:\.\d+)?)", s)
    return int(round(float(m.group(1)) * 100)) if m else 10 ** 9


def find_text(deals: list[dict], today: str, query: str, limit: int = 10) -> str:
    """Live deals sorted cheapest first. With `query`, only deals whose
    product_name shares a real word with it; without, the cheapest deals
    across every store. A short, readable summary for a phone or P³ bubble.

    The no-query path makes a tapped button useful: P³'s shortlist tap
    doesn't fill tool params (only the model rung does), so tapping
    "Find the best price on something" without typing a question still
    shows what's cheap this week instead of an error."""
    import re
    q_words = {w for w in re.findall(r"[a-z0-9]+", (query or "").lower())
               if len(w) >= 3}
    live = [d for d in deals
            if not str(d.get("valid_to") or "")[:10] or str(d.get("valid_to"))[:10] >= today]
    hits = []
    for d in live:
        name = str(d.get("product_name") or "").strip()
        if not name:
            continue
        if q_words:
            name_words = set(re.findall(r"[a-z0-9]+", name.lower()))
            if not q_words & name_words:
                continue
        cents = _price_cents(d.get("price"))
        hits.append((cents, name, str(d.get("store_name") or "").strip(),
                     str(d.get("price") or "").strip()))
    if not hits:
        if q_words:
            return (f"No live deals found for {query!r}. Try rescanning or a shorter word.")
        return "No live circular deals right now — try a rescan."
    hits.sort(key=lambda t: (t[0], t[1].lower()))
    best_c, best_name, best_store, best_price = hits[0]
    has_price = any(c < 10 ** 9 for c, *_ in hits)
    if q_words and has_price:
        lead = f"Best price for {query}: {best_price} at {best_store} ({best_name})"
    elif q_words:
        lead = f"{len(hits)} match{'es' if len(hits) != 1 else ''} for {query!r}:"
    else:
        lead = (f"Cheapest {min(len(hits), limit)} live deal"
                f"{'s' if min(len(hits), limit) != 1 else ''} "
                f"(say \"any deals on tuna?\" or similar to filter):")
    lines = [lead]
    for cents, name, store, price in hits[:limit]:
        lines.append(f"  {price:>8}  {store:<18}  {name}")
    if len(hits) > limit:
        lines.append(f"  ... and {len(hits) - limit} more")
    return "\n".join(lines)


def deals_text(deals: list[dict], today: str) -> str:
    """Live circular deals grouped by store, biggest first. A deal with no
    end date counts as live; one that ended before `today` (YYYY-MM-DD) is
    dropped."""
    live = [d for d in deals if not str(d.get("valid_to") or "")[:10]
            or str(d.get("valid_to"))[:10] >= today]
    by_store: dict[str, int] = {}
    for d in live:
        name = str(d.get("store_name") or "").strip()
        if name:
            by_store[name] = by_store.get(name, 0) + 1
    if not by_store:
        return "No live circular deals right now — try a rescan."
    ordered = sorted(by_store.items(), key=lambda kv: (-kv[1], kv[0]))
    total = sum(by_store.values())
    lines = [f"{total} deal{'s' if total != 1 else ''} live across {len(by_store)} store{'s' if len(by_store) != 1 else ''}:"]
    for name, n in ordered:
        lines.append(f"  {n:3d}  {name}")
    return "\n".join(lines)


# ── One store's deals ─────────────────────────────────────────────────
def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


# How people say a store's name when it isn't how the sheet spells it.
STORE_SAID = {"shopright": "shoprite", "keyfoods": "keyfood", "foodways": "foodway",
              "ctowns": "ctown", "seatown": "ctown"}


def _live(deals: list[dict], today: str) -> list[dict]:
    return [d for d in deals if str(d.get("product_name") or "").strip()
            and (not str(d.get("valid_to") or "")[:10] or str(d.get("valid_to"))[:10] >= today)]


def deal_category(d: dict) -> str:
    """A section from the product's name, or the circular's own section
    when the name says nothing. Name first: most stores' "section" was
    guessed at fetch time by the old substring matcher (salt under Other,
    mac & cheese under Dairy), so it's no better than a fresh guess."""
    by_name = name_category(str(d.get("product_name") or ""))
    if by_name != "Other":
        return by_name
    promo = str(d.get("promo") or "").strip().lower()
    for c in DEAL_CATEGORIES:
        if promo == c.lower():
            return c
    return "Other"


def stores_named(query: str, store_names) -> list[str]:
    """The stores a request names ("key food deals" -> ["Key Food"])."""
    q = _key(query)
    for said, means in STORE_SAID.items():
        q = q.replace(said, means)
    out = []
    for name in store_names:
        k = _key(str(name).split("(")[0])
        if k and k in q:
            out.append(name)
    return sorted(set(out))


def category_named(query: str) -> str:
    words = re.findall(r"[a-z]+", str(query or "").lower())
    for i, w in enumerate(words):
        if w == "personal" and words[i + 1:i + 2] == ["care"]:
            return "Personal Care"
        if w in CATEGORY_WORDS:
            return CATEGORY_WORDS[w]
    return ""


def _through(rows: list[dict]) -> str:
    ends = Counter(str(d.get("valid_to") or "")[:10] for d in rows if str(d.get("valid_to") or "")[:10])
    if not ends:
        return ""
    try:
        d = date.fromisoformat(ends.most_common(1)[0][0])
    except ValueError:
        return ""
    return f" through {d:%a %b} {d.day}"


def _deal_line(d: dict) -> str:
    price = str(d.get("price") or "").strip()
    unit = str(d.get("unit") or "").strip()
    return f"{str(d.get('product_name')).strip()} {price}{(' ' + unit) if unit and unit.lower() not in price.lower() else ''}".strip()


def store_text(deals: list[dict], today: str, query: str, per_category: int = 5, limit: int = 25) -> str:
    """One store's live deals, by section, cheapest first in each.

    "key food deals" lists Key Food's deals by section; "key food meat"
    lists just its meat deals. A section with no store ("meat deals")
    compares every store; with neither, it says what each store has."""
    live = _live(deals, today)
    if not live:
        return "No live circular deals right now — try a rescan."
    names = sorted({str(d.get("store_name") or "").strip() for d in live} - {""})
    stores = stores_named(query, names)
    cat = category_named(query)
    if not stores and not cat:
        return (deals_text(deals, today)
                + "\nSay a store for its deals, like \"Key Food deals\" or \"ShopRite meat\".")
    if not stores:
        rows = sorted((d for d in live if deal_category(d) == cat),
                      key=lambda d: (_price_cents(d.get("price")), str(d.get("product_name")).lower()))
        if not rows:
            return f"No {cat.lower()} deals live right now."
        lines = [f"{len(rows)} {cat.lower()} deal{'s' if len(rows) != 1 else ''} across the stores, cheapest first:"]
        lines += [f"  {_deal_line(d)} at {str(d.get('store_name')).strip()}" for d in rows[:limit]]
        if len(rows) > limit:
            lines.append(f"  ... and {len(rows) - limit} more")
        return "\n".join(lines)
    out = []
    for store in stores:
        mine = [d for d in live if str(d.get("store_name") or "").strip() == store]
        if cat:
            rows = sorted((d for d in mine if deal_category(d) == cat),
                          key=lambda d: (_price_cents(d.get("price")), str(d.get("product_name")).lower()))
            if not rows:
                out.append(f"{store} has no {cat.lower()} deals this week.")
                continue
            out.append(f"{store}: {len(rows)} {cat.lower()} deal{'s' if len(rows) != 1 else ''}{_through(mine)}:")
            out += [f"  {_deal_line(d)}" for d in rows[:limit]]
            if len(rows) > limit:
                out.append(f"  ... and {len(rows) - limit} more")
            continue
        groups: dict[str, list] = {}
        for d in mine:
            groups.setdefault(deal_category(d), []).append(d)
        out.append(f"{store}: {len(mine)} live deal{'s' if len(mine) != 1 else ''}{_through(mine)}, by section:")
        for c, rows in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            rows.sort(key=lambda d: (_price_cents(d.get("price")), str(d.get("product_name")).lower()))
            shown = "; ".join(_deal_line(d) for d in rows[:per_category])
            more = f"; +{len(rows) - per_category} more" if len(rows) > per_category else ""
            out.append(f"{c} ({len(rows)}): {shown}{more}")
    return "\n".join(out)


# ── The weekly update ─────────────────────────────────────────────────
def week_summary(products: list[dict], inventory: list[dict], deals: list[dict], today: str,
                 body_max: int = 230) -> dict:
    """This week's circulars and the pantry, as {title, body, text}:
    a lock-screen-sized body and the full text for P³."""
    live = _live(deals, today)
    counts = Counter(str(d.get("store_name") or "").strip() for d in live)
    counts.pop("", None)
    stores = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    total = sum(counts.values())
    low = _low(_stock(products, inventory))
    groups = _by_category(low)

    title = f"This week's circulars: {total:,} deal{'s' if total != 1 else ''}" if total else "This week's circulars"
    deal_part = (", ".join(f"{s} {n}" for s, n in stores) + ".") if stores else "No live deals: try a rescan."
    body = deal_part
    if not low:
        body += " Nothing in the pantry is low."
    else:
        # "14 low: Dairy & Eggs (Eggs, Milk +1); Pantry (Rice, Oats +3); +2 more."
        parts = [f"{c} ({', '.join(n for n, *_ in items[:2])}{' +' + str(len(items) - 2) if len(items) > 2 else ''})"
                 for c, items in groups]
        piece, used = f" {len(low)} low:", 0
        for i, part in enumerate(parts):
            room_for_more = 0 if i == len(parts) - 1 else len("; +99 more.")
            if len(body) + len(piece) + 2 + len(part) + room_for_more > body_max:
                break
            piece += (" " if i == 0 else "; ") + part
            used += 1
        if used < len(parts):
            piece += f"; +{len(parts) - used} more" if used else f" in {len(parts)} categories"
        body += piece + "."

    text = "\n".join([
        deals_text(deals, today),
        "",
        categories_text(products, inventory) if low else "Nothing in the pantry is low.",
        "",
        "Say a store for its deals, like \"Key Food deals\".",
    ])
    return {"title": title, "body": body, "text": text}
