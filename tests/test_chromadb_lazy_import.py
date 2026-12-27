"""A server that never uses the chroma backend should not pay for importing chromadb."""

import json
import os
import subprocess
import sys
import textwrap

import pytest

from mempalace._chroma_errors import not_found_errors


def test_importing_the_mcp_server_does_not_import_chromadb():
    code = textwrap.dedent(
        """
        import sys
        import mempalace.mcp_server, mempalace.repair
        assert "chromadb" not in sys.modules, "chromadb was imported at server import"
        """
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-800:]


def test_not_found_errors_follows_chromadb():
    assert isinstance(not_found_errors(), tuple)
    import chromadb.errors

    assert not_found_errors() == (chromadb.errors.NotFoundError,)


# Runs one stdio server with an import hook that writes to fd 1 (not to
# sys.stdout) while chromadb is being imported, the way a C library would.
_NOISY_SERVER = textwrap.dedent(
    """
    import importlib, os, sys

    class Noisy:
        def find_spec(self, name, path=None, target=None):
            if name == "chromadb":
                sys.meta_path.remove(self)
                os.write(1, b"NOISE FROM CHROMADB\\n")
            return None

    sys.meta_path.insert(0, Noisy())
    module = sys.argv.pop(1)
    importlib.import_module(module).main()
    """
)


_DRAWER = {"wing": "w", "room": "r", "content": "hello"}


# The default embedder, minilm, is a chromadb class, so a sqlite_exact palace
# needs chromadb too unless it embeds with something else. Each server gets a
# write, which embeds: a status call alone would not reach that import. The dead
# proxy and API address make the embedding itself fail without any network use.
@pytest.mark.parametrize(
    "backend, model, loads_chromadb",
    [
        ("chroma", "minilm", True),
        ("sqlite_exact", "minilm", True),
        ("sqlite_exact", "openai-compat", False),
    ],
)
@pytest.mark.parametrize(
    "module, tool, arguments",
    [
        ("mempalace.mcp_server", "mempalace_add_drawer", _DRAWER),
        ("mempalace.mcp_proxy", "mempalace_add_drawer", _DRAWER),
        ("mempalace.mcp_light_server", "palace_exec", {"action": "add_drawer", "params": _DRAWER}),
    ],
)
def test_chromadb_import_output_never_reaches_the_protocol(
    tmp_path, module, tool, arguments, backend, model, loads_chromadb
):
    home = tmp_path / "home"
    palace = tmp_path / "palace"
    home.mkdir()
    palace.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEMPALACE_")}
    env.update(HOME=str(home), USERPROFILE=str(home), MEMPALACE_BACKEND=backend)
    env.update(MEMPALACE_EMBEDDING_MODEL=model, MEMPALACE_EMBEDDING_API_MODEL="m")
    env.update(MEMPALACE_EMBEDDING_API_URL="http://127.0.0.1:9/v1")
    env.update(HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9")
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    ]
    done = subprocess.run(
        [sys.executable, "-c", _NOISY_SERVER, module, "--palace", str(palace)],
        input="".join(json.dumps(request) + "\n" for request in requests),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=os.getcwd(),
        timeout=120,
    )
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2], done.stderr[-800:]
    assert ("NOISE FROM CHROMADB" in done.stderr) is loads_chromadb
