"""ffmpeg must connect under the same SSRF guard as the rest of a download.

ffmpeg itself is not needed here: the proxy is driven over sockets, and the
``FFmpegFD`` tests capture the command it would have run.
"""

from __future__ import annotations

import http.client
import http.server
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import yt_dlp
from yt_dlp.downloader import external

import ffmpeg_guard
import url_guard
import ytdl  # noqa: F401 -- a download gets the guard by importing this

BODY = b"segment" * 1000


class _Origin(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://10.0.0.1/secret")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        if self.path.startswith("/chunked"):
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n%b\r\n" % (len(BODY), BODY))
            if self.path == "/chunked":
                self.wfile.write(b"0\r\n\r\n")
            self.close_connection = True
            return
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)


class _GuardTestCase(unittest.TestCase):
    def setUp(self):
        original = socket.getaddrinfo
        self.addCleanup(lambda: setattr(socket, "getaddrinfo", original))
        patcher = mock.patch("url_guard.urllib.request.getproxies", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self):
        """An origin on loopback: internal, unless its endpoint is allowed."""
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Origin)
        server.requests = []
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server


class ProxyTests(_GuardTestCase):
    def setUp(self):
        super().setUp()
        self.public, self.internal = self.serve(), self.serve()
        self.public_url = f"http://127.0.0.1:{self.public.server_port}"
        self.internal_url = f"http://127.0.0.1:{self.internal.server_port}"
        proxy = ffmpeg_guard._guarded_proxy({("127.0.0.1", self.public.server_port)})
        self.port = int(proxy.__enter__().rsplit(":", 1)[1])
        self.addCleanup(proxy.__exit__, None, None, None)

    def get(self, url, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", url, headers=headers or {})
        return connection.getresponse()

    def tunnel(self, server):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.set_tunnel("127.0.0.1", server.server_port)
        connection.request("GET", "/a.ts")
        return connection.getresponse()

    def test_allowed_request_is_forwarded(self):
        response = self.get(
            f"{self.public_url}/a.ts?x=1&y=/b?c",
            {"Range": "bytes=0-", "Cookie": "k=v", "Proxy-Authorization": "secret"})
        self.assertEqual((response.status, response.read()), (200, BODY))
        (path, headers), = self.public.requests
        self.assertEqual(path, "/a.ts?x=1&y=/b?c")
        self.assertEqual(headers["Host"], f"127.0.0.1:{self.public.server_port}")
        self.assertEqual((headers["Range"], headers["Cookie"]), ("bytes=0-", "k=v"))
        self.assertNotIn("Proxy-Authorization", headers)

    def test_internal_request_is_refused(self):
        self.assertEqual(self.get(f"{self.internal_url}/a.ts").status, 502)
        self.assertEqual(self.internal.requests, [])

    def test_allowed_tunnel(self):
        self.assertEqual(self.tunnel(self.public).read(), BODY)

    def test_internal_tunnel_is_refused(self):
        with self.assertRaises(OSError):
            self.tunnel(self.internal)
        self.assertEqual(self.internal.requests, [])

    def test_redirect_is_left_to_ffmpeg(self):
        # Followed here, it would be a request ffmpeg's next one is not checked for.
        response = self.get(f"{self.public_url}/redirect")
        self.assertEqual((response.status, response.headers["Location"]), (302, "http://10.0.0.1/secret"))

    def test_chunked_response(self):
        self.assertEqual(self.get(f"{self.public_url}/chunked").read(), BODY)

    def test_response_cut_short_does_not_look_complete(self):
        with self.assertRaises(http.client.IncompleteRead):
            self.get(f"{self.public_url}/chunked-cut").read()

    def test_non_http_url_is_refused(self):
        self.assertEqual(self.get("ftp://example.com/a").status, 502)

    def test_other_threads_stay_unguarded(self):
        # The main process must still be able to reach what it is told to.
        self.get(f"{self.internal_url}/a.ts")
        self.assertIsNone(url_guard.active_endpoints())


class RequestTargetTests(unittest.TestCase):
    def test_request_target(self):
        for url, target in {
            "http://h": "/",
            "http://h/a/b;c?d=e%20f&g=/": "/a/b;c?d=e%20f&g=/",
            "http://h?q=/x": "/?q=/x",
            "http://h/\u00c3\u00a9.ts": "/%C3%A9.ts",  # raw UTF-8, read as latin-1
        }.items():
            with self.subTest(url=url):
                self.assertEqual(ffmpeg_guard._request_target(url), target)


class FFmpegCommandTests(_GuardTestCase):
    """What ffmpeg is started with, through yt-dlp's own ``FFmpegFD``."""

    def run_ffmpeg(self, info=None, params=None, environ=None):
        started = []

        def fake_init(self, args, *remaining, env=None, **kwargs):
            started.append((args, env))
            subprocess.Popen.__init__(self, [sys.executable, "-S", "-c", ""], env=env, **kwargs)

        info = {"url": "https://example.com/a.m3u8", "protocol": "m3u8", "ext": "mp4", **(info or {})}
        with tempfile.TemporaryDirectory() as tmp, \
                yt_dlp.YoutubeDL({"quiet": True, **(params or {})}) as ydl, \
                mock.patch.dict(os.environ, environ or {}), \
                mock.patch.object(yt_dlp.utils.Popen, "__init__", fake_init), \
                mock.patch.object(external, "FFmpegPostProcessor") as ffpp:
            ffpp.return_value.executable = "ffmpeg"
            ffpp.return_value._ffmpeg_filename_argument = lambda name: name
            downloader = external.FFmpegFD(ydl, ydl.params)
            downloader._call_downloader(os.path.join(tmp, "out"), info)
            self.assertIs(downloader.params, ydl.params)
        (args, env), = started
        return args, env

    def whitelists(self, args):
        return [args[i + 1] for i, arg in enumerate(args) if arg == "-protocol_whitelist"]

    def test_guarded_ffmpeg_gets_the_proxy(self):
        with url_guard.socket_guard_scope():
            args, env = self.run_ffmpeg()
        self.assertRegex(env["http_proxy"], r"^http://127\.0\.0\.1:\d+$")
        self.assertEqual(self.whitelists(args), [ffmpeg_guard._HTTP_PROTOCOLS])

    def test_process_wide_guard_counts(self):
        url_guard.install_socket_guard()
        self.assertIn("127.0.0.1", self.run_ffmpeg()[1]["http_proxy"])

    def test_no_proxy_is_dropped(self):
        # ffmpeg would connect directly to what it lists.
        with url_guard.socket_guard_scope():
            env = self.run_ffmpeg(environ={"no_proxy": "10.0.0.5", "NO_PROXY": "10.0.0.5"})[1]
        self.assertFalse({"no_proxy", "NO_PROXY"} & set(env))

    def test_unguarded_ffmpeg_is_left_alone(self):
        # ALLOW_PRIVATE_ADDRESSES: no guard is installed at all.
        with url_guard.socket_guard_scope(allow_private=True):
            args, env = self.run_ffmpeg(params={"proxy": "http://10.1.2.3:3128"}, environ={"no_proxy": "x"})
        self.assertEqual((env["http_proxy"], env["no_proxy"]), ("http://10.1.2.3:3128", "x"))
        self.assertEqual(self.whitelists(args), [])

    def test_operator_http_proxy_is_kept(self):
        with url_guard.socket_guard_scope():
            env = self.run_ffmpeg(params={"proxy": "http://10.1.2.3:3128"})[1]
        self.assertEqual(env["http_proxy"], "http://10.1.2.3:3128")

    def test_proxy_ffmpeg_cannot_use_is_replaced(self):
        # ffmpeg ignores these and connects directly.
        for proxy in ("socks5://10.1.2.3:1080", "https://10.1.2.3:3128", ""):
            with self.subTest(proxy=proxy), url_guard.socket_guard_scope():
                self.assertIn("127.0.0.1", self.run_ffmpeg(params={"proxy": proxy})[1]["http_proxy"])

    def test_every_format_is_restricted(self):
        formats = [{"url": f"https://example.com/{i}", "protocol": "https",
                    "downloader_options": {"ffmpeg_args": ["-re"]} if i else {}} for i in range(2)]
        with url_guard.socket_guard_scope():
            args = self.run_ffmpeg({"requested_formats": formats})[0]
        self.assertEqual(len(self.whitelists(args)), 2)
        self.assertIn("-re", args)

    def test_direct_scheme_host_is_checked(self):
        for scheme in ("rtmp", "ftp"):
            info = {"url": f"{scheme}://media.example/x", "protocol": scheme, "ext": "flv"}
            for address, refused in (("10.0.0.5", True), ("8.8.8.8", False)):
                found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]
                with self.subTest(scheme=scheme, address=address), url_guard.socket_guard_scope(), \
                        mock.patch("url_guard._real_getaddrinfo", return_value=found):
                    if refused:
                        with self.assertRaises(yt_dlp.utils.DownloadError):
                            self.run_ffmpeg(info)
                    else:
                        self.run_ffmpeg(info)

    def test_other_schemes_are_refused(self):
        for url in ("file:///etc/passwd", "/etc/passwd", "concat:/etc/passwd", "tcp://8.8.8.8:80", "udp://8.8.8.8:80"):
            with self.subTest(url=url), url_guard.socket_guard_scope(), \
                    self.assertRaises(yt_dlp.utils.DownloadError):
                self.run_ffmpeg({"url": url})


if __name__ == "__main__":
    unittest.main()
