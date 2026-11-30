"""AI brain: Claude tool loop (web_search / fetch_url), refusal and error
fallback to Ollama, and Ollama tool calling."""

import contextlib
import io
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from helpers import TempConfig

import ai
import web


_MODULE_TMP = None
_MODULE_PATCHES = []


def setUpModule():
    """Keep claude_usage.json and memory.json out of the repo for every test here."""
    global _MODULE_TMP
    import tempfile
    from pathlib import Path
    _MODULE_TMP = tempfile.TemporaryDirectory()
    for name, fname in (("USAGE_PATH", "claude_usage.json"), ("MEMORY_PATH", "memory.json")):
        p = mock.patch.object(ai, name, Path(_MODULE_TMP.name) / fname)
        p.start()
        _MODULE_PATCHES.append(p)


def tearDownModule():
    for p in _MODULE_PATCHES:
        p.stop()
    _MODULE_TMP.cleanup()


def text(t):
    return NS(type="text", text=t)


def tool_use(id_, name, inp):
    return NS(type="tool_use", id=id_, name=name, input=inp)


def resp(stop, *content, details=None):
    return NS(stop_reason=stop, content=list(content), stop_details=details)


class FakeClaude:
    """Stands in for anthropic.Anthropic: returns scripted responses and
    records every messages.create call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        # snapshot: the loop keeps appending to the same list after the call
        self.calls.append(dict(kwargs, messages=list(kwargs["messages"])))
        return self.responses.pop(0)


def _cfg(provider="claude", **ai_extra):
    def tweak(c):
        c["ai"].update(provider=provider, claudeApiKey="sk-test", claudeModel="claude-haiku-5-5",
                       claudeEffort="medium", **ai_extra)
        c["web"].update(enabled=True)
    return tweak


class _State:
    mode = "casual"
    profile_name = "casual"

    def system_prompt(self, cfg):
        return "You are Steve."


class _UsageInTemp(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        for name, fname in (("USAGE_PATH", "claude_usage.json"), ("MEMORY_PATH", "memory.json")):
            p = mock.patch.object(ai, name, Path(self._tmp.name) / fname)
            p.start()
            self.addCleanup(p.stop)


class ClaudeToolLoop(_UsageInTemp):
    def ask(self, fake, tweak=None, ollama_reply="local answer"):
        brain = ai.Brain(_State())
        out = io.StringIO()
        with TempConfig(tweak or _cfg()), contextlib.redirect_stdout(out), \
                mock.patch.object(ai.Brain, "_claude_client", return_value=fake), \
                mock.patch.object(ai.Brain, "_ollama_reply", return_value=ollama_reply) as oll, \
                mock.patch("web.run_tool", side_effect=lambda n, a: (f"RESULT {n} {a}", False)) as rt:
            reply = brain._ask_sync("dm:1", "[Sam says via Discord DM]: what's new with the Pi?")
        return reply, brain, oll, rt, out.getvalue()

    def test_searches_then_answers(self):
        fake = FakeClaude(
            resp("tool_use", text("Let me check."), tool_use("t1", "web_search", {"query": "raspberry pi news"})),
            resp("tool_use", tool_use("t2", "fetch_url", {"url": "https://example.com/pi"})),
            resp("end_turn", text("The Pi 5 is the newest (source: example.com).")),
        )
        reply, brain, oll, rt, _ = self.ask(fake)
        self.assertEqual(reply, "The Pi 5 is the newest (source: example.com).")
        self.assertEqual(len(fake.calls), 3)
        oll.assert_not_called()
        self.assertEqual([c.args[0] for c in rt.call_args_list], ["web_search", "fetch_url"])
        first = fake.calls[0]
        self.assertEqual(first["model"], "claude-haiku-5-5")
        self.assertEqual(first["output_config"], {"effort": "medium"})
        self.assertEqual([t["name"] for t in first["tools"]], ["web_search", "fetch_url"])
        self.assertIn("web_search and fetch_url", first["system"])
        self.assertIn("Today's date is", first["system"])
        self.assertNotIn("temperature", first)
        # the tool result goes back paired with its tool_use id, after the
        # assistant turn (thinking + tool_use blocks passed back unchanged)
        third = fake.calls[2]["messages"]
        self.assertEqual(third[-4]["role"], "assistant")
        self.assertEqual(third[-3]["content"][0]["tool_use_id"], "t1")
        self.assertEqual(third[-1]["content"][0]["tool_use_id"], "t2")
        # only the plain question and answer go into the rolling history
        self.assertEqual([m["role"] for m in brain.histories["dm:1"]], ["user", "assistant"])
        self.assertIsInstance(brain.histories["dm:1"][0]["content"], str)

    def test_all_parallel_tool_results_in_one_message(self):
        fake = FakeClaude(
            resp("tool_use", tool_use("a", "web_search", {"query": "x"}),
                 tool_use("b", "web_search", {"query": "y"})),
            resp("end_turn", text("done")),
        )
        reply, *_ = self.ask(fake)
        self.assertEqual(reply, "done")
        last_user = fake.calls[1]["messages"][-1]
        self.assertEqual([r["tool_use_id"] for r in last_user["content"]], ["a", "b"])

    def test_tool_rounds_are_capped(self):
        loop = [resp("tool_use", tool_use(f"t{i}", "web_search", {"query": str(i)})) for i in range(10)]
        fake = FakeClaude(*loop)
        tweak = _cfg()

        def capped(c):
            tweak(c)
            c["web"]["maxToolRounds"] = 2
        reply, _, oll, rt, _ = self.ask(fake, capped)
        self.assertEqual(len(fake.calls), 3)                    # 2 rounds + 1 final
        hint = fake.calls[2]["messages"][-1]["content"][-1]
        self.assertEqual(hint["type"], "text")
        self.assertIn("answer now", hint["text"])
        self.assertEqual(reply, "local answer")                 # still no text -> fallback

    def test_no_tools_when_web_off(self):
        fake = FakeClaude(resp("end_turn", text("hi")))

        def off(c):
            _cfg()(c)
            c["web"]["enabled"] = False
        reply, *_ = self.ask(fake, off)
        self.assertEqual(reply, "hi")
        self.assertNotIn("tools", fake.calls[0])
        self.assertNotIn("web_search and fetch_url", fake.calls[0]["system"])

    def test_auto_search_can_be_turned_off(self):
        fake = FakeClaude(resp("end_turn", text("hi")))

        def off(c):
            _cfg()(c)
            c["web"]["autoSearch"] = False
        self.ask(fake, off)
        self.assertNotIn("tools", fake.calls[0])

    def test_no_effort_sent_unless_configured(self):
        fake = FakeClaude(resp("end_turn", text("hi")))

        def no_effort(c):
            _cfg()(c)
            del c["ai"]["claudeEffort"]
        self.ask(fake, no_effort)
        self.assertNotIn("output_config", fake.calls[0])

    def test_refusal_falls_back_to_ollama(self):
        fake = FakeClaude(resp("refusal", details=NS(category="cyber")))
        reply, _, oll, _, out = self.ask(fake)
        self.assertEqual(reply, "local answer")
        oll.assert_called_once()
        self.assertIn("declined", out)

    def test_api_error_falls_back_to_ollama(self):
        fake = FakeClaude()
        fake.create = mock.Mock(side_effect=RuntimeError("overloaded"))
        reply, _, oll, _, _ = self.ask(fake)
        self.assertEqual(reply, "local answer")

    def test_fallback_can_be_turned_off(self):
        fake = FakeClaude(resp("refusal"))
        reply, _, oll, _, _ = self.ask(fake, _cfg(fallbackToOllama=False))
        self.assertIsNone(reply)
        oll.assert_not_called()

    def test_reads_text_blocks_after_thinking(self):
        fake = FakeClaude(resp("end_turn", NS(type="thinking", thinking="", signature="s"),
                               text("answer")))
        reply, *_ = self.ask(fake)
        self.assertEqual(reply, "answer")


class _OllamaBase(_UsageInTemp):
    QUESTION = "steve how do I reset my router?"

    def run_reply(self, chat_side_effect, tweak=None, question=None):
        brain = ai.Brain(_State())
        out = io.StringIO()
        with TempConfig(tweak or _cfg(provider="ollama", model="qwen3.5:4b")), \
                contextlib.redirect_stdout(out), \
                mock.patch.object(ai.Brain, "_ensure_ollama_model"), \
                mock.patch.object(ai.Brain, "_ollama_chat", side_effect=chat_side_effect) as chat, \
                mock.patch("web.run_tool", return_value=("SEARCH RESULTS", False)) as rt, \
                mock.patch("web.augment", return_value=None):
            reply = brain._ask_sync("guild:5", question or self.QUESTION)
        return reply, chat, rt, out.getvalue()


class OllamaTools(_OllamaBase):

    def test_tool_call_loop(self):
        replies = [
            {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "web_search", "arguments": {"query": "newest GPU"}}}]}},
            {"message": {"role": "assistant", "content": "The newest is X."}},
        ]
        reply, chat, rt, _ = self.run_reply(replies)
        self.assertEqual(reply, "The newest is X.")
        rt.assert_called_once_with("web_search", {"query": "newest GPU"})
        first_body = chat.call_args_list[0].args[1]
        self.assertEqual([t["function"]["name"] for t in first_body["tools"]], ["web_search", "fetch_url"])
        second_msgs = chat.call_args_list[1].args[1]["messages"]
        self.assertEqual(second_msgs[-1], {"role": "tool", "tool_name": "web_search",
                                           "content": "SEARCH RESULTS"})

    def test_model_without_tool_support_uses_old_path(self):
        calls = []

        def chat(url, body, timeout):
            calls.append(body)
            if body.get("tools"):
                raise ai._NoToolSupport()
            return {"message": {"role": "assistant", "content": "plain answer"}}
        reply, _, rt, out = self.run_reply(chat)
        self.assertEqual(reply, "plain answer")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("tools", calls[1])
        self.assertIn("no tool support", out)

    def test_string_arguments_are_parsed(self):
        replies = [
            {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "fetch_url", "arguments": '{"url": "https://e.com"}'}}]}},
            {"message": {"role": "assistant", "content": "ok"}},
        ]
        _, _, rt, _ = self.run_reply(replies)
        rt.assert_called_once_with("fetch_url", {"url": "https://e.com"})


DDG_HTML = """
<table>
<tr class="result-sponsored"><td>1.</td><td>
<a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fduckduckgo.com%2Fy.js%3Fad%3D1" class='result-link'>Buy stuff - Shop.com</a>
(Sponsored link - <a href="https://duckduckgo.com/help" rel="nofollow" class="result-link">more info</a>)</td></tr>
<tr class="result-sponsored"><td></td><td class='result-snippet'>An ad snippet</td></tr>
<tr><td>2.</td><td><a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.raspberrypi.com%2Fproducts%2F&amp;rut=abc" class='result-link'>Buy a <b>Raspberry Pi</b></a></td></tr>
<tr><td></td><td class='result-snippet'>From industries large &amp; small</td></tr>
<tr><td>3.</td><td><a rel="nofollow" href="https://example.org/direct" class='result-link'>Direct link</a></td></tr>
<tr><td></td><td class='result-snippet'>Second snippet</td></tr>
</table>
"""


class WebTools(unittest.TestCase):
    def test_parse_ddg_lite_skips_ads_and_decodes_urls(self):
        r = web.parse_ddg_lite(DDG_HTML)
        self.assertEqual(r, [
            {"title": "Buy a Raspberry Pi", "url": "https://www.raspberrypi.com/products/",
             "snippet": "From industries large & small"},
            {"title": "Direct link", "url": "https://example.org/direct", "snippet": "Second snippet"},
        ])

    def test_run_tool_search_formats_results(self):
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("web.search_results", return_value=[
                    {"title": "T", "url": "https://e.com", "snippet": "S"}]):
            out, err = web.run_tool("web_search", {"query": "x"})
        self.assertFalse(err)
        self.assertEqual(out, "1. T\nhttps://e.com\nS")

    def test_run_tool_refuses_private_and_bad_input(self):
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()):
            out, err = web.run_tool("fetch_url", {"url": "http://192.168.10.163:8789/admin/config"})
            self.assertTrue(err)
            self.assertIn("private", out)
            self.assertTrue(web.run_tool("fetch_url", {"url": "file:///etc/passwd"})[1])
            self.assertTrue(web.run_tool("web_search", {})[1])
            self.assertTrue(web.run_tool("rm_rf", {})[1])
            self.assertTrue(web.run_tool("web_search", "not a dict")[1])

    def test_run_tool_never_raises(self):
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("web.search_results", side_effect=OSError("network down")):
            out, err = web.run_tool("web_search", {"query": "x"})
        self.assertTrue(err)
        self.assertIn("network down", out)

    def test_tools_enabled_flags(self):
        with TempConfig():
            self.assertTrue(web.tools_enabled())
        with TempConfig(lambda c: c["web"].update(autoSearch=False)):
            self.assertFalse(web.tools_enabled())
        with TempConfig(lambda c: c["web"].update(enabled=False)):
            self.assertFalse(web.tools_enabled())


if __name__ == "__main__":
    unittest.main()


try:
    import anthropic
    import httpx2
    HAVE_SDK = True
except ImportError:
    HAVE_SDK = False


def _api_error(cls, status, message, body=None, headers=None):
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(message, response=httpx2.Response(status, request=req, headers=headers or {}), body=body)


@unittest.skipUnless(HAVE_SDK, "anthropic SDK not installed")
class SpendGuard(unittest.TestCase):
    """Claude must never cost money once the free credit is gone: billing,
    spend-cap and key errors pause Claude and the local model (with the
    same web tools) answers; a monthly budget stops Claude early."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, fname in (("USAGE_PATH", "claude_usage.json"), ("MEMORY_PATH", "memory.json")):
            p = mock.patch.object(ai, name, Path(self.tmp.name) / fname)
            p.start()
            self.addCleanup(p.stop)
        self.brain = ai.Brain(_State())

    def ask(self, fake, tweak=None):
        out = io.StringIO()
        with TempConfig(tweak or _cfg()), contextlib.redirect_stdout(out), \
                mock.patch.object(ai.Brain, "_claude_client", return_value=fake), \
                mock.patch.object(ai.Brain, "_ollama_reply", return_value="local answer") as oll:
            reply = self.brain._ask_sync("dm:1", "hi")
        return reply, oll, out.getvalue()

    def failing(self, exc):
        fake = FakeClaude()
        fake.create = mock.Mock(side_effect=exc)
        return fake

    def assert_paused_then_skipped(self, exc, min_pause, max_pause=None):
        fake = self.failing(exc)
        reply, oll, out = self.ask(fake)
        self.assertEqual(reply, "local answer")
        self.assertIn("pausing Claude", out)
        import time
        left = self.brain._claude_paused_until - time.monotonic()
        self.assertGreaterEqual(left, min_pause - 5)
        if max_pause:
            self.assertLessEqual(left, max_pause)
        # next message: Claude isn't even called, local model answers with tools
        reply2, oll2, out2 = self.ask(fake)
        self.assertEqual(reply2, "local answer")
        self.assertEqual(fake.create.call_count, 1)
        self.assertTrue(oll2.call_args.args[-1])          # use_tools passed through
        self.assertIn("Claude paused", out2)

    def test_billing_error_pauses_for_hours(self):
        exc = _api_error(anthropic.APIStatusError, 402, "billing problem",
                         {"type": "error", "error": {"type": "billing_error", "message": "x"}})
        self.assert_paused_then_skipped(exc, 360 * 60)

    def test_credit_balance_too_low_pauses(self):
        exc = _api_error(anthropic.BadRequestError, 400,
                         "Your credit balance is too low to access the Anthropic API.")
        self.assert_paused_then_skipped(exc, 360 * 60)

    def test_spend_cap_429_pauses_for_hours(self):
        exc = _api_error(anthropic.RateLimitError, 429, "spend limit",
                         {"type": "error", "error": {"type": "rate_limit_error",
                                                     "details": {"error_code": "enforced_spend_limit_reached"}}})
        self.assert_paused_then_skipped(exc, 360 * 60)

    def test_plain_rate_limit_pauses_briefly(self):
        exc = _api_error(anthropic.RateLimitError, 429, "slow down", headers={"retry-after": "30"})
        self.assert_paused_then_skipped(exc, 30, max_pause=31)

    def test_bad_key_pauses(self):
        exc = _api_error(anthropic.AuthenticationError, 401, "invalid x-api-key")
        self.assert_paused_then_skipped(exc, 360 * 60)

    def test_pause_length_configurable(self):
        exc = _api_error(anthropic.BadRequestError, 400, "Your credit balance is too low")
        self.ask(self.failing(exc), _cfg(claudePauseMinutes=10))
        import time
        self.assertLessEqual(self.brain._claude_paused_until - time.monotonic(), 600)

    def test_overloaded_does_not_pause(self):
        exc = _api_error(anthropic.InternalServerError, 529, "overloaded")
        reply, _, out = self.ask(self.failing(exc))
        self.assertEqual(reply, "local answer")
        self.assertNotIn("pausing", out)
        self.assertEqual(self.brain._claude_paused_until, 0.0)

    def test_paused_claude_falls_back_even_with_fallback_off(self):
        self.brain._pause_claude(600, "out of free credit / billing")
        reply, oll, _ = self.ask(FakeClaude(), _cfg(fallbackToOllama=False))
        self.assertEqual(reply, "local answer")

    def test_spend_is_tracked_and_budget_switches_to_local(self):
        usage = NS(input_tokens=100_000, output_tokens=380_000)         # $0.01 + $0.19
        r = resp("end_turn", text("claude answer"))
        r.usage = usage
        fake = FakeClaude(r)
        reply, _, _ = self.ask(fake, _cfg(claudeMonthlyBudgetUSD=0.25))
        self.assertEqual(reply, "claude answer")
        self.assertAlmostEqual(ai.month_spend(), 0.20, places=6)
        r2 = resp("end_turn", text("claude again"))
        r2.usage = usage
        fake2 = FakeClaude(r2)
        self.assertEqual(self.ask(fake2, _cfg(claudeMonthlyBudgetUSD=0.25))[0], "claude again")
        self.assertAlmostEqual(ai.month_spend(), 0.40, places=6)
        # now over budget: Claude is skipped entirely
        fake3 = FakeClaude()
        reply3, oll, out = self.ask(fake3, _cfg(claudeMonthlyBudgetUSD=0.25))
        self.assertEqual(reply3, "local answer")
        self.assertEqual(fake3.calls, [])
        self.assertIn("budget used up", out)

    def test_budget_hit_mid_research_hands_over_to_local(self):
        r = resp("tool_use", tool_use("t1", "web_search", {"query": "x"}))
        r.usage = NS(input_tokens=100_000, output_tokens=600_000)      # $0.01 + $0.30
        fake = FakeClaude(r)
        with mock.patch("web.run_tool", return_value=("R", False)):
            reply, oll, _ = self.ask(fake, _cfg(claudeMonthlyBudgetUSD=0.25))
        self.assertEqual(reply, "local answer")
        self.assertEqual(len(fake.calls), 1)                            # no further paid call

    def test_last_month_spend_does_not_count(self):
        import json
        ai.USAGE_PATH.write_text(json.dumps({"month": "1999-01", "usd": 99.0}))
        self.assertEqual(ai.month_spend(), 0.0)

    def test_request_cost(self):
        self.assertAlmostEqual(ai.request_cost("claude-haiku-5-5",
                               NS(input_tokens=100_000, output_tokens=1_000_000)), 0.51)
        self.assertAlmostEqual(ai.request_cost("claude-haiku-5-5",                    # cache read/write
                               NS(input_tokens=0, output_tokens=0, cache_read_input_tokens=50_000,
                                  cache_creation_input_tokens=40_000)), 0.0005 + 0.005)
        self.assertAlmostEqual(ai.request_cost("claude-haiku-5-5",                    # >100K prompt
                               NS(input_tokens=200_000, output_tokens=0)), 0.10)
        self.assertAlmostEqual(ai.request_cost("claude-haiku-4-5-20251001",
                               NS(input_tokens=1_000_000, output_tokens=0)), 1.00)
        self.assertAlmostEqual(ai.request_cost("claude-new-model",                     # unknown = priciest
                               NS(input_tokens=1_000_000, output_tokens=0)), 10.00)
        self.assertEqual(ai.request_cost("claude-haiku-5-5", None), 0.0)


