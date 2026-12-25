"""The container entrypoint, run with stand-in commands.

The real script is run as it is; ``id`` is replaced so it takes the root
branch, ``chown`` records how it was called, and a small script stands in
for MeTube.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ENTRYPOINT = os.path.join(ROOT, "docker-entrypoint.sh")
DOCKERFILE = os.path.join(ROOT, "Dockerfile")

# Stands in for MeTube: it writes what happens to it to $APP_LOG, one word a
# line. It runs until told to stop and then takes a moment to shut down, as
# MeTube does. With $APP_UPDATES_FIRST its first run asks for a yt-dlp update
# instead. The entrypoint's pip calls reach it too, as "python3 -m pip".
_APP = """
if [ "$1" = "-m" ]; then echo pip >> "$APP_LOG"; exit 0; fi
first_run=true; [ -e "$APP_LOG" ] && first_run=false
# Before "started" is logged: a test sends its signal as soon as it reads that.
trap 'echo stop >> "$APP_LOG"; stopping=1' TERM
echo started >> "$APP_LOG"
if [ -n "$APP_UPDATES_FIRST" ] && [ "$first_run" = true ]; then exit 42; fi
while [ -z "$stopping" ]; do sleep 0.1; done
sleep 0.5
echo done >> "$APP_LOG"
exit 0
"""


@contextlib.contextmanager
def _stand_ins(tmp: str, python3: str = "exit 0", **env: str):
    """The environment to run the entrypoint in, as "root"."""
    bin_dir = os.path.join(tmp, "bin")
    os.makedirs(bin_dir)

    def stub(name: str, body: str) -> None:
        path = os.path.join(bin_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    stub("id", "echo 0")
    # One line per call, arguments separated by tabs.
    stub("chown", 'for arg in "$@"; do printf "%s\\t" "$arg"; done >> "$CHOWN_CALLS"; echo >> "$CHOWN_CALLS"')
    # Becomes the command it is given, as the real one does.
    stub("gosu", 'shift; exec "$@"')
    stub("bgutil-pot", "exit 0")
    stub("python3", python3)

    downloads = os.path.join(tmp, "downloads")
    full_env = {
        "PATH": bin_dir + os.pathsep + os.environ["PATH"],
        "CHOWN_CALLS": os.path.join(tmp, "chown-calls"),
        "APP_LOG": os.path.join(tmp, "app-log"),
        "PUID": "1000",
        "PGID": "1000",
        "UMASK": "022",
        # The image's defaults, under a temporary root.
        "DOWNLOAD_DIR": downloads,
        "STATE_DIR": os.path.join(downloads, ".metube"),
        "TEMP_DIR": downloads,
    }
    full_env.update(env)
    # The script sends the token provider's output here, which creates the
    # file or empties the one that is there: put back what this machine had.
    provider_log = "/tmp/bgutil-pot.log"
    try:
        with open(provider_log, "rb") as f:
            provider_log_before = f.read()
    except FileNotFoundError:
        provider_log_before = None
    try:
        yield full_env
    finally:
        if provider_log_before is None:
            with contextlib.suppress(FileNotFoundError):
                os.remove(provider_log)
        else:
            with open(provider_log, "wb") as f:
                f.write(provider_log_before)


def _run_entrypoint(tmp: str, **env: str) -> list[list[str]]:
    """Run the entrypoint as "root" and return the arguments of each chown call."""
    with _stand_ins(tmp, **env) as full_env:
        result = subprocess.run(
            ["sh", ENTRYPOINT], cwd=tmp, env=full_env, capture_output=True, text=True, timeout=60,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = full_env["CHOWN_CALLS"]
    if not os.path.exists(calls):
        return []
    with open(calls, encoding="utf-8") as f:
        return [line.rstrip("\n").rstrip("\t").split("\t") for line in f if line.strip()]


def _tini_signals_the_group() -> bool:
    """Whether the image's tini is told to signal the whole process group (-g)."""
    with open(DOCKERFILE, encoding="utf-8") as f:
        entrypoint = next(line for line in f if line.startswith("ENTRYPOINT"))
    assert "tini" in entrypoint and "docker-entrypoint.sh" in entrypoint, entrypoint
    return '"-g"' in entrypoint


@unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
class EntrypointOwnershipTests(unittest.TestCase):
    def _targets(self, calls: list[list[str]]) -> list[str]:
        targets = []
        for call in calls:
            self.assertEqual(call[0], "-R")
            # Some shells set UID themselves, which the script reads as the
            # legacy name for PUID; the group is the one asked for.
            self.assertRegex(call[1], r"^\d+:1000$")
            targets.extend(call[2:])
        return targets

    def test_the_application_directory_stays_roots(self):
        # /app holds MeTube's code and this script, which root runs at every
        # start. Owned by the user MeTube runs as, anything able to write a
        # file as that user could have root run its code.
        with tempfile.TemporaryDirectory() as tmp:
            targets = self._targets(_run_entrypoint(tmp))
        self.assertTrue(targets)
        self.assertNotIn("/app", targets)
        for target in targets:
            self.assertTrue(target.startswith(tmp), target)

    def test_the_default_directories_are_walked_once(self):
        # By default the download, audio and temp directories are one
        # directory and the state directory is inside it. Each was given to
        # chown -R, which walked the whole library three times at every start.
        with tempfile.TemporaryDirectory() as tmp:
            targets = self._targets(_run_entrypoint(tmp))
            self.assertEqual(targets, [os.path.join(tmp, "downloads")])

    def test_separate_directories_are_each_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = {
                "DOWNLOAD_DIR": os.path.join(tmp, "video files"),
                "AUDIO_DOWNLOAD_DIR": os.path.join(tmp, "audio"),
                "STATE_DIR": os.path.join(tmp, "state"),
                # Inside the download directory: its walk reaches it.
                "TEMP_DIR": os.path.join(tmp, "video files", "tmp"),
            }
            targets = self._targets(_run_entrypoint(tmp, **dirs))
            self.assertEqual(
                sorted(targets),
                sorted([dirs["DOWNLOAD_DIR"], dirs["AUDIO_DOWNLOAD_DIR"], dirs["STATE_DIR"]]),
            )

    def test_a_directory_named_like_another_is_not_taken_for_one_inside_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = {
                "DOWNLOAD_DIR": os.path.join(tmp, "media"),
                "AUDIO_DOWNLOAD_DIR": os.path.join(tmp, "media-audio"),
                "STATE_DIR": os.path.join(tmp, "media.state"),
                "TEMP_DIR": os.path.join(tmp, "media"),
            }
            targets = self._targets(_run_entrypoint(tmp, **dirs))
            self.assertEqual(
                sorted(targets),
                sorted([dirs["DOWNLOAD_DIR"], dirs["AUDIO_DOWNLOAD_DIR"], dirs["STATE_DIR"]]),
            )

    def test_chown_dirs_false_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_run_entrypoint(tmp, CHOWN_DIRS="false"), [])


@unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
class EntrypointStopTests(unittest.TestCase):
    """Stopping the container: tini gets the signal and passes it on."""

    def _start(self, tmp: str, **env: str) -> subprocess.Popen:
        stand_ins = _stand_ins(tmp, python3=_APP, **env)
        full_env = stand_ins.__enter__()
        self.addCleanup(stand_ins.__exit__, None, None, None)
        self.app_log = full_env["APP_LOG"]
        # Its own process group, as it has under tini.
        process = subprocess.Popen(
            ["sh", ENTRYPOINT], cwd=tmp, env=full_env, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(self._kill, process)
        return process

    @staticmethod
    def _kill(process: subprocess.Popen) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        process.stdout.close()

    def _log(self) -> list[str]:
        if not os.path.exists(self.app_log):
            return []
        with open(self.app_log, encoding="utf-8") as f:
            return f.read().split()

    def _wait_for(self, expected: list[str]) -> None:
        deadline = time.monotonic() + 20
        while self._log() != expected:
            self.assertLess(time.monotonic(), deadline, f"the log is {self._log()}, not {expected}")
            time.sleep(0.05)

    def _stop(self, process: subprocess.Popen) -> int:
        """Send SIGTERM to the script alone, as tini does, and wait for the exit."""
        os.kill(process.pid, signal.SIGTERM)
        return process.wait(timeout=20)

    def test_tini_leaves_passing_a_stop_on_to_the_script(self):
        # With -g tini signals the script's whole process group, MeTube
        # included, and the script passes the signal on as well: MeTube was
        # told to stop twice, the second time in the middle of shutting down.
        self.assertFalse(_tini_signals_the_group())

    def test_a_stop_is_passed_on_and_ends_with_metubes_exit_status(self):
        # The script used to end with the signal's status (143) however
        # MeTube itself had ended, so a clean stop looked like a failure.
        with tempfile.TemporaryDirectory() as tmp:
            process = self._start(tmp)
            self._wait_for(["started"])
            status = self._stop(process)
            self.assertEqual(self._log(), ["started", "stop", "done"])
            self.assertEqual(status, 0, process.stdout.read())

    def test_metube_is_started_again_after_a_yt_dlp_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            process = self._start(tmp, APP_UPDATES_FIRST="1")
            # Exit 42 asks for the update: pip is looked for, then run.
            self._wait_for(["started", "pip", "pip", "started"])
            status = self._stop(process)
            self.assertEqual(self._log(), ["started", "pip", "pip", "started", "stop", "done"])
            self.assertEqual(status, 0, process.stdout.read())

    def test_metubes_own_failure_is_the_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _stand_ins(tmp, python3="exit 3") as full_env:
                result = subprocess.run(["sh", ENTRYPOINT], cwd=tmp, env=full_env, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 3)


if __name__ == "__main__":
    unittest.main()
