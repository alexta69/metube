"""Tests for ``DownloadQueue`` with mocked yt-dlp extraction."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import socket
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import signal
import time

import yt_dlp

import subscriptions
from download_options import DownloadOptions
from ytdl import (
    Download,
    DownloadInfo,
    DownloadQueue,
    _download_info_from_record,
    _download_info_to_record,
)


@pytest.fixture
def dq_env():
    with tempfile.TemporaryDirectory() as tmp:
        dl = os.path.join(tmp, "downloads")
        st = os.path.join(tmp, "state")
        os.makedirs(dl, exist_ok=True)
        os.makedirs(st, exist_ok=True)
        cfg = MagicMock()
        cfg.STATE_DIR = st
        cfg.DOWNLOAD_DIR = dl
        cfg.AUDIO_DOWNLOAD_DIR = dl
        cfg.TEMP_DIR = dl
        cfg.MAX_CONCURRENT_DOWNLOADS = 3
        # Explicit: an unset attribute on a MagicMock is truthy, which would
        # make validate_url bypass every SSRF check it is asked to run.
        cfg.ALLOW_PRIVATE_ADDRESSES = False
        cfg.YTDL_OPTIONS = {}
        cfg.YTDL_OPTIONS_PRESETS = {}
        cfg.CUSTOM_DIRS = True
        cfg.CREATE_CUSTOM_DIRS = True
        cfg.CLEAR_COMPLETED_AFTER = 0
        cfg.DELETE_FILE_ON_TRASHCAN = 'false'
        cfg.OUTPUT_TEMPLATE = "%(title)s.%(ext)s"
        cfg.OUTPUT_TEMPLATE_CHAPTER = "%(title)s.%(ext)s"
        cfg.OUTPUT_TEMPLATE_PLAYLIST = ""
        cfg.OUTPUT_TEMPLATE_CHANNEL = ""
        yield cfg


def test_cancel_add_increments_generation(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)
    before = dq._add_generation
    dq.cancel_add()
    assert dq._add_generation == before + 1


def test_download_queue_has_dedicated_executor_sized_from_config(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)
    assert dq._download_executor is not None
    assert dq._download_executor._max_workers == 2 * int(dq_env.MAX_CONCURRENT_DOWNLOADS) + 2
    dq.close()


def test_close_cancels_running_downloads_before_shutdown(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)

    running = MagicMock()
    running.started.return_value = True
    running.running.return_value = True
    idle = MagicMock()
    idle.started.return_value = False
    idle.running.return_value = False

    dq.queue.dict["u-running"] = running
    dq.queue.dict["u-idle"] = idle

    with patch("ytdl._SHUTDOWN_GRACE_SECONDS", 0):
        dq.close()

    # The active download is interrupted, and killed if it is still running
    # after the grace period; the not-started one is left alone. Executor is
    # shut down afterwards.
    running.cancel.assert_called_once()
    running._kill_if_alive.assert_called_once()
    idle.cancel.assert_not_called()
    idle._kill_if_alive.assert_not_called()
    assert dq._download_executor._shutdown


def test_get_returns_tuple_of_lists(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)
    q, done = dq.get()
    assert q == [] and done == []


@pytest.mark.asyncio
async def test_add_single_video_goes_to_pending_when_auto_start_false(dq_env):
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add("https://example.com/watch?v=1", DownloadOptions(auto_start=False))
    assert result["status"] == "ok"
    assert dq.pending.exists("https://example.com/watch?v=1")


@pytest.mark.asyncio
async def test_add_unsupported_url_recorded_as_failed_entry(dq_env):
    """An unsupported/unextractable URL must show up as a red-cross entry in the
    done list, not just a transient toast and a server log line."""
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/not-a-video"

    def boom(self, url, *_args, **_kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError(f'Unsupported URL: {url}')

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        result = await dq.add(url, DownloadOptions())
    assert result["status"] == "error"
    assert dq.done.exists(url)
    failed = dq.done.get(url)
    assert failed.info.status == "error"
    assert failed.info.error == result["msg"]
    assert failed.info.url == url
    # The full URL stays in .url/.error for the detail panel; the display
    # title is shortened to the hostname so the Completed row stays readable.
    assert failed.info.title == "example.com"
    notifier.completed.assert_awaited()


@pytest.mark.asyncio
async def test_add_extractor_crash_recorded_as_failed_entry(dq_env):
    """yt-dlp lets an extractor bug escape as-is, not as a YoutubeDLError
    (#1108: GloboArticle's AttributeError on an m3u8 URL). It must fail the
    add like any extraction error, not reach aiohttp as a bare 500."""
    notifier = AsyncMock()
    url = "https://example.com/manifest.m3u8"

    def crash(self, url, *_args, **_kwargs):
        raise AttributeError("'NoneType' object has no attribute 'strip'")

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", crash):
        result = await dq.add(url, DownloadOptions())
    assert result["status"] == "error"
    assert "AttributeError" in result["msg"]
    assert "has no attribute 'strip'" in result["msg"]
    failed = dq.done.get(url)
    assert failed.info.status == "error"
    assert failed.info.error == result["msg"]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["127.0.0.1:18443/probe", "//127.0.0.1:18443/probe"])
async def test_add_scheme_less_internal_url_refused_before_any_connection(dq_env, url):
    """validate_url passes inputs without '://' (bare IDs, ytsearch:), and
    yt-dlp's generic extractor turns a host-like one into https://host/...
    That is safe only because extraction is flat: the rewrite comes back as a
    url result, which re-enters add() and meets validate_url in its absolute
    form before anything is fetched. Real extraction, no mocks, so a change to
    the extraction params that follows url results in-process fails here."""
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    with patch.object(socket.socket, "connect", side_effect=AssertionError("connected")) as connect:
        result = await dq.add(url, DownloadOptions())
    connect.assert_not_called()
    assert result["status"] == "error"
    assert "internal address" in result["msg"]


@pytest.mark.asyncio
async def test_add_of_an_archived_video_says_it_is_in_the_archive(dq_env):
    """yt-dlp checks the download archive before extracting and returns None
    without raising, which used to surface as "Invalid/empty data was given"
    (#691). Real extraction, no mocks: the archive check runs before any
    network access, and this pins the yt-dlp notice the message relies on."""
    archive = os.path.join(dq_env.STATE_DIR, "archive.txt")
    with open(archive, "w") as f:
        f.write("youtube jNQXAC9IVRw\n")
    dq_env.YTDL_OPTIONS = {"download_archive": archive}
    dq = DownloadQueue(dq_env, AsyncMock())

    with patch("ytdl.validate_url", return_value=None), \
            patch.object(socket.socket, "connect", side_effect=AssertionError("connected")):
        result = await dq.add(
            "https://www.youtube.com/watch?v=jNQXAC9IVRw",
            DownloadOptions(download_type="audio", format="mp3"),
        )

    assert result["status"] == "error"
    assert "download archive" in result["msg"]
    assert '"download_archive": null' in result["msg"]
    assert not dq.queue.exists("https://www.youtube.com/watch?v=jNQXAC9IVRw")


@pytest.mark.asyncio
async def test_add_reports_an_error_swallowed_by_ignoreerrors(dq_env):
    """With ignoreerrors in the options, yt-dlp logs an extraction error and
    returns None instead of raising; the add should report that error."""
    dq = DownloadQueue(dq_env, AsyncMock())

    def fake_extract(self, url, presets=None, overrides=None, logger=None, video_password=None):
        logger.error("ERROR: [youtube] abc: Private video")
        return None

    with patch("ytdl.validate_url", return_value=None), \
            patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add("https://www.youtube.com/watch?v=abc", DownloadOptions())

    assert result == {"status": "error", "msg": "ERROR: [youtube] abc: Private video"}


@pytest.mark.asyncio
async def test_add_ssrf_rejected_url_recorded_as_failed_entry(dq_env):
    """A URL rejected by the SSRF guard (before yt-dlp ever runs) must also
    surface as a failed entry, not just an error status returned to the caller."""
    notifier = AsyncMock()
    url = "file:///etc/passwd"

    dq = DownloadQueue(dq_env, notifier)
    result = await dq.add(url, DownloadOptions())
    assert result["status"] == "error"
    assert dq.done.exists(url)
    failed = dq.done.get(url)
    assert failed.info.status == "error"
    assert failed.info.error == result["msg"]
    notifier.completed.assert_awaited()


@pytest.mark.asyncio
async def test_add_does_not_resolve_hostname_when_proxied(dq_env):
    """With a remote-DNS proxy configured, adding a URL must not look its host
    up here: that both leaks the hostname to the local resolver and fails closed
    when only the proxy can resolve it (issue #1079)."""
    dq_env.YTDL_OPTIONS = {"proxy": "socks5h://tor:9050"}
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {"_type": "video", "id": "vid1", "title": "t", "webpage_url": url}

    dq = DownloadQueue(dq_env, notifier)
    with patch("url_guard.socket.getaddrinfo", side_effect=AssertionError("resolved")), \
         patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://only-the-proxy-can-resolve.invalid/x",
            DownloadOptions(auto_start=False),
        )
    assert result["status"] == "ok"
    dq.close()


@pytest.mark.asyncio
async def test_add_resolves_hostname_when_not_proxied(dq_env):
    """Without a proxy the address check still runs and still rejects."""
    notifier = AsyncMock()
    url = "https://internal.invalid/x"

    dq = DownloadQueue(dq_env, notifier)
    with patch("url_guard.socket.getaddrinfo",
               return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                              ("169.254.169.254", 0))]):
        result = await dq.add(url, DownloadOptions(auto_start=False))
    assert result["status"] == "error"
    dq.close()


@pytest.mark.asyncio
async def test_cancel_removes_from_pending(dq_env):
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        await dq.add("https://example.com/pending", DownloadOptions(auto_start=False))
    url = "https://example.com/pending"
    await dq.cancel([url])
    assert not dq.pending.exists(url)
    notifier.canceled.assert_awaited()


@pytest.mark.asyncio
async def test_cancel_before_start_marks_download_canceled(dq_env):
    """Regression test for the race condition where cancel() arrives after the
    download has been placed in the queue and ``__start_download`` has been
    scheduled via ``asyncio.create_task`` but has not yet executed. Without the
    fix, the pending task would run ``download.start()`` despite the user
    cancelling, because its ``download.canceled`` guard was never flipped."""
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/race"
    start_mock = AsyncMock()
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add(url, DownloadOptions())
        assert dq.queue.exists(url)
        download = dq.queue.get(url)
        assert download.canceled is False
        await dq.cancel([url])
        assert not dq.queue.exists(url)
        assert download.canceled is True
        notifier.canceled.assert_awaited_with(url)


@pytest.mark.asyncio
async def test_start_pending_moves_to_queue(dq_env):
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        await dq.add("https://example.com/startme", DownloadOptions(auto_start=False))
    url = "https://example.com/startme"
    # Starting will spawn real download — cancel immediately before worker runs much
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", AsyncMock()):
        await dq.start_pending([url])
    assert not dq.pending.exists(url)
    # It is in the queue now and starts on its own, so it must not keep
    # advertising the Start button the UI draws for 'pending' (#1081), and the
    # client has to be told before the concurrency slot frees up.
    assert dq.queue.get(url).info.status == "queued"
    assert notifier.updated.await_args[0][0].status == "queued"


@pytest.mark.asyncio
async def test_queued_download_is_not_offered_as_startable(dq_env):
    """A download waiting on a MAX_CONCURRENT_DOWNLOADS slot used to sit at
    'pending', which is the status the UI draws a Start button for — but
    start_pending has nothing to do for an item already in the queue, so the
    button silently did nothing and still reported success (#1081).
    """
    notifier = AsyncMock()
    dq_env.MAX_CONCURRENT_DOWNLOADS = 1
    dq = DownloadQueue(dq_env, notifier)
    released = asyncio.Event()

    def fake_extract(self, url, *_args, **_kwargs):
        return {"_type": "video", "id": url[-1], "title": f"Video {url[-1]}",
                "url": url, "webpage_url": url}

    async def blocking_start(self, notifier_, executor=None):
        await released.wait()

    first, second = "https://example.com/v1", "https://example.com/v2"
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch("ytdl.Download.start", blocking_start), \
         patch("ytdl.Download.close", lambda self: None):
        for url in (first, second):
            await dq.add(url, DownloadOptions())
        await asyncio.sleep(0)

        # The first holds the only slot; the second is waiting behind it.
        assert dq.queue.get(second).info.status == "queued"
        assert not dq.pending.exists(second)

        released.set()
        # Let both finish and their state writes land before the fixture
        # deletes the state directory; returning straight away raced the
        # store's writer thread and failed teardown with "Directory not empty".
        for _ in range(200):
            if not dq.queue.items():
                break
            await asyncio.sleep(0.01)
        assert not dq.queue.items()

    dq.close()


