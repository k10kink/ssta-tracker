#!/usr/bin/env python3
"""
SSTA Automated Price Crawler (Pincode-Aware + Playwright + SQLite + Alerts)
---------------------------------------------------------------------------
Test offline with sample HTML for pincode 400709:
    python3 ssta_crawler.py --demo --pincode 400709

Crawl a live JavaScript-rendered DMart page for pincode 400709:
    pip install playwright beautifulsoup4 && playwright install chromium
    python3 ssta_crawler.py --url "https://www.dmart.in/category/groceries/rice---rice-products-aesc-riceandriceproducts4" --store "DMart" --pincode 400709 --js
"""

import argparse
import csv
import json
import os
import re
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from bs4 import BeautifulSoup

DB_PATH = Path("ssta_prices.db")

DEFAULT_TARGETS = {
    "India Gate Basmati Rice": 490.0,
    "Tata Sampann Toor Dal": 155.0,
    "Fortune Sunflower Oil": 135.0,
}

STORES = {
    "DMart": {
        "card": ".product-card, [class*='vertical-card']",
        "name": ".product-title, [class*='title']",
        "price": ".product-price, [class*='price']",
        "unit": ".product-unit, [class*='variant']",
        "stock": ".stock-badge, [class*='stock']",
        "pincode_trigger": "[class*='pincode'], [aria-label*='pincode' i], button:has-text('400')",
        "pincode_input": "input[placeholder*='pincode' i], input[name*='pincode' i]",
    },
    "JioMart": {
        "card": ".plp-card-container",
        "name": ".plp-card-details-name",
        "price": ".jm-heading-xxs",
        "unit": ".plp-card-details-sub",
        "stock": ".stock-status",
        "pincode_trigger": "#rel_pincode, [class*='pincode']",
        "pincode_input": "input[placeholder*='pincode' i]",
    },
}

DEMO_HTML = """
<html><body>
  <div class="product-card" data-category="Grains & Staples">
    <h2 class="product-title">India Gate Basmati Rice</h2>
    <span class="product-unit">5 kg</span>
    <span class="product-price">₹485.00</span>
    <span class="stock-badge">In Stock</span>
  </div>
  <div class="product-card" data-category="Grains & Staples">
    <h2 class="product-title">Tata Sampann Toor Dal</h2>
    <span class="product-unit">1 kg</span>
    <span class="product-price">₹158.00</span>
    <span class="stock-badge">In Stock</span>
  </div>
  <div class="product-card" data-category="Cooking Oil">
    <h2 class="product-title">Fortune Sunflower Oil</h2>
    <span class="product-unit">1 L</span>
    <span class="stock-badge">Out of Stock</span>
    <span class="product-price">₹132.00</span>
  </div>
</body></html>
"""


