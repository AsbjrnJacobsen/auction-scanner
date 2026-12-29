import re

from app import db

_cache: list[tuple[str, re.Pattern]] | None = None


def invalidate_cache() -> None:
    """Called by db.add_keyword_category/delete_keyword_category whenever the
    keyword list actually changes, so edits are picked up immediately without
    needing a time-based staleness window."""
    global _cache
    _cache = None


def _compiled_terms() -> list[tuple[str, re.Pattern]]:
    """Cached until invalidate_cache() is called. Previously reconnected to
    SQLite and recompiled every regex on every single call - find_matching_label
    runs per candidate link (up to MAX_LISTING_LINKS_PER_SITE) and again per
    search term in crawl_site_search, so a full crawl cycle could hit this
    thousands of times."""
    global _cache
    if _cache is None:
        pairs = db.list_keyword_pairs()
        _cache = [(label, re.compile(r"\b" + re.escape(term) + r"\b", re.IGNORECASE)) for label, term in pairs]
    return _cache


def find_matching_label(*texts: str) -> str | None:
    """Return the first watch-list label whose term appears in any of the given
    texts (case-insensitive, word-boundary match), or None if nothing matches."""
    haystack = " ".join(t for t in texts if t)
    if not haystack:
        return None
    for label, pattern in _compiled_terms():
        if pattern.search(haystack):
            return label
    return None
