"""
Text, links and addresses from web pages, APIs and the model are untrusted: they
must not reach the local network, the watch list or the reader's browser. Only
local servers and made-up pages are used.
"""
import ssl
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

from _helpers import bootstrap, Runner

bootstrap("auktions_scanner_test_untrusted_input.db")


def _server(requests_seen: list, redirect_to: str | None = None) -> HTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests_seen.append(self.path)
            self.send_response(302 if redirect_to else 200)
            if redirect_to:
                self.send_header("Location", redirect_to)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_local_addresses_are_refused():
    from app import fetch

    for address in ("127.0.0.1", "192.0.2.1", "169.254.169.254", "::1", "fe80::1%3", "::ffff:127.0.0.1", "0.0.0.0"):
        assert not fetch._is_public(address), address
    for address in ("8.8.8.8", "2001:4860:4860::8888", "::ffff:8.8.8.8"):
        assert fetch._is_public(address), address

    seen: list = []
    server = _server(seen)
    try:
        for host in ("127.0.0.1", "localhost"):
            assert fetch.get(f"http://{host}:{server.server_port}/admin") is None
        assert fetch.get("file:///etc/hosts") is None
        assert seen == [], f"the local server was asked for {seen}"
        fetch._is_public = lambda address: True
        assert fetch.get(f"http://127.0.0.1:{server.server_port}/admin") is not None  # the server does work
    finally:
        server.shutdown()
        server.server_close()


def test_redirect_to_a_local_address_is_refused():
    from app import fetch

    inside: list = []
    outside: list = []
    target = _server(inside)
    start = _server(outside, redirect_to=f"http://127.0.0.1:{target.server_port}/admin")
    answers = [True, False]  # the first address counts as public, the second does not
    fetch._is_public = lambda address: answers.pop(0)
    try:
        assert fetch.get(f"http://127.0.0.1:{start.server_port}/") is None
    finally:
        for server in (start, target):
            server.shutdown()
            server.server_close()
    assert outside == ["/"] and inside == [], (outside, inside)


def test_discovered_site_waits_for_approval():
    from app import db, discovery, llm

    db.init_db()
    llm.discover_auction_houses = lambda existing: [
        {"name": "Suggested", "base_url": "https://suggested.test", "listing_url": "http://127.0.0.1/admin"}
    ]
    discovery.run_discovery()

    def due():
        return {s["base_url"]: s["listing_url"] for s in db.list_due_sites()}

    assert "https://suggested.test" in {s["base_url"] for s in db.list_sites()}
    assert "https://suggested.test" not in due(), "a model's suggestion must not be crawled by itself"
    discovery.seed_known_sites(
        [{"name": "Approved", "base_url": "https://suggested.test", "listing_url": "https://suggested.test/lots"}]
    )
    assert due().get("https://suggested.test") == "https://suggested.test/lots", "config.yaml decides the address"


def test_catalog_crawl_stays_on_the_site():
    from app import crawler, db

    db.init_db()
    db.add_keyword_category("Offsite", ["zzzoffsite"])
    pages = {
        "https://home.test/": """<a href="/catalog/1">a</a><a href="https://elsewhere.test/catalog/2">b</a>""",
        "https://home.test/catalog/1": """<div><p>En zzzoffsite vare</p><a href="https://elsewhere.test/product/1">x</a></div>
                                          <div><p>En zzzoffsite vare mere</p><a href="/product/2">x</a></div>""",
    }
    fetched, processed = [], []
    crawler.get = lambda url: fetched.append(url) or SimpleNamespace(text=pages.get(url, ""))
    crawler._process_item_page = lambda site_id, url, label: processed.append(url)
    crawler.crawl_catalogs(
        {"id": 1, "name": "Home", "base_url": "https://home.test", "listing_url": "https://home.test/"},
        {"link_pattern": r"/catalog/\d+$", "item_selector": "div", "text_selector": "p", "link_selector": "a"},
    )
    db.delete_keyword_category("Offsite")
    assert fetched == ["https://home.test/", "https://home.test/catalog/1"], fetched
    assert processed == ["https://home.test/product/2"], processed


