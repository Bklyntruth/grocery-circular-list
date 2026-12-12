"""Tests for the Ideal Food Basket reader, the store search's mirrors and saved
list, and one-flyer-per-chain (run: python -m backend.stores_test from the repo root)."""
import asyncio
import json
import os
import tempfile
import time
import unittest

os.environ["DATA_DIR"] = tempfile.mkdtemp()

from backend.app import locator  # noqa: E402
from backend.app.adapters import ideal  # noqa: E402
from backend.app.models import Store  # noqa: E402

# Trimmed copy of the real AppCard page's markup (2026-12-08).
VIEWER = """<!doctype html><html><head><title>Weekly Ad 12/4/2026 - 12/10/2026</title></head><body>
<a class="item"
   data-item-id="a1" data-approved="true" data-department="Meat &amp; Poultry"
   data-name="Boneless Skinless Chicken Breast" data-prefix="Farm Fresh" data-price="$1.99/lb"
   data-details="None" data-thumbnail="https://circulars.appcard.com/ideal-food-basket/assets/x/im_2.jpg"
href="#item-a1" title="x">
<a class="item"
   data-item-id="a1" data-approved="true" data-name="Boneless Skinless Chicken Breast" data-prefix="Farm Fresh" data-price="$1.99/lb"
href="#item-a1">
<a class="item"
   data-item-id="a2" data-approved="true" data-department="Produce"
   data-name="Green Cabbage" data-prefix="USA" data-price="59¢/lb" data-details="None" data-thumbnail=""
href="#item-a2">
<a class="item"
   data-item-id="a3" data-approved="true" data-department="Dairy"
   data-name="Shredded, Chunk or Sliced Cheese" data-prefix="Kraft" data-price="3/$10"
   data-details="All Varieties, 6-8 oz" data-thumbnail="t3.jpg"
href="#item-a3">
<a class="item"
   data-item-id="a4" data-approved="true" data-department="Deli"
   data-name="Sugardale Hickory Smoked Bacon" data-prefix="Sugardale" data-price="$3.99 ea"
   data-details="12 oz" data-thumbnail="t4.jpg"
href="#item-a4">
<a class="item"
   data-item-id="a5" data-approved="true" data-department="Beverages"
   data-name="Purified Water" data-prefix="Member&#39;s Mark" data-price="3/$11.99"
   data-details="40 Pack, 16.9 oz Bottles" data-thumbnail="t5.jpg"
href="#item-a5">
<a class="item"
   data-item-id="a6" data-approved="true" data-department="Produce"
   data-name="Boniato Batata" data-prefix="Fresh" data-price="$1.29 lb" data-details="" data-thumbnail=""
href="#item-a6">
<a class="item"
   data-item-id="a7" data-approved="false" data-name="Hidden" data-prefix="" data-price="$1.00"
href="#item-a7">
<a class="item"
   data-item-id="a8" data-approved="true" data-name="Mystery Deal" data-prefix="" data-price="See store"
href="#item-a8">
</body></html>"""

PICKER = """
<article class="branch-card" data-branch-id="57253"> <h3><span class="name">Brooklyn #14</span></h3>
 <p class="address"> 1967 Flatbush Ave<br>Brooklyn, NY 11234 </p></article>
<article class="branch-card" data-branch-id="57237"> <h3><span class="name">Brooklyn #3</span></h3>
 <p class="address"> 1871 Rockaway Pkwy<br>Brooklyn, NY 11236 </p></article>
<article class="branch-card" data-branch-id="57240"> <h3><span class="name">Brooklyn #5</span></h3>
 <p class="address"> 840 E New York Ave<br>Brooklyn, NY 11203 </p></article>
<article class="branch-card" data-branch-id="57241"> <h3><span class="name">Brooklyn #6</span></h3>
 <p class="address"> 1086 Brooklyn Ave<br>Brooklyn, NY 11203 </p></article>
<article class="branch-card" data-branch-id="57242"> <h3><span class="name">Brooklyn #7</span></h3>
 <p class="address"> 1410 St Johns Pl<br>Brooklyn, NY 11213 </p></article>
"""


