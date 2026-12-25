import os
import yt_dlp
import collections
import collections.abc
import contextlib
import copy
from collections import OrderedDict
import time
import asyncio
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import logging
import math
import re
import signal
import sys
import types
from typing import Any, Optional

import yt_dlp.networking.impersonate
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import STR_FORMAT_RE_TMPL, STR_FORMAT_TYPES
import bg_tasks
from dl_formats import get_format, get_opts, merge_ytdl_option_layers
from download_options import DownloadOptions
import format_catalog
from music_metadata import MusicMetadataPreProcessor
from datetime import datetime
from state_store import AtomicJsonStore, from_json_compatible, read_legacy_shelf, to_json_compatible
from subscriptions import (
    _entry_id, _pot_provider_urls, annotate_feed_entry, closing_ydl, extraction_guard,
    entry_position, is_channel_extraction, mark_shared_url_entries, split_item_url, unexpected_ytdl_error,
)
from url_guard import validate_url, install_socket_guard, download_proxies
import ffmpeg_guard  # noqa: F401 -- importing it puts ffmpeg's connections behind the guard
from urllib.parse import urlsplit

log = logging.getLogger('ytdl')


# Fragmented and live downloads can emit a warning per fragment, and the joined
# text is persisted with the completed queue and broadcast to every client, so
# only the last few distinct warnings are kept.
_MAX_RETAINED_WARNINGS = 5

_REPORT_LABEL_RE = re.compile(r'^(?:ERROR|WARNING):\s*')


def _report_body(message):
    """yt-dlp labels errors with an ``ERROR:`` prefix but hands warnings to the
    logger unlabelled, so compare the two with any such label removed."""
    return _REPORT_LABEL_RE.sub('', message).strip()


class _DownloadYtdlLogger:
    """Forward yt-dlp output while retaining warnings for failed downloads."""

    def __init__(self):
        self._warnings = collections.deque(maxlen=_MAX_RETAINED_WARNINGS)

    @property
    def warnings(self):
        return list(self._warnings)

    def debug(self, msg):
        log.debug('%s', msg)

    def warning(self, msg):
        log.warning('%s', msg)
        if msg is not None and (warning := str(msg).strip()) and warning not in self._warnings:
            self._warnings.append(warning)

    def error(self, msg):
        log.error('%s', msg)

    def failure_message(self, error_text):
        """Retained warnings followed by *error_text*, kept last so the actual
        error stays prominent under the context that explains it."""
        lines = self.warnings
        error_text = (error_text or '').strip()
        if not error_text:
            return '\n'.join(lines)
        if lines and _report_body(lines[-1]) == _report_body(error_text):
            lines.pop()
        lines.append(error_text)
        return '\n'.join(lines)


class _ExtractYtdlLogger(_DownloadYtdlLogger):
    """Forward yt-dlp output from an add's extraction and remember why it came
    back empty. extract_info returns None, without raising, in two cases: the
    URL is already recorded in the download archive (checked before any
    extraction), or an ignoreerrors option turned an extraction error into a
    logged one."""

    # The notice YoutubeDL.extract_info prints for an archived URL. Pinned by a
    # real-extraction test, so a yt-dlp upgrade that rewords it fails there.
    _ARCHIVE_NOTICE = 'has already been recorded in the archive'

    def __init__(self):
        super().__init__()
        self.in_archive = False
        self.errors = []

    def debug(self, msg):
        super().debug(msg)
        if msg is not None and self._ARCHIVE_NOTICE in str(msg):
            self.in_archive = True

    def error(self, msg):
        super().error(msg)
        if msg is not None and (error := str(msg).strip()):
            self.errors.append(error)

    def empty_result_message(self):
        if self.in_archive:
            return ('Already recorded in the download archive, so yt-dlp skipped it. To download it '
                    'again, use a preset or override with "download_archive": null.')
        if self.errors:
            return self.errors[-1]
        return 'yt-dlp returned nothing for this URL; see the MeTube log for its output.'


# Python 3.14 switches the default multiprocessing start method on Linux
# (this app's only supported deployment target, per the Dockerfile) from fork
# to forkserver. Download._download relies on inheriting process state the
# way fork provides, so pin it back on Linux specifically.
#
# This must NOT be widened to "prefer fork wherever available": on macOS the
# platform default has long been spawn (never fork) precisely because forking
# a multi-threaded parent is hazardous — inherited locks held by threads that
# vanish in the child can deadlock it silently before it does any work. This
# app creates background threads (executors, notifier callbacks) well before
# any download starts, so forcing fork there reproduces exactly that hazard.
_MP_CTX = (
    multiprocessing.get_context("fork")
    if sys.platform.startswith("linux") and "fork" in multiprocessing.get_all_start_methods()
    else multiprocessing.get_context()
)

# Grace period between SIGINT (lets yt-dlp/ffmpeg finalize the partial file,
# e.g. when cancelling a livestream) and SIGKILL escalation.
_CANCEL_GRACE_SECONDS = 15
# At shutdown the wait is done in place (see DownloadQueue.close) and is
# shorter: with the wait for open requests that comes before it (see
# _SHUTDOWN_REQUEST_SECONDS in main.py) and everything after it, it has to end
# inside the time a container runtime gives a stopping container before it
# kills it. Docker's default is 10 s; some runtimes give 5.
_SHUTDOWN_GRACE_SECONDS = 3

_LIVE_CHECK_INTERVAL = 60
_LIVE_MAX_CHECK_INTERVAL = 3600
# Consecutive probe failures (network blips, rate limits, transient extractor
# errors) tolerated before a scheduled live download is abandoned as errored.
_LIVE_PROBE_MAX_FAILURES = 5

# How often yt-dlp retries a failed transfer. Used as a library it doesn't
# retry at all unless told to: the CLI's default of 10 comes from its option
# parser, not from YoutubeDL. With no retries, a dropped connection fails the
# download, and in HLS/DASH the fragment is skipped and the file still
# finishes with a gap.
_DOWNLOAD_RETRIES = 10
# yt-dlp also retries back to back unless told to wait, so a connection that
# takes a few seconds to come back would use all 10 up at once. Exponential
# waits capped at a minute, the CLI's `--retry-sleep http:exp=1:60`, spread
# them over about five minutes. Only the 'http' retries wait: they cover 5xx
# and network errors, including inside a fragment. The 'fragment' retries also
# cover 4xx, so a wait there would hold every missing fragment for five minutes
# before yt-dlp skips it.
_RETRY_SLEEP_MAX_SECONDS = 60


def _retry_sleep(n: int) -> float:
    """Seconds to wait before retry n+1 (yt-dlp passes n = attempt - 1)."""
    return min(2.0 ** n, _RETRY_SLEEP_MAX_SECONDS)


class _AlbumArtistPostProcessor(PostProcessor):
    """Fill missing album-artist metadata from yt-dlp's album-level signals."""

    _TOPIC_SUFFIX = ' - Topic'

    @staticmethod
    def _has_value(value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple)):
            return any(_AlbumArtistPostProcessor._has_value(item) for item in value)
        return value is not None

    @staticmethod
    def _main_artist(info) -> Optional[str]:
        artists = info.get('artists')
        candidates = artists if isinstance(artists, list) else [info.get('artist')]
        for candidate in candidates:
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            # YouTube Music uses a spaced middle dot between credited artists.
            # The first credit is the primary artist for normal albums.
            return candidate.split(' · ', 1)[0].strip()
        return None

    @classmethod
    def _topic_artist(cls, info) -> Optional[str]:
        for field in ('channel', 'uploader'):
            value = info.get(field)
            if not isinstance(value, str) or not value.endswith(cls._TOPIC_SUFFIX):
                continue
            if artist := value[:-len(cls._TOPIC_SUFFIX)].strip():
                return artist
        return None

    def run(self, info):
        if not self._has_value(info.get('album')):
            return [], info
        if self._has_value(info.get('album_artist')) or self._has_value(info.get('album_artists')):
            return [], info

        if artist := self._topic_artist(info) or self._main_artist(info):
            info['album_artist'] = artist
        return [], info


def _merge_option_dict(ours: dict, theirs: Any, *, str_key: Optional[str] = None) -> dict:
    """Overlay a user-supplied yt-dlp dict option onto MeTube's own.

    User keys win, so a deliberate override still takes effect. yt-dlp also
    accepts a bare string for some of these options (``outtmpl``), meaning the
    *str_key* entry; anything else unusable is ignored with a warning rather
    than passed on to fail inside yt-dlp.
    """
    if theirs is None:
        return dict(ours)
    if isinstance(theirs, dict):
        return {**ours, **theirs}
    if str_key is not None and isinstance(theirs, str):
        return {**ours, str_key: theirs}
    log.warning(f'Ignoring a yt-dlp option that should be a dict, got {theirs!r}')
    return dict(ours)


def _is_within_directory(real_base: str, real_target: str) -> bool:
    """True if ``real_target`` is inside (or equal to) ``real_base``.

    Both arguments must already be resolved with ``os.path.realpath``. Uses
    ``commonpath`` rather than ``startswith`` so a sibling directory sharing a
    name prefix (e.g. base ``/downloads`` vs ``/downloads-secret``) cannot be
    reached via ``../downloads-secret``.
    """
    try:
        return os.path.commonpath([real_base, real_target]) == real_base
    except ValueError:
        # Raised when paths are on different drives (Windows) or mix
        # absolute/relative; treat as outside the base directory.
        return False


# Characters that are invalid in Windows/NTFS path components. These are pre-
# sanitised when substituting playlist/channel titles into output templates so
# that downloads do not fail on NTFS-mounted volumes or Windows Docker hosts.
_WINDOWS_INVALID_PATH_CHARS = re.compile(r'[\\:*?"<>|]')
_PATH_SEP_OR_TRAVERSAL = re.compile(r'[\\/]|\.\.')


def _sanitize_path_component(value: Any) -> Any:
    """Replace characters that are invalid in Windows path components with '_'.

    Non-string values (int, float, None, …) are passed through unchanged so
    that numeric format specs (e.g. ``%(playlist_index)02d``) still work.
    Only string values are sanitised because Windows-invalid characters are
    only a concern for human-readable strings (titles, channel names, etc.)
    that may end up as directory names.  Path separators and ``..`` segments
    are also collapsed so attacker-controlled playlist/channel titles cannot
    escape the download directory via the output template.
    """
    if not isinstance(value, str):
        return value
    value = _WINDOWS_INVALID_PATH_CHARS.sub('_', value)
    value = _PATH_SEP_OR_TRAVERSAL.sub('_', value)
    return value.lstrip('.').strip() or '_'


# Room left for the suffixes yt-dlp appends after prepare_filename has run:
# '.part' and '.ytdl' while the download is in flight, '.f<format_id>' for a
# stream fetched on its own before merging, '-Frag<n>' for fragmented
# downloads. A name trimmed to exactly the limit would still fail the moment
# one of those is added, which is what the '.part' in the reported errors is.
_NAME_SUFFIX_RESERVE_BYTES = 32
# POSIX guarantees at least this much, and it is what ext4/xfs/btrfs allow.
_FALLBACK_NAME_MAX_BYTES = 255
# Keep a recognisable stem even on a filesystem with a very short limit.
_MIN_STEM_BYTES = 16
# Longer than this is not really an extension (a title ending in '.something'),
# so the whole name is treated as the stem rather than preserving it.
_MAX_EXT_BYTES = 16


def _name_max_bytes(directory: str) -> int:
    """The filesystem's filename limit, in bytes, for *directory*."""
    try:
        return int(os.pathconf(directory or '.', 'PC_NAME_MAX'))
    except (OSError, ValueError, AttributeError):
        # The directory may not exist yet (CREATE_CUSTOM_DIRS makes it during
        # the download), and pathconf is not available on every platform.
        return _FALLBACK_NAME_MAX_BYTES


def _trim_to_name_max(path: str) -> str:
    """Shorten the final component of *path* to what the filesystem accepts.

    The limit is a byte count, not a character count: a title of accented or
    CJK characters hits it in half as many characters, or fewer. The extension
    is preserved, since it is what decides how the file is handled afterwards.
    """
    directory, name = os.path.split(path)
    if not name:
        return path
    encoded = name.encode('utf-8', 'surrogatepass')
    limit = _name_max_bytes(directory) - _NAME_SUFFIX_RESERVE_BYTES
    if len(encoded) <= limit:
        return path

    stem, ext = os.path.splitext(name)
    ext_bytes = ext.encode('utf-8', 'surrogatepass')
    if len(ext_bytes) > _MAX_EXT_BYTES:
        stem, ext, ext_bytes = name, '', b''
    stem_limit = max(limit - len(ext_bytes), _MIN_STEM_BYTES)
    # 'ignore' drops a multi-byte character the cut landed inside of.
    trimmed = stem.encode('utf-8', 'surrogatepass')[:stem_limit].decode('utf-8', 'ignore').rstrip()
    return os.path.join(directory, (trimmed or '_') + ext)


