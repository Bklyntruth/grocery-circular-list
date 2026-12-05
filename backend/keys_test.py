"""Tests for P³'s "Test my keys" on the grocery server (run: python -m
backend.keys_test from the repo root). Gemini, OCR.space and the gateway are
faked, so nothing touches Google, OCR.space or Groq."""
import asyncio
import json
import unittest

import httpx
from fastapi.testclient import TestClient

from backend.app import ai, keys, main
from backend.app.adapters import vision_extractor as vx


def fake(handler):
    calls = []

    def handle(request):
        calls.append(request)
        return handler(request)
    return httpx.AsyncClient(transport=httpx.MockTransport(handle)), calls


def run(coro):
    return asyncio.run(coro)


class Gemini(unittest.TestCase):
    def go(self, key, handler):
        async def inner():
            client, calls = fake(handler)
            async with client:
                return await keys.test_gemini(client, key), calls
        return run(inner())

    def test_works_on_the_first_model_it_can_use(self):
        got, calls = self.go("AIzaGOOD", lambda r: httpx.Response(404 if vx._MODELS[0] in str(r.url) else 200))
        self.assertEqual(got, {"status": "ok", "model": vx._MODELS[1]})
        self.assertIn("key=AIzaGOOD", str(calls[0].url))

    def test_a_wrong_key_stops_at_once(self):
        got, calls = self.go("AIzaBAD", lambda r: httpx.Response(400))
        self.assertEqual(got, {"status": "rejected"})
        self.assertEqual(len(calls), 1)

    def test_used_up_busy_and_no_model(self):
        self.assertEqual(self.go("k", lambda r: httpx.Response(429))[0]["status"], "out_of_requests")
        self.assertEqual(self.go("k", lambda r: httpx.Response(503))[0]["status"], "busy")
        self.assertEqual(self.go("k", lambda r: httpx.Response(404))[0]["status"], "not_allowed")

    def test_a_groq_key_is_never_sent_to_google(self):
        got, calls = self.go("gsk_abc", lambda r: httpx.Response(200))
        self.assertEqual(got["status"], "rejected")
        self.assertIn("Groq key", got["note"])
        self.assertEqual(calls, [])
        self.assertEqual(self.go("", lambda r: httpx.Response(200))[0], {"status": "not_set"})


class OcrAndGroq(unittest.TestCase):
    def test_ocr(self):
        async def inner(key, code):
            client, calls = fake(lambda r: httpx.Response(code, json={}))
            async with client:
                return await keys.test_ocr(client, key), calls
        got, calls = run(inner("K8GOOD", 200))
        self.assertEqual(got, {"status": "ok"})
        self.assertIn(b"K8GOOD", calls[0].content)
        self.assertEqual(run(inner("K8BAD", 403))[0], {"status": "rejected"})
        demo, calls = run(inner("helloworld", 200))
        self.assertEqual(demo["status"], "demo")
        self.assertEqual(calls, [], "the shared demo key isn't spent on a test")

    def test_groq_through_the_gateway(self):
        async def inner(handler, gateway=("http://gw", "gk")):
            client, calls = fake(handler)
            async with client:
                return await keys.test_groq(client, gateway), calls
        got, calls = run(inner(lambda r: httpx.Response(200, json={}, headers={"x-litellm-model-name": "groq/openai/gpt-oss-120b"})))
        self.assertEqual(got, {"status": "ok", "model": "groq/openai/gpt-oss-120b"})
        self.assertEqual(calls[0].headers["authorization"], "Bearer gk")
        self.assertEqual(json.loads(calls[0].content)["model"], ai.GROQ_TEXT)

        fell_back = run(inner(lambda r: httpx.Response(200, json={}, headers={"x-litellm-model-name": "ollama_chat/qwen2.5:3b"})))[0]
        self.assertEqual(fell_back["status"], "busy")
        self.assertIn("qwen2.5", fell_back["note"])
        self.assertEqual(run(inner(lambda r: httpx.Response(400)))[0]["status"], "rejected")   # LiteLLM's wrong key
        self.assertEqual(run(inner(lambda r: httpx.Response(429)))[0]["status"], "out_of_requests")
        self.assertEqual(run(inner(lambda r: httpx.Response(200), gateway=("", "")))[0]["status"], "not_set")