class IdealItems(unittest.TestCase):
    def setUp(self):
        self.items = ideal.parse_items(VIEWER, source_url="https://www.idealfoodbaskets.com/weekly-ad/?b=57237")
        self.by = {i.name: i for i in self.items}

    def test_every_real_deal_once(self):
        self.assertEqual(len(self.items), 6)   # duplicate, unapproved and unpriced ones dropped

    def test_prices_read_like_the_other_stores(self):
        self.assertEqual(self.by["Farm Fresh Boneless Skinless Chicken Breast"].price, "$1.99 /lb")
        self.assertEqual(self.by["Green Cabbage"].price, "59¢ /lb")
        self.assertEqual(self.by["Kraft Shredded, Chunk or Sliced Cheese"].price, "3/$10")
        self.assertEqual(self.by["Sugardale Hickory Smoked Bacon"].price, "$3.99")
        self.assertEqual(self.by["Member's Mark Purified Water"].price, "3/$11.99")
        self.assertEqual(self.by["Fresh Boniato Batata"].price, "$1.29 /lb")

    def test_sizes_go_in_unit(self):
        self.assertEqual(self.by["Kraft Shredded, Chunk or Sliced Cheese"].unit, "6-8 oz")
        self.assertEqual(self.by["Sugardale Hickory Smoked Bacon"].unit, "12 oz")
        self.assertEqual(self.by["Member's Mark Purified Water"].unit, "40 Pack, 16.9 oz")
        self.assertIsNone(self.by["Green Cabbage"].unit)

    def test_brand_once_and_no_country(self):
        self.assertIn("Sugardale Hickory Smoked Bacon", self.by)      # not "Sugardale Sugardale …"
        self.assertIn("Green Cabbage", self.by)                       # not "USA Green Cabbage"

    def test_dates_pictures_and_link(self):
        bacon = self.by["Sugardale Hickory Smoked Bacon"]
        self.assertEqual((bacon.valid_from, bacon.valid_to), ("2026-12-04", "2026-12-10"))
        self.assertEqual(bacon.image_url, "t4.jpg")
        self.assertIsNone(self.by["Green Cabbage"].image_url)
        self.assertTrue(bacon.source_url.endswith("?b=57237"))

    def test_category_falls_back_to_the_department(self):
        self.assertEqual(self.by["Green Cabbage"].category, "Produce")


class IdealBranches(unittest.TestCase):
    def setUp(self):
        self.branches = ideal.parse_branches(PICKER)

    def test_picker_lists_branches_with_addresses(self):
        self.assertEqual(self.branches[1], ("57237", "1871 Rockaway Pkwy, Brooklyn, NY 11236"))

    def test_matches_by_number_and_street(self):
        pick = lambda a: ideal.pick_branch(self.branches, a)  # noqa: E731
        self.assertEqual(pick("1871 Rockaway Parkway 11236"), "57237")        # OSM style
        self.assertEqual(pick("1871 Rockaway Parkway, Brooklyn, NY 11236"), "57237")
        self.assertEqual(pick("840 East New York Avenue 11203"), "57240")
        self.assertEqual(pick("1086 Brooklyn Avenue 11203"), "57241")
        self.assertEqual(pick("1410 Saint Johns Place 11213"), "57242")
        self.assertIsNone(pick("1872 Rockaway Parkway 11236"))
        self.assertIsNone(pick("4806 Church Avenue 11203"))
        self.assertIsNone(pick(None))

    def test_matches_ideal_stores_only(self):
        a = ideal.IdealAdapter()
        self.assertTrue(a.matches(Store(id="x", name="Ideal Food Basket", lat=0, lon=0)))
        self.assertFalse(a.matches(Store(id="x", name="Ideal Deli", lat=0, lon=0)))


def run(coro):
    return asyncio.run(coro)


class StoreSearch(unittest.TestCase):
    def setUp(self):
        self._one = locator._overpass_one
        try:
            locator.STORES_CACHE.unlink()
        except FileNotFoundError:
            pass

    def tearDown(self):
        locator._overpass_one = self._one

    def test_first_good_mirror_wins(self):
        async def fake(url, query):
            if "slow" in url:
                await asyncio.sleep(5)
                return {"elements": [{"id": "slow"}]}
            if "broken" in url:
                raise ValueError("not json")
            await asyncio.sleep(0.05)
            return {"elements": [{"id": "fast"}]}
        locator._overpass_one = fake
        t = time.time()
        data = run(locator._overpass_fetch("q", ["https://slow", "https://broken", "https://fast"]))
        self.assertEqual(data["elements"][0]["id"], "fast")
        self.assertLess(time.time() - t, 2)

    def test_all_mirrors_failing_raises(self):
        async def fake(url, query):
            raise ValueError("busy")
        locator._overpass_one = fake
        with self.assertRaises(RuntimeError):
            run(locator._overpass_fetch("q", ["https://a", "https://b"]))

    def test_saved_list_is_reused_and_outlives_failures(self):
        calls = []

        async def ok(url, query):
            calls.append(url)
            return {"elements": [{"id": 1}]}
        locator._overpass_one = ok
        self.assertEqual(run(locator._osm_cached("k", "q"))["elements"], [{"id": 1}])
        n = len(calls)
        self.assertEqual(run(locator._osm_cached("k", "q"))["elements"], [{"id": 1}])
        self.assertEqual(len(calls), n, "a fresh saved list is used without asking Overpass")

        saved = json.loads(locator.STORES_CACHE.read_text())
        saved["k"]["at"] -= locator.STORES_FRESH_S + 60      # a week and a minute old
        locator.STORES_CACHE.write_text(json.dumps(saved))

        async def down(url, query):
            raise ValueError("at capacity")
        locator._overpass_one = down
        self.assertEqual(run(locator._osm_cached("k", "q"))["elements"], [{"id": 1}])
        with self.assertRaises(RuntimeError):
            run(locator._osm_cached("other-area", "q"))


