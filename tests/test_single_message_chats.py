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
