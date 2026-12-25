"""A chat with one message is filed as a transcript, not as the raw JSON around it."""

import json

import pytest

from mempalace import palace
from mempalace.convo_miner import mine_convos
from mempalace.normalize import normalize, normalize_conversations

QUESTION = "Where do we keep the lighthouse backup?"
ANSWER = "On the shelf server, in the lighthouse folder."


def _claude_row(role, content, **extra):
    message = {"role": role, "content": content}
    return {"type": role, "sessionId": "s1", "uuid": f"u-{role}", "message": message, **extra}


def _chatgpt(nodes, **extra):
    """``nodes``: id -> (parent, children, role, text)."""
    mapping = {"root": {"parent": None, "message": None, "children": list(nodes)[:1]}}
    for node_id, (parent, children, role, text) in nodes.items():
        content = {"content_type": "text", "parts": [text]}
        mapping[node_id] = {
            "parent": parent,
            "children": children,
            "message": {"author": {"role": role}, "content": content},
        }
    return {"title": "t", "mapping": mapping, **extra}


def _write(path, data):
    if path.suffix == ".jsonl":
        text = "\n".join(json.dumps(row) for row in data)
    else:
        text = json.dumps(data)
    path.write_text(text, encoding="utf-8")
    return path


ONE_MESSAGE = {
    "claude-code.jsonl": [
        {"type": "file-history-snapshot", "messageId": "m1", "snapshot": {}},
        _claude_row("user", QUESTION),
    ],
    "gemini.jsonl": [
        {"type": "session_metadata", "sessionId": "s1"},
        {"type": "user", "content": [{"text": QUESTION}]},
    ],
    "pi.jsonl": [
        {"type": "session", "version": 3, "id": "s1"},
        {"type": "message", "message": {"role": "user", "content": QUESTION}},
    ],
    "claude-ai.json": [
        {"uuid": "c1", "name": "", "chat_messages": [{"sender": "human", "text": QUESTION}]}
    ],
    "chatgpt.json": _chatgpt({"u1": ("root", [], "user", QUESTION)}, current_node="u1"),
    "chatgpt-export.json": [_chatgpt({"u1": ("root", [], "user", QUESTION)})],
    "continue.json": {"sessionId": "s1", "history": [{"role": "user", "content": QUESTION}]},
}


@pytest.mark.parametrize("name", ONE_MESSAGE)
def test_one_message_becomes_a_transcript(tmp_path, name):
    source = _write(tmp_path / name, ONE_MESSAGE[name])
    assert normalize_conversations(str(source)) == [f"> {QUESTION}\n"]
    assert normalize(str(source)) == f"> {QUESTION}\n"


def test_one_message_slack_day_keeps_its_speaker(tmp_path):
    source = _write(
        tmp_path / "2026-12-01.json",
        [{"type": "message", "user": "U1", "text": QUESTION, "ts": "1764547200.000100"}],
    )
    (conversation,) = normalize_conversations(str(source))
    assert conversation.startswith(f"> [U1] {QUESTION}\n")
    assert "[source: slack-export" in conversation


def test_a_bundle_keeps_its_one_message_conversations(tmp_path):
    full = _chatgpt({"u1": ("root", ["a1"], "user", "Q1"), "a1": ("u1", [], "assistant", "A1")})
    lone = _chatgpt({"u1": ("root", [], "user", QUESTION)})
    source = _write(tmp_path / "conversations.json", [full, lone])
    assert normalize_conversations(str(source)) == ["> Q1\nA1\n", f"> {QUESTION}\n"]


def test_chatgpt_edited_prompt_without_a_reply_follows_the_active_branch(tmp_path):
    session = _chatgpt(
        {"draft": ("root", [], "user", "a draft"), "sent": ("root", [], "user", QUESTION)},
        current_node="sent",
    )
    source = _write(tmp_path / "chatgpt.json", session)
    assert normalize_conversations(str(source)) == [f"> {QUESTION}\n"]


