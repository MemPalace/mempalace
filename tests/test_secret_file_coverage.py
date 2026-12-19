"""Every credential accepts ``<NAME>_FILE`` at the place MemPalace reads it.

``read_secret_env`` itself is covered in ``test_secret_env.py``; these tests
check that each credential in ``SECRET_ENV_VARS`` actually goes through it,
that no read site bypasses it, and that sync peers can keep their token out of
``peers.json``.
"""

import json
import re
from pathlib import Path

import pytest

import mempalace
from mempalace.closet_llm import LLMConfig
from mempalace.config import MempalaceConfig
from mempalace.hub_client import SEARCH_OVERRIDE_ENV_VARS
from mempalace.llm_client import AnthropicProvider, OpenAICompatProvider
from mempalace.secret_env import SECRET_ENV_VARS, SecretEnvError, read_secret_env, secret_file_env
from mempalace.transport import load_peers, peer_token

SECRET = "from-file-7a1c"

# How each credential is read in practice. A new entry in SECRET_ENV_VARS
# without a reader here fails test_every_secret_has_a_reader.
READERS = {
    "MEMPALACE_MCP_HTTP_TOKEN": lambda: read_secret_env("MEMPALACE_MCP_HTTP_TOKEN"),
    "MEMPALACE_QDRANT_API_KEY": lambda: MempalaceConfig().qdrant_api_key,
    "MEMPALACE_MILVUS_TOKEN": lambda: MempalaceConfig().milvus_token,
    "MEMPALACE_PGVECTOR_DSN": lambda: MempalaceConfig().pgvector_dsn,
    "MEMPALACE_EMBEDDING_API_KEY": lambda: MempalaceConfig().embedding_api_key,
    "MEMPALACE_LLM_KEY": lambda: LLMConfig().key,
    "OPENAI_API_KEY": lambda: (
        OpenAICompatProvider(model="m", endpoint="http://127.0.0.1:9").api_key
    ),
    "ANTHROPIC_API_KEY": lambda: AnthropicProvider(model="m").api_key,
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(secret_file_env(name), raising=False)


def _secret_file(tmp_path, value=SECRET):
    path = tmp_path / "secret"
    path.write_text(value + "\n", encoding="utf-8")
    return path


def test_every_secret_has_a_reader():
    assert set(READERS) == set(SECRET_ENV_VARS)


@pytest.mark.parametrize("name", SECRET_ENV_VARS)
def test_file_is_read_where_the_secret_is_used(name, monkeypatch, tmp_path):
    monkeypatch.setenv(secret_file_env(name), str(_secret_file(tmp_path)))
    assert READERS[name]() == SECRET


@pytest.mark.parametrize("name", SECRET_ENV_VARS)
def test_env_value_still_works(name, monkeypatch):
    monkeypatch.setenv(name, SECRET)
    assert READERS[name]() == SECRET


@pytest.mark.parametrize("name", SECRET_ENV_VARS)
def test_both_set_is_refused_where_the_secret_is_used(name, monkeypatch, tmp_path):
    monkeypatch.setenv(name, "from-env")
    monkeypatch.setenv(secret_file_env(name), str(_secret_file(tmp_path)))
    with pytest.raises(SecretEnvError, match="set only one"):
        READERS[name]()


def test_pgvector_dsn_file_is_not_replaced_by_the_default(monkeypatch, tmp_path):
    dsn = "postgresql://mp:pw@db.internal:5432/mempalace"
    monkeypatch.setenv("MEMPALACE_PGVECTOR_DSN_FILE", str(_secret_file(tmp_path, dsn)))
    assert MempalaceConfig().pgvector_dsn == dsn


def test_no_read_site_bypasses_read_secret_env():
    """A plain ``os.environ`` read of a credential would ignore its ``_FILE``."""
    names = "|".join(re.escape(n) for n in SECRET_ENV_VARS)
    pattern = re.compile(rf"""environ(?:\.get\(|\[)\s*["']({names})["']""")
    package = Path(mempalace.__file__).parent
    offenders = [
        f"{path.relative_to(package)}: {m.group(1)}"
        for path in package.rglob("*.py")
        for m in pattern.finditer(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


@pytest.mark.parametrize(
    "name", ["MEMPALACE_EMBEDDING_API_KEY", "MEMPALACE_MILVUS_TOKEN", "MEMPALACE_PGVECTOR_DSN"]
)
def test_a_file_setting_keeps_search_local_like_the_env_var(name):
    assert name in SEARCH_OVERRIDE_ENV_VARS
    assert secret_file_env(name) in SEARCH_OVERRIDE_ENV_VARS


def _write_peers(tmp_path, peer):
    (tmp_path / "peers.json").write_text(json.dumps({"peers": [peer]}), encoding="utf-8")


def test_peer_token_file_keeps_the_token_out_of_peers_json(tmp_path):
    _write_peers(
        tmp_path, {"url": "https://peer.invalid", "token_file": str(_secret_file(tmp_path))}
    )
    (peer,) = load_peers(str(tmp_path))
    assert "token" not in peer
    assert peer_token(peer) == SECRET


def test_peer_inline_token_still_works(tmp_path):
    _write_peers(tmp_path, {"url": "https://peer.invalid", "token": SECRET})
    (peer,) = load_peers(str(tmp_path))
    assert peer_token(peer) == SECRET


def test_peer_with_token_and_token_file_is_refused(tmp_path):
    peer = {"url": "https://peer.invalid", "token": "x", "token_file": str(_secret_file(tmp_path))}
    _write_peers(tmp_path, peer)
    with pytest.raises(ValueError, match="both 'token' and 'token_file'"):
        load_peers(str(tmp_path))


def test_peer_token_file_errors_never_quote_the_file(tmp_path):
    empty = tmp_path / "empty"
    empty.write_text("\n", encoding="utf-8")
    with pytest.raises(SecretEnvError, match="token_file=.* is empty"):
        peer_token({"url": "https://peer.invalid", "token_file": str(empty)})
    with pytest.raises(SecretEnvError, match="could not be read"):
        peer_token({"url": "https://peer.invalid", "token_file": str(tmp_path / "missing")})


def test_relative_token_file_resolves_next_to_peers_json(tmp_path, monkeypatch):
    (tmp_path / "peer.token").write_text(SECRET + "\n", encoding="utf-8")
    _write_peers(tmp_path, {"url": "https://peer.invalid", "token_file": "peer.token"})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    (peer,) = load_peers(str(tmp_path))
    assert peer_token(peer) == SECRET


def test_sync_sends_the_token_from_token_file(tmp_path, monkeypatch):
    """Every sync round reads the peer's token_file, not just Transport.request."""
    from mempalace import logsync

    _write_peers(
        tmp_path, {"url": "https://peer.invalid", "token_file": str(_secret_file(tmp_path))}
    )
    sent = []

    def fake_sync(ls, url, token):
        sent.append((url, token))
        return {"peer_url": url}

    monkeypatch.setattr(logsync, "sync_with_peer", fake_sync)
    results = logsync.sync_all(None, str(tmp_path))
    assert sent == [("https://peer.invalid", SECRET)]
    assert "error" not in results[0]


def test_sync_reports_an_unreadable_token_file_and_goes_on(tmp_path, monkeypatch):
    from mempalace import logsync

    (tmp_path / "peers.json").write_text(
        json.dumps(
            {
                "peers": [
                    {"url": "https://a.invalid", "token_file": str(tmp_path / "missing")},
                    {"url": "https://b.invalid", "token": SECRET},
                ]
            }
        ),
        encoding="utf-8",
    )
    sent = []
    monkeypatch.setattr(
        logsync, "sync_with_peer", lambda ls, url, token: sent.append((url, token)) or {}
    )
    results = logsync.sync_all(None, str(tmp_path))
    assert sent == [("https://b.invalid", SECRET)]
    assert "could not be read" in results[0]["error"]
    assert SECRET not in results[0]["error"]


def test_mine_refuses_every_configured_credential_file(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mempalace import mine_scope

    palace = tmp_path / "palace"
    palace.mkdir()
    cfg = SimpleNamespace(palace_path=str(palace), config_dir=str(tmp_path / "config"))
    for name in SECRET_ENV_VARS:
        secret = tmp_path / f"{name.lower()}.txt"
        secret.write_text("s\n", encoding="utf-8")
        monkeypatch.setenv(secret_file_env(name), str(secret))
        assert "credential file" in mine_scope.mine_source_refusal(str(secret), cfg), name
    peer_secret = tmp_path / "keys" / "peer.token"
    peer_secret.parent.mkdir()
    peer_secret.write_text("s\n", encoding="utf-8")
    _write_peers(palace, {"url": "https://peer.invalid", "token_file": str(peer_secret)})
    assert "credential file" in mine_scope.mine_source_refusal(str(peer_secret), cfg)
    assert "credential file" in mine_scope.mine_source_refusal(str(peer_secret.parent), cfg)


def test_one_bad_peer_does_not_hide_the_others_token_files(tmp_path):
    """sync refuses a peers.json with one bad entry; the mine guard must not."""
    from types import SimpleNamespace

    from mempalace import mine_scope

    palace = tmp_path / "palace"
    palace.mkdir()
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "a.token").write_text("s\n", encoding="utf-8")
    (palace / "peers.json").write_text(
        json.dumps(
            {
                "peers": [
                    {"url": "https://a.invalid", "token_file": str(keys / "a.token")},
                    {"url": "https://b.invalid", "token": "x", "token_file": "b.token"},
                    {"token_file": "c.token"},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_peers(str(palace))
    cfg = SimpleNamespace(palace_path=str(palace), config_dir=str(tmp_path / "config"))
    assert "credential file" in mine_scope.mine_source_refusal(str(keys), cfg)
    assert "credential file" in mine_scope.mine_source_refusal(str(keys / "a.token"), cfg)


def test_a_rebuild_carries_a_peer_token_file_kept_in_the_palace(tmp_path):
    from mempalace import repair

    src = tmp_path / "palace"
    (src / "keys").mkdir(parents=True)
    (src / "keys" / "desktop.token").write_text(SECRET + "\n", encoding="utf-8")
    outside = tmp_path / "outside.token"
    outside.write_text(SECRET + "\n", encoding="utf-8")
    (src / "peers.json").write_text(
        json.dumps(
            {
                "peers": [
                    {"url": "https://a.invalid", "token_file": "keys/desktop.token"},
                    {"url": "https://b.invalid", "token_file": str(outside)},
                ]
            }
        ),
        encoding="utf-8",
    )
    dest = tmp_path / "rebuilt"
    repair._preserve_logstream_and_replica(str(src), str(dest))

    a, b = load_peers(str(dest))
    assert peer_token(a) == SECRET
    assert peer_token(b) == SECRET  # still read from where it always was
    assert not (dest / "outside.token").exists()
