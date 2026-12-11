"""Headless Spotify OAuth and an explicit one-time authorization helper.

The Discord bot never prompts for browser input. Run this file interactively
inside the container to create or renew the six-month Spotify authorization.
"""

import getpass
import hmac
import json
import logging
import os
import secrets
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests
import spotipy
from requests.adapters import HTTPAdapter
from spotify_grant_store import GrantChanged, GrantStore, write_private_json
from spotify_requests import web_api_cooldown
from spotipy.exceptions import SpotifyException, SpotifyOauthError
from spotipy.oauth2 import CacheFileHandler, SpotifyOAuth
from urllib3.util.retry import Retry

DEFAULT_REDIRECT_URI = "http://127.0.0.1:3000"
TOKEN_CACHE_PATH = Path("/app/secrets/spotipy_token.cache")
# Björnify controls playback; it does not need access to saved libraries.
# SpotifyOAuth accepts a list of scopes directly.
SCOPE = [
    "user-read-playback-state",
    "user-modify-playback-state",
]
AUTHORIZE_COMMAND = "docker exec -it bjornify python /app/spotify_auth.py authorize"
DIAGNOSTICS_COMMAND = "docker exec bjornify python /app/spotify_auth.py diagnostics"
WEB_REFRESH_LIFETIME = 180 * 24 * 60 * 60
REAUTH_MESSAGE = "Spotify authorization required; the bot owner must reconnect Spotify."


class SpotifyAuthorizationRequired(RuntimeError):
    """The saved authorization is missing, revoked, or expired."""


class PrivateTokenCache(CacheFileHandler):
    """Store private Web OAuth credentials only for the current authorization."""

    def __init__(self, cache_path):
        super().__init__(cache_path=cache_path)
        self.store = GrantStore(cache_path)
        self._write = ContextVar("spotify_web_cache_write", default=None)

    def get_cached_token(self):
        """Treat a locally disconnected grant as absent even during file cleanup."""
        return None if self.store.state()[1] else super().get_cached_token()

    @contextmanager
    def writing(self, generation, *, authorize=False, authorized_at=None):
        """Attach provenance and a generation to Spotipy's synchronous save."""
        context = self._write.set((generation, authorize, authorized_at))
        try:
            yield
        finally:
            self._write.reset(context)

    def save_token_to_cache(self, token_info):
        """Atomically save credentials and keep original authorization time."""
        context = self._write.get()
        if context is None:
            context = self.store.state()[0], False, None
        generation, authorize, authorized_at = context
        # Only the local authorization exchange supplies this provenance.
        token_info.pop("authorized_at", None)
        if authorized_at is not None:
            token_info["authorized_at"] = authorized_at
        self.store.commit(
            generation,
            lambda: write_private_json(self.store.path, token_info),
            authorize=authorize,
        )


class HeadlessSpotifyOAuth(SpotifyOAuth):
    """Never try to read from a bot's non-interactive standard input."""

    authorization_generation = None

    def get_auth_response(self, open_browser=None):
        """Guide the owner to the explicit CLI instead of blocking."""
        raise SpotifyAuthorizationRequired(REAUTH_MESSAGE)

    def get_access_token(self, code=None, as_dict=True, check_cache=True):
        """Record original consent only during an explicit authorization."""
        if code is None:
            return super().get_access_token(as_dict=as_dict, check_cache=check_cache)
        cache = self.cache_handler
        generation = self.authorization_generation
        if generation is None:
            generation = cache.store.state()[0]
        cache.store.check(generation)
        with cache.writing(generation, authorize=True, authorized_at=int(time.time())):
            return super().get_access_token(
                code=code, as_dict=as_dict, check_cache=False
            )

    def refresh_access_token(self, refresh_token):
        """Preserve provenance and discard only a definitively invalid grant."""
        cache = self.cache_handler
        store = cache.store
        generation = store.state()[0]
        with store.refresh_lock():
            try:
                store.check(generation)
                current = cache.get_cached_token() or {}
                active_refresh = current.get("refresh_token")
                if not active_refresh:
                    raise SpotifyAuthorizationRequired(REAUTH_MESSAGE)
                if active_refresh != refresh_token:
                    return current  # Another caller already rotated the token.
                store.check(generation)
                with cache.writing(
                    generation, authorized_at=current.get("authorized_at")
                ):
                    return super().refresh_access_token(active_refresh)
            except SpotifyOauthError as error:
                if error.error != "invalid_grant":
                    raise
                try:
                    store.commit(generation, lambda: store.path.unlink(missing_ok=True))
                except GrantChanged:
                    pass  # The failed request targeted older credentials.
                raise SpotifyAuthorizationRequired(REAUTH_MESSAGE) from None
            except GrantChanged:
                raise SpotifyAuthorizationRequired(REAUTH_MESSAGE) from None


