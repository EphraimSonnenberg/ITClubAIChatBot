# Steve — Setup Instructions

Step-by-step guide to get the IT Club AI assistant running from scratch.

---

## 1. Requirements

| Thing | Why | Check with |
| --- | --- | --- |
| Python 3.10+ | runs everything | `python --version` |
| ffmpeg on PATH | speaking in Discord voice calls | `ffmpeg -version` |
| Ollama (or a Claude API key) | the AI brain | `curl http://localhost:11434/api/tags` |
| A Windows SAPI voice | text-to-speech (built into Windows) | — |

ffmpeg install if missing: `winget install Gyan.FFmpeg` (then reopen the terminal).

## 2. Install Python packages

From the project folder:

```bash
python -m pip install -r requirements.txt
```

> **Heads-up:** plain `pip install` may target a *different* Python than
> `python` runs. Always use `python -m pip install ...` so packages land in
> the right one.

## 3. The speech models

Voice recognition runs locally. By default it uses NVIDIA's **Parakeet**
model (`voice.sttEngine = "parakeet"`), which is much better than Vosk with
accents, cheap mics and casual speech — in a test on accented conversation
squeezed through Discord-quality audio it got 22% of words wrong where Vosk
got 37%. It downloads once (~670 MB, int8, from
Hugging Face) the first time Steve joins a call, and needs ~1 GB of RAM.
Turn it off in the admin UI's Voice & Wake Word panel ("Better speech
recognition") or set `"sttEngine": "vosk"` to go back to Vosk.

Vosk is still used if Parakeet can't be loaded (no internet on the first
run, for example) — `setup.sh` downloads
`vosk-model-en-us-0.42-gigaspeech` (Vosk's most accurate English model,
~2.3GB) automatically. It's gitignored, not shipped in the repo, since it's
too large to commit. `config.json` points at it by default:

```json
"voice": { "voskModelPath": "./vosk-model-en-us-0.42-gigaspeech" }
```

To use a different model instead, download it from
https://alphacephei.com/vosk/models, unzip it anywhere, and update
`voskModelPath` (absolute paths are fine, or set it via the admin UI's
Voice & Wake Word panel — restart Steve after changing it).

## 4. Configure `config.json`

You can hand-edit this file, or start Steve once and use the web admin UI
at `http://127.0.0.1:8789/admin` for everything except the bot token/API
key setup below (do that first).

