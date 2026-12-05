"""Tests for cooking from the pantry, for P³ (run: python -m backend.food_test
from the repo root). The meal rules themselves are tested in meals_test.py
(shared with Power Tracker); these run the endpoints against a fake pantry
sheet, a fake Hub and a fake AI, so nothing touches Google or Groq."""
import asyncio
import json
import types
import unittest

import httpx

from backend.app import ai, food

PRODUCTS = [
    {"ProductID": "p1", "name": "Couscous Mix Roasted Garlic & Olive Oil", "Category": "Pantry", "min_quantity": 1},
    {"ProductID": "p2", "name": "Chunk Light Tuna", "Category": "Seafood", "min_quantity": 2},
    {"ProductID": "p3", "name": "Long Grain White Rice", "Category": "Food", "min_quantity": 1},
    {"ProductID": "p4", "name": "Ground Cinnamon", "Category": "Pantry", "min_quantity": 0},
    {"ProductID": "p5", "name": "Yellow Onions", "Category": "Produce", "min_quantity": 0},
    {"ProductID": "p6", "name": "Platinum Powerwash Dish Spray", "Category": "Household", "min_quantity": 1},
    {"ProductID": "p7", "name": "Large Eggs", "Category": "Dairy & Eggs", "min_quantity": 12},
    {"ProductID": "p8", "name": "Penne Rigate", "Category": "Food", "min_quantity": 1},
    {"ProductID": "p9", "name": "Unsalted Butter", "Category": "Dairy & Eggs", "min_quantity": 1},
]
INVENTORY = [
    {"ProductID": "p1", "Current Quantity": 3}, {"ProductID": "p2", "Current Quantity": 4},
    {"ProductID": "p3", "Current Quantity": 1}, {"ProductID": "p4", "Current Quantity": 1},
    {"ProductID": "p5", "Current Quantity": 5}, {"ProductID": "p6", "Current Quantity": 2},
    {"ProductID": "p7", "Current Quantity": 6}, {"ProductID": "p8", "Current Quantity": 0},
    {"ProductID": "p9", "Current Quantity": 0},
]
TODAY = "2026-12-04"
DEALS = [
    {"store_name": "ShopRite", "product_name": "Beef Oxtails", "price": "1", "valid_to": "2026-12-10"},
    {"store_name": "C-Town", "product_name": "Beef Oxtails", "price": "5.99", "unit": "lb", "valid_to": "2026-12-10"},
    {"store_name": "Foodway", "product_name": "Chicken Breasts Boneless Perdue", "price": "1.39", "unit": "lb",
     "valid_to": "2026-12-10"},
    {"store_name": "C-Town", "product_name": "PERDUE WHOLE CHICKEN", "price": "1.59", "valid_to": "2026-12-10"},
    {"store_name": "ShopRite", "product_name": "Chicken of the Sea Solid White Tuna", "price": "4/$5", "valid_to": "2026-12-10"},
    {"store_name": "Key Food", "product_name": "Chicken Thighs Family Pack", "price": "0.99", "unit": "lb",
     "valid_to": "2026-12-10"},
    {"store_name": "Key Food", "product_name": "Chicken Thighs", "price": "1.49", "valid_to": "2026-12-01"},   # ended
    {"store_name": "Key Food", "product_name": "Chicken Thighs Boneless", "price": "2.49", "unit": "lb",
     "valid_to": "2026-12-10"},
    {"store_name": "Foodway", "product_name": "Bone-In Chicken Thighs", "price": "1.29", "unit": "lb",
     "valid_to": "2026-12-10"},
    {"store_name": "ShopRite", "product_name": "Chicken Thighs Value Pack", "price": "1", "valid_to": "2026-12-10"},
    {"store_name": "Foodway", "product_name": "Penne Rigate Barilla", "price": "2/$3", "valid_to": "2026-12-10"},
    {"store_name": "C-Town", "product_name": "Dr. Squatch Body Wash", "price": "6.99", "valid_to": "2026-12-10"},
    {"store_name": "Foodway", "product_name": "Land O Lakes Butter", "price": "3.99", "valid_to": "2026-12-10"},
    {"store_name": "C-Town", "product_name": "Garlic Bread", "price": "2.49", "valid_to": "2026-12-10"},
    {"store_name": "ShopRite", "product_name": "Bowl & Basket Yellow Onions", "price": "1.49", "unit": "per lb",
     "valid_to": "2026-12-10"},
]


