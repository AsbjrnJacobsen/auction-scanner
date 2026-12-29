"""
VALUATION_ENABLED: a new item must not trigger a valuation call while it is off
(and must not crash - that was a real bug the first time), and it must work
again when it is switched on.
"""
from types import SimpleNamespace

from _helpers import bootstrap, Runner

# VALUATION_ENABLED=false: this test re-enables it mid-run and crosses the deal
# threshold - without SMTP_HOST also being blanked (bootstrap does that), it
# would send a REAL email through the real .env's SMTP creds.
bootstrap("auktions_scanner_test_valuation_toggle.db", valuation_enabled="false")


def test_valuation_kill_switch():
    from app import db, crawler, llm
    from app.config import VALUATION_ENABLED

    assert VALUATION_ENABLED is False, "test must run with VALUATION_ENABLED=false"

    crawler.get = lambda url: SimpleNamespace(text="<html><body>Test vare til salg</body></html>")

    value_calls = {"n": 0}

    def fake_extract(text):
        return {
            "title": "Test vare", "description": "test", "image_url": None, "currency": "DKK",
            "current_bid": 100, "quantity": 1, "category": "test", "location": None,
            "closing_at": None, "reserve_met": None,
        }

    def fake_value(*a, **kw):
        value_calls["n"] += 1
        return {
            "estimated_unit_value_dkk": 500, "estimated_total_value_dkk": 500,
            "confidence": "high", "reasoning": "stub", "comparable_sources": [],
        }

    llm.extract_listing_fields = fake_extract
    llm.estimate_value = fake_value

    db.init_db()
    site_id = db.upsert_site("Valuation toggle test", "https://valtest.test", "https://valtest.test/", source="seed")

    # brand-new item while disabled - must not call estimate_value, must not crash
    crawler._process_item_page(site_id, "https://valtest.test/item/1", "Test")
    row = db.get_item_by_url("https://valtest.test/item/1")
    assert value_calls["n"] == 0, "estimate_value must not be called while VALUATION_ENABLED=false"
    assert row["deal_score"] is None
    assert row["estimated_total_value"] is None

    # second pass while still disabled - still must not crash
    crawler._process_item_page(site_id, "https://valtest.test/item/1", "Test")
    assert value_calls["n"] == 0

    # re-enable and re-crawl - should now value it
    crawler.VALUATION_ENABLED = True
    crawler._process_item_page(site_id, "https://valtest.test/item/1", "Test")
    row = db.get_item_by_url("https://valtest.test/item/1")
    assert value_calls["n"] == 1
    assert row["estimated_total_value"] == 500.0


if __name__ == "__main__":
    r = Runner()
    r.step("valuation kill switch", test_valuation_kill_switch)
    r.finish()
