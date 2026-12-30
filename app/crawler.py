import hashlib
import json
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup
from dateutil import parser as dateparser, tz

from app import db, llm, notifier
from app.config import (
    BUYER_PREMIUM_PERCENT,
    DEAL_SCORE_THRESHOLD,
    MAX_LISTING_LINKS_PER_SITE,
    MAX_SEARCH_RESULT_LINKS_PER_SITE,
    SITE_OPTIONS,
    VALUATION_ENABLED,
)
from app.fetch import clean_url, get, is_http_url, page_image, page_url, same_domain_links, visible_text
from app.matching import find_matching_label, invalidate_cache

log = logging.getLogger("crawler")

# Auction pages print Danish local time without a zone.
_LOCAL_TZ = tz.gettz("Europe/Copenhagen")
if _LOCAL_TZ is None:
    raise RuntimeError("Time zone Europe/Copenhagen is missing")

# A failed valuation is a paid call that returned nothing usable. Without a
# pause it was repeated every crawl cycle. In memory only: a restart retries.
VALUATION_RETRY_SECONDS = 24 * 3600
_valuation_failed_at: dict[int, float] = {}

# url -> content hash of pages where extraction found no title. The same
# text would give the same answer, so it isn't paid for again until it changes.
_titleless: dict[str, str] = {}

_MIN_TITLE_CHARS = 12
_MIN_TITLE_WORDS = 2


def _site_options(url: str) -> dict:
    """Special handling for one site, from its entry in config.yaml."""
    return SITE_OPTIONS.get(urlparse(url).netloc, {})


def _looks_like_item_title(anchor_text: str) -> bool:
    """A bare category/nav link (e.g. a menu item literally labelled "Sko" or
    "Elektronik") can match a keyword on its own text just as well as a real
    item title - this rejects the ones too short/sparse to plausibly be an
    actual listing title."""
    words = anchor_text.split()
    return len(anchor_text) >= _MIN_TITLE_CHARS and len(words) >= _MIN_TITLE_WORDS


class _DanishDates(dateparser.parserinfo):
    """dateutil only knows English month names. It skips an unknown one and then
    reads "6. juli" as June, so every Danish spelling must be listed."""

    MONTHS = [
        ("jan", "january", "januar"), ("feb", "february", "februar"), ("mar", "march", "marts"),
        ("apr", "april"), ("may", "maj"), ("jun", "june", "juni"), ("jul", "july", "juli"),
        ("aug", "august"), ("sep", "sept", "september"), ("oct", "october", "okt", "oktober"),
        ("nov", "november"), ("dec", "december"),
    ]


_DANISH_DATES = _DanishDates()


def _parse_closing_at(raw: str | None, near: datetime | None = None) -> datetime | None:
    """A date without a year is the one nearest to `near`, which is now unless something else is given."""
    if not raw:
        return None
    # Try strict ISO 8601 first - the LLM is instructed to emit this format.
    # dateutil's dayfirst=True fallback below will silently swap month/day for
    # unambiguous "YYYY-MM-DD" strings when day <= 12 (e.g. "2026-09-06" -> June 9
    # instead of September 6), so ISO must be tried on its own before that heuristic
    # ever sees the string.
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_LOCAL_TZ)
        return dt
    except ValueError:
        pass
    # Fallback for free-text dates (e.g. Danish "6. september 2026 kl. 18:56")
    # that the LLM couldn't normalize to ISO.
    try:
        # dateutil fills in what is missing from a default. Two of them show what that was.
        dt, other = (
            dateparser.parse(raw, _DANISH_DATES, dayfirst=True, fuzzy=True, default=default)
            for default in (datetime(2000, 1, 1), datetime(2004, 2, 2))
        )
        if (dt.month, dt.day) != (other.month, other.day):
            return None  # "i morgen kl. 10:00" (tomorrow): the day would be a guess
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_LOCAL_TZ)
        near = near or datetime.now(timezone.utc)
        if dt.year != other.year:  # no year: the nearest one
            dt = min((dt.replace(year=near.year + n) for n in (-1, 0, 1)), key=lambda d: abs(d - near))
        dt.utcoffset()  # refuses a time zone such as +25:00
        return dt
    except (ValueError, OverflowError):
        return None


