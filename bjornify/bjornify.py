#!/usr/bin/python
"""Load Björnify Discord.py bot"""

# pylint: disable=duplicate-code,too-many-lines

import asyncio
import logging
import os
import signal
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
from threading import Lock

import connect_playback_auth
import discord
import soco
import spotipy
from bot_logging import (
    JsonFormatter,
    filter_routine_discord_info,
    suppress_unused_discord_voice_notices,
)
from connect_playback_auth import connect_fallback_enabled
from discord import app_commands
from discord.ext import commands
from spotify_auth import (
    SpotifyAuthorizationRequired,
    locally_disconnected,
    make_auth_manager,
    make_spotify_client,
    web_grant_status,
    web_grant_store,
)
from spotify_connect_discord_auth import (
    DiscordPlaybackPairings,
    PairingInProgress,
    playback_grant_status,
)
from spotify_connect_queue import (
    ConnectQueueError,
    ConnectQueueUncertain,
    queue_restricted_sonos,
)
from spotify_devices import select_fallback_device
from spotify_disconnect import DISCONNECT_NOTE, GRANT_CHOICES, disconnect_grants
from spotify_discord_auth import SpotifyAuthorizations, start_spotify_callback
from spotify_errors import is_sonos_device_restriction, spotify_forbidden_message
from spotify_grant_store import GrantChanged
from spotify_notifications import SpotifyAuthNotifier
from spotify_requests import QUOTA_EXCEEDED, retry_after_seconds, web_api_cooldown
from spotipy.exceptions import SpotifyOauthError

try:
    from version import __version__
except ImportError:
    __version__ = "dev"  # fallback for local dev without version.py

# Define valid log levels
VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}

# Get and validate configured log levels
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
if LOG_LEVEL not in VALID_LOG_LEVELS:
    LOG_LEVEL = "INFO"  # fallback to default
LIB_LOG_LEVEL = os.getenv("LIB_LOG_LEVEL", "ERROR").upper()
if LIB_LOG_LEVEL not in VALID_LOG_LEVELS:
    LIB_LOG_LEVEL = "ERROR"  # fallback to default
DEBUG_ENABLED = LOG_LEVEL == "DEBUG" or LIB_LOG_LEVEL == "DEBUG"

# Get and validate configured log output
LOG_OUTPUT_RAW = os.getenv("LOG_OUTPUT", "console")
if LOG_OUTPUT_RAW.strip() == "":
    LOG_OUTPUT = set()
else:
    LOG_OUTPUT = {
        entry.strip().lower() for entry in LOG_OUTPUT_RAW.split(",") if entry.strip()
    }

LOG_PATH = "logs/bjornify.log"

# Make sure log folder exists
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)


# Common formatters
json_formatter: logging.Formatter = JsonFormatter(debug_enabled=DEBUG_ENABLED)

plain_formatter = logging.Formatter(
    "%(asctime)s.%(msecs)03d | %(levelname)-8s | bjornify | %(name)-30s | %(message)s",
    "%Y-%m-%d %H:%M:%S",
)

LOG_FORMAT = os.getenv("LOG_FORMAT", "plain").strip().lower()

log_formatter: logging.Formatter
if LOG_FORMAT == "json":
    log_formatter = json_formatter
else:
    log_formatter = plain_formatter

# Create and configure file handler
LOG_HANDLERS: list[logging.Handler] = []

if "file" in LOG_OUTPUT:
    file_handler = logging.FileHandler(LOG_PATH, mode="w", encoding="utf-8")
    file_handler.setFormatter(log_formatter)
    LOG_HANDLERS.append(file_handler)

# Create and configure console (stdout) handler
if "console" in LOG_OUTPUT:
    console_handler = logging.StreamHandler(stream=sys.stdout)
    console_handler.setFormatter(log_formatter)
    LOG_HANDLERS.append(console_handler)

# Apply log level to root logger
root_logger = logging.getLogger()
if LOG_HANDLERS:
    root_logger.setLevel(LOG_LEVEL)
    for handler in LOG_HANDLERS:
        root_logger.addHandler(handler)
else:
    root_logger.handlers.clear()
    logging.disable(logging.CRITICAL)

# Create app-specific logger
_LOGGER = logging.getLogger("bjornify")
_LOGGER.setLevel(LOG_LEVEL)
_LOGGER.propagate = True  # Let messages bubble up to root

# Apply lib log level to third-party modules
for lib in ("asyncio", "discord", "soco", "spotipy", "urllib3"):
    logging.getLogger(lib).setLevel(LIB_LOG_LEVEL)

# These optional modules are irrelevant because neither bot uses voice.
suppress_unused_discord_voice_notices()
# Keep only unusual Discord events at INFO; routine login/connect events are DEBUG.
filter_routine_discord_info(debug_enabled=DEBUG_ENABLED)

# Validate that all required environmental variables are set
required_env_vars = [
    "SPOTIPY_CLIENT_ID",
    "SPOTIPY_CLIENT_SECRET",
    "DISCORD_BOT_TOKEN",
    "CHANNEL_ID",
]

for var in required_env_vars:
    if not os.getenv(var):
        raise OSError(f"Missing required environment variable: {var}")

# Load environmental variables
SPOTIPY_CLIENT_ID = os.getenv("SPOTIPY_CLIENT_ID")
SPOTIPY_CLIENT_SECRET = os.getenv("SPOTIPY_CLIENT_SECRET")
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")
DEFAULT_DEVICE = os.getenv("DEFAULT_DEVICE", "Everywhere")

# Share one OAuth cache with the owner's interactive authorization command.
# Never attempt to prompt for authorization inside the Discord bot.
auth_manager = make_auth_manager()
# 429 responses must reach the bot intact so it can apply bounded backoff
# without Spotipy/urllib3 silently repeating playback writes.
spotify = make_spotify_client(auth_manager)


spotify_authorizations = SpotifyAuthorizations()
spotify_playback_pairings = DiscordPlaybackPairings()

# A recent verified session is a recovery hint, never proof of current playback.
_LAST_PLAYBACK = None
_LAST_PLAYBACK_LOCK = Lock()
SESSION_HINT_TTL = 120


def remember_playback(playback):
    """Remember a verified device, including a paused snapshot."""
    global _LAST_PLAYBACK  # pylint: disable=global-statement
    device = (playback or {}).get("device") or {}
    if not device.get("id") or not device.get("name"):
        return
    hint = {
        "id": device["id"],
        "name": device["name"],
        "type": device.get("type"),
        "restricted": bool(device.get("is_restricted")),
        "is_playing": playback.get("is_playing"),
        "seen_at": time.monotonic(),
    }
    with _LAST_PLAYBACK_LOCK:
        if locally_disconnected():
            return
        _LAST_PLAYBACK = hint
    _LOGGER.debug(
        "Playback hint updated: name=%s type=%s restricted=%s state=%s",
        hint["name"],
        hint["type"],
        hint["restricted"],
        hint["is_playing"],
    )


