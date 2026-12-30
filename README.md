# Auction scanner

Finds items on auction sites that match a watch list, estimates what they are worth, and shows the ones that look cheap. Most of the work went into keeping the cost of the language model under control.

This is a cleaned copy of a private project. The list of real auction houses, my own watch list, the server scripts and all collected data are left out. The example data is made up.

![Dashboard with made-up auctions](docs/demo.png)

## Problem

Danish auction houses each have their own website, and checking them all by hand takes time. A language model can read their pages without a hand-written parser for each site. But if it reads every page every half hour, you pay for the same answers again and again.

## Solution

Free checks run first. A model is only used on what is left.

```mermaid
flowchart TD
    A[Auction site pages] --> B{Link text matches<br/>the watch list?}
    B -- no --> X[Skip, free]
    B -- yes --> C{Page changed<br/>since last visit?}
    C -- no --> D[Keep stored fields, free]
    C -- yes --> E[Small model reads title,<br/>bid, closing time]
    E --> F[(SQLite)]
    D --> F
    F --> G{Valued before?}
    G -- no --> H[Larger model with web search<br/>estimates the value and keeps it]
    H --> F
    F --> I[Score = value / bid incl. buyer's premium]
    I --> J[Dashboard]
    I --> K[E-mail if the score is high]
```

- **Two models.** A small one reads fields from a page, a larger one estimates the value. Both names are settings (`CLAUDE_EXTRACT_MODEL`, `CLAUDE_VALUE_MODEL`).
- **Answered calls are logged** with their tokens. For the metered API, the dashboard also shows the estimated price.
- **No model when it isn't needed.** For a site with a JSON API, the program reads the fields directly. New items from there get no valuation and no score.
- **Off by default.** `LLM_PROVIDER=off` stops all three kinds of model call: field extraction, valuation and the search for new auction houses. Valuation and discovery also need their own switch, and a site that discovery suggests is not visited until it has been added to `config.yaml`.

### The cost bug that survived its first fix

The program skips a page when its text is the same as last time. In August 2026, one site kept costing money anyway:

1. The page had a countdown in seconds, so the text was new on every visit. The fix was to remove countdowns before comparing.
2. A scheduled check two full rounds later showed that the fix had not worked. The cost was still flat at about $0.50 per hour. The page also had "featured" and "newest" blocks that showed different items on every visit.
3. Two of those blocks are now removed before comparing. A test against real pages showed that at least one more was still there, and it was not found. So an emergency brake was added: on that site, a known item is never read again. That stops the repeated calls for known items, and the price is that their bids go stale.

The lesson was to check the trend over several rounds before calling a fix done. The numbers come from the commit messages in the private repository, which has no measurement of the cost after step 3. The bug is now a test: `test_unchanged_page_is_not_paid_for_again`.

### Extraction on a subscription

`LLM_PROVIDER=claude_code_cli` runs the extraction through the `claude` command-line tool on a Claude subscription. `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` are removed from its environment, so it cannot use an API key from `.env`. What the calls cost depends on the account the tool is logged in to. The program does not know that, so the dashboard shows them as "cost not tracked". The model gets no tools, because the text on an auction page is untrusted. It stops at 50 calls per round and 200 per 24 hours, failed calls included.

Thinking is turned off there. On 15 real pages, with two runs each way, the average output fell from 1,596 to 298 tokens, and title and bid were identical in all 60 answers. The pages are not included here.

## How to run

Requires Python 3.12. The demo needs no keys, and it contacts no website:

```
python -m venv .venv
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt
python -m app.demo
```

Open http://127.0.0.1:8000.

To use it for real:

1. Add a site to `config.yaml`. The only one there is made up and disabled. **Read the site's robots.txt and terms first**, and ask for permission if they restrict automated access or reuse. Git tracks `config.yaml`, so your sites and watch list go along if you push the repository.
2. Copy `.env.example` to `.env` and choose an `LLM_PROVIDER`. `anthropic_api` costs money per call.
3. Start the worker with `python -m app.main` and the dashboard with `uvicorn app.web.app:app`, or start both with `docker compose up --build` (needs Docker Compose 2.24.0 or later).

For `claude_code_cli` in Docker, set `INSTALL_CLAUDE_CLI=true` in `.env` and put `CLAUDE_CODE_OAUTH_TOKEN` in `.env.claude-code` before you start it.

## How it is tested

```
python tests/run_all.py
```

Result on 30 December 2026 (Python 3.12, Windows and Linux): 110 passed, 0 failed. GitHub Actions runs the tests and builds the demo database on both systems for every change. The tests use made-up pages, and every model call is replaced by a stub. They cover matching, change detection, cost arithmetic, call limits, alerts, date handling, untrusted links and the dashboard. They also check that nothing is called with the default settings, even when an API key is present.

While preparing this copy, one old test turned out to pass without running the code it was meant to check, because an earlier test had replaced that function. The test runner now puts replaced functions back after each test.

Not tested in this copy: real model calls, real auction sites, sending e-mail, and building the Docker image.

## Known limitations

- **The valuations have not been checked against real sale prices.** Use them to sort the list, not to decide a bid.
- `VALUATION_ENABLED=false` only stops valuation. Field extraction continues until `LLM_PROVIDER=off`.
- With the model off, new matches on ordinary sites are written to the log but not read or stored. Items that are already stored are still fetched to see if they changed.
- A countdown is recognised by its units ("2 dage 3 timer") or by a word such as "tilbage" in front of it. A page that only shows "01:23:45" is read by the model on every visit.
- An item is valued once. If the number of units changes, the value follows. If only the description changes, the old value stays.
- Closed items are not valued. A valuation that fails is tried again after 24 hours, or when the worker restarts. Each try can cost money.
- An item without a closing time counts as closed when the crawler has not seen it for 7 days.
- Pictures are off. With `SHOW_IMAGES=true`, your browser loads them from the addresses found on the auction pages, so their owners can see your IP address and when you look.
- When a known page can no longer be read, the item keeps its last bid on the dashboard, but it gives no alert. That does not hold for a site with `extract_once`, because its known items are never read again.
- A metered call that times out is not in the log, but it may still be billed.
- The metered API has no spending cap in the program. Set one in the Anthropic Console.
- The cost estimate uses a price table in the code (`app/llm.py`). For a model that is not in the table, the tokens are counted as $0, with a warning in the log, and only its web searches get a price.
- The program does not read robots.txt. That check is yours.
- Pages that need JavaScript or a login are not read.
- Keywords match whole words only. "stol" (chair) does not find "stole" or "kontorstol".
- The prompts are in Danish and times are read as Danish time, because the program was written for Danish sites.
- The dashboard has no login. Docker Compose only opens it on your own machine, and it refuses changes sent from other websites.
- The crawler does not send requests to local addresses, so it cannot read a site on your own network. The check comes after the connection is opened: a link can still make it knock on a local port, but nothing is sent. It also ignores proxy settings.

## How it was made

AI coding agents wrote most of the code. I set the requirements, chose between solutions, tested and approved.

## License

MIT, see [LICENSE](LICENSE).
