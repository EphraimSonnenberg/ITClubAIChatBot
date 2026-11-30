"""Widget bridge: WebSocket broadcaster + small HTTP server for the live
display and the /admin control UI.

Everything binds to 127.0.0.1 only by default, so the bot token in
config.json is never exposed to the network unless widget.bindHost is
changed deliberately. /admin lets you edit config.json (channels, modes,
prompts, model) from a browser instead of hand-editing the file; secrets
(bot token, Claude key, admin token) are never sent back to the browser,
only whether they're set.

Security:
- every /admin/* API call and every control call (/control, /say, /chat)
  needs the admin token (widget.adminToken, generated on first start and
  printed to the service log): an X-Admin-Token header, or the cookie the
  /admin login screen sets
- requests whose Host header isn't this machine (localhost, its LAN IPs,
  its hostname) or in widget.allowedHosts are refused (DNS rebinding)
- POSTs must be Content-Type: application/json (no cross-site form posts)
- the WebSocket checks the Origin header against the same allowlist
"""

import asyncio
import copy
import hmac
import ipaddress
import json
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: F401
from urllib.parse import parse_qs, urlparse

import websockets

from hwstats import get_hw_stats
from state import (BASE, CHANNEL_FIELDS, CONFIG_LOCK, LIST_FIELDS, load_config, parse_ids,
                   save_config, servers, update_config)

_SECRET_PATHS = (("discord", "botToken"), ("ai", "claudeApiKey"), ("widget", "adminToken"))

COOKIE_NAME = "steve_admin"
COOKIE_MAX_AGE = 30 * 24 * 3600
MAX_BODY = 1_000_000          # bytes - the admin UI's biggest POST is a few KB
TOKEN_HEADER = "X-Admin-Token"

# paths anyone on an allowed Host can use: the OBS/live-display widget, its
# config, the status pill and the admin page itself (which shows a login
# screen until the token is entered)
_PUBLIC_GET = {"/", "/widget", "/widget.html", "/widget-config", "/status", "/admin", "/admin/"}
_PUBLIC_POST = {"/admin/login", "/admin/logout"}
# everything that changes or reveals bot state needs the admin token
_PROTECTED_POST = {"/control", "/say", "/chat"}


def _restart_service(delay=1.0):
    """Best-effort: ask systemd to restart the 'steve' service a moment
    after this response goes out, so a new bot token actually takes effect
    without anyone having to SSH in and run systemctl by hand. No-ops
    quietly if this isn't running under systemd (e.g. on Windows/dev)."""
    if not shutil.which("systemctl"):
        return False

    def worker():
        time.sleep(delay)
        try:
            subprocess.run(["systemctl", "restart", "steve"], check=False, timeout=15)
        except Exception as e:
            print(f"[admin] auto-restart failed: {e}")
    threading.Thread(target=worker, daemon=True).start()
    return True


def _redact_secrets(cfg):
    safe = copy.deepcopy(cfg)
    secrets_set = {}
    for section, key in _SECRET_PATHS:
        val = safe.get(section, {}).get(key, "")
        secrets_set[f"{section}.{key}"] = bool(str(val or "").strip())
        if key in safe.get(section, {}):
            safe[section][key] = ""
    safe["secretsSet"] = secrets_set
    return safe


CLAUDE_KEY_RE = re.compile(r"^sk-ant-[A-Za-z0-9_-]{20,300}$")
DISCORD_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}$")


def check_secret(kind, value):
    """'' if `value` looks like a real secret of this kind, else why not.
    Catches pasting the wrong thing (a whole page, a key ID, a client
    secret) before it's saved."""
    if kind == "claude":
        if value.startswith(("sk-ant-admin", "sk-ant-oat")):
            return "that's an Admin or OAuth key - use a normal API key (sk-ant-api03-...) from Console > API Keys"
        if not CLAUDE_KEY_RE.match(value):
            return ("that doesn't look like a Claude API key - it should start with sk-ant-api03- and have no "
                    "spaces (copy it from Console > API Keys when you create it)")
    if kind == "discord" and not DISCORD_TOKEN_RE.match(value):
        return ("that doesn't look like a Discord bot token (three parts separated by dots, no spaces) - "
                "copy it from Developer Portal > your app > Bot > Reset Token")
    return ""


