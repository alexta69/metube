"""Tests for pure helpers and migration logic in ``ytdl``.

These run against the real yt-dlp, as every other test module does.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import json
import os
import signal
import tempfile
import threading
import time
import types
import unittest
import warnings
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock, patch

from yt_dlp.postprocessor.common import PostProcessor

import ytdl
from state_store import to_json_compatible
from ytdl import (
    Download,
    DownloadInfo,
    MusicMetadataPreProcessor,
    _compact_persisted_entry,
    _convert_srt_to_txt_file,
    _join_prefix,
    _pot_provider_urls,
    _prefix_outtmpl_basename,
    _AlbumArtistPostProcessor,
    _resolve_outtmpl_fields,
    _sanitize_entry,
    _sanitize_path_component,
    _short_title_for_failed_url,
)

class JoinPrefixTests(unittest.TestCase):
    def test_dot_separates_a_prefix_without_its_own_separator(self):
        self.assertEqual(_join_prefix("Show", "Title.mp4"), "Show.Title.mp4")
        self.assertEqual(_join_prefix("%(upload_date)s", "%(title)s"), "%(upload_date)s.%(title)s")

    def test_prefix_ending_in_a_separator_gets_no_dot(self):
        """Issue #994: "Show - " gave "Show - .Title"."""
        for prefix in ("Show - ", "Show ", "Show-", "Show_", "Show."):
            self.assertEqual(_join_prefix(prefix, "Title"), prefix + "Title")

    def test_download_info_title_and_output_template(self):
        info = DownloadInfo(
            id="v1", title="One", url="https://example.com/v1", quality="best",
            download_type="video", codec="auto", format="any", folder="",
            custom_name_prefix="Show - ", error=None, entry=None,
            playlist_item_limit=0, split_by_chapters=False, chapter_template="",
        )
        self.assertEqual(info.title, "Show - One")
        self.assertEqual(_prefix_outtmpl_basename("Show/%(title)s.%(ext)s", "Show - "),
                         "Show/Show - %(title)s.%(ext)s")


class AlbumArtistPostProcessorTests(unittest.TestCase):
    def setUp(self):
        self.postprocessor = _AlbumArtistPostProcessor()

    def test_fills_album_artist_from_artist(self):
        info = {'album': 'CrasH Talk', 'artist': 'ScHoolboy Q'}

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artist'], 'ScHoolboy Q')

    def test_uses_main_artist_for_featured_track(self):
        info = {
            'album': 'CrasH Talk',
            'artists': ['ScHoolboy Q · Travis Scott'],
        }

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artist'], 'ScHoolboy Q')

    def test_uses_topic_channel_artist_for_joint_album(self):
        info = {
            'album': 'Watch the Throne',
            'artists': ['JAY-Z', 'Kanye West'],
            'channel': 'JAY-Z & Kanye West - Topic',
        }

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artist'], 'JAY-Z & Kanye West')

    def test_uses_topic_uploader_and_strips_suffix_for_compilation(self):
        info = {
            'album': 'Compilation',
            'artist': 'Track Artist',
            'channel': 'Regular Channel',
            'uploader': 'Various Artists - Topic',
        }

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artist'], 'Various Artists')

    def test_regular_channel_falls_back_to_main_artist(self):
        info = {
            'album': 'Album',
            'artist': 'Track Artist',
            'channel': 'Label Channel',
        }

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artist'], 'Track Artist')

    def test_preserves_explicit_various_artists(self):
        info = {
            'album': 'Revenge of the Dreamers III',
            'artist': 'J. Cole',
            'album_artist': 'Various Artists',
        }

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artist'], 'Various Artists')

    def test_preserves_existing_album_artists_list(self):
        info = {
            'album': 'Album',
            'artist': 'Track Artist',
            'album_artists': ['Album Artist'],
        }

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artists'], ['Album Artist'])
        self.assertNotIn('album_artist', result)

    def test_uses_first_artist_when_artist_list_has_multiple_entries(self):
        info = {'album': 'Album', 'artists': ['Main Artist', 'Featured Artist']}

        _, result = self.postprocessor.run(info)

        self.assertEqual(result['album_artist'], 'Main Artist')

    def test_does_not_fill_without_album(self):
        info = {'artist': 'Standalone Artist'}

        _, result = self.postprocessor.run(info)

        self.assertNotIn('album_artist', result)
        self.assertNotIn('album_artists', result)

    def test_does_not_fill_without_artist(self):
        info = {'album': 'Instrumental Album'}

        _, result = self.postprocessor.run(info)

        self.assertNotIn('album_artist', result)
        self.assertNotIn('album_artists', result)


class AlbumArtistRegistrationTests(unittest.TestCase):
    def test_audio_download_registers_pre_process_postprocessor(self):
        download = _make_test_download()
        download.info.download_type = 'audio'
        fake_ydl = MagicMock()

        with patch('ytdl._ConfinedYoutubeDL', return_value=fake_ydl):
            result = download._make_youtube_dl({'quiet': True})

        self.assertIs(result, fake_ydl)
        album_artist_call = fake_ydl.add_post_processor.call_args_list[0]
        postprocessor, = album_artist_call.args
        self.assertIsInstance(postprocessor, _AlbumArtistPostProcessor)
        self.assertEqual(album_artist_call.kwargs, {'when': 'pre_process'})
        metadata_pre_call = fake_ydl.add_post_processor.call_args_list[1]
        metadata_preprocessor, = metadata_pre_call.args
        self.assertIsInstance(metadata_preprocessor, MusicMetadataPreProcessor)
        self.assertEqual(metadata_pre_call.kwargs, {'when': 'pre_process'})
        self.assertEqual(fake_ydl.add_post_processor.call_count, 2)

    def test_video_download_does_not_register_postprocessor(self):
        download = _make_test_download()
        fake_ydl = MagicMock()

        with patch('ytdl._ConfinedYoutubeDL', return_value=fake_ydl):
            download._make_youtube_dl({'quiet': True})

        fake_ydl.add_post_processor.assert_not_called()


class SanitizePathComponentTests(unittest.TestCase):
    def test_replaces_windows_invalid_chars(self):
        self.assertEqual(_sanitize_path_component('a:b*c?d"e<f>g|h'), "a_b_c_d_e_f_g_h")

    def test_non_string_passthrough(self):
        self.assertIs(_sanitize_path_component(None), None)
        self.assertEqual(_sanitize_path_component(42), 42)

    def test_strips_path_separators_and_traversal(self):
        result = _sanitize_path_component('../../../../etc/x')
        self.assertNotIn('..', result)
        self.assertNotIn('/', result)
        self.assertNotIn('\\', result)

    def test_strips_leading_absolute_path_separator(self):
        result = _sanitize_path_component('/tmp/x')
        self.assertFalse(result.startswith('/'))
        self.assertFalse(result.startswith('\\'))
        self.assertEqual(result, '_tmp_x')

    def test_collapses_slashes_in_legitimate_titles(self):
        self.assertEqual(_sanitize_path_component('AC/DC'), 'AC_DC')

    def test_empty_after_strip_becomes_underscore(self):
        self.assertEqual(_sanitize_path_component('   '), '_')


