"""/soundboard: picking a sound from what the user typed, and labelling it."""

import asyncio
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from helpers import TempConfig

import state

import ai

try:
    import discord  # noqa: F401
    import discord_bot
    HAVE_DEPS = True
except Exception:          # discord.py / voice deps not installed
    HAVE_DEPS = False


class _Stub:
    mode = "casual"
    profile_name = "casual"


def sound(id, name, emoji=None):
    return NS(id=id, name=name, emoji=emoji, available=True)


def make_bot_and_guild(test, tweak=None, in_voice=True, people=True):
    """A bot (temp config) plus a fake server where Steve is in a voice
    channel with server sound "airhorn" and Discord default "cricket"."""
    tc = TempConfig(tweak)
    tc.start()
    test.addCleanup(tc.stop)
    with contextlib.redirect_stdout(io.StringIO()):
        bot = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
    bot.voice_mgr.speaking = False
    bot.fetch_soundboard_default_sounds = mock.AsyncMock(return_value=[sound(9, "cricket")])
    channel = mock.MagicMock(spec=discord.VoiceChannel)
    channel.name = "General"
    channel.send_sound = mock.AsyncMock()
    channel.members = [NS(bot=True)] + ([NS(bot=False)] if people else [])
    vc = NS(channel=channel, is_connected=lambda: in_voice)
    guild = NS(id=1, voice_client=vc, soundboard_sounds=[sound(5, "airhorn")])
    return bot, guild, channel


SOUNDS = [sound(1, "airhorn", "📢"), sound(2, "Cricket"), sound(3, "sad trombone")]


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class MatchSound(unittest.TestCase):
    def test_by_id(self):
        # autocomplete sends the sound's ID as the value
        self.assertEqual(discord_bot.match_sound(SOUNDS, "3").name, "sad trombone")

    def test_exact_name_case_insensitive(self):
        self.assertEqual(discord_bot.match_sound(SOUNDS, "cricket").id, 2)

    def test_exact_name_beats_substring(self):
        sounds = [sound(1, "horn blast"), sound(2, "horn")]
        self.assertEqual(discord_bot.match_sound(sounds, "horn").id, 2)

    def test_substring(self):
        self.assertEqual(discord_bot.match_sound(SOUNDS, "trom").id, 3)

    def test_no_match_or_blank(self):
        self.assertIsNone(discord_bot.match_sound(SOUNDS, "kazoo"))
        self.assertIsNone(discord_bot.match_sound(SOUNDS, "  "))
        self.assertIsNone(discord_bot.match_sound(SOUNDS, "999"))


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class SoundLabel(unittest.TestCase):
    def test_unicode_emoji_shown(self):
        self.assertEqual(discord_bot.sound_label(SOUNDS[0]), "📢 airhorn")

    def test_no_emoji(self):
        self.assertEqual(discord_bot.sound_label(SOUNDS[1]), "Cricket")

    def test_custom_emoji_hidden(self):
        custom = NS(id=123)
        self.assertEqual(discord_bot.sound_label(sound(4, "bonk", custom)), "bonk")


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class Registered(unittest.TestCase):
    def test_command_exists_with_autocomplete(self):
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()):
            bot = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
        cmd = bot.tree.get_command("soundboard")
        self.assertIsNotNone(cmd)
        self.assertFalse(cmd._params["sound"].required)
        self.assertIsNotNone(cmd._params["sound"].autocomplete)

    def test_randomsounds_command(self):
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()):
            bot = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
        cmd = bot.tree.get_command("randomsounds")
        self.assertTrue(cmd._params["enabled"].required)
        self.assertFalse(cmd._params["minutes"].required)
        self.assertEqual(cmd._params["minutes"].min_value, 0.5)


class SoundTag(unittest.TestCase):
    def tag(self, text):
        marked, name = ai.mark_sound_tag(text)
        return ai.unmark_sound(marked) + (name,)

    def test_tag_at_end_plays_after(self):
        self.assertEqual(self.tag("Nailed it! [sound: airhorn]"), ("Nailed it!", None, "airhorn"))

    def test_tag_mid_reply_keeps_its_spot(self):
        text, at, name = self.tag("And the winner is... [sound: drumroll] Sam!")
        self.assertEqual(text, "And the winner is... Sam!")
        self.assertEqual(text[:at], "And the winner is...")
        self.assertEqual(name, "drumroll")

    def test_tag_at_start_plays_first(self):
        self.assertEqual(self.tag("[sound: airhorn] We did it!"), ("We did it!", 0, "airhorn"))

    def test_spacing_and_case(self):
        self.assertEqual(self.tag("ok [ SOUND :  sad trombone ] "), ("ok", None, "sad trombone"))

    def test_no_tag(self):
        self.assertEqual(self.tag("just text"), ("just text", None, None))

    def test_only_first_sound_kept_but_all_tags_removed(self):
        self.assertEqual(self.tag("a [sound: x] b [sound: y]"), ("a b", 1, "x"))

    def test_note_lists_names(self):
        note = ai.sound_note(["airhorn", "cricket"])
        self.assertIn("airhorn, cricket", note)
        self.assertIn("[sound: NAME]", note)


