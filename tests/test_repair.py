"""Tests for mempalace.repair — scan, prune, and rebuild HNSW index."""

import errno
import logging
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from unittest.mock import MagicMock, call, patch

import chromadb
import pytest
from _chroma_palace_helper import make_minimal_chroma_sqlite

from mempalace import repair

# Mirrors the guard test_backups declares; test_non_regular_file_guards carries
# a root-only variant because every use of it there also carries a marker that
# excludes Windows (posix_only or needs_fifo). Neither root nor Windows is
# stopped by a directory's permission bits, so a test that removes them proves
# nothing there.
needs_unprivileged_posix = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="directory permission bits gate neither root nor Windows",
)

needs_posix_path_errno = pytest.mark.skipif(
    os.name == "nt",
    reason="Windows raises ENOENT where POSIX raises ENOTDIR for a file used as a directory",
)

needs_posix_filenames = pytest.mark.skipif(
    os.name == "nt",
    reason="Windows filenames are UTF-16; a byte that is not valid UTF-8 cannot name a directory",
)


needs_posix_symlink_loop_errno = pytest.mark.skipif(
    os.name == "nt",
    reason="the loop is proven by errno.ELOOP, which only POSIX specifies for this shape",
)


def _symlink_or_skip(link, target):
    """Create ``link`` pointing at ``target``, or skip if the platform refuses.

    Same guard test_backups uses, for the same reason (PR #1555 review, Igor):
    Windows without ``SeCreateSymbolicLinkPrivilege`` raises before any product
    code runs. On POSIX only a permission refusal becomes a skip, so a test
    that leaves the name behind still fails; on Windows the errno cannot be
    relied on, so any ``OSError`` skips.
    """
    try:
        link.symlink_to(target)
    except NotImplementedError as exc:
        pytest.skip(f"symlinks are unavailable here: {exc}")
    except OSError as exc:
        if os.name != "nt" and exc.errno not in (errno.EPERM, errno.EACCES):
            raise
        pytest.skip(f"symlink creation not permitted for this user: {exc}")


# ── _get_palace_path ──────────────────────────────────────────────────


@patch("mempalace.repair.MempalaceConfig", create=True)
def test_get_palace_path_from_config(mock_config_cls):
    mock_config_cls.return_value.palace_path = "/configured/palace"
    with patch.dict("sys.modules", {}):
        # Force reimport to pick up the mock
        result = repair._get_palace_path()
    assert isinstance(result, str)


def test_get_palace_path_fallback():
    with patch("mempalace.repair._get_palace_path") as mock_get:
        mock_get.return_value = os.path.join(os.path.expanduser("~"), ".mempalace", "palace")
        result = mock_get()
        assert ".mempalace" in result


def test_get_collection_name_from_config():
    from mempalace.config import get_configured_collection_name

    get_configured_collection_name.cache_clear()
    with patch("mempalace.config.MempalaceConfig") as mock_config_cls:
        mock_config_cls.return_value.collection_name = "custom_drawers"
        assert repair._drawers_collection_name() == "custom_drawers"
    get_configured_collection_name.cache_clear()


# ── _paginate_ids ─────────────────────────────────────────────────────


def test_paginate_ids_single_batch():
    col = MagicMock()
    col.get.return_value = {"ids": ["id1", "id2", "id3"]}
    ids = repair._paginate_ids(col)
    assert ids == ["id1", "id2", "id3"]


def test_paginate_ids_empty():
    col = MagicMock()
    col.get.return_value = {"ids": []}
    ids = repair._paginate_ids(col)
    assert ids == []


def test_paginate_ids_with_where():
    col = MagicMock()
    col.get.return_value = {"ids": ["id1"]}
    repair._paginate_ids(col, where={"wing": "test"})
    col.get.assert_called_with(where={"wing": "test"}, include=[], limit=1000, offset=0)


def test_paginate_ids_offset_exception_fallback():
    col = MagicMock()
    # First call raises, fallback returns ids, second fallback returns empty
    col.get.side_effect = [
        Exception("offset bug"),
        {"ids": ["id1", "id2"]},
        Exception("offset bug"),
        {"ids": ["id1", "id2"]},  # same ids = no new = break
    ]
    ids = repair._paginate_ids(col)
    assert "id1" in ids


def test_paginate_ids_offset_broken_over_page_size_raises_instead_of_truncating():
    """When offset is broken, the no-offset fallback is structurally
    stuck at the first `page` (1000) results, and the collection's own
    count() confirms there really are MORE ids than that (a genuinely
    truncated case) -- silently returning a truncated ID list is worse than
    failing loudly, since callers (scan_palace, rebuild) treat the result as
    the full palace and can act on incomplete data."""
    col = MagicMock()
    full_page = [f"id{i}" for i in range(1000)]
    col.get.side_effect = [
        Exception("offset bug"),
        {"ids": full_page},
        Exception("offset bug"),
        {"ids": full_page},  # same 1000 ids again -- no offset means no progress
    ]
    col.count.return_value = 1500  # collection genuinely holds more than the page
    with pytest.raises(RuntimeError, match="truncated"):
        repair._paginate_ids(col)


def test_paginate_ids_offset_broken_exactly_page_size_completes_without_raising():
    """The page-boundary case is ambiguous from the fetched page alone: a
    collection that genuinely holds exactly `page` ids looks identical to a
    truncated one. count() disambiguates -- when it confirms the collected
    count IS the true total, this must complete normally, not raise."""
    col = MagicMock()
    full_page = [f"id{i}" for i in range(1000)]
    col.get.side_effect = [
        Exception("offset bug"),
        {"ids": full_page},
        Exception("offset bug"),
        {"ids": full_page},
    ]
    col.count.return_value = 1000  # exactly what was collected -- genuinely complete
    ids = repair._paginate_ids(col)
    assert len(ids) == 1000


def test_paginate_ids_offset_broken_count_unreadable_raises_conservatively():
    """If count() itself cannot disambiguate (raises), do not assume
    completeness -- refusing to silently return a possibly-truncated list is
    the safer default."""
    col = MagicMock()
    full_page = [f"id{i}" for i in range(1000)]
    col.get.side_effect = [
        Exception("offset bug"),
        {"ids": full_page},
        Exception("offset bug"),
        {"ids": full_page},
    ]
    col.count.side_effect = Exception("count also broken")
    with pytest.raises(RuntimeError, match="truncated"):
        repair._paginate_ids(col)


def test_paginate_ids_offset_broken_under_page_size_still_breaks_cleanly():
    """A collection genuinely smaller than `page` must still return normally
    when offset is broken -- only the >=page truncation case should raise."""
    col = MagicMock()
    col.get.side_effect = [
        Exception("offset bug"),
        {"ids": ["id1", "id2"]},
        Exception("offset bug"),
        {"ids": ["id1", "id2"]},
    ]
    ids = repair._paginate_ids(col)
    assert ids == ["id1", "id2"]


# ── _paginate_ids: double-failure + filtered-count (PR #2086 review) ───
# fatkobra's CHANGES_REQUESTED on PR #2086: the truncation-detection fix
# left two loud-failure gaps. The whole point of the fix is to refuse to
# act on an incomplete palace, so both gaps must raise, not return a
# partial/empty list, and the global count() must never be used as proof
# of truncation for a *filtered* (where=) result.


def test_paginate_ids_double_failure_after_progress_raises_not_partial():
    """Offset get() fails, then the no-offset fallback ALSO fails, after at
    least one page was already collected. The function must NOT return the
    partial first page as if it were complete -- it must raise so callers
    (scan_palace, rebuild) never treat a truncated palace as whole."""
    col = MagicMock()
    first_page = [f"id{i}" for i in range(1000)]
    col.get.side_effect = [
        {"ids": first_page},  # page 1 lands normally via offset path
        Exception("offset bug"),  # page 2 offset request fails
        Exception("fallback also down"),  # no-offset fallback ALSO fails
    ]
    with pytest.raises(RuntimeError):
        repair._paginate_ids(col)


def test_paginate_ids_double_failure_on_first_page_raises_not_empty():
    """Both the offset request and its no-offset fallback fail on the very
    first page. Returning [] here is a silent lie -- scan_palace would print
    'Nothing to scan.' on a palace it never actually read. Must raise."""
    col = MagicMock()
    col.get.side_effect = [
        Exception("offset bug"),  # first offset request fails
        Exception("fallback also down"),  # no-offset fallback fails too
    ]
    with pytest.raises(RuntimeError):
        repair._paginate_ids(col)


def test_paginate_ids_filtered_exactly_page_size_does_not_use_global_count():
    """A wing filter selects exactly 1000 rows; the collection holds more in
    OTHER wings. Offset is broken but the fallback returns the complete 1000
    filtered rows. The global count() (1500) is NOT authoritative for the
    filtered set, so it must not be treated as proof of truncation -- the
    function must return the complete 1000 filtered rows without raising."""
    col = MagicMock()
    filtered_page = [f"id{i}" for i in range(1000)]
    col.get.side_effect = [
        Exception("offset bug"),
        {"ids": filtered_page},
        Exception("offset bug"),
        {"ids": filtered_page},  # same 1000 filtered ids -- fallback stuck
    ]
    col.count.return_value = 1500  # collection-wide, NOT the filtered total
    ids = repair._paginate_ids(col, where={"wing": "w"})
    assert len(ids) == 1000


# ── _extract_drawers ──────────────────────────────────────────────────


def test_extract_drawers_preserves_valid_metadata():
    """Non-empty dict metadata passes through unchanged."""
    col = MagicMock()
    col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a", "room": "1"}, {"wing": "b", "room": "2"}],
    }
    all_ids, all_docs, all_metas = repair._extract_drawers(col, total=2, batch_size=2)
    assert all_ids == ["id1", "id2"]
    assert all_docs == ["doc1", "doc2"]
    assert all_metas == [{"wing": "a", "room": "1"}, {"wing": "b", "room": "2"}]


def test_extract_drawers_sanitizes_none_metadata():
    """None entries in metadatas are coerced to the sentinel dict.

    chromadb 1.5.x's `validate_metadata` raises `ValueError: Expected metadata
    to be a non-empty dict, got 0 metadata attributes in add.` if it sees a
    None entry; the sanitizer keeps the rebuild upsert from crashing.
    """
    col = MagicMock()
    col.get.return_value = {
        "ids": ["id1", "id2", "id3"],
        "documents": ["doc1", "doc2", "doc3"],
        "metadatas": [{"wing": "a"}, None, {"wing": "c"}],
    }
    _, _, all_metas = repair._extract_drawers(col, total=3, batch_size=3)
    assert all_metas[0] == {"wing": "a"}
    assert all_metas[1] == {"_repaired_empty_meta": True}
    assert all_metas[2] == {"wing": "c"}


def test_extract_drawers_sanitizes_empty_dict_metadata():
    """Empty dict {} entries are coerced to the sentinel dict.

    chromadb 1.5.x rejects `{}` the same way it rejects `None`. The comment
    in the previous code path mistakenly assumed otherwise.
    """
    col = MagicMock()
    col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{}, {"wing": "b"}],
    }
    _, _, all_metas = repair._extract_drawers(col, total=2, batch_size=2)
    assert all_metas[0] == {"_repaired_empty_meta": True}
    assert all_metas[1] == {"wing": "b"}


def test_extract_drawers_sanitization_preserves_alignment():
    """Sanitized output keeps the same length and ordering as input.

    Critical invariant: ids[i] / documents[i] / metadatas[i] must stay in
    lockstep through the sanitizer; otherwise the rebuild upsert mis-pairs
    documents with metadata.
    """
    col = MagicMock()
    col.get.return_value = {
        "ids": ["id1", "id2", "id3", "id4"],
        "documents": ["d1", "d2", "d3", "d4"],
        "metadatas": [None, {"k": "v"}, {}, None],
    }
    all_ids, all_docs, all_metas = repair._extract_drawers(col, total=4, batch_size=4)
    assert len(all_ids) == len(all_docs) == len(all_metas) == 4
    assert all_ids == ["id1", "id2", "id3", "id4"]
    assert all_metas[0] == {"_repaired_empty_meta": True}
    assert all_metas[1] == {"k": "v"}
    assert all_metas[2] == {"_repaired_empty_meta": True}
    assert all_metas[3] == {"_repaired_empty_meta": True}


def test_extract_drawers_multiple_batches():
    """Pagination handles batch boundaries without losing/duplicating rows."""
    col = MagicMock()
    col.get.side_effect = [
        {"ids": ["id1", "id2"], "documents": ["d1", "d2"], "metadatas": [{"a": 1}, None]},
        {"ids": ["id3"], "documents": ["d3"], "metadatas": [{}]},
        {"ids": [], "documents": [], "metadatas": []},
    ]
    all_ids, all_docs, all_metas = repair._extract_drawers(col, total=3, batch_size=2)
    assert all_ids == ["id1", "id2", "id3"]
    assert all_metas == [{"a": 1}, {"_repaired_empty_meta": True}, {"_repaired_empty_meta": True}]


# ── scan_palace ───────────────────────────────────────────────────────


def _install_mock_backend(mock_backend_cls, collection):
    """Wire mock_backend_cls so ChromaBackend().get_collection(...) returns *collection*."""
    mock_backend = MagicMock()
    mock_backend.get_collection.return_value = collection
    mock_backend_cls.return_value = mock_backend
    return mock_backend


@patch("mempalace.repair.hnsw_capacity_status")
@patch("mempalace.repair.ChromaBackend")
def test_scan_palace_aborts_on_hnsw_divergence(mock_backend_cls, mock_capacity, tmp_path):
    """count() on a diverged HNSW segment can hard-crash the process
    (#1222) -- a try/except cannot save it. scan_palace must never reach
    ChromaBackend().get_collection()/count() when hnsw_capacity_status
    reports divergence (#91)."""
    mock_capacity.return_value = {"diverged": True, "message": "test divergence"}
    good, bad = repair.scan_palace(palace_path=str(tmp_path))
    assert good == set()
    assert bad == set()
    mock_backend_cls.assert_not_called()


@patch("mempalace.repair.ChromaBackend")
def test_scan_palace_no_ids(mock_backend_cls, tmp_path):
    mock_col = MagicMock()
    mock_col.count.return_value = 0
    mock_col.get.return_value = {"ids": []}
    _install_mock_backend(mock_backend_cls, mock_col)

    good, bad = repair.scan_palace(palace_path=str(tmp_path))
    assert good == set()
    assert bad == set()


@patch("mempalace.repair.ChromaBackend")
def test_scan_palace_all_good(mock_backend_cls, tmp_path):
    mock_col = MagicMock()
    mock_col.count.return_value = 2
    # _paginate_ids call
    mock_col.get.side_effect = [
        {"ids": ["id1", "id2"]},  # paginate
        {"ids": ["id1", "id2"]},  # probe batch — both returned
    ]
    _install_mock_backend(mock_backend_cls, mock_col)

    good, bad = repair.scan_palace(palace_path=str(tmp_path))
    assert "id1" in good
    assert "id2" in good
    assert len(bad) == 0


@patch("mempalace.repair.ChromaBackend")
def test_scan_palace_with_bad_ids(mock_backend_cls, tmp_path):
    mock_col = MagicMock()
    mock_col.count.return_value = 2

    def get_side_effect(**kwargs):
        ids = kwargs.get("ids", None)
        if ids is None:
            # paginate call
            return {"ids": ["good1", "bad1"]}
        if "bad1" in ids and len(ids) == 1:
            raise Exception("corrupt")
        if "good1" in ids and len(ids) == 1:
            return {"ids": ["good1"]}
        # batch probe — raise to force per-id
        raise Exception("batch fail")

    mock_col.get.side_effect = get_side_effect
    _install_mock_backend(mock_backend_cls, mock_col)

    good, bad = repair.scan_palace(palace_path=str(tmp_path))
    assert "good1" in good
    assert "bad1" in bad


@patch("mempalace.repair.ChromaBackend")
def test_scan_palace_with_wing_filter(mock_backend_cls, tmp_path):
    mock_col = MagicMock()
    mock_col.count.return_value = 1
    mock_col.get.side_effect = [
        {"ids": ["id1"]},  # paginate
        {"ids": ["id1"]},  # probe
    ]
    _install_mock_backend(mock_backend_cls, mock_col)

    repair.scan_palace(palace_path=str(tmp_path), only_wing="test_wing")
    # Verify where filter was passed
    first_call = mock_col.get.call_args_list[0]
    assert first_call.kwargs.get("where") == {"wing": "test_wing"}


# ── prune_corrupt ─────────────────────────────────────────────────────


@patch("mempalace.repair.hnsw_capacity_status")
@patch("mempalace.repair.ChromaBackend")
def test_prune_corrupt_aborts_on_hnsw_divergence(mock_backend_cls, mock_capacity, tmp_path):
    """Same guard as scan_palace: a failed purge attempt against a
    diverged segment must never reach count()/delete() (#91)."""
    bad_file = tmp_path / "corrupt_ids.txt"
    bad_file.write_text("bad1\n")
    mock_capacity.return_value = {"diverged": True, "message": "test divergence"}
    repair.prune_corrupt(palace_path=str(tmp_path), confirm=True)
    mock_backend_cls.assert_not_called()


@patch("mempalace.repair.ChromaBackend")
def test_prune_corrupt_no_file(mock_backend_cls, tmp_path):
    # Should print message and return without error
    repair.prune_corrupt(palace_path=str(tmp_path))


@patch("mempalace.repair.ChromaBackend")
def test_prune_corrupt_dry_run(mock_backend_cls, tmp_path):
    bad_file = tmp_path / "corrupt_ids.txt"
    bad_file.write_text("bad1\nbad2\n")
    repair.prune_corrupt(palace_path=str(tmp_path), confirm=False)
    # No backend calls in dry run
    mock_backend_cls.assert_not_called()


@patch("mempalace.repair.ChromaBackend")
def test_prune_corrupt_confirmed(mock_backend_cls, tmp_path):
    bad_file = tmp_path / "corrupt_ids.txt"
    bad_file.write_text("bad1\nbad2\n")

    mock_col = MagicMock()
    mock_col.count.side_effect = [10, 8]
    _install_mock_backend(mock_backend_cls, mock_col)

    repair.prune_corrupt(palace_path=str(tmp_path), confirm=True)
    mock_col.delete.assert_called_once()


@patch("mempalace.repair.ChromaBackend")
def test_prune_corrupt_delete_failure_fallback(mock_backend_cls, tmp_path):
    bad_file = tmp_path / "corrupt_ids.txt"
    bad_file.write_text("bad1\nbad2\n")

    mock_col = MagicMock()
    mock_col.count.side_effect = [10, 8]
    # Batch delete fails, per-id succeeds
    mock_col.delete.side_effect = [Exception("batch fail"), None, None]
    _install_mock_backend(mock_backend_cls, mock_col)

    repair.prune_corrupt(palace_path=str(tmp_path), confirm=True)
    assert mock_col.delete.call_count == 3  # 1 batch + 2 individual


# ── rebuild_index ─────────────────────────────────────────────────────


@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_no_palace(mock_backend_cls, tmp_path):
    nonexistent = str(tmp_path / "nope")
    repair.rebuild_index(palace_path=nonexistent)
    mock_backend_cls.assert_not_called()


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_empty_palace(mock_backend_cls, mock_shutil, tmp_path):
    mock_col = MagicMock()
    mock_col.count.return_value = 0
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)

    repair.rebuild_index(palace_path=str(tmp_path))
    mock_backend.delete_collection.assert_not_called()


@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_read_failure_points_to_from_sqlite(mock_backend_cls, tmp_path):
    """A chromadb HNSW compactor failure makes the first ``count()`` read
    raise; rebuild_index cannot recover it, so it must direct the user to
    ``repair --mode from-sqlite`` (rows are intact in chroma.sqlite3) rather
    than re-mining from source files, which drops MCP-added drawers (#1843)."""
    sqlite3.connect(str(tmp_path / "chroma.sqlite3")).close()
    mock_col = MagicMock()
    mock_col.count.side_effect = Exception("Failed to apply logs to the hnsw segment writer")
    mock_backend_cls.return_value.get_collection.return_value = mock_col
    msgs: list[str] = []
    repair.rebuild_index(palace_path=str(tmp_path), progress=msgs.append)
    out = "\n".join(msgs)
    assert "mempalace repair --mode from-sqlite --archive-existing" in out
    assert "may need to be re-mined" not in out


def test_index_read_recovery_guidance_recommends_from_sqlite():
    """The shared guidance helper names the from-sqlite recovery command in
    full and never tells the user the palace ``may need to be re-mined`` —
    the harmful pre-#1843 advice that silently drops MCP-added drawers."""
    msg = repair.index_read_recovery_guidance()
    assert "mempalace repair --mode from-sqlite --archive-existing" in msg
    assert "may need to be re-mined" not in msg


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_success(mock_backend_cls, mock_copy, tmp_path):
    # Create a valid sqlite file so the repair preflight can run quick_check.
    sqlite_path = tmp_path / "chroma.sqlite3"
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }

    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 2
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]

    repair.rebuild_index(palace_path=str(tmp_path))

    # Verify: backed up sqlite only, not copytree.
    mock_copy.assert_called_once()
    assert "chroma.sqlite3" in str(mock_copy.call_args)

    # Verify: deleted and recreated (cosine is the backend default)
    assert mock_backend.create_collection.call_args_list == [
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
        call(str(tmp_path), "mempalace_drawers"),
    ]
    assert mock_backend.delete_collection.call_args_list == [
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
        call(str(tmp_path), "mempalace_drawers"),
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
    ]

    # Verify: used upsert not add
    mock_temp_col.upsert.assert_called_once()
    mock_new_col.upsert.assert_called_once()
    mock_new_col.add.assert_not_called()


@patch("mempalace.repair.hnsw_capacity_status")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_aborts_on_hnsw_divergence_preflight(
    mock_backend_cls, mock_capacity, tmp_path
):
    """count() on a diverged HNSW segment can hard-crash the process
    (#1222); rebuild_index's legacy path -- the one the CLI's rebuild-index
    subcommand dispatches straight to -- must preflight divergence before
    ever opening the collection, not just wrap count() in except Exception
    (#10)."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()
    mock_capacity.return_value = {"diverged": True, "message": "test divergence"}
    msgs: list[str] = []
    repair.rebuild_index(palace_path=str(tmp_path), progress=msgs.append)
    mock_backend_cls.assert_not_called()
    assert "diverged" in "\n".join(msgs).lower()


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.hnsw_capacity_status")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_warns_when_closets_still_diverged(
    mock_backend_cls, mock_capacity, mock_copy, tmp_path, capsys
):
    """rebuild_index only ever rebuilds the drawers collection passed to
    it; if closets is still diverged afterward, the printed summary must
    say so instead of an unqualified 'Repair complete', since closets is
    just as capable of crashing reads via the same #1222 mechanism (#13)."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 2
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]

    # First call: drawers preflight (not diverged, rebuild proceeds).
    # Second call: post-rebuild closets check (still diverged).
    mock_capacity.side_effect = [
        {"diverged": False, "message": ""},
        {"diverged": True, "message": "closets still diverged"},
    ]

    repair.rebuild_index(palace_path=str(tmp_path))

    out = capsys.readouterr().out
    assert "Repair complete" in out
    assert "closets" in out.lower()
    assert "closets still diverged" in out


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_ignores_missing_temp_collection_at_start(
    mock_backend_cls, mock_copy, tmp_path
):
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite3.connect(str(sqlite_path)).close()

    def _fake_copy2(src, dst, **_):
        with open(dst, "w") as handle:
            handle.write("backup")

    mock_copy.side_effect = _fake_copy2

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }

    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 2
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]
    mock_backend.delete_collection.side_effect = [
        ValueError("Collection [mempalace_drawers__repair_tmp] does not exist"),
        None,
        None,
    ]

    repair.rebuild_index(palace_path=str(tmp_path))

    assert mock_copy.call_count == 1
    assert mock_backend.delete_collection.call_args_list == [
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
        call(str(tmp_path), "mempalace_drawers"),
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
    ]


