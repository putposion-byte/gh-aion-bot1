"""Discord-бот: панель с выбором услуги и приватные тикеты.

Все тексты, услуги, цены и баннер лежат в config.json.
Токен берётся из переменной окружения DISCORD_TOKEN или из файла .env.
"""

import asyncio
import contextvars
import io
import json
import os
import re
import time
from pathlib import Path

import discord
from discord import app_commands, ui

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DATA_PATH = BASE_DIR / "data" / "users.json"

# ---------------------------------------------------------------- config / data

_config_cache = {"mtime": None, "data": None}


_guild_ctx = contextvars.ContextVar("guild_id", default=None)


def use_guild(guild_id: int | None):
    """Задаёт сервер, для которого cfg() вернёт настройки (основной или из раздела "servers")."""
    _guild_ctx.set(guild_id)


def base_cfg() -> dict:
    """Читает config.json заново, если файл изменился (перезапуск не нужен)."""
    mtime = CONFIG_PATH.stat().st_mtime
    if _config_cache["mtime"] != mtime:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            _config_cache["data"] = json.load(f)
        _config_cache["mtime"] = mtime
    return _config_cache["data"]


def cfg() -> dict:
    """Настройки текущего сервера: основные + переопределения из "servers"."""
    c = base_cfg()
    override = c.get("servers", {}).get(str(_guild_ctx.get()))
    if not override:
        return c
    merged = {**c, **override}
    merged["panel"] = {**c["panel"], **override.get("panel", {})}
    return merged


def all_guild_ids() -> list[int]:
    c = base_cfg()
    return [g for g in [c.get("guild_id")] + [int(k) for k in c.get("servers", {})] if g]


def load_users() -> dict:
    if DATA_PATH.exists():
        with open(DATA_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_user(user_id: int, **fields):
    users = load_users()
    users.setdefault(str(user_id), {}).update(fields)
    DATA_PATH.parent.mkdir(exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(users, f, ensure_ascii=False, indent=2)


def load_token() -> str:
    token = os.getenv("DISCORD_TOKEN")
    env_file = BASE_DIR / ".env"
    if not token and env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("DISCORD_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not token:
        raise SystemExit("No token: create a .env file with the line DISCORD_TOKEN=... (see README)")
    return token


def accent() -> discord.Colour:
    return discord.Colour(int(cfg().get("accent_color", "#5865F2").lstrip("#"), 16))


def get_service(service_id: str) -> dict | None:
    return next((s for s in cfg()["services"] if s["id"] == service_id), None)


def get_payment(method_id: str) -> dict | None:
    return next((m for m in cfg()["payment_methods"] if m["id"] == method_id), None)


def is_staff(member: discord.Member) -> bool:
    # персонал: роль staff_role_id и роли из ping_role_ids (CEO, Manager)
    staff_ids = {cfg().get("staff_role_id"), *cfg().get("ping_role_ids", [])}
    return member.guild_permissions.administrator or any(r.id in staff_ids for r in member.roles)


# ---------------------------------------------------------------- panel

def build_panel() -> tuple[ui.LayoutView, discord.File | None]:
    """Собирает панель в стиле Components V2 из config.json."""
    c = cfg()
    p = c["panel"]
    view = ui.LayoutView(timeout=None)
    box = ui.Container(accent_colour=accent())
    file = None

    banner = p.get("banner", "")
    if banner:
        if banner.startswith("http"):
            box.add_item(ui.MediaGallery(discord.MediaGalleryItem(banner)))
        elif (BASE_DIR / banner).exists():
            # Локальная картинка рядом с bot.py, например banner.png
            file = discord.File(BASE_DIR / banner, filename="banner" + Path(banner).suffix)
            box.add_item(ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{file.filename}")))

    box.add_item(ui.TextDisplay(f"## {p['title']}\n{p['subtitle']}"))
    box.add_item(ui.Separator())

    for sec in p["sections"]:
        btn = sec.get("button")
        if not btn:
            box.add_item(ui.TextDisplay(sec["text"]))
            continue
        if btn["type"] == "link":
            accessory = ui.Button(label=btn["label"], emoji=btn.get("emoji"), url=btn["url"])
        elif btn["type"] == "payments":
            accessory = ui.Button(label=btn["label"], emoji=btn.get("emoji"), custom_id="panel:payments")
        else:
            accessory = ui.Button(label=btn["label"], emoji=btn.get("emoji"), custom_id=f"panel:info:{btn['id']}")
        box.add_item(ui.Section(sec["text"], accessory=accessory))

    box.add_item(ui.Separator())
    box.add_item(ui.TextDisplay(f"## {p['services_title']}"))

    # Кнопки услуг, по 5 в ряд (ограничение Discord)
    services = c["services"]
    for i in range(0, len(services), 5):
        row = ui.ActionRow()
        for s in services[i:i + 5]:
            row.add_item(ui.Button(label=s["name"], emoji=s.get("emoji"), custom_id=f"panel:svc:{s['id']}"))
        box.add_item(row)

    box.add_item(ui.Separator())
    box.add_item(ui.ActionRow(
        ui.Button(label=p["fast_button_label"], emoji="⚡", style=discord.ButtonStyle.success, custom_id="panel:order:fast"),
        ui.Button(label=p["bulk_button_label"], emoji="📦", custom_id="panel:order:bulk"),
    ))
    if p.get("footer"):
        box.add_item(ui.TextDisplay(f"-# {p['footer']}"))

    view.add_item(box)
    return view, file


# ---------------------------------------------------------------- order flow

MODE_NAMES = {"fast": "Quick Order", "bulk": "Bulk Order", "quote": "Custom quote"}


async def vanish(message_or_interaction, delay: float):
    """Удаляет эфемерное сообщение (followup или исходный ответ) через delay секунд."""
    async def _later():
        await asyncio.sleep(delay)
        try:
            if isinstance(message_or_interaction, discord.Interaction):
                await message_or_interaction.delete_original_response()
            else:
                await message_or_interaction.delete()
        except discord.HTTPException:
            pass
    asyncio.get_running_loop().create_task(_later())


class OrderFlowView(ui.View):
    """Заказ только кликами: услуга → вариант (если есть в config) → способ оплаты → тикет."""

    def __init__(self, service: dict, mode: str):
        super().__init__(timeout=300)
        self.service = service
        self.mode = mode
        self.option = None
        self.build()

    def needs_option(self) -> bool:
        return bool(self.service.get("options", {}).get("choices")) and self.option is None

    def build(self):
        self.clear_items()
        if self.needs_option():
            opts = self.service["options"]
            select = ui.Select(placeholder=opts.get("title", "Choose an option"), options=[
                discord.SelectOption(label=o["label"][:100], value=str(i), description=(o.get("price") or None))
                for i, o in enumerate(opts["choices"][:25])
            ])
            select.callback = self.option_picked
        else:
            select = ui.Select(placeholder="Choose a payment method", options=[
                discord.SelectOption(label=m["name"], value=m["id"], emoji=m.get("emoji"))
                for m in cfg()["payment_methods"]
            ])
            select.callback = self.payment_picked
        self.select = select
        self.add_item(select)

    def text(self) -> str:
        s = self.service
        lines = [f"## {s.get('emoji', '')} {s['name']}"]
        if s.get("description"):
            lines.append(s["description"])
        if self.option:
            lines.append(f"**Selected:** {self.option['label']}")
        price = (self.option or {}).get("price") or s.get("price")
        if price:
            lines.append(f"**Price:** {price}")
        step = s.get("options", {}).get("title", "Choose an option") if self.needs_option() else "Choose a payment method"
        lines.append(f"-# {step} below.")
        return "\n".join(lines)

    async def option_picked(self, interaction: discord.Interaction):
        use_guild(interaction.guild_id)
        self.option = self.service["options"]["choices"][int(self.select.values[0])]
        self.build()
        await interaction.response.edit_message(content=self.text(), view=self)

    async def payment_picked(self, interaction: discord.Interaction):
        use_guild(interaction.guild_id)
        method = get_payment(self.select.values[0])
        await interaction.response.edit_message(content="⏳ Creating your ticket…", view=None)
        await create_ticket(interaction, self.service, self.mode, self.option, method)
        await vanish(interaction, 0)


class ServicePickView(ui.View):
    """Выбор услуги для «Quick Order» / «Bulk Order»."""

    def __init__(self, mode: str):
        super().__init__(timeout=300)
        self.mode = mode
        select = ui.Select(placeholder="Choose a service", options=[
            discord.SelectOption(label=s["name"], value=s["id"], emoji=s.get("emoji"),
                                 description=s.get("price", "")[:100] or None)
            for s in cfg()["services"]
        ])
        select.callback = self.picked
        self.select = select
        self.add_item(select)

    async def picked(self, interaction: discord.Interaction):
        use_guild(interaction.guild_id)
        flow = OrderFlowView(get_service(self.select.values[0]), self.mode)
        await interaction.response.edit_message(content=flow.text(), view=flow)


# ---------------------------------------------------------------- tickets

def ticket_owner_id(channel: discord.abc.GuildChannel) -> int | None:
    m = re.match(r"ticket:(\d+)", getattr(channel, "topic", None) or "")
    return int(m.group(1)) if m else None


async def get_category(guild: discord.Guild) -> discord.CategoryChannel:
    cat = guild.get_channel(cfg().get("ticket_category_id") or 0)
    if isinstance(cat, discord.CategoryChannel):
        return cat
    # Если категория не указана в конфиге, ищем/создаём «Тикеты»
    cat = discord.utils.get(guild.categories, name="Tickets")
    if cat is None:
        cat = await guild.create_category("Tickets", overwrites={
            guild.default_role: discord.PermissionOverwrite(view_channel=False)})
    return cat


def slug(text: str) -> str:
    text = re.sub(r"[^\w-]+", "-", text.lower(), flags=re.UNICODE).strip("-")
    return text[:30] or "user"


async def create_ticket(interaction: discord.Interaction, service: dict, mode: str,
                        option: dict | None, method: dict | None):
    c = cfg()
    guild = interaction.guild
    user = interaction.user
    category = await get_category(guild)

    open_tickets = [ch for ch in category.text_channels if ticket_owner_id(ch) == user.id]
    if len(open_tickets) >= c.get("max_open_tickets_per_user", 1):
        msg = await interaction.followup.send(
            "You already have an open ticket. Close it to open a new one.",
            view=ui.View().add_item(ui.Button(label="Go to ticket", emoji="🎫", url=open_tickets[0].jump_url)),
            ephemeral=True, wait=True)
        await vanish(msg, 15)
        return

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True,
                                          read_message_history=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True,
                                              read_message_history=True),
    }
    staff_role = guild.get_role(c.get("staff_role_id") or 0)
    # Роли, которые пингуются при новом тикете (например CEO и Manager), тоже должны его видеть
    ping_roles = [r for r in (guild.get_role(i) for i in c.get("ping_role_ids", [])) if r]
    for role in [staff_role, *ping_roles]:
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                           attach_files=True, read_message_history=True)

    channel = await guild.create_text_channel(
        name=f"{'wow' if mode == 'quote' or 'wow_details' in service else c.get('ticket_name_prefix', 'ticket')}-{slug(user.name)}",
        category=category,
        overwrites=overwrites,
        topic=f"ticket:{user.id}:{service['id']}:{mode}",
        reason=f"Ticket from {user}",
    )

    payment = f"{method.get('emoji', '')} {method['name']}" if method else "—"
    price = (option or {}).get("price") or service.get("price", "—")

    staff_ping = staff_role.mention if staff_role else ""
    lines = [
        f"## {service.get('emoji', '')} {service['name']} · {MODE_NAMES[mode]}",
        f"Customer: {user.mention} {staff_ping}",
        f"**Selected:** {option['label']}" if option else "",
        f"**Price:** {price}",
        service.get("wow_details") or (f"**Payment:** {payment}" if mode != "quote" else
                                       "Tell us your realm, faction, level and what you need."),
    ]
    lines = [line for line in lines if line]
    lines.append("-# A manager will reply soon. When your order is done, press «Order completed».")

    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(
        ui.TextDisplay("\n".join(lines)),
        ui.Separator(),
        ui.ActionRow(
            ui.Button(label="Claim", emoji="🙋", style=discord.ButtonStyle.primary, custom_id="ticket:claim"),
            ui.Button(label="Order completed", emoji="✅", style=discord.ButtonStyle.success, custom_id="ticket:done"),
            ui.Button(label="Close", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="ticket:close"),
        ),
        accent_colour=accent(),
    ))
    await channel.send(view=view, allowed_mentions=discord.AllowedMentions(users=True, roles=True))
    if ping_roles:
        await channel.send(f"🔔 New order! {' '.join(r.mention for r in ping_roles)}",
                           allowed_mentions=discord.AllowedMentions(roles=True))
    msg = await interaction.followup.send(
        "Ticket created.",
        view=ui.View().add_item(ui.Button(label="Go to ticket", emoji="🎫", url=channel.jump_url)),
        ephemeral=True, wait=True)
    await vanish(msg, 15)
    await log(guild, f"🟢 {user.mention} opened ticket {channel.mention} ({service['name']}, {MODE_NAMES[mode]})")


