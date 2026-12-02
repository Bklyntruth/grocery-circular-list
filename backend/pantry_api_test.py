"""Unit tests for the read-only /api/pantry endpoints (run:
python -m backend.pantry_api_test from the repo root).
Tests the pure-data helpers so no real HTTP or Google Sheets round trip
is needed."""
import unittest

from backend.app.pantry_view import low_text as _pantry_low_text
from backend.app.pantry_view import deals_text as _pantry_deals_text
from backend.app.pantry_view import find_text as _pantry_find_text
from backend.app.pantry_view import _price_cents


def p(pid, name, minq):
    return {"ProductID": pid, "name": name, "min_quantity": minq}


def inv(pid, qty):
    return {"ProductID": pid, "Current Quantity": qty}


def deal(store, valid_to, name="", price=""):
    return {"store_name": store, "valid_to": valid_to, "product_name": name, "price": price}


class LowStock(unittest.TestCase):
    """Pantry Portal's stock rule (src/lib/stockLevel.js): low is 1 up to the
    restock level; 0 with a level is out; 0 with none is a library item."""

    def test_low_is_what_you_still_have_at_or_under_its_level(self):
        products = [p("1", "Peanut Butter", 2), p("2", "Oats", 3), p("3", "Rice", 5),
                    p("4", "No Threshold Item", 0)]
        inventory = [inv("1", 0), inv("2", 3), inv("3", 10), inv("4", 0)]
        out = _pantry_low_text(products, inventory)
        self.assertIn("1 item running low:", out)
        self.assertIn("Oats (3 left)", out)
        self.assertNotIn("Peanut Butter", out, "0 on hand is out, not low")
        self.assertIn("Also 1 out of stock.", out)
        self.assertNotIn("Rice", out)
        self.assertNotIn("No Threshold Item", out)

    def test_no_level_set_counts_as_low_at_one(self):
        """Older imports wrote -1 for the level: the app treats that as none,
        and an item with none is low when you're down to the last one."""
        out = _pantry_low_text([p("1", "Brown Rice Pilaf", -2), p("2", "Couscous", -2)], [inv("1", 1), inv("2", 2)])
        self.assertIn("Brown Rice Pilaf (1 left)", out)
        self.assertNotIn("Couscous", out)

    def test_catalog_entries_with_no_inventory_row_are_ignored(self):
        products = [p(str(i), f"Item {i:03d}", 1) for i in range(440)]
        out = _pantry_low_text(products, [inv("5", 1), inv("6", 1)])
        self.assertIn("2 items running low", out)
        self.assertNotIn("Item 000", out, "pid 0 is not in Inventory, so not reported")

    def test_empty_when_everything_is_above(self):
        self.assertEqual(_pantry_low_text([p("1", "Oats", 2)], [inv("1", 10)]), "Nothing is running low right now.")

    def test_sorted_alphabetically(self):
        products = [dict(p("1", "Zebra Bars", 1), Category="Mixed"), dict(p("2", "Apples", 1), Category="Mixed"),
                    dict(p("3", "milk", 1), Category="Mixed")]
        out = _pantry_low_text(products, [inv("1", 1), inv("2", 1), inv("3", 1)])
        self.assertTrue(out.index("Apples") < out.index("milk") < out.index("Zebra Bars"))

    def test_bad_numbers_are_ignored_quietly(self):
        out = _pantry_low_text([p("1", "Oats", "not a number"), p("2", "Flour", 2)], [inv("1", "junk"), inv("2", 1)])
        self.assertIn("Flour", out)
        self.assertNotIn("Oats", out)

    def test_long_list_is_truncated_with_a_count(self):
        products = [p(str(i), f"Item {i:03d}", 1) for i in range(60)]
        out = _pantry_low_text(products, [inv(str(i), 1) for i in range(60)], limit=10)
        self.assertIn("60 items running low", out)
        self.assertIn("... and 50 more", out)
        self.assertEqual(out.split("\n")[1].count(" left)"), 10)

    def test_grouped_by_category_biggest_first(self):
        products = [dict(p("1", "Milk", 1), Category="Dairy & Eggs"), dict(p("2", "Eggs", 12), Category="Dairy & Eggs"),
                    dict(p("3", "Jasmine Rice", 2), Category="Food"), dict(p("4", "Laundry Pods", 1), Category="Laundry Care")]
        out = _pantry_low_text(products, [inv("1", 1), inv("2", 3), inv("3", 1), inv("4", 1)])
        lines = out.split("\n")
        self.assertEqual(lines[0], "4 items running low:")
        self.assertEqual(lines[1], "Dairy & Eggs (2): Eggs (3 left), Milk (1 left)")
        self.assertIn("Pantry (1): Jasmine Rice (1 left)", lines, "'Food' is sorted by name")
        self.assertIn("Household (1): Laundry Pods (1 left)", lines, "Laundry Care is Household")


