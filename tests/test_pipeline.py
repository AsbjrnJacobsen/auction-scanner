"""
The core pipeline: config, database, keyword matching, fetching over real HTTP
from a local test server, find -> value -> cache, date parsing, site backoff,
currency guard and the dashboard. The model is replaced by stubs. All pages,
items and prices are made up.
"""
from _helpers import bootstrap, Runner

bootstrap("auktions_scanner_test_pipeline.db")


def test_config():
    from app import config
    assert config.WATCH_KEYWORDS, "no watch keywords loaded"
    assert config.SEED_SITES, "no seed sites loaded"


def test_db():
    from app import db
    db.init_db()
    site_id = db.upsert_site("Test Site", "https://example.test", "https://example.test/", source="seed")
    item_id = db.insert_item(site_id, "https://example.test/item/1", "3D printer")
    db.update_item_fields(item_id, {"title": "Test item", "current_bid": 100.0, "currency": "DKK"})
    db.set_valuation(item_id, 50.0, 500.0, "medium", "test reasoning", "source a", 4.16)
    row = db.get_item_with_site_by_url("https://example.test/item/1")
    assert row["site_name"] == "Test Site"
    assert row["deal_score"] == 4.16


def test_matching():
    from app import db
    from app.config import WATCH_KEYWORDS
    from app.matching import find_matching_label

    db.init_db()
    db.seed_keywords_from_yaml_if_empty(WATCH_KEYWORDS)

    assert find_matching_label("Sælger en flot 3D printer, næsten ny") == "3D printers"
    assert find_matching_label("Playstation med to spil") == "Game consoles"
    assert find_matching_label("Gammel sofa til salg") is None


LISTING_PAGE = """<html><head><title>Testhuset</title><script>var hidden = 1;</script></head><body>
<nav><a href="/">Forside</a><a href="https://elsewhere.test/lot/9">Et andet websted</a></nav>
<p>Velkommen til Testhuset, et opdigtet auktionshus, der kun findes i denne test.</p>
<a href="/lot/1">Brugt 3D printer med to ruller filament</a>
<a href="/lot/2?utm_source=forside">Boremaskine i kuffert</a>
<a href="/lot/3"><img src="/3.jpg" alt="Kasse med sneakers"></a>
</body></html>"""