async def log(guild: discord.Guild, text: str, file: discord.File | None = None):
    channel = guild.get_channel(cfg().get("log_channel_id") or 0)
    if channel:
        await channel.send(text, file=file, allowed_mentions=discord.AllowedMentions.none())


class CloseConfirmView(ui.View):
    def __init__(self):
        super().__init__(timeout=60)

    @ui.button(label="Yes, close", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: ui.Button):
        use_guild(interaction.guild_id)
        await interaction.response.edit_message(content="Closing ticket…", view=None)
        await close_ticket(interaction.channel, interaction.user)


async def close_ticket(channel: discord.TextChannel, closer: discord.abc.User, note: str = ""):
    transcript = None
    if cfg().get("save_transcripts"):
        rows = []
        async for m in channel.history(limit=None, oldest_first=True):
            when = m.created_at.strftime("%Y-%m-%d %H:%M")
            body = m.content or ("[panel]" if m.components else "")
            files = " ".join(a.url for a in m.attachments)
            rows.append(f"[{when}] {m.author}: {body} {files}".rstrip())
        transcript = discord.File(io.BytesIO("\n".join(rows).encode("utf-8")), filename=f"{channel.name}.txt")

    owner = ticket_owner_id(channel)
    await log(channel.guild, f"🔴 {closer.mention} closed ticket `{channel.name}`"
                             + (f" (customer <@{owner}>)" if owner else "") + note, transcript)
    await channel.delete(reason=f"Ticket closed by {closer}")


# ---------------------------------------------------------------- permanent panel

PANEL_STATE_PATH = BASE_DIR / "data" / "panel.json"
AUTO_CLOSE_SECONDS = 24 * 60 * 60  # сколько завершённый тикет висит у персонала


def grouped_play_mode_prices(choices: list[dict]) -> str | None:
    """Summarize only when every option has both modes at the same prices."""
    modes = ("Self-play", "Pilot")
    prices: dict[str, set[str]] = {mode: set() for mode in modes}
    seen: dict[str, set[str]] = {}
    for option in choices:
        name, sep, suffix = option["label"].rpartition(" (")
        mode = suffix.removesuffix(")")
        price = option.get("price")
        if not (name and sep and suffix.endswith(")") and mode in prices and price):
            return None
        available = seen.setdefault(name, set())
        if mode in available:
            return None
        available.add(mode)
        prices[mode].add(price)
    if not seen or any(len(available) != len(modes) for available in seen.values()):
        return None
    if any(len(prices[mode]) != 1 for mode in modes):
        return None
    return " · ".join(f"{mode}: **{next(iter(prices[mode]))}**" for mode in modes)


def play_mode_rows(choices):
    rows = {}
    requirements = {}
    for option in choices:
        name, _, mode = option["label"].rpartition(" (")
        rows.setdefault(name, {})[mode.rstrip(")")] = option["price"].removesuffix(" per run")
        if option.get("min_cp"):
            requirements[name] = option["min_cp"]
    shared = all(set(modes) == {"Pilot", "Self-play"} and len(set(modes.values())) == 1
                 for modes in rows.values())
    lines = ["🎮 **Self-Play & Pilot — Same Price**"] if shared else ["Prices per run"]
    for name, modes in rows.items():
        if shared:
            lines.append(f"🔹 {name} — **{modes['Pilot']}** / run")
        else:
            cp = f" · {requirements[name]}" if name in requirements else ""
            rates = "  |  ".join(f"{mode} **{price}**" for mode, price in modes.items())
            icon = {"Easy": "🟢", "Normal": "🟡", "Hard": "🔴"}.get(name, "🔹")
            lines.append(f"{icon} **{name}**{cp}\n{rates}")
    return ("\n" if shared else "\n\n").join(lines)


