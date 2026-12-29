"""
app.llm._extract_via_claude_code: extraction through the `claude` CLI instead of
the metered API. subprocess.run is replaced - no real `claude` process, no network.
"""
import json
import subprocess
from types import SimpleNamespace

from _helpers import bootstrap, Runner

bootstrap("auktions_scanner_test_claude_code_extraction.db")


def _fake_run(returncode=0, stdout="", stderr=""):
    def _run(*args, **kwargs):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
    return _run


def _count_by_type(summary, call_type):
    return next((row["n"] for row in summary["week_by_type"] if row["call_type"] == call_type), 0)


def _success_envelope(**fields):
    structured = {"title": "Antik egetraes bord", "currency": "kr", "current_bid": 500}
    structured.update(fields)
    return json.dumps({
        "is_error": False,
        "result": json.dumps(structured),
        "structured_output": structured,
        "usage": {"input_tokens": 10, "output_tokens": 40, "cache_read_input_tokens": 20000, "cache_creation_input_tokens": 0},
    })


def test_successful_extraction_reads_structured_output():
    from app import db, llm

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    subprocess.run = _fake_run(returncode=0, stdout=_success_envelope())
    before = db.get_usage_summary()

    result = llm._extract_via_claude_code("Antik egetraes bord, startbud 500 kr.")

    assert result == {"title": "Antik egetraes bord", "currency": "kr", "current_bid": 500}
    after = db.get_usage_summary()
    assert _count_by_type(after, "extract_cli") - _count_by_type(before, "extract_cli") == 1


def test_missing_structured_output_returns_none():
    from app import db, llm

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    envelope = json.dumps({"is_error": False, "result": "no schema field here"})
    subprocess.run = _fake_run(returncode=0, stdout=envelope)

    assert llm._extract_via_claude_code("some page text") is None


def test_generic_cli_failure_logged_as_failed_not_limited():
    from app import db, llm

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    subprocess.run = _fake_run(returncode=1, stdout="", stderr="network error: connection refused")
    before = db.get_usage_summary()

    assert llm._extract_via_claude_code("some page text") is None
    after = db.get_usage_summary()
    assert _count_by_type(after, "extract_cli_failed") - _count_by_type(before, "extract_cli_failed") == 1
    assert _count_by_type(after, "extract_cli_limited") == _count_by_type(before, "extract_cli_limited")


def test_quota_limit_error_logged_distinctly_not_as_generic_failure():
    from app import db, llm

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    subprocess.run = _fake_run(returncode=1, stdout="", stderr="Error: usage limit reached for this account, try again later")
    before = db.get_usage_summary()

    assert llm._extract_via_claude_code("some page text") is None
    after = db.get_usage_summary()
    assert _count_by_type(after, "extract_cli_limited") - _count_by_type(before, "extract_cli_limited") == 1
    assert _count_by_type(after, "extract_cli_failed") == _count_by_type(before, "extract_cli_failed")


def test_is_error_envelope_with_limit_text_treated_as_limited():
    from app import db, llm

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    envelope = json.dumps({"is_error": True, "result": "Claude usage limit reached", "usage": {}})
    subprocess.run = _fake_run(returncode=0, stdout=envelope)
    before = db.get_usage_summary()

    assert llm._extract_via_claude_code("some page text") is None
    after = db.get_usage_summary()
    assert _count_by_type(after, "extract_cli_limited") - _count_by_type(before, "extract_cli_limited") == 1


def test_timeout_treated_as_failure_not_a_crash():
    from app import db, llm

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="claude", timeout=60)

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    subprocess.run = _raise_timeout
    before = db.get_usage_summary()

    assert llm._extract_via_claude_code("some page text") is None
    after = db.get_usage_summary()
    assert _count_by_type(after, "extract_cli_failed") - _count_by_type(before, "extract_cli_failed") == 1


def test_per_cycle_cap_skips_without_calling_subprocess():
    from app import db, llm, paths

    def _boom(*args, **kwargs):
        raise AssertionError("subprocess.run should not be called once the per-cycle cap is hit")

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    llm._claude_code_calls_this_cycle = paths.CLAUDE_CODE_MAX_CALLS_PER_CYCLE
    subprocess.run = _boom

    assert llm._extract_via_claude_code("some page text") is None

    llm.reset_claude_code_cycle_budget()
    assert llm._claude_code_calls_this_cycle == 0


