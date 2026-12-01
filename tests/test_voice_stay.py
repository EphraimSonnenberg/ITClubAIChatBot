"""Voice: Steve waits in his home channel even when it's empty, goes back
home when a channel he was pulled into empties, and the one reconnect loop
per server never drags him back to an old channel."""

import asyncio
import contextlib
import io
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from helpers import TempConfig

try:
    import discord
    import discord_bot
    import voice
    HAVE_DEPS = True
except Exception:
    HAVE_DEPS = False

GANG = 1447772822159229031
_real_sleep = asyncio.sleep


async def _fast_sleep(_seconds):
    await _real_sleep(0)


class FakeVC:
    def __init__(self, channel, bot):
        self.channel, self.guild, self.bot = channel, channel.guild, bot
        self.connected = True

    def is_connected(self):
        return self.connected

    def listen(self, sink):
        pass

    async def disconnect(self, force=False):
        self.connected = False
        if self in self.bot.voice_clients:
            self.bot.voice_clients.remove(self)


class _Stub:
    mode = "casual"
    profile_name = "casual"


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class ReconnectLoop(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tc = TempConfig().start()
        with contextlib.redirect_stdout(io.StringIO()):
            self.vm = voice.VoiceManager(_Stub(), None, None)
        self.bot = NS(voice_clients=[], user=NS(id=1), loop=asyncio.get_running_loop())
        self.guild = NS(id=GANG, name="The Gang")
        self.connects = []
        for p in (mock.patch.object(voice, "TranscriptionSink"),
                  mock.patch.object(voice.asyncio, "sleep", _fast_sleep),
                  # don't download/load the real voice and speech models
                  mock.patch.object(self.vm, "warm_up_tts"),
                  mock.patch.object(self.vm, "warm_up_stt")):
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self):
        await self.vm.leave(NS(id=GANG, voice_client=None))
        for t in self.vm._loops.values():
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self.tc.stop()

    def chan(self, cid, name):
        ch = mock.MagicMock()
        ch.id, ch.name, ch.guild = cid, name, self.guild
        ch.edit = mock.AsyncMock()

        async def connect(cls=None):
            vc = FakeVC(ch, self.bot)
            self.bot.voice_clients.append(vc)
            self.connects.append(name)
            return vc
        ch.connect = connect
        return ch

    async def spin(self, n=30):
        for _ in range(n):
            await _real_sleep(0)

    async def test_drop_reconnects_to_latest_channel_not_old_one(self):
        brazil, lounge = self.chan(1, "brazil"), self.chan(2, "Lounge")
        with contextlib.redirect_stdout(io.StringIO()):
            await self.vm.join(brazil, self.bot)
            await self.vm.join(lounge, self.bot)
            self.assertEqual(len(self.vm._loops), 1)             # one loop for the server
            await self.spin()
            self.bot.voice_clients[0].connected = False           # connection drops
            self.bot.voice_clients.clear()
            await self.spin()
        self.assertEqual(self.connects, ["brazil", "Lounge", "Lounge"])

    async def test_no_ping_pong_between_channels(self):
        brazil, lounge = self.chan(1, "brazil"), self.chan(2, "Lounge")
        with contextlib.redirect_stdout(io.StringIO()):
            await self.vm.join(brazil, self.bot)
            await self.vm.join(lounge, self.bot)
            await self.spin(100)
        self.assertEqual(self.connects, ["brazil", "Lounge"])    # nobody yanked him back

    async def test_dragged_by_a_user_becomes_the_target(self):
        brazil, o_bloc = self.chan(1, "brazil"), self.chan(3, "O-Bloc")
        with contextlib.redirect_stdout(io.StringIO()):
            await self.vm.join(brazil, self.bot)
            self.bot.voice_clients[0].channel = o_bloc            # someone drags Steve
            await self.spin()
        self.assertIs(self.vm.targets[GANG], o_bloc)

    async def test_leave_stops_the_loop(self):
        brazil = self.chan(1, "brazil")
        with contextlib.redirect_stdout(io.StringIO()):
            await self.vm.join(brazil, self.bot)
            await self.vm.leave(NS(id=GANG, voice_client=None))
            self.bot.voice_clients.clear()
            await self.spin()
        self.assertEqual(self.connects, ["brazil"])
        self.assertTrue(self.vm._loops[GANG].done())


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class EmptyChannel(unittest.TestCase):
    def run_event(self, in_channel_id, humans, auto_join=True, homes="500"):
        def tweak(c):
            c["discord"].update(autoJoinVoice=auto_join,
                                servers={str(GANG): {"homeVoiceChannelId": homes}})
        home = mock.MagicMock(spec=discord.VoiceChannel)
        home.id, home.name = 500, "brazil"
        members = [NS(bot=False)] * humans + [NS(bot=True)]
        vc = NS(is_connected=lambda: True, channel=NS(id=in_channel_id, name="Lounge", members=members))
        guild = NS(id=GANG, voice_client=vc, channels=[NS(id=500), NS(id=501)],
                   get_channel=lambda i: home if i == 500 else None)
        out = io.StringIO()
        with TempConfig(tweak), contextlib.redirect_stdout(out):
            bot = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
            bot.voice_mgr.join = mock.AsyncMock()
            bot.voice_mgr.leave = mock.AsyncMock()
            asyncio.run(bot.on_voice_state_update(NS(guild=guild), None, None))
        return bot.voice_mgr, home, out.getvalue()

    def test_stays_in_empty_home_channel(self):
        vm, _, _ = self.run_event(500, humans=0)
        vm.leave.assert_not_awaited()
        vm.join.assert_not_awaited()

    def test_goes_home_when_other_channel_empties(self):
        vm, home, out = self.run_event(501, humans=0)
        vm.join.assert_awaited_once()
        self.assertIs(vm.join.await_args.args[0], home)
        vm.leave.assert_not_awaited()
        self.assertIn("going back to brazil", out)

    def test_people_still_there_nothing_happens(self):
        vm, _, _ = self.run_event(501, humans=2)
        vm.join.assert_not_awaited()
        vm.leave.assert_not_awaited()

    def test_leaves_when_no_home_or_auto_join_off(self):
        vm, _, _ = self.run_event(501, humans=0, homes="")
        vm.leave.assert_awaited_once()
        vm, _, _ = self.run_event(500, humans=0, auto_join=False)
        vm.leave.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
