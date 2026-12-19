"""The mine-time hallway recompute is capped by wing size.

After filing, both miners recompute hallways for the wing they filed into,
and that recompute reads every drawer in the wing. On a 242k-drawer
``sessions`` wing (Qdrant) it took 19 s and 2.5 GB RSS on every auto-save
hook that filed anything. ``max_wing_drawers`` stops the read just past the
cap and keeps the wing's stored hallways; ``hallways --rebuild`` stays
uncapped.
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

        assert "mempalace hallways --rebuild --wing big" in str(exc.value)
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

    def test_rebuild_command_targets_a_non_default_palace(self, tmp_path):
        from mempalace.config import MempalaceConfig

        palace = tmp_path / "my palace"
        exc = hallways_mod.WingTooLargeForHallways(
            "big",
            5,
            palace_path=hallways_mod._non_default_palace(MempalaceConfig(palace_path=str(palace))),
        )
        assert str(exc).endswith(f'mempalace --palace "{palace}" hallways --rebuild --wing big')

    def test_default_palace_needs_no_palace_flag(self):
        from mempalace.config import MempalaceConfig

        assert hallways_mod._non_default_palace(MempalaceConfig()) is None
        assert hallways_mod._non_default_palace(None) is None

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
