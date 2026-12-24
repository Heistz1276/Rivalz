"""
Rivalz - FILE 3 of 3 - main.py  (RUN THIS ONE:  py main.py)
The Bot class, leaderboards (images, storage, streaks, names), /authorize + /build, slash commands, /member stats.
See rivalz_core.py for the overview of all three files.
"""
import rivalz_core as _rz_core
import rivalz_play as _rz_play

globals().update({k: v for _m in (_rz_core, _rz_play) for k, v in vars(_m).items() if not k.startswith("__")})


# ============================================================ keep-alive web page (Render needs an open port)
async def start_keepalive():
    """Tiny web page on $PORT. Render's 'No open ports detected' error goes away, and a free pinger
    (cron-job.org -> https://YOUR-SERVICE.onrender.com/health every 5-10 minutes) keeps the free instance awake."""
    from aiohttp import web

    async def alive(_request):
        return web.Response(text="Rivalz is alive")

    app = web.Application()
    app.router.add_get("/", alive)
    app.router.add_get("/health", alive)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
        print(f"Keep-alive page is up on port {os.getenv('PORT', '10000')}")
    except OSError as exc:
        print(f"Could not open the keep-alive port (fine when running on your own PC): {exc!r}")


def late_click(error) -> bool:
    """True for Discord's 'Unknown interaction' (10062): the click reached the bot after Discord's 3 second limit."""
    err = getattr(error, "original", error)
    return isinstance(err, discord.NotFound) and getattr(err, "code", None) == 10062


# ============================================================ bot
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
        await start_keepalive()
        self.session = aiohttp.ClientSession()
        self.roblox = RobloxClient(self.session)
        self.add_dynamic_items(ChallengeButton, TicketButton, ReopenButton, OpenGankButton, LbButton, LbPage, LbSelect, LbJump,
                               SpectateButton, LogSpectatorsButton, RemoveSpectatorButton,
                               SquadLobbyButton, SquadTicketButton, SquadInviteButton)
        await self.tree.sync()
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
        if EPHEMERAL_DISK and not CLOUD_ON:
            print("WARNING: Railway disk is temporary and no Volume / Supabase is set. Every deploy forgets /authorize and /build! "
                  "Add a Railway Volume (mount path /data) or set SUPABASE_URL + SUPABASE_KEY.")
            await tell_owner("WARNING: Rivalz has no permanent storage on Railway, so every update forgets `/authorize` and `/build`. "
                             "Add a **Volume** to the service (mount path `/data`) or set `SUPABASE_URL` and `SUPABASE_KEY`.")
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
        t = store.d["tickets"].get(str(getattr(channel, "id", 0)))
        if t and t.get("ongoing_msg"):  # a ticket removed by hand: take its live card down too
            await clear_ongoing(t)

    async def on_guild_join(self, guild: discord.Guild):
        gcfg(guild.id)
        store.save()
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


