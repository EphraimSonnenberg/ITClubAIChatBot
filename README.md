# IT Club AI Assistant — "Steve"

A single-process Discord bot that acts as an AI assistant for the IT Club.

> **New here? See [SETUP.md](SETUP.md) for full step-by-step setup instructions.**

## What it does

- **Talk to Steve on Discord** — DM the bot and it chats back with rolling
  conversation memory. (This uses the official bot token, *not* a self-bot —
  self-bots are against Discord ToS and can get your personal account banned.)
- **Server chat** — in server channels Steve answers @mentions and any
  message that *starts* with "steve" (`discord.respondToName`). Designate
  one channel (`discord.alwaysRespondChannelId`) as a dedicated Q&A channel
  where he answers every message — no name or /ask needed. Channels listed
  in `discord.threadReplyChannelIds` get replies in a thread instead, and
  every later message in that thread keeps getting answered without needing
  the wake word again.
- **Live display (optional)** — a small local webpage with a speech bubble
  + browser TTS that mirrors everything Steve says publicly (handy for a
  screen in the club room). Nothing here is Discord-specific; it's just an
  optional viewer.
- **Voice calls** — `/join` while you're in a voice channel and Steve hops in,
  transcribes everyone locally (no cloud STT) with NVIDIA's Parakeet model
  by default — good with accents and cheap mics — or the older Vosk model
  (`voice.sttEngine = "vosk"`), and only replies
  when someone actually says "steve" or "hey steve" (`voice.requireWakeWord`)
  — otherwise he just listens quietly. Replies through the AI and speaks
  back with TTS — the natural-sounding local Piper neural voice by default,
  or the old basic pyttsx3 voice if you prefer (`/tts basic`). `/leave` to kick him out,
  `/hallucination` to teach him phrases that are actually mic noise.
  `/soundboard <sound>` makes him play a soundboard sound (the server's own
  or Discord's defaults) in his voice channel; `/soundboard` alone lists them.
  While he's in voice he also picks a fitting sound **on his own** now and
  then to go with a reply (a joke, good news, a fail). In voice it plays
  where it fits in what he says — normally right after he finishes talking,
  or mid-answer when the timing matters (a drumroll before a reveal); for a
  text reply it plays as the reply is posted. Turn that off with
  `discord.autoSoundboard`, and `discord.soundboardCooldownSeconds`
  (default 30) limits it to one automatic sound per server per cooldown.
  Turn on `discord.randomSoundboard` (admin UI, or `/randomsounds on`) and
  he also plays a random sound every `discord.randomSoundIntervalMinutes`
  (default 10) while he's in voice with people.
  **MyInstants:** `/myinstants <sound>` plays any sound from
  [myinstants.com](https://www.myinstants.com) (type to search), and the AI
  can pick those for its replies too, just like soundboard sounds. They play
  through Steve's own voice connection (not Discord's soundboard), so they
  need ffmpeg but no extra permissions; clips are cut to
  `discord.myInstantsMaxSeconds` (default 10) at `discord.myInstantsVolume`
  (default 0.5) and cached in `myinstants-cache/`. Turn off with
  `discord.myInstants`.
  Auto-reconnects if the connection drops, and auto-leaves once every human
  has left the channel.
- **System-prompt modes** — define as many modes as you like (a relaxed
  "casual" one, a focused "meeting" one for when club meetings are in session,
  anything else). Create/edit them with `/addprompt <name> <prompt>` and switch
  between them with `/mode <name>`.

## Quick start (Linux / a VM or LXC)

```bash
curl -fsSL https://raw.githubusercontent.com/coolguy1333/ITClubAIChatBot/main/setup.sh | bash
```

(or, if you've already cloned the repo, just `bash setup.sh` from inside it)

To reach the admin UI from other devices on the club LAN, add `--lan`:

```bash
curl -fsSL https://raw.githubusercontent.com/coolguy1333/ITClubAIChatBot/main/setup.sh | bash -s -- --lan
```

That installs system + Python deps, grabs the Vosk speech model if it's not
already there, creates `config.json` from `config.example.json` (mode 600 —
it holds the secrets), and installs + enables a `steve` systemd service so it
starts on boot and restarts on crash. With `--lan`, a new `config.json` gets
`widget.bindHost` = `0.0.0.0` so the admin UI listens on this machine's LAN
IP too; an existing `config.json`'s `bindHost` is never changed. Set your
bot token and admin user ID at `http://<this-machine's-LAN-IP>:8789/admin`
(or edit `config.json` by hand) — the page asks for the **admin token**
first (see [Admin UI](#admin-ui)) — then:

```bash
sudo systemctl start steve      # if it wasn't auto-started (no token set yet)
systemctl status steve          # check it's running
journalctl -u steve -f          # tail its logs
```

**Every run of `setup.sh` pulls the latest code from GitHub first** — it's
always safe to re-run to update or reinstall:
- an existing git checkout → `git fetch` + fast-forward to `origin/main`, then reinstalls deps and the systemd service. If tracked files were edited or there are local commits, it **refuses to update** and tells you what to commit, stash or undo — it never throws your changes away. If GitHub can't be reached it stops without changing anything.
- anything else already there (an old pre-cleanup install, a non-git copy, whatever) → backs it up alongside itself, clones fresh from GitHub, and carries over your bot token + Vosk model automatically
- nothing there yet → clones and installs from scratch

So updating Steve to the latest version later is just: re-run the same
one-liner. Your `config.json` (gitignored) and the Vosk model always survive
a re-run.

## Manual setup (any OS, e.g. this Windows PC)

```bash
pip install -r requirements.txt
copy config.example.json config.json   # then fill in botToken / adminUserId
python gui.py     # control panel (starts/stops the bot for you)
# or headless:
python run.py
```

## Control panel (gui.py)

Pure tkinter, no extra deps. Start/Stop Steve with a live log, mode/voice
status, mode buttons, a "Say" box that posts straight to the live display,
and a Chat tab to talk to Steve directly. If Steve is already running (e.g.
started from a terminal), the panel attaches to it instead of starting a
second copy.

It talks to the bot over the control API on port 8789 (`/status`,
`/control`, `/say`, `/chat`). Everything except `/status` needs the admin
token: on the same machine the panel reads it from `config.json` itself. For
a Steve on another machine run `python gui.py <its-IP> --token <admin token>`
(or set `STEVE_ADMIN_TOKEN`, or type it in when the panel asks — it's then
remembered in `gui_token.txt`, which is gitignored).

Config lives in `config.json` (hot-reloaded on most paths):
- `discord.botToken` — your bot's token
- `discord.adminUserId` — one Discord user ID, or several comma/space-
  separated, of the club officer(s) who get access to `/say`, `/mode`,
  `/addprompt`, and `/reset`
- `ai.provider` — `"ollama"` (default, points at a local/LAN Ollama box) or
  `"claude"` (set `ai.claudeApiKey`; `ai.claudeModel`, e.g. `claude-haiku-5-5`,
  and `ai.claudeEffort` — `low`/`medium`/`high` — for how hard it thinks)
- **Web tools** — with `web.enabled` and `web.autoSearch` (both default on),
  the model can call `web_search` (DuckDuckGo, free) and `fetch_url` itself
  whenever it needs current facts, up to `web.maxToolRounds` (5) per reply.
  Ollama models without tool support fall back to the old "look up X" /
  pasted-link lookups. For the local model, questions that are clearly about
  current facts ("latest", "price", "news", a year…) are searched first and
  the results handed to it (`web.localPreSearch`, default on), and it's
  nudged once if it promises to look something up without doing it.
- **Never paying for Claude** — if Claude runs out of credit, hits a billing
  error or the account's spend cap, or the key is rejected, Steve pauses
  Claude for `ai.claudePauseMinutes` (360) and answers with the local Ollama
  model (same web tools) meanwhile; rate limits pause it briefly. Set
  `ai.claudeMonthlyBudgetUSD` to also stop using Claude once Steve's own
  tally (`claude_usage.json`, from the API's token counts) reaches that much
  in a month. `ai.fallbackToOllama` (default true) also covers one-off
  errors and declined requests. To be sure you're never charged, also keep
  auto-reload off / no payment method on the Anthropic account.
- `discord.chatChannelIds` — list of channel IDs Steve may talk in;
  empty = all channels he can see
- **Servers & Channels** (admin UI card) — for every server Steve is in:
  its voice channel (auto-joined, and Steve moves there as soon as you
  save), its always-on channel (answers every message), its thread-reply
  channels (each answer starts a thread), an optional home text channel
  (for "only talk in home channel"), and its own personality prompt. Stored
  as `discord.servers.<server id>`; the old comma-separated
  `homeVoiceChannelId` / `alwaysRespondChannelId` / `threadReplyChannelIds`
  / `guildPrompts` settings are moved there automatically on first start
  (backup: `config.json.bak-before-servers`).
- **One server at a time** — every server, channel, voice call and DM has
  its own memory; nothing said in one server reaches another. `/reset` in a
  server only clears that server.
- **No help-desk endings** — trailing "let me know if you need anything" /
  "anything else?" / "want me to…?" sentences are cut from replies
  (`ai.stripOffers`, default on).
- **Memory that keeps building** — each conversation keeps the last
  `ai.historyLength` (20) messages word for word; when it grows past that,
  the older half is folded into a running summary (under `ai.summaryWords`,
  250 words) that goes into every prompt. Prompts stay the same small size
  forever. Summaries use Claude at low effort when it's usable, otherwise
  the local model. Memory is saved in `memory.json` (gitignored, mode 600)
  and survives restarts (`ai.persistMemory`, `ai.summarizeHistory`).

### Live display

Open `http://127.0.0.1:8789/widget` in a browser (or add it as an OBS
Browser Source if you stream meetings). Binds to 127.0.0.1 only by default
(`bash setup.sh --lan` sets a new install to `0.0.0.0`), so nothing is
exposed to the network unless you change `widget.bindHost`. The widget
itself needs no token.

### Admin UI

Open `http://127.0.0.1:8789/admin` (or `http://<box's-LAN-IP>:8789/admin` if
`widget.bindHost` is `0.0.0.0`) and sign in with the **admin token**. Steve
generates a random one on first start, prints it to the log
(`journalctl -u steve | grep "admin token"`) and saves it as
`widget.adminToken` in `config.json`; to change it, edit that value and
restart. Then you get a web page to edit config.json without
touching the file directly: AI provider/model, system prompts for every
mode (add/remove modes right there, or with `/addprompt` in Discord),
Discord channels and officer user ID(s) — comma-separated for multiple
officers — the wake-word/always-respond behavior, voice tuning, and the bot
token / Claude key (write-only — they're never sent back to the browser).
It also shows recent conversations with a search box (every exchange is
logged to `chat_history.jsonl`, tagged with which channel/DM it came from)
and live CPU/RAM/GPU/VRAM/power-draw usage — including cumulative energy
used — of the machine or LXC container Steve is running on (GPU stats need
`nvidia-smi` available in the container). Changes save immediately except
the bot token, which needs a restart.

### Security

- Every `/admin/*` API call and the control calls (`/control`, `/say`,
  `/chat`) need the admin token — an `X-Admin-Token` header (or
  `Authorization: Bearer …`), or the cookie the admin sign-in screen sets.
- Requests are only answered when the `Host` header is this machine:
  `localhost`, `127.0.0.1`, its LAN/VPN IPs or its hostname. If you reach
  Steve through another name (a DNS name or reverse proxy), add it to
  `widget.allowedHosts` in `config.json`, e.g. `["steve.mhsit.lan"]`.
- POSTs must be `Content-Type: application/json`.
- The live-display WebSocket (port 8788) checks the browser's `Origin`
  against the same list. Pages opened as a local file (an OBS "Local file"
  source) send `Origin: null`, which is allowed while `widget.allowFileOrigin`
  is `true` (the default).
- Web access only fetches public internet addresses, re-checks every
  redirect (at most 3) and connects to the exact IP it checked.
- Steve's Discord replies never ping anyone (`@everyone`, roles or users).

### Tests

```bash
python -m unittest discover -s tests
```

(needs the packages from `requirements.txt`; CI runs them on every PR)

## Discord commands

| Command | Who | Effect |
| --- | --- | --- |
| DM the bot | anyone (if `replyToAllDMs`) or the admin | Private chat with memory |
| `@Steve ...` / message starting with "steve" | everyone | Reply in channel |
| `/ask <q>` | everyone | Ask Steve a question (spoken too if he's in voice) |
| `/help` | everyone | List what Steve can do |
| `/status` | everyone | Mode, AI provider, voice status |
| `/join` / `/leave` | everyone | Steve joins/leaves your voice channel |
| `/soundboard [sound]` | everyone (in Steve's voice channel) | Steve plays a soundboard sound; blank lists them. Needs the **Speak** + **Use Soundboard** permissions (and **Use External Sounds** for other servers' sounds) |
| `/myinstants <sound>` | everyone (in Steve's voice channel) | Steve plays a sound from myinstants.com (type to search) through his own voice |
| `/hallucination [phrase]` | everyone | Teach Steve to ignore a noise phrase |
| `/say <text>` | officer | Steve posts it on the live display |
| `/mode <name>` | officer | Switch to any defined system-prompt mode |
| `/addprompt <name> <prompt>` | officer | Create or update a mode's system prompt |
| `/randomsounds <on/off> [minutes]` | officer | Random sound effects in voice, and how often |
| `/tts better\|basic` | officer | Switch between the better (Piper neural) voice and the basic one |
| `/reset` | officer | Clear conversation memory |

## Files

```
gui.py           # tkinter control panel (start/stop, log, chat, say)
run.py           # launcher — starts everything in one process
discord_bot.py   # Discord bot (DMs, channel chat, slash commands)
voice.py         # voice-call capture + Parakeet/Vosk transcription + TTS replies
ai.py            # Ollama/Claude brain with per-conversation history
widget_server.py # WebSocket + HTTP bridge for the live display + admin UI
widget.html       # optional browser display (speech bubble + browser TTS)
admin.html       # web admin UI (config editing, recent conversations)
hwstats.py       # CPU/RAM/GPU/VRAM stats for the admin UI
state.py         # shared state + config loader
setup.sh         # one-line install (deps, Vosk model, config.json from template)
config.example.json # config template with secrets blanked - safe to commit
config.json      # your real configuration (token, prompts, ports) - gitignored, never commit this
tests/           # unittest suite (python -m unittest discover -s tests)
VERSION          # current release version (updated by release-please, don't edit by hand)
CHANGELOG.md     # release notes (written by release-please)
chat_history.jsonl  # append-only log of every exchange (created on first reply)
```

## Ports

Both bind to `127.0.0.1` only by default — `bash setup.sh --lan` sets
`widget.bindHost` to `0.0.0.0` in a new `config.json` so the admin UI/live
display are reachable from other devices on the LAN; set it by hand in an
existing `config.json`.

| Port | What |
| --- | --- |
| 8788 | WebSocket → live display (Steve's lines) |
| 8789 | HTTP → serves `/widget`, `/widget-config`, and `/admin` |

## Releases

Versions are `vMAJOR.MINOR.PATCH` and are made automatically by
[release-please](https://github.com/googleapis/release-please) — don't edit
`VERSION` or `CHANGELOG.md`, and don't tag or create releases by hand.

- Start every commit message and PR title with `fix:` (bug fix, bumps PATCH)
  or `feat:` (new feature, bumps MINOR). Use `feat!:` (or a `BREAKING CHANGE:`
  footer) for breaking changes (bumps MAJOR). `docs:`, `chore:`, `ci:`,
  `refactor:`, `test:`, `perf:` and `build:` are allowed too but don't make a
  release on their own. A check on every PR enforces this.
- Merge PRs with a **merge commit** (not squash), so every commit on the
  branch reaches `main` as written.
- release-please keeps one open "chore(main): release X.Y.Z" PR up to date.
  Merge it when you want to ship: that updates `VERSION`, tags `vX.Y.Z` and
  publishes the GitHub release.
