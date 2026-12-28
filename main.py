"""Rivalz single-file bot.
Run with: py rivalz_supabase.py
Dependencies: see requirements.txt.
Set DISCORD_TOKEN and DATABASE_URL in .env or the environment.
"""

"""
Rivalz - Matchmaking bot for Duels and Squad Up

FILE 1 of 3 - rivalz_core.py  (loaded first)
  config, Supabase storage, Roblox helpers, per-server setup, card builders, ticket state,
  ticket card, logs/results, ticket creation, challenge DMs, request flow, spectators.
FILE 2 of 3 - rivalz_play.py
  "Rivalz <command>" text commands, ticket buttons (join/scores/end), settings + help + main panel, Squad Up.
FILE 3 of 3 - main.py  (the one you run:  py main.py)
  the Bot class, leaderboards (images, storage, streaks, names), /authorize + /build, slash commands, /member stats.

The three files share ONE set of names: main.py links them together right before the bot starts,
so a function in any file can call a function in any other file exactly like in the old single file.

Requires: discord.py >= 2.6 (Components V2 + modal selects), aiohttp, python-dotenv, Pillow
Needs the MESSAGE CONTENT INTENT enabled in the Developer Portal (Bot tab) for the "Rivalz <command>" messages.
"""
import asyncio
import hashlib
import io
import json
import math
import random
from collections import deque
import shutil
import sqlite3
import tempfile
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote as urlquote, urlparse


# Install dependencies with: py -m pip install -r requirements.txt
import psycopg

import aiohttp  # noqa: E402
import discord  # noqa: E402
from discord import app_commands  # noqa: E402
from discord.ext import commands, tasks  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"), override=False)
START_TIME = time.time()
# A single file is used for the bot's version fingerprint.
try:
    with open(__file__, "rb") as _source:
        CODE_HASH = hashlib.sha1(_source.read()).hexdigest()[:12]
except OSError:
    CODE_HASH = "unknown"


# ============================================================ config
def env_int(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


TOKEN = os.getenv("DISCORD_TOKEN", "")
OWNER_ID = env_int("OWNER_ID")
STAFF_ROLE_ID = env_int("STAFF_ROLE_ID")
DEVELOPER_URL = os.getenv("DEVELOPER_URL", "").strip() or (f"https://discord.com/users/{OWNER_ID}" if OWNER_ID else "")

# Your ORIGINAL server's channels. They are only used once, to move that server onto the new per-server
# setup (see migrate_legacy). Every other server gets its channels from /build.
LEGACY = {
    "panel": 1568343031294459904, "log": 1568525004164042842, "results": 1568527659334377492,
    "duel_lb": 1568637988164862133,
    "cat_main": 1568343167437115423, "cat_tickets": 1568527718419664927,
    "ongoing": 1568968016493027328, "ongoing_role": 1568968211083567195,
    "streaks": 1570471881520451795,
    "squad_lobby": 1585510108585267221,
}

EXPIRY_MINUTES = env_int("CHALLENGE_EXPIRY_MINUTES", 30)
MAX_ROUNDS = env_int("MAX_ROUNDS", 25)
# Spectators have NO limit. A member can only spectate ONE live match at a time (see active_spectating).
RIVALZ_COOLDOWN = 3           # seconds between "Rivalz <command>" messages from the same person (the developer is exempt)
LB_RESET_ID = ""   # leaderboard wipe is DISABLED. Nothing is ever reset or deleted by an update.
MSG_NOTICE_AT = 10            # the "Match Details" card is posted at the 10th message of a ticket ...
MSG_NOTICE_REMOVE_AT = 20     # ... and removed again at the 20th message
LB_MODES = ("duel",)

def find_gif() -> str:
    for p in (os.path.join(BASE_DIR, "panel.gif"), os.path.join(BASE_DIR, "assets", "panel.gif")):
        if os.path.isfile(p):
            return p
    return ""


GIF_PATH = find_gif()


def find_asset(name: str) -> str:
    """A picture / gif that lives next to main.py (or in an assets folder)."""
    for p in (os.path.join(BASE_DIR, name), os.path.join(BASE_DIR, "assets", name)):
        if os.path.isfile(p):
            return p
    return ""


DUEL_GIF = find_asset("duel.gif")   # the banner on every Duel ticket (put duel.gif next to main.py)
# Local data is kept beside the bot unless DATA_DIR is set.
DATA_DIR = os.getenv("DATA_DIR", "").strip() or BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)
DATA_FILE = os.path.join(DATA_DIR, "rivalz_data.json")

MODES = {
    "duel": {
        "name": "Duel",
        "prefix": "clash",
        "taunt": "> Prove who is stronger. Accept to open a private ticket and voice channel.",
        "colour": 0xE74C3C,
    },
}
GREEN, RED, GREY = 0x2ECC71, 0xE74C3C, 0x95A5A6
STATUS_TEXT = {"open": "Open", "ended": "Ended", "finished": "Recorded"}


# ============================================================ Supabase PostgreSQL storage
# DATABASE_URL is the PostgreSQL connection string from the Supabase dashboard.
DB_FILE = os.path.join(DATA_DIR, "rivalz.sqlite3")  # legacy import and backup filename
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()


class PostgresStore:
    """Small synchronous adapter for the bot's existing database operations."""
    def __init__(self, url):
        self.conn = psycopg.connect(url, autocommit=True, connect_timeout=15)
        self._transaction = None

    @staticmethod
    def sql(query):
        # Keep the bot's table names separate from other Supabase project tables.
        query = re.sub(r"\b(kv|matches)\b", lambda m: "rivalz." + m.group(0), query)
        return query.replace("?", "%s")

    def execute(self, query, params=()):
        return self.conn.execute(self.sql(query), params)

    def executemany(self, query, rows):
        if rows:
            with self.conn.cursor() as cur:
                cur.executemany(self.sql(query), rows)

    def __enter__(self):
        self._transaction = self.conn.transaction()
        self._transaction.__enter__()
        return self

    def __exit__(self, *args):
        return self._transaction.__exit__(*args)

    def backup(self, target):
        """Export a consistent SQLite-compatible snapshot for the existing backup commands."""
        with self.conn.transaction():
            self.conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            kv = self.execute("SELECT key, value FROM kv").fetchall()
            matches = self.execute("SELECT g, m, n, ts, w, l, ws, ls FROM matches").fetchall()
        target.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        target.execute("""CREATE TABLE IF NOT EXISTS matches (
            g INTEGER NOT NULL, m TEXT NOT NULL, n INTEGER NOT NULL, ts INTEGER NOT NULL,
            w INTEGER NOT NULL, l INTEGER NOT NULL, ws INTEGER, ls INTEGER, PRIMARY KEY (g, m, n))""")
        target.executemany("INSERT INTO kv (key, value) VALUES (?, ?)", kv)
        target.executemany("INSERT INTO matches (g, m, n, ts, w, l, ws, ls) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", matches)
        target.commit()


def open_db():
    if not DATABASE_URL:
        raise SystemExit("Set DATABASE_URL in .env to your Supabase PostgreSQL connection string.")
    db = PostgresStore(DATABASE_URL)
    db.conn.execute("CREATE SCHEMA IF NOT EXISTS rivalz")
    db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS matches (
        g BIGINT NOT NULL, m TEXT NOT NULL, n BIGINT NOT NULL, ts BIGINT NOT NULL,
        w BIGINT NOT NULL, l BIGINT NOT NULL, ws BIGINT, ls BIGINT, PRIMARY KEY (g, m, n))""")
    return db


def import_local_database(db):
    """Import the old SQLite database only into an empty Supabase database."""
    if not os.path.isfile(DB_FILE):
        return
    if db.execute("SELECT 1 FROM kv LIMIT 1").fetchone() or db.execute("SELECT 1 FROM matches LIMIT 1").fetchone():
        return
    source = sqlite3.connect(Path(DB_FILE).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        kv = source.execute("SELECT key, value FROM kv").fetchall()
        matches = source.execute("SELECT g, m, n, ts, w, l, ws, ls FROM matches").fetchall()
    finally:
        source.close()
    if not kv and not matches:
        return
    with db:
        db.executemany("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING", kv)
        db.executemany("""INSERT INTO matches (g, m, n, ts, w, l, ws, ls) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                          ON CONFLICT (g, m, n) DO NOTHING""", matches)
    print(f"Imported {len(kv)} records and {len(matches)} matches from the local SQLite database.")


DB = open_db()
import_local_database(DB)


def daily_backup():
    """One consistent copy of the whole database per day in DATA_DIR/backups (the last 14 are kept)."""
    try:
        folder = os.path.join(DATA_DIR, "backups")
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, datetime.now(timezone.utc).strftime("rivalz_%Y-%m-%d.sqlite3"))
        if os.path.exists(dest):
            return
        out = sqlite3.connect(dest)
        try:
            DB.backup(out)
        finally:
            out.close()
        for old in sorted(os.listdir(folder))[:-14]:
            os.remove(os.path.join(folder, old))
    except Exception as exc:
        print(f"Daily backup failed: {exc!r}")


class Store:
    """Everything except the leaderboard matches. Same store.d dict as before, saved into PostgreSQL (table kv),
    one row per top-level key. An old rivalz_data.json is imported once when the database is new."""
    def __init__(self, path: str):
        self.legacy = path
        self.d = {}
        self._saved = {}
        rows = DB.execute("SELECT key, value FROM kv WHERE key != 'lb_meta'").fetchall()
        for k, v in rows:
            try:
                self.d[k] = json.loads(v)
                self._saved[k] = v
            except Exception as exc:
                print(f"Could not read saved data '{k}': {exc}")
        if not rows and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    self.d = json.load(fh)
                print(f"Imported {path} into the database.")
            except Exception as exc:
                print(f"Could not read {path}, starting fresh: {exc}")
                self.d = {}
        self.d.setdefault("counters", {})
        for mode in ("duel",):
            self.d["counters"].setdefault(mode, 0)
        for key in ("challenges", "profiles", "tickets", "archive", "guilds"):
            self.d.setdefault(key, {})
        self.d.setdefault("matches", [])
        self.d.setdefault("trusted", [])   # users the developer trusted (R ta @user): they can use every owner command
        self.save()

    def save(self):
        changed = []
        with DB:  # update the cache after the transaction succeeds
            for k, val in self.d.items():
                txt = json.dumps(val, separators=(",", ":"))
                if self._saved.get(k) != txt:
                    DB.execute("INSERT INTO kv (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, txt))
                    changed.append((k, txt))
        self._saved.update(changed)


store = Store(DATA_FILE)


# ============================================================ roblox helpers
class RobloxClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.s = session

    async def _post(self, url, body):
        try:
            async with self.s.post(url, json=body, headers={"Content-Type": "application/json"},
                                   timeout=aiohttp.ClientTimeout(total=12)) as r:
                try:
                    return r.status, await r.json(content_type=None)
                except Exception:
                    return r.status, None
        except Exception:
            return 0, None

    async def user_by_name(self, name: str):
        st, data = await self._post(
            "https://users.roblox.com/v1/usernames/users",
            {"usernames": [name], "excludeBannedUsers": False},
        )
        try:
            u = data["data"][0]
            return {"id": int(u["id"]), "name": u["name"], "display": u.get("displayName") or u["name"]}
        except Exception:
            return None

    async def avatars(self, ids):
        """Headshot image urls keyed by Roblox user id."""
        try:
            async with self.s.get(
                "https://thumbnails.roblox.com/v1/users/avatar-headshot",
                params={"userIds": ",".join(str(i) for i in ids), "size": "150x150", "format": "Png", "isCircular": "false"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                data = await r.json(content_type=None)
            return {int(x["targetId"]): x["imageUrl"] for x in data.get("data", []) if x.get("imageUrl")}
        except Exception:
            return {}


# ============================================================ per-server setup + authorization
def gcfg(gid) -> dict:
    """Saved setup for one server: authorized flag, channel ids, category ids, leaderboard message ids."""
    g = store.d["guilds"].setdefault(str(gid), {})
    g.setdefault("authorized", False)
    for key in ("ch", "cat", "lb_msg", "lb_period", "role"):
        g.setdefault(key, {})
    return g


def is_authorized(gid) -> bool:
    return bool(gid) and bool(store.d["guilds"].get(str(gid), {}).get("authorized"))


# Authorized servers are ALSO remembered in a tiny separate file, in the AUTHORIZED_GUILDS variable, and any server
# owned by the developer is trusted automatically. So an update / redeploy / wiped database never makes the bot say
# "not authorized yet" in a server that was already set up.
AUTH_BACKUP = os.path.join(DATA_DIR, "authorized_guilds.json")
ENV_AUTH_GUILDS = {int(x) for x in re.findall(r"\d{15,20}", os.getenv("AUTHORIZED_GUILDS", ""))}


def sync_auth_backup():
    try:
        ids = sorted(int(g) for g, c in store.d["guilds"].items() if c.get("authorized"))
        with open(AUTH_BACKUP, "w", encoding="utf-8") as fh:
            json.dump(ids, fh)
    except Exception as exc:
        print(f"Could not save the authorized-server list: {exc!r}")


def authorize_guild(gid, by=None):
    cfg = gcfg(gid)
    cfg["authorized"] = True
    if by:
        cfg["authorized_by"], cfg["authorized_at"] = by, int(time.time())
    store.save()
    sync_auth_backup()


def restore_authorization(guilds):
    """Run at start-up (after every update): re-authorize servers that were authorized before."""
    remembered = set(ENV_AUTH_GUILDS)
    try:
        with open(AUTH_BACKUP, "r", encoding="utf-8") as fh:
            remembered |= {int(x) for x in json.load(fh)}
    except Exception:
        pass
    changed = False
    for guild in guilds:
        if is_authorized(guild.id):
            continue
        if guild.id in remembered or (OWNER_ID and guild.owner_id == OWNER_ID):
            gcfg(guild.id)["authorized"] = True
            changed = True
            print(f"Re-authorized {guild.name} automatically.")
    if changed:
        store.save()
    sync_auth_backup()


def cfg_channel_id(gid, key):
    return gcfg(gid)["ch"].get(key)


# ============================================================ manual server link (set while requesting)
# Links we accept when a player pastes one (only the ids are kept; every link we show is a normal Roblox link).
LINK_HOSTS = {"roblox.com", "www.roblox.com", "web.roblox.com", "roseal.live", "www.roseal.live"}
JOB_RE = re.compile(r"^[0-9a-fA-F-]{32,40}$")
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
SERVER_HELP = (
    "> Paste a Roblox server link. These work:\n"
    "> - a Roblox join link (`roblox.com/games/start?placeId=...&gameInstanceId=...`)\n"
    "> - a **private server** link (`roblox.com/games/ID/name?privateServerLinkCode=...`)\n"
    "> - a Roblox **share** link (`roblox.com/share?code=...&type=ExperienceInvite`)")


def parse_server_link(raw):
    """Turn whatever the player pasted into a clean server dict, or None. We only ever keep ids, never the
    pasted text, and rebuild every URL ourselves, so a link can not send anyone to another website."""
    raw = (raw or "").strip().strip("<>").strip()
    if not raw:
        return None
    params, path = {}, ""
    low = raw.lower()
    if low.startswith("roblox://"):
        query = raw.split("?", 1)[1] if "?" in raw else raw[len("roblox://"):]
        params = {k.lower(): v[0] for k, v in parse_qs(query).items() if v}
    else:
        if "://" not in raw:
            raw = "https://" + raw
        try:
            u = urlparse(raw)
        except ValueError:
            return None
        if (u.hostname or "").lower() not in LINK_HOSTS:
            return None
        params = {k.lower(): v[0] for k, v in parse_qs(u.query).items() if v}
        path = u.path or ""

    if path.rstrip("/").lower() == "/share" or ("code" in params and params.get("type")):
        code, stype = params.get("code", ""), params.get("type", "")
        kinds = {"experienceinvite": "ExperienceInvite", "server": "Server"}
        if CODE_RE.match(code) and stype.lower() in kinds:
            return {"kind": "share", "code": code, "stype": kinds[stype.lower()]}
        return None

    place = params.get("placeid", "")
    if not place:
        m = re.match(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?games/(\d+)", path, re.I)
        place = m.group(1) if m else ""
    if not place.isdigit():
        return None
    job = params.get("gameinstanceid", "")
    code = params.get("linkcode") or params.get("privateserverlinkcode") or ""
    if job and JOB_RE.match(job):
        return {"kind": "public", "place": place, "job": job}
    if code and CODE_RE.match(code):
        return {"kind": "private", "place": place, "code": code}
    return None


def server_url(srv):
    """The Roblox join link for a saved server dict, or None."""
    if not srv:
        return None
    kind = srv.get("kind")
    if kind == "public":
        return f"https://www.roblox.com/games/start?placeId={srv['place']}&gameInstanceId={srv['job']}"
    if kind == "private":
        return f"https://www.roblox.com/games/start?placeId={srv['place']}&linkCode={srv['code']}"
    if kind == "share":
        return f"https://www.roblox.com/share?code={srv['code']}&type={srv.get('stype', 'ExperienceInvite')}"
    return None


def server_label(srv) -> str:
    return {"public": "Public server", "private": "Private server", "share": "Share link"}.get((srv or {}).get("kind"), "Not set")


# ============================================================ card builders
def esc(v) -> str:
    return str(v).replace("`", "'")


def md(v) -> str:
    return re.sub(r"([\\_*~`|>])", r"\\\1", str(v))


def field(label: str, value) -> str:
    return f"**{label}:** `{esc(value)}`"


def rounds_text(n: int) -> str:
    return f"First to {n}"


def max_total_rounds(n: int) -> int:
    """First to N: the most rounds a match can last is 2N-1 (first to 5 -> 9 rounds)."""
    return max(1, 2 * n - 1)


def add_buttons(container, buttons):
    container.add_item(discord.ui.Separator(visible=False))
    for i in range(0, len(buttons), 5):
        row = discord.ui.ActionRow()
        for b in buttons[i:i + 5]:
            row.add_item(b)
        container.add_item(row)


def build_card(title, sections, *, accent=None, buttons=None, top_text=None, media=None, timeout=None):
    view = discord.ui.LayoutView(timeout=timeout)
    if top_text:
        view.add_item(discord.ui.TextDisplay(top_text))
    container = discord.ui.Container(accent_colour=accent)
    container.add_item(discord.ui.TextDisplay(f"## {title}"))
    for sec in sections:
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(sec if isinstance(sec, str) else "\n".join(sec)))
    if media:
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media=media)
        container.add_item(gallery)
    if buttons:
        add_buttons(container, buttons)
    view.add_item(container)
    return view


async def safe_reply(interaction: discord.Interaction, text: str):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


async def notice(interaction: discord.Interaction, title: str, text, *, accent=RED):
    """Ephemeral card reply that works whether or not the interaction was already answered."""
    view = build_card(title, [text if isinstance(text, (list, str)) else str(text)], accent=accent)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(view=view, ephemeral=True)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)
    except discord.HTTPException:
        pass


async def guard(interaction: discord.Interaction, gid=None) -> bool:
    """True when this server is authorized. Otherwise replies and returns False. The developer always passes."""
    gid = gid or interaction.guild_id
    if is_owner(interaction.user) or is_authorized(gid):
        return True
    await notice(interaction, "Not Authorized",
                 "> Rivalz is not authorized in this server yet. The bot owner needs to run `/authorize`.", accent=GREY)
    return False


async def try_dm(user, view):
    try:
        return await user.send(view=view)
    except (discord.Forbidden, discord.HTTPException):
        return None


async def edit_dm(ch, view):
    try:
        dm = bot.get_partial_messageable(ch["dm_channel_id"], type=discord.ChannelType.private)
        await dm.get_partial_message(ch["dm_message_id"]).edit(view=view)
    except Exception:
        pass


# ============================================================ ticket state helpers
def is_real_owner(user) -> bool:
    """Only the developer (OWNER_ID): the one person who can trust or untrust others."""
    return bool(OWNER_ID) and getattr(user, "id", None) == OWNER_ID


def is_trusted(user) -> bool:
    return getattr(user, "id", None) in set(store.d.get("trusted") or [])


def is_owner(user) -> bool:
    """The developer and every trusted user (R ta @user) bypass every restriction and can use every owner command."""
    return is_real_owner(user) or is_trusted(user)


def is_staff(user) -> bool:
    if is_owner(user):
        return True
    if isinstance(user, discord.Member):
        if user.guild_permissions.manage_channels:
            return True
        if STAFF_ROLE_ID and any(r.id == STAFF_ROLE_ID for r in user.roles):
            return True
    return False


def side_of(t, uid):
    for i, p in enumerate(t["p"]):
        if p["discord_id"] == uid:
            return i
    return None


def can_act(t, user) -> bool:
    return side_of(t, user.id) is not None or is_staff(user)


def scoreboard(t) -> str:
    p0, p1 = t["p"]
    s0, s1 = t["scores"]

    def f(s):
        return "-" if s is None else str(s)

    return f"**{md(p0['roblox_name'])}** `{f(s0)}` - `{f(s1)}` **{md(p1['roblox_name'])}**"


def result_text(t) -> str:
    s0, s1 = t["scores"]
    p0, p1 = t["p"]
    if s0 is None or s1 is None:
        return "Not recorded"
    if s0 > s1:
        return f"{p0['roblox_name']} wins"
    if s1 > s0:
        return f"{p1['roblox_name']} wins"
    return "Draw"


def profile_url(p) -> str:
    return f"https://www.roblox.com/users/{p['roblox_id']}/profile"


def vc_url(t):
    if t.get("vc_id"):
        return f"https://discord.com/channels/{t['guild_id']}/{t['vc_id']}"
    return None


# ============================================================ time + result helpers
def fmt_duration(seconds) -> str:
    seconds = max(0, int(seconds))
    h, r = divmod(seconds, 3600)
    m, s = divmod(r, 60)
    return f"{h}h {m}m {s}s" if h else f"{m}m {s}s"


def match_duration(t) -> str:
    return fmt_duration((t.get("ended_at") or time.time()) - t["created"])


def scores_plain(t) -> str:
    s0, s1 = t["scores"]
    return f"{'-' if s0 is None else s0} - {'-' if s1 is None else s1}"


def winner_index(t):
    s0, s1 = t["scores"]
    if s0 is None or s1 is None or s0 == s1:
        return None
    return 0 if s0 > s1 else 1


def profile_buttons(players):
    return [discord.ui.Button(label=f"{p['roblox_name']}'s Profile"[:80], url=profile_url(p)) for p in players]


def ticket_jump(t) -> str:
    return f"https://discord.com/channels/{t['guild_id']}/{t['channel_id']}"


# Resize the local GIF for Discord's wide media gallery without changing the source file.
_DUEL_GIF_CACHE = {}


def wide_duel_gif(path):
    from PIL import Image, ImageOps
    stat = os.stat(path)
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key in _DUEL_GIF_CACHE:
        return _DUEL_GIF_CACHE[key]
    frames, durations = [], []
    with Image.open(path) as source:
        loop = source.info.get("loop")
        count = getattr(source, "n_frames", 1)
        # Bound memory for long animations while retaining their total duration.
        stride = max(1, (count + 119) // 120)
        for i in range(count):
            source.seek(i)
            duration = max(20, int(source.info.get("duration", 100)))
            if i % stride and durations:
                durations[-1] += duration
                continue
            frame = source.convert("RGBA")
            bg = Image.new("RGBA", frame.size, (30, 31, 34, 255))
            bg.alpha_composite(frame)
            frames.append(ImageOps.fit(bg.convert("RGB"), (1050, 500), method=Image.Resampling.LANCZOS))
            durations.append(duration)
    if not frames:
        raise ValueError("The GIF has no frames")
    result = None
    # Try smaller output dimensions if the animation is too large for a Discord upload.
    for size in ((1050, 500), (840, 400), (672, 320)):
        resized = [f.resize(size, Image.Resampling.LANCZOS) for f in frames]
        out = io.BytesIO()
        options = dict(save_all=True, append_images=resized[1:], duration=durations, disposal=2, optimize=True)
        if loop is not None:
            options["loop"] = loop
        resized[0].save(out, format="GIF", **options)
        result = out.getvalue()
        if len(result) <= 9 * 1024 * 1024:
            break
    if len(result) > 9 * 1024 * 1024 and stat.st_size < len(result):
        result = Path(path).read_bytes()
    _DUEL_GIF_CACHE.clear()
    _DUEL_GIF_CACHE[key] = result
    return result


async def duel_banner_file():
    if not DUEL_GIF:
        return None
    try:
        data = await asyncio.to_thread(Path(DUEL_GIF).read_bytes)
        return discord.File(io.BytesIO(data), filename="duel.gif")
    except OSError as exc:
        print(f"Could not load duel.gif: {exc!r}")
        return None


# The opened Duel card uses a rendered information panel for the two-column layout.
_DUEL_AVATAR_CACHE = {}


def render_duel_info(t, avatars):
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (1200, 430), (45, 47, 51))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, 694, 429), radius=22, fill=(33, 35, 38))
    d.rounded_rectangle((710, 0, 1199, 429), radius=22, fill=(33, 35, 38))

    def label(x, y, value, size, colour, max_width=400, weight="medium"):
        font, value = _fit_text(d, str(value), weight, size, max_width, min_size=15)
        d.text((x, y), value, font=font, fill=colour)

    for i, player in enumerate(t["p"]):
        y = 24 + i * 207
        colour = (235, 77, 69) if i == 0 else (75, 135, 250)
        d.rounded_rectangle((22, y + 7, 178, y + 163), radius=18, fill=(67, 81, 113) if i == 0 else (104, 70, 80))
        pic = _rounded_avatar(avatars[i], 156, 18, player.get("roblox_name") or "?", (67, 81, 113) if i == 0 else (104, 70, 80))
        im.paste(pic, (22, y + 7), pic)
        title = "Challenger" if i == 0 else "Rival"
        d.rounded_rectangle((201, y + 6, 344 if i == 0 else 284, y + 40), radius=16, fill=colour)
        label(215, y + 9, title, 20, (255, 255, 255), 130, "bold")
        label(201, y + 49, player.get("roblox_display") or player["roblox_name"], 33, (245, 245, 247), 467, "bold")
        label(201, y + 96, "@" + player["roblox_name"], 24, (60, 185, 245), 467)
        label(201, y + 134, "Discord ID: " + str(player["discord_id"]), 19, (173, 178, 190), 467)
    d.line((22, 215, 670, 215), fill=(70, 73, 78), width=2)

    label(737, 23, "Match Info", 32, (245, 245, 247), 420, "bold")
    rows = [("Mode", MODES[t["mode"]]["name"]), ("Rounds", rounds_text(t["rounds"])),
            ("Status", STATUS_TEXT[t["status"]])]
    if t.get("server"):
        rows.append(("Server", server_label(t["server"]) + " set"))
    for i, (key, val) in enumerate(rows):
        y = 78 + i * 49
        label(737, y, key, 23, (169, 175, 185), 145, "bold")
        label(900, y, val, 23, (239, 240, 243), 267)
    d.line((737, 292, 1170, 292), fill=(70, 73, 78), width=2)
    label(737, 306, "Scoreboard", 30, (245, 245, 247), 420, "bold")
    scores = ["-" if x is None else str(x) for x in t["scores"]]
    label(737, 365, t["p"][0]["roblox_name"], 22, (235, 77, 69), 137, "bold")
    label(882, 365, scores[0] + "  -  " + scores[1], 23, (235, 237, 240), 100, "bold")
    label(991, 365, t["p"][1]["roblox_name"], 22, (75, 135, 250), 180, "bold")
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue()


async def duel_info_file(t):
    try:
        async def avatar(p):
            url = p.get("avatar")
            if not url:
                return None
            if url not in _DUEL_AVATAR_CACHE:
                try:
                    data = await asyncio.wait_for(download_bytes(url, 5_000_000), timeout=4)
                except asyncio.TimeoutError:
                    data = None
                if data:
                    if len(_DUEL_AVATAR_CACHE) >= 128:
                        _DUEL_AVATAR_CACHE.pop(next(iter(_DUEL_AVATAR_CACHE)))
                    _DUEL_AVATAR_CACHE[url] = data
                return data
            return _DUEL_AVATAR_CACHE[url]

        pictures = await asyncio.gather(*(avatar(p) for p in t["p"]))
        data = await asyncio.to_thread(render_duel_info, t, pictures)
        return discord.File(io.BytesIO(data), filename="duel_info.png")
    except Exception as exc:
        print(f"Could not render the Duel information panel: {exc!r}")
        return None


# ============================================================ ticket card
def ticket_view(t, ping=False):
    m = MODES[t["mode"]]
    p0, p1 = t["p"]
    status = t["status"]
    view = discord.ui.LayoutView(timeout=None)
    if ping:
        view.add_item(discord.ui.TextDisplay(f"<@{p0['discord_id']}> <@{p1['discord_id']}>"))

    c = discord.ui.Container(accent_colour=m["colour"] if status == "open" else GREY)
    title = discord.ui.TextDisplay(f"## {m['name']} Ticket #{t['number']:03d}")
    if status == "open":
        c.add_item(discord.ui.Section(title, accessory=TicketEditButton("duel", t["channel_id"])))
    else:
        c.add_item(title)
    if t.get("banner"):   # the duel.gif that was attached when the ticket was opened
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://duel.gif")
        c.add_item(gallery)

    if status == "open" and t.get("duel_panel"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://duel_info.png")
        c.add_item(gallery)
        # Keep player links and mentions usable outside the rendered panel.
        c.add_item(discord.ui.TextDisplay(
            f"[{md(p0['roblox_name'])}]({profile_url(p0)}) | <@{p0['discord_id']}>  •  "
            f"[{md(p1['roblox_name'])}]({profile_url(p1)}) | <@{p1['discord_id']}>"))
    else:
        for i, (label, dot, p) in enumerate((("Challenger", "\U0001F534", p0), ("Rival", "\U0001F535", p1))):
            c.add_item(discord.ui.Separator())
            body = discord.ui.TextDisplay(
                f"{dot} **{label}**\n"
                f"### [{md(p['roblox_display'])}]({profile_url(p)})\n"
                f"[@{md(p['roblox_name'])}]({profile_url(p)}) | <@{p['discord_id']}>")
            if p.get("avatar"):   # the player's Roblox picture
                c.add_item(discord.ui.Section(body, accessory=discord.ui.Thumbnail(p["avatar"])))
            else:
                c.add_item(body)

        info = (
            "### Match Info\n"
            f"> **Mode:** `{m['name']}`\n"
            f"> **Rounds:** `{rounds_text(t['rounds'])}`\n"
            f"> **Status:** `{STATUS_TEXT[status]}`")
        if t.get("server"):
            info += f"\n> **Server:** `{server_label(t['server'])} set`"
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(info))
        c.add_item(discord.ui.TextDisplay(f"### Scoreboard\n> {scoreboard(t)}"))

    if status != "open":
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(f"### Result\n> `{esc(result_text(t))}`"))

    if status == "open":
        timeline = f"**Live Timer:** <t:{int(t['created'])}:R>  |  **Opened:** <t:{int(t['created'])}:t>"
    else:
        timeline = f"**Duration:** `{match_duration(t)}`"
    if t.get("vc_id"):
        timeline += f"\n**Voice:** <#{t['vc_id']}>"
    specs = t.get("spectators") or []
    if specs:
        timeline += f"\n**Spectators:** `{spec_count(t)}`"
        for sp in specs[:12]:
            who = f" (`@{esc(sp['roblox_name'])}`)" if sp.get("roblox_name") else ""
            timeline += f"\n- <@{sp['discord_id']}>{who}"
    c.add_item(discord.ui.Separator())
    vcu = vc_url(t)
    if vcu:   # Join VC sits on the right of the timer, like the design
        c.add_item(discord.ui.Section(discord.ui.TextDisplay(timeline),
                                      accessory=discord.ui.Button(label="Join VC", url=vcu)))
    else:
        c.add_item(discord.ui.TextDisplay(timeline))

    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(
        f"-# Ticket opened by <@{p0['discord_id']}> | `{esc(p0['roblox_name'])}` | {STATUS_TEXT[status]}"))

    if status == "open":
        buttons = []
        for i, p in enumerate((p0, p1)):   # "Add Score: <name>" x2, then Join, Profiles, End
            b = TicketButton(f"s{i}")
            b.item.label = f"Add Score: {p.get('roblox_display') or p['roblox_name']}"[:80]
            buttons.append(b)
        buttons += [TicketButton("join"), TicketButton("prof"), TicketButton("end")]
    else:
        buttons = [TicketButton("prof")]
    add_buttons(c, buttons)
    view.add_item(c)
    return view


async def refresh_ticket(t):
    try:
        channel = bot.get_channel(t["channel_id"]) or await bot.fetch_channel(t["channel_id"])
        if t["status"] == "open":
            panel = await duel_info_file(t)
            banner = await duel_banner_file() if t.get("banner") and t.get("duel_banner_version") != 4 else None
            if panel or banner:
                message = await channel.fetch_message(t["message_id"])
                replaced = {"duel_info.png"} if panel else set()
                if banner:
                    replaced.add("duel.gif")
                kept = [a for a in message.attachments if a.filename not in replaced]
                t["duel_panel"] = panel is not None
                await message.edit(view=ticket_view(t), attachments=kept + ([banner] if banner else []) + ([panel] if panel else []))
                if banner:
                    t["wide_gif"] = True
                    t["duel_banner_version"] = 4
                store.save()
                return
            t["duel_panel"] = False
        await channel.get_partial_message(t["message_id"]).edit(view=ticket_view(t))
    except discord.HTTPException as exc:
        print(f"Could not refresh ticket card: {exc!r}")


async def refresh_wide_duel_banners():
    """Update older open Duel cards one at a time after startup."""
    for t in list(store.d["tickets"].values()):
        if t.get("status") == "open" and t.get("banner") and t.get("duel_banner_version") != 4:
            try:
                await refresh_ticket(t)
            except Exception as exc:
                print(f"Could not update an older Duel banner: {exc!r}")
            await asyncio.sleep(.5)


def summary_sections(ch, requester_mention, opponent_mention):
    m = MODES[ch["mode"]]
    return [[
        f"**Challenger:** {requester_mention}",
        f"**Rival:** {opponent_mention}",
        field("Mode", m["name"]),
        field("Rounds", rounds_text(ch["rounds"])),
    ]]


def challenge_dm_view(ch, requester):
    m = MODES[ch["mode"]]
    sections = [
        [f"> **{requester.display_name}** has challenged you to a **{m['name']}**.", m["taunt"]],
        [
            f"**Challenger:** {requester.mention} (`@{esc(requester.name)}`)",
            field("Mode", m["name"]),
            field("Rounds", rounds_text(ch["rounds"])),
            field("Server", server_label(ch.get("server"))),
        ],
        [f"> This challenge expires <t:{int(ch['expires'])}:R>."],
    ]
    return build_card("You Have Been Challenged", sections, accent=m["colour"],
                      buttons=[ChallengeButton("acc", ch["id"]), ChallengeButton("dec", ch["id"])])


# ============================================================ logs + results channels
NO_PING = discord.AllowedMentions.none()


async def get_channel_safe(cid: int):
    try:
        return bot.get_channel(cid) or await bot.fetch_channel(cid)
    except discord.HTTPException as exc:
        print(f"Could not reach channel {cid}: {exc!r}")
        return None


async def send_to(cid: int, view, file=None, files=None):
    chan = await get_channel_safe(cid)
    if not chan:
        return None
    try:
        kwargs = {"view": view, "allowed_mentions": NO_PING}
        if files:
            kwargs["files"] = files
        elif file:
            kwargs["file"] = file
        return await chan.send(**kwargs)
    except discord.HTTPException as exc:
        print(f"Send to {cid} failed: {exc!r}")
        return None


async def send_cfg(gid, key, view, file=None, files=None):
    """Send to one of this server's saved channels (panel, log, results, ...)."""
    cid = cfg_channel_id(gid, key)
    if not cid:
        return None
    return await send_to(cid, view, file=file, files=files)


async def log_opened(t):
    m = MODES[t["mode"]]
    p0, p1 = t["p"]
    sections = [
        [f"**Challenger:** <@{p0['discord_id']}>",
         f"**Rival:** <@{p1['discord_id']}>",
         field("Rounds", rounds_text(t["rounds"])),
         f"**Opened:** <t:{int(t['created'])}:F>"],
        [f"-# Ticket: <#{t['channel_id']}>"],
        ["-# Rivalz"],
    ]
    buttons = [discord.ui.Button(label="More Info", url=ticket_jump(t))]
    await send_cfg(t["guild_id"], "log", build_card(f"🎫 {m['name']}-ticket #{t['number']:03d} Opened", sections,
                                             accent=m["colour"], buttons=buttons))


async def log_closed(t, by_id):
    m = MODES[t["mode"]]
    sections = [
        [field("Result", result_text(t)),
         field("Score", scores_plain(t)),
         field("Duration", match_duration(t)),
         f"**Created:** <t:{int(t['created'])}:F>",
         f"**Closed:** <t:{int(t.get('ended_at') or time.time())}:F>",
         f"**Ended By:** <@{by_id}>"],
        ["-# Check the full result in the results channel."],
        ["-# Rivalz"],
    ]
    buttons = [discord.ui.Button(label="More Info", url=ticket_jump(t)),
               LogSpectatorsButton(t["guild_id"], t["mode"], t["number"])]
    await send_cfg(t["guild_id"], "log", build_card(f"{m['name']}-ticket #{t['number']:03d} Closed", sections,
                                             accent=GREY, buttons=buttons))


def archive_of(t) -> dict:
    return {
        "mode": t["mode"], "number": t["number"], "rounds": t["rounds"], "p": t["p"], "scores": t["scores"],
        "guild_id": t["guild_id"], "created": t["created"], "result_url": t.get("result_url"), "server": t.get("server"),
        "reopened": False, "deleted_by": None, "deleted_at": 0, "spectators": list(t.get("spectators") or []),
    }


def deleted_view(a, key, reopened_by=None):
    m = MODES[a["mode"]]
    fields = [f"**Deleted By:** <@{a['deleted_by']}>", f"**Deleted:** <t:{int(a['deleted_at'])}:F>"]
    if reopened_by:
        fields.append(f"**Re-Opened By:** <@{reopened_by}>")
    buttons = []
    if not reopened_by:
        buttons.append(ReopenButton(key))
    if a.get("result_url"):
        buttons.append(discord.ui.Button(label="More Info", url=a["result_url"]))
    buttons.append(discord.ui.Button(label="Open Profile", url=profile_url(a["p"][0])))  # the requester
    buttons.append(LogSpectatorsButton(a["guild_id"], a["mode"], a["number"]))
    return build_card(f"🗑️ {m['name']}-ticket #{a['number']:03d} Deleted", [fields, ["-# Rivalz"]],
                      accent=GREY, buttons=buttons)


def find_spectators(gid: int, mode: str, number: int):
    """Spectators of a match: from the live ticket, else from the archive. None = that match is not tracked any more."""
    for t in store.d["tickets"].values():
        if t.get("guild_id") == gid and t.get("mode") == mode and t.get("number") == number:
            return list(t.get("spectators") or [])
    found = None
    for a in store.d["archive"].values():
        if a.get("guild_id") == gid and a.get("mode") == mode and a.get("number") == number:
            found = a
    return None if found is None else list(found.get("spectators") or [])


class LogSpectatorsButton(discord.ui.DynamicItem[discord.ui.Button],
                          template=r"rv:logspec:(?P<gid>\d+):(?P<mode>duel):(?P<num>\d+)"):
    """On the closed / deleted ticket log cards: shows who watched that match."""
    def __init__(self, gid: int, mode: str, num: int):
        super().__init__(discord.ui.Button(label="Spectators", style=discord.ButtonStyle.secondary,
                                           custom_id=f"rv:logspec:{gid}:{mode}:{num}"))
        self.gid, self.mode, self.num = int(gid), mode, int(num)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["gid"]), match["mode"], int(match["num"]))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"LogSpectatorsButton error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        specs = find_spectators(self.gid, self.mode, self.num)
        title = f"{MODES[self.mode]['name']} #{self.num:03d} Spectators"
        if specs is None:
            return await notice(interaction, "Not Tracked", "> This match is no longer stored, so its spectators are unknown.",
                                accent=GREY)
        if not specs:
            return await interaction.response.send_message(view=build_card(
                title, ["> Nobody watched this match."], accent=GREY), ephemeral=True)
        lines = []
        for s in specs[:12]:
            who = f" (`@{esc(s['roblox_name'])}`)" if s.get("roblox_name") else ""
            tag = " - Developer" if s.get("dev") else ""
            joined = f" - joined <t:{int(s['joined'])}:R>" if s.get("joined") else ""
            lines.append(f"> <@{s['discord_id']}>{who}{tag}{joined}")
        await interaction.response.send_message(view=build_card(
            title, [[field("Spectators", len(specs))], lines], accent=GREY), ephemeral=True)


async def delete_result_message(url) -> bool:
    """Deletes a posted result card, given its https://discord.com/channels/<guild>/<channel>/<message> link."""
    m = re.search(r"/channels/\d+/(\d+)/(\d+)", url or "")
    if not m:
        return False
    chan = await get_channel_safe(int(m.group(1)))
    if not chan:
        return False
    try:
        await chan.get_partial_message(int(m.group(2))).delete()
        return True
    except discord.HTTPException:
        return False


class ReopenButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:reopen:(?P<key>[0-9a-f]{8})"):
    def __init__(self, key: str):
        super().__init__(discord.ui.Button(label="Re-Open Ticket", style=discord.ButtonStyle.primary,
                                           custom_id=f"rv:reopen:{key}"))
        self.key = key

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["key"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"ReopenButton error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        if not await guard(interaction):
            return
        a = store.d["archive"].get(self.key)
        if not a:
            return await notice(interaction, "Not Available", "> This ticket can no longer be re-opened.")
        if a.get("reopened"):
            return await notice(interaction, "Already Re-Opened", "> This ticket was already re-opened.")
        allowed = any(p["discord_id"] == interaction.user.id for p in a["p"]) or is_staff(interaction.user)
        if not allowed:
            return await notice(interaction, "Not Allowed", "> Only the two fighters or staff can re-open this ticket.")
        await interaction.response.defer(ephemeral=True)
        a["reopened"] = True  # guard against double clicks
        store.save()
        p0, p1 = a["p"]
        ch = {
            "id": "reopen", "mode": a["mode"], "rounds": a["rounds"], "server": a.get("server"),
            "requester": p0["discord_id"], "opponent": p1["discord_id"],
            "req": {k: p0.get(k) for k in ("roblox_id", "roblox_name", "roblox_display")},
            "opp": {k: p1.get(k) for k in ("roblox_id", "roblox_name", "roblox_display")},
        }
        try:
            channel, _t = await create_ticket(interaction.guild, ch, number=a["number"])
        except Exception as exc:
            a["reopened"] = False
            store.save()
            print(f"Re-open failed: {exc!r}")
            return await notice(interaction, "Re-Open Failed",
                                "> The ticket could not be re-opened. Both players must still be in the server.")
        unrecord_match(a["guild_id"], a["mode"], a["number"])
        schedule_lb_refresh(a["guild_id"])
        if a.get("result_url"):  # the old result must not stay in the results channel: the new one replaces it
            await delete_result_message(a["result_url"])
            a["result_url"] = None
            store.save()
        try:
            await interaction.message.edit(view=deleted_view(a, self.key, reopened_by=interaction.user.id),
                                           allowed_mentions=NO_PING)
        except discord.HTTPException:
            pass
        await interaction.followup.send(view=build_card(
            "Ticket Re-Opened", [f"> Your ticket is ready: {channel.mention}"], accent=GREEN,
            buttons=[discord.ui.Button(label="Open Ticket", url=channel.jump_url)]), ephemeral=True)


def result_view(t):
    m = MODES[t["mode"]]
    p0, p1 = t["p"]
    final = t["status"] != "open"
    w = winner_index(t)
    if None in t["scores"]:
        head, accent = "> **Not recorded**", GREY
    elif w is None:
        head, accent = "> **Draw**", GREY
    else:
        wp = t["p"][w]
        head, accent = f"> **Winner:** <@{wp['discord_id']}> (`{esc(wp['roblox_name'])}`)", GREEN
    end_ts = (t.get("ended_at") if final else None) or t.get("scored_at") or int(time.time())
    by = (t.get("ended_by") if final else None) or t.get("scored_by")
    bullets = [
        f"- **Players** - <@{p0['discord_id']}> vs <@{p1['discord_id']}>",
        f"- **Score** - {scoreboard(t)}",
        f"- **Rounds** - `{rounds_text(t['rounds'])}`",
        f"- **Duration** - `{fmt_duration(end_ts - t['created'])}`",
        f"- **{'Ended At' if final else 'Updated At'}** - <t:{int(end_ts)}:F>",
    ]
    if by:
        bullets.append(f"- **{'Ended By' if final else 'Updated By'}** - <@{by}>")
    note = ("-# This match is closed. The result is final." if final
            else "-# Live result. It becomes final when the ticket is ended.")
    return build_card(f"{m['name']} #{t['number']:03d} Result", [[head], bullets, [note]],
                      accent=accent, buttons=profile_buttons(t["p"]))


async def update_result(t, by_id=None, force=False, files=None) -> bool:
    """Post (or edit) the result card. Returns True when the card is up to date."""
    complete = None not in t["scores"]
    if not complete and not t.get("result_msg") and not force:
        return False
    if t["status"] == "open" and complete:
        t["scored_at"] = int(time.time())
        t["scored_by"] = by_id
        store.save()
    view = result_view(t)
    results_id = cfg_channel_id(t["guild_id"], "results")
    chan = await get_channel_safe(results_id) if results_id else None
    if not chan:
        return False
    if t.get("result_msg"):
        kwargs = {"attachments": files} if files else {}
        if not files and t.get("gank_card"):   # an edit must never drop the gank picture
            try:
                old = await chan.fetch_message(t["result_msg"])
                if old.attachments:
                    kwargs = {"attachments": list(old.attachments)}
            except discord.HTTPException:
                pass
        try:
            await chan.get_partial_message(t["result_msg"]).edit(view=view, allowed_mentions=NO_PING, **kwargs)
            return True
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            print(f"Could not edit the result card: {exc!r}")
            return False
    msg = await send_to(results_id, view, files=files)
    if msg:
        t["result_msg"], t["result_url"] = msg.id, msg.jump_url
        store.save()
        return True
    return False


# ============================================================ ticket creation
async def create_ticket(guild: discord.Guild, ch, number=None):
    m = MODES[ch["mode"]]
    if number is None:
        n = next_guild_ticket_number(guild.id, ch["mode"])
    else:
        n = number
    name = f"{m['prefix']}-{n:03d}"
    vc_name = f"{m['prefix'].title()} {n:03d}"

    cfg_g = gcfg(guild.id)
    cat_id = cfg_g["cat"].get("tickets")
    category = guild.get_channel(cat_id) if cat_id else None
    if not isinstance(category, discord.CategoryChannel):  # deleted or never built: make the tickets category again
        try:
            staff_r = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
            cat_ow = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                                            connect=True, speak=True)}
            if staff_r:
                cat_ow[staff_r] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
            category = await guild.create_category("TICKETS", overwrites=cat_ow, reason="Rivalz: tickets category was missing")
            cfg_g["cat"]["tickets"] = category.id
            store.save()
        except discord.HTTPException as exc:
            print(f"Could not recreate the tickets category: {exc!r}")
            category = None
    members = []
    for uid in (ch["requester"], ch["opponent"]):
        members.append(guild.get_member(uid) or await guild.fetch_member(uid))
    staff_role = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None

    text_ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                              embed_links=True, read_message_history=True, attach_files=True),
    }
    for mem in members:
        text_ow[mem] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                   read_message_history=True, attach_files=True)
    if staff_role:
        text_ow[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                          read_message_history=True)
    channel = await guild.create_text_channel(
        name, category=category, overwrites=text_ow,
        topic=f"{m['name']} #{n:03d} | challenge {ch['id']}", reason=f"Rivalz {m['name']} ticket")

    vc = None
    try:
        voice_ow = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True),
        }
        for mem in members:
            voice_ow[mem] = player_voice_overwrite(guild)
        if staff_role:
            voice_ow[staff_role] = player_voice_overwrite(guild)
        vc = await guild.create_voice_channel(vc_name, category=category, overwrites=voice_ow,
                                              reason=f"Rivalz {m['name']} voice channel")
    except discord.HTTPException as exc:
        print(f"Could not create the voice channel (give the bot Connect and Speak): {exc!r}")

    req, opp = ch["req"], ch["opp"]
    avatars = await bot.roblox.avatars([req["roblox_id"], opp["roblox_id"]])
    players = []
    for discord_id, prof in ((ch["requester"], req), (ch["opponent"], opp)):
        players.append({
            "discord_id": discord_id, "roblox_id": prof["roblox_id"], "roblox_name": prof["roblox_name"],
            "roblox_display": prof["roblox_display"], "avatar": avatars.get(prof["roblox_id"]),
        })

    t = {
        "challenge": ch["id"], "guild_id": guild.id, "channel_id": channel.id, "vc_id": vc.id if vc else None,
        "mode": ch["mode"], "number": n, "name": name, "rounds": ch["rounds"], "created": int(time.time()),
        "status": "open", "p": players, "scores": [None, None], "message_id": None, "server": ch.get("server"),
        "ended_at": None, "ended_by": None, "scored_at": None, "scored_by": None,
        "result_msg": None, "result_url": None,
        "gank_url": None, "gank_by": None, "gank_deadline": 0, "gank_msg": None,
        "spectators": [], "ongoing_msg": None, "msgs": 0, "notice_msg": None,
    }
    banner = await duel_banner_file()
    t["banner"] = banner is not None
    t["wide_gif"] = banner is not None
    t["duel_banner_version"] = 4 if banner else 0
    panel = await duel_info_file(t)
    t["duel_panel"] = panel is not None
    files = ([banner] if banner else []) + ([panel] if panel else [])
    try:
        msg = await channel.send(view=ticket_view(t, ping=True), **({"files": files} if files else {}))
    except discord.HTTPException as exc:
        print(f"Could not attach the Duel artwork, opening the ticket without it: {exc!r}")
        t["banner"] = False
        t["duel_panel"] = False
        msg = await channel.send(view=ticket_view(t, ping=True))
    t["message_id"] = msg.id
    store.d["tickets"][str(channel.id)] = t
    store.save()
    await log_opened(t)
    await post_ongoing(t)  # Ongoing-Ping: live card with a Join as Spectator button
    return channel, t


_ACCEPTING_CHALLENGES = set()


def challenge_ticket_id(ch):
    if not ch:
        return None
    if ch.get("ticket_channel_id"):
        return ch["ticket_channel_id"]
    return next((t["channel_id"] for t in store.d["tickets"].values()
                 if t.get("challenge") == ch.get("id") and t.get("guild_id") == ch.get("guild_id")), None)


def recover_challenge_state(ch):
    # A restarted process may have saved "accepting" before ticket creation finished.
    if ch and ch.get("status") == "accepting" and ch["id"] not in _ACCEPTING_CHALLENGES:
        cid = challenge_ticket_id(ch)
        if cid:
            ch["status"], ch["ticket_channel_id"] = "accepted", cid
        else:
            ch["status"] = "pending"
        store.save()


async def challenge_progress_reply(interaction, ch):
    status = ch.get("status") if ch else None
    if status == "accepting":
        text = "Your ticket is being created. Please wait a moment."
    elif status == "accepted":
        cid = challenge_ticket_id(ch)
        text = f"Your ticket is ready: <#{cid}>." if cid else "This challenge was already accepted."
    else:
        text = "This challenge is no longer active."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


async def process_accept(ch, rival, prof):
    """Create the ticket for an accepted challenge. Returns (channel, error)."""
    recover_challenge_state(ch)
    if ch.get("status") != "pending":
        return None, "challenge busy or closed"
    _ACCEPTING_CHALLENGES.add(ch["id"])
    ch["status"] = "accepting"
    ch["opp"] = {k: prof.get(k) for k in ("roblox_id", "roblox_name", "roblox_display")}
    guild = bot.get_guild(ch["guild_id"])
    try:
        store.save()
        channel, t = await create_ticket(guild, ch)
        ch["status"], ch["ticket_channel_id"] = "accepted", channel.id
        store.save()
    except Exception as exc:
        # create_ticket can save the ticket before a later announcement fails.
        cid = challenge_ticket_id(ch)
        if cid:
            channel = bot.get_channel(cid)
            if channel:
                ch["status"], ch["ticket_channel_id"] = "accepted", cid
                store.save()
                return channel, None
        ch["status"] = "pending"
        store.save()
        print(f"Ticket creation failed: {exc!r}")
        return None, exc
    finally:
        _ACCEPTING_CHALLENGES.discard(ch["id"])

    try:   # a fighter on a streak: tell the streaks channel it is on the line
        asyncio.create_task(announce_on_the_line(t))
    except Exception as exc:
        print(f"Streak on the line task error: {exc!r}")
    m = MODES[ch["mode"]]
    await edit_dm(ch, build_card(
        "Challenge Accepted",
        summary_sections(ch, f"<@{ch['requester']}>", f"<@{ch['opponent']}>") + [f"> Your ticket is ready: {channel.mention}"],
        accent=GREEN, buttons=[discord.ui.Button(label="Open Ticket", url=channel.jump_url)]))
    try:
        requester = await bot.fetch_user(ch["requester"])
        await try_dm(requester, build_card(
            "Challenge Accepted",
            [f"> **{rival.display_name}** accepted your **{m['name']}** request.",
             [f"**Ticket Channel:** {channel.mention}", field("Rounds", rounds_text(ch["rounds"]))]],
            accent=GREEN, buttons=[discord.ui.Button(label="Open Ticket", url=channel.jump_url)]))
    except discord.HTTPException:
        pass
    return channel, None


# ============================================================ challenge DM buttons
class ChallengeButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:(?P<act>acc|dec):(?P<cid>[0-9a-f]{8})"):
    def __init__(self, act: str, cid: str):
        accept = act == "acc"
        super().__init__(discord.ui.Button(
            label="Accept" if accept else "Decline",
            style=discord.ButtonStyle.success if accept else discord.ButtonStyle.danger,
            custom_id=f"rv:{act}:{cid}",
        ))
        self.act, self.cid = act, cid

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"], match["cid"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"ChallengeButton error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        ch = store.d["challenges"].get(self.cid)
        if ch and interaction.user.id != ch["opponent"]:
            return await interaction.response.send_message("This challenge is not for you.", ephemeral=True)
        recover_challenge_state(ch)
        if not ch or ch["status"] != "pending":
            return await challenge_progress_reply(interaction, ch)
        if not await guard(interaction, ch["guild_id"]):
            return
        if ch["status"] != "pending":
            return await challenge_progress_reply(interaction, ch)

        m = MODES[ch["mode"]]
        if self.act == "dec":
            ch["status"] = "declined"
            store.save()
            await interaction.response.edit_message(view=build_card(
                "Challenge Declined",
                summary_sections(ch, f"<@{ch['requester']}>", f"<@{ch['opponent']}>") + ["> You declined this challenge."],
                accent=RED))
            try:
                requester = await bot.fetch_user(ch["requester"])
                await try_dm(requester, build_card(
                    "Challenge Declined",
                    [f"> **{interaction.user.display_name}** declined your **{m['name']}** request.",
                     [field("Mode", m["name"]), field("Rounds", rounds_text(ch["rounds"]))]],
                    accent=RED))
            except discord.HTTPException:
                pass
            return

        prof = store.d["profiles"].get(str(interaction.user.id))
        if not prof or not prof.get("roblox_name"):
            return await interaction.response.send_modal(RivalNameModal(self.cid))
        await interaction.response.defer()
        channel, err = await process_accept(ch, interaction.user, prof)
        if err:
            if ch.get("status") in ("accepting", "accepted"):
                return await challenge_progress_reply(interaction, ch)
            await notice(interaction, "Ticket Failed", "The ticket could not be opened right now. Press Accept again in a moment.")


class RivalNameModal(discord.ui.Modal):
    """Asked once when a rival accepts without having saved a Roblox username."""
    def __init__(self, cid: str):
        super().__init__(title="Roblox Username", timeout=600)
        self.cid = cid
        self.name = discord.ui.TextInput(placeholder="Your Roblox username", min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Roblox Username", description="Saved to your Settings, so you only enter it once.",
                                       component=self.name))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        ch = store.d["challenges"].get(self.cid)
        if ch and interaction.user.id != ch["opponent"]:
            return await safe_reply(interaction, "This challenge is not for you.")
        recover_challenge_state(ch)
        if not ch or ch["status"] != "pending":
            return await challenge_progress_reply(interaction, ch)
        rb = await bot.roblox.user_by_name(self.name.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found. Press Accept and try again.")
        prof = store.d["profiles"].setdefault(str(interaction.user.id), {})
        prof.update({"roblox_id": rb["id"], "roblox_name": rb["name"], "roblox_display": rb["display"]})
        store.save()
        channel, err = await process_accept(ch, interaction.user, prof)
        if err:
            if ch.get("status") in ("accepting", "accepted"):
                return await challenge_progress_reply(interaction, ch)
            return await notice(interaction, "Ticket Failed", "The ticket could not be opened right now. Press Accept again in a moment.")
        await interaction.followup.send(view=build_card(
            "Challenge Accepted", [f"> Username saved and your ticket is ready: {channel.mention}"], accent=GREEN,
            buttons=[discord.ui.Button(label="Open Ticket", url=channel.jump_url)]), ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"RivalNameModal error: {error!r}")


# ============================================================ request flow (panel -> modal -> challenge)
async def submit_challenge(interaction: discord.Interaction, mode: str, rival, rounds: int, server: dict):
    """interaction must already be deferred (ephemeral)."""
    guild = interaction.guild
    if rival.id == interaction.user.id:
        return await notice(interaction, "Request Failed", "> You cannot challenge yourself.")
    if rival.bot:
        return await notice(interaction, "Request Failed", "> You cannot challenge a bot.")
    try:
        await guild.fetch_member(rival.id)
    except discord.NotFound:
        return await notice(interaction, "Request Failed", "> That rival is not in this server.")

    prof = store.d["profiles"].get(str(interaction.user.id))
    if not prof or not prof.get("roblox_name"):
        return await notice(interaction, "Username Needed", "> Enter your Roblox username and try again.")

    pending = [c for c in store.d["challenges"].values()
               if c["status"] == "pending" and c["requester"] == interaction.user.id]
    if not is_owner(interaction.user):  # developer bypass
        if any(c["opponent"] == rival.id and c["mode"] == mode for c in pending):
            return await notice(interaction, "Request Failed", "> You already have a pending request to this rival.")
        if len(pending) >= 3:
            return await notice(interaction, "Request Failed", "> You have too many pending requests. Wait for a reply first.")

    ch = {
        "id": uuid.uuid4().hex[:8], "mode": mode, "status": "pending", "guild_id": guild.id,
        "requester": interaction.user.id, "opponent": rival.id, "rounds": rounds, "server": server,
        "req": {k: prof.get(k) for k in ("roblox_id", "roblox_name", "roblox_display")},
        "created": time.time(), "expires": time.time() + EXPIRY_MINUTES * 60,
    }
    rival_user = await bot.fetch_user(rival.id)
    msg = await try_dm(rival_user, challenge_dm_view(ch, interaction.user))
    if not msg:
        return await notice(interaction, "Request Failed",
                            "> That rival has direct messages closed, so the challenge could not be delivered.")
    ch["dm_channel_id"], ch["dm_message_id"] = msg.channel.id, msg.id
    store.d["challenges"][ch["id"]] = ch
    store.save()

    m = MODES[mode]
    await interaction.followup.send(view=build_card(
        "Challenge Sent",
        [[f"> Your **{m['name']}** request was delivered to {rival.mention}.",
          "> You will be notified once they respond."],
         [field("Mode", m["name"]), field("Rounds", rounds_text(rounds)), field("Server", server_label(server))],
         [f"> Expires <t:{int(ch['expires'])}:R>."]],
        accent=m["colour"]), ephemeral=True)


class ChallengeModal(discord.ui.Modal):
    def __init__(self, mode: str, prof: dict = None):
        super().__init__(title=f"{MODES[mode]['name']} Request", timeout=600)
        self.mode = mode

        self.username = discord.ui.TextInput(placeholder="Your Roblox username",
                                             default=(prof or {}).get("roblox_name") or None,
                                             min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Roblox Username", description="Saved so you only type it once.",
                                       component=self.username))

        self.opponent = discord.ui.UserSelect(placeholder="Select your rival", min_values=1, max_values=1)
        self.add_item(discord.ui.Label(text="Opponent / Rival", description="The player you want to face.",
                                       component=self.opponent))

        self.rounds = discord.ui.Select(
            placeholder="Select first to how many rounds",
            options=[
                discord.SelectOption(label="First to 1", value="1", description="Single deciding round."),
                discord.SelectOption(label="First to 3", value="3", description="First to win 3 rounds (5 rounds at most)."),
                discord.SelectOption(label="First to 5", value="5", description="First to win 5 rounds (9 rounds at most)."),
                discord.SelectOption(label="Custom", value="custom", description="Type your own number next."),
            ],
        )
        self.add_item(discord.ui.Label(text="First To", description="How many rounds a player must win first.",
                                       component=self.rounds))

        self.server = discord.ui.TextInput(placeholder="Roblox server link", min_length=10, max_length=400)
        self.add_item(discord.ui.Label(text="Server Link", description="Your server link. Your rival joins it from the ticket.",
                                       component=self.server))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not is_authorized(interaction.guild_id) and not is_owner(interaction.user):
            return await notice(interaction, "Not Authorized", "> Rivalz is not authorized in this server yet.", accent=GREY)
        rival = self.opponent.values[0]
        choice = self.rounds.values[0] if self.rounds.values else None
        if choice is None:
            return await notice(interaction, "Request Failed", "> Select the number of rounds.")
        server = parse_server_link(self.server.value)
        if not server:
            return await notice(interaction, "Invalid Server Link", [SERVER_HELP, "> Copy the link again and press the mode again."])

        name = self.username.value.strip()
        saved = store.d["profiles"].get(str(interaction.user.id), {})
        if not (saved.get("roblox_id") and str(saved.get("roblox_name", "")).lower() == name.lower()):
            rb = await bot.roblox.user_by_name(name)
            if not rb:
                return await notice(interaction, "Not Found", "> That Roblox username was not found.")
            prof = store.d["profiles"].setdefault(str(interaction.user.id), {})
            prof.update({"roblox_id": rb["id"], "roblox_name": rb["name"], "roblox_display": rb["display"]})
            store.save()

        if choice != "custom":
            return await submit_challenge(interaction, self.mode, rival, int(choice), server)

        mode, rival_id = self.mode, rival.id
        button = discord.ui.Button(label="Enter Rounds", style=discord.ButtonStyle.primary)

        async def open_rounds(i: discord.Interaction):
            await i.response.send_modal(CustomRoundsModal(mode, rival_id, server))

        button.callback = open_rounds
        await interaction.followup.send(view=build_card(
            "Custom Rounds",
            ["> Press **Enter Rounds** and type how many rounds a player must win first (**first to**).",
             f"> Allowed: `1` to `{MAX_ROUNDS}`. A first to `N` match lasts `2N-1` rounds at most."],
            accent=MODES[mode]["colour"], buttons=[button], timeout=600), ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"ChallengeModal error: {error!r}")


class CustomRoundsModal(discord.ui.Modal):
    def __init__(self, mode: str, rival_id: int, server: dict):
        super().__init__(title="Custom Rounds", timeout=600)
        self.mode, self.rival_id, self.server = mode, rival_id, server
        self.value = discord.ui.TextInput(placeholder=f"1 to {MAX_ROUNDS}", min_length=1, max_length=3)
        self.add_item(discord.ui.Label(text="First To", description="Rounds a player must win first.", component=self.value))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        raw = self.value.value.strip()
        if not raw.isdigit() or not (1 <= int(raw) <= MAX_ROUNDS):
            return await notice(interaction, "Request Failed", f"> First to must be a number from `1` to `{MAX_ROUNDS}`.")
        try:
            rival = await interaction.guild.fetch_member(self.rival_id)
        except discord.NotFound:
            return await notice(interaction, "Request Failed", "> That rival is not in this server.")
        await submit_challenge(interaction, self.mode, rival, int(raw), self.server)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"CustomRoundsModal error: {error!r}")


# ============================================================ Ongoing-Ping + spectators + match details card
_SPEC_LOCK = None


def spec_lock():
    global _SPEC_LOCK
    if _SPEC_LOCK is None:
        _SPEC_LOCK = asyncio.Lock()
    return _SPEC_LOCK


def spec_list(t) -> list:
    return t.setdefault("spectators", [])


def spec_count(t) -> int:
    """Every spectator watching the match (developers included, so the number matches the list)."""
    return len(spec_list(t))


def ongoing_view(t, role_id=None):
    m = MODES[t["mode"]]
    p0, p1 = t["p"]
    view = discord.ui.LayoutView(timeout=None)
    if role_id:
        view.add_item(discord.ui.TextDisplay(f"<@&{role_id}>"))
    c = discord.ui.Container(accent_colour=m["colour"])
    c.add_item(discord.ui.TextDisplay(f"## Ongoing {m['name']} #{t['number']:03d}"))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(f"> A **{m['name']}** is live right now. Join as a spectator to watch it."))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay("\n".join([
        f"**Challenger:** <@{p0['discord_id']}> (`@{esc(p0['roblox_name'])}`)",
        f"**Rival:** <@{p1['discord_id']}> (`@{esc(p1['roblox_name'])}`)",
        field("Mode", m["name"]),
        field("Rounds", rounds_text(t["rounds"])),
        field("Server", server_label(t.get("server"))),
        f"**Started:** <t:{int(t['created'])}:R>",
        field("Spectators", spec_count(t)),
    ])))
    specs = spec_list(t)
    if specs:
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay("**Spectating**\n" + "\n".join(f"> <@{s['discord_id']}>" for s in specs[:12])))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay("-# Rivalz | Ongoing"))
    add_buttons(c, [SpectateButton(t["channel_id"])])
    view.add_item(c)
    return view


async def post_ongoing(t):
    """Send the live-match card to this server's ongoing channel, pinging only the Ongoing role."""
    try:
        cid = cfg_channel_id(t["guild_id"], "ongoing")
        if not cid:
            return
        chan = await get_channel_safe(cid)
        if not chan:
            return
        role_id = gcfg(t["guild_id"])["role"].get("ongoing")
        mentions = discord.AllowedMentions(everyone=False, users=False,
                                           roles=[discord.Object(id=role_id)] if role_id else False)
        msg = await chan.send(view=ongoing_view(t, role_id), allowed_mentions=mentions)
        t["ongoing_msg"] = msg.id
        store.save()
        await notify_ping_preferences(chan, t["guild_id"], "match:duel", msg.jump_url)
    except Exception as exc:
        print(f"Could not post the ongoing ping: {exc!r}")


async def update_ongoing(t):
    mid = t.get("ongoing_msg")
    cid = cfg_channel_id(t["guild_id"], "ongoing")
    if not mid or not cid:
        return
    try:
        chan = await get_channel_safe(cid)
        if chan:
            role_id = gcfg(t["guild_id"])["role"].get("ongoing")
            await chan.get_partial_message(mid).edit(view=ongoing_view(t, role_id), allowed_mentions=NO_PING)
    except discord.HTTPException as exc:
        print(f"Could not update the ongoing ping: {exc!r}")


async def clear_ongoing(t):
    mid = t.get("ongoing_msg")
    if not mid:
        return
    t["ongoing_msg"] = None
    store.save()
    cid = cfg_channel_id(t["guild_id"], "ongoing")
    if not cid:
        return
    try:
        chan = await get_channel_safe(cid)
        if chan:
            await chan.get_partial_message(mid).delete()
    except discord.HTTPException:
        pass


def safe_overwrite(**kw):
    """PermissionOverwrite that ignores any permission name this discord.py version does not know."""
    valid = getattr(discord.Permissions, "VALID_FLAGS", None)
    if valid:
        kw = {k: v for k, v in kw.items() if k in valid}
    return discord.PermissionOverwrite(**kw)


def spectator_overwrite(upload=False):
    """Spectators can only look at the ticket. They cannot type, react, use commands or start threads.
    While the match waits for its gank (upload=True) they may also send the gank image."""
    return safe_overwrite(
        view_channel=True, read_message_history=True, send_messages=upload, attach_files=upload,
        send_messages_in_threads=False, create_public_threads=False, create_private_threads=False,
        add_reactions=False, embed_links=False, use_application_commands=False, mention_everyone=False,
        use_external_emojis=False, use_external_stickers=False, send_tts_messages=False)


def player_voice_overwrite(guild):
    """Players talk freely (no push-to-talk). The bot can only grant that if it has the permission itself."""
    kw = {"view_channel": True, "connect": True, "speak": True}
    if guild.me.guild_permissions.use_voice_activation:
        kw["use_voice_activation"] = True
    return safe_overwrite(**kw)


def spectator_voice_overwrite():
    return safe_overwrite(view_channel=True, connect=True, speak=False, stream=False,
                          use_voice_activation=False, use_embedded_activities=False)


async def member_of(guild, uid: int):
    m = guild.get_member(uid)
    if m:
        return m
    try:
        return await guild.fetch_member(uid)
    except discord.HTTPException:
        return None


async def grant_spectator(guild, t, member) -> bool:
    """Let the spectator see (and read) the ticket and join its voice channel, nothing else."""
    channel = guild.get_channel(t["channel_id"])
    if not channel:
        return False
    try:
        await channel.set_permissions(member, reason="Rivalz spectator",
                                      overwrite=spectator_overwrite(upload=t.get("status") == "ended"))
    except discord.HTTPException as exc:
        print(f"Could not give spectator access (the bot needs Manage Channels and Manage Roles): {exc!r}")
        return False
    vc = guild.get_channel(t["vc_id"]) if t.get("vc_id") else None
    if vc:
        try:
            await vc.set_permissions(member, reason="Rivalz spectator", overwrite=spectator_voice_overwrite())
        except discord.HTTPException as exc:
            print(f"Could not give spectator voice access: {exc!r}")
    return True


async def set_spectator_upload(guild, t, allow: bool):
    """Spectators may send the gank image only while the match waits for it."""
    channel = guild.get_channel(t["channel_id"]) if guild else None
    if not channel:
        return
    for s in list(spec_list(t)):
        m = await member_of(guild, s["discord_id"])
        if not m:
            continue
        try:
            await channel.set_permissions(m, reason="Rivalz spectator gank window", overwrite=spectator_overwrite(upload=allow))
        except discord.HTTPException as exc:
            print(f"Could not change spectator upload access: {exc!r}")


async def ensure_ticket_access(guild, t):
    """The requester, the rival and every spectator can open the ticket (spectators read only). Safe to run again."""
    channel = guild.get_channel(t["channel_id"])
    vc = guild.get_channel(t["vc_id"]) if t.get("vc_id") else None
    if not channel:
        return

    async def put(chan, member, overwrite):
        try:
            await chan.set_permissions(member, overwrite=overwrite, reason="Rivalz ticket access")
        except discord.HTTPException as exc:
            print(f"Could not set ticket access: {exc!r}")

    for p in t["p"]:
        m = await member_of(guild, p["discord_id"])
        if not m:
            continue
        await put(channel, m, discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                          read_message_history=True, attach_files=True))
        if vc:
            await put(vc, m, player_voice_overwrite(guild))
    for s in spec_list(t):
        m = await member_of(guild, s["discord_id"])
        if not m:
            continue
        await put(channel, m, spectator_overwrite(upload=t.get("status") == "ended"))
        if vc:
            await put(vc, m, spectator_voice_overwrite())


async def refresh_guild_cards(guild):
    """Fresh leaderboards plus every ticket card and live card brought up to date. Used by /update and on a new version."""
    tickets = cards = 0
    for t in list(store.d["tickets"].values()):
        if t.get("guild_id") != guild.id:
            continue
        tickets += 1
        await refresh_ticket(t)
        if t.get("status") != "finished":
            await ensure_ticket_access(guild, t)
        if t.get("status") == "open":
            if t.get("ongoing_msg"):
                await update_ongoing(t)
            else:
                await post_ongoing(t)
                cards += 1
        await asyncio.sleep(0.3)
    for st in list(squad_tickets().values()):
        if st.get("guild_id") == guild.id and st.get("status") == "open":
            await refresh_squad_ticket(st)
    for t in list(tryout_tickets().values()):
        if t.get("guild_id") == guild.id and t.get("status") == "open":
            await refresh_tryout(t)
    for t in list(training_tickets().values()):
        if t.get("guild_id") == guild.id:
            await refresh_training(t)
    await refresh_leaderboards(guild, repost=True)
    return tickets, cards


async def send_spectator_card(interaction, t, entry, already=False):
    roblox = server_url(t.get("server"))
    m = MODES[t["mode"]]
    buttons = [discord.ui.Button(label="Open Ticket", url=ticket_jump(t))]
    if roblox:
        buttons.append(discord.ui.Button(label="Open Roblox", url=roblox))
    top = ["> You are already spectating this match." if already
           else "> You are now a spectator. The ticket is open to you."]
    top.append("> You can watch and use the join links. Everything else is locked.")
    info = [field("Match", f"{m['name']} #{t['number']:03d}")]
    if entry.get("roblox_name"):
        info.append(field("Roblox", entry["roblox_name"]))
    info.append(field("Spectators Watching", spec_count(t)))
    if roblox:
        how = ["> Tap **Open Roblox** to join the server."]
    else:
        how = ["> This ticket has no server link yet. Ask a fighter to send it in the ticket."]
    view = build_card("Spectator Access", [top, info, how], accent=GREEN, buttons=buttons, timeout=600)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(view=view, ephemeral=True)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)
    except discord.HTTPException:
        pass


def active_spectating(uid: int, exclude_cid=None):
    """The live (open) match this member is already spectating, or None. Ended matches do not count, so as soon
    as the first match ends the member is free to spectate a new one. Matches whose channel is gone are ignored."""
    for other in store.d["tickets"].values():
        if other.get("status") != "open" or other.get("channel_id") == exclude_cid:
            continue
        if not any(s.get("discord_id") == uid for s in (other.get("spectators") or [])):
            continue
        if bot.get_channel(other["channel_id"]) is None:   # ticket deleted by hand: not live any more
            continue
        return other
    return None


async def already_spectating_notice(interaction, other):
    m = MODES[other["mode"]]
    return await notice(
        interaction, "Already Spectating",
        [f"> You are already spectating **{m['name']} #{other['number']:03d}**.",
         "> You can only watch one live match at a time. Once that match ends you can spectate a new one.",
         f"> Ticket: {ticket_jump(other)}"], accent=GREY)


class RemoveSpectatorButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:specrm:(?P<cid>\d+):(?P<uid>\d+)"):
    """On the 'Spectator Joined' card inside the ticket. The requester and the rival can press it."""
    def __init__(self, cid: int, uid: int):
        super().__init__(discord.ui.Button(label="Remove Spectator", style=discord.ButtonStyle.danger,
                                           custom_id=f"rv:specrm:{cid}:{uid}"))
        self.cid, self.uid = int(cid), int(uid)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["cid"]), int(match["uid"]))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"RemoveSpectatorButton error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        t = store.d["tickets"].get(str(self.cid))
        if not t or t.get("status") == "finished":
            return await notice(interaction, "Match Over", "> This match is already closed.", accent=GREY)
        if side_of(t, interaction.user.id) is None and not is_owner(interaction.user):
            return await notice(interaction, "Fighters Only",
                                "> Only the requester and the rival can remove a spectator.", accent=GREY)
        await interaction.response.defer()
        async with spec_lock():
            entry = next((s for s in spec_list(t) if s["discord_id"] == self.uid), None)
            if entry:
                spec_list(t)[:] = [s for s in spec_list(t) if s["discord_id"] != self.uid]
                gone = t.setdefault("removed_spectators", [])
                if self.uid not in gone:
                    gone.append(self.uid)     # cannot come back to THIS match, but is free to spectate any other
                store.save()
        guild = interaction.guild
        if entry and guild:
            member = await member_of(guild, self.uid)
            if member:
                for chan_id in (t["channel_id"], t.get("vc_id")):
                    chan = guild.get_channel(chan_id) if chan_id else None
                    if not chan:
                        continue
                    try:
                        await chan.set_permissions(member, overwrite=None, reason="Rivalz: spectator removed by a fighter")
                    except discord.HTTPException as exc:
                        print(f"Could not remove spectator access: {exc!r}")
                    if getattr(chan, "type", None) == discord.ChannelType.voice and member.voice and member.voice.channel \
                            and member.voice.channel.id == chan.id:
                        try:
                            await member.move_to(None, reason="Rivalz: spectator removed")
                        except discord.HTTPException:
                            pass
            await refresh_ticket(t)
            await update_ongoing(t)
        text = (f"> <@{self.uid}> was removed as a spectator by {interaction.user.mention}. "
                "They can no longer see this ticket.") if entry else f"> <@{self.uid}> is not a spectator any more."
        try:
            await interaction.edit_original_response(view=build_card("Spectator Removed", [text], accent=GREY),
                                                     allowed_mentions=NO_PING)
        except discord.HTTPException:
            pass


async def add_spectator(interaction, t, rb):
    """interaction must already be deferred (ephemeral). rb is the spectator's Roblox dict, or None (developer)."""
    user, guild = interaction.user, interaction.guild
    dev = is_owner(user)
    if rb is None and dev:  # the developer does not have to give a username, but a saved one is used when there is one
        prof = store.d["profiles"].get(str(user.id), {})
        if prof.get("roblox_name"):
            rb = {"id": prof.get("roblox_id"), "name": prof["roblox_name"], "display": prof.get("roblox_display")}
    async with spec_lock():
        t = store.d["tickets"].get(str(t["channel_id"]))
        if not t or t["status"] != "open":
            return await notice(interaction, "Match Ended", "> This match is no longer live.", accent=GREY)
        have = next((s for s in spec_list(t) if s["discord_id"] == user.id), None)
        if have:
            return await send_spectator_card(interaction, t, have, already=True)
        if not dev and user.id in (t.get("removed_spectators") or []):
            return await notice(interaction, "Removed", "> A fighter removed you from this match, so you can't spectate it again. "
                                "You can spectate any other live match.", accent=GREY)
        if not dev:
            other = active_spectating(user.id, t["channel_id"])
            if other:
                return await already_spectating_notice(interaction, other)
        entry = {"discord_id": user.id, "dev": dev, "joined": int(time.time())}
        if rb:
            entry.update(roblox_id=rb.get("id"), roblox_name=rb.get("name"), roblox_display=rb.get("display"))
        spec_list(t).append(entry)
        store.save()
    ok = await grant_spectator(guild, t, user)
    if not ok:
        async with spec_lock():
            spec_list(t)[:] = [s for s in spec_list(t) if s["discord_id"] != user.id]
            store.save()
        return await notice(interaction, "Could Not Add You",
                            "> Rivalz could not open the ticket for you. Ask staff to check its **Manage Channels** and **Manage Roles** permissions.")
    await refresh_ticket(t)
    await update_ongoing(t)
    try:
        chan = guild.get_channel(t["channel_id"])
        if chan:
            who = f"<@{user.id}>" + (f" (`@{esc(entry['roblox_name'])}`)" if entry.get("roblox_name") else "")
            await chan.send(view=build_card("Spectator Joined", [f"> {who} joined as a spectator.",
                                                                 "> The requester or the rival can remove them with the button below."],
                                            accent=GREY, buttons=[RemoveSpectatorButton(t["channel_id"], user.id)]),
                            allowed_mentions=NO_PING)
    except discord.HTTPException:
        pass
    await send_spectator_card(interaction, t, entry)


class SpectatorModal(discord.ui.Modal):
    def __init__(self, cid: int, prof: dict):
        super().__init__(title="Join as Spectator", timeout=600)
        self.cid = cid
        self.username = discord.ui.TextInput(placeholder="Your Roblox username", default=(prof or {}).get("roblox_name") or None,
                                             min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Roblox Username", description="Used so you can join the live server and watch.",
                                       component=self.username))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        t = store.d["tickets"].get(str(self.cid))
        if not t or t["status"] != "open":
            return await notice(interaction, "Match Ended", "> This match is no longer live.", accent=GREY)
        rb = await bot.roblox.user_by_name(self.username.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found. Press **Join as Spectator** and try again.")
        prof = store.d["profiles"].setdefault(str(interaction.user.id), {})
        if not prof.get("roblox_name"):  # first time: remember it so it is prefilled next time
            prof.update({"roblox_id": rb["id"], "roblox_name": rb["name"], "roblox_display": rb["display"]})
            store.save()
        await add_spectator(interaction, t, rb)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SpectatorModal error: {error!r}")


class SpectateButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:spec:(?P<cid>\d+)"):
    """Join as Spectator, on the Ongoing-Ping card."""
    def __init__(self, cid: int):
        super().__init__(discord.ui.Button(label="Join as Spectator", style=discord.ButtonStyle.success,
                                           custom_id=f"rv:spec:{cid}"))
        self.cid = int(cid)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["cid"]))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SpectateButton error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        t = store.d["tickets"].get(str(self.cid))
        if not t or t["status"] != "open":
            return await notice(interaction, "Match Ended", "> This match is no longer live.", accent=GREY)
        if interaction.guild_id != t["guild_id"] or not await guard(interaction, t["guild_id"]):
            return
        user = interaction.user
        if side_of(t, user.id) is not None:
            return await notice(interaction, "You Are Fighting", "> You are one of the fighters in this match.", accent=GREY)
        have = next((s for s in spec_list(t) if s["discord_id"] == user.id), None)
        if have:
            return await send_spectator_card(interaction, t, have, already=True)
        if is_owner(user):  # developer bypass: no username, no slot limit
            await interaction.response.defer(ephemeral=True)
            return await add_spectator(interaction, t, None)
        if user.id in (t.get("removed_spectators") or []):
            return await notice(interaction, "Removed", "> A fighter removed you from this match, so you can't spectate it again. "
                                "You can spectate any other live match.", accent=GREY)
        other = active_spectating(user.id, t["channel_id"])
        if other:
            return await already_spectating_notice(interaction, other)
        await interaction.response.send_modal(SpectatorModal(self.cid, store.d["profiles"].get(str(user.id), {})))


def match_notice_view(t):
    """The small 'Match Details' card posted in the ticket at 15 messages, 30, 45 ..."""
    m = MODES[t["mode"]]
    jump = f"https://discord.com/channels/{t['guild_id']}/{t['channel_id']}/{t['message_id']}"
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=m["colour"])
    c.add_item(discord.ui.TextDisplay(f"## [Match Details]({jump})"))
    c.add_item(discord.ui.TextDisplay(
        f"-# **Fair play = Better matches**, add your own score honestly under your name, then press **End** "
        f"to finish. `Format` - `{rounds_text(t['rounds'])}`"))
    view.add_item(c)
    row = discord.ui.ActionRow()
    row.add_item(discord.ui.Button(label="Ticket Info", url=jump))
    row.add_item(TicketButton("prof"))
    view.add_item(row)
    return view


async def count_ticket_message(message):
    if message.author.bot or message.guild is None:
        return
    t = store.d["tickets"].get(str(message.channel.id))
    if not t or t.get("status") != "open":
        return
    n = t["msgs"] = t.get("msgs", 0) + 1
    if n == MSG_NOTICE_AT:
        try:
            msg = await message.channel.send(view=match_notice_view(t), allowed_mentions=NO_PING)
            t["notice_msg"] = msg.id
        except discord.HTTPException as exc:
            print(f"Could not post the match details card: {exc!r}")
        store.save()
        return
    if n == MSG_NOTICE_REMOVE_AT:
        old = t.get("notice_msg")
        t["notice_msg"] = None
        store.save()
        if old:
            try:
                await message.channel.get_partial_message(old).delete()
            except discord.HTTPException:
                pass
        return
    if n % 5 == 0:
        store.save()


def adopt_legacy_extras(guild) -> bool:
    """Your original server already has an Ongoing-Ping channel and role: use those ids. Other servers get theirs from /build."""
    g = gcfg(guild.id)
    changed = False
    if not g["ch"].get("ongoing") and guild.get_channel(LEGACY["ongoing"]):
        g["ch"]["ongoing"] = LEGACY["ongoing"]
        changed = True
    if not g["ch"].get("streaks") and guild.get_channel(LEGACY["streaks"]):   # your original server's streak channel
        g["ch"]["streaks"] = LEGACY["streaks"]
        changed = True
    if not g["role"].get("ongoing") and guild.get_role(LEGACY["ongoing_role"]):
        g["role"]["ongoing"] = LEGACY["ongoing_role"]
        changed = True
    if guild.get_channel(LEGACY["squad_lobby"]) and g["ch"].get('squad_lobby') != LEGACY["squad_lobby"]:
        g["ch"]['squad_lobby'] = LEGACY["squad_lobby"]
        changed = True
    if changed:
        store.save()
    return changed

# ==================== Commands and squad play ====================
"""
Rivalz - FILE 2 of 3 - rivalz_play.py
"Rivalz <command>" text commands, ticket buttons (join / scores / end), settings + help + main panel, Squad Up.
Names from rivalz_core.py are pulled in below; main.py links everything together before the bot starts.
"""



# ============================================================ "Rivalz <command>" (type it instead of using /)
# No AI and no API key. The bot only reacts when a message has the word "Rivalz" plus a command it knows
# (ping, open a channel, list channels, rank, help, owner commands). Anything else is ignored: it never chats.
RIVALZ_WORD = re.compile(r"(?<![\w'])rivalz(?![\w'])", re.I)
R_LEAD = re.compile(r"^\s*r[\s,:;.!-]+(?=\S)", re.I)   # a message that starts with "R " works like "Rivalz"
RIVALZ_LAST = {}

# every unicode emoji block + custom discord emojis + :shortcodes:  -> removed from anything the bot says
EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002300-\U000023FF\U00002B00-\U00002BFF\U0000FE00-\U0000FE0F"
    "\U0000200D\U000020E3\U00002190-\U000021FF\U00002900-\U0000297F\U00003030\U0000303D\U000000A9\U000000AE"
    "\U00002122\U00002139\U000E0020-\U000E007F]"
    "|<a?:\\w{2,32}:\\d{15,25}>|(?<![\\w:]):[A-Za-z_]{3,32}:(?![\\w:])"
)


def strip_emoji(text: str) -> str:
    text = EMOJI_RE.sub("", text or "")
    return re.sub(r"[ \t]{2,}", " ", text).strip()


# ---------- channels, categories and short forms
OPEN_QUICK = re.compile(r"\b(open|go to|goto|take me to|bring me to|jump to|link)\b", re.I)
CHANNEL_FILLER = {"the", "a", "an", "channel", "channels", "chat", "room", "vc", "voice", "text", "for", "me", "please", "pls",
                  "plz", "bro", "to", "in", "it", "up", "this", "that", "open", "show", "rivalz", "go", "goto", "link",
                  "send", "get", "jump", "where", "is", "s", "take", "bring", "my", "us", "and", "now", "quick", "fast", "ok",
                  "okay", "yo", "hey", "boss", "sir", "also", "then"}
CAT_WORDS = {"all", "every", "channels", "channel", "under", "in", "inside", "of", "within", "categories", "category",
             "the", "this", "here", "that", "current", "these", "from", "server", "whole", "everything", "me", "show",
             "please", "pls", "plz", "bro", "and", "now", "boss", "sir", "its", "it", "s"}


def _core(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _tokens(name: str):
    return [t for t in re.split(r"[^a-z0-9]+", (name or "").lower()) if t]


def _subseq(q: str, s: str) -> bool:
    it = iter(s)
    return all(ch in it for ch in q)


def match_score(query: str, name: str) -> int:
    """How well a typed short form matches a channel/category name (0 = no match)."""
    q = _core(query)
    if not q:
        return 0
    core, toks = _core(name), _tokens(name)
    if core == q:
        return 100
    if core.startswith(q):
        return 85
    if q in toks:
        return 80
    if any(t.startswith(q) for t in toks):
        return 70
    if len(q) >= 3 and q in core:
        return 60
    if len(q) >= 2 and "".join(t[0] for t in toks).startswith(q):
        return 55
    if len(q) >= 3 and core and q[0] == core[0] and _subseq(q, core):
        return 40
    return 0


def best_matches(query: str, items, namefn, cap=5):
    scored = [(match_score(query, namefn(i)), i) for i in items]
    best = max((s for s, _ in scored), default=0)
    if best <= 0:
        return []
    return [i for s, i in scored if s == best][:cap]


def clean_query(text: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9_-]+", (text or "").lower().lstrip("#")) if w not in CHANNEL_FILLER]
    return " ".join(words) or (text or "").strip().lstrip("#")


def can_see(channel, member) -> bool:
    try:
        return bool(channel.permissions_for(member).view_channel)
    except Exception:
        return False


def channel_pool(guild, member):
    pool = [c for c in guild.channels if not isinstance(c, discord.CategoryChannel) and can_see(c, member)]
    return sorted(pool, key=lambda c: ((c.category.position if c.category else -1), c.position))



OPEN_LEADS = ("here you go", "there you go", "found it", "say less", "opened it for you", "right here, click it", "got it")
OPEN_MISS = ("I looked everywhere, there is no channel like that that you can see.",
             "No channel with that name that you can see. Check the spelling.",
             "That channel does not exist or you cannot see it.")

CMD_PING = re.compile(r"^(?:ping|pong|latency|status|are you (?:online|up|alive|there))$")
CMD_HELP = re.compile(r"^(?:help|commands|what can you do)$")
CMD_STREAK = re.compile(r"^(?:my\s+|win\s+)?streaks?\b(?:\s+.*)?$|^what(?:'s| is) my streak$")
CMD_RANK = re.compile(r"^(?:my\s+)?(?:rank|stats?)\b(?:\s+.*)?$|^what(?:'s| is) my rank$")
CMD_LB = re.compile(
    r"^(?:(?:show|check|see|get|view|what(?:'s| is)|whats)\s+(?:me\s+)?(?:the\s+)?)?"
    r"(?:current\s+|global\s+|all.?time\s+|daily\s+|weekly\s+|today'?s?\s+)*"
    r"(?:lb|leaderboards?|standings|rankings?|scoreboard|top\s*#?\d*|best\s+players?)\b.*$"
    r"|^who(?:'s|s| is| are)\b.*\b(?:top|first|number\s*(?:one|1)|#?1|best|leading|champion|king|winning)\b.*$")
CMD_TRUST_LIST = re.compile(r"^(?:trusted|trust\s+list|who(?:'s| is| are)\s+trusted)$")
CMD_TRUST_DEL = re.compile(r"^(?:tr|untrust|trust\s+(?:remove|del(?:ete)?)|remove\s+trust)\b")
CMD_TRUST_ADD = re.compile(r"^(?:ta|trust(?:\s+add)?|add\s+trust)\b")
CMD_OWNER = re.compile(r"^(authorize|build|panel|update|backup|deauthorize|deauth|db|database|storage)$")
CMD_LIST = re.compile(r"^(?:(?:list|show|open)\s+)?(?:all\s+)?(?:the\s+)?channels?"
                      r"(?:\s+(?:in|under|inside|of|from)\s+(?:the\s+)?(?P<cat>.+?))?(?:\s+category)?$")
CMD_OPEN = re.compile(r"^(?:open|go to|goto|take me to|bring me to|jump to|link|show me|show|join|get)\s+"
                      r"(?:the\s+)?(?:channel\s+)?(?P<name>.+)$")
LEAD_FILLER = re.compile(r"^(?:(?:hey|hi|yo|ok|okay|please|pls|plz|just|can you|could you|will you|now)\s+)+")
TAIL_FILLER = re.compile(r"(?:\s+(?:please|pls|plz|bro|now|thanks|thx|for me))+$")
CAT_WORD = re.compile(r"\b(?:categor(?:y|ies)|cat)\b")
PERIOD_NAMES = {"all": "All-time", "week": "Weekly", "day": "Daily"}


def command_text(message) -> str:
    """The message without 'R' / 'Rivalz', lower case and tidy: 'R, open #general please' -> 'open #general'."""
    raw = message.clean_content or ""
    raw = R_LEAD.sub(" ", raw, count=1)
    text = RIVALZ_WORD.sub(" ", raw).lower()
    text = re.sub(r"\s+", " ", text).strip(" ,.!?:;-")
    text = LEAD_FILLER.sub("", text)
    text = TAIL_FILLER.sub("", text).strip(" ,.!?:;-")
    return text.lstrip("/").strip()


def ping_view(api_ms):
    pending = sum(1 for c in store.d["challenges"].values() if c["status"] == "pending")
    open_tickets = sum(1 for t in store.d["tickets"].values() if t["status"] != "finished")
    first = [field("Gateway", f"{round(bot.latency * 1000)} ms")]
    if api_ms is not None:
        first.append(field("API Round Trip", f"{api_ms} ms"))
    first.append(field("Uptime", fmt_uptime(time.time() - START_TIME)))
    return build_card("Rivalz Online", [first, [field("Servers", len(bot.guilds)), field("Pending Challenges", pending),
                                                field("Active Tickets", open_tickets)]], accent=GREEN)


def rank_view(uid: int, mention: bool = False):
    sections = []
    if mention:
        sections.append([f"> <@{uid}>"])
    for mode in LB_MODES:
        info = rank_info(standings(mode, "all"), uid)
        name = MODES[mode]["name"]
        if info:
            sections.append([f"**{name}**", f"> **Rank:** #{info[0]} (Top {info[3]:.2f}%)",
                             f"> **Wins:** {info[1]}  |  **Losses:** {info[2]}"])
        else:
            sections.append([f"**{name}**", "> Unranked. Win a match to get on the board."])
    return build_card("Rank (All-time)" if mention else "Your Rank (All-time)", sections, accent=GREEN)


def lb_query(text: str):
    """'top 3 duel weekly' / 'who is the best' / 'leaderboard' -> (mode or None, period, how many)."""
    mode = "duel" if re.search(r"\bduels?\b", text) else None
    period = "day" if re.search(r"\b(?:daily|today|day)\b", text) else "week" if re.search(r"\b(?:weekly|week)\b", text) else "all"
    m = re.search(r"\b(?:top|first)\s*#?(\d{1,2})\b", text) or re.search(r"#(\d{1,2})\b", text)
    if m:
        n = int(m.group(1))
    elif re.match(r"^who", text) or re.search(r"\bnumber\s*(?:one|1)\b|\bbest\b|\bchampion\b|\bking\b", text):
        n = 1
    else:
        n = 3
    return mode, period, max(1, min(10, n))


def lb_stats_view(mode, period, n):
    modes = [mode] if mode else list(LB_MODES)
    since = period_start(period)
    sections = []
    for md_ in modes:
        rows = standings(md_, period)
        total = sum(1 for x in lbstore.d["matches"] if x["m"] == md_ and x["ts"] >= since)
        lines = [f"**{MODES[md_]['name']}** - `{total}` matches, `{len(rows)}` players"]
        if not rows:
            lines.append("> Nobody is on this board yet.")
        for i, (uid, w, l) in enumerate(rows[:n]):
            rb = (store.d["profiles"].get(str(uid)) or {}).get("roblox_name")
            who = f"<@{uid}>" + (f" (`@{esc(rb)}`)" if rb else "")
            pct = round(w / (w + l) * 100) if (w + l) else 0
            lines.append(f"> **#{i + 1}** {who} - {w}W / {l}L ({pct}%)")
        sections.append(lines)
    return build_card(f"Leaderboard - {PERIOD_NAMES[period]}", sections, accent=GREEN)


def help_view():
    return build_card("Rivalz Commands", [
        ["> Start a message with **R** or **Rivalz** and a command instead of using `/`."],
        ["`R ping` - check that Rivalz is online",
         "`R leaderboard` / `R top 3` / `R who is top 1` - current standings (add `duel`, `weekly`, `daily`)",
         "`R rank` or `R rank @user` - Duel rank",
         "`R streak` or `R streak @user` - current win streak, best streak and the server record",
         "`R open general` - posts the channel link and a button that jumps straight to it (short names work, like `ann`)",
         "`R open Divisions category` - lists every channel in that category",
         "`R channels` / `R channels in <category>` - list the channels you can see"],
        ["> Developer and trusted users: `R update`, `R panel`, `R build`, `R authorize`, `R backup`, `R db`, `R deauthorize`.",
         "> Developer only: `R ta @user` trusts someone (full owner access), `R tr @user` removes it, `R trusted` lists them."],
    ], accent=GREY)


async def reply_text(message, text: str, view=None):
    chunks, cur = [], ""
    for line in (text or "").split("\n"):
        while len(line) > 1900:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:1900])
            line = line[1900:]
        if cur and len(cur) + len(line) + 1 > 1900:
            chunks.append(cur)
            cur = line
        else:
            cur = line if not cur else cur + "\n" + line
    if cur:
        chunks.append(cur)
    chunks = chunks[:6] or ["done."]
    for i, chunk in enumerate(chunks):
        kw = {"allowed_mentions": NO_PING}
        if view is not None and i == len(chunks) - 1:
            kw["view"] = view
        if i == 0:
            await message.reply(chunk, mention_author=False, **kw)
        else:
            await message.channel.send(chunk, **kw)


def list_channels_text(message, category: str = ""):
    """Returns (text, error). Only channels the person can see are listed."""
    guild, member = message.guild, message.author
    q = (category or "").strip().lower()
    if q in ("this", "here", "current", "this category", "current category"):
        cat = getattr(message.channel, "category", None)
        if not cat:
            return None, "This channel is not inside a category."
        groups = [(cat.name, [c for c in cat.channels if can_see(c, member)])]
    elif q:
        cats = [c for c in guild.categories if can_see(c, member)]
        query = clean_query(q)
        found = best_matches(query, cats, lambda c: c.name, cap=6)
        if not found and query.endswith("s") and len(query) > 3:      # "divisions" -> "division 1", "division 2" ...
            found = best_matches(query[:-1], cats, lambda c: c.name, cap=6)
        if not found:
            return None, "No category that you can see matches that name."
        groups = [(c.name, [x for x in c.channels if can_see(x, member)]) for c in found]
    else:
        groups = []
        loose = [c for c in channel_pool(guild, member) if c.category_id is None]
        if loose:
            groups.append(("No category", loose))
        for cat in guild.categories:
            groups.append((cat.name, [c for c in cat.channels if can_see(c, member)]))
    lines = []
    for name, chans in groups:
        if chans:
            lines.append(f"**{strip_emoji(name) or name}** ({len(chans)})")
            lines.append(" ".join(c.mention for c in chans))
    if not lines:
        return None, "There are no channels that you can see there."
    return "\n".join(lines), None


async def open_channels(message, name: str):
    """'R open general' -> the clickable channel mention + a link button. 'R open Divisions category' -> every channel in it."""
    guild, member = message.guild, message.author
    base = CAT_WORD.sub(" ", name).strip()
    if CAT_WORD.search(name) and base:
        text, err = list_channels_text(message, base)
        return await reply_text(message, text or err)
    found = [c for c in message.channel_mentions if can_see(c, member)]   # a real #channel mention always wins
    if not found:
        found = best_matches(clean_query(name), channel_pool(guild, member), lambda c: c.name, cap=5)
    if not found:
        text, _err = list_channels_text(message, name)     # maybe the name was a category ("R open divisions")
        if text:
            return await reply_text(message, text)
        return await reply_text(message, random.choice(OPEN_MISS))
    found = found[:5]
    view = discord.ui.View(timeout=None)
    for c in found:
        label = strip_emoji(c.name)[:60] or "channel"
        view.add_item(discord.ui.Button(label=f"Open {label}", url=f"https://discord.com/channels/{guild.id}/{c.id}"))
    await reply_text(message, f"{random.choice(OPEN_LEADS)}: " + " ".join(c.mention for c in found), view=view)


async def do_update(guild) -> list:
    """Repair missing resources, then refresh existing content."""
    perms = guild.me.guild_permissions
    if not (perms.manage_channels and perms.manage_roles):
        return ["Rivalz needs Manage Channels and Manage Roles first."]
    added, issues, checked = await reconcile_server(guild)
    lines = [f"Checked {checked} existing items; created {len(added)} missing items."]
    lines.extend(f"Created: {item}" for item in added)
    lines.extend(f"Needs attention: {item}" for item in issues)
    for label, task in (("Matchmaking panel", lambda: post_panel(guild)),
                        ("Ticket cards and leaderboards", lambda: refresh_guild_cards(guild)),
                        ("Slash commands", lambda: bot.tree.sync())):
        try:
            await task()
            lines.append(f"{label} refreshed.")
        except Exception as exc:
            print(f"{label} update failed: {exc!r}")
            lines.append(f"Could not refresh {label}.")
    return lines


def trust_add(uid: int) -> bool:
    lst = store.d.setdefault("trusted", [])
    if uid in lst:
        return False
    lst.append(uid)
    store.save()
    return True


def trust_remove(uid: int) -> bool:
    lst = store.d.setdefault("trusted", [])
    if uid not in lst:
        return False
    lst.remove(uid)
    store.save()
    return True


def target_of(message):
    """Who a command points at: the first @mention (not the bot), else a typed user id."""
    for u in message.mentions:
        if u.id != bot.user.id and not u.bot:
            return u.id
    m = re.search(r"\b(\d{15,20})\b", message.content or "")
    return int(m.group(1)) if m else None


async def owner_command(message, command: str) -> str:
    g, c = message.guild, (command or "").strip().lower().lstrip("/")
    if c == "deauth":
        c = "deauthorize"
    if c in ("db", "database", "storage"):
        return "Storage: Supabase PostgreSQL."
    if c == "authorize":
        cfg = gcfg(g.id)
        was = cfg["authorized"]
        authorize_guild(g.id, message.author.id)
        return "This server was already authorized." if was else "Authorized this server. Say R build next."
    if c == "build":
        if not is_authorized(g.id):
            authorize_guild(g.id, message.author.id)
        perms = g.me.guild_permissions
        if not (perms.manage_channels and perms.manage_roles):
            return "The bot needs Manage Channels and Manage Roles first."
        created, kept = await build_guild(g)
        await post_panel(g)
        await refresh_leaderboards(g, repost=True)
        return f"Built: {len(created)} created, {len(kept)} already there."
    if c == "panel":
        return "Panel reposted." if await post_panel(g) else "Could not post the panel. Say R build first."
    if c == "update":
        if not is_authorized(g.id):
            authorize_guild(g.id, message.author.id)
        return " ".join(await do_update(g))
    if c == "backup":
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as fh:
                tmp = fh.name
            out = sqlite3.connect(tmp)
            try:
                DB.backup(out)
            finally:
                out.close()
            with open(tmp, "rb") as fh:
                blob = fh.read()
            owner = await bot.fetch_user(OWNER_ID)
            await owner.send(f"Backup: {len(lbstore.d['matches'])} matches.",
                             file=discord.File(io.BytesIO(blob), filename="rivalz.sqlite3"))
            return "Backup sent to the developer's DMs."
        except Exception as exc:
            print(f"Backup failed: {exc!r}")
            return "Backup failed (the file may be too large for Discord)."
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
    if c == "deauthorize":
        await message.channel.send(
            "This switches Rivalz off in this server, then I leave. Channels and roles stay. Press the button to confirm.", view=DeauthorizeConfirm(g.id))
        return "Waiting for your confirmation. Nothing was deleted yet."
    return "Unknown command."


async def rivalz_text(message):
    text = command_text(message)
    if not text:
        return
    m_open = CMD_OPEN.match(text)
    m_list = CMD_LIST.match(text)
    if CMD_PING.match(text):
        kind = "ping"
    elif CMD_HELP.match(text):
        kind = "help"
    elif CMD_TRUST_LIST.match(text):
        kind = "trust_list"
    elif CMD_TRUST_DEL.match(text):
        kind = "trust_remove"
    elif CMD_TRUST_ADD.match(text):
        kind = "trust_add"
    elif CMD_OWNER.match(text):
        kind = "owner"
    elif CMD_STREAK.match(text):
        kind = "streak"
    elif CMD_RANK.match(text):
        kind = "rank"
    elif CMD_LB.match(text):
        kind = "lb"
    elif m_list:
        kind = "list"
    elif m_open:
        kind = "open"
    else:
        return                       # not a command: stay silent, never chat
    uid = message.author.id
    now = time.time()
    if now - RIVALZ_LAST.get(uid, 0) < RIVALZ_COOLDOWN and not is_owner(message.author):
        return
    RIVALZ_LAST[uid] = now
    if kind == "ping":
        t0 = time.perf_counter()
        try:
            await bot.application_info()
            api_ms = round((time.perf_counter() - t0) * 1000)
        except Exception:
            api_ms = None
        return await message.reply(view=ping_view(api_ms), mention_author=False, allowed_mentions=NO_PING)
    if kind == "help":
        return await message.reply(view=help_view(), mention_author=False, allowed_mentions=NO_PING)
    if kind == "streak":
        target = target_of(message)
        return await message.reply(view=streak_card(target or uid),
                                   mention_author=False, allowed_mentions=NO_PING)
    if kind == "rank":
        target = target_of(message)
        return await message.reply(view=rank_view(target or uid, mention=bool(target and target != uid)),
                                   mention_author=False, allowed_mentions=NO_PING)
    if kind == "lb":
        mode, period, n = lb_query(text)
        return await message.reply(view=lb_stats_view(mode, period, n), mention_author=False, allowed_mentions=NO_PING)
    if kind in ("trust_add", "trust_remove", "trust_list"):
        if not is_real_owner(message.author):
            return await reply_text(message, "Only the developer can manage trusted users.")
        if kind == "trust_list":
            ids = store.d.get("trusted") or []
            return await reply_text(message, "Trusted: " + " ".join(f"<@{i}>" for i in ids) if ids else "Nobody is trusted yet.")
        target = target_of(message)
        if not target:
            return await reply_text(message, "Mention who, like `R ta @name` or `R tr @name`.")
        if target == OWNER_ID:
            return await reply_text(message, "That is you, the developer. You already have full access.")
        if kind == "trust_add":
            if trust_add(target):
                return await reply_text(message, f"<@{target}> is trusted now. They can use every owner command and the full bot.")
            return await reply_text(message, f"<@{target}> is already trusted.")
        if trust_remove(target):
            return await reply_text(message, f"<@{target}> is not trusted any more.")
        return await reply_text(message, f"<@{target}> was not trusted.")
    if kind == "owner":
        if not is_owner(message.author):
            return await reply_text(message, "Owner only.")
        async with message.channel.typing():
            out = await owner_command(message, CMD_OWNER.match(text).group(1))
        return await reply_text(message, out)
    if kind == "list":
        out, err = list_channels_text(message, (m_list.group("cat") or "").strip())
        return await reply_text(message, out or err)
    await open_channels(message, m_open.group("name"))


async def rivalz_task(message):
    try:
        await rivalz_text(message)
    except Exception as exc:
        print(f"Rivalz text command error: {exc!r}")


# ============================================================ ticket buttons
TICKET_BUTTONS = {
    "join": ("Join", discord.ButtonStyle.success),
    "prof": ("Profiles", discord.ButtonStyle.secondary),
    "s0": ("Add Score", discord.ButtonStyle.primary),
    "s1": ("Add Score", discord.ButtonStyle.primary),
    "score": ("Add Score", discord.ButtonStyle.primary),
    "end": ("End", discord.ButtonStyle.danger),
    "skip": ("Skip Gank", discord.ButtonStyle.secondary),
    "delete": ("Delete Ticket", discord.ButtonStyle.danger),
    # kept only so buttons on older tickets keep working
    "guide": ("Guide", discord.ButtonStyle.secondary),
    "gank": ("Upload Gank", discord.ButtonStyle.primary),
    "finish": ("Finish", discord.ButtonStyle.success),
}


class TicketButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"rv:t:(?P<act>join|prof|s0|s1|score|end|skip|delete|guide|gank|finish)"):
    def __init__(self, act: str):
        label, style = TICKET_BUTTONS[act]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"rv:t:{act}"))
        self.act = act

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TicketButton({self.act}) error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        t = store.d["tickets"].get(str(interaction.channel_id))
        if not t:
            return await safe_reply(interaction, "This ticket is no longer tracked by Rivalz.")
        if not await guard(interaction, t["guild_id"]):
            return
        user = interaction.user
        if self.act not in ("join", "prof") and is_spectator(t, user) and side_of(t, user.id) is None and not is_owner(user):
            # a spectator (even one with staff powers) can only look: no End, no Add Score, nothing else
            return await notice(interaction, "Spectator", "> Spectators can only use **Join**, **Profile** and **Join VC**.",
                                accent=GREY)
        await TICKET_HANDLERS[self.act](interaction, t)


# ---------- join (manual server link -> Roblox)
def is_spectator(t, user) -> bool:
    return any(s.get("discord_id") == user.id for s in (t.get("spectators") or []))


def spectator_only(t, user) -> bool:
    """True for a spectator who is not one of the two fighters (even with staff powers): they can only watch."""
    return is_spectator(t, user) and side_of(t, user.id) is None and not is_owner(user)   # the developer bypasses this too


async def spectator_refused(interaction):
    return await notice(interaction, "Spectator", "> Spectators can only watch. They cannot end, score, skip or delete a match.",
                        accent=GREY)


async def h_join(interaction, t):
    if not (can_act(t, interaction.user) or is_spectator(t, interaction.user)):
        return await notice(interaction, "Not Allowed", "> Only the two fighters and the spectators can use the join link.")
    if t["status"] != "open":
        return await notice(interaction, "Match Ended", "> This match has already ended.")
    srv = t.get("server")
    roblox = server_url(srv)
    if not roblox:
        return await notice(interaction, "No Server Link",
                            "> This ticket has no server link (it was opened before links were added). "
                            "Ask the challenger to send their server link in this channel.", accent=GREY)
    host = t["p"][0]
    buttons = [discord.ui.Button(label="Open Roblox", url=roblox)]
    lines = [f"> Server link from **{md(host['roblox_name'])}**.", "> Tap **Open Roblox** to join the server."]
    await interaction.response.send_message(view=build_card(
        "Join Match", [lines, [field("Server Type", server_label(srv))]],
        accent=GREEN, timeout=600, buttons=buttons), ephemeral=True)


async def h_prof(interaction, t):
    await interaction.response.send_message(view=build_card(
        "Open Profile", ["> Choose whose Roblox profile you want to open."],
        buttons=profile_buttons(t["p"]), timeout=600), ephemeral=True)


async def h_guide(interaction, t):  # older tickets only
    await notice(interaction, "Ticket Guide",
                 ["> Add your own score under your name, then press **End**.",
                  "> Then press **Delete Ticket**."], accent=GREY)


# ---------- scores
class ScoreModal(discord.ui.Modal):
    def __init__(self, cid: int, side: int, t):
        super().__init__(title="Add Score", timeout=600)
        self.cid, self.side = cid, side
        self.add_item(discord.ui.TextDisplay(
            "**Use some sense and add your score honestly.**\n"
            "Enter only the rounds you personally won. Your rival adds their own score, and neither of you can edit "
            "the other's. Fake or inflated scores can get you blacklisted from Rivalz."))
        current = t["scores"][side]
        self.score = discord.ui.TextInput(placeholder=f"0 to {t['rounds']}", default=None if current is None else str(current),
                                          min_length=1, max_length=3)
        self.add_item(discord.ui.Label(
            text="Your Score",
            description=f"First to {t['rounds']} ({max_total_rounds(t['rounds'])} rounds at most). Rounds you won."[:100],
            component=self.score))

    async def on_submit(self, interaction: discord.Interaction):
        t = store.d["tickets"].get(str(self.cid))
        if not t or t["status"] != "open":
            return await notice(interaction, "Match Ended", "> Scores can no longer be changed.")
        raw = self.score.value.strip()
        rounds = t["rounds"]
        if not raw.isdigit() or int(raw) > rounds:
            return await notice(interaction, "Invalid Score", f"> Enter a whole number from `0` to `{rounds}` (first to {rounds}).")
        value = int(raw)
        other = t["scores"][1 - self.side]

        most = max_total_rounds(rounds)
        if other is not None and value + other > most:
            # first to N: only one player can reach N, so the most a match can last is 2N-1 rounds (5 and 5 is impossible)
            t["scores"] = [None, None]
            store.save()
            await notice(interaction, "Scores Reset",
                         [f"> Your score `{value}` and your rival's score `{other}` add up to `{value + other}` rounds.",
                          f"> A **first to {rounds}** match can last `{most}` rounds at most, because only one player can reach `{rounds}`.",
                          "> Both scores were reset. Add them again honestly."], accent=RED)
            await refresh_ticket(t)
            await update_result(t)
            try:
                await interaction.channel.send(view=build_card(
                    "Score Conflict",
                    [f"> Both scores reached the limit of a **first to {rounds}** match (`{most}` rounds at most), so both were reset.",
                     "> Both players, press **Add Score** under your name and enter your score again."], accent=RED))
            except discord.HTTPException:
                pass
            return

        t["scores"][self.side] = value
        store.save()
        await interaction.response.send_message(view=build_card(
            "Score Saved", [[field("Your Score", value), f"> {scoreboard(t)}"]], accent=GREEN), ephemeral=True)
        await refresh_ticket(t)
        await update_result(t, interaction.user.id)
        try:
            await interaction.channel.send(view=build_card(
                "Score Recorded", [f"> **{md(t['p'][self.side]['roblox_name'])}** added their score."], accent=GREY))
        except discord.HTTPException:
            pass

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"ScoreModal error: {error!r}")


async def add_score(interaction, t, side):
    mine = side_of(t, interaction.user.id)
    if is_owner(interaction.user):  # developer bypass: can add either player's score
        mine = side if side is not None else (mine if mine is not None else 0)
    elif mine is None:
        return await notice(interaction, "Not Allowed", "> Only the two fighters can add a score.")
    elif side is not None and mine != side:
        return await notice(interaction, "Not Your Score",
                            f"> This button is for **{md(t['p'][side]['roblox_name'])}**. You can only add your own score.")
    if t["status"] != "open":
        return await notice(interaction, "Match Ended", "> Scores can no longer be changed.")
    await interaction.response.send_modal(ScoreModal(t["channel_id"], mine, t))


async def h_s0(interaction, t):
    if spectator_only(t, interaction.user):
        return await spectator_refused(interaction)
    await add_score(interaction, t, 0)


async def h_s1(interaction, t):
    if spectator_only(t, interaction.user):
        return await spectator_refused(interaction)
    await add_score(interaction, t, 1)


async def h_score(interaction, t):  # older tickets only
    if spectator_only(t, interaction.user):
        return await spectator_refused(interaction)
    await add_score(interaction, t, None)


# ---------- end -> optional gank -> delete
GANK_TASKS = {}


def image_attachment(message):
    for a in message.attachments:
        ct = (a.content_type or "").lower()
        if ct.startswith("image/") or a.filename.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
            return a
    return None


def gank_view(t, state="waiting"):
    sections = [[f"> **Result:** `{esc(result_text(t))}`", f"> **Score:** {scoreboard(t)}"]]
    buttons = None
    if state == "waiting":
        sections.append(["> Send the gank image in this channel within `2 minutes` (the fighters or a spectator can).",
                         "> This step is optional. Press **Skip Gank** to continue without it.",
                         f"> Closes <t:{int(t['gank_deadline'])}:R>."])
        buttons = [TicketButton("skip")]
    else:
        sections.append(["> Gank saved." if t.get("gank_url") else "> Continued without a gank image."])
    return build_card("Match Ended", sections, accent=GREY, buttons=buttons)


async def edit_gank_prompt(t, state):
    try:
        channel = bot.get_channel(t["channel_id"]) or await bot.fetch_channel(t["channel_id"])
        await channel.get_partial_message(t["gank_msg"]).edit(view=gank_view(t, state))
    except discord.HTTPException as exc:
        print(f"Could not edit the gank prompt: {exc!r}")


async def download_bytes(url: str, limit: int = 25_000_000):
    try:
        async with bot.session.get(url, timeout=aiohttp.ClientTimeout(total=25)) as r:
            if r.status == 200:
                data = await r.read()
                if len(data) <= limit:
                    return data
    except Exception as exc:
        print(f"Could not download the gank image: {exc!r}")
    return None


def normalize_gank(data: bytes):
    """Fit any screenshot onto the same 16:9 canvas so every gank in the results looks the same size."""
    try:
        from PIL import Image, ImageOps
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        w, h = 1280, 720
        ratio = min(w / im.width, h / im.height)
        im = im.resize((max(1, round(im.width * ratio)), max(1, round(im.height * ratio))), Image.LANCZOS)
        canvas = Image.new("RGB", (w, h), (30, 31, 34))
        canvas.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
        out = io.BytesIO()
        canvas.save(out, "JPEG", quality=90)
        return out.getvalue()
    except Exception as exc:
        print(f"Could not resize the gank image: {exc!r}")
        return None


async def attach_gank_to_result(t):
    """Put the gank in the results channel: an even-sized preview plus the full image behind Open Gank."""
    if not t.get("gank_url"):
        return
    raw = await download_bytes(t["gank_url"])
    if not raw:
        return
    ext = os.path.splitext(urlparse(t["gank_url"]).path)[1].lower() or ".png"
    full_name = f"gank_full{ext}"
    card = await asyncio.to_thread(normalize_gank, raw)
    can_full = len(raw) < 8_000_000
    if not card and not can_full:
        return

    def make_files(with_full=True):
        files = []
        if with_full and can_full:
            files.append(discord.File(io.BytesIO(raw), filename=full_name))
        if card:
            files.append(discord.File(io.BytesIO(card), filename="gank_card.jpg"))
        return files

    t["gank_card"] = "gank_card.jpg" if card else full_name
    ok = await update_result(t, force=True, files=make_files())
    if not ok and card and can_full:
        ok = await update_result(t, force=True, files=make_files(with_full=False))
    if not ok:
        t["gank_card"] = None
    elif t.get("result_msg"):
        store.d.setdefault("gank_urls", {})[str(t["result_msg"])] = t["gank_url"]
    store.save()


async def finalize_match(channel, t):
    """Gank received or skipped: record the match and offer Delete Ticket straight away."""
    if t["status"] != "ended":
        return
    t["status"] = "finished"
    store.save()
    await set_spectator_upload(getattr(channel, "guild", None), t, False)  # spectators stay read only
    try:
        await channel.send(view=build_card(
            "This match has been recorded",
            ["> You can delete this ticket now. Its voice channel is removed with it."],
            accent=GREY, buttons=[TicketButton("delete")]))
    except discord.HTTPException as exc:
        print(f"Could not send the delete card: {exc!r}")
    await refresh_ticket(t)


IMG_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
IMG_URL = re.compile(r"https?://\S+", re.I)


def gank_image(message):
    """The gank picture of a message: an uploaded image, an image link, or an image embed. None when there is none."""
    a = image_attachment(message)
    if a is not None:
        return a.url
    for u in IMG_URL.findall(message.content or ""):
        u = u.strip("<>()[]\"'.,")
        path = urlparse(u).path.lower()
        host = urlparse(u).netloc.lower()
        if path.endswith(IMG_EXT) or host in ("cdn.discordapp.com", "media.discordapp.net", "i.imgur.com"):
            return u
    for e in message.embeds:
        if e.image and e.image.url:
            return e.image.url
    return None


async def gank_timer(cid: int):
    """Waits out the 2 minutes, then carries on without a gank. Resumed after a restart (see on_ready)."""
    try:
        t = store.d["tickets"].get(str(cid))
        if not t:
            return
        await asyncio.sleep(max(0.0, t.get("gank_deadline", 0) - time.time()))
        t = store.d["tickets"].get(str(cid))
        if not t or t["status"] != "ended":
            return
        channel = bot.get_channel(cid)
        if channel is None:
            try:
                channel = await bot.fetch_channel(cid)
            except discord.HTTPException:
                channel = None
        if channel is None:  # the ticket channel is gone
            t["status"] = "finished"
            store.save()
            return
        await finalize_match(channel, t)  # the gank is optional, so just carry on
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"Gank timer error: {exc!r}")


def start_gank(channel, t):
    cid = t["channel_id"]
    old = GANK_TASKS.pop(cid, None)
    if old:
        old.cancel()
    GANK_TASKS[cid] = asyncio.create_task(gank_timer(cid))


async def handle_gank_message(message):
    """Called for every message. While a ticket waits for its gank, the first image from a fighter, a spectator or
    staff is saved as the gank. Spectators can send nothing else: their other messages are removed."""
    if message.author.bot or message.guild is None:
        return
    t = store.d["tickets"].get(str(message.channel.id))
    if not t or t.get("status") != "ended":
        return
    return   # the gank step is gone: nothing to collect
    uid = message.author.id
    fighter = side_of(t, uid) is not None
    spectator = is_spectator(t, message.author)
    staff = is_staff(message.author)
    url = gank_image(message)
    if spectator and not fighter and not staff and not url:
        try:
            await message.delete()
        except discord.HTTPException:
            pass
        return
    if not (fighter or spectator or staff) or not url:
        return
    if time.time() > t.get("gank_deadline", 0) + 5:
        return
    task = GANK_TASKS.pop(t["channel_id"], None)
    if task:
        task.cancel()
    t["gank_url"] = url
    t["gank_by"] = uid
    store.save()
    await finalize_match(message.channel, t)


def auto_fill_scores(t) -> bool:
    """First to N: a player who added N has won, even when the rival never added a score. The rival's score counts as 0
    so the match is still calculated and recorded."""
    n = t["rounds"]
    s = t["scores"]
    for i in (0, 1):
        if s[i] is not None and s[i] >= n and s[1 - i] is None:
            s[1 - i] = 0
            t["score_assumed"] = 1 - i
            store.save()
            return True
    return False


async def h_end(interaction, t):
    if spectator_only(t, interaction.user):
        return await spectator_refused(interaction)
    if not can_act(t, interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the two fighters can end this match.")
    if t["status"] != "open":
        return await notice(interaction, "Already Ended", "> This match has already ended.")
    auto_fill_scores(t)
    if None in t["scores"] and not is_staff(interaction.user):
        return await notice(interaction, "Scores Missing",
                            "> Both players must add their own score before the match can end.", accent=RED)
    t["status"] = "ended"
    t["ended_at"] = int(time.time())
    t["ended_by"] = interaction.user.id
    store.save()
    if record_match(t):
        schedule_lb_refresh(t["guild_id"])
    await interaction.response.edit_message(view=ticket_view(t))
    await update_result(t, force=True)
    await log_closed(t, interaction.user.id)
    await clear_ongoing(t)  # the match is no longer live
    await finalize_match(interaction.channel, t)   # no gank step: record it and offer Delete Ticket straight away


async def h_skip(interaction, t):
    if spectator_only(t, interaction.user):
        return await spectator_refused(interaction)
    if not can_act(t, interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the two fighters can skip the gank.")
    if t["status"] != "ended":
        return await notice(interaction, "Not Ready", "> End the match first.")
    task = GANK_TASKS.pop(t["channel_id"], None)
    if task:
        task.cancel()
    await interaction.response.defer()
    await finalize_match(interaction.channel, t)


class OpenGankButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:gank:open"):
    """Shown on the result card. Opens the full-size gank image."""
    def __init__(self):
        super().__init__(discord.ui.Button(label="Open Gank", style=discord.ButtonStyle.secondary,
                                           custom_id="rv:gank:open"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls()

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"OpenGankButton error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        msg = interaction.message
        atts = list(msg.attachments) if msg else []
        if not atts and msg is not None:   # the click can arrive without the attachments: read the message again
            try:
                msg = await interaction.channel.fetch_message(msg.id)
                atts = list(msg.attachments)
            except Exception as exc:
                print(f"Open Gank: could not re-read the result card: {exc!r}")
        att = (next((a for a in atts if a.filename.startswith("gank_full")), None)
               or next((a for a in atts if a.filename.startswith("gank_card")), None)
               or next((a for a in atts if a.filename.lower().endswith(IMG_EXT)), None))
        url = att.url if att else None
        if not url and msg is not None:    # the picture shown inside the card itself
            url = gank_media_url(getattr(msg, "components", None))
        if not url and msg is not None:    # last resort: the link saved when the gank was attached
            url = (store.d.get("gank_urls") or {}).get(str(msg.id))
        if not url:
            return await notice(interaction, "No Gank", "> The gank image is no longer available.", accent=GREY)
        await interaction.response.send_message(view=build_card(
            "Gank", ["> Full-size gank image. Tap the image to enlarge it."],
            media=url, accent=GREY, timeout=600,
            buttons=[discord.ui.Button(label="Open Original", url=url)]), ephemeral=True)


def gank_media_url(components):
    """The first picture URL inside a Components V2 message (media galleries), or None."""
    found = []

    def walk(c):
        for item in getattr(c, "items", None) or []:
            media = getattr(item, "media", None)
            u = getattr(media, "url", None) or getattr(media, "proxy_url", None)
            if isinstance(u, str) and u.startswith("http"):
                found.append(u)
        for ch in getattr(c, "children", None) or []:
            walk(ch)

    for c in components or []:
        walk(c)
    return found[0] if found else None


async def h_delete(interaction, t):
    if spectator_only(t, interaction.user):
        return await spectator_refused(interaction)
    if not can_act(t, interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the two fighters or staff can delete this ticket.")
    if t["status"] != "finished":
        return await notice(interaction, "Not Ready", "> The match is not finished yet.")
    await interaction.response.send_message(view=build_card(
        "Ticket Deleting", ["> This ticket and its voice channel will be removed in `5` seconds."], accent=GREY))
    guild = interaction.guild

    a = archive_of(t)
    a["deleted_by"], a["deleted_at"] = interaction.user.id, int(time.time())
    key = uuid.uuid4().hex[:8]
    store.d["archive"][key] = a
    while len(store.d["archive"]) > 300:
        store.d["archive"].pop(next(iter(store.d["archive"])))
    store.d["tickets"].pop(str(t["channel_id"]), None)
    store.save()
    await send_cfg(t["guild_id"], "log", deleted_view(a, key))

    await asyncio.sleep(5)
    if t.get("vc_id"):
        vc = guild.get_channel(t["vc_id"])
        if vc:
            try:
                await vc.delete(reason="Rivalz ticket deleted")
            except discord.HTTPException:
                pass
    try:
        await interaction.channel.delete(reason=f"Rivalz ticket deleted by {interaction.user}")
    except discord.HTTPException:
        pass


TICKET_HANDLERS = {
    "join": h_join, "prof": h_prof, "s0": h_s0, "s1": h_s1, "score": h_score, "end": h_end,
    "skip": h_skip, "delete": h_delete,
    "guide": h_guide, "gank": h_skip, "finish": h_skip,  # older tickets
}


# ============================================================ settings + help + main panel
class ConfigModal(discord.ui.Modal):
    def __init__(self, prof: dict):
        super().__init__(title="Configuration", timeout=600)
        self.username = discord.ui.TextInput(placeholder="Your Roblox username", default=prof.get("roblox_name") or None,
                                             min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Username", component=self.username))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        rb = await bot.roblox.user_by_name(self.username.value.strip())
        if not rb:
            return await notice(interaction, "Not Saved", "> That Roblox username was not found.")
        prof = store.d["profiles"].setdefault(str(interaction.user.id), {})
        prof.update({"roblox_id": rb["id"], "roblox_name": rb["name"], "roblox_display": rb["display"]})
        store.save()
        await interaction.followup.send(view=build_card(
            "Configuration Saved",
            [[field("Roblox", f"{rb['name']} (Display: {rb['display']})")]],
            accent=GREEN, buttons=[discord.ui.Button(label="Roblox Profile", url=f"https://www.roblox.com/users/{rb['id']}/profile")]),
            ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"ConfigModal error: {error!r}")


HELP_SECTIONS = [
    ["> Pick **Duel** or **Squad Up**, choose a rival and rounds. Your rival accepts in their DMs."],
    ["`1` Select a mode, enter your Roblox username (saved for next time), pick **first to** how many rounds and paste your **server link**.",
     "`2` Your rival presses **Accept** and a private ticket with a voice channel opens.",
     "`3` Fight, then each player adds their own score. First to the chosen rounds wins (first to 5 lasts 9 rounds at most).",
     "`4` Press **End**, then press **Delete Ticket**."],
    ["> **Squad Up** is for team matches: pick the size (2v2, 3v3, 5v5 or custom) and first to how many rounds, then **Manual selection** (you choose both teams; you are Captain A and the first rival to accept becomes Captain B) or **Random matchmaking** (a lobby with a Join button; when it is full the bot splits everyone into equal teams)."],
    [f"> Live matches are announced in the **ongoing-ping** channel. Press **Join as Spectator** to watch (no limit, one match at a time)."],
    ["> **Training** hosts open a session from the menu. Press **Join Training** in the announcement. There are no ranks or results."],
    ["> **Settings** is optional. Fake challenges or scores lead to a blacklist."],
]

PANEL_INTRO = "> Challenge a rival to a **Duel** or team up with **Squad Up**. Private ticket, voice channel and tracked scores."
PANEL_MODES = (
    "**Duel** `Competitive` A match with a winner and a loser.\n"
    "**Squad Up** `Team` 2v2, 3v3, 5v5 or custom. Pick the teams yourself or let the bot split a lobby fairly.\n"
    "**Tryouts** `Ranking` A host tests players and gives each one a rank.\n"
    "**Training** `Practice` A host runs a practice session. No ranks or results.\n"
    "**Format** `First to` Pick first to 1, 3, 5 or your own number. The first player to reach it wins."
)
PANEL_HOW = (
    "### How it works\n"
    "> `1` Pick **Duel** or **Squad Up** below\n"
    "> `2` Enter your username, rival, first to (rounds) and server link\n"
    "> `3` Your rival accepts in their DMs\n"
    "> `4` Fight, add scores and finish"
)


class SettingsButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Settings", style=discord.ButtonStyle.secondary, custom_id="rv:settings")

    async def callback(self, interaction: discord.Interaction):
        if not await guard(interaction):
            return
        prof = store.d["profiles"].get(str(interaction.user.id), {})
        await interaction.response.send_modal(ConfigModal(prof))


class HelpButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Help", style=discord.ButtonStyle.primary, custom_id="rv:help")

    async def callback(self, interaction: discord.Interaction):
        if not await guard(interaction):
            return
        await interaction.response.send_message(
            view=build_card("Matchmaking Guide", HELP_SECTIONS, timeout=600), ephemeral=True)


# ============================================================ Tryouts
TRYOUT_HOST_ROLE_ID = env_int("TRYOUT_HOST_ROLE_ID", 1580473757414203463)
TRYOUT_REGIONS = ("Ind", "SG", "EU", "NA", "SA")   # pings the role named "<region> Tryout Ping"
TRYOUT_CHANNEL_ID = env_int("TRYOUT_ANNOUNCE_CHANNEL_ID", 1586316466414817332)   # Tryout Anncs
TRYOUT_COLOUR = 0x5865F2
TRYOUT_RESULT_CHANNEL_ID = env_int("TRYOUT_RESULT_CHANNEL_ID", 1586346547480760390)
TRYOUT_REAPPLY_SECONDS = 3 * 24 * 60 * 60
TRYOUT_LOG_CHANNEL_ID = env_int("TRYOUT_LOG_CHANNEL_ID", 1586352705578864700)
SQUAD_RESULT_CHANNEL_ID = env_int("SQUAD_RESULT_CHANNEL_ID", 1586360735393517588)
TRYOUT_MAX = 10   # participants per tryout
TRYOUT_TIERS = tuple(f"{n} {tier}" for n in range(1, 4) for tier in ("High", "Mid", "Low"))
TRYOUT_FORMS = ("Strong", "Stable", "Weak")
TRYOUT_RANKS = tuple(f"{tier} | {form} |" for tier in TRYOUT_TIERS for form in TRYOUT_FORMS)
# Old rank name -> new rank name. Old roles are renamed, so members keep them.
OLD_RANKS = {f"{n} {old}": f"{n} {new} |" for n in range(1, 4) for old, new in (
    ("High", "High | Stable"), ("Medium", "Mid | Stable"), ("Low", "Low | Stable"), ("Weak", "Low | Weak"))}
_TRYOUT_LOCK = asyncio.Lock()
_TRYOUT_ROLE_LOCK = asyncio.Lock()


def record_tryout_result(gid, uid):
    records = store.d.setdefault("tryout_last_result", {}).setdefault(str(gid), {})
    records[str(uid)] = int(time.time())


def tryout_next_apply(gid, uid):
    records = store.d.get("tryout_last_result", {}).get(str(gid), {})
    last = records.get(str(uid))
    return int(last) + TRYOUT_REAPPLY_SECONDS if last else 0


async def tryout_named_channel(gid, name):
    guild = bot.get_guild(int(gid))
    return discord.utils.find(lambda ch: ch.name.lower() == name, guild.text_channels) if guild else None


async def tryout_log(t, event, by_id=None):
    try:
        guild = bot.get_guild(t["guild_id"])
        chan = guild.get_channel(TRYOUT_LOG_CHANNEL_ID) if guild else None
        if not isinstance(chan, discord.TextChannel):
            chan = await tryout_named_channel(t["guild_id"], "tryout-logs")
        def box(p):
            name = f"{p['roblox_name']} (Display: {p.get('roblox_display') or p['roblox_name']})"
            return f"`{name.replace('`', '')}`"

        people = "\n".join(f"> {box(p)} <@{p['discord_id']}>"
                           + (f"\n> Result: `{t['results'][str(p['discord_id'])]}`"
                              if str(p["discord_id"]) in t["results"] else "")
                           for p in t["players"]) or "> No participants"
        times = [f"**Created:** <t:{t['created']}:F>"]
        if t.get("ended_at"):
            times.append(f"**Closed:** <t:{t['ended_at']}:F>")
            times.append(f"**Duration:** `{fmt_duration(t['ended_at'] - t['created'])}`")
        if event.startswith("Deleted"):
            times.append(f"**Deleted:** <t:{int(time.time())}:F>")
        sections = [f"**Host:** <@{t['host']['discord_id']}>\n**Host Roblox:** {box(t['host'])}\n"
                    f"**Region:** {t['region']}\n**Participants:** {len(t['players'])}/{TRYOUT_MAX}",
                    "\n".join(times)]
        if by_id:
            sections.append(f"**{event} by:** <@{by_id}>")
        sections.append(people)
        buttons = []
        if not event.startswith("Deleted"):
            buttons.append(discord.ui.Button(label="Open Ticket",
                url=f"https://discord.com/channels/{t['guild_id']}/{t['channel_id']}"))
        view = build_card(f"Tryout #{t['number']:03d} {event}", sections, accent=GREY, buttons=buttons or None)
        if chan:
            await send_to(chan.id, view)
        else:
            await send_cfg(t["guild_id"], "log", view)
    except Exception as exc:
        print(f"Tryout log failed: {exc!r}")


def code_box(value) -> str:
    return "```\n" + str(value).replace("`", "") + "\n```"


def tryout_result_view(gid, number, uid, discord_name, roblox_name, role_id, rank, reapply):
    return build_card(f"Tryout #{number:03d} Result", [
        f"**Player:** <@{uid}>\n**Roblox**\n{code_box(roblox_name)}\n**Discord**\n{code_box(discord_name)}",
        f"**Updated role:** <@&{role_id}> · **{rank}**",
        f"**Re-apply:** <t:{reapply}:R>"
    ], accent=TRYOUT_COLOUR, buttons=[TryoutReapplyButton(gid)])


async def publish_tryout_result(t, player, rank, role_id, discord_name):
    try:
        guild = bot.get_guild(t["guild_id"])
        cid = cfg_channel_id(t["guild_id"], "tryout_results") or TRYOUT_RESULT_CHANNEL_ID
        chan = guild.get_channel(cid) if guild else None
        if not isinstance(chan, discord.TextChannel):
            chan = await tryout_named_channel(t["guild_id"], "tryouts-result")
        if not chan:
            print("Tryouts result channel not found.")
            return
        view = tryout_result_view(t["guild_id"], t["number"], player["discord_id"], discord_name,
                                  player["roblox_name"], role_id, rank,
                                  tryout_next_apply(t["guild_id"], player["discord_id"]))
        await send_to(chan.id, view)
    except Exception as exc:
        print(f"Tryout result announcement failed: {exc!r}")


async def upgrade_tryout_data():
    """Runs once per server: new rank names and the 3 day timer on everything already saved or posted."""
    for t in [*tryout_tickets().values(), *store.d.get("tryout_archive", [])]:
        for uid, rank in list(t.get("results", {}).items()):
            t["results"][uid] = OLD_RANKS.get(rank, rank)
    store.save()
    done = store.d.setdefault("tryout_upgraded", [])
    for guild in bot.guilds:
        if guild.id in done or not is_authorized(guild.id):
            continue
        try:
            await ensure_rank_roles(guild)
            cid = cfg_channel_id(guild.id, "tryout_results") or TRYOUT_RESULT_CHANNEL_ID
            chan = guild.get_channel(cid) or await tryout_named_channel(guild.id, "tryouts-result")
            if not chan:
                continue
            count = 0
            async for message in chan.history(limit=None):
                if message.author.id != bot.user.id:
                    continue
                text = message_text(message.components)
                title = re.search(r"Tryout #(\d+) Result", text)
                uid = re.search(r"\*\*Player:\*\* <@!?(\d+)>", text)
                roblox = re.search(r"\*\*Player:\*\*[^\n]*?\[(.+?)\]\(", text)
                role = re.search(r"<@&(\d+)> · \*\*(.+?)\*\*", text)
                when = re.search(r"Re-apply:\*\* <t:(\d+):R>", text)
                if not (title and uid and roblox and role and when):
                    continue   # not a result card, or already in the new format
                user = await lookup_member_name(guild, int(uid[1]))
                await message.edit(view=tryout_result_view(
                    guild.id, int(title[1]), int(uid[1]), user, roblox[1].replace("\\", ""), int(role[1]),
                    OLD_RANKS.get(role[2], role[2]),
                    int(when[1]) - (7 * 86400 - TRYOUT_REAPPLY_SECONDS)), allowed_mentions=NO_PING)
                count += 1
            done.append(guild.id)
            store.save()
            print(f"Updated {count} old tryout results in {guild.name}.")
        except Exception as exc:
            print(f"Could not update old tryouts in {guild.name}: {exc!r}")
    for t in list(tryout_tickets().values()):
        await refresh_tryout(t)


async def lookup_member_name(guild, uid) -> str:
    try:
        return (guild.get_member(uid) or await bot.fetch_user(uid)).name
    except discord.HTTPException:
        return "unknown"


class TryoutReapplyButton(discord.ui.DynamicItem[discord.ui.Button],
                          template=r"rv:try:reapply:(?P<gid>\d+)"):
    def __init__(self, gid):
        super().__init__(discord.ui.Button(label="Re-Apply", style=discord.ButtonStyle.primary,
                                           custom_id=f"rv:try:reapply:{gid}"))
        self.gid = int(gid)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["gid"]))

    async def callback(self, interaction):
        if not interaction.guild or interaction.guild.id != self.gid:
            return await safe_reply(interaction, "Use this button in the original server.")
        if not await guard(interaction, self.gid):
            return
        next_at = tryout_next_apply(self.gid, interaction.user.id)
        if not next_at:
            return await notice(interaction, "No Previous Result", "> Join an open tryout from Tryout Anncs first.")
        if next_at > time.time():
            return await notice(interaction, "Re-Apply Later", f"> You can re-apply <t:{next_at}:R>.")
        tickets = [t for t in tryout_tickets().values() if t["guild_id"] == self.gid
                   and t["status"] == "open" and len(t["players"]) < TRYOUT_MAX
                   and t["host"]["discord_id"] != interaction.user.id
                   and not any(p["discord_id"] == interaction.user.id for p in t["players"])]
        if not tickets:
            return await notice(interaction, "No Open Tryouts", "> Check Tryout Anncs when a host opens a new tryout.")
        view = discord.ui.View(timeout=300)
        view.add_item(TryoutReapplySelect(tickets[:25]))
        await interaction.response.send_message("Choose an open tryout to re-apply.", view=view, ephemeral=True)


class TryoutReapplySelect(discord.ui.Select):
    def __init__(self, tickets):
        super().__init__(placeholder="Choose a tryout", options=[
            discord.SelectOption(label=f"{t['region']} Tryout #{t['number']:03d}", value=str(t["channel_id"]))
            for t in tickets])

    async def callback(self, interaction):
        t = tryout_tickets().get(self.values[0])
        if not t or not interaction.guild or t["guild_id"] != interaction.guild.id or t["status"] != "open":
            return await notice(interaction, "Tryout Closed", "> Choose another open tryout.")
        next_at = tryout_next_apply(t["guild_id"], interaction.user.id)
        if next_at > time.time():
            return await notice(interaction, "Re-Apply Later", f"> You can re-apply <t:{next_at}:R>.")
        saved = (roblox_of(interaction.user.id) or {}).get("roblox_name")
        await interaction.response.send_modal(TryoutNameModal(t["channel_id"], saved))


class SquadReopenButton(discord.ui.DynamicItem[discord.ui.Button],
                        template=r"rv:sqreopen:(?P<key>[0-9a-f]{8})"):
    def __init__(self, key):
        super().__init__(discord.ui.Button(label="Re-Open Ticket", style=discord.ButtonStyle.primary,
                                           custom_id=f"rv:sqreopen:{key}"))
        self.key = key

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["key"])

    async def callback(self, interaction):
        a = store.d.get("squad_archive", {}).get(self.key)
        if not a or not interaction.guild or a["guild_id"] != interaction.guild.id:
            return await notice(interaction, "Not Available", "> This squad ticket is no longer available.")
        if not await guard(interaction, a["guild_id"]):
            return
        if not squad_can_act(a, interaction.user):
            return await notice(interaction, "Not Allowed", "> Only match participants or staff can re-open this ticket.")
        if a.get("reopened"):
            return await notice(interaction, "Already Re-Opened", "> This ticket has already been re-opened.")
        a["reopened"] = True
        store.save()
        await interaction.response.defer(ephemeral=True)
        lobby = {"id": a["lobby"], "size": a["size"], "pick": a["pick"], "rounds": a["rounds"],
                 "server": a.get("server"), "host": a["host"]}
        try:
            channel, _ = await create_squad_ticket(interaction.guild, lobby, a["teams"],
                                                   captains=a.get("captains"), number=a["number"])
        except Exception as exc:
            a["reopened"] = False
            store.save()
            print(f"Could not reopen squad ticket: {exc!r}")
            return await notice(interaction, "Re-Open Failed", "> Check that all players are still in the server.")
        if a.get("result_url"):
            await delete_result_message(a["result_url"])
        a["reopened_by"] = interaction.user.id
        store.save()
        try:
            await interaction.message.edit(view=build_card(
                f"Squad Up-ticket #{a['number']:03d} Deleted", [
                    f"**Deleted by:** <@{a['deleted_by']}>\n**Re-opened by:** <@{interaction.user.id}>"],
                accent=GREY, buttons=[discord.ui.Button(label="Open Ticket", url=channel.jump_url)]),
                allowed_mentions=NO_PING)
        except discord.HTTPException:
            pass
        await interaction.followup.send(f"Ticket re-opened: {channel.mention}", ephemeral=True)



def tryout_ping_role(guild, region):
    return discord.utils.find(lambda r: r.name.lower() == f"{region} Tryout Ping".lower(), guild.roles)


def tryout_tickets() -> dict:
    return store.d.setdefault("tryout_tickets", {})


def is_tryout_host(user) -> bool:
    return is_owner(user) or any(r.id == TRYOUT_HOST_ROLE_ID for r in getattr(user, "roles", []))


def can_run_tryout(t, user) -> bool:
    return user.id == t["host"]["discord_id"] or is_staff(user)


async def ensure_rank_roles(guild) -> dict:
    """Creates any missing rank role (1 High ... 3 Weak) and returns {name: role}."""
    async with _TRYOUT_ROLE_LOCK:
        have = {r.name.lower(): r for r in guild.roles}
        for old, new in OLD_RANKS.items():
            role = have.get(old.lower())
            if role is not None and new.lower() not in have:
                try:
                    await role.edit(name=new, reason="Rivalz new tryout ranks")
                    have[new.lower()] = role
                except discord.HTTPException as exc:
                    print(f"Could not rename {old}: {exc!r}")
        roles = {}
        for name in TRYOUT_RANKS:
            role = have.get(name.lower())
            if role is None:
                role = await guild.create_role(name=name, reason="Rivalz tryout ranks")
            roles[name] = role
        return roles


async def tryout_player(user_id, rb) -> dict:
    avatars = await bot.roblox.avatars([rb["roblox_id"]])
    return {"discord_id": user_id, "roblox_id": rb["roblox_id"], "roblox_name": rb["roblox_name"],
            "roblox_display": rb.get("roblox_display") or rb["roblox_name"],
            "avatar": avatars.get(rb["roblox_id"])}


TRYOUT_GIF = find_asset("tryout.gif")   # Tryout ticket banner
TRYOUT_ANNOUNCE_GIF = find_asset("tryout-anncs.gif")   # Tryout Anncs banner
_TRYOUT_DRAW_LOCK = asyncio.Lock()


def render_tryout_info(t, host_pic, heading="Tryout Info", limit=TRYOUT_MAX):
    """Two cards: host on the left, details on the right."""
    from PIL import Image, ImageDraw
    height = 340
    im = Image.new("RGB", (1200, height), (45, 47, 51))
    d = ImageDraw.Draw(im)
    for box in ((0, 0, 589, height - 1), (605, 0, 1199, height - 1)):
        d.rounded_rectangle(box, radius=22, fill=(33, 35, 38))

    def label(x, y, value, size, colour, width, weight="medium"):
        font, value = _fit_text(d, str(value), weight, size, width, min_size=14)
        d.text((x, y), value, font=font, fill=colour)

    def face(x, y, size, data, name):
        pic = _rounded_avatar(data, size, size // 8, name, (67, 81, 113))
        im.paste(pic, (x, y), pic)

    host = t["host"]
    d.rounded_rectangle((24, 22, 118, 56), radius=16, fill=(88, 101, 242))
    label(43, 25, "Host", 20, (255, 255, 255), 70, "bold")
    face(24, 90, 180, host_pic, host["roblox_name"])
    label(226, 115, host["roblox_display"], 33, (245, 245, 247), 340, "bold")
    label(226, 167, "@" + host["roblox_name"], 24, (60, 185, 245), 340)
    label(226, 212, "Discord ID: " + str(host["discord_id"]), 18, (173, 178, 190), 340)
    label(630, 22, heading, 31, (245, 245, 247), 500, "bold")
    details = [("Region", t.get("region", "-")), ("Duration", f"{t['minutes']} minutes"),
               ("Status", STATUS_TEXT[t["status"]]), ("Server", server_label(t["server"]) + " set"),
               ("Players", f"{len(t['players'])} of {limit}")]
    for i, (key, val) in enumerate(details):
        label(630, 88 + i * 48, key, 23, (169, 175, 185), 150, "bold")
        label(810, 88 + i * 48, val, 23, (239, 240, 243), 360)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue()


async def tryout_info_file(t):
    try:
        async def picture(p):
            url = p.get("avatar")
            if not url:
                return None
            if url not in _DUEL_AVATAR_CACHE:
                try:
                    data = await asyncio.wait_for(download_bytes(url, 5_000_000), timeout=4)
                except asyncio.TimeoutError:
                    data = None
                if not data:
                    return None
                if len(_DUEL_AVATAR_CACHE) >= 128:
                    _DUEL_AVATAR_CACHE.pop(next(iter(_DUEL_AVATAR_CACHE)))
                _DUEL_AVATAR_CACHE[url] = data
            return _DUEL_AVATAR_CACHE[url]

        data = await asyncio.to_thread(render_tryout_info, t, await picture(t["host"]))
        return discord.File(io.BytesIO(data), filename="tryout_info.png")
    except Exception as exc:
        print(f"Could not render the tryout panel: {exc!r}")
        return None


def tryout_view(t):
    host, is_open = t["host"], t["status"] == "open"
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=TRYOUT_COLOUR if is_open else GREY)
    title = discord.ui.TextDisplay(f"## Tryout Ticket #{t['number']:03d}")
    if is_open:
        c.add_item(discord.ui.Section(title, accessory=TicketEditButton("tryout", t["channel_id"])))
    else:
        c.add_item(title)
    if t.get("banner"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://tryout-ticket.gif")
        c.add_item(gallery)
    host_link = f"[{md(host['roblox_name'])}]({profile_url(host)}) | <@{host['discord_id']}>"
    if t.get("panel"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://tryout_info.png")
        c.add_item(gallery)
        host_text = f"**Host:** {host_link}"
    else:                       # plain text if the picture could not be drawn
        host_text = (f"**Host:** {host_link}\n> **Region:** `{t.get('region', '-')}`\n"
                     f"> **Duration:** `{t['minutes']} minutes`\n> **Status:** `{STATUS_TEXT[t['status']]}`")
    c.add_item(discord.ui.Section(discord.ui.TextDisplay(host_text),
                                  accessory=TryoutButton("result", t["channel_id"])))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(f"### Participants `{len(t['players'])}/{TRYOUT_MAX}`"
                                      + ("" if t["players"] else "\n> Waiting for players to join.")))
    # Discord allows 40 parts per card, so the first 6 get a picture and the rest are listed with links.
    for p in t["players"][:6]:
        rank = t["results"].get(str(p["discord_id"]), "No result yet")
        body = discord.ui.TextDisplay(
            f"**[{md(p['roblox_display'])}]({profile_url(p)})**\n[@{md(p['roblox_name'])}]({profile_url(p)}) | <@{p['discord_id']}>\n"
            f"-# {rank}")
        if p.get("avatar"):
            c.add_item(discord.ui.Section(body, accessory=discord.ui.Thumbnail(p["avatar"])))
        else:
            c.add_item(body)
    rest = []
    for p in t["players"][6:]:
        rank = t["results"].get(str(p["discord_id"]))
        rest.append(f"> [{md(p['roblox_display'])}]({profile_url(p)}) · [@{md(p['roblox_name'])}]({profile_url(p)}) | <@{p['discord_id']}>"
                    + (f" - **{rank}**" if rank else ""))
    if rest:
        c.add_item(discord.ui.TextDisplay("\n".join(rest)))
    if is_open:
        timeline = (f"**Live Timer:** <t:{t['created']}:R>  |  "
                    f"**Scheduled End:** <t:{t['created'] + t['minutes'] * 60}:t>")
    else:
        timeline = f"**Duration:** `{fmt_duration(t['ended_at'] - t['created'])}`"
    c.add_item(discord.ui.Separator())
    if t.get("vc_id"):
        timeline += f"\n**Voice:** <#{t['vc_id']}>"
        url = f"https://discord.com/channels/{t['guild_id']}/{t['vc_id']}"
        c.add_item(discord.ui.Section(discord.ui.TextDisplay(timeline),
                                      accessory=discord.ui.Button(label="Join VC", url=url)))
    else:
        c.add_item(discord.ui.TextDisplay(timeline))
    cid = t["channel_id"]
    all_ranked = bool(t["players"]) and all(
        bool(t["results"].get(str(p["discord_id"]))) for p in t["players"]
    )
    if is_open:
        acts = ("server", "prof", "end")
    elif all_ranked:
        c.add_item(discord.ui.TextDisplay("**All participant results are recorded.**"))
        acts = ("prof", "delete")
    else:
        acts = ("prof",)
    add_buttons(c, [TryoutButton(a, cid) for a in acts])
    view.add_item(c)
    return view


def tryout_announce_view(t):
    is_open = t["status"] == "open" and not t.get("deleted")
    view = discord.ui.LayoutView(timeout=None)
    if is_open and t.get("ping_role"):
        view.add_item(discord.ui.TextDisplay(f"<@&{t['ping_role']}>"))
    c = discord.ui.Container(accent_colour=TRYOUT_COLOUR if is_open else GREY)
    c.add_item(discord.ui.TextDisplay(f"## {t.get('region', '')} Tryout #{t['number']:03d} "
                                      + ("Is Open" if is_open else "Closed")))
    if t.get("announce_banner"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://tryout-anncs.gif")
        c.add_item(gallery)
    c.add_item(discord.ui.Separator())
    if t.get("deleted"):
        c.add_item(discord.ui.TextDisplay(
            f"> **Host:** <@{t['host']['discord_id']}>\n> **Duration:** `{t['minutes']} minutes`"))
    else:
        c.add_item(discord.ui.TextDisplay(
            f"> **Host:** <@{t['host']['discord_id']}>\n> **Region:** `{t.get('region', '-')}`\n"
            f"> **Duration:** `{t['minutes']} minutes`\n> **Started:** <t:{t['created']}:R>"))
    players = t["players"]
    slots = max(0, TRYOUT_MAX - len(players))
    listing = "\n".join(
        f"> [{md(p['roblox_name'])}]({profile_url(p)}) · <@{p['discord_id']}>"
        for p in players
    ) or ("> No participants." if t.get("deleted") else "> Waiting for players to join.")
    if t.get("deleted"):
        c.add_item(discord.ui.TextDisplay(f"### Participants\n{listing}"))
    else:
        c.add_item(discord.ui.TextDisplay(
            f"### Participants `{len(players)}/{TRYOUT_MAX}`\n{listing}\n**Slots left:** `{slots}`"))
    if is_open and slots:
        add_buttons(c, [TryoutButton("join", t["channel_id"]),
                        MatchSpectateButton(t["guild_id"], "tryout", t["number"])])
    elif is_open:
        c.add_item(discord.ui.TextDisplay("-# This tryout is full."))
        add_buttons(c, [MatchSpectateButton(t["guild_id"], "tryout", t["number"])])
    view.add_item(c)
    return view


async def refresh_tryout_announce(t):
    if not t.get("announce_channel") or not t.get("announce_msg"):
        return
    try:
        channel = await get_channel_safe(t["announce_channel"])
        if not channel:
            return
        message = await channel.fetch_message(t["announce_msg"])
        attachments = [a for a in message.attachments if a.filename != "tryout.gif"]
        if TRYOUT_ANNOUNCE_GIF and not any(a.filename == "tryout-anncs.gif" for a in attachments):
            attachments.append(discord.File(TRYOUT_ANNOUNCE_GIF, filename="tryout-anncs.gif"))
        t["announce_banner"] = bool(TRYOUT_ANNOUNCE_GIF)
        await message.edit(view=tryout_announce_view(t), attachments=attachments, allowed_mentions=NO_PING)
    except discord.HTTPException as exc:
        print(f"Could not refresh tryout announcement: {exc!r}")


async def refresh_tryout(t):
    try:
        async with _TRYOUT_DRAW_LOCK:
            channel = bot.get_channel(t["channel_id"]) or await bot.fetch_channel(t["channel_id"])
            message = await channel.fetch_message(t["message_id"])
            panel = await tryout_info_file(t)
            t["panel"] = panel is not None
            kept = [f for f in message.attachments if f.filename not in ("tryout_info.png", "tryout.gif")]
            if TRYOUT_GIF and not any(f.filename == "tryout-ticket.gif" for f in kept):
                kept.append(discord.File(TRYOUT_GIF, filename="tryout-ticket.gif"))
            t["banner"] = bool(TRYOUT_GIF)
            await message.edit(view=tryout_view(t), attachments=kept + ([panel] if panel else []),
                               allowed_mentions=NO_PING)
            await refresh_tryout_announce(t)
    except discord.HTTPException as exc:
        print(f"Could not refresh the tryout ticket: {exc!r}")


async def create_tryout(guild, host, server, minutes, region):
    n = next_guild_ticket_number(guild.id, "tryout")
    if not tryout_ping_role(guild, region):
        try:
            await guild.create_role(name=f"{region} Tryout Ping", reason="Rivalz regional ping")
        except discord.HTTPException as exc:
            print(f"Could not create the {region} ping role: {exc!r}")
    cat_id = gcfg(guild.id)["cat"].get("tickets")
    category = guild.get_channel(cat_id) if cat_id else None
    member = guild.get_member(host["discord_id"]) or await guild.fetch_member(host["discord_id"])
    staff = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
    hidden = discord.PermissionOverwrite(view_channel=False)
    text_ow = {guild.default_role: hidden,
               guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                                     embed_links=True, read_message_history=True, attach_files=True)}
    voice_ow = {guild.default_role: hidden,
                guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True)}
    for who in (member, staff):
        if who:
            text_ow[who] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                       read_message_history=True, attach_files=True)
            voice_ow[who] = player_voice_overwrite(guild)
    channel = vc = None
    try:
        channel = await guild.create_text_channel(f"tryout-{n:03d}", category=category, overwrites=text_ow,
                                                  reason="Rivalz tryout ticket")
        try:
            vc = await guild.create_voice_channel(f"Tryout {n:03d}", category=category, overwrites=voice_ow,
                                                  reason="Rivalz tryout voice channel")
        except discord.HTTPException as exc:
            print(f"Could not create the tryout voice channel: {exc!r}")
        t = {"number": n, "guild_id": guild.id, "channel_id": channel.id, "vc_id": vc.id if vc else None,
             "host": host, "server": server, "minutes": minutes, "region": region,
             "ping_role": getattr(tryout_ping_role(guild, region), "id", None), "created": int(time.time()), "ended_at": None,
             "status": "open", "players": [], "results": {}, "message_id": None,
             "announce_channel": None, "announce_msg": None}
        t["banner"] = bool(TRYOUT_GIF)
        panel = await tryout_info_file(t)
        t["panel"] = panel is not None
        files = [discord.File(TRYOUT_GIF, filename="tryout-ticket.gif")] if t["banner"] else []
        files += [panel] if panel else []
        msg = await channel.send(view=tryout_view(t), files=files, allowed_mentions=discord.AllowedMentions(
            everyone=False, roles=False, users=True))
    except Exception:
        for made in (channel, vc):
            if made:
                try:
                    await made.delete(reason="Rivalz tryout failed")
                except discord.HTTPException:
                    pass
        raise
    t["message_id"] = msg.id
    tryout_tickets()[str(channel.id)] = t
    store.save()

    chan = guild.get_channel(cfg_channel_id(guild.id, "tryout_anncs") or TRYOUT_CHANNEL_ID)
    if isinstance(chan, discord.TextChannel):
        try:
            t["announce_banner"] = bool(TRYOUT_ANNOUNCE_GIF)
            media = {"file": discord.File(TRYOUT_ANNOUNCE_GIF, filename="tryout-anncs.gif")} if TRYOUT_ANNOUNCE_GIF else {}
            role = guild.get_role(t["ping_role"]) if t["ping_role"] else None
            sent = await send_role_ping(chan, role, view=tryout_announce_view(t), **media)
            t["announce_channel"], t["announce_msg"] = chan.id, sent.id
            store.save()
            await notify_ping_preferences(chan, guild.id, "region:" + region, sent.jump_url)
        except discord.HTTPException as exc:
            print(f"Could not announce the tryout: {exc!r}")
    await tryout_log(t, "Opened")
    return channel, t


class TryoutSetupModal(discord.ui.Modal):
    def __init__(self, prof: dict):
        super().__init__(title="Tryout Setup", timeout=600)
        self.username = discord.ui.TextInput(default=prof.get("roblox_name") or None, min_length=3, max_length=20)
        self.server = discord.ui.TextInput(placeholder="Roblox server link", min_length=10, max_length=400)
        self.duration = discord.ui.TextInput(default="30", min_length=1, max_length=4)
        self.region = discord.ui.Select(placeholder="Choose a region", options=[
            discord.SelectOption(label=f"{r} Tryout Ping", value=r) for r in TRYOUT_REGIONS])
        self.add_item(discord.ui.Label(text="Roblox Username", component=self.username))
        self.add_item(discord.ui.Label(text="Region", component=self.region))
        self.add_item(discord.ui.Label(text="Server Link", component=self.server))
        self.add_item(discord.ui.Label(text="Duration (minutes)", component=self.duration))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not is_tryout_host(interaction.user):
            return await notice(interaction, "Not Allowed", f"> Only <@&{TRYOUT_HOST_ROLE_ID}> can host tryouts.")
        raw = self.duration.value.strip()
        if not raw.isdecimal() or not 1 <= int(raw) <= 1440:
            return await notice(interaction, "Invalid Duration", "> Enter 1 to 1440 minutes.")
        server = parse_server_link(self.server.value)
        if not server:
            return await notice(interaction, "Invalid Server Link", SERVER_HELP)
        rb = await bot.roblox.user_by_name(self.username.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found.")
        squad_save_profile(interaction.user.id, rb)
        try:
            host = await tryout_player(interaction.user.id, roblox_of(interaction.user.id))
            channel, t = await create_tryout(interaction.guild, host, server, int(raw), self.region.values[0])
        except Exception as exc:
            print(f"Tryout creation failed: {exc!r}")
            return await notice(interaction, "Ticket Failed", "> Check my Manage Channels and Manage Roles permissions.")
        lines = [f"> Your ticket is ready: {channel.mention}"]
        if not t["announce_msg"]:
            lines.append(f"> I could not post in <#{TRYOUT_CHANNEL_ID}>. Check my permissions there.")
        if not t["ping_role"]:
            lines.append(f"> No role named `{t['region']} Tryout Ping` was found, so nobody was pinged.")
        await interaction.followup.send(view=build_card("Tryout Opened", [lines], accent=GREEN), ephemeral=True)
        try:
            await ensure_rank_roles(interaction.guild)
        except discord.HTTPException as exc:
            print(f"Could not create the rank roles: {exc!r}")

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TryoutSetupModal error: {error!r}")


async def open_tryout_setup(interaction):
    if not is_tryout_host(interaction.user):
        return await notice(interaction, "Not Allowed", f"> Only <@&{TRYOUT_HOST_ROLE_ID}> can host tryouts.")
    await interaction.response.send_modal(TryoutSetupModal(store.d["profiles"].get(str(interaction.user.id), {})))


async def add_tryout_player(interaction, cid: int):
    """interaction must already be deferred (ephemeral)."""
    async with _TRYOUT_LOCK:
        t = tryout_tickets().get(str(cid))
        if not t or t["status"] != "open":
            return await notice(interaction, "Tryout Closed", "> This tryout is no longer open.", accent=GREY)
        user = interaction.user
        if user.id == t["host"]["discord_id"]:
            return await notice(interaction, "Host", "> You are hosting this tryout.", accent=GREY)
        joined = any(p["discord_id"] == user.id for p in t["players"])
        if not joined and len(t["players"]) >= TRYOUT_MAX:
            return await notice(interaction, "Tryout Full", "> There are no slots left.", accent=GREY)
        next_at = tryout_next_apply(t["guild_id"], user.id)
        if not joined and next_at > time.time():
            return await notice(interaction, "Re-Apply Later", f"> You can re-apply <t:{next_at}:R>.")
        channel = interaction.guild.get_channel(cid)
        vc = interaction.guild.get_channel(t["vc_id"]) if t.get("vc_id") else None
        if not channel:
            return await notice(interaction, "Tryout Closed", "> The ticket no longer exists.", accent=GREY)
        try:
            await channel.set_permissions(user, view_channel=True, send_messages=True,
                                          read_message_history=True, attach_files=True)
            if vc:
                await vc.set_permissions(user, overwrite=player_voice_overwrite(interaction.guild))
        except discord.HTTPException as exc:
            print(f"Could not give tryout access: {exc!r}")
            return await notice(interaction, "Could Not Join", "> Ask staff to check my channel permissions.")
        if not joined:
            t["players"].append(await tryout_player(user.id, roblox_of(user.id)))
        else:       # joining again updates the username
            i = next(i for i, p in enumerate(t["players"]) if p["discord_id"] == user.id)
            t["players"][i] = await tryout_player(user.id, roblox_of(user.id))
        store.save()
    await refresh_tryout(t)
    await interaction.followup.send(view=build_card(
        "Tryout Joined", [f"> The ticket is open to you: {channel.mention}"], accent=GREEN), ephemeral=True)


class TryoutNameModal(discord.ui.Modal):
    def __init__(self, cid: int, saved: str = None):
        super().__init__(title="Join Tryout", timeout=600)
        self.cid = cid
        self.username = discord.ui.TextInput(default=saved, min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Roblox Username", component=self.username))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        rb = await bot.roblox.user_by_name(self.username.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found.")
        squad_save_profile(interaction.user.id, rb)
        await add_tryout_player(interaction, self.cid)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TryoutNameModal error: {error!r}")


class TryoutResultModal(discord.ui.Modal):
    def __init__(self, t, names: dict):
        super().__init__(title="Tryout Result", timeout=600)
        self.cid = t["channel_id"]
        self.player = discord.ui.Select(placeholder="Choose a participant", options=[
            discord.SelectOption(label=names[p["discord_id"]][:100], value=str(p["discord_id"]),
                                 description=t["results"].get(str(p["discord_id"]), "No result yet"))
            for p in t["players"]])
        self.tier = discord.ui.Select(placeholder="Choose their tier",
                                      options=[discord.SelectOption(label=r, value=r) for r in TRYOUT_TIERS])
        self.form = discord.ui.Select(placeholder="Strong, Stable or Weak",
                                      options=[discord.SelectOption(label=r, value=r) for r in TRYOUT_FORMS])
        self.add_item(discord.ui.Label(text="Participant", component=self.player))
        self.add_item(discord.ui.Label(text="Tier", component=self.tier))
        self.add_item(discord.ui.Label(text="Strength", component=self.form))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        t = tryout_tickets().get(str(self.cid))
        if not t or interaction.user.id != t["host"]["discord_id"]:
            return await notice(interaction, "Not Allowed", "> Only the tryout host can add results.")
        uid, rank = int(self.player.values[0]), f"{self.tier.values[0]} | {self.form.values[0]} |"
        try:
            roles = await ensure_rank_roles(interaction.guild)
            member = await interaction.guild.fetch_member(uid)
            old = [r for r in member.roles if r in roles.values() and r != roles[rank]]
            if old:
                await member.remove_roles(*old, reason="Rivalz tryout result")
            await member.add_roles(roles[rank], reason="Rivalz tryout result")
        except discord.HTTPException as exc:
            print(f"Could not give the rank role: {exc!r}")
            return await notice(interaction, "Role Failed",
                                "> Is the player still here? My role must be above the rank roles.")
        t["results"][str(uid)] = rank
        record_tryout_result(t["guild_id"], uid)
        store.save()
        player = next((p for p in t["players"] if p["discord_id"] == uid), None)
        if player:
            await publish_tryout_result(t, player, rank, roles[rank].id, member.name)
        await refresh_tryout(t)
        left = sum(1 for p in t["players"] if str(p["discord_id"]) not in t["results"])
        await interaction.followup.send(f"Saved: <@{uid}> is **{rank}**. {left} participant(s) left.",
                                        ephemeral=True, allowed_mentions=NO_PING)
        if t["status"] != "open" and not left and not t.get("delete_offered"):
            t["delete_offered"] = True
            store.save()
            await interaction.channel.send(view=build_card(
                "All Results Added", ["> Every participant has a rank. You can delete this ticket now."],
                accent=GREEN, buttons=[TryoutButton("delete", self.cid)]))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TryoutResultModal error: {error!r}")


class TryoutButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"rv:try:(?P<act>join|server|prof|end|result|delete):(?P<cid>\d+)"):
    LOOK = {"join": ("Join Tryout", discord.ButtonStyle.success),
            "server": ("Join", discord.ButtonStyle.success),
            "prof": ("Open Profile", discord.ButtonStyle.secondary),
            "end": ("End", discord.ButtonStyle.danger),
            "result": ("Add Result", discord.ButtonStyle.primary),
            "delete": ("Delete Ticket", discord.ButtonStyle.danger)}

    def __init__(self, act: str, cid: int):
        label, style = self.LOOK[act]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"rv:try:{act}:{cid}"))
        self.act, self.cid = act, int(cid)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"], int(match["cid"]))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TryoutButton({self.act}) error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        t = tryout_tickets().get(str(self.cid))
        if not t:
            return await notice(interaction, "Tryout Closed", "> This tryout no longer exists.", accent=GREY)
        if not await guard(interaction, t["guild_id"]):
            return
        act, user = self.act, interaction.user
        if act in ("end", "result") and user.id != t["host"]["discord_id"]:
            return await notice(interaction, "Not Allowed", "> Only the tryout host can end it or add results.")
        if act == "join":
            if t["status"] != "open":
                return await notice(interaction, "Tryout Closed", "> This tryout has ended.", accent=GREY)
            saved = (roblox_of(user.id) or {}).get("roblox_name")
            return await interaction.response.send_modal(TryoutNameModal(self.cid, saved))
        if act == "server":
            return await interaction.response.send_message(view=build_card(
                "Join Tryout Server", ["> Tap **Open Roblox** to join."], accent=GREEN, timeout=600,
                buttons=[discord.ui.Button(label="Open Roblox", url=server_url(t["server"]))]), ephemeral=True)
        if act == "prof":
            people = [t["host"]] + t["players"]
            return await interaction.response.send_message(view=build_card(
                "Open Profile", ["> Choose whose Roblox profile you want to open."],
                buttons=profile_buttons(people), timeout=600), ephemeral=True)
        if not can_run_tryout(t, user):
            return await notice(interaction, "Not Allowed", "> Only the tryout host or staff can do that.")
        if act == "end":
            if t["status"] != "open":
                return await notice(interaction, "Already Ended", "> This tryout has already ended.")
            t["status"], t["ended_at"] = "ended", int(time.time())
            store.save()
            await interaction.response.defer()
            await refresh_tryout(t)
            await tryout_log(t, "Closed", by_id=user.id)
            if t.get("announce_msg"):
                chan = await get_channel_safe(t["announce_channel"])
                if chan:
                    try:
                        await chan.get_partial_message(t["announce_msg"]).edit(view=tryout_announce_view(t))
                    except discord.HTTPException:
                        pass
            done = all(str(p["discord_id"]) in t["results"] for p in t["players"])
            text = ("> Nobody joined, so there are no results to add." if not t["players"]
                    else "> All results are recorded." if done
                    else "> Press **Add Result** for the remaining participants.")
            return await interaction.followup.send(view=build_card(
                "Tryout Ended", [f"> <@{t['host']['discord_id']}>", text], accent=GREY,
                buttons=[TryoutButton("delete" if done else "result", self.cid)]))
        if t["status"] == "open" and act != "result":
            return await notice(interaction, "Not Ready", "> End the tryout first.")
        if act == "result":
            if not t["players"]:
                return await notice(interaction, "No Participants", "> Nobody joined this tryout.", accent=GREY)
            names = {}
            for p in t["players"]:
                m = interaction.guild.get_member(p["discord_id"])
                names[p["discord_id"]] = f"{m.display_name if m else 'Player'} (@{p['roblox_name']})"
            return await interaction.response.send_modal(TryoutResultModal(t, names))
        missing = [p for p in t["players"] if str(p["discord_id"]) not in t["results"]]
        if missing and not is_staff(user):
            return await notice(interaction, "Results Missing", f"> {len(missing)} participant(s) still need a result.")
        await interaction.response.send_message("Deleting this tryout in 5 seconds.")
        archive = store.d.setdefault("tryout_archive", [])
        archive.append(dict(t))
        await refresh_tryout_announce(dict(t, deleted=True))
        await tryout_log(t, "Deleted", by_id=user.id)
        del archive[:-300]
        tryout_tickets().pop(str(self.cid), None)
        store.save()
        await asyncio.sleep(5)
        for chan_id in (t.get("vc_id"), self.cid):
            chan = interaction.guild.get_channel(chan_id) if chan_id else None
            if chan:
                try:
                    await chan.delete(reason="Rivalz tryout deleted")
                except discord.HTTPException:
                    pass


# ============================================================ Training (works like Tryouts, but with no ranks or results)
TRAINING_HOST_ROLE_ID = env_int("TRAINING_HOST_ROLE_ID", TRYOUT_HOST_ROLE_ID)   # tryout hosts can host trainings
TRAINING_CHANNEL_ID = env_int("TRAINING_ANNOUNCE_CHANNEL_ID", 0)   # 0 = use / create #training-anncs
TRAINING_LOG_CHANNEL_ID = env_int("TRAINING_LOG_CHANNEL_ID", 0)    # 0 = use / create #training-logs
TRAINING_MAX = TRYOUT_MAX
TRAINING_GIF = find_asset("training.gif")   # ticket + announcement banner (put training.gif next to main.py)
_TRAINING_LOCK = asyncio.Lock()
_TRAINING_DRAW_LOCK = asyncio.Lock()
_TRAINING_CHANNEL_LOCK = asyncio.Lock()


def training_tickets() -> dict:
    return store.d.setdefault("training_tickets", {})


def training_archive() -> dict:
    return store.d.setdefault("training_archive", {})


def is_training_host(user) -> bool:
    return is_owner(user) or any(r.id == TRAINING_HOST_ROLE_ID for r in getattr(user, "roles", []))


def can_run_training(t, user) -> bool:
    return user.id == t["host"]["discord_id"] or is_staff(user)


def training_ping_role(guild, region):
    return discord.utils.find(lambda r: r.name.lower() == f"{region} Training Ping".lower(), guild.roles)


async def training_channel(guild, key: str):
    """key is "training_anncs" or "training_log". Creates the channel if the server does not have it yet."""
    async with _TRAINING_CHANNEL_LOCK:
        fixed = TRAINING_CHANNEL_ID if key == "training_anncs" else TRAINING_LOG_CHANNEL_ID
        name = "training-anncs" if key == "training_anncs" else "training-logs"
        chs = gcfg(guild.id)["ch"]
        for cid in (fixed, chs.get(key)):
            chan = guild.get_channel(cid) if cid else None
            if isinstance(chan, discord.TextChannel):
                chs[key] = chan.id
                return chan
        chan = discord.utils.find(lambda c: c.name.casefold() == name, guild.text_channels)
        if chan is None:
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(
                    view_channel=key == "training_anncs", send_messages=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                                      attach_files=True, read_message_history=True)}
            staff = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
            if staff and key == "training_log":
                overwrites[staff] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
            main_id = gcfg(guild.id)["cat"].get("main")
            try:
                chan = await guild.create_text_channel(
                    name, category=guild.get_channel(main_id) if main_id else None,
                    overwrites=overwrites, reason="Rivalz training setup")
            except discord.HTTPException as exc:
                print(f"Could not create #{name}: {exc!r}")
                return None
        chs[key] = chan.id
        store.save()
        return chan


async def training_log(t, event, by_id=None, archive_key=None):
    try:
        guild = bot.get_guild(t["guild_id"])
        chan = await training_channel(guild, "training_log") if guild else None
        if not chan:
            return

        def box(p):
            name = f"{p['roblox_name']} (Display: {p.get('roblox_display') or p['roblox_name']})"
            return f"`{name.replace('`', '')}`"

        people = "\n".join(f"> {box(p)} <@{p['discord_id']}>" for p in t["players"]) or "> No participants"
        times = [f"**Created:** <t:{t['created']}:F>"]
        if t.get("ended_at"):
            times.append(f"**Closed:** <t:{t['ended_at']}:F>")
            times.append(f"**Duration:** `{fmt_duration(t['ended_at'] - (t.get('started') or t['created']))}`")
        deleted = event.startswith("Deleted")
        if deleted:
            times.append(f"**Deleted:** <t:{int(time.time())}:F>")
        sections = [f"**Host:** <@{t['host']['discord_id']}>\n**Host Roblox:** {box(t['host'])}\n"
                    f"**Region:** {t['region']}\n**Participants:** {len(t['players'])}/{TRAINING_MAX}",
                    "\n".join(times)]
        if by_id:
            sections.append(f"**{event} by:** <@{by_id}>")
        sections.append(people)
        buttons = []
        if not deleted:
            buttons.append(discord.ui.Button(
                label="Open Ticket", url=f"https://discord.com/channels/{t['guild_id']}/{t['channel_id']}"))
        elif archive_key:
            buttons.append(TrainingReopenButton(archive_key))
        await send_to(chan.id, build_card(f"Training #{t['number']:03d} {event}", sections,
                                          accent=GREY, buttons=buttons or None))
    except Exception as exc:
        print(f"Training log failed: {exc!r}")


async def training_info_file(t):
    try:
        url, pic = t["host"].get("avatar"), None
        if url:
            pic = _DUEL_AVATAR_CACHE.get(url)
            if not pic:
                try:
                    pic = await asyncio.wait_for(download_bytes(url, 5_000_000), timeout=4)
                except asyncio.TimeoutError:
                    pic = None
        data = await asyncio.to_thread(render_tryout_info, t, pic, "Training Info", TRAINING_MAX)
        return discord.File(io.BytesIO(data), filename="training_info.png")
    except Exception as exc:
        print(f"Could not render the training panel: {exc!r}")
        return None


def training_view(t):
    host, is_open = t["host"], t["status"] == "open"
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=TRYOUT_COLOUR if is_open else GREY)
    title = discord.ui.TextDisplay(f"## Training Ticket #{t['number']:03d}")
    if is_open:
        c.add_item(discord.ui.Section(title, accessory=TicketEditButton("training", t["channel_id"])))
    else:
        c.add_item(title)
    if t.get("banner"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://training-ticket.gif")
        c.add_item(gallery)
    host_text = f"**Host:** [{md(host['roblox_name'])}]({profile_url(host)}) | <@{host['discord_id']}>"
    if t.get("panel"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://training_info.png")
        c.add_item(gallery)
    else:
        host_text += (f"\n> **Region:** `{t.get('region', '-')}`\n> **Duration:** `{t['minutes']} minutes`\n"
                      f"> **Status:** `{STATUS_TEXT[t['status']]}`")
    c.add_item(discord.ui.TextDisplay(host_text))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(f"### Participants `{len(t['players'])}/{TRAINING_MAX}`"
                                      + ("" if t["players"] else "\n> Waiting for players to join.")))
    for p in t["players"][:6]:
        body = discord.ui.TextDisplay(
            f"**[{md(p['roblox_display'])}]({profile_url(p)})**\n"
            f"[@{md(p['roblox_name'])}]({profile_url(p)}) | <@{p['discord_id']}>")
        if p.get("avatar"):
            c.add_item(discord.ui.Section(body, accessory=discord.ui.Thumbnail(p["avatar"])))
        else:
            c.add_item(body)
    rest = [f"> [{md(p['roblox_display'])}]({profile_url(p)}) · [@{md(p['roblox_name'])}]({profile_url(p)}) "
            f"| <@{p['discord_id']}>" for p in t["players"][6:]]
    if rest:
        c.add_item(discord.ui.TextDisplay("\n".join(rest)))
    if is_open:
        started = t.get("started") or t["created"]
        timeline = (f"**Live Timer:** <t:{started}:R>  |  "
                    f"**Scheduled End:** <t:{started + t['minutes'] * 60}:t>")
    else:
        timeline = f"**Duration:** `{fmt_duration(t['ended_at'] - (t.get('started') or t['created']))}`"
    c.add_item(discord.ui.Separator())
    if t.get("vc_id"):
        timeline += f"\n**Voice:** <#{t['vc_id']}>"
        c.add_item(discord.ui.Section(discord.ui.TextDisplay(timeline), accessory=discord.ui.Button(
            label="Join VC", url=f"https://discord.com/channels/{t['guild_id']}/{t['vc_id']}")))
    else:
        c.add_item(discord.ui.TextDisplay(timeline))
    acts = ("server", "prof", "end") if is_open else ("prof", "delete")
    add_buttons(c, [TrainingButton(a, t["channel_id"]) for a in acts])
    view.add_item(c)
    return view


def training_announce_view(t):
    is_open = t["status"] == "open" and not t.get("deleted")
    view = discord.ui.LayoutView(timeout=None)
    if is_open and t.get("ping_role"):
        view.add_item(discord.ui.TextDisplay(f"<@&{t['ping_role']}>"))
    c = discord.ui.Container(accent_colour=TRYOUT_COLOUR if is_open else GREY)
    c.add_item(discord.ui.TextDisplay(f"## {t.get('region', '')} Training #{t['number']:03d} "
                                      + ("Is Open" if is_open else "Closed")))
    if t.get("announce_banner"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://training-anncs.gif")
        c.add_item(gallery)
    c.add_item(discord.ui.Separator())
    info = f"> **Host:** <@{t['host']['discord_id']}>\n"
    if not t.get("deleted"):
        info += f"> **Region:** `{t.get('region', '-')}`\n"
    info += f"> **Duration:** `{t['minutes']} minutes`"
    if not t.get("deleted"):
        info += f"\n> **Started:** <t:{t.get('started') or t['created']}:R>"
    c.add_item(discord.ui.TextDisplay(info))
    players = t["players"]
    slots = max(0, TRAINING_MAX - len(players))
    listing = "\n".join(f"> [{md(p['roblox_name'])}]({profile_url(p)}) · <@{p['discord_id']}>"
                        for p in players) or ("> No participants." if t.get("deleted")
                                              else "> Waiting for players to join.")
    if t.get("deleted"):
        c.add_item(discord.ui.TextDisplay(f"### Participants\n{listing}"))
    else:
        c.add_item(discord.ui.TextDisplay(
            f"### Participants `{len(players)}/{TRAINING_MAX}`\n{listing}\n**Slots left:** `{slots}`"))
    if is_open:
        buttons = [MatchSpectateButton(t["guild_id"], "training", t["number"])]
        if slots:
            buttons.insert(0, TrainingButton("join", t["channel_id"]))
        else:
            c.add_item(discord.ui.TextDisplay("-# This training is full."))
        add_buttons(c, buttons)
    view.add_item(c)
    return view


async def refresh_training_announce(t):
    if not t.get("announce_channel") or not t.get("announce_msg"):
        return
    try:
        channel = await get_channel_safe(t["announce_channel"])
        if not channel:
            return
        message = await channel.fetch_message(t["announce_msg"])
        attachments = list(message.attachments)
        if TRAINING_GIF and not any(a.filename == "training-anncs.gif" for a in attachments):
            attachments.append(discord.File(TRAINING_GIF, filename="training-anncs.gif"))
        t["announce_banner"] = bool(TRAINING_GIF)
        await message.edit(view=training_announce_view(t), attachments=attachments, allowed_mentions=NO_PING)
    except discord.HTTPException as exc:
        print(f"Could not refresh training announcement: {exc!r}")


async def refresh_training(t):
    try:
        async with _TRAINING_DRAW_LOCK:
            channel = bot.get_channel(t["channel_id"]) or await bot.fetch_channel(t["channel_id"])
            message = await channel.fetch_message(t["message_id"])
            panel = await training_info_file(t)
            t["panel"] = panel is not None
            kept = [f for f in message.attachments if f.filename != "training_info.png"]
            if TRAINING_GIF and not any(f.filename == "training-ticket.gif" for f in kept):
                kept.append(discord.File(TRAINING_GIF, filename="training-ticket.gif"))
            t["banner"] = bool(TRAINING_GIF)
            await message.edit(view=training_view(t), attachments=kept + ([panel] if panel else []),
                               allowed_mentions=NO_PING)
            await refresh_training_announce(t)
    except discord.HTTPException as exc:
        print(f"Could not refresh the training ticket: {exc!r}")


async def open_training_channels(guild, t):
    """Creates the text + voice channel for a new or re-opened training and posts the ticket card."""
    n = t["number"]
    cat_id = gcfg(guild.id)["cat"].get("tickets")
    category = guild.get_channel(cat_id) if cat_id else None
    staff = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
    hidden = discord.PermissionOverwrite(view_channel=False)
    text_ow = {guild.default_role: hidden,
               guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                                     embed_links=True, read_message_history=True, attach_files=True)}
    voice_ow = {guild.default_role: hidden,
                guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True)}
    people = [staff]
    for p in [t["host"], *t["players"]]:
        try:
            people.append(guild.get_member(p["discord_id"]) or await guild.fetch_member(p["discord_id"]))
        except discord.NotFound:
            pass   # they left the server
    for who in people:
        if who:
            text_ow[who] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                       read_message_history=True, attach_files=True)
            voice_ow[who] = player_voice_overwrite(guild)
    channel = vc = None
    try:
        channel = await guild.create_text_channel(f"training-{n:03d}", category=category, overwrites=text_ow,
                                                  reason="Rivalz training ticket")
        try:
            vc = await guild.create_voice_channel(f"Training {n:03d}", category=category, overwrites=voice_ow,
                                                  reason="Rivalz training voice channel")
        except discord.HTTPException as exc:
            print(f"Could not create the training voice channel: {exc!r}")
        t["channel_id"], t["vc_id"] = channel.id, vc.id if vc else None
        t["banner"] = bool(TRAINING_GIF)
        panel = await training_info_file(t)
        t["panel"] = panel is not None
        files = [discord.File(TRAINING_GIF, filename="training-ticket.gif")] if t["banner"] else []
        files += [panel] if panel else []
        msg = await channel.send(view=training_view(t), files=files, allowed_mentions=discord.AllowedMentions(
            everyone=False, roles=False, users=True))
    except Exception:
        for made in (channel, vc):
            if made:
                try:
                    await made.delete(reason="Rivalz training failed")
                except discord.HTTPException:
                    pass
        raise
    t["message_id"] = msg.id
    training_tickets()[str(channel.id)] = t
    store.save()
    return channel


async def create_training(guild, host, server, minutes, region):
    n = next_guild_ticket_number(guild.id, "training")
    if not training_ping_role(guild, region):
        try:
            await guild.create_role(name=f"{region} Training Ping", reason="Rivalz regional ping")
        except discord.HTTPException as exc:
            print(f"Could not create the {region} training ping role: {exc!r}")
    t = {"mode": "training", "number": n, "guild_id": guild.id, "channel_id": None, "vc_id": None,
         "host": host, "server": server, "minutes": minutes, "region": region,
         "ping_role": getattr(training_ping_role(guild, region), "id", None), "created": int(time.time()),
         "ended_at": None, "status": "open", "players": [], "message_id": None,
         "announce_channel": None, "announce_msg": None}
    channel = await open_training_channels(guild, t)
    chan = await training_channel(guild, "training_anncs")
    if chan:
        try:
            t["announce_banner"] = bool(TRAINING_GIF)
            media = {"file": discord.File(TRAINING_GIF, filename="training-anncs.gif")} if TRAINING_GIF else {}
            role = guild.get_role(t["ping_role"]) if t["ping_role"] else None
            sent = await send_role_ping(chan, role, view=training_announce_view(t), **media)
            t["announce_channel"], t["announce_msg"] = chan.id, sent.id
            store.save()
            await notify_ping_preferences(chan, guild.id, "trregion:" + region, sent.jump_url)
        except discord.HTTPException as exc:
            print(f"Could not announce the training: {exc!r}")
    await training_log(t, "Opened")
    return channel, t


def archive_training(t) -> str:
    """Moves a ticket out of the live list and returns the key its Re-Open button uses."""
    training_tickets().pop(str(t["channel_id"]), None)
    archive = training_archive()
    key = os.urandom(4).hex()
    archive[key] = dict(t, status="ended", ended_at=t.get("ended_at") or int(time.time()))
    while len(archive) > 300:
        archive.pop(next(iter(archive)))
    store.save()
    return key


class TrainingSetupModal(discord.ui.Modal):
    def __init__(self, prof: dict):
        super().__init__(title="Training Setup", timeout=600)
        self.username = discord.ui.TextInput(default=prof.get("roblox_name") or None, min_length=3, max_length=20)
        self.server = discord.ui.TextInput(placeholder="Roblox server link", min_length=10, max_length=400)
        self.duration = discord.ui.TextInput(default="30", min_length=1, max_length=4)
        self.region = discord.ui.Select(placeholder="Choose a region", options=[
            discord.SelectOption(label=f"{r} Training Ping", value=r) for r in TRYOUT_REGIONS])
        self.add_item(discord.ui.Label(text="Roblox Username", component=self.username))
        self.add_item(discord.ui.Label(text="Region", component=self.region))
        self.add_item(discord.ui.Label(text="Server Link", component=self.server))
        self.add_item(discord.ui.Label(text="Duration (minutes)", component=self.duration))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not is_training_host(interaction.user):
            return await notice(interaction, "Not Allowed", f"> Only <@&{TRAINING_HOST_ROLE_ID}> can host trainings.")
        raw = self.duration.value.strip()
        if not raw.isdecimal() or not 1 <= int(raw) <= 1440:
            return await notice(interaction, "Invalid Duration", "> Enter 1 to 1440 minutes.")
        server = parse_server_link(self.server.value)
        if not server:
            return await notice(interaction, "Invalid Server Link", SERVER_HELP)
        rb = await bot.roblox.user_by_name(self.username.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found.")
        squad_save_profile(interaction.user.id, rb)
        try:
            host = await tryout_player(interaction.user.id, roblox_of(interaction.user.id))
            channel, t = await create_training(interaction.guild, host, server, int(raw), self.region.values[0])
        except Exception as exc:
            print(f"Training creation failed: {exc!r}")
            return await notice(interaction, "Ticket Failed", "> Check my Manage Channels and Manage Roles permissions.")
        lines = [f"> Your ticket is ready: {channel.mention}"]
        if not t["announce_msg"]:
            lines.append("> I could not post in the training announcements channel. Check my permissions.")
        if not t["ping_role"]:
            lines.append(f"> No role named `{t['region']} Training Ping` was found, so nobody was pinged.")
        await interaction.followup.send(view=build_card("Training Opened", [lines], accent=GREEN), ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TrainingSetupModal error: {error!r}")


async def open_training_setup(interaction):
    if not is_training_host(interaction.user):
        return await notice(interaction, "Not Allowed", f"> Only <@&{TRAINING_HOST_ROLE_ID}> can host trainings.")
    await interaction.response.send_modal(TrainingSetupModal(store.d["profiles"].get(str(interaction.user.id), {})))


async def add_training_player(interaction, cid: int):
    """interaction must already be deferred (ephemeral)."""
    async with _TRAINING_LOCK:
        t = training_tickets().get(str(cid))
        if not t or t["status"] != "open":
            return await notice(interaction, "Training Closed", "> This training is no longer open.", accent=GREY)
        user = interaction.user
        if user.id == t["host"]["discord_id"]:
            return await notice(interaction, "Host", "> You are hosting this training.", accent=GREY)
        joined = any(p["discord_id"] == user.id for p in t["players"])
        if not joined and len(t["players"]) >= TRAINING_MAX:
            return await notice(interaction, "Training Full", "> There are no slots left.", accent=GREY)
        channel = interaction.guild.get_channel(cid)
        vc = interaction.guild.get_channel(t["vc_id"]) if t.get("vc_id") else None
        if not channel:
            return await notice(interaction, "Training Closed", "> The ticket no longer exists.", accent=GREY)
        try:
            await channel.set_permissions(user, view_channel=True, send_messages=True,
                                          read_message_history=True, attach_files=True)
            if vc:
                await vc.set_permissions(user, overwrite=player_voice_overwrite(interaction.guild))
        except discord.HTTPException as exc:
            print(f"Could not give training access: {exc!r}")
            return await notice(interaction, "Could Not Join", "> Ask staff to check my channel permissions.")
        player = await tryout_player(user.id, roblox_of(user.id))
        if joined:       # joining again updates the username
            i = next(i for i, p in enumerate(t["players"]) if p["discord_id"] == user.id)
            t["players"][i] = player
        else:
            t["players"].append(player)
        store.save()
    await refresh_training(t)
    await interaction.followup.send(view=build_card(
        "Training Joined", [f"> The ticket is open to you: {channel.mention}"], accent=GREEN), ephemeral=True)


class TrainingNameModal(discord.ui.Modal):
    def __init__(self, cid: int, saved: str = None):
        super().__init__(title="Join Training", timeout=600)
        self.cid = cid
        self.username = discord.ui.TextInput(default=saved, min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Roblox Username", component=self.username))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        rb = await bot.roblox.user_by_name(self.username.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found.")
        squad_save_profile(interaction.user.id, rb)
        await add_training_player(interaction, self.cid)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TrainingNameModal error: {error!r}")


class TrainingButton(discord.ui.DynamicItem[discord.ui.Button],
                     template=r"rv:trn:(?P<act>join|server|prof|end|delete):(?P<cid>\d+)"):
    LOOK = {"join": ("Join Training", discord.ButtonStyle.success),
            "server": ("Join", discord.ButtonStyle.success),
            "prof": ("Open Profile", discord.ButtonStyle.secondary),
            "end": ("End", discord.ButtonStyle.danger),
            "delete": ("Delete Ticket", discord.ButtonStyle.danger)}

    def __init__(self, act: str, cid: int):
        label, style = self.LOOK[act]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"rv:trn:{act}:{cid}"))
        self.act, self.cid = act, int(cid)

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"], int(match["cid"]))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"TrainingButton({self.act}) error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        t = training_tickets().get(str(self.cid))
        if not t:
            return await notice(interaction, "Training Closed", "> This training no longer exists.", accent=GREY)
        if not await guard(interaction, t["guild_id"]):
            return
        act, user = self.act, interaction.user
        if act == "join":
            if t["status"] != "open":
                return await notice(interaction, "Training Closed", "> This training has ended.", accent=GREY)
            saved = (roblox_of(user.id) or {}).get("roblox_name")
            return await interaction.response.send_modal(TrainingNameModal(self.cid, saved))
        if act == "server":
            return await interaction.response.send_message(view=build_card(
                "Join Training Server", ["> Tap **Open Roblox** to join."], accent=GREEN, timeout=600,
                buttons=[discord.ui.Button(label="Open Roblox", url=server_url(t["server"]))]), ephemeral=True)
        if act == "prof":
            return await interaction.response.send_message(view=build_card(
                "Open Profile", ["> Choose whose Roblox profile you want to open."],
                buttons=profile_buttons([t["host"]] + t["players"]), timeout=600), ephemeral=True)
        if act == "end":
            if user.id != t["host"]["discord_id"]:
                return await notice(interaction, "Not Allowed", "> Only the training host can end it.")
            if t["status"] != "open":
                return await notice(interaction, "Already Ended", "> This training has already ended.")
            t["status"], t["ended_at"] = "ended", int(time.time())
            store.save()
            await interaction.response.defer()
            await refresh_training(t)
            await training_log(t, "Closed", by_id=user.id)
            return await interaction.followup.send(view=build_card(
                "Training Ended", [f"> <@{t['host']['discord_id']}>", "> Do you want to delete this ticket?"],
                accent=GREY, buttons=[TrainingButton("delete", self.cid)]))
        if not can_run_training(t, user):
            return await notice(interaction, "Not Allowed", "> Only the training host or staff can do that.")
        if t["status"] == "open":
            return await notice(interaction, "Not Ready", "> End the training first.")
        key = archive_training(t)   # done before any waiting, so a double click cannot delete twice
        await interaction.response.send_message("Deleting this training in 5 seconds.")
        await refresh_training_announce(dict(t, deleted=True))
        await training_log(t, "Deleted", by_id=user.id, archive_key=key)
        await asyncio.sleep(5)
        for chan_id in (t.get("vc_id"), self.cid):
            chan = interaction.guild.get_channel(chan_id) if chan_id else None
            if chan:
                try:
                    await chan.delete(reason="Rivalz training deleted")
                except discord.HTTPException:
                    pass


class TrainingReopenButton(discord.ui.DynamicItem[discord.ui.Button],
                           template=r"rv:trnreopen:(?P<key>[0-9a-f]{8})"):
    def __init__(self, key):
        super().__init__(discord.ui.Button(label="Re-Open Ticket", style=discord.ButtonStyle.primary,
                                           custom_id=f"rv:trnreopen:{key}"))
        self.key = key

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["key"])

    async def callback(self, interaction):
        a = training_archive().get(self.key)
        if not a or not interaction.guild or a["guild_id"] != interaction.guild.id:
            return await notice(interaction, "Not Available", "> This training can no longer be re-opened.")
        if not await guard(interaction, a["guild_id"]):
            return
        if not can_run_training(a, interaction.user):
            return await notice(interaction, "Not Allowed", "> Only the training host or staff can re-open it.")
        if a.get("reopened"):
            return await notice(interaction, "Already Re-Opened", "> This ticket has already been re-opened.")
        a["reopened"] = True
        store.save()
        await interaction.response.defer(ephemeral=True)
        t = {k: v for k, v in a.items() if k != "reopened"}
        t.update(status="open", ended_at=None, started=int(time.time()), players=list(a["players"]))
        try:
            channel = await open_training_channels(interaction.guild, t)
        except Exception as exc:
            a["reopened"] = False
            store.save()
            print(f"Could not re-open training: {exc!r}")
            return await notice(interaction, "Re-Open Failed", "> Check my Manage Channels permission.")
        await refresh_training_announce(t)   # the old announcement shows Open again (no second ping)
        await training_log(t, "Re-Opened", by_id=interaction.user.id)
        try:
            await interaction.message.edit(view=build_card(
                f"Training #{t['number']:03d} Deleted", [f"**Re-opened by:** <@{interaction.user.id}>"],
                accent=GREY, buttons=[discord.ui.Button(label="Open Ticket", url=channel.jump_url)]),
                allowed_mentions=NO_PING)
        except discord.HTTPException:
            pass
        await interaction.followup.send(f"Ticket re-opened: {channel.mention}", ephemeral=True)


class ModeSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            custom_id="rv:mode",
            placeholder="Select a mode...",
            options=[
                discord.SelectOption(label="Duel", value="duel", description="Competitive match against a rival you pick."),
                discord.SelectOption(label="Squad Up", value="squad", description="Team match: 2v2, 3v3, 5v5 or custom."),
                discord.SelectOption(label="Tryouts", value="tryout", description="Tryout hosts only."),
                discord.SelectOption(label="Training", value="training", description="Training hosts only."),
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        if not await guard(interaction):
            return
        mode = self.values[0]
        if mode == "tryout":
            await open_tryout_setup(interaction)
        elif mode == "training":
            await open_training_setup(interaction)
        elif mode == "squad":
            await interaction.response.defer(ephemeral=True)      # the card image takes a moment to draw
            state = await squad_new_state(interaction.user)
            view, file = await squad_setup_payload(state)
            await interaction.followup.send(view=view, file=file, ephemeral=True)
            state["origin"] = interaction
        else:
            prof = store.d["profiles"].get(str(interaction.user.id), {})
            await interaction.response.send_modal(ChallengeModal(mode, prof))
        try:  # reset the menu so the same mode can be picked again
            await interaction.message.edit(view=PanelView(), attachments=list(interaction.message.attachments))
        except discord.HTTPException:
            pass


class PanelView(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        c = discord.ui.Container()
        c.add_item(discord.ui.TextDisplay("## Matchmaking"))
        if GIF_PATH:
            gallery = discord.ui.MediaGallery()
            gallery.add_item(media="attachment://panel.gif")
            c.add_item(gallery)
        c.add_item(discord.ui.TextDisplay(PANEL_INTRO))
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(PANEL_MODES))
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(PANEL_HOW))
        row = discord.ui.ActionRow()
        row.add_item(SettingsButton())
        row.add_item(HelpButton())
        c.add_item(row)
        row2 = discord.ui.ActionRow()
        row2.add_item(ModeSelect())
        c.add_item(row2)
        self.add_item(c)


# ============================================================ Squad Up (2v2 / 3v3 / 5v5 / custom: lobby + team ticket)
# Panel -> Squad Up -> team size (2v2, 3v3, 5v5, Custom) -> Manual selection or Random matchmaking -> a lobby card with a
# Join button and a live list ("3 of 6 joined"). When the lobby is full the teams are announced and a squad ticket
# (text channel + voice channel) opens. Squad matches are tracked in their own tables and never touch the Duel board.
SQUAD_COLOUR = 0x9B59B6
SQUAD_MIN, SQUAD_MAX = 2, 7          # players per team (custom size)
SQUAD_TEAMS = ("Team A", "Team B")
SQUAD_PICK = {"manual": "Manual selection", "random": "Random matchmaking"}
# Squad lobby cards are posted here (in the server that owns this channel). Other servers use the channel Squad Up was started in.
SQUAD_LOBBY_CHANNEL_ID = env_int("SQUAD_LOBBY_CHANNEL_ID", 1585510108585267221)
_SQUAD_LOCK = None


def squad_lock():
    global _SQUAD_LOCK
    if _SQUAD_LOCK is None:
        _SQUAD_LOCK = asyncio.Lock()
    return _SQUAD_LOCK


def squad_ping_role(guild, region):
    return discord.utils.find(lambda r: r.name.lower() == f"{region} Squad Ping".lower(), guild.roles)


async def send_role_ping(chan, role, users=False, **kwargs):
    """Sends a message that pings one role, unlocking a locked role just for that message."""
    opened = False
    if role and not role.mentionable and not chan.permissions_for(chan.guild.me).mention_everyone:
        try:
            await role.edit(mentionable=True, reason="Rivalz region ping")
            opened = True
        except discord.HTTPException as exc:
            print(f"Could not unlock {role.name}: {exc!r}")
    try:
        return await chan.send(**kwargs, allowed_mentions=discord.AllowedMentions(
            everyone=False, users=users, roles=[role] if role else False))
    finally:
        if opened:
            await role.edit(mentionable=False, reason="Rivalz region ping")


def squad_lobbies() -> dict:
    return store.d.setdefault("squad_lobbies", {})


def squad_tickets() -> dict:
    return store.d.setdefault("squad_tickets", {})


def squad_format(size: int) -> str:
    return f"{size}v{size}"


def roblox_of(uid):
    """The saved Roblox profile of a Discord user (from Settings), or None."""
    prof = store.d["profiles"].get(str(uid)) or {}
    if prof.get("roblox_id") and prof.get("roblox_name"):
        return {k: prof.get(k) for k in ("roblox_id", "roblox_name", "roblox_display")}
    return None


def lobby_total(L) -> int:
    return L["size"] * 2


def lobby_ids(L) -> list:
    return [p["discord_id"] for p in L["players"]]


def assigned_ids(L) -> list:
    return [uid for team in (L.get("assigned") or []) for uid in team]


def squad_open_lobby_of(uid: int, exclude=None):
    for lid, L in squad_lobbies().items():
        if lid != exclude and L["status"] in ("open", "starting") and uid in lobby_ids(L):
            return L
    return None


def squad_save_profile(uid: int, rb: dict):
    prof = store.d["profiles"].setdefault(str(uid), {})
    prof.update({"roblox_id": rb["id"], "roblox_name": rb["name"], "roblox_display": rb["display"]})
    store.save()


# ---------- lobby card
def lobby_view(L, top_text=None):
    size, total, status = L["size"], lobby_total(L), L["status"]
    joined = {p["discord_id"]: p for p in L["players"]}
    manual = L["pick"] == "manual"
    view = discord.ui.LayoutView(timeout=None)
    if top_text:
        view.add_item(discord.ui.TextDisplay(top_text))
    if status == "open" and L.get("ping_role"):
        view.add_item(discord.ui.TextDisplay(f"<@&{L['ping_role']}>"))
    colour = {"open": SQUAD_COLOUR, "starting": SQUAD_COLOUR, "started": GREEN}.get(status, GREY)
    c = discord.ui.Container(accent_colour=colour)
    c.add_item(discord.ui.TextDisplay(f"## Squad Up | {squad_format(size)}"))
    c.add_item(discord.ui.Separator())
    info = (f"> **Format:** `{squad_format(size)}` ({size} players per team)\n"
            f"> **Teams:** `{SQUAD_PICK[L['pick']]}`\n"
            f"> **Region:** `{L.get('region') or '-'}`\n"
            f"> **Host:** <@{L['host']}>\n"
            f"> **Rounds:** `{rounds_text(L['rounds'])}`\n"
            f"> **Server:** `{server_label(L.get('server'))} set`")
    if manual and status in ("open", "starting"):
        cb = L.get("captain_b")
        info += f"\n> **Captain A:** <@{L['host']}>\n> **Captain B:** " + (f"<@{cb}>" if cb else "`first rival to accept`")
    if status == "open":
        info += f"\n> **Expires:** <t:{int(L['expires'])}:R>"
    c.add_item(discord.ui.TextDisplay(info))
    c.add_item(discord.ui.Separator())

    if status == "started":
        caps = L.get("captains") or [None, None]
        lines = ["### Teams Locked", f"> **Captain A:** <@{caps[0]}>  |  **Captain B:** <@{caps[1]}>"]
        for i, team in enumerate(L.get("final") or []):
            lines.append(f"**{SQUAD_TEAMS[i]}**")
            lines += [f"> <@{p['discord_id']}> (`@{esc(p['roblox_name'])}`)" + (" **(Captain)**" if p["discord_id"] == caps[i] else "")
                      for p in team]
        c.add_item(discord.ui.TextDisplay("\n".join(lines)))
    else:
        lines = [f"### Lobby\n> **{len(joined)} of {total} joined**"]
        if manual:
            for i, team in enumerate(L["assigned"]):
                lines.append(f"**{SQUAD_TEAMS[i]}**")
                for uid in team:
                    tag = " **(Captain)**" if (i == 0 and uid == L["host"]) or (i == 1 and uid == L.get("captain_b")) else ""
                    if uid in joined:
                        lines.append(f"> <@{uid}> (`@{esc(joined[uid]['roblox_name'])}`) - Ready{tag}")
                    else:
                        lines.append(f"> <@{uid}> - Waiting")
        else:
            for n, p in enumerate(L["players"], 1):
                lines.append(f"`{n}.` <@{p['discord_id']}> (`@{esc(p['roblox_name'])}`)")
            for n in range(len(L["players"]) + 1, total + 1):
                lines.append(f"`{n}.` Open slot")
            waiting = [u for u in (L.get("invited") or []) if u not in joined]
            if waiting:
                lines.append("**Invited:** " + " ".join(f"<@{u}>" for u in waiting[:25]))
        c.add_item(discord.ui.TextDisplay("\n".join(lines)))

    note = {
        "open": ("> Fixed teams: only the players listed above can join. Rivals get an invite in their DMs, and the first rival to press **Accept** becomes Captain B." if manual else
                 "> Press **Join** to take a slot. When the lobby is full the bot splits everyone into equal teams."),
        "starting": "> The lobby is full. Creating the teams and the ticket...",
        "started": "> The ticket is open. Good luck.",
        "cancelled": "> This lobby was cancelled by the host.",
        "expired": "> This lobby expired before it filled up.",
    }.get(status, "")
    if note:
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(note))

    buttons = []
    if status == "open":
        buttons = [SquadLobbyButton("join", L["id"]), SquadLobbyButton("leave", L["id"]), SquadLobbyButton("cancel", L["id"])]
    elif status == "started" and L.get("ticket_channel"):
        buttons = [discord.ui.Button(label="Open Ticket", url=f"https://discord.com/channels/{L['guild_id']}/{L['ticket_channel']}")]
    if buttons:
        add_buttons(c, buttons)
    view.add_item(c)
    return view


async def refresh_lobby(L, top_text=None):
    try:
        chan = bot.get_channel(L["channel_id"]) or await bot.fetch_channel(L["channel_id"])
        await chan.get_partial_message(L["message_id"]).edit(view=lobby_view(L, top_text=top_text))
    except discord.HTTPException as exc:
        print(f"Could not refresh the squad lobby card: {exc!r}")


# ---------- first to accept: DM invites to the rival team (manual mode)
def invite_view(L, host):
    return build_card(
        "Squad Invite",
        [[f"> **{md(host.display_name)}** invited you to a **{squad_format(L['size'])}** squad match on the other team.",
          "> The first rival to press **Accept** becomes **Captain B**."],
         [f"**Captain A:** {host.mention}", field("Format", squad_format(L["size"])), field("Rounds", rounds_text(L["rounds"])),
          field("Server", server_label(L.get("server")))],
         [f"> This invite closes <t:{int(L['expires'])}:R>."]],
        accent=SQUAD_COLOUR, buttons=[SquadInviteButton("acc", L["id"]), SquadInviteButton("dec", L["id"])])


def invite_done_view(L):
    cb = L.get("captain_b")
    return build_card(
        "Invite Accepted",
        [f"> You joined the **{squad_format(L['size'])}** lobby.",
         f"> **Captain A:** <@{L['host']}>\n> **Captain B:** " + (f"<@{cb}>" if cb else "`first rival to accept`")],
        accent=GREEN)


class SquadInviteButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:sqi:(?P<act>acc|dec):(?P<lid>[0-9a-f]{8})"):
    def __init__(self, act: str, lid: str):
        accept = act == "acc"
        super().__init__(discord.ui.Button(label="Accept" if accept else "Decline",
                                           style=discord.ButtonStyle.success if accept else discord.ButtonStyle.danger,
                                           custom_id=f"rv:sqi:{act}:{lid}"))
        self.act, self.lid = act, lid

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"], match["lid"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SquadInviteButton({self.act}) error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        L = squad_lobbies().get(self.lid)
        if not L or L["status"] != "open":
            return await interaction.response.edit_message(
                view=build_card("Invite Closed", ["> This squad lobby is no longer open."], accent=GREY))
        user = interaction.user
        if L["pick"] != "manual" or user.id not in (L.get("assigned") or [[], []])[1]:
            return await interaction.response.send_message("This invite is not for you.", ephemeral=True)
        if not await guard(interaction, L["guild_id"]):
            return
        if self.act == "dec":
            await interaction.response.edit_message(view=build_card("Invite Declined", ["> You declined this squad invite."], accent=RED))
            return await sq_say(L, "Invite Declined", f"> **{md(user.display_name)}** declined the invite. They can still press **Join** in the lobby.", RED)
        err = sq_join_error(L, user)
        if err:
            return await notice(interaction, "Cannot Accept", err)
        prof = roblox_of(user.id)
        if not prof:
            return await interaction.response.send_modal(SquadNameModal(L["id"], invite=True))
        await interaction.response.defer()
        if await sq_add_player(interaction, L["id"], user, prof):
            try:
                await interaction.edit_original_response(view=invite_done_view(squad_lobbies()[L["id"]]))
            except discord.HTTPException:
                pass


# ---------- lobby buttons
class SquadLobbyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:sq:(?P<act>join|leave|cancel):(?P<lid>[0-9a-f]{8})"):
    LOOK = {"join": ("Join", discord.ButtonStyle.success),
            "leave": ("Leave", discord.ButtonStyle.secondary),
            "cancel": ("Cancel Lobby", discord.ButtonStyle.danger)}

    def __init__(self, act: str, lid: str):
        label, style = self.LOOK[act]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"rv:sq:{act}:{lid}"))
        self.act, self.lid = act, lid

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"], match["lid"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SquadLobbyButton({self.act}) error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        L = squad_lobbies().get(self.lid)
        if not L or L["status"] != "open":
            return await notice(interaction, "Lobby Closed", "> This squad lobby is no longer open.", accent=GREY)
        if not await guard(interaction, L["guild_id"]):
            return
        await {"join": sq_join, "leave": sq_leave, "cancel": sq_cancel}[self.act](interaction, L)


def sq_join_error(L, user):
    if L is None or L["status"] != "open":
        return "> This squad lobby is no longer open."
    if user.bot:
        return "> Bots cannot join a squad."
    if user.id in lobby_ids(L):
        return "> You are already in this lobby."
    if L["pick"] == "manual" and user.id not in assigned_ids(L):
        return "> This lobby has fixed teams chosen by the host. Only the listed players can join."
    if len(L["players"]) >= lobby_total(L):
        return "> This lobby is full."
    if squad_open_lobby_of(user.id, exclude=L["id"]) and not is_owner(user):
        return "> You are already in another squad lobby. Leave it first."
    return None


async def sq_join(interaction: discord.Interaction, L):
    err = sq_join_error(L, interaction.user)
    if err:
        return await notice(interaction, "Cannot Join", err)
    prof = roblox_of(interaction.user.id)
    if not prof:
        return await interaction.response.send_modal(SquadNameModal(L["id"]))
    await interaction.response.defer()
    await sq_add_player(interaction, L["id"], interaction.user, prof)


async def sq_add_player(interaction: discord.Interaction, lid: str, user, prof: dict):
    """interaction must already be answered (deferred)."""
    async with squad_lock():
        L = squad_lobbies().get(lid)
        err = sq_join_error(L, user)
        if err:
            await notice(interaction, "Cannot Join", err)
            return False
        L["players"].append({"discord_id": user.id, **prof})
        if L["pick"] == "manual" and not L.get("captain_b") and user.id in (L.get("assigned") or [[], []])[1]:
            L["captain_b"] = user.id            # the first rival to accept is the captain of the other team
        full = len(L["players"]) >= lobby_total(L)
        if full:
            L["status"] = "starting"
        store.save()
    await refresh_lobby(L)
    if full:
        await sq_start(L, interaction.guild or bot.get_guild(L["guild_id"]))
    return True


class SquadNameModal(discord.ui.Modal):
    """Asked once when someone presses Join without a saved Roblox username."""
    def __init__(self, lid: str, invite: bool = False):
        super().__init__(title="Roblox Username", timeout=600)
        self.lid, self.invite = lid, invite
        self.name = discord.ui.TextInput(placeholder="Your Roblox username", min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Roblox Username", description="Saved to your Settings, so you only enter it once.",
                                       component=self.name))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        L = squad_lobbies().get(self.lid)
        err = sq_join_error(L, interaction.user)
        if err:
            return await notice(interaction, "Cannot Join", err)
        rb = await bot.roblox.user_by_name(self.name.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found. Press **Join** and try again.")
        squad_save_profile(interaction.user.id, rb)
        if await sq_add_player(interaction, self.lid, interaction.user, roblox_of(interaction.user.id)):
            if self.invite and interaction.message:      # accepted from the DM invite: close the invite card
                try:
                    await interaction.message.edit(view=invite_done_view(L))
                except discord.HTTPException:
                    pass
            await interaction.followup.send(view=build_card(
                "Joined", [f"> Username saved and you joined the **{squad_format(L['size'])}** lobby."], accent=GREEN), ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SquadNameModal error: {error!r}")


async def sq_leave(interaction: discord.Interaction, L):
    if interaction.user.id == L["host"]:
        return await notice(interaction, "Host", "> You opened this lobby. Press **Cancel Lobby** to close it.", accent=GREY)
    await interaction.response.defer()
    async with squad_lock():
        L = squad_lobbies().get(L["id"])
        if not L or L["status"] != "open":
            return
        before = len(L["players"])
        L["players"] = [p for p in L["players"] if p["discord_id"] != interaction.user.id]
        if len(L["players"]) == before:
            return await notice(interaction, "Not In Lobby", "> You are not in this lobby.", accent=GREY)
        store.save()
    await refresh_lobby(L)


async def sq_cancel(interaction: discord.Interaction, L):
    if interaction.user.id != L["host"] and not is_staff(interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the host or staff can cancel this lobby.")
    await interaction.response.defer()
    async with squad_lock():
        L = squad_lobbies().get(L["id"])
        if not L or L["status"] != "open":
            return
        L["status"] = "cancelled"
        store.save()
    await refresh_lobby(L)


# ---------- teams + ticket
def sq_make_teams(L):
    size = L["size"]
    if L["pick"] == "manual":
        by_id = {p["discord_id"]: p for p in L["players"]}
        return [[by_id[u] for u in team if u in by_id] for team in L["assigned"]]
    pool = list(L["players"])
    random.SystemRandom().shuffle(pool)       # a fair, unpredictable split
    a, b = pool[:size], pool[size:size * 2]
    if any(p["discord_id"] == L["host"] for p in b):    # the host is always on Team A, as its captain
        a, b = b, a
    return [a, b]


def sq_captains(L, teams) -> list:
    """Captain A is always the host. Captain B is the first rival who accepted (manual) or joined (random)."""
    ids = [[p["discord_id"] for p in team] for team in teams]
    cap_a = L["host"] if L["host"] in ids[0] else ids[0][0]
    cap_b = L.get("captain_b") if L.get("captain_b") in ids[1] else None
    if cap_b is None:
        cap_b = next((u for u in lobby_ids(L) if u in ids[1]), ids[1][0])
    return [cap_a, cap_b]


async def sq_start(L, guild):
    """The lobby is full (status 'starting'): fix the teams, open the ticket, announce."""
    try:
        missing = []
        for p in L["players"]:     # everybody must still be in the server
            try:
                if not (guild.get_member(p["discord_id"]) or await guild.fetch_member(p["discord_id"])):
                    missing.append(p["discord_id"])
            except discord.HTTPException:
                missing.append(p["discord_id"])
        if missing:
            async with squad_lock():
                L["players"] = [p for p in L["players"] if p["discord_id"] not in missing]
                L["status"] = "open"
                store.save()
            await refresh_lobby(L)
            return await sq_say(L, "Lobby Reopened", "> Someone left the server, so their slot is open again.", RED)
        teams = sq_make_teams(L)
        captains = sq_captains(L, teams)
        channel, st = await create_squad_ticket(guild, L, teams, captains)
    except Exception as exc:
        print(f"Squad ticket creation failed: {exc!r}")
        async with squad_lock():
            if L["pick"] == "random" and L["players"]:
                L["players"].pop()           # the last joiner can press Join again
            elif L["players"] and L["players"][-1]["discord_id"] != L["host"]:
                L["players"].pop()
            L["status"] = "open"
            store.save()
        await refresh_lobby(L)
        return await sq_say(L, "Ticket Failed", "> The squad ticket could not be opened. The last player to join can press **Join** again.", RED)
    async with squad_lock():
        L["status"] = "started"
        L["final"] = [[dict(p) for p in team] for team in teams]
        L["captains"] = captains
        L["ticket_channel"] = channel.id
        store.save()
    try:   # the first embed (the lobby card) is removed once the teams are chosen
        chan = bot.get_channel(L["channel_id"]) or await bot.fetch_channel(L["channel_id"])
        await chan.get_partial_message(L["message_id"]).delete()
    except discord.HTTPException as exc:
        print(f"Could not delete the squad lobby card: {exc!r}")
    lines = []
    for i, team in enumerate(teams):
        lines.append(f"**{SQUAD_TEAMS[i]}:** " + ", ".join(f"<@{p['discord_id']}>" for p in team))
    caps = [f"**Captain A:** <@{captains[0]}>", f"**Captain B:** <@{captains[1]}>"]
    try:   # the second embed now starts with the VS picture showing both captains' profiles
        vs_file = await squad_banner_file(st)
        vs_name = vs_file.filename if vs_file else None
    except Exception as exc:
        print(f"Could not draw the VS picture: {exc!r}")
        vs_file, vs_name = None, None
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay(" ".join(f"<@{u}>" for u in lobby_ids(L))))
    c = discord.ui.Container(accent_colour=GREEN)
    if vs_name:
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media=f"attachment://{vs_name}")
        c.add_item(gallery)
    c.add_item(discord.ui.TextDisplay(f"## Teams Announced | {squad_format(L['size'])}"))
    for sec in ([caps, lines, [f"> Your ticket is ready: {channel.mention}"]]):
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay("\n".join(sec)))
    add_buttons(c, [discord.ui.Button(label="Open Ticket", url=channel.jump_url)])
    view.add_item(c)
    try:
        chan = bot.get_channel(L["channel_id"]) or await bot.fetch_channel(L["channel_id"])
        kwargs = {"file": vs_file} if vs_file else {}
        await chan.send(view=view, **kwargs)
    except discord.HTTPException as exc:
        print(f"Could not post the squad announcement: {exc!r}")


async def sq_say(L, title, text, accent, top_text=None, buttons=None):
    try:
        chan = bot.get_channel(L["channel_id"]) or await bot.fetch_channel(L["channel_id"])
        sections = text if isinstance(text, list) else [text]
        await chan.send(view=build_card(title, sections, accent=accent, top_text=top_text, buttons=buttons))
    except discord.HTTPException as exc:
        print(f"Could not post the squad announcement: {exc!r}")


async def create_squad_ticket(guild: discord.Guild, L, teams, captains=None, number=None):
    if number is None:
        n = next_guild_ticket_number(guild.id, "squad")
    else:
        n = number
    name, vc_name = f"squad-{n:03d}", f"Squad {n:03d}"

    cfg_g = gcfg(guild.id)
    cat_id = cfg_g["cat"].get("tickets")
    category = guild.get_channel(cat_id) if cat_id else None
    if not isinstance(category, discord.CategoryChannel):
        try:
            staff_r = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
            cat_ow = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                                            connect=True, speak=True)}
            if staff_r:
                cat_ow[staff_r] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
            category = await guild.create_category("TICKETS", overwrites=cat_ow, reason="Rivalz: tickets category was missing")
            cfg_g["cat"]["tickets"] = category.id
            store.save()
        except discord.HTTPException as exc:
            print(f"Could not recreate the tickets category: {exc!r}")
            category = None

    if captains:   # the captain is always listed first in their team
        teams = [sorted(team, key=lambda p, c=captains[i]: p["discord_id"] != c) for i, team in enumerate(teams)]

    members = []
    for team in teams:
        for p in team:
            members.append(guild.get_member(p["discord_id"]) or await guild.fetch_member(p["discord_id"]))
    staff_role = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None

    text_ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                              embed_links=True, read_message_history=True, attach_files=True),
    }
    for mem in members:
        text_ow[mem] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                   read_message_history=True, attach_files=True)
    if staff_role:
        text_ow[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    channel = await guild.create_text_channel(
        name, category=category, overwrites=text_ow,
        topic=f"Squad {squad_format(L['size'])} #{n:03d} | lobby {L['id']}", reason="Rivalz squad ticket")

    vc = None
    try:
        voice_ow = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True),
        }
        for mem in members:
            voice_ow[mem] = player_voice_overwrite(guild)
        if staff_role:
            voice_ow[staff_role] = player_voice_overwrite(guild)
        vc = await guild.create_voice_channel(vc_name, category=category, overwrites=voice_ow, reason="Rivalz squad voice channel")
    except discord.HTTPException as exc:
        print(f"Could not create the squad voice channel (give the bot Connect and Speak): {exc!r}")

    try:
        ids = [p["roblox_id"] for team in teams for p in team]
        avatars = await bot.roblox.avatars(ids)
        teams = [[dict(p, avatar=avatars.get(p["roblox_id"])) for p in team] for team in teams]
    except Exception as exc:
        print(f"Could not load squad thumbnails: {exc!r}")

    st = {
        "lobby": L["id"], "guild_id": guild.id, "channel_id": channel.id, "vc_id": vc.id if vc else None,
        "number": n, "name": name, "size": L["size"], "pick": L["pick"], "rounds": L["rounds"], "server": L.get("server"),
        "host": L["host"], "captains": captains, "created": int(time.time()), "status": "open",
        "teams": [[dict(p) for p in team] for team in teams], "scores": [None, None],
        "message_id": None, "ended_at": None, "ended_by": None,
    }
    banner = None
    try:
        banner = await squad_banner_file(st)   # the VS picture with both captains on it
    except Exception as exc:
        print(f"Could not draw the squad banner: {exc!r}")
    st["banner"] = bool(banner)
    try:
        try:
            if banner:
                msg = await channel.send(view=squad_ticket_view(st, ping=True), file=banner)
            else:
                msg = await channel.send(view=squad_ticket_view(st, ping=True))
        except discord.HTTPException:
            if not banner:
                raise
            st["banner"] = False
            msg = await channel.send(view=squad_ticket_view(st, ping=True))
    except Exception:
        for ch_ in (channel, vc):     # do not leave empty channels behind when the card could not be sent
            if ch_:
                try:
                    await ch_.delete(reason="Rivalz squad ticket failed")
                except discord.HTTPException:
                    pass
        raise
    st["message_id"] = msg.id
    squad_tickets()[str(channel.id)] = st
    store.save()
    await squad_log(st, "Opened")
    return channel, st


async def squad_log(st, what: str, deleted_by=None, archive_key=None):
    """Post squad activity to its own log channel, falling back to the main log."""
    try:
        fields = [field("Format", squad_format(st["size"])), field("Teams", SQUAD_PICK[st["pick"]]),
                  field("Rounds", rounds_text(st["rounds"]))]
        if what == "Opened":
            fields.append(f"**Opened:** <t:{int(st['created'])}:F>")
        else:
            fields.append(f"**Result:** `{esc(squad_result_text(st))}`")
            fields.append(f"**Created:** <t:{int(st['created'])}:F>")
            if st.get("ended_at"):
                fields.append(f"**Closed:** <t:{int(st['ended_at'])}:F>")
        if deleted_by:
            fields.append(f"**Deleted by:** <@{deleted_by}>")
            fields.append(f"**Deleted:** <t:{int(st.get('deleted_at') or time.time())}:F>")
        sections = [fields]
        for i, team in enumerate(st["teams"]):
            sections.append([f"**{SQUAD_TEAMS[i]}**"] +
                            [f"> <@{v['discord_id']}> (`@{esc(v['roblox_name'])}`)" for v in team])
        buttons = [] if what == "Deleted" else [
            discord.ui.Button(label="More Info", url=f"https://discord.com/channels/{st['guild_id']}/{st['channel_id']}")]
        if what == "Deleted" and archive_key:
            buttons.append(SquadReopenButton(archive_key))
        channel_key = "squad_log" if cfg_channel_id(st["guild_id"], "squad_log") else "log"
        await send_cfg(st["guild_id"], channel_key, build_card(
            f"Squad Up-ticket #{st['number']:03d} {what}", sections,
            accent=GREY if what == "Deleted" else SQUAD_COLOUR, buttons=buttons or None))
    except Exception as exc:
        print(f"Squad log failed: {exc!r}")


# ---------- squad ticket card
def squad_side_of(st, uid):
    for i, team in enumerate(st["teams"]):
        if any(p["discord_id"] == uid for p in team):
            return i
    return None


def squad_can_act(st, user) -> bool:
    return squad_side_of(st, user.id) is not None or is_staff(user)


def squad_scoreboard(st) -> str:
    s0, s1 = st["scores"]

    def f(s):
        return "-" if s is None else str(s)

    return f"**{SQUAD_TEAMS[0]}** `{f(s0)}` - `{f(s1)}` **{SQUAD_TEAMS[1]}**"


def squad_result_text(st) -> str:
    s0, s1 = st["scores"]
    if s0 is None or s1 is None:
        return "Not recorded"
    if s0 > s1:
        return f"{SQUAD_TEAMS[0]} wins"
    if s1 > s0:
        return f"{SQUAD_TEAMS[1]} wins"
    return "Draw"


def squad_ticket_view(st, ping=False):
    """Use the Duel card's title, banner, player sections and match details."""
    status = st["status"]
    view = discord.ui.LayoutView(timeout=None)
    if ping:
        view.add_item(discord.ui.TextDisplay(" ".join(f"<@{p['discord_id']}>" for team in st["teams"] for p in team)))
    c = discord.ui.Container(accent_colour=SQUAD_COLOUR if status == "open" else GREY)
    title = discord.ui.TextDisplay(f"## Squad Up Ticket #{st['number']:03d} | {squad_format(st['size'])}")
    if status == "open":
        c.add_item(discord.ui.Section(title, accessory=TicketEditButton("squad", st["channel_id"])))
    else:
        c.add_item(title)
    if st.get("banner"):
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://squad_banner.jpg")
        c.add_item(gallery)
    caps = st.get("captains") or [None, None]
    for i, team in enumerate(st["teams"]):
        ordered = sorted(team, key=lambda p: p["discord_id"] != caps[i])
        lines = [f"{'🔴' if i == 0 else '🔵'} **{SQUAD_TEAMS[i]}**"]
        for p in ordered:
            captain = " **(Captain)**" if p["discord_id"] == caps[i] else ""
            lines.append(f"> [{md(p.get('roblox_display') or p['roblox_name'])}]({profile_url(p)}) "
                         f"(`@{esc(p['roblox_name'])}`) | <@{p['discord_id']}>{captain}")
        c.add_item(discord.ui.Separator())
        body = discord.ui.TextDisplay("\n".join(lines))
        avatar = ordered[0].get("avatar") if ordered else None
        if avatar:
            c.add_item(discord.ui.Section(body, accessory=discord.ui.Thumbnail(avatar)))
        else:
            c.add_item(body)
    info = ("### Match Info\n"
            f"> **Mode:** `Squad Up {squad_format(st['size'])}`\n"
            f"> **Teams:** `{SQUAD_PICK[st['pick']]}`\n"
            f"> **Rounds:** `{rounds_text(st['rounds'])}`\n"
            f"> **Status:** `{STATUS_TEXT.get(status, status.title())}`")
    if st.get("server"):
        info += f"\n> **Server:** `{server_label(st['server'])} set`"
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(info))
    c.add_item(discord.ui.TextDisplay(f"### Scoreboard\n> {squad_scoreboard(st)}"))
    if status != "open":
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(f"### Result\n> `{esc(squad_result_text(st))}`"))
    timeline = (f"**Live Timer:** <t:{int(st['created'])}:R>  |  **Opened:** <t:{int(st['created'])}:t>"
                if status == "open" else
                f"**Duration:** `{fmt_duration((st.get('ended_at') or time.time()) - st['created'])}`")
    if st.get("vc_id"):
        timeline += f"\n**Voice:** <#{st['vc_id']}>"
        url = f"https://discord.com/channels/{st['guild_id']}/{st['vc_id']}"
        c.add_item(discord.ui.Section(discord.ui.TextDisplay(timeline),
                                      accessory=discord.ui.Button(label="Join VC", url=url)))
    else:
        c.add_item(discord.ui.TextDisplay(timeline))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(f"-# Ticket opened by <@{st['host']}> | Squad Up | {STATUS_TEXT.get(status, status.title())}"))
    buttons = ([SquadTicketButton("s0"), SquadTicketButton("s1"), SquadTicketButton("join"),
                SquadTicketButton("prof"), SquadTicketButton("end")] if status == "open"
               else [SquadTicketButton("prof"), SquadTicketButton("delete")])
    add_buttons(c, buttons)
    view.add_item(c)
    return view


def _letter_circle(letter: str, d: int):
    """A round placeholder with the captain's first letter (used when there is no Roblox picture)."""
    from PIL import Image, ImageDraw
    ring = 8
    out = Image.new("RGBA", (d + ring * 2, d + ring * 2), (0, 0, 0, 0))
    dr = ImageDraw.Draw(out)
    dr.ellipse((0, 0, d + ring * 2 - 1, d + ring * 2 - 1), fill=(255, 255, 255, 255))
    dr.ellipse((ring, ring, ring + d - 1, ring + d - 1), fill=(58, 68, 94, 255))
    dr.text(((d + ring * 2) // 2, (d + ring * 2) // 2), (letter or "?")[:1].upper(), font=lb_font("bold", int(d * 0.55)),
            fill=(255, 255, 255, 255), anchor="mm")
    return out


def squad_cover(data, w, h, tint, initial="?"):
    """A picture filling the whole w x h rectangle (cropped, never stretched)."""
    from PIL import Image, ImageDraw, ImageOps
    base = Image.linear_gradient("L").resize((w, h))
    base = ImageOps.colorize(base, tint, (10, 12, 28)).convert("RGBA")
    try:
        pic = Image.open(io.BytesIO(data)).convert("RGBA")
        side = max(w, h)
        pic = pic.resize((side, side), Image.LANCZOS)
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        layer.paste(pic, ((w - side) // 2, int((h - side) * 0.45)))   # keep the face in view
        base.alpha_composite(layer)
    except Exception:
        ImageDraw.Draw(base).text((w // 2, h // 2 - 8), (initial or "?")[:1].upper(), font=lb_font("bold", int(h * .5)),
                                  fill=(255, 255, 255, 190), anchor="mm")
    return base


def _glass_text(img, xy, value, size, width, anchor="mm", tint=(190, 225, 255)):
    """Premium gradient lettering: solid white at the top, fading into a see-through tint."""
    from PIL import Image, ImageDraw
    font, value = _fit_text(ImageDraw.Draw(img), str(value), "bold", size, width, min_size=12)
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).text(xy, value, font=font, fill=255, anchor=anchor)
    box = mask.getbbox()
    if not box:
        return
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).text((xy[0] + 2, xy[1] + 3), value, font=font, fill=(0, 0, 0, 170), anchor=anchor)
    img.alpha_composite(shadow)
    w, h = box[2] - box[0], box[3] - box[1]
    fade = Image.linear_gradient("L").resize((w, h))
    fill = Image.composite(Image.new("RGBA", (w, h), tint + (190,)), Image.new("RGBA", (w, h), (255, 255, 255, 255)), fade)
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    layer.paste(fill, box[:2], mask.crop(box))
    img.alpha_composite(layer)


def render_squad_banner(left: dict, right: dict) -> bytes:
    """Neon team vs team picture, up to 3 players a side, each with a Discord picture and Roblox avatar."""
    from PIL import Image, ImageDraw, ImageFilter
    W, H = 1280, 720
    CYAN, RED = (0, 235, 245), (255, 25, 40)
    rng = random.Random(3)
    img = Image.new("RGBA", (W, H), (6, 8, 18, 255))
    for blur, thick, count in ((45, 70, 22), (7, 16, 45), (1, 3, 70)):
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        for i in range(count):
            x, y = abs(rng.gauss(0, 230)), H - abs(rng.gauss(0, 190))
            if i % 2:
                x, y = W - x, H - y
            n = rng.randint(90, 330)
            d.line((x - n, y + n, x + n, y - n), fill=(RED if i % 2 else CYAN) + (rng.randint(110, 230),),
                   width=rng.randint(thick // 2 + 1, thick))
        img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(blur)))

    for side, team in enumerate((left, right)):
        glow = RED if side else CYAN
        base = (100, 10, 22) if side else (6, 70, 90)
        players = team["players"][:3]
        tilts = (5, -6, 4) if not side else (-5, 6, -4)
        xs = (20, 55, 20) if not side else (865, 835, 865)
        ys = (4, 238, 482) if len(players) > 2 else (110, 370)
        for i, p in enumerate(players):
            card = Image.new("RGBA", (390, 238), (0, 0, 0, 0))
            d = ImageDraw.Draw(card)
            d.rounded_rectangle((0, 0, 389, 237), 20, fill=base + (255,), outline=(255, 255, 255, 255), width=6)
            _glass_text(card, (18, 29), team["title"], 30, 210, anchor="lm")
            d.text((372, 29), "CAPTAIN" if i == 0 else f"PLAYER {i + 1}", font=lb_font("bold", 20),
                   fill=(255, 220, 60, 255), anchor="rm")
            for x, data, name in ((18, p["dpic"], p["name"]), (202, p["rpic"], p["rname"])):
                pic = squad_cover(data, 170, 134, glow, name)
                cut = Image.new("L", pic.size, 0)
                ImageDraw.Draw(cut).rounded_rectangle((0, 0, 169, 133), 14, fill=255)
                card.paste(pic, (x, 56), cut)
                d.rounded_rectangle((x, 56, x + 169, 189), 14, outline=(255, 255, 255, 255), width=3)
                _glass_text(card, (x + 85, 213), name, 22, 170)
            card = card.resize((340, 208), Image.LANCZOS).rotate(tilts[i], expand=True, resample=Image.BICUBIC)
            halo = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            halo.paste(glow + (210,), (xs[i], ys[i]), card)
            img.alpha_composite(halo.filter(ImageFilter.GaussianBlur(14)))
            img.alpha_composite(card, (xs[i], ys[i]))

    v = [(-175, -90), (-105, -90), (-78, 15), (-45, -42), (-62, -42), (-25, -112), (12, -90), (-72, 108), (-112, 108)]
    s = [(165, -100), (55, -100), (12, -30), (92, 8), (70, 45), (8, 45), (-8, 100), (105, 100), (152, 28),
         (72, -12), (90, -48), (148, -48)]
    for shape, colour in ((v, CYAN), (s, RED)):
        points = [(W // 2 + x, H // 2 + y) for x, y in shape]
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(layer).polygon(points, fill=colour + (255,))
        img.alpha_composite(layer.filter(ImageFilter.GaussianBlur(20)))
        img.alpha_composite(layer)
        ImageDraw.Draw(img).line(points + points[:2], fill=(255, 255, 255, 255), width=5, joint="curve")

    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=93)
    return out.getvalue()


async def squad_banner_file(st, order=(0, 1), winner=None, compact=False):
    """The team screen as a discord.File. order = which team goes left / right."""
    caps = st.get("captains") or [None, None]
    teams = [sorted(team, key=lambda p, c=caps[i]: p["discord_id"] != c)for i, team in enumerate(st["teams"])]
    for i, team in enumerate(teams):   # picture: the captain plus 2 random teammates, same pick on every redraw
        if len(team) > 3:
            picker = random.Random(f"{st.get('channel_id')}-{st.get('number')}-{i}")
            teams[i] = team[:1] + picker.sample(team[1:], 2)

    async def load(p):
        name, dpic = await discord_profile(p["discord_id"])
        rname = p.get("roblox_name") or "?"
        return {"name": name or rname, "rname": rname, "dpic": dpic, "rpic": await roblox_headshot(p.get("roblox_id"))}

    sides = []
    for i in order:
        players = await asyncio.gather(*(load(p) for p in teams[i]))
        title = "WINNERS" if winner == i else SQUAD_TEAMS[i].upper()
        sides.append({"letter": "AB"[i], "title": title, "players": players})
    jpg = await asyncio.to_thread(render_squad_banner, *sides)
    if compact:
        from PIL import Image
        with Image.open(io.BytesIO(jpg)) as image:
            image = image.resize((round(image.width * 2 / 3), round(image.height * 2 / 3)), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=90, optimize=True)
            jpg = output.getvalue()
    return discord.File(io.BytesIO(jpg), filename="squad_banner.jpg")


async def refresh_squad_ticket(st):
    try:
        channel = bot.get_channel(st["channel_id"]) or await bot.fetch_channel(st["channel_id"])
        await channel.get_partial_message(st["message_id"]).edit(view=squad_ticket_view(st))
    except discord.HTTPException as exc:
        print(f"Could not refresh the squad ticket card: {exc!r}")


class SquadTicketButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:sqt:(?P<act>join|prof|s0|s1|end|delete)"):
    LOOK = {"join": ("Join", discord.ButtonStyle.success),
            "prof": ("Profiles", discord.ButtonStyle.secondary),
            "s0": ("Add Score: Team A", discord.ButtonStyle.primary),
            "s1": ("Add Score: Team B", discord.ButtonStyle.primary),
            "end": ("End", discord.ButtonStyle.danger),
            "delete": ("Delete Ticket", discord.ButtonStyle.danger)}

    def __init__(self, act: str):
        label, style = self.LOOK[act]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"rv:sqt:{act}"))
        self.act = act

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["act"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SquadTicketButton({self.act}) error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        st = squad_tickets().get(str(interaction.channel_id))
        if not st:
            return await safe_reply(interaction, "This squad ticket is no longer tracked by Rivalz.")
        if not await guard(interaction, st["guild_id"]):
            return
        await SQUAD_HANDLERS[self.act](interaction, st)


async def sqh_join(interaction, st):
    if not squad_can_act(st, interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the players in this match can use the join link.")
    if st["status"] != "open":
        return await notice(interaction, "Match Ended", "> This match has already ended.")
    srv = st.get("server")
    roblox = server_url(srv)
    if not roblox:
        return await notice(interaction, "No Server Link", "> This ticket has no server link.", accent=GREY)
    host = next((p for team in st["teams"] for p in team if p["discord_id"] == st["host"]), None)
    buttons = [discord.ui.Button(label="Open Roblox", url=roblox)]
    who = f" from **{md(host['roblox_name'])}**" if host else ""
    lines = [f"> Server link{who}.", "> Tap **Open Roblox** to join the server."]
    await interaction.response.send_message(view=build_card(
        "Join Match", [lines, [field("Server Type", server_label(srv))]], accent=GREEN, timeout=600, buttons=buttons), ephemeral=True)


async def sqh_prof(interaction, st):
    buttons = [discord.ui.Button(label=f"{p['roblox_name']}"[:80], url=profile_url(p)) for team in st["teams"] for p in team]
    await interaction.response.send_message(view=build_card(
        "Open Profile", ["> Choose whose Roblox profile you want to open."], buttons=buttons, timeout=600), ephemeral=True)


class SquadScoreModal(discord.ui.Modal):
    def __init__(self, cid: int, side: int, st):
        super().__init__(title=f"Add Score: {SQUAD_TEAMS[side]}", timeout=600)
        self.cid, self.side = cid, side
        self.add_item(discord.ui.TextDisplay(
            "**Add your team's score honestly.**\n"
            "Enter only the rounds your team won. Each team adds its own score. Fake or inflated scores can get you blacklisted from Rivalz."))
        current = st["scores"][side]
        self.score = discord.ui.TextInput(placeholder=f"0 to {st['rounds']}", default=None if current is None else str(current),
                                          min_length=1, max_length=3)
        self.add_item(discord.ui.Label(
            text="Team Score",
            description=f"First to {st['rounds']} ({max_total_rounds(st['rounds'])} rounds at most). Rounds your team won."[:100],
            component=self.score))

    async def on_submit(self, interaction: discord.Interaction):
        st = squad_tickets().get(str(self.cid))
        if not st or st["status"] != "open":
            return await notice(interaction, "Match Ended", "> Scores can no longer be changed.")
        raw = self.score.value.strip()
        rounds = st["rounds"]
        if not raw.isdigit() or int(raw) > rounds:
            return await notice(interaction, "Invalid Score", f"> Enter a whole number from `0` to `{rounds}` (first to {rounds}).")
        value, other = int(raw), st["scores"][1 - self.side]
        most = max_total_rounds(rounds)
        if other is not None and value + other > most:
            st["scores"] = [None, None]
            store.save()
            await notice(interaction, "Scores Reset",
                         [f"> Both scores add up to `{value + other}` rounds, but a **first to {rounds}** match lasts `{most}` rounds at most.",
                          "> Both scores were reset. Add them again honestly."], accent=RED)
            return await refresh_squad_ticket(st)
        st["scores"][self.side] = value
        store.save()
        await interaction.response.send_message(view=build_card(
            "Score Saved", [[field(f"{SQUAD_TEAMS[self.side]} Score", value), f"> {squad_scoreboard(st)}"]], accent=GREEN), ephemeral=True)
        await refresh_squad_ticket(st)
        try:
            await interaction.channel.send(view=build_card(
                "Score Recorded", [f"> **{SQUAD_TEAMS[self.side]}** added their score."], accent=GREY))
        except discord.HTTPException:
            pass

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SquadScoreModal error: {error!r}")


async def sq_score(interaction, st, side):
    if st["status"] != "open":
        return await notice(interaction, "Match Ended", "> Scores can no longer be changed.")
    mine = squad_side_of(st, interaction.user.id)
    if is_owner(interaction.user):
        pass                                   # the developer can add either team's score
    elif mine is None:
        return await notice(interaction, "Not Allowed", "> Only the players in this match can add a score.")
    elif mine != side:
        return await notice(interaction, "Not Your Score", f"> This button is for **{SQUAD_TEAMS[side]}**. You can only add your own team's score.")
    await interaction.response.send_modal(SquadScoreModal(st["channel_id"], side, st))


async def sqh_s0(interaction, st):
    await sq_score(interaction, st, 0)


async def sqh_s1(interaction, st):
    await sq_score(interaction, st, 1)


async def sqh_end(interaction, st):
    if not squad_can_act(st, interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the players in this match can end it.")
    if st["status"] != "open":
        return await notice(interaction, "Already Ended", "> This match has already ended.")
    n, s = st["rounds"], st["scores"]
    for i in (0, 1):     # first to N: a team that added N has won even if the other never added a score
        if s[i] is not None and s[i] >= n and s[1 - i] is None:
            s[1 - i] = 0
    if None in s and not is_staff(interaction.user):
        return await notice(interaction, "Scores Missing", "> Both teams must add their score before the match can end.")
    st["status"] = "ended"
    st["ended_at"] = int(time.time())
    st["ended_by"] = interaction.user.id
    store.save()
    await interaction.response.edit_message(view=squad_ticket_view(st))
    await clear_squad_lobby(st)
    await post_squad_result(st)
    await squad_log(st, "Ended")


async def sqh_delete(interaction, st):
    if not squad_can_act(st, interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the players in this match or staff can delete this ticket.")
    if st["status"] != "ended":
        return await notice(interaction, "Not Ready", "> The match is not finished yet.")
    await interaction.response.send_message(view=build_card(
        "Ticket Deleting", ["> This ticket and its voice channel will be removed in `5` seconds."], accent=GREY))
    guild = interaction.guild
    await clear_squad_lobby(st)
    archived = dict(st, deleted_by=interaction.user.id, deleted_at=int(time.time()))
    archive = store.d.setdefault("squad_archive", {})
    archive_key = uuid.uuid4().hex[:8]
    archive[archive_key] = archived
    while len(archive) > 300:
        archive.pop(next(iter(archive)))
    squad_tickets().pop(str(st["channel_id"]), None)
    store.save()
    await squad_log(archived, "Deleted", deleted_by=interaction.user.id, archive_key=archive_key)
    await asyncio.sleep(5)
    if st.get("vc_id"):
        vc = guild.get_channel(st["vc_id"])
        if vc:
            try:
                await vc.delete(reason="Rivalz squad ticket deleted")
            except discord.HTTPException:
                pass
    try:
        await interaction.channel.delete(reason=f"Rivalz squad ticket deleted by {interaction.user}")
    except discord.HTTPException:
        pass


SQUAD_HANDLERS = {"join": sqh_join, "prof": sqh_prof, "s0": sqh_s0, "s1": sqh_s1, "end": sqh_end, "delete": sqh_delete}


async def squad_expiry():
    """Called every minute: closes lobbies that never filled, or got stuck 'starting' because of a restart."""
    try:
        now = time.time()
        for L in list(squad_lobbies().values()):
            late = 0 if L["status"] == "open" else 300
            if L["status"] in ("open", "starting") and L["expires"] + late <= now:
                L["status"] = "expired"
                store.save()
                await refresh_lobby(L)
        for lid, L in list(squad_lobbies().items()):
            if L["status"] in ("cancelled", "expired", "started") and now - L["created"] > 86400:
                squad_lobbies().pop(lid, None)
        store.save()
    except Exception as exc:
        print(f"Squad expiry error: {exc!r}")


# ---------- squad result card: the winning team always stands on top
async def post_squad_result(st):
    s0, s1 = st["scores"]
    winner = None if s0 is None or s1 is None or s0 == s1 else (0 if s0 > s1 else 1)
    order = (1, 0) if winner == 1 else (0, 1)
    try:
        banner = await squad_banner_file(st, order, winner, compact=True)
    except Exception as exc:
        print(f"Could not draw the squad result banner: {exc!r}")
        banner = None
    try:
        guild = bot.get_guild(st["guild_id"])
        channel = guild.get_channel(SQUAD_RESULT_CHANNEL_ID) if guild else None
        if isinstance(channel, discord.TextChannel):
            message = await send_to(channel.id, squad_result_view(st, order, winner, bool(banner)), file=banner)
        elif cfg_channel_id(st["guild_id"], "squad_results"):
            message = await send_cfg(st["guild_id"], "squad_results", squad_result_view(st, order, winner, bool(banner)), file=banner)
        else:
            message = await send_cfg(st["guild_id"], "results", squad_result_view(st, order, winner, bool(banner)), file=banner)
        if message:
            st["result_url"] = message.jump_url
            store.save()
    except Exception as exc:
        print(f"Could not post the squad result: {exc!r}")


def squad_result_view(st, order, winner, has_banner):
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=GREEN if winner is not None else GREY)
    c.add_item(discord.ui.TextDisplay(f"## Squad #{st['number']:03d} Result | {squad_format(st['size'])}"))
    if has_banner:
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://squad_banner.jpg")
        c.add_item(gallery)
    caps = st.get("captains") or [None, None]
    for i in order:
        head = SQUAD_TEAMS[i]
        if winner is not None:
            head = f"{'Winners' if i == winner else 'Runners-up'} | {head}"
        score = "-" if st["scores"][i] is None else st["scores"][i]
        lines = [f"### {head} `{score}`"]
        for p in st["teams"][i]:
            tag = " **(Captain)**" if p["discord_id"] == caps[i] else ""
            lines.append(f"> <@{p['discord_id']}> (`@{esc(p['roblox_name'])}`){tag}")
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay("\n".join(lines)))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(
        f"-# {esc(squad_result_text(st))} | {rounds_text(st['rounds'])} | Ended <t:{st['ended_at']}:F>"))
    view.add_item(c)
    return view


# ---------- setup screen: a game-mode style card picker (panel -> Squad Up)
# One private screen: captain profile + basic details, a card image (Manual / Random / your format), then the team size
# and "first to" dropdowns (like Duel) and the two mode buttons. The last form only asks for the username,
# the players (manual) or friends (random) and the server link.
def render_squad_card(size, rounds, cap_name, cap_avatar=None, cap_roblox=None) -> bytes:
    from PIL import Image, ImageDraw, ImageFilter
    W, H = 1000, 400
    img = Image.new("RGBA", (W, H))
    px = ImageDraw.Draw(img)
    for y in range(H):                                   # night-blue gradient
        t = y / (H - 1)
        px.line([(0, y), (W, y)], fill=(int(8 + 8 * t), int(16 + 26 * t), int(42 + 52 * t), 255))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    g.ellipse((-120, 120, 360, 520), fill=(40, 120, 255, 120))
    g.ellipse((560, -160, 1060, 260), fill=(255, 60, 90, 70))
    g.ellipse((380, 220, 880, 560), fill=(30, 200, 220, 70))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(70)))
    d = ImageDraw.Draw(img)

    # title with a lightning bolt, slanted like the game's menu headers
    d.polygon([(46, 70), (86, 28), (74, 58), (104, 58), (60, 104), (72, 74)], fill=(30, 150, 255, 255))
    layer = Image.new("RGBA", (460, 100), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((10, 8), "SQUAD UP", font=lb_font("bold", 62), fill=(236, 240, 247, 255))
    layer = layer.transform(layer.size, Image.AFFINE, (1, 0.28, -14, 0, 1, 0), resample=Image.BICUBIC)
    img.alpha_composite(layer, (116, 20))

    # captain chip (top right)
    chip = (668, 28, 960, 88)
    d.rounded_rectangle(chip, radius=6, fill=(226, 232, 238, 255))
    d.rectangle((chip[0], chip[1], chip[0] + 8, chip[3]), fill=(30, 150, 255, 255))
    d.text((chip[0] + 24, chip[1] + 11), "CAPTAIN A", font=lb_font("bold", 14), fill=(90, 110, 130, 255))
    f, nm = _fit_text(d, cap_name, "bold", 24, chip[2] - chip[0] - 44, min_size=14)
    d.text((chip[0] + 24, chip[1] + 29), nm, font=f, fill=(16, 24, 40, 255))

    def card(x, y, w, h, top_h, top_fill):
        d.rounded_rectangle((x, y, x + w, y + h), radius=8, fill=(236, 238, 242, 255))
        d.rounded_rectangle((x, y, x + w, y + top_h), radius=8, fill=top_fill)
        d.rectangle((x, y + top_h - 10, x + w, y + top_h), fill=top_fill)
        ring = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        cx, cy, r = x + w // 2, y + top_h // 2, min(w, top_h) // 2 - 12
        ImageDraw.Draw(ring).ellipse((cx - r, cy - r, cx + r, cy + r), outline=(255, 255, 255, 70), width=3)
        img.alpha_composite(ring)
        return cx, cy

    def person(cx, cy, s, colour):
        d.ellipse((cx - s * 0.32, cy - s * 0.95, cx + s * 0.32, cy - s * 0.31), fill=colour)
        d.pieslice((cx - s * 0.62, cy - s * 0.25, cx + s * 0.62, cy + s * 0.95), 180, 360, fill=colour)

    def text_block(x, y, w, title, sub, sub_colour, desc):
        f1, t1 = _fit_text(d, title, "bold", 21, w - 28, min_size=14)
        d.text((x + w // 2, y), t1, font=f1, fill=(16, 22, 38, 255), anchor="mt")
        f2, t2 = _fit_text(d, sub, "bold", 16, w - 28, min_size=11)
        d.text((x + w // 2, y + 32), t2, font=f2, fill=sub_colour, anchor="mt")
        for i, line in enumerate(desc):
            d.text((x + w // 2, y + 62 + i * 20), line, font=lb_font("medium", 14), fill=(60, 70, 85, 255), anchor="mt")

    top, h, tp = 112, 268, 150
    # Manual selection
    x, w = 40, 330
    cx, cy = card(x, top, w, h, tp, (28, 140, 255, 255))
    img.paste(squad_cover(cap_avatar, w // 2, tp, (28, 140, 255), cap_name), (x, top))
    img.paste(squad_cover(cap_roblox, w - w // 2, tp, (20, 90, 200), cap_name), (x + w // 2, top))
    d.line([(x + w // 2 + 8, top), (x + w // 2 - 8, top + tp)], fill=(255, 255, 255, 255), width=4)
    for label, px in (("DISCORD", x + w // 4), ("ROBLOX", x + 3 * w // 4)):
        d.text((px, top + tp - 14), label, font=lb_font("bold", 16), fill=(255, 255, 255, 255),
               stroke_width=3, stroke_fill=(5, 8, 22, 255), anchor="mm")
    text_block(x, top + tp + 18, w, "MANUAL SELECTION", "YOU PICK BOTH TEAMS", (28, 140, 255, 255),
               ["Choose every player for your team", "and for the other team."])
    # Random matchmaking
    x = 390
    cx, cy = card(x, top, w, h, tp, (30, 190, 160, 255))
    d.rounded_rectangle((cx - 42, cy - 42, cx + 42, cy + 42), radius=14, fill=(12, 40, 60, 255))
    for ox, oy in ((-22, -22), (22, -22), (0, 0), (-22, 22), (22, 22)):
        d.ellipse((cx + ox - 7, cy + oy - 7, cx + ox + 7, cy + oy + 7), fill=(255, 255, 255, 255))
    for sgn in (-1, 1):                                  # shuffle arrows either side of the dice
        ax = cx + sgn * 78
        d.polygon([(ax + sgn * 18, cy), (ax, cy - 16), (ax, cy + 16)], fill=(255, 255, 255, 230))
    text_block(x, top + tp + 18, w, "RANDOM MATCHMAKING", "FAIR SPLIT", (24, 170, 140, 255),
               ["Open a lobby with a Join button.", "The bot splits everyone equally."])
    # your format
    x, w3 = 740, 220
    cx, cy = card(x, top, w3, h, tp, (255, 110, 40, 255))
    big = f"{size}V{size}" if size else "?V?"
    d.text((cx, cy - 6), big, font=lb_font("bold", 52), fill=(255, 255, 255, 255), anchor="mm")
    d.text((cx, cy + 34), f"{size * 2} PLAYERS" if size else "PICK A SIZE", font=lb_font("bold", 16), fill=(255, 235, 220, 255), anchor="mm")
    ty = top + tp + 18
    d.text((x + w3 // 2, ty), "YOUR FORMAT", font=lb_font("bold", 21), fill=(16, 22, 38, 255), anchor="mt")
    d.text((x + w3 // 2, ty + 32), f"FIRST TO {rounds}", font=lb_font("bold", 16), fill=(230, 90, 20, 255), anchor="mt")
    d.text((x + w3 // 2, ty + 62), "Change it with the", font=lb_font("medium", 14), fill=(60, 70, 85, 255), anchor="mt")
    d.text((x + w3 // 2, ty + 82), "dropdowns below.", font=lb_font("medium", 14), fill=(60, 70, 85, 255), anchor="mt")

    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()


async def squad_new_state(user) -> dict:
    prof = roblox_of(user.id)
    thumb = user.display_avatar.url
    if prof:
        try:
            urls = await bot.roblox.avatars([prof["roblox_id"]])
            thumb = urls.get(prof["roblox_id"]) or thumb
        except Exception:
            pass
    return {"owner_id": user.id, "origin": None, "size": None, "rounds": 3, "n": 0, "prof": prof, "thumb": thumb,
            "cap_name": (prof or {}).get("roblox_name") or "Username not set", "cap_display": user.display_name}


VS_FILE_NAMES = ("vs.jpg", "vs.png", "vs.jpeg")
VS_SIZE = (900, 300)      # 3:1, sized to sit neatly across the top of the Teams Announced card


def find_vs_image() -> str:
    for folder in (BASE_DIR, os.path.join(BASE_DIR, "assets")):
        for name in VS_FILE_NAMES:
            p = os.path.join(folder, name)
            if os.path.isfile(p):
                return p
    return ""


def _vs_circle(data, d: int):
    """A round avatar with a white ring, or None when there is no picture."""
    from PIL import Image, ImageDraw
    if not data:
        return None
    try:
        av = Image.open(io.BytesIO(data)).convert("RGBA").resize((d, d), Image.LANCZOS)
    except Exception:
        return None
    ring = 8
    out = Image.new("RGBA", (d + ring * 2, d + ring * 2), (0, 0, 0, 0))
    ImageDraw.Draw(out).ellipse((0, 0, d + ring * 2 - 1, d + ring * 2 - 1), fill=(255, 255, 255, 255))
    mask = Image.new("L", (d, d), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, d - 1, d - 1), fill=255)
    out.paste(av, (ring, ring), mask)
    return out


def render_vs_card(avatar_a, avatar_b) -> bytes:
    """The VS picture, cropped to the card's width, with both captains' profile pictures on their side."""
    from PIL import Image, ImageDraw
    W, H = VS_SIZE
    path = find_vs_image()
    if path:
        base = Image.open(path).convert("RGB")
        h = round(base.width * H / W)                    # keep the full width, crop the height around the VS logo
        top = max(0, min(base.height - h, (base.height - h) // 2))
        base = base.crop((0, top, base.width, top + h)) if h <= base.height else base
        base = base.resize((W, H), Image.LANCZOS)
    else:                                                # no vs.jpg next to main.py: draw a simple blue | red split
        base = Image.new("RGB", (W, H), (190, 30, 20))
        ImageDraw.Draw(base).rectangle((0, 0, W // 2, H), fill=(25, 85, 190))
        ImageDraw.Draw(base).text((W // 2 - 14, H // 2 - 8), "VS", fill=(255, 255, 255))
    base = base.convert("RGBA")
    d = 190
    for data, cx in ((avatar_a, 175), (avatar_b, W - 175)):
        pic = _vs_circle(data, d)
        if pic:
            base.alpha_composite(pic, (cx - pic.width // 2, H // 2 - pic.height // 2))
    out = io.BytesIO()
    base.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


async def squad_vs_file(guild, captains):
    """Fetches both captains' avatars and returns (discord.File, filename)."""
    datas = []
    for uid in captains[:2]:
        mem = guild.get_member(uid) if guild else None
        if mem is None and guild:
            try:
                mem = await guild.fetch_member(uid)
            except discord.HTTPException:
                mem = None
        url = mem.display_avatar.replace(size=256, format="png").url if mem else None
        datas.append(await download_bytes(url) if url else None)
    jpg = await asyncio.to_thread(render_vs_card, datas[0], datas[1])
    return discord.File(io.BytesIO(jpg), filename="vs_card.jpg"), "vs_card.jpg"


async def discord_profile(uid):
    """(display name, Discord profile picture bytes)."""
    try:
        user = bot.get_user(uid) or await bot.fetch_user(uid)
        url = user.display_avatar.replace(size=512, format="png").url
        return user.display_name, await download_bytes(url, 8_000_000)
    except discord.HTTPException:
        return None, None


async def roblox_headshot(roblox_id):
    """The large Roblox headshot bytes, or None."""
    if not roblox_id:
        return None
    try:
        async with bot.session.get("https://thumbnails.roblox.com/v1/users/avatar-headshot",
                                   params={"userIds": str(roblox_id), "size": "420x420", "format": "Png", "isCircular": "false"},
                                   timeout=aiohttp.ClientTimeout(total=10)) as r:
            url = (await r.json(content_type=None))["data"][0]["imageUrl"]
        return await download_bytes(url, 5_000_000)
    except Exception as exc:
        print(f"Could not load a Roblox headshot: {exc!r}")
        return None



async def squad_setup_payload(state: dict):
    if "cap_avatar" not in state:
        state["cap_avatar"] = (await discord_profile(state["owner_id"]))[1]
        state["cap_roblox"] = await roblox_headshot((state.get("prof") or {}).get("roblox_id"))
    png = await asyncio.to_thread(render_squad_card, state["size"], state["rounds"], state["cap_name"],
                                  state["cap_avatar"], state["cap_roblox"])
    state["n"] += 1
    name = f"squad_{state['n']}.png"
    return SquadSetupView(state, name), discord.File(io.BytesIO(png), filename=name)


async def squad_edit(interaction: discord.Interaction, state: dict):
    # A setup image can take longer to render than Discord's response window.
    if not interaction.response.is_done():
        await interaction.response.defer()
    view, file = await squad_setup_payload(state)
    await interaction.edit_original_response(view=view, attachments=[file])


class SquadSizeSelect(discord.ui.Select):
    def __init__(self, state):
        size = state["size"]
        options = [discord.SelectOption(label=f"{n}v{n}", value=str(n), description=f"{n} players per team.", default=size == n)
                   for n in (2, 3, 5, 7)]
        custom = size is not None and size not in (2, 3, 5, 7)
        options.append(discord.SelectOption(label=f"Custom ({size}v{size})" if custom else "Custom", value="custom",
                                            description=f"Type your own team size ({SQUAD_MIN} to {SQUAD_MAX}).", default=custom))
        super().__init__(placeholder="Select the team size...", options=options)
        self.state = state

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "custom":
            return await interaction.response.send_modal(SquadNumberModal(self.state, "size"))
        self.state["size"] = int(self.values[0])
        await squad_edit(interaction, self.state)


class SquadRoundsSelect(discord.ui.Select):
    def __init__(self, state):
        rounds = state["rounds"]
        options = [
            discord.SelectOption(label="First to 1", value="1", description="Single deciding round.", default=rounds == 1),
            discord.SelectOption(label="First to 3", value="3", description="First team to win 3 rounds (5 rounds at most).", default=rounds == 3),
            discord.SelectOption(label="First to 5", value="5", description="First team to win 5 rounds (9 rounds at most).", default=rounds == 5),
        ]
        custom = rounds not in (1, 3, 5)
        options.append(discord.SelectOption(label=f"Custom (first to {rounds})" if custom else "Custom", value="custom",
                                            description="Type your own number next.", default=custom))
        super().__init__(placeholder="Select first to how many rounds...", options=options)
        self.state = state

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "custom":
            return await interaction.response.send_modal(SquadNumberModal(self.state, "rounds"))
        self.state["rounds"] = int(self.values[0])
        await squad_edit(interaction, self.state)


class SquadNumberModal(discord.ui.Modal):
    """Custom team size or custom first-to number."""
    def __init__(self, state, kind: str):
        super().__init__(title="Custom Team Size" if kind == "size" else "Custom Rounds", timeout=600)
        self.state, self.kind = state, kind
        lo, hi = (SQUAD_MIN, SQUAD_MAX) if kind == "size" else (1, MAX_ROUNDS)
        self.lo, self.hi = lo, hi
        self.value = discord.ui.TextInput(placeholder=f"{lo} to {hi}", min_length=1, max_length=3)
        self.add_item(discord.ui.Label(
            text="Players Per Team" if kind == "size" else "First To",
            description="5 means a 5v5 match (10 players)." if kind == "size" else "Rounds a team must win first.",
            component=self.value))

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.value.value.strip()
        if not raw.isdigit() or not (self.lo <= int(raw) <= self.hi):
            return await notice(interaction, "Invalid Number", f"> Enter a whole number from `{self.lo}` to `{self.hi}`.")
        self.state[self.kind] = int(raw)
        await squad_edit(interaction, self.state)   # updates the private setup screen itself

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SquadNumberModal error: {error!r}")


class SquadSetupView(discord.ui.LayoutView):
    def __init__(self, state: dict, filename: str):
        super().__init__(timeout=600)
        self.state = state
        size, rounds = state["size"], state["rounds"]
        c = discord.ui.Container(accent_colour=SQUAD_COLOUR)
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media=f"attachment://{filename}")
        c.add_item(gallery)
        prof = state.get("prof")
        head = (f"### [{md(prof['roblox_display'])}]({profile_url(prof)}) (`@{esc(prof['roblox_name'])}`)" if prof
                else f"### {md(state['cap_display'])}")
        details = (f"{head}\n"
                   f"> **Captain A:** <@{state['owner_id']}>\n"
                   f"> **Team size:** {f'`{squad_format(size)}` ({size * 2} players)' if size else '`not chosen yet`'}\n"
                   f"> **First to:** `{rounds}` (`{max_total_rounds(rounds)}` rounds at most)")
        c.add_item(discord.ui.Section(discord.ui.TextDisplay(details), accessory=discord.ui.Thumbnail(state["thumb"])))
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay("> Set the **team size** and **first to**, then pick **Manual selection** or **Random matchmaking**."))
        row = discord.ui.ActionRow()
        row.add_item(SquadSizeSelect(state))
        c.add_item(row)
        row_r = discord.ui.ActionRow()
        row_r.add_item(SquadRoundsSelect(state))
        c.add_item(row_r)
        row2 = discord.ui.ActionRow()
        for key, label, style in (("manual", "Manual selection", discord.ButtonStyle.primary),
                                  ("random", "Random matchmaking", discord.ButtonStyle.success)):
            b = discord.ui.Button(label=label, style=style)
            b.callback = self._picker(key)
            row2.add_item(b)
        c.add_item(row2)
        self.add_item(c)

    def _picker(self, pick: str):
        async def callback(interaction: discord.Interaction):
            st = self.state
            if not st["size"]:
                return await notice(interaction, "Team Size Needed", "> Select the team size first (2v2, 3v3, 5v5 or Custom).", accent=GREY)
            prof = store.d["profiles"].get(str(interaction.user.id), {})
            await interaction.response.send_modal(SquadModal(pick, st["size"], st["rounds"], prof))
        return callback


class SquadModal(discord.ui.Modal):
    def __init__(self, pick: str, size: int, rounds: int, prof: dict = None):
        super().__init__(title=f"Squad {squad_format(size)} | First to {rounds} | {'Manual' if pick == 'manual' else 'Random'}"[:45], timeout=600)
        self.pick, self.size, self.rounds = pick, size, rounds

        self.username = discord.ui.TextInput(placeholder="Your Roblox username", default=(prof or {}).get("roblox_name") or None,
                                             min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Roblox Username", description="Saved so you only type it once.", component=self.username))

        self.region = discord.ui.Select(placeholder="Choose a region", options=[
            discord.SelectOption(label=f"{r} Squad Ping", value=r) for r in TRYOUT_REGIONS])
        self.add_item(discord.ui.Label(text="Region", component=self.region))

        if pick == "manual":
            self.mates = discord.ui.UserSelect(placeholder=f"Select {size - 1} teammate(s)", min_values=size - 1, max_values=size - 1)
            self.add_item(discord.ui.Label(text="Your Teammates", description=f"Team A: you plus {size - 1} more player(s).", component=self.mates))
            self.enemies = discord.ui.UserSelect(placeholder=f"Select {size} opponent(s)", min_values=size, max_values=size)
            self.add_item(discord.ui.Label(text="Enemy Team", description=f"Team B: exactly {size}. The first to accept is Captain B.", component=self.enemies))
        else:
            self.friends = discord.ui.UserSelect(placeholder="Pre-add friends (optional)", min_values=0,
                                                 max_values=min(25, size * 2 - 1), required=False)
            self.add_item(discord.ui.Label(text="Pre-add Friends (optional)",
                                           description="They are pinged to join. Everyone else can join the lobby too.", component=self.friends))

        self.server = discord.ui.TextInput(placeholder="Roblox server link", min_length=10, max_length=400)
        self.add_item(discord.ui.Label(text="Server Link", description="Your server link. Players join it from the ticket.", component=self.server))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not is_authorized(interaction.guild_id) and not is_owner(interaction.user):
            return await notice(interaction, "Not Authorized", "> Rivalz is not authorized in this server yet.", accent=GREY)
        server = parse_server_link(self.server.value)
        if not server:
            return await notice(interaction, "Invalid Server Link", [SERVER_HELP, "> Copy the link again and press **Squad Up** again."])

        host = interaction.user
        guild = interaction.guild
        name = self.username.value.strip()
        saved = store.d["profiles"].get(str(host.id), {})
        if not (saved.get("roblox_id") and str(saved.get("roblox_name", "")).lower() == name.lower()):
            rb = await bot.roblox.user_by_name(name)
            if not rb:
                return await notice(interaction, "Not Found", "> That Roblox username was not found.")
            squad_save_profile(host.id, rb)

        async def real_member(u):
            if isinstance(u, discord.Member):
                return u
            try:
                return await guild.fetch_member(u.id)
            except discord.HTTPException:
                return None

        assigned, invited = None, []
        if self.pick == "manual":
            mates = list({u.id: u for u in self.mates.values}.values())
            enemies = list({u.id: u for u in self.enemies.values}.values())
            ids = [host.id] + [u.id for u in mates] + [u.id for u in enemies]
            if len(mates) != self.size - 1 or len(enemies) != self.size or len(set(ids)) != self.size * 2:
                return await notice(interaction, "Teams Not Valid",
                                    [f"> A **{squad_format(self.size)}** needs {self.size - 1} teammate(s) and {self.size} opponent(s).",
                                     "> Nobody can be picked twice, and you are already on your own team."])
            for u in mates + enemies:
                if u.bot:
                    return await notice(interaction, "Teams Not Valid", "> You cannot pick a bot.")
                if not await real_member(u):
                    return await notice(interaction, "Teams Not Valid", f"> {u.mention} is not in this server.")
            assigned = [[host.id] + [u.id for u in mates], [u.id for u in enemies]]
        else:
            for u in self.friends.values:
                if u.id != host.id and not u.bot and u.id not in invited:
                    invited.append(u.id)

        cfg = {"size": self.size, "pick": self.pick, "server": server, "assigned": assigned, "invited": invited, "region": self.region.values[0]}
        await create_lobby(interaction, cfg, self.rounds)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"SquadModal error: {error!r}")


async def create_lobby(interaction: discord.Interaction, cfg: dict, rounds: int):
    """interaction must already be deferred (ephemeral). Posts the lobby card with the host already joined."""
    host = interaction.user
    prof = roblox_of(host.id)
    if not prof:
        return await notice(interaction, "Username Needed", "> Enter your Roblox username and try again.")
    if not is_owner(host):
        for L in squad_lobbies().values():
            if L["status"] in ("open", "starting") and (L["host"] == host.id or host.id in lobby_ids(L)):
                return await notice(interaction, "Request Failed", "> You already have an open squad lobby. Finish or cancel it first.")
    lobby_id = cfg_channel_id(interaction.guild_id, 'squad_lobby')
    chan = await get_channel_safe(lobby_id) if lobby_id else None
    if not chan:
        return await notice(interaction, "No Lobby Channel", "> Ask the owner to run `/build` to set up the squad lobby channel.")
    lid = uuid.uuid4().hex[:8]
    L = {
        "id": lid, "guild_id": interaction.guild_id, "channel_id": chan.id, "message_id": None,
        "host": host.id, "size": cfg["size"], "pick": cfg["pick"], "rounds": rounds, "server": cfg["server"],
        "assigned": cfg.get("assigned"), "invited": cfg.get("invited") or [], "captain_b": None,
        "players": [{"discord_id": host.id, **prof}], "status": "open",
        "created": time.time(), "expires": time.time() + EXPIRY_MINUTES * 60,
    }
    region = L["region"] = cfg["region"]
    role = squad_ping_role(interaction.guild, region)
    if not role:
        try:
            role = await interaction.guild.create_role(name=f"{region} Squad Ping", reason="Rivalz region ping")
        except discord.HTTPException as exc:
            print(f"Could not create the {region} squad ping role: {exc!r}")
    L["ping_role"] = getattr(role, "id", None)
    manual = L["pick"] == "manual"
    pings = [] if manual else (cfg.get("invited") or [])          # manual rivals are invited in their DMs
    if manual:
        pings = [u for u in L["assigned"][0] if u != host.id]     # teammates are pinged in the lobby channel
    top = ("Squad Up: " + " ".join(f"<@{u}>" for u in pings) + " press **Join** to play.") if pings else None
    try:
        msg = await send_role_ping(chan, role, users=True, view=lobby_view(L, top_text=top))
    except discord.HTTPException as exc:
        print(f"Could not post the squad lobby: {exc!r}")
        return await notice(interaction, "Request Failed", "> I could not post the lobby there. Check my Send Messages permission in the lobby channel.")
    L["message_id"] = msg.id
    squad_lobbies()[lid] = L
    store.save()
    await notify_ping_preferences(chan, interaction.guild_id, "match:spar", msg.jump_url)

    undelivered = []
    if manual:       # first to accept: every rival gets a DM invite, the first to press Accept is Captain B
        for uid in L["assigned"][1]:
            sent = None
            try:
                sent = await try_dm(await bot.fetch_user(uid), invite_view(L, host))
            except discord.HTTPException:
                pass
            if not sent:
                undelivered.append(uid)

    lines = [f"> Your **{squad_format(L['size'])}** lobby is live in {chan.mention}.",
             "> Players press **Join**. When it is full the teams are announced and the ticket opens."]
    if manual:
        lines.append("> You are **Captain A**. The first rival to press **Accept** in their DMs becomes **Captain B**.")
    sections = [lines, [field("Teams", SQUAD_PICK[L["pick"]]), field("Rounds", rounds_text(rounds)),
                        f"> Expires <t:{int(L['expires'])}:R>."]]
    if undelivered:
        sections.append(["> I could not DM " + ", ".join(f"<@{u}>" for u in undelivered) +
                         " (DMs closed). They can press **Join** in the lobby instead, and the first rival in becomes Captain B."])
    await interaction.followup.send(view=build_card(
        "Lobby Opened", sections, accent=SQUAD_COLOUR, buttons=[discord.ui.Button(label="Open Lobby", url=msg.jump_url)]), ephemeral=True)

# ==================== Bot and application commands ====================
"""
Rivalz - FILE 3 of 3 - main.py  (RUN THIS ONE:  py main.py)
The Bot class, leaderboards (images, storage, streaks, names), /authorize + /build, slash commands, /member stats.
See rivalz_core.py for the overview of all three files.
"""



def late_click(error) -> bool:
    """True for Discord's 'Unknown interaction' (10062): the click reached the bot after Discord's 3 second limit."""
    err = getattr(error, "original", error)
    return isinstance(err, discord.NotFound) and getattr(err, "code", None) == 10062


# ============================================================ bot
class DeauthorizeConfirm(discord.ui.View):
    """Owner confirmation: switch Rivalz off for a server and leave it. Nothing is deleted."""
    def __init__(self, gid: int):
        super().__init__(timeout=120)
        self.gid = gid

    @discord.ui.button(label="Deauthorize and leave", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_owner(interaction.user):
            return await interaction.response.send_message("Owner only.", ephemeral=True)
        await interaction.response.send_message("Deauthorized. Leaving the server now.", ephemeral=True)
        gcfg(self.gid)["authorized"] = False
        gcfg(self.gid)["legacy"] = False
        store.save()
        self.stop()
        guild = bot.get_guild(self.gid)
        if guild:
            await guild.leave()


class GuardedTree(app_commands.CommandTree):
    """Every slash command is owner only, except /ping (it works for everyone, in any server)."""
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_owner(interaction.user):
            return True
        cmd = interaction.command
        if cmd is not None and cmd.qualified_name in ("ping", "member stats", "streak"):     # /ping, /member stats and /streak work for everyone
            return True
        await safe_reply(interaction, "Owner only.")
        return False


def migrate_legacy():
    """Your original server keeps working: it is marked authorized and keeps its existing channels and categories."""
    for guild in bot.guilds:
        if not guild.get_channel(LEGACY["panel"]):
            continue
        if str(guild.id) in store.d["guilds"] and is_authorized(guild.id):
            continue
        g = gcfg(guild.id)
        g["authorized"], g["legacy"] = True, True
        for key in ("panel", "log", "results", "duel_lb", "streaks"):
            if guild.get_channel(LEGACY[key]):
                g["ch"][key] = LEGACY[key]
        g["cat"].update(main=LEGACY["cat_main"], tickets=LEGACY["cat_tickets"])
        print(f"Moved {guild.name} onto the per-server setup.")
    store.save()


class Rivalz(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # needed to read the gank image and the "Rivalz <command>" messages
        intents.members = os.getenv("MEMBERS_INTENT", "").strip().lower() in ("1", "true", "yes")  # optional, see README note
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, tree_cls=GuardedTree)
        self.session: aiohttp.ClientSession = None
        self.roblox: RobloxClient = None
        self._ready_once = False

    async def setup_hook(self):
        self.session = aiohttp.ClientSession()
        self.roblox = RobloxClient(self.session)
        self.add_dynamic_items(ChallengeButton, TicketButton, ReopenButton, OpenGankButton, LbButton, LbPage, LbSelect, LbJump,
                               SpectateButton, LogSpectatorsButton, RemoveSpectatorButton,
                               SquadLobbyButton, SquadTicketButton, SquadInviteButton, TryoutButton,
                               TryoutReapplyButton, SquadReopenButton, MatchSpectateButton, TicketEditButton,
                               TrainingButton, TrainingReopenButton)
        self.add_view(PingPreferencesView())
        self.add_view(PanelView())   # keeps the panel working after a restart
        if store.d.get("sync_hash") != CODE_HASH:   # sync only after an update, to avoid rate limits
            await self.tree.sync()
            store.d["sync_hash"] = CODE_HASH
            store.save()
        expiry_loop.start()

    async def close(self):
        if self.session:
            await self.session.close()
        await super().close()

    async def on_ready(self):
        print(f"Rivalz online as {self.user} ({self.user.id})")
        if self._ready_once:
            return
        self._ready_once = True
        updated = store.d.get("code_hash") != CODE_HASH   # a new main.py was uploaded
        print(f"Data folder: {DATA_DIR} | version {CODE_HASH}{' (new version)' if updated else ''}")
        store.d["code_hash"] = CODE_HASH   # remembered right away, so a crash and restart is not treated as a new version
        store.save()
        migrate_legacy()
        restore_authorization(self.guilds)
        recover_matches()
        backfill_matches()
        for guild in self.guilds:
            try:
                gcfg(guild.id)
                adopt_legacy_extras(guild)
                if is_authorized(guild.id) and gcfg(guild.id)["ch"].get("panel"):
                    await post_panel(guild, force=updated)
            except Exception as exc:
                print(f"Start-up panel check failed in {guild.name}: {exc!r}")
        if not lbstore.d["matches"] and not lbstore.d.get("reset_id"):  # nothing saved: rebuild from the result cards
            for guild in self.guilds:
                rid = gcfg(guild.id)["ch"].get("results") or (LEGACY["results"] if guild.get_channel(LEGACY["results"]) else None)
                rchan = guild.get_channel(rid) if rid else None
                if not rchan:
                    continue
                try:
                    scanned, added = await rebuild_from_results(guild, rchan)
                    print(f"Leaderboard rebuilt from #{rchan.name} in {guild.name}: {added} matches ({scanned} result cards read).")
                except Exception as exc:
                    print(f"Could not rebuild the leaderboard from {guild.name}: {exc!r}")
        store.save()
        if updated:  # new version: fresh leaderboards, and every open ticket gets the newest layout and permissions
            for guild in self.guilds:
                if is_authorized(guild.id):
                    try:
                        await refresh_guild_cards(guild)
                    except Exception as exc:
                        print(f"Could not refresh {guild.name} after the update: {exc!r}")
        asyncio.create_task(refresh_wide_duel_banners())
        asyncio.create_task(upgrade_tryout_data())
        for t in list(store.d["tickets"].values()):  # an old ticket that was still waiting for a gank: finish it
            if t.get("status") == "ended":
                ch_ = self.get_channel(t["channel_id"])
                if ch_:
                    asyncio.create_task(finalize_match(ch_, t))
        store.d["code_hash"] = CODE_HASH
        store.save()
        lb_loop.start()  # draws the leaderboards now and then every 5 minutes
        health_loop.start()  # every 10 minutes: every authorized server still has its panel, boards and channels

    async def on_message(self, message: discord.Message):
        try:
            await count_ticket_message(message)  # 15 / 30 / 45 ... messages -> Match Details card
        except Exception as exc:
            print(f"Message counter error: {exc!r}")
        try:  # a gank image sent while the match is waiting for it (fighters, spectators, staff)
            await handle_gank_message(message)
        except Exception as exc:
            print(f"Gank handler error: {exc!r}")
        try:  # .member stats / /member stats / ?member stats typed as a normal message
            if message.guild and not message.author.bot and message.content and MEMBER_STATS_RE.match(message.content):
                asyncio.create_task(member_stats_text(message))
        except Exception as exc:
            print(f"Member stats trigger error: {exc!r}")
        try:  # "R ping", "Rivalz open general" ... only known commands are answered
            if (message.guild and not message.author.bot and message.content
                    and (RIVALZ_WORD.search(message.content) or R_LEAD.match(message.content))):
                asyncio.create_task(rivalz_task(message))
        except Exception as exc:
            print(f"Rivalz trigger error: {exc!r}")
        await super().on_message(message)

    async def on_guild_channel_delete(self, channel):
        if squad_tickets().pop(str(getattr(channel, "id", 0)), None) is not None:   # a squad ticket removed by hand
            store.save()
        removed_tryout = tryout_tickets().pop(str(getattr(channel, "id", 0)), None)
        if removed_tryout is not None:
            store.d.setdefault("tryout_archive", []).append(dict(removed_tryout))
            del store.d["tryout_archive"][:-300]
            store.save()
            await tryout_log(removed_tryout, "Deleted manually")
            await refresh_tryout_announce(dict(removed_tryout, status="ended", deleted=True))
        removed_training = training_tickets().get(str(getattr(channel, "id", 0)))
        if removed_training is not None:   # still re-openable from the log
            key = archive_training(removed_training)
            await training_log(removed_training, "Deleted manually", archive_key=key)
            await refresh_training_announce(dict(removed_training, status="ended", deleted=True))
        t = store.d["tickets"].get(str(getattr(channel, "id", 0)))
        if t and t.get("ongoing_msg"):  # a ticket removed by hand: take its live card down too
            await clear_ongoing(t)

    async def on_guild_join(self, guild: discord.Guild):
        gcfg(guild.id)
        store.save()
        await ensure_readme(guild)
        if is_authorized(guild.id):   # the server is already set up (its data was kept): just repair and repost
            try:
                await build_guild(guild)
                await post_panel(guild)
                await refresh_leaderboards(guild, repost=True)
                await tell_owner(f"Rivalz re-joined **{guild.name}** (`{guild.id}`). It was already authorized, so the channels, panel and leaderboards were repaired automatically.")
            except Exception as exc:
                print(f"Re-join repair failed in {guild.name}: {exc!r}")
                await tell_owner(f"Rivalz re-joined **{guild.name}** (`{guild.id}`) but could not repair it: `{exc!r}`. Run `/build`.")
            return
        await tell_owner(f"Rivalz joined **{guild.name}** (`{guild.id}`). Run `/authorize` there, then `/build`.")


bot = Rivalz()


async def post_panel(guild, force=True) -> bool:
    """force=False (a plain restart): the panel is left alone when it is already up to date."""
    channel_id = cfg_channel_id(guild.id, "panel")
    if not channel_id:
        print(f"{guild.name}: no panel channel yet (run /build).")
        return False
    try:
        channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
        pcfg = gcfg(guild.id)
        if not force and pcfg.get("panel_ver") == CODE_HASH and pcfg.get("panel_msg"):
            try:
                await channel.fetch_message(pcfg["panel_msg"])
                print(f"Panel in {guild.name} is already up to date, left alone.")
                return True
            except discord.HTTPException:
                pass  # it is gone: post it again below
        try:
            async for message in channel.history(limit=50):
                if message.author.id == bot.user.id:
                    try:
                        await message.delete()
                    except discord.HTTPException:
                        pass
        except discord.Forbidden:
            print("Missing Read Message History in the panel channel; old panels were not removed.")
        if GIF_PATH and os.path.exists(GIF_PATH):
            sent = await channel.send(view=PanelView(), file=discord.File(GIF_PATH, filename="panel.gif"))
        else:
            print("panel.gif not found next to main.py (or in assets/), posting the panel without the banner.")
            sent = await channel.send(view=PanelView())
        pcfg["panel_msg"], pcfg["panel_ver"] = sent.id, CODE_HASH
        store.save()
        print(f"Panel posted in {guild.name}.")
        return True
    except discord.Forbidden:
        print("Could not post the panel: the bot needs View Channel and Send Messages in the panel channel.")
    except discord.NotFound:
        print("Could not post the panel: the panel channel no longer exists (run /build).")
    except Exception as exc:
        print(f"Could not post the panel: {exc!r}")
    return False


@tasks.loop(seconds=60)
async def expiry_loop():
    now = time.time()
    for ch in list(store.d["challenges"].values()):
        if ch["status"] != "pending" or ch["expires"] > now:
            continue
        ch["status"] = "expired"
        store.save()
        m = MODES[ch["mode"]]
        await edit_dm(ch, build_card(
            "Challenge Expired",
            summary_sections(ch, f"<@{ch['requester']}>", f"<@{ch['opponent']}>") + ["> You did not respond in time."],
            accent=GREY))
        try:
            requester = await bot.fetch_user(ch["requester"])
            await try_dm(requester, build_card(
                "Challenge Expired",
                [f"> Your **{m['name']}** request got no reply and has expired.",
                 [field("Mode", m["name"]), field("Rounds", rounds_text(ch["rounds"]))]],
                accent=GREY))
        except discord.HTTPException:
            pass
    await squad_expiry()   # squad lobbies that never filled up


@expiry_loop.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


# ============================================================ leaderboard images (Pillow)
FONT_DIRS = (os.path.join(BASE_DIR, "assets", "fonts"), os.path.join(BASE_DIR, "fonts"), BASE_DIR)
FONT_FILES = {
    "bold": ("Poppins-Bold.ttf", "DejaVuSans-Bold.ttf"),
    "medium": ("Poppins-Medium.ttf", "DejaVuSans.ttf"),
    "regular": ("Poppins-Regular.ttf", "DejaVuSans.ttf"),
}
_FONTS = {}


def lb_font(weight: str, size: int):
    from PIL import ImageFont
    key = (weight, size)
    if key in _FONTS:
        return _FONTS[key]
    font = None
    for name in FONT_FILES[weight]:
        for folder in FONT_DIRS + ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "/Library/Fonts",
                                   "C:\\Windows\\Fonts"):
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                try:
                    font = ImageFont.truetype(path, size)
                    break
                except Exception:
                    font = None
        if font:
            break
    if font is None:
        try:
            font = ImageFont.load_default(size=size)  # Pillow 10.1+
        except TypeError:
            font = ImageFont.load_default()
    _FONTS[key] = font
    return font


LB_W = 1000
LB_PAGE = 10  # fighters per page (page 1 = podium + ranks 4 to 10)
LB_PERIODS = {"day": "Daily", "week": "Weekly", "all": "All-time"}
C_CARD, C_CARD_LINE = (17, 38, 46), (31, 100, 112)
C_PANEL, C_ROW, C_ROW_LINE = (18, 53, 64), (22, 38, 46), (42, 68, 82)
C_TEXT, C_MUTED, C_CYAN = (236, 244, 247), (130, 150, 160), (34, 211, 238)
C_GOLD, C_SILVER, C_BRONZE = (246, 212, 66), (168, 182, 198), (217, 138, 43)


def _rounded_avatar(data, size, radius, fallback_text="?", tint=(60, 90, 110)):
    from PIL import Image, ImageDraw
    im = None
    if data:
        try:
            im = Image.open(io.BytesIO(data)).convert("RGBA").resize((size, size), Image.LANCZOS)
        except Exception:
            im = None
    if im is None:
        im = Image.new("RGBA", (size, size), tint + (255,))
        d = ImageDraw.Draw(im)
        d.text((size / 2, size / 2), (fallback_text or "?")[:1].upper(), font=lb_font("bold", int(size * 0.5)),
               fill=C_TEXT, anchor="mm")
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(im, (0, 0), mask)
    return out


def _fit_text(draw, text, weight, size, max_w, min_size=14):
    while size > min_size:
        f = lb_font(weight, size)
        if draw.textlength(text, font=f) <= max_w:
            return f, text
        size -= 2
    f = lb_font(weight, min_size)
    while text and draw.textlength(text + "...", font=f) > max_w:
        text = text[:-1]
    return f, text + "..."


def _crown(draw, cx, base_y, w=120, h=64):
    x0, x1 = cx - w // 2, cx + w // 2
    top = base_y - h
    pts = [(x0, base_y), (x0 - 8, top + 14), (x0 + w * 0.22, top + h * 0.45), (cx, top),
           (x1 - w * 0.22, top + h * 0.45), (x1 + 8, top + 14), (x1, base_y)]
    draw.polygon(pts, fill=C_GOLD)
    draw.rectangle((x0, base_y - 10, x1, base_y), fill=(214, 172, 36))
    for px, py in ((x0 - 8, top + 14), (cx, top), (x1 + 8, top + 14)):
        draw.ellipse((px - 7, py - 7, px + 7, py + 7), fill=(255, 232, 120))


def _medal(draw, cx, cy, colour, r=24):
    pts = [(cx + r * math.cos(math.radians(60 * i - 30)), cy + r * math.sin(math.radians(60 * i - 30))) for i in range(6)]
    draw.polygon(pts, fill=colour)
    inner = [(cx + (r - 8) * math.cos(math.radians(60 * i - 30)), cy + (r - 8) * math.sin(math.radians(60 * i - 30)))
             for i in range(6)]
    draw.polygon(inner, fill=tuple(max(0, c - 70) for c in colour))


LB_OUT_W = 400  # finished picture width in pixels; fits a narrow Discord window


def _shrink(im):
    from PIL import Image
    return im.resize((LB_OUT_W, max(1, round(im.height * LB_OUT_W / im.width))), Image.LANCZOS)


def render_podium(mode_name, period_label, podium, avatars):
    """Title + the top 3 with their profile pictures. podium: list of dicts (rank, uid, name, w, l)."""
    from PIL import Image, ImageDraw, ImageFilter
    H = 560
    im = Image.new("RGBA", (LB_W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im, "RGBA")
    d.rounded_rectangle((20, 8, LB_W - 20, H - 8), radius=34, fill=C_CARD + (255,), outline=C_CARD_LINE, width=3)
    d.text((LB_W / 2, 52), "Leaderboard", font=lb_font("bold", 46), fill=C_TEXT, anchor="mm")
    d.text((LB_W / 2, 100), f"{mode_name}  |  {period_label}", font=lb_font("medium", 27), fill=C_CYAN, anchor="mm")
    top, bottom = 130, H - 20
    d.rounded_rectangle((42, top, LB_W - 42, bottom), radius=30, fill=C_PANEL, outline=(34, 150, 170), width=2)
    slots = {1: (500, 300, 190, C_GOLD), 2: (240, 312, 140, C_SILVER), 3: (760, 312, 140, C_BRONZE)}
    by_rank = {e["rank"]: e for e in podium}
    for rank, (cx, cy, size, colour) in slots.items():
        e = by_rank.get(rank)
        y0 = cy - size // 2
        glow = Image.new("RGBA", (size + 80, size + 80), (0, 0, 0, 0))
        ImageDraw.Draw(glow).rounded_rectangle((40, 40, size + 40, size + 40), radius=34, fill=colour + (70,))
        glow = glow.filter(ImageFilter.GaussianBlur(14))
        im.alpha_composite(glow, (cx - size // 2 - 40, y0 - 40))
        d = ImageDraw.Draw(im, "RGBA")
        border = 6 if rank == 1 else 5
        d.rounded_rectangle((cx - size // 2 - border, y0 - border, cx + size // 2 + border, y0 + size + border),
                            radius=int(size * 0.2) + border, fill=colour if e else (60, 80, 90))
        av = _rounded_avatar(avatars.get(e["uid"]) if e else None, size, int(size * 0.2), (e or {}).get("name", "?"),
                             tint={1: (14, 130, 160), 2: (50, 90, 150), 3: (170, 110, 40)}[rank])
        im.alpha_composite(av, (cx - size // 2, y0))
        d = ImageDraw.Draw(im, "RGBA")
        if rank == 1:
            _crown(d, cx, y0 - 6, w=110, h=56)
        else:
            _medal(d, cx, y0 - 26, colour, r=22)
        ny = y0 + size + 24
        if e:
            f, txt = _fit_text(d, f"@{e['name']}", "medium", 29 if rank == 1 else 26, 260)
            d.text((cx, ny), txt, font=f, fill=colour, anchor="mm")
            d.text((cx, ny + 36), f"{e['w']} Wins", font=lb_font("bold", 34 if rank == 1 else 30), fill=colour, anchor="mm")
            d.text((cx, ny + 70), f"W {e['w']}   L {e['l']}", font=lb_font("regular", 22), fill=C_MUTED, anchor="mm")
        else:
            d.text((cx, ny + 10), "No one yet", font=lb_font("medium", 24), fill=C_MUTED, anchor="mm")
    d.text((LB_W / 2, bottom - 20), f"Ranked by wins  |  {mode_name}", font=lb_font("regular", 21), fill=C_MUTED, anchor="mm")
    out = io.BytesIO()
    _shrink(im).save(out, "PNG")
    return out.getvalue()


def render_list(entries, avatars):
    """Rows like the mock-up (rank, picture, name over W/L, wins). entries: dicts (rank, uid, name, w, l)."""
    from PIL import Image, ImageDraw
    row_h, gap = 84, 9
    H = 26 + len(entries) * (row_h + gap) + 18
    im = Image.new("RGBA", (LB_W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im, "RGBA")
    d.rounded_rectangle((20, 0, LB_W - 20, H - 4), radius=34, fill=C_CARD + (255,), outline=C_CARD_LINE, width=3)
    y = 22
    for e in entries:
        hl = e.get("hl")   # the row of the member who pressed My Rank
        d.rounded_rectangle((50, y, LB_W - 50, y + row_h), radius=24, fill=(26, 66, 78) if hl else C_ROW,
                            outline=C_GOLD if hl else C_ROW_LINE, width=4 if hl else 2)
        d.text((100, y + row_h / 2), str(e["rank"]), font=lb_font("bold", 32), fill=C_TEXT, anchor="mm")
        av = _rounded_avatar(avatars.get(e["uid"]), 62, 14, e.get("name", "?"))
        im.alpha_composite(av, (146, y + 11))
        d = ImageDraw.Draw(im, "RGBA")
        f, txt = _fit_text(d, f"@{e['name']}", "medium", 28, 520)
        d.text((226, y + 29), txt, font=f, fill=C_TEXT, anchor="lm")
        d.text((226, y + 61), f"W {e['w']}  L {e['l']}", font=lb_font("regular", 21), fill=C_MUTED, anchor="lm")
        d.text((LB_W - 90, y + row_h / 2), f"{e['w']} Wins", font=lb_font("bold", 30), fill=C_CYAN, anchor="rm")
        y += row_h + gap
    out = io.BytesIO()
    _shrink(im).save(out, "PNG")
    return out.getvalue()


# ============================================================ leaderboard storage
class LbStore:
    """Every decided match is a row in the PostgreSQL table `matches` (one row per ticket), apart from the ticket data,
    so ticket clean-ups can never touch it. self.d["matches"] is the in-memory copy; save() writes only what changed."""
    def __init__(self, legacy_json: str):
        self.legacy = legacy_json
        self.d = {"matches": [], "backfilled": False, "adjust": {}}
        self._keys = set()
        self._rows = {}
        for g, m, n, ts, w, l, ws, ls in DB.execute("SELECT g, m, n, ts, w, l, ws, ls FROM matches"):
            self.d["matches"].append({"g": g, "m": m, "n": n, "ts": ts, "w": w, "l": l, "ws": ws, "ls": ls})
            self._keys.add((g, m, n))
            self._rows[(g, m, n)] = (g, m, n, ts, w, l, ws, ls)
        self.d["reset_id"] = None
        meta = DB.execute("SELECT value FROM kv WHERE key = 'lb_meta'").fetchone()
        if meta:
            try:
                info = json.loads(meta[0])
                self.d["backfilled"] = bool(info.get("backfilled"))
                self.d["reset_id"] = info.get("reset_id")
                self.d["adjust"] = info.get("adjust") or {}
            except Exception:
                pass
        if not self.d["matches"] and not self.d["reset_id"]:  # after a reset, old files are never pulled back in
            self._import_json()

    def _import_json(self):
        """New database: pull in an older leaderboard_data.json (or its .bak / snapshots) once."""
        folder = os.path.join(os.path.dirname(self.legacy), "lb_snapshots")
        snaps = sorted((os.path.join(folder, f) for f in os.listdir(folder)), reverse=True) if os.path.isdir(folder) else []
        for cand in [self.legacy, self.legacy + ".bak"] + snaps:
            try:
                with open(cand, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data.get("matches"), list) and data["matches"]:
                    self.d["matches"] = data["matches"]
                    self.d["backfilled"] = bool(data.get("backfilled"))
                    self.save()
                    print(f"Leaderboard: imported {len(self.d['matches'])} matches from {cand}.")
                    return
            except Exception:
                continue

    def save(self):
        cur = {}
        for x in self.d["matches"]:
            try:
                row = (int(x["g"]), str(x["m"]), int(x["n"]), int(x["ts"]), int(x["w"]), int(x["l"]),
                       int(x.get("ws") or 0), int(x.get("ls") or 0))
            except Exception:
                continue
            cur[(row[0], row[1], row[2])] = row
        gone = [k for k in self._keys if k not in cur]
        new = [cur[k] for k in cur if self._rows.get(k) != cur[k]]
        meta = json.dumps({"backfilled": bool(self.d.get("backfilled")), "reset_id": self.d.get("reset_id"),
                           "adjust": self.d.get("adjust") or {}})
        with DB:  # one transaction: all or nothing
            DB.executemany("DELETE FROM matches WHERE g = ? AND m = ? AND n = ?", gone)
            DB.executemany("INSERT INTO matches (g, m, n, ts, w, l, ws, ls) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (g, m, n) DO UPDATE SET ts = excluded.ts, w = excluded.w, l = excluded.l, ws = excluded.ws, ls = excluded.l", new)
            DB.execute("INSERT INTO kv (key, value) VALUES ('lb_meta', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                       (meta,))
        self._keys = set(cur)
        self._rows = dict(cur)
        daily_backup()


lbstore = LbStore(os.path.join(DATA_DIR, "leaderboard_data.json"))
if store.d.get("matches") and not lbstore.d["matches"]:  # matches saved by the earlier version move over once
    lbstore.d["matches"] = store.d["matches"]
    store.d["matches"] = []
    lbstore.save()
    store.save()


def apply_lb_reset():
    """One time only: wipes every leaderboard match so the boards start fresh. A copy of the old database is kept
    next to the bot first (rivalz_before_reset_<time>.sqlite3). Old result cards / tickets are NOT re-imported."""
    if not LB_RESET_ID or lbstore.d.get("reset_id") == LB_RESET_ID:
        return
    old = len(lbstore.d["matches"])
    try:
        dest = os.path.join(DATA_DIR, f"rivalz_before_reset_{datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S')}.sqlite3")
        out = sqlite3.connect(dest)
        try:
            DB.backup(out)
        finally:
            out.close()
        print(f"Leaderboard reset: safety copy saved as {dest}")
    except Exception as exc:
        print(f"Leaderboard reset: could not save a safety copy ({exc!r}), resetting anyway.")
    lbstore.d["matches"] = []
    lbstore.d["backfilled"] = True   # nothing may be rebuilt from old tickets
    lbstore.d["reset_id"] = LB_RESET_ID
    store.d["matches"] = []
    lbstore.save()
    store.save()
    print(f"Leaderboard reset: {old} matches cleared. Starting fresh.")


apply_lb_reset()


# ============================================================ match stats (feed the leaderboards)
def period_start(period: str) -> float:
    now = datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return midnight.timestamp()
    if period == "week":
        return (midnight - timedelta(days=now.weekday())).timestamp()
    return 0.0


def unrecord_match(gid, mode, number) -> int:
    before = len(lbstore.d["matches"])
    lbstore.d["matches"] = [x for x in lbstore.d["matches"] if not (x["g"] == gid and x["m"] == mode and x["n"] == number)]
    removed = before - len(lbstore.d["matches"])
    if removed:
        lbstore.save()
    return removed


def match_row(t, ts):
    w = winner_index(t)
    if w is None:
        return None
    return {"g": t["guild_id"], "m": t["mode"], "n": t["number"], "ts": int(ts),
            "w": t["p"][w]["discord_id"], "l": t["p"][1 - w]["discord_id"],
            "ws": t["scores"][w], "ls": t["scores"][1 - w]}


def record_match(t) -> bool:
    """Called when a ticket ends. Only decided matches count (a draw or a missing score counts for nobody)."""
    row = match_row(t, time.time())
    if not row:
        return False
    unrecord_match(row["g"], row["m"], row["n"])  # never count one ticket twice
    try:
        before = streak_table(row["m"]) if row["m"] in STREAK_MODES else None   # streaks WITHOUT this match
    except Exception as exc:
        print(f"Streak table error: {exc!r}")
        before = None
    lbstore.d["matches"].append(row)
    lbstore.save()
    if before is not None:
        queue_streak_events(row, before)
    return True


# ============================================================ win streaks
# A streak = decided matches won in a row without a loss. Duels have their own streak (STREAK_MODES=duel).
# Nothing extra is stored: every streak is replayed from the saved matches, so the leaderboard data is never touched
# and streaks that already exist in your history count straight away.
#   * announcements at STREAK_MIN (10), then every STREAK_STEP (5): 10, 15, 20, 25 ...
#   * /set count changes count too: extra wins are added to the streak, extra losses reset it
#   * beating a member who is on a streak (STREAK_MIN+) ends it: they go back to 0 and the winner gets
#     STREAK_BREAK_BONUS (2) streak for that win, NOT the loser's whole streak.
STREAK_MIN = max(2, env_int("STREAK_MIN", 10))
STREAK_STEP = max(1, env_int("STREAK_STEP", 5))
STREAK_BREAK_BONUS = max(1, env_int("STREAK_BREAK_BONUS", 2))
STREAK_MODES = tuple(m for m in re.findall(r"[a-z]+", os.getenv("STREAK_MODES", "duel").lower()) if m in LB_MODES) or ("duel",)
STREAK_STYLES = {
    "line": ("STREAK ON THE LINE", 0xE74C3C),
    "one": ("ONE WIN AWAY", 0xF1C40F),
    "best": ("NEW PERSONAL BEST", 0x1ABC9C),
    "record": ("SERVER RECORD", 0x9B59B6),
    "milestone": ("STREAK MILESTONE", 0xE67E22),
    "ended": ("STREAK ENDED", 0x95A5A6),
}


def streak_table(mode, matches=None):
    """Replay every decided match of one mode, oldest first.
    -> {user_id: {cur, best, prev_best, start, victim}}  (best = longest ever, prev_best = best before the current run)"""
    timeline = [(x["ts"], x["n"], x) for x in (lbstore.d["matches"] if matches is None else matches) if x["m"] == mode]
    if matches is None:   # wins / losses added by hand with /set count
        timeline += [(m["ts"], -1, m) for m in (store.d.get("streak_manual") or []) if m.get("m") == mode]
    timeline.sort(key=lambda e: (e[0], e[1]))
    users = {}

    def get(uid):
        return users.setdefault(uid, {"cur": 0, "best": 0, "prev_best": 0, "start": 0, "victim": None})

    for _ts, _n, x in timeline:
        if "uid" in x:   # a manual /set count change
            u = get(x["uid"])
            if x["dl"] > 0:
                u["cur"] = 0
            if x["dw"] > 0:
                if u["cur"] == 0:
                    u["start"], u["prev_best"] = x["ts"], u["best"]
                u["cur"] += x["dw"]
                u["best"] = max(u["best"], u["cur"])
            elif x["dw"] < 0 and x["dl"] <= 0:
                u["cur"] = max(0, u["cur"] + x["dw"])
            continue
        w, l = get(x["w"]), get(x["l"])
        gain = STREAK_BREAK_BONUS if l["cur"] >= STREAK_MIN else 1
        l["cur"] = 0                                    # a loss always sends the streak back to 0
        if w["cur"] == 0:
            w["start"], w["prev_best"] = x["ts"], w["best"]
        w["cur"] += gain
        w["best"] = max(w["best"], w["cur"])
        w["victim"] = x["l"]
    return users


def next_milestone(n: int) -> int:
    if n < STREAK_MIN:
        return STREAK_MIN
    return STREAK_MIN + ((n - STREAK_MIN) // STREAK_STEP + 1) * STREAK_STEP


def streak_events(row, before, after):
    """What happened to the streaks because of this one match. before/after = streak_table() without/with it."""
    w, l = row["w"], row["l"]
    out = []
    bl = before.get(l) if l is not None else None
    if bl and bl["cur"] >= STREAK_MIN:
        out.append({"kind": "ended", "n": bl["cur"], "winner": w, "loser": l, "lasted": row["ts"] - bl["start"]})
    b = (before.get(w) or {}).get("cur", 0)
    aw = after.get(w)
    if aw:
        a = aw["cur"]
        crossed = [k for k in range(STREAK_MIN, a + 1, STREAK_STEP) if k > b]
        if crossed:
            n = max(crossed)
            rec_n, rec_u = max(((u["best"], uid) for uid, u in before.items()), default=(0, None))
            if n > rec_n:
                out.append({"kind": "record", "n": n, "user": w, "prev": rec_n, "holder": rec_u})
            elif n > aw["prev_best"]:
                out.append({"kind": "best", "n": n, "user": w, "prev": aw["prev_best"]})
            else:
                out.append({"kind": "milestone", "n": n, "user": w, "victim": l})
        else:
            nxt = next_milestone(a)
            if nxt - a == 1 and a > b:
                out.append({"kind": "one", "n": a, "next": nxt, "user": w, "victim": l})
    return out


def queue_streak_events(row, before):
    try:
        events = streak_events(row, before, streak_table(row["m"]))
        if events:
            asyncio.get_running_loop().create_task(post_streak_events(row["g"], row["m"], events))
    except Exception as exc:
        print(f"Streak events error: {exc!r}")


def fmt_span(seconds) -> str:
    seconds = max(0, int(seconds))
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    if d:
        return f"{d} day{'s' if d != 1 else ''}"
    if h:
        return f"{h} hour{'s' if h != 1 else ''}"
    m = max(1, r // 60)
    return f"{m} minute{'s' if m != 1 else ''}"


def render_badge(number, colour: int) -> bytes:
    """The hexagon with the streak number (like the mock-up), drawn big and shrunk for smooth edges."""
    from PIL import Image, ImageDraw
    rgb = ((colour >> 16) & 255, (colour >> 8) & 255, colour & 255)
    S, OUT = 640, 160
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    cx = cy = S / 2
    r = S * 0.46
    pts = [(cx + r * math.cos(math.radians(60 * i - 90)), cy + r * math.sin(math.radians(60 * i - 90))) for i in range(6)]
    d.polygon(pts, fill=tuple(int(c * 0.2) + 16 for c in rgb) + (255,))
    d.line(pts + [pts[0]], fill=rgb + (255,), width=26, joint="curve")
    txt = str(number)
    size = 300 if len(txt) <= 2 else 230
    d.text((cx, cy + 6), txt, font=lb_font("bold", size), fill=rgb + (255,), anchor="mm")
    out = io.BytesIO()
    im.resize((OUT, OUT), Image.LANCZOS).save(out, "PNG")
    return out.getvalue()


async def send_streak_card(gid, kind, number, main, small, mode=None):
    title, colour = STREAK_STYLES[kind]
    if mode and len(STREAK_MODES) > 1:
        small += f" · {MODES[mode]['name']}"
    png = await asyncio.to_thread(render_badge, number, colour)
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=colour)
    flame = "" if kind == "ended" else "🔥 "
    c.add_item(discord.ui.Section(discord.ui.TextDisplay(f"### {flame}{title}\n{main}\n-# {small}"),
                                  accessory=discord.ui.Thumbnail("attachment://streak.png")))
    view.add_item(c)
    return await send_cfg(gid, "streaks", view, file=discord.File(io.BytesIO(png), filename="streak.png"))


def wins_text(n) -> str:
    return f"{n} win{'s' if n != 1 else ''}"


async def post_streak_events(gid, mode, events):
    for ev in events:
        try:
            k, n = ev["kind"], ev["n"]
            if k == "ended":
                await send_streak_card(
                    gid, k, n, f"<@{ev['winner']}> ended <@{ev['loser']}>'s {n}-win streak.",
                    f"Final streak: {wins_text(n)} · Lasted {fmt_span(ev['lasted'])} · Ended by <@{ev['winner']}> "
                    f"· +{STREAK_BREAK_BONUS} streak", mode)
            elif k == "record":
                prev = f"{wins_text(ev['prev'])}" + (f", held by <@{ev['holder']}>" if ev["holder"] and ev["holder"] != ev["user"] else "") \
                    if ev["prev"] else "none yet"
                await send_streak_card(gid, k, n, f"<@{ev['user']}> now holds the longest streak in Rivalz.",
                                       f"{wins_text(n)} · Previous record: {prev}", mode)
            elif k == "best":
                prev = wins_text(ev["prev"]) if ev["prev"] else "none"
                await send_streak_card(gid, k, n, f"<@{ev['user']}> just set a new personal best: {n} wins in a row.",
                                       f"Previous best: {prev} · The streak is still going", mode)
            elif k == "milestone":
                await send_streak_card(gid, k, n, f"<@{ev['user']}> is on a {n}-win streak.",
                                       "Keep it going" + (f" · Last victim: <@{ev['victim']}>" if ev.get("victim") else ""), mode)
            elif k == "one":
                await send_streak_card(gid, k, n, f"<@{ev['user']}> is on {n} wins. One more reaches a {ev['next']}-win streak.",
                                       "Their next match decides it" + (f" · Last victim: <@{ev['victim']}>" if ev.get("victim") else ""), mode)
        except Exception as exc:
            print(f"Could not post a streak card: {exc!r}")
        await asyncio.sleep(1)


async def announce_on_the_line(t):
    """A match was just accepted: if one of the two fighters is on a streak, say it is on the line."""
    try:
        mode = t["mode"]
        if mode not in STREAK_MODES:
            return
        table = streak_table(mode)
        p0, p1 = t["p"][0]["discord_id"], t["p"][1]["discord_id"]   # p0 challenged, p1 accepted
        for holder, other in ((p0, p1), (p1, p0)):
            n = (table.get(holder) or {}).get("cur", 0)
            if n < STREAK_MIN:
                continue
            if holder == p0:
                main = f"<@{p1}> has accepted a match against <@{p0}>."
            else:
                main = f"<@{p1}> accepted a challenge from <@{p0}>."
            await send_streak_card(t["guild_id"], "line", n, main,
                                   f"<@{holder}> is on a {n}-win streak. If <@{other}> wins, the run ends here.", mode)
    except Exception as exc:
        print(f"Streak on the line error: {exc!r}")


async def apply_manual_streak(gid, mode, uid, dw, dl):
    """/set count: extra wins are added to the member's streak, extra losses send it back to 0. Streak cards post
    like after a real match."""
    if not dw and not dl:
        return []
    now = int(time.time())
    before = streak_table(mode)
    store.d.setdefault("streak_manual", []).append({"m": mode, "uid": int(uid), "ts": now, "dw": int(dw), "dl": int(dl)})
    store.save()
    after = streak_table(mode)
    events = streak_events({"w": uid, "l": None, "ts": now}, before, after) if dw > 0 else []
    if events and gid and mode in STREAK_MODES:
        asyncio.create_task(post_streak_events(gid, mode, events))
    return events


def streak_card(uid: int, modes=None, mention: bool = True):
    """Streak Status card: the member, then Current / Best / Next milestone for Duels."""
    blocks = [f"> <@{uid}>"]
    for mode in (modes or STREAK_MODES):
        table = streak_table(mode)
        me = table.get(uid) or {"cur": 0, "best": 0, "victim": None, "start": 0}
        cur = me["cur"]
        nxt = next_milestone(cur)
        blocks.append("\n".join([
            f"**{MODES[mode]['name']}**",
            f"> **Current streak:** {wins_text(cur)}" + (" 🔥" if cur >= STREAK_MIN else ""),
            f"> **Best streak:** {wins_text(me['best'])}",
            f"> **Next milestone:** {nxt} wins ({nxt - cur} to go)"]))
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=0xE67E22)
    c.add_item(discord.ui.TextDisplay("## Streak Status\n" + "\n\n".join(blocks)))
    view.add_item(c)
    return view


def backfill_matches():
    """One time: turn matches that were already saved (deleted + still open tickets) into leaderboard records."""
    if lbstore.d.get("backfilled"):
        return
    seen = {(x["g"], x["m"], x["n"]) for x in lbstore.d["matches"]}
    sources = [(a, a.get("created", 0)) for a in store.d["archive"].values()]
    sources += [(t, t.get("ended_at") or t["created"]) for t in store.d["tickets"].values()
                if t.get("status") in ("ended", "finished")]
    for src, ts in sources:
        try:
            row = match_row(src, ts)
        except Exception:
            row = None
        if row and (row["g"], row["m"], row["n"]) not in seen:
            seen.add((row["g"], row["m"], row["n"]))
            lbstore.d["matches"].append(row)
    lbstore.d["backfilled"] = True
    lbstore.save()


def message_text(components) -> str:
    """All the text of a Components V2 message (containers, sections, text displays)."""
    out = []

    def walk(c):
        content = getattr(c, "content", None)
        if isinstance(content, str):
            out.append(content)
        for ch in getattr(c, "children", None) or []:
            walk(ch)
        acc = getattr(c, "accessory", None)
        if acc is not None:
            walk(acc)

    for c in components or []:
        walk(c)
    return "\n".join(out)


def parse_result(text):
    """A final (closed) result card -> one match row, or None (live cards, draws and 'not recorded' are skipped)."""
    title = re.search(r"(Duel) #(\d+) Result", text)
    if not title or "This match is closed" not in text:
        return None
    win = re.search(r"\*\*Winner:\*\* <@!?(\d+)>", text)
    pl = re.search(r"<@!?(\d+)> vs <@!?(\d+)>", text)
    if not win or not pl:
        return None
    wid, a, b = int(win.group(1)), int(pl.group(1)), int(pl.group(2))
    if wid not in (a, b):
        return None
    when = re.search(r"Ended At\*\* - <t:(\d+):F>", text)
    sc = re.search(r"`(\d+|-)` - `(\d+|-)`", text)
    ws = ls = 0
    if sc and sc.group(1).isdigit() and sc.group(2).isdigit():
        ws, ls = (int(sc.group(1)), int(sc.group(2))) if wid == a else (int(sc.group(2)), int(sc.group(1)))
    return {"m": title.group(1).lower(), "n": int(title.group(2)), "ts": int(when.group(1)) if when else 0,
            "w": wid, "l": b if wid == a else a, "ws": ws, "ls": ls}


async def rebuild_from_results(guild, chan, limit=None):
    """Read the bot's own result cards in a results channel and add every finished match that is missing.
    Discord keeps those cards, so this works even when the bot's data files were lost."""
    seen = {(x["g"], x["m"], x["n"]) for x in lbstore.d["matches"]}
    scanned = added = 0
    async for message in chan.history(limit=limit, oldest_first=True):
        if message.author.id != bot.user.id:
            continue
        scanned += 1
        row = parse_result(message_text(message.components) or message.content or "")
        if not row:
            continue
        key = (guild.id, row["m"], row["n"])
        if key in seen:
            continue
        seen.add(key)
        lbstore.d["matches"].append({"g": guild.id, **row})
        added += 1
    if added:
        lbstore.save()
    return scanned, added


def recover_matches():
    """Prints how many matches the database holds. If it is empty, rebuilds from saved tickets/archive (backfill)."""
    if lbstore.d["matches"]:
        print(f"Leaderboard: {len(lbstore.d['matches'])} matches loaded from Supabase.")
        return
    if not lbstore.d.get("reset_id"):
        lbstore.d["backfilled"] = False
        print("Leaderboard: no saved matches in Supabase (rebuilding from tickets if any).")
    else:
        print("Leaderboard: fresh start, no matches yet.")


def standings(mode, period):
    """GLOBAL standings: every server's decided matches count, so every server shows the same board."""
    since = period_start(period)
    tally = {}
    for x in lbstore.d["matches"]:
        if x["m"] != mode or x["ts"] < since:
            continue
        tally.setdefault(x["w"], [0, 0])[0] += 1
        tally.setdefault(x["l"], [0, 0])[1] += 1
    if period == "all":   # counts set by hand with /set count d|s (all-time board only)
        for uid, (dw, dl) in ((lbstore.d.get("adjust") or {}).get(mode) or {}).items():
            e = tally.setdefault(int(uid), [0, 0])
            e[0], e[1] = max(0, e[0] + dw), max(0, e[1] + dl)
    return sorted(((uid, w, l) for uid, (w, l) in tally.items() if w or l), key=lambda r: (-r[1], r[2], r[0]))


def rank_info(rows, uid):
    """(rank, wins, losses, top_percent) for a user, or None when unranked."""
    for i, (u, w, l) in enumerate(rows):
        if u == uid:
            return i + 1, w, l, (i + 1) / len(rows) * 100
    return None


# ============================================================ names + profile pictures (always current)
USER_CACHE = {}


async def lookup_user(uid):
    """Name and profile picture. Looked up fresh (cached for 1 minute) and the picture is re-downloaded
    the moment its hash changes, so a new profile picture shows on the next refresh."""
    hit = USER_CACHE.get(uid) or {}
    if hit and time.time() - hit["ts"] < 60:
        return hit["name"], hit["data"]
    saved_name = (store.d.get("names") or {}).get(str(uid))
    name, data, key = hit.get("name") or saved_name or f"user{str(uid)[-4:]}", hit.get("data"), hit.get("key")
    try:
        user = await bot.fetch_user(uid)
        name = user.name
        names = store.d.setdefault("names", {})
        if names.get(str(uid)) != name:   # saved, so the right username survives restarts and Discord hiccups
            names[str(uid)] = name
            store.save()
        akey = user.display_avatar.key
        if akey != key or data is None:
            data = await user.display_avatar.replace(size=128, format="png").read()
            key = akey
    except Exception:
        pass
    USER_CACHE[uid] = {"ts": time.time(), "name": name, "data": data, "key": key}
    return name, data


def page_slice(rows, page):
    """(page, pages, podium_rows, list_rows) with global ranks attached. Page 1 = ranks 1-10 (podium + 4-10),
    page 2+ = the next 10 ranks as a list."""
    pages = max(1, -(-len(rows) // LB_PAGE))
    page = min(max(1, page), pages)
    if page == 1:
        podium = [(i + 1, r) for i, r in enumerate(rows[:3])]
        listed = [(i + 4, r) for i, r in enumerate(rows[3:LB_PAGE])]
    else:
        start = (page - 1) * LB_PAGE
        podium = []
        listed = [(start + i + 1, r) for i, r in enumerate(rows[start:start + LB_PAGE])]
    return page, pages, podium, listed


async def board_message(guild, mode, period, page=1, highlight=None):
    """Builds the whole leaderboard message: the layout plus its pictures. The board is global (all servers)."""
    rows = standings(mode, period)
    page, pages, podium_rows, list_rows = page_slice(rows, page)
    ids = [r[0] for _, r in podium_rows + list_rows]
    found = await asyncio.gather(*(lookup_user(u) for u in ids))
    names = {u: f[0] for u, f in zip(ids, found)}
    avatars = {u: f[1] for u, f in zip(ids, found) if f[1]}

    def entry(rank, r):
        return {"rank": rank, "uid": r[0], "name": names.get(r[0], "unknown"), "w": r[1], "l": r[2],
                "hl": highlight is not None and r[0] == highlight}

    files = []
    if page == 1:
        podium = [entry(rk, r) for rk, r in podium_rows]
        files.append(discord.File(io.BytesIO(await asyncio.to_thread(
            render_podium, MODES[mode]["name"], LB_PERIODS[period], podium, avatars)), filename="podium.png"))
    entries = [entry(rk, r) for rk, r in list_rows]
    if entries:
        files.append(discord.File(io.BytesIO(await asyncio.to_thread(render_list, entries, avatars)), filename="list.png"))
    return lb_layout(guild, mode, period, page == 1, bool(entries), page, pages), files


# ============================================================ leaderboard message: dropdown (with My Rank), pages
class LbSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"rv:lbsel:(?P<mode>duel)(?::(?P<page>\d+))?"):
    """The dropdown at the top: Daily / Weekly / All-time."""
    def __init__(self, mode, period="all", page=1):
        super().__init__(discord.ui.Select(
            custom_id=f"rv:lbsel:{mode}:{page}", placeholder="Global Leaderboard",
            options=[
                discord.SelectOption(label="All-time Leaderboard", value="all", description="Every win ever recorded.", default=period == "all"),
                discord.SelectOption(label="Weekly Leaderboard", value="week", description="Wins since Monday (UTC).", default=period == "week"),
                discord.SelectOption(label="Daily Leaderboard", value="day", description="Wins since midnight (UTC).", default=period == "day"),
            ]))
        self.mode = mode
        self.page = page

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["mode"], page=int(match["page"] or 1))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"LbSelect error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not await guard(interaction):
            return
        values = (interaction.data or {}).get("values") or []
        choice = values[0] if values else "all"
        cfg = gcfg(interaction.guild.id)
        await interaction.response.defer()
        period = choice if choice in LB_PERIODS else "all"
        cfg["lb_period"][self.mode] = period
        store.save()
        view, files = await board_message(interaction.guild, self.mode, period)
        await interaction.edit_original_response(view=view, attachments=files)


class LbButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:lbme:(?P<mode>duel)"):
    """Small My Rank button at the top of the board (answers privately, the board is not touched)."""
    def __init__(self, mode):
        super().__init__(discord.ui.Button(label="My Rank", style=discord.ButtonStyle.secondary,
                                           custom_id=f"rv:lbme:{mode}"))
        self.mode = mode

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["mode"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"LbButton error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        """My Rank now JUMPS the board to the page the member is on (their row is highlighted)."""
        if not interaction.guild or not await guard(interaction):
            return
        await interaction.response.defer()
        period = gcfg(interaction.guild.id)["lb_period"].get(self.mode, "all")
        info = rank_info(standings(self.mode, period), interaction.user.id)
        if not info:   # not on this board: the private card explains it, the board stays where it is
            return await send_my_rank(interaction, self.mode, period)
        page = (info[0] - 1) // LB_PAGE + 1
        view, files = await board_message(interaction.guild, self.mode, period, page, highlight=interaction.user.id)
        await interaction.edit_original_response(view=view, attachments=files)
        try:
            await interaction.followup.send(
                f"You are **#{info[0]}** on the {LB_PERIODS[period]} {MODES[self.mode]['name']} board "
                f"with **{info[1]}W {info[2]}L** (Top {info[3]:.2f}%). Showing page {page}.", ephemeral=True)
        except discord.HTTPException:
            pass


class LbPage(discord.ui.DynamicItem[discord.ui.Button], template=r"rv:lbpg:(?P<mode>duel):(?P<page>\d+):(?P<slot>[a-z0-9]+)"):
    """Page buttons under the board: < 1 2 3 >"""
    def __init__(self, mode, target, slot, label=None, current=False, disabled=False):
        super().__init__(discord.ui.Button(
            label=label or "\u200b", style=discord.ButtonStyle.primary if current else discord.ButtonStyle.secondary,
            custom_id=f"rv:lbpg:{mode}:{target}:{slot}", disabled=disabled))
        self.mode = mode
        self.target = target

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["mode"], int(match["page"]), match["slot"])

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"LbPage error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not await guard(interaction):
            return
        await interaction.response.defer()
        period = gcfg(interaction.guild.id)["lb_period"].get(self.mode, "all")
        view, files = await board_message(interaction.guild, self.mode, period, self.target)
        await interaction.edit_original_response(view=view, attachments=files)


def jump_pages(page, pages):
    """The page numbers offered in the 'Jump to page' dropdown (Discord allows 25 options), around the current page."""
    if pages <= 25:
        return list(range(1, pages + 1))
    first = min(max(1, page - 12), pages - 24)
    return list(range(first, first + 25))


def page_range_text(n: int) -> str:
    return f"Ranks 1-{LB_PAGE}" if n == 1 else f"Ranks {(n - 1) * LB_PAGE + 1}-{n * LB_PAGE}"


class LbJump(discord.ui.DynamicItem[discord.ui.Select], template=r"rv:lbjump:(?P<mode>duel):(?P<page>\d+)"):
    """Dropdown under the board: pick any page (1, 2, 3 ...) and go straight there."""
    def __init__(self, mode, page=1, pages=1):
        super().__init__(discord.ui.Select(
            custom_id=f"rv:lbjump:{mode}:{page}", placeholder=f"Jump to page ({page}/{max(pages, page)})",
            options=[discord.SelectOption(label=f"Page {n}", value=str(n), description=page_range_text(n))
                     for n in jump_pages(page, max(pages, page))]))
        self.mode = mode
        self.page = page

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["mode"], page=int(match["page"]))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await safe_reply(interaction, "Something went wrong. Please try again.")
        print(f"LbJump error: {error!r}")

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not await guard(interaction):
            return
        values = (interaction.data or {}).get("values") or []
        try:
            target = int(values[0])
        except (ValueError, IndexError):
            target = self.page
        await interaction.response.defer()
        period = gcfg(interaction.guild.id)["lb_period"].get(self.mode, "all")
        view, files = await board_message(interaction.guild, self.mode, period, target)
        await interaction.edit_original_response(view=view, attachments=files)


def page_row(mode, page, pages):
    """The page buttons (Discord allows 5 per row): previous, up to 3 page numbers, next."""
    first = min(max(1, page - 1), max(1, pages - 2))
    row = discord.ui.ActionRow()
    row.add_item(LbPage(mode, max(1, page - 1), "prev", "<", disabled=page <= 1))
    for i, n in enumerate(range(first, min(pages, first + 2) + 1)):
        row.add_item(LbPage(mode, n, f"p{i}", str(n), current=n == page))
    row.add_item(LbPage(mode, min(pages, page + 1), "next", ">", disabled=page >= pages))
    return row


def lb_layout(guild, mode, period, has_podium, has_list, page=1, pages=1):
    m = MODES[mode]
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=m["colour"])
    row = discord.ui.ActionRow()
    row.add_item(LbSelect(mode, period, page))
    c.add_item(row)
    where = f"Top {LB_PAGE}" if pages == 1 else f"Page {page}/{pages}"
    intro = discord.ui.TextDisplay(
        f"Leaderboard for the number of **{m['name']}** wins.\n-# Showing {LB_PERIODS[period]} | {where}")
    try:
        c.add_item(discord.ui.Section(intro, accessory=LbButton(mode)))  # small My Rank button, top right
    except Exception:
        c.add_item(intro)
        r2 = discord.ui.ActionRow()
        r2.add_item(LbButton(mode))
        c.add_item(r2)
    c.add_item(discord.ui.TextDisplay(f"**Server:** {md(guild.name)}"))
    c.add_item(discord.ui.Separator())
    if has_podium:
        top = discord.ui.MediaGallery()
        top.add_item(media="attachment://podium.png")
        c.add_item(top)
    if has_list:
        if has_podium:
            c.add_item(discord.ui.Separator())
        lst = discord.ui.MediaGallery()
        lst.add_item(media="attachment://list.png")
        c.add_item(lst)
    elif has_podium:
        c.add_item(discord.ui.TextDisplay("-# Nobody else is ranked yet."))
    if pages > 1:
        c.add_item(discord.ui.Separator())
        c.add_item(page_row(mode, page, pages))
        jump = discord.ui.ActionRow()
        jump.add_item(LbJump(mode, page, pages))
        c.add_item(jump)
    view.add_item(c)
    return view


async def send_my_rank(interaction: discord.Interaction, mode: str, period: str):
    """Private (ephemeral) My Rank card. The interaction is already answered by the dropdown callback."""
    user = interaction.user
    m = MODES[mode]
    info = rank_info(standings(mode, period), user.id)
    everything = rank_info(standings(mode, "all"), user.id)
    if info:
        top = [f"> **User:** `@{esc(user.name)}`",
               f"> **Rank:** #{info[0]} (Top {info[3]:.2f}%)",
               f"> **Wins:** {info[1]}",
               f"> **Losses:** {info[2]}"]
    else:
        top = [f"> **User:** `@{esc(user.name)}`", "> **Rank:** Unranked", "> **Wins:** 0",
               f"> Win a {m['name']} to get on the {LB_PERIODS[period]} board."]
    sections = [top]
    if everything and period != "all":
        sections.append([f"> **All-time:** #{everything[0]} (Top {everything[3]:.2f}%) | {everything[1]}W {everything[2]}L"])
    await interaction.followup.send(view=build_card(
        f"My Rank ({m['name']} | {LB_PERIODS[period]})", sections, accent=m["colour"]), ephemeral=True)


LB_SIG = {}  # what each channel's board last showed, so an unchanged board is not reposted every 5 minutes


async def refresh_leaderboards(guild, repost=False):
    """Posts a fresh Duel board in its channel and removes the previous one. A board that has not
    changed since it was last posted is left alone (so there is no pointless delete + repost)."""
    cfg = gcfg(guild.id)
    for mode in LB_MODES:
        cid = cfg["ch"].get(f"{mode}_lb")
        chan = guild.get_channel(cid) if cid else None
        if not chan:
            continue
        period = "all"  # a freshly posted board always starts on the global All-time view
        cfg["lb_period"][mode] = "all"
        sig = (period, tuple(standings(mode, period)))
        skey = hashlib.sha1(repr(sig).encode()).hexdigest()[:16]
        if not repost and LB_SIG.get((guild.id, mode)) == sig:
            continue
        if not repost and (guild.id, mode) not in LB_SIG and cfg.get("lb_sig", {}).get(mode) == skey and cfg["lb_msg"].get(mode):
            try:  # a restart: the posted board still shows these standings, leave it alone
                await chan.fetch_message(cfg["lb_msg"][mode])
                LB_SIG[(guild.id, mode)] = sig
                continue
            except discord.HTTPException:
                pass
        try:
            view, files = await board_message(guild, mode, period)
        except Exception as exc:
            print(f"Could not draw the {mode} leaderboard: {exc!r}")
            continue
        try:
            msg = await chan.send(view=view, files=files)
        except discord.HTTPException as exc:
            print(f"Could not post the {mode} leaderboard (needs View Channel, Send Messages, Attach Files): {exc!r}")
            continue
        LB_SIG[(guild.id, mode)] = sig
        cfg.setdefault("lb_sig", {})[mode] = skey
        old_id = cfg["lb_msg"].get(mode)
        cfg["lb_msg"][mode] = msg.id
        store.save()
        try:  # remove the previous leaderboard(s) once the new one is up
            async for message in chan.history(limit=30):
                if message.author.id == bot.user.id and message.id != msg.id:
                    try:
                        await message.delete()
                    except discord.HTTPException:
                        pass
        except discord.HTTPException:
            pass
        if old_id and old_id != msg.id:
            try:
                await chan.get_partial_message(old_id).delete()
            except discord.HTTPException:
                pass


LB_TASKS = {}


def schedule_lb_refresh(gid=None):
    """The board is global, so a new result refreshes the board in EVERY authorized server, a few seconds later
    (several matches in a row become one refresh)."""
    old = LB_TASKS.get("all")
    if old and not old.done():
        return

    async def later():
        await asyncio.sleep(8)
        for guild in list(bot.guilds):
            if is_authorized(guild.id):
                try:
                    await refresh_leaderboards(guild)
                except Exception as exc:
                    print(f"Leaderboard refresh failed in {guild.name}: {exc!r}")

    LB_TASKS["all"] = asyncio.create_task(later())


async def check_guild_health(guild):
    """Makes sure one authorized server still has its panel message (reposts it if missing) and its leaderboards."""
    cfg = gcfg(guild.id)
    cid = cfg["ch"].get("panel")
    if not cid:
        return
    chan = guild.get_channel(cid)
    if chan is None:   # the panel channel was deleted: recreate whatever is missing, then repost
        await build_guild(guild)
        await post_panel(guild)
        await refresh_leaderboards(guild, repost=True)
        return
    mid = cfg.get("panel_msg")
    try:
        if not mid:
            raise discord.NotFound(None, "no panel saved")
        await chan.fetch_message(mid)
    except discord.NotFound:
        await post_panel(guild)
    except discord.HTTPException:
        pass   # a Discord hiccup: look again in 10 minutes
    await refresh_leaderboards(guild)


@tasks.loop(minutes=10)
async def health_loop():
    for guild in list(bot.guilds):
        if not is_authorized(guild.id):
            continue
        try:
            await check_guild_health(guild)
        except Exception as exc:
            print(f"Health check failed in {guild.name}: {exc!r}")


@health_loop.before_loop
async def _health_wait():
    await bot.wait_until_ready()


@tasks.loop(minutes=5)
async def lb_loop():
    for guild in list(bot.guilds):
        if is_authorized(guild.id):
            try:
                await refresh_leaderboards(guild)  # new wins, new profile pictures and Daily/Weekly roll-overs
            except Exception as exc:
                print(f"Leaderboard refresh failed in {guild.name}: {exc!r}")


# ============================================================ /authorize + /build


SUPPORT_SERVER_ID = 150723760209120871
SUPPORT_INVITE_URL = os.getenv("SUPPORT_INVITE_URL", "https://discord.gg/TWRDs6YgzB").strip()


def support_server_url():
    # The server page works for existing members. A public invite is needed for new members.
    if SUPPORT_INVITE_URL:
        try:
            url = urlparse(SUPPORT_INVITE_URL)
            if url.scheme == "https" and (
                (url.hostname == "discord.gg" and len(url.path.strip("/")) > 0)
                or (url.hostname in ("discord.com", "www.discord.com") and url.path.startswith("/invite/"))
            ):
                return SUPPORT_INVITE_URL
        except ValueError:
            pass
    return f"https://discord.com/channels/{SUPPORT_SERVER_ID}"


def readme_view():
    buttons = []
    if DEVELOPER_URL:
        buttons.append(discord.ui.Button(label="Developer Profile", url=DEVELOPER_URL))
    buttons.append(discord.ui.Button(label="Support Server", url=support_server_url()))
    owner = bot.get_user(OWNER_ID) if OWNER_ID else None
    developer = f"`Developer: {owner.name if owner else OWNER_ID}`" if OWNER_ID else "`Developer: not configured`"
    return build_card("Rivalz", [
        "Rivalz helps your server run Duels, Squad Up and Tryouts, track results and manage match tickets.",
        developer,
    ], buttons=buttons)


async def ensure_readme(guild):
    try:
        cfg = gcfg(guild.id)
        channel = guild.get_channel(cfg.get("readme_channel", 0))
        if not isinstance(channel, discord.TextChannel):
            channel = discord.utils.find(lambda c: c.name == "read-me", guild.text_channels)
        if not channel:
            channel = await guild.create_text_channel("read-me", reason="Rivalz welcome card")
        message_id = cfg.get("readme_message")
        message = None
        if message_id and cfg.get("readme_channel") == channel.id:
            try:
                message = await channel.fetch_message(message_id)
            except discord.NotFound:
                pass
        if message:
            await message.edit(view=readme_view(), allowed_mentions=NO_PING)
        else:
            message = await channel.send(view=readme_view(), allowed_mentions=NO_PING)
        cfg["readme_channel"], cfg["readme_message"] = channel.id, message.id
        store.save()
    except Exception as exc:
        print(f"Could not prepare read-me in {guild.id}: {exc!r}")


def next_guild_ticket_number(gid, mode):
    cfg = gcfg(gid)
    counters = cfg.setdefault("ticket_counters", {})
    if mode not in counters:
        collections = [
            store.d["tickets"].values(),
            store.d.get("archive", {}).values(),
            squad_tickets().values(),
            store.d.get("squad_archive", {}).values(),
            tryout_tickets().values(),
            store.d.get("tryout_archive", []),
            training_tickets().values(),
            training_archive().values(),
        ]
        previous = []
        for collection in collections:
            for item in collection:
                if item.get("guild_id") != gid:
                    continue
                item_mode = item.get("mode") or ("squad" if "teams" in item else "tryout" if "players" in item else "")
                if item_mode == mode and item.get("number") is not None:
                    previous.append(int(item["number"]))
        row = DB.execute("SELECT MAX(n) FROM matches WHERE g = ? AND m = ?", (gid, mode)).fetchone()
        if row and row[0] is not None:
            previous.append(int(row[0]))
        counters[mode] = max(previous, default=0)
    counters[mode] += 1
    store.save()
    return counters[mode]



async def tell_owner(text):
    try:
        owner = await bot.fetch_user(OWNER_ID)
        await owner.send(text)
    except Exception as exc:
        print(f"Could not notify the developer: {exc!r}")


async def build_guild(guild):
    """Create (or reuse) every category and channel Rivalz needs. Safe to run again: it only fills what is missing."""
    cfg = gcfg(guild.id)
    chs, cats = cfg["ch"], cfg["cat"]
    created, kept = [], []
    me = guild.me
    staff = guild.get_role(STAFF_ROLE_ID) if STAFF_ROLE_ID else None
    bot_ow = discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, attach_files=True,
                                         read_message_history=True, manage_channels=True)
    read_only = {
        guild.default_role: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False,
                                                        add_reactions=False, create_public_threads=False,
                                                        create_private_threads=False),
        me: bot_ow,
    }
    private = {guild.default_role: discord.PermissionOverwrite(view_channel=False), me: bot_ow}
    if staff:
        private[staff] = discord.PermissionOverwrite(view_channel=True, read_message_history=True)

    async def category(key, name, overwrites):
        c = guild.get_channel(cats[key]) if cats.get(key) else None
        if not isinstance(c, discord.CategoryChannel):
            c = discord.utils.find(lambda x: x.name.casefold() == name.casefold(), guild.categories)
        if isinstance(c, discord.CategoryChannel):
            cats[key] = c.id
            kept.append(f"Category **{c.name}**")
            return c
        try:
            c = await guild.create_category(name, overwrites=overwrites, reason="Rivalz /build")
        except discord.HTTPException as exc:
            print(f"Could not create category {name}: {exc!r}")
            created.append(f"Could not create category {name}")
            return None
        cats[key] = c.id
        created.append(f"Category **{c.name}**")
        return c

    async def text(key, name, parent, overwrites, topic, move=False):
        c = guild.get_channel(chs[key]) if chs.get(key) else None
        if not isinstance(c, discord.TextChannel):
            c = discord.utils.find(lambda x: x.name.casefold() == name.casefold(), guild.text_channels)
        if isinstance(c, discord.TextChannel):
            chs[key] = c.id
            if move and parent and c.category_id != parent.id:  # e.g. an old LEADERBOARDS category: pull it into the main one
                try:
                    await c.edit(category=parent, sync_permissions=False, reason="Rivalz /build")
                    created.append(f"{c.mention} (moved into **{parent.name}**)")
                    return c
                except discord.HTTPException:
                    pass
            kept.append(c.mention)
            return c
        try:
            c = await guild.create_text_channel(name, category=parent, overwrites=overwrites, topic=topic, reason="Rivalz /build")
        except discord.HTTPException as exc:
            print(f"Could not create channel {name}: {exc!r}")
            created.append(f"Could not create channel {name}")
            return None
        chs[key] = c.id
        created.append(c.mention)
        return c

    # Category 1: the 5 base channels
    main = await category("main", "RIVALZ", {})
    # Restore the configured/legacy streak channel before optional setup steps.
    legacy_streaks = guild.get_channel(LEGACY["streaks"])
    if not chs.get("streaks") and isinstance(legacy_streaks, discord.TextChannel):
        chs["streaks"] = legacy_streaks.id
    await text("streaks", "streaks", main, read_only,
               "Win streak announcements: 10, 15, 20 wins in a row and every 5 after.", move=False)
    await text("panel", "matchmaking", main, read_only, "Start a Duel or Squad Up from here.")
    if not chs.get("squad_lobby") and SQUAD_LOBBY_CHANNEL_ID:
        configured_lobby = guild.get_channel(SQUAD_LOBBY_CHANNEL_ID)
        if isinstance(configured_lobby, discord.TextChannel):
            chs["squad_lobby"] = configured_lobby.id
    await text("squad_lobby", "squad-lobby", main, read_only,
               "Squad Up lobbies and round selections. Use the Join button to fill a team.", move=False)
    await text("results", "results", main, read_only, "Finished match results.")
    configured_squad_results = guild.get_channel(SQUAD_RESULT_CHANNEL_ID)
    if isinstance(configured_squad_results, discord.TextChannel):
        chs["squad_results"] = configured_squad_results.id
    else:
        await text("squad_results", "squad-results", main, read_only, "Squad Up results.", move=False)
    await text("log", "match-logs", main, private, "Rivalz ticket logs (staff only).")
    await text("squad_log", "squad-logs", main, private, "Squad Up ticket logs.", move=False)
    configured_trylog = guild.get_channel(TRYOUT_LOG_CHANNEL_ID)
    if isinstance(configured_trylog, discord.TextChannel):
        chs["tryout_log"] = configured_trylog.id
    else:
        await text("tryout_log", "tryout-logs", main, private, "Tryout ticket logs.", move=False)
    for key, name, fixed_id, topic in (
        ("tryout_anncs", "tryout-anncs", TRYOUT_CHANNEL_ID, "Open regional Tryouts."),
        ("tryout_results", "tryouts-result", TRYOUT_RESULT_CHANNEL_ID, "Tryout results and ranks."),
    ):
        existing = guild.get_channel(fixed_id)
        if isinstance(existing, discord.TextChannel):
            chs[key] = existing.id
        else:
            await text(key, name, main, read_only, topic, move=False)
    for key in ("training_anncs", "training_log"):
        had = chs.get(key) and guild.get_channel(chs[key])
        chan = await training_channel(guild, key)
        if chan:
            (kept if had else created).append(chan.mention)
        else:
            created.append(f"Could not create channel {key}")
    await text("duel_lb", "duel-leaderboard", main, read_only, "Duel leaderboard, ranked by wins.")
    # Ongoing-Ping: the channel that announces live matches + the role that gets pinged for them
    adopt_legacy_extras(guild)  # your original server keeps its existing channel and role
    await text("ongoing", "ongoing-ping", main, read_only, "Live Duels. Join as a spectator to watch.", move=False)
    roles = cfg["role"]
    orole = guild.get_role(roles["ongoing"]) if roles.get("ongoing") else None
    if orole:
        if not orole.mentionable:  # the ping only works when the role can be mentioned
            try:
                await orole.edit(mentionable=True, reason="Rivalz /build: the Ongoing role must be mentionable")
            except discord.HTTPException:
                pass
        kept.append(f"Role {orole.mention}")
    else:
        try:
            orole = await guild.create_role(name="Ongoing Ping", mentionable=True, reason="Rivalz /build")
            roles["ongoing"] = orole.id
            created.append(f"Role {orole.mention}")
        except discord.HTTPException as exc:
            created.append(f"Could not create Ongoing Ping (Discord code {exc.code})")
    # Category 2: tickets (every Duel ticket is created in here)
    await category("tickets", "TICKETS", private)
    store.save()
    return created, kept


# ============================================================ slash commands
def fmt_uptime(seconds: float) -> str:
    seconds = int(seconds)
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m, sec = divmod(r, 60)
    return f"{d}d {h}h {m}m {sec}s" if d else f"{h}h {m}m {sec}s"


async def clear_squad_lobby(st):
    lid = st.get("lobby")
    lobby = squad_lobbies().get(lid) if lid else None
    if not lobby:
        return
    try:
        channel = bot.get_channel(lobby["channel_id"]) or await bot.fetch_channel(lobby["channel_id"])
        if lobby.get("message_id"):
            await channel.get_partial_message(lobby["message_id"]).delete()
    except discord.NotFound:
        pass
    except discord.HTTPException as exc:
        print(f"Could not remove squad lobby message: {exc!r}")
        return
    squad_lobbies().pop(lid, None)
    store.save()


def find_spectated_match(gid, mode, number):
    tickets = {"tryout": tryout_tickets, "training": training_tickets, "squad": squad_tickets}[mode]().values()
    return next((t for t in tickets if t["guild_id"] == gid and t["number"] == number), None)


def match_spectator_card(gid, mode, number):
    t = find_spectated_match(gid, mode, number)
    if not t:
        return build_card("Spectating", ["> This ticket is no longer available."], accent=GREY)
    sections = [f"**Status:** {t['status'].title()}"]
    if mode == "tryout":
        sections.append(f"**Region:** {t.get('region', '-')} · **Participants:** {len(t['players'])}/{TRYOUT_MAX}")
        sections.append("\n".join(
            f"> [{md(p['roblox_name'])}]({profile_url(p)})"
            + (f" · {t['results'][str(p['discord_id'])]}" if str(p["discord_id"]) in t["results"] else "")
            for p in t["players"]) or "> Waiting for participants.")
        title = "Tryout"
    elif mode == "training":
        sections.append(f"**Region:** {t.get('region', '-')} · **Participants:** {len(t['players'])}/{TRAINING_MAX}")
        sections.append("\n".join(f"> [{md(p['roblox_name'])}]({profile_url(p)})" for p in t["players"])
                        or "> Waiting for participants.")
        title = "Training"
    else:
        sections.append(f"**Format:** {squad_format(t['size'])} · **Rounds:** {rounds_text(t['rounds'])}")
        for i, team in enumerate(t["teams"]):
            score = t["scores"][i]
            sections.append(f"**{SQUAD_TEAMS[i]}** · Score: {score if score is not None else '—'}\n"
                            + "\n".join(f"> [{md(p['roblox_name'])}]({profile_url(p)})" for p in team))
        title = "Squad Up"
    return build_card(f"{title} #{number:03d} Spectator", sections, accent=TRYOUT_COLOUR,
                      buttons=[MatchSpectateButton(gid, mode, number, refresh=True)])


class MatchSpectateButton(discord.ui.DynamicItem[discord.ui.Button],
                         template=r"rv:watch:(?P<gid>\d+):(?P<mode>tryout|training|squad):(?P<num>\d+):(?P<refresh>[01])"):
    def __init__(self, gid, mode, number, refresh=False):
        self.gid, self.mode, self.number, self.refresh = int(gid), mode, int(number), refresh
        super().__init__(discord.ui.Button(label="Refresh" if refresh else "Spectate",
            style=discord.ButtonStyle.secondary,
            custom_id=f"rv:watch:{gid}:{mode}:{number}:{int(refresh)}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["gid"]), match["mode"], int(match["num"]), match["refresh"] == "1")

    async def callback(self, interaction):
        if interaction.guild_id != self.gid:
            return await safe_reply(interaction, "Use this button in the original server.")
        if not await guard(interaction, self.gid):
            return
        view = match_spectator_card(self.gid, self.mode, self.number)
        if self.refresh:
            await interaction.response.edit_message(view=view, allowed_mentions=NO_PING)
        else:
            await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=NO_PING)


@bot.tree.command(name="spectate", description="View a Tryout, Training or Squad Up ticket.")
@app_commands.guild_only()
@app_commands.choices(mode=[app_commands.Choice(name="Tryout", value="tryout"),
                            app_commands.Choice(name="Training", value="training"),
                            app_commands.Choice(name="Squad Up", value="squad")])
async def spectate_match_cmd(interaction: discord.Interaction, mode: str, number: int):
    if not await guard(interaction, interaction.guild_id):
        return
    if number < 1 or mode not in ("tryout", "training", "squad"):
        return await notice(interaction, "Invalid Ticket", "> Choose a valid ticket number.")
    await interaction.response.send_message(
        view=match_spectator_card(interaction.guild_id, mode, number),
        ephemeral=True, allowed_mentions=NO_PING)



def ticket_edit_record(mode, cid, uid):
    if mode == "duel":
        t = store.d["tickets"].get(str(cid))
        people = (t or {}).get("p", [])
    elif mode == "squad":
        t = squad_tickets().get(str(cid))
        people = [p for team in (t or {}).get("teams", []) for p in team]
    else:
        t = (training_tickets() if mode == "training" else tryout_tickets()).get(str(cid))
        people = ([(t or {}).get("host")] + (t or {}).get("players", [])) if t else []
    player = next((p for p in people if p and p["discord_id"] == uid), None)
    shared = mode not in ("tryout", "training") or bool(t and t["host"]["discord_id"] == uid)
    return t, player, shared


_TICKET_EDIT_LOCKS = {}


class TicketEditButton(discord.ui.DynamicItem[discord.ui.Button],
                       template=r"rv:edit:(?P<mode>duel|squad|tryout|training):(?P<cid>\d+)"):
    def __init__(self, mode, cid):
        self.mode, self.cid = mode, int(cid)
        super().__init__(discord.ui.Button(label="Edit", style=discord.ButtonStyle.secondary,
                                           custom_id=f"rv:edit:{mode}:{cid}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["mode"], int(match["cid"]))

    async def callback(self, interaction):
        t, player, shared = ticket_edit_record(self.mode, self.cid, interaction.user.id)
        if not t or t["status"] != "open" or interaction.guild_id != t["guild_id"]:
            return await safe_reply(interaction, "This ticket is no longer open.")
        if not player:
            return await safe_reply(interaction, "Only ticket participants can edit.")
        await interaction.response.send_modal(TicketEditModal(self.mode, self.cid, t, player, shared))


class TicketEditModal(discord.ui.Modal):
    def __init__(self, mode, cid, t, player, shared):
        super().__init__(title="Edit Ticket", timeout=600)
        self.mode, self.cid, self.shared = mode, cid, shared
        self.username = discord.ui.TextInput(default=player["roblox_name"], min_length=3, max_length=20)
        self.add_item(discord.ui.Label(text="Your Roblox Username", component=self.username))
        if shared:
            self.server = discord.ui.TextInput(default=server_url(t.get("server")) or None,
                                                placeholder="Roblox server link", max_length=400)
            self.setting = discord.ui.TextInput(default=str(t["minutes"] if mode in ("tryout", "training") else t["rounds"]),
                                                 max_length=4)
            self.add_item(discord.ui.Label(text="Server Link", component=self.server))
            self.add_item(discord.ui.Label(text="Duration (minutes)" if mode in ("tryout", "training") else "First To (rounds)",
                                           component=self.setting))

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        server = None
        number = None
        if self.shared:
            server = parse_server_link(self.server.value)
            if not server:
                return await notice(interaction, "Invalid Server Link", SERVER_HELP)
            raw = self.setting.value.strip()
            maximum = 1440 if self.mode in ("tryout", "training") else MAX_ROUNDS
            if not raw.isdecimal() or not 1 <= int(raw) <= maximum:
                return await notice(interaction, "Invalid Value", f"> Enter a number from 1 to {maximum}.")
            number = int(raw)
        rb = await bot.roblox.user_by_name(self.username.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found.")
        try:
            avatars = await bot.roblox.avatars([rb["id"]])
            avatar = avatars.get(rb["id"])
        except Exception:
            avatar = None
        lock = _TICKET_EDIT_LOCKS.setdefault((self.mode, self.cid), asyncio.Lock())
        async with lock:
            t, player, shared = ticket_edit_record(self.mode, self.cid, interaction.user.id)
            if not t or not player or t["status"] != "open" or interaction.guild_id != t["guild_id"]:
                return await notice(interaction, "Ticket Closed", "> This ticket can no longer be edited.")
            if self.shared and not shared:
                return await notice(interaction, "Not Allowed", "> You cannot edit these settings.")
            if self.shared and self.mode not in ("tryout", "training") and any(
                score is not None and score > number for score in t.get("scores", [])
            ):
                return await notice(interaction, "Invalid Rounds", "> Rounds cannot be below an existing score.")
            player.update(roblox_id=rb["id"], roblox_name=rb["name"], roblox_display=rb["display"], avatar=avatar)
            squad_save_profile(interaction.user.id, rb)
            if self.shared:
                t["server"] = server
                t["minutes" if self.mode in ("tryout", "training") else "rounds"] = number
            store.save()
            if self.mode == "duel":
                await refresh_ticket(t)
            elif self.mode == "tryout":
                await refresh_tryout(t)
            elif self.mode == "training":
                await refresh_training(t)
            else:
                await refresh_squad_edit_banner(t)
        await interaction.followup.send("Ticket updated.", ephemeral=True)


async def refresh_squad_edit_banner(st):
    try:
        channel = bot.get_channel(st["channel_id"]) or await bot.fetch_channel(st["channel_id"])
        message = await channel.fetch_message(st["message_id"])
        banner = None
        if st.get("banner"):
            try:
                banner = await squad_banner_file(st)
            except Exception as exc:
                print(f"Could not redraw edited squad banner: {exc!r}")
        kept = [a for a in message.attachments if not banner or a.filename != "squad_banner.jpg"]
        await message.edit(view=squad_ticket_view(st), attachments=kept + ([banner] if banner else []),
                           allowed_mentions=NO_PING)
    except discord.HTTPException as exc:
        print(f"Could not refresh edited squad ticket: {exc!r}")



def member_tryout_rank(gid, uid):
    tickets = list(tryout_tickets().values()) + list(store.d.get("tryout_archive", []))
    matches = [(int(t.get("ended_at") or t.get("created") or 0), t["results"][str(uid)])
               for t in tickets if (gid is None or t.get("guild_id") == gid)
               and str(uid) in t.get("results", {})]
    return max(matches, key=lambda x: x[0])[1] if matches else "Unranked"


def ping_preferences(gid):
    return store.d.setdefault("ping_preferences", {}).setdefault(str(gid), {})


async def notify_ping_preferences(channel, gid, key, url):
    try:
        users = [int(uid) for uid, choices in ping_preferences(gid).items()
                 if key in choices]
        for start in range(0, len(users), 30):
            batch = users[start:start + 30]
            await channel.send(" ".join(f"<@{uid}>" for uid in batch) + f" · {url}",
                               allowed_mentions=discord.AllowedMentions(
                                   everyone=False, roles=False, users=[discord.Object(id=u) for u in batch]))
    except discord.HTTPException as exc:
        print(f"Could not send opt-in notifications: {exc!r}")


class PingPreferenceSelect(discord.ui.Select):
    def __init__(self, group):
        self.group = group
        if group == "region":
            options = [discord.SelectOption(label=f"{r} Tryout", value=f"region:{r}") for r in TRYOUT_REGIONS]
            label = "Choose regional Tryout alerts"
        elif group == "sqregion":
            options = [discord.SelectOption(label=f"{r} Squad Up", value=f"sqregion:{r}") for r in TRYOUT_REGIONS]
            label = "Choose regional Squad Up alerts"
        elif group == "trregion":
            options = [discord.SelectOption(label=f"{r} Training", value=f"trregion:{r}") for r in TRYOUT_REGIONS]
            label = "Choose regional Training alerts"
        else:
            options = [discord.SelectOption(label="Duel", value="match:duel"),
                       discord.SelectOption(label="Squad Up", value="match:spar")]
            label = "Choose Duel and Squad Up alerts"
        super().__init__(placeholder=label, custom_id=f"rv:pingprefs:{group}",
                         min_values=0, max_values=len(options), options=options)

    async def callback(self, interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await safe_reply(interaction, "Use this panel in a server.")
        await interaction.response.defer(ephemeral=True)
        role_names = ({f"region:{r}": f"{r} Tryout Ping" for r in TRYOUT_REGIONS}
                      if self.group == "region" else
                      {f"sqregion:{r}": f"{r} Squad Ping" for r in TRYOUT_REGIONS}
                      if self.group == "sqregion" else
                      {f"trregion:{r}": f"{r} Training Ping" for r in TRYOUT_REGIONS}
                      if self.group == "trregion" else
                      {"match:duel": "Duel Ping", "match:spar": "Squad Up Ping"})
        chosen = set(self.values) & set(role_names)
        guild = interaction.guild
        roles = {key: discord.utils.find(lambda r, name=name: r.name.casefold() == name.casefold(), guild.roles)
                 for key, name in role_names.items()}
        missing = [role_names[key] for key in chosen if roles[key] is None]
        if missing:
            return await interaction.followup.send(
                "Missing notification roles: " + ", ".join(missing) + ". Ask the owner to run /build.", ephemeral=True)
        member = interaction.user
        add = [role for key, role in roles.items() if key in chosen and role and role not in member.roles]
        remove = [role for key, role in roles.items() if key not in chosen and role and role in member.roles]
        try:
            if add:
                await member.add_roles(*add, reason="Member selected notification roles")
            if remove:
                await member.remove_roles(*remove, reason="Member cleared notification roles")
        except discord.HTTPException as exc:
            print(f"Could not update notification roles: {exc!r}")
            return await interaction.followup.send(
                "I couldn't finish updating your roles. Please try again or ask the server owner.", ephemeral=True)
        records = ping_preferences(interaction.guild_id)
        uid = str(member.id)
        current = set(records.get(uid, []))
        prefix = f"{self.group}:"
        current = {v for v in current if not v.startswith(prefix)}
        current.update(chosen)
        records[uid] = sorted(current)
        store.save()
        readable = ", ".join(role_names[key] for key in sorted(chosen)) or "None"
        await interaction.followup.send(f"Your selected roles for this menu: {readable}.", ephemeral=True)


class PingPreferencesView(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(discord.ui.TextDisplay(
            "## Ping Preferences\nChoose your notification roles separately. "
            "Clear a menu to remove its roles."))
        self.add_item(discord.ui.TextDisplay("**Match alerts**"))
        row = discord.ui.ActionRow()
        row.add_item(PingPreferenceSelect("match"))
        self.add_item(row)
        self.add_item(discord.ui.TextDisplay("**Regional Tryout alerts**"))
        row = discord.ui.ActionRow()
        row.add_item(PingPreferenceSelect("region"))
        self.add_item(row)
        self.add_item(discord.ui.TextDisplay("**Regional Squad Up alerts**"))
        row = discord.ui.ActionRow()
        row.add_item(PingPreferenceSelect("sqregion"))
        self.add_item(row)
        self.add_item(discord.ui.TextDisplay("**Regional Training alerts**"))
        row = discord.ui.ActionRow()
        row.add_item(PingPreferenceSelect("trregion"))
        self.add_item(row)


@bot.tree.command(name="pings", description="Post the notification preference panel.")
@app_commands.guild_only()
async def pings_cmd(interaction: discord.Interaction):
    if not await guard(interaction, interaction.guild_id):
        return
    await interaction.response.send_message(view=PingPreferencesView(), allowed_mentions=NO_PING)


async def build_tryout_extras(guild, created, kept):
    # Each role is independent, so a failed creation does not skip the rest.
    try:
        await ensure_rank_roles(guild)
    except discord.HTTPException as exc:
        created.append(f"Could not create the rank roles (Discord code {exc.code})")
    names = [*(f"{region} Tryout Ping" for region in TRYOUT_REGIONS),
             *(f"{region} Squad Ping" for region in TRYOUT_REGIONS),
             *(f"{region} Training Ping" for region in TRYOUT_REGIONS),
             "Duel Ping", "Squad Up Ping", "Tryout Manager"]
    for name in names:
        role = discord.utils.find(lambda r: r.name.casefold() == name.casefold(), guild.roles)
        if role:
            kept.append(f"Role {role.name}")
            continue
        try:
            role = await guild.create_role(name=name, reason="Rivalz setup")
            created.append(f"Role {role.name}")
        except discord.HTTPException as exc:
            created.append(f"Could not create {name} (Discord code {exc.code})")

    host = guild.get_role(TRYOUT_HOST_ROLE_ID)
    if not host:
        host = discord.utils.find(lambda r: r.name.casefold() == "tryout host", guild.roles)
        if not host:
            try:
                host = await guild.create_role(name="Tryout Host", reason="Rivalz setup")
                created.append(f"Role {host.name}")
            except discord.HTTPException as exc:
                created.append(f"Could not create Tryout Host (Discord code {exc.code})")
        if host and host.id != TRYOUT_HOST_ROLE_ID:
            kept.append("Tryout Host exists, but the bot still uses its configured host role ID")
    else:
        kept.append(f"Role {host.name}")


async def reconcile_server(guild):
    """Fill missing resources in this guild and separate failures from creations."""
    created, kept, issues = [], [], []
    try:
        new, existing = await build_guild(guild)
        created.extend(new)
        kept.extend(existing)
    except Exception as exc:
        print(f"Channel setup failed in {guild.id}: {exc!r}")
        issues.append("Could not finish channels and categories")
    try:
        await build_tryout_extras(guild, created, kept)
    except Exception as exc:
        print(f"Role setup failed in {guild.id}: {exc!r}")
        issues.append("Could not finish Tryout and notification roles")
    added = []
    for item in created:
        (issues if item.startswith("Could not") else added).append(item)
    issues.extend(item for item in kept if item.startswith("Tryout Host exists"))
    store.save()
    return added, issues, len(kept)


RIVALZ_UPDATE_SECTIONS = (
    ("Tryouts", "NEW FEATURE", (
        "Host Tryouts with a Roblox server link, region and duration.",
        "Up to 10 participants, with live slots in Tryout Anncs.",
        "Assign 1–3 High, Mid or Low ranks as Strong, Stable or Weak.",
        "Results, event logs and 3-day re-application are included.",
        "Only the host can end a Tryout.",
    )),
    ("Squad Up", "IMPROVED", (
        "Winning teams appear first in result banners.",
        "Dedicated results and Re-Open buttons in deletion logs.",
        "Lobby messages are removed when tickets end.",
        "Compact result banners and refreshable spectator scoreboards.",
    )),
    ("Ticket tools", "IMPROVED", (
        "Edit your Roblox username, server link and match settings.",
        "Tryouts use duration instead of rounds.",
        "Use /spectate for Tryout and Squad Up scoreboards.",
        "Fixed duplicate Duel acceptance and the intermittent Challenge Closed message.",
        "Updated Duel and Tryout animated banners.",
    )),
    ("Pings & profiles", "IMPROVED", (
        "Choose Duel, Squad Up and regional Tryout roles with /pings.",
        "/member-stats now shows the latest Tryout rank.",
        "Participant names link to their Roblox profiles.",
    )),
)


def rivalz_update_view():
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay("## Rivalz - V2.0"))
    gallery = discord.ui.MediaGallery()
    gallery.add_item(media="attachment://rivalz-update-banner-large.png")
    view.add_item(gallery)
    view.add_item(discord.ui.TextDisplay(
        "**Major release: Matchmaking upgraded.** Tryouts are here, and Squad Up has been refreshed."))
    view.add_item(discord.ui.Separator())
    for title, tag, lines in RIVALZ_UPDATE_SECTIONS:
        body = "\n".join(f"> • {line}" for line in lines)
        view.add_item(discord.ui.TextDisplay(f"### {title} `{tag}`\n{body}"))
    view.add_item(discord.ui.TextDisplay("-# RIVALZ / RELEASE NOTES"))
    return view


@bot.tree.command(name="po", description="Post the Rivalz V2.0 update announcement.")
@app_commands.guild_only()
async def post_update_cmd(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Developer only.", ephemeral=True)
    banner = find_asset("rivalz-update-banner-large.png")
    if not banner:
        return await interaction.response.send_message(
            "Place rivalz-update-banner-large.png beside main.py first.", ephemeral=True)
    await interaction.response.send_message(
        view=rivalz_update_view(),
        file=discord.File(banner, filename="rivalz-update-banner-large.png"),
        allowed_mentions=NO_PING,
    )


@bot.tree.command(name="ping", description="Check that Rivalz is online and how fast it responds.")
async def ping(interaction: discord.Interaction):
    started = time.perf_counter()
    await interaction.response.defer()  # public: everyone in the channel sees it
    api_ms = round((time.perf_counter() - started) * 1000)
    await interaction.followup.send(view=ping_view(api_ms))


@bot.tree.command(name="ping-roblox", description="Check the Roblox connection.")
async def ping_roblox(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    t = time.perf_counter()
    user = await bot.roblox.user_by_name("Roblox")
    api = f"Online ({round((time.perf_counter() - t) * 1000)} ms)" if user else "Unreachable"
    await interaction.followup.send(view=build_card(
        "Roblox Status",
        [[field("Roblox API", api)],
         ["> Used to look up usernames and avatars. Server links are now pasted by the player when requesting."]],
        accent=GREEN if user else RED), ephemeral=True)


@bot.tree.command(name="panel", description="Owner only: repost the Rivalz panel in this server.")
@app_commands.guild_only()
async def panel(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    ok = await post_panel(interaction.guild)
    await interaction.followup.send("Panel reposted." if ok else "Could not post the panel. Run /build first.", ephemeral=True)


@bot.tree.command(name="authorize", description="Owner only: authorize Rivalz to be used in this server.")
@app_commands.guild_only()
async def authorize(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    cfg = gcfg(interaction.guild.id)
    was = cfg["authorized"]
    authorize_guild(interaction.guild.id, interaction.user.id)
    built = bool(cfg["ch"].get("panel"))
    lines = ["> Rivalz is now authorized in this server." if not was else "> This server was already authorized."]
    lines.append("> Everything is set up. Use `/build` any time to repair missing channels." if built
                 else "> Next, run `/build` to create the categories and channels.")
    await interaction.followup.send(view=build_card("Server Authorized", [lines], accent=GREEN), ephemeral=True)


@bot.tree.command(name="build", description="Owner only: create the Rivalz categories and channels (run /authorize first).")
@app_commands.guild_only()
async def build(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    guild = interaction.guild
    if not is_authorized(guild.id):
        authorize_guild(guild.id, interaction.user.id)
    await interaction.response.defer(ephemeral=True)
    perms = guild.me.guild_permissions
    if not (perms.manage_channels and perms.manage_roles):
        return await notice(interaction, "Missing Permission",
                            "> Rivalz needs **Manage Channels** and **Manage Roles** (it sets the private/read-only channel permissions). Give the bot those, then run `/build` again.")
    added, issues, checked = await reconcile_server(guild)
    await ensure_readme(guild)
    for label, task in (("Matchmaking panel", lambda: post_panel(guild)),
                        ("Leaderboards", lambda: refresh_leaderboards(guild, repost=True))):
        try:
            await task()
        except Exception as exc:
            print(f"{label} refresh failed: {exc!r}")
            issues.append(f"Could not refresh {label}")
    sections = [f"> Checked {checked} existing items. Created {len(added)} missing items."]
    if added:
        sections.append(["**Created**"] + [f"> {x}" for x in added])
    if issues:
        sections.append(["**Needs attention**"] + [f"> {x}" for x in issues])
    await interaction.followup.send(view=build_card("Build Report", sections, accent=RED if issues else GREEN), ephemeral=True)


@bot.tree.command(name="deauthorize", description="Owner only: switch Rivalz off in this server, then leave it.")
@app_commands.guild_only()
async def deauthorize(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    await interaction.response.send_message(
        "This switches Rivalz off in this server and removes the bot from it. Channels and roles stay. Continue?",
        view=DeauthorizeConfirm(interaction.guild.id), ephemeral=True)


@bot.tree.command(name="restoreboard", description="Owner only: put leaderboard wins back from an old data file.")
@app_commands.describe(file="leaderboard_data.json, leaderboard_data.json.bak or rivalz_data.json from your old folder")
async def restoreboard(interaction: discord.Interaction, file: discord.Attachment):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if file.size > 25 * 1024 * 1024:
        return await notice(interaction, "File Too Big", "> That file is too large.")
    raw = await file.read()
    data = {}
    if raw.startswith(b"SQLite format 3\x00"):  # a database backup (from /backup or the backups folder)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as fh:
                fh.write(raw)
                tmp = fh.name
            src_db = sqlite3.connect(tmp)
            try:
                cols = ("g", "m", "n", "ts", "w", "l", "ws", "ls")
                data["matches"] = [dict(zip(cols, r)) for r in src_db.execute("SELECT g, m, n, ts, w, l, ws, ls FROM matches")]
            finally:
                src_db.close()
        except Exception:
            return await notice(interaction, "Not A Data File", "> That is not a valid Rivalz database file.")
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
    else:
        try:
            data = json.loads(raw.decode("utf-8"))
            assert isinstance(data, dict)
        except Exception:
            return await notice(interaction, "Not A Data File", "> That is not a valid JSON or database file.")
    rows = [r for r in data.get("matches", []) if isinstance(r, dict)]
    sources = [(a, a.get("created", 0)) for a in (data.get("archive") or {}).values() if isinstance(a, dict)]
    sources += [(t, t.get("ended_at") or t.get("created", 0)) for t in (data.get("tickets") or {}).values()
                if isinstance(t, dict) and t.get("status") in ("ended", "finished")]
    for src, ts in sources:
        try:
            row = match_row(src, ts)
        except Exception:
            row = None
        if row:
            rows.append(row)
    seen = {(x["g"], x["m"], x["n"]) for x in lbstore.d["matches"]}
    added = 0
    for r in rows:
        try:
            key = (r["g"], r["m"], r["n"])
            if r["m"] not in MODES or key in seen:
                continue
            lbstore.d["matches"].append({"g": r["g"], "m": r["m"], "n": r["n"], "ts": int(r["ts"]), "w": int(r["w"]),
                                         "l": int(r["l"]), "ws": r.get("ws", 0), "ls": r.get("ls", 0)})
            seen.add(key)
            added += 1
        except Exception:
            continue
    lbstore.save()
    schedule_lb_refresh()
    await notice(interaction, "Leaderboard Restored",
                 [f"> Added **{added}** matches ({len(lbstore.d['matches'])} saved in total).",
                  "> The boards refresh in a few seconds."], accent=GREEN)


@bot.tree.command(name="rebuildboard", description="Owner only: rebuild the leaderboard from the result cards in a results channel.")
@app_commands.describe(channel="The results channel to read (default: this server's results channel)")
async def rebuildboard(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    if not interaction.guild:
        return await interaction.response.send_message("Use this inside a server.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    chan = channel
    if chan is None:
        rid = gcfg(interaction.guild.id)["ch"].get("results") or (LEGACY["results"] if interaction.guild.get_channel(LEGACY["results"]) else None)
        chan = interaction.guild.get_channel(rid) if rid else None
    if not chan:
        return await notice(interaction, "No Results Channel", "> Pick the results channel with the `channel` option.")
    try:
        scanned, added = await rebuild_from_results(interaction.guild, chan)
    except discord.HTTPException as exc:
        print(f"Rebuild failed: {exc!r}")
        return await notice(interaction, "Could Not Read The Channel",
                            "> Rivalz needs **View Channel** and **Read Message History** in that channel.")
    schedule_lb_refresh()
    await notice(interaction, "Leaderboard Rebuilt",
                 [f"> Read **{scanned}** result cards from {chan.mention}.",
                  f"> Added **{added}** matches ({len(lbstore.d['matches'])} saved in total).",
                  "> The boards refresh in a few seconds."], accent=GREEN)


@bot.tree.command(name="backup", description="Owner only: download a copy of the Rivalz database.")
async def backup_cmd(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as fh:
            tmp = fh.name
        out = sqlite3.connect(tmp)
        try:
            DB.backup(out)
        finally:
            out.close()
        with open(tmp, "rb") as fh:
            blob = fh.read()
        await interaction.followup.send(
            f"Backup: {len(lbstore.d['matches'])} matches. Keep this file safe; `/restoreboard` can load it back.",
            file=discord.File(io.BytesIO(blob), filename="rivalz.sqlite3"), ephemeral=True)
    except Exception as exc:
        print(f"Backup failed: {exc!r}")
        await notice(interaction, "Backup Failed", "> Could not make or send the backup (it may be too large for Discord).")
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)


@bot.tree.command(name="addmatch", description="Owner only: add one past result to the global leaderboard.")
@app_commands.describe(mode="Duel", winner="Who won", loser="Who lost", days_ago="How many days ago it happened (default 0)")
@app_commands.choices(mode=[app_commands.Choice(name="Duel", value="duel")])
async def addmatch(interaction: discord.Interaction, mode: app_commands.Choice[str], winner: discord.User,
                   loser: discord.User, days_ago: app_commands.Range[int, 0, 3650] = 0):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    if winner.id == loser.id:
        return await notice(interaction, "Invalid", "> The winner and loser must be different people.")
    await interaction.response.defer(ephemeral=True)
    lbstore.d["matches"].append({"g": interaction.guild_id or 0, "m": mode.value, "n": -int(time.time() * 1000),
                                 "ts": int(time.time()) - days_ago * 86400, "w": winner.id, "l": loser.id, "ws": 0, "ls": 0})
    lbstore.save()
    schedule_lb_refresh()
    await notice(interaction, "Match Added",
                 [f"> **{mode.name}:** {winner.mention} beat {loser.mention}", "> The boards refresh in a few seconds."],
                 accent=GREEN)


@bot.tree.command(name="update", description="Owner only: update Rivalz in this server to its current features. Nothing is removed.")
@app_commands.guild_only()
async def update_cmd(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    guild = interaction.guild
    if not is_authorized(guild.id):
        authorize_guild(guild.id, interaction.user.id)
    await interaction.response.defer(ephemeral=True)
    perms = guild.me.guild_permissions
    if not (perms.manage_channels and perms.manage_roles):
        return await notice(interaction, "Missing Permission",
                            "> Rivalz needs **Manage Channels** and **Manage Roles**. Give the bot those, then run `/update` again.")
    lines = await do_update(guild)
    await interaction.followup.send(view=build_card("Update Report", [lines], accent=GREEN), ephemeral=True)


@bot.tree.command(name="help", description="See what Rivalz can do.")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(view=build_card("Rivalz Help", [
        [f"> Challenge rivals to a **Duel** or **Squad Up** from the matchmaking panel. First to the chosen rounds wins."],
        ["`/ping` - check that Rivalz is online (everyone)",
         "`/member stats [member]` - Member stats card with their avatar. Also `.member stats`, `?member stats` (everyone)",
         "`/streak [member]` - win streak status: current, best, next milestone (everyone)",
         "`/set count d` - set a player's leaderboard count (developer only)",
         "`/rank`, `/panel`, `/authorize`, `/build`, `/update`, `/backup`, `/deauthorize` ... - owner only"],
        ["> You can also start a message with **R** or **Rivalz**: `R ping`, `R leaderboard`, `R top 3`, `R rank`, `R open general`, "
         "`R open Divisions category`, `R channels`.",
         "> Developer and trusted users: `R update`, `R panel`, `R build`, `R authorize`, `R backup`, `R db`, `R deauthorize`. "
         "Developer only: `/trust add`, `/trust remove` (or `R ta @user`, `R tr @user`).",
         "> Watch a live match from the ongoing-ping channel with **Join as Spectator** (no limit, one match at a time). Spectators can only use Join, Profile and Join VC."],
    ], accent=GREY), ephemeral=True)


@bot.tree.command(name="rank", description="See your global Duel rank.")
async def rank_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    uid = interaction.user.id
    sections = []
    for mode in LB_MODES:
        info = rank_info(standings(mode, "all"), uid)
        name = MODES[mode]["name"]
        if info:
            sections.append([f"**{name}**", f"> **Rank:** #{info[0]} (Top {info[3]:.2f}%)",
                             f"> **Wins:** {info[1]}  |  **Losses:** {info[2]}"])
        else:
            sections.append([f"**{name}**", "> Unranked. Win a match to get on the board."])
    await interaction.followup.send(view=build_card("Your Rank (All-time)", sections, accent=GREEN), ephemeral=True)


@bot.tree.command(name="streak", description="Check a win streak (yours by default): current, best and the server record.")
@app_commands.describe(member="Whose streak to check (default: you)", mode="Duel")
@app_commands.choices(mode=[app_commands.Choice(name="Duel", value="duel")])
async def streak_cmd(interaction: discord.Interaction, member: discord.User = None, mode: app_commands.Choice[str] = None):
    target = member or interaction.user
    await interaction.response.defer()
    await interaction.followup.send(
        view=streak_card(target.id, [mode.value] if mode else None, mention=True),
        allowed_mentions=NO_PING)


# ============================================================ /member stats  (also  .member stats  ?member stats)
STATS_BLACK = 0x010101      # Discord treats pure 0 as "no colour", so this is the darkest real black
MEMBER_STATS_RE = re.compile(r"^\s*[./?]\s*member\s*stats?\b[\s,:;-]*(?P<who>.*)$", re.I | re.S)
_stats_cooldown = {}


def win_rate_value(w: int, l: int) -> float:
    """Win rate 0.00 - 100.00 (%): wins / (wins + losses) x 100."""
    return (w / (w + l) * 100) if (w + l) else 0.0


def win_rate_text(w: int, l: int) -> str:
    return f"{win_rate_value(w, l):05.2f}%"      # 00.00% ... 100.00%


def overall_rows():
    """Duel wins and losses (all-time, global), ranked like a leaderboard."""
    tally = {}
    for mode in LB_MODES:
        for uid, w, l in standings(mode, "all"):
            e = tally.setdefault(uid, [0, 0])
            e[0] += w
            e[1] += l
    return sorted(((uid, w, l) for uid, (w, l) in tally.items()), key=lambda r: (-r[1], r[2], r[0]))


def stats_for(uid: int, view: str):
    """(rank, wins, losses, top_percent) for one view, rank None when unranked."""
    rows = overall_rows() if view == "overall" else standings(view, "all")
    info = rank_info(rows, uid)
    return info if info else (None, 0, 0, None)


class StatsView(discord.ui.LayoutView):
    """Member stats card: the member's own avatar and Duel stats. No buttons."""

    def __init__(self, asker_id: int, user, current: str = "overall", guild_id=None):
        super().__init__(timeout=None)
        self.asker_id, self.user, self.message = asker_id, user, None
        name = getattr(user, "display_name", None) or getattr(user, "global_name", None) or user.name
        rank, w, l, top = stats_for(user.id, "overall")
        head = discord.ui.TextDisplay(f"# Member Statistics\nStats for **{md(name)}**")
        body = [
            f"**User:** <@{user.id}>",
            f"**Rank:** `#{rank}`" if rank else "**Rank:** `Unranked`",
            f"**Top:** `{top:.2f}%`" if top is not None else "**Top:** `--`",
            f"**Matches:** `{w + l}`",
            f"**Wins:** `{w}`",
            f"**Losses:** `{l}`",
            f"**Win Rate:** `{win_rate_text(w, l)}`",
            f"**Tryout Rank:** `{member_tryout_rank(guild_id, user.id)}`",
        ]
        container = discord.ui.Container(accent_colour=STATS_BLACK)
        container.add_item(discord.ui.Section(head, discord.ui.TextDisplay("\n".join(body)),
                                              accessory=discord.ui.Thumbnail(user.display_avatar.url)))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay("-# Rivalz | Global all-time leaderboard"))
        self.add_item(container)


member_group = app_commands.Group(name="member", description="Member tools.")


@member_group.command(name="stats", description="See the stats of yourself or any member.")
@app_commands.describe(member="Whose stats to show (default: you)")
async def member_stats_cmd(interaction: discord.Interaction, member: discord.User = None):
    await interaction.response.defer()
    target = member or interaction.user
    view = StatsView(interaction.user.id, target, guild_id=interaction.guild_id)
    view.message = await interaction.followup.send(view=view, wait=True, allowed_mentions=discord.AllowedMentions.none())


bot.tree.add_command(member_group)


async def member_stats_text(message: discord.Message):
    """.member stats  ?member stats  [@member | member id | reply to someone]"""
    m = MEMBER_STATS_RE.match(message.content or "")
    if not m:
        return
    now = time.time()
    if now - _stats_cooldown.get(message.author.id, 0) < 3:
        return
    _stats_cooldown[message.author.id] = now
    who = (m.group("who") or "").strip()
    target = None
    if who:
        ids = re.findall(r"\d{15,25}", who)
        if ids:
            uid = int(ids[0])
            target = message.guild.get_member(uid) if message.guild else None
            if not target:
                try:
                    target = await bot.fetch_user(uid)
                except discord.HTTPException:
                    target = None
        elif message.guild:
            target = message.guild.get_member_named(who.lstrip("@"))
        if not target:
            return await message.reply("I could not find that member. Mention them or give their ID.", mention_author=False)
    else:
        ref = message.reference.resolved if message.reference else None
        if isinstance(ref, discord.Message):
            target = (message.guild.get_member(ref.author.id) if message.guild else None) or ref.author
        else:
            target = message.author
    view = StatsView(message.author.id, target, guild_id=message.guild.id if message.guild else None)
    view.message = await message.reply(view=view, mention_author=False, allowed_mentions=discord.AllowedMentions.none())


set_group = app_commands.Group(name="set", description="Developer only: leaderboard tools.")
count_group = app_commands.Group(name="count", description="Developer only: set a player's leaderboard count.", parent=set_group)


async def set_count(interaction: discord.Interaction, mode: str, user: discord.User, wins, losses):
    if not is_real_owner(interaction.user):
        return await interaction.response.send_message("Only the developer can use this command.", ephemeral=True)
    if wins is None and losses is None:
        return await interaction.response.send_message("Give at least `wins` or `losses`.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    prev_w, prev_l = next(((w, l) for u, w, l in standings(mode, "all") if u == user.id), (0, 0))   # what the board shows now
    # what the saved matches already give this player on the all-time board (without any earlier manual change)
    adj = lbstore.d.setdefault("adjust", {}).setdefault(mode, {})
    adj.pop(str(user.id), None)
    cur_w, cur_l = next(((w, l) for u, w, l in standings(mode, "all") if u == user.id), (0, 0))
    new_w = cur_w if wins is None else wins
    new_l = cur_l if losses is None else losses
    adj[str(user.id)] = [new_w - cur_w, new_l - cur_l]
    if adj[str(user.id)] == [0, 0]:
        adj.pop(str(user.id), None)
    lbstore.save()
    schedule_lb_refresh()
    try:   # extra wins count as wins in a row (streak cards post), extra losses reset the streak
        await apply_manual_streak(interaction.guild_id, mode, user.id, new_w - prev_w, new_l - prev_l)
    except Exception as exc:
        print(f"Manual streak update failed: {exc!r}")
    cur_streak = (streak_table(mode).get(user.id) or {}).get("cur", 0)
    await notice(interaction, "Leaderboard Count Set",
                 [f"> **{MODES[mode]['name']}:** {user.mention} is now `{new_w}` wins / `{new_l}` losses (all-time).",
                  f"> Win streak: `{cur_streak}`. Streak cards post in the streaks channel at {STREAK_MIN}, then every {STREAK_STEP}.",
                  "> The boards refresh in a few seconds. Matches already recorded are kept."], accent=GREEN)


@count_group.command(name="d", description="Developer only: set a player's DUEL wins / losses on the leaderboard.")
@app_commands.describe(user="Whose count to set", wins="Total duel wins", losses="Total duel losses")
async def set_count_d(interaction: discord.Interaction, user: discord.User,
                      wins: app_commands.Range[int, 0, 100000] = None, losses: app_commands.Range[int, 0, 100000] = None):
    await set_count(interaction, "duel", user, wins, losses)


bot.tree.add_command(set_group)


trust_group = app_commands.Group(name="trust", description="Developer only: trusted users get full owner access.", guild_only=True)


@trust_group.command(name="add", description="Developer only: trust a user so they can use every owner command and the full bot.")
@app_commands.describe(user="Who to trust")
async def trust_add_cmd(interaction: discord.Interaction, user: discord.User):
    if not is_real_owner(interaction.user):
        return await interaction.response.send_message("Only the developer can manage trusted users.", ephemeral=True)
    if user.bot or user.id == OWNER_ID:
        return await interaction.response.send_message("Pick a real user other than yourself.", ephemeral=True)
    text = f"{user.mention} is trusted now. They can use every owner command and the full bot." if trust_add(user.id) \
        else f"{user.mention} is already trusted."
    await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_PING)


@trust_group.command(name="remove", description="Developer only: remove a user's trust.")
@app_commands.describe(user="Who to remove")
async def trust_remove_cmd(interaction: discord.Interaction, user: discord.User):
    if not is_real_owner(interaction.user):
        return await interaction.response.send_message("Only the developer can manage trusted users.", ephemeral=True)
    text = f"{user.mention} is not trusted any more." if trust_remove(user.id) else f"{user.mention} was not trusted."
    await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_PING)


@trust_group.command(name="list", description="Developer only: see who is trusted.")
async def trust_list_cmd(interaction: discord.Interaction):
    if not is_real_owner(interaction.user):
        return await interaction.response.send_message("Only the developer can manage trusted users.", ephemeral=True)
    ids = store.d.get("trusted") or []
    await interaction.response.send_message("Trusted: " + " ".join(f"<@{i}>" for i in ids) if ids else "Nobody is trusted yet.",
                                            ephemeral=True, allowed_mentions=NO_PING)


bot.tree.add_command(trust_group)


@bot.tree.error
async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if late_click(error):   # answered after Discord's 3 second limit (the bot was busy or just waking up): nothing to reply to
        print("A command arrived too late to answer (Unknown interaction) - ignored. Just run it again.")
        return
    print(f"Command error: {error!r}")
    await safe_reply(interaction, "Something went wrong. Please try again.")






def _harden_buttons():
    """Buttons clicked while the bot was busy / waking up used to dump a long error. Now they are ignored quietly,
    and any other button error gets the normal 'Something went wrong' reply."""
    for cls in (ChallengeButton, TicketButton, ReopenButton, OpenGankButton, LbButton, LbPage, LbSelect, LbJump,
                SpectateButton, LogSpectatorsButton, RemoveSpectatorButton, SquadLobbyButton, SquadTicketButton,
                SquadInviteButton, TryoutButton,
                TrainingButton):
        original = cls.callback

        async def callback(self, interaction, _original=original, _name=cls.__name__):
            try:
                return await _original(self, interaction)
            except Exception as exc:
                if late_click(exc):
                    print(f"{_name}: the click arrived too late (Unknown interaction) - ignored. Click it again.")
                    return
                await self.on_error(interaction, exc)

        cls.callback = callback


_harden_buttons()


if __name__ == "__main__":
    if not TOKEN or TOKEN.startswith("PUT_"):
        raise SystemExit("Set DISCORD_TOKEN (in .env or your environment) first.")
    try:
        bot.run(TOKEN)
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            "Turn on MESSAGE CONTENT INTENT in the Discord Developer Portal (your app > Bot > Privileged Gateway "
            "Intents), save, then restart the bot.")