# ============================================================ leaderboard storage (its own file, with a backup copy)
class LbStore:
    """Every decided match is a row in the SQLite table `matches` (one row per ticket), apart from the ticket data,
    so ticket clean-ups can never touch it. self.d["matches"] is the in-memory copy; save() writes only what changed."""
    def __init__(self, legacy_json: str):
        self.legacy = legacy_json
        self.d = {"matches": [], "backfilled": False, "adjust": {}}
        self._keys = set()
        for g, m, n, ts, w, l, ws, ls in DB.execute("SELECT g, m, n, ts, w, l, ws, ls FROM matches"):
            self.d["matches"].append({"g": g, "m": m, "n": n, "ts": ts, "w": w, "l": l, "ws": ws, "ls": ls})
            self._keys.add((g, m, n))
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
                    print(f"Leaderboard: imported {len(self.d['matches'])} matches from {cand} into SQLite.")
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
        new = [cur[k] for k in cur if k not in self._keys]
        meta = json.dumps({"backfilled": bool(self.d.get("backfilled")), "reset_id": self.d.get("reset_id"),
                           "adjust": self.d.get("adjust") or {}})
        with DB:  # one transaction: all or nothing
            DB.executemany("DELETE FROM matches WHERE g = ? AND m = ? AND n = ?", gone)
            DB.executemany("INSERT OR REPLACE INTO matches (g, m, n, ts, w, l, ws, ls) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", new)
            DB.execute("INSERT INTO kv (key, value) VALUES ('lb_meta', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                       (meta,))
        self._keys = set(cur)
        try:   # copy to the free cloud database too
            CLOUD.put_matches(new, gone)
            CLOUD.put_top("lb_meta", meta)
        except Exception as exc:
            print(f"Cloud sync error: {exc!r}")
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
        print(f"Leaderboard: {len(lbstore.d['matches'])} matches loaded from {DB_FILE}")
        return
    if not lbstore.d.get("reset_id"):
        lbstore.d["backfilled"] = False
        print(f"Leaderboard: no saved matches in {DB_FILE} (rebuilding from tickets if any).")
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


async def tell_owner(text):
    try:
        owner = await bot.fetch_user(OWNER_ID)
        await owner.send(text)
    except Exception:
        pass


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
        if isinstance(c, discord.CategoryChannel):
            kept.append(f"Category **{c.name}**")
            return c
        c = await guild.create_category(name, overwrites=overwrites, reason="Rivalz /build")
        cats[key] = c.id
        created.append(f"Category **{c.name}**")
        return c

    async def text(key, name, parent, overwrites, topic, move=True):
        c = guild.get_channel(chs[key]) if chs.get(key) else None
        if isinstance(c, discord.TextChannel):
            if move and parent and c.category_id != parent.id:  # e.g. an old LEADERBOARDS category: pull it into the main one
                try:
                    await c.edit(category=parent, sync_permissions=False, reason="Rivalz /build")
                    created.append(f"{c.mention} (moved into **{parent.name}**)")
                    return c
                except discord.HTTPException:
                    pass
            kept.append(c.mention)
            return c
        c = await guild.create_text_channel(name, category=parent, overwrites=overwrites, topic=topic, reason="Rivalz /build")
        chs[key] = c.id
        created.append(c.mention)
        return c

    # Category 1: the 5 base channels
    main = await category("main", "RIVALZ", {})
    await text("panel", "matchmaking", main, read_only, "Start a Duel or Squad Up from here.")
    if not chs.get("squad_lobby") and SQUAD_LOBBY_CHANNEL_ID:
        configured_lobby = guild.get_channel(SQUAD_LOBBY_CHANNEL_ID)
        if isinstance(configured_lobby, discord.TextChannel):
            chs["squad_lobby"] = configured_lobby.id
    await text("squad_lobby", "squad-lobby", main, read_only,
               "Squad Up lobbies and round selections. Use the Join button to fill a team.", move=False)
    await text("results", "results", main, read_only, "Finished match results.")
    await text("log", "match-logs", main, private, "Rivalz ticket logs (staff only).")
    await text("duel_lb", "duel-leaderboard", main, read_only, "Duel leaderboard, ranked by wins.")
    # Ongoing-Ping: the channel that announces live matches + the role that gets pinged for them
    adopt_legacy_extras(guild)  # your original server keeps its existing channel and role
    await text("ongoing", "ongoing-ping", main, read_only, "Live Duels. Join as a spectator to watch.", move=False)
    # Streak announcements (10, 15, 20 ... wins in a row). Your original server keeps its own streaks channel.
    await text("streaks", "streaks", main, read_only, "Win streak announcements: 10, 15, 20 wins in a row and every 5 after.", move=False)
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
        orole = await guild.create_role(name="Ongoing Ping", mentionable=True, reason="Rivalz /build")
        roles["ongoing"] = orole.id
        created.append(f"Role {orole.mention}")
    # Category 2: tickets (every Duel ticket is created in here)
    await category("tickets", "TICKETS", private)
    # An old LEADERBOARDS category from the previous layout is removed once it is empty
    old_lb = guild.get_channel(cats["lb"]) if cats.get("lb") else None
    if isinstance(old_lb, discord.CategoryChannel):
        if not old_lb.channels:
            try:
                await old_lb.delete(reason="Rivalz /build: leaderboards now live in the main category")
                created.append("Removed the empty old LEADERBOARDS category")
            except discord.HTTPException:
                pass
    cats.pop("lb", None)
    store.save()
    return created, kept


# ============================================================ slash commands
def fmt_uptime(seconds: float) -> str:
    seconds = int(seconds)
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m, sec = divmod(r, 60)
    return f"{d}d {h}h {m}m {sec}s" if d else f"{h}h {m}m {sec}s"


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
    try:
        created, kept = await build_guild(guild)
    except discord.HTTPException as exc:
        print(f"Build failed: {exc!r}")
        return await notice(interaction, "Build Failed",
                            f"> Discord refused one of the channels: `{exc.status} / {exc.code}: {exc.text}`\n"
                            "> Check that Rivalz has **Manage Channels**, **Manage Roles**, **View Channel**, **Send Messages**, **Embed Links** and **Attach Files**, then run `/build` again.")
    await post_panel(guild)
    await refresh_leaderboards(guild, repost=True)
    sections = [["> Rivalz is built and running in this server."]]
    if created:
        sections.append(["**Created**"] + [f"> {x}" for x in created])
    if kept:
        sections.append(["**Already there**"] + [f"> {x}" for x in kept])
    await interaction.followup.send(view=build_card("Build Complete", sections, accent=GREEN), ephemeral=True)


DEAUTH_KEEP_LEGACY = True   # your original server's hand-made channels (LEGACY ids) are never deleted by /deauthorize


async def deauthorize_guild(guild) -> list:
    """Deletes everything Rivalz made in this server (tickets, voice channels, the /build channels and categories,
    the Ongoing Ping role), forgets the server's setup and leaves it. Leaderboard scores are NOT touched."""
    cfg = store.d["guilds"].get(str(guild.id)) or {}
    keep = set(LEGACY.values()) if DEAUTH_KEEP_LEGACY else set()
    removed, failed, skipped = 0, 0, 0

    async def kill(obj):
        nonlocal removed, failed, skipped
        if obj is None:
            return
        if obj.id in keep:
            skipped += 1
            return
        try:
            await obj.delete(reason="Rivalz /deauthorize")
            removed += 1
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            failed += 1
            print(f"Deauthorize: could not delete {getattr(obj, 'name', obj)}: {exc!r}")

    # 1) tickets and their voice channels (and the live "ongoing" cards)
    mine = [(cid, t) for cid, t in list(store.d["tickets"].items()) if t.get("guild_id") == guild.id]
    for cid, t in mine:
        try:
            await clear_ongoing(t)
        except Exception:
            pass
        await kill(guild.get_channel(t.get("channel_id") or 0))
        if t.get("vc_id"):
            await kill(guild.get_channel(t["vc_id"]))
    # 2) the channels from /build, then the categories (after their channels are gone)
    for cid in list((cfg.get("ch") or {}).values()):
        await kill(guild.get_channel(cid))
    for cid in list((cfg.get("cat") or {}).values()):
        cat = guild.get_channel(cid)
        if isinstance(cat, discord.CategoryChannel):
            for child in list(cat.channels):      # tickets/voice channels that were created inside the category
                if child.id not in keep:
                    await kill(child)
            await kill(cat)
    # 3) the Ongoing Ping role
    rid = (cfg.get("role") or {}).get("ongoing")
    if rid and rid != LEGACY["ongoing_role"]:
        await kill(guild.get_role(rid))
    elif rid:
        skipped += 1
    # 4) forget this server (leaderboard matches stay: they are global and kept in their own table)
    for cid, _t in mine:
        store.d["tickets"].pop(cid, None)
    for c in store.d["challenges"].values():
        if c.get("guild_id") == guild.id and c.get("status") == "pending":
            c["status"] = "expired"
    store.d["guilds"].pop(str(guild.id), None)
    store.save()
    ENV_AUTH_GUILDS.discard(guild.id)
    sync_auth_backup()
    summary = [f"Removed {removed} channel(s), categories or roles from {guild.name}."]
    if failed:
        summary.append(f"{failed} could not be deleted (check the bot's Manage Channels / Manage Roles permission).")
    if skipped:
        summary.append(f"{skipped} original-server item(s) were kept on purpose.")
    summary.append("Leaderboard scores were not touched.")
    return summary


class DeauthorizeConfirm(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=60)
        self.guild_id = guild_id
        self.used = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_owner(interaction.user):
            await interaction.response.send_message("Owner only.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Remove everything and leave", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.used:
            return
        self.used = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="Removing everything, then leaving...", view=self)
        guild = bot.get_guild(self.guild_id)
        if not guild:
            return
        name = guild.name
        summary = await deauthorize_guild(guild)
        text = "\n".join(f"> {x}" for x in summary) + f"\n> Rivalz is leaving **{name}** now."
        try:
            await interaction.edit_original_response(content=text, view=None)   # fails if this channel was deleted
        except discord.HTTPException:
            pass
        await tell_owner(text)
        try:
            await guild.leave()
        except discord.HTTPException as exc:
            print(f"Deauthorize: could not leave {name}: {exc!r}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.used = True
        await interaction.response.edit_message(content="Cancelled. Nothing was removed.", view=None)


@bot.tree.command(name="deauthorize", description="Owner only: delete every channel Rivalz created in this server, then leave it.")
@app_commands.guild_only()
async def deauthorize(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)
    await interaction.response.send_message(
        "This deletes every channel, category, ticket, voice channel and role Rivalz created in this server, forgets the "
        "server's setup and removes the bot from it. Leaderboard scores are kept. Continue?",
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
    try:
        created, kept = await build_guild(guild)  # only fills what is missing, never deletes channels or roles
    except discord.HTTPException as exc:
        print(f"Update failed: {exc!r}")
        return await notice(interaction, "Update Failed", f"> Discord refused one step: `{exc.status} / {exc.code}: {exc.text}`")
    await post_panel(guild)
    tickets, cards = await refresh_guild_cards(guild)
    try:
        await bot.tree.sync()
        synced = "Slash commands synced."
    except discord.HTTPException as exc:
        print(f"Command sync failed: {exc!r}")
        synced = "Slash commands could not be synced right now (they sync again on restart)."
    sections = [["> Rivalz is up to date in this server. Nothing was removed, all data is kept."],
                [f"> Panel, leaderboards and `{tickets}` ticket card(s) refreshed.",
                 f"> New live cards posted: `{cards}`.", f"> {synced}"]]
    if created:
        sections.append(["**Created**"] + [f"> {x}" for x in created])
    await interaction.followup.send(view=build_card("Update Complete", sections, accent=GREEN), ephemeral=True)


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

    def __init__(self, asker_id: int, user, current: str = "overall"):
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
    view = StatsView(interaction.user.id, target)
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
    view = StatsView(message.author.id, target)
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


def _link_modules():
    """Give all 3 files one shared set of names (so any file can call any function from the others)."""
    mods = (_rz_core, _rz_play, sys.modules[__name__])
    merged = {}
    for m in mods:
        merged.update({k: v for k, v in vars(m).items() if not k.startswith("__")})
    for m in mods:
        vars(m).update(merged)


_link_modules()


def _harden_buttons():
    """Buttons clicked while the bot was busy / waking up used to dump a long error. Now they are ignored quietly,
    and any other button error gets the normal 'Something went wrong' reply."""
    for cls in (ChallengeButton, TicketButton, ReopenButton, OpenGankButton, LbButton, LbPage, LbSelect, LbJump,
                SpectateButton, LogSpectatorsButton, RemoveSpectatorButton, SquadLobbyButton, SquadTicketButton,
                SquadInviteButton):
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
        raise SystemExit("Set DISCORD_TOKEN (in .env or your host's Variables) first.")
    if CLOUD_ON:  # a redeploy stops the bot with SIGTERM: copy the last changes to the cloud first
        import signal

        def _flush_and_stop(signum, frame):
            try:
                CLOUD.flush_now()
            finally:
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)
        try:
            signal.signal(signal.SIGTERM, _flush_and_stop)
        except (ValueError, OSError, AttributeError):
            pass
    try:
        bot.run(TOKEN)
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            "Turn on MESSAGE CONTENT INTENT in the Discord Developer Portal (your app > Bot > Privileged Gateway "
            "Intents), save, then restart the bot.")