class ResolveOuttmplFieldsTests(unittest.TestCase):
    """Tests for _resolve_outtmpl_fields (delegates to yt-dlp's template engine)."""

    def test_builds_no_yt_dlp_instance_per_call(self):
        # This runs on the event loop once per playlist entry as a playlist is
        # added, and building a YoutubeDL takes tens of milliseconds: a
        # 1000-item playlist spent over half a minute of loop time on it.
        def refuse(*args, **kwargs):
            raise AssertionError("built a YoutubeDL to evaluate a template")

        with patch("ytdl.yt_dlp.YoutubeDL", refuse):
            result = _resolve_outtmpl_fields(
                "%(playlist_title)s/%(title)s.%(ext)s", {"playlist_title": "My PL"}, ("playlist",))
        self.assertEqual(result, "My PL/%(title)s.%(ext)s")

    def test_simple_playlist_substitution(self):
        info = {"playlist_title": "My PL", "playlist_index": "03"}
        result = _resolve_outtmpl_fields("%(playlist_title)s/%(title)s.%(ext)s", info, ("playlist",))
        self.assertEqual(result, "My PL/%(title)s.%(ext)s")

    def test_format_spec_int(self):
        info = {"playlist_index": "3"}
        result = _resolve_outtmpl_fields("%(playlist_index)02d-%(title)s", info, ("playlist",))
        self.assertEqual(result, "03-%(title)s")

    def test_non_targeted_fields_unchanged(self):
        info = {"playlist_title": "PL"}
        result = _resolve_outtmpl_fields("%(title)s/%(ext)s", info, ("playlist",))
        self.assertEqual(result, "%(title)s/%(ext)s")

    def test_default_value(self):
        info = {"playlist_index": "1"}
        result = _resolve_outtmpl_fields("%(playlist_title|Unknown)s/%(playlist_index)s", info, ("playlist",))
        self.assertEqual(result, "Unknown/1")

    def test_channel_prefix(self):
        info = {"channel": "MyChan", "channel_index": "05"}
        result = _resolve_outtmpl_fields("%(channel)s/%(channel_index)02d-%(title)s", info, ("channel",))
        self.assertEqual(result, "MyChan/05-%(title)s")

    def test_math_operation(self):
        info = {"playlist_index": "3"}
        result = _resolve_outtmpl_fields("%(playlist_index+100)d", info, ("playlist",))
        self.assertEqual(result, "103")

    def test_playlist_count_and_autonumber(self):
        info = {
            "playlist_title": "My PL",
            "playlist_index": "03",
            "playlist_count": 10,
            "playlist_autonumber": 3,
            "n_entries": 10,
            "__last_playlist_index": 10,
        }
        result = _resolve_outtmpl_fields(
            "%(playlist_title)s/%(playlist_autonumber)s of %(playlist_count)s - %(title)s.%(ext)s",
            info,
            ("playlist",),
        )
        # playlist_autonumber is auto-padded by yt-dlp using __last_playlist_index
        self.assertEqual(result, "My PL/03 of 10 - %(title)s.%(ext)s")

    def test_conditional_playlist_index(self):
        info = {
            "playlist_index": "5",
            "playlist_count": 10,
        }
        result = _resolve_outtmpl_fields(
            "%(playlist_index&{} - |)s%(title)s.%(ext)s",
            info,
            ("playlist",),
        )
        self.assertEqual(result, "5 - %(title)s.%(ext)s")

    def test_percent_in_value_is_literal_when_yt_dlp_renders_the_result(self):
        # yt-dlp renders the returned template again when it downloads the
        # item; a value must come out of that as it went in, and in the same
        # folder the feed's own metadata files get (rendered in one pass).
        ydl = ytdl.yt_dlp.YoutubeDL({'quiet': True})
        info = {'id': 'abc123', 'title': 'video', 'ext': 'mp4'}
        template = '%(playlist_title)s/%(title)s.%(ext)s'
        for title in ('Best of 100%%', 'Rates in %(id)s', '100% Hits', '50%(off)s'):
            with self.subTest(title=title):
                result = _resolve_outtmpl_fields(template, {'playlist_title': title}, ('playlist',))
                self.assertEqual(ydl.prepare_filename(info, outtmpl=result), f'{title}/video.mp4')
                self.assertEqual(
                    ydl.prepare_filename(info, outtmpl=result),
                    ydl.prepare_filename({**info, 'playlist_title': title}, outtmpl=template),
                )

    def test_malicious_playlist_title_cannot_escape_via_template(self):
        malicious_title = '/tmp/METUBE_ARBITRARY_WRITE_POC'
        entry = {
            'playlist_title': malicious_title,
            'playlist_index': '1',
            'title': 'video',
            'ext': 'mp4',
        }
        sanitized = {k: _sanitize_path_component(v) for k, v in entry.items()}
        template = '%(playlist_title)s/%(title)s.%(ext)s'
        result = _resolve_outtmpl_fields(template, sanitized, ('playlist',))
        marker = result.find('%(')
        literal_prefix = result[:marker] if marker != -1 else result
        self.assertNotIn('..', literal_prefix)
        self.assertFalse(literal_prefix.startswith('/'))
        self.assertFalse(literal_prefix.startswith('\\'))


class ConfinedYoutubeDLTests(unittest.TestCase):
    """The chokepoint: ``_ConfinedYoutubeDL.prepare_filename`` validates the
    *resolved* output path (after yt-dlp expands the template) and refuses any
    write outside the allowed roots. This is the single guard for the download-
    directory invariant across the main file, split-chapter files, thumbnails,
    subtitles, etc. — the ``..`` only exists post-expansion, so it is caught here
    rather than by any ingress string check.
    """

    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp())

    def _prepared_path(self, resolved, roots=None, state_dir=None):
        ydl = ytdl._ConfinedYoutubeDL.__new__(ytdl._ConfinedYoutubeDL)
        ydl._allowed_roots = [self.base] if roots is None else roots
        ydl._state_dir = state_dir
        with patch.object(
            ytdl.yt_dlp.YoutubeDL, "prepare_filename", return_value=resolved
        ):
            return ydl.prepare_filename({})

    def test_chapter_traversal_via_metadata_is_blocked(self):
        # e.g. chapter_template '%(section_title)s/%(section_title)s/pwned.%(ext)s'
        # with a chapter titled '..' expands to '../../pwned.mp4'.
        escaping = os.path.join(self.base, "..", "..", "pwned.mp4")
        with self.assertRaises(ytdl.yt_dlp.utils.DownloadError):
            self._prepared_path(escaping)

    def test_absolute_output_path_is_blocked(self):
        with self.assertRaises(ytdl.yt_dlp.utils.DownloadError):
            self._prepared_path("/etc/cron.d/evil")

    def test_path_inside_download_dir_is_allowed(self):
        ok = os.path.join(self.base, "Playlist", "video.mp4")
        self.assertEqual(self._prepared_path(ok), ok)

    def test_sibling_prefix_directory_is_blocked(self):
        # base '/x/downloads' must not be escapable to '/x/downloads-secret'.
        sibling = self.base + "-secret"
        with self.assertRaises(ytdl.yt_dlp.utils.DownloadError):
            self._prepared_path(os.path.join(sibling, "video.mp4"))

    def test_state_dir_inside_download_dir_is_blocked(self):
        # The Docker image keeps STATE_DIR at /downloads/.metube. A file a
        # download writes there would be read back as state on the next start.
        state = os.path.join(self.base, ".metube")
        for name in ("pending.json", "subscriptions.json", "anything.mp4"):
            with self.subTest(name=name), self.assertRaises(ytdl.yt_dlp.utils.DownloadError):
                self._prepared_path(os.path.join(state, name), state_dir=state)
        with self.assertRaises(ytdl.yt_dlp.utils.DownloadError):
            self._prepared_path(os.path.join(state, "sub", "x.mp4"), state_dir=state)

    def test_sibling_of_state_dir_is_allowed(self):
        state = os.path.join(self.base, ".metube")
        ok = os.path.join(self.base, ".metube-videos", "pending.json")
        self.assertEqual(self._prepared_path(ok, state_dir=state), ok)

    def test_state_dir_equal_to_download_dir_protects_only_state_files(self):
        # Run from source, DOWNLOAD_DIR and STATE_DIR are both '.', so ordinary
        # downloads share the directory with the state files.
        for name in ("queue.json", "completed.json", "pending.json", "subscriptions.json", "pending", "pending.db"):
            with self.subTest(name=name), self.assertRaises(ytdl.yt_dlp.utils.DownloadError):
                self._prepared_path(os.path.join(self.base, name), state_dir=self.base)
        for name in ("video.mp4", "pending.mp4", "pending.info.json"):
            ok = os.path.join(self.base, name)
            self.assertEqual(self._prepared_path(ok, state_dir=self.base), ok)
        nested = os.path.join(self.base, "Show", "pending.json")
        self.assertEqual(self._prepared_path(nested, state_dir=self.base), nested)

    def test_state_dir_containing_download_dir_does_not_block_downloads(self):
        # STATE_DIR=/data, DOWNLOAD_DIR=/data/downloads: downloads sit below
        # the state files and can never reach them.
        downloads = os.path.join(self.base, "downloads")
        ok = os.path.join(downloads, "pending.json")
        self.assertEqual(self._prepared_path(ok, roots=[downloads], state_dir=self.base), ok)

    def test_empty_and_stdout_targets_pass_through(self):
        self.assertEqual(self._prepared_path(""), "")
        self.assertEqual(self._prepared_path("-"), "-")

    def test_overlong_name_is_trimmed_to_fit_the_filesystem(self):
        # A title long enough to blow the filename limit is what made these
        # downloads fail outright with [Errno 36] File name too long.
        long_path = os.path.join(self.base, "a" * 400 + ".mp4")

        result = self._prepared_path(long_path)

        name = os.path.basename(result)
        self.assertTrue(name.endswith(".mp4"))
        self.assertLessEqual(len(name.encode("utf-8")), 255 - 32)
        self.assertEqual(os.path.dirname(result), self.base)
        # The file must still be writable once yt-dlp adds its own suffixes.
        self.assertLessEqual(len(f"{name}.f1229065279304024v.part".encode("utf-8")), 255)

    def test_name_within_the_limit_is_left_alone(self):
        ok = os.path.join(self.base, "Ordinary Title.mp4")
        self.assertEqual(self._prepared_path(ok), ok)

    def test_limit_counts_bytes_not_characters(self):
        # 200 CJK characters are 600 bytes: a character count would pass this.
        long_path = os.path.join(self.base, "音" * 200 + ".mp4")

        name = os.path.basename(self._prepared_path(long_path))

        self.assertLessEqual(len(name.encode("utf-8")), 255 - 32)
        # A trim landing mid-character must not leave a broken byte sequence.
        self.assertEqual(name, name.encode("utf-8").decode("utf-8"))
        self.assertTrue(name.endswith(".mp4"))

    def test_a_long_tail_is_not_mistaken_for_an_extension(self):
        # os.path.splitext on a title containing a dot late in the string would
        # otherwise "preserve" a 100-character extension and trim nothing.
        long_path = os.path.join(self.base, "b" * 300 + "." + "c" * 100)

        name = os.path.basename(self._prepared_path(long_path))

        self.assertLessEqual(len(name.encode("utf-8")), 255 - 32)

    def test_trimming_still_cannot_escape_the_download_directory(self):
        escaping = os.path.join(self.base, "..", "..", "d" * 400 + ".mp4")
        with self.assertRaises(ytdl.yt_dlp.utils.DownloadError):
            self._prepared_path(escaping)


