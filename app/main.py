#!/usr/bin/env python3
# pylint: disable=no-member,method-hidden

import os
import sys
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from aiohttp import web
from aiohttp.web import GracefulExit
from aiohttp.log import access_logger
import ssl
import socketio
import logging
import json
import math
import mimetypes
import pathlib
import re
import signal
import time
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from watchfiles import awatch

import bg_tasks
import format_catalog
from ytdl import DownloadQueueNotifier, DownloadQueue, Download
from download_options import DownloadOptions
from subscriptions import SubscriptionManager, SubscriptionNotifier, SubscriptionInfo, browse_playlist, coerce_optional_bool
from yt_dlp.version import __version__ as yt_dlp_version

log = logging.getLogger('main')

_NIGHTLY_TIME_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')
_RESTART_FOR_UPDATE = False
_STOPPING = False

def _request_graceful_exit() -> None:
    """Begin the shutdown, unless it has begun.

    GracefulExit ends whatever the event loop is running. Raised a second
    time it ended the shutdown itself, partway: the downloads were not
    stopped, the queues were not closed, and the exit status was 1.
    """
    global _STOPPING
    if _STOPPING:
        return
    _STOPPING = True
    raise GracefulExit()


def _on_stop_signal() -> None:
    """SIGTERM or SIGINT: stop, and stay stopped.

    A signal that arrives while the server is restarting for a yt-dlp update
    turns the restart into a stop; left as it was, the exit status would have
    the entrypoint start MeTube again.
    """
    global _RESTART_FOR_UPDATE
    _RESTART_FOR_UPDATE = False
    if _STOPPING:
        log.info('Already stopping')
    _request_graceful_exit()


async def _handle_stop_signals(app):
    # In place of the handlers aiohttp has just installed, which raise
    # GracefulExit for every signal.
    loop = asyncio.get_running_loop()
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, _on_stop_signal)
    except NotImplementedError:
        # Not on Windows, where aiohttp installs none either.
        pass


def seconds_until_next_daily_time(time_hhmm: str, now: datetime | None = None) -> float:
    """Seconds until the next occurrence of HH:MM in local time."""
    now = now or datetime.now()
    hour, minute = map(int, time_hhmm.split(':'))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()

# LOGLEVEL=NONE is documented to turn logging off; a level above CRITICAL
# drops every record.
_LOG_LEVEL_NONE = logging.CRITICAL + 10


def parseLogLevel(logLevel):
    """The numeric level for a LOGLEVEL name, or None if it is not one.

    Only real level names count: a bare getattr on the logging module would
    also "resolve" attribute names such as BASIC_FORMAT.
    """
    if not isinstance(logLevel, str):
        return None
    name = logLevel.strip().upper()
    if name == 'NONE':
        return _LOG_LEVEL_NONE
    level = logging.getLevelNamesMapping().get(name)
    return level if isinstance(level, int) and name != 'NOTSET' else None

# Configure logging before Config() uses it so early messages are not dropped.
# Only configure if no handlers are set (avoid clobbering hosting app settings).
if not logging.getLogger().hasHandlers():
    logging.basicConfig(level=parseLogLevel(os.environ.get('LOGLEVEL', 'INFO')) or logging.INFO)

