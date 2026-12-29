"""Demo without keys, network or crawling: fills a separate database with
made-up auctions and serves the dashboard.

    python -m app.demo              then open http://127.0.0.1:8000
    python -m app.demo --seed-only  only write data/demo.db
"""
import argparse
import os
from datetime import datetime, timedelta
from pathlib import Path

# DEMO_DB_PATH lets the tests use a file of their own.
DEMO_DB = Path(os.environ.get("DEMO_DB_PATH") or Path(__file__).resolve().parent.parent / "data" / "demo.db")

# Must be set before anything else from the app is imported: the settings are
# read once, and a real .env must not turn a model or e-mail on in the demo.
os.environ.update(DB_PATH=str(DEMO_DB), DEMO_MODE="true", LLM_PROVIDER="off", SMTP_HOST="", ALERT_EMAIL_TO="")

from app import crawler, db  # noqa: E402
from app.config import WATCH_KEYWORDS  # noqa: E402

HOUSES = {
    "north": ("Example North Auctions", "https://north.example"),
    "harbour": ("Example Harbour Auctions", "https://harbour.example"),
}

# house, category, title, bid, quantity, estimated total value, hours to closing, town, reasoning
ITEMS = [
    ("north", "3D printers", "3D printer, Demo Model A, lightly used", 400, 1, 1500, 5, "Exampleby", "Made-up valuation: a similar used printer is assumed to sell for 1,500 DKK."),
    ("harbour", "3D printers", "Filament, PLA, 12 rolls, mixed colours", 300, 12, 960, 30, "Sampleborg", "Made-up valuation: 80 DKK per roll."),
    ("north", "Computer parts", "SSD 1 TB, unopened, demo brand", 450, 1, 500, 20, "Exampleby", "Made-up valuation: close to the price of a new one."),
    ("harbour", "Computer parts", "Grafikkort, 8 GB, uden kasse", 900, 1, None, 50, "Sampleborg", None),
    ("harbour", "Game consoles", "Nintendo console with two controllers", 500, 1, 1300, 1.5, "Sampleborg", "Made-up valuation: a used set is assumed to sell for 1,300 DKK."),
    ("north", "Tools", "Boremaskine, 18 V, med lader", 150, 1, 400, 72, "Exampleby", "Made-up valuation: 400 DKK for a used set."),
    ("north", "Tools", "Værktøjskasse med indhold", None, 1, None, 96, "Exampleby", None),
    ("north", "Shoes", "Box of 25 pairs of sneakers", 700, 25, 2500, 48, "Exampleby", "Made-up valuation: 100 DKK per pair."),
    ("north", "Shoes", "Box of 25 pairs of sneakers", 900, 25, 2500, 48, "Exampleby", "Made-up valuation: 100 DKK per pair."),
    ("north", "Shoes", "Box of 25 pairs of sneakers", 1200, 25, 2500, 48, "Exampleby", "Made-up valuation: 100 DKK per pair."),
    ("harbour", "Tools", "Rundsav, 1200 W", 250, 1, 450, -20, "Sampleborg", "Made-up valuation: 450 DKK used."),
]


def seed() -> int:
    """Start from an empty demo database every time. Returns the number of items."""
    for suffix in ("", "-wal", "-shm"):
        Path(f"{DEMO_DB}{suffix}").unlink(missing_ok=True)
    db.init_db()
    db.seed_keywords_from_yaml_if_empty(WATCH_KEYWORDS)
    site_ids = {key: db.upsert_site(name, url, url + "/") for key, (name, url) in HOUSES.items()}

    now = datetime.now(crawler._LOCAL_TZ)
    for number, (house, label, title, bid, quantity, value, hours, town, reasoning) in enumerate(ITEMS, 1):
        item_id = db.insert_item(site_ids[house], f"{HOUSES[house][1]}/lot/{number}", label)
        db.update_item_fields(item_id, {
            "title": title, "current_bid": bid, "currency": "DKK", "quantity": quantity, "location": town,
            "closing_at": (now + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S"),
        })
        if value is not None:
            # The same formula as the real pipeline, so the scores are not made up.
            score = crawler._compute_deal_score(value, bid, "DKK")
            db.set_valuation(item_id, value / quantity, value, "medium", reasoning, "none - made up", score)
    return len(ITEMS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Dashboard with made-up auctions.")
    parser.add_argument("--seed-only", action="store_true", help="write the database and stop")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    print(f"Wrote {seed()} made-up auctions to {DEMO_DB}")
    if not args.seed_only:
        import uvicorn

        from app.web.app import app

        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
