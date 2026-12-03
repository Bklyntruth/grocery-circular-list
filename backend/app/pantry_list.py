"""The Pantry Portal grocery lists, for P³.

The lists live in the pantry sheet's GroceryLists tab: one row per list,
its items as JSON in items_json. Every phone reads that tab when it syncs
(the app pulls when it opens and every 5 minutes), so a list changed here
shows up on the phones without the app doing anything new.

Everything in this file is pure: main.py reads the rows, calls one of
these, and writes back the one list that changed with Apps Script's
upsert_grocery_list, the same call the app makes.

What people say is turned into items here, not by a model: "add milk,
eggs and 2 loaves of bread to the list" is three items, and "mac and
cheese" stays one.
"""
from __future__ import annotations

import html
import json
import random
import re
import string
import time

from . import pantry_view

# What a phone calls its first list. P³ uses the same name, so the app can
# fold a phone's own "Weekly Shopping" into the shared one.
DEFAULT_NAME = "Weekly Shopping"

MAX_WORDS = 8          # an "item" longer than this is a sentence, not a thing to buy


def gen_id() -> str:
    """An item or list id shaped like the app's own (Date.now() + 6 chars)."""
    tail = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return "%d_%s" % (int(time.time() * 1000), tail)


# ── Rows <-> lists ────────────────────────────────────────────────────────
def rows_to_lists(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        lid = str(row.get("list_id") or "").strip()
        if not lid:
            continue
        try:
            items = json.loads(row.get("items_json") or "[]")
        except (TypeError, ValueError):
            items = []
        if not isinstance(items, list):
            items = []
        budget = row.get("budget")
        out.append({
            "id": lid,
            "workspace_id": str(row.get("workspace_id") or "").strip(),
            "name": str(row.get("name") or "Untitled").strip(),
            "created": str(row.get("created") or "").strip(),
            "budget": budget if budget not in ("", None) else None,
            "items": [i for i in items if isinstance(i, dict)],
        })
    return out


def list_to_row(lst: dict, workspace_id: str) -> dict:
    """The upsert_grocery_list payload, exactly as the app sends it."""
    budget = lst.get("budget")
    return {
        "list_id": str(lst["id"]),
        "workspace_id": lst.get("workspace_id") or workspace_id or "",
        "name": str(lst.get("name") or ""),
        "created": str(lst.get("created") or time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())),
        "budget": "" if budget in (None, "") else str(budget),
        "items_json": json.dumps(lst.get("items") or [], ensure_ascii=False),
    }


def new_list(name: str = DEFAULT_NAME, workspace_id: str = "") -> dict:
    return {"id": gen_id(), "workspace_id": workspace_id, "name": name,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "budget": None, "items": []}


# ── Words ─────────────────────────────────────────────────────────────────
def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(text or "").lower().replace("'", ""))


def _one(w: str) -> str:
    """A word without its plural ending, so "eggs" finds "Egg"."""
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and re.search(r"(ches|shes|xes|sses|oes)$", w):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def item_key(name: str) -> str:
    return " ".join(_one(w) for w in _words(name))


_NAME = re.compile(r"^\s*(?:hey\s+|ok\s+|okay\s+)?(?:p\s*3|p\s*³|p³|p\s*cubed|peyton'?s personal pilot)\b[\s,:.-]*", re.I)
_LEAD = re.compile(r"^(?:please|can you|could you|would you|will you|go ahead and|i want you to|"
                   r"i need you to|you can|let's|lets|and|also|oh|um|uh)\s+", re.I)