def _with_year(raw: str | None, stored: str | None) -> str | None:
    """"6. juli kl. 18:00" is the nearest July on the day it is read. Stored like
    that, it would mean the next one half a year later, and the item would open again.
    The same date read again later is still the one that is stored."""
    closing_at, known = _parse_closing_at(raw), _parse_closing_at(stored)
    if closing_at is None:
        return raw
    if known is not None and _parse_closing_at(raw, near=known) == known:
        closing_at = known
    try:
        datetime.fromisoformat(raw)
        return raw
    except ValueError:
        return closing_at.isoformat()


def _compute_deal_score(total_value, current_bid, currency: str | None = None) -> float | None:
    if not total_value or not current_bid or current_bid <= 0:
        return None
    if currency and currency.upper() != "DKK":
        # Valuation is always estimated in DKK (see llm.VALUE_SCHEMA_PROMPT) - comparing
        # it to a bid in another currency would silently produce a meaningless score.
        log.warning("Skipping deal score - bid currency %s is not DKK", currency)
        return None
    cost = current_bid * (1 + BUYER_PREMIUM_PERCENT / 100)
    if cost <= 0:
        return None
    return total_value / cost


def _finite_number(value) -> float | None:
    """The model's answer can be "unknown" or Infinity instead of a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _as_text(value) -> str | None:
    """The model can answer with a list or an object where text is expected.
    SQLite refuses those, and a valuation that is not stored is paid for again."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, list):
        return ", ".join(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for v in value)
    return json.dumps(value, ensure_ascii=False)


def _checked_fields(fields: dict, existing=None) -> dict:
    """What the model answered, in the types the database and the score need. A
    bid of "unknown" used to be stored as text. The score then failed, so the old
    one stayed, and the stored hash kept the page from being read again."""
    quantity = _finite_number(fields.get("quantity"))
    if not quantity or quantity < 1:  # not found on the page, so nothing says that it has changed
        quantity = (existing["quantity"] if existing is not None else None) or 1
    reserve_met = fields.get("reserve_met")
    return {
        "title": _as_text(fields["title"]),
        "description": _as_text(fields.get("description")),
        "currency": _as_text(fields.get("currency")) or "DKK",
        "current_bid": _finite_number(fields.get("current_bid")),
        "quantity": int(quantity),
        "category": _as_text(fields.get("category")),
        "location": _as_text(fields.get("location")),
        "closing_at": _with_year(
            _as_text(fields.get("closing_at")), existing["closing_at"] if existing is not None else None
        ),
        "reserve_met": reserve_met if isinstance(reserve_met, bool) else None,
    }


def refresh_deal_scores() -> None:
    """Run when the worker starts: BUYER_PREMIUM_PERCENT may have changed, and an
    unchanged page never gets its score calculated again."""
    for item in db.list_valued_items():
        score = _compute_deal_score(item["estimated_total_value"], item["current_bid"], item["currency"])
        if score != item["deal_score"]:
            db.set_deal_score(item["id"], score)


def _row_to_dict(row) -> dict:
    return {k: row[k] for k in row.keys()}


def _has_closed(closing_at: datetime | None) -> bool:
    return closing_at is not None and closing_at <= datetime.now(timezone.utc)


def _maybe_notify(item_id: int, item_row) -> None:
    item = _row_to_dict(item_row)
    score = item.get("deal_score")
    if score is None:
        return

    closing_at = _parse_closing_at(item.get("closing_at"))
    if _has_closed(closing_at):
        return  # too late to bid

    if score >= DEAL_SCORE_THRESHOLD and not item.get("notified_deal_at"):
        # Only mark what was really sent - otherwise the alert is lost for good.
        # Unsent alerts are retried on the next crawl.
        if notifier.deal_alert(item):
            db.mark_notified(item_id, "deal")

    if (
        closing_at
        and score >= DEAL_SCORE_THRESHOLD
        and not item.get("notified_closing_soon_at")
        and closing_at - datetime.now(timezone.utc) <= timedelta(hours=2)
    ):
        if notifier.closing_soon_alert(item):
            db.mark_notified(item_id, "closing_soon")


