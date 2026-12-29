"""
With default settings nothing may cost money: no model call, no `claude`
process and no request to any website - even when an API key is present.
"""
import os
import subprocess
import sys

from _helpers import PROJECT, bootstrap, Runner

bootstrap("auktions_scanner_test_llm_off.db", valuation_enabled="", provider="")
os.environ["ANTHROPIC_API_KEY"] = "placeholder"  # a key alone must not turn anything on


def _boom(*args, **kwargs):
    raise AssertionError("must not be called while LLM_PROVIDER=off")


class _NoClient:
    def __getattr__(self, name):
        _boom()


def _block_everything():
    from app import fetch, llm

    llm._client = _NoClient()
    subprocess.run = _boom
    fetch.requests.Session.request = _boom  # everything in requests goes through this


def test_defaults_are_off():
    from app import config

    assert config.LLM_PROVIDER == "off"
    assert config.VALUATION_ENABLED is False and config.DISCOVERY_ENABLED is False


def test_no_entry_point_calls_a_model():
    from app import db, llm

    db.init_db()
    _block_everything()
    assert llm.extract_listing_fields("page text") is None
    assert llm.estimate_value("title", None, None, 1) is None
    assert llm.discover_auction_houses([]) == []
    try:
        llm._require_client()
    except RuntimeError:
        pass
    else:
        raise AssertionError("the metered client must be refused")
    assert db.get_usage_summary()["total_calls"] == 0


def test_new_match_is_not_even_fetched():
    from app import crawler, db

    db.init_db()
    _block_everything()
    site_id = db.upsert_site("Off test", "https://off.test", "https://off.test/")
    crawler._process_item_page(site_id, "https://off.test/lot/1", "Test")
    assert db.get_item_by_url("https://off.test/lot/1") is None
    db.set_site_enabled("https://off.test", False)


def test_first_cycle_with_the_shipped_config_contacts_nobody():
    from app import db, main

    class Stop(Exception):
        pass

    def _stop(seconds):
        raise Stop

    _block_everything()
    original_sleep, original_discovery = main.time.sleep, main.discovery.run_discovery
    main.time.sleep, main.discovery.run_discovery = _stop, _boom
    try:
        main.run_forever()
    except Stop:
        pass
    finally:
        main.time.sleep, main.discovery.run_discovery = original_sleep, original_discovery
    assert db.list_due_sites() == [], "the example site must not be crawled"
    assert db.list_keyword_pairs(), "the watch list must be loaded"


def test_enabled_flag_follows_config_for_a_known_site():
    from app import db, discovery

    db.init_db()
    site = {"name": "Flag test", "base_url": "https://flag.test", "listing_url": "https://flag.test/"}

    def due():
        return "https://flag.test" in {s["base_url"] for s in db.list_due_sites()}

    for enabled in (True, False, False, True):
        discovery.seed_known_sites([{**site, "enabled": enabled}])
        assert due() is enabled
    db.set_site_enabled("https://flag.test", False)


def test_config_decides_which_sites_are_crawled_and_how():
    from app import db, discovery

    db.init_db()
    kept = {"name": "Kept", "base_url": "https://kept.test", "listing_url": "https://kept.test/old",
            "search_url_template": "https://kept.test/s?q={q}", "search_result_href_contains": "/lot/"}
    removed = {"name": "Removed", "base_url": "https://removed.test", "listing_url": "https://removed.test/"}

    def due():
        return {s["base_url"]: s for s in db.list_due_sites()}

    discovery.seed_known_sites([kept, removed])
    assert set(due()) == {"https://kept.test", "https://removed.test"}

    changed = {"name": "New name", "base_url": "https://kept.test", "listing_url": "https://kept.test/new",
               "search_url_template": "https://kept.test/find?q={q}", "search_expand_sessions": True}
    discovery.seed_known_sites([changed])
    assert set(due()) == {"https://kept.test"}, "a site removed from config.yaml must not be crawled"
    row = due()["https://kept.test"]
    assert (row["name"], row["listing_url"], row["search_url_template"], row["search_expand_sessions"],
            row["search_result_href_contains"]) == (
        "New name", "https://kept.test/new", "https://kept.test/find?q={q}", 1, None), dict(row)

    discovery.seed_known_sites([changed, removed])
    assert "https://removed.test" in due(), "a site that is put back must be crawled again"
    discovery.seed_known_sites([])
    assert due() == {}


def test_bad_settings_give_a_clear_error():
    for provider, code, message in (
        ("typo", "import app.config", "LLM_PROVIDER must be one of"),
        ("anthropic_api", "from app import main; main.run_forever()", "needs ANTHROPIC_API_KEY"),
    ):
        process = _REAL_RUN(
            [sys.executable, "-c", code], cwd=PROJECT, capture_output=True, text=True,
            env={**os.environ, "LLM_PROVIDER": provider, "ANTHROPIC_API_KEY": ""},
        )
        assert process.returncode != 0 and message in process.stderr, process.stderr


_REAL_RUN = subprocess.run

if __name__ == "__main__":
    r = Runner()
    r.step("defaults are off", test_defaults_are_off)
    r.step("bad settings give a clear error", test_bad_settings_give_a_clear_error)
    r.step("no entry point calls a model", test_no_entry_point_calls_a_model)
    r.step("a new match is not even fetched", test_new_match_is_not_even_fetched)
    r.step("first cycle with the shipped config contacts nobody", test_first_cycle_with_the_shipped_config_contacts_nobody)
    r.step("enabled flag follows config for a known site", test_enabled_flag_follows_config_for_a_known_site)
    r.step("config decides which sites are crawled and how", test_config_decides_which_sites_are_crawled_and_how)
    r.finish()