# Names MeTube reads its state from inside STATE_DIR: the JSON stores and the
# shelve files of the legacy format they replaced, which are still read when
# no JSON store exists yet.
_STATE_FILE_NAMES = frozenset(
    stem + suffix
    for stem in ('queue', 'completed', 'pending', 'subscriptions')
    for suffix in ('', '.json', '.db', '.dat', '.dir', '.bak', '.pag')
)


def _is_state_path(real_state_dir: str | None, real_roots, real_target: str) -> bool:
    """True if a download writing ``real_target`` could plant a file MeTube loads as state.

    All arguments must already be resolved with ``os.path.realpath``. When
    STATE_DIR sits inside a download root (the Docker image keeps it at
    ``/downloads/.metube``), nothing a download writes belongs anywhere in it.
    When STATE_DIR is itself a download root or contains one (both default to
    ``.`` when run from source), downloads legitimately land beside the state
    files, so only the state file names are protected.
    """
    if not real_state_dir or not _is_within_directory(real_state_dir, real_target):
        return False
    if not any(_is_within_directory(real_state_dir, root) for root in real_roots):
        return True
    return (
        os.path.dirname(real_target) == real_state_dir
        and os.path.basename(real_target) in _STATE_FILE_NAMES
    )


class _ConfinedYoutubeDL(yt_dlp.YoutubeDL):
    """A ``YoutubeDL`` that refuses to emit any output path outside the allowed roots.

    This is the single authoritative enforcement of MeTube's download-directory
    containment invariant. yt-dlp expands output templates at download time using
    metadata that is fully attacker-controlled (``%(title)s``, ``%(uploader)s``,
    ``%(section_title)s`` from chapter titles, …) and, on POSIX hosts, does *not*
    neutralise a ``..`` path component — so any template segment resolving to
    ``..`` next to a literal separator (or an absolute template) can traverse out
    of the download directory. Every output path — main file, split-chapter files,
    thumbnails, subtitles, infojson — is produced by ``prepare_filename``, so
    validating its result here covers them all, regardless of which template or
    metadata field carries the traversal. Checking the resolved path (rather than
    the template string) is what makes this robust: the ``..`` only exists after
    expansion, so no ingress string check can see it.

    ``state_dir`` is refused even where it lies inside an allowed root (see
    ``_is_state_path``): a file a download writes there would be read back as
    MeTube's own state on the next start.
    """

    def __init__(self, params=None, *, allowed_roots=(), state_dir=None, **kwargs):
        self._allowed_roots = [os.path.realpath(r) for r in allowed_roots if r]
        self._state_dir = os.path.realpath(state_dir) if state_dir else None
        self._reused_file = None
        super().__init__(params=params, **kwargs)

    def prepare_filename(self, *args, **kwargs):
        filename = super().prepare_filename(*args, **kwargs)
        # Titles long enough to exceed the filesystem's filename limit are
        # common on some sites, and the download fails outright when they do.
        # Every output path comes through here, so trimming once keeps the
        # main file, its chapter files, thumbnails and subtitles consistent.
        if filename and filename != '-':
            filename = _trim_to_name_max(filename)
        if filename and filename != '-' and self._allowed_roots:
            resolved = os.path.realpath(filename)
            if not any(_is_within_directory(root, resolved) for root in self._allowed_roots):
                raise yt_dlp.utils.DownloadError(
                    f'Refusing to write outside the download directory: {filename}'
                )
            if _is_state_path(self._state_dir, self._allowed_roots, resolved):
                raise yt_dlp.utils.DownloadError(
                    f"Refusing to write into MeTube's state directory: {filename}"
                )
        return filename

    # yt-dlp takes a finished file with the name it is about to download as its
    # own source, and deletes that source once it has converted it. Downloading
    # a video's audio could so delete the video, saved earlier by a download of
    # its own. Such a file is kept. One in a separate TEMP_DIR is a leftover of
    # this download, and still goes.
    def post_process(self, filename, info, files_to_move=None):
        in_place = os.path.dirname(os.path.abspath(filename)) == info.get('__finaldir')
        self._reused_file = filename if in_place and not info.get('__real_download') else None
        return super().post_process(filename, info, files_to_move)

    def _delete_downloaded_files(self, *files_to_delete, **kwargs):
        super()._delete_downloaded_files(
            *(f for f in files_to_delete if f != self._reused_file), **kwargs)


# Regex matching yt-dlp output-template field references, e.g. ``%(title)s``
# or ``%(playlist_index)03d``.  Built from yt-dlp's own ``STR_FORMAT_RE_TMPL``
# so that it stays in sync with upstream changes to the template syntax.
_OUTTMPL_FIELD_RE = re.compile(
    STR_FORMAT_RE_TMPL.format('[^)]+', f'[{STR_FORMAT_TYPES}ljhqBUDS]')
)


# The instance _resolve_outtmpl_fields evaluates templates with. Built once:
# that runs on the event loop for every entry of a playlist being added, and
# building a YoutubeDL takes tens of milliseconds, which for a 1000-item
# playlist came to over half a minute of blocked loop. It never fetches
# anything, so it holds no connections that would need closing.
_OUTTMPL_EVALUATOR = yt_dlp.YoutubeDL({'quiet': True})


def _resolve_outtmpl_fields(template: str, info_dict: dict, prefixes: tuple[str, ...]) -> str:
    """Resolve specific fields in an output template using yt-dlp's template engine.

    Only field references whose root name starts with one of *prefixes* are
    evaluated.  All other references are left untouched so that yt-dlp can
    resolve them later during the actual download.

    This delegates to ``YoutubeDL.evaluate_outtmpl`` for each targeted field
    reference, giving access to the full yt-dlp template syntax (defaults,
    conditional formatting, math operations, datetime formatting, etc.).
    """
    for match in reversed(list(_OUTTMPL_FIELD_RE.finditer(template))):
        key = match.group('key')
        if key is None:
            continue
        root = re.match(r'\w+', key)
        if root is None or not root.group(0).startswith(prefixes):
            continue
        resolved = _OUTTMPL_EVALUATOR.evaluate_outtmpl(match.group(0), info_dict)
        template = template[:match.start()] + resolved + template[match.end():]

    return template


# The postprocessors yt-dlp's CLI runs after ModifyChapters (the order is in
# get_postprocessors, yt_dlp/__init__.py). ModifyChapters removes segments by
# rebuilding the file, which carries over neither tags nor chapter marks, and
# fails on some containers once a cover is embedded -- so whatever writes
# those has to come after it.
_RUN_AFTER_MODIFY_CHAPTERS = frozenset({
    'FFmpegMetadata', 'EmbedThumbnail', 'FFmpegSplitChapters', 'XAttrMetadata',
})


def _insert_modify_chapters(postprocessors: list, modify_chapters: dict) -> None:
    """Put ModifyChapters into *postprocessors* where yt-dlp's CLI would run it.

    yt-dlp runs the postprocessors of a stage in list order. The list holds
    MeTube's own (dl_formats) followed by any from YTDL_OPTIONS, so the place
    is before the first one, from either, that has to follow the cut; or last
    if none does, after conversions and subtitle embedding as in the CLI.
    """
    for index, postprocessor in enumerate(postprocessors):
        if (isinstance(postprocessor, dict)
                and postprocessor.get('key') in _RUN_AFTER_MODIFY_CHAPTERS
                and postprocessor.get('when', 'post_process') == 'post_process'):
            postprocessors.insert(index, modify_chapters)
            return
    postprocessors.append(modify_chapters)


def _join_prefix(prefix: str, name: str) -> str:
    """*prefix* before *name*, with a '.' between them unless the prefix already
    ends in a separator: "Show - " gives "Show - Title", not "Show - .Title" (#994)."""
    if prefix[-1:].isspace() or prefix.endswith(('-', '_', '.')):
        return f'{prefix}{name}'
    return f'{prefix}.{name}'


def _prefix_outtmpl_basename(template: str, prefix: str) -> str:
    """Put *prefix* on the final path component, keeping '/' separators."""
    directory, _, name = template.rpartition('/')
    return f'{directory}/{_join_prefix(prefix, name)}' if directory else _join_prefix(prefix, name)


_MAX_ENTRY_SANITIZE_DEPTH = 64


