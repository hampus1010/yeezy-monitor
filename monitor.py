"""Yeezy.com (Swell) monitor -> Discord. Runs once per invocation (GitHub Actions cron)."""
import base64, json, os, re, sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urljoin
import requests

SITE = "https://yeezy.com"
STATE_FILE = "state.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
CHANNEL_ID = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
ROLE_ID = re.sub(r"\D", "", os.environ.get("DISCORD_ROLE_ID", ""))  # numeric id of the @yzy role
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


IMG_RE = re.compile(r'^https?://\S+\.(?:jpe?g|png|webp|gif)(?:\?\S*)?$', re.I)


def find_image(obj, depth=0):
    """Return first image-looking URL anywhere in a Swell object (images, variants, content...)."""
    if depth > 6:
        return None
    if isinstance(obj, str):
        return obj if IMG_RE.match(obj) else None
    if isinstance(obj, dict):
        url = obj.get("url")
        if isinstance(url, str) and url.startswith("http") and (
                IMG_RE.match(url) or "cdn.schema.io" in url or "/images/" in url):
            return url
        for v in obj.values():
            r = find_image(v, depth + 1)
            if r:
                return r
    if isinstance(obj, list):
        for v in obj:
            r = find_image(v, depth + 1)
            if r:
                return r
    return None


def first_image(p):
    return find_image(p.get("images")) or find_image(p.get("variants")) or find_image(p)


