"""
Alerts: a mail that was not sent must not be marked as sent, a closed auction is
not "closing soon", a time without a zone is Danish time, and a failed (paid)
valuation is not repeated in every cycle.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from _helpers import bootstrap, Runner

bootstrap("auktions_scanner_test_notifications.db")


def _item(closing_at=None, n=[0]):
    from app import db
    db.init_db()
    n[0] += 1
    site = db.upsert_site("Alarm test", "https://alarm.test", "https://alarm.test/", source="seed")
    url = f"https://alarm.test/{n[0]}"
    item_id = db.insert_item(site, url, "Test")
    db.update_item_fields(item_id, {"title": "Vare", "current_bid": 100.0, "currency": "DKK", "closing_at": closing_at})
    db.set_valuation(item_id, 1000.0, 1000.0, "high", "r", "s", 8.0)
    return item_id, lambda: db.get_item_with_site_by_url(url)


def test_unsent_alert_is_retried():
    from app import crawler, notifier
    item_id, row = _item()
    crawler._maybe_notify(item_id, row())  # SMTP is blank in tests
    assert row()["notified_deal_at"] is None, "unsent alert was marked as sent"

    class BrokenSMTP:
        def __init__(self, *a, **kw):
            raise OSError("mail server down")

    old = notifier.SMTP_HOST, notifier.ALERT_EMAIL_TO, notifier.smtplib, notifier.send_email
    notifier.SMTP_HOST, notifier.ALERT_EMAIL_TO = "smtp.test", "x@example.test"
    notifier.smtplib = SimpleNamespace(SMTP=BrokenSMTP)
    try:
        crawler._maybe_notify(item_id, row())
        assert row()["notified_deal_at"] is None, "failed send was marked as sent"
        sent = []
        notifier.send_email = lambda s, b: sent.append(s) or True
        crawler._maybe_notify(item_id, row())
        crawler._maybe_notify(item_id, row())
        assert row()["notified_deal_at"] is not None and len(sent) == 1, sent
    finally:
        notifier.SMTP_HOST, notifier.ALERT_EMAIL_TO, notifier.smtplib, notifier.send_email = old


def test_no_alert_after_closing():
    from app import crawler, notifier
    now, sent = datetime.now(timezone.utc), []
    old, notifier.send_email = notifier.send_email, lambda s, b: sent.append(s) or True
    try:
        for delta, expected in ((timedelta(hours=-1), 0), (timedelta(hours=1), 1), (timedelta(hours=5), 0)):
            sent.clear()
            item_id, row = _item((now + delta).isoformat())
            crawler._maybe_notify(item_id, row())
            assert sum("Closing soon" in s for s in sent) == expected, (delta, sent)
            assert sum("Good deal" in s for s in sent) == (delta > timedelta(0)), (delta, sent)
    finally:
        notifier.send_email = old


def test_naive_times_are_danish():
    from app.crawler import _parse_closing_at as p
    assert p("2026-07-01T20:00:00").astimezone(timezone.utc).hour == 18
    assert p("2026-12-01T20:00:00").astimezone(timezone.utc).hour == 19
    assert p("6. juli 2026 kl. 18:56").astimezone(timezone.utc) == datetime(2026, 7, 6, 16, 56, tzinfo=timezone.utc)
    assert p("2026-07-01T20:00:00Z").astimezone(timezone.utc).hour == 20


def test_danish_month_names():
    """dateutil only knows English names, and read "6. juli" as a day in June."""
    from app.crawler import _parse_closing_at as p
    names = "januar februar marts april maj juni juli august september oktober november december".split()
    for number, name in enumerate(names, 1):
        for text in (f"6. {name} 2026 kl. 18:56", f"Slutter d. 6. {name.capitalize()} 2026, 18:56", f"6. {name[:3]}. 2026 18:56"):
            found = p(text)
            assert (found.year, found.month, found.day, found.hour, found.minute) == (2026, number, 6, 18, 56), (text, found)


def test_a_date_that_is_not_all_there_is_not_guessed():
    """dateutil fills in today, so "i morgen kl. 10:00" (tomorrow) became today: closed, and never valued."""
    from app.crawler import _parse_closing_at as p
    for text in ("i morgen kl. 10:00", "kl. 10:00", "fredag kl. 10:00", "2099-01-15T12:00:00+25:00"):
        assert p(text) is None, (text, p(text))
    now = datetime.now(timezone.utc)
    names = "januar februar marts april maj juni juli august september oktober november december".split()
    for days in (-30, 30):  # without a year it is the nearest one, also across New Year
        day = now + timedelta(days=days)
        found = p(f"{day.day}. {names[day.month - 1]} kl. 12:00")
        assert (found.year, found.month, found.day) == (day.year, day.month, day.day), found


def test_failed_valuation_is_paused():
    from app import crawler, db, llm
    db.init_db()
    calls = []
    crawler.get = lambda url: SimpleNamespace(text="<html><body>Test vare</body></html>")
    llm.extract_listing_fields = lambda text: {"title": "Test vare", "current_bid": 100, "currency": "DKK"}
    llm.estimate_value = lambda *a: calls.append(1)
    site = db.upsert_site("Pause test", "https://pause.test", "https://pause.test/", source="seed")
    for _ in range(3):
        crawler._process_item_page(site, "https://pause.test/1", "Test")
    assert len(calls) == 1, f"failed valuation was paid for {len(calls)} times"
    crawler._valuation_failed_at = {k: v - crawler.VALUATION_RETRY_SECONDS for k, v in crawler._valuation_failed_at.items()}
    crawler._process_item_page(site, "https://pause.test/1", "Test")
    assert len(calls) == 2, "valuation must be retried after the pause"


def test_valuation_that_raises_is_paused_too():
    """A timeout can come after the call was billed."""
    from app import crawler, db, llm
    db.init_db()
    calls = []

    def _timeout(*a):
        calls.append(1)
        raise TimeoutError("read timed out")

    crawler.get = lambda url: SimpleNamespace(text="<html><body>Test vare</body></html>")
    llm.extract_listing_fields = lambda text: {"title": "Test vare", "current_bid": 100, "currency": "DKK"}
    llm.estimate_value = _timeout
    site = db.upsert_site("Timeout test", "https://timeout.test", "https://timeout.test/", source="seed")
    for _ in range(3):
        crawler._process_item_page(site, "https://timeout.test/1", "Test")
    assert len(calls) == 1, f"a valuation that timed out was started {len(calls)} times"
    assert db.get_item_by_url("https://timeout.test/1")["title"] == "Test vare"


def test_valuation_that_is_not_a_number_is_not_stored():
    """It is a failed valuation: paid for once, then paused."""
    from app import crawler, db, llm
    db.init_db()
    site = db.upsert_site("Number test", "https://number.test", "https://number.test/", source="seed")
    crawler.get = lambda url: SimpleNamespace(text="<html><body>Test vare</body></html>")
    answers = ("unknown", "1200", float("inf"), float("nan"), True, 10**400, [500])
    for number, answer in enumerate(answers):
        for bid in (None, 100):
            url, calls = f"https://number.test/{number}/{bid}", []
            llm.extract_listing_fields = lambda text: {"title": "Test vare", "current_bid": bid, "currency": "DKK"}
            llm.estimate_value = lambda *a: calls.append(1) or {"estimated_total_value_dkk": answer}
            for _ in range(2):
                crawler._process_item_page(site, url, "Test")
            row = db.get_item_by_url(url)
            assert row["estimated_total_value"] is None and row["deal_score"] is None, (answer, dict(row))
            assert len(calls) == 1, f"{answer!r} was paid for {len(calls)} times"

    llm.estimate_value = lambda *a: {"estimated_total_value_dkk": 1200, "estimated_unit_value_dkk": "unknown"}
    crawler._process_item_page(site, "https://number.test/ok", "Test")
    row = db.get_item_by_url("https://number.test/ok")
    assert row["estimated_total_value"] == 1200.0 and row["estimated_unit_value"] is None and row["deal_score"] == 10.0


def test_valuation_with_unexpected_text_fields_is_paid_for_once():
    from app import crawler, db, llm
    db.init_db()
    site = db.upsert_site("Text test", "https://text.test", "https://text.test/", source="seed")
    crawler.get = lambda url: SimpleNamespace(text="<html><body>Test vare</body></html>")
    llm.extract_listing_fields = lambda text: {"title": "Test vare", "current_bid": 100, "currency": "DKK"}
    source = {"url": "https://a.example", "price": 5}
    answers = ({"comparable_sources": [source, "note", None]}, {"comparable_sources": source}, {"comparable_sources": 5},
               {"reasoning": ["a", "b"]}, {"confidence": {"level": "high"}})
    for number, extra in enumerate(answers):
        url, calls = f"https://text.test/{number}", []
        llm.estimate_value = lambda *a: calls.append(1) or {"estimated_total_value_dkk": 1200, **extra}
        for _ in range(3):
            try:
                crawler._process_item_page(site, url, "Test")
            except Exception:
                pass  # the crawl loop also continues; what counts here is the number of calls
        assert len(calls) == 1, f"{extra} was paid for {len(calls)} times"
        assert db.get_item_by_url(url)["estimated_total_value"] == 1200.0, extra


def test_bid_that_is_not_a_number_does_not_keep_the_old_score():
    from app import crawler, db, llm

    page = {"bid": 100}
    crawler.get = lambda url: SimpleNamespace(text=f"<h1>Opdigtet havebord</h1><p>Bud {page['bid']}</p>")
    llm.extract_listing_fields = lambda text: {"title": "Opdigtet havebord", "current_bid": page["bid"], "currency": "DKK",
                                               "quantity": "to", "location": ["Byen", "Havnen"], "reserve_met": "ja"}
    llm.estimate_value = lambda *a, **kw: {"estimated_total_value_dkk": 1000}
    site = db.upsert_site("Bud test", "https://bid.test", "https://bid.test/", source="seed")
    url = "https://bid.test/lot/1"

    crawler._process_item_page(site, url, "Test")
    row = db.get_item_by_url(url)
    assert (row["current_bid"], row["quantity"], row["location"], row["reserve_met"]) == (100, 1, "Byen, Havnen", None)
    assert abs(row["deal_score"] - 1000 / 120) < 1e-9  # 100 kr. + 20 % buyer's premium

    page["bid"] = "unknown"
    crawler._process_item_page(site, url, "Test")
    row = db.get_item_by_url(url)
    assert (row["current_bid"], row["deal_score"]) == (None, None)


def test_item_counts_as_seen_when_its_page_could_not_be_read():
    """Seven days without being seen closes an item. The page was there, only the model was not."""
    import contextlib

    from app import crawler, db, llm

    item_id, row = _item()
    with contextlib.closing(db.get_conn()) as conn:
        conn.execute("UPDATE items SET last_seen_at = '2020-01-01 00:00:00' WHERE id = ?", (item_id,))
        conn.commit()
    llm.extract_listing_fields = lambda text: None
    crawler.get = lambda url: None
    crawler._process_item_page(row()["site_id"], row()["url"], "Test")
    assert row()["last_seen_at"].startswith("2020"), "a page that could not be fetched was not seen"
    crawler.get = lambda url: SimpleNamespace(text="<h1>Vare</h1>")
    crawler._process_item_page(row()["site_id"], row()["url"], "Test")
    assert not row()["last_seen_at"].startswith("2020")


def test_a_page_that_cannot_be_read_gives_no_alert():
    """The stored bid and closing time are from an earlier visit. The item can be sold by now."""
    from app import crawler, db, llm, notifier

    alerts = []
    notifier.deal_alert = lambda item: alerts.append(item["current_bid"])  # returns None: not sent, so it is tried again
    good = {"title": "Opdigtet cykel", "current_bid": 100, "currency": "DKK", "closing_at": "2099-01-01T12:00:00"}
    llm.estimate_value = lambda *a: {"estimated_total_value_dkk": 5000}
    site = db.upsert_site("Ulaeselig test", "https://ulaeselig.test", "https://ulaeselig.test/", source="seed")

    def visit(text, fields):
        crawler.get = lambda url: SimpleNamespace(text=f"<h1>{text}</h1>")
        llm.extract_listing_fields = lambda text: fields
        crawler._process_item_page(site, "https://ulaeselig.test/1", "Test")

    visit("Opdigtet cykel", good)
    assert alerts == [100]
    for _ in range(2):  # the second visit finds the text among those that gave no title
        visit("Siden findes ikke", {"title": None})
    visit("Siden er tom", dict(good, title="  ", current_bid=1))
    assert alerts == [100], alerts
    assert db.get_item_by_url("https://ulaeselig.test/1")["title"] == "Opdigtet cykel"
    visit("Opdigtet cykel igen", dict(good, current_bid=150))
    assert alerts == [100, 150]


def test_a_closed_item_is_not_valued():
    from app import crawler, db, llm

    calls = []
    llm.estimate_value = lambda *a: calls.append(1)
    site = db.upsert_site("Lukket test", "https://lukket.test", "https://lukket.test/", source="seed")
    for number, closing_at in enumerate(["2020-01-01T12:00:00", "2099-01-01T12:00:00", None, "snart"]):
        crawler.get = lambda url: SimpleNamespace(text=f"<h1>Opdigtet stol {number}</h1>")
        llm.extract_listing_fields = lambda text: {"title": "Opdigtet stol", "current_bid": 100, "closing_at": closing_at}
        crawler._process_item_page(site, f"https://lukket.test/{number}", "Test")
    assert len(calls) == 3, f"{len(calls)} valuations, expected all but the closed one"


def test_answer_that_is_not_json_is_paid_for_once():
    from app import crawler, db, llm

    calls = []
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: calls.append(1)))
    llm._require_client = lambda: client
    llm._record_usage = lambda *a: None
    llm._final_text = lambda response: "Beklager, det kan jeg ikke."
    crawler.get = lambda url: SimpleNamespace(text="<h1>Opdigtet havebord</h1>")
    site = db.upsert_site("Svar test", "https://svar.test", "https://svar.test/", source="seed")
    provider, llm.LLM_PROVIDER = llm.LLM_PROVIDER, "anthropic_api"
    try:
        for _ in range(3):
            crawler._process_item_page(site, "https://svar.test/lot/1", "Test")
    finally:
        llm.LLM_PROVIDER = provider
    assert len(calls) == 1, f"{len(calls)} paid calls for the same text"


def test_changed_premium_reaches_items_whose_page_is_the_same():
    from app import crawler, db

    item_id, row = _item()  # bid 100, value 1000, stored score 8.0
    seen = row()["last_seen_at"]
    before = crawler.BUYER_PREMIUM_PERCENT
    crawler.BUYER_PREMIUM_PERCENT = 60
    try:
        crawler.refresh_deal_scores()
    finally:
        crawler.BUYER_PREMIUM_PERCENT = before
    assert row()["deal_score"] == 1000 / 160
    assert row()["last_seen_at"] == seen


def test_titleless_page_is_extracted_once_per_content():
    from app import crawler, db, llm
    db.init_db()
    calls, page = [], {"text": "Test vare"}
    crawler.get = lambda url: SimpleNamespace(text=f"<html><body>{page['text']}</body></html>")
    llm.extract_listing_fields = lambda text: calls.append(1) or {"title": None}
    site = db.upsert_site("Titelloes", "https://tl.test", "https://tl.test/", source="seed")
    for _ in range(3):
        crawler._process_item_page(site, "https://tl.test/1", "Test")
    assert len(calls) == 1, f"unchanged titleless page was paid for {len(calls)} times"
    page["text"] = "Test vare med nyt indhold"
    crawler._process_item_page(site, "https://tl.test/1", "Test")
    assert len(calls) == 2, "a changed page must be extracted again"


if __name__ == "__main__":
    r = Runner()
    r.step("unsent alert is retried", test_unsent_alert_is_retried)
    r.step("no alert after closing, closing soon only near it", test_no_alert_after_closing)
    r.step("naive times are Danish", test_naive_times_are_danish)
    r.step("Danish month names", test_danish_month_names)
    r.step("incomplete date is not guessed", test_a_date_that_is_not_all_there_is_not_guessed)
    r.step("failed valuation is paused", test_failed_valuation_is_paused)
    r.step("valuation that raises is paused too", test_valuation_that_raises_is_paused_too)
    r.step("valuation that is not a number is not stored", test_valuation_that_is_not_a_number_is_not_stored)
    r.step("valuation with unexpected text fields is paid for once", test_valuation_with_unexpected_text_fields_is_paid_for_once)
    r.step("bid that is not a number does not keep the old score", test_bid_that_is_not_a_number_does_not_keep_the_old_score)
    r.step("item counts as seen when its page could not be read", test_item_counts_as_seen_when_its_page_could_not_be_read)
    r.step("page that cannot be read gives no alert", test_a_page_that_cannot_be_read_gives_no_alert)
    r.step("closed item is not valued", test_a_closed_item_is_not_valued)
    r.step("answer that is not JSON is paid for once", test_answer_that_is_not_json_is_paid_for_once)
    r.step("changed premium reaches unchanged items", test_changed_premium_reaches_items_whose_page_is_the_same)
    r.step("titleless page extracted once per content", test_titleless_page_is_extracted_once_per_content)
    r.finish()