def _sanitize_entry(obj, _depth=0):
    """Recursively normalize yt-dlp ``info_dict`` data so it can be persisted.

    Live streams and newer yt-dlp versions may nest generators, iterators, sets, or
    objects that cannot be stored (e.g. locks) inside the extracted metadata.
    Containers become lists and dicts; a leaf the JSON state store cannot
    encode becomes None. (This used to test leaves with pickle, from when the
    queues were shelves: a value that pickled but was not JSON then failed the
    state write, and with it the add.)
    """
    if _depth > _MAX_ENTRY_SANITIZE_DEPTH:
        return None
    if obj is None or isinstance(obj, (bool, int, float, str, bytes)):
        return obj
    if isinstance(obj, types.GeneratorType):
        return _sanitize_entry(list(obj), _depth + 1)
    if isinstance(obj, collections.abc.Mapping):
        return {k: _sanitize_entry(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(_sanitize_entry(x, _depth + 1) for x in obj)
    if isinstance(obj, (set, frozenset)):
        return [_sanitize_entry(x, _depth + 1) for x in obj]
    if isinstance(obj, collections.deque):
        return [_sanitize_entry(x, _depth + 1) for x in obj]
    if isinstance(obj, collections.abc.Iterator):
        try:
            return _sanitize_entry(list(obj), _depth + 1)
        except Exception:
            return None
    try:
        to_json_compatible(obj)
        return obj
    except TypeError:
        return None


def _convert_srt_to_txt_file(subtitle_path: str):
    """Convert an SRT subtitle file into plain text by stripping cue numbers/timestamps."""
    txt_path = os.path.splitext(subtitle_path)[0] + ".txt"
    try:
        with open(subtitle_path, "r", encoding="utf-8", errors="replace") as infile:
            content = infile.read()

        # Normalize newlines so cue splitting is consistent across platforms.
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        cues = []
        # The caption format may resolve to a VTT file even when srt/txt was
        # requested (yt-dlp falls back when the extractor doesn't offer the
        # requested ext). VTT header metadata (WEBVTT/NOTE/STYLE and
        # "Kind:"/"Language:" fields) only ever appears BEFORE the first timed
        # cue, so only strip it while still in that header region — otherwise a
        # real caption line like "Kind: regards" would be dropped as metadata.
        seen_cue = False
        for block in re.split(r"\n{2,}", content):
            lines = [line.strip() for line in block.split("\n") if line.strip()]
            if not lines:
                continue
            has_timing = any("-->" in line for line in lines)
            if not seen_cue and not has_timing:
                # Still in the header region: drop metadata-only blocks
                # (WEBVTT/NOTE/STYLE, or blocks made entirely of "Key: value"
                # header fields such as a standalone "Kind:/Language:" block).
                if re.match(r"^(WEBVTT|NOTE|STYLE)\b", lines[0]) or all(
                    re.match(r"^[A-Za-z][\w-]*:\s", line) for line in lines
                ):
                    continue
            if has_timing:
                seen_cue = True
            timing_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
            if timing_index is not None:
                lines = lines[timing_index + 1:]
            elif re.fullmatch(r"\d+", lines[0]):
                # A cue number cut off from its timing line by a blank line.
                lines = lines[1:]

            text_lines = []
            for line in lines:
                if "-->" in line:
                    continue
                clean_line = re.sub(r"<[^>]+>", "", line).strip()
                if clean_line:
                    text_lines.append(clean_line)
            if text_lines:
                cues.append(" ".join(text_lines))

        with open(txt_path, "w", encoding="utf-8") as outfile:
            if cues:
                outfile.write("\n".join(cues))
                outfile.write("\n")
        return txt_path
    except OSError as exc:
        log.warning(f"Failed to convert subtitle file {subtitle_path} to txt: {exc}")
        return None

class DownloadQueueNotifier:
    async def added(self, dl):
        raise NotImplementedError

    async def updated(self, dl):
        raise NotImplementedError

    async def completed(self, dl):
        raise NotImplementedError

    async def canceled(self, id):
        raise NotImplementedError

    async def cleared(self, id):
        raise NotImplementedError

# What a stored DownloadInfo gets for a field it does not carry: records
# written before the field existed, and the progress fields a compact record
# leaves out. Adding a field to DownloadInfo means adding its default here.
_DOWNLOAD_INFO_DEFAULTS: dict[str, Any] = {
    "codec": "auto",
    "folder": "",
    "custom_name_prefix": "",
    "playlist_item_limit": 0,
    "split_by_chapters": False,
    "sponsorblock": False,
    "audio_tags": "with_cover",
    "video_password": None,
    "chapter_template": "",
    "subtitle_language": "en",
    "subtitle_mode": "prefer_manual",
    "ytdl_options_overrides": {},
    "entry": None,
    "subtitle_files": [],
    "chapter_files": [],
    "clip_start": None,
    "clip_end": None,
    "live_status": None,
    "live_release_timestamp": None,
    "status": "pending",
    "msg": None,
    "percent": None,
    "speed": None,
    "eta": None,
    "size": None,
    "duration": None,
    "error": None,
}


# Download types whose result is a media file with a running time. A thumbnail
# or caption file has none, even though the video it came from does.
_TIMED_DOWNLOAD_TYPES = ("video", "audio")


def _media_duration(value: Any) -> Optional[float]:
    """yt-dlp's ``duration`` in seconds, or None when it is missing or not a
    usable number (bools, strings, NaN, infinity, negatives)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _clipped_duration(duration: Optional[float], clip_start, clip_end) -> Optional[float]:
    """The running time of the file a download produces: the whole media, or
    only the section clip_start/clip_end cut out of it."""
    if clip_start is None and clip_end is None:
        return duration
    start = max(float(clip_start or 0.0), 0.0)
    end = float(clip_end) if clip_end is not None else None
    if duration is not None:
        end = duration if end is None else min(end, duration)
    if end is None or end < start:
        return None
    return end - start


class DownloadInfo:
    def __init__(
        self,
        id,
        title,
        url,
        quality,
        download_type,
        codec,
        format,
        folder,
        custom_name_prefix,
        error,
        entry,
        playlist_item_limit,
        split_by_chapters,
        chapter_template,
        subtitle_language="en",
        subtitle_mode="prefer_manual",
        ytdl_options_presets=None,
        ytdl_options_overrides=None,
        clip_start=None,
        clip_end=None,
        live_status=None,
        live_release_timestamp=None,
        sponsorblock=False,
        audio_tags='with_cover',
        video_password=None,
    ):
        self.id = id if len(custom_name_prefix) == 0 else _join_prefix(custom_name_prefix, id)
        self.title = title if len(custom_name_prefix) == 0 else _join_prefix(custom_name_prefix, title)
        self.url = url
        self.quality = quality
        self.download_type = download_type
        self.codec = codec
        self.format = format
        self.folder = folder
        self.custom_name_prefix = custom_name_prefix
        self.msg = self.percent = self.speed = self.eta = None
        # 'pending' means "waiting for the user to press Start" — an item added
        # with auto_start=False, sitting in self.pending. A download that is in
        # self.queue waiting for a MAX_CONCURRENT_DOWNLOADS slot is 'queued'
        # instead: it starts on its own and there is nothing to press. Keeping
        # both under one name left the UI showing a Start button that silently
        # did nothing (#1081).
        self.status = "pending"
        self.size = None
        self.timestamp = time.time_ns()
        self.error = error
        # Strip values the state store cannot hold (generators, iterators, locks, etc.)
        self.entry = _sanitize_entry(entry) if entry is not None else None
        self.playlist_item_limit = playlist_item_limit
        self.split_by_chapters = split_by_chapters
        self.sponsorblock = sponsorblock
        self.audio_tags = audio_tags
        self.video_password = video_password
        self.chapter_template = chapter_template
        self.subtitle_language = subtitle_language
        self.subtitle_mode = subtitle_mode
        self.ytdl_options_presets = list(ytdl_options_presets or [])
        self.ytdl_options_overrides = dict(ytdl_options_overrides or {})
        self.clip_start = clip_start
        self.clip_end = clip_end
        self.live_status = live_status
        self.live_release_timestamp = live_release_timestamp
        self.subtitle_files = []
        self.duration = None
        self.set_duration(entry.get("duration") if isinstance(entry, dict) else None)

    def set_duration(self, source_duration) -> None:
        """Record how long the downloaded file runs, given the source media's
        ``duration`` as yt-dlp reports it. A missing or unusable value keeps
        the one already known, so a later report without a duration does not
        blank what extraction found."""
        if getattr(self, "download_type", None) not in _TIMED_DOWNLOAD_TYPES:
            self.duration = None
            return
        duration = _clipped_duration(
            _media_duration(source_duration),
            getattr(self, "clip_start", None),
            getattr(self, "clip_end", None),
        )
        if duration is not None:
            self.duration = duration

    # Fields that are useful server-side but must not be broadcast to browser
    # clients: ``entry`` is the full yt-dlp info-dict (potentially large and
    # re-sent on every progress tick), ``subtitle_files`` is only used
    # internally to derive the primary caption ``filename``, and
    # ``video_password`` is a secret supplied by the user that must never
    # reach browser clients (Socket.IO broadcasts, /history, etc.).
    _PUBLIC_EXCLUDED_FIELDS = ("entry", "subtitle_files", "video_password")

    def to_public_dict(self) -> dict:
        """Return the client-facing view, omitting server-only/bulky fields."""
        return {
            k: v
            for k, v in self.__dict__.items()
            if k not in self._PUBLIC_EXCLUDED_FIELDS
        }

    def __setstate__(self, state):
        """BACKWARD COMPATIBILITY: migrate old DownloadInfo from persistent queue files."""
        self.__dict__.update(state)
        if 'download_type' not in state:
            self.__dict__.update(format_catalog.from_legacy_selection(
                state.get('format'), state.get('quality'),
                state.get('video_codec'), state.get('subtitle_format')))
            self.__dict__.pop('video_codec', None)
            self.__dict__.pop('subtitle_format', None)

        for name, default in _DOWNLOAD_INFO_DEFAULTS.items():
            if name not in self.__dict__:
                # A copy, so records never share one mutable default.
                setattr(self, name, copy.copy(default))
        if not self.codec:
            self.codec = "auto"
        legacy_preset = self.__dict__.pop("ytdl_options_preset", None)
        if "ytdl_options_presets" not in self.__dict__:
            if isinstance(legacy_preset, str) and legacy_preset.strip():
                self.ytdl_options_presets = [legacy_preset.strip()]
            elif isinstance(legacy_preset, list):
                self.ytdl_options_presets = [str(x).strip() for x in legacy_preset if str(x).strip()]
            else:
                self.ytdl_options_presets = []


# "video_password" is deliberately excluded: it's a secret and must never be
# written to disk in plaintext. It only ever lives in memory for the lifetime
# of the process, so a pending download that survives a restart needs the
# password re-supplied by re-adding it.
_PERSISTED_DOWNLOAD_FIELDS = (
    "id",
    "title",
    "url",
    "quality",
    "download_type",
    "codec",
    "format",
    "folder",
    "custom_name_prefix",
    "playlist_item_limit",
    "split_by_chapters",
    "sponsorblock",
    "audio_tags",
    "chapter_template",
    "subtitle_language",
    "subtitle_mode",
    "ytdl_options_presets",
    "ytdl_options_overrides",
    "clip_start",
    "clip_end",
    "live_status",
    "live_release_timestamp",
    "status",
    "timestamp",
    "error",
    "msg",
    "filename",
    "size",
    "duration",
    "chapter_files",
)


# What a stored record must carry to be loaded: the fields nothing can give a
# default (see _DOWNLOAD_INFO_DEFAULTS) and that the queue reads from every
# record, whatever its state.
_REQUIRED_STORED_FIELDS = ("url", "title", "timestamp")


def _short_title_for_failed_url(url: str) -> str:
    """A concise display title for a URL that failed before yt-dlp could extract a
    real title (unsupported URL, SSRF-rejected, extraction error). The full URL
    remains available in DownloadInfo.url and the error-detail panel."""
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        hostname = None
    return hostname or url


_COMPACT_ENTRY_EXTRA_KEYS = frozenset(("n_entries", "__last_playlist_index", "track_number"))


def _compact_persisted_entry(entry: Any) -> Optional[dict[str, Any]]:
    if not isinstance(entry, dict):
        return None
    compact = {
        key: value
        for key, value in entry.items()
        if key.startswith("playlist") or key.startswith("channel") or key in _COMPACT_ENTRY_EXTRA_KEYS
    }
    return compact or None


def _download_info_to_record(
    info: DownloadInfo,
    *,
    include_entry: bool,
) -> dict[str, Any]:
    record: dict[str, Any] = {}
    for key in _PERSISTED_DOWNLOAD_FIELDS:
        if hasattr(info, key):
            value = getattr(info, key)
            if value is not None:
                record[key] = to_json_compatible(value)
    if include_entry:
        compact_entry = _compact_persisted_entry(getattr(info, "entry", None))
        if compact_entry is not None:
            record["entry"] = to_json_compatible(compact_entry)
    return record


def _download_info_from_record(record: dict[str, Any]) -> DownloadInfo:
    info = DownloadInfo.__new__(DownloadInfo)
    info.__setstate__({key: from_json_compatible(value) for key, value in record.items()})
    return info

class Download:
    manager = None

    @classmethod
    def shutdown_manager(cls):
        if cls.manager is not None:
            cls.manager.shutdown()
            cls.manager = None

    def __init__(self, download_dir, temp_dir, output_template, output_template_chapter, quality, format, ytdl_opts, info, allow_private=False, state_dir=None):
        self._init_state(info)
        self.download_dir = download_dir
        self.temp_dir = temp_dir
        self.state_dir = state_dir
        self.output_template = output_template
        self.output_template_chapter = output_template_chapter
        self.allow_private = allow_private
        self.format = get_format(
            getattr(info, 'download_type', 'video'),
            getattr(info, 'codec', 'auto'),
            format,
            quality,
        )
        self.ytdl_opts = get_opts(
            getattr(info, 'download_type', 'video'),
            getattr(info, 'codec', 'auto'),
            format,
            quality,
            ytdl_opts,
            subtitle_language=getattr(info, 'subtitle_language', 'en'),
            subtitle_mode=getattr(info, 'subtitle_mode', 'prefer_manual'),
            audio_tags=getattr(info, 'audio_tags', 'with_cover'),
        )
        if "impersonate" in self.ytdl_opts:
            self.ytdl_opts["impersonate"] = yt_dlp.networking.impersonate.ImpersonateTarget.from_str(self.ytdl_opts["impersonate"])

    def _init_state(self, info):
        self.info = info
        self.download_dir = self.temp_dir = None
        self.output_template = self.output_template_chapter = None
        self.allow_private = False
        self.format = None
        self.ytdl_opts = {}
        self.canceled = False
        self.tmpfilename = None
        self.status_queue = None
        self.proc = None
        self.loop = None
        self.notifier = None
        self._executor = None

    @classmethod
    def record(cls, info):
        """A download that is not going to run: a completed or failed row.

        Skips the yt-dlp format mapping, which only a run needs. Building it
        for every completed record at startup meant a single record whose
        format the catalog no longer offers raised there and took the whole
        server down. A retry goes back through add(), which validates afresh.
        """
        download = cls.__new__(cls)
        download._init_state(info)
        return download

    # Minimum interval between forwarded 'downloading' progress ticks. yt-dlp
    # emits these many times per second; without throttling, each active
    # download broadcasts hundreds of socket.io events/sec to every client.
    _PROGRESS_THROTTLE_SECONDS = 0.5

    def _make_progress_hook(self):
        last_forward = 0.0

        def put_status(st):
            nonlocal last_forward
            if st.get('status') == 'downloading':
                now = time.monotonic()
                if now - last_forward < self._PROGRESS_THROTTLE_SECONDS:
                    return
                last_forward = now
            self.status_queue.put({k: v for k, v in st.items() if k in (
                'tmpfilename',
                'filename',
                'status',
                'msg',
                'total_bytes',
                'total_bytes_estimate',
                'downloaded_bytes',
                'speed',
                'eta',
            )})

        return put_status

    def _make_postprocessor_hook(self):
        # yt-dlp reports the download 'finished' as soon as the media bytes
        # have landed, but the ffmpeg work that follows -- merging,
        # re-encoding, chapter splitting, sponsor removal -- routinely takes
        # longer than the download itself and said nothing until now, leaving
        # the row on a full, frozen progress bar for minutes. Report the phase
        # so the UI can run its indeterminate bar instead.
        #
        # Latched off once MoveFiles reports finished: that branch emits the
        # terminal 'finished', and _post_download_cleanup turns any other
        # final status into an error, so nothing may overwrite it. yt-dlp does
        # run an 'after_move' stage after MoveFiles, but every postprocessor
        # MeTube configures is 'after_filter' or 'post_process', both of which
        # precede it. Each postprocessor emits exactly one started/finished
        # pair, so this needs no throttling.
        postprocessing_done = False

        def put_status_postprocessor(d):
            nonlocal postprocessing_done
            if d['postprocessor'] == 'MoveFiles' and d['status'] == 'finished':
                postprocessing_done = True
                filepath = d['info_dict']['filepath']
                if '__finaldir' in d['info_dict']:
                    finaldir = d['info_dict']['__finaldir']
                    filename = os.path.join(finaldir, os.path.basename(filepath))
                else:
                    filename = filepath
                finished = {'status': 'finished', 'filename': filename}
                if d['info_dict'].get('duration') is not None:
                    finished['duration'] = d['info_dict']['duration']
                self.status_queue.put(finished)
                # For captions-only downloads, yt-dlp may still report a media-like
                # filepath in MoveFiles. Capture subtitle outputs explicitly so the
                # UI can link to real caption files.
                if getattr(self.info, 'download_type', '') == 'captions':
                    requested_subtitles = d.get('info_dict', {}).get('requested_subtitles', {}) or {}
                    for subtitle in requested_subtitles.values():
                        if isinstance(subtitle, dict) and subtitle.get('filepath'):
                            # filepath is where yt-dlp wrote the file, in the
                            # temp location; MoveFiles has just moved it into
                            # __finaldir under the same name, as for the media.
                            subtitle_path = subtitle['filepath']
                            if '__finaldir' in d['info_dict']:
                                subtitle_path = os.path.join(
                                    d['info_dict']['__finaldir'], os.path.basename(subtitle_path))
                            self.status_queue.put({'subtitle_file': subtitle_path})

            # Capture all chapter files when SplitChapters finishes
            elif d.get('postprocessor') == 'SplitChapters' and d.get('status') == 'finished':
                chapters = d.get('info_dict', {}).get('chapters', [])
                if chapters:
                    for chapter in chapters:
                        if isinstance(chapter, dict) and 'filepath' in chapter:
                            log.info(f"Captured chapter file: {chapter['filepath']}")
                            self.status_queue.put({'chapter_file': chapter['filepath']})
                else:
                    log.warning("SplitChapters finished but no chapter files found in info_dict")

            elif d.get('status') == 'started' and not postprocessing_done:
                self.status_queue.put({'status': 'postprocessing'})

        return put_status_postprocessor

    def _make_youtube_dl(self, params):
        ydl = _ConfinedYoutubeDL(
            params=params,
            allowed_roots=(self.download_dir, self.temp_dir),
            state_dir=self.state_dir,
        )
        if getattr(self.info, 'download_type', '') == 'audio':
            ydl.add_post_processor(_AlbumArtistPostProcessor(ydl), when='pre_process')
            ydl.add_post_processor(
                MusicMetadataPreProcessor(
                    ydl,
                    source_entry=getattr(self.info, 'entry', None),
                ),
                when='pre_process',
            )
        return ydl

    def _download(self):
        # Run in our own process group so cancel() can SIGKILL the whole
        # group (yt-dlp + any ffmpeg children it spawned for merge/postproc),
        # instead of orphaning ffmpeg when only the yt-dlp process is killed.
        if hasattr(os, 'setpgrp'):
            try:
                os.setpgrp()
            except OSError:
                pass
        # A forked child inherits the parent's signal handlers, and the aiohttp
        # event loop has replaced SIGINT's with asyncio's no-op (plus a wakeup
        # fd pointing at the parent's loop). Left in place, the SIGINT cancel()
        # sends is swallowed and every cancel waits out the grace period for
        # SIGKILL. Restore the default so yt-dlp gets its KeyboardInterrupt.
        try:
            signal.set_wakeup_fd(-1)
            signal.signal(signal.SIGINT, signal.default_int_handler)
        except ValueError:
            pass  # not the main thread; nothing was inherited to undo
        # Re-validate every outbound connection at fetch time. validate_url only
        # saw the submitted URL string; this catches redirects, DNS rebinding and
        # attacker-controlled media URLs pulled from a remote manifest, none of
        # which it can see. The configured proxy and the PO token provider are
        # passed so that each stays reachable at its own host:port without opening
        # up anything else. Skipped when ALLOW_PRIVATE_ADDRESSES trusts the
        # environment.
        install_socket_guard(
            self.allow_private,
            proxy_urls=(self.ytdl_opts.get('proxy'),),
            service_urls=_pot_provider_urls(self.ytdl_opts),
        )
        log.info(f"Starting download for: {self.info.title} ({self.info.url})")
        # Bound outside the try so the except branch can read what was captured
        # before the error was raised.
        ytdl_logger = _DownloadYtdlLogger()
        try:
            debug_logging = logging.getLogger().isEnabledFor(logging.DEBUG)
            put_status = self._make_progress_hook()
            put_status_postprocessor = self._make_postprocessor_hook()

            ytdl_params = {
                'quiet': not debug_logging,
                'verbose': debug_logging,
                'no_color': True,
                'format': self.format,
                'socket_timeout': 30,
                'ignore_no_formats_error': True,
                # Before **self.ytdl_opts, so user values replace these.
                'retries': _DOWNLOAD_RETRIES,
                'fragment_retries': _DOWNLOAD_RETRIES,
                'retry_sleep_functions': {'http': _retry_sleep},
                **self.ytdl_opts,
                # paths and outtmpl are dicts of independent keys. A user value
                # (YTDL_OPTIONS, a preset, an override) is merged into MeTube's
                # rather than replacing it, so {"outtmpl": {"thumbnail": ...}}
                # changes the thumbnail name without also throwing away
                # OUTPUT_TEMPLATE, the chapter template and the download folder.
                'paths': _merge_option_dict(
                    {"home": self.download_dir, "temp": self.temp_dir}, self.ytdl_opts.get('paths')),
                'outtmpl': _merge_option_dict(
                    {"default": self.output_template, "chapter": self.output_template_chapter},
                    self.ytdl_opts.get('outtmpl'), str_key='default'),
            }
            # Set after the ytdl_opts merge: the status reporting and failure
            # messages depend on these, so user options must not replace them.
            ytdl_params['progress_hooks'] = [put_status]
            ytdl_params['postprocessor_hooks'] = [put_status_postprocessor]
            ytdl_params['logger'] = ytdl_logger

            # SponsorBlock: mark sponsor segments and cut them out, the same
            # postprocessor pair the CLI's --sponsorblock-remove sponsor builds.
            # This has to stay above the chapter-splitting block, which appends
            # FFmpegSplitChapters: ModifyChapters must have rewritten the
            # chapter list before the file is cut up.
            if getattr(self.info, 'sponsorblock', False):
                if 'postprocessors' not in ytdl_params:
                    ytdl_params['postprocessors'] = []
                # Runs in its own stage, so its place in the list is free.
                ytdl_params['postprocessors'].append({
                    'key': 'SponsorBlock',
                    'categories': ['sponsor'],
                    'when': 'after_filter',
                })
                _insert_modify_chapters(ytdl_params['postprocessors'], {
                    'key': 'ModifyChapters',
                    'remove_sponsor_segments': ['sponsor'],
                    'force_keyframes': False,
                })

            # Add chapter splitting options if enabled
            if self.info.split_by_chapters:
                chapter_template = self.info.chapter_template
                if chapter_template and len(self.info.custom_name_prefix):
                    chapter_template = _prefix_outtmpl_basename(
                        chapter_template, self.info.custom_name_prefix)
                ytdl_params['outtmpl']['chapter'] = chapter_template
                if 'postprocessors' not in ytdl_params:
                    ytdl_params['postprocessors'] = []
                ytdl_params['postprocessors'].append({
                    'key': 'FFmpegSplitChapters',
                    'force_keyframes': False
                })

            clip_start = getattr(self.info, 'clip_start', None)
            clip_end = getattr(self.info, 'clip_end', None)
            if clip_start is not None or clip_end is not None:
                start = float(clip_start) if clip_start is not None else 0.0
                end = float(clip_end) if clip_end is not None else float('inf')
                ytdl_params['download_ranges'] = yt_dlp.utils.download_range_func(
                    None,
                    [(start, end)],
                )

            ret = self._make_youtube_dl(ytdl_params).download([split_item_url(self.info.url)[0]])
            if ret == 0:
                self.status_queue.put({'status': 'finished'})
            else:
                msg = '\n'.join(ytdl_logger.warnings) or f'yt-dlp failed with exit code {ret}'
                self.status_queue.put({'status': 'error', 'msg': msg})
            log.info(f"Finished download for: {self.info.title}")
        except yt_dlp.utils.YoutubeDLError as exc:
            log.error(f"Download error for {self.info.title}: {str(exc)}")
            self.status_queue.put({'status': 'error', 'msg': ytdl_logger.failure_message(str(exc))})
        except Exception as exc:
            log.exception(f"yt-dlp crashed downloading {self.info.title}")
            self.status_queue.put({'status': 'error', 'msg': unexpected_ytdl_error(exc)})
        except KeyboardInterrupt:
            # cancel()'s SIGINT: the download is being removed, so there is no
            # status to report; just exit without a traceback.
            log.info(f"Download interrupted: {self.info.title}")

    async def start(self, notifier, executor=None):
        log.info(f"Preparing download for: {self.info.title}")
        if Download.manager is None:
            Download.manager = _MP_CTX.Manager()
        self.status_queue = Download.manager.Queue()
        self.proc = _MP_CTX.Process(target=self._download)
        self.proc.start()
        self.loop = asyncio.get_running_loop()
        self.notifier = notifier
        self._executor = executor
        self.info.status = 'preparing'
        await self.notifier.updated(self.info)
        self.status_task = asyncio.create_task(self.update_status())
        await self.loop.run_in_executor(self._executor, self.proc.join)
        # Signal update_status to stop and wait for it to finish
        # so that all status updates (including MoveFiles with correct
        # file size) are processed before _post_download_cleanup runs.
        if self.status_queue is not None:
            self.status_queue.put(None)
        await self.status_task

    def _signal_group(self, sig):
        """Send *sig* to the download's process group, falling back to the
        process itself. Returns True if a signal was delivered.

        Only signal the whole group when the child actually became its own
        group leader via os.setpgrp() in _download() — that sets its pgid
        equal to its own pid. If it hasn't run setpgrp() yet, or setpgrp()
        failed, its pgid is still the SERVER's group and killpg would signal
        the entire MeTube process (PID 1 in Docker). Fall back to signalling
        just the child process by pid in that case.
        """
        try:
            pgid = os.getpgid(self.proc.pid)
            if pgid == self.proc.pid:
                os.killpg(pgid, sig)
                return True
        except (OSError, AttributeError):
            pass
        try:
            if sig == signal.SIGINT:
                os.kill(self.proc.pid, sig)
            else:
                self.proc.kill()
            return True
        except Exception as e:
            log.error(f"Error signalling process for {self.info.title}: {e}")
            return False

    def _kill_if_alive(self):
        if self.running():
            log.info(f"Escalating cancel to SIGKILL for: {self.info.title}")
            self._signal_group(signal.SIGKILL)

    def cancel(self):
        log.info(f"Cancelling download: {self.info.title}")
        if self.running():
            # SIGINT first so yt-dlp/ffmpeg can finalize the partial file
            # (livestream recordings stay playable); SIGKILL after a grace
            # period if the process ignores it.
            interrupted = self._signal_group(signal.SIGINT)
            if interrupted and self.loop is not None:
                self.loop.call_later(_CANCEL_GRACE_SECONDS, self._kill_if_alive)
            else:
                self._kill_if_alive()
        self.canceled = True
        if self.status_queue is not None:
            self.status_queue.put(None)

    def close(self):
        log.info(f"Closing download process for: {self.info.title}")
        try:
            if self.started():
                self.proc.close()
        except ValueError:
            # Process.close() refuses a process that is still running, which
            # only happens when start() failed part-way through. Leave it to
            # be reaped rather than abort the cleanup that records the error.
            log.warning(f"Download process for {self.info.title} was still running at close")
        finally:
            self.status_queue = None

    def running(self):
        try:
            return self.proc is not None and self.proc.is_alive()
        except ValueError:
            return False

    def started(self):
        return self.proc is not None

    async def update_status(self):
        while True:
            try:
                status = await self.loop.run_in_executor(self._executor, self.status_queue.get)
            except RuntimeError:
                # The download executor was shut down (server shutting down);
                # stop polling instead of raising a noisy background-task error.
                log.info(f"Status polling stopped (executor shut down) for: {self.info.title}")
                return
            if status is None:
                log.info(f"Status update finished for: {self.info.title}")
                return
            if self.canceled:
                log.info(f"Download {self.info.title} is canceled; stopping status updates.")
                return
            self.tmpfilename = status.get('tmpfilename')
            if 'duration' in status:
                # Entries from a flat playlist or channel extraction often carry
                # no duration; the full info_dict yt-dlp downloaded from does.
                self.info.set_duration(status['duration'])
            if 'filename' in status:
                fileName = status.get('filename')
                rel_name = os.path.relpath(fileName, self.download_dir)
                # For captions mode, ignore media-like placeholders and let subtitle_file
                # statuses define the final file shown in the UI.
                if getattr(self.info, 'download_type', '') == 'captions':
                    requested_subtitle_format = str(getattr(self.info, 'format', '')).lower()
                    allowed_caption_exts = ('.txt',) if requested_subtitle_format == 'txt' else ('.vtt', '.srt', '.sbv', '.scc', '.ttml', '.dfxp')
                    if not rel_name.lower().endswith(allowed_caption_exts):
                        continue
                self.info.filename = rel_name
                # Stat only on a terminal status. yt-dlp documents 'filename' as
                # always present in a progress hook, but until the download
                # finishes the bytes are in tmpfilename and 'filename' is a
                # destination that does not exist yet -- so this was two
                # blocking syscalls on the event loop, twice a second per
                # active download, to arrive at None. A stat that takes seconds
                # on a contended filesystem stalls every other request the
                # server is serving. Nothing displays the size before
                # completion: the Downloading table has no size column.
                if status.get('status') == 'finished':
                    self.info.size = os.path.getsize(fileName) if os.path.exists(fileName) else None
                if getattr(self.info, 'download_type', '') == 'thumbnail':
                    # The thumbnail convertor always emits a .jpg, but yt-dlp may
                    # report the pre-conversion media/thumbnail extension
                    # (.webm/.mp4/.png/.webp/...). Normalise to .jpg regardless.
                    self.info.filename = os.path.splitext(self.info.filename)[0] + '.jpg'

            # Handle chapter files
            log.debug(f"Update status for {self.info.title}: {status}")
            if 'chapter_file' in status:
                chapter_file = status.get('chapter_file')
                if not hasattr(self.info, 'chapter_files'):
                    self.info.chapter_files = []
                rel_path = os.path.relpath(chapter_file, self.download_dir)
                file_size = os.path.getsize(chapter_file) if os.path.exists(chapter_file) else None
                #Postprocessor hook called multiple times with chapters. Only insert if not already present.
                existing = next((cf for cf in self.info.chapter_files if cf['filename'] == rel_path), None)
                if not existing:
                    self.info.chapter_files.append({'filename': rel_path, 'size': file_size})
                # Skip the rest of status processing for chapter files
                continue

            if 'subtitle_file' in status:
                subtitle_file = status.get('subtitle_file')
                if not subtitle_file:
                    continue
                subtitle_output_file = subtitle_file

                # txt mode is derived from SRT by stripping cue metadata.
                if getattr(self.info, 'download_type', '') == 'captions' and str(getattr(self.info, 'format', '')).lower() == 'txt':
                    converted_txt = _convert_srt_to_txt_file(subtitle_file)
                    if converted_txt:
                        subtitle_output_file = converted_txt
                        if converted_txt != subtitle_file:
                            try:
                                os.remove(subtitle_file)
                            except OSError as exc:
                                log.debug(f"Could not remove temporary SRT file {subtitle_file}: {exc}")

                rel_path = os.path.relpath(subtitle_output_file, self.download_dir)
                file_size = os.path.getsize(subtitle_output_file) if os.path.exists(subtitle_output_file) else None
                existing = next((sf for sf in self.info.subtitle_files if sf['filename'] == rel_path), None)
                if not existing:
                    self.info.subtitle_files.append({'filename': rel_path, 'size': file_size})
                # Prefer first subtitle file as the primary result link in captions mode.
                # It replaces any filename the progress hook set: that one is the
                # path before MoveFiles, in the temp location when that differs.
                if getattr(self.info, 'download_type', '') == 'captions' and (
                    self.info.subtitle_files[0]['filename'] == rel_path or
                    str(getattr(self.info, 'format', '')).lower() == 'txt'
                ):
                    self.info.filename = rel_path
                    self.info.size = file_size
                continue

            # yt-dlp's postprocessor metaclass wraps run() once per class in the
            # MRO, so a postprocessor whose subclass overrides run reports
            # started twice (FFmpegCopyStream, among others). Nothing has changed
            # between the two, so drop the repeat rather than re-encode and
            # rebroadcast the same state to every connected client. Compared
            # against the live status, not a flag in the hook, so the phase is
            # still announced when a pre_process postprocessor ran before the
            # download and 'downloading' came in between.
            if status['status'] == 'postprocessing' and self.info.status == 'postprocessing':
                continue

            self.info.status = status['status']
            self.info.msg = status.get('msg')
            if 'downloaded_bytes' in status:
                total = status.get('total_bytes') or status.get('total_bytes_estimate')
                if total:
                    self.info.percent = status['downloaded_bytes'] / total * 100
            self.info.speed = status.get('speed')
            self.info.eta = status.get('eta')
            log.debug(f"Updating status for {self.info.title}: {status}")
            await self.notifier.updated(self.info)

class PersistentQueue:
    def __init__(self, name, path):
        self.identifier = name
        pdir = os.path.dirname(path)
        if pdir and not os.path.isdir(pdir):
            os.makedirs(pdir, exist_ok=True)
        self.legacy_path = path
        self.path = f"{path}.json"
        self.store = AtomicJsonStore(self.path, kind=f"persistent_queue:{name}")
        self.dict = OrderedDict()
        # A state write fsyncs twice (the file and its directory). On a slow or
        # contended filesystem that is seconds, and running it inline in an
        # async caller blocked the event loop -- every other request stalled
        # behind a single queue mutation. One dedicated thread keeps the writes
        # off the loop and, being single, keeps them ordered. The default
        # executor is not usable for this: extract_info shares it and can hold
        # its threads for minutes, which is exactly when state writes happen.
        self._store_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"state-{name}")
        # Guards the mutate-write-rollback section. The write is awaited now, so
        # without this two callers could interleave between changing self.dict
        # and persisting it, and a rollback could revert the wrong entry.
        self._lock = asyncio.Lock()
        # For deferred_saves(): how many of its blocks are open, whether a
        # change made inside one has yet to be written, and whether the saved
        # downloads are still being restored, so that memory holds fewer than
        # the file does and must not be written over it.
        self._deferring = 0
        self._unsaved = False
        self._restoring = False

    def load(self):
        for k, v in self.saved_items():
            self.dict[k] = Download.record(v)

    def exists(self, key):
        return key in self.dict

    def get(self, key):
        return self.dict[key]

    def items(self):
        return self.dict.items()

    def saved_items(self):
        items = [
            (item["key"], _download_info_from_record(item["info"]))
            for item in self._load_state_items()
        ]
        return sorted(items, key=lambda item: item[1].timestamp)

    def _should_persist_entry(self, info: DownloadInfo | dict[str, Any]) -> bool:
        # Failed downloads need their compact playlist/channel context so a
        # retry after a server restart still resolves the original outtmpl.
        # Successful completed entries continue to omit extractor metadata.
        status = info.get("status") if isinstance(info, dict) else info.status
        return self.identifier != "completed" or status == "error"

    def _serialize_items(self):
        return [
            {
                "key": key,
                "info": _download_info_to_record(
                    download.info,
                    include_entry=self._should_persist_entry(download.info),
                ),
            }
            for key, download in self.dict.items()
        ]

    async def _save_dict_async(self):
        # Serialize on the event loop -- it is pure CPU, about 5 ms for a
        # thousand downloads -- and hand the finished payload to the writer
        # thread. Serializing in the thread instead would have it walk live
        # DownloadInfo objects while the loop mutates them.
        payload = {"items": self._serialize_items()}
        await asyncio.get_running_loop().run_in_executor(
            self._store_executor, self.store.save, payload)
        self._unsaved = False

    async def _save_change(self):
        """Write the change just made to self.dict, unless it is to wait.

        Called with the lock held.
        """
        if self._deferring or self._restoring:
            self._unsaved = True
            # The write is where a change lets other tasks run. Keep that: a
            # long run of changes would otherwise hold up the whole server,
            # the request to cancel a playlist add included.
            await asyncio.sleep(0)
            return
        await self._save_dict_async()

    async def _save_unsaved(self):
        async with self._lock:
            if self._unsaved and not self._restoring:
                await self._save_dict_async()

    @contextlib.asynccontextmanager
    async def deferred_saves(self, *, restoring=False):
        """Write the changes made inside the block once, when it ends.

        Each write is of the whole queue, so an operation on many downloads
        that saved after each one wrote the file once per download: a
        1,000-video playlist was a thousand rewrites of up to a thousand
        records. Inside the block a change is in memory at once and on disk
        when the block ends. Blocks nest, and each saves as it ends.

        Every change to this queue made while a block is open waits with the
        block's own, so keep slow work out of one. In return, blocks on two
        queues write in a known order: the one entered last is written first.

        A change that waited is not taken back if its write fails, unlike one
        made outside a block: by then its download may be running. The
        failure is raised from the block, and the next write retries.

        A block that is canceled does not write as it ends: that is most
        likely the server stopping, when a write started from a canceled
        task may not be let finish. Its changes are written by close(), or
        by the next change if the server runs on.

        ``restoring`` is for the block that puts the saved downloads back at
        start. Until it ends memory holds fewer downloads than the file, so
        nothing writes the file meanwhile, another block ending included. If
        it is canceled the server is stopping partway through, and the file
        is left as it is for the next start: close() does not write it.
        """
        self._deferring += 1
        if restoring:
            self._restoring = True
        try:
            yield
        except asyncio.CancelledError:
            self._deferring -= 1
            raise
        except BaseException:
            self._deferring -= 1
            if restoring:
                self._restoring = False
            try:
                await self._save_unsaved()
            except Exception:
                log.exception("PersistentQueue:%s could not save its state", self.identifier)
            raise
        else:
            self._deferring -= 1
            if restoring:
                self._restoring = False
            await self._save_unsaved()

    def _compact_stored_item(self, item):
        """A stored item in the current compact form, or None if it cannot be used.

        A record that does not decode, or lacks what every later step reads
        from it, is dropped with a warning. Raised instead, it stopped the
        whole queue from loading -- and the completed queue loads as the
        server starts, so one bad record failed every start until the state
        file was edited by hand.
        """
        key = item.get("key") if isinstance(item, dict) else None
        try:
            if not isinstance(key, str):
                raise ValueError("it has no key")
            info = _download_info_from_record(item["info"])
            missing = [name for name in _REQUIRED_STORED_FIELDS if not hasattr(info, name)]
            if missing:
                raise ValueError(f"it has no {', '.join(missing)}")
            # saved_items() sorts on it.
            if isinstance(info.timestamp, bool) or not isinstance(info.timestamp, (int, float)):
                raise ValueError("its timestamp is not a number")
            return {
                "key": key,
                "info": _download_info_to_record(
                    info, include_entry=self._should_persist_entry(item["info"])),
            }
        except Exception as exc:
            log.warning(
                "PersistentQueue:%s dropped a stored record it could not read (%r): %s",
                self.identifier, key, exc)
            return None

    def _load_state_items(self):
        payload = self.store.load()
        if payload is not None:
            items = payload.get("items")
            if isinstance(items, list):
                compact_items = [
                    compact for compact in map(self._compact_stored_item, items)
                    if compact is not None
                ]
                if payload.get("schema_version") != self.store.schema_version or compact_items != items:
                    self.store.save({"items": compact_items})
                return compact_items
            log.warning("PersistentQueue:%s state file did not contain an items list", self.identifier)
            return []

        legacy_items = read_legacy_shelf(self.legacy_path)
        if legacy_items is None:
            return []

        items = [
            {
                "key": key,
                "info": _download_info_to_record(
                    value,
                    include_entry=self._should_persist_entry(value),
                ),
            }
            for key, value in sorted(legacy_items, key=lambda item: item[1].timestamp)
        ]
        self.store.save({"items": items})
        return items

    async def put(self, value):
        key = value.info.url
        async with self._lock:
            old = self.dict.get(key)
            self.dict[key] = value
            try:
                await self._save_change()
            except Exception:
                if old is None:
                    del self.dict[key]
                else:
                    self.dict[key] = old
                raise

    async def delete(self, key):
        async with self._lock:
            if key in self.dict:
                old = self.dict[key]
                del self.dict[key]
                try:
                    await self._save_change()
                except Exception:
                    self.dict[key] = old
                    raise

    def close(self):
        # wait=True so a write already in flight reaches disk before the
        # process exits; there is at most one, and it is the newest state.
        self._store_executor.shutdown(wait=True)
        # Unless changes are still waiting in a deferred_saves() block that
        # the stop cut short, or has yet to cancel: a playlist being added,
        # and whatever else changed in this queue meanwhile. Nothing would
        # write them later.
        if self._unsaved and not self._restoring:
            try:
                self.store.save({"items": self._serialize_items()})
                self._unsaved = False
            except Exception:
                log.exception("PersistentQueue:%s could not save its state", self.identifier)

class DownloadQueue:
    def __init__(self, config, notifier):
        self.config = config
        self.notifier = notifier
        self.queue = PersistentQueue("queue", self.config.STATE_DIR + '/queue')
        self.done = PersistentQueue("completed", self.config.STATE_DIR + '/completed')
        self.pending = PersistentQueue("pending", self.config.STATE_DIR + '/pending')
        self.active_downloads = set()
        self.semaphore = asyncio.Semaphore(self.config.MAX_CONCURRENT_DOWNLOADS)
        # Each active download parks two threads for its whole duration
        # (proc.join + status_queue.get), so they get a pool of their own and
        # cannot hold up anything else that runs in a thread.
        self._download_executor = ThreadPoolExecutor(
            max_workers=2 * self.config.MAX_CONCURRENT_DOWNLOADS + 2,
            thread_name_prefix="dl",
        )
        self.done.load()
        self._add_generation = 0
        # URLs canceled while a top-level add was in flight, so a playlist
        # still being expanded skips them. Kept until the last in-flight add
        # finishes, not cleared when the next one starts: adds overlap (two
        # browser tabs, a batch import, a retry), and clearing it there let
        # a playlist re-queue an item the user had just canceled.
        self._canceled_urls = set()
        self._adds_in_flight = 0
        self._scheduled_probe_at: dict[str, float] = {}
        self._scheduled_probe_failures: dict[str, int] = {}
        self._live_monitor_task: Optional[asyncio.Task] = None
        self._live_monitor_wakeup = asyncio.Event()

    def cancel_add(self):
        self._add_generation += 1
        log.info('Playlist add operation canceled by user')

    async def __import_queue(self):
        # done as well: a download that can no longer be restored goes there.
        async with self.queue.deferred_saves(restoring=True), self.done.deferred_saves():
            for k, v in self.queue.saved_items():
                await self.__import_saved(v, True)

    async def __import_pending(self):
        async with self.pending.deferred_saves(restoring=True), self.done.deferred_saves():
            for k, v in self.pending.saved_items():
                await self.__import_saved(v, False)

    async def __import_saved(self, info, auto_start):
        # A saved download can stop being addable across a restart (its folder
        # was removed, or CUSTOM_DIRS was switched off). Dropping it would lose
        # it without a trace, so keep it as a failed entry the user can see
        # and retry once the folder is usable again.
        try:
            error = await self.__add_download(info, auto_start)
        except Exception as exc:
            # A format the catalog no longer offers, for one. Raised out of
            # here it ended the import, and the saved downloads after this
            # one were gone at the next state write.
            log.exception(f'could not restore download {info.url}')
            error = {'status': 'error', 'msg': f'Could not restore the download: {exc}'}
        if error is not None:
            log.warning(f'could not restore download {info.url}: {error["msg"]}')
            info.status = 'error'
            info.msg = error['msg']
            await self.done.put(Download.record(info))
            await self.notifier.completed(info)

    async def initialize(self):
        log.info("Initializing DownloadQueue")
        self._start_live_monitor()
        bg_tasks.create_task(self.__import_queue(), name="import_queue")
        bg_tasks.create_task(self.__import_pending(), name="import_pending")

    def _start_live_monitor(self) -> None:
        if self._live_monitor_task is not None and not self._live_monitor_task.done():
            return
        # bg_tasks.create_task already logs unexpected task failures with the name.
        self._live_monitor_task = bg_tasks.create_task(self._live_monitor_loop(), name="live_monitor")

    def _register_scheduled(self, download: Download) -> None:
        self._scheduled_probe_at[download.info.url] = 0
        self._scheduled_probe_failures.pop(download.info.url, None)
        self._start_live_monitor()
        self._wake_live_monitor()

    def _unregister_scheduled(self, url: str) -> None:
        self._scheduled_probe_at.pop(url, None)
        self._scheduled_probe_failures.pop(url, None)

    def _wake_live_monitor(self) -> None:
        try:
            self._live_monitor_wakeup.set()
        except RuntimeError:
            pass

    def _probe_interval_seconds(self, release_timestamp: Any) -> float:
        if release_timestamp is not None:
            try:
                diff = float(release_timestamp) - time.time()
                if diff > 0:
                    return max(_LIVE_CHECK_INTERVAL, min(diff, _LIVE_MAX_CHECK_INTERVAL))
            except (TypeError, ValueError):
                pass
        return float(_LIVE_CHECK_INTERVAL)

    def _seconds_until_next_probe(self) -> Optional[float]:
        """Time until the earliest scheduled probe, or None when nothing is scheduled."""
        if not self._scheduled_probe_at:
            return None
        return max(0.0, min(self._scheduled_probe_at.values()) - time.time())

    async def _live_monitor_loop(self) -> None:
        while True:
            timeout = self._seconds_until_next_probe()
            try:
                await asyncio.wait_for(self._live_monitor_wakeup.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self._live_monitor_wakeup.clear()
            now = time.time()
            due: list[Download] = []
            for url, probe_at in list(self._scheduled_probe_at.items()):
                if now < probe_at:
                    continue
                if not self.queue.exists(url):
                    self._unregister_scheduled(url)
                    continue
                download = self.queue.get(url)
                if download.info.status != 'scheduled' or download.canceled:
                    self._unregister_scheduled(url)
                    continue
                due.append(download)
            for download in due:
                try:
                    await self._probe_scheduled_download(download)
                except Exception as exc:
                    # Defensive: _probe_scheduled_download handles its own errors,
                    # but never let an unexpected failure leave probe_at in the past
                    # (which would spin this loop) or kill the monitor task.
                    log.exception("Scheduled live probe crashed for %s: %s", download.info.url, exc)
                    if download.info.url in self._scheduled_probe_at:
                        self._scheduled_probe_at[download.info.url] = time.time() + _LIVE_CHECK_INTERVAL

    async def _probe_scheduled_download(self, download: Download) -> None:
        url = download.info.url
        info = download.info
        if info.status != 'scheduled' or download.canceled:
            self._unregister_scheduled(url)
            return

        try:
            entry = await bg_tasks.in_thread(
                partial(
                    self.__extract_info,
                    url,
                    getattr(info, 'ytdl_options_presets', None),
                    getattr(info, 'ytdl_options_overrides', {}) or {},
                    video_password=getattr(info, 'video_password', None),
                ),
            )
            if not isinstance(entry, dict):
                # How yt-dlp reports a failed extraction when ignoreerrors is
                # set. Read as a result, it crashed below without being
                # counted, and the stream was probed every minute for good.
                raise yt_dlp.utils.YoutubeDLError('yt-dlp returned no information about the stream')
        except Exception as exc:
            # Treat all probe failures (transient network blips, rate limits,
            # extractor errors) as recoverable up to a point: retry on the next
            # interval and only give up after repeated consecutive failures so a
            # momentary glitch doesn't abandon a stream the user is waiting for.
            fails = self._scheduled_probe_failures.get(url, 0) + 1
            self._scheduled_probe_failures[url] = fails
            if fails >= _LIVE_PROBE_MAX_FAILURES:
                log.warning(
                    "Giving up on scheduled live probe for %s after %d consecutive failures: %s",
                    info.title, fails, exc,
                )
                info.status = 'error'
                info.msg = str(exc)
                if not info.error:
                    info.error = str(exc)
                self._unregister_scheduled(url)
                await self.queue.delete(url)
                await self.done.put(download)
                await self.notifier.completed(info)
            else:
                log.warning(
                    "Scheduled live probe failed for %s (attempt %d/%d), will retry: %s",
                    info.title, fails, _LIVE_PROBE_MAX_FAILURES, exc,
                )
                self._scheduled_probe_at[url] = time.time() + _LIVE_CHECK_INTERVAL
            return

        # Successful probe resets the transient-failure streak.
        self._scheduled_probe_failures.pop(url, None)

        release_ts = entry.get('release_timestamp')
        live_status = entry.get('live_status')
        if release_ts is not None:
            info.live_release_timestamp = release_ts
        if live_status is not None:
            info.live_status = live_status

        if live_status == 'is_upcoming':
            self._scheduled_probe_at[url] = time.time() + self._probe_interval_seconds(release_ts)
            await self.notifier.updated(info)
            return

        self._unregister_scheduled(url)
        info.status = 'queued'
        # Clear the "scheduled to start at ..." placeholder now that the stream
        # is live and a real download is about to begin.
        info.error = None
        info.msg = None
        await self.notifier.updated(info)
        bg_tasks.create_task(self.__start_download(download), name="start_download")

    async def _schedule_upcoming_download(self, download: Download) -> None:
        download.info.status = 'scheduled'
        await self.queue.put(download)
        self._register_scheduled(download)

    def _force_start_scheduled(self, download: Download) -> None:
        self._unregister_scheduled(download.info.url)
        download.info.status = 'queued'
        download.info.error = None
        download.info.msg = None
        bg_tasks.create_task(self.__start_download(download), name="start_download")

    async def __start_download(self, download):
        if download.canceled:
            log.info(f"Download {download.info.title} was canceled, skipping start.")
            return
        async with self.semaphore:
            if download.canceled:
                log.info(f"Download {download.info.title} was canceled, skipping start.")
                return
            try:
                await download.start(self.notifier, self._download_executor)
            except Exception as exc:
                # Starting can fail before yt-dlp runs at all: the Manager or
                # the worker process cannot be created (out of memory, a pid
                # limit), or the first notify fails. Without this the row
                # stayed at 'preparing' forever, with no way to retry it.
                log.exception(f"Could not start download {download.info.title}")
                download.info.msg = f'Could not start the download: {exc}'
                # If the worker did come up, nothing is reading its status any
                # more: stop it rather than let it download unseen.
                download._kill_if_alive()
            await self._post_download_cleanup(download)

    async def _post_download_cleanup(self, download):
        if download.info.status != 'finished':
            if download.tmpfilename and os.path.isfile(download.tmpfilename):
                try:
                    os.remove(download.tmpfilename)
                except OSError:
                    pass
            download.info.status = 'error'
            # A progress tick may have set filename to a temp-directory
            # relative path before the error occurred; clear it so the UI
            # doesn't render a broken link (or, worse, so a later trashcan
            # delete doesn't act on a path outside the download directory).
            # Captions downloads may still have captured valid subtitle
            # files even when the overall status is 'error' — keep those.
            has_captured_subtitles = bool(getattr(download.info, 'subtitle_files', None))
            if not (download.info.download_type == 'captions' and has_captured_subtitles):
                download.info.filename = None
                download.info.size = None
        download.close()
        if self.queue.exists(download.info.url):
            await self.queue.delete(download.info.url)
            if download.canceled:
                bg_tasks.create_task(self.notifier.canceled(download.info.url), name="notify_canceled")
            else:
                await self.done.put(download)
                bg_tasks.create_task(self.notifier.completed(download.info), name="notify_completed")
                clear_after = self.config.CLEAR_COMPLETED_AFTER
                if clear_after > 0:
                    # bg_tasks.create_task already logs unexpected task failures.
                    bg_tasks.create_task(
                        self.__auto_clear_after_delay(download.info.url, clear_after),
                        name="auto_clear",
                    )

    async def __auto_clear_after_delay(self, url, delay_seconds):
        await asyncio.sleep(delay_seconds)
        if self.done.exists(url):
            log.debug(f'Auto-clearing completed download: {url}')
            await self.clear([url])

    def _build_ytdl_options(self, ytdl_options_presets=None, ytdl_options_overrides=None, video_password=None):
        """Merge global options, presets (in order), and per-download overrides."""
        opts = dict(self.config.YTDL_OPTIONS)
        opts.update(merge_ytdl_option_layers(
            ytdl_options_presets, ytdl_options_overrides, self.config.YTDL_OPTIONS_PRESETS,
            allow_overrides=self.config.ALLOW_YTDL_OPTIONS_OVERRIDES,
        ))
        # A deep copy: YoutubeDL writes its own defaults into nested option
        # dicts such as outtmpl in place. Sharing them with the config let the
        # first extraction plant yt-dlp's "%(title)s [%(id)s].%(ext)s" in
        # YTDL_OPTIONS (or a preset), where it then beat OUTPUT_TEMPLATE in
        # every later download.
        opts = copy.deepcopy(opts)
        if video_password:
            # The dedicated field always wins over a "videopassword" that a
            # preset or override might also set — it's the only place this key
            # gets injected, so this is the sole point of precedence.
            opts['videopassword'] = video_password
        return opts

    def __extract_info(self, url, ytdl_options_presets=None, ytdl_options_overrides=None, logger=None, video_password=None):
        debug_logging = logging.getLogger().isEnabledFor(logging.DEBUG)
        user_opts = self._build_ytdl_options(ytdl_options_presets, ytdl_options_overrides, video_password)
        params = {
            **user_opts,
            'quiet': not debug_logging,
            'verbose': debug_logging,
            'no_color': True,
            'extract_flat': True,
            'ignore_no_formats_error': True,
            'noplaylist': True,
            'paths': {"home": self.config.DOWNLOAD_DIR, "temp": self.config.TEMP_DIR},
            # This is a classification pass, not a download. yt-dlp emits the
            # feed-level infojson/description/thumbnail from
            # __process_playlist_result without consulting `download`, so
            # without this a writeinfojson user gets stray files here — in
            # DOWNLOAD_DIR, under yt-dlp's pl_* names, even for an add that goes
            # on to fail. __write_feed_metadata writes them properly once the
            # feed is accepted. See issues #1040 and #660.
            'allow_playlist_files': False,
        }
        if logger is not None:
            params['logger'] = logger
        imp = user_opts.get('impersonate')
        if imp is not None:
            params['impersonate'] = yt_dlp.networking.impersonate.ImpersonateTarget.from_str(imp)
        # Extraction runs in the main process, outside the download subprocess's
        # socket guard, and follows redirects: guard this thread while it runs.
        with extraction_guard(self.config, user_opts), \
                closing_ydl(yt_dlp.YoutubeDL(params=params)) as ydl:
            return ydl.extract_info(url, download=False)

    def __temp_dir_for(self, dldirectory):
        """The temp directory for a download going to *dldirectory*.

        yt-dlp takes a finished file at the temp path for this run's own output:
        it skips the download and moves that file to the target. TEMP_DIR
        defaults to the download directory, so a download into a subfolder
        would claim a same-named file already finished in the root, report it
        as done with the options it asked for, and move it out of the root
        (#1140). When TEMP_DIR is a download root, a download keeps its temp
        files in its own folder, as the yt-dlp CLI does without a temp path.
        """
        temp_dir = os.path.realpath(self.config.TEMP_DIR)
        roots = {os.path.realpath(self.config.DOWNLOAD_DIR), os.path.realpath(self.config.AUDIO_DOWNLOAD_DIR)}
        return dldirectory if temp_dir in roots else self.config.TEMP_DIR

    def __calc_download_path(self, download_type, folder):
        base_directory = self.config.AUDIO_DOWNLOAD_DIR if download_type == 'audio' else self.config.DOWNLOAD_DIR
        if folder:
            if not self.config.CUSTOM_DIRS:
                return None, {'status': 'error', 'msg': 'A folder for the download was specified but CUSTOM_DIRS is not true in the configuration.'}
            dldirectory = os.path.realpath(os.path.join(base_directory, folder))
            real_base_directory = os.path.realpath(base_directory)
            if not _is_within_directory(real_base_directory, dldirectory):
                return None, {'status': 'error', 'msg': f'Folder "{folder}" must resolve inside the base download directory "{real_base_directory}"'}
            if _is_state_path(os.path.realpath(self.config.STATE_DIR), (real_base_directory,), dldirectory):
                return None, {'status': 'error', 'msg': f'Folder "{folder}" is inside MeTube\'s state directory and cannot be used for downloads'}
            if not os.path.isdir(dldirectory):
                if not self.config.CREATE_CUSTOM_DIRS:
                    return None, {'status': 'error', 'msg': f'Folder "{folder}" for download does not exist inside base directory "{real_base_directory}", and CREATE_CUSTOM_DIRS is not true in the configuration.'}
                os.makedirs(dldirectory, exist_ok=True)
        else:
            dldirectory = base_directory
        return dldirectory, None

    async def __add_download(self, dl, auto_start):
        dldirectory, error_message = self.__calc_download_path(dl.download_type, dl.folder)
        if error_message is not None:
            return error_message
        output = self.config.OUTPUT_TEMPLATE
        output_chapter = self.config.OUTPUT_TEMPLATE_CHAPTER
        entry = getattr(dl, 'entry', None)
        feed_item = entry is not None and (
            entry.get('playlist_index') is not None or entry.get('channel_index') is not None
        )
        if entry is not None and entry.get('playlist_index') is not None:
            if len(self.config.OUTPUT_TEMPLATE_PLAYLIST):
                output = self.config.OUTPUT_TEMPLATE_PLAYLIST
            sanitized = {k: _sanitize_path_component(v) for k, v in entry.items()}
            output = _resolve_outtmpl_fields(output, sanitized, ('playlist',))
        if entry is not None and entry.get('channel_index') is not None:
            if len(self.config.OUTPUT_TEMPLATE_CHANNEL):
                output = self.config.OUTPUT_TEMPLATE_CHANNEL
            sanitized = {k: _sanitize_path_component(v) for k, v in entry.items()}
            output = _resolve_outtmpl_fields(output, sanitized, ('channel',))
        if len(dl.custom_name_prefix):
            if feed_item:
                output = _prefix_outtmpl_basename(output, dl.custom_name_prefix)
            else:
                output = _join_prefix(dl.custom_name_prefix, output)
        ytdl_options = self._build_ytdl_options(
            getattr(dl, 'ytdl_options_presets', None),
            getattr(dl, 'ytdl_options_overrides', {}) or {},
            getattr(dl, 'video_password', None),
        )
        playlist_item_limit = getattr(dl, 'playlist_item_limit', 0)
        if playlist_item_limit > 0:
            log.info(f'playlist limit is set. Processing only first {playlist_item_limit} entries')
            ytdl_options['playlistend'] = playlist_item_limit
        item = split_item_url(dl.url)[1]
        if item is not None:
            # One of several videos on the page: fetch it alone.
            ytdl_options.pop('playliststart', None)
            ytdl_options.pop('playlistend', None)
            ytdl_options['playlist_items'] = str(item)
        download = Download(dldirectory, self.__temp_dir_for(dldirectory), output, output_chapter, dl.quality, dl.format, ytdl_options, dl, allow_private=self.config.ALLOW_PRIVATE_ADDRESSES, state_dir=self.config.STATE_DIR)
        is_upcoming = (
            getattr(dl, 'live_status', None) == 'is_upcoming'
            or getattr(dl, 'status', None) == 'scheduled'
        )
        if auto_start is True:
            if is_upcoming:
                await self._schedule_upcoming_download(download)
            else:
                download.info.status = 'queued'
                await self.queue.put(download)
                bg_tasks.create_task(self.__start_download(download), name="start_download")
        else:
            await self.pending.put(download)
        await self.notifier.added(dl)

    def __write_feed_metadata_sync(self, entry, etype, download_type, folder,
                                   ytdl_options_presets, ytdl_options_overrides, video_password=None):
        """Write the feed-level .info.json/description/thumbnail for a playlist
        or channel add, using the same output template its items will use.

        yt-dlp produces these from __process_playlist_result, which ignores
        ``download`` — so they used to fall out of the classification pass with
        yt-dlp's own pl_* names, in DOWNLOAD_DIR, ignoring the download's folder
        (issue #1040) and with no way to steer them (issue #660). Doing it here
        instead means the feed type is already known, so the file lands beside
        the items rather than in a differently-named sibling directory.

        Re-runs yt-dlp on a copy of the feed with no entries: that reaches the
        playlist-file writing without re-extracting anything or touching
        yt-dlp's private write helpers.
        """
        user_opts = self._build_ytdl_options(ytdl_options_presets, ytdl_options_overrides, video_password)
        wants = ('writeinfojson', 'writedescription', 'writethumbnail', 'write_all_thumbnails')
        if not any(user_opts.get(key) for key in wants):
            return
        # An explicit allow_playlist_files=false is the user asking for exactly
        # this to not happen.
        if user_opts.get('allow_playlist_files') is False:
            return

        dldirectory, error_message = self.__calc_download_path(download_type, folder)
        if error_message is not None:
            return

        template = (
            self.config.OUTPUT_TEMPLATE_CHANNEL if etype == 'channel'
            else self.config.OUTPUT_TEMPLATE_PLAYLIST
        ) or self.config.OUTPUT_TEMPLATE

        debug_logging = logging.getLogger().isEnabledFor(logging.DEBUG)
        params = {
            **user_opts,
            'quiet': not debug_logging,
            'verbose': debug_logging,
            'no_color': True,
            'skip_download': True,
            'extract_flat': True,
            'allow_playlist_files': True,
            'paths': {"home": dldirectory, "temp": self.config.TEMP_DIR},
            # Feed-level keys only; per-item names are resolved by __add_download.
            'outtmpl': {
                'pl_infojson': template,
                'pl_thumbnail': template,
                'pl_description': template,
            },
        }
        imp = user_opts.get('impersonate')
        if imp is not None:
            params['impersonate'] = yt_dlp.networking.impersonate.ImpersonateTarget.from_str(imp)

        # A copy: process_ie_result mutates entries/requested_entries, and the
        # caller still needs the real feed dict to queue the items.
        feed = {k: v for k, v in entry.items() if k != 'entries'}
        feed['entries'] = []
        # The feed's own title/channel fill the template here unsanitised, so
        # the same containment check as the item downloads has to apply. And
        # this is the main process, outside the download subprocess's socket
        # guard, fetching a thumbnail URL the feed chose and saving the response
        # where /download serves it — so it gets that guard, for this thread.
        with extraction_guard(self.config, user_opts), closing_ydl(_ConfinedYoutubeDL(
            params=params, allowed_roots=(dldirectory, self.config.TEMP_DIR),
            state_dir=self.config.STATE_DIR,
        )) as ydl:
            ydl.process_ie_result(feed, download=False)

    async def __write_feed_metadata(self, entry, etype, options: DownloadOptions):
        try:
            await bg_tasks.in_thread(
                partial(
                    self.__write_feed_metadata_sync, entry, etype, options.download_type, options.folder,
                    options.ytdl_options_presets, options.ytdl_options_overrides, options.video_password,
                ),
            )
        except Exception as exc:
            # Supplemental output must never fail the add.
            log.warning(f'Could not write {etype} metadata files: {exc}')

    async def __add_entry(self, entry, options: DownloadOptions, already, _add_gen=None, retry_entry=None, only_item=None):
        if not entry:
            return {'status': 'error', 'msg': "Invalid/empty data was given."}

        error = None
        # The start time isn't always known: yt-dlp then reports it as None.
        if entry.get("live_status") == "is_upcoming" and entry.get("release_timestamp") is not None:
            # astimezone() makes this an aware datetime in the server's local
            # zone; a naive datetime's %z renders as an empty string.
            dt_ts = datetime.fromtimestamp(entry.get("release_timestamp")).astimezone().strftime('%Y-%m-%d %H:%M:%S %z')
            error = f"Live stream is scheduled to start at {dt_ts}"
        else:
            if "msg" in entry:
                error = entry["msg"]

        etype = entry.get('_type') or 'video'

        if etype.startswith('url'):
            log.debug('Processing as a url')
            # retry_entry must ride along: extraction can hand back an
            # unprocessed url/url_transparent result, and dropping the retry
            # context here would send the retried item back to the root
            # directory instead of its original playlist folder.
            return await self.add(entry['url'], options, already=already, _add_gen=_add_gen,
                                  retry_entry=retry_entry)
        elif etype == 'playlist' or etype == 'channel':
            if etype == 'playlist' and is_channel_extraction(entry):
                etype = 'channel'
            log.debug(f'Processing as a {etype}')
            entries = entry['entries']
            # Convert generator to list if needed (for len() and slicing operations)
            if isinstance(entries, types.GeneratorType):
                entries = list(entries)
            all_entries = entries
            total_entries = len(entries)
            log.info(f'{etype} detected with {total_entries} entries')
            await self.__write_feed_metadata(entry, etype, options)
            results = []
            playlist_item_limit = options.playlist_item_limit
            if playlist_item_limit > 0 and only_item is None:
                log.info(f'Item limit is set. Processing only first {playlist_item_limit} entries')
                entries = entries[:playlist_item_limit]
            mark_shared_url_entries(entry, all_entries)
            # One state write for the items, not one each (see deferred_saves).
            # Not around a playlist of playlists, though: each of those writes
            # its own feed files and saves its own items, and a block around
            # them all would hold back every change to the queue while it does.
            target = self.queue if options.auto_start is True else self.pending
            nested = any(etr.get('_type') == 'playlist' and etr.get('entries') is not None for etr in entries)
            async with contextlib.nullcontext() if nested else target.deferred_saves():
                for index, etr in enumerate(entries, start=1):
                    if only_item is not None and entry_position(etr, index) != only_item:
                        continue
                    if _add_gen is not None and self._add_generation != _add_gen:
                        log.info(f'Playlist add canceled after processing {len(already)} entries')
                        return {'status': 'ok', 'msg': f'Canceled - added {len(already)} items before cancel'}
                    if etr.get('_type') == 'playlist' and etr.get('entries') is not None:
                        # A playlist of playlists: a channel URL without a tab comes
                        # back as one per tab (Videos, Live, Shorts). Queued as a
                        # video, each tab became a single row that downloaded the
                        # whole tab, and a retry of it named the folder differently
                        # (#1111). Add its videos exactly as the tab's own URL would.
                        results.append(await self.__add_entry(etr, options, already, _add_gen))
                        continue
                    if "id" not in etr:
                        etr["id"] = _entry_id(etr)
                    etr["_type"] = "video"
                    annotate_feed_entry(etr, entry, etype, index, total_entries)
                    results.append(await self.__add_entry(etr, options, already, _add_gen))
            if any(res['status'] == 'error' for res in results):
                # Deduplicated: a folder error repeats identically for every item.
                msgs = dict.fromkeys(res['msg'] for res in results if res['status'] == 'error' and 'msg' in res)
                return {'status': 'error', 'msg': ', '.join(msgs)}
            return {'status': 'ok'}
        elif etype == 'video':
            log.debug('Processing as a video')
            key = entry.get('webpage_url') or entry['url']
            if key in self._canceled_urls:
                log.info(f'Skipping canceled URL: {entry.get("title") or key}')
                return {'status': 'ok'}
            if self.queue.exists(key) or self.pending.exists(key):
                # Surface the skip instead of silently no-op'ing, and avoid
                # clobbering an existing pending entry's options with a
                # fresh DownloadInfo built from possibly-different args.
                title = entry.get('title') or key
                return {'status': 'ok', 'msg': f'Already in queue: {title}'}
            dl = DownloadInfo(
                id=entry['id'],
                title=entry.get('title') or entry['id'],
                url=key,
                error=error,
                entry=entry,
                live_status=entry.get('live_status'),
                live_release_timestamp=entry.get('release_timestamp'),
                **options.download_info_fields(),
            )
            error = await self.__add_download(dl, options.auto_start)
            if error is not None:
                # Must not read as success: a subscription marks an entry seen
                # when its add succeeds, and would never offer it again.
                return error
            return {'status': 'ok'}
        return {'status': 'error', 'msg': f'Unsupported resource "{etype}"'}

    async def __record_add_failure(self, url, msg, options: DownloadOptions, entry=None):
        """Surface a URL that failed before a DownloadInfo could be created (unsupported
        URL, SSRF-rejected, extraction error) as a failed entry in the done list, so the
        frontend shows it with the same red-cross/retry/error-detail treatment as a
        download that failed mid-stream, instead of only a toast and a server log line."""
        info = DownloadInfo(
            id=url,
            title=_short_title_for_failed_url(url),
            url=url,
            error=msg,
            entry=entry,
            **options.download_info_fields(),
        )
        info.status = 'error'
        info.msg = msg
        download = Download.record(info)
        await self.done.put(download)
        await self.notifier.completed(info)

    async def add(self, url, options: DownloadOptions, *, already=None, _add_gen=None, retry_entry=None):
        if already is not None:
            # A URL a playlist or a url-type result led to.
            return await self.__add(url, options, already, _add_gen, retry_entry)
        self._adds_in_flight += 1
        # Asking for a URL again is a fresh request for it, even if it was
        # canceled out of an add that is still running.
        self._canceled_urls.discard(url)
        try:
            return await self.__add(url, options, set(), self._add_generation, retry_entry)
        finally:
            self._adds_in_flight -= 1
            if self._adds_in_flight == 0:
                self._canceled_urls.clear()

    async def __add(self, url, options: DownloadOptions, already, _add_gen, retry_entry):
        log.info(f'adding {url}: {options} {already=}')
        if url in already:
            log.info('recursion detected, skipping')
            return {'status': 'ok'}
        else:
            already.add(url)
        # SSRF guard: reject non-http(s) schemes and hosts resolving to
        # internal/loopback/link-local/metadata addresses before yt-dlp fetches
        # anything. run_in_executor because validate_url may perform a DNS lookup.
        # The merged options decide the proxy, same as the connect-time guard
        # reads `proxy` from them — a proxied fetch resolves at the proxy, so
        # the address check is skipped rather than leaking the hostname here.
        proxies = download_proxies(self._build_ytdl_options(
            options.ytdl_options_presets, options.ytdl_options_overrides, options.video_password))
        url_error = await bg_tasks.in_thread(
            partial(validate_url, url,
                          allow_private=self.config.ALLOW_PRIVATE_ADDRESSES,
                          proxies=proxies))
        if url_error is not None:
            log.warning('Rejected URL "%s": %s', url, url_error)
            await self.__record_add_failure(url, url_error, options, retry_entry)
            return {'status': 'error', 'msg': url_error}
        extract_logger = _ExtractYtdlLogger()
        page_url, only_item = split_item_url(url)
        try:
            entry = await bg_tasks.in_thread(
                partial(self.__extract_info, page_url, options.ytdl_options_presets,
                        options.ytdl_options_overrides, extract_logger,
                        video_password=options.video_password),
            )
        except yt_dlp.utils.YoutubeDLError as exc:
            msg = str(exc)
            await self.__record_add_failure(url, msg, options, retry_entry)
            return {'status': 'error', 'msg': msg}
        except Exception as exc:
            log.exception('yt-dlp crashed extracting %s', url)
            msg = unexpected_ytdl_error(exc)
            await self.__record_add_failure(url, msg, options, retry_entry)
            return {'status': 'error', 'msg': msg}
        if entry is None:
            # Not a failure to record: nothing was attempted (#691).
            msg = extract_logger.empty_result_message()
            log.info('Nothing to add for %s: %s', url, msg)
            return {'status': 'error', 'msg': msg}
        retry_context = _compact_persisted_entry(retry_entry)
        if isinstance(entry, dict) and retry_context is not None:
            entry = {**entry, **copy.deepcopy(retry_context)}
        if only_item is not None and entry.get('_type') == 'playlist':
            entry['entries'] = list(entry.get('entries') or [])
            if not any(entry_position(etr, index) == only_item
                       for index, etr in enumerate(entry['entries'], start=1)):
                msg = f'Video {only_item} is no longer on this page.'
                await self.__record_add_failure(url, msg, options, retry_entry)
                return {'status': 'error', 'msg': msg}
        return await self.__add_entry(entry, options, already, _add_gen, retry_entry, only_item)

    async def retry(self, id):
        if not self.done.exists(id):
            return {'status': 'error', 'msg': 'Failed download no longer exists.'}

        info = self.done.get(id).info
        if info.status != 'error':
            return {'status': 'error', 'msg': 'Only failed downloads can be retried.'}

        # The stored options were validated by parse_download_options when the
        # download was first submitted, but the configuration can have changed
        # since. Re-apply the same gates here so a retry can't resurrect
        # overrides or presets the current configuration no longer allows.
        options = DownloadOptions.from_info(
            info,
            auto_start=True,
            ytdl_options_overrides=(
                info.ytdl_options_overrides if self.config.ALLOW_YTDL_OPTIONS_OVERRIDES else {}
            ),
            ytdl_options_presets=[
                p for p in info.ytdl_options_presets if p in self.config.YTDL_OPTIONS_PRESETS
            ],
        )
        return await self.add(info.url, options, retry_entry=info.entry)

    async def add_entry(self, entry, options: DownloadOptions):
        normalized_entry = copy.deepcopy(entry) if isinstance(entry, dict) else entry
        return await self.__add_entry(normalized_entry, options, set(), None)

    async def start_pending(self, ids):
        # In this order the queue file is written before the pending one, so
        # stopping between the two leaves a started download in both files
        # rather than in neither.
        async with self.pending.deferred_saves(), self.queue.deferred_saves():
            for id in ids:
                if self.pending.exists(id):
                    dl = self.pending.get(id)
                    await self.pending.delete(id)
                    if getattr(dl.info, 'live_status', None) == 'is_upcoming':
                        await self._schedule_upcoming_download(dl)
                    else:
                        dl.info.status = 'queued'
                        await self.queue.put(dl)
                        # Tell the client it moved out of 'pending' now, not when a
                        # slot frees up: with MAX_CONCURRENT_DOWNLOADS saturated the
                        # wait is unbounded, and until this lands the row still
                        # offers the Start button it has already outgrown.
                        await self.notifier.updated(dl.info)
                        bg_tasks.create_task(self.__start_download(dl), name="start_download")
                    continue
                if self.queue.exists(id):
                    dl = self.queue.get(id)
                    if dl.info.status == 'scheduled':
                        self._force_start_scheduled(dl)
                    continue
                log.warning(f'requested start for non-existent download {id}')
        return {'status': 'ok'}

    async def cancel(self, ids):
        async with self.pending.deferred_saves(), self.queue.deferred_saves():
            for id in ids:
                # Track URL so an add still expanding a playlist won't re-queue it.
                # Only while one is running: with none in flight there is nothing
                # to protect, and the URL would linger and silently swallow the
                # next time a subscription or an add offered it.
                if self._adds_in_flight:
                    self._canceled_urls.add(id)
                if self.pending.exists(id):
                    await self.pending.delete(id)
                    await self.notifier.canceled(id)
                    continue
                if not self.queue.exists(id):
                    log.warning(f'requested cancel for non-existent download {id}')
                    continue
                dl = self.queue.get(id)
                if dl.info.status == 'scheduled':
                    self._unregister_scheduled(id)
                if dl.started():
                    dl.cancel()
                else:
                    dl.canceled = True
                    await self.queue.delete(id)
                    await self.notifier.canceled(id)
        return {'status': 'ok'}

    async def clear(self, ids, delete_files=False):
        # 'ask' only deletes files on an explicit user choice passed in via
        # delete_files; auto-clear and retry call clear() with no kwarg, so in
        # 'ask' mode those paths keep the files (there's nobody to ask).
        mode = self.config.DELETE_FILE_ON_TRASHCAN
        should_delete = mode == 'true' or (mode == 'ask' and delete_files)
        async with self.done.deferred_saves():
            for id in ids:
                if not self.done.exists(id):
                    log.warning(f'requested delete for non-existent download {id}')
                    continue
                if should_delete:
                    dl = self.done.get(id)
                    dldirectory, calc_error = self.__calc_download_path(dl.info.download_type, dl.info.folder)
                    if calc_error is not None or not dldirectory:
                        log.warning(f'deleting files for download {id} skipped: could not resolve download directory')
                    else:
                        # Remove the primary output plus any per-chapter / per-subtitle
                        # outputs. Each filename is relative to the download directory.
                        rel_names = []
                        if getattr(dl.info, 'filename', None):
                            rel_names.append(dl.info.filename)
                        for extra in (getattr(dl.info, 'chapter_files', None) or []):
                            if isinstance(extra, dict) and extra.get('filename'):
                                rel_names.append(extra['filename'])
                        for extra in (getattr(dl.info, 'subtitle_files', None) or []):
                            if isinstance(extra, dict) and extra.get('filename'):
                                rel_names.append(extra['filename'])
                        real_base_directory = os.path.realpath(dldirectory)
                        for rel_name in rel_names:
                            full_path = os.path.realpath(os.path.join(dldirectory, rel_name))
                            if not _is_within_directory(real_base_directory, full_path):
                                log.warning(f'skipping deletion of "{rel_name}" for download {id}: resolves outside the download directory')
                                continue
                            try:
                                os.remove(full_path)
                            except FileNotFoundError:
                                pass
                            except OSError as e:
                                log.warning(f'deleting file "{rel_name}" for download {id} failed with error message {e!r}')
                await self.done.delete(id)
                await self.notifier.cleared(id)
        return {'status': 'ok'}

    def get(self):
        return (list((k, v.info) for k, v in self.queue.items()) +
                list((k, v.info) for k, v in self.pending.items()),
                list((k, v.info) for k, v in self.done.items()))

    def close(self):
        # Kill any still-running download subprocesses (and their ffmpeg
        # children) before tearing down the executor, so they aren't orphaned
        # when the server exits. Their queue entries stay persisted and are
        # re-imported/restarted on next startup.
        running = [
            download for _key, download in list(self.queue.items())
            if download.started() and download.running()
        ]
        for download in running:
            download.cancel()
        # cancel() leaves the SIGKILL to a timer on the event loop, and the
        # loop is ending. Do the waiting here: a download that reacts to the
        # interrupt is gone in a moment, and one that does not is killed.
        # Left running, the interpreter waits for it at exit, for as long as
        # its download takes.
        deadline = time.monotonic() + _SHUTDOWN_GRACE_SECONDS
        while time.monotonic() < deadline and any(download.running() for download in running):
            time.sleep(0.05)
        for download in running:
            download._kill_if_alive()
        self._download_executor.shutdown(wait=False, cancel_futures=True)
        # Unlike the download executor these are drained, not cancelled: a
        # queued write is the newest state and must reach disk before exit.
        for queue in (self.queue, self.pending, self.done):
            queue.close()
