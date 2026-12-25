"""Pytest configuration: set env and filesystem layout before importing ``main``."""

from __future__ import annotations

import ipaddress
import os
import socket
import tempfile
from pathlib import Path

import pytest


def _ensure_test_env() -> None:
    if os.environ.get("METUBE_TEST_ENV_READY"):
        return
    tmp = tempfile.mkdtemp(prefix="metube-pytest-")
    base = Path(tmp)
    browser = base / "ui" / "dist" / "metube" / "browser"
    browser.mkdir(parents=True)
    (browser / "index.html").write_text("<html><body></body></html>", encoding="utf-8")
    dl = base / "downloads"
    st = base / "state"
    dl.mkdir(parents=True)
    st.mkdir(parents=True)
    os.environ["DOWNLOAD_DIR"] = str(dl)
    os.environ["STATE_DIR"] = str(st)
    os.environ["TEMP_DIR"] = str(dl)
    os.environ["YTDL_OPTIONS"] = "{}"
    os.environ["YTDL_OPTIONS_FILE"] = ""
    os.environ["BASE_DIR"] = str(base)
    os.environ["LOGLEVEL"] = "INFO"
    os.environ["METUBE_TEST_ENV_READY"] = "1"


# What a host name in a test URL resolves to. Any public address will do:
# nothing connects to it.
_PUBLIC_ADDRESS = "8.8.8.8"


def _resolve_names_without_dns() -> None:
    """Resolve the host names in test URLs with no lookup.

    The URL guard resolves the host of every URL it is given, so a test that
    adds ``https://example.com/watch?v=1`` needed an answer from DNS: with
    none (offline, in a sandbox) some ninety tests failed. Names now resolve
    to one public address. An IP literal and ``localhost`` still go to the
    real resolver, and a name under ``.invalid`` fails, as it does in DNS.

    Called before ``url_guard`` is imported, which keeps the resolver it
    finds then.
    """
    if getattr(socket.getaddrinfo, "_metube_test_resolver", False):
        return
    real = socket.getaddrinfo

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        name = host.decode() if isinstance(host, bytes) else host
        if not name or name == "localhost":
            return real(host, port, family, type, proto, flags)
        try:
            ipaddress.ip_address(name.strip("[]").split("%")[0])
        except ValueError:
            pass
        else:
            return real(host, port, family, type, proto, flags)
        if name.rstrip(".").endswith(".invalid") or family == socket.AF_INET6:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        try:
            port = int(port or 0)
        except ValueError:
            port = socket.getservbyname(port)
        return [(socket.AF_INET, type or socket.SOCK_STREAM, proto or socket.IPPROTO_TCP,
                 "", (_PUBLIC_ADDRESS, port))]

    getaddrinfo._metube_test_resolver = True
    socket.getaddrinfo = getaddrinfo


_ensure_test_env()
_resolve_names_without_dns()


@pytest.fixture(autouse=True)
def _stays_in_its_process_group():
    """Fail a test that moves the test run into a process group of its own.

    A download starts with ``os.setpgrp()``, so that a cancel can signal it
    together with its children. A test that calls ``Download._download`` in
    the test process, without patching that out, does it to pytest. Started
    by a script or by make, pytest is then no longer in the terminal's
    foreground group, and Ctrl-C does not reach it.
    """
    if not hasattr(os, "getpgrp"):
        yield
        return
    group = os.getpgrp()
    yield
    if os.getpgrp() != group:
        os.setpgid(0, group)
        pytest.fail(
            "this test moved the test process into its own process group: "
            "patch ytdl.os.setpgrp where it calls Download._download itself"
        )