PICTURE = {"type": "image", "source": {"type": "base64", "data": "AAAA"}}


@pytest.mark.parametrize(
    "name, data",
    [
        (
            "claude-code.jsonl",
            [
                _claude_row("user", [{"type": "text", "text": QUESTION}, PICTURE]),
                _claude_row("assistant", [{"type": "thinking", "thinking": "", "signature": "x"}]),
            ],
        ),
        (
            "gemini.jsonl",
            [
                *ONE_MESSAGE["gemini.jsonl"],
                {"type": "message_update", "id": "m1", "tokens": {"input": 5}},
                {"type": "gemini", "id": "m2", "content": [], "model": "g"},
            ],
        ),
        (
            "pi.jsonl",
            [
                {"type": "session", "version": 3, "id": "s1"},
                {"type": "model_change", "provider": "p", "modelId": "m"},
                {"type": "message", "message": {"role": "user", "content": QUESTION}},
                {"type": "message", "message": {"role": "assistant", "content": []}},
            ],
        ),
        (
            "claude-ai.json",
            [
                {
                    "chat_messages": [
                        {"sender": "human", "text": QUESTION, "attachments": [], "files": []},
                        {"sender": "assistant", "text": "", "content": [], "attachments": []},
                    ]
                }
            ],
        ),
        (
            "continue.json",
            {
                "sessionId": "s1",
                "history": [
                    {"role": "user", "content": QUESTION, "contextItems": []},
                    {"role": "assistant", "content": ""},
                ],
            },
        ),
    ],
)
def test_pictures_and_empty_replies_do_not_keep_the_json(tmp_path, name, data):
    source = _write(tmp_path / name, data)
    assert normalize_conversations(str(source)) == [f"> {QUESTION}\n"]


def test_chatgpt_custom_instructions_do_not_keep_the_json(tmp_path):
    session = _chatgpt(
        {"ctx": ("root", ["u1"], "user", ""), "u1": ("ctx", [], "user", QUESTION)},
        current_node="u1",
    )
    session["mapping"]["ctx"]["message"]["content"] = {
        "content_type": "user_editable_context",
        "user_profile": "I run a lighthouse.",
    }
    source = _write(tmp_path / "chatgpt.json", session)
    assert normalize_conversations(str(source)) == [f"> {QUESTION}\n"]


@pytest.mark.parametrize(
    "name, data",
    [
        (
            "claude-code.jsonl",
            [_claude_row("user", "<system-reminder>\nchrome\n</system-reminder>")],
        ),
        ("gemini.jsonl", [{"type": "session_metadata", "sessionId": "s1"}]),
        ("pi.jsonl", [{"type": "session", "version": 3, "id": "s1"}]),
        ("claude-ai.json", [{"uuid": "c1", "name": "", "chat_messages": []}]),
        ("continue.json", {"sessionId": "s1", "title": "New Session", "history": []}),
    ],
)
def test_known_chat_without_text_has_nothing_to_file(tmp_path, name, data):
    source = _write(tmp_path / name, data)
    assert normalize_conversations(str(source)) == []
    assert normalize(str(source)) == ""