class Endpoints(unittest.TestCase):
    """GET /api/keys and /api/keys/test: names and answers only, never a key."""
    def setUp(self):
        self.saved = (vx._resolve_gemini_key, vx._get_ocr_key, ai._gateway, keys.httpx.AsyncClient)

        async def the_key():
            return "AIzaSECRET"
        vx._resolve_gemini_key = the_key
        vx._get_ocr_key = lambda: "K8SECRET"
        ai._gateway = lambda: ("http://gw", "sk-SECRET")
        real = httpx.AsyncClient

        def handler(r):
            u = str(r.url)
            if "generativelanguage" in u:
                return httpx.Response(429)
            if "ocr.space" in u:
                return httpx.Response(200, json={})
            return httpx.Response(200, json={}, headers={"x-litellm-model-name": "groq/openai/gpt-oss-120b"})
        keys.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler))
        self.client = TestClient(main.app)

    def tearDown(self):
        vx._resolve_gemini_key, vx._get_ocr_key, ai._gateway, keys.httpx.AsyncClient = self.saved

    def test_list_and_test(self):
        r = self.client.get("/api/keys")
        self.assertEqual(r.status_code, 200)
        self.assertEqual({k["id"]: k["set"] for k in r.json()["keys"]}, {"gemini": True, "ocr": True, "groq": True})

        r = self.client.get("/api/keys/test")
        self.assertEqual([(x["id"], x["status"], x["words"]) for x in r.json()["results"]],
                         [("gemini", "out_of_requests", "Out of free requests"), ("ocr", "ok", "Works"),
                          ("groq", "ok", "Works")])
        self.assertNotIn("SECRET", r.text)

        r = self.client.get("/api/keys/test", params={"id": "ocr"})
        self.assertEqual([x["id"] for x in r.json()["results"]], ["ocr"])
        self.assertEqual(self.client.get("/api/keys/test", params={"id": "nope"}).status_code, 400)

    def test_byerway_only(self):
        far = TestClient(main.app, client=("100.64.0.9", 5000))
        self.assertEqual(far.get("/api/keys").status_code, 403)
        self.assertEqual(far.get("/api/keys/test").status_code, 403)


class PantryPlaceholder(unittest.TestCase):
    def test_the_server_placeholder_is_no_key(self):
        """Older Pantry Portal builds saved "_server" as the pantry's Gemini key."""
        import tempfile
        from pathlib import Path
        saved = (vx._pantry_key, vx._pantry_key_ts, vx.httpx.AsyncClient, vx.os.environ.get("GEMINI_API_KEY"),
                 vx.os.environ.get("DATA_DIR"), vx._ENV_FILE)
        with tempfile.TemporaryDirectory() as d:
            Path(d, "rescan.json").write_text(json.dumps({"sheets_url": "https://pantry.example/exec"}))
            vx.os.environ.pop("GEMINI_API_KEY", None)
            vx.os.environ["DATA_DIR"] = d
            vx._ENV_FILE = Path(d, "no.env")
            vx._pantry_key, vx._pantry_key_ts = None, 0.0
            real = httpx.AsyncClient
            vx.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"key": "_server"})))
            try:
                self.assertIsNone(run(vx._resolve_gemini_key()))
            finally:
                vx._pantry_key, vx._pantry_key_ts, vx.httpx.AsyncClient = saved[0], saved[1], saved[2]
                if saved[3] is not None:
                    vx.os.environ["GEMINI_API_KEY"] = saved[3]
                if saved[4] is None:
                    vx.os.environ.pop("DATA_DIR", None)
                else:
                    vx.os.environ["DATA_DIR"] = saved[4]
                vx._ENV_FILE = saved[5]


if __name__ == "__main__":
    unittest.main()