class OllamaNudge(_OllamaBase):
    def test_promise_without_tool_call_gets_nudged(self):
        replies = [
            {"message": {"role": "assistant", "content": "I can help with that, let me check."}},
            {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "web_search", "arguments": {"query": "newest GPU"}}}]}},
            {"message": {"role": "assistant", "content": "It's X."}},
        ]
        reply, chat, rt, out = self.run_reply(replies)
        self.assertEqual(reply, "It's X.")
        rt.assert_called_once()
        self.assertIn("nudging", out)
        sent = [m.get("content") for m in chat.call_args_list[-1].args[1]["messages"]]
        self.assertIn(ai.NUDGE, sent)
        self.assertEqual(sent.count(ai.NUDGE), 1)

    def test_offers_and_no_access_claims_get_nudged(self):
        for text in ("Would you like me to search for the latest price for you?",
                     "I don't have direct access to real-time prices, but try Amazon.",
                     "Do you want me to look that up?"):
            self.assertTrue(ai.PROMISE_RE.search(text), text)

    def test_nudges_only_once(self):
        replies = [{"message": {"role": "assistant", "content": "Let me search for that."}}] * 2
        reply, chat, rt, _ = self.run_reply(replies)
        self.assertEqual(reply, "Let me search for that.")
        self.assertEqual(chat.call_count, 2)

    def test_normal_answer_not_nudged(self):
        for text in ("Paris is the capital of France.", "Let me explain: lists are mutable.",
                     "Check your cable first."):
            reply, chat, _, _ = self.run_reply([{"message": {"role": "assistant", "content": text}}])
            self.assertEqual(reply, text)
            self.assertEqual(chat.call_count, 1, text)


