"""Checks that test-image.sh runs inside a started MeTube container.

MeTube has to serve its UI, then download a generated clip from a web server
in this process: once as it is, once converted to MP3. That takes the app,
yt-dlp, ffmpeg and the download directory all working, and no network access.
"""

import functools
import http.server
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

BASE = f"http://localhost:{os.environ.get('PORT', '8081')}/"
DOWNLOAD_DIR = os.environ.get('DOWNLOAD_DIR', '/downloads')
TIMEOUT = int(os.environ.get('IMAGE_CHECK_TIMEOUT', '300'))


def fail(message):
    sys.exit(f'FAILED: {message}')


def request(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {'Content-Type': 'application/json'} if data else {}
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data, headers), timeout=30) as response:
        return response.read().decode()


def run(command):
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        fail(f"{command[0]} did not run: {getattr(error, 'stderr', None) or error}")


def wait_for_ui():
    deadline = time.monotonic() + TIMEOUT
    while True:
        try:
            page = request('')
            break
        except (urllib.error.URLError, OSError) as error:
            if time.monotonic() > deadline:
                fail(f'MeTube did not answer on {BASE} within {TIMEOUT} seconds: {error}')
            time.sleep(1)
    if '<app-root' not in page:
        fail('the page MeTube serves is not its UI')


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def serve(directory):
    handler = functools.partial(QuietHandler, directory=directory)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f'http://127.0.0.1:{server.server_port}/'


def download(url, **options):
    try:
        answer = json.loads(request('add', {'url': url, 'codec': 'auto', 'quality': 'best', **options}))
    except urllib.error.HTTPError as error:
        fail(f'adding {url} got HTTP {error.code}: {error.read().decode(errors="replace")[:300]}')
    if answer.get('status') != 'ok':
        fail(f'adding {url} was refused: {answer}')
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        for item in json.loads(request('history'))['done']:
            if item['url'] != url:
                continue
            if item['status'] != 'finished':
                fail(f"downloading {url} ended as {item['status']}: {item.get('msg')}")
            return os.path.join(DOWNLOAD_DIR, item['filename'])
        time.sleep(1)
    fail(f'downloading {url} did not finish within {TIMEOUT} seconds')


def streams(path):
    """The codec of each stream in a media file, by stream type."""
    probe = run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,codec_name', '-of', 'json', path])
    return {stream['codec_type']: stream['codec_name'] for stream in json.loads(probe)['streams']}


def check_file(path):
    owner = os.stat(path).st_uid
    expected = int(os.environ.get('PUID', '1000'))
    if owner != expected:
        fail(f'{path} belongs to user {owner}, not to {expected}')


def main():
    wait_for_ui()
    print(f"MeTube answers on {platform.machine()}: {request('version')}")

    site = tempfile.mkdtemp()
    clip = os.path.join(site, 'clip.mp4')
    run(['ffmpeg', '-v', 'error',
         '-f', 'lavfi', '-i', 'testsrc=duration=3:size=320x240:rate=10',
         '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3',
         '-c:v', 'libx264', '-c:a', 'aac', '-shortest', clip])
    shutil.copy(clip, os.path.join(site, 'song.mp4'))
    address = serve(site)

    video = download(address + 'clip.mp4', download_type='video', format='any')
    check_file(video)
    if 'video' not in streams(video):
        fail(f'{video} has no video stream')
    print(f'Downloaded a video: {video}')

    audio = download(address + 'song.mp4', download_type='audio', format='mp3')
    check_file(audio)
    if streams(audio).get('audio') != 'mp3':
        fail(f'{audio} is not an MP3: {streams(audio)}')
    print(f'Downloaded and converted audio: {audio}')


main()
