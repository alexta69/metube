"""Tests for pure helpers in ``main`` (legacy API migration, logging, JSON serializer)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import unittest
from unittest.mock import patch

import main


class MigrateLegacyRequestTests(unittest.TestCase):
    def test_already_new_schema_unchanged(self):
        post = {"download_type": "video", "codec": "h264", "format": "mp4", "quality": "1080"}
        before = post.copy()
        self.assertIs(main._migrate_legacy_request(post), post)
        self.assertEqual(post, before)

    def test_legacy_audio_m4a(self):
        post = {"format": "m4a", "quality": "best"}
        main._migrate_legacy_request(post)
        self.assertEqual(post["download_type"], "audio")
        self.assertEqual(post["codec"], "auto")
        self.assertEqual(post["format"], "m4a")

    def test_legacy_audio_without_a_quality_is_best_as_legacy_video_is(self):
        post = {"format": "mp3"}
        main._migrate_legacy_request(post)
        self.assertEqual((post["download_type"], post["format"], post["quality"]), ("audio", "mp3", "best"))

    def test_legacy_thumbnail(self):
        post = {"format": "thumbnail", "quality": "best"}
        main._migrate_legacy_request(post)
        self.assertEqual(post["download_type"], "thumbnail")
        self.assertEqual(post["format"], "jpg")
        self.assertEqual(post["quality"], "best")

    def test_legacy_captions_with_subtitle_format(self):
        post = {"format": "captions", "subtitle_format": "vtt", "quality": "best"}
        main._migrate_legacy_request(post)
        self.assertEqual(post["download_type"], "captions")
        self.assertEqual(post["format"], "vtt")

    def test_legacy_video_best_ios(self):
        post = {"format": "any", "quality": "best_ios", "video_codec": "auto"}
        main._migrate_legacy_request(post)
        self.assertEqual(post["download_type"], "video")
        self.assertEqual(post["format"], "ios")
        self.assertEqual(post["quality"], "best")

    def test_legacy_video_quality_audio_maps_to_m4a(self):
        post = {"format": "mp4", "quality": "audio", "video_codec": "h264"}
        main._migrate_legacy_request(post)
        self.assertEqual(post["download_type"], "audio")
        self.assertEqual(post["format"], "m4a")
        self.assertEqual(post["quality"], "best")

    def test_legacy_video_default(self):
        post = {"format": "mp4", "quality": "1080", "video_codec": "h265"}
        main._migrate_legacy_request(post)
        self.assertEqual(post["download_type"], "video")
        self.assertEqual(post["codec"], "h265")
        self.assertEqual(post["format"], "mp4")
        self.assertEqual(post["quality"], "1080")


class ParseLogLevelTests(unittest.TestCase):
    def test_valid_levels(self):
        self.assertEqual(main.parseLogLevel("INFO"), logging.INFO)
        self.assertEqual(main.parseLogLevel("debug"), logging.DEBUG)

    def test_invalid_returns_none(self):
        self.assertIsNone(main.parseLogLevel("not_a_level"))
        self.assertIsNone(main.parseLogLevel(123))
        # Attributes of the logging module that are not levels.
        self.assertIsNone(main.parseLogLevel("basic_format"))
        self.assertIsNone(main.parseLogLevel("NOTSET"))

    def test_none_silences_everything(self):
        # Documented in the README since the variable was added, but used to
        # fall back to INFO.
        self.assertGreater(main.parseLogLevel("NONE"), logging.CRITICAL)
        self.assertGreater(main.parseLogLevel("none"), logging.CRITICAL)


class ObjectSerializerTests(unittest.TestCase):
    def test_dict_like_object(self):
        class Obj:
            def __init__(self):
                self.a = 1

        ser = main.ObjectSerializer()
        self.assertEqual(json.loads(ser.encode(Obj())), {"a": 1})

    def test_generator_becomes_list(self):
        ser = main.ObjectSerializer()

        def gen():
            yield 1
            yield 2

        self.assertEqual(json.loads(ser.encode(gen())), [1, 2])

    def test_string_not_split_to_chars(self):
        ser = main.ObjectSerializer()
        self.assertEqual(json.loads(ser.encode("hello")), "hello")


class FrontendSafeTests(unittest.TestCase):
    def test_only_expected_keys(self):
        safe = main.config.frontend_safe()
        for key in main.Config._FRONTEND_KEYS:
            self.assertIn(key, safe)
        self.assertNotIn("YTDL_OPTIONS", safe)
        self.assertNotIn("DOWNLOAD_DIR", safe)
        self.assertIn("ALLOW_YTDL_OPTIONS_OVERRIDES", safe)


class ParseYtdlOverridesTests(unittest.TestCase):
    def test_empty_override_string_returns_empty_dict(self):
        self.assertEqual(main._parse_ytdl_options_overrides("", enabled=False), {})

    def test_rejects_non_object_json(self):
        with self.assertRaisesRegex(main.web.HTTPBadRequest, "must be a JSON object"):
            main._parse_ytdl_options_overrides('["bad"]', enabled=True)

    def test_rejects_non_empty_overrides_when_disabled(self):
        with self.assertRaisesRegex(main.web.HTTPBadRequest, "ytdl_options_overrides are disabled"):
            main._parse_ytdl_options_overrides('{"exec": "rm -rf /"}', enabled=False)

    def test_allows_any_keys_when_enabled(self):
        self.assertEqual(
            main._parse_ytdl_options_overrides('{"exec": "rm -rf /"}', enabled=True),
            {"exec": "rm -rf /"},
        )


class ParseDownloadOptionsTests(unittest.TestCase):
    _BODY = {"url": "https://example.com/v", "download_type": "video", "format": "any", "quality": "best"}

    def _parse(self, **fields):
        return main.parse_download_options({**self._BODY, **fields})[1]

    def _rejects(self, message, **fields):
        with self.assertRaisesRegex(main.web.HTTPBadRequest, message):
            self._parse(**fields)

    def test_string_and_numeric_booleans_are_coerced(self):
        # 'false' used to pass through as a truthy string: split_by_chapters
        # split anyway, and auto_start (tested with `is True`) parked even
        # 'true' in Pending.
        for raw, expected in (("true", True), ("false", False), ("1", True), ("0", False),
                              (1, True), (0, False), (True, True), (False, False)):
            with self.subTest(raw=raw):
                parsed = self._parse(auto_start=raw, split_by_chapters=raw, sponsorblock=raw)
                self.assertIs(parsed.auto_start, expected)
                self.assertIs(parsed.split_by_chapters, expected)
                self.assertIs(parsed.sponsorblock, expected)

    def test_boolean_defaults(self):
        parsed = self._parse()
        self.assertIs(parsed.auto_start, True)
        self.assertIs(parsed.split_by_chapters, False)
        self.assertIs(parsed.sponsorblock, False)
        parsed = self._parse(auto_start="", split_by_chapters=None)
        self.assertIs(parsed.auto_start, True)
        self.assertIs(parsed.split_by_chapters, False)

    def test_unrecognised_booleans_are_refused(self):
        for field in ("auto_start", "split_by_chapters", "sponsorblock"):
            for raw in ("yes please", 2, [], {}):
                with self.subTest(field=field, raw=raw):
                    self._rejects(f"{field} must be a boolean", **{field: raw})

    def test_playlist_item_limit(self):
        self.assertEqual(self._parse(playlist_item_limit="5").playlist_item_limit, 5)
        self.assertEqual(self._parse(playlist_item_limit=0).playlist_item_limit, 0)
        # float("inf") is what json.loads makes of 1e999; int() raises
        # OverflowError for it, which used to escape as a 500.
        for raw in (-1, "-5"):
            with self.subTest(raw=raw):
                self._rejects("playlist_item_limit must not be negative", playlist_item_limit=raw)
        for raw in ("abc", True, [1], float("inf"), float("nan")):
            with self.subTest(raw=raw):
                self._rejects("playlist_item_limit must be an integer", playlist_item_limit=raw)

    def test_clip_values_must_be_finite(self):
        # json.loads accepts NaN and Infinity, and float() their spellings.
        # Accepted, the value was stored with the download and sent to every
        # browser as a bare NaN or Infinity, which JSON.parse refuses: the
        # page then showed no queue at all until the row was removed by hand.
        # 400 digits are more than a float holds, and 5000 more than int()
        # takes from a string.
        many_digits = "9" * 400
        too_many_digits = "9" * 5000
        for raw in (float("nan"), float("inf"), "nan:10", "inf:0", "1e999:0", "1e308:0:0",
                    many_digits, many_digits + "h", too_many_digits, too_many_digits + "h",
                    too_many_digits + "m", "1h" + too_many_digits + "s"):
            for field in ("clip_start", "clip_end"):
                with self.subTest(field=field, raw=raw):
                    self._rejects("clip timestamp", **{field: raw})

    def test_oversized_url_t_param_is_not_a_clip_start(self):
        for digits in (400, 5000):
            url = "https://www.youtube.com/watch?v=1&t=" + "9" * digits
            for suffix in ("", "h"):
                with self.subTest(digits=digits, suffix=suffix):
                    parsed_url, parsed = main.parse_download_options({**self._BODY, "url": url + suffix})
                    self.assertEqual(parsed_url, url + suffix)
                    self.assertIsNone(parsed.clip_start)

    def test_string_fields_must_be_strings(self):
        # A non-string prefix reached DownloadInfo's len() and was a 500.
        for field in ("folder", "custom_name_prefix", "chapter_template"):
            for raw in (7, ["a"], {"a": 1}, True):
                with self.subTest(field=field, raw=raw):
                    self._rejects(f"'{field}' must be a string", **{field: raw})
        parsed = self._parse(folder=None, custom_name_prefix=None, chapter_template=None)
        self.assertIsNone(parsed.folder)
        self.assertEqual(parsed.custom_name_prefix, "")
        self.assertEqual(parsed.chapter_template, main.config.OUTPUT_TEMPLATE_CHAPTER)

    def test_accepts_known_preset_and_overrides(self):
        previous = dict(main.config.YTDL_OPTIONS_PRESETS)
        previous_allow = main.config.ALLOW_YTDL_OPTIONS_OVERRIDES
        main.config.YTDL_OPTIONS_PRESETS = {"With subtitles": {"writesubtitles": True}}
        main.config.ALLOW_YTDL_OPTIONS_OVERRIDES = True
        try:
            url, parsed = main.parse_download_options({
                "url": "https://example.com/v",
                "download_type": "video",
                "codec": "auto",
                "format": "any",
                "quality": "best",
                "ytdl_options_preset": "With subtitles",
                "ytdl_options_overrides": '{"writesubtitles": true}',
            })
        finally:
            main.config.YTDL_OPTIONS_PRESETS = previous
            main.config.ALLOW_YTDL_OPTIONS_OVERRIDES = previous_allow
        self.assertEqual(parsed.ytdl_options_presets, ("With subtitles",))
        self.assertEqual(parsed.ytdl_options_overrides, {"writesubtitles": True})

    def test_accepts_multiple_presets_in_order(self):
        previous = dict(main.config.YTDL_OPTIONS_PRESETS)
        main.config.YTDL_OPTIONS_PRESETS = {
            "A": {"writesubtitles": True},
            "B": {"writesubtitles": False},
        }
        try:
            url, parsed = main.parse_download_options({
                "url": "https://example.com/v",
                "download_type": "video",
                "codec": "auto",
                "format": "any",
                "quality": "best",
                "ytdl_options_presets": ["A", "B"],
            })
        finally:
            main.config.YTDL_OPTIONS_PRESETS = previous
        self.assertEqual(parsed.ytdl_options_presets, ("A", "B"))

    def test_legacy_singular_preset_string_normalized_to_list(self):
        previous = dict(main.config.YTDL_OPTIONS_PRESETS)
        main.config.YTDL_OPTIONS_PRESETS = {"Solo": {}}
        try:
            url, parsed = main.parse_download_options({
                "url": "https://example.com/v",
                "download_type": "video",
                "codec": "auto",
                "format": "any",
                "quality": "best",
                "ytdl_options_preset": "Solo",
            })
        finally:
            main.config.YTDL_OPTIONS_PRESETS = previous
        self.assertEqual(parsed.ytdl_options_presets, ("Solo",))

    def test_rejects_unknown_preset(self):
        with self.assertRaisesRegex(main.web.HTTPBadRequest, "ytdl_options_presets must only contain configured preset names"):
            main.parse_download_options({
                "url": "https://example.com/v",
                "download_type": "video",
                "codec": "auto",
                "format": "any",
                "quality": "best",
                "ytdl_options_presets": ["Missing preset"],
            })

    def test_rejects_unknown_preset_in_list(self):
        previous = dict(main.config.YTDL_OPTIONS_PRESETS)
        main.config.YTDL_OPTIONS_PRESETS = {"Known": {}}
        try:
            with self.assertRaisesRegex(main.web.HTTPBadRequest, "ytdl_options_presets must only contain configured preset names"):
                main.parse_download_options({
                    "url": "https://example.com/v",
                    "download_type": "video",
                    "codec": "auto",
                    "format": "any",
                    "quality": "best",
                    "ytdl_options_presets": ["Known", "Nope"],
                })
        finally:
            main.config.YTDL_OPTIONS_PRESETS = previous

    def test_clip_start_end_seconds_and_clock(self):
        url, parsed = main.parse_download_options({
            "url": "https://example.com/watch?v=1",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
            "clip_start": "2:26",
            "clip_end": "3:24",
        })
        self.assertEqual(parsed.clip_start, 146.0)
        self.assertEqual(parsed.clip_end, 204.0)

    def test_clip_url_t_param_strips_query_and_sets_start(self):
        url, parsed = main.parse_download_options({
            "url": "https://www.youtube.com/watch?v=1&t=855s",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
        })
        self.assertEqual(url, "https://www.youtube.com/watch?v=1")
        self.assertEqual(parsed.clip_start, 855.0)
        self.assertIsNone(parsed.clip_end)

    def test_clip_explicit_start_wins_over_url_t(self):
        url, parsed = main.parse_download_options({
            "url": "https://www.youtube.com/watch?v=1&t=100",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
            "clip_start": "50",
        })
        self.assertEqual(url, "https://www.youtube.com/watch?v=1")
        self.assertEqual(parsed.clip_start, 50.0)
        self.assertIsNone(parsed.clip_end)

    def test_clip_end_only_sets_start_zero_and_strips_url_t(self):
        url, parsed = main.parse_download_options({
            "url": "https://www.youtube.com/watch?v=1&t=999",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
            "clip_end": "60",
        })
        self.assertEqual(url, "https://www.youtube.com/watch?v=1")
        self.assertEqual(parsed.clip_start, 0.0)
        self.assertEqual(parsed.clip_end, 60.0)

    def test_clip_url_t_param_ignored_on_non_youtube_host(self):
        # 't' is a generic query param name; only rewrite it on YouTube hosts
        # so an unrelated site's URL isn't silently mutated with a bogus clip.
        url, parsed = main.parse_download_options({
            "url": "https://example.com/watch?v=1&t=855s",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
        })
        self.assertEqual(url, "https://example.com/watch?v=1&t=855s")
        self.assertIsNone(parsed.clip_start)
        self.assertIsNone(parsed.clip_end)

    def test_extract_t_query_youtu_be_short_host(self):
        cleaned, start = main._extract_t_query_from_url("https://youtu.be/abc123?t=90")
        self.assertEqual(cleaned, "https://youtu.be/abc123")
        self.assertEqual(start, 90.0)

    def test_clip_rejects_end_before_start(self):
        with self.assertRaisesRegex(main.web.HTTPBadRequest, "clip_end must be greater than clip_start"):
            main.parse_download_options({
                "url": "https://example.com/watch?v=1",
                "download_type": "video",
                "codec": "auto",
                "format": "any",
                "quality": "best",
                "clip_start": "100",
                "clip_end": "50",
            })

    def test_clip_rejected_for_captions(self):
        with self.assertRaisesRegex(main.web.HTTPBadRequest, "only supported for video and audio downloads"):
            main.parse_download_options({
                "url": "https://example.com/watch?v=1",
                "download_type": "captions",
                "codec": "auto",
                "format": "srt",
                "quality": "best",
                "clip_start": "1",
            })

    def test_video_password_passed_through_unchanged(self):
        # Not stripped: leading/trailing spaces may be part of the password.
        url, parsed = main.parse_download_options({
            "url": "https://example.com/watch?v=1",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
            "video_password": "  s3cret pw  ",
        })
        self.assertEqual(parsed.video_password, "  s3cret pw  ")

    def test_video_password_missing_defaults_to_none(self):
        url, parsed = main.parse_download_options({
            "url": "https://example.com/watch?v=1",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
        })
        self.assertIsNone(parsed.video_password)

    def test_video_password_empty_string_becomes_none(self):
        url, parsed = main.parse_download_options({
            "url": "https://example.com/watch?v=1",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "quality": "best",
            "video_password": "",
        })
        self.assertIsNone(parsed.video_password)

    def test_video_password_rejects_non_string(self):
        with self.assertRaisesRegex(main.web.HTTPBadRequest, "video_password must be a string"):
            main.parse_download_options({
                "url": "https://example.com/watch?v=1",
                "download_type": "video",
                "codec": "auto",
                "format": "any",
                "quality": "best",
                "video_password": 123,
            })


class GetCustomDirsTests(unittest.TestCase):
    def test_works_without_a_running_event_loop(self):
        # get_custom_dirs() used to time its cache via
        # asyncio.get_running_loop().time(), which raises RuntimeError outside
        # a running loop (e.g. when called from a plain executor thread). It
        # must work from a synchronous context too.
        result = main.get_custom_dirs()
        self.assertIn("download_dir", result)
        self.assertIn("audio_download_dir", result)
        self.assertIn("", result["download_dir"])

    def test_cache_lasts_from_the_end_of_a_slow_walk(self):
        # The cache was stamped with the time the walk began. On a library
        # that takes longer to walk than the cache lives, every entry was
        # stale the moment it was stored, and each request walked again.
        clock = [1000.0]
        walks = []

        def slow_walk(base):
            walks.append(base)
            clock[0] += 60  # far longer than the cache lives
            return [""]

        with patch.object(main, "_custom_dirs_cache", None), \
                patch.object(main, "_list_subdirs", slow_walk), \
                patch.object(main.time, "monotonic", lambda: clock[0]):
            first = main.get_custom_dirs()
            walked_once = len(walks)
            self.assertIs(main.get_custom_dirs(), first)
            self.assertEqual(len(walks), walked_once)

            clock[0] += main._CUSTOM_DIRS_CACHE_TTL_SECONDS + 1
            main.get_custom_dirs()
            self.assertGreater(len(walks), walked_once)

    def test_lists_subdirectories_relative_to_the_base_minus_excluded_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            for d in ("Music/Albums", ".hidden", "@eaDir", "Shows"):
                os.makedirs(os.path.join(tmp, d))
            dirs = main._list_subdirs(tmp)
            self.assertEqual(dirs[0], "")
            self.assertEqual(sorted(dirs), ["", "Music", "Music/Albums", "Shows"])
            # The default DOWNLOAD_DIR is '.', and stripping it as a string
            # prefix used to list '.hidden' as 'hidden', past the exclusion.
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                self.assertEqual(sorted(main._list_subdirs(".")), ["", "Music", "Music/Albums", "Shows"])
            finally:
                os.chdir(cwd)

    def test_missing_base_still_offers_the_base_itself(self):
        self.assertEqual(main._list_subdirs("/nonexistent/metube-test"), [""])


if __name__ == "__main__":
    unittest.main()


class WarnIfCookiefileShadowedTests(unittest.TestCase):
    """Issue #881: an uploaded cookies file wins over an operator-configured
    cookiefile, and used to do so with no way for anyone to notice."""

    def setUp(self):
        self._saved = main.config.YTDL_OPTIONS
        main.config.YTDL_OPTIONS = dict(self._saved)

    def tearDown(self):
        main.config.YTDL_OPTIONS = self._saved

    def test_warns_when_a_different_cookiefile_is_configured(self):
        main.config.YTDL_OPTIONS["cookiefile"] = "/cookies/cookies.txt"
        with self.assertLogs("main", level="WARNING") as cm:
            main.warn_if_cookiefile_shadowed()
        joined = "\n".join(cm.output)
        self.assertIn("/cookies/cookies.txt", joined)
        self.assertIn(main.COOKIES_PATH, joined)

    def test_silent_when_no_cookiefile_configured(self):
        main.config.YTDL_OPTIONS.pop("cookiefile", None)
        with self.assertNoLogs("main", level="WARNING"):
            main.warn_if_cookiefile_shadowed()

    def test_silent_when_configured_file_is_the_uploaded_one(self):
        # The steady state after an upload: re-running must not nag.
        main.config.YTDL_OPTIONS["cookiefile"] = main.COOKIES_PATH
        with self.assertNoLogs("main", level="WARNING"):
            main.warn_if_cookiefile_shadowed()

    def test_silent_on_non_string_or_empty_values(self):
        for value in (None, "", 0, [], {}):
            main.config.YTDL_OPTIONS["cookiefile"] = value
            with self.assertNoLogs("main", level="WARNING"):
                main.warn_if_cookiefile_shadowed()


class WatchOptionsFileTests(unittest.IsolatedAsyncioTestCase):
    """The hot reload has to survive the file being replaced, which is how
    editors, `sed -i` and config tools save it."""

    async def _wait_for(self, predicate, timeout=10.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def test_reloads_after_every_atomic_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'opts.json')
            with open(path, 'w') as f:
                f.write('{}')
            calls = []

            async def on_change():
                calls.append(1)

            stop = asyncio.Event()
            task = asyncio.create_task(main._watch_file(path, on_change, debounce=50, stop_event=stop))
            try:
                await asyncio.sleep(0.5)  # let the watcher attach
                for expected, body in enumerate(('{"a": 1}', '{"a": 22}'), start=1):
                    tmp_path = path + '.tmp'
                    with open(tmp_path, 'w') as f:
                        f.write(body)
                    os.replace(tmp_path, path)
                    self.assertTrue(await self._wait_for(lambda: len(calls) >= expected),
                                    f'replace #{expected} was not noticed')
                with open(path, 'a') as f:
                    f.write(' ')
                self.assertTrue(await self._wait_for(lambda: len(calls) >= 3),
                                'an in-place edit after the replaces was not noticed')
            finally:
                stop.set()
                await asyncio.wait_for(task, timeout=5)

    async def test_presets_file_is_reloaded_and_clients_are_told(self):
        # The README has said the presets file is "reloaded when it changes"
        # since presets were added, but only YTDL_OPTIONS_FILE was watched:
        # presets changed on the next restart.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'presets.json')
            with open(path, 'w') as f:
                f.write('{"Old": {}}')
            emitted = []

            async def emit(event, data=None, **_kwargs):
                emitted.append((event, json.loads(data)))

            stop = asyncio.Event()
            with patch.object(main.config, 'YTDL_OPTIONS_PRESETS_FILE', path), \
                    patch.object(main.config, 'YTDL_OPTIONS_PRESETS', {"Old": {}}), \
                    patch.dict(os.environ, {'YTDL_OPTIONS_PRESETS': '{}'}), \
                    patch.object(main.sio, 'emit', emit):
                started = []
                with patch.object(main.bg_tasks, 'create_task', lambda coro, name=None: started.append((name, coro))):
                    await main.watch_files()
                names = [name for name, _coro in started]
                for _name, coro in started:
                    coro.close()
                self.assertIn('watch_ytdl_option_presets_file', names)

                task = asyncio.create_task(
                    main._watch_file(path, main._reload_ytdl_option_presets, debounce=50, stop_event=stop))
                try:
                    await asyncio.sleep(0.5)
                    with open(path + '.tmp', 'w') as f:
                        f.write('{"New": {"writesubtitles": true}}')
                    os.replace(path + '.tmp', path)
                    self.assertTrue(await self._wait_for(lambda: len(emitted) >= 1), 'the change was not noticed')
                    self.assertEqual(sorted(main.config.YTDL_OPTIONS_PRESETS), ['New'])
                    self.assertEqual(emitted[0], ('ytdl_option_presets_changed', {'success': True, 'msg': ''}))

                    with open(path, 'w') as f:
                        f.write('{"New": ')
                    self.assertTrue(await self._wait_for(lambda: len(emitted) >= 2), 'the bad save was not noticed')
                    self.assertFalse(emitted[1][1]['success'])
                    self.assertEqual(sorted(main.config.YTDL_OPTIONS_PRESETS), ['New'])
                finally:
                    stop.set()
                    await asyncio.wait_for(task, timeout=5)

    async def test_ignores_other_files_in_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'opts.json')
            with open(path, 'w') as f:
                f.write('{}')
            calls = []

            async def on_change():
                calls.append(1)

            stop = asyncio.Event()
            task = asyncio.create_task(main._watch_file(path, on_change, debounce=50, stop_event=stop))
            try:
                await asyncio.sleep(0.5)
                with open(os.path.join(tmp, 'other.txt'), 'w') as f:
                    f.write('x')
                await asyncio.sleep(1.0)
                self.assertEqual(calls, [])
            finally:
                stop.set()
                await asyncio.wait_for(task, timeout=5)
