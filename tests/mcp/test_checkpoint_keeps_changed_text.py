"""mempalace_checkpoint files every item whose text is not already stored.

It used to skip an item that scored 0.9 or more against any drawer in the
palace, so a corrected date or port was never stored.
"""

import pytest
from _mcp_server_helpers import _patch_mcp_server

FACT = (
    "The staging hub for the storage team runs in the Frankfurt region, "
    "keeps nightly backups for thirty days and listens on port {port}."
)
OLD = FACT.format(port=8765)
NEW = FACT.format(port=8790)
# Seven chunks at the default chunk size.
LONG = "".join(f"Rule {i} keeps archive number {i * 7} for ninety days.\n" for i in range(120))


@pytest.fixture(params=["chroma", "sqlite_exact"])
def server(request, monkeypatch, config, kg):
    from mempalace import mcp_server

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", request.param)
    _patch_mcp_server(monkeypatch, config, kg)
    monkeypatch.setattr(mcp_server, "_collection_cache", None)
    # sqlite_exact opens read-only until this process holds the writer lease.
    acquired, reason = mcp_server._acquire_mcp_writer_lock()
    assert acquired, reason
    yield mcp_server
    mcp_server.tool_reconnect()


def _save(server, content, wing="infra", room="decisions", **kwargs):
    result = server.tool_checkpoint(
        items=[{"wing": wing, "room": room, "content": content}], **kwargs
    )
    assert result["errors"] == []
    return result


def _stored(server, wing="infra"):
    listed = server.tool_list_drawers(wing=wing)["drawers"]
    return sorted(server.tool_get_drawer(d["drawer_id"])["content"] for d in listed)


def test_a_changed_fact_is_stored_and_names_the_similar_drawer(server):
    old_id = _save(server, OLD)["added"][0]["drawer_id"]

    result = _save(server, NEW)

    assert result["duplicates"] == []
    assert [m["id"] for m in result["added"][0]["similar"]] == [old_id]
    assert _stored(server) == sorted([OLD, NEW])


def test_the_same_text_is_stored_for_a_second_wing_or_room(server):
    _save(server, OLD)

    assert len(_save(server, OLD, wing="billing")["added"]) == 1
    assert len(_save(server, OLD, room="backend")["added"]) == 1
    assert _stored(server, "billing") == [OLD]
    assert _stored(server, "infra") == [OLD, OLD]


def test_the_same_text_again_is_a_duplicate(server):
    for wing, text in (("single", OLD), ("chunked", LONG)):
        drawer_id = _save(server, text, wing)["added"][0]["drawer_id"]
        for again in (text, text.replace("\n", "\r\n") + " \n\n"):
            # Every drawer is a candidate here, so the text alone decides.
            result = _save(server, again, wing, dedup_threshold=0.0)

            assert result["added"] == []
            assert [d["drawer_id"] for d in result["duplicates"]] == [drawer_id]
        assert _stored(server, wing) == [text]


def test_text_that_only_looks_the_same_is_stored(server):
    yaml = "cache:\n  enabled: true\n  ttl: 5"
    for wing, old, new in (
        ("new_ending", LONG, LONG + "Rule 120 was withdrawn."),
        ("first_chunk_only", LONG, LONG[:800]),
        ("indentation", yaml, yaml.replace("  ttl", "ttl")),
    ):
        _save(server, old, wing)

        result = _save(server, new, wing, dedup_threshold=0.0)

        assert result["duplicates"] == [], wing
        assert _stored(server, wing) == sorted([old, new])


def test_an_exact_repeat_is_found_without_the_similarity_check(server, monkeypatch):
    drawer_id = _save(server, LONG)["added"][0]["drawer_id"]
    monkeypatch.setattr(
        server, "tool_check_duplicate", lambda *a, **k: {"error": "Duplicate check failed"}
    )

    result = _save(server, LONG)

    assert result["added"] == []
    assert result["duplicates"] == [{"room": "decisions", "drawer_id": drawer_id, "matches": []}]


def test_a_fact_that_changes_back_is_stored_again(server):
    """The edited drawer keeps the id made from its first text. That id must
    neither pass for the first text nor be overwritten with it."""
    for wing, first, edited in (
        ("short", OLD, NEW),
        ("grown", OLD, LONG),
        ("shrunk", LONG, NEW),
        ("fewer_chunks", LONG, LONG[:2000]),
    ):
        drawer_id = _save(server, first, wing)["added"][0]["drawer_id"]
        assert server.tool_update_drawer(drawer_id, content=edited)["success"]

        assert len(_save(server, first, wing)["added"]) == 1, wing
        assert len(_save(server, first, wing)["duplicates"]) == 1, wing

        assert server.tool_get_drawer(drawer_id)["content"] == edited
        assert _stored(server, wing) == sorted([first, edited])


def test_a_moved_drawer_does_not_pass_for_one_in_its_old_wing(server):
    drawer_id = _save(server, OLD)["added"][0]["drawer_id"]
    assert server.tool_update_drawer(drawer_id, wing="archive")["success"]

    assert len(_save(server, OLD)["added"]) == 1

    assert _stored(server, "infra") == [OLD]
    assert _stored(server, "archive") == [OLD]