def test_fetch_over_http():
    """Real HTTP against a local server with a made-up page. The crawler refuses
    local addresses (see test_untrusted_input.py), so that check is off here."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from app import fetch
    from app.fetch import get, visible_text, same_domain_links

    fetch._is_public = lambda address: True

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            found = self.path == "/"
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(LISTING_PAGE.encode("utf-8") if found else b"")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        resp = get(url)
        assert resp is not None, "request failed"
        text = visible_text(resp.text)
        assert len(text) > 100 and "hidden" not in text
        links = same_domain_links(resp.text, url, limit=60)
        assert links == [
            (url + "lot/1", "Brugt 3D printer med to ruller filament"),
            (url + "lot/2", "Boremaskine i kuffert"),
            (url + "lot/3", "Kasse med sneakers"),
        ], links
        assert get(url + "missing") is None, "an HTTP error must give None"
    finally:
        server.shutdown()
        server.server_close()


def test_titleless_extraction_is_skipped_and_never_clobbers():
    """Regression: found in production - extraction sometimes returns a fully-empty dict (no title/bid/closing) for
    a sparse/closed real listing. A brand-new item like that must not be
    inserted (useless card), and a later empty extraction on an ALREADY-known
    item must not blank out its existing good title."""
    from types import SimpleNamespace
    from app import db, crawler, llm

    crawler.get = lambda url: SimpleNamespace(text="<html><body>irrelevant</body></html>")

    empty_fields = {
        "title": None, "description": None, "image_url": None, "currency": "DKK",
        "current_bid": None, "quantity": 1, "category": None, "location": None,
        "closing_at": None, "reserve_met": None,
    }
    llm.extract_listing_fields = lambda text: empty_fields
    llm.estimate_value = lambda *a, **kw: None

    site_id = db.upsert_site("Titleless test site", "https://titleless.test", "https://titleless.test/", source="seed")

    # brand-new item, extraction found nothing - must not be inserted at all
    crawler._process_item_page(site_id, "https://titleless.test/sparse-item", "Test")
    assert db.get_item_by_url("https://titleless.test/sparse-item") is None, "titleless new item must be skipped"

    # an existing item with a good title must survive a later empty extraction
    good_fields = dict(empty_fields, title="Rigtig titel", current_bid=100.0, closing_at="2027-01-01T12:00:00")
    llm.extract_listing_fields = lambda text: good_fields
    crawler._process_item_page(site_id, "https://titleless.test/known-item", "Test")
    row = db.get_item_by_url("https://titleless.test/known-item")
    assert row["title"] == "Rigtig titel"

    # The page must differ, or the second extraction is skipped as "unchanged".
    crawler.get = lambda url: SimpleNamespace(text="<html><body>something went wrong</body></html>")
    calls = []
    llm.extract_listing_fields = lambda text: calls.append(1) or empty_fields
    for _ in range(3):
        crawler._process_item_page(site_id, "https://titleless.test/known-item", "Test")
    row = db.get_item_by_url("https://titleless.test/known-item")
    assert row["title"] == "Rigtig titel", "an already-known good title must not be clobbered by a later empty extraction"
    assert row["current_bid"] == 100.0 and row["closing_at"] == "2027-01-01T12:00:00", dict(row)
    assert len(calls) == 1, f"the same empty page was paid for {len(calls)} times"

    # When the page is back, it must be read again.
    crawler.get = lambda url: SimpleNamespace(text="<html><body>back again</body></html>")
    llm.extract_listing_fields = lambda text: dict(good_fields, current_bid=150.0)
    crawler._process_item_page(site_id, "https://titleless.test/known-item", "Test")
    assert db.get_item_by_url("https://titleless.test/known-item")["current_bid"] == 150.0


def test_a_smaller_lot_does_not_keep_the_value_of_the_big_one():
    """The auction house corrects a lot from 12 chairs to 1. The value was
    estimated for 12, and must not be compared with the bid on one chair."""
    from types import SimpleNamespace
    from app import db, crawler, llm

    calls = []
    llm.estimate_value = lambda *a: calls.append(a) or {"estimated_unit_value_dkk": 200, "estimated_total_value_dkk": 1800}
    site_id = db.upsert_site("Quantity test", "https://antal.test", "https://antal.test/", source="seed")

    def visit(text, quantity, bid=100):
        crawler.get = lambda url: SimpleNamespace(text=f"<h1>{text}</h1>")
        llm.extract_listing_fields = lambda text: {"title": "Opdigtede stole", "current_bid": bid, "quantity": quantity}
        crawler._process_item_page(site_id, "https://antal.test/1", "Test")
        row = db.get_item_by_url("https://antal.test/1")
        return row["estimated_total_value"], row["deal_score"]

    assert visit("12 stole", 12) == (1800, 1800 / 120)
    assert visit("12 stole, nyt bud", 12, bid=200) == (1800, 1800 / 240)
    assert visit("1 stol", 1) == (150, 150 / 120)  # 1800 / 12
    assert visit("12 stole igen", 12) == (1800, 1800 / 120)
    # No number in the answer means that it was not found, not that there is one chair.
    assert visit("Stole", None) == (1800, 1800 / 120)
    assert len(calls) == 1, "a corrected quantity must not cost a new valuation"


def test_a_date_without_a_year_does_not_come_back_next_year():
    """"6. juli 18:00" means the nearest July. Read again half a year later, that
    is the next one, and a closed auction would open again on the dashboard."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from app import db, crawler, llm

    site_id = db.upsert_site("Year test", "https://aar.test", "https://aar.test/", source="seed")
    llm.estimate_value = lambda *a: None
    crawler.get = lambda url: SimpleNamespace(text=f"<h1>{url}</h1>")
    want = crawler._parse_closing_at("6. juli kl. 18:00")
    for number, (answer, stored) in enumerate((
        ("6. juli kl. 18:00", want.isoformat()),
        ("2099-01-01T12:00:00", "2099-01-01T12:00:00"),
        ("snart", "snart"),
        (None, None),
    )):
        url = f"https://aar.test/{number}"
        llm.extract_listing_fields = lambda text: {"title": "Opdigtet vare", "closing_at": answer}
        crawler._process_item_page(site_id, url, "Test")
        assert db.get_item_by_url(url)["closing_at"] == stored

    # The page changes long after the item closed, and is read again: it is still the same July.
    # A new date on the same page is the nearest one.
    now = datetime.now(crawler._LOCAL_TZ)
    closed = (now - timedelta(days=250)).replace(hour=18, minute=0, second=0, microsecond=0)
    item = db.get_item_by_url("https://aar.test/0")
    db.update_item_fields(item["id"], {"closing_at": closed.isoformat()})
    months = "januar februar marts april maj juni juli august september oktober november december".split()
    soon = (now + timedelta(days=20)).replace(hour=18, minute=0, second=0, microsecond=0)
    for text, moment in (("a", closed), ("b", soon)):
        crawler.get = lambda url: SimpleNamespace(text=f"<h1>{text}</h1>")
        llm.extract_listing_fields = lambda t: {
            "title": "Opdigtet vare", "closing_at": f"{moment.day}. {months[moment.month - 1]} kl. 18:00"}
        crawler._process_item_page(site_id, "https://aar.test/0", "Test")
        stored = crawler._parse_closing_at(db.get_item_by_url("https://aar.test/0")["closing_at"])
        assert stored.date() == moment.date(), (stored, moment)