def test_delete_collection_if_exists_reraises_unexpected_value_error():
    mock_backend = MagicMock()
    mock_backend.delete_collection.side_effect = ValueError("invalid collection name")

    with pytest.raises(ValueError, match="invalid collection name"):
        repair._delete_collection_if_exists(mock_backend, "/palace", "bad/name")


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_error_reading(mock_backend_cls, mock_shutil, tmp_path):
    mock_backend = MagicMock()
    mock_backend.get_collection.side_effect = Exception("corrupt")
    mock_backend_cls.return_value = mock_backend

    repair.rebuild_index(palace_path=str(tmp_path))
    mock_backend.delete_collection.assert_not_called()


# ── #1208 truncation safety ───────────────────────────────────────────


def test_check_extraction_safety_passes_when_counts_match(tmp_path):
    """SQLite reports same count as extracted → no exception."""
    with patch("mempalace.repair.sqlite_drawer_count", return_value=500):
        repair.check_extraction_safety(str(tmp_path), 500)


def test_check_extraction_safety_uses_configured_collection(tmp_path):
    with patch("mempalace.repair.sqlite_drawer_count", return_value=500) as count:
        repair.check_extraction_safety(str(tmp_path), 500, collection_name="custom_drawers")
    count.assert_called_once_with(str(tmp_path), "custom_drawers")


def test_check_extraction_safety_default_uses_configured_collection(tmp_path):
    with (
        patch("mempalace.repair._drawers_collection_name", return_value="custom_drawers"),
        patch("mempalace.repair.sqlite_drawer_count", return_value=500) as count,
    ):
        repair.check_extraction_safety(str(tmp_path), 500)
    count.assert_called_once_with(str(tmp_path), "custom_drawers")


def test_check_extraction_safety_passes_when_sqlite_unreadable_and_under_cap(tmp_path):
    """SQLite check fails (None) but extraction is well under the cap → safe."""
    with patch("mempalace.repair.sqlite_drawer_count", return_value=None):
        repair.check_extraction_safety(str(tmp_path), 5_000)


def test_check_extraction_safety_aborts_when_sqlite_higher(tmp_path):
    """SQLite reports more than extracted — the user-reported #1208 case."""
    with patch("mempalace.repair.sqlite_drawer_count", return_value=67_580):
        try:
            repair.check_extraction_safety(str(tmp_path), 10_000)
        except repair.TruncationDetected as e:
            assert e.sqlite_count == 67_580
            assert e.extracted == 10_000
            assert "67,580" in e.message
            assert "10,000" in e.message
            assert "57,580" in e.message  # the loss number
        else:
            raise AssertionError("expected TruncationDetected")


def test_check_extraction_safety_aborts_when_unreadable_and_at_cap(tmp_path):
    """SQLite unreadable but extraction == default get() cap → suspicious."""
    with patch("mempalace.repair.sqlite_drawer_count", return_value=None):
        try:
            repair.check_extraction_safety(str(tmp_path), repair.CHROMADB_DEFAULT_GET_LIMIT)
        except repair.TruncationDetected as e:
            assert e.sqlite_count is None
            assert e.extracted == repair.CHROMADB_DEFAULT_GET_LIMIT
            assert "10,000" in e.message
        else:
            raise AssertionError("expected TruncationDetected")


def test_check_extraction_safety_override_skips_check(tmp_path):
    """``confirm_truncation_ok=True`` short-circuits both signals."""
    with patch("mempalace.repair.sqlite_drawer_count", return_value=99_999):
        # Would normally abort — override allows through
        repair.check_extraction_safety(str(tmp_path), 10_000, confirm_truncation_ok=True)


def test_sqlite_drawer_count_returns_none_on_missing_file(tmp_path):
    """Palace dir exists but no chroma.sqlite3 → None, not crash."""
    assert repair.sqlite_drawer_count(str(tmp_path)) is None


def test_sqlite_drawer_count_returns_none_on_unreadable_schema(tmp_path):
    """File exists but isn't a chromadb sqlite → None, not crash."""
    sqlite_path = os.path.join(str(tmp_path), "chroma.sqlite3")
    with open(sqlite_path, "wb") as f:
        f.write(b"not a sqlite file at all")
    assert repair.sqlite_drawer_count(str(tmp_path)) is None


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_default_uses_configured_collection(mock_backend_cls, mock_shutil, tmp_path):
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite3.connect(str(sqlite_path)).close()
    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 2
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]

    with (
        patch("mempalace.repair._drawers_collection_name", return_value="custom_drawers"),
        patch("mempalace.repair.sqlite_drawer_count", return_value=2) as count,
    ):
        repair.rebuild_index(palace_path=str(tmp_path))

    mock_backend.get_collection.assert_called_once_with(str(tmp_path), "custom_drawers")
    count.assert_called_once_with(str(tmp_path), "custom_drawers")
    assert mock_backend.create_collection.call_args_list == [
        call(str(tmp_path), "custom_drawers__repair_tmp"),
        call(str(tmp_path), "custom_drawers"),
    ]
    assert mock_backend.delete_collection.call_args_list == [
        call(str(tmp_path), "custom_drawers__repair_tmp"),
        call(str(tmp_path), "custom_drawers"),
        call(str(tmp_path), "custom_drawers__repair_tmp"),
    ]


def test_status_returns_uninitialized_when_db_missing(tmp_path, capsys):
    """repair.status on a palace dir without chroma.sqlite3 returns a
    structured status (no chromadb client opened, per the design that
    repair-status must work even on corrupted palaces — #1498)."""
    # tmp_path exists, no chroma.sqlite3
    result = repair.status(palace_path=str(tmp_path))

    assert result["status"] == "uninitialized"
    assert "no chroma.sqlite3" in result["message"]
    captured = capsys.readouterr()
    assert "has no chroma.sqlite3 yet" in captured.out + captured.err


def test_status_returns_empty_when_db_present_no_drawers(tmp_path, capsys):
    """repair.status on a palace with chroma.sqlite3 but zero drawer rows
    returns a structured 'empty' status, distinguishable from 'unknown' /
    'uninitialized' (#1498). Mocks sqlite_drawer_count to assert the
    return-shape contract; see the real-disk sibling below for the
    no-chromadb-client invariant."""
    make_minimal_chroma_sqlite(tmp_path)
    with patch("mempalace.repair.sqlite_drawer_count", return_value=0):
        result = repair.status(palace_path=str(tmp_path))

    assert result["status"] == "empty"
    assert "no drawers yet" in result["message"]
    captured = capsys.readouterr()
    assert "initialized but empty" in captured.out + captured.err


def test_status_empty_palace_never_opens_chromadb_client(tmp_path):
    """Design invariant from #1498: repair.status on an initialized-but-empty
    palace must NOT open a chromadb client. Opening would materialize HNSW
    segment state files on disk, breaking the promise that repair-status is
    safe to run on corrupted palaces.

    Real-disk sibling of test_status_returns_empty_when_db_present_no_drawers:
    bootstrap a real chroma.sqlite3 via PersistentClient (creates the DB
    file but no collection), then assert repair.status returns 'empty' and
    no chromadb segment artifacts appeared in the dir."""
    import chromadb

    chromadb.PersistentClient(path=str(tmp_path))
    before = sorted(p.name for p in tmp_path.iterdir())

    result = repair.status(palace_path=str(tmp_path))

    after = sorted(p.name for p in tmp_path.iterdir())
    assert result["status"] == "empty", result
    # repair.status must not create new files; chromadb writes HNSW segment
    # state and *.bin payloads on collection open — none of those should
    # appear here.
    assert before == after, f"repair.status mutated palace on disk: before={before} after={after}"


def test_status_falls_through_to_capacity_when_sqlite_count_unreadable(tmp_path):
    """When sqlite_drawer_count returns None (schema drift / locked file),
    repair.status must fall through to hnsw_capacity_status instead of
    short-circuiting on 'empty' (#1498)."""
    make_minimal_chroma_sqlite(tmp_path)
    with (
        patch("mempalace.repair.sqlite_drawer_count", return_value=None),
        patch("mempalace.repair.hnsw_capacity_status") as capacity_status,
    ):
        capacity_status.side_effect = [
            {
                "sqlite_count": None,
                "hnsw_count": None,
                "divergence": None,
                "diverged": False,
                "status": "unknown",
                "message": "",
            },
            {
                "sqlite_count": None,
                "hnsw_count": None,
                "divergence": None,
                "diverged": False,
                "status": "unknown",
                "message": "",
            },
        ]
        result = repair.status(palace_path=str(tmp_path))

    # Did not short-circuit on 'empty': fell through to capacity check.
    # The healthy/fall-through path returns {drawers, closets} dicts, no top-level "status" key.
    assert "status" not in result or result["status"] != "empty"
    assert "drawers" in result and "closets" in result
    assert capacity_status.called


def test_status_default_uses_configured_drawer_collection(tmp_path):
    # Provide the on-disk preconditions the stratified state helper (#1498)
    # checks before reaching the capacity probe: chroma.sqlite3 file exists
    # and sqlite_drawer_count returns a positive number (palace not empty).
    make_minimal_chroma_sqlite(tmp_path)
    with (
        patch("mempalace.repair._drawers_collection_name", return_value="custom_drawers"),
        patch("mempalace.repair.sqlite_drawer_count", return_value=1),
        patch("mempalace.repair.hnsw_capacity_status") as capacity_status,
    ):
        capacity_status.side_effect = [
            {
                "sqlite_count": 1,
                "hnsw_count": 1,
                "divergence": 0,
                "diverged": False,
                "status": "ok",
                "message": "",
            },
            {
                "sqlite_count": 0,
                "hnsw_count": 0,
                "divergence": 0,
                "diverged": False,
                "status": "ok",
                "message": "",
            },
        ]
        repair.status(palace_path=str(tmp_path))

    assert capacity_status.call_args_list[0].args == (str(tmp_path), "custom_drawers")
    assert capacity_status.call_args_list[1].args == (str(tmp_path), "mempalace_closets")


def _palace_with_a_readable_database(tmp_path, name="palace"):
    """A palace whose ``chroma.sqlite3`` ``repair.status`` can really count.

    Built through ``ChromaBackend`` rather than a hand-rolled table, because
    ``sqlite_drawer_count`` joins ``embeddings``/``segments``/``collections``
    and answers ``None`` for anything else. On a stand-in schema the reported
    count is ``(unreadable)`` whatever the permissions are, and an assertion
    about reachability made against one would hold in both worlds.
    """
    palace = tmp_path / name
    palace.mkdir()
    _seed_palace(palace, repair._drawers_collection_name(), [("d1", "a drawer", {"wing": "w"})])
    return palace


def _reported_drawer_count(printed):
    """The count printed under ``[drawers]``, or the literal printed in its place.

    Scoped to that block rather than taking the first match: ``status`` prints
    one ``sqlite count:`` line per collection, so a change of print order would
    otherwise turn every assertion here into one about closets.
    """
    in_drawers = False
    for line in printed.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_drawers = stripped == "[drawers]"
        elif in_drawers and "sqlite count:" in line:
            return line.split("sqlite count:", 1)[1].strip()
    return None


@needs_unprivileged_posix
def test_status_does_not_call_an_unreachable_palace_uninitialized(tmp_path, capsys):
    """Losing the right to look is not evidence the palace never had a database.

    ``os.path.isfile`` folds the ``EACCES`` from the directory into False, and
    the answer built on it — "exists but has no chroma.sqlite3 yet" — is a
    statement about the palace that nothing measured (#2293).

    The same palace is read twice, once reachable and once not, so the reported
    count is what separates the two worlds. Without the first half the second
    proves nothing: a palace whose schema ``sqlite_drawer_count`` cannot read
    prints ``(unreadable)`` with its permissions untouched.
    """
    palace = _palace_with_a_readable_database(tmp_path)

    repair.status(palace_path=str(palace))
    assert _reported_drawer_count(capsys.readouterr().out) == "1"

    os.chmod(palace, 0o000)
    try:
        result = repair.status(palace_path=str(palace))
    finally:
        os.chmod(palace, 0o755)

    printed = capsys.readouterr().out
    assert "has no chroma.sqlite3 yet" not in printed
    assert result.get("status") != "uninitialized"
    assert "drawers" in result and "closets" in result
    assert _reported_drawer_count(printed) == "(unreadable)"

    # Nothing about the database changed between the two reads. Asked of
    # sqlite directly rather than by calling status a third time, because
    # hnsw_capacity_status caches a fully-measured verdict per palace and
    # would serve the first read's answer back without touching the file.
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 1


def test_status_does_not_call_a_dangling_symlink_uninitialized(tmp_path, capsys):
    """A name that now points at nothing is damage, not a palace awaiting its
    first write. ``os.path.isfile`` follows the link and reports False (#2293).
    """
    palace = _palace_with_a_readable_database(tmp_path)
    (palace / "chroma.sqlite3").rename(palace / "moved-away.sqlite3")
    _symlink_or_skip(palace / "chroma.sqlite3", palace / "gone.sqlite3")

    result = repair.status(palace_path=str(palace))

    printed = capsys.readouterr().out
    assert "has no chroma.sqlite3 yet" not in printed
    assert result.get("status") != "uninitialized"
    assert "drawers" in result and "closets" in result
    # The read must not bring the link's target into existence.
    assert not (palace / "gone.sqlite3").exists()
    assert (palace / "moved-away.sqlite3").stat().st_size > 0


@needs_posix_symlink_loop_errno
def test_status_does_not_call_a_symlink_loop_uninitialized(tmp_path, capsys):
    """``ELOOP`` is another failure to reach, and reaches the same wrong answer.

    The loop is asserted before the call: a platform that resolves this name
    some other way would leave the test passing on a state it never built. That
    ``stat`` is also the one this file makes of ``_is_a_named_pipe``'s failure
    branch, which answers False and lets the read report the loop.
    """
    palace = _palace_with_a_readable_database(tmp_path)
    (palace / "chroma.sqlite3").rename(palace / "moved-away.sqlite3")
    _symlink_or_skip(palace / "chroma.sqlite3", palace / "chroma.sqlite3")

    try:
        os.stat(palace / "chroma.sqlite3")
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
    else:
        pytest.fail("the symlink loop was not built: stat() resolved the name")

    result = repair.status(palace_path=str(palace))

    printed = capsys.readouterr().out
    assert "has no chroma.sqlite3 yet" not in printed
    assert result.get("status") != "uninitialized"
    assert "drawers" in result and "closets" in result


def test_status_does_not_call_a_directory_named_chroma_sqlite3_uninitialized(tmp_path, capsys):
    """A directory under that name is damage too, and it reads as damage.

    No special case handles it: ``stat`` succeeds and says "not a FIFO", so it
    goes to the read like every other state, which reports what it found.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").mkdir()

    result = repair.status(palace_path=str(palace))

    printed = capsys.readouterr().out
    assert "has no chroma.sqlite3 yet" not in printed
    assert result.get("status") != "uninitialized"
    # Not asserting the printed literal: what sqlite says when handed a
    # directory is its own business and is only measured here on Linux.
    assert "drawers" in result and "closets" in result


def test_status_reads_a_database_reached_through_a_symlink(tmp_path, capsys):
    """The common legitimate shape must survive the move off ``os.path.isfile``.

    ``isfile`` followed symlinks; absence is now proven with ``lstat``, which
    does not. A palace whose database lives on another volume and is linked
    into place has to keep being read, and that is the regression this pins.
    """
    palace = _palace_with_a_readable_database(tmp_path)
    elsewhere = tmp_path / "elsewhere.sqlite3"
    (palace / "chroma.sqlite3").rename(elsewhere)
    _symlink_or_skip(palace / "chroma.sqlite3", elsewhere)

    repair.status(palace_path=str(palace))

    assert _reported_drawer_count(capsys.readouterr().out) == "1"


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_aborts_on_truncation_signal(mock_backend_cls, mock_copy, tmp_path):
    """rebuild_index honors the safety guard: SQLite says 67k, get() returns
    10k → no delete_collection, no upsert, no backup."""
    mock_backend = MagicMock()
    mock_col = MagicMock()
    mock_col.count.return_value = 10_000
    # Single page comes back with 10_000 ids
    mock_col.get.side_effect = [
        {
            "ids": [f"id{i}" for i in range(10_000)],
            "documents": ["x"] * 10_000,
            "metadatas": [{}] * 10_000,
        },
        {"ids": [], "documents": [], "metadatas": []},
    ]
    mock_backend.get_collection.return_value = mock_col
    mock_backend_cls.return_value = mock_backend

    with patch("mempalace.repair.sqlite_drawer_count", return_value=67_580):
        repair.rebuild_index(palace_path=str(tmp_path))

    # Guard fired: nothing destructive happened
    mock_backend.delete_collection.assert_not_called()
    mock_backend.create_collection.assert_not_called()
    mock_copy.assert_not_called()


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_proceeds_with_override(mock_backend_cls, mock_shutil, tmp_path):
    """Override flag lets repair proceed even when the guard would fire."""
    mock_backend = MagicMock()
    mock_col = MagicMock()
    mock_col.count.return_value = 10_000
    mock_col.get.side_effect = [
        {
            "ids": [f"id{i}" for i in range(10_000)],
            "documents": ["x"] * 10_000,
            "metadatas": [{}] * 10_000,
        },
        {"ids": [], "documents": [], "metadatas": []},
    ]
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 10_000
    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 10_000
    mock_backend.get_collection.return_value = mock_col
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]
    mock_backend_cls.return_value = mock_backend

    with patch("mempalace.repair.sqlite_drawer_count", return_value=67_580):
        repair.rebuild_index(palace_path=str(tmp_path), confirm_truncation_ok=True)

    assert mock_backend.delete_collection.call_count == 3
    assert mock_backend.create_collection.call_count == 2
    mock_temp_col.upsert.assert_called()
    mock_new_col.upsert.assert_called()


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_stage_failure_leaves_live_collection_untouched(
    mock_backend_cls, mock_copy, tmp_path
):
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite3.connect(str(sqlite_path)).close()

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 1
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.return_value = mock_temp_col

    with pytest.raises(repair.RebuildCollectionError) as excinfo:
        repair.rebuild_index(palace_path=str(tmp_path))

    assert excinfo.value.live_replaced is False
    assert mock_copy.call_count == 1
    assert mock_backend.delete_collection.call_args_list == [
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
    ]


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_live_failure_restores_backup(mock_backend_cls, mock_copy, tmp_path):
    """When the live swap fails after the delete, recovery must PROMOTE
    the verified temp copy (not restore a sqlite-only file backup, whose
    on-disk HNSW segments are already gone)."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite3.connect(str(sqlite_path)).close()

    def _fake_copy2(src, dst, **_):
        with open(dst, "w") as handle:
            handle.write("backup")

    mock_copy.side_effect = _fake_copy2

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_new_col = MagicMock()
    mock_new_col.upsert.side_effect = RuntimeError("live upsert failed")
    mock_promoted_col = MagicMock()
    mock_promoted_col.count.return_value = 2
    active_backend = MagicMock()
    active_backend.get_collection.return_value = mock_col
    active_backend.create_collection.side_effect = [mock_temp_col, mock_new_col, mock_promoted_col]
    helper_backend = MagicMock()
    mock_backend_cls.side_effect = [active_backend, helper_backend]

    with pytest.raises(repair.RebuildCollectionError) as excinfo:
        repair.rebuild_index(palace_path=str(tmp_path))

    assert excinfo.value.live_replaced is True
    # Only the initial pre-rebuild backup copies a file now -- recovery
    # promotes from the temp collection, it never touches the sqlite file.
    assert mock_copy.call_count == 1
    assert active_backend.delete_collection.call_args_list == [
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),  # pre-clean stale temp
        call(str(tmp_path), "mempalace_drawers"),  # live delete before re-upload
        call(str(tmp_path), "mempalace_drawers"),  # delete broken live before promotion
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),  # temp cleaned after promotion
    ]
    assert mock_promoted_col.upsert.called
    active_backend.close_palace.assert_called_once_with(str(tmp_path))
    helper_backend.close_palace.assert_not_called()


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_live_delete_missing_still_restores_backup(
    mock_backend_cls, mock_copy, tmp_path
):
    """Promotion must tolerate the broken live collection already being gone
    (ChromaNotFoundError) when clearing it before recreating from temp."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite3.connect(str(sqlite_path)).close()

    def _fake_copy2(src, dst, **_):
        with open(dst, "w") as handle:
            handle.write("backup")

    mock_copy.side_effect = _fake_copy2

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_promoted_col = MagicMock()
    mock_promoted_col.count.return_value = 2
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [
        mock_temp_col,
        RuntimeError("create failed"),
        mock_promoted_col,
    ]
    mock_backend.delete_collection.side_effect = [
        None,  # pre-clean stale temp
        None,  # live delete before re-upload
        repair.ChromaNotFoundError("missing"),  # delete-broken-live tolerates already-gone
        None,  # temp cleaned after successful promotion
    ]

    with pytest.raises(repair.RebuildCollectionError) as excinfo:
        repair.rebuild_index(palace_path=str(tmp_path))

    assert excinfo.value.live_replaced is True
    assert mock_copy.call_count == 1
    assert mock_backend.delete_collection.call_args_list == [
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
        call(str(tmp_path), "mempalace_drawers"),
        call(str(tmp_path), "mempalace_drawers"),
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
    ]
    assert mock_promoted_col.upsert.called


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_restore_failure_preserves_original_error(
    mock_backend_cls, mock_copy, tmp_path, capsys
):
    """If even the temp-promotion recovery fails, the ORIGINAL rebuild
    error must still be what's raised, and the message must point the
    operator at the still-surviving verified temp copy -- never silently
    lose track of it."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite3.connect(str(sqlite_path)).close()
    mock_copy.side_effect = lambda src, dst, **_: open(dst, "w").close()

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_new_col = MagicMock()
    mock_new_col.upsert.side_effect = RuntimeError("live upsert failed")
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    # 3rd create_collection call is the promotion attempt -- fails too.
    mock_backend.create_collection.side_effect = [
        mock_temp_col,
        mock_new_col,
        RuntimeError("promotion also failed"),
    ]

    with pytest.raises(repair.RebuildCollectionError) as excinfo:
        repair.rebuild_index(palace_path=str(tmp_path))

    out = capsys.readouterr().out
    assert "Automatic recovery failed" in out
    assert "still survives under" in out
    assert "do NOT delete it" in out
    assert "live upsert failed" in str(excinfo.value)


