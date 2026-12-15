#!/usr/bin/env python3
"""
FirstCry stock & price watcher  ->  Telegram alerts.

Watches the exact product pages listed in watchlist.txt and messages you when
one comes IN STOCK (or its price drops). Runs 24/7 on GitHub Actions.

Files it uses (all in the repo root):
  watchlist.txt  - the products you care about (you edit this)
  config.json    - optional settings (you rarely edit this)
  state.json     - the bot's memory (the bot edits this, don't touch)
"""
from __future__ import annotations

import html as htmllib
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
WATCHLIST_FILE = ROOT / "watchlist.txt"
CONFIG_FILE = ROOT / "config.json"
STATE_FILE = ROOT / "state.json"

IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_CONFIG = {
    "poll_seconds": 90,               # time between checks of the whole list
    "jitter_percent": 20,             # +/- randomness so requests don't look robotic
    "fetch_mode": "auto",             # "http" | "browser" | "auto" (http first, browser if http can't tell)
    "notify_out_of_stock": False,     # also message when an alerted item sells out again
    "notify_price_drop": True,        # message when an in-stock item gets cheaper
    "min_price_drop_rupees": 1,
    "heartbeat_hour_ist": 9,          # one "bot is alive" summary per day at/after this hour; -1 = off
    "health_alert_after_cycles": 8,   # tell me if NOTHING is readable for this many checks in a row
    "unreadable_item_after_cycles": 30,
    "max_runtime_seconds": 20700,     # 5h45m, then the next scheduled run takes over
    "request_timeout": 25,
}

DRY_RUN = os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")
RUN_ONCE = os.getenv("RUN_ONCE", "").lower() in ("1", "true", "yes")

STOP = False  # set by SIGTERM/SIGINT so we can save state before GitHub kills the job


def log(msg: str) -> None:
    print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] {msg}", flush=True)


def _handle_signal(signum, _frame):
    global STOP
    STOP = True
    log(f"Signal {signum} received - finishing up and saving state.")


# --------------------------------------------------------------------------
# Config, watchlist, state
# --------------------------------------------------------------------------

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            user = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if not isinstance(user, dict):
                raise ValueError("top level must be an object { }")
            for key, val in user.items():
                if key.startswith("_"):
                    continue
                if key not in cfg:
                    log(f"config.json: unknown setting '{key}' ignored")
                    continue
                try:
                    if isinstance(DEFAULT_CONFIG[key], bool) and isinstance(val, str):
                        cfg[key] = val.strip().lower() in ("true", "1", "yes", "on")
                    else:
                        cfg[key] = type(DEFAULT_CONFIG[key])(val)
                except (TypeError, ValueError):
                    log(f"config.json: bad value for '{key}', using default")
        except Exception as exc:  # noqa: BLE001
            log(f"config.json is invalid ({exc}); using defaults")
    if cfg["fetch_mode"] not in ("http", "browser", "auto"):
        log("config.json: fetch_mode must be http, browser or auto; using auto")
        cfg["fetch_mode"] = "auto"
    if os.getenv("MAX_RUNTIME_SECONDS"):
        try:
            cfg["max_runtime_seconds"] = int(os.environ["MAX_RUNTIME_SECONDS"])
        except ValueError:
            pass
    cfg["poll_seconds"] = max(30, int(cfg["poll_seconds"]))
    return cfg


PID_RE = re.compile(r"/(\d{4,})/product-detail", re.I)
SLUG_RE = re.compile(r"/([^/]+)/\d{4,}/product-detail", re.I)


@dataclass
class Product:
    pid: str
    url: str                       # safe-to-request URL ('#' in the name encoded)
    max_price: Optional[float] = None
    slug_name: str = ""


def to_number(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^\d.]", "", str(value).replace(",", ""))
    if not cleaned or cleaned == ".":
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def normalize_url(url: str) -> str:
    """FirstCry names can contain '#' (e.g. '#73-250'). In a URL, '#' starts a
    fragment and everything after it is dropped, so we must encode it."""
    url = url.strip()
    idx = url.lower().find("/product-detail")
    if idx != -1:
        url = url[: idx + len("/product-detail")]   # drop any ?query / #fragment after the page
    return url.replace("#", "%23").replace(" ", "%20")


