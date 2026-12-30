"""HTTP handler tests for ``main`` using mocked ``web.Request`` (no TestServer)."""

from __future__ import annotations

import json
import os
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest
from aiohttp import web
from aiohttp.streams import StreamReader
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

import main


@pytest.fixture
def mock_dqueue(monkeypatch):
    d = MagicMock()
    d.initialize = AsyncMock(return_value=None)
    d.add = AsyncMock(return_value={"status": "ok"})
    d.retry = AsyncMock(return_value={"status": "ok"})
    d.cancel = AsyncMock(return_value={"status": "ok"})
    d.clear = AsyncMock(return_value={"status": "ok"})
    d.start_pending = AsyncMock(return_value={"status": "ok"})
    d.cancel_add = MagicMock()
    d.queue = MagicMock()
    d.done = MagicMock()
    d.pending = MagicMock()
    d.queue.saved_items = MagicMock(return_value=[])
    d.done.saved_items = MagicMock(return_value=[])
    d.pending.saved_items = MagicMock(return_value=[])
    d.queue.items = MagicMock(return_value=[])
    d.done.items = MagicMock(return_value=[])
    d.pending.items = MagicMock(return_value=[])
    d.get = MagicMock(return_value=([], []))
    monkeypatch.setattr(main, "dqueue", d)
    return d


def _valid_video_add_body(**kwargs):
    base = {
        "url": "https://example.com/watch?v=1",
        "download_type": "video",
        "codec": "auto",
        "format": "any",
        "quality": "best",
        "ytdl_options_presets": [],
        "ytdl_options_overrides": "",
    }
    base.update(kwargs)
    return base


def _selection(options):
    return (options.download_type, options.codec, options.format, options.quality)


def _json_request(body: dict | None):
    req = MagicMock(spec=web.Request)
    req.json = AsyncMock(return_value=body)
    return req


@pytest.mark.asyncio
async def test_add_ok(mock_dqueue):
    req = _json_request(_valid_video_add_body())
    resp = await main.add(req)
    assert resp.status == 200
    text = resp.text
    data = json.loads(text)
    assert data["status"] == "ok"
    mock_dqueue.add.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_passes_failed_download_id(mock_dqueue):
    req = _json_request({"id": "https://example.com/watch?v=1"})
    resp = await main.retry(req)
    assert resp.status == 200
    mock_dqueue.retry.assert_awaited_once_with("https://example.com/watch?v=1")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"id": ""}, {"id": ["a"]}, {"ids": ["a"]}])
async def test_retry_rejects_missing_or_non_string_id(mock_dqueue, body):
    with pytest.raises(web.HTTPBadRequest, match="'id' must be a non-empty string"):
        await main.retry(_json_request(body))
    mock_dqueue.retry.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_passes_preset_and_overrides(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.config, "YTDL_OPTIONS_PRESETS", {"Preset A": {"writesubtitles": True}})
    monkeypatch.setattr(main.config, "ALLOW_YTDL_OPTIONS_OVERRIDES", True)
    req = _json_request(
        _valid_video_add_body(
            ytdl_options_presets=["Preset A"],
            ytdl_options_overrides='{"writesubtitles": true}',
        )
    )
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call is not None
    assert call.args[1].ytdl_options_presets == ("Preset A",)
    assert call.args[1].ytdl_options_overrides == {"writesubtitles": True}


@pytest.mark.asyncio
async def test_add_passes_video_password(mock_dqueue):
    req = _json_request(_valid_video_add_body(video_password="s3cret pw"))
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call is not None
    assert call.args[1].video_password == "s3cret pw"


@pytest.mark.asyncio
async def test_add_without_video_password_passes_none(mock_dqueue):
    req = _json_request(_valid_video_add_body())
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call is not None
    assert call.args[1].video_password is None


@pytest.mark.asyncio
async def test_subscribe_does_not_forward_video_password(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request(
        {
            **_valid_video_add_body(video_password="s3cret pw"),
            "check_interval_minutes": 60,
        }
    )
    resp = await main.subscribe(req)
    assert resp.status == 200
    kwargs = main.submgr.add_subscription.await_args.kwargs
    assert "video_password" not in kwargs


@pytest.mark.asyncio
async def test_add_legacy_string_preset_normalized(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.config, "YTDL_OPTIONS_PRESETS", {"Legacy": {}})
    body = _valid_video_add_body()
    del body["ytdl_options_presets"]
    body["ytdl_options_preset"] = "Legacy"
    req = _json_request(body)
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call.args[1].ytdl_options_presets == ("Legacy",)


@pytest.mark.asyncio
async def test_add_missing_url_returns_400(mock_dqueue):
    req = _json_request({"download_type": "video", "quality": "best", "format": "any"})
    with pytest.raises(web.HTTPBadRequest, match="missing 'url', 'download_type', or 'quality'"):
        await main.add(req)
    mock_dqueue.add.assert_not_called()


@pytest.mark.asyncio
async def test_add_invalid_download_type(mock_dqueue):
    req = _json_request(_valid_video_add_body(download_type="invalid"))
    with pytest.raises(web.HTTPBadRequest, match="download_type must be one of"):
        await main.add(req)


@pytest.mark.asyncio
async def test_add_invalid_video_quality(mock_dqueue):
    req = _json_request(_valid_video_add_body(quality="9999"))
    with pytest.raises(web.HTTPBadRequest, match="quality must be one of .* for format any"):
        await main.add(req)


@pytest.mark.asyncio
async def test_add_invalid_subtitle_language(mock_dqueue):
    req = _json_request(
        {
            "url": "https://example.com/v",
            "download_type": "captions",
            "codec": "auto",
            "format": "srt",
            "quality": "best",
            "subtitle_language": "bad language!",
        }
    )
    with pytest.raises(web.HTTPBadRequest, match="subtitle_language must match"):
        await main.add(req)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    b'{"url": "https://example.com/v", ',
    # Neither of these is a JSONDecodeError: the first is a UnicodeDecodeError,
    # the second a ValueError from int(), which takes 4300 digits at most.
    b'{"url": "https://example.com/\xff"}',
    b'{"url": "https://example.com/v", "playlist_item_limit": ' + b"9" * 5000 + b"}",
], ids=["cut short", "not UTF-8", "a number of 5000 digits"])
async def test_a_body_that_cannot_be_read_as_json_is_refused(mock_dqueue, body):
    protocol = MagicMock()
    payload = StreamReader(protocol, 2 ** 16, loop=asyncio.get_running_loop())
    payload.feed_data(body)
    payload.feed_eof()
    req = make_mocked_request(
        "POST", "/add", headers={"Content-Type": "application/json"}, payload=payload)
    with pytest.raises(web.HTTPBadRequest, match="Invalid JSON request body"):
        await main.add(req)


@pytest.mark.asyncio
async def test_add_invalid_json_body(mock_dqueue):
    req = MagicMock(spec=web.Request)
    req.json = AsyncMock(side_effect=json.JSONDecodeError("msg", "", 0))
    with pytest.raises(web.HTTPBadRequest, match="Invalid JSON request body"):
        await main.add(req)