class Config:
    _DEFAULTS = {
        'DOWNLOAD_DIR': '.',
        'AUDIO_DOWNLOAD_DIR': '%%DOWNLOAD_DIR',
        'TEMP_DIR': '%%DOWNLOAD_DIR',
        'DOWNLOAD_DIRS_INDEXABLE': 'false',
        'CUSTOM_DIRS': 'true',
        'CREATE_CUSTOM_DIRS': 'true',
        'CUSTOM_DIRS_EXCLUDE_REGEX': r'(^|/)[.@].*$',
        'DEFAULT_FOLDER': '',
        'DELETE_FILE_ON_TRASHCAN': 'false',
        'STATE_DIR': '.',
        'URL_PREFIX': '',
        'PUBLIC_HOST_URL': 'download/',
        'PUBLIC_HOST_AUDIO_URL': 'audio_download/',
        'OUTPUT_TEMPLATE': '%(title)s.%(ext)s',
        'OUTPUT_TEMPLATE_CHAPTER': '%(title)s - %(section_number)02d - %(section_title)s.%(ext)s',
        'OUTPUT_TEMPLATE_PLAYLIST': '%(playlist_title)s/%(title)s.%(ext)s',
        'OUTPUT_TEMPLATE_CHANNEL': '%(channel)s/%(title)s.%(ext)s',
        'DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT' : '0',
        'SUBSCRIPTION_DEFAULT_CHECK_INTERVAL': '60',
        'SUBSCRIPTION_SCAN_PLAYLIST_END': '50',
        'SUBSCRIPTION_MAX_SEEN_IDS': '50000',
        'CLEAR_COMPLETED_AFTER': '0',
        'YTDL_OPTIONS': '{}',
        'YTDL_OPTIONS_FILE': '',
        'YTDL_OPTIONS_PRESETS': '{}',
        'YTDL_OPTIONS_PRESETS_FILE': '',
        'ALLOW_YTDL_OPTIONS_OVERRIDES': 'false',
        'ALLOW_PRIVATE_ADDRESSES': 'false',
        'CORS_ALLOWED_ORIGINS': '',
        'ROBOTS_TXT': '',
        'HOST': '0.0.0.0',
        'PORT': '8081',
        'HTTPS': 'false',
        'CERTFILE': '',
        'KEYFILE': '',
        'BASE_DIR': '',
        'DEFAULT_THEME': 'auto',
        'SERVER_NAME': '',
        'CUSTOM_LOGO': '',
        'CUSTOM_CSS': '',
        'MAX_CONCURRENT_DOWNLOADS': '3',
        'LOGLEVEL': 'INFO',
        'ENABLE_ACCESSLOG': 'false',
        'YTDL_NIGHTLY_UPDATE_TIME': '',
    }

    _BOOLEAN = ('DOWNLOAD_DIRS_INDEXABLE', 'CUSTOM_DIRS', 'CREATE_CUSTOM_DIRS', 'HTTPS', 'ENABLE_ACCESSLOG', 'ALLOW_YTDL_OPTIONS_OVERRIDES', 'ALLOW_PRIVATE_ADDRESSES')

    def __init__(self):
        for k, v in self._DEFAULTS.items():
            setattr(self, k, os.environ.get(k, v))

        for k, v in self.__dict__.items():
            if isinstance(v, str) and v.startswith('%%'):
                setattr(self, k, getattr(self, v[2:]))
            if k in self._BOOLEAN:
                if v not in ('true', 'false', 'True', 'False', 'on', 'off', '1', '0'):
                    log.error(f'Environment variable "{k}" is set to a non-boolean value "{v}"')
                    sys.exit(1)
                setattr(self, k, v in ('true', 'True', 'on', '1'))

        # DELETE_FILE_ON_TRASHCAN is a tri-state, not a plain boolean: 'ask' defers
        # the decision to the user at delete time (see the /delete route), while
        # 'true'/'false' keep the historical always/never behavior. Normalize the
        # existing boolean spellings plus 'ask' to one of these three strings.
        raw = self.DELETE_FILE_ON_TRASHCAN.strip()
        if raw in ('true', 'True', 'on', '1'):
            self.DELETE_FILE_ON_TRASHCAN = 'true'
        elif raw in ('false', 'False', 'off', '0'):
            self.DELETE_FILE_ON_TRASHCAN = 'false'
        elif raw.lower() == 'ask':
            self.DELETE_FILE_ON_TRASHCAN = 'ask'
        else:
            log.error(f'Environment variable "DELETE_FILE_ON_TRASHCAN" is set to an invalid value "{raw}", expected one of "true", "false", "ask"')
            sys.exit(1)

        # aiohttp hands HOST straight to getaddrinfo, which has no notion of a
        # '*' wildcard: the lookup fails and takes the server down at startup
        # with an opaque DNS error. '*' is nevertheless what people reach for
        # when they want to serve both IP stacks, while the value that actually
        # does it -- an empty string, which asyncio expands to one listening
        # socket per address family -- is undiscoverable. Accept '*' as the
        # spelling for "every interface, both stacks". Note that '::' on its own
        # is IPv6-only regardless of the host's bindv6only setting, because
        # asyncio always sets IPV6_V6ONLY on the sockets it binds.
        if self.HOST.strip() == '*':
            self.HOST = ''

        if not self.URL_PREFIX.endswith('/'):
            self.URL_PREFIX += '/'

        # Strip trailing slashes from the download directories. get_custom_dirs()
        # builds the folder dropdown by removing the base path as a prefix from
        # each subdirectory, and the base directory's own path does not carry the
        # trailing slash — so 'DOWNLOAD_DIR=/downloads/' failed to match itself
        # and leaked 'downloads' into the dropdown as a bogus folder option.
        # Runs after the '%%' indirection above so AUDIO_DOWNLOAD_DIR is resolved.
        for attr in ('DOWNLOAD_DIR', 'AUDIO_DOWNLOAD_DIR', 'TEMP_DIR', 'STATE_DIR'):
            val = getattr(self, attr)
            if isinstance(val, str) and len(val) > 1 and val.endswith('/'):
                setattr(self, attr, val.rstrip('/') or '/')

        # A blank PUBLIC_HOST_AUDIO_URL (e.g. set empty in a compose file) bypasses the
        # default via os.environ.get, which would leave audio links root-relative and 404.
        # Fall back to the 'audio_download/' route that serves AUDIO_DOWNLOAD_DIR. When
        # PUBLIC_HOST_URL is also blank we leave it blank to preserve serving from web root.
        if not self.PUBLIC_HOST_AUDIO_URL and self.PUBLIC_HOST_URL:
            self.PUBLIC_HOST_AUDIO_URL = self._DEFAULTS['PUBLIC_HOST_AUDIO_URL']

        for attr in ('PUBLIC_HOST_URL', 'PUBLIC_HOST_AUDIO_URL'):
            val = getattr(self, attr)
            if val and not val.endswith('/'):
                setattr(self, attr, val + '/')

        # DEFAULT_FOLDER only pre-fills the form's folder field, which the UI
        # does not even show without CUSTOM_DIRS. Sending one anyway would fail
        # every download on the server's own folder check, so drop it and say so
        # rather than leaving the user with a form that cannot submit.
        self.DEFAULT_FOLDER = self.DEFAULT_FOLDER.strip().strip('/')
        if self.DEFAULT_FOLDER and not self.CUSTOM_DIRS:
            log.warning(
                'Ignoring DEFAULT_FOLDER "%s" because CUSTOM_DIRS is not enabled',
                self.DEFAULT_FOLDER,
            )
            self.DEFAULT_FOLDER = ''

        # Convert relative addresses to absolute addresses to prevent the failure of file address comparison
        if self.YTDL_OPTIONS_FILE and self.YTDL_OPTIONS_FILE.startswith('.'):
            self.YTDL_OPTIONS_FILE = str(Path(self.YTDL_OPTIONS_FILE).resolve())
        if self.YTDL_OPTIONS_PRESETS_FILE and self.YTDL_OPTIONS_PRESETS_FILE.startswith('.'):
            self.YTDL_OPTIONS_PRESETS_FILE = str(Path(self.YTDL_OPTIONS_PRESETS_FILE).resolve())

        if self.YTDL_NIGHTLY_UPDATE_TIME and not _NIGHTLY_TIME_RE.match(self.YTDL_NIGHTLY_UPDATE_TIME):
            log.error(
                'Environment variable "YTDL_NIGHTLY_UPDATE_TIME" must be HH:MM (24-hour), got "%s"',
                self.YTDL_NIGHTLY_UPDATE_TIME,
            )
            sys.exit(1)

        # A variable set blank in a compose file means "use the default".
        for attr in ('LOGLEVEL', 'DEFAULT_THEME'):
            if not getattr(self, attr).strip():
                setattr(self, attr, self._DEFAULTS[attr])

        custom_name = (
            self.SERVER_NAME.strip()
            or os.environ.get('CUSTOM_NAME', '').strip()
            or os.environ.get('CUSTOM_TITLE', '').strip()
            or os.environ.get('SITE_NAME', '').strip()
        )
        self.SERVER_NAME = custom_name or 'MeTube'

        custom_logo = (
            self.CUSTOM_LOGO.strip()
            or os.environ.get('CUSTOM_IMAGE_PATH', '').strip()
            or os.environ.get('CUSTOM_IMAGE', '').strip()
            or os.environ.get('CUSTOM_LOGO_FILE', '').strip()
            or os.environ.get('CUSTOM_LOGO_PATH', '').strip()
        )
        self.CUSTOM_LOGO = custom_logo

        custom_css = (
            self.CUSTOM_CSS.strip()
            or os.environ.get('CUSTOM_CSS_FILE', '').strip()
            or os.environ.get('CUSTOM_CSS_PATH', '').strip()
        )
        self.CUSTOM_CSS = custom_css

        if parseLogLevel(self.LOGLEVEL) is None:
            log.error(
                'Environment variable "LOGLEVEL" must be one of DEBUG, INFO, WARNING, ERROR, '
                'CRITICAL or NONE, got "%s"', self.LOGLEVEL)
            sys.exit(1)

        # The theme cookie is matched against the UI's theme ids as-is.
        self.DEFAULT_THEME = self.DEFAULT_THEME.strip().lower()
        if self.DEFAULT_THEME not in ('light', 'dark', 'auto'):
            log.error(
                'Environment variable "DEFAULT_THEME" must be one of light, dark or auto, got "%s"',
                self.DEFAULT_THEME)
            sys.exit(1)

        # Compiled once here: get_custom_dirs() runs inside every Socket.IO
        # connect, where a bad pattern used to raise on each one and leave the
        # client without its folder list.
        try:
            self.CUSTOM_DIRS_EXCLUDE_RE = (
                re.compile(self.CUSTOM_DIRS_EXCLUDE_REGEX) if self.CUSTOM_DIRS_EXCLUDE_REGEX else None
            )
        except re.error as exc:
            log.error(
                'Environment variable "CUSTOM_DIRS_EXCLUDE_REGEX" is not a valid regular expression '
                '("%s"): %s', self.CUSTOM_DIRS_EXCLUDE_REGEX, exc)
            sys.exit(1)

        self._validate_int('MAX_CONCURRENT_DOWNLOADS', minimum=1)
        self._validate_int('PORT', minimum=1, maximum=65535)
        self._validate_int('CLEAR_COMPLETED_AFTER', minimum=0)
        self._validate_int('DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT', minimum=0)
        self._validate_int('SUBSCRIPTION_DEFAULT_CHECK_INTERVAL', minimum=1)
        self._validate_int('SUBSCRIPTION_SCAN_PLAYLIST_END', minimum=1)
        self._validate_int('SUBSCRIPTION_MAX_SEEN_IDS', minimum=1)

        self._runtime_overrides = {}
        self._loaded_ytdl_options = {}

        success,_ = self.load_ytdl_options()
        if not success:
            sys.exit(1)
        success,_ = self.load_ytdl_option_presets()
        if not success:
            sys.exit(1)

    def _validate_int(self, key, *, minimum=None, maximum=None):
        """Check an integer setting and store it as an int, so nothing
        downstream has to convert (or re-validate) it."""
        raw = getattr(self, key)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            log.error('Environment variable "%s" must be an integer, got "%s"', key, raw)
            sys.exit(1)
        if minimum is not None and value < minimum:
            log.error('Environment variable "%s" must be >= %d, got "%s"', key, minimum, raw)
            sys.exit(1)
        if maximum is not None and value > maximum:
            log.error('Environment variable "%s" must be <= %d, got "%s"', key, maximum, raw)
            sys.exit(1)
        setattr(self, key, value)

    def set_runtime_override(self, key, value):
        self._runtime_overrides[key] = value
        self.YTDL_OPTIONS[key] = value

    def remove_runtime_override(self, key):
        """Drop the override and put back the value it covered, if there was one.

        From the last load that succeeded, not from a new one: the caller's
        reload can fail, and the configured value was then gone until the
        options file next loaded.
        """
        self._runtime_overrides.pop(key, None)
        if key in self._loaded_ytdl_options:
            self.YTDL_OPTIONS[key] = self._loaded_ytdl_options[key]
        else:
            self.YTDL_OPTIONS.pop(key, None)

    def _apply_runtime_overrides(self):
        self.YTDL_OPTIONS.update(self._runtime_overrides)

    # Keys sent to the browser. Sensitive or server-only keys (YTDL_OPTIONS,
    # paths, TLS config, etc.) are intentionally excluded.
    _FRONTEND_KEYS = (
        'CUSTOM_DIRS',
        'CREATE_CUSTOM_DIRS',
        'DEFAULT_FOLDER',
        'OUTPUT_TEMPLATE_CHAPTER',
        'PUBLIC_HOST_URL',
        'PUBLIC_HOST_AUDIO_URL',
        'DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT',
        'SUBSCRIPTION_DEFAULT_CHECK_INTERVAL',
        'ALLOW_YTDL_OPTIONS_OVERRIDES',
        'DELETE_FILE_ON_TRASHCAN',
        'SERVER_NAME',
        'CUSTOM_LOGO',
        'CUSTOM_CSS',
    )

    def frontend_safe(self) -> dict:
        """Return only the config keys that are safe to expose to browser clients.

        Sensitive or server-only keys (YTDL_OPTIONS, file-system paths, TLS
        settings, etc.) are intentionally excluded.
        """
        res = {k: getattr(self, k) for k in self._FRONTEND_KEYS}
        if self.CUSTOM_LOGO:
            if not self.CUSTOM_LOGO.startswith(('http://', 'https://', '//', 'data:', 'blob:')):
                res['CUSTOM_LOGO'] = 'custom_logo'
        if self.CUSTOM_CSS:
            if not self.CUSTOM_CSS.startswith(('http://', 'https://', '//')):
                res['CUSTOM_CSS'] = 'custom.css'
        return res

    def _env_json(self, key: str):
        """The JSON in an environment variable, parsed afresh (a reload reads the
        environment again, since the attribute holds the parsed value). Unset or
        blank -- as a compose file often leaves it -- means the default."""
        raw = os.environ.get(key, '').strip() or self._DEFAULTS[key]
        return json.loads(raw)

    def load_ytdl_options(self) -> tuple[bool, str]:
        """(Re)build YTDL_OPTIONS from the environment and the options file.

        The options are replaced only once all of it has loaded. The file is
        reloaded whenever it changes, which catches it half-saved, and a
        failure that cleared the options left downloads running without the
        configured proxy or the uploaded cookies until the next good save.
        """
        try:
            options = self._env_json('YTDL_OPTIONS')
            assert isinstance(options, dict)
        except (json.decoder.JSONDecodeError, AssertionError):
            msg = 'Environment variable YTDL_OPTIONS is invalid'
            log.error(msg)
            return (False, msg)

        if self.YTDL_OPTIONS_FILE:
            log.info(f'Loading yt-dlp custom options from "{self.YTDL_OPTIONS_FILE}"')
            if not os.path.exists(self.YTDL_OPTIONS_FILE):
                msg = f'File "{self.YTDL_OPTIONS_FILE}" not found'
                log.error(msg)
                return (False, msg)
            try:
                with open(self.YTDL_OPTIONS_FILE) as json_data:
                    opts = json.load(json_data)
                assert isinstance(opts, dict)
            # OSError and ValueError (JSON or text decoding) are reported like
            # any other bad file: raised, they would end the watcher task.
            except (OSError, ValueError, AssertionError):
                msg = 'YTDL_OPTIONS_FILE contents is invalid'
                log.error(msg)
                return (False, msg)
            options.update(opts)

        # A copy of its own: an override is written into YTDL_OPTIONS.
        self._loaded_ytdl_options = dict(options)
        self.YTDL_OPTIONS = options
        self._apply_runtime_overrides()
        return (True, '')

    def load_ytdl_option_presets(self) -> tuple[bool, str]:
        """(Re)build YTDL_OPTIONS_PRESETS from the environment and the presets file.

        As with load_ytdl_options, the presets are replaced only once all of
        it has loaded: the file is reloaded whenever it changes, which catches
        it half-saved, and queued downloads and subscriptions name presets.
        """
        def are_presets(value):
            return isinstance(value, dict) and all(
                isinstance(name, str) and isinstance(options, dict) for name, options in value.items())

        try:
            presets = self._env_json('YTDL_OPTIONS_PRESETS')
            assert are_presets(presets)
        except (json.decoder.JSONDecodeError, AssertionError):
            msg = 'Environment variable YTDL_OPTIONS_PRESETS is invalid'
            log.error(msg)
            return (False, msg)

        if self.YTDL_OPTIONS_PRESETS_FILE:
            log.info(f'Loading yt-dlp option presets from "{self.YTDL_OPTIONS_PRESETS_FILE}"')
            if not os.path.exists(self.YTDL_OPTIONS_PRESETS_FILE):
                msg = f'File "{self.YTDL_OPTIONS_PRESETS_FILE}" not found'
                log.error(msg)
                return (False, msg)
            try:
                with open(self.YTDL_OPTIONS_PRESETS_FILE) as json_data:
                    opts = json.load(json_data)
                assert are_presets(opts)
            # OSError and ValueError (JSON or text decoding) are reported like
            # any other bad file: raised, they would end the watcher task.
            except (OSError, ValueError, AssertionError):
                msg = 'YTDL_OPTIONS_PRESETS_FILE contents is invalid'
                log.error(msg)
                return (False, msg)
            presets.update(opts)

        self.YTDL_OPTIONS_PRESETS = presets
        return (True, '')

