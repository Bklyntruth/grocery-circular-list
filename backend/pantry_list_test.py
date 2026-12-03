"""Tests for P³'s grocery list (run: python -m backend.pantry_list_test from
the repo root). The parsing and list changes are pure; the endpoints run
against a fake pantry sheet, so nothing touches Google."""
import asyncio
import json
import types
import unittest

from backend.app import pantry_list as pl


def items_of(said, known=()):
    what, hint, store = pl.add_request(said)
    got, skipped = pl.parse_items(what, known)
    return [(i["name"], i["qty"], i.get("notes", "")) for i in got], hint, store, skipped


def a_list(*names, checked=(), name="Weekly Shopping"):
    lst = pl.new_list(name, "ws1")
    for n in names:
        lst["items"].append({"id": pl.gen_id(), "checked": n in checked, "name": n, "qty": 1})
    return lst


class Saying(unittest.TestCase):
    def test_several_items_with_counts_and_units(self):
        got, hint, store, _ = items_of("P3 add milk, eggs and 2 loaves of bread to my grocery list please")
        self.assertEqual(got, [("Milk", 1, ""), ("Eggs", 1, ""), ("Bread", 2, "loaves")])
        self.assertEqual((hint, store), ("", ""))

    def test_foods_with_and_in_the_name_stay_whole(self):
        got, *_ = items_of("add mac and cheese and apples")
        self.assertEqual([g[0] for g in got], ["Mac and cheese", "Apples"])
        got, *_ = items_of("add peas and carrots and milk", known=("Peas and Carrots",))
        self.assertEqual([g[0] for g in got], ["Peas and carrots", "Milk"])

    def test_units_need_of_unless_plural(self):
        self.assertEqual(items_of("add a bag of chips to the list")[0], [("Chips", 1, "bag")])
        self.assertEqual(items_of("add a can opener")[0], [("Can opener", 1, "")])
        self.assertEqual(items_of("add 3 cans tuna")[0], [("Tuna", 3, "cans")])
        self.assertEqual(items_of("add a dozen eggs")[0], [("Eggs", 1, "dozen")])
        self.assertEqual(items_of("add two pounds of chicken thighs")[0], [("Chicken thighs", 1, "2 pounds")])
        self.assertEqual(items_of("put a gallon of milk on the list")[0], [("Milk", 1, "gallon")])

    def test_other_ways_of_asking(self):
        self.assertEqual(items_of("we're out of paper towels")[0], [("Paper towels", 1, "")])
        self.assertEqual(items_of("can you put bananas on the shopping list")[0], [("Bananas", 1, "")])
        self.assertEqual(items_of("Hey P cubed, we need coffee")[0], [("Coffee", 1, "")])

    def test_a_named_list_and_a_store(self):
        got, hint, store, _ = items_of("add chicken from c-town to the costco list")
        self.assertEqual((got, hint, store), ([("Chicken", 1, "")], "costco", "C-Town"))

    def test_filler_is_not_an_item(self):
        got, _, _, skipped = items_of("add something")
        self.assertEqual(got, [])
        self.assertEqual(skipped, ["something"])

    def test_the_list_a_request_names(self):
        self.assertEqual(pl.list_hint("what's on the costco list"), "costco")
        self.assertEqual(pl.list_hint("what's on my grocery list"), "")
        self.assertEqual(pl.list_hint("add a bag of chips to the list"), "")
        self.assertEqual(pl.list_hint("add milk"), "")