class SanitizeEntryTests(unittest.TestCase):
    def test_nested(self):
        def g():
            yield 1

        obj = {"a": g(), "b": [g()]}
        out = _sanitize_entry(obj)
        self.assertEqual(out, {"a": [1], "b": [[1]]})
        json.dumps(to_json_compatible(out))

    def test_plain(self):
        self.assertEqual(_sanitize_entry(5), 5)

    def test_set_converted_to_list(self):
        obj = {"s": {1, 2}}
        out = _sanitize_entry(obj)
        self.assertEqual(sorted(out["s"]), [1, 2])
        json.dumps(to_json_compatible(out))

    def test_map_iterator(self):
        out = _sanitize_entry({"m": map(int, ["1", "2"])})
        self.assertEqual(out, {"m": [1, 2]})

    def test_lock_replaced_with_none(self):
        lock = threading.Lock()
        out = _sanitize_entry({"k": lock})
        self.assertIsNone(out["k"])
        json.dumps(to_json_compatible(out))

    def test_value_the_json_store_cannot_hold_becomes_none(self):
        # Picklable, but not something the JSON state store can encode: it
        # used to be kept, and then failed the state write -- and the add.
        out = _sanitize_entry({"price": Decimal("1.5"), "ok": "yes", "when": datetime(2026, 1, 1)})
        self.assertEqual(out, {"price": None, "ok": "yes", "when": datetime(2026, 1, 1)})
        json.dumps(to_json_compatible(out))

    def test_ordered_dict(self):
        from collections import OrderedDict

        od = OrderedDict([("z", 1), ("a", 2)])
        out = _sanitize_entry(od)
        self.assertEqual(out, {"z": 1, "a": 2})


class _FakeExtractAudio(PostProcessor):
    """Leaves what audio extraction does: a new file, and a source and an
    embedded thumbnail for yt-dlp to delete."""

    def run(self, info):
        source = info["filepath"]
        audio = os.path.splitext(source)[0] + ".mp3"
        thumbnail = os.path.splitext(source)[0] + ".jpg"
        for path in (audio, thumbnail):
            Path(path).write_text("extracted", encoding="utf-8")
        info["filepath"], info["ext"] = audio, "mp3"
        return [source, thumbnail], info


class ReusedSourceFileTests(unittest.TestCase):
    """yt-dlp uses a finished file with the right name as its own source, and
    deletes it after converting it: an audio download deleted the video that an
    earlier download had saved. Runs yt-dlp's real process_info, with only the
    transfer and ffmpeg replaced."""

    def _extract_audio(self, home, temp):
        ydl = ytdl._ConfinedYoutubeDL(
            {
                "quiet": True,
                "format": "best",
                "outtmpl": {"default": "%(title)s.%(ext)s"},
                "paths": {"home": str(home), "temp": str(temp)},
            },
            allowed_roots=(str(home), str(temp)),
        )
        ydl.add_post_processor(_FakeExtractAudio(), when="post_process")

        def transfer(filename, info, *args, **kwargs):
            if os.path.exists(filename):
                return True, False
            Path(filename).write_text("downloaded", encoding="utf-8")
            return True, True

        with ydl, patch.object(ydl, "dl", side_effect=transfer):
            ydl.process_ie_result({
                "id": "v1", "title": "clip", "ext": "mp4", "extractor": "test",
                "extractor_key": "Test", "url": "https://example.com/clip.mp4",
            }, download=True)

    def _files(self, directory):
        return sorted(p.name for p in Path(directory).iterdir())

    def test_video_saved_by_an_earlier_download_survives(self):
        for separate_temp in (False, True):
            with self.subTest(separate_temp=separate_temp), \
                    tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as other:
                video = Path(home) / "clip.mp4"
                video.write_text("the user's video", encoding="utf-8")
                self._extract_audio(home, other if separate_temp else home)
                self.assertEqual(self._files(home), ["clip.mp3", "clip.mp4"])
                self.assertEqual(video.read_text(encoding="utf-8"), "the user's video")

    def test_source_this_download_fetched_is_deleted(self):
        with tempfile.TemporaryDirectory() as home:
            self._extract_audio(home, home)
            self.assertEqual(self._files(home), ["clip.mp3"])

    def test_leftover_in_a_separate_temp_dir_is_deleted(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "clip.mp4").write_text("interrupted run", encoding="utf-8")
            self._extract_audio(home, temp)
            self.assertEqual(self._files(home), ["clip.mp3"])
            self.assertEqual(self._files(temp), [])


def _make_test_download() -> Download:
    info = DownloadInfo(
        id="id1",
        title="t",
        url="http://example.com/v",
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry=None,
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
    )
    return Download("/tmp", "/tmp", "%(title)s.%(ext)s", "%(title)s.%(ext)s", "best", "any", {}, info)


class DownloadLoggerTests(unittest.TestCase):
    def test_routes_messages_and_retains_only_non_empty_warnings(self):
        logger = ytdl._DownloadYtdlLogger()

        with self.assertLogs('ytdl', level='DEBUG') as logs:
            logger.debug('debug detail')
            logger.warning(' useful warning ')
            logger.warning('   ')
            logger.error('error detail')

        self.assertEqual(logger.warnings, ['useful warning'])
        self.assertIn('DEBUG:ytdl:debug detail', logs.output)
        self.assertIn('WARNING:ytdl: useful warning ', logs.output)
        self.assertIn('ERROR:ytdl:error detail', logs.output)

    def test_retains_only_the_last_distinct_warnings(self):
        logger = ytdl._DownloadYtdlLogger()
        cap = ytdl._MAX_RETAINED_WARNINGS

        with self.assertLogs('ytdl', level='WARNING') as logs:
            for index in range(cap + 3):
                logger.warning(f'fragment {index} not found')

        self.assertEqual(
            logger.warnings,
            [f'fragment {index} not found' for index in range(3, cap + 3)],
        )
        # Every warning still reaches the log; only the retained list is bounded.
        self.assertEqual(len(logs.output), cap + 3)

    def test_repeated_warning_is_retained_once(self):
        logger = ytdl._DownloadYtdlLogger()

        with self.assertLogs('ytdl', level='WARNING'):
            logger.warning('Requested format is not available')
            logger.warning('Only images are available for download')
            logger.warning('Requested format is not available')

        self.assertEqual(
            logger.warnings,
            ['Requested format is not available', 'Only images are available for download'],
        )

    def test_failure_message_puts_the_error_last(self):
        logger = ytdl._DownloadYtdlLogger()

        with self.assertLogs('ytdl', level='WARNING'):
            logger.warning('Only images are available for download')

        self.assertEqual(
            logger.failure_message('ERROR: [youtube] u2HSc2Ym1Vk: No video formats found!'),
            'Only images are available for download\n'
            'ERROR: [youtube] u2HSc2Ym1Vk: No video formats found!',
        )

    def test_failure_message_skips_a_last_warning_that_repeats_the_error(self):
        logger = ytdl._DownloadYtdlLogger()

        with self.assertLogs('ytdl', level='WARNING'):
            logger.warning('Video unavailable')
            # yt-dlp labels errors but hands warnings to the logger unlabelled,
            # so the same text can arrive through both routes.
            logger.warning('Requested format is not available')

        self.assertEqual(
            logger.failure_message('ERROR: Requested format is not available'),
            'Video unavailable\nERROR: Requested format is not available',
        )

    def test_failure_message_without_warnings_is_the_error_alone(self):
        logger = ytdl._DownloadYtdlLogger()

        self.assertEqual(logger.failure_message('ERROR: boom'), 'ERROR: boom')