class Categories(unittest.TestCase):
    def test_each_category_with_its_low_items_low_ones_first(self):
        from backend.app.pantry_view import categories_text
        products = [dict(p("1", "Milk", 1), Category="Dairy & Eggs"), dict(p("2", "Cheese", 1), Category="Dairy & Eggs"),
                    dict(p("3", "Apples", 2), Category="Produce"), dict(p("9", "Catalog only", 1), Category="Frozen"),
                    dict(p("8", "Sei Bella Cream", 1), Category="Sei Bella")]
        out = categories_text(products, [inv("1", 1), inv("2", 4), inv("3", 5), inv("8", 0)])
        lines = out.split("\n")
        self.assertEqual(lines[0], "Pantry by category: 3 items in stock, 1 running low.")
        self.assertEqual(lines[1], "Dairy & Eggs: 2 items, 1 low: Milk")
        self.assertEqual(lines[2], "Produce: 1 item, none low")
        self.assertEqual(lines[3], "Also 1 out of stock.")
        self.assertNotIn("Frozen", out, "a catalog entry with no stock row isn't in the pantry")
        self.assertNotIn("Sei Bella", out, "a category with nothing in stock gets no line")

    def test_tidies_the_sheets_categories(self):
        from backend.app.pantry_view import pantry_category
        self.assertEqual(pantry_category({"Category": "Beverages And Beverages", "name": "x"}), "Beverages")
        self.assertEqual(pantry_category({"Category": "Food", "name": "Garlic Powder"}), "Pantry")
        self.assertEqual(pantry_category({"Category": "Food", "name": "Mystery Thing"}), "Food")
        self.assertEqual(pantry_category({"Category": "", "name": "Mystery Thing"}), "Other")

    def test_empty(self):
        from backend.app.pantry_view import categories_text
        self.assertEqual(categories_text([], []), "The pantry has nothing in stock yet.")


class DealSections(unittest.TestCase):
    def test_brands_beat_food_words(self):
        from backend.app.pantry_view import name_category
        self.assertEqual(name_category("Gerber 2nd Foods Apple Sweet Potato Pouch 3.50 Oz"), "Baby")
        self.assertEqual(name_category("Bounty 6 Double Full Sheet (6=12) Roll"), "Household")
        self.assertEqual(name_category("Old Spice Pure Sport Deo Twin 6 Oz"), "Personal Care")
        self.assertEqual(name_category("Mac & Cheese Macaroni Cheese 5pk"), "Pantry")
        self.assertNotEqual(name_category("Planters Salted Cocktail Peanuts"), "Pantry", "'salted' is not 'salt'")
        self.assertEqual(name_category("Chicken Drumsticks"), "Meat")
        self.assertEqual(name_category("Bowl & Basket Butter 1-lb. pkg."), "Dairy & Eggs", "butter isn't 'butt'")
        self.assertEqual(name_category("HAMPTON FARMS PEANUTS"), "Snacks", "Hampton isn't 'ham'")
        self.assertEqual(name_category("Buttermilk Pancake & Waffle Mix"), "Pantry")
        self.assertEqual(name_category("Avocado Oil"), "Pantry")
        self.assertEqual(name_category("Pink lemonade drink mix"), "Beverages")
        self.assertEqual(name_category("Tetley Tea Bags British Blend"), "Coffee & Tea")
        self.assertEqual(name_category("Folgers Classic Roast Ground Coffee"), "Coffee & Tea")
        self.assertEqual(name_category("Arizona Green Tea 23 Oz"), "Beverages", "bottled tea is a drink")
        self.assertEqual(name_category("Lipton Iced Tea"), "Beverages")
        self.assertEqual(name_category("Gallon Zipper Bags"), "Household")
        self.assertEqual(name_category("Bananas"), "Produce")


