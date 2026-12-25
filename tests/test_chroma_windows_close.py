"""Explicit native shutdown must observe Windows sharing without deleting data."""

import contextlib
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from mempalace.backends import PalaceRef, _windows_close as closing
from mempalace.backends.base import BackendClosedError
from mempalace.backends.chroma import ChromaBackend


@pytest.mark.parametrize("code, expected", [(0, True), (2, True), (3, True), (5, False)])
def test_terminal_probe_result_does_not_wait(monkeypatch, code, expected):
    calls = []
    monkeypatch.setattr(closing, "_probe_delete_share", lambda path: calls.append(path) or code)
    monkeypatch.setattr(closing.time, "sleep", lambda _: pytest.fail("unexpected wait"))
    assert closing.wait_for_delete_share("database") is expected
    assert calls == ["database"]


def test_sharing_retry_observes_release_without_reclosing(monkeypatch):
    clock = [0.0]
    codes = iter([32, 32, 0])
    calls = []
    monkeypatch.setattr(closing, "_probe_delete_share", lambda p: calls.append(p) or next(codes))
    monkeypatch.setattr(closing.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        closing.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    assert closing.wait_for_delete_share("database", timeout=1.0)
    assert calls == ["database"] * 3
    assert clock[0] == pytest.approx(0.02)


def test_sharing_timeout_retains_first_and_last_error(monkeypatch):
    clock = [0.0]
    calls = []
    monkeypatch.setattr(closing, "_probe_delete_share", lambda p: calls.append(p) or 32)
    monkeypatch.setattr(closing.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        closing.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    with pytest.raises(closing.WindowsClosePendingError) as error:
        closing.wait_for_delete_share("database", timeout=0.025)
    assert error.value.filename == "database"
    assert error.value.first_winerror == error.value.last_winerror == 32
    assert clock[0] == pytest.approx(0.025)
    assert calls == ["database"] * 4


def test_unexpected_probe_error_is_not_retried(monkeypatch):
    failure = OSError("unexpected handle failure")

    def probe(_):
        raise failure

    monkeypatch.setattr(closing, "_probe_delete_share", probe)
    monkeypatch.setattr(closing.time, "sleep", lambda _: pytest.fail("unexpected retry"))
    with pytest.raises(OSError) as error:
        closing.wait_for_delete_share("database")
    assert error.value is failure


def test_non_windows_close_does_not_probe(monkeypatch):
    calls = []

    class Client:
        def close(self):
            calls.append("close")

    monkeypatch.setattr(closing, "_IS_WINDOWS", False)
    monkeypatch.setattr(closing, "wait_for_delete_share", lambda _: pytest.fail("Windows probe"))
    closing.close_explicit_client(Client(), "database")
    assert calls == ["close"]


@pytest.mark.parametrize("sharing_timeout", [False, True])
def test_close_only_treats_sharing_timeout_as_inconclusive(
    tmp_path, monkeypatch, caplog, sharing_timeout
):
    path = str(tmp_path)
    calls = []

    class Server:
        def __init__(self):
            self.bindings = object()

    class Client:
        _identifier = path
        _closed = False

        def __init__(self):
            self._server = Server()

        def close(self):
            calls.append("close")
            self._closed = True
            del self._server.bindings

    error = (
        closing.WindowsClosePendingError(path, 32, 32)
        if sharing_timeout
        else OSError("unexpected probe failure")
    )

    def probe(_):
        calls.append("probe")
        raise error

    client = Client()
    monkeypatch.setattr(closing, "_IS_WINDOWS", True)
    monkeypatch.setattr(closing, "wait_for_delete_share", probe)
    with caplog.at_level("DEBUG", logger=closing.__name__):
        if sharing_timeout:
            closing.close_explicit_client(client, path)
            assert "first Windows error 32, last 32; handle owner unknown" in caplog.text
        else:
            with pytest.raises(OSError) as caught:
                closing.close_explicit_client(client, path)
            assert caught.value is error
    assert calls == ["close", "probe"]
    assert client._closed and "bindings" not in vars(client._server)


def test_backend_shutdown_refuses_reentrant_client_open(tmp_path, monkeypatch):
    backend = ChromaBackend()
    outcomes = []

    class Client:
        def close(self):
            try:
                backend._client(str(tmp_path / "late"))
            except Exception as error:
                outcomes.append(type(error))
            else:
                outcomes.append("unexpected open")

    monkeypatch.setattr(
        backend, "_db_stat", lambda _: pytest.fail("closed backend must not inspect a new path")
    )
    backend._clients[str(tmp_path / "first")] = Client()
    backend.close()
    assert outcomes == [BackendClosedError]
    assert backend._closed and not backend._clients
    assert not backend._freshness and not backend._system_generation
    assert not (tmp_path / "late").exists()


def test_constructor_finishing_after_shutdown_is_closed_not_cached(tmp_path, monkeypatch):
    import chromadb

    backend = ChromaBackend()
    calls = []

    class Client:
        def close(self):
            calls.append("close")

    def construct(**kwargs):
        calls.append(kwargs["path"])
        backend.close()
        return Client()

    monkeypatch.setattr(ChromaBackend, "_prepare_palace_for_open", staticmethod(lambda _: None))
    monkeypatch.setattr(backend, "_db_stat", lambda _: (0, 0.0))
    monkeypatch.setattr(chromadb, "PersistentClient", construct)
    path = str(tmp_path / "late")
    with pytest.raises(BackendClosedError, match="closed while opening"):
        backend._client(path)
    assert calls == [path, "close"]
    assert backend._closed and not backend._clients
    assert not backend._freshness and not backend._system_generation
    assert not Path(path).exists()


def test_backend_close_drains_all_clients_after_unexpected_probe_error(tmp_path, monkeypatch):
    backend = ChromaBackend()
    paths = [str(tmp_path / name) for name in ("first", "second")]
    calls = []
    failure = OSError("unexpected probe failure")

    class Server:
        def __init__(self):
            self.bindings = object()

    class Client:
        def __init__(self, path):
            self._identifier = path
            self._server = Server()
            self._closed = False

        def close(self):
            calls.append(self._identifier)
            self._closed = True
            del self._server.bindings

    clients = [Client(path) for path in paths]
    backend._clients.update(zip(paths, clients))
    backend._freshness.update(dict.fromkeys(paths, (1, 1.0)))
    backend._system_generation.update(dict.fromkeys(paths, 1))

    def probe(path):
        if Path(path).parent == Path(paths[0]):
            raise failure
        return True

    monkeypatch.setattr(closing, "_IS_WINDOWS", True)
    monkeypatch.setattr(closing, "wait_for_delete_share", probe)
    with pytest.raises(OSError) as caught:
        backend.close()
    assert caught.value is failure
    assert calls == paths
    assert all(client._closed and "bindings" not in vars(client._server) for client in clients)
    assert backend._closed and not backend._clients
    assert not backend._freshness and not backend._system_generation


@contextlib.contextmanager
def _deny_delete(path):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = create(str(path), 0x80000000, 0x3, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value, ctypes.WinError(ctypes.get_last_error())

    def release():
        nonlocal handle
        if handle is not None:
            assert close(handle), ctypes.WinError(ctypes.get_last_error())
            handle = None

    try:
        yield release
    finally:
        release()


windows = pytest.mark.skipif(os.name != "nt", reason="requires Windows native file sharing")


@windows
def test_real_delete_share_probe_preserves_file_and_observes_release(tmp_path):
    path = tmp_path / "file"
    content = b"this file must not be deleted or changed"
    path.write_bytes(content)
    with _deny_delete(path):
        assert closing._probe_delete_share(path) == 32
        with pytest.raises(closing.WindowsClosePendingError):
            closing.wait_for_delete_share(path, timeout=0)
        assert path.read_bytes() == content
    assert closing._probe_delete_share(path) == 0
    assert closing.wait_for_delete_share(path)
    assert path.read_bytes() == content


@windows
def test_real_wait_finishes_after_holder_releases(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_bytes(b"preserved")
    blocked = threading.Event()
    finished = threading.Event()
    result = []
    real_probe = closing._probe_delete_share

    def probe(p):
        code = real_probe(p)
        if code == 32:
            blocked.set()
        return code

    def wait():
        try:
            result.append(closing.wait_for_delete_share(path))
        except BaseException as exc:
            result.append(exc)
        finally:
            finished.set()

    monkeypatch.setattr(closing, "_probe_delete_share", probe)
    with _deny_delete(path) as release:
        worker = threading.Thread(target=wait)
        worker.start()
        try:
            assert blocked.wait(2)
            assert not finished.is_set()
            release()
        finally:
            release()
            worker.join(6)
    assert not worker.is_alive()
    assert result == [True]
    assert path.read_bytes() == b"preserved"


def _collection(backend, path):
    ref = PalaceRef(id=str(path), local_path=str(path))
    collection = backend.get_collection(
        palace=ref,
        collection_name="mempalace_drawers",
        create=True,
        options={"caller_vectors": True},
    )
    return ref, collection


@windows
def test_closing_one_shared_client_keeps_survivor_usable(tmp_path, monkeypatch):
    first, second = ChromaBackend(), ChromaBackend()
    ref, one = _collection(first, tmp_path / "palace")
    _, two = _collection(second, tmp_path / "palace")
    one.add(ids=["first"], documents=["first"], embeddings=[[1.0, 0.0]])
    assert first._clients[ref.local_path]._server is second._clients[ref.local_path]._server
    original_wait = closing.wait_for_delete_share
    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                closing,
                "wait_for_delete_share",
                lambda _: pytest.fail("must not wait for a surviving client"),
            )
            first.close_palace(ref)
        two.add(ids=["second"], documents=["second"], embeddings=[[0.0, 1.0]])
        assert set(two.get().ids) == {"first", "second"}
        second.close_palace(ref)
        assert original_wait(Path(ref.local_path) / "chroma.sqlite3")
    finally:
        first.close()
        second.close()


@windows
@pytest.mark.parametrize("close_all", [False, True])
def test_explicit_close_reports_busy_and_finishes_other_clients(
    tmp_path, monkeypatch, caplog, close_all
):
    backend = ChromaBackend()
    ref, collection = _collection(backend, tmp_path / "palace")
    collection.add(ids=["kept"], documents=["original"], embeddings=[[1.0, 0.0]])
    other, other_collection = _collection(backend, tmp_path / "other")
    other_collection.add(ids=["other"], documents=["other"], embeddings=[[0.0, 1.0]])
    client = backend._clients[ref.local_path]
    other_client = backend._clients[other.local_path]
    close_calls = []
    real_close = client.close

    def close_once():
        close_calls.append("close")
        return real_close()

    monkeypatch.setattr(client, "close", close_once)
    real_wait = closing.wait_for_delete_share

    def no_wait_for_controlled_holder(path):
        return real_wait(path, timeout=0 if Path(path).parent == Path(ref.local_path) else 5)

    path = Path(ref.local_path) / "chroma.sqlite3"
    with _deny_delete(path), monkeypatch.context() as patch:
        patch.setattr(closing, "wait_for_delete_share", no_wait_for_controlled_holder)
        # The strict observer still reports the real held handle. Routine
        # shutdown must not claim this unrelated owner is a failed native close.
        with pytest.raises(closing.WindowsClosePendingError):
            real_wait(path, timeout=0)
        with caplog.at_level("DEBUG", logger=closing.__name__):
            backend.close() if close_all else backend.close_palace(ref)
        assert "first Windows error 32, last 32; handle owner unknown" in caplog.text
        assert close_calls == ["close"]
        assert client._closed and "bindings" not in vars(client._server)
        assert ref.local_path not in backend._clients
        assert ref.local_path not in backend._freshness
        assert ref.local_path not in backend._system_generation
        if close_all:
            assert other_client._closed and not backend._clients
        else:
            assert other_collection.count() == 1
    assert real_wait(path)
    backend.close()
    fresh = ChromaBackend()
    try:
        _, reopened = _collection(fresh, Path(ref.local_path))
        assert reopened.get(ids=["kept"]).documents == ["original"]
        assert close_calls == ["close"]
    finally:
        fresh.close()


@windows
@pytest.mark.parametrize("close_all", [False, True])
def test_independent_sqlite_connection_survives_backend_close(tmp_path, monkeypatch, close_all):
    backend = ChromaBackend()
    ref, collection = _collection(backend, tmp_path / "palace")
    collection.add(ids=["kept"], documents=["original"], embeddings=[[1.0, 0.0]])
    path = Path(ref.local_path) / "chroma.sqlite3"
    real_wait = closing.wait_for_delete_share
    try:
        with contextlib.closing(sqlite3.connect(path)) as connection:
            # Like the recovery fixtures, leaving the transaction context
            # commits but does not close the independent connection.
            with connection:
                assert connection.execute("SELECT count(*) FROM collections").fetchone()[0] == 1
                connection.execute("CREATE TEMP TABLE independent_owner (value INTEGER)")
                connection.execute("INSERT INTO independent_owner VALUES (1)")
            assert closing._probe_delete_share(path) == 32
            with monkeypatch.context() as patch:
                patch.setattr(closing, "wait_for_delete_share", lambda p: real_wait(p, timeout=0))
                backend.close() if close_all else backend.close_palace(ref)
            connection.execute("INSERT INTO independent_owner VALUES (2)")
            assert connection.execute(
                "SELECT value FROM independent_owner ORDER BY value"
            ).fetchall() == [(1,), (2,)]
            assert connection.execute("SELECT count(*) FROM embeddings").fetchone()[0] == 1
            assert closing._probe_delete_share(path) == 32
        assert real_wait(path)
    finally:
        backend.close()
    fresh = ChromaBackend()
    try:
        _, reopened = _collection(fresh, Path(ref.local_path))
        assert reopened.get(ids=["kept"]).documents == ["original"]
    finally:
        fresh.close()
