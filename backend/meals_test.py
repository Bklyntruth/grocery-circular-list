"""The meal rules shared with Power Tracker and Pantry Portal: runs the same
meals_cases.json as portal-hub/tests/sharedMeals.test.js, so P³ ranks,
matches and reads recipes exactly like the apps do.
Run: python -m backend.meals_test"""
import json
import unittest
from pathlib import Path

from backend.app import meals

CASES = json.loads((Path(__file__).with_name("meals_cases.json")).read_text(encoding="utf-8"))


def rank_summary(c):
    saved = meals.saved_recipes(c["saved_rows"], "w1")
    out = []
    for r in meals.rank_recipes(meals.RECIPES + saved, c["inventory"], c["deals"]):
        out.append({"id": r["id"], "ready": r["ready"], "have": r["have_essential"], "need": r["need_essential"],
                    "missing": [p["label"] for p in r["missing"]],
                    "deals": {p["label"]: "%s at %s" % (p["deal"]["price"], p["deal"]["store"]) for p in r["parts"] if p["deal"]}})
    return out


class SharedCases(unittest.TestCase):
    def test_is_the_food(self):
        for product, keyword, want in CASES["is_the_food"]:
            self.assertEqual(meals.is_the_food(product, keyword), want, "%s / %s" % (product, keyword))

    def test_cheapest_deal(self):
        for c in CASES["cheapest_deal"]:
            d = meals.cheapest_deal(c["ingredient"], c["deals"])
            self.assertEqual("%s at %s" % (d["price"], d["store"]) if d else None, c["want"], c["why"])

    def test_words_choices_basics_prices(self):
        for s, want in CASES["key"]:
            self.assertEqual(meals.key(s), want, s)
        for s, want in CASES["choices"]:
            self.assertEqual(meals.choices(s), want, s)
        for s, want in CASES["basic"]:
            self.assertEqual(meals.is_basic(s), want, s)
        for s, want in CASES["price_each"]:
            got = meals.price_each(s)
            if want is None:
                self.assertIsNone(got, s)
            else:
                self.assertAlmostEqual(got, want, places=9, msg=s)

    def test_food_in_stock_and_live_deals(self):
        for category, want in CASES["pantry_food"]:
            self.assertEqual(meals.is_pantry_food(category), want, category)
        c = CASES["live_deals"]
        self.assertEqual([d["name"] for d in meals.live_deals(c["deals"], c["today"])], c["expect"])

    def test_clean_recipe(self):
        for c in CASES["clean_recipe"]:
            self.assertEqual(meals.clean_recipe(c["raw"]), c["expect"], json.dumps(c["raw"])[:60])

    def test_saved_round_trip(self):
        r = meals.clean_recipe(CASES["clean_recipe"][0]["raw"])
        back = meals.saved_recipe(meals.recipe_row(r, "w1", "photo", "Peyton"))
        self.assertEqual(back["name"], r["name"])
        self.assertEqual(back["ingredients"], r["ingredients"])
        self.assertEqual(back["steps"], r["steps"])
        self.assertTrue(back["saved"] and back["id"].startswith("saved_"))

    def test_ranking_matches_power_tracker(self):
        got = rank_summary(CASES["rank"])
        want = CASES["rank"]["expect"]
        # JSON numbers: JS writes 2.5 and 2 alike; compare as data.
        self.assertEqual(json.loads(json.dumps(got)), want)

    def test_missing_to_buy(self):
        ranked = meals.rank_recipes(meals.RECIPES, CASES["rank"]["inventory"], CASES["rank"]["deals"])
        fajitas = next(r for r in ranked if r["id"] == "chicken_fajitas")
        self.assertEqual(meals.missing_to_buy(fajitas), [
            {"name": "Chicken breast", "qty": 1, "store": "C-Town", "price": "$1.99/lb"},
            {"name": "Peppers", "qty": 1}])


