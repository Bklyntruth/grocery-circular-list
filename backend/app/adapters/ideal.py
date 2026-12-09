"""Ideal Food Basket weekly ad.

Since late 2026 idealfoodbaskets.com shows its weekly ad through AppCard:
the store's ad page (/weekly-ad/?b=57237) embeds
https://circulars.appcard.com/ideal-food-basket/latest/b/<branch>/, a page
that carries every item as an <a class="item" data-name data-prefix
data-price data-details data-department data-thumbnail> tag, with the ad's
dates in its <title> ("Weekly Ad 12/4/2026 - 12/10/2026").

Each Ideal store is an AppCard "branch". The picker page lists all of them
with their addresses, so a store is matched to its branch by street number
and street name; `store.ref` can pin a branch outright (see extra_stores.py).
"""

import re
import time
from html import unescape
from typing import Optional

import httpx

from ..categorizer import categorize
from ..models import CircularItem, Store
from .base import CircularAdapter

BASE = "https://circulars.appcard.com/ideal-food-basket"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
BRANCH_TTL = 7 * 86400

_IDEAL = re.compile(r"\bideal\s+food", re.I)
_ITEM = re.compile(r"<a\s+class=\"item\"(.*?)>", re.S)
_ATTR = re.compile(r"data-([a-z-]+)=\"([^\"]*)\"")
_TITLE_DATES = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})\s*-\s*(\d{1,2})/(\d{1,2})/(\d{4})")
_CARD = re.compile(r"<article class=\"branch-card\" data-branch-id=\"(\d+)\">(.*?)</article>", re.S)
_ADDRESS = re.compile(r"<p class=\"address\">(.*?)</p>", re.S)
_PRICE = re.compile(r"^\s*((?:\d+\s*/\s*)?(?:\$\s*\d+(?:\.\d+)?|\d+\s*¢))\s*(?:/?\s*(lb|lbs|ea|each)\.?)?\s*$", re.I)
_SIZE = re.compile(
    r"\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?\s*(?:fl\.?\s*oz|oz|lbs?|ct|count|pk|pack|gal|qt|pt|ml|liters?|l)\b\.?",
    re.I,
)
# Words AppCard puts in `prefix` that say where food is from, not what it is.
_SKIP_PREFIX = {"usa", "u.s.a.", "imported"}

_branches: dict = {"at": 0.0, "list": []}   # [(branch_id, address)]

_STREET_WORDS = {
    "avenue": "ave", "av": "ave", "street": "st", "parkway": "pkwy", "pky": "pkwy",
    "boulevard": "blvd", "road": "rd", "place": "pl", "drive": "dr", "east": "e",
    "west": "w", "north": "n", "south": "s", "saint": "st", "turnpike": "tpke",
}


def _words(address: Optional[str]) -> list[str]:
    """'1871 Rockaway Parkway, Brooklyn NY 11236' → ['1871', 'rockaway', 'pkwy', ...]."""
    out = []
    for w in re.findall(r"[a-z0-9]+", (address or "").lower()):
        out.append(_STREET_WORDS.get(w, w))
    return out


def _street(address: Optional[str]) -> tuple[Optional[str], list[str]]:
    """House number and the street words after it (city, state and ZIP dropped)."""
    words = [w for w in _words(address) if not re.fullmatch(r"\d{5}", w)]
    if not words or not words[0][0].isdigit():
        return None, []
    # Drop the city and state from the end ("…, Brooklyn, NY"), but keep
    # street names like "Brooklyn Ave" or "East New York Ave".
    while len(words) > 2 and words[-1] in ("ny", "usa", "brooklyn", "queens", "bronx"):
        words.pop()
    return words[0], words[1:]


def pick_branch(branches: list[tuple[str, str]], address: Optional[str]) -> Optional[str]:
    """The branch at the same street number on the same street, else None."""
    number, street = _street(address)
    if not number or not street:
        return None
    for branch_id, branch_address in branches:
        n, s = _street(branch_address)
        if n == number and s and (s[0] == street[0] or set(s) & (set(street) - {"ave", "st", "e", "w", "n", "s"})):
            return branch_id
    return None


