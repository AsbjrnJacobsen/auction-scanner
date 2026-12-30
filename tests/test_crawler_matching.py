"""
Keyword matching and crawling. The first bug here: the crawler matched the text
of the WHOLE page instead of each link's own text, so "Terms" and "Log in" links
were stored as items as soon as a keyword appeared anywhere on the page.
All pages are made up.
"""
from types import SimpleNamespace

from _helpers import bootstrap, Runner

bootstrap("auktions_scanner_test_matching.db")


def test_word_boundary_matching():
    from app import db
    from app.config import WATCH_KEYWORDS
    from app.matching import find_matching_label

    db.init_db()
    db.seed_keywords_from_yaml_if_empty(WATCH_KEYWORDS)

    assert find_matching_label("Flotte sneakers, str 42") == "Shoes"
    assert find_matching_label("Diskotek lyskæde til salg") is None, "'disko' must not match 'sko'"
    assert find_matching_label("Boremaskine, bits og kuffert mm") == "Tools"
    assert find_matching_label("Stor 3D printer med tilbehør") == "3D printers"
    assert find_matching_label("Pæn sofa til den lille stue") is None


def test_query_string_deduplication():
    """Regression: a detail link that differs only by a query string (e.g.
    "?auctionStatus=1") is the same page, not a distinct item - found in
    production as a real duplicate."""
    from app.fetch import same_domain_links

    html = """
    <html><body>
    <a href="/auktioner/lynauktion-foo">Flot LYNAUKTION vare til salg</a>
    <a href="/auktioner/lynauktion-foo?auctionStatus=1">Flot LYNAUKTION vare til salg</a>
    <a href="/auktioner/anden-vare-bar">En helt anden vare til salg</a>
    </body></html>
    """
    links = same_domain_links(html, "https://example.test", limit=60)
    urls = [u for u, _ in links]
    assert urls.count("https://example.test/auktioner/lynauktion-foo") == 1, (
        f"query-string variant should have deduped away, got: {urls}"
    )
    assert "https://example.test/auktioner/anden-vare-bar" in urls


def test_relative_links_start_from_the_page_they_are_on():
    """"lot/42" on /auctions/current/ was read as /lot/42, so the lot was never found."""
    from app import crawler, fetch

    html = '<h2>Aktive auktioner</h2><a href="lot/42">Opdigtet havebord i eg</a><a href="/lot/7">Opdigtet stol i eg</a>'
    page = "https://example.test/auctions/current/"
    expected = ["https://example.test/auctions/current/lot/42", "https://example.test/lot/7"]
    assert [u for u, _ in fetch.same_domain_links(html, "https://example.test", page=page)] == expected
    assert [u for u, _ in crawler._links_after_heading(html, "https://example.test", "Aktive auktioner", 60, page=page)] == expected

    # A redirect decides where the links start from.
    fetched = []
    crawler.get = lambda url: fetched.append(url) or SimpleNamespace(text=html, url=page)
    crawler.find_matching_label = lambda text: "Test"
    crawler._process_item_page = lambda site_id, url, label: fetched.append(url)
    crawler.db.mark_site_crawled = lambda *a, **kw: None
    crawler.crawl_site({"id": 1, "name": "x", "base_url": "https://example.test", "listing_url": "https://example.test/auctions"})
    assert fetched == ["https://example.test/auctions", *expected]


def test_picture_link_does_not_hide_the_title_link():
    """The first link to a lot is often a picture without text. It used to win,
    and the title in the second link was never matched."""
    from app.fetch import same_domain_links

    html = '<a href="/lot/1"><img src="x.jpg"></a><a href="/lot/2">Vare B</a><a href="/lot/1">Opdigtet havebord i eg</a>'
    assert same_domain_links(html, "https://example.test", limit=2) == [
        ("https://example.test/lot/1", "Opdigtet havebord i eg"), ("https://example.test/lot/2", "Vare B"),
    ]


def test_lots_told_apart_by_ref_are_not_merged():
    from app.fetch import same_domain_links

    html = '<a href="/lot?ref=101">Vare A</a><a href="/lot?ref=102">Vare B</a>'
    urls = [u for u, _ in same_domain_links(html, "https://example.test")]
    assert urls == ["https://example.test/lot?ref=101", "https://example.test/lot?ref=102"], urls


def test_unknown_query_param_is_not_stripped():
    """A code-review flagged that blanket-stripping every query string could
    silently merge real distinct lots on a (currently hypothetical) future
    site that uses a query param to identify items - only the known-noisy
    params in _NOISE_QUERY_PARAMS should be dropped."""
    from app.fetch import same_domain_links

    html = """
    <html><body>
    <a href="/lot?id=123">Vare A til salg her</a>
    <a href="/lot?id=456">Vare B til salg her</a>
    </body></html>
    """
    links = same_domain_links(html, "https://example.test", limit=60)
    urls = {u for u, _ in links}
    assert urls == {"https://example.test/lot?id=123", "https://example.test/lot?id=456"}, (
        f"an unrecognized query param must not be stripped away, got: {urls}"
    )


