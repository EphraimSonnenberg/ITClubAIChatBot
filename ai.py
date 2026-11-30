"""AI brain: Ollama or Claude, with per-conversation rolling history.

Both providers can use web tools on their own (web_search / fetch_url from
web.py) when web access is on: the model decides when it needs to look
something up, reads pages, and answers from what it found. Claude goes
through the official Anthropic SDK; if a Claude request fails or is
declined, Steve falls back to the local Ollama model (ai.fallbackToOllama,
default on) - with the same web tools - instead of going silent.

Spend guard (so Claude never costs real money once free credit is gone):
- out of credit / billing error (402, "credit balance is too low"), the
  account's spend cap (429 enforced_spend_limit_reached), or a bad key
  (401/403): Claude is paused for ai.claudePauseMinutes (default 360) and
  every reply goes to the local model meanwhile
- rate limited (429): paused for the retry-after time (60 s if none)
- ai.claudeMonthlyBudgetUSD (optional): Steve adds up what each Claude
  reply costs (from the API's token counts) in claude_usage.json and stops
  using Claude for the rest of the month once that much is spent
"""

import asyncio
import json
import re
import threading
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime

from state import BASE, load_config

DEFAULT_CLAUDE_MODEL = "claude-haiku-4-5-20251001"
USAGE_PATH = BASE / "claude_usage.json"
_usage_lock = threading.Lock()
# USD per million tokens (input, output) for prompts up to 100K tokens; used
# only for the local monthly budget. Unknown models count at the highest
# price so a budget can't be overrun by a model missing from this list.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4": (5.00, 25.00),
}
LONG_PROMPT_PRICES = {"claude-haiku-5-5": (0.50, 2.50)}     # prompts over 100K tokens
UNKNOWN_PRICE = (10.00, 50.00)


def _price(model, prompt_tokens):
    for prefix in sorted(PRICES, key=len, reverse=True):
        if model.startswith(prefix):
            if prompt_tokens > 100_000 and prefix in LONG_PROMPT_PRICES:
                return LONG_PROMPT_PRICES[prefix]
            return PRICES[prefix]
    return UNKNOWN_PRICE


def request_cost(model, usage):
    """USD for one response's usage (cache writes 1.25x, cache reads 0.1x)."""
    g = lambda name: int(getattr(usage, name, 0) or 0)      # noqa: E731
    inp, out = g("input_tokens"), g("output_tokens")
    cw, cr = g("cache_creation_input_tokens"), g("cache_read_input_tokens")
    pin, pout = _price(model, inp + cw + cr)
    return (inp * pin + cw * pin * 1.25 + cr * pin * 0.1 + out * pout) / 1_000_000


def _month():
    return datetime.now().strftime("%Y-%m")


def month_spend():
    """This month's tracked Claude spend in USD."""
    try:
        data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return 0.0
    return float(data.get("usd", 0.0)) if data.get("month") == _month() else 0.0


