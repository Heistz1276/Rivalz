"""Adds Tryouts to the Rivalz bot. Put next to your bot file and run:  py add_tryouts.py rivalz_supabase.py"""
import shutil
import sys

BLOCK = r'''# ============================================================ Tryouts
TRYOUT_HOST_ROLE_ID = env_int("TRYOUT_HOST_ROLE_ID", 1586266655846178937)
TRYOUT_PING_ROLE_ID = env_int("TRYOUT_PING_ROLE_ID", 1586268837865717840)
TRYOUT_CHANNEL_ID = env_int("TRYOUT_ANNOUNCE_CHANNEL_ID")   # empty = the ongoing-ping channel
TRYOUT_COLOUR = 0x5865F2
TRYOUT_MAX = 20   # participants per tryout (a Discord dropdown holds 25 at most)
TRYOUT_RANKS = tuple(f"{n} {tier}" for n in range(1, 6) for tier in ("High", "Medium", "Low", "Weak"))
_TRYOUT_LOCK = asyncio.Lock()
_TRYOUT_ROLE_LOCK = asyncio.Lock()


def tryout_tickets() -> dict:
    return store.d.setdefault("tryout_tickets", {})


def is_tryout_host(user) -> bool:
    return is_owner(user) or any(r.id == TRYOUT_HOST_ROLE_ID for r in getattr(user, "roles", []))


def can_run_tryout(t, user) -> bool:
    return user.id == t["host"]["discord_id"] or is_staff(user)


async def ensure_rank_roles(guild) -> dict:
    """Creates any missing rank role (1 High ... 5 Weak) and returns {name: role}."""
    async with _TRYOUT_ROLE_LOCK:
        have = {r.name.lower(): r for r in guild.roles}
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


def tryout_view(t):
    host, is_open = t["host"], t["status"] == "open"
    view = discord.ui.LayoutView(timeout=None)
    c = discord.ui.Container(accent_colour=TRYOUT_COLOUR if is_open else GREY)
    c.add_item(discord.ui.TextDisplay(f"## Tryout Ticket #{t['number']:03d}"))
    c.add_item(discord.ui.Separator())
    body = discord.ui.TextDisplay(
        f"**Tryout Host**\n### [{md(host['roblox_display'])}]({profile_url(host)})\n"
        f"[@{md(host['roblox_name'])}]({profile_url(host)}) | <@{host['discord_id']}>")
    if host.get("avatar"):
        c.add_item(discord.ui.Section(body, accessory=discord.ui.Thumbnail(host["avatar"])))
    else:
        c.add_item(body)
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(
        f"### Tryout Info\n> **Duration:** `{t['minutes']} minutes`\n"
        f"> **Status:** `{STATUS_TEXT[t['status']]}`\n> **Server:** `{server_label(t['server'])} set`"))
    lines = [f"### Participants `{len(t['players'])}/{TRYOUT_MAX}`"]
    for p in t["players"]:
        rank = t["results"].get(str(p["discord_id"]))
        lines.append(f"> <@{p['discord_id']}> (`@{esc(p['roblox_name'])}`)" + (f" - **{rank}**" if rank else ""))
    if not t["players"]:
        lines.append("> Waiting for players to join.")
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay("\n".join(lines)))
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
    if is_open:
        buttons = [TryoutButton("server", cid), TryoutButton("prof", cid), TryoutButton("end", cid)]
    else:
        buttons = [TryoutButton("result", cid), TryoutButton("prof", cid), TryoutButton("delete", cid)]
    add_buttons(c, buttons)
    view.add_item(c)
    return view


def tryout_announce_view(t):
    is_open = t["status"] == "open"
    view = discord.ui.LayoutView(timeout=None)
    if is_open:
        view.add_item(discord.ui.TextDisplay(f"<@&{TRYOUT_PING_ROLE_ID}>"))
    c = discord.ui.Container(accent_colour=TRYOUT_COLOUR if is_open else GREY)
    c.add_item(discord.ui.TextDisplay(f"## Tryout #{t['number']:03d} " + ("Is Open" if is_open else "Closed")))
    c.add_item(discord.ui.Separator())
    c.add_item(discord.ui.TextDisplay(
        f"> **Host:** <@{t['host']['discord_id']}>\n> **Duration:** `{t['minutes']} minutes`\n"
        f"> **Started:** <t:{t['created']}:R>"))
    if is_open:
        add_buttons(c, [TryoutButton("join", t["channel_id"])])
    view.add_item(c)
    return view


async def refresh_tryout(t):
    try:
        channel = bot.get_channel(t["channel_id"]) or await bot.fetch_channel(t["channel_id"])
        await channel.get_partial_message(t["message_id"]).edit(view=tryout_view(t), allowed_mentions=NO_PING)
    except discord.HTTPException as exc:
        print(f"Could not refresh the tryout ticket: {exc!r}")


async def create_tryout(guild, host, server, minutes):
    store.d["counters"]["tryout"] = store.d["counters"].get("tryout", 0) + 1
    n = store.d["counters"]["tryout"]
    store.save()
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
            voice_ow[who] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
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
             "host": host, "server": server, "minutes": minutes, "created": int(time.time()), "ended_at": None,
             "status": "open", "players": [], "results": {}, "message_id": None,
             "announce_channel": None, "announce_msg": None}
        msg = await channel.send(view=tryout_view(t))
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

    target = TRYOUT_CHANNEL_ID if TRYOUT_CHANNEL_ID and guild.get_channel(TRYOUT_CHANNEL_ID) \
        else cfg_channel_id(guild.id, "ongoing")
    chan = await get_channel_safe(target) if target else None
    if chan:
        try:
            sent = await chan.send(view=tryout_announce_view(t), allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[discord.Object(id=TRYOUT_PING_ROLE_ID)]))
            t["announce_channel"], t["announce_msg"] = chan.id, sent.id
            store.save()
        except discord.HTTPException as exc:
            print(f"Could not announce the tryout: {exc!r}")
    return channel, t


class TryoutSetupModal(discord.ui.Modal):
    def __init__(self, prof: dict):
        super().__init__(title="Tryout Setup", timeout=600)
        self.username = discord.ui.TextInput(default=prof.get("roblox_name") or None, min_length=3, max_length=20)
        self.server = discord.ui.TextInput(placeholder="Roblox server link", min_length=10, max_length=400)
        self.duration = discord.ui.TextInput(default="30", min_length=1, max_length=4)
        self.add_item(discord.ui.Label(text="Roblox Username", component=self.username))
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
            channel, t = await create_tryout(interaction.guild, host, server, int(raw))
        except Exception as exc:
            print(f"Tryout creation failed: {exc!r}")
            return await notice(interaction, "Ticket Failed", "> Check my Manage Channels and Manage Roles permissions.")
        lines = [f"> Your ticket is ready: {channel.mention}"]
        if not t["announce_msg"]:
            lines.append("> I could not post the announcement. Check the announcement channel.")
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
        channel = interaction.guild.get_channel(cid)
        vc = interaction.guild.get_channel(t["vc_id"]) if t.get("vc_id") else None
        if not channel:
            return await notice(interaction, "Tryout Closed", "> The ticket no longer exists.", accent=GREY)
        try:
            await channel.set_permissions(user, view_channel=True, send_messages=True,
                                          read_message_history=True, attach_files=True)
            if vc:
                await vc.set_permissions(user, view_channel=True, connect=True, speak=True)
        except discord.HTTPException as exc:
            print(f"Could not give tryout access: {exc!r}")
            return await notice(interaction, "Could Not Join", "> Ask staff to check my channel permissions.")
        if not joined:
            t["players"].append(await tryout_player(user.id, roblox_of(user.id)))
            store.save()
    await refresh_tryout(t)
    await interaction.followup.send(view=build_card(
        "Tryout Joined", [f"> The ticket is open to you: {channel.mention}"], accent=GREEN), ephemeral=True)


class TryoutNameModal(discord.ui.Modal):
    def __init__(self, cid: int):
        super().__init__(title="Roblox Username", timeout=600)
        self.cid = cid
        self.username = discord.ui.TextInput(min_length=3, max_length=20)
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
        self.rank = discord.ui.Select(placeholder="Choose their rank",
                                      options=[discord.SelectOption(label=r, value=r) for r in TRYOUT_RANKS])
        self.add_item(discord.ui.Label(text="Participant", component=self.player))
        self.add_item(discord.ui.Label(text="Result", component=self.rank))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        t = tryout_tickets().get(str(self.cid))
        if not t or not can_run_tryout(t, interaction.user):
            return await notice(interaction, "Not Allowed", "> You cannot add results here.")
        uid, rank = int(self.player.values[0]), self.rank.values[0]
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
        store.save()
        await refresh_tryout(t)
        left = sum(1 for p in t["players"] if str(p["discord_id"]) not in t["results"])
        await interaction.followup.send(f"Saved: <@{uid}> is **{rank}**. {left} participant(s) left.",
                                        ephemeral=True, allowed_mentions=NO_PING)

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
        if act == "join":
            if t["status"] != "open":
                return await notice(interaction, "Tryout Closed", "> This tryout has ended.", accent=GREY)
            if not roblox_of(user.id):
                return await interaction.response.send_modal(TryoutNameModal(self.cid))
            await interaction.response.defer(ephemeral=True)
            return await add_tryout_player(interaction, self.cid)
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
            await interaction.response.edit_message(view=tryout_view(t), allowed_mentions=NO_PING)
            if t.get("announce_msg"):
                chan = await get_channel_safe(t["announce_channel"])
                if chan:
                    try:
                        await chan.get_partial_message(t["announce_msg"]).edit(view=tryout_announce_view(t))
                    except discord.HTTPException:
                        pass
            text = ("> Press **Add Result** for each participant." if t["players"]
                    else "> Nobody joined, so there are no results to add.")
            return await interaction.followup.send(view=build_card(
                "Tryout Ended", [f"> <@{t['host']['discord_id']}>", text], accent=GREY,
                buttons=[TryoutButton("result", self.cid)] if t["players"] else None))
        if t["status"] == "open":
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


'''


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "rivalz_supabase.py"
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    if "class TryoutButton" in src:
        sys.exit("Tryouts is already installed.")

    def once(old, new):
        nonlocal src
        if src.count(old) != 1:
            sys.exit(f"Nothing changed. Could not find exactly one match for: {old.strip()[:80]}")
        src = src.replace(old, new)

    start = "# ============================================================ Tryouts draft UI"
    end = "class ModeSelect(discord.ui.Select):"
    if start in src:                       # replace the old draft section
        a, b = src.index(start), src.index(end)
        src = src[:a] + BLOCK + src[b:]
    else:
        once(end, BLOCK + end)

    once('description="Team match: 2v2, 3v3, 5v5 or custom."),\n',
         'description="Team match: 2v2, 3v3, 5v5 or custom."),\n'
         '                discord.SelectOption(label="Tryouts", value="tryout", description="Tryout hosts only."),\n')
    once('        mode = self.values[0]\n        if mode == "squad":',
         '        mode = self.values[0]\n        if mode == "tryout":\n'
         '            await open_tryout_setup(interaction)\n        elif mode == "squad":')
    once('    "**Format** ',
         '    "**Tryouts** `Ranking` A host tests players and gives each one a rank.\\n"\n    "**Format** ')
    once("SquadInviteButton)\n        self.add_view", "SquadInviteButton, TryoutButton)\n        self.add_view")
    once("SquadInviteButton):\n        original", "SquadInviteButton, TryoutButton):\n        original")
    line = '        t = store.d["tickets"].get(str(getattr(channel, "id", 0)))\n'
    once(line, '        if tryout_tickets().pop(str(getattr(channel, "id", 0)), None) is not None:\n'
               '            store.save()\n' + line)

    compile(src, path, "exec")             # never save a file with a syntax error
    shutil.copy2(path, path + ".backup")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src)
    print(f"Tryouts added to {path}. Backup: {path}.backup")


if __name__ == "__main__":
    main()