def parse_watch_line(line: str) -> tuple[Optional[Product], Optional[str]]:
    """Returns (product, warning). Blank lines and lines starting with # are comments."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None, None
    tokens = line.split()
    url = tokens[0]
    if not url.lower().startswith(("http://", "https://")):
        return None, f"ignored (doesn't start with https://): {line[:80]}"
    m = PID_RE.search(url)
    if not m:
        return None, f"ignored (not a FirstCry product link ending in /<number>/product-detail): {line[:80]}"
    max_price = None
    warn = None
    for tok in tokens[1:]:
        if tok.lower().startswith("max="):
            max_price = to_number(tok[4:])
            if max_price is None:
                warn = f"bad max= value on line: {line[:80]}"
        else:
            warn = f"unknown option '{tok}' ignored (only max=NUMBER is supported)"
    sm = SLUG_RE.search(url)
    slug_name = ""
    if sm:
        slug_name = unquote(sm.group(1)).replace("-", " ").strip().title()
    return Product(pid=m.group(1), url=normalize_url(url), max_price=max_price, slug_name=slug_name), warn


def load_watchlist() -> tuple[list[Product], list[str]]:
    products: list[Product] = []
    warnings: list[str] = []
    seen: set[str] = set()
    if not WATCHLIST_FILE.exists():
        return products, ["watchlist.txt not found"]
    for raw in WATCHLIST_FILE.read_text(encoding="utf-8").splitlines():
        product, warn = parse_watch_line(raw)
        if warn:
            warnings.append(warn)
        if product is None:
            continue
        if product.pid in seen:
            warnings.append(f"duplicate ignored: {product.pid}")
            continue
        seen.add(product.pid)
        products.append(product)
    return products, warnings


def default_state() -> dict:
    return {"version": 2, "products": {}, "health": {"down": False, "since": ""}, "last_heartbeat": ""}


def load_state() -> dict:
    state = default_state()
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in ("products", "health", "last_heartbeat"):
                    if key in data:
                        state[key] = data[key]
        except Exception as exc:  # noqa: BLE001
            log(f"state.json unreadable ({exc}); starting fresh")
    if not isinstance(state["products"], dict):
        state["products"] = {}
    if not isinstance(state["health"], dict):
        state["health"] = {"down": False, "since": ""}
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


# --------------------------------------------------------------------------
# Reading a product page
# --------------------------------------------------------------------------

@dataclass
class Reading:
    status: str = "unknown"        # in_stock | out_of_stock | unknown
    price: Optional[float] = None
    mrp: Optional[float] = None
    left: Optional[int] = None
    name: str = ""
    image: str = ""
    source: str = ""               # where the stock answer came from
    error: str = ""                # why status is unknown (http_403, timeout, no_stock_info ...)
    blocked: bool = False
    retry_after: int = 0


_IN = {"instock", "limitedavailability", "onlineonly", "instoreonly", "presale", "preorder", "available"}
_OUT = {"outofstock", "soldout", "discontinued", "unavailable", "oos"}


def map_availability(value) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "in_stock" if value else "out_of_stock"
    key = re.sub(r"[\s_\-]+", "", str(value).strip().lower().rsplit("/", 1)[-1])
    if key in _IN:
        return "in_stock"
    if key in _OUT:
        return "out_of_stock"
    return "unknown"


def clean_title(title: str) -> str:
    t = (title or "").strip()
    t = re.sub(r"\s+for\s+\([^)]*\)\s+Online India.*$", "", t, flags=re.I)
    t = re.sub(r"\s*(?:Online India|Buy at FirstCry|Buy Online).*$", "", t, flags=re.I)
    t = re.sub(r"\s*[-|]\s*\d{5,}\s*$", "", t)
    return t.strip(" -|")


def _walk_json(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk_json(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_json(v)


def _has_type(node: dict, wanted: str) -> bool:
    t = node.get("@type")
    return wanted in t if isinstance(t, list) else t == wanted


def _meta(soup: BeautifulSoup, *names: str) -> str:
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return str(tag["content"]).strip()
    return ""


def parse_html(html: str, pid: str = "") -> Reading:
    """Reads what the page itself says: JSON-LD product data and standard product meta tags."""
    r = Reading()
    soup = BeautifulSoup(html, "html.parser")
    r.name = clean_title(_meta(soup, "og:title") or (soup.title.get_text() if soup.title else ""))
    r.image = _meta(soup, "og:image")

    product_nodes = []
    for tag in soup.find_all("script", type="application/ld+json"):
        raw = (tag.string or tag.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        product_nodes += [n for n in _walk_json(data) if _has_type(n, "Product")]

    chosen = None
    if product_nodes:
        if pid:
            for n in product_nodes:
                hay = " ".join(str(n.get(k, "")) for k in ("url", "sku", "productID", "mpn", "@id"))
                if pid in hay:
                    chosen = n
                    break
        if chosen is None and len(product_nodes) == 1:
            chosen = product_nodes[0]

    if chosen is not None:
        if chosen.get("name") and not r.name:
            r.name = clean_title(str(chosen["name"]))
        img = chosen.get("image")
        if isinstance(img, list) and img:
            img = img[0]
        if isinstance(img, str) and img and not r.image:
            r.image = img
        offers = chosen.get("offers")
        offer_list = offers if isinstance(offers, list) else [offers] if isinstance(offers, dict) else []
        for offer in offer_list:
            if not isinstance(offer, dict):
                continue
            if r.price is None:
                r.price = to_number(offer.get("price", offer.get("lowPrice")))
            status = map_availability(offer.get("availability"))
            if status != "unknown":
                r.status, r.source = status, "json-ld"
                break

    if r.price is None:
        r.price = to_number(_meta(soup, "product:price:amount", "og:price:amount"))
    if r.status == "unknown":
        status = map_availability(_meta(soup, "product:availability", "og:availability"))
        if status != "unknown":
            r.status, r.source = status, "meta"
    if r.status == "unknown":
        r.error = "no_stock_info"
    return r


PRICE_RE = re.compile(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)", re.I)
LEFT_RE = re.compile(r"\b(\d{1,3})\s+left\b", re.I)
_NEG = ("out of stock", "sold out", "currently unavailable", "temporarily unavailable", "notify me", "not available")
_POS = ("add to cart", "buy now", "add to bag")


def parse_rendered_text(text: str) -> Reading:
    """Reads the visible text of the main product block (used by browser mode)."""
    r = Reading(source="rendered-text")
    if not text or not text.strip():
        r.error = "empty_page_text"
        return r
    low = text.lower()
    amounts = [a for a in (to_number(x) for x in PRICE_RE.findall(text)) if a]
    if amounts:
        r.price = amounts[0]
        for extra in amounts[1:4]:
            if extra > r.price:
                r.mrp = extra
                break
    m = LEFT_RE.search(text)
    if m:
        r.left = int(m.group(1))
    neg = any(k in low for k in _NEG)
    pos = any(k in low for k in _POS)
    if neg and not pos:
        r.status = "out_of_stock"
    elif pos and not neg:
        r.status = "in_stock"
    else:
        r.error = "ambiguous_text" if (neg and pos) else "no_stock_info"
    return r


def merge_readings(primary: Reading, secondary: Reading) -> Reading:
    """primary wins; secondary fills gaps."""
    out = Reading(**primary.__dict__)
    if out.status == "unknown" and secondary.status != "unknown":
        out.status, out.source, out.error = secondary.status, secondary.source, ""
    for fld in ("price", "mrp", "left", "name", "image"):
        if not getattr(out, fld) and getattr(secondary, fld):
            setattr(out, fld, getattr(secondary, fld))
    return out


def looks_blocked(html: str) -> bool:
    head = html[:6000].lower()
    markers = ("access denied", "pardon our interruption", "request unsuccessful", "incapsula",
               "attention required", "are you a human", "verify you are human", "captcha")
    return len(html) < 30000 and any(m in head for m in markers)


HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}


class HttpFetcher:
    def __init__(self, cfg: dict):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.timeout = cfg["request_timeout"]

    def fetch_html(self, p: Product) -> tuple[Optional[requests.Response], Reading]:
        try:
            resp = self.session.get(p.url, timeout=self.timeout, allow_redirects=True)
        except requests.Timeout:
            return None, Reading(error="timeout")
        except requests.RequestException as exc:
            return None, Reading(error=f"network_{type(exc).__name__}")
        if resp.status_code >= 400:
            retry = 0
            try:
                retry = int(resp.headers.get("Retry-After", "0"))
            except ValueError:
                pass
            return resp, Reading(error=f"http_{resp.status_code}",
                                 blocked=resp.status_code in (403, 429, 503), retry_after=retry)
        if looks_blocked(resp.text):
            return resp, Reading(error="blocked_page", blocked=True)
        if p.pid not in resp.url:
            return resp, Reading(error="redirected_away")
        return resp, Reading()

    def read(self, p: Product) -> Reading:
        resp, problem = self.fetch_html(p)
        if resp is None or problem.error:
            return problem
        return parse_html(resp.text, p.pid)

    def close(self) -> None:
        self.session.close()


class BrowserFetcher:
    """Real Chromium via Playwright. Slower, but sees what a visitor sees
    (price + ADD TO CART / NOTIFY ME), even when the data is loaded by JavaScript."""

    JS_MAIN = r"""
    () => {
      const want = /(add to cart|buy now|notify me|out of stock|sold out)/i;
      let node = document.querySelector('h1');
      for (let i = 0; node && i < 10; i++) {
        const t = node.innerText || '';
        if (/(₹|Rs\.?)/.test(t) && want.test(t)) return t;
        node = node.parentElement;
      }
      return (document.body && document.body.innerText) || '';
    }
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.pw = self.browser = self.ctx = None
        self.unavailable = False
        self.last_text = ""
        self.last_html = ""

    def _start(self) -> bool:
        if self.unavailable:
            return False
        if self.ctx is not None:
            return True
        try:
            from playwright.sync_api import sync_playwright  # imported lazily
            self.pw = sync_playwright().start()
            self.browser = self.pw.chromium.launch(headless=True, args=["--no-sandbox"])
            self.ctx = self.browser.new_context(
                user_agent=HEADERS["User-Agent"], locale="en-IN", timezone_id="Asia/Kolkata",
                viewport={"width": 1366, "height": 900})
            self.ctx.route("**/*", lambda route: route.abort()
                           if route.request.resource_type in ("image", "media", "font") else route.continue_())
            return True
        except Exception as exc:  # noqa: BLE001
            log(f"Browser mode unavailable ({type(exc).__name__}: {str(exc)[:150]})")
            self.unavailable = True
            self.close()
            return False

    def read(self, p: Product) -> Reading:
        if not self._start():
            return Reading(error="browser_unavailable")
        page = None
        try:
            page = self.ctx.new_page()
            resp = page.goto(p.url, wait_until="domcontentloaded", timeout=45000)
            code = resp.status if resp else 0
            if code >= 400:
                return Reading(error=f"http_{code}", blocked=code in (403, 429, 503))
            try:
                page.wait_for_selector("h1", timeout=20000)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(2500)
            self.last_text = page.evaluate(self.JS_MAIN) or ""
            self.last_html = page.content()
        except Exception as exc:  # noqa: BLE001
            self.close()  # next call starts a fresh browser
            return Reading(error=f"browser_{type(exc).__name__}")
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:  # noqa: BLE001
                    pass
        structured = parse_html(self.last_html, p.pid)
        visible = parse_rendered_text(self.last_text)
        merged = merge_readings(structured, visible)
        if merged.status == "unknown":
            merged.error = visible.error or structured.error
        return merged

    def close(self) -> None:
        for obj, meth in ((self.ctx, "close"), (self.browser, "close"), (self.pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:  # noqa: BLE001
                pass
        self.pw = self.browser = self.ctx = None


class Reader:
    """Picks the right fetcher(s) according to config['fetch_mode']."""

    def __init__(self, cfg: dict):
        self.mode = cfg["fetch_mode"]
        self.http = HttpFetcher(cfg)
        self.browser = BrowserFetcher(cfg) if self.mode in ("browser", "auto") else None

    def read(self, p: Product) -> Reading:
        if self.mode == "browser":
            return self.browser.read(p)
        rd = self.http.read(p)
        if self.mode == "auto" and rd.status == "unknown" and not rd.blocked and self.browser \
                and not self.browser.unavailable:
            rb = self.browser.read(p)
            if rb.status != "unknown":
                return merge_readings(rb, rd)
            rb.name = rb.name or rd.name          # keep the nicer name/image even if stock is unreadable
            rb.image = rb.image or rd.image
            return rb
        return rd

    def close(self) -> None:
        self.http.close()
        if self.browser:
            self.browser.close()


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

def tg_creds() -> tuple[str, list[str]]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chats = [c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    return token, chats


def _scrub(text: str) -> str:
    token, _ = tg_creds()
    return text.replace(token, "***") if token else text


def tg_call(method: str, data: dict | None = None, files: dict | None = None, retries: int = 3):
    token, _ = tg_creds()
    url = f"https://api.telegram.org/bot{token}/{method}"
    body: dict = {}
    for attempt in range(retries):
        try:
            resp = requests.post(url, data=data, files=files, timeout=30)
        except requests.RequestException as exc:
            log(f"Telegram {method} network error: {_scrub(str(exc))[:150]}")
            time.sleep(2 * (attempt + 1))
            continue
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 200:
            return True, body
        if resp.status_code == 429:
            time.sleep(min(int(body.get("parameters", {}).get("retry_after", 5)), 30))
            continue
        log(f"Telegram {method} failed ({resp.status_code}): {_scrub(resp.text)[:200]}")
        return False, body
    return False, body


def _download_image(url: str) -> Optional[bytes]:
    try:
        resp = requests.get(url, headers={**HEADERS, "Referer": "https://www.firstcry.com/"}, timeout=20)
        if resp.status_code == 200 and resp.content and len(resp.content) < 9_000_000:
            return resp.content
    except requests.RequestException:
        pass
    return None


def send_alert(text: str, photo_url: str = "", button_url: str = "", button_text: str = "🛒 Open on FirstCry") -> bool:
    """Sends to every chat in TELEGRAM_CHAT_ID. Returns True if at least one chat got it."""
    if DRY_RUN:
        print("----- DRY RUN ALERT -----\n" + re.sub(r"<[^>]+>", "", text) + f"\n[photo: {photo_url}] [button: {button_url}]\n-------------------------")
        return True
    token, chats = tg_creds()
    if not token or not chats:
        log("Telegram is not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing).")
        return False
    markup = json.dumps({"inline_keyboard": [[{"text": button_text, "url": button_url}]]}) if button_url else ""
    delivered = False
    for chat in chats:
        ok = False
        if photo_url:
            base = {"chat_id": chat, "caption": text[:1024], "parse_mode": "HTML"}
            if markup:
                base["reply_markup"] = markup
            ok, _ = tg_call("sendPhoto", data={**base, "photo": photo_url})
            if not ok:
                img = _download_image(photo_url)
                if img:
                    ok, _ = tg_call("sendPhoto", data=base, files={"photo": ("car.jpg", img)})
        if not ok:
            msg = {"chat_id": chat, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": "true"}
            if markup:
                msg["reply_markup"] = markup
            ok, _ = tg_call("sendMessage", data=msg)
        delivered = delivered or ok
    return delivered


# --------------------------------------------------------------------------
# Message formatting
# --------------------------------------------------------------------------

def esc(s: str) -> str:
    return htmllib.escape(s or "", quote=False)


def money(v: Optional[float]) -> str:
    if v is None:
        return "price not shown"
    return f"₹{v:,.0f}" if float(v).is_integer() else f"₹{v:,.2f}"


def price_line(rd_price: Optional[float], mrp: Optional[float]) -> str:
    line = money(rd_price)
    if rd_price and mrp and mrp > rd_price:
        off = round((mrp - rd_price) / mrp * 100)
        line += f"  <s>{money(mrp)}</s>  ({off}% off)"
    return line


def now_ist() -> str:
    return datetime.now(IST).strftime("%d %b, %I:%M:%S %p IST")


def build_alert(kind: str, name: str, rd: Reading, old_price: Optional[float] = None) -> str:
    if kind == "in_stock":
        head = "🟢 <b>IN STOCK — GO GO GO!</b>"
    elif kind == "price_drop":
        head = "💸 <b>PRICE DROP</b>"
    else:
        head = "🔴 <b>SOLD OUT</b>"
    lines = [head, "", f"🏎️ <b>{esc(name)}</b>"]
    if kind == "price_drop" and old_price:
        lines.append(f"💰 {money(old_price)} → <b>{money(rd.price)}</b>")
    elif kind != "sold_out":
        lines.append(f"💰 {price_line(rd.price, rd.mrp)}")
    if kind != "sold_out" and rd.left:
        lines.append(f"📦 Only {rd.left} left!")
    lines += ["", f"🕒 {now_ist()}"]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Git (saves state.json back to the repo so the bot remembers across runs)
# --------------------------------------------------------------------------

def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=ROOT)


def commit_and_push(message: str) -> None:
    if os.getenv("GITHUB_ACTIONS") != "true":
        return
    try:
        _git("config", "user.name", "github-actions[bot]")
        _git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
        branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if not branch or branch == "HEAD":
            log("git: detached HEAD, not saving state")
            return
        _git("add", "state.json")
        if _git("diff", "--cached", "--quiet").returncode == 0:
            return  # nothing new to save
        if _git("commit", "-m", message).returncode != 0:
            return
        for attempt in range(4):
            if _git("push", "origin", f"HEAD:{branch}").returncode == 0:
                return
            # Remote moved (e.g. you edited watchlist.txt). Replay our state on top of the newest remote.
            _git("fetch", "origin", branch)
            mine = STATE_FILE.read_text(encoding="utf-8")
            _git("rebase", "--abort")
            _git("reset", "--hard", f"origin/{branch}")
            STATE_FILE.write_text(mine, encoding="utf-8")
            _git("add", "state.json")
            if _git("diff", "--cached", "--quiet").returncode == 0:
                return
            _git("commit", "-m", message)
            time.sleep(2 * (attempt + 1))
        log("git: could not push state after several tries (alerts still work; may repeat after a restart)")
    except Exception as exc:  # noqa: BLE001
        log(f"git error: {exc}")


# --------------------------------------------------------------------------
# The watcher
# --------------------------------------------------------------------------

STATUS_ICON = {"in_stock": "🟢", "out_of_stock": "🔴", "": "❔", "unknown": "❔"}


class Watcher:
    def __init__(self, cfg: dict, products: list[Product], state: dict,
                 sender: Callable[..., bool] = send_alert):
        self.cfg = cfg
        self.products = products
        self.state = state
        self.send = sender
        self.mem: dict[str, dict] = {}      # per-run counters (not saved)
        self.dirty = False
        self.commit_now = False
        self.last_commit = 0.0
        self.fail_cycles = 0
        self.backoff = 0

        wanted = {p.pid for p in products}
        for pid in list(self.state["products"]):
            if pid not in wanted:
                del self.state["products"][pid]
                self.dirty = True
        for p in products:
            if p.pid not in self.state["products"]:
                self.state["products"][p.pid] = {"name": p.slug_name, "status": "", "price": None,
                                                 "alerted": False, "announced": False}
                self.dirty = True
            self.mem[p.pid] = {"out_streak": 0, "unknown_streak": 0}

    # ---- helpers
    def _mark(self, urgent: bool = False) -> None:
        self.dirty = True
        self.commit_now = self.commit_now or urgent

    def _notify(self, kind: str, p: Product, name: str, rd: Reading, old_price=None) -> bool:
        ok = self.send(build_alert(kind, name, rd, old_price), photo_url=rd.image, button_url=p.url)
        log(f"{kind.upper()} alert for {name}: {'sent' if ok else 'FAILED to send'}")
        return ok

    # ---- core logic for one product reading
    def handle(self, p: Product, rd: Reading) -> None:
        st = self.state["products"][p.pid]
        mem = self.mem[p.pid]
        if rd.name and rd.name != st.get("name"):
            st["name"] = rd.name
        name = st.get("name") or p.slug_name or p.pid

        if rd.status == "unknown":
            mem["unknown_streak"] += 1
            limit = int(self.cfg["unreadable_item_after_cycles"])
            if mem["unknown_streak"] >= limit and not st.get("warned"):
                if self.send(f"⚠️ <b>Can't read this product</b>\n\n{esc(name)}\nReason: <code>{esc(rd.error or 'unknown')}</code>\n"
                             f"I'll keep trying quietly.", button_url=p.url):
                    st["warned"] = True
                    self._mark(urgent=True)
            return
        mem["unknown_streak"] = 0
        if st.pop("warned", None):
            self._mark()

        old_price = st.get("price")
        price_ok = p.max_price is None or rd.price is None or rd.price <= p.max_price

        if rd.status == "in_stock":
            mem["out_streak"] = 0
            if not st.get("alerted"):
                if price_ok:
                    if self._notify("in_stock", p, name, rd):
                        st["alerted"] = True
                        self._mark(urgent=True)
                else:
                    log(f"{name}: in stock at {money(rd.price)}, above your max {money(p.max_price)} - not alerting")
            elif (self.cfg["notify_price_drop"] and old_price and rd.price and price_ok
                  and rd.price <= old_price - float(self.cfg["min_price_drop_rupees"])):
                if self._notify("price_drop", p, name, rd, old_price):
                    self._mark(urgent=True)
            if st.get("status") != "in_stock":
                st["status"] = "in_stock"
                self._mark()
        else:  # out_of_stock
            mem["out_streak"] += 1
            first_look = st.get("status") in ("", None)
            if first_look or mem["out_streak"] >= 2:      # needs 2 reads in a row, so one glitch can't re-arm alerts
                if st.get("status") == "in_stock" and st.get("alerted") and self.cfg["notify_out_of_stock"]:
                    self._notify("sold_out", p, name, rd)
                if st.get("status") != "out_of_stock" or st.get("alerted"):
                    st["status"] = "out_of_stock"
                    st["alerted"] = False
                    self._mark()

        if rd.price is not None and rd.price != old_price:
            st["price"] = rd.price
            self._mark()

    # ---- one-off messages
    def announce_new(self) -> None:
        fresh = [p for p in self.products if not self.state["products"][p.pid].get("announced")]
        if not fresh:
            return
        lines = [f"👀 <b>Now watching {len(fresh)} product{'s' if len(fresh) != 1 else ''}</b>", ""]
        for p in fresh:
            st = self.state["products"][p.pid]
            nm = esc((st.get("name") or p.slug_name or p.pid)[:60])
            detail = money(st.get("price")) if st.get("status") else "couldn't read yet"
            lines.append(f"{STATUS_ICON.get(st.get('status', ''), '❔')} {nm} — {detail}")
        lines += ["", "🟢 in stock · 🔴 out of stock · ❔ not readable yet", "You'll be alerted when a 🔴 item comes back."]
        if self.send("\n".join(lines)[:4000]):
            for p in fresh:
                self.state["products"][p.pid]["announced"] = True
            self._mark(urgent=True)

    def maybe_heartbeat(self) -> None:
        hour = int(self.cfg["heartbeat_hour_ist"])
        if hour < 0:
            return
        now = datetime.now(IST)
        today = now.strftime("%Y-%m-%d")
        if self.state.get("last_heartbeat") == today or now.hour < hour:
            return
        counts = {"in_stock": 0, "out_of_stock": 0}
        lines = []
        for p in self.products:
            st = self.state["products"][p.pid]
            counts[st.get("status")] = counts.get(st.get("status"), 0) + 1
            lines.append(f"{STATUS_ICON.get(st.get('status', ''), '❔')} {esc((st.get('name') or p.slug_name)[:50])} — {money(st.get('price')) if st.get('status') else 'unreadable'}")
        text = (f"✅ <b>Bot is alive</b> — {now.strftime('%d %b')}\n"
                f"Watching {len(self.products)} · 🟢 {counts['in_stock']} in stock · 🔴 {counts['out_of_stock']} out\n\n" + "\n".join(lines))
        if self.send(text[:4000]):
            self.state["last_heartbeat"] = today
            self._mark()

    def update_health(self, readings: dict[str, Reading]) -> None:
        if not readings:
            return
        readable = sum(1 for r in readings.values() if r.status != "unknown")
        health = self.state["health"]
        if readable == 0:
            self.fail_cycles += 1
        else:
            self.fail_cycles = 0
        if self.fail_cycles >= int(self.cfg["health_alert_after_cycles"]) and not health.get("down"):
            errs: dict[str, int] = {}
            for r in readings.values():
                errs[r.error or "unknown"] = errs.get(r.error or "unknown", 0) + 1
            top = max(errs, key=errs.get)
            hint = {"http_403": "FirstCry is blocking this server.", "http_429": "FirstCry is rate-limiting this server.",
                    "no_stock_info": "Pages load but stock info can't be found (layout changed?).",
                    "blocked_page": "FirstCry is showing a bot-check page."}.get(top, "")
            if self.send(f"⚠️ <b>Bot can't read FirstCry</b>\n\nNothing readable for {self.fail_cycles} checks in a row.\n"
                         f"Main reason: <code>{esc(top)}</code>\n{esc(hint)}\n\nI'll keep trying and tell you when it recovers."):
                health["down"], health["since"] = True, now_ist()
                self._mark(urgent=True)
        elif readable > 0 and health.get("down"):
            if self.send(f"✅ <b>Bot recovered</b> — FirstCry is readable again (was down since {esc(health.get('since', '?'))})."):
                health["down"], health["since"] = False, ""
                self._mark(urgent=True)

    # ---- state persistence
    def flush(self, force: bool = False, message: str = "Update stock state") -> None:
        if not self.dirty and not force:
            return
        save_state(self.state)
        if force or self.commit_now or time.time() - self.last_commit > 1800:
            commit_and_push(message)
            self.last_commit = time.time()
            self.commit_now = False
        self.dirty = False


def interruptible_sleep(seconds: float) -> None:
    end = time.time() + seconds
    while not STOP and time.time() < end:
        time.sleep(min(1.0, end - time.time()))


def run_cycle(w: Watcher, reader: Reader) -> dict[str, Reading]:
    readings: dict[str, Reading] = {}
    order = list(w.products)
    random.shuffle(order)
    for i, p in enumerate(order):
        if STOP:
            break
        rd = reader.read(p)
        readings[p.pid] = rd
        w.handle(p, rd)
        if rd.error:
            log(f"{p.slug_name or p.pid}: unreadable ({rd.error})")
        else:
            log(f"{(w.state['products'][p.pid].get('name') or p.pid)[:45]}: {rd.status} {money(rd.price) if rd.price else ''} [{rd.source}]")
        if rd.blocked:
            w.backoff = min(max(w.backoff * 2, 120, rd.retry_after), 900)
        if i < len(order) - 1:
            interruptible_sleep(random.uniform(0.6, 1.8))
    if readings and not any(r.blocked for r in readings.values()):
        w.backoff = 0
    return readings


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    cfg = load_config()
    products, warnings = load_watchlist()
    for wmsg in warnings:
        log(f"watchlist: {wmsg}")
    if not products:
        log("watchlist.txt has no valid products. Add FirstCry product links (one per line).")
        return 1
    token, chats = tg_creds()
    if not DRY_RUN and (not token or not chats):
        log("ERROR: set the TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID secrets (see README).")
        return 1

    state = load_state()
    w = Watcher(cfg, products, state)
    reader = Reader(cfg)
    start = time.time()
    cycle = 0
    log(f"Watching {len(products)} product(s); mode={cfg['fetch_mode']}, every ~{cfg['poll_seconds']}s")
    try:
        while not STOP:
            cycle += 1
            began = time.time()
            readings = run_cycle(w, reader)
            if readings:
                w.announce_new()
                w.update_health(readings)
                w.maybe_heartbeat()
            w.flush()
            if RUN_ONCE:
                break
            target = cfg["poll_seconds"] * (1 + random.uniform(-1, 1) * cfg["jitter_percent"] / 100)
            pause = max(5.0, target - (time.time() - began)) + w.backoff
            if time.time() - start + pause > cfg["max_runtime_seconds"]:
                log("Run window finished - the next scheduled run takes over.")
                break
            interruptible_sleep(pause)
    finally:
        reader.close()
        w.flush(force=True, message="Save state before exit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
