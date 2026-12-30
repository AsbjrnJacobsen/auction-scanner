from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import db
from app.config import DASHBOARD_HOSTS, DEAL_SCORE_THRESHOLD, DEMO_MODE, LLM_PROVIDER, SHOW_IMAGES, WATCH_KEYWORDS
from app.crawler import _parse_closing_at
from app.fetch import is_http_url

app = FastAPI(title="Auction scanner")
# The dashboard has no login. These two checks stop another website, open in the
# same browser, from changing the watch list - and with it the model bill.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=DASHBOARD_HOSTS)


def _same_origin(request: Request) -> None:
    """Browsers send Origin with every cross-site form post."""
    origin = request.headers.get("origin")
    if origin is not None and urlparse(origin).netloc != request.headers.get("host"):
        raise HTTPException(status_code=403, detail="Request from another website refused")


templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

db.init_db()
db.seed_keywords_from_yaml_if_empty(WATCH_KEYWORDS)


UNSEEN_DAYS = 7


def _prepare(item: dict) -> dict:
    """closing_at is free-form (ISO or Danish free text) and the `status`
    column is never actually transitioned away from 'active' by the crawler -
    so "closed" is derived here from closing_at vs. now, reusing the crawler's
    lenient parser. The browser gets the time in UTC, because it would read a
    time without a zone as the viewer's local time."""
    closing_at = _parse_closing_at(item.get("closing_at"))
    now = datetime.now(timezone.utc)
    if closing_at is not None:
        item["is_closed"] = closing_at <= now
    else:
        # Nothing says when it ends, so it counts as closed when the crawler no longer finds it.
        last_seen = datetime.fromisoformat(item["last_seen_at"]).replace(tzinfo=timezone.utc)
        item["is_closed"] = now - last_seen > timedelta(days=UNSEEN_DAYS)
    item["closing_utc"] = closing_at.astimezone(timezone.utc).isoformat() if closing_at else ""
    item["link"] = item["url"] if is_http_url(item["url"]) else None
    return item


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    category: str | None = Query(default=None),
    view: str = Query(default="all"),
):
    all_items = [_prepare(dict(r)) for r in db.list_active_items(order_by="deal_score")]

    # Closed/finished auctions get their own tab ("Closed") - everything
    # else (All auctions / Good deals / categories) only ever shows items
    # still open, so browsing isn't cluttered with things you can no longer bid on.
    open_items = [i for i in all_items if not i["is_closed"]]
    closed_items = [i for i in all_items if i["is_closed"]]

    # Categories are derived from ALL items (not just open ones) so a category
    # doesn't disappear from the nav just because its only items happen to be closed.
    categories = sorted({i["keyword_label"] for i in all_items if i.get("keyword_label")})

    def _count(pool: list[dict]) -> int:
        return len([i for i in pool if not category or i["keyword_label"] == category])

    # Counts (and the tab badges) reflect the active CATEGORY filter, not the
    # global total - otherwise "Good deals (7)" while looking at one category
    # would count deals from every other category too.
    all_count = _count(open_items)
    closed_count = _count(closed_items)
    deal_count = _count(
        [i for i in open_items if i.get("deal_score") is not None and i["deal_score"] >= DEAL_SCORE_THRESHOLD]
    )

    if view == "closed":
        pool = closed_items
    elif view == "deals":
        pool = [i for i in open_items if i.get("deal_score") is not None and i["deal_score"] >= DEAL_SCORE_THRESHOLD]
    else:
        pool = open_items

    items = [i for i in pool if not category or i["keyword_label"] == category]

    # Group identical titles from the same auction house (e.g. a wholesale
    # liquidation listing 14 separate boxes of "25 x X" as 14 real, distinctly
    # URLed lots) into one collapsible card instead of 14 near-identical ones.
    # A missing title is never grouped with another missing title - those are
    # unrelated items that just both failed extraction, not duplicates.
    buckets = defaultdict(list)
    for i in items:
        key = (i["id"], i["site_name"]) if i["title"] is None else (i["title"], i["site_name"])
        buckets[key].append(i)
    item_groups = []
    for rows in buckets.values():
        rows.sort(key=lambda r: (r["deal_score"] is None, -(r["deal_score"] or 0)))
        item_groups.append(
            {
                "title": rows[0]["title"],
                "site_name": rows[0]["site_name"],
                "count": len(rows),
                "lots": rows,  # NOT "items" - Jinja resolves dict.items (the builtin method) before a same-named key
                "best": rows[0],
            }
        )
    item_groups.sort(key=lambda g: (g["best"]["deal_score"] is None, -(g["best"]["deal_score"] or 0)))

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "items": items,
            "item_groups": item_groups,
            "categories": categories,
            "selected_category": category,
            "view": view,
            "threshold": DEAL_SCORE_THRESHOLD,
            "all_count": all_count,
            "deal_count": deal_count,
            "closed_count": closed_count,
            "usage": db.get_usage_summary(),
            "llm_provider": LLM_PROVIDER,
            "demo": DEMO_MODE,
            "show_images": SHOW_IMAGES,
        },
    )


@app.get("/keywords", response_class=HTMLResponse)
def keywords_page(request: Request, error: str | None = Query(default=None)):
    return templates.TemplateResponse(
        request,
        "keywords.html",
        {
            "groups": db.list_keyword_groups(),
            "error": error,
        },
    )


@app.post("/keywords/add", dependencies=[Depends(_same_origin)])
def keywords_add(label: str = Form(...), terms: str = Form(...)):
    label = label.strip()
    term_list = [t.strip() for t in terms.split(",") if t.strip()]
    if not label or not term_list:
        return RedirectResponse(
            "/keywords?error=Enter+a+category+name+and+at+least+one+keyword", status_code=303
        )
    db.add_keyword_category(label, term_list)
    return RedirectResponse("/keywords", status_code=303)


@app.post("/keywords/delete", dependencies=[Depends(_same_origin)])
def keywords_delete(label: str = Form(...)):
    db.delete_keyword_category(label)
    return RedirectResponse("/keywords", status_code=303)