_TIME_PART = r"\d+\s*(?:dage?|timer?|minut(?:ter)?|min|sekund(?:er)?|sek|[dtms])\b"
_MORE_TIME = rf"\s*,?\s*(?:og\s+)?{_TIME_PART}"
# "6 t 16 m 43 s" and "2 dage, 3 timer og 5 minutter" can only be countdowns. "45 minutter"
# and "01:23:45" can also be a warranty or a closing time, and a new closing time must
# be noticed. They only count after a word that says how much time is left.
_COUNTDOWN_RE = re.compile(
    rf"\b{_TIME_PART}(?:{_MORE_TIME}){{1,3}}"
    rf"|\b(?:om|tilbage|resterende tid)\s*:?\s*(?:{_TIME_PART}(?:{_MORE_TIME}){{0,3}}|\d{{1,3}}:[0-5]\d:[0-5]\d\b)",
    re.IGNORECASE,
)


def _normalize_for_hash(text: str) -> str:
    """Strip live countdown-timer fragments (e.g. "6 t 16 m 43 s", "7 d 6 t 48
    m") before hashing, so a ticking clock doesn't make a page look new.

    This was the first fix for a page whose hash changed on every visit, and it
    was NOT enough: the cost stayed flat. The page also had blocks that rotate
    which items they show - see _strip_rotating_blocks."""
    return _COUNTDOWN_RE.sub("", text)


# Plenty for title/bid/closing date, which sit near the top of a listing page.
MODEL_TEXT_CHARS = 6000


def _text_for_model(text: str) -> str:
    """The start of the page, which is all the model gets and all the content
    hash covers: a change further down must not cost a new call. Countdowns don't
    count towards the length. Otherwise "10 s" becoming "9 s" would move the cut
    by a character, and the page would look new."""
    end = MODEL_TEXT_CHARS
    for countdown in _COUNTDOWN_RE.finditer(text):
        if countdown.start() >= end:
            break
        end += countdown.end() - countdown.start()
    return text[:end]


def _strip_rotating_blocks(soup: BeautifulSoup, options: dict) -> None:
    """Remove site-wide blocks ("featured", "newest") that show different items
    on every visit, also on an item's own page. With them in place the content
    hash never matches, and every visit pays for a new extraction."""
    for selector in options.get("remove_selectors") or []:
        for element in soup.select(selector):
            element.decompose()
    for heading_text in options.get("remove_sections") or []:
        heading = soup.find(
            lambda tag: tag.name in ("h1", "h2", "h3") and tag.get_text(strip=True) == heading_text
        )
        container = heading.find_parent("div") if heading is not None else None
        if container is not None:
            container.decompose()


def _extract_page_text(html: str, url: str) -> str:
    """Like fetch.visible_text, but without the blocks that config.yaml says
    rotate on this site."""
    options = _site_options(url)
    if not (options.get("remove_selectors") or options.get("remove_sections")):
        return visible_text(html)
    soup = BeautifulSoup(html, "lxml")
    _strip_rotating_blocks(soup, options)
    return visible_text(str(soup))