config = Config()
# Align root logger level with Config (keeps a single source of truth).
# This re-applies the log level after Config loads, in case LOGLEVEL was
# overridden by config file settings or differs from the environment variable.
logging.getLogger().setLevel(parseLogLevel(str(config.LOGLEVEL)) or logging.INFO)

class ObjectSerializer(json.JSONEncoder):
    def default(self, obj):
        # Prefer an explicit client-facing view when the object provides one
        # (e.g. DownloadInfo / SubscriptionInfo) so server-only or bulky fields
        # are never broadcast to browser clients.
        to_public = getattr(obj, 'to_public_dict', None)
        if callable(to_public):
            return to_public()
        # Fall back to __dict__ for other custom objects
        if hasattr(obj, '__dict__'):
            return obj.__dict__
        # Convert iterables (generators, dict_items, etc.) to lists
        # Exclude strings and bytes which are also iterable
        elif hasattr(obj, '__iter__') and not isinstance(obj, (str, bytes)):
            try:
                return list(obj)
            except Exception:
                pass
        # Fall back to default behavior
        return json.JSONEncoder.default(self, obj)

serializer = ObjectSerializer()

_STATE_DIR_REAL = os.path.realpath(config.STATE_DIR)


def _is_within_state_dir(real_target: str) -> bool:
    return real_target == _STATE_DIR_REAL or real_target.startswith(_STATE_DIR_REAL + os.sep)


# Downloaded files are served from MeTube's own origin, and what's in them is
# the remote site's choice: yt-dlp keeps extensions such as svg and xml, which a
# browser runs scripts in. A sandboxed document gets an opaque origin and no
# scripts, so such a file opened from the download list can't act as MeTube.
# Audio, video and raster images can't run scripts, and are left out: a
# sandboxed media document never loads its own media, so videos would stop
# playing in the browser.
def _sandbox_download(content_type: str) -> bool:
    if content_type.startswith(('video/', 'audio/')):
        return False
    return not (content_type.startswith('image/') and content_type != 'image/svg+xml')


@web.middleware
async def state_dir_guard(request, handler):
    for prefix, base in (
        (config.URL_PREFIX + 'download/', config.DOWNLOAD_DIR),
        (config.URL_PREFIX + 'audio_download/', config.AUDIO_DOWNLOAD_DIR),
    ):
        if request.path.startswith(prefix):
            # request.path is already percent-decoded by aiohttp; decoding it
            # again would mangle a download whose filename contains a literal
            # '%' (e.g. "%" turning into a truncated escape) into a false 404.
            rel = request.path[len(prefix):]
            target = os.path.realpath(os.path.join(base, rel))
            if _is_within_state_dir(target):
                raise web.HTTPNotFound()
            break
    return await handler(request)


def _origin_is_trusted(origin, sec_fetch_site, hosts) -> bool:
    """Whether a browser request from *origin* may act on this instance.

    CORS only decides whether a page may *read* a response. A browser still
    sends a cross-site text/plain or multipart POST without a preflight, with
    whatever credentials it holds for MeTube (a reverse proxy's login cookie,
    cached basic auth), and on an instance without auth any page the user
    visits can reach it over the LAN. So the origin has to be checked before
    the request acts, not after.

    Passes MeTube's own UI (same-origin), the origins named in
    CORS_ALLOWED_ORIGINS, and everything under the '*' wildcard, which is the
    operator letting every site in. A request carrying neither Origin nor
    Sec-Fetch-Site is not from a browser page (curl, the iOS shortcut, Raycast)
    and passes too: a forged request needs a victim's browser. Modelled on Go's
    net/http CrossOriginProtection.
    """
    if origin and ('*' in _cors_origins or origin in _cors_origins):
        return True
    if sec_fetch_site:
        # It answers the question directly and, unlike comparing Origin with
        # Host, survives a reverse proxy that rewrites Host. But browsers send
        # it only to secure origins (HTTPS or localhost), so a plain-HTTP
        # instance on a LAN address never gets it. 'none' is a user-initiated
        # request, such as one typed into the address bar.
        return sec_fetch_site in ('same-origin', 'none')
    if not origin:
        return True
    # Plain HTTP or an older browser: compare Origin with the host the request
    # was addressed to. X-Forwarded-Host is safe to accept here, since a page
    # cannot set it on a cross-origin request without a preflight. A proxy that
    # rewrites Host and sends no X-Forwarded-Host (nginx's `Host $host` drops
    # the port) makes MeTube's own UI look cross-origin; see _log_refusal.
    try:
        netloc = urlparse(origin).netloc.lower()
    except ValueError:
        return False
    return bool(netloc) and any(h and h.split(',')[0].strip().lower() == netloc for h in hosts)


_SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')


def _log_refusal(what, origin, sec_fetch_site, hosts):
    if sec_fetch_site:
        # The browser itself said the request came from another site.
        log.warning(
            'Refused cross-origin %s from %s. If this is a bookmarklet or extension you use, '
            'add its origin to CORS_ALLOWED_ORIGINS.', what, origin)
        return
    host, forwarded_host = hosts
    log.warning(
        'Refused cross-origin %s from %s: it was addressed to Host %s%s. If %s is where you '
        'open MeTube, a reverse proxy in front of it is rewriting the Host header; have it '
        'pass the original one (in nginx: proxy_set_header Host $http_host), or add that '
        'address to CORS_ALLOWED_ORIGINS. If it is a bookmarklet or extension you use, add '
        'its origin to CORS_ALLOWED_ORIGINS.',
        what, origin, host, f' (X-Forwarded-Host {forwarded_host})' if forwarded_host else '', origin)