class OneStore(unittest.TestCase):
    today = "2026-11-30"

    def deals(self):
        return [deal("Key Food", "2026-12-04", "Chicken Drumsticks", "$1.49"),
                deal("Key Food", "2026-12-04", "Pork Chops", "$2.99"),
                deal("Key Food", "2026-12-04", "Bananas", "$0.59"),
                deal("Key Food", "2026-11-20", "Old Steak", "$5.99"),
                deal("C-Town", "2026-12-04", "Chicken Wings", "$1.99"),
                deal("ShopRite", "2026-12-06", "Ground Beef", "$3.49")]

    def test_a_store_by_section_cheapest_first(self):
        from backend.app.pantry_view import store_text
        out = store_text(self.deals(), self.today, "Key food deals")
        self.assertTrue(out.startswith("Key Food: 3 live deals through Fri Dec 4, by section:"), out)
        self.assertIn("Meat (2): Chicken Drumsticks $1.49; Pork Chops $2.99", out)
        self.assertIn("Produce (1): Bananas $0.59", out)
        self.assertNotIn("Old Steak", out, "ended deals are gone")
        self.assertNotIn("C-Town", out)

    def test_names_said_loosely(self):
        from backend.app.pantry_view import stores_named
        names = ["C-Town", "Key Food", "ShopRite", "Foodway"]
        self.assertEqual(stores_named("keyfood circular", names), ["Key Food"])
        self.assertEqual(stores_named("what's on sale at c town", names), ["C-Town"])
        self.assertEqual(stores_named("shop right deals", names), ["ShopRite"])
        self.assertEqual(stores_named("any deals", names), [])

    def test_tea_is_a_section(self):
        from backend.app.pantry_view import category_named
        self.assertEqual(category_named("key food tea"), "Coffee & Tea")

    def test_one_section_of_one_store(self):
        from backend.app.pantry_view import store_text
        out = store_text(self.deals(), self.today, "key food meat")
        self.assertEqual(out.split("\n")[0], "Key Food: 2 meat deals through Fri Dec 4:")
        self.assertNotIn("Bananas", out)

    def test_a_section_across_stores(self):
        from backend.app.pantry_view import store_text
        out = store_text(self.deals(), self.today, "meat deals")
        self.assertTrue(out.startswith("4 meat deals across the stores, cheapest first:"), out)
        self.assertLess(out.index("Drumsticks"), out.index("Wings"))
        self.assertIn("Ground Beef $3.49 at ShopRite", out)

    def test_no_store_named_lists_the_stores(self):
        from backend.app.pantry_view import store_text
        out = store_text(self.deals(), self.today, "")
        self.assertIn("deals live across 3 stores", out)
        self.assertIn("Say a store for its deals", out)


class Weekly(unittest.TestCase):
    def test_lock_screen_sized_with_stores_and_low_by_category(self):
        from backend.app.pantry_view import week_summary
        products = [dict(p(str(i), f"Thing {i}", 1), category=c)
                    for i, c in enumerate(["Dairy & Eggs"] * 3 + ["Pantry"] * 2 + ["Household", "Frozen", "Snacks",
                                                                                       "Deli", "Bakery", "Seafood"])]
        inventory = [inv(str(i), 1) for i in range(len(products))]
        deals = [deal("ShopRite", "2026-12-06", f"Item {i}", "$1") for i in range(393)] + \
                [deal("Key Food", "2026-12-04", f"Item {i}", "$1") for i in range(61)]
        w = week_summary(products, inventory, deals, "2026-11-30")
        self.assertEqual(w["title"], "This week's circulars: 454 deals")
        self.assertTrue(w["body"].startswith("ShopRite 393, Key Food 61. 11 low: Dairy & Eggs (Thing 0, Thing 1 +1)"), w["body"])
        self.assertLessEqual(len(w["body"]), 230)
        self.assertTrue(w["body"].endswith("more.") or w["body"].endswith(")."), w["body"])
        self.assertIn("Pantry by category", w["text"])

    def test_nothing_low(self):
        from backend.app.pantry_view import week_summary
        w = week_summary([], [], [deal("C-Town", "", "Milk", "$3")], "2026-11-30")
        self.assertEqual(w["body"], "C-Town 1. Nothing in the pantry is low.")