@pytest.mark.parametrize(
    "name, data",
    [
        # One item that any program could have written.
        ("log.jsonl", [{"type": "user", "message": {"role": "user", "content": "x"}}]),
        ("list.json", [{"role": "user", "content": "x"}]),
        ("messages.json", {"messages": [{"role": "user", "content": "x"}], "note": "keep"}),
        ("history.json", {"history": [{"role": "user", "content": "x"}], "note": "keep"}),
        ("event.json", [{"type": "message", "user": "U1", "text": "x"}]),
        # Known formats holding text their parser does not read.
        (
            "qwen-code.jsonl",
            [
                {
                    "type": role,
                    "sessionId": "s1",
                    "message": {"role": role, "parts": [{"text": text}]},
                }
                for role, text in (("user", QUESTION), ("assistant", ANSWER))
            ],
        ),
        (
            "gemini.jsonl",
            [{"type": "session_metadata"}, {"type": "user", "content": "plain string"}],
        ),
        (
            "continue.json",
            {
                "sessionId": "s1",
                "history": [{"content_v2": QUESTION, "contextItems": []}],
            },
        ),
        (
            "claude-ai.json",
            [
                {
                    "chat_messages": [
                        {
                            "sender": "human",
                            "text": "",
                            "attachments": [{"extracted_content": QUESTION}],
                        }
                    ]
                }
            ],
        ),
        # Without a usable current_node, one branch must not stand for the tree.
        (
            "chatgpt.json",
            _chatgpt(
                {
                    "dead-end": ("root", [], "user", "a draft"),
                    "u1": ("root", ["a1"], "user", QUESTION),
                    "a1": ("u1", [], "assistant", ANSWER),
                }
            ),
        ),
    ],
)
def test_json_that_is_not_clearly_a_readable_chat_is_kept_whole(tmp_path, name, data):
    source = _write(tmp_path / name, data)
    assert normalize_conversations(str(source)) == [source.read_text(encoding="utf-8")]


def _chatgpt_with_reply(content, role="assistant"):
    session = _chatgpt(
        {"u1": ("root", ["a1"], "user", QUESTION), "a1": ("u1", [], role, "")}, current_node="a1"
    )
    session["mapping"]["a1"]["message"]["content"] = content
    return session


CLAUDE_PROMPT = _claude_row("user", QUESTION)
SLACK_PROMPT = {"type": "message", "user": "U1", "text": QUESTION, "ts": "1764547200.000100"}
CLAUDE_AI_ATTACHMENT = {
    "sender": "human",
    "text": "",
    "attachments": [{"extracted_content": ANSWER}],
}


def _pi(*rows):
    return [*ONE_MESSAGE["pi.jsonl"], *rows]


def _gemini(*rows):
    return [*ONE_MESSAGE["gemini.jsonl"], *rows]


def _continue(*items, **prompt):
    history = [{"role": "user", "content": QUESTION, **prompt}, *items]
    return {"sessionId": "s1", "history": history}