def _process_item_page(site_id: int, url: str, keyword_label: str) -> None:
    existing = db.get_item_by_url(url)
    if existing is None and llm.is_off():
        log.info("Match for '%s' not read, because LLM_PROVIDER=off: %s", keyword_label, url)
        return

    resp = get(url)
    if resp is None:
        return
    if existing is not None:
        db.touch_item_seen(existing["id"])  # it is still there, also if the model cannot read it below
    text = _extract_page_text(resp.text, url)

    model_text = _text_for_model(text)
    content_hash = hashlib.sha256(_normalize_for_hash(model_text).encode("utf-8")).hexdigest()
    # extract_once is an emergency brake for a site where not every rotating
    # block has been found yet. There the hash never settles, so every cycle paid
    # for every known item again. With the brake on, bid and closing time go
    # stale for that site, which is a better trade than the cost.
    extract_once = _site_options(url).get("extract_once") and existing is not None and bool(existing["title"])
    content_unchanged = extract_once or (existing is not None and existing["content_hash"] == content_hash)

    if content_unchanged:
        # The text the model would get is the same as last crawl (bid etc. haven't
        # moved) - skip the Claude call entirely. Valuation eligibility and
        # _maybe_notify are still checked below from the DB row: valuation can
        # still be newly due (VALUATION_ENABLED just turned back on) and
        # "closing soon" depends on wall-clock time, not page content - neither
        # is safe to skip just because the page itself didn't change.
        item_id = existing["id"]
    elif _titleless.get(url) == content_hash:
        return
    else:
        fields = llm.extract_listing_fields(model_text)
        if fields is None:
            log.warning("Skipping %s - field extraction failed", url)
            return

        if not (_as_text(fields.get("title")) or "").strip():
            # Nothing usable was found (a sparse or closed listing, or a page that
            # failed to load properly). A new item would be a useless card. For a
            # known item, keep everything we have - writing this would erase its
            # bid and closing time. But don't value it or send an alert on that
            # old bid, and don't pay for the same text again.
            log.warning("Extraction found no title, nothing stored: %s", url)
            _titleless[url] = content_hash
            return
        item_id = existing["id"] if existing is not None else db.insert_item(site_id, url, keyword_label)
        db.update_item_fields(item_id, {**_checked_fields(fields, existing), "content_hash": content_hash})

    image_url = page_image(resp.text, page_url(resp, url))
    if image_url and (existing is None or image_url != existing["image_url"]):
        db.update_item_fields(item_id, {"image_url": image_url})

    # Read back the current row rather than reusing `fields`: on the
    # content_unchanged path there is no fresh `fields` dict at all, and
    # valuation must key off what's actually stored (title/bid/etc.), not off
    # an extraction that may not have run this cycle.
    current = db.get_item_by_url(url)

    # Valuation only runs once per item - it doesn't change crawl to crawl -
    # but must still be (re-)checked even when content is unchanged, e.g. when
    # VALUATION_ENABLED was off during earlier crawls and just got turned on.
    failed_at = _valuation_failed_at.get(item_id)
    valuation_paused = failed_at is not None and time.monotonic() - failed_at < VALUATION_RETRY_SECONDS
    # Nobody can bid on a closed item, so its value is not worth paying for.
    closed = _has_closed(_parse_closing_at(current["closing_at"]))
    if VALUATION_ENABLED and current["estimated_total_value"] is None and not valuation_paused and not closed:
        try:
            valuation = llm.estimate_value(
                current["title"], current["description"], current["category"], current["quantity"]
            )
        except Exception:
            # E.g. a timeout: the call may have been billed, so it is paused like
            # any other failed valuation instead of being repeated next cycle.
            log.exception("Valuation failed for %s", url)
            valuation = None
        total_v = _finite_number(valuation.get("estimated_total_value_dkk")) if valuation else None
        if total_v is None:
            _valuation_failed_at[item_id] = time.monotonic()
        else:
            _valuation_failed_at.pop(item_id, None)
            unit_v = _finite_number(valuation.get("estimated_unit_value_dkk"))
            score = _compute_deal_score(total_v, current["current_bid"], current["currency"])
            db.set_valuation(
                item_id,
                unit_v,
                total_v,
                _as_text(valuation.get("confidence")),
                _as_text(valuation.get("reasoning")),
                _as_text(valuation.get("comparable_sources")) or "",
                score,
            )
    elif current["estimated_total_value"] is not None and not content_unchanged:
        # bid may have moved since last crawl - recompute deal score from cached valuation.
        # Skipped when content is unchanged: the bid can't have moved, so the
        # existing deal_score is still correct.
        total_v = current["estimated_total_value"]
        if existing["quantity"] and current["quantity"]:
            # 12 chairs corrected to 1 are worth a twelfth. A new valuation would cost money.
            total_v *= current["quantity"] / existing["quantity"]
        score = _compute_deal_score(total_v, current["current_bid"], current["currency"])
        db.update_item_fields(item_id, {"estimated_total_value": total_v, "deal_score": score})
    # else: valuation disabled and this item has never been valued - nothing to
    # compute yet, deal_score stays NULL until VALUATION_ENABLED is turned back on.

    updated = db.get_item_with_site_by_url(url)
    if updated:
        _maybe_notify(item_id, updated)


def crawl_site(site) -> None:
    resp = get(site["listing_url"])
    if resp is None:
        db.mark_site_crawled(site["id"], error="listing page unreachable")
        return

    candidates = same_domain_links(
        resp.text, site["base_url"], limit=MAX_LISTING_LINKS_PER_SITE, page=page_url(resp, site["listing_url"])
    )

    matched = 0
    for href, anchor_text in candidates:
        # Match on THIS link's own anchor text only - matching against the whole
        # listing page's text caused every link on a page (incl. "Købsvilkår",
        # "Log på" etc.) to be treated as a hit whenever the keyword appeared
        # ANYWHERE on the page (e.g. in the site's own nav menu).
        label = find_matching_label(anchor_text)
        if label is None or not _looks_like_item_title(anchor_text):
            continue
        matched += 1
        try:
            _process_item_page(site["id"], href, label)
        except Exception as e:
            log.exception("Failed processing item %s: %s", href, e)
        time.sleep(0.5)  # be a good citizen - don't hammer the auction house's server

    log.info("Crawled %s: %d candidate links, %d matched watch list", site["name"], len(candidates), matched)
    db.mark_site_crawled(site["id"])


