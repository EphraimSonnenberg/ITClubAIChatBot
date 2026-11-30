"""Shared test helpers: point state.CONFIG_PATH at a temp config.json."""

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import state  # noqa: E402

EXAMPLE = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))


class TempConfig:
    """Context manager / helper: writes a config.json (the example config,
    optionally changed by `tweak`) to a temp folder and points
    state.CONFIG_PATH at it for the duration."""

    def __init__(self, tweak=None):
        self.cfg = copy.deepcopy(EXAMPLE)
        if tweak:
            tweak(self.cfg)

    def start(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "config.json"
        self.path.write_text(json.dumps(self.cfg, indent=2), encoding="utf-8")
        self._old = state.CONFIG_PATH
        state.CONFIG_PATH = self.path
        return self

    def stop(self):
        state.CONFIG_PATH = self._old
        self.dir.cleanup()

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def mode(self):
        return os.stat(self.path).st_mode & 0o777

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
