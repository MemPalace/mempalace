"""TDD: tandem sweeper that catches what the primary miner missed.

The primary miner (miner.py / convo_miner.py) runs at file granularity
and can drop data (size caps, silent OSError, dedup false-positives).
The sweeper is a second miner that works at MESSAGE granularity,
using timestamp as the coordination cursor.

For each session in the transcript directory:
  1. Look up max(timestamp) across all drawers with matching session_id
  2. Stream the jsonl, yielding only user/assistant messages after the cursor
  3. Write one small drawer per message with:
       session_id, uuid, timestamp, role, content
  4. Idempotent: re-running sweeps should find nothing new on a complete palace.

This test file is TDD — written BEFORE mempalace/sweeper.py exists.
"""

import json

import pytest


@pytest.fixture
def mock_claude_jsonl(tmp_path):
    """Real Claude Code jsonl shape: user/assistant records among progress noise."""
    path = tmp_path / "session_abc.jsonl"
    lines = [
        # Noise: progress event, no message
        {
            "type": "progress",
            "timestamp": "2026-04-18T10:00:00Z",
            "sessionId": "abc",
            "uuid": "p-1",
        },
        # User message
        {
            "type": "user",
            "timestamp": "2026-04-18T10:00:05Z",
            "sessionId": "abc",
            "uuid": "u-1",
            "message": {"role": "user", "content": "What's the capital of France?"},
        },
        # Assistant reply
        {
            "type": "assistant",
            "timestamp": "2026-04-18T10:00:06Z",
            "sessionId": "abc",
            "uuid": "a-1",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Paris."}]},
        },
        # Noise record, a file history snapshot.
        {"type": "file-history-snapshot", "messageId": "abc-snap"},
        # Second user/assistant exchange
        {
            "type": "user",
            "timestamp": "2026-04-18T10:01:00Z",
            "sessionId": "abc",
            "uuid": "u-2",
            "message": {"role": "user", "content": "And of Germany?"},
        },
        {
            "type": "assistant",
            "timestamp": "2026-04-18T10:01:01Z",
            "sessionId": "abc",
            "uuid": "a-2",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Berlin."}]},
        },
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return path


class TestSweeperParsing:
    def test_parse_yields_only_user_and_assistant(self, mock_claude_jsonl):
        from mempalace.sweeper import parse_claude_jsonl

        records = list(parse_claude_jsonl(str(mock_claude_jsonl)))
        roles = [r["role"] for r in records]
        assert roles == ["user", "assistant", "user", "assistant"], (
            f"Expected 4 user/assistant in order, got {roles}. "
            "Noise records (progress, file-history-snapshot) must be "
            "filtered out."
        )

    def test_parse_extracts_session_id_and_timestamp(self, mock_claude_jsonl):
        from mempalace.sweeper import parse_claude_jsonl

        records = list(parse_claude_jsonl(str(mock_claude_jsonl)))
        first = records[0]
        assert first["session_id"] == "abc"
        assert first["timestamp"] == "2026-04-18T10:00:05Z"
        assert first["uuid"] == "u-1"

    def test_parse_normalizes_assistant_content_list_to_text(self, mock_claude_jsonl):
        from mempalace.sweeper import parse_claude_jsonl

        records = list(parse_claude_jsonl(str(mock_claude_jsonl)))
        assistant_rec = records[1]
        assert assistant_rec["role"] == "assistant"
        assert "Paris" in assistant_rec["content"], (
            f"Assistant content blocks must be flattened to text; got: {assistant_rec['content']!r}"
        )

    def test_parse_preserves_tool_blocks_verbatim(self, tmp_path):
        """Per the design principle "verbatim always", tool_use and
        tool_result blocks must NOT be truncated. A long tool input
        (e.g. a large diff handed to a code-edit tool) must round-trip
        in full, otherwise we silently lose user-adjacent data.
        """
        import json as _json

        from mempalace.sweeper import parse_claude_jsonl

        big_input = {"diff": "x" * 5000}  # well past the old 500-char cap
        path = tmp_path / "session_tools.jsonl"
        path.write_text(
            _json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-04-18T10:00:00Z",
                    "sessionId": "tools-1",
                    "uuid": "a-tool",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": big_input},
                        ],
                    },
                }
            )
            + "\n"
        )

        records = list(parse_claude_jsonl(str(path)))
        assert len(records) == 1
        content = records[0]["content"]
        # The full 5000-char value must be present — no truncation marker,
        # no [:500] slice. Look for the raw string in the serialized form.
        assert big_input["diff"] in content, (
            "tool_use input was truncated. The verbatim guarantee requires "
            f"the full payload to round-trip. Got len={len(content)}."
        )