class LiveDeals(unittest.TestCase):
    def test_counts_live_deals_per_store(self):
        today = "2026-11-18"
        deals = [deal("ShopRite", "2026-11-22"), deal("ShopRite", "2026-11-22"),
                 deal("C-Town", "2026-11-22"), deal("Key Food", "2026-11-18"),
                 deal("Key Food", "2026-11-17")]  # expired (one day ago)
        out = _pantry_deals_text(deals, today)
        self.assertIn("4 deals live across 3 stores:", out)
        self.assertIn("2  ShopRite", out)
        self.assertIn("1  C-Town", out)
        self.assertIn("1  Key Food", out)

    def test_deal_with_no_end_date_counts_as_live(self):
        out = _pantry_deals_text([deal("Foodway", "")], "2026-11-18")
        self.assertIn("1 deal live across 1 store", out)

    def test_nothing_live(self):
        out = _pantry_deals_text([deal("ShopRite", "2026-10-01")], "2026-11-18")
        self.assertEqual(out, "No live circular deals right now — try a rescan.")

    def test_a_deal_without_a_store_is_dropped(self):
        self.assertEqual(_pantry_deals_text([deal("", "2026-12-01")], "2026-11-18"),
                         "No live circular deals right now — try a rescan.")


class PriceParsing(unittest.TestCase):
    def test_reads_common_shapes(self):
        self.assertEqual(_price_cents("$2.99"), 299)
        self.assertEqual(_price_cents("2.99"), 299)
        self.assertEqual(_price_cents("2/$5"), 250)
        self.assertEqual(_price_cents("3 for $5"), 167)
        self.assertEqual(_price_cents("10/$10"), 100)

    def test_junk_sorts_last(self):
        self.assertEqual(_price_cents(""), 10 ** 9)
        self.assertEqual(_price_cents("call for price"), 10 ** 9)
        self.assertEqual(_price_cents(None), 10 ** 9)


class FindDeals(unittest.TestCase):
    TODAY = "2026-11-18"
    DEALS = [
        deal("ShopRite", "2026-11-22", "Bumble Bee Tuna Chunk Light 5oz", "$1.29"),
        deal("C-Town",   "2026-11-22", "Chicken of the Sea Tuna 5oz",     "4/$5"),
        deal("Key Food", "2026-11-22", "StarKist Tuna 5oz",                "$1.49"),
        deal("Foodway",  "2026-11-22", "Cheetos Crunchy 8.5oz",            "$3.99"),
        deal("ShopRite", "2026-11-22", "Coca-Cola 12pk",                   "2/$10"),
        deal("C-Town",   "2026-11-22", "Coca-Cola 12pk cans",              "$4.99"),
        deal("Key Food", "2026-11-17", "Pepsi 12pk",                       "$5.99"),  # expired
    ]

    def test_finds_matching_deals_cheapest_first(self):
        out = _pantry_find_text(self.DEALS, self.TODAY, "tuna")
        self.assertIn("Best price for tuna: 4/$5 at C-Town", out)
        lines = [l for l in out.splitlines() if l.startswith("  ")]
        self.assertEqual(len(lines), 3, "three live tuna deals")
        # First listed row is the cheapest.
        self.assertIn("C-Town", lines[0])
        self.assertIn("ShopRite", lines[1])
        self.assertIn("Key Food", lines[2])

    def test_parses_multi_for_prices(self):
        out = _pantry_find_text(self.DEALS, self.TODAY, "coca-cola")
        # 2/$10 = $5.00; $4.99 < $5.00, so C-Town wins.
        self.assertIn("Best price for coca-cola: $4.99 at C-Town", out)

    def test_expired_deals_dropped(self):
        out = _pantry_find_text(self.DEALS, self.TODAY, "pepsi")
        self.assertIn("No live deals found", out)

    def test_no_query_returns_cheapest_live_overall(self):
        """A tap on the button without typing: show what's cheap this week,
        not an error. P³'s shortlist taps don't fill tool params."""
        for q in ("", "a b"):
            out = _pantry_find_text(self.DEALS, self.TODAY, q)
            self.assertIn("Cheapest", out, q)
            self.assertIn("say \"any deals on tuna?\"", out, q)
            # Still sorted cheapest first; tuna 4/$5 beats Coca-Cola $4.99.
            lines = [l for l in out.splitlines() if l.startswith("  ")]
            self.assertIn("C-Town", lines[0])
            self.assertIn("Chicken of the Sea Tuna", lines[0])

    def test_nothing_found_says_so(self):
        out = _pantry_find_text(self.DEALS, self.TODAY, "kumquat")
        self.assertIn("No live deals found for 'kumquat'", out)

    def test_long_result_is_truncated(self):
        many = [deal("Store%d" % i, "2026-12-01", "Tuna %d" % i, "$%d.00" % (i + 1))
                for i in range(20)]
        out = _pantry_find_text(many, self.TODAY, "tuna", limit=5)
        self.assertIn("... and 15 more", out)


if __name__ == "__main__":
    unittest.main(verbosity=1)