OG_RE = re.compile(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', re.I)


def page_image(slug):
    """Fallback: read og:image from the product page."""
    try:
        r = requests.get(f"{SITE}/products/{slug}", headers=UA, timeout=15)
        m = OG_RE.search(r.text)
        return m.group(1) if m else None
    except Exception as e:
        log("page_image failed:", e)
        return None


RAW = []


def normalize(results):
    RAW[:] = results
    out = {}
    for p in results:
        variants = (p.get("variants") or {}).get("results", []) if isinstance(p.get("variants"), dict) else []
        out[p["id"]] = {
            "name": p.get("name"),
            "slug": p.get("slug"),
            "image": first_image(p),
            "created": p.get("date_created") or "",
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
TZ = ZoneInfo("Europe/Stockholm")
MONTHS = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


def fmt_date(x=None):
    """ISO string (or now) -> '20 dec 2026 23:13' in Swedish time."""
    try:
        d = datetime.fromisoformat(x.replace("Z", "+00:00")) if x else datetime.now(timezone.utc)
        d = d.astimezone(TZ)
        return f"{d.day} {MONTHS[d.month - 1]} {d.year} {d:%H:%M}"
    except Exception:
        return x or "n/a"


# "thumbnail" = small picture top right, "large" = big picture under the text
IMAGE_STYLE = os.environ.get("IMAGE_STYLE", "").strip().lower() or "thumbnail"
TEST_MODE = os.environ.get("TEST_LAST", "").strip() in ("1", "true")
MAGIC = [(b"\x89PNG", "image/png", "png"), (b"\xff\xd8\xff", "image/jpeg", "jpg"),
         (b"RIFF", "image/webp", "webp"), (b"GIF8", "image/gif", "gif")]


def download_image(url):
    """Download image bytes so we can attach them. Returns ((data, name, ctype), reason)."""
    try:
        r = requests.get(url, headers={**UA, "Referer": SITE + "/", "Origin": SITE,
                                       "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8"},
                         timeout=20)
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        data = r.content
        if not data or len(data) > 7_500_000:
            return None, f"bad size {len(data)} bytes"
        for sig, ctype, ext in MAGIC:
            if data.startswith(sig):
                return (data, f"product.{ext}", ctype), "ok"
        return None, f"not an image ({r.headers.get('Content-Type', '?')})"
    except Exception as e:
        return None, f"error {e}"


def post(title, desc, url=None, color=0x5865F2, image=None, ping=False):
    files = None
    thumb = None
    if image:
        got, reason = download_image(image)
        log(f"image {image}: {reason}")
        if got:
            data, fname, ct = got
            thumb = f"attachment://{fname}"
            files = {"files[0]": (fname, data, ct)}
        else:
            thumb = image   # let Discord try to fetch it itself
        if TEST_MODE:
            desc += f"\nImage: {'attached' if got else 'failed (' + reason + ')'}"
    if url and url != SITE:
        desc += f"\n\n[Buy on yeezy.com]({url})"
    embed = {"title": title, "description": desc[:4000], "color": color,
             "footer": {"text": f"yeezy.com  |  {fmt_date()}"}}
    if url:
        embed["url"] = url
    if thumb:
        embed["image" if IMAGE_STYLE == "large" else "thumbnail"] = {"url": thumb}
    payload = {"embeds": [embed]}
    if ping and ROLE_ID:
        payload["content"] = f"<@&{ROLE_ID}>"
        payload["allowed_mentions"] = {"roles": [ROLE_ID]}
    try:
        if WEBHOOK:
            endpoint, headers = WEBHOOK, {}
        elif BOT_TOKEN and CHANNEL_ID:
            endpoint = f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages"
            headers = {"Authorization": f"Bot {BOT_TOKEN}"}
        else:
            log("[no discord configured]", title, desc)
            return
        if files:
            r = requests.post(endpoint, headers=headers, files=files,
                              data={"payload_json": json.dumps(payload)}, timeout=30)
        else:
            r = requests.post(endpoint, headers=headers, json=payload, timeout=15)
        if r.status_code >= 300:
            log("discord error", r.status_code, r.text[:200])
    except Exception as e:
        log("discord exception", e)


def link(p):
    return f"{SITE}/products/{p['slug']}" if p.get("slug") else SITE


def stock(level, status):
    parts = [f"{level:,}"] if isinstance(level, (int, float)) else []
    if status:
        parts.append(str(status).replace("_", " ").capitalize())
    return " / ".join(parts) or "n/a"


def money(x):
    return "n/a" if x is None else f"${x:,.2f}"


def unit_price(p):
    return p["sale_price"] if p.get("sale_price") else p["price"]


def diff(old, new):
    n = 0
    for pid, p in new.items():
        o = old.get(pid)
        img = p.get("image")
        if o is None:
            p["sold"], p["revenue"] = 0, 0
            post("New product",
                 f"**{p['name']}**\nPrice: {money(p['price'])}\n"
                 f"Stock: {stock(p['stock_level'], p['stock_status'])}",
                 link(p), 0x57F287, image=img, ping=True); n += 1
            continue
        p["sold"], p["revenue"] = o.get("sold", 0), o.get("revenue", 0)

        if (o["price"], o["sale_price"]) != (p["price"], p["sale_price"]):
            post("Price change",
                 f"**{p['name']}**\nPrice: {money(o['price'])} -> {money(p['price'])}"
                 f"\nSale: {money(o['sale_price'])} -> {money(p['sale_price'])}",
                 link(p), 0xFEE75C, image=img); n += 1

        if o["active"] != p["active"]:
            state = "now ACTIVE" if p["active"] else "now inactive"
            post("Visibility change", f"**{p['name']}** is {state}",
                 link(p), 0xEB459E, image=img, ping=bool(p["active"])); n += 1

        if (o["stock_level"], o["stock_status"]) != (p["stock_level"], p["stock_status"]):
            lines = [f"**{p['name']}**", f"Price: {money(unit_price(p))}",
                     f"Stock: {stock(p['stock_level'], p['stock_status'])}"]
            ol, nl = o["stock_level"], p["stock_level"]
            if isinstance(ol, (int, float)) and isinstance(nl, (int, float)) and ol != nl:
                lines.append(f"Stock change: {ol:,} -> {nl:,}")
                if ol > nl:
                    sold = ol - nl
                    rev = sold * (unit_price(p) or 0)
                    p["sold"] += sold
                    p["revenue"] += rev
                    lines += [f"Units sold: {sold:,}", f"Sale revenue: {money(rev)}",
                              f"Tracked revenue: {money(p['revenue'])} ({p['sold']:,} units since tracking began)"]
                else:
                    lines.append(f"Units added: {nl - ol:,}")
            if o["stock_status"] != p["stock_status"]:
                lines.append(f"Status: {stock(None, o['stock_status'])} -> {stock(None, p['stock_status'])}")
            was_out = not o["stock_level"] and o["stock_status"] != "available"
            now_in = bool(p["stock_level"]) or p["stock_status"] == "available"
            restock = was_out and now_in
            post("Restock" if restock else "Stock change", "\n".join(lines),
                 link(p), 0x57F287 if restock else 0x5865F2, image=img, ping=restock)
            n += 1

        var_lines = []
        for vid, v in p["variants"].items():
            ov = o["variants"].get(vid)
            if ov is None:
                var_lines.append(f"{v['name']}: new (stock {v['stock'] if v['stock'] is not None else 'n/a'})")
            elif ov["stock"] != v["stock"]:
                var_lines.append(f"{v['name']}: {ov['stock'] if ov['stock'] is not None else 'n/a'}"
                                 f" -> {v['stock'] if v['stock'] is not None else 'n/a'}")
        if var_lines:
            more = f"\n(+{len(var_lines) - 15} more)" if len(var_lines) > 15 else ""
            post("Variant stock", f"**{p['name']}**\n" + "\n".join(var_lines[:15]) + more,
                 link(p), 0x5865F2, image=img); n += 1

    for pid, o in old.items():
        if pid not in new:
            post("Product removed", f"**{o['name']}**\nLast price: {money(o['price'])}",
                 SITE, 0xED4245, image=o.get("image")); n += 1
    return n


def main():
    old = None
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                old = json.load(f)
        except Exception as e:
            log("could not read state:", e)

    new = fetch_products()
    log(f"fetched {len(new)} products")

    if os.environ.get("TEST_LAST", "").strip() in ("1", "true"):
        latest = max(new.values(), key=lambda p: p.get("created") or "")
        log("TEST MODE: posting latest product:", latest["name"], latest.get("created"))
        if not latest.get("image") and latest.get("slug"):
            latest["image"] = page_image(latest["slug"])
            log("TEST image from product page:", latest["image"])
        log("TEST image url:", latest.get("image"))
        raw = next((r for r in RAW if r.get("id") == next(k for k, v in new.items() if v is latest)), {})
        log("TEST raw product keys:", sorted(raw.keys()))
        log("TEST raw images:", json.dumps(raw.get("images"))[:600])
        post("TEST - Latest product",
             f"**{latest['name']}**\nPrice: {money(latest['price'])}\n"
             f"Stock: {stock(latest['stock_level'], latest['stock_status'])}\n"
             f"Created: {fmt_date(latest.get('created')) if latest.get('created') else 'n/a'}\n"
             f"Image URL: {latest.get('image') or 'none found'}",
             link(latest), 0x57F287, image=latest.get("image"), ping=True)
        return

    if old is None:
        log("first run: saving baseline, no alerts")
    else:
        n = diff(old, new)
        log(f"{n} change(s) posted")

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(new, f, ensure_ascii=False, indent=1, sort_keys=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("ERROR:", e)
        sys.exit(1)