class TestSweeperTandem:
    """The sweeper coordinates with other miners via max(timestamp)."""

    def test_sweep_empty_palace_ingests_all_messages(self, mock_claude_jsonl, tmp_path):
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        result = sweep(str(mock_claude_jsonl), palace_path)
        assert result["drawers_added"] == 4, (
            f"Empty palace: all 4 user/assistant messages should ingest. "
            f"Got drawers_added={result['drawers_added']}."
        )

    def test_sweep_is_idempotent(self, mock_claude_jsonl, tmp_path):
        """Running the sweep twice must not duplicate drawers."""
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        first = sweep(str(mock_claude_jsonl), palace_path)
        second = sweep(str(mock_claude_jsonl), palace_path)
        assert first["drawers_added"] == 4
        assert second["drawers_added"] == 0, (
            f"Second sweep must be a no-op on unchanged data. "
            f"Got drawers_added={second['drawers_added']} — "
            "cursor logic is broken."
        )

    def test_sweep_resumes_from_cursor(self, tmp_path):
        """If half the messages are already in the palace, sweep picks up
        only the later half."""
        from mempalace.sweeper import sweep

        jsonl_path = tmp_path / "session.jsonl"
        lines = [
            {
                "type": "user",
                "timestamp": "2026-04-18T09:00:00Z",
                "sessionId": "s1",
                "uuid": "u1",
                "message": {"role": "user", "content": "first"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-04-18T09:00:01Z",
                "sessionId": "s1",
                "uuid": "a1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "one"}]},
            },
        ]
        jsonl_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")

        palace_path = str(tmp_path / "palace")
        first = sweep(str(jsonl_path), palace_path)
        assert first["drawers_added"] == 2

        # Append two more exchanges simulating live session growth.
        more_lines = [
            {
                "type": "user",
                "timestamp": "2026-04-18T09:05:00Z",
                "sessionId": "s1",
                "uuid": "u2",
                "message": {"role": "user", "content": "second"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-04-18T09:05:01Z",
                "sessionId": "s1",
                "uuid": "a2",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "two"}]},
            },
        ]
        with open(jsonl_path, "a") as f:
            for x in more_lines:
                f.write(json.dumps(x) + "\n")

        second = sweep(str(jsonl_path), palace_path)
        assert second["drawers_added"] == 2, (
            f"Second sweep should pick up only the 2 new exchanges, "
            f"got {second['drawers_added']}. Cursor (max-timestamp) "
            "coordination is broken."
        )

    def test_sweep_recovers_untaken_message_at_cursor_timestamp(self, tmp_path):
        """Regression for Copilot PR #998 review: with a `<= cursor` skip,
        any message sharing the max timestamp but not yet ingested (e.g.
        crash mid-batch) would be lost forever. The skip must be `<` and
        tie-break via deterministic drawer ID.

        Scenario: three messages share timestamp T. First sweep ingests
        two of them and the process dies before the third. Second sweep
        must pick up the third — not skip it because cursor == T.
        """
        from mempalace.palace import get_collection
        from mempalace.sweeper import (
            _drawer_id_for_message,
            parse_claude_jsonl,
            sweep,
        )

        shared_ts = "2026-04-18T11:00:00Z"
        lines = [
            {
                "type": "user",
                "timestamp": shared_ts,
                "sessionId": "s-tie",
                "uuid": f"u-{i}",
                "message": {"role": "user", "content": f"msg {i}"},
            }
            for i in range(3)
        ]
        jsonl_path = tmp_path / "tied.jsonl"
        jsonl_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")

        palace_path = str(tmp_path / "palace")
        # Simulate a partial ingest: write 2 of 3 directly via the backend
        # with the same drawer IDs the sweeper would use.
        col = get_collection(palace_path, create=True)
        recs = list(parse_claude_jsonl(str(jsonl_path)))
        partial_ids = [_drawer_id_for_message(r["session_id"], r["uuid"]) for r in recs[:2]]
        col.upsert(
            ids=partial_ids,
            documents=[f"USER: {r['content']}" for r in recs[:2]],
            metadatas=[
                {
                    "session_id": r["session_id"],
                    "timestamp": r["timestamp"],
                    "message_uuid": r["uuid"],
                    "role": r["role"],
                    "ingest_mode": "sweep",
                }
                for r in recs[:2]
            ],
        )

        # Now run the sweeper. It must pick up the 3rd message, not skip
        # it because cursor == its timestamp.
        result = sweep(str(jsonl_path), palace_path)
        assert result["drawers_added"] == 1, (
            f"Sweeper lost the untaken message at cursor timestamp. "
            f"Expected drawers_added=1 (the 3rd record), got "
            f"{result['drawers_added']}. Cursor skip is still `<=` "
            "instead of `<`, or tie-break via drawer-id is broken."
        )
        assert result["drawers_already_present"] == 2, (
            f"Expected 2 drawers already present (the partial ingest), "
            f"got {result['drawers_already_present']}."
        )


