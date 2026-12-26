"""Unit tests for convo_miner pure functions (no chromadb needed)."""

import contextlib
import json
import re
import sys

import pytest
from hypothesis import assume, given, settings, strategies as st

from mempalace.convo_miner import (
    CHUNK_SIZE,
    _emit_bounded,
    _extract_authored_at,
    _file_chunks_locked,
    chunk_exchanges,
    detect_convo_room,
    scan_convos,
)
from mempalace.palace import _source_file_delete_ids, file_already_mined


def assert_verbatim_slices(content, chunks, chunk_size=CHUNK_SIZE):
    """The drawers are slices of ``content`` in order, and only blank lines are
    left out between them: every line that holds text is stored unchanged.
    The one exception is trailing whitespace that did not fit in a full drawer.
    """
    end = 0
    full = False
    for chunk in chunks:
        text = chunk["content"]
        start = content.find(text, end)
        assert start != -1, f"not a slice of the source: {text!r}"
        skipped = content[end:start]
        assert not skipped.strip()
        assert start == 0 or not skipped or skipped.endswith("\n"), f"lost indent: {text!r}"
        assert end == 0 or not skipped or skipped.startswith("\n") or full
        end = start + len(text)
        full = len(text) == chunk_size
    assert not content[end:].strip()


class TestChunkExchanges:
    def test_exchange_chunking(self):
        content = (
            "> What is memory?\n"
            "Memory is persistence of information over time.\n\n"
            "> Why does it matter?\n"
            "It enables continuity across sessions and conversations.\n\n"
            "> How do we build it?\n"
            "With structured storage and retrieval mechanisms.\n"
        )
        chunks = chunk_exchanges(content)
        assert len(chunks) >= 2
        assert all("content" in c and "chunk_index" in c for c in chunks)

    def test_paragraph_fallback(self):
        """Content without '>' lines falls back to paragraph chunking."""
        content = (
            "This is a long paragraph about memory systems. " * 10 + "\n\n"
            "This is another paragraph about storage. " * 10 + "\n\n"
            "And a third paragraph about retrieval. " * 10
        )
        chunks = chunk_exchanges(content)
        assert len(chunks) >= 2

    def test_paragraph_line_group_fallback(self):
        """Long content with no paragraph breaks chunks by line groups.

        Each emitted drawer must respect CHUNK_SIZE. Before #1534 the
        fallback chunker emitted one drawer per 25-line group without
        a size cap, so a 25-line group of long lines produced an
        oversized drawer that crashed embedding upsert.
        """
        lines = [f"Line {i}: some content that is meaningful" for i in range(60)]
        content = "\n".join(lines)
        chunks = chunk_exchanges(content)
        assert len(chunks) >= 1
        max_len = max(len(c["content"]) for c in chunks)
        assert max_len <= CHUNK_SIZE, f"oversized chunk: max_len={max_len}"

    def test_line_group_fallback_attaches_sub_min_trailing_group(self):
        """A trailing line-group at or below MIN_CHUNK_SIZE is kept by
        attaching it to the previous drawer, not emitted as a tiny drawer
        and not dropped."""
        lines = [f"Line {i}" for i in range(51)]
        content = "\n".join(lines)
        chunks = chunk_exchanges(content)

        assert len(chunks) == 2, f"expected groups 0-24 and 25-50; got {len(chunks)}"
        assert chunks[1]["content"].endswith("Line 49\nLine 50")

    def test_empty_content(self):
        chunks = chunk_exchanges("")
        assert chunks == []

    def test_short_content_kept(self):
        """Content below MIN_CHUNK_SIZE is still filed verbatim."""
        chunks = chunk_exchanges("> hi\nbye")
        assert [c["content"] for c in chunks] == ["> hi\nbye"]

    def test_response_after_horizontal_rule_kept(self):
        """A ``---`` rule inside an AI response is part of the response.
        It used to end the response and drop everything up to the next turn."""
        content = (
            "> how do we release?\n"
            "Phase one: freeze the branch.\n\n---\n\n"
            "Phase two: tag and publish the wheel.\n\n"
            "> and the rollback?\n"
            "Yank the release and repoint latest.\n\n"
            "> changelog?\n"
            "Curate it by theme.\n"
        )
        chunks = chunk_exchanges(content)
        assert chunks[0]["content"] == (
            "> how do we release?\n"
            "Phase one: freeze the branch.\n\n---\n\n"
            "Phase two: tag and publish the wheel."
        )

    def test_text_before_first_turn_kept(self):
        """Text before the first user turn is filed as its own unit."""
        content = (
            "Session notes written before the conversation started.\n\n"
            "> first question here?\nFirst answer with some detail.\n"
            "> second question here?\nSecond answer with some detail.\n"
            "> third question here?\nThird answer with some detail.\n"
        )
        chunks = chunk_exchanges(content)
        assert chunks[0]["content"] == "Session notes written before the conversation started."
        assert chunks[1]["content"].startswith("> first question here?")

    def test_tiny_exchange_attached_to_previous(self):
        """An exchange at or below MIN_CHUNK_SIZE joins the previous drawer."""
        content = (
            "> what should we name the module?\nCall it palace_graph, it maps rooms.\n"
            "> ok\n"
            "> and the tests?\nMirror the module name under tests/ as usual.\n"
        )
        chunks = chunk_exchanges(content)
        assert len(chunks) == 2
        assert chunks[0]["content"].endswith("it maps rooms.\n> ok")
        assert chunks[1]["content"].startswith("> and the tests?")

    def test_tiny_exchange_keeps_the_blank_line_before_it(self):
        """Joining a small unit to the previous drawer keeps the separator that
        stood between them in the source, not a single newline."""
        content = (
            "> what should we name the module?\nCall it palace_graph, it maps rooms.\n\n"
            "> ok\n"
            "> and the tests?\nMirror the module name under tests/ as usual.\n"
        )
        chunks = chunk_exchanges(content)
        assert chunks[0]["content"].endswith("it maps rooms.\n\n> ok")

    def test_every_word_survives(self):
        """No input word is lost across exchange, preamble, rule, and tiny units."""
        content = (
            "alpha preamble words\n\n"
            "> bravo question?\ncharlie answer\n\n---\n\ndelta after rule\n"
            "> ok\n"
            "> echo question?\n" + "foxtrot " * 150 + "\n"
        )
        stored = " ".join(c["content"] for c in chunk_exchanges(content)).split()
        for word in content.split():
            assert word in stored, word

    def test_oversized_exchange_split_at_whitespace(self):
        """Splitting an oversized exchange never cuts a word in two."""
        content = "> q?\n" + "wordy " * 300 + "\n> q2?\nanswer text here\n> q3?\nanswer text\n"
        chunks = chunk_exchanges(content)
        assert sum("wordy" in c["content"] for c in chunks) > 1
        input_words = set(content.split())
        for chunk in chunks:
            assert len(chunk["content"]) <= CHUNK_SIZE
            assert set(chunk["content"].split()) <= input_words

    def test_chunk_size_zero_raises_valueerror(self):
        """Reject chunk_size == 0 explicitly.

        Without this guard, `_chunk_by_exchange` enters an infinite loop:
        content[:0] is empty, content[0:] is the whole string, and the
        remainder never shrinks.
        """
        content = (
            "> What is memory?\nMemory is persistence.\n\n" * 4  # force the split branch
        )
        with pytest.raises(ValueError, match="chunk_size must be > 0"):
            chunk_exchanges(content, chunk_size=0)

    def test_chunk_size_negative_raises_valueerror(self):
        """Reject chunk_size < 0. Negative slicing would also loop forever
        (content[:-1] → all but last, remainder[-1:] → last char repeated)."""
        content = "> hi\nsome response text here that is long enough to chunk\n\n" * 4
        with pytest.raises(ValueError, match="chunk_size must be > 0"):
            chunk_exchanges(content, chunk_size=-10)

    def test_min_chunk_size_negative_raises_valueerror(self):
        """Reject min_chunk_size < 0. A negative threshold silently
        breaks the `if len(part.strip()) > min_chunk_size` gate — every
        chunk including empty ones gets appended."""
        with pytest.raises(ValueError, match="min_chunk_size must be >= 0"):
            chunk_exchanges("> hi\nbye", min_chunk_size=-1)

    def test_min_chunk_size_zero_allowed(self):
        """min_chunk_size == 0 is legal — means 'accept any non-empty chunk'."""
        content = "> What is memory?\nMemory is persistence of information.\n" * 3
        chunks = chunk_exchanges(content, min_chunk_size=0)
        assert isinstance(chunks, list)

    def test_long_ai_response_not_truncated(self):
        """AI responses longer than 8 lines must be stored in full (verbatim principle)."""
        lines = [f"Step {i}: important detail that must be stored" for i in range(1, 14)]
        content = "> How do I implement authentication?\n" + "\n".join(lines)
        chunks = chunk_exchanges(content)
        assert len(chunks) >= 1
        stored = chunks[0]["content"]
        # All 13 lines must be present — none silently dropped
        for i in range(1, 14):
            assert f"Step {i}:" in stored, f"Step {i} was truncated and not stored"

    def test_paragraph_loop_enforces_chunk_size(self):
        """A paragraph longer than CHUNK_SIZE must split into multiple
        bounded drawers. Regression for #1534: the paragraph loop in
        ``_chunk_by_paragraph`` used to append each paragraph as a
        single drawer regardless of size, producing one giant chunk
        that crashed embedding upsert with
        ``RuntimeError: Invalid buffer size: ... GiB``.
        """
        big_para = "x" * 5000
        tail = "small paragraph tail of meaningful length"
        content = big_para + "\n\n" + tail
        chunks = chunk_exchanges(content)
        max_len = max(len(c["content"]) for c in chunks)
        assert max_len <= CHUNK_SIZE, f"oversized chunk: max_len={max_len}"
        assert len(chunks) > 1, "5000-char content should produce multiple drawers"
        assert chunks[-1]["content"] == tail, (
            "trailing paragraph must be preserved as the last drawer"
        )

    def test_custom_chunk_size_propagates_to_paragraph_path(self):
        """User-supplied chunk_size must govern the paragraph chunker, not
        only the exchange chunker. Confirms config plumbing reaches both
        paths after the #1534 fix.
        """
        big_para = "y" * 3000
        content = big_para + "\n\ntail paragraph of meaningful length"
        chunks = chunk_exchanges(content, chunk_size=400)
        max_len = max(len(c["content"]) for c in chunks)
        assert max_len <= 400, f"oversized chunk under custom chunk_size=400: {max_len}"

    def test_paragraph_loop_no_content_loss(self):
        """Verbatim principle: every char of a single long paragraph lands
        in some drawer in order. The slicing helper must not drop or
        reorder content."""
        content = "a" * 5000
        chunks = chunk_exchanges(content)
        joined = "".join(c["content"] for c in chunks)
        assert joined == content

    def test_chunk_exactly_at_size_boundary(self):
        """Content length == CHUNK_SIZE produces exactly one drawer of CHUNK_SIZE."""
        content = "z" * CHUNK_SIZE
        chunks = chunk_exchanges(content)
        assert len(chunks) == 1
        assert len(chunks[0]["content"]) == CHUNK_SIZE

    def test_chunk_many_multiples_of_size(self):
        """Content length == 8 * CHUNK_SIZE produces exactly 8 drawers, each
        of length CHUNK_SIZE."""
        content = "w" * (8 * CHUNK_SIZE)
        chunks = chunk_exchanges(content)
        assert len(chunks) == 8
        assert all(len(c["content"]) == CHUNK_SIZE for c in chunks)

    def test_paragraph_loop_preserves_slice_order(self):
        """Slices must appear in source order. Guards against a future
        regression where the helper reverses, shuffles, or duplicates
        slices — the verbatim invariant in CLAUDE.md depends on order
        as well as content."""
        content = "a" * CHUNK_SIZE + "b" * CHUNK_SIZE + "c" * CHUNK_SIZE
        chunks = chunk_exchanges(content)
        assert len(chunks) == 3
        assert chunks[0]["content"] == "a" * CHUNK_SIZE
        assert chunks[1]["content"] == "b" * CHUNK_SIZE
        assert chunks[2]["content"] == "c" * CHUNK_SIZE

    def test_ai_response_preserves_blank_lines(self):
        """Blank lines inside an AI response must survive ingestion (verbatim principle).

        A response with paragraph breaks separates distinct ideas; collapsing the
        blank lines loses that boundary and fuses unrelated content.
        """
        # Three `>` turns route through _chunk_by_exchange (the exchange-pair path).
        content = (
            "> explain the architecture\n"
            "First paragraph introducing the system.\n"
            "\n"
            "Second paragraph about the data layer.\n"
            "\n"
            "Third paragraph about retrieval.\n"
            "\n"
            "> what about caching?\n"
            "Cache lives in memory and is invalidated on write.\n"
            "\n"
            "> and persistence?\n"
            "Persistence lives on disk via SQLite and Chroma.\n"
        )
        chunks = chunk_exchanges(content)
        assert len(chunks) >= 1
        stored = "\n".join(c["content"] for c in chunks)
        # Paragraph break between the three bodies must survive as `\n\n`.
        assert "First paragraph introducing the system.\n\nSecond paragraph" in stored
        assert "Second paragraph about the data layer.\n\nThird paragraph" in stored

    def test_ai_response_preserves_line_structure(self):
        """Line-oriented content (lists, code fences, tables) must keep newlines.

        Joining lines with a single space fuses structurally distinct tokens,
        breaks downstream search, and destroys code blocks.
        """
        content = (
            "> show me the steps\n"
            "1. First step\n"
            "2. Second step\n"
            "3. Third step\n"
            "```python\n"
            "def hello():\n"
            "    return 'world'\n"
            "```\n"
            "\n"
            "> what next?\n"
            "Run the test suite.\n"
            "\n"
            "> anything else?\n"
            "Ship the feature.\n"
        )
        chunks = chunk_exchanges(content)
        assert len(chunks) >= 1
        stored = "\n".join(c["content"] for c in chunks)
        # Each list item keeps its own line (not "1. First step 2. Second step").
        assert "1. First step\n2. Second step\n3. Third step" in stored
        # Code fence survives intact, with indentation preserved.
        assert "```python\ndef hello():\n    return 'world'\n```" in stored

    @pytest.mark.parametrize("prompts", [1, 2, 3])
    def test_code_keeps_its_indentation_at_any_session_length(self, prompts):
        """A session with one or two prompts takes the paragraph path, which
        used to strip the first line of every paragraph."""
        code = (
            "class Cache:\n"
            "    def get(self, key):\n"
            "        return self.data[key]\n"
            "\n"
            "    def put(self, key, value):\n"
            "        self.data[key] = value"
        )
        content = f"> write a cache class please\n{code}\n" + "\n> and then what?\nShip it.\n" * (
            prompts - 1
        )
        stored = "\n\n".join(c["content"] for c in chunk_exchanges(content))
        assert code in stored

    def test_line_group_keeps_the_indentation_of_its_first_line(self):
        lines = [f"    step_{i}()" for i in range(60)]
        chunks = chunk_exchanges("\n".join(lines))
        assert "\n".join(c["content"] for c in chunks) == "\n".join(lines)

    def test_tiny_paragraph_keeps_the_blank_lines_before_it(self):
        content = "A first paragraph of a useful length.\n\n\n\n    pass\n"
        assert [c["content"] for c in chunk_exchanges(content)] == [content.rstrip("\n")]

    def test_user_line_keeps_its_indentation(self):
        """An indented quote inside a response starts a unit of its own."""
        content = (
            "> how do I install it?\n1. Run this in the project folder:\n\n"
            "    > npm install --save-dev some-package\n\n2. Restart the server.\n"
            "> and then?\nNothing else is needed.\n"
        )
        assert_verbatim_slices(content, chunk_exchanges(content))

    @pytest.mark.parametrize("tail", [" " * 30, "\n\n" + " " * 2000, "\n\n \t\n\n"])
    def test_whitespace_alone_is_never_a_drawer_of_a_short_session(self, tail):
        content = "x" * (CHUNK_SIZE - 5) + tail
        chunks = chunk_exchanges(content)
        assert [c["content"].strip() for c in chunks] == ["x" * (CHUNK_SIZE - 5)]
        assert chunk_exchanges(" \n\n" + " " * 2000) == []

    @pytest.mark.parametrize("prompts", [1, 2, 3, 4])
    def test_long_blank_run_in_an_answer_leaves_no_blank_drawer(self, prompts):
        """Three or more prompts take the exchange path, which used to file the
        slices of a long run of spaces as drawers with no text in them."""
        answer = "Before the gap.\n" + " " * 3000 + "\nAfter the gap."
        content = "\n\n".join(f"> question number {n}\n{answer}" for n in range(prompts))
        chunks = chunk_exchanges(content)
        assert all(c["content"].strip() for c in chunks)
        assert [c["chunk_index"] for c in chunks] == list(range(len(chunks)))
        stored = "\n".join(c["content"] for c in chunks)
        assert [line.strip() for line in stored.splitlines() if line.strip()] == [
            line for line in content.splitlines() if line.strip()
        ]

    @settings(max_examples=300, deadline=None)
    @given(
        lines=st.lists(
            st.one_of(
                st.sampled_from(
                    ["", "", "  ", "\t", "> ask", "  > quoted  ", "---", "    x = 1  "]
                ),
                st.text(alphabet="ab \t>é", max_size=60),
            ),
            max_size=70,
        ),
        chunk_size=st.integers(min_value=20, max_value=400),
        min_chunk_size=st.integers(min_value=0, max_value=40),
    )
    def test_drawers_hold_every_line_unchanged_and_in_order(
        self, lines, chunk_size, min_chunk_size
    ):
        content = "\n".join(lines)
        # A run of whitespace longer than that can fill a drawer by itself.
        assume(all(len(run) < chunk_size // 2 for run in re.findall(r"\s+", content)))
        chunks = chunk_exchanges(content, chunk_size=chunk_size, min_chunk_size=min_chunk_size)
        assert_verbatim_slices(content, chunks, chunk_size)
        assert all(len(c["content"]) <= chunk_size for c in chunks)
        assert [c["chunk_index"] for c in chunks] == list(range(len(chunks)))


class TestEmitBounded:
    """Direct unit tests for the chunk-size-enforcement helper."""

    def test_emits_no_oversized_chunks(self):
        chunks = []
        _emit_bounded(chunks, "abc" * 20, chunk_size=10, min_chunk_size=0)
        assert all(len(c["content"]) <= 10 for c in chunks)

    def test_assigns_sequential_chunk_indices(self):
        chunks = []
        _emit_bounded(chunks, "x" * 25, chunk_size=10, min_chunk_size=0)
        assert [c["chunk_index"] for c in chunks] == [0, 1, 2]

    def test_continues_existing_chunk_index(self):
        chunks = [{"content": "pre-existing entry", "chunk_index": 0}]
        _emit_bounded(chunks, "y" * 5, chunk_size=10, min_chunk_size=0)
        assert len(chunks) == 2
        assert chunks[1]["chunk_index"] == 1

    def test_empty_content_noop(self):
        chunks = []
        _emit_bounded(chunks, "", chunk_size=10, min_chunk_size=0)
        assert chunks == []

    def test_small_trailing_slice_preserved(self):
        """Once the whole content passes the floor, every slice is emitted
        verbatim so small trailing remainders are not silently dropped.
        Regression test for the data-loss class flagged on PR #1538."""
        chunks = []
        _emit_bounded(chunks, "z" * 23, chunk_size=10, min_chunk_size=5)
        assert len(chunks) == 3
        assert [len(c["content"]) for c in chunks] == [10, 10, 3]
        assert "".join(c["content"] for c in chunks) == "z" * 23

    def test_trailing_whitespace_slice_preserved_when_whole_passes(self):
        """When the whole content passes the floor, a trailing
        whitespace-only slice is preserved verbatim rather than dropped.
        The floor is a noise filter on the WHOLE input, not a per-slice gate."""
        chunks = []
        _emit_bounded(chunks, "a" * 10 + " " * 10, chunk_size=10, min_chunk_size=5)
        assert len(chunks) == 2
        assert chunks[0]["content"] == "a" * 10
        assert chunks[1]["content"] == " " * 10

    def test_whitespace_only_content_dropped(self):
        """Whitespace-only input carries no text and produces no drawer."""
        chunks = []
        _emit_bounded(chunks, " " * 100, chunk_size=10, min_chunk_size=5)
        assert chunks == []

    def test_below_floor_content_kept_on_its_own_without_a_previous_drawer(self):
        chunks = []
        _emit_bounded(chunks, "ab", chunk_size=10, min_chunk_size=5)
        assert chunks == [{"content": "ab", "chunk_index": 0}]

    def test_below_floor_content_attached_with_joiner(self):
        chunks = [{"content": "first", "chunk_index": 0}]
        _emit_bounded(chunks, "ab", chunk_size=10, min_chunk_size=5, joiner="\n\n")
        assert chunks == [{"content": "first\n\nab", "chunk_index": 0}]

    def test_below_floor_content_emitted_alone_when_previous_is_full(self):
        chunks = [{"content": "x" * 9, "chunk_index": 0}]
        _emit_bounded(chunks, "ab", chunk_size=10, min_chunk_size=5)
        assert [c["content"] for c in chunks] == ["x" * 9, "ab"]
        assert chunks[1]["chunk_index"] == 1

    def test_split_prefers_whitespace_in_back_half(self):
        chunks = []
        _emit_bounded(chunks, "aaaaaa bbbb cc", chunk_size=10, min_chunk_size=0)
        assert [c["content"] for c in chunks] == ["aaaaaa ", "bbbb cc"]

    def test_split_ignores_whitespace_in_front_half(self):
        """A cut that early would halve the drawer; cut at chunk_size instead."""
        chunks = []
        _emit_bounded(chunks, "ab " + "c" * 20, chunk_size=10, min_chunk_size=0)
        assert [c["content"] for c in chunks] == ["ab ccccccc", "c" * 10, "ccc"]

    def test_split_805_chars_at_chunk_size_800_preserves_tail(self):
        """805 chars at chunk_size=800 produces a 5-char tail. With the
        whole-content floor (not per-slice), the 5-char tail is preserved
        verbatim. Directly addresses the data-loss scenario raised on PR #1538."""
        chunks = []
        _emit_bounded(chunks, "y" * 805, chunk_size=800, min_chunk_size=30)
        assert len(chunks) == 2
        assert chunks[0]["content"] == "y" * 800
        assert chunks[1]["content"] == "y" * 5
        assert "".join(c["content"] for c in chunks) == "y" * 805


class TestDetectConvoRoom:
    def test_technical_room(self):
        content = "Let me debug this python function and fix the code error in the api"
        assert detect_convo_room(content) == "technical"

    def test_planning_room(self):
        content = "We need to plan the roadmap for the next sprint and set milestone deadlines"
        assert detect_convo_room(content) == "planning"

    def test_architecture_room(self):
        content = "The architecture uses a service layer with component interface and module design"
        assert detect_convo_room(content) == "architecture"

    def test_decisions_room(self):
        content = "We decided to switch and migrated to the new framework after we chose it"
        assert detect_convo_room(content) == "decisions"

    def test_general_fallback(self):
        content = "Hello, how are you doing today? The weather is nice."
        assert detect_convo_room(content) == "general"

    def test_empty_content_returns_general(self):
        assert detect_convo_room("") == "general"

    def test_word_boundaries_prevent_substring_false_positives(self):
        # Substrings like ca[pit]al/c[api]tal, di[git], ex[plan]ation, la[test], en[code]
        # must not trigger 'api', 'git', 'plan', 'test', or 'code'.
        assert detect_convo_room("Can you explain the capital city digit?") == "general"
        assert detect_convo_room("Let's check the latest contest on the planet.") == "general"
        assert detect_convo_room("We can encode unicode characters cleanly.") == "general"

    def test_single_weak_coding_token_falls_back_to_general(self):
        assert detect_convo_room("What is the dress code for dinner tonight?") == "general"
        assert detect_convo_room("Let's test the waters tomorrow morning.") == "general"

    def test_multiple_weak_coding_tokens_route_to_technical(self):
        assert detect_convo_room("Push the code to git and run the api test.") == "technical"

    def test_specific_rooms_win_over_background_coding_tokens(self):
        assert (
            detect_convo_room(
                "How should we design the module architecture for our Python API code in git?"
            )
            == "architecture"
        )
        assert (
            detect_convo_room("What is our sprint roadmap to test and deploy the server?")
            == "planning"
        )
        assert (
            detect_convo_room(
                "We decided to switch our git code and chose a new API deploy approach."
            )
            == "decisions"
        )
        assert (
            detect_convo_room("The server deploy failed and left the build broken in git code.")
            == "problems"
        )
        assert (
            detect_convo_room(
                "Let's write the README documentation and tutorial guide for the Python API."
            )
            == "documentation"
        )

    def test_single_specific_keyword_beats_weak_technical_tokens(self):
        assert detect_convo_room("Should we update the roadmap for this API git deploy?") == (
            "planning"
        )

    def test_terminal_ansi_ls_and_deploy_noise_route_to_logs(self):
        ansi_dump = "\x1b[32mPASS\x1b[0m src/api.py\n\x1b[31mFAIL\x1b[0m tests/test_code.py"
        assert detect_convo_room(ansi_dump) == "logs"

        ls_dump = (
            "total 48\n"
            "-rw-r--r--  1 dev staff  4096 Nov 11 10:00 code.py\n"
            "drwxr-xr-x  5 dev staff   160 Nov 11 10:00 tests\n"
        )
        assert detect_convo_room(ls_dump) == "logs"

        deploy_dump = "Deploy ID: 0Af8c000001\nDeploying Metadata...\n[==========          ] 50%\n"
        assert detect_convo_room(deploy_dump) == "logs"

    def test_single_colored_phrase_does_not_misroute_discussion_to_logs(self):
        colored = (
            "Let's review the \x1b[32marchitecture\x1b[0m and schema design for the module.\n"
            "We want a clean component interface across the service layer."
        )
        assert detect_convo_room(colored) == "architecture"

    def test_hyphenated_compounds_match_component_keywords_and_trade_off(self):
        assert (
            detect_convo_room("Discuss architecture-level design-pattern and module-interface.")
            == "architecture"
        )
        assert detect_convo_room("We weighed the trade-off before making this call.") == "decisions"

    def test_multiword_custom_keyword_uses_word_boundaries(self, monkeypatch):
        import mempalace.convo_miner as cm

        custom = dict(cm.TOPIC_KEYWORDS, release_ops=["canary rollout"])
        monkeypatch.setitem(cm.__dict__, "TOPIC_KEYWORDS", custom)
        assert detect_convo_room("Let's start the canary rollout now.") == "release_ops"

    def test_detect_convo_room_always_returns_valid_room_slug(self):
        from hypothesis import given, strategies as st

        from mempalace.config import sanitize_name

        @given(st.text(min_size=0, max_size=500))
        def _check(text: str):
            room = detect_convo_room(text)
            assert sanitize_name(room, "room") == room

        _check()


class TestScanConvos:
    def test_scan_finds_txt_and_md(self, tmp_path):
        (tmp_path / "chat.txt").write_text("hello", encoding="utf-8")
        (tmp_path / "notes.md").write_text("world", encoding="utf-8")
        (tmp_path / "image.png").write_bytes(b"fake")
        files = scan_convos(str(tmp_path))
        extensions = {f.suffix for f in files}
        assert ".txt" in extensions
        assert ".md" in extensions
        assert ".png" not in extensions

    def test_scan_skips_git_dir(self, tmp_path):
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "config.txt").write_text("git stuff", encoding="utf-8")
        (tmp_path / "chat.txt").write_text("hello", encoding="utf-8")
        files = scan_convos(str(tmp_path))
        assert len(files) == 1

    def test_scan_skips_meta_json(self, tmp_path):
        (tmp_path / "chat.meta.json").write_text("{}", encoding="utf-8")
        (tmp_path / "chat.json").write_text("{}", encoding="utf-8")
        files = scan_convos(str(tmp_path))
        names = [f.name for f in files]
        assert "chat.json" in names
        assert "chat.meta.json" not in names

    def test_scan_empty_dir(self, tmp_path):
        files = scan_convos(str(tmp_path))
        assert files == []

    def test_scan_skips_tool_results_dirs(self, tmp_path):
        # Claude Code pages large tool outputs to <session>/tool-results/*.txt
        # inside ~/.claude/projects/<slug>/. These are raw machine dumps
        # referenced from the transcript JSONL, not conversations — mining
        # them floods the palace (12.8k drawers measured in the field, one
        # single file produced 3.6k). The scanner must not descend into them.
        session_dir = tmp_path / "1234-5678-session"
        tool_results = session_dir / "tool-results"
        tool_results.mkdir(parents=True)
        (tool_results / "bipc8jdx0.txt").write_text("raw tool dump " * 100, encoding="utf-8")
        (tmp_path / "session.jsonl").write_text('{"type": "user"}', encoding="utf-8")
        files = scan_convos(str(tmp_path))
        names = [f.name for f in files]
        assert "session.jsonl" in names
        assert "bipc8jdx0.txt" not in names

    def test_scan_keeps_regular_nested_dirs(self, tmp_path):
        # The tool-results skip must not turn into a blanket nested-dir skip.
        nested = tmp_path / "archive"
        nested.mkdir()
        (nested / "old-chat.md").write_text("> q\na\n> q2\na2\n> q3\na3", encoding="utf-8")
        files = scan_convos(str(tmp_path))
        assert [f.name for f in files] == ["old-chat.md"]

    def test_scan_skips_claude_code_session_artifacts(self, tmp_path):
        # Workflow run state and classifier debug dumps sit beside session JSONL
        # but are not conversations; a user's own "workflows" folder still scans.
        session_dir = tmp_path / "1234-5678-session"
        (session_dir / "workflows").mkdir(parents=True)
        (session_dir / "workflows" / "wf_3af02285-4b0.json").write_text("{}", encoding="utf-8")
        (session_dir / "auto-mode-classifier-error.txt").write_text("dump", encoding="utf-8")
        (tmp_path / "workflows").mkdir()
        (tmp_path / "workflows" / "chat.md").write_text("> q\na\n> q2\na2", encoding="utf-8")
        (tmp_path / "workflows" / "wf_chat.md").write_text("> q\na\n> q2\na2", encoding="utf-8")
        (tmp_path / "session.jsonl").write_text('{"type": "user"}', encoding="utf-8")
        files = scan_convos(str(tmp_path))
        assert sorted(f.name for f in files) == ["chat.md", "session.jsonl", "wf_chat.md"]

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="symlink creation requires elevated privileges on Windows",
    )
    def test_scan_convos_logs_skipped_symlinks(self, tmp_path, capsys):
        real_target = tmp_path / "outside" / "real.jsonl"
        real_target.parent.mkdir()
        real_target.write_text('{"role":"user","content":"hi"}\n', encoding="utf-8")
        link_root = tmp_path / "link_root"
        link_root.mkdir()
        (link_root / "link.jsonl").symlink_to(real_target)
        (link_root / "regular.jsonl").write_text(
            '{"role":"user","content":"hello"}\n', encoding="utf-8"
        )

        files = scan_convos(str(link_root))

        names = {f.name for f in files}
        assert "link.jsonl" not in names
        assert "regular.jsonl" in names
        err = capsys.readouterr().err
        assert err.count("SKIP:") == 1
        assert "  SKIP:" in err
        assert "link.jsonl" in err
        assert "(symlink)" in err

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="symlink creation requires elevated privileges on Windows",
    )
    def test_scan_convos_logs_dangling_symlink(self, tmp_path, capsys):
        real_target = tmp_path / "outside" / "ghost.jsonl"
        real_target.parent.mkdir()
        real_target.touch()
        link_root = tmp_path / "link_root"
        link_root.mkdir()
        (link_root / "dangling.jsonl").symlink_to(real_target)
        real_target.unlink()  # target deleted, link dangles

        files = scan_convos(str(link_root))

        assert files == []
        err = capsys.readouterr().err
        assert err.count("SKIP:") == 1
        assert "dangling.jsonl" in err
        assert "(symlink)" in err

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="symlink creation requires elevated privileges on Windows",
    )
    def test_scan_convos_logs_nested_symlink_with_relative_path(self, tmp_path, capsys):
        real_target = tmp_path / "outside" / "real.jsonl"
        real_target.parent.mkdir()
        real_target.write_text('{"x":1}\n', encoding="utf-8")
        link_root = tmp_path / "link_root"
        subdir = link_root / "deep" / "subdir"
        subdir.mkdir(parents=True)
        (subdir / "nested.jsonl").symlink_to(real_target)

        files = scan_convos(str(link_root))

        assert files == []
        err = capsys.readouterr().err
        # Forward slash even on Windows (as_posix) and full relative path,
        # not just the leaf — proves relative_to(convo_path) over .name.
        assert "deep/subdir/nested.jsonl" in err
        assert "(symlink)" in err

    def test_scan_skips_oversized_files(self, tmp_path, capsys, monkeypatch):
        import re

        import mempalace.convo_miner as convo_mod

        monkeypatch.setattr(convo_mod, "MAX_FILE_SIZE", 100)

        (tmp_path / "small.txt").write_text("hello " * 5, encoding="utf-8")
        (tmp_path / "big.txt").write_text("hello " * 100, encoding="utf-8")

        files = scan_convos(str(tmp_path))
        names = [f.name for f in files]
        assert "small.txt" in names
        assert "big.txt" not in names

        err = capsys.readouterr().err
        # SKIP message goes to stderr, matching the existing
        # `SKIP: <rel> (symlink)` line in the same function.
        assert "SKIP: big.txt" in err
        # Validate the full template so a drop of the MB suffix or a
        # regression to bare-substring output trips the test.
        assert re.search(r"SKIP: big\.txt \(\d+\.\d+ MB\) exceeds \d+ MB limit", err), err

    def test_scan_skips_unreadable_files(self, tmp_path, capsys, monkeypatch):
        from pathlib import Path

        # .txt is in CONVO_EXTENSIONS so it reaches the size-check gate.
        (tmp_path / "readable.txt").write_text("hi", encoding="utf-8")
        unreadable = tmp_path / "unreadable.txt"
        unreadable.write_text("hi", encoding="utf-8")

        real_stat = Path.stat

        def selective_stat(self, *args, **kwargs):
            # On Py 3.10+, Path.is_symlink() routes through lstat ->
            # stat(follow_symlinks=False). Only raise for the follow-symlinks
            # call that the actual size-check makes, otherwise the test
            # never reaches the size-check arm we want to exercise.
            if self.name == "unreadable.txt" and kwargs.get("follow_symlinks", True):
                raise PermissionError(13, "Permission denied", str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", selective_stat)

        files = scan_convos(str(tmp_path))
        names = [f.name for f in files]
        assert "readable.txt" in names
        assert "unreadable.txt" not in names

        err = capsys.readouterr().err
        assert "SKIP: unreadable.txt" in err
        assert "stat error" in err

    def test_scan_skips_subagent_dirs_by_default(self, tmp_path):
        # Mimic Claude Code layout: ~/.claude/projects/<slug>/<session>/subagents/agent-*.jsonl
        session_dir = tmp_path / "session-abc"
        session_dir.mkdir()
        (session_dir / "main.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
        subagents_dir = session_dir / "subagents"
        subagents_dir.mkdir()
        (subagents_dir / "agent-abc.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
        (subagents_dir / "agent-def.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")

        files = scan_convos(str(tmp_path))
        names = [f.name for f in files]

        assert "main.jsonl" in names
        assert "agent-abc.jsonl" not in names
        assert "agent-def.jsonl" not in names

    def test_scan_includes_subagent_dirs_when_opted_in(self, tmp_path):
        session_dir = tmp_path / "session-abc"
        session_dir.mkdir()
        (session_dir / "main.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
        subagents_dir = session_dir / "subagents"
        subagents_dir.mkdir()
        (subagents_dir / "agent-abc.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")

        files = scan_convos(str(tmp_path), include_subagents=True)
        names = [f.name for f in files]

        assert "main.jsonl" in names
        assert "agent-abc.jsonl" in names

    def test_scan_skips_subagent_dirs_at_any_depth(self, tmp_path):
        # The "subagents" name match is by directory name, not by depth: verify
        # both shallow (top-level) and nested subagents/ get skipped.
        (tmp_path / "subagents").mkdir()
        (tmp_path / "subagents" / "agent-top.jsonl").write_text("{}", encoding="utf-8")
        nested = tmp_path / "session" / "subagents"
        nested.mkdir(parents=True)
        (nested / "agent-deep.jsonl").write_text("{}", encoding="utf-8")
        (tmp_path / "session" / "main.jsonl").write_text("{}", encoding="utf-8")

        files = scan_convos(str(tmp_path))
        names = [f.name for f in files]

        assert "main.jsonl" in names
        assert "agent-top.jsonl" not in names
        assert "agent-deep.jsonl" not in names

    def test_scan_does_not_skip_suffix_named_dirs(self, tmp_path):
        # Exact name match only: 'mysubagents' or 'subagentsbackup' must still
        # be mined. Guards against future regression to substring/regex match.
        for dir_name in ("mysubagents", "subagentsbackup", "subagent"):
            d = tmp_path / dir_name
            d.mkdir()
            (d / f"{dir_name}.jsonl").write_text("{}", encoding="utf-8")

        files = scan_convos(str(tmp_path))
        names = {f.name for f in files}

        assert "mysubagents.jsonl" in names
        assert "subagentsbackup.jsonl" in names
        assert "subagent.jsonl" in names

    def test_scan_skips_subagents_case_insensitive(self, tmp_path):
        # On Windows + macOS APFS the filesystem is case-preserving; if Claude
        # Code or a plugin ever emits 'Subagents' (capitalized), the filter
        # must still match. Only one variant per tmp_path because case-
        # insensitive filesystems collapse 'Subagents' and 'SUBAGENTS'.
        d = tmp_path / "Subagents"
        d.mkdir()
        (d / "agent.jsonl").write_text("{}", encoding="utf-8")
        (tmp_path / "main.jsonl").write_text("{}", encoding="utf-8")

        files = scan_convos(str(tmp_path))
        names = {f.name for f in files}

        assert "main.jsonl" in names
        assert "agent.jsonl" not in names

    def test_scan_mines_an_explicitly_named_file_inside_subagents(self, tmp_path):
        # The skip is directory pruning, so it cannot reach a caller who names
        # one file: that path feeds a single synthetic entry with no directories
        # to prune. The split is deliberate -- --include-subagents governs what a
        # directory walk sweeps up, while naming a path is an explicit request
        # and stays honored. Pinned because the two behaviours were written
        # independently and nothing else exercises them together.
        subagents_dir = tmp_path / "session-abc" / "subagents"
        subagents_dir.mkdir(parents=True)
        target = subagents_dir / "agent-abc.jsonl"
        target.write_text('{"type":"user"}\n', encoding="utf-8")

        files = scan_convos(str(target))

        assert [f.name for f in files] == ["agent-abc.jsonl"]


class TestFileChunksLocked:
    def test_uses_bounded_upsert_batches(self, monkeypatch):
        import mempalace.convo_miner as convo_miner

        class FakeCol:
            def __init__(self):
                self.batch_sizes = []

            def delete(self, *args, **kwargs):
                pass

            def get(self, ids=None, include=None, **kwargs):
                # Pre-mining collision scan probes the collection; empty
                # palace under test, so nothing matches.
                return {"ids": [], "metadatas": []}

            def upsert(self, documents, ids, metadatas):
                self.batch_sizes.append(len(documents))

            def update(self, *args, **kwargs):
                pass

        chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(5)]
        col = FakeCol()
        monkeypatch.setattr("mempalace.palace.DRAWER_UPSERT_BATCH_SIZE", 2)
        monkeypatch.setattr(
            convo_miner, "file_already_mined", lambda collection, source_file, **kwargs: False
        )
        monkeypatch.setattr(convo_miner, "mine_lock", lambda source_file: contextlib.nullcontext())
        monkeypatch.setattr(convo_miner, "_detect_hall_cached", lambda content: "conversations")

        drawers, room_counts, skipped = _file_chunks_locked(
            col, "chat.txt", chunks, "wing", "general", "agent", "exchange"
        )

        assert drawers == 5
        assert dict(room_counts) == {}
        assert skipped is False
        # The drawers in bounded batches, then the registry row that marks
        # the transcript filed.
        assert col.batch_sizes == [2, 2, 1, 1]

    def test_populates_entities_metadata(self, monkeypatch):
        import mempalace.convo_miner as convo_miner

        class FakeCol:
            def __init__(self):
                self.metas = []

            def delete(self, *args, **kwargs):
                pass

            def get(self, ids=None, include=None, **kwargs):
                return {"ids": [], "metadatas": []}

            def upsert(self, documents, ids, metadatas):
                self.metas.extend(metadatas)

            def update(self, *args, **kwargs):
                pass

        chunks = [
            {
                "content": "We changed `MemoryStack` in rag/foo.py via do_thing_now().",
                "chunk_index": 0,
            }
        ]
        col = FakeCol()
        monkeypatch.setattr(
            convo_miner, "file_already_mined", lambda collection, source_file, **kwargs: False
        )
        monkeypatch.setattr(convo_miner, "mine_lock", lambda source_file: contextlib.nullcontext())
        monkeypatch.setattr(convo_miner, "_detect_hall_cached", lambda content: "conversations")

        _file_chunks_locked(col, "chat.txt", chunks, "wing", "general", "agent", "exchange")

        entities = col.metas[0]["entities"].split(";")
        assert "MemoryStack" in entities
        assert "rag/foo.py" in entities
        assert "do_thing_now" in entities

    @pytest.mark.parametrize("readable, written", [(False, []), (True, [4, 4, 4])])
    def test_a_failed_stale_drawer_purge_raises_and_keeps_the_marker(
        self, monkeypatch, readable, written
    ):
        """#105: a failed purge is an error the mine counts. The fresh chunks
        are already written and stay marked unfinished, so the next mine
        finishes the job instead of skipping the file. When the file's stored
        drawers cannot be read at all, nothing is written."""
        import mempalace.convo_miner as convo_miner
        from mempalace import palace
        from mempalace.palace import StaleDrawerPurgeFailed

        def failing_read(*args, **kwargs):
            raise RuntimeError("simulated transient backend error")

        monkeypatch.setattr(palace, "_source_file_delete_ids", failing_read)

        class FailingPurgeCol:
            def __init__(self):
                self.upserted = []
                self.update_called = False

            def get(self, where=None, ids=None, **kwargs):
                if where is not None and not readable:
                    failing_read()
                return {"ids": [], "metadatas": []}

            def delete(self, *args, **kwargs):
                pass

            def upsert(self, documents, ids, metadatas):
                self.upserted.extend(metadatas)

            def update(self, *args, **kwargs):
                self.update_called = True

        chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(3)]
        col = FailingPurgeCol()
        monkeypatch.setattr(
            convo_miner, "file_already_mined", lambda collection, source_file, **kwargs: False
        )
        monkeypatch.setattr(convo_miner, "mine_lock", lambda source_file: contextlib.nullcontext())
        monkeypatch.setattr(convo_miner, "_detect_hall_cached", lambda content: "conversations")

        with pytest.raises(StaleDrawerPurgeFailed):
            _file_chunks_locked(col, "chat.txt", chunks, "wing", "general", "agent", "exchange")

        assert [m["chunk_total"] for m in col.upserted] == written
        assert col.update_called is False, "the new drawers were marked finished"

    def test_stamps_chunk_total_for_completion_check(self, monkeypatch):
        """Every convo drawer of one pass must carry chunk_total (#2183).

        With nothing to prune it is the real count, and the registry row,
        written last, is what marks the pass complete: a mid-file crash
        leaves fewer drawers of the new state than their chunk_total."""
        import mempalace.convo_miner as convo_miner

        class FakeCol:
            def __init__(self):
                self.metas = []
                self.updated = []

            def delete(self, *args, **kwargs):
                pass

            def get(self, ids=None, include=None, **kwargs):
                return {"ids": [], "metadatas": []}

            def upsert(self, documents, ids, metadatas):
                self.metas.extend(metadatas)

            def update(self, ids, metadatas):
                self.updated.extend(metadatas)

        chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(5)]
        col = FakeCol()
        monkeypatch.setattr("mempalace.palace.DRAWER_UPSERT_BATCH_SIZE", 2)
        monkeypatch.setattr(
            convo_miner, "file_already_mined", lambda collection, source_file, **kwargs: False
        )
        monkeypatch.setattr(convo_miner, "mine_lock", lambda source_file: contextlib.nullcontext())
        monkeypatch.setattr(convo_miner, "_detect_hall_cached", lambda content: "conversations")

        _file_chunks_locked(col, "chat.txt", chunks, "wing", "general", "agent", "exchange")

        assert len(col.metas) == 6
        drawers, registry = col.metas[:5], col.metas[5]
        assert all(m.get("chunk_total") == 5 for m in drawers), (
            "not every convo chunk carries chunk_total — a mid-file crash "
            "would leave mtime-stamped partials that skip forever (#2183)"
        )
        assert registry["ingest_mode"] == "registry"
        assert "chunk_total" not in registry
        assert col.updated == [], "a re-file with nothing to prune takes one pass"

    def test_a_failed_batch_leaves_its_drawers_marked_unfinished(self, monkeypatch, tmp_path):
        """A failed later batch leaves what it wrote marked unfinished, so the
        next mine retries instead of skipping the file (#2183), and deletes
        nothing the file already had."""
        import mempalace.convo_miner as convo_miner

        class FailingCol:
            def __init__(self):
                self.records = []
                self.upsert_calls = 0
                self.deleted_ids = []

            def get(self, where=None, limit=None, offset=0, include=None, ids=None, **kwargs):
                if ids is not None:
                    return {"ids": [], "metadatas": []}
                records = self.records
                if where and "source_file" in where:
                    records = [
                        r
                        for r in records
                        if r["metadata"].get("source_file") == where["source_file"]
                    ]
                page = records[offset : offset + (limit or len(records))]
                return {
                    "ids": [r["id"] for r in page],
                    "metadatas": [r["metadata"] for r in page],
                }

            def delete(self, ids=None, where=None, **kwargs):
                if ids:
                    self.deleted_ids.extend(ids)
                    id_set = set(ids)
                    self.records = [r for r in self.records if r["id"] not in id_set]
                    return
                if where and "source_file" in where:
                    src = where["source_file"]
                    self.records = [
                        r for r in self.records if r["metadata"].get("source_file") != src
                    ]

            def upsert(self, documents, ids, metadatas):
                self.upsert_calls += 1
                if self.upsert_calls == 2:
                    raise RuntimeError("simulated second-batch failure")
                self.records.extend(
                    {"id": drawer_id, "metadata": metadata}
                    for drawer_id, metadata in zip(ids, metadatas)
                )

            def update(self, *args, **kwargs):
                pass

        source = tmp_path / "chat.txt"
        source.write_text("content\n", encoding="utf-8")
        chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(3)]
        col = FailingCol()
        monkeypatch.setattr("mempalace.palace.DRAWER_UPSERT_BATCH_SIZE", 2)
        monkeypatch.setattr(
            convo_miner, "file_already_mined", lambda collection, source_file, **kwargs: False
        )
        monkeypatch.setattr(convo_miner, "mine_lock", lambda source_file: contextlib.nullcontext())
        monkeypatch.setattr(convo_miner, "_detect_hall_cached", lambda content: "conversations")

        with pytest.raises(RuntimeError, match="second-batch failure"):
            _file_chunks_locked(col, str(source), chunks, "wing", "general", "agent", "exchange")

        # Two of three drawers and no registry row: unfinished.
        assert [r["metadata"]["chunk_total"] for r in col.records] == [3, 3]
        assert not any(r["id"].startswith("_reg_") for r in col.records)
        assert col.deleted_ids == []
        assert not file_already_mined(col, str(source), check_mtime=True, extract_mode="exchange")