def clean_servers(raw):
    """Validate discord.servers from the admin UI: {server id: {channel
    fields, systemPrompt, name}} with digit-only IDs. Returns the cleaned
    dict, or None if it isn't usable."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for gid, srv in raw.items():
        gid = str(gid).strip()
        if not gid.isdigit() or not isinstance(srv, dict):
            continue
        e = {}
        for field in CHANNEL_FIELDS:
            ids = [i for i in parse_ids(srv.get(field)) if i.isdigit()]
            e[field] = ids if field in LIST_FIELDS else (ids[0] if ids else "")
        e["systemPrompt"] = str(srv.get("systemPrompt") or "")[:8000]
        if srv.get("name"):
            e["name"] = str(srv["name"])[:100]
        out[gid] = e
    return out


def _deep_merge(base, incoming):
    for k, v in incoming.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


# ---------------- admin token ----------------

# used only if a generated token couldn't be saved to config.json (read-only
# file/folder) - the admin UI still works for this run instead of Steve
# refusing to start
_runtime_token = {"value": ""}


def ensure_admin_token():
    """Return widget.adminToken, generating and saving a random one first if
    config.json has none (first start after updating). The new token is
    printed once so it shows up in the service log (journalctl -u steve)."""
    with CONFIG_LOCK:
        cfg = load_config()
        token = str(cfg.get("widget", {}).get("adminToken", "") or "").strip()
        if token:
            return token
        token = secrets.token_urlsafe(32)
        cfg.setdefault("widget", {})["adminToken"] = token
        try:
            save_config(cfg)
            saved = True
        except OSError as e:
            saved = False
            _runtime_token["value"] = token
            print(f"[admin] couldn't save the admin token to config.json ({e})")
    print(f"[admin] generated a new admin token: {token}")
    if saved:
        print("[admin] enter it on the /admin login screen (or pass it to gui.py). "
              "It's saved as widget.adminToken in config.json.")
    else:
        print("[admin] it only lasts until Steve restarts - set widget.adminToken in "
              "config.json to keep one")
    return token


def check_token(supplied, cfg=None):
    """Constant-time compare against widget.adminToken. An empty or missing
    token in config never matches."""
    cfg = cfg if cfg is not None else load_config()
    expected = str(cfg.get("widget", {}).get("adminToken", "") or "").strip() \
        or _runtime_token["value"]
    supplied = (supplied or "").strip()
    if not expected or not supplied:
        return False
    return hmac.compare_digest(expected.encode(), supplied.encode())


def token_from_headers(headers):
    """The token a request carries: X-Admin-Token, Authorization: Bearer, or
    the login cookie, in that order."""
    tok = headers.get(TOKEN_HEADER)
    if tok:
        return tok
    auth = headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:]
    raw = headers.get("Cookie")
    if raw:
        try:
            c = SimpleCookie()
            c.load(raw)
            if COOKIE_NAME in c:
                return c[COOKIE_NAME].value
        except Exception:
            pass
    return ""


# ---------------- Host / Origin allowlist ----------------

_local_cache = {"at": 0.0, "addrs": frozenset()}
_LOCAL_TTL = 60.0


def normalize_host(value):
    """'Host'-style value -> bare lowercase host: strips the port, IPv6
    brackets and a trailing dot. Returns '' for junk."""
    v = (value or "").strip().lower()
    if not v:
        return ""
    if v.startswith("["):                       # [::1]:8789
        end = v.find("]")
        return v[1:end] if end > 0 else ""
    if v.count(":") == 1:                       # host:port
        v = v.split(":", 1)[0]
    return v.rstrip(".")


def _local_addresses():
    """This machine's own names and addresses: localhost, every interface IP
    (LAN, and Tailscale/VPN if present) and its hostname. Cached for a
    minute so a DHCP change is picked up without a restart."""
    now = time.monotonic()
    if now - _local_cache["at"] < _LOCAL_TTL and _local_cache["addrs"]:
        return _local_cache["addrs"]
    addrs = {"localhost", "127.0.0.1", "::1"}
    try:
        import psutil
        for nic in psutil.net_if_addrs().values():
            for a in nic:
                if a.family in (socket.AF_INET, socket.AF_INET6):
                    addrs.add(a.address.split("%")[0].lower())
    except Exception:
        pass
    try:
        # the LAN IP the default route uses - UDP connect sends no packets
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 80))
            addrs.add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        hn = socket.gethostname()
        addrs.add(hn.lower())
        addrs.add(socket.getfqdn().lower())
        addrs.update(socket.gethostbyname_ex(hn)[2])
    except Exception:
        pass
    addrs.discard("")
    _local_cache.update(at=now, addrs=frozenset(addrs))
    return _local_cache["addrs"]


def allowed_hosts(cfg=None):
    """localhost, 127.0.0.1, this machine's LAN IP(s) and hostname, the
    bindHost if it's a specific address, plus widget.allowedHosts."""
    cfg = cfg if cfg is not None else load_config()
    wcfg = cfg.get("widget", {})
    hosts = set(_local_addresses())
    bind = normalize_host(str(wcfg.get("bindHost", "") or ""))
    if bind and bind not in ("0.0.0.0", "::"):
        hosts.add(bind)
    extra = wcfg.get("allowedHosts") or []
    if isinstance(extra, str):
        extra = [extra]
    for h in extra:
        h = normalize_host(str(h))
        if h:
            hosts.add(h)
    return hosts