def clean(said: str) -> str:
    """What was said, lower case, without P³'s name or "please"."""
    s = str(said or "").replace("’", "'").replace("‘", "'").strip()
    s = _NAME.sub("", s)
    prev = None
    while prev != s:
        prev = s
        s = _LEAD.sub("", s.strip())
    s = re.sub(r"[\s,.!?;:]+$", "", s.strip())
    s = re.sub(r"\s*\bplease\b\s*", " ", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip().lower()


# "to my grocery list", "on the costco list", "to the shopping list". The
# greedy start finds the last "to/on/of", and a list's name has no "to" or
# "the" in it: in "bag of chips to the list" the list is "the list".
_PREP = r"(?:to|on|onto|in|into|for|from|off|off of|of)"
_NAMEWORD = r"(?:(?!(?:to|on|onto|in|into|for|from|off|of|the|my|our|a|an|this|that|and)\b)[a-z0-9'&-]+\s+)"
_TARGET = re.compile(r"^(.*)\s+%s\s+(?:my|our|the|a|this|that)?\s*(%s{0,3}?)(?:grocery\s+|shopping\s+)?list"
                     r"(?:\s+(?:too|as well|also))?$" % (_PREP, _NAMEWORD))
_HINT = re.compile(r"(?:\b%s\s+(?:my|our|the|a|this|that)?\s*|\b(?:my|our|the)\s+)(%s{0,3}?)(?:grocery\s+|shopping\s+)?list\b"
                   % (_PREP, _NAMEWORD))
_GROCERIES = re.compile(r"\s+(?:to|on|for)\s+(?:my|our|the)?\s*(?:groceries|grocery|shopping)$")
_TRAILING = re.compile(r"\s+(?:too|as well|also|back|again|for me|for us|for the house|for the week|this week)$")


def split_target(body: str) -> tuple[str, str]:
    """("milk and eggs", "costco") from "milk and eggs to the costco list"."""
    hint = ""
    m = _TARGET.match(body)
    if m:
        hint = m.group(2).strip()
        body = m.group(1).strip()
    else:
        body = _GROCERIES.sub("", body)
    prev = None
    while prev != body:
        prev = body
        body = _TRAILING.sub("", body)
    if hint in ("grocery", "shopping", "groceries"):
        hint = ""
    return body.strip(), hint


def list_hint(said: str) -> str:
    """The list a request names ("the costco list" -> "costco"), or ""."""
    hint = ""
    for m in _HINT.finditer(clean(said)):
        hint = m.group(1).strip()
    return "" if hint in ("grocery", "shopping", "groceries") else hint


# "add chicken from c-town": the store, as people write it.
STORES = {"shoprite": "ShopRite", "shop rite": "ShopRite", "key food": "Key Food", "keyfood": "Key Food",
          "c-town": "C-Town", "ctown": "C-Town", "c town": "C-Town", "see town": "C-Town",
          "foodway": "Foodway", "food way": "Foodway", "stop & shop": "Stop & Shop",
          "stop and shop": "Stop & Shop", "costco": "Costco", "target": "Target", "walmart": "Walmart",
          "trader joe's": "Trader Joe's", "trader joes": "Trader Joe's", "whole foods": "Whole Foods",
          "aldi": "Aldi", "bj's": "BJ's", "bjs": "BJ's", "h mart": "H Mart", "hmart": "H Mart",
          "food bazaar": "Food Bazaar", "western beef": "Western Beef", "associated": "Associated",
          "met foods": "Met Foods", "dollar tree": "Dollar Tree", "cvs": "CVS", "walgreens": "Walgreens",
          "rite aid": "Rite Aid", "melaleuca": "Melaleuca", "amazon": "Amazon"}
_STORE_AT = re.compile(r"\s+(?:from|at|in)\s+(%s)$" % "|".join(
    re.escape(k) for k in sorted(STORES, key=len, reverse=True)))


# ── Items from words ──────────────────────────────────────────────────────
# Foods with "and" in the name: split on "and" and these would be two items.
AND_FOODS = ["mac and cheese", "macaroni and cheese", "salt and pepper", "half and half",
             "pork and beans", "rice and beans", "franks and beans", "beans and franks",
             "peanut butter and jelly", "fish and chips", "cookies and cream",
             "salt and vinegar", "sour cream and onion", "ham and cheese",
             "biscuits and gravy", "chicken and rice", "beef and broccoli",
             "spaghetti and meatballs", "oil and vinegar", "pb and j", "pb and j's",
             "half & half", "mac & cheese", "m and m's", "m and ms", "m&ms", "m&m's"]

NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "a couple": 2,
             "a couple of": 2, "couple of": 2, "a pair of": 2}
# A unit needs "of" ("a can of beans"), except in its plural ("2 cans tuna"),
# so "a can opener" stays a can opener.
COUNT_UNITS = (r"cans?|bags?|box(?:es)?|bottles?|jars?|packs?|packages?|loaves|loaf|cartons?|"
               r"rolls?|bunch(?:es)?|heads?|cases?|containers?|tubs?|sticks?|gallons?|half gallons?|"
               r"bars?|pieces?|blocks?|jugs?|pints?|quarts?|six packs?")
