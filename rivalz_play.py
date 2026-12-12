"""
Rivalz - FILE 2 of 3 - rivalz_play.py
"Rivalz <command>" text commands, ticket buttons (join / scores / end), settings + help + main panel, Squad Up.
Names from rivalz_core.py are pulled in below; main.py links everything together before the bot starts.
"""
import rivalz_core as _rz_core

globals().update({k: v for k, v in vars(_rz_core).items() if not k.startswith("__")})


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
    """Same as /update, for 'R update'. Never removes anything."""
    perms = guild.me.guild_permissions
    if not (perms.manage_channels and perms.manage_roles):
        return ["Rivalz needs Manage Channels and Manage Roles first."]
    created, kept = await build_guild(guild)
    await post_panel(guild)
    tickets, cards = await refresh_guild_cards(guild)
    try:
        await bot.tree.sync()
    except discord.HTTPException:
        pass
    return [f"Updated: panel and leaderboards reposted, {tickets} ticket card(s) refreshed, {cards} new live card(s), "
            f"{len(created)} channel(s) created."]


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
        return CLOUD.status_text()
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
            "This deletes every channel, category, ticket, voice channel and role Rivalz created in this server, then I leave. "
            "Leaderboard scores are kept. Press the button to confirm.", view=DeauthorizeConfirm(g.id))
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


# ---------- join (manual server link -> Roseal -> Roblox)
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
    roseal, roblox = server_urls(srv)
    if not roblox:
        return await notice(interaction, "No Server Link",
                            "> This ticket has no server link (it was opened before links were added). "
                            "Ask the challenger to send their server link in this channel.", accent=GREY)
    host = t["p"][0]
    buttons = []
    if roseal:
        buttons.append(discord.ui.Button(label="Open Roseal", url=roseal))
    buttons.append(discord.ui.Button(label="Open Roblox Directly", url=roblox))
    lines = [f"> Server link from **{md(host['roblox_name'])}**."]
    if roseal:
        lines += ["> Tap **Open Roseal**. Roseal opens first and lets you pick how to launch Roblox.",
                  "> If Roseal does not open, use **Open Roblox Directly**."]
    else:
        lines += ["> Tap **Open Roblox Directly** to launch Roblox.",
                  "> Roseal is not available for private server links."]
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
    ["> **Settings** is optional. Fake challenges or scores lead to a blacklist."],
]

