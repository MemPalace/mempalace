"""The mine-time hallway recompute is capped by wing size.

After filing, both miners recompute hallways for the wing they filed into,
and that recompute reads every drawer in the wing, so on a very large wing
every auto-save hook that filed anything paid for the whole wing.
``max_wing_drawers`` stops the read just past the cap and keeps the wing's
stored hallways; ``hallways --rebuild`` stays uncapped.
"""

from unittest.mock import MagicMock, patch

import pytest

with patch.dict("sys.modules", {"chromadb": MagicMock()}):
    from mempalace import hallways as hallways_mod

from tests.test_hallways_pagination import (
    _chroma_fixture_palace,
    _collection_that_counts_fetched_rows,
    _use_tmp_hallway_file,
)

SEED = {
    "id": "hallway_big_Old_Pair",
    "wing": "big",
    "entity_a": "Old",
    "entity_b": "Pair",
    "rooms": ["r"],
    "co_occurrence_count": 2,
}


def _pairs(hallways):
    return [(h["entity_a"], h["entity_b"], h["co_occurrence_count"], h["rooms"]) for h in hallways]


def _drawers(n, wing="big"):
    return [{"wing": wing, "room": "r", "entities": "Alice;Bob"} for _ in range(n)]


class TestCapOnPagedRead:
    def test_over_cap_raises_and_keeps_stored_hallways(self, tmp_path, monkeypatch):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        hallways_mod._save_hallways([SEED])
        col, _calls = _collection_that_counts_fetched_rows(_drawers(12_000))

        with pytest.raises(hallways_mod.WingTooLargeForHallways) as exc:
            hallways_mod.compute_hallways_for_wing("big", col=col, max_wing_drawers=6_000)

        assert "hallways --rebuild --wing big" in str(exc.value)
        assert [h["id"] for h in hallways_mod._load_hallways()] == [SEED["id"]]

    def test_over_cap_stops_reading_past_the_cap(self, tmp_path, monkeypatch):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, calls = _collection_that_counts_fetched_rows(_drawers(50_000))

        with pytest.raises(hallways_mod.WingTooLargeForHallways):
            hallways_mod.compute_hallways_for_wing("big", col=col, max_wing_drawers=6_000)

        # Pages are 5000 rows: the second page crosses 6000, and nothing after it is read.
        assert sum(c["served"] for c in calls) == 10_000

    def test_at_or_under_cap_computes_as_before(self, tmp_path, monkeypatch):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, _ = _collection_that_counts_fetched_rows(_drawers(6_000))
        capped = hallways_mod.compute_hallways_for_wing("big", col=col, max_wing_drawers=6_000)

        _use_tmp_hallway_file(monkeypatch, tmp_path / "uncapped")
        (tmp_path / "uncapped").mkdir()
        col, _ = _collection_that_counts_fetched_rows(_drawers(6_000))
        uncapped = hallways_mod.compute_hallways_for_wing("big", col=col)

        assert capped and _pairs(capped) == _pairs(uncapped)

    @pytest.mark.parametrize("cap", [None, 0])
    def test_none_or_zero_means_no_cap(self, tmp_path, monkeypatch, cap):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, _ = _collection_that_counts_fetched_rows(_drawers(12_000))
        created = hallways_mod.compute_hallways_for_wing("big", col=col, max_wing_drawers=cap)
        assert _pairs(created) == [("Alice", "Bob", 12_000, ["r"])]

    def test_cap_counts_only_the_wing(self, tmp_path, monkeypatch):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, _ = _collection_that_counts_fetched_rows(_drawers(100, "small") + _drawers(20_000))
        created = hallways_mod.compute_hallways_for_wing("small", col=col, max_wing_drawers=500)
        assert created


class TestCapOnChromaSqlitePass:
    def test_over_cap_raises_without_paging(self, tmp_path, monkeypatch):
        from mempalace.backends.chroma import ChromaCollection

        col = _chroma_fixture_palace(tmp_path)
        _use_tmp_hallway_file(monkeypatch, tmp_path)

        def _no_paging(*_a, **_k):
            raise AssertionError("capped sqlite pass fell back to paging")

        monkeypatch.setattr(ChromaCollection, "get", _no_paging)
        with pytest.raises(hallways_mod.WingTooLargeForHallways):
            hallways_mod.compute_hallways_for_wing("w", col=col, min_count=1, max_wing_drawers=1)

    def test_under_cap_matches_uncapped(self, tmp_path, monkeypatch):
        col = _chroma_fixture_palace(tmp_path)
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        uncapped = hallways_mod.compute_hallways_for_wing("w", col=col, min_count=1)
        capped = hallways_mod.compute_hallways_for_wing(
            "w", col=col, min_count=1, max_wing_drawers=1_000
        )
        assert capped == uncapped and capped


