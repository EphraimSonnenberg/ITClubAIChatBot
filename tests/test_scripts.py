"""setup.sh / install.sh: bindHost only changes with --lan on a new
config.json, config.json is created with mode 600, and setup.sh refuses to
update a checkout with local changes instead of throwing them away."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT

HAVE_TOOLS = bool(shutil.which("bash") and shutil.which("git"))
ENV = dict(os.environ, STEVE_SETUP_SKIP_DEPS="1", GIT_TERMINAL_PROMPT="0",
           GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")


def run(cmd, cwd, check=True):
    p = subprocess.run(cmd, cwd=cwd, env=ENV, capture_output=True, text=True, timeout=120)
    if check and p.returncode != 0:
        raise AssertionError(f"{cmd} failed ({p.returncode}):\n{p.stdout}\n{p.stderr}")
    return p


def git(cwd, *args):
    return run(["git", *args], cwd)


@unittest.skipUnless(HAVE_TOOLS, "bash/git missing")
class SetupScript(unittest.TestCase):
    """Builds a throwaway 'GitHub' (a bare repo) holding setup.sh and a
    minimal Steve checkout, clones it, and runs setup.sh in the clone with
    STEVE_SETUP_SKIP_DEPS=1 (no apt/pip/model/systemd)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        src = self.tmp / "src"
        src.mkdir()
        for name in ("setup.sh", "config.example.json", ".gitignore"):
            shutil.copy(ROOT / name, src / name)
        (src / "run.py").write_text("print('steve')\n")
        git(src, "init", "-q", "-b", "main")
        git(src, "add", "-A")
        git(src, "commit", "-q", "-m", "init")
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "clone", "-q", "--bare", str(src), str(self.origin))
        self.src = src
        self.co = self.tmp / "steve"
        git(self.tmp, "clone", "-q", str(self.origin), str(self.co))

    def setup(self, *args, check=True):
        return run(["bash", "setup.sh", *args], self.co, check=check)

    def cfg(self):
        return json.loads((self.co / "config.json").read_text())

    def test_new_config_without_lan_stays_on_localhost(self):
        self.setup()
        self.assertEqual(self.cfg()["widget"]["bindHost"], "127.0.0.1")
        self.assertEqual(os.stat(self.co / "config.json").st_mode & 0o777, 0o600)

    def test_new_config_with_lan_binds_all_interfaces(self):
        self.setup("--lan")
        self.assertEqual(self.cfg()["widget"]["bindHost"], "0.0.0.0")
        self.assertEqual(os.stat(self.co / "config.json").st_mode & 0o777, 0o600)

    def test_existing_config_bindhost_never_changed(self):
        for existing in ("0.0.0.0", "127.0.0.1", "192.168.10.163"):
            cfg = json.loads((ROOT / "config.example.json").read_text())
            cfg["widget"]["bindHost"] = existing
            cfg["discord"]["botToken"] = "keep-me"
            (self.co / "config.json").write_text(json.dumps(cfg))
            for args in ((), ("--lan",)):
                out = self.setup(*args).stdout
                self.assertEqual(self.cfg()["widget"]["bindHost"], existing, (existing, args, out))
                self.assertEqual(self.cfg()["discord"]["botToken"], "keep-me")

    def test_unknown_option_rejected(self):
        self.assertNotEqual(self.setup("--bogus", check=False).returncode, 0)

    def test_pulls_new_commits(self):
        (self.src / "NEW.txt").write_text("hi\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-q", "-m", "new")
        git(self.src, "push", "-q", str(self.origin), "main")
        self.setup()
        self.assertTrue((self.co / "NEW.txt").exists())

    def test_refuses_to_update_with_local_changes(self):
        (self.src / "run.py").write_text("print('upstream')\n")
        git(self.src, "commit", "-qam", "upstream")
        git(self.src, "push", "-q", str(self.origin), "main")
        (self.co / "run.py").write_text("print('my local edit')\n")
        p = self.setup(check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("local changes", p.stdout)
        self.assertEqual((self.co / "run.py").read_text(), "print('my local edit')\n")
        self.assertFalse((self.co / "config.json").exists())    # stopped before anything else

    def test_refuses_to_update_with_local_commits(self):
        (self.src / "run.py").write_text("print('upstream')\n")
        git(self.src, "commit", "-qam", "upstream")
        git(self.src, "push", "-q", str(self.origin), "main")
        (self.co / "run.py").write_text("print('mine')\n")
        git(self.co, "commit", "-qam", "mine")
        p = self.setup(check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual((self.co / "run.py").read_text(), "print('mine')\n")

    def test_no_hard_reset_in_script(self):
        self.assertNotIn("reset --hard", (ROOT / "setup.sh").read_text())


@unittest.skipUnless(HAVE_TOOLS, "bash missing")
class InstallScript(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name in ("install.sh", "config.example.json"):
            shutil.copy(ROOT / name, self.tmp / name)

    def install(self, *args):
        return run(["bash", "install.sh", *args], self.tmp)

    def cfg(self):
        return json.loads((self.tmp / "config.json").read_text())

    def test_creates_config_from_example(self):
        self.install()
        cfg = self.cfg()
        self.assertEqual(cfg["widget"]["bindHost"], "127.0.0.1")
        self.assertEqual(cfg["voice"]["voskModelPath"], "vosk-model-en-us-0.42-gigaspeech")
        self.assertEqual(os.stat(self.tmp / "config.json").st_mode & 0o777, 0o600)

    def test_lan_on_new_config(self):
        self.install("--lan")
        self.assertEqual(self.cfg()["widget"]["bindHost"], "0.0.0.0")

    def test_existing_config_left_alone(self):
        cfg = json.loads((ROOT / "config.example.json").read_text())
        cfg["widget"]["bindHost"] = "0.0.0.0"
        cfg["voice"]["voskModelPath"] = "/models/custom"
        (self.tmp / "config.json").write_text(json.dumps(cfg))
        for args in ((), ("--lan",)):
            self.install(*args)
            self.assertEqual(self.cfg()["widget"]["bindHost"], "0.0.0.0")
            self.assertEqual(self.cfg()["voice"]["voskModelPath"], "/models/custom")
        cfg["widget"]["bindHost"] = "127.0.0.1"
        (self.tmp / "config.json").write_text(json.dumps(cfg))
        self.install("--lan")
        self.assertEqual(self.cfg()["widget"]["bindHost"], "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
