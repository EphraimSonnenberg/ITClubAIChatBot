"""Steve's replies must never ping anyone."""

import contextlib
import io
import unittest

from helpers import TempConfig

try:
    import discord
    import discord_bot
    HAVE_DEPS = True
except Exception:          # discord.py / voice deps not installed
    HAVE_DEPS = False


class _Stub:
    mode = "casual"
    profile_name = "casual"


@unittest.skipUnless(HAVE_DEPS, "discord.py / voice deps missing")
class AllowedMentions(unittest.TestCase):
    def test_bot_allows_no_mentions(self):
        with TempConfig(), contextlib.redirect_stdout(io.StringIO()):
            bot = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
        am = bot.allowed_mentions
        self.assertIsInstance(am, discord.AllowedMentions)
        self.assertFalse(am.everyone)
        self.assertFalse(am.users)
        self.assertFalse(am.roles)
        self.assertFalse(am.replied_user)

    def test_admin_id_tolerates_non_string_config(self):
        # adminUserId saved as a number by hand must not crash is_admin
        with TempConfig(lambda c: c["discord"].update(adminUserId=1234)), \
                contextlib.redirect_stdout(io.StringIO()):
            bot = discord_bot.create_bot(_Stub(), _Stub(), _Stub())
            self.assertTrue(bot.is_admin(1234))
            self.assertFalse(bot.is_admin(999))


if __name__ == "__main__":
    unittest.main()