@pytest.mark.asyncio
async def test_add_invalid_ytdl_options_override_json(mock_dqueue):
    req = _json_request(_valid_video_add_body(ytdl_options_overrides="{bad json}"))
    with pytest.raises(web.HTTPBadRequest, match="ytdl_options_overrides must be valid JSON"):
        await main.add(req)


@pytest.mark.asyncio
async def test_add_rejects_ytdl_options_overrides_when_disabled(mock_dqueue):
    req = _json_request(_valid_video_add_body(ytdl_options_overrides='{"exec": "rm -rf /"}'))
    with pytest.raises(web.HTTPBadRequest, match="ytdl_options_overrides are disabled"):
        await main.add(req)


@pytest.mark.asyncio
async def test_add_allows_any_ytdl_options_override_key_when_enabled(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.config, "ALLOW_YTDL_OPTIONS_OVERRIDES", True)
    req = _json_request(_valid_video_add_body(ytdl_options_overrides='{"exec": "echo hi"}'))
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call is not None
    assert call.args[1].ytdl_options_overrides == {"exec": "echo hi"}


@pytest.mark.asyncio
async def test_add_unknown_ytdl_preset(mock_dqueue):
    req = _json_request(_valid_video_add_body(ytdl_options_presets=["Missing"]))
    with pytest.raises(web.HTTPBadRequest, match="ytdl_options_presets must only contain configured preset names"):
        await main.add(req)


@pytest.mark.asyncio
async def test_delete_missing_ids(mock_dqueue):
    req = _json_request({"where": "queue"})
    with pytest.raises(web.HTTPBadRequest, match="'ids' must be a non-empty list of strings"):
        await main.delete(req)


@pytest.mark.asyncio
async def test_delete_queue_calls_cancel(mock_dqueue):
    req = _json_request({"where": "queue", "ids": ["http://x"]})
    resp = await main.delete(req)
    assert resp.status == 200
    mock_dqueue.cancel.assert_awaited_once_with(["http://x"])


@pytest.mark.asyncio
async def test_delete_done_calls_clear_without_delete_files_defaults_false(mock_dqueue):
    req = _json_request({"where": "done", "ids": ["http://x"]})
    resp = await main.delete(req)
    assert resp.status == 200
    mock_dqueue.clear.assert_awaited_once_with(["http://x"], delete_files=False)


@pytest.mark.asyncio
async def test_clearing_many_downloads_logs_one_line(mock_dqueue, caplog):
    # One line a download: clearing a completed list of a thousand wrote a
    # thousand, and one more with every one of their URLs in it.
    ids = [f"http://example.com/{n}" for n in range(1000)]
    with caplog.at_level("INFO"):
        await main.delete(_json_request({"where": "done", "ids": ids}))
        for id in ids:
            await main.Notifier().cleared(id)
            await main.Notifier().canceled(id)
    assert [record.getMessage() for record in caplog.records] == [
        "Download delete request processed for 1000 ids, where: done"]


