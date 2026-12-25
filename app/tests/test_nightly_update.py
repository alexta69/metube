"""Tests for nightly yt-dlp update scheduling helpers."""

from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from aiohttp.web import GracefulExit

import main
from main import seconds_until_next_daily_time


class NightlyUpdateTests(unittest.TestCase):
    def test_seconds_until_later_today(self):
        now = datetime(2026, 6, 4, 10, 0, 0)
        delay = seconds_until_next_daily_time("15:30", now)
        self.assertEqual(delay, 5 * 3600 + 30 * 60)

    def test_seconds_until_wraps_to_next_day(self):
        now = datetime(2026, 6, 4, 18, 0, 0)
        delay = seconds_until_next_daily_time("04:00", now)
        self.assertEqual(delay, 10 * 3600)

    def test_seconds_until_same_minute_is_next_day(self):
        now = datetime(2026, 6, 4, 4, 0, 30)
        delay = seconds_until_next_daily_time("04:00", now)
        self.assertAlmostEqual(delay, 24 * 3600 - 30, delta=1)


class StopRequestTests(unittest.TestCase):
    """A stop signal, and the restart a yt-dlp update asks for."""

    def test_a_stop_is_begun_once(self):
        # GracefulExit ends what the event loop is running. Raised again it
        # ended the shutdown itself: the downloads were left running, the
        # queues open, and the exit status was 1.
        with patch.object(main, "_STOPPING", False):
            with self.assertRaises(GracefulExit):
                main._on_stop_signal()
            main._on_stop_signal()
            main._request_graceful_exit()

    def test_a_stop_signal_during_a_restart_for_an_update_makes_it_a_stop(self):
        # Exit status 42 has the entrypoint start MeTube again.
        with patch.object(main, "_STOPPING", True), patch.object(main, "_RESTART_FOR_UPDATE", True):
            main._on_stop_signal()
            self.assertFalse(main._RESTART_FOR_UPDATE)


if __name__ == "__main__":
    unittest.main()
