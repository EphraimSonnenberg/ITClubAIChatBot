"""Home channel settings may list one channel per server."""

import contextlib
import io
import unittest
from types import SimpleNamespace as NS

from helpers import TempConfig

try:
    import discord_bot
    HAVE_DEPS = True
except Exception:
    HAVE_DEPS = False


class _Stub:
    mode = "casual"
    profile_name = "casual"


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class HomeChannels(unittest.TestCase):
    def test_parse_ids(self):
        p = discord_bot.parse_ids
        self.assertEqual(p("1529203346429444288,1576752816381493328"),
                         ["1529203346429444288", "1576752816381493328"])
        self.assertEqual(p(" 1, 2 3,,1 "), ["1", "2", "3"])
        self.assertEqual(p(123), ["123"])
        self.assertEqual(p(["4", 5]), ["4", "5"])
        self.assertEqual(p(""), [])
        self.assertEqual(p(None), [])

    def test_home_for_guild(self):
        guild = NS(channels=[NS(id=10), NS(id=11)])
        self.assertEqual(discord_bot.home_for_guild(["10", "20"], guild), ["10"])
        self.assertEqual(discord_bot.home_for_guild(["20"], guild), [])
        self.assertEqual(discord_bot.home_for_guild(["10"], None), [])

    def test_lockdown_per_server(self):
        a = NS(channels=[NS(id=10), NS(id=11)])
        b = NS(channels=[NS(id=20), NS(id=21)])
        c = NS(channels=[NS(id=30)])
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()):
            bot = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
        dcfg = {"onlyHomeChannels": True, "homeTextChannelId": "10,20", "chatChannelIds": []}
        allowed = bot.channel_allowed
        self.assertTrue(allowed(dcfg, 10, a))
        self.assertFalse(allowed(dcfg, 11, a))
        self.assertTrue(allowed(dcfg, 20, b))
        self.assertFalse(allowed(dcfg, 21, b))
        self.assertTrue(allowed(dcfg, 30, c))           # no home listed for this server
        self.assertTrue(allowed({"onlyHomeChannels": True, "homeTextChannelId": "10"}, 10, a))
        self.assertTrue(allowed({"onlyHomeChannels": False, "homeTextChannelId": "10"}, 11, a))


if __name__ == "__main__":
    unittest.main()
