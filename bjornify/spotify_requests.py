"""Process-local Spotify Web API cooldown shared by commands and preflights."""

import math
import time
from threading import Lock

from spotipy.exceptions import SpotifyException

QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
# A brief local backoff for missing/invalid headers. This is not a quota reset.
UNSPECIFIED_BACKOFF = 5


def retry_after_seconds(headers):
    """Read the delay in seconds documented by Spotify, without echoing input."""
    values = headers or {}
    for key, value in values.items():
        if key.lower() == "retry-after":
            value = str(value).strip()
            if value.isascii() and value.isdecimal() and len(value) <= 12:
                return max(1, int(value))
            break
    return None


class SpotifyCooldownActive(SpotifyException):
    """A local rejection, with no request dispatched."""


class SpotifyCooldown:
    """Track quota and ordinary rate-limit deadlines independently."""

    def __init__(self):
        self._lock = Lock()
        self._until = {}

    def record(self, error):
        """Apply a received 429 before returning it to a caller."""
        if error.http_status == 429 and not isinstance(error, SpotifyCooldownActive):
            reason = QUOTA_EXCEEDED if error.reason == QUOTA_EXCEEDED else None
            delay = retry_after_seconds(error.headers) or UNSPECIFIED_BACKOFF
            with self._lock:
                self._until[reason] = max(
                    self._until.get(reason, 0), time.monotonic() + delay
                )

    def check(self):
        """Reject new work immediately. Only requests already in flight can finish."""
        with self._lock:
            now = time.monotonic()
            for reason in (QUOTA_EXCEEDED, None):
                remaining = self._until.get(reason, 0) - now
                if remaining > 0:
                    raise SpotifyCooldownActive(
                        429,
                        -1,
                        "Spotify API cooldown active",
                        reason=reason,
                        headers={"Retry-After": str(math.ceil(remaining))},
                    )


web_api_cooldown = SpotifyCooldown()