class Changing(unittest.TestCase):
    def test_adding_skips_whats_there_and_puts_checked_back(self):
        lst = a_list("Milk", "Eggs", checked=("Eggs",))
        done = pl.add_items(lst, [{"name": "milk", "qty": 1}, {"name": "Egg", "qty": 1}, {"name": "Bread", "qty": 2}])
        self.assertEqual(done, {"added": ["Bread"], "back": ["Eggs"], "already": ["Milk"]})
        bread = lst["items"][-1]
        self.assertEqual((bread["qty"], bread["checked"]), (2, False))
        self.assertRegex(bread["id"], r"^\d{13}_[a-z0-9]{6}$")
        self.assertFalse(lst["items"][1]["checked"])
        self.assertIn("Added Bread to Weekly Shopping. Put Eggs back on Weekly Shopping. Milk is already on it. 3 to get now.",
                      pl.added_text(lst, done))

    def test_unknown_fields_on_items_are_kept(self):
        lst = a_list("Milk")
        lst["items"][0]["boughtQty"] = 2
        pl.remove_or_check(lst, "check", "milk")
        self.assertEqual(lst["items"][0]["boughtQty"], 2)

    def test_take_off_and_check_off(self):
        for said, kind, body in (("take milk off the list", "remove", "milk"),
                                 ("remove the eggs from my grocery list", "remove", "the eggs"),
                                 ("I got the eggs", "check", "the eggs"),
                                 ("cross bread off", "check", "bread"),
                                 ("check off milk and eggs", "check", "milk and eggs"),
                                 ("clear the checked ones", "remove", "the checked ones")):
            self.assertEqual(pl.change_request(said)[:2], (kind, body), said)
        lst = a_list("Milk", "Eggs", "Bread")
        res = pl.remove_or_check(lst, "remove", "milk")
        self.assertEqual(res["done"], ["Milk"])
        res = pl.remove_or_check(lst, "check", "the eggs")
        self.assertTrue(lst["items"][0]["checked"])
        self.assertEqual(pl.changed_text(lst, "check", res), "Checked off Eggs on Weekly Shopping. 1 to get.")
        res = pl.remove_or_check(lst, "remove", "the checked ones")
        self.assertEqual((res["cleared"], [i["name"] for i in lst["items"]]), (1, ["Bread"]))

    def test_never_empties_the_whole_list(self):
        lst = a_list("Milk", "Eggs")
        res = pl.remove_or_check(lst, "remove", "everything")
        self.assertTrue(res["refused"])
        self.assertEqual(len(lst["items"]), 2)
        self.assertIn("won't empty", pl.changed_text(lst, "remove", res))

    def test_unsure_asks_which(self):
        lst = a_list("Whole Milk", "Almond Milk")
        res = pl.remove_or_check(lst, "remove", "milk")
        self.assertEqual(res["done"], [])
        self.assertEqual(len(lst["items"]), 2)
        self.assertIn("Which Milk: Whole Milk or Almond Milk?", pl.changed_text(lst, "remove", res))
        res = pl.remove_or_check(lst, "remove", "almond milk")
        self.assertEqual(res["done"], ["Almond Milk"])

    def test_missing_says_so(self):
        lst = a_list("Milk")
        res = pl.remove_or_check(lst, "remove", "kumquats")
        self.assertEqual(pl.changed_text(lst, "remove", res), "Kumquats isn't on Weekly Shopping.")


class Reading(unittest.TestCase):
    def test_by_section_with_stores_last(self):
        lst = a_list("Milk", "Bananas", "Eggs", checked=("Eggs",))
        lst["items"].append({"id": "x", "checked": False, "name": "Chicken Thighs", "qty": 2,
                             "price": "$1.99/lb", "store": "C-Town (Flatlands)"})
        text = pl.list_text(lst)
        lines = text.splitlines()
        self.assertEqual(lines[0], "Weekly Shopping: 3 to get.")
        self.assertIn("At C-Town: Chicken Thighs x2 ($1.99/lb)", lines[-2])
        self.assertEqual(lines[-1], "1 already checked off.")
        self.assertTrue(any(l.endswith(": Milk") for l in lines), text)

    def test_as_data_for_the_watch(self):
        lst = a_list("Milk", "Bananas", "Eggs", checked=("Eggs",))
        lst["items"].append({"checked": False, "name": "Old Bread", "qty": 2})   # saved without an id
        v = pl.list_view(lst)
        self.assertEqual((v["ok"], v["name"], v["left"], v["got"], v["more"]), (True, "Weekly Shopping", 3, 1, 0))
        self.assertEqual(v["items"][-1]["name"], "Eggs")
        self.assertEqual((v["items"][-1]["head"], v["items"][-1]["checked"]), ("Checked off", True))
        self.assertEqual([i["checked"] for i in v["items"][:3]], [False, False, False])
        bread = next(i for i in v["items"] if i["name"].startswith("Old Bread"))
        self.assertEqual((bread["id"], bread["name"]), ("k:old bread", "Old Bread x2"))
        self.assertEqual(pl.list_view(lst, most=2)["more"], 2)

    def test_checked_by_ref_and_back(self):
        lst = a_list("Milk", "Eggs")
        lst["items"].append({"checked": False, "name": "Old Bread", "qty": 1})
        milk = lst["items"][0]["id"]
        self.assertEqual(pl.set_checked(lst, {milk: True, "k:old bread": True, "gone": True}), ["Milk", "Old Bread"])
        self.assertEqual(pl.set_checked(lst, {milk: True}), [])            # already checked: nothing changes
        self.assertEqual(pl.set_checked(lst, {milk: False}), ["Milk"])
        self.assertEqual([i["checked"] for i in lst["items"]], [False, False, True])

    def test_empty_and_done(self):
        self.assertIn("is empty", pl.list_text(a_list()))
        self.assertIn("Everything on Weekly Shopping is checked off (1 item)", pl.list_text(a_list("Milk", checked=("Milk",))))

    def test_email_body_is_escaped(self):
        self.assertIn("&lt;b&gt;", pl.list_html(a_list("<b>")))

    def test_rows_round_trip(self):
        lst = a_list("Milk")
        lst["budget"] = 50
        row = pl.list_to_row(lst, "ws1")
        self.assertEqual(set(row), {"list_id", "workspace_id", "name", "created", "budget", "items_json"})
        self.assertEqual(row["budget"], "50")
        back = pl.rows_to_lists([row])[0]
        self.assertEqual((back["id"], back["items"][0]["name"], back["budget"]), (lst["id"], "Milk", "50"))
        self.assertIsNone(pl.rows_to_lists([dict(row, budget="")])[0]["budget"])
        self.assertEqual(pl.rows_to_lists([dict(row, items_json="not json")])[0]["items"], [])


