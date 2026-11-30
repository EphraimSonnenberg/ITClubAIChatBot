"""Per-conversation memory: servers never share context, older messages
are folded into a running summary, memory survives restarts, /reset is
per server, and each server can have its own personality."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import TempConfig

import ai
from state import key_parts, parse_ids

GANG, CLUB = "1447772822159229031", "1528901596669280457"


class _State:
    mode = "casual"
    profile_name = "casual"

    def system_prompt(self, cfg):
        return "MODE PROMPT"


def _cfg(**ai_extra):
    def tweak(c):
        opts = {"provider": "ollama", "historyLength": 6}
        opts.update(ai_extra)
        c["ai"].update(opts)
        c["web"]["enabled"] = False
        c["discord"]["guildPrompts"] = {GANG: "UNHINGED PROMPT"}
        c["discord"]["alwaysRespondChannelId"] = "111,222"
        c["discord"]["alwaysRespondSystemPrompt"] = "FUN PROMPT"
    return tweak


class MemoryBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, fname in (("MEMORY_PATH", "memory.json"), ("USAGE_PATH", "usage.json")):
            p = mock.patch.object(ai, name, Path(self.tmp.name) / fname)
            p.start()
            self.addCleanup(p.stop)
        self.tc = TempConfig(_cfg()).start()
        self.addCleanup(self.tc.stop)
        self.systems = []        # system prompt of every model call
        self.summaries_asked = []

        def fake_ollama(brain, ai_cfg, system, messages, tools=False):
            if system.startswith("You keep the long-term memory"):
                self.summaries_asked.append(messages[0]["content"])
                return f"SUMMARY#{len(self.summaries_asked)}"
            self.systems.append(system)
            return f"reply to {messages[-1]['content']}"
        p = mock.patch.object(ai.Brain, "_ollama", autospec=True, side_effect=fake_ollama)
        p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch.object(ai.Brain, "_ensure_ollama_model")
        p2.start()
        self.addCleanup(p2.stop)
        self.brain = self.new_brain()

    def new_brain(self):
        with contextlib.redirect_stdout(io.StringIO()):
            b = ai.Brain(_State())
        b.compact_in_background = False
        return b

    def say(self, key, text, brain=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return (brain or self.brain)._ask_sync(key, text)


class Keys(unittest.TestCase):
    def test_key_parts(self):
        self.assertEqual(key_parts(f"guild:{GANG}:555"), (GANG, "555"))
        self.assertEqual(key_parts(f"voice:{CLUB}"), (CLUB, None))
        self.assertEqual(key_parts("dm:42"), (None, None))
        self.assertEqual(key_parts("gui"), (None, None))
        self.assertEqual(key_parts("guild:555"), (None, None))       # old format: no server

    def test_parse_ids_lives_in_state(self):
        self.assertEqual(parse_ids("1, 2"), ["1", "2"])


class Isolation(MemoryBase):
    def test_servers_never_share_context(self):
        self.say(f"guild:{GANG}:1", "gang secret: pineapple pizza")
        self.say(f"guild:{CLUB}:2", "club question about subnets")
        club_hist = self.brain.histories[f"guild:{CLUB}:2"]
        self.assertFalse(any("pineapple" in m["content"] for m in club_hist))
        # the club call never saw gang text in its prompt either
        self.assertNotIn("pineapple", self.systems[-1])

    def test_summaries_are_per_conversation(self):
        for i in range(4):
            self.say(f"guild:{GANG}:1", f"gang message {i}")
        self.assertIn(f"guild:{GANG}:1", self.brain.summaries)
        self.say(f"guild:{CLUB}:2", "hello club")
        self.assertNotIn("SUMMARY", self.systems[-1])


class Compression(MemoryBase):
    KEY = f"guild:{CLUB}:2"

    def test_older_half_folds_into_summary(self):
        for i in range(3):                       # 6 messages = at the limit
            self.say(self.KEY, f"m{i}")
        self.assertEqual(self.summaries_asked, [])
        self.say(self.KEY, "m3")                 # 8 > 6 -> compact, keep 2 (half of 6, even)
        self.assertEqual(len(self.summaries_asked), 1)
        self.assertIn("user: m0", self.summaries_asked[0])
        self.assertIn("(none yet)", self.summaries_asked[0])
        hist = self.brain.histories[self.KEY]
        self.assertEqual([m["content"] for m in hist], ["m3", "reply to m3"])
        self.assertEqual(self.brain.summaries[self.KEY], "SUMMARY#1")

    def test_summary_goes_into_the_prompt_and_builds_on_itself(self):
        for i in range(4):
            self.say(self.KEY, f"m{i}")
        self.say(self.KEY, "next")
        self.assertIn("SUMMARY#1", self.systems[-1])
        self.assertIn("What you remember from earlier", self.systems[-1])
        for i in range(3):
            self.say(self.KEY, f"more{i}")
        self.assertEqual(len(self.summaries_asked), 2)
        self.assertIn("SUMMARY#1", self.summaries_asked[1])      # old summary is merged, not lost

    def test_prompt_size_stays_bounded(self):
        for i in range(40):
            self.say(self.KEY, f"message number {i}")
        self.assertLessEqual(len(self.brain.histories[self.KEY]), 6)
        self.assertLessEqual(len(self.brain.summaries[self.KEY]), 2500)

    def test_failed_summary_keeps_messages_but_caps_growth(self):
        with mock.patch.object(ai.Brain, "_summarize", return_value=None):
            for i in range(30):
                self.say(self.KEY, f"m{i}")
        self.assertLessEqual(len(self.brain.histories[self.KEY]), 18)       # 3x the limit
        self.assertNotIn(self.KEY, self.brain.summaries)

    def test_summarizing_can_be_turned_off(self):
        tc = TempConfig(_cfg(summarizeHistory=False)).start()
        self.addCleanup(tc.stop)
        for i in range(10):
            self.say(self.KEY, f"m{i}")
        self.assertEqual(self.summaries_asked, [])
        self.assertEqual(len(self.brain.histories[self.KEY]), 6)

    def test_claude_summary_uses_low_effort_and_counts_spend(self):
        from types import SimpleNamespace as NS
        tc = TempConfig(_cfg(provider="claude", claudeApiKey="k", claudeModel="claude-haiku-5-5",
                             claudeEffort="medium", claudeMonthlyBudgetUSD=5)).start()
        self.addCleanup(tc.stop)
        calls = []

        class Fake:
            def __init__(self):
                self.messages = self

            def create(self, **kw):
                calls.append(kw)
                return NS(stop_reason="end_turn", content=[NS(type="text", text="CLAUDE NOTES")],
                          usage=NS(input_tokens=1000, output_tokens=200))
        with mock.patch.object(ai.Brain, "_claude_client", return_value=Fake()), \
                contextlib.redirect_stdout(io.StringIO()):
            s = self.brain._summarize("", [{"role": "user", "content": "hi"}], ai.load_config()["ai"])
        self.assertEqual(s, "CLAUDE NOTES")
        self.assertEqual(calls[0]["output_config"], {"effort": "low"})
        self.assertNotIn("tools", calls[0])
        self.assertGreater(ai.month_spend(), 0)

    def test_paused_claude_summarizes_locally(self):
        tc = TempConfig(_cfg(provider="claude", claudeApiKey="k")).start()
        self.addCleanup(tc.stop)
        import time
        self.brain._claude_paused_until = time.monotonic() + 600
        self.brain._claude_pause_reason = "test"
        s = self.brain._summarize("", [{"role": "user", "content": "hi"}], ai.load_config()["ai"])
        self.assertEqual(s, "SUMMARY#1")


class Persistence(MemoryBase):
    def test_memory_survives_restart(self):
        key = f"guild:{CLUB}:2"
        for i in range(4):
            self.say(key, f"m{i}")
        self.assertEqual(os.stat(ai.MEMORY_PATH).st_mode & 0o777, 0o600)
        fresh = self.new_brain()
        self.assertEqual(fresh.histories[key], self.brain.histories[key])
        self.assertEqual(fresh.summaries[key], "SUMMARY#1")
        self.say(key, "after restart", fresh)
        self.assertIn("SUMMARY#1", self.systems[-1])

    def test_persistence_can_be_turned_off(self):
        tc = TempConfig(_cfg(persistMemory=False)).start()
        self.addCleanup(tc.stop)
        self.say("dm:1", "hi")
        self.assertFalse(ai.MEMORY_PATH.exists())

    def test_corrupt_memory_file_is_ignored(self):
        ai.MEMORY_PATH.write_text("{not json")
        b = self.new_brain()
        self.assertEqual(b.histories, {})


class Reset(MemoryBase):
    def test_reset_one_server_leaves_the_other(self):
        self.say(f"guild:{GANG}:1", "a")
        self.say(f"voice:{GANG}", "b")
        self.say(f"guild:{CLUB}:2", "c")
        self.say("dm:7", "d")
        n = self.brain.reset(f"guild:{GANG}") + self.brain.reset(f"voice:{GANG}")
        self.assertEqual(n, 2)
        self.assertEqual(set(self.brain.histories), {f"guild:{CLUB}:2", "dm:7"})
        saved = json.loads(ai.MEMORY_PATH.read_text())["conversations"]
        self.assertEqual(set(saved), {f"guild:{CLUB}:2", "dm:7"})

    def test_reset_clears_summaries_too(self):
        key = f"guild:{CLUB}:2"
        for i in range(4):
            self.say(key, f"m{i}")
        self.brain.reset(f"guild:{CLUB}")
        self.assertNotIn(key, self.brain.summaries)

    def test_reset_all(self):
        self.say("dm:1", "x")
        self.say(f"guild:{GANG}:1", "y")
        self.assertEqual(self.brain.reset(), 2)
        self.assertEqual(self.brain.histories, {})


class Personalities(MemoryBase):
    def test_server_prompt_wins_in_that_server_only(self):
        self.say(f"guild:{GANG}:1", "yo")
        self.assertTrue(self.systems[-1].startswith("UNHINGED PROMPT"))
        self.say(f"voice:{GANG}", "yo in voice")
        self.assertTrue(self.systems[-1].startswith("UNHINGED PROMPT"))
        self.say(f"guild:{GANG}:222", "always-respond channel in the gang")
        self.assertTrue(self.systems[-1].startswith("UNHINGED PROMPT"))
        self.say(f"guild:{CLUB}:2", "what's a subnet?")
        self.assertTrue(self.systems[-1].startswith("MODE PROMPT"))
        self.say("dm:9", "hi")
        self.assertTrue(self.systems[-1].startswith("MODE PROMPT"))

    def test_always_respond_list(self):
        self.say(f"guild:{CLUB}:111", "chatting in the club's always channel")
        self.assertTrue(self.systems[-1].startswith("FUN PROMPT"))


if __name__ == "__main__":
    unittest.main()