def test_process_item_page_direct():
    from types import SimpleNamespace
    from app import db, crawler, llm

    crawler.get = lambda url: SimpleNamespace(text="<html><body>12 kontorstole i sort stof</body></html>")

    def fake_extract(text):
        return {
            "title": "12 kontorstole i sort stof",
            "description": "Opdigtet testvare",
            "image_url": "https://example.test/img.jpg",
            "currency": "DKK",
            "current_bid": 400,
            "quantity": 12,
            "category": "Kontor",
            "location": "Testby",
            "closing_at": "2099-09-06T18:56:00",
            "reserve_met": False,
        }

    def fake_value(title, description, category, quantity):
        return {
            "estimated_unit_value_dkk": 200,
            "estimated_total_value_dkk": 2400,
            "confidence": "medium",
            "reasoning": "test stub reasoning",
            "comparable_sources": ["stub"],
        }

    llm.extract_listing_fields = fake_extract
    llm.estimate_value = fake_value

    url = "https://direct.test/lot/12-kontorstole"
    site_id = db.upsert_site("Direct test site", "https://direct.test", "https://direct.test/", source="seed")
    crawler._process_item_page(site_id, url, "test-category")

    row = db.get_item_with_site_by_url(url)
    assert row is not None, "item was not inserted"
    assert row["current_bid"] == 400
    expected_score = 2400 / (400 * 1.20)
    assert abs(row["deal_score"] - expected_score) < 0.01

    calls = {"n": 0}

    def fake_value_counts_calls(*a, **kw):
        calls["n"] += 1
        return fake_value(*a, **kw)

    llm.estimate_value = fake_value_counts_calls
    crawler._process_item_page(site_id, url, "test-category")
    assert calls["n"] == 0, "valuation was re-run on an already-valued item"


def test_closing_at_parsing():
    from app.crawler import _parse_closing_at

    iso = _parse_closing_at("2026-09-06T18:56:00")
    assert iso.month == 9 and iso.day == 6, f"ISO date misparsed: {iso}"
    danish = _parse_closing_at("6. september 2026 kl. 18:56")
    assert (danish.month, danish.day) == (9, 6), f"Danish free-text date misparsed: {danish}"
    assert _parse_closing_at(None) is None
    assert _parse_closing_at("not a date at all !!") is None


def test_site_backoff():
    from app import db

    site_id = db.upsert_site("Backoff test site", "https://backoff.test", "https://backoff.test/", source="seed")
    due_before = {s["id"] for s in db.list_due_sites()}
    assert site_id in due_before

    db.mark_site_crawled(site_id, error="simulated failure")
    row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    assert row["consecutive_failures"] == 1
    assert row["backoff_until"] is not None
    due_after = {s["id"] for s in db.list_due_sites()}
    assert site_id not in due_after

    db.mark_site_crawled(site_id, error=None)
    row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    assert row["consecutive_failures"] == 0
    assert row["backoff_until"] is None
    assert row["status"] == "verified"


