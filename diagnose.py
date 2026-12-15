#!/usr/bin/env python3
"""
One-time health check. Run it from the GitHub "Actions" tab (workflow: Diagnose).

It does NOT change anything. It:
  1. sends a test message to your Telegram,
  2. fetches every product in watchlist.txt the way the bot does and reports what it could read,
  3. (optional) repeats with a real browser,
  4. prints a report you can copy/paste to me if something isn't readable.
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

import requests

import scraper as fc

OUT_DIR = Path(__file__).resolve().parent / "diag_out"
KEYWORDS = ["instock", "in stock", "outofstock", "out of stock", "soldout", "sold out", "notify me",
            "availability", "add to cart", "addtocart", "buy now", "\"price\"", "mrp", "application/ld+json"]
REPORT: list[str] = []


def out(line: str = "") -> None:
    print(line, flush=True)
    REPORT.append(line)


def context(text: str, needle: str, width: int = 70, limit: int = 2) -> list[str]:
    res, low, start = [], text.lower(), 0
    while len(res) < limit:
        i = low.find(needle.lower(), start)
        if i == -1:
            break
        res.append(re.sub(r"\s+", " ", text[max(0, i - width): i + len(needle) + width]))
        start = i + len(needle)
    return res


def telegram_test() -> bool:
    token, chats = fc.tg_creds()
    out("## 1. Telegram")
    if not token:
        out("❌ TELEGRAM_BOT_TOKEN secret is missing or empty.")
        return False
    if not chats:
        out("❌ TELEGRAM_CHAT_ID secret is missing or empty.")
        return False
    ok_all = True
    for chat in chats:
        ok, body = fc.tg_call("sendMessage", data={
            "chat_id": chat, "parse_mode": "HTML",
            "text": "✅ <b>Test message from your FirstCry bot</b>\n\nIf you can read this, Telegram is set up correctly."})
        if ok:
            out(f"✅ test message delivered to chat {chat}")
        else:
            ok_all = False
            out(f"❌ chat {chat}: {body.get('description', 'no response')}")
            out("   Tip: open your bot in Telegram and press START first; check the chat id and token.")
    return ok_all


def http_report(fetcher: fc.HttpFetcher, p: fc.Product, save_first: bool) -> fc.Reading:
    out(f"\n### {p.slug_name[:70]}  (id {p.pid})")
    t0 = time.time()
    resp, problem = fetcher.fetch_html(p)
    took = time.time() - t0
    if resp is None:
        out(f"❌ request failed: {problem.error}")
        return problem
    out(f"HTTP {resp.status_code} in {took:.1f}s, {len(resp.text):,} bytes, final URL ok: {p.pid in resp.url}")
    if problem.error:
        out(f"❌ problem: {problem.error} (blocked={problem.blocked})")
    html = resp.text
    if save_first:
        OUT_DIR.mkdir(exist_ok=True)
        (OUT_DIR / "http_page.html").write_text(html[:600_000], encoding="utf-8")
    rd = problem if problem.error else fc.parse_html(html, p.pid)
    out(f"parsed -> name: {rd.name or '-'} | price: {rd.price} | status: {rd.status} | source: {rd.source or '-'} | note: {rd.error or '-'}")
    out(f"image: {rd.image or '-'}")
    if rd.status == "unknown" and not problem.error:
        out("stock-related words found in the raw page (to help me write the right reader):")
        for kw in KEYWORDS:
            n = html.lower().count(kw.lower())
            if n:
                out(f"  - {kw!r}: {n}x   e.g. …{context(html, kw)[0] if context(html, kw) else ''}…")
        for m in list(re.finditer(re.escape(p.pid), html))[:3]:
            out("  - product id in page: …" + re.sub(r"\s+", " ", html[max(0, m.start() - 80): m.end() + 160]) + "…")
    return rd


def browser_report(products: list[fc.Product]) -> None:
    out("\n## 3. Real-browser check (first 3 products)")
    cfg = fc.load_config()
    br = fc.BrowserFetcher(cfg)
    try:
        for i, p in enumerate(products[:3]):
            rd = br.read(p)
            out(f"\n### {p.slug_name[:70]}")
            if br.unavailable:
                out("❌ browser could not start (is 'Also test with a real browser' ticked?)")
                return
            out(f"parsed -> price: {rd.price} | mrp: {rd.mrp} | status: {rd.status} | source: {rd.source or '-'} | note: {rd.error or '-'}")
            out("visible text of the main product block (first 700 chars):")
            out("    " + re.sub(r"\s+", " ", br.last_text)[:700])
            if i == 0:
                OUT_DIR.mkdir(exist_ok=True)
                (OUT_DIR / "browser_page.html").write_text(br.last_html[:600_000], encoding="utf-8")
    finally:
        br.close()


def main() -> int:
    use_browser = "--browser" in sys.argv
    out("# FirstCry bot - diagnose report")
    cfg = fc.load_config()
    products, warnings = fc.load_watchlist()
    out(f"\nwatchlist.txt: {len(products)} valid product(s)")
    for w in warnings:
        out(f"⚠️ {w}")
    out(f"config: mode={cfg['fetch_mode']} poll={cfg['poll_seconds']}s")
    telegram_test()

    out("\n## 2. Plain-HTTP check (what the bot sees without a browser)")
    fetcher = fc.HttpFetcher(cfg)
    results = []
    for i, p in enumerate(products):
        results.append((p, http_report(fetcher, p, save_first=(i == 0))))
        time.sleep(1.2)
    fetcher.close()

    readable = sum(1 for _, r in results if r.status != "unknown")
    blocked = sum(1 for _, r in results if r.blocked)
    out(f"\n## Summary: {readable}/{len(results)} products readable over plain HTTP; blocked: {blocked}")
    if use_browser:
        browser_report(products)
    elif readable == 0:
        out("Plain HTTP can't tell stock status. That's OK: 'auto' mode falls back to a real browser. "
            "Run Diagnose again with the browser box ticked to confirm it works.")

    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("```\n" + "\n".join(REPORT) + "\n```\n")
    token, chats = fc.tg_creds()
    if token and chats:
        icon = "✅" if readable else "⚠️"
        fc.send_alert(f"{icon} <b>Diagnose finished</b>\n{readable}/{len(results)} products readable over plain HTTP"
                      f"\nblocked: {blocked}\n\nFull report is in the GitHub Actions run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
