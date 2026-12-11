"""Render only the metadata Discord needs for music commands."""

import re
from urllib.parse import unquote, urlsplit

import discord

SPOTIFY_ICON = "https://open.spotifycdn.com/cdn/images/favicon32.b64ecc03.png"
CONTENT_URI = re.compile(r"spotify:(track|episode):([A-Za-z0-9]{22})")
CONTENT_PATH = re.compile(r"/(?:intl-[a-zA-Z-]+/)?(track|episode)/([A-Za-z0-9]{22})")


def artist_names(item):
    """Keep available Spotify artist names, including on partial items."""
    return ", ".join(
        artist["name"]
        for artist in item.get("artists") or []
        if isinstance(artist, dict)
        and isinstance(artist.get("name"), str)
        and artist["name"]
    )


def item_label(item):
    """Join artist and title only when both are available."""
    title = item.get("name")
    artist = artist_names(item)
    return " – ".join(value for value in (artist, title) if value) or "Unknown title"


def search_tracks(results):
    """Extract selectable tracks from a search result, keeping partial metadata."""
    items = ((results or {}).get("tracks") or {}).get("items") or []
    return [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("type") in (None, "track")
        and isinstance(item.get("uri"), str)
        and item["uri"].startswith("spotify:track:")
    ]


def spotify_link(item):
    """Prefer a Spotify content link, with a fallback from a canonical URI."""
    link = (item.get("external_urls") or {}).get("spotify")
    if isinstance(link, str) and link.startswith("https://open.spotify.com/"):
        path = urlsplit(link).path
        if CONTENT_PATH.fullmatch(path):
            return f"https://open.spotify.com{path}"
    uri = item.get("uri") or ""
    if isinstance(uri, str) and (match := CONTENT_URI.fullmatch(uri)):
        kind, identifier = match.groups()
        return f"https://open.spotify.com/{kind}/{identifier}"
    return None


def linked_text(label, link):
    """Escape song metadata before placing it in Discord Markdown."""
    label = discord.utils.escape_mentions(discord.utils.escape_markdown(label))
    return f"[{label}]({link})" if link else label


def queue_track_label(uri, artist, name):
    """Add a direct Spotify content link to plain-text queue feedback."""
    label = " - ".join(part for part in (artist, name) if part) or uri
    link = spotify_link({"uri": uri})
    return f"{linked_text(label, link)} · Spotify" if link else label


def attribute_spotify(embed, link=None):
    """Attribute Spotify in Discord's compact embed author slot."""
    return embed.set_author(name="Spotify", url=link, icon_url=SPOTIFY_ICON)


def spotify_artwork(url):
    """Keep public Spotify image links and omit local or opaque URLs."""
    if isinstance(url, str) and url.startswith("https://i.scdn.co/"):
        return f"https://i.scdn.co{urlsplit(url).path}"
    return None


def _item_artwork(*items):
    for item in items:
        for image in item.get("images") or []:
            if isinstance(image, dict) and (url := spotify_artwork(image.get("url"))):
                return url
    return None


def _time_label(milliseconds):
    if (
        isinstance(milliseconds, int)
        and not isinstance(milliseconds, bool)
        and milliseconds >= 0
    ):
        minutes, seconds = divmod(milliseconds // 1000, 60)
        return f"{minutes}:{seconds:02d}"
    return None


def _detail(label, value):
    return f"\n{label} {linked_text(value, None)}" if value else ""


def web_playback_embed(playback):
    """Render a track, episode, or partial Spotify playback snapshot."""
    state = playback.get("is_playing")
    status = (
        "▶️ Playing" if state is True else "⏸️ Paused" if state is False else "Playback"
    )
    device = (playback.get("device") or {}).get("name")
    if device:
        status += f" on {linked_text(device, None)}"
    item = playback.get("item") or {}
    if not item:
        detail = (
            "Advertisement"
            if playback.get("currently_playing_type") == "ad"
            else "Item details unavailable"
        )
        return attribute_spotify(discord.Embed(description=f"**{status}**\n{detail}"))

    album = item.get("album") or {}
    show = item.get("show") or {}
    link = spotify_link(item)
    description = f"**{status}**\n{linked_text(item_label(item), link)}"
    description += _detail("Album", album.get("name"))
    description += _detail("Show", show.get("name"))
    progress = _time_label(playback.get("progress_ms"))
    duration = _time_label(item.get("duration_ms"))
    if progress is not None and duration is not None:
        description += f"\n⏱️ {progress} / {duration}"
    elif duration is not None:
        description += f"\nDuration {duration}"
    elif progress is not None:
        description += f"\nElapsed {progress}"
    embed = attribute_spotify(discord.Embed(description=description), link)
    if link and (artwork := _item_artwork(album, item, show)):
        embed.set_thumbnail(url=artwork)
    return embed


def sonos_playback_embed(track, device, position, *, spotify_source):
    """Render one Sonos snapshot with attribution supported by its source."""
    link = None
    if spotify_source:
        # Sonos transports commonly wrap the Spotify URI with percent encoding.
        uri = CONTENT_URI.search(unquote(track.get("uri") or ""))
        if uri:
            link = spotify_link({"uri": uri.group()})
    title = track.get("title") or "Unknown title"
    artist = track.get("artist")
    label = f"{artist} – {title}" if artist else title
    description = (
        f"📡 **Sonos Playback on {linked_text(device, None)}**\n"
        f"{linked_text(label, link)}"
    )
    description += _detail("Album", track.get("album"))
    duration = track.get("duration")
    if position and duration:
        description += f"\n⏱️ {position} / {duration}"
    embed = discord.Embed(description=description)
    if spotify_source:
        attribute_spotify(embed, link)
        if link and (artwork := spotify_artwork(track.get("album_art_uri"))):
            embed.set_thumbnail(url=artwork)
    return embed


def selection_embed(tracks):
    """Give each dropdown result a content link alongside the select menu."""
    rows = (linked_text(item_label(track), spotify_link(track)) for track in tracks)
    return attribute_spotify(discord.Embed(description="\n".join(rows)))