def host_allowed(host_header, cfg=None):
    host = normalize_host(host_header)
    if not host:
        return False
    hosts = allowed_hosts(cfg)
    if host in hosts:
        return True
    try:    # compare IPs by value (e.g. an expanded IPv6 form)
        ip = ipaddress.ip_address(host)
        return any(_same_ip(ip, h) for h in hosts)
    except ValueError:
        return False


def _same_ip(ip, h):
    try:
        return ipaddress.ip_address(h) == ip
    except ValueError:
        return False


def origin_allowed(origin, cfg=None):
    """WebSocket Origin check. No Origin header = not a browser (scripts,
    tools) -> allowed. 'null' is what a page opened as a local file sends
    (an OBS "Local file" browser source); allowed while
    widget.allowFileOrigin is true (the default). Otherwise the Origin's
    host must be on the same allowlist as the HTTP Host header."""
    cfg = cfg if cfg is not None else load_config()
    if origin is None:
        return True
    origin = origin.strip()
    if origin == "null":
        return bool(cfg.get("widget", {}).get("allowFileOrigin", True))
    try:
        u = urlparse(origin)
    except Exception:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    return host_allowed(u.hostname if ":" not in u.hostname else f"[{u.hostname}]", cfg)


def _ws_headers(ws):
    """Request headers across websockets versions (new asyncio API: ws.request;
    legacy API: ws.request_headers)."""
    req = getattr(ws, "request", None)
    if req is not None and getattr(req, "headers", None) is not None:
        return req.headers
    return getattr(ws, "request_headers", {}) or {}


class Broadcaster:
    def __init__(self):
        self.clients = set()

    async def handler(self, ws):
        headers = _ws_headers(ws)
        cfg = load_config()
        origin = headers.get("Origin")
        if not host_allowed(headers.get("Host", ""), cfg) or not origin_allowed(origin, cfg):
            print(f"[widget] refused WebSocket from origin={origin!r} host={headers.get('Host')!r}")
            await ws.close(code=1008, reason="origin not allowed")
            return
        self.clients.add(ws)
        try:
            async for _ in ws:      # we don't expect messages; keep alive
                pass
        except Exception:
            pass
        finally:
            self.clients.discard(ws)

    async def send(self, obj):
        if not self.clients:
            return
        msg = json.dumps(obj, ensure_ascii=False)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def serve(self, port):
        host = load_config().get("widget", {}).get("bindHost", "127.0.0.1")
        async with websockets.serve(self.handler, host, port):
            print(f"[widget] WebSocket on ws://{host}:{port}")
            await asyncio.Future()


class ControlContext:
    """Refs the HTTP thread needs to control the running bot (set by run.py)."""

    def __init__(self, state, brain, broadcaster, loop):
        self.state = state
        self.brain = brain
        self.broadcaster = broadcaster
        self.loop = loop
        self.voice_status = lambda: None    # run.py swaps in a real callable
        self.discord_ready = lambda: False  # run.py: bot.is_ready
        self.discord_info = None            # run.py: coroutine fn -> servers + channels
        self.on_servers_saved = None        # run.py: coroutine fn, re-syncs voice channels