def test_keyword_crud():
    from app import db

    db.add_keyword_category("Zzz-test", ["zzztermA", "zzztermB"])
    groups = db.list_keyword_groups()
    assert any(g["label"] == "Zzz-test" for g in groups)
    db.delete_keyword_category("Zzz-test")
    groups = db.list_keyword_groups()
    assert not any(g["label"] == "Zzz-test" for g in groups)


def test_keyword_category_dedup_is_case_insensitive():
    """Regression: adding "zzz-case" and later "ZZZ-Case" from the dashboard
    must merge into one category, not two duplicate-looking ones - SQLite's
    default collation is case-sensitive."""
    from app import db

    db.delete_keyword_category("Zzz-Case")  # in case a prior run left this behind
    db.add_keyword_category("Zzz-Case", ["zzzcaseterm1"])
    db.add_keyword_category("zzz-case", ["zzzcaseterm2"])  # different casing, same category

    groups = [g for g in db.list_keyword_groups() if g["label"].lower() == "zzz-case"]
    assert len(groups) == 1, f"expected exactly one merged category, got: {groups}"
    assert set(groups[0]["terms"]) == {"zzzcaseterm1", "zzzcaseterm2"}
    db.delete_keyword_category(groups[0]["label"])


def test_matching_cache_invalidated_on_keyword_change():
    """Regression: find_matching_label used to reconnect to SQLite and
    recompile every regex on every single call - now cached, but must
    invalidate immediately (not just eventually) when keywords change via the
    dashboard, or an added/removed category would need a redeploy to apply."""
    from app import db
    from app.matching import find_matching_label

    db.delete_keyword_category("Zzz-Cache-Test")
    assert find_matching_label("et zzzcachetestterm fund") is None

    db.add_keyword_category("Zzz-Cache-Test", ["zzzcachetestterm"])
    assert find_matching_label("et zzzcachetestterm fund") == "Zzz-Cache-Test"

    db.delete_keyword_category("Zzz-Cache-Test")
    assert find_matching_label("et zzzcachetestterm fund") is None


def test_crawl_cycle_picks_up_keywords_added_by_another_process():
    """Regression 2026-12-28: the dashboard and the worker are separate
    processes. Writing the row directly (not via db.add_keyword_category, which
    clears this process's cache) is what the worker actually experiences."""
    import contextlib

    from app import db, crawler
    from app.matching import find_matching_label

    db.delete_keyword_category("Zzz-Other-Process")
    assert find_matching_label("et zzzotherprocess fund") is None  # fills the cache

    with contextlib.closing(db.get_conn()) as conn:
        conn.execute("INSERT INTO keywords (label, term) VALUES ('Zzz-Other-Process', 'zzzotherprocess')")
        conn.commit()

    original = db.list_due_sites
    db.list_due_sites = lambda: []
    try:
        crawler.crawl_all_verified_sites()
    finally:
        db.list_due_sites = original
    assert find_matching_label("et zzzotherprocess fund") == "Zzz-Other-Process"
    db.delete_keyword_category("Zzz-Other-Process")


def test_homepage_crawl_rejects_sitewide_false_positives():
    """The core regression test for the site-wide matcher bug (fixed 2026-08-25)."""
    from app import db, crawler

    fake_html = """
    <html><body>
    <nav>
      <a href="/kategori/elektronik">Elektronik</a>
      <a href="/kategori/sko">Sko</a>
    </nav>
    <a href="/log-pa">Log p&aring;</a>
    <a href="/praktisk-information/kobsvilkar">K&oslash;bsvilk&aring;r</a>
    <a href="/vare/123-playstation">Flot Playstation 5 konsol s&aelig;lges</a>
    <a href="/vare/456-sofa">P&aelig;n sofa til stuen</a>
    </body></html>
    """
    processed = []
    crawler._process_item_page = lambda site_id, url, label: processed.append((url, label))
    crawler.get = lambda url: SimpleNamespace(text=fake_html)

    site_id = db.upsert_site("Fake Site", "https://fake.test", "https://fake.test/listing", source="seed")
    site_row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    crawler.crawl_site(site_row)

    urls = [u for u, _ in processed]
    assert any("playstation" in u for u in urls), "real item must be processed"
    assert not any("kobsvilkar" in u for u in urls), "Købsvilkår regression!"
    assert not any("log-pa" in u for u in urls), "Log på regression!"
    assert not any("sofa" in u for u in urls), "unrelated link must not match"
    assert not any(u.endswith("/kategori/sko") for u in urls), "bare nav category label must not match"
    assert len(processed) == 1, f"expected exactly 1 real match, got {len(processed)}: {processed}"


