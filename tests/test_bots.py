"""Isolated regression tests for Björnify and the Home Assistant companion bot.

Third-party clients are installed as in production, but all external I/O is mocked.
No Discord, Spotify, Sonos, or Home Assistant credentials are required.
"""

# pylint: disable=too-many-lines

import asyncio
import importlib
import importlib.util
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, MagicMock, call, patch

import requests
from spotipy.exceptions import SpotifyException

ROOT = Path(__file__).resolve().parents[1]
# Docker runs the scripts from /app; make that import layout available to tests.
sys.path.insert(0, str(ROOT / "bjornify"))
SpotifyCooldown = importlib.import_module("spotify_requests").SpotifyCooldown
GrantStore = importlib.import_module("spotify_grant_store").GrantStore
API_ERROR = "Error communicating with Home Assistant."


def load_script(name, path):
    """Load a script from the source tree without running its __main__ block."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BotBehaviorTests(unittest.TestCase):  # pylint: disable=too-many-public-methods
    """Test core bot behavior with fully mocked external services."""

    @classmethod
    def setUpClass(cls):
        """Import both scripts with fake credentials and OAuth clients."""
        cls.original_handlers = logging.getLogger().handlers[:]
        cls.env = patch.dict(
            os.environ,
            {
                "SPOTIPY_CLIENT_ID": "test-client",
                "SPOTIPY_CLIENT_SECRET": "test-secret",
                "DISCORD_BOT_TOKEN": "test-bot",
                "CHANNEL_ID": "12345",
                "HASS_DISCORD_BOT_TOKEN": "test-ha-bot",
                "HASS_CHANNEL_ID": "67890",
                "HA_URL": "https://homeassistant.invalid/api/conversation/process",
                "HA_ACCESS_TOKEN": "test-ha-token",
                "DEFAULT_DEVICE": "Everywhere",
                "LOG_OUTPUT": "console",
            },
        )
        cls.env.start()
        try:
            with (
                patch("spotify_auth.make_auth_manager"),
                patch("spotipy.Spotify"),
            ):
                cls.bjornify = load_script(
                    "bjornify_under_test", ROOT / "bjornify" / "bjornify.py"
                )
                cls.hass = load_script("hass_under_test", ROOT / "bjornify" / "hass.py")
        except Exception:
            cls.env.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        """Restore environment and logging handlers changed by module imports."""
        cls.env.stop()
        root_logger = logging.getLogger()
        for handler in root_logger.handlers[:]:
            if handler not in cls.original_handlers:
                root_logger.removeHandler(handler)
                handler.close()

    def setUp(self):
        """Patch the global Spotify instance for each test independently."""
        self.bjornify._LAST_PLAYBACK = None  # pylint: disable=protected-access
        cooldown = patch.object(self.bjornify, "web_api_cooldown", SpotifyCooldown())
        cooldown.start()
        self.addCleanup(cooldown.stop)
        self.spotify = MagicMock()
        self.spotify_patch = patch.object(self.bjornify, "spotify", self.spotify)
        self.spotify_patch.start()
        self.addCleanup(self.spotify_patch.stop)

    def test_recent_paused_iphone_automatically_starts_requested_track(self):
        """A vanished iPhone session must recover without starting Alexa."""
        self.bjornify.remember_playback(
            {
                "is_playing": False,
                "device": {"id": "iphone-test", "name": "iPhone", "type": "Smartphone"},
            }
        )
        self.spotify.current_playback.return_value = None
        with patch.object(self.bjornify.time, "sleep"):
            response = self.bjornify.player_add_track("spotify:track:test").message
        self.assertEqual(response, "Started playback: spotify:track:test")
        self.spotify.start_playback.assert_called_once_with(
            device_id="iphone-test", uris=["spotify:track:test"]
        )
        self.spotify.add_to_queue.assert_not_called()

    def test_next_targets_recent_iphone_when_snapshot_disappears(self):
        """A missing playback snapshot can recover via explicit device ID."""
        self.bjornify.remember_playback(
            {
                "is_playing": False,
                "device": {"id": "iphone-test", "name": "iPhone", "type": "Smartphone"},
            }
        )
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {"devices": []}
        with patch.object(self.bjornify.time, "sleep"):
            response = self.bjornify.player_skip_to_next()
        self.assertEqual(response, "✅")
        self.spotify.next_track.assert_called_once_with(device_id="iphone-test")

    def test_restricted_cached_device_cannot_be_controlled_blindly(self):
        """Restricted Sonos sessions require a fresh verified snapshot."""
        self.bjornify.remember_playback(
            {
                "is_playing": False,
                "device": {
                    "id": "sonos-test",
                    "name": "Sunroom",
                    "type": "Speaker",
                    "is_restricted": True,
                },
            }
        )
        self.spotify.current_playback.return_value = None
        with patch.object(self.bjornify.time, "sleep"):
            response = self.bjornify.player_skip_to_next()
        self.assertIn("restricted", response)
        self.spotify.next_track.assert_not_called()

    def test_playback_lookup_recovers_after_transient_missing_snapshot(self):
        """CarPlay may briefly disappear from the playback endpoint after pause."""
        snapshot = {
            "is_playing": False,
            "device": {"name": "iPhone", "id": "iphone-test", "type": "Smartphone"},
        }
        self.spotify.current_playback.side_effect = [None, snapshot]
        with patch.object(self.bjornify.time, "sleep") as sleep:
            result = self.bjornify.current_playback_with_retry("next")

        self.assertEqual(result, snapshot)
        self.assertEqual(self.spotify.current_playback.call_count, 2)
        sleep.assert_called_once_with(0.4)

    def test_playback_lookup_exhausts_missing_snapshots(self):
        """A genuinely unavailable session remains unavailable after retries."""
        self.spotify.current_playback.return_value = None
        with patch.object(self.bjornify.time, "sleep") as sleep:
            result = self.bjornify.current_playback_with_retry("next")

        self.assertIsNone(result)
        self.assertEqual(self.spotify.current_playback.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_skip_recovers_from_transient_missing_carplay_snapshot(self):
        """Skip should proceed if a paused iPhone session reappears."""
        self.spotify.current_playback.side_effect = [
            None,
            {"is_playing": False, "device": {"name": "iPhone", "id": "iphone-test"}},
        ]
        with patch.object(self.bjornify.time, "sleep"):
            result = self.bjornify.player_skip_to_next()

        self.assertEqual(result, "✅")
        self.spotify.next_track.assert_called_once_with()

    def test_queue_track_when_playback_is_active(self):
        """An active player uses Spotify add_to_queue."""
        self.spotify.current_playback.return_value = {"is_playing": True}

        result = self.bjornify.player_add_track(
            "spotify:track:123", "Artist", "Song"
        ).message

        self.assertEqual(result, "Queued: Artist - Song")
        self.spotify.add_to_queue.assert_called_once_with("spotify:track:123")
        self.spotify.start_playback.assert_not_called()

    def test_restricted_sonos_queue_failure_is_explicit(self):
        """Sonos Spotify Connect 403 must not be reported as an OAuth failure."""
        self.spotify.current_playback.return_value = {
            "is_playing": True,
            "device": {
                "name": "Family room",
                "id": None,
                "is_restricted": True,
            },
        }
        self.spotify.add_to_queue.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )

        with patch.object(self.bjornify, "find_playing_speaker") as find:
            result = self.bjornify.player_add_track(
                "spotify:track:requested", "Slowdive", "Souvlaki Space Station"
            ).message

        self.assertIn("Restricted Sonos queue fallback unavailable", result)
        self.assertIn("Only one Spotify track URI is supported", result)
        self.assertNotIn("Premium", result)
        self.spotify.start_playback.assert_not_called()
        self.spotify.devices.assert_not_called()
        find.assert_not_called()

    def test_restricted_sonos_uses_connect_queue_only_on_specific_403(self):
        """An active restricted Sonos session can queue via Connect."""
        playback = {
            "is_playing": True,
            "device": {
                "name": "Sunroom",
                "id": None,
                "type": "Speaker",
                "is_active": True,
                "is_restricted": True,
            },
        }
        self.spotify.current_playback.return_value = playback
        self.spotify.add_to_queue.side_effect = SpotifyException(
            403,
            -1,
            "https://api.spotify.com/v1/me/player/queue:\n "
            "Player command failed: Restricted device",
        )
        with patch.object(
            self.bjornify, "queue_restricted_sonos", return_value=True
        ) as connect:
            result = self.bjornify.player_add_track(
                "spotify:track:requested", "Slowdive", "Souvlaki Space Station"
            ).message
        self.assertEqual(
            result,
            "Spotify Connect acknowledged the request for Slowdive - Souvlaki Space Station. "
            "Check the Spotify queue to verify delivery.",
        )
        connect.assert_called_once_with(
            "spotify:track:requested", playback, self.bjornify.auth_manager
        )
        self.spotify.add_to_queue.assert_called_once_with("spotify:track:requested")

    def test_connect_queue_failure_does_not_claim_success(self):
        """If Connect refuses the queue, report failure and do not retry."""
        self.spotify.current_playback.return_value = {"is_playing": True}
        self.spotify.add_to_queue.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        with patch.object(
            self.bjornify,
            "queue_restricted_sonos",
            side_effect=self.bjornify.ConnectQueueError(
                "Connect authorization missing."
            ),
        ) as connect:
            result = self.bjornify.player_add_track("spotify:track:requested").message
        self.assertIn("Connect authorization missing", result)
        self.assertNotIn("Queued:", result)
        connect.assert_called_once()
        self.spotify.add_to_queue.assert_called_once()

    def test_unrelated_queue_403_still_reports_permission_errors(self):
        """Generic account, policy and permission denials never use Connect."""
        self.spotify.current_playback.return_value = self._paused_sonos_snapshot()
        self.spotify.current_playback.return_value["is_playing"] = True
        for reason, message in (
            (None, "Insufficient client scope"),
            (None, "Player command failed: Restriction violated"),
            ("PREMIUM_REQUIRED", "Premium required"),
            ("FORBIDDEN", "User not registered for this app"),
            ("POLICY_VIOLATION", "Policy restriction violated on restricted device"),
            ("INSUFFICIENT_SCOPE", "Restricted device"),
            (None, "Permission denied for restricted device"),
            (None, "Permission denied for client or scope\nRestricted device"),
        ):
            with self.subTest(reason=reason, message=message):
                self.spotify.add_to_queue.side_effect = SpotifyException(
                    403, -1, message, reason=reason
                )
                with patch.object(self.bjornify, "queue_restricted_sonos") as queue:
                    result = self.bjornify.player_add_track(
                        "spotify:track:requested"
                    ).message
                self.assertIn("Premium", result)
                queue.assert_not_called()

    @staticmethod
    def _paused_sonos_snapshot():
        """Restricted paused Sunroom playback fixture."""
        device = {
            "name": "Sunroom",
            "type": "Speaker",
            "is_active": True,
            "is_restricted": True,
        }
        device["id"] = None
        return {"is_playing": False, "device": device}

    def test_paused_sonos_queue_waits_for_playing_snapshot(self):
        """A delayed Spotify snapshot must not block a verified Sonos queue."""
        paused = self._paused_sonos_snapshot()
        playing = {**paused, "is_playing": True}
        self.spotify.current_playback.side_effect = [paused, paused, playing]
        self.spotify.start_playback.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        self.spotify.add_to_queue.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        speaker = MagicMock()
        with (
            patch.object(self.bjornify, "find_playing_speaker", return_value=speaker),
            patch.object(
                self.bjornify, "queue_restricted_sonos", return_value=True
            ) as queue,
            patch.object(self.bjornify.time, "sleep") as sleep,
        ):
            result = self.bjornify.player_add_track("spotify:track:requested").message
        self.assertIn("Spotify Connect acknowledged", result)
        queue.assert_called_once_with(
            "spotify:track:requested", playing, self.bjornify.auth_manager
        )
        speaker.play.assert_called_once()
        sleep.assert_called_once()

    def test_paused_sonos_queue_rejects_device_switch(self):
        """Never queue to another speaker after the original one resumes."""
        paused = self._paused_sonos_snapshot()
        changed = {
            "is_playing": True,
            "device": {**paused["device"], "name": "Living room"},
        }
        self.spotify.current_playback.side_effect = [paused, changed]
        self.spotify.start_playback.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        self.spotify.add_to_queue.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        with (
            patch.object(
                self.bjornify, "find_playing_speaker", return_value=MagicMock()
            ),
            patch.object(self.bjornify, "queue_restricted_sonos") as queue,
        ):
            result = self.bjornify.player_add_track("spotify:track:requested").message
        self.assertIn("identity changed", result)
        queue.assert_not_called()

    def test_paused_sonos_queue_timeout_does_not_write(self):
        """Never send Connect queue command if playback stays paused."""
        paused = self._paused_sonos_snapshot()
        self.spotify.current_playback.return_value = paused
        self.spotify.start_playback.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        self.spotify.add_to_queue.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        with (
            patch.object(
                self.bjornify, "find_playing_speaker", return_value=MagicMock()
            ),
            patch.object(self.bjornify, "queue_restricted_sonos") as queue,
            patch.object(self.bjornify.time, "sleep") as sleep,
        ):
            result = self.bjornify.player_add_track("spotify:track:requested").message
        self.assertIn("did not confirm", result)
        queue.assert_not_called()
        self.assertEqual(sleep.call_count, 3)

    def test_paused_playback_resumes_original_song_then_queues_next(self):
        """Keep the paused track and target device; never play the new URI now."""
        self.spotify.current_playback.return_value = {
            "is_playing": False,
            "item": {"uri": "spotify:track:original"},
            "device": {"id": "paused-sonos", "name": "Living room"},
        }

        result = self.bjornify.player_add_track(
            "spotify:track:requested", "Artist", "Requested song"
        ).message

        self.assertEqual(
            result,
            "Queued: Artist - Requested song (resumed paused playback)",
        )
        self.assertEqual(
            self.spotify.mock_calls,
            [
                call.current_playback(),
                call.start_playback(device_id="paused-sonos"),
                call.add_to_queue("spotify:track:requested"),
            ],
        )
        self.spotify.devices.assert_not_called()

    def test_paused_playback_with_null_device_id_uses_active_session(self):
        """Spotify permits nullable device IDs; use its current active session."""
        self.spotify.current_playback.return_value = {
            "is_playing": False,
            "item": {"uri": "spotify:track:original"},
            "device": {"id": None, "name": "CarPlay"},
        }

        result = self.bjornify.player_add_track("spotify:track:requested").message

        self.assertEqual(
            result,
            "Queued: spotify:track:requested (resumed paused playback)",
        )
        self.assertEqual(
            self.spotify.mock_calls,
            [
                call.current_playback(),
                call.start_playback(),
                call.add_to_queue("spotify:track:requested"),
            ],
        )
        self.spotify.devices.assert_not_called()

    def test_paused_playback_resume_failure_does_not_queue_or_switch(self):
        """Restricted devices fail explicitly without queueing or switching."""
        self.spotify.current_playback.return_value = {
            "is_playing": False,
            "device": {"id": "restricted"},
        }
        self.spotify.start_playback.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )

        result = self.bjornify.player_add_track("spotify:track:requested").message

        self.assertIn("Paused restricted Sonos", result)
        self.spotify.add_to_queue.assert_not_called()
        self.spotify.devices.assert_not_called()
        self.spotify.start_playback.assert_called_once_with(device_id="restricted")

    def test_paused_playback_queue_failure_is_not_claimed_as_success(self):
        """A successful resume must not hide a subsequent queue failure."""
        self.spotify.current_playback.return_value = {
            "is_playing": False,
            "device": {"id": "speaker"},
        }
        self.spotify.add_to_queue.side_effect = SpotifyException(
            429, -1, "Rate limited", headers={"Retry-After": "5"}
        )

        result = self.bjornify.player_add_track("spotify:track:requested").message

        self.assertIn("rate-limited", result)
        self.assertNotIn("Queued:", result)
        self.spotify.start_playback.assert_called_once_with(device_id="speaker")

    def test_start_playback_on_preferred_device(self):
        """The configured device wins when there is no current playback."""
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {
            "devices": [
                {"name": "Kitchen", "id": "first"},
                {"name": "Everywhere", "id": "preferred"},
            ]
        }

        result = self.bjornify.player_add_track("spotify:track:123").message

        self.assertEqual(result, "Started playback: spotify:track:123")
        self.spotify.start_playback.assert_called_once_with(
            device_id="preferred", uris=["spotify:track:123"]
        )

    def test_start_playback_on_first_device_if_preferred_missing(self):
        """An unavailable preferred device falls back to the first device."""
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {
            "devices": [{"name": "Living room", "id": "first"}]
        }

        result = self.bjornify.player_add_track("spotify:track:123").message

        self.assertEqual(result, "Started playback: spotify:track:123")
        self.spotify.start_playback.assert_called_once_with(
            device_id="first", uris=["spotify:track:123"]
        )

    def test_skip_restricted_preferred_then_use_eligible_fallback(self):
        """A restricted DEFAULT_DEVICE must not block another usable device."""
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {
            "devices": [
                {
                    "name": "Everywhere",
                    "id": "blocked",
                    "is_restricted": True,
                },
                {"name": "Living Room", "id": "sonos", "is_restricted": False},
            ]
        }

        result = self.bjornify.player_add_track("spotify:track:123").message

        self.assertEqual(result, "Started playback: spotify:track:123")
        self.spotify.start_playback.assert_called_once_with(
            device_id="sonos", uris=["spotify:track:123"]
        )

    def test_skip_unidentified_first_fallback_device(self):
        """An absent device ID is never a valid playback target."""
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {
            "devices": [
                {"name": "Everywhere", "id": None},
                {"name": "Echo", "id": "echo"},
            ]
        }

        self.bjornify.player_add_track("spotify:track:123")

        self.spotify.start_playback.assert_called_once_with(
            device_id="echo", uris=["spotify:track:123"]
        )

    def test_all_fallback_devices_restricted_or_unidentified(self):
        """Never claim success when Spotify lists only unusable devices."""
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {
            "devices": [
                {"name": "Everywhere", "id": "blocked", "is_restricted": True},
                {"name": "CarPlay", "id": None},
            ]
        }

        self.assertEqual(
            self.bjornify.player_add_track("spotify:track:123").message,
            "No available devices to start playback.",
        )
        self.spotify.start_playback.assert_not_called()

    def test_no_playback_device_returns_a_helpful_response(self):
        """An empty Spotify device list must not attempt playback."""
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {"devices": []}

        self.assertEqual(
            self.bjornify.player_add_track("spotify:track:123").message,
            "No available devices to start playback.",
        )
        self.spotify.start_playback.assert_not_called()

    def test_track_search_queues_the_top_match(self):
        """Text search selects the first result and passes its metadata."""
        self.spotify.search.return_value = {
            "tracks": {
                "items": [
                    {
                        "name": "Song",
                        "uri": "spotify:track:123",
                        "artists": [{"name": "Artist"}],
                    }
                ]
            }
        }
        with patch.object(
            self.bjornify,
            "player_add_track",
            return_value=self.bjornify.QueueResult(
                "Queued: Artist - Song", self.bjornify.QueueOutcome.ACCEPTED
            ),
        ) as add:
            response = self.bjornify.player_add_item_to_playback_queue("Song").message

        self.assertEqual(response, "Queued: Artist - Song")
        self.spotify.search.assert_called_once_with(q="Song", limit=1, type="track")
        add.assert_called_once_with("spotify:track:123", "Artist", "Song")

    def test_track_search_without_results(self):
        """Empty search results are reported without queueing."""
        self.spotify.search.return_value = {"tracks": {"items": []}}

        self.assertEqual(
            self.bjornify.player_add_item_to_playback_queue("no such song").message,
            "No search results.",
        )
        self.spotify.add_to_queue.assert_not_called()

    def test_spotify_api_error_has_user_facing_response(self):
        """Spotify API failures return a message rather than escaping."""
        self.spotify.search.side_effect = SpotifyException(503, -1, "Unavailable")

        self.assertEqual(
            self.bjornify.player_add_item_to_playback_queue("Song").message,
            "Spotify is unavailable. Try again later.",
        )

    def test_token_expiration_triggers_refresh_and_retry(self):
        """A 401 response refreshes the token and retries the action once."""
        self.spotify.current_playback.return_value = {"is_playing": True}
        action = MagicMock(side_effect=[SpotifyException(401, -1, "Expired"), None])

        with patch.object(self.bjornify, "refresh_spotify_token") as refresh:
            result = self.bjornify.spotify_action_with_soco_fallback(
                spotify_action=action, soco_action=MagicMock(), action_name="skip"
            )

        self.assertEqual(result, "✅")
        self.assertEqual(action.call_count, 2)
        refresh.assert_called_once_with(force=True)

    def test_restricted_spotify_device_uses_sonos(self):
        """A 403 response can recover through a currently playing Sonos device."""
        self.spotify.current_playback.return_value = {"is_playing": True}
        action = MagicMock(side_effect=SpotifyException(403, -1, "Restricted device"))
        speaker = MagicMock()
        sonos_action = MagicMock()

        with patch.object(self.bjornify, "find_playing_speaker", return_value=speaker):
            result = self.bjornify.spotify_action_with_soco_fallback(
                spotify_action=action,
                soco_action=sonos_action,
                action_name="pause",
            )

        self.assertNotEqual(result, "✅")
        sonos_action.assert_not_called()

    def test_restricted_device_without_sonos_returns_failure(self):
        """A 403 with no Sonos player returns an error reaction."""
        self.spotify.current_playback.return_value = {"is_playing": True}
        action = MagicMock(side_effect=SpotifyException(403, -1, "Restricted device"))
        sonos_action = MagicMock()

        with patch.object(self.bjornify, "find_playing_speaker", return_value=None):
            result = self.bjornify.spotify_action_with_soco_fallback(
                spotify_action=action,
                soco_action=sonos_action,
                action_name="pause",
            )

        self.assertIn("no active Sonos player", result)
        sonos_action.assert_not_called()

    def test_sonos_discovery_ignores_stopped_speakers(self):
        """Sonos discovery skips inactive players and finds a Spotify URI."""
        stopped = MagicMock()
        stopped.get_current_transport_info.return_value = {
            "current_transport_state": "STOPPED"
        }
        playing = MagicMock()
        playing.get_current_transport_info.return_value = {
            "current_transport_state": "PLAYING"
        }
        playing.get_current_track_info.return_value = {
            "uri": "x-sonos-spotify:track:123",
            "metadata": "",
        }
        with patch.object(
            self.bjornify.soco, "discover", return_value=[stopped, playing]
        ):
            self.assertIs(self.bjornify.find_playing_speaker(), playing)

        stopped.get_current_track_info.assert_not_called()

    def test_now_playing_uses_sonos_when_spotify_is_inactive(self):
        """A Spotify lookup failure returns Sonos playback in a Discord embed."""
        self.spotify.current_playback.return_value = None
        speaker = MagicMock()
        speaker.player_name = "Living Room"
        speaker.get_current_track_info.return_value = {
            "title": "Song",
            "artist": "Artist",
            "album": "Album",
            "duration": "3:00",
            "album_art_uri": "",
        }
        speaker.get_current_transport_info.return_value = {"current_position": "1:20"}
        with patch.object(self.bjornify, "find_playing_speaker", return_value=speaker):
            embed = self.bjornify.get_now_playing_embed()

        self.assertIn("Sonos Playback on Living Room", embed.description)
        self.assertIn("Artist", embed.description)

    def test_now_playing_handles_partial_spotify_tracks_and_episodes(self):
        """Sparse payloads still render usable metadata, with Spotify links."""
        episode_uri = "spotify:episode:" + "B" * 22
        track_uri = "spotify:track:" + "A" * 22
        for item, name in (
            (
                {
                    "uri": track_uri,
                    "name": "Sparse track",
                    "artists": [],
                    "album": {"images": []},
                },
                "Sparse track",
            ),
            (
                {
                    "uri": episode_uri,
                    "name": "Podcast episode",
                    "show": {"name": "Synthetic show"},
                },
                "Podcast episode",
            ),
            (None, "Item details unavailable"),
        ):
            with self.subTest(item=item):
                self.spotify.current_playback.return_value = {
                    "item": item,
                    "device": None,
                    "progress_ms": None,
                    "is_playing": True,
                }
                with patch.object(
                    self.bjornify, "find_playing_speaker", return_value=None
                ):
                    embed = self.bjornify.get_now_playing_embed()
                self.assertIn(name, embed.description)
                self.assertEqual(embed.author.name, "Spotify")
                self.assertIsNotNone(embed.author.icon_url)
                self.assertIsNone(embed.thumbnail.url)
                if item:
                    self.assertIn("https://open.spotify.com/", embed.description)

    def test_now_playing_attributes_only_recognized_sonos_source(self):
        """A neutral Sonos embed exposes no local artwork URLs or Spotify mark."""
        speaker = MagicMock(player_name="Test room")
        speaker.get_current_transport_info.return_value = {}
        self.spotify.current_playback.return_value = None
        for is_spotify in (False, True):
            with self.subTest(is_spotify=is_spotify):
                speaker.get_current_track_info.return_value = {
                    "title": "Synthetic track",
                    "uri": (
                        "x-sonos-spotify:spotify%3atrack%3a" + "A" * 22
                        if is_spotify
                        else "x-sonosapi-stream:local"
                    ),
                    "album_art_uri": (
                        "http://192.168.1.1/art"
                        if not is_spotify
                        else "https://i.scdn.co/image/test"
                    ),
                }
                with patch.object(
                    self.bjornify, "find_playing_speaker", return_value=speaker
                ):
                    embed = self.bjornify.get_now_playing_embed()
                self.assertEqual(embed.author.name, "Spotify" if is_spotify else None)
                if is_spotify:
                    self.assertIn("https://open.spotify.com/track/", embed.description)
                    self.assertEqual(
                        embed.thumbnail.url, "https://i.scdn.co/image/test"
                    )
                else:
                    self.assertIsNone(embed.thumbnail.url)

    def test_playback_failure_logs_omit_provider_payload(self):
        """Raw provider errors must stay out of music logs even in debug mode."""
        self.spotify.current_playback.side_effect = SpotifyException(
            403,
            -1,
            "synthetic-private-device",
            reason="synthetic-private-reason",
        )
        with self.assertLogs("bjornify", level="DEBUG") as logged:
            result = self.bjornify.player_add_track(
                "spotify:track:fake", "private-artist", "private-title"
            )
        self.assertIn("denied", result.message)
        self.assertNotIn("private-", "\n".join(logged.output))

    def test_playback_hint_is_cleared_on_expiry(
        self,
    ):  # pylint: disable=protected-access
        """An expired private device ID is released from memory."""
        with patch.object(self.bjornify.time, "monotonic", side_effect=[100, 1000]):
            self.bjornify.remember_playback(
                {"device": {"id": "test-private", "name": "test-room"}}
            )
            self.assertIsNone(self.bjornify.recent_playback_hint())
        self.assertIsNone(self.bjornify._LAST_PLAYBACK)

    def test_search_selection_labels_partial_tracks_with_content_links(self):
        """Unknown artists are allowed and episodes cannot become queue choices."""
        uri = "spotify:track:" + "A" * 22
        self.spotify.search.return_value = {
            "tracks": {
                "items": [
                    {"uri": uri, "name": "Synthetic title", "artists": []},
                    {
                        "uri": "spotify:episode:" + "B" * 22,
                        "name": "Episode",
                        "type": "episode",
                    },
                    None,
                ]
            }
        }
        interaction = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock(
            return_value=MagicMock(
                spec=self.bjornify.discord.WebhookMessage, delete=AsyncMock()
            )
        )

        async def scenario():
            choices = await self.bjornify.autocomplete_tracks(interaction, "Sample")
            self.assertEqual([choice.value for choice in choices], [uri])
            await self.bjornify.add_slash.callback(interaction, query="Sample")
            modal = interaction.followup.send.await_args.kwargs
            self.assertEqual(modal["embed"].author.name, "Spotify")
            self.assertIn("https://open.spotify.com/track/", modal["embed"].description)
            self.assertEqual(len(modal["view"].children[0].options), 1)
            await modal["view"].on_timeout()
            interaction.followup.send.return_value.delete.assert_awaited_once_with(
                delay=None
            )

        asyncio.run(scenario())

    def test_successful_selection_deletes_saved_ephemeral_webhook_message(self):
        """Selecting a result deletes the saved followup using its webhook route."""
        uri = "spotify:track:" + "A" * 22
        self.spotify.search.return_value = {
            "tracks": {"items": [{"uri": uri, "name": "Song"}]}
        }
        self.spotify.current_playback.return_value = {"is_playing": True}
        started, release = Event(), Event()

        def queue(_uri):
            started.set()
            if not release.wait(5):
                raise TimeoutError

        self.spotify.add_to_queue.side_effect = queue
        prompt = MagicMock(
            spec=self.bjornify.discord.WebhookMessage, delete=AsyncMock()
        )
        ordinary = MagicMock(spec=self.bjornify.discord.Message, delete=AsyncMock())
        interaction = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock(return_value=prompt)
        selected = MagicMock(user=interaction.user, message=ordinary)
        selected.response.defer = AsyncMock()
        selected.response.send_message = AsyncMock()
        selected.followup.send = AsyncMock(return_value=MagicMock(delete=AsyncMock()))

        async def scenario():
            await self.bjornify.add_slash.callback(interaction, query="Song")
            view = interaction.followup.send.await_args.kwargs["view"]
            dropdown = view.children[0]
            with patch.object(type(dropdown), "values", [uri]):
                pending = asyncio.create_task(dropdown.callback(selected))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 1))
                    await dropdown.callback(selected)
                    selected.response.send_message.assert_awaited_once()
                    prompt.delete.assert_not_awaited()
                finally:
                    release.set()
                await pending
            self.assertTrue(view.is_finished())
            self.assertIsNone(view.message)
            prompt.delete.assert_awaited_once_with(delay=10)
            ordinary.delete.assert_not_awaited()
            self.spotify.add_to_queue.assert_called_once_with(uri)

        asyncio.run(scenario())

    def test_disconnect_during_dropdown_delivery_removes_the_saved_prompt(self):
        """A search prompt already being sent is removed when its grant changes."""
        uri = "spotify:track:" + "A" * 22
        self.spotify.search.return_value = {
            "tracks": {"items": [{"uri": uri, "name": "Song"}]}
        }
        interaction = MagicMock()
        interaction.response.defer = AsyncMock()
        prompt = MagicMock(spec=self.bjornify.discord.WebhookMessage)
        with tempfile.TemporaryDirectory() as directory:
            store = GrantStore(Path(directory) / "web.cache")

            async def send(*_args, **_kwargs):
                store.forget()
                return prompt

            interaction.followup.send = AsyncMock(side_effect=send)
            with patch.object(self.bjornify, "web_grant_store", return_value=store):
                asyncio.run(self.bjornify.add_slash.callback(interaction, query="Song"))
        view = interaction.followup.send.await_args.kwargs["view"]
        self.assertTrue(view.is_finished())
        self.assertIsNone(view.message)
        prompt.delete.assert_awaited_once_with(delay=None)
        self.spotify.add_to_queue.assert_not_called()

    def test_add_command_sends_queue_result(self):
        """The Discord text command sends the queue helper's response."""
        context = MagicMock()
        context.author.name = "Test user"
        context.send = AsyncMock()
        with patch.object(
            self.bjornify,
            "player_add_item_to_playback_queue",
            return_value=self.bjornify.QueueResult(
                "Queued: Artist - Song", self.bjornify.QueueOutcome.ACCEPTED
            ),
        ) as add:
            asyncio.run(self.bjornify.add_track.callback(context, query="Song"))

        add.assert_called_once_with("Song")
        context.send.assert_awaited_once_with(
            "✅ Queued: Artist - Song", delete_after=10
        )

    def test_add_command_forwards_queue_failure(self):
        """A handled Spotify error reaches Discord as a readable response."""
        context = MagicMock()
        context.author.name = "Test user"
        context.send = AsyncMock()
        with patch.object(
            self.bjornify,
            "player_add_item_to_playback_queue",
            return_value=self.bjornify.QueueResult("Failed to add track to queue."),
        ):
            asyncio.run(self.bjornify.add_track.callback(context, query="Song"))

        context.send.assert_awaited_once_with("❌ Failed to add track to queue.")

    def test_spotify_request_recovers_current_playback_401(self):
        """401 on the initial GET also refreshes and retries once."""
        api_call = MagicMock(
            side_effect=[SpotifyException(401, -1, "Expired"), {"item": "ok"}]
        )
        with patch.object(self.bjornify, "refresh_spotify_token") as refresh:
            result = self.bjornify.spotify_request(api_call)
        self.assertEqual(result, {"item": "ok"})
        self.assertEqual(api_call.call_count, 2)
        refresh.assert_called_once_with(force=True)

    def test_spotify_request_does_not_loop_forever_on_401(self):
        """A persistent 401 must stop after one refresh and one retry."""
        api_call = MagicMock(side_effect=SpotifyException(401, -1, "No access"))
        with (
            patch.object(self.bjornify, "refresh_spotify_token") as refresh,
            self.assertRaises(SpotifyException),
        ):
            self.bjornify.spotify_request(api_call)
        self.assertEqual(api_call.call_count, 2)
        refresh.assert_called_once_with(force=True)

    def test_unauthorized_player_returns_reconnect_message(self):
        """Playback failures do not leak OAuth errors to Discord users."""
        self.spotify.current_playback.side_effect = (
            self.bjornify.SpotifyAuthorizationRequired("Token expired")
        )
        response = self.bjornify.player_pause_playback()
        self.assertIn("reconnected", response)

    def test_unrelated_403_does_not_try_sonos(self):
        """Premium/allowlist failures are not mistaken for Sonos restrictions."""
        self.spotify.current_playback.return_value = {"is_playing": True}
        action = MagicMock(
            side_effect=SpotifyException(403, -1, "Insufficient client scope")
        )
        with patch.object(self.bjornify, "find_playing_speaker") as find:
            response = self.bjornify.spotify_action_with_soco_fallback(
                spotify_action=action,
                soco_action=MagicMock(),
                action_name="pause",
            )
        self.assertIn("Premium", response)
        find.assert_not_called()

    def test_429_suppresses_writes_until_expiry_without_replaying(self):
        """One 429 blocks new requests and never enqueues a replay."""
        request = MagicMock(
            side_effect=[
                SpotifyException(429, -1, "Rate limited", headers={"Retry-After": "0"}),
                {"ok": True},
            ]
        )
        with patch("spotify_requests.time.monotonic", return_value=100) as now:
            with self.assertRaises(SpotifyException):
                self.bjornify.spotify_request(request)
            with self.assertRaises(SpotifyException):
                self.bjornify.spotify_request(request)
            request.assert_called_once()
            now.return_value = 101
            self.assertEqual(self.bjornify.spotify_request(request), {"ok": True})
        self.assertEqual(request.call_count, 2)

    def test_autocomplete_keeps_one_worker_and_rejects_stale_results(self):
        """A blocked worker leaves Discord responsive and is never duplicated."""

        async def scenario():
            requested = Event()
            release = Event()

            def search(**_kwargs):
                requested.set()
                if not release.wait(5):
                    raise TimeoutError
                return {
                    "tracks": {
                        "items": [
                            {
                                "artists": [{"name": "Artist"}],
                                "name": "Song",
                                "uri": "spotify:track:fake",
                            }
                        ]
                    }
                }

            self.spotify.search.side_effect = search
            interaction = MagicMock()
            newer = MagicMock()
            with (
                patch.object(self.bjornify, "AUTOCOMPLETE_DEBOUNCE", 0),
                patch.object(self.bjornify, "AUTOCOMPLETE_BUDGET", 0.1),
            ):
                old = asyncio.create_task(
                    self.bjornify.autocomplete_tracks(interaction, "a")
                )
                try:
                    self.assertTrue(await asyncio.to_thread(requested.wait, 1))
                    self.assertEqual(
                        await self.bjornify.autocomplete_tracks(interaction, "ab"), []
                    )
                    self.assertEqual(
                        await self.bjornify.autocomplete_tracks(newer, "a"), []
                    )
                    self.assertEqual(await old, [])
                    self.assertEqual(
                        await self.bjornify.autocomplete_tracks(newer, "other"), []
                    )
                    self.spotify.search.assert_called_once_with(
                        q="a", limit=5, type="track"
                    )
                finally:
                    release.set()

        asyncio.run(scenario())

    def test_autocomplete_searches_latest_input_after_the_running_query(self):
        """A search already in flight cannot discard the requester's final input."""

        async def scenario():
            requested = Event()
            release = Event()

            def search(*, q, **_kwargs):
                if q == "slow":
                    requested.set()
                    if not release.wait(5):
                        raise TimeoutError
                return {
                    "tracks": {
                        "items": [
                            {
                                "artists": [{"name": "Artist"}],
                                "name": q,
                                "uri": f"spotify:track:{q}",
                            }
                        ]
                    }
                }

            self.spotify.search.side_effect = search
            interaction = MagicMock()
            with patch.object(self.bjornify, "AUTOCOMPLETE_DEBOUNCE", 0):
                old = asyncio.create_task(
                    self.bjornify.autocomplete_tracks(interaction, "slow")
                )
                try:
                    self.assertTrue(await asyncio.to_thread(requested.wait, 1))
                    intermediate = asyncio.create_task(
                        self.bjornify.autocomplete_tracks(interaction, "slowdi")
                    )
                    latest = asyncio.create_task(
                        self.bjornify.autocomplete_tracks(interaction, "slowdive")
                    )
                    matching = asyncio.create_task(
                        self.bjornify.autocomplete_tracks(MagicMock(), "slowdive")
                    )
                    await asyncio.sleep(0)
                    self.spotify.search.assert_called_once_with(
                        q="slow", limit=5, type="track"
                    )
                finally:
                    release.set()

                self.assertEqual(await old, [])
                self.assertEqual(await intermediate, [])
                self.assertEqual(
                    [choice.value for choice in await latest],
                    ["spotify:track:slowdive"],
                )
                self.assertEqual(
                    [choice.value for choice in await matching],
                    ["spotify:track:slowdive"],
                )
                self.assertEqual(
                    self.spotify.search.call_args_list,
                    [
                        call(q="slow", limit=5, type="track"),
                        call(q="slowdive", limit=5, type="track"),
                    ],
                )

        asyncio.run(scenario())

    def test_disconnect_invalidates_inflight_search_and_temporary_state(
        self,
    ):  # pylint: disable=protected-access
        """An old grant cannot publish its search results even after reconnect."""

        async def scenario(path, store):
            requested = Event()
            release = Event()
            uri = "spotify:track:" + "A" * 22

            def search(**_kwargs):
                requested.set()
                if not release.wait(5):
                    raise TimeoutError
                return {
                    "tracks": {
                        "items": [
                            {
                                "artists": [{"name": "Artist"}],
                                "name": "Song",
                                "uri": uri,
                            }
                        ]
                    }
                }

            self.spotify.search.side_effect = search
            interaction = MagicMock()
            interaction.response.defer = AsyncMock()
            interaction.followup.send = AsyncMock()
            with (
                patch.object(self.bjornify, "web_grant_store", return_value=store),
                patch.object(self.bjornify, "AUTOCOMPLETE_DEBOUNCE", 0),
            ):
                if path == "autocomplete":
                    pending = self.bjornify.autocomplete_tracks(interaction, "Song")
                elif path == "slash":
                    pending = self.bjornify.add_slash.callback(
                        interaction, query="Song"
                    )
                else:
                    pending = asyncio.to_thread(
                        self.bjornify.player_add_item_to_playback_queue, "Song"
                    )
                original = asyncio.create_task(pending)
                fresh = None
                try:
                    self.assertTrue(await asyncio.to_thread(requested.wait, 1))
                    store.forget()
                    if path == "autocomplete":
                        forgotten, _ = store.state()
                        store.commit(forgotten, lambda: None, authorize=True)
                        fresh = asyncio.create_task(
                            self.bjornify.autocomplete_tracks(MagicMock(), "Song")
                        )
                        await asyncio.sleep(0)
                finally:
                    release.set()

                result = await original
                if fresh is not None:
                    self.assertEqual(result, [])
                    self.assertEqual([choice.value for choice in await fresh], [uri])
                    self.assertEqual(self.spotify.search.call_count, 2)
                    self.assertEqual(self.bjornify._AUTOCOMPLETE_LATEST, {})
                    self.assertIsNone(self.bjornify._AUTOCOMPLETE_SEARCH)
                elif path == "slash":
                    interaction.followup.send.assert_awaited_once_with(
                        "❌ Spotify authorization changed. Run the command again when connected.",
                        ephemeral=True,
                    )
                else:
                    self.assertEqual(
                        result.outcome, self.bjornify.QueueOutcome.REJECTED
                    )
                    self.assertIn("authorization changed", result.message)
                self.spotify.add_to_queue.assert_not_called()

        for path in ("autocomplete", "slash", "prefix"):
            with (
                self.subTest(path=path),
                tempfile.TemporaryDirectory() as directory,
            ):
                self.spotify.reset_mock()
                asyncio.run(scenario(path, GrantStore(Path(directory) / "web.cache")))

    def test_429_long_retry_after_does_not_block_command(self):
        """A long rate-limit interval is surfaced without repeated writes."""
        request = MagicMock(
            side_effect=SpotifyException(
                429, -1, "Rate limited", headers={"Retry-After": "30"}
            )
        )
        with (
            patch.object(self.bjornify.time, "sleep") as sleep,
            self.assertRaises(SpotifyException) as caught,
        ):
            self.bjornify.spotify_request(request)
        self.assertEqual(caught.exception.http_status, 429)
        request.assert_called_once()
        sleep.assert_not_called()

    def test_500_playback_write_not_repeated(self):
        """Only definitive 429s, never uncertain server errors, are replayed."""
        request = MagicMock(side_effect=SpotifyException(500, -1, "Server error"))
        with self.assertRaises(SpotifyException):
            self.bjornify.spotify_request(request)
        request.assert_called_once()

    def test_rate_limit_includes_retry_delay(self):
        """429 errors report Retry-After instead of a generic queue failure."""
        self.spotify.search.side_effect = SpotifyException(
            429, -1, "Rate limited", headers={"Retry-After": "16"}
        )
        self.assertIn(
            "16 seconds",
            self.bjornify.player_add_item_to_playback_queue("Song").message,
        )

    def test_quota_exceeded_is_distinct_from_rate_limit(self):
        """Quota errors get a specific diagnostic."""
        self.spotify.search.side_effect = SpotifyException(
            429, -1, "Too many requests", reason="QUOTA_EXCEEDED"
        )
        self.assertIn(
            "Spotify API quota exceeded",
            self.bjornify.player_add_item_to_playback_queue("Song").message,
        )

    def test_http_429_records_shared_deadline_before_other_commands(
        self,
    ):  # pylint: disable=protected-access
        """Use real Spotipy HTTP parsing for both documented Spotify 429 shapes."""
        for reason, header in (
            ("QUOTA_EXCEEDED", "20"),
            (None, "20"),
            ("QUOTA_EXCEEDED", "²"),
            (None, None),
        ):
            with self.subTest(reason=reason, header=header):
                response = requests.Response()
                response.status_code = 429
                response.url = "https://api.spotify.com/v1/search"
                response._content = (  # pylint: disable=protected-access
                    b'{"error":{"status":429,"message":"Too many requests"'
                    + (b',"reason":"QUOTA_EXCEEDED"' if reason else b"")
                    + b"}}"
                )
                if header is not None:
                    response.headers["retry-after"] = header
                auth = MagicMock()
                auth.get_access_token.return_value = "synthetic-token"
                cooldown = SpotifyCooldown()
                client = self.bjornify.make_spotify_client(auth)
                write = MagicMock()
                with (
                    patch.object(self.bjornify, "web_api_cooldown", cooldown),
                    patch.object(
                        client._session, "request", return_value=response
                    ) as http,
                    patch("spotify_requests.time.monotonic", return_value=100) as now,
                ):
                    with self.assertRaises(SpotifyException) as original:
                        self.bjornify.spotify_request(
                            client.search, q="sample", limit=1
                        )
                    self.assertEqual(original.exception.reason, reason)
                    with self.assertRaises(SpotifyException) as blocked:
                        self.bjornify.spotify_request(write)
                    self.assertEqual(blocked.exception.reason, reason)
                    self.assertEqual(
                        blocked.exception.headers["Retry-After"],
                        "20" if header == "20" else "5",
                    )
                    write.assert_not_called()
                    http.assert_called_once()
                    now.return_value = 120
                    self.bjornify.spotify_request(write)
                    write.assert_called_once()
                client._session.close()

    def test_slash_add_does_not_claim_success_when_queue_fails(self):
        """A failed playback action never yields a false-positive success."""
        interaction = MagicMock()
        interaction.user.name = "Test"
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        self.spotify.track.return_value = {
            "name": "Song",
            "artists": [{"name": "Artist"}],
        }
        with patch.object(
            self.bjornify,
            "player_add_track",
            return_value=self.bjornify.QueueResult("Spotify denied access (403)."),
        ):
            asyncio.run(
                self.bjornify.add_slash.callback(interaction, query="spotify:track:123")
            )
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once_with(
            "❌ Spotify denied access (403).", ephemeral=True
        )

    def test_queue_outcomes_match_across_prefix_slash_and_dropdown(self):
        """Keep one private write and the same outcome in each Discord entry point."""
        uri = "spotify:track:synthetic"
        track = {"name": "Song", "artists": [{"name": "Artist"}], "uri": uri}
        self.spotify.track.return_value = track
        self.spotify.search.return_value = {"tracks": {"items": [track]}}
        self.spotify.current_playback.return_value = {"is_playing": True}
        self.spotify.add_to_queue.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )

        async def scenario(failure):
            context = MagicMock(send=AsyncMock())
            slash = MagicMock()
            slash.response.defer = AsyncMock()
            slash.followup.send = AsyncMock(return_value=MagicMock(delete=AsyncMock()))
            selection = MagicMock()
            selection.response.defer = AsyncMock()
            prompt = MagicMock(spec=self.bjornify.discord.WebhookMessage)
            selection.followup.send = AsyncMock(return_value=prompt)
            ordinary = MagicMock(spec=self.bjornify.discord.Message)
            chosen = MagicMock(user=selection.user, message=ordinary)
            chosen.response.defer = AsyncMock()
            chosen.response.send_message = AsyncMock()
            chosen.followup.send = AsyncMock(return_value=MagicMock(delete=AsyncMock()))

            with patch.object(
                self.bjornify,
                "queue_restricted_sonos",
                side_effect=failure,
            ) as queue:
                await self.bjornify.add_track.callback(context, query=uri)
                await self.bjornify.add_slash.callback(slash, query=uri)
                await self.bjornify.add_slash.callback(selection, query="Song")
                dropdown = selection.followup.send.await_args.kwargs["view"].children[0]
                with patch.object(type(dropdown), "values", [uri]):
                    await dropdown.callback(chosen)
                    await dropdown.callback(chosen)
                self.assertEqual(queue.call_count, 3)

            message = context.send.await_args.args[0]
            self.assertEqual(slash.followup.send.await_args.args[0], message)
            self.assertEqual(chosen.followup.send.await_args.args[0], message)
            self.assertIn("outcome is unknown" if failure else "acknowledged", message)
            self.assertNotIn("Queued:", message)
            self.assertNotIn("private-error-canary", message)
            self.assertTrue(dropdown.disabled)
            chosen.followup.send.assert_awaited_once()
            prompt.delete.assert_awaited_once_with(delay=10)
            ordinary.delete.assert_not_awaited()
            ordinary.edit.assert_not_awaited()

        for failure in (
            None,
            self.bjornify.ConnectQueueUncertain(),
            RuntimeError("private-error-canary"),
            SpotifyException(500, -1, "private-error-canary"),
        ):
            with self.subTest(failure=type(failure).__name__):
                asyncio.run(scenario(failure))

    def test_only_discord_owner_can_start_connect_playback(self):
        """Nonowners cannot obtain private device-pairing challenges."""
        interaction = MagicMock()
        interaction.response.send_message = AsyncMock()
        with (
            patch.object(
                self.bjornify.bot, "is_owner", new_callable=AsyncMock
            ) as owner,
            patch.object(
                self.bjornify.spotify_playback_pairings,
                "begin",
                new_callable=AsyncMock,
            ) as begin,
        ):
            owner.return_value = False
            asyncio.run(self.bjornify.spotify_connect_playback.callback(interaction))
        begin.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(
            interaction.response.send_message.await_args.kwargs["ephemeral"]
        )

    def test_discord_playback_pairing_shows_ephemeral_code_no_tokens(self):
        """Owner gets a private Spotify Pair link, not the OAuth device secret."""
        interaction = MagicMock()
        interaction.user.id = 123
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        with (
            patch.object(
                self.bjornify.bot, "is_owner", new_callable=AsyncMock
            ) as owner,
            patch.object(
                self.bjornify.spotify_playback_pairings,
                "begin",
                new_callable=AsyncMock,
            ) as begin,
        ):
            owner.return_value = True
            begin.return_value = {"user_code": "ABC123", "expires_in": 600}
            asyncio.run(self.bjornify.spotify_connect_playback.callback(interaction))
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        content = interaction.edit_original_response.await_args.kwargs["content"]
        view = interaction.edit_original_response.await_args.kwargs["view"]
        self.assertIn("ABC123", content)
        self.assertIn("spotify.com/pair", view.children[0].url)
        self.assertNotIn("access_token", content)
        self.assertNotIn("device_code", content)

    def test_discord_status_displays_both_grants_without_token_contents(self):
        """Owner status shows both grants while never printing refresh tokens."""
        interaction = MagicMock()
        interaction.response.send_message = AsyncMock()
        with (
            patch.object(
                self.bjornify.bot, "is_owner", new_callable=AsyncMock
            ) as owner,
            patch.object(self.bjornify, "playback_grant_status") as status,
            patch.object(
                self.bjornify,
                "web_grant_status",
                return_value="Refresh expiry unknown.",
            ),
            patch.dict(os.environ, {"BJORNIFY_CONNECT_ENABLED": "false"}),
        ):
            owner.return_value = True
            status.return_value = "Connected (playback grant saved)."
            asyncio.run(self.bjornify.spotify_status.callback(interaction))
        output = interaction.response.send_message.await_args.args[0]
        self.assertIn("Spotify Web API", output)
        self.assertIn("Spotify Connect playback", output)
        self.assertIn("**Sonos queue fallback:** disabled", output)
        self.assertTrue(
            interaction.response.send_message.await_args.kwargs["ephemeral"]
        )

    def test_only_discord_owner_can_disconnect_selected_grant(self):
        """Disconnect shares the existing owner check and private response."""
        for is_owner in (False, True):
            with self.subTest(is_owner=is_owner):
                interaction = MagicMock()
                interaction.response.send_message = AsyncMock()
                interaction.response.defer = AsyncMock()
                interaction.followup.send = AsyncMock()
                with (
                    patch.object(
                        self.bjornify.bot, "is_owner", AsyncMock(return_value=is_owner)
                    ),
                    patch.object(self.bjornify, "disconnect_grants") as disconnect,
                ):
                    choice = self.bjornify.app_commands.Choice(name="web", value="web")
                    asyncio.run(
                        self.bjornify.spotify_disconnect.callback(interaction, choice)
                    )
                if is_owner:
                    disconnect.assert_called_once_with("web")
                    self.assertTrue(
                        interaction.followup.send.await_args.kwargs["ephemeral"]
                    )
                else:
                    disconnect.assert_not_called()
                    interaction.response.send_message.assert_awaited_once()

    def test_slash_pause_does_not_claim_success_on_failure(self):
        """Pause slash command reports authentication failures accurately."""
        interaction = MagicMock()
        interaction.user.name = "Test"
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        with patch.object(
            self.bjornify, "player_pause_playback", return_value="Access denied."
        ):
            asyncio.run(self.bjornify.pause_slash.callback(interaction))
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once_with(
            "❌ Access denied.", ephemeral=True
        )

    def test_restricted_sonos_control_targets_exact_room(self):
        """A restricted device must not control an unrelated Sonos room."""
        self.spotify.current_playback.return_value = {
            "device": {"name": "Family room", "type": "Speaker"}
        }
        action = MagicMock(side_effect=SpotifyException(403, -1, "Restricted device"))
        speaker = MagicMock()
        control = MagicMock()
        with patch.object(
            self.bjornify, "find_playing_speaker", return_value=speaker
        ) as find:
            result = self.bjornify.spotify_action_with_soco_fallback(
                spotify_action=action, soco_action=control, action_name="pause"
            )
        self.assertEqual(result, "✅")
        find.assert_called_once_with("Family room")
        control.assert_called_once_with(speaker)

    def test_track_uri_text_command_uses_same_queue_helper(self):
        """Text commands support direct Spotify track URIs."""
        self.spotify.track.return_value = {
            "name": "Song",
            "artists": [{"name": "Artist"}],
        }
        with patch.object(
            self.bjornify,
            "player_add_track",
            return_value=self.bjornify.QueueResult(
                "Queued: Artist - Song", self.bjornify.QueueOutcome.ACCEPTED
            ),
        ) as add:
            result = self.bjornify.player_add_item_to_playback_queue(
                "spotify:track:123"
            ).message
        self.assertEqual(result, "Queued: Artist - Song")
        add.assert_called_once_with("spotify:track:123", "Artist", "Song")

    def test_device_specific_start_failure_tries_next_device(self):
        """A known device-specific rejection permits trying another device."""
        self.spotify.current_playback.return_value = None
        self.spotify.devices.return_value = {
            "devices": [
                {"name": "Everywhere", "id": "bad"},
                {"name": "Kitchen", "id": "good"},
            ]
        }
        self.spotify.start_playback.side_effect = [
            SpotifyException(403, -1, "Restricted device"),
            None,
        ]
        result = self.bjornify.player_add_track("spotify:track:123").message
        self.assertTrue(result.startswith("Started playback:"))
        self.assertEqual(self.spotify.start_playback.call_count, 2)

    def test_sonos_ambiguous_rooms_fail_closed(self):
        """Two active Spotify rooms must not be chosen arbitrarily."""
        speakers = [MagicMock(), MagicMock()]
        for speaker in speakers:
            speaker.get_current_transport_info.return_value = {
                "current_transport_state": "PLAYING"
            }
            speaker.get_current_track_info.return_value = {
                "uri": "x-sonos-spotify:track:abc",
                "metadata": "",
            }
        with patch.object(self.bjornify.soco, "discover", return_value=speakers):
            self.assertIsNone(self.bjornify.find_playing_speaker())

    def test_vli_name_match_without_spotify_metadata_fails_closed(self):
        """A matching room name alone does not prove VLI is Spotify."""
        speaker = MagicMock()
        speaker.player_name = "Family room"
        speaker.get_current_transport_info.return_value = {
            "current_transport_state": "PLAYING"
        }
        speaker.get_current_track_info.return_value = {
            "uri": "x-sonos-vli:opaque",
            "metadata": "",
        }
        speaker.get_current_media_info.return_value = {"CurrentURIMetaData": ""}
        with patch.object(self.bjornify.soco, "discover", return_value=[speaker]):
            self.assertIsNone(self.bjornify.find_playing_speaker("Family room"))

    def test_vli_metadata_proves_spotify_source(self):
        """VLI can be selected when Sonos media metadata identifies Spotify."""
        speaker = MagicMock()
        speaker.player_name = "Family room"
        speaker.get_current_transport_info.return_value = {
            "current_transport_state": "PLAYING"
        }
        speaker.get_current_track_info.return_value = {
            "uri": "x-sonos-vli:opaque",
            "metadata": "",
        }
        speaker.get_current_media_info.return_value = {
            "CurrentURIMetaData": "spotify:track:synthetic"
        }
        with patch.object(self.bjornify.soco, "discover", return_value=[speaker]):
            self.assertIs(self.bjornify.find_playing_speaker("Family room"), speaker)

    def test_duplicate_room_names_fail_closed_even_with_target(self):
        """Two matching names are not sufficient to choose a room."""
        speakers = [MagicMock(), MagicMock()]
        for speaker in speakers:
            speaker.player_name = "Family room"
            speaker.get_current_transport_info.return_value = {
                "current_transport_state": "PLAYING"
            }
            speaker.get_current_track_info.return_value = {
                "uri": "x-sonos-spotify:track:synthetic",
                "metadata": "",
            }
        with patch.object(self.bjornify.soco, "discover", return_value=speakers):
            self.assertIsNone(self.bjornify.find_playing_speaker("Family room"))

    def test_playback_diagnostics_exclude_identifiers_and_tokens(self):
        """Debug payloads expose device type and state, not actual device IDs."""
        diagnostics = (
            self.bjornify._playback_diagnostics(  # pylint: disable=protected-access
                {
                    "is_playing": False,
                    "access_token": "secret",
                    "device": {
                        "id": "private-device-id",
                        "type": "Speaker",
                        "is_restricted": True,
                        "name": "Private room",
                    },
                }
            )
        )
        self.assertEqual(diagnostics["playback_state"], "paused")
        self.assertEqual(diagnostics["device_type"], "Speaker")
        self.assertTrue(diagnostics["device_id_present"])
        self.assertTrue(diagnostics["device_restricted"])
        self.assertNotIn("private-device-id", str(diagnostics))
        self.assertNotIn("secret", str(diagnostics))

    def test_text_and_slash_add_share_failure_feedback(self):
        """Both command styles must classify a failed URI add as failure."""
        context = MagicMock()
        context.author.name = "Test"
        context.send = AsyncMock()
        interaction = MagicMock()
        interaction.user.name = "Test"
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        self.spotify.track.return_value = {
            "name": "Song",
            "artists": [{"name": "Artist"}],
        }
        with patch.object(
            self.bjornify,
            "player_add_track",
            return_value=self.bjornify.QueueResult("No available devices."),
        ):
            asyncio.run(
                self.bjornify.add_track.callback(
                    context, query="spotify:track:synthetic"
                )
            )
            asyncio.run(
                self.bjornify.add_slash.callback(
                    interaction, query="spotify:track:synthetic"
                )
            )
        context.send.assert_awaited_once_with("❌ No available devices.")
        interaction.followup.send.assert_awaited_once_with(
            "❌ No available devices.", ephemeral=True
        )

    def test_text_and_slash_pause_share_restricted_sonos_fallback(self):
        """Both pause commands use the same guarded playback helper."""
        context = MagicMock()
        context.author.name = "Test"
        context.message.add_reaction = AsyncMock()
        context.send = AsyncMock()
        interaction = MagicMock()
        interaction.user.name = "Test"
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        self.spotify.current_playback.return_value = {
            "is_playing": True,
            "device": {"name": "Family room", "type": "Speaker"},
        }
        self.spotify.pause_playback.side_effect = SpotifyException(
            403, -1, "Restricted device"
        )
        speaker = MagicMock()
        speaker.player_name = "Family room"
        with patch.object(
            self.bjornify, "find_playing_speaker", return_value=speaker
        ) as find:
            asyncio.run(self.bjornify.pause_track.callback(context))
            asyncio.run(self.bjornify.pause_slash.callback(interaction))
        self.assertEqual(find.call_count, 2)
        self.assertEqual(speaker.pause.call_count, 2)
        context.message.add_reaction.assert_awaited_once_with("✅")
        interaction.followup.send.assert_awaited_once_with(
            "✅ Paused playback.", ephemeral=True
        )

    def test_home_assistant_success(self):
        """Assist responses are extracted and authentication is supplied."""
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "response": {"speech": {"plain": {"speech": "The lights are on."}}}
        }

        with patch.object(self.hass.requests, "post", return_value=response) as post:
            result = self.hass.send_query_to_ha_assist("Turn on the lights")

        self.assertEqual(result, "The lights are on.")
        post.assert_called_once_with(
            "https://homeassistant.invalid/api/conversation/process",
            json={"text": "Turn on the lights", "language": "en"},
            headers={
                "Authorization": "Bearer test-ha-token",
                "Content-Type": "application/json",
            },
            timeout=30,
        )

    def test_home_assistant_http_failure(self):
        """Non-successful HTTP responses are handled without JSON parsing."""
        response = MagicMock(status_code=503)
        with patch.object(self.hass.requests, "post", return_value=response):
            result = self.hass.send_query_to_ha_assist("Status")

        self.assertEqual(result, API_ERROR)
        response.json.assert_not_called()

    def test_home_assistant_timeout(self):
        """Network timeouts are converted to a readable bot response."""
        with patch.object(
            self.hass.requests,
            "post",
            side_effect=requests.Timeout("no response"),
        ):
            result = self.hass.send_query_to_ha_assist("Status")

        self.assertEqual(result, API_ERROR)


if __name__ == "__main__":
    unittest.main()
