#!/usr/bin/env python3
"""Hadas - posts new RSS articles to Discord channels through webhooks.

Modes (python bot.py --mode <mode>):
  test                   send a plain-text test message to all five channels
  initialize             record every article currently in the feeds, post nothing
  poll                   post articles that have not been posted before
  test-some-pics-latest  post the newest some.pics entry to check image display

Webhook URLs and the avatar URL come from environment variables (GitHub
Secrets). Nothing secret is stored in this file or in config.json.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import os
import re
import sys
import time
from calendar import timegm
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SEEN_PATH = BASE_DIR / "seen.json"

MODES = ("test", "initialize", "poll", "test-some-pics-latest")
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 HadasRSS/1.0"
)
FEED_HEADERS = {
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}
PAGE_HEADERS = {
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})

DEFAULT_SETTINGS = {
    "max_posts_per_run": 10,
    "max_seen_per_feed": 1000,
    "description_max_chars": 350,
    "request_timeout_seconds": 25,
    "delay_between_posts_seconds": 1.0,
}

WEBHOOK_RE = re.compile(
    r"^https://(?:(?:canary|ptb)\.)?(?:discord|discordapp)\.com/api/webhooks/\d+/[A-Za-z0-9_\-]+/?$"
)


# --------------------------------------------------------------------------
# Logging (never prints webhook URLs)
# --------------------------------------------------------------------------
_SECRETS: list[str] = []


def register_secret(value: str) -> None:
    value = (value or "").strip()
    if value and value not in _SECRETS:
        _SECRETS.append(value)
        token = value.rstrip("/").rsplit("/", 1)[-1]
        if len(token) > 12 and token not in _SECRETS:
            _SECRETS.append(token)


def scrub(text: object) -> str:
    out = str(text)
    for secret in _SECRETS:
        out = out.replace(secret, "<hidden>")
    return out


def log(message: object = "") -> None:
    print(scrub(message), flush=True)


class Report:
    """Collects warnings, errors and a per-feed summary for the end of the run."""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.rows: list[dict] = []

    def warn(self, message: str) -> None:
        message = scrub(message).replace("\n", " ")
        self.warnings.append(message)
        print(("::warning::" if IN_ACTIONS else "WARNING: ") + message, flush=True)

    def error(self, message: str) -> None:
        message = scrub(message).replace("\n", " ")
        self.errors.append(message)
        print(("::error::" if IN_ACTIONS else "ERROR: ") + message, flush=True)


REPORT = Report()


def group(title: str) -> None:
    print(f"::group::{scrub(title)}" if IN_ACTIONS else f"\n=== {scrub(title)} ===", flush=True)


def endgroup() -> None:
    if IN_ACTIONS:
        print("::endgroup::", flush=True)


def sleep(seconds: float) -> None:
    time.sleep(seconds)


# --------------------------------------------------------------------------
# Config and history
# --------------------------------------------------------------------------
def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg["settings"] = {**DEFAULT_SETTINGS, **cfg.get("settings", {})}
    cfg.setdefault("bot_name", "Hadas")
    required = ("key", "channel", "name", "webhook_env", "rss_url")
    for feed in cfg.get("feeds", []):
        missing = [k for k in required if not feed.get(k)]
        if missing:
            raise SystemExit(f"config.json: feed {feed.get('key', '?')} is missing {missing}")
    if not cfg.get("feeds"):
        raise SystemExit("config.json: no feeds configured")
    return cfg


def load_seen() -> dict:
    if not SEEN_PATH.exists():
        return {"version": 1, "feeds": {}}
    try:
        with open(SEEN_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"seen.json is not valid JSON ({exc}). Fix or replace it with "
            '{"version": 1, "feeds": {}} and run "initialize" again.'
        )
    if not isinstance(data, dict) or not isinstance(data.get("feeds"), dict):
        raise SystemExit('seen.json has the wrong shape. Expected {"version": 1, "feeds": {...}}.')
    data.setdefault("version", 1)
    return data


def save_seen(seen: dict, original: dict) -> None:
    """Write seen.json only when something changed (avoids pointless commits)."""
    if seen == original:
        return
    tmp = SEEN_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(seen, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, SEEN_PATH)


# --------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------
_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_BLOCK_TAGS = [
    "p", "div", "ul", "ol", "table", "section", "article",
    "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "figure", "figcaption", "pre", "hr",
]
_IMG_URL_IN_TEXT = re.compile(r"https?://\S+?\.(?:jpe?g|png|gif|webp|avif|bmp)(?:\?\S*)?", re.I)


def html_to_text(raw: str | None) -> str:
    """Turn feed HTML into clean plain text. Raw markup never survives."""
    text = raw or ""
    for _ in range(3):  # a second pass handles double-escaped HTML (&lt;p&gt;)
        if not text:
            break
        soup = BeautifulSoup(text, "html.parser")
        for tag in soup(["script", "style", "noscript", "iframe", "svg", "head", "template"]):
            tag.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")
        for tag in soup.find_all(_BLOCK_TAGS):
            tag.insert_before("\n")
            tag.insert_after("\n")
        for li in soup.find_all("li"):
            li.insert_before("\n\u2022 ")
        for row in soup.find_all("tr"):
            row.insert_before("\n")
        text = soup.get_text()
        if not _TAG_RE.search(text):
            break
    text = html.unescape(text)
    text = text.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    # WordPress footer: "The post X appeared first on Y."
    text = re.sub(r"\s*The post\b.*?\bappeared first on\b[^\n]*\s*$", "", text, flags=re.I | re.S)
    text = re.sub(r"\s*\[(?:\u2026|\.\.\.)\]\s*$", "\u2026", text)
    text = _IMG_URL_IN_TEXT.sub("", text)  # bare image URLs are never shown as text
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-\n") + "\u2026"


# --------------------------------------------------------------------------
# Image extraction
# --------------------------------------------------------------------------
_LAZY_ATTRS = (
    "data-src", "data-lazy-src", "data-original", "data-lazy", "data-full-url",
    "data-large-file", "data-orig-file", "data-hi-res-src", "data-img-src",
    "data-image", "data-url", "data-echo", "data-lazy-original",
)
_SRCSET_ATTRS = ("data-srcset", "data-lazy-srcset", "srcset")
_IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|gif|webp|avif|bmp)(?:$|[?#])", re.I)
_JUNK_IMAGE_RE = re.compile(
    r"(?:/(?:pixel|spacer|blank|clear|transparent|1x1|beacon)[\w\-]*\.(?:gif|png)"
    r"|[/_\-]1x1[._\-]"
    r"|feedburner\.com/~"
    r"|doubleclick\.net"
    r"|stats\.wp\.com"
    r"|pixel\.wp\.com"
    r"|/wp-includes/images/smilies/"
    r"|s\.w\.org/images/core/emoji"
    r"|gravatar\.com/avatar)",
    re.I,
)


def looks_like_image_url(url: str) -> bool:
    return bool(_IMAGE_EXT_RE.search(url or ""))


def normalize_image_url(url: str | None, base: str) -> str | None:
    """Make an image URL absolute and usable, or return None if it is junk."""
    if not url:
        return None
    url = html.unescape(url).strip().strip("\"'")
    if not url or url.startswith(("data:", "blob:", "javascript:")):
        return None
    absolute = urljoin(base, url)
    parts = urlparse(absolute)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    path = parts.path.lower()
    if path.endswith((".svg", ".ico")):
        return None
    if _JUNK_IMAGE_RE.search(absolute):
        return None
    return requests.utils.requote_uri(absolute)


def _best_from_srcset(value: str) -> str | None:
    """Return the largest candidate URL in a srcset attribute."""
    best_url, best_score = None, -1.0
    for part in re.split(r",\s+|,$", value.strip()):
        pieces = part.strip().split()
        if not pieces:
            continue
        url = pieces[0]
        score = 0.0
        if len(pieces) > 1:
            m = re.match(r"^(\d+(?:\.\d+)?)([wx])$", pieces[1])
            if m:
                score = float(m.group(1)) * (1 if m.group(2) == "w" else 1000)
        if score > best_score:
            best_url, best_score = url, score
    return best_url


def _int_attr(tag, name: str) -> int | None:
    m = re.match(r"^\s*(\d+)", str(tag.get(name) or ""))
    return int(m.group(1)) if m else None


def images_from_html(markup: str, base: str) -> list[tuple[str, str]]:
    """Find images in HTML, handling lazy-loading attributes and srcset."""
    results: list[tuple[str, str]] = []
    if not markup:
        return results
    soup = BeautifulSoup(markup, "html.parser")
    # Also read markup that was escaped one extra time (&lt;img ...&gt;).
    if not soup.find(["img", "source"]) and "&lt;img" in markup.lower():
        soup = BeautifulSoup(html.unescape(markup), "html.parser")
    for tag in soup.find_all(["img", "source"]):
        width, height = _int_attr(tag, "width"), _int_attr(tag, "height")
        if (width is not None and width <= 2) or (height is not None and height <= 2):
            continue  # tracking pixel
        if width is not None and height is not None and width < 32 and height < 32:
            continue  # tiny icon
        chosen, label = None, ""
        for attr in _SRCSET_ATTRS:
            if tag.get(attr):
                candidate = normalize_image_url(_best_from_srcset(str(tag[attr])), base)
                if candidate:
                    chosen, label = candidate, f"<{tag.name}> {attr}"
                    break
        if not chosen:
            for attr in _LAZY_ATTRS + ("src",):
                if tag.get(attr):
                    candidate = normalize_image_url(str(tag[attr]), base)
                    if candidate:
                        chosen, label = candidate, f"<{tag.name}> {attr}"
                        break
        if chosen:
            results.append((chosen, label))
    return results


def collect_images(entry, base: str) -> list[tuple[str, str]]:
    """Every usable image found in the entry, best first, as (url, where-found)."""
    found: list[tuple[str, str]] = []

    def add(url, label):
        norm = normalize_image_url(url, base)
        if norm and all(norm != existing for existing, _ in found):
            found.append((norm, label))

    for media in entry.get("media_content") or []:
        url = media.get("url")
        kind = (media.get("type") or "").lower()
        medium = (media.get("medium") or "").lower()
        if not url or medium in ("video", "audio") or kind.startswith(("video/", "audio/")):
            continue
        if medium == "image" or kind.startswith("image/") or looks_like_image_url(url):
            add(url, "media:content")

    for enc in entry.get("enclosures") or []:
        url = enc.get("href") or enc.get("url")
        kind = (enc.get("type") or "").lower()
        if url and (kind.startswith("image/") or (not kind and looks_like_image_url(url))):
            add(url, "enclosure")
    for link in entry.get("links") or []:
        if link.get("rel") == "enclosure":
            kind = (link.get("type") or "").lower()
            url = link.get("href")
            if url and (kind.startswith("image/") or (not kind and looks_like_image_url(url))):
                add(url, "enclosure")

    markups: list[tuple[str, str]] = []
    for item in entry.get("content") or []:
        markups.append((item.get("value") or "", "content:encoded"))
    markups.append((entry.get("summary") or "", "description"))
    detail = entry.get("summary_detail") or {}
    if detail.get("value") and detail.get("value") != entry.get("summary"):
        markups.append((detail["value"], "description"))
    for markup, source in markups:
        for url, label in images_from_html(markup, base):
            add(url, f"{source} {label}")

    thumbs = sorted(
        entry.get("media_thumbnail") or [],
        key=lambda t: -(int(t.get("width") or 0) if str(t.get("width") or "").isdigit() else 0),
    )
    for thumb in thumbs:
        add(thumb.get("url"), "media:thumbnail")

    itunes = entry.get("image")
    if isinstance(itunes, dict):
        add(itunes.get("href") or itunes.get("url"), "image tag")

    return found


def fetch_page_image(page_url: str, timeout: float) -> str | None:
    """Fallback: read og:image from the article page."""
    resp = SESSION.get(page_url, headers=PAGE_HEADERS, timeout=timeout, stream=True)
    try:
        if resp.status_code != 200:
            log(f"  og:image fallback: page returned HTTP {resp.status_code}")
            return None
        chunks, size = [], 0
        for chunk in resp.iter_content(chunk_size=32768):
            chunks.append(chunk)
            size += len(chunk)
            if size > 400_000 or b"</head>" in chunk.lower():
                break
        body = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
    finally:
        resp.close()
    soup = BeautifulSoup(body, "html.parser")
    for prop in ("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src"):
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if tag and tag.get("content"):
            url = normalize_image_url(tag["content"], page_url)
            if url:
                return url
    return None


def find_image(feed: dict, entry, settings: dict) -> tuple[tuple[str, str] | None, list[tuple[str, str]]]:
    base = entry.get("link") or feed["rss_url"]
    candidates = collect_images(entry, base)
    if candidates:
        return candidates[0], candidates
    if feed.get("og_image_fallback") and entry.get("link"):
        try:
            url = fetch_page_image(entry["link"], settings["request_timeout_seconds"])
        except requests.RequestException as exc:
            log(f"  og:image fallback failed: {exc}")
            url = None
        if url:
            return (url, "og:image (article page)"), candidates
    return None, candidates


# --------------------------------------------------------------------------
# Feed reading
# --------------------------------------------------------------------------
class FeedError(Exception):
    pass


def fetch_feed(url: str, timeout: float):
    last_problem = "unknown error"
    response = None
    for attempt in range(1, 4):
        try:
            response = SESSION.get(url, headers=FEED_HEADERS, timeout=timeout)
        except requests.RequestException as exc:
            last_problem = f"network error: {exc}"
        else:
            if response.status_code == 200:
                break
            last_problem = f"HTTP {response.status_code}"
            if response.status_code not in (429, 500, 502, 503, 504):
                raise FeedError(last_problem)
        response = None
        if attempt < 3:
            sleep(3 * attempt)
    if response is None:
        raise FeedError(f"{last_problem} (after 3 attempts)")
    parsed = feedparser.parse(response.content, sanitize_html=False, resolve_relative_uris=False)
    if not parsed.entries:
        reason = getattr(parsed, "bozo_exception", None)
        raise FeedError(f"no entries could be read from the response ({reason or 'feed is empty'})")
    return parsed


def entry_key(entry) -> str:
    key = entry.get("id") or entry.get("guid") or entry.get("link")
    if not key:
        key = "hash:" + hashlib.sha1(
            ((entry.get("title") or "") + (entry.get("summary") or "")).encode("utf-8", "replace")
        ).hexdigest()
    return str(key).strip()


def entry_timestamp(entry) -> int | None:
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(field)
        if value:
            try:
                ts = timegm(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if ts <= time.time() + 86400:
                return ts
    return None


def chronological(keyed: list[tuple[str, object]]) -> list[tuple[str, object]]:
    """Oldest first, so Discord shows articles in the order they were published."""
    indexed = list(enumerate(keyed))
    if all(entry_timestamp(item[1]) is not None for _, item in indexed):
        indexed.sort(key=lambda p: (entry_timestamp(p[1][1]), -p[0]))
    else:
        indexed.sort(key=lambda p: -p[0])  # feeds list newest first
    return [item for _, item in indexed]


# --------------------------------------------------------------------------
# Discord
# --------------------------------------------------------------------------
class DiscordError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def is_valid_webhook(url: str) -> bool:
    return bool(WEBHOOK_RE.match(url or ""))


def get_webhook(feed: dict) -> str | None:
    value = os.environ.get(feed["webhook_env"], "").strip()
    if not value:
        REPORT.error(f"{feed['channel']}: secret {feed['webhook_env']} is empty or missing in the workflow environment")
        return None
    register_secret(value)
    if not is_valid_webhook(value):
        REPORT.error(
            f"{feed['channel']}: secret {feed['webhook_env']} does not look like a Discord webhook URL "
            "(expected https://discord.com/api/webhooks/<id>/<token>)"
        )
        return None
    return value


def post_webhook(webhook: str, payload: dict, timeout: float = 25, retries: int = 5) -> None:
    url = webhook + ("&" if "?" in webhook else "?") + "wait=true"
    for attempt in range(1, retries + 1):
        try:
            resp = SESSION.post(url, json=payload, timeout=timeout)
        except requests.RequestException as exc:
            if attempt == retries:
                raise DiscordError(f"network error: {scrub(exc)}")
            sleep(2 * attempt)
            continue
        if resp.status_code in (200, 204):
            remaining = resp.headers.get("X-RateLimit-Remaining")
            reset_after = resp.headers.get("X-RateLimit-Reset-After")
            if remaining == "0" and reset_after:
                try:
                    sleep(min(float(reset_after), 10) + 0.2)
                except ValueError:
                    pass
            return
        if resp.status_code == 429:
            wait = 2.0
            try:
                wait = float(resp.json().get("retry_after", wait))
            except (ValueError, AttributeError):
                try:
                    wait = float(resp.headers.get("Retry-After", wait))
                except ValueError:
                    pass
            if wait > 60:
                raise DiscordError(f"rate limited for {wait:.0f}s, giving up for this run", 429)
            log(f"  Discord rate limit hit, waiting {wait:.1f}s (attempt {attempt}/{retries})")
            sleep(wait + 0.5)
            continue
        if 500 <= resp.status_code < 600:
            if attempt == retries:
                raise DiscordError(f"Discord server error HTTP {resp.status_code}", resp.status_code)
            sleep(2 * attempt)
            continue
        raise DiscordError(f"HTTP {resp.status_code}: {scrub(resp.text[:300])}", resp.status_code)
    raise DiscordError("gave up after repeated rate limits", 429)


def base_payload(cfg: dict, avatar: str | None) -> dict:
    payload: dict = {"username": cfg["bot_name"], "allowed_mentions": {"parse": []}}
    if avatar:
        payload["avatar_url"] = avatar
    return payload


def build_embed(feed: dict, entry, settings: dict, image_url: str | None) -> dict:
    link = (entry.get("link") or "").strip()
    title = html_to_text(entry.get("title")).replace("\n", " ").strip()
    if not title:
        title = f"New post from {feed['name']}"
    description = html_to_text(entry.get("summary"))
    if not description:
        for item in entry.get("content") or []:
            description = html_to_text(item.get("value"))
            if description:
                break
    if description.strip().lower() == title.lower():
        description = ""
    description = shorten(description, int(settings["description_max_chars"]))

    embed: dict = {
        "title": shorten(title, 256),
        "color": int(str(feed.get("color", "#5865F2")).lstrip("#"), 16),
        "author": {"name": feed["name"]},
    }
    if feed.get("website"):
        embed["author"]["url"] = feed["website"]
    if link.startswith(("http://", "https://")):
        embed["url"] = link
    if description:
        embed["description"] = description
    ts = entry_timestamp(entry)
    if ts:
        embed["timestamp"] = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if image_url:
        embed["image"] = {"url": image_url}
    return embed


def build_message(feed: dict, entry, settings: dict, image_url: str | None) -> tuple[str | None, dict]:
    """Return (caption, embed). Feeds with style "picture" get a clean image-only embed."""
    if feed.get("style") == "picture" and image_url:
        embed: dict = {"image": {"url": image_url}}
        link = (entry.get("link") or "").strip()
        if link.startswith(("http://", "https://")):
            embed["url"] = link  # kept for Discord, never shown as text
        caption = None
        if feed.get("show_caption", True):
            text = html_to_text(entry.get("title")).replace("\n", " ").strip()
            if text and not text.lower().startswith(("http://", "https://")):
                caption = shorten(text, 200)
        return caption, embed
    return None, build_embed(feed, entry, settings, image_url)


def deliver_embed(cfg: dict, avatar: str | None, webhook: str, embed: dict, settings: dict,
                  content: str | None = None, fallback: dict | None = None) -> None:
    payload = base_payload(cfg, avatar)
    if content:
        payload["content"] = content
    payload["embeds"] = [embed]
    try:
        post_webhook(webhook, payload, timeout=settings["request_timeout_seconds"])
    except DiscordError as exc:
        # A rejected image should not block the article: retry once without it.
        if exc.status == 400 and "image" in embed:
            log(f"  Discord rejected the embed ({exc}); retrying without the image")
            plain = copy.deepcopy(payload)
            if fallback is not None:
                plain["embeds"] = [fallback]
            else:
                plain["embeds"][0].pop("image", None)
            post_webhook(webhook, plain, timeout=settings["request_timeout_seconds"])
            return
        raise


def send_entry(cfg: dict, avatar: str | None, webhook: str, feed: dict, entry, settings: dict,
               image_url: str | None) -> None:
    caption, embed = build_message(feed, entry, settings, image_url)
    fallback = build_embed(feed, entry, settings, None) if feed.get("style") == "picture" else None
    deliver_embed(cfg, avatar, webhook, embed, settings, content=caption, fallback=fallback)


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------
def run_test(cfg: dict, avatar: str | None) -> None:
    for feed in cfg["feeds"]:
        row = {"channel": feed["channel"], "result": "not sent"}
        REPORT.rows.append(row)
        webhook = get_webhook(feed)
        if not webhook:
            row["result"] = "FAILED: secret missing or invalid"
            continue
        payload = base_payload(cfg, avatar)
        payload["content"] = (
            f"\u2705 {cfg['bot_name']} test message for {feed['channel']}. "
            f"If you can see this with the name {cfg['bot_name']} and its profile picture, this webhook works."
        )
        try:
            post_webhook(webhook, payload, timeout=cfg["settings"]["request_timeout_seconds"])
        except DiscordError as exc:
            REPORT.error(f"{feed['channel']}: test message FAILED - {exc}")
            row["result"] = f"FAILED: {exc}"
        else:
            log(f"{feed['channel']}: test message delivered to Discord (HTTP success)")
            row["result"] = "sent"
        sleep(cfg["settings"]["delay_between_posts_seconds"])


def process_feed(cfg: dict, feed: dict, seen: dict, avatar: str | None, mode: str) -> dict:
    settings = cfg["settings"]
    row = {"channel": feed["channel"], "fetched": 0, "new": 0, "posted": 0, "note": ""}
    webhook = None
    if mode == "poll":
        webhook = get_webhook(feed)
        if not webhook:
            row["note"] = "webhook secret missing/invalid"
            return row
    try:
        parsed = fetch_feed(feed["rss_url"], settings["request_timeout_seconds"])
    except FeedError as exc:
        REPORT.warn(f"{feed['channel']}: could not read {feed['rss_url']} - {exc}")
        row["note"] = f"feed error: {exc}"
        row["failed_fetch"] = True
        return row

    keyed = [(entry_key(e), e) for e in parsed.entries]
    row["fetched"] = len(keyed)
    log(f"Checked {feed['rss_url']} - {len(keyed)} entries in feed")

    history = seen["feeds"].get(feed["key"])
    cap = int(settings["max_seen_per_feed"])

    if mode == "initialize" or history is None:
        history = list(history or [])
        known = set(history)
        added = 0
        for key, _ in chronological(keyed):
            if key not in known:
                history.append(key)
                known.add(key)
                added += 1
        seen["feeds"][feed["key"]] = history[-cap:]
        if mode == "poll":
            log(f"First run for this feed: recorded {added} existing entries without posting any of them")
            row["note"] = f"first run, recorded {added} existing entries"
        else:
            log(f"Recorded {added} entries as already seen (nothing was posted)")
            row["note"] = f"recorded {added} entries"
        return row

    known = set(history)
    fresh = [
        (key, entry) for key, entry in keyed
        if key not in known and (entry.get("link") or "") not in known
    ]
    fresh = chronological(fresh)
    row["new"] = len(fresh)
    if not fresh:
        log("No new entries")
        return row

    limit = int(settings["max_posts_per_run"])
    if len(fresh) > limit:
        skipped = fresh[:-limit]
        fresh = fresh[-limit:]
        log(f"{len(skipped)} older new entries exceed the per-run limit of {limit}; marking them as seen without posting")
        for key, _ in skipped:
            history.append(key)
        row["note"] = f"skipped {len(skipped)} extra older entries"

    log(f"{len(fresh)} new entries to post")
    for key, entry in fresh:
        title = html_to_text(entry.get("title")).replace("\n", " ")
        chosen, candidates = find_image(feed, entry, settings)
        image_url = chosen[0] if chosen else None
        if image_url:
            log(f"  [{title[:70]}] image: {image_url} (from {chosen[1]})")
        else:
            log(f"  [{title[:70]}] no image found")
            if feed["key"] == "some_pics":
                REPORT.warn(f"{feed['channel']}: no image found for '{title[:60]}'. Run test-some-pics-latest for details.")
        try:
            send_entry(cfg, avatar, webhook, feed, entry, settings, image_url)
        except DiscordError as exc:
            if exc.status in (401, 403, 404):
                REPORT.error(f"{feed['channel']}: Discord rejected the webhook ({exc}). Check the {feed['webhook_env']} secret.")
                row["note"] = "webhook rejected"
                break
            if exc.status == 400:
                REPORT.error(f"{feed['channel']}: Discord permanently rejected '{title[:60]}' ({exc}); skipping it")
                history.append(key)
                continue
            REPORT.error(f"{feed['channel']}: could not post '{title[:60]}' ({exc}); will retry on the next run")
            row["note"] = "Discord error, will retry"
            break
        history.append(key)
        row["posted"] += 1
        log(f"  Posted to {feed['channel']}: {title[:80]}")
        seen["feeds"][feed["key"]] = history[-cap:]
        sleep(settings["delay_between_posts_seconds"])

    seen["feeds"][feed["key"]] = history[-cap:]
    return row


def run_feeds(cfg: dict, seen: dict, avatar: str | None, mode: str) -> None:
    for feed in cfg["feeds"]:
        group(f"{feed['channel']}  <-  {feed['rss_url']}")
        try:
            row = process_feed(cfg, feed, seen, avatar, mode)
        except Exception as exc:  # one broken feed must not stop the others
            REPORT.error(f"{feed['channel']}: unexpected error - {type(exc).__name__}: {scrub(exc)}")
            row = {"channel": feed["channel"], "fetched": 0, "new": 0, "posted": 0, "note": "unexpected error"}
        finally:
            endgroup()
        REPORT.rows.append(row)


def run_test_some_pics(cfg: dict, avatar: str | None) -> None:
    feed = next((f for f in cfg["feeds"] if f["key"] == "some_pics"), None)
    if not feed:
        REPORT.error("config.json has no feed with key 'some_pics'")
        return
    webhook = get_webhook(feed)
    if not webhook:
        return
    settings = cfg["settings"]
    try:
        parsed = fetch_feed(feed["rss_url"], settings["request_timeout_seconds"])
    except FeedError as exc:
        REPORT.error(f"{feed['channel']}: could not read {feed['rss_url']} - {exc}")
        return
    entries = parsed.entries
    stamped = [(entry_timestamp(e), i, e) for i, e in enumerate(entries)]
    if all(ts is not None for ts, _, _ in stamped):
        _, _, entry = max(stamped, key=lambda s: (s[0], -s[1]))
    else:
        entry = entries[0]
    title = html_to_text(entry.get("title")).replace("\n", " ")
    log(f"Feed has {len(entries)} entries. Testing the latest one: '{title}'")
    log(f"Article link: {entry.get('link')}")
    chosen, candidates = find_image(feed, entry, settings)
    log(f"Image candidates found in the RSS entry: {len(candidates)}")
    for url, where in candidates:
        log(f"  - {url}   (from {where})")
    if chosen:
        log(f"Image that will be sent to Discord: {chosen[0]}   (from {chosen[1]})")
    else:
        REPORT.error(
            "No image could be found for this entry. See the debug lines below and send them to your helper."
        )
        log(f"Entry fields available: {sorted(entry.keys())}")
        log(f"description (first 600 chars): {(entry.get('summary') or '')[:600]!r}")
        for item in (entry.get("content") or [])[:1]:
            log(f"content (first 600 chars): {(item.get('value') or '')[:600]!r}")
        log(f"media_content: {entry.get('media_content')}")
        log(f"media_thumbnail: {entry.get('media_thumbnail')}")
        log(f"enclosures: {entry.get('enclosures')}")
    try:
        send_entry(cfg, avatar, webhook, feed, entry, settings, chosen[0] if chosen else None)
    except DiscordError as exc:
        REPORT.error(f"{feed['channel']}: could not post the test entry - {exc}")
        return
    if chosen:
        log(f"Posted the latest some.pics entry to {feed['channel']}. Now look at the channel in Discord: the picture should appear inside the message.")
    else:
        log(f"Posted the latest some.pics entry to {feed['channel']} WITHOUT a picture (none was found, see the error above).")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
def write_step_summary(mode: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"### Hadas - mode: `{mode}`", ""]
    if mode == "test":
        lines += ["| Channel | Result |", "|---|---|"]
        lines += [f"| {r['channel']} | {r['result']} |" for r in REPORT.rows]
    else:
        lines += ["| Channel | In feed | New | Posted | Note |", "|---|---|---|---|---|"]
        lines += [
            f"| {r['channel']} | {r.get('fetched', '')} | {r.get('new', '')} | {r.get('posted', '')} | {r.get('note', '')} |"
            for r in REPORT.rows
        ]
    if REPORT.errors:
        lines += ["", "**Errors**", ""] + [f"- {e}" for e in REPORT.errors]
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hadas RSS to Discord bot")
    parser.add_argument("--mode", required=True, choices=MODES)
    args = parser.parse_args(argv)
    mode = args.mode

    cfg = load_config()
    avatar = os.environ.get("AVATAR_URL", "").strip() or None
    if avatar:
        register_secret(avatar)
    else:
        REPORT.warn("AVATAR_URL is empty or missing: posts will use Discord's default picture")
    log(f"Hadas starting in mode '{mode}' ({len(cfg['feeds'])} feeds configured)")

    seen = load_seen()
    original = copy.deepcopy(seen)

    try:
        if mode == "test":
            run_test(cfg, avatar)
        elif mode == "test-some-pics-latest":
            run_test_some_pics(cfg, avatar)
        else:
            run_feeds(cfg, seen, avatar, mode)
    finally:
        if mode in ("poll", "initialize"):
            save_seen(seen, original)

    # Summary
    group("Summary")
    if mode == "test":
        for row in REPORT.rows:
            log(f"{row['channel']}: {row['result']}")
    elif mode in ("poll", "initialize"):
        for row in REPORT.rows:
            log(
                f"{row['channel']}: {row.get('fetched', 0)} in feed, {row.get('new', 0)} new, "
                f"{row.get('posted', 0)} posted. {row.get('note', '')}".rstrip()
            )
        total = sum(r.get("posted", 0) for r in REPORT.rows)
        log(f"Total posted this run: {total}")
    endgroup()
    write_step_summary(mode)

    feeds_total = len(cfg["feeds"])
    failed_fetches = sum(1 for r in REPORT.rows if r.get("failed_fetch"))
    if mode in ("poll", "initialize") and failed_fetches == feeds_total:
        REPORT.error("Every feed failed to load")
    return 1 if REPORT.errors else 0


if __name__ == "__main__":
    sys.exit(main())