class FoodRules(unittest.TestCase):
    def test_hub_settings_to_rules(self):
        self.assertEqual(meals.avoid_list({"dietLevel": "vegetarian", "avoid": ["pork", "nope"]}),
                         ["meat", "fish", "shellfish", "unclean_fish", "pork"])
        self.assertEqual(meals.avoid_list({}), [])

    def test_conflicts_like_power_tracker(self):
        adventist = ["shellfish", "pork", "unclean_fish", "alcohol"]
        for ok in ["Turkey bacon", "Salmon, baked", "Chicken sausage", "Root beer", "Red wine vinegar dressing"]:
            self.assertEqual(meals.conflicts(ok, adventist), [], ok)
        for food, why in [["Fried catfish", "unclean_fish"], ["Ham & cheese", "pork"], ["Shrimp fried rice", "shellfish"]]:
            self.assertEqual(meals.conflicts(food, adventist), [why], food)
        self.assertEqual(meals.conflicts("Eggplant parmesan", ["eggs"]), [])

    def test_recipes_follow_the_rules(self):
        vegan = [r["id"] for r in meals.allowed_recipes(meals.RECIPES, meals.LEVELS["vegan"])]
        self.assertEqual(vegan, ["tofu_stirfry", "tofu_scramble", "lentil_curry", "bean_bowl", "veggie_burger",
                                 "chickpea_wrap", "pasta_pantry_sauce", "pb_oats", "bean_tacos"])
        self.assertEqual(meals.recipe_fit(next(r for r in meals.RECIPES if r["id"] == "bean_bowl"),
                                          meals.LEVELS["vegan"])["leave_out"], ["Cheese"])
        self.assertEqual([r["id"] for r in meals.RECIPES if r["id"] not in
                          [x["id"] for x in meals.allowed_recipes(meals.RECIPES, ["shellfish"])]], ["shrimp_pasta"])




class StoreDeals(unittest.TestCase):
    """One item's price at every store: what P³ shows for "what are the
    prices for each at the cheapest stores"."""
    DEALS = [{"store": "C-Town", "name": "Yellow Onions 3 lb bag", "price": "$2.99"},
             {"store": "Foodway", "name": "Onions", "price": "0.79", "per": "lb"},
             {"store": "C-Town", "name": "Spanish Onions", "price": "0.99", "per": "lb"},
             {"store": "Key Food", "name": "French Onion Dip", "price": "2/$5"},     # made with onion, not onions
             {"store": "ShopRite", "name": "Red Onions", "price": "1.49"},
             {"store": "Key Food", "name": "Onion Rings", "price": "", "per": ""}]   # no price: can't compare

    def test_cheapest_at_each_store_first_is_the_cheapest_deal(self):
        onion = {"label": "Onion", "keywords": ["onion"]}
        got = meals.store_deals(onion, self.DEALS)
        self.assertEqual([(d["store"], d["price"]) for d in got],
                         [("Foodway", "0.79"), ("C-Town", "0.99"), ("ShopRite", "1.49")])
        self.assertEqual(got[0]["name"], meals.cheapest_deal(onion, self.DEALS)["name"])
        self.assertEqual(meals.store_deals({"label": "Saffron"}, self.DEALS), [])
        self.assertEqual(len(meals.store_deals(onion, self.DEALS, most=2)), 2)

    def test_rank_recipes_keeps_every_store(self):
        r = {"id": "x", "name": "Soup", "ingredients": [{"label": "Onion", "essential": True, "keywords": ["onion"]}]}
        part = meals.rank_recipes([r], [], self.DEALS)[0]["parts"][0]
        self.assertEqual(part["deal"]["store"], "Foodway")
        self.assertEqual([d["store"] for d in part["deals"]], ["Foodway", "C-Town", "ShopRite"])
        had = meals.rank_recipes([r], [{"name": "Onions", "quantity": 2}], self.DEALS)[0]["parts"][0]
        self.assertEqual((had["deal"], had["deals"]), (None, []))

if __name__ == "__main__":
    unittest.main(verbosity=1)