class TestSourceFileDeleteIds:
    """#104: the sweeper writes drawers with no extract_mode at all
    (ingest_mode="sweep"). convo_miner's default exchange-mode purge
    must not scoop those up — they were never meant to carry
    extract_mode, unlike a genuine legacy pre-schema convo_miner row."""

    def test_excludes_sweeper_rows_from_exchange_mode_purge(self):
        class FakeCol:
            def get(self, where=None, limit=None, offset=0, include=None):
                if offset > 0:
                    return {"ids": [], "metadatas": []}
                return {
                    "ids": ["sweep_1", "exchange_1", "legacy_1"],
                    "metadatas": [
                        {"ingest_mode": "sweep", "session_id": "s1", "role": "user"},
                        {"ingest_mode": "convos", "extract_mode": "exchange"},
                        {"source_file": "chat.txt"},  # pre-ingest_mode legacy row
                    ],
                }

        delete_ids = _source_file_delete_ids(FakeCol(), "chat.txt", "exchange")

        assert "sweep_1" not in delete_ids, (
            "sweeper's drawer was scooped into convo_miner's default "
            "exchange-mode purge and would be deleted on the next re-mine"
        )
        assert "exchange_1" in delete_ids
        assert "legacy_1" in delete_ids


class TestExtractAuthoredAt:
    """authored_at = max per-line ``timestamp`` in a transcript (real authored date,
    independent of mine time). Both Claude Code and Codex JSONL carry a top-level
    ISO-8601 ``timestamp`` per line."""

    @pytest.mark.parametrize(
        ("timestamps", "expected"),
        [
            (
                ["2026-09-09T10:00:00+09:00", "2026-09-09T02:00:00Z"],
                "2026-09-09T02:00:00Z",
            ),
            (
                ["2026-09-09T02:00:00Z", "2026-09-09T10:00:00+09:00"],
                "2026-09-09T02:00:00Z",
            ),
            (
                ["2026-09-09T02:00:00Z", "2026-09-09T02:00:00.500Z"],
                "2026-09-09T02:00:00.500Z",
            ),
            (
                ["not-a-date", "2026-09-09T02:00:00Z", "2026-99-99T00:00:00Z"],
                "2026-09-09T02:00:00Z",
            ),
            (["not-a-date", "2026-99-99T00:00:00Z", ""], None),
        ],
        ids=["offsets", "reversed-offsets", "fractional-seconds", "invalid-mixed", "invalid-only"],
    )
    def test_selects_latest_valid_instant(self, tmp_path, timestamps, expected):
        transcript = tmp_path / "session.jsonl"
        transcript.write_text(
            "\n".join(json.dumps({"timestamp": value}) for value in timestamps),
            encoding="utf-8",
        )

        authored_at = _extract_authored_at(transcript)

        assert authored_at == expected

    def test_returns_latest_timestamp(self, tmp_path):
        f = tmp_path / "session.jsonl"
        f.write_text(
            '{"type": "user", "timestamp": "2026-06-21T10:00:00.000Z"}\n'
            '{"type": "assistant", "timestamp": "2026-06-23T14:30:00.000Z"}\n'
            '{"type": "user", "timestamp": "2026-06-22T09:00:00.000Z"}\n'
        )
        assert _extract_authored_at(f) == "2026-06-23T14:30:00.000Z"

    def test_ignores_lines_without_timestamp(self, tmp_path):
        f = tmp_path / "session.jsonl"
        f.write_text(
            '{"type": "summary", "summary": "x"}\n'
            '{"type": "assistant", "timestamp": "2026-06-23T14:30:00.000Z"}\n'
        )
        assert _extract_authored_at(f) == "2026-06-23T14:30:00.000Z"

    def test_tolerates_blank_and_malformed_lines(self, tmp_path):
        f = tmp_path / "session.jsonl"
        f.write_text(
            "\n"
            "not json\n"
            "[1, 2, 3]\n"  # valid JSON, but no .get()
            '{"timestamp": "2026-06-25T00:00:00.000Z"}\n'
        )
        assert _extract_authored_at(f) == "2026-06-25T00:00:00.000Z"

    def test_none_for_non_jsonl(self, tmp_path):
        f = tmp_path / "notes.md"
        f.write_text("# heading\n")
        assert _extract_authored_at(f) is None

    def test_none_when_no_timestamps(self, tmp_path):
        f = tmp_path / "session.jsonl"
        f.write_text('{"type": "user", "content": "hi"}\n')
        assert _extract_authored_at(f) is None

    def test_none_for_missing_file(self, tmp_path):
        assert _extract_authored_at(tmp_path / "absent.jsonl") is None

    def test_non_string_timestamp_does_not_crash(self, tmp_path):
        # A non-string timestamp must be skipped, not raise TypeError on compare.
        f = tmp_path / "session.jsonl"
        f.write_text(
            '{"type": "user", "timestamp": 1234567890}\n'
            '{"type": "assistant", "timestamp": {"nested": true}}\n'
            '{"type": "user", "timestamp": "2026-06-24T00:00:00.000Z"}\n'
        )
        assert _extract_authored_at(f) == "2026-06-24T00:00:00.000Z"

    def test_only_non_string_timestamps_returns_none(self, tmp_path):
        f = tmp_path / "session.jsonl"
        f.write_text('{"timestamp": 1}\n{"timestamp": false}\n')
        assert _extract_authored_at(f) is None

    def test_kimi_epoch_millis_time(self, tmp_path):
        """Kimi Code wire.jsonl uses epoch-millis ``time`` after a metadata header."""
        f = tmp_path / "wire.jsonl"
        f.write_text(
            '{"type": "metadata", "protocol_version": "1.4", "created_at": 1786085292006}\n'
            '{"type": "turn.prompt", "time": 1786085292006}\n'
            '{"type": "context.append_loop_event", "time": 1786085400000}\n'
        )
        result = _extract_authored_at(f)
        assert result is not None
        assert result.startswith("2026-")
        assert result.endswith("+00:00")

    def test_kimi_seconds_time_without_header_is_ignored(self, tmp_path):
        """A non-Kimi JSONL ``time`` in seconds must not become a 1970 date."""
        f = tmp_path / "session.jsonl"
        f.write_text('{"type": "user", "time": 1786085292}\n')
        assert _extract_authored_at(f) is None

    def test_kimi_nanosecond_time_does_not_raise(self, tmp_path):
        f = tmp_path / "wire.jsonl"
        f.write_text(
            '{"type": "metadata", "protocol_version": "1.4"}\n'
            '{"type": "turn.prompt", "time": 1786085292006000000}\n'
        )
        assert _extract_authored_at(f) is None

    def test_kimi_bool_time_is_ignored(self, tmp_path):
        """A boolean ``time`` value must not be treated as epoch millis."""
        f = tmp_path / "wire.jsonl"
        f.write_text(
            '{"type": "metadata", "protocol_version": "1.4"}\n'
            '{"type": "turn.prompt", "time": true}\n'
        )
        assert _extract_authored_at(f) is None

    def test_kimi_unconvertible_time_does_not_drop_valid_millis(self, tmp_path):
        f = tmp_path / "wire.jsonl"
        f.write_text(
            '{"type": "metadata", "protocol_version": "1.4"}\n'
            '{"type": "turn.prompt", "time": 1786085292006}\n'
            '{"type": "context.append_loop_event", "time": 1786085292006000000}\n'
        )
        result = _extract_authored_at(f)
        assert result is not None
        assert result.startswith("2026-")
        assert result.endswith("+00:00")