class TestSweeperDrawerMetadata:
    """Each drawer must carry the metadata the tandem-miner coordination
    depends on: session_id, timestamp, uuid, role."""

    def test_drawer_has_session_id_and_timestamp_metadata(self, mock_claude_jsonl, tmp_path):
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path)

        col = get_collection(palace_path, create=False)
        data = col.get(include=["metadatas"])
        metas = data["metadatas"]
        assert metas, "No drawers written"

        for m in metas:
            assert m.get("session_id") == "abc", f"Drawer missing session_id metadata: {m}"
            assert m.get("timestamp"), f"Drawer missing timestamp metadata: {m}"
            assert m.get("message_uuid"), f"Drawer missing message_uuid metadata: {m}"
            assert m.get("role") in (
                "user",
                "assistant",
            ), f"Drawer missing or wrong role metadata: {m}"


class TestSweeperDuplicateMessageIds:
    def test_sweep_collapses_repeated_uuid_last_record_wins(
        self,
        tmp_path,
    ):
        from mempalace.palace import get_collection
        from mempalace.sweeper import _drawer_id_for_message, sweep

        session_id = "00000000-0000-0000-0000-00000000aaaa"
        repeated_uuid = "11111111-1111-1111-1111-111111111111"
        assistant_uuid = "22222222-2222-2222-2222-222222222222"

        records = [
            {
                "type": "user",
                "uuid": repeated_uuid,
                "sessionId": session_id,
                "timestamp": "2020-01-01T00:00:01.000Z",
                "message": {
                    "role": "user",
                    "content": "first copy",
                },
            },
            {
                "type": "user",
                "uuid": repeated_uuid,
                "sessionId": session_id,
                "timestamp": "2020-01-01T00:00:02.000Z",
                "message": {
                    "role": "user",
                    "content": "second copy, same uuid",
                },
            },
            {
                "type": "assistant",
                "uuid": assistant_uuid,
                "sessionId": session_id,
                "timestamp": "2020-01-01T00:00:03.000Z",
                "message": {
                    "role": "assistant",
                    "content": "ok",
                },
            },
        ]

        jsonl_path = tmp_path / "session.jsonl"
        jsonl_path.write_text(
            "".join(json.dumps(record) + "\n" for record in records),
            encoding="utf-8",
        )
        palace_path = str(tmp_path / "palace")

        result = sweep(
            str(jsonl_path),
            palace_path,
        )

        assert result["drawers_added"] == 2
        assert result["drawers_already_present"] == 0
        assert result["drawers_upserted"] == 2
        assert result["drawers_skipped"] == 0

        collection = get_collection(
            palace_path,
            create=False,
        )
        repeated_id = _drawer_id_for_message(
            session_id,
            repeated_uuid,
        )
        assistant_id = _drawer_id_for_message(
            session_id,
            assistant_uuid,
        )

        rows = collection.get(
            ids=[repeated_id, assistant_id],
            include=["documents", "metadatas"],
        )

        by_id = {
            drawer_id: (document, metadata)
            for drawer_id, document, metadata in zip(
                rows["ids"],
                rows["documents"],
                rows["metadatas"],
            )
        }

        assert set(by_id) == {
            repeated_id,
            assistant_id,
        }

        repeated_document, repeated_metadata = by_id[repeated_id]

        assert repeated_document == "USER: second copy, same uuid"
        assert repeated_metadata["timestamp"] == "2020-01-01T00:00:02.000Z"
        assert by_id[assistant_id][0] == "ASSISTANT: ok"