class DownloadResultTests(unittest.TestCase):
    def _run_download(self, result=0, warnings=(), error=None):
        download = _make_test_download()
        statuses = []
        download.status_queue = types.SimpleNamespace(put=statuses.append)
        captured_params = {}

        class FakeYoutubeDL:
            def download(self, urls):
                self.urls = urls
                for warning in warnings:
                    captured_params['logger'].warning(warning)
                if error is not None:
                    raise error
                return result

        def make_youtube_dl(params):
            captured_params.update(params)
            return FakeYoutubeDL()

        with patch.object(download, '_make_youtube_dl', side_effect=make_youtube_dl), \
             patch('ytdl.install_socket_guard'), \
             patch('ytdl.os.setpgrp'):
            download._download()

        return statuses, captured_params

    def test_nonzero_result_includes_warning_context_and_forwards_logs(self):
        warnings = [
            'The uploader has blocked this video in your country',
            'No video formats found',
        ]

        with self.assertLogs('ytdl', level='WARNING') as logs:
            statuses, params = self._run_download(result=1, warnings=warnings)

        self.assertEqual(
            statuses[-1],
            {'status': 'error', 'msg': '\n'.join(warnings)},
        )
        self.assertIs(params['logger'].__class__, ytdl._DownloadYtdlLogger)
        for warning in warnings:
            self.assertTrue(any(warning in entry for entry in logs.output))

    def test_nonzero_result_without_warning_uses_fallback_message(self):
        statuses, _ = self._run_download(result=2)

        self.assertEqual(
            statuses[-1],
            {'status': 'error', 'msg': 'yt-dlp failed with exit code 2'},
        )

    def test_warning_does_not_change_success_status(self):
        statuses, _ = self._run_download(result=0, warnings=['A recoverable warning'])

        self.assertEqual(statuses[-1], {'status': 'finished'})

    def test_youtube_dl_error_carries_the_warnings_that_explain_it(self):
        # The sequence from issue #1047: yt-dlp raises DownloadError, so the
        # warnings naming the real cause only reach the user if the exception
        # branch carries them too.
        statuses, _ = self._run_download(
            warnings=[
                '[youtube] Video unavailable. This video contains content from bryhuangpub,'
                ' who has blocked it from display on this website or application',
                'Only images are available for download. use --list-formats to see them',
                'Requested format is not available',
            ],
            error=ytdl.yt_dlp.utils.YoutubeDLError(
                'ERROR: [youtube] u2HSc2Ym1Vk: No video formats found!'
            ),
        )

        self.assertEqual(
            statuses[-1],
            {
                'status': 'error',
                'msg': '[youtube] Video unavailable. This video contains content from bryhuangpub,'
                ' who has blocked it from display on this website or application\n'
                'Only images are available for download. use --list-formats to see them\n'
                'Requested format is not available\n'
                'ERROR: [youtube] u2HSc2Ym1Vk: No video formats found!',
            },
        )

    def test_extractor_crash_reports_an_error_status(self):
        # #1108: an exception yt-dlp lets out unwrapped used to end the child
        # process with no status, leaving a failed row with no message.
        with self.assertLogs('ytdl', level='ERROR'):
            statuses, _ = self._run_download(
                error=AttributeError("'NoneType' object has no attribute 'strip'"),
            )

        self.assertEqual(statuses[-1]['status'], 'error')
        self.assertIn("AttributeError: 'NoneType' object has no attribute 'strip'", statuses[-1]['msg'])

    def test_youtube_dl_error_drops_a_last_warning_that_repeats_it(self):
        statuses, _ = self._run_download(
            warnings=['Earlier warning', 'Requested format is not available'],
            error=ytdl.yt_dlp.utils.YoutubeDLError('ERROR: Requested format is not available'),
        )

        self.assertEqual(
            statuses[-1],
            {
                'status': 'error',
                'msg': 'Earlier warning\nERROR: Requested format is not available',
            },
        )

    def test_youtube_dl_error_message_is_bounded(self):
        cap = ytdl._MAX_RETAINED_WARNINGS
        statuses, _ = self._run_download(
            warnings=[f'fragment {index} not found' for index in range(cap + 4)],
            error=ytdl.yt_dlp.utils.YoutubeDLError('ERROR: giving up'),
        )

        msg = statuses[-1]['msg']
        self.assertEqual(
            msg.split('\n'),
            [f'fragment {index} not found' for index in range(4, cap + 4)] + ['ERROR: giving up'],
        )

    def test_nonzero_result_message_is_bounded(self):
        cap = ytdl._MAX_RETAINED_WARNINGS
        statuses, _ = self._run_download(
            result=1,
            warnings=[f'fragment {index} not found' for index in range(cap + 4)],
        )

        self.assertEqual(
            statuses[-1]['msg'].split('\n'),
            [f'fragment {index} not found' for index in range(4, cap + 4)],
        )


def _capture_ytdl_params(download: Download) -> dict:
    """Run ``_download`` far enough to capture the params it builds."""
    fake_ydl = MagicMock()
    fake_ydl.download.return_value = 0
    download.status_queue = types.SimpleNamespace(put=lambda _: None)

    # setpgrp is for the download's own process: here it would move pytest.
    with patch('ytdl.install_socket_guard'), patch('ytdl.os.setpgrp'), \
            patch.object(Download, '_make_youtube_dl', return_value=fake_ydl) as make:
        download._download()

    params, = make.call_args.args
    return params


class RetryTests(unittest.TestCase):
    def test_transfers_and_fragments_retry_like_the_cli(self):
        # YoutubeDL treats a missing 'retries' as 0; the CLI's 10 come from
        # its option parser, so MeTube has to set them itself.
        params = _capture_ytdl_params(_make_test_download())

        self.assertEqual(params['retries'], 10)
        self.assertEqual(params['fragment_retries'], 10)

    def test_only_transfer_retries_wait(self):
        params = _capture_ytdl_params(_make_test_download())

        sleep = params['retry_sleep_functions']
        # Fragment retries also cover 4xx: waiting there would hold each
        # missing fragment for minutes before yt-dlp skips it.
        self.assertEqual(set(sleep), {'http'})
        # yt-dlp calls it as sleep_func(n=attempt - 1); the default 10 retries
        # then wait 1, 2, 4 ... 32 seconds and a minute for the rest.
        waits = [sleep['http'](n=n) for n in range(10)]
        self.assertEqual(waits, [1, 2, 4, 8, 16, 32, 60, 60, 60, 60])

    def test_user_options_replace_the_default(self):
        download = _make_test_download()
        custom = {'http': lambda n: 5}
        download.ytdl_opts = {'retries': 50, 'fragment_retries': 0, 'retry_sleep_functions': custom}

        params = _capture_ytdl_params(download)

        self.assertEqual(params['retries'], 50)
        self.assertEqual(params['fragment_retries'], 0)
        self.assertIs(params['retry_sleep_functions'], custom)


class SponsorBlockPostprocessorTests(unittest.TestCase):
    def test_no_sponsorblock_postprocessors_when_disabled(self):
        download = _make_test_download()

        params = _capture_ytdl_params(download)

        keys = [pp['key'] for pp in params.get('postprocessors', [])]
        self.assertNotIn('SponsorBlock', keys)
        self.assertNotIn('ModifyChapters', keys)

    def test_sponsorblock_pair_matches_the_cli(self):
        download = _make_test_download()
        download.info.sponsorblock = True

        params = _capture_ytdl_params(download)

        self.assertEqual(
            params['postprocessors'],
            [
                {
                    'key': 'SponsorBlock',
                    'categories': ['sponsor'],
                    'when': 'after_filter',
                },
                {
                    'key': 'ModifyChapters',
                    'remove_sponsor_segments': ['sponsor'],
                    'force_keyframes': False,
                },
            ],
        )

    def test_segment_removal_runs_before_the_chapter_split(self):
        # yt-dlp runs same-stage postprocessors in list order, so ModifyChapters
        # has to rewrite the chapter list before FFmpegSplitChapters cuts the
        # file up -- the order the CLI builds for
        # --sponsorblock-remove sponsor --split-chapters.
        download = _make_test_download()
        download.info.sponsorblock = True
        download.info.split_by_chapters = True
        download.info.chapter_template = '%(section_number)s.%(ext)s'

        params = _capture_ytdl_params(download)

        keys = [pp['key'] for pp in params['postprocessors']]
        self.assertEqual(keys, ['SponsorBlock', 'ModifyChapters', 'FFmpegSplitChapters'])
        self.assertEqual(params['outtmpl']['chapter'], '%(section_number)s.%(ext)s')


class AudioTagsParamsTests(unittest.TestCase):
    """The per-download Tags choice reaches the yt-dlp params the subprocess builds."""

    @staticmethod
    def _audio_download(fmt, audio_tags):
        download = _make_test_download()
        download.info.download_type = "audio"
        download.info.audio_tags = audio_tags
        return Download(
            "/tmp", "/tmp", "%(title)s.%(ext)s", "%(title)s.%(ext)s", "best", fmt, {}, download.info
        )

    def test_auto_without_tags_adds_no_tagging(self):
        params = _capture_ytdl_params(self._audio_download("auto", "none"))
        self.assertEqual(params["format"], "bestaudio/best")
        self.assertEqual([pp["key"] for pp in params["postprocessors"]], ["FFmpegExtractAudio"])
        self.assertNotIn("writethumbnail", params)

    def test_no_cover_writes_tags_only(self):
        params = _capture_ytdl_params(self._audio_download("mp3", "no_cover"))
        self.assertEqual(
            [pp["key"] for pp in params["postprocessors"]], ["FFmpegExtractAudio", "FFmpegMetadata"]
        )


