"""Neutral Redis key definitions for the shared recent-context buffer.

The key string is the live recent-context identity and must remain
byte-for-byte stable.  Memory-only staging/processing/global-interaction keys,
the dead session/last-message metadata and (since ADR-0026 / TSK-229) the
retired chat fulfillment evidence namespace no longer have a runtime reader or
writer and are not defined here.
"""


class RedisKeys:
    """Shared Redis key namespace for active recent-context records."""

    PREFIX = "komari_memory"

    # Recent message buffer
    BUFFER = f"{PREFIX}:buffer:%s"

    @classmethod
    def buffer(cls, group_id: str) -> str:
        """Return the recent-message buffer key for a group."""
        return cls.BUFFER % group_id


__all__ = ["RedisKeys"]