### Discord
| Field | What |
| --- | --- |
| `discord.botToken` | bot account token (from the [Discord Developer Portal](https://discord.com/developers/applications) → your app → Bot). Needs **Message Content** + **Voice States** intents enabled there. |
| `discord.adminUserId` | one Discord user ID, or several separated by commas/spaces — right-click yourself → Copy User ID (needs Developer Mode on). Every ID listed gets access to `/say`, `/mode`, `/addprompt`, `/reset`. |
| `discord.chatChannelIds` | `[]` = Steve may talk in any channel; or list specific channel IDs |
| `discord.alwaysRespondChannelId` | one channel where Steve answers *every* message — no @mention, no "steve", no `/ask` needed. Good for a dedicated help channel. |

### AI brain
| Field | What |
| --- | --- |
| `ai.provider` | `"ollama"` (local, default) or `"claude"` |
| `ai.model` | Ollama model, e.g. `qwen2.5:3b-instruct` (default — good instruction-following on 4GB+ VRAM). Steve pulls it automatically on first use if it isn't already there. |
| `ai.ollamaUrl` | `http://localhost:11434` on this PC |
| `ai.claudeApiKey` | only if provider is `claude` — from console.anthropic.com |
| `ai.systemPrompt` | base personality — already tuned for hardware/software/code/networking help |

### Voice / wake word
| Field | What |
| --- | --- |
| `voice.requireWakeWord` | `true` (default) = Steve only replies in voice calls when someone says "steve" or "hey steve"; otherwise he just listens |
| `voice.energyThreshold` | mic sensitivity — raise for noisy rooms |
| `voice.pauseThreshold` | seconds of silence that end an utterance |

### Home channels (optional)
| Field | What |
| --- | --- |
| `discord.homeTextChannelId` | Steve's home text channel (right-click channel → Copy Channel ID) |
| `discord.homeVoiceChannelId` | his home voice channel |
| `discord.onlyHomeChannels` | `true` = he ONLY talks in his home text channel and refuses `/join` anywhere but his home voice channel |
| `discord.autoJoinVoice` | `true` = he joins his home voice channel automatically on startup |

DMs with the admin always work regardless of the lockdown.

### Soundboard
| Field | What |
| --- | --- |
| `discord.autoSoundboard` | `true` (default) = while Steve is in voice, the AI may play a fitting soundboard sound with a reply on its own |
| `discord.soundboardCooldownSeconds` | at most one automatic sound per server this often (default 30) |
| `discord.randomSoundboard` | `true` = play a random soundboard sound every so often while Steve is in voice with people (default `false`; officers can also use `/randomsounds`) |
| `discord.randomSoundIntervalMinutes` | how often the random sound plays, in minutes (default 10, minimum 0.5) |
| `discord.myInstants` | `true` (default) = the AI may also pick any sound from myinstants.com (`/myinstants` works either way). These play through Steve's own voice connection, not Discord's soundboard: ffmpeg needed, no extra permissions |
| `discord.myInstantsMaxSeconds` | MyInstants clips are cut off after this many seconds (default 10, 1–60) |
| `discord.myInstantsVolume` | MyInstants clip volume, 1 = unchanged (default 0.5 — many meme sounds are very loud) |

### Web access
| Field | What |
| --- | --- |
| `web.enabled` | `true`/`false` — master switch for Steve's internet access |
| `web.maxChars` | how much page/search text gets fed to the AI (default 2000) |

When on: any URL someone sends him gets fetched and summarized, and
"steve look up X" / "search for X" / "google X" triggers a DuckDuckGo search
he answers from. Private/LAN addresses are always refused, so chat can't
make him poke around your network.

### Personalities
Each key under `profiles` (e.g. `profiles.casual`, `profiles.meeting`) holds a
mode's system prompt; `profiles.mode` is the current default. Add or edit modes
on the fly with `/addprompt <name> <prompt>`, then switch with `/mode <name>` in
Discord (or the mode buttons in the GUI / admin UI) — there's no automatic
switching since there's no stream status to key off anymore.

## 5. Run him

**With the control panel (recommended):**
```bash
python gui.py
```
Hit **▶ Start Steve**. The log streams in the window; Stop / mode / "say" /
chat are all right there.

**Headless:**
```bash
python run.py
```

Startup is healthy when the log shows:
```
[voice] DAVE E2EE receive decryption enabled
[widget] overlay at http://127.0.0.1:8789/widget (OBS Browser Source)
[discord] logged in as Steve#1605 in 1 server(s)
```

## 6. Admin UI

Open `http://127.0.0.1:8789/admin` in a browser and sign in with the admin
token — Steve prints it to the log on first start (`[admin] generated a new
admin token: …`, or `journalctl -u steve | grep "admin token"`) and saves it
as `widget.adminToken` in `config.json`. Edit AI settings, prompts,
channels, wake-word behavior, and voice tuning; set/rotate the bot token or
Claude key (write-only, never echoed back); and see the last 50
conversations. Most changes are live immediately — a new bot token needs a
restart.

## 7. Using Steve

| Where | How |
| --- | --- |
| DM him on Discord | just message the bot — private chat with memory |
| Server channels | @mention him or say "steve" in a message |
| The always-respond channel (if set) | just talk — no name or command needed |
| Voice calls | `/join` while you're in a voice channel, say "steve" or "hey steve" before your question, `/leave` when done |

Other commands: `/help` (lists everything), `/status`, `/reset [scope]`
(wipe his memory — everything, or just DMs / Discord channels / voice
calls, e.g. when chat prompt-injects him into PotatoGPT), `/hallucination
[phrase]` (teach him a phrase is mic noise, e.g. breathing that transcribes
as words), `/mode <name>` `/addprompt <name> <prompt>` (officer only).

## 8. Running on a VM

The zip is fully self-contained — code + Vosk model + installer.

```bash
wget http://<your-pc-ip>:8080/steve.zip
sudo apt install -y unzip && unzip steve.zip -d steve && cd steve
bash install.sh --lan
venv/bin/python run.py
```

The installer creates `config.json` from `config.example.json` if it's
missing (mode 600) and points the Vosk model at the bundled copy; with
`--lan` that new config also gets `widget.bindHost` = `0.0.0.0`. An existing
`config.json` is left alone. Two things to check in the VM's `config.json`:
- `ai.ollamaUrl` → point it at whichever machine runs Ollama (e.g.
  `http://192.168.1.10:11434`). On that machine, Ollama must listen on the
  LAN: set `OLLAMA_HOST=0.0.0.0` and restart Ollama.
- The admin UI and live display become `http://<VM-IP>:8789/admin` and
  `.../widget`; the control panel on your PC connects with
  `python gui.py <VM-IP> --token <admin token>`.

Steve speaks with [Piper](https://github.com/OHF-Voice/piper1-gpl) by
default, a natural-sounding neural TTS that runs locally on the CPU — no API
key, no cost. The voice (`voice.piperVoice`, default `en_US-kusal-medium`)
downloads once into `piper-voices/` when Steve first starts; if it can't be
loaded (e.g. no internet yet) he falls back to the basic voice. Prefer the
old robotic voice (pyttsx3 + espeak-ng on Linux)? Untick **Better voice** in
the admin UI's Voice settings, use `/tts basic`, or set `voice.ttsEngine` to
`"basic"`. The install script prints a
ready-made systemd unit so Steve starts on VM boot. The bot binds to the
LAN on a VM — fine at home, don't port-forward it to the internet.

## 9. Troubleshooting

| Symptom | Fix |
| --- | --- |
| No AI replies ("brain unreachable") | Ollama isn't running / wrong `ollamaUrl` — `curl http://localhost:11434/api/tags` |
| Mishears you in voice | listen to `debug_last.wav` (exactly what he heard); raise `voice.energyThreshold` for noisy mics, or `/hallucination` the junk phrase |
| Doesn't respond in voice at all | you need to say "steve" or "hey steve" — check `voice.requireWakeWord` in the admin UI |
| Slow replies | check the `[timing]` lines in the log — they name the slow stage (finalize / AI / TTS) |
| Kicked from voice / garbled hearing | don't remove the DAVE patches in `voice.py` — Discord voice is E2EE and requires them |
| No sound from Steve in voice | ffmpeg missing from PATH, or no Windows SAPI voice installed |
| `/soundboard` says it isn't allowed / can't play | give Steve's role **Speak** + **Use Soundboard** in that voice channel (**Use External Sounds** for other servers' sounds), and make sure he isn't server-muted or deafened; you must be in his voice channel too |
| Live display shows no dot | Steve isn't running, or the browser loaded the page before him — refresh |
| Ports 8788/8789 busy | another Steve instance is running — close it (or the GUI is attached to it, which is fine) |
| TTS silent/errors once in a while in voice | pyttsx3's espeak driver occasionally fails a render; Steve retries once automatically with a fresh engine before giving up on that reply |
| Admin UI unreachable from another device | `widget.bindHost` needs to be `0.0.0.0` (`setup.sh --lan` sets this on a new install); also check any firewall between your device and the box |
| `host not allowed` (HTTP 403) | you opened Steve through a name it doesn't know — add that name to `widget.allowedHosts` in `config.json` |
| Admin UI keeps asking for a token | use `widget.adminToken` from `config.json` (also printed to the log on first start) |

Other behavior worth knowing: Steve auto-leaves a voice channel once every
human has left it (no point listening to silence); wake-word matching in
text channels requires the message to *start* with "steve" (not just
mention it anywhere), configurable via `discord.respondToName`; and any
channel listed in `discord.threadReplyChannelIds` gets its replies in a
thread, with every later message in that thread auto-answered without
needing the wake word again.

Voice tuning knobs (`config.json` → `voice`, or the admin UI): `energyThreshold`
(default 200, higher = ignores quieter sounds), `pauseThreshold` (silence
seconds that end an utterance, default 1.5), `ttsRate` (speaking speed),
`ttsEngine` (`"piper"` = the better voice, the default; `"basic"` = the old one), `piperVoice`
(which Piper voice — samples at https://rhasspy.github.io/piper-samples/).
