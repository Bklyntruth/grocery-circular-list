import asyncio
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Optional

import httpx

from .extra_stores import EXTRA_STORES
from .models import Store

NOMINATIM = "https://nominatim.openstreetmap.org"
OVERPASS = "https://overpass-api.de/api/interpreter"
# Asked at the same time; the first good answer wins. The main server often
# takes 30-45 s for a 3-mile search (or is "at capacity"), mail.ru ~10 s.
OVERPASS_MIRRORS = [
    OVERPASS,
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
OVERPASS_TIMEOUT = 60
# Stores barely move: a search is reused for a week, and an older one is still
# used when every Overpass server fails (so the list never shrinks to the
# hand-added stores just because Overpass is busy).
STORES_FRESH_S = 7 * 86400
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
STORES_CACHE = DATA_DIR / "osm_stores.json"
USER_AGENT = "grocery-circular-list/0.1 (self-hosted)"

_RP_BASE = "https://app.redpepper.digital"
_RP_CLIENT = "4573"
_RP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

_geocode_cache: dict[str, tuple[float, float]] = {}
_shoprite_geo_cache: list[dict] | None = None


async def geocode(query: str) -> Optional[tuple[float, float]]:
    if query in _geocode_cache:
        return _geocode_cache[query]
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=15) as c:
        r = await c.get(
            f"{NOMINATIM}/search",
            params={"q": query, "format": "json", "limit": 1, "countrycodes": "us"},
        )
        r.raise_for_status()
        data = r.json()
        if not data:
            return None
        result = float(data[0]["lat"]), float(data[0]["lon"])
        _geocode_cache[query] = result
        return result


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


async def _get_shoprite_geo() -> list[dict]:
    """Fetch and cache the RedPepper geo list (all ShopRite store locations)."""
    global _shoprite_geo_cache
    if _shoprite_geo_cache is not None:
        return _shoprite_geo_cache
    try:
        async with httpx.AsyncClient(headers=_RP_HEADERS, timeout=15) as c:
            r = await c.get(
                f"{_RP_BASE}/client/{_RP_CLIENT}/catalogue/geo_location/json?_format=json"
            )
            if r.status_code == 200:
                _shoprite_geo_cache = r.json()
                return _shoprite_geo_cache
    except Exception:
        pass
    return []


async def _shoprite_stores_near(lat: float, lon: float, radius_m: int) -> list[Store]:
    """Return ShopRite stores within radius_m from the RedPepper geo API.

    Each store gets store.ref set to the RedPepper field_store_id so the
    ShopRite adapter can skip the haversine fallback and do a direct lookup.
    """
    geo = await _get_shoprite_geo()
    seen_store_ids: set[str] = set()
    stores: list[Store] = []
    for entry in geo:
        store_id = entry.get("field_store_id", "")
        if not store_id or store_id in seen_store_ids:
            continue
        try:
            slat = float(entry["field_latitude"])
            slon = float(entry["field_longitude"])
        except (KeyError, ValueError, TypeError):
            continue
        d = _haversine_m(lat, lon, slat, slon)
        if d > radius_m:
            continue
        seen_store_ids.add(store_id)
        name = entry.get("field_store_name") or "ShopRite"
        addr_parts = [
            entry.get("field_contact_address"),
            entry.get("field_city"),
            entry.get("field_state"),
            entry.get("field_zipcode"),
        ]
        address = ", ".join(p for p in addr_parts if p) or None
        stores.append(Store(
            id=f"rp:{store_id}",
            name=name,
            brand="ShopRite",
            lat=slat,
            lon=slon,
            address=address,
            distance_m=d,
            ref=store_id,
        ))
    return stores