class LocalPreSearch(_OllamaBase):
    def test_fresh_question_is_searched_first(self):
        reply, chat, rt, _ = self.run_reply(
            [{"message": {"role": "assistant", "content": "Python 3.15.2 (python.org)."}}],
            question="[Sam says in Discord chat]: what's the latest Python version?")
        rt.assert_called_once_with("web_search", {"query": "what's the latest Python version?"})
        user_msg = chat.call_args_list[0].args[1]["messages"][-1]["content"]
        self.assertIn("SEARCH RESULTS", user_msg)
        self.assertEqual(reply, "Python 3.15.2 (python.org).")

    def test_plain_question_not_presearched(self):
        brain = ai.Brain(_State())
        with TempConfig(_cfg(provider="ollama")), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(ai.Brain, "_ensure_ollama_model"), \
                mock.patch.object(ai.Brain, "_ollama_chat",
                                  return_value={"message": {"content": "2007."}}), \
                mock.patch("web.run_tool") as rt:
            self.assertEqual(brain._ask_sync("dm:1", "[Sam says]: what year was the first iPhone?"), "2007.")
        rt.assert_not_called()

    def test_presearch_can_be_turned_off(self):
        def off(c):
            _cfg(provider="ollama", model="qwen3.5:4b")(c)
            c["web"]["localPreSearch"] = False
        _, _, rt, _ = self.run_reply([{"message": {"role": "assistant", "content": "x"}}], off,
                                     question="what's the latest Python version?")
        rt.assert_not_called()

    def test_stale_knowledge_answer_gets_nudged(self):
        self.assertTrue(ai.PROMISE_RE.search("The latest version as of my last update is 3.10.0."))
        self.assertTrue(ai.PROMISE_RE.search("Based on my knowledge cutoff, it's X."))