class TestCapCountsTheSameOnEveryPath:
    """The cap counts every drawer of the wing, with entities or not.

    The Chroma sqlite pass reads only the drawers that hold entities, while
    paging reads them all; the cap has to count the same drawers on both, or
    one wing is capped on one backend and recomputed on another.
    """

    # Wing ``w`` of the fixture: 11 drawers, one of them without an
    # ``entities`` key at all.
    WING_DRAWERS = 11

    @pytest.fixture(params=["sqlite", "paged"])
    def col(self, request, tmp_path, monkeypatch):
        col = _chroma_fixture_palace(tmp_path)
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        if request.param == "paged":
            monkeypatch.setattr(hallways_mod, "_wing_metadata_from_sqlite", lambda *_a: None)
        return col

    def test_one_under_the_wing_size_is_over_the_cap(self, col):
        with pytest.raises(hallways_mod.WingTooLargeForHallways):
            hallways_mod.compute_hallways_for_wing(
                "w", col=col, min_count=1, max_wing_drawers=self.WING_DRAWERS - 1
            )

    def test_the_wing_size_is_within_the_cap(self, col):
        assert hallways_mod.compute_hallways_for_wing(
            "w", col=col, min_count=1, max_wing_drawers=self.WING_DRAWERS
        )


class TestSkipMessage:
    def test_names_the_wing_the_setting_and_the_rebuild_command(self):
        line = str(hallways_mod.WingTooLargeForHallways("big", 100_000))
        assert "\n" not in line
        assert "'big'" in line and "100,000" in line
        assert "hallway_auto_max_wing_drawers" in line
        assert "MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS" in line
        assert line.endswith("mempalace hallways --rebuild --wing big")

    def test_rebuild_command_quotes_a_palace_path_with_a_space(self, tmp_path):
        from mempalace.config import MempalaceConfig

        palace = tmp_path / "my palace"
        exc = hallways_mod.WingTooLargeForHallways(
            "big",
            5,
            palace_path=hallways_mod._mined_palace(MempalaceConfig(palace_path=str(palace))),
        )
        assert str(exc).endswith(f'mempalace --palace "{palace}" hallways --rebuild --wing big')

    def test_default_palace_is_named_too(self, monkeypatch):
        """The default palace of the mining process need not be the default
        of the shell the command is run from, so it is always named."""
        import os

        from mempalace.config import MempalaceConfig

        default = os.path.abspath(os.path.expanduser(MempalaceConfig().palace_path))
        assert hallways_mod._mined_palace(MempalaceConfig()) == default
        assert hallways_mod._mined_palace(None) == default

    def test_wing_with_a_space_is_quoted(self):
        assert hallways_mod.rebuild_command("my wing") == (
            'mempalace hallways --rebuild --wing "my wing"'
        )

    def test_capped_compute_names_the_palace_it_read(self, tmp_path, monkeypatch):
        from mempalace.config import MempalaceConfig

        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, _ = _collection_that_counts_fetched_rows(_drawers(20))
        config = MempalaceConfig(palace_path=str(tmp_path / "palace"))
        with pytest.raises(hallways_mod.WingTooLargeForHallways) as exc:
            hallways_mod.compute_hallways_for_wing(
                "big", col=col, config=config, max_wing_drawers=10
            )
        assert "--palace" in str(exc.value) and str(tmp_path / "palace") in str(exc.value)