@pytest.mark.asyncio
async def test_add_entry_queues_single_video_without_reextracting(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Test Video",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
        "playlist_index": "01",
        "playlist_title": "Playlist",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", side_effect=AssertionError("should not re-extract")):
        result = await dq.add_entry(entry, DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    assert dq.pending.exists("https://example.com/watch?v=1")


@pytest.mark.asyncio
async def test_retry_restores_playlist_output_context(dq_env):
    notifier = AsyncMock()
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    failed_info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url=url,
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error="temporary failure",
        entry={
            "playlist_index": "01",
            "playlist_title": "My Playlist",
            "playlist_count": 10,
        },
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
    )
    failed_info.status = "error"
    await dq.done.put(Download(None, None, None, None, "best", "any", {}, failed_info))

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    queued = dq.queue.get(url)
    assert queued.output_template == "My Playlist/%(title)s.%(ext)s"
    assert queued.info.entry["playlist_index"] == "01"
    assert queued.info.entry["playlist_title"] == "My Playlist"


def _failed_playlist_item(url, **overrides):
    """A done-list entry for a playlist item that failed mid-download."""
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url=url,
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error="temporary failure",
        entry={
            "playlist_index": "01",
            "playlist_title": "My Playlist",
            "playlist_count": 10,
        },
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
        **overrides,
    )
    info.status = "error"
    return info


@pytest.mark.asyncio
async def test_retry_keeps_playlist_context_through_url_indirection(dq_env):
    # extract_flat=True makes yt-dlp hand back url/url_transparent results
    # unprocessed, so __add_entry recurses into add() a second time. The retry
    # context has to survive that hop or the item lands in the root directory.
    notifier = AsyncMock()
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    resolved = "https://example.com/resolved?v=1"
    await dq.done.put(Download(None, None, None, None, "best", "any", {}, _failed_playlist_item(url)))

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        if extracted_url == url:
            return {"_type": "url", "url": resolved, "id": "vid1"}
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    queued = dq.queue.get(resolved)
    assert queued.output_template == "My Playlist/%(title)s.%(ext)s"
    assert queued.info.entry["playlist_title"] == "My Playlist"


@pytest.mark.asyncio
async def test_retry_reapplies_current_options_gates(dq_env):
    # The stored options passed parse_download_options when first submitted, but
    # the configuration can have changed since; retry must not resurrect
    # overrides or presets the current configuration no longer allows.
    notifier = AsyncMock()
    dq_env.ALLOW_YTDL_OPTIONS_OVERRIDES = False
    dq_env.YTDL_OPTIONS_PRESETS = {"Still There": {"writesubtitles": True}}
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    info = _failed_playlist_item(
        url,
        ytdl_options_presets=["Still There", "Removed Preset"],
        ytdl_options_overrides={"paths": {"home": "/etc"}},
    )
    await dq.done.put(Download(None, None, None, None, "best", "any", {}, info))

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    queued = dq.queue.get(url)
    assert queued.info.ytdl_options_overrides == {}
    assert queued.info.ytdl_options_presets == ["Still There"]
    assert queued.ytdl_opts.get("paths", {}).get("home") != "/etc"


@pytest.mark.asyncio
async def test_retry_keeps_overrides_while_still_allowed(dq_env):
    notifier = AsyncMock()
    dq_env.ALLOW_YTDL_OPTIONS_OVERRIDES = True
    dq_env.YTDL_OPTIONS_PRESETS = {}
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    info = _failed_playlist_item(url, ytdl_options_overrides={"writesubtitles": True})
    await dq.done.put(Download(None, None, None, None, "best", "any", {}, info))

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    assert dq.queue.get(url).info.ytdl_options_overrides == {"writesubtitles": True}


async def _postprocessors_built(dq_env, options, ytdl_options=None):
    """The postprocessor list a download with *options* hands to yt-dlp."""
    dq_env.YTDL_OPTIONS = ytdl_options or {}
    url = "https://example.com/watch?v=1"
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}
    dq = DownloadQueue(dq_env, AsyncMock())
    await dq.add_entry(entry, options.replace(auto_start=False))
    download = dq.pending.get(url)
    built = {}

    class FakeYoutubeDL:
        def download(self, urls):
            return 0

    def make_youtube_dl(params):
        built.update(params)
        return FakeYoutubeDL()

    with patch.object(download, "_make_youtube_dl", side_effect=make_youtube_dl), \
            patch("ytdl.install_socket_guard"):
        _run_in_process(download)
    dq.close()
    return built.get("postprocessors", [])


def _order_by_stage(postprocessors):
    """Each stage's postprocessor keys in the order yt-dlp will run them."""
    stages = {}
    for pp in postprocessors:
        stages.setdefault(pp.get("when", "post_process"), []).append(pp["key"])
    return stages


_CHAPTER_TEMPLATE = "%(title)s - %(section_number)02d - %(section_title)s.%(ext)s"
_CLI_COVER = ["--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg"]


@pytest.mark.asyncio
@pytest.mark.parametrize("options, cli_args", [
    (DownloadOptions(download_type="audio", format="mp3", audio_tags="with_cover"),
     ["-x", "--audio-format", "mp3", *_CLI_COVER]),
    (DownloadOptions(download_type="audio", format="m4a", audio_tags="with_cover"),
     ["-x", "--audio-format", "m4a", *_CLI_COVER]),
    (DownloadOptions(download_type="audio", format="opus", audio_tags="no_cover"),
     ["-x", "--audio-format", "opus", "--embed-metadata"]),
    (DownloadOptions(download_type="audio", format="flac", audio_tags="none"),
     ["-x", "--audio-format", "flac"]),
    (DownloadOptions(download_type="audio", format="mp3", audio_tags="with_cover",
                     split_by_chapters=True, chapter_template=_CHAPTER_TEMPLATE),
     ["-x", "--audio-format", "mp3", *_CLI_COVER, "--split-chapters"]),
    (DownloadOptions(), []),
    (DownloadOptions(split_by_chapters=True, chapter_template=_CHAPTER_TEMPLATE), ["--split-chapters"]),
])
async def test_sponsorblock_runs_where_the_yt_dlp_cli_runs_it(dq_env, options, cli_args):
    # yt-dlp runs a stage's postprocessors in list order, and ModifyChapters
    # cuts the file by rebuilding it. Run after FFmpegMetadata and
    # EmbedThumbnail, as it was, the cut dropped the tags they had written
    # (mp3, m4a), kept the chapter marks of the uncut file out of the result,
    # and with an embedded cover failed the download outright (m4a, opus).
    # The CLI is the reference for the order, so compare against what it
    # builds for the same request.
    cli = yt_dlp.parse_options(
        ["--ignore-config", *cli_args, "--sponsorblock-remove", "sponsor", "https://example.com/watch?v=1"]
    ).ydl_opts["postprocessors"]

    expected = _order_by_stage(cli)
    # FFmpegConcat, which the CLI registers for every run in case the URL is
    # a multi_video playlist. Not part of how one file is processed.
    assert expected.pop("playlist") == ["FFmpegConcat"]

    built = await _postprocessors_built(dq_env, options.replace(sponsorblock=True))

    assert _order_by_stage(built) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("user_keys, expected", [
    # Postprocessors from YTDL_OPTIONS run after MeTube's own. Writers of
    # tags, covers and chapter marks among them must still follow the cut.
    (["FFmpegMetadata", "EmbedThumbnail"], ["ModifyChapters", "FFmpegMetadata", "EmbedThumbnail"]),
    # ...while subtitles must be in the container before it, as in the CLI.
    (["FFmpegEmbedSubtitle", "FFmpegMetadata"], ["FFmpegEmbedSubtitle", "ModifyChapters", "FFmpegMetadata"]),
    (["FFmpegVideoConvertor"], ["FFmpegVideoConvertor", "ModifyChapters"]),
])
async def test_sponsorblock_cut_precedes_tag_writers_from_ytdl_options(dq_env, user_keys, expected):
    user = [{"key": key} for key in user_keys]

    built = await _postprocessors_built(dq_env, DownloadOptions(sponsorblock=True), {"postprocessors": user})

    assert _order_by_stage(built)["post_process"] == expected
    # A postprocessor of another stage is no anchor: it does not run here.
    staged = [{"key": "FFmpegMetadata", "when": "pre_process"}, {"key": "FFmpegVideoConvertor"}]
    built = await _postprocessors_built(dq_env, DownloadOptions(sponsorblock=True), {"postprocessors": staged})
    assert _order_by_stage(built)["post_process"] == ["FFmpegVideoConvertor", "ModifyChapters"]


@pytest.mark.asyncio
async def test_no_sponsorblock_postprocessors_unless_asked(dq_env):
    built = await _postprocessors_built(dq_env, DownloadOptions(download_type="audio", format="mp3"))

    keys = [pp["key"] for pp in built]
    assert "SponsorBlock" not in keys and "ModifyChapters" not in keys
    assert keys.index("FFmpegExtractAudio") < keys.index("FFmpegMetadata") < keys.index("EmbedThumbnail")


@pytest.mark.asyncio
async def test_retry_carries_the_sponsorblock_flag(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    await dq.done.put(
        Download(None, None, None, None, "best", "any", {}, _failed_playlist_item(url, sponsorblock=True))
    )

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    assert dq.queue.get(url).info.sponsorblock is True


@pytest.mark.asyncio
async def test_retry_carries_the_audio_tags_choice(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    await dq.done.put(
        Download(None, None, None, None, "best", "any", {}, _failed_playlist_item(url, audio_tags="none"))
    )

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    assert dq.queue.get(url).info.audio_tags == "none"


@pytest.mark.asyncio
async def test_add_entry_duplicate_while_pending_is_skipped_not_clobbered(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Original Title",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", side_effect=AssertionError("should not re-extract")):
        first = await dq.add_entry(entry, DownloadOptions(auto_start=False))
        assert first["status"] == "ok"
        assert "msg" not in first

        dupe_entry = {**entry, "title": "Different Title"}
        second = await dq.add_entry(
            dupe_entry,
            DownloadOptions(download_type="audio", format="mp3", auto_start=False),
        )

    assert second["status"] == "ok"
    assert "Already in queue" in second["msg"]
    # The original pending download's options must survive untouched.
    pending_dl = dq.pending.get("https://example.com/watch?v=1")
    assert pending_dl.info.download_type == "video"
    assert pending_dl.info.title == "Original Title"


@pytest.mark.asyncio
async def test_add_entry_duplicate_while_queued_is_skipped(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Test Video",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", side_effect=AssertionError("should not re-extract")), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        first = await dq.add_entry(entry, DownloadOptions())
        assert first["status"] == "ok"
        assert dq.queue.exists("https://example.com/watch?v=1")

        second = await dq.add_entry(entry, DownloadOptions())

    assert second["status"] == "ok"
    assert "Already in queue" in second["msg"]


@pytest.mark.asyncio
async def test_add_entry_reports_unusable_folder_instead_of_succeeding(dq_env):
    # A subscription marks an entry seen when add_entry succeeds, so a folder
    # error reported as success lost the video for good (issue #1082).
    dq_env.CREATE_CUSTOM_DIRS = False
    dq = DownloadQueue(dq_env, AsyncMock())
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Test Video",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add_entry(entry, DownloadOptions(folder="Missing"))

    assert result["status"] == "error"
    assert "Missing" in result["msg"]
    assert not dq.queue.exists("https://example.com/watch?v=1")


@pytest.mark.asyncio
async def test_playlist_folder_error_is_reported_once(dq_env):
    dq_env.CUSTOM_DIRS = False

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "playlist",
            "id": "PL1",
            "title": "Playlist",
            "entries": [
                {"id": f"vid{i}", "title": f"Video {i}", "url": f"https://example.com/watch?v={i}"}
                for i in range(3)
            ],
        }

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch("ytdl.validate_url", return_value=None), \
         patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://example.com/playlist?list=PL1",
            DownloadOptions(folder="Sub", auto_start=False),
        )

    assert result["status"] == "error"
    assert result["msg"].count("CUSTOM_DIRS") == 1
    assert list(dq.pending.items()) == []


def _run_in_process(download):
    download.status_queue = MagicMock()
    with patch("ytdl.os.setpgrp", create=True), patch("ytdl.signal.set_wakeup_fd"), \
            patch("ytdl.signal.signal"):
        download._download()


@pytest.mark.asyncio
async def test_download_into_folder_never_claims_a_finished_file_in_the_root(dq_env):
    """Issue #1140: with TEMP_DIR left at the download directory, yt-dlp took a
    same-named file already finished in the root for this run's own output: it
    skipped the download and moved that file into the requested folder."""
    import http.server
    import threading

    body = b"\x00" * 2048
    downloads: list = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if "Range" not in self.headers:
                downloads.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    dq_env.ALLOW_PRIVATE_ADDRESSES = True
    dq_env.YTDL_OPTIONS = {"quiet": True}
    root = dq_env.DOWNLOAD_DIR
    url = f"http://127.0.0.1:{server.server_port}/clip.mp4"
    entry = {"_type": "video", "id": "clip", "title": "clip", "ext": "mp4", "url": url, "webpage_url": url}
    try:
        dq = DownloadQueue(dq_env, AsyncMock())
        await dq.add_entry(entry, DownloadOptions(auto_start=False))
        _run_in_process(dq.pending.get(url))
        assert os.path.exists(os.path.join(root, "clip.mp4"))
        first_hits = len(downloads)

        os.makedirs(os.path.join(root, "Shows"))
        dq = DownloadQueue(dq_env, AsyncMock())
        await dq.add_entry(entry, DownloadOptions(folder="Shows", auto_start=False))
        second = dq.pending.get(url)
        assert second.temp_dir == os.path.realpath(os.path.join(root, "Shows"))
        _run_in_process(second)
    finally:
        server.shutdown()
        server.server_close()

    assert len(downloads) > first_hits
    assert os.path.exists(os.path.join(root, "clip.mp4"))
    assert os.path.exists(os.path.join(root, "Shows", "clip.mp4"))