@pytest.mark.asyncio
async def test_delete_done_calls_clear_with_delete_files_true(mock_dqueue):
    req = _json_request({"where": "done", "ids": ["http://x"], "delete_files": True})
    resp = await main.delete(req)
    assert resp.status == 200
    mock_dqueue.clear.assert_awaited_once_with(["http://x"], delete_files=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", ["yes", 1])
async def test_delete_rejects_non_boolean_delete_files(mock_dqueue, bad_value):
    req = _json_request({"where": "done", "ids": ["http://x"], "delete_files": bad_value})
    with pytest.raises(web.HTTPBadRequest, match="'delete_files' must be a boolean"):
        await main.delete(req)
    mock_dqueue.cancel.assert_not_awaited()
    mock_dqueue.clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_pending(mock_dqueue):
    req = _json_request({"ids": ["a"]})
    resp = await main.start(req)
    assert resp.status == 200
    mock_dqueue.start_pending.assert_awaited_once_with(["a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"ids": "abc"}, {"ids": []}, {"ids": [1, 2]}])
async def test_start_rejects_malformed_ids(mock_dqueue, body):
    req = _json_request(body)
    with pytest.raises(web.HTTPBadRequest, match="'ids' must be a non-empty list of strings"):
        await main.start(req)
    mock_dqueue.start_pending.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"where": "queue"},
        {"where": "queue", "ids": "abc"},
        {"where": "queue", "ids": []},
        {"where": "queue", "ids": [1, 2]},
    ],
)
async def test_delete_rejects_malformed_ids(mock_dqueue, body):
    req = _json_request(body)
    with pytest.raises(web.HTTPBadRequest, match="'ids' must be a non-empty list of strings"):
        await main.delete(req)
    mock_dqueue.cancel.assert_not_awaited()
    mock_dqueue.clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_shape(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.history(req)
    assert resp.status == 200
    data = json.loads(resp.text)
    assert set(data.keys()) == {"done", "queue", "pending"}


@pytest.mark.asyncio
async def test_history_reads_in_memory_queues_not_disk_state(mock_dqueue):
    fake_queue_dl = MagicMock()
    fake_queue_dl.info = {"id": "q1", "title": "Queued"}
    fake_done_dl = MagicMock()
    fake_done_dl.info = {"id": "d1", "title": "Done"}
    fake_pending_dl = MagicMock()
    fake_pending_dl.info = {"id": "p1", "title": "Pending"}
    mock_dqueue.queue.items.return_value = [("q1", fake_queue_dl)]
    mock_dqueue.done.items.return_value = [("d1", fake_done_dl)]
    mock_dqueue.pending.items.return_value = [("p1", fake_pending_dl)]

    req = MagicMock(spec=web.Request)
    resp = await main.history(req)
    assert resp.status == 200
    data = json.loads(resp.text)
    assert [item["id"] for item in data["queue"]] == ["q1"]
    assert [item["id"] for item in data["done"]] == ["d1"]
    assert [item["id"] for item in data["pending"]] == ["p1"]
    mock_dqueue.queue.saved_items.assert_not_called()
    mock_dqueue.done.saved_items.assert_not_called()
    mock_dqueue.pending.saved_items.assert_not_called()


@pytest.mark.asyncio
async def test_version_json(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.version(req)
    assert resp.status == 200
    body = json.loads(resp.text)
    assert "yt-dlp" in body and "version" in body


@pytest.mark.asyncio
async def test_presets_endpoint_returns_names(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.config, "YTDL_OPTIONS_PRESETS", {"Preset B": {}, "Preset A": {}})
    req = MagicMock(spec=web.Request)
    resp = await main.presets(req)
    assert resp.status == 200
    assert json.loads(resp.text) == {"presets": ["Preset A", "Preset B"]}


@pytest.mark.asyncio
async def test_cookie_status(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.cookie_status(req)
    assert resp.status == 200
    data = json.loads(resp.text)
    assert data.get("status") == "ok"
    assert "has_cookies" in data


@pytest.mark.asyncio
async def test_options_add_cors(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.add_cors(req)
    assert resp.status == 200


@pytest.mark.asyncio
async def test_upload_cookies_missing_field(mock_dqueue):
    req = MagicMock(spec=web.Request)
    reader = MagicMock()
    field = MagicMock()
    field.name = "wrongname"
    reader.next = AsyncMock(side_effect=[field, None])
    req.multipart = AsyncMock(return_value=reader)
    resp = await main.upload_cookies(req)
    assert resp.status == 400
    assert json.loads(resp.text)["msg"] == "No cookies file provided"


@pytest.mark.asyncio
async def test_add_legacy_format_migrated(mock_dqueue):
    req = _json_request({"url": "https://example.com/v", "format": "m4a", "quality": "best"})
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call is not None
    assert call.args[1].download_type == "audio"


@pytest.mark.asyncio
async def test_add_passes_clip_bounds_to_queue(mock_dqueue):
    req = _json_request(
        _valid_video_add_body(clip_start="2:26", clip_end="3:24"),
    )
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call is not None
    assert call.args[1].clip_start == pytest.approx(146.0)
    assert call.args[1].clip_end == pytest.approx(204.0)


@pytest.mark.asyncio
async def test_subscribe_passes_clip_bounds(mock_dqueue, monkeypatch):
    """Issue #1049: a subscription's options apply to every future download, and
    clip bounds were the one option carved out of that."""
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request(
        {
            **_valid_video_add_body(clip_start="2:26", clip_end="3:24"),
            "check_interval_minutes": 60,
        }
    )
    resp = await main.subscribe(req)
    assert resp.status == 200
    kwargs = main.submgr.add_subscription.await_args.kwargs
    assert kwargs["options"].clip_start == pytest.approx(146.0)
    assert kwargs["options"].clip_end == pytest.approx(204.0)


@pytest.mark.asyncio
async def test_subscribe_passes_sponsorblock(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request(
        {**_valid_video_add_body(), "check_interval_minutes": 60, "sponsorblock": True}
    )
    resp = await main.subscribe(req)
    assert resp.status == 200
    assert main.submgr.add_subscription.await_args.kwargs["options"].sponsorblock is True


@pytest.mark.asyncio
async def test_subscribe_defaults_sponsorblock_off(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request({**_valid_video_add_body(), "check_interval_minutes": 60})
    await main.subscribe(req)
    assert main.submgr.add_subscription.await_args.kwargs["options"].sponsorblock is False


@pytest.mark.asyncio
async def test_subscribe_rejects_a_check_interval_too_large_for_an_int(mock_dqueue, monkeypatch):
    # float("inf") is what json.loads makes of 1e999; int() raises
    # OverflowError for it, which used to escape as a 500.
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request({**_valid_video_add_body(), "check_interval_minutes": float("inf")})
    with pytest.raises(web.HTTPBadRequest, match="check_interval_minutes"):
        await main.subscribe(req)
    main.submgr.add_subscription.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_audio_auto_passes_audio_tags(mock_dqueue):
    req = _json_request(
        _valid_video_add_body(download_type="audio", format="auto", audio_tags="none")
    )
    resp = await main.add(req)
    assert resp.status == 200
    call = mock_dqueue.add.await_args
    assert call.args[1].format == "auto"
    assert call.args[1].audio_tags == "none"


@pytest.mark.asyncio
async def test_add_defaults_audio_tags_to_with_cover(mock_dqueue):
    # API clients that predate the field keep today's cover-and-tags behaviour.
    req = _json_request(_valid_video_add_body(download_type="audio", format="mp3"))
    await main.add(req)
    assert mock_dqueue.add.await_args.args[1].audio_tags == "with_cover"


@pytest.mark.asyncio
async def test_add_invalid_audio_tags(mock_dqueue):
    req = _json_request(_valid_video_add_body(download_type="audio", format="mp3", audio_tags="all"))
    with pytest.raises(web.HTTPBadRequest, match="audio_tags must be one of"):
        await main.add(req)
    mock_dqueue.add.assert_not_called()


@pytest.mark.asyncio
async def test_add_audio_auto_allows_only_best_quality(mock_dqueue):
    req = _json_request(_valid_video_add_body(download_type="audio", format="auto", quality="192"))
    with pytest.raises(web.HTTPBadRequest, match="quality must be one of .* for format auto"):
        await main.add(req)


@pytest.mark.asyncio
async def test_add_legacy_auto_format_is_not_read_as_audio(mock_dqueue):
    # 'auto' became an audio format after the legacy API was retired; a legacy
    # body carrying it must not turn into an audio download.
    req = _json_request({"url": "https://example.com/v", "format": "auto", "quality": "best"})
    with pytest.raises(web.HTTPBadRequest, match="format must be one of .* for video"):
        await main.add(req)


@pytest.mark.asyncio
async def test_subscribe_passes_audio_tags(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request(
        {
            **_valid_video_add_body(download_type="audio", format="auto", audio_tags="none"),
            "check_interval_minutes": 60,
        }
    )
    resp = await main.subscribe(req)
    assert resp.status == 200
    assert main.submgr.add_subscription.await_args.kwargs["options"].audio_tags == "none"


@pytest.mark.asyncio
async def test_subscribe_without_clip_fields_stores_none(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request({**_valid_video_add_body(), "check_interval_minutes": 60})
    await main.subscribe(req)
    kwargs = main.submgr.add_subscription.await_args.kwargs
    assert kwargs["options"].clip_start is None
    assert kwargs["options"].clip_end is None


@pytest.mark.asyncio
async def test_subscribe_ignores_t_param_in_url(mock_dqueue, monkeypatch):
    """A t= timestamp means "start here" for a one-off download of that video.
    On a channel or playlist URL it says nothing about the videos it yields, so
    it must not silently clip every future download."""
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    body = _valid_video_add_body()
    # t= is only honoured on YouTube hosts, so this must be one to exercise it.
    body["url"] = "https://www.youtube.com/@somechannel?t=90"
    req = _json_request({**body, "check_interval_minutes": 60})
    await main.subscribe(req)
    kwargs = main.submgr.add_subscription.await_args.kwargs
    assert kwargs["options"].clip_start is None
    assert kwargs["options"].clip_end is None
    # The timestamp is still stripped from the URL that gets stored.
    assert "t=90" not in main.submgr.add_subscription.await_args.args[0]


@pytest.mark.asyncio
async def test_subscribe_explicit_clip_wins_over_t_param(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    body = _valid_video_add_body(clip_start="30")
    body["url"] = "https://www.youtube.com/@somechannel?t=90"
    req = _json_request({**body, "check_interval_minutes": 60})
    await main.subscribe(req)
    kwargs = main.submgr.add_subscription.await_args.kwargs
    assert kwargs["options"].clip_start == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_subscribe_still_rejects_clips_for_non_media(mock_dqueue, monkeypatch):
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    body = _valid_video_add_body(download_type="thumbnail", format="jpg", clip_start="10")
    req = _json_request({**body, "check_interval_minutes": 60})
    with pytest.raises(web.HTTPBadRequest, match="only supported for video and audio downloads"):
        await main.subscribe(req)


@pytest.mark.asyncio
async def test_subscriptions_update_invalid_enabled_returns_error_not_500(mock_dqueue):
    req = _json_request({"id": "nonexistent", "enabled": "maybe"})
    resp = await main.subscriptions_update(req)
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["status"] == "error"


@pytest.mark.asyncio
async def test_subscriptions_update_invalid_interval_returns_error_not_500(mock_dqueue):
    req = _json_request({"id": "nonexistent", "check_interval_minutes": "abc"})
    resp = await main.subscriptions_update(req)
    assert resp.status == 200
    body = json.loads(resp.text)
    assert body["status"] == "error"


@pytest.mark.asyncio
async def test_subscriptions_update_accepts_folder(monkeypatch, mock_dqueue):
    """Issue #1052: folder was absent from the route's accepted fields, so a
    folder-only update was rejected outright as having nothing to update."""
    submgr = MagicMock()
    submgr.update_subscription = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(main, "submgr", submgr)

    req = _json_request({"id": "abc", "folder": "channels/jane"})
    resp = await main.subscriptions_update(req)

    assert resp.status == 200
    submgr.update_subscription.assert_awaited_once_with("abc", {"folder": "channels/jane"})


@pytest.mark.asyncio
async def test_subscriptions_update_still_drops_unknown_fields(monkeypatch, mock_dqueue):
    submgr = MagicMock()
    submgr.update_subscription = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(main, "submgr", submgr)

    req = _json_request({"id": "abc", "seen_ids": ["x"], "url": "https://evil.example"})
    with pytest.raises(web.HTTPBadRequest, match="no valid fields to update"):
        await main.subscriptions_update(req)
    submgr.update_subscription.assert_not_awaited()


def test_is_within_state_dir_blocks_state_subtree():
    state_dir = main._STATE_DIR_REAL
    assert main._is_within_state_dir(state_dir)
    assert main._is_within_state_dir(os.path.join(state_dir, "cookies.txt"))
    assert main._is_within_state_dir(os.path.join(state_dir, "queue", "item.json"))


def test_is_within_state_dir_allows_sibling_downloads():
    download_dir = os.path.realpath(main.config.DOWNLOAD_DIR)
    assert not main._is_within_state_dir(os.path.join(download_dir, "video.mp4"))
    assert not main._is_within_state_dir("/tmp/unrelated/video.mp4")


@pytest.mark.asyncio
async def test_download_blocks_state_dir_files(monkeypatch):
    download_dir = Path(main.config.DOWNLOAD_DIR)
    state_dir = download_dir / ".metube"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "cookies.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    (download_dir / "video.mp4").write_bytes(b"video")
    # request.path is already percent-decoded by aiohttp; state_dir_guard must
    # not decode it a second time, or a filename containing a literal '%'
    # gets mangled into a false 404.
    percent_filename = "100% done.mp4"
    (download_dir / percent_filename).write_bytes(b"percent video")
    svg_filename = "poc.svg"
    (download_dir / svg_filename).write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>")

    monkeypatch.setattr(main.config, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(main, "_STATE_DIR_REAL", os.path.realpath(str(state_dir)))

    try:
        async with TestClient(TestServer(main.app)) as client:
            blocked = await client.get("/download/.metube/cookies.txt")
            assert blocked.status == 404

            allowed = await client.get("/download/video.mp4")
            assert allowed.status == 200
            assert await allowed.read() == b"video"
            # A downloaded file is the remote site's content on MeTube's origin:
            # it must never run scripts there (an .svg or .xml can). Media
            # can't, and a sandboxed media document wouldn't play.
            assert allowed.headers["X-Content-Type-Options"] == "nosniff"
            assert "Content-Security-Policy" not in allowed.headers

            svg = await client.get("/download/" + svg_filename)
            assert svg.status == 200
            assert svg.headers["Content-Type"] == "image/svg+xml"
            assert svg.headers["Content-Security-Policy"] == "sandbox"

            # The app itself is not sandboxed.
            index = await client.get("/")
            assert "Content-Security-Policy" not in index.headers

            percent_resp = await client.get("/download/" + quote(percent_filename))
            assert percent_resp.status == 200
            assert await percent_resp.read() == b"percent video"
    finally:
        (state_dir / "cookies.txt").unlink(missing_ok=True)
        (download_dir / "video.mp4").unlink(missing_ok=True)
        (download_dir / percent_filename).unlink(missing_ok=True)
        (download_dir / svg_filename).unlink(missing_ok=True)
        state_dir.rmdir()

# --- CORS (issue #155) -------------------------------------------------------
#
# The security property under test: credentials are granted only to an origin
# the operator named explicitly, and never under the '*' wildcard. Each test
# builds a fresh Application because main.app binds to the first event loop
# that runs it; the logic under test lives entirely in main.on_prepare, and the
# real main.add_cors preflight handler is mounted so the preflight path is the
# production one.

async def _cors_version(request):
    return web.Response(text="v")


def _cors_app():
    app = web.Application()
    app.router.add_route("OPTIONS", "/add", main.add_cors)
    app.router.add_get("/version", _cors_version)
    app.on_response_prepare.append(main.on_prepare)
    return app


async def _cors_headers(monkeypatch, origins, origin, path="/add", method="OPTIONS"):
    monkeypatch.setattr(main, "_cors_origins", origins)
    async with TestClient(TestServer(_cors_app())) as client:
        resp = await client.request(
            method, path,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
        )
        return resp.headers


@pytest.mark.asyncio
async def test_cors_listed_origin_gets_credentials(monkeypatch):
    h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], "https://www.youtube.com")
    assert h["Access-Control-Allow-Origin"] == "https://www.youtube.com"
    assert h["Access-Control-Allow-Credentials"] == "true"
    assert "Authorization" in h["Access-Control-Allow-Headers"]
    assert "Origin" in h["Vary"]


@pytest.mark.asyncio
async def test_cors_wildcard_never_grants_credentials(monkeypatch):
    h = await _cors_headers(monkeypatch, ["*"], "https://evil.example")
    # The wildcard still reflects the origin, exactly as before...
    assert h["Access-Control-Allow-Origin"] == "https://evil.example"
    # ...but must not hand out the user's session, nor let a page attempt
    # credentials of its own.
    assert "Access-Control-Allow-Credentials" not in h
    assert h["Access-Control-Allow-Headers"] == "Content-Type"


@pytest.mark.asyncio
async def test_cors_wildcard_mixed_with_named_origin_still_denies_credentials(monkeypatch):
    # '*' anywhere in the list disables credentials for everyone in it, so a
    # stray wildcard cannot silently widen a named grant.
    h = await _cors_headers(monkeypatch, ["*", "https://www.youtube.com"], "https://www.youtube.com")
    assert h["Access-Control-Allow-Origin"] == "https://www.youtube.com"
    assert "Access-Control-Allow-Credentials" not in h
    assert h["Access-Control-Allow-Headers"] == "Content-Type"


@pytest.mark.asyncio
async def test_cors_unlisted_origin_gets_nothing(monkeypatch):
    h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], "https://evil.example")
    assert "Access-Control-Allow-Origin" not in h
    assert "Access-Control-Allow-Credentials" not in h


@pytest.mark.asyncio
async def test_cors_disabled_by_default(monkeypatch):
    h = await _cors_headers(monkeypatch, [], "https://www.youtube.com")
    assert "Access-Control-Allow-Origin" not in h
    assert "Access-Control-Allow-Credentials" not in h


@pytest.mark.asyncio
async def test_cors_credentials_apply_to_actual_response_not_just_preflight(monkeypatch):
    # The browser checks Allow-Credentials on the real response too, so a
    # preflight-only grant would still fail.
    h = await _cors_headers(
        monkeypatch, ["https://www.youtube.com"], "https://www.youtube.com",
        path="/version", method="GET")
    assert h["Access-Control-Allow-Credentials"] == "true"


@pytest.mark.asyncio
async def test_cors_origin_match_is_exact(monkeypatch):
    # Substring or suffix matching here would be a bypass.
    for impostor in (
        "https://www.youtube.com.evil.example",
        "https://evilwww.youtube.com",
        "http://www.youtube.com",
        "https://www.youtube.com:8443",
    ):
        h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], impostor)
        assert "Access-Control-Allow-Origin" not in h, impostor
        assert "Access-Control-Allow-Credentials" not in h, impostor


@pytest.mark.asyncio
async def test_cors_null_origin_is_not_trusted(monkeypatch):
    # Sandboxed iframes and some file:// contexts send Origin: null.
    h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], "null")
    assert "Access-Control-Allow-Origin" not in h
    assert "Access-Control-Allow-Credentials" not in h


@pytest.mark.asyncio
async def test_cors_vary_appends_to_existing_value(monkeypatch):
    # Static responses can already carry a Vary; clobbering it would break
    # content negotiation.
    monkeypatch.setattr(main, "_cors_origins", ["https://www.youtube.com"])

    async def handler(request):
        return web.Response(text="x", headers={"Vary": "Accept-Encoding"})

    app = web.Application()
    app.router.add_get("/v", handler)
    app.on_response_prepare.append(main.on_prepare)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/v", headers={"Origin": "https://www.youtube.com"})
        assert resp.headers["Vary"] == "Accept-Encoding, Origin"


# --- Cross-origin request forgery -----------------------------------------
#
# CORS decides only whether a page may read a response. A cross-site
# text/plain or multipart POST needs no preflight, so without an origin check
# it reached the handler and acted, carrying whatever credentials the browser
# held. cross_origin_guard refuses those before they act; the WebSocket gets
# the same policy through _socketio_origin_allowed.

async def _guarded_post(request):
    return web.Response(text="acted")


def _guarded_app():
    app = web.Application(middlewares=[main.cross_origin_guard])
    app.router.add_post("/add", _guarded_post)
    app.router.add_get("/history", _guarded_post)
    return app


async def _guarded_status(monkeypatch, origins, headers, method="POST", path="/add"):
    monkeypatch.setattr(main, "_cors_origins", origins)
    async with TestClient(TestServer(_guarded_app())) as client:
        resp = await client.request(method, path, data='{"url": "x"}', headers=headers)
        return resp.status


_CROSS_SITE = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site",
               "Content-Type": "text/plain"}


@pytest.mark.asyncio
async def test_cross_site_post_is_refused(monkeypatch):
    # The advisory's proof of concept: a text/plain POST from another site.
    assert await _guarded_status(monkeypatch, [], _CROSS_SITE) == 403


@pytest.mark.asyncio
async def test_refusal_is_readable_by_the_refused_page(monkeypatch):
    # A bookmarklet on an unlisted site must be able to tell "refused" from
    # "MeTube is down", and one sent with credentials can only read a response
    # that allows them.
    monkeypatch.setattr(main, "_cors_origins", [])
    async with TestClient(TestServer(_guarded_app())) as client:
        resp = await client.post("/add", data="{}", headers=_CROSS_SITE)
        assert resp.status == 403
        assert resp.headers["Access-Control-Allow-Origin"] == "https://evil.example"
        assert resp.headers["Access-Control-Allow-Credentials"] == "true"
        assert "CORS_ALLOWED_ORIGINS" in await resp.text()
        assert "acted" not in await resp.text()


@pytest.mark.asyncio
async def test_same_site_sibling_post_is_refused(monkeypatch):
    # A sibling subdomain shares SameSite=Lax cookies with MeTube, so the
    # cookie's own protection does not cover it.
    headers = {**_CROSS_SITE, "Origin": "https://evil.home.example", "Sec-Fetch-Site": "same-site"}
    assert await _guarded_status(monkeypatch, [], headers) == 403


@pytest.mark.asyncio
async def test_same_origin_post_is_allowed(monkeypatch):
    headers = {"Origin": "https://metube.example", "Sec-Fetch-Site": "same-origin"}
    assert await _guarded_status(monkeypatch, [], headers) == 200


@pytest.mark.asyncio
async def test_non_browser_post_is_allowed(monkeypatch):
    # curl, the iOS shortcut and Raycast send neither header.
    assert await _guarded_status(monkeypatch, [], {}) == 200


@pytest.mark.asyncio
async def test_named_origin_post_is_allowed(monkeypatch):
    # A bookmarklet runs in the page it was clicked on, so it is cross-site by
    # construction; naming that site in CORS_ALLOWED_ORIGINS is what admits it.
    headers = {**_CROSS_SITE, "Origin": "https://www.youtube.com"}
    assert await _guarded_status(monkeypatch, ["https://www.youtube.com"], headers) == 200
    assert await _guarded_status(monkeypatch, ["https://www.youtube.com"], _CROSS_SITE) == 403


@pytest.mark.asyncio
async def test_wildcard_admits_any_origin(monkeypatch):
    # '*' is what the README tells extension users to set; it keeps working.
    assert await _guarded_status(monkeypatch, ["*"], _CROSS_SITE) == 200


@pytest.mark.asyncio
async def test_cross_site_get_is_not_blocked(monkeypatch):
    # Safe methods change nothing; reading is CORS's job.
    assert await _guarded_status(monkeypatch, [], _CROSS_SITE, method="GET", path="/history") == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("headers, expected", [
    # Browsers without Sec-Fetch-Site fall back to comparing Origin with Host.
    ({"Origin": "http://metube.example:8081", "Host": "metube.example:8081"}, 200),
    ({"Origin": "https://evil.example", "Host": "metube.example:8081"}, 403),
    # A reverse proxy that rewrites Host usually passes the original along.
    ({"Origin": "https://metube.example", "Host": "127.0.0.1:8081",
      "X-Forwarded-Host": "metube.example"}, 200),
    ({"Origin": "null", "Host": "metube.example"}, 403),
])
async def test_legacy_browser_origin_falls_back_to_host(monkeypatch, headers, expected):
    assert await _guarded_status(monkeypatch, [], headers) == expected


@pytest.fixture
def mock_browse(monkeypatch):
    m = AsyncMock(return_value={"status": "ok", "title": "L", "entries": []})
    monkeypatch.setattr(main, "browse_playlist", m)
    return m


@pytest.mark.asyncio
async def test_browse_returns_helper_result_and_passes_args(mock_browse, monkeypatch):
    monkeypatch.setattr(main.config, "YTDL_OPTIONS_PRESETS", {"Preset A": {}})
    monkeypatch.setattr(main.config, "ALLOW_YTDL_OPTIONS_OVERRIDES", True)
    expected = {
        "status": "ok",
        "title": "L",
        "entries": [{"url": "https://example.com/a", "title": "A", "duration": 3}],
    }
    mock_browse.return_value = expected
    req = _json_request(
        {
            "url": "  https://example.com/pl  ",
            "playlist_item_limit": "7",
            "ytdl_options_presets": ["Preset A"],
            "ytdl_options_overrides": '{"a": 1}',
        }
    )
    resp = await main.browse(req)
    assert resp.status == 200
    assert json.loads(resp.text) == expected
    mock_browse.assert_awaited_once_with(
        main.config, "https://example.com/pl", 7, ["Preset A"], {"a": 1}
    )


@pytest.mark.asyncio
async def test_browse_defaults_limit_from_config(mock_browse, monkeypatch):
    monkeypatch.setattr(main.config, "DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT", "25")
    resp = await main.browse(_json_request({"url": "https://example.com/pl"}))
    assert resp.status == 200
    call = mock_browse.await_args
    assert call.args[1:] == ("https://example.com/pl", 25, [], {})


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"url": ""}, {"url": "   "}, {"url": None}])
async def test_browse_requires_url(mock_browse, body):
    with pytest.raises(web.HTTPBadRequest, match="missing 'url'"):
        await main.browse(_json_request(body))
    mock_browse.assert_not_awaited()