class TestConfig:
    def _cfg(self, tmp_path, file_value=None):
        import json

        from mempalace.config import MempalaceConfig

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir(exist_ok=True)
        data = {} if file_value is None else {"hallway_auto_max_wing_drawers": file_value}
        (cfg_dir / "config.json").write_text(json.dumps(data))
        return MempalaceConfig(config_dir=str(cfg_dir))

    def test_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", raising=False)
        assert self._cfg(tmp_path).hallway_auto_max_wing_drawers == 100_000

    def test_file_value_and_zero(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", raising=False)
        assert self._cfg(tmp_path, 50_000).hallway_auto_max_wing_drawers == 50_000
        assert self._cfg(tmp_path, 0).hallway_auto_max_wing_drawers == 0

    def test_env_beats_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", "7")
        assert self._cfg(tmp_path, 50_000).hallway_auto_max_wing_drawers == 7

    @pytest.mark.parametrize("bad", [-1, "lots"])
    def test_bad_file_value_falls_back_to_default(self, tmp_path, monkeypatch, bad):
        monkeypatch.delenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", raising=False)
        assert self._cfg(tmp_path, bad).hallway_auto_max_wing_drawers == 100_000


class TestMineCallers:
    def test_convo_miner_passes_cap_and_reports_skip(self, tmp_path, monkeypatch, capsys):
        from mempalace import convo_miner
        from mempalace.config import MempalaceConfig

        monkeypatch.setenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", "6000")
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, calls = _collection_that_counts_fetched_rows(_drawers(50_000))

        convo_miner._compute_hallways_for_wing_safe(
            "big", col, drawers_filed=3, config=MempalaceConfig(palace_path=tmp_path / "palace")
        )

        lines = [ln for ln in capsys.readouterr().out.splitlines() if "hallways" in ln.lower()]
        assert len(lines) == 1, lines
        assert lines[0].strip().startswith("Hallways not recomputed for wing 'big'")
        assert "hallways --rebuild --wing big" in lines[0]
        assert sum(c["served"] for c in calls) == 10_000

    def test_project_mine_over_the_cap_prints_one_line(self, tmp_path, monkeypatch, capsys):
        """A project mine of several files into an over-cap wing says so
        once, naming the wing, the setting and the command for its palace."""
        import yaml

        from mempalace.miner import mine

        monkeypatch.setenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", "1")
        project = tmp_path / "proj"
        for name in ("a.py", "b.py", "c.py"):
            path = project / "backend" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"def {name[0]}():\n    print('hello world')\n" * 20)
        (project / "mempalace.yaml").write_text(
            yaml.dump(
                {"wing": "capped_wing", "rooms": [{"name": "backend", "description": "code"}]}
            )
        )
        palace = tmp_path / "palace"

        mine(str(project), str(palace))

        captured = capsys.readouterr()
        lines = [
            ln
            for ln in (captured.out + captured.err).splitlines()
            if "hallway" in ln.lower() and "capped_wing" in ln
        ]
        assert len(lines) == 1, lines
        line = lines[0]
        assert "MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS" in line
        assert "hallway_auto_max_wing_drawers" in line
        assert f"--palace {palace} hallways --rebuild --wing capped_wing" in line

    def test_rebuild_command_is_uncapped(self):
        from pathlib import Path

        import mempalace

        src = (Path(mempalace.__file__).parent / "cli" / "cmd_query.py").read_text()
        assert "compute_hallways_for_wing(w, col=col, config=config)" in src
        assert "max_wing_drawers" not in src


def _qdrant_wing(n, wing="big", entities="Alice;Bob"):
    """A real QdrantCollection over a fake REST client holding ``n`` drawers
    of ``wing``; ``served`` counts every point the client scrolled back."""
    from mempalace.backends import qdrant as q
    from mempalace.backends.base import PalaceRef

    meta = {"wing": wing, "room": "r"}
    if entities is not None:
        meta["entities"] = entities
    points = [
        {
            "id": f"p{i}",
            "payload": {
                q._PAYLOAD_ID: f"d{i}",
                q._PAYLOAD_DOCUMENT: "verbatim drawer text",
                q._PAYLOAD_METADATA: dict(meta),
            },
        }
        for i in range(n)
    ]
    served = {"points": 0, "passes": 0}

    def scroll(_collection, *, qdrant_filter=None, limit=4096, offset=None, with_vector=False):
        start = offset or 0
        if start == 0:
            served["passes"] += 1
        page = points[start : start + limit]
        served["points"] += len(page)
        return page, (start + limit if start + limit < len(points) else None)

    client = MagicMock()
    client.scroll_points.side_effect = scroll
    backend = MagicMock()
    backend._closed = False
    col = q.QdrantCollection(
        backend=backend,
        client=client,
        config=q._QdrantConfig(url="http://localhost:6333"),
        palace=PalaceRef(id="p", local_path=None),
        collection_name="mempalace",
        remote_collection="r",
    )
    col._remote_exists = lambda: True
    return col, served


