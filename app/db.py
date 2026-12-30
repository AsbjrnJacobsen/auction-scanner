import sqlite3
import contextlib
from pathlib import Path

from app.config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL UNIQUE,
    listing_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'candidate',   -- candidate | verified | broken | disabled
    source TEXT NOT NULL DEFAULT 'seed',        -- seed | discovered (a model's suggestion, not crawled)
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_crawled_at TEXT,
    last_error TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    backoff_until TEXT,
    search_url_template TEXT,  -- optional, "{q}" placeholder for the url-encoded search term
    search_expand_sessions INTEGER NOT NULL DEFAULT 0,  -- 1 if search_url_template returns
        -- auction-session pages (many lots each) rather than single-lot pages directly.
        -- See crawler.crawl_site_search / _crawl_session_for_lots.
    search_result_href_contains TEXT,  -- optional substring a search-result link's href must
        -- contain to count as a real result - some sites render a
        -- "featured items" sidebar block on every page including zero-result searches,
        -- at a different URL shape than real results, that would otherwise look like
        -- query-relevant matches every single cycle regardless of the search term.
    search_active_section_heading TEXT  -- optional heading text (e.g. "Aktive auktioner")
        -- marking where real results start on a search-result page that lists BOTH
        -- active and closed/historical auctions with no other structural difference -
        -- links are only harvested between this heading and the next same-level one.
        -- Without this, one site's search returned its entire historical archive (94%
        -- of matched items had already closed, some in 2008) - pure wasted extraction
        -- cost with zero real value.
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    url TEXT NOT NULL UNIQUE,
    keyword_label TEXT,
    title TEXT,
    description TEXT,
    image_url TEXT,
    currency TEXT DEFAULT 'DKK',
    current_bid REAL,
    quantity INTEGER,
    category TEXT,
    location TEXT,
    closing_at TEXT,
    reserve_met INTEGER,               -- 0/1/NULL (unknown)
    status TEXT NOT NULL DEFAULT 'active',   -- active | closed | error
    estimated_unit_value REAL,
    estimated_total_value REAL,
    valuation_confidence TEXT,
    valuation_reasoning TEXT,
    valuation_sources TEXT,
    deal_score REAL,
    first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    valued_at TEXT,
    notified_deal_at TEXT,
    notified_closing_soon_at TEXT,
    content_hash TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS keywords (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    term TEXT NOT NULL,
    UNIQUE(label, term)
);

CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    called_at TEXT NOT NULL DEFAULT (datetime('now')),
    call_type TEXT NOT NULL,        -- extract | value | discovery
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    web_searches INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0
);
"""


def get_conn():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _migrate(conn: sqlite3.Connection):
    """CREATE TABLE IF NOT EXISTS in SCHEMA doesn't retrofit new columns onto
    an already-existing table (e.g. a database from before this column
    existed), so new columns need an explicit, idempotent ALTER TABLE here."""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(sites)").fetchall()}
    if "search_url_template" not in existing:
        conn.execute("ALTER TABLE sites ADD COLUMN search_url_template TEXT")
    if "search_expand_sessions" not in existing:
        conn.execute("ALTER TABLE sites ADD COLUMN search_expand_sessions INTEGER NOT NULL DEFAULT 0")
    if "search_result_href_contains" not in existing:
        conn.execute("ALTER TABLE sites ADD COLUMN search_result_href_contains TEXT")
    if "search_active_section_heading" not in existing:
        conn.execute("ALTER TABLE sites ADD COLUMN search_active_section_heading TEXT")

    existing_items = {row["name"] for row in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "content_hash" not in existing_items:
        conn.execute("ALTER TABLE items ADD COLUMN content_hash TEXT")

    # An early version stored whatever the model answered. A value that is not a
    # finite number crashes the dashboard, so such an item counts as not valued.
    conn.execute(
        "UPDATE items SET estimated_unit_value = NULL, estimated_total_value = NULL, deal_score = NULL "
        "WHERE typeof(estimated_total_value) IN ('text', 'blob') OR abs(estimated_total_value) = 9e999 "
        "OR typeof(deal_score) IN ('text', 'blob') OR abs(deal_score) = 9e999"
    )
    conn.execute(
        "UPDATE items SET current_bid = NULL, deal_score = NULL "
        "WHERE typeof(current_bid) IN ('text', 'blob') OR abs(current_bid) = 9e999"
    )


def init_db():
    with contextlib.closing(get_conn()) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()


def get_meta(key: str, default=None):
    with contextlib.closing(get_conn()) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_meta(key: str, value: str):
    with contextlib.closing(get_conn()) as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()


def upsert_site(
    name: str,
    base_url: str,
    listing_url: str,
    source: str = "seed",
    status: str = "candidate",
    search_url_template: str | None = None,
    search_expand_sessions: bool = False,
    search_result_href_contains: str | None = None,
    search_active_section_heading: str | None = None,
) -> int:
    with contextlib.closing(get_conn()) as conn:
        cur = conn.execute(
            "SELECT id FROM sites WHERE base_url = ?",
            (base_url,),
        )
        row = cur.fetchone()
        if row:
            if source == "seed":
                # config.yaml decides everything about a site it lists. That also
                # goes for a discovered one: listing it is how a person approves it.
                conn.execute(
                    "UPDATE sites SET source = 'seed', name = ?, listing_url = ?, search_url_template = ?, "
                    "search_expand_sessions = ?, search_result_href_contains = ?, search_active_section_heading = ? "
                    "WHERE id = ?",
                    (
                        name,
                        listing_url,
                        search_url_template,
                        int(search_expand_sessions),
                        search_result_href_contains,
                        search_active_section_heading,
                        row["id"],
                    ),
                )
                conn.commit()
            return row["id"]
        cur = conn.execute(
            "INSERT INTO sites (name, base_url, listing_url, source, status, search_url_template, "
            "search_expand_sessions, search_result_href_contains, search_active_section_heading) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                base_url,
                listing_url,
                source,
                status,
                search_url_template,
                int(search_expand_sessions),
                search_result_href_contains,
                search_active_section_heading,
            ),
        )
        conn.commit()
        return cur.lastrowid


# Backoff caps at 24h so a site is never abandoned forever - just checked less often.
_MAX_BACKOFF_MINUTES = 24 * 60


def mark_site_crawled(site_id: int, error: str | None = None):
    with contextlib.closing(get_conn()) as conn:
        if error is None:
            conn.execute(
                "UPDATE sites SET last_crawled_at = datetime('now'), last_error = NULL, "
                "status = 'verified', consecutive_failures = 0, backoff_until = NULL WHERE id = ?",
                (site_id,),
            )
        else:
            row = conn.execute("SELECT consecutive_failures FROM sites WHERE id = ?", (site_id,)).fetchone()
            failures = (row["consecutive_failures"] if row else 0) + 1
            backoff_minutes = min(2**failures, _MAX_BACKOFF_MINUTES)
            conn.execute(
                "UPDATE sites SET last_crawled_at = datetime('now'), last_error = ?, "
                "consecutive_failures = ?, "
                "backoff_until = datetime('now', ? || ' minutes') WHERE id = ?",
                (error, failures, backoff_minutes, site_id),
            )
        conn.commit()


def set_site_enabled(base_url: str, enabled: bool):
    """Follows "enabled" in config.yaml, also for a site that is already in the
    database. Does nothing for an unknown site."""
    old, new = ("= 'disabled'", "candidate") if enabled else ("!= 'disabled'", "disabled")
    with contextlib.closing(get_conn()) as conn:
        conn.execute(f"UPDATE sites SET status = ? WHERE base_url = ? AND status {old}", (new, base_url))
        conn.commit()


def disable_sites_not_in(base_urls: list[str]):
    """A site that was taken out of config.yaml must not be crawled any more."""
    marks = ", ".join("?" for _ in base_urls)
    with contextlib.closing(get_conn()) as conn:
        conn.execute(f"UPDATE sites SET status = 'disabled' WHERE source = 'seed' AND base_url NOT IN ({marks})", base_urls)
        conn.commit()


def list_sites(status: str | None = None) -> list[sqlite3.Row]:
    with contextlib.closing(get_conn()) as conn:
        if status:
            return conn.execute("SELECT * FROM sites WHERE status = ?", (status,)).fetchall()
        return conn.execute("SELECT * FROM sites").fetchall()


def list_due_sites() -> list[sqlite3.Row]:
    """Sites not currently in a failure backoff window, regardless of status
    (candidate sites are crawled too - a clean crawl promotes them to verified).
    A discovered site is only a suggestion until it is added to config.yaml."""
    with contextlib.closing(get_conn()) as conn:
        return conn.execute(
            "SELECT * FROM sites WHERE status NOT IN ('broken', 'disabled') AND source != 'discovered' "
            "AND (backoff_until IS NULL OR backoff_until <= datetime('now'))"
        ).fetchall()


def get_item_by_url(url: str) -> sqlite3.Row | None:
    with contextlib.closing(get_conn()) as conn:
        return conn.execute("SELECT * FROM items WHERE url = ?", (url,)).fetchone()


def get_item_with_site_by_url(url: str) -> sqlite3.Row | None:
    with contextlib.closing(get_conn()) as conn:
        return conn.execute(
            "SELECT items.*, sites.name AS site_name FROM items "
            "JOIN sites ON sites.id = items.site_id WHERE items.url = ?",
            (url,),
        ).fetchone()


def insert_item(site_id: int, url: str, keyword_label: str) -> int:
    with contextlib.closing(get_conn()) as conn:
        cur = conn.execute(
            "INSERT INTO items (site_id, url, keyword_label) VALUES (?, ?, ?)",
            (site_id, url, keyword_label),
        )
        conn.commit()
        return cur.lastrowid


def update_item_fields(item_id: int, fields: dict):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [item_id]
    with contextlib.closing(get_conn()) as conn:
        conn.execute(
            f"UPDATE items SET {cols}, last_seen_at = datetime('now') WHERE id = ?",
            values,
        )
        conn.commit()


def set_valuation(item_id: int, unit_value, total_value, confidence, reasoning, sources, deal_score):
    with contextlib.closing(get_conn()) as conn:
        conn.execute(
            "UPDATE items SET estimated_unit_value = ?, estimated_total_value = ?, "
            "valuation_confidence = ?, valuation_reasoning = ?, valuation_sources = ?, "
            "deal_score = ?, valued_at = datetime('now') WHERE id = ?",
            (unit_value, total_value, confidence, reasoning, sources, deal_score, item_id),
        )
        conn.commit()


def list_valued_items() -> list[sqlite3.Row]:
    with contextlib.closing(get_conn()) as conn:
        return conn.execute("SELECT * FROM items WHERE estimated_total_value IS NOT NULL").fetchall()


def set_deal_score(item_id: int, deal_score: float | None):
    """Unlike update_item_fields, this does not mark the item as seen."""
    with contextlib.closing(get_conn()) as conn:
        conn.execute("UPDATE items SET deal_score = ? WHERE id = ?", (deal_score, item_id))
        conn.commit()


def touch_item_seen(item_id: int):
    """Bump last_seen_at without changing any field values - used when a
    crawl re-fetches an item's page but the content hash matches the last
    crawl, so there's nothing new to extract."""
    with contextlib.closing(get_conn()) as conn:
        conn.execute("UPDATE items SET last_seen_at = datetime('now') WHERE id = ?", (item_id,))
        conn.commit()