class StripOffers(unittest.TestCase):
    def test_trailing_offers_removed(self):
        cases = {
            "Hello Sam. How can I assist you today?": "Hello Sam.",
            "You're welcome, Sam. If you need anything else, feel free to ask.": "You're welcome, Sam.",
            "16GB is enough for most games. Let me know if you have any other questions!": "16GB is enough for most games.",
            "not much, just chillin. got any news? want me to roast someone?": "not much, just chillin. got any news?",
            "Use a switch for LAN ports. Hope this helps! Anything else?": "Use a switch for LAN ports.",
            "Reseat the RAM.\nIs there anything else I can help with?": "Reseat the RAM.",
            "Python 3.15 is current. Would you like me to search for release notes?": "Python 3.15 is current.",
        }
        for before, after in cases.items():
            self.assertEqual(ai.strip_offers(before), after, before)

    def test_real_content_kept(self):
        for text in ("How can I reset my router? Hold the reset button for 10 seconds.",
                     "Let me know what you think of tacos first. Tacos win.",
                     "Feel free to ask.",                      # nothing else left: kept as is
                     "Do you want the 8GB or 16GB model? The 16GB one is worth it.",
                     "def f():\n    return 1"):
            self.assertEqual(ai.strip_offers(text), text.strip(), text)