@unittest.skipUnless("fork" in multiprocessing.get_all_start_methods(), "needs the fork start method")
class CancelSignalTests(unittest.TestCase):
    def test_sigint_stops_a_download_forked_from_an_asyncio_app(self):
        """cancel() sends SIGINT so yt-dlp can wind down, escalating to SIGKILL
        after a grace period. On Linux the download process is forked from the
        aiohttp app, whose event loop replaces the SIGINT handler with asyncio's
        no-op; a forked child inherited it, so SIGINT was always swallowed and
        every cancel ended in SIGKILL."""
        download = _make_test_download()
        download.status_queue = types.SimpleNamespace(put=lambda _: None)

        class SlowYdl:
            def download(self, urls):
                time.sleep(20)
                return 0

        # What loop.add_signal_handler(SIGINT, ...) leaves in the parent.
        previous = signal.signal(signal.SIGINT, lambda *_: None)
        try:
            with patch('ytdl.install_socket_guard'), \
                    patch.object(Download, '_make_youtube_dl', return_value=SlowYdl()):
                proc = multiprocessing.get_context('fork').Process(target=download._download)
                # Earlier tests leave executor threads behind; MeTube also forks
                # from a threaded process, so the warning is expected here.
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore', DeprecationWarning)
                    proc.start()
        finally:
            signal.signal(signal.SIGINT, previous)

        try:
            deadline = time.monotonic() + 5
            while os.getpgid(proc.pid) != proc.pid and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.5)  # let it get past setup and into download()
            os.killpg(proc.pid, signal.SIGINT)
            proc.join(5)
            self.assertFalse(proc.is_alive(), 'SIGINT did not stop the download process')
            self.assertEqual(proc.exitcode, 0)
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join()


class ProgressThrottleTests(unittest.TestCase):
    def test_downloading_ticks_are_throttled(self):
        dl = _make_test_download()
        forwarded = []
        dl.status_queue = types.SimpleNamespace(put=forwarded.append)
        hook = dl._make_progress_hook()

        with patch("ytdl.time.monotonic", side_effect=[100.0, 100.1, 100.6, 100.7]):
            hook({"status": "downloading", "downloaded_bytes": 1})
            hook({"status": "downloading", "downloaded_bytes": 2})
            hook({"status": "downloading", "downloaded_bytes": 3})
            hook({"status": "downloading", "downloaded_bytes": 4})

        # Only the 1st and 3rd ticks are >= 0.5s apart from the last forwarded one.
        self.assertEqual(len(forwarded), 2)

    def test_finished_and_error_statuses_always_forwarded(self):
        dl = _make_test_download()
        forwarded = []
        dl.status_queue = types.SimpleNamespace(put=forwarded.append)
        hook = dl._make_progress_hook()

        with patch("ytdl.time.monotonic", side_effect=[200.0, 200.1]):
            hook({"status": "downloading"})
            hook({"status": "finished"})
            hook({"status": "downloading"})
            hook({"status": "error", "msg": "boom"})

        statuses = [item.get("status") for item in forwarded]
        self.assertIn("finished", statuses)
        self.assertIn("error", statuses)


class PostprocessorHookTests(unittest.TestCase):
    """The postprocessing phase must be visible without ever displacing the
    terminal 'finished' status that _post_download_cleanup keys off."""

    def _hook(self):
        dl = _make_test_download()
        forwarded = []
        dl.status_queue = types.SimpleNamespace(put=forwarded.append)
        return dl._make_postprocessor_hook(), forwarded

    def test_postprocessor_start_reports_the_phase(self):
        hook, forwarded = self._hook()
        hook({"postprocessor": "VideoConvertor", "status": "started", "info_dict": {}})
        self.assertEqual(forwarded, [{"status": "postprocessing"}])

    def test_postprocessor_finish_is_not_reported(self):
        # Only 'started' moves the UI; a PP finishing says nothing about what
        # comes next, and an extra broadcast per PP buys nothing.
        hook, forwarded = self._hook()
        hook({"postprocessor": "VideoConvertor", "status": "finished", "info_dict": {}})
        self.assertEqual(forwarded, [])

    def test_move_files_still_reports_finished_with_the_final_path(self):
        hook, forwarded = self._hook()
        hook({
            "postprocessor": "MoveFiles",
            "status": "finished",
            "info_dict": {"filepath": "/tmp/video.mp4"},
        })
        self.assertEqual(forwarded, [{"status": "finished", "filename": "/tmp/video.mp4"}])

    def test_nothing_is_reported_after_move_files_finished(self):
        # Regression guard: _post_download_cleanup turns any final status other
        # than 'finished' into an error, so an 'after_move' postprocessor
        # starting up must not overwrite it and fail the download.
        hook, forwarded = self._hook()
        hook({
            "postprocessor": "MoveFiles",
            "status": "finished",
            "info_dict": {"filepath": "/tmp/video.mp4"},
        })
        hook({"postprocessor": "SomeAfterMovePP", "status": "started", "info_dict": {}})
        self.assertEqual([item["status"] for item in forwarded], ["finished"])

    def test_realistic_sequence_ends_finished(self):
        hook, forwarded = self._hook()
        for pp in ("Merger", "VideoConvertor", "Metadata"):
            hook({"postprocessor": pp, "status": "started", "info_dict": {}})
            hook({"postprocessor": pp, "status": "finished", "info_dict": {}})
        hook({"postprocessor": "MoveFiles", "status": "started", "info_dict": {}})
        hook({
            "postprocessor": "MoveFiles",
            "status": "finished",
            "info_dict": {"filepath": "/tmp/video.mp4"},
        })

        statuses = [item["status"] for item in forwarded]
        self.assertEqual(statuses[-1], "finished")
        self.assertEqual(statuses.count("finished"), 1)
        self.assertTrue(all(st == "postprocessing" for st in statuses[:-1]))

    def test_captions_report_the_moved_subtitle_path(self):
        # requested_subtitles still carries the temp-location path after
        # MoveFiles; with a custom folder (or a separate TEMP_DIR) the file is
        # no longer there, and recording it gave a dead '../' link (#1114).
        dl = _make_test_download()
        dl.info.download_type = "captions"
        forwarded = []
        dl.status_queue = types.SimpleNamespace(put=forwarded.append)
        hook = dl._make_postprocessor_hook()
        hook({
            "postprocessor": "MoveFiles",
            "status": "finished",
            "info_dict": {
                "filepath": "/downloads/v.webm",
                "__finaldir": "/downloads/Video",
                "requested_subtitles": {"en": {"filepath": "/downloads/v.en.srt"}},
            },
        })
        self.assertEqual(forwarded, [
            {"status": "finished", "filename": "/downloads/Video/v.webm"},
            {"subtitle_file": "/downloads/Video/v.en.srt"},
        ])

    def test_captions_link_points_at_the_moved_srt(self):
        # The progress hook reports the subtitle at its pre-move temp path
        # first; the moved file reported after MoveFiles must replace it as
        # the row's link, not only fill an empty one (#1114).
        with tempfile.TemporaryDirectory() as tmp:
            final_dir = os.path.join(tmp, "downloads", "Video")
            os.makedirs(final_dir)
            final = os.path.join(final_dir, "v.en.srt")
            Path(final).write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
            dl = _make_test_download()
            dl.download_dir = final_dir
            dl.info.download_type = "captions"
            dl.info.format = "srt"
            dl.status_queue = types.SimpleNamespace(get=iter([
                {"status": "finished", "filename": os.path.join(tmp, "temp", "v.en.srt")},
                {"subtitle_file": final},
                None,
            ]).__next__)
            dl.notifier = AsyncMock()

            async def run():
                dl.loop = asyncio.get_running_loop()
                await dl.update_status()

            asyncio.run(run())
            size = os.path.getsize(final)

        self.assertEqual(dl.info.filename, "v.en.srt")
        self.assertEqual(dl.info.size, size)
        self.assertEqual(dl.info.subtitle_files, [{"filename": "v.en.srt", "size": size}])

    def test_split_chapters_still_captures_files_without_a_status(self):
        hook, forwarded = self._hook()
        hook({
            "postprocessor": "SplitChapters",
            "status": "finished",
            "info_dict": {"chapters": [{"filepath": "/tmp/ch1.mp4"}, {"filepath": "/tmp/ch2.mp4"}]},
        })
        self.assertEqual(
            forwarded,
            [{"chapter_file": "/tmp/ch1.mp4"}, {"chapter_file": "/tmp/ch2.mp4"}],
        )