def test_extract_listing_fields_dispatches_on_provider_flag():
    from app import db, llm

    db.init_db()
    llm.reset_claude_code_cycle_budget()
    subprocess.run = _fake_run(returncode=0, stdout=_success_envelope(title="Dispatch check"))

    original_provider = llm.LLM_PROVIDER
    try:
        llm.LLM_PROVIDER = "claude_code_cli"
        result = llm.extract_listing_fields("irrelevant page text")
        assert result["title"] == "Dispatch check"
    finally:
        llm.LLM_PROVIDER = original_provider


def test_cli_never_gets_the_api_key_or_any_tools():
    import os
    from app import db, llm
    db.init_db()
    llm.reset_claude_code_cycle_budget()
    seen = {}

    def _run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return SimpleNamespace(returncode=0, stdout=_success_envelope(), stderr="")
    subprocess.run = _run
    os.environ["ANTHROPIC_API_KEY"] = "sk-test"
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "tok-test"
    try:
        llm._extract_via_claude_code("page text")
    finally:
        os.environ["ANTHROPIC_API_KEY"] = ""
        del os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    assert "ANTHROPIC_API_KEY" not in seen["env"] and seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-test"
    assert seen["cmd"][seen["cmd"].index("--tools") + 1] == "" and "bypassPermissions" not in seen["cmd"]


def test_thinking_is_off():
    from app import llm
    assert llm._cli_env()["MAX_THINKING_TOKENS"] == "0"


def test_24h_cap_counts_every_recent_call():
    from app import db, llm, paths
    db.init_db()
    llm.reset_claude_code_cycle_budget()
    calls = []

    def _run(*a, **kw):
        calls.append(1)
        return SimpleNamespace(returncode=0, stdout=_success_envelope(), stderr="")
    subprocess.run = _run
    original = paths.CLAUDE_CODE_MAX_CALLS_PER_24H
    with db.get_conn() as conn:
        conn.execute("DELETE FROM api_usage")
        conn.execute("INSERT INTO api_usage (called_at, call_type, model) VALUES (datetime('now', '-25 hours'), 'extract_cli', 'x')")
        conn.execute("INSERT INTO api_usage (call_type, model) VALUES ('extract_cli_failed', 'x')")
    paths.CLAUDE_CODE_MAX_CALLS_PER_24H = 3  # one is used by the failed call above, none by the old one
    try:
        results = [llm._extract_via_claude_code("x") for _ in range(4)]
        llm.reset_claude_code_cycle_budget()  # a new cycle must not lift the cap
        results.append(llm._extract_via_claude_code("x"))
    finally:
        paths.CLAUDE_CODE_MAX_CALLS_PER_24H = original
        llm.reset_claude_code_cycle_budget()
    assert len(calls) == 2 and [r is not None for r in results] == [True, True, False, False, False]


def test_24h_cap_also_stops_calls_that_keep_failing():
    """A failed call may have reached the provider, so it must count too."""
    from app import db, llm, paths
    db.init_db()
    calls = []

    def _timeout(*a, **kw):
        calls.append(1)
        raise subprocess.TimeoutExpired(cmd="claude", timeout=60)

    outcomes = [
        _timeout,
        lambda *a, **kw: calls.append(1) or SimpleNamespace(returncode=1, stdout="", stderr="network error"),
        lambda *a, **kw: calls.append(1) or SimpleNamespace(returncode=1, stdout="", stderr="usage limit reached"),
        lambda *a, **kw: calls.append(1) or SimpleNamespace(returncode=0, stdout="not json", stderr=""),
        lambda *a, **kw: calls.append(1) or SimpleNamespace(returncode=0, stdout="null", stderr=""),
        lambda *a, **kw: calls.append(1) or SimpleNamespace(returncode=0, stdout='{"usage": "none"}', stderr=""),
    ]
    with db.get_conn() as conn:
        conn.execute("DELETE FROM api_usage")
    original, paths.CLAUDE_CODE_MAX_CALLS_PER_24H = paths.CLAUDE_CODE_MAX_CALLS_PER_24H, len(outcomes)
    try:
        for run in outcomes * 2:
            llm.reset_claude_code_cycle_budget()  # as if each call was in a new cycle
            subprocess.run = run
            assert llm._extract_via_claude_code("x") is None
    finally:
        paths.CLAUDE_CODE_MAX_CALLS_PER_24H = original
        llm.reset_claude_code_cycle_budget()
    assert len(calls) == len(outcomes), f"{len(calls)} calls started with a cap of {len(outcomes)}"
    assert db.get_usage_summary()["total_calls"] == len(outcomes), "skipped calls must not be shown as calls"


