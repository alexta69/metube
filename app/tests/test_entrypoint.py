"""The container entrypoint's ownership change, run with stand-in commands.

The real script is run as it is; ``id`` is replaced so it takes the root
branch, and ``chown``, ``gosu`` and the rest only record how they were called.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest

ENTRYPOINT = os.path.join(os.path.dirname(__file__), "..", "..", "docker-entrypoint.sh")


def _run_entrypoint(tmp: str, **env: str) -> list[list[str]]:
    """Run the entrypoint as "root" and return the arguments of each chown call."""
    bin_dir = os.path.join(tmp, "bin")
    os.makedirs(bin_dir)
    calls = os.path.join(tmp, "chown-calls")

    def stub(name: str, body: str) -> None:
        path = os.path.join(bin_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    stub("id", "echo 0")
    # One line per call, arguments separated by tabs.
    stub("chown", 'for arg in "$@"; do printf "%s\\t" "$arg"; done >> "$CHOWN_CALLS"; echo >> "$CHOWN_CALLS"')
    stub("gosu", "exit 0")
    stub("bgutil-pot", "exit 0")
    stub("python3", "exit 0")

    downloads = os.path.join(tmp, "downloads")
    full_env = {
        "PATH": bin_dir + os.pathsep + os.environ["PATH"],
        "CHOWN_CALLS": calls,
        "PUID": "1000",
        "PGID": "1000",
        "UMASK": "022",
        # The image's defaults, under a temporary root.
        "DOWNLOAD_DIR": downloads,
        "STATE_DIR": os.path.join(downloads, ".metube"),
        "TEMP_DIR": downloads,
    }
    full_env.update(env)
    # The script sends the token provider's output here, which creates the file.
    provider_log = "/tmp/bgutil-pot.log"
    had_provider_log = os.path.exists(provider_log)
    try:
        result = subprocess.run(
            ["sh", ENTRYPOINT], cwd=tmp, env=full_env, capture_output=True, text=True, timeout=60,
        )
    finally:
        if not had_provider_log and os.path.exists(provider_log):
            os.remove(provider_log)
    assert result.returncode == 0, result.stdout + result.stderr
    if not os.path.exists(calls):
        return []
    with open(calls, encoding="utf-8") as f:
        return [line.rstrip("\n").rstrip("\t").split("\t") for line in f if line.strip()]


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


if __name__ == "__main__":
    unittest.main()