class TestCapReadsTheWingOnce:
    """Under the cap, a capped recompute reads the wing once, as an uncapped
    one does: counting and collecting happen in the same pass. A separate
    count pass doubled the read on backends whose ``iter_metadata`` cannot
    project one key in an index (Qdrant scrolls each drawer's full payload)."""

    def test_qdrant_under_cap_scrolls_each_drawer_once(self, tmp_path, monkeypatch):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, served = _qdrant_wing(3_000)

        uncapped = hallways_mod.compute_hallways_for_wing("big", col=col, min_count=1)
        uncapped_points = served["points"]
        served.update(points=0, passes=0)
        capped = hallways_mod.compute_hallways_for_wing(
            "big", col=col, min_count=1, max_wing_drawers=100_000
        )

        assert _pairs(capped) == _pairs(uncapped) == [("Alice", "Bob", 3_000, ["r"])]
        assert uncapped_points == 3_000
        assert served == {"points": 3_000, "passes": 1}

    def test_qdrant_over_cap_stops_in_the_first_pass(self, tmp_path, monkeypatch):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        hallways_mod._save_hallways([SEED])
        col, served = _qdrant_wing(20_000)

        with pytest.raises(hallways_mod.WingTooLargeForHallways):
            hallways_mod.compute_hallways_for_wing(
                "big", col=col, min_count=1, max_wing_drawers=5_000
            )

        assert served["passes"] == 1 and served["points"] < 20_000
        assert [h["id"] for h in hallways_mod._load_hallways()] == [SEED["id"]]

    def test_qdrant_wing_without_entities_still_clears_old_hallways(self, tmp_path, monkeypatch):
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        hallways_mod._save_hallways([SEED])
        col, served = _qdrant_wing(50, entities=None)

        assert (
            hallways_mod.compute_hallways_for_wing(
                "big", col=col, min_count=1, max_wing_drawers=100
            )
            == []
        )
        assert served == {"points": 50, "passes": 1}
        assert hallways_mod._load_hallways() == []

    @pytest.mark.parametrize("wing", ["w", "bare"])
    def test_chroma_under_cap_matches_uncapped_in_one_pass(self, tmp_path, monkeypatch, wing):
        from mempalace.backends.chroma import ChromaCollection

        col = _chroma_fixture_palace(tmp_path)
        stale = [{**SEED, "id": f"hallway_{wing}_Old_Pair", "wing": wing}]
        real = ChromaCollection.iter_metadata
        passes = []

        def recording(self, keys=None, *, require_key=None, equals=None):
            passes.append(equals)
            return real(self, keys, require_key=require_key, equals=equals)

        results = {}
        for label, cap in (("uncapped", None), ("capped", 1_000)):
            (tmp_path / label).mkdir()
            _use_tmp_hallway_file(monkeypatch, tmp_path / label)
            hallways_mod._save_hallways(stale)
            monkeypatch.setattr(ChromaCollection, "iter_metadata", recording)
            passes.clear()
            created = hallways_mod.compute_hallways_for_wing(
                wing, col=col, min_count=1, max_wing_drawers=cap
            )
            results[label] = (_pairs(created), _pairs(hallways_mod._load_hallways()))
            if cap:
                assert passes == [{"wing": wing}]
        assert results["capped"] == results["uncapped"]


class TestSkipLineReachesTheMineOutput:
    def test_project_mine_skip_line_is_in_the_captured_mine_output(self, monkeypatch):
        """The MCP mine tool and the hub return only the mine's stdout, so
        the skip line must be printed there, not to stderr."""
        from mempalace import miner
        from mempalace.config import MempalaceConfig
        from mempalace.mcp_server import _capture_fd_stdout

        def over_cap(wing, col=None, config=None, max_wing_drawers=None, **_kw):
            raise miner.WingTooLargeForHallways(wing, max_wing_drawers, "/p")

        monkeypatch.setattr(miner, "compute_hallways_for_wing", over_cap)
        monkeypatch.setenv("MEMPALACE_HALLWAY_AUTO_MAX_WING_DRAWERS", "5")
        _, output = _capture_fd_stdout(
            lambda: miner._compute_hallways_after_mine("big", object(), MempalaceConfig())
        )
        assert "Hallways not recomputed for wing 'big'" in output
        assert "hallways --rebuild --wing big" in output


class TestRebuildCommandAlwaysNamesThePalace:
    """The printed command is run later from another shell, whose default
    palace can differ from the mining process's (``MEMPALACE_PALACE_PATH`` is
    set to the mined palace by the MCP ``--palace`` guard, the daemon and the
    hub), so it always carries the mined palace's absolute path."""

    def test_env_pointing_at_the_mined_palace_still_names_it(self, tmp_path, monkeypatch):
        from mempalace.config import MempalaceConfig

        palace = tmp_path / "mined"
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(palace))
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, _ = _collection_that_counts_fetched_rows(_drawers(20))
        with pytest.raises(hallways_mod.WingTooLargeForHallways) as exc:
            hallways_mod.compute_hallways_for_wing(
                "big",
                col=col,
                config=MempalaceConfig(palace_path=str(palace)),
                max_wing_drawers=10,
            )
        assert str(exc.value).endswith(f"mempalace --palace {palace} hallways --rebuild --wing big")

    def test_relative_palace_path_is_made_absolute(self, tmp_path, monkeypatch):
        from mempalace.config import MempalaceConfig

        monkeypatch.chdir(tmp_path)
        _use_tmp_hallway_file(monkeypatch, tmp_path)
        col, _ = _collection_that_counts_fetched_rows(_drawers(20))
        with pytest.raises(hallways_mod.WingTooLargeForHallways) as exc:
            hallways_mod.compute_hallways_for_wing(
                "big",
                col=col,
                config=MempalaceConfig(palace_path="rel_palace"),
                max_wing_drawers=10,
            )
        assert f"--palace {tmp_path / 'rel_palace'} hallways" in str(exc.value)