def _links_after_heading(
    html: str, base_url: str, heading_text: str, limit: int, page: str | None = None
) -> list[tuple[str, str]]:
    """Harvest same-domain <a href> links that appear strictly between a named
    heading (e.g. "Aktive auktioner") and the next same-level heading -
    document-order based, since the "closed/historical" section that follows
    may have no other distinguishing markup. See
    search_active_section_heading in db.py for why this exists."""
    soup = BeautifulSoup(html, "lxml")
    start = soup.find(
        lambda tag: tag.name in ("h1", "h2", "h3") and tag.get_text(strip=True) == heading_text
    )
    if start is None:
        return []
    domain = urlparse(base_url).netloc
    results = []
    node = start
    while len(results) < limit:
        node = node.find_next(["a", start.name])
        if node is None or node.name == start.name:
            break  # ran out of page, or hit the next same-level heading
        href = node.get("href")
        if not href:
            continue
        full_href = urljoin(page or base_url, href)
        if urlparse(full_href).netloc != domain:
            continue
        text_parts = [node.get_text(separator=" ", strip=True), node.get("title", "")]
        text_parts += [img.get("alt", "") for img in node.find_all("img")]
        anchor_text = " ".join(p for p in text_parts if p)
        results.append((clean_url(full_href), anchor_text))
    return results


def crawl_site_search(site) -> None:
    """For sites with a known search endpoint (config.yaml/db: search_url_template),
    search directly for every watched term instead of only hoping the homepage
    happens to link to a matching item. Much better recall than crawl_site()
    alone - most auction houses have far more live listings than fit on their
    front page."""
    template = site["search_url_template"]
    if not template:
        return

    term_pairs = db.list_keyword_pairs()
    seen_urls: set[str] = set()
    seen_sessions: set[str] = set()
    total_matched = 0

    for label, term in term_pairs:
        search_url = template.format(q=quote(term))
        resp = get(search_url)
        if resp is None:
            continue

        if site["search_active_section_heading"]:
            # Some sites list BOTH active and closed/historical auctions on the
            # same search-result page with no other structural difference. On
            # one site, 94% of matched items had already closed (some in 2008), because
            # nothing distinguished "Aktive auktioner" from "Afsluttede
            # auktioner". Scope harvesting to only the named section.
            candidates = _links_after_heading(
                resp.text, site["base_url"], site["search_active_section_heading"], MAX_SEARCH_RESULT_LINKS_PER_SITE,
                page=page_url(resp, search_url),
            )
        else:
            candidates = same_domain_links(
                resp.text, site["base_url"], limit=MAX_SEARCH_RESULT_LINKS_PER_SITE, page=page_url(resp, search_url)
            )

        if site["search_expand_sessions"]:
            # Search results here are auction-SESSION pages ("Online Auction -
            # 152 lots"), not single-lot pages. The search already scoped them to
            # the query term, so the session's own generic title does not have to
            # match a keyword. Matching happens one level down, against each lot's
            # own anchor text inside the session page.
            #
            # href_filter IS still required: a search-results page also contains
            # nav links like "Show all" -> /account/bids or /bookmarks. Without the
            # filter those get "expanded" as sessions in every cycle, which wastes
            # a request on a login page each time.
            href_filter = site["search_result_href_contains"]
            for href, _anchor_text in candidates:
                if href in seen_sessions:
                    continue
                if href_filter and href_filter not in href:
                    continue
                seen_sessions.add(href)
                total_matched += _crawl_session_for_lots(site, href)
                time.sleep(0.3)
        else:
            href_filter = site["search_result_href_contains"]
            for href, anchor_text in candidates:
                if href in seen_urls:
                    continue
                # Some sites render a "featured items" sidebar block on every
                # page - including a genuinely zero-result search - at a
                # different URL shape than real results. Without this filter
                # those would look like matches on every single term.
                if href_filter and href_filter not in href:
                    continue
                # Require an independent match on THIS link's own anchor text - a
                # "no results" search page still contains the site's normal nav
                # chrome (FAQ, cookies, category links), which is long/multi-word
                # enough to pass the title heuristic. Falling back to "whatever we
                # searched for" let those through again, the same bug class as the
                # homepage crawl's old whole-page fallback, just page-scoped.
                item_label = find_matching_label(anchor_text)
                if item_label is None or not _looks_like_item_title(anchor_text):
                    continue
                seen_urls.add(href)
                total_matched += 1
                try:
                    _process_item_page(site["id"], href, item_label)
                except Exception as e:
                    log.exception("Failed processing search result %s: %s", href, e)
                time.sleep(0.3)
        time.sleep(0.3)  # politeness between search queries

    log.info(
        "Search-crawled %s: %d unique matches across %d search terms", site["name"], total_matched, len(term_pairs)
    )