@pytest.mark.asyncio
async def test_dedicated_temp_dir_is_kept(dq_env, tmp_path):
    dq_env.TEMP_DIR = str(tmp_path / "temp")
    url = "https://example.com/watch?v=1"
    os.makedirs(os.path.join(dq_env.DOWNLOAD_DIR, "Shows"))
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}
    dq = DownloadQueue(dq_env, AsyncMock())
    await dq.add_entry(entry, DownloadOptions(folder="Shows", auto_start=False))
    assert dq.pending.get(url).temp_dir == dq_env.TEMP_DIR


@pytest.mark.asyncio
async def test_saved_download_that_cannot_be_restored_is_kept_as_failed(dq_env):
    url = "https://example.com/watch?v=1"
    os.makedirs(os.path.join(dq_env.DOWNLOAD_DIR, "Shows"))
    first = DownloadQueue(dq_env, AsyncMock())
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}
    await first.add_entry(entry, DownloadOptions(folder="Shows", auto_start=False))
    assert first.pending.exists(url)

    # The folder is gone by the next start, and may not be recreated.
    os.rmdir(os.path.join(dq_env.DOWNLOAD_DIR, "Shows"))
    dq_env.CREATE_CUSTOM_DIRS = False
    notifier = AsyncMock()
    second = DownloadQueue(dq_env, notifier)
    await second._DownloadQueue__import_pending()

    assert not second.pending.exists(url)
    assert second.done.exists(url)
    restored = second.done.get(url).info
    assert restored.status == "error"
    assert "Shows" in restored.msg
    notifier.completed.assert_awaited_once()


@pytest.mark.asyncio
async def test_saved_download_that_raises_on_restore_does_not_end_the_import(dq_env):
    # Restoring builds the yt-dlp format selector, which raises for a format
    # the catalog no longer offers. Raised out of the import, that dropped
    # every saved download after this one: the next state write no longer
    # held them.
    stale = "https://example.com/watch?v=1"
    fine = "https://example.com/watch?v=2"
    first = DownloadQueue(dq_env, AsyncMock())
    for index, url in enumerate((stale, fine), start=1):
        entry = {"_type": "video", "id": f"vid{index}", "title": f"Video {index}", "url": url, "webpage_url": url}
        await first.add_entry(entry, DownloadOptions(auto_start=False))
    first.close()

    state_file = os.path.join(dq_env.STATE_DIR, "pending.json")
    with open(state_file, encoding="utf-8") as f:
        payload = json.load(f)
    for item in payload["items"]:
        if item["key"] == stale:
            item["info"]["format"] = "retired"
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(payload, f)

    notifier = AsyncMock()
    second = DownloadQueue(dq_env, notifier)
    await second._DownloadQueue__import_pending()

    assert second.pending.exists(fine)
    assert not second.pending.exists(stale)
    restored = second.done.get(stale).info
    assert restored.status == "error"
    assert "retired" in restored.msg
    notifier.completed.assert_awaited_once()
    second.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
async def test_restored_download_applies_overrides_only_while_allowed(dq_env, allowed):
    # A saved record never passes the request check that refuses overrides,
    # so restoring it must not apply overrides the configuration disallows.
    url = "https://example.com/watch?v=1"
    dq_env.ALLOW_YTDL_OPTIONS_OVERRIDES = True
    first = DownloadQueue(dq_env, AsyncMock())
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}
    await first.add_entry(
        entry, DownloadOptions(auto_start=False, ytdl_options_overrides={"ratelimit": 1234})
    )
    assert first.pending.get(url).ytdl_opts["ratelimit"] == 1234

    dq_env.ALLOW_YTDL_OPTIONS_OVERRIDES = allowed
    second = DownloadQueue(dq_env, AsyncMock())
    await second._DownloadQueue__import_pending()

    restored = second.pending.get(url)
    assert ("ratelimit" in restored.ytdl_opts) is allowed


@pytest.mark.asyncio
async def test_folder_inside_the_state_directory_is_refused(dq_env):
    # The Docker image keeps STATE_DIR inside DOWNLOAD_DIR.
    dq_env.STATE_DIR = os.path.join(dq_env.DOWNLOAD_DIR, ".metube")
    os.makedirs(dq_env.STATE_DIR)
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}

    for folder in (".metube", ".metube/sub", "Shows/../.metube"):
        result = await dq.add_entry(entry, DownloadOptions(folder=folder, auto_start=False))
        assert result["status"] == "error", folder
        assert "state directory" in result["msg"]
    assert not os.path.exists(os.path.join(dq_env.STATE_DIR, "sub"))

    result = await dq.add_entry(entry, DownloadOptions(folder="Shows", auto_start=False))
    assert result["status"] == "ok"


@pytest.mark.asyncio
async def test_queued_download_carries_the_state_dir(dq_env):
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}
    await dq.add_entry(entry, DownloadOptions(auto_start=False))
    assert dq.pending.get(url).state_dir == dq_env.STATE_DIR


@pytest.mark.asyncio
async def test_feed_metadata_writer_is_kept_out_of_the_state_directory(dq_env):
    dq_env.YTDL_OPTIONS = {"writeinfojson": True}
    dq_env.STATE_DIR = os.path.join(dq_env.DOWNLOAD_DIR, ".metube")
    os.makedirs(dq_env.STATE_DIR)
    import ytdl as ytdl_module
    real = ytdl_module._ConfinedYoutubeDL
    seen = []

    def spy(*args, **kwargs):
        seen.append(kwargs.get("state_dir"))
        return real(*args, **kwargs)

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(ytdl_module, "_ConfinedYoutubeDL", side_effect=spy), \
         patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_PLAYLIST_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        await dq.add("https://example.com/playlist?list=PL123", DownloadOptions(auto_start=False))

    assert seen and all(s == dq_env.STATE_DIR for s in seen)


def test_download_passes_the_state_dir_to_its_writer(dq_env):
    info = DownloadInfo(
        id="vid1", title="t", url="https://example.com/v", quality="best",
        download_type="video", codec="auto", format="any", folder="",
        custom_name_prefix="", error=None, entry=None, playlist_item_limit=0,
        split_by_chapters=False, chapter_template="",
    )
    dl = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "%(title)s.%(ext)s", "%(title)s.%(ext)s",
                  "best", "any", {}, info, state_dir=dq_env.STATE_DIR)
    ydl = dl._make_youtube_dl({"quiet": True})
    assert ydl._state_dir == os.path.realpath(dq_env.STATE_DIR)


@pytest.mark.asyncio
async def test_channel_download_uses_output_template_when_channel_template_empty(dq_env):
    """Channel tabs reported as playlists must honor OUTPUT_TEMPLATE when OUTPUT_TEMPLATE_CHANNEL is empty."""
    notifier = AsyncMock()
    dq_env.OUTPUT_TEMPLATE = "%(channel)s [YT]/%(title)s.%(ext)s"
    dq_env.OUTPUT_TEMPLATE_CHANNEL = ""
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = ""

    channel_id = "UCabcd123"

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "playlist",
            "id": channel_id,
            "channel_id": channel_id,
            "channel": "Odin",
            "title": "Odin - Videos",
            "entries": [
                {
                    "id": "vid1",
                    "title": "Salvia Plath - Pondering",
                    "url": "https://example.com/watch?v=1",
                    "webpage_url": "https://example.com/watch?v=1",
                    "channel": "Odin",
                    "upload_date": "20130804",
                },
            ],
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://www.youtube.com/@odin/videos",
            DownloadOptions(auto_start=False),
        )

    assert result["status"] == "ok"
    url = "https://example.com/watch?v=1"
    assert dq.pending.exists(url)
    download = dq.pending.get(url)
    assert download.output_template.startswith("Odin [YT]/")
    assert "Odin - Videos" not in download.output_template


@pytest.mark.asyncio
async def test_playlist_download_not_treated_as_channel(dq_env):
    """Real playlists (id != channel_id) must not be promoted to channel downloads."""
    notifier = AsyncMock()
    dq_env.OUTPUT_TEMPLATE = "%(channel)s [YT]/%(title)s.%(ext)s"
    dq_env.OUTPUT_TEMPLATE_CHANNEL = ""
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "playlist",
            "id": "PLxyz789",
            "channel_id": "UCabcd123",
            "channel": "Odin",
            "title": "My Playlist",
            "entries": [
                {
                    "id": "vid1",
                    "title": "Test Video",
                    "url": "https://example.com/watch?v=1",
                    "webpage_url": "https://example.com/watch?v=1",
                },
            ],
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://www.youtube.com/playlist?list=PLxyz789",
            DownloadOptions(auto_start=False),
        )

    assert result["status"] == "ok"
    url = "https://example.com/watch?v=1"
    assert dq.pending.exists(url)
    download = dq.pending.get(url)
    assert download.output_template.startswith("My Playlist/")


def _channel_extraction(entry_id, **extra):
    """A channel yt-dlp reported as a playlist, addressed by *entry_id*."""
    return {
        "_type": "playlist",
        "id": entry_id,
        "channel_id": "UCabcd123",
        "channel": "Odin",
        "title": "Odin",
        **extra,
        "entries": [
            {
                "id": "vid1",
                "title": "Salvia Plath - Pondering",
                "url": "https://example.com/watch?v=1",
                "webpage_url": "https://example.com/watch?v=1",
                "channel": "Odin",
                "upload_date": "20130804",
            },
        ],
    }


async def _add_and_get_template(dq_env, extraction, url):
    dq_env.OUTPUT_TEMPLATE = "%(channel)s [YT]/%(title)s.%(ext)s"
    dq_env.OUTPUT_TEMPLATE_CHANNEL = ""
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"

    def fake_extract(self, _url, *_args, **_kwargs):
        return extraction

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(url, DownloadOptions(auto_start=False))
    assert result["status"] == "ok"
    return dq.pending.get("https://example.com/watch?v=1").output_template


@pytest.mark.asyncio
async def test_bare_handle_channel_url_is_treated_as_a_channel(dq_env):
    """A channel addressed as /@handle reports its id as the handle, not the
    channel id, and was falling through to OUTPUT_TEMPLATE_PLAYLIST."""
    template = await _add_and_get_template(
        dq_env,
        _channel_extraction("@odin", uploader_id="@odin"),
        "https://www.youtube.com/@odin",
    )

    assert template.startswith("Odin [YT]/")


@pytest.mark.asyncio
async def test_legacy_vanity_channel_url_is_treated_as_a_channel(dq_env):
    """A legacy /c/Name URL reports the vanity name as its id, while
    uploader_id is still the handle."""
    template = await _add_and_get_template(
        dq_env,
        _channel_extraction("Odin", uploader_id="@odin"),
        "https://www.youtube.com/c/Odin",
    )

    assert template.startswith("Odin [YT]/")


@pytest.mark.asyncio
async def test_playlist_with_owner_uploader_id_is_still_a_playlist(dq_env):
    """A real playlist carries its owner's channel_id and uploader_id, but its
    own id matches neither, so it must keep the playlist template."""
    template = await _add_and_get_template(
        dq_env,
        _channel_extraction("PLxyz789", uploader_id="@odin", title="My Playlist"),
        "https://www.youtube.com/playlist?list=PLxyz789",
    )

    assert template.startswith("My Playlist/")


