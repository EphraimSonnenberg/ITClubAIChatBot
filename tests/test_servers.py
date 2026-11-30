"""Per-server channel settings (discord.servers): reading them, migrating
the old comma-separated settings, the admin UI endpoints, and moving
Steve to a newly configured voice channel."""

import asyncio
import contextlib
import copy
import io
import json
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from helpers import TempConfig

import state
from state import channel_ids, migrate_to_servers, server_prompt

GANG, CLUB = "1447772822159229031", "1528901596669280457"
CHANNEL_GUILD = {
    "1529203346429444288": CLUB, "1576752816381493328": GANG,       # voice
    "1528928098483961896": CLUB, "1557577761906888785": GANG,       # always-on
    "1528902723070857358": CLUB, "1528902745044553850": CLUB,       # thread replies
    "1528902769875091549": CLUB, "1528902799369437315": CLUB,
}

# the live config before this change, flat and mixed across servers
LIVE_FLAT = {
    "homeTextChannelId": "",
    "homeVoiceChannelId": "1529203346429444288,1576752816381493328",
    "alwaysRespondChannelId": "1528928098483961896,1557577761906888785",
    "threadReplyChannelIds": ["1528902723070857358", "1528902745044553850",
                              "1528902769875091549", "1528902799369437315"],
    "guildPrompts": {GANG: "SARCASTIC"},
}


class Reading(unittest.TestCase):
    def test_channel_ids_across_servers_and_flat(self):
        d = {"servers": {GANG: {"threadReplyChannelIds": ["1", "2"], "homeVoiceChannelId": "9"},
                         CLUB: {"threadReplyChannelIds": ["3"]}},
             "threadReplyChannelIds": ["2", "4"]}
        self.assertEqual(channel_ids(d, "threadReplyChannelIds"), ["1", "2", "3", "4"])
        self.assertEqual(channel_ids(d, "homeVoiceChannelId"), ["9"])
        self.assertEqual(channel_ids({}, "homeVoiceChannelId"), [])
        self.assertEqual(channel_ids({"servers": "junk"}, "homeVoiceChannelId"), [])

    def test_server_prompt(self):
        d = {"servers": {GANG: {"systemPrompt": "NEW"}}, "guildPrompts": {GANG: "OLD", CLUB: "CLUBOLD"}}
        self.assertEqual(server_prompt(d, GANG), "NEW")
        self.assertEqual(server_prompt(d, CLUB), "CLUBOLD")     # not migrated yet: still works
        self.assertEqual(server_prompt(d, None), "")
        self.assertEqual(server_prompt({"servers": {GANG: {"systemPrompt": "  "}}}, GANG), "")


class Migration(unittest.TestCase):
    def migrate(self, d):
        return migrate_to_servers(d, CHANNEL_GUILD.get,
                                  {GANG: "The Gang", CLUB: "MHS ICT Club"}.get)

    def test_live_config_migrates_cleanly(self):
        d = copy.deepcopy(LIVE_FLAT)
        moved = self.migrate(d)
        self.assertEqual(d["servers"], {
            CLUB: {"name": "MHS ICT Club", "homeVoiceChannelId": "1529203346429444288",
                   "alwaysRespondChannelId": "1528928098483961896",
                   "threadReplyChannelIds": LIVE_FLAT["threadReplyChannelIds"]},
            GANG: {"name": "The Gang", "homeVoiceChannelId": "1576752816381493328",
                   "alwaysRespondChannelId": "1557577761906888785", "systemPrompt": "SARCASTIC"},
        })
        self.assertEqual(d["homeVoiceChannelId"], "")
        self.assertEqual(d["alwaysRespondChannelId"], "")
        self.assertEqual(d["threadReplyChannelIds"], [])
        self.assertEqual(d["guildPrompts"], {})
        self.assertEqual(len(moved), 9)
        # nothing changes about what's active
        for f in ("homeVoiceChannelId", "alwaysRespondChannelId", "threadReplyChannelIds"):
            self.assertEqual(sorted(channel_ids(d, f)), sorted(channel_ids(LIVE_FLAT, f)), f)
        self.assertEqual(server_prompt(d, GANG), "SARCASTIC")

    def test_migration_is_idempotent(self):
        d = copy.deepcopy(LIVE_FLAT)
        self.migrate(d)
        once = copy.deepcopy(d)
        self.assertEqual(self.migrate(d), [])
        self.assertEqual(d, once)

    def test_unknown_channels_stay_flat(self):
        d = {"homeVoiceChannelId": "1529203346429444288,999", "threadReplyChannelIds": ["888"]}
        self.migrate(d)
        self.assertEqual(d["homeVoiceChannelId"], "999")
        self.assertEqual(d["threadReplyChannelIds"], ["888"])
        self.assertIn("999", channel_ids(d, "homeVoiceChannelId"))

    def test_second_voice_channel_in_same_server_stays_visible(self):
        d = {"homeVoiceChannelId": "1528928098483961896,1529203346429444288"}   # both CLUB
        self.migrate(d)
        self.assertEqual(d["servers"][CLUB]["homeVoiceChannelId"], "1528928098483961896")
        self.assertEqual(d["homeVoiceChannelId"], "1529203346429444288")


try:
    import widget_server
    HAVE_WS = True
except ImportError:
    HAVE_WS = False

TOKEN = "tok-123"


