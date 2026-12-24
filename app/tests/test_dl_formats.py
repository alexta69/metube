"""Tests for ``app.dl_formats`` format selectors and yt-dlp option mapping."""

from __future__ import annotations

import copy
import unittest

from app.dl_formats import (
    _normalize_caption_mode,
    _normalize_subtitle_language,
    get_format,
    get_opts,
    merge_ytdl_option_layers,
)


class DlFormatsTests(unittest.TestCase):
    def test_audio_unknown_format_raises_value_error(self):
        with self.assertRaises(ValueError):
            get_format("audio", "auto", "invalid", "best")

    def test_wav_does_not_enable_thumbnail_postprocessing(self):
        opts = get_opts("audio", "auto", "wav", "best", {})
        self.assertNotIn("writethumbnail", opts)

    def test_mp3_enables_thumbnail_postprocessing(self):
        opts = get_opts("audio", "auto", "mp3", "best", {})
        self.assertTrue(opts.get("writethumbnail"))

    def test_custom_format_passthrough(self):
        self.assertEqual(get_format("video", "auto", "custom:bestvideo+bestaudio", "best"), "bestvideo+bestaudio")

    def test_thumbnail_and_captions_format_strings(self):
        self.assertEqual(get_format("thumbnail", "auto", "jpg", "best"), "bestaudio/best")
        self.assertEqual(get_format("captions", "auto", "srt", "best"), "bestaudio/best")

    def test_audio_formats(self):
        for fmt in ("m4a", "mp3", "opus", "wav", "flac"):
            with self.subTest(fmt=fmt):
                self.assertIn(f"ext={fmt}", get_format("audio", "auto", fmt, "best"))

    def test_audio_auto_takes_what_the_site_serves(self):
        self.assertEqual(get_format("audio", "auto", "auto", "best"), "bestaudio/best")

    def test_video_unknown_format_raises(self):
        with self.assertRaises(ValueError):
            get_format("video", "auto", "mkv", "best")

    def test_unknown_download_type_raises(self):
        with self.assertRaises(ValueError):
            get_format("unknown", "auto", "any", "best")

    def test_video_any_mp4_ios_with_height_quality(self):
        self.assertIn("height<=1080", get_format("video", "auto", "any", "1080"))
        self.assertNotIn("height<=", get_format("video", "auto", "any", "best"))
        self.assertNotIn("height<=", get_format("video", "auto", "any", "worst"))

    def test_hevc_is_recognised_however_the_site_names_it(self):
        # Manifests name HEVC by its sample entry, "hvc1.1.6.L120.90" or
        # "hev1...", far more often than "hevc". The filter knew only "hevc"
        # and "h265", so choosing H.265 (or the iOS format, which prefers it)
        # skipped the HEVC stream and fell back to the best of any codec.
        import yt_dlp

        def pick(selector, formats):
            ydl = yt_dlp.YoutubeDL({"quiet": True})
            ctx = {"formats": formats, "incomplete_formats": False, "has_merged_format": False}
            return [f["format_id"] for f in ydl.build_format_selector(selector)(ctx)]

        def video(format_id, vcodec, height):
            return {"format_id": format_id, "ext": "mp4", "vcodec": vcodec, "acodec": "none",
                    "height": height, "url": f"https://example.com/{format_id}", "protocol": "https"}

        audio = {"format_id": "audio", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2",
                 "url": "https://example.com/audio", "protocol": "https"}
        for name in ("hvc1.1.6.L120.90", "hev1.1.6.L120.90", "hevc", "h265"):
            # Listed worst to best, as yt-dlp sorts them: AV1 is the best here.
            formats = [audio, video("hevc", name, 1080), video("av1", "av01.0.12M.08", 2160)]
            for codec, fmt in (("h265", "any"), ("h265", "mp4"), ("auto", "ios")):
                with self.subTest(vcodec=name, codec=codec, format=fmt):
                    self.assertEqual(pick(get_format("video", codec, fmt, "best"), formats), ["hevc+audio"])
            # Asking for another codec must not match it.
            self.assertEqual(pick(get_format("video", "h264", "any", "best"), formats), ["av1+audio"])

    def test_video_codec_filters(self):
        self.assertIn("h264", get_format("video", "h264", "any", "best"))
        self.assertIn("he?vc?", get_format("video", "h265", "any", "best"))
        self.assertIn("av0?1", get_format("video", "av1", "any", "best"))
        self.assertIn("vp0?9", get_format("video", "vp9", "any", "best"))

    def test_video_mp4_includes_m4a_audio(self):
        s = get_format("video", "auto", "mp4", "720")
        self.assertIn("[ext=m4a]", s)

    def test_video_ios_selector_contains_avc_pattern(self):
        s = get_format("video", "auto", "ios", "best")
        self.assertIn("avc", s)
        self.assertIn("he?vc?", s)

    def test_get_opts_deepcopy_does_not_mutate_input(self):
        base = {"postprocessors": [{"key": "Existing"}]}
        orig = copy.deepcopy(base)
        get_opts("audio", "auto", "mp3", "best", base)
        self.assertEqual(base, orig)

    def test_get_opts_audio_m4a_postprocessors(self):
        opts = get_opts("audio", "auto", "m4a", "best", {})
        keys = [p["key"] for p in opts["postprocessors"]]
        self.assertIn("FFmpegExtractAudio", keys)

    def test_get_opts_audio_mp3_quality_not_best(self):
        opts = get_opts("audio", "auto", "mp3", "192", {})
        ext = next(p for p in opts["postprocessors"] if p["key"] == "FFmpegExtractAudio")
        self.assertEqual(ext["preferredquality"], "192")

    def test_get_opts_thumbnail_skip_download(self):
        opts = get_opts("thumbnail", "auto", "jpg", "best", {})
        self.assertTrue(opts.get("skip_download"))
        self.assertTrue(opts.get("writethumbnail"))

    def test_get_opts_captions_manual_only(self):
        opts = get_opts(
            "captions", "auto", "vtt", "best", {}, subtitle_language="fr", subtitle_mode="manual_only"
        )
        self.assertTrue(opts.get("writesubtitles"))
        self.assertFalse(opts.get("writeautomaticsub"))
        self.assertEqual(opts["subtitleslangs"], ["fr"])

    def test_get_opts_captions_auto_only(self):
        opts = get_opts(
            "captions", "auto", "srt", "best", {}, subtitle_language="de", subtitle_mode="auto_only"
        )
        self.assertFalse(opts.get("writesubtitles"))
        self.assertTrue(opts.get("writeautomaticsub"))
        self.assertEqual(opts["subtitleslangs"], ["de-orig", "de"])

    def test_get_opts_captions_prefer_auto(self):
        opts = get_opts(
            "captions", "auto", "srt", "best", {}, subtitle_language="es", subtitle_mode="prefer_auto"
        )
        self.assertTrue(opts.get("writesubtitles"))
        self.assertTrue(opts.get("writeautomaticsub"))
        self.assertEqual(opts["subtitleslangs"], ["es-orig", "es"])

    def test_get_opts_captions_prefer_manual_default_branch(self):
        opts = get_opts(
            "captions", "auto", "srt", "best", {}, subtitle_language="it", subtitle_mode="prefer_manual"
        )
        self.assertEqual(opts["subtitleslangs"], ["it", "it-orig"])

    def test_get_opts_captions_txt_maps_to_srt_format(self):
        opts = get_opts("captions", "auto", "txt", "best", {})
        self.assertEqual(opts["subtitlesformat"], "srt/best")
        keys = [p["key"] for p in opts["postprocessors"]]
        self.assertIn("FFmpegSubtitlesConvertor", keys)
        convertor = next(p for p in opts["postprocessors"] if p["key"] == "FFmpegSubtitlesConvertor")
        self.assertEqual(convertor["format"], "srt")

    def test_get_opts_captions_srt_guarantees_convertor(self):
        opts = get_opts("captions", "auto", "srt", "best", {})
        self.assertEqual(opts["subtitlesformat"], "srt/best")
        keys = [p["key"] for p in opts["postprocessors"]]
        self.assertIn("FFmpegSubtitlesConvertor", keys)

    def test_get_opts_captions_vtt_guarantees_convertor(self):
        opts = get_opts("captions", "auto", "vtt", "best", {})
        self.assertEqual(opts["subtitlesformat"], "vtt/best")
        keys = [p["key"] for p in opts["postprocessors"]]
        self.assertIn("FFmpegSubtitlesConvertor", keys)
        convertor = next(p for p in opts["postprocessors"] if p["key"] == "FFmpegSubtitlesConvertor")
        self.assertEqual(convertor["format"], "vtt")

    def test_get_opts_captions_ttml_has_no_convertor(self):
        opts = get_opts("captions", "auto", "ttml", "best", {})
        self.assertEqual(opts["subtitlesformat"], "ttml/best")
        keys = [p["key"] for p in opts["postprocessors"]]
        self.assertNotIn("FFmpegSubtitlesConvertor", keys)

    def test_get_opts_merges_existing_postprocessors(self):
        opts = get_opts("audio", "auto", "opus", "best", {"postprocessors": [{"key": "SponsorBlock"}]})
        keys = [p["key"] for p in opts["postprocessors"]]
        self.assertIn("SponsorBlock", keys)
        self.assertIn("FFmpegExtractAudio", keys)

    def test_normalize_caption_mode_invalid_defaults(self):
        self.assertEqual(_normalize_caption_mode(""), "prefer_manual")
        self.assertEqual(_normalize_caption_mode("not_a_mode"), "prefer_manual")

    def test_normalize_subtitle_language_empty_defaults_en(self):
        self.assertEqual(_normalize_subtitle_language(""), "en")
        self.assertEqual(_normalize_subtitle_language("  "), "en")