def test_search_expand_sessions_crawls_lots_inside_session_page():
    """Regression coverage for a site whose search endpoint returns
    auction-SESSION pages (many lots each, generic titles like "Online
    Auction - 152 lots"), not single-lot pages directly. search_expand_sessions
    tells crawl_site_search to open each session and match keywords against its
    own lot links, instead of requiring the session's generic title to match."""
    from urllib.parse import quote

    from app import db, crawler

    db.delete_keyword_category("Zzz-Session-Test")
    db.add_keyword_category("Zzz-Session-Test", ["zzzsessiontest"])

    site_id = db.upsert_site(
        "Session Fake Site",
        "https://session.test",
        "https://session.test/auctions",
        source="seed",
        search_url_template="https://session.test/search?q={q}",
        search_expand_sessions=True,
    )
    site_row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    assert site_row["search_expand_sessions"] == 1

    search_url = f"https://session.test/search?q={quote('zzzsessiontest')}"
    session_url = "https://session.test/auctions/session-1"

    search_html = '<html><body><a href="/auctions/session-1">Some Online Auction - 2 lots</a></body></html>'
    session_html = """
    <html><body>
    <a href="/lots/AAA-lot">Flot zzzsessiontest kamera til salg</a>
    <a href="/lots/BBB-lot">Gammel radio uden antenne</a>
    </body></html>
    """

    def fake_get(url):
        if url == search_url:
            return SimpleNamespace(text=search_html)
        if url == session_url:
            return SimpleNamespace(text=session_html)
        return SimpleNamespace(text="<html><body></body></html>")

    crawler.get = fake_get
    processed = []
    crawler._process_item_page = lambda site_id, url, label: processed.append((url, label))

    crawler.crawl_site_search(site_row)

    urls = [u for u, _ in processed]
    assert any("AAA-lot" in u for u in urls), f"matching lot inside session must be processed, got {processed}"
    assert not any("BBB-lot" in u for u in urls), "non-matching lot must not be processed"
    assert len(processed) == 1

    db.delete_keyword_category("Zzz-Session-Test")


def test_search_result_href_contains_filters_out_sidebar_boilerplate():
    """Regression coverage for a site that renders a
    "featured items" sidebar on every page, including a
    genuinely zero-result search. search_result_href_contains
    must reject those regardless of whether their anchor text happens to match
    a keyword, since they appear on every search regardless of term."""
    from urllib.parse import quote

    from app import db, crawler

    db.delete_keyword_category("Zzz-Href-Test")
    db.add_keyword_category("Zzz-Href-Test", ["zzzhreftest"])

    site_id = db.upsert_site(
        "Href Filter Fake Site",
        "https://hreftest.test",
        "https://hreftest.test/",
        source="seed",
        search_url_template="https://hreftest.test/search?s={q}",
        search_result_href_contains="/real/",
    )
    site_row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    assert site_row["search_result_href_contains"] == "/real/"

    search_url = f"https://hreftest.test/search?s={quote('zzzhreftest')}"
    search_html = """
    <html><body>
    <a href="/sidebar/?id=1">Fast fremhaevet zzzhreftest vare i sidebar</a>
    <a href="/real/zzzhreftest-ægte-fund">Ægte zzzhreftest soegeresultat her</a>
    </body></html>
    """

    def fake_get(url):
        if url == search_url:
            return SimpleNamespace(text=search_html)
        return SimpleNamespace(text="<html><body></body></html>")

    crawler.get = fake_get
    processed = []
    crawler._process_item_page = lambda site_id, url, label: processed.append((url, label))

    crawler.crawl_site_search(site_row)

    urls = [u for u, _ in processed]
    assert any("real" in u for u in urls), f"real result must be processed, got {processed}"
    assert not any("sidebar" in u for u in urls), "sidebar boilerplate must be filtered out even though its anchor text matches"
    assert len(processed) == 1

    db.delete_keyword_category("Zzz-Href-Test")


CATALOG = {
    "link_pattern": r"/catalog/\d+$",
    "item_selector": "div.product",
    "text_selector": ".description .text",
    "link_selector": "a[href*='/product/']",
}


def test_catalog_crawl_finds_matching_products():
    """For a site whose front page links to catalogues, not items:
    crawl_catalogs follows the /catalog/{id} links, matches keywords against
    each product card's own text, and hands the /product/{id} address to the
    normal per-item pipeline."""
    from app import db, crawler

    db.delete_keyword_category("Zzz-Catalog-Test")
    db.add_keyword_category("Zzz-Catalog-Test", ["zzzcatalogtest"])

    site_id = db.upsert_site(
        "Catalog Fake Site", "https://catalog.test", "https://catalog.test/", source="seed"
    )
    site_row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()

    homepage_html = '<html><body><a href="/catalog/999">Some Auction</a></body></html>'
    catalog_html = """
    <html><body>
    <div class="product vehicle">
      <div class="description"><div class="text">
        <h3>Flot zzzcatalogtest traktor til salg</h3>
        <div>God stand, lidt brugt</div>
      </div></div>
      <a href="/product/111?redirect=x">Byd nu</a>
    </div>
    <div class="product">
      <div class="description"><div class="text">
        <h3>Gammel radio uden antenne</h3>
      </div></div>
      <a href="/product/222?redirect=x">Byd nu</a>
    </div>
    </body></html>
    """

    def fake_get(url):
        if url == "https://catalog.test/":
            return SimpleNamespace(text=homepage_html)
        if url == "https://catalog.test/catalog/999":
            return SimpleNamespace(text=catalog_html)
        return SimpleNamespace(text="<html><body></body></html>")

    crawler.get = fake_get
    processed = []
    crawler._process_item_page = lambda site_id, url, label: processed.append((url, label))

    crawler.crawl_catalogs(site_row, CATALOG)

    urls = [u for u, _ in processed]
    assert any("/product/111" in u for u in urls), f"matching product must be processed, got {processed}"
    assert not any("/product/222" in u for u in urls), "non-matching product must not be processed"
    assert len(processed) == 1

    db.delete_keyword_category("Zzz-Catalog-Test")


