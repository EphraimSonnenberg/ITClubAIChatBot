"""Discord side of the companion.

- DM the bot to talk with Steve privately (rolling memory, works for anyone).
- In server channels it answers @mentions / its name, always attributing the
  reply to whoever actually sent the message.
- /join pulls Steve into a voice channel: he transcribes everyone with
  Parakeet (local; Vosk if set to) and talks back with TTS.
- /soundboard plays this server's (or Discord's default) soundboard sounds
  in the voice channel Steve is in - and while he's in voice, the AI can pick
  a fitting sound on its own to go with a reply (discord.autoSoundboard).
- /myinstants plays any sound from www.myinstants.com through Steve's own
  voice connection, and the AI can pick those too (discord.myInstants).
- Slash commands for everyone (/ask, /status, /help, /join, /leave,
  /soundboard, /myinstants, /hallucination) and officer-only controls (/say, /mode, /addprompt,
  /tts, /randomsounds, /reset).
"""

import asyncio
import datetime
import io
import os
import random
import re
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

import myinstants
from state import (channel_ids, load_config, migrate_to_servers, parse_ids,  # noqa: F401
                   servers, update_config)
from voice import VoiceManager

NAME_RE = re.compile(r"^\s*steve\b", re.IGNORECASE)   # must START with "steve", not just mention it
DISCORD_SAFE_LEN = 1900   # leave headroom under Discord's 2000-char message cap
CODE_BLOCK_RE = re.compile(r"```(\w*)\n?(.*?)```", re.DOTALL)
LANG_EXT = {
    "python": "py", "py": "py", "javascript": "js", "js": "js", "typescript": "ts", "ts": "ts",
    "java": "java", "c": "c", "cpp": "cpp", "c++": "cpp", "csharp": "cs", "cs": "cs",
    "html": "html", "css": "css", "json": "json", "bash": "sh", "sh": "sh", "shell": "sh",
    "sql": "sql", "go": "go", "rust": "rs", "rs": "rs", "php": "php", "yaml": "yaml", "yml": "yaml",
    "powershell": "ps1", "ps1": "ps1",
}


def home_for_guild(ids, guild):
    """The home channel IDs (from `ids`) that belong to this guild."""
    if guild is None:
        return []
    mine = {str(c.id) for c in getattr(guild, "channels", [])}
    return [i for i in ids if i in mine]


def sound_label(sound):
    """How a soundboard sound shows up in lists: its emoji (if any) + name."""
    emoji = getattr(sound, "emoji", None)
    # custom server emoji would show up as raw <:name:id> markup - skip those
    if emoji and not getattr(emoji, "id", None):
        return f"{emoji} {sound.name}"
    return sound.name


def match_sound(sounds, query, fuzzy=True):
    """Pick a soundboard sound from `sounds` by what the user typed: an exact
    ID (what autocomplete sends), then an exact name, then (if `fuzzy`) the
    first name containing it (case-insensitive). None if nothing matches."""
    q = (query or "").strip()
    if not q:
        return None
    if q.isdigit():
        for s in sounds:
            if str(s.id) == q:
                return s
    low = q.lower()
    for s in sounds:
        if s.name.lower() == low:
            return s
    if fuzzy:
        for s in sounds:
            if low in s.name.lower():
                return s
    return None


def _ext_for(lang):
    return LANG_EXT.get((lang or "").strip().lower(), "txt")


async def send_maybe_file(send_func, text, **kwargs):
    """Send a reply, preferring files over a wall of text:
    - any ```code``` blocks get sent as file attachments (easy to copy/run,
      syntax highlighting in most editors), named with a sensible extension
    - otherwise, if the whole thing is too long for one Discord message, it
      goes as a single .txt attachment instead of getting truncated
    Needs the 'Attach Files' permission; falls back to plain/truncated text
    if that's missing or something else goes wrong."""
    blocks = CODE_BLOCK_RE.findall(text)
    if blocks:
        try:
            remaining = CODE_BLOCK_RE.sub("", text).strip() or "Here's the code:"
            if len(remaining) > DISCORD_SAFE_LEN:
                remaining = remaining[:DISCORD_SAFE_LEN] + " …(truncated)"
            files = []
            for i, (lang, code) in enumerate(blocks):
                code = code.strip("\n")
                name = f"steve-code-{i + 1}.{_ext_for(lang)}" if len(blocks) > 1 \
                    else f"steve-code.{_ext_for(lang)}"
                files.append(discord.File(io.BytesIO(code.encode("utf-8")), filename=name))
            await send_func(remaining, files=files, **kwargs)
            return
        except Exception as e:
            print(f"[discord] couldn't send code as file(s) ({e}) - sending inline instead")

    if len(text) <= DISCORD_SAFE_LEN:
        await send_func(text, **kwargs)
        return
    try:
        buf = io.BytesIO(text.encode("utf-8"))
        await send_func("(reply attached below - too long for one message)",
                        file=discord.File(buf, filename="steve-reply.txt"), **kwargs)
    except Exception as e:
        print(f"[discord] couldn't attach long reply as a file ({e}) - sending truncated")
        await send_func(text[:DISCORD_SAFE_LEN] + " …(truncated)", **kwargs)


