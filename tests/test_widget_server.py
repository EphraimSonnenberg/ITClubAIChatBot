"""Admin API security: admin token, Host allowlist, JSON-only POSTs and the
WebSocket Origin check."""

import asyncio
import contextlib
import io
import json
import socket
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from helpers import TempConfig

try:
    import widget_server
    HAVE_DEPS = True
except ImportError as e:      # websockets / psutil not installed
    HAVE_DEPS = False
    SKIP_WHY = str(e)

TOKEN = "test-admin-token-123"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeState:
    def __init__(self):
        self.mode = "casual"

    @property
    def profile_name(self):
        return self.mode


class _FakeBrain:
    def __init__(self):
        self.asked = []

    async def ask(self, key, prompt, source="", user=""):
        self.asked.append(prompt)
        return "pong"


class _FakeBroadcaster:
    def __init__(self):
        self.sent = []

    async def send(self, obj):
        self.sent.append(obj)


@unittest.skipUnless(HAVE_DEPS, "widget_server deps missing")
class AdminTokenGeneration(unittest.TestCase):
    def test_generates_saves_and_prints_token_once(self):
        with TempConfig() as tc:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                tok = widget_server.ensure_admin_token()
            self.assertGreaterEqual(len(tok), 32)
            self.assertEqual(tc.read()["widget"]["adminToken"], tok)
            self.assertIn(tok, out.getvalue())
            self.assertEqual(tc.mode(), 0o600)
            # second start keeps the same token and doesn't print it again
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                self.assertEqual(widget_server.ensure_admin_token(), tok)
            self.assertNotIn(tok, out2.getvalue())

    def test_unwritable_config_still_starts_with_runtime_token(self):
        with TempConfig() as tc, \
                mock.patch.object(widget_server, "save_config", side_effect=PermissionError("ro")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                tok = widget_server.ensure_admin_token()
                self.assertIn(tok, out.getvalue())
                self.assertEqual(tc.read()["widget"]["adminToken"], "")     # nothing saved
                self.assertTrue(widget_server.check_token(tok, tc.read()))
                self.assertFalse(widget_server.check_token("other", tc.read()))
            finally:
                widget_server._runtime_token["value"] = ""

    def test_existing_token_is_kept(self):
        with TempConfig(lambda c: c["widget"].update(adminToken="mine")) as tc:
            self.assertEqual(widget_server.ensure_admin_token(), "mine")
            self.assertEqual(tc.read()["widget"]["adminToken"], "mine")

    def test_check_token(self):
        cfg = {"widget": {"adminToken": "abc"}}
        self.assertTrue(widget_server.check_token("abc", cfg))
        self.assertTrue(widget_server.check_token(" abc ", cfg))
        self.assertFalse(widget_server.check_token("abd", cfg))
        self.assertFalse(widget_server.check_token("", cfg))
        self.assertFalse(widget_server.check_token("", {"widget": {"adminToken": ""}}))
        self.assertFalse(widget_server.check_token("x", {"widget": {}}))


@unittest.skipUnless(HAVE_DEPS, "widget_server deps missing")
class HostAndOriginRules(unittest.TestCase):
    CFG = {"widget": {"bindHost": "0.0.0.0", "allowedHosts": ["steve.club.lan", "10.9.8.7:8789"]}}

    def test_normalize_host(self):
        n = widget_server.normalize_host
        self.assertEqual(n("LocalHost:8789"), "localhost")
        self.assertEqual(n("[::1]:8789"), "::1")
        self.assertEqual(n("example.com."), "example.com")
        self.assertEqual(n(""), "")
        self.assertEqual(n("::1"), "::1")

    def test_local_names_allowed(self):
        for h in ("localhost", "127.0.0.1:8789", "[::1]:8789", "localhost:1234"):
            self.assertTrue(widget_server.host_allowed(h, self.CFG), h)

    def test_machine_lan_ip_and_hostname_allowed(self):
        with mock.patch.object(widget_server, "_local_addresses",
                               return_value=frozenset({"localhost", "127.0.0.1", "::1",
                                                       "192.168.10.163", "ai"})):
            self.assertTrue(widget_server.host_allowed("192.168.10.163:8789", self.CFG))
            self.assertTrue(widget_server.host_allowed("ai:8789", self.CFG))
            self.assertFalse(widget_server.host_allowed("192.168.10.99:8789", self.CFG))

    def test_allowed_hosts_setting(self):
        self.assertTrue(widget_server.host_allowed("steve.club.lan:8789", self.CFG))
        self.assertTrue(widget_server.host_allowed("10.9.8.7", self.CFG))

    def test_foreign_hosts_refused(self):
        for h in ("evil.example", "evil.example:8789", "", "127.0.0.1.evil.example"):
            self.assertFalse(widget_server.host_allowed(h, self.CFG), h)

    def test_specific_bind_host_allowed(self):
        cfg = {"widget": {"bindHost": "10.1.2.3"}}
        self.assertTrue(widget_server.host_allowed("10.1.2.3:8789", cfg))

    def test_origin_rules(self):
        o = widget_server.origin_allowed
        self.assertTrue(o(None, self.CFG))                       # not a browser
        self.assertTrue(o("http://localhost:8789", self.CFG))
        self.assertTrue(o("http://127.0.0.1:8789", self.CFG))
        self.assertTrue(o("https://steve.club.lan", self.CFG))
        self.assertTrue(o("http://[::1]:8789", self.CFG))
        self.assertFalse(o("http://evil.example", self.CFG))
        self.assertFalse(o("http://evil.example:8789", self.CFG))
        self.assertFalse(o("chrome-extension://abc", self.CFG))
        self.assertFalse(o("garbage", self.CFG))

    def test_null_origin_follows_allow_file_origin(self):
        self.assertTrue(widget_server.origin_allowed("null", {"widget": {}}))     # default on
        self.assertFalse(widget_server.origin_allowed("null", {"widget": {"allowFileOrigin": False}}))


class _HttpBase(unittest.TestCase):
    """Runs the real HTTP server on a free port against a temp config.json."""

    def setUp(self):
        self.tc = TempConfig(lambda c: c["widget"].update(
            adminToken=TOKEN, allowedHosts=["steve.club.lan"])).start()
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        self.state = _FakeState()
        self.brain = _FakeBrain()
        self.bc = _FakeBroadcaster()
        ctx = widget_server.ControlContext(self.state, self.brain, self.bc, self.loop)
        self.port = _free_port()
        with contextlib.redirect_stdout(io.StringIO()):
            self.server = widget_server.start_http_server(self.port, ctx)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(5)
        self.loop.close()
        self.tc.stop()

    def req(self, path, body=None, headers=None, ctype="application/json", host=None, raw=None):
        h = dict(headers or {})
        data = None
        if body is not None or raw is not None:
            data = raw if raw is not None else json.dumps(body).encode()
            if ctype:
                h["Content-Type"] = ctype
        if host:
            h["Host"] = host
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=h,
                                   method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, dict(e.headers), e.read()

    def auth(self):
        return {"X-Admin-Token": TOKEN}



@unittest.skipUnless(HAVE_DEPS, "widget_server deps missing")
class HttpApi(_HttpBase):
    # --- token ---
    def test_admin_api_needs_token(self):
        for path in ("/admin/config", "/admin/hardware", "/admin/log", "/admin/session"):
            self.assertEqual(self.req(path)[0], 401, path)
            self.assertEqual(self.req(path, headers={"X-Admin-Token": "wrong"})[0], 401, path)
            self.assertEqual(self.req(path, headers=self.auth())[0], 200, path)

    def test_bearer_header_accepted(self):
        self.assertEqual(self.req("/admin/config",
                                  headers={"Authorization": f"Bearer {TOKEN}"})[0], 200)

    def test_post_endpoints_need_token(self):
        for path, body in (("/control", {"mode": "meeting"}), ("/say", {"text": "hi"}),
                           ("/chat", {"text": "hi"}), ("/admin/config", {}),
                           ("/admin/secrets", {"discordBotToken": "x"})):
            self.assertEqual(self.req(path, body)[0], 401, path)
        self.assertEqual(self.state.mode, "casual")
        self.assertEqual(self.bc.sent, [])
        self.assertEqual(self.brain.asked, [])
        self.assertEqual(self.tc.read()["discord"]["botToken"], "")

    def test_control_say_chat_work_with_token(self):
        self.assertEqual(self.req("/control", {"mode": "meeting"}, self.auth())[0], 200)
        self.assertEqual(self.state.mode, "meeting")
        self.assertEqual(self.req("/say", {"text": "hello"}, self.auth())[0], 200)
        status, _, body = self.req("/chat", {"text": "ping"}, self.auth())
        self.assertEqual((status, json.loads(body)["reply"]), (200, "pong"))

    def test_public_paths_need_no_token(self):
        for path in ("/", "/widget", "/widget-config", "/status", "/admin"):
            self.assertEqual(self.req(path)[0], 200, path)

    def test_widget_config_hides_admin_token(self):
        body = self.req("/widget-config")[2]
        self.assertNotIn(TOKEN.encode(), body)
        self.assertNotIn(b"adminToken", body)
        self.assertIn("wsPort", json.loads(body)["widget"])

    def test_admin_config_redacts_admin_token(self):
        body = self.req("/admin/config", headers=self.auth())[2]
        self.assertNotIn(TOKEN.encode(), body)
        self.assertTrue(json.loads(body)["secretsSet"]["widget.adminToken"])

    def test_admin_config_post_cannot_change_admin_token(self):
        self.req("/admin/config", {"widget": {"adminToken": "hijack", "typewriterSpeed": 30}},
                 self.auth())
        saved = self.tc.read()
        self.assertEqual(saved["widget"]["adminToken"], TOKEN)
        self.assertEqual(saved["widget"]["typewriterSpeed"], 30)
        self.assertEqual(self.tc.mode(), 0o600)

    def test_admin_page_cannot_be_framed(self):
        status, headers, _ = self.req("/admin")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")

    # --- login cookie ---
    def test_login_sets_cookie_that_authenticates(self):
        self.assertEqual(self.req("/admin/login", {"token": "nope"})[0], 401)
        status, headers, _ = self.req("/admin/login", {"token": TOKEN})
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        pair = cookie.split(";", 1)[0]
        self.assertEqual(self.req("/admin/config", headers={"Cookie": pair})[0], 200)
        self.assertEqual(self.req("/admin/config", headers={"Cookie": "steve_admin=bad"})[0], 401)

    def test_logout_clears_cookie(self):
        status, headers, _ = self.req("/admin/logout", {})
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])

    # --- Host allowlist ---
    def test_foreign_host_refused_even_with_token(self):
        for path in ("/admin/config", "/widget", "/status", "/admin"):
            self.assertEqual(self.req(path, headers=self.auth(), host="evil.example")[0], 403, path)
        self.assertEqual(self.req("/control", {"mode": "meeting"}, self.auth(),
                                  host="evil.example:8789")[0], 403)
        self.assertEqual(self.state.mode, "casual")

    def test_allowed_hosts_setting_is_honoured(self):
        self.assertEqual(self.req("/widget", host=f"steve.club.lan:{self.port}")[0], 200)
        self.assertEqual(self.req("/widget", host=f"localhost:{self.port}")[0], 200)

    # --- JSON only ---
    def test_non_json_posts_refused(self):
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None):
            status = self.req("/control", {"mode": "meeting"}, self.auth(), ctype=ctype)[0]
            self.assertEqual(status, 415, ctype)
        self.assertEqual(self.state.mode, "casual")
        self.assertEqual(self.req("/control", {"mode": "meeting"}, self.auth(),
                                  ctype="application/json; charset=utf-8")[0], 200)

    def test_bad_bodies(self):
        self.assertEqual(self.req("/control", raw=b"{nope", headers=self.auth())[0], 400)
        self.assertEqual(self.req("/control", raw=b"[1,2]", headers=self.auth())[0], 400)
        big = b'{"text": "' + b"a" * (widget_server.MAX_BODY + 10) + b'"}'
        self.assertEqual(self.req("/say", raw=big, headers=self.auth())[0], 413)

    def test_log_ignores_bad_n(self):
        self.assertEqual(self.req("/admin/log?n=abc", headers=self.auth())[0], 200)