def test_catalog_crawl_matches_items_without_h3_title():
    """Regression: on the site this was written for, only vehicles had an <h3>
    title. Everything else was flat text. Requiring an <h3> silently skipped
    almost every other item, so the log said "0 matched" in every cycle - not
    because there was no real keyword overlap."""
    from app import db, crawler

    db.delete_keyword_category("Zzz-Catalog-NoH3-Test")
    db.add_keyword_category("Zzz-Catalog-NoH3-Test", ["zzzcatalogh3test"])

    site_id = db.upsert_site(
        "Catalog NoH3 Fake Site", "https://catalogh3.test", "https://catalogh3.test/", source="seed"
    )
    site_row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()

    homepage_html = '<html><body><a href="/catalog/500">Some Auction</a></body></html>'
    # No <h3> at all, just flat text.
    catalog_html = """
    <html><body>
    <div class="product">
      <div class="description"><div class="text">
        Havebord, zzzcatalogh3test model. Uden stole.
      </div></div>
      <a href="/product/333?redirect=x">Byd nu</a>
    </div>
    <div class="product">
      <div class="description"><div class="text">
        Gammel radio uden antenne, ingen relation til noeglen.
      </div></div>
      <a href="/product/444?redirect=x">Byd nu</a>
    </div>
    </body></html>
    """

    def fake_get(url):
        if url == "https://catalogh3.test/":
            return SimpleNamespace(text=homepage_html)
        if url == "https://catalogh3.test/catalog/500":
            return SimpleNamespace(text=catalog_html)
        return SimpleNamespace(text="<html><body></body></html>")

    crawler.get = fake_get
    processed = []
    crawler._process_item_page = lambda site_id, url, label: processed.append((url, label))

    crawler.crawl_catalogs(site_row, CATALOG)

    urls = [u for u, _ in processed]
    assert any("/product/333" in u for u in urls), f"h3-less matching product must be processed, got {processed}"
    assert not any("/product/444" in u for u in urls), "non-matching product must not be processed"
    assert len(processed) == 1

    db.delete_keyword_category("Zzz-Catalog-NoH3-Test")


def test_normalize_for_hash_strips_live_countdowns():
    """Regression: found in production - a site showed a countdown in seconds on
    every page (including tracked items' own pages), so the content hash
    changed on every fetch. _normalize_for_hash must strip these before hashing, while
    leaving real content (titles, prices, descriptions) untouched."""
    from app.crawler import _normalize_for_hash

    before = "1.250 kr 6 t 16 m 43 s Opdigtet havebord i eg"
    after = "1.250 kr 6 t 16 m 40 s Opdigtet havebord i eg"
    assert _normalize_for_hash(before) == _normalize_for_hash(after), (
        "a ticking countdown must not change the normalized hash input"
    )

    day_style_before = "Vurdering 3.000 kr. Bud 1.100 kr 7 d 6 t 48 m"
    day_style_after = "Vurdering 3.000 kr. Bud 1.100 kr 7 d 6 t 47 m"
    assert _normalize_for_hash(day_style_before) == _normalize_for_hash(day_style_after)

    for one, other in (("Slutter om 01:23:45", "Slutter om 01:23:44"),
                       ("Tid tilbage: 2 dage 3 timer", "Tid tilbage: 2 dage 2 timer"),
                       ("2 dage, 3 timer og 5 minutter", "2 dage, 3 timer og 4 minutter"),
                       ("Slutter om 45 minutter", "Slutter om 15 minutter"),
                       ("Tid tilbage: 59 sekunder", "Tid tilbage: 58 sekunder"),
                       ("Resterende tid 01:23:45", "Resterende tid 01:23:44"),
                       ("Tid tilbage: 2 dage,3 timer", "Tid tilbage: 2 dage,2 timer")):
        assert _normalize_for_hash(one) == _normalize_for_hash(other), (one, other)
    for one, other in (("Slutter 01-09-2099 18:00:00", "Slutter 01-09-2099 18:05:00"),
                       ("Slutter kl. 18:00:00", "Slutter kl. 18:05:00"),
                       ("Slutter kl.18:00:00", "Slutter kl.18:05:00"),
                       ("Slutter 2099-07-06 18:00:00", "Slutter 2099-07-06 19:00:00"),
                       ("Slutter 6. juli 18:00:00", "Slutter 6. juli 19:00:00"),
                       ("Garanti 12 timer", "Garanti 24 timer")):
        assert _normalize_for_hash(one) != _normalize_for_hash(other), f"a real change was hidden: {one}"

    # Real content must survive normalization unchanged when nothing volatile is present.
    real_content = "Flot Playstation 5 konsol sælges. Højeste bud 2.500 DKK."
    assert _normalize_for_hash(real_content) == real_content


ROTATING_SITE = {"remove_selectors": ["#FeaturedPanel"], "remove_sections": ["Nyeste auktioner"]}