def create_bot(state, brain, broadcaster):
    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True
    # never let a reply ping anyone: AI replies can echo user text, so an
    # "@everyone", role or user mention in a reply would otherwise notify
    # the whole server
    bot = commands.Bot(command_prefix="!", intents=intents,
                       allowed_mentions=discord.AllowedMentions.none())
    voice_mgr = VoiceManager(state, brain, broadcaster)
    bot.voice_mgr = voice_mgr

    last_reply = {}   # channel_id -> monotonic time of last bot reply

    def is_admin(user_id):
        # adminUserId can be one ID or a comma/space-separated list of IDs -
        # every officer in the list gets officer-only commands (/say,
        # /mode, /addprompt, /reset) and the "(an officer)" attribution.
        raw = str(load_config().get("discord", {}).get("adminUserId", "") or "")
        ids = {tok.strip() for tok in re.split(r"[,\s]+", raw) if tok.strip()}
        return str(user_id) in ids

    bot.is_admin = is_admin
    def channel_allowed(dcfg, channel_id, guild=None):
        # home lockdown: when enabled, Steve only talks in his home text
        # channel - one per server (homeTextChannelId can list several);
        # a server with no home channel listed isn't locked down
        homes = channel_ids(dcfg, "homeTextChannelId")
        if dcfg.get("onlyHomeChannels") and homes:
            here = home_for_guild(homes, guild) if guild is not None else homes
            if here:
                return str(channel_id) in here
        ids = [str(i) for i in dcfg.get("chatChannelIds", [])]
        return not ids or str(channel_id) in ids

    bot.channel_allowed = channel_allowed

    def migrate_flat_settings():
        """Move the old comma-separated channel settings into
        discord.servers.<server id> (first start after updating). A backup
        of config.json is kept as config.json.bak-before-servers."""
        dcfg = load_config().get("discord", {})
        if not any(parse_ids(dcfg.get(f)) for f in ("homeVoiceChannelId", "alwaysRespondChannelId",
                                                      "homeTextChannelId", "threadReplyChannelIds")) \
                and not dcfg.get("guildPrompts"):
            return

        def guild_of(cid):
            try:
                ch = bot.get_channel(int(cid))
            except ValueError:
                return None
            return str(ch.guild.id) if ch is not None and getattr(ch, "guild", None) else None

        def name_of(gid):
            g = bot.get_guild(int(gid)) if str(gid).isdigit() else None
            return g.name if g else ""

        import shutil
        from state import CONFIG_PATH
        backup = CONFIG_PATH.with_name("config.json.bak-before-servers")
        if not backup.exists():
            try:
                shutil.copy2(CONFIG_PATH, backup)
                os.chmod(backup, 0o600)
            except OSError as e:
                print(f"[discord] couldn't back up config.json before migrating: {e}")
        moved = []
        update_config(lambda c: moved.extend(
            migrate_to_servers(c.setdefault("discord", {}), guild_of, name_of)))
        for line in moved:
            print(f"[discord] moved {line}")

    async def sync_home_voice():
        """Be in each server's configured home voice channel (when
        autoJoinVoice is on): join it, or move there from another channel in
        that server. Runs at startup and whenever the Servers settings are
        saved in the admin UI."""
        dcfg = load_config().get("discord", {})
        if not dcfg.get("autoJoinVoice"):
            return
        done = set()
        for home_vc in channel_ids(dcfg, "homeVoiceChannelId"):
            try:
                channel = bot.get_channel(int(home_vc))
            except ValueError:
                print(f"[voice] home voice channel {home_vc!r} isn't a channel ID")
                continue
            if not isinstance(channel, discord.VoiceChannel):
                print(f"[voice] home voice channel {home_vc} is not a voice channel Steve can see")
                continue
            if channel.guild.id in done:
                continue
            done.add(channel.guild.id)
            vc = channel.guild.voice_client
            if vc and vc.is_connected() and vc.channel and vc.channel.id == channel.id:
                continue
            try:
                await voice_mgr.join(channel, bot)
                print(f"[voice] joined home channel: {channel.name} ({channel.guild.name})")
            except Exception as e:
                print(f"[voice] joining {channel.name} failed: {e}")

    bot.sync_home_voice = sync_home_voice

    async def discord_info():
        """Servers Steve is in, with their channels, for the admin UI."""
        out = []
        for g in sorted(bot.guilds, key=lambda g: g.name.lower()):
            text, voice = [], []
            for ch in sorted(g.channels, key=lambda c: (getattr(c, "position", 0), c.id)):
                cat = ch.category.name if getattr(ch, "category", None) else ""
                item = {"id": str(ch.id), "name": ch.name, "category": cat}
                if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                    voice.append(item)
                elif isinstance(ch, discord.TextChannel):
                    text.append(item)
            out.append({"id": str(g.id), "name": g.name, "text": text, "voice": voice})
        return out

    bot.discord_info = discord_info

    async def show_on_stream(source, user, question, reply):
        await broadcaster.send({
            "type": "steve", "source": source, "user": user,
            "question": question, "text": reply,
        })

    async def get_reply_thread(message, dcfg, cid, name_hint):
        """If this channel is configured for thread replies and we're not
        already inside one, create the thread NOW (before asking the AI) so
        the conversation-history key can be the thread's own id from the very
        first message - otherwise the first answer gets stored under the
        parent channel's key while every follow-up in the thread looks it up
        under the thread's key, and Steve "forgets" the question that started
        the thread. Returns the thread, or None if not applicable/failed
        (caller falls back to a normal inline reply)."""
        thread_ids = channel_ids(dcfg, "threadReplyChannelIds")
        if str(cid) not in thread_ids or isinstance(message.channel, discord.Thread):
            return None
        try:
            name = (name_hint or "steve")[:90].strip() or "steve"
            thread = await message.create_thread(name=name, auto_archive_duration=1440)
            print(f"[discord] created reply thread '{thread.name}' ({thread.id}) in #{message.channel.name}")
            return thread
        except discord.Forbidden:
            print(f"[discord] thread reply failed in #{message.channel.name}: missing permission - "
                  "check the bot has 'Create Public Threads' + 'Send Messages in Threads'. "
                  "Falling back to an inline reply.")
            return None
        except Exception as e:
            print(f"[discord] thread reply failed, replying inline instead: {e}")
            return None

    @bot.event
    async def on_ready():
        print(f"[discord] logged in as {bot.user} in {len(bot.guilds)} server(s)")
        for guild in bot.guilds:
            bot.tree.copy_global_to(guild=guild)
            await bot.tree.sync(guild=guild)
            print(f"[discord] slash commands synced to: {guild.name}")
        migrate_flat_settings()
        voice_mgr.warm_up_tts()     # get the better voice downloaded/loaded before the first call
        if not random_sound_loop.is_running():      # on_ready fires again on every reconnect
            random_sound_loop.start()
        await sync_home_voice()

    @bot.event
    async def on_voice_state_update(member, before, after):
        # once everyone else has left the channel Steve is in: with a home
        # voice channel (and auto-join on) he stays in / goes back to it,
        # otherwise he leaves - no point listening to an empty channel
        guild = member.guild
        vc = guild.voice_client
        if not vc or not vc.is_connected() or vc.channel is None:
            return
        if any(not m.bot for m in vc.channel.members):
            return
        dcfg = load_config().get("discord", {})
        homes = home_for_guild(channel_ids(dcfg, "homeVoiceChannelId"), guild)
        if dcfg.get("autoJoinVoice") and homes:
            if str(vc.channel.id) in homes:
                return                                  # his home: he waits there
            home = guild.get_channel(int(homes[0]))
            if isinstance(home, discord.VoiceChannel):
                print(f"[voice] {vc.channel.name} is empty - going back to {home.name}")
                try:
                    await voice_mgr.join(home, bot)
                except Exception as e:
                    print(f"[voice] going back to {home.name} failed: {e}")
                return
        print(f"[voice] {vc.channel.name} is empty - leaving")
        await voice_mgr.leave(guild)

    @bot.event
    async def on_message(message):
        if message.author == bot.user or message.author.bot:
            return
        cfg = load_config()
        dcfg = cfg.get("discord", {})
        text = message.content.strip()
        if not text:
            return

        # ---- Direct messages: private chat with Steve ----
        if isinstance(message.channel, discord.DMChannel):
            admin = is_admin(message.author.id)
            if not admin and not dcfg.get("replyToAllDMs", True):
                return
            who = message.author.display_name + (" (an officer)" if admin else "")
            prompt = f"[{who} says via Discord DM]: {text}"
            async with message.channel.typing():
                reply = await brain.ask(f"dm:{message.author.id}", prompt,
                                        "discord_dm", message.author.display_name)
            await send_maybe_file(message.channel.send, reply or "(my AI brain is unreachable right now)")
            return  # DMs are private - never mirrored to the widget

        # ---- Server channels ----
        cid = message.channel.id

        # a reply-thread Steve made off one of the configured
        # threadReplyChannelIds is its own running conversation - once he's
        # replied there, keep answering every message in it without needing
        # the wake word/mention again
        thread_ids = channel_ids(dcfg, "threadReplyChannelIds")
        in_reply_thread = (isinstance(message.channel, discord.Thread)
                           and str(getattr(message.channel, "parent_id", "")) in thread_ids)
        check_cid = message.channel.parent_id if in_reply_thread else cid

        mentioned = bot.user in message.mentions
        named = dcfg.get("respondToName", True) and NAME_RE.match(text)
        always = str(cid) in channel_ids(dcfg, "alwaysRespondChannelId")
        cooldown = int(dcfg.get("replyCooldownSeconds", 8))

        if (mentioned or named or always or in_reply_thread) and channel_allowed(dcfg, check_cid, message.guild):
            # the always-respond channel and Steve's own reply-threads are
            # running conversations - never skip a message there due to
            # cooldown, or the chat/memory loses turns
            if not (always or in_reply_thread) and time.monotonic() - last_reply.get(cid, 0) < cooldown:
                return
            last_reply[cid] = time.monotonic()
            clean = re.sub(rf"<@!?{bot.user.id}>", "Steve", text).strip()
            who = message.author.display_name + (" (an officer)" if is_admin(message.author.id) else "")
            prompt = f"[{who} says in Discord chat]: {clean}"

            # create the thread (if this channel is configured for it) BEFORE
            # asking the AI, so the very first answer is keyed to the thread's
            # own id - same key every follow-up message in it will use
            thread = None if in_reply_thread else await get_reply_thread(message, dcfg, cid, clean)
            key_cid = thread.id if thread else cid

            sounds = await auto_sound_names(message.guild, dcfg)
            async with message.channel.typing():
                reply = await brain.ask(f"guild:{message.guild.id}:{key_cid}", prompt,
                                        "discord_chat", message.author.display_name, sounds=sounds)
            if reply:
                if thread:
                    await send_maybe_file(thread.send, reply)
                else:
                    await send_maybe_file(message.reply, reply, mention_author=False)
                await show_on_stream("discord", message.author.display_name, clean, reply)
                await voice_follow_up(message.guild, reply, dcfg.get("speakTextRepliesInVoice", False))
            return

    # ---------------- Slash commands ----------------

    @bot.tree.command(name="ask", description="Ask Steve a question")
    @app_commands.describe(question="What do you want to ask?")
    async def ask_cmd(interaction: discord.Interaction, question: str):
        await interaction.response.defer()
        dcfg = load_config().get("discord", {})
        thread_ids = channel_ids(dcfg, "threadReplyChannelIds")
        cid = interaction.channel_id

        # create the thread BEFORE asking the AI (same reasoning as
        # get_reply_thread above) so this first answer and every follow-up
        # message in the thread share the same conversation-history key
        thread = None
        if str(cid) in thread_ids and isinstance(interaction.channel, discord.TextChannel):
            try:
                thread = await interaction.channel.create_thread(
                    name=question[:90].strip() or "steve",
                    type=discord.ChannelType.public_thread, auto_archive_duration=1440)
                print(f"[discord] /ask created reply thread '{thread.name}' ({thread.id})")
            except discord.Forbidden:
                print("[discord] /ask thread reply failed: missing 'Create Public Threads' permission - "
                      "replying inline instead.")
            except Exception as e:
                print(f"[discord] /ask thread reply failed, replying inline instead: {e}")

        key_cid = thread.id if thread else cid
        prompt = f'[{interaction.user.display_name} asks via /ask]: {question}'
        conv = (f"guild:{interaction.guild_id}:{key_cid}" if interaction.guild_id
                else f"dm:{interaction.user.id}")
        sounds = await auto_sound_names(interaction.guild, dcfg)
        reply = await brain.ask(conv, prompt,
                                "discord_ask", interaction.user.display_name, sounds=sounds)
        if not reply:
            if thread:
                await interaction.followup.send(f"Answered in {thread.mention}", ephemeral=True)
                await send_maybe_file(thread.send, "(my AI brain is unreachable right now)")
            else:
                await interaction.followup.send("(my AI brain is unreachable right now)")
            return

        if thread:
            await interaction.followup.send(f"Answered in {thread.mention}", ephemeral=True)
            await send_maybe_file(thread.send, reply)
        else:
            await send_maybe_file(interaction.followup.send, reply)

        await show_on_stream("discord", interaction.user.display_name, question, reply)
        await voice_follow_up(interaction.guild, reply, dcfg.get("speakTextRepliesInVoice", False))

    @bot.tree.command(name="status", description="Show Steve's status")
    async def status_cmd(interaction: discord.Interaction):
        cfg = load_config()
        ai_cfg = cfg.get("ai", {})
        provider = ai_cfg.get("provider", "ollama")
        model = ai_cfg.get("claudeModel") if provider == "claude" else ai_cfg.get("model")
        vc = interaction.guild.voice_client if interaction.guild else None
        voice = f"in **{vc.channel.name}**, listening" if vc and vc.is_connected() \
            else "not in a voice channel"
        await interaction.response.send_message(
            f"Mode: **{state.profile_name}** | AI: {provider} ({model}) | Voice: {voice}",
            ephemeral=True)

    @bot.tree.command(name="help", description="What can Steve do?")
    async def help_cmd(interaction: discord.Interaction):
        cfg = load_config()
        dcfg = cfg.get("discord", {})
        always_here = home_for_guild(channel_ids(dcfg, "alwaysRespondChannelId"), interaction.guild)
        always_note = (f"\nIn <#{always_here[0]}> I answer every message, no need to say my name.\n"
                       if always_here else "\n")
        web_note = ('\nPaste a link and I\'ll read it, or say "look up X" / "search for X" and '
                    "I'll check the web.\n" if cfg.get("web", {}).get("enabled", True) else "\n")
        await interaction.response.send_message(
            "**Steve — IT Club assistant**\n"
            "Say my name or @ mention me in a channel and I'll answer. DM me to chat privately. "
            "In voice, say \"steve\" or \"hey steve\" before your question."
            f"{always_note}{web_note}\n"
            "/ask <question> — ask me anything, anywhere\n"
            "/poll <question> <options> — start a quick poll in this channel\n"
            "/status — what mode/model I'm running\n"
            "/join — pull me into your voice channel to listen and talk\n"
            "/leave — I'll head out of voice\n"
            "/soundboard [sound] — I'll play a soundboard sound in voice (blank = list them)\n"
            "/myinstants <sound> — I'll play any sound from myinstants.com in voice\n"
            "/hallucination — tell me to ignore a bad transcription\n\n"
            "Officer-only: /say, /mode, /addprompt, /tts, /randomsounds, /reset",
            ephemeral=True)

    @bot.tree.command(name="join", description="Steve joins your voice channel and starts listening")
    async def join_cmd(interaction: discord.Interaction):
        if interaction.user.voice is None:
            await interaction.response.send_message(
                "You need to be in a voice channel first!", ephemeral=True)
            return
        channel = interaction.user.voice.channel
        dcfg = load_config().get("discord", {})
        homes = home_for_guild(channel_ids(dcfg, "homeVoiceChannelId"), interaction.guild)
        if dcfg.get("onlyHomeChannels") and homes and str(channel.id) not in homes:
            await interaction.response.send_message(
                f"Steve only hangs out in <#{homes[0]}> — join him there!",
                ephemeral=True)
            return
        await interaction.response.defer()
        try:
            await voice_mgr.join(channel, bot)
            await interaction.followup.send(f"Joined **{channel.name}** — listening!")
        except Exception as e:
            print(f"[voice] join error: {e}")
            await interaction.followup.send("Failed to join — check bot permissions.")

    @bot.tree.command(name="leave", description="Steve leaves the voice channel")
    async def leave_cmd(interaction: discord.Interaction):
        if interaction.guild and interaction.guild.voice_client:
            await voice_mgr.leave(interaction.guild)
            await interaction.response.send_message("Left the voice channel.")
        else:
            await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)

    # ---------------- Soundboard ----------------
    # Steve plays sounds from the Discord soundboard in the voice channel he's
    # in - this server's own sounds plus Discord's built-in defaults. Discord
    # requires him to be connected, not muted/deafened/suppressed, and to have
    # the Speak + Use Soundboard permissions there.

    default_sounds = []           # Discord's built-in sounds, fetched once
    defaults_lock = asyncio.Lock()
    defaults_failed_at = None     # monotonic time the last fetch failed
    DEFAULTS_RETRY_SECONDS = 300

    async def available_sounds(guild):
        """This server's playable sounds first, then Discord's defaults. The
        defaults are fetched once (one request at a time; after a failure,
        not again for DEFAULTS_RETRY_SECONDS)."""
        nonlocal defaults_failed_at
        if not default_sounds:
            async with defaults_lock:
                retry_ok = (defaults_failed_at is None
                            or time.monotonic() - defaults_failed_at > DEFAULTS_RETRY_SECONDS)
                if not default_sounds and retry_ok:
                    try:
                        default_sounds.extend(await bot.fetch_soundboard_default_sounds())
                    except Exception as e:
                        defaults_failed_at = time.monotonic()
                        print(f"[soundboard] couldn't fetch Discord's default sounds: {e}")
        own = [s for s in getattr(guild, "soundboard_sounds", []) if s.available] if guild else []
        return own + default_sounds

    def voice_channel_in(guild):
        """The voice channel Steve is connected to in this server, or None."""
        vc = guild.voice_client if guild else None
        if vc and vc.is_connected() and isinstance(vc.channel, discord.VoiceChannel):
            return vc.channel
        return None

    async def send_sound(channel, sound, what):
        """Play `sound` in `channel`. Returns None, or the HTTPException
        (Forbidden = missing permission) so /soundboard can explain it."""
        try:
            await channel.send_sound(sound)
        except discord.HTTPException as e:
            print(f"[soundboard] {what} {sound.name} failed (needs Speak + Use Soundboard, "
                  f"and Steve not muted/deafened): {e}")
            return e
        print(f"[soundboard] {what}: {sound.name} in {channel.name}")
        return None

    # automatic sounds: while Steve is in voice, the AI gets the sound names
    # and may tag a spot in its reply with [sound: NAME] (see ai.sound_note) -
    # he then plays it. discord.autoSoundboard turns this off; at most one
    # automatic sound per server every discord.soundboardCooldownSeconds.
    auto_sound_at = {}   # guild id -> monotonic time of the last automatic sound

    async def auto_sound_names(guild, dcfg=None):
        """Sound names the AI may pick for a reply in this server, or None
        (auto sounds off, Steve not in voice there, or still cooling down)."""
        if dcfg is None:
            dcfg = load_config().get("discord", {})
        if not dcfg.get("autoSoundboard", True) or voice_channel_in(guild) is None:
            return None
        cooldown = float(dcfg.get("soundboardCooldownSeconds", 30))
        last = auto_sound_at.get(guild.id)
        if last is not None and time.monotonic() - last < cooldown:
            return None
        names = [s.name for s in await available_sounds(guild)]
        if dcfg.get("myInstants", True):
            names.append(myinstants.PREFIX)     # any MyInstants sound too
        return names or None

    async def play_auto_sound(guild, name):
        """Play the sound the AI picked (by exact name) in Steve's voice
        channel. A MyInstants pick isn't a soundboard sound: it's downloaded
        and its file returned, for Steve to play through his own connection."""
        channel = voice_channel_in(guild)
        if not name or channel is None:
            return None
        query = myinstants.query_of(name)
        if query is not None:
            try:
                instant, path = await asyncio.to_thread(myinstants.fetch, query)
            except Exception as e:
                print(f"[myinstants] AI picked {query!r} - couldn't get it: {e}")
                return None
            auto_sound_at[guild.id] = time.monotonic()
            print(f"[myinstants] auto-playing {instant.name!r} for {query!r}")
            return path
        picked = match_sound(await available_sounds(guild), name, fuzzy=False)
        if picked is None:
            print(f"[soundboard] AI picked unknown sound {name!r} - skipped")
            return None
        auto_sound_at[guild.id] = time.monotonic()
        await send_sound(channel, picked, "auto-played")
        return None

    async def voice_follow_up(guild, reply, speak_aloud):
        """After a text reply: read it out in voice if configured - its sound
        then plays at its spot in the speech - or else play the sound now,
        as the reply appears in chat."""
        if speak_aloud and guild is not None and guild.voice_client:
            voice_mgr.speak(guild.voice_client, reply)
        else:
            clip = await play_auto_sound(guild, getattr(reply, "sound", None))
            if clip and guild.voice_client:
                voice_mgr.queue_clip(guild.voice_client, clip)

    # random sounds: with discord.randomSoundboard on, Steve plays a random
    # soundboard sound every discord.randomSoundIntervalMinutes while he's in
    # voice with people. The first one comes one interval after he joins (or
    # after it's turned on); it waits while he's talking or the channel is
    # empty. Settings are read every tick, so changes apply right away.
    RANDOM_SOUND_TICK = 15        # seconds between checks
    MIN_RANDOM_INTERVAL = 0.5     # minutes - no faster than this
    random_sound_due = {}         # guild id -> monotonic time the next random sound is due

    def random_sound_interval(dcfg):
        try:
            minutes = float(dcfg.get("randomSoundIntervalMinutes", 10))
        except (TypeError, ValueError):
            minutes = 10.0
        return max(MIN_RANDOM_INTERVAL, minutes) * 60

    async def random_sound_tick(guilds=None, now=None):
        """One check of every server: play a random sound where one is due."""
        dcfg = load_config().get("discord", {})
        if not dcfg.get("randomSoundboard", False):
            random_sound_due.clear()                      # start fresh when turned on
            return
        interval = random_sound_interval(dcfg)
        now = time.monotonic() if now is None else now
        for guild in (bot.guilds if guilds is None else guilds):
            channel = voice_channel_in(guild)
            if channel is None:
                random_sound_due.pop(guild.id, None)      # start fresh when he's back
                continue
            due = random_sound_due.get(guild.id)
            if due is None or due > now + interval:       # just joined / interval shortened
                random_sound_due[guild.id] = now + interval
                continue
            if now < due or voice_mgr.speaking or not any(not m.bot for m in channel.members):
                continue                                  # not yet / try again next tick
            sounds = await available_sounds(guild)
            if sounds:
                random_sound_due[guild.id] = now + interval
                await send_sound(channel, random.choice(sounds), "random sound")

    @tasks.loop(seconds=RANDOM_SOUND_TICK)
    async def random_sound_loop():
        try:
            await random_sound_tick()
        except Exception as e:      # an exception would stop the loop for good
            print(f"[soundboard] random sound check failed: {e}")

    # test seams (the real wiring is the voice_mgr hooks below)
    bot.random_sound_tick = random_sound_tick
    bot.auto_sound_names = auto_sound_names
    bot.play_auto_sound = play_auto_sound
    voice_mgr.sound_names = auto_sound_names
    voice_mgr.play_sound = play_auto_sound

    @bot.tree.command(name="soundboard",
                      description="Steve plays a soundboard sound in his voice channel (blank = list them)")
    @app_commands.describe(sound="Which sound to play — leave blank to see them all")
    @app_commands.guild_only()
    async def soundboard_cmd(interaction: discord.Interaction, sound: str = ""):
        guild = interaction.guild
        sounds = await available_sounds(guild)

        if not sound.strip():
            if not sounds:
                await interaction.response.send_message("No soundboard sounds available.", ephemeral=True)
                return
            own = [sound_label(s) for s in sounds if isinstance(s, discord.SoundboardSound)]
            defaults = [sound_label(s) for s in sounds if not isinstance(s, discord.SoundboardSound)]
            parts = []
            if own:
                parts.append("**This server:** " + ", ".join(own))
            if defaults:
                parts.append("**Discord defaults:** " + ", ".join(defaults))
            text = "\n".join(parts) + "\n\nPlay one with `/soundboard <sound>`."
            await interaction.response.send_message(text[:DISCORD_SAFE_LEN], ephemeral=True)
            return

        channel = await channel_for_sound(interaction)
        if channel is None:
            return

        picked = match_sound(sounds, sound)
        if picked is None:
            await interaction.response.send_message(
                f'No sound called "{sound}". Use `/soundboard` with no sound to see the list.',
                ephemeral=True)
            return
        err = await send_sound(channel, picked, f"{interaction.user.display_name} played")
        if isinstance(err, discord.Forbidden):
            msg = ("I'm not allowed to use the soundboard here — I need the **Speak** and "
                   "**Use Soundboard** permissions in this channel.")
        elif err is not None:
            msg = "Couldn't play that — I can't be muted or deafened in the channel when I use the soundboard."
        else:
            msg = f"🔊 Played **{sound_label(picked)}**"
        await interaction.response.send_message(msg, ephemeral=True)

    @soundboard_cmd.autocomplete("sound")
    async def soundboard_autocomplete(interaction: discord.Interaction, current: str):
        current = current.lower()
        sounds = await available_sounds(interaction.guild)
        return [app_commands.Choice(name=sound_label(s)[:100], value=str(s.id))
                for s in sounds if current in s.name.lower()][:25]

    async def channel_for_sound(interaction):
        """Steve's voice channel if the user is in it with him; otherwise
        tells them why not and returns None."""
        channel = voice_channel_in(interaction.guild)
        if channel is None:
            await interaction.response.send_message(
                "I'm not in a voice channel — use `/join` first.", ephemeral=True)
            return None
        user_voice = getattr(interaction.user, "voice", None)
        if user_voice is None or user_voice.channel is None or user_voice.channel.id != channel.id:
            await interaction.response.send_message(
                f"Join me in **{channel.name}** to use the soundboard.", ephemeral=True)
            return None
        return channel

    @bot.tree.command(name="myinstants",
                      description="Steve plays any sound from myinstants.com in his voice channel")
    @app_commands.describe(sound="Search MyInstants (e.g. vine boom, bruh, sad violin)")
    @app_commands.guild_only()
    async def myinstants_cmd(interaction: discord.Interaction, sound: str):
        if await channel_for_sound(interaction) is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            instant, path = await asyncio.to_thread(myinstants.fetch, sound)
        except LookupError:
            await interaction.followup.send(f'No MyInstants sound found for "{sound}".', ephemeral=True)
            return
        except Exception as e:
            print(f"[myinstants] {interaction.user.display_name} asked for {sound!r}: {e}")
            await interaction.followup.send("Couldn't reach MyInstants right now — try again in a bit.",
                                            ephemeral=True)
            return
        voice_mgr.queue_clip(interaction.guild.voice_client, path)
        print(f"[myinstants] {interaction.user.display_name} played {instant.name!r}")
        await interaction.followup.send(f"🔊 Playing **{instant.name}**", ephemeral=True)

    @myinstants_cmd.autocomplete("sound")
    async def myinstants_autocomplete(interaction: discord.Interaction, current: str):
        if len(current.strip()) < 2:
            return []
        try:   # Discord gives autocomplete 3 seconds
            results = await asyncio.to_thread(myinstants.search, current, 2.5)
        except Exception:
            return []
        return [app_commands.Choice(name=i.name[:100], value=i.path)
                for i in results[:25] if len(i.path) <= 100]

    @bot.tree.command(name="hallucination",
                      description="Mark the last thing Steve heard from you (or a phrase) as noise to ignore")
    @app_commands.describe(phrase="Phrase to block — leave blank to use your last transcription")
    async def hallucination_cmd(interaction: discord.Interaction, phrase: str = ""):
        name = interaction.user.display_name
        target = phrase.strip() or voice_mgr.last_transcription.get(name, "")
        if not target:
            await interaction.response.send_message(
                "No recent transcription — speak first or give a phrase.", ephemeral=True)
            return
        voice_mgr.add_hallucination(target)
        await interaction.response.send_message(
            f'Got it — I\'ll ignore "{target}" from now on.', ephemeral=True)

    @bot.tree.command(name="poll", description="Create a quick poll in this channel")
    @app_commands.describe(question="The poll question", option1="First answer", option2="Second answer",
                            option3="Third answer (optional)", option4="Fourth answer (optional)",
                            hours="How long the poll runs, in hours (default 24)")
    async def poll_cmd(interaction: discord.Interaction, question: str, option1: str, option2: str,
                        option3: str = "", option4: str = "", hours: int = 24):
        await interaction.response.defer()
        duration = datetime.timedelta(hours=max(1, min(hours, 168)))
        poll = discord.Poll(question=question, duration=duration)
        poll.add_answer(text=option1)
        poll.add_answer(text=option2)
        if option3:
            poll.add_answer(text=option3)
        if option4:
            poll.add_answer(text=option4)
        try:
            await interaction.channel.send(poll=poll)
            await interaction.followup.send("Poll posted!", ephemeral=True)
        except Exception as e:
            print(f"[discord] poll error: {e}")
            await interaction.followup.send(
                "Couldn't post the poll — needs the 'Create Polls' permission and a recent discord.py.",
                ephemeral=True)

    def officer_only(interaction):
        if not is_admin(interaction.user.id):
            return False
        return True

    @bot.tree.command(name="say", description="(officer) Make Steve say something on the widget")
    @app_commands.describe(text="What Steve should say on the overlay")
    async def say_cmd(interaction: discord.Interaction, text: str):
        if not officer_only(interaction):
            await interaction.response.send_message("Officers only.", ephemeral=True)
            return
        await show_on_stream("say", "", "", text)
        await interaction.response.send_message(f"Posted: {text}", ephemeral=True)

    def _profile_names(cfg=None):
        """Every defined profile — the 'mode' key holds the default, not a profile."""
        profiles = (cfg or load_config()).get("profiles", {})
        return [name for name in profiles if name != "mode"]

    @bot.tree.command(name="addprompt",
                      description="(officer) Create or update a mode with a system prompt")
    @app_commands.describe(name="Mode name (e.g. meeting, casual, hackathon)",
                           prompt="The system prompt Steve uses in this mode")
    async def addprompt_cmd(interaction: discord.Interaction, name: str, prompt: str):
        if not officer_only(interaction):
            await interaction.response.send_message("Officers only.", ephemeral=True)
            return
        name = name.strip().lower()
        if not name or name == "mode":
            await interaction.response.send_message(
                'Pick a name other than "mode".', ephemeral=True)
            return
        existed = False

        def add(cfg):
            nonlocal existed
            profiles = cfg.setdefault("profiles", {})
            existed = name in profiles
            profiles.setdefault(name, {})["systemPrompt"] = prompt.strip()
        update_config(add)
        verb = "Updated" if existed else "Created"
        await interaction.response.send_message(
            f"{verb} mode **{name}** — switch to it with `/mode {name}`.", ephemeral=True)

    @bot.tree.command(name="mode", description="(officer) Switch Steve to a defined mode")
    @app_commands.describe(name="Which mode to switch to")
    async def mode_cmd(interaction: discord.Interaction, name: str):
        if not officer_only(interaction):
            await interaction.response.send_message("Officers only.", ephemeral=True)
            return
        name = name.strip().lower()
        names = _profile_names()
        if name not in names:
            available = ", ".join(sorted(names)) or "none defined yet"
            await interaction.response.send_message(
                f'No mode called **{name}**. Available: {available} '
                "(add one with `/addprompt`).", ephemeral=True)
            return
        state.mode = name
        await interaction.response.send_message(
            f"Mode set to **{name}**", ephemeral=True)

    @mode_cmd.autocomplete("name")
    async def mode_autocomplete(interaction: discord.Interaction, current: str):
        current = current.lower()
        return [app_commands.Choice(name=n, value=n)
                for n in sorted(_profile_names()) if current in n][:25]

    @bot.tree.command(name="randomsounds",
                      description="(officer) Turn random sound effects in voice on/off and set how often")
    @app_commands.describe(enabled="Play a random soundboard sound every so often while in voice",
                           minutes="How often, in minutes (leave blank to keep the current interval)")
    async def randomsounds_cmd(interaction: discord.Interaction, enabled: bool,
                               minutes: app_commands.Range[float, 0.5, 1440.0] = None):
        if not officer_only(interaction):
            await interaction.response.send_message("Officers only.", ephemeral=True)
            return

        def change(cfg):
            d = cfg.setdefault("discord", {})
            d["randomSoundboard"] = enabled
            if minutes is not None:
                d["randomSoundIntervalMinutes"] = minutes
        update_config(change)
        every = random_sound_interval(load_config().get("discord", {})) / 60
        every_txt = f"{every:g} minute" + ("" if every == 1 else "s")
        if enabled:
            msg = f"Random sound effects **on** — one every {every_txt} while I'm in voice."
        else:
            msg = f"Random sound effects **off** (interval stays {every_txt})."
        await interaction.response.send_message(msg, ephemeral=True)

    @bot.tree.command(name="tts", description="(officer) Switch Steve's speaking voice")
    @app_commands.describe(voice="better = Piper neural voice (local, downloads once), basic = the old robotic one")
    @app_commands.choices(voice=[
        app_commands.Choice(name="better (Piper neural voice, the default)", value="piper"),
        app_commands.Choice(name="basic (old robotic voice)", value="basic"),
    ])
    async def tts_cmd(interaction: discord.Interaction, voice: app_commands.Choice[str]):
        if not officer_only(interaction):
            await interaction.response.send_message("Officers only.", ephemeral=True)
            return
        update_config(lambda c: c.setdefault("voice", {}).update(ttsEngine=voice.value))
        note = ""
        if voice.value == "piper":
            voice_mgr.warm_up_tts()
            note = " The first time it downloads the voice (~60 MB), so give it a moment."
        await interaction.response.send_message(f"Voice set to **{voice.name}**.{note}", ephemeral=True)

    @bot.tree.command(name="reset", description="(officer) Clear Steve's conversation memory")
    @app_commands.describe(scope="Which memory to clear (default: everything)")
    @app_commands.choices(scope=[
        app_commands.Choice(name="everything (this server)", value="all"),
        app_commands.Choice(name="DMs", value="dm"),
        app_commands.Choice(name="Discord channels", value="guild"),
        app_commands.Choice(name="voice calls", value="voice"),
        app_commands.Choice(name="control panel chat", value="gui"),
    ])
    async def reset_cmd(interaction: discord.Interaction,
                        scope: app_commands.Choice[str] = None):
        if not officer_only(interaction):
            await interaction.response.send_message("Officers only.", ephemeral=True)
            return
        value = scope.value if scope else "all"
        gid = interaction.guild_id
        if gid:
            # in a server, only that server's memory is touched - never the
            # other server's (DMs and the control panel aren't per-server)
            scopes = {"all": [f"guild:{gid}", f"voice:{gid}"], "guild": [f"guild:{gid}"],
                      "voice": [f"voice:{gid}"], "dm": ["dm"], "gui": ["gui"]}[value]
            n = sum(brain.reset(sc) for sc in scopes)
        else:
            n = brain.reset(None if value == "all" else value)
        label = scope.name if scope else "everything"
        if gid and value in ("all", "guild", "voice"):
            label += " in this server"
        await interaction.response.send_message(
            f"Cleared **{label}** — {n} conversation(s) wiped.", ephemeral=True)

    return bot