SAVED = {"recipe_id": "r1", "workspace_id": "ws1", "name": "Egg fried rice", "servings": "2", "minutes": "15",
         "ingredients_json": json.dumps([{"label": "Rice", "amount": "2 cups", "essential": True, "keywords": ["rice"]},
                                         {"label": "Eggs", "amount": "3", "essential": True, "keywords": ["egg"]},
                                         {"label": "Scallions", "amount": "", "essential": False, "keywords": ["scallion"]}]),
         "steps_json": "[]", "source": "photo", "added_by": "", "created": "2026-12-03"}


class Words(unittest.TestCase):
    def test_only_food_that_is_there(self):
        products = PRODUCTS + [
            {"ProductID": "m1", "name": "Breath-Away Essential Oil Mouth Rinse 2-Pack", "Category": "Dental Care"},
            {"ProductID": "m2", "name": "Vitality Pack with Oligo Women", "Category": "Daily Needs"},
            {"ProductID": "m3", "name": "Press'NSeal", "Category": "Other"}]
        inventory = INVENTORY + [{"ProductID": p, "Current Quantity": 1} for p in ("m1", "m2", "m3")]
        got = {r["name"] for r in food.stock(products, inventory)}
        self.assertIn("Chunk Light Tuna", got)
        self.assertIn("Long Grain White Rice", got)
        self.assertNotIn("Platinum Powerwash Dish Spray", got)      # not food
        for name in ("Breath-Away Essential Oil Mouth Rinse 2-Pack", "Vitality Pack with Oligo Women", "Press'NSeal"):
            self.assertNotIn(name, got)                             # Melaleuca's own sections, and "Other"
        self.assertNotIn("Penne Rigate", got)                       # none left
        rice = next(r for r in food.stock(PRODUCTS, INVENTORY) if r["name"] == "Long Grain White Rice")
        self.assertEqual(rice["level"], "low")                      # low still counts as having some


    def test_deals_carry_store_price_and_per(self):
        deals = [food._deal(d) for d in food.live_food_deals(DEALS, TODAY)]
        thighs = next(d for d in deals if d["name"] == "Chicken Thighs Family Pack")
        self.assertEqual((thighs["store"], thighs["price"], thighs["per"]), ("Key Food", "0.99", "lb"))
        onions = next(d for d in deals if d["name"] == "Bowl & Basket Yellow Onions")
        self.assertEqual(onions["per"], "lb")                       # ShopRite writes "per lb"
        shape = {u: {k: v for k, v in food._deal({"product_name": "x", "store_name": "ShopRite", "price": "3.99", "unit": u}).items()
                     if k in ("per", "size")} for u in ("lb.", "ea.", "5-lb. Bag", "14 oz", "6-pack", "12 to 14-oz. pkg.", "for", "Fresh")}
        self.assertEqual(shape, {"lb.": {"per": "lb"}, "ea.": {"per": "ea"}, "5-lb. Bag": {"size": "5-lb Bag"},
                                 "14 oz": {"size": "14 oz"}, "6-pack": {"size": "6-pack"},
                                 "12 to 14-oz. pkg.": {"size": "12 to 14-oz pkg"}, "for": {}, "Fresh": {}})
        self.assertEqual(next(d for d in deals if d["store"] == "ShopRite" and "Oxtail" in d["name"])["price"], "")
        # Pieces of prices the picture reader couldn't read whole aren't prices.
        for bad in ("2", "44", "1.8", 59):
            self.assertEqual(food._deal({"product_name": "Boneless Chuck Short Ribs", "store_name": "ShopRite",
                                         "price": bad})["price"], "", bad)
        for good in ("2.99", "$3", "2/$5", "5/$5.00", "$1.99/lb", 2.99):
            self.assertTrue(food._deal({"product_name": "x", "store_name": "C-Town", "price": good})["price"], good)
        self.assertNotIn("Chicken Thighs", [d["name"] for d in deals])          # ended
        self.assertNotIn("Dr. Squatch Body Wash", [d["name"] for d in deals])   # not food