def test_rotating_blocks_stripped_before_hashing():
    """Regression: the countdown-only fix (_normalize_for_hash) was NOT enough
    for one site - its "featured" and "newest" blocks rotate which items are
    shown between requests, so the real cost stayed flat across two full
    cycles after that fix. _extract_page_text must strip both blocks for that
    host, but leave other hosts and the item's own content untouched."""
    from app import crawler
    from app.crawler import _extract_page_text

    crawler.SITE_OPTIONS["rotating.test"] = ROTATING_SITE

    html = """
    <html><body>
    <div id="FeaturedPanel">
      <h2>Fremhaevede auktioner</h2>
      <div>Roterende reklamevare A 100 kr</div>
    </div>
    <h1>Opdigtet havebord i eg</h1>
    <p>Den rigtige beskrivelse af varen. Hoejeste bud: 250 kr</p>
    <div class="">
      <h2>Nyeste auktioner</h2>
      <div>Roterende reklamevare B 200 kr</div>
    </div>
    </body></html>
    """

    site_text = _extract_page_text(html, "https://rotating.test/lot/1")
    assert "Roterende reklamevare A" not in site_text, "Fremhaevede auktioner block must be stripped"
    assert "Roterende reklamevare B" not in site_text, "Nyeste auktioner block must be stripped"
    assert "Opdigtet havebord i eg" in site_text
    assert "Hoejeste bud: 250 kr" in site_text

    other_host_text = _extract_page_text(html, "https://www.example.test/item/1")
    assert "Roterende reklamevare A" in other_host_text, "stripping must only apply to the configured host"


def test_unchanged_page_is_not_paid_for_again():
    """The cost bug end to end: the same item is visited three times while the
    "newest" block changes. Without the site's remove_* settings every visit is
    a model call; with them only the first is. A real change (a new bid) must
    still be read."""
    from app import db, crawler, llm

    calls, state = [], {"visit": 0, "bid": 250}

    def fake_get(url):
        state["visit"] += 1
        return SimpleNamespace(text=f"""<html><body><h1>Opdigtet havebord i eg</h1><p>Bud: {state['bid']} kr</p>
            <p>3 t 12 m {59 - state['visit']} s</p>
            <div><h2>Nyeste auktioner</h2>Reklamevare nummer {state['visit']}</div></body></html>""")

    def fake_extract(text):
        calls.append(1)
        return {"title": "Opdigtet havebord i eg", "current_bid": state["bid"], "currency": "DKK"}

    originals = crawler.get, llm.extract_listing_fields, llm.estimate_value
    crawler.get, llm.extract_listing_fields, llm.estimate_value = fake_get, fake_extract, lambda *a, **kw: None
    try:
        for host, options, expected in (("plain.test", {}, 3), ("stripped.test", ROTATING_SITE, 1)):
            crawler.SITE_OPTIONS[host] = options
            site_id = db.upsert_site(host, f"https://{host}", f"https://{host}/", source="seed")
            calls.clear()
            for _ in range(3):
                crawler._process_item_page(site_id, f"https://{host}/lot/1", "Test")
            assert len(calls) == expected, f"{host}: {len(calls)} model calls, expected {expected}"

        state["bid"] = 300
        crawler._process_item_page(site_id, "https://stripped.test/lot/1", "Test")
        assert len(calls) == 2 and db.get_item_by_url("https://stripped.test/lot/1")["current_bid"] == 300
    finally:
        crawler.get, llm.extract_listing_fields, llm.estimate_value = originals


def test_only_text_the_model_gets_can_cost_a_call():
    """The model gets the start of the page. A change further down gave the same
    prompt, but a new hash - and a new call on every visit."""
    from app import db, crawler, llm

    sent, page = [], {"top": "Bud: 250 kr", "clock": "1 t 10 m 10 s", "bottom": "Reklame 0"}
    filler = "Opdigtet beskrivelse. " * 600  # about 13,000 characters

    crawler.get = lambda url: SimpleNamespace(
        text=f"<html><body><p>{page['top']}</p><p>{page['clock']}</p><p>{filler}</p><p>{page['bottom']}</p></body></html>"
    )
    llm.extract_listing_fields = lambda text: sent.append(text) or {"title": "Lang side", "currency": "DKK"}
    llm.estimate_value = lambda *a, **kw: None
    site_id = db.upsert_site("Long page", "https://long.test", "https://long.test/", source="seed")

    def visit(**changes):
        page.update(changes)
        crawler._process_item_page(site_id, "https://long.test/lot/1", "Test")
        return len(sent)

    assert visit() == 1
    assert "Bud: 250 kr" in sent[0] and "1 t 10 m 10 s" in sent[0] and "Reklame" not in sent[0]
    assert visit(bottom="Reklame 1") == 1, "a change the model never sees must be free"
    assert visit(clock="9 m 9 s") == 1, "a shorter countdown must not move the cut"
    assert visit(top="Bud: 300 kr") == 2, "a change the model does see must be read"