def delete_item(item_id: int):
    with contextlib.closing(get_conn()) as conn:
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
        conn.commit()


def mark_notified(item_id: int, kind: str):
    col = "notified_deal_at" if kind == "deal" else "notified_closing_soon_at"
    with contextlib.closing(get_conn()) as conn:
        conn.execute(f"UPDATE items SET {col} = datetime('now') WHERE id = ?", (item_id,))
        conn.commit()


def list_active_items(order_by: str = "deal_score") -> list[sqlite3.Row]:
    order = "deal_score DESC" if order_by == "deal_score" else "closing_at ASC"
    with contextlib.closing(get_conn()) as conn:
        return conn.execute(
            f"SELECT items.*, sites.name AS site_name FROM items "
            f"JOIN sites ON sites.id = items.site_id "
            f"WHERE items.status = 'active' ORDER BY {order} NULLS LAST"
        ).fetchall()


def seed_keywords_from_yaml_if_empty(watch_keywords: list[dict]):
    """The keywords table is the live source of truth, editable from the
    dashboard. config.yaml's watch_keywords only fills it once per database, so
    dashboard edits are never clobbered - also when the edit was to delete
    every category."""
    with contextlib.closing(get_conn()) as conn:
        # One statement, because the worker and the dashboard can start together.
        if conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('keywords_seeded', '1')").rowcount == 0:
            return
        count = conn.execute("SELECT COUNT(*) AS c FROM keywords").fetchone()["c"]
        for group in watch_keywords if count == 0 else []:
            label = group["label"]
            for term in group.get("terms", []):
                conn.execute(
                    "INSERT OR IGNORE INTO keywords (label, term) VALUES (?, ?)",
                    (label, term.lower()),
                )
        conn.commit()


def list_keyword_pairs() -> list[tuple[str, str]]:
    """(label, term) pairs for keyword matching."""
    with contextlib.closing(get_conn()) as conn:
        rows = conn.execute("SELECT label, term FROM keywords ORDER BY label, term").fetchall()
        return [(r["label"], r["term"]) for r in rows]


