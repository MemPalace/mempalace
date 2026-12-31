"""Structural pyvenv.cfg validation and incomplete-layout regression tests."""

from pathlib import Path

import pytest

from mempalace import format_miner, miner


def put(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def scanned(root, kind):
    paths = (
        miner.scan_project(str(root), respect_gitignore=False)
        if kind == "project"
        else format_miner.scan_formats(root)
    )
    return {p.relative_to(root).as_posix() for p in paths}


@pytest.mark.parametrize("kind", ["project", "format"])
@pytest.mark.parametrize(
    "marker",
    [
        b"# inert fixture\n",
        b"",
        b"home = \n",
        b"homepage = /example\n",
        b"\xff\xfeinvalid",
        b"home = \x00\n",
        b"home = /template/python\n",
    ],
)
def test_inert_config_preserves_authored_library(tmp_path, kind, marker):
    suffix = "md" if kind == "project" else "pdf"
    put(tmp_path / "fixture/pyvenv.cfg", marker)
    put(tmp_path / f"fixture/notes.{suffix}", "authored notes\n" * 20)
    put(tmp_path / f"fixture/lib/architecture.{suffix}", "authored library\n" * 20)
    found = scanned(tmp_path, kind)
    assert found == {f"fixture/notes.{suffix}", f"fixture/lib/architecture.{suffix}"}


@pytest.mark.parametrize("kind", ["project", "format"])
@pytest.mark.parametrize(
    "home", ["/not-installed-here/python", r"C:\Python312", "\ufeff  home = /python  "]
)
def test_real_config_still_prunes_environment_internals(tmp_path, kind, home):
    suffix = "md" if kind == "project" else "pdf"
    config = home if home.startswith("\ufeff") else "home = " + home
    put(tmp_path / "app/pyvenv.cfg", config + "\ninclude-system-site-packages = false\n")
    put(tmp_path / "app/bin/python", "synthetic interpreter marker, never executed\n")
    put(tmp_path / f"app/authored.{suffix}", "authored\n" * 20)
    put(tmp_path / f"app/lib/python3.12/site-packages/vendor.{suffix}", "vendor\n" * 20)
    assert scanned(tmp_path, kind) == {f"app/authored.{suffix}"}


def test_unreadable_config_is_not_environment_evidence(tmp_path, monkeypatch):
    marker = tmp_path / "pyvenv.cfg"
    put(marker, "home = /python\n")
    original = Path.open

    def denied(path, *args, **kwargs):
        if path == marker:
            raise PermissionError("synthetic unreadable marker")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)
    assert not miner._is_python_environment(tmp_path)


def test_legacy_layout_still_counts_with_inert_config(tmp_path):
    put(tmp_path / "pyvenv.cfg", "# unrelated fixture\n")
    put(tmp_path / "bin/activate", "# activate\n")
    (tmp_path / "lib/python2.7/site-packages").mkdir(parents=True)
    assert miner._is_python_environment(tmp_path)


@pytest.mark.parametrize(
    "interpreter,packages",
    [("Scripts/python.exe", "Lib/site-packages"), ("bin/pypy3", "lib64/python3.12/site-packages")],
)
def test_modern_platform_layout_markers(tmp_path, interpreter, packages):
    put(tmp_path / "pyvenv.cfg", "home = /synthetic/python\n")
    put(tmp_path / interpreter, "synthetic marker, never executed\n")
    (tmp_path / packages).mkdir(parents=True)
    assert miner._is_python_environment(tmp_path)


@pytest.mark.parametrize("kind", ["project", "format"])
@pytest.mark.parametrize("half", ["interpreter", "packages"])
def test_config_plus_only_half_environment_remains_visible(tmp_path, kind, half):
    suffix = "md" if kind == "project" else "pdf"
    put(tmp_path / "fixture/pyvenv.cfg", "home = /template/python\n")
    put(tmp_path / f"fixture/lib/architecture.{suffix}", "authored library\n" * 20)
    if half == "interpreter":
        put(tmp_path / "fixture/bin/python", "synthetic marker\n")
    else:
        (tmp_path / "fixture/lib/python3.12/site-packages").mkdir(parents=True)
    assert f"fixture/lib/architecture.{suffix}" in scanned(tmp_path, kind)


@pytest.mark.parametrize("kind", ["project", "format"])
def test_ambiguous_inplace_package_data_stays_visible(tmp_path, kind):
    # This patch does not invent ownership for share/etc/local in mixed roots.
    suffix = "md" if kind == "project" else "pdf"
    put(tmp_path / "app/pyvenv.cfg", "home = /python\n")
    put(tmp_path / "app/bin/python", "synthetic interpreter marker, never executed\n")
    (tmp_path / "app/lib/python3.12/site-packages").mkdir(parents=True)
    put(tmp_path / f"app/authored.{suffix}", "authored\n" * 20)
    expected = {f"app/authored.{suffix}"}
    for sub in ["share/doc", "etc/package", "local/lib/python3.12/site-packages"]:
        relative = f"app/{sub}/unclassified.{suffix}"
        put(tmp_path / relative, "unknown ownership\n" * 20)
        expected.add(relative)
    assert scanned(tmp_path, kind) == expected