class Choosing(unittest.TestCase):
    LISTS = [a_list("Milk", name="Costco"), a_list("Eggs", "Bread")]

    def test_default_named_and_missing(self):
        self.assertEqual(pl.choose(self.LISTS, "add milk")[0]["name"], "Weekly Shopping")
        self.assertEqual(pl.choose(self.LISTS, "add milk to the costco list")[0]["name"], "Costco")
        lst, why = pl.choose(self.LISTS, "add milk to the target list")
        self.assertIsNone(lst)
        self.assertEqual(why, "There's no Target list. Your lists: Costco, Weekly Shopping.")

    def test_no_lists_yet(self):
        lst, _ = pl.choose([], "add milk", workspace_id="ws1")
        self.assertEqual((lst["name"], lst["workspace_id"], lst["items"]), ("Weekly Shopping", "ws1", []))
        self.assertIsNone(pl.choose([], "take milk off", create=False)[0])

    def test_every_list(self):
        self.assertEqual(pl.show_text(self.LISTS, "what lists do I have"),
                         "2 lists: Costco (1 to get), Weekly Shopping (2 to get).")
        self.assertIn("Costco: 1 to get", pl.show_text(self.LISTS, "what's on the costco list"))


class FromThePantry(unittest.TestCase):
    def test_low_items_and_one_section(self):
        products = [{"ProductID": "1", "name": "Milk", "min_quantity": 2, "Category": "Dairy & Eggs"},
                    {"ProductID": "2", "name": "Rice", "min_quantity": 2, "Category": "Pantry"},
                    {"ProductID": "3", "name": "Oats", "min_quantity": 2, "Category": "Pantry"}]
        inventory = [{"ProductID": "1", "Current Quantity": 1}, {"ProductID": "2", "Current Quantity": 1},
                     {"ProductID": "3", "Current Quantity": 9}]
        got, section = pl.low_items(products, inventory, "add what's running low")
        self.assertEqual(([g["name"] for g in got], section), (["Milk", "Rice"], ""))
        got, section = pl.low_items(products, inventory, "add the low dairy")
        self.assertEqual([g["name"] for g in got], ["Milk"])

    DEALS = [{"store_name": "C-Town (Flatlands)", "product_name": "Perdue Chicken Thighs", "price": "$1.99/lb", "valid_to": "2026-12-09"},
             {"store_name": "C-Town (Flatlands)", "product_name": "Chicken Breast Family Pack", "price": "$2.49/lb", "valid_to": "2026-12-09"},
             {"store_name": "ShopRite", "product_name": "Chicken Drumsticks", "price": "$0.99/lb", "valid_to": "2026-12-09"},
             {"store_name": "C-Town (Flatlands)", "product_name": "Old Chicken", "price": "$0.10", "valid_to": "2026-11-01"}]

    def test_the_deal_meant(self):
        deal, others, stores = pl.best_deal(self.DEALS, "2026-12-02", "add the c-town chicken deal")
        self.assertEqual((deal["product_name"], stores), ("Perdue Chicken Thighs", "C-Town (Flatlands)"))
        self.assertEqual([d["product_name"] for d in others], ["Chicken Breast Family Pack"])
        deal, _, _ = pl.best_deal(self.DEALS, "2026-12-02", "add the chicken deal")
        self.assertEqual(deal["store_name"], "ShopRite")
        self.assertIsNone(pl.best_deal(self.DEALS, "2026-12-02", "add the c-town deal")[0])
        self.assertIn("Which deal?", pl.no_deal_text("add the c-town deal", "C-Town (Flatlands)"))
        item = pl.deal_item(self.DEALS[0])
        self.assertEqual((item["store"], item["price"]), ("C-Town (Flatlands)", "$1.99/lb"))

    PERMS = [{"workspace_id": "ws1", "user_email": "Owner.Person@example.com", "role": "Owner"},
             {"workspace_id": "ws1", "user_email": "mary.smith@example.com", "role": "Admin"},
             {"workspace_id": "ws1", "user_email": "marcus99@example.com", "role": "Contributor"},
             {"workspace_id": "other", "user_email": "stranger@example.com", "role": "Owner"}]
    SPACES = [{"workspace_id": "ws1", "display_name": "8417 Avenue J", "owner_id": "owner.person@example.com"}]

    def test_who_the_list_can_go_to(self):
        people = pl.pantry_people(self.PERMS, self.SPACES, "ws1", {"Dad": "dad@example.com"})
        self.assertEqual([p["label"] for p in people], ["you", "Dad", "Marcus", "Mary"])
        emails = lambda said: sorted(r["email"] for r in pl.recipients(said, people))
        self.assertEqual(emails("email the list to me"), ["owner.person@example.com"])
        self.assertEqual(emails("email it to mary and dad"), ["dad@example.com", "mary.smith@example.com"])
        self.assertEqual(emails("send the list to everyone"),
                         ["marcus99@example.com", "mary.smith@example.com", "owner.person@example.com"])
        self.assertEqual(emails("email the grocery list"), [])
        self.assertNotIn("stranger@example.com", [p["email"] for p in people])
        self.assertEqual(pl.people_text(people, "8417 Avenue J"),
                         "you, Dad, Marcus, Mary or everyone in 8417 Avenue J")


