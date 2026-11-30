"""Shared runtime state for the companion (live status, profile override)."""

import json
import os
import tempfile
import threading
from pathlib import Path

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "config.json"

# One lock for every read-modify-write of config.json (Discord commands,
# the admin UI and the voice hallucination list all edit it), so two
# writers can't interleave and lose each other's changes. Re-entrant so a
# helper that already holds it can call save_config().
CONFIG_LOCK = threading.RLock()


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    """Write config.json atomically: a temp file (mode 600 - it holds the
    bot token, Claude key and admin token) in the same folder, then
    os.replace(), so a crash mid-write can never leave a half-written
    config.json and readers always see either the old or the new file."""
    path = Path(CONFIG_PATH)
    with CONFIG_LOCK:
        fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(path.parent))
        try:
            os.chmod(tmp, 0o600)       # mkstemp already uses 600; be explicit
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def update_config(fn):
    """Load config.json, let fn(cfg) change it in place, and save it - all
    under CONFIG_LOCK. Returns the saved config."""
    with CONFIG_LOCK:
        cfg = load_config()
        fn(cfg)
        save_config(cfg)
        return cfg


class State:
    """In-memory state shared by every component."""

    def __init__(self, cfg=None):
        self.mode = (cfg or load_config()).get("profiles", {}).get("mode", "casual")

    @property
    def profile_name(self):
        return self.mode

    def system_prompt(self, cfg):
        profiles = cfg.get("profiles", {})
        prof = profiles.get(self.profile_name, {})
        return prof.get("systemPrompt") or cfg.get("ai", {}).get("systemPrompt", "")
