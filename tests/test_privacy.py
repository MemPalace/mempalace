"""Tests for ``<private>…</private>`` span redaction across ingestion paths (#3089)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import mempalace.hooks_cli as hooks_cli
import mempalace.mcp_server as mcp_server
from mempalace.config import MempalaceConfig
from mempalace.convo_miner import file_conversation_exchange, mine_convos
from mempalace.diary_ingest import ingest_diaries
from mempalace.format_miner import ExtractionStatus, mine_formats
from mempalace.knowledge_graph import KnowledgeGraph
from mempalace.miner import add_drawer as miner_add_drawer, mine as mine_project
from mempalace.palace import get_collection
from mempalace.privacy import PRIVATE_MARKER, redact_private_spans
from mempalace.sources.base import DrawerRecord
from mempalace.sources.context import PalaceContext
from mempalace.sweeper import sweep


def _write_claude_jsonl(path: Path, messages: list[tuple[str, str]]) -> None:
    """Write a minimal Claude Code JSONL transcript."""
    lines = []
    for idx, (role, content) in enumerate(messages):
        lines.append(
            json.dumps(
                {
                    "type": role,
                    "uuid": f"msg-{idx}",
                    "sessionId": "sess-privacy-1",
                    "timestamp": f"2026-11-30T10:00:0{idx}Z",
                    "message": {"role": role, "content": content},
                }
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ── Pure redactor unit tests ────────────────────────────────────────────────


class TestRedactPrivateSpans:
    def test_single_span_replaced_with_marker(self):
        raw = "Use token <private>sk-live-secret-123</private> to call the API."
        out = redact_private_spans(raw)
        assert out == f"Use token {PRIVATE_MARKER} to call the API."
        assert "sk-live-secret-123" not in out

    def test_case_insensitive_and_multiline(self):
        raw = "Before\n<PRIVATE>\nline one secret\nline two secret\n</Private>\nAfter"
        out = redact_private_spans(raw)
        assert out == f"Before\n{PRIVATE_MARKER}\nAfter"
        assert "secret" not in out

    def test_multiple_spans(self):
        raw = "a <private>one</private> b <PRIVATE>two</PRIVATE> c"
        assert redact_private_spans(raw) == "a [private] b [private] c"

    def test_nested_spans_do_not_leak_outer_tail(self):
        raw = "start <private>outer <private>inner</private> tail-secret</private> end"
        out = redact_private_spans(raw)
        assert out == "start [private] end"
        assert "outer" not in out
        assert "inner" not in out
        assert "tail-secret" not in out

    def test_unclosed_and_stray_tags_do_not_swallow_normal_text(self):
        assert redact_private_spans("literal <private> mention") == "literal <private> mention"
        assert redact_private_spans("literal </private> mention") == "literal </private> mention"
        mixed = "literal <private> mention then <private>top-secret</private> done"
        assert redact_private_spans(mixed) == "literal <private> mention then [private] done"

    def test_attributes_supported_and_unrelated_tags_untouched(self):
        raw = '<private reason="pii">ssn-1234</private> and <private_key>keep</private_key>'
        out = redact_private_spans(raw)
        assert out == "[private] and <private_key>keep</private_key>"

    def test_disabled_returns_text_verbatim(self):
        raw = "keep <private>secret</private>"
        assert redact_private_spans(raw, enabled=False) == raw


# ── Config toggle tests ─────────────────────────────────────────────────────


class TestConfigSwitch:
    def test_default_is_enabled(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        cfg = MempalaceConfig(config_dir=str(tmp_path))
        assert cfg.redact_private_spans is True

    def test_config_json_can_disable(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        (tmp_path / "config.json").write_text(
            json.dumps({"redact_private_spans": False}), encoding="utf-8"
        )
        cfg = MempalaceConfig(config_dir=str(tmp_path))
        assert cfg.redact_private_spans is False

    def test_env_overrides_config_json(self, tmp_path, monkeypatch):
        (tmp_path / "config.json").write_text(
            json.dumps({"redact_private_spans": True}), encoding="utf-8"
        )
        monkeypatch.setenv("MEMPALACE_REDACT_PRIVATE_SPANS", "0")
        assert MempalaceConfig(config_dir=str(tmp_path)).redact_private_spans is False

        (tmp_path / "config.json").write_text(
            json.dumps({"redact_private_spans": False}), encoding="utf-8"
        )
        monkeypatch.setenv("MEMPALACE_REDACT_PRIVATE_SPANS", "1")
        assert MempalaceConfig(config_dir=str(tmp_path)).redact_private_spans is True

    def test_unrecognized_value_fails_closed_true(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        (tmp_path / "config.json").write_text(
            json.dumps({"redact_private_spans": "maybe"}), encoding="utf-8"
        )
        assert MempalaceConfig(config_dir=str(tmp_path)).redact_private_spans is True


# ── Miner ingestion paths ───────────────────────────────────────────────────


class TestMinersRedactPrivateSpans:
    def test_convo_miner_redacts_transcript_drawers(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        convo_dir = tmp_path / "convos"
        convo_dir.mkdir()
        palace_dir = tmp_path / "palace"
        secret = "ULTRA_SECRET_PASSPHRASE_98765"

        transcript = convo_dir / "session.jsonl"
        _write_claude_jsonl(
            transcript,
            [
                (
                    "user",
                    "Please help me configure the deployment pipeline. "
                    f"Use <PRIVATE>\n{secret}\n</private> only for this reply and explain the steps.",
                ),
                (
                    "assistant",
                    "Sure, here is the deployment pipeline checklist using your environment.",
                ),
            ],
        )

        mine_convos(str(convo_dir), str(palace_dir), wing="test_wing")

        col = get_collection(str(palace_dir))
        data = col.get(include=["documents", "metadatas"])
        docs = data.get("documents") or []
        metas = data.get("metadatas") or []
        assert docs, "expected at least one mined drawer"
        combined_docs = "\n".join(docs)
        assert secret not in combined_docs
        assert PRIVATE_MARKER in combined_docs
        assert "deployment pipeline" in combined_docs
        for meta in metas:
            assert secret not in json.dumps(meta or {})

    def test_convo_miner_respects_disable_switch(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MEMPALACE_REDACT_PRIVATE_SPANS", "false")
        convo_dir = tmp_path / "convos"
        convo_dir.mkdir()
        palace_dir = tmp_path / "palace"
        secret = "KEEP_WHEN_DISABLED_TOKEN"

        _write_claude_jsonl(
            convo_dir / "session.jsonl",
            [
                ("user", f"Keep this <private>{secret}</private> when redaction is disabled."),
                ("assistant", "Understood, preserving verbatim text when the switch is off."),
            ],
        )

        mine_convos(str(convo_dir), str(palace_dir), wing="test_wing")
        col = get_collection(str(palace_dir))
        docs = col.get(include=["documents"]).get("documents") or []
        assert any(secret in doc for doc in docs)

    def test_file_conversation_exchange_redacts(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        palace_dir = tmp_path / "palace"
        col = get_collection(str(palace_dir), create=True)
        secret = "LIVE_EXCHANGE_SECRET_42"

        drawer_id = file_conversation_exchange(
            col,
            wing="wing_live",
            room="chat",
            text=f"User asked about billing with <private>{secret}</private> attached.",
            source_file="live://session",
            agent="hermes",
        )
        assert drawer_id is not None
        got = col.get(ids=[drawer_id], include=["documents", "metadatas"])
        doc = got["documents"][0]
        assert secret not in doc
        assert PRIVATE_MARKER in doc
        assert secret not in json.dumps(got["metadatas"][0])

    def test_project_miner_and_legacy_add_drawer_redact(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        palace_dir = tmp_path / "palace"
        secret = "PROJECT_FILE_SECRET_TOKEN"

        (project_dir / "mempalace.yaml").write_text(
            "wing: test_proj\nrooms:\n  - name: notes\n    description: Notes\n",
            encoding="utf-8",
        )
        (project_dir / "notes.md").write_text(
            "Architecture note for our backend service.\n"
            f"Temporary credential <private>{secret}</private> must never be stored.\n"
            "Everything else in this architecture note stays verbatim.\n",
            encoding="utf-8",
        )

        mine_project(str(project_dir), str(palace_dir))
        col = get_collection(str(palace_dir))
        data = col.get(include=["documents", "metadatas"])
        docs = data.get("documents") or []
        assert docs
        assert all(secret not in d for d in docs)
        assert any(PRIVATE_MARKER in d for d in docs)
        assert all(secret not in json.dumps(m or {}) for m in (data.get("metadatas") or []))

        legacy_secret = "LEGACY_DRAWER_SECRET_XYZ"
        miner_add_drawer(
            col,
            "test_proj",
            "notes",
            f"Manual drawer with <private>{legacy_secret}</private> inside.",
            str(project_dir / "notes.md"),
            99,
            "tester",
        )
        all_docs = col.get(include=["documents"]).get("documents") or []
        assert all(legacy_secret not in d for d in all_docs)

    def test_sweeper_redacts_transcript(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        palace_dir = tmp_path / "palace"
        transcript = tmp_path / "sweep.jsonl"
        secret = "SWEEPER_SECRET_TOKEN_777"
        _write_claude_jsonl(
            transcript,
            [("user", f"Sweep this message but hide <private>{secret}</private> please.")],
        )

        result = sweep(str(transcript), str(palace_dir))
        assert result["drawers_added"] == 1
        col = get_collection(str(palace_dir))
        docs = col.get(include=["documents"]).get("documents") or []
        assert len(docs) == 1
        assert secret not in docs[0]
        assert PRIVATE_MARKER in docs[0]

    def test_diary_ingest_redacts(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        diary_dir = tmp_path / "diaries"
        diary_dir.mkdir()
        palace_dir = tmp_path / "palace"
        secret = "DAILY_DIARY_SECRET_999"
        (diary_dir / "2026-11-30.md").write_text(
            "## Deployment Review\n"
            f"Reviewed database rollout with <private>{secret}</private> omitted from memory.\n"
            "All services remained healthy throughout the migration window.\n",
            encoding="utf-8",
        )

        ingest_diaries(diary_dir, str(palace_dir), wing="wing_daily")
        col = get_collection(str(palace_dir))
        docs = col.get(include=["documents"]).get("documents") or []
        assert docs
        assert all(secret not in d for d in docs)
        assert any(PRIVATE_MARKER in d for d in docs)

    def test_format_miner_redacts(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        palace_dir = tmp_path / "palace"
        pdf_file = docs_dir / "brief.pdf"
        pdf_file.write_bytes(b"%PDF-1.4 stub")
        secret = "FORMAT_MINER_SECRET_888"

        monkeypatch.setattr(
            "mempalace.format_miner.extract_text",
            lambda _path: (
                "Quarterly architecture review document covering storage and search.\n"
                f"Internal key <private>{secret}</private> must not be filed.\n",
                ExtractionStatus.OK,
            ),
        )

        mine_formats(str(docs_dir), str(palace_dir), wing="wing_docs")
        col = get_collection(str(palace_dir))
        docs = col.get(include=["documents"]).get("documents") or []
        assert docs
        assert all(secret not in d for d in docs)
        assert any(PRIVATE_MARKER in d for d in docs)

    def test_source_adapter_context_upsert_drawer_redacts(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        palace_dir = tmp_path / "palace"
        col = get_collection(str(palace_dir), create=True)
        kg = KnowledgeGraph(db_path=str(tmp_path / "kg.sqlite3"))
        secret = "ADAPTER_SECRET_VALUE"
        try:
            ctx = PalaceContext(
                drawer_collection=col,
                knowledge_graph=kg,
                palace_path=str(palace_dir),
                config=MempalaceConfig(config_dir=str(tmp_path / "cfg")),
                adapter_name="test-adapter",
                adapter_version="1.0",
            )
            ctx.upsert_drawer(
                DrawerRecord(
                    content=f"Adapter note <private>{secret}</private> kept safe.",
                    source_file=str(tmp_path / "item.txt"),
                    chunk_index=0,
                    metadata={"wing": "wing_test", "room": "general"},
                )
            )
            docs = col.get(include=["documents"]).get("documents") or []
            assert len(docs) == 1
            assert secret not in docs[0]
            assert PRIVATE_MARKER in docs[0]
        finally:
            kg.close()


# ── Save/Stop/SessionEnd/PreCompact hook paths ──────────────────────────────


class TestHooksRedactPrivateSpans:
    @pytest.fixture(autouse=True)
    def _isolate_hooks(self, monkeypatch, tmp_path):
        root = tmp_path / ".mempalace"
        state_dir = root / "hook_state"
        state_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(hooks_cli, "PALACE_ROOT", root)
        monkeypatch.setattr(hooks_cli, "STATE_DIR", state_dir)
        monkeypatch.setattr(hooks_cli, "_MINE_PID_DIR", state_dir / "mine_pids")
        monkeypatch.setattr(hooks_cli, "_state_dir_initialized", False)
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)

    def test_extract_recent_messages_redacts_before_truncation(self, tmp_path):
        secret_head = "SECRET_HEAD_TOKEN"
        secret_tail = "SECRET_TAIL_PAST_200_CHARS"
        long_padding = "x" * 240
        transcript = tmp_path / "session.jsonl"
        _write_claude_jsonl(
            transcript,
            [
                (
                    "user",
                    f"Investigate timeout <private>{secret_head} {long_padding} {secret_tail}</private> in worker.",
                ),
            ],
        )

        msgs = hooks_cli._extract_recent_messages(str(transcript))
        assert len(msgs) == 1
        assert secret_head not in msgs[0]
        assert secret_tail not in msgs[0]
        assert PRIVATE_MARKER in msgs[0]
        assert "Investigate timeout [private] in worker." == msgs[0]

    def test_extract_recent_messages_codex_format_redacts(self, tmp_path):
        secret = "CODEX_HOOK_SECRET_123"
        transcript = tmp_path / "codex.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "user_message",
                        "message": f"Debug router <PRIVATE>{secret}</PRIVATE> behavior.",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        msgs = hooks_cli._extract_recent_messages(str(transcript))
        assert msgs == ["Debug router [private] behavior."]
        assert secret not in msgs[0]

    def test_extract_themes_ignores_private_marker_and_secret(self, tmp_path):
        secret_word = "confidentialtoken"
        transcript = tmp_path / "session.jsonl"
        _write_claude_jsonl(
            transcript,
            [
                (
                    "user",
                    f"Kubernetes ingress routing with <private>{secret_word} {secret_word}</private>.",
                )
            ],
        )
        msgs = hooks_cli._extract_recent_messages(str(transcript))
        themes = hooks_cli._extract_themes(msgs)
        assert secret_word not in themes
        assert "private" not in themes
        assert "kubernetes" in themes

    def test_stop_and_session_end_and_precompact_hooks_do_not_leak_secret(
        self, tmp_path, monkeypatch
    ):
        secret = "HOOK_DIARY_SECRET_ALPHA"
        transcript = tmp_path / "session.jsonl"
        # Enough user messages to cross SAVE_INTERVAL for hook_stop.
        msgs = [
            (
                "user",
                f"Turn {i}: refactor auth handler with <private>{secret}_{i}</private> safely.",
            )
            for i in range(hooks_cli.SAVE_INTERVAL)
        ]
        _write_claude_jsonl(transcript, msgs)

        queued_payloads: list[dict] = []
        ingested_paths: list[str] = []

        def fake_queue(payload: dict) -> bool:
            queued_payloads.append(payload)
            return True

        monkeypatch.setattr(hooks_cli, "_queue_diary_checkpoint", fake_queue)
        monkeypatch.setattr(hooks_cli, "_ingest_transcript", lambda p: ingested_paths.append(p))
        monkeypatch.setattr(hooks_cli, "_maybe_auto_ingest", lambda: None)
        monkeypatch.setattr(hooks_cli, "_mine_sync", lambda: None)

        # 1) Stop hook
        stop_out = io.StringIO()
        with patch("sys.stdout", stop_out):
            hooks_cli.hook_stop(
                {
                    "session_id": "sess-stop",
                    "transcript_path": str(transcript),
                    "stop_hook_active": False,
                },
                "claude-code",
            )
        assert secret not in stop_out.getvalue()
        assert len(queued_payloads) == 1
        assert secret not in queued_payloads[0]["entry"]
        assert PRIVATE_MARKER in queued_payloads[0]["entry"]

        # 2) SessionEnd hook
        end_out = io.StringIO()
        with patch("sys.stdout", end_out):
            hooks_cli.hook_session_end(
                {"session_id": "sess-end", "transcript_path": str(transcript)},
                "claude-code",
            )
        assert secret not in end_out.getvalue()
        assert len(queued_payloads) == 2
        assert secret not in queued_payloads[1]["entry"]
        assert PRIVATE_MARKER in queued_payloads[1]["entry"]

        # 3) PreCompact hook triggers transcript ingest -> convo_miner redacts
        precompact_out = io.StringIO()
        with patch("sys.stdout", precompact_out):
            hooks_cli.hook_precompact(
                {"session_id": "sess-compact", "transcript_path": str(transcript)},
                "claude-code",
            )
        assert str(transcript) in ingested_paths


# ── MCP add_drawer / diary_write / KG paths ─────────────────────────────────


class TestMcpAndKgRedactPrivateSpans:
    def test_mcp_add_drawer_update_diary_and_kg_redact(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        palace_dir = tmp_path / "palace"
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        cfg = MempalaceConfig(config_dir=str(cfg_dir), palace_path=str(palace_dir))
        monkeypatch.setattr(mcp_server, "_config", cfg)
        mcp_server._invalidate_overview_caches()
        mcp_server._close_cached_kgs()

        wal_records: list[tuple[str, dict]] = []
        monkeypatch.setattr(mcp_server, "_wal_log", lambda op, data: wal_records.append((op, data)))

        # 1) tool_add_drawer
        drawer_secret = "MCP_ADD_DRAWER_SECRET_111"
        res = mcp_server.tool_add_drawer(
            wing="wing_app",
            room="notes",
            content=f"Release checklist with <private>{drawer_secret}</private> omitted.",
        )
        assert res["success"] is True
        fetched = mcp_server.tool_get_drawer(res["drawer_id"])
        assert drawer_secret not in fetched["content"]
        assert PRIVATE_MARKER in fetched["content"]

        # 2) tool_update_drawer
        update_secret = "MCP_UPDATE_DRAWER_SECRET_222"
        upd = mcp_server.tool_update_drawer(
            res["drawer_id"],
            content=f"Updated checklist with <PRIVATE>\n{update_secret}\n</PRIVATE> omitted.",
        )
        assert upd["success"] is True
        fetched2 = mcp_server.tool_get_drawer(res["drawer_id"])
        assert update_secret not in fetched2["content"]
        assert PRIVATE_MARKER in fetched2["content"]

        # 3) tool_diary_write
        diary_secret = "MCP_DIARY_SECRET_333"
        dres = mcp_server.tool_diary_write(
            agent_name="claude",
            entry=f"Finished debugging with <private>{diary_secret}</private> redacted.",
            topic="debug",
            wing="wing_app",
        )
        assert dres["success"] is True
        dread = mcp_server.tool_diary_read(agent_name="claude", wing="wing_app")
        diary_blob = json.dumps(dread)
        assert diary_secret not in diary_blob
        assert PRIVATE_MARKER in diary_blob

        # 4) tool_kg_add
        kg_secret = "MCP_KG_SECRET_444"
        kres = mcp_server.tool_kg_add(
            subject="Alice",
            predicate="shared_note",
            object=f"context <private>{kg_secret}</private> summary",
        )
        assert kres["success"] is True
        assert kg_secret not in kres["fact"]
        assert PRIVATE_MARKER in kres["fact"]
        qres = mcp_server.tool_kg_query("Alice")
        assert kg_secret not in json.dumps(qres)
        assert PRIVATE_MARKER in json.dumps(qres)

        # 5) None of the secrets appeared in WAL logs either
        wal_blob = json.dumps(wal_records)
        for secret in (drawer_secret, update_secret, diary_secret, kg_secret):
            assert secret not in wal_blob

        mcp_server._close_cached_kgs()

    def test_mcp_add_drawer_respects_config_disable(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        palace_dir = tmp_path / "palace"
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "config.json").write_text(
            json.dumps({"redact_private_spans": False}), encoding="utf-8"
        )
        cfg = MempalaceConfig(config_dir=str(cfg_dir), palace_path=str(palace_dir))
        monkeypatch.setattr(mcp_server, "_config", cfg)
        mcp_server._invalidate_overview_caches()

        secret = "MCP_UNREDACTED_WHEN_DISABLED"
        res = mcp_server.tool_add_drawer(
            wing="wing_app",
            room="notes",
            content=f"Keep <private>{secret}</private> verbatim.",
        )
        assert res["success"] is True
        fetched = mcp_server.tool_get_drawer(res["drawer_id"])
        assert secret in fetched["content"]

    def test_knowledge_graph_direct_api_redacts(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MEMPALACE_REDACT_PRIVATE_SPANS", raising=False)
        kg = KnowledgeGraph(db_path=str(tmp_path / "kg.sqlite3"))
        secret = "DIRECT_KG_SECRET_555"
        try:
            kg.add_entity(
                f"Project <private>{secret}</private>",
                entity_type="project",
                properties={"note": f"token <private>{secret}</private>"},
            )
            kg.add_triple(
                "Bob",
                "uses",
                f"service <private>{secret}</private>",
                source_closet=f"closet <private>{secret}</private>",
            )
            facts = kg.query_entity("Bob")
            assert facts
            assert secret not in json.dumps(facts)
            assert PRIVATE_MARKER in json.dumps(facts)
            # Check raw SQLite rows too so nothing leaked into entities/triples tables.
            rows = kg._conn().execute("SELECT name, properties FROM entities").fetchall()
            blob = json.dumps([dict(r) for r in rows])
            assert secret not in blob
        finally:
            kg.close()