def add_spend(usd):
    with _usage_lock:
        try:
            data = json.loads(USAGE_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if data.get("month") != _month():
            data = {"month": _month(), "usd": 0.0, "requests": 0}
        data["usd"] = round(float(data.get("usd", 0.0)) + usd, 6)
        data["requests"] = int(data.get("requests", 0)) + 1
        try:
            USAGE_PATH.write_text(json.dumps(data), encoding="utf-8")
        except OSError as e:
            print(f"[ai] couldn't save claude_usage.json: {e}")
        return data["usd"]
MAX_TOOL_ROUNDS = 5          # web tool round-trips per reply (web.maxToolRounds)
# small local models sometimes promise to look something up instead of
# calling the tool - spot that and tell them to actually call it
PROMISE_RE = re.compile(
    r"\b(let me|i'?ll|i will|i'?m going to|give me a (sec|second|moment)"
    r"|(would|do) you (like|want) me to|shall i|should i)\b[^.!?\n]{0,40}"
    r"\b(check|search|look|find|google|browse|research|verify)"
    r"|\b(don'?t|do not) have (direct |live |real-time |current )*access to "
    r"(the internet|real-time|live|current|up-to-date)"
    r"|\bas of my (last|latest|most recent) (update|training|knowledge)"
    r"|\bmy (knowledge|training)( data)? (cutoff|cut-off)", re.I)
# questions that are almost always about current facts: for the small local
# model, search first and hand it the results instead of trusting it to
FRESH_RE = re.compile(
    r"\b(latest|newest|current(ly)?|right now|today|tonight|this (week|month|year)|recent(ly)?"
    r"|price|cost|how much|news|release[ds]?|version|update[ds]?|score|weather|stock"
    r"|who (won|is the)|when (is|does|will)|20[2-3]\d)\b", re.I)
NUDGE = ("You said you'd look it up but didn't call a tool. Call web_search (or fetch_url) "
         "now, or answer directly if you already know.")
TOOL_NOTE = (
    "\n\nYou can use the web_search and fetch_url tools yourself. Use them whenever an "
    "answer depends on current or specific facts you're not sure of (prices, releases, "
    "versions, news, docs, error messages) or when someone shares a link - don't guess. "
    "Search, open the best result if the snippet isn't enough, then answer briefly and "
    "mention where the information came from. Don't use them for things you already know "
    "well or for casual chat.")

HISTORY_PATH = BASE / "chat_history.jsonl"
_log_lock = threading.Lock()


def log_chat(key, source, user, msg, reply):
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "key": key, "source": source, "user": user, "msg": msg, "reply": reply,
    }
    try:
        with _log_lock:
            with open(HISTORY_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[ai] chat log error: {e}")


class Brain:
    """Holds one rolling message history per conversation key
    (e.g. "dm:1234", "guild:5678", "voice:9012")."""

    def __init__(self, state):
        self.state = state
        self.histories = {}
        self._pulled_models = set()   # ollama model names confirmed present this run
        self._claude_paused_until = 0.0
        self._claude_pause_reason = ""

    def _history(self, key, maxlen):
        h = self.histories.get(key)
        if h is None or h.maxlen != maxlen:
            h = deque(h or [], maxlen=maxlen)
            self.histories[key] = h
        return h

    def reset(self, scope=None):
        """Clear conversation memory. scope=None wipes everything; otherwise
        clears keys matching the scope prefix (e.g. "dm" -> all "dm:*" chats,
        "voice" -> all voice-call contexts). Returns how many were cleared."""
        if scope is None:
            n = len(self.histories)
            self.histories.clear()
            return n
        keys = [k for k in self.histories
                if k == scope or k.startswith(scope + ":")]
        for k in keys:
            del self.histories[k]
        return len(keys)

    async def ask(self, key, prompt, source="", user=""):
        """Query the AI. Returns the reply text, or None on failure. Every
        attempt is logged (even failures) so chat_history.jsonl is a
        complete record, tagged with the conversation key (e.g. "guild:123",
        "dm:456") so the admin UI can show which channel/DM it came from."""
        reply = await asyncio.to_thread(self._ask_sync, key, prompt)
        log_chat(key, source, user, prompt, reply or "(no reply - AI unreachable)")
        return reply

    def _ask_sync(self, key, prompt):
        cfg = load_config()
        ai_cfg = cfg.get("ai", {})
        system_prompt = self.state.system_prompt(cfg)

        # the always-respond channel gets its own (funnier) personality,
        # regardless of the casual/meeting mode toggle - everywhere else
        # stays on the serious, web-search-leaning default prompt
        dcfg = cfg.get("discord", {})
        always_id = str(dcfg.get("alwaysRespondChannelId", "") or "").strip()
        if always_id and key == f"guild:{always_id}":
            fun_prompt = (dcfg.get("alwaysRespondSystemPrompt") or "").strip()
            if fun_prompt:
                system_prompt = fun_prompt

        history = self._history(key, int(ai_cfg.get("historyLength", 20)))
        system_prompt = f"{system_prompt}\n\nToday's date is {datetime.now():%A, %B %d, %Y}."

        from web import tools_enabled
        use_tools = tools_enabled()
        provider = ai_cfg.get("provider", "ollama")
        reply = None
        if provider == "claude":
            skip = self._claude_skip_reason(ai_cfg)
            if skip:
                print(f"[ai] using the local model: {skip}")
            else:
                try:
                    reply = self._claude(ai_cfg, system_prompt + (TOOL_NOTE if use_tools else ""),
                                         list(history) + [{"role": "user", "content": prompt}],
                                         use_tools)
                except Exception as e:
                    self._note_claude_error(ai_cfg, e)
            if reply is None and (skip or ai_cfg.get("fallbackToOllama", True)):
                if not skip:
                    print("[ai] no Claude reply - falling back to the local Ollama model")
                provider = "ollama"
        if provider != "claude":
            try:
                reply = self._ollama_reply(ai_cfg, system_prompt, history, prompt, use_tools)
            except Exception as e:
                print(f"[ai] ollama error: {e}")
                return None
        if not reply:
            return None
        # strip "[... says]:" prefixes the model sometimes echoes back
        reply = re.sub(r"^\[.*?\]:\s*", "", reply.strip()).strip()
        history.append({"role": "user", "content": prompt})
        history.append({"role": "assistant", "content": reply})
        return reply

    # ---------------- Claude ----------------

    def _claude_skip_reason(self, ai_cfg):
        """Why Claude shouldn't be called right now (paused after a billing /
        rate-limit error, or the monthly budget is used up), or ''."""
        import time
        if time.monotonic() < self._claude_paused_until:
            left = int(self._claude_paused_until - time.monotonic())
            return f"Claude paused ({self._claude_pause_reason}, {left // 60}m{left % 60:02d}s left)"
        budget = ai_cfg.get("claudeMonthlyBudgetUSD")
        if budget is not None:
            spent = month_spend()
            if spent >= float(budget):
                return (f"Claude monthly budget used up (${spent:.4f} of ${float(budget):.2f} "
                        "this month)")
        return ""

    def _pause_claude(self, seconds, reason):
        import time
        self._claude_paused_until = time.monotonic() + seconds
        self._claude_pause_reason = reason
        print(f"[ai] pausing Claude for {seconds // 60}m{seconds % 60:02d}s: {reason} - "
              "replies use the local model meanwhile")

    def _note_claude_error(self, ai_cfg, e):
        """Classify a Claude failure. Anything that means 'you'd have to pay'
        (no credit left, billing problem, the account's spend cap) or a bad
        key pauses Claude for a long time; rate limits pause it briefly;
        anything else (overloaded, network) only affects this one reply."""
        long_pause = int(float(ai_cfg.get("claudePauseMinutes", 360)) * 60)
        try:
            import anthropic
        except ImportError:
            print(f"[ai] claude error: {e}")
            return
        msg = str(getattr(e, "message", "") or e)
        if isinstance(e, anthropic.RateLimitError):
            body = getattr(e, "body", None) or {}
            details = (body.get("error", {}) if isinstance(body, dict) else {}).get("details") or {}
            retry_after = e.response.headers.get("retry-after") if getattr(e, "response", None) else None
            if (isinstance(details, dict) and details.get("error_code") == "enforced_spend_limit_reached") \
                    or "spend limit" in msg.lower() or not retry_after:
                self._pause_claude(long_pause, "spend limit reached")
            else:
                try:
                    wait = max(5, min(int(float(retry_after)), 3600))
                except ValueError:
                    wait = 60
                self._pause_claude(wait, "rate limited")
        elif isinstance(e, anthropic.APIStatusError) and (
                e.status_code == 402 or getattr(e, "type", "") == "billing_error"
                or "credit balance" in msg.lower() or "billing" in msg.lower()):
            self._pause_claude(long_pause, "out of free credit / billing")
        elif isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            self._pause_claude(long_pause, f"API key rejected ({e.status_code})")
        else:
            print(f"[ai] claude error: {e}")

    def _claude_client(self, api_key, timeout):
        import anthropic
        cached = getattr(self, "_anthropic", None)
        if cached and cached[0] == (api_key, timeout):
            return cached[1]
        # one retry only: a rate-limited or out-of-credit reply should drop
        # to the local model quickly instead of making people wait
        client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=1)
        self._anthropic = ((api_key, timeout), client)
        return client

    def _claude(self, ai_cfg, system_prompt, messages, use_tools=False):
        """One Claude reply, running web tool calls in a loop. Returns the
        reply text, or None if there's no usable answer (no key, API error,
        a declined request) so the caller can fall back."""
        api_key = ai_cfg.get("claudeApiKey", "").strip()
        if not api_key:
            print("[ai] Claude selected but claudeApiKey is empty")
            return None
        from web import TOOL_SPECS, run_tool
        client = self._claude_client(api_key, int(ai_cfg.get("ollamaTimeout", 120)))
        budget = ai_cfg.get("claudeMonthlyBudgetUSD")
        params = {
            "model": ai_cfg.get("claudeModel") or DEFAULT_CLAUDE_MODEL,
            "max_tokens": int(ai_cfg.get("claudeMaxTokens", 8000)),
            "system": system_prompt,
        }
        effort = str(ai_cfg.get("claudeEffort", "") or "").strip()
        if effort:
            params["output_config"] = {"effort": effort}
        if use_tools:
            params["tools"] = TOOL_SPECS
        msgs = list(messages)
        max_rounds = int(load_config().get("web", {}).get("maxToolRounds", MAX_TOOL_ROUNDS))
        response = None
        for round_no in range(max_rounds + 1):
            response = client.messages.create(messages=msgs, **params)
            spent = add_spend(request_cost(params["model"], getattr(response, "usage", None)))
            if budget is not None and spent >= float(budget):
                print(f"[ai] Claude monthly budget reached (${spent:.4f} of "
                      f"${float(budget):.2f}) - the local model takes over until next month")
                if response.stop_reason in ("tool_use", "pause_turn"):
                    return None         # no more paid calls; the local model answers
            if response.stop_reason == "refusal":
                category = getattr(getattr(response, "stop_details", None), "category", None)
                print(f"[ai] Claude declined this one (category: {category})")
                return None
            if response.stop_reason == "pause_turn":
                msgs.append({"role": "assistant", "content": response.content})
                continue
            if response.stop_reason != "tool_use":
                break
            # run every tool call in this turn, send all results back at once
            msgs.append({"role": "assistant", "content": response.content})
            results = []
            for block in response.content:
                if block.type == "tool_use":
                    text, is_error = run_tool(block.name, block.input)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": text, "is_error": is_error})
            if round_no == max_rounds - 1:
                results.append({"type": "text", "text": "That's enough research - answer now "
                                "with what you have, without more tool calls."})
            msgs.append({"role": "user", "content": results})
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        if response.stop_reason == "max_tokens":
            print("[ai] Claude hit claudeMaxTokens - reply may be cut short")
        return text or None

    def _ensure_ollama_model(self, base_url, model):
        """Make sure `model` is pulled locally before we try to chat with it -
        switching ai.model (e.g. via the admin UI) just works without a
        manual `ollama pull` first. Checked once per model per run."""
        if model in self._pulled_models:
            return
        try:
            req = urllib.request.Request(base_url + "/api/tags")
            with urllib.request.urlopen(req, timeout=10) as resp:
                installed = {m.get("name") for m in json.loads(resp.read()).get("models", [])}
            if model in installed:
                self._pulled_models.add(model)
                return
        except Exception as e:
            print(f"[ai] couldn't list installed ollama models: {e}")
            return   # don't block the chat on a failed check

        print(f"[ai] model '{model}' isn't pulled yet - downloading via Ollama "
              "(this can take a while the first time)...")
        try:
            body = json.dumps({"name": model, "stream": True}).encode()
            req = urllib.request.Request(base_url + "/api/pull", data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            last_pct = -1
            with urllib.request.urlopen(req, timeout=1800) as resp:
                for line in resp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                    except Exception:
                        continue
                    total, done = evt.get("total"), evt.get("completed")
                    if total and done:
                        pct = int(done / total * 100)
                        if pct >= last_pct + 10:
                            print(f"[ai] pulling {model}: {pct}%")
                            last_pct = pct
                    if evt.get("error"):
                        print(f"[ai] pull error for '{model}': {evt['error']}")
                        return
            print(f"[ai] model '{model}' pulled and ready")
            self._pulled_models.add(model)
        except Exception as e:
            print(f"[ai] failed to pull model '{model}': {e}")

    # ---------------- Ollama ----------------

    def _ollama_reply(self, ai_cfg, system_prompt, history, prompt, use_tools):
        """Local model reply. With web tools on, the model gets them as
        Ollama tools; a model that doesn't support tools falls back to the
        old way (the prompt is augmented with a fetched page / search
        results when it pastes a link or says "look up X")."""
        messages = list(history) + [{"role": "user", "content": prompt}]
        if use_tools:
            question = re.sub(r"^\[[^\]]*\]:\s*", "", prompt).strip()
            if (load_config().get("web", {}).get("localPreSearch", True)
                    and FRESH_RE.search(question)):
                from web import run_tool
                found, err = run_tool("web_search", {"query": question[:200]})
                if not err:
                    messages[-1] = {"role": "user", "content": (
                        f"{prompt}\n\n[Web search results for this question - use them, they're "
                        f"newer than your training data; cite the source]:\n{found}")}
            try:
                return self._ollama(ai_cfg, system_prompt + TOOL_NOTE, messages, tools=True)
            except _NoToolSupport:
                print(f"[ai] ollama model '{ai_cfg.get('model')}' has no tool support - "
                      "using keyword-triggered web lookups instead")
        full_prompt = prompt
        try:
            from web import augment
            extra = augment(prompt)
            if extra:
                full_prompt = (f"{prompt}\n\n{extra}\n"
                               "[Answer naturally using this - keep it short.]")
        except Exception as e:
            print(f"[web] augment error: {e}")
        # only the original prompt is kept in history (see _ask_sync)
        return self._ollama(ai_cfg, system_prompt,
                            list(history) + [{"role": "user", "content": full_prompt}])

    def _ollama_chat(self, url, body, timeout):
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            if body.get("tools") and "does not support tools" in detail:
                raise _NoToolSupport() from e
            raise RuntimeError(f"HTTP {e.code}: {detail[:200]}") from e

    def _ollama(self, ai_cfg, system_prompt, messages, tools=False):
        base_url = ai_cfg.get("ollamaUrl", "http://localhost:11434").rstrip("/")
        model = ai_cfg.get("model", "llama3.2:latest")
        self._ensure_ollama_model(base_url, model)
        url = base_url + "/api/chat"
        timeout = int(ai_cfg.get("ollamaTimeout", 120))
        msgs = [{"role": "system", "content": system_prompt}] + list(messages)
        body = {
            "model": model,
            "stream": False,
            "keep_alive": "60m",                  # keep the model loaded between replies
            "options": {
                "num_predict": int(ai_cfg.get("maxReplyTokens", 700)),   # room for real answers/code
                "num_ctx": int(ai_cfg.get("numCtx", 4096)),              # more context = remembers more
            },
        }
        if "think" in ai_cfg:                     # thinking models (qwen3.x): true/false
            body["think"] = bool(ai_cfg["think"])
        if not tools:
            return self._ollama_chat(url, dict(body, messages=msgs), timeout)["message"]["content"]

        from web import TOOL_SPECS, run_tool
        body["tools"] = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
            for t in TOOL_SPECS]
        max_rounds = int(load_config().get("web", {}).get("maxToolRounds", MAX_TOOL_ROUNDS))
        nudged = False
        for _ in range(max_rounds + 1):
            msg = self._ollama_chat(url, dict(body, messages=msgs), timeout)["message"]
            calls = msg.get("tool_calls") or []
            if not calls:
                content = msg.get("content", "")
                if not nudged and PROMISE_RE.search(content or ""):
                    nudged = True
                    print("[ai] local model promised to check without calling a tool - nudging it")
                    msgs.append({"role": "assistant", "content": content})
                    msgs.append({"role": "user", "content": NUDGE})
                    continue
                return content
            msgs.append(msg)
            for call in calls:
                fn = call.get("function", {})
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                text, _ = run_tool(fn.get("name", ""), args)
                msgs.append({"role": "tool", "tool_name": fn.get("name", ""), "content": text})
        # out of rounds: one last call without tools so it has to answer
        body.pop("tools")
        msgs.append({"role": "user", "content": "That's enough research - answer now with what you have."})
        return self._ollama_chat(url, dict(body, messages=msgs), timeout)["message"]["content"]


class _NoToolSupport(Exception):
    """The Ollama model rejected the tools parameter."""
