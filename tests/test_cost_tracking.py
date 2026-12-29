"""
Cost tracking: the dollar arithmetic in app.llm._record_usage, and that app.db
stores and adds it up correctly. Local SQLite only, no real model call.
"""
from types import SimpleNamespace

from _helpers import bootstrap, Runner

bootstrap("auktions_scanner_test_cost_tracking.db")


def _fake_response(input_tokens=0, output_tokens=0, cache_read=0, cache_write=0, web_searches=0):
    usage = SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_write,
        server_tool_use=SimpleNamespace(web_search_requests=web_searches) if web_searches else None,
    )
    return SimpleNamespace(usage=usage)


def test_record_usage_haiku_token_only():
    from app import db, llm

    db.init_db()
    before = db.get_usage_summary()
    resp = _fake_response(input_tokens=3000, output_tokens=200)
    llm._record_usage("extract", "claude-haiku-4-5", resp)

    after = db.get_usage_summary()
    # 3000 * $1/1e6 + 200 * $5/1e6 = 0.003 + 0.001 = 0.004
    assert abs((after["today_cost"] - before["today_cost"]) - 0.004) < 1e-9
    assert after["today_calls"] - before["today_calls"] == 1


def test_record_usage_includes_web_search_cost():
    from app import db, llm

    db.init_db()
    before = db.get_usage_summary()
    resp = _fake_response(input_tokens=1000, output_tokens=500, web_searches=2)
    llm._record_usage("value", "claude-sonnet-5", resp)

    after = db.get_usage_summary()
    # tokens: 1000*$2/1e6 + 500*$10/1e6 = 0.002 + 0.005 = 0.007
    # + 2 searches * $0.01 = 0.02  -> total 0.027
    assert abs((after["today_cost"] - before["today_cost"]) - 0.027) < 1e-9


def test_record_usage_cache_tokens_priced_correctly():
    from app import db, llm

    db.init_db()
    before = db.get_usage_summary()
    resp = _fake_response(input_tokens=0, output_tokens=0, cache_read=10_000, cache_write=10_000)
    llm._record_usage("extract", "claude-haiku-4-5", resp)

    after = db.get_usage_summary()
    # cache read: 10000 * $1/1e6 * 0.1 = 0.001 ; cache write: 10000 * $1/1e6 * 1.25 = 0.0125
    assert abs((after["today_cost"] - before["today_cost"]) - 0.0135) < 1e-9


def test_record_usage_unknown_model_logs_zero_cost_but_does_not_crash():
    from app import db, llm

    db.init_db()
    before = db.get_usage_summary()
    resp = _fake_response(input_tokens=1000, output_tokens=1000)
    llm._record_usage("extract", "some-future-model", resp)

    after = db.get_usage_summary()
    assert after["today_calls"] - before["today_calls"] == 1
    assert after["today_cost"] == before["today_cost"]


def test_record_usage_never_raises_on_malformed_response():
    from app import llm

    llm._record_usage("extract", "claude-haiku-4-5", None)
    llm._record_usage("extract", "claude-haiku-4-5", SimpleNamespace())


def test_usage_summary_breaks_down_by_call_type():
    from app import db, llm

    db.init_db()
    llm._record_usage("extract", "claude-haiku-4-5", _fake_response(input_tokens=1000))
    llm._record_usage("value", "claude-sonnet-5", _fake_response(input_tokens=1000, web_searches=1))

    summary = db.get_usage_summary()
    types = {row["call_type"] for row in summary["week_by_type"]}
    assert {"extract", "value"} <= types


if __name__ == "__main__":
    r = Runner()
    r.step("record_usage: haiku token-only cost", test_record_usage_haiku_token_only)
    r.step("record_usage: web search cost included", test_record_usage_includes_web_search_cost)
    r.step("record_usage: cache read/write priced correctly", test_record_usage_cache_tokens_priced_correctly)
    r.step("record_usage: unknown model -> zero cost, no crash", test_record_usage_unknown_model_logs_zero_cost_but_does_not_crash)
    r.step("record_usage: never raises on malformed response", test_record_usage_never_raises_on_malformed_response)
    r.step("usage summary: breakdown by call_type", test_usage_summary_breaks_down_by_call_type)
    r.finish()