class CancelProcessGroupTests(unittest.TestCase):
    # cancel() now sends SIGINT first (so yt-dlp/ffmpeg can finalize the
    # partial file) and schedules a SIGKILL escalation via the event loop
    # after ytdl._CANCEL_GRACE_SECONDS, instead of SIGKILLing immediately.

    def test_cancel_sends_sigint_to_group_and_schedules_sigkill_escalation(self):
        # Child successfully ran os.setpgrp(): its pgid equals its own pid.
        dl = _make_test_download()
        dl.proc = types.SimpleNamespace(pid=4321)
        dl.status_queue = types.SimpleNamespace(put=lambda _item: None)
        dl.loop = MagicMock()

        with patch.object(Download, "running", return_value=True), \
             patch("ytdl.os.getpgid", return_value=4321) as mock_getpgid, \
             patch("ytdl.os.killpg") as mock_killpg:
            dl.cancel()

        mock_getpgid.assert_called_once_with(4321)
        mock_killpg.assert_called_once_with(4321, signal.SIGINT)
        dl.loop.call_later.assert_called_once_with(ytdl._CANCEL_GRACE_SECONDS, dl._kill_if_alive)
        self.assertTrue(dl.canceled)

    def test_cancel_does_not_killpg_parent_group_signals_child_only(self):
        # Child has NOT become its own group leader yet (pgid != pid, e.g. it is
        # still in the server's process group). killpg must NOT be called — that
        # would signal the whole server — and we fall back to os.kill(pid, SIGINT).
        dl = _make_test_download()
        dl.proc = types.SimpleNamespace(pid=4321)
        dl.status_queue = types.SimpleNamespace(put=lambda _item: None)
        dl.loop = MagicMock()

        with patch.object(Download, "running", return_value=True), \
             patch("ytdl.os.getpgid", return_value=999), \
             patch("ytdl.os.killpg") as mock_killpg, \
             patch("ytdl.os.kill") as mock_kill:
            dl.cancel()

        mock_killpg.assert_not_called()
        mock_kill.assert_called_once_with(4321, signal.SIGINT)
        dl.loop.call_later.assert_called_once_with(ytdl._CANCEL_GRACE_SECONDS, dl._kill_if_alive)
        self.assertTrue(dl.canceled)

    def test_cancel_falls_back_to_pid_signal_when_getpgid_unavailable(self):
        dl = _make_test_download()
        dl.proc = types.SimpleNamespace(pid=4321)
        dl.status_queue = types.SimpleNamespace(put=lambda _item: None)
        dl.loop = MagicMock()

        with patch.object(Download, "running", return_value=True), \
             patch("ytdl.os.getpgid", side_effect=OSError("no such process")), \
             patch("ytdl.os.kill") as mock_kill:
            dl.cancel()

        mock_kill.assert_called_once_with(4321, signal.SIGINT)
        dl.loop.call_later.assert_called_once_with(ytdl._CANCEL_GRACE_SECONDS, dl._kill_if_alive)
        self.assertTrue(dl.canceled)

    def test_cancel_kills_immediately_when_signal_delivery_fails(self):
        # Neither killpg nor os.kill succeed (process already gone): cancel()
        # must fall through to an immediate SIGKILL attempt instead of
        # scheduling a pointless escalation.
        dl = _make_test_download()
        dl.proc = types.SimpleNamespace(pid=4321, kill=MagicMock())
        dl.status_queue = types.SimpleNamespace(put=lambda _item: None)
        dl.loop = MagicMock()

        with patch.object(Download, "running", return_value=True), \
             patch("ytdl.os.getpgid", side_effect=OSError("no such process")), \
             patch("ytdl.os.kill", side_effect=ProcessLookupError()):
            dl.cancel()

        dl.loop.call_later.assert_not_called()
        dl.proc.kill.assert_called_once()
        self.assertTrue(dl.canceled)

    def test_cancel_schedules_escalation_even_without_running_loop(self):
        # dl.loop is None (e.g. cancel() called before start()'s run_in_executor
        # set it up): _kill_if_alive() must run synchronously instead of being
        # scheduled, since there's no loop to schedule it on.
        dl = _make_test_download()
        dl.proc = types.SimpleNamespace(pid=4321)
        dl.status_queue = types.SimpleNamespace(put=lambda _item: None)
        self.assertIsNone(dl.loop)

        with patch.object(Download, "running", side_effect=[True, True]), \
             patch("ytdl.os.getpgid", return_value=4321), \
             patch("ytdl.os.killpg") as mock_killpg:
            dl.cancel()

        # First SIGINT, then _kill_if_alive() ran inline and sent SIGKILL.
        mock_killpg.assert_has_calls([
            unittest.mock.call(4321, signal.SIGINT),
            unittest.mock.call(4321, signal.SIGKILL),
        ])
        self.assertTrue(dl.canceled)


class KillIfAliveTests(unittest.TestCase):
    def test_kill_if_alive_sigkills_running_process(self):
        dl = _make_test_download()
        dl.proc = types.SimpleNamespace(pid=4321)

        with patch.object(Download, "running", return_value=True), \
             patch("ytdl.os.getpgid", return_value=4321), \
             patch("ytdl.os.killpg") as mock_killpg:
            dl._kill_if_alive()

        mock_killpg.assert_called_once_with(4321, signal.SIGKILL)

    def test_kill_if_alive_noop_when_process_already_exited(self):
        dl = _make_test_download()
        dl.proc = types.SimpleNamespace(pid=4321)

        with patch.object(Download, "running", return_value=False), \
             patch("ytdl.os.killpg") as mock_killpg, \
             patch("ytdl.os.kill") as mock_kill:
            dl._kill_if_alive()

        mock_killpg.assert_not_called()
        mock_kill.assert_not_called()


class ConvertSrtToTxtTests(unittest.TestCase):
    def test_basic_conversion(self):
        srt = """1
00:00:01,000 --> 00:00:02,000
Hello <b>world</b>

2
00:00:03,000 --> 00:00:04,000
Second line
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub.srt"
            path.write_text(srt, encoding="utf-8")
            txt_path = _convert_srt_to_txt_file(str(path))
            self.assertIsNotNone(txt_path)
            self.assertTrue(txt_path.endswith(".txt"))
            content = Path(txt_path).read_text(encoding="utf-8")
            self.assertIn("Hello world", content)
            self.assertIn("Second line", content)

    def test_vtt_input_strips_header_and_metadata(self):
        # yt-dlp can fall back to VTT even when srt/txt was requested (the
        # extractor may not offer a native srt track); the converter must not
        # leak VTT-only header/metadata lines into the plain-text output.
        vtt = """WEBVTT
Kind: captions
Language: en

NOTE
This is a note block

1
00:00:01.000 --> 00:00:02.000
Hello <b>world</b>

2
00:00:03.000 --> 00:00:04.000
Second line
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub.vtt"
            path.write_text(vtt, encoding="utf-8")
            txt_path = _convert_srt_to_txt_file(str(path))
            self.assertIsNotNone(txt_path)
            content = Path(txt_path).read_text(encoding="utf-8")
            self.assertIn("Hello world", content)
            self.assertIn("Second line", content)
            self.assertNotIn("WEBVTT", content)
            self.assertNotIn("Kind:", content)
            self.assertNotIn("Language:", content)
            self.assertNotIn("This is a note block", content)

    def test_vtt_text_cue_identifiers_are_stripped(self):
        vtt = """WEBVTT

intro
00:00:01.000 --> 00:00:02.000
Hello world

cue-2
00:00:03.000 --> 00:00:04.000
Second line
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub.vtt"
            path.write_text(vtt, encoding="utf-8")
            content = Path(_convert_srt_to_txt_file(str(path))).read_text(encoding="utf-8")
            self.assertEqual(content, "Hello world\nSecond line\n")

    def test_cue_number_separated_from_its_timing_is_stripped(self):
        srt = """1

00:00:01,000 --> 00:00:02,000
Hello world

2

00:00:03,000 --> 00:00:04,000
Second line
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub.srt"
            path.write_text(srt, encoding="utf-8")
            content = Path(_convert_srt_to_txt_file(str(path))).read_text(encoding="utf-8")
            self.assertEqual(content, "Hello world\nSecond line\n")

    def test_vtt_standalone_header_block_is_stripped(self):
        # Some VTT files put a blank line after WEBVTT, so Kind:/Language: form
        # their own block. That header block (before the first timed cue) must
        # still be stripped.
        vtt = """WEBVTT

Kind: captions
Language: en

1
00:00:01.000 --> 00:00:02.000
Hello world
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub.vtt"
            path.write_text(vtt, encoding="utf-8")
            content = Path(_convert_srt_to_txt_file(str(path))).read_text(encoding="utf-8")
            self.assertIn("Hello world", content)
            self.assertNotIn("Kind:", content)
            self.assertNotIn("Language:", content)

    def test_cue_text_starting_with_metadata_keyword_is_kept(self):
        # A real caption line beginning with "Kind:"/"Language:" must NOT be
        # dropped as if it were VTT header metadata.
        srt = """1
00:00:01,000 --> 00:00:02,000
Kind: regards, everyone