@pytest.mark.asyncio
async def test_browse_rejects_unknown_preset(mock_browse):
    req = _json_request({"url": "https://example.com/pl", "ytdl_options_presets": ["Missing"]})
    with pytest.raises(web.HTTPBadRequest, match="ytdl_options_presets must only contain configured preset names"):
        await main.browse(req)
    mock_browse.assert_not_awaited()


@pytest.mark.asyncio
async def test_browse_rejects_overrides_when_disabled(mock_browse, monkeypatch):
    monkeypatch.setattr(main.config, "ALLOW_YTDL_OPTIONS_OVERRIDES", False)
    req = _json_request(
        {"url": "https://example.com/pl", "ytdl_options_overrides": '{"exec": "echo hi"}'}
    )
    with pytest.raises(web.HTTPBadRequest, match="ytdl_options_overrides are disabled"):
        await main.browse(req)
    mock_browse.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["abc", [], {}])
async def test_browse_rejects_bad_playlist_item_limit(mock_browse, bad):
    req = _json_request({"url": "https://example.com/pl", "playlist_item_limit": bad})
    with pytest.raises(web.HTTPBadRequest, match="playlist_item_limit must be an integer"):
        await main.browse(req)
    mock_browse.assert_not_awaited()


def test_browse_route_is_registered_on_the_real_app():
    registered = {
        (r.method, r.resource.canonical)
        for r in main.app.router.routes()
        if r.resource is not None
    }
    path = main.config.URL_PREFIX + "browse"
    assert ("POST", path) in registered
    assert ("OPTIONS", path) in registered