class _WidgetHandler(BaseHTTPRequestHandler):
    ctx: ControlContext = None

    def log_message(self, *args):
        pass

    # ---- request gatekeeping ----
    def _route(self):
        return urlparse(self.path).path

    def _reject(self, code, message):
        body = json.dumps({"error": message}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _gate(self, cfg, protected):
        """Host allowlist for every request, then the admin token for
        protected paths. Returns True if the request may go on."""
        if not host_allowed(self.headers.get("Host", ""), cfg):
            self._reject(403, "host not allowed - add it to widget.allowedHosts in config.json")
            return False
        if protected and not check_token(token_from_headers(self.headers), cfg):
            self._reject(401, "admin token required")
            return False
        return True

    def do_GET(self):
        route = self._route()
        cfg = load_config()
        if not self._gate(cfg, protected=route not in _PUBLIC_GET):
            return
        if route in ("/", "/widget", "/widget.html"):
            try:
                body = (BASE / "widget.html").read_bytes()
            except OSError:
                self.send_error(404)
                return
            self._ok(body, "text/html; charset=utf-8")
        elif route in ("/admin", "/admin/"):
            try:
                body = (BASE / "admin.html").read_bytes()
            except OSError:
                self.send_error(404)
                return
            self._ok(body, "text/html; charset=utf-8", frame_deny=True)
        elif route == "/widget-config":
            widget = dict(cfg.get("widget", {}))
            widget.pop("adminToken", None)
            widget.pop("allowedHosts", None)
            self._ok(json.dumps({"widget": widget}).encode(), "application/json")
        elif route == "/admin/config":
            self._ok(json.dumps(_redact_secrets(cfg)).encode(), "application/json")
        elif route == "/admin/discord":
            ctx = self.ctx
            info = {"ready": False, "guilds": [], "servers": servers(cfg.get("discord", {}))}
            if ctx and ctx.discord_info and ctx.discord_ready():
                try:
                    info["guilds"] = asyncio.run_coroutine_threadsafe(
                        ctx.discord_info(), ctx.loop).result(timeout=10)
                    info["ready"] = True
                except Exception as e:
                    print(f"[admin] couldn't list Discord channels: {e}")
            self._ok(json.dumps(info).encode(), "application/json")
        elif route == "/admin/session":
            self._ok(b'{"ok": true}', "application/json")
        elif route == "/admin/hardware":
            self._ok(json.dumps(get_hw_stats()).encode(), "application/json")
        elif route == "/admin/log":
            qs = parse_qs(urlparse(self.path).query)
            try:
                n = int(qs.get("n", ["200"])[0])
            except ValueError:
                n = 200
            n = max(1, min(n, 5000))
            q = (qs.get("q", [""])[0] or "").strip().lower()
            path = BASE / "chat_history.jsonl"
            entries = []
            if path.exists():
                with open(path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                if q:
                    # search the whole file (not just the last n lines), then
                    # take the most recent n matches - otherwise searching for
                    # something older than the last page would find nothing
                    for line in lines:
                        try:
                            e = json.loads(line)
                        except Exception:
                            continue
                        haystack = " ".join(str(e.get(f, "")) for f in
                                             ("key", "source", "user", "msg", "reply")).lower()
                        if q in haystack:
                            entries.append(e)
                    entries = entries[-n:]
                else:
                    for line in lines[-n:]:
                        try:
                            entries.append(json.loads(line))
                        except Exception:
                            pass
            self._ok(json.dumps(entries).encode(), "application/json")
        elif route == "/status":
            ctx = self.ctx
            ai_cfg = cfg.get("ai", {})
            provider = ai_cfg.get("provider", "ollama")
            self._ok(json.dumps({
                "mode": ctx.state.mode,
                "profile": ctx.state.profile_name,
                "provider": provider,
                "model": ai_cfg.get("claudeModel") if provider == "claude" else ai_cfg.get("model"),
                "voice": ctx.voice_status(),
            }).encode(), "application/json")
        else:
            self.send_error(404)

    def do_POST(self):
        ctx = self.ctx
        route = self._route()
        cfg = load_config()
        if not self._gate(cfg, protected=route not in _PUBLIC_POST):
            return
        # JSON only: a cross-site form or no-cors fetch can't send
        # application/json without a CORS preflight, which we never answer
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._reject(415, "Content-Type must be application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self.send_error(400)
            return
        if length < 0 or length > MAX_BODY:
            self._reject(413, "request body too large")
            return
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self.send_error(400)
            return
        if not isinstance(data, dict):
            self.send_error(400)
            return

        if route == "/admin/login":
            token = str(data.get("token") or "")
            if not check_token(token, cfg):
                self._reject(401, "wrong admin token")
                return
            self._ok(b'{"ok": true}', "application/json",
                     cookie=f"{COOKIE_NAME}={token.strip()}; Path=/; Max-Age={COOKIE_MAX_AGE}; "
                            "HttpOnly; SameSite=Strict")
        elif route == "/admin/logout":
            self._ok(b'{"ok": true}', "application/json",
                     cookie=f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
        elif route == "/control":
            mode = data.get("mode", "")
            # modes are user-defined now (via /addprompt), not just casual/meeting -
            # validate against whatever's actually in config.profiles
            valid_modes = [k for k in cfg.get("profiles", {}) if k != "mode"]
            if mode not in valid_modes:
                self.send_error(400)
                return
            ctx.state.mode = mode
            self._ok(json.dumps({"ok": True, "profile": ctx.state.profile_name}).encode(),
                     "application/json")
        elif route == "/say":
            text = str(data.get("text") or "").strip()
            if not text:
                self.send_error(400)
                return
            asyncio.run_coroutine_threadsafe(
                ctx.broadcaster.send({"type": "steve", "source": "say",
                                      "user": "", "question": "", "text": text}),
                ctx.loop)
            self._ok(b'{"ok": true}', "application/json")
        elif route == "/chat":
            text = str(data.get("text") or "").strip()
            if not text:
                self.send_error(400)
                return
            admin_name = cfg.get("discord", {}).get("adminName", "an officer")
            fut = asyncio.run_coroutine_threadsafe(
                ctx.brain.ask("gui", f"[{admin_name} says via the control panel]: {text}",
                              "gui_chat", admin_name),
                ctx.loop)
            try:
                reply = fut.result(timeout=180)
            except Exception as e:
                reply = None
                print(f"[gui] chat error: {e}")
            self._ok(json.dumps({"reply": reply}).encode(), "application/json")
        elif route == "/admin/config":
            # incoming body must never contain secret fields (client strips
            # them) - merge over the live config.json, preserving whatever
            # secrets are already there
            for section, key in _SECRET_PATHS:
                if isinstance(data.get(section), dict):
                    data[section].pop(key, None)
            # "profiles" is a full replace, not a merge: the admin UI always
            # sends its complete current set of modes, so this is the only
            # way removing a mode there actually removes it from config.json
            # (a deep-merge could only ever add/overwrite keys, never delete)
            profiles_full = data.pop("profiles", None)
            # "discord.servers" is a full replace too (the Servers screen sends
            # every server), and saving it moves Steve to the new voice channels
            servers_full = None
            if isinstance(data.get("discord"), dict) and "servers" in data["discord"]:
                servers_full = clean_servers(data["discord"].pop("servers"))
                if servers_full is None:
                    self._reject(400, "discord.servers must be an object")
                    return

            def apply(live):
                _deep_merge(live, data)
                if profiles_full is not None:
                    live["profiles"] = profiles_full
                if servers_full is not None:
                    d = live.setdefault("discord", {})
                    d["servers"] = servers_full
                    # the Servers screen is now the one place for these
                    for field in CHANNEL_FIELDS:
                        if field in d:
                            d[field] = [] if field in LIST_FIELDS else ""
                    d.pop("guildPrompts", None)
            update_config(apply)
            if isinstance(profiles_full, dict) and "mode" in profiles_full:
                ctx.state.mode = profiles_full["mode"]
            if servers_full is not None and ctx and ctx.on_servers_saved:
                asyncio.run_coroutine_threadsafe(ctx.on_servers_saved(), ctx.loop)
            self._ok(b'{"ok": true}', "application/json")
        elif route == "/admin/secrets":
            token = str(data.get("discordBotToken") or "").strip()
            key = str(data.get("claudeApiKey") or "").strip()
            problem = (token and check_secret("discord", token)) or (key and check_secret("claude", key))
            if problem:
                self._reject(400, problem)
                return

            def apply(live):
                if token:
                    live.setdefault("discord", {})["botToken"] = token
                if key:
                    live.setdefault("ai", {})["claudeApiKey"] = key
            update_config(apply)
            note = "saved"
            if key and ctx and getattr(ctx, "brain", None) is not None \
                    and hasattr(ctx.brain, "_claude_paused_until"):
                ctx.brain._claude_paused_until = 0.0      # try the new key on the next message
                note = "saved - Steve will try the new Claude key on the next message"
            if token:
                if _restart_service():
                    note = "saved - restarting Steve now to pick up the new token"
                else:
                    note = "saved - restart Steve manually (not running under systemd) for the new token to take effect"
            self._ok(json.dumps({"ok": True, "note": note}).encode(), "application/json")
        else:
            self.send_error(404)

    def _ok(self, body, ctype, cookie=None, frame_deny=False):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if frame_deny:
            # the admin page must never be framed by another site (clickjacking)
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)


def start_http_server(port, ctx=None):
    _WidgetHandler.ctx = ctx
    ensure_admin_token()
    host = load_config().get("widget", {}).get("bindHost", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), _WidgetHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[widget] overlay at http://{host}:{port}/widget (OBS Browser Source)")
    print(f"[admin] admin UI at http://{host}:{port}/admin (needs the admin token: "
          "widget.adminToken in config.json)")
    return server
