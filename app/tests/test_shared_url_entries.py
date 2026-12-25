"""Several videos on one page (an X post) share a URL but are separate downloads."""

import copy
from unittest.mock import AsyncMock, patch

import pytest

import subscriptions
from download_options import DownloadOptions
from test_download_queue import dq_env  # noqa: F401
from ytdl import DownloadQueue

POST = "https://x.com/user/status/1"
FEED = {
    "_type": "playlist", "id": "1", "title": "Post", "webpage_url": POST,
    "entries": [
        {"id": "a", "title": "Post #1", "webpage_url": POST, "playlist_index": 1},
        {"id": "b", "title": "Post #2", "webpage_url": POST, "playlist_index": 2},
    ],
}
KEYS = [f"{POST}#metube-item=1", f"{POST}#metube-item=2"]


async def _add(env, url, feed=FEED, **options):
    seen = []

    def extract(self, url, *_a, **_k):
        seen.append(url)
        return copy.deepcopy(feed)

    dq = DownloadQueue(env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", extract), \
            patch("ytdl.validate_url", return_value=None):
        result = await dq.add(url, DownloadOptions(auto_start=False, **options))
    return dq, result, seen


async def test_each_video_gets_its_own_row_and_downloads_alone(dq_env):
    dq, result, _ = await _add(dq_env, POST)
    assert result["status"] == "ok"
    assert [k for k, _ in dq.pending.items()] == KEYS
    assert [d.info.id for _, d in dq.pending.items()] == ["a", "b"]
    assert [d.ytdl_opts["playlist_items"] for _, d in dq.pending.items()] == ["1", "2"]


async def test_adding_a_marked_url_queues_only_that_video(dq_env):
    dq, _, seen = await _add(dq_env, KEYS[1])
    assert seen == [POST]
    assert [k for k, _ in dq.pending.items()] == [KEYS[1]]
    assert dq.pending.get(KEYS[1]).info.entry["playlist_index"] == "2"


async def test_missing_video_is_reported(dq_env):
    dq, result, _ = await _add(dq_env, f"{POST}#metube-item=9")
    assert result["status"] == "error"
    assert dq.done.exists(f"{POST}#metube-item=9")


async def test_item_limit_still_selects_one_video(dq_env):
    dq, _, _ = await _add(dq_env, POST, playlist_item_limit=1)
    assert [k for k, _ in dq.pending.items()] == KEYS[:1]
    opts = dq.pending.get(KEYS[0]).ytdl_opts
    assert opts["playlist_items"] == "1" and "playlistend" not in opts


async def test_item_limit_does_not_hide_a_picked_video(dq_env):
    dq, _, _ = await _add(dq_env, KEYS[1], playlist_item_limit=1)
    assert [k for k, _ in dq.pending.items()] == [KEYS[1]]


async def test_repeated_playlist_link_is_still_one_download(dq_env):
    link = {"_type": "url", "id": "v", "title": "V", "url": "https://example.com/v"}
    feed = {"_type": "playlist", "id": "p", "webpage_url": "https://example.com/p",
            "entries": [dict(link), dict(link)]}
    dq, _, _ = await _add(dq_env, "https://example.com/p", feed)
    assert [k for k, _ in dq.pending.items()] == ["https://example.com/v"]


async def test_browse_offers_each_video_separately(dq_env):
    feed = copy.deepcopy(FEED)
    with patch.object(subscriptions, "extract_flat_playlist", return_value=(feed, feed["entries"])), \
            patch.object(subscriptions, "validate_url", return_value=None):
        result = await subscriptions.browse_playlist(dq_env, POST, 0, [], {})
    assert [e["url"] for e in result["entries"]] == KEYS


def test_plain_urls_are_left_alone():
    assert subscriptions.split_item_url(POST) == (POST, None)
    assert subscriptions.split_item_url(POST + "#t=10") == (POST + "#t=10", None)
