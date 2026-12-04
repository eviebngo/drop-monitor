#!/usr/bin/env python3
"""Drop monitor: watches store product feeds for new releases and restocks,
then sends a phone push notification through ntfy (https://ntfy.sh).

It only reads public product feeds at a polite rate. It never checks out,
solves CAPTCHAs or hides that it is an automated reader. You tap the alert
and buy it yourself.

Usage:
  python monitor.py              # one check (what GitHub Actions runs)
  python monitor.py --loop       # keep checking (for an always-on server)
  python monitor.py --dry-run    # print alerts instead of sending them
  python monitor.py --test-push  # send one test notification and exit
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import random
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state.json"
USER_AGENT = "drop-monitor/1.0 (personal release alerts)"
MIN_LOOP_SECONDS = 60


class SiteBlocked(Exception):
    """The site refused us (403/401). We skip it instead of trying to get around it."""


# ---------------------------------------------------------------- fetching

def fetch_json(url: str, timeout: int = 20, retries: int = 3) -> dict:
    """GET a JSON document, retrying network errors and 429/5xx with backoff."""
    last_error: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SiteBlocked(f"HTTP {e.code}") from e
            if e.code != 429 and e.code < 500:
                raise
            last_error = e
            retry_after = e.headers.get("Retry-After", "")
            wait = float(retry_after) if retry_after.isdigit() else 5 * 2**attempt
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            last_error = e
            wait = 2 * 2**attempt
        if attempt < retries - 1:
            time.sleep(min(wait, 60) + random.uniform(0, 1))
    raise RuntimeError(f"giving up on {url}: {last_error}")


def fetch_products(site: dict) -> list[dict]:
    """Read a Shopify store's public products feed (optionally one collection)."""
    base = site["url"].rstrip("/")
    products: list[dict] = []
    for page in range(1, int(site.get("max_pages", 1)) + 1):
        data = fetch_json(f"{base}/products.json?limit=250&page={page}")
        batch = data.get("products", [])
        products.extend(batch)
        if len(batch) < 250:
            break
        time.sleep(1)  # be gentle between pages
    return products


# ---------------------------------------------------------------- matching

def matches(product: dict, include: list[str], exclude: list[str]) -> bool:
    tags = product.get("tags", [])
    if isinstance(tags, str):
        tags = tags.split(",")
    haystack = " ".join(
        [product.get("title", ""), product.get("vendor", ""), product.get("product_type", ""), *tags]
    ).lower()
    if any(word.lower() in haystack for word in exclude):
        return False
    return not include or any(word.lower() in haystack for word in include)


def available_variants(product: dict) -> dict[str, str]:
    """variant id -> size/option label, for variants currently in stock."""
    return {
        str(v["id"]): v.get("title", "")
        for v in product.get("variants", [])
        if v.get("available")
    }


def product_link(site: dict, product: dict) -> str:
    host = urlparse(site["url"]).netloc
    return f"https://{host}/products/{product['handle']}"


def price_of(product: dict) -> str:
    prices = sorted({v.get("price") for v in product.get("variants", []) if v.get("price")})
    return f"${prices[0]}" if prices else ""


def describe_sizes(sizes: dict[str, str], limit: int = 12) -> str:
    labels = [s for s in sizes.values() if s and s != "Default Title"]
    if not labels:
        return "In stock"
    text = ", ".join(labels[:limit])
    return text + (f" +{len(labels) - limit} more" if len(labels) > limit else "")


# ---------------------------------------------------------------- notifying

def send_push(cfg: dict, alert: dict, dry_run: bool) -> None:
    if dry_run:
        print(f"  [dry-run push] {alert['title']} | {alert['message']} | {alert['click']}")
        return
    topic = os.environ.get("NTFY_TOPIC") or cfg.get("ntfy", {}).get("topic")
    if not topic:
        sys.exit("No ntfy topic: set the NTFY_TOPIC environment variable / secret.")
    server = cfg.get("ntfy", {}).get("server", "https://ntfy.sh").rstrip("/")
    payload = {"topic": topic, **alert}
    req = urllib.request.Request(
        server,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15):
                return
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"  push failed ({e}), retrying", file=sys.stderr)
            time.sleep(2 * 2**attempt)
    print("  push failed after 3 tries", file=sys.stderr)


def make_alert(kind: str, site: dict, product: dict, sizes: dict[str, str]) -> dict:
    label = "NEW DROP" if kind == "new" else "RESTOCK"
    alert = {
        "title": f"{label} · {site['name']}",
        "message": f"{product.get('title', '')} {price_of(product)}\nSizes: {describe_sizes(sizes)}".strip(),
        "click": product_link(site, product),
        "priority": 5 if kind == "new" else 4,
        "tags": ["rotating_light"] if kind == "new" else ["recycle"],
    }
    images = product.get("images") or []
    if images and images[0].get("src"):
        alert["attach"] = images[0]["src"]
    return alert


def research_item_info(site: dict, product: dict, sizes: dict[str, str]) -> dict:
    return {
        "title": product.get("title", ""),
        "brand": product.get("vendor", ""),
        "store": site["name"],
        "price": price_of(product),
        "sizes": describe_sizes(sizes),
        "url": product_link(site, product),
    }


# ---------------------------------------------------------------- research

RESEARCH_TTL_SECONDS = 7 * 24 * 3600