def test_extract_once_skips_reextraction_for_known_items():
    """The emergency brake: with extract_once on, an item that already has a
    title must not be extracted again, whatever its content hash says. It stops
    the cost on a site where not every rotating block has been found yet."""
    from app import db, crawler, llm

    crawler.SITE_OPTIONS["once.test"] = {"extract_once": True}
    site_id = db.upsert_site("Extract once test", "https://once.test", "https://once.test/", source="seed")
    url = "https://once.test/lot/known"
    item_id = db.insert_item(site_id, url, "Test")
    db.update_item_fields(item_id, {"title": "Allerede kendt vare", "current_bid": 100.0, "currency": "DKK"})

    crawler.get = lambda u: SimpleNamespace(text="<html><body>Allerede kendt vare, opdateret tekst</body></html>")
    calls = {"n": 0}

    def fake_extract(text):
        calls["n"] += 1
        return {
            "title": "Allerede kendt vare", "current_bid": 999.0, "currency": "DKK",
            "description": None, "image_url": None, "quantity": 1, "category": None,
            "location": None, "closing_at": None, "reserve_met": None,
        }

    llm.extract_listing_fields = fake_extract
    llm.estimate_value = lambda *a, **kw: None

    crawler._process_item_page(site_id, url, "Test")

    assert calls["n"] == 0, "a known item must not be extracted again with extract_once"
    row = db.get_item_by_url(url)
    assert row["current_bid"] == 100.0, "bid must stay at the original value, not be overwritten"


def test_search_expand_sessions_respects_href_filter():
    """Regression: found in production - a search results page also contained
    "Show all" links to login pages, not a session at all. The search_expand_sessions branch of
    crawl_site_search skips keyword-matching on purpose (see the other test),
    but must still respect search_result_href_contains so non-session nav
    links don't get "expanded" as sessions every single cycle for nothing."""
    from urllib.parse import quote

    from app import db, crawler

    db.delete_keyword_category("Zzz-Session-Filter-Test")
    db.add_keyword_category("Zzz-Session-Filter-Test", ["zzzsessionfiltertest"])

    site_id = db.upsert_site(
        "Session Filter Fake Site",
        "https://sessionfilter.test",
        "https://sessionfilter.test/auctions",
        source="seed",
        search_url_template="https://sessionfilter.test/search?q={q}",
        search_expand_sessions=True,
        search_result_href_contains="/auctions/",
    )
    site_row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()

    search_url = f"https://sessionfilter.test/search?q={quote('zzzsessionfiltertest')}"
    session_url = "https://sessionfilter.test/auctions/real-session-1"

    search_html = """
    <html><body>
    <a href="/auctions/real-session-1">Some Online Auction - 2 lots</a>
    <a href="/account/active_bid_lots">Show all &rarr;</a>
    <a href="/bookmarks">Show all &rarr;</a>
    </body></html>
    """
    session_html = '<html><body><a href="/lots/AAA">Flot zzzsessionfiltertest kamera til salg</a></body></html>'

    fetched_urls = []

    def fake_get(url):
        fetched_urls.append(url)
        if url == search_url:
            return SimpleNamespace(text=search_html)
        if url == session_url:
            return SimpleNamespace(text=session_html)
        return SimpleNamespace(text="<html><body></body></html>")

    crawler.get = fake_get
    processed = []
    crawler._process_item_page = lambda site_id, url, label: processed.append((url, label))

    crawler.crawl_site_search(site_row)

    assert not any("account" in u or "bookmarks" in u for u in fetched_urls), (
        f"non-session nav links must never be fetched, got {fetched_urls}"
    )
    urls = [u for u, _ in processed]
    assert any("AAA" in u for u in urls), f"real session's lot must still be processed, got {processed}"

    db.delete_keyword_category("Zzz-Session-Filter-Test")


def test_links_after_heading_stops_at_next_heading():
    """Regression: one site's search page listed active and closed auctions
    (archive back to 2008) on the SAME page with no structural difference other
    than which heading they follow - 94% of matched items turned out to already
    be closed. _links_after_heading
    must only return links between the named heading and the next same-level
    one."""
    from app.crawler import _links_after_heading

    html = """
    <html><body>
    <h2>Aktive auktioner</h2>
    <a href="/auktion/s/aktiv-vare-1">Aktiv vare 1</a>
    <a href="/auktion/s/aktiv-vare-2">Aktiv vare 2</a>
    <h2>Afsluttede auktioner</h2>
    <a href="/auktion/s/lukket-vare-1">Lukket vare 1</a>
    </body></html>
    """
    links = _links_after_heading(html, "https://example.test", "Aktive auktioner", limit=60)
    hrefs = [h for h, _ in links]
    assert hrefs == ["https://example.test/auktion/s/aktiv-vare-1", "https://example.test/auktion/s/aktiv-vare-2"]