@web.middleware
async def cross_origin_guard(request, handler):
    if request.method not in _SAFE_METHODS:
        origin = request.headers.get('Origin')
        hosts = (request.headers.get('Host'), request.headers.get('X-Forwarded-Host'))
        sec_fetch_site = request.headers.get('Sec-Fetch-Site')
        if not _origin_is_trusted(origin, sec_fetch_site, hosts):
            _log_refusal(f'{request.method} {request.path}', origin, sec_fetch_site, hosts)
            # Make the refusal itself readable to the page that sent it. A
            # bookmarklet whose site is not listed would otherwise see only a
            # network error, indistinguishable from MeTube being down, and
            # bookmarklets written before this check was added show nothing
            # at all on one. The body names nothing but the page's own origin,
            # so the page learns only that it was refused.
            headers = {}
            if origin:
                headers = {
                    'Access-Control-Allow-Origin': origin,
                    'Access-Control-Allow-Credentials': 'true',
                    'Vary': 'Origin',
                }
            raise web.HTTPForbidden(
                reason='Cross-origin request not allowed', headers=headers,
                text=f'MeTube refused this request from {origin}. '
                     'Add that origin to CORS_ALLOWED_ORIGINS to allow it.')
    return await handler(request)


def _socketio_origin_allowed(origin, environ):
    # Browsers apply no CORS to WebSockets, so this check is all that stops a
    # page on another site from connecting and reading the queue, history and
    # configuration the connect handler sends.
    hosts = (environ.get('HTTP_HOST'), environ.get('HTTP_X_FORWARDED_HOST'))
    sec_fetch_site = environ.get('HTTP_SEC_FETCH_SITE')
    if _origin_is_trusted(origin, sec_fetch_site, hosts):
        return True
    # engine.io asks again while building the refusal response; log once.
    if not environ.get('metube.origin_refusal_logged'):
        environ['metube.origin_refusal_logged'] = True
        _log_refusal('Socket.IO connection', origin, sec_fetch_site, hosts)
    return False


app = web.Application(middlewares=[cross_origin_guard, state_dir_guard])
_cors_origins = [o.strip() for o in config.CORS_ALLOWED_ORIGINS.split(',') if o.strip()] if config.CORS_ALLOWED_ORIGINS else []
if '*' in _cors_origins and len(_cors_origins) > 1:
    log.warning(
        "CORS_ALLOWED_ORIGINS mixes '*' with named origins %s. '*' wins, and credentialed "
        "cross-origin requests stay disabled for every origin in the list. Remove '*' if you "
        "need a bookmarklet to reach an authenticated instance.",
        [o for o in _cors_origins if o != '*'])
sio = socketio.AsyncServer(cors_allowed_origins=_socketio_origin_allowed)
sio.attach(app, socketio_path=config.URL_PREFIX + 'socket.io')
routes = web.RouteTableDef()
def _parse_ytdl_options_overrides(value, *, enabled: bool) -> dict:
    if value is None or value == '':
        return {}

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise web.HTTPBadRequest(reason='ytdl_options_overrides must be valid JSON') from exc

    if not isinstance(value, dict):
        raise web.HTTPBadRequest(reason='ytdl_options_overrides must be a JSON object')

    if value and not enabled:
        raise web.HTTPBadRequest(reason='ytdl_options_overrides are disabled')

    return value


_YOUTUBE_T_COMPACT_RE = re.compile(
    r'^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)(?:s)?)?$',
    re.IGNORECASE,
)


def _parse_youtube_t_compact(value: str) -> float | None:
    """Parse YouTube-style ``t`` values: ``885``, ``885s``, ``14m45s``, ``1h2m3s``."""
    v = value.strip()
    if not v:
        return None
    # A run of digits can be longer than a float holds: float() then gives
    # infinity for a decimal and raises OverflowError for an int.
    if re.fullmatch(r'-?\d+(\.\d+)?', v):
        sec = float(v)
        return sec if 0 <= sec < math.inf else None
    m = _YOUTUBE_T_COMPACT_RE.match(v)
    if m and any(m.groups()):
        # And past 4300 digits int() refuses the string itself, with a
        # ValueError.
        try:
            hours = int(m.group(1) or 0)
            minutes = int(m.group(2) or 0)
            seconds = int(m.group(3) or 0)
            return float(hours * 3600 + minutes * 60 + seconds)
        except (ValueError, OverflowError):
            return None
    return None


def _parse_clock_timestamp(s: str) -> float:
    """Parse ``MM:SS``, ``H:MM:SS``, or single segment as seconds (with optional decimals)."""
    part = s.strip()
    if not part:
        raise ValueError('empty timestamp')
    segments = part.split(':')
    if len(segments) > 3:
        raise ValueError('too many segments')
    try:
        nums = [float(x) for x in segments]
    except ValueError as exc:
        raise ValueError('invalid number') from exc
    if any(x < 0 for x in nums):
        raise ValueError('negative segment')
    if len(segments) == 1:
        return nums[0]
    if len(segments) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def _parse_clip_timestamp_value(value) -> float:
    """Coerce a clip boundary from JSON to seconds (non-negative, finite).

    Finite has to be checked: json.loads accepts NaN and Infinity, and float()
    accepts their spellings. Such a value was stored with the download and
    sent to every browser as a bare NaN or Infinity, which JSON.parse refuses,
    so the page showed no queue at all.
    """
    seconds = _clip_timestamp_seconds(value)
    if not math.isfinite(seconds):
        raise web.HTTPBadRequest(reason='clip timestamp must be a finite number')
    return seconds


def _clip_timestamp_seconds(value) -> float:
    if isinstance(value, bool):
        raise web.HTTPBadRequest(reason='clip timestamp must be a number or string')
    if isinstance(value, (int, float)):
        if value < 0:
            raise web.HTTPBadRequest(reason='clip timestamp must be non-negative')
        try:
            return float(value)
        except OverflowError as exc:
            raise web.HTTPBadRequest(reason='clip timestamp must be a finite number') from exc
    s = str(value).strip()
    if not s:
        raise web.HTTPBadRequest(reason='clip timestamp cannot be empty')
    if ':' in s:
        try:
            return _parse_clock_timestamp(s)
        except ValueError as exc:
            raise web.HTTPBadRequest(reason='invalid clip timestamp format') from exc
    compact = _parse_youtube_t_compact(s)
    if compact is not None:
        return compact
    raise web.HTTPBadRequest(reason='invalid clip timestamp format')


def _optional_clip_field(raw) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    return _parse_clip_timestamp_value(raw)


def _clip_field_provided_in_post(raw) -> bool:
    if raw is None:
        return False
    if isinstance(raw, str) and not raw.strip():
        return False
    return True


def _extract_t_query_from_url(url: str) -> tuple[str, float | None]:
    """If ``t=`` is present and parseable, return URL without ``t`` and start seconds.

    Restricted to YouTube hosts: ``t`` is a generic query parameter name that
    other sites may use for unrelated purposes, so rewriting it there would
    silently mutate the URL and inject a bogus clip start.
    """
    try:
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
    except Exception:
        return url, None
    host = (parsed.hostname or '').lower()
    if not (host in ('youtu.be', 'youtube.com') or host.endswith('.youtube.com')):
        return url, None
    t_values = params.get('t')
    if not t_values:
        return url, None
    start = _parse_youtube_t_compact(t_values[0])
    if start is None:
        return url, None
    filtered = {k: v for k, v in params.items() if k != 't'}
    new_query = urlencode(filtered, doseq=True)
    cleaned = urlunparse((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        parsed.params,
        new_query,
        parsed.fragment,
    ))
    return cleaned, float(start)


def _parse_ytdl_options_presets(post: dict) -> list[str]:
    """Normalize preset names from add/subscribe body; supports list or legacy singular string."""
    raw = post.get('ytdl_options_presets')
    if raw is None:
        raw = post.get('ytdl_options_preset')
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    raise web.HTTPBadRequest(
        reason='ytdl_options_presets must be a JSON array of strings (or legacy ytdl_options_preset string)',
    )


def _require_configured_presets(names: list[str]) -> None:
    for preset_name in names:
        if preset_name not in config.YTDL_OPTIONS_PRESETS:
            raise web.HTTPBadRequest(reason='ytdl_options_presets must only contain configured preset names')


def _migrate_legacy_request(post: dict) -> dict:
    """BACKWARD COMPATIBILITY: translate a request in the old schema, which
    had no download_type, into today's. See format_catalog.from_legacy_selection."""
    if "download_type" not in post:
        post.update(format_catalog.from_legacy_selection(
            post.get("format"), post.get("quality"), post.get("video_codec"), post.get("subtitle_format")))
    return post

class Notifier(DownloadQueueNotifier):
    async def added(self, dl):
        log.info(f"Notifier: Download added - {dl.title}")
        await sio.emit('added', serializer.encode(dl))

    async def updated(self, dl):
        log.debug(f"Notifier: Download updated - {dl.title}")
        await sio.emit('updated', serializer.encode(dl))

    async def completed(self, dl):
        log.info(f"Notifier: Download completed - {dl.title}")
        await sio.emit('completed', serializer.encode(dl))

    # These two are logged at debug: clearing a completed list of a thousand
    # wrote a thousand lines, and the request itself is logged once.
    async def canceled(self, id):
        log.debug(f"Notifier: Download canceled - {id}")
        await sio.emit('canceled', serializer.encode(id))

    async def cleared(self, id):
        log.debug(f"Notifier: Download cleared - {id}")
        await sio.emit('cleared', serializer.encode(id))

dqueue = DownloadQueue(config, Notifier())


async def _download_queue_startup(app):
    await dqueue.initialize()


async def _shutdown_download_manager(app):
    dqueue.close()
    Download.shutdown_manager()