def test_deal_score_currency_guard():
    from app.crawler import _compute_deal_score

    assert _compute_deal_score(6500, 75, "DKK") is not None
    assert _compute_deal_score(6500, 75, "dkk") is not None
    assert _compute_deal_score(6500, 75, "EUR") is None
    assert _compute_deal_score(6500, 75, None) is not None


def test_dashboard_groups_identical_titles():
    """Regression: a wholesale liquidation site lists many real, distinctly-URLed
    lots under an identical generic title ("25 x X") - the dashboard groups
    those into one collapsible card instead of showing them as flat duplicates."""
    from app import db

    site_id = db.upsert_site("Group test site", "https://grouptest.test", "https://grouptest.test/", source="seed")
    for n in range(3):
        item_id = db.insert_item(site_id, f"https://grouptest.test/lot-{n}", "Test")
        db.update_item_fields(item_id, {"title": "Identical lot title", "current_bid": 50.0, "currency": "DKK"})

    from fastapi.testclient import TestClient
    from app.web.app import app

    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "&times;3" in resp.text, "grouped card should show a x3 count badge"
    assert resp.text.count('href="https://grouptest.test/lot-') == 3, "all 3 real lot links must still be present"


def test_dashboard_never_groups_unrelated_titleless_items():
    """Regression: grouping keyed purely on (title, site_name) would merge any
    two items that both happen to have title=None into one fake 'duplicate'
    card, mixing two unrelated auction lots together."""
    from app import db

    site_id = db.upsert_site("Titleless group test", "https://titlelessgroup.test", "https://titlelessgroup.test/", source="seed")
    for n in range(2):
        item_id = db.insert_item(site_id, f"https://titlelessgroup.test/lot-{n}", "Test")
        db.update_item_fields(item_id, {"current_bid": 50.0, "currency": "DKK"})  # title stays NULL

    from fastapi.testclient import TestClient
    from app.web.app import app

    client = TestClient(app)
    resp = client.get("/?category=Test")
    assert resp.status_code == 200
    assert resp.text.count('href="https://titlelessgroup.test/lot-') == 2, (
        "both titleless lots must still be linked"
    )
    assert "&times;2" not in resp.text, "two unrelated titleless items must not be merged into one x2 group"
    assert "No title" in resp.text


def test_pictures_are_only_loaded_when_asked_for():
    """The address comes from the auction page. Loading it tells its owner who is looking, and when."""
    from app import db
    from app.web import app as web

    site_id = db.upsert_site("Picture test", "https://picture.test", "https://picture.test/", source="seed")
    for n, address in enumerate(["https://picture.test/a.jpg", "http://192.0.2.7/b.gif", "data:image/png;base64,AA"]):
        item_id = db.insert_item(site_id, f"https://picture.test/{n}", "Pictures")
        db.update_item_fields(item_id, {"title": f"Item {n}", "current_bid": 1.0, "image_url": address})

    from fastapi.testclient import TestClient

    client = TestClient(web.app)
    assert "<img" not in client.get("/?category=Pictures").text
    web.SHOW_IMAGES = True
    try:
        page = client.get("/?category=Pictures").text
    finally:
        web.SHOW_IMAGES = False
    assert page.count("<img") == 1, "only https addresses"
    assert '<img src="https://picture.test/a.jpg" alt="" referrerpolicy="no-referrer"' in page


def test_dashboard_counts_respect_category_filter():
    """Regression: the 'Good deals (N)' tab badge used to always show the
    GLOBAL deal count even while filtered to one category, so the badge
    number didn't match what clicking the tab actually showed."""
    from app import db

    site_id = db.upsert_site("Badge count test", "https://badgecount.test", "https://badgecount.test/", source="seed")

    item_a = db.insert_item(site_id, "https://badgecount.test/a", "CategoryA")
    db.update_item_fields(item_a, {"title": "Item A", "current_bid": 100.0, "currency": "DKK"})
    db.set_valuation(item_a, 1000.0, 1000.0, "high", "r", "s", 8.0)  # a "good deal" in CategoryA

    item_b = db.insert_item(site_id, "https://badgecount.test/b", "CategoryB")
    db.update_item_fields(item_b, {"title": "Item B", "current_bid": 100.0, "currency": "DKK"})
    db.set_valuation(item_b, 1000.0, 1000.0, "high", "r", "s", 8.0)  # a "good deal" in CategoryB

    from fastapi.testclient import TestClient
    from app.web.app import app

    client = TestClient(app)
    resp = client.get("/?category=CategoryA")
    assert resp.status_code == 200
    assert "Good deals (1)" in resp.text, "badge should count only CategoryA's 1 deal, not both categories'"
    assert "Item B" not in resp.text


