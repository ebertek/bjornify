"""Shared local disconnect for Discord and the administrator CLI."""

import connect_playback_auth
import spotify_auth
from spotify_notifications import ALERT_MARKER

GRANT_CHOICES = ("web", "playback", "both")
DISCONNECT_NOTE = (
    "Björnify removed the selected local Spotify credentials. To revoke access "
    "at Spotify, open https://www.spotify.com/account/apps/ and choose Remove "
    "Access for the relevant app if listed. Manage desktop playback devices "
    "separately in your Spotify account."
)


def disconnect_grants(selection):
    """Forget selected grants without contacting Spotify."""
    if selection == "playback":
        connect_playback_auth.grant_store().forget()
        return
    try:
        spotify_auth.web_grant_store().forget()
        ALERT_MARKER.unlink(missing_ok=True)
    finally:
        if selection == "both":
            connect_playback_auth.grant_store().forget()
