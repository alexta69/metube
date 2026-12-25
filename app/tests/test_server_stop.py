"""Stopping the real server, run as a process of its own."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import aiohttp
import pytest

_MAIN = Path(__file__).resolve().parents[1] / "main.py"

# A container runtime kills a stopping container after 10 s (Docker's
# default), and some after 5.
_STOP_LIMIT_SECONDS = 5


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _serving(session: aiohttp.ClientSession, url: str, server: subprocess.Popen) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if server.poll() is not None:
            pytest.fail(f"the server exited with status {server.returncode} before it served a request")
        try:
            async with session.get(url + "version") as response:
                if response.status == 200:
                    return
        except aiohttp.ClientError:
            await asyncio.sleep(0.1)
    pytest.fail("the server did not start serving")


@contextlib.contextmanager
def _server(tmp_path, **settings):
    """The real server on a free port, as (process, URL). Killed if still running."""
    downloads = tmp_path / "downloads"
    state = tmp_path / "state"
    downloads.mkdir()
    state.mkdir()
    port = _free_port()
    env = dict(
        os.environ,
        DOWNLOAD_DIR=str(downloads), TEMP_DIR=str(downloads), STATE_DIR=str(state),
        HOST="127.0.0.1", PORT=str(port), **settings,
    )
    server = subprocess.Popen(
        [sys.executable, str(_MAIN)], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield server, f"http://127.0.0.1:{port}/"
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()


async def _stopped(server: subprocess.Popen, while_what: str) -> int:
    server.send_signal(signal.SIGTERM)
    try:
        return await asyncio.to_thread(server.wait, _STOP_LIMIT_SECONDS)
    except subprocess.TimeoutExpired:
        pytest.fail(f"still running {_STOP_LIMIT_SECONDS} s after SIGTERM {while_what}")


async def test_a_stop_does_not_wait_for_an_open_page(tmp_path):
    """An open page holds a websocket, which never ends by itself.

    aiohttp waits for the requests it is answering before it stops, 60 s by
    default, and the downloads are stopped only after that: with a page open
    a container was killed first.
    """
    with _server(tmp_path) as (server, url):
        async with aiohttp.ClientSession() as session:
            await _serving(session, url, server)
            async with session.ws_connect(url + "socket.io/?EIO=4&transport=websocket") as page:
                opened = await page.receive(timeout=10)
                assert opened.type == aiohttp.WSMsgType.TEXT, opened
                status = await _stopped(server, "with a page connected")
        assert status == 0


async def test_a_second_stop_signal_does_not_break_the_stop(tmp_path):
    """Each signal raised GracefulExit, and the second one ended the shutdown
    partway: the server exited with status 1, and took 10 s over it."""
    with _server(tmp_path) as (server, url):
        async with aiohttp.ClientSession() as session:
            await _serving(session, url, server)
            # With a page open the stop takes a second, which the second
            # signal arrives in.
            async with session.ws_connect(url + "socket.io/?EIO=4&transport=websocket") as page:
                await page.receive(timeout=10)
                server.send_signal(signal.SIGTERM)
                await asyncio.sleep(0.3)
                status = await _stopped(server, "twice")
        assert status == 0


async def test_a_stop_does_not_wait_for_a_site_that_is_slow_to_answer(tmp_path):
    """yt-dlp looks a URL up in a thread, and a thread cannot be interrupted.

    The interpreter waited at exit for every such thread, so a server stopped
    while a site held its answer stayed until the site gave it or yt-dlp gave
    up, which is 20 s for each attempt.
    """
    asked = asyncio.Event()
    connections = []

    async def never_answers(reader, writer):
        connections.append(writer)
        asked.set()

    site = await asyncio.start_server(never_answers, "127.0.0.1", 0)
    site_url = f"http://127.0.0.1:{site.sockets[0].getsockname()[1]}/video.mp4"
    try:
        with _server(tmp_path, ALLOW_PRIVATE_ADDRESSES="true") as (server, url):
            async with aiohttp.ClientSession() as session:
                await _serving(session, url, server)
                add = asyncio.ensure_future(session.post(url + "add", json={
                    "url": site_url, "download_type": "video", "codec": "auto",
                    "format": "any", "quality": "best", "auto_start": False,
                }))
                try:
                    await asyncio.wait_for(asked.wait(), 20)
                    status = await _stopped(server, "with a URL being looked up")
                finally:
                    add.cancel()
                    await asyncio.gather(add, return_exceptions=True)
            assert status == 0
    finally:
        for connection in connections:
            connection.close()
        site.close()
        await site.wait_closed()
