import ipaddress
import logging
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from app.config import USER_AGENT, REQUEST_TIMEOUT_SECONDS

log = logging.getLogger("fetch")

_HEADERS = {"User-Agent": USER_AGENT}

# Known non-identifying query params to drop when deduping detail-page links -
# seen on a real site: "?auctionStatus=1" pointed at the exact same listing as
# the bare URL. Deliberately a narrow blocklist rather than
# stripping every query string: a site we don't know about yet could
# legitimately use a query param (e.g. "?id=123") to distinguish real, distinct
# lots, and blanket-stripping would silently merge those into one.
_NOISE_QUERY_PARAMS = {"auctionstatus", "utm_source", "utm_medium", "utm_campaign", "fbclid", "gclid"}


def is_http_url(url: str | None) -> bool:
    """An absolute http(s) address - not e.g. "javascript:..." or a file."""
    parsed = urlparse(url or "")
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    return (getattr(ip, "ipv4_mapped", None) or ip).is_global


class _PublicOnly:
    """Addresses can come from web pages and from a model, so the crawler must
    not be a way into the local network. The check is on the address actually
    connected to, before the request is sent. That way it also covers every
    redirect and a host name that changes its answer between two lookups.
    The TCP connection itself is opened and then closed again, so this stops
    requests, not the connection attempt."""

    def _new_conn(self):
        sock = super()._new_conn()
        address = sock.getpeername()[0]
        if not _is_public(address):
            sock.close()
            raise requests.ConnectionError(f"{self.host} is not a public address ({address})")
        return sock


class _PublicHTTPConnection(_PublicOnly, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicOnly, HTTPSConnection):
    pass


class _PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _PublicHTTPPool, "https": _PublicHTTPSPool}


def get(url: str) -> requests.Response | None:
    try:
        with requests.Session() as session:
            session.trust_env = False  # a proxy would hide the real address from the check
            session.mount("http://", _PublicAdapter())
            session.mount("https://", _PublicAdapter())
            resp = session.get(url, headers=_HEADERS, timeout=REQUEST_TIMEOUT_SECONDS)
        resp.raise_for_status()
        return resp
    except requests.RequestException as e:
        log.warning("GET failed for %s: %s", url, e)
        return None


def visible_text(html: str, limit: int = 20000) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator=" ", strip=True)
    return text[:limit]


def page_url(resp, requested: str) -> str:
    """The address relative links on the page start from: where a redirect ended."""
    return getattr(resp, "url", None) or requested


def clean_url(url: str) -> str:
    """The address without its fragment and known noise (see _NOISE_QUERY_PARAMS).
    Other query params are kept - a site could use one to tell real lots apart."""
    parsed = urlparse(url)
    params = parse_qsl(parsed.query, keep_blank_values=True)
    kept_params = [(k, v) for k, v in params if k.lower() not in _NOISE_QUERY_PARAMS]
    return parsed._replace(query=urlencode(kept_params), fragment="").geturl()


def page_image(html: str, page: str) -> str | None:
    """The picture the page gives to link previews. It is in the HTML and not in
    the text, so the model never sees it."""
    tag = BeautifulSoup(html, "lxml").find("meta", property="og:image")
    if tag is None or not tag.get("content"):
        return None
    try:
        address = urljoin(page, tag["content"])
        return address if is_http_url(address) else None
    except ValueError:  # e.g. "https://[broken": no reason to lose the rest of the page
        return None


def same_domain_links(html: str, base_url: str, limit: int = 60, page: str | None = None) -> list[tuple[str, str]]:
    """Harvest candidate detail-page (url, anchor_text) pairs from a listing
    page - same registrable domain only, deduped, in document order. Anchor
    text lets the caller keyword-prefilter without fetching every link.

    base_url is the site, and page the address of this page. "lot/42" on
    /auctions/current/ means /auctions/current/lot/42, not /lot/42."""
    soup = BeautifulSoup(html, "lxml")
    domain = urlparse(base_url).netloc
    links: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(page or base_url, a["href"])
        if urlparse(href).netloc != domain:
            continue
        clean = clean_url(href)
        if clean.rstrip("/") == base_url.rstrip("/") or (clean not in links and len(links) >= limit):
            continue
        # Include title attr and any thumbnail's alt text - some listing pages
        # render the item title as an image (or only in a tooltip), so relying
        # on get_text() alone would miss those and (since there's no page-wide
        # fallback anymore) silently skip real items.
        text_parts = [a.get_text(separator=" ", strip=True), a.get("title", "")]
        text_parts += [img.get("alt", "") for img in a.find_all("img")]
        anchor_text = " ".join(p for p in text_parts if p)
        # A lot is often linked twice: a picture without text, and then the title.
        known = links.get(clean, "")
        links[clean] = known if anchor_text in known else f"{known} {anchor_text}".strip()
    return list(links.items())