@pytest.mark.asyncio
async def test_channel_without_a_tab_queues_each_tabs_videos(dq_env):
    """A bare /@handle on a channel with several tabs is a playlist whose
    entries are the tabs, each a playlist itself. Each tab used to be queued
    as one 'video' row that downloaded the whole tab, and retrying it moved
    its files to a differently named folder (#1111)."""
    dq_env.OUTPUT_TEMPLATE_CHANNEL = "%(channel)s/%(title)s.%(ext)s"
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"

    def tab(name, video_ids):
        return {
            "_type": "playlist",
            "id": "UCabcd123",
            "channel_id": "UCabcd123",
            "uploader_id": "@odin",
            "channel": "Odin",
            "title": f"Odin - {name}",
            "webpage_url": f"https://www.youtube.com/@odin/{name.lower()}",
            "entries": [
                {"_type": "url", "id": vid, "title": vid, "url": f"https://example.com/watch?v={vid}"}
                for vid in video_ids
            ],
        }

    def fake_extract(self, _url, *_args, **_kwargs):
        return {
            "_type": "playlist",
            "id": "@odin",
            "channel_id": "UCabcd123",
            "uploader_id": "@odin",
            "channel": "Odin",
            "title": "Odin",
            "entries": [tab("Videos", ["v1", "v2"]), tab("Shorts", ["s1"])],
        }

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add("https://www.youtube.com/@odin", DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    queued = sorted(url for url, _ in dq.pending.items())
    assert queued == [f"https://example.com/watch?v={vid}" for vid in ("s1", "v1", "v2")]
    for _, download in dq.pending.items():
        # Every tab files into the channel's folder, the same one a retry of
        # any single video reproduces from its stored channel context.
        assert download.output_template.startswith("Odin/")
        assert download.info.entry["channel"] == "Odin"


def _stored_urls(queue):
    with open(queue.path, encoding="utf-8") as f:
        return sorted(item["key"] for item in json.load(f)["items"])


@pytest.mark.asyncio
async def test_each_tab_of_a_channel_is_saved_before_the_next_is_begun(dq_env):
    """The items of a playlist share one state write. Around a channel's tabs
    that held back every change to the queue while each tab wrote its feed
    files, and a server killed meanwhile had saved none of the tabs before."""
    dq_env.OUTPUT_TEMPLATE_CHANNEL = "%(channel)s/%(title)s.%(ext)s"

    def tab(name, video_ids):
        return {
            "_type": "playlist", "id": "UCabcd123", "channel_id": "UCabcd123", "channel": "Odin",
            "title": f"Odin - {name}",
            "entries": [
                {"_type": "url", "id": vid, "title": vid, "url": f"https://example.com/watch?v={vid}"}
                for vid in video_ids
            ],
        }

    def fake_extract(self, _url, *_args, **_kwargs):
        return {
            "_type": "playlist", "id": "@odin", "channel_id": "UCabcd123", "channel": "Odin", "title": "Odin",
            "entries": [tab("Videos", ["v1", "v2"]), tab("Shorts", ["s1"])],
        }

    dq = DownloadQueue(dq_env, AsyncMock())
    seen = {}

    async def write_feed_metadata(self, entry, _etype, _options):
        seen[entry["title"]] = (self.pending._deferring, _stored_urls(self.pending) if os.path.exists(self.pending.path) else [])

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
            patch.object(DownloadQueue, "_DownloadQueue__write_feed_metadata", write_feed_metadata):
        result = await dq.add("https://www.youtube.com/@odin", DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    assert seen == {
        "Odin": (0, []),
        "Odin - Videos": (0, []),
        "Odin - Shorts": (0, ["https://example.com/watch?v=v1", "https://example.com/watch?v=v2"]),
    }
    assert _stored_urls(dq.pending) == [f"https://example.com/watch?v={vid}" for vid in ("s1", "v1", "v2")]


@pytest.mark.asyncio
async def test_a_stop_partway_through_the_restore_keeps_every_saved_download(dq_env):
    """While the saved downloads are being put back, memory holds fewer of
    them than the file. Closing the queues writes what a stop cut short, but
    not that."""
    urls = [f"https://example.com/watch?v={i}" for i in range(3)]
    first = DownloadQueue(dq_env, AsyncMock())
    for i, url in enumerate(urls):
        entry = {"_type": "video", "id": f"vid{i}", "title": f"Video {i}", "url": url, "webpage_url": url}
        await first.add_entry(entry, DownloadOptions(auto_start=False))
    assert _stored_urls(first.pending) == urls

    second = DownloadQueue(dq_env, AsyncMock())
    add_download = second._DownloadQueue__add_download
    stuck = asyncio.Event()

    async def add_one_then_hang(info, auto_start):
        if second.pending.exists(urls[0]):
            stuck.set()
            await asyncio.Event().wait()
        return await add_download(info, auto_start)

    with patch.object(second, "_DownloadQueue__add_download", add_one_then_hang):
        restoring = asyncio.create_task(second._DownloadQueue__import_pending())
        await stuck.wait()
        assert [url for url, _ in second.pending.items()] == urls[:1]
        # As the server stops: the queues are closed, then what is left
        # running is canceled.
        second.close()
        restoring.cancel()
        with pytest.raises(asyncio.CancelledError):
            await restoring

    assert _stored_urls(second.pending) == urls
    third = DownloadQueue(dq_env, AsyncMock())
    await third._DownloadQueue__import_pending()
    assert sorted(url for url, _ in third.pending.items()) == urls


@pytest.mark.asyncio
async def test_add_merges_global_preset_and_override_options(dq_env):
    notifier = AsyncMock()
    dq_env.YTDL_OPTIONS = {"writesubtitles": False, "cookiefile": "/tmp/global.txt"}
    dq_env.YTDL_OPTIONS_PRESETS = {
        "Preset A": {"writesubtitles": True, "proxy": "http://preset-a"},
        "Preset B": {"writesubtitles": False, "ratelimit": 1000},
    }

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid2",
            "title": "Preset Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://example.com/preset",
            DownloadOptions(
                auto_start=False,
                ytdl_options_presets=["Preset A", "Preset B"],
                ytdl_options_overrides={"proxy": "http://override", "embed_thumbnail": True},
            ),
        )

    assert result["status"] == "ok"
    queued = dq.pending.get("https://example.com/preset")
    assert queued.ytdl_opts["cookiefile"] == "/tmp/global.txt"
    assert queued.ytdl_opts["writesubtitles"] is False
    assert queued.ytdl_opts["ratelimit"] == 1000
    assert queued.ytdl_opts["proxy"] == "http://override"
    assert queued.ytdl_opts["embed_thumbnail"] is True


@pytest.mark.asyncio
async def test_add_with_video_password_sets_ytdl_opt_and_reaches_extract_info(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    captured = {}

    def fake_extract(self, extracted_url, *args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add(url, DownloadOptions(video_password="s3cret pw"))

    assert result["status"] == "ok"
    assert captured["kwargs"]["video_password"] == "s3cret pw"
    queued = dq.queue.get(url)
    assert queued.ytdl_opts["videopassword"] == "s3cret pw"


@pytest.mark.asyncio
async def test_add_without_video_password_omits_videopassword_opt(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add(url, DownloadOptions())

    assert result["status"] == "ok"
    queued = dq.queue.get(url)
    assert "videopassword" not in queued.ytdl_opts


@pytest.mark.asyncio
async def test_add_video_password_overrides_ytdl_options_overrides(dq_env):
    # The dedicated field is the only place "videopassword" gets injected, so it
    # must win over a same-named key smuggled through ytdl_options_overrides.
    notifier = AsyncMock()
    dq_env.ALLOW_YTDL_OPTIONS_OVERRIDES = True
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add(
            url,
            DownloadOptions(
                ytdl_options_overrides={"videopassword": "other"},
                video_password="s3cret pw",
            ),
        )

    assert result["status"] == "ok"
    queued = dq.queue.get(url)
    assert queued.ytdl_opts["videopassword"] == "s3cret pw"


@pytest.mark.asyncio
async def test_retry_carries_the_video_password(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    await dq.done.put(
        Download(None, None, None, None, "best", "any", {}, _failed_playlist_item(url, video_password="s3cret pw"))
    )

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    queued = dq.queue.get(url)
    assert queued.info.video_password == "s3cret pw"
    assert queued.ytdl_opts["videopassword"] == "s3cret pw"


@pytest.mark.asyncio
async def test_extract_info_preset_null_download_archive_overrides_global(dq_env):
    """Preset download_archive:null must apply during extract_info (global archive otherwise wins first)."""
    dq_env.YTDL_OPTIONS = {"download_archive": "/tmp/archive.txt"}
    dq_env.YTDL_OPTIONS_PRESETS = {"NoArchive": {"download_archive": None}}

    captured_params: list = []

    class FakeYoutubeDL:
        def __init__(self, params=None):
            captured_params.append(params)
            self.params = dict(params or {})

        def close(self):
            pass

        def extract_info(self, url, download=False):
            return {
                "_type": "video",
                "id": "vid-archive",
                "title": "Archive Test",
                "url": url,
                "webpage_url": url,
            }

    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    with patch("ytdl.yt_dlp.YoutubeDL", FakeYoutubeDL):
        result = await dq.add(
            "https://example.com/archive-test",
            DownloadOptions(auto_start=False, ytdl_options_presets=["NoArchive"]),
        )

    assert result["status"] == "ok"
    assert len(captured_params) == 1
    extract_params = captured_params[0]
    assert extract_params.get("download_archive") is None
    assert extract_params["extract_flat"] is True
    assert extract_params["noplaylist"] is True


@pytest.mark.asyncio
async def test_extract_info_metube_extract_keys_win_over_preset(dq_env):
    """MeTube's flat-extract settings must not be overridden by presets."""
    dq_env.YTDL_OPTIONS = {}
    dq_env.YTDL_OPTIONS_PRESETS = {
        "TryOverride": {"extract_flat": False, "noplaylist": False},
    }

    captured_params: list = []

    class FakeYoutubeDL:
        def __init__(self, params=None):
            captured_params.append(params)
            self.params = dict(params or {})

        def close(self):
            pass

        def extract_info(self, url, download=False):
            return {
                "_type": "video",
                "id": "vid-flat",
                "title": "Flat Test",
                "url": url,
                "webpage_url": url,
            }

    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    with patch("ytdl.yt_dlp.YoutubeDL", FakeYoutubeDL):
        result = await dq.add(
            "https://example.com/flat-test",
            DownloadOptions(auto_start=False, ytdl_options_presets=["TryOverride"]),
        )

    assert result["status"] == "ok"
    assert captured_params[0]["extract_flat"] is True
    assert captured_params[0]["noplaylist"] is True


# The two tests below construct a real YoutubeDL and stub only the network
# call: what they check is what YoutubeDL's constructor does to the params it
# is given, which no fake can show. It fills its own default templates into
# the outtmpl dict in place, so params sharing that dict with YTDL_OPTIONS or a
# preset rewrote the config, and from the first extraction on yt-dlp's
# "%(title)s [%(id)s].%(ext)s" beat OUTPUT_TEMPLATE in every download.


@pytest.mark.asyncio
async def test_extraction_leaves_the_configured_outtmpl_alone(dq_env):
    dq_env.YTDL_OPTIONS = {"outtmpl": {"thumbnail": "thumbs/%(title)s.%(ext)s"}}
    dq_env.YTDL_OPTIONS_PRESETS = {"Covers": {"outtmpl": {"pl_thumbnail": "covers/%(title)s.%(ext)s"}}}
    configured = copy.deepcopy((dq_env.YTDL_OPTIONS, dq_env.YTDL_OPTIONS_PRESETS))

    def extract_info(self, url, download=False):
        return {"_type": "video", "id": url[-1], "title": "Clip", "url": url, "webpage_url": url}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        for url in ("https://example.com/watch?v=1", "https://example.com/watch?v=2"):
            result = await dq.add(url, DownloadOptions(auto_start=False, ytdl_options_presets=["Covers"]))
            assert result["status"] == "ok"

    assert (dq_env.YTDL_OPTIONS, dq_env.YTDL_OPTIONS_PRESETS) == configured
    # The preset's outtmpl replaces the global one, as any preset key does, and
    # nothing of yt-dlp's crept in, so the download's own merge still puts
    # OUTPUT_TEMPLATE in as the default template.
    assert dq.pending.get("https://example.com/watch?v=2").ytdl_opts["outtmpl"] == {
        "pl_thumbnail": "covers/%(title)s.%(ext)s",
    }


def test_subscription_scan_leaves_the_configured_outtmpl_alone(dq_env):
    dq_env.YTDL_OPTIONS = {"outtmpl": {"thumbnail": "thumbs/%(title)s.%(ext)s"}}
    extra_opts = {"outtmpl": {"pl_thumbnail": "covers/%(title)s.%(ext)s"}}
    configured = copy.deepcopy((dq_env.YTDL_OPTIONS, extra_opts))

    yt_dlp.YoutubeDL(subscriptions._build_ydl_params(dq_env, extra_opts=extra_opts))

    assert (dq_env.YTDL_OPTIONS, extra_opts) == configured


def _feed_extract(feed):
    """Patch for __extract_info that returns a playlist/channel feed dict."""

    def fake_extract(self, url, *_args, **_kwargs):
        return copy.deepcopy(feed)

    return fake_extract


_CHANNEL_FEED = {
    "_type": "playlist",
    "id": "UC123",
    "title": "Vanessa - Videos",
    "channel": "Vanessa",
    "channel_id": "UC123",
    "uploader": "Vanessa",
    "extractor": "youtube:tab",
    "extractor_key": "YoutubeTab",
    "webpage_url": "https://example.com/@vanessa/videos",
    "entries": [
        {"id": "v1", "title": "One", "url": "https://example.com/v1",
         "webpage_url": "https://example.com/v1", "_type": "url"},
    ],
}

_PLAYLIST_FEED = {
    "_type": "playlist",
    "id": "PL123",
    "title": "My Playlist",
    "extractor": "generic",
    "extractor_key": "Generic",
    "webpage_url": "https://example.com/playlist?list=PL123",
    "entries": [
        {"id": "v1", "title": "One", "url": "https://example.com/v1",
         "webpage_url": "https://example.com/v1", "_type": "url"},
    ],
}


@pytest.mark.parametrize("feed, option, template, expected, resolved", [
    (_CHANNEL_FEED, "OUTPUT_TEMPLATE_CHANNEL", "%(channel)s/%(title)s.%(ext)s",
     "Vanessa/%(upload_date)s %(title)s.%(ext)s", "Vanessa/20240102 One.mp4"),
    (_PLAYLIST_FEED, "OUTPUT_TEMPLATE_PLAYLIST", "%(playlist_title)s/%(title)s.%(ext)s",
     "My Playlist/%(upload_date)s %(title)s.%(ext)s", "My Playlist/20240102 One.mp4"),
])
@pytest.mark.asyncio
async def test_custom_name_prefix_applies_to_feed_downloads(dq_env, feed, option, template, expected, resolved):
    """Issue #1118: picking the feed template replaced the prefixed one."""
    setattr(dq_env, option, template)

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(feed)):
        result = await dq.add(
            feed["webpage_url"],
            DownloadOptions(custom_name_prefix="%(upload_date)s ", auto_start=False),
        )

    assert result["status"] == "ok"
    download = dq.pending.get("https://example.com/v1")
    assert download.output_template == expected
    with yt_dlp.YoutubeDL({'quiet': True}) as ydl:
        resolved_filename = ydl.evaluate_outtmpl(
            download.output_template,
            {**download.info.entry, "upload_date": "20240102", "ext": "mp4"},
        )
    assert resolved_filename == resolved


def test_custom_name_prefix_applies_to_chapter_files(dq_env):
    info = DownloadInfo(
        id="v1", title="One", url="https://example.com/v1", quality="best",
        download_type="video", codec="auto", format="any", folder="",
        custom_name_prefix="%(upload_date)s ", error=None, entry=None,
        playlist_item_limit=0, split_by_chapters=True,
        chapter_template="%(title)s - %(section_number)02d - %(section_title)s.%(ext)s",
    )
    download = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "%(title)s.%(ext)s",
                        "%(title)s.%(ext)s", "best", "any", {}, info)
    download.status_queue = MagicMock()
    captured = {}

    class FakeYDL:
        def download(self, urls):
            return 0

    def fake_make(self, params):
        captured.update(params)
        return FakeYDL()

    with patch.object(Download, "_make_youtube_dl", fake_make), \
         patch("ytdl.install_socket_guard"), \
         patch("ytdl.os.setpgrp", create=True), \
         patch("ytdl.signal.set_wakeup_fd"), \
         patch("ytdl.signal.signal"):
        download._download()

    assert captured["outtmpl"]["chapter"] == (
        "%(upload_date)s %(title)s - %(section_number)02d - %(section_title)s.%(ext)s"
    )


def _written_files(root):
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            found.append(os.path.relpath(os.path.join(dirpath, f), root))
    return sorted(found)


@pytest.mark.asyncio
async def test_channel_feed_metadata_lands_beside_its_items(dq_env):
    """Issues #660/#1040: the feed-level .info.json follows the same template
    the items use, so it sits in the channel's own folder rather than in
    DOWNLOAD_DIR under yt-dlp's pl_* default name."""
    dq_env.YTDL_OPTIONS = {"writeinfojson": True}
    dq_env.OUTPUT_TEMPLATE_CHANNEL = "%(channel)s/%(title)s.%(ext)s"

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_CHANNEL_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add(
            "https://example.com/@vanessa/videos",
            DownloadOptions(auto_start=False),
        )

    assert result["status"] == "ok"
    assert _written_files(dq_env.DOWNLOAD_DIR) == [
        os.path.join("Vanessa", "Vanessa - Videos.info.json")
    ]


@pytest.mark.asyncio
async def test_playlist_feed_metadata_uses_the_playlist_template(dq_env):
    dq_env.YTDL_OPTIONS = {"writeinfojson": True}
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_PLAYLIST_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        await dq.add("https://example.com/playlist?list=PL123", DownloadOptions(auto_start=False))

    assert _written_files(dq_env.DOWNLOAD_DIR) == [
        os.path.join("My Playlist", "My Playlist.info.json")
    ]


@pytest.mark.asyncio
async def test_feed_metadata_honours_custom_folder(dq_env):
    dq_env.YTDL_OPTIONS = {"writeinfojson": True}
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_PLAYLIST_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        await dq.add(
            "https://example.com/playlist?list=PL123",
            DownloadOptions(folder="Music", auto_start=False),
        )

    assert _written_files(dq_env.DOWNLOAD_DIR) == [
        os.path.join("Music", "My Playlist", "My Playlist.info.json")
    ]


@pytest.mark.asyncio
async def test_no_feed_metadata_without_writeinfojson(dq_env):
    """Nothing new appears for users who never asked for these files."""
    dq_env.YTDL_OPTIONS = {}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_PLAYLIST_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        await dq.add("https://example.com/playlist?list=PL123", DownloadOptions(auto_start=False))

    assert _written_files(dq_env.DOWNLOAD_DIR) == []


@pytest.mark.asyncio
async def test_feed_metadata_can_be_turned_off_by_the_user(dq_env):
    dq_env.YTDL_OPTIONS = {"writeinfojson": True, "allow_playlist_files": False}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_PLAYLIST_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        await dq.add("https://example.com/playlist?list=PL123", DownloadOptions(auto_start=False))

    assert _written_files(dq_env.DOWNLOAD_DIR) == []


@pytest.mark.asyncio
async def test_feed_metadata_failure_does_not_fail_the_add(dq_env):
    dq_env.YTDL_OPTIONS = {"writeinfojson": True}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_PLAYLIST_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()), \
         patch.object(
             DownloadQueue, "_DownloadQueue__write_feed_metadata_sync",
             side_effect=OSError("read-only filesystem"),
         ):
        result = await dq.add(
            "https://example.com/playlist?list=PL123",
            DownloadOptions(auto_start=False),
        )

    assert result["status"] == "ok"
    assert dq.pending.exists("https://example.com/v1")


@pytest.mark.asyncio
@pytest.mark.parametrize("feed, field", [(_PLAYLIST_FEED, "title"), (_CHANNEL_FEED, "channel")])
async def test_feed_metadata_cannot_escape_the_download_directory(dq_env, feed, field):
    """A feed title of exactly '..' survives yt-dlp's field sanitiser, and the
    default templates put a literal '/' after it."""
    dq_env.YTDL_OPTIONS = {"writeinfojson": True}
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"
    dq_env.OUTPUT_TEMPLATE_CHANNEL = "%(channel)s/%(title)s.%(ext)s"
    hostile = {**feed, field: ".."}
    parent = os.path.dirname(dq_env.DOWNLOAD_DIR)

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(hostile)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add(hostile["webpage_url"], DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    assert [f for f in _written_files(parent) if f.endswith(".info.json")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("feed, field", [(_PLAYLIST_FEED, "title"), (_CHANNEL_FEED, "channel")])
async def test_a_feed_title_cannot_point_its_items_outside_the_download_directory(dq_env, feed, field):
    """The feed's title becomes the folder in each item's output template. It
    comes from the site, so it is cleaned on the way in. The write guard would
    still refuse such a download when it ran, but nothing checked that the
    title was cleaned, and so that the item is queued with a folder it can be
    downloaded into."""
    dq_env.OUTPUT_TEMPLATE_PLAYLIST = "%(playlist_title)s/%(title)s.%(ext)s"
    dq_env.OUTPUT_TEMPLATE_CHANNEL = "%(channel)s/%(title)s.%(ext)s"
    hostile = {**feed, field: ".."}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(hostile)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add(hostile["webpage_url"], DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    downloads = [download for _key, download in dq.pending.items()]
    assert downloads
    base = os.path.realpath(dq_env.DOWNLOAD_DIR)
    for download in downloads:
        folder = os.path.realpath(os.path.join(base, os.path.dirname(download.output_template)))
        assert folder != base, download.output_template
        assert os.path.commonpath([base, folder]) == base, download.output_template


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect", [False, True])
async def test_feed_thumbnail_cannot_reach_internal_hosts(dq_env, redirect):
    """The feed-metadata pass runs in the main process and saves the thumbnail
    it fetches where /download serves it, so the feed's thumbnail URL — or a
    redirect from it — must not reach an internal service."""
    import http.server
    import threading

    hits: list = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/secret")
                self.end_headers()
                return
            body = b"internal response"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        feed = {**_PLAYLIST_FEED, "thumbnail": base + ("/redirect" if redirect else "/secret")}
        dq_env.YTDL_OPTIONS = {"writeinfojson": True, "writethumbnail": True}

        dq = DownloadQueue(dq_env, AsyncMock())
        with patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(feed)), \
             patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
            result = await dq.add(feed["webpage_url"], DownloadOptions(auto_start=False))
    finally:
        server.shutdown()
        server.server_close()

    assert result["status"] == "ok"
    assert hits == []
    # The refused thumbnail is a warning: the rest of the metadata still lands.
    assert _written_files(dq_env.DOWNLOAD_DIR) == ["My Playlist.info.json"]


def _serve_redirect_to_internal(hits):
    """A loopback server whose /start redirects to /secret on itself."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/secret")
                self.end_headers()
                return
            body = b"<html><head><title>internal admin</title></head></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.asyncio
async def test_extraction_cannot_reach_internal_hosts(dq_env):
    """The metadata pass runs in the main process, outside the download
    subprocess's guard. A submitted URL that passed validate_url (here: as if it
    were a public host that redirects inward, or a rebinding name) must still not
    connect to an internal address, and the error must not say what answered."""
    hits: list = []
    server = _serve_redirect_to_internal(hits)
    try:
        url = f"http://127.0.0.1:{server.server_port}/start"
        dq = DownloadQueue(dq_env, AsyncMock())
        with patch("ytdl.validate_url", return_value=None):
            result = await dq.add(url, DownloadOptions(auto_start=False))
    finally:
        server.shutdown()
        server.server_close()

    assert hits == []
    assert result["status"] == "error"
    assert "internal admin" not in json.dumps(result)


@pytest.mark.asyncio
async def test_extraction_reaches_internal_hosts_when_private_addresses_allowed(dq_env):
    """ALLOW_PRIVATE_ADDRESSES still lets extraction reach the LAN."""
    dq_env.ALLOW_PRIVATE_ADDRESSES = True
    hits: list = []
    server = _serve_redirect_to_internal(hits)
    try:
        url = f"http://127.0.0.1:{server.server_port}/start"
        dq = DownloadQueue(dq_env, AsyncMock())
        await dq.add(url, DownloadOptions(auto_start=False))
    finally:
        server.shutdown()
        server.server_close()

    assert hits[:2] == ["/start", "/secret"]


@pytest.mark.asyncio
async def test_extraction_pass_never_writes_feed_metadata(dq_env):
    """The classification pass must not produce files: it runs before the add is
    known to succeed, and yt-dlp writes playlist files regardless of `download`."""
    dq_env.YTDL_OPTIONS = {"writeinfojson": True, "allow_playlist_files": True}
    captured: list = []

    class FakeYoutubeDL:
        def __init__(self, params=None):
            captured.append(params)
            self.params = dict(params or {})

        def close(self):
            pass

        def extract_info(self, url, download=False):
            return {"_type": "video", "id": "v", "title": "V", "url": url, "webpage_url": url}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch("ytdl.yt_dlp.YoutubeDL", FakeYoutubeDL):
        await dq.add("https://example.com/watch?v=1", DownloadOptions(auto_start=False))

    assert captured[0]["allow_playlist_files"] is False


@pytest.mark.asyncio
async def test_add_sets_clip_bounds_on_download_info(dq_env):
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://example.com/clip",
            DownloadOptions(auto_start=False, clip_start=10.0, clip_end=99.5),
        )

    assert result["status"] == "ok"
    download = dq.pending.get("https://example.com/clip")
    assert download.info.clip_start == 10.0
    assert download.info.clip_end == 99.5


@pytest.fixture
def probes_by_hand():
    """For a test that calls the probe of a scheduled stream itself.

    The queue's monitor probes a newly scheduled stream at once, in a task of
    its own, so the stream was probed twice at the same time and the test
    passed only while its own lookup happened to end first.
    """
    with patch.object(DownloadQueue, "_start_live_monitor"):
        yield


def _upcoming_entry(url: str, *, release_timestamp: float | None = None) -> dict:
    return {
        "_type": "video",
        "id": "live1",
        "title": "Upcoming Stream",
        "url": url,
        "webpage_url": url,
        "live_status": "is_upcoming",
        "release_timestamp": release_timestamp if release_timestamp is not None else time.time() + 3600,
    }


@pytest.mark.asyncio
async def test_add_upcoming_stream_scheduled_without_starting(dq_env):
    notifier = AsyncMock()
    url = "https://example.com/live-upcoming"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        result = await dq.add_entry(_upcoming_entry(url), DownloadOptions())

    assert result["status"] == "ok"
    assert dq.queue.exists(url)
    download = dq.queue.get(url)
    assert download.info.status == "scheduled"
    assert download.info.live_status == "is_upcoming"
    assert download.info.live_release_timestamp is not None
    start_mock.assert_not_called()
    assert url in dq._scheduled_probe_at
    # The "scheduled to start at ..." message must include a UTC offset
    # (a naive datetime's %z would render as an empty string here).
    assert re.search(r"[+-]\d{4}$", download.info.error)


@pytest.mark.asyncio
async def test_add_upcoming_stream_without_start_time_is_scheduled(dq_env):
    # yt-dlp reports the key with None when the start time isn't known.
    url = "https://example.com/live-upcoming"
    entry = {**_upcoming_entry(url), "release_timestamp": None}

    dq = DownloadQueue(dq_env, AsyncMock())
    result = await dq.add_entry(entry, DownloadOptions())

    assert result["status"] == "ok"
    assert dq.queue.get(url).info.status == "scheduled"
    assert url in dq._scheduled_probe_at


@pytest.mark.asyncio
async def test_probe_scheduled_starts_when_live(dq_env, probes_by_hand):
    notifier = AsyncMock()
    url = "https://example.com/live-upcoming"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())

    download = dq.queue.get(url)

    def fake_probe_extract(self, probe_url, ytdl_options_presets=None, ytdl_options_overrides=None, video_password=None):
        assert probe_url == url
        return {
            "_type": "video",
            "id": "live1",
            "title": "Live Now",
            "url": url,
            "webpage_url": url,
            "live_status": "is_live",
            "formats": [{"format_id": "22"}],
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_probe_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert download.info.live_status == "is_live"
    assert download.info.status == "queued"
    start_mock.assert_called_once_with(download)


@pytest.mark.asyncio
async def test_probe_scheduled_download_passes_video_password(dq_env, probes_by_hand):
    # A password-protected upcoming stream must keep re-authenticating on every
    # scheduled probe, not just on the initial add. add_entry() deliberately
    # doesn't accept video_password (subscriptions are out of scope for it), so
    # build the DownloadInfo directly, the same way _failed_playlist_item does.
    notifier = AsyncMock()
    url = "https://example.com/live-upcoming-pw"
    dq = DownloadQueue(dq_env, notifier)

    info = DownloadInfo(
        id="live1",
        title="Live Now (Upcoming)",
        url=url,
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
        live_status="is_upcoming",
        video_password="s3cret pw",
    )
    info.status = "scheduled"
    download = Download(None, None, None, None, "best", "any", {}, info)

    captured = {}

    def fake_probe_extract(self, probe_url, ytdl_options_presets=None, ytdl_options_overrides=None, video_password=None):
        captured["video_password"] = video_password
        return {
            "_type": "video",
            "id": "live1",
            "title": "Live Now",
            "url": url,
            "webpage_url": url,
            "live_status": "is_live",
            "formats": [{"format_id": "22"}],
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_probe_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        await dq._probe_scheduled_download(download)

    assert captured["video_password"] == "s3cret pw"


@pytest.mark.asyncio
async def test_import_scheduled_re_registers_monitor(dq_env):
    notifier = AsyncMock()
    url = "https://example.com/live-restart"
    release = time.time() + 7200

    info = DownloadInfo(
        id="live1",
        title="Upcoming Stream",
        url=url,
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
        live_status="is_upcoming",
        live_release_timestamp=release,
    )
    info.status = "scheduled"

    dq = DownloadQueue(dq_env, notifier)
    start_mock = AsyncMock()
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq._DownloadQueue__add_download(info, True)

    assert dq.queue.exists(url)
    assert dq.queue.get(url).info.status == "scheduled"
    assert url in dq._scheduled_probe_at
    start_mock.assert_not_called()


@pytest.mark.asyncio
async def test_probe_transient_error_retries_without_failing(dq_env, probes_by_hand):
    """A single probe failure must not abandon the scheduled stream."""
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-transient"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)

    def boom(self, *args, **kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError("temporary network glitch")

    before = time.time()
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        await dq._probe_scheduled_download(download)

    # Still scheduled, still monitored, probe rescheduled into the future.
    assert download.info.status == "scheduled"
    assert url in dq._scheduled_probe_at
    assert dq._scheduled_probe_at[url] >= before
    assert dq._scheduled_probe_failures[url] == 1
    notifier.completed.assert_not_called()


@pytest.mark.asyncio
async def test_probe_gives_up_after_max_failures(dq_env, probes_by_hand):
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-dead"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)

    def boom(self, *args, **kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError("stream was deleted")

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        for _ in range(ytdl._LIVE_PROBE_MAX_FAILURES):
            await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert not dq.queue.exists(url)
    assert dq.done.exists(url)
    assert download.info.status == "error"
    notifier.completed.assert_awaited()


@pytest.mark.asyncio
async def test_probe_that_returns_nothing_counts_as_a_failure(dq_env, probes_by_hand):
    # With ignoreerrors in YTDL_OPTIONS, yt-dlp reports a failed extraction by
    # returning None rather than raising. That was read as a successful probe,
    # which then crashed on the missing result: the failure was never counted,
    # so a stream that was gone was probed every minute for good.
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-gone"
    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", AsyncMock()):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", lambda self, *a, **k: None):
        await dq._probe_scheduled_download(download)
        assert download.info.status == "scheduled"
        assert dq._scheduled_probe_failures[url] == 1
        assert dq._scheduled_probe_at[url] > time.time()

        for _ in range(ytdl._LIVE_PROBE_MAX_FAILURES - 1):
            await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert not dq.queue.exists(url)
    assert dq.done.exists(url)
    assert download.info.status == "error"
    assert download.info.msg
    notifier.completed.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_recovers_after_transient_then_starts(dq_env, probes_by_hand):
    """A transient failure followed by a successful live probe should start the download."""
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-recover"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)
    # The scheduling placeholder error is set on add.
    assert download.info.error

    def boom(self, *args, **kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError("temporary glitch")

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        await dq._probe_scheduled_download(download)
    assert dq._scheduled_probe_failures[url] == 1

    def live_now(self, *args, **kwargs):
        return {
            "_type": "video", "id": "live1", "title": "Live Now",
            "url": url, "webpage_url": url, "live_status": "is_live",
            "formats": [{"format_id": "22"}],
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", live_now), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert url not in dq._scheduled_probe_failures
    assert download.info.status == "queued"
    # Placeholder error/msg cleared now that a real download is starting.
    assert download.info.error is None
    assert download.info.msg is None
    start_mock.assert_called_once_with(download)


@pytest.mark.asyncio
async def test_probe_canceled_mid_flight_live_does_not_restart_or_notify(dq_env, probes_by_hand):
    """A probe returning is_live after cancel must not resurrect or start the download."""
    notifier = AsyncMock()
    url = "https://example.com/live-cancel-live"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)
    original_error = download.info.error

    async def cancel_during_probe(fn):
        await dq.cancel([url])
        return {
            "_type": "video",
            "id": "live1",
            "title": "Live Now",
            "url": url,
            "webpage_url": url,
            "live_status": "is_live",
        }

    with patch("ytdl.bg_tasks.in_thread", side_effect=cancel_during_probe), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert url not in dq._scheduled_probe_failures
    assert not dq.queue.exists(url)
    assert download.info.status == "scheduled"
    assert download.info.error == original_error
    notifier.updated.assert_not_called()
    start_mock.assert_not_called()


@pytest.mark.asyncio
async def test_probe_canceled_mid_flight_upcoming_does_not_reregister(dq_env, probes_by_hand):
    """A probe returning is_upcoming after cancel must not re-schedule polling."""
    notifier = AsyncMock()
    url = "https://example.com/live-cancel-upcoming"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)

    async def cancel_during_probe(fn):
        await dq.cancel([url])
        return {
            "_type": "video",
            "id": "live1",
            "title": "Still Upcoming",
            "url": url,
            "webpage_url": url,
            "live_status": "is_upcoming",
            "release_timestamp": time.time() + 3600,
        }

    with patch("ytdl.bg_tasks.in_thread", side_effect=cancel_during_probe):
        await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert url not in dq._scheduled_probe_failures
    assert not dq.queue.exists(url)
    notifier.updated.assert_not_called()


@pytest.mark.asyncio
async def test_probe_canceled_mid_flight_failure_does_not_fail_or_reregister(dq_env, probes_by_hand):
    """A probe failing after cancel must neither re-register polling nor move the row to done."""
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-cancel-fail"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)
    # Put the failure count one step below giving up to cover the done.put branch too.
    dq._scheduled_probe_failures[url] = ytdl._LIVE_PROBE_MAX_FAILURES - 1

    async def cancel_and_fail(fn):
        await dq.cancel([url])
        raise ytdl.yt_dlp.utils.YoutubeDLError("stream unavailable")

    with patch("ytdl.bg_tasks.in_thread", side_effect=cancel_and_fail):
        await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert url not in dq._scheduled_probe_failures
    assert not dq.queue.exists(url)
    assert not dq.done.exists(url)
    assert download.info.status == "scheduled"
    notifier.completed.assert_not_called()


@pytest.mark.asyncio
async def test_probe_force_started_mid_flight_does_not_double_start(dq_env, probes_by_hand):
    """A probe returning is_live after manual start must not spawn a second download task."""
    notifier = AsyncMock()
    url = "https://example.com/live-force-start"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
        download = dq.queue.get(url)

        async def force_start_during_probe(fn):
            await dq.start_pending([url])
            return {
                "_type": "video",
                "id": "live1",
                "title": "Live Now",
                "url": url,
                "webpage_url": url,
                "live_status": "is_live",
            }

        with patch("ytdl.bg_tasks.in_thread", side_effect=force_start_during_probe):
            await dq._probe_scheduled_download(download)
        await asyncio.sleep(0)

    assert url not in dq._scheduled_probe_at
    assert download.info.status == "queued"
    notifier.updated.assert_not_called()
    start_mock.assert_called_once_with(download)


@pytest.mark.asyncio
async def test_probe_canceled_and_readded_mid_flight_keeps_replacement_monitor(dq_env, probes_by_hand):
    """A stale probe from a canceled stream must not unregister a re-added stream for the same URL."""
    notifier = AsyncMock()
    url = "https://example.com/live-readd"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
        old_download = dq.queue.get(url)

        async def cancel_and_readd(fn):
            await dq.cancel([url])
            await dq.add_entry(_upcoming_entry(url), DownloadOptions())
            return {
                "_type": "video",
                "id": "live1",
                "title": "Live Now",
                "url": url,
                "webpage_url": url,
                "live_status": "is_live",
            }

        with patch("ytdl.bg_tasks.in_thread", side_effect=cancel_and_readd):
            await dq._probe_scheduled_download(old_download)

    new_download = dq.queue.get(url)
    assert new_download is not old_download
    assert url in dq._scheduled_probe_at
    assert new_download.info.status == "scheduled"
    notifier.updated.assert_not_called()
    start_mock.assert_not_called()


def test_seconds_until_next_probe_none_when_empty(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    assert dq._seconds_until_next_probe() is None


def test_calc_download_path_allows_subfolder(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    path, err = dq._DownloadQueue__calc_download_path("video", "sub/dir")
    assert err is None
    assert os.path.realpath(path) == os.path.join(os.path.realpath(dq_env.DOWNLOAD_DIR), "sub", "dir")


def test_calc_download_path_rejects_sibling_prefix_escape(dq_env):
    """A folder resolving to a sibling sharing a name prefix must be rejected.

    Regression test: ``startswith`` would have accepted ``../downloads-secret``
    when the base directory is ``.../downloads``.
    """
    notifier = AsyncMock()
    base = os.path.realpath(dq_env.DOWNLOAD_DIR)
    sibling = base + "-secret"
    os.makedirs(sibling, exist_ok=True)
    dq = DownloadQueue(dq_env, notifier)
    escape_folder = os.path.join("..", os.path.basename(sibling), "x")
    path, err = dq._DownloadQueue__calc_download_path("video", escape_folder)
    assert path is None
    assert err is not None and err["status"] == "error"


def test_calc_download_path_rejects_parent_escape(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    path, err = dq._DownloadQueue__calc_download_path("video", "../../etc")
    assert path is None
    assert err is not None and err["status"] == "error"


def test_download_info_to_public_dict_excludes_server_only_fields():
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry={"id": "vid1", "huge": "x" * 100000},
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
    )
    info.subtitle_files = [{"filename": "a.srt", "size": 10}]
    public = info.to_public_dict()
    assert "entry" not in public
    assert "subtitle_files" not in public
    # Client-facing fields are still present.
    assert public["url"] == "https://example.com/watch?v=1"
    assert public["title"] == "Test Video"
    assert public["status"] == "pending"


def test_download_info_to_public_dict_excludes_video_password():
    # video_password is a secret: it must never reach the browser, whether via
    # Socket.IO broadcasts or the /history endpoint.
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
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
        video_password="s3cret pw",
    )
    public = info.to_public_dict()
    assert "video_password" not in public
    # Catch it leaking under any other key too, not just "video_password".
    assert "s3cret pw" not in json.dumps(public, default=str)


def test_download_info_to_record_excludes_video_password():
    # video_password must never be persisted to disk in plaintext.
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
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
        video_password="s3cret pw",
    )
    record = _download_info_to_record(info, include_entry=True)
    assert "video_password" not in record
    # Catch it leaking under any other key too, not just "video_password".
    assert "s3cret pw" not in json.dumps(record, default=str)


def test_download_info_from_record_defaults_video_password_to_none():
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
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
        video_password="s3cret pw",
    )
    record = _download_info_to_record(info, include_entry=True)
    restored = _download_info_from_record(record)
    assert restored.video_password is None


def _make_download(dq_env, *, download_type="video", status="downloading", filename=None):
    info = DownloadInfo(
        id="id1",
        title="t",
        url="http://example.com/v",
        quality="best",
        download_type=download_type,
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
    info.status = status
    info.filename = filename
    info.size = 123 if filename else None
    return Download(
        dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "%(title)s.%(ext)s", "%(title)s.%(ext)s", "best", "any", {}, info
    )


def test_download_close_releases_status_queue(dq_env):
    download = _make_download(dq_env)
    status_queue = MagicMock()
    proc = MagicMock()
    download.status_queue = status_queue
    download.proc = proc

    download.close()

    proc.close.assert_called_once()
    assert download.status_queue is None


def test_download_close_releases_status_queue_without_process(dq_env):
    download = _make_download(dq_env)
    download.status_queue = MagicMock()

    download.close()

    assert download.status_queue is None


def test_download_close_releases_status_queue_when_process_close_fails(dq_env):
    download = _make_download(dq_env)
    download.status_queue = MagicMock()
    download.proc = MagicMock()
    download.proc.close.side_effect = RuntimeError('close failed')

    with pytest.raises(RuntimeError, match='close failed'):
        download.close()

    assert download.status_queue is None


@pytest.mark.asyncio
async def test_post_download_cleanup_clears_filename_on_error(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    download = _make_download(dq_env, status="downloading", filename="../tmp/partial.mp4")
    await dq.queue.put(download)

    await dq._post_download_cleanup(download)

    assert download.info.status == "error"
    assert download.info.filename is None
    assert download.info.size is None


@pytest.mark.asyncio
async def test_post_download_cleanup_keeps_captured_subtitles_on_error(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    download = _make_download(dq_env, download_type="captions", status="downloading", filename="en.srt")
    download.info.subtitle_files = [{"filename": "en.srt", "size": 42}]
    await dq.queue.put(download)

    await dq._post_download_cleanup(download)

    assert download.info.status == "error"
    assert download.info.filename == "en.srt"


@pytest.mark.asyncio
async def test_clear_skips_deletion_outside_download_directory(dq_env):
    notifier = AsyncMock()
    dq_env.DELETE_FILE_ON_TRASHCAN = 'true'
    dq = DownloadQueue(dq_env, notifier)

    outside_dir = tempfile.mkdtemp()
    outside_file = os.path.join(outside_dir, "outside.txt")
    with open(outside_file, "w") as f:
        f.write("do not delete me")

    # A crafted/legacy relative filename that escapes DOWNLOAD_DIR via '..'.
    escaping_filename = os.path.relpath(outside_file, dq_env.DOWNLOAD_DIR)
    download = _make_download(dq_env, status="finished", filename=escaping_filename)
    await dq.done.put(download)

    await dq.clear([download.info.url])

    assert os.path.exists(outside_file)
    assert not dq.done.exists(download.info.url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, delete_files, expect_deleted",
    [
        ("false", False, False),
        ("false", True, False),
        ("true", False, True),
        ("true", True, True),
        ("ask", False, False),
        ("ask", True, True),
    ],
)
async def test_clear_respects_mode_and_delete_files_flag(dq_env, mode, delete_files, expect_deleted):
    notifier = AsyncMock()
    dq_env.DELETE_FILE_ON_TRASHCAN = mode
    dq = DownloadQueue(dq_env, notifier)

    filename = "keepme.mp4"
    file_path = os.path.join(dq_env.DOWNLOAD_DIR, filename)
    with open(file_path, "w") as f:
        f.write("data")

    download = _make_download(dq_env, status="finished", filename=filename)
    await dq.done.put(download)

    await dq.clear([download.info.url], delete_files=delete_files)

    assert os.path.exists(file_path) != expect_deleted
    assert not dq.done.exists(download.info.url)


@pytest.mark.asyncio
async def test_clear_in_ask_mode_without_delete_files_kwarg_keeps_file(dq_env):
    """Auto-clear and retry call clear() with no kwarg; in 'ask' mode there's
    nobody to ask, so the default must keep the file."""
    notifier = AsyncMock()
    dq_env.DELETE_FILE_ON_TRASHCAN = 'ask'
    dq = DownloadQueue(dq_env, notifier)

    filename = "keepme-auto.mp4"
    file_path = os.path.join(dq_env.DOWNLOAD_DIR, filename)
    with open(file_path, "w") as f:
        f.write("data")

    download = _make_download(dq_env, status="finished", filename=filename)
    await dq.done.put(download)

    await dq.clear([download.info.url])

    assert os.path.exists(file_path)
    assert not dq.done.exists(download.info.url)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["extraction", "url_guard"])
async def test_add_failure_record_keeps_the_options_retry_needs(dq_env, failure):
    # The failed row is what Retry re-submits; it used to be built without
    # these three, so a retry after a transient error silently dropped
    # SponsorBlock, wrote a cover the user turned off, and lost the password.
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1" if failure == "extraction" else "http://127.0.0.1/x"

    def boom(self, *_args, **_kwargs):
        raise yt_dlp.utils.DownloadError("transient")

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        res = await dq.add(
            url,
            DownloadOptions(
                download_type="audio",
                format="mp3",
                folder=None,
                sponsorblock=True,
                audio_tags="none",
                video_password="pw",
            ),
        )

    assert res["status"] == "error"
    info = dq.done.get(url).info
    assert info.sponsorblock is True
    assert info.audio_tags == "none"
    assert info.video_password == "pw"


@pytest.mark.asyncio
async def test_download_that_fails_to_start_becomes_a_failed_row(dq_env):
    # A start failure used to escape __start_download before the cleanup ran,
    # leaving the row at 'preparing' in the queue forever.
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    info = DownloadInfo(
        id="vid1", title="Test Video", url=url, quality="best", download_type="video",
        codec="auto", format="any", folder="", custom_name_prefix="", error=None, entry=None,
        playlist_item_limit=0, split_by_chapters=False, chapter_template="",
    )
    download = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "%(title)s.%(ext)s",
                        "%(title)s.%(ext)s", "best", "any", {}, info)
    await dq.queue.put(download)

    with patch.object(Download, "start", new=AsyncMock(side_effect=OSError("Resource temporarily unavailable"))):
        await dq._DownloadQueue__start_download(download)

    assert not dq.queue.exists(url)
    failed = dq.done.get(url).info
    assert failed.status == "error"
    assert "Resource temporarily unavailable" in failed.msg


@pytest.mark.asyncio
async def test_a_worker_left_running_by_a_failed_start_is_stopped(dq_env):
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"
    info = DownloadInfo(
        id="vid1", title="Test Video", url=url, quality="best", download_type="video",
        codec="auto", format="any", folder="", custom_name_prefix="", error=None, entry=None,
        playlist_item_limit=0, split_by_chapters=False, chapter_template="",
    )
    download = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "%(title)s.%(ext)s",
                        "%(title)s.%(ext)s", "best", "any", {}, info)
    await dq.queue.put(download)

    with patch.object(Download, "start", new=AsyncMock(side_effect=RuntimeError("notify failed"))), \
            patch.object(Download, "_kill_if_alive") as kill:
        await dq._DownloadQueue__start_download(download)

    kill.assert_called_once()
    assert dq.done.get(url).info.status == "error"


class _DownloadProcess:
    """A real process standing in for a download's, in its own process group."""

    def __init__(self, on_interrupt):
        import subprocess
        import sys
        self._popen = subprocess.Popen(
            [sys.executable, "-c",
             "import os, signal, time\n"
             "os.setpgrp()\n"
             f"signal.signal(signal.SIGINT, {on_interrupt})\n"
             "print('ready', flush=True)\n"
             "time.sleep(60)\n"],
            stdout=subprocess.PIPE,
        )
        assert self._popen.stdout.readline().strip() == b"ready"
        self.pid = self._popen.pid

    def is_alive(self):
        return self._popen.poll() is None

    def stop(self):
        if self.is_alive():
            self._popen.kill()
        self._popen.wait()
        self._popen.stdout.close()
        return self._popen.returncode


async def _queue_with_a_running_download(dq_env, process):
    dq = DownloadQueue(dq_env, AsyncMock())
    info = DownloadInfo(
        id="vid1", title="Test Video", url="https://example.com/watch?v=1", quality="best",
        download_type="video", codec="auto", format="any", folder="", custom_name_prefix="",
        error=None, entry=None, playlist_item_limit=0, split_by_chapters=False, chapter_template="",
    )
    download = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "%(title)s.%(ext)s",
                        "%(title)s.%(ext)s", "best", "any", {}, info)
    download.proc = process
    download.loop = MagicMock()  # where cancel() leaves its SIGKILL timer
    await dq.queue.put(download)
    return dq


@pytest.mark.asyncio
async def test_shutdown_kills_a_download_that_does_not_react_to_the_interrupt(dq_env):
    # cancel() interrupts the download and leaves the SIGKILL to a timer on
    # the event loop. At shutdown the loop is ending, so the timer never
    # fired: a download process that did not react was left running, and the
    # interpreter then waited for it at exit, for as long as the download took.
    process = _DownloadProcess("signal.SIG_IGN")
    try:
        dq = await _queue_with_a_running_download(dq_env, process)
        started = time.monotonic()
        with patch("ytdl._SHUTDOWN_GRACE_SECONDS", 0.5):
            dq.close()
        waited = time.monotonic() - started
        for _ in range(100):  # the kill is sent; the process ends a moment later
            if not process.is_alive():
                break
            time.sleep(0.05)
        assert not process.is_alive()
        assert 0.5 <= waited < 5
    finally:
        assert process.stop() == -signal.SIGKILL


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_a_download_that_stops_when_interrupted(dq_env):
    process = _DownloadProcess("signal.SIG_DFL")
    try:
        dq = await _queue_with_a_running_download(dq_env, process)
        started = time.monotonic()
        with patch("ytdl._SHUTDOWN_GRACE_SECONDS", 30):
            dq.close()
        assert time.monotonic() - started < 10
        assert not process.is_alive()
    finally:
        assert process.stop() == -signal.SIGINT


def test_completed_record_with_a_format_no_longer_offered_still_loads(dq_env):
    # Loading built a full Download per completed record, which runs the
    # format mapping; one record with a retired format raised and stopped
    # the server from starting at all.
    rec = {
        "id": "x", "title": "t", "url": "https://example.com/x", "quality": "best",
        "download_type": "video", "codec": "auto", "format": "webm", "folder": "",
        "custom_name_prefix": "", "status": "finished", "timestamp": 1,
    }
    with open(os.path.join(dq_env.STATE_DIR, "completed.json"), "w") as f:
        json.dump({"schema_version": 2, "kind": "persistent_queue:completed",
                   "items": [{"key": rec["url"], "info": rec}]}, f)

    dq = DownloadQueue(dq_env, AsyncMock())

    assert dq.done.get("https://example.com/x").info.format == "webm"


@pytest.mark.asyncio
async def test_cancel_during_a_playlist_add_survives_another_add_starting(dq_env):
    # Canceling an item while its playlist is still being added keeps it out
    # of that playlist. Any other add starting meanwhile used to clear the
    # record of that cancel, and the playlist then queued the item anyway.
    import threading

    dq = DownloadQueue(dq_env, AsyncMock())
    playlist_url = "https://example.com/playlist"
    canceled = "https://example.com/watch?v=1"
    kept = "https://example.com/watch?v=2"
    other = "https://example.com/watch?v=other"
    release = threading.Event()

    def fake_extract(self, url, *_args, **_kwargs):
        if url == playlist_url:
            release.wait(5)
            return {"_type": "playlist", "id": "PL1", "title": "List", "entries": [
                {"_type": "url", "id": "1", "title": "One", "url": canceled, "webpage_url": canceled},
                {"_type": "url", "id": "2", "title": "Two", "url": kept, "webpage_url": kept},
            ]}
        return {"_type": "video", "id": url[-5:], "title": "T", "url": url, "webpage_url": url}

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        playlist_add = asyncio.create_task(dq.add(playlist_url, DownloadOptions(auto_start=False)))
        await asyncio.sleep(0.1)
        await dq.cancel([canceled])
        await dq.add(other, DownloadOptions(auto_start=False))
        release.set()
        await playlist_add

    assert dq.pending.exists(other)
    assert dq.pending.exists(kept)
    assert not dq.pending.exists(canceled)


@pytest.mark.asyncio
async def test_cancel_outside_any_add_does_not_block_a_later_add(dq_env):
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {"_type": "video", "id": "1", "title": "T", "url": extracted_url, "webpage_url": extracted_url}

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        await dq.add(url, DownloadOptions(auto_start=False))
        await dq.cancel([url])
        assert not dq.pending.exists(url)
        await dq.add_entry({"_type": "video", "id": "1", "title": "T", "url": url, "webpage_url": url},
                           DownloadOptions(auto_start=False))

    assert dq.pending.exists(url)


def test_every_download_info_field_has_a_default_for_old_records():
    # A field missing from _DOWNLOAD_INFO_DEFAULTS is simply absent on records
    # written before it existed, and reading it then raises AttributeError.
    from ytdl import _DOWNLOAD_INFO_DEFAULTS

    always_stored = {"id", "title", "url", "quality", "download_type", "format", "timestamp",
                     "ytdl_options_presets"}
    info = DownloadInfo(id="i", title="t", url="u", quality="best", download_type="video", codec="auto",
                        format="any", folder="", custom_name_prefix="", error=None, entry=None,
                        playlist_item_limit=0, split_by_chapters=False, chapter_template="")
    missing = set(info.__dict__) - set(_DOWNLOAD_INFO_DEFAULTS) - always_stored
    assert not missing, f"add defaults for {sorted(missing)} to _DOWNLOAD_INFO_DEFAULTS"


def test_record_from_an_old_version_gets_every_default():
    from ytdl import _DOWNLOAD_INFO_DEFAULTS

    info = _download_info_from_record({"id": "i", "title": "t", "url": "u", "quality": "best",
                                       "download_type": "video", "format": "any", "timestamp": 1})
    for name, default in _DOWNLOAD_INFO_DEFAULTS.items():
        assert getattr(info, name) == default, name
    info.subtitle_files.append("x")
    assert _DOWNLOAD_INFO_DEFAULTS["subtitle_files"] == []


# #1144: every YoutubeDL the main process builds must be closed, or its
# connection pool leaks two sockets per add until the process runs out of file
# descriptors. These use a real YoutubeDL with only the network call stubbed,
# since what they check is YoutubeDL's own close().


def _spy_on_close():
    """Patch YoutubeDL.close to record each instance closed, then really close it."""
    real_close = yt_dlp.YoutubeDL.close
    closed = []

    def close(self):
        closed.append(self)
        return real_close(self)

    return patch.object(yt_dlp.YoutubeDL, "close", close), closed


@pytest.mark.asyncio
async def test_extraction_closes_its_youtubedl(dq_env):
    def extract_info(self, url, download=False):
        self._request_director  # open the connection pool, as a real request does
        return {"_type": "video", "id": url[-1], "title": "Clip", "url": url, "webpage_url": url}

    patcher, closed = _spy_on_close()
    dq = DownloadQueue(dq_env, AsyncMock())
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        for url in ("https://example.com/watch?v=1", "https://example.com/watch?v=2"):
            result = await dq.add(url, DownloadOptions(auto_start=False))
            assert result["status"] == "ok"

    assert len(closed) == 2
    assert all("_request_director" not in ydl.__dict__ for ydl in closed)


@pytest.mark.asyncio
async def test_failed_extraction_still_closes_its_youtubedl(dq_env):
    def extract_info(self, url, download=False):
        raise yt_dlp.utils.DownloadError("Video unavailable")

    patcher, closed = _spy_on_close()
    dq = DownloadQueue(dq_env, AsyncMock())
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        result = await dq.add("https://example.com/watch?v=gone", DownloadOptions(auto_start=False))

    assert result["status"] == "error"
    assert len(closed) == 1


@pytest.mark.asyncio
async def test_closing_the_extractor_leaves_the_cookies_file_alone(dq_env):
    """close() would write the cookie jar back to cookiefile, in place, on every
    add and from concurrent extractions. The main process never wrote it before
    the fix and must not start."""
    cookiefile = os.path.join(dq_env.STATE_DIR, "cookies.txt")
    original = (
        "# Netscape HTTP Cookie File\n"
        ".example.com\tTRUE\t/\tTRUE\t2147483647\tSID\tsecret\n"
    )
    with open(cookiefile, "w") as f:
        f.write(original)
    dq_env.YTDL_OPTIONS = {"cookiefile": cookiefile}

    def extract_info(self, url, download=False):
        self.cookiejar  # load the jar, as a real extraction does
        return {"_type": "video", "id": "1", "title": "Clip", "url": url, "webpage_url": url}

    patcher, closed = _spy_on_close()
    dq = DownloadQueue(dq_env, AsyncMock())
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        result = await dq.add("https://example.com/watch?v=1", DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    assert len(closed) == 1
    with open(cookiefile) as f:
        assert f.read() == original
    # Only the closed instance's params lost cookiefile, not the configuration.
    assert dq_env.YTDL_OPTIONS == {"cookiefile": cookiefile}


@pytest.mark.asyncio
async def test_feed_metadata_writer_closes_its_youtubedl(dq_env):
    import ytdl as ytdl_module
    dq_env.YTDL_OPTIONS = {"writeinfojson": True}
    patcher, closed = _spy_on_close()
    dq = DownloadQueue(dq_env, AsyncMock())
    with patcher, \
         patch.object(DownloadQueue, "_DownloadQueue__extract_info", _feed_extract(_PLAYLIST_FEED)), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add("https://example.com/playlist?list=PL123", DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    assert any(isinstance(ydl, ytdl_module._ConfinedYoutubeDL) for ydl in closed)


# The subscription and Browse scan (extract_flat_playlist) closes its YoutubeDL
# the same way: without writing the cookies file back, which raised after a
# successful scan when the file was read-only, and only once the lazy playlist
# has been read, since reading it afterwards opened a pool nothing closed.


def _flat_playlist_extract_info(self, url, download=False):
    self.cookiejar  # load the jar, as a real extraction does

    def lazy_entries():
        self._request_director  # fetching a further page opens the pool
        yield {"_type": "url", "id": "v1", "title": "One", "duration": 1,
               "url": "https://example.com/v1", "webpage_url": "https://example.com/v1"}

    return {"_type": "playlist", "id": "PL1", "entries": lazy_entries()}


def test_flat_playlist_scan_with_a_read_only_cookies_file(dq_env):
    cookiefile = os.path.join(dq_env.STATE_DIR, "cookies.txt")
    original = (
        "# Netscape HTTP Cookie File\n"
        ".example.com\tTRUE\t/\tTRUE\t2147483647\tSID\tsecret\n"
    )
    with open(cookiefile, "w") as f:
        f.write(original)
    os.chmod(cookiefile, 0o444)  # a :ro mount; root ignores this, the content check does not
    dq_env.YTDL_OPTIONS = {"cookiefile": cookiefile}

    patcher, closed = _spy_on_close()
    try:
        with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", _flat_playlist_extract_info):
            info, entries = subscriptions.extract_flat_playlist(
                dq_env, "https://example.com/playlist?list=PL1", 5)
    finally:
        os.chmod(cookiefile, 0o644)

    assert [e["id"] for e in entries] == ["v1"]
    assert len(closed) == 1
    with open(cookiefile) as f:
        assert f.read() == original
    assert dq_env.YTDL_OPTIONS == {"cookiefile": cookiefile}


def test_flat_playlist_scan_reads_the_lazy_playlist_before_closing(dq_env):
    patcher, closed = _spy_on_close()
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", _flat_playlist_extract_info):
        info, entries = subscriptions.extract_flat_playlist(
            dq_env, "https://example.com/playlist?list=PL1", 5)

    assert [e["id"] for e in entries] == ["v1"]
    assert len(closed) == 1
    assert "_request_director" not in closed[0].__dict__


def _count_state_saves():
    """Patch the state store to count the writes of each state file."""
    import collections

    from state_store import AtomicJsonStore

    counts = collections.Counter()
    orig_save = AtomicJsonStore.save

    def save(store, data):
        counts[os.path.basename(store.path)] += 1
        return orig_save(store, data)

    return patch("ytdl.AtomicJsonStore.save", save), counts


def _stored_keys(persistent_queue):
    with open(persistent_queue.path, encoding="utf-8") as f:
        return [item["key"] for item in json.load(f)["items"]]


def _flat_playlist(count, tag="v"):
    urls = [f"https://example.com/watch?v={tag}{i}" for i in range(count)]
    return urls, {"_type": "playlist", "id": f"PL{tag}", "title": "List", "entries": [
        {"_type": "url", "id": f"{tag}{i}", "title": f"Video {i}", "url": url, "webpage_url": url}
        for i, url in enumerate(urls)
    ]}


@pytest.mark.asyncio
async def test_an_operation_on_many_downloads_writes_each_state_file_once(dq_env):
    # Each queue change rewrote its whole state file, so adding, starting,
    # canceling or clearing N downloads at once wrote N files of up to N
    # records: on a 1,000-video playlist, a thousand rewrites and hundreds of
    # megabytes for each of those steps.
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    patcher, saves = _count_state_saves()
    count = 12
    with patcher, patch.object(DownloadQueue, "_DownloadQueue__start_download", AsyncMock()):
        urls, playlist = _flat_playlist(count)
        assert (await dq.add_entry(playlist, DownloadOptions(auto_start=False)))["status"] == "ok"
        assert saves == {"pending.json": 1}
        assert _stored_keys(dq.pending) == urls
        assert notifier.added.await_count == count

        saves.clear()
        order = []
        with patch.object(dq.queue.store, "save", side_effect=lambda data: order.append("queue")), \
                patch.object(dq.pending.store, "save", side_effect=lambda data: order.append("pending")):
            await dq.start_pending(urls[:1])
        # Queue first: stopped between the two writes, the download is in
        # both files, not in neither.
        assert order == ["queue", "pending"]
        await dq.start_pending(urls[1:])
        assert saves == {"pending.json": 1, "queue.json": 1}
        assert _stored_keys(dq.pending) == []
        assert _stored_keys(dq.queue) == urls
        assert notifier.updated.await_count == count

        saves.clear()
        more_urls, more = _flat_playlist(count, tag="w")
        assert (await dq.add_entry(more, DownloadOptions(auto_start=True)))["status"] == "ok"
        assert saves == {"queue.json": 1}
        assert _stored_keys(dq.queue) == urls + more_urls

        saves.clear()
        await dq.cancel(more_urls)
        assert saves == {"queue.json": 1}
        assert _stored_keys(dq.queue) == urls
        assert notifier.canceled.await_count == count

        for url in urls:
            download = dq.queue.get(url)
            download.info.status = "finished"
            dq.done.dict[url] = download
        saves.clear()
        await dq.clear(urls)
        assert saves == {"completed.json": 1}
        assert _stored_keys(dq.done) == []
        assert notifier.cleared.await_count == count
    dq.close()


@pytest.mark.asyncio
async def test_a_playlist_add_can_still_be_canceled_partway(dq_env):
    # Cancel arrives as another request, which has to get a turn while the
    # items are being added. The state write after each item used to give it
    # one.
    dq = DownloadQueue(dq_env, AsyncMock())
    playlist_url = "https://example.com/playlist"
    urls, playlist = _flat_playlist(300)
    added = []

    async def cancel_after_a_few():
        while len(dq.pending.dict) < 5:
            await asyncio.sleep(0)
        added.append(len(dq.pending.dict))
        dq.cancel_add()

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", lambda self, *a, **k: playlist):
        canceler = asyncio.create_task(cancel_after_a_few())
        result = await dq.add(playlist_url, DownloadOptions(auto_start=False))
        canceler.cancel()

    assert added and added[0] < 300
    assert "Canceled" in result.get("msg", "")
    assert len(dq.pending.dict) < 300
    # What was added before the cancel is saved.
    assert _stored_keys(dq.pending) == list(dq.pending.dict)
    dq.close()


@pytest.mark.asyncio
async def test_restoring_saved_downloads_writes_the_queue_file_once(dq_env):
    # A restart re-adds each saved download, and each re-add rewrote the file
    # -- beginning with a file of the first download alone. Stopped partway
    # through, the server had lost the downloads it had not reached yet.
    count = 12
    first = DownloadQueue(dq_env, AsyncMock())
    urls, playlist = _flat_playlist(count)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", AsyncMock()):
        await first.add_entry(playlist, DownloadOptions(auto_start=True))
    first.close()

    second = DownloadQueue(dq_env, AsyncMock())
    # Reading the file may tidy it once; that is not part of the restore.
    saved = second.queue.saved_items()
    patcher, saves = _count_state_saves()
    with patcher, patch.object(DownloadQueue, "_DownloadQueue__start_download", AsyncMock()), \
            patch.object(second.queue, "saved_items", lambda: saved):
        await second._DownloadQueue__import_queue()
    assert [key for key, _download in second.queue.items()] == urls
    assert saves == {"queue.json": 1}
    assert _stored_keys(second.queue) == urls
    second.close()


@pytest.mark.asyncio
async def test_a_single_add_is_on_disk_before_it_returns(dq_env):
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=one"
    entry = {"_type": "video", "id": "one", "title": "One", "url": url, "webpage_url": url}
    await dq.add_entry(entry, DownloadOptions(auto_start=False))
    assert _stored_keys(dq.pending) == [url]
    dq.close()