# A stopping server waits this long for the requests it is still answering,
# then cancels them. The page's websocket is such a request, and one that
# never ends by itself, so with a page open the whole wait is always spent:
# aiohttp's default of 60 s meant a container was killed before the downloads
# were stopped or the exit status passed on. A file being sent or an add being
# looked up is cut off too; neither was going to outlive the stop.
#
# The downloads are stopped only after this, which takes up to
# ytdl._SHUTDOWN_GRACE_SECONDS more, and aiohttp may spend this wait twice
# (once waiting, once for the canceled requests to end). All of it has to fit
# in the time a container runtime gives a stopping container: Docker's
# default is 10 s, some give 5.
_SHUTDOWN_REQUEST_SECONDS = 1


app.on_startup.append(_handle_stop_signals)
app.on_startup.append(_download_queue_startup)
app.on_cleanup.append(_shutdown_download_manager)


class MetubeSubscriptionNotifier(SubscriptionNotifier):
    async def subscription_added(self, sub: SubscriptionInfo):
        log.info("Subscription added: %s", sub.name)
        await sio.emit('subscription_added', serializer.encode(sub.to_public_dict()))

    async def subscription_updated(self, sub: SubscriptionInfo):
        await sio.emit('subscription_updated', serializer.encode(sub.to_public_dict()))

    async def subscription_removed(self, sub_id: str):
        log.info("Subscription removed: %s", sub_id)
        await sio.emit('subscription_removed', serializer.encode(sub_id))


submgr = SubscriptionManager(config, dqueue, MetubeSubscriptionNotifier())


async def _subscription_loop_startup(app):
    """aiohttp on_startup requires awaitable receivers; start_background_loop is sync."""
    submgr.start_background_loop()


app.on_startup.append(_subscription_loop_startup)


async def _schedule_nightly_update() -> None:
    global _RESTART_FOR_UPDATE
    time_hhmm = config.YTDL_NIGHTLY_UPDATE_TIME
    if not time_hhmm:
        return
    delay = seconds_until_next_daily_time(time_hhmm)
    log.info('Next yt-dlp nightly update in %.0f seconds (at %s local time)', delay, time_hhmm)
    await asyncio.sleep(delay)
    if _STOPPING:
        return
    log.info('Scheduled yt-dlp nightly update: requesting restart')
    _RESTART_FOR_UPDATE = True
    asyncio.get_running_loop().call_soon(_request_graceful_exit)


async def _start_nightly_update_schedule(app):
    bg_tasks.create_task(_schedule_nightly_update(), name="nightly_update_schedule")


app.on_startup.append(_start_nightly_update_schedule)

def get_options_update_time(success=True, msg=''):
    result = {
        'success': success,
        'msg': msg,
        'update_time': None
    }

    # Only try to get file modification time if YTDL_OPTIONS_FILE is set and file exists
    if config.YTDL_OPTIONS_FILE and os.path.exists(config.YTDL_OPTIONS_FILE):
        try:
            result['update_time'] = os.path.getmtime(config.YTDL_OPTIONS_FILE)
        except (OSError, IOError) as e:
            log.warning(f"Could not get modification time for {config.YTDL_OPTIONS_FILE}: {e}")
            result['update_time'] = None

    return result