class AskingTheAI(unittest.TestCase):
    """Gemini first, Groq when Gemini can't."""
    def run_with(self, gemini_codes, groq_code=200, key="k", gateway=("http://gw", "gk")):
        calls = []
        codes = list(gemini_codes)

        def handle(request):
            url = str(request.url)
            calls.append(url.split("?")[0])
            if "generativelanguage" in url:
                code = codes.pop(0) if codes else 503
                if code == 200:
                    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '```json\n{"name": "G"}\n```'}]}}]})
                return httpx.Response(code, text="PerDay" if code == 429 else "no")
            if groq_code == 200:
                body = json.loads(request.content)
                return httpx.Response(200, json={"choices": [{"message": {"content": 'Sure! {"name": "Q", "model": "%s"}' % body["model"]}}]})
            return httpx.Response(groq_code, text="no")

        async def go():
            saved = (ai.vx._resolve_gemini_key, ai._gateway, dict(ai.vx._model_blocked_until))
            ai.vx._model_blocked_until.clear()

            async def the_key():
                return key
            ai.vx._resolve_gemini_key, ai._gateway = the_key, (lambda: gateway)
            try:
                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
                    return await ai.ask_json("read this", b"img" if gemini_codes is not None else None, "image/png", client=c)
            finally:
                ai.vx._resolve_gemini_key, ai._gateway = saved[0], saved[1]
                ai.vx._model_blocked_until.clear()
                ai.vx._model_blocked_until.update(saved[2])
        return asyncio.run(go()), calls

    def test_gemini_answers(self):
        (got, model), calls = self.run_with([200])
        self.assertEqual(got, {"name": "G"})
        self.assertEqual(model, ai.vx._MODELS[0])
        self.assertEqual(len(calls), 1)

    def test_next_gemini_model_then_groq(self):
        (got, model), calls = self.run_with([429, 404, 503])
        self.assertEqual(got, {"name": "Q", "model": "reasoning"})        # a picture goes to the vision model
        self.assertEqual(model, "groq/reasoning")
        self.assertEqual(sum("generativelanguage" in u for u in calls), len(ai.vx._MODELS))

    def test_a_refused_key_goes_straight_to_groq(self):
        (got, model), calls = self.run_with([403])
        self.assertEqual(model, "groq/reasoning")
        self.assertEqual(sum("generativelanguage" in u for u in calls), 1)

    def test_no_gemini_key_uses_groq(self):
        (got, model), calls = self.run_with([], key="")
        self.assertEqual(model, "groq/reasoning")
        self.assertFalse(any("generativelanguage" in u for u in calls))

    def test_both_out_says_why(self):
        with self.assertRaises(ai.AIError) as e:
            self.run_with([429, 429, 429], groq_code=429)
        self.assertIn("out of free requests", str(e.exception))
        self.assertIn("Groq said no", str(e.exception))

    def test_no_backup_set_up(self):
        with self.assertRaises(ai.AIError) as e:
            self.run_with([503, 503, 503], gateway=("", ""))
        self.assertIn("no Groq backup", str(e.exception))