def build_prices_embed() -> discord.Embed:
    """Прайс из config.json: услуги и их варианты с ценами."""
    embed = discord.Embed(title="💰 Price list", colour=accent())
    wide, columns, short = [], [], []  # (name, value, inline)
    for s in cfg()["services"]:
        title = f"{s.get('emoji', '')} {s['name']}"
        choices = s.get("options", {}).get("choices", [])
        price = "\n".join(f"**{line}**" for line in s.get("price", "on request").split("\n"))
        group_label = s.get("price_list_group_label")
        grouped = grouped_play_mode_prices(choices) if group_label else None
        if s.get("hide_from_price_list"):
            continue
        if s.get("price_layout") == "by_mode":
            wide.append((title, play_mode_rows(choices), False))
        elif grouped:
            wide.append((title, f"{group_label}: {grouped}", False))
        elif any(o.get("price") for o in choices) and not any(o.get("column") for o in choices):
            # свои цены у вариантов, без колонок — компактный список «Stage 1 · 4$»
            wide.append((title, "\n".join(f"{o['label']} · **{o.get('price') or s.get('price', 'on request')}**"
                                          for o in choices), False))
        elif any(o.get("price") for o in choices):
            # варианты с одинаковой ценой — одна колонка на цену, колонки стоят рядом
            # колонка задаётся полем "column" у варианта, иначе — по цене
            groups: dict[object, list[dict]] = {}
            for o in choices:
                groups.setdefault(o.get("column") or o.get("price") or s.get("price"), []).append(o)
            def column(opts):
                return "\n\n".join(
                    f"{o['label']}\n**{o.get('price') or s.get('price', 'on request')}**"
                    for o in opts
                )
            cols = [(title if i == 0 else "​", column(opts), True) for i, opts in enumerate(groups.values())]
            cols += [("​", "​", True)] * (-len(cols) % 3)  # добиваем ряд до 3 колонок
            columns += cols
        elif choices:
            # у вариантов нет своих цен: показываем их списком и общую цену услуги один раз
            wide.append((title, " • ".join(o["label"] for o in choices) + "\n" + price, False))
        elif price.count("\n") == 0 and len(price) <= 40:
            short.append((title, price, True))  # короткие услуги — по 3 в ряд
        else:
            wide.append((title, price, False))
    for name, value, inline in wide + columns + short:
        embed.add_field(name=name, value=value, inline=inline)
    for name, note in cfg().get("price_list_notes", {}).items():
        embed.add_field(name=name, value=f"**{note}**", inline=False)
    embed.set_footer(text="Prices are updated automatically · Order in 🛒・open-ticket")
    return embed


async def sync_prices(client: discord.Client):
    """Держит прайс в prices_channel_id и обновляет его при изменении цен."""
    channel = client.get_channel(cfg().get("prices_channel_id") or 0)
    if channel is None:
        return
    state_path = BASE_DIR / "data" / "prices.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    embed = build_prices_embed()
    if state.get("channel_id") == channel.id and state.get("message_id"):
        try:
            msg = await channel.fetch_message(state["message_id"])
            await msg.edit(embed=embed)
            return
        except discord.NotFound:
            pass
    msg = await channel.send(embed=embed)
    state_path.parent.mkdir(exist_ok=True)
    state_path.write_text(json.dumps({"channel_id": channel.id, "message_id": msg.id}), encoding="utf-8")


async def sync_panel(client: discord.Client):
    """Отправляет панель в panel_channel_id или редактирует уже отправленную."""
    channel = client.get_channel(cfg().get("panel_channel_id") or 0)
    if channel is None:
        return
    # у основного сервера файл panel.json, у остальных panel_<id>.json
    gid = _guild_ctx.get()
    state_path = PANEL_STATE_PATH if gid in (None, base_cfg().get("guild_id")) else \
        PANEL_STATE_PATH.with_name(f"panel_{gid}.json")
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    view, file = build_panel()
    if state.get("channel_id") == channel.id and state.get("message_id"):
        try:
            msg = await channel.fetch_message(state["message_id"])
            await msg.edit(view=view, attachments=[file] if file else [])
            return
        except discord.NotFound:
            pass
    msg = await channel.send(view=view, **({"file": file} if file else {}))
    state_path.parent.mkdir(exist_ok=True)
    state_path.write_text(json.dumps({"channel_id": channel.id, "message_id": msg.id}), encoding="utf-8")


# ---------------------------------------------------------------- bot

# Game selection for the main GH server only.
GH = 1102499892259192875
AION_ROLE = 1561085138144723027
GAMES = {"aion": "AION 2", "wow": "WoW: Forever"}
GAME_REASON = "Gear Haven game selection"
game_lock = asyncio.Lock()
game_roles = {}
game_channels = {}


def game_buttons():
    view = ui.View(timeout=None)
    for key, emoji, style in (("aion", "⚔️", discord.ButtonStyle.primary),
                              ("wow", "🛡️", discord.ButtonStyle.success)):
        view.add_item(ui.Button(label=GAMES[key], emoji=emoji, style=style,
                                custom_id=f"games:{key}"))
    return view


def safe_game_role(role):
    if not role or not role.is_assignable() or role.is_default():
        return False
    p = role.permissions
    return not any(getattr(p, flag, False) for flag in (
        "administrator", "manage_guild", "manage_roles", "manage_channels",
        "manage_messages", "manage_webhooks", "kick_members", "ban_members",
        "moderate_members", "view_audit_log", "manage_threads", "mention_everyone",
        "manage_nicknames", "manage_events", "manage_expressions"))


async def select_game(i, key):
    await i.response.defer(ephemeral=True, thinking=True)
    guild = i.guild
    try:
        async with game_lock:
            role = guild.get_role(game_roles.get(key, 0))
            if not safe_game_role(role) or role.name != GAMES[key]:
                await i.followup.send("Game selection is unavailable. Please contact a manager.", ephemeral=True)
                return
            member = await guild.fetch_member(i.user.id)
            if role in member.roles:
                await member.remove_roles(role, reason="Member opted out of " + role.name)
                result = f"Removed **{role.name}**. Click again to restore it."
            else:
                await member.add_roles(role, reason="Member selected " + role.name)
                result = f"Added **{role.name}**."
                if key in game_channels:
                    result += f" Open <#{game_channels[key]}>."
        await i.followup.send(result, ephemeral=True)
    except discord.HTTPException as exc:
        print(f"Game role error: {exc}", flush=True)
        await i.followup.send("Could not update your role. Please contact a manager.", ephemeral=True)


def game_access(guild, role=None):
    read = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
    access = {guild.default_role: discord.PermissionOverwrite(
        view_channel=role is None, send_messages=False, read_message_history=True,
        create_public_threads=False, create_private_threads=False, send_messages_in_threads=False)}
    if role:
        access[role] = read
    for rid in set(base_cfg()["ping_role_ids"] + [base_cfg()["staff_role_id"]]):
        staff = guild.get_role(rid)
        if staff:
            access[staff] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                         read_message_history=True)
    access[guild.me] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                   read_message_history=True, embed_links=True,
                                                   manage_channels=True, manage_roles=True)
    return access


async def game_channel(guild, name, role=None, category=None):
    marker = f"Gear Haven • {name}"
    ch = discord.utils.get(guild.text_channels, topic=marker)
    if ch is None:
        options = {"position": 0} if category is None else {}
        ch = await guild.create_text_channel(name, topic=marker, category=category,
                                             overwrites=game_access(guild, role),
                                             reason=GAME_REASON, **options)
    if not role and not ch.permissions_for(guild.default_role).view_channel:
        raise RuntimeError("Game selector must be public")
    return ch


async def panel_once(ch, title, body, view, colour):
    async for msg in ch.history(limit=50):
        if msg.author.id == ch.guild.me.id and msg.embeds and msg.embeds[0].title == title:
            return
    await ch.send(embed=discord.Embed(title=title, description=body, colour=colour), view=view)


async def game_category(guild, key, role):
    cat = discord.utils.get(guild.categories, name=GAMES[key])
    if cat is None:
        cat = await guild.create_category(GAMES[key], overwrites=game_access(guild, role),
                                          reason=GAME_REASON)
    return cat