def _options_file_signature(path: str):
    """What identifies one version of the options file, or None if it is gone.

    os.stat follows symlinks, so this sees through a Kubernetes ConfigMap mount,
    where the visible file is a symlink whose target is swapped on update.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


async def _watch_file(path: str, on_change, *, debounce: int = 1600, stop_event=None) -> None:
    """Call *on_change* whenever the options or presets file at *path* changes.

    Watches the file's directory, not the file. A watch on the file itself is
    tied to its inode, and editors, `sed -i` and config tools save by writing a
    new file and renaming it over the old one: the first such save was seen
    and every change after it was not. Non-recursive, so an options file kept
    in the download directory does not put a watch on the whole library.
    """
    path = os.path.abspath(path)
    last = _options_file_signature(path)
    async for _changes in awatch(
        os.path.dirname(path), recursive=False, debounce=debounce, stop_event=stop_event,
    ):
        current = _options_file_signature(path)
        if current == last:
            continue
        last = current
        await on_change()


async def _reload_ytdl_options() -> None:
    success, msg = config.load_ytdl_options()
    await sio.emit('ytdl_options_changed', serializer.encode(get_options_update_time(success, msg)))


async def _reload_ytdl_option_presets() -> None:
    success, msg = config.load_ytdl_option_presets()
    # Open pages list the presets by name, so they are told to fetch them again.
    await sio.emit('ytdl_option_presets_changed', serializer.encode({'success': success, 'msg': msg}))


async def watch_files():
    if config.YTDL_OPTIONS_FILE:
        log.info(f'Starting Watch File: {config.YTDL_OPTIONS_FILE}')
        bg_tasks.create_task(
            _watch_file(config.YTDL_OPTIONS_FILE, _reload_ytdl_options), name="watch_ytdl_options_file")
    if config.YTDL_OPTIONS_PRESETS_FILE:
        log.info(f'Starting Watch File: {config.YTDL_OPTIONS_PRESETS_FILE}')
        bg_tasks.create_task(
            _watch_file(config.YTDL_OPTIONS_PRESETS_FILE, _reload_ytdl_option_presets),
            name="watch_ytdl_option_presets_file")

async def _watch_files_startup(app):
    await watch_files()


if config.YTDL_OPTIONS_FILE or config.YTDL_OPTIONS_PRESETS_FILE:
    app.on_startup.append(_watch_files_startup)


async def _read_json_request(request: web.Request) -> dict:
    try:
        post = await request.json()
    # ValueError, not only its subclass JSONDecodeError: a body that is not
    # valid UTF-8 raises UnicodeDecodeError, and a number of more than 4300
    # digits a plain ValueError from int().
    except ValueError as exc:
        raise web.HTTPBadRequest(reason='Invalid JSON request body') from exc
    if not isinstance(post, dict):
        raise web.HTTPBadRequest(reason='JSON request body must be an object')
    return post


def _bool_field(post: dict, key: str, default: bool) -> bool:
    """A boolean body field, also accepting the string and 0/1 spellings API
    clients send. Absent, null or blank takes *default*; anything else that is
    not a boolean is refused rather than read as truthy."""
    value = post.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        return coerce_optional_bool(value, default=default, field_name=key)
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc


def _str_field(post: dict, key: str, default):
    """A string body field: absent or null takes *default*, a non-string is refused."""
    value = post.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise web.HTTPBadRequest(reason=f"'{key}' must be a string")
    return value


def _playlist_item_limit_field(post: dict) -> int:
    value = post.get('playlist_item_limit')
    if value is None:
        value = config.DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT
    if isinstance(value, bool):
        raise web.HTTPBadRequest(reason='playlist_item_limit must be an integer')
    try:
        value = int(value)
    # OverflowError: an infinite float, which is what json.loads makes of 1e999.
    except (TypeError, ValueError, OverflowError) as exc:
        raise web.HTTPBadRequest(reason='playlist_item_limit must be an integer') from exc
    if value < 0:
        raise web.HTTPBadRequest(reason='playlist_item_limit must not be negative')
    return value


def parse_download_options(post: dict) -> tuple[str, DownloadOptions]:
    """Validate an add/subscribe body into its URL and options; raise
    HTTPBadRequest on invalid input."""
    post = _migrate_legacy_request(dict(post))
    url = post.get('url')
    download_type = post.get('download_type')
    codec = post.get('codec')
    format = post.get('format')
    quality = post.get('quality')
    if not url or not quality or not download_type:
        raise web.HTTPBadRequest(reason="missing 'url', 'download_type', or 'quality'")
    url = str(url).strip()
    folder = _str_field(post, 'folder', None)
    custom_name_prefix = _str_field(post, 'custom_name_prefix', '')
    playlist_item_limit = _playlist_item_limit_field(post)
    auto_start = _bool_field(post, 'auto_start', True)
    split_by_chapters = _bool_field(post, 'split_by_chapters', False)
    sponsorblock = _bool_field(post, 'sponsorblock', False)
    audio_tags = str(post.get('audio_tags') or format_catalog.choice_default('audio', 'audio_tags')).strip().lower()
    chapter_template = _str_field(post, 'chapter_template', config.OUTPUT_TEMPLATE_CHAPTER)
    subtitle_language = post.get('subtitle_language')
    subtitle_mode = post.get('subtitle_mode')
    ytdl_options_overrides = post.get('ytdl_options_overrides')
    video_password = post.get('video_password')

    if subtitle_language is None:
        subtitle_language = format_catalog.choice_default('captions', 'subtitle_language')
    if subtitle_mode is None:
        subtitle_mode = format_catalog.choice_default('captions', 'subtitle_mode')
    download_type = str(download_type).strip().lower()
    codec = str(codec or format_catalog.choice_default('video', 'codec')).strip().lower()
    format = str(format or '').strip().lower()
    quality = str(quality).strip().lower()
    subtitle_language = str(subtitle_language).strip()
    subtitle_mode = str(subtitle_mode).strip()
    ytdl_options_presets = _parse_ytdl_options_presets(post)
    ytdl_options_overrides = _parse_ytdl_options_overrides(
        ytdl_options_overrides,
        enabled=config.ALLOW_YTDL_OPTIONS_OVERRIDES,
    )
    # Not stripped: passwords may legitimately contain leading/trailing spaces.
    if video_password == '':
        video_password = None
    if video_password is not None and not isinstance(video_password, str):
        raise web.HTTPBadRequest(reason='video_password must be a string')

    _require_configured_presets(ytdl_options_presets)

    try:
        format_catalog.check_subtitle_language(subtitle_language)
        format_catalog.check_subtitle_mode(subtitle_mode)
        format_catalog.check_audio_tags(audio_tags)
        codec, format, quality = format_catalog.resolve_selection(download_type, codec, format, quality)
    except format_catalog.InvalidOption as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc

    clip_start_raw = post.get('clip_start')
    clip_end_raw = post.get('clip_end')
    clip_start: float | None
    clip_end: float | None
    if download_type in ('captions', 'thumbnail'):
        if _clip_field_provided_in_post(clip_start_raw) or _clip_field_provided_in_post(clip_end_raw):
            raise web.HTTPBadRequest(
                reason='clip_start and clip_end are only supported for video and audio downloads',
            )
        clip_start = None
        clip_end = None
    else:
        cleaned_url, url_t = _extract_t_query_from_url(url)
        if url_t is not None:
            url = cleaned_url
        explicit_start = _optional_clip_field(clip_start_raw)
        explicit_end = _optional_clip_field(clip_end_raw)
        explicit_start_provided = _clip_field_provided_in_post(clip_start_raw)
        explicit_end_provided = _clip_field_provided_in_post(clip_end_raw)
        if explicit_start_provided:
            clip_start = explicit_start
        elif explicit_end_provided:
            clip_start = 0.0
        elif url_t is not None:
            clip_start = url_t
        else:
            clip_start = None
        clip_end = explicit_end
        if clip_end is not None and clip_start is None:
            clip_start = 0.0
        if clip_start is not None and clip_end is not None and clip_end <= clip_start:
            raise web.HTTPBadRequest(reason='clip_end must be greater than clip_start')

    return url, DownloadOptions(
        download_type=download_type,
        codec=codec,
        format=format,
        quality=quality,
        folder=folder,
        custom_name_prefix=custom_name_prefix,
        playlist_item_limit=playlist_item_limit,
        auto_start=auto_start,
        split_by_chapters=split_by_chapters,
        sponsorblock=sponsorblock,
        audio_tags=audio_tags,
        chapter_template=chapter_template,
        subtitle_language=subtitle_language,
        subtitle_mode=subtitle_mode,
        ytdl_options_presets=ytdl_options_presets,
        ytdl_options_overrides=ytdl_options_overrides,
        clip_start=clip_start,
        clip_end=clip_end,
        video_password=video_password,
    )


@routes.post(config.URL_PREFIX + 'add')
async def add(request):
    log.info("Received request to add download")
    post = await _read_json_request(request)
    try:
        url, options = parse_download_options(post)
    except web.HTTPBadRequest as e:
        log.error("Bad request: %s", e.reason)
        raise
    log.info(
        "Add download request: type=%s quality=%s format=%s has_folder=%s auto_start=%s",
        options.download_type,
        options.quality,
        options.format,
        bool(options.folder),
        options.auto_start,
    )
    status = await dqueue.add(url, options)
    return web.Response(text=serializer.encode(status))


@routes.get(config.URL_PREFIX + 'formats')
async def formats(request):
    """The download options /add accepts, with labels; see format_catalog."""
    return web.Response(
        text=serializer.encode(format_catalog.public_catalog()),
        content_type='application/json',
    )

@routes.post(config.URL_PREFIX + 'browse')
async def browse(request):
    """Flat-probe a playlist/channel URL and list its entries; queues nothing."""
    post = await _read_json_request(request)
    url = str(post.get('url') or '').strip()
    if not url:
        raise web.HTTPBadRequest(reason="missing 'url'")
    ytdl_options_presets = _parse_ytdl_options_presets(post)
    _require_configured_presets(ytdl_options_presets)
    ytdl_options_overrides = _parse_ytdl_options_overrides(
        post.get('ytdl_options_overrides'),
        enabled=config.ALLOW_YTDL_OPTIONS_OVERRIDES,
    )
    playlist_item_limit = _playlist_item_limit_field(post)
    log.info("Received request to browse playlist (item limit %s)", playlist_item_limit)
    status = await browse_playlist(
        config, url, playlist_item_limit, ytdl_options_presets, ytdl_options_overrides
    )
    return web.Response(text=serializer.encode(status))


@routes.get(config.URL_PREFIX + 'presets')
async def presets(request):
    return web.Response(
        text=serializer.encode({'presets': sorted(config.YTDL_OPTIONS_PRESETS.keys())}),
        content_type='application/json',
    )

@routes.post(config.URL_PREFIX + 'cancel-add')
async def cancel_add(request):
    dqueue.cancel_add()
    return web.Response(text=serializer.encode({'status': 'ok'}), content_type='application/json')


@routes.post(config.URL_PREFIX + 'retry')
async def retry(request):
    # Singular by design, unlike the 'ids' batch endpoints: a retry re-extracts
    # the URL, so it can fail per item, and the caller removes that item's done
    # record only once it is confirmed re-queued. A batch form would have to
    # report per-id results for the caller to know which ones to remove.
    post = await _read_json_request(request)
    status = await dqueue.retry(_require_id(post))
    return web.Response(text=serializer.encode(status), content_type='application/json')


@routes.post(config.URL_PREFIX + 'subscribe')
async def subscribe(request):
    post = await _read_json_request(request)
    url, options = parse_download_options(post)
    cic = post.get('check_interval_minutes')
    if cic is None:
        cic = config.SUBSCRIPTION_DEFAULT_CHECK_INTERVAL
    try:
        cic = int(cic)
    except (TypeError, ValueError, OverflowError) as exc:
        raise web.HTTPBadRequest(reason='check_interval_minutes must be an integer') from exc
    if cic < 1:
        raise web.HTTPBadRequest(reason='check_interval_minutes must be at least 1')
    skip_subscriber_only = _bool_field(post, 'skip_subscriber_only', False)

    # A t= timestamp in the URL means "start playing here" and parse_download_options
    # turns it into a clip start, which is right for a one-off download of that video.
    # A subscription URL is a channel or playlist, so a timestamp left on it says
    # nothing about the videos it will yield — honour clip fields only when the
    # caller supplied them explicitly, rather than silently clipping every future
    # download. The t= param is still stripped from the stored URL.
    clip_given = (
        _clip_field_provided_in_post(post.get('clip_start'))
        or _clip_field_provided_in_post(post.get('clip_end'))
    )
    if not clip_given:
        options = options.replace(clip_start=None, clip_end=None)

    result = await submgr.add_subscription(
        url,
        check_interval_minutes=cic,
        options=options,
        title_regex=post.get('title_regex'),
        skip_subscriber_only=skip_subscriber_only,
    )
    return web.Response(text=serializer.encode(result))


@routes.get(config.URL_PREFIX + 'subscriptions')
async def subscriptions_list(request):
    return web.Response(text=serializer.encode([s.to_public_dict() for s in submgr.list_all()]))


@routes.post(config.URL_PREFIX + 'subscriptions/update')
async def subscriptions_update(request):
    post = await _read_json_request(request)
    sub_id = post.get('id')
    if not sub_id:
        raise web.HTTPBadRequest(reason='missing subscription id')
    changes = {
        k: v
        for k, v in post.items()
        if k != 'id'
        and k in ('enabled', 'check_interval_minutes', 'name', 'folder', 'title_regex', 'skip_subscriber_only')
    }
    if not changes:
        raise web.HTTPBadRequest(reason='no valid fields to update')
    log.info("Subscription update requested for %s: %s", sub_id, sorted(changes.keys()))
    result = await submgr.update_subscription(str(sub_id), changes)
    return web.Response(text=serializer.encode(result))


@routes.post(config.URL_PREFIX + 'subscriptions/delete')
async def subscriptions_delete(request):
    post = await _read_json_request(request)
    ids = post.get('ids')
    if not ids or not isinstance(ids, list):
        raise web.HTTPBadRequest(reason='missing ids list')
    result = await submgr.delete_subscriptions([str(i) for i in ids])
    return web.Response(text=serializer.encode(result))


@routes.post(config.URL_PREFIX + 'subscriptions/check')
async def subscriptions_check(request):
    post = await _read_json_request(request)
    ids = post.get('ids')
    if ids is not None and not isinstance(ids, list):
        raise web.HTTPBadRequest(reason='ids must be a list')
    log.info("Subscription check-now requested for ids=%s", ids if ids else "all-enabled")
    result = await submgr.check_now([str(i) for i in ids] if ids else None)
    return web.Response(text=serializer.encode(result))

def _require_id(post: dict) -> str:
    id = post.get('id')
    if not isinstance(id, str) or not id:
        raise web.HTTPBadRequest(reason="'id' must be a non-empty string")
    return id


def _require_id_list(post: dict) -> list:
    ids = post.get('ids')
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise web.HTTPBadRequest(reason="'ids' must be a non-empty list of strings")
    return ids


@routes.post(config.URL_PREFIX + 'delete')
async def delete(request):
    post = await _read_json_request(request)
    ids = _require_id_list(post)
    where = post.get('where')
    if where not in ['queue', 'done']:
        log.error("Bad request: incorrect 'where' value")
        raise web.HTTPBadRequest()
    delete_files = post.get('delete_files', False)
    if not isinstance(delete_files, bool):
        raise web.HTTPBadRequest(reason="'delete_files' must be a boolean")
    status = await (dqueue.cancel(ids) if where == 'queue' else dqueue.clear(ids, delete_files=delete_files))
    log.info(f"Download delete request processed for {len(ids)} ids, where: {where}")
    log.debug(f"Deleted ids: {ids}")
    return web.Response(text=serializer.encode(status))

@routes.post(config.URL_PREFIX + 'start')
async def start(request):
    post = await _read_json_request(request)
    ids = _require_id_list(post)
    log.info(f"Received request to start pending downloads for ids: {ids}")
    status = await dqueue.start_pending(ids)
    return web.Response(text=serializer.encode(status))


COOKIES_PATH = os.path.join(config.STATE_DIR, 'cookies.txt')


def warn_if_cookiefile_shadowed():
    """Warn before an uploaded cookies file displaces an operator-configured one.

    Uploaded cookies deliberately win: the upload exists so cookies can be
    refreshed without restarting the container, and letting YTDL_OPTIONS win
    would leave a visible UI button doing nothing. But set_runtime_override
    writes straight into YTDL_OPTIONS, so the configured path is gone from the
    live config the moment an uploaded file is applied — after that, nothing
    downstream can report the conflict (delete_cookies' has_manual_cookiefile
    check cannot fire once the value has been replaced). This is the only point
    where both are still visible, so it is the only place the warning can be
    issued. Must be called before set_runtime_override. See issue #881, where
    the silence cost the reporter days of debugging.
    """
    configured = config.YTDL_OPTIONS.get('cookiefile')
    if isinstance(configured, str) and configured and configured != COOKIES_PATH:
        log.warning(
            'Uploaded cookies at %s take precedence over the cookiefile configured in '
            'YTDL_OPTIONS (%s), which will not be used. Delete the uploaded cookies from '
            'the UI to go back to the configured file.',
            COOKIES_PATH, configured)


@routes.post(config.URL_PREFIX + 'upload-cookies')
async def upload_cookies(request):
    reader = await request.multipart()
    field = await reader.next()
    if field is None or field.name != 'cookies':
        return web.Response(status=400, text=serializer.encode({'status': 'error', 'msg': 'No cookies file provided'}))

    max_size = 1_000_000  # 1MB limit
    size = 0
    content = bytearray()
    while True:
        chunk = await field.read_chunk()
        if not chunk:
            break
        size += len(chunk)
        if size > max_size:
            return web.Response(status=400, text=serializer.encode({'status': 'error', 'msg': 'Cookie file too large (max 1MB)'}))
        content.extend(chunk)

    tmp_cookie_path = f"{COOKIES_PATH}.tmp"
    with open(tmp_cookie_path, 'wb') as f:
        f.write(content)
    # Cookies are sensitive auth material; restrict to owner read/write only
    # (the container's default umask would otherwise leave them group/world readable).
    try:
        os.chmod(tmp_cookie_path, 0o600)
    except OSError as exc:
        log.warning(f'Could not restrict permissions on cookies file: {exc}')
    os.replace(tmp_cookie_path, COOKIES_PATH)
    warn_if_cookiefile_shadowed()
    config.set_runtime_override('cookiefile', COOKIES_PATH)
    log.info(f'Cookies file uploaded ({size} bytes)')
    return web.Response(text=serializer.encode({'status': 'ok', 'msg': f'Cookies uploaded ({size} bytes)'}))

@routes.post(config.URL_PREFIX + 'delete-cookies')
async def delete_cookies(request):
    has_uploaded_cookies = os.path.exists(COOKIES_PATH)
    configured_cookiefile = config.YTDL_OPTIONS.get('cookiefile')
    has_manual_cookiefile = isinstance(configured_cookiefile, str) and configured_cookiefile and configured_cookiefile != COOKIES_PATH

    if not has_uploaded_cookies:
        if has_manual_cookiefile:
            return web.Response(
                status=400,
                text=serializer.encode({
                    'status': 'error',
                    'msg': 'Cookies are configured manually via YTDL_OPTIONS (cookiefile). Remove or change that setting manually; UI delete only removes uploaded cookies.'
                })
            )
        return web.Response(status=400, text=serializer.encode({'status': 'error', 'msg': 'No uploaded cookies to delete'}))

    os.remove(COOKIES_PATH)
    config.remove_runtime_override('cookiefile')
    success, msg = config.load_ytdl_options()
    if not success:
        log.error(f'Cookies file deleted, but failed to reload YTDL_OPTIONS: {msg}')
        return web.Response(status=500, text=serializer.encode({'status': 'error', 'msg': f'Cookies file deleted, but failed to reload YTDL_OPTIONS: {msg}'}))

    log.info('Cookies file deleted')
    return web.Response(text=serializer.encode({'status': 'ok'}))

@routes.get(config.URL_PREFIX + 'cookie-status')
async def cookie_status(request):
    configured_cookiefile = config.YTDL_OPTIONS.get('cookiefile')
    has_configured_cookies = isinstance(configured_cookiefile, str) and os.path.exists(configured_cookiefile)
    has_uploaded_cookies = os.path.exists(COOKIES_PATH)
    exists = has_uploaded_cookies or has_configured_cookies
    return web.Response(text=serializer.encode({'status': 'ok', 'has_cookies': exists}))

@routes.get(config.URL_PREFIX + 'history')
async def history(request):
    history = { 'done': [], 'queue': [], 'pending': []}

    # Served from the in-memory queues (like the socket 'all' event) rather
    # than saved_items(), which reloads and re-compacts the on-disk state on
    # every call.
    for _, v in dqueue.queue.items():
        history['queue'].append(v.info)
    for _, v in dqueue.done.items():
        history['done'].append(v.info)
    for _, v in dqueue.pending.items():
        history['pending'].append(v.info)

    log.info("Sending download history")
    return web.Response(text=serializer.encode(history))

async def _emit_connect_finish(sid):
    """Slow connect-finish events, dispatched off the connect-ACK path.

    The socket.io connect ACK is sent only after the ``connect`` handler
    returns, so any work awaited there delays the handshake. ``get_custom_dirs()``
    runs ``path.glob('**/')`` over the whole download tree (over 100s on a
    large library) and ``get_options_update_time()`` touches the filesystem;
    emitting them inline kept the client stuck on "Connecting..." long past the
    engine.io ping window. Both are therefore dispatched as a background task
    after the handler has returned, so the ACK is immediate and the client
    connects instantly, receiving the directory list a moment later.
    """
    loop = asyncio.get_running_loop()
    if config.CUSTOM_DIRS:
        dirs = await loop.run_in_executor(None, get_custom_dirs)
        await sio.emit('custom_dirs', serializer.encode(dirs), to=sid)
    if config.YTDL_OPTIONS_FILE:
        options_update = await loop.run_in_executor(None, get_options_update_time)
        await sio.emit('ytdl_options_changed', serializer.encode(options_update), to=sid)

@sio.event
async def connect(sid, environ):
    log.info(f"Client connected: {sid}")
    # Gather + serialize on the event loop: ``dqueue.get()`` iterates the queue
    # dicts and the encoder reads ``DownloadInfo`` objects the progress hooks
    # are updating, so a worker thread risks ``RuntimeError: dictionary changed
    # size during iteration`` (the client would get no ``all`` event). A ~53 KB
    # payload serializes in milliseconds, so this costs nothing on the
    # handshake -- ``_save_dict_async`` serializes on the loop for the same
    # reason. 'all' goes out first: the UI populates its state from it before
    # the finer-grained events that may follow.
    await sio.emit('all', serializer.encode(dqueue.get()), to=sid)
    await sio.emit('subscriptions_all', serializer.encode([s.to_public_dict() for s in submgr.list_all()]), to=sid)
    await sio.emit('formats', serializer.encode(format_catalog.public_catalog()), to=sid)
    await sio.emit('configuration', serializer.encode(config.frontend_safe()), to=sid)
    # The slow directory / ytdl-options emits must NOT be awaited here: the
    # connect ACK is sent only when this handler returns, so awaiting them
    # would delay the handshake past the engine.io ping window. Dispatch them
    # as a background task (strong-referenced, failures logged) so the ACK
    # goes out immediately.
    bg_tasks.create_task(_emit_connect_finish(sid), name=f"connect_finish_{sid}")

_CUSTOM_DIRS_CACHE_TTL_SECONDS = 5
# (key, time, value) of the last listing; a connect storm reuses it.
_custom_dirs_cache = None


def _list_subdirs(base: str) -> list[str]:
    """Every directory under *base*, relative to it, minus the excluded ones.

    '' (the base itself) comes first, and is listed even when the directory
    is empty or does not exist yet. Paths are made relative with
    Path.relative_to rather than by stripping *base* as a string prefix,
    which with the default DOWNLOAD_DIR '.' also stripped the dot off
    '.hidden', listing it as 'hidden' where the exclude pattern missed it.
    """
    root = pathlib.Path(base)
    exclude = config.CUSTOM_DIRS_EXCLUDE_RE
    dirs = ['']
    for path in root.glob('**/'):
        rel = path.relative_to(root).as_posix()
        if rel == '.' or (exclude is not None and exclude.search(rel)):
            continue
        dirs.append(rel)
    return dirs


def get_custom_dirs():
    global _custom_dirs_cache
    now = time.monotonic()
    key = (config.DOWNLOAD_DIR, config.AUDIO_DOWNLOAD_DIR, config.CUSTOM_DIRS_EXCLUDE_REGEX)
    if (
        _custom_dirs_cache is not None
        and _custom_dirs_cache[0] == key
        and now - _custom_dirs_cache[1] < _CUSTOM_DIRS_CACHE_TTL_SECONDS
    ):
        return _custom_dirs_cache[2]

    download_dir = _list_subdirs(config.DOWNLOAD_DIR)
    audio_download_dir = download_dir
    if config.DOWNLOAD_DIR != config.AUDIO_DOWNLOAD_DIR:
        audio_download_dir = _list_subdirs(config.AUDIO_DOWNLOAD_DIR)

    result = {
        "download_dir": download_dir,
        "audio_download_dir": audio_download_dir
    }
    # Stamped once the walk is done, not with the time it began: a library
    # that takes longer to walk than the cache lives would otherwise never
    # be served from it.
    _custom_dirs_cache = (key, time.monotonic(), result)
    return result

@routes.get(config.URL_PREFIX)
async def index(request):
    response = web.FileResponse(os.path.join(config.BASE_DIR, 'ui/dist/metube/browser/index.html'))
    if 'metube_theme' not in request.cookies:
        response.set_cookie('metube_theme', config.DEFAULT_THEME)
    return response

@routes.get(config.URL_PREFIX + 'robots.txt')
async def robots(request):
    if config.ROBOTS_TXT:
        response = web.FileResponse(os.path.join(config.BASE_DIR, config.ROBOTS_TXT))
    else:
        response = web.Response(
            text="User-agent: *\nDisallow: /download/\nDisallow: /audio_download/\n"
        )
    return response

@routes.get(config.URL_PREFIX + 'version')
async def version(request):
    return web.json_response({
        "yt-dlp": yt_dlp_version,
        "version": os.getenv("METUBE_VERSION", "dev")
    })

@routes.get(config.URL_PREFIX + 'custom_logo')
async def custom_logo(request):
    if not config.CUSTOM_LOGO:
        return web.HTTPNotFound()
    if config.CUSTOM_LOGO.startswith(('http://', 'https://', '//', 'data:', 'blob:')):
        return web.HTTPFound(config.CUSTOM_LOGO)
    logo_path = os.path.join(config.BASE_DIR, config.CUSTOM_LOGO) if not os.path.isabs(config.CUSTOM_LOGO) else config.CUSTOM_LOGO
    if not os.path.isfile(logo_path):
        log.warning(f'Custom logo file not found: {logo_path}')
        return web.HTTPNotFound()
    return web.FileResponse(logo_path)

@routes.get(config.URL_PREFIX + 'custom.css')
async def custom_css(request):
    if not config.CUSTOM_CSS:
        return web.HTTPNotFound()
    if config.CUSTOM_CSS.startswith(('http://', 'https://', '//')):
        return web.HTTPFound(config.CUSTOM_CSS)
    css_path = os.path.join(config.BASE_DIR, config.CUSTOM_CSS) if not os.path.isabs(config.CUSTOM_CSS) else config.CUSTOM_CSS
    if not os.path.isfile(css_path):
        log.warning(f'Custom CSS file not found: {css_path}')
        return web.HTTPNotFound()
    return web.FileResponse(css_path)

if config.URL_PREFIX != '/':
    @routes.get('/')
    async def index_redirect_root(request):
        return web.HTTPFound(config.URL_PREFIX)

    @routes.get(config.URL_PREFIX[:-1])
    async def index_redirect_dir(request):
        return web.HTTPFound(config.URL_PREFIX)

routes.static(config.URL_PREFIX + 'download/', config.DOWNLOAD_DIR, show_index=config.DOWNLOAD_DIRS_INDEXABLE)
routes.static(config.URL_PREFIX + 'audio_download/', config.AUDIO_DOWNLOAD_DIR, show_index=config.DOWNLOAD_DIRS_INDEXABLE)
routes.static(config.URL_PREFIX, os.path.join(config.BASE_DIR, 'ui/dist/metube/browser'))
try:
    app.add_routes(routes)
except ValueError as e:
    if 'ui/dist/metube/browser' in str(e):
        raise RuntimeError('Could not find the frontend UI static assets. Please run `node_modules/.bin/ng build` inside the ui folder') from e
    raise e

# https://github.com/aio-libs/aiohttp/pull/4615 waiting for release
# @routes.options(config.URL_PREFIX + 'add')
async def add_cors(request):
    return web.Response(text=serializer.encode({"status": "ok"}))

app.router.add_route('OPTIONS', config.URL_PREFIX + 'add', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'browse', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'cancel-add', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'retry', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'subscribe', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'subscriptions', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'subscriptions/update', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'subscriptions/delete', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'subscriptions/check', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'upload-cookies', add_cors)
app.router.add_route('OPTIONS', config.URL_PREFIX + 'delete-cookies', add_cors)

async def on_prepare(request, response):
    origin = request.headers.get('Origin')
    if not origin or not _cors_origins:
        return

    # Naming an origin in CORS_ALLOWED_ORIGINS is a deliberate trust grant, so
    # such an origin may send credentials: the cookie or Authorization header
    # that a reverse proxy in front of MeTube checks. Without this a bookmarklet
    # cannot reach an authenticated instance at all (issue #155).
    #
    # The '*' wildcard is emphatically not such a grant — it matches origins the
    # operator never enumerated, including every site the user happens to visit.
    # Echoing the origin back (which we must do, since '*' is illegal alongside
    # credentials) and allowing credentials would let any page drive the user's
    # instance with the user's own session. So the wildcard keeps exactly the
    # uncredentialed behaviour it has always had, and a wildcard anywhere in the
    # list disables credentials for every origin in it.
    #
    # Derived here rather than held in a second module global so the wildcard
    # test and the membership test can never disagree about the same list.
    wildcard = '*' in _cors_origins
    trusted = not wildcard and origin in _cors_origins
    if not (wildcard or trusted):
        return

    response.headers['Access-Control-Allow-Origin'] = origin
    # Authorization rides on the same grant: allowing it under the wildcard
    # would let an arbitrary page attempt credentials against an instance it
    # can already reach, from inside the victim's network.
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization' if trusted else 'Content-Type'
    if trusted:
        response.headers['Access-Control-Allow-Credentials'] = 'true'

    # The response now differs per Origin, so a shared cache must not hand one
    # origin's Allow-Origin to another.
    vary = response.headers.get('Vary')
    if not vary:
        response.headers['Vary'] = 'Origin'
    elif 'origin' not in (v.strip().lower() for v in vary.split(',')):
        response.headers['Vary'] = f'{vary}, Origin'

app.on_response_prepare.append(on_prepare)


async def download_headers(request, response):
    # A response hook, not middleware: a FileResponse picks its Content-Type
    # only as it is prepared.
    if not request.path.startswith((config.URL_PREFIX + 'download/', config.URL_PREFIX + 'audio_download/')):
        return
    response.headers['X-Content-Type-Options'] = 'nosniff'
    if response.status != 304:
        if _sandbox_download(response.content_type):
            response.headers['Content-Security-Policy'] = 'sandbox'
        return
    # A 304 is prepared without a Content-Type, so the type has to come from
    # the file name, as it did for the full response. A browser merges these
    # headers into its cached copy: sandboxing a video here would stop it from
    # playing again. The policy is sent empty rather than left out, since only
    # that clears a 'sandbox' an earlier release put in the cached copy.
    content_type, encoding = mimetypes.guess_file_type(request.path)
    if encoding or not content_type:
        content_type = 'application/octet-stream'
    response.headers['Content-Security-Policy'] = 'sandbox' if _sandbox_download(content_type) else ''

app.on_response_prepare.append(download_headers)

def isAccessLogEnabled():
    if config.ENABLE_ACCESSLOG:
        return access_logger
    else:
        return None

if __name__ == '__main__':
    logging.getLogger().setLevel(parseLogLevel(config.LOGLEVEL) or logging.INFO)
    # An empty HOST binds every interface on both stacks; print the '*' spelling
    # that selects it rather than a bare ':8081'.
    log.info(f"Listening on {config.HOST or '*'}:{config.PORT}")


    # Auto-detect cookie file on startup
    if os.path.exists(COOKIES_PATH):
        warn_if_cookiefile_shadowed()
        config.set_runtime_override('cookiefile', COOKIES_PATH)
        log.info(f'Cookie file detected at {COOKIES_PATH}')

    if config.HTTPS:
        ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_context.load_cert_chain(certfile=config.CERTFILE, keyfile=config.KEYFILE)
        web.run_app(app, host=config.HOST, port=config.PORT, ssl_context=ssl_context, access_log=isAccessLogEnabled(),
                    shutdown_timeout=_SHUTDOWN_REQUEST_SECONDS)
    else:
        web.run_app(app, host=config.HOST, port=config.PORT, access_log=isAccessLogEnabled(),
                    shutdown_timeout=_SHUTDOWN_REQUEST_SECONDS)
    if _RESTART_FOR_UPDATE:
        sys.exit(42)