def test_category_with_special_chars_is_urlencoded():
    """Regression: a category label is user-editable via /keywords and was
    interpolated into nav/tab hrefs without encoding - "Bil & MC" would break
    the query string."""
    from app import db

    db.add_keyword_category("Bil & MC", ["testbilmcterm"])
    site_id = db.upsert_site("Urlencode test site", "https://urlencodetest.test", "https://urlencodetest.test/", source="seed")
    item_id = db.insert_item(site_id, "https://urlencodetest.test/a", "Bil & MC")
    db.update_item_fields(item_id, {"title": "Bil til salg", "current_bid": 100.0, "currency": "DKK"})

    from fastapi.testclient import TestClient
    from app.web.app import app

    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "category=Bil+%26+MC" in resp.text or "category=Bil%20%26%20MC" in resp.text, (
        "category label with '&' must be urlencoded in nav links, not interpolated raw"
    )
    assert 'category=Bil & MC"' not in resp.text
    db.delete_keyword_category("Bil & MC")


def test_keywords_page_label_with_quote_renders_safely():
    """Regression: a category label containing an apostrophe used to be
    interpolated raw into an inline onsubmit JS string, breaking the generated
    JavaScript. Now it goes through a data-* attribute instead."""
    from app import db

    db.add_keyword_category("Herrer's sko", ["testherrerssko"])

    from fastapi.testclient import TestClient
    from app.web.app import app

    client = TestClient(app)
    resp = client.get("/keywords")
    assert resp.status_code == 200
    assert "onsubmit=" not in resp.text, "delete form must not use inline onsubmit with interpolated label"
    assert 'class="delete-form"' in resp.text
    db.delete_keyword_category("Herrer's sko")


def test_browser_gets_the_closing_time_in_utc():
    """A time without a zone is Danish time to the server, but the viewer's own
    local time to the browser. So the page must carry the zone."""
    from app import db

    site_id = db.upsert_site("UTC test", "https://utc.test", "https://utc.test/", source="seed")
    for number, closing_at in enumerate(("2099-01-01T16:04:00", "1. juli 2099 kl. 16:04", None)):
        item_id = db.insert_item(site_id, f"https://utc.test/{number}", "UtcTest")
        db.update_item_fields(item_id, {"title": f"Vare {number}", "current_bid": 1.0, "closing_at": closing_at})

    from fastapi.testclient import TestClient
    from app.web.app import app
    import re

    page = TestClient(app).get("/?category=UtcTest").text
    found = sorted(re.findall(r'data-closing="([^"]*)"', page))
    assert found == ["", "2099-01-01T15:04:00+00:00", "2099-07-01T14:04:00+00:00"], found


def test_item_without_a_closing_time_closes_when_it_is_gone():
    """Without a closing time, a lot that had left the site stayed among the open ones forever."""
    import contextlib

    from app import db
    from app.web import app as web

    site_id = db.upsert_site("Gone test", "https://gone.test", "https://gone.test/", source="seed")
    for number, (days, closing_at) in enumerate(((1, None), (30, None), (30, "2099-01-01T12:00:00"))):
        url = f"https://gone.test/{number}"
        db.update_item_fields(db.insert_item(site_id, url, "Gone"), {"title": "Vare", "closing_at": closing_at})
        with contextlib.closing(db.get_conn()) as conn:
            conn.execute("UPDATE items SET last_seen_at = datetime('now', ?) WHERE url = ?", (f"-{days} days", url))
            conn.commit()

    closed = [web._prepare(dict(db.get_item_by_url(f"https://gone.test/{n}")))["is_closed"] for n in range(3)]
    assert closed == [False, True, False], closed