def _crawl_session_for_lots(site, session_url: str) -> int:
    """For search_expand_sessions sites: fetch one auction-session page and
    match keywords against its individual lot links (the session's own title
    is generic and not itself keyword-matched - see crawl_site_search).
    Returns the number of matched lots processed."""
    resp = get(session_url)
    if resp is None:
        return 0

    candidates = same_domain_links(
        resp.text, site["base_url"], limit=MAX_SEARCH_RESULT_LINKS_PER_SITE, page=page_url(resp, session_url)
    )
    matched = 0
    for href, anchor_text in candidates:
        label = find_matching_label(anchor_text)
        if label is None or not _looks_like_item_title(anchor_text):
            continue
        matched += 1
        try:
            _process_item_page(site["id"], href, label)
        except Exception as e:
            log.exception("Failed processing session lot %s: %s", href, e)
        time.sleep(0.3)
    return matched


def crawl_catalogs(site, cfg: dict) -> None:
    """For sites (config.yaml: catalog) where neither generic crawl path finds
    anything: the front page only links to catalogues, and each catalogue lists
    its lots as product cards. This only finds matching addresses from the card
    text; reading bid and closing time goes through _process_item_page as usual."""
    resp = get(site["listing_url"])
    if resp is None:
        return

    link_re = re.compile(cfg["link_pattern"])
    domain = urlparse(site["base_url"]).netloc
    soup = BeautifulSoup(resp.text, "lxml")
    catalog_urls = set()
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url(resp, site["listing_url"]), a["href"])
        if urlparse(href).netloc == domain and link_re.search(urlparse(href).path):
            catalog_urls.add(href)

    matched = 0
    for catalog_url in catalog_urls:
        catalog_resp = get(catalog_url)
        if catalog_resp is None:
            continue
        catalog_soup = BeautifulSoup(catalog_resp.text, "lxml")
        for product in catalog_soup.select(cfg["item_selector"]):
            # Match on the whole text block, not on a heading: on the site this
            # was written for, only vehicles had an <h3>. Requiring one silently
            # skipped almost everything else, and the log said "0 matched".
            desc_el = product.select_one(cfg["text_selector"])
            link_el = product.select_one(cfg["link_selector"])
            if desc_el is None or link_el is None:
                continue
            full_text = desc_el.get_text(separator=" ", strip=True)
            label = find_matching_label(full_text)
            if label is None:
                continue
            product_url = urljoin(page_url(catalog_resp, catalog_url), link_el["href"])
            if urlparse(product_url).netloc != domain:
                continue
            matched += 1
            try:
                _process_item_page(site["id"], product_url, label)
            except Exception as e:
                log.exception("Failed processing catalogue item %s: %s", product_url, e)
            time.sleep(0.3)
        time.sleep(0.3)

    log.info("Catalog-crawled %s: %d matched across %d catalogs", site["name"], matched, len(catalog_urls))


JSON_API_MAX_PAGES = 3