# One message the parser reads next to text it does not.
PARTLY_READ = {
    "claude-code-parts.jsonl": [
        CLAUDE_PROMPT,
        {
            "type": "assistant",
            "sessionId": "s1",
            "message": {"role": "assistant", "parts": [{"text": ANSWER}]},
        },
    ],
    "claude-code-thinking.jsonl": [
        CLAUDE_PROMPT,
        _claude_row("assistant", [{"type": "thinking", "thinking": ANSWER, "signature": "x"}]),
    ],
    "claude-code-document.jsonl": [
        _claude_row(
            "user",
            [
                {"type": "text", "text": QUESTION},
                {"type": "document", "source": {"type": "text", "data": ANSWER}},
            ],
        ),
    ],
    "claude-code-tool-result.jsonl": [
        CLAUDE_PROMPT,
        _claude_row("user", [{"type": "tool_result", "tool_use_id": "x", "content": ANSWER}]),
    ],
    "gemini-string.jsonl": _gemini({"type": "gemini", "content": ANSWER}),
    "gemini-thoughts.jsonl": _gemini(
        {"type": "gemini", "content": [], "thoughts": [{"description": ANSWER}]}
    ),
    "gemini-function.jsonl": _gemini(
        {"type": "gemini", "content": [{"functionCall": {"args": {"q": ANSWER}}}]}
    ),
    "gemini-info.jsonl": _gemini({"type": "info", "content": ANSWER}),
    "gemini-preamble.jsonl": [
        {"type": "user", "content": [{"text": ANSWER}]},
        *ONE_MESSAGE["gemini.jsonl"],
    ],
    "pi-compaction.jsonl": _pi({"type": "compaction", "summary": ANSWER}),
    "pi-tool-result.jsonl": _pi(
        {
            "type": "message",
            "message": {"role": "toolResult", "content": [{"type": "text", "text": ANSWER}]},
        }
    ),
    "pi-tool-call.jsonl": _pi(
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "toolCall", "arguments": {"q": ANSWER}}],
            },
        }
    ),
    "claude-ai-same-message.json": [
        {"chat_messages": [{**CLAUDE_AI_ATTACHMENT, "text": QUESTION}]},
    ],
    "claude-ai-next-message.json": [
        {"chat_messages": [{"sender": "human", "text": QUESTION}, CLAUDE_AI_ATTACHMENT]},
    ],
    "claude-ai-tool.json": [
        {
            "chat_messages": [
                {"sender": "human", "text": QUESTION},
                {"sender": "tool", "text": ANSWER},
            ]
        },
    ],
    "claude-ai-export.json": [
        {"chat_messages": [{"sender": "human", "text": "a lone prompt"}]},
        {"chat_messages": [{**CLAUDE_AI_ATTACHMENT, "text": QUESTION}]},
    ],
    "chatgpt-code.json": _chatgpt_with_reply({"content_type": "code", "text": ANSWER}),
    "chatgpt-thoughts.json": _chatgpt_with_reply(
        {"content_type": "thoughts", "thoughts": [{"content": ANSWER}]}
    ),
    "chatgpt-tool.json": _chatgpt_with_reply(
        {"content_type": "text", "parts": [ANSWER]}, role="tool"
    ),
    "chatgpt-export.json": [_chatgpt_with_reply({"content_type": "code", "text": ANSWER})],
    "continue-content-v2.json": _continue({"role": "assistant", "content_v2": ANSWER}),
    "continue-nested.json": _continue({"message": {"role": "assistant", "content": ANSWER}}),
    "continue-context.json": _continue(contextItems=[{"content": ANSWER}]),
    "continue-system.json": _continue({"role": "system", "content": ANSWER}),
    "slack-attachment.json": [
        SLACK_PROMPT,
        {**SLACK_PROMPT, "text": "", "attachments": [{"text": ANSWER}]},
    ],
    "slack-same-message.json": [{**SLACK_PROMPT, "attachments": [{"text": ANSWER}]}],
    "slack-app-blocks.json": [
        {**SLACK_PROMPT, "blocks": [{"type": "section", "text": {"text": ANSWER}}]}
    ],
}


@pytest.mark.parametrize("name", PARTLY_READ)
def test_one_readable_message_beside_unread_text_keeps_the_file_whole(tmp_path, name):
    source = _write(tmp_path / name, PARTLY_READ[name])
    assert normalize_conversations(str(source)) == [source.read_text(encoding="utf-8")]


def test_a_damaged_line_keeps_a_one_message_session_whole(tmp_path):
    source = _write(tmp_path / "session.jsonl", [CLAUDE_PROMPT, CLAUDE_PROMPT])
    text = source.read_text(encoding="utf-8")[:-20]
    source.write_text(text, encoding="utf-8")
    assert normalize_conversations(str(source)) == [text]


def test_tool_output_alone_is_filed_whole(tmp_path):
    row = _claude_row("user", [{"type": "tool_result", "tool_use_id": "x", "content": ANSWER}])
    source = _write(tmp_path / "session.jsonl", [row])
    palace_path = str(tmp_path / "palace")
    mine_convos(str(source), palace_path, wing="test")
    assert ANSWER in "".join(_documents(palace_path))


