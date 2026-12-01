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
import os
import re
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime

from myinstants import PREFIX as MYINSTANTS   # in a sounds list: any MyInstants sound
from state import BASE, channel_ids, key_parts, load_config, server_prompt

DEFAULT_CLAUDE_MODEL = "claude-haiku-4-5-20251001"
MEMORY_PATH = BASE / "memory.json"
SUMMARY_PROMPT = (
    "You keep the long-term memory of Steve, a Discord bot, for ONE conversation. Merge the "
    "earlier memory notes and the new messages into updated notes of at most {words} words. "
    "Keep: who's who (names), what people said about themselves, preferences, running jokes, "
    "ongoing projects and questions, and what was decided or answered. Drop greetings and "
    "filler. Write plain, dense notes with no preamble.")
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
# "anything else?"-style endings: Steve is a chat member, not a help desk
OFFER_RE = re.compile(
    r"^(?:\W*)(?:"
    r"(?:please |just )?(?:let me know|feel free|don'?t hesitate)\b"
    r"|(?:so,? )?(?:how|what) (?:else )?can i (?:help|assist|do for you)"
    r"|(?:is there )?anything else\b"
    r"|(?:do you |would you |if you )?(?:need|want|have) (?:anything|any(?: other| more)? (?:help|questions?))"
    r"|if you (?:need|want|have) (?:anything|any(?:thing)? (?:else|more|other))"
    r"|(?:would you like|do you want|want) me to\b"
    r"|(?:i )?hope (?:this|that) helps"
    r"|happy to help"
    r"|(?:i'?m )?here (?:to help|if you need)"
    r")", re.I)
_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]*")


def strip_offers(reply):
    """Drop trailing sentences that only offer more help ("Let me know if you
    need anything else.", "Want me to look that up?"). Cuts the original text,
    so code and line breaks before the cut are untouched; keeps the reply as
    is if nothing else would be left."""
    text = reply.strip()
    spans = [m for m in _SENTENCE_RE.finditer(text) if m.group().strip()]
    cut = None
    for m in reversed(spans[1:]):
        if OFFER_RE.match(m.group().strip()):
            cut = m.start()
        else:
            break
    return text[:cut].rstrip() if cut is not None else text


NUDGE = ("You said you'd look it up but didn't call a tool. Call web_search (or fetch_url) "
         "now, or answer directly if you already know.")
TOOL_NOTE = (
    "\n\nYou can use the web_search and fetch_url tools yourself. Use them whenever an "
    "answer depends on current or specific facts you're not sure of (prices, releases, "
    "versions, news, docs, error messages) or when someone shares a link - don't guess. "
    "Search, open the best result if the snippet isn't enough, then answer briefly and "
    "mention where the information came from. Don't use them for things you already know "
    "well or for casual chat.")

# soundboard: while Steve is in a voice channel the AI may end a reply with
# [sound: NAME] to play a Discord soundboard sound; the tag never reaches
# chat, TTS or memory
SOUND_TAG_RE = re.compile(r"\s*\[\s*sound\s*:\s*([^\]\n]{1,80}?)\s*\]", re.I)


SOUND_MARK = "\ue000"   # private-use char: holds the tag's spot while the reply is cleaned up


class Reply(str):
    """A reply's text, plus the soundboard sound the AI picked (or None) and
    where in the text it goes (`sound_at`: a character index - Steve speaks
    up to there, plays the sound, then says the rest; None = after it all)."""
    sound = None
    sound_at = None


def mark_sound_tag(reply):
    """Take the [sound: NAME] tags out of a reply. Returns (text, the first
    sound's name or None). A first tag in the middle of the text is left as
    SOUND_MARK so its spot survives the clean-up; one at the very end isn't
    marked (the sound simply plays after the reply). Later tags are dropped."""
    m = SOUND_TAG_RE.search(reply)
    if not m:
        return reply, None
    rest = SOUND_TAG_RE.sub("", reply[m.end():])
    if not rest.strip():
        return reply[:m.start()], m.group(1)
    return reply[:m.start()] + SOUND_MARK + " " + rest.lstrip(), m.group(1)


def unmark_sound(text):
    """Remove SOUND_MARK from cleaned-up text. Returns (stripped text, the
    mark's index in it or None if there was none)."""
    i = text.find(SOUND_MARK)
    clean = text.replace(SOUND_MARK, "").strip()
    if i < 0:
        return clean, None
    at = len(text[:i].strip())     # only one mark is ever placed
    return clean, (None if at >= len(clean) else at)