def run_research(cfg: dict, found: list[tuple[dict, dict, str]], state: dict, dry_run: bool) -> None:
    """Send a follow-up push with a hype/resale verdict for each alerted item."""
    rcfg = cfg.get("research", {})
    if not rcfg.get("enabled", False) or not found:
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("research: ANTHROPIC_API_KEY not set; skipping hype checks", file=sys.stderr)
        return
    import anthropic
    import research

    kinds = {"new"} | ({"restock"} if rcfg.get("restocks", False) else set())
    cache = state.setdefault("_research", {})
    now = time.time()
    for key in [k for k, v in cache.items() if now - v.get("at", 0) > RESEARCH_TTL_SECONDS]:
        del cache[key]

    todo: dict[str, dict] = {}
    for _, item, kind in found:
        if kind in kinds:
            todo.setdefault(" ".join(item["title"].lower().split()), item)
    todo = dict(list(todo.items())[: int(rcfg.get("max_per_run", 5))])

    client = anthropic.Anthropic(max_retries=3)
    fresh = {k: item for k, item in todo.items() if k not in cache}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(research.research_item, client, item): k for k, item in fresh.items()}
        for fut in concurrent.futures.as_completed(futures):
            key = futures[fut]
            try:
                cache[key] = {"at": now, "verdict": fut.result()}
            except Exception as e:  # research is a bonus; never block alerts on it
                print(f"research failed for {todo[key]['title']}: {e}", file=sys.stderr)

    for key, item in todo.items():
        if key in cache:
            send_push(cfg, research.format_push(item, cache[key]["verdict"]), dry_run)


# ---------------------------------------------------------------- main check

def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


def check_site(site: dict, cfg: dict, state: dict) -> list[tuple[dict, dict, str]]:
    include = site.get("include", cfg.get("include", []))
    exclude = site.get("exclude", cfg.get("exclude", []))
    alert_restocks = site.get("restocks", cfg.get("restocks", True))

    products = fetch_products(site)
    site_state = state.get(site["name"])
    first_run = site_state is None
    previous = {} if first_run else site_state["products"]

    alerts: list[tuple[dict, dict, str]] = []
    current: dict[str, list[str]] = {}
    for product in products:
        if not matches(product, include, exclude):
            continue
        pid = str(product["id"])
        sizes = available_variants(product)
        current[pid] = sorted(sizes)
        if first_run:
            continue  # first run only records what's already there
        if pid not in previous:
            kind = "new"
        elif alert_restocks and sizes and not previous[pid]:
            kind = "restock"
        else:
            continue
        alerts.append((make_alert(kind, site, product, sizes), research_item_info(site, product, sizes), kind))

    # Keep products that fell off the feed page so they don't look "new" later.
    merged = {**previous, **current}
    state[site["name"]] = {"products": merged}
    status = "seeded" if first_run else f"{len(alerts)} alert(s)"
    print(f"{site['name']}: {len(products)} products, {len(current)} matching, {status}")
    return alerts


def run_once(cfg: dict, dry_run: bool) -> None:
    state = load_state()
    before = json.dumps(state, sort_keys=True)
    found: list[tuple[dict, dict, str]] = []
    for site in cfg.get("sites", []):
        try:
            found.extend(check_site(site, cfg, state))
        except SiteBlocked as e:
            print(f"{site['name']}: site refused the request ({e}); skipping it", file=sys.stderr)
        except Exception as e:  # one bad site shouldn't stop the others
            print(f"{site['name']}: error: {e}", file=sys.stderr)
        time.sleep(random.uniform(0.5, 1.5))

    all_alerts = [alert for alert, _, _ in found]
    max_alerts = int(cfg.get("max_alerts_per_run", 8))
    for alert in all_alerts[:max_alerts]:
        send_push(cfg, alert, dry_run)
    if len(all_alerts) > max_alerts:
        send_push(cfg, {
            "title": f"+{len(all_alerts) - max_alerts} more matches",
            "message": "Lots of new items at once. Check the stores directly.",
            "click": cfg["sites"][0]["url"],
            "priority": 3,
        }, dry_run)

    # Instant alerts are out; now the slower hype/resale research.
    run_research(cfg, found[:max_alerts], state, dry_run)

    if json.dumps(state, sort_keys=True) != before:
        save_state(state)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(ROOT / "config.toml"))
    parser.add_argument("--loop", action="store_true", help="keep running on an interval")
    parser.add_argument("--dry-run", action="store_true", help="print alerts instead of pushing")
    parser.add_argument("--test-push", action="store_true", help="send one test notification")
    args = parser.parse_args()

    with open(args.config, "rb") as f:
        cfg = tomllib.load(f)

    if args.test_push:
        send_push(cfg, {
            "title": "Drop monitor is connected",
            "message": "You'll get alerts like this when something drops.",
            "click": cfg["sites"][0]["url"] if cfg.get("sites") else "https://ntfy.sh",
            "tags": ["white_check_mark"],
        }, args.dry_run)
        return

    if not args.loop:
        run_once(cfg, args.dry_run)
        return

    interval = max(MIN_LOOP_SECONDS, int(cfg.get("interval_seconds", 120)))
    while True:
        run_once(cfg, args.dry_run)
        time.sleep(interval + random.uniform(0, interval * 0.2))


if __name__ == "__main__":
    main()