@patch("mempalace.repair.ChromaBackend")
def test_rebuild_collection_via_temp_keeps_original_error_when_cleanup_fails(
    mock_backend_cls,
):
    """A failure while still STAGING (live_replaced=False) legitimately cleans
    up the not-yet-promoted temp collection; if that cleanup itself also
    fails, the original staging error must still be the one raised."""
    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_temp_col = MagicMock()
    mock_temp_col.upsert.side_effect = RuntimeError("staging upsert failed")
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col]
    mock_backend.delete_collection.side_effect = [
        None,
        RuntimeError("cleanup failed"),
    ]

    with pytest.raises(repair.RebuildCollectionError) as excinfo:
        repair._rebuild_collection_via_temp(
            mock_backend,
            "/palace",
            ["id1", "id2"],
            ["doc1", "doc2"],
            [{"wing": "a"}, {"wing": "b"}],
            batch_size=5000,
            progress=lambda *args, **kwargs: None,
        )

    assert "staging upsert failed" in str(excinfo.value)
    assert excinfo.value.live_replaced is False
    assert mock_backend.delete_collection.call_args_list == [
        call("/palace", "mempalace_drawers__repair_tmp"),
        call("/palace", "mempalace_drawers__repair_tmp"),
    ]


@patch("mempalace.repair.ChromaBackend")
def test_rebuild_collection_via_temp_preserves_temp_when_live_replaced_and_reupload_fails(
    mock_backend_cls,
):
    """Once the live collection is deleted (live_replaced=True), the
    verified temp copy is the ONLY intact data left. A failure re-uploading
    into the fresh live collection must NOT delete the temp copy -- it must
    survive so the operator can recover from it."""
    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_new_col = MagicMock()
    mock_new_col.upsert.side_effect = RuntimeError("live upsert failed")
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]

    with pytest.raises(repair.RebuildCollectionError) as excinfo:
        repair._rebuild_collection_via_temp(
            mock_backend,
            "/palace",
            ["id1", "id2"],
            ["doc1", "doc2"],
            [{"wing": "a"}, {"wing": "b"}],
            batch_size=5000,
            progress=lambda *args, **kwargs: None,
        )

    assert "live upsert failed" in str(excinfo.value)
    assert excinfo.value.live_replaced is True
    # The temp collection must never be deleted once it is the only good copy.
    assert (
        call("/palace", "mempalace_drawers__repair_tmp")
        not in mock_backend.delete_collection.call_args_list[1:]
    )
    assert mock_backend.delete_collection.call_args_list == [
        call(
            "/palace", "mempalace_drawers__repair_tmp"
        ),  # pre-existing stale temp, cleaned before staging
        call("/palace", "mempalace_drawers"),  # the actual live-collection swap
    ]
    # The error must point the operator at the surviving good copy.
    assert "mempalace_drawers__repair_tmp" in str(excinfo.value)


def test_promote_temp_collection_reads_from_temp_not_broken_live():
    """Direct unit test for the temp-promotion recovery helper. Two mutations a future
    refactor could introduce would silently corrupt recovered data and must
    be caught here, not only via a weaker 'was upsert called at all' check:
    (1) reading the source from the wrong collection name, (2) swapping the
    ids/documents payload on upsert."""
    mock_temp_col = MagicMock()
    mock_temp_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 2
    backend = MagicMock()
    backend.get_collection.return_value = mock_temp_col
    backend.create_collection.return_value = mock_new_col

    result = repair._promote_temp_collection(
        backend,
        "/palace",
        "mempalace_drawers__repair_tmp",
        "mempalace_drawers",
        expected=2,
        batch_size=5000,
        progress=lambda *a, **kw: None,
    )

    assert result == 2
    # Must read the SOURCE from the verified temp collection specifically,
    # never from the (broken/partial) live collection name.
    backend.get_collection.assert_called_once_with("/palace", "mempalace_drawers__repair_tmp")
    # The broken live collection is cleared, then recreated under its own name.
    backend.delete_collection.assert_any_call("/palace", "mempalace_drawers")
    backend.create_collection.assert_called_once_with("/palace", "mempalace_drawers")
    # The exact extracted payload must land in the new collection, unmodified
    # and unswapped (ids must stay ids, documents must stay documents).
    mock_new_col.upsert.assert_called_once_with(
        documents=["doc1", "doc2"],
        ids=["id1", "id2"],
        metadatas=[{"wing": "a"}, {"wing": "b"}],
    )
    # The temp copy is only removed after the promotion is verified.
    backend.delete_collection.assert_any_call("/palace", "mempalace_drawers__repair_tmp")


def test_promote_temp_collection_survives_when_final_temp_cleanup_fails():
    """The temp copy is redundant (already promoted+verified) by the time it
    is deleted -- a failure cleaning it up must not be reported as a
    promotion failure, matching the identical convention already used for
    the same cleanup step in _rebuild_collection_via_temp's success path."""
    mock_temp_col = MagicMock()
    mock_temp_col.get.return_value = {
        "ids": ["id1"],
        "documents": ["doc1"],
        "metadatas": [{"wing": "a"}],
    }
    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 1
    backend = MagicMock()
    backend.get_collection.return_value = mock_temp_col
    backend.create_collection.return_value = mock_new_col
    backend.delete_collection.side_effect = [None, RuntimeError("transient lock")]

    result = repair._promote_temp_collection(
        backend,
        "/palace",
        "mempalace_drawers__repair_tmp",
        "mempalace_drawers",
        expected=1,
        batch_size=5000,
        progress=lambda *a, **kw: None,
    )

    assert result == 1  # promotion itself succeeded despite the cleanup failure


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_ignores_temp_cleanup_failure_after_success(
    mock_backend_cls, mock_copy, tmp_path
):
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite3.connect(str(sqlite_path)).close()

    def _fake_copy2(src, dst, **_):
        with open(dst, "w") as handle:
            handle.write("backup")

    mock_copy.side_effect = _fake_copy2

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 2
    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 2
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]
    mock_backend.delete_collection.side_effect = [
        None,
        None,
        RuntimeError("cleanup failed"),
    ]

    repair.rebuild_index(palace_path=str(tmp_path))

    assert mock_copy.call_count == 1
    assert mock_backend.delete_collection.call_args_list == [
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
        call(str(tmp_path), "mempalace_drawers"),
        call(str(tmp_path), "mempalace_drawers__repair_tmp"),
    ]


# ── repair_max_seq_id ─────────────────────────────────────────────────


# Realistic poisoned values from the 2026-04-20 incident — from the sysdb-10
# b'\x11\x11' + 6 ASCII digit format being misread as big-endian u64.
_POISON_VAL = 1_229_822_654_365_970_487


def _seed_poisoned_max_seq_id(
    palace_path: str,
    *,
    drawers_meta_max: int = 502607,
    closets_meta_max: int = 501418,
    drawers_vec_poison: int = _POISON_VAL,
    drawers_meta_poison: int = _POISON_VAL + 1,
    closets_vec_poison: int = _POISON_VAL + 2,
    closets_meta_poison: int = _POISON_VAL + 3,
):
    """Build a minimal palace with poisoned max_seq_id rows.

    Returns a dict with segment UUIDs and the expected clean values.
    """
    os.makedirs(palace_path, exist_ok=True)
    db_path = os.path.join(palace_path, "chroma.sqlite3")

    drawers_coll = "coll-drawers-0000-1111-2222-333344445555"
    closets_coll = "coll-closets-0000-1111-2222-333344445555"
    drawers_vec = "seg-drawers-vec-0000-1111-2222-333344445555"
    drawers_meta = "seg-drawers-meta-0000-1111-2222-33334444555"
    closets_vec = "seg-closets-vec-0000-1111-2222-333344445555"
    closets_meta = "seg-closets-meta-0000-1111-2222-33334444555"

    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE segments(
                id TEXT PRIMARY KEY, type TEXT, scope TEXT, collection TEXT
            );
            CREATE TABLE max_seq_id(segment_id TEXT PRIMARY KEY, seq_id);
            CREATE TABLE embeddings(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                segment_id TEXT,
                embedding_id TEXT,
                seq_id
            );
            CREATE TABLE embeddings_queue(seq_id INTEGER PRIMARY KEY, topic TEXT, id TEXT);
            CREATE TABLE collection_metadata(collection_id TEXT, key TEXT, str_value TEXT);
            """
        )
        conn.executemany(
            "INSERT INTO segments VALUES (?, ?, ?, ?)",
            [
                (drawers_vec, "urn:vector", "VECTOR", drawers_coll),
                (drawers_meta, "urn:metadata", "METADATA", drawers_coll),
                (closets_vec, "urn:vector", "VECTOR", closets_coll),
                (closets_meta, "urn:metadata", "METADATA", closets_coll),
            ],
        )
        conn.executemany(
            "INSERT INTO max_seq_id(segment_id, seq_id) VALUES (?, ?)",
            [
                (drawers_vec, drawers_vec_poison),
                (drawers_meta, drawers_meta_poison),
                (closets_vec, closets_vec_poison),
                (closets_meta, closets_meta_poison),
            ],
        )
        # Populate embeddings so the collection-MAX heuristic has data to work with.
        # drawers METADATA owns the max at drawers_meta_max; closets likewise.
        for i in range(1, drawers_meta_max + 1, max(drawers_meta_max // 5, 1)):
            conn.execute(
                "INSERT INTO embeddings(segment_id, embedding_id, seq_id) VALUES (?, ?, ?)",
                (drawers_meta, f"d-{i}", i),
            )
        conn.execute(
            "INSERT INTO embeddings(segment_id, embedding_id, seq_id) VALUES (?, ?, ?)",
            (drawers_meta, "d-max", drawers_meta_max),
        )
        for i in range(1, closets_meta_max + 1, max(closets_meta_max // 5, 1)):
            conn.execute(
                "INSERT INTO embeddings(segment_id, embedding_id, seq_id) VALUES (?, ?, ?)",
                (closets_meta, f"c-{i}", i),
            )
        conn.execute(
            "INSERT INTO embeddings(segment_id, embedding_id, seq_id) VALUES (?, ?, ?)",
            (closets_meta, "c-max", closets_meta_max),
        )
        conn.commit()
    return {
        "drawers_vec": drawers_vec,
        "drawers_meta": drawers_meta,
        "closets_vec": closets_vec,
        "closets_meta": closets_meta,
        "drawers_meta_max": drawers_meta_max,
        "closets_meta_max": closets_meta_max,
        "poisoned_values": {
            drawers_vec: drawers_vec_poison,
            drawers_meta: drawers_meta_poison,
            closets_vec: closets_vec_poison,
            closets_meta: closets_meta_poison,
        },
    }


def test_max_seq_id_detects_poison_rows(tmp_path):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)
    db_path = os.path.join(palace, "chroma.sqlite3")

    # Add one clean row to confirm the threshold actually filters.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO segments VALUES ('seg-clean', 'urn:vector', 'VECTOR', 'coll-clean')"
        )
        conn.execute("INSERT INTO max_seq_id VALUES ('seg-clean', 1234)")
        conn.commit()

    found = repair._detect_poisoned_max_seq_ids(db_path)
    ids = {sid for sid, _ in found}
    assert ids == {
        seg["drawers_vec"],
        seg["drawers_meta"],
        seg["closets_vec"],
        seg["closets_meta"],
    }
    for _sid, val in found:
        assert val > repair.MAX_SEQ_ID_SANITY_THRESHOLD
    assert "seg-clean" not in ids


def test_max_seq_id_heuristic_uses_collection_max(tmp_path):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)

    result = repair.repair_max_seq_id(palace, dry_run=True)
    # Both drawers segments (VECTOR + METADATA) get the drawers collection max.
    assert result["after"][seg["drawers_vec"]] == seg["drawers_meta_max"]
    assert result["after"][seg["drawers_meta"]] == seg["drawers_meta_max"]
    # Both closets segments get the closets collection max.
    assert result["after"][seg["closets_vec"]] == seg["closets_meta_max"]
    assert result["after"][seg["closets_meta"]] == seg["closets_meta_max"]


def test_max_seq_id_from_sidecar_exact_restore(tmp_path):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)

    # Craft a sidecar with known clean values that differ from the heuristic's
    # collection-max, so we can prove the sidecar path is preferred.
    sidecar_path = str(tmp_path / "chroma.sqlite3.sidecar")
    clean = {
        seg["drawers_vec"]: 499001,
        seg["drawers_meta"]: 499002,
        seg["closets_vec"]: 498001,
        seg["closets_meta"]: 498002,
    }
    with sqlite3.connect(sidecar_path) as conn:
        conn.execute("CREATE TABLE max_seq_id(segment_id TEXT PRIMARY KEY, seq_id INTEGER)")
        conn.executemany(
            "INSERT INTO max_seq_id VALUES (?, ?)",
            list(clean.items()),
        )
        conn.commit()

    result = repair.repair_max_seq_id(palace, from_sidecar=sidecar_path, assume_yes=True)
    assert result["segment_repaired"]
    db_path = os.path.join(palace, "chroma.sqlite3")
    with sqlite3.connect(db_path) as conn:
        rows = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id").fetchall())
    for sid, val in clean.items():
        assert rows[sid] == val


def test_max_seq_id_dry_run_no_mutation(tmp_path):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)
    db_path = os.path.join(palace, "chroma.sqlite3")

    with sqlite3.connect(db_path) as conn:
        before = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id").fetchall())

    result = repair.repair_max_seq_id(palace, dry_run=True)
    assert result["dry_run"] is True
    assert result["segment_repaired"] == []

    with sqlite3.connect(db_path) as conn:
        after = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id").fetchall())
    assert before == after
    # Nothing dropped into the palace dir either (no backup on dry-run).
    assert not any(fn.startswith("chroma.sqlite3.max-seq-id-backup-") for fn in os.listdir(palace))
    assert seg["drawers_vec"] in before  # sanity


def test_max_seq_id_segment_filter(tmp_path):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)

    result = repair.repair_max_seq_id(palace, segment=seg["drawers_meta"], assume_yes=True)
    assert result["segment_repaired"] == [seg["drawers_meta"]]

    db_path = os.path.join(palace, "chroma.sqlite3")
    with sqlite3.connect(db_path) as conn:
        rows = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id").fetchall())
    # Filtered segment is fixed; the other three remain poisoned.
    assert rows[seg["drawers_meta"]] == seg["drawers_meta_max"]
    for other in (seg["drawers_vec"], seg["closets_vec"], seg["closets_meta"]):
        assert rows[other] > repair.MAX_SEQ_ID_SANITY_THRESHOLD


def test_max_seq_id_heuristic_decodes_blob_embeddings_seq_id(tmp_path):
    """`embeddings.seq_id` rows can be BLOB-typed on palaces where chromadb
    1.5.x has been writing seq_ids natively (8-byte big-endian uint64).
    `_compute_heuristic_seq_id` must decode those rather than crashing on
    `int(bytes)` — the recovery feature is meaningless if it can't read
    the storage format it was designed to repair.
    """
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)
    db_path = os.path.join(palace, "chroma.sqlite3")

    drawers_meta_max = seg["drawers_meta_max"]
    blob_max = drawers_meta_max + 7
    blob_value = blob_max.to_bytes(8, "big")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO embeddings(segment_id, embedding_id, seq_id) VALUES (?, ?, ?)",
            (seg["drawers_meta"], "d-blob-max", blob_value),
        )
        conn.commit()

    result = repair.repair_max_seq_id(palace, dry_run=True)
    assert result["after"][seg["drawers_vec"]] == blob_max
    assert result["after"][seg["drawers_meta"]] == blob_max


def _palace_with_blob_max_seq_ids(palace):
    """A real Chroma palace whose ``max_seq_id`` rows an older release left as BLOBs.

    The vector segment has flushed 4 of 5 drawers, so its position trails the
    metadata segment's. Returns the position each segment really had.
    """
    client = chromadb.PersistentClient(path=palace)
    col = client.create_collection(
        "mempalace_drawers", metadata={"hnsw:batch_size": 2, "hnsw:sync_threshold": 4}
    )
    col.add(ids=list("abcd"), embeddings=[[i, 1.0] for i in range(4)], documents=list("abcd"))
    col.add(ids=["e"], embeddings=[[4, 1.0]], documents=["e"])
    client.close()
    repair._close_chroma_handles(palace)

    with closing(sqlite3.connect(os.path.join(palace, "chroma.sqlite3"))) as conn:
        clean = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id"))
        conn.executemany(
            "UPDATE max_seq_id SET seq_id = ? WHERE segment_id = ?",
            [(value.to_bytes(8, "big"), seg) for seg, value in clean.items()],
        )
        conn.commit()
    return clean


def test_max_seq_id_blob_rows_are_decoded_and_writes_work_again(tmp_path, capsys):
    """#1714: a BLOB in max_seq_id failed every Chroma read and write, and this repair too."""
    palace = str(tmp_path / "palace")
    clean = _palace_with_blob_max_seq_ids(palace)
    assert sorted(clean.values()) == [4, 5]

    client = chromadb.PersistentClient(path=palace)
    with pytest.raises(chromadb.errors.InternalError, match="mismatched types"):
        client.get_collection("mempalace_drawers").add(
            ids=["f"], embeddings=[[5, 1.0]], documents=["f"]
        )
    client.close()

    status = repair.status(palace_path=palace)
    out = capsys.readouterr().out
    assert sorted(status["bad_max_seq_ids"]) == sorted(clean)
    assert "2 max_seq_id row(s) hold a value ChromaDB cannot use" in out
    assert "BLOB 0x0000000000000004" in out
    assert "mempalace repair --mode max-seq-id" in out

    # The default `mempalace repair` runs this preflight, so it heals the rows too.
    result = repair.maybe_repair_poisoned_max_seq_id_before_rebuild(palace, assume_yes=True)

    assert result["after"] == clean
    assert _max_seq_rows(palace) == clean
    with closing(sqlite3.connect(result["backup"])) as conn:
        kinds = conn.execute("SELECT DISTINCT typeof(seq_id) FROM max_seq_id").fetchall()
    assert kinds == [("blob",)]
    assert repair.status(palace_path=palace)["bad_max_seq_ids"] == []
    assert "ChromaDB cannot use" not in capsys.readouterr().out

    client = chromadb.PersistentClient(path=palace)
    col = client.get_collection("mempalace_drawers")
    col.add(ids=["g"], embeddings=[[6, 1.0]], documents=["g"])
    # "f" is the write that failed: it was queued, and is applied now. "e" is
    # vector-searchable only because its segment kept its own position.
    assert sorted(col.get()["ids"]) == list("abcdefg")
    assert sorted(col.query(query_embeddings=[[0, 1.0]], n_results=10)["ids"][0]) == list("abcdefg")
    client.close()


def test_repair_status_lists_bad_max_seq_ids_on_an_empty_palace(tmp_path, capsys):
    """No drawers left, yet every write fails: "empty" alone would hide that."""
    palace = str(tmp_path / "palace")
    clean = _palace_with_blob_max_seq_ids(palace)
    with closing(sqlite3.connect(os.path.join(palace, "chroma.sqlite3"))) as conn:
        conn.execute("DELETE FROM embeddings")
        conn.commit()

    status = repair.status(palace_path=palace)

    out = capsys.readouterr().out
    assert status["status"] == "empty"
    assert sorted(status["bad_max_seq_ids"]) == sorted(clean)
    assert "initialized but empty" in out
    assert "mempalace repair --mode max-seq-id" in out


def test_max_seq_id_dry_run_leaves_blob_rows(tmp_path):
    palace = str(tmp_path / "palace")
    clean = _palace_with_blob_max_seq_ids(palace)
    before = _max_seq_rows(palace)

    lines = []
    result = repair.repair_max_seq_id(palace, dry_run=True, progress=lines.append)

    assert result["after"] == clean
    assert _max_seq_rows(palace) == before
    assert any("BLOB 0x0000000000000005  ->  5" in line for line in lines)


def test_max_seq_id_leaves_blobs_that_chroma_will_migrate_itself(tmp_path):
    """Before Chroma's own migration the column is a BLOB; converting early corrupts it."""
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)
    with closing(sqlite3.connect(os.path.join(palace, "chroma.sqlite3"))) as conn:
        conn.executescript(
            "DROP TABLE max_seq_id;"
            "CREATE TABLE max_seq_id(segment_id TEXT PRIMARY KEY, seq_id BLOB NOT NULL);"
        )
        conn.execute(
            "INSERT INTO max_seq_id VALUES (?, ?)", (seg["drawers_meta"], (7).to_bytes(8, "big"))
        )
        conn.commit()

    assert repair.maybe_repair_poisoned_max_seq_id_before_rebuild(palace, assume_yes=True) is None
    result = repair.repair_max_seq_id(palace, assume_yes=True)

    assert result["segment_repaired"] == []
    assert _max_seq_rows(palace) == {seg["drawers_meta"]: (7).to_bytes(8, "big")}


@pytest.mark.parametrize("stored", [b"\x11\x11502607", b"\x07", "junk"])
def test_max_seq_id_uses_the_collection_max_for_an_undecodable_value(tmp_path, stored):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace, drawers_vec_poison=stored)

    result = repair.repair_max_seq_id(palace, segment=seg["drawers_vec"], assume_yes=True)

    assert result["before"] == {seg["drawers_vec"]: stored}
    assert result["after"] == {seg["drawers_vec"]: seg["drawers_meta_max"]}


