"""Puts ffmpeg's own connections behind the SSRF guard.

yt-dlp hands some downloads to ffmpeg: every clip, live HLS and DASH streams,
and playlists its own downloader doesn't support. ffmpeg resolves names and
connects by itself, out of reach of ``url_guard``'s ``getaddrinfo`` guard, so a
playlist could lead it to an internal host.

While a guard is in force, ffmpeg is given an HTTP proxy that listens on
loopback for as long as ffmpeg runs, and connects under the same guard as the
download that started it. ffmpeg sends what a playlist leads to through its
proxy: segments, keys, and redirects. One case is known to get past it, a
playlist URL in ffmpeg's own ``httpproxy`` protocol: see the known limitations
in ``url_guard``.

Importing this module is what applies it, to every ``FFmpegFD`` in the process.
That includes the main process, where yt-dlp can test a format during an add.
"""

import contextlib
import http.client
import logging
import shutil
import socket
import socketserver
import string
import threading
from http.server import BaseHTTPRequestHandler
from urllib.parse import quote, urlsplit

import yt_dlp
from yt_dlp.downloader import external

import url_guard

log = logging.getLogger('ffmpeg_guard')

_CONNECT_TIMEOUT = 30

# What an http(s) input may open. ffmpeg's default for these also has rtp and
# udp, which an SDP document can point anywhere and no HTTP proxy carries.
# httpproxy has to stay although a playlist can name it (a known limitation,
# see url_guard): ffmpeg opens it to reach an https host through the proxy,
# and without it every https input fails.
_HTTP_PROTOCOLS = 'http,https,httpproxy,tls,tcp,crypto,data'

# Schemes ffmpeg connects for by itself, proxy or not. The host is checked
# before ffmpeg starts, which a rebinding hostname can still get around.
_DIRECT_SCHEME_PORTS = {
    'ftp': 21, 'ftps': 990,
    'rtmp': 1935, 'rtmpe': 80, 'rtmps': 443, 'rtmpt': 80, 'rtmpte': 80, 'rtmpts': 443,
}

# Headers that describe one connection, not the message (RFC 9110, 7.6.1).
_HOP_BY_HOP_HEADERS = frozenset((
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'proxy-connection', 'te', 'trailer', 'transfer-encoding', 'upgrade',
))


class _ProxyHandler(BaseHTTPRequestHandler):
    """One request per connection: a tunnel for https, a forwarded GET for http."""

    protocol_version = 'HTTP/1.1'

    def handle(self):
        with url_guard.guard_thread(self.server.endpoints):
            super().handle()

    def log_message(self, format, *args):
        log.debug(format, *args)

    def _refuse(self, host, exc):
        log.warning(f'ffmpeg could not connect to {host}: {exc}')
        self.close_connection = True
        self.send_response_only(502)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()

    def do_CONNECT(self):
        self.close_connection = True
        try:
            parts = urlsplit(f'//{self.path}')
            remote = socket.create_connection((parts.hostname, parts.port or 443), _CONNECT_TIMEOUT)
        except (OSError, ValueError) as exc:
            self._refuse(self.path, exc)
            return
        with remote:
            remote.settimeout(None)
            self.send_response_only(200)
            self.end_headers()
            upload = threading.Thread(target=_copy, args=(self.connection, remote), daemon=True)
            upload.start()
            _copy(remote, self.connection)
            upload.join()

    def do_GET(self):
        self.close_connection = True
        connection = None
        try:
            parts = urlsplit(self.path)
            if parts.scheme != 'http' or not parts.hostname:
                raise ValueError('not an http URL')
            connection = http.client.HTTPConnection(
                parts.hostname, parts.port or 80, timeout=_CONNECT_TIMEOUT)
            connection.connect()
            # A live playlist can take its time to answer; ffmpeg decides how
            # long it waits.
            connection.sock.settimeout(None)
            connection.putrequest(
                'GET', _request_target(self.path), skip_host=True, skip_accept_encoding=True)
            for name, value in self.headers.items():
                if name.lower() not in _HOP_BY_HOP_HEADERS:
                    connection.putheader(name, value)
            connection.putheader('Connection', 'close')
            connection.endheaders()
            response = connection.getresponse()
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if connection is not None:
                connection.close()
            self._refuse(self.path, exc)
            return
        with contextlib.closing(connection), response:
            self.send_response_only(response.status, response.reason)
            for name, value in response.headers.items():
                if name.lower() not in _HOP_BY_HOP_HEADERS:
                    self.send_header(name, value)
            if response.chunked:
                self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.end_headers()
            # read1, so a stream that trickles in is passed on as it arrives. A
            # response cut short raises, and its last chunk is then never sent:
            # that is how ffmpeg can tell.
            with contextlib.suppress(OSError, http.client.HTTPException):
                while chunk := response.read1(shutil.COPY_BUFSIZE):
                    self.wfile.write(b'%x\r\n%b\r\n' % (len(chunk), chunk) if response.chunked else chunk)
                if response.chunked:
                    self.wfile.write(b'0\r\n\r\n')