2
00:00:03,000 --> 00:00:04,000
Language: they spoke French
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub.srt"
            path.write_text(srt, encoding="utf-8")
            content = Path(_convert_srt_to_txt_file(str(path))).read_text(encoding="utf-8")
            self.assertIn("Kind: regards, everyone", content)
            self.assertIn("Language: they spoke French", content)


class DownloadInfoSetstateTests(unittest.TestCase):
    def _base_state(self, **kwargs):
        base = {
            "id": "id1",
            "title": "t",
            "url": "http://example.com/v",
            "folder": "",
            "custom_name_prefix": "",
            "error": None,
            "entry": None,
            "playlist_item_limit": 0,
            "split_by_chapters": False,
            "chapter_template": "",
            "msg": None,
            "percent": None,
            "speed": None,
            "eta": None,
            "status": "pending",
            "size": None,
            "timestamp": 0,
        }
        base.update(kwargs)
        return base

    def test_migrates_old_audio_format(self):
        state = self._base_state(format="m4a", quality="best")
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.download_type, "audio")
        self.assertEqual(di.codec, "auto")

    def test_migrates_thumbnail(self):
        state = self._base_state(format="thumbnail", quality="best")
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.download_type, "thumbnail")
        self.assertEqual(di.format, "jpg")

    def test_an_old_record_is_read_as_the_same_request_would_be(self):
        # The two used to be translated by separate copies of the rules, and
        # differed: a stored thumbnail or captions download kept the video
        # quality it was saved with, which no such download can have today.
        import main

        for old in (
            {"format": "thumbnail", "quality": "1080", "video_codec": "h264"},
            {"format": "captions", "quality": "720", "subtitle_format": "vtt"},
            {"format": "any", "quality": "best_ios", "video_codec": "h265"},
            {"format": "mp4", "quality": "audio", "video_codec": "auto"},
            {"format": "mp3", "quality": "192"},
        ):
            with self.subTest(old=old):
                di = DownloadInfo.__new__(DownloadInfo)
                di.__setstate__(self._base_state(**old))
                request = main._migrate_legacy_request(dict(old))
                for field in ("download_type", "codec", "format", "quality"):
                    self.assertEqual(getattr(di, field), request[field], field)
                self.assertFalse(hasattr(di, "video_codec"))
                self.assertFalse(hasattr(di, "subtitle_format"))

    def test_migrates_captions(self):
        state = self._base_state(format="captions", subtitle_format="vtt", quality="best")
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.download_type, "captions")
        self.assertEqual(di.format, "vtt")

    def test_migrates_best_ios(self):
        state = self._base_state(
            format="any", quality="best_ios", video_codec="auto"
        )
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.format, "ios")
        self.assertEqual(di.quality, "best")

    def test_migrates_quality_audio(self):
        state = self._base_state(format="mp4", quality="audio", video_codec="h264")
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.download_type, "audio")
        self.assertEqual(di.format, "m4a")

    def test_new_state_has_subtitle_files(self):
        state = self._base_state(
            download_type="video",
            codec="auto",
            format="any",
            quality="best",
        )
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.subtitle_files, [])

    def test_missing_optional_fields_are_defaulted(self):
        state = self._base_state(
            download_type="video",
            codec="auto",
            format="any",
            quality="best",
        )
        state.pop("folder")
        state.pop("custom_name_prefix")
        state.pop("playlist_item_limit")
        state.pop("split_by_chapters")
        state.pop("chapter_template")
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.folder, "")
        self.assertEqual(di.custom_name_prefix, "")
        self.assertEqual(di.playlist_item_limit, 0)
        self.assertFalse(di.split_by_chapters)
        self.assertEqual(di.chapter_template, "")

    def test_records_from_before_audio_tags_keep_the_cover_and_tags(self):
        state = self._base_state(download_type="audio", codec="auto", format="mp3", quality="best")
        state.pop("audio_tags", None)
        di = DownloadInfo.__new__(DownloadInfo)
        di.__setstate__(state)
        self.assertEqual(di.audio_tags, "with_cover")


class CompactPersistedEntryTests(unittest.TestCase):
    def test_keeps_only_playlist_and_channel_keys(self):
        entry = {
            "playlist_index": "01",
            "playlist_title": "Playlist",
            "playlist_count": 10,
            "playlist_autonumber": 1,
            "channel_index": "02",
            "channel_title": "Channel",
            "n_entries": 10,
            "__last_playlist_index": 10,
            "formats": [{"id": "huge"}],
            "description": "big blob",
        }

        compact = _compact_persisted_entry(entry)

        self.assertEqual(
            compact,
            {
                "playlist_index": "01",
                "playlist_title": "Playlist",
                "playlist_count": 10,
                "playlist_autonumber": 1,
                "channel_index": "02",
                "channel_title": "Channel",
                "n_entries": 10,
                "__last_playlist_index": 10,
            },
        )

    def test_returns_none_when_no_restart_relevant_keys_exist(self):
        self.assertIsNone(_compact_persisted_entry({"id": "x", "title": "y"}))


class ShortTitleForFailedUrlTests(unittest.TestCase):
    def test_uses_hostname_for_a_normal_url(self):
        self.assertEqual(
            _short_title_for_failed_url("https://example.com/watch?v=1"),
            "example.com",
        )

    def test_falls_back_to_raw_value_when_there_is_no_hostname(self):
        # file:// URIs and bare search terms/video IDs have no netloc to extract.
        self.assertEqual(_short_title_for_failed_url("file:///etc/passwd"), "file:///etc/passwd")
        self.assertEqual(_short_title_for_failed_url("ytsearch:some query"), "ytsearch:some query")

    def test_falls_back_to_raw_value_on_unparseable_input(self):
        # A malformed IPv6-looking host raises ValueError in urlsplit().hostname.
        malformed = "https://[::1/watch"
        self.assertEqual(_short_title_for_failed_url(malformed), malformed)


class PotProviderUrlsTests(unittest.TestCase):
    """#1064: the connect-time guard must let the download reach the PO token
    provider, so it has to know every endpoint yt-dlp might dial for one."""

    def test_bundled_provider_by_default(self):
        self.assertEqual(_pot_provider_urls({}), ("http://127.0.0.1:4416",))

    def test_configured_base_url_is_added(self):
        urls = _pot_provider_urls({
            "extractor_args": {"youtubepot-bgutilhttp": {"base_url": ["http://pot:4416"]}},
        })
        # The bundled server runs regardless, so both stay reachable.
        self.assertEqual(urls, ("http://127.0.0.1:4416", "http://pot:4416"))

    def test_deprecated_base_url_arg_is_honoured(self):
        urls = _pot_provider_urls({
            "extractor_args": {"youtube": {"getpot_bgutil_baseurl": ["http://pot:4416"]}},
        })
        self.assertEqual(urls, ("http://127.0.0.1:4416", "http://pot:4416"))

    def test_unrelated_extractor_args_are_ignored(self):
        urls = _pot_provider_urls({
            "extractor_args": {"youtube": {"player_client": ["web"]}},
        })
        self.assertEqual(urls, ("http://127.0.0.1:4416",))

    def test_malformed_extractor_args_do_not_raise(self):
        # YTDL_OPTIONS is operator-supplied JSON and reaches here unvalidated.
        for opts in (
            {"extractor_args": None},
            {"extractor_args": "youtube:player_client=web"},
            {"extractor_args": {"youtubepot-bgutilhttp": "http://pot:4416"}},
            {"extractor_args": {"youtubepot-bgutilhttp": {"base_url": []}}},
        ):
            with self.subTest(opts=opts):
                self.assertEqual(_pot_provider_urls(opts), ("http://127.0.0.1:4416",))


if __name__ == "__main__":

    unittest.main()