def test_scan_convos_skips_kimi_sidecars_only_under_kimi_code(tmp_path):
    kimi_root = tmp_path / ".kimi-code" / "sessions" / "wd_demo"
    kimi_root.mkdir(parents=True)
    (kimi_root / "state.json").write_text("{}", encoding="utf-8")
    (kimi_root / "session_index.jsonl").write_text("{}\n", encoding="utf-8")
    media = kimi_root / "media-originals"
    media.mkdir()
    (media / "paste.jsonl").write_text("{}\n", encoding="utf-8")
    wire = kimi_root / "wire.jsonl"
    wire.write_text("{}\n", encoding="utf-8")

    other = tmp_path / "export"
    other.mkdir()
    (other / "state.json").write_text("{}", encoding="utf-8")
    (other / "session_index.jsonl").write_text("{}\n", encoding="utf-8")
    other_media = other / "media-originals"
    other_media.mkdir()
    (other_media / "paste.jsonl").write_text("{}\n", encoding="utf-8")

    found = {path.resolve() for path in scan_convos(str(tmp_path))}
    assert wire.resolve() in found
    assert (kimi_root / "state.json").resolve() not in found
    assert (kimi_root / "session_index.jsonl").resolve() not in found
    assert (media / "paste.jsonl").resolve() not in found
    assert (other / "state.json").resolve() in found
    assert (other / "session_index.jsonl").resolve() in found
    assert (other_media / "paste.jsonl").resolve() in found


