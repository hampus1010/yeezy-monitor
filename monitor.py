"""Yeezy.com (Swell) monitor -> Discord. Runs once per invocation (GitHub Actions cron)."""
import base64, json, os, re, sys
from urllib.parse import urljoin
import requests

SITE = "https://yeezy.com"
STATE_FILE = "state.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
CHANNEL_ID = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
STORE_ID = os.environ.get("SWELL_STORE_ID", "").strip() or "yzy-prod"
PUBLIC_KEY = os.environ.get("SWELL_PUBLIC_KEY", "").strip()


def log(*a):
    print(*a, flush=True)


# ---------- key discovery ----------
def discover_key():
    """Scan the site's JS bundles for a Swell public key (pk_...)."""
    r = requests.get(SITE, headers=UA, timeout=20)
    r.raise_for_status()
    srcs = re.findall(r'(?:src|href)=["\']([^"\']+\.js[^"\']*)["\']', r.text)
    log(f"found {len(srcs)} script references on homepage")
    store, key = None, None
    for s in srcs:
        url = urljoin(SITE + "/", s)
        if not url.startswith(SITE):
            continue
        try:
            js = requests.get(url, headers=UA, timeout=30).text
        except Exception as e:
            log("  skip", url, e)
            continue
        m = re.search(r'pk_[A-Za-z0-9]{16,}', js)
        if m:
            key = m.group(0)
            log("  key found in", url)
        m2 = re.search(r'([a-z0-9-]+)\.swell\.store', js)
        if m2 and m2.group(1) not in ("api", "cdn"):
            store = m2.group(1)
        if key:
            break
    return store, key


# ---------- fetching products ----------
def candidates(store, key):
    b = lambda s: base64.b64encode(s.encode()).decode()
    yield "api.swell.store + basic(store:key)", \
        "https://api.swell.store/products", {"Authorization": "Basic " + b(f"{store}:{key}")}
    yield f"{store}.swell.store/api + basic(key)", \
        f"https://{store}.swell.store/api/products", {"Authorization": "Basic " + b(key)}
    yield f"{store}.swell.store/api + raw key", \
        f"https://{store}.swell.store/api/products", {"Authorization": key}


def fetch_products():
    store, key = STORE_ID, PUBLIC_KEY
    if not key:
        found_store, key = discover_key()
        store = found_store or store
    if not key:
        raise RuntimeError("Could not find a Swell public key. Set SWELL_PUBLIC_KEY secret "
                           "(see README step: DevTools -> Network).")
    log(f"using store id: {store}")
    last = None
    for name, url, headers in candidates(store, key):
        try:
            r = requests.get(url, headers={**UA, **headers},
                             params={"limit": 100, "expand": "variants"}, timeout=20)
            log(f"  try {name}: HTTP {r.status_code}")
            if r.status_code == 200 and "results" in r.json():
                return normalize(r.json()["results"])
            last = f"{name}: HTTP {r.status_code} {r.text[:200]}"
        except Exception as e:
            last = f"{name}: {e}"
    raise RuntimeError("No Swell endpoint worked. Last: " + str(last))


def normalize(results):
    out = {}
    for p in results:
        variants = (p.get("variants") or {}).get("results", []) if isinstance(p.get("variants"), dict) else []
        out[p["id"]] = {
            "name": p.get("name"),
            "slug": p.get("slug"),
            "active": p.get("active", True),
            "price": p.get("price"),
            "sale_price": p.get("sale_price"),
            "stock_level": p.get("stock_level"),
            "stock_status": p.get("stock_status"),
            "variants": {v["id"]: {"name": v.get("name"), "stock": v.get("stock_level"),
                                   "price": v.get("price")} for v in variants},
        }
    return out


# ---------- discord ----------
def post(title, desc, url=None, color=0x5865F2):
    embed = {"title": title, "description": desc[:4000], "color": color}
    if url:
        embed["url"] = url
    try:
        if WEBHOOK:
            r = requests.post(WEBHOOK, json={"embeds": [embed]}, timeout=15)
        elif BOT_TOKEN and CHANNEL_ID:
            r = requests.post(f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages",
                              headers={"Authorization": f"Bot {BOT_TOKEN}"},
                              json={"embeds": [embed]}, timeout=15)
        else:
            log("[no discord configured]", title, desc)
            return
        if r.status_code >= 300:
            log("discord error", r.status_code, r.text[:200])
    except Exception as e:
        log("discord exception", e)


def link(p):
    return f"{SITE}/products/{p['slug']}" if p.get("slug") else SITE


def money(x):
    return "n/a" if x is None else f"${x}"


def diff(old, new):
    n = 0
    for pid, p in new.items():
        o = old.get(pid)
        if o is None:
            post("🆕 New product", f"**{p['name']}**\nPrice: {money(p['price'])}\nStock: {p['stock_level']} ({p['stock_status']})",
                 link(p), 0x57F287); n += 1
            continue
        if (o["price"], o["sale_price"]) != (p["price"], p["sale_price"]):
            post("💲 Price change", f"**{p['name']}**\n{money(o['price'])} → {money(p['price'])}"
                 f"\nSale: {money(o['sale_price'])} → {money(p['sale_price'])}", link(p), 0xFEE75C); n += 1
        if (o["stock_level"], o["stock_status"]) != (p["stock_level"], p["stock_status"]):
            post("📦 Stock change", f"**{p['name']}**\n{o['stock_level']} ({o['stock_status']}) → "
                 f"{p['stock_level']} ({p['stock_status']})", link(p), 0xEB459E); n += 1
        for vid, v in p["variants"].items():
            ov = o["variants"].get(vid)
            if ov is None:
                post("🆕 New variant", f"**{p['name']}** — {v['name']}", link(p), 0x57F287); n += 1
            elif ov["stock"] != v["stock"]:
                post("📦 Variant stock", f"**{p['name']}** — {v['name']}\n{ov['stock']} → {v['stock']}",
                     link(p), 0xEB459E); n += 1
        if o["active"] != p["active"]:
            post("🔀 Active status", f"**{p['name']}** is now {'live' if p['active'] else 'hidden'}", link(p)); n += 1
    for pid, o in old.items():
        if pid not in new:
            post("❌ Product removed", f"**{o['name']}**", None, 0xED4245); n += 1
    return n


def main():
    products = fetch_products()
    log(f"fetched {len(products)} products")
    if os.path.exists(STATE_FILE):
        old = json.load(open(STATE_FILE))
        changes = diff(old, products)
        log(f"{changes} change(s) posted")
    else:
        log("first run: saving baseline, no alerts")
        post("✅ Yeezy monitor started", f"Tracking {len(products)} product(s).")
    json.dump(products, open(STATE_FILE, "w"), indent=1, sort_keys=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("FATAL:", e)
        sys.exit(1)