def test_words_in_the_menu_do_not_decide_the_category():
    from types import SimpleNamespace
    from app import crawler, db, llm

    db.add_keyword_category("AA menu", ["menuord"])
    db.add_keyword_category("Lot category", ["sneakerparti"])
    crawler.get = lambda url: SimpleNamespace(text="""<nav>Menuord</nav><h1>Opdigtet sneakerparti</h1>
        <meta property="og:image" content="/billeder/1.jpg">""")
    llm.extract_listing_fields = lambda text: {"title": "Opdigtet sneakerparti", "current_bid": 100}
    llm.estimate_value = lambda *a: None
    site_id = db.upsert_site("Menu test", "https://menu.test", "https://menu.test/", source="seed")
    try:
        assert crawler.find_matching_label("Menuord") == "AA menu"
        crawler._process_item_page(site_id, "https://menu.test/1", crawler.find_matching_label("Opdigtet sneakerparti"))
    finally:
        db.delete_keyword_category("AA menu")
        db.delete_keyword_category("Lot category")
    row = db.get_item_by_url("https://menu.test/1")
    assert row["keyword_label"] == "Lot category", row["keyword_label"]
    # The model only gets the text of the page, so the address of the picture comes from the HTML.
    assert row["image_url"] == "https://menu.test/billeder/1.jpg", row["image_url"]


def test_a_new_picture_is_noticed_without_paying_for_the_text_again():
    from types import SimpleNamespace
    from app import crawler, db, llm

    calls = []
    llm.extract_listing_fields = lambda text: calls.append(1) or {"title": "Opdigtet lampe", "current_bid": 100}
    llm.estimate_value = lambda *a: None
    site_id = db.upsert_site("Picture test", "https://foto.test", "https://foto.test/", source="seed")
    # The first address cannot be parsed. That must not lose the text that was paid for.
    for address, stored in (("https://[broken/1.jpg", None), ("/1.jpg", "https://foto.test/1.jpg"),
                            ("/2.jpg", "https://foto.test/2.jpg")):
        crawler.get = lambda url: SimpleNamespace(text=f'<meta property="og:image" content="{address}"><h1>Lampe</h1>')
        crawler._process_item_page(site_id, "https://foto.test/lot", "Test")
        assert db.get_item_by_url("https://foto.test/lot")["image_url"] == stored
    assert len(calls) == 1, f"the same text was paid for {len(calls)} times"


def test_a_lot_has_one_address_wherever_it_is_found():
    """Found on the front page and under a heading in the search results, the same
    lot must get the same address, or it is read, valued and announced twice."""
    from app import crawler, fetch

    html = """<h2>Aktive auktioner</h2>
    <a href="/lot/42?utm_source=front&id=7#foto">Opdigtet 3D-printer</a>"""
    front = [url for url, _ in fetch.same_domain_links(html, "https://example.test")]
    search = [url for url, _ in crawler._links_after_heading(html, "https://example.test", "Aktive auktioner", 60)]
    assert front == search == ["https://example.test/lot/42?id=7"], (front, search)
    assert fetch.clean_url("https://example.test/lot?id=7&variant=") == "https://example.test/lot?id=7&variant="


def test_search_active_section_heading_excludes_closed_auctions():
    """Integration-level version of the above through crawl_site_search:
    only the item under "Aktive auktioner" must reach _process_item_page."""
    from urllib.parse import quote

    from app import db, crawler

    db.delete_keyword_category("Zzz-Active-Section-Test")
    db.add_keyword_category("Zzz-Active-Section-Test", ["zzzactivetest"])

    site_id = db.upsert_site(
        "Active Section Fake Site",
        "https://activesection.test",
        "https://activesection.test/",
        source="seed",
        search_url_template="https://activesection.test/search?s={q}",
        search_active_section_heading="Aktive auktioner",
    )
    site_row = db.get_conn().execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
    assert site_row["search_active_section_heading"] == "Aktive auktioner"

    search_url = f"https://activesection.test/search?s={quote('zzzactivetest')}"
    search_html = """
    <html><body>
    <h2>Aktive auktioner</h2>
    <a href="/auktion/s/zzzactivetest-live">Live zzzactivetest vare</a>
    <h2>Afsluttede auktioner</h2>
    <a href="/auktion/s/zzzactivetest-dead">Doed zzzactivetest vare fra 2008</a>
    </body></html>
    """

    def fake_get(url):
        if url == search_url:
            return SimpleNamespace(text=search_html)
        return SimpleNamespace(text="<html><body></body></html>")

    crawler.get = fake_get
    processed = []
    crawler._process_item_page = lambda site_id, url, label: processed.append((url, label))

    crawler.crawl_site_search(site_row)

    urls = [u for u, _ in processed]
    assert any("zzzactivetest-live" in u for u in urls), f"active-section item must be processed, got {processed}"
    assert not any("zzzactivetest-dead" in u for u in urls), "closed-section item must be excluded"
    assert len(processed) == 1

    db.delete_keyword_category("Zzz-Active-Section-Test")


def _api_item(id_, title, **kw):
    return {"id": id_, "title": title, "url": f"https://api.test/lot/{id_}", "currency": "SEK",
            "description": "<p>Fin stand</p>", "condition": None, "location": "Testköping", "reserve_met": True,
            "ends_at": 1798815840, "images": [{"w640": "https://img/x.jpg"}], "bids": [{"amount": 300}, {"amount": 350}], **kw}