class TestSweptDrawersCarryTheirDirectory:
    """A swept drawer and a mined one describe the same source file, so sync
    has to be able to decide them the same way (#2320). A palace where only
    some paths record it is a palace where the user cannot know which of
    their drawers is protected."""

    def test_sweep_records_the_directory_it_read_from(self, mock_claude_jsonl, tmp_path):
        import chromadb

        from mempalace import source_identity as si
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path)

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        metas = col.get(include=["metadatas"])["metadatas"]
        expected = si.directory_identity(mock_claude_jsonl.parent)

        assert metas, "the sweep filed nothing"
        assert expected is not None
        assert all(m.get("source_dir_ino") == expected for m in metas), metas

    def test_the_identity_describes_the_directory_the_drawer_names(
        self, mock_claude_jsonl, tmp_path
    ):
        """``source_label`` renames the source, and the identity has to follow
        it rather than the file the sweep happened to read.

        ``sync`` looks for corroborating neighbours in the directory named by
        ``source_file``, so an identity taken from a different directory would
        be compared against neighbours it never described.
        """
        import shutil

        import chromadb

        from mempalace import source_identity as si
        from mempalace.sweeper import sweep

        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        label = elsewhere / mock_claude_jsonl.name
        shutil.copy(mock_claude_jsonl, label)

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, source_label=str(label))

        client = chromadb.PersistentClient(path=palace_path)
        col = client.get_collection("mempalace_drawers")
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "the sweep filed nothing"

        labelled = si.directory_identity(elsewhere)
        read_from = si.directory_identity(mock_claude_jsonl.parent)
        assert labelled is not None and labelled != read_from, (
            "the two directories have to differ for this test to prove anything"
        )
        for m in metas:
            assert m.get("source_file") == str(label)
            assert m.get("source_dir_ino") == labelled

    def test_a_directory_that_answers_nothing_leaves_the_key_out(
        self, mock_claude_jsonl, tmp_path, monkeypatch
    ):
        """A directory that cannot be stat'ed is not an identity, and a drawer
        that carries none is decided by corroboration alone, exactly as every
        drawer filed before this existed. Storing the failure under the key
        would be a third state for ``sync`` to read."""
        import chromadb

        from mempalace import sweeper as sweeper_mod

        monkeypatch.setattr(sweeper_mod, "source_directory_identity", lambda _path: None)
        palace_path = str(tmp_path / "palace")
        sweeper_mod.sweep(str(mock_claude_jsonl), palace_path)

        client = chromadb.PersistentClient(path=palace_path)
        metas = client.get_collection("mempalace_drawers").get(include=["metadatas"])["metadatas"]

        assert metas, "the sweep filed nothing"
        assert all("source_dir_ino" not in m for m in metas), metas

    def test_sweep_writes_nothing_into_the_transcript_directory(self, mock_claude_jsonl, tmp_path):
        """``~/.claude/projects`` belongs to another product, and the README
        promises mining never writes to the source."""
        import shutil

        from mempalace.sweeper import sweep

        # The transcript gets a directory of its own so the palace, which this
        # test does write, cannot be mistaken for something the sweep left.
        transcripts = tmp_path / "transcripts"
        transcripts.mkdir()
        transcript = transcripts / mock_claude_jsonl.name
        shutil.copy(mock_claude_jsonl, transcript)
        before = sorted(p.name for p in transcripts.iterdir())

        sweep(str(transcript), str(tmp_path / "palace"))

        assert sorted(p.name for p in transcripts.iterdir()) == before


