"""Credential selection and safe retry for local clients of a palace Hub."""

import http.client
import urllib.error

import pytest

from mempalace import server_registry
from mempalace.hub_client import HubClient
from tests._hub_fakes import ProvingHub


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.delenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", raising=False)
    return tmp_path


def _write_palace_token(palace: str, token: str) -> None:
    path = server_registry.server_token_path(palace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token, encoding="utf-8")


def test_palace_token_precedes_distinct_process_token(isolated_home, monkeypatch):
    palace = str(isolated_home / "palace")
    _write_palace_token(palace, "palace-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "process-token")

    assert server_registry.load_server_tokens(palace) == (
        "palace-token",
        "process-token",
    )


def test_process_token_is_fallback_without_palace_token(isolated_home, monkeypatch):
    palace = str(isolated_home / "palace")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "process-token")

    assert server_registry.load_server_tokens(palace) == ("process-token",)


def test_process_token_can_come_from_a_token_file(isolated_home, monkeypatch):
    palace = str(isolated_home / "palace")
    _write_palace_token(palace, "palace-token")
    token_file = isolated_home / "token"
    token_file.write_text("file-token\n", encoding="utf-8")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(token_file))

    assert server_registry.load_server_tokens(palace) == ("palace-token", "file-token")


def test_bad_process_token_file_keeps_the_palace_token(isolated_home, monkeypatch, caplog):
    palace = str(isolated_home / "palace")
    _write_palace_token(palace, "palace-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN_FILE", str(isolated_home / "missing"))

    with caplog.at_level("WARNING", logger="mempalace.server_registry"):
        assert server_registry.load_server_tokens(palace) == ("palace-token",)
    assert "MEMPALACE_MCP_HTTP_TOKEN_FILE" in caplog.text


def test_duplicate_tokens_are_attempted_once(isolated_home, monkeypatch):
    palace = str(isolated_home / "palace")
    _write_palace_token(palace, "same-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "same-token")

    assert server_registry.load_server_tokens(palace) == ("same-token",)


def test_no_local_credentials_returns_empty_candidates(isolated_home):
    palace = str(isolated_home / "palace")

    assert server_registry.load_server_tokens(palace) == ()


def test_hub_retries_the_second_token_only_after_401(isolated_home, monkeypatch):
    palace = str(isolated_home / "palace")
    _write_palace_token(palace, "stale-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "current-token")

    def answer(token, body):
        return (401, b"") if token == "Bearer stale-token" else (200, b'{"ok": true}')

    hub = ProvingHub(answer)
    try:
        assert HubClient(palace, hub.info()).post({}, timeout=5) == {"ok": True}
    finally:
        hub.stop()
    assert hub.tokens == ["Bearer stale-token", "Bearer current-token"]


def test_hub_does_not_retry_a_non_401_failure(isolated_home, monkeypatch):
    palace = str(isolated_home / "palace")
    _write_palace_token(palace, "first-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "second-token")
    hub = ProvingHub(lambda token, body: (500, b"boom"))
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            HubClient(palace, hub.info()).post({}, timeout=5)
    finally:
        hub.stop()
    assert exc.value.code == 500
    assert hub.tokens == ["Bearer first-token"]


def test_hub_does_not_retry_a_transport_failure(isolated_home, monkeypatch):
    """The connection drops after the request was sent: never replayed."""
    palace = str(isolated_home / "palace")
    _write_palace_token(palace, "first-token")
    monkeypatch.setenv("MEMPALACE_MCP_HTTP_TOKEN", "second-token")
    seen = []

    def drop(token, body):
        seen.append(token)
        raise ConnectionResetError("dropped")

    hub = ProvingHub(drop)
    try:
        with pytest.raises((OSError, http.client.HTTPException)):
            HubClient(palace, hub.info()).post({}, timeout=5)
    finally:
        hub.stop()
    assert seen == ["Bearer first-token"]
