"""Make backend/app/keyfood_stores.json: every store on keyfood.com with its
number, address and position, from its public page (listed in their sitemap).

    python tools/keyfood_stores.py      (about 15 minutes; one page at a time)

Run it again when a Key Food opens, closes or moves."""
import html
import json
import re
import time
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "backend" / "app" / "keyfood_stores.json"
SITE = "https://www.keyfood.com"


def get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (store list)"})
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")


def field(page: str, key: str):
    m = re.search(r'\\?"%s\\?":\s*(?:\\?"((?:[^"\\]|\\[^"])*)\\?"|(-?[\d.]+))' % key, page)
    return None if not m else html.unescape(m[1]) if m[1] is not None else float(m[2])


def store(number: str, page: str) -> dict:
    title = html.unescape((re.search(r"<title>([^<]*)", page) or ["", ""])[1]).split("|")[0].strip()
    address = (field(page, "address1") or "").strip()
    name = title[:-len(address)].strip() if address and title.endswith(address) else title
    return {"id": number, "name": name, "address": address, "city": field(page, "city"),
            "zip": field(page, "postalCode"), "lat": field(page, "latitude"), "lon": field(page, "longitude")}


def main() -> None:
    numbers = sorted(set(re.findall(r"/stores/(\d+)<", get(SITE + "/sitemap.xml"))), key=int)
    rows = []
    for n in numbers:
        try:
            s = store(n, get(f"{SITE}/stores/{n}"))
            if s["address"] and s["lat"]:
                rows.append(s)
            else:
                print("no address:", n)
        except OSError as e:
            print("skipped", n, e)
        time.sleep(0.6)
    if len(rows) < 100:
        raise SystemExit(f"only {len(rows)} stores read; keeping the old list")
    OUT.write_text("[\n" + ",\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n]\n", encoding="utf-8")
    print(len(rows), "stores written to", OUT)


if __name__ == "__main__":
    main()
