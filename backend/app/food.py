"""The pantry and circular rows P³'s cooking help starts from: the food
that's in stock, and the live food deals. The matching itself (is this
product the ingredient, which recipes can you make, what's cheapest) is in
meals.py, shared with Power Tracker and Pantry Portal."""
import re

from . import meals
from . import pantry_view as pv

# Pantry sections that are food: the shared list in foodWords.js (Power
# Tracker exports it into meals_core.json), so all three apps agree.
FOOD_SECTIONS = set(meals.W["FOOD_SECTIONS"])
# Deal sections that aren't food (circulars are mostly food, and a deal's
# section is a guess from its name, so deals use a block-list instead).
NOT_FOOD = {"household", "personal care", "baby", "beauty", "health", "health & beauty", "pet", "pets",
            "cleaning", "paper goods", "laundry", "pharmacy", "office", "other non-food"}

# How many items one add carries, at most.
MOST_ITEMS = 40


def is_food(category: str) -> bool:
    """For deals: anything not known to be something else."""
    return str(category or "").strip().lower() not in NOT_FOOD


def is_pantry_food(category: str) -> bool:
    return meals.is_pantry_food(category)


def stock(products: list[dict], inventory: list[dict]) -> list[dict]:
    """The food that's in stock: [{name, category, qty, level}], the most
    on hand first. Low items count: there's some."""
    out = []
    for name, cat, qty, _minq, lvl in pv._stock(products, inventory):
        if qty > 0 and is_pantry_food(cat):
            out.append({"name": name, "category": cat, "qty": qty, "level": lvl})
    out.sort(key=lambda r: (-r["qty"], r["name"].lower()))
    return out


def _price_known(price: str) -> bool:
    # ShopRite's circular has its prices in pictures; a lone "1" is what's
    # left when one couldn't be read, so it isn't a price to compare. Nor is
    # any other bare number with no cents ("2" short ribs, "44" corned beef,
    # "1.8" stew beef): every store writes real prices "2.99", "$3" or "2/$5".
    p = str(price or "").strip()
    if re.fullmatch(r"\d+(?:\.\d)?", p):
        return False
    return bool(p) and p not in ("1", "0") and pv._price_cents(p) < 10 ** 9


_SIZE_RE = re.compile(r"(?i)\b(?:lbs?|oz|fl|pack|pk|pkg|ct|count|bag|cont|carton|gal|qt|pt|ml)\b")


def _deal(d: dict) -> dict:
    price = str(d.get("price") or "").strip()
    unit = str(d.get("unit") or "").strip()
    # "lb", "/lb" or ShopRite's "per lb"
    per = unit if re.fullmatch(r"(?:/\s*|per\s+)?(?:lb|lbs|ea|each|oz|pk|pack|bag|dozen|doz)\.?", unit.lower()) else ""
    out = {"name": str(d.get("product_name") or "").strip(), "store": str(d.get("store_name") or "").strip(),
           "price": price if _price_known(price) else ""}
    if per and out["price"]:
        out["per"] = re.sub(r"(?i)^(?:/\s*|per\s+)|\.$", "", per)
    elif out["price"] and re.search(r"\d", unit) and _SIZE_RE.search(unit):
        # What the price buys ("5-lb. bag" -> "5-lb bag"): a bag isn't one of
        # something, so P³ won't rank it against a price each.
        out["size"] = re.sub(r"\.(?=\s|$)", "", unit)
    until = str(d.get("valid_to") or "")[:10]
    if until:
        out["until"] = until
    return out


def live_food_deals(deals: list[dict], today: str) -> list[dict]:
    return [d for d in pv._live(deals, today) if is_food(pv.deal_category(d))]