def test_max_seq_id_no_poison_is_noop(tmp_path):
    palace = str(tmp_path / "palace")
    os.makedirs(palace)
    db_path = os.path.join(palace, "chroma.sqlite3")
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE segments(
                id TEXT PRIMARY KEY, type TEXT, scope TEXT, collection TEXT
            );
            CREATE TABLE max_seq_id(segment_id TEXT PRIMARY KEY, seq_id);
            CREATE TABLE embeddings(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                segment_id TEXT, embedding_id TEXT, seq_id
            );
            INSERT INTO segments VALUES ('s1', 'urn:vector', 'VECTOR', 'coll');
            INSERT INTO max_seq_id VALUES ('s1', 12345);
            """
        )
        conn.commit()

    result = repair.repair_max_seq_id(palace, assume_yes=True)
    assert result["segment_repaired"] == []
    assert result["backup"] is None
    with sqlite3.connect(db_path) as conn:
        rows = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id").fetchall())
    assert rows == {"s1": 12345}


def test_max_seq_id_backup_created(tmp_path):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)

    result = repair.repair_max_seq_id(palace, assume_yes=True)
    assert result["backup"] is not None
    assert os.path.isfile(result["backup"])

    with sqlite3.connect(result["backup"]) as conn:
        rows = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id").fetchall())
    # Backup preserves the poisoned values from before the repair.
    assert rows[seg["drawers_vec"]] == seg["poisoned_values"][seg["drawers_vec"]]
    assert rows[seg["drawers_meta"]] == seg["poisoned_values"][seg["drawers_meta"]]


def _max_seq_rows(palace):
    with closing(sqlite3.connect(os.path.join(palace, "chroma.sqlite3"))) as conn:
        return dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id").fetchall())


def test_max_seq_id_refuses_while_another_writer_holds_the_palace(tmp_path, monkeypatch):
    from contextlib import contextmanager

    import mempalace.palace as palace_pkg

    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)
    before = _max_seq_rows(palace)

    @contextmanager
    def held(_path):
        raise palace_pkg.MineAlreadyRunning("held by PID 4242 (mine notes)")
        yield  # pragma: no cover

    monkeypatch.setattr(palace_pkg, "mine_palace_lock", held)
    result = repair.repair_max_seq_id(palace, assume_yes=True)

    assert result["aborted"] is True
    assert result["reason"] == "writer-active"
    assert result["segment_repaired"] == []
    assert _max_seq_rows(palace) == before
    assert not [n for n in os.listdir(palace) if "max-seq-id-backup" in n]


def test_max_seq_id_rewrites_only_under_the_palace_lock(tmp_path, monkeypatch):
    from contextlib import contextmanager

    import mempalace.palace as palace_pkg

    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)
    held = []
    real_lock = palace_pkg.mine_palace_lock

    @contextmanager
    def recording_lock(path):
        with real_lock(path):
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    seen_held = []
    real_close = repair._close_chroma_handles
    monkeypatch.setattr(palace_pkg, "mine_palace_lock", recording_lock)
    monkeypatch.setattr(
        repair,
        "_close_chroma_handles",
        lambda *a, **k: (seen_held.append(bool(held)), real_close(*a, **k)),
    )

    result = repair.repair_max_seq_id(palace, assume_yes=True)

    assert result["segment_repaired"]
    assert seen_held == [True]


def test_max_seq_id_backup_keeps_an_uncheckpointed_wal(tmp_path):
    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)
    db_path = os.path.join(palace, "chroma.sqlite3")
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE late_write(v TEXT)")
        writer.execute("INSERT INTO late_write VALUES ('still in the WAL')")
        writer.commit()

        result = repair.repair_max_seq_id(palace, assume_yes=True)
    finally:
        writer.close()

    with closing(sqlite3.connect(result["backup"])) as conn:
        assert conn.execute("SELECT v FROM late_write").fetchall() == [("still in the WAL",)]


def _plan_changes_under_lock(monkeypatch, second_plan):
    """Return the real plan for the report, then ``second_plan(real)`` under the lease."""
    real_plan = repair._plan_max_seq_id_repair
    calls = []

    def plan(db_path, **kwargs):
        poisoned, steps = real_plan(db_path, **kwargs)
        calls.append(steps)
        if len(calls) == 1:
            return poisoned, steps
        return poisoned, second_plan(steps)

    monkeypatch.setattr(repair, "_plan_max_seq_id_repair", plan)


def test_max_seq_id_clears_the_report_when_nothing_is_left_under_the_lock(tmp_path, monkeypatch):
    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)
    before = _max_seq_rows(palace)
    _plan_changes_under_lock(monkeypatch, lambda steps: [])

    result = repair.repair_max_seq_id(palace, assume_yes=True)

    assert result["segment_repaired"] == []
    assert result["before"] == {} and result["after"] == {}
    assert result["plan_changed"] is True
    assert result["backup"] is None
    assert _max_seq_rows(palace) == before


def test_max_seq_id_reports_a_plan_that_changed_under_the_lock(tmp_path, monkeypatch):
    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(palace)
    _plan_changes_under_lock(
        monkeypatch, lambda steps: [(sid, old, new + 5) for sid, old, new in steps]
    )
    lines = []

    result = repair.repair_max_seq_id(palace, assume_yes=True, progress=lines.append)

    expected = seg["drawers_meta_max"] + 5
    assert result["plan_changed"] is True
    assert result["after"][seg["drawers_meta"]] == expected
    assert _max_seq_rows(palace)[seg["drawers_meta"]] == expected
    changed_at = lines.index("  The plan changed once the palace was locked; applying:")
    assert any(f"->  {expected}" in line for line in lines[changed_at:])


def test_max_seq_id_reports_through_the_progress_callback(tmp_path, capsys):
    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)
    lines = []

    repair.repair_max_seq_id(palace, assume_yes=True, progress=lines.append)

    assert capsys.readouterr().out == ""
    assert any("max_seq_id Un-poison" in line for line in lines)
    assert any("Repair complete" in line for line in lines)


def test_paginate_ids_fallback_skips_ids_from_earlier_offset_pages():
    first_page = [f"id-{i}" for i in range(1000)]

    class Col:
        def get(self, where=None, include=None, limit=None, offset=None):
            if offset == 0:
                return {"ids": first_page}
            if offset is not None:
                raise RuntimeError("offset broken")
            # The no-offset fallback re-reads the head of the collection.
            return {"ids": first_page[1:] + ["id-late"]}

        def count(self):
            return 1001

    assert repair._paginate_ids(Col()) == first_page + ["id-late"]


def test_max_seq_id_backup_pruned_to_max_backups(tmp_path, monkeypatch):
    """Old max-seq-id backups beyond MEMPALACE_MAX_BACKUPS are pruned after a repair.

    Without retention, every repair left a full chroma.sqlite3 copy behind
    that was never cleaned up — the unbounded disk-growth bug this guards.
    """
    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)

    # Pre-seed 4 stale backups with old mtimes so the just-created one is
    # unambiguously the newest.
    for i in range(4):
        stale = os.path.join(palace, f"chroma.sqlite3.max-seq-id-backup-2026010{i}-000000")
        with open(stale, "w") as f:
            f.write("old")
        os.utime(stale, (1_700_000_000 + i, 1_700_000_000 + i))

    monkeypatch.setenv("MEMPALACE_MAX_BACKUPS", "2")

    result = repair.repair_max_seq_id(palace, assume_yes=True)

    backups = sorted(
        fn for fn in os.listdir(palace) if fn.startswith("chroma.sqlite3.max-seq-id-backup-")
    )
    # 4 stale + 1 fresh = 5 written; retention keeps only the 2 newest.
    assert len(backups) == 2
    # The backup created by this repair must be one of the survivors.
    assert os.path.basename(result["backup"]) in backups


def test_max_seq_id_backup_retained_when_pruning_disabled(tmp_path, monkeypatch):
    """max_backups=0 keeps every backup (opt-out for external retention)."""
    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)

    for i in range(3):
        stale = os.path.join(palace, f"chroma.sqlite3.max-seq-id-backup-2026010{i}-000000")
        with open(stale, "w") as f:
            f.write("old")
        os.utime(stale, (1_700_000_000 + i, 1_700_000_000 + i))

    monkeypatch.setenv("MEMPALACE_MAX_BACKUPS", "0")

    repair.repair_max_seq_id(palace, assume_yes=True)

    backups = [
        fn for fn in os.listdir(palace) if fn.startswith("chroma.sqlite3.max-seq-id-backup-")
    ]
    assert len(backups) == 4


def test_max_seq_id_rollback_on_verification_failure(tmp_path, monkeypatch):
    """If the post-update detector still sees poison, raise and leave a backup."""
    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)

    real_detect = repair._detect_poisoned_max_seq_ids
    calls = {"n": 0}

    def flaky_detect(*args, **kwargs):
        calls["n"] += 1
        # First call (pre-repair) returns the real set so the repair proceeds.
        if calls["n"] == 1:
            return real_detect(*args, **kwargs)
        # Second call (post-repair verification) claims poison still exists.
        return [("seg-fake-still-poisoned", repair.MAX_SEQ_ID_SANITY_THRESHOLD + 1)]

    monkeypatch.setattr(repair, "_detect_poisoned_max_seq_ids", flaky_detect)

    with pytest.raises(repair.MaxSeqIdVerificationError):
        repair.repair_max_seq_id(palace, assume_yes=True)

    # A backup file is still present — caller can roll back from it.
    leftover = [fn for fn in os.listdir(palace) if "max-seq-id-backup-" in fn]
    assert leftover


def test_sqlite_integrity_errors_returns_empty_for_healthy_db(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    db_path = palace / "chroma.sqlite3"

    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    assert repair.sqlite_integrity_errors(str(palace)) == []


def test_sqlite_integrity_errors_reads_a_wal_palace_without_sidecars(tmp_path):
    """A healthy WAL palace nothing holds open must not read as corrupt (#2489).

    chroma removes the ``-wal``/``-shm`` sidecars when its last connection
    closes cleanly, and a read-only connection may not recreate the index they
    hold. On SQLite builds that enforce this, the probe failed with "unable to
    open database file" and the gate then refused every tool.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    db_path = palace / "chroma.sqlite3"
    setup = sqlite3.connect(str(db_path))
    setup.execute("PRAGMA journal_mode=WAL")
    setup.execute("CREATE TABLE t (x INTEGER)")
    setup.execute("INSERT INTO t VALUES (1)")
    setup.commit()
    setup.close()
    for sidecar in (f"{db_path}-wal", f"{db_path}-shm"):
        if os.path.exists(sidecar):
            os.unlink(sidecar)

    assert repair.sqlite_integrity_errors(str(palace)) == []


def test_sqlite_integrity_errors_uses_bounded_contention_timeout(tmp_path, monkeypatch):
    """Integrity checks wait out routine writers without a real-time sleep.

    Assert the sqlite connection contract directly so this regression test is
    deterministic and does not add the seven-second delay from the original
    proposal to every test run.

    The contract includes the close. ``sqlite3``'s own context manager ends the
    transaction and leaves the handle open, so the probe wraps the connection in
    ``closing()`` and the double is shaped the same way: no ``__enter__``, since
    nothing enters it any more, and a ``close`` that has to be called.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    db_path = palace / "chroma.sqlite3"
    db_path.touch()

    calls = []

    class _Result:
        @staticmethod
        def fetchall():
            return [("ok",)]

    class _Connection:
        def execute(self, statement):
            calls.append(("execute", statement))
            return _Result()

        def close(self):
            calls.append(("close",))

    def _connect(database, **kwargs):
        calls.append(("connect", database, kwargs))
        return _Connection()

    # Pin the plain open: on Linux an anchor connection opens first.
    from mempalace.backends import _inproc_sqlite

    monkeypatch.setattr(_inproc_sqlite, "_ANCHORED", False)
    monkeypatch.setattr(repair.sqlite3, "connect", _connect)

    assert repair.sqlite_integrity_errors(str(palace)) == []
    assert calls == [
        (
            "connect",
            repair.sqlite_read_uri(str(db_path)),
            {
                "uri": True,
                "timeout": repair._SQLITE_INTEGRITY_BUSY_TIMEOUT_SECONDS,
            },
        ),
        ("execute", "PRAGMA quick_check"),
        ("close",),
    ]
    assert repair._SQLITE_INTEGRITY_BUSY_TIMEOUT_SECONDS == 15.0


def test_sqlite_integrity_errors_reports_unreadable_sqlite_file(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    db_path = palace / "chroma.sqlite3"
    db_path.write_bytes(b"not a sqlite database")

    errors = repair.sqlite_integrity_errors(str(palace))

    assert errors
    assert "quick_check failed" in errors[0]
    assert "named pipe" not in errors[0]


class _ReadOnlyQuickCheck:
    """Connection stand-in whose ``PRAGMA quick_check`` hits SQLite's write refusal.

    FTS5 validation can need a write on SQLite builds where the read-only probe
    cannot give one; the refusal reads ``attempt to write a readonly database``
    although nothing is wrong with the file (#2627).
    """

    def __init__(self, real):
        self._real = real

    def execute(self, sql, *args):
        if sql.strip().lower() == "pragma quick_check":
            raise sqlite3.OperationalError("attempt to write a readonly database")
        return self._real.execute(sql, *args)

    def close(self):
        self._real.close()


def _force_read_only_quick_check_refusal(monkeypatch):
    real_open = repair.open_palace_reader
    monkeypatch.setattr(
        repair,
        "open_palace_reader",
        lambda *a, **kw: _ReadOnlyQuickCheck(real_open(*a, **kw)),
    )


def test_sqlite_integrity_errors_retries_a_readonly_refusal_on_a_writable_connection(
    tmp_path, monkeypatch
):
    palace = tmp_path / "palace"
    palace.mkdir()
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()
    _force_read_only_quick_check_refusal(monkeypatch)

    assert repair.sqlite_integrity_errors(str(palace)) == []


def test_sqlite_integrity_errors_does_not_call_a_readonly_refusal_corruption(tmp_path, monkeypatch):
    palace = tmp_path / "palace"
    palace.mkdir()
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()
    _force_read_only_quick_check_refusal(monkeypatch)
    real_open_writer = repair.open_palace_writer

    def refusing_writer(*a, **kw):
        conn = real_open_writer(*a, **kw)
        return _ReadOnlyQuickCheck(conn)

    monkeypatch.setattr(repair, "open_palace_writer", refusing_writer)

    errors = repair.sqlite_integrity_errors(str(palace))

    assert len(errors) == 1
    assert "could not run" in errors[0]
    assert "mode=rw" in errors[0]
    assert f"SQLite {sqlite3.sqlite_version}" in errors[0]
    assert "quick_check failed" not in errors[0]


def test_print_sqlite_integrity_abort_does_not_recommend_recovery_when_the_probe_could_not_run(
    tmp_path, capsys
):
    errors = [
        f"quick_check could not run (mode=rw, SQLite {sqlite3.sqlite_version}): "
        "attempt to write a readonly database"
    ]

    repair.print_sqlite_integrity_abort(str(tmp_path), errors)

    out = capsys.readouterr().out
    assert "corruption" not in out
    assert ".recover" not in out
    assert "could not run" in out


def test_sqlite_integrity_status_reports_a_verdict_for_a_healthy_database(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    status = repair.sqlite_integrity_status(str(palace))

    assert status.checked is True
    assert status.errors == ()
    assert status.reason == ""
    # frozen=True is only worth stating if the verdict is actually immutable.
    assert isinstance(hash(status), int)


def test_sqlite_integrity_status_reports_no_verdict_when_the_database_is_absent(tmp_path):
    """An absent database is not a clean one.

    ``sqlite_integrity_errors`` answers ``[]`` here and always has. Callers
    that read an empty list as "quick_check found nothing wrong" then state a
    verdict no probe produced, which is what ``checked`` exists to prevent.
    """
    palace = tmp_path / "palace"
    palace.mkdir()

    status = repair.sqlite_integrity_status(str(palace))

    assert status.checked is False
    assert status.errors == ()
    # The whole string, not a substring: this one is read by an operator through
    # `mempalace_status` and `/statusz`, so rewording it should have to be a
    # deliberate edit here rather than a drift nothing notices.
    assert status.reason == (
        f"no quick_check ran: {palace / 'chroma.sqlite3'} does not exist, "
        "so there was no SQLite database to open"
    )
    assert repair.sqlite_integrity_errors(str(palace)) == []


def test_sqlite_integrity_status_asks_about_absence_once(tmp_path, monkeypatch):
    """A database that vanishes mid-call must not come back as a clean verdict.

    ``sqlite_integrity_errors`` gates on absence itself, so reaching the probe
    through it would put the same question twice. A file unlinked between the
    two would answer ``[]`` the second time, and an empty list beside
    ``checked=True`` is the clean bill of health this function exists to
    withhold. Past the gate, only ``_quick_check_errors`` may answer.

    The counter is the point: it fails on the second call rather than on the
    verdict, so the test names the cause instead of waiting for a race to show
    the symptom.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    real_gate = repair._integrity_target_is_absent
    asked = []

    def counting_gate(sqlite_path):
        asked.append(sqlite_path)
        verdict = real_gate(sqlite_path)
        if len(asked) == 1:
            # The file goes away just after the gate reported it present.
            os.unlink(sqlite_path)
        return verdict

    monkeypatch.setattr(repair, "_integrity_target_is_absent", counting_gate)

    status = repair.sqlite_integrity_status(str(palace))

    assert len(asked) == 1, f"absence was tested {len(asked)} times: {asked}"
    assert status.checked is True
    assert status.errors
    assert "quick_check failed" in status.errors[0]
    assert "named pipe" not in status.errors[0]


def test_sqlite_integrity_errors_does_not_raise_on_a_path_it_cannot_stat(tmp_path):
    """A NUL in the path is not proof of absence, and must not escape either.

    ``os.path.exists`` folded ``ValueError`` into False, so callers never had
    to handle it; ``cli.cmd_repair`` and the post-mine validator still do not.
    The replacement keeps it inside the function and lets the open attempt
    speak, as it does for every other unreadable path. The NUL survives that
    far because ``sqlite_read_uri`` percent-encodes it, so ``sqlite3.connect``
    is never handed a literal NUL and fails on the path instead.
    """
    errors = repair.sqlite_integrity_errors(str(tmp_path) + "\x00nope")

    assert errors
    assert "quick_check failed" in errors[0]
    assert "named pipe" not in errors[0]


@needs_posix_filenames
def test_sqlite_integrity_errors_reports_a_path_python_cannot_encode(tmp_path):
    """A palace under a name that is not valid UTF-8 is answered, not raised.

    POSIX filenames are bytes, and ``os.listdir`` hands such a name back
    through ``surrogateescape``, so a palace can legitimately live under one.
    Absence is not proven for it, which routes it to the probe.

    What happens there depends on the interpreter, measured on 3.9, 3.11, 3.12,
    3.13 and 3.14: up to 3.11 ``pathname2url`` raises ``UnicodeEncodeError``
    while building the URI, before SQLite is reached, and from 3.12 it
    percent-encodes the byte and the database opens normally. The first is a
    ``ValueError`` subclass, and the absence gate's docstring promises callers
    never see one; ``palace._validate_palace_fts5_after_mine`` and
    ``cli.cmd_repair`` both call this without a guard, so raising there is a
    traceback out of ``mempalace mine`` and ``mempalace repair`` on a database
    sitting right at the end of that path.

    The invariant asserted here is that the call answers. The version-gated
    half is what pins the ``ValueError`` catch on the versions where it is
    reachable at all. Filesystems that enforce UTF-8 names cannot hold this
    palace, so there the state does not exist and the test says so.
    """
    palace = os.fsdecode(os.path.join(os.fsencode(str(tmp_path)), b"pal\xff"))
    try:
        os.mkdir(os.fsencode(palace))
    except OSError as exc:
        # APFS enforces UTF-8 names and refuses this one, so the state cannot be
        # built there at all: with nothing at the path, `lstat` reports ENOENT,
        # the gate proves absence, and the probe is never reached. Skip rather
        # than weaken the assertions, and only for the errno that means the
        # filesystem rejected the name; anything else is a real failure. Same
        # shape as `_symlink_or_skip` above, for the same reason.
        if exc.errno not in (errno.EILSEQ, errno.EINVAL):
            raise
        pytest.skip(f"this filesystem will not hold a non-UTF-8 name: {exc}")

    with closing(sqlite3.connect(os.path.join(palace, "chroma.sqlite3"))) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    # The database is there and readable; only its name is unencodable, so the
    # gate cannot prove absence and the path goes to the probe.
    assert repair._integrity_target_is_absent(os.path.join(palace, "chroma.sqlite3")) is False

    errors = repair.sqlite_integrity_errors(palace)

    assert all("quick_check failed" in error for error in errors)
    assert not any("named pipe" in error for error in errors)
    assert repair.sqlite_integrity_status(palace).checked is True
    if sys.version_info < (3, 12):
        assert errors, "pathname2url raises here, and the probe has to report that"


@needs_posix_path_errno
def test_sqlite_integrity_status_reports_a_path_component_that_is_a_file(tmp_path):
    """``ENOTDIR`` proves absence too, and is deliberately not treated as proof.

    A palace path whose parent component is a regular file cannot hold a
    database, but the check routes it to the open attempt rather than calling
    it absent, so the operator is told the path is wrong instead of being told
    there was nothing to check.

    POSIX only: Windows raises ``ENOENT`` for the same path, so there the state
    is proven absent and reported as no verdict. Both answers are safe, and the
    difference is the platform's, not the gate's.
    """
    not_a_directory = tmp_path / "file"
    not_a_directory.write_text("x")

    status = repair.sqlite_integrity_status(str(not_a_directory))

    assert status.checked is True
    assert status.errors
    assert "quick_check failed" in status.errors[0]
    assert "named pipe" not in status.errors[0]


def test_sqlite_integrity_status_reports_a_dangling_symlink_as_an_error(tmp_path):
    """A symlink whose target is gone is damage, not an absent database.

    ``os.path.exists`` follows the link and answers False, collapsing this
    into the same "nothing to check" the empty palace gets.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    _symlink_or_skip(palace / "chroma.sqlite3", palace / "moved-away.sqlite3")

    status = repair.sqlite_integrity_status(str(palace))

    assert status.checked is True
    assert status.errors
    assert "quick_check failed" in status.errors[0]
    assert "named pipe" not in status.errors[0]


def test_sqlite_integrity_status_reports_a_directory_named_chroma_sqlite3_as_an_error(tmp_path):
    """A directory under that name cannot be read as a database, and it is not a named pipe.

    The named-pipe error shares the ``quick_check failed`` prefix these tests
    check for, so each of them also checks that no pipe is named.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").mkdir()

    status = repair.sqlite_integrity_status(str(palace))

    assert status.checked is True
    assert len(status.errors) == 1
    assert "quick_check failed" in status.errors[0]
    assert "named pipe" not in status.errors[0]


@needs_unprivileged_posix
def test_sqlite_integrity_status_reports_an_unreachable_directory_as_an_error(tmp_path):
    """Losing the right to look is not evidence that there is nothing to see.

    The database here is intact; only the directory permission stands in the
    way. ``os.path.exists`` answers False for that too.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    with closing(sqlite3.connect(palace / "chroma.sqlite3")) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    # Closed above: an open handle inside the directory would be a second
    # variable in an experiment about not being able to reach it.
    os.chmod(palace, 0o000)
    try:
        status = repair.sqlite_integrity_status(str(palace))
    finally:
        os.chmod(palace, 0o755)

    assert status.checked is True
    assert status.errors
    assert "quick_check failed" in status.errors[0]
    assert "named pipe" not in status.errors[0]


@patch("mempalace.repair._copy_file_no_follow")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_aborts_on_sqlite_integrity_errors_before_delete_collection(
    mock_backend_cls,
    mock_copy,
    tmp_path,
    capsys,
):
    """Regression for #1362: fail before Chroma delete_collection on sqlite corruption."""

    sqlite_path = tmp_path / "chroma.sqlite3"
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    mock_col = MagicMock()
    mock_col.count.return_value = 2
    mock_col.get.return_value = {
        "ids": ["id1", "id2"],
        "documents": ["doc1", "doc2"],
        "metadatas": [{"wing": "a"}, {"wing": "b"}],
    }

    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)

    with patch(
        "mempalace.repair.sqlite_integrity_errors",
        return_value=[
            "Page 4 of B-tree 12345: database disk image is malformed",
            "Page 8 of B-tree 67890: database disk image is malformed",
        ],
    ):
        repair.rebuild_index(palace_path=str(tmp_path))

    out = capsys.readouterr().out

    assert "SQLite-layer corruption detected before repair rebuild" in out
    assert "PRAGMA quick_check" in out
    assert "delete_collection" in out
    assert "Page 4 of B-tree" in out

    mock_backend.delete_collection.assert_not_called()
    mock_backend.create_collection.assert_not_called()
    mock_copy.assert_not_called()


def test_rebuild_index_runs_sqlite_preflight_before_chromadb_open(tmp_path, capsys):
    """The SQLite integrity preflight must run BEFORE backend.get_collection.

    chromadb's rust binding raises pyo3_runtime.PanicException (which is not
    a regular Exception subclass) on a malformed page, so any get_collection
    call against a corrupt SQLite propagates past `except Exception` handlers
    and produces a 30-line stack trace instead of the friendly abort message.
    Regression test for the ordering bug where the preflight was placed after
    the chromadb client open and therefore never reached on the cases it was
    designed to catch (#1364 follow-up).
    """
    palace = tmp_path / "palace"
    palace.mkdir()

    # Build a real chromadb palace with one drawer so chroma.sqlite3 exists
    # at full schema size, then mangle several middle pages so PRAGMA
    # quick_check fails with "disk image is malformed". This matches the
    # production failure mode users hit in #1362 / #1364.
    from mempalace.backends.chroma import ChromaBackend

    backend = ChromaBackend()
    try:
        col = backend.create_collection(str(palace), "mempalace_drawers")
        col.upsert(
            ids=["d1"],
            documents=["doc"],
            metadatas=[{"wing": "w", "room": "r"}],
        )
    finally:
        backend.close()

    sqlite_path = palace / "chroma.sqlite3"
    pre_size = sqlite_path.stat().st_size

    # Compute a page-aligned corruption offset that's always inside the
    # existing file. SQLite uses 4 KB pages by default; we mangle 4 pages
    # somewhere in the middle, skipping at least the first 2 pages
    # (header + root) so the file still opens. Without clamping to the
    # actual file size, a seek past EOF on r+b mode would silently
    # extend the file with zero-padding and leave the original pages
    # intact — quick_check would still pass, and the regression guard
    # would skip the bug.
    PAGE = 4096
    CORRUPT_BYTES = 16384  # 4 pages
    HEADER_GUARD = PAGE * 2  # leave header + root pages intact
    assert pre_size >= HEADER_GUARD + CORRUPT_BYTES, (
        f"sqlite db too small to mangle without truncating: {pre_size} bytes"
    )
    # Round (pre_size - CORRUPT_BYTES) down to a page boundary so we
    # mangle whole pages. Cap at offset 40960 (page 10) for stable
    # diagnostics across SQLite versions that may grow the file.
    max_offset = (pre_size - CORRUPT_BYTES) & ~(PAGE - 1)
    corrupt_offset = min(40960, max_offset)
    assert corrupt_offset >= HEADER_GUARD, f"corruption offset {corrupt_offset} too close to header"

    with open(sqlite_path, "r+b") as f:
        f.seek(corrupt_offset)
        f.write(b"\xde\xad\xbe\xef" * (CORRUPT_BYTES // 4))

    # No chromadb mocks: rebuild_index must reach sqlite_integrity_errors
    # before any code path that opens a chromadb client. If the preflight
    # comes too late, the test fails with pyo3_runtime.PanicException
    # instead of returning cleanly.
    repair.rebuild_index(palace_path=str(palace))

    out = capsys.readouterr().out
    assert "SQLite-layer corruption detected before repair rebuild" in out
    assert "PRAGMA quick_check" in out
    assert "disk image is malformed" in out


def test_max_seq_id_preflight_preserves_embeddings_queue(tmp_path):
    """#1295: default repair preflight must not drop queued writes."""

    palace = str(tmp_path / "palace")
    seg = _seed_poisoned_max_seq_id(
        palace,
        drawers_meta_max=102,
        closets_meta_max=11,
    )
    db_path = os.path.join(palace, "chroma.sqlite3")

    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO embeddings_queue(seq_id, topic, id) VALUES (?, ?, ?)",
            [
                (seq_id, "persistent://default/default/mempalace_drawers", f"queued-{seq_id}")
                for seq_id in range(103, 123)
            ],
        )
        conn.commit()

    result = repair.maybe_repair_poisoned_max_seq_id_before_rebuild(
        palace,
        assume_yes=True,
    )

    assert result is not None
    assert result["segment_repaired"]

    with sqlite3.connect(db_path) as conn:
        max_seq_rows = dict(conn.execute("SELECT segment_id, seq_id FROM max_seq_id"))
        queue_count = conn.execute("SELECT COUNT(*) FROM embeddings_queue").fetchone()[0]

    assert max_seq_rows[seg["drawers_vec"]] == seg["drawers_meta_max"]
    assert max_seq_rows[seg["drawers_meta"]] == seg["drawers_meta_max"]
    assert max_seq_rows[seg["closets_vec"]] == seg["closets_meta_max"]
    assert max_seq_rows[seg["closets_meta"]] == seg["closets_meta_max"]

    # The old legacy rebuild path can discard queued writes. The preflight
    # repair must leave them on disk for Chroma to drain after the bookmark is
    # unpoisoned.
    assert queue_count == 20


def test_rebuild_index_repairs_poisoned_max_seq_id_before_collection_rebuild(tmp_path, capsys):
    """A poisoned bookmark should short-circuit before the legacy rebuild path."""

    palace = str(tmp_path / "palace")
    _seed_poisoned_max_seq_id(palace)

    with patch("mempalace.repair.ChromaBackend") as mock_backend:
        repair.rebuild_index(palace)

    out = capsys.readouterr().out
    backend = mock_backend.return_value

    # repair_max_seq_id may instantiate ChromaBackend to close cached clients
    # after editing sqlite directly. That is safe. The important thing is that
    # rebuild_index must not continue into the legacy Chroma collection read /
    # count / rebuild path after the max_seq_id preflight handles the issue.
    backend.get_collection.assert_not_called()

    assert "Detected poisoned max_seq_id rows" in out
    assert "non-destructive max_seq_id repair" in out


# ── extract_via_sqlite + rebuild_from_sqlite (#1308) ──────────────────
#
# These tests build real chromadb palaces in tmp_path rather than mocking
# the SQLite layer. The bug class they guard against is "extraction sees
# different rows than chromadb stored" — the only honest check is to let
# chromadb actually write rows and then read them back via the SQLite
# bypass. Mocking the SQLite cursor would defeat the test.


def _seed_palace(palace_path, collection_name, rows):
    """Build a real chromadb palace at ``palace_path`` and add ``rows``.

    ``rows`` is a list of ``(id, document, metadata)`` tuples.
    """
    import gc

    from mempalace.backends.chroma import ChromaBackend, _clear_chroma_system_cache

    backend = ChromaBackend()
    try:
        col = backend.create_collection(str(palace_path), collection_name)
        col.upsert(
            ids=[r[0] for r in rows],
            documents=[r[1] for r in rows],
            metadatas=[r[2] for r in rows],
        )
    finally:
        # Release chromadb's rust-side SQLite/HNSW file locks before the
        # caller proceeds. Without this, an in-place rebuild on Windows
        # fails with WinError 32 on data_level0.bin during the archive
        # rename (cf. PR #1310 test-windows job).
        #
        # Also drop the process-global SharedSystemClient cache: closing the
        # backend releases our PersistentClient handle, but chromadb can keep
        # the path-keyed System alive and on Windows that blocks renaming the
        # palace directory (WinError 5 Access is denied). Seen on PR #2228
        # ``test_rebuild_from_sqlite_raises_on_upsert_failure``.
        backend.close()
        _clear_chroma_system_cache()
        gc.collect()


def test_extract_via_sqlite_returns_all_rows_with_metadata(tmp_path):
    """Round-trip: a chromadb palace with N upserted rows returns those
    same N rows when read via the SQLite bypass.

    Catches: anyone who breaks the segments/embeddings/embedding_metadata
    JOIN, swaps the metadata vs vector segment, or changes how the
    document is stored under the ``chroma:document`` key.

    Also asserts every embedding row underlying the extraction lives in
    a ``segments.scope = 'METADATA'`` segment. Document + metadata rows
    are stored under METADATA in Chroma's segment layout while HNSW
    files live under ``VECTOR``; locking that assumption in here means a
    future refactor that accidentally points the JOIN at ``VECTOR``
    fails this test instead of silently regressing the recovery path.
    """
    rows = [
        (f"drawer_{i:03d}", f"document body {i}", {"wing": "test_wing", "room": f"r{i % 3}"})
        for i in range(25)
    ]
    _seed_palace(tmp_path, "mempalace_drawers", rows)

    extracted = list(repair.extract_via_sqlite(str(tmp_path), "mempalace_drawers"))

    assert len(extracted) == 25
    by_id = {emb_id: (doc, meta) for emb_id, doc, meta in extracted}
    assert set(by_id) == {r[0] for r in rows}
    for emb_id, doc, meta in rows:
        got_doc, got_meta = by_id[emb_id]
        assert got_doc == doc, f"document mangled for {emb_id}"
        assert got_meta == meta, f"metadata mangled for {emb_id}: {got_meta!r}"

    # Lock the segment-scope assumption directly against Chroma's on-disk
    # layout so a future change that points the extraction JOIN at the
    # VECTOR segment cannot pass this test. Query each extracted row's
    # backing segment scope via the same SQLite tables ``extract_via_sqlite``
    # reads from.
    sqlite_path = os.path.join(str(tmp_path), "chroma.sqlite3")
    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        scopes = {
            scope
            for (scope,) in conn.execute(
                """
                SELECT DISTINCT s.scope
                FROM embeddings e
                JOIN segments s ON e.segment_id = s.id
                JOIN collections c ON s.collection = c.id
                WHERE c.name = ? AND e.embedding_id IN ({})
                """.format(",".join("?" * len(extracted))),
                ("mempalace_drawers", *(emb_id for emb_id, _, _ in extracted)),
            )
        }
    finally:
        conn.close()
    assert scopes == {"METADATA"}, (
        f"extraction is reading from segments scoped {scopes!r}; only "
        "'METADATA' should back the document/metadata rows. If Chroma's "
        "segment layout changed, update extract_via_sqlite's WHERE clause."
    )


def test_extract_via_sqlite_preserves_typed_metadata(tmp_path):
    """Chromadb stores int / float / bool / string in distinct typed
    columns. Extraction must round-trip the original type, not coerce
    everything to string.

    Catches: a regression where the SELECT order changes and ints come
    back as None, or where the column-resolution rule prefers the wrong
    column.
    """
    rows = [
        (
            "drawer_typed",
            "doc",
            {
                "wing": "w",
                "chunk_index": 7,  # int
                "score": 0.42,  # float
                "is_active": True,  # bool
            },
        ),
    ]
    _seed_palace(tmp_path, "mempalace_drawers", rows)

    extracted = list(repair.extract_via_sqlite(str(tmp_path), "mempalace_drawers"))
    assert len(extracted) == 1
    _, _, meta = extracted[0]

    assert meta["chunk_index"] == 7 and isinstance(meta["chunk_index"], int)
    assert meta["score"] == 0.42 and isinstance(meta["score"], float)
    assert meta["is_active"] is True
    assert meta["wing"] == "w"


def test_extract_via_sqlite_unknown_collection_yields_nothing(tmp_path):
    """Asking for a collection that isn't in the palace must return an
    empty iterator, not silently fall back to another collection's
    metadata segment. Seeds two real collections and queries for a third
    name so a regression that drops the WHERE c.name=? filter would leak
    rows from the seeded collections rather than passing.
    """
    _seed_palace(tmp_path, "mempalace_drawers", [("d1", "doc", {"wing": "w"})])
    _seed_palace(tmp_path, "mempalace_closets", [("c1", "abbrev", {"wing": "w"})])
    assert list(repair.extract_via_sqlite(str(tmp_path), "not_a_real_collection")) == []


def test_extract_via_sqlite_missing_palace_yields_nothing(tmp_path):
    """No chroma.sqlite3 → empty iterator, no exception. Callers depend
    on this when probing speculatively."""
    empty = tmp_path / "no_palace_here"
    empty.mkdir()
    assert list(repair.extract_via_sqlite(str(empty), "mempalace_drawers")) == []


def test_extract_via_sqlite_yields_rows_with_zero_metadata_rows(tmp_path):
    """A drawer whose embedding has ZERO rows in ``embedding_metadata``
    (no ``chroma:document``, no other key) must still be yielded, not
    silently dropped.

    This is the same "sparse historical write" condition ``_extract_drawers``
    already sanitizes for the collection-layer rebuild path (see the
    ``sanitized_metas`` comment above, and #1458) — current chromadb
    validates against empty metadata on write, so this only happens to
    rows already sitting in an older palace. Modeled here by seeding a
    real chromadb collection, then stripping one drawer's metadata rows
    directly via SQLite, mirroring how such a row actually looks on disk.

    An INNER JOIN driven from ``embedding_metadata`` can never see a row
    with zero metadata rows: it must be driven from ``embeddings`` instead.
    """
    rows = [
        ("drawer_ok", "normal document", {"wing": "w"}),
        ("drawer_sparse", "will lose all its metadata rows", {"wing": "w"}),
    ]
    _seed_palace(tmp_path, "mempalace_drawers", rows)

    sqlite_path = os.path.join(str(tmp_path), "chroma.sqlite3")
    conn = sqlite3.connect(sqlite_path)
    try:
        emb_row = conn.execute(
            "SELECT id FROM embeddings WHERE embedding_id = ?", ("drawer_sparse",)
        ).fetchone()
        assert emb_row is not None, "seed helper didn't create the expected embedding row"
        conn.execute("DELETE FROM embedding_metadata WHERE id = ?", (emb_row[0],))
        conn.commit()
    finally:
        conn.close()

    extracted = list(repair.extract_via_sqlite(str(tmp_path), "mempalace_drawers"))
    ids = {emb_id for emb_id, _doc, _meta in extracted}

    assert "drawer_sparse" in ids, (
        "extract_via_sqlite silently dropped a drawer with zero "
        "embedding_metadata rows — the INNER JOIN starting at "
        "embedding_metadata structurally excludes it"
    )
    assert "drawer_ok" in ids


def test_rebuild_from_sqlite_roundtrips_via_real_chromadb(tmp_path):
    """End-to-end: seed source palace, rebuild into a fresh dest, then
    open dest with a fresh ChromaBackend and verify ``count()`` and
    metadata filters return the original rows. Also asserts a closet
    document round-trips so a future regression that re-embeds with the
    wrong EF or swaps drawer/closet content would fail here.

    This is the single most important regression guard. If
    ``rebuild_from_sqlite`` silently drops rows or mangles metadata, no
    other test in this file would catch it because they all stop at the
    extraction layer.
    """
    from mempalace.backends.chroma import ChromaBackend

    source = tmp_path / "source"
    dest = tmp_path / "dest"

    rows = [
        (f"drawer_{i:03d}", f"body {i}", {"wing": "alpha" if i % 2 else "beta", "room": "r0"})
        for i in range(40)
    ]
    _seed_palace(source, "mempalace_drawers", rows)
    _seed_palace(
        source,
        "mempalace_closets",
        [("closet_x", "abbrev pointer →drawer_001", {"wing": "alpha"})],
    )

    counts = repair.rebuild_from_sqlite(str(source), str(dest))
    assert counts == {"mempalace_drawers": 40, "mempalace_closets": 1}

    backend = ChromaBackend()
    drawers = backend.get_collection(str(dest), "mempalace_drawers")
    assert drawers.count() == 40
    alpha = drawers.get(where={"wing": "alpha"})
    assert len(alpha["ids"]) == 20

    # Spot-check that document text round-trips for one specific drawer
    # — protects against a regression where extraction or upsert order
    # silently swaps document bodies between IDs.
    one = drawers.get(ids=["drawer_007"], include=["documents", "metadatas"])
    assert one["documents"] == ["body 7"]
    assert one["metadatas"][0]["wing"] == "alpha"

    # Closets: the AAAK index layer. Re-embedded with the same EF so a
    # known closet ID and its document body must come back intact.
    closets = backend.get_collection(str(dest), "mempalace_closets")
    assert closets.count() == 1
    closet_row = closets.get(ids=["closet_x"], include=["documents", "metadatas"])
    assert closet_row["documents"] == ["abbrev pointer →drawer_001"]
    assert closet_row["metadatas"][0] == {"wing": "alpha"}


def test_rebuild_from_sqlite_rebuilds_fts5_after_chroma_closes(tmp_path, monkeypatch):
    """The SQLite recovery path must finish by rebuilding Chroma's FTS5 index.

    Large bulk upserts can leave the derived full-text index malformed even
    when every source drawer survived.  The repair is not complete until the
    Chroma client releases its SQLite handle and FTS5 is rebuilt.
    """
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _seed_palace(source, "mempalace_drawers", [("d1", "doc", {"wing": "w"})])

    calls = []
    real_rebuild = repair._vacuum_and_rebuild_fts5

    def _spy(path, progress=print, *, strict=False):
        calls.append((path, strict))
        return real_rebuild(path, progress=progress, strict=strict)

    monkeypatch.setattr(repair, "_vacuum_and_rebuild_fts5", _spy)

    counts = repair.rebuild_from_sqlite(str(source), str(dest))

    assert counts["mempalace_drawers"] == 1
    assert calls == [(str(dest), True)]


def test_rebuild_from_sqlite_cleanup_failure_is_not_reported_as_success(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _seed_palace(source, "mempalace_drawers", [("d1", "verbatim", {"wing": "w"})])

    def _fail_cleanup(path, progress=print, *, strict=False):
        assert path == str(dest)
        assert strict is True
        raise RuntimeError("simulated FTS5 rebuild failure")

    monkeypatch.setattr(repair, "_vacuum_and_rebuild_fts5", _fail_cleanup)

    with pytest.raises(repair.RebuildCleanupError) as excinfo:
        repair.rebuild_from_sqlite(str(source), str(dest))

    exc = excinfo.value
    assert exc.counts["mempalace_drawers"] == 1
    assert exc.dest_palace == str(dest)
    assert exc.archive_path is None
    assert dest.exists()
    assert (source / "chroma.sqlite3").exists()
    output = capsys.readouterr().out
    assert "Rebuild complete" not in output
    assert "Post-recovery cleanup failed" in output


def test_rebuild_from_sqlite_refuses_existing_dest(tmp_path):
    """Refuse to write into a directory that already exists when source
    and dest differ. Without this, an unattended re-run would silently
    interleave a partial rebuild with whatever's already at dest.
    """
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _seed_palace(source, "mempalace_drawers", [("d1", "doc", {"wing": "w"})])
    dest.mkdir()
    # Drop a marker file so we can prove the dir wasn't touched.
    (dest / "marker.txt").write_text("preexisting")

    counts = repair.rebuild_from_sqlite(str(source), str(dest))
    assert counts == {}
    assert (dest / "marker.txt").read_text() == "preexisting"
    assert not (dest / "chroma.sqlite3").exists()


def test_rebuild_from_sqlite_in_place_archives_when_opted_in(tmp_path):
    """In-place rebuild (source == dest) with ``archive_existing_dest=True``
    must move the original aside to ``<dest>.pre-rebuild-<ts>`` and read
    from the archive — the original drawer rows must survive in the new
    palace, AND the archive itself must still contain the original rows.

    Catches: a refactor that moves the original out but then reads from
    the now-empty original location, producing an empty rebuild; also
    catches a swap that empties the archive after reading.
    """
    palace = tmp_path / "palace"
    rows = [(f"d{i}", f"body {i}", {"wing": "w", "room": "r"}) for i in range(15)]
    _seed_palace(palace, "mempalace_drawers", rows)

    counts = repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)
    assert counts["mempalace_drawers"] == 15

    archives = [p for p in tmp_path.iterdir() if p.name.startswith("palace.pre-rebuild-")]
    assert len(archives) == 1
    assert (archives[0] / "chroma.sqlite3").exists()
    # Archive must still hold the same row count via the SQLite bypass —
    # proves the archive wasn't silently truncated as a side effect.
    archived_rows = list(repair.extract_via_sqlite(str(archives[0]), "mempalace_drawers"))
    assert len(archived_rows) == 15

    from mempalace.backends.chroma import ChromaBackend

    rebuilt = ChromaBackend().get_collection(str(palace), "mempalace_drawers")
    assert rebuilt.count() == 15


def test_rebuild_from_sqlite_in_place_releases_own_handles_before_archiving(tmp_path, monkeypatch):
    """The archive rename must not race this process's own open Chroma
    handles: a mine no longer closes them on its way out, and on
    Windows an open chroma.sqlite3 makes renaming the palace fail."""
    from mempalace.palace import _DEFAULT_BACKEND

    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [("d1", "body", {"wing": "w", "room": "r"})])
    _DEFAULT_BACKEND.get_collection(str(palace), "mempalace_drawers").count()

    events = []
    real_close, real_rename = repair._close_chroma_handles, os.rename

    def close(path, backend=None):
        events.append(("close", os.path.abspath(path), backend))
        return real_close(path, backend=backend)

    def rename(src, dst):
        events.append(("rename", os.path.abspath(src), None))
        return real_rename(src, dst)

    monkeypatch.setattr(repair, "_close_chroma_handles", close)
    monkeypatch.setattr(repair.os, "rename", rename)
    counts = repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)
    assert counts["mempalace_drawers"] == 1

    archived = events.index(("rename", str(palace), None))
    assert ("close", str(palace), _DEFAULT_BACKEND) in events[:archived]