def recent_playback_hint():
    """Return a fresh snapshot of the last verified device, if any."""
    with _LAST_PLAYBACK_LOCK:
        hint = dict(_LAST_PLAYBACK) if _LAST_PLAYBACK else None
    if hint is None:
        return None
    age = time.monotonic() - hint["seen_at"]
    _LOGGER.debug(
        "Playback hint lookup: name=%s type=%s age_seconds=%.1f "
        "restricted=%s last_playing=%s",
        hint["name"],
        hint["type"],
        age,
        hint["restricted"],
        hint["is_playing"],
    )
    return hint if age <= SESSION_HINT_TTL else None


def recover_missing_session(action, method):
    """Try one explicitly targeted command on a recent nonrestricted device."""
    hint = recent_playback_hint()
    if hint is None:
        _LOGGER.info("Playback recovery action=%s result=no_recent_hint", action)
        return "No active Spotify playback found."
    if hint["restricted"]:
        _LOGGER.info("Playback recovery action=%s result=restricted_hint", action)
        return (
            "Spotify cannot verify the paused restricted device. Resume it in Spotify."
        )
    devices = spotify_request(spotify.devices)
    visible = next(
        (
            device
            for device in (devices or {}).get("devices", [])
            if device.get("id") == hint["id"]
        ),
        None,
    )
    _LOGGER.debug(
        "Playback recovery action=%s cached_device=%s visible=%s",
        action,
        hint["name"],
        visible is not None,
    )
    try:
        spotify_request(method, device_id=hint["id"])
    except spotipy.exceptions.SpotifyException as error:
        _LOGGER.info(
            "Playback recovery action=%s result=rejected http_status=%s",
            action,
            error.http_status,
        )
        return spotify_error_message(error)
    _LOGGER.info(
        "Playback recovery action=%s result=accepted device=%s visible=%s",
        action,
        hint["name"],
        visible is not None,
    )
    return "✅"


# Set up Discord
class BjornifyBot(commands.Bot):  # pylint: disable=too-few-public-methods
    """Custom bot class."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.spotify_callback_server = None
        self.spotify_monitor_task = None
        self.spotify_local_state_task = None

    async def setup_hook(self):
        """Start the Spotify callback and sync slash commands to the guild."""
        self.spotify_callback_server = start_spotify_callback(spotify_authorizations)
        self.spotify_monitor_task = spotify_notifier.start()
        self.spotify_local_state_task = asyncio.create_task(monitor_local_grants())
        guild_id_str = os.getenv("GUILD_ID")
        if guild_id_str:
            try:
                guild = discord.Object(id=int(guild_id_str))
                for cmd in self.tree.get_commands(guild=guild):
                    _LOGGER.debug("Registered slash command before sync: %s", cmd.name)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                _LOGGER.debug(
                    "Synced %d slash commands to guild ID %s", len(synced), guild_id_str
                )
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.exception("Failed to sync commands to guild %s", guild_id_str)
        else:
            _LOGGER.debug("GUILD_ID not set — slash commands will not be registered")


intents = discord.Intents.default()
intents.members = True
intents.messages = True
intents.message_content = True

bot = BjornifyBot(
    command_prefix="!",
    description="Björnify adds requested tracks to Björngrottan's Spotify playback queue",
    intents=intents,
)
spotify_notifier = SpotifyAuthNotifier(
    bot, auth_manager, channel_id=CHANNEL_ID, grant_store=web_grant_store()
)


def clear_playback_hint():
    """Remove local playback metadata after a Web API grant changes."""
    global _LAST_PLAYBACK  # pylint: disable=global-statement
    with _LAST_PLAYBACK_LOCK:
        _LAST_PLAYBACK = None


async def monitor_local_grants():
    """Apply CLI and Discord disconnects to the bot's pending private UI."""
    web_store = web_grant_store()
    playback_store = connect_playback_auth.grant_store()
    web_generation = None
    while not bot.is_closed():
        try:
            current_web, _ = web_store.state()
            current_playback, playback_disconnected = playback_store.state()
            spotify_authorizations.discard_stale(current_web)
            if playback_disconnected:
                spotify_playback_pairings.discard_stale(current_playback)
            if current_web != web_generation:
                if web_generation is not None:
                    spotify_notifier.clear_alert()
                _discard_stale_searches(current_web)
                clear_playback_hint()
                web_generation = current_web
        except (OSError, ValueError, TypeError, KeyError) as error:
            _LOGGER.debug(
                "Could not read local Spotify grant state (%s)", type(error).__name__
            )
        await asyncio.sleep(1)


spotify_group = app_commands.Group(
    name="spotify", description="Manage the Spotify account"
)


@spotify_group.command(name="connect", description="Connect Spotify (bot owner only)")
async def spotify_connect(interaction):
    """Start a private, short-lived OAuth flow using an HTTPS callback."""
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message(
            "Only the bot owner can connect Spotify.", ephemeral=True
        )
        return

    if not auth_manager.redirect_uri.startswith("https://"):
        await interaction.response.send_message(
            "Automatic Spotify login requires an HTTPS callback URL. "
            "Configure SPOTIPY_REDIRECT_URI and the reverse proxy first.",
            ephemeral=True,
        )
        return

    loop = asyncio.get_running_loop()

    def on_complete(connected):
        """Update the original private Discord message from the HTTP thread."""
        if connected:
            spotify_notifier.clear_alert()
        content = (
            "✅ Spotify connected! You can now use Björnify."
            if connected
            else "❌ Spotify authorization failed. Use /spotify connect to retry."
        )
        future = asyncio.run_coroutine_threadsafe(
            interaction.edit_original_response(content=content, view=None),
            loop,
        )

        def report_edit_result(done):
            try:
                done.result()
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.exception("Could not update private Spotify connect message")

        future.add_done_callback(report_edit_result)

    try:
        authorize_url = spotify_authorizations.begin(
            interaction.user.id, on_complete=on_complete
        )
    except (OSError, ValueError):
        _LOGGER.exception("Unable to start Spotify connection")
        await interaction.response.send_message(
            "Spotify connection setup failed. Check the bot logs.",
            ephemeral=True,
        )
        return

    view = discord.ui.View(timeout=600)
    view.add_item(
        discord.ui.Button(
            label="Connect Spotify",
            style=discord.ButtonStyle.link,
            url=authorize_url,
        )
    )
    await interaction.response.send_message(
        "Open Spotify to authorize Björnify. After approval, "
        "the callback page will confirm the connection. "
        "This link expires in 10 minutes.",
        view=view,
        ephemeral=True,
    )