class TestSweeperTaxonomy:
    """`sweep` can classify drawers under a wing/room so
    message-level catch-up drawers are searchable next to `mine` drawers
    instead of being stranded as ``?/?`` in status and search."""

    def test_sweep_stamps_wing_and_room_when_provided(self, mock_claude_jsonl, tmp_path):
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing="my_project", room="transcript")

        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert m.get("wing") == "my_project", f"swept drawer missing wing: {m}"
            assert m.get("room") == "transcript", f"swept drawer missing room: {m}"

    def test_sweep_defaults_room_to_general_when_only_wing(self, mock_claude_jsonl, tmp_path):
        """`sweep --wing X` with no --room mirrors `mine --wing X` → room 'general'."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing="my_project")

        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert m.get("wing") == "my_project"
            assert m.get("room") == "general", (
                f"room should default to 'general' (matching `mine --wing`), got {m.get('room')!r}"
            )

    def test_sweep_without_wing_stays_unclassified(self, mock_claude_jsonl, tmp_path):
        """Backward compatibility: no --wing → no wing/room keys at all, so
        existing sweep callers keep the historical ``?/?`` behavior and no
        blank taxonomy is written."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path)

        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert "wing" not in m, f"unexpected wing on an unclassified sweep: {m}"
            assert "room" not in m, f"unexpected room on an unclassified sweep: {m}"

    def test_sweep_blank_wing_is_ignored(self, mock_claude_jsonl, tmp_path):
        """A whitespace-only --wing/--room must not create a blank taxonomy."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing="   ", room="   ")

        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert "wing" not in m, f"blank wing leaked into metadata: {m}"
            assert "room" not in m, f"blank room leaked into metadata: {m}"

    def test_sweep_files_under_the_wing_slug_convo_mining_uses(self, mock_claude_jsonl, tmp_path):
        """``mine --mode convos --wing My-Project`` files under ``my_project``;
        a sweep given the same name must not open a second wing beside it."""
        from mempalace.convo_miner import _resolve_wing
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing=" My-Project ")

        col = get_collection(palace_path, create=False)
        wings = {m.get("wing") for m in col.get(include=["metadatas"])["metadatas"]}
        assert wings == {"my_project"} == {_resolve_wing(tmp_path, "My-Project")}

    @pytest.mark.parametrize("target_kind", ["file", "directory"])
    def test_sweep_rejects_an_invalid_wing_before_writing(
        self, mock_claude_jsonl, tmp_path, target_kind
    ):
        from mempalace.sweeper import sweep, sweep_directory

        palace = tmp_path / "palace"
        with pytest.raises(ValueError, match="wing"):
            if target_kind == "file":
                sweep(str(mock_claude_jsonl), str(palace), wing="../x")
            else:
                sweep_directory(str(mock_claude_jsonl.parent), str(palace), wing="../x")
        assert not palace.exists()

    def test_sweep_directory_threads_wing_and_room(self, mock_claude_jsonl, tmp_path):
        """`sweep <dir> --wing X --room Y` stamps every swept file's drawers."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep_directory

        palace_path = str(tmp_path / "palace")
        sweep_directory(str(mock_claude_jsonl.parent), palace_path, wing="proj", room="chat")

        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert m.get("wing") == "proj", f"sweep_directory dropped wing: {m}"
            assert m.get("room") == "chat", f"sweep_directory dropped room: {m}"

    def test_sweep_with_taxonomy_is_still_idempotent(self, mock_claude_jsonl, tmp_path):
        """Adding taxonomy must not disturb the cursor / idempotency contract."""
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        first = sweep(str(mock_claude_jsonl), palace_path, wing="proj")
        second = sweep(str(mock_claude_jsonl), palace_path, wing="proj")
        assert first["drawers_added"] == 4
        assert second["drawers_added"] == 0, (
            f"Second sweep must be a no-op; got {second['drawers_added']} — "
            "taxonomy changed the drawer id or cursor logic."
        )

    @pytest.fixture(params=["chroma", "sqlite_exact"])
    def backend(self, request, monkeypatch):
        """Chroma merges the metadata an upsert brings into the stored row;
        sqlite_exact replaces the row's metadata with it."""
        monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", request.param)
        if request.param == "sqlite_exact":
            import mempalace.backends.embedding_wrapper as embedding_wrapper

            monkeypatch.setattr(
                embedding_wrapper,
                "_embed_texts",
                lambda texts, **_kwargs: [[1.0, 0.0] for _ in texts],
            )
        return request.param

    def test_resweep_keeps_the_wing_and_room_a_drawer_was_moved_to(
        self, mock_claude_jsonl, tmp_path, backend
    ):
        """A session's last message sits at its cursor, so every re-sweep writes
        that drawer again. A move made after the sweep (``rooms apply``,
        ``wings split``) must survive it, as it does for the messages below the
        cursor, which a re-sweep skips."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing="proj")
        col = get_collection(palace_path, create=False)
        ids = col.get(include=[])["ids"]
        col.update(ids=ids, metadatas=[{"wing": "api", "room": "pricing"} for _ in ids])

        again = sweep(str(mock_claude_jsonl), palace_path, wing="proj")

        # The drawer at the cursor went through the write again.
        assert (again["drawers_added"], again["drawers_already_present"]) == (0, 1)
        metas = get_collection(palace_path, create=False).get(include=["metadatas"])["metadatas"]
        assert [(m.get("wing"), m.get("room")) for m in metas] == [("api", "pricing")] * 4

    def test_resweep_under_another_wing_classifies_only_what_it_adds(
        self, mock_claude_jsonl, tmp_path, backend
    ):
        """``--wing`` classifies the messages a sweep adds; the ones the palace
        already holds keep their wing and room, the one at the cursor too."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing="first", room="chat")
        later = {
            "type": "user",
            "timestamp": "2026-04-18T10:02:00Z",
            "sessionId": "abc",
            "uuid": "u-3",
            "message": {"role": "user", "content": "And of Italy?"},
        }
        with mock_claude_jsonl.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(later) + "\n")

        again = sweep(str(mock_claude_jsonl), palace_path, wing="second")

        assert (again["drawers_added"], again["drawers_already_present"]) == (1, 1)
        got = get_collection(palace_path, create=False).get(include=["metadatas"])
        placed = {m["message_uuid"]: (m.get("wing"), m.get("room")) for m in got["metadatas"]}
        assert placed == {
            "u-1": ("first", "chat"),
            "a-1": ("first", "chat"),
            "u-2": ("first", "chat"),
            "a-2": ("first", "chat"),
            "u-3": ("second", "general"),
        }

    def test_resweep_with_wing_leaves_an_unclassified_drawer_unclassified(
        self, mock_claude_jsonl, tmp_path, backend
    ):
        """A wing given on a later run does not reach the messages an earlier,
        unclassified run already filed, the one at the cursor included: a
        re-sweep never changes where a stored drawer sits."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path)

        again = sweep(str(mock_claude_jsonl), palace_path, wing="proj", room="chat")

        assert (again["drawers_added"], again["drawers_already_present"]) == (0, 1)
        metas = get_collection(palace_path, create=False).get(include=["metadatas"])["metadatas"]
        assert len(metas) == 4
        for m in metas:
            assert "wing" not in m and "room" not in m, f"a stored drawer was reclassified: {m}"

    def test_resweep_pairs_each_stored_placement_with_its_own_drawer(self, tmp_path, backend):
        """A message the palace lacks can come before stored ones in a batch (a
        partial ingest at the cursor timestamp). Each stored drawer keeps its
        own wing and room, and the new one gets this run's."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        lines = [
            {
                "type": "user",
                "timestamp": "2026-04-18T11:00:00Z",
                "sessionId": "s-tie",
                "uuid": f"u-{i}",
                "message": {"role": "user", "content": f"msg {i}"},
            }
            for i in range(3)
        ]
        jsonl_path = tmp_path / "tied.jsonl"
        jsonl_path.write_text("\n".join(json.dumps(x) for x in lines[1:]) + "\n")
        palace_path = str(tmp_path / "palace")
        sweep(str(jsonl_path), palace_path, wing="first")
        col = get_collection(palace_path, create=False)
        got = col.get(include=["metadatas"])
        col.update(
            ids=got["ids"], metadatas=[{"room": m["message_uuid"]} for m in got["metadatas"]]
        )
        jsonl_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")

        again = sweep(str(jsonl_path), palace_path, wing="second")

        assert (again["drawers_added"], again["drawers_already_present"]) == (1, 2)
        got = get_collection(palace_path, create=False).get(include=["metadatas"])
        placed = {m["message_uuid"]: (m.get("wing"), m.get("room")) for m in got["metadatas"]}
        assert placed == {
            "u-0": ("second", "general"),
            "u-1": ("first", "u-1"),
            "u-2": ("first", "u-2"),
        }

    def test_failed_preflight_still_sweeps_and_says_what_it_risks(
        self, mock_claude_jsonl, tmp_path, monkeypatch, caplog
    ):
        """When the existence check fails the sweep still writes every message,
        counts each as added, and warns that a stored drawer may lose its place."""
        import logging

        import mempalace.sweeper as sweeper

        real_get_collection = sweeper.get_collection

        class FailingIdsGet:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def get(self, **kwargs):
                if kwargs.get("ids") is not None:
                    raise RuntimeError("injected")
                return self._inner.get(**kwargs)

        monkeypatch.setattr(
            sweeper,
            "get_collection",
            lambda *a, **k: FailingIdsGet(real_get_collection(*a, **k)),
        )
        palace_path = str(tmp_path / "palace")
        with caplog.at_level(logging.WARNING, logger="mempalace.sweeper"):
            result = sweeper.sweep(str(mock_claude_jsonl), palace_path, wing="proj")

        assert (result["drawers_added"], result["drawers_already_present"]) == (4, 0)
        assert "may lose the wing and room it has" in caplog.text

    def test_resweep_without_wing_keeps_the_wing_a_drawer_has(
        self, mock_claude_jsonl, tmp_path, backend
    ):
        """A sweep with no ``--wing`` stamps no taxonomy, and it must not strip
        the one a drawer already carries either. On sqlite_exact the rewrite of
        the drawer at the cursor replaces its metadata, so the sweeper carries
        the wing and room over itself."""
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing="proj", room="chat")

        again = sweep(str(mock_claude_jsonl), palace_path)

        assert (again["drawers_added"], again["drawers_already_present"]) == (0, 1)
        metas = get_collection(palace_path, create=False).get(include=["metadatas"])["metadatas"]
        assert [(m.get("wing"), m.get("room")) for m in metas] == [("proj", "chat")] * 4

    def test_sweep_with_wing_still_records_the_directory(self, mock_claude_jsonl, tmp_path):
        """Taxonomy and the directory identity land on the same drawer,
        so ``sync`` still decides a classified swept drawer by the same reading
        as a mined one. Each key is covered on its own, above and in
        ``TestSweptDrawersCarryTheirDirectory``; this pins the pair."""
        from mempalace import source_identity as si
        from mempalace.palace import get_collection
        from mempalace.sweeper import sweep

        palace_path = str(tmp_path / "palace")
        sweep(str(mock_claude_jsonl), palace_path, wing="proj", room="chat")

        expected = si.directory_identity(mock_claude_jsonl.parent)
        assert expected is not None, "the filesystem reports no inode to record"
        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert (m.get("wing"), m.get("room"), m.get("source_dir_ino")) == (
                "proj",
                "chat",
                expected,
            ), f"a classified drawer lost part of its metadata: {m}"

    def test_sweep_with_wing_is_read_by_a_wing_scoped_sync(self, mock_claude_jsonl, tmp_path):
        """Classifying a swept drawer puts it where ``sync --wing`` looks, as
        ``mine --wing`` does for a mined one, so it can be pruned with the
        rest of the wing. An unclassified one stays outside that scope."""
        from mempalace.sweeper import sweep
        from mempalace.sync import sync_palace

        classified = str(tmp_path / "palace_classified")
        sweep(str(mock_claude_jsonl), classified, wing="proj", room="chat")
        unclassified = str(tmp_path / "palace_unclassified")
        sweep(str(mock_claude_jsonl), unclassified)

        classified_report = sync_palace(classified, wing="proj", dry_run=True)
        assert classified_report["scanned"] == 4, (
            f"a classified swept drawer is outside sync --wing scope: {classified_report}"
        )
        unclassified_report = sync_palace(unclassified, wing="proj", dry_run=True)
        assert unclassified_report["scanned"] == 0, (
            f"an unclassified swept drawer leaked into sync --wing scope: {unclassified_report}"
        )


