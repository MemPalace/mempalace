"""When a drawer expires, and the one check every reader applies.

A drawer can expire three ways, the most specific first:

1. its own ``expires_at``, set when it was filed with a TTL;
2. its wing's TTL (``expiry.wings`` in ``config.json``; ``null`` or ``0`` keeps
   that wing for good);
3. the TTL for automatically mined text (``expiry.mined_days``).

Nothing expires unless one of them is set. A TTL counts from ``filed_at``, when
the drawer entered the palace, never from ``authored_at``: a year-old
transcript mined today is not born expired. The interval is half-open, so a
drawer is expired exactly when ``now >= expiry``, and search, listings, wake-up
and purge all ask :meth:`Expiry.is_expired`. A drawer whose age cannot be read
never expires.

Configured TTLs are applied when a drawer is read, not stamped when it is
written, so a changed setting covers the drawers already filed and a re-mine
cannot lose one. Expired drawers are only hidden; ``mempalace purge-expired``
(:mod:`mempalace.expiry_purge`) is what deletes them.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from ._env import parse_number
from .config import MempalaceConfig, wing_aliases
from .retention import REWRITTEN_KEY, drawer_producer
from .timeutil import localize, parse_timestamp, utc_now

logger = logging.getLogger(__name__)

EXPIRES_AT_KEY = "expires_at"

# Producers whose drawers were captured without anyone choosing to file them.
# Diaries and ``add_drawer`` notes are curated; a source adapter's rows and
# rows of unknown origin are left alone.
MINED_PRODUCERS = frozenset({"project", "format", "convo", "sweep"})

# Metadata :meth:`Expiry.is_expired` reads when a configured TTL is set, for
# readers that fetch only the keys they name.
_POLICY_KEYS = (
    "wing",
    "ingest_mode",
    "source_session",
    "type",
    "adapter_name",
    "normalize_version",
    "chunk_total",
    "id_recipe",
    "source_mtime",
    REWRITTEN_KEY,
)


def expiry_after(filed_at: datetime, days: float) -> Optional[datetime]:
    """``filed_at`` plus ``days``, or ``None`` when that is past the calendar."""
    try:
        return localize(filed_at).astimezone(timezone.utc) + timedelta(days=days)
    except OverflowError:
        return None


def validate_ttl_days(value, field_name: str = "ttl_days") -> Optional[float]:
    """A caller's TTL as a positive number of days; ``None`` means no TTL."""
    if value is None:
        return None
    days = parse_number(value)
    if days is None or days <= 0:
        raise ValueError(f"{field_name} must be a number of days greater than 0, got {value!r}")
    return days


def _configured_days(value, setting: str) -> Optional[float]:
    """A TTL from ``config.json``: ``None`` for never.

    An unusable value is reported and keeps the drawers: a typo must not make
    memories disappear.
    """
    if value is None:
        return None
    days = parse_number(value)
    if days is None or days < 0:
        logger.warning(
            "ignoring %s=%r in config.json: expected a number of days, or null to keep forever",
            setting,
            value,
        )
        return None
    return days or None


class Expiry:
    """The configured TTLs, read against one fixed ``now``.

    Build one per operation with :meth:`load`, so every drawer of a search or
    a purge is judged at the same instant.
    """

    def __init__(
        self,
        mined_days: Optional[float] = None,
        wing_days: Optional[dict] = None,
        *,
        now: Optional[datetime] = None,
        include_expired: bool = False,
    ):
        self.mined_days = mined_days
        self.wing_days = wing_days or {}
        self.now = localize(now) if now is not None else utc_now()
        self.include_expired = include_expired

    @classmethod
    def load(cls, *, now: Optional[datetime] = None, include_expired: bool = False) -> "Expiry":
        """The TTLs in ``config.json``."""
        settings = MempalaceConfig().expiry
        mined_days = _configured_days(settings.get("mined_days"), "expiry.mined_days")
        wings = settings.get("wings")
        if wings is not None and not isinstance(wings, dict):
            logger.warning("ignoring expiry.wings in config.json: expected an object")
            wings = None
        named = {
            wing: _configured_days(value, f"expiry.wings.{wing}")
            for wing, value in (wings or {}).items()
        }
        # A wing's drawers can sit under older spellings of its name. A name
        # written out in the config wins over another entry's alias.
        wing_days = {alias: days for wing, days in named.items() for alias in wing_aliases(wing)}
        wing_days.update(named)
        return cls(mined_days, wing_days, now=now, include_expired=include_expired)

    @property
    def configured(self) -> bool:
        """Whether a TTL applies to drawers that carry no ``expires_at``."""
        return self.mined_days is not None or self.expires_wings

    @property
    def expires_wings(self) -> bool:
        """Whether some wing has a TTL."""
        return any(days is not None for days in self.wing_days.values())

    @property
    def metadata_keys(self) -> tuple:
        """The metadata keys :meth:`is_expired` reads, ``filed_at`` included."""
        keys = (EXPIRES_AT_KEY, "filed_at")
        return keys + _POLICY_KEYS if self.configured else keys

    def _ttl_days(self, meta: dict) -> Optional[float]:
        wing = meta.get("wing")
        if wing in self.wing_days:
            return self.wing_days[wing]
        if self.mined_days is None or meta.get(REWRITTEN_KEY):
            # A mined drawer whose text a user replaced holds the user's words.
            return None
        return self.mined_days if drawer_producer(meta) in MINED_PRODUCERS else None

    def expires_at(self, meta: Optional[dict]) -> Optional[datetime]:
        """When the drawer expires, or ``None`` for never."""
        meta = meta or {}
        own = parse_timestamp(meta.get(EXPIRES_AT_KEY))
        if own is not None:
            return own
        if not self.configured:
            return None
        days = self._ttl_days(meta)
        filed_at = parse_timestamp(meta.get("filed_at"))
        if days is None or filed_at is None:
            return None
        return expiry_after(filed_at, days)

    def is_expired(self, meta: Optional[dict]) -> bool:
        """The one expiry rule: ``now >= expiry``."""
        expires_at = self.expires_at(meta)
        return expires_at is not None and self.now >= expires_at

    def hides(self, meta: Optional[dict]) -> bool:
        """Whether a reader should leave this drawer out."""
        return not self.include_expired and self.is_expired(meta)

    def result_fields(self, meta: Optional[dict]) -> dict:
        """``expires_at`` for a search hit that has one, and whether it passed."""
        expires_at = self.expires_at(meta)
        if expires_at is None:
            return {}
        fields: dict = {EXPIRES_AT_KEY: expires_at.astimezone(timezone.utc).isoformat()}
        if self.now >= expires_at:
            fields["expired"] = True
        return fields