def test_scan_convos_accepts_one_file_without_scanning_siblings(
    tmp_path,
):
    selected = tmp_path / "selected.jsonl"
    sibling = tmp_path / "sibling.jsonl"

    selected.write_text(
        '{"type": "user"}\n',
        encoding="utf-8",
    )
    sibling.write_text(
        '{"type": "user"}\n',
        encoding="utf-8",
    )

    assert scan_convos(str(selected)) == [selected.resolve()]


class TestSourceDirectoryIdentity:
    """A transcript on a volume that goes away must not have its drawers
    pruned by a witness that was never on that volume (#2320)."""

    def test_the_identity_is_stamped_on_every_chunk(self, monkeypatch):
        import contextlib

        import mempalace.convo_miner as convo_miner

        class FakeCol:
            def __init__(self):
                self.metadatas: list = []

            def get(self, *args, **kwargs):
                return {"ids": []}

            def delete(self, *args, **kwargs):
                pass

            def upsert(self, documents, ids, metadatas):
                self.metadatas.extend(metadatas)

            def update(self, *args, **kwargs):
                pass

        chunks = [{"content": f"chunk {i} " * 20, "chunk_index": i} for i in range(3)]
        col = FakeCol()
        monkeypatch.setattr(
            convo_miner, "file_already_mined", lambda collection, source_file, **kwargs: False
        )
        monkeypatch.setattr(convo_miner, "mine_lock", lambda source_file: contextlib.nullcontext())
        monkeypatch.setattr(convo_miner, "_detect_hall_cached", lambda content: "conversations")

        _file_chunks_locked(
            col,
            "chat.txt",
            chunks,
            "wing",
            "general",
            "agent",
            "exchange",
            source_dir_ino="1000000",
        )

        assert col.metadatas
        assert all(m["source_dir_ino"] == "1000000" for m in col.metadatas), col.metadatas

    def test_no_identity_leaves_the_key_off(self, monkeypatch):
        import contextlib

        import mempalace.convo_miner as convo_miner

        class FakeCol:
            def __init__(self):
                self.metadatas: list = []

            def get(self, *args, **kwargs):
                return {"ids": []}

            def delete(self, *args, **kwargs):
                pass

            def upsert(self, documents, ids, metadatas):
                self.metadatas.extend(metadatas)

            def update(self, *args, **kwargs):
                pass

        col = FakeCol()
        monkeypatch.setattr(
            convo_miner, "file_already_mined", lambda collection, source_file, **kwargs: False
        )
        monkeypatch.setattr(convo_miner, "mine_lock", lambda source_file: contextlib.nullcontext())
        monkeypatch.setattr(convo_miner, "_detect_hall_cached", lambda content: "conversations")

        _file_chunks_locked(
            col,
            "chat.txt",
            [{"content": "chunk " * 40, "chunk_index": 0}],
            "w",
            "g",
            "a",
            "exchange",
        )

        assert col.metadatas
        assert all("source_dir_ino" not in m for m in col.metadatas), col.metadatas


def test_mine_convos_passes_the_directory_it_read_from(tmp_path, monkeypatch):
    """The storing half is covered above; this covers the wiring, so removing
    the call in ``_mine_convos_impl`` cannot pass unnoticed (#2320)."""
    from mempalace import convo_miner, source_identity as si

    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    transcript = transcripts / "session.jsonl"
    transcript.write_text(
        '{"type":"user","message":{"role":"user","content":"'
        + "a conversation long enough to file a drawer " * 6
        + '"},"timestamp":"2026-04-13T10:00:00Z","uuid":"u1","sessionId":"s1"}\n',
        encoding="utf-8",
    )

    seen = {}

    def record(*args, **kwargs):
        seen["source_dir_ino"] = kwargs.get("source_dir_ino")
        # Same shape the real helper returns: (drawers_added, room_delta,
        # skipped), with the middle one a mapping the caller merges.
        return (0, {}, True)

    monkeypatch.setattr(convo_miner, "_file_chunks_locked", record)
    # The stub returns what the real helper returns, so the pass runs to the
    # end and a failure after the recorded call is a failure of this test.
    convo_miner.mine_convos(str(transcripts), str(tmp_path / "palace"))

    assert seen.get("source_dir_ino") == si.directory_identity(transcripts)
