"""config.json writes: atomic, mode 600, one shared lock."""

import os
import threading
import unittest
from unittest import mock

from helpers import TempConfig

import state


class SaveConfig(unittest.TestCase):
    def test_writes_with_mode_600(self):
        with TempConfig() as tc:
            os.chmod(tc.path, 0o644)
            cfg = tc.read()
            cfg["ai"]["model"] = "x"
            state.save_config(cfg)
            self.assertEqual(tc.read()["ai"]["model"], "x")
            self.assertEqual(tc.mode(), 0o600)

    def test_failed_write_keeps_old_file_and_leaves_no_temp(self):
        with TempConfig() as tc:
            before = tc.path.read_text()
            with self.assertRaises(TypeError):
                state.save_config({"bad": object()})    # not JSON-serializable
            self.assertEqual(tc.path.read_text(), before)
            self.assertEqual(sorted(os.listdir(tc.path.parent)), ["config.json"])

    def test_uses_os_replace(self):
        with TempConfig() as tc:
            with mock.patch("state.os.replace", wraps=os.replace) as rep:
                state.save_config(tc.read())
            rep.assert_called_once()
            self.assertEqual(str(rep.call_args[0][1]), str(tc.path))

    def test_update_config_concurrent_writers_lose_nothing(self):
        with TempConfig() as tc:
            def add(i):
                state.update_config(lambda c: c.setdefault("discord", {})
                                    .setdefault("customHallucinations", []).append(f"p{i}"))
            threads = [threading.Thread(target=add, args=(i,)) for i in range(40)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            got = tc.read()["discord"]["customHallucinations"]
            self.assertEqual(sorted(got), sorted(f"p{i}" for i in range(40)))

    def test_lock_is_shared_by_writers(self):
        """widget_server, voice and discord_bot must all go through state's
        writer (not their own open(..., 'w'))."""
        from helpers import ROOT
        for name in ("widget_server.py", "voice.py", "discord_bot.py"):
            src = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotIn('open(CONFIG_PATH, "w"', src, name)
            self.assertNotRegex(src, r"json\.dump\(cfg, f", name)


if __name__ == "__main__":
    unittest.main()
