"""Pick the wing a project files into, from its name and what the caller knows.

Read-only and free of I/O: the caller supplies the hints and the palace's wing
names, and nothing here creates a wing or moves a drawer. The rules for which
spellings name the same project stay in ``config.wing_aliases``.
"""

from collections.abc import Iterable
from typing import Optional, Union

from .config import canonical_wing, normalize_wing_name, wing_aliases

MAX_PROJECT_ALIASES = 32


def _project_slug(name: str) -> str:
    """The slug that identifies a project, without the old ``wing_`` prefix."""
    return normalize_wing_name(name).removeprefix("wing_")


def _checked_hint(value, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    if "/" in value or "\\" in value:
        raise ValueError(f"{field_name} must be a name, not a path")
    if not _project_slug(value):
        raise ValueError(f"{field_name} must contain a letter or a digit")
    return value.strip()


def _preferred_spelling(slug: str, stored: list) -> str:
    """The name to pass on for a project stored under ``stored``.

    Writes canonicalize their wing, so only a canonical name lands in the wing
    it names. ``wing_<slug>`` is reused when it is the only canonical one.
    A slug such as ``_demo`` is not a valid wing alone, so it keeps the prefix.
    """
    prefixed = f"wing_{slug}"
    if normalize_wing_name(slug) != slug:
        return prefixed
    return prefixed if slug not in stored and prefixed in stored else slug


def resolve_project_wing(
    project: str,
    *,
    wing: Optional[str] = None,
    aliases: Union[str, Iterable[str]] = (),
    known: Iterable[str] = (),
) -> dict:
    """Resolve a project to one wing, without guessing between two.

    ``wing`` is an explicit choice and always wins. ``aliases`` are other names
    the project has had, such as its folder before a rename. ``known`` holds the
    palace's stored wing names.

    Returns ``wing``, ``reason``, ``exists``, ``stored_as`` and ``conflicts``.
    ``reason`` is one of:

    * ``explicit``: ``wing`` was given.
    * ``existing``: the project and its aliases match one stored project.
    * ``ambiguous``: they match several, so ``wing`` is ``None``.
    * ``suggested``: they match nothing; ``wing`` is the slug of ``project``.

    ``stored_as`` lists the raw spellings the selected project is stored under.
    ``conflicts`` lists the matched projects that were not selected, each as
    ``{wing, stored_as, matched_by}``.

    Raises ``ValueError`` for an empty hint, a path, or an invalid ``wing``.
    """
    aliases = [aliases] if isinstance(aliases, str) else list(aliases or ())
    if len(aliases) > MAX_PROJECT_ALIASES:
        raise ValueError(f"aliases accepts at most {MAX_PROJECT_ALIASES} names")
    hints = [_checked_hint(project, "project")]
    hints += [_checked_hint(alias, "aliases") for alias in aliases]
    explicit = canonical_wing(wing, "wing") if wing is not None else None

    stored_by_slug: dict = {}
    for name in sorted({name for name in known if isinstance(name, str)}):
        slug = _project_slug(name)
        if slug:
            stored_by_slug.setdefault(slug, []).append(name)
    slug_of = {name: slug for slug, names in stored_by_slug.items() for name in names}

    matched_by: dict = {}
    for hint in dict.fromkeys(hints):
        slug = _project_slug(hint)
        # The old Cursor spelling of `my.app` is `my_app`, which can also be a
        # project of its own, so it only counts when `my.app` is not stored.
        slugs = (
            [slug]
            if slug in stored_by_slug
            else dict.fromkeys(
                slug_of[name] for name in wing_aliases(slug, slug_of) if name in slug_of
            )
        )
        for match in slugs:
            matched_by.setdefault(match, []).append(hint)

    if explicit is not None:
        selected, chosen, reason = _project_slug(explicit), explicit, "explicit"
    elif len(matched_by) > 1:
        selected, chosen, reason = None, None, "ambiguous"
    elif matched_by:
        selected = next(iter(matched_by))
        chosen, reason = _preferred_spelling(selected, stored_by_slug[selected]), "existing"
    else:
        selected = _project_slug(hints[0])
        # `wing__demo` leaves `_demo`, which is not a valid wing name.
        chosen, reason = normalize_wing_name(selected), "suggested"

    stored_as = stored_by_slug.get(selected, [])
    return {
        "wing": chosen,
        "reason": reason,
        "exists": bool(stored_as),
        "stored_as": stored_as,
        "conflicts": [
            {
                "wing": _preferred_spelling(slug, stored_by_slug[slug]),
                "stored_as": stored_by_slug[slug],
                "matched_by": names,
            }
            for slug, names in matched_by.items()
            if slug != selected
        ],
    }