def test_call_is_logged_before_it_starts():
    """So it counts even if the program is stopped while the CLI runs."""
    from app import db, llm
    db.init_db()
    llm.reset_claude_code_cycle_budget()

    def _count():
        return db.count_calls_last_24h(llm._CLI_CALL_TYPES)

    during, before = [], _count()
    subprocess.run = lambda *a, **kw: during.append(_count()) or SimpleNamespace(returncode=0, stdout=_success_envelope(), stderr="")
    llm._extract_via_claude_code("x")
    assert during == [before + 1] and _count() == before + 1, (before, during, _count())

    def _not_installed(*a, **kw):
        raise FileNotFoundError("claude")

    llm.reset_claude_code_cycle_budget()
    subprocess.run = _not_installed
    assert llm._extract_via_claude_code("x") is None
    assert _count() == before + 1, "nothing was started, so nothing counts"
    llm.reset_claude_code_cycle_budget()


def test_invented_utc_marker_is_removed_from_closing_time():
    from app import db, llm
    db.init_db()
    llm.reset_claude_code_cycle_budget()
    for raw, want in (("2027-01-10T19:02:00Z", "2027-01-10T19:02:00"), ("2027-01-10T19:02:00+00:00", "2027-01-10T19:02:00"),
                      ("2027-01-10T19:02", "2027-01-10T19:02"), (None, None)):
        subprocess.run = _fake_run(stdout=_success_envelope(closing_at=raw))
        assert llm._extract_via_claude_code("x")["closing_at"] == want


def test_usage_limit_stops_the_rest_of_the_cycle():
    from app import db, llm
    db.init_db()
    llm.reset_claude_code_cycle_budget()
    calls = []

    def _run(*a, **kw):
        calls.append(1)
        return SimpleNamespace(returncode=1, stdout="", stderr="usage limit reached")
    subprocess.run = _run
    for _ in range(3):
        assert llm._extract_via_claude_code("x") is None
    assert len(calls) == 1


def test_metered_api_is_never_used_with_the_cli_provider():
    from app import llm
    original, client = llm.LLM_PROVIDER, llm._client
    llm.LLM_PROVIDER, llm._client = "claude_code_cli", object()
    try:
        assert llm.estimate_value("x", None, None, 1) is None
        assert llm.discover_auction_houses([]) == []
        try:
            llm._require_client()
        except RuntimeError:
            pass
        else:
            raise AssertionError("metered client must be refused")
    finally:
        llm.LLM_PROVIDER, llm._client = original, client


if __name__ == "__main__":
    r = Runner()
    r.step("CLI never gets the API key or any tools", test_cli_never_gets_the_api_key_or_any_tools)
    r.step("thinking is off", test_thinking_is_off)
    r.step("24h cap counts every recent call", test_24h_cap_counts_every_recent_call)
    r.step("call is logged before it starts", test_call_is_logged_before_it_starts)
    r.step("24h cap also stops calls that keep failing", test_24h_cap_also_stops_calls_that_keep_failing)
    r.step("invented UTC marker is removed from closing time", test_invented_utc_marker_is_removed_from_closing_time)
    r.step("usage limit stops the rest of the cycle", test_usage_limit_stops_the_rest_of_the_cycle)
    r.step("metered API is never used with the CLI provider", test_metered_api_is_never_used_with_the_cli_provider)
    r.step("successful extraction reads structured_output", test_successful_extraction_reads_structured_output)
    r.step("missing structured_output returns None", test_missing_structured_output_returns_none)
    r.step("generic CLI failure logged as failed, not limited", test_generic_cli_failure_logged_as_failed_not_limited)
    r.step("quota-limit error logged distinctly", test_quota_limit_error_logged_distinctly_not_as_generic_failure)
    r.step("is_error envelope with limit text treated as limited", test_is_error_envelope_with_limit_text_treated_as_limited)
    r.step("timeout treated as failure, not a crash", test_timeout_treated_as_failure_not_a_crash)
    r.step("per-cycle cap skips without calling subprocess", test_per_cycle_cap_skips_without_calling_subprocess)
    r.step("extract_listing_fields dispatches on provider flag", test_extract_listing_fields_dispatches_on_provider_flag)
    r.finish()
