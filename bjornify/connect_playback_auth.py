"""Spotify Connect device-code grant, separate from Björnify Web API OAuth.

This helper never starts playback. It stores a streaming-only Spotify
desktop-client grant in /app/secrets (persistent volume).
Never copy the cache into a repository or paste tokens into chat.
"""

import importlib
import json
import os
import sys
import time
from pathlib import Path

import requests
from spotify_grant_store import GrantChanged, GrantStore, write_private_json

# The Spotify desktop client identity used by librespot's Linux SessionConfig.
# Spotify currently enables the OAuth device-code flow for this client.
PLAYBACK_CLIENT_ID = "65b708073fc0480ea92a077233ca87bd"
DEVICE_AUTHORIZE_URL = "https://accounts.spotify.com/oauth2/device/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
CACHE_PATH = Path(
    os.environ.get(
        "BJORNIFY_CONNECT_TOKEN_CACHE_PATH",
        "/app/secrets/spotify_connect_playback.cache",
    )
)
REQUEST_TIMEOUT = (4, 12)
MAX_RESPONSE_BYTES = 16 * 1024
REFRESH_MARGIN_SECONDS = 90
MAX_PAIRING_SECONDS = 600
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
KNOWN_ERRORS = {
    "authorization_pending",
    "slow_down",
    "access_denied",
    "expired_token",
    "invalid_grant",
    "invalid_scope",
    "invalid_client",
    "unauthorized_client",
}


class PlaybackGrantRequired(ValueError):
    """The saved Connect grant is missing, expired or revoked."""


class PlaybackOAuthConfigurationError(ValueError):
    """Spotify rejected the Connect OAuth client configuration."""


class PlaybackOAuthUnavailable(ValueError):
    """Connect token refresh failed without invalidating the saved grant."""


def connect_fallback_enabled():
    """Report the existing queue-only switch."""
    return os.getenv("BJORNIFY_CONNECT_ENABLED", "true").lower() in {"true", "1", "yes"}


def grant_store():
    """Use the state file beside the independent Connect authorization cache."""
    return GrantStore(CACHE_PATH)


def spotify_post(url, fields):
    """Submit only form fields to fixed Spotify OAuth endpoints."""
    if url not in (DEVICE_AUTHORIZE_URL, TOKEN_URL):
        raise ValueError("Unexpected OAuth endpoint.")
    response = requests.post(
        url,
        data=fields,
        timeout=REQUEST_TIMEOUT,
        allow_redirects=False,
    )
    if len(response.content) > MAX_RESPONSE_BYTES:
        raise ValueError("OAuth response exceeded the configured size limit.")
    if response.status_code not in (200, 400, 401):
        raise ValueError("Unexpected OAuth HTTP status.")
    body = response.json()
    if not isinstance(body, dict):
        raise TypeError("Unexpected OAuth response format.")
    if response.status_code != 200:
        reason = body.get("error")
        if reason not in KNOWN_ERRORS or (
            response.status_code == 401
            and reason not in ("invalid_client", "unauthorized_client")
        ):
            raise ValueError("Spotify denied the OAuth request.")
        return {"error": reason}
    return body


def save_grant(payload, *, old_refresh_token=None, generation=None):
    """Atomically save a streaming grant without disclosing credentials."""
    access = payload.get("access_token")
    refresh = payload.get("refresh_token") or old_refresh_token
    scopes = payload.get("scope", "streaming")
    granted = scopes.split() if isinstance(scopes, str) else []
    lifetime = payload.get("expires_in", 0)
    if not isinstance(access, str) or not access:
        raise ValueError("No access token in OAuth reply.")
    if not isinstance(refresh, str) or not refresh:
        raise ValueError("No refresh token in OAuth reply.")
    if "streaming" not in granted or not isinstance(lifetime, int) or lifetime <= 0:
        raise ValueError("OAuth grant lacks required streaming permission or expiry.")
    record = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": time.time() + lifetime,
        "scope": " ".join(granted),
    }
    store = grant_store()
    if generation is None:
        generation = store.state()[0]
    store.commit(
        generation,
        lambda: write_private_json(CACHE_PATH, record),
        authorize=old_refresh_token is None,
    )
    return record