class MergeYtdlOptionLayersTests(unittest.TestCase):
    def test_presets_applied_in_order_then_overrides(self):
        presets_config = {
            "a": {"x": 1, "y": 1},
            "b": {"y": 2, "z": 2},
        }
        merged = merge_ytdl_option_layers(
            ["a", "b"], {"z": 3, "w": 4}, presets_config, allow_overrides=True
        )
        # b overrides a's y; explicit overrides win over presets.
        self.assertEqual(merged, {"x": 1, "y": 2, "z": 3, "w": 4})

    def test_no_base_options_included(self):
        # The helper only produces the preset/override layer, never base opts.
        self.assertEqual(merge_ytdl_option_layers(None, None, {}, allow_overrides=True), {})

    def test_unknown_preset_names_ignored(self):
        self.assertEqual(
            merge_ytdl_option_layers(["missing"], {"a": 1}, {}, allow_overrides=True), {"a": 1}
        )

    def test_overrides_dropped_unless_allowed(self):
        # Records restored from the state directory never pass the request
        # check that refuses overrides, so the merge itself must drop them.
        presets_config = {"a": {"x": 1}}
        self.assertEqual(
            merge_ytdl_option_layers(["a"], {"x": 2, "y": 3}, presets_config, allow_overrides=False),
            {"x": 1},
        )

    def test_allow_overrides_must_be_passed(self):
        with self.assertRaises(TypeError):
            merge_ytdl_option_layers(None, {"a": 1}, {})