class OneFlyerPerChain(unittest.TestCase):
    def test_flipp_chains_share_a_key(self):
        from backend.app.main import _source_key
        from backend.app.adapters.flipp import FlippAdapter
        from backend.app.adapters.keyfood import KeyFoodAdapter
        f = FlippAdapter()
        key = lambda name, brand=None: _source_key(f, Store(id="x", name=name, brand=brand, lat=0, lon=0))  # noqa: E731
        self.assertEqual(key("C-Town"), key("CTown Super Market & Deli"))
        self.assertEqual(key("Fine Fare"), key("Fine Fare Supermarkets"))
        self.assertEqual(key("Food Bazaar Supermarket"), key("Food Bazaar"))
        self.assertNotEqual(key("C-Town"), key("Bravo"))
        self.assertEqual(_source_key(KeyFoodAdapter(), Store(id="x", name="Key Food", lat=0, lon=0)), "keyfood-unknown")


class HandAddedStores(unittest.TestCase):
    def test_osm_copy_gets_the_hand_added_code(self):
        osm = {"elements": [{"type": "node", "id": 9763149552, "lat": 40.6624166, "lon": -73.9349757,
                             "tags": {"name": "Ideal Food Basket", "shop": "supermarket",
                                      "addr:housenumber": "840", "addr:street": "East New York Avenue"}}]}

        async def fake_osm(key, query):
            return osm

        async def no_shoprite(lat, lon, radius):
            return []
        orig = (locator._osm_cached, locator._shoprite_stores_near)
        locator._osm_cached, locator._shoprite_stores_near = fake_osm, no_shoprite
        try:
            stores = run(locator.find_stores_near(40.6390, -73.9013, 6000))
        finally:
            locator._osm_cached, locator._shoprite_stores_near = orig
        ideals = [s for s in stores if s.name == "Ideal Food Basket"]
        self.assertEqual(len(ideals), 1)
        self.assertEqual((ideals[0].id, ideals[0].ref), ("n9763149552", "57240"))
        self.assertIn("manual:keyfood-1804-ralph", [s.id for s in stores])


class SavedStores(unittest.TestCase):
    """The rescan reads the stores saved in the sheet, with no map search."""

    def test_street_key(self):
        self.assertEqual(locator.street_key("2066 Rockaway Parkway, Brooklyn, NY, 11236-5602"), ("2066", "rockaway"))
        self.assertEqual(locator.street_key("1958-66 Ralph Avenue, Flatlands Shopping Center"), ("1958", "ralph"))
        self.assertEqual(locator.street_key("840 East New York Avenue, Brooklyn, NY, 11203"), ("840", "new"))
        self.assertIsNone(locator.street_key(""))

    def test_rows_to_saved_stores(self):
        from backend.app import rescan
        rows = [["store_name", "store_url", "workspace_id", "address"],
                ["ShopRite", "", "ws1", "590 Gateway Drive, Brooklyn, NY 11239"],
                ["Other pantry's store", "", "ws2", "1 Main St"],
                ["shoprite", "", "ws1", "dup"],
                ["", "", "ws1", "no name"],
                ["Ideal Food Basket", "", "", "840 East New York Avenue, Brooklyn, NY, 11203"]]
        self.assertEqual(rescan.saved_stores(rows, "ws1"), [
            {"store_name": "ShopRite", "address": "590 Gateway Drive, Brooklyn, NY 11239"},
            {"store_name": "Ideal Food Basket", "address": "840 East New York Avenue, Brooklyn, NY, 11203"}])
        self.assertEqual(rescan.saved_stores({"error": "x"}, "ws1"), [])

    def test_hand_added_store_gives_position_and_code(self):
        s = run(locator.saved_store("ShopRite", "590 Gateway Drive, Brooklyn, NY 11239", "11236"))
        self.assertEqual((s.name, s.ref, s.id), ("ShopRite", "289", "saved:ShopRite"))
        s = run(locator.saved_store("Ideal Food Basket", "840 East New York Avenue, Brooklyn, NY, 11203", "11236"))
        self.assertEqual(s.ref, "57240")

    def test_other_addresses_are_looked_up_once_and_kept(self):
        calls = []

        async def fake_geocode(q):
            calls.append(q)
            return (40.64, -73.90)
        orig = locator.geocode
        locator.geocode = fake_geocode
        try:
            try:
                locator.SAVED_PLACES.unlink()
            except FileNotFoundError:
                pass
            a = "2066 Rockaway Parkway, Brooklyn, NY, 11236-5602"
            s = run(locator.saved_store("Key Food", a, "11236"))
            self.assertEqual((s.lat, s.lon, s.address, s.ref), (40.64, -73.90, a, None))
            run(locator.saved_store("Key Food", a, "11236"))
            self.assertEqual(calls, [a], "the second time comes from saved_places.json")
        finally:
            locator.geocode = orig

    def test_rescan_reads_each_saved_store_once_per_flyer(self):
        from backend.app import main
        fetched = []

        async def fake_items(adapter, store, zip_code, fresh=False):
            fetched.append((adapter.name, store.name))
            from backend.app.models import CircularItem
            return [CircularItem(name="Milk", price="$3.99")]

        async def fake_geocode(q):
            return (40.64, -73.90)
        orig = (main._fetch_items_cached, locator.geocode)
        main._fetch_items_cached, locator.geocode = fake_items, fake_geocode
        try:
            saved = [{"store_name": "ShopRite", "address": "590 Gateway Drive, Brooklyn, NY 11239"},
                     {"store_name": "Food Town", "address": "1958-66 Ralph Avenue, Brooklyn, NY 11234"},
                     {"store_name": "Foodtown", "address": "4920 Avenue N, Brooklyn, NY 11234"},
                     {"store_name": "Metrpolitan Citymarket", "address": "1142 Bedford Avenue, 11216"}]
            circs = run(main._rescan_fetch_all(saved, "11236"))
        finally:
            main._fetch_items_cached, locator.geocode = orig
        self.assertEqual([c.store_name for c in circs], ["ShopRite", "Food Town", "Foodtown"])
        self.assertEqual(fetched, [("shoprite", "ShopRite"), ("flipp", "Food Town")])