PANEL_INTRO = "> Challenge a rival to a **Duel** or team up with **Squad Up**. Private ticket, voice channel and tracked scores."
PANEL_MODES = (
    "**Duel** `Competitive` A match with a winner and a loser.\n"
    "**Squad Up** `Team` 2v2, 3v3, 5v5 or custom. Pick the teams yourself or let the bot split a lobby fairly.\n"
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


class ModeSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            custom_id="rv:mode",
            placeholder="Select a mode...",
            options=[
                discord.SelectOption(label="Duel", value="duel", description="Competitive match against a rival you pick."),
                discord.SelectOption(label="Squad Up", value="squad", description="Team match: 2v2, 3v3, 5v5 or custom."),
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        if not await guard(interaction):
            return
        mode = self.values[0]
        if mode == "squad":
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
SQUAD_MIN, SQUAD_MAX = 2, 10          # players per team (custom size)
SQUAD_TEAMS = ("Team A", "Team B")
SQUAD_PICK = {"manual": "Manual selection", "random": "Random matchmaking"}
# Squad lobby cards are posted here (in the server that owns this channel). Other servers use the channel Squad Up was started in.
SQUAD_LOBBY_CHANNEL_ID = env_int("SQUAD_LOBBY_CHANNEL_ID", 1571580816595623976)
_SQUAD_LOCK = None


def squad_lock():
    global _SQUAD_LOCK
    if _SQUAD_LOCK is None:
        _SQUAD_LOCK = asyncio.Lock()
    return _SQUAD_LOCK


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
    colour = {"open": SQUAD_COLOUR, "starting": SQUAD_COLOUR, "started": GREEN}.get(status, GREY)
    c = discord.ui.Container(accent_colour=colour)
    c.add_item(discord.ui.TextDisplay(f"## Squad Up | {squad_format(size)}"))
    c.add_item(discord.ui.Separator())
    info = (f"> **Format:** `{squad_format(size)}` ({size} players per team)\n"
            f"> **Teams:** `{SQUAD_PICK[L['pick']]}`\n"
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
        vs_file, vs_name = await squad_vs_file(guild, captains)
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


async def create_squad_ticket(guild: discord.Guild, L, teams, captains=None):
    store.d["counters"]["squad"] = store.d["counters"].get("squad", 0) + 1
    n = store.d["counters"]["squad"]
    store.save()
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
            voice_ow[mem] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
        if staff_role:
            voice_ow[staff_role] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
        vc = await guild.create_voice_channel(vc_name, category=category, overwrites=voice_ow, reason="Rivalz squad voice channel")
    except discord.HTTPException as exc:
        print(f"Could not create the squad voice channel (give the bot Connect and Speak): {exc!r}")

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


async def squad_log(st, what: str):
    try:
        await send_cfg(st["guild_id"], "log", build_card(
            f"Squad #{st['number']:03d} {what}",
            [[field("Format", squad_format(st["size"])), field("Teams", SQUAD_PICK[st["pick"]]),
              field("Rounds", rounds_text(st["rounds"])),
              f"**Result:** `{esc(squad_result_text(st))}`" if what != "Opened" else f"**Opened:** <t:{st['created']}:F>"],
             [f"-# Ticket: <#{st['channel_id']}>"]],
            accent=SQUAD_COLOUR,
            buttons=[discord.ui.Button(label="More Info", url=f"https://discord.com/channels/{st['guild_id']}/{st['channel_id']}")]))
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
    status = st["status"]
    view = discord.ui.LayoutView(timeout=None)
    if ping:
        view.add_item(discord.ui.TextDisplay(" ".join(f"<@{p['discord_id']}>" for team in st["teams"] for p in team)))
    c = discord.ui.Container(accent_colour=SQUAD_COLOUR if status == "open" else GREY)
    c.add_item(discord.ui.TextDisplay(f"## Squad Ticket #{st['number']:03d} | {squad_format(st['size'])}"))
    if st.get("banner"):   # squad_banner.jpg, attached when the ticket was opened
        gallery = discord.ui.MediaGallery()
        gallery.add_item(media="attachment://squad_banner.jpg")
        c.add_item(gallery)
    caps = st.get("captains")
    c.add_item(discord.ui.Separator())
    blocks = []
    for i, team in enumerate(st["teams"]):
        ordered = sorted(team, key=lambda p, i=i: not (caps and p["discord_id"] == caps[i]))   # captain at the top
        lines = [f"### {SQUAD_TEAMS[i]}"]
        for p in ordered:
            tag = " **(Captain)**" if caps and p["discord_id"] == caps[i] else ""
            lines.append(f"> <@{p['discord_id']}> - [{md(p['roblox_name'])}]({profile_url(p)}){tag}")
        blocks.append("\n".join(lines))
    c.add_item(discord.ui.TextDisplay("\n\n".join(blocks)))

    info = ("### Match Info\n"
            f"> **Mode:** `Squad {squad_format(st['size'])}`\n"
            f"> **Teams:** `{SQUAD_PICK[st['pick']]}`\n"
            f"> **Rounds:** `{rounds_text(st['rounds'])}`\n"
            f"> **Status:** `{STATUS_TEXT.get(status, status.title())}`\n")
    if status == "open":
        info += f"> **Live Timer:** <t:{int(st['created'])}:R>\n> **Opened:** <t:{int(st['created'])}:t>"
    else:
        info += f"> **Duration:** `{fmt_duration((st.get('ended_at') or time.time()) - st['created'])}`"
    if st.get("server"):
        info += f"\n> **Server:** `{server_label(st['server'])} set`"
    if st.get("vc_id"):
        info += f"\n> **Voice:** <#{st['vc_id']}>"
    c.add_item(discord.ui.Separator())
    vcu = f"https://discord.com/channels/{st['guild_id']}/{st['vc_id']}" if st.get("vc_id") else None
    if vcu:   # Join VC sits on the right of Match Info
        c.add_item(discord.ui.Section(discord.ui.TextDisplay(info), accessory=discord.ui.Button(label="Join VC", url=vcu)))
    else:
        c.add_item(discord.ui.TextDisplay(info))
    c.add_item(discord.ui.TextDisplay(f"### Scoreboard\n> {squad_scoreboard(st)}"))
    if status != "open":
        c.add_item(discord.ui.Separator())
        c.add_item(discord.ui.TextDisplay(f"### Result\n> `{esc(squad_result_text(st))}`"))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(f"-# Squad opened by <@{st['host']}> | {SQUAD_PICK[st['pick']]} | {STATUS_TEXT.get(status, status.title())}"))

    if status == "open":   # Add Score: Team A, Add Score: Team B, Join, Profiles, End
        buttons = [SquadTicketButton("s0"), SquadTicketButton("s1"), SquadTicketButton("join"),
                   SquadTicketButton("prof"), SquadTicketButton("end")]
    else:
        buttons = [SquadTicketButton("prof"), SquadTicketButton("delete")]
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


def render_squad_banner(cap_a: dict, cap_b: dict) -> bytes:
    """Blue | red VS banner with both captains' Roblox pictures and 'Captain A' / 'Captain B' under them."""
    from PIL import Image, ImageDraw
    W, H = VS_SIZE
    path = find_vs_image()
    drawn = not path
    if path:                                   # your own vs.jpg / vs.png keeps working
        base = Image.open(path).convert("RGB")
        h = round(base.width * H / W)
        top = max(0, min(base.height - h, (base.height - h) // 2))
        base = base.crop((0, top, base.width, top + h)) if h <= base.height else base
        base = base.resize((W, H), Image.LANCZOS)
    else:
        base = Image.new("RGB", (W, H), (186, 30, 26))
        ImageDraw.Draw(base).polygon([(0, 0), (int(W * 0.56), 0), (int(W * 0.44), H), (0, H)], fill=(28, 86, 198))
    base = base.convert("RGBA")
    if drawn:
        ImageDraw.Draw(base).text((W // 2, H // 2 - 12), "VS", font=lb_font("bold", 130), fill=(255, 255, 255, 255),
                                  stroke_width=9, stroke_fill=(22, 24, 38, 255), anchor="mm")
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shade)
    for y in range(H - 84, H):                 # a soft dark strip so the captain labels are easy to read
        sd.line((0, y, W, y), fill=(0, 0, 0, int(150 * (y - (H - 84)) / 84)))
    base.alpha_composite(shade)
    d, cy = 168, H // 2 - 22
    draw = ImageDraw.Draw(base)
    for cap, cx, label in ((cap_a, 175, "Captain A"), (cap_b, W - 175, "Captain B")):
        pic = _vs_circle(cap.get("avatar"), d) or _letter_circle(cap.get("initial") or "?", d)
        base.alpha_composite(pic, (cx - pic.width // 2, cy - pic.height // 2))
        draw.text((cx, H - 30), label, font=lb_font("bold", 26), fill=(255, 255, 255, 255), anchor="mm")
    out = io.BytesIO()
    base.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


async def squad_banner_file(st):
    """The ticket banner as a discord.File (or None when the match has no captains)."""
    caps = st.get("captains")
    if not caps:
        return None
    people = []
    for i, uid in enumerate(caps[:2]):
        people.append(next((p for p in st["teams"][i] if p["discord_id"] == uid), None) or {})
    ids = [int(p["roblox_id"]) for p in people if p.get("roblox_id")]
    urls = await bot.roblox.avatars(ids) if ids else {}
    infos = []
    for p in people:
        url = urls.get(int(p["roblox_id"])) if p.get("roblox_id") else None
        data = await download_bytes(url, 5_000_000) if url else None
        infos.append({"avatar": data, "initial": (p.get("roblox_display") or p.get("roblox_name") or "?")[:1]})
    jpg = await asyncio.to_thread(render_squad_banner, infos[0], infos[1])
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
    roseal, roblox = server_urls(srv)
    if not roblox:
        return await notice(interaction, "No Server Link", "> This ticket has no server link.", accent=GREY)
    host = next((p for team in st["teams"] for p in team if p["discord_id"] == st["host"]), None)
    buttons = []
    if roseal:
        buttons.append(discord.ui.Button(label="Open Roseal", url=roseal))
    buttons.append(discord.ui.Button(label="Open Roblox Directly", url=roblox))
    who = f" from **{md(host['roblox_name'])}**" if host else ""
    lines = [f"> Server link{who}."]
    if roseal:
        lines += ["> Tap **Open Roseal**. Roseal opens first and lets you pick how to launch Roblox.",
                  "> If Roseal does not open, use **Open Roblox Directly**."]
    else:
        lines += ["> Tap **Open Roblox Directly** to launch Roblox.", "> Roseal is not available for private server links."]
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
    await squad_log(st, "Ended")


async def sqh_delete(interaction, st):
    if not squad_can_act(st, interaction.user):
        return await notice(interaction, "Not Allowed", "> Only the players in this match or staff can delete this ticket.")
    if st["status"] != "ended":
        return await notice(interaction, "Not Ready", "> The match is not finished yet.")
    await interaction.response.send_message(view=build_card(
        "Ticket Deleting", ["> This ticket and its voice channel will be removed in `5` seconds."], accent=GREY))
    guild = interaction.guild
    squad_tickets().pop(str(st["channel_id"]), None)
    store.save()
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
    """Called every minute: lobbies that did not fill up in time are closed."""
    try:
        now = time.time()
        for L in list(squad_lobbies().values()):
            if L["status"] == "open" and L["expires"] <= now:
                L["status"] = "expired"
                store.save()
                await refresh_lobby(L)
        for lid, L in list(squad_lobbies().items()):     # keep the table small: closed lobbies are dropped after a day
            if L["status"] in ("cancelled", "expired", "started") and now - L["created"] > 86400:
                squad_lobbies().pop(lid, None)
        store.save()
    except Exception as exc:
        print(f"Squad expiry error: {exc!r}")


# ---------- setup screen: a game-mode style card picker (panel -> Squad Up)
# One private screen: captain profile + basic details, a card image (Manual / Random / your format), then the team size
# and "first to" dropdowns (like Duel) and the two mode buttons. The last form only asks for the username,
# the players (manual) or friends (random) and the server link.
def render_squad_card(size, rounds, cap_name) -> bytes:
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
    for k, dx in enumerate((-112, -56)):
        person(cx + dx, cy + 26, 52, (14, 30, 70, 255))
    for k, dx in enumerate((56, 112)):
        person(cx + dx, cy + 26, 52, (10, 70, 90, 255))
    d.text((cx, cy - 6), "VS", font=lb_font("bold", 24), fill=(255, 255, 255, 255), anchor="mm")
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


async def squad_setup_payload(state: dict):
    png = await asyncio.to_thread(render_squad_card, state["size"], state["rounds"], state["cap_name"])
    state["n"] += 1
    name = f"squad_{state['n']}.png"
    return SquadSetupView(state, name), discord.File(io.BytesIO(png), filename=name)


async def squad_edit(interaction: discord.Interaction, state: dict):
    view, file = await squad_setup_payload(state)
    await interaction.response.edit_message(view=view, attachments=[file])


class SquadSizeSelect(discord.ui.Select):
    def __init__(self, state):
        size = state["size"]
        options = [discord.SelectOption(label=f"{n}v{n}", value=str(n), description=f"{n} players per team.", default=size == n)
                   for n in (2, 3, 5)]
        custom = size is not None and size not in (2, 3, 5)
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
        await interaction.response.defer(ephemeral=True)
        self.state[self.kind] = int(raw)
        view, file = await squad_setup_payload(self.state)
        try:
            await self.state["origin"].edit_original_response(view=view, attachments=[file])
            await interaction.delete_original_response()
        except (discord.HTTPException, AttributeError):
            await interaction.followup.send(view=view, file=file, ephemeral=True)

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

        self.server = discord.ui.TextInput(placeholder="Roseal / Roblox server link", min_length=10, max_length=400)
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

        cfg = {"size": self.size, "pick": self.pick, "server": server, "assigned": assigned, "invited": invited}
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
    chan = interaction.channel      # the lobby channel when it belongs to this server, otherwise where Squad Up was started
    if SQUAD_LOBBY_CHANNEL_ID:
        try:
            cand = bot.get_channel(SQUAD_LOBBY_CHANNEL_ID) or await bot.fetch_channel(SQUAD_LOBBY_CHANNEL_ID)
            if getattr(getattr(cand, "guild", None), "id", None) == interaction.guild_id:
                chan = cand
        except discord.HTTPException:
            pass
    lid = uuid.uuid4().hex[:8]
    L = {
        "id": lid, "guild_id": interaction.guild_id, "channel_id": chan.id, "message_id": None,
        "host": host.id, "size": cfg["size"], "pick": cfg["pick"], "rounds": rounds, "server": cfg["server"],
        "assigned": cfg.get("assigned"), "invited": cfg.get("invited") or [], "captain_b": None,
        "players": [{"discord_id": host.id, **prof}], "status": "open",
        "created": time.time(), "expires": time.time() + EXPIRY_MINUTES * 60,
    }
    manual = L["pick"] == "manual"
    pings = [] if manual else (cfg.get("invited") or [])          # manual rivals are invited in their DMs
    if manual:
        pings = [u for u in L["assigned"][0] if u != host.id]     # teammates are pinged in the lobby channel
    top = ("Squad Up: " + " ".join(f"<@{u}>" for u in pings) + " press **Join** to play.") if pings else None
    try:
        msg = await chan.send(view=lobby_view(L, top_text=top))
    except discord.HTTPException as exc:
        print(f"Could not post the squad lobby: {exc!r}")
        return await notice(interaction, "Request Failed", "> I could not post the lobby there. Check my Send Messages permission in the lobby channel.")
    L["message_id"] = msg.id
    squad_lobbies()[lid] = L
    store.save()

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