def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS price_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            crawled_at TEXT NOT NULL,
            pincode TEXT NOT NULL,
            store TEXT NOT NULL,
            category TEXT NOT NULL,
            product_name TEXT NOT NULL,
            unit TEXT NOT NULL,
            price REAL NOT NULL,
            in_stock INTEGER NOT NULL,
            source_url TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def fetch_html(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_dynamic_html(url: str, cfg: dict, pincode: str) -> str:
    """Render JS-heavy store pages and apply delivery pincode before scraping."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Run: pip install playwright && playwright install chromium"
        ) from exc

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url, wait_until="networkidle", timeout=45000)

        # Attempt to set the delivery pincode (e.g., 400709) if the site prompts for it
        if pincode:
            try:
                trigger = page.locator(cfg["pincode_trigger"]).first
                if trigger.is_visible(timeout=3000):
                    trigger.click()
                pin_box = page.locator(cfg["pincode_input"]).first
                if pin_box.is_visible(timeout=3000):
                    pin_box.fill(pincode)
                    pin_box.press("Enter")
                    page.wait_for_timeout(2000)
            except Exception:
                pass

        try:
            page.wait_for_selector(cfg["card"], timeout=10000)
        except Exception:
            pass
        html = page.content()
        browser.close()
        return html


def parse_price(raw_text: str) -> float | None:
    cleaned = raw_text.replace(",", "")
    match = re.search(r"(\d+(?:\.\d+)?)", cleaned)
    return float(match.group(1)) if match else None


def parse_products(html: str, store: str, pincode: str, source_url: str) -> list[dict]:
    cfg = STORES.get(store, STORES["DMart"])
    soup = BeautifulSoup(html, "html.parser")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows = []

    for card in soup.select(cfg["card"]):
        name_el = card.select_one(cfg["name"])
        price_el = card.select_one(cfg["price"])
        unit_el = card.select_one(cfg["unit"])
        stock_el = card.select_one(cfg["stock"])

        if not name_el or not price_el:
            continue

        price = parse_price(price_el.get_text(strip=True))
        if price is None:
            continue

        stock_text = stock_el.get_text(strip=True).lower() if stock_el else "in stock"
        in_stock = 0 if "out" in stock_text else 1

        rows.append(
            {
                "crawled_at": now_iso,
                "pincode": pincode,
                "store": store,
                "category": card.get("data-category", "General"),
                "product_name": name_el.get_text(strip=True),
                "unit": unit_el.get_text(strip=True) if unit_el else "1 unit",
                "price": price,
                "in_stock": in_stock,
                "source_url": source_url,
            }
        )
    return rows


def save_to_db(conn: sqlite3.Connection, rows: list[dict]) -> int:
    conn.executemany(
        """
        INSERT INTO price_snapshots
            (crawled_at, pincode, store, category, product_name, unit, price, in_stock, source_url)
        VALUES
            (:crawled_at, :pincode, :store, :category, :product_name, :unit, :price, :in_stock, :source_url)
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def load_targets(targets_path: Path = Path("targets.json")) -> dict[str, float]:
    if targets_path.exists():
        return json.loads(targets_path.read_text(encoding="utf-8"))
    return DEFAULT_TARGETS


def send_telegram_alert(message: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def check_target_alerts(rows: list[dict], targets: dict[str, float]) -> list[str]:
    hits = []
    for row in rows:
        if not row["in_stock"]:
            continue
        target = targets.get(row["product_name"])
        if target is not None and row["price"] <= target:
            hits.append(
                f"PRICE HIT ({row['pincode']}): {row['product_name']} ({row['unit']}) at {row['store']} "
                f"is ₹{row['price']:.0f} (target <= ₹{target:.0f})"
            )
    if hits:
        print("\n=== Target Price Alerts ===")
        for h in hits:
            print(f"- {h}")
        send_telegram_alert("\n".join(hits))
    else:
        print("\nNo target price hits in this crawl.")
    return hits


def export_feeds(
    conn: sqlite3.Connection,
    out_csv: Path = Path("ssta_latest.csv"),
    out_json: Path = Path("ssta_latest.json"),
) -> None:
    rows = conn.execute(
        """
        SELECT crawled_at, pincode, category, product_name, unit, store, price, in_stock
        FROM price_snapshots
        ORDER BY id DESC
        """
    ).fetchall()

    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Date", "Pincode", "Category", "Product", "Unit", "Store", "Price", "Availability"])
        for crawled_at, pincode, category, product, unit, store, price, in_stock in rows:
            writer.writerow([
                crawled_at[:10],
                pincode,
                category,
                product,
                unit,
                store,
                price,
                "In Stock" if in_stock else "Out of Stock",
            ])

    json_items = [
        {
            "date": crawled_at[:10],
            "pincode": pincode,
            "category": category,
            "product": product,
            "unit": unit,
            "store": store,
            "price": price,
            "inStock": bool(in_stock),
        }
        for crawled_at, pincode, category, product, unit, store, price, in_stock in rows
    ]
    out_json.write_text(json.dumps(json_items, indent=2), encoding="utf-8")
    print(f"Exported {len(rows)} rows to {out_csv} and {out_json}")


def main() -> None:
    parser = argparse.ArgumentParser(description="SSTA Pincode-Aware Price Crawler & Alert Engine")
    parser.add_argument("--url", help="Target store category or search URL to crawl")
    parser.add_argument("--store", default="DMart", help="Store config name (default: DMart)")
    parser.add_argument("--pincode", default="400709", help="Delivery pincode (default: 400709)")
    parser.add_argument("--js", action="store_true", help="Use Playwright headless browser for JS-rendered pages")
    parser.add_argument("--demo", action="store_true", help="Run an offline self-test with sample HTML")
    parser.add_argument("--db", default=str(DB_PATH), help="Path to SQLite database file")
    args = parser.parse_args()

    conn = init_db(Path(args.db))

    if args.demo:
        html = DEMO_HTML
        source_url = "demo://local-sample"
    elif args.url:
        cfg = STORES.get(args.store, STORES["DMart"])
        html = fetch_dynamic_html(args.url, cfg, args.pincode) if args.js else fetch_html(args.url)
        source_url = args.url
    else:
        print("Provide --url <store_url> or run with --demo to test.")
        conn.close()
        return

    rows = parse_products(html, store=args.store, pincode=args.pincode, source_url=source_url)
    inserted = save_to_db(conn, rows)
    print(f"Crawled {inserted} product(s) from {args.store} (pincode {args.pincode}) into {args.db}")
    check_target_alerts(rows, load_targets())
    export_feeds(conn)
    conn.close()


if __name__ == "__main__":
    main()