class Endpoints(unittest.TestCase):
    """The HTTP side against a fake sheet: what's read, what's written."""

    def setUp(self):
        from fastapi.testclient import TestClient
        from backend.app import main
        self.main = main
        self.sheet = {"GroceryLists": [], "Products": [], "Inventory": [], "CircularDeals": FromThePantry.DEALS,
                      "Permissions": FromThePantry.PERMS[:3], "Workspaces": FromThePantry.SPACES}
        self.posts = []

        async def rows(sheet):
            return [dict(r) for r in self.sheet[sheet]]

        async def post(body):
            self.posts.append(json.loads(json.dumps(body)))
            if body.get("action") == "upsert_grocery_list":
                row = body["list"]
                self.sheet["GroceryLists"] = [r for r in self.sheet["GroceryLists"] if r["list_id"] != row["list_id"]] + [row]
            return {"ok": True}
        self._saved = (main._pantry_rows, main._sheet_post, main.rescan.load_config)
        main._pantry_rows, main._sheet_post = rows, post
        main.rescan.load_config = lambda: {"workspace_id": "ws1", "sheets_url": "x",
                                           "list_contacts": {"dad": "d@example.com"}}
        # (the fake sheet's rows are all this pantry's, as _pantry_rows filters them)
        main._deals_cache.clear()
        self.client = TestClient(main.app)

    def tearDown(self):
        self.main._pantry_rows, self.main._sheet_post, self.main.rescan.load_config = self._saved

    def say(self, path, said):
        r = self.client.post("/api/pantry/list/" + path, json={"said": said})
        self.assertEqual(r.status_code, 200, r.text)
        return r.text.strip()

    def test_add_starts_the_list_and_writes_one_row(self):
        out = self.say("add", "add milk and eggs to my grocery list")
        self.assertEqual(out, "Added Milk and Eggs to Weekly Shopping. 2 to get now.")
        self.assertEqual(len(self.posts), 1)
        row = self.posts[0]["list"]
        self.assertEqual((self.posts[0]["action"], row["workspace_id"], row["name"]),
                         ("upsert_grocery_list", "ws1", "Weekly Shopping"))
        self.assertEqual([i["name"] for i in json.loads(row["items_json"])], ["Milk", "Eggs"])
        # Again: nothing new, so nothing is written.
        self.assertIn("already on it", self.say("add", "add milk"))
        self.assertEqual(len(self.posts), 1)
        show = self.client.get("/api/pantry/list", params={"q": "what's on my list"}).text
        self.assertIn("Weekly Shopping: 2 to get.", show)

    def test_change_and_deal_and_email(self):
        self.say("add", "add milk and eggs")
        self.assertIn("Checked off Eggs", self.say("change", "I got the eggs"))
        self.assertIn("Took Milk off", self.say("change", "take milk off the list"))
        self.assertIn("Added Perdue Chicken Thighs ($1.99/lb, C-Town)", self.say("add-deal", "add the c-town chicken deal"))
        out = self.say("email", "email the grocery list to dad")
        self.assertEqual(out, "Emailed Weekly Shopping (1 to get) to Dad.")
        mail = self.posts[-1]
        self.assertEqual((mail["action"], mail["to"]), ("send_invite_email", "d@example.com"))
        self.assertIn("Perdue Chicken Thighs", mail["plainText"])
        out = self.say("email", "email the list to me and mary")
        self.assertEqual(out, "Emailed Weekly Shopping (1 to get) to you and Mary.")
        self.assertEqual(self.posts[-1]["to"], "owner.person@example.com,mary.smith@example.com")
        self.assertEqual(self.say("email", "email the list"),
                         "Who should get it? I can email you, Dad, Marcus, Mary or everyone in 8417 Avenue J.")

    def test_items_and_taps_from_the_watch(self):
        self.assertEqual(self.client.get("/api/pantry/list/items").json()["ok"], False)   # no list yet
        self.say("add", "add milk and eggs")
        v = self.client.get("/api/pantry/list/items").json()
        self.assertEqual((v["left"], sorted(i["name"] for i in v["items"])), (2, ["Eggs", "Milk"]))
        eggs = next(i["id"] for i in v["items"] if i["name"] == "Eggs")
        writes = len(self.posts)
        r = self.client.post("/api/pantry/list/check", json={"list_id": v["list"], "checked": {eggs: True}}).json()
        self.assertEqual((r["ok"], r["changed"], r["left"], r["got"]), (True, ["Eggs"], 1, 1))
        self.assertEqual(r["items"][-1], {"id": eggs, "name": "Eggs", "head": "Checked off", "checked": True})
        self.assertEqual(len(self.posts), writes + 1)
        saved = json.loads(self.sheet["GroceryLists"][0]["items_json"])
        self.assertTrue(next(i for i in saved if i["name"] == "Eggs")["checked"])
        # The same tap again changes nothing and writes nothing; a gone list says so.
        again = self.client.post("/api/pantry/list/check", json={"list_id": v["list"], "checked": {eggs: True}}).json()
        self.assertEqual((again["changed"], len(self.posts)), ([], writes + 1))
        gone = self.client.post("/api/pantry/list/check", json={"list_id": "nope", "checked": {eggs: False}}).json()
        self.assertEqual(gone, {"ok": False, "say": "That list isn't there any more."})
        self.assertIn("1 already checked off.", self.client.get("/api/pantry/list").text)

    def test_a_named_list_must_exist(self):
        self.assertIn("There's no Costco list", self.say("add", "add milk to the costco list"))
        self.assertEqual(self.posts, [])

    def test_only_from_byerway(self):
        far = types.SimpleNamespace(client=types.SimpleNamespace(host="192.168.1.50"))
        with self.assertRaises(Exception) as e:
            self.main._local_only(far)
        self.assertEqual(getattr(e.exception, "status_code", None), 403)
        self.main._local_only(types.SimpleNamespace(client=types.SimpleNamespace(host="127.0.0.1")))


if __name__ == "__main__":
    unittest.main(verbosity=1)