class UpdateStatusFileStatTests(unittest.IsolatedAsyncioTestCase):
    """The progress path must not touch the filesystem on the event loop.

    yt-dlp reports 'filename' on every progress tick, but until the download
    finishes that path does not exist yet -- the bytes are in 'tmpfilename'.
    Stating it per tick meant blocking syscalls on the event loop twice a
    second per download, always answering None. See issue #980.
    """

    async def _run_update_status(self, statuses):
        import queue as _queue

        download = _make_test_download()
        download.download_dir = "/tmp"
        source = _queue.Queue()
        for status in statuses:
            source.put(status)
        source.put(None)
        download.status_queue = source
        download.loop = asyncio.get_running_loop()
        download._executor = ThreadPoolExecutor(max_workers=1)
        notifier = MagicMock()
        # updated() is handed the same DownloadInfo every time, so the status has
        # to be copied out when the call happens -- reading it off the recorded
        # call args afterwards only ever shows the final value.
        notifier.broadcast_statuses = []
        notifier.updated = AsyncMock(
            side_effect=lambda info: notifier.broadcast_statuses.append(info.status)
        )
        download.notifier = notifier

        stat_calls = []

        def record_exists(path):
            stat_calls.append(path)
            return False

        try:
            with patch("ytdl.os.path.exists", side_effect=record_exists):
                await download.update_status()
        finally:
            download._executor.shutdown(wait=True)
        return download, stat_calls

    async def test_downloading_ticks_do_not_stat_the_output_file(self):
        ticks = [
            {"status": "downloading", "filename": "/tmp/v.mp4",
             "tmpfilename": "/tmp/v.mp4.part", "downloaded_bytes": i}
            for i in range(1, 6)
        ]
        download, stat_calls = await self._run_update_status(ticks)

        self.assertEqual(stat_calls, [])
        self.assertEqual(download.info.filename, "v.mp4")

    async def test_finished_status_still_stats_the_output_file(self):
        download, stat_calls = await self._run_update_status([
            {"status": "downloading", "filename": "/tmp/v.mp4", "downloaded_bytes": 1},
            {"status": "finished", "filename": "/tmp/v.mp4"},
        ])

        self.assertEqual(stat_calls, ["/tmp/v.mp4"])
        self.assertIsNone(download.info.size)

    async def test_repeated_postprocessing_status_is_broadcast_once(self):
        # yt-dlp's metaclass wraps run() once per class in a postprocessor's MRO,
        # so one whose subclass overrides run (FFmpegCopyStream, among others)
        # reports 'started' twice. Observed live on a 13s libx264 re-encode.
        download, _ = await self._run_update_status([
            {"status": "downloading", "downloaded_bytes": 1},
            {"status": "postprocessing"},
            {"status": "postprocessing"},
            {"status": "postprocessing"},
            {"status": "finished", "filename": "/tmp/v.mp4"},
        ])

        self.assertEqual(
            download.notifier.broadcast_statuses,
            ["downloading", "postprocessing", "finished"],
        )

    async def test_postprocessing_is_announced_again_after_the_download_resumes(self):
        # An audio download runs pre_process postprocessors before the bytes
        # arrive, so 'postprocessing' legitimately appears on both sides of the
        # download. Deduping against the live status keeps the second one.
        download, _ = await self._run_update_status([
            {"status": "postprocessing"},
            {"status": "downloading", "downloaded_bytes": 1},
            {"status": "postprocessing"},
            {"status": "finished", "filename": "/tmp/v.mp4"},
        ])

        self.assertEqual(
            download.notifier.broadcast_statuses,
            ["postprocessing", "downloading", "postprocessing", "finished"],
        )


class UserDictOptionMergeTests(unittest.TestCase):
    """User outtmpl/paths used to replace MeTube's dicts wholesale."""

    def test_outtmpl_keys_merge_into_metube_templates(self):
        download = _make_test_download()
        download.ytdl_opts['outtmpl'] = {'thumbnail': 'thumbs/%(title)s.%(ext)s'}

        params = _capture_ytdl_params(download)

        self.assertEqual(params['outtmpl'], {
            'default': '%(title)s.%(ext)s',
            'chapter': '%(title)s.%(ext)s',
            'thumbnail': 'thumbs/%(title)s.%(ext)s',
        })

    def test_user_default_template_still_wins(self):
        download = _make_test_download()
        download.ytdl_opts['outtmpl'] = {'default': '%(id)s.%(ext)s'}
        self.assertEqual(_capture_ytdl_params(download)['outtmpl']['default'], '%(id)s.%(ext)s')

    def test_string_outtmpl_means_default(self):
        download = _make_test_download()
        download.ytdl_opts['outtmpl'] = '%(id)s.%(ext)s'
        params = _capture_ytdl_params(download)
        self.assertEqual(params['outtmpl']['default'], '%(id)s.%(ext)s')
        self.assertIn('chapter', params['outtmpl'])

    def test_paths_merge(self):
        download = _make_test_download()
        download.ytdl_opts['paths'] = {'thumbnail': 'thumbs'}
        params = _capture_ytdl_params(download)
        self.assertEqual(params['paths'], {'home': '/tmp', 'temp': '/tmp', 'thumbnail': 'thumbs'})

    def test_chapter_split_does_not_mutate_the_user_dict(self):
        download = _make_test_download()
        user_outtmpl = {'thumbnail': 't'}
        download.ytdl_opts['outtmpl'] = user_outtmpl
        download.info.split_by_chapters = True
        download.info.chapter_template = '%(section_number)s.%(ext)s'
        params = _capture_ytdl_params(download)
        self.assertEqual(params['outtmpl']['chapter'], '%(section_number)s.%(ext)s')
        self.assertEqual(user_outtmpl, {'thumbnail': 't'})

    def test_status_hooks_cannot_be_replaced(self):
        download = _make_test_download()
        download.ytdl_opts['progress_hooks'] = []
        download.ytdl_opts['postprocessor_hooks'] = []
        params = _capture_ytdl_params(download)
        self.assertEqual(len(params['progress_hooks']), 1)
        self.assertEqual(len(params['postprocessor_hooks']), 1)


def _make_duration_info(entry=None, **kwargs) -> DownloadInfo:
    fields = dict(
        id="id1",
        title="t",
        url="http://example.com/v",
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry=entry,
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
    )
    fields.update(kwargs)
    return DownloadInfo(**fields)


class DownloadDurationTests(unittest.TestCase):
    """How long the downloaded file runs, shown in the Completed list (#1142)."""

    def test_duration_comes_from_the_extracted_entry(self):
        info = _make_duration_info(entry={"id": "v", "duration": 212})
        self.assertEqual(info.duration, 212.0)
        self.assertEqual(info.to_public_dict()["duration"], 212.0)

    def test_audio_downloads_have_a_duration(self):
        info = _make_duration_info(entry={"duration": 61.5}, download_type="audio", format="mp3")
        self.assertEqual(info.duration, 61.5)

    def test_missing_or_unusable_duration_is_none(self):
        for entry in (None, {}, {"duration": None}, {"duration": "1:02"},
                      {"duration": True}, {"duration": -3}, {"duration": float("nan")},
                      {"duration": float("inf")}):
            with self.subTest(entry=entry):
                self.assertIsNone(_make_duration_info(entry=entry).duration)

    def test_thumbnail_and_captions_have_no_duration(self):
        for download_type, fmt in (("thumbnail", "jpg"), ("captions", "srt")):
            with self.subTest(download_type=download_type):
                info = _make_duration_info(
                    entry={"duration": 300}, download_type=download_type, format=fmt)
                self.assertIsNone(info.duration)

    def test_clip_duration_is_the_section_length(self):
        info = _make_duration_info(entry={"duration": 600}, clip_start=30.0, clip_end=90.0)
        self.assertEqual(info.duration, 60.0)

    def test_open_ended_clip_runs_to_the_end_of_the_media(self):
        info = _make_duration_info(entry={"duration": 600}, clip_start=550.0)
        self.assertEqual(info.duration, 50.0)

    def test_clip_end_past_the_media_is_capped(self):
        info = _make_duration_info(entry={"duration": 100}, clip_start=0.0, clip_end=500.0)
        self.assertEqual(info.duration, 100.0)

    def test_clip_without_known_media_duration(self):
        self.assertEqual(
            _make_duration_info(entry={}, clip_start=10.0, clip_end=25.0).duration, 15.0)
        self.assertIsNone(_make_duration_info(entry={}, clip_start=10.0).duration)

    def test_unusable_later_report_keeps_the_known_duration(self):
        info = _make_duration_info(entry={"duration": 42})
        info.set_duration(None)
        self.assertEqual(info.duration, 42.0)

    def test_duration_is_persisted_and_restored(self):
        info = _make_duration_info(entry={"duration": 42})
        restored = ytdl._download_info_from_record(
            ytdl._download_info_to_record(info, include_entry=True))
        self.assertEqual(restored.duration, 42.0)

    def test_records_from_before_the_field_load_without_a_duration(self):
        record = ytdl._download_info_to_record(_make_duration_info(), include_entry=False)
        record.pop("duration", None)
        self.assertIsNone(ytdl._download_info_from_record(record).duration)

    def test_move_files_reports_the_duration_from_the_info_dict(self):
        dl = _make_test_download()
        forwarded = []
        dl.status_queue = types.SimpleNamespace(put=forwarded.append)
        dl._make_postprocessor_hook()({
            "postprocessor": "MoveFiles",
            "status": "finished",
            "info_dict": {"filepath": "/tmp/video.mp4", "duration": 125},
        })
        self.assertEqual(
            forwarded, [{"status": "finished", "filename": "/tmp/video.mp4", "duration": 125}])

    def test_finished_status_fills_a_duration_flat_extraction_lacked(self):
        # Playlist and channel entries come from a flat extraction that often
        # has no duration; the info_dict yt-dlp downloaded from has it.
        dl = _make_test_download()
        self.assertIsNone(dl.info.duration)
        dl.status_queue = types.SimpleNamespace(get=iter([
            {"status": "finished", "filename": "/tmp/v.mp4", "duration": 125},
            None,
        ]).__next__)
        dl.notifier = AsyncMock()

        async def run():
            dl.loop = asyncio.get_running_loop()
            await dl.update_status()

        asyncio.run(run())
        self.assertEqual(dl.info.duration, 125.0)