if __name__ == "__main__":
    unittest.main()


def _pp_keys(opts):
    return [p["key"] for p in opts["postprocessors"]]


def _extract_audio(opts):
    return next(p for p in opts["postprocessors"] if p["key"] == "FFmpegExtractAudio")


class AudioTagsTests(unittest.TestCase):
    TAG_CHAIN = ["FFmpegExtractAudio", "FFmpegThumbnailsConvertor", "FFmpegMetadata", "EmbedThumbnail"]

    def test_with_cover_is_the_existing_chain(self):
        for fmt in ("auto", "m4a", "mp3", "opus", "flac"):
            with self.subTest(fmt=fmt):
                opts = get_opts("audio", "auto", fmt, "best", {}, audio_tags="with_cover")
                self.assertEqual(_pp_keys(opts), self.TAG_CHAIN)
                self.assertTrue(opts["writethumbnail"])

    def test_default_and_unknown_modes_mean_with_cover(self):
        self.assertEqual(_pp_keys(get_opts("audio", "auto", "mp3", "best", {})), self.TAG_CHAIN)
        self.assertEqual(
            _pp_keys(get_opts("audio", "auto", "mp3", "best", {}, audio_tags="bogus")), self.TAG_CHAIN
        )

    def test_no_cover_writes_tags_only(self):
        opts = get_opts("audio", "auto", "mp3", "best", {}, audio_tags="no_cover")
        self.assertEqual(_pp_keys(opts), ["FFmpegExtractAudio", "FFmpegMetadata"])
        self.assertNotIn("writethumbnail", opts)

    def test_none_writes_nothing_into_the_file(self):
        for fmt in ("auto", "mp3"):
            with self.subTest(fmt=fmt):
                opts = get_opts("audio", "auto", fmt, "best", {}, audio_tags="none")
                self.assertEqual(_pp_keys(opts), ["FFmpegExtractAudio"])
                self.assertNotIn("writethumbnail", opts)

    def test_wav_never_gets_tags(self):
        for mode in ("with_cover", "no_cover", "none"):
            with self.subTest(mode=mode):
                opts = get_opts("audio", "auto", "wav", "best", {}, audio_tags=mode)
                self.assertEqual(_pp_keys(opts), ["FFmpegExtractAudio"])

    def test_user_writethumbnail_still_wins(self):
        # Any writethumbnail key in YTDL_OPTIONS means the user manages
        # thumbnails, so the dropdown does not add the chain back.
        for mode in ("with_cover", "no_cover"):
            with self.subTest(mode=mode):
                opts = get_opts("audio", "auto", "mp3", "best", {"writethumbnail": False}, audio_tags=mode)
                self.assertEqual(_pp_keys(opts), ["FFmpegExtractAudio"])
                self.assertIs(opts["writethumbnail"], False)

    def test_tags_do_not_apply_to_video(self):
        opts = get_opts("video", "auto", "any", "best", {}, audio_tags="with_cover")
        self.assertEqual(opts["postprocessors"], [])