def web_grant_store():
    """Use the state file beside the Web API OAuth cache."""
    return GrantStore(TOKEN_CACHE_PATH)


def locally_disconnected():
    """Check the persisted opt-out without requesting a token."""
    return web_grant_store().state()[1]


def web_grant_status():
    """Describe only local cache readiness and prospective refresh expiry."""
    cache = PrivateTokenCache(cache_path=str(TOKEN_CACHE_PATH))
    try:
        generation, disconnected = cache.store.state()
        saved = cache.get_cached_token()
        cache.store.check(generation)
    except (OSError, ValueError, TypeError, KeyError):
        return "Local grant status unknown. Refresh expiry unknown."
    if disconnected:
        return "Locally disconnected. Use /spotify connect. Refresh expiry unknown."
    if not saved:
        return "No readable local grant. Use /spotify connect. Refresh expiry unknown."
    if not isinstance(saved, dict) or not saved.get("refresh_token"):
        return "Local grant incomplete. Use /spotify connect. Refresh expiry unknown."
    ready = "access token needs refresh"
    if (
        saved.get("access_token")
        and isinstance(saved.get("expires_at"), (int, float))
        and saved["expires_at"] > time.time() + 60
    ):
        ready = "access token current by local clock"
    timestamp = saved.get("authorized_at")
    expiry = "unknown"
    if (
        isinstance(timestamp, int)
        and not isinstance(timestamp, bool)
        and 0 < timestamp <= time.time()
    ):
        deadline = datetime.fromtimestamp(timestamp + WEB_REFRESH_LIFETIME, UTC)
        expiry = f"estimated {deadline:%Y-%m-%d %H:%M} UTC"
    return f"Local grant saved ({ready}). Refresh expiry {expiry}."


def redirect_uri_from_environment():
    """Validate the browser redirect using Spotify's current URI policy."""
    uri = os.getenv("SPOTIPY_REDIRECT_URI", DEFAULT_REDIRECT_URI)
    parsed = urlsplit(uri)
    has_invalid_parts = (
        parsed.username is not None
        or parsed.password is not None
        or bool(parsed.query)
        or bool(parsed.fragment)
    )
    is_loopback_http = parsed.scheme == "http" and parsed.hostname in {
        "127.0.0.1",
        "::1",
    }
    if (
        parsed.hostname == "localhost"
        or not parsed.netloc
        or has_invalid_parts
        or not (parsed.scheme == "https" or is_loopback_http)
    ):
        raise ValueError(
            "Invalid SPOTIPY_REDIRECT_URI. Register a matching HTTPS URL or "
            "http://127.0.0.1:3000 in the Spotify Developer Dashboard; "
            "'localhost' is no longer supported."
        )
    return uri


def make_auth_manager(state=None):
    """Share identical redirect, scope, and token cache for CLI and bot."""
    # Spotipy logs complete OAuth form bodies at DEBUG.
    logging.getLogger("spotipy.oauth2").disabled = True
    client_id = os.getenv("SPOTIPY_CLIENT_ID")
    client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise ValueError("SPOTIPY_CLIENT_ID and SPOTIPY_CLIENT_SECRET are required.")
    manager = HeadlessSpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri_from_environment(),
        scope=SCOPE,
        state=state,
        open_browser=False,
        cache_handler=PrivateTokenCache(cache_path=str(TOKEN_CACHE_PATH)),
    )
    if state is not None:
        manager.authorization_generation = manager.cache_handler.store.state()[0]
    return manager


class SpotifyWebAdapter(HTTPAdapter):  # pylint: disable=too-few-public-methods
    """Check again at dispatch, after Spotipy has resolved its access token."""

    def send(self, request, **kwargs):
        """Suppress outbound requests even if OAuth delayed their dispatch."""
        web_api_cooldown.check()
        return super().send(request, **kwargs)


def make_spotify_client(auth_manager=None):
    """Use one retry policy for the bot and CLI, without hidden 429 retries.

    Spotify's Retry-After header can trigger urllib3's default 429 retry even
    when 429 is absent from status_forcelist. Only retry transient GET 5xx:
    a playback write must never be implicitly replayed by the HTTP adapter.
    """
    logging.getLogger("spotipy.client").disabled = True
    session = requests.Session()
    retry = Retry(
        total=2,
        connect=1,
        read=False,
        other=0,
        status=2,
        allowed_methods=frozenset({"GET"}),
        status_forcelist=(500, 502, 503, 504),
        respect_retry_after_header=False,
        raise_on_status=False,
        backoff_factor=0.4,
    )
    session.mount("https://", SpotifyWebAdapter(max_retries=retry))
    return spotipy.Spotify(
        auth_manager=auth_manager or make_auth_manager(),
        requests_session=session,
    )