def test_empty_watch_list_survives_a_restart():
    from app import db

    db.init_db()
    config = [{"label": "From config", "terms": ["fromconfig"]}]
    db.seed_keywords_from_yaml_if_empty(config)
    before = db.list_keyword_groups()
    for group in before:
        db.delete_keyword_category(group["label"])
    db.seed_keywords_from_yaml_if_empty(config)
    after = db.list_keyword_pairs()
    for group in before:
        db.add_keyword_category(group["label"], group["terms"])
    assert after == [], f"deleted keywords came back: {after}"


def test_dashboard_survives_old_invalid_valuations():
    """Rows from before the check on amounts: the page failed on every load."""
    from app import db
    from fastapi.testclient import TestClient
    from app.web.app import app

    site_id = db.upsert_site("Old rows", "https://oldrows.test", "https://oldrows.test/", source="seed")
    for number, (total, score) in enumerate((("unknown", None), (float("inf"), float("inf")), (900.0, 7.5))):
        item_id = db.insert_item(site_id, f"https://oldrows.test/{number}", "OldRows")
        db.update_item_fields(item_id, {"title": f"Old {number}"})
        db.set_valuation(item_id, None, total, "low", "r", "s", score)
    db.init_db()  # what both programs do when they start
    page = TestClient(app).get("/?category=OldRows")
    assert page.status_code == 200 and all(f"Old {n}" in page.text for n in range(3))
    assert "7.50x" in page.text and "900 DKK" in page.text, "a valid valuation must be kept"
    assert "inf" not in page.text.split('class="grid"')[1].split("<script>")[0]


def test_cli_calls_are_shown_as_not_tracked():
    from app import db, llm
    from fastapi.testclient import TestClient
    from app.web.app import app

    llm._finish_cli_call(llm._start_cli_call(), "extract_cli", {"input_tokens": 10})
    page = TestClient(app).get("/").text
    assert "extract_cli: 1 (cost not tracked)" in page and "extract_cli: $" not in page


def test_web_app_renders():
    from fastapi.testclient import TestClient
    from app.web.app import app

    client = TestClient(app)
    for url in ["/", "/?view=deals", "/keywords"]:
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} -> {resp.status_code}: {resp.text[:300]}"


if __name__ == "__main__":
    r = Runner()
    r.step("config", test_config)
    r.step("db", test_db)
    r.step("matching", test_matching)
    r.step("fetch over HTTP", test_fetch_over_http)
    r.step("titleless extraction skipped and never clobbers", test_titleless_extraction_is_skipped_and_never_clobbers)
    r.step("process item page: extract, value once, cache", test_process_item_page_direct)
    r.step("closing_at parsing", test_closing_at_parsing)
    r.step("a smaller lot gets a smaller value", test_a_smaller_lot_does_not_keep_the_value_of_the_big_one)
    r.step("a date without a year is stored with one", test_a_date_without_a_year_does_not_come_back_next_year)
    r.step("dashboard groups identical titles", test_dashboard_groups_identical_titles)
    r.step("dashboard never groups unrelated titleless items", test_dashboard_never_groups_unrelated_titleless_items)
    r.step("pictures are only loaded when asked for", test_pictures_are_only_loaded_when_asked_for)
    r.step("dashboard counts respect category filter", test_dashboard_counts_respect_category_filter)
    r.step("category with special chars is urlencoded", test_category_with_special_chars_is_urlencoded)
    r.step("keywords page label with quote renders safely", test_keywords_page_label_with_quote_renders_safely)
    r.step("site backoff", test_site_backoff)
    r.step("deal score currency guard", test_deal_score_currency_guard)
    r.step("browser gets the closing time in UTC", test_browser_gets_the_closing_time_in_utc)
    r.step("item without a closing time closes when it is gone", test_item_without_a_closing_time_closes_when_it_is_gone)
    r.step("empty watch list survives a restart", test_empty_watch_list_survives_a_restart)
    r.step("dashboard survives old invalid valuations", test_dashboard_survives_old_invalid_valuations)
    r.step("CLI calls are shown as not tracked", test_cli_calls_are_shown_as_not_tracked)
    r.step("web app render", test_web_app_renders)
    r.finish()