def read_grant():
    """Load only from the dedicated Spotify Connect playback cache."""
    if grant_store().state()[1]:
        raise PlaybackGrantRequired("Connect playback is locally disconnected.")
    try:
        with CACHE_PATH.open(encoding="utf-8") as file:
            payload = json.load(file)
    except FileNotFoundError:
        raise PlaybackGrantRequired(
            "No saved Spotify Connect playback grant."
        ) from None
    if not isinstance(payload, dict):
        raise TypeError("Invalid experimental playback grant.")
    return payload


def valid_grant():
    """Refresh the temporary access token when close to expiration."""
    store = grant_store()
    generation = store.state()[0]
    with store.refresh_lock():
        store.check(generation)
        data = read_grant()
        refresh = data.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise PlaybackGrantRequired("The saved Connect grant needs pairing.")
        expires_at = data.get("expires_at")
        if (
            isinstance(expires_at, (int, float))
            and expires_at > time.time() + REFRESH_MARGIN_SECONDS
            and data.get("access_token")
            and "streaming" in str(data.get("scope", "")).split()
        ):
            store.check(generation)
            return data
        try:
            refreshed = spotify_post(
                TOKEN_URL,
                {
                    "client_id": PLAYBACK_CLIENT_ID,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                },
            )
            reason = refreshed.get("error")
            if reason in ("invalid_grant", "expired_token"):
                store.commit(generation, lambda: CACHE_PATH.unlink(missing_ok=True))
                raise PlaybackGrantRequired(
                    "The Connect refresh grant expired or was revoked."
                )
            if reason in ("invalid_client", "unauthorized_client"):
                raise PlaybackOAuthConfigurationError(
                    "Spotify rejected the Connect OAuth client."
                )
            if reason is not None:
                raise PlaybackOAuthUnavailable(
                    "Spotify Connect refresh is temporarily unavailable."
                )
            return save_grant(
                refreshed, old_refresh_token=refresh, generation=generation
            )
        except (PlaybackGrantRequired, PlaybackOAuthConfigurationError, GrantChanged):
            raise
        except (ValueError, TypeError, OSError, requests.RequestException) as error:
            raise PlaybackOAuthUnavailable(
                "Spotify Connect refresh is temporarily unavailable."
            ) from error


def begin_pairing():
    """Request a short-lived desktop playback pairing challenge, without CLI input."""
    result = spotify_post(
        DEVICE_AUTHORIZE_URL,
        {"client_id": PLAYBACK_CLIENT_ID, "scope": "streaming"},
    )
    if "error" in result:
        raise ValueError("Playback pairing unavailable: " + result["error"])
    device_code = result.get("device_code")
    user_code = result.get("user_code")
    lifetime = result.get("expires_in")
    interval = result.get("interval", 5)
    code_ok = isinstance(device_code, str) and bool(device_code)
    user_ok = isinstance(user_code, str) and user_code.isalnum()
    expiry_ok = isinstance(lifetime, int) and 0 < lifetime <= 3600
    interval_ok = isinstance(interval, int) and 0 < interval <= 60
    if not (code_ok and user_ok and expiry_ok and interval_ok):
        raise ValueError("Spotify returned an invalid pairing challenge.")
    return {
        "device_code": device_code,
        "user_code": user_code,
        "expires_in": min(lifetime, MAX_PAIRING_SECONDS),
        "interval": interval,
    }


def poll_pairing(device_code):
    """Make one polling attempt; no token is persisted until Spotify approves."""
    if not isinstance(device_code, str) or not device_code:
        raise ValueError("Invalid playback pairing state.")
    return spotify_post(
        TOKEN_URL,
        {
            "client_id": PLAYBACK_CLIENT_ID,
            "grant_type": GRANT_TYPE,
            "device_code": device_code,
        },
    )


def authorize():
    """Pair desktop playback interactively while reusing the Discord-safe flow."""
    if not sys.stdin.isatty():
        raise ValueError("Run authorize interactively with docker exec -it.")
    store = grant_store()
    generation = store.state()[0]
    challenge = begin_pairing()
    store.check(generation)
    print("Open https://spotify.com/pair and enter this temporary code:")
    print(challenge["user_code"])
    print(
        "Approve Spotify playback authentication; Web API authorization stays separate."
    )
    interval = challenge["interval"]
    deadline = time.monotonic() + challenge["expires_in"]
    while time.monotonic() < deadline:
        time.sleep(min(interval, max(0, deadline - time.monotonic())))
        store.check(generation)
        if time.monotonic() >= deadline:
            break
        result = poll_pairing(challenge["device_code"])
        if time.monotonic() >= deadline:
            break
        if "error" not in result:
            save_grant(result, generation=generation)
            print("PASS: isolated playback grant saved. No playback commands sent.")
            return
        if result["error"] == "authorization_pending":
            continue
        if result["error"] == "slow_down":
            interval += 5
            continue
        raise ValueError("Playback pairing failed: " + result["error"])
    raise ValueError("Playback pairing expired; start authorize again.")


