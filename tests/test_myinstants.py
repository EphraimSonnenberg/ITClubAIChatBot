"""MyInstants sounds: search parsing, downloads, the AI's picks and playback."""

import asyncio
import contextlib
import io
import os
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from helpers import TempConfig

import ai
import myinstants

try:
    import discord  # noqa: F401
    import discord_bot
    import voice
    from test_soundboard import _Stub, make_bot_and_guild
    HAVE_DEPS = True
except Exception:          # discord.py / voice deps not installed
    HAVE_DEPS = False


# trimmed from a real https://www.myinstants.com/en/search/?name=vine+boom page
PAGE = """
<div class="instant">
<button class="small-button" onclick="play('/media/sounds/vine-boom.mp3', 'loader-81126', 'vine-boom-sound-70972')" title="Play VINE BOOM SOUND sound" type="button"></button>
<div id="loader-81126" class="loader"></div>
<a href="/en/instant/vine-boom-sound-70972/" class="instant-link link-secondary">VINE BOOM SOUND</a>
</div>
<div class="instant">
<button class="small-button" onclick="play('/media/sounds/bruh-sound-effect_WstdzdM.mp3', 'loader-297229', 'bruh')" type="button"></button>
<a href="/en/instant/bruh/" class="instant-link link-secondary">BRUH &amp; more</a>
</div>
<div class="instant">
<button class="small-button" onclick="play('/media/../../etc/passwd', 'x', 'y')" type="button"></button>
<a href="/en/instant/evil/" class="instant-link link-secondary">not a sound</a>
</div>
"""


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Parsing(unittest.TestCase):
    def test_results_pair_each_sound_with_its_title(self):
        self.assertEqual(myinstants.parse_results(PAGE), [
            myinstants.Instant("VINE BOOM SOUND", "/media/sounds/vine-boom.mp3"),
            myinstants.Instant("BRUH & more", "/media/sounds/bruh-sound-effect_WstdzdM.mp3"),
        ])

    def test_query_of(self):
        self.assertEqual(myinstants.query_of("myinstants: vine boom"), "vine boom")
        self.assertEqual(myinstants.query_of("MyInstants:bruh"), "bruh")
        self.assertIsNone(myinstants.query_of("myinstants:  "))
        self.assertIsNone(myinstants.query_of("airhorn"))
        self.assertIsNone(myinstants.query_of(None))

    def test_only_mp3s_under_media_sounds_are_sound_paths(self):
        self.assertTrue(myinstants.is_sound_path("/media/sounds/vine-boom.mp3"))
        for bad in ("/media/sounds/../x.mp3", "https://evil.example/x.mp3", "/media/sounds/x.exe",
                    "/media/images/x.mp3", "", None):
            self.assertFalse(myinstants.is_sound_path(bad), bad)


class Downloads(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        myinstants._searches.clear()

    def test_downloads_once_then_uses_the_cache(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(b"ID3data")) as get:
            a = myinstants.download("/media/sounds/vine-boom.mp3", self.dir.name)
            b = myinstants.download("/media/sounds/vine-boom.mp3", self.dir.name)
        self.assertEqual(a, b)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0].full_url,
                         "https://www.myinstants.com/media/sounds/vine-boom.mp3")
        with open(a, "rb") as f:
            self.assertEqual(f.read(), b"ID3data")

    def test_too_big_is_refused_and_leaves_nothing_behind(self):
        big = FakeResponse(b"x" * (myinstants.MAX_BYTES + 10))
        with mock.patch("urllib.request.urlopen", return_value=big):
            with self.assertRaises(ValueError):
                myinstants.download("/media/sounds/song.mp3", self.dir.name)
        self.assertEqual(os.listdir(self.dir.name), [])

    def test_never_downloads_other_paths(self):
        with mock.patch("urllib.request.urlopen") as get:
            with self.assertRaises(ValueError):
                myinstants.download("/media/../../secret.mp3", self.dir.name)
        get.assert_not_called()

    def test_fetch_takes_the_top_search_result(self):
        responses = [FakeResponse(PAGE.encode()), FakeResponse(b"ID3")]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as get:
            instant, path = myinstants.fetch("Vine  Boom", self.dir.name)
        self.assertEqual(instant.name, "VINE BOOM SOUND")
        self.assertTrue(path.endswith("vine-boom.mp3"))
        self.assertIn("name=vine+boom", get.call_args_list[0].args[0].full_url)

    def test_fetch_nothing_found(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(b"<html></html>")):
            with self.assertRaises(LookupError):
                myinstants.fetch("zzzz no such sound", self.dir.name)

    def test_searches_are_cached(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(PAGE.encode())) as get:
            myinstants.search("vine boom")
            myinstants.search("VINE boom ")
        self.assertEqual(get.call_count, 1)


