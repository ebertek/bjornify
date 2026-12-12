"""Regression tests for the single administrator CLI.

All Spotify, Sonos and OAuth operations are mocked; no live accounts required.
"""

import contextlib
import importlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bjornify"))
cli = importlib.import_module("cli")


class UnifiedCliTests(unittest.TestCase):
    """Test CLI dispatch and privacy without using any external services."""

    def test_spotify_diagnostics_default_and_full(self):
        """Route both modes to the existing Spotify authorization module."""
        with patch.object(cli.spotify_auth, "main", return_value=0) as main:
            self.assertEqual(cli.main(["spotify", "diagnostics"]), 0)
            main.assert_called_once_with(["diagnostics"])
            main.reset_mock()
            self.assertEqual(cli.main(["spotify", "diagnostics", "--full"]), 0)
            main.assert_called_once_with(["diagnostics", "--full"])

    def test_spotify_authorization_preserves_interactive_handler(self):
        """Do not duplicate Web API authorization or weaken its safeguards."""
        with patch.object(cli.spotify_auth, "main", return_value=0) as main:
            self.assertEqual(cli.main(["spotify", "authorize"]), 0)
            main.assert_called_once_with(["authorize"])

    def test_connect_commands_preserve_existing_handlers(self):
        """The public CLI delegates pairing and status to the grant module."""
        with patch.object(cli.connect_playback_auth, "main", return_value=0) as main:
            for operation in ("authorize", "status", "client-id"):
                self.assertEqual(cli.main(["connect", operation]), 0)
                main.assert_called_with([operation])
            self.assertEqual(main.call_count, 3)

    def test_disconnect_changes_only_selected_local_grants(self):
        """The unified CLI forgets web, playback, or both without calls to Spotify."""
        for selection in ("web", "playback", "both"):
            with (
                self.subTest(selection=selection),
                tempfile.TemporaryDirectory() as directory,
            ):
                paths = Path(directory)
                web = paths / "web.cache"
                playback = paths / "playback.cache"
                marker = paths / "notified"
                for file in (web, playback, marker):
                    file.write_text("synthetic-secret", encoding="utf-8")
                with (
                    patch.object(cli.spotify_auth, "TOKEN_CACHE_PATH", web),
                    patch.object(cli.connect_playback_auth, "CACHE_PATH", playback),
                    patch("spotify_disconnect.ALERT_MARKER", marker),
                    io.StringIO() as output,
                    redirect_stdout(output),
                ):
                    self.assertEqual(cli.main(["spotify", "disconnect", selection]), 0)
                    self.assertIn("Remove Access", output.getvalue())
                    self.assertNotIn("synthetic-secret", output.getvalue())
                self.assertEqual(web.exists(), selection == "playback")
                self.assertEqual(playback.exists(), selection == "web")
                self.assertEqual(marker.exists(), selection == "playback")

    def test_private_token_pipes_remain_internal_only(self):
        """Keep raw token operations out of the administrator CLI."""
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            cli.main(["connect", "pipe-dual"])
        self.assertEqual(error.exception.code, 2)

    def test_sonos_discovery_hides_addresses_by_default(self):
        """Sonos information stays readable without leaking private network data."""
        speaker = MagicMock()
        speaker.player_name = "Test Room"
        speaker.ip_address = "192.0.2.10"
        speaker.get_current_transport_info.return_value = {
            "current_transport_state": "PLAYING"
        }
        with (
            patch.object(cli.soco, "discover", return_value={speaker}) as discover,
            io.StringIO() as output,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(cli.main(["sonos", "devices"]), 0)
            report = json.loads(output.getvalue())
        self.assertEqual(report, [{"name": "Test Room", "state": "PLAYING"}])
        discover.assert_called_once_with(timeout=3)

    def test_sonos_full_explicitly_includes_address(self):
        """Full mode is a deliberate local-only opt-in."""
        speaker = MagicMock()
        speaker.player_name = "Test Room"
        speaker.ip_address = "192.0.2.10"
        speaker.get_current_transport_info.return_value = {}
        with (
            patch.object(cli.soco, "discover", return_value={speaker}),
            io.StringIO() as output,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(cli.main(["sonos", "devices", "--full"]), 0)
            report = json.loads(output.getvalue())
        self.assertEqual(report[0]["ip_address"], "192.0.2.10")

    def test_missing_subcommand_is_rejected(self):
        """Do not run any default maintenance or authorization action."""
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            cli.main(["connect"])
        self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