def grant_status():
    """Report only local cache readiness without contacting Spotify."""
    try:
        grant = read_grant()
    except PlaybackGrantRequired:
        return "No local grant. Pair Spotify Connect playback.", False
    except (ValueError, TypeError, OSError, KeyError):
        return "Local grant status unknown.", False
    if (
        not isinstance(grant.get("refresh_token"), str)
        or not grant["refresh_token"]
        or "streaming" not in str(grant.get("scope", "")).split()
    ):
        return (
            "Local playback grant is incomplete. Pair Spotify Connect playback.",
            False,
        )
    expires_at = grant.get("expires_at")
    access_current = (
        bool(grant.get("access_token"))
        and isinstance(expires_at, (int, float))
        and expires_at > time.time() + REFRESH_MARGIN_SECONDS
    )
    readiness = (
        "access token current by local clock"
        if access_current
        else "access token needs refresh"
    )
    return f"Local playback grant saved ({readiness}).", True


def status():
    """Print cache and queue-switch state without exposing tokens."""
    message, ready = grant_status()
    print(message)
    print(
        "Queue fallback: " + ("enabled." if connect_fallback_enabled() else "disabled.")
    )
    print("Status reflects local files only.")
    return 0 if ready else 1


def pipe_token():
    """Write an access token only to a pipe, never a terminal or log."""
    if sys.stdout.isatty():
        raise ValueError("Refusing to print a Spotify access token to the terminal.")
    grant = valid_grant()
    sys.stdout.write(grant["access_token"])
    sys.stdout.flush()


def dual_tokens():
    """Pass separate Connect and personal Web API tokens through one private pipe.

    Reads the production Web API token cache without changing or refreshing it.
    The output must be consumed only by the dedicated Rust Connect client.
    """
    if sys.stdout.isatty():
        raise ValueError("Refusing to print Spotify access tokens to the terminal.")
    personal_manager = importlib.import_module("spotify_auth").make_auth_manager()
    cached = personal_manager.cache_handler.get_cached_token()
    if (
        not isinstance(cached, dict)
        or not isinstance(cached.get("access_token"), str)
        or cached.get("expires_at", 0) <= time.time() + REFRESH_MARGIN_SECONDS
        or "user-read-playback-state" not in cached.get("scope", "").split()
    ):
        raise ValueError(
            "Personal Web API cache unavailable or expiring; let production Björnify refresh it."
        )
    playback = valid_grant()
    sys.stdout.write(
        json.dumps(
            {
                "playback_token": playback["access_token"],
                "web_api_token": cached["access_token"],
            }
        )
    )
    sys.stdout.flush()


def print_client_id():
    """Print the public desktop client ID, never a token or secret."""
    print(PLAYBACK_CLIENT_ID)


def main(argv=None):
    """Only explicit operations are supported; no ambient auth changes."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(
            "Usage: connect_playback_auth.py authorize|status|client-id|pipe-token|pipe-dual"
        )
        return 2
    commands = {
        "authorize": authorize,
        "status": status,
        "client-id": print_client_id,
        "pipe-token": pipe_token,
        "pipe-dual": dual_tokens,
    }
    operation = commands.get(args[0])
    if operation is None:
        print("Unknown operation.", file=sys.stderr)
        return 2
    os.umask(0o077)
    try:
        return operation() or 0
    except (
        PlaybackGrantRequired,
        PlaybackOAuthConfigurationError,
        PlaybackOAuthUnavailable,
        GrantChanged,
    ) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        requests.RequestException,
    ) as error:
        # Never include raw OAuth responses, request payloads, or redirect URLs.
        if isinstance(error, ValueError):
            message = str(error)
            if not message.startswith(
                (
                    "Playback pairing",
                    "Playback OAuth refresh",
                    "No saved Spotify Connect",
                    "Refusing to print",
                    "Personal Web API cache",
                )
            ):
                message = "invalid or unavailable playback grant"
        else:
            message = type(error).__name__
        print("FAIL: " + message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
