"""
app/demo.py: the dashboard shows the made-up auctions, says that they are made
up, and keeps the language model off.
"""
import os
import tempfile
from pathlib import Path

from _helpers import PROJECT, bootstrap, Runner

bootstrap("auktions_scanner_test_demo.db")
os.environ["DEMO_DB_PATH"] = str(Path(tempfile.gettempdir()) / "auktions_scanner_test_demo.db")

from app import demo  # noqa: E402 - sets DB_PATH, LLM_PROVIDER etc. before the settings are read


def test_demo_dashboard():
    from fastapi.testclient import TestClient

    own_database = Path(PROJECT) / "data" / "demo.db"
    before = own_database.stat().st_mtime_ns if own_database.exists() else None
    count = demo.seed()
    assert demo.seed() == count  # a second run starts over instead of adding

    from app import config
    from app.web.app import app

    assert config.LLM_PROVIDER == "off" and config.DB_PATH == str(demo.DEMO_DB)
    after = own_database.stat().st_mtime_ns if own_database.exists() else None
    assert before == after, "the test must not touch the user's own demo database"
    client = TestClient(app)
    page = client.get("/").text
    assert "every auction, price and valuation on this page is made up" in page
    assert f"All auctions ({count - 1})" in page and "Closed (1)" in page
    assert "3D printer, Demo Model A" in page and "3.12x" in page  # 1500 / (400 * 1.20)
    assert "Rundsav" in client.get("/?view=closed").text and "Rundsav" not in page


if __name__ == "__main__":
    r = Runner()
    r.step("demo dashboard shows made-up auctions", test_demo_dashboard)
    r.finish()