def _request_target(url):
    """The path and query of an absolute URL, as the server is to see them.

    ffmpeg sends a URL as the playlist has it, so any raw non-ASCII bytes are
    escaped here: http.client refuses them.
    """
    target = url.split('://', 1)[1]
    start = min((i for i in map(target.find, '/?') if i >= 0), default=len(target))
    target = quote(target[start:], safe=string.punctuation, encoding='latin-1')
    return target if target.startswith('/') else f'/{target}'


def _copy(source, target):
    """Copy one direction of a tunnel, then pass the end of it on."""
    with contextlib.suppress(OSError):
        while chunk := source.recv(shutil.COPY_BUFSIZE):
            target.sendall(chunk)
    with contextlib.suppress(OSError):
        target.shutdown(socket.SHUT_WR)


# Not http.server's own server class: that one looks up the name of the address
# it binds, which can hang on a broken resolver.
class _ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, endpoints):
        self.endpoints = endpoints
        super().__init__(('127.0.0.1', 0), _ProxyHandler)

    def handle_error(self, request, client_address):
        # ffmpeg hangs up whenever it has what it needs.
        log.debug('ffmpeg proxy connection ended', exc_info=True)


@contextlib.contextmanager
def _guarded_proxy(endpoints):
    """The URL of a proxy that connects only where the guard allows."""
    with _ProxyServer(endpoints) as server:
        threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
        try:
            yield f'http://127.0.0.1:{server.server_address[1]}'
        finally:
            server.shutdown()


def _operator_proxy(proxies):
    """The configured proxy ffmpeg would use, or ``None``.

    ffmpeg speaks to ``http://`` proxies only. It ignores any other kind and
    connects directly, so those downloads need the guarded proxy too.
    """
    proxy = proxies.get('http') or proxies.get('all')
    if not proxy or proxy == '__noproxy__':
        return None
    if '://' not in proxy:
        proxy = f'http://{proxy}'
    return proxy if proxy.lower().startswith('http://') else None


def _check_input(url, params):
    """Refuse an input whose connections the proxy would not carry."""
    if url in ('-', 'pipe:'):
        return
    try:
        parts = urlsplit(url)
        scheme, host = parts.scheme.lower(), parts.hostname
        port = parts.port or _DIRECT_SCHEME_PORTS.get(scheme)
    except ValueError as exc:
        raise yt_dlp.utils.DownloadError(f'Invalid media URL: {exc}') from exc
    if scheme in ('http', 'https', 'data') or (scheme == 'file' and params.get('enable_file_urls')):
        return
    if scheme not in _DIRECT_SCHEME_PORTS or not host:
        raise yt_dlp.utils.DownloadError(f'Refusing to open a "{scheme}" media URL with ffmpeg')
    try:
        socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise yt_dlp.utils.DownloadError(str(exc)) from exc


def _restrict_protocols(fmt, fallback_args=()):
    """*fmt* with ffmpeg held to the protocols the proxy carries."""
    if not fmt['url'].lower().startswith(('http://', 'https://')):
        return fmt
    options = fmt.get('downloader_options') or {}
    args = options.get('ffmpeg_args') or fallback_args
    return {**fmt, 'downloader_options': {
        **options, 'ffmpeg_args': [*args, '-protocol_whitelist', _HTTP_PROTOCOLS]}}


_real_call_downloader = external.FFmpegFD._call_downloader


def _guarded_call_downloader(self, tmpfilename, info_dict):
    endpoints = url_guard.active_endpoints()
    if endpoints is None:
        return _real_call_downloader(self, tmpfilename, info_dict)

    formats = info_dict.get('requested_formats')
    for fmt in formats or [info_dict]:
        _check_input(fmt['url'], self.params)
    if formats:
        fallback_args = (info_dict.get('downloader_options') or {}).get('ffmpeg_args') or ()
        info_dict = {**info_dict, 'requested_formats': [
            _restrict_protocols(fmt, fallback_args) for fmt in formats]}
    else:
        info_dict = _restrict_protocols(info_dict)

    # An operator's proxy decides for itself what it connects to, as it does
    # for the rest of the download.
    operator_proxy = _operator_proxy(self.ydl.proxies)
    params = self.params
    with contextlib.nullcontext(operator_proxy) if operator_proxy else _guarded_proxy(endpoints) as proxy:
        self.params = {**params, 'proxy': proxy}
        try:
            return _real_call_downloader(self, tmpfilename, info_dict)
        finally:
            self.params = params


class _FFmpegPopen(external.Popen):
    """Drops ``no_proxy`` for a guarded ffmpeg.

    ffmpeg connects directly to the hosts it lists, and those are typically the
    internal ones. ``FFmpegFD`` is the only caller here that passes *env*.
    """

    def __init__(self, args, *remaining, env=None, **kwargs):
        if env is not None and url_guard.active_endpoints() is not None:
            env = {k: v for k, v in env.items() if k.lower() != 'no_proxy'}
        super().__init__(args, *remaining, env=env, **kwargs)


external.FFmpegFD._call_downloader = _guarded_call_downloader
external.Popen = _FFmpegPopen