async def ensure_community(guild):
    global join_status
    if "COMMUNITY" in guild.features:
        return True
    if not guild.me.guild_permissions.administrator:
        join_status = "Community выключен. Discord требует Administrator для активации."
        print(join_status, flush=True)
        return False
    rules = next((ch for ch in guild.text_channels
                  if re.sub(r"[^a-zа-яё]", "", ch.name.casefold()) in
                  ("rules", "serverrules", "правила", "правиласервера", "guidelines")
                  and ch.permissions_for(guild.default_role).view_channel
                  and ch.permissions_for(guild.default_role).read_message_history
                  and not ticket_owner_id(ch)), None)
    if not rules:
        rules = await guild.create_text_channel("rules", topic="Community rules • https://discord.com/guidelines",
                                                overwrites=game_access(guild), reason=GAME_REASON)
    updates = next((ch for ch in guild.text_channels
                    if ch.topic == "Gear Haven • Discord staff updates"
                    and not ch.permissions_for(guild.default_role).view_channel), None)
    if not updates:
        access = game_access(guild)
        access[guild.default_role].view_channel = False
        updates = await guild.create_text_channel("discord-staff-updates",
                    topic="Gear Haven • Discord staff updates", overwrites=access, reason=GAME_REASON)
    level = guild.verification_level if guild.verification_level.value >= 1 else discord.VerificationLevel.low
    updated = await guild.edit(community=True, rules_channel=rules, public_updates_channel=updates,
                               verification_level=level, explicit_content_filter=discord.ContentFilter.all_members,
                               reason="Enable Gear Haven Community for game selection")
    if "COMMUNITY" not in updated.features:
        join_status = "Discord не подтвердил включение Community."
        return False
    return True


GAME_CAPTIONS = {"AION 2": "Dungeon & Raid Boosts", "WoW: Forever": "Leveling & Dungeon Boosts"}
GAME_QUESTION = "Which games are you interested in?"
join_status = "Подключение к серверу…"
shop_status = "Проверка игровых разделов ещё не началась."
setup_lock = asyncio.Lock()
native_ready = False


async def configure_join(client, guild, prices, orders):
    global join_status, native_ready
    from discord.http import Route

    def status(message):
        global join_status
        join_status = message
        print(f"GH onboarding: {message}", flush=True)

    perms = guild.me.guild_permissions
    if not perms.manage_guild or not perms.manage_roles:
        status("Боту нужны права Manage Server и Manage Roles.")
        return

    async def request(method="GET", **kwargs):
        route = Route(method, "/guilds/{guild_id}/onboarding", guild_id=guild.id)
        return await client.http.request(route, **kwargs)

    groups = {"aion": [base_cfg()["prices_channel_id"], base_cfg()["panel_channel_id"]],
              "wow": [prices.id, orders.id]}
    expected = {GAMES[k]: str(game_roles[k]) for k in groups}

    def active(data):
        for p in data.get("prompts", []):
            if (data.get("enabled") and p.get("title") == GAME_QUESTION
                    and ((p.get("required") and p.get("in_onboarding")) or time.time() < GAME_REQUIRED_AT)
                    and not p.get("single_select") and p.get("type") == 0
                    and len(p["options"]) == 2
                    and all(any(o["title"] == GAMES[k] and o["role_ids"] == [expected[GAMES[k]]]
                                and set(map(str, groups[k])) <= set(o["channel_ids"])
                                for o in p["options"]) for k in groups)):
                return True
        return False

    current = await request()
    native_ready = active(current)
    if not native_ready:
        prompts = current.get("prompts", [])
        if any(p["title"] == GAME_QUESTION or any(
                set(o.get("role_ids", [])) & set(expected.values()) for o in p["options"])
                for p in prompts):
            status("Уже есть другой вопрос с этими ролями. Он сохранён без изменений.")
            return
        defaults = list(current.get("default_channel_ids", []))
        writable = 0
        for ch in guild.text_channels:
            access = ch.permissions_for(guild.default_role)
            if (not access.view_channel or ticket_owner_id(ch)
                    or ch.id == game_channels.get("selector")
                    or ch.id in groups["aion"] + groups["wow"]
                    or ch.name.endswith("-archive")):
                continue
            if access.send_messages:
                writable += 1
            if str(ch.id) not in defaults and not current.get("enabled") and (len(defaults) < 7 or (access.send_messages and writable <= 5)):
                defaults.append(str(ch.id))
        # Discord expects flat emoji fields on write. Preserve all original questions.
        for p in prompts:
            for option in p["options"]:
                emoji = option.pop("emoji", None)
                if emoji:
                    option.update(emoji_id=emoji.get("id"), emoji_name=emoji.get("name"),
                                  emoji_animated=bool(emoji.get("animated")))
        question = dict(id="0", type=0, title=GAME_QUESTION, required=True,
                        in_onboarding=True, single_select=False, options=[])
        for num, key in enumerate(groups, 1):
            question["options"].append(dict(
                id=str(num), title=GAMES[key], role_ids=[expected[GAMES[key]]],
                channel_ids=list(map(str, groups[key])), emoji_id=None,
                emoji_name="⚔️" if key == "aion" else "🛡️", emoji_animated=False,
                description=GAME_CAPTIONS[GAMES[key]]))
        payload = dict(prompts=[question, *prompts], enabled=True,
                       default_channel_ids=defaults,
                       mode=current.get("mode", 0) if current.get("enabled") else 1)
        try:
            await request("PUT", json=payload, reason="Gear Haven game selection before joining")
        except discord.HTTPException as exc:
            status(f"Discord отклонил настройку ({exc.status}, {exc.code}). "
                   f"Общих каналов для переписки: {writable}. {exc.text[:700]}")
            return
        native_ready = active(await request())
    if not native_ready:
        status("Discord не подтвердил обязательный выбор двух игр при входе.")
        return
    status("Discord подтвердил обязательный выбор при входе. Можно выбрать одну игру или обе.")
    selector = guild.get_channel(game_channels.get("selector", 0))
    if selector:
        try:
            async for msg in selector.history(limit=50):
                if (msg.author.id == client.user.id and msg.embeds
                        and msg.embeds[0].title == GAME_QUESTION and msg.components):
                    await msg.edit(embed=discord.Embed(title=GAME_QUESTION, colour=0x5865F2,
                        description="To change your games, open **Channels & Roles** at the top of the server. "
                                    "You can select AION 2, WoW: Forever, or both."), view=None)
        except discord.HTTPException as exc:
            print(f"Old selector update failed: {exc}", flush=True)


async def setup_join(client, guild):
    global join_status
    try:
        join_status = "Community включён. Проверка игровых каналов."
        prices = discord.utils.get(guild.text_channels, topic="Gear Haven • wow-prices")
        orders = discord.utils.get(guild.text_channels, topic="Gear Haven • wow-orders")
        if not prices or not orders or not all(
                safe_game_role(guild.get_role(game_roles.get(k, 0))) for k in GAMES):
            join_status = "Community включён. Не найдены игровые роли или каналы WoW."
            return
        await configure_join(client, guild, prices, orders)
    except discord.HTTPException as exc:
        join_status = f"Discord {exc.status} / {exc.code}: {exc.text[:700]}"
    except Exception as exc:
        join_status = f"Ошибка настройки: {type(exc).__name__}: {str(exc)[:300]}"
    finally:
        print(join_status, flush=True)


async def prepare_community(guild):
    global join_status
    join_status = "Проверяю Community и служебные каналы…"
    try:
        ready = await ensure_community(guild)
        if ready:
            join_status = "Community включён. Подготовка вопроса при входе…"
        return ready
    except discord.HTTPException as exc:
        join_status = f"Community: Discord {exc.status} / {exc.code} — {exc.text[:500]}"
    except Exception as exc:
        join_status = f"Community: {type(exc).__name__} — {str(exc)[:250]}"
    return False


async def prepare_shop(guild):
    global shop_status
    for attempt in range(3):
        shop_status = f"Проверка игровых разделов, попытка {attempt + 1}."
        try:
            await setup_games(guild)
            shop_status = "Разделы проверены. WoW — 5 услуг, Quick Order и Bulk Order."
            return True
        except Exception as exc:
            shop_status = f"Игровые разделы: {type(exc).__name__} — {str(exc)[:320]}"
            print(shop_status, flush=True)
            if isinstance(exc, (RuntimeError, discord.Forbidden, discord.NotFound)) or attempt == 2:
                return False
            await asyncio.sleep(3 * (attempt + 1))