class TestSweeperCLI:
    """The `sweep` subcommand exposes --wing/--room and threads them through."""

    def test_cli_sweep_accepts_and_threads_wing_room(
        self, mock_claude_jsonl, tmp_path, monkeypatch, capsys
    ):
        import mempalace.sweeper as sweeper
        from mempalace import cli

        captured = {}

        def fake_sweep(jsonl_path, palace_path, source_label=None, wing=None, room=None):
            captured["wing"] = wing
            captured["room"] = room
            return {
                "drawers_added": 0,
                "drawers_already_present": 0,
                "drawers_upserted": 0,
                "drawers_skipped": 0,
                "cursor_by_session": {},
            }

        # cmd_sweep does `from .sweeper import sweep` at call time, so patching
        # the module attribute is enough to intercept the threaded kwargs.
        monkeypatch.setattr(sweeper, "sweep", fake_sweep)
        palace_path = str(tmp_path / "palace")
        monkeypatch.setattr(
            "sys.argv",
            [
                "mempalace",
                "--palace",
                palace_path,
                "sweep",
                str(mock_claude_jsonl),
                "--wing",
                "cli_wing",
                "--room",
                "cli_room",
                "--direct",
            ],
        )
        cli.main()
        assert captured == {"wing": "cli_wing", "room": "cli_room"}
        assert "--room is ignored without --wing" not in capsys.readouterr().err

    @pytest.mark.parametrize("route", ["--direct", "--daemon"])
    def test_cli_sweep_invalid_wing_stops_before_either_route(
        self, mock_claude_jsonl, tmp_path, monkeypatch, capsys, route
    ):
        from mempalace import cli

        jobs = []
        monkeypatch.setattr(cli, "_submit_daemon_cli_job", lambda *a, **k: jobs.append(a))
        palace = tmp_path / "palace"
        argv = ["mempalace", "--palace", str(palace), "sweep", str(mock_claude_jsonl)]
        monkeypatch.setattr("sys.argv", [*argv, "--wing", "../x", route])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        assert "wing contains invalid path characters" in capsys.readouterr().err
        assert jobs == []
        assert not palace.exists()

    def test_cli_sweep_room_without_wing_warns_and_skips_taxonomy(
        self, mock_claude_jsonl, tmp_path, monkeypatch, capsys
    ):
        """`--room` without `--wing` is a no-op: it warns and writes no taxonomy
        (a room needs a wing to nest in) rather than dropping it silently."""
        from mempalace import cli
        from mempalace.palace import get_collection

        palace_path = str(tmp_path / "palace")
        monkeypatch.setattr(
            "sys.argv",
            [
                "mempalace",
                "--palace",
                palace_path,
                "sweep",
                str(mock_claude_jsonl),
                "--room",
                "orphan",
                "--direct",
            ],
        )
        cli.main()
        assert capsys.readouterr().err.count("--room is ignored without --wing") == 1

        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert "wing" not in m, f"unexpected wing without --wing: {m}"
            assert "room" not in m, f"orphan --room leaked into metadata: {m}"