def test_json_api_never_uses_the_llm():
    from app import db, crawler, llm

    db.init_db()
    db.delete_keyword_category("Zzz-Api")
    db.add_keyword_category("Zzz-Api", ["zzzkamera", "ram"])
    crawler.SITE_OPTIONS["api.test"] = {"json_api": {"url": "https://api.test/items.json?per_page=200&page={page}&q={q}", "ignore_terms": ["ram"]}}
    site_id = db.upsert_site("API test site", "https://api.test", "https://api.test/")
    pages = {
        1: [_api_item(1, "ZZZKAMERA, Nikon"), _api_item(2, "ZZZKAMERAVÄSKA, läder"), _api_item(3, "Spegel med ram")],
        2: [_api_item(4, "Gammal zzzkamera", bids=[], images=[], ends_at=None)],
    }
    urls = []

    def fake_get(url):
        urls.append(url)
        page = int(url.split("&page=")[1].split("&")[0])
        items = pages[page] if "q=zzzkamera" in url else []
        return SimpleNamespace(json=lambda: {"items": items, "pagination": {"total_pages": 2 if items else 0}})

    def _boom(*a, **k):
        raise AssertionError("the LLM must not be used for a site with a JSON API")

    original_get, original_extract, original_sites, original_sleep = crawler.get, llm.extract_listing_fields, db.list_due_sites, crawler.time.sleep
    row = [s for s in db.list_sites() if s["id"] == site_id]
    crawler.get, llm.extract_listing_fields, db.list_due_sites, crawler.time.sleep = fake_get, _boom, lambda: row, lambda s: None
    try:
        crawler.crawl_all_verified_sites()
        crawler.crawl_all_verified_sites()  # second run updates, never duplicates
        items = [dict(i) for i in db.list_active_items() if i["site_id"] == site_id]
        assert {i["title"] for i in items} == {"ZZZKAMERA, Nikon", "Gammal zzzkamera"} and len(items) == 2, items
        first = next(i for i in items if "Nikon" in i["title"])
        assert first["current_bid"] == 350 and first["currency"] == "SEK" and first["description"] == "Fin stand"
        assert first["closing_at"] == "2027-01-01T16:04:00", first["closing_at"]  # Danish time
        assert next(i for i in items if "Gammal" in i["title"])["current_bid"] is None
        assert not any(u.endswith("q=ram") for u in urls), "ignore_terms must not be searched for"

        crawler.get = lambda url: None
        crawler.crawl_all_verified_sites()
        assert next(s for s in db.list_sites() if s["id"] == site_id)["last_error"] == "API unavailable"
    finally:
        crawler.get, llm.extract_listing_fields, db.list_due_sites, crawler.time.sleep = original_get, original_extract, original_sites, original_sleep
        db.delete_keyword_category("Zzz-Api")


if __name__ == "__main__":
    r = Runner()
    r.step("JSON API never uses the LLM", test_json_api_never_uses_the_llm)
    r.step("word-boundary matching (incl. sko/disko)", test_word_boundary_matching)
    r.step("query-string deduplication", test_query_string_deduplication)
    r.step("relative links start from the page they are on", test_relative_links_start_from_the_page_they_are_on)
    r.step("picture link does not hide the title link", test_picture_link_does_not_hide_the_title_link)
    r.step("lots told apart by ref are not merged", test_lots_told_apart_by_ref_are_not_merged)
    r.step("unknown query param is not stripped", test_unknown_query_param_is_not_stripped)
    r.step("keyword add/delete", test_keyword_crud)
    r.step("keyword category dedup is case-insensitive", test_keyword_category_dedup_is_case_insensitive)
    r.step("matching cache invalidated on keyword change", test_matching_cache_invalidated_on_keyword_change)
    r.step(
        "crawl cycle picks up keywords added by another process",
        test_crawl_cycle_picks_up_keywords_added_by_another_process,
    )
    r.step("homepage crawl rejects site-wide false positives", test_homepage_crawl_rejects_sitewide_false_positives)
    r.step("search_expand_sessions crawls lots inside session page", test_search_expand_sessions_crawls_lots_inside_session_page)
    r.step("search_expand_sessions respects href filter", test_search_expand_sessions_respects_href_filter)
    r.step("search_result_href_contains filters out sidebar boilerplate", test_search_result_href_contains_filters_out_sidebar_boilerplate)
    r.step("catalog crawl finds matching products", test_catalog_crawl_finds_matching_products)
    r.step("catalog crawl matches items without h3 title", test_catalog_crawl_matches_items_without_h3_title)
    r.step("normalize_for_hash strips live countdowns", test_normalize_for_hash_strips_live_countdowns)
    r.step("rotating blocks stripped before hashing", test_rotating_blocks_stripped_before_hashing)
    r.step("unchanged page is not paid for again", test_unchanged_page_is_not_paid_for_again)
    r.step("only text the model gets can cost a call", test_only_text_the_model_gets_can_cost_a_call)
    r.step("extract_once skips re-extraction for known items", test_extract_once_skips_reextraction_for_known_items)
    r.step("links_after_heading stops at next heading", test_links_after_heading_stops_at_next_heading)
    r.step("a lot has one address wherever it is found", test_a_lot_has_one_address_wherever_it_is_found)
    r.step("a new picture is noticed for free", test_a_new_picture_is_noticed_without_paying_for_the_text_again)
    r.step("words in the menu do not decide the category", test_words_in_the_menu_do_not_decide_the_category)
    r.step("search_active_section_heading excludes closed auctions", test_search_active_section_heading_excludes_closed_auctions)
    r.finish()