class Endpoints(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from backend.app import main
        self.main = main
        self.sheet = {"GroceryLists": [], "Products": PRODUCTS, "Inventory": INVENTORY, "CircularDeals": DEALS,
                      "Recipes": [SAVED]}
        self.posts = []
        self.script_has_recipes = True
        self.hub_settings = [{"key": "avoid", "value": json.dumps(["pork"])}, {"key": "dietLevel", "value": '""'}]
        self.ai_answer = None

        async def rows(sheet):
            return [dict(r) for r in self.sheet[sheet]]

        async def post(body):
            self.posts.append(json.loads(json.dumps(body)))
            if body.get("action") == "upsert_grocery_list":
                row = body["list"]
                self.sheet["GroceryLists"] = [r for r in self.sheet["GroceryLists"] if r["list_id"] != row["list_id"]] + [row]
            if body.get("action") == "upsert_recipe" and self.script_has_recipes:
                self.sheet["Recipes"].append(body["recipe"])
                return {"ok": True, "recipe_id": body["recipe"]["recipe_id"]}
            return {"ok": True}

        async def hub_read(client, url, sheet):
            assert url == "https://script.google.com/macros/s/HUB/exec" and sheet == "Settings"
            return {"ok": True, "rows": self.hub_settings}

        async def ask(prompt, image=None, mime="image/jpeg", client=None):
            self.asked = (prompt, image, mime)
            if isinstance(self.ai_answer, Exception):
                raise self.ai_answer
            return self.ai_answer, "gemini-test"

        self._saved = (main._pantry_rows, main._sheet_post, main.rescan.load_config, main.push._subs, main.push._read,
                       main.ai.ask_json)
        main._pantry_rows, main._sheet_post = rows, post
        main.rescan.load_config = lambda: {"workspace_id": "ws1", "sheets_url": "x"}
        main.push._subs = lambda app: [{"hub_url": "https://script.google.com/macros/s/HUB/exec"}] if app == "power" else []
        main.push._read, main.ai.ask_json = hub_read, ask
        main._deals_cache.clear()
        main._food_rules_cache.update(at=0.0, avoid=[])
        self._today = main.datetime

        class Fixed(main.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 4, 12, 0)
        main.datetime = Fixed
        self.client = TestClient(main.app)

    def tearDown(self):
        (self.main._pantry_rows, self.main._sheet_post, self.main.rescan.load_config, self.main.push._subs,
         self.main.push._read, self.main.ai.ask_json) = self._saved
        self.main.datetime = self._today
        self.main._deals_cache.clear()
        self.main._food_rules_cache.update(at=0.0, avoid=[])

    def test_ideas_rank_the_pantry_and_follow_food_rules(self):
        r = self.client.get("/api/food/ideas?n=10")
        self.assertEqual(r.status_code, 200, r.text)
        got = r.json()
        self.assertEqual(got["rules"], ["Pork"])
        self.assertEqual(got["saved"], 1)
        first = got["ideas"][0]
        self.assertEqual((first["id"], first["ready"], first["saved"]), ("saved_r1", True, True))   # rice + eggs on hand
        rice = first["parts"][0]
        self.assertEqual(rice["have"], ["Long Grain White Rice"])
        names = [i["id"] for i in got["ideas"]]
        self.assertIn("egg_scramble", names)
        bowl = self.client.get("/api/food/ideas?n=10").json()      # rules are kept 10 minutes
        self.assertEqual(bowl["rules"], ["Pork"])

    def test_ideas_leave_out_what_people_dont_eat(self):
        self.hub_settings = [{"key": "dietLevel", "value": '"vegan"'}]
        got = self.client.get("/api/food/ideas?n=10").json()
        self.assertIn("Dairy", got["rules"])
        self.assertNotIn("saved_r1", [i["id"] for i in got["ideas"]])    # eggs
        self.assertNotIn("egg_scramble", [i["id"] for i in got["ideas"]])
        self.assertTrue(all(i["id"] not in ("chicken_fajitas", "tuna_melt") for i in got["ideas"]))

    def test_a_hub_that_fails_still_gives_ideas(self):
        async def broken(client, url, sheet):
            raise httpx.ConnectError("down")
        self.main.push._read = broken
        got = self.client.get("/api/food/ideas").json()
        self.assertEqual(got["rules"], [])
        self.assertEqual(len(got["ideas"]), 3)

    def test_read_a_recipe_photo(self):
        self.ai_answer = {"name": "chicken thigh stew", "servings": 4, "minutes": 45,
                          "ingredients": [{"item": "chicken thighs", "amount": "2 lb"}, {"item": "salt", "staple": True},
                                          {"item": "yellow onion", "amount": "1"}, {"item": "garlic", "amount": "3 cloves"},
                                          {"item": "bacon", "amount": "4 slices"}],
                          "steps": ["Brown the chicken.", "Simmer."]}
        import base64
        r = self.client.post("/api/food/read", json={"image_b64": base64.b64encode(b"jpegbytes").decode(), "mime": "image/png"})
        self.assertEqual(r.status_code, 200, r.text)
        got = r.json()
        self.assertEqual(self.asked[1:], (b"jpegbytes", "image/png"))
        self.assertIn("Read the recipe in this picture", self.asked[0])
        self.assertEqual(got["model"], "gemini-test")
        self.assertEqual(got["recipe"]["name"], "Chicken thigh stew")
        self.assertEqual([i["label"] for i in got["recipe"]["ingredients"]], ["Chicken thighs", "Yellow onion", "Garlic", "Bacon"])
        parts = {p["label"]: p for p in got["plan"]["parts"]}
        self.assertEqual(parts["Yellow onion"]["have"], ["Yellow Onions"])
        self.assertEqual(parts["Chicken thighs"]["deal"], {"store": "Key Food", "name": "Chicken Thighs Family Pack",
                                                          "price": "0.99", "per": "lb"})
        # Each store's cheapest, cheapest first: one item compared across stores.
        self.assertEqual(parts["Chicken thighs"]["deals"], [
            {"store": "Key Food", "name": "Chicken Thighs Family Pack", "price": "0.99", "per": "lb"},
            {"store": "Foodway", "name": "Bone-In Chicken Thighs", "price": "1.29", "per": "lb"}])
        self.assertEqual(parts["Yellow onion"]["deals"], [])     # in the pantry: nothing to buy
        self.assertEqual(parts["Garlic"]["have"], [])           # the couscous mix isn't garlic
        self.assertIsNone(parts["Garlic"]["deal"])              # nor is garlic bread
        self.assertEqual(got["conflicts"], ["Pork"])            # bacon, and this house avoids pork

    def test_read_a_dish_or_a_text(self):
        self.ai_answer = {"name": "Jerk chicken", "ingredients": ["chicken legs", "scotch bonnet pepper"]}
        got = self.client.post("/api/food/read", json={"dish": "jerk chicken"}).json()
        self.assertIn("Write a typical home-cooked recipe for this dish: jerk chicken", self.asked[0])
        self.assertIsNone(self.asked[1])
        self.assertEqual(got["recipe"]["name"], "Jerk chicken")
        self.client.post("/api/food/read", json={"text": "Pancakes: flour, milk, eggs"})
        self.assertTrue(self.asked[0].endswith("The recipe:\nPancakes: flour, milk, eggs"))

    def test_read_nothing_or_no_recipe(self):
        self.assertEqual(self.client.post("/api/food/read", json={}).status_code, 400)
        self.ai_answer = {"name": "", "ingredients": []}
        self.assertEqual(self.client.post("/api/food/read", json={"dish": "a cat"}).json(), {"recipe": None, "model": "gemini-test"})
        self.ai_answer = ai.AIError("Gemini is out of free requests, and Groq said no (HTTP 429).")
        r = self.client.post("/api/food/read", json={"dish": "soup"})
        self.assertEqual(r.status_code, 502)
        self.assertIn("out of free requests", r.text)

    def test_save_a_recipe_then_it_ranks(self):
        recipe = {"name": "Tuna rice bowl", "servings": 2, "minutes": 10, "steps": ["Mix."],
                  "ingredients": [{"label": "Tuna", "amount": "1 can", "essential": True, "keywords": ["tuna"]},
                                  {"label": "Rice", "amount": "", "essential": True, "keywords": ["rice"]}]}
        r = self.client.post("/api/food/save", json={"recipe": recipe, "source": "photo", "added_by": "Peyton"})
        self.assertIn("Saved “Tuna rice bowl” to your recipes", r.text)
        row = self.posts[-1]["recipe"]
        self.assertEqual((row["workspace_id"], row["source"], row["added_by"]), ("ws1", "photo", "Peyton"))
        ideas = self.client.get("/api/food/ideas?n=10").json()["ideas"]
        bowl = next(i for i in ideas if i["name"] == "Tuna rice bowl")
        self.assertTrue(bowl["ready"] and bowl["saved"])

    def test_save_needs_the_new_pantry_script(self):
        self.script_has_recipes = False
        r = self.client.post("/api/food/save", json={"recipe": {"name": "X", "ingredients": [{"label": "Rice"}]}})
        self.assertIn("pantry script needs its update", r.text)
        self.assertIn("no recipe", self.client.post("/api/food/save", json={"recipe": {}}).text)
        self.assertIn("no recipe", self.client.post("/api/food/save", json={"recipe": {"name": "X", "ingredients": "junk"}}).text)

    def test_add_to_the_list(self):
        items = [{"name": "Chicken thighs", "qty": 1, "notes": "2 lb", "store": "Key Food", "price": "0.99/lb"}]
        r = self.client.post("/api/food/add", json={"items": items})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("Added Chicken thighs to Weekly Shopping", r.text)
        saved = json.loads(self.sheet["GroceryLists"][0]["items_json"])
        self.assertEqual((saved[0]["store"], saved[0]["price"], saved[0]["notes"]), ("Key Food", "0.99/lb", "2 lb"))
        self.assertIn("already on it", self.client.post("/api/food/add", json={"items": items}).text)   # no doubles

    def test_add_to_a_named_list(self):
        r = self.client.post("/api/food/add", json={"items": [{"name": "Saffron"}], "list": "Costco"})
        self.assertIn("There's no Costco list", r.text)        # a named list must exist
        self.assertEqual(self.posts, [])
        self.sheet["GroceryLists"] = [{"list_id": "l1", "workspace_id": "ws1", "name": "Costco", "created": "2026-12-01",
                                       "budget": "", "items_json": "[]"}]
        r = self.client.post("/api/food/add", json={"items": [{"name": "Saffron"}], "list": "Costco list"})
        self.assertIn("Added Saffron to Costco", r.text)

    def test_junk_adds_nothing(self):
        r = self.client.post("/api/food/add", json={"items": ["just a string", {"name": " "}]})
        self.assertIn("Nothing to add", r.text)
        self.assertEqual(self.posts, [])

    def test_only_from_byerway(self):
        far = types.SimpleNamespace(client=types.SimpleNamespace(host="100.97.3.25"))
        with self.assertRaises(Exception):
            self.main._local_only(far)


if __name__ == "__main__":
    unittest.main()
