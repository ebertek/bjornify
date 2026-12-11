"""Owner-bound, nonblocking Spotify desktop device pairing for Discord.

The public Spotify device code appears only in an ephemeral Discord response.
The device secret, access token and refresh token never leave the bot process.
"""

# pylint: disable=broad-exception-caught

import asyncio
import importlib
import logging
import time

from spotify_grant_store import GrantChanged

_LOGGER = logging.getLogger(__name__)


class PairingInProgress(RuntimeError):
    """A Discord pairing is already waiting for Spotify approval."""


class DiscordPlaybackPairings:
    """Run at most one Connect pairing session inside a Discord bot process."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._task = None
        self._generation = None

    @property
    def pending(self):
        """Report only whether a pairing is running, never pairing credentials."""
        return self._task is not None and not self._task.done()

    def discard_stale(self, generation):
        """Stop a pending Discord poll after a local disconnect."""
        if self.pending and generation != self._generation:
            self._task.cancel()

    async def begin(self, on_complete):
        """Return the user-facing challenge and start background OAuth polling.

        The caller must verify bot ownership before calling this function.
        on_complete is an async callable accepting (success, safe_message).
        """
        async with self._lock:
            if self.pending:
                raise PairingInProgress("A playback pairing is already in progress.")
            helper = importlib.import_module("connect_playback_auth")
            store = helper.grant_store()
            generation = store.state()[0]
            challenge = await asyncio.to_thread(helper.begin_pairing)
            store.check(generation)
            self._generation = generation
            self._task = asyncio.create_task(
                self._monitor(helper, challenge, on_complete, generation)
            )
            return {
                "user_code": challenge["user_code"],
                "expires_in": challenge["expires_in"],
            }

    async def _monitor(self, helper, challenge, on_complete, generation):
        interval = challenge["interval"]
        deadline = time.monotonic() + challenge["expires_in"]
        success = False
        message = (
            "Spotify Connect pairing expired or was declined. "
            "Retry /spotify connect-playback."
        )
        store = helper.grant_store()
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(min(interval, max(0, deadline - time.monotonic())))
                if time.monotonic() >= deadline:
                    break
                store.check(generation)
                reply = await asyncio.to_thread(
                    helper.poll_pairing, challenge["device_code"]
                )
                if time.monotonic() >= deadline:
                    break
                error = reply.get("error")
                if error == "authorization_pending":
                    continue
                if error == "slow_down":
                    interval = min(interval + 5, 60)
                    continue
                if error:
                    # Spotify may supply identifiers in error_description; never print it.
                    message = (
                        "Spotify Connect pairing was not approved. "
                        "Retry /spotify connect-playback."
                    )
                    break
                await asyncio.to_thread(helper.save_grant, reply, generation=generation)
                success = True
                message = "✅ Spotify Connect playback authorization was saved."
                _LOGGER.info("Spotify Connect playback pairing completed")
                break
        except (asyncio.CancelledError, GrantChanged):
            message = "Spotify Connect pairing was cancelled locally."
        except (OSError, ValueError, TypeError, KeyError) as error:
            _LOGGER.warning("Spotify Connect pairing failed (%s)", type(error).__name__)
            message = "Spotify Connect pairing failed. Retry /spotify connect-playback."
        except Exception as error:  # noqa: BLE001
            _LOGGER.error(
                "Unexpected Spotify Connect pairing failure (%s)", type(error).__name__
            )
            message = "Spotify Connect pairing failed. Check bot logs and retry."
        finally:
            try:
                await on_complete(success, message)
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Could not update the private Spotify pairing message")


def playback_grant_status():
    """Read cached grant metadata without refreshing or revealing credentials."""
    helper = importlib.import_module("connect_playback_auth")
    message, _ = helper.grant_status()
    return message
