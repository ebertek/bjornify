"""Classify Spotify device restrictions separately from account permission errors."""


def is_sonos_device_restriction(error):
    """Distinguish a restricted device from unrelated HTTP 403 responses."""
    if error.http_status != 403:
        return False
    reason = str(error.reason or "").upper()
    if reason == "RESTRICTED_DEVICE":
        return True
    if reason not in ("", "UNKNOWN"):
        return False
    # Spotipy prefixes the provider message with "<request URL>:\n ".
    detail = str(error.msg or "")
    if detail.startswith("https://api.spotify.com/"):
        _, _, detail = detail.partition(":\n")
    detail = detail.strip().lower().rstrip(".")
    return detail in {"restricted device", "player command failed: restricted device"}


def spotify_forbidden_message(error):
    """Give actionable errors without suggesting new OAuth for restricted devices."""
    if is_sonos_device_restriction(error):
        return (
            "Spotify cannot add to this restricted device's queue. "
            "The song was NOT queued; add it using the Spotify app."
        )
    return "Spotify denied access (403). Check Premium, app access and permissions."