# Native game cards use guild emoji IDs. Never replace the question or its options.
LOGO_SOURCES = {
    "AION 2": ("gh_aion2_square", (
        "https://is1-ssl.mzstatic.com/image/thumb/Purple221/v4/0c/4b/05/0c4b054b-f674-77a7-17bb-dc0d75e406cd/AppIcon-0-0-1x_U007emarketing-0-8-0-85-220.png/0x0ss-85.jpg",
        "https://is1-ssl.mzstatic.com/image/thumb/Purple221/v4/0c/4b/05/0c4b054b-f674-77a7-17bb-dc0d75e406cd/AppIcon-0-0-1x_U007emarketing-0-8-0-85-220.png/128x128bb.jpg")),
    "WoW: Forever": ("gh_wow_w", (
        "https://cdn.raiderio.net/images/events/team-logos/game_wow_default.png",)),
}
logo_status = "Логотипы — идёт проверка."


async def logo_bytes(session, title):
    import aiohttp
    for source in LOGO_SOURCES[title][1]:
        params = {"url": source, "w": "128", "h": "128", "fit": "cover", "trim": "6", "output": "png"}
        for url, query in (("https://wsrv.nl/", params), (source, None)):
            try:
                async with session.get(url, params=query, allow_redirects=False) as response:
                    if response.status != 200:
                        continue
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        data.extend(chunk)
                        if len(data) > 256 * 1024:
                            break
                    if len(data) <= 256 * 1024 and data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                        return bytes(data)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
    raise RuntimeError(f"Не удалось загрузить изображение {title}.")


async def sync_logos(client, guild):
    import aiohttp
    from discord.http import Route
    global logo_status

    async def onboarding(method="GET", **kwargs):
        return await client.http.request(Route(method, "/guilds/{guild_id}/onboarding",
                                               guild_id=guild.id), **kwargs)

    def cards(data):
        matches = [p for p in data.get("prompts", []) if p.get("title") == GAME_QUESTION
                   and len(p["options"]) == 2
                   and {o["title"] for o in p["options"]} == set(LOGO_SOURCES)]
        if len(matches) != 1:
            raise RuntimeError("Не найден однозначный вопрос выбора игр.")
        return matches[0]["options"]

    def attached(data):
        return {o["title"]: str((o.get("emoji") or {}).get("id") or o.get("emoji_id"))
                for o in cards(data)}

    try:
        logo_status = "Логотипы — загрузка."
        original = await onboarding()
        cards(original)
        existing = await guild.fetch_emojis()
        icons = {}
        for title, (name, _) in LOGO_SOURCES.items():
            found = [e for e in existing if e.name == name and not e.managed and e.available and not e.roles]
            if len(found) > 1:
                raise RuntimeError(f"Несколько эмодзи с именем {name}.")
            if found:
                icons[title] = found[0]
        missing = [title for title in LOGO_SOURCES if title not in icons]
        if missing:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
                files = await asyncio.gather(*(logo_bytes(session, t) for t in missing))
            for title, data in zip(missing, files):
                icons[title] = await guild.create_custom_emoji(name=LOGO_SOURCES[title][0], image=data,
                                                               reason="Gear Haven game selection logos")
        wanted = {t: str(e.id) for t, e in icons.items()}
        latest = await onboarding()
        def matches(data):
            return attached(data) == wanted and all(
                o.get("description") == GAME_CAPTIONS[o["title"]] for o in cards(data))

        if not matches(latest):
            if latest["prompts"] != original["prompts"]:
                raise RuntimeError("Вопросы изменились во время загрузки, повторите проверку.")
            targets = cards(latest)
            for prompt in latest["prompts"]:
                for option in prompt["options"]:
                    emoji = option.pop("emoji", None)
                    if any(option is target for target in targets):
                        option["description"] = GAME_CAPTIONS[option["title"]]
                        icon = icons[option["title"]]
                        option.update(emoji_id=str(icon.id), emoji_name=icon.name, emoji_animated=False)
                    elif emoji:
                        option.update(emoji_id=emoji.get("id"), emoji_name=emoji.get("name"),
                                      emoji_animated=bool(emoji.get("animated")))
            await onboarding("PUT", json={"prompts": latest["prompts"]},
                             reason="Update game card captions and preserve game logos")
            if not matches(await onboarding()):
                raise RuntimeError("Discord не подтвердил логотипы и подписи.")
        logo_status = "Логотипы и подписи подтверждены Discord — " + " ".join(str(e) for e in icons.values())
    except discord.HTTPException as exc:
        logo_status = f"Логотипы — Discord {exc.status}/{exc.code}: {exc.text[:380]}"
    except Exception as exc:
        logo_status = f"Логотипы — {str(exc)[:240]}"
    print(logo_status, flush=True)


# A fixed UTC deadline prevents reconnects from restarting the one-hour window.
GAME_REQUIRED_AT = 1798453188
game_window_status = "Проверка обязательности выбора игры…"


async def set_game_required(client, required):
    from discord.http import Route

    async def read():
        data = await client.http.request(Route("GET", "/guilds/{guild_id}/onboarding", guild_id=GH))
        matches = [p for p in data["prompts"] if p["title"] == GAME_QUESTION
                   and len(p["options"]) == 2
                   and {o["title"] for o in p["options"]} == set(GAMES.values())
                   and any(str(AION_ROLE) in o["role_ids"] for o in p["options"])]
        if not data["enabled"] or len(matches) != 1:
            raise RuntimeError("Не найден активный вопрос выбора игр.")
        return data["prompts"], matches[0]

    prompts, target = await read()
    if required and time.time() > GAME_REQUIRED_AT + 86400 and target["in_onboarding"]:
        return
    if target["required"] == required and target["in_onboarding"] == required:
        return
    target["in_onboarding"] = required
    target["required"] = required
    for p in prompts:
        for option in p["options"]:
            emoji = option.pop("emoji", None)
            if emoji:
                option.update(emoji_id=emoji.get("id"), emoji_name=emoji.get("name"),
                              emoji_animated=bool(emoji.get("animated")))
    if not required and time.time() >= GAME_REQUIRED_AT:
        return
    await client.http.request(Route("PUT", "/guilds/{guild_id}/onboarding", guild_id=GH),
                              json={"prompts": prompts}, reason="GH temporary game choice window")
    _, check = await read()
    if check["id"] != target["id"] or check["required"] != required or check["in_onboarding"] != required:
        raise RuntimeError("Discord не подтвердил изменение.")


async def game_window(client):
    global game_window_status, join_status, native_ready
    while True:
        try:
            async with setup_lock:
                required = time.time() >= GAME_REQUIRED_AT
                await set_game_required(client, required)
                native_ready = True
                game_window_status = ("Выбор игры снова обязателен." if required else
                                      f"Выбор игры скрыт при входе до <t:{GAME_REQUIRED_AT}:T>.")
                join_status = game_window_status
                print(game_window_status, flush=True)
            if required:
                return
            await asyncio.sleep(max(0, GAME_REQUIRED_AT - time.time()))
        except Exception as exc:
            game_window_status = f"Выбор игры — {str(exc)[:280]}"
            print(game_window_status, flush=True)
            await asyncio.sleep(min(60, max(1, GAME_REQUIRED_AT - time.time())) if not required else 60)


async def initialize_gh(client, guild):
    global join_status
    if guild is None or setup_lock.locked():
        return
    async with setup_lock:
        community, shop = await asyncio.gather(prepare_community(guild), prepare_shop(guild))
        if community and shop:
            await setup_join(client, guild)
        elif community:
            join_status = "Community включён. Ошибка проверки разделов."
        if community:
            await sync_logos(client, guild)


WOW_SERVICES = {
    "raid": ("⚔️", "Raid", "Which raid, difficulty and how many runs?"),
    "level": ("📈", "Boost Leveling", "What are your current and target levels?"),
    "gold": ("💰", "Gold", "How much gold do you need?"),
    "kits": ("🧰", "Profession Kits", "Which profession and skill range do you need?"),
    "honor": ("🏅", "Honor Farming", "How much Honor do you want to earn?"),
}
wow_order_lock = asyncio.Lock()