@pytest.mark.parametrize(
    "name, partly_read, exchange",
    [
        (
            "claude-ai.json",
            PARTLY_READ["claude-ai-same-message.json"][0],
            {
                "chat_messages": [
                    {"sender": "human", "text": "Q1"},
                    {"sender": "assistant", "text": "A1"},
                ]
            },
        ),
        (
            "chatgpt.json",
            PARTLY_READ["chatgpt-code.json"],
            _chatgpt({"u1": ("root", ["a1"], "user", "Q1"), "a1": ("u1", [], "assistant", "A1")}),
        ),
    ],
)
def test_an_export_with_an_exchange_files_what_it_can_read(tmp_path, name, partly_read, exchange):
    """Such an export was always split, and dropped its one-message conversations."""
    source = _write(tmp_path / name, [partly_read, exchange])
    assert normalize_conversations(str(source)) == [f"> {QUESTION}\n", "> Q1\nA1\n"]


@pytest.mark.parametrize("convo", [{"chat_messages": None, "messages": None}, {"chat_messages": 5}])
def test_an_export_without_a_message_list_is_kept_whole(tmp_path, convo):
    source = _write(tmp_path / "claude-ai.json", [convo])
    assert normalize_conversations(str(source)) == [source.read_text(encoding="utf-8")]


def test_a_long_prompt_is_stored_in_full(tmp_path):
    prompt = "\n\n".join(f"Paragraph {n}. " + "lighthouse notes " * 30 for n in range(6)).strip()
    source = _write(tmp_path / "session.jsonl", [_claude_row("user", prompt)])
    palace_path = str(tmp_path / "palace")
    mine_convos(str(source), palace_path, wing="test")
    stored = "".join(_documents(palace_path))
    assert "sessionId" not in stored
    assert all(paragraph.strip() in stored for paragraph in prompt.split("\n\n"))


def _documents(palace_path):
    rows = palace.get_collection(palace_path).get(include=["documents", "metadatas"])
    return [d for d, m in zip(rows["documents"], rows["metadatas"]) if m["room"] != "_registry"]


def test_session_grows_from_nothing_to_one_message_to_a_reply(tmp_path, capsys):
    source = tmp_path / "session.jsonl"
    palace_path = str(tmp_path / "palace")
    prompt = _claude_row("user", QUESTION)

    _write(source, [_claude_row("user", "<system-reminder>\nchrome\n</system-reminder>")])
    mine_convos(str(source), palace_path, wing="test")
    assert "session.jsonl: no conversation text, nothing to file" in capsys.readouterr().out
    assert _documents(palace_path) == []

    _write(source, [prompt])
    mine_convos(str(source), palace_path, wing="test")
    assert _documents(palace_path) == [f"> {QUESTION}"]

    _write(source, [prompt, _claude_row("assistant", [{"type": "text", "text": ANSWER}])])
    mine_convos(str(source), palace_path, wing="test")
    assert _documents(palace_path) == [f"> {QUESTION}\n{ANSWER}"]


def test_raw_json_drawers_are_replaced_and_journaled_on_the_next_mine(tmp_path, monkeypatch):
    source = tmp_path / "session.jsonl"
    palace_path = tmp_path / "palace"
    rows = [_claude_row("user", QUESTION, cwd="/work/" + "x" * 900)]
    _write(source, rows)
    with monkeypatch.context() as patched:
        # What an older version filed for this session.
        patched.setattr("mempalace.normalize._try_normalize_json_split", lambda content: None)
        mine_convos(str(source), str(palace_path), wing="test")
    raw = _documents(str(palace_path))
    assert len(raw) > 1 and '"sessionId"' in "".join(raw)

    _write(source, rows + [{"type": "last-prompt", "sessionId": "s1", "lastPrompt": QUESTION}])
    mine_convos(str(source), str(palace_path), wing="test")

    assert _documents(str(palace_path)) == [f"> {QUESTION}"]
    journal = (palace_path / "drawer_revisions.jsonl").read_text(encoding="utf-8")
    kept = [json.loads(line) for line in journal.splitlines()]
    assert all(any(text in row.values() for row in kept) for text in raw)
