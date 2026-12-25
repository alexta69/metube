"""Integration tests for ``PersistentQueue`` using the JSON state store."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import shelve
import tempfile
import unittest
from unittest.mock import patch

from ytdl import DownloadInfo, PersistentQueue


class _FakeDownload:
    __slots__ = ("info",)

    def __init__(self, info: DownloadInfo):
        self.info = info


def _make_info(url: str = "https://example.com/v") -> DownloadInfo:
    return DownloadInfo(
        id="id1",
        title="Title",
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
    )


def _create_legacy_shelf(path: str, *infos: DownloadInfo) -> None:
    with shelve.open(path, "c") as shelf:
        for info in infos:
            shelf[info.url] = info


class PersistentQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_put_get_delete_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            pq = PersistentQueue("queue", path)
            dl = _FakeDownload(_make_info("http://a.example"))
            await pq.put(dl)
            self.assertTrue(os.path.exists(path + ".json"))
            self.assertTrue(pq.exists("http://a.example"))
            self.assertFalse(pq.empty())
            got = pq.get("http://a.example")
            self.assertEqual(got.info.url, "http://a.example")
            await pq.delete("http://a.example")
            self.assertFalse(pq.exists("http://a.example"))

    async def test_saved_items_sorted_by_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            pq = PersistentQueue("queue", path)
            a = _FakeDownload(_make_info("http://first.example"))
            b = _FakeDownload(_make_info("http://second.example"))
            a.info.timestamp = 100
            b.info.timestamp = 200
            await pq.put(a)
            await pq.put(b)
            keys = [k for k, _ in pq.saved_items()]
            self.assertEqual(keys, ["http://first.example", "http://second.example"])

    async def test_load_restores_from_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            pq1 = PersistentQueue("queue", path)
            await pq1.put(_FakeDownload(_make_info("http://load.example")))
            pq2 = PersistentQueue("queue", path)
            pq2.load()
            self.assertTrue(pq2.exists("http://load.example"))

    def test_load_imports_legacy_shelve(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            _create_legacy_shelf(path, _make_info("http://legacy.example"))
            pq = PersistentQueue("queue", path)
            pq.load()
            self.assertTrue(pq.exists("http://legacy.example"))
            self.assertTrue(os.path.exists(path + ".json"))

    async def test_queue_persists_only_compact_entry_subset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            pq = PersistentQueue("queue", path)
            info = _make_info("http://entry.example")
            info.entry = {
                "playlist_index": "01",
                "playlist_title": "Playlist",
                "channel_index": "02",
                "channel_title": "Channel",
                "formats": [{"id": "huge"}],
                "description": "very large payload",
            }
            await pq.put(_FakeDownload(info))

            with open(path + ".json", encoding="utf-8") as f:
                payload = json.load(f)

            record = payload["items"][0]["info"]
            self.assertEqual(
                record["entry"],
                {
                    "playlist_index": "01",
                    "playlist_title": "Playlist",
                    "channel_index": "02",
                    "channel_title": "Channel",
                },
            )
            self.assertNotIn("formats", record["entry"])
            self.assertNotIn("description", record["entry"])

    async def test_completed_queue_persists_only_failed_retry_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "completed")
            pq = PersistentQueue("completed", path)
            info = _make_info("http://done.example")
            info.status = "error"
            info.percent = 88
            info.speed = 123
            info.eta = 9
            info.entry = {
                "playlist_index": "01",
                "playlist_title": "Playlist",
                "formats": [{"id": "huge"}],
            }
            info.filename = "done.mp4"
            await pq.put(_FakeDownload(info))

            with open(path + ".json", encoding="utf-8") as f:
                payload = json.load(f)

            record = payload["items"][0]["info"]
            self.assertEqual(
                record["entry"],
                {
                    "playlist_index": "01",
                    "playlist_title": "Playlist",
                },
            )
            self.assertNotIn("percent", record)
            self.assertNotIn("speed", record)
            self.assertNotIn("eta", record)
            self.assertEqual(record["filename"], "done.mp4")

            info.status = "finished"
            await pq.put(_FakeDownload(info))
            with open(path + ".json", encoding="utf-8") as f:
                payload = json.load(f)
            self.assertNotIn("entry", payload["items"][0]["info"])

    def test_invalid_json_is_quarantined_and_legacy_is_imported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            _create_legacy_shelf(path, _make_info("http://legacy.example"))
            with open(path + ".json", "w", encoding="utf-8") as f:
                f.write("{not valid json")

            pq = PersistentQueue("queue", path)
            pq.load()

            self.assertTrue(pq.exists("http://legacy.example"))
            self.assertTrue(
                any(name.startswith("queue.json.invalid.") for name in os.listdir(tmp))
            )

    def test_unreadable_records_are_skipped_not_fatal(self):
        # The completed queue loads as the server starts, so one record that
        # raised here stopped every start until the file was edited by hand.
        good = {
            "id": "id1",
            "title": "Title",
            "url": "https://example.com/good",
            "quality": "best",
            "download_type": "video",
            "codec": "auto",
            "format": "any",
            "status": "finished",
            "timestamp": 5,
        }

        def without(field):
            return {k: v for k, v in good.items() if k != field}

        unreadable = [
            {"key": "https://example.com/null", "info": None},
            {"key": "https://example.com/no-timestamp", "info": without("timestamp")},
            {"key": "https://example.com/bad-timestamp", "info": {**good, "timestamp": "soon"}},
            {"key": "https://example.com/no-url", "info": without("url")},
            {"key": "https://example.com/no-title", "info": without("title")},
            {
                "key": "https://example.com/bad-marker",
                "info": {**good, "error": {"__metube_datetime__": "not a date"}},
            },
            {"key": ["not", "a", "string"], "info": good},
            {"info": good},
            "not an item",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "completed")
            with open(path + ".json", "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 2,
                        "kind": "persistent_queue:completed",
                        "items": [*unreadable[:4], {"key": good["url"], "info": good}, *unreadable[4:]],
                    },
                    f,
                )

            pq = PersistentQueue("completed", path)
            with self.assertLogs("ytdl", level="WARNING") as logs:
                pq.load()

            self.assertEqual(list(pq.dict), [good["url"]])
            self.assertEqual(pq.get(good["url"]).info.title, "Title")
            self.assertEqual(len(logs.records), len(unreadable))
            # The file is left holding only what loaded, so the next start is quiet.
            with open(path + ".json", encoding="utf-8") as f:
                self.assertEqual([item["key"] for item in json.load(f)["items"]], [good["url"]])

    def test_loading_old_json_rewrites_to_compact_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            with open(path + ".json", "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "kind": "persistent_queue:queue",
                        "items": [
                            {
                                "key": "http://legacy-json.example",
                                "info": {
                                    "id": "id1",
                                    "title": "Title",
                                    "url": "http://legacy-json.example",
                                    "quality": "best",
                                    "download_type": "video",
                                    "codec": "auto",
                                    "format": "any",
                                    "folder": "",
                                    "custom_name_prefix": "",
                                    "playlist_item_limit": 0,
                                    "split_by_chapters": False,
                                    "chapter_template": "",
                                    "subtitle_language": "en",
                                    "subtitle_mode": "prefer_manual",
                                    "status": "pending",
                                    "timestamp": 1,
                                    "entry": {
                                        "playlist_index": "01",
                                        "playlist_title": "Playlist",
                                        "formats": [{"id": "huge"}],
                                    },
                                    "percent": 15,
                                    "speed": 20,
                                    "eta": 30,
                                },
                            }
                        ],
                    },
                    f,
                )

            pq = PersistentQueue("queue", path)
            pq.load()

            with open(path + ".json", encoding="utf-8") as f:
                payload = json.load(f)

            record = payload["items"][0]["info"]
            self.assertEqual(payload["schema_version"], 2)
            self.assertEqual(record["entry"], {"playlist_index": "01", "playlist_title": "Playlist"})
            self.assertNotIn("percent", record)
            self.assertNotIn("speed", record)
            self.assertNotIn("eta", record)

    async def test_put_rollbacks_in_memory_queue_when_state_write_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            pq = PersistentQueue("queue", path)
            dl = _FakeDownload(_make_info("http://rollback.example"))
            self.assertFalse(pq.exists("http://rollback.example"))

            orig_save = __import__("state_store").AtomicJsonStore.save

            def bad_save(store, data):
                if store.path == path + ".json":
                    raise OSError("simulated shelf failure")
                return orig_save(store, data)

            with patch("ytdl.AtomicJsonStore.save", bad_save):
                with self.assertRaises(OSError):
                    await pq.put(dl)

            self.assertFalse(pq.exists("http://rollback.example"))

    async def test_put_rollbacks_to_previous_download_when_replace_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "queue")
            pq = PersistentQueue("queue", path)
            first = _FakeDownload(_make_info("http://same.example"))
            second = _FakeDownload(_make_info("http://same.example"))
            second.info.title = "Replaced title"
            await pq.put(first)

            orig_save = __import__("state_store").AtomicJsonStore.save

            def bad_save(store, data):
                if store.path == path + ".json":
                    raise OSError("simulated shelf failure")
                return orig_save(store, data)

            with patch("ytdl.AtomicJsonStore.save", bad_save):
                with self.assertRaises(OSError):
                    await pq.put(second)

            self.assertEqual(pq.get("http://same.example").info.title, "Title")


class StateWriteOffEventLoopTests(unittest.IsolatedAsyncioTestCase):
    """State writes fsync twice; on a slow disk that must not stall the loop.

    Before this, put()/delete() wrote inline, so a queue mutation blocked every
    other request the server was serving for as long as the filesystem took.
    See issue #980.
    """

    async def test_save_runs_off_the_event_loop_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            pq = PersistentQueue("queue", os.path.join(tmp, "queue"))
            self.addCleanup(pq.close)
            loop_thread = threading.get_ident()
            save_threads = []

            orig_save = __import__("state_store").AtomicJsonStore.save

            def recording_save(store, data):
                save_threads.append(threading.get_ident())
                return orig_save(store, data)

            with patch("ytdl.AtomicJsonStore.save", recording_save):
                await pq.put(_FakeDownload(_make_info("http://a.example")))

            self.assertEqual(len(save_threads), 1)
            self.assertNotEqual(save_threads[0], loop_thread)

    async def test_a_slow_write_does_not_stall_other_coroutines(self):
        with tempfile.TemporaryDirectory() as tmp:
            pq = PersistentQueue("queue", os.path.join(tmp, "queue"))
            self.addCleanup(pq.close)
            orig_save = __import__("state_store").AtomicJsonStore.save

            def slow_save(store, data):
                time.sleep(0.3)
                return orig_save(store, data)

            ticks = 0

            async def ticker():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.01)
                    ticks += 1

            ticking = asyncio.create_task(ticker())
            try:
                with patch("ytdl.AtomicJsonStore.save", slow_save):
                    await pq.put(_FakeDownload(_make_info("http://a.example")))
            finally:
                ticking.cancel()

            # An inline write would have starved the loop for the whole 0.3s and
            # left ticks at 0.
            self.assertGreater(ticks, 5)
            self.assertTrue(pq.exists("http://a.example"))


class DeferredSavesTests(unittest.IsolatedAsyncioTestCase):
    """Every put() and delete() rewrites the whole state file. An operation on
    many downloads -- adding a playlist, clearing the completed list -- did
    that once per download: a thousand rewrites of a file of up to a thousand
    records. Inside deferred_saves() the changes share a write."""

    def _queue(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pq = PersistentQueue("queue", os.path.join(tmp.name, "queue"))
        self.addCleanup(pq.close)
        return pq

    def _count_saves(self, fail=lambda: False):
        saves = []
        orig_save = __import__("state_store").AtomicJsonStore.save

        def save(store, data):
            if fail():
                raise OSError("simulated full disk")
            saves.append([item["key"] for item in data["items"]])
            return orig_save(store, data)

        patcher = patch("ytdl.AtomicJsonStore.save", save)
        patcher.start()
        self.addCleanup(patcher.stop)
        return saves

    @staticmethod
    def _on_disk(pq):
        with open(pq.path, encoding="utf-8") as f:
            return [item["key"] for item in json.load(f)["items"]]

    async def test_changes_inside_share_one_save_on_the_way_out(self):
        pq = self._queue()
        saves = self._count_saves()
        urls = [f"http://example.com/{i}" for i in range(50)]

        async with pq.deferred_saves():
            for url in urls:
                await pq.put(_FakeDownload(_make_info(url)))
            await pq.delete(urls[0])
            # Readers see each change at once; only the write waits.
            self.assertTrue(pq.exists(urls[1]))
            self.assertFalse(pq.exists(urls[0]))
            self.assertEqual(saves, [])

        self.assertEqual(saves, [urls[1:]])
        self.assertEqual(self._on_disk(pq), urls[1:])

        # Outside, a change is on disk before put() returns, as before.
        await pq.put(_FakeDownload(_make_info("http://example.com/after")))
        self.assertEqual(len(saves), 2)
        self.assertEqual(self._on_disk(pq)[-1], "http://example.com/after")

    async def test_nothing_changed_means_nothing_written(self):
        pq = self._queue()
        saves = self._count_saves()
        async with pq.deferred_saves():
            await pq.delete("http://example.com/not-there")
        self.assertEqual(saves, [])

    async def test_a_change_that_waits_still_gives_other_tasks_a_turn(self):
        # The write was where a long run of changes let the rest of the
        # server in. Without one, adding a 20,000-video channel held
        # everything else up for seconds, the request to cancel it included.
        pq = self._queue()
        turns = 0

        async def other_task():
            nonlocal turns
            while True:
                await asyncio.sleep(0)
                turns += 1

        other = asyncio.create_task(other_task())
        try:
            async with pq.deferred_saves():
                for i in range(50):
                    await pq.put(_FakeDownload(_make_info(f"http://example.com/{i}")))
                self.assertGreater(turns, 40)
        finally:
            other.cancel()

    async def test_a_change_from_elsewhere_waits_with_the_block(self):
        # A download finishing while a playlist is being added, say. Written
        # on its own, it would put the block's half-made changes on disk.
        pq = self._queue()
        saves = self._count_saves()
        async with pq.deferred_saves():
            await pq.put(_FakeDownload(_make_info("http://example.com/in-block")))
            await asyncio.create_task(pq.put(_FakeDownload(_make_info("http://example.com/elsewhere"))))
            self.assertEqual(saves, [])
        self.assertEqual(saves, [["http://example.com/in-block", "http://example.com/elsewhere"]])

    async def test_leaving_an_inner_block_saves_without_waiting_for_the_outer(self):
        # Blocks nest when a playlist holds playlists. What sits between the
        # inner ones (fetching each one's cover) can be slow, and should not
        # hold the downloads already added out of the file.
        pq = self._queue()
        saves = self._count_saves()
        async with pq.deferred_saves():
            async with pq.deferred_saves():
                await pq.put(_FakeDownload(_make_info("http://example.com/inner")))
            self.assertEqual(len(saves), 1)
            await pq.put(_FakeDownload(_make_info("http://example.com/outer")))
            self.assertEqual(len(saves), 1)
        self.assertEqual(len(saves), 2)

    async def _cancel(self, task):
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def _saved_then_restarted(self, urls):
        pq = self._queue()
        for url in urls:
            await pq.put(_FakeDownload(_make_info(url)))
        restarted = PersistentQueue("queue", pq.legacy_path)
        self.addCleanup(restarted.close)
        return restarted

    async def test_a_canceled_restore_leaves_the_file_alone_for_good(self):
        # The server stopping while it is still restoring the saved queue:
        # memory then holds fewer downloads than the file, and writing it out
        # would drop the rest.
        urls = [f"http://example.com/{i}" for i in range(3)]
        restarted = await self._saved_then_restarted(urls)
        saves = self._count_saves()

        async def restore():
            async with restarted.deferred_saves(restoring=True):
                await restarted.put(_FakeDownload(_make_info(urls[0])))
                await asyncio.Event().wait()

        await self._cancel(asyncio.create_task(restore()))
        self.assertEqual(saves, [])

        # Nor does anything that happens in the server afterwards, as it stops.
        await restarted.put(_FakeDownload(_make_info("http://example.com/late")))
        restarted.close()
        self.assertEqual(saves, [])
        self.assertEqual(self._on_disk(restarted), urls)

    async def test_nothing_writes_the_file_while_the_saved_downloads_are_restored(self):
        # A cancel or a clear that arrives during the restore is a block of
        # its own on the same queue. Ending, it wrote the part restored so
        # far over the file, and a stop before the rest was back lost it.
        urls = [f"http://example.com/{i}" for i in range(3)]
        restarted = await self._saved_then_restarted(urls)
        saves = self._count_saves()
        go_on = asyncio.Event()

        async def restore():
            async with restarted.deferred_saves(restoring=True):
                await restarted.put(_FakeDownload(_make_info(urls[0])))
                await go_on.wait()
                await restarted.put(_FakeDownload(_make_info(urls[1])))
                await restarted.put(_FakeDownload(_make_info(urls[2])))

        restoring = asyncio.create_task(restore())
        await asyncio.sleep(0.01)
        async with restarted.deferred_saves():
            await restarted.delete(urls[0])
        self.assertEqual(saves, [])
        self.assertEqual(self._on_disk(restarted), urls)

        go_on.set()
        await restoring
        self.assertEqual(saves, [urls[1:]])

    async def test_close_writes_what_a_canceled_block_left_waiting(self):
        # The server stopping while a playlist is being added: its items are
        # in memory, some already downloading, and no later change will come
        # to take them to disk.
        pq = self._queue()
        urls = [f"http://example.com/{i}" for i in range(3)]
        await pq.put(_FakeDownload(_make_info(urls[0])))
        saves = self._count_saves()

        async def add_playlist():
            async with pq.deferred_saves():
                await pq.put(_FakeDownload(_make_info(urls[1])))
                await pq.put(_FakeDownload(_make_info(urls[2])))
                await asyncio.Event().wait()

        await self._cancel(asyncio.create_task(add_playlist()))
        self.assertEqual(saves, [])

        pq.close()
        self.assertEqual(saves, [urls])
        self.assertEqual(self._on_disk(pq), urls)

    async def test_close_writes_a_block_that_has_not_been_canceled_yet(self):
        # A background task, such as a subscription check adding what it
        # found, is canceled only after the queues are closed.
        pq = self._queue()
        saves = self._count_saves()

        async def add_playlist():
            async with pq.deferred_saves():
                await pq.put(_FakeDownload(_make_info("http://example.com/found")))
                await asyncio.Event().wait()

        adding = asyncio.create_task(add_playlist())
        await asyncio.sleep(0.01)
        pq.close()
        self.assertEqual(saves, [["http://example.com/found"]])

        await self._cancel(adding)
        self.assertEqual(saves, [["http://example.com/found"]])

    async def test_the_next_change_writes_what_a_canceled_block_left_waiting(self):
        # Something else than a stop canceled it, and the server runs on.
        pq = self._queue()
        saves = self._count_saves()

        async def add_playlist():
            async with pq.deferred_saves():
                await pq.put(_FakeDownload(_make_info("http://example.com/0")))
                await asyncio.Event().wait()

        await self._cancel(asyncio.create_task(add_playlist()))
        self.assertEqual(saves, [])

        await pq.put(_FakeDownload(_make_info("http://example.com/1")))
        self.assertEqual(saves, [["http://example.com/0", "http://example.com/1"]])

    async def test_a_failed_save_on_the_way_out_is_raised_and_retried_by_the_next(self):
        pq = self._queue()
        failing = [True]
        saves = self._count_saves(fail=lambda: failing[0])

        with self.assertRaises(OSError):
            async with pq.deferred_saves():
                await pq.put(_FakeDownload(_make_info("http://example.com/kept")))
        # Too late to take the change back: its download may have started.
        self.assertTrue(pq.exists("http://example.com/kept"))

        failing[0] = False
        async with pq.deferred_saves():
            pass
        self.assertEqual(saves, [["http://example.com/kept"]])

    async def test_a_failed_save_does_not_hide_the_error_that_ended_the_block(self):
        pq = self._queue()
        self._count_saves(fail=lambda: True)
        with self.assertRaises(KeyError), self.assertLogs("ytdl", level="ERROR"):
            async with pq.deferred_saves():
                await pq.put(_FakeDownload(_make_info("http://example.com/kept")))
                raise KeyError("the block's own failure")


if __name__ == "__main__":
    unittest.main()
