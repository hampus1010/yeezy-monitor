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
KEY_RE = re.compile(r'pk_(?:live_|test_)?[A-Za-z0-9]{16,}')
JS_REF_RE = re.compile(r'["\'`(]((?:\.{0,2}/|/)?[A-Za-z0-9_\-./@]+\.(?:js|mjs)(?:\?[^"\'`)\s]*)?)["\'`)]')


def discover_key():
    """Crawl the site's JS (following chunk references) looking for a Swell public key."""
    r = requests.get(SITE, headers=UA, timeout=20)
    r.raise_for_status()
    html = r.text
    log(f"homepage: {len(html)} chars")
    m = KEY_RE.search(html)
    if m:
        log("key found in homepage HTML")
        return None, m.group(0)

    queue = [urljoin(SITE + "/", s) for s in JS_REF_RE.findall(html)]
    seen, store, key = set(), None, None
    while queue and len(seen) < 80 and not key:
        url = queue.pop(0).split("#")[0]
        if url in seen or not url.startswith(SITE):
            continue
        seen.add(url)
        try:
            js = requests.get(url, headers=UA, timeout=30).text
        except Exception as e:
            log("  skip", url, e)
            continue
        log(f"  scanned {url} ({len(js)} chars)")
        m = KEY_RE.search(js)
        if m:
            key = m.group(0)
            log("  >>> key found in", url)
        for sm in re.finditer(r'([a-z0-9-]+)\.swell\.store', js):
            if sm.group(1) not in ("api", "cdn"):
                store = sm.group(1)
        for ref in JS_REF_RE.findall(js):
            queue.append(urljoin(url, ref))
    log(f"scanned {len(seen)} JS files; store hint: {store}; key found: {bool(key)}")
    return store, key


# ---------- fetching products ----------
def candidates(store, key):
    b = lambda s: base64.b64encode(s.encode()).decode()
    yield f"{store}.swell.store/api + raw key", \
        f"https://{store}.swell.store/api/products", {"Authorization": key}
    yield f"{store}.swell.store/api + basic(key)", \
        f"https://{store}.swell.store/api/products", {"Authorization": "Basic " + b(key)}
    yield f"{store}.swell.store/api + basic(key:)", \
        f"https://{store}.swell.store/api/products", {"Authorization": "Basic " + b(key + ":")}
    yield "api.swell.store + basic(store:key)", \
        "https://api.swell.store/products", {"Authorization": "Basic " + b(f"{store}:{key}")}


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
        out[p["id"]]