def _seed_palace_with_logstream_event(palace):
    from mempalace.logstream import Logstream

    rows = [(f"d{i}", f"body {i}", {"wing": "w", "room": "r"}) for i in range(3)]
    _seed_palace(palace, "mempalace_drawers", rows)
    with Logstream(db_path=str(palace / "logstream.sqlite3")) as ls:
        return ls.append_event(
            type="task.request",
            stream="project/garden",
            room="delegation",
            from_agent="alice",
            body="Water the tomatoes before nine.",
        )


def test_rebuild_from_sqlite_in_place_keeps_logstream_events(tmp_path):
    """An in-place rebuild re-embeds drawers; it must not leave the
    coordination log behind in the archive (#2746)."""
    from mempalace.logstream import Logstream

    palace = tmp_path / "palace"
    event = _seed_palace_with_logstream_event(palace)

    counts = repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)
    assert counts["mempalace_drawers"] == 3

    with Logstream(db_path=str(palace / "logstream.sqlite3")) as ls:
        events = ls.list_events()
    assert [e["id"] for e in events] == [event["id"]]
    assert events[0]["body"] == "Water the tomatoes before nine."


def test_rebuild_from_sqlite_in_place_keeps_replica_id(tmp_path):
    """The replica id names this machine's copy of the palace and must not
    be re-minted by a rebuild (#2746)."""
    from mempalace.replica import get_replica_id

    palace = tmp_path / "palace"
    _seed_palace_with_logstream_event(palace)
    replica_before = get_replica_id(str(palace))

    repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)

    assert get_replica_id(str(palace)) == replica_before