def test_guard_is_installed_on_the_real_app():
    assert main.cross_origin_guard in main.app.middlewares
    assert main.sio.eio.cors_allowed_origins is main._socketio_origin_allowed


async def _socketio_handshake_status(monkeypatch, origins, headers):
    import socketio

    monkeypatch.setattr(main, "_cors_origins", origins)
    sio = socketio.AsyncServer(cors_allowed_origins=main._socketio_origin_allowed)
    app = web.Application()
    sio.attach(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/socket.io/?EIO=4&transport=polling", headers=headers)
        return resp.status


@pytest.mark.asyncio
async def test_socketio_refuses_cross_site_connection(monkeypatch):
    # Browsers apply no CORS to WebSockets: accepting this handshake would let
    # any page read the queue, history and configuration.
    assert await _socketio_handshake_status(monkeypatch, [], _CROSS_SITE) == 400


@pytest.mark.asyncio
async def test_socketio_accepts_own_ui_when_origins_are_named(monkeypatch):
    # With a bare list, engine.io admitted only the listed origins, so naming a
    # bookmarklet's site locked MeTube's own UI out of its socket.
    headers = {"Origin": "https://metube.example", "Sec-Fetch-Site": "same-origin"}
    assert await _socketio_handshake_status(monkeypatch, ["https://www.youtube.com"], headers) == 200


# Issue #1085: browsers send Sec-Fetch-Site only to HTTPS or localhost, so a
# plain-HTTP LAN instance is judged by Origin vs Host alone, and a proxy that
# rewrites Host (nginx `Host $host` drops the port) makes the UI's own
# requests look cross-origin. The check stays strict; the log says why.
_PROXIED_PLAIN_HTTP_UI = {"Origin": "http://192.168.1.100:6510", "Host": "192.168.1.100"}


def _refusal_logs(caplog):
    return [r.getMessage() for r in caplog.records if "Refused cross-origin" in r.getMessage()]


@pytest.mark.asyncio
async def test_host_rewriting_proxy_refusal_explains_the_proxy(monkeypatch, caplog):
    caplog.set_level("WARNING", logger="main")
    assert await _guarded_status(monkeypatch, [], _PROXIED_PLAIN_HTTP_UI) == 403
    [msg] = _refusal_logs(caplog)
    assert "POST /add from http://192.168.1.100:6510" in msg
    assert "addressed to Host 192.168.1.100." in msg
    assert "proxy_set_header Host $http_host" in msg


@pytest.mark.asyncio
async def test_host_rewriting_proxy_passes_with_forwarded_host(monkeypatch):
    headers = {**_PROXIED_PLAIN_HTTP_UI, "X-Forwarded-Host": "192.168.1.100:6510"}
    assert await _guarded_status(monkeypatch, [], headers) == 200


@pytest.mark.asyncio
async def test_listing_the_ui_address_admits_it(monkeypatch):
    # What the reporter did, and what the log suggests as the alternative.
    assert await _guarded_status(monkeypatch, ["http://192.168.1.100:6510"], _PROXIED_PLAIN_HTTP_UI) == 200


@pytest.mark.asyncio
async def test_cross_site_refusal_keeps_the_bookmarklet_hint(monkeypatch, caplog):
    caplog.set_level("WARNING", logger="main")
    assert await _guarded_status(monkeypatch, [], _CROSS_SITE) == 403
    [msg] = _refusal_logs(caplog)
    assert "If this is a bookmarklet or extension you use" in msg
    assert "proxy" not in msg


@pytest.mark.asyncio
async def test_socketio_refusal_is_logged_once_with_the_hint(monkeypatch, caplog):
    caplog.set_level("WARNING", logger="main")
    assert await _socketio_handshake_status(monkeypatch, [], _PROXIED_PLAIN_HTTP_UI) == 400
    [msg] = _refusal_logs(caplog)
    assert "Socket.IO connection from http://192.168.1.100:6510" in msg
    assert "proxy_set_header Host $http_host" in msg


@pytest.mark.asyncio
async def test_formats_endpoint_returns_the_catalog(mock_dqueue):
    import format_catalog

    resp = await main.formats(MagicMock(spec=web.Request))
    assert resp.status == 200
    assert resp.content_type == 'application/json'
    assert json.loads(resp.text) == format_catalog.CATALOG


def test_formats_endpoint_is_routed_as_a_get():
    # A GET, so the cross-origin guard lets browser extensions read it
    # (test_cross_site_get_is_not_blocked) and no CORS preflight is needed.
    routes = {(r.method, r.resource.canonical) for r in main.app.router.routes()}
    assert ("GET", main.config.URL_PREFIX + "formats") in routes


@pytest.mark.asyncio
async def test_connect_sends_the_catalog_with_the_configuration(mock_dqueue, monkeypatch):
    import format_catalog

    emitted = []

    async def fake_emit(event, data=None, to=None):
        emitted.append((event, data))

    monkeypatch.setattr(main.sio, 'emit', fake_emit)
    monkeypatch.setattr(main, 'submgr', MagicMock(list_all=MagicMock(return_value=[])))
    monkeypatch.setattr(main.config, 'CUSTOM_DIRS', False)
    monkeypatch.setattr(main.config, 'YTDL_OPTIONS_FILE', '')
    await main.connect('sid-1', {})

    events = [e for e, _ in emitted]
    assert 'formats' in events and 'configuration' in events
    assert events.index('formats') < events.index('configuration')
    assert json.loads(dict(emitted)['formats']) == format_catalog.CATALOG


@pytest.mark.asyncio
async def test_connect_builds_payload_on_the_event_loop(mock_dqueue, monkeypatch):
    """The connect handler must run ``dqueue.get()`` and the serializer inline
    on the event loop, not in a worker thread. A thread would iterate the queue
    dicts while the loop mutates them (``RuntimeError: dictionary changed size
    during iteration`` -> the client gets no ``all`` event), and the encoder
    reads ``DownloadInfo`` objects the progress hooks are updating.
    ``_save_dict_async`` serializes on the loop for exactly this reason; the
    connect payload follows that pattern."""
    emitted = []

    async def fake_emit(event, data=None, to=None):
        emitted.append((event, data))

    monkeypatch.setattr(main.sio, 'emit', fake_emit)
    monkeypatch.setattr(main, 'submgr', MagicMock(list_all=MagicMock(return_value=[])))
    monkeypatch.setattr(main.config, 'CUSTOM_DIRS', False)
    monkeypatch.setattr(main.config, 'YTDL_OPTIONS_FILE', '')

    loop = asyncio.get_running_loop()
    offloaded = []
    original_run_in_executor = loop.run_in_executor

    async def spy_run_in_executor(executor, func, *args):
        offloaded.append(func)
        return await original_run_in_executor(executor, func, *args)

    monkeypatch.setattr(loop, 'run_in_executor', spy_run_in_executor)

    await main.connect('sid-1', {})

    # Nothing was dispatched to a worker thread: the payload gather+serialize
    # ran on the loop (and with CUSTOM_DIRS / YTDL_OPTIONS_FILE off, the
    # background finish task has no work either).
    assert offloaded == []
    # ...and the connect still delivered its catalog to the client.
    assert 'configuration' in [e for e, _ in emitted]


@pytest.mark.asyncio
async def test_connect_emits_all_first_and_preserves_the_two_tuple_payload(mock_dqueue, monkeypatch):
    """The UI's ``'all'`` handler indexes ``data[0]`` (in-flight) and
    ``data[1]`` (history); the 2-tuple shape is load-bearing. ``'all'`` also
    has to lead, so the client's state is populated before any event that
    depends on it."""
    emitted = []

    async def fake_emit(event, data=None, to=None):
        emitted.append((event, data))

    # One in-flight and one finished entry so the 2-tuple is observable.
    mock_dqueue.get = MagicMock(return_value=([{"id": "q"}], [{"id": "d"}]))
    monkeypatch.setattr(main.sio, 'emit', fake_emit)
    monkeypatch.setattr(main, 'submgr', MagicMock(list_all=MagicMock(return_value=[])))
    monkeypatch.setattr(main.config, 'CUSTOM_DIRS', False)
    monkeypatch.setattr(main.config, 'YTDL_OPTIONS_FILE', '')

    await main.connect('sid-1', {})

    events = [e for e, _ in emitted]
    assert events[0] == 'all'
    all_payload = json.loads(dict(emitted)['all'])
    # [[in-flight], [history]] -- exactly the historical shape.
    assert list(all_payload) == [[{"id": "q"}], [{"id": "d"}]]


@pytest.mark.asyncio
async def test_connect_dispatches_slow_finish_events_off_the_ack_path(mock_dqueue, monkeypatch):
    """The socket.io connect ACK is sent only when the ``connect`` handler
    returns, so the slow ``custom_dirs`` / ``ytdl_options_changed`` emits must
    not be awaited inline -- on a large library ``get_custom_dirs()`` globs the
    whole download tree for over 100s, which would delay the handshake past the
    engine.io ping window. They are dispatched as a background task instead; the
    handler returns right after the four fast events and the dir list arrives a
    moment later."""
    emitted = []

    async def fake_emit(event, data=None, to=None):
        emitted.append((event, data))

    slow = {}

    # A directory walk (invoked via run_in_executor, so sync), so we can assert
    # it ran off the handler and that its event is emitted once the background
    # task finishes.
    def slow_get_custom_dirs():
        slow['called'] = True
        return {"download_dir": ["", "a"], "audio_download_dir": ["", "a"]}

    created = []

    def spy_create_task(coro, *, name=None):
        created.append(name)
        return asyncio.ensure_future(coro)

    monkeypatch.setattr(main.sio, 'emit', fake_emit)
    monkeypatch.setattr(main.bg_tasks, 'create_task', spy_create_task)
    monkeypatch.setattr(main, 'submgr', MagicMock(list_all=MagicMock(return_value=[])))
    monkeypatch.setattr(main.config, 'CUSTOM_DIRS', True)
    monkeypatch.setattr(main.config, 'YTDL_OPTIONS_FILE', '')
    monkeypatch.setattr(main, 'get_custom_dirs', slow_get_custom_dirs)

    await main.connect('sid-1', {})

    # The handler returned without waiting on the slow walk (ACK went out first).
    assert 'called' not in slow
    # ...and it was dispatched as a background task.
    assert any(n and n.startswith('connect_finish_') for n in created)
    # Fast events are already out; the slow one is not (yet).
    fast = [e for e, _ in emitted]
    assert 'configuration' in fast and 'custom_dirs' not in fast

    # Let the background task run (executor round-trip needs a real time slice):
    # the dir list arrives after the handshake.
    await asyncio.sleep(0.05)
    slow_events = [e for e, _ in emitted]
    assert slow.get('called') is True
    assert 'custom_dirs' in slow_events
    # ...and only after the four fast events.
    assert slow_events.index('custom_dirs') > slow_events.index('configuration')


@pytest.mark.asyncio
async def test_add_passes_an_ios_height_through(mock_dqueue):
    resp = await main.add(_json_request(_valid_video_add_body(format="ios", quality="720")))
    assert resp.status == 200
    assert _selection(mock_dqueue.add.await_args.args[1]) == ("video", "auto", "ios", "720")


@pytest.mark.asyncio
async def test_add_ignores_a_codec_on_a_type_that_has_none(mock_dqueue):
    resp = await main.add(_json_request(
        _valid_video_add_body(download_type="audio", codec="bogus", format="mp3", quality="320")
    ))
    assert resp.status == 200
    assert _selection(mock_dqueue.add.await_args.args[1]) == ("audio", "auto", "mp3", "320")


@pytest.mark.asyncio
async def test_add_rejects_a_value_the_catalog_does_not_offer(mock_dqueue):
    with pytest.raises(web.HTTPBadRequest, match="quality must be one of"):
        await main.add(_json_request(_valid_video_add_body(download_type="audio", format="flac", quality="320")))
    mock_dqueue.add.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_with_only_a_url_downloads_the_best_video(mock_dqueue):
    # Documented for integration authors on the wiki's "Sending links" page.
    resp = await main.add(_json_request({"url": "https://example.com/v"}))
    assert resp.status == 200
    assert _selection(mock_dqueue.add.await_args.args[1]) == ("video", "auto", "any", "best")


@pytest.mark.asyncio
async def test_subscribe_reads_string_booleans(mock_dqueue, monkeypatch):
    # add_subscription stores bool(value), so a string 'false' used to enable
    # chapter splitting and auto start on every future download.
    monkeypatch.setattr(main.submgr, "add_subscription", AsyncMock(return_value={"status": "ok"}))
    req = _json_request({
        **_valid_video_add_body(), "check_interval_minutes": 60,
        "split_by_chapters": "false", "auto_start": "false", "sponsorblock": "true",
    })
    await main.subscribe(req)
    kwargs = main.submgr.add_subscription.await_args.kwargs
    assert kwargs["options"].split_by_chapters is False
    assert kwargs["options"].auto_start is False
    assert kwargs["options"].sponsorblock is True


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,message", [
    ("custom_name_prefix", 7, "'custom_name_prefix' must be a string"),
    ("folder", ["a"], "'folder' must be a string"),
    ("auto_start", "maybe", "auto_start must be a boolean"),
    ("playlist_item_limit", -1, "playlist_item_limit must not be negative"),
])
async def test_add_refuses_malformed_fields_with_400(mock_dqueue, field, value, message):
    with pytest.raises(web.HTTPBadRequest, match=message):
        await main.add(_json_request(_valid_video_add_body(**{field: value})))
    mock_dqueue.add.assert_not_awaited()