async def find_stores_near(lat: float, lon: float, radius_m: int = 3200) -> list[Store]:
    # Supermarkets and grocery stores only: corner stores (~100 more within
    # 3 miles) have no circulars and made the search time out.
    query = f"""
    [out:json][timeout:{OVERPASS_TIMEOUT}];
    (
      node["shop"~"supermarket|grocery"](around:{radius_m},{lat},{lon});
      way["shop"~"supermarket|grocery"](around:{radius_m},{lat},{lon});
    );
    out center tags;
    """

    osm_task = asyncio.create_task(_osm_cached(_area_key(lat, lon, radius_m), query))
    shoprite_task = asyncio.create_task(_shoprite_stores_near(lat, lon, radius_m))
    osm_data, shoprite_stores = await asyncio.gather(osm_task, shoprite_task, return_exceptions=True)

    stores: list[Store] = []

    if not isinstance(osm_data, Exception):
        for el in osm_data.get("elements", []):
            tags = el.get("tags", {})
            if el["type"] == "node":
                slat, slon = el["lat"], el["lon"]
            else:
                center = el.get("center", {})
                slat, slon = center.get("lat"), center.get("lon")
                if slat is None:
                    continue
            name = tags.get("name") or tags.get("brand")
            if not name:
                continue
            addr_parts = [
                tags.get("addr:housenumber"),
                tags.get("addr:street"),
                tags.get("addr:city"),
                tags.get("addr:state"),
                tags.get("addr:postcode"),
            ]
            address = " ".join(p for p in addr_parts if p) or None
            stores.append(Store(
                id=f"{el['type'][0]}{el['id']}",
                name=name,
                brand=tags.get("brand"),
                lat=slat,
                lon=slon,
                address=address,
                distance_m=_haversine_m(lat, lon, slat, slon),
            ))

    # Merge EXTRA_STORES
    for extra in EXTRA_STORES:
        d = _haversine_m(lat, lon, extra.lat, extra.lon)
        if d > radius_m:
            continue
        same = next((i for i, s in enumerate(stores) if _haversine_m(extra.lat, extra.lon, s.lat, s.lon) < 50), None)
        if same is not None:
            # OSM has it too: keep OSM's entry, but give it the hand-added store code.
            s = stores[same]
            if extra.ref and not s.ref and (s.name or "").split()[:1] == (extra.name or "").split()[:1]:
                stores[same] = s.model_copy(update={"ref": extra.ref})
            continue
        stores.append(extra.model_copy(update={"distance_m": d}))

    # Merge ShopRite stores from RedPepper.
    # If an OSM store is already present at the same location, replace it with
    # a copy that has ref set (so the adapter gets a direct store_id lookup).
    # Only add as a new entry when OSM has no match at all.
    if not isinstance(shoprite_stores, Exception):
        _sr_re = __import__("re").compile(r"shop\s*rite", __import__("re").I)
        for sr in shoprite_stores:
            # Try to find an existing ShopRite entry at the same location first.
            idx = next(
                (
                    i for i, s in enumerate(stores)
                    if _sr_re.search(s.name or "") and _haversine_m(sr.lat, sr.lon, s.lat, s.lon) < 300
                ),
                None,
            )
            if idx is not None:
                if not stores[idx].ref:
                    stores[idx] = stores[idx].model_copy(update={"ref": sr.ref})
            else:
                stores.append(sr)

    stores.sort(key=lambda s: s.distance_m or float("inf"))
    return stores


async def _overpass_one(url: str, query: str) -> dict:
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=OVERPASS_TIMEOUT + 5) as c:
        r = await c.post(url, data={"data": query})
        r.raise_for_status()
        data = r.json()   # an error page (HTML/XML) fails here
        if not isinstance(data, dict) or "elements" not in data:
            raise ValueError("no elements")
        if not data["elements"] and "remark" in data:   # "runtime error: …"
            raise ValueError(data["remark"][:200])
        return data


async def _overpass_fetch(query: str, mirrors: Optional[list[str]] = None) -> dict:
    """Ask every mirror at once; the first good answer wins, the rest are cancelled."""
    tasks = [asyncio.create_task(_overpass_one(u, query)) for u in (mirrors or OVERPASS_MIRRORS)]
    errors = []
    try:
        for done in asyncio.as_completed(tasks):
            try:
                return await done
            except Exception as e:  # noqa: BLE001 - try the next mirror
                errors.append(f"{type(e).__name__}: {e}"[:200])
        raise RuntimeError("all Overpass servers failed: " + " | ".join(errors))
    finally:
        for t in tasks:
            t.cancel()