PLURAL_UNITS = (r"cans|bags|boxes|bottles|jars|packs|packages|loaves|cartons|rolls|bunches|heads|"
                r"cases|containers|tubs|sticks|gallons|bars|blocks|jugs|pints|quarts|dozen")
MEASURE_UNITS = r"pounds?|lbs?|ounces?|oz|kilos?|kgs?|grams?|liters?|litres?"
FILLER = {"it", "that", "this", "something", "stuff", "things", "everything", "them", "those", "these", "some"}
_QTY = re.compile(r"^(\d+|%s)\s+(.*)$" % "|".join(sorted((re.escape(k) for k in NUM_WORDS), key=len, reverse=True)))
_DOZEN = re.compile(r"^(?:a\s+|one\s+)?(half a dozen|a half dozen|half dozen|dozen)\s+(?:of\s+)?(.*)$")
_A_UNIT = re.compile(r"^(?:a|an|one)\s+(%s)\s+of\s+(.*)$" % COUNT_UNITS)
_UNIT = re.compile(r"^(?:(%s)\s+of\s+|(%s)\s+)(.*)$" % (COUNT_UNITS, PLURAL_UNITS))
_MEASURE = re.compile(r"^(%s)\s+(?:of\s+)?(.*)$" % MEASURE_UNITS)
_ARTICLE = re.compile(r"^(?:a|an|the|some|more|some more|a few|few|another|extra|a little|a bit of|"
                      r"any|my|our|fresh)\s+")


def _item(part: str) -> dict | None:
    p = part.strip(" .!?'\"-")
    qty, notes = 1, ""
    m = _DOZEN.match(p) or _A_UNIT.match(p)
    if m:
        notes, p = m.group(1), m.group(2)
    else:
        m = _QTY.match(p)
        if m:
            n = m.group(1)
            qty = int(n) if n.isdigit() else NUM_WORDS[n]
            p = m.group(2)
            m2 = _MEASURE.match(p)
            if m2:
                notes, p, qty = "%d %s" % (qty, m2.group(1)), m2.group(2), 1
            else:
                m2 = _UNIT.match(p)
                if m2:
                    notes, p = m2.group(1) or m2.group(2), m2.group(3)
    prev = None
    while prev != p:
        prev = p
        p = _ARTICLE.sub("", p.strip())
    p = re.sub(r"\s+", " ", p).strip(" .,'\"-")
    if not p or p in FILLER or len(p.split()) > MAX_WORDS:
        return None
    if qty < 1 or qty > 99:
        qty = 1
    out = {"name": p[0].upper() + p[1:], "qty": qty}
    if notes:
        out["notes"] = notes
    return out


def parse_items(body: str, known: tuple[str, ...] = ()) -> tuple[list[dict], list[str]]:
    """Items from "milk, eggs and 2 loaves of bread". Returns (items, the
    pieces that weren't an item). `known` are product names from the pantry
    whose "and" must not split them."""
    s = " " + body.lower().strip() + " "
    keep = sorted({k.lower() for k in AND_FOODS} |
                  {k.lower().strip() for k in known if re.search(r"\s(?:and|&)\s", k.lower())},
                  key=len, reverse=True)
    for k in keep:
        if " %s " % k in s or " %s," % k in s:
            s = s.replace(k, k.replace(" and ", " \x00 ").replace(" & ", " \x01 "))
    parts = re.split(r"\s*,\s*(?:and\s+|&\s+)?|\s+and\s+|\s+&\s+|\s+plus\s+|\s+also\s+|\s*;\s*|\s+then\s+", s.strip())
    items, skipped = [], []
    for part in parts:
        part = part.replace("\x00", "and").replace("\x01", "&").strip()
        if not part:
            continue
        it = _item(part)
        if it:
            items.append(it)
        else:
            skipped.append(part)
    # The same thing twice in one breath is one item.
    seen, out = set(), []
    for it in items:
        k = item_key(it["name"])
        if k and k not in seen:
            seen.add(k)
            out.append(it)
    return out, skipped


_ADD_VERB = re.compile(r"^(?:add|put|throw|stick|toss|include|write down|jot down|note|we need|i need|"
                       r"we're out of|we are out of|were out of|i'm out of|i am out of|im out of|out of|"
                       r"we're low on|we are low on|running low on|low on|need|get|buy|pick up|grab|"
                       r"uncheck|un-check|unmark|remember)\s+")