@unittest.skipUnless(HAVE_WS, "widget_server deps missing")
class AdminApi(unittest.TestCase):
    def setUp(self):
        import socket
        import threading
        self.tc = TempConfig(lambda c: (c["widget"].update(adminToken=TOKEN),
                                        c["discord"].update(copy.deepcopy(LIVE_FLAT)))).start()
        self.addCleanup(self.tc.stop)
        self.loop = asyncio.new_event_loop()
        t = threading.Thread(target=self.loop.run_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (self.loop.call_soon_threadsafe(self.loop.stop), t.join(5), self.loop.close()))
        self.synced = []

        async def info():
            return [{"id": GANG, "name": "The Gang", "text": [{"id": "1557577761906888785", "name": "chat",
                                                                "category": ""}], "voice": []}]

        async def synced():
            self.synced.append(True)
        ctx = widget_server.ControlContext(NS(mode="casual", profile_name="casual"), None, None, self.loop)
        ctx.discord_ready = lambda: True
        ctx.discord_info = info
        ctx.on_servers_saved = synced
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        with contextlib.redirect_stdout(io.StringIO()):
            self.server = widget_server.start_http_server(self.port, ctx)
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.ctx = ctx

    def req(self, path, body=None):
        import urllib.error
        import urllib.request
        h = {"X-Admin-Token": TOKEN}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, None

    def test_discord_endpoint_lists_channels_and_needs_token(self):
        import urllib.error
        import urllib.request
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/admin/discord", timeout=5)
        cm.exception.close()
        self.assertEqual(cm.exception.code, 401)
        status, body = self.req("/admin/discord")
        self.assertEqual(status, 200)
        self.assertTrue(body["ready"])
        self.assertEqual(body["guilds"][0]["name"], "The Gang")

    def test_discord_endpoint_when_bot_offline(self):
        self.ctx.discord_ready = lambda: False
        status, body = self.req("/admin/discord")
        self.assertEqual((status, body["ready"], body["guilds"]), (200, False, []))

    def test_saving_servers_replaces_and_clears_flat_settings(self):
        new = {GANG: {"name": "The Gang", "homeVoiceChannelId": "1576752816381493328",
                      "alwaysRespondChannelId": "", "homeTextChannelId": "",
                      "threadReplyChannelIds": ["1557577761906888785", "not-an-id"],
                      "systemPrompt": "SARCASTIC"},
               "junk-key": {"homeVoiceChannelId": "1"}}
        status, _ = self.req("/admin/config", {"discord": {"servers": new}})
        self.assertEqual(status, 200)
        d = self.tc.read()["discord"]
        self.assertEqual(list(d["servers"]), [GANG])
        self.assertEqual(d["servers"][GANG]["threadReplyChannelIds"], ["1557577761906888785"])
        self.assertEqual(d["homeVoiceChannelId"], "")
        self.assertEqual(d["threadReplyChannelIds"], [])
        self.assertNotIn("guildPrompts", d)
        import time
        for _ in range(50):
            if self.synced:
                break
            time.sleep(0.02)
        self.assertEqual(self.synced, [True])          # voice re-synced right away

    def test_saving_other_settings_does_not_touch_servers_or_sync(self):
        self.req("/admin/config", {"discord": {"replyCooldownSeconds": 3}})
        d = self.tc.read()["discord"]
        self.assertEqual(d["homeVoiceChannelId"], LIVE_FLAT["homeVoiceChannelId"])
        self.assertEqual(self.synced, [])

    def test_bad_servers_value_rejected(self):
        status, _ = self.req("/admin/config", {"discord": {"servers": ["nope"]}})
        self.assertEqual(status, 400)


try:
    import discord
    import discord_bot
    HAVE_BOT = True
except Exception:
    HAVE_BOT = False


class _Stub:
    mode = "casual"
    profile_name = "casual"


@unittest.skipUnless(HAVE_BOT, "discord.py / voice deps missing")
class BotWithServers(unittest.TestCase):
    def test_lockdown_uses_server_settings(self):
        a = NS(channels=[NS(id=10), NS(id=11)])
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()):
            b = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
        dcfg = {"onlyHomeChannels": True, "servers": {"1": {"homeTextChannelId": "10"}}}
        self.assertTrue(b.channel_allowed(dcfg, 10, a))
        self.assertFalse(b.channel_allowed(dcfg, 11, a))

    def test_sync_home_voice_joins_and_moves(self):
        def tweak(c):
            c["discord"].update(autoJoinVoice=True, homeVoiceChannelId="",
                                servers={GANG: {"homeVoiceChannelId": "500"}, CLUB: {"homeVoiceChannelId": "600"}})
        with TempConfig(tweak), contextlib.redirect_stdout(io.StringIO()):
            b = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
            gang_guild = NS(id=int(GANG), name="The Gang", voice_client=None)
            club_vc = NS(is_connected=lambda: True, channel=NS(id=600))
            club_guild = NS(id=int(CLUB), name="MHS ICT Club", voice_client=club_vc)
            ch500 = mock.MagicMock(spec=discord.VoiceChannel)
            ch500.id, ch500.name, ch500.guild = 500, "brazil", gang_guild
            ch600 = mock.MagicMock(spec=discord.VoiceChannel)
            ch600.id, ch600.name, ch600.guild = 600, "steve", club_guild
            b.get_channel = lambda i: {500: ch500, 600: ch600}.get(i)
            b.voice_mgr.join = mock.AsyncMock()
            asyncio.run(b.sync_home_voice())
        # joins the gang channel; already in the club's channel, so no rejoin there
        b.voice_mgr.join.assert_awaited_once()
        self.assertIs(b.voice_mgr.join.await_args.args[0], ch500)

    def test_sync_home_voice_off_when_auto_join_off(self):
        with TempConfig(lambda c: c["discord"].update(autoJoinVoice=False,
                                                      servers={GANG: {"homeVoiceChannelId": "500"}})), \
                contextlib.redirect_stdout(io.StringIO()):
            b = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
            b.voice_mgr.join = mock.AsyncMock()
            asyncio.run(b.sync_home_voice())
        b.voice_mgr.join.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