def summarize_diagnostics(devices, playback):
    """Summarize playback without printing device identifiers or credentials."""
    available = (devices or {}).get("devices") or []
    result = {
        "devices": [
            {
                "name": device.get("name"),
                "type": device.get("type"),
                "is_active": device.get("is_active"),
                "is_restricted": device.get("is_restricted"),
                "device_id_available": bool(device.get("id")),
                "supports_volume": device.get("supports_volume"),
                "volume_percent": device.get("volume_percent"),
            }
            for device in available
            if isinstance(device, dict)
        ],
        "current_playback": None,
    }
    if playback is not None:
        item = playback.get("item") or {}
        device = playback.get("device") or {}
        result["current_playback"] = {
            "device_name": device.get("name"),
            "device_type": device.get("type"),
            "is_playing": playback.get("is_playing"),
            "track": item.get("name"),
            "artists": [artist.get("name") for artist in item.get("artists") or []],
            "progress_ms": playback.get("progress_ms"),
            "duration_ms": item.get("duration_ms"),
            "context_type": (playback.get("context") or {}).get("type"),
            "actions": playback.get("actions"),
        }
    return result


def show_diagnostics(full=False):
    """Inspect current Spotify devices and playback using the saved OAuth grant."""
    client = make_spotify_client()
    devices = client.devices()
    playback = client.current_playback()
    if full:
        print("=== AVAILABLE DEVICES ===")
        print(json.dumps(devices, indent=2, ensure_ascii=False))
        print("=== CURRENT PLAYBACK ===")
        print(json.dumps(playback, indent=2, ensure_ascii=False))
    else:
        print(
            json.dumps(
                summarize_diagnostics(devices, playback),
                indent=2,
                ensure_ascii=False,
            )
        )


def authorize_interactively():
    """Exchange a manually copied redirect URL for a new cached token."""
    if not sys.stdin.isatty():
        raise ValueError("Run authorization from a terminal with docker exec -it.")
    state = secrets.token_urlsafe(32)
    manager = make_auth_manager(state=state)

    print("Open this Spotify authorization link in your browser:")
    print(manager.get_authorize_url())
    print()
    print(
        "After consenting, copy the FULL redirected URL from the address bar. "
        "With a loopback redirect, the browser may show 'connection refused'; "
        "the URL still contains the authorization code."
    )
    response_url = getpass.getpass("Paste redirected URL (hidden input): ").strip()

    received = urlsplit(response_url)
    expected = urlsplit(manager.redirect_uri)
    if (
        received.scheme != expected.scheme
        or received.netloc != expected.netloc
        or (received.path or "/") != (expected.path or "/")
    ):
        raise ValueError("Redirect URL does not match the registered callback.")

    returned_state, code = manager.parse_auth_response_url(response_url)
    if not returned_state or not hmac.compare_digest(state, returned_state):
        raise ValueError("Spotify OAuth state mismatch. Start authorization again.")
    if not code:
        raise ValueError("Spotify did not return an authorization code.")

    manager.get_access_token(code=code, check_cache=False, as_dict=False)
    print(
        "Spotify authorization saved. Restart the Björnify container to "
        "reload the authorization if any commands still fail."
    )


def main(argv=None):
    """Run only explicitly requested operations, including via the unified CLI."""
    args = sys.argv[1:] if argv is None else argv
    if args not in (["authorize"], ["diagnostics"], ["diagnostics", "--full"]):
        print(
            f"Usage: {AUTHORIZE_COMMAND} OR {DIAGNOSTICS_COMMAND} [--full]",
            file=sys.stderr,
        )
        return 2
    # Prevent creation of a world-readable token file when a new cache is saved.
    os.umask(0o077)
    try:
        if args[0] == "authorize":
            authorize_interactively()
        else:
            show_diagnostics(full="--full" in args)
    except SpotifyOauthError as error:
        detail = (
            "Spotify OAuth client configuration was rejected."
            if error.error == "invalid_client"
            else "Spotify OAuth request failed."
        )
        print(detail, file=sys.stderr)
        return 1
    except SpotifyException as error:
        print(
            f"Spotify diagnostics failed: HTTP {error.http_status}.",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, SpotifyAuthorizationRequired) as error:
        print(f"Spotify command failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
