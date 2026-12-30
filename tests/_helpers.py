"""
Shared setup and step runner for tests/test_*.py. Each test file is a script
that runs in its own process (see run_all.py), because the tests replace
functions in the app and the settings are read once at import.

IMPORTANT: call bootstrap() before the first "from app import ...". Otherwise
python-dotenv loads a real .env, and a test can send a real e-mail or pick up
the wrong switches. An early version of these tests did exactly that.
"""
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

PROJECT = str(Path(__file__).resolve().parent.parent)


def bootstrap(db_name: str, valuation_enabled: str = "true", provider: str = "anthropic_api") -> str:
    """Put the project root on sys.path, and pin every variable a real .env could
    leak into a test. Deletes an old copy of the test's own database (incl.
    -wal/-shm), so every run starts clean. An empty value counts as "not set"."""
    sys.path.insert(0, PROJECT)
    os.chdir(PROJECT)

    db_path = str(Path(tempfile.gettempdir()) / db_name)
    os.environ["DB_PATH"] = db_path
    os.environ["ANTHROPIC_API_KEY"] = ""
    os.environ["LLM_PROVIDER"] = provider
    os.environ["SMTP_HOST"] = ""
    os.environ["ALERT_EMAIL_TO"] = ""
    os.environ["VALUATION_ENABLED"] = valuation_enabled
    os.environ["DASHBOARD_HOSTS"] = "testserver"  # the host name FastAPI's TestClient uses
    for name in ("DISCOVERY_ENABLED", "DEMO_MODE", "SHOW_IMAGES", "DEAL_SCORE_THRESHOLD", "BUYER_PREMIUM_PERCENT",
                 "CLAUDE_EXTRACT_MODEL", "CLAUDE_VALUE_MODEL"):
        os.environ[name] = ""

    for suffix in ("", "-wal", "-shm"):
        p = Path(db_path + suffix)
        if p.exists():
            p.unlink()

    return db_path


def _snapshot() -> list:
    """Every function in the modules the tests replace things in."""
    import requests

    from app import crawler, db, fetch, llm, matching, notifier

    modules = (crawler, db, fetch, llm, matching, notifier, requests, subprocess)
    return [(m, name, value) for m in modules for name, value in vars(m).items() if callable(value)]


class Runner:
    """Prints OK/FAIL per test function, and exits with code 1 if any failed.

    Functions a test replaced are put back after it. Without that, a stub from
    one test stayed in place for the next ones, and a test of the replaced
    function passed without running any of it (found 2026-12-29)."""

    def __init__(self):
        self.failures: list[str] = []

    def step(self, name: str, fn) -> None:
        print(f"\n=== {name} ===")
        before = _snapshot()
        try:
            fn()
            print(f"OK: {name}")
        except Exception:
            print(f"FAIL: {name}")
            traceback.print_exc()
            self.failures.append(name)
        finally:
            for module, attribute, value in before:
                setattr(module, attribute, value)

    def finish(self) -> None:
        print("\n\n=== SUMMARY ===")
        if self.failures:
            print("FAILURES:", self.failures)
            sys.exit(1)
        print("ALL PASSED")