@spotify_group.command(
    name="connect-playback",
    description="Pair Spotify Connect playback for Sonos queues (owner only)",
)
async def spotify_connect_playback(interaction):
    """Pair the independent desktop playback grant through private Discord UI."""
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message(
            "Only the bot owner can connect Spotify playback.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    async def on_complete(_success, message):
        """Replace the private pairing code with only a safe completion message."""
        await interaction.edit_original_response(content=message, view=None)

    try:
        challenge = await spotify_playback_pairings.begin(on_complete)
    except PairingInProgress:
        await interaction.edit_original_response(
            content="A Spotify Connect pairing is already active. Approve it or retry after expiry."
        )
        return
    except (ValueError, TypeError, OSError) as error:
        _LOGGER.warning(
            "Unable to begin Spotify Connect pairing (%s)", type(error).__name__
        )
        await interaction.edit_original_response(
            content="Spotify Connect pairing could not start. Check bot logs and retry."
        )
        return

    view = discord.ui.View(timeout=challenge["expires_in"])
    view.add_item(
        discord.ui.Button(
            label="Open Spotify Pair",
            style=discord.ButtonStyle.link,
            url="https://spotify.com/pair",
        )
    )
    await interaction.edit_original_response(
        content=(
            "**Spotify Connect playback pairing**\n"
            f"Enter code **`{challenge['user_code']}`** at Spotify Pair and approve.\n"
            f"This private code expires within {challenge['expires_in']} seconds. "
            "Björnify will update this message automatically."
        ),
        view=view,
    )


@spotify_group.command(name="status", description="Check Spotify login (owner only)")
async def spotify_status(interaction):
    """Show only the authorization cache status, never secret tokens."""
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message(
            "Only the bot owner can check Spotify.", ephemeral=True
        )
        return

    status, playback = await asyncio.gather(
        asyncio.to_thread(web_grant_status), asyncio.to_thread(playback_grant_status)
    )
    if spotify_playback_pairings.pending:
        playback += " Pairing pending."
    enabled = "enabled" if connect_fallback_enabled() else "disabled"
    await interaction.response.send_message(
        f"**Spotify Web API:** {status}\n"
        f"**Spotify Connect playback:** {playback}\n"
        f"**Sonos queue fallback:** {enabled}\n"
        "Status reflects local files only.",
        ephemeral=True,
    )


@spotify_group.command(
    name="disconnect", description="Forget local Spotify credentials (owner only)"
)
@app_commands.choices(
    grant=[app_commands.Choice(name=value, value=value) for value in GRANT_CHOICES]
)
async def spotify_disconnect(interaction, grant: app_commands.Choice[str]):
    """Forget the selected grant and invalidate previously started OAuth work."""
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message(
            "Only the bot owner can disconnect Spotify.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True)
    try:
        await asyncio.to_thread(disconnect_grants, grant.value)
    except (OSError, ValueError, TypeError, KeyError):
        await interaction.followup.send(
            "Local Spotify disconnect could not complete. Check cache permissions and retry.",
            ephemeral=True,
        )
        return
    if grant.value in ("web", "both"):
        _discard_stale_searches(web_grant_store().state()[0])
        clear_playback_hint()
    await interaction.followup.send(DISCONNECT_NOTE, ephemeral=True)


bot.tree.add_command(spotify_group)


def refresh_spotify_token(force: bool = False):
    """Refresh the cached Spotify token without replacing the Spotify client."""
    token_info = auth_manager.cache_handler.get_cached_token()
    if not token_info or not token_info.get("refresh_token"):
        raise SpotifyAuthorizationRequired(
            "Spotify authorization is missing; the bot owner must reconnect Spotify."
        )
    if force or auth_manager.is_token_expired(token_info):
        _LOGGER.info("Refreshing Spotify access token")
        # This updates the shared cache. Do NOT replace the client: commands
        # hold bound Spotify methods that must use the same auth manager.
        auth_manager.refresh_access_token(token_info["refresh_token"])


def _spotify_request_once(method, *args, **kwargs):
    """Check the shared deadline at each attempt and record every Web API 429."""
    web_api_cooldown.check()
    try:
        return method(*args, **kwargs)
    except spotipy.exceptions.SpotifyException as error:
        web_api_cooldown.record(error)
        raise


def spotify_request(method, *args, **kwargs):
    """Retry once on a definitive 401. A cooldown never schedules a replay."""
    try:
        return _spotify_request_once(method, *args, **kwargs)
    except spotipy.exceptions.SpotifyException as error:
        if error.http_status != 401:
            raise
        web_api_cooldown.check()
        _LOGGER.warning("Spotify returned 401; refreshing token and retrying once")
        refresh_spotify_token(force=True)
        return _spotify_request_once(method, *args, **kwargs)


def spotify_error_message(error):  # pylint: disable=too-many-return-statements
    """Return a safe, actionable message without leaking tokens or API URLs."""
    if isinstance(error, GrantChanged):
        return "Spotify authorization changed. Run the command again when connected."

    if isinstance(error, SpotifyAuthorizationRequired):
        spotify_notifier.schedule_alert()
        return "Spotify needs to be reconnected by the bot owner."

    if isinstance(error, SpotifyOauthError):
        if error.error == "invalid_client":
            _LOGGER.warning("Spotify rejected the Web API OAuth client configuration")
            return "Spotify rejected the OAuth client configuration. Ask the bot owner to check it."
        _LOGGER.warning("Spotify Web API OAuth request failed")
        return "Spotify authorization is temporarily unavailable. Try again later."

    if isinstance(error, spotipy.exceptions.SpotifyException):
        _LOGGER.warning(
            "Spotify API failed: HTTP %s",
            error.http_status,
        )
        if error.http_status == 401:
            return "Spotify authorization was rejected. Ask the bot owner to reconnect."
        if error.http_status == 403:
            return spotify_forbidden_message(error)
        if error.http_status == 429:
            kind = (
                "Spotify API quota exceeded."
                if error.reason == QUOTA_EXCEEDED
                else "Spotify is rate-limited."
            )
            delay = retry_after_seconds(error.headers)
            return (
                f"{kind} Try again in {delay} seconds."
                if delay is not None
                else f"{kind} Try again later."
            )

    _LOGGER.error("Spotify request failed: %s", type(error).__name__)
    return "Spotify is unavailable. Try again later."


def _playback_diagnostics(playback):
    """Return non-sensitive device and playback fields for diagnostics."""
    device = (playback or {}).get("device") or {}
    device_id = device.get("id")
    return {
        "device_id_present": bool(device_id),
        "device_type": str(device.get("type") or "unknown"),
        "device_restricted": bool(device.get("is_restricted")),
        "playback_state": (
            "playing"
            if (playback or {}).get("is_playing") is True
            else "paused" if (playback or {}).get("is_playing") is False else "unknown"
        ),
    }


def current_playback_with_retry(action, attempts=3, interval=0.4):
    """Retry missing playback snapshots briefly before treating a session as absent."""
    for attempt in range(1, attempts + 1):
        playback = spotify_request(spotify.current_playback)
        _LOGGER.debug(
            "Playback lookup action=%s attempt=%d/%d details=%s",
            action,
            attempt,
            attempts,
            _playback_diagnostics(playback),
        )
        if playback is not None:
            remember_playback(playback)
            return playback
        if attempt < attempts:
            time.sleep(interval)
    _LOGGER.info(
        "Playback lookup action=%s result=no_snapshot attempts=%d",
        action,
        attempts,
    )
    return None


def wait_for_resumed_sonos_playback(original, attempts=4, interval=0.4):
    """Wait for Spotify to confirm the same restricted Sonos session resumed.

    Read-only polling; never send another queue write. Reject device switches.
    """
    device = (original or {}).get("device") or {}
    expected_name = device.get("name")
    if (
        not isinstance(expected_name, str)
        or not expected_name
        or device.get("is_restricted") is not True
        or str(device.get("type", "")).lower() != "speaker"
    ):
        raise ConnectQueueError("Original paused Sonos identity is not verified.")

    for attempt in range(attempts):
        if attempt:
            time.sleep(interval)
        current = spotify_request(spotify.current_playback)
        if current is None:
            _LOGGER.debug("Sonos resume pending: no Spotify playback snapshot")
            continue
        active = current.get("device") or {}
        if (
            active.get("name") != expected_name
            or active.get("is_restricted") is not True
            or str(active.get("type", "")).lower() != "speaker"
            or active.get("is_active") is not True
        ):
            _LOGGER.info("Sonos resume verification failed: error_class=device_changed")
            raise ConnectQueueError(
                "Spotify playback moved or the Sonos identity changed after resume."
            )
        if current.get("is_playing") is True:
            _LOGGER.debug(
                "Sonos resume verified: room=%s attempts=%d",
                expected_name,
                attempt + 1,
            )
            return current
        _LOGGER.debug(
            "Sonos resume pending: room=%s attempt=%d",
            expected_name,
            attempt + 1,
        )

    _LOGGER.info("Sonos resume verification failed: error_class=state_timeout")
    raise ConnectQueueError(
        "Spotify did not confirm resumed Sonos playback in time; track not queued."
    )


def _is_spotify_sonos_track(uri, metadata):
    """Recognize Sonos Spotify transports without trusting unrelated rooms."""
    if "x-sonos-spotify:" in uri or "x-sonos-spotify:" in metadata:
        return True
    # Room-name agreement alone does not establish the stream's source.
    # Some VLI sessions lack a Spotify marker; fail closed in that case.
    return uri.startswith("x-sonos-vli:") and (
        "spotify:" in uri or "spotify:" in metadata
    )


def find_playing_speaker(expected_name=None, allow_paused=False):
    """Find one Spotify Sonos room, refusing ambiguous playback targets."""
    speakers = soco.discover(timeout=5) or set()
    matches = []
    for speaker in speakers:
        try:
            if expected_name and speaker.player_name != expected_name:
                continue
            state = speaker.get_current_transport_info().get("current_transport_state")
            if state != "PLAYING" and not (allow_paused and state == "PAUSED_PLAYBACK"):
                continue
            track = speaker.get_current_track_info()
            uri = track.get("uri", "")
            metadata = track.get("metadata", "") or ""
            media = (
                speaker.get_current_media_info()
                if uri.startswith("x-sonos-vli:")
                else {}
            )
            source_metadata = (
                str(metadata) + " " + str(media.get("CurrentURIMetaData") or "")
            )
            recognized = _is_spotify_sonos_track(uri, source_metadata)
            _LOGGER.debug(
                "Sonos candidate: name=%s state=%s transport=%s spotify_evidence=%s",
                speaker.player_name,
                state,
                uri.split(":", 1)[0] if isinstance(uri, str) else "unknown",
                recognized,
            )
            if recognized:
                matches.append(speaker)
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            soco.exceptions.SoCoException,
        ):
            _LOGGER.debug("Could not inspect Sonos room %s", speaker.player_name)
    _LOGGER.debug(
        "Sonos discovery: expected room=%s, paused allowed=%s, matches=%d",
        expected_name,
        allow_paused,
        len(matches),
    )
    return matches[0] if len(matches) == 1 else None


def spotify_sonos_target(playback):
    """Only use SoCo when Spotify identifies a uniquely named Sonos speaker."""
    device = (playback or {}).get("device") or {}
    if str(device.get("type", "")).lower() != "speaker":
        return None
    name = device.get("name")
    return name if isinstance(name, str) and name else None


def spotify_action_with_soco_fallback(
    spotify_action, soco_action, action_name
):  # pylint: disable=too-many-return-statements
    """Use Spotify first, then Sonos only for a known device restriction."""
    try:
        playback = current_playback_with_retry(action_name)
        if playback is None:
            _LOGGER.info("Playback action=%s result=no_active_session", action_name)
            return recover_missing_session(action_name, spotify_action)
        _LOGGER.debug(
            "Playback action=%s path=spotify details=%s",
            action_name,
            _playback_diagnostics(playback),
        )
        spotify_request(spotify_action)
        _LOGGER.info("%s via Spotify", action_name)
        return "✅"
    except spotipy.exceptions.SpotifyException as error:
        if is_sonos_device_restriction(error):
            _LOGGER.info(
                "Playback action=%s error_class=restricted_device path=soco",
                action_name,
            )
            try:
                target = spotify_sonos_target(playback)
                speaker = find_playing_speaker(target) if target else None
                if speaker is not None:
                    _LOGGER.debug(
                        "Playback action=%s selected_sonos_room=%s",
                        action_name,
                        speaker.player_name,
                    )
                    soco_action(speaker)
                    _LOGGER.info("%s via Sonos", action_name)
                    return "✅"
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.exception("Sonos fallback failed during %s", action_name)
                return "The Sonos playback fallback failed."
            return (
                "Spotify restricted this device and no active Sonos player was found."
            )
        return spotify_error_message(error)
    except (SpotifyOauthError, SpotifyAuthorizationRequired) as error:
        return spotify_error_message(error)
    except Exception:  # pylint: disable=broad-exception-caught
        _LOGGER.exception("Unexpected error during %s", action_name)
        return "Playback control failed unexpectedly."


@bot.event
async def on_ready():
    """Bot logged in"""
    _LOGGER.info("Logged in as %s", bot.user)


@bot.command()
@commands.is_owner()
async def sync(ctx):
    """Sync slash commands to the current guild."""
    _LOGGER.debug("User %s (%s) issued !sync command", ctx.author.name, ctx.author.id)

    if not ctx.guild:
        await ctx.send("❌ This command must be used in a server.")
        return

    try:
        synced = await bot.tree.sync(guild=ctx.guild)
        _LOGGER.info(
            "Successfully synced %d slash commands to guild %s (%s)",
            len(synced),
            ctx.guild.name,
            ctx.guild.id,
        )
        await ctx.send(f"✅ Synced {len(synced)} slash commands to this guild.")
    except discord.HTTPException as e:
        _LOGGER.exception("Failed to sync slash commands")
        await ctx.send(f"❌ Failed to sync commands: {e}")
    except Exception:  # pylint: disable=broad-exception-caught
        _LOGGER.exception("Unexpected error during sync")
        await ctx.send("❌ An unexpected error occurred during sync.")


class QueueOutcome(Enum):
    """The strongest outcome known for one add request."""

    ACCEPTED = "✅"
    SENT = "ℹ️"
    UNKNOWN = "⚠️"
    REJECTED = "❌"


@dataclass(frozen=True)
class QueueResult:
    """Shared presentation for both command styles and dropdown selections."""

    message: str
    outcome: QueueOutcome = QueueOutcome.REJECTED

    @property
    def feedback(self):
        """Show acknowledged and uncertain requests without a success checkmark."""
        return f"{self.outcome.value} {self.message}"


async def send_queue_followup(interaction, result):
    """Send private errors and short-lived playback confirmations."""
    if result.outcome in (QueueOutcome.REJECTED, QueueOutcome.UNKNOWN):
        await interaction.followup.send(result.feedback, ephemeral=True)
    else:
        message = await interaction.followup.send(result.feedback, wait=True)
        await message.delete(delay=10)


def _queue_via_connect(uri, playback, track_label):
    """Call the private backend once and preserve uncertainty at its boundary."""
    try:
        queue_restricted_sonos(uri, playback, auth_manager)
    except ConnectQueueUncertain:
        pass
    except (ConnectQueueError, SpotifyAuthorizationRequired, SpotifyOauthError):
        raise
    # pylint: disable-next=broad-exception-caught
    except Exception as failure:
        if (
            isinstance(failure, spotipy.exceptions.SpotifyException)
            and getattr(failure, "http_status", None) == 429
        ):
            # Only the public Web API preflight raises a 429 through this boundary.
            raise
        _LOGGER.warning("Connect queue outcome unknown (%s)", type(failure).__name__)
    else:
        return QueueResult(
            f"Spotify Connect acknowledged the request for {track_label}. "
            "Check the Spotify queue to verify delivery.",
            QueueOutcome.SENT,
        )
    return QueueResult(
        "Spotify Connect queue outcome is unknown. "
        "Check the Spotify queue before retrying.",
        QueueOutcome.UNKNOWN,
    )


@bot.command(name="add")
async def add_track(ctx, *, query: str):
    """Add a track to the Spotify playback queue."""
    _LOGGER.debug("!add command by %s: %s", ctx.author.name, query)
    response = await asyncio.to_thread(player_add_item_to_playback_queue, query)
    await ctx.send(response.feedback)


@bot.command(name="pause", aliases=["stop"])
async def pause_track(ctx):
    """Pause the current Spotify playback."""
    _LOGGER.debug("!pause command by %s", ctx.author.name)
    response = await asyncio.get_running_loop().run_in_executor(
        None, player_pause_playback
    )
    await ctx.message.add_reaction("✅" if response == "✅" else "❌")
    if response != "✅":
        await ctx.send(f"❌ {response}")


@bot.command(name="next", aliases=["skip"])
async def skip_track(ctx):
    """Skip to the next Spotify track."""
    _LOGGER.debug("!next command by %s", ctx.author.name)
    response = await asyncio.get_running_loop().run_in_executor(
        None, player_skip_to_next
    )
    await ctx.message.add_reaction("✅" if response == "✅" else "❌")
    if response != "✅":
        await ctx.send(f"❌ {response}")


@bot.command(name="np", help="Show the currently playing track")
async def now_playing(ctx):
    """Show the currently playing track."""
    _LOGGER.debug("!np command by %s", ctx.author.name)
    embed = await asyncio.to_thread(get_now_playing_embed)
    if embed:
        await ctx.send(embed=embed)
    else:
        await ctx.send("❌ Nothing is playing.")


@bot.command(name="version")
async def version(ctx):
    """Return version number."""
    await ctx.send(f"Björnify version: {__version__}")


@bot.event
async def on_message(message):
    """New message"""
    await bot.process_commands(message)


def player_add_track(
    uri, artist=None, name=None
):  # pylint: disable=too-many-return-statements,too-many-branches,too-many-statements
    """Add the track to the playback queue."""
    if artist and name:
        _LOGGER.debug("Adding: %s - %s (%s)", artist, name, uri)
    else:
        _LOGGER.debug("Adding: %s", uri)

    try:
        # GET /me/player
        playback_results = current_playback_with_retry("add")
        _LOGGER.debug(
            "Add track playback snapshot: %s", _playback_diagnostics(playback_results)
        )
        if playback_results is not None:
            was_paused = playback_results.get("is_playing") is False
            if was_paused:
                # No new URI/context: keep the paused song on this device.
                device_id = (playback_results.get("device") or {}).get("id")
                resume_kwargs = {"device_id": device_id} if device_id else {}
                try:
                    spotify_request(spotify.start_playback, **resume_kwargs)
                except spotipy.exceptions.SpotifyException as error:
                    if not is_sonos_device_restriction(error):
                        raise
                    target = spotify_sonos_target(playback_results)
                    speaker = (
                        find_playing_speaker(target, allow_paused=True)
                        if target
                        else None
                    )
                    if speaker is None:
                        return QueueResult(
                            "Paused restricted Sonos playback cannot be resumed safely."
                        )
                    speaker.play()
                _LOGGER.info("Resumed paused Spotify playback on its current device")

            # Queue on the same active session after requesting resume.
            queued = f"{artist} - {name}" if artist and name else uri
            try:
                spotify_request(spotify.add_to_queue, uri)
            except spotipy.exceptions.SpotifyException as error:
                if not is_sonos_device_restriction(error):
                    raise
                # Spotify's Web API cannot queue to a restricted Sonos player.
                # Only the independently authenticated Connect backend can do so.
                # Do not attempt a fallback for an unverified or paused session.
                try:
                    # A paused-session snapshot cannot authorize a Connect write.
                    if was_paused:
                        playback_results = wait_for_resumed_sonos_playback(
                            playback_results
                        )
                    _LOGGER.debug(
                        "Attempting guarded Connect queue fallback; paused=%s",
                        was_paused,
                    )
                    _LOGGER.debug("Queue path=connect error_class=restricted_device")
                    return _queue_via_connect(uri, playback_results, queued)
                except ConnectQueueError as queue_error:
                    return QueueResult(
                        f"Restricted Sonos queue fallback unavailable: {queue_error}"
                    )
            _LOGGER.debug("Queue path=spotify result=accepted")
            _LOGGER.info("Queued: %s", queued)
            if was_paused:
                return QueueResult(
                    f"Queued: {queued} (resumed paused playback)", QueueOutcome.ACCEPTED
                )
            return QueueResult(f"Queued: {queued}", QueueOutcome.ACCEPTED)

        # Spotify may hide paused sessions. Honor the !add request by
        # starting its track on the last verified nonrestricted device.
        hint = recent_playback_hint()
        if hint is not None:
            _LOGGER.info(
                "Add recovery candidate=%s type=%s restricted=%s",
                hint["name"],
                hint["type"],
                hint["restricted"],
            )
            if not hint["restricted"]:
                try:
                    spotify_request(
                        spotify.start_playback, device_id=hint["id"], uris=[uri]
                    )
                except spotipy.exceptions.SpotifyException as error:
                    _LOGGER.info(
                        "Add recovery result=rejected device=%s http_status=%s",
                        hint["name"],
                        error.http_status,
                    )
                    if error.http_status not in (403, 404):
                        raise
                else:
                    _LOGGER.info("Add recovery result=accepted device=%s", hint["name"])
                    queued = f"{artist} - {name}" if artist and name else uri
                    return QueueResult(
                        f"Started playback: {queued}", QueueOutcome.ACCEPTED
                    )
            else:
                _LOGGER.debug(
                    "Add recovery skipping restricted cached device=%s", hint["name"]
                )

        # GET /me/player/devices
        devices = spotify_request(spotify.devices)
        remaining = list((devices or {}).get("devices") or [])
        _LOGGER.debug(
            "Add fallback discovery: candidates=%s preferred_configured=%s",
            [
                {
                    "name": d.get("name"),
                    "type": d.get("type"),
                    "active": d.get("is_active"),
                    "restricted": d.get("is_restricted"),
                    "has_id": bool(d.get("id")),
                }
                for d in remaining
                if isinstance(d, dict)
            ],
            DEFAULT_DEVICE,
        )
        while remaining:
            target = select_fallback_device({"devices": remaining}, DEFAULT_DEVICE)
            if not target:
                break
            remaining.remove(target)
            _LOGGER.debug(
                "Attempting fallback playback on device %s; candidates left=%d",
                target.get("name"),
                len(remaining),
            )
            try:
                spotify_request(
                    spotify.start_playback, device_id=target["id"], uris=[uri]
                )
            except spotipy.exceptions.SpotifyException as error:
                if not is_sonos_device_restriction(error) and error.http_status != 404:
                    raise
                _LOGGER.info(
                    "Playback fallback unavailable: status=%s candidates_left=%d",
                    error.http_status,
                    len(remaining),
                )
                continue
            _LOGGER.info(
                "Add fallback result=accepted device=%s type=%s",
                target.get("name"),
                target.get("type"),
            )
            queued = f"{artist} - {name}" if artist and name else uri
            return QueueResult(f"Started playback: {queued}", QueueOutcome.ACCEPTED)
        _LOGGER.info("Add fallback result=no_usable_device")
        return QueueResult("No available devices to start playback.")
    except (
        spotipy.exceptions.SpotifyException,
        SpotifyOauthError,
        SpotifyAuthorizationRequired,
    ) as error:
        return QueueResult(spotify_error_message(error))
    except Exception:  # pylint: disable=broad-exception-caught
        _LOGGER.exception("Unexpected error during add to queue")
        return QueueResult("Failed to add track to queue.")


def _web_search_generation():
    """Capture the active Web grant before looking up Spotify metadata."""
    generation, disconnected = web_grant_store().state()
    if disconnected:
        raise GrantChanged()
    return generation


def _check_web_search_generation(generation):
    """Stop using search results when the original grant changed."""
    if _web_search_generation() != generation:
        raise GrantChanged()


def _spotify_metadata(generation, method, *args, **kwargs):
    """Discard metadata and errors from requests invalidated during Spotify I/O."""
    _check_web_search_generation(generation)
    try:
        return spotify_request(method, *args, **kwargs)
    finally:
        _check_web_search_generation(generation)


def _queue_search_result(generation, uri, artist, title):
    """Queue only results that still belong to the same Spotify authorization."""
    _check_web_search_generation(generation)
    return player_add_track(uri, artist, title)


def player_add_item_to_playback_queue(query):
    """Add the track to the playback queue if there are any search results"""
    try:
        generation = _web_search_generation()
        # Get the top result for the query: GET tracks.items[0].uri
        if query.startswith("spotify:track:"):
            track = _spotify_metadata(generation, spotify.track, query)
            return _queue_search_result(
                generation,
                query,
                ", ".join(artist["name"] for artist in track["artists"]),
                track["name"],
            )
        search_results = _spotify_metadata(
            generation, spotify.search, q=query, limit=1, type="track"
        )
        search_items = search_results["tracks"]["items"]

        if len(search_items) > 0:
            artist = search_items[0]["artists"][0]["name"]
            name = search_items[0]["name"]
            uri = search_items[0]["uri"]
            _LOGGER.debug("Artist: %s, name: %s, uri: %s", artist, name, uri)
            return _queue_search_result(generation, uri, artist, name)

        _LOGGER.debug("No search results")
        return QueueResult("No search results.")
    except (
        spotipy.exceptions.SpotifyException,
        SpotifyOauthError,
        SpotifyAuthorizationRequired,
        GrantChanged,
    ) as error:
        return QueueResult(spotify_error_message(error))
    except Exception:  # pylint: disable=broad-exception-caught
        _LOGGER.exception("Unexpected error during add to queue")
        return QueueResult("Failed to add track to queue.")


def player_skip_to_next():
    """Skip to next track"""
    return spotify_action_with_soco_fallback(
        spotify_action=spotify.next_track,
        soco_action=lambda speaker: speaker.next(),
        action_name="skip to next track",
    )


def player_pause_playback():
    """Pause playback"""
    return spotify_action_with_soco_fallback(
        spotify_action=spotify.pause_playback,
        soco_action=lambda speaker: speaker.pause(),
        action_name="pause playback",
    )


def get_now_playing_embed():  # pylint: disable=too-many-locals, too-many-statements
    """Try to get now playing info from Spotify, fall back to SoCo."""
    _LOGGER.debug("Checking Spotify current playback...")
    spotify_problem = None
    playback = None
    # Try Spotify first
    try:
        playback = spotify_request(spotify.current_playback)
        if playback is not None:
            remember_playback(playback)
        if playback is None:
            _LOGGER.debug("Spotify returned no playback (None)")
            raise ValueError("No active Spotify playback")

        item = playback.get("item")
        if not item:
            _LOGGER.debug("Spotify playback has no 'item' field")
            raise ValueError("Spotify playback item missing.")

        artist = ", ".join(a["name"] for a in item["artists"])
        title = item["name"]
        album = item["album"]["name"]
        url = item["external_urls"]["spotify"]
        image_url = item["album"]["images"][0]["url"]
        progress_ms = playback["progress_ms"]
        duration_ms = item["duration_ms"]
        device = playback.get("device", {}).get("name", "Unknown Device")
        is_playing = playback.get("is_playing", False)

        _LOGGER.info(
            "Spotify: '%s' by %s [%s] on %s — %d ms into %d ms",
            title,
            artist,
            album,
            device,
            progress_ms,
            duration_ms,
        )

        # Compute progress
        progress_min = int(progress_ms / 60000)
        progress_sec = int((progress_ms % 60000) / 1000)
        duration_min = int(duration_ms / 60000)
        duration_sec = int((duration_ms % 60000) / 1000)

        status_emoji = "▶️" if is_playing else "⏸️"

        # Best-effort queue position via context
        context = playback.get("context")
        context_type = context.get("type") if isinstance(context, dict) else ""
        queue_info = f"📦 Context: *{context_type}*" if context_type else ""

        description = (
            f"{status_emoji} **Now Playing on {device}:** [{artist} – {title}]({url})\n"
            f"💿 Album: *{album}*\n"
            f"⏱️ {progress_min}:{progress_sec:02d} / {duration_min}:{duration_sec:02d}\n"
            f"{queue_info}"
        )

        embed = discord.Embed(description=description)
        embed.set_thumbnail(url=image_url)
        return embed

    # Best-effort Spotify lookup: fall back to Sonos on any API or payload error.
    except (
        SpotifyOauthError,
        SpotifyAuthorizationRequired,
        spotipy.exceptions.SpotifyException,
    ) as error:
        spotify_problem = spotify_error_message(error)
    except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        _LOGGER.debug("Spotify now playing lookup failed: %s", type(error).__name__)

    # Only show Sonos metadata when a unique room can be identified.
    _LOGGER.debug("Trying Sonos fallback...")
    try:
        target = spotify_sonos_target(playback) if isinstance(playback, dict) else None
        speaker = find_playing_speaker(target) if target else find_playing_speaker()
        if not speaker:
            _LOGGER.debug("No Sonos speaker found")
            return None

        track_info = speaker.get_current_track_info()
        title = track_info.get("title", "Unknown Title")
        artist = track_info.get("artist", "Unknown Artist")
        album = track_info.get("album", "Unknown Album")
        duration = track_info.get("duration", 0)
        position = speaker.get_current_transport_info().get("current_position", "0:00")
        album_art_uri = track_info.get("album_art_uri", "")
        album_art_url = (
            speaker.get_album_art_full_uri(album_art_uri) if album_art_uri else None
        )

        device = speaker.player_name

        _LOGGER.info(
            "Sonos: '%s' by %s [%s] on %s (%s / %s)",
            title,
            artist,
            album,
            device,
            position,
            duration,
        )

        description = (
            f"📡 **Sonos Playback on {device}:** {artist} – {title}\n"
            f"💿 Album: *{album}*\n"
            f"⏱️ {position} / {duration}"
        )

        embed = discord.Embed(description=description)
        if album_art_url:
            embed.set_thumbnail(url=album_art_url)
        return embed

    # A failed fallback must not interrupt the Discord command.
    except Exception as e:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        _LOGGER.debug("SoCo now playing fallback failed: %s", e)

    if spotify_problem:
        return discord.Embed(description=f"❌ {spotify_problem}")

    return None


AUTOCOMPLETE_DEBOUNCE = 0.15
AUTOCOMPLETE_BUDGET = 1.5
_AUTOCOMPLETE_LATEST: dict[int, tuple[str, object]] = {}
_AUTOCOMPLETE_SEARCH: tuple[tuple[str, str], asyncio.Task] | None = None


def _discard_stale_searches(generation):
    """Drop pending requests from former grants while their worker winds down."""
    for requester, request in list(_AUTOCOMPLETE_LATEST.items()):
        if request[0] != generation:
            del _AUTOCOMPLETE_LATEST[requester]


async def _search_track_choices(generation, current):
    """Fetch one set of choices and keep errors out of optional suggestions."""
    try:
        results = await asyncio.to_thread(
            _spotify_metadata,
            generation,
            spotify.search,
            q=current,
            limit=5,
            type="track",
        )
    except GrantChanged:
        return []
    except (
        spotipy.exceptions.SpotifyException,
        SpotifyOauthError,
        SpotifyAuthorizationRequired,
        OSError,
    ) as error:
        spotify_error_message(error)
        return []
    tracks = (results or {}).get("tracks", {}).get("items", [])
    return [
        app_commands.Choice(
            name=(label if len(label) <= 100 else label[:97] + "..."),
            value=track["uri"],
        )
        for track in tracks
        if (label := f"{track['artists'][0]['name']} - {track['name']}")
    ]


async def _latest_track_choices(requester, request, current):
    """Wait for the sole worker while this interaction is still current."""
    global _AUTOCOMPLETE_SEARCH  # pylint: disable=global-statement
    generation = request[0]
    key = generation, current
    while _AUTOCOMPLETE_LATEST.get(requester) is request:
        _check_web_search_generation(generation)
        active = _AUTOCOMPLETE_SEARCH
        if active is None:
            search = asyncio.create_task(_search_track_choices(generation, current))
            active = _AUTOCOMPLETE_SEARCH = key, search

            def forget(completed):
                """Release the worker slot even if all waiting interactions expired."""
                global _AUTOCOMPLETE_SEARCH  # pylint: disable=global-statement
                _AUTOCOMPLETE_SEARCH = None
                if not completed.cancelled() and completed.exception() is not None:
                    _LOGGER.warning("Spotify autocomplete search failed")

            search.add_done_callback(forget)
        active_key, search = active
        await asyncio.wait((search,))
        if active_key == key and _AUTOCOMPLETE_LATEST.get(requester) is request:
            _check_web_search_generation(generation)
            return search.result()
    return []


async def autocomplete_tracks(interaction: discord.Interaction, current: str):
    """Debounce stale input and search the latest query within the response budget."""
    requester = interaction.user.id
    request = None
    current = current.strip()
    if not current:
        _AUTOCOMPLETE_LATEST.pop(requester, None)
        return []
    try:
        request = _web_search_generation(), object()
        _AUTOCOMPLETE_LATEST[requester] = request
        async with asyncio.timeout(AUTOCOMPLETE_BUDGET):
            await asyncio.sleep(AUTOCOMPLETE_DEBOUNCE)
            return await _latest_track_choices(requester, request, current)
    except (TimeoutError, KeyError, TypeError, IndexError, GrantChanged):
        return []
    finally:
        if request is not None and _AUTOCOMPLETE_LATEST.get(requester) is request:
            _AUTOCOMPLETE_LATEST.pop(requester, None)


@bot.tree.command(name="add", description="Add a song to the Spotify queue")
@app_commands.describe(query="Search for a song")
@app_commands.autocomplete(query=autocomplete_tracks)
async def add_slash(
    interaction: discord.Interaction, query: str
):  # pylint: disable=too-many-statements
    """Slash command to queue a Spotify track by URI or search string.

    If the input is a Spotify URI, it will be queued directly.
    If it's a plain search string, the bot will show a dropdown of top results.
    """
    _LOGGER.debug("/add command by %s", interaction.user.name)

    def truncate(text: str, max_length: int = 100) -> str:
        return text if len(text) <= max_length else text[:97] + "..."

    # If input is already a URI, defer before a potentially slow Connect write.
    if query.startswith("spotify:track:"):
        await interaction.response.defer()
        try:
            generation = _web_search_generation()
            track = await asyncio.to_thread(
                _spotify_metadata, generation, spotify.track, query
            )
            title = track["name"]
            artist = ", ".join(a["name"] for a in track["artists"])
            result = await asyncio.to_thread(
                _queue_search_result, generation, query, artist, title
            )
            await send_queue_followup(interaction, result)
        except (
            spotipy.exceptions.SpotifyException,
            SpotifyOauthError,
            SpotifyAuthorizationRequired,
            GrantChanged,
        ) as error:
            await interaction.followup.send(
                f"❌ {spotify_error_message(error)}", ephemeral=True
            )
        return

    await interaction.response.defer()
    try:
        generation = _web_search_generation()
        results = await asyncio.to_thread(
            _spotify_metadata,
            generation,
            spotify.search,
            q=query,
            limit=5,
            type="track",
        )
        _check_web_search_generation(generation)
        tracks = results.get("tracks", {}).get("items", [])

        if not tracks:
            await interaction.followup.send("❌ No results found.", ephemeral=True)
            return

        class FallbackDropdown(
            discord.ui.Select
        ):  # pylint: disable=too-few-public-methods
            """Dropdown UI component for letting the user select from search results."""

            def __init__(self, parent_view: discord.ui.View):
                options = [
                    discord.SelectOption(
                        label=truncate(
                            f"{track['artists'][0]['name']} - {track['name']}"
                        ),
                        value=track["uri"],
                    )
                    for track in tracks
                ]
                super().__init__(
                    placeholder="Select a track to queue",
                    min_values=1,
                    max_values=1,
                    options=options,
                )
                self.parent_view = parent_view
                self.submitting = False
                self.disabled = False

            async def callback(self, interaction_dropdown: discord.Interaction):
                """Only the requester can select and queue a track."""
                if interaction_dropdown.user.id != interaction.user.id:
                    await interaction_dropdown.response.send_message(
                        "Only the requester can select a track.", ephemeral=True
                    )
                    return
                if self.submitting or self.disabled:
                    await interaction_dropdown.response.send_message(
                        "This selection is already being processed.", ephemeral=True
                    )
                    return
                self.submitting = True
                uri = self.values[0]
                try:
                    await interaction_dropdown.response.defer()
                    track = await asyncio.to_thread(
                        _spotify_metadata, generation, spotify.track, uri
                    )
                    title = track["name"]
                    artist = ", ".join(a["name"] for a in track["artists"])
                    result = await asyncio.to_thread(
                        _queue_search_result, generation, uri, artist, title
                    )
                    self.disabled = result.outcome is not QueueOutcome.REJECTED
                    await send_queue_followup(interaction_dropdown, result)
                    if self.disabled:
                        self.parent_view.stop()
                        await interaction_dropdown.message.edit(view=self.parent_view)
                        await interaction_dropdown.message.delete(delay=10)
                except (
                    spotipy.exceptions.SpotifyException,
                    SpotifyOauthError,
                    SpotifyAuthorizationRequired,
                    GrantChanged,
                ) as error:
                    await interaction_dropdown.followup.send(
                        f"❌ {spotify_error_message(error)}", ephemeral=True
                    )
                finally:
                    self.submitting = False

        class FallbackDropdownView(
            discord.ui.View
        ):  # pylint: disable=too-few-public-methods
            """Encapsulates the fallback dropdown in a Discord UI view."""

            message: discord.Message | None

            def __init__(self):
                super().__init__()
                self.message = None

        view = FallbackDropdownView()
        view.add_item(FallbackDropdown(parent_view=view))
        view.message = await interaction.followup.send(
            "Select a track:", view=view, ephemeral=True, wait=True
        )

    except (
        spotipy.exceptions.SpotifyException,
        SpotifyOauthError,
        SpotifyAuthorizationRequired,
        GrantChanged,
    ) as error:
        await interaction.followup.send(
            f"❌ {spotify_error_message(error)}", ephemeral=True
        )


@bot.tree.command(name="pause", description="Pause the current playback")
async def pause_slash(interaction: discord.Interaction):
    """Slash command to pause Spotify playback."""
    _LOGGER.debug("/pause command by %s", interaction.user.name)
    await interaction.response.defer(ephemeral=True)
    response = await asyncio.to_thread(player_pause_playback)
    await interaction.followup.send(
        "✅ Paused playback." if response == "✅" else f"❌ {response}",
        ephemeral=True,
    )


@bot.tree.command(name="next", description="Skip to the next track")
async def next_slash(interaction: discord.Interaction):
    """Slash command to skip to the next track on Spotify."""
    _LOGGER.debug("/next command by %s", interaction.user.name)
    await interaction.response.defer(ephemeral=True)
    response = await asyncio.to_thread(player_skip_to_next)
    await interaction.followup.send(
        "✅ Skipped to next track." if response == "✅" else f"❌ {response}",
        ephemeral=True,
    )


@bot.tree.command(name="np", description="Show the currently playing track")
async def np_slash(interaction: discord.Interaction):
    """Slash command to show the currently playing track."""
    _LOGGER.debug("/np command by %s", interaction.user.name)
    await interaction.response.defer(ephemeral=True)
    embed = await asyncio.to_thread(get_now_playing_embed)
    if embed:
        await interaction.followup.send(embed=embed)
    else:
        await interaction.followup.send("❌ Nothing is playing.")


async def main():
    """Initialize and start the bot."""
    _LOGGER.info("Björnify version: %s", __version__)
    await bot.start(DISCORD_BOT_TOKEN)


async def shutdown():
    """Handle graceful shutdown of the bot."""
    _LOGGER.info("Received stop signal. Shutting down gracefully...")
    for task in (bot.spotify_monitor_task, bot.spotify_local_state_task):
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    await bot.close()
    server = getattr(bot, "spotify_callback_server", None)
    if server is not None:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
    _LOGGER.info("Shutdown complete")
    for log_handler in logging.getLogger().handlers:
        log_handler.flush()


def handle_signal(*_):
    """Signal handler that initiates bot shutdown."""
    asyncio.create_task(shutdown())


def run_bot():
    """Run the bot and set up signal handlers."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, handle_signal)
    try:
        loop.run_until_complete(main())
    finally:
        _LOGGER.debug("Cleaning up asyncio loop")
        loop.close()


if __name__ == "__main__":
    run_bot()