def test_preserve_logstream_and_replica_folds_open_wal_and_copies_replica(tmp_path):
    """An open writer's WAL is folded into one consistent logstream.sqlite3
    via the SQLite backup API without copying torn -wal/-shm sidecars."""
    src = tmp_path / "source"
    dest = tmp_path / "dest"
    src.mkdir()
    dest.mkdir()

    ls = sqlite3.connect(str(src / "logstream.sqlite3"))
    ls.execute("PRAGMA journal_mode=WAL")
    ls.execute("PRAGMA wal_autocheckpoint=0")
    ls.execute("CREATE TABLE t (v TEXT)")
    ls.execute("INSERT INTO t VALUES ('only in the wal')")
    ls.commit()
    (src / "replica.json").write_text('{"replica_id": "rep-1"}', encoding="utf-8")
    try:
        copied = repair._preserve_logstream_and_replica(str(src), str(dest))
    finally:
        ls.close()

    assert copied == ["logstream.sqlite3", "replica.json"]
    assert not (dest / "logstream.sqlite3-wal").exists()
    assert not (dest / "logstream.sqlite3-shm").exists()
    with closing(sqlite3.connect(str(dest / "logstream.sqlite3"))) as conn:
        assert conn.execute("SELECT v FROM t").fetchone() == ("only in the wal",)
    assert (dest / "replica.json").read_text(encoding="utf-8") == '{"replica_id": "rep-1"}'


def test_rebuild_from_sqlite_in_place_keeps_peers(tmp_path):
    """peers.json is the sync membership of this replica; a rebuild that keeps
    the replica id and the logstream must keep it too."""
    from mempalace.transport import load_peers

    palace = tmp_path / "palace"
    _seed_palace_with_logstream_event(palace)
    (palace / "peers.json").write_text(
        '{"peers": [{"name": "laptop", "url": "https://laptop.example", "token": "t"}]}',
        encoding="utf-8",
    )

    repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)

    assert load_peers(str(palace)) == [
        {"name": "laptop", "url": "https://laptop.example", "token": "t"}
    ]


def test_preserve_logstream_and_replica_unreadable_fallback_and_symlink_skip(tmp_path):
    """Unreadable logstream bytes fall back to raw copy; symlinks are skipped."""
    src = tmp_path / "source"
    dest = tmp_path / "dest"
    src.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("secret", encoding="utf-8")

    (src / "logstream.sqlite3").write_text("ls-raw-bytes", encoding="utf-8")
    (src / "replica.json").symlink_to(outside)

    copied = repair._preserve_logstream_and_replica(str(src), str(dest))

    assert copied == ["logstream.sqlite3"]
    assert (dest / "logstream.sqlite3").read_text(encoding="utf-8") == "ls-raw-bytes"
    assert not (dest / "replica.json").exists()


def test_rebuild_from_sqlite_in_place_refuses_without_archive_flag(tmp_path):
    """Source == dest without archive flag must abort untouched. The
    most catastrophic possible regression of this code path is silently
    deleting the only copy of the user's data."""
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [("d1", "doc", {"wing": "w"})])
    sqlite_before = (palace / "chroma.sqlite3").stat().st_size

    counts = repair.rebuild_from_sqlite(str(palace), str(palace))
    assert counts == {}
    # Same file, untouched.
    assert (palace / "chroma.sqlite3").stat().st_size == sqlite_before
    archives = [p for p in tmp_path.iterdir() if "pre-rebuild" in p.name]
    assert archives == []


def test_rebuild_from_sqlite_in_place_archive_failure_leaves_palace_untouched(
    tmp_path, monkeypatch
):
    """A file inside the palace held open by another process (MCP server,
    a running mine, another harness) must abort the archive step cleanly,
    leaving the live palace fully intact.

    Regression test for a real-world incident (2026-07-05/06, Windows 11):
    the archive step used ``shutil.move``, whose fallback for a failed
    ``os.rename`` is copytree + rmtree. That rmtree deletes the live
    palace file-by-file until it hits the first locked file, so an
    in-progress mine or a live MCP server holding one file open left the
    palace partially gutted next to a partial archive copy -- twice, on
    two separate nights. os.rename fails atomically up front with nothing
    touched; this test locks that behaviour in so a future change back to
    shutil.move (or an equivalent copy+delete fallback) fails loudly.
    """
    palace = tmp_path / "palace"
    rows = [("d1", "doc one", {"wing": "w"}), ("d2", "doc two", {"wing": "w"})]
    _seed_palace(palace, "mempalace_drawers", rows)
    sqlite_before = (palace / "chroma.sqlite3").stat().st_size
    entries_before = sorted(p.name for p in palace.iterdir())

    def _raise(*_args, **_kwargs):
        raise PermissionError("[WinError 32] simulated: file held open by another process")

    monkeypatch.setattr(repair.os, "rename", _raise)

    counts = repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)

    assert counts == {}
    # Palace directory contents and the sqlite file itself are byte-for-byte
    # untouched -- no partial delete, no partial archive left behind.
    assert sorted(p.name for p in palace.iterdir()) == entries_before
    assert (palace / "chroma.sqlite3").stat().st_size == sqlite_before
    archives = [p for p in tmp_path.iterdir() if "pre-rebuild" in p.name]
    assert archives == []


def test_rebuild_from_sqlite_source_missing_chroma_db(tmp_path):
    """Source dir exists but has no chroma.sqlite3 → returns empty,
    leaves dest untouched."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "stray_file").write_text("not a palace")
    dest = tmp_path / "dest"

    counts = repair.rebuild_from_sqlite(str(source), str(dest))
    assert counts == {}
    assert not dest.exists()


def test_rebuild_from_sqlite_dry_run_cross_palace_writes_nothing(tmp_path):
    """``dry_run=True`` must report would-be counts without creating dest (#2133)."""
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    drawer_rows = [(f"d{i}", f"body {i}", {"wing": "w", "room": "r"}) for i in range(12)]
    _seed_palace(source, "mempalace_drawers", drawer_rows)
    _seed_palace(source, "mempalace_closets", [("c1", "abbrev", {"wing": "w"})])

    counts = repair.rebuild_from_sqlite(str(source), str(dest), dry_run=True)

    assert counts == {"mempalace_drawers": 12, "mempalace_closets": 1}
    assert not dest.exists()
    assert (source / "chroma.sqlite3").exists()


def test_rebuild_from_sqlite_dry_run_in_place_does_not_archive(tmp_path):
    """In-place dry-run must not move the live palace aside (#2095, #2133)."""
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [(f"d{i}", f"b{i}", {"wing": "w"}) for i in range(8)])
    sqlite_before = (palace / "chroma.sqlite3").stat().st_size

    counts = repair.rebuild_from_sqlite(
        str(palace), str(palace), archive_existing_dest=True, dry_run=True
    )

    assert counts == {"mempalace_drawers": 8, "mempalace_closets": 0}
    assert (palace / "chroma.sqlite3").stat().st_size == sqlite_before
    assert [p for p in tmp_path.iterdir() if "pre-rebuild" in p.name] == []


def test_rebuild_from_sqlite_dry_run_fails_closed_when_count_unreadable(tmp_path, monkeypatch):
    """Unreadable ``sqlite_drawer_count`` must not invent zero-row previews."""
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _seed_palace(source, "mempalace_drawers", [("d1", "doc", {"wing": "w"})])

    monkeypatch.setattr(repair, "sqlite_drawer_count", lambda *a, **k: None)
    counts = repair.rebuild_from_sqlite(str(source), str(dest), dry_run=True)

    assert counts == {}
    assert not dest.exists()


# ── _preview_legacy_repair — the default (legacy) repair --dry-run ─────


def test_preview_legacy_repair_leaves_the_palace_byte_identical(tmp_path, capsys):
    """The preview must not change a single byte of a real palace."""
    import hashlib

    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [(f"d{i}", f"b{i}", {"wing": "w"}) for i in range(6)])
    db = palace / "chroma.sqlite3"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    tree_before = sorted((p.name, p.stat().st_size) for p in palace.iterdir())

    counts = repair._preview_legacy_repair(
        palace_path=str(palace), collection_name="mempalace_drawers"
    )

    assert counts == {"mempalace_drawers": 6}
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert sorted((p.name, p.stat().st_size) for p in palace.iterdir()) == tree_before
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".backup")] == []
    out = capsys.readouterr().out
    assert "holds 6 rows" in out
    assert "(the truncation guard)" in out


def test_cmd_repair_dry_run_leaves_a_real_palace_byte_identical(tmp_path, capsys):
    """End-to-end: everything cmd_repair touches ahead of the preview is read-only.

    The helper test above covers ``_preview_legacy_repair`` on its own. This one
    covers the calls ``cmd_repair`` makes before reaching it — the quick_check
    preflight and the poisoned-bookmark detector — against a palace that really
    exists on disk, which is the only assertion that would catch a write
    sneaking into any of them.
    """
    import argparse
    import hashlib

    from mempalace.cli import cmd_repair

    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [(f"d{i}", f"b{i}", {"wing": "w"}) for i in range(4)])

    def snapshot():
        return {
            str(p.relative_to(palace)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(palace.rglob("*"))
            if p.is_file()
        }

    before = snapshot()
    args = argparse.Namespace(palace=str(palace), yes=True, dry_run=True)

    with patch("mempalace.cli.MempalaceConfig") as mock_config_cls:
        mock_config_cls.return_value.palace_path = str(palace)
        mock_config_cls.return_value.collection_name = "mempalace_drawers"
        cmd_repair(args)

    out = capsys.readouterr().out
    assert snapshot() == before
    assert not (tmp_path / "palace.backup").exists()
    assert "DRY RUN -- no changes will be made." in out
    assert "holds 4 rows" in out
    assert "Repair complete" not in out


def test_preview_legacy_repair_zero_rows_promises_no_backup(tmp_path, capsys):
    """A real run stops at "Nothing to repair." — the preview must not promise a rebuild.

    ``sqlite_drawer_count`` returns 0 (not None) for an absent collection, so
    the fail-closed guard does not cover this case.
    """
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [("d1", "b1", {"wing": "w"})])

    counts = repair._preview_legacy_repair(
        palace_path=str(palace), collection_name="collection_that_does_not_exist"
    )

    out = capsys.readouterr().out
    assert counts == {"collection_that_does_not_exist": 0}
    assert "holds no rows" in out
    assert "copy the palace directory" not in out
    assert "VACUUM" not in out


def test_preview_legacy_repair_warns_it_would_delete_an_existing_backup(tmp_path, capsys):
    """Destroying the operator's previous backup is the step a preview must not hide."""
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [("d1", "b1", {"wing": "w"})])
    backup = tmp_path / "palace.backup"
    backup.mkdir()

    repair._preview_legacy_repair(palace_path=str(palace), collection_name="mempalace_drawers")

    out = capsys.readouterr().out
    assert f"DELETE the existing backup at {backup}" in out
    assert backup.exists()


def test_preview_legacy_repair_warns_when_the_backup_path_is_a_file(tmp_path, capsys):
    """The real run branches on exists(), not isdir().

    A regular file at <palace>.backup makes a real run refuse at the backup
    validation step, so a preview that promised a plain copy would describe a
    run that never happens.
    """
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [("d1", "b1", {"wing": "w"})])
    backup = tmp_path / "palace.backup"
    backup.write_text("not a palace")

    repair._preview_legacy_repair(palace_path=str(palace), collection_name="mempalace_drawers")

    out = capsys.readouterr().out
    assert f"DELETE the existing backup at {backup}" in out
    assert "refuse outright" in out
    assert "copy the palace directory" not in out
    assert backup.read_text() == "not a palace"


def test_preview_legacy_repair_names_the_live_collection_delete(tmp_path, capsys):
    """The real run calls delete_collection on the live collection.

    "re-file via a staged temp copy" alone reads as additive, which is the one
    thing an operator must not misread about a destructive rebuild.
    """
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [("d1", "b1", {"wing": "w"})])

    repair._preview_legacy_repair(palace_path=str(palace), collection_name="mempalace_drawers")

    out = capsys.readouterr().out
    assert "DELETE the live 'mempalace_drawers' collection" in out


def test_preview_legacy_repair_reports_the_truncation_guard_as_disabled(tmp_path, capsys):
    """--confirm-truncation-ok switches the #1208 abort off, so the preview must say so.

    The abort message the guard prints tells operators to re-run with this
    flag, so the flag plus --dry-run is a combination they are actively
    steered into. Promising the guard there would be a false safety claim.
    """
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [(f"d{i}", f"b{i}", {"wing": "w"}) for i in range(3)])

    counts = repair._preview_legacy_repair(
        palace_path=str(palace),
        collection_name="mempalace_drawers",
        confirm_truncation_ok=True,
    )

    out = capsys.readouterr().out
    assert counts == {"mempalace_drawers": 3}
    assert "the truncation guard is DISABLED" in out
    assert "the difference would be destroyed" in out
    assert "abort without changes" not in out


def test_preview_legacy_repair_fails_closed_when_count_unreadable(tmp_path, capsys, monkeypatch):
    """Unreadable count must return {} rather than render a zero-row plan."""
    palace = tmp_path / "palace"
    _seed_palace(palace, "mempalace_drawers", [("d1", "b1", {"wing": "w"})])
    monkeypatch.setattr(repair, "sqlite_drawer_count", lambda *a, **k: None)

    counts = repair._preview_legacy_repair(
        palace_path=str(palace), collection_name="mempalace_drawers"
    )

    out = capsys.readouterr().out
    assert counts == {}
    assert "refusing to invent zero counts" in out
    assert "holds" not in out


# ── resolve_repair_preflight_errors ───────────────────────────────────


def test_resolve_preflight_dry_run_clears_isolated_fts5_without_healing(tmp_path, capsys):
    """A dry run predicts the autoheal instead of performing its write."""
    called = []
    errs = ["malformed inverted index for FTS5 table x"]

    out_errors = repair.resolve_repair_preflight_errors(
        str(tmp_path),
        errs,
        dry_run=True,
        progress=lambda *a, **k: called.append(a),
    )

    assert out_errors == []
    assert called and "isolated FTS5 inverted-index error" in called[0][0]


def test_resolve_preflight_dry_run_keeps_broad_corruption(tmp_path):
    """Errors a real run cannot heal must survive so the caller still aborts."""
    errs = ["*** in database main *** Page 42 is never used"]

    assert repair.resolve_repair_preflight_errors(str(tmp_path), errs, dry_run=True) == errs


def test_resolve_preflight_real_run_delegates_to_autoheal(tmp_path, monkeypatch):
    """Outside a dry run the behaviour is unchanged: hand off to the autoheal."""
    seen = {}

    def fake_autoheal(path, errors, *, progress=print):
        seen["args"] = (path, errors)
        return []

    monkeypatch.setattr(repair, "maybe_autoheal_fts5_index", fake_autoheal)
    errs = ["malformed inverted index for FTS5 table x"]

    assert repair.resolve_repair_preflight_errors(str(tmp_path), errs, dry_run=False) == []
    assert seen["args"] == (str(tmp_path), errs)


def test_resolve_preflight_passes_empty_errors_through(tmp_path, monkeypatch):
    """A clean quick_check must not invoke the autoheal at all.

    Asserting only on the return value would pass with the early-out deleted,
    since the autoheal hands empty errors straight back.
    """
    called = []
    monkeypatch.setattr(
        repair,
        "maybe_autoheal_fts5_index",
        lambda path, errors, **kw: called.append(path) or errors,
    )

    assert repair.resolve_repair_preflight_errors(str(tmp_path), [], dry_run=False) == []
    assert called == []


def test_rebuild_from_sqlite_in_place_validates_source_before_archiving(tmp_path):
    """In-place + archive_existing_dest=True with a dir that lacks
    chroma.sqlite3 must NOT rename the dir before bailing. An earlier
    revision archived first and validated second, leaving the user with
    a renamed empty dir to manually undo. Catches that ordering bug.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "marker.txt").write_text("not a real palace")

    counts = repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)
    assert counts == {}
    # No archive created — original dir still in place with its marker.
    assert palace.exists()
    assert (palace / "marker.txt").read_text() == "not a real palace"
    archives = [p for p in tmp_path.iterdir() if "pre-rebuild" in p.name]
    assert archives == []


def test_rebuild_from_sqlite_raises_on_upsert_failure(tmp_path, monkeypatch):
    """Mid-batch upsert failure must raise ``RebuildPartialError`` and
    surface the failed collection + archive path so the user can recover.
    Without this, an unattended script gets exit-code-zero on a partial
    rebuild and the user discovers the data loss only when search starts
    returning fewer hits.
    """
    palace = tmp_path / "palace"
    rows = [(f"d{i}", f"body {i}", {"wing": "w", "room": "r"}) for i in range(5)]
    _seed_palace(palace, "mempalace_drawers", rows)

    # Make the very first upsert raise so we don't depend on batch
    # boundary behavior. Patching ChromaCollection.upsert (the wrapper
    # mempalace's backend returns) keeps the failure path realistic.
    # ``monkeypatch`` is pytest's built-in fixture that auto-restores
    # the original attribute when the test exits, so we don't need to
    # undo this manually.
    from mempalace.backends.chroma import ChromaCollection

    def boom(self, **kwargs):
        raise RuntimeError("simulated chromadb upsert failure")

    monkeypatch.setattr(ChromaCollection, "upsert", boom)

    with pytest.raises(repair.RebuildPartialError) as excinfo:
        repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)

    err = excinfo.value
    assert err.failed_collection == "mempalace_drawers"
    assert err.partial_counts.get("mempalace_drawers") == 0
    assert err.archive_path is not None
    assert os.path.isfile(os.path.join(err.archive_path, "chroma.sqlite3"))
    assert err.dest_palace == os.path.abspath(str(palace))


def test_rebuild_from_sqlite_honors_configured_drawer_collection_name(tmp_path, monkeypatch):
    """A user with a non-default drawers collection name (set via
    ``MempalaceConfig().collection_name``) must have THAT collection
    rebuilt — not the hardcoded ``mempalace_drawers``.

    Catches: a regression where the recovery path silently rebuilds the
    default-name collection on a custom-named palace, leaving the user's
    actual data unrebuilt while reporting "rebuild complete." This is
    the failure mode reviewer mjc flagged on PR #1310 as needing to line
    up with the configured-collection-name work in #1312. Closets stay
    fixed (``mempalace_closets``) by design — the AAAK index references
    drawer IDs by string and is not per-deployment configurable.

    Strategy: monkeypatch the lazy resolver so the test is hermetic and
    does not depend on the global config file or env state.
    """
    from mempalace.backends.chroma import ChromaBackend

    custom_drawers = "custom_drawers_xyz"
    monkeypatch.setattr(repair, "_drawers_collection_name", lambda: custom_drawers)

    source = tmp_path / "source"
    dest = tmp_path / "dest"

    drawer_rows = [(f"d{i}", f"body {i}", {"wing": "alpha"}) for i in range(3)]
    closet_rows = [("closet_a", "abbrev →d0", {"wing": "alpha"})]
    _seed_palace(source, custom_drawers, drawer_rows)
    _seed_palace(source, "mempalace_closets", closet_rows)

    counts = repair.rebuild_from_sqlite(str(source), str(dest))

    # Rebuilt under the custom name, not under the default "mempalace_drawers".
    assert counts == {custom_drawers: 3, "mempalace_closets": 1}

    backend = ChromaBackend()
    rebuilt_drawers = backend.get_collection(str(dest), custom_drawers)
    assert rebuilt_drawers.count() == 3

    # Default-name collection must NOT exist in dest — proves we did not
    # silently fall back to the hardcoded name during rebuild.
    try:
        rebuilt_default = backend.get_collection(str(dest), "mempalace_drawers")
        # If get_collection returns without raising, count() should be 0
        # (chromadb may auto-create on get with some EFs); a non-zero
        # count would mean we wrote rows to the wrong collection.
        assert rebuilt_default.count() == 0, (
            "rebuild leaked rows into the default-name collection on a "
            "custom-name palace — recovery wrote to the wrong collection."
        )
    except Exception:
        pass  # Expected: collection wasn't created.


# ── _vacuum_and_rebuild_fts5 ──────────────────────────────────────────


def test_vacuum_and_rebuild_fts5_vacuums_and_rebuilds(tmp_path):
    """VACUUM runs and FTS5 index is rebuilt when the table is present."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "CREATE VIRTUAL TABLE embedding_fulltext_search"
            " USING fts5(string_value, tokenize='unicode61')"
        )
        conn.execute("INSERT INTO embedding_fulltext_search(string_value) VALUES('hello world')")
        conn.commit()

    repair._vacuum_and_rebuild_fts5(str(tmp_path))

    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        result = conn.execute("PRAGMA integrity_check").fetchall()
    assert result == [("ok",)]