def list_keyword_groups() -> list[dict]:
    """Terms grouped by label, for display in the dashboard."""
    pairs = list_keyword_pairs()
    groups: dict[str, list[str]] = {}
    for label, term in pairs:
        groups.setdefault(label, []).append(term)
    return [{"label": label, "terms": terms} for label, terms in sorted(groups.items())]


def add_keyword_category(label: str, terms: list[str]):
    from app import matching  # local import - matching.py imports db, avoids a circular import at module load

    label = label.strip()
    with contextlib.closing(get_conn()) as conn:
        # SQLite's default collation is case-sensitive, so without this a user
        # adding "sko" from the dashboard would end up with both "sko" and the
        # seeded "Sko" as separate-looking categories. Reuse the existing
        # label's exact casing if one already matches case-insensitively.
        existing = conn.execute(
            "SELECT label FROM keywords WHERE label = ? COLLATE NOCASE LIMIT 1", (label,)
        ).fetchone()
        if existing:
            label = existing["label"]
        for term in terms:
            term = term.strip().lower()
            if term:
                conn.execute(
                    "INSERT OR IGNORE INTO keywords (label, term) VALUES (?, ?)",
                    (label, term),
                )
        conn.commit()
    matching.invalidate_cache()


def log_api_usage(
    call_type: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    web_searches: int,
    estimated_cost_usd: float,
) -> int:
    with contextlib.closing(get_conn()) as conn:
        cur = conn.execute(
            "INSERT INTO api_usage (call_type, model, input_tokens, output_tokens, "
            "cache_read_tokens, cache_write_tokens, web_searches, estimated_cost_usd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (call_type, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, web_searches, estimated_cost_usd),
        )
        conn.commit()
        return cur.lastrowid


def finish_api_usage(
    usage_id: int, call_type: str, input_tokens: int, output_tokens: int, cache_read_tokens: int, cache_write_tokens: int
) -> None:
    """Fill in how a call ended that was logged when it started."""
    with contextlib.closing(get_conn()) as conn:
        conn.execute(
            "UPDATE api_usage SET call_type = ?, input_tokens = ?, output_tokens = ?, cache_read_tokens = ?, "
            "cache_write_tokens = ? WHERE id = ?",
            (call_type, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, usage_id),
        )
        conn.commit()


def delete_api_usage(usage_id: int) -> None:
    with contextlib.closing(get_conn()) as conn:
        conn.execute("DELETE FROM api_usage WHERE id = ?", (usage_id,))
        conn.commit()


def count_calls_last_24h(call_types: tuple[str, ...]) -> int:
    marks = ", ".join("?" for _ in call_types)
    with contextlib.closing(get_conn()) as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM api_usage WHERE call_type IN ({marks}) AND called_at >= datetime('now', '-24 hours')",
            call_types,
        ).fetchone()[0]


def get_usage_summary() -> dict:
    """Rolling cost totals for the dashboard. This is an estimate from token
    counts and list prices, not the bill. The Anthropic Console has the bill.
    Calls through the `claude` CLI have no price here (untracked = 1)."""
    with contextlib.closing(get_conn()) as conn:
        today = conn.execute(
            "SELECT COALESCE(SUM(estimated_cost_usd), 0) AS c, COUNT(*) AS n FROM api_usage "
            "WHERE called_at >= datetime('now', 'start of day')"
        ).fetchone()
        week = conn.execute(
            "SELECT COALESCE(SUM(estimated_cost_usd), 0) AS c, COUNT(*) AS n FROM api_usage "
            "WHERE called_at >= datetime('now', '-7 days')"
        ).fetchone()
        total = conn.execute(
            "SELECT COALESCE(SUM(estimated_cost_usd), 0) AS c, COUNT(*) AS n FROM api_usage"
        ).fetchone()
        by_type = conn.execute(
            "SELECT call_type, COUNT(*) AS n, COALESCE(SUM(estimated_cost_usd), 0) AS c, "
            "MAX(model = 'claude-code-cli') AS untracked FROM api_usage "
            "WHERE called_at >= datetime('now', '-7 days') GROUP BY call_type ORDER BY c DESC"
        ).fetchall()
        return {
            "today_cost": today["c"],
            "today_calls": today["n"],
            "week_cost": week["c"],
            "week_calls": week["n"],
            "total_cost": total["c"],
            "total_calls": total["n"],
            "week_by_type": [dict(r) for r in by_type],
        }


def delete_keyword_category(label: str):
    from app import matching  # local import - see add_keyword_category

    with contextlib.closing(get_conn()) as conn:
        conn.execute("DELETE FROM keywords WHERE label = ?", (label,))
        conn.commit()
    matching.invalidate_cache()
