"""Scope the real neighbor context fetched after ranking."""

from mempalace import searcher


def test_real_query_neighbor_context_respects_wing_and_room(config, palace_path):
    from mempalace.palace import get_closets_collection, get_collection

    drawers = get_collection(palace_path, create=True)
    closets = get_closets_collection(palace_path, create=True)
    texts = ["decision alpha", "decision matched", "private wing neighbor", "private room neighbor"]
    metadata = [
        {"wing": "keep", "room": "notes", "source_file": "shared.txt", "chunk_index": 0},
        {"wing": "keep", "room": "notes", "source_file": "shared.txt", "chunk_index": 1},
        {"wing": "other", "room": "notes", "source_file": "shared.txt", "chunk_index": 2},
        {"wing": "keep", "room": "secret", "source_file": "shared.txt", "chunk_index": 3},
    ]
    drawers.add(ids=["a", "b", "c", "d"], documents=texts, metadatas=metadata)
    closets.add(
        ids=["summary"],
        documents=["decision matched"],
        metadatas=[{"wing": "keep", "room": "notes", "source_file": "shared.txt"}],
    )
    result = searcher.search_memories(
        "decision matched",
        palace_path,
        wing="keep",
        room="notes",
        n_results=2,
        max_distance=2.0,
        collection_name=config.collection_name,
    )
    assert "error" not in result
    assert {hit["drawer_id"] for hit in result["results"]} == {"a", "b"}
    assert any(hit.get("context") for hit in result["results"])
    for hit in result["results"]:
        assert hit["wing"] == "keep" and hit["room"] == "notes"
        assert "private" not in hit.get("context", "")