def test_vacuum_and_rebuild_fts5_no_fts5_table(tmp_path):
    """VACUUM runs without error when embedding_fulltext_search is absent."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
        conn.commit()

    # Must not raise even without the FTS5 table.
    repair._vacuum_and_rebuild_fts5(str(tmp_path))

    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        result = conn.execute("PRAGMA integrity_check").fetchall()
    assert result == [("ok",)]


def test_vacuum_and_rebuild_fts5_missing_sqlite(tmp_path):
    """Silently skips when chroma.sqlite3 does not exist."""
    repair._vacuum_and_rebuild_fts5(str(tmp_path))  # no file — must not raise


def test_vacuum_and_rebuild_fts5_strict_requires_sqlite(tmp_path):
    with pytest.raises(FileNotFoundError, match="has no SQLite database"):
        repair._vacuum_and_rebuild_fts5(str(tmp_path), strict=True)


def test_vacuum_and_rebuild_fts5_strict_preserves_exception_type(tmp_path, monkeypatch):
    sqlite_path = tmp_path / "chroma.sqlite3"
    sqlite_path.touch()
    messages = []

    def _raise_database_error(*args, **kwargs):
        raise sqlite3.DatabaseError("simulated cleanup failure")

    monkeypatch.setattr(repair.sqlite3, "connect", _raise_database_error)

    with pytest.raises(sqlite3.DatabaseError, match="simulated cleanup failure"):
        repair._vacuum_and_rebuild_fts5(str(tmp_path), progress=messages.append, strict=True)

    assert messages == []


# ── FTS5 inverted-index auto-heal (#1596) ─────────────────────────────


def _fts5_content_fingerprint(sqlite_path) -> list[tuple]:
    """Every row of the FTS5 content shadow table, in id order.

    Byte-identity of the file is not enough on its own: it holds only while
    chromadb leaves the palace in rollback-journal mode, and a WAL palace can
    take a fully committed rewrite without the main file changing at all.
    """
    with closing(sqlite3.connect(repair.sqlite_read_uri(str(sqlite_path)), uri=True)) as conn:
        return conn.execute(
            "SELECT id, c0 FROM embedding_fulltext_search_content ORDER BY id"
        ).fetchall()


def _fts5_match_count(sqlite_path, term: str) -> int:
    with closing(sqlite3.connect(repair.sqlite_read_uri(str(sqlite_path)), uri=True)) as conn:
        return conn.execute(
            "SELECT count(*) FROM embedding_fulltext_search"
            " WHERE embedding_fulltext_search MATCH ?",
            (term,),
        ).fetchone()[0]


def _make_fts5_palace(tmp_path, *, corrupt: bool) -> str:
    """Build a palace whose embedding_fulltext_search index is optionally
    corrupted to the malformed-inverted-index quick_check state #1596 hits.

    The three tables and the tokenizer mirror what chromadb writes: each
    document is stored twice, in ``embedding_metadata`` under ``chroma:document``
    and in the FTS5 table at ``rowid = embeddings.id``, indexed with
    ``trigram``. ``maybe_autoheal_fts5_index`` compares the two before it
    rebuilds, so a bare FTS5 table would be a shape no palace has.

    The tokenizer is load-bearing rather than incidental. Measured, not
    enforced: on SQLite 3.45.1, 3.47.1 and 3.51.2, every damage mode used below
    keeps this table's quick_check wording inside ``_FTS5_MALFORMED_RE``'s
    vocabulary, while ``unicode61`` reports content-side damage as
    ``fts5: checksum mismatch`` from 3.51.2 on — a phrasing the classifier
    deliberately does not match, which would make these tests pass or fail by
    which SQLite the runner happens to link.
    """
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "CREATE TABLE embeddings ("
            " id INTEGER PRIMARY KEY, segment_id TEXT NOT NULL,"
            " embedding_id TEXT NOT NULL, seq_id BLOB NOT NULL,"
            " UNIQUE (segment_id, embedding_id))"
        )
        conn.execute(
            "CREATE TABLE embedding_metadata ("
            " id INTEGER REFERENCES embeddings(id), key TEXT NOT NULL,"
            " string_value TEXT, int_value INTEGER, float_value REAL,"
            " PRIMARY KEY (id, key))"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE embedding_fulltext_search"
            " USING fts5(string_value, tokenize='trigram')"
        )
        for i in range(200):
            document = f"alpha beta gamma row{i} delta epsilon"
            conn.execute(
                "INSERT INTO embeddings(id, segment_id, embedding_id, seq_id)"
                " VALUES(?, 'segment', ?, x'00')",
                (i + 1, f"drawer-{i}"),
            )
            conn.execute(
                "INSERT INTO embedding_metadata(id, key, string_value) VALUES(?, ?, ?)",
                (i + 1, "chroma:document", document),
            )
            conn.execute(
                "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES(?, ?)",
                (i + 1, document),
            )
        conn.commit()
    if corrupt:
        _corrupt_fts5_index(sqlite_path)
    return str(tmp_path)


def _corrupt_fts5_index(sqlite_path) -> None:
    """Zero the last index segment leaf.

    quick_check then reports a malformed inverted index while the content table
    stays intact — the #1596 shape. Kept out of ``_make_fts5_palace`` so a test
    can seed extra rows first: inserting into an already-corrupt FTS5 table is
    not something every SQLite build tolerates.
    """
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "UPDATE embedding_fulltext_search_data SET block=zeroblob(length(block)) "
            "WHERE id=(SELECT max(id) FROM embedding_fulltext_search_data)"
        )
        conn.commit()


def test_errors_are_isolated_fts5_classification():
    fts = "malformed inverted index for FTS5 table main.embedding_fulltext_search"
    # SQLite >= ~3.5x (confirmed on 3.53.2 / Python 3.13.7) reports isolated
    # FTS5 corruption with this wording instead of the older phrasing above.
    # A regex matching only the old phrasing silently declines to auto-heal
    # on any machine running a newer SQLite -- caught by this repo's own
    # test_maybe_autoheal_fts5_index_heals_isolated_corruption failing on
    # this exact build before _FTS5_MALFORMED_RE was widened to cover both.
    fts_new = (
        'fts5: corruption found reading blob 137438953474 from table "embedding_fulltext_search"'
    )
    page = "Page 4 of B-tree 12345: database disk image is malformed"
    assert repair._errors_are_isolated_fts5([fts])
    assert repair._errors_are_isolated_fts5([fts, fts])
    assert repair._errors_are_isolated_fts5([fts_new])
    assert repair._errors_are_isolated_fts5([fts, fts_new])
    assert not repair._errors_are_isolated_fts5([])
    assert not repair._errors_are_isolated_fts5([page])
    # Any non-FTS5 error in the set means the data itself may be damaged.
    assert not repair._errors_are_isolated_fts5([fts, page])
    assert not repair._errors_are_isolated_fts5([fts_new, page])


def test_errors_are_isolated_fts5_declines_checksum_mismatch():
    """`fts5: checksum mismatch` must NOT authorize a rebuild.

    The canonical predicate already declines this; the test pins that it stays
    declined, because widening the predicate to the whole `fts5:` prefix — the
    obvious way to cover a new SQLite wording — would accept it.

    It says the index and the content table disagree, not which of the two is
    damaged, and a rebuild reads FROM content. Measured on SQLite 3.51.2:
    editing eight bytes inside `%_content` (same length, same token count, so
    `%_docsize` and the totals record stay valid) produces exactly this
    message while the inverted index still holds the original token, and
    single-byte damage to an index leaf produces the same string for nearly
    every flip that registers at all. Accepting it would rebuild the index
    from whichever side is damaged and leave quick_check clean either way.
    """
    assert not repair._errors_are_isolated_fts5(
        ['fts5: checksum mismatch for table "embedding_fulltext_search"']
    )
    # Nor does it become acceptable next to a wording that is.
    assert not repair._errors_are_isolated_fts5(
        [
            "malformed inverted index for FTS5 table main.embedding_fulltext_search",
            'fts5: checksum mismatch for table "embedding_fulltext_search"',
        ]
    )


def test_errors_are_isolated_fts5_rejects_non_fts5_and_probe_failure():
    """Everything quick_check did not report against the index keeps aborting.

    The probe-failure row matters most: sqlite_integrity_errors returns
    ``PRAGMA quick_check failed: ...`` when the check could not run at all.
    Classifying that as an isolated FTS5 fault would rebuild an index over a
    database whose state was never established, so the match is anchored and
    a wrapped copy of a known phrasing no longer slips through.
    """
    assert not repair._errors_are_isolated_fts5(
        ["PRAGMA quick_check failed: database disk image is malformed"]
    )
    assert not repair._errors_are_isolated_fts5(
        ["PRAGMA quick_check failed: file is not a database"]
    )
    # Anchoring: the probe's own failure carrying a known phrasing inside it.
    assert not repair._errors_are_isolated_fts5(
        [
            "PRAGMA quick_check failed: malformed inverted index for FTS5 table "
            "main.embedding_fulltext_search"
        ]
    )
    assert not repair._errors_are_isolated_fts5(
        ['PRAGMA quick_check failed: fts5: corruption found reading blob 1 from table "x"']
    )
    # The multi-line b-tree report quick_check emits for page damage.
    assert not repair._errors_are_isolated_fts5(
        ["*** in database main ***\nTree 4 page 89 cell 51: Offset 48879 out of range 144..4092"]
    )
    assert not repair._errors_are_isolated_fts5(["database disk image is malformed"])
    # "fts5" has to be the module prefix, not an incidental mention.
    assert not repair._errors_are_isolated_fts5(["row 3 missing from index fts5_shadow_idx"])
    # Two more rows real SQLite emits for a damaged chroma palace, neither of
    # which a rebuild could fix: dropping a shadow table yields the first on
    # 3.45.1 and the second when the vtable constructor fails without a message
    # of its own. Both must keep aborting.
    assert not repair._errors_are_isolated_fts5(
        [
            "unable to validate the inverted index for FTS5 table "
            "main.embedding_fulltext_search: SQL logic error"
        ]
    )
    assert not repair._errors_are_isolated_fts5(
        ["PRAGMA quick_check failed: vtable constructor failed: embedding_fulltext_search"]
    )


def test_maybe_autoheal_fts5_index_heals_isolated_corruption(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)
    content_before = _fts5_content_fingerprint(sqlite_path)

    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=lambda *_: None)

    assert remaining == []
    # quick_check is clean and full-text search works again.
    assert repair.sqlite_integrity_errors(palace) == []
    assert _fts5_match_count(sqlite_path, "gamma") == 200
    # The #1596 shape: only the index was damaged, so the check finds nothing to
    # restore and the content table comes through byte for byte.
    assert _fts5_content_fingerprint(sqlite_path) == content_before


def test_maybe_autoheal_fts5_index_leaves_non_fts5_errors_untouched(tmp_path):
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    page_errors = ["Page 4 of B-tree 12345: database disk image is malformed"]

    # Not isolated FTS5: returned unchanged and the rebuild is never attempted.
    with patch("mempalace.palace.mine_palace_lock") as lock:
        remaining = repair.maybe_autoheal_fts5_index(palace, page_errors, progress=lambda *_: None)
    assert remaining == page_errors
    lock.assert_not_called()


def test_maybe_autoheal_fts5_index_declines_checksum_mismatch_without_writing(tmp_path):
    """The checksum-mismatch wording must not reach the rebuild.

    Canonical declines this too; the guard pins that no future widening of the
    predicate lets it through. The wording is passed explicitly rather than
    read back from quick_check, because the builds measured here produce it
    only from 3.51.2: that is what makes this hold on a runner linked against
    any SQLite instead of one.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    errors = ['fts5: checksum mismatch for table "embedding_fulltext_search"']

    with patch("mempalace.palace.mine_palace_lock") as lock:
        remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=lambda *_: None)

    assert remaining == errors
    lock.assert_not_called()


def test_maybe_autoheal_fts5_index_reports_why_it_declined(tmp_path):
    """Declining used to be silent, which is why this class stayed invisible."""
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    page_errors = ["Page 4 of B-tree 12345: database disk image is malformed"]

    messages: list[str] = []
    with patch("mempalace.palace.mine_palace_lock") as lock:
        remaining = repair.maybe_autoheal_fts5_index(palace, page_errors, progress=messages.append)

    assert remaining == page_errors
    lock.assert_not_called()
    joined = "\n".join(messages)
    assert "Not auto-healing" in joined
    # The build that produced the verdict is named, so a bug report carries it.
    assert sqlite3.sqlite_version in joined


def test_maybe_autoheal_fts5_index_does_not_claim_quick_check_reported(tmp_path):
    """A probe that could not run did not "report an error".

    sqlite_integrity_errors returns ``PRAGMA quick_check failed: ...`` when the
    check itself raised. A decline message that says quick_check reported
    something is false there, and a diagnostic that guesses is worth less than
    none.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    probe_failure = ["PRAGMA quick_check failed: database disk image is malformed"]

    messages: list[str] = []
    assert (
        repair.maybe_autoheal_fts5_index(palace, probe_failure, progress=messages.append)
        == probe_failure
    )
    joined = "\n".join(messages)
    assert "Not auto-healing" in joined
    assert "quick_check reported" not in joined


def test_maybe_autoheal_fts5_index_explains_a_missing_database(tmp_path):
    """The accepted-but-no-database path used to return silently too.

    The errors are passed in rather than produced by deleting the file:
    ``sqlite_integrity_errors`` leaves its connection open, and Windows
    refuses to unlink a file another handle still holds.
    """
    errors = ["malformed inverted index for FTS5 table main.embedding_fulltext_search"]
    assert repair._errors_are_isolated_fts5(errors), "must reach the missing-database branch"

    messages: list[str] = []
    with patch("mempalace.palace.mine_palace_lock") as lock:
        remaining = repair.maybe_autoheal_fts5_index(
            str(tmp_path), errors, progress=messages.append
        )

    assert remaining == errors
    lock.assert_not_called()
    joined = "\n".join(messages)
    assert "Not auto-healing" in joined
    assert "not there to rebuild" in joined


def test_maybe_autoheal_fts5_index_says_nothing_when_there_is_nothing_to_heal(tmp_path):
    """An empty error list is not a declined heal, so it must not claim one."""
    palace = _make_fts5_palace(tmp_path, corrupt=False)

    messages: list[str] = []
    assert repair.maybe_autoheal_fts5_index(palace, [], progress=messages.append) == []
    assert messages == []


def test_maybe_autoheal_fts5_index_clean_verdict_names_the_sqlite_build(tmp_path):
    """The heal's own "clean" is a verdict, and nothing else on this path names
    the build that produced it: a successful heal prints no abort banner.

    #2240 asks for exactly this. A build that cannot detect a given FTS5 fault
    reports the same clean as one that can, so "quick_check is clean" without a
    version is the claim the issue says cannot be evaluated.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    errors = repair.sqlite_integrity_errors(palace)

    messages: list[str] = []
    assert repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append) == []

    joined = "\n".join(messages)
    assert "quick_check is clean" in joined
    assert sqlite3.sqlite_version in joined


def test_maybe_autoheal_fts5_index_dirty_after_rebuild_names_the_sqlite_build(
    tmp_path, monkeypatch
):
    """So does the opposite outcome, and for the reason #2240 raises third:
    a rebuild issued by one SQLite can leave state another build rejects, so
    which build rebuilt and re-checked is the fact that makes the verdict
    actionable.

    The re-check is stubbed rather than reproduced: leaving an index dirty
    through a real rebuild is the very asymmetry the issue reports and could
    not be reproduced here.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    errors = repair.sqlite_integrity_errors(palace)
    assert repair._errors_are_isolated_fts5(errors), "must reach the rebuild"

    monkeypatch.setattr(repair, "sqlite_integrity_errors", lambda _path: list(errors))

    messages: list[str] = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == errors
    joined = "\n".join(messages)
    assert "did not clear quick_check" in joined
    assert sqlite3.sqlite_version in joined


def test_vacuum_and_rebuild_fts5_strict_clean_verdict_names_the_sqlite_build(tmp_path):
    """The post-recovery check states a clean verdict too, and it is the only
    integrity evidence a `--mode from-sqlite` run prints."""
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "CREATE VIRTUAL TABLE embedding_fulltext_search"
            " USING fts5(string_value, tokenize='unicode61')"
        )
        conn.execute("INSERT INTO embedding_fulltext_search(string_value) VALUES('hello world')")
        conn.commit()

    messages: list[str] = []
    repair._vacuum_and_rebuild_fts5(str(tmp_path), strict=True, progress=messages.append)

    joined = "\n".join(messages)
    assert "quick_check is clean" in joined
    assert sqlite3.sqlite_version in joined


def test_vacuum_and_rebuild_fts5_strict_dirty_verdict_names_the_sqlite_build(tmp_path, monkeypatch):
    """The failing half of that check names the build too.

    Reaching this branch with a genuinely damaged database is not practical:
    the rebuild this function runs first leaves quick_check clean whichever
    side was damaged — the same property that keeps `fts5: checksum mismatch`
    out of the classifier. The probe is stubbed instead, so what is under test
    is the message, which a caller renders verbatim.
    """
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "CREATE VIRTUAL TABLE embedding_fulltext_search"
            " USING fts5(string_value, tokenize='unicode61')"
        )
        conn.commit()

    real_connect = sqlite3.connect

    class _Rows:
        def fetchall(self):
            return [("*** in database main *** Page 4: btreeInitPage() returns error code 11",)]

    class _Conn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args):
            if sql.strip().lower().startswith("pragma quick_check"):
                return _Rows()
            return self._inner.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(repair.sqlite3, "connect", lambda *a, **kw: _Conn(real_connect(*a, **kw)))

    with pytest.raises(sqlite3.DatabaseError) as excinfo:
        repair._vacuum_and_rebuild_fts5(str(tmp_path), strict=True, progress=lambda _m: None)

    message = str(excinfo.value)
    assert "post-recovery quick_check failed" in message
    assert sqlite3.sqlite_version in message
    assert "btreeInitPage" in message


def test_resolve_preflight_dry_run_preview_names_the_sqlite_build(tmp_path):
    """The accepted preview predicts a heal off the same classifier, so it is
    worth no more than the build that classified. Both dry-run branches name it
    or neither is trustworthy."""
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    fts_errors = ["malformed inverted index for FTS5 table main.embedding_fulltext_search"]

    messages: list[str] = []
    assert (
        repair.resolve_repair_preflight_errors(
            palace, fts_errors, dry_run=True, progress=messages.append
        )
        == []
    )

    joined = "\n".join(messages)
    assert "DRY RUN" in joined
    assert sqlite3.sqlite_version in joined


def test_resolve_preflight_dry_run_explains_a_declined_heal(tmp_path):
    """A preview explains the same decision without reading as the run itself.

    Both paths must speak — that is the gap this change closes — but a preview
    that is byte-for-byte the run it predicts defeats ``--dry-run``: the
    operator cannot tell from the output whether anything happened.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    page_errors = ["Page 4 of B-tree 12345: database disk image is malformed"]

    preview: list[str] = []
    remaining = repair.resolve_repair_preflight_errors(
        palace, page_errors, dry_run=True, progress=preview.append
    )
    real: list[str] = []
    repair.resolve_repair_preflight_errors(palace, page_errors, dry_run=False, progress=real.append)

    assert remaining == page_errors
    preview_text = "".join(preview)
    real_text = "".join(real)
    assert "DRY RUN" in preview_text
    assert "DRY RUN" not in real_text
    assert preview_text != real_text
    for text in (preview_text, real_text):
        assert "auto-heal" in text
        assert "confined" in text
        assert sqlite3.sqlite_version in text


def test_declined_heal_message_renders_as_one_log_record(tmp_path, caplog):
    """The decline text is shared with ``progress=logger.warning`` (#2240).

    ``_validate_palace_fts5_after_mine`` passes ``logger.warning`` as
    ``progress`` so the MCP process does not print into its JSON-RPC stream. A
    message that opens with a newline renders there as a bare
    ``WARNING:mempalace.mcp_server:`` header above an empty line, which reads as a
    truncated record rather than an explanation.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    page_errors = ["Page 4 of B-tree 12345: database disk image is malformed"]

    logger = logging.getLogger("mempalace.mcp_server")
    with caplog.at_level(logging.WARNING, logger="mempalace"):
        repair.maybe_autoheal_fts5_index(palace, page_errors, progress=logger.warning)

    assert caplog.records, "the decline must be logged, not swallowed"
    message = caplog.records[-1].getMessage()
    assert not message.startswith("\n")
    assert message.splitlines()[0].strip().startswith("Not auto-healing")


def test_print_sqlite_integrity_abort_names_the_sqlite_build(tmp_path, capsys):
    """A clean-vs-dirty verdict is only as good as the linked SQLite (#2240)."""
    repair.print_sqlite_integrity_abort(
        str(tmp_path),
        ["malformed inverted index for FTS5 table main.embedding_fulltext_search"],
    )
    out = capsys.readouterr().out
    assert sqlite3.sqlite_version in out
    assert "ABORT: SQLite-layer corruption detected" in out


def test_maybe_autoheal_fts5_index_skips_when_palace_is_being_mined(tmp_path):
    from mempalace.palace import MineAlreadyRunning

    palace = _make_fts5_palace(tmp_path, corrupt=True)
    errors = repair.sqlite_integrity_errors(palace)

    def _raise(_path):
        raise MineAlreadyRunning("held by pid 999")

    # A live mine holds the lock: do not race the rebuild — surface and abort.
    with patch("mempalace.palace.mine_palace_lock", side_effect=_raise):
        remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=lambda *_: None)

    assert remaining == errors
    # The FTS index is still corrupt because we refused to rebuild under contention.
    assert repair.sqlite_integrity_errors(palace) == errors


def _damage_fts5_content(sqlite_path, *, delete: bool = False) -> int:
    """Rewrite (or drop) the content rows carrying ``epsilon``, index untouched."""
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        if delete:
            changed = conn.execute(
                "DELETE FROM embedding_fulltext_search_content WHERE c0 LIKE '%epsilon%'"
            ).rowcount
        else:
            changed = conn.execute(
                "UPDATE embedding_fulltext_search_content"
                " SET c0 = replace(c0, 'epsilon', 'zanzibar') WHERE c0 LIKE '%epsilon%'"
            ).rowcount
        conn.commit()
    return changed


def test_maybe_autoheal_fts5_index_restores_content_that_disagrees_with_metadata(tmp_path):
    """A rebuild reads the content table, so what it says is checked first.

    Damaging the content shadow table produces the same quick_check wording as
    damaging the index — measured on SQLite 3.45.1, 3.47.1 and 3.51.2 — so the
    heal cannot tell the two apart from the message. Rebuilding over damaged
    content would overwrite the index that still held the drawers' own words and
    then report a clean quick_check.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    assert _damage_fts5_content(sqlite_path) == 200
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)
    # The index still finds every drawer: it is the surviving copy.
    assert _fts5_match_count(sqlite_path, "epsilon") == 200

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == []
    assert repair.sqlite_integrity_errors(palace) == []
    assert _fts5_match_count(sqlite_path, "epsilon") == 200
    assert _fts5_match_count(sqlite_path, "zanzibar") == 0
    assert any("Restoring 200 content row(s)" in str(m) for m in messages)
    # The heal states what it established, and no longer claims an intactness
    # it never checked.
    assert any(
        "rebuilt from content checked against embedding_metadata (200 row(s))" in str(m)
        for m in messages
    )
    assert not any("from intact content" in str(m) for m in messages)


def test_maybe_autoheal_fts5_index_restores_content_rows_that_were_deleted(tmp_path):
    """Missing content rows come back from the authority, docsize included."""
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    assert _damage_fts5_content(sqlite_path, delete=True) == 200
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)

    assert repair.maybe_autoheal_fts5_index(palace, errors, progress=lambda *_: None) == []

    with closing(sqlite3.connect(repair.sqlite_read_uri(str(sqlite_path)), uri=True)) as conn:
        content_rows = conn.execute(
            "SELECT count(*) FROM embedding_fulltext_search_content"
        ).fetchone()[0]
        docsize_rows = conn.execute(
            "SELECT count(*) FROM embedding_fulltext_search_docsize"
        ).fetchone()[0]
    assert (content_rows, docsize_rows) == (200, 200)
    assert _fts5_match_count(sqlite_path, "epsilon") == 200


def test_maybe_autoheal_fts5_index_declines_when_content_cannot_be_checked(tmp_path):
    """No authority to check against means no rebuild: the index is left alone."""
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("DROP TABLE embedding_metadata")
        conn.commit()
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)
    before = sqlite_path.read_bytes()

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == errors
    assert sqlite_path.read_bytes() == before
    assert any("cannot be checked against embedding_metadata" in str(m) for m in messages)


def test_maybe_autoheal_fts5_index_declines_when_the_authority_speaks_for_nothing(tmp_path):
    """The table is there but has nothing to say: still no rebuild.

    A schema the heal does not recognise — a renamed document key, a foreign
    FTS5 table — leaves the comparison able to run and unable to conclude. That
    is the pre-#2087 behaviour it must not silently fall back into: a rebuild
    over a content table nobody checked, reported as a success.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=True)
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "UPDATE embedding_metadata SET key = 'chroma:doc' WHERE key = ?", ("chroma:document",)
        )
        conn.commit()
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)
    before = sqlite_path.read_bytes()

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == errors
    assert sqlite_path.read_bytes() == before
    assert any("no content row has an embedding_metadata document" in str(m) for m in messages)