class SoundNote(unittest.TestCase):
    def test_discord_sounds_and_myinstants(self):
        note = ai.sound_note(["airhorn", ai.MYINSTANTS])
        self.assertIn("this list: airhorn.", note)
        self.assertIn("[sound: myinstants: SEARCH WORDS]", note)
        self.assertNotIn("myinstants:,", note)

    def test_only_myinstants(self):
        note = ai.sound_note([ai.MYINSTANTS])
        self.assertNotIn("this list", note)
        self.assertIn("To play one, write [sound: myinstants: SEARCH WORDS] to play any sound", note)

    def test_no_myinstants(self):
        self.assertNotIn("MyInstants", ai.sound_note(["airhorn"]))


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class AutoPick(unittest.TestCase):
    def run_(self, coro):
        with contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(coro)

    def test_offered_even_without_discord_sounds(self):
        bot, guild, _ = make_bot_and_guild(self)
        guild.soundboard_sounds = []
        bot.fetch_soundboard_default_sounds = mock.AsyncMock(return_value=[])
        self.assertEqual(self.run_(bot.auto_sound_names(guild)), ["myinstants:"])

    def test_toggle_off(self):
        bot, guild, _ = make_bot_and_guild(self, lambda c: c["discord"].update(myInstants=False))
        self.assertNotIn("myinstants:", self.run_(bot.auto_sound_names(guild)))

    def test_pick_returns_the_clip_and_cools_down(self):
        bot, guild, channel = make_bot_and_guild(self)
        clip = (myinstants.Instant("Vine", "/media/sounds/vine-boom.mp3"), "/cache/vine-boom.mp3")
        with mock.patch.object(myinstants, "fetch", return_value=clip) as fetch:
            self.assertEqual(self.run_(bot.play_auto_sound(guild, "myinstants: vine boom")),
                             "/cache/vine-boom.mp3")
        fetch.assert_called_once_with("vine boom")
        channel.send_sound.assert_not_awaited()          # not Discord's soundboard
        self.assertIsNone(self.run_(bot.auto_sound_names(guild)))

    def test_failed_pick_plays_nothing(self):
        bot, guild, _ = make_bot_and_guild(self)
        with mock.patch.object(myinstants, "fetch", side_effect=OSError("offline")):
            self.assertIsNone(self.run_(bot.play_auto_sound(guild, "myinstants: vine boom")))
        self.assertIsNotNone(self.run_(bot.auto_sound_names(guild)))   # no cooldown

    def test_command_registered_with_autocomplete(self):
        bot, _, _ = make_bot_and_guild(self)
        cmd = bot.tree.get_command("myinstants")
        self.assertTrue(cmd._params["sound"].required)
        self.assertIsNotNone(cmd._params["sound"].autocomplete)


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class ClipPlayback(unittest.IsolatedAsyncioTestCase):
    def make(self, tweak=None):
        tc = TempConfig(tweak)
        tc.start()
        self.addCleanup(tc.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            vm = voice.VoiceManager(_Stub(), None, None)
        vm.loop = asyncio.get_running_loop()
        vm._play_file = mock.Mock()
        return vm, NS(is_connected=lambda: True, guild=NS(id=1))

    async def test_returned_clip_plays_in_the_cue_slot(self):
        vm, vc = self.make()
        vm.play_sound = mock.AsyncMock(return_value="/cache/vine-boom.mp3")
        with mock.patch("time.sleep") as sleep:
            await asyncio.to_thread(vm._play_cue, voice.SoundCue("myinstants: vine boom", pause=2), vc)
        vm._play_file.assert_called_once_with("/cache/vine-boom.mp3", vc, options="-t 10 -af volume=0.5")
        sleep.assert_not_called()                         # the clip's own length is the wait

    async def test_soundboard_cue_still_pauses(self):
        vm, vc = self.make()
        vm.play_sound = mock.AsyncMock(return_value=None)
        with mock.patch("time.sleep") as sleep:
            await asyncio.to_thread(vm._play_cue, voice.SoundCue("airhorn", pause=2), vc)
        vm._play_file.assert_not_called()
        sleep.assert_called_once_with(2)

    async def test_clip_options_follow_config_and_stay_in_range(self):
        self.assertEqual(voice.clip_options({"myInstantsMaxSeconds": 4, "myInstantsVolume": 1}),
                         "-t 4 -af volume=1")
        self.assertEqual(voice.clip_options({"myInstantsMaxSeconds": 999, "myInstantsVolume": 50}),
                         "-t 60 -af volume=2")
        self.assertEqual(voice.clip_options({"myInstantsMaxSeconds": "x"}), "-t 10 -af volume=0.5")

    async def test_queue_clip_goes_through_the_tts_queue(self):
        vm, vc = self.make()
        vm._tts_queue = mock.Mock()
        vm.queue_clip(vc, "/cache/a.mp3")
        item, where = vm._tts_queue.put.call_args.args[0]
        self.assertIsInstance(item, voice.ClipCue)
        self.assertEqual((item.path, where), ("/cache/a.mp3", vc))


if __name__ == "__main__":
    unittest.main()