@pytest.mark.asyncio
async def test_browse_refuses_negative_item_limit(mock_dqueue):
    with pytest.raises(web.HTTPBadRequest, match="playlist_item_limit must not be negative"):
        await main.browse(_json_request({"url": "https://example.com/list", "playlist_item_limit": -3}))


@pytest.mark.parametrize("content_type, sandboxed", [
    ("video/mp4", False),
    ("audio/mpeg", False),
    ("image/jpeg", False),
    ("image/webp", False),
    ("image/svg+xml", True),
    ("application/xml", True),
    ("text/html", True),
    ("text/plain", True),
    ("application/octet-stream", True),
])
def test_downloads_that_can_run_scripts_are_sandboxed(content_type, sandboxed):
    assert main._sandbox_download(content_type) is sandboxed


@pytest.mark.asyncio
@pytest.mark.parametrize("name, first, revalidated", [
    ("clip.mp4", None, ""),
    ("song.mp3", None, ""),
    ("cover.jpg", None, ""),
    ("drawing.svg", "sandbox", "sandbox"),
    ("feed.xml", "sandbox", "sandbox"),
    ("clip.mp4.gz", "sandbox", "sandbox"),
    ("no_extension", "sandbox", "sandbox"),
])
async def test_revalidated_download_keeps_its_policy(tmp_path, name, first, revalidated):
    """Issue #1150: a browser merges a 304's headers into its cached copy, so a
    'sandbox' policy on a video's 304 stopped it from playing a second time."""
    (tmp_path / name).write_bytes(b"content")
    app = web.Application()
    app.router.add_static(main.config.URL_PREFIX + "download/", tmp_path)
    app.on_response_prepare.append(main.download_headers)

    async with TestClient(TestServer(app)) as client:
        url = f"{main.config.URL_PREFIX}download/{name}"
        full = await client.get(url)
        assert full.status == 200
        assert full.headers.get("Content-Security-Policy") == first

        cached = await client.get(url, headers={"If-None-Match": full.headers["ETag"]})
        assert cached.status == 304
        assert cached.headers.get("Content-Security-Policy") == revalidated
        assert cached.headers["X-Content-Type-Options"] == "nosniff"