@unittest.skipUnless(HAVE_DEPS, "widget_server deps missing")
class WebSocketOrigin(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tc = TempConfig(lambda c: c["widget"].update(adminToken=TOKEN)).start()
        self.port = _free_port()
        self.bc = widget_server.Broadcaster()
        with contextlib.redirect_stdout(io.StringIO()):
            self.task = asyncio.create_task(self.bc.serve(self.port))
            await asyncio.sleep(0.3)

    async def asyncTearDown(self):
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task
        self.tc.stop()

    async def _connect(self, origin):
        import websockets
        kwargs = {"origin": origin} if origin else {}
        return await websockets.connect(f"ws://127.0.0.1:{self.port}", **kwargs)

    async def test_good_origin_receives_broadcasts(self):
        ws = await self._connect(f"http://127.0.0.1:{self.port}")
        try:
            for _ in range(50):
                if self.bc.clients:
                    break
                await asyncio.sleep(0.02)
            await self.bc.send({"type": "steve", "text": "hi"})
            msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
            self.assertEqual(msg["text"], "hi")
        finally:
            await ws.close()

    async def test_no_origin_allowed(self):
        ws = await self._connect(None)
        try:
            for _ in range(50):
                if self.bc.clients:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(len(self.bc.clients), 1)
        finally:
            await ws.close()

    async def test_foreign_origin_closed(self):
        import websockets
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ws = await self._connect("http://evil.example")
            with self.assertRaises(websockets.exceptions.ConnectionClosed) as cm:
                await asyncio.wait_for(ws.recv(), 5)
        code = getattr(getattr(cm.exception, "rcvd", None), "code", None) or getattr(cm.exception, "code", None)
        self.assertEqual(code, 1008)
        self.assertEqual(self.bc.clients, set())


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAVE_DEPS, "widget_server deps missing")
class SecretChecks(unittest.TestCase):
    def test_claude_keys(self):
        c = widget_server.check_secret
        self.assertEqual(c("claude", "sk-ant-api03-" + "A1b2_-" * 15), "")
        for bad in ("hello there this is a page of text", "sk-ant-api03-abc def" + "x" * 30,
                    "sk-ant-admin01-" + "x" * 40, "sk-ant-oat01-" + "x" * 40, "x" * 1159,
                    "sk-ant-api03-ünicode" + "x" * 30):
            self.assertTrue(c("claude", bad), bad[:30])

    def test_discord_tokens(self):
        c = widget_server.check_secret
        # built from pieces so secret scanners don't mistake the test value for a real token
        fake = ".".join(["x" * 24, "y" * 6, "z" * 38])
        self.assertEqual(c("discord", fake), "")
        for bad in ("not a token", "abc.def", "MTIz NDU2.Gab.cdefghijklmnopqrstuvwx"):
            self.assertTrue(c("discord", bad), bad)


