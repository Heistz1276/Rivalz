"""
Rivalz - Matchmaking bot for Duels and Squad Up

FILE 1 of 3 - rivalz_core.py  (loaded first)
  config, storage, cloud database, Roblox helpers, per-server setup, card builders, ticket state,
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
import threading
import atexit
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote as urlquote, urlparse


def _bootstrap():
    """Install missing libraries automatically (fixes hosts that skip requirements.txt)."""
    def ok():
        try:
            import aiohttp, dotenv, PIL  # noqa: F401
            import discord
            return hasattr(discord.ui, "LayoutView") and hasattr(discord.ui, "Label")
        except ImportError:
            return False

    if ok():
        return
    pkgs = ["discord.py>=2.6.0", "aiohttp>=3.10", "python-dotenv>=1.0", "Pillow>=10.0"]
    base = [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade"] + pkgs
    print("Installing required libraries...")
    try:
        subprocess.check_call(base)
    except subprocess.CalledProcessError:
        subprocess.check_call(base + ["--break-system-packages"])


_bootstrap()

import aiohttp  # noqa: E402
import discord  # noqa: E402
from discord import app_commands  # noqa: E402
from discord.ext import commands, tasks  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
START_TIME = time.time()
try:  # changes whenever you upload a new version of ANY of the 3 files -> the bot posts fresh panels/leaderboards
    _hasher = hashlib.sha1()
    for _part in ("rivalz_core.py", "rivalz_play.py", "main.py"):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), _part), "rb") as _fh:
            _hasher.update(_fh.read())
    CODE_HASH = _hasher.hexdigest()[:12]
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
}

EXPIRY_MINUTES = env_int("CHALLENGE_EXPIRY_MINUTES", 30)
MAX_ROUNDS = env_int("MAX_ROUNDS", 25)
# Spectators have NO limit. A member can only spectate ONE live match at a time (see active_spectating).
RIVALZ_COOLDOWN = 3           # seconds between "Rivalz <command>" messages from the same person (the developer is exempt)
LB_RESET_ID = ""   # leaderboard wipe is DISABLED. Nothing is ever reset or deleted by an update.
MSG_NOTICE_AT = 10            # the "Match Details" card is posted at the 10th message of a ticket ...
MSG_NOTICE_REMOVE_AT = 20     # ... and removed again at the 20th message
LB_MODES = ("duel",)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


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
ON_RAILWAY = bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID") or os.getenv("RAILWAY_SERVICE_ID"))
VOLUME_DIR = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
# Order: DATA_DIR you set > the Railway volume (auto) > the code folder (WIPED on every Railway deploy!)
DATA_DIR = os.getenv("DATA_DIR", "").strip() or VOLUME_DIR or BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)
EPHEMERAL_DISK = ON_RAILWAY and not (os.getenv("DATA_DIR", "").strip() or VOLUME_DIR)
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


# ============================================================ storage
DB_FILE = os.path.join(DATA_DIR, "rivalz.sqlite3")


def open_db():
    db = sqlite3.connect(DB_FILE, check_same_thread=False, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")   # safe with WAL; FULL made every save wait on slow volume disks and delayed replies
    db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS matches (
        g INTEGER NOT NULL, m TEXT NOT NULL, n INTEGER NOT NULL, ts INTEGER NOT NULL,
        w INTEGER NOT NULL, l INTEGER NOT NULL, ws INTEGER, ls INTEGER, PRIMARY KEY (g, m, n))""")
    db.commit()
    return db


DB = open_db()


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


# ============================================================ optional free cloud database (Supabase)
# The bot keeps working from its local SQLite file. When SUPABASE_URL and SUPABASE_KEY are set, every change is also
# copied to a free Supabase (Postgres) database in the background, and on start-up the cloud copy is restored first.
# So a redeploy, a wiped disk or a new host never loses the leaderboard, tickets or settings.
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
CLOUD_ON = bool(SUPABASE_URL and SUPABASE_KEY)


def cloud_split(top: str, text: str) -> dict:
    """One local kv row -> cloud rows. A dict value is split into one row per entry ('top:sub'), so saving one ticket
    uploads one small row, not every ticket. Anything else (lists, text, lb_meta) is one row."""
    if top == "lb_meta":
        return {top: text}
    try:
        val = json.loads(text)
    except Exception:
        return {top: text}
    if isinstance(val, dict):
        return {f"{top}:{sub}": json.dumps(v, separators=(",", ":")) for sub, v in val.items()}
    return {top: text}


