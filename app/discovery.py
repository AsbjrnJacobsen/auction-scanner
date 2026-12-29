import logging
from urllib.parse import urlparse

from app import db, llm

log = logging.getLogger("discovery")


def seed_known_sites(seed_sites: list[dict]) -> None:
    db.disable_sites_not_in([site["base_url"] for site in seed_sites])
    for site in seed_sites:
        if not site.get("enabled", True):
            db.set_site_enabled(site["base_url"], False)
            continue
        db.upsert_site(
            site["name"],
            site["base_url"],
            site["listing_url"],
            source="seed",
            status="candidate",
            search_url_template=site.get("search_url_template"),
            search_expand_sessions=site.get("search_expand_sessions", False),
            search_result_href_contains=site.get("search_result_href_contains"),
            search_active_section_heading=site.get("search_active_section_heading"),
        )
        db.set_site_enabled(site["base_url"], True)


def run_discovery() -> None:
    existing = [urlparse(s["base_url"]).netloc for s in db.list_sites()]
    try:
        found = llm.discover_auction_houses(existing)
    except Exception as e:
        log.exception("Discovery call failed: %s", e)
        return

    for site in found:
        base_url = site.get("base_url")
        if not base_url:
            continue
        domain = urlparse(base_url).netloc
        if domain in existing:
            continue
        db.upsert_site(
            site.get("name", domain),
            base_url,
            site.get("listing_url") or base_url,
            source="discovered",
            status="candidate",
        )
        # Not crawled until it is approved - see db.list_due_sites.
        log.info("Found a possible site: %s (%s). To crawl it, check its terms and add it to config.yaml", site.get("name"), base_url)
