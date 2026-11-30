"""Shared runtime state for the companion (live status, profile override)."""

import json
import os
import re
import tempfile
import threading
from pathlib import Path

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "config.json"

# One lock for every read-modify-write of config.json (Discord commands,
# the admin UI and the voice hallucination list all edit it), so two
# writers can't interleave and lose each other's changes. Re-entrant so a
# helper that already holds it can call save_config().
CONFIG_LOCK = threading.RLock()


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    """Write config.json atomically: a temp file (mode 600 - it holds the
    bot token, Claude key and admin token) in the same folder, then
    os.replace(), so a crash mid-write can never leave a half-written
    config.json and readers always see either the old or the new file."""
    path = Path(CONFIG_PATH)
    with CONFIG_LOCK:
        fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(path.parent))
        try:
            os.chmod(tmp, 0o600)       # mkstemp already uses 600; be explicit
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def update_config(fn):
    """Load config.json, let fn(cfg) change it in place, and save it - all
    under CONFIG_LOCK. Returns the saved config."""
    with CONFIG_LOCK:
        cfg = load_config()
        fn(cfg)
        save_config(cfg)
        return cfg


def parse_ids(value):
    """A Discord ID setting -> list of ID strings. Accepts one ID, a
    comma/space-separated string of IDs (one per server Steve is in), a
    number, or a list."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else re.split(r"[,\s]+", str(value))
    out = []
    for item in items:
        item = str(item).strip()
        if item and item not in out:
            out.append(item)
    return out


# per-server channel settings, stored as discord.servers.<server id>.<field>;
# the same names at the top of discord{} are the old flat settings, still read
# (all servers mixed together) until they're migrated
CHANNEL_FIELDS = ("homeVoiceChannelId", "alwaysRespondChannelId", "homeTextChannelId",
                  "threadReplyChannelIds")
LIST_FIELDS = ("threadReplyChannelIds",)


def servers(dcfg):
    s = dcfg.get("servers")
    return s if isinstance(s, dict) else {}


def channel_ids(dcfg, field):
    """Every channel ID configured for `field`, across all servers (and the
    old flat setting)."""
    out = []
    for srv in servers(dcfg).values():
        if isinstance(srv, dict):
            out += parse_ids(srv.get(field))
    out += parse_ids(dcfg.get(field))
    return list(dict.fromkeys(out))


def server_prompt(dcfg, guild_id):
    """A server's own personality prompt, or ''."""
    if not guild_id:
        return ""
    srv = servers(dcfg).get(str(guild_id))
    if isinstance(srv, dict) and str(srv.get("systemPrompt") or "").strip():
        return str(srv["systemPrompt"]).strip()
    return str((dcfg.get("guildPrompts") or {}).get(str(guild_id), "") or "").strip()


def migrate_to_servers(dcfg, channel_guild, guild_name=lambda gid: ""):
    """Move the old flat channel settings (several servers' IDs mixed in one
    comma-separated value) into discord.servers.<server id>. channel_guild(id)
    returns the server ID a channel belongs to, or None if unknown - unknown
    IDs stay in the flat setting so nothing is lost. guildPrompts moves too.
    Changes dcfg in place; returns a list of what moved."""
    moved = []
    srvs = dcfg.setdefault("servers", {}) if isinstance(dcfg.get("servers"), dict) else None
    if srvs is None:
        dcfg["servers"] = srvs = {}

    def entry(gid):
        e = srvs.setdefault(str(gid), {})
        if not e.get("name"):
            name = guild_name(gid)
            if name:
                e["name"] = name
        return e

    for field in CHANNEL_FIELDS:
        if field not in dcfg:
            continue
        left = []
        for cid in parse_ids(dcfg.get(field)):
            gid = channel_guild(cid)
            if not gid:
                left.append(cid)
                continue
            e = entry(gid)
            if field in LIST_FIELDS:
                lst = parse_ids(e.get(field))
                if cid not in lst:
                    lst.append(cid)
                e[field] = lst
            elif not str(e.get(field) or "").strip():
                e[field] = cid
            else:
                left.append(cid)            # the server already has one; keep it visible
                continue
            moved.append(f"{field} {cid} -> server {gid}")
        dcfg[field] = left if field in LIST_FIELDS else ",".join(left)
    prompts = dcfg.get("guildPrompts")
    if isinstance(prompts, dict) and prompts:
        for gid, text in list(prompts.items()):
            e = entry(gid)
            if text and not str(e.get("systemPrompt") or "").strip():
                e["systemPrompt"] = text
                moved.append(f"guildPrompts -> server {gid}")
            prompts.pop(gid)
    return moved


def key_parts(key):
    """Conversation key -> (guild_id, channel_id). Keys look like
    "guild:<guild>:<channel>", "voice:<guild>", "dm:<user>" or "gui"."""
    parts = str(key).split(":")
    if parts[0] == "guild" and len(parts) >= 3:
        return parts[1], parts[2]
    if parts[0] == "voice" and len(parts) >= 2:
        return parts[1], None
    return None, None


class State:
    """In-memory state shared by every component."""

    def __init__(self, cfg=None):
        self.mode = (cfg or load_config()).get("profiles", {}).get("mode", "casual")

    @property
    def profile_name(self):
        return self.mode

    def system_prompt(self, cfg):
        profiles = cfg.get("profiles", {})
        prof = profiles.get(self.profile_name, {})
        return prof.get("systemPrompt") or cfg.get("ai", {}).get("systemPrompt", "")