def add_request(said: str) -> tuple[str, str, str]:
    """(the items part, the list it names, the store it names) of an add
    request: "add chicken from c-town to the list" -> ("chicken", "", "C-Town")."""
    s = clean(said)
    s = _ADD_VERB.sub("", s, count=1)
    s = re.sub(r"^(?:to|on)\s+(?:my|our|the)?\s*(?:grocery\s+|shopping\s+)?list\s+", "", s)  # "add to my list milk"
    what, hint = split_target(s)
    store = ""
    m = _STORE_AT.search(what)
    if m:
        store, what = STORES[m.group(1)], what[:m.start()].strip()
    return what, hint, store


# ── Picking the list ──────────────────────────────────────────────────────
def _k(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def pick_list(lists: list[dict], hint: str, said: str = "", default_name: str = DEFAULT_NAME):
    """The list a request means, or None (make the default one).

    Named ("the costco list") > the default name > the only list > the one
    with the most still to get."""
    if hint:
        for lst in lists:
            if _k(lst["name"]) == _k(hint) or (_k(hint) and _k(hint) in _k(lst["name"])):
                return lst
    blob = _k(said) if re.search(r"\blist\b", str(said or "").lower()) else ""
    named = [lst for lst in lists if blob and len(_k(lst["name"])) >= 3 and _k(lst["name"]) in blob]
    if named:
        return max(named, key=lambda l: len(_k(l["name"])))
    for lst in lists:
        if _k(lst["name"]) == _k(default_name):
            return lst
    if len(lists) == 1:
        return lists[0]
    if lists:
        return max(lists, key=lambda l: (sum(1 for i in l["items"] if not i.get("checked")), l["created"]))
    return None


def choose(lists: list[dict], said: str, default_name: str = DEFAULT_NAME, create: bool = True,
           workspace_id: str = "") -> tuple[dict | None, str]:
    """(the list to use, or why there isn't one). A list the request names
    must exist: "add milk to the costco list" with no Costco list says so
    rather than quietly using another. With no lists at all, the default
    one is started when `create`."""
    hint = list_hint(said)
    lst = pick_list(lists, hint, said, default_name)
    if hint and (lst is None or _k(hint) not in _k(lst["name"])):
        names = ", ".join(l["name"] for l in lists) or "none yet"
        return None, "There's no %s list. Your lists: %s." % (hint.title(), names)
    if lst is None:
        if not create:
            return None, "There's no grocery list yet. Say \"add milk\" to start %s." % default_name
        lst = new_list(default_name, workspace_id)
    return lst, ""


def show_text(lists: list[dict], said: str, default_name: str = DEFAULT_NAME) -> str:
    """What "what's on my grocery list" answers; "what lists do I have"
    gets every list with what's left on each."""
    if not lists:
        return "There's no grocery list yet. Say \"add milk\" to start %s." % default_name
    if re.search(r"\blists\b", clean(said)) and len(lists) > 1:
        bits = ["%s (%d to get)" % (l["name"], sum(1 for i in l["items"] if not i.get("checked"))) for l in lists]
        return "%d lists: %s." % (len(lists), ", ".join(bits))
    lst, problem = choose(lists, said, default_name, create=False)
    return problem or list_text(lst)


# ── Changing a list ───────────────────────────────────────────────────────
def add_items(lst: dict, items: list[dict], store: str = "", extra: dict | None = None) -> dict:
    """Adds what isn't there; a checked-off item goes back on. Returns what
    happened: {"added", "back", "already"} (names)."""
    done = {"added": [], "back": [], "already": []}
    by_key = {item_key(i.get("name")): i for i in lst["items"]}
    for it in items:
        old = by_key.get(item_key(it["name"]))
        if old is not None:
            if old.get("checked"):
                old["checked"] = False
                if it.get("qty", 1) > 1:
                    old["qty"] = it["qty"]
                done["back"].append(old.get("name") or it["name"])
            else:
                if it.get("qty", 1) > _int(old.get("qty")):
                    old["qty"] = it["qty"]
                done["already"].append(old.get("name") or it["name"])
            continue
        new = {"id": gen_id(), "checked": False, "name": it["name"], "qty": it.get("qty", 1)}
        for f in ("notes", "price", "store", "product_id"):
            if it.get(f):
                new[f] = it[f]
        if store and not new.get("store"):
            new["store"] = store
        if extra:
            new.update(extra)
        lst["items"].append(new)
        by_key[item_key(new["name"])] = new
        done["added"].append(new["name"])
    return done


def find(lst: dict, phrase: str) -> list[dict]:
    """The items a phrase means: the exact one if there is one, else every
    item whose name holds all its words ("milk" -> "Whole Milk")."""
    want = item_key(phrase)
    if not want:
        return []
    exact = [i for i in lst["items"] if item_key(i.get("name")) == want]
    if exact:
        return exact
    ws = set(want.split())
    out = []
    for i in lst["items"]:
        have = set(item_key(i.get("name")).split())
        if have and (ws <= have or have <= ws):
            out.append(i)
    return out


_REMOVE = re.compile(r"^(?:remove|delete|take|drop|scratch|erase|cancel|clear|clean out|get rid of|forget|nix|lose)\s+(.*)$")
_CHECK = re.compile(r"^(?:check off|cross off|tick off|mark off|check|cross|tick|mark|i got|we got|got|"
                    r"i bought|we bought|bought|i picked up|we picked up|picked up|i grabbed|grabbed|"
                    r"we have|i have|already got|already have|done with|found)\s+(.*)$")
_CHECKED_WORDS = re.compile(r"^(?:the\s+)?(?:checked|checked off|crossed off|bought|done|ticked)(?:\s+(?:ones|items|things|stuff))?$")
_WHOLE_LIST = re.compile(r"^(?:everything|it all|all of it|the whole list|the list|all|all items|the whole thing)$")


def change_request(said: str) -> tuple[str, str, str]:
    """("remove" | "check" | "", the items part, the list it names)."""
    s = clean(said)
    for kind, rx in (("remove", _REMOVE), ("check", _CHECK)):
        m = rx.match(s)
        if m:
            body = m.group(1)
            body = re.sub(r"\s+(?:as\s+)?(?:bought|done|got|gotten|purchased)$", "", body)
            body = re.sub(r"\s+off$", "", body)
            body, hint = split_target(body)
            body = re.sub(r"\s+off$", "", body)
            return kind, body, hint
    return "", s, ""


def remove_or_check(lst: dict, kind: str, body: str) -> dict:
    """Takes items off, or checks them off. Returns {"done", "missing",
    "unsure": {phrase: [names]}, "cleared": n, "refused": bool}."""
    out = {"done": [], "missing": [], "unsure": {}, "cleared": 0, "refused": False}
    b = body.strip()
    if kind == "remove" and _CHECKED_WORDS.match(b):
        before = len(lst["items"])
        lst["items"] = [i for i in lst["items"] if not i.get("checked")]
        out["cleared"] = before - len(lst["items"])
        return out
    if _WHOLE_LIST.match(b):
        out["refused"] = True        # emptying a whole list is the app's job, with its undo
        return out
    phrases = [it["name"] for it in parse_items(b)[0]] or ([b] if b else [])
    for ph in phrases:
        hits = find(lst, ph)
        if kind == "check":
            open_hits = [i for i in hits if not i.get("checked")]
            hits = open_hits or hits
        if not hits:
            out["missing"].append(ph)
            continue
        exact = all(item_key(i.get("name")) == item_key(ph) for i in hits)
        if len(hits) > 1 and not exact:
            out["unsure"][ph] = [i.get("name") for i in hits]
            continue
        for i in hits:
            if kind == "remove":
                lst["items"] = [x for x in lst["items"] if x is not i]
            else:
                i["checked"] = True
            out["done"].append(i.get("name") or ph)
    return out


# ── Reading a list ────────────────────────────────────────────────────────
def _int(v) -> int:
    try:
        return max(1, int(float(v)))
    except (TypeError, ValueError):
        return 1


def _item_text(i: dict, with_store: bool = False) -> str:
    t = str(i.get("name") or "").strip()
    q = _int(i.get("qty"))
    if q > 1:
        t += " x%d" % q
    bits = [str(i.get("notes")).strip()] if str(i.get("notes") or "").strip() else []
    if i.get("price"):
        bits.append(str(i.get("price")).strip())
    if with_store and i.get("store"):
        bits.append(str(i.get("store")).split("(")[0].strip())
    if bits:
        t += " (%s)" % ", ".join(bits)
    return t


def groups(lst: dict) -> list[tuple[str, list[dict]]]:
    """[(heading, items)] for what's still to get: items from a store's
    circular under that store, the rest by section."""
    left = [i for i in lst["items"] if not i.get("checked") and str(i.get("name") or "").strip()]
    by: dict[str, list] = {}
    for i in left:
        store = str(i.get("store") or "").split("(")[0].strip()
        head = ("At " + store) if store else pantry_view.name_category(i.get("name"))
        by.setdefault(head, []).append(i)
    order = sorted(by.items(), key=lambda kv: (kv[0].startswith("At "), kv[0] == "Other", kv[0]))
    return order


def list_text(lst: dict) -> str:
    """The list in a few lines, one per section: what a P³ bubble shows and
    reads aloud, and what Share / Text / Email send."""
    left = [i for i in lst["items"] if not i.get("checked")]
    got = len(lst["items"]) - len(left)
    name = lst.get("name") or "Grocery list"
    if not lst["items"]:
        return "%s is empty. Say \"add milk and eggs\" to start it." % name
    if not left:
        return "Everything on %s is checked off (%d item%s)." % (name, got, "" if got == 1 else "s")
    lines = ["%s: %d to get." % (name, len(left))]
    for head, items in groups(lst):
        lines.append("%s: %s" % (head, ", ".join(_item_text(i) for i in items)))
    if got:
        lines.append("%d already checked off." % got)
    return "\n".join(lines)


def list_html(lst: dict) -> str:
    """The same list as a small email body."""
    out = ["<div style=\"font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px;line-height:1.5\">",
           "<h2 style=\"margin:0 0 8px\">%s</h2>" % html.escape(lst.get("name") or "Grocery list")]
    for head, items in groups(lst):
        out.append("<p style=\"margin:10px 0 2px;font-weight:600\">%s</p><ul style=\"margin:0;padding-left:20px\">" % html.escape(head))
        out.extend("<li>%s</li>" % html.escape(_item_text(i)) for i in items)
        out.append("</ul>")
    out.append("<p style=\"color:#777;font-size:12px;margin-top:16px\">Sent by P³ from Pantry Portal.</p></div>")
    return "".join(out)


# ── The list as data, for P³'s watch app ──────────────────────────────────
def item_ref(i: dict) -> str:
    """What the watch calls an item when it checks it off: its id, or "k:"
    and its name's key for an item saved without one."""
    iid = str(i.get("id") or "").strip()
    return iid or "k:" + item_key(i.get("name"))


def list_view(lst: dict, most: int = 60) -> dict:
    """One list as data: what's left, by section in the order the list reads
    aloud, then what's checked off, so a wrong tap can be undone."""
    items = [{"id": item_ref(i), "name": _item_text(i), "head": head, "checked": False}
             for head, its in groups(lst) for i in its]
    left = len(items)
    got = [i for i in lst["items"] if i.get("checked") and str(i.get("name") or "").strip()]
    items += [{"id": item_ref(i), "name": _item_text(i), "head": "Checked off", "checked": True} for i in got]
    return {"ok": True, "list": lst["id"], "name": lst.get("name") or "Grocery list",
            "left": left, "got": len(got), "items": items[:most], "more": max(0, len(items) - most)}


def items_view(lists: list[dict], said: str = "", default_name: str = DEFAULT_NAME, most: int = 60) -> dict:
    """The list a request means ("the costco list"), as list_view has it."""
    if not lists:
        return {"ok": False, "say": "There's no grocery list yet. Say \"add milk\" to start %s." % default_name}
    lst, problem = choose(lists, said, default_name, create=False)
    if problem:
        return {"ok": False, "say": problem}
    return list_view(lst, most)


def set_checked(lst: dict, states: dict) -> list[str]:
    """Checks items off (True) or puts them back (False), by the refs
    list_view gave them. Returns the names that changed. An item taken off
    since (on a phone, say) is simply not there to change."""
    changed = []
    for i in lst["items"]:
        want = states.get(item_ref(i))
        if want is None or bool(i.get("checked")) == bool(want):
            continue
        i["checked"] = bool(want)
        changed.append(str(i.get("name") or ""))
    return changed


def _names(xs: list[str], most: int = 12) -> str:
    xs = list(xs)
    if len(xs) > most:
        return ", ".join(xs[:most]) + " and %d more" % (len(xs) - most)
    if len(xs) <= 1:
        return "".join(xs)
    return ", ".join(xs[:-1]) + " and " + xs[-1]


def added_text(lst: dict, done: dict, skipped: list[str] = ()) -> str:
    name = lst.get("name") or "the list"
    out = []
    if done["added"]:
        out.append("Added %s to %s." % (_names(done["added"]), name))
    if done["back"]:
        out.append("Put %s back on %s." % (_names(done["back"]), name))
    if done["already"]:
        out.append("%s %s already on it." % (_names(done["already"]), "is" if len(done["already"]) == 1 else "are"))
    if skipped:
        out.append("I didn't catch what \"%s\" was." % "\", \"".join(skipped[:3]))
    left = sum(1 for i in lst["items"] if not i.get("checked"))
    if done["added"] or done["back"]:
        out.append("%d to get now." % left)
    return " ".join(out) or "Nothing to add."


def changed_text(lst: dict, kind: str, res: dict) -> str:
    name = lst.get("name") or "the list"
    if res["refused"]:
        return "I won't empty the whole list. Clear it in Pantry Portal, where you can undo it."
    if res["cleared"]:
        return "Cleared %d checked-off item%s from %s." % (res["cleared"], "" if res["cleared"] == 1 else "s", name)
    out = []
    if res["done"]:
        out.append(("Took %s off %s." if kind == "remove" else "Checked off %s on %s.")
                   % (_names(res["done"]), name))
    for ph, names in res["unsure"].items():
        out.append("Which %s: %s? Say the whole name." % (ph, _names(names, 5).replace(" and ", " or ")))
    if res["missing"]:
        miss = _names(res["missing"])
        out.append("%s %s on %s." % (miss[:1].upper() + miss[1:],
                                       "isn't" if len(res["missing"]) == 1 else "aren't", name))
    if not out:
        return "Say what to take off, like \"take milk off the list\"."
    left = sum(1 for i in lst["items"] if not i.get("checked"))
    if res["done"]:
        out.append("%d to get." % left)
    return " ".join(out)


# ── From the pantry and the circulars ─────────────────────────────────────
def low_items(products: list[dict], inventory: list[dict], said: str = "") -> tuple[list[dict], str]:
    """What's running low (Pantry Portal's rule), as list items; only one
    section's when the request names one ("add the low dairy")."""
    want = pantry_view.category_named(said)
    rows = [r for r in pantry_view._low(pantry_view._stock(products, inventory))
            if not want or r[1] == want]
    rows.sort(key=lambda r: (r[1], r[0].lower()))
    return [{"name": r[0], "qty": 1} for r in rows], want


_DEAL_WORDS = {"add", "put", "the", "a", "an", "deal", "deals", "sale", "special", "on", "to", "my", "our",
               "list", "grocery", "shopping", "from", "at", "in", "this", "week", "weeks", "s", "that",
               "one", "cheapest", "best", "please", "of", "and", "for", "get", "buy", "circular", "price"}


def best_deal(deals: list[dict], today: str, said: str) -> tuple[dict | None, list[dict], str]:
    """The live deal a request means ("add the c-town chicken deal"):
    (the cheapest best match, the next few, the store it named)."""
    live = pantry_view._live(deals, today)
    stores = pantry_view.stores_named(said, {d.get("store_name") for d in live if d.get("store_name")})
    if stores:
        live = [d for d in live if d.get("store_name") in stores]
    store_words = set()
    for s in stores:
        store_words |= set(_words(s.split("(")[0]))
    q = [_one(w) for w in _words(clean(said)) if w not in _DEAL_WORDS and w not in store_words
         and pantry_view._key(w) not in {pantry_view._key(s.split("(")[0]) for s in stores}]
    q = [w for w in q if len(w) >= 3]
    if not q:
        return None, [], ", ".join(stores)
    scored = []
    for d in live:
        have = {_one(w) for w in _words(d.get("product_name"))}
        hits = sum(1 for w in q if w in have)
        if hits:
            scored.append((-hits, pantry_view._price_cents(d.get("price")), str(d.get("product_name")), d))
    scored.sort(key=lambda t: t[:3])
    if not scored:
        return None, [], ", ".join(stores)
    best = [t for t in scored if t[0] == scored[0][0]]
    return best[0][3], [t[3] for t in best[1:4]], ", ".join(stores)


def _deal_text(d: dict) -> str:
    bits = [str(d.get("price") or "").strip(), str(d.get("store_name") or "").split("(")[0].strip()]
    return "%s (%s)" % (str(d.get("product_name") or "").strip(), ", ".join(b for b in bits if b))


def no_deal_text(said: str, stores: str) -> str:
    q = [w for w in _words(clean(said)) if w not in _DEAL_WORDS]
    if not q or set(q) <= set(_words(stores)):
        return "Which deal? Say something like \"add the C-Town chicken deal\"."
    return "No live deal matches that%s." % ((" at " + stores) if stores else "")


def deal_added_text(lst: dict, done: dict, deal: dict, others: list[dict]) -> str:
    name = lst.get("name") or "the list"
    if done["added"]:
        out = "Added %s to %s." % (_deal_text(deal), name)
    elif done["back"]:
        out = "Put %s back on %s." % (_deal_text(deal), name)
    else:
        out = "%s is already on %s." % (_deal_text(deal), name)
    if others:
        out += " Also on sale: %s." % "; ".join(_deal_text(d) for d in others)
    return out


def deal_item(d: dict) -> dict:
    """A deal as the app adds it from the circular screen."""
    out = {"name": str(d.get("product_name") or "").strip(), "qty": 1,
           "price": str(d.get("price") or "").strip(), "store": str(d.get("store_name") or "").strip()}
    if d.get("matched_product_id"):
        out["product_id"] = d.get("matched_product_id")
    return out


# ── Email ─────────────────────────────────────────────────────────────────
# Who the list can be emailed to: everyone with access to the pantry (its
# Permissions rows in the sheet), with the pantry's owner as "me". Names in
# rescan.json "list_contacts" ({"dad": "..."}) are extra names for people,
# for anyone not called by their address. "Everyone" means the pantry's
# people; anyone else is named.
EVERYONE = {"everyone", "everybody", "family", "household", "pantry", "house"}
_NOT_NAMES = {"the", "and", "list", "grocery", "shopping", "email", "mail", "send", "our", "you", "its"}


def pantry_people(perms: list[dict], workspaces: list[dict], ws: str, saved: dict | None = None) -> list[dict]:
    """[{"email", "label", "names": [words...], "member"}] for the pantry."""
    owner = ""
    for w in workspaces:
        if not ws or str(w.get("workspace_id") or "") == ws:
            owner = str(w.get("owner_id") or "").strip().lower()
    people: dict[str, dict] = {}

    def person(email: str) -> dict:
        e = email.strip().lower()
        if e not in people:
            local = e.split("@")[0]
            first = re.match(r"[a-z]+", local)
            words = [w for w in re.split(r"[^a-z]+", local) if len(w) >= 3 and w not in _NOT_NAMES]
            people[e] = {"email": e, "member": False, "names": [[w] for w in words],
                         "label": first.group().title() if first and len(first.group()) >= 2 else local}
        return people[e]

    for p in perms:
        if ws and str(p.get("workspace_id") or "") != ws:
            continue
        e = str(p.get("user_email") or "")
        if "@" in e and str(p.get("role") or "").strip().lower() not in ("removed", "revoked"):
            person(e)["member"] = True
    if "@" in owner:
        me = person(owner)
        me.update(member=True, label="you")
        me["names"] += [["me"], ["myself"]]
    for name, email in (saved or {}).items():
        words = _words(name)
        if "@" not in str(email) or not words:
            continue
        rec = person(str(email))
        rec["names"].append(words)
        if words in (["me"], ["myself"]):
            rec["label"] = "you"
        elif rec["label"] != "you":
            rec["label"] = str(name).strip().title()
    return sorted(people.values(), key=lambda r: (r["label"] != "you", r["label"]))


def recipients(said: str, people: list[dict]) -> list[dict]:
    """The people a request names ("to dad", "to me and mary", "to everyone")."""
    ws = set(_words(clean(said)))
    if ws & EVERYONE:
        members = [r for r in people if r["member"]]
        return members or list(people)
    return [r for r in people if any(n and all(w in ws for w in n) for n in r["names"])]


def people_text(people: list[dict], pantry: str = "") -> str:
    """"you, Mary or Marcus", for "who should get it?"."""
    labels = [r["label"] for r in people]
    if len(labels) > 1:
        labels.append("everyone in %s" % (pantry or "the pantry"))
    return _names(labels).replace(" and ", " or ")
