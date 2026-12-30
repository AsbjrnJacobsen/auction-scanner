import logging
import time
from datetime import datetime, timedelta, timezone

from app import db, discovery, crawler
from app.config import (
    ANTHROPIC_API_KEY,
    CRAWL_INTERVAL_MINUTES,
    DISCOVERY_ENABLED,
    DISCOVERY_INTERVAL_HOURS,
    LLM_PROVIDER,
    SEED_SITES,
    VALUATION_ENABLED,
    WATCH_KEYWORDS,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")


def _due_for_discovery() -> bool:
    last = db.get_meta("last_discovery_at")
    if not last:
        return True
    last_dt = datetime.fromisoformat(last)
    return datetime.now(timezone.utc) - last_dt >= timedelta(hours=DISCOVERY_INTERVAL_HOURS)


def run_forever():
    if LLM_PROVIDER == "anthropic_api" and not ANTHROPIC_API_KEY:
        raise SystemExit("LLM_PROVIDER=anthropic_api needs ANTHROPIC_API_KEY. Set it in .env, or use LLM_PROVIDER=off.")
    log.info("LLM_PROVIDER=%s, valuation %s, discovery %s", LLM_PROVIDER, *("on" if x else "off" for x in (VALUATION_ENABLED, DISCOVERY_ENABLED)))

    db.init_db()
    discovery.seed_known_sites(SEED_SITES)
    db.seed_keywords_from_yaml_if_empty(WATCH_KEYWORDS)
    crawler.refresh_deal_scores()

    while True:
        cycle_start = time.monotonic()

        # Only the metered API can search. Without this, a run that did nothing put off the first real one by a week.
        if DISCOVERY_ENABLED and LLM_PROVIDER == "anthropic_api" and _due_for_discovery():
            log.info("Running auction-house discovery...")
            try:
                discovery.run_discovery()
            except Exception:
                log.exception("Discovery cycle failed")
            db.set_meta("last_discovery_at", datetime.now(timezone.utc).isoformat())

        log.info("Starting crawl cycle...")
        try:
            crawler.crawl_all_verified_sites()
        except Exception:
            log.exception("Crawl cycle failed")

        elapsed = time.monotonic() - cycle_start
        sleep_for = max(60, CRAWL_INTERVAL_MINUTES * 60 - elapsed)
        log.info("Cycle done in %.0fs, sleeping %.0fs", elapsed, sleep_for)
        time.sleep(sleep_for)


if __name__ == "__main__":
    run_forever()