def wow_panel():
    view = ui.LayoutView(timeout=None)
    box = ui.Container(accent_colour=0xE5AD45)
    box.add_item(ui.TextDisplay(
        "## Gear Haven • WoW: Forever\n"
        "Raid boosts, leveling, gold, profession kits and Honor farming."))
    box.add_item(ui.Separator())
    box.add_item(ui.Section("**First time here?**\n-# See how ordering works.",
                            accessory=ui.Button(label="Info", emoji="ℹ️", custom_id="wow:info")))
    reviews = next(s["button"]["url"] for s in base_cfg()["panel"]["sections"]
                   if s.get("button", {}).get("label") == "Reviews")
    box.add_item(ui.Section("⭐ **Customer reviews**\n-# See what our customers say.",
                            accessory=ui.Button(label="Reviews", emoji="⭐", url=reviews)))
    box.add_item(ui.Separator())
    box.add_item(ui.TextDisplay("## Choose a service"))
    row = ui.ActionRow()
    for key, (emoji, title, _) in WOW_SERVICES.items():
        row.add_item(ui.Button(label=title, emoji=emoji, custom_id=f"wow:service:{key}"))
    box.add_item(row)
    box.add_item(ui.Separator())
    box.add_item(ui.ActionRow(
        ui.Button(label="Quick Order", emoji="⚡", style=discord.ButtonStyle.success, custom_id="wow:fast"),
        ui.Button(label="Bulk Order", emoji="📦", custom_id="wow:bulk")))
    view.add_item(box)
    return view


def wow_component_ids(items):
    for item in items:
        data = item if isinstance(item, dict) else item.to_dict()
        if data.get("custom_id"):
            yield data["custom_id"]
        yield from wow_component_ids(data.get("components", ()))


async def sync_wow_shop(prices, orders):
    panel = None
    async for msg in orders.history(limit=100):
        if msg.author.id != orders.guild.me.id:
            continue
        ids = set(wow_component_ids(msg.components))
        if "wow:fast" in ids or "games:quote" in ids or (
                msg.embeds and msg.embeds[0].title == "WoW: Forever • Orders"):
            panel = msg
            break
    if panel is None:
        panel = await orders.send(view=wow_panel())
    elif "wow:service:honor" not in set(wow_component_ids(panel.components)):
        panel = await panel.edit(content=None, embeds=[], attachments=[], view=wow_panel())
    required = {"wow:fast", "wow:bulk"} | {f"wow:service:{key}" for key in WOW_SERVICES}
    if not required.issubset(set(wow_component_ids(panel.components))):
        raise RuntimeError("WoW order buttons missing")
    title = "WoW: Forever • Prices"
    body = "Please open a ticket to confirm the price."
    link = ui.View(timeout=None)
    link.add_item(ui.Button(label="Go to orders", emoji="🎫", url=panel.jump_url))
    embed = discord.Embed(title=title, description=body, colour=0xE5AD45)
    async for msg in prices.history(limit=100):
        if msg.author.id == prices.guild.me.id and msg.embeds and msg.embeds[0].title == title:
            if msg.embeds[0].description != body or not any(
                    getattr(btn, "url", None) == panel.jump_url
                    for row in msg.components for btn in getattr(row, "children", ())):
                await msg.edit(embed=embed, view=link)
            return
    await prices.send(embed=embed, view=link)


async def handle_wow(i, cid):
    if not any(r.id == game_roles.get("wow") for r in i.user.roles) and not is_staff(i.user):
        await i.response.send_message("Select WoW: Forever in Channels & Roles first.", ephemeral=True)
        return
    action = cid.split(":", 1)[1]
    if action == "info":
        await i.response.send_message(
            "**How to order**\n1. Pick a service or use **Bulk Order** for multiple services or runs.\n"
            "2. Open a private ticket and share your realm, faction and goals.\n"
            "3. A manager will confirm the price and timing before payment.",
            ephemeral=True)
        return
    if action in ("fast", "bulk"):
        bulk = action == "bulk"
        view = ui.View(timeout=300)
        view.add_item(ui.Select(custom_id=f"wow:pick:{action}",
            placeholder="Select one or more services" if bulk else "Select a service",
            min_values=1, max_values=len(WOW_SERVICES) if bulk else 1,
            options=[discord.SelectOption(label=label, emoji=emoji, value=key)
                     for key, (emoji, label, _) in WOW_SERVICES.items()]))
        await i.response.send_message(f"**{MODE_NAMES[action]}** — select to open your private ticket.",
                                      view=view, ephemeral=True, delete_after=300)
        return
    if action.startswith("service:"):
        key = action.split(":")[1]
        if key not in WOW_SERVICES:
            return
        emoji, title, question = WOW_SERVICES[key]
        view = ui.View(timeout=300)
        view.add_item(ui.Button(label="Open ticket", emoji="🎫", style=discord.ButtonStyle.success,
                                custom_id=f"wow:open:{key}"))
        await i.response.send_message(f"**{emoji} {title}**\n{question}\nAsk for a price in your private ticket.",
                                      view=view, ephemeral=True, delete_after=300)
        return
    if action.startswith("open:"):
        mode, keys = "fast", [action.split(":")[1]]
    elif action in ("pick:fast", "pick:bulk"):
        mode, keys = action.split(":")[1], i.data.get("values", [])
    else:
        return
    if not keys or any(k not in WOW_SERVICES for k in keys) or (mode == "fast" and len(keys) != 1):
        await i.response.send_message("Please select a service again.", ephemeral=True)
        return
    await i.response.defer(ephemeral=True, thinking=True)
    labels = [WOW_SERVICES[k][1] for k in keys]
    details = ["Please share your **realm and faction**."]
    if mode == "bulk":
        details.append("Include the quantity or number of runs for each service.")
    details.extend(f"• **{WOW_SERVICES[k][1]}** — {WOW_SERVICES[k][2]}" for k in keys)
    service = {"id": "wow-" + "-".join(keys), "name": "WoW: Forever", "emoji": "🛡️",
               "price": "To be confirmed in this ticket", "wow_details": "\n".join(details)}
    async with wow_order_lock:
        await create_ticket(i, service, mode, {"label": ", ".join(labels)}, None)


async def setup_games(guild):
    if guild is None:
        return
    async with game_lock:
        roles = await guild.fetch_roles()
        aion = discord.utils.get(roles, id=AION_ROLE)
        if not safe_game_role(aion) or not guild.me.guild_permissions.manage_roles:
            raise RuntimeError("Check GH bot role hierarchy and Manage Roles")
        if aion.name != GAMES["aion"]:
            if "buyer" not in aion.name.casefold() or discord.utils.get(roles, name=GAMES["aion"]):
                raise RuntimeError("Unexpected GH Buyer role")
            aion = await aion.edit(name=GAMES["aion"], reason=GAME_REASON)
        matches = [r for r in roles if r.name.casefold() == GAMES["wow"].casefold()]
        if len(matches) > 1:
            raise RuntimeError("Ambiguous WoW roles")
        wow = matches[0] if matches else await guild.create_role(
            name=GAMES["wow"], permissions=discord.Permissions.none(), reason=GAME_REASON)
        if not safe_game_role(wow) or wow.name != GAMES["wow"] or wow.permissions.value:
            raise RuntimeError("Check GH WoW role permissions")
        game_roles.update(aion=aion.id, wow=wow.id)
        selector = await game_channel(guild, "choose-your-game")
        await panel_once(selector, "Which games are you interested in?",
                         "⚔️ **AION 2**  ·  Dungeons, raids and character progression\n"
                         "🛡️ **WoW: Forever**  ·  Services and custom orders\n\n"
                         "Choose one or both games below. Click a game again to hide its channels. "
                         "Your other selection stays the same.", game_buttons(), 0x5865F2)
        game_channels["selector"] = selector.id
        wow_cat = await game_category(guild, "wow", wow)
        prices = await game_channel(guild, "wow-prices", wow, wow_cat)
        orders = await game_channel(guild, "wow-orders", wow, wow_cat)
        game_channels["wow"] = prices.id
        await sync_wow_shop(prices, orders)
        aion_cat = await game_category(guild, "aion", aion)
        # Move only the two configured public shop channels. Keep existing overrides.
        for field in ("prices_channel_id", "panel_channel_id"):
            ch = guild.get_channel(base_cfg()[field])
            if not isinstance(ch, discord.TextChannel) or ticket_owner_id(ch):
                raise RuntimeError(f"Missing GH shop channel: {field}")
            if field == "prices_channel_id":
                game_channels["aion"] = ch.id
            if ch.category_id != aion_cat.id:
                await ch.edit(category=aion_cat, sync_permissions=False, reason=GAME_REASON)
            for target in (guild.me, aion, *[guild.get_role(rid)
                            for rid in base_cfg()["ping_role_ids"]], guild.default_role):
                if target is None:
                    continue
                entry = ch.overwrites_for(target)
                entry.view_channel = target != guild.default_role
                if entry.view_channel:
                    entry.read_message_history = True
                if target == guild.me:
                    entry.send_messages = entry.embed_links = True
                if entry != ch.overwrites_for(target):
                    await ch.set_permissions(target, overwrite=entry, reason=GAME_REASON)
        # Check the actual Discord response, including overrides after the moves.
        live = {ch.id: ch for ch in await guild.fetch_channels()}
        if not live[selector.id].permissions_for(guild.default_role).view_channel:
            raise RuntimeError("Selector not visible to new members")
        for rid, channels in ((aion, [base_cfg()["prices_channel_id"], base_cfg()["panel_channel_id"]]),
                              (wow, [prices.id, orders.id])):
            for channel_id in channels:
                channel = live[channel_id]
                if (channel.permissions_for(guild.default_role).view_channel
                        or not channel.permissions_for(rid).view_channel):
                    raise RuntimeError(f"Unexpected game access on {channel_id}")
        print("GH game selector and both shops ready", flush=True)


class ShopBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        # Для сохранения переписки тикета нужен Message Content Intent (см. README)
        intents.message_content = bool(cfg().get("save_transcripts"))
        # для приветствия новых участников (Server Members Intent включён в Developer Portal)
        intents.members = bool(cfg().get("greet_channel_id"))
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        guild_ids = all_guild_ids()
        for guild_id in guild_ids:
            guild = discord.Object(id=guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        if not guild_ids:
            await self.tree.sync()
        self.loop.create_task(self.keep_panel())
        self.loop.create_task(self.auto_close_tickets())

    async def auto_close_tickets(self):
        """Удаляет завершённые тикеты, у которых истекли сутки (метка until= в топике канала)."""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                for guild in self.guilds:
                    for channel in guild.text_channels:
                        topic = channel.topic or ""
                        m = re.search(r":until=(\d+)", topic)
                        if topic.startswith("ticket:") and m and int(m.group(1)) <= time.time():
                            use_guild(guild.id)
                            await close_ticket(channel, self.user, " · auto-closed 24h after completion")
            except Exception as e:
                print(f"Auto-close error: {e}")
            await asyncio.sleep(600)

    async def keep_panel(self):
        """Держит панель в канале panel_channel_id и обновляет её при изменении config.json."""
        await self.wait_until_ready()
        last_mtime = None
        while not self.is_closed():
            try:
                mtime = CONFIG_PATH.stat().st_mtime
                if mtime != last_mtime:
                    for guild_id in all_guild_ids():
                        use_guild(guild_id)
                        await sync_panel(self)
                        await sync_prices(self)
                    last_mtime = mtime
            except Exception as e:
                print(f"Panel sync error: {e}")
            await asyncio.sleep(15)

    async def on_member_join(self, member: discord.Member):
        """Приветствие нового участника в отдельном канале greet_channel_id; удаляется через минуту."""
        use_guild(member.guild.id)
        if member.bot:
            return
        channel = member.guild.get_channel(cfg().get("greet_channel_id") or 0)
        if member.guild.id == GH:
            if channel:
                await channel.send(f"👋 Welcome to Gear Haven, {member.mention}!",
                                   delete_after=60, allowed_mentions=discord.AllowedMentions(users=[member]))
            return
        role = member.guild.get_role(cfg().get("auto_role_id") or 0)  # роль новичку, AION 2
        if role:
            try:
                await member.add_roles(role, reason="Auto role for new member")
            except discord.HTTPException as e:
                print(f"Auto role error: {e}")
        text = cfg().get("greet_text", "👋 Welcome, {user}!").replace("{user}", member.mention)
        channel = member.guild.get_channel(cfg().get("greet_channel_id") or 0)
        if channel:
            await channel.send(text, delete_after=60, allowed_mentions=discord.AllowedMentions(users=True))

    async def on_ready(self):
        print(f"Bot started as {self.user} (id {self.user.id})")
        if self.get_guild(GH) and not hasattr(self, "_gh_window"):
            self._gh_window = asyncio.create_task(game_window(self))
        await initialize_gh(self, self.get_guild(GH))

    async def on_interaction(self, interaction: discord.Interaction):
        """Все кнопки панели и тикетов обрабатываются здесь по custom_id,
        поэтому они продолжают работать после перезапуска бота."""
        if interaction.type != discord.InteractionType.component:
            return
        use_guild(interaction.guild_id)
        cid = (interaction.data or {}).get("custom_id", "")
        print(f"Click: {interaction.user} -> {cid}", flush=True)
        if interaction.guild_id == GH and cid.startswith("wow:"):
            await handle_wow(interaction, cid)
            return
        if interaction.guild_id == GH and cid.startswith("games:"):
            key = cid.split(":", 1)[1]
            if key in GAMES and native_ready:
                await interaction.response.send_message("Open Channels & Roles to change your games.", ephemeral=True)
                return
            if key in GAMES:
                await select_game(interaction, key)
            elif key == "quote":
                if not any(r.id == game_roles.get("wow") for r in interaction.user.roles) and not is_staff(interaction.user):
                    await interaction.response.send_message("Select WoW: Forever first.", ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True, thinking=True)
                service = {"id": "wow-forever", "name": "WoW: Forever", "emoji": "🛡️",
                           "price": "Quote on request"}
                await create_ticket(interaction, service, "quote", None, None)
            return
        if cid.startswith("panel:"):
            await handle_panel(interaction, cid)
        elif cid.startswith("ticket:"):
            await handle_ticket(interaction, cid)


async def handle_panel(interaction: discord.Interaction, cid: str):
    _, action, *rest = cid.split(":")
    if action == "info":
        text = cfg()["panel"].get("info_texts", {}).get(rest[0], "No text for this button.")
        await interaction.response.send_message(text, ephemeral=True, delete_after=60)
    elif action == "svc":
        service = get_service(rest[0])
        if not service:
            await interaction.response.send_message("This service is no longer available.", ephemeral=True,
                                                    delete_after=10)
            return
        flow = OrderFlowView(service, "fast")
        await interaction.response.send_message(flow.text(), view=flow, ephemeral=True, delete_after=300)
    elif action == "order":
        mode = rest[0]
        await interaction.response.send_message(f"**{MODE_NAMES[mode]}**: choose a service",
                                                view=ServicePickView(mode), ephemeral=True,
                                                delete_after=300)


async def handle_ticket(interaction: discord.Interaction, cid: str):
    action = cid.split(":")[1]
    member = interaction.user
    owner = ticket_owner_id(interaction.channel)
    if action == "claim":
        if not is_staff(member):
            await interaction.response.send_message("Only staff can claim tickets.", ephemeral=True, delete_after=10)
            return
        customer = f"<@{owner}> " if owner else ""
        await interaction.response.send_message(
            f"{customer}👋 Hello! I'll be taking care of your order.\n\n"
            "Thank you for choosing our team! I'll make sure everything goes smoothly and provide you "
            "with the best possible service. 😊\n"
            f"-# Claimed by {member.mention}",
            allowed_mentions=discord.AllowedMentions(users=True))
    elif action == "close":
        if not is_staff(member):
            await interaction.response.send_message("Only staff can close this ticket.", ephemeral=True,
                                                    delete_after=10)
            return
        await interaction.response.send_message("Close this ticket? The channel will be deleted.",
                                                view=CloseConfirmView(), ephemeral=True)
    elif action == "done":
        # Заказ завершён, когда подтвердили и клиент (флаг c), и персонал (флаг s)
        channel = interaction.channel
        if member.id == owner:
            flag = "c"
        elif is_staff(member):
            flag = "s"
        else:
            await interaction.response.send_message("Only the customer or staff can confirm the order.",
                                                    ephemeral=True, delete_after=10)
            return
        flags = set((channel.topic or "").split(":")[4:])
        if flag in flags:
            await interaction.response.send_message("You have already confirmed. Waiting for the other side.",
                                                    ephemeral=True, delete_after=10)
            return
        flags.add(flag)
        status = (f"Customer: {'✅' if 'c' in flags else '⏳'}   Staff: {'✅' if 's' in flags else '⏳'}")

        if flags >= {"c", "s"}:
            # Клиент теряет доступ сразу, у персонала тикет остаётся ещё на сутки
            await interaction.response.send_message(
                f"## ✅ Order completed\n{status}\nThank you! The ticket is now closed for the customer.\n"
                f"-# Staff: the channel will be deleted automatically in 24 hours, or close it with 🔒 Close.")
            until = int(time.time()) + AUTO_CLOSE_SECONDS
            await channel.edit(topic=(channel.topic or "") + f":{flag}:until={until}")
            if owner:
                await channel.set_permissions(discord.Object(id=owner), overwrite=None)
            await log(interaction.guild, f"✅ Order completed in `{channel.name}` (confirmed by customer and staff)")
            reviews = next((s["button"]["url"] for s in cfg()["panel"]["sections"]
                            if s.get("button", {}).get("type") == "link"), None)
            customer = interaction.guild.get_member(owner) if owner else None
            if customer and reviews:
                try:
                    await customer.send(
                        "Thank you for your order! We'd love your feedback.",
                        view=ui.View().add_item(ui.Button(label="Leave a review", emoji="⭐", url=reviews)))
                except discord.HTTPException:
                    pass
            return

        other = "staff" if flag == "c" else "the customer"
        staff_role = interaction.guild.get_role(cfg().get("staff_role_id") or 0)
        ping = (staff_role.mention if staff_role else "") if flag == "c" else (f"<@{owner}>" if owner else "")
        await interaction.response.send_message(
            f"☑️ {member.mention} confirmed the order is completed.\n{status}\n"
            f"Waiting for {other} to press «Order completed». {ping}",
            allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        await channel.edit(topic=(channel.topic or "") + ":" + flag)


bot = ShopBot()


@bot.tree.command(name="boost_check", description="Check server boost readiness and optionally issue a limited invite")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(uses="Количество входов по ссылке. Без этого параметра только проверка.",
                       invite_only="Подтверждаю, что в настройках доступа выбран Invite Only")
async def boost_check(i: discord.Interaction, uses: app_commands.Range[int, 1, 100] = None,
                      invite_only: bool = False):
    if i.guild_id != GH or not i.user.guild_permissions.administrator:
        await i.response.send_message("Только для администратора GH.", ephemeral=True)
        return
    await i.response.defer(ephemeral=True, thinking=True)
    guild = i.guild
    lines = []
    try:
        live = await bot.fetch_guild(GH)
        age = live.nsfw_level.value
        lines.append(f"Бустов сейчас — {live.premium_subscription_count}, уровень {live.premium_tier}.")
        lines.append(f"Возрастная категория Discord — {live.nsfw_level.name}.")
        lines.append("Заявки и сторонние анти-рейд боты автоматически не проверены.")
        channel = guild.get_channel(base_cfg().get("greet_channel_id") or 0)
        if age not in (0, 2):
            lines.append("Проверьте возрастное ограничение сервера. Ссылка не создана.")
        elif {"INVITES_DISABLED", "DISCOVERABLE", "MEMBER_APPLICATION_IN_GUILD"} & set(live.features) or live.invites_paused():
            lines.append("Проверьте режим доступа и приостановку приглашений. Ссылка не создана.")
        elif (not isinstance(channel, discord.TextChannel) or channel.is_nsfw()
              or ticket_owner_id(channel) or not channel.permissions_for(guild.default_role).view_channel
              or not channel.permissions_for(guild.me).create_instant_invite):
            lines.append("Общий канал приветствий недоступен для приглашений.")
        elif not uses or not invite_only:
            lines.append(f"Канал — {channel.mention}. Проверьте Доступ → Invite Only. "
                         "Для новой ссылки укажите uses и invite_only: True.")
        else:
            link = await channel.create_invite(max_age=3600, max_uses=uses, temporary=False,
                                               unique=True, reason=f"GH admin {i.user.id} limited invite")
            lines.append(f"{channel.mention} · 1 час · до {uses} входов\n{link.url}")
    except discord.HTTPException as exc:
        lines.append(f"Ошибка Discord {exc.status}/{exc.code}. Проверьте права бота.")
    await i.followup.send("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="game_status", description="Check Community and game selection at join")
@app_commands.guild_only()
@app_commands.describe(retry="Retry Community and onboarding setup (administrators only)")
async def game_status_cmd(interaction: discord.Interaction, retry: bool = False):
    use_guild(interaction.guild_id)
    if interaction.guild_id != GH or not is_staff(interaction.user):
        await interaction.response.send_message("Staff only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    if retry and not setup_lock.locked() and interaction.user.guild_permissions.administrator:
        if native_ready:
            async with setup_lock:
                await sync_logos(bot, guild)
        else:
            await initialize_gh(bot, guild)
    try:
        live = await bot.fetch_guild(GH)
        community = "включён" if "COMMUNITY" in live.features else "выключен"
    except discord.HTTPException as exc:
        community = f"нет ответа Discord ({exc.code})"
    if hasattr(bot, "_gh_window"):
        report_window = game_window_status
    else:
        report_window = join_status
    report = f"Community — {community}\n{logo_status}\n{report_window}\n{shop_status}"
    await interaction.followup.send(report[:1900], ephemeral=True,
                                    allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="panel", description="Post the order panel in this channel")
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def panel_cmd(interaction: discord.Interaction):
    use_guild(interaction.guild_id)
    view, file = build_panel()
    kwargs = {"view": view}
    if file:
        kwargs["file"] = file
    await interaction.channel.send(**kwargs)
    await interaction.response.send_message("Panel posted.", ephemeral=True)


async def service_autocomplete(interaction: discord.Interaction, current: str):
    use_guild(interaction.guild_id)
    return [app_commands.Choice(name=s["name"], value=s["id"]) for s in cfg()["services"]
            if current.lower() in s["name"].lower()][:25]


async def option_autocomplete(interaction: discord.Interaction, current: str):
    use_guild(interaction.guild_id)
    service = get_service(getattr(interaction.namespace, "service", "") or "")
    choices = (service or {}).get("options", {}).get("choices", [])
    return [app_commands.Choice(name=o["label"], value=o["label"]) for o in choices
            if current.lower() in o["label"].lower()][:25]


@bot.tree.command(name="setprice", description="Change a price in the price list")
@app_commands.describe(service="Service", option="Option (leave empty for the whole service)", price="New price, e.g. 15$")
@app_commands.autocomplete(service=service_autocomplete, option=option_autocomplete)
@app_commands.guild_only()
async def setprice_cmd(interaction: discord.Interaction, service: str, price: str, option: str | None = None):
    use_guild(interaction.guild_id)
    if not is_staff(interaction.user):
        await interaction.response.send_message("Only staff can change prices.", ephemeral=True, delete_after=10)
        return
    # Цены этого сервера лежат в servers.<id> или в корне config.json
    raw = base_cfg()
    target = raw.get("servers", {}).get(str(interaction.guild_id), raw)
    svc = next((s for s in target.get("services", []) if s["id"] == service), None)
    if not svc:
        await interaction.response.send_message("Unknown service.", ephemeral=True, delete_after=10)
        return
    if option:
        opt = next((o for o in svc.get("options", {}).get("choices", []) if o["label"] == option), None)
        if not opt:
            await interaction.response.send_message("Unknown option.", ephemeral=True, delete_after=10)
            return
        opt["price"] = price
    else:
        svc["price"] = price
    CONFIG_PATH.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    await interaction.response.send_message(
        f"✅ **{svc['name']}{' · ' + option if option else ''}** now costs **{price}**. "
        "The price list and shop panel will update in a few seconds.", ephemeral=True, delete_after=20)


@bot.tree.error
async def on_app_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    msg = f"Error: {error}"
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)
    raise error


def run_bot():
    token = load_token()
    backoff = 300
    while True:
        try:
            bot.run(token)
            return
        except discord.HTTPException as exc:
            if exc.status != 429:
                raise
            try:
                retry_after = float(exc.response.headers.get("Retry-After", "0"))
            except (TypeError, ValueError):
                retry_after = 0
            delay = max(backoff, retry_after)
            print(f"Discord API rate limit (429): retrying in {delay:.0f}s", flush=True)
            time.sleep(delay)
            bot.clear()
            backoff = min(backoff * 2, 1800)


if __name__ == "__main__":
    run_bot()