def test_the_ui_dev_server_passes_every_route_on():
    # `pnpm start` serves the UI from the Angular dev server and passes the
    # backend's routes on to a MeTube on port 8081, as ui/proxy.conf.json
    # lists them. A route missing from that list is answered by the dev server
    # with the UI's index page.
    proxy_conf = Path(__file__).resolve().parents[2] / "ui" / "proxy.conf.json"
    passed_on = {path for entry in json.loads(proxy_conf.read_text()) for path in entry["context"]}

    served = set()
    for resource in main.app.router.resources():
        info = resource.get_info()
        path = info.get("path") or info.get("formatter") or info.get("prefix") or ""
        served.add("/" + path.strip("/").split("/")[0])
    # The UI's own files, which the dev server serves itself.
    served -= {"/", "/robots.txt"}

    assert served, "no routes found"
    assert served <= passed_on, f"add to ui/proxy.conf.json: {sorted(served - passed_on)}"
    assert passed_on <= served, f"remove from ui/proxy.conf.json: {sorted(passed_on - served)}"


@pytest.mark.asyncio
async def test_custom_logo_returns_404_when_not_configured(monkeypatch):
    monkeypatch.setattr(main.config, "CUSTOM_LOGO", "")
    req = MagicMock(spec=web.Request)
    resp = await main.custom_logo(req)
    assert resp.status == 404