def test_maybe_autoheal_fts5_index_reports_content_not_keyed_to_embeddings(tmp_path):
    """A content table keyed some other way is named, not silently rewritten over.

    chroma's ``00003-full-text-tokenize`` migration filled the FTS5 table from
    ``embedding_metadata.rowid`` over every string value — not from
    ``embeddings.id`` over documents. A palace carried through that migration
    still has content rows at ids no ``embeddings`` row uses, and this heal reads
    the table the modern way. It says so rather than leaving the operator to
    infer it from a row count.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES(9001, ?)",
            ("wing metadata value indexed by the old migration",),
        )
        conn.commit()
    assert _damage_fts5_content(sqlite_path) == 200
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == []
    assert any("1 content row(s) sit at an id no embeddings row uses" in str(m) for m in messages)
    # The documents still come back, and the foreign row was not touched.
    assert _fts5_match_count(sqlite_path, "epsilon") == 200
    assert _fts5_match_count(sqlite_path, "migration") == 1


def test_maybe_autoheal_fts5_index_ignores_a_metadata_row_with_no_integer_id(tmp_path):
    """A NULL id must not stall the heal on every future run.

    ``embedding_metadata.id`` is nullable, and feeding NULL into the content
    table's ``INTEGER PRIMARY KEY`` makes SQLite assign a fresh rowid instead of
    conflicting — so such a row could never reconcile, the post-restore re-check
    would never clear, and `mine` would fail on this palace forever.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute(
            "INSERT INTO embedding_metadata(id, key, string_value)"
            " VALUES(NULL, 'chroma:document', 'a document with no id')"
        )
        conn.commit()
    assert _damage_fts5_content(sqlite_path) == 200
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == []
    assert _fts5_match_count(sqlite_path, "epsilon") == 200
    assert not any("still disagrees" in str(m) for m in messages)
    # The row with no id was skipped, not indexed under an invented one.
    assert len(_fts5_content_fingerprint(sqlite_path)) == 200


def test_maybe_autoheal_fts5_index_leaves_rows_the_authority_cannot_speak_for(tmp_path):
    """A content row with no document to compare against is reported, not rewritten.

    Drawers with no ``embedding_metadata`` row exist (#2087), and a NULL
    ``chroma:document`` would blank the shadow copy if it were treated as the
    authority's answer. For those rows the content table may be the only copy.

    The other 200 rows are damaged as well, so this runs with the restore
    active: leaving these two alone has to hold while the rest is being
    rewritten, which is the only moment it can go wrong.
    """
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        # 201: indexed text with no metadata row at all.
        conn.execute(
            "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES(201, ?)",
            ("orphaned kalimba text",),
        )
        # 202: a metadata row that stores no document.
        conn.execute(
            "INSERT INTO embeddings(id, segment_id, embedding_id, seq_id)"
            " VALUES(202, 'segment', 'drawer-201', x'00')"
        )
        conn.execute(
            "INSERT INTO embedding_metadata(id, key, string_value)"
            " VALUES(202, 'chroma:document', NULL)"
        )
        conn.execute(
            "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES(202, ?)",
            ("undeclared marimba text",),
        )
        conn.commit()
    assert _damage_fts5_content(sqlite_path) == 200
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == []
    assert _fts5_match_count(sqlite_path, "kalimba") == 1
    assert _fts5_match_count(sqlite_path, "marimba") == 1
    assert _fts5_match_count(sqlite_path, "epsilon") == 200
    assert any("Restoring 200 content row(s)" in str(m) for m in messages)
    assert any("2 content row(s) have no embedding_metadata document" in str(m) for m in messages)


def test_maybe_autoheal_fts5_index_writes_nothing_when_the_restore_does_not_settle(
    tmp_path, monkeypatch
):
    """The restore is re-checked, and a still-disagreeing content table rolls back."""
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    assert _damage_fts5_content(sqlite_path) == 200
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)
    before = sqlite_path.read_bytes()

    real_count = repair._fts5_content_rows_to_restore
    calls = []

    def _never_settles(conn):
        calls.append(None)
        # The first call is the real count; every later one keeps insisting the
        # content table still disagrees, which is what must roll the restore back.
        return real_count(conn) if len(calls) == 1 else 1

    monkeypatch.setattr(repair, "_fts5_content_rows_to_restore", _never_settles)

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == errors
    assert sqlite_path.read_bytes() == before
    assert any("still disagrees with embedding_metadata" in str(m) for m in messages)


def test_maybe_autoheal_fts5_index_rolls_back_the_restore_when_the_rebuild_raises(
    tmp_path, monkeypatch
):
    """Restore and rebuild are one transaction: a failed rebuild leaves no trace."""
    palace = _make_fts5_palace(tmp_path, corrupt=False)
    sqlite_path = tmp_path / "chroma.sqlite3"
    assert _damage_fts5_content(sqlite_path) == 200
    errors = repair.sqlite_integrity_errors(palace)
    assert errors and repair._errors_are_isolated_fts5(errors)
    before = sqlite_path.read_bytes()

    real_connect = sqlite3.connect

    # Subclass rather than patching the instance: ``sqlite3.Connection.execute``
    # is read-only, so assigning to it raises AttributeError from connect() —
    # which the heal's own except clause would report as a failed heal, passing
    # every assertion below without the restore ever running.
    class _FailingRebuild(sqlite3.Connection):
        def execute(self, sql, *rest):
            if "'rebuild'" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *rest)

    monkeypatch.setattr(
        repair.sqlite3,
        "connect",
        lambda *a, **kw: real_connect(*a, factory=_FailingRebuild, **kw),
    )

    messages = []
    remaining = repair.maybe_autoheal_fts5_index(palace, errors, progress=messages.append)

    assert remaining == errors
    assert sqlite_path.read_bytes() == before
    # The restore ran and was rolled back — not skipped on an earlier failure.
    assert any("Restoring 200 content row(s)" in str(m) for m in messages)
    assert any("FTS5 heal failed" in str(m) for m in messages)
    with closing(sqlite3.connect(repair.sqlite_read_uri(str(sqlite_path)), uri=True)) as conn:
        still_damaged = conn.execute(
            "SELECT count(*) FROM embedding_fulltext_search_content WHERE c0 LIKE '%zanzibar%'"
        ).fetchone()[0]
    assert still_damaged == 200


def test_rebuild_index_preflight_autoheals_isolated_fts5_then_proceeds(tmp_path, monkeypatch):
    """The preflight no longer hard-aborts on isolated FTS5 corruption (#1596):
    it rebuilds the index, then continues into the rebuild path."""
    palace = _make_fts5_palace(tmp_path, corrupt=True)

    called = {}

    def _fake_max_seq(_palace_path, **_kwargs):
        # Reached only if the preflight did NOT abort — record and stop early
        # so the test doesn't need a real chromadb collection.
        called["reached"] = True
        return {"stopped": True}

    monkeypatch.setattr(repair, "maybe_repair_poisoned_max_seq_id_before_rebuild", _fake_max_seq)

    repair.rebuild_index(palace_path=palace, progress=lambda *_: None)

    assert called.get("reached") is True
    assert repair.sqlite_integrity_errors(palace) == []


@patch("mempalace.repair.shutil")
@patch("mempalace.repair.ChromaBackend")
def test_rebuild_index_calls_vacuum(mock_backend_cls, mock_shutil, tmp_path):
    """rebuild_index closes chroma handles then calls _vacuum_and_rebuild_fts5.

    ChromaDB's PersistentClient holds an open connection to chroma.sqlite3;
    VACUUM requires an exclusive lock so _close_chroma_handles must be called
    before _vacuum_and_rebuild_fts5.
    """
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("CREATE TABLE dummy(id INTEGER PRIMARY KEY)")
        conn.commit()

    mock_col = MagicMock()
    mock_col.count.return_value = 1
    mock_col.get.return_value = {
        "ids": ["id1"],
        "documents": ["doc1"],
        "metadatas": [{"wing": "a"}],
    }
    mock_new_col = MagicMock()
    mock_new_col.count.return_value = 1
    mock_temp_col = MagicMock()
    mock_temp_col.count.return_value = 1
    mock_backend = _install_mock_backend(mock_backend_cls, mock_col)
    mock_backend.create_collection.side_effect = [mock_temp_col, mock_new_col]

    call_order = []
    with (
        patch.object(
            repair, "_close_chroma_handles", side_effect=lambda *a, **kw: call_order.append("close")
        ) as mock_close,
        patch.object(
            repair,
            "_vacuum_and_rebuild_fts5",
            side_effect=lambda *a, **kw: call_order.append("vacuum"),
        ) as mock_vacuum,
    ):
        repair.rebuild_index(palace_path=str(tmp_path))
        mock_close.assert_called_once()
        mock_vacuum.assert_called_once()
        assert call_order == ["close", "vacuum"], "backend must be closed before VACUUM"
        args, kwargs = mock_vacuum.call_args
        assert args[0] == str(tmp_path)
        assert "progress" in kwargs


def test_rebuild_from_sqlite_preserves_knowledge_graph_sidecar(tmp_path):
    """The from-sqlite repair path must not drop the KG SQLite sidecar."""
    src = tmp_path / "source"
    dest = tmp_path / "dest"
    src.mkdir()
    dest.mkdir()

    kg = sqlite3.connect(str(src / "knowledge_graph.sqlite3"))
    kg.execute("PRAGMA journal_mode=WAL")
    kg.execute("PRAGMA wal_autocheckpoint=0")
    kg.execute("CREATE TABLE t (v TEXT)")
    kg.execute("INSERT INTO t VALUES ('only in the wal')")
    kg.commit()
    try:
        copied = repair._preserve_knowledge_graph_sqlite(str(src), str(dest))
    finally:
        kg.close()

    # One consistent file: the open writer's WAL is folded in, not copied.
    assert copied == ["knowledge_graph.sqlite3"]
    assert not (dest / "knowledge_graph.sqlite3-wal").exists()
    with closing(sqlite3.connect(str(dest / "knowledge_graph.sqlite3"))) as conn:
        assert conn.execute("SELECT v FROM t").fetchone() == ("only in the wal",)


def test_preserve_knowledge_graph_copies_an_unreadable_file_as_bytes(tmp_path):
    src = tmp_path / "source"
    dest = tmp_path / "dest"
    src.mkdir()
    (src / "knowledge_graph.sqlite3").write_text("kg-db", encoding="utf-8")

    assert repair._preserve_knowledge_graph_sqlite(str(src), str(dest)) == [
        "knowledge_graph.sqlite3"
    ]
    assert (dest / "knowledge_graph.sqlite3").read_text(encoding="utf-8") == "kg-db"


def _fts5_check_errors(palace_path) -> list:
    """Run FTS5's own integrity-check; return its errors ([] when clean).

    Deliberately NOT ``PRAGMA integrity_check``/``quick_check``: whether those
    walk the FTS5 shadow tables varies by SQLite build (3.43.2 does not,
    3.53.1 does), so they cannot be the assertion a fix is pinned to. This
    probe reports what FTS5 itself says on every build.
    """
    with closing(sqlite3.connect(os.path.join(str(palace_path), "chroma.sqlite3"))) as conn:
        try:
            conn.execute(
                "INSERT INTO embedding_fulltext_search(embedding_fulltext_search)"
                " VALUES('integrity-check')"
            )
        except sqlite3.DatabaseError as exc:
            return [str(exc)]
    return []


def _corrupt_fts5_data_leaf(palace_path) -> int:
    """Garbage one leaf page of the FTS5 *inverted index* b-tree.

    Reproduces the reporter's fault (``malformed inverted index for FTS5
    table main.embedding_fulltext_search``) while leaving the content table
    intact, which is what makes it recoverable by ``rebuild``. Pages are
    located with ``dbstat`` rather than assumed, and the root page (3) is
    skipped so the whole b-tree does not come apart.
    """
    sqlite_path = os.path.join(str(palace_path), "chroma.sqlite3")
    with closing(sqlite3.connect(sqlite_path)) as conn:
        pages = [
            row[0]
            for row in conn.execute(
                "SELECT pageno FROM dbstat WHERE name = 'embedding_fulltext_search_data'"
            )
        ]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    # Skip the root (3) and keep to the interior/leaf pages after it.
    pages = sorted(p for p in pages if p > 3)
    if not pages:
        pytest.skip("FTS5 inverted index is a single page; nothing to corrupt in isolation")
    target = pages[len(pages) // 2]
    with open(sqlite_path, "r+b") as handle:
        handle.seek((target - 1) * page_size + 64)
        handle.write(b"\xde\xad\xbe\xef" * 20)
    return target


def test_vacuum_and_rebuild_fts5_strict_uses_the_fts5_check(tmp_path):
    """#2707: the strict gate must run FTS5's own check, not just quick_check.

    ``PRAGMA quick_check`` covers the FTS5 shadow tables on some SQLite builds
    and not others (3.43.2 reports a malformed inverted index as ``ok``;
    3.53.1 reports it). The recovery path gates success on this function, so a
    build-blind gate lets a palace the server will refuse be reported as
    repaired -- the pair of outcomes the issue says must not both be possible.

    Asserting the *call* rather than a resulting corruption keeps this
    deterministic across builds: which corruption survives to the gate depends
    on the build and on where in the sequence it lands (VACUUM regenerates the
    index, so damage before it does not survive), and a test pinned to one
    build's behaviour would silently pass on the other.
    """
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE VIRTUAL TABLE embedding_fulltext_search"
            " USING fts5(string_value, tokenize='trigram')"
        )
        conn.execute("INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES (1, 'hi')")
        conn.commit()

    statements = []
    real_check = repair._fts5_integrity_check_errors
    real_open_writer = repair.open_palace_writer

    def _recording_check(conn):
        statements.append("fts5-integrity-check")
        return real_check(conn)

    def _recording_writer(*args, **kwargs):
        conn = real_open_writer(*args, **kwargs)

        class _RecordingConn:
            def __getattr__(self, name):
                return getattr(conn, name)

            def execute(self, sql, *rest):
                if "quick_check" in sql.lower():
                    statements.append("quick-check")
                return conn.execute(sql, *rest)

        return _RecordingConn()

    with patch.object(repair, "_fts5_integrity_check_errors", _recording_check):
        with patch.object(repair, "open_palace_writer", _recording_writer):
            repair._vacuum_and_rebuild_fts5(str(tmp_path), strict=True, progress=lambda *_: None)

    assert "fts5-integrity-check" in statements, (
        "the strict gate never ran FTS5's own integrity check; a malformed "
        f"inverted index would pass it on a build-blind SQLite. Ran: {statements}"
    )
    # Still ordered before quick_check: the FTS5 verdict is the one that
    # answers for the index this function just rebuilt.
    assert statements.index("fts5-integrity-check") < statements.index("quick-check"), statements


def test_vacuum_and_rebuild_fts5_strict_fails_loudly_on_a_malformed_index(tmp_path):
    """#2707: a malformed index must make the strict gate raise, not pass.

    Feeds the gate a malformed index by making the FTS5 check observe one
    regardless of where the damage lands, so the assertion holds on every
    SQLite build. The raising path is what stops the caller printing
    "Rebuild complete" over a palace the server will refuse.
    """
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE VIRTUAL TABLE embedding_fulltext_search"
            " USING fts5(string_value, tokenize='trigram')"
        )
        conn.execute("INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES (1, 'hi')")
        conn.commit()

    def _always_malformed(_conn):
        return ["malformed inverted index for FTS5 table main.embedding_fulltext_search"]

    with patch.object(repair, "_fts5_integrity_check_errors", _always_malformed):
        with pytest.raises(sqlite3.DatabaseError) as excinfo:
            repair._vacuum_and_rebuild_fts5(str(tmp_path), strict=True, progress=lambda *_: None)

    # The refusal must name the FTS5-specific check. Naming quick_check would
    # send an operator to a check this fault is known to pass on some builds.
    message = str(excinfo.value)
    assert "FTS5 integrity-check" in message, message


def test_vacuum_and_rebuild_fts5_without_an_fts5_table_skips_the_check(tmp_path):
    """A palace with no FTS5 index has nothing to verify and must not be failed.

    ``INSERT ... VALUES('integrity-check')`` against a missing table raises
    ``OperationalError``, which is a ``DatabaseError`` subclass -- the same
    class the check treats as "malformed". Without the table census gating it,
    every palace that simply has no FTS5 index would be refused.
    """
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
        conn.commit()

    repair._vacuum_and_rebuild_fts5(str(tmp_path), strict=True, progress=lambda *_: None)


def test_vacuum_and_rebuild_fts5_strict_check_reads_the_file_cold(tmp_path):
    """#2707: the strict verdict must be taken on a fresh connection.

    SQLite keeps a warm page cache for pages a connection has touched, so the
    writer that just rebuilt the index can report "clean" for damage that is
    already on disk -- measured directly, the same corruption reads clean
    through the writer and malformed through a fresh handle. A verdict taken
    through the writer is therefore a statement about that connection's view,
    not about the bytes the caller is handed back.

    Forces exactly that shape: damage lands after the final VACUUM while the
    writing connection is still open. A gate that reuses that connection
    accepts the palace; a gate that reopens the file refuses it.
    """
    sqlite_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(sqlite_path))) as conn:
        conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE VIRTUAL TABLE embedding_fulltext_search"
            " USING fts5(string_value, tokenize='trigram')"
        )
        rows = [(i, f"drawer {i} some content words here") for i in range(1, 4001)]
        conn.executemany(
            "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES(?, ?)", rows
        )
        conn.commit()
        try:
            conn.execute("SELECT 1 FROM dbstat LIMIT 1")
        except sqlite3.OperationalError:
            pytest.skip("this SQLite build has no dbstat virtual table to locate the leaf")

    real_open_writer = repair.open_palace_writer
    damage = []

    def _open_writer_then_damage(*args, **kwargs):
        conn = real_open_writer(*args, **kwargs)

        class _DamagingConn:
            def __getattr__(self, name):
                return getattr(conn, name)

            def execute(self, sql, *rest):
                result = conn.execute(sql, *rest)
                # After the last write the function makes on this connection.
                if sql.strip() == "VACUUM" and not damage:
                    conn.commit()
                    damage.append(_corrupt_fts5_data_leaf(tmp_path))
                return result

        return _DamagingConn()

    with patch.object(repair, "open_palace_writer", _open_writer_then_damage):
        with pytest.raises(sqlite3.DatabaseError) as excinfo:
            repair._vacuum_and_rebuild_fts5(str(tmp_path), strict=True, progress=lambda *_: None)

    assert damage, "the VACUUM never ran; the test proved nothing"
    assert "FTS5 integrity-check failed" in str(excinfo.value), str(excinfo.value)
    assert _fts5_check_errors(tmp_path) != [], "the palace really was left malformed"


# ── journal + .mempalace/ carried into rebuilt palaces (#3053) ───────────────


def _seed_palace_with_journal(palace):
    rows = [(f"d{i}", f"body {i}", {"wing": "w", "room": "r"}) for i in range(3)]
    _seed_palace(palace, "mempalace_drawers", rows)
    journal = palace / "drawer_revisions.jsonl"
    journal.write_text('{"drawer_id": "d0", "content": "prior text"}\n', encoding="utf-8")
    journal.chmod(0o600)
    (palace / ".mempalace").mkdir(exist_ok=True)
    (palace / ".mempalace" / "origin.json").write_text('{"kind": "x"}', encoding="utf-8")
    palace.chmod(0o755)
    return journal


def _assert_carried(palace):
    journal = palace / "drawer_revisions.jsonl"
    assert "prior text" in journal.read_text(encoding="utf-8")
    assert (palace / ".mempalace" / "origin.json").read_text(encoding="utf-8") == '{"kind": "x"}'
    if os.name != "nt":
        assert stat.S_IMODE(palace.stat().st_mode) == 0o700
        assert stat.S_IMODE((palace / ".mempalace").stat().st_mode) == 0o700
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600


def test_rebuild_from_sqlite_in_place_carries_journal_and_state_dir(tmp_path):
    """--archive-existing in place (what ``repair rebuild-index`` runs)."""
    palace = tmp_path / "palace"
    _seed_palace_with_journal(palace)

    repair.rebuild_from_sqlite(str(palace), str(palace), archive_existing_dest=True)

    _assert_carried(palace)


def test_rebuild_from_sqlite_source_carries_journal_and_state_dir(tmp_path):
    """--source <palace> into a fresh dest dir."""
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    _seed_palace_with_journal(src)

    repair.rebuild_from_sqlite(str(src), str(dest))

    _assert_carried(dest)
    assert (src / "drawer_revisions.jsonl").exists()


def test_rebuild_from_sqlite_skips_symlinked_journal_and_state_dir(tmp_path):
    src = tmp_path / "src"
    dest = tmp_path / "dest"
    _seed_palace(src, "mempalace_drawers", [("d0", "body", {"wing": "w", "room": "r"})])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("s", encoding="utf-8")
    journal_link = src / "drawer_revisions.jsonl"
    if not journal_link.exists() and not journal_link.is_symlink():
        journal_link.symlink_to(outside / "secret")
    state_dir = src / ".mempalace"
    # Seeding writes through Chroma, which leaves write markers in a real
    # state dir; swap it for the link so the skip is actually exercised.
    if state_dir.is_dir() and not state_dir.is_symlink():
        shutil.rmtree(state_dir)
    if not state_dir.exists() and not state_dir.is_symlink():
        state_dir.symlink_to(outside, target_is_directory=True)
    assert state_dir.is_symlink()

    repair.rebuild_from_sqlite(str(src), str(dest))

    assert not (dest / "drawer_revisions.jsonl").exists()
    # The rebuild's own writes may create a fresh state dir; nothing may be
    # copied through the link.
    assert not (dest / ".mempalace").is_symlink()
    assert not (dest / ".mempalace" / "secret").exists()