@unittest.skipUnless(HAVE_DEPS, "widget_server deps missing")
class SecretsEndpoint(_HttpBase):
    def test_bad_claude_key_refused_with_reason(self):
        status, _, body = self.req("/admin/secrets", {"claudeApiKey": "some pasted page text"}, self.auth())
        self.assertEqual(status, 400)
        self.assertIn("sk-ant-api03-", json.loads(body)["error"])
        self.assertEqual(self.tc.read()["ai"]["claudeApiKey"], "")

    def test_good_claude_key_saved_and_unpauses(self):
        self.brain._claude_paused_until = 10 ** 9
        key = "sk-ant-api03-" + "Ab1_" * 20
        status, _, body = self.req("/admin/secrets", {"claudeApiKey": key}, self.auth())
        self.assertEqual(status, 200)
        self.assertEqual(self.tc.read()["ai"]["claudeApiKey"], key)
        self.assertEqual(self.brain._claude_paused_until, 0.0)
        self.assertIn("next message", json.loads(body)["note"])


@unittest.skipUnless(HAVE_DEPS, "widget_server deps missing")
class PortCheckNoise(unittest.IsolatedAsyncioTestCase):
    """Port health checks (connect, then hang up without a handshake) must
    not log errors - websockets 16 logged a full traceback for each one,
    every 20 s on the live bot. requirements.txt needs websockets>=17."""

    async def test_bare_tcp_check_logs_nothing(self):
        tc = TempConfig().start()
        self.addCleanup(tc.stop)
        port = _free_port()
        bc = widget_server.Broadcaster()
        with contextlib.redirect_stdout(io.StringIO()):
            task = asyncio.create_task(bc.serve(port))
            await asyncio.sleep(0.3)
        with self.assertNoLogs("websockets.server", level="WARNING"):
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            await w.wait_closed()
            await asyncio.sleep(0.3)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
