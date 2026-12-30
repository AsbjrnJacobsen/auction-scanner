import os
from pathlib import Path
from urllib.parse import urlparse

import yaml
from dotenv import load_dotenv

load_dotenv()

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_PATH = _PROJECT_ROOT / "config.yaml"


def load_yaml_config() -> dict:
    with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _env(name: str, default: str) -> str:
    """An empty value ("NAME=" in .env) counts as not set."""
    return os.environ.get(name, "").strip() or default


def _env_bool(name: str) -> bool:
    return _env(name, "false").lower() in ("1", "true", "yes", "on")


YAML_CONFIG = load_yaml_config()

# The one switch that covers every model call: extraction, valuation and
# discovery. "off" is the default, so nothing costs money until it is changed.
#   claude_code_cli - extraction through the `claude` CLI on a subscription
#   anthropic_api   - the metered API, billed per call
LLM_PROVIDERS = ("off", "claude_code_cli", "anthropic_api")
LLM_PROVIDER = _env("LLM_PROVIDER", "off").lower()
if LLM_PROVIDER not in LLM_PROVIDERS:
    raise ValueError(f"LLM_PROVIDER must be one of {', '.join(LLM_PROVIDERS)} - got '{LLM_PROVIDER}'")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_EXTRACT_MODEL = _env("CLAUDE_EXTRACT_MODEL", "claude-haiku-4-5")
CLAUDE_VALUE_MODEL = _env("CLAUDE_VALUE_MODEL", "claude-sonnet-5")

# Valuation and discovery use web search and cost the most per call, so each
# also needs its own yes. Neither switch affects field extraction.
VALUATION_ENABLED = _env_bool("VALUATION_ENABLED")
DISCOVERY_ENABLED = _env_bool("DISCOVERY_ENABLED")

# Caps on how many searches a single web_search-enabled call may run - lower
# means faster/cheaper but less thorough research. These were 5 and 8 during
# initial testing; trimmed down once real calls turned out to take 6-20
# minutes and cost real money per call.
WEB_SEARCH_MAX_USES_VALUE = int(_env("WEB_SEARCH_MAX_USES_VALUE", "3"))
WEB_SEARCH_MAX_USES_DISCOVERY = int(_env("WEB_SEARCH_MAX_USES_DISCOVERY", "4"))

SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(_env("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SMTP_FROM = _env("SMTP_FROM", "auction-scanner@example.com")
ALERT_EMAIL_TO = os.environ.get("ALERT_EMAIL_TO", "")

CRAWL_INTERVAL_MINUTES = int(_env("CRAWL_INTERVAL_MINUTES", "30"))
# New auction houses don't appear often, and every run costs a few web-search
# calls whether or not it finds one - so weekly, not daily.
DISCOVERY_INTERVAL_HOURS = int(_env("DISCOVERY_INTERVAL_HOURS", "168"))

DEAL_SCORE_THRESHOLD = float(_env("DEAL_SCORE_THRESHOLD", "2.0"))
BUYER_PREMIUM_PERCENT = float(_env("BUYER_PREMIUM_PERCENT", "20"))

DB_PATH = _env("DB_PATH", str(_PROJECT_ROOT / "data" / "auctions.db"))

# Host names the dashboard answers to. Anything else is refused.
DASHBOARD_HOSTS = [host.strip() for host in _env("DASHBOARD_HOSTS", "127.0.0.1,localhost").split(",")]

# The picture addresses come from the auction pages, so loading them is a choice.
SHOW_IMAGES = _env_bool("SHOW_IMAGES")

# Set by app/demo.py: shows a "made-up data" banner on the dashboard.
DEMO_MODE = _env_bool("DEMO_MODE")

WATCH_KEYWORDS = YAML_CONFIG.get("watch_keywords") or []
SEED_SITES = YAML_CONFIG.get("seed_sites") or []
# Per-site special handling (remove_selectors, remove_sections, extract_once,
# catalog, json_api), looked up by host name. See config.yaml.
SITE_OPTIONS = {urlparse(site["base_url"]).netloc: site for site in SEED_SITES}

CRAWL_CFG = YAML_CONFIG.get("crawl") or {}
MAX_LISTING_LINKS_PER_SITE = CRAWL_CFG.get("max_listing_links_per_site", 60)
# Search-result pages are where recall matters most, and raising this costs
# nothing in AI dollars - matching happens before any Claude call, so a higher
# cap only means more genuine candidates get a chance to match, not more spend
# unless they're real (new/changed) matches. Kept separate from the homepage
# crawl's cap, which sees far more non-item chrome per link fetched.
MAX_SEARCH_RESULT_LINKS_PER_SITE = CRAWL_CFG.get("max_search_result_links_per_site", 150)
REQUEST_TIMEOUT_SECONDS = CRAWL_CFG.get("request_timeout_seconds", 20)
USER_AGENT = CRAWL_CFG.get("user_agent", "Mozilla/5.0 (compatible; AuctionScanner/1.0)")