@pytest.mark.asyncio
async def test_custom_logo_serves_file(tmp_path, monkeypatch):
    logo = tmp_path / "logo.png"
    logo.write_bytes(b"PNGDATA")
    monkeypatch.setattr(main.config, "CUSTOM_LOGO", str(logo))
    req = MagicMock(spec=web.Request)
    resp = await main.custom_logo(req)
    assert isinstance(resp, web.FileResponse)
    assert str(resp._path) == str(logo)


@pytest.mark.asyncio
async def test_custom_logo_redirects_for_url(monkeypatch):
    monkeypatch.setattr(main.config, "CUSTOM_LOGO", "https://example.com/logo.png")
    req = MagicMock(spec=web.Request)
    resp = await main.custom_logo(req)
    assert resp.status == 302
    assert resp.headers["Location"] == "https://example.com/logo.png"


@pytest.mark.asyncio
async def test_custom_css_returns_404_when_not_configured(monkeypatch):
    monkeypatch.setattr(main.config, "CUSTOM_CSS", "")
    req = MagicMock(spec=web.Request)
    resp = await main.custom_css(req)
    assert resp.status == 404


@pytest.mark.asyncio
async def test_custom_css_serves_file(tmp_path, monkeypatch):
    css = tmp_path / "custom.css"
    css.write_text("body { background: black; }")
    monkeypatch.setattr(main.config, "CUSTOM_CSS", str(css))
    req = MagicMock(spec=web.Request)
    resp = await main.custom_css(req)
    assert isinstance(resp, web.FileResponse)
    assert str(resp._path) == str(css)


@pytest.mark.asyncio
async def test_custom_css_redirects_for_url(monkeypatch):
    monkeypatch.setattr(main.config, "CUSTOM_CSS", "https://example.com/theme.css")
    req = MagicMock(spec=web.Request)
    resp = await main.custom_css(req)
    assert resp.status == 302
    assert resp.headers["Location"] == "https://example.com/theme.css"
