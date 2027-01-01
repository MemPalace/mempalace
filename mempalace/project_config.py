"""Project config file resolution, shared by the miner and ``mempalace init``.

Kept free of heavy imports: ``room_detector_local`` uses it at import time,
and the miner pulls in the storage backends.
"""

import sys
from pathlib import Path
from typing import Optional

# Project config filenames, in resolution order. The first regular
# file wins; ``mempal.*`` is the legacy name. ``mempalace init`` writes the
# first one when none exists.
PROJECT_CONFIG_FILENAMES = (
    "mempalace.yaml",
    "mempalace.yml",
    "mempal.yaml",
    "mempal.yml",
)

# The confirmed-entities record ``mempalace init`` writes beside the config.
ENTITIES_FILENAME = "entities.json"

# Every file MemPalace itself writes into a project. The miner never files
# them, entity and corpus-origin detection never sample them, and
# ``mempalace init`` keeps them out of git.
MEMPALACE_PROJECT_FILES = PROJECT_CONFIG_FILENAMES + (ENTITIES_FILENAME,)


def _configs_in(directory: Path) -> list:
    return [directory / name for name in PROJECT_CONFIG_FILENAMES if (directory / name).is_file()]


def find_project_config(project_dir) -> Optional[Path]:
    """Return the project config file for ``project_dir``, or None.

    Checks :data:`PROJECT_CONFIG_FILENAMES` in order. ``is_file()`` rather
    than ``exists()``: the latter is true for a FIFO, and opening one would
    block in the kernel until a writer appears, so a config that is not a
    regular file is treated as absent. When more than one candidate exists,
    the first one is used and the rest are named on stderr so the shadowed
    file does not go silently unread.
    """
    resolved_project_dir = Path(project_dir).expanduser().resolve()
    found = _configs_in(resolved_project_dir)
    if not found:
        return None
    if len(found) > 1:
        ignored = ", ".join(p.name for p in found[1:])
        print(
            f"  Multiple project configs in {resolved_project_dir}: using "
            f"{found[0].name}, ignoring {ignored}.",
            file=sys.stderr,
        )
    return found[0]


def enclosing_config_dir(folder: Path) -> Path:
    """The nearest directory with a project config, from ``folder`` (resolved) up, or ``folder``.

    The search ends at the root of the checkout ``folder`` is in: a config above that is another
    project's. In no checkout it ends below the home directory, where a config would speak for
    every project, and outside the home directory only ``folder`` itself is looked at.
    """
    home = Path.home().resolve()
    searched = []
    for directory in (folder, *folder.parents):
        if directory == home:
            break
        searched.append(directory)
        if (directory / ".git").exists():
            break
    else:
        searched = [folder]
    for directory in searched:
        if _configs_in(directory):
            return directory
    return folder