class AutoAudioMappingTests(unittest.TestCase):
    """The "auto" rules, resolved by yt-dlp's own --audio-format rule parser."""

    @staticmethod
    def _target(audio_tags, downloaded_ext):
        from yt_dlp.postprocessor.ffmpeg import resolve_mapping

        mapping = _extract_audio(get_opts("audio", "auto", "auto", "best", {}, audio_tags=audio_tags))[
            "preferredcodec"
        ]
        return resolve_mapping(downloaded_ext, mapping)[0]

    def test_without_tags_audio_files_are_left_as_served(self):
        # No rule means FFmpegExtractAudio returns before ffprobe/ffmpeg run.
        for ext in ("webm", "m4a", "opus", "mp3", "ogg", "flac", "wav"):
            with self.subTest(ext=ext):
                self.assertIsNone(self._target("none", ext))

    def test_without_tags_a_video_file_still_yields_audio(self):
        for ext in ("mp4", "mkv", "mov", "flv"):
            with self.subTest(ext=ext):
                self.assertEqual(self._target("none", ext), "best")

    def test_with_tags_the_codec_is_kept(self):
        for ext in ("webm", "m4a", "opus", "mp3", "ogg", "flac", "mp4"):
            with self.subTest(ext=ext):
                self.assertEqual(self._target("with_cover", ext), "best")

    def test_with_tags_files_that_cannot_hold_a_cover_are_converted(self):
        self.assertEqual(self._target("with_cover", "wav"), "flac")
        self.assertEqual(self._target("with_cover", "aiff"), "flac")
        self.assertEqual(self._target("with_cover", "wma"), "mp3")
