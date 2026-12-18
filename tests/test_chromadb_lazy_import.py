"""A server that never uses the chroma backend should not pay for importing chromadb."""

import subprocess
import sys
import textwrap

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
