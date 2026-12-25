

# ============================================================ SQUAD ADD-ON (paste at the very END of rivalz_play.py)
# Everything below replaces the older versions above. Nothing above needs to be changed or deleted.
SQUAD_MAX = 5                                      # up to 5 players in a team
SQUAD_LOBBY_CHANNEL_ID = 1585510108585267221       # lobby cards go here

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


def render_squad_banner(left: dict, right: dict) -> bytes:
    """Team vs team screen, up to 5 players a side. Each row: Discord picture + Roblox avatar."""
    from PIL import Image, ImageDraw, ImageFilter
    W, H, TOP, GAP = 1600, 900, 140, 12
    n = max(len(left["players"]), len(right["players"]), 1)
    row = (H - TOP - 16 - GAP * (n - 1)) // n
    colours = {"A": ((4, 40, 140), (40, 175, 255)), "B": ((120, 4, 12), (255, 140, 10))}
    split = [(836, 0), (792, .13), (842, .19), (772, .31), (834, .38), (764, .52), (812, .57),
             (748, .70), (826, .73), (766, .86), (820, .88), (778, 1)]
    edge = [(x, int(y * H)) for x, y in split]

    def backdrop(letter):
        dark, light = colours[letter]
        glow = Image.new("L", (W, H), 0)
        ImageDraw.Draw(glow).ellipse((450, 150, 1150, 750), fill=240)
        glow = glow.filter(ImageFilter.GaussianBlur(130))
        base = Image.composite(Image.new("RGB", (W, H), light), Image.new("RGB", (W, H), dark), glow)
        rays = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        rd = ImageDraw.Draw(rays)
        for x in range(-H, W, 90):
            rd.polygon([(x, H), (x + 30, H), (x + H + 30, 0), (x + H, 0)], fill=(255, 255, 255, 14))
        grain = Image.effect_noise((W // 3, H // 3), 60).resize((W, H)).convert("RGB")
        base = Image.blend(base, grain, 0.06).convert("RGBA")
        base.alpha_composite(rays)
        return base

    img = backdrop(right["letter"])
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).polygon([(0, 0)] + edge + [(0, H)], fill=255)
    img.paste(backdrop(left["letter"]), (0, 0), mask)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(glow).line(edge, fill=(255, 255, 255, 190), width=46, joint="curve")
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(18)))
    d = ImageDraw.Draw(img)
    d.line(edge, fill=(255, 255, 255, 255), width=18, joint="curve")

    RW, TIP = 720, 34                                   # row width and the pointed inner end
    for side, team in enumerate((left, right)):
        light = colours[team["letter"]][1]
        won = team["title"] == "WINNERS"
        rim = (255, 205, 50) if won else light
        x0 = W - 16 - RW if side else 16

        def fx(x):
            return W - x if side else x

        d.polygon([(fx(40), 30), (fx(530), 30), (fx(505), 112), (fx(65), 112)], fill=(9, 12, 28, 255))
        d.line([(fx(65), 112), (fx(505), 112)], fill=rim + (255,), width=5)
        font, text = _fit_text(d, team["title"], "bold", 46, 400, min_size=20)
        d.text((fx(285), 70), text, font=font, fill=(255, 215, 80, 255) if won else (255, 255, 255, 255), anchor="mm")
        d.polygon([(fx(540), 12), (fx(700), 12), (fx(728), 122), (fx(568), 122)], fill=rim + (255,))
        d.text((fx(634), 66), team["letter"], font=lb_font("bold", 86), fill=(255, 255, 255, 255),
               stroke_width=3, stroke_fill=(9, 12, 28, 255), anchor="mm")

        for i, p in enumerate(team["players"]):
            y = TOP + i * (row + GAP)
            shape = [(0, 0), (RW - TIP, 0), (RW, row // 2), (RW - TIP, row), (0, row)]
            if side:
                shape = [(RW - x, v) for x, v in shape]
            half = RW // 2
            card = Image.new("RGBA", (RW, row), (0, 0, 0, 255))
            dpic = squad_cover(p["dpic"], half, row, light, p["name"])
            rpic = squad_cover(p["rpic"], RW - half, row, light, p["rname"])
            card.paste(dpic, (RW - half if side else 0, 0))        # Discord on the outside
            card.paste(rpic, (0 if side else half, 0))             # Roblox towards the centre
            shade = Image.new("RGBA", (RW, row), (0, 0, 0, 0))
            sd = ImageDraw.Draw(shade)
            band = min(56, row // 2)
            for k in range(band):
                sd.line((0, row - band + k, RW, row - band + k), fill=(5, 8, 22, int(235 * (k / band) ** .7)))
            card.alpha_composite(shade)
            cd = ImageDraw.Draw(card)
            cd.line([(half + 12, 0), (half - 12, row)], fill=(255, 255, 255, 255), width=5)
            for value, cx in ((p["name"], half // 2), (p["rname"], half + (RW - half) // 2)):
                cx = RW - cx if side else cx
                font, text = _fit_text(cd, value, "bold", 30, half - 60, min_size=16)
                cd.text((cx, row - 24), text, font=font, fill=(255, 255, 255, 255),
                        stroke_width=2, stroke_fill=(5, 8, 22, 255), anchor="mm")
            if i == 0:
                tx = RW - 126 if side else 10
                cd.rounded_rectangle((tx, 10, tx + 116, 38), radius=8, fill=(255, 200, 40, 255))
                cd.text((tx + 58, 24), "CAPTAIN", font=lb_font("bold", 17), fill=(30, 22, 0, 255), anchor="mm")
            cut = Image.new("L", (RW, row), 0)
            ImageDraw.Draw(cut).polygon(shape, fill=255)
            d.polygon([(x0 + x + 6, y + v + 8) for x, v in shape], fill=(3, 5, 16, 255))   # drop shadow
            img.paste(card, (x0, y), cut)
            d = ImageDraw.Draw(img)
            d.line([(x0 + x, y + v) for x, v in shape + shape[:1]], fill=rim + (255,), width=5, joint="curve")

    cx, cy = W // 2, H // 2 + 50
    d.ellipse((cx - 62, cy - 62, cx + 62, cy + 62), fill=(9, 12, 28, 255), outline=(255, 255, 255, 255), width=6)
    d.text((cx, cy), "VS", font=lb_font("bold", 58), fill=(255, 190, 40, 255), anchor="mm")
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()

async def squad_banner_file(st, order=(0, 1), winner=None):
    """The team screen as a discord.File. order = which team goes left / right."""
    caps = st.get("captains") or [None, None]
    teams = [sorted(team, key=lambda p, c=caps[i]: p["discord_id"] != c)[:5] for i, team in enumerate(st["teams"])]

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
    return discord.File(io.BytesIO(jpg), filename="squad_banner.jpg")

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

async def squad_vs_file(guild, captains):
    """The Teams Announced card uses the same team screen as the ticket."""
    st = next((s for s in reversed(list(squad_tickets().values())) if s.get("captains") == captains), None)
    file = await squad_banner_file(st) if st else None
    return file, (file.filename if file else None)

_old_squad_card = render_squad_card


def render_squad_card(size, rounds, cap_name, cap_avatar=None, cap_roblox=None) -> bytes:
    """Setup card: the drawn people are covered by your Discord picture and Roblox avatar."""
    from PIL import Image, ImageDraw
    img = Image.open(io.BytesIO(_old_squad_card(size, rounds, cap_name))).convert("RGBA")
    d = ImageDraw.Draw(img)
    x, top, w, tp = 40, 112, 330, 150
    img.paste(squad_cover(cap_avatar, w // 2, tp, (28, 140, 255), cap_name), (x, top))
    img.paste(squad_cover(cap_roblox, w - w // 2, tp, (20, 90, 200), cap_name), (x + w // 2, top))
    d.line([(x + w // 2 + 8, top), (x + w // 2 - 8, top + tp)], fill=(255, 255, 255, 255), width=4)
    for label, px in (("DISCORD", x + w // 4), ("ROBLOX", x + 3 * w // 4)):
        d.text((px, top + tp - 14), label, font=lb_font("bold", 16), fill=(255, 255, 255, 255),
               stroke_width=3, stroke_fill=(5, 8, 22, 255), anchor="mm")
    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()

async def squad_setup_payload(state: dict):
    if "cap_avatar" not in state:
        state["cap_avatar"] = (await discord_profile(state["owner_id"]))[1]
        state["cap_roblox"] = await roblox_headshot((state.get("prof") or {}).get("roblox_id"))
    png = await asyncio.to_thread(render_squad_card, state["size"], state["rounds"], state["cap_name"],
                                  state["cap_avatar"], state["cap_roblox"])
    state["n"] += 1
    name = f"squad_{state['n']}.png"
    return SquadSetupView(state, name), discord.File(io.BytesIO(png), filename=name)

async def _squad_number_submit(self, interaction: discord.Interaction):
    raw = self.value.value.strip()
    if not raw.isdigit() or not (self.lo <= int(raw) <= self.hi):
        return await notice(interaction, "Invalid Number", f"> Enter a whole number from `{self.lo}` to `{self.hi}`.")
    self.state[self.kind] = int(raw)
    await squad_edit(interaction, self.state)


SquadNumberModal.on_submit = _squad_number_submit

# ---------- squad result card: the winning team always stands on top
async def post_squad_result(st):
    s0, s1 = st["scores"]
    winner = None if s0 is None or s1 is None or s0 == s1 else (0 if s0 > s1 else 1)
    order = (1, 0) if winner == 1 else (0, 1)
    try:
        banner = await squad_banner_file(st, order, winner)
    except Exception as exc:
        print(f"Could not draw the squad result banner: {exc!r}")
        banner = None
    try:
        await send_cfg(st["guild_id"], "results", squad_result_view(st, order, winner, bool(banner)), file=banner)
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
    await post_squad_result(st)
    await squad_log(st, "Ended")


SQUAD_HANDLERS["end"] = sqh_end

_PANEL_ON = []

async def squad_expiry():
    """Called every minute: closes lobbies that never filled, or got stuck 'starting' because of a restart."""
    if not _PANEL_ON:            # keeps the panel buttons working after a restart
        _PANEL_ON.append(True)
        bot.add_view(PanelView())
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