class TestSweeperDaemonRoute:
    """A sweep routed through the daemon (`--daemon`, or a prefer/require CLI
    write-routing policy) classifies drawers the same way the direct route
    does: the CLI puts --wing/--room in the job payload and the worker hands
    them to the sweeper."""

    @staticmethod
    def _submitted_jobs(monkeypatch, argv):
        from mempalace import cli

        jobs = []
        monkeypatch.setattr(
            cli,
            "_submit_daemon_cli_job",
            lambda kind, payload, args, **kwargs: jobs.append((kind, payload)),
        )
        monkeypatch.setattr("sys.argv", ["mempalace", *argv])
        cli.main()
        return jobs

    def test_cli_daemon_route_carries_wing_and_room(
        self, mock_claude_jsonl, tmp_path, monkeypatch, capsys
    ):
        jobs = self._submitted_jobs(
            monkeypatch,
            [
                "--palace",
                str(tmp_path / "palace"),
                "sweep",
                str(mock_claude_jsonl),
                "--wing",
                "cli_wing",
                "--room",
                "cli_room",
                "--daemon",
            ],
        )
        assert jobs == [
            (
                "sweep",
                {"target": str(mock_claude_jsonl), "wing": "cli_wing", "room": "cli_room"},
            )
        ]
        assert "--room is ignored without --wing" not in capsys.readouterr().err

    @pytest.mark.parametrize("wing_args", [[], ["--wing", "   "]], ids=["no_wing", "blank_wing"])
    def test_cli_daemon_route_warns_on_room_without_wing(
        self, mock_claude_jsonl, tmp_path, monkeypatch, capsys, wing_args
    ):
        jobs = self._submitted_jobs(
            monkeypatch,
            [
                "--palace",
                str(tmp_path / "palace"),
                "sweep",
                str(mock_claude_jsonl),
                *wing_args,
                "--room",
                "orphan",
                "--daemon",
            ],
        )
        assert capsys.readouterr().err.count("--room is ignored without --wing") == 1
        assert len(jobs) == 1

    def test_cli_blank_room_without_wing_does_not_warn(
        self, mock_claude_jsonl, tmp_path, monkeypatch, capsys
    ):
        jobs = self._submitted_jobs(
            monkeypatch,
            [
                "--palace",
                str(tmp_path / "palace"),
                "sweep",
                str(mock_claude_jsonl),
                "--room",
                "   ",
                "--daemon",
            ],
        )
        assert "--room is ignored without --wing" not in capsys.readouterr().err
        assert len(jobs) == 1

    def test_cli_routing_error_prints_no_room_warning(
        self, mock_claude_jsonl, tmp_path, monkeypatch, capsys
    ):
        """A sweep that stops on a routing error has not reached --room yet."""
        with pytest.raises(SystemExit) as exc:
            self._submitted_jobs(
                monkeypatch,
                [
                    "--palace",
                    str(tmp_path / "palace"),
                    "sweep",
                    str(mock_claude_jsonl),
                    "--room",
                    "orphan",
                    "--direct",
                    "--background",
                ],
            )
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "invalid CLI write routing" in err
        assert "--room is ignored without --wing" not in err

    @pytest.mark.parametrize("target_kind", ["file", "directory"])
    def test_daemon_worker_stamps_wing_and_room(self, mock_claude_jsonl, tmp_path, target_kind):
        from mempalace import service
        from mempalace.palace import get_collection

        palace_path = str(tmp_path / "palace")
        target = mock_claude_jsonl if target_kind == "file" else mock_claude_jsonl.parent
        result = service.execute_job(
            "sweep",
            {"palace_path": palace_path, "target": str(target), "wing": "proj", "room": "chat"},
        )
        assert result["success"] is True, result

        col = get_collection(palace_path, create=False)
        metas = col.get(include=["metadatas"])["metadatas"]
        assert metas, "No drawers written"
        for m in metas:
            assert (m.get("wing"), m.get("room")) == ("proj", "chat"), m