class KeyFoodStores(unittest.TestCase):
    """Each Key Food has its own sale, so the store number has to be the saved store's."""

    def number(self, address, lat=40.64, lon=-73.90, name="Key Food"):
        from backend.app.adapters.keyfood import store_number
        return store_number(Store(id="x", name=name, lat=lat, lon=lon, address=address))

    def test_number_comes_from_the_address(self):
        self.assertEqual(self.number("2066 Rockaway Parkway, Brooklyn, NY, 11236-5602", 40.6324994, -73.8890433), "1368")
        self.assertEqual(self.number("5101 Avenue N, Brooklyn, NY, 11234-3807"), "1460")
        # The map says 11234, Key Food says 11236: same street number, same spot.
        self.assertEqual(self.number("1804 Ralph Avenue, Brooklyn, NY 11234", 40.633112, -73.919042), "2641")

    def test_position_when_the_address_is_missing(self):
        self.assertEqual(self.number(None, 40.6324, -73.8891), "1368")

    def test_unknown_stores_get_no_number(self):
        # Not another store's (the old fallback, 2118, is Gitto Farmers Market).
        self.assertIsNone(self.number("1 Nowhere Street, Albany, NY 12207", 42.65, -73.75))
        self.assertIsNone(self.number(None, 40.643195, -73.915316), "beside Gitto Farmers Market, not a Key Food")

    def test_each_store_is_cached_apart(self):
        from backend.app import main
        from backend.app.adapters import registry
        keys = set()
        for a in ("2066 Rockaway Parkway, Brooklyn, NY 11236", "1804 Ralph Avenue, Brooklyn, NY 11236"):
            s = Store(id="x", name="Key Food", lat=40.6331, lon=-73.9190, address=a)
            keys.add(main._source_key(registry.find_for(s), s))
        self.assertEqual(keys, {"keyfood-1368", "keyfood-2641"})


class StrayPantryRows(unittest.TestCase):
    """A phone that hasn't loaded the pantry list marks rows with a made-up pantry."""

    def test_rows_marked_with_an_unknown_pantry_are_ours(self):
        from backend.app import rescan
        rows = [["store_name", "workspace_id", "address"],
                ["ShopRite", "kim_s_pantry_0001", "590 Gateway Drive"], ["C-Town", "ws2", ""], ["Aldi", "ws1", ""]]
        names = lambda known: [s["store_name"] for s in rescan.saved_stores(rows, "ws1", known)]
        self.assertEqual(names({"ws1", "ws2"}), ["ShopRite", "Aldi"])
        self.assertEqual(names(None), ["Aldi"], "list unreadable: only rows marked as ours")


if __name__ == "__main__":
    unittest.main()