def crawl_json_api(site, cfg: dict) -> None:
    """For sites (config.yaml: json_api) with a JSON search API. It has every
    field we store, so nothing here goes through the LLM. That includes valuation:
    these items are listed without an estimate or a score. Expected answer:

        {"items": [{"title": str, "url": str, "currency": str, "location": str,
                    "description": html, "condition": html, "reserve_met": bool,
                    "ends_at": unix time, "bids": [{"amount": number}],
                    "images": [{"w640": url}]}],
         "pagination": {"total_pages": int}}

    ignore_terms: search terms that mean something else in the site's language,
    e.g. "ram" is computer memory in Danish but a picture frame in Swedish."""
    ignored = {term.lower() for term in cfg.get("ignore_terms") or []}
    seen: set[str] = set()
    terms: set[str] = set()
    failed = 0
    for label, term in db.list_keyword_pairs():
        key = term.lower().strip()
        if key in terms or key in ignored:
            continue
        terms.add(key)
        pattern = re.compile(r"\b" + re.escape(key) + r"\b", re.IGNORECASE)
        for page in range(1, JSON_API_MAX_PAGES + 1):
            resp = get(cfg["url"].format(page=page, q=quote(key)))
            try:
                data = resp.json() if resp is not None else None
                found = data["items"] if data is not None else None
            except (ValueError, KeyError, TypeError):
                found = None
            if found is None:
                failed += 1
                break
            for item in found:
                try:
                    # The API also searches descriptions and word parts; only a whole
                    # word in the title counts, like on the other sites.
                    if item.get("url") in seen or not pattern.search(item.get("title") or ""):
                        continue
                    if not is_http_url(item.get("url")):
                        log.warning("Skipped an API item without an http(s) address: %.200r", item.get("url"))
                        continue
                    _store_json_api_item(site["id"], item, label)
                    seen.add(item["url"])
                except Exception:
                    log.exception("Failed reading API item %.200r", item)
            time.sleep(0.3)
            if page >= (data.get("pagination") or {}).get("total_pages", 1):
                break
        if failed >= 3 and not seen:
            break  # the API is down or changed - don't try all the other terms

    log.info("API-crawled %s: %d matches across %d terms, %d failed", site["name"], len(seen), len(terms), failed)
    db.mark_site_crawled(site["id"], error="API unavailable" if failed and failed >= len(terms) else None)


def _store_json_api_item(site_id: int, item: dict, label: str) -> None:
    bids = [amount for b in item.get("bids") or [] if (amount := _finite_number(b.get("amount"))) is not None]
    images = item.get("images") or []
    text = " ".join(filter(None, (item.get("description"), item.get("condition"))))
    ends_at = item.get("ends_at")
    fields = {
        "title": item["title"],
        "description": BeautifulSoup(text, "lxml").get_text(" ", strip=True) or None,
        "image_url": images[0].get("w640") if images else None,
        "currency": item.get("currency") or "SEK",
        "current_bid": max(bids) if bids else None,
        "quantity": 1,
        "location": item.get("location"),
        "closing_at": datetime.fromtimestamp(ends_at, _LOCAL_TZ).strftime("%Y-%m-%dT%H:%M:%S") if ends_at else None,
        "reserve_met": item.get("reserve_met"),
    }
    existing = db.get_item_by_url(item["url"])
    if existing is not None and existing["estimated_total_value"] is not None:  # from before the site used the API
        fields["deal_score"] = _compute_deal_score(existing["estimated_total_value"], fields["current_bid"], fields["currency"])
    item_id = existing["id"] if existing else db.insert_item(site_id, item["url"], label)
    db.update_item_fields(item_id, fields)


def crawl_all_verified_sites() -> None:
    # The dashboard runs in its own container, so its invalidate_cache() never
    # reaches this process: new keywords were searched for but never matched
    # until the worker was restarted.
    invalidate_cache()
    llm.reset_claude_code_cycle_budget()
    due = db.list_due_sites()
    skipped = db.list_sites()
    skipped_count = len(skipped) - len(due)
    if skipped_count > 0:
        log.info("Skipping %d site(s): disabled, broken or in failure backoff", skipped_count)
    for site in due:
        options = _site_options(site["base_url"])
        if options.get("json_api"):
            try:
                crawl_json_api(site, options["json_api"])
            except Exception as e:
                log.exception("Site crawl crashed for %s: %s", site["name"], e)
                db.mark_site_crawled(site["id"], error=str(e))
            continue

        try:
            crawl_site(site)
        except Exception as e:
            log.exception("Site crawl crashed for %s: %s", site["name"], e)
            db.mark_site_crawled(site["id"], error=str(e))
            continue

        if site["search_url_template"]:
            try:
                crawl_site_search(site)
            except Exception:
                log.exception("Search-crawl crashed for %s", site["name"])

        if options.get("catalog"):
            try:
                crawl_catalogs(site, options["catalog"])
            except Exception:
                log.exception("Catalog-crawl crashed for %s", site["name"])