def parse_branches(html: str) -> list[tuple[str, str]]:
    out = []
    for branch_id, card in _CARD.findall(html or ""):
        m = _ADDRESS.search(card)
        if m:
            address = re.sub(r"\s+", " ", re.sub(r"<br\s*/?>", ", ", unescape(m.group(1)))).strip(" ,")
            out.append((branch_id, address))
    return out


def _price(raw: str) -> Optional[str]:
    """AppCard's '$1.99/lb', '$1.29 lb', '59¢/lb', '$3.99 ea', '3/$10' → the
    form the other stores use: '$1.99 /lb', '59¢ /lb', '$3.99', '3/$10'."""
    m = _PRICE.match(raw or "")
    if not m:
        return None
    amount = re.sub(r"\s+", "", m.group(1))
    per = (m.group(2) or "").lower()
    return f"{amount} /lb" if per.startswith("lb") else amount


def _dates(html: str) -> tuple[Optional[str], Optional[str]]:
    title = re.search(r"<title>(.*?)</title>", html or "", re.S)
    m = _TITLE_DATES.search(title.group(1) if title else "")
    if not m:
        return None, None
    mo1, d1, y1, mo2, d2, y2 = (int(x) for x in m.groups())
    return f"{y1:04d}-{mo1:02d}-{d1:02d}", f"{y2:04d}-{mo2:02d}-{d2:02d}"


def parse_items(html: str, source_url: Optional[str] = None) -> list[CircularItem]:
    valid_from, valid_to = _dates(html)
    seen = set()
    items = []
    for tag in _ITEM.findall(html or ""):
        a = {k: unescape(v).strip() for k, v in _ATTR.findall(tag)}
        if a.get("item-id") in seen or a.get("approved") == "false":
            continue
        seen.add(a.get("item-id"))
        name = a.get("name") or ""
        prefix = a.get("prefix") or ""
        if prefix and prefix.lower() not in _SKIP_PREFIX and prefix.lower() not in name.lower():
            name = f"{prefix} {name}"
        name = re.sub(r"\s+", " ", name).strip()
        price = _price(a.get("price") or "")
        if not name or not price:
            continue
        details = "" if (a.get("details") or "").lower() == "none" else (a.get("details") or "")
        sizes = _SIZE.findall(details)
        category = categorize(name)
        if category == "Other" and a.get("department"):
            category = a["department"]
        items.append(CircularItem(
            name=name,
            price=price,
            unit=", ".join(s.strip() for s in sizes) or None,
            category=category,
            valid_from=valid_from,
            valid_to=valid_to,
            image_url=a.get("thumbnail") or None,
            source_url=source_url,
        ))
    return items


class IdealAdapter(CircularAdapter):
    name = "ideal"

    def matches(self, store: Store) -> bool:
        return bool(_IDEAL.search(" ".join(filter(None, [store.brand, store.name]))))

    async def _branch_list(self, client: httpx.AsyncClient) -> list[tuple[str, str]]:
        if _branches["list"] and time.time() - _branches["at"] < BRANCH_TTL:
            return _branches["list"]
        r = await client.get(f"{BASE}/?pick=1")
        r.raise_for_status()
        found = parse_branches(r.text)
        if found:
            _branches.update(at=time.time(), list=found)
        return found or _branches["list"]

    async def fetch(self, store: Store, *, postal_code: str) -> list[CircularItem]:
        async with httpx.AsyncClient(headers={"User-Agent": UA}, timeout=30, follow_redirects=True) as client:
            branch = store.ref if (store.ref or "").isdigit() else pick_branch(await self._branch_list(client), store.address)
            if not branch:
                return []
            url = f"{BASE}/latest/b/{branch}/"
            r = await client.get(url)
            r.raise_for_status()
            return parse_items(r.text, source_url=f"https://www.idealfoodbaskets.com/weekly-ad/?b={branch}")