class _State:
    mode = "casual"
    profile_name = "casual"

    def system_prompt(self, cfg):
        return "You are Steve."


class BrainSounds(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, fname in (("MEMORY_PATH", "memory.json"), ("USAGE_PATH", "claude_usage.json")):
            p = mock.patch.object(ai, name, Path(tmp.name) / fname)
            p.start()
            self.addCleanup(p.stop)

    def ask(self, model_reply, sounds):
        brain = ai.Brain(_State())
        with TempConfig(lambda c: c["ai"].update(provider="ollama", summarizeHistory=False)), \
                contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("web.tools_enabled", return_value=False), \
                mock.patch.object(ai.Brain, "_ollama_reply", return_value=model_reply) as oll:
            reply = brain._ask_sync("voice:1", "[Sam says in the voice call]: I fixed it!", sounds)
        return reply, brain, oll.call_args.args[1]

    def test_picked_sound_is_returned_and_kept_out_of_text_and_memory(self):
        reply, brain, system = self.ask("Finally! [sound: airhorn]", ["airhorn", "cricket"])
        self.assertEqual(reply, "Finally!")
        self.assertEqual(reply.sound, "airhorn")
        self.assertIn("airhorn, cricket", system)
        self.assertNotIn("[sound", str(brain.histories["voice:1"]))

    def test_mid_reply_spot_survives_cleanup(self):
        reply, _, _ = self.ask("[Steve says]: Drumroll... [sound: drumroll] it works!", ["drumroll"])
        self.assertEqual(reply, "Drumroll... it works!")
        self.assertEqual(reply[:reply.sound_at], "Drumroll...")

    def test_sound_before_a_stripped_offer_plays_at_the_end(self):
        reply, _, _ = self.ask("Fixed! [sound: airhorn] Let me know if you need anything else.",
                               ["airhorn"])
        self.assertEqual(reply, "Fixed!")
        self.assertEqual((reply.sound, reply.sound_at), ("airhorn", None))

    def test_no_sounds_offered_means_no_note_and_no_sound(self):
        reply, _, system = self.ask("Nice. [sound: airhorn]", None)
        self.assertEqual(reply, "Nice.")
        self.assertIsNone(reply.sound)
        self.assertNotIn("soundboard", system)


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class AutoPlay(unittest.TestCase):
    """bot.auto_sound_names / bot.play_auto_sound with a fake server."""

    def make(self, tweak=None, in_voice=True):
        return make_bot_and_guild(self, tweak, in_voice=in_voice)

    def run_(self, coro):
        with contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(coro)

    def test_offers_server_and_default_sounds_when_in_voice(self):
        bot, guild, _ = self.make()
        self.assertEqual(self.run_(bot.auto_sound_names(guild)), ["airhorn", "cricket", "myinstants:"])

    def test_nothing_offered_when_not_in_voice_or_turned_off(self):
        bot, guild, _ = self.make(in_voice=False)
        self.assertIsNone(self.run_(bot.auto_sound_names(guild)))
        bot, guild, _ = self.make(lambda c: c["discord"].update(autoSoundboard=False))
        self.assertIsNone(self.run_(bot.auto_sound_names(guild)))

    def test_plays_pick_then_cools_down(self):
        bot, guild, channel = self.make()
        self.run_(bot.play_auto_sound(guild, "Airhorn"))
        self.assertEqual(channel.send_sound.await_args.args[0].id, 5)
        # one automatic sound per cooldown: no sounds offered right after
        self.assertIsNone(self.run_(bot.auto_sound_names(guild)))

    def test_unknown_or_missing_pick_plays_nothing(self):
        bot, guild, channel = self.make()
        self.run_(bot.play_auto_sound(guild, "air"))    # no fuzzy matching for the AI's picks
        self.run_(bot.play_auto_sound(guild, None))
        channel.send_sound.assert_not_awaited()

    def test_failed_default_sounds_fetch_is_not_retried_every_call(self):
        bot, guild, _ = self.make()
        bot.fetch_soundboard_default_sounds = mock.AsyncMock(side_effect=OSError("offline"))
        for _ in range(3):
            self.assertEqual(self.run_(bot.auto_sound_names(guild)), ["airhorn", "myinstants:"])
        bot.fetch_soundboard_default_sounds.assert_awaited_once()


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class RandomSounds(unittest.TestCase):
    """bot.random_sound_tick: a random sound every interval while in voice."""

    def make(self, enabled=True, minutes=10, in_voice=True, people=True):
        def tweak(c):
            c["discord"].update(randomSoundboard=enabled, randomSoundIntervalMinutes=minutes)
        self.bot, self.guild, self.channel = make_bot_and_guild(
            self, tweak, in_voice=in_voice, people=people)

    def tick(self, now):
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(self.bot.random_sound_tick([self.guild], now=now))
        return self.channel.send_sound.await_count

    def test_plays_once_per_interval(self):
        self.make(minutes=10)
        self.assertEqual(self.tick(0), 0)          # joined: first one is an interval away
        self.assertEqual(self.tick(599), 0)
        self.assertEqual(self.tick(600), 1)
        self.assertIn(self.channel.send_sound.await_args.args[0].name, {"airhorn", "cricket"})
        self.assertEqual(self.tick(900), 1)
        self.assertEqual(self.tick(1200), 2)

    def test_off_when_toggled_off(self):
        self.make(enabled=False)
        for t in (0, 600, 1200):
            self.assertEqual(self.tick(t), 0)

    def test_off_by_default(self):
        from helpers import EXAMPLE
        self.assertIs(EXAMPLE["discord"]["randomSoundboard"], False)
        self.make()
        # an older config.json that doesn't have the setting at all
        state.update_config(lambda c: c["discord"].pop("randomSoundboard"))
        for t in (0, 600, 1200):
            self.assertEqual(self.tick(t), 0)

    def test_not_in_voice_or_empty_channel_plays_nothing(self):
        self.make(in_voice=False)
        self.assertEqual(self.tick(0) + self.tick(10_000), 0)
        self.make(people=False)
        self.assertEqual(self.tick(0) + self.tick(10_000), 0)

    def test_waits_while_steve_is_talking(self):
        self.make(minutes=1)
        self.tick(0)
        self.bot.voice_mgr.speaking = True
        self.assertEqual(self.tick(60), 0)
        self.bot.voice_mgr.speaking = False
        self.assertEqual(self.tick(75), 1)

    def test_shortened_interval_applies_right_away(self):
        self.make(minutes=60)
        self.tick(0)                               # next one due in an hour
        state.update_config(lambda c: c["discord"].update(randomSoundIntervalMinutes=1))
        self.assertEqual(self.tick(30), 0)         # re-timed to one minute from now
        self.assertEqual(self.tick(90), 1)

    def test_interval_has_a_floor(self):
        self.make(minutes=0)
        self.tick(0)
        self.assertEqual(self.tick(10), 0)         # floor is 30 seconds
        self.assertEqual(self.tick(30), 1)


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class SpeechOrder(unittest.TestCase):
    """VoiceManager.speak queues the sound at its spot in the speech."""

    def setUp(self):
        import queue
        import voice
        self.voice = voice
        tc = TempConfig()
        tc.start()
        self.addCleanup(tc.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            self.vm = voice.VoiceManager(_Stub(), None, None)
        self.vm._tts_queue = queue.Queue()      # the TTS thread keeps waiting on the old one
        self.vm.play_sound = mock.AsyncMock()
        self.vc = NS(is_connected=lambda: True)

    def queued(self, reply):
        self.vm.speak(self.vc, reply)
        out = []
        while not self.vm._tts_queue.empty():
            item, _ = self.vm._tts_queue.get()
            out.append(("SOUND", item.pause) if isinstance(item, self.voice.SoundCue) else item)
        return out

    def reply(self, text, sound=None, at=None):
        r = ai.Reply(text)
        r.sound, r.sound_at = sound, at
        return r

    def test_sound_after_speech_by_default(self):
        self.assertEqual(self.queued(self.reply("Nailed it!", "airhorn")),
                         ["Nailed it!", ("SOUND", 0)])

    def test_sound_mid_speech_pauses_before_the_rest(self):
        r = self.reply("The winner is... Sam!", "drumroll", 16)
        self.assertEqual(self.queued(r), ["The winner is...", ("SOUND", self.voice.SOUND_GAP), "Sam!"])

    def test_sound_first(self):
        self.assertEqual(self.queued(self.reply("We did it!", "airhorn", 0)),
                         [("SOUND", self.voice.SOUND_GAP), "We did it!"])

    def test_plain_text_has_no_sound(self):
        self.assertEqual(self.queued("hello"), ["hello"])
        self.assertEqual(self.queued(self.reply("hello")), ["hello"])


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class PlayCue(unittest.IsolatedAsyncioTestCase):
    async def test_cue_plays_on_the_bot_loop_from_the_tts_thread(self):
        import voice
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()):
            vm = voice.VoiceManager(_Stub(), None, None)
        vm.loop = asyncio.get_running_loop()
        vm.play_sound = mock.AsyncMock()
        guild = NS(id=1)
        vc = NS(is_connected=lambda: True, guild=guild)
        await asyncio.to_thread(vm._play_cue, voice.SoundCue("airhorn"), vc)
        vm.play_sound.assert_awaited_once_with(guild, "airhorn")


if __name__ == "__main__":
    unittest.main()
