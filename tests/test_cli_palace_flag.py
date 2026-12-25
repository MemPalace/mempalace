"""The global ``--palace`` must survive subcommand parsing.

Subcommands that also accept the flag must use ``argparse.SUPPRESS`` so
their default does not overwrite an explicitly supplied global value.
"""

from __future__ import annotations

import argparse
import os

import pytest

from mempalace.cli import main


def _iter_subparsers(parser: argparse.ArgumentParser, prefix: str = ""):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                path = f"{prefix} {name}".strip()
                yield path, sub
                yield from _iter_subparsers(sub, path)


def _palace_actions(parser: argparse.ArgumentParser):
    for action in parser._actions:
        if "--palace" in getattr(action, "option_strings", ()):
            yield action


@pytest.fixture
def cli_parser(monkeypatch):
    captured = []

    def grab(self, args=None, namespace=None):
        captured.append(self)
        raise SystemExit(0)

    # Capture the real parser without dispatching a command. Restore
    # parse_args before exercising the parser in the tests below.
    with monkeypatch.context() as patch:
        patch.setattr(argparse.ArgumentParser, "parse_args", grab)
        if "PYTHONPATH" in os.environ:
            patch.setenv("PYTHONPATH", os.environ["PYTHONPATH"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0

    return captured[0]


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["init", "project"], id="init"),
        pytest.param(["mine", "project"], id="mine"),
        pytest.param(["sweep", "transcript.jsonl"], id="sweep"),
        pytest.param(["sync", "project"], id="sync"),
        pytest.param(["search", "query"], id="search"),
        pytest.param(["compress"], id="compress"),
        pytest.param(["wake-up"], id="wake-up"),
        pytest.param(["mcp"], id="mcp"),
        pytest.param(["status"], id="status"),
        pytest.param(["migrate"], id="migrate"),
        pytest.param(["repair"], id="repair"),
        pytest.param(["serve"], id="serve"),
    ],
)
@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (["--palace", "global palace"], [], "global palace"),
        ([], ["--palace", "local palace"], "local palace"),
        (["--palace", "global palace"], ["--palace", "local palace"], "local palace"),
        ([], [], None),
    ],
    ids=["before", "after", "both", "omitted"],
)
def test_palace_flag_positions(cli_parser, command, before, after, expected):
    args = cli_parser.parse_args([*before, *command, *after])
    assert args.palace == expected


def test_no_subcommand_palace_default_clobbers_global(cli_parser):
    offenders = []
    for path, sub in _iter_subparsers(cli_parser):
        for action in _palace_actions(sub):
            if action.default is None:
                offenders.append(path)
            assert action.default is argparse.SUPPRESS, (
                f"{path} --palace default {action.default!r} overwrites the global flag; "
                "use argparse.SUPPRESS"
            )
    assert offenders == []
