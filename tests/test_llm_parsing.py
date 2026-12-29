"""
app.llm._extract_json_block: the model sometimes answers with a JSON LIST (several
items on one page) instead of the single object it was asked for. That used to
fail the whole page. Pure logic: no network, database or model call.
"""
from _helpers import bootstrap, Runner

bootstrap("auktions_scanner_test_llm_parsing.db")


def test_plain_object():
    from app.llm import _extract_json_block

    assert _extract_json_block('{"title": "Foo", "current_bid": 50}') == {"title": "Foo", "current_bid": 50}


def test_fenced_object():
    from app.llm import _extract_json_block

    text = '```json\n{"title": "Foo"}\n```'
    assert _extract_json_block(text) == {"title": "Foo"}


def test_array_of_objects_uses_first():
    """The exact production case: Claude answers with a JSON array instead of
    a single object for a multi-item detail page."""
    from app.llm import _extract_json_block

    text = '```json\n[{"title": "Item A"}, {"title": "Item B"}]\n```'
    assert _extract_json_block(text) == {"title": "Item A"}


def test_bare_array_without_fence():
    from app.llm import _extract_json_block

    assert _extract_json_block('[{"title": "Only item"}]') == {"title": "Only item"}


def test_prose_around_object_still_recovered():
    from app.llm import _extract_json_block

    text = 'Her er resultatet:\n{"title": "Foo", "current_bid": 10}\nHaab det hjaelper.'
    assert _extract_json_block(text) == {"title": "Foo", "current_bid": 10}


def test_garbage_returns_none():
    from app.llm import _extract_json_block

    assert _extract_json_block("dette er slet ikke json") is None
    assert _extract_json_block("[]") is None  # empty array - nothing usable
    assert _extract_json_block("[1, 2, 3]") is None  # array of non-dicts


if __name__ == "__main__":
    r = Runner()
    r.step("plain object", test_plain_object)
    r.step("fenced object", test_fenced_object)
    r.step("array of objects uses first", test_array_of_objects_uses_first)
    r.step("bare array without fence", test_bare_array_without_fence)
    r.step("prose around object still recovered", test_prose_around_object_still_recovered)
    r.step("garbage returns None", test_garbage_returns_none)
    r.finish()