def sound_note(names):
    """System-prompt note listing the soundboard sounds the AI may play. A
    MYINSTANTS entry in `names` also offers any sound on MyInstants."""
    board = [n for n in names if n != MYINSTANTS]
    how = []
    if board:
        how.append("write [sound: NAME] where it should play, using a name exactly as written "
                   "in this list: " + ", ".join(board) + ".")
    if MYINSTANTS in names:
        how.append(("You can also play any sound from MyInstants with [sound: myinstants: SEARCH WORDS]"
                    if board else
                    "write [sound: myinstants: SEARCH WORDS] to play any sound from MyInstants")
                   + ", e.g. [sound: myinstants: vine boom] or [sound: myinstants: sad violin] - "
                   "short, well-known meme sound names work best.")
    return ("\n\nYou're connected to a Discord voice channel and can play ONE soundboard sound "
            "with your reply when it really fits the moment - a joke landing, good news, a fail, "
            "a celebration, a dramatic reveal. Most replies should have no sound; don't play one "
            "just because you can. To play one, " + " ".join(how) + " Usually the tag goes at the "
            "very end of your reply (after the punchline); put it earlier only when the timing "
            "matters, e.g. a drumroll right before a reveal. Never mention the tag or the "
            "soundboard itself.")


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
    """One memory per conversation key - "guild:<server>:<channel>",
    "voice:<server>", "dm:<user>", "gui" - so nothing said in one server (or
    channel, or DM) ever reaches another.

    Each memory is the last ai.historyLength messages word for word plus a
    running summary of everything before them: when the history grows past
    the limit, the older half is folded into the summary (ai.summarizeHistory,
    default on; the summary stays under ai.summaryWords words). So memory
    keeps building forever while every prompt stays the same small size.
    Memories are saved in memory.json (ai.persistMemory, default on) and
    survive restarts."""

    def __init__(self, state):
        self.state = state
        self.histories = {}               # key -> [{"role", "content"}, ...]
        self.summaries = {}               # key -> running summary text
        self._mem_lock = threading.RLock()
        self._compacting = set()
        self.compact_in_background = True  # tests run it inline
        self._pulled_models = set()   # ollama model names confirmed present this run
        self._claude_paused_until = 0.0
        self._claude_pause_reason = ""
        self._load_memory()

    # ---------------- memory ----------------

    @staticmethod
    def _persist():
        try:
            return bool(load_config().get("ai", {}).get("persistMemory", True))
        except Exception:
            return True

    def _load_memory(self):
        if not self._persist():
            return
        try:
            data = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as e:
            print(f"[ai] couldn't read memory.json ({e}) - starting with empty memory")
            return
        for key, conv in (data.get("conversations") or {}).items():
            msgs = [m for m in conv.get("messages", [])
                    if isinstance(m, dict) and m.get("role") in ("user", "assistant")
                    and isinstance(m.get("content"), str)]
            if msgs:
                self.histories[key] = msgs
            if conv.get("summary"):
                self.summaries[key] = str(conv["summary"])
        print(f"[ai] loaded memory for {len(set(self.histories) | set(self.summaries))} conversation(s)")

    def _save_memory(self):
        if not self._persist():
            return
        with self._mem_lock:
            keys = set(self.histories) | set(self.summaries)
            data = {"version": 1, "conversations": {
                k: {"summary": self.summaries.get(k, ""), "messages": self.histories.get(k, [])}
                for k in sorted(keys)}}
            try:
                fd, tmp = tempfile.mkstemp(prefix=".memory.", suffix=".tmp", dir=str(MEMORY_PATH.parent))
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, MEMORY_PATH)       # mkstemp file is mode 600
            except OSError as e:
                print(f"[ai] couldn't save memory.json: {e}")

    def reset(self, scope=None):
        """Clear conversation memory (recent messages and summary).
        scope=None wipes everything; otherwise clears keys matching the scope
        prefix (e.g. "dm" -> all DMs, "guild:<server>" -> that server's
        channels, "voice:<server>" -> its voice call). Returns how many
        conversations were cleared."""
        with self._mem_lock:
            keys = set(self.histories) | set(self.summaries)
            if scope is not None:
                keys = {k for k in keys if k == scope or k.startswith(scope + ":")}
            for k in keys:
                self.histories.pop(k, None)
                self.summaries.pop(k, None)
            self._save_memory()
        return len(keys)

    def _remember(self, key, prompt, reply, ai_cfg):
        with self._mem_lock:
            h = self.histories.setdefault(key, [])
            h.append({"role": "user", "content": prompt})
            h.append({"role": "assistant", "content": reply})
            limit = max(4, int(ai_cfg.get("historyLength", 20)))
            if not ai_cfg.get("summarizeHistory", True):
                del h[:max(0, len(h) - limit)]
                self._save_memory()
                return
            self._save_memory()
            if len(h) <= limit or key in self._compacting:
                return
            keep = (limit // 2) // 2 * 2 or 2          # an even number: whole exchanges
            dropped = h[:len(h) - keep]
            self._compacting.add(key)
        if self.compact_in_background:
            threading.Thread(target=self._compact, args=(key, dropped, ai_cfg), daemon=True).start()
        else:
            self._compact(key, dropped, ai_cfg)

    def _compact(self, key, dropped, ai_cfg):
        """Fold `dropped` (the oldest messages) into the key's summary, then
        remove them from the history."""
        limit = max(4, int(ai_cfg.get("historyLength", 20)))
        try:
            new = self._summarize(self.summaries.get(key, ""), dropped, ai_cfg)
            with self._mem_lock:
                h = self.histories.get(key, [])
                still_there = h[:len(dropped)] == dropped    # not reset meanwhile
                if new and still_there:
                    self.summaries[key] = new
                    del h[:len(dropped)]
                    print(f"[ai] summarized {len(dropped)} older messages of {key}")
                elif len(h) > 3 * limit:
                    del h[:len(h) - limit]                  # summarizing keeps failing: cap it
                self._save_memory()
        except Exception as e:
            print(f"[ai] summary of {key} failed: {e}")
        finally:
            with self._mem_lock:
                self._compacting.discard(key)

    def _summarize(self, old_summary, messages, ai_cfg):
        """New summary text, or None. Uses Claude (cheap, low effort) when it's
        usable, otherwise the local model - never anything that would cost
        money past the spend guard."""
        words = int(ai_cfg.get("summaryWords", 250))
        system = SUMMARY_PROMPT.format(words=words)
        convo = "\n".join(f"{m['role']}: {m['content'][:1500]}" for m in messages)
        user = (f"Earlier memory notes:\n{old_summary or '(none yet)'}\n\n"
                f"New messages:\n{convo}\n\nWrite the updated memory notes.")
        text = None
        if ai_cfg.get("provider") == "claude" and not self._claude_skip_reason(ai_cfg) \
                and ai_cfg.get("claudeApiKey", "").strip():
            try:
                client = self._claude_client(ai_cfg["claudeApiKey"].strip(),
                                             int(ai_cfg.get("ollamaTimeout", 120)))
                params = {"model": ai_cfg.get("claudeModel") or DEFAULT_CLAUDE_MODEL,
                          "max_tokens": 2000, "system": system,
                          "messages": [{"role": "user", "content": user}]}
                if str(ai_cfg.get("claudeEffort", "") or "").strip():
                    params["output_config"] = {"effort": "low"}
                r = client.messages.create(**params)
                add_spend(request_cost(params["model"], getattr(r, "usage", None)))
                if r.stop_reason != "refusal":
                    text = "".join(b.text for b in r.content if b.type == "text").strip()
            except Exception as e:
                self._note_claude_error(ai_cfg, e)
        if not text:
            try:
                text = self._ollama(ai_cfg, system, [{"role": "user", "content": user}]).strip()
            except Exception as e:
                print(f"[ai] local summary failed: {e}")
                return None
        return text[:int(ai_cfg.get("summaryMaxChars", 2500))] or None

    def system_prompt_for(self, key, cfg):
        """Personality for this conversation: a server's own prompt
        (discord.servers.<id>.systemPrompt) wins; then the always-respond
        channels' prompt; then the active mode's prompt."""
        dcfg = cfg.get("discord", {})
        gid, cid = key_parts(key)
        guild_prompt = server_prompt(dcfg, gid)
        if guild_prompt:
            return guild_prompt
        if cid and cid in channel_ids(dcfg, "alwaysRespondChannelId"):
            fun_prompt = (dcfg.get("alwaysRespondSystemPrompt") or "").strip()
            if fun_prompt:
                return fun_prompt
        return self.state.system_prompt(cfg)

    async def ask(self, key, prompt, source="", user="", sounds=None):
        """Query the AI. Returns the reply text, or None on failure. Every
        attempt is logged (even failures) so chat_history.jsonl is a
        complete record, tagged with the conversation key (e.g. "guild:123",
        "dm:456") so the admin UI can show which channel/DM it came from.

        `sounds`: soundboard sound names the AI may pick from (Steve is in
        voice); the returned Reply's .sound is the one it picked, or None."""
        reply = await asyncio.to_thread(self._ask_sync, key, prompt, sounds)
        log_chat(key, source, user, prompt, reply or "(no reply - AI unreachable)")
        return reply

    def _ask_sync(self, key, prompt, sounds=None):
        cfg = load_config()
        ai_cfg = cfg.get("ai", {})
        system_prompt = self.system_prompt_for(key, cfg)
        with self._mem_lock:
            history = list(self.histories.get(key, []))
            summary = self.summaries.get(key, "")
        if summary:
            system_prompt += ("\n\nWhat you remember from earlier in this conversation "
                              f"(your own notes):\n{summary}")
        system_prompt = f"{system_prompt}\n\nToday's date is {datetime.now():%A, %B %d, %Y}."
        if sounds:
            system_prompt += sound_note(sounds)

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
        reply, sound = mark_sound_tag(reply)
        # strip "[... says]:" prefixes the model sometimes echoes back
        reply = re.sub(r"^\[.*?\]:\s*", "", reply.strip()).strip()
        if ai_cfg.get("stripOffers", True):
            reply = strip_offers(reply)
        reply, sound_at = unmark_sound(reply)
        if not reply:
            return None
        self._remember(key, prompt, reply, ai_cfg)
        reply = Reply(reply)
        if sounds and sound:
            reply.sound, reply.sound_at = sound, sound_at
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