def test_only_http_links_are_stored_and_shown():
    from app import crawler, db
    from app.web.app import app
    from fastapi.testclient import TestClient

    db.init_db()
    db.add_keyword_category("LinkTest", ["zzzlink"])
    site_id = db.upsert_site("Link test", "https://links.test", "https://links.test/")
    bad = ["javascript:alert(1)", "data:text/html,x", "//links.test/3", "/lot/4", None]
    items = [{"title": f"Zzzlink vare {n}", "url": url} for n, url in enumerate(bad + ["https://links.test/ok"])]
    items = [None, "text", {"title": 5}, *items]  # a broken row must not stop the ones after it
    crawler.get = lambda url: SimpleNamespace(json=lambda: {"items": items, "pagination": {"total_pages": 1}})
    crawler.crawl_json_api({"id": site_id, "name": "Link test"}, {"url": "https://links.test/api?{page}{q}"})
    db.delete_keyword_category("LinkTest")
    assert [i["url"] for i in db.list_active_items()] == ["https://links.test/ok"]

    # One that is already in the database, from before this check.
    item_id = db.insert_item(site_id, "javascript:alert(2)", "LinkTest")
    db.update_item_fields(item_id, {"title": "Old item"})
    page = TestClient(app).get("/").text
    assert "Old item" in page and "javascript:" not in page and 'href="https://links.test/ok"' in page


def test_other_websites_cannot_change_the_watch_list():
    from app import db
    from app.web.app import app
    from fastapi.testclient import TestClient

    client = TestClient(app, follow_redirects=False)
    form = {"label": "Planted", "terms": "planted"}

    def labels():
        return {group["label"] for group in db.list_keyword_groups()}

    for origin in ("https://evil.example", "null", "http://testserver:8001"):
        assert client.post("/keywords/add", data=form, headers={"Origin": origin}).status_code == 403, origin
    assert client.post("/keywords/add", data=form, headers={"Host": "evil.example"}).status_code == 400
    assert "Planted" not in labels()

    # The dashboard's own form still works, and only it can delete.
    assert client.post("/keywords/add", data=form, headers={"Origin": "http://testserver"}).status_code == 303
    assert "Planted" in labels()
    assert client.post("/keywords/delete", data={"label": "Planted"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert "Planted" in labels()
    assert client.post("/keywords/delete", data={"label": "Planted"}, headers={"Origin": "http://testserver"}).status_code == 303
    assert "Planted" not in labels()


def test_mail_server_certificate_is_checked():
    from app import notifier

    contexts = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def starttls(self, *, context=None):
            contexts.append(context)

        def sendmail(self, *args):
            pass

    old = notifier.SMTP_HOST, notifier.ALERT_EMAIL_TO, notifier.smtplib
    notifier.SMTP_HOST, notifier.ALERT_EMAIL_TO, notifier.smtplib = "smtp.test", "x@example.test", SimpleNamespace(SMTP=FakeSMTP)
    try:
        assert notifier.send_email("subject", "body") is True
    finally:
        notifier.SMTP_HOST, notifier.ALERT_EMAIL_TO, notifier.smtplib = old
    (context,) = contexts
    assert context is not None and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


if __name__ == "__main__":
    r = Runner()
    r.step("local addresses are refused", test_local_addresses_are_refused)
    r.step("redirect to a local address is refused", test_redirect_to_a_local_address_is_refused)
    r.step("discovered site waits for approval", test_discovered_site_waits_for_approval)
    r.step("catalog crawl stays on the site", test_catalog_crawl_stays_on_the_site)
    r.step("only http links are stored and shown", test_only_http_links_are_stored_and_shown)
    r.step("other websites cannot change the watch list", test_other_websites_cannot_change_the_watch_list)
    r.step("mail server certificate is checked", test_mail_server_certificate_is_checked)
    r.finish()
