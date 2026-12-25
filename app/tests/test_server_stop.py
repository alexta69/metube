"""Stopping the real server, run as a process of its own."""

from __future__ import annotations

import asyncio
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


async def test_a_stop_does_not_wait_for_an_open_page(tmp_path):
    """An open page holds a websocket, which never ends by itself.

    aiohttp waits for the requests it is answering before it stops, 60 s by
    default, and the downloads are stopped only after that: with a page open
    a container was killed first.
    """
    downloads = tmp_path / "downloads"
    state = tmp_path / "state"
    downloads.mkdir()
    state.mkdir()
    port = _free_port()
    url = f"http://127.0.0.1:{port}/"
    env = dict(
        os.environ,
        DOWNLOAD_DIR=str(downloads), TEMP_DIR=str(downloads), STATE_DIR=str(state),
        HOST="127.0.0.1", PORT=str(port),
    )
    server = subprocess.Popen(
        [sys.executable, str(_MAIN)], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with aiohttp.ClientSession() as session:
            await _serving(session, url, server)
            async with session.ws_connect(url + "socket.io/?EIO=4&transport=websocket") as page:
                opened = await page.receive(timeout=10)
                assert opened.type == aiohttp.WSMsgType.TEXT, opened

                server.send_signal(signal.SIGTERM)
                try:
                    status = await asyncio.to_thread(server.wait, _STOP_LIMIT_SECONDS)
                except subprocess.TimeoutExpired:
                    pytest.fail(f"still running {_STOP_LIMIT_SECONDS} s after SIGTERM with a page connected")
        assert status == 0
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()