def cloud_join(rows: dict) -> dict:
    """Cloud rows -> local kv rows (the reverse of cloud_split)."""
    whole, parts = {}, {}
    for k, v in rows.items():
        if ":" in k:
            top, sub = k.split(":", 1)
            try:
                parts.setdefault(top, {})[sub] = json.loads(v)
            except Exception:
                continue
        else:
            whole[k] = v
    for top, d in parts.items():
        whole[top] = json.dumps(d, separators=(",", ":"))
    return whole


class Cloud:
    def __init__(self):
        self.ready = False
        self.saved = {}          # cloud key -> text as last confirmed in the cloud
        self.lock = threading.Lock()
        self.pend_kv = {}        # cloud key -> text (None = delete)
        self.pend_up = {}        # (g, m, n) -> match row tuple
        self.pend_del = set()    # (g, m, n)
        self.wake = threading.Event()
        self.last_error = ""
        self.last_ok = 0.0

    def _call(self, method, path, body=None, extra=None, timeout=25):
        headers = {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}
        if SUPABASE_KEY.startswith("eyJ"):          # old style (JWT) keys also go in Authorization
            headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
        if extra:
            headers.update(extra)
        data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/{path}", data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def _fetch_all(self, table, order):
        rows, offset = [], 0
        while True:
            chunk = self._call("GET", f"{table}?select=*&order={order}&limit=1000&offset={offset}") or []
            rows.extend(chunk)
            if len(chunk) < 1000:
                return rows
            offset += 1000

    def start(self):
        if not CLOUD_ON:
            print("Storage: local SQLite file only. Set SUPABASE_URL and SUPABASE_KEY for the free cloud database.")
            return
        try:
            kv_rows = {r["k"]: r["v"] for r in self._fetch_all("rivalz_kv", "k.asc")}
            m_rows = self._fetch_all("rivalz_matches", "g.asc,m.asc,n.asc")
        except Exception as exc:
            self.last_error = repr(exc)
            print(f"Cloud database: could not reach Supabase ({exc!r}). Running on the local file for now, will keep retrying.")
            threading.Thread(target=self._late_connect, daemon=True, name="cloud-retry").start()
            return
        if kv_rows or m_rows:   # the cloud copy is the truth: restore it into the local file
            try:
                if DB.execute("SELECT COUNT(*) FROM kv").fetchone()[0]:
                    dest = os.path.join(DATA_DIR, f"rivalz_before_cloud_restore_{datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S')}.sqlite3")
                    out = sqlite3.connect(dest)
                    try:
                        DB.backup(out)
                    finally:
                        out.close()
            except Exception as exc:
                print(f"Cloud database: could not keep a copy of the local file first: {exc!r}")
            joined = cloud_join(kv_rows)
            with DB:
                DB.execute("DELETE FROM kv")
                DB.execute("DELETE FROM matches")
                DB.executemany("INSERT INTO kv (key, value) VALUES (?, ?)", list(joined.items()))
                DB.executemany("INSERT OR REPLACE INTO matches (g, m, n, ts, w, l, ws, ls) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               [(r["g"], r["m"], r["n"], r["ts"], r["w"], r["l"], r.get("ws"), r.get("ls")) for r in m_rows])
            self.saved = dict(kv_rows)
            print(f"Cloud database: restored {len(kv_rows)} records and {len(m_rows)} matches from Supabase.")
        else:                   # first run with an empty cloud: upload what is local
            for key, val in DB.execute("SELECT key, value FROM kv").fetchall():
                self.pend_kv.update(cloud_split(key, val))
            for row in DB.execute("SELECT g, m, n, ts, w, l, ws, ls FROM matches").fetchall():
                self.pend_up[(row[0], row[1], row[2])] = tuple(row)
            print(f"Cloud database: it is empty, uploading {len(self.pend_kv)} records and {len(self.pend_up)} matches.")
        self.ready = True
        threading.Thread(target=self._worker, daemon=True, name="cloud-sync").start()
        atexit.register(self.flush_now)
        if self.pend_kv or self.pend_up:
            self.wake.set()

    def _late_connect(self):
        """Supabase was down at start-up: retry every 30s. Once it answers, what this run saved locally is uploaded
        (nothing in the cloud is overwritten or deleted by this)."""
        while not self.ready:
            time.sleep(30)
            try:
                self._fetch_all("rivalz_kv", "k.asc")
            except Exception as exc:
                self.last_error = repr(exc)
                continue
            try:
                for key, val in DB.execute("SELECT key, value FROM kv").fetchall():
                    self.pend_kv.update(cloud_split(key, val))
                for row in DB.execute("SELECT g, m, n, ts, w, l, ws, ls FROM matches").fetchall():
                    self.pend_up[(row[0], row[1], row[2])] = tuple(row)
            except Exception as exc:
                print(f"Cloud database: late upload prepare failed: {exc!r}")
            self.ready = True
            threading.Thread(target=self._worker, daemon=True, name="cloud-sync").start()
            atexit.register(self.flush_now)
            self.wake.set()
            print("Cloud database: Supabase is reachable now, uploading the local data.")

    def put_top(self, top, text):
        if not self.ready:
            return
        want = cloud_split(top, text)
        prefix = top + ":"
        with self.lock:
            def eff(k):
                return self.pend_kv[k] if k in self.pend_kv else self.saved.get(k)
            keys = {k for k in list(self.saved) + list(self.pend_kv) if k == top or k.startswith(prefix)}
            for k, v in want.items():
                if eff(k) != v:
                    self.pend_kv[k] = v
            for k in keys:
                if k not in want and eff(k) is not None:
                    self.pend_kv[k] = None
        self.wake.set()

    def put_matches(self, rows, gone):
        if not self.ready:
            return
        with self.lock:
            for r in rows:
                self.pend_up[(r[0], r[1], r[2])] = tuple(r)
                self.pend_del.discard((r[0], r[1], r[2]))
            for k in gone:
                self.pend_up.pop(tuple(k), None)
                self.pend_del.add(tuple(k))
        self.wake.set()

    def pending(self) -> int:
        with self.lock:
            return len(self.pend_kv) + len(self.pend_up) + len(self.pend_del)

    def _flush(self) -> bool:
        with self.lock:
            kv, up, dele = dict(self.pend_kv), dict(self.pend_up), set(self.pend_del)
            self.pend_kv.clear()
            self.pend_up.clear()
            self.pend_del.clear()
        if not (kv or up or dele):
            return True
        try:
            merge = {"Prefer": "resolution=merge-duplicates,return=minimal"}
            rows = [{"k": k, "v": v} for k, v in kv.items() if v is not None]
            for i in range(0, len(rows), 100):
                self._call("POST", "rivalz_kv?on_conflict=k", rows[i:i + 100], merge)
            for k, v in kv.items():
                if v is None:
                    self._call("DELETE", "rivalz_kv?k=eq." + urlquote(k, safe=""), None, {"Prefer": "return=minimal"})
            mrows = [{"g": r[0], "m": r[1], "n": r[2], "ts": r[3], "w": r[4], "l": r[5], "ws": r[6], "ls": r[7]} for r in up.values()]
            for i in range(0, len(mrows), 100):
                self._call("POST", "rivalz_matches?on_conflict=g,m,n", mrows[i:i + 100], merge)
            for g, m, n in dele:
                self._call("DELETE", f"rivalz_matches?g=eq.{int(g)}&m=eq.{urlquote(str(m), safe='')}&n=eq.{int(n)}", None,
                           {"Prefer": "return=minimal"})
        except Exception as exc:
            with self.lock:   # put back what failed, without overwriting anything newer
                for k, v in kv.items():
                    self.pend_kv.setdefault(k, v)
                for k, r in up.items():
                    if k not in self.pend_del:
                        self.pend_up.setdefault(k, r)
                for k in dele:
                    if k not in self.pend_up:
                        self.pend_del.add(k)
            if str(exc) != self.last_error:
                print(f"Cloud database: upload failed, will retry ({exc!r})")
            self.last_error = str(exc)
            return False
        with self.lock:
            for k, v in kv.items():
                if v is None:
                    self.saved.pop(k, None)
                else:
                    self.saved[k] = v
        self.last_error = ""
        self.last_ok = time.time()
        return True

    def _worker(self):
        fails = 0
        while True:
            self.wake.wait()
            time.sleep(1.5)          # collect a burst of changes into one upload
            self.wake.clear()
            if self._flush():
                fails = 0
            else:
                fails += 1
                time.sleep(min(60, 5 * fails))
                self.wake.set()

    def flush_now(self):
        if self.ready:
            for _ in range(3):
                if self._flush():
                    break

    def status_text(self) -> str:
        local = f"{len(store.d.get('tickets', {}))} tickets, {len(lbstore.d['matches'])} leaderboard matches stored locally"
        if not CLOUD_ON:
            return f"Storage: local file only ({DB_FILE}). {local}. Set SUPABASE_URL and SUPABASE_KEY to turn on the free cloud database."
        if not self.ready:
            return f"Storage: Supabase is set up but was not reachable at start-up, so this run uses the local file only. {local}. Last error: {self.last_error or 'unknown'}"
        ago = f"{int(time.time() - self.last_ok)}s ago" if self.last_ok else "nothing uploaded yet"
        err = f" Last error: {self.last_error}" if self.last_error else ""
        return f"Storage: Supabase connected. {local}. Waiting to upload: {self.pending()}. Last upload: {ago}.{err}"


CLOUD = Cloud()
CLOUD.start()


class Store:
    """Everything except the leaderboard matches. Same store.d dict as before, saved into SQLite (table kv),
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
                print(f"Imported {path} into the SQLite database.")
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
        with DB:  # one transaction: all or nothing
            for k, val in self.d.items():
                txt = json.dumps(val, separators=(",", ":"))
                if self._saved.get(k) != txt:
                    DB.execute("INSERT INTO kv (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, txt))
                    self._saved[k] = txt
                    changed.append((k, txt))
        for k, txt in changed:   # copy to the free cloud database too (background, never blocks the bot)
            try:
                CLOUD.put_top(k, txt)
            except Exception as exc:
                print(f"Cloud sync error: {exc!r}")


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
# Where a share link is opened through Roseal. If Roseal's page for share links uses another address, change it
# here (or set ROSEAL_SHARE_URL in .env). {code} and {type} are filled in for you.
ROSEAL_SHARE_URL = os.getenv("ROSEAL_SHARE_URL", "").strip() or "https://www.roseal.live/join?code={code}&type={type}"
LINK_HOSTS = {"roblox.com", "www.roblox.com", "web.roblox.com", "roseal.live", "www.roseal.live"}
JOB_RE = re.compile(r"^[0-9a-fA-F-]{32,40}$")
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
SERVER_HELP = (
    "> Paste a Roblox server link. These work:\n"
    "> - a **Roseal** join link (`roseal.live/join?placeId=...&gameInstanceId=...`)\n"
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


def server_urls(srv):
    """Returns (roseal_url or None, roblox_url) for a saved server dict."""
    if not srv:
        return None, None
    kind = srv.get("kind")
    if kind == "public":
        return (f"https://www.roseal.live/join?placeId={srv['place']}&gameInstanceId={srv['job']}",
                f"https://www.roblox.com/games/start?placeId={srv['place']}&gameInstanceId={srv['job']}")
    if kind == "private":
        return None, f"https://www.roblox.com/games/start?placeId={srv['place']}&linkCode={srv['code']}"
    if kind == "share":
        stype = srv.get("stype", "ExperienceInvite")
        roseal = ROSEAL_SHARE_URL.format(code=srv["code"], type=stype)
        return roseal, f"https://www.roblox.com/share?code={srv['code']}&type={stype}"
    return None, None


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


# ============================================================ ticket card
def ticket_view(t, ping=False):
    m = MODES[t["mode"]]
    p0, p1 = t["p"]
    status = t["status"]
    view = discord.ui.LayoutView(timeout=None)
    if ping:
        view.add_item(discord.ui.TextDisplay(f"<@{p0['discord_id']}> <@{p1['discord_id']}>"))

    c = discord.ui.Container(accent_colour=m["colour"] if status == "open" else GREY)
    c.add_item(discord.ui.TextDisplay(f"## {m['name']} Ticket #{t['number']:03d}"))
    if t.get("banner"):   # the duel.gif that was attached when the ticket was opened
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://duel.gif")
        c.add_item(gallery)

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
        await channel.get_partial_message(t["message_id"]).edit(view=ticket_view(t))
    except discord.HTTPException as exc:
        print(f"Could not refresh ticket card: {exc!r}")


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
        store.d["counters"][ch["mode"]] += 1
        n = store.d["counters"][ch["mode"]]
        store.save()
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
            voice_ow[mem] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
        if staff_role:
            voice_ow[staff_role] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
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
    t["banner"] = bool(DUEL_GIF)
    try:
        if t["banner"]:
            msg = await channel.send(view=ticket_view(t, ping=True), file=discord.File(DUEL_GIF, filename="duel.gif"))
        else:
            msg = await channel.send(view=ticket_view(t, ping=True))
    except discord.HTTPException as exc:   # the gif could not be uploaded: open the ticket without the banner
        if not t["banner"]:
            raise
        print(f"Could not attach duel.gif, opening the ticket without it: {exc!r}")
        t["banner"] = False
        msg = await channel.send(view=ticket_view(t, ping=True))
    t["message_id"] = msg.id
    store.d["tickets"][str(channel.id)] = t
    store.save()
    await log_opened(t)
    await post_ongoing(t)  # Ongoing-Ping: live card with a Join as Spectator button
    return channel, t


async def process_accept(ch, rival, prof):
    """Create the ticket for an accepted challenge. Returns (channel, error)."""
    ch["status"] = "accepted"
    ch["opp"] = {k: prof.get(k) for k in ("roblox_id", "roblox_name", "roblox_display")}
    store.save()
    guild = bot.get_guild(ch["guild_id"])
    try:
        channel, t = await create_ticket(guild, ch)
    except Exception as exc:
        ch["status"] = "pending"
        store.save()
        print(f"Ticket creation failed: {exc!r}")
        return None, exc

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
        if not ch or ch["status"] != "pending":
            return await interaction.response.edit_message(
                view=build_card("Challenge Closed", ["> This challenge is no longer active."], accent=GREY))
        if interaction.user.id != ch["opponent"]:
            return await interaction.response.send_message("This challenge is not for you.", ephemeral=True)
        if not await guard(interaction, ch["guild_id"]):
            return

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
        if not ch or ch["status"] != "pending" or interaction.user.id != ch["opponent"]:
            return await notice(interaction, "Challenge Closed", "> This challenge is no longer active.")
        rb = await bot.roblox.user_by_name(self.name.value.strip())
        if not rb:
            return await notice(interaction, "Not Found", "> That Roblox username was not found. Press Accept and try again.")
        prof = store.d["profiles"].setdefault(str(interaction.user.id), {})
        prof.update({"roblox_id": rb["id"], "roblox_name": rb["name"], "roblox_display": rb["display"]})
        store.save()
        channel, err = await process_accept(ch, interaction.user, prof)
        if err:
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

        self.server = discord.ui.TextInput(placeholder="Roseal / Roblox server link", min_length=10, max_length=400)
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
            await put(vc, m, discord.PermissionOverwrite(view_channel=True, connect=True, speak=True))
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
    await refresh_leaderboards(guild, repost=True)
    return tickets, cards


async def send_spectator_card(interaction, t, entry, already=False):
    roseal, roblox = server_urls(t.get("server"))
    m = MODES[t["mode"]]
    buttons = [discord.ui.Button(label="Open Ticket", url=ticket_jump(t))]
    if roseal:
        buttons.append(discord.ui.Button(label="Open Roseal", url=roseal))
    if roblox:
        buttons.append(discord.ui.Button(label="Open Roblox Directly", url=roblox))
    top = ["> You are already spectating this match." if already
           else "> You are now a spectator. The ticket is open to you."]
    top.append("> You can watch and use the join links. Everything else is locked.")
    info = [field("Match", f"{m['name']} #{t['number']:03d}")]
    if entry.get("roblox_name"):
        info.append(field("Roblox", entry["roblox_name"]))
    info.append(field("Spectators Watching", spec_count(t)))
    if roblox:
        how = ["> Tap **Open Roseal** first and pick how to launch Roblox, or use **Open Roblox Directly**."]
        if not roseal:
            how = ["> Tap **Open Roblox Directly** to launch Roblox. Roseal is not available for private server links."]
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
    if changed:
        store.save()
    return changed