def _area_key(lat: float, lon: float, radius_m: int) -> str:
    return f"{lat:.3f},{lon:.3f},{radius_m}"


def _load_stores_cache() -> dict:
    try:
        return json.loads(STORES_CACHE.read_text())
    except (OSError, ValueError):
        return {}


def _save_stores_cache(key: str, data: dict) -> None:
    try:
        saved = _load_stores_cache()
        saved[key] = {"at": time.time(), "elements": data.get("elements", [])}
        # keep the 20 newest areas
        saved = dict(sorted(saved.items(), key=lambda kv: kv[1].get("at", 0))[-20:])
        STORES_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORES_CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(saved))
        tmp.replace(STORES_CACHE)
    except OSError as e:
        print(f"[locator] could not save the store list: {e}", flush=True)


async def _osm_cached(key: str, query: str) -> dict:
    """The week's saved search for this area, else a new one (saved), else
    the last saved one however old. Raises only when there is nothing at all."""
    hit = _load_stores_cache().get(key)
    if hit and time.time() - hit.get("at", 0) < STORES_FRESH_S:
        return {"elements": hit["elements"]}
    try:
        data = await _overpass_fetch(query)
    except Exception as e:  # noqa: BLE001
        print(f"[locator] store search failed ({e}); "
              f"{'using the saved list' if hit else 'no saved list'}", flush=True)
        if hit:
            return {"elements": hit["elements"]}
        raise
    _save_stores_cache(key, data)
    return data


# ── Saved stores (the pantry sheet's StoreCircular tab) ───────────────────────
# A saved store is read at its saved address, with no map search. Readers that
# need a position (Key Food's nearest store, ShopRite without a store code) get
# it from the hand-added store at the same address, else from the address,
# looked up once and kept in data/saved_places.json.
SAVED_PLACES = DATA_DIR / "saved_places.json"
_STREET_WORDS = {
    "avenue": "ave", "av": "ave", "street": "st", "parkway": "pkwy", "pky": "pkwy",
    "boulevard": "blvd", "road": "rd", "place": "pl", "drive": "dr", "east": "e",
    "west": "w", "north": "n", "south": "s", "saint": "st",
}


def street_key(address: Optional[str]) -> Optional[tuple[str, str]]:
    """('2066', 'rockaway') for '2066 Rockaway Parkway, Brooklyn, NY, 11236-5602';
    '1958-66 Ralph Avenue' → ('1958', 'ralph')."""
    words = [_STREET_WORDS.get(w, w) for w in re.findall(r"[a-z0-9]+", (address or "").lower())]
    if not words or not words[0].isdigit():
        return None
    rest = words[1:]
    while rest and rest[0].isdigit():
        rest = rest[1:]
    if rest and rest[0] in ("e", "w", "n", "s") and len(rest) > 1:
        rest = rest[1:]
    return (words[0], rest[0]) if rest else None


def _load_places() -> dict:
    try:
        return json.loads(SAVED_PLACES.read_text())
    except (OSError, ValueError):
        return {}


async def saved_store(name: str, address: Optional[str], fallback_location: str) -> Optional[Store]:
    # A second branch carries its address: "Key Food (1804 Ralph Ave)".
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name) or name
    key = street_key(address)
    for extra in EXTRA_STORES:
        if key and street_key(extra.address) == key:
            return extra.model_copy(update={"id": f"saved:{name}", "name": name})
    places = _load_places()
    spot = places.get(address or "")
    if not spot and address:
        try:
            found = await geocode(address)
        except Exception:  # noqa: BLE001 - Nominatim busy: try the next fallback
            found = None
        if found:
            spot = list(found)
            places[address] = spot
            try:
                SAVED_PLACES.parent.mkdir(parents=True, exist_ok=True)
                SAVED_PLACES.write_text(json.dumps(places))
            except OSError:
                pass
        await asyncio.sleep(1.1)   # Nominatim: one request a second
    if not spot:
        try:
            spot = await geocode(fallback_location)   # the pantry's ZIP
        except Exception:  # noqa: BLE001
            spot = None
    if not spot:
        return None
    return Store(id=f"saved:{name}", name=name, lat=spot[0], lon=spot[1], address=address or None)